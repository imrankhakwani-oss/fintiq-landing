"""
Fintiq Financial Information — Phase 1, step 2: standard annual statements + first audit checks.

Reads facts stored AS FILED by filings_engine.py and builds, in code only (no AI):
  income statement · balance sheet · statement of changes in equity · cash flow statement
in Imran's account heads (financial information.xlsx) plus the additions the checks need.

Rules (spec v1):
  - every value carries its source: XBRL tag, accession number, filed date, link
  - "latest" view = the most recently filed value for that period (restatements win);
    the first-reported value is kept and a "restated" marker is shown when they differ
  - lines that the filing does not tag separately are worked out as residual "Other" lines
    against the filed totals, so statements always add up and the size of "Other" is visible
  - checks compare independent routes (see CHECKS); results are stored in the checks table
"""
import json
from datetime import date, datetime, timezone

import filings_engine as fe

MAP_VERSION = 1
YEARS_SHOWN = 5

# ── line map v1 ────────────────────────────────────────────────────────────────────
# kind: "tag" = first candidate tag found (US GAAP and IFRS names together, in priority order)
#       "sum" = sum of the tags found in `sum` (used when no single tag in `tags` exists)
#       "calc" = formula over other lines (written in `calc` as a python expression on line keys)
#       "resid" = total − listed parts ("Other" line); shows how much the standard lines miss
# memo lines are shown in grey and do not take part in subtotals.
IS = [
    {"key": "revenue", "label": "Revenue", "tags": [
        "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueGoodsNet", "Revenue",
        "RevenueFromContractsWithCustomers"]},
    {"key": "cost_of_revenue", "label": "Cost of revenue", "tags": [
        "CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold",
        "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization", "CostOfSales"]},
    {"key": "gross_profit", "label": "Gross operating profit", "kind": "calc", "calc": "revenue - cost_of_revenue",
     "reported": ["GrossProfit"]},
    {"key": "rnd", "label": "Research and development", "tags": [
        "ResearchAndDevelopmentExpense", "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost"]},
    {"key": "sga", "label": "Selling, general and administrative", "tags": [
        "SellingGeneralAndAdministrativeExpense"],
     "sum": ["SellingAndMarketingExpense", "MarketingExpense", "GeneralAndAdministrativeExpense", "DistributionCosts",
             "AdministrativeExpense"]},
    {"key": "other_opex", "label": "Other operating expenses / (income)", "kind": "resid",
     "total": "total_opex", "parts": ["rnd", "sga"]},
    {"key": "total_opex", "label": "Total operating expenses", "kind": "calc", "calc": "gross_profit - operating_income"},
    {"key": "costs_and_expenses", "label": "Memo: total costs and expenses (as filed)", "memo": True, "tags": [
        "CostsAndExpenses", "OperatingCostsAndExpenses", "BenefitsLossesAndExpenses"]},
    # some companies (Exxon, J&J) file no operating-income line: then revenue − total costs and expenses,
    # or pre-tax profit + interest expense (formula shown on the page)
    {"key": "operating_income", "label": "Operating income before interest and taxes", "tags": [
        "OperatingIncomeLoss", "ProfitLossFromOperatingActivities"],
     "fallback_calc": ["revenue - costs_and_expenses", "pretax - interest_expense"]},
    {"key": "interest_expense", "label": "Interest expense", "neg": True, "default0": True, "tags": [
        "InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt", "FinanceCosts"]},
    {"key": "other_nonop", "label": "Other non-operating income / (expense)", "kind": "calc",
     "calc": "non_operating - interest_expense"},
    {"key": "non_operating", "label": "Non-operating income / (expense)", "kind": "calc", "calc": "pretax - operating_income"},
    {"key": "pretax", "label": "Income before income taxes", "tags": [
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic", "ProfitLossBeforeTax"]},
    {"key": "tax", "label": "Provision for income taxes", "tags": [
        "IncomeTaxExpenseBenefit", "IncomeTaxExpenseContinuingOperations"]},
    {"key": "ni_continuing", "label": "Net income from continuing operations", "kind": "calc", "calc": "pretax - tax"},
    {"key": "discontinued", "label": "Discontinued operations", "default0": True, "tags": [
        "IncomeLossFromDiscontinuedOperationsNetOfTax",
        "IncomeLossFromDiscontinuedOperationsNetOfTaxAttributableToReportingEntity",
        "ProfitLossFromDiscontinuedOperations"]},
    {"key": "minority", "label": "Attributable to minority interest", "default0": True, "tags": [
        "NetIncomeLossAttributableToNoncontrollingInterest", "ProfitLossAttributableToNoncontrollingInterests"]},
    {"key": "net_income", "label": "Net income to shareholders", "tags": [
        "NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent", "NetIncomeLossAvailableToCommonStockholdersBasic"]},
    {"key": "da", "label": "Memo: depreciation and amortisation (included in costs above)", "memo": True, "tags": [
        "DepreciationDepletionAndAmortization", "DepreciationAmortizationAndAccretionNet", "DepreciationAndAmortization",
        "DepreciationAndAmortisationExpense", "DepreciationAmortisationAndImpairmentLossReversalOfImpairmentLossRecognisedInProfitOrLoss"]},
    {"key": "diluted_shares", "label": "Memo: diluted shares (millions)", "memo": True, "unit": "shares", "tags": [
        "WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic",
        "AdjustedWeightedAverageShares", "WeightedAverageShares"]},
    {"key": "eps_diluted", "label": "Memo: diluted earnings per share", "memo": True, "unit": "per_share", "tags": [
        "EarningsPerShareDiluted", "DilutedEarningsLossPerShare", "EarningsPerShareBasicAndDiluted"]},
]

BS = [
    {"key": "cash", "label": "Cash and cash equivalents", "tags": [
        "CashAndCashEquivalentsAtCarryingValue", "CashAndCashEquivalents", "Cash"]},
    {"key": "sti", "label": "Short-term investments", "default0": True, "tags": [
        "ShortTermInvestments", "MarketableSecuritiesCurrent", "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
        "OtherCurrentFinancialAssets", "CurrentInvestments"]},
    {"key": "cash_sti", "label": "Total cash, cash equivalents and short-term investments", "kind": "calc", "calc": "cash + sti"},
    {"key": "receivables", "label": "Accounts receivable", "default0": True, "tags": [
        "AccountsReceivableNetCurrent", "AccountsNotesAndLoansReceivableNetCurrent", "ReceivablesNetCurrent",
        "AccountsAndOtherReceivablesNetCurrent", "TradeAndOtherCurrentReceivables", "CurrentTradeReceivables"]},
    {"key": "inventory", "label": "Inventory", "default0": True, "tags": [
        "InventoryNet", "InventoryNetOfAllowancesCustomerAdvancesAndProgressBillings", "Inventories", "CurrentInventories"],
     "sum": ["InventoryFinishedGoodsNetOfReserves", "InventoryWorkInProcessNetOfReserves", "InventoryRawMaterialsNetOfReserves",
             "EnergyRelatedInventory", "OtherInventorySupplies", "InventoryRawMaterialsAndSupplies"]},
    {"key": "other_ca", "label": "Other current assets", "kind": "resid", "total": "total_ca",
     "parts": ["cash", "sti", "receivables", "inventory"]},
    {"key": "total_ca", "label": "Total current assets", "tags": ["AssetsCurrent", "CurrentAssets"]},
    {"key": "ppe", "label": "Property, plant and equipment", "default0": True, "tags": [
        "PropertyPlantAndEquipmentNet",
        "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization",
        "PropertyPlantAndEquipment"]},
    {"key": "rou", "label": "Right-of-use (lease) assets", "default0": True, "tags": [
        "OperatingLeaseRightOfUseAsset", "RightofuseAssets"]},
    {"key": "goodwill", "label": "Goodwill", "default0": True, "tags": ["Goodwill"]},
    {"key": "intangibles", "label": "Other intangible assets", "default0": True, "tags": [
        "IntangibleAssetsNetExcludingGoodwill", "FiniteLivedIntangibleAssetsNet", "IntangibleAssetsOtherThanGoodwill"]},
    {"key": "investments", "label": "Equity and other investments", "default0": True, "tags": [
        "LongTermInvestments", "MarketableSecuritiesNoncurrent", "EquityMethodInvestments",
        "AvailableForSaleSecuritiesDebtSecuritiesNoncurrent", "InvestmentsAccountedForUsingEquityMethod",
        "NoncurrentFinancialAssets"]},
    {"key": "dta", "label": "Deferred tax assets", "default0": True, "tags": [
        "DeferredIncomeTaxAssetsNet", "DeferredTaxAssets"]},
    {"key": "other_nca", "label": "Other non-current assets", "kind": "resid", "total": "total_nca",
     "parts": ["ppe", "rou", "goodwill", "intangibles", "investments", "dta"]},
    {"key": "total_nca", "label": "Total non-current assets", "kind": "calc", "calc": "total_assets - total_ca"},
    {"key": "total_assets", "label": "Total assets", "tags": ["Assets"]},
    {"key": "payables", "label": "Accounts payable", "default0": True, "tags": [
        "AccountsPayableCurrent", "AccountsPayableAndAccruedLiabilitiesCurrent", "TradeAndOtherCurrentPayables",
        "CurrentTradePayables"]},
    {"key": "current_debt", "label": "Current debt", "default0": True, "tags": [
        "DebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent", "CurrentBorrowings",
        "ShorttermBorrowings"],
     "sum": ["LongTermDebtCurrent", "CommercialPaper", "ShortTermBorrowings", "CurrentPortionOfLongtermBorrowings"]},
    {"key": "other_cl", "label": "Other current liabilities", "kind": "resid", "total": "total_cl",
     "parts": ["payables", "current_debt"]},
    {"key": "total_cl", "label": "Total current liabilities", "tags": ["LiabilitiesCurrent", "CurrentLiabilities"]},
    {"key": "dtl", "label": "Deferred tax liabilities", "default0": True, "tags": [
        "DeferredIncomeTaxLiabilitiesNet", "DeferredTaxLiabilitiesNoncurrent", "DeferredTaxLiabilities"]},
    {"key": "lt_debt", "label": "Long-term debt", "default0": True, "tags": [
        "LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations", "NoncurrentPortionOfNoncurrentBorrowings",
        "LongtermBorrowings", "NoncurrentBorrowings"]},
    {"key": "lease_liab", "label": "Lease liabilities (non-current)", "default0": True, "tags": [
        "OperatingLeaseLiabilityNoncurrent", "NoncurrentLeaseLiabilities"]},
    {"key": "other_ltl", "label": "Other long-term liabilities, net", "kind": "resid", "total": "total_ncl",
     "parts": ["dtl", "lt_debt", "lease_liab"]},
    {"key": "total_ncl", "label": "Total non-current liabilities", "kind": "calc", "calc": "total_liabilities - total_cl"},
    {"key": "total_liabilities", "label": "Total liabilities", "tags": ["Liabilities"],
     "fallback_calc": "total_le - total_equity - temp_equity"},
    {"key": "temp_equity", "label": "Redeemable (temporary) equity", "default0": True, "tags": [
        "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests",
        "RedeemableNoncontrollingInterestEquityCarryingAmount", "TemporaryEquityCarryingAmountAttributableToParent",
        "RedeemableNoncontrollingInterestEquityCommonCarryingAmount"]},
    {"key": "equity_parent", "label": "Shareholders' equity", "tags": [
        "StockholdersEquity", "EquityAttributableToOwnersOfParent"]},
    {"key": "minority_bs", "label": "Minority interest", "default0": True, "tags": [
        "MinorityInterest", "NoncontrollingInterests"]},
    {"key": "total_equity", "label": "Total stockholders' equity", "tags": [
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "Equity"],
     "fallback_calc": "equity_parent + minority_bs"},
    {"key": "total_le", "label": "Total liabilities and stockholders' equity", "tags": [
        "LiabilitiesAndStockholdersEquity", "EquityAndLiabilities"]},
]

EQ = [  # shareholders' equity (parent) roll-forward
    {"key": "eq_open", "label": "Opening balance", "instant_prior": ["StockholdersEquity", "EquityAttributableToOwnersOfParent"]},
    {"key": "shares_issued", "label": "Increase in common shares", "default0": True, "tags": ["IssueOfEquity"],
     "sum": ["StockIssuedDuringPeriodValueNewIssues", "StockIssuedDuringPeriodValueEmployeeStockPurchasePlan",
             "StockIssuedDuringPeriodValueStockOptionsExercised", "StockIssuedDuringPeriodValueEmployeeStockOwnershipPlan",
             "StockIssuedDuringPeriodValueAcquisitions", "StockIssuedDuringPeriodValueConversionOfConvertibleSecurities"],
     "fallback_tags": ["ProceedsFromIssuanceOfCommonStock", "ProceedsFromStockPlans",
                       "ProceedsFromStockOptionsExercised", "ProceedsFromIssuingShares"],
     "fallback_note": "cash received for shares issued (cash flow), used because the equity movement is not tagged"},
    {"key": "sbc", "label": "Share-based compensation", "default0": True, "tags": [
        "AdjustmentsToAdditionalPaidInCapitalSharebasedCompensationRequisiteServicePeriodRecognitionValue",
        "ShareBasedCompensation", "IncreaseDecreaseThroughSharebasedPaymentTransactions"]},
    {"key": "eq_ni", "label": "Net income", "same_as": "net_income"},
    {"key": "dividends", "label": "Dividends", "default0": True, "neg": True, "tags": [
        "DividendsCommonStock", "DividendsCommonStockCash", "Dividends", "DividendsRecognisedAsDistributionsToOwnersOfParent"],
     # declared dividends are often tagged only by equity component (left out of SEC's summary data);
     # then the cash paid is used and labelled as such
     "fallback_tags": ["PaymentsOfDividends", "PaymentsOfDividendsCommonStock", "DividendsPaidClassifiedAsFinancingActivities"],
     "fallback_note": "dividends paid (cash flow), used because declared dividends are not tagged"},
    {"key": "tax_withheld", "label": "Shares withheld for employee taxes", "default0": True, "neg": True, "tags": [
        "AdjustmentsRelatedToTaxWithholdingForShareBasedCompensation",
        "PaymentsRelatedToTaxWithholdingForShareBasedCompensation"]},
    {"key": "buybacks", "label": "Share repurchases", "default0": True, "neg": True, "tags": [
        "StockRepurchasedDuringPeriodValue", "StockRepurchasedAndRetiredDuringPeriodValue",
        "TreasuryStockValueAcquiredCostMethod", "PaymentsForRepurchaseOfCommonStock"]},
    {"key": "oci", "label": "Other comprehensive income / (loss)", "default0": True, "tags": [
        "OtherComprehensiveIncomeLossNetOfTaxPortionAttributableToParent", "OtherComprehensiveIncomeLossNetOfTax",
        "OtherComprehensiveIncome"]},
    {"key": "eq_other", "label": "Other movements", "kind": "eq_resid"},
    {"key": "eq_close", "label": "Closing balance", "same_as": "equity_parent"},
]

CF = [
    {"key": "cash_open", "label": "Opening cash", "instant_prior": None},
    {"key": "cf_ni", "label": "Net income (incl. minority)", "tags": ["ProfitLoss", "NetIncomeLoss"]},
    {"key": "cf_da", "label": "Depreciation and amortisation", "same_as": "da"},
    {"key": "cf_sbc", "label": "Share-based compensation", "default0": True, "tags": [
        "ShareBasedCompensation", "AdjustmentsForSharebasedPayments"]},
    {"key": "cf_other_op", "label": "Working capital and other operating items", "kind": "resid", "total": "cfo",
     "parts": ["cf_ni", "cf_da", "cf_sbc"]},
    {"key": "cfo", "label": "Operating cash flow", "tags": [
        "NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "CashFlowsFromUsedInOperatingActivities"]},
    {"key": "capex", "label": "Capital expenditure", "neg": True, "default0": True, "tags": [
        "PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
        "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"]},
    {"key": "acquisitions", "label": "Acquisitions", "neg": True, "default0": True, "tags": [
        "PaymentsToAcquireBusinessesNetOfCashAcquired"]},
    {"key": "cf_other_inv", "label": "Other investing (investments bought and sold, other)", "kind": "resid",
     "total": "cfi", "parts": ["capex", "acquisitions"]},
    {"key": "cfi", "label": "Investing cash flow", "tags": [
        "NetCashProvidedByUsedInInvestingActivities", "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
        "CashFlowsFromUsedInInvestingActivities"]},
    {"key": "cf_dividends", "label": "Dividends paid", "neg": True, "default0": True, "tags": [
        "PaymentsOfDividends", "PaymentsOfDividendsCommonStock", "DividendsPaidClassifiedAsFinancingActivities"]},
    {"key": "cf_buybacks", "label": "Shares bought back", "neg": True, "default0": True, "tags": [
        "PaymentsForRepurchaseOfCommonStock", "PaymentsToAcquireOrRedeemEntitysShares"]},
    {"key": "cf_other_fin", "label": "Other financing (debt issued and repaid, other)", "kind": "resid",
     "total": "cff", "parts": ["cf_dividends", "cf_buybacks"]},
    {"key": "cff", "label": "Financing cash flow", "tags": [
        "NetCashProvidedByUsedInFinancingActivities", "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
        "CashFlowsFromUsedInFinancingActivities"]},
    {"key": "fx", "label": "Effect of exchange rates", "default0": True, "tags": [
        "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        "EffectOfExchangeRateOnCashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
        "EffectOfExchangeRateOnCashAndCashEquivalents", "EffectOfExchangeRateChangesOnCashAndCashEquivalents"]},
    {"key": "cash_close", "label": "Closing cash (including restricted cash)", "instant": None},
    # restricted cash sits inside the cash flow's closing cash but not in balance-sheet cash; showing it
    # tells investors how much cash is not freely available (liquidity)
    {"key": "cf_restricted", "label": "Less: restricted cash", "kind": "calc", "calc": "cash - cash_close"},
    {"key": "cf_cash_bs", "label": "Cash and cash equivalents per balance sheet", "same_as": "cash"},
]

# subtotals and totals are shown in bold on the check page (and as expandable heads in Deep Dive)
SUBTOTALS = {"gross_profit", "total_opex", "operating_income", "non_operating", "pretax", "ni_continuing", "net_income",
             "cash_sti", "total_ca", "total_nca", "total_assets", "total_cl", "total_ncl", "total_liabilities",
             "total_equity", "total_le", "eq_close", "cfo", "cfi", "cff", "cash_close", "cf_cash_bs"}

STATEMENTS = [("income", "Income statement", IS, "duration"), ("balance", "Balance sheet", BS, "instant"),
              ("equity", "Changes in equity", EQ, "duration"), ("cashflow", "Cash flow statement", CF, "duration")]


# ── fact index and value picking ───────────────────────────────────────────────────
def _days(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


class Facts:
    """All annual-form facts of one company, indexed by tag; picks latest/first-reported values."""

    FORMS = ("10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT", "10-KT/A")

    def __init__(self, ticker):
        fe.init_db()
        con = fe._db()
        self.ticker = ticker
        self.co = con.execute("SELECT * FROM companies WHERE ticker=?", (ticker,)).fetchone()
        rows = con.execute(
            "SELECT f.tag, f.taxonomy, f.unit, f.value, f.period_start, f.period_end, f.form, f.accession_no, "
            "f.filed_date, IFNULL(f.cik, c.registry_id) AS cik, fl.url AS url "
            "FROM facts_raw f JOIN companies c ON c.ticker=f.ticker "
            "LEFT JOIN filings fl ON fl.accession_no=f.accession_no "
            f"WHERE f.ticker=? AND f.taxonomy!='dei' AND f.form IN ({','.join('?' * len(self.FORMS))})",
            (ticker, *self.FORMS)).fetchall()
        con.close()
        self.by_tag = {}
        for r in rows:
            self.by_tag.setdefault(r["tag"], []).append(dict(r))
        self.currency = self._currency()

    def _currency(self):
        # total assets first: foreign filers add convenience translations (e.g. TSMC shows some income lines in
        # USD as well as TWD), but the balance sheet is in the reporting currency
        for t in ("Assets", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenue"):
            units = [r["unit"] for r in self.by_tag.get(t, [])]
            if units:
                return max(set(units), key=units.count)
        return "USD"

    def _unit_ok(self, r, unit):
        if unit == "shares":
            return r["unit"] == "shares"
        if unit == "per_share":
            return r["unit"].endswith("/shares")
        return r["unit"] == self.currency

    def candidates(self, tag, end, kind, unit=None):
        out = []
        for r in self.by_tag.get(tag, []):
            if r["period_end"] != end or not self._unit_ok(r, unit):
                continue
            if kind == "instant" and r["period_start"]:
                continue
            if kind == "duration" and (not r["period_start"] or not 330 <= _days(r["period_start"], end) <= 400):
                continue
            out.append(r)
        return out

    def pick(self, tags, end, kind, unit=None):
        """First tag (in priority order) with a value → (value, source dict) using the latest filing."""
        for tag in tags or []:
            c = self.candidates(tag, end, kind, unit)
            if c:
                latest = max(c, key=lambda r: (r["filed_date"], r["accession_no"]))
                first = min(c, key=lambda r: (r["filed_date"], r["accession_no"]))
                return latest["value"], _src(latest, first)
        return None, None

    def fiscal_year_ends(self):
        """Fiscal year-end dates = end dates of full-year revenue / net income / assets facts in annual reports."""
        ends = set()
        for t in ("NetIncomeLoss", "ProfitLoss", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenue",
                  "ProfitLossAttributableToOwnersOfParent", "RevenueFromContractsWithCustomers"):
            for r in self.by_tag.get(t, []):
                if r["period_start"] and 330 <= _days(r["period_start"], r["period_end"]) <= 400:
                    ends.add(r["period_end"])
        return sorted(ends)


def _src(r, first=None):
    s = {"tag": r["tag"], "taxonomy": r["taxonomy"], "accession_no": r["accession_no"], "form": r["form"],
         "filed": r["filed_date"],
         "url": r.get("url") or fe.filing_urls(r["cik"], r["accession_no"])[1]}
    if first is not None and (first["value"] != r["value"]):
        s["restated"] = {"first_value": first["value"], "first_filed": first["filed_date"],
                         "first_accession_no": first["accession_no"]}
    return s


# ── builder ────────────────────────────────────────────────────────────────────────
def _eval(expr, vals):
    try:
        names = {k: v for k, v in vals.items() if v is not None}
        return eval(expr, {"__builtins__": {}}, names)   # expressions are fixed strings in this file
    except NameError:
        return None


def build(ticker: str, store: bool = True) -> dict:
    T = ticker.upper().strip()
    F = Facts(T)
    if not F.co:
        return {"ticker": T, "error": "Company not ingested yet — run /financials/ingest first."}
    ends_all = F.fiscal_year_ends()
    if not ends_all:
        return {"ticker": T, "error": "No full-year figures found in annual reports."}
    periods = ends_all[-YEARS_SHOWN:]
    # one extra (hidden) year is built so that year-on-year items (increase in invested capital,
    # change in debt) exist for the oldest year shown
    calc_periods = ends_all[-(YEARS_SHOWN + 1):]
    hidden = [e for e in calc_periods if e not in periods]
    prior = {e: (ends_all[i - 1] if i > 0 else None) for i, e in enumerate(ends_all)}

    out = {"ticker": T, "name": F.co["name"], "currency": F.currency, "map_version": MAP_VERSION,
           # newest year first (columns read left to right from the latest year)
           "periods": [{"end": e, "label": _fy_label(e, F.co["fiscal_year_end"]), "ended": "FYE " + _end_words(e)[11:]}
                       for e in reversed(periods)],
           "statements": {}, "checks": [], "built_at": fe._now()}
    vals = {e: {} for e in calc_periods}     # line key → value per period (for formulas and checks)
    for skey, sname, lines, kind in STATEMENTS:
        st = {"name": sname, "lines": []}
        for ln in lines:
            row = {"key": ln["key"], "label": ln["label"], "memo": bool(ln.get("memo")),
                   "subtotal": ln["key"] in SUBTOTALS, "unit": ln.get("unit"), "values": {}}
            for e in calc_periods:
                v, src, formula = _line_value(F, ln, e, prior.get(e), kind, vals[e])
                if v is not None and ln.get("neg") and v > 0:
                    v = -v                    # outflows / reductions shown negative
                vals[e][ln["key"]] = v
                row["values"][e] = {"value": v, "source": src, "formula": formula}
            st["lines"].append(row)
        out["statements"][skey] = st
    # later passes: calculated and residual lines can depend on lines further down (or on other
    # statements), so recompute them until nothing changes (3 passes are enough for this map)
    for _ in range(3):
        for skey, sname, lines, kind in STATEMENTS:
            for row, ln in zip(out["statements"][skey]["lines"], lines):
                derived = ln.get("kind") in ("resid", "eq_resid", "calc") or "same_as" in ln
                if not (derived or ln.get("fallback_calc")):
                    continue
                for e in calc_periods:
                    if not derived and row["values"][e]["source"] is not None:
                        continue              # a tagged value always wins over a fallback formula
                    v, src, formula = _line_value(F, ln, e, prior.get(e), kind, vals[e])
                    vals[e][ln["key"]] = v
                    row["values"][e] = {"value": v, "source": src, "formula": formula}
    out["checks"] = run_checks(F, periods, vals, prior)
    # McKinsey valuation view + free cash flow (reorganised from the audited standard lines)
    import valuation_view
    try:
        import xbrl_face
        face = xbrl_face.face_for(T)
    except Exception as ex:
        print(f"[FIN] face {T}: {ex}", flush=True)
        face = {}
    intang_row = next((r for r in out["statements"]["balance"]["lines"] if r["key"] == "intangibles"), None)
    intang_tags = {e: ((c.get("source") or {}).get("tag")) for e, c in (intang_row or {}).get("values", {}).items()}
    out["checks"] += valuation_view.add(out, vals, calc_periods, periods, F.currency, face, intang_tags, facts=F)
    for st in out["statements"].values():      # drop the hidden helper year from what is shown
        for row in st["lines"]:
            for e in hidden:
                row["values"].pop(e, None)
    # C2: reconcile every residual "Other" line to the filing's own face lines (company-specific items)
    line_src, lines_by_key = {}, {}
    for skey, sname, lines, kind in STATEMENTS:
        for row, ln in zip(out["statements"][skey]["lines"], lines):
            lines_by_key[ln["key"]] = ln
            for e, cell in row["values"].items():
                s = cell.get("source") or {}
                tags = [s["tag"]] if s.get("tag") else [x.get("tag") for x in s.get("sum_of", []) if x.get("tag")]
                line_src[(ln["key"], e)] = tags
    out["face_available"] = bool(face)
    out["checks"] += itemise(out, face, vals, line_src, lines_by_key)
    try:
        out["checks"] += cross_check_yahoo(T, out, vals)
    except Exception as ex:
        out["checks"].append({"id": "C11", "name": "Independent cross-check with Yahoo Finance", "period": "",
                              "status": "n/a", "detail": f"Yahoo unavailable: {str(ex)[:120]}"})
    out["summary"] = {s: sum(1 for c in out["checks"] if c["status"] == s) for s in ("pass", "amber", "red", "n/a")}
    if store:
        _store(T, out)
    return out


# Cash as the cash flow statement defines it, widest first. Opening and closing cash must use the SAME
# definition (a company selling a business reports cash "including disposal group" for a while, e.g. Etsy).
CF_CASH_TAGS = [
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalentsIncludingDisposalGroupAndDiscontinuedOperations",
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "CashAndCashEquivalentsAtCarryingValueIncludingDiscontinuedOperations",
    "CashAndCashEquivalentsAtCarryingValue", "CashAndCashEquivalents", "Cash"]


def _cf_cash(F, e, e_prior):
    """(close value, close source, open value, open source) using one cash definition at both dates."""
    # a total-cash figure can never be below the balance sheet's cash and cash equivalents; some filers use
    # the disposal-group tag for the held-for-sale part only (e.g. J&J's Kenvue cash), so such values are skipped
    bs_tags = ["CashAndCashEquivalentsAtCarryingValue", "CashAndCashEquivalents", "Cash"]

    def plausible(val, d):
        floor, _ = F.pick(bs_tags, d, "instant")
        return val is not None and (floor is None or val >= floor * 0.995)
    if e_prior:
        for tag in CF_CASH_TAGS:
            c, cs = F.pick([tag], e, "instant")
            o, os_ = F.pick([tag], e_prior, "instant")
            if plausible(c, e) and plausible(o, e_prior):
                return c, cs, o, os_
    def first_plausible(d):
        for tag in CF_CASH_TAGS:
            val, s = F.pick([tag], d, "instant")
            if plausible(val, d):
                return val, s
        return None, None
    c, cs = first_plausible(e)
    o, os_ = first_plausible(e_prior) if e_prior else (None, None)
    return c, cs, o, os_


def _line_value(F, ln, e, e_prior, kind, v):
    unit = ln.get("unit")
    k = ln.get("kind", "tag")
    if ln["key"] in ("cash_open", "cash_close"):
        c, cs, o, os_ = _cf_cash(F, e, e_prior)
        return (o, os_, None) if ln["key"] == "cash_open" else (c, cs, None)
    if "same_as" in ln:
        return v.get(ln["same_as"]), None, f"= {ln['same_as']}"
    if "instant_prior" in ln:
        if not e_prior:
            return None, None, None
        val, src = F.pick(ln["instant_prior"], e_prior, "instant")
        return val, src, None
    if "instant" in ln:
        val, src = F.pick(ln["instant"], e, "instant")
        return val, src, None
    if k == "calc":
        r = _eval(ln["calc"], v)
        return r, None, ln["calc"]
    if k == "resid":
        tot = v.get(ln["total"])
        if tot is None:
            return None, None, None
        parts = [v.get(p) or 0 for p in ln["parts"]]
        return tot - sum(parts), None, f"{ln['total']} − (" + " + ".join(ln["parts"]) + ")"
    if k == "eq_resid":
        need = ["eq_close", "eq_open"]
        if any(v.get(n) is None for n in need):
            return None, None, None
        moves = sum(v.get(n) or 0 for n in ("shares_issued", "sbc", "eq_ni", "dividends", "tax_withheld", "buybacks", "oci"))
        return v["eq_close"] - v["eq_open"] - moves, None, "closing − opening − listed movements"
    val, src = F.pick(ln.get("tags"), e, kind, unit)
    if val is None and ln.get("sum"):
        parts = [(t, F.pick([t], e, kind, unit)) for t in ln["sum"]]
        parts = [(t, p) for t, p in parts if p[0] is not None]
        if parts:
            return (sum(p[0] for _, p in parts), {"sum_of": [p[1] for _, p in parts]},
                    " + ".join(t for t, _ in parts))
    if val is None and ln.get("fallback_tags"):
        val, src = F.pick(ln["fallback_tags"], e, kind, unit)
        if val is not None:
            src = dict(src, note=ln.get("fallback_note"))
            return val, src, None
    if val is None and ln.get("fallback_calc"):
        exprs = ln["fallback_calc"] if isinstance(ln["fallback_calc"], list) else [ln["fallback_calc"]]
        for expr in exprs:                     # first formula whose inputs all exist
            r = _eval(expr, v)
            if r is not None:
                return r, None, expr
    if val is None and ln.get("default0"):
        return 0.0, None, "not reported (0)"
    return val, src, None


def _fy_label(end, fye=None):
    # fiscal years are named by the calendar year in which they end (NVIDIA's year to Jan 2026 = FY2026)
    return f"FY{date.fromisoformat(end).year}"


def _end_words(end):
    d = date.fromisoformat(end)
    return f"year ended {d.day} {d.strftime('%b')} {d.year}"


# ── checks ─────────────────────────────────────────────────────────────────────────
def _chk(cid, name, period, expected, actual, tol_base, tol_pct, detail="", amber_only=False):
    if expected is None or actual is None:
        return {"id": cid, "name": name, "period": period, "status": "n/a", "detail": detail or "inputs missing"}
    diff = actual - expected
    tol = abs(tol_base or 0) * tol_pct
    if abs(diff) <= max(tol, 1.0):
        st = "pass"
    elif amber_only or abs(diff) <= 3 * max(tol, 1.0):
        st = "amber"
    else:
        st = "red"
    return {"id": cid, "name": name, "period": period, "expected": expected, "actual": actual,
            "difference": diff, "tolerance": tol, "status": st, "detail": detail}


def run_checks(F, periods, vals, prior):
    out = []
    for e in periods:
        v = vals[e]
        ta = v.get("total_assets")
        # C1 — balance sheet balances (filed totals, independent tags)
        out.append(_chk("C1", "Balance sheet balances: assets = liabilities + equity", e,
                        ta, (v.get("total_liabilities") or 0) + (v.get("temp_equity") or 0) + (v.get("total_equity") or 0)
                        if v.get("total_liabilities") is not None else None,
                        ta, 0.001, "liabilities + redeemable (temporary) equity + total equity"))
        # C2 — subtotals: our gross profit vs filed GrossProfit; size of each "Other" line
        gp_rep, _ = F.pick(["GrossProfit"], e, "duration")
        out.append(_chk("C2a", "Gross profit: revenue − cost of revenue = filed gross profit", e,
                        gp_rep, v.get("gross_profit"), gp_rep, 0.005,
                        "" if gp_rep is not None else "company does not tag gross profit"))
        # C3 — cash roll-forward
        if v.get("cash_open") is not None:
            calc = v["cash_open"] + (v.get("cfo") or 0) + (v.get("cfi") or 0) + (v.get("cff") or 0) + (v.get("fx") or 0)
            out.append(_chk("C3", "Cash roll-forward: opening + operating + investing + financing + FX = closing", e,
                            v.get("cash_close"), calc, v.get("cash_close"), 0.005))
        else:
            out.append({"id": "C3", "name": "Cash roll-forward", "period": e, "status": "n/a",
                        "detail": "no opening balance (first year in the window)"})
        # C4 — cash flow closing cash ties to balance-sheet cash (+ restricted cash where it is tagged)
        restricted = 0.0
        for rt in (["RestrictedCashAndCashEquivalentsAtCarryingValue"], ["RestrictedCashCurrent"],
                   ["RestrictedCashNoncurrent"], ["RestrictedCashAndCashEquivalentsNoncurrent"],
                   ["RestrictedCashAndCashEquivalentsCurrent"], ["RestrictedCash"]):
            rv, _ = F.pick(rt, e, "instant")
            restricted += rv or 0.0
        if restricted and rt:
            # several restricted-cash tags can overlap; prefer the all-in tag when it exists
            allin, _ = F.pick(["RestrictedCashAndCashEquivalentsAtCarryingValue", "RestrictedCash"], e, "instant")
            restricted = allin if allin else restricted
        bs_cash = None if v.get("cash") is None else v["cash"] + restricted
        out.append(_chk("C4", "Cash flow closing cash = balance-sheet cash + restricted cash", e, bs_cash,
                        v.get("cash_close"), bs_cash, 0.01,
                        (f"includes tagged restricted cash {restricted / 1e6:,.0f}m. " if restricted else "") +
                        "Any remaining gap is usually restricted cash that is not tagged separately.", amber_only=True))
        # C5 — net income ties: income statement vs cash flow starting point
        ni_total = None if v.get("net_income") is None else v["net_income"] + (v.get("minority") or 0)
        out.append(_chk("C5", "Net income ties: income statement (incl. minority) = cash flow starting net income", e,
                        ni_total, v.get("cf_ni"), ni_total, 0.001))
        out.append(_chk("C5b", "Net income bridge: continuing + discontinued − minority = net income to shareholders", e,
                        v.get("net_income"),
                        None if v.get("ni_continuing") is None else v["ni_continuing"] + (v.get("discontinued") or 0) - (v.get("minority") or 0),
                        v.get("net_income"), 0.01, amber_only=True))
        # C6 — equity roll-forward: size of unexplained movements
        if v.get("eq_other") is not None and v.get("eq_close") is not None:
            # measured against the larger of opening/closing equity and 2% of total assets, so companies
            # with equity near zero or negative (Boeing) do not produce meaningless percentages
            base = max(abs(v["eq_close"]), abs(v.get("eq_open") or 0), 0.02 * abs(ta or 0), 1.0)
            share = abs(v["eq_other"]) / base
            out.append({"id": "C6", "name": "Equity roll-forward: unexplained movements", "period": e,
                        "expected": 0.0, "actual": v["eq_other"], "status": "pass" if share <= 0.01 else "amber",
                        "detail": f"{v['eq_other'] / 1e6:,.0f}m = {share:.1%} of equity (flag above 1%)"})
        else:
            out.append({"id": "C6", "name": "Equity roll-forward", "period": e, "status": "n/a"})
        # C12 — sign and scale sanity
        bad = []
        if (v.get("revenue") or 0) < 0: bad.append("negative revenue")
        if (ta or 0) <= 0: bad.append("no total assets")
        e_prior = prior.get(e)
        out.append({"id": "C12", "name": "Sign and scale sanity", "period": e,
                    "status": "pass" if not bad else "amber", "detail": ", ".join(bad) or "ok"})
    return out


# What a company's own filed "Other" lines are called, and which of our separate lines it may already
# include inside them (note-level items such as lease assets or deferred tax that we show separately).
OTHER_RULES = {
    "other_opex": {"kind": "duration",
                   "filed": ["OtherCostAndExpenseOperating", "FulfillmentExpense", "TechnologyAndInfrastructureExpense",
                             "TechnologyAndContentExpense", "RestructuringCharges", "AmortizationOfIntangibleAssets",
                             "GoodwillImpairmentLoss", "AssetImpairmentCharges"],
                   "inside": []},
    "other_ca": {"filed": ["OtherAssetsCurrent", "NontradeReceivablesCurrent", "PrepaidExpenseAndOtherAssetsCurrent",
                           "PrepaidExpenseCurrent", "OtherReceivablesCurrent", "OtherCurrentAssets",
                           "OtherCurrentNonfinancialAssets", "IncomeTaxesReceivable", "DeferredCostsCurrent"],
                 "inside": []},
    "other_nca": {"filed": ["OtherAssetsNoncurrent", "OtherNoncurrentAssets", "OtherNoncurrentNonfinancialAssets"],
                  "inside": ["rou", "dta", "intangibles", "investments"]},
    "other_cl": {"filed": ["OtherLiabilitiesCurrent", "AccruedLiabilitiesCurrent", "ContractWithCustomerLiabilityCurrent",
                           "EmployeeRelatedLiabilitiesCurrent", "TaxesPayableCurrent", "AccruedIncomeTaxesCurrent",
                           "DeferredRevenueCurrent", "OtherCurrentLiabilities", "OperatingLeaseLiabilityCurrent"],
                 "inside": ["OperatingLeaseLiabilityCurrent"]},
    "other_ltl": {"filed": ["OtherLiabilitiesNoncurrent", "OtherNoncurrentLiabilities",
                            "PensionAndOtherPostretirementDefinedBenefitPlansLiabilitiesNoncurrent",
                            "LiabilityForUncertainTaxPositionsNoncurrent", "AccruedIncomeTaxesNoncurrent",
                            "ContractWithCustomerLiabilityNoncurrent"],
                  "inside": ["lease_liab", "dtl", "AccruedIncomeTaxesNoncurrent"]},
}


def _other_check(F, e, v, key, total, label):
    """C2: is the 'Other' line explained by the company's own filed 'Other' items?

    unexplained = our residual − the filed other items. When the company keeps some of our separate
    lines (for example lease assets) inside its own 'Other' figure, they are counted twice; the check
    tries each combination of those and accepts the one that explains the gap (deterministic)."""
    o, t = v.get(key), v.get(total)
    name = f"Coverage: '{label}' explained by tagged items"
    if o is None or not t:
        return {"id": "C2", "name": name, "period": e, "status": "n/a"}
    rule = OTHER_RULES.get(key)
    if rule:   # any filed item after the main "Other" tag may sit on the face OR inside the main figure
        rule = {"kind": rule.get("kind", "instant"), "filed": rule["filed"],
                "inside": list(dict.fromkeys(rule["inside"] + rule["filed"][1:]))}
    if not rule:
        share = abs(o) / abs(t)
        return {"id": "C2", "name": name, "period": e, "expected": 0.0, "actual": o,
                "status": "pass" if share <= 0.02 else "amber", "detail": f"{share:.1%} of {total} unexplained"}
    filed = {}
    for tag in rule["filed"]:
        fv, _ = F.pick([tag], e, rule["kind"])
        if fv is not None:
            filed[tag] = fv
    base = o - sum(filed.values())
    inside = []
    for k in rule["inside"]:
        amt = filed.get(k) if k in filed else v.get(k)
        if amt:
            inside.append((k, amt))
    best = (abs(base), [], base)
    from itertools import combinations
    for n in range(1, len(inside) + 1):
        for combo in combinations(inside, n):
            rem = base + sum(a for _, a in combo)
            if abs(rem) < best[0]:
                best = (abs(rem), [k for k, _ in combo], rem)
    rem = best[2]
    share = abs(rem) / abs(t)
    # coverage measure, not a correctness check: the statement still adds up (the line is a residual
    # against filed totals). Amber = part of the line sits in company-specific items, which SEC's summary
    # data leaves out; they are itemised once full filings are read.
    status = "pass" if share <= 0.02 else "amber"
    detail = (f"{share:.1%} of {total} ({rem / 1e6:,.0f}m) is not explained by standard tagged items"
              + ("" if share <= 0.02 else " — likely company-specific line items, itemised when full filings are read")
              + f". Tagged items used: {', '.join(filed) or 'none'}")
    if best[1]:
        detail += f"; already inside the filed 'Other' figure: {', '.join(best[1])} (shown separately here)"
    return {"id": "C2", "name": name, "period": e, "expected": 0.0, "actual": rem, "difference": rem,
            "status": status, "detail": detail}


# ── C11: independent cross-check with Yahoo Finance (never changes an SEC figure) ─────
YAHOO_LINES = [   # (our line key, Yahoo statement, Yahoo row names in priority order, sign to match ours)
    ("revenue", "is", ["Total Revenue", "Operating Revenue"], 1),
    ("cost_of_revenue", "is", ["Cost Of Revenue", "Reconciled Cost Of Revenue"], 1),
    ("gross_profit", "is", ["Gross Profit"], 1),
    ("rnd", "is", ["Research And Development"], 1),
    ("sga", "is", ["Selling General And Administration"], 1),
    ("operating_income", "is", ["Operating Income", "Total Operating Income As Reported"], 1),
    ("pretax", "is", ["Pretax Income"], 1),
    ("tax", "is", ["Tax Provision"], 1),
    ("net_income", "is", ["Net Income Common Stockholders", "Net Income"], 1),
    ("diluted_shares", "is", ["Diluted Average Shares"], 1),
    ("eps_diluted", "is", ["Diluted EPS"], 1),
    ("cash", "bs", ["Cash And Cash Equivalents"], 1),
    ("receivables", "bs", ["Accounts Receivable", "Receivables"], 1),
    ("inventory", "bs", ["Inventory"], 1),
    ("total_ca", "bs", ["Current Assets"], 1),
    ("goodwill", "bs", ["Goodwill"], 1),
    ("total_assets", "bs", ["Total Assets"], 1),
    ("payables", "bs", ["Accounts Payable", "Payables"], 1),
    ("total_cl", "bs", ["Current Liabilities"], 1),
    ("lt_debt", "bs", ["Long Term Debt"], 1),
    ("total_liabilities", "bs", ["Total Liabilities Net Minority Interest"], 1),
    ("equity_parent", "bs", ["Stockholders Equity", "Common Stock Equity"], 1),
    ("cfo", "cf", ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"], 1),
    ("capex", "cf", ["Capital Expenditure"], 1),
    ("cfi", "cf", ["Investing Cash Flow", "Cash Flow From Continuing Investing Activities"], 1),
    ("cf_dividends", "cf", ["Cash Dividends Paid", "Common Stock Dividend Paid"], 1),
    ("cf_buybacks", "cf", ["Repurchase Of Capital Stock", "Common Stock Payments"], 1),
    ("cff", "cf", ["Financing Cash Flow", "Cash Flow From Continuing Financing Activities"], 1),
    ("cf_sbc", "cf", ["Stock Based Compensation"], 1),
    ("cash_close", "cf", ["End Cash Position"], 1),
]
_yahoo_cache = {}


def _yahoo(T):
    import time as _t
    hit = _yahoo_cache.get(T)
    if hit and _t.time() - hit[0] < 86400:
        return hit[1]
    import yfinance as yf
    tk = yf.Ticker(T.replace(".", "-") if not T.endswith(".L") else T)
    data = {"is": tk.income_stmt, "bs": tk.balance_sheet, "cf": tk.cashflow}
    try:
        cur = (tk.get_info() or {}).get("financialCurrency")
    except Exception:
        cur = None
    res = {"data": data, "currency": cur}
    _yahoo_cache[T] = (_t.time(), res)
    return res


def cross_check_yahoo(T, out, vals):
    from datetime import date as _d
    y = _yahoo(T)
    if y["currency"] and y["currency"] != out["currency"]:
        return [{"id": "C11", "name": "Independent cross-check with Yahoo Finance", "period": "", "status": "n/a",
                 "detail": f"Yahoo reports in {y['currency']}, filings in {out['currency']}; not comparable"}]
    checks = []
    for p in out["periods"]:
        e = p["end"]
        ed = _d.fromisoformat(e)
        for key, st, names, sign in YAHOO_LINES:
            df = y["data"].get(st)
            ours = vals[e].get(key)
            name = f"Yahoo cross-check: {key.replace('_', ' ')}"
            if df is None or df.empty or ours is None:
                continue
            col = next((c for c in df.columns if abs((c.date() - ed).days) <= 7), None)
            row = next((n for n in names if n in df.index), None)
            if col is None or row is None:
                continue
            yv = df.at[row, col]
            try:
                yv = float(yv) * sign
            except (TypeError, ValueError):
                continue
            if yv != yv:   # NaN
                continue
            if key in ("capex", "cf_dividends", "cf_buybacks") and yv > 0:
                yv = -yv
            base = max(abs(ours), abs(yv), 1.0)
            diff = ours - yv
            ok = abs(diff) <= 0.02 * base
            checks.append({"id": "C11", "name": name, "period": e, "expected": yv, "actual": ours, "difference": diff,
                           "status": "pass" if ok else "amber",
                           "detail": "matches Yahoo within 2%" if ok else
                           f"SEC figure kept; Yahoo differs by {diff / base:.1%} (Yahoo may define the line differently)"})
    if not checks:
        checks.append({"id": "C11", "name": "Independent cross-check with Yahoo Finance", "period": "", "status": "n/a",
                       "detail": "no overlapping Yahoo years"})
    return checks


# ── itemising "Other" lines from the filing's own face statements (xbrl_face.py) ─────
COVERAGE_OK = 0.97      # standard lines must cover ≥ 97% of a subtotal; otherwise company items are listed

FACE_SECTIONS = {   # residual line → (face statement, section, our standard lines that sit in that section)
    "other_ca": ("BS", "CA", ["cash", "sti", "receivables", "inventory"], "total_ca"),
    "other_nca": ("BS", "NCA", ["ppe", "rou", "goodwill", "intangibles", "investments", "dta"], "total_nca"),
    "other_cl": ("BS", "CL", ["payables", "current_debt"], "total_cl"),
    "other_ltl": ("BS", "NCL", ["dtl", "lt_debt", "lease_liab"], "total_ncl"),
    "other_opex": ("IS", "OPEX", ["rnd", "sga"], "total_opex"),
    "cf_other_op": ("CF", "CFO", ["cf_ni", "cf_da", "cf_sbc"], "cfo"),
    "cf_other_inv": ("CF", "CFI", ["capex", "acquisitions"], "cfi"),
    "cf_other_fin": ("CF", "CFF", ["cf_dividends", "cf_buybacks"], "cff"),
}
_TOT = {
    "ca": {"AssetsCurrent", "CurrentAssets"}, "assets": {"Assets"},
    "cl": {"LiabilitiesCurrent", "CurrentLiabilities"}, "liab": {"Liabilities"},
    "eq": {"StockholdersEquity", "EquityAttributableToOwnersOfParent", "CommitmentsAndContingencies",
           "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", "Equity",
           "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests",
           "RedeemableNoncontrollingInterestEquityCarryingAmount", "LiabilitiesAndStockholdersEquity"},
    "opinc": {"OperatingIncomeLoss", "ProfitLossFromOperatingActivities"},
    "top": {"Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "Revenue", "SalesRevenueNet",
            "GrossProfit", "CostOfRevenue", "CostOfGoodsAndServicesSold"},
    "cfo": {"NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            "CashFlowsFromUsedInOperatingActivities"},
    "cfi": {"NetCashProvidedByUsedInInvestingActivities", "NetCashProvidedByUsedInInvestingActivitiesContinuingOperations",
            "CashFlowsFromUsedInInvestingActivities"},
    "cff": {"NetCashProvidedByUsedInFinancingActivities", "NetCashProvidedByUsedInFinancingActivitiesContinuingOperations",
            "CashFlowsFromUsedInFinancingActivities"},
    "subtot": {"CostsAndExpenses", "OperatingExpenses", "OperatingCostsAndExpenses", "AssetsNoncurrent",
               "LiabilitiesNoncurrent", "NoncurrentAssets", "NoncurrentLiabilities"},
}


def _local(concept):
    return concept.split("_", 1)[1] if "_" in concept else concept


def _sections(items, stmt):
    """Split one period's face items into sections by the position of the filed totals."""
    pos = {}
    for i, it in enumerate(items):
        loc = _local(it["concept"])
        for k, names in _TOT.items():
            if loc in names and k not in pos:
                pos[k] = i
    sec = {}
    n = len(items)
    if stmt == "BS" and "ca" in pos and "assets" in pos:
        cl = pos.get("cl")
        # where non-current liabilities end: the total-liabilities line, or (when a company has none,
        # e.g. Amazon) the first equity / commitments line
        end_ncl = pos.get("liab") or next((i for i in range(cl + 1 if cl is not None else n, n)
                                          if _is_equity(_local(items[i]["concept"]))), n)
        sec["CA"] = (0, pos["ca"])
        sec["NCA"] = (pos["ca"] + 1, pos["assets"])
        if cl is not None:
            sec["CL"] = (pos["assets"] + 1, cl)
            sec["NCL"] = (cl + 1, end_ncl)
    elif stmt == "IS" and "opinc" in pos:
        start = max([i for i, it in enumerate(items[:pos["opinc"]]) if _local(it["concept"]) in _TOT["top"]] or [0])
        sec["OPEX"] = (start + 1, pos["opinc"])
    elif stmt == "CF" and "cfo" in pos:
        # sections follow the company's own order (Microsoft shows financing before investing)
        order = sorted((pos[k], k) for k in ("cfo", "cfi", "cff") if k in pos)
        prev = -1
        for p, k in order:
            sec[{"cfo": "CFO", "cfi": "CFI", "cff": "CFF"}[k]] = (prev + 1, p)
            prev = p
    out = {}
    for name, (a, b) in sec.items():
        cand = []
        for i in range(a, b):
            it = items[i]
            if it["value"] is None or _local(it["concept"]) in _TOT["subtot"] or \
                    any(_local(it["concept"]) in names for names in _TOT.values()):
                continue
            # a line that equals the sum of the deeper lines beneath it is a subtotal of them
            kids, j = [], i + 1
            while j < b and items[j]["depth"] > it["depth"]:
                if items[j]["value"] is not None and items[j]["depth"] == it["depth"] + 1:
                    kids.append(items[j]["value"])
                j += 1
            if len(kids) >= 2 and _close(sum(kids), it["value"]):
                continue
            cand.append(it)
        # a line that equals the sum of the 2+ lines just before it is a subtotal too
        chosen = []
        for it in cand:
            run, is_sub = 0.0, False
            for k, prev_it in enumerate(reversed(chosen)):
                run += prev_it["value"]
                if k >= 1 and _close(run, it["value"]):
                    is_sub = True
                    break
            if not is_sub:
                chosen.append(it)
        out[name] = chosen
    return out


def _close(a, b):
    return abs(a - b) <= max(0.001 * max(abs(a), abs(b)), 1.0)


_EQUITY_PREFIXES = ("PreferredStock", "CommonStock", "TreasuryStock", "AdditionalPaidInCapital", "RetainedEarnings",
                    "AccumulatedOtherComprehensive", "StockholdersEquity", "CommitmentsAndContingencies",
                    "TemporaryEquity", "RedeemableNoncontrollingInterest", "IssuedCapital", "SharePremium",
                    "EquityAttributable", "MinorityInterest", "NoncontrollingInterest")


def _is_equity(local):
    return local.startswith(_EQUITY_PREFIXES) or local in _TOT["eq"]


def itemise(out, face, vals, line_src, lines_by_key):
    """Attach company items to each residual line and reconcile it to the face (check C2)."""
    checks = []
    periods = [p["end"] for p in out["periods"]]
    for key, (stmt, secname, parts, total) in FACE_SECTIONS.items():
        row = next((r for st in out["statements"].values() for r in st["lines"] if r["key"] == key), None)
        if row is None:
            continue
        items_by_label = {}
        for e in periods:
            v = vals[e]
            o, t = v.get(key), v.get(total)
            label = lines_by_key[key]["label"]
            name = f"Coverage: '{label}' reconciled to the filing's own lines"
            fitems = (face.get(stmt) or {}).get(e)
            if o is None or not t:
                checks.append({"id": "C2", "name": name, "period": e, "status": "n/a"})
                continue
            if not fitems:
                checks.append(_other_check_fallback(key, e, v, total, label, name))
                continue
            secs = _sections(fitems, stmt)
            if secname not in secs:
                checks.append({"id": "C2", "name": name, "period": e, "status": "n/a",
                               "detail": "section not found on the filing's face statement"})
                continue
            used = set()
            for p in parts + [total]:
                used |= _cand_tags(p, lines_by_key)
            face_other, not_on_face, listed = 0.0, 0.0, []
            sec_locals = {_local(it["concept"]) for it in secs[secname]}
            for it in secs[secname]:
                loc = _local(it["concept"])
                if loc in used:
                    continue
                if stmt == "CF":
                    val = it["value"] * it["sign"]
                elif stmt == "IS" and "Income" in loc:
                    val = -it["value"]         # an income-type line inside operating costs reduces costs
                else:
                    val = it["value"]
                face_other += val
                listed.append((it["label"], it["concept"], val))
            for p in parts:
                tags = _cand_tags(p, lines_by_key)
                pv = v.get(p) or 0.0
                if pv and tags and not (tags & sec_locals):
                    not_on_face += pv          # we show this separately; the company keeps it inside its own lines
                    listed.append((f"less: {lines_by_key[p]['label']} (shown separately)", "", -pv))
            expected = face_other - not_on_face
            diff = o - expected
            cover = 1 - abs(o) / abs(t)
            tie = abs(diff) <= max(0.005 * abs(t), 1.0)
            for lab, con, val in listed:
                items_by_label.setdefault(lab, {"label": lab, "concept": con, "values": {}})["values"][e] = val
            checks.append({"id": "C2", "name": name, "period": e, "expected": expected, "actual": o, "difference": diff,
                           "status": "pass" if tie else "amber",
                           "detail": (f"standard lines cover {cover:.1%} of {total}; 'Other' "
                                      + ("ties exactly to the filing's own lines" if tie else
                                         f"differs from the filing's own lines by {diff / 1e6:,.0f}m")
                                      + (" — company items listed below the line" if cover < COVERAGE_OK else ""))})
            row.setdefault("coverage", {})[e] = round(cover, 4)
        if items_by_label:
            row["items"] = list(items_by_label.values())
            row["show_items"] = any(c < COVERAGE_OK for c in (row.get("coverage") or {}).values())
    return checks


def _cand_tags(key, lines_by_key, _seen=None):
    """Every tag that can feed a standard line (all equivalent names), following 'same_as' links."""
    ln = lines_by_key.get(key) or {}
    if "same_as" in ln:
        _seen = _seen or set()
        if key in _seen:
            return set()
        _seen.add(key)
        return _cand_tags(ln["same_as"], lines_by_key, _seen)
    out = set()
    for f in ("tags", "sum", "fallback_tags", "instant", "instant_prior"):
        out |= set(ln.get(f) or [])
    return out


def _other_check_fallback(key, e, v, total, label, name):
    o, t = v.get(key), v.get(total)
    cover = 1 - abs(o) / abs(t)
    return {"id": "C2", "name": name, "period": e, "expected": 0.0, "actual": o,
            "status": "pass" if cover >= COVERAGE_OK else "amber",
            "detail": f"standard lines cover {cover:.1%} of {total} (filing face not read yet)"}


def _store(T, out):
    con = fe._db()
    con.execute("DELETE FROM statements WHERE ticker=? AND period_type='FY'", (T,))
    con.execute("DELETE FROM checks WHERE ticker=? AND period_type='FY'", (T,))
    now = out["built_at"]
    for skey, st in out["statements"].items():
        for row in st["lines"]:
            for e, cell in row["values"].items():
                con.execute("INSERT OR REPLACE INTO statements VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (T, e, "FY", skey, row["key"], cell["value"], json.dumps(cell["source"]) if cell["source"] else None,
                             cell["formula"], MAP_VERSION, now))
    for c in out["checks"]:
        con.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (T, c["period"], "FY", c["id"] + ("" if c["id"] != "C2" else ":" + c["name"][:40]),
                     c.get("expected"), c.get("actual"), c.get("difference"), c.get("tolerance"), c["status"],
                     c.get("detail"), now))
    con.commit()
    con.close()


# ── internal check page (HTML) ─────────────────────────────────────────────────────
def _fmt(v, unit=None):
    if v is None:
        return "—"
    if unit == "ratio":
        return f"{v:.1%}"
    if unit == "per_share":
        return f"{v:,.2f}"
    m = v / 1e6
    return f"({abs(m):,.0f})" if m < 0 else f"{m:,.0f}"


def render_html(out: dict) -> str:
    if out.get("error"):
        return f"<p>{out['error']}</p>"
    per = out["periods"]
    h = [f"<!doctype html><meta name='robots' content='noindex'><title>{out['ticker']} — statements check</title>",
         "<style>body{font:13px/1.45 system-ui;margin:24px;color:#111}table{border-collapse:collapse;margin:8px 0 22px}"
         "td,th{padding:3px 10px;border-bottom:1px solid #eee;text-align:right}td:first-child,th:first-child{text-align:left}"
         "a{color:#0b5;text-decoration:none}.memo td{color:#888}.calc{font-style:italic;color:#555}.r{color:#c60;font-size:10px}"
         ".pass{color:#080}.amber{color:#b70}.red{color:#c00;font-weight:600}.na{color:#999}h2{margin-top:26px}</style>",
         f"<h1>{out['name']} ({out['ticker']}) — standard annual statements</h1>",
         f"<p>Currency: {out['currency']} millions (EPS in units). Built {out['built_at']} · map v{out['map_version']}. "
         "Green link = value from the SEC filing (click for the source). Italic = calculated by code (hover for formula). "
         "<span class='r'>r</span> = restated since first reported.</p>",
         "<p>Checks: " + " · ".join(f"<span class='{k.replace('/', '')}'>{k}: {n}</span>" for k, n in out["summary"].items()) + "</p>"]
    for skey, st in out["statements"].items():
        h.append(f"<h2>{st['name']}</h2><table><tr><th></th>" + "".join(f"<th>{p['label']}<br><small>{p['ended']}</small></th>" for p in per) + "</tr>")
        for row in st["lines"]:
            if row.get("heading"):
                h.append(f"<tr><td colspan='{len(per) + 1}' style='font-weight:700;color:#b70;padding-top:12px'>{row['label']}</td></tr>")
                continue
            unit = row.get("unit") or next((ln.get("unit") for _, _, L, _ in STATEMENTS for ln in L
                                            if ln["key"] == row["key"]), None)
            tds = []
            for p in per:
                c = row["values"][p["end"]]
                txt = _fmt(c["value"], unit) if unit != "shares" else ("—" if c["value"] is None else f"{c['value'] / 1e6:,.0f}")
                s = c["source"]
                if s and s.get("url"):
                    r = " <span class='r'>r</span>" if s.get("restated") else ""
                    if s.get("derived"):
                        r += f" <span class='r' title='derived: {s['derived']}'>d</span>"
                    tds.append(f"<td><a href='{s['url']}' target='_blank' title='{s['tag']} · {s['form']} filed {s['filed']}'>{txt}</a>{r}</td>")
                elif s and s.get("sum_of"):
                    tds.append(f"<td class='calc' title='sum of tagged items: {c['formula']}'>{txt}</td>")
                else:
                    tds.append(f"<td class='calc' title='{c['formula'] or ''}'>{txt}</td>")
            bold = " style='font-weight:600;border-top:1px solid #ccc'" if row["key"] in SUBTOTALS else ""
            h.append(f"<tr class='{'memo' if row['memo'] else ''}'{bold}><td>{row['label']}</td>{''.join(tds)}</tr>")
            if row.get("items") and row.get("show_items"):
                for it in row["items"]:
                    cells = "".join(f"<td class='memo' style='color:#888'>{_fmt(it['values'].get(p['end']))}</td>" for p in per)
                    h.append(f"<tr class='memo'><td style='padding-left:26px;color:#888' title='{it['concept']}'>"
                             f"{it['label']}</td>{cells}</tr>")
        h.append("</table>")
    h.append("<h2>Checks</h2><table><tr><th>ID</th><th>Check</th><th>Period</th><th>Expected</th><th>Actual</th><th>Difference</th><th>Status</th><th>Note</th></tr>")
    for c in out["checks"]:
        cls = c["status"].replace("/", "")
        fx = lambda x: "—" if x is None else (f"{x:.1%}" if isinstance(x, float) and abs(x) < 1.5 and c["id"] in ("C2",) else _fmt(x))
        h.append(f"<tr><td>{c['id']}</td><td>{c['name']}</td><td>{c['period']}</td><td>{fx(c.get('expected'))}</td>"
                 f"<td>{fx(c.get('actual'))}</td><td>{fx(c.get('difference'))}</td><td class='{cls}'>{c['status']}</td><td>{c.get('detail', '')}</td></tr>")
    h.append("</table>")
    return "".join(h)
