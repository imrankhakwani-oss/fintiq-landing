"""
Fintiq Strategy Lab — fixed-rule, literature-backed entry strategies + backtester.

Phase 1 (this file): universe research — run every strategy over S&P 500 + FTSE 100
daily history (2005 → today), compare each trade with a *random entry of the same
length in the same stock*, and report which strategies show a real edge.
Phase 2 will reuse the same functions for the per-stock backtest in Deep Dive.

Rules are FIXED (taken from the literature / practitioner definitions) and are never
tuned per stock — tuning would make backtests look good and fail live.

All strategies are long-only, daily bars, signal at the close, entry at the next
day's open, cost 0.10% per side. Stops are checked intraday (gap below stop exits
at the open). Data: Yahoo Finance via yfinance, split/dividend adjusted. Universe is
today's index members (survivorship bias: results are flattered somewhat).
"""
import os, json, time, threading, math
from datetime import datetime

import numpy as np
import pandas as pd
import yfinance as yf

VERSION = "sl1"
COST = 0.001                      # per side
START = "2005-01-01"
SPLIT_DATE = "2016-01-01"         # report 2005–2015 vs 2016–today separately
DATA_DIR = "/data" if os.path.isdir("/data") else "/tmp"
RESULTS_FILE = f"{DATA_DIR}/strategy_lab_results.json"

STRATEGIES = {
    "trend": {
        "name": "Trend Following (200-day + 12-month momentum)",
        "family": "Trend & relative strength",
        "rule": "Enter when close > 200-day SMA and 12-1 month return > 0. Exit after two closes below the 200-day SMA.",
        "sources": "Faber (2007); Moskowitz, Ooi & Pedersen (2012); Hurst, Ooi & Pedersen (2017)",
    },
    "dualmom": {
        "name": "Dual Momentum vs Index (monthly)",
        "family": "Trend & relative strength",
        "rule": "At each month-end, hold if 6-month return > index 6-month return, > 0, and close > 200-day SMA; otherwise exit.",
        "sources": "Antonacci (2014); Jegadeesh & Titman (1993); Asness, Moskowitz & Pedersen (2013)",
    },
    "high52": {
        "name": "52-Week-High Breakout",
        "family": "Breakouts",
        "rule": "First close above the prior 52-week closing high in 20 days, volume ≥ 1.5× 50-day avg, close > 50-day SMA. Stop 2×ATR; exit on close < 50-day SMA or after 126 days.",
        "sources": "George & Hwang (2004); O'Neil (CAN SLIM)",
    },
    "vcp": {
        "name": "Volatility-Contraction Breakout",
        "family": "Breakouts",
        "rule": "Trend template (close > 50 > 150 > 200-day SMA, 200-day rising), Bollinger width in lowest 20% of 6 months, then close above 20-day high on ≥ 1.5× volume. Stop at 10-day low; exit on close < 20-day EMA or after 63 days.",
        "sources": "Minervini (2013, VCP / trend template); Bollinger squeeze",
    },
    "rsi2": {
        "name": "RSI(2) Pullback in Uptrend",
        "family": "Pullbacks",
        "rule": "Close > 200-day SMA and 2-day RSI < 10. Exit on close > 5-day SMA or after 10 days.",
        "sources": "Connors & Alvarez (2009); short-term reversal: Lehmann (1990), Jegadeesh (1990)",
    },
    "avwap": {
        "name": "Anchored-VWAP Pullback",
        "family": "Pullbacks",
        "rule": "Uptrend (close > 50 > 200-day SMA); price pulls back to within 1% of the VWAP anchored at the 6-month low after being ≥ 3% above it, and closes above it. Stop 1 ATR below AVWAP; exit after 40 days.",
        "sources": "Shannon (2008, anchored VWAP); institutional VWAP practice",
    },
    "gap": {
        "name": "Earnings/News Gap & Drift",
        "family": "Event-driven",
        "rule": "Gap up ≥ 5% on ≥ 3× 50-day volume, closing in the upper half of the day's range. Stop at the gap-day low; exit after 40 days.",
        "sources": "Bernard & Thomas (1989, PEAD); Chan (2003); practitioner 'episodic pivot'",
    },
}

_state = {"running": False, "progress": 0, "total": 0, "started": None, "finished": None, "error": None}
_lock = threading.Lock()


# ── data hygiene ─────────────────────────────────────────────────────────────────
def _clean(df: pd.DataFrame) -> pd.DataFrame:
    df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Open", "High", "Low", "Close"])
    df = df[(df["Close"] > 0) & (df["Open"] > 0)]
    if len(df) < 2:
        return df
    r = df["Close"].pct_change()
    bad = (r > 1.5) | (r < -0.6)             # Yahoo pence/pound or share-basis glitches etc.
    if bad.any():
        df = df.loc[bad[bad].index[-1]:].iloc[1:]
    return df


# ── indicators ───────────────────────────────────────────────────────────────────
def indicators(px: pd.DataFrame, idx_close: pd.Series = None) -> pd.DataFrame:
    c, h, l, v = px["Close"], px["High"], px["Low"], px["Volume"]
    ind = pd.DataFrame(index=px.index)
    for n in (5, 20, 50, 150, 200):
        ind[f"sma{n}"] = c.rolling(n).mean()
    ind["ema20"] = c.ewm(span=20, adjust=False).mean()
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    ind["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 2, adjust=False).mean()
    dn = (-d).clip(lower=0).ewm(alpha=1 / 2, adjust=False).mean()
    ind["rsi2"] = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    ind.loc[dn == 0, "rsi2"] = 100.0
    ind["vol50"] = v.rolling(50).mean().shift(1)
    ind["hh252"] = c.rolling(252).max().shift(1)
    ind["hh20"] = h.rolling(20).max().shift(1)
    ind["ll10"] = l.rolling(10).min()
    ind["bbw"] = 4 * c.rolling(20).std() / ind["sma20"]
    ind["bbw_pct"] = ind["bbw"].rolling(120).rank(pct=True)
    ind["r12_1"] = c.shift(21) / c.shift(252) - 1
    ind["r6"] = c / c.shift(126) - 1

    # Anchored VWAP from the lowest low of the last 126 sessions
    n = len(px)
    W = 126
    tp = ((h + l + c) / 3).values
    vv = v.values.astype(float)
    cpv = np.cumsum(tp * vv)
    cv = np.cumsum(vv)
    av = np.full(n, np.nan)
    if n >= W:
        pos = l.rolling(W).apply(np.argmin, raw=True).values
        t = np.arange(n)
        ok = ~np.isnan(pos)
        a = (t[ok] - (W - 1) + pos[ok]).astype(int)
        tt = t[ok]
        prev_pv = np.where(a > 0, cpv[a - 1], 0.0)
        prev_v = np.where(a > 0, cv[a - 1], 0.0)
        denom = cv[tt] - prev_v
        with np.errstate(divide="ignore", invalid="ignore"):
            av[tt] = np.where(denom > 0, (cpv[tt] - prev_pv) / denom, np.nan)
    ind["avwap"] = av

    if idx_close is not None and len(idx_close):
        ic = idx_close.reindex(px.index).ffill()
        ind["idx_r6"] = ic / ic.shift(126) - 1
        ind["regime"] = (ic > ic.rolling(200).mean()).astype(bool)
    else:
        ind["idx_r6"] = np.nan
        ind["regime"] = True
    return ind


# ── strategy signal definitions (fixed rules) ────────────────────────────────────
def signals(key: str, px: pd.DataFrame, ind: pd.DataFrame) -> dict:
    o, h, l, c, v = px["Open"], px["High"], px["Low"], px["Close"], px["Volume"]
    F = pd.Series(False, index=px.index)
    NAN = pd.Series(np.nan, index=px.index)

    if key == "trend":
        state = (c > ind.sma200) & (ind.r12_1 > 0)
        below = c < ind.sma200
        return dict(entries=state & ~state.shift(1, fill_value=False),
                    exits=below & below.shift(1, fill_value=False),
                    stops=NAN, max_hold=10**7)

    if key == "dualmom":
        on = (ind.r6 > ind.idx_r6) & (ind.r6 > 0) & (c > ind.sma200)
        m = pd.Series(px.index.month, index=px.index)
        me = m != m.shift(-1)
        state = on.where(me).ffill().fillna(False).astype(bool)
        return dict(entries=state & ~state.shift(1, fill_value=False) & me,
                    exits=me & ~on, stops=NAN, max_hold=10**7)

    if key == "high52":
        raw = (c > ind.hh252) & (v >= 1.5 * ind.vol50) & (c > ind.sma50)
        recent = raw.astype(float).shift(1).rolling(20).max() > 0
        return dict(entries=raw & ~recent, exits=c < ind.sma50,
                    stops=c - 2 * ind.atr, max_hold=126)

    if key == "vcp":
        template = (c > ind.sma50) & (ind.sma50 > ind.sma150) & (ind.sma150 > ind.sma200) & \
                   (ind.sma200 > ind.sma200.shift(21))
        squeeze = ind.bbw_pct.shift(1) <= 0.20
        brk = (c > ind.hh20) & (v >= 1.5 * ind.vol50)
        ent = template & squeeze & brk & (ind.ll10 < c)
        return dict(entries=ent, exits=c < ind.ema20, stops=ind.ll10, max_hold=63)

    if key == "rsi2":
        return dict(entries=(c > ind.sma200) & (ind.rsi2 < 10), exits=c > ind.sma5,
                    stops=NAN, max_hold=10)

    if key == "avwap":
        av = ind.avwap
        up = (c > ind.sma50) & (ind.sma50 > ind.sma200)
        touch = (l <= av * 1.01) & (c > av) & (c.rolling(10).max().shift(1) >= av * 1.03)
        return dict(entries=up & touch, exits=F, stops=av - ind.atr, max_hold=40)

    if key == "gap":
        rng = (h - l).replace(0, np.nan)
        ent = ((o / c.shift(1) - 1) >= 0.05) & (v >= 3 * ind.vol50) & (((c - l) / rng) >= 0.5)
        return dict(entries=ent, exits=F, stops=l, max_hold=40)

    raise ValueError(key)


# ── simulator ────────────────────────────────────────────────────────────────────
def simulate(px: pd.DataFrame, sig: dict, warmup: int = 252):
    """Returns (closed_trades, open_trade). Trade indices are positions in px."""
    o, h, l, c = (px[k].values.astype(float) for k in ("Open", "High", "Low", "Close"))
    ent = sig["entries"].fillna(False).values.astype(bool)
    ext = sig["exits"].fillna(False).values.astype(bool)
    stp = sig["stops"].values.astype(float)
    max_hold = sig["max_hold"]
    n = len(c)
    trades, open_trade = [], None
    i = warmup
    while i < n - 1:
        if not ent[i]:
            i += 1
            continue
        e = i + 1
        ep, st = o[e], stp[i]
        if not np.isfinite(ep) or ep <= 0 or (np.isfinite(st) and st >= ep):
            i += 1
            continue
        xi = xp = why = None
        j = e
        while j < n:
            if np.isfinite(st) and l[j] <= st:
                xi, xp, why = j, min(o[j], st), "stop"
                break
            if j - e + 1 >= max_hold:
                xi, xp, why = j, c[j], "time"
                break
            if ext[j]:
                if j + 1 < n:
                    xi, xp, why = j + 1, o[j + 1], "rule"
                else:
                    xi, xp, why = j, c[j], "rule"
                break
            j += 1
        if xi is None:
            open_trade = {"signal_i": i, "entry_i": e, "entry": ep, "stop": st if np.isfinite(st) else None}
            break
        ret = (xp * (1 - COST)) / (ep * (1 + COST)) - 1
        trades.append({"signal_i": i, "entry_i": e, "exit_i": xi, "entry": ep, "exit": xp,
                       "ret": ret, "hold": max(1, xi - e), "why": why})
        i = max(xi, i + 1)
    return trades, open_trade


def _baseline(c: np.ndarray, H: int, cache: dict):
    """Average return and win-probability of holding this stock for H days from a random day."""
    if H in cache:
        return cache[H]
    if H <= 0 or H >= len(c) - 1:
        cache[H] = (np.nan, np.nan)
    else:
        f = c[H:] / c[:-H] - 1
        cache[H] = (float(np.nanmean(f)), float(np.nanmean(f > 0)))
    return cache[H]


def _stats(rows: list) -> dict:
    if not rows:
        return {"n": 0}
    r = np.array([x["ret"] for x in rows])
    ex = np.array([x["excess"] for x in rows])
    bw = np.array([x["base_win"] for x in rows])
    hold = np.array([x["hold"] for x in rows])
    wins, losses = r[r > 0], r[r <= 0]
    pf = float(wins.sum() / -losses.sum()) if losses.sum() < 0 else None
    se = ex.std(ddof=1) / math.sqrt(len(ex)) if len(ex) > 1 else np.nan
    return {
        "n": int(len(r)),
        "win_rate": round(100 * float((r > 0).mean()), 1),
        "base_win_rate": round(100 * float(np.nanmean(bw)), 1),
        "avg_ret": round(100 * float(r.mean()), 2),
        "median_ret": round(100 * float(np.median(r)), 2),
        "avg_win": round(100 * float(wins.mean()), 2) if len(wins) else None,
        "avg_loss": round(100 * float(losses.mean()), 2) if len(losses) else None,
        "profit_factor": round(pf, 2) if pf else None,
        "avg_hold_days": round(float(hold.mean()), 1),
        "avg_excess": round(100 * float(np.nanmean(ex)), 2),
        "t_excess": round(float(np.nanmean(ex) / se), 2) if se and np.isfinite(se) and se > 0 else None,
    }


# ── universe research job ────────────────────────────────────────────────────────
def _download(tickers):
    return yf.download(tickers, start=START, interval="1d", auto_adjust=True,
                       group_by="ticker", progress=False, threads=True)


def _run(us: list, uk: list):
    try:
        idx = _download(["SPY", "ISF.L"])
        idx_close = {"us": _clean(idx["SPY"])["Close"], "uk": _clean(idx["ISF.L"])["Close"]}
        rows = {k: [] for k in STRATEGIES}
        per_stock = {k: [] for k in STRATEGIES}
        universe = [(t, "us") for t in us] + [(t, "uk") for t in uk]
        _state.update(total=len(universe), progress=0)
        used = {"us": 0, "uk": 0}
        for b in range(0, len(universe), 40):
            batch = universe[b:b + 40]
            try:
                df_all = _download([t for t, _ in batch])
            except Exception:
                df_all = None
            for t, mk in batch:
                _state["progress"] += 1
                if df_all is None:
                    continue
                try:
                    raw = df_all[t] if isinstance(df_all.columns, pd.MultiIndex) else df_all
                    px = _clean(raw)
                except Exception:
                    continue
                if px is None or len(px) < 400:
                    continue
                used[mk] += 1
                ind = indicators(px, idx_close[mk])
                c = px["Close"].values.astype(float)
                cache = {}
                years = len(px) / 252
                regime = ind["regime"].values
                dates = px.index
                for key in STRATEGIES:
                    try:
                        trades, _ = simulate(px, signals(key, px, ind))
                    except Exception as e:
                        print(f"[STRATEGY LAB] {t} {key}: {e}", flush=True)
                        continue
                    exs = []
                    for tr in trades:
                        bm, bwin = _baseline(c, tr["hold"], cache)
                        row = {"ret": tr["ret"], "hold": tr["hold"], "excess": tr["ret"] - bm,
                               "base_win": bwin, "mk": mk,
                               "post": dates[tr["entry_i"]].strftime("%Y-%m-%d") >= SPLIT_DATE,
                               "regime": bool(regime[tr["signal_i"]])}
                        rows[key].append(row)
                        exs.append(row["excess"])
                    if trades:
                        logsum = float(np.sum(np.log1p([x["ret"] for x in trades])))
                        exposure = sum(x["hold"] for x in trades) / max(1, len(px) - 252)
                        bh = c[-1] / c[252] if len(c) > 260 else np.nan
                        yrs = (len(px) - 252) / 252
                        per_stock[key].append({
                            "n": len(trades), "mean_excess": float(np.nanmean(exs)),
                            "cagr": math.exp(logsum / yrs) - 1 if yrs > 0 else np.nan,
                            "bh_cagr": bh ** (1 / yrs) - 1 if yrs > 0 and bh == bh else np.nan,
                            "exposure": exposure})
            del df_all

        out = {"version": VERSION, "generated_at": datetime.utcnow().isoformat() + "Z",
               "universe": used, "start": START, "split_date": SPLIT_DATE, "cost_per_side_pct": COST * 100,
               "notes": [
                   "Excess = trade return minus the stock's average return over a random holding period of the same length.",
                   "Base win rate = how often a random holding period of the same length was positive in the same stock.",
                   "Universe = today's S&P 500 + FTSE 100 members (survivorship bias flatters all results, incl. the baseline).",
                   "t_excess treats trades as independent; overlapping trades across stocks mean true confidence is lower."],
               "strategies": {}}
        for key, meta in STRATEGIES.items():
            R = rows[key]
            ps = [p for p in per_stock[key] if p["n"] >= 5]
            out["strategies"][key] = {
                **meta,
                "all": _stats(R),
                "with_regime": _stats([x for x in R if x["regime"]]),
                "against_regime": _stats([x for x in R if not x["regime"]]),
                "pre_split": _stats([x for x in R if not x["post"]]),
                "post_split": _stats([x for x in R if x["post"]]),
                "us": _stats([x for x in R if x["mk"] == "us"]),
                "uk": _stats([x for x in R if x["mk"] == "uk"]),
                "stocks_with_5plus_trades": len(ps),
                "pct_stocks_positive_excess": round(100 * float(np.mean([p["mean_excess"] > 0 for p in ps])), 1) if ps else None,
                "median_cagr": round(100 * float(np.nanmedian([p["cagr"] for p in per_stock[key]])), 2) if per_stock[key] else None,
                "median_bh_cagr": round(100 * float(np.nanmedian([p["bh_cagr"] for p in per_stock[key]])), 2) if per_stock[key] else None,
                "median_exposure_pct": round(100 * float(np.nanmedian([p["exposure"] for p in per_stock[key]])), 1) if per_stock[key] else None,
            }
        with open(RESULTS_FILE, "w") as f:
            json.dump(out, f)
        _state.update(finished=datetime.utcnow().isoformat() + "Z", error=None)
    except Exception as e:
        import traceback
        traceback.print_exc()
        _state["error"] = str(e)
    finally:
        _state["running"] = False


def start_job(us: list, uk: list) -> dict:
    with _lock:
        if _state["running"]:
            return {"status": "already_running", **_state}
        _state.update(running=True, progress=0, total=0, started=datetime.utcnow().isoformat() + "Z",
                      finished=None, error=None)
    threading.Thread(target=_run, args=(list(us), list(uk)), daemon=True).start()
    return {"status": "started"}


def status() -> dict:
    return dict(_state)


def results() -> dict:
    try:
        with open(RESULTS_FILE) as f:
            return json.load(f)
    except Exception:
        return {"error": "no results yet — run the job first"}
