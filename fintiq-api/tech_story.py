"""
Deep Dive · Technical · "Stock Story" — descriptive, fact-based picture of a stock's price behaviour.

Answers: how has the stock behaved historically, where is it now, what is the market
saying about it, and how does the price trend line up with the business fundamentals.
Everything here is computed from price/volume history (Yahoo Finance, adjusted) and
company data; nothing is a forecast. Wording on the page is descriptive (FCA-safe).

Public entry point: build_story(full_df, info, ticker, mom_quantiles, earnings_date)
"""
import math, time
from datetime import datetime

import numpy as np
import pandas as pd
import yfinance as yf

_SECTOR_ETF = {
    "Technology": "XLK", "Financial Services": "XLF", "Healthcare": "XLV",
    "Consumer Cyclical": "XLY", "Consumer Defensive": "XLP", "Energy": "XLE",
    "Industrials": "XLI", "Basic Materials": "XLB", "Real Estate": "XLRE",
    "Utilities": "XLU", "Communication Services": "XLC",
}
_PERIODS = [("1M", 21), ("3M", 63), ("6M", 126), ("1Y", 252), ("3Y", 756), ("5Y", 1260)]
_ref_cache: dict = {}
_REF_TTL = 6 * 3600


def _num(x, nd=2):
    try:
        f = float(x)
        return None if (f != f or f in (float("inf"), float("-inf"))) else round(f, nd)
    except Exception:
        return None


def _ref_close(sym: str) -> pd.Series:
    """Adjusted daily closes for an index/sector ETF, cached 6h."""
    hit = _ref_cache.get(sym)
    if hit and time.time() - hit[0] < _REF_TTL:
        return hit[1]
    try:
        s = yf.Ticker(sym).history(period="max", auto_adjust=True)["Close"].dropna()
        ix = pd.to_datetime(s.index)
        if ix.tz is not None:
            ix = ix.tz_localize(None)
        s.index = ix.normalize()
    except Exception:
        s = pd.Series(dtype=float)
    _ref_cache[sym] = (time.time(), s)
    return s


def _ret(c: pd.Series, n: int):
    return None if len(c) <= n else float(c.iloc[-1] / c.iloc[-1 - n] - 1)


# ── trend ────────────────────────────────────────────────────────────────────────
def _trend(c: pd.Series) -> dict:
    sma50, sma200 = c.rolling(50).mean(), c.rolling(200).mean()
    p, m50, m200 = float(c.iloc[-1]), sma50.iloc[-1], sma200.iloc[-1]
    if m200 != m200:
        daily = "Insufficient data"
    elif p > m200 and m50 > m200 and p > m50:
        daily = "Uptrend"
    elif p < m200 and m50 < m200 and p < m50:
        daily = "Downtrend"
    else:
        daily = "Sideways / mixed"

    w = c.resample("W-FRI").last().dropna()
    stage, stage_note = None, None
    if len(w) >= 40:
        ma30 = w.rolling(30).mean()
        slope = float(ma30.iloc[-1] / ma30.iloc[-5] - 1)          # 4-week change of the 30-week MA
        above = float(w.iloc[-1]) > float(ma30.iloc[-1])
        prior = float(ma30.iloc[-1] / ma30.iloc[-27] - 1) if len(ma30.dropna()) >= 27 else 0.0
        flat = abs(slope) < 0.005
        if above and slope > 0.005:
            stage, stage_note = 2, "Advancing — price above a rising 30-week average"
        elif (not above) and slope < -0.005:
            stage, stage_note = 4, "Declining — price below a falling 30-week average"
        elif flat and prior > 0.10:
            stage, stage_note = 3, "Topping / range after an advance — 30-week average flattening"
        elif flat and prior < -0.10:
            stage, stage_note = 1, "Basing after a decline — 30-week average flattening"
        elif above:
            stage, stage_note = None, "Transition — price back above a still-falling or flat 30-week average"
        else:
            stage, stage_note = None, "Transition — price dipped below a still-rising or flat 30-week average"

    try:
        m = c.resample("ME").last().dropna()          # pandas ≥ 2.2
    except (ValueError, KeyError):
        m = c.resample("M").last().dropna()           # older pandas
    monthly = None
    if len(m) >= 11:
        ma10 = m.rolling(10).mean()
        monthly = "Above 10-month average (long-term uptrend)" if float(m.iloc[-1]) > float(ma10.iloc[-1]) \
            else "Below 10-month average (long-term downtrend)"
    return {
        "daily": daily, "weekly_stage": stage, "weekly_note": stage_note, "monthly": monthly,
        "pct_vs_sma50": _num((p / m50 - 1) * 100, 1) if m50 == m50 else None,
        "pct_vs_sma200": _num((p / m200 - 1) * 100, 1) if m200 == m200 else None,
        "overall": "up" if daily == "Uptrend" else ("down" if daily == "Downtrend" else "sideways"),
    }


# ── risk profile ─────────────────────────────────────────────────────────────────
def _drawdowns(c: pd.Series) -> dict:
    v = c.values.astype(float)
    peak = np.maximum.accumulate(v)
    dd = v / peak - 1
    eps, in_dd, start, trough = [], False, 0, 0
    for i in range(len(v)):
        if dd[i] < 0 and not in_dd:
            in_dd, start, trough = True, max(i - 1, 0), i
        if in_dd:
            if dd[i] < dd[trough]:
                trough = i
            if dd[i] >= 0:
                eps.append((start, trough, i)); in_dd = False
    if in_dd:
        eps.append((start, trough, None))
    d = c.index
    top = sorted([e for e in eps if dd[e[1]] <= -0.10], key=lambda e: dd[e[1]])[:3]
    episodes = []
    for s, t, r in top:
        episodes.append({
            "peak": d[s].strftime("%Y-%m-%d"), "trough": d[t].strftime("%Y-%m-%d"),
            "depth_pct": _num(dd[t] * 100, 1),
            "recovered": d[r].strftime("%Y-%m-%d") if r is not None else None,
            "months_to_recover": _num((r - t) / 21, 1) if r is not None else None,
        })
    return {"current_pct": _num(dd[-1] * 100, 1), "max_pct": _num(dd.min() * 100, 1),
            "worst": episodes, "history_from": d[0].strftime("%Y-%m-%d")}


def _risk(c: pd.Series, idx: pd.Series) -> dict:
    lr = np.log(c).diff().dropna()
    vol = lr.rolling(252).std() * math.sqrt(252)
    cur = vol.iloc[-1] if len(vol.dropna()) else np.nan
    pct = float((vol.dropna() < cur).mean() * 100) if cur == cur else None
    beta = None
    if len(idx):
        il = np.log(idx).diff()
        j = pd.concat([lr, il], axis=1, join="inner").dropna().iloc[-504:]
        if len(j) > 120 and j.iloc[:, 1].var() > 0:
            beta = float(j.iloc[:, 0].cov(j.iloc[:, 1]) / j.iloc[:, 1].var())
    return {"vol_1y_pct": _num(cur * 100, 1), "vol_percentile": _num(pct, 0), "beta_2y": _num(beta, 2),
            "drawdowns": _drawdowns(c)}


# ── entry context ────────────────────────────────────────────────────────────────
def _stretch(c: pd.Series) -> dict:
    sma200 = c.rolling(200).mean()
    dist = (c / sma200 - 1).dropna()
    if len(dist) < 300:
        return {}
    now = float(dist.iloc[-1])
    pct = float((dist < now).mean() * 100)
    edges = np.nanpercentile(dist.values, np.arange(10, 100, 10))
    b = int(np.searchsorted(edges, now))
    lo = -np.inf if b == 0 else edges[b - 1]
    hi = np.inf if b >= len(edges) else edges[b]
    cv = c.reindex(dist.index).values
    H = 63
    n = len(dist)
    mask = (dist.values >= lo) & (dist.values < hi)
    idx = np.where(mask[: n - H])[0]
    fwd_all = cv[H:] / cv[:-H] - 1
    fwd = cv[idx + H] / cv[idx] - 1 if len(idx) else np.array([])
    label = ("Very extended above trend" if pct >= 90 else "Extended above trend" if pct >= 70 else
             "Normal distance from trend" if pct >= 30 else "Below its usual trend level" if pct >= 10 else
             "Deeply below trend")
    return {
        "pct_vs_sma200": _num(now * 100, 1), "percentile": _num(pct, 0), "label": label,
        "similar_days": int(len(fwd)),
        "similar_fwd3m_median_pct": _num(np.median(fwd) * 100, 1) if len(fwd) else None,
        "similar_fwd3m_pos_pct": _num((fwd > 0).mean() * 100, 0) if len(fwd) else None,
        "all_fwd3m_median_pct": _num(np.median(fwd_all) * 100, 1),
        "all_fwd3m_pos_pct": _num((fwd_all > 0).mean() * 100, 0),
        "bucket_range_pct": [_num(lo * 100, 1) if np.isfinite(lo) else None, _num(hi * 100, 1) if np.isfinite(hi) else None],
    }


def _levels(df: pd.DataFrame) -> dict:
    h, l, c = df["High"].values, df["Low"].values, df["Close"].values
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    atr = float(pd.Series(tr).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]) if len(tr) else 0
    n, w = len(c), 5
    dates = df.index
    price = float(c[-1])
    LOOK = 756                                   # 3 years of daily bars
    start = max(w, n - LOOK)
    # 1) candidate zones from swing highs/lows (5 bars either side)
    piv = []
    for i in range(start, n - w):
        if h[i] == h[i - w:i + w + 1].max():
            piv.append(float(h[i]))
        if l[i] == l[i - w:i + w + 1].min():
            piv.append(float(l[i]))
    piv.sort()
    # zone half-width as a % of the level: about a third of a typical day's range, 0.8%–2%
    band_pct = min(max(0.35 * atr / price, 0.008), 0.02) if price else 0.012
    clusters = []
    for p in piv:
        if clusters and abs(p - float(np.mean(clusters[-1]))) <= band_pct * p:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    zones = []
    for cl in clusters:
        if len(cl) < 2:
            continue
        mid = float(np.mean(cl))
        zones.append((mid, mid * (1 - band_pct), mid * (1 + band_pct)))

    # 2) for every zone, replay the last 3 years: each separate visit into the zone is a "test";
    #    compare where price was 5 days before and 5 days after the visit.
    def visits(lo, hi):
        inz = (l[start:] <= hi) & (h[start:] >= lo)
        out, i, m = [], 0, len(inz)
        while i < m:
            if inz[i]:
                j = i
                while j + 1 < m and (inz[j + 1] or (j + 2 < m and inz[j + 2])):   # bridge 1-day gaps
                    j += 1
                out.append((start + i, start + j)); i = j + 1
            else:
                i += 1
        return out

    rows = []
    for mid, lo, hi in zones:
        held = rej = up = down = 0
        last_t = None
        for a, b in visits(lo, hi):
            last_t = dates[b]
            if a - 5 < 0 or b + 5 >= n:
                continue                          # too recent / too early to judge the outcome
            before_above = c[a - 5] > mid
            after_above = c[b + 5] > mid
            if before_above and after_above:
                held += 1                         # came down to the zone and bounced — acted as support
            elif not before_above and not after_above:
                rej += 1                          # rose to the zone and turned back — acted as resistance
            elif before_above:
                down += 1                         # broke down through it
            else:
                up += 1                           # broke up through it
        if held + rej >= 2:
            judged = held + rej + up + down
            ratio = (held + rej) / judged if judged else 0
            rows.append({"strength_label": "Strong" if ratio >= 0.7 else ("Moderate" if ratio >= 0.5 else "Weak"),
                         "reaction_pct": round(ratio * 100),
                         "price": _num(mid, 4), "low": _num(lo, 4), "high": _num(hi, 4),
                         "held": held, "rejected": rej, "broke_up": up, "broke_down": down,
                         "touches": held + rej, "visits": held + rej + up + down,
                         "last": last_t.strftime("%Y-%m-%d") if last_t is not None else None})
    # Pick the most significant zones (most reactions, then most recent) within ±60% of price,
    # dropping any zone that overlaps a stronger one already chosen; then order by distance.
    def pick(cands, near_first):
        cands = [r for r in cands if abs(r["price"] / price - 1) <= 0.60]
        cands.sort(key=lambda r: (r["held"] + r["rejected"], r["last"] or ""), reverse=True)
        chosen = []
        for r in cands:
            if any(not (r["high"] < z["low"] or r["low"] > z["high"]) for z in chosen):
                continue
            chosen.append(r)
            if len(chosen) == 3:
                break
        return sorted(chosen, key=lambda r: r["price"], reverse=not near_first)
    for r in rows:
        r["strength"] = r["held"] + r["rejected"]
    res = pick([r for r in rows if r["low"] > price], near_first=True)
    sup = pick([r for r in rows if r["high"] < price], near_first=False)
    last = df.iloc[-252:]
    return {
        "atr": _num(atr, 4), "atr_pct": _num(atr / price * 100, 2) if price else None,
        "support": sup, "resistance": res, "lookback": "3 years",
        "high_52w": _num(last["High"].max(), 4), "low_52w": _num(last["Low"].min(), 4),
    }


def _volume(df: pd.DataFrame) -> dict:
    c, v = df["Close"], df["Volume"].astype(float)
    last = df.iloc[-50:]
    chg = c.diff().iloc[-50:]
    upv, dnv = float(v.iloc[-50:][chg > 0].sum()), float(v.iloc[-50:][chg < 0].sum())
    ud = upv / dnv if dnv > 0 else None
    avg20, avg252 = float(v.iloc[-20:].mean()), float(v.iloc[-252:].mean())
    return {"updown_ratio_50d": _num(ud, 2),
            "label": None if ud is None else ("Accumulation — more volume on up days" if ud >= 1.2 else
                                              "Distribution — more volume on down days" if ud <= 0.8 else
                                              "Balanced volume"),
            "vol20_vs_1y": _num(avg20 / avg252, 2) if avg252 > 0 else None}


# ── relative strength, momentum rank, attribution ────────────────────────────────
def _relative(c: pd.Series, idx: pd.Series, sec: pd.Series, mom_q: list) -> dict:
    out = {"returns": []}
    for lab, n in _PERIODS:
        s = _ret(c, n)
        i = _ret(idx.reindex(c.index).ffill().dropna(), n) if len(idx) else None
        x = _ret(sec.reindex(c.index).ffill().dropna(), n) if len(sec) else None
        out["returns"].append({"period": lab, "stock": _num(s * 100 if s is not None else None, 1),
                               "index": _num(i * 100 if i is not None else None, 1),
                               "sector": _num(x * 100 if x is not None else None, 1)})
    if len(idx):
        j = pd.concat([c, idx], axis=1, join="inner").dropna()
        if len(j) > 80:
            rs = j.iloc[:, 0] / j.iloc[:, 1]
            sl = float(rs.iloc[-1] / rs.iloc[-51] - 1)
            out["rs_trend"] = "Outperforming the index (relative-strength line rising)" if sl > 0.02 else \
                "Underperforming the index (relative-strength line falling)" if sl < -0.02 else \
                "Moving in line with the index"
            out["rs_change_50d_pct"] = _num(sl * 100, 1)
    if len(c) > 253:
        r121 = float(c.iloc[-22] / c.iloc[-253] - 1)
        out["r12_1_pct"] = _num(r121 * 100, 1)
        if mom_q and len(mom_q) >= 11:
            q = np.array(mom_q, dtype=float)
            pct = float(np.interp(r121, q, np.linspace(0, 100, len(q))))
            out["momentum_percentile"] = _num(pct, 0)
            out["momentum_leader"] = bool(pct >= 80)
    return out


def _attribution(c: pd.Series, idx: pd.Series, sec: pd.Series, days=126) -> dict:
    if not len(idx):
        return {}
    df = pd.concat([np.log(c).diff(), np.log(idx).diff()], axis=1, join="inner")
    cols = ["s", "m"]
    if len(sec):
        df = pd.concat([df, np.log(sec).diff()], axis=1, join="inner")
        cols.append("x")
    df.columns = cols
    df = df.dropna().iloc[-252:]
    if len(df) < 150:
        return {}
    y = df["s"].values
    X = [np.ones(len(df)), df["m"].values]
    if "x" in df:
        X.append((df["x"] - df["m"]).values)          # sector move beyond the market
    X = np.column_stack(X)
    coef, *_ = np.linalg.lstsq(X, y, rcond=None)
    win = df.iloc[-days:]
    total = float(win["s"].sum())
    market = float(coef[1] * win["m"].sum())
    sector = float(coef[2] * (win["x"] - win["m"]).sum()) if "x" in df else None
    company = total - market - (sector or 0.0)
    return {"window_days": days, "total_pct": _num((math.exp(total) - 1) * 100, 1),
            "market_pts": _num(market * 100, 1), "sector_pts": _num(sector * 100, 1) if sector is not None else None,
            "company_pts": _num(company * 100, 1),
            "beta_market": _num(coef[1], 2), "beta_sector": _num(coef[2], 2) if "x" in df else None,
            "note": "Approximate split of the last ~6 months' move using a 1-year regression on the index"
                    + (" and sector ETF" if "x" in df else "") + " (log-return points; parts add up to the total)."}


# ── fundamentals vs price ────────────────────────────────────────────────────────
def _fmt_big(v, cur):
    sym = {"USD": "$", "GBP": "£", "EUR": "€"}.get((cur or "").upper(), "")
    a, s = abs(v), "-" if v < 0 else ""
    for d, u in ((1e12, "tn"), (1e9, "bn"), (1e6, "m")):
        if a >= d:
            return f"{s}{sym}{a / d:.1f}{u}"
    return f"{s}{sym}{a:,.0f}"


def _fund_check(info: dict) -> dict:
    g = lambda k: info.get(k)
    cur = info.get("financialCurrency") or info.get("currency")
    pct = lambda v: f"{v * 100:.1f}%"
    pctg = lambda v: f"{v * 100:+.1f}%"
    checks = [
        ("Operating margin above 10%", "operating margin", g("operatingMargins"), lambda v: v > 0.10, pct),
        ("Return on equity above 12%", "return on equity", g("returnOnEquity"), lambda v: v > 0.12, pct),
        ("Positive free cash flow", "free cash flow", g("freeCashflow"), lambda v: v > 0, lambda v: _fmt_big(v, cur)),
        ("Revenue growing (latest quarter, year on year)", "revenue growth", g("revenueGrowth"), lambda v: v > 0, pctg),
        ("Earnings growing (latest quarter, year on year)", "earnings growth", g("earningsGrowth"), lambda v: v > 0, pctg),
        ("Debt below 1× equity", "debt/equity", g("debtToEquity"), lambda v: v < 100, lambda v: f"{v / 100:.2f}×"),
        ("Current ratio above 1", "current ratio", g("currentRatio"), lambda v: v > 1, lambda v: f"{v:.2f}"),
        ("Profitable (net margin above 0)", "net margin", g("profitMargins"), lambda v: v > 0, pct),
    ]
    items, passed, avail = [], 0, 0
    for name, label, val, fn, fmt in checks:
        if val is None:
            items.append({"check": name, "label": label, "pass": None, "value": None}); continue
        try:
            v = float(val)
            ok = bool(fn(v))
            shown = fmt(v)
        except Exception:
            items.append({"check": name, "label": label, "pass": None, "value": None}); continue
        avail += 1; passed += ok
        items.append({"check": name, "label": label, "pass": ok, "value": shown})
    if avail < 5:
        grade = "insufficient"
    else:
        r = passed / avail
        grade = "strong" if r >= 0.75 else ("weak" if r <= 0.40 else "mixed")
    return {"grade": grade, "passed": passed, "available": avail, "items": items,
            "note": "Quick screen from Yahoo Finance company data — see the Business Analysis section for the full picture."}


_MATRIX = {
    ("strong", "up"): ("aligned_positive", "Aligned — business quality and price trend point the same way",
                       "The fundamentals screen well and the price is in an uptrend: the market currently appears to be rewarding the business. The open questions are price and timing — see Valuation and the entry context below."),
    ("strong", "down"): ("disagreement", "Market disagrees with the numbers",
                         "The fundamentals screen well but the price is in a downtrend. Either the market is pricing a risk that the reported numbers don't show yet (check Catalysts and Business Analysis), or the price has fallen further than the business justifies (check Valuation). The breakdown below shows how much of the fall came from the market, the sector and the company itself."),
    ("weak", "up"): ("running_ahead", "Price running ahead of the numbers",
                     "The price is rising even though the reported fundamentals screen weak. Common reasons include expectations of a turnaround, a sector-wide rally lifting all boats, speculative or momentum buying, takeover interest, or short sellers covering. The breakdown below shows how much of the rise came from the market, the sector and the company itself — a mostly sector- or market-driven rise is more fragile."),
    ("weak", "down"): ("aligned_negative", "Aligned — weak numbers and a falling price",
                       "Both the fundamentals and the price trend are weak; the market appears to agree with the numbers. A recovery would usually need evidence of improvement in results first."),
}


def _matrix(fund_grade: str, trend: str) -> dict:
    if fund_grade == "insufficient":
        return {"key": "unknown", "title": "Not enough fundamental data", "text": "Yahoo Finance has too few fundamental fields for this company to compare with the price trend."}
    if trend == "sideways" or fund_grade == "mixed":
        return {"key": "neutral", "title": "No clear signal either way",
                "text": f"Fundamentals screen {fund_grade} and the price trend is {('sideways' if trend == 'sideways' else ('an uptrend' if trend == 'up' else 'a downtrend'))}. Neither side gives a strong read on the other."}
    k, t, x = _MATRIX[(fund_grade, trend)]
    return {"key": k, "title": t, "text": x}


def _market_view(info: dict, price: float) -> dict:
    tm = info.get("targetMeanPrice")
    if tm and price and tm / price > 20:        # LSE targets are quoted in pence; prices here are in pounds
        tm = tm / 100
    return {
        "analyst_target_mean": _num(tm, 2),
        "analyst_upside_pct": _num((tm / price - 1) * 100, 1) if tm and price else None,
        "analyst_count": info.get("numberOfAnalystOpinions"),
        "recommendation": info.get("recommendationKey"),
        "short_pct_float": _num((info.get("shortPercentOfFloat") or 0) * 100, 1) if info.get("shortPercentOfFloat") else None,
        "inst_pct": _num((info.get("heldPercentInstitutions") or 0) * 100, 1) if info.get("heldPercentInstitutions") else None,
    }


_NEXT = {
    "disagreement": [
        "Catalysts — is there news (guidance cut, regulation, competition, a lost customer) behind the company-specific part of the fall?",
        "Business Analysis — are margins or growth starting to turn in the latest quarter, or in management's guidance?",
        "Valuation — after the fall, is the price below the DCF value, or was the stock previously priced for perfection?",
        "Entry context (below) — how stretched is the price versus its own trend, and what happened in similar past positions?",
    ],
    "running_ahead": [
        "Catalysts — what story is driving the rise (turnaround, new product, takeover talk)?",
        "Business Analysis — is there early evidence for that story in the latest numbers or guidance?",
        "Risk & Position Sizing — how far could it fall if the story disappoints (volatility, past drawdowns)?",
        "The breakdown above — a rise driven mostly by the market or sector can reverse when that mood changes.",
    ],
    "aligned_positive": [
        "Valuation — is the good news already in the price?",
        "Entry context (below) — is the price stretched far above its trend?",
        "Catalysts — upcoming events (results date) that could change the picture.",
    ],
    "aligned_negative": [
        "Business Analysis — any sign the numbers are starting to improve?",
        "Catalysts — is there a credible turnaround trigger?",
        "Risk profile (below) — past drawdowns and how long recoveries took.",
    ],
    "neutral": [
        "Trend across timeframes (below) — which way is the weekly stage leaning?",
        "Business Analysis and Valuation for the deciding view.",
    ],
}


def _narrative(fund: dict, trend: dict, rel: dict, attr: dict, info: dict, idx_name: str, key: str) -> list:
    pts = []
    # 1 · the business on reported numbers
    if fund.get("grade") != "insufficient":
        good = [i for i in fund["items"] if i["pass"] is True]
        bad = [i for i in fund["items"] if i["pass"] is False]
        t = f"{fund['passed']} of {fund['available']} quick checks pass"
        if good:
            t += " — " + ", ".join(f"{i['label']} {i['value']}" for i in good[:5])
        if bad:
            t += ". Weak spots: " + ", ".join(f"{i['label']} {i['value']}" for i in bad[:3])
        pts.append({"h": "The business, on its latest reported numbers", "t": t + "."})

    # 2 · what the price is doing
    r6 = next((r for r in rel.get("returns", []) if r["period"] == "6M"), None)
    if r6 and r6.get("stock") is not None:
        s = r6["stock"]
        t = f"Over the last 6 months the share price {'rose' if s >= 0 else 'fell'} {abs(s):.0f}%"
        if r6.get("index") is not None:
            t += f", against {r6['index']:+.0f}% for the {idx_name}"
        if r6.get("sector") is not None:
            t += f" and {r6['sector']:+.0f}% for its sector"
        t += f". The daily trend is {(trend.get('daily') or '—').lower()}"
        if trend.get("weekly_note"):
            t += f" and on the weekly chart it is {trend['weekly_note'][0].lower() + trend['weekly_note'][1:]}"
        pts.append({"h": "What the price is doing", "t": t + "."})

    # 3 · where the move came from
    if attr and attr.get("total_pct") is not None:
        parts = {"market": attr.get("market_pts"), "sector": attr.get("sector_pts"), "company": attr.get("company_pts")}
        parts = {k: v for k, v in parts.items() if v is not None}
        dom = max(parts, key=lambda k: abs(parts[k])) if parts else None
        t = (f"Splitting the {attr['total_pct']:+.0f}% move: about {parts.get('market', 0):+.0f} points came with the overall market "
             f"(this stock has typically moved about {attr.get('beta_market') or 0:.1f}× the market)")
        if "sector" in parts:
            t += f", {parts['sector']:+.0f} points from its sector beyond the market"
        t += f", and {parts.get('company', 0):+.0f} points were specific to the company. "
        t += {"company": "The largest share is company-specific — investors are re-pricing this business itself, not just its industry. The cause usually sits in recent news, guidance or results.",
              "sector": "The largest share came from its sector — the whole industry is being re-priced and this company is moving with it.",
              "market": "The largest share came with the overall market — broad market mood, more than the company itself, is driving the price."}.get(dom, "")
        pts.append({"h": "Where the move came from", "t": t})

    # 4 · how the market is pricing the future
    tpe, fpe = info.get("trailingPE"), info.get("forwardPE")
    bits = []
    try:
        if tpe and fpe and tpe > 0 and fpe > 0:
            if fpe > tpe * 1.1:
                bits.append(f"The forward P/E ({fpe:.0f}) is higher than the trailing P/E ({tpe:.0f}), which means analysts expect earnings over the next year to be lower than the last 12 months — the market may be looking past today's strong numbers")
            elif fpe < tpe * 0.9:
                bits.append(f"The forward P/E ({fpe:.0f}) is below the trailing P/E ({tpe:.0f}), which means analysts still expect earnings to grow")
            else:
                bits.append(f"Forward and trailing P/E are similar ({fpe:.0f} vs {tpe:.0f}): analysts expect earnings to be broadly flat")
    except Exception:
        pass
    sp = info.get("shortPercentOfFloat")
    if sp and sp > 0.05:
        bits.append(f"{sp * 100:.0f}% of the tradable shares are sold short — a meaningful group of investors is positioned for further falls")
    if bits:
        pts.append({"h": "How the market is pricing the future",
                    "t": ". ".join(bits) + ". Reported numbers look backwards; prices look forwards — a gap between them usually means the market expects the numbers to change."})
    return pts


def _events(full: pd.DataFrame, earnings_hist=None, bars=1260) -> list:
    """Chart markers: past earnings dates + the biggest opening gaps (≥6%) over the last ~5 years."""
    d = full.iloc[-bars:]
    start = d.index[0]
    ev = []
    edays = set()
    for e in (earnings_hist or []):
        try:
            ed = pd.Timestamp(e).tz_localize(None) if pd.Timestamp(e).tzinfo else pd.Timestamp(e)
        except Exception:
            continue
        if ed.normalize() >= start and ed.normalize() <= d.index[-1]:
            k = ed.strftime("%Y-%m-%d")
            if k not in edays:
                edays.add(k)
                ev.append({"date": k, "kind": "earnings"})
    gap = (d["Open"] / d["Close"].shift(1) - 1).dropna()
    big = gap[gap.abs() >= 0.06].abs().sort_values(ascending=False).head(10).index
    for ix in big:
        g = float(gap.loc[ix])
        k = ix.strftime("%Y-%m-%d")
        prev = d.index[d.index.get_loc(ix) - 1].strftime("%Y-%m-%d")
        ev.append({"date": k, "kind": "gap_up" if g > 0 else "gap_down", "pct": round(g * 100, 1),
                   "on_earnings": (k in edays) or (prev in edays)})
    return sorted(ev, key=lambda x: x["date"])


def _safe_events(full, earnings_hist):
    try:
        return _events(full, earnings_hist)
    except Exception as e:
        print(f"[TECH STORY] events: {e}", flush=True)
        return []


def clean_glitches(df: pd.DataFrame) -> pd.DataFrame:
    """Drop history before the last impossible one-day jump (Yahoo pence/pound or share-basis glitches,
    common in old LSE data) so drawdowns and long-term stats aren't distorted."""
    if df is None or len(df) < 3:
        return df
    r = df["Close"].pct_change()
    # e.g. SHEL.L shows a −70% one-day "fall" in July 1997 (unadjusted share-basis change)
    bad = (r > 1.5) | (r < -0.6)
    if bad.any():
        df = df.loc[bad[bad].index[-1]:].iloc[1:]
    return df


# ── public ───────────────────────────────────────────────────────────────────────
def build_story(full: pd.DataFrame, info: dict, ticker: str, mom_quantiles=None, earnings_date=None,
                earnings_hist=None) -> dict:
    """full: adjusted daily OHLCV (already in pounds for LSE), tz-naive DatetimeIndex."""
    full = full.copy()
    full.index = pd.to_datetime(full.index).tz_localize(None).normalize() if getattr(full.index, "tz", None) is not None \
        else pd.to_datetime(full.index).normalize()
    c = full["Close"].astype(float)
    uk = ticker.upper().endswith(".L")
    idx_sym = "^FTSE" if uk else "SPY"
    sec_sym = None if uk else _SECTOR_ETF.get(info.get("sector") or "")
    idx = _ref_close(idx_sym)
    sec = _ref_close(sec_sym) if sec_sym else pd.Series(dtype=float)
    price = float(c.iloc[-1])

    trend = _trend(c)
    fund = _fund_check(info or {})
    rel = _relative(c, idx, sec, (mom_quantiles or {}).get("uk" if uk else "us"))
    attr = _attribution(c, idx, sec)
    matrix = _matrix(fund["grade"], trend["overall"])
    try:
        matrix["points"] = _narrative(fund, trend, rel, attr, info or {}, "FTSE 100" if uk else "S&P 500", matrix["key"])
    except Exception as e:
        matrix["points"] = []
        print(f"[TECH STORY] narrative {ticker}: {e}", flush=True)
    matrix["checks_next"] = _NEXT.get(matrix["key"], [])
    story = {
        "as_of": full.index[-1].strftime("%Y-%m-%d"),
        "history_start": full.index[0].strftime("%Y-%m-%d"),
        "benchmarks": {"index": "FTSE 100 (price index)" if uk else "S&P 500 (SPY)", "sector": sec_sym,
                       "sector_name": info.get("sector")},
        "trend": trend,
        "relative": rel,
        "risk": _risk(c, idx),
        "stretch": _stretch(c),
        "levels": _levels(full),
        "volume": _volume(full),
        "attribution": attr,
        "fundamentals": fund,
        "matrix": matrix,
        "market_view": _market_view(info or {}, price),
        "earnings_date": earnings_date,
        "events": _safe_events(full, earnings_hist),
        "sources": "Yahoo Finance daily prices (split/dividend adjusted, ~15 min delayed) and company data; "
                   "index: " + ("FTSE 100" if uk else "SPY") + (f"; sector ETF: {sec_sym}" if sec_sym else ""),
    }
    return story


def chart_payload(full: pd.DataFrame, daily_bars=1260) -> dict:
    """Compact OHLCV arrays for the pro chart: last ~5y daily + full-history weekly."""
    def pack(df):
        return {"t": [d.strftime("%Y-%m-%d") for d in df.index],
                "o": [_num(x, 4) for x in df["Open"]], "h": [_num(x, 4) for x in df["High"]],
                "l": [_num(x, 4) for x in df["Low"]], "c": [_num(x, 4) for x in df["Close"]],
                "v": [int(x) if x == x else 0 for x in df["Volume"]]}
    full = full.copy()
    full.index = pd.to_datetime(full.index).tz_localize(None) if getattr(full.index, "tz", None) is not None \
        else pd.to_datetime(full.index)
    d = full.iloc[-daily_bars:]
    w = full.resample("W-FRI").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last",
                                    "Volume": "sum"}).dropna(subset=["Close"])
    return {"daily": pack(d), "weekly": pack(w)}
