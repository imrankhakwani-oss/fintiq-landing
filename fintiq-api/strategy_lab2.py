"""
Fintiq Strategy Lab — Round 2 (Phase B research for the Deep Dive Playbook).

Four strategies, rules fixed in advance (no tuning), each judged by the yardstick
that matches what the strategy claims to do:

 1. Momentum Leader  — cross-sectional: each month-end rank stocks by 12-1 month return
    within their market; Leader = top 20% AND close > 200-day SMA.
    Judged as (a) an equal-weight monthly portfolio vs the equal-weight universe and the
    index, and (b) per pick: next-3-month return minus the universe average.
 2. Trend Guard      — in while close > 200-day SMA (enter next day), out after two closes
    below. Judged on drawdown / risk-adjusted return vs buy-and-hold of the same stock,
    per stock and as an equal-weight portfolio.
 3. Dip in a Leader  — RSI(2) < 10 or IBS < 0.15, only in Leaders (and above the 200-day).
    Enter next open; exit next open after a close above the prior day's high, max 10 days.
    Judged vs random entry in the same stock AND vs simply holding Leaders for the same length.
 4. Fintiq Quality Momentum (US only, point-in-time fundamentals from SEC EDGAR filings):
    Quality = Piotroski F ≥ 7, ROIC proxy > 12%, free cash flow > 0 (from the latest 10-K
    already filed at the time); Momentum = top 30% (and above 200-day).
    Judged as a monthly portfolio vs momentum-only and the universe, and per pullback entry
    (low within 2% of the 50-day SMA, close back above it) vs random and vs holding QM stocks.

Period: 2004 → today. Design window 2005–2018 vs out-of-sample 2019–today reported separately.
Costs 0.10% per side. Universe = today's S&P 500 + FTSE 100 (survivorship bias flatters all
results, including the baselines). Data: Yahoo Finance (adjusted) + SEC EDGAR companyfacts.
"""
import os, json, math, time, threading, traceback
from datetime import datetime, date

import numpy as np
import pandas as pd
import requests
import yfinance as yf

VERSION = "sl2"
COST = 0.001
START = "2004-01-01"
SPLIT = pd.Timestamp("2019-01-01")
DATA_DIR = "/data" if os.path.isdir("/data") else "/tmp"
RESULTS_FILE = f"{DATA_DIR}/strategy_lab2_results.json"
FUND_CACHE = f"{DATA_DIR}/sl2_fundamentals.json"
UA = os.environ.get("EDGAR_USER_AGENT", "fintiq-research bot@fintiq.uk")

_state = {"running": False, "stage": None, "note": None, "started": None, "finished": None, "error": None}
_lock = threading.Lock()


# ══ helpers ══════════════════════════════════════════════════════════════════════
def _r(x, nd=2):
    try:
        f = float(x)
        return None if (f != f or f in (float("inf"), float("-inf"))) else round(f, nd)
    except Exception:
        return None


def _series_stats(r: pd.Series, per_year: int) -> dict:
    """Stats for a periodic return series (monthly → 12, daily → 252)."""
    r = r.dropna()
    if len(r) < 6:
        return {"n": int(len(r))}
    eq = (1 + r).cumprod()
    yrs = len(r) / per_year
    cagr = eq.iloc[-1] ** (1 / yrs) - 1 if yrs > 0 and eq.iloc[-1] > 0 else np.nan
    vol = r.std() * math.sqrt(per_year)
    dd = (eq / eq.cummax() - 1).min()
    return {"n": int(len(r)), "cagr_pct": _r(cagr * 100), "vol_pct": _r(vol * 100),
            "sharpe": _r(r.mean() / r.std() * math.sqrt(per_year)) if r.std() > 0 else None,
            "max_dd_pct": _r(dd * 100)}


def _split(r: pd.Series):
    return r[r.index < SPLIT], r[r.index >= SPLIT]


def _month_ends(idx: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = pd.Series(idx, index=idx)
    return pd.DatetimeIndex(s.groupby([idx.year, idx.month]).max().values)


# ══ prices ═══════════════════════════════════════════════════════════════════════
def _download_panel(tickers: list, label: str) -> dict:
    frames = {k: [] for k in ("Open", "High", "Low", "Close")}
    for b in range(0, len(tickers), 50):
        chunk = tickers[b:b + 50]
        try:
            df = yf.download(chunk, start=START, interval="1d", auto_adjust=True,
                             group_by="column", progress=False, threads=True)
        except Exception:
            continue
        for k in frames:
            try:
                x = df[k]
                if isinstance(x, pd.Series):
                    x = x.to_frame(chunk[0])
                frames[k].append(x.astype("float32"))
            except Exception:
                pass
        _state["note"] = f"{label} prices {min(b + 50, len(tickers))}/{len(tickers)}"
    if not frames["Close"]:
        return {}
    P = {}
    for k, v in frames.items():
        d = pd.concat(v, axis=1)
        d = d.loc[:, ~d.columns.duplicated()]
        d.index = pd.to_datetime(d.index).tz_localize(None) if getattr(d.index, "tz", None) is not None else pd.to_datetime(d.index)
        P[k] = d
    cols = P["Close"].columns
    P = {k: v.reindex(columns=cols) for k, v in P.items()}
    c = P["Close"]
    r = c / c.shift(1) - 1
    bad = (r > 1.5) | (r < -0.6)
    for col in cols[bad.any().values]:
        last = bad.index[bad[col].values][-1]
        for k in P:
            P[k].loc[:last, col] = np.nan
    keep = P["Close"].notna().sum() >= 400
    return {k: v.loc[:, keep] for k, v in P.items()}


def _bench(sym: str) -> pd.Series:
    try:
        s = yf.Ticker(sym).history(start=START, auto_adjust=True)["Close"].dropna()
        ix = pd.to_datetime(s.index)
        s.index = ix.tz_localize(None) if ix.tz is not None else ix
        return s
    except Exception:
        return pd.Series(dtype=float)


# ══ shared signals ═══════════════════════════════════════════════════════════════
def _leaders(P: dict, top: float):
    """Month-end leader flags (DataFrame bool at month-ends) + ranks."""
    c = P["Close"]
    sma200 = c.rolling(200, min_periods=200).mean()
    r121 = c.shift(21) / c.shift(252) - 1
    me = _month_ends(c.index)
    me = me[me >= c.index[min(len(c.index) - 1, 260)]]
    rk = r121.loc[me].rank(axis=1, pct=True)
    above = (c.loc[me] > sma200.loc[me])
    lead = (rk >= 1 - top) & above & r121.loc[me].notna()
    return me, rk, lead, sma200


def _rsi2(c: pd.DataFrame) -> pd.DataFrame:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    dn = (-d).clip(lower=0).ewm(alpha=0.5, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


# ══ 1 · Momentum Leader (monthly portfolio + per-pick) ════════════════════════════
def _momentum_portfolio(P: dict, top: float, bench: pd.Series, quality: pd.DataFrame = None, start=None) -> dict:
    c = P["Close"]
    me, rk, lead, sma200 = _leaders(P, top)
    if quality is not None:
        q = quality.reindex(index=me, columns=c.columns).fillna(False).astype(bool)
        lead = lead & q
    if start is not None:
        me = me[me >= pd.Timestamp(start)]
    rows, prev = [], set()
    pick_ex3 = []
    for i in range(len(me) - 1):
        t, t1 = me[i], me[i + 1]
        px, px1 = c.loc[t], c.loc[t1]
        valid = px.notna() & px1.notna() & rk.loc[t].notna()
        if valid.sum() < 30:
            continue
        fwd = (px1[valid] / px[valid] - 1)
        names = [x for x in lead.columns[lead.loc[t].values] if valid.get(x, False)]
        uni = float(fwd.mean())
        if names:
            new = set(names) - prev
            cost = 2 * COST * len(new) / len(names)
            lr = float(fwd[names].mean()) - cost
        else:
            lr = 0.0                                     # nothing qualifies → cash
        prev = set(names)
        bottom = rk.loc[t][valid]
        bottom = bottom[bottom <= top].index
        rows.append({"t": t, "lead": lr, "uni": uni, "bottom": float(fwd[bottom].mean()) if len(bottom) else np.nan,
                     "n": len(names)})
        if i + 3 < len(me) and names:
            t3 = me[i + 3]
            px3 = c.loc[t3]
            v3 = valid & px3.notna()
            f3 = px3[v3] / px[v3] - 1
            avg3 = float(f3.mean())
            for x in names:
                if v3.get(x, False):
                    pick_ex3.append((t, float(f3[x]) - avg3))
    if not rows:
        return {}
    df = pd.DataFrame(rows).set_index("t")
    out = {"months": int(len(df)), "avg_names": _r(df["n"].mean(), 1)}
    bm = None
    if len(bench):
        b = bench.reindex(df.index.union(pd.DatetimeIndex([me[0]])), method="ffill")
        bm = (b / b.shift(1) - 1).reindex(df.index)
    for lab, sel in (("all", slice(None)), ("pre", df.index < SPLIT), ("post", df.index >= SPLIT)):
        d = df.loc[sel]
        if len(d) < 6:
            continue
        ex = d["lead"] - d["uni"]
        blk = {"strategy": _series_stats(d["lead"], 12), "universe": _series_stats(d["uni"], 12),
               "bottom_quintile": _series_stats(d["bottom"], 12),
               "months_beating_universe_pct": _r((ex > 0).mean() * 100, 1),
               "avg_monthly_excess_pct": _r(ex.mean() * 100, 2),
               "t_stat_excess": _r(ex.mean() / (ex.std() / math.sqrt(len(ex)))) if ex.std() > 0 else None}
        if bm is not None:
            blk["index"] = _series_stats(bm.loc[d.index], 12)
        out[lab] = blk
    pe = pd.DataFrame(pick_ex3, columns=["t", "ex"]) if pick_ex3 else pd.DataFrame(columns=["t", "ex"])
    for lab, sel in (("picks_all", slice(None)), ("picks_pre", pe["t"] < SPLIT), ("picks_post", pe["t"] >= SPLIT)):
        p = pe.loc[sel] if len(pe) else pe
        if len(p):
            out[lab] = {"n": int(len(p)), "avg_3m_excess_pct": _r(p["ex"].mean() * 100),
                        "median_3m_excess_pct": _r(p["ex"].median() * 100),
                        "beat_universe_pct": _r((p["ex"] > 0).mean() * 100, 1)}
    return out


# ══ 2 · Trend Guard ══════════════════════════════════════════════════════════════
def _trend_guard(P: dict) -> dict:
    c = P["Close"]
    sma = c.rolling(200, min_periods=200).mean()
    above, below = c > sma, c < sma
    sig = pd.DataFrame(np.nan, index=c.index, columns=c.columns, dtype="float32")
    sig = sig.mask(above, 1.0)
    sig = sig.mask(below & below.shift(1, fill_value=False), 0.0)
    pos = sig.ffill().fillna(0.0).where(sma.notna())
    held = pos.shift(1)
    ret = c / c.shift(1) - 1
    trades = held.diff().abs().fillna(0.0)
    strat = held * ret - trades * COST
    bh = ret.where(held.notna())
    per = {"pre": [], "post": [], "all": []}
    for col in c.columns:
        s, b, h = strat[col].dropna(), bh[col].dropna(), held[col].dropna()
        if len(b) < 500:
            continue
        for lab, m in (("all", slice(None)), ("pre", b.index < SPLIT), ("post", b.index >= SPLIT)):
            bb, ss = b.loc[m], s.reindex(b.index).loc[m]
            if len(bb) < 250:
                continue
            sb, st = _series_stats(bb, 252), _series_stats(ss, 252)
            if sb.get("max_dd_pct") is None or st.get("max_dd_pct") is None:
                continue
            per[lab].append({"dd_bh": sb["max_dd_pct"], "dd_tg": st["max_dd_pct"],
                             "cagr_bh": sb["cagr_pct"], "cagr_tg": st["cagr_pct"],
                             "sh_bh": sb["sharpe"], "sh_tg": st["sharpe"],
                             "exp": float(h.reindex(bb.index).mean() * 100)})
    out = {}
    for lab, rows in per.items():
        if not rows:
            continue
        d = pd.DataFrame(rows).astype(float)
        out[lab] = {"stocks": int(len(d)),
                    "median_maxdd_buyhold_pct": _r(d["dd_bh"].median()), "median_maxdd_trendguard_pct": _r(d["dd_tg"].median()),
                    "pct_stocks_smaller_drawdown": _r((d["dd_tg"] > d["dd_bh"]).mean() * 100, 1),
                    "median_cagr_buyhold_pct": _r(d["cagr_bh"].median()), "median_cagr_trendguard_pct": _r(d["cagr_tg"].median()),
                    "pct_stocks_better_sharpe": _r((d["sh_tg"] > d["sh_bh"]).mean() * 100, 1),
                    "median_time_invested_pct": _r(d["exp"].median(), 1)}
    # equal-weight portfolio of all stocks: with vs without the guard (cash earns 0)
    port_bh, port_tg = bh.mean(axis=1), strat.mean(axis=1)
    for lab, m in (("portfolio_all", slice(None)), ("portfolio_pre", port_bh.index < SPLIT), ("portfolio_post", port_bh.index >= SPLIT)):
        out[lab] = {"buy_hold": _series_stats(port_bh.loc[m], 252), "trend_guard": _series_stats(port_tg.loc[m], 252)}
    return out


# ══ event-trade simulator (shared by 3 and 4) ═══════════════════════════════════
def _simulate(o, h, l, c, ent, exits, stops, max_hold, start_i):
    n, trades, i = len(c), [], start_i
    while i < n - 1:
        if not ent[i]:
            i += 1; continue
        e = i + 1; ep = o[e]; st = stops[i] if stops is not None else np.nan
        if not np.isfinite(ep) or ep <= 0 or (np.isfinite(st) and st >= ep):
            i += 1; continue
        xi = xp = None
        j = e
        while j < n:
            if np.isfinite(st) and l[j] <= st:
                xi, xp = j, min(o[j], st); break
            if j - e + 1 >= max_hold:
                xi, xp = j, c[j]; break
            if exits[j]:
                xi, xp = (j + 1, o[j + 1]) if j + 1 < n else (j, c[j]); break
            j += 1
        if xi is None or not np.isfinite(xp):
            break
        trades.append((e, xi, (xp * (1 - COST)) / (ep * (1 + COST)) - 1, max(1, xi - e)))
        i = max(xi, i + 1)
    return trades


def _event_study(P: dict, entries: pd.DataFrame, exits: pd.DataFrame, stops: pd.DataFrame,
                 max_hold: int, member: pd.DataFrame) -> dict:
    """Trades vs (a) random same-length entry in the same stock, (b) same-length holding on 'member' days."""
    o, h, l, c = P["Open"], P["High"], P["Low"], P["Close"]
    rows = []
    for col in c.columns:
        cv = c[col].values.astype(float)
        if np.isfinite(cv).sum() < 400:
            continue
        ent = entries[col].fillna(False).values.astype(bool)
        ex = exits[col].fillna(False).values.astype(bool)
        stp = stops[col].values.astype(float) if stops is not None else None
        mem = member[col].fillna(False).values.astype(bool)
        tr = _simulate(o[col].values.astype(float), h[col].values.astype(float), l[col].values.astype(float),
                       cv, ent, ex, stp, max_hold, 260)
        cache = {}
        for e, xi, r, H in tr:
            if H not in cache:
                f = cv[H:] / cv[:-H] - 1
                fm = f[mem[:-H] & np.isfinite(f)] if mem[:-H].any() else np.array([])
                cache[H] = (np.nanmean(f), np.nanmean(fm) if len(fm) else np.nan, np.nanmean(f > 0))
            rnd, memb, rwin = cache[H]
            rows.append((c.index[e], r, r - rnd, r - memb if np.isfinite(memb) else np.nan, rwin, H))
    if not rows:
        return {}
    df = pd.DataFrame(rows, columns=["t", "ret", "ex_rand", "ex_member", "rand_win", "hold"])
    out = {}
    for lab, m in (("all", slice(None)), ("pre", df["t"] < SPLIT), ("post", df["t"] >= SPLIT)):
        d = df.loc[m]
        if len(d) < 10:
            continue
        se = d["ex_rand"].std() / math.sqrt(len(d))
        out[lab] = {"trades": int(len(d)), "win_rate_pct": _r((d["ret"] > 0).mean() * 100, 1),
                    "random_win_rate_pct": _r(d["rand_win"].mean() * 100, 1),
                    "avg_ret_pct": _r(d["ret"].mean() * 100), "avg_hold_days": _r(d["hold"].mean(), 1),
                    "avg_excess_vs_random_pct": _r(d["ex_rand"].mean() * 100),
                    "t_excess_vs_random": _r(d["ex_rand"].mean() / se) if se > 0 else None,
                    "avg_excess_vs_member_hold_pct": _r(d["ex_member"].mean() * 100)}
    return out


# ══ 3 · Dip in a Leader ══════════════════════════════════════════════════════════
def _dip_in_leader(P: dict) -> dict:
    c, h, l = P["Close"], P["High"], P["Low"]
    me, rk, lead, sma200 = _leaders(P, 0.20)
    lead_d = lead.reindex(c.index).ffill().fillna(False).astype(bool)
    rsi = _rsi2(c)
    ibs = (c - l) / (h - l).replace(0, np.nan)
    ent = lead_d & (c > sma200) & ((rsi < 10) | (ibs < 0.15))
    exits = c > h.shift(1)
    return _event_study(P, ent, exits, None, 10, lead_d)


# ══ 4 · Fintiq Quality Momentum (US, EDGAR point-in-time) ═════════════════════════
_TAGS = {
    "ni": (["NetIncomeLoss", "ProfitLoss"], "USD", True),
    "cfo": (["NetCashProvidedByUsedInOperatingActivities",
             "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"], "USD", True),
    "capex": (["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"], "USD", True),
    "rev": (["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
             "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet", "SalesRevenueServicesNet"], "USD", True),
    "gp": (["GrossProfit"], "USD", True),
    "cogs": (["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold", "CostOfServices",
              "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization"], "USD", True),
    "opinc": (["OperatingIncomeLoss"], "USD", True),
    "pretax": (["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
                "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic"], "USD", True),
    "intexp": (["InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt"], "USD", True),
    "shares": (["WeightedAverageNumberOfSharesOutstandingBasic", "WeightedAverageNumberOfDilutedSharesOutstanding"], "shares", True),
    "assets": (["Assets"], "USD", False),
    "ca": (["AssetsCurrent"], "USD", False),
    "cl": (["LiabilitiesCurrent"], "USD", False),
    "ltd": (["LongTermDebtNoncurrent", "LongTermDebt", "LongTermDebtAndCapitalLeaseObligations",
             "LongTermDebtAndCapitalLeaseObligationsNoncurrent", "LongTermDebtAndFinanceLeaseObligationsNoncurrent"], "USD", False),
    "eq": (["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"], "USD", False),
}


def _facts_series(facts: dict, tags, unit, duration) -> dict:
    """Annual (10-K, FY) values by period end, earliest filing first (point-in-time).
    Companies switch XBRL tags over the years (e.g. Revenues → RevenueFromContractWith… after 2018),
    so every listed tag is read and merged: for each year the first tag in the list that has it wins."""
    g = facts.get("facts", {}).get("us-gaap", {})
    out = {}
    for tag in tags:
        if tag not in g:
            continue
        items = g[tag].get("units", {}).get(unit) or []
        got = {}
        for it in items:
            if it.get("form") not in ("10-K", "10-K/A") or it.get("fp") != "FY":
                continue
            end, filed = it.get("end"), it.get("filed")
            if not end or not filed:
                continue
            if duration:
                st = it.get("start")
                if not st:
                    continue
                days = (date.fromisoformat(end) - date.fromisoformat(st)).days
                if days < 330 or days > 400:
                    continue
            if end not in got or filed < got[end][1]:
                got[end] = (float(it["val"]), filed)
        for end, v in got.items():
            if end not in out:
                out[end] = v
    return out


def _quality_rows(facts: dict) -> list:
    S = {k: _facts_series(facts, *v) for k, v in _TAGS.items()}
    ends = sorted(S["ni"].keys())
    _g = lambda k, e: S[k][e][0] if e in S[k] else None

    def g(k, e):
        v = _g(k, e)
        if v is not None:
            return v
        if k == "gp":                       # gross profit not tagged → revenue − cost of revenue
            rv, cg = _g("rev", e), _g("cogs", e)
            return rv - cg if rv is not None and cg is not None else None
        if k == "opinc":                    # operating income not tagged → pre-tax profit + interest expense
            pt = _g("pretax", e)
            return pt + (_g("intexp", e) or 0) if pt is not None else None
        return None
    rows = []
    for e in ends:
        ed = date.fromisoformat(e)
        prevs = [p for p in ends if 300 <= (ed - date.fromisoformat(p)).days <= 430]
        p = prevs[-1] if prevs else None
        ni, a, cfo = g("ni", e), g("assets", e), g("cfo", e)
        if ni is None or not a or cfo is None:
            continue
        roa = ni / a
        tests = {"roa_pos": None, "cfo_pos": None, "cfo_gt_ni": None, "roa_up": None, "leverage_down": None,
                 "current_ratio_up": None, "no_new_shares": None, "gross_margin_up": None, "asset_turnover_up": None}
        tests["roa_pos"] = bool(roa > 0)
        tests["cfo_pos"] = bool(cfo > 0)
        tests["cfo_gt_ni"] = bool(cfo > ni)
        if p:
            nip, ap = g("ni", p), g("assets", p)
            if nip is not None and ap:
                tests["roa_up"] = bool(roa > nip / ap)
                le, lp = g("ltd", e), g("ltd", p)
                if le is not None or lp is not None:
                    lev, levp = (le or 0) / a, (lp or 0) / ap
                    # reported as zero both years = debt-free, no new borrowing → passes
                    tests["leverage_down"] = bool(lev < levp or (le == 0 and lp == 0))
                rv, rvp = g("rev", e), g("rev", p)
                if rv and rvp:
                    tests["asset_turnover_up"] = bool((rv / a) > (rvp / ap))
                    gpe, gpp = g("gp", e), g("gp", p)
                    if gpe is not None and gpp is not None:
                        tests["gross_margin_up"] = bool((gpe / rv) > (gpp / rvp))
            ca, cl, cap_, clp = g("ca", e), g("cl", e), g("ca", p), g("cl", p)
            if ca and cl and cap_ and clp:
                tests["current_ratio_up"] = bool((ca / cl) > (cap_ / clp))
            sh, shp = g("shares", e), g("shares", p)
            if sh and shp:
                tests["no_new_shares"] = bool(sh <= shp)
        f = sum(1 for v in tests.values() if v)
        op, eq = g("opinc", e), g("eq", e)
        cap_inv = (g("ltd", e) or 0) + (eq or 0)
        roic = (op * 0.79 / cap_inv) if (op is not None and cap_inv > 0) else None
        fcf = cfo - (g("capex", e) or 0)
        rows.append({"filed": S["ni"][e][1], "end": e, "f": int(f), "tests": tests, "roic": roic, "fcf_pos": fcf > 0,
                     "quality": bool(f >= 7 and roic is not None and roic > 0.12 and fcf > 0)})
    return rows


def _load_fundamentals(tickers: list) -> dict:
    try:
        with open(FUND_CACHE) as fh:
            cache = json.load(fh)
    except Exception:
        cache = {}
    need = [t for t in tickers if t not in cache]
    if need:
        try:
            m = requests.get("https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": UA}, timeout=20).json()
            cikmap = {v["ticker"].upper().replace(".", "-"): str(v["cik_str"]).zfill(10) for v in m.values()}
        except Exception:
            cikmap = {}
        for k, t in enumerate(need):
            _state["note"] = f"EDGAR fundamentals {k + 1}/{len(need)}"
            cik = cikmap.get(t.upper())
            if not cik:
                cache[t] = []; continue
            try:
                r = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
                                 headers={"User-Agent": UA}, timeout=30)
                cache[t] = _quality_rows(r.json()) if r.ok else []
            except Exception:
                cache[t] = []
            time.sleep(0.15)
            if k % 25 == 0:
                try:
                    with open(FUND_CACHE, "w") as fh:
                        json.dump(cache, fh)
                except Exception:
                    pass
        try:
            with open(FUND_CACHE, "w") as fh:
                json.dump(cache, fh)
        except Exception:
            pass
    return cache


def _quality_panel(fund: dict, index: pd.DatetimeIndex, columns, rule=None) -> pd.DataFrame:
    rule = rule or (lambda r: bool(r["quality"]))
    q = pd.DataFrame(np.nan, index=index, columns=columns, dtype="float32")
    for t in columns:
        rows = sorted(fund.get(t) or [], key=lambda r: r["filed"])
        for k, r in enumerate(rows):
            st = pd.Timestamp(r["filed"])
            en = pd.Timestamp(rows[k + 1]["filed"]) if k + 1 < len(rows) else st + pd.Timedelta(days=400)
            en = min(en, st + pd.Timedelta(days=400))     # stale after ~13 months with no new 10-K
            q.loc[(q.index >= st) & (q.index < en), t] = 1.0 if rule(r) else 0.0
    return q


# ══ robustness grid for Quality Momentum (neighbouring settings, nothing is picked) ══
ROBUST_FILE = f"{DATA_DIR}/strategy_lab2_robust.json"


def _summ(m: dict) -> dict:
    out = {"avg_names": m.get("avg_names")}
    for lab in ("all", "pre", "post"):
        b = m.get(lab) or {}
        s = b.get("strategy") or {}
        out[lab] = {"cagr_pct": s.get("cagr_pct"), "sharpe": s.get("sharpe"), "max_dd_pct": s.get("max_dd_pct"),
                    "universe_cagr_pct": (b.get("universe") or {}).get("cagr_pct"),
                    "avg_monthly_excess_pct": b.get("avg_monthly_excess_pct"), "t_stat": b.get("t_stat_excess"),
                    "months_beating_pct": b.get("months_beating_universe_pct")}
    p = m.get("picks_post") or {}
    out["picks_post_3m_excess_pct"] = p.get("avg_3m_excess_pct")
    return out


def _run_robust(us: list):
    try:
        _state.update(stage="robust: prices")
        P = _download_panel(us, "US")
        spy = _bench("SPY")
        _state.update(stage="robust: fundamentals")
        fund = _load_fundamentals(list(P["Close"].columns))
        grid = []
        for F in (6, 7, 8):
            for top in (0.20, 0.30, 0.40):
                grid.append({"f_min": F, "top": top, "roic_min": 0.12})
        for R in (0.08, 0.16):
            grid.append({"f_min": 7, "top": 0.30, "roic_min": R})
        grid.append({"f_min": 7, "top": 1.0, "roic_min": 0.12, "label": "quality only (no momentum rank; above 200-day)"})
        rows = []
        for k, g in enumerate(grid):
            _state.update(stage=f"robust: variant {k + 1}/{len(grid)}")
            rule = (lambda F, R: (lambda r: r["f"] >= F and r["roic"] is not None and r["roic"] > R and r["fcf_pos"]))(g["f_min"], g["roic_min"])
            qb = _quality_panel(fund, P["Close"].index, P["Close"].columns, rule) == 1.0
            m = _momentum_portfolio(P, g["top"], spy, quality=qb, start="2010-01-01")
            rows.append({**g, **_summ(m)})
        res = {"version": VERSION, "generated_at": datetime.utcnow().isoformat() + "Z", "start": "2010-01-01",
               "split": str(SPLIT.date()), "variants": rows,
               "note": "Neighbouring settings around the original rule (F≥7, top 30%, ROIC>12%). "
                       "A real effect should hold across most of them; none is selected as 'best'."}
        with open(ROBUST_FILE, "w") as fh:
            json.dump(res, fh, default=lambda o: None)
        _state.update(finished=datetime.utcnow().isoformat() + "Z", stage="robust: done", error=None)
    except Exception as e:
        traceback.print_exc()
        _state.update(error=str(e)[:300], stage="robust: failed")
    finally:
        _state["running"] = False


def start_robust(us: list) -> dict:
    with _lock:
        if _state["running"]:
            return {"status": "already_running", **_state}
        _state.update(running=True, stage="robust: starting", note=None, started=datetime.utcnow().isoformat() + "Z",
                      finished=None, error=None)
    threading.Thread(target=_run_robust, args=(list(us),), daemon=True).start()
    return {"status": "started"}


def robust_results() -> dict:
    try:
        with open(ROBUST_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {"error": "no robustness results yet"}


def _quality_momentum(P: dict, fund: dict, bench: pd.Series) -> dict:
    c, l = P["Close"], P["Low"]
    q = _quality_panel(fund, c.index, c.columns)
    covered = int((q.notna().sum() > 0).sum())
    qb = (q == 1.0)
    out = {"stocks_with_fundamentals": covered,
           "portfolio_quality_momentum": _momentum_portfolio(P, 0.30, bench, quality=qb, start="2010-01-01"),
           "portfolio_momentum_only_top30": _momentum_portfolio(P, 0.30, bench, start="2010-01-01")}
    me, rk, lead30, sma200 = _leaders(P, 0.30)
    qm = (lead30.reindex(c.index).ffill().fillna(False).astype(bool)) & qb
    sma50 = c.rolling(50, min_periods=50).mean()
    ent = qm & (l <= sma50 * 1.02) & (c > sma50) & (c.shift(1).rolling(10).max() >= sma50 * 1.03)
    exits = ~qm
    stops = l.rolling(10).min()
    out["pullback_entries"] = _event_study(P, ent, exits, stops, 60, qm)
    return out


# ══ job ══════════════════════════════════════════════════════════════════════════
def _run(us: list, uk: list):
    try:
        _state.update(stage="prices")
        PU = _download_panel([t for t in us], "US")
        PK = _download_panel([t for t in uk], "UK")
        spy, ftse = _bench("SPY"), _bench("ISF.L")
        res = {"version": VERSION, "generated_at": datetime.utcnow().isoformat() + "Z",
               "universe": {"us": int(PU["Close"].shape[1]) if PU else 0, "uk": int(PK["Close"].shape[1]) if PK else 0},
               "split": str(SPLIT.date()), "cost_per_side_pct": COST * 100,
               "notes": ["Rules were fixed before testing; results for 2019+ are out-of-sample.",
                         "Universe is today's index members — survivorship bias flatters all figures, including baselines.",
                         "Monthly portfolios are equal-weight, rebalanced at month-end closes, with turnover costs.",
                         "Excess vs random = trade return minus the stock's average return over a random holding period of the same length."]}
        for mk, P, bm in (("us", PU, spy), ("uk", PK, ftse)):
            if not P:
                continue
            _state.update(stage=f"{mk}: momentum leader")
            res.setdefault("momentum_leader", {})[mk] = _momentum_portfolio(P, 0.20, bm)
            _state.update(stage=f"{mk}: trend guard")
            res.setdefault("trend_guard", {})[mk] = _trend_guard(P)
            _state.update(stage=f"{mk}: dip in a leader")
            res.setdefault("dip_in_leader", {})[mk] = _dip_in_leader(P)
        if PU:
            _state.update(stage="us: EDGAR fundamentals")
            fund = _load_fundamentals(list(PU["Close"].columns))
            _state.update(stage="us: quality momentum")
            res["quality_momentum"] = {"us": _quality_momentum(PU, fund, spy)}

        def _clean(o):
            if isinstance(o, dict):
                return {str(k): _clean(v) for k, v in o.items()}
            if isinstance(o, (list, tuple)):
                return [_clean(v) for v in o]
            if isinstance(o, (np.floating, float)):
                return None if (o != o or o in (float("inf"), float("-inf"))) else float(o)
            if isinstance(o, (np.integer,)):
                return int(o)
            if isinstance(o, (pd.Timestamp,)):
                return o.strftime("%Y-%m-%d")
            return o
        with open(RESULTS_FILE, "w") as fh:
            json.dump(_clean(res), fh)
        _state.update(finished=datetime.utcnow().isoformat() + "Z", stage="done", error=None)
    except Exception as e:
        traceback.print_exc()
        _state.update(error=str(e)[:300], stage="failed")
    finally:
        _state["running"] = False


def start_job(us: list, uk: list) -> dict:
    with _lock:
        if _state["running"]:
            return {"status": "already_running", **_state}
        _state.update(running=True, stage="starting", note=None, started=datetime.utcnow().isoformat() + "Z",
                      finished=None, error=None)
    threading.Thread(target=_run, args=(list(us), list(uk)), daemon=True).start()
    return {"status": "started"}


def status() -> dict:
    return dict(_state)


def results() -> dict:
    try:
        with open(RESULTS_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {"error": "no results yet — run the job first"}
