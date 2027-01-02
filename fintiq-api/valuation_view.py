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

# row: key, label, formula text shown to users, optional subtotal flag ("H" = heading row, no figures)
# Layout follows McKinsey's reorganised balance sheet: invested capital + excess cash + non-operating assets
# = total funds invested = debt and debt equivalents + equity and equity equivalents; then tied to the balance sheet.
VAL_ROWS = [
    ("h_ops", "Invested capital (operating)", "", "H"),
    ("op_ca", "Operating current assets", "receivables + inventory + other current assets + operating cash (2% of revenue)"),
    ("op_cl", "Less: operating current liabilities", "accounts payable + other current liabilities − current lease liabilities"),
    ("op_wc", "Operating working capital", "operating current assets − operating current liabilities", True),
    ("ppe_v", "Property, plant and equipment", "property, plant and equipment"),
    ("rou_v", "Right-of-use (lease) assets", "operating lease assets, capitalised (McKinsey treats leases as debt-financed assets)"),
    ("op_intang", "Content, software and other operating intangibles",
     "intangibles that the business creates or licenses to operate (e.g. film and TV content, capitalised software), "
     "identified from the filing's own balance-sheet line"),
    ("other_op", "Other long-term operating assets, net of liabilities",
     "other non-current assets − (other long-term liabilities − long-term income taxes payable − unfunded pensions)"),
    ("ic_ex_gw", "Invested capital excluding goodwill and acquired intangibles",
     "operating working capital + PP&E + lease assets + operating intangibles + other long-term operating assets, net", True),
    ("intang", "Acquired intangible assets", "intangible assets − operating intangibles"),
    ("gw", "Goodwill", "goodwill"),
    ("ic", "Invested capital", "invested capital excluding goodwill + acquired intangibles + goodwill", True),
    ("excess_cash", "Excess cash", "cash and short-term investments above operating cash (2% of revenue)"),
    ("nonop_inv", "Non-operating investments", "equity and other investments"),
    ("tfi", "Total funds invested", "invested capital + excess cash + non-operating investments", True),
    ("h_fin", "Financed by", "", "H"),
    ("d_short", "Current debt", "current debt (incl. commercial paper and current portion of long-term debt)"),
    ("d_long", "Long-term debt", "long-term debt"),
    ("d_lease", "Lease liabilities", "current + non-current operating lease liabilities"),
    ("d_tax", "Long-term income taxes payable", "non-operating tax liabilities (e.g. transition tax, uncertain tax positions) — debt equivalent"),
    ("d_pension", "Unfunded pensions and retiree benefits", "pension and retiree-benefit liabilities — debt equivalent"),
    ("debt", "Debt and debt equivalents", "current debt + long-term debt + lease liabilities + long-term taxes payable + unfunded pensions", True),
    ("e_equity", "Shareholders' equity (incl. minority interest)", "total equity"),
    ("e_temp", "Redeemable (temporary) equity", "redeemable equity"),
    ("e_dtax", "Deferred taxes, net", "deferred tax liabilities − deferred tax assets"),
    ("eq_equiv", "Equity and equity equivalents", "equity + redeemable equity + deferred taxes, net", True),
    ("sources", "Total funds invested", "debt and debt equivalents + equity and equity equivalents", True),
    ("h_bs", "Reconciliation to the balance sheet", "", "H"),
    ("bs_ta", "Total assets (balance sheet)", "total assets"),
    ("bs_dta", "Less: deferred tax assets (netted in equity equivalents)", "− deferred tax assets"),
    ("bs_nibl", "Less: operating (non-interest-bearing) liabilities",
     "− (accounts payable + other current and long-term liabilities − lease liabilities − long-term taxes payable − unfunded pensions)"),
    ("bs_tfi", "Total funds invested (from the balance sheet)", "total assets − deferred tax assets − operating liabilities", True),
]

# debt equivalents carried inside the "other" liability lines; taken out by their own tagged figure (cited),
# capped at the line they sit in. McKinsey: leases, unfunded pensions and non-operating tax liabilities are debt-like.
DEBT_EQUIV = [
    ("lease_cur", "other_cl", ["OperatingLeaseLiabilityCurrent", "CurrentLeaseLiabilities"]),
    ("tax_lt", "other_ltl", ["AccruedIncomeTaxesNoncurrent", "TaxesPayableNoncurrent", "IncomeTaxesPayableNoncurrent",
                             "LiabilityForUncertainTaxPositionsNoncurrent"]),
    ("pension", "other_ltl", ["PensionAndOtherPostretirementDefinedBenefitPlansLiabilitiesNoncurrent",
                              "DefinedBenefitPensionPlanLiabilitiesNoncurrent", "LiabilityDefinedBenefitPlanNoncurrent",
                              "PostemploymentBenefitsLiabilityNoncurrent"]),
]
ROIC_SANITY = 1.0     # above 100%: flagged for review (correct arithmetic, but a very small capital base)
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
    ("h_rec", "Reconciliation: where the cash flow to investors went", "", "H"),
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


def _debt_equivalents(facts, e, v):
    """Debt-like items inside 'other' liabilities, from their own tagged figures → ({key: value}, {key: source})."""
    got, src, left = {}, {}, {"other_cl": max(_g(v, "other_cl"), 0.0), "other_ltl": max(_g(v, "other_ltl"), 0.0)}
    for key, bucket, tags in DEBT_EQUIV:
        val, s = (None, None)
        if facts is not None:
            try:
                val, s = facts.pick(tags, e, "instant")
            except Exception:
                val, s = None, None
        val = min(max(val or 0.0, 0.0), left[bucket])
        left[bucket] -= val
        got[key] = val
        if s and val:
            src[key] = s
    return got, src


def add(out, vals, calc_periods, shown, currency, face=None, intang_tags=None, facts=None):
    t = MARGINAL_TAX.get(currency, 0.25)
    V, SRC = {}, {}
    for e in calc_periods:
        v = vals[e]
        if v.get("total_assets") is None or v.get("revenue") is None:
            continue
        rev = v["revenue"]
        cash_all = _g(v, "cash") + _g(v, "sti")
        op_cash = min(max(cash_all, 0.0), OPERATING_CASH_PCT * abs(rev))
        de, de_src = _debt_equivalents(facts, e, v)
        SRC[e] = {"d_tax": de_src.get("tax_lt"), "d_pension": de_src.get("pension")}
        x = {}
        x["op_ca"] = _g(v, "receivables") + _g(v, "inventory") + _g(v, "other_ca") + op_cash
        x["op_cl"] = -(_g(v, "payables") + _g(v, "other_cl") - de["lease_cur"])
        x["op_wc"] = x["op_ca"] + x["op_cl"]
        x["ppe_v"], x["rou_v"] = _g(v, "ppe"), _g(v, "rou")
        x["other_op"] = _g(v, "other_nca") - (_g(v, "other_ltl") - de["tax_lt"] - de["pension"])
        op_int, op_label = operating_intangibles(face, e, _g(v, "intangibles"), (intang_tags or {}).get(e))
        x["op_intang"] = op_int
        if op_label:
            out.setdefault("operating_intangibles", {})[e] = op_label
        x["ic_ex_gw"] = x["op_wc"] + x["ppe_v"] + x["rou_v"] + op_int + x["other_op"]
        x["intang"], x["gw"] = _g(v, "intangibles") - op_int, _g(v, "goodwill")
        x["ic"] = x["ic_ex_gw"] + x["intang"] + x["gw"]
        x["excess_cash"] = cash_all - op_cash
        x["nonop_inv"] = _g(v, "investments")
        x["tfi"] = x["ic"] + x["excess_cash"] + x["nonop_inv"]
        # financed by
        x["d_short"], x["d_long"] = _g(v, "current_debt"), _g(v, "lt_debt")
        x["d_lease"] = _g(v, "lease_liab") + de["lease_cur"]
        x["d_tax"], x["d_pension"] = de["tax_lt"], de["pension"]
        x["debt"] = x["d_short"] + x["d_long"] + x["d_lease"] + x["d_tax"] + x["d_pension"]
        x["e_equity"], x["e_temp"] = _g(v, "total_equity"), _g(v, "temp_equity")
        x["e_dtax"] = _g(v, "dtl") - _g(v, "dta")
        x["eq_equiv"] = x["e_equity"] + x["e_temp"] + x["e_dtax"]
        x["sources"] = x["debt"] + x["eq_equiv"]
        # third route, straight from the balance sheet totals
        x["bs_ta"] = v["total_assets"]
        x["bs_dta"] = -_g(v, "dta")
        x["bs_nibl"] = -(_g(v, "payables") + _g(v, "other_cl") - de["lease_cur"]
                         + _g(v, "other_ltl") - de["tax_lt"] - de["pension"])
        x["bs_tfi"] = x["bs_ta"] + x["bs_dta"] + x["bs_nibl"]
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
        d_nonop = x["nonop_inv"] - p["nonop_inv"]
        x["f_other"] = x["other_after_tax"] - d_nonop
        x["cf_investors"] = x["fcf"] + x["f_other"]
        x["rec_debt"] = -x["int_after_tax"] - (x["debt"] - p["debt"])
        ni_total = _g(vals[e], "net_income") + _g(vals[e], "minority")
        x["rec_equity"] = ni_total - (x["eq_equiv"] - p["eq_equiv"])
        x["rec_excess"] = x["excess_cash"] - p["excess_cash"]
        x["rec_total"] = x["rec_debt"] + x["rec_equity"] + x["rec_excess"]

    for skey, name, rows in (("valuation", "Invested capital and how it is financed", VAL_ROWS),
                             ("nopat", "NOPAT and return on invested capital", NOPAT_ROWS),
                             ("fcf", "Free cash flow and cash flow to investors", FCF_ROWS)):
        st = {"name": name, "lines": []}
        for r in rows:
            key, label, formula = r[0], r[1], r[2]
            sub = len(r) > 3 and r[3]
            if sub == "H":
                st["lines"].append({"key": key, "label": label, "memo": False, "subtotal": False, "heading": True,
                                    "unit": None, "values": {}})
                continue
            row = {"key": key, "label": label, "memo": False, "subtotal": bool(sub),
                   "unit": "ratio" if key in ("op_margin", "op_tax_rate", "roic", "roic_ex_gw") else None,
                   "values": {e: {"value": (V.get(e) or {}).get(key), "source": (SRC.get(e) or {}).get(key),
                                  "formula": formula}
                              for e in calc_periods}}
            st["lines"].append(row)
        out["statements"][skey] = st
    out["valuation_rules"] = {"operating_cash_pct_of_revenue": OPERATING_CASH_PCT, "marginal_tax_rate": t,
                              "method": "McKinsey, Valuation (Koller, Goedhart, Wessels)"}

    checks = []
    for e in shown:
        x = V.get(e) or {}
        v = vals[e]
        checks.append(_chk("C8", "Total funds invested: operating side = financing side", e, x.get("sources"),
                           x.get("tfi"), v.get("total_assets")))
        checks.append(_chk("C8b", "Total funds invested = balance sheet (total assets − deferred tax assets − operating liabilities)",
                           e, x.get("bs_tfi"), x.get("tfi"), v.get("total_assets")))
        r = x.get("roic")
        if r is not None and r > ROIC_SANITY:
            checks.append({"id": "C13", "name": "ROIC plausibility", "period": e, "expected": ROIC_SANITY, "actual": r,
                           "difference": r - ROIC_SANITY, "status": "amber",
                           "detail": "ROIC above 100%: invested capital is very small next to NOPAT (usually negative "
                                     "working capital — suppliers and customers fund the business). The arithmetic is "
                                     "right but the ratio is very sensitive; read it with the invested-capital trend."})
        elif r is not None:
            checks.append({"id": "C13", "name": "ROIC plausibility", "period": e, "expected": ROIC_SANITY, "actual": r,
                           "difference": 0.0, "status": "pass"})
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
