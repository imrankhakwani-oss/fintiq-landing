"""
McKinsey valuation view and free cash flow — built by code from the audited standard lines.

Follows McKinsey, Koller, Goedhart & Wessels, "Valuation" (reorganising the statements into
operating and financing items), in Imran's "valuation data" heads. Where a head differs from
McKinsey, McKinsey is followed (equity investments are non-operating).

Fixed rules (shown on the page, same for every company):
  - operating cash = 2% of revenue; cash and short-term investments above that are excess cash
  - operating taxes = reported income tax + tax shield on interest − tax on other non-operating
    income, the adjustments at the statutory marginal rate of the reporting country
  - equity investments, excess cash = non-operating; deferred tax (net) = equity equivalent;
    debt, lease liabilities = debt and debt equivalents
  - FCF = NOPAT − increase in invested capital (including goodwill and acquired intangibles)
Checks:
  C8  invested capital (operating side) = total funds invested (financing side)
  C9  NOPAT − after-tax interest + after-tax other items = reported net income
  C10 cash flow to investors: operating route = debt holders + equity holders + increase in excess cash
"""

OPERATING_CASH_PCT = 0.02
MARGINAL_TAX = {"USD": 0.21, "TWD": 0.20, "GBP": 0.25, "EUR": 0.25, "JPY": 0.30, "CAD": 0.26}

# row: key, label, formula text shown to users, optional subtotal flag
VAL_ROWS = [
    ("op_wc", "Working capital", "receivables + inventory + other current assets + operating cash (2% of revenue) − accounts payable − other current liabilities"),
    ("fixed", "Property, plant, equipment and leases", "property, plant and equipment + right-of-use assets"),
    ("other_op", "Other operating assets, net", "other non-current assets − other long-term liabilities"),
    ("op_intang", "Content, software and other operating intangibles",
     "intangibles that the business creates or licenses to operate (e.g. film and TV content, capitalised software), "
     "identified from the filing's own balance-sheet line"),
    ("ic_ex_gw", "Invested capital excluding goodwill and acquired intangibles",
     "working capital + PP&E and leases + other operating assets, net + operating intangibles", True),
    ("intang", "Acquired intangible assets", "intangible assets − operating intangibles"),
    ("gw", "Goodwill", "goodwill"),
    ("ic", "Invested capital", "invested capital excluding goodwill + intangible assets + goodwill", True),
    ("debt", "Debt and debt equivalents", "current debt + long-term debt + lease liabilities"),
    ("excess_cash", "Less: excess cash", "cash and short-term investments above operating cash"),
    ("nonop_inv", "Less: equity and other investments (non-operating)", "equity and other investments"),
    ("debt_net", "Debt and debt equivalents, net", "debt − excess cash − non-operating investments", True),
    ("eq_equiv", "Equity and equity equivalents", "total equity + redeemable equity + deferred tax liabilities − deferred tax assets"),
    ("sources", "Sources of invested capital", "debt and debt equivalents, net + equity and equity equivalents", True),
]
NOPAT_ROWS = [
    ("sales", "Sales", "revenue"),
    ("ebit", "Operating profit (EBIT)", "operating income before interest and taxes"),
    ("op_margin", "Operating margin", "EBIT ÷ sales"),
    ("op_tax", "Operating tax", "reported tax + marginal rate × interest expense − marginal rate × other non-operating income"),
    ("op_tax_rate", "Operating tax rate", "operating tax ÷ EBIT"),
    ("nopat", "NOPAT", "EBIT − operating tax", True),
    ("int_after_tax", "Interest (expense)/income, net, after tax", "− interest expense × (1 − marginal rate)"),
    ("other_after_tax", "Other (expense)/income, after tax", "other non-operating × (1 − marginal rate) + discontinued operations"),
    ("ni_bridge", "Net income (incl. minority interest)", "NOPAT + interest after tax + other after tax", True),
    ("roic", "Return on invested capital (ROIC)", "NOPAT ÷ average invested capital"),
    ("roic_ex_gw", "ROIC excluding goodwill and acquired intangibles",
     "NOPAT ÷ average invested capital excluding goodwill and acquired intangibles"),
]
FCF_ROWS = [
    ("f_nopat", "NOPAT", "from the NOPAT table"),
    ("d_ic", "Less: increase in invested capital", "− (invested capital this year − last year)"),
    ("fcf", "Free cash flow", "NOPAT − increase in invested capital", True),
    ("f_other", "Other (expense)/income, after tax", "other non-operating after tax − increase in non-operating investments"),
    ("cf_investors", "Cash flow to/(from) investors", "free cash flow + other after tax", True),
    ("rec_debt", "Cash flow to/(from) debt holders", "interest after tax − increase in debt"),
    ("rec_equity", "Cash flow to/(from) equity holders", "net income incl. minority − increase in equity and equity equivalents"),
    ("rec_excess", "Increase in excess cash (retained)", "excess cash this year − last year"),
    ("rec_total", "Cash flow to/(from) investors (reconciliation)", "debt holders + equity holders + increase in excess cash", True),
]


def _g(v, k):
    return v.get(k) or 0.0


# Intangibles that a business creates or licenses to OPERATE (McKinsey: part of operating invested capital),
# as opposed to intangibles acquired with businesses (customer lists, brands, acquired technology).
OPERATING_INTANGIBLE_WORDS = ("content", "film", "programming", "program rights", "software", "licensed",
                              "produced", "game", "music", "library", "broadcast", "capitalized development",
                              "capitalised development", "development costs")
OPERATING_INTANGIBLE_TAGS = {"FilmCostsNet", "CapitalizedComputerSoftwareNet", "CapitalizedContentCosts",
                             "FilmCosts", "ProgrammingRightsNoncurrent", "CapitalisedDevelopmentExpenditure",
                             "IntangibleAssetsUnderDevelopment", "ComputerSoftware"}


def operating_intangibles(face, e, intang_value, intang_tag):
    """Part of the 'intangibles' line that the filing's own balance sheet shows as an operating intangible.
    Deterministic: a face line counts when its label has an operating word or its tag is a known operating
    tag, AND it is the same item as our intangibles line (same tag, or same value within 0.5%)."""
    if not intang_value or not face:
        return 0.0, None
    items = (face.get("BS") or {}).get(e) or []
    for it in items:
        if it.get("value") is None:
            continue
        local = it["concept"].split("_", 1)[-1]
        label = (it.get("label") or "").lower()
        operating = local in OPERATING_INTANGIBLE_TAGS or any(w in label for w in OPERATING_INTANGIBLE_WORDS)
        if not operating or "goodwill" in label:
            continue
        same = (intang_tag and local == intang_tag) or abs(it["value"] - intang_value) <= 0.005 * abs(intang_value)
        if same:
            return min(abs(it["value"]), abs(intang_value)) * (1 if intang_value > 0 else -1), it.get("label")
    return 0.0, None


def add(out, vals, calc_periods, shown, currency, face=None, intang_tags=None):
    t = MARGINAL_TAX.get(currency, 0.25)
    V = {}
    for e in calc_periods:
        v = vals[e]
        if v.get("total_assets") is None or v.get("revenue") is None:
            continue
        rev = v["revenue"]
        cash_all = _g(v, "cash") + _g(v, "sti")
        op_cash = min(max(cash_all, 0.0), OPERATING_CASH_PCT * abs(rev))
        x = {}
        x["op_wc"] = (_g(v, "receivables") + _g(v, "inventory") + _g(v, "other_ca") + op_cash
                      - _g(v, "payables") - _g(v, "other_cl"))
        x["fixed"] = _g(v, "ppe") + _g(v, "rou")
        x["other_op"] = _g(v, "other_nca") - _g(v, "other_ltl")
        op_int, op_label = operating_intangibles(face, e, _g(v, "intangibles"), (intang_tags or {}).get(e))
        x["op_intang"] = op_int
        if op_label:
            out.setdefault("operating_intangibles", {})[e] = op_label
        x["ic_ex_gw"] = x["op_wc"] + x["fixed"] + x["other_op"] + op_int
        x["intang"], x["gw"] = _g(v, "intangibles") - op_int, _g(v, "goodwill")
        x["ic"] = x["ic_ex_gw"] + x["intang"] + x["gw"]
        x["debt"] = _g(v, "current_debt") + _g(v, "lt_debt") + _g(v, "lease_liab")
        x["excess_cash"] = -(cash_all - op_cash)
        x["nonop_inv"] = -_g(v, "investments")
        x["debt_net"] = x["debt"] + x["excess_cash"] + x["nonop_inv"]
        x["eq_equiv"] = _g(v, "total_equity") + _g(v, "temp_equity") + _g(v, "dtl") - _g(v, "dta")
        x["sources"] = x["debt_net"] + x["eq_equiv"]
        # NOPAT (income statement reorganised). interest_expense is shown negative in the statements.
        interest = -_g(v, "interest_expense")
        other_nonop = _g(v, "other_nonop")
        ebit = v.get("operating_income")
        x["sales"], x["ebit"] = rev, ebit
        if ebit is not None and v.get("tax") is not None:
            x["op_margin"] = ebit / rev if rev else None
            x["op_tax"] = v["tax"] + t * interest - t * other_nonop
            x["op_tax_rate"] = x["op_tax"] / ebit if ebit else None
            x["nopat"] = ebit - x["op_tax"]
            x["int_after_tax"] = -interest * (1 - t)
            # minority interest is an equity equivalent (McKinsey), so its share of profit stays in the
            # bridge and in the flows to equity holders
            x["other_after_tax"] = other_nonop * (1 - t) + _g(v, "discontinued")
            x["ni_bridge"] = x["nopat"] + x["int_after_tax"] + x["other_after_tax"]
        V[e] = x
    # year-on-year items (need the prior year; the oldest calc year is a hidden helper)
    for i, e in enumerate(calc_periods):
        x = V.get(e)
        p = V.get(calc_periods[i - 1]) if i > 0 else None
        if not x or not p or x.get("nopat") is None:
            continue
        avg_ic, avg_ic_ex = (x["ic"] + p["ic"]) / 2, (x["ic_ex_gw"] + p["ic_ex_gw"]) / 2
        # not meaningful when average invested capital is zero or negative (shown as "n/m")
        x["roic"] = x["nopat"] / avg_ic if avg_ic > 0 else None
        x["roic_ex_gw"] = x["nopat"] / avg_ic_ex if avg_ic_ex > 0 else None
        x["f_nopat"] = x["nopat"]
        x["d_ic"] = -(x["ic"] - p["ic"])
        x["fcf"] = x["nopat"] + x["d_ic"]
        d_nonop = (-x["nonop_inv"]) - (-p["nonop_inv"])
        x["f_other"] = x["other_after_tax"] - d_nonop
        x["cf_investors"] = x["fcf"] + x["f_other"]
        x["rec_debt"] = -x["int_after_tax"] - (x["debt"] - p["debt"])
        ni_total = _g(vals[e], "net_income") + _g(vals[e], "minority")
        x["rec_equity"] = ni_total - (x["eq_equiv"] - p["eq_equiv"])
        x["rec_excess"] = (-x["excess_cash"]) - (-p["excess_cash"])
        x["rec_total"] = x["rec_debt"] + x["rec_equity"] + x["rec_excess"]

    for skey, name, rows in (("valuation", "Valuation view: invested capital and its sources", VAL_ROWS),
                             ("nopat", "Valuation view: NOPAT", NOPAT_ROWS),
                             ("fcf", "Free cash flow and cash flow to investors", FCF_ROWS)):
        st = {"name": name, "lines": []}
        for r in rows:
            key, label, formula = r[0], r[1], r[2]
            sub = len(r) > 3 and r[3]
            row = {"key": key, "label": label, "memo": False, "subtotal": bool(sub),
                   "unit": "ratio" if key in ("op_margin", "op_tax_rate", "roic", "roic_ex_gw") else None,
                   "values": {e: {"value": (V.get(e) or {}).get(key), "source": None, "formula": formula}
                              for e in calc_periods}}
            st["lines"].append(row)
        out["statements"][skey] = st
    out["valuation_rules"] = {"operating_cash_pct_of_revenue": OPERATING_CASH_PCT, "marginal_tax_rate": t,
                              "method": "McKinsey, Valuation (Koller, Goedhart, Wessels)"}

    checks = []
    for e in shown:
        x = V.get(e) or {}
        v = vals[e]
        checks.append(_chk("C8", "Invested capital = sources of invested capital", e, x.get("sources"), x.get("ic"),
                           v.get("total_assets")))
        ni_total = None if v.get("net_income") is None else v["net_income"] + _g(v, "minority")
        checks.append(_chk("C9", "NOPAT bridge: NOPAT − interest after tax + other after tax = reported net income", e,
                           ni_total, x.get("ni_bridge"), ni_total, pct=0.01))
        checks.append(_chk("C10", "Cash flow to investors: operating route = debt + equity holders + increase in excess cash",
                           e, x.get("rec_total"), x.get("cf_investors"), max(abs(v.get("revenue") or 0), 1.0), pct=0.02))
    return checks


def _chk(cid, name, period, expected, actual, base, pct=0.001):
    if expected is None or actual is None:
        return {"id": cid, "name": name, "period": period, "status": "n/a"}
    diff = actual - expected
    tol = max(abs(base or 0) * pct, 1.0)
    return {"id": cid, "name": name, "period": period, "expected": expected, "actual": actual, "difference": diff,
            "tolerance": tol, "status": "pass" if abs(diff) <= tol else ("amber" if abs(diff) <= 3 * tol else "red")}
