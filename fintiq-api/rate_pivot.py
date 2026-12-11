"""
Rate Pivot Desk — Macro & High-Beta Tech Rotation Engine (backend data layer).

Serves everything rate-pivot-desk.html needs in one call (GET /rate-pivot):
  • ~300 completed daily bars for ^TNX (US10Y), HYG, QQQ and both ETF baskets
      US: SOXX / ARKK / TQQQ      UK (LSE, GBP lines): SMGB.L / ARCK.L / LQQ3.L
  • Implied probability of a Fed cut at the next FOMC meeting, computed from
    CBOT 30-day Fed Funds futures (Yahoo) vs the effective Fed Funds rate (FRED DFF)
    using the standard CME FedWatch arithmetic.
  • Next CPI / NFP release dates (passed in from main.py's FRED calendar).
  • A historical track record of the rule set (gates 1, 2, 4 — the Fed-odds gate
    cannot be reconstructed from free historical data, which the page states).

The live 4-gate evaluation and position sizing run in the browser (JS port of
macroRotationEngine.ts) so the user can see and change inputs instantly. The
Python gate functions below mirror that JS exactly and are only used for the
track record.

Data: Yahoo Finance via yfinance (delayed ~15 min) and FRED. Not real-time.
"""
import os, time, threading, calendar
from datetime import datetime, date, timedelta
try:
    from zoneinfo import ZoneInfo
    ZoneInfo("America/New_York")
except Exception:                      # no system tz database → pytz (a yfinance dependency)
    import pytz
    ZoneInfo = pytz.timezone

import numpy as np
import pandas as pd
import requests
import yfinance as yf

VERSION = "rp1"
FRED_API_KEY = os.environ.get("FRED_API_KEY", "")

# role → (weight in full basket, Target-1 multiplier)
ROLES = {
    "semis":      (0.50, 1.10),
    "innovation": (0.30, 1.10),
    "leveraged":  (0.20, 1.20),
}
BASKETS = {
    "us": [
        {"ticker": "SOXX",   "name": "iShares Semiconductor ETF",               "role": "semis"},
        {"ticker": "ARKK",   "name": "ARK Innovation ETF",                      "role": "innovation"},
        {"ticker": "TQQQ",   "name": "ProShares UltraPro QQQ (3x Nasdaq-100)",  "role": "leveraged"},
    ],
    # GBP trading lines on the LSE (checked Dec 2026):
    #   SMGB = VanEck Semiconductor UCITS (GBP line; SMH is the USD line)
    #   ARCK = ARK Innovation UCITS (there is no ARKK listing on the LSE)
    #   LQQ3 = WisdomTree Nasdaq-100 3x Daily Leveraged (GBX line; QQQ3 is the USD line)
    "uk": [
        {"ticker": "SMGB.L", "name": "VanEck Semiconductor UCITS ETF",              "role": "semis"},
        {"ticker": "ARCK.L", "name": "ARK Innovation UCITS ETF",                    "role": "innovation"},
        {"ticker": "LQQ3.L", "name": "WisdomTree Nasdaq-100 3x Daily Leveraged",    "role": "leveraged"},
    ],
}
MACRO = {"us10y": "^TNX", "hyg": "HYG", "qqq": "QQQ"}
BARS_OUT = 300

_cache = {"data": None, "at": 0.0}
_TTL = 10 * 60
_lock = threading.Lock()
_bt_cache = {"data": None, "at": 0.0}
_BT_TTL = 24 * 3600


# ── helpers ──────────────────────────────────────────────────────────────────
def _num(x, nd=4):
    try:
        f = float(x)
        return None if (f != f or f in (float("inf"), float("-inf"))) else round(f, nd)
    except Exception:
        return None


def _is_partial(last_day: date, tz: str, close_hm: tuple) -> bool:
    """True if the last bar is today's still-forming session bar."""
    now = datetime.now(ZoneInfo(tz))
    return last_day == now.date() and (now.hour, now.minute) < close_hm


def _frame(df_all, sym):
    try:
        df = df_all[sym] if isinstance(df_all.columns, pd.MultiIndex) else df_all
        df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
        return df
    except Exception:
        return pd.DataFrame()


def _to_candles(df, scale=1.0, nd=4):
    out = []
    for idx, r in df.tail(BARS_OUT).iterrows():
        o, h, l, c = (_num(r["Open"] / scale, nd), _num(r["High"] / scale, nd),
                      _num(r["Low"] / scale, nd), _num(r["Close"] / scale, nd))
        if None in (o, h, l, c):
            continue
        v = r["Volume"]
        out.append({"time": idx.strftime("%Y-%m-%d"), "open": o, "high": h, "low": l,
                    "close": c, "volume": int(v) if v == v else 0})
    return out


def _currency_scale(sym):
    """LSE lines quoted in pence (GBp/GBX) are converted to pounds."""
    try:
        cur = getattr(yf.Ticker(sym).fast_info, "currency", None) or ""
    except Exception:
        cur = ""
    if cur in ("GBp", "GBX", "GBx"):
        return 100.0, "GBP"
    return 1.0, (cur.upper() or ("GBP" if sym.endswith(".L") else "USD"))


def _live_price(sym, scale):
    try:
        p = getattr(yf.Ticker(sym).fast_info, "last_price", None)
        return _num(p / scale, 4) if p else None
    except Exception:
        return None


# ── Fed cut odds (CME FedWatch method on CBOT 30-day Fed Funds futures) ─────────
_MONTH_CODES = "FGHJKMNQUVXZ"


def _zq_symbol(y, m):
    return f"ZQ{_MONTH_CODES[m - 1]}{str(y)[-2:]}.CBT"


def _fred_series(series_id, limit=20):
    if not FRED_API_KEY:
        return []
    try:
        r = requests.get("https://api.stlouisfed.org/fred/series/observations", params={
            "series_id": series_id, "limit": limit, "sort_order": "desc",
            "api_key": FRED_API_KEY, "file_type": "json"}, timeout=10)
        if r.status_code == 200:
            return [(o["date"], float(o["value"])) for o in r.json().get("observations", [])
                    if o.get("value") not in (".", None)]
    except Exception:
        pass
    return []


def _fed_odds(fomc_dates):
    out = {"available": False, "source": "CBOT 30-day Fed Funds futures (Yahoo Finance) vs "
                                          "effective Fed Funds rate (FRED: DFF); CME FedWatch method"}
    today = datetime.now(ZoneInfo("America/New_York")).date()
    nxt = next((datetime.strptime(d, "%Y-%m-%d").date() for d in fomc_dates
                if datetime.strptime(d, "%Y-%m-%d").date() > today), None)
    if not nxt:
        out["error"] = "no upcoming FOMC date on file"
        return out
    out["next_meeting"] = nxt.isoformat()

    dff = _fred_series("DFF", 20)            # newest first, daily incl. weekends
    if not dff:
        out["error"] = "FRED effective rate unavailable"
        return out
    effr_now = dff[0][1]
    wk_target = (datetime.strptime(dff[0][0], "%Y-%m-%d").date() - timedelta(days=7)).isoformat()
    effr_prev = next((v for d, v in dff if d <= wk_target), effr_now)

    n_days = calendar.monthrange(nxt.year, nxt.month)[1]
    days_before = nxt.day                    # new rate takes effect the day after the meeting
    days_after = n_days - days_before
    if days_after >= 7:
        y, m, mode = nxt.year, nxt.month, "meeting_month"
    else:                                    # late-month meeting → use the following month's contract
        y, m = (nxt.year + (nxt.month == 12), 1 if nxt.month == 12 else nxt.month + 1)
        mode = "next_month"
    sym = _zq_symbol(y, m)
    try:
        hist = yf.Ticker(sym).history(period="1mo")["Close"].dropna()
    except Exception:
        hist = pd.Series(dtype=float)
    if len(hist) < 2:
        out["error"] = f"futures contract {sym} unavailable"
        return out

    def _prob(price, r0):
        implied = 100.0 - float(price)
        if mode == "meeting_month":
            r_end = (implied * n_days - r0 * days_before) / days_after
        else:
            r_end = implied
        p_cut = min(max((r0 - r_end) / 0.25, 0.0), 1.0) * 100
        p_hike = min(max((r_end - r0) / 0.25, 0.0), 1.0) * 100
        return round(p_cut, 1), round(p_hike, 1), round(r_end, 3)

    p_now, h_now, r_end_now = _prob(hist.iloc[-1], effr_now)
    prev_px = hist.iloc[-6] if len(hist) >= 6 else hist.iloc[0]
    p_prev, _, _ = _prob(prev_px, effr_prev)
    out.update({
        "available": True, "contract": sym, "contract_price": _num(hist.iloc[-1], 4),
        "price_date": hist.index[-1].strftime("%Y-%m-%d"),
        "effr": effr_now, "effr_date": dff[0][0],
        "implied_rate_after": r_end_now,
        "prob_cut": p_now, "prob_hike": h_now, "prob_cut_prev_week": p_prev,
    })
    return out


# ── Gate rules (vectorised mirror of the JS engine) ─────────────────────────────
def _gate_frame(tnx, hyg, qqq):
    """tnx, hyg: close Series. qqq: DataFrame(Low, Close, Volume). Same index."""
    sma50 = tnx.rolling(50).mean()
    prev = tnx.shift(1)
    drop = prev - tnx
    g1 = (tnx < sma50) & (drop < 0.15)
    a1 = ~g1 & (tnx <= sma50 + 0.05) & (tnx < prev)
    c1 = np.where(g1, "G", np.where(a1, "A", "R"))

    h5 = (hyg / hyg.shift(5) - 1) * 100
    ema20h = hyg.ewm(span=20, adjust=False).mean()
    sma50h = hyg.rolling(50).mean()
    red2 = (h5 <= -1.5) | (hyg < sma50h) | sma50h.isna()
    green2 = ~red2 & ((hyg >= ema20h) | (h5 >= -0.3))
    c2 = np.where(green2, "G", "R")

    low, close, vol = qqq["Low"], qqq["Close"], qqq["Volume"]
    recent_low = low.rolling(5).min()
    prior_low = low.shift(5).rolling(10).min()
    hl = recent_low > prior_low
    ema20q = close.ewm(span=20, adjust=False).mean()
    rvol = vol / vol.shift(1).rolling(20).mean()
    g4 = hl & (close > ema20q) & (rvol >= 1.2)
    c4 = np.where(g4, "G", np.where(hl, "A", "R"))
    return pd.DataFrame({"c1": c1, "c2": c2, "c4": c4}, index=tnx.index)


def _episodes(mask: pd.Series, cooldown=10):
    """First day of each fresh run of True, at least `cooldown` bars after the previous trigger."""
    idx, last = [], -10**9
    vals = mask.values
    for i in range(1, len(vals)):
        if vals[i] and not vals[i - 1] and i - last >= cooldown:
            idx.append(i); last = i
    return idx


def _track_record():
    tick = ["^TNX", "HYG", "QQQ", "SOXX", "ARKK", "TQQQ"]
    df = yf.download(tick, start="2015-01-01", interval="1d", auto_adjust=False,
                     group_by="column", progress=False, threads=True)
    close, adj, low, vol = df["Close"], df["Adj Close"], df["Low"], df["Volume"]
    base = pd.concat([close["^TNX"], close["HYG"], close["QQQ"], low["QQQ"], vol["QQQ"],
                      adj["SOXX"], adj["ARKK"], adj["TQQQ"]], axis=1,
                     keys=["tnx", "hyg", "qqq", "qlow", "qvol", "soxx", "arkk", "tqqq"]).dropna()
    if base["tnx"].median() > 20:            # very old Yahoo ^TNX rows were quoted ×10
        base["tnx"] = base["tnx"] / 10
    g = _gate_frame(base["tnx"], base["hyg"],
                    pd.DataFrame({"Low": base["qlow"], "Close": base["qqq"], "Volume": base["qvol"]}))
    g = g.iloc[200:]                          # warm-up for moving averages
    b = base.loc[g.index]

    w = np.array([0.5, 0.3, 0.2])
    px = b[["soxx", "arkk", "tqqq"]].values

    def fwd(i, h):
        if i + h >= len(px):
            return None
        return float(np.dot(w, px[i + h] / px[i] - 1) * 100)

    def summarise(idx, h):
        r = [x for x in (fwd(i, h) for i in idx) if x is not None]
        if not r:
            return None
        return {"n": len(r), "mean": round(float(np.mean(r)), 2), "median": round(float(np.median(r)), 2),
                "hit_rate": round(100 * sum(x > 0 for x in r) / len(r), 1),
                "worst": round(min(r), 2), "best": round(max(r), 2)}

    pilot = (g["c1"] == "G") & (g["c2"] == "G") & (g["c4"].isin(["G", "A"]))
    trap = (g["c1"] == "G") & (g["c2"] == "R")
    ep_pilot = _episodes(pilot)
    ep_trap = _episodes(trap)
    every_day = list(range(len(px)))

    recent = []
    for i in ep_pilot[-12:][::-1]:
        recent.append({"date": b.index[i].strftime("%Y-%m-%d"),
                       "r1m": None if fwd(i, 21) is None else round(fwd(i, 21), 2),
                       "r3m": None if fwd(i, 63) is None else round(fwd(i, 63), 2)})
    return {
        "from": b.index[0].strftime("%Y-%m-%d"), "to": b.index[-1].strftime("%Y-%m-%d"),
        "rule": "Pilot condition = Gate 1 GREEN + Gate 2 GREEN + Gate 4 GREEN/AMBER "
                "(Gate 3 Fed odds excluded: no free historical futures-odds data). "
                "New trigger counted only after the condition was off, min 10 trading days apart.",
        "basket": "US basket 50% SOXX / 30% ARKK / 20% TQQQ, total return (Adj Close), buy-and-hold, no stops",
        "pilot": {"1m": summarise(ep_pilot, 21), "3m": summarise(ep_pilot, 63)},
        "trap": {"1m": summarise(ep_trap, 21), "3m": summarise(ep_trap, 63)},
        "baseline": {"1m": summarise(every_day, 21), "3m": summarise(every_day, 63)},
        "recent_pilot_signals": recent,
        "source": "Yahoo Finance daily data via yfinance",
    }


def _get_track_record():
    if _bt_cache["data"] and time.time() - _bt_cache["at"] < _BT_TTL:
        return _bt_cache["data"]
    try:
        tr = _track_record()
        _bt_cache.update({"data": tr, "at": time.time()})
        return tr
    except Exception as e:
        print(f"[RATE PIVOT] track record error: {e}", flush=True)
        return _bt_cache["data"]


# ── Main payload ────────────────────────────────────────────────────────────────
def _build(fomc_dates, release_fn):
    syms = list(MACRO.values()) + [a["ticker"] for k in BASKETS for a in BASKETS[k]]
    df = yf.download(syms, period="2y", interval="1d", auto_adjust=False,
                     group_by="ticker", progress=False, threads=True)

    partial_dropped = []

    def completed(sym):
        f = _frame(df, sym)
        if f.empty:
            return f
        uk = sym.endswith(".L")
        tz, close_hm = ("Europe/London", (16, 40)) if uk else ("America/New_York", (16, 20))
        if _is_partial(f.index[-1].date(), tz, close_hm):
            partial_dropped.append(sym)
            f = f.iloc[:-1]
        return f

    macro = {}
    for key, sym in MACRO.items():
        f = completed(sym)
        if key == "us10y" and not f.empty and f["Close"].median() > 20:
            f = f / 10
        macro[key] = {"ticker": sym, "candles": _to_candles(f, nd=4 if key == "us10y" else 2)}

    baskets = {}
    for mk, items in BASKETS.items():
        rows = []
        for a in items:
            scale, cur = _currency_scale(a["ticker"])
            f = completed(a["ticker"])
            w, tgt = ROLES[a["role"]]
            rows.append({**a, "weight": w, "target_mult": tgt, "currency": cur,
                         "candles": _to_candles(f, scale=scale, nd=4 if cur == "GBP" else 2),
                         "live_price": _live_price(a["ticker"], scale)})
        baskets[mk] = rows

    try:
        fed = _fed_odds(fomc_dates)
    except Exception as e:
        fed = {"available": False, "error": str(e)}

    releases = []
    try:
        for e in (release_fn() or []):
            releases.append({"date": e.get("date"), "event": e.get("event"), "time_et": "08:30",
                             "source": e.get("source")})
    except Exception:
        pass

    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    return {
        "version": VERSION,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "macro": macro,
        "baskets": baskets,
        "fed": fed,
        "releases": releases,
        "fomc_next": next((d for d in fomc_dates if d >= today), None),
        "partial_bars_dropped": partial_dropped,
        "track_record": _get_track_record(),
        "sources": {
            "prices": "Yahoo Finance via yfinance — daily bars, delayed ~15 min; today's unfinished bar is excluded",
            "fed": fed.get("source"),
            "releases": "FRED release calendar (BLS); US data releases at 08:30 ET",
        },
    }


def get_payload(fomc_dates, release_fn):
    """10-min cache; serve stale while refreshing in background."""
    def _refresh():
        if not _lock.acquire(blocking=False):
            return
        try:
            data = _build(fomc_dates, release_fn)
            _cache.update({"data": data, "at": time.time()})
        except Exception as e:
            print(f"[RATE PIVOT] build error: {e}", flush=True)
        finally:
            _lock.release()

    if not _cache["data"]:
        _refresh()
    elif time.time() - _cache["at"] > _TTL:
        threading.Thread(target=_refresh, daemon=True).start()
    if not _cache["data"]:
        return {"error": "data temporarily unavailable"}
    return {**_cache["data"], "cache_age_min": round((time.time() - _cache["at"]) / 60, 1)}
