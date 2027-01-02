"""
Quarterly standard statements (US 10-Q filers) — code only, same line map and checks as the annual view.

10-Q income statements tag 3-month figures, but cash flows are reported year-to-date and the fourth
quarter is never filed on its own. So, per line:
  1. a 3-month figure filed for the quarter is used as is;
  2. otherwise the quarter is DERIVED from year-to-date figures of the same fiscal year:
        Q2 = first half − Q1 (YTD), Q3 = nine months − first half, Q4 = full year (10-K) − nine months
     and the source says "derived" with both filings it came from.
Balance sheets are point-in-time and need no derivation. Per-share figures and share counts are never
derived (they do not add up across quarters); a missing Q4 EPS stays blank.
"""
from datetime import date, timedelta

import fin_statements as fs
import filings_engine as fe

QUARTERS_SHOWN = 8


def _days(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


class QFacts(fs.Facts):
    FORMS = ("10-K", "10-K/A", "10-Q", "10-Q/A", "10-KT", "10-KT/A")

    def __init__(self, ticker):
        super().__init__(ticker)
        # fiscal year ends come from ANNUAL reports only: some 10-Qs (Amazon) also show trailing-twelve-month
        # columns, which would otherwise look like year ends at every quarter
        annual = set(fs.Facts.FORMS)
        ends = set()
        for t in ("NetIncomeLoss", "ProfitLoss", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"):
            for r in self.by_tag.get(t, []):
                if r["form"] in annual and r["period_start"] and 330 <= _days(r["period_start"], r["period_end"]) <= 400:
                    ends.add(r["period_end"])
        self.fy_ends = sorted(ends)
        self.q_ends = self._quarter_ends()

    def _quarter_ends(self):
        ends = set(self.fy_ends)
        for t in ("NetIncomeLoss", "ProfitLoss", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax"):
            for r in self.by_tag.get(t, []):
                if r["period_start"] and 80 <= _days(r["period_start"], r["period_end"]) <= 100:
                    ends.add(r["period_end"])
        return sorted(ends)

    def fy_start(self, e):
        """Start of the fiscal year that quarter-end e belongs to (the day after the previous year end)."""
        prev = [f for f in self.fy_ends if f < e]
        if prev and _days(prev[-1], e) <= 380:
            return (date.fromisoformat(prev[-1]) + timedelta(days=1)).isoformat()
        return None

    def fiscal_year_ends(self):
        return list(self.fy_ends)

    def _dur(self, tag, start, end, unit):
        """Latest-filed fact for tag covering start..end (start matched within 7 days)."""
        c = [r for r in self.by_tag.get(tag, []) if r["period_end"] == end and r["period_start"]
             and abs(_days(start, r["period_start"])) <= 7 and self._unit_ok(r, unit)]
        if not c:
            return None
        latest = max(c, key=lambda r: (r["filed_date"], r["accession_no"]))
        first = min(c, key=lambda r: (r["filed_date"], r["accession_no"]))
        return latest, first

    def pick(self, tags, end, kind, unit=None):
        if kind == "instant":
            return super().pick(tags, end, kind, unit)
        for tag in tags or []:
            # 1. a 3-month figure filed for this quarter
            c = [r for r in self.by_tag.get(tag, []) if r["period_end"] == end and r["period_start"]
                 and 80 <= _days(r["period_start"], end) <= 100 and self._unit_ok(r, unit)]
            if c:
                latest = max(c, key=lambda r: (r["filed_date"], r["accession_no"]))
                first = min(c, key=lambda r: (r["filed_date"], r["accession_no"]))
                return latest["value"], fs._src(latest, first)
            if unit == "per_share":
                continue                      # EPS never subtracted (calculated later from income ÷ shares)
            if unit == "shares":
                # Q4 average shares (approximate) = 4 × full-year average − the three earlier quarters
                s = self.fy_start(end)
                fy = self._dur(tag, s, end, unit) if (s and end in self.fy_ends) else None
                prev_q = [q for q in self.q_ends if s and s <= q < end]
                earlier = []
                for qe in prev_q:
                    qs_ = [r for r in self.by_tag.get(tag, []) if r["period_end"] == qe and r["period_start"]
                           and 80 <= _days(r["period_start"], qe) <= 100 and self._unit_ok(r, unit)]
                    if not qs_:
                        earlier = None
                        break
                    earlier.append(max(qs_, key=lambda r: (r["filed_date"], r["accession_no"])))
                if fy and earlier and len(earlier) == 3:
                    val = 4 * fy[0]["value"] - sum(r["value"] for r in earlier)
                    return val, {"derived": "4 × full-year average − earlier quarters (approximate)", "tag": tag,
                                 "sum_of": [fs._src(fy[0])] + [dict(fs._src(r), minus=True) for r in earlier],
                                 "url": fs._src(fy[0])["url"], "form": fy[0]["form"], "filed": fy[0]["filed_date"]}
                continue
            # 2. derived from year-to-date figures
            s = self.fy_start(end)
            if not s:
                continue
            ytd = self._dur(tag, s, end, unit)
            if not ytd:
                continue
            prev_q = [q for q in self.q_ends if s <= q < end]
            if not prev_q:
                return ytd[0]["value"], fs._src(*ytd)
            p = prev_q[-1]
            ytd_p = self._dur(tag, s, p, unit)
            if ytd_p:
                val = ytd[0]["value"] - ytd_p[0]["value"]
                label = "full year − nine months" if end in self.fy_ends else "year to date − previous year to date"
                parts = [fs._src(ytd[0]), dict(fs._src(ytd_p[0]), minus=True)]
            else:
                # no year-to-date figure for the earlier quarters: subtract each earlier quarter's 3-month figure
                earlier = []
                for qe in prev_q:
                    qs_ = [r for r in self.by_tag.get(tag, []) if r["period_end"] == qe and r["period_start"]
                           and 80 <= _days(r["period_start"], qe) <= 100 and self._unit_ok(r, unit)]
                    if not qs_:
                        earlier = None
                        break
                    earlier.append(max(qs_, key=lambda r: (r["filed_date"], r["accession_no"])))
                if not earlier:
                    continue
                val = ytd[0]["value"] - sum(r["value"] for r in earlier)
                label = ("full year − earlier quarters" if end in self.fy_ends
                         else "year to date − earlier quarters")
                parts = [fs._src(ytd[0])] + [dict(fs._src(r), minus=True) for r in earlier]
            return val, {"derived": label, "tag": tag, "sum_of": parts,
                         "url": fs._src(ytd[0])["url"], "form": ytd[0]["form"], "filed": ytd[0]["filed_date"]}
        return None, None


def _q_label(e, fy_ends):
    """Fiscal quarter label, e.g. 'Q1 FY2027'. The fiscal year is the one whose year end follows the quarter;
    for the newest quarters (year not ended yet) it is last year end + 1."""
    d = date.fromisoformat(e)
    nxt = [f for f in fy_ends if f >= e]
    if nxt:
        fye = date.fromisoformat(nxt[0])
    elif fy_ends:
        last = date.fromisoformat(fy_ends[-1])
        fye = last.replace(year=last.year + 1)
    else:
        return d.isoformat()
    q = max(1, min(4, 4 - round((fye - d).days / 91.3)))
    return f"Q{q} FY{fye.year}"


def build_quarterly(ticker):
    T = ticker.upper().strip()
    F = QFacts(T)
    if not F.co:
        return {"ticker": T, "error": "Company not ingested yet — run /financials/ingest first."}
    if not F.q_ends:
        return {"ticker": T, "error": "No quarterly (10-Q) figures found — foreign filers report half-yearly."}
    calc = F.q_ends[-(QUARTERS_SHOWN + 1):]
    shown = calc[1:] if len(calc) > QUARTERS_SHOWN else calc
    prior = {e: (F.q_ends[i - 1] if i > 0 else None) for i, e in enumerate(F.q_ends)}
    stmts = [s for s in fs.STATEMENTS if s[0] in ("income", "balance", "cashflow")]
    out = {"ticker": T, "name": F.co["name"], "currency": F.currency, "period_type": "quarterly",
           "map_version": fs.MAP_VERSION,
           "periods": [{"end": e, "label": _q_label(e, F.fy_ends), "ended": "QE " + fs._end_words(e)[11:]}
                       for e in reversed(shown)],
           "statements": {}, "checks": [], "built_at": fe._now()}
    vals = {e: {} for e in calc}
    for skey, sname, lines, kind in stmts:
        st = {"name": sname, "lines": []}
        for ln in lines:
            row = {"key": ln["key"], "label": ln["label"], "memo": bool(ln.get("memo")),
                   "subtotal": ln["key"] in fs.SUBTOTALS, "unit": ln.get("unit"), "values": {}}
            for e in calc:
                v, src, formula = fs._line_value(F, ln, e, prior.get(e), kind, vals[e])
                if v is not None and ln.get("neg") and v > 0:
                    v = -v
                vals[e][ln["key"]] = v
                row["values"][e] = {"value": v, "source": src, "formula": formula}
            st["lines"].append(row)
        out["statements"][skey] = st
    for _ in range(3):
        for skey, sname, lines, kind in stmts:
            for row, ln in zip(out["statements"][skey]["lines"], lines):
                derived = ln.get("kind") in ("resid", "eq_resid", "calc") or "same_as" in ln
                if not (derived or ln.get("fallback_calc")):
                    continue
                for e in calc:
                    if not derived and row["values"][e]["source"] is not None:
                        continue
                    v, src, formula = fs._line_value(F, ln, e, prior.get(e), kind, vals[e])
                    vals[e][ln["key"]] = v
                    row["values"][e] = {"value": v, "source": src, "formula": formula}
    # Q4 (or any quarter) with no filed EPS: calculated as net income ÷ diluted shares, labelled
    eps_row = next(r for r in out["statements"]["income"]["lines"] if r["key"] == "eps_diluted")
    for e in calc:
        c = eps_row["values"][e]
        ni, sh = vals[e].get("net_income"), vals[e].get("diluted_shares")
        if c["value"] is None and ni is not None and sh:
            ni_src = next((r["values"][e]["source"] for r in out["statements"]["income"]["lines"]
                           if r["key"] == "net_income"), None) or {}
            eps_row["values"][e] = {"value": ni / sh, "formula": "net income ÷ diluted shares",
                                    "source": {"derived": "net income ÷ diluted shares (calculated; quarterly EPS may "
                                                          "not add up to the annual figure)",
                                               "tag": "EarningsPerShareDiluted", "url": ni_src.get("url"),
                                               "form": ni_src.get("form"), "filed": ni_src.get("filed")}}
            vals[e]["eps_diluted"] = ni / sh
    checks = fs.run_checks(F, shown, vals, prior)
    out["checks"] = [c for c in checks if c["id"] in ("C1", "C3", "C4", "C5", "C5b", "C12")]
    for st in out["statements"].values():
        for row in st["lines"]:
            for e in calc:
                if e not in shown:
                    row["values"].pop(e, None)
    out["summary"] = {s: sum(1 for c in out["checks"] if c["status"] == s) for s in ("pass", "amber", "red", "n/a")}
    return out
