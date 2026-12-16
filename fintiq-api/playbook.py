"""
Deep Dive · Technical · Strategy Playbook (Phase C).

1. Fintiq Quality Momentum (FQM) — the rule tested in Strategy Lab round 2 and kept unchanged:
     Quality : latest 10-K already filed shows Piotroski F-score ≥ 7, ROIC proxy > 12%, free cash flow > 0
     Momentum: 12-1 month return in the top 30% of its market's large caps
     Trend   : close above its 200-day average
   Official status is decided at each month-end review (as tested); a provisional "if the review
   were today" status is also shown. US only (point-in-time fundamentals come from SEC filings).
   A daily background job (build) computes every stock once and saves /data/playbook.json;
   Deep Dive just reads one row, so a lookup costs nothing.

2. Trend Guard — computed per stock on request from its own price history (cheap).

Wording on the page is descriptive (strategy conditions met / not met), never advice.
"""
import os, json, time, threading, traceback
from datetime import datetime

import numpy as np
import pandas as pd

import strategy_lab2 as sl

VERSION = "pb1"
PB_FILE = f"{sl.DATA_DIR}/playbook.json"
RULE = {"f_min": 7, "roic_min": 0.12, "fcf_positive": True, "momentum_top_pct": 30, "trend": "close > 200-day average"}
HIST_START = "2010-01-01"

_state = {"running": False, "stage": None, "started": None, "finished": None, "error": None}
_lock = threading.Lock()
_mem = {"mtime": 0.0, "data": None}


def _rule(r):
    return r["f"] >= 7 and r["roic"] is not None and r["roic"] > 0.12 and bool(r["fcf_pos"])


def _num(x, nd=2):
    try:
        f = float(x)
        return None if (f != f or f in (float("inf"), float("-inf"))) else round(f, nd)
    except Exception:
        return None


def _next_review(last_date: pd.Timestamp) -> str:
    d = (last_date + pd.offsets.MonthEnd(0))
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _fund_refresh(tickers, force=False):
    """Weekly full refresh of the SEC fundamentals cache (new 10-Ks get picked up)."""
    try:
        age = time.time() - os.path.getmtime(sl.FUND_CACHE)
    except Exception:
        age = 1e12
    if force or age > 7 * 86400:
        try:
            os.remove(sl.FUND_CACHE)
        except Exception:
            pass
    return sl._load_fundamentals(tickers)


def _research_summary():
    """Headline research figures, read from the Strategy Lab result files."""
    out = {"evidence": "moderate", "period": "2010–2026, US large caps (today's S&P 500 members)"}
    try:
        with open(sl.RESULTS_FILE) as fh:
            r = json.load(fh)
        q = r["quality_momentum"]["us"]["portfolio_quality_momentum"]
        a, p = q.get("all", {}), q.get("post", {})
        out.update({
            "cagr_pct": a.get("strategy", {}).get("cagr_pct"), "universe_cagr_pct": a.get("universe", {}).get("cagr_pct"),
            "index_cagr_pct": a.get("index", {}).get("cagr_pct"), "sharpe": a.get("strategy", {}).get("sharpe"),
            "max_dd_pct": a.get("strategy", {}).get("max_dd_pct"),
            "post2019_cagr_pct": p.get("strategy", {}).get("cagr_pct"), "post2019_universe_cagr_pct": p.get("universe", {}).get("cagr_pct"),
            "avg_monthly_excess_pct": a.get("avg_monthly_excess_pct"), "t_stat": a.get("t_stat_excess"),
            "avg_names": q.get("avg_names"),
            "picks_3m_excess_pct": (q.get("picks_post") or {}).get("avg_3m_excess_pct"),
        })
    except Exception:
        pass
    try:
        with open(sl.ROBUST_FILE) as fh:
            rb = json.load(fh)
        v = rb.get("variants", [])
        beat = sum(1 for x in v if (x.get("all", {}).get("cagr_pct") or 0) > (x.get("all", {}).get("universe_cagr_pct") or 0))
        out["robustness"] = f"{beat} of {len(v)} neighbouring settings beat the average stock over 2010–2026"
    except Exception:
        pass
    return out


# ── daily build ──────────────────────────────────────────────────────────────────
def _build_market(P: dict, fund: dict | None, market: str, bench: pd.Series = None) -> tuple:
    # Yahoo often returns today's (or yesterday's) row half-empty — drop trailing rows where
    # most stocks have no close, so every stock is judged on the same, complete day.
    while len(P["Close"]) > 300 and P["Close"].iloc[-1].notna().mean() < 0.8:
        P = {k: v.iloc[:-1] for k, v in P.items()}
    c = P["Close"]
    bpx = bench.reindex(c.index, method="ffill") if bench is not None and len(bench) else None
    me, rk, lead, sma200 = sl._leaders(P, 0.30)
    r121 = c.shift(21) / c.shift(252) - 1
    last = c.index[-1]
    rk_today = r121.iloc[-1].rank(pct=True)
    stocks, spells_all = {}, []
    official_t = me[-2] if len(me) >= 2 else me[-1]          # last completed month-end
    if fund is not None:
        q = sl._quality_panel(fund, c.index, c.columns, _rule)
        member = lead & (q.reindex(me) == 1.0)
    else:
        q, member = None, None
    ref = None
    if member is not None:
        mm = member.loc[member.index >= pd.Timestamp(HIST_START)].iloc[:-1]   # completed reviews only
        px = c.loc[mm.index]
        # Reference data so any other US stock can be checked on demand against this universe:
        # momentum distribution at each review, an equal-weight "average stock" index and the benchmark.
        rd = list(mm.index) + [me[-1]]
        qs = np.linspace(0, 1, 101)
        pme = c.loc[rd]
        ew = (1 + (pme / pme.shift(1) - 1).mean(axis=1).fillna(0)).cumprod()
        ref = {"dates": [d.strftime("%Y-%m-%d") for d in rd],
               "q": [[round(float(x), 5) for x in r121.loc[d].dropna().quantile(qs).tolist()] for d in rd],
               "ew": [round(float(x), 6) for x in ew.tolist()],
               "bench": [(_num(bpx.loc[d], 4) if bpx is not None else None) for d in rd]}
    for t in c.columns:
        cl = c[t]
        if cl.notna().sum() < 260:
            continue
        p_now, s_now = cl.iloc[-1], sma200[t].iloc[-1]
        row = {
            "market": market,
            "momentum": {"r12_1_pct": _num(r121[t].iloc[-1] * 100, 1),
                         "beats_pct": _num(rk_today.get(t) * 100, 0) if pd.notna(rk_today.get(t)) else None,
                         "pass": bool(pd.notna(rk_today.get(t)) and rk_today.get(t) >= 0.70)},
            "trend": {"pct_vs_200d": _num((p_now / s_now - 1) * 100, 1) if pd.notna(s_now) else None,
                      "level": _num(s_now, 4), "pass": bool(pd.notna(s_now) and p_now > s_now)},
        }
        if fund is None:
            row["quality"] = {"available": False}
            row["status_today"] = row["status_official"] = "not_available"
        else:
            rows = sorted([r for r in (fund.get(t) or []) if r["filed"] <= last.strftime("%Y-%m-%d")], key=lambda r: r["filed"])
            lr = rows[-1] if rows else None
            fresh = lr is not None and (last - pd.Timestamp(lr["filed"])).days <= 400
            qual = {"available": lr is not None, "fresh": fresh,
                    "f_score": lr["f"] if lr else None, "f_tests": (lr or {}).get("tests"),
                    "roic_pct": _num(lr["roic"] * 100, 1) if lr and lr["roic"] is not None else None,
                    "fcf_positive": bool(lr["fcf_pos"]) if lr else None,
                    "filed": lr["filed"] if lr else None, "fiscal_year_end": lr["end"] if lr else None}
            qual["f_pass"] = bool(lr and lr["f"] >= 7)
            qual["roic_pass"] = bool(lr and lr["roic"] is not None and lr["roic"] > 0.12)
            qual["fcf_pass"] = bool(lr and lr["fcf_pos"])
            qual["pass"] = bool(fresh and qual["f_pass"] and qual["roic_pass"] and qual["fcf_pass"])
            row["quality"] = qual
            row["status_today"] = "met" if (qual["pass"] and row["momentum"]["pass"] and row["trend"]["pass"]) else "not_met"
            row["status_official"] = "met" if bool(member.loc[official_t, t]) else "not_met"
            # spells since 2010 (entry at a month-end review, exit at the first review it fails)
            s = mm[t].values
            idx = mm.index
            sp, i = [], 0
            while i < len(s):
                if s[i]:
                    j = i
                    while j + 1 < len(s) and s[j + 1]:
                        j += 1
                    st = idx[i]
                    en = idx[j + 1] if j + 1 < len(s) else None
                    p0 = px.loc[st, t]
                    p1 = px.loc[en, t] if en is not None else cl.iloc[-1]
                    end_px = px.loc[en] if en is not None else c.iloc[-1]
                    uni = float((end_px / px.loc[st] - 1).mean())
                    ret = float(p1 / p0 - 1) if p0 and p0 == p0 else np.nan
                    months = (j + 1 - i)
                    idx_ret = None
                    if bpx is not None:
                        b0 = bpx.loc[st]
                        b1 = bpx.loc[en] if en is not None else bpx.iloc[-1]
                        if b0 == b0 and b1 == b1 and b0:
                            idx_ret = float(b1 / b0 - 1)
                    rec = {"start": st.strftime("%Y-%m-%d"), "end": en.strftime("%Y-%m-%d") if en is not None else None,
                           "months": int(months), "ret_pct": _num(ret * 100, 1), "universe_pct": _num(uni * 100, 1),
                           "index_pct": _num(idx_ret * 100, 1) if idx_ret is not None else None,
                           "excess_pct": _num((ret - uni) * 100, 1)}
                    sp.append(rec)
                    if en is not None:
                        spells_all.append(months)
                    i = j + 1
                else:
                    i += 1
            ex = [x["excess_pct"] for x in sp if x["end"] and x["excess_pct"] is not None]
            row["history"] = {"spells": sp[-12:], "spell_count": len(sp), "months_in": int(sum(x["months"] for x in sp)),
                              "months_reviewed": int(len(s)),
                              "avg_excess_per_spell_pct": _num(np.mean(ex), 1) if ex else None,
                              "spells_beating_average_pct": _num(100 * np.mean([e > 0 for e in ex]), 0) if ex else None}
        stocks[t] = row
    meta = {"last_review": official_t.strftime("%Y-%m-%d"), "as_of": last.strftime("%Y-%m-%d"),
            "next_review": _next_review(last)}
    if ref is not None:
        meta["ref"] = ref
    return stocks, spells_all, meta


def _build(us: list, uk: list, force_fund: bool = False):
    try:
        _state.update(stage="US prices")
        PU = sl._download_panel(us, "US")
        _state.update(stage="SEC fundamentals")
        fund = _fund_refresh(list(PU["Close"].columns), force_fund)
        _state.update(stage="US playbook")
        su, spells, meta_us = _build_market(PU, fund, "us", sl._bench("SPY"))
        _state.update(stage="UK prices")
        PK = sl._download_panel(uk, "UK")
        sk, _, meta_uk = _build_market(PK, None, "uk", sl._bench("ISF.L")) if PK else ({}, [], {})
        typical = {"median_months": _num(np.median(spells), 1) if spells else None,
                   "mean_months": _num(np.mean(spells), 1) if spells else None,
                   "completed_spells": len(spells),
                   "pct_1_month": _num(100 * np.mean([m == 1 for m in spells]), 0) if spells else None,
                   "pct_6_months_plus": _num(100 * np.mean([m >= 6 for m in spells]), 0) if spells else None}
        out = {"version": VERSION, "generated_at": datetime.utcnow().isoformat() + "Z", "rule": RULE,
               "us": meta_us, "uk": meta_uk, "typical_spell": typical, "research": _research_summary(),
               "stocks": {**su, **sk}}
        tmp = PB_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(out, fh, default=lambda o: None)
        os.replace(tmp, PB_FILE)
        _state.update(stage="done", finished=datetime.utcnow().isoformat() + "Z", error=None)
    except Exception as e:
        traceback.print_exc()
        _state.update(stage="failed", error=str(e)[:300])
    finally:
        _state["running"] = False


def start_build(us: list, uk: list, force_fund: bool = False) -> dict:
    with _lock:
        if _state["running"]:
            return {"status": "already_running", **_state}
        _state.update(running=True, stage="starting", started=datetime.utcnow().isoformat() + "Z", finished=None, error=None)
    threading.Thread(target=_build, args=(list(us), list(uk), force_fund), daemon=True).start()
    return {"status": "started"}


def status() -> dict:
    s = dict(_state)
    try:
        s["file_updated"] = datetime.utcfromtimestamp(os.path.getmtime(PB_FILE)).isoformat() + "Z"
    except Exception:
        s["file_updated"] = None
    return s


def _load():
    try:
        mt = os.path.getmtime(PB_FILE)
    except Exception:
        return None
    if _mem["data"] is None or mt != _mem["mtime"]:
        with open(PB_FILE) as fh:
            _mem.update(data=json.load(fh), mtime=mt)
    return _mem["data"]


def get_stock(ticker: str, close: pd.Series = None) -> dict:
    d = _load()
    if not d:
        return {"available": False, "reason": "Playbook data is being prepared."}
    T = ticker.upper()
    row = d["stocks"].get(T)
    mk = "uk" if T.endswith(".L") else "us"
    review = {k: v for k, v in (d.get(mk) or {}).items() if k != "ref"}
    base = {"rule": d["rule"], "typical_spell": d["typical_spell"], "research": d["research"],
            "review": review, "generated_at": d["generated_at"]}
    if row:
        return {**base, "available": True, "in_universe": True, **row}
    # Outside the research universe: US-listed companies are checked on demand; others are not covered.
    is_us = "." not in T and "^" not in T and "=" not in T
    if not is_us or close is None:
        return {**base, "available": False, "in_universe": False,
                "reason": "Fintiq Quality Momentum covers US-listed companies (using SEC filings) and the FTSE 100. "
                          "This stock is outside that coverage."}
    try:
        res = _on_demand(T, close, d)
    except Exception as e:
        print(f"[PLAYBOOK] on-demand {T}: {e}", flush=True)
        res = None
    if not res:
        return {**base, "available": False, "in_universe": False,
                "reason": "Not enough price history or filing data to check this stock."}
    return {**base, "available": True, "in_universe": False, **res}


# ── on-demand check for US stocks outside the S&P 500 ────────────────────────────
_od_cache: dict = {}
_OD_TTL = 12 * 3600
_cik_map = {"at": 0.0, "map": {}}


def _cik(t: str):
    if not _cik_map["map"] or time.time() - _cik_map["at"] > 7 * 86400:
        try:
            import requests
            m = requests.get("https://www.sec.gov/files/company_tickers.json", headers={"User-Agent": sl.UA}, timeout=20).json()
            _cik_map.update(map={v["ticker"].upper().replace(".", "-"): str(v["cik_str"]).zfill(10) for v in m.values()},
                            at=time.time())
        except Exception:
            pass
    return _cik_map["map"].get(t.upper())


def _fund_rows(t: str) -> list:
    cik = _cik(t)
    if not cik:
        return []
    import requests
    r = requests.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", headers={"User-Agent": sl.UA}, timeout=30)
    return sl._quality_rows(r.json()) if r.ok else []


def _on_demand(T: str, close: pd.Series, d: dict):
    hit = _od_cache.get(T)
    if hit and time.time() - hit[0] < _OD_TTL and hit[2] == d["generated_at"]:
        return hit[1]
    ref = (d.get("us") or {}).get("ref")
    if not ref:
        return None
    c = close.dropna().astype(float)
    c.index = pd.to_datetime(c.index)
    if getattr(c.index, "tz", None) is not None:
        c.index = c.index.tz_localize(None)
    c.index = c.index.normalize()
    if len(c) < 260:
        return None
    rows = sorted(_fund_rows(T), key=lambda r: r["filed"])
    dates = [pd.Timestamp(x) for x in ref["dates"]]
    pct_axis = np.linspace(0, 100, 101)
    cv, ci = c.values, c.index

    def at(dt):
        i = ci.searchsorted(dt, side="right") - 1
        if i < 252:
            return None
        r121 = cv[i - 21] / cv[i - 252] - 1
        sma = cv[max(0, i - 199):i + 1].mean()
        return i, r121, cv[i] > sma

    def qual_at(dt):
        rr = [r for r in rows if pd.Timestamp(r["filed"]) <= dt]
        if not rr:
            return None
        r = rr[-1]
        if (dt - pd.Timestamp(r["filed"])).days > 400:
            return False
        return _rule(r)

    member = []
    for k, dt in enumerate(dates):
        a = at(dt)
        q = qual_at(dt)
        if a is None or q is None:
            member.append(False); continue
        i, r121, above = a
        pct = float(np.interp(r121, np.array(ref["q"][k]), pct_axis))
        member.append(bool(q and pct >= 70 and above))

    # today's gates (last ref entry = latest day of the universe build)
    a = at(ci[-1])
    lr = rows[-1] if rows else None
    if a is None:
        return None
    _, r121_now, above_now = a
    pct_now = float(np.interp(r121_now, np.array(ref["q"][-1]), pct_axis))
    fresh = lr is not None and (ci[-1] - pd.Timestamp(lr["filed"])).days <= 400
    qual = {"available": lr is not None, "fresh": fresh,
            "f_score": lr["f"] if lr else None, "f_tests": (lr or {}).get("tests"),
            "roic_pct": _num(lr["roic"] * 100, 1) if lr and lr["roic"] is not None else None,
            "fcf_positive": bool(lr["fcf_pos"]) if lr else None, "filed": lr["filed"] if lr else None,
            "fiscal_year_end": lr["end"] if lr else None,
            "f_pass": bool(lr and lr["f"] >= 7), "roic_pass": bool(lr and lr["roic"] is not None and lr["roic"] > 0.12),
            "fcf_pass": bool(lr and lr["fcf_pos"])}
    qual["pass"] = bool(fresh and qual["f_pass"] and qual["roic_pass"] and qual["fcf_pass"])
    mom = {"r12_1_pct": _num(r121_now * 100, 1), "beats_pct": _num(pct_now, 0), "pass": pct_now >= 70}
    sma_now = float(cv[-200:].mean())
    trend = {"pct_vs_200d": _num((cv[-1] / sma_now - 1) * 100, 1), "level": _num(sma_now, 4), "pass": bool(above_now)}

    # spells over completed reviews (all ref dates except the last, which is "today")
    hist_dates, hist_mem = dates[:-1], member[:-1]
    ew, bench = ref["ew"], ref["bench"]
    sp, spells_done, i = [], [], 0
    first_valid = next((k for k, dt in enumerate(hist_dates) if at(dt) is not None and qual_at(dt) is not None), None)
    while i < len(hist_mem):
        if hist_mem[i]:
            j = i
            while j + 1 < len(hist_mem) and hist_mem[j + 1]:
                j += 1
            e_idx = j + 1 if j + 1 < len(hist_mem) else None
            s_dt = hist_dates[i]
            e_dt = hist_dates[e_idx] if e_idx is not None else ci[-1]
            p0, p1 = float(c.asof(s_dt)), float(c.asof(e_dt))
            k1 = e_idx if e_idx is not None else len(dates) - 1
            uni = ew[k1] / ew[i] - 1
            b0, b1 = bench[i], bench[k1]
            ret = p1 / p0 - 1
            rec = {"start": s_dt.strftime("%Y-%m-%d"), "end": hist_dates[e_idx].strftime("%Y-%m-%d") if e_idx is not None else None,
                   "months": int(j + 1 - i), "ret_pct": _num(ret * 100, 1), "universe_pct": _num(uni * 100, 1),
                   "index_pct": _num((b1 / b0 - 1) * 100, 1) if b0 and b1 else None,
                   "excess_pct": _num((ret - uni) * 100, 1)}
            sp.append(rec)
            if e_idx is not None:
                spells_done.append(rec)
            i = j + 1
        else:
            i += 1
    ex = [x["excess_pct"] for x in spells_done if x["excess_pct"] is not None]
    reviewed = len(hist_mem) - (first_valid or 0) if first_valid is not None else 0
    res = {
        "market": "us",
        "quality": qual, "momentum": mom, "trend": trend,
        "status_today": "met" if (qual["pass"] and mom["pass"] and trend["pass"]) else "not_met",
        "status_official": "met" if (hist_mem and hist_mem[-1]) else "not_met",
        "history": {"spells": sp[-12:], "spell_count": len(sp), "months_in": int(sum(x["months"] for x in sp)),
                    "months_reviewed": int(reviewed),
                    "avg_excess_per_spell_pct": _num(np.mean(ex), 1) if ex else None,
                    "spells_beating_average_pct": _num(100 * np.mean([e > 0 for e in ex]), 0) if ex else None},
        "note": "Outside the S&P 500: conditions are checked against the S&P 500 universe, but the strategy's research "
                "evidence does not cover companies of this size or type.",
    }
    _od_cache[T] = (time.time(), res, d["generated_at"])
    return res


# ── Trend Guard (per stock, on request) ──────────────────────────────────────────
def trend_guard(close: pd.Series) -> dict | None:
    c = close.dropna().astype(float)
    sma = c.rolling(200, min_periods=200).mean()
    if sma.notna().sum() < 60:
        return None
    above, below = c > sma, c < sma
    sig = pd.Series(np.nan, index=c.index)
    sig[above] = 1.0
    sig[below & below.shift(1, fill_value=False)] = 0.0
    pos = sig.ffill().fillna(0.0).where(sma.notna()).dropna()
    ch = pos.diff().fillna(0.0)
    sw = ch[ch != 0]
    switches = [{"date": d.strftime("%Y-%m-%d"), "action": "in" if x > 0 else "out", "price": _num(c.loc[d], 4)}
                for d, x in sw.items()]
    held = pos.shift(1).dropna()
    ret = (c / c.shift(1) - 1).reindex(held.index)
    r_tg = held * ret - held.diff().abs().fillna(0.0) * sl.COST
    bh, tg = sl._series_stats(ret.dropna(), 252), sl._series_stats(r_tg.dropna(), 252)
    # in-market spans over the last ~5 years, for chart shading
    recent = pos.loc[pos.index >= pos.index[-1] - pd.Timedelta(days=5 * 366)]
    spans, start = [], None
    for d, v in recent.items():
        if v == 1.0 and start is None:
            start = d
        elif v == 0.0 and start is not None:
            spans.append({"start": start.strftime("%Y-%m-%d"), "end": d.strftime("%Y-%m-%d")}); start = None
    if start is not None:
        spans.append({"start": start.strftime("%Y-%m-%d"), "end": None})
    p, s = c.iloc[-1], sma.iloc[-1]
    return {
        "state": "in" if pos.iloc[-1] == 1.0 else "out",
        "since": switches[-1]["date"] if switches else None,
        "level": _num(s, 4), "pct_vs_level": _num((p / s - 1) * 100, 1),
        "rule": "In while the price is above its 200-day average (acting the next day); out after two daily closes below it.",
        "switches": switches[-8:], "switch_count": len(switches),
        "years": _num(len(held) / 252, 1),
        "stats": {"buy_hold": bh, "trend_guard": tg, "time_in_pct": _num(held.mean() * 100, 0)},
        "spans": spans,
    }
