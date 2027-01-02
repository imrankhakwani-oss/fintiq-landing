"""
Fintiq API — FastAPI backend for fintiq.uk
Serves: /bulletin, /market-data, /earnings, /health
Deployed to: api.fintiq.uk (Railway)
"""
import os, json, time, threading, requests
from datetime import datetime, timedelta, timezone
from typing import Optional
from concurrent.futures import ThreadPoolExecutor
import yfinance as yf
import pandas as pd
from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
import anthropic

# ── OpenBB — must import in main thread before FastAPI worker threads start ────
try:
    from openbb import obb as _obb
    _OBB_AVAILABLE = True
except Exception as _obb_err:
    _obb = None
    _OBB_AVAILABLE = False

# ── Config ─────────────────────────────────────────────────────────────────────
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
FMP_KEY           = os.environ.get("FMP_KEY", "")
FMP_BASE          = "https://financialmodelingprep.com/api"
REFRESH_TOKEN     = os.environ.get("REFRESH_TOKEN", "")
TAVILY_API_KEY    = os.environ.get("TAVILY_API_KEY", "")
FRED_API_KEY      = os.environ.get("FRED_API_KEY", "")
FRED_BASE         = "https://api.stlouisfed.org/fred/series/observations"

# ── Upstash Redis — persistent KV cache (survives Railway cold starts) ─────────
# Set UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN in Railway env vars.
# If not configured the code falls back to in-memory /tmp only (original behaviour).
_UPSTASH_URL   = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
_UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
_UPSTASH_OK    = bool(_UPSTASH_URL and _UPSTASH_TOKEN)

def _kv_get(key: str):
    """Fetch a JSON blob from Upstash Redis.
    Returns (data_dict, saved_at_float) or (None, 0) if missing / not configured."""
    if not _UPSTASH_OK:
        return None, 0
    try:
        r = requests.get(
            f"{_UPSTASH_URL}/get/{key}",
            headers={"Authorization": f"Bearer {_UPSTASH_TOKEN}"},
            timeout=5,
        )
        if r.status_code != 200:
            return None, 0
        raw = r.json().get("result")
        if raw is None:
            return None, 0
        blob = json.loads(raw)
        # Entries written by the old _kv_set were wrapped as {"value": "<json>", "ex": n}.
        # Unwrap them so they still count as cached (new writes use the correct format).
        if isinstance(blob, dict) and set(blob) == {"value", "ex"} and isinstance(blob["value"], str):
            blob = json.loads(blob["value"])
        saved_at = float(blob.pop("_kv_saved_at", 0))
        return blob, saved_at
    except Exception:
        return None, 0

def _rate_limit_check(key: str, limit: int, window_seconds: int) -> bool:
    """Increment a counter in Upstash Redis and return True if within limit.
    Returns True (allow) if Redis is not configured (fail-open during outages).
    key should be unique per action+identifier, e.g. 'rl:otp_email:user@x.com'."""
    if not _UPSTASH_OK:
        return True  # fail-open: Redis not configured
    try:
        # INCR atomically increments; returns new value
        r = requests.post(
            f"{_UPSTASH_URL}/incr/{key}",
            headers={"Authorization": f"Bearer {_UPSTASH_TOKEN}"},
            timeout=3,
        )
        count = r.json().get("result", 1) if r.status_code == 200 else 1
        if count == 1:
            # First request in window — set TTL
            requests.post(
                f"{_UPSTASH_URL}/expire/{key}/{window_seconds}",
                headers={"Authorization": f"Bearer {_UPSTASH_TOKEN}"},
                timeout=3,
            )
        return count <= limit
    except Exception:
        return True  # fail-open on Redis errors


def _kv_set(key: str, data: dict, ttl_seconds: int = 90000):
    """Store a JSON blob in Upstash Redis with a TTL (default 25 h).
    Fire-and-forget — failure is silent so it never breaks the request path."""
    if not _UPSTASH_OK:
        return
    def _push():
        try:
            blob = json.dumps({**data, "_kv_saved_at": time.time()})
            # Upstash REST: send the command as a JSON array, ["SET", key, value, "EX", seconds].
            # (The old call posted {"value":..., "ex":...} to /set/{key}; Upstash stored that whole
            # wrapper as the value with no expiry, so every cache read looked stale.)
            r = requests.post(
                _UPSTASH_URL,
                headers={"Authorization": f"Bearer {_UPSTASH_TOKEN}",
                         "Content-Type": "application/json"},
                json=["SET", key, blob, "EX", int(ttl_seconds)],
                timeout=8,
            )
            if r.status_code != 200:
                print(f"[KV] set {key} failed {r.status_code}: {r.text[:160]}", flush=True)
        except Exception:
            pass
    threading.Thread(target=_push, daemon=True).start()

# ── FastAPI ────────────────────────────────────────────────────────────────────
app = FastAPI(title="Fintiq API", version="1.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://fintiq.uk","https://www.fintiq.uk","https://app.fintiq.uk",
                   "http://localhost:3000","http://localhost:8080","http://127.0.0.1:5500"],
    allow_credentials=True, allow_methods=["GET","POST","DELETE","PATCH"], allow_headers=["*"],
)

# Block search engines from indexing API endpoints
@app.middleware("http")
async def add_noindex_header(request, call_next):
    response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response

# ── Caches ─────────────────────────────────────────────────────────────────────
_bulletin_cache: dict = {}; _bulletin_cached_at: float = 0.0; _BULLETIN_TTL = 12*3600  # 2× per day max (agreed 04/09)
_bulletin_refreshing: bool = False  # True while background regeneration is in progress
_market_cache:   dict = {}; _market_cached_at:   float = 0.0; _MARKET_TTL   = 5*60
_earnings_cache: dict = {}; _earnings_cached_at: dict  = {};  _EARNINGS_TTL = 24*3600
_earnings_refreshing: dict = {}  # per-index refresh lock
_pair_signals_cache: dict      = {}; _pair_signals_cached_at: float = 0.0; _PAIR_SIGNALS_TTL = 12*3600
_pair_signals_refreshing: bool = False
_fintiq_portfolios_cache: dict = {}; _fintiq_portfolios_cached_at: float = 0.0; _FINTIQ_PORTFOLIOS_TTL = 24*3600
_fintiq_portfolios_refreshing: bool = False

# ── Constants ──────────────────────────────────────────────────────────────────
# FOMC rate-decision dates = day 2 of each meeting.
# Source: federalreserve.gov/monetarypolicy/fomccalendars.htm (2026) and the Fed press
# release of 12 Nov 2026 (revised 2027 schedule). Verified 2026-12-09.
# NOTE: 27 Oct 2027 is a strategy-only meeting (no decision) so it is excluded.
_FOMC_DATES = [
    "2026-01-28","2026-03-18","2026-04-29","2026-06-17",
    "2026-07-29","2026-09-16","2026-10-28","2026-12-09",
    "2027-01-27","2027-03-17","2027-04-28","2027-06-09",
    "2027-07-28","2027-09-15","2027-11-17",
]
# Bank of England MPC announcement dates.
# Source: bankofengland.co.uk/monetary-policy/upcoming-mpc-dates. Verified 2026-12-09.
_BOE_MPC_DATES = [
    "2026-02-05","2026-03-19","2026-04-30","2026-06-18",
    "2026-07-30","2026-09-17","2026-11-05","2026-12-17",
    "2027-02-04","2027-03-18","2027-04-29","2027-06-17",
    "2027-07-29","2027-09-16","2027-11-04","2027-12-16",
]
# ONS UK CPI release — fallback only (live value is scraped from the ONS bulletin page).
# Source: ons.gov.uk consumer price inflation bulletin ("Next release"). Verified 2026-12-09.
_ONS_CPI_FALLBACK = ["2026-12-16"]

_BRIEF_INDICES = [
    ("^GSPC","S&P 500","🇺🇸","US"),("^DJI","Dow Jones","🇺🇸","US"),
    ("^IXIC","Nasdaq","🇺🇸","US"),("^RUT","Russell 2000","🇺🇸","US"),
    ("ES=F","S&P Futures","🇺🇸","Futures"),("NQ=F","Nasdaq Futures","🇺🇸","Futures"),
    ("YM=F","Dow Futures","🇺🇸","Futures"),("^FTSE","FTSE 100","🇬🇧","UK"),
    ("^FTMC","FTSE 250","🇬🇧","UK"),("^GDAXI","DAX","🇩🇪","Europe"),
    ("^FCHI","CAC 40","🇫🇷","Europe"),("^STOXX50E","Euro Stoxx 50","🇪🇺","Europe"),
    ("^N225","Nikkei 225","🇯🇵","Asia"),("000001.SS","Shanghai","🇨🇳","Asia"),
    ("^HSI","Hang Seng","🇭🇰","Asia"),("^AXJO","ASX 200","🇦🇺","Asia"),
    ("^BSESN","Sensex","🇮🇳","Asia"),
]
_BRIEF_INSTRUMENTS = [
    ("^VIX","VIX","Fear Index"),("^VIX9D","VIX9D","9D VIX"),("^VIX3M","VIX3M","3M VIX"),
    ("GC=F","Gold","$/oz"),("BZ=F","Brent Oil","$/bbl"),
    ("CL=F","WTI Oil","$/bbl"),("DX-Y.NYB","Dollar Index","DXY"),
    ("HYG","HYG","High Yield ETF"),("LQD","LQD","IG Credit ETF"),
    ("GBPUSD=X","GBP/USD","FX"),("EURUSD=X","EUR/USD","FX"),
    ("USDJPY=X","USD/JPY","FX"),("^TNX","10Y Treasury","Yield %"),
]
_SECTOR_ETFS = [
    ("XLK","Technology"),("XLF","Financials"),("XLE","Energy"),("XLV","Healthcare"),
    ("XLI","Industrials"),("XLC","Communications"),("XLY","Consumer Disc."),
    ("XLP","Consumer Staples"),("XLB","Materials"),("XLRE","Real Estate"),
]
_MAJOR_MARKET_TICKERS = [
    ("^NDX","NASDAQ 100","us"),("^DJI","Dow Jones","us"),("^GSPC","S&P 500","us"),
    ("^FTSE","FTSE 100","gb"),("^STOXX50E","Euro Stoxx 50","eu"),
    ("000001.SS","Shanghai","cn"),("EEM","MSCI EM","🌐"),("^N225","Nikkei 225","jp"),
]
_INDEX_TICKERS = {
    "sp500": [
        # 1-50
        "AAPL","MSFT","NVDA","AMZN","META","GOOGL","BRK-B","LLY","AVGO","TSLA",
        "JPM","V","UNH","XOM","MA","COST","HD","JNJ","NFLX","PG",
        "ABBV","BAC","WMT","CRM","AMD","ORCL","CVX","MRK","ACN","LIN",
        "TMO","PEP","ADBE","MCD","TXN","DHR","CSCO","ABT","GE","QCOM",
        "WFC","UNP","NEE","RTX","INTU","SPGI","AMGN","MS","BLK","SCHW",
        # 51-100
        "AXP","IBM","CAT","NOW","ISRG","DE","GS","UBER","ELV","PLD",
        "AMAT","ADI","LRCX","SYK","GILD","MDLZ","REGN","MMC","CB","VRTX",
        "SO","MU","BMY","TJX","DUK","PNC","USB","CI","BSX","ETN",
        "FI","APH","PANW","KLAC","SNPS","CDNS","CME","EOG","MCO","ITW",
        "WELL","HCA","AON","CTAS","FCX","SHW","NSC","CSX","MMM","PH",
        # 101-150
        "EMR","MCHP","WDAY","KDP","ORLY","MNST","PCAR","PAYX","NXPI","CRWD",
        "EW","ROP","IDXX","VRSK","ADP","CHTR","CMCSA","T","VZ","DIS",
        "EA","CCI","AMT","KO","PM","MO","CL","CMG","YUM","SBUX",
        "BA","LMT","NOC","GD","TDG","CVS","MCK","HUM","C","COF",
        "D","WEC","COP","PSX","VLO","MPC","SLB","OXY","DVN","HAL",
        # 151-200
        "SPG","EQIX","PSA","DLR","O","ZTS","IQV","WAT","MTD","A",
        "BIIB","ILMN","ZBH","MOH","CNC","BKR","AEP","ED","EXC","SRE",
        "AVB","EQR","MAA","EXR","NKE","LULU","TGT","DLTR","DG","ROST",
        "BBY","ENPH","FSLR","AES","GNRC","PWR","CARR","OTIS","TT","JCI",
        "LYB","MOS","CF","NUE","STLD","ALB","RCL","CCL","DAL","UAL",
        # 201-250
        "LUV","AAL","HLT","MAR","MGM","LVS","WYNN","F","GM","LOW",
        "POOL","WSM","ETSY","EBAY","BKNG","EXPE","GPN","FIS","FISV","FTNT",
        "ZBRA","CTSH","IT","EPAM","GDDY","AKAM","NET","ZS","OKTA","MDB",
        "SNOW","DDOG","HUBS","TWLO","HPQ","HPE","DELL","STX","WDC","NTAP",
        "ANET","RF","HBAN","KEY","FITB","CFG","MTB","STT","BK","NDAQ",
    ],
    "nasdaq100": [
        # 1-50
        "AAPL","MSFT","NVDA","AMZN","META","GOOGL","GOOG","AVGO","TSLA","COST",
        "NFLX","AMD","ADBE","QCOM","INTU","TXN","AMGN","ISRG","AMAT","MU",
        "LRCX","ADI","REGN","KLAC","MELI","PANW","SNPS","CDNS","CRWD","FTNT",
        "ORLY","MNST","PCAR","CTAS","PAYX","MCHP","WDAY","DXCM","KDP","FAST",
        "NXPI","ROST","ODFL","IDXX","VRSK","ADP","CHTR","EA","ANSS","ON",
        # 51-100
        "KHC","TTWO","EBAY","DLTR","CPRT","GEHC","ALGN","ENPH","CEG","EXC",
        "XEL","CSGP","ABNB","BIIB","ZS","DDOG","TEAM","SIRI","PDD","GILD",
        "VRTX","ARM","LOGI","BKNG","PYPL","ZM","TCOM","DASH","INTC","CSCO",
        "SBUX","ILMN","WBA","NVAX","MRNA","TTD","ROKU","PINS","SNAP","LULU",
        "FANG","HON","MSTR","COIN","HOOD","SOFI","RBLX","LYFT","DKNG","NET",
    ],
    "ftse100": [
        # Core FTSE 100 — deduplicated, verified yfinance tickers
        "SHEL.L","AZN.L","HSBA.L","ULVR.L","DGE.L","BP.L","RIO.L","LLOY.L","GSK.L","BARC.L",
        "VOD.L","REL.L","EXPN.L","WPP.L","PRU.L","LGEN.L","BA.L","AAL.L","BHP.L","IMB.L",
        "MNG.L","ABF.L","CNA.L","SBRY.L","IHG.L","SGE.L","RKT.L","SSE.L","NG.L","GLEN.L",
        "AV.L","STAN.L","NWG.L","BATS.L","TW.L","ITRK.L","AUTO.L","SDR.L","FRES.L","JD.L",
        "CRDA.L","PSON.L","AHT.L","HL.L","WEIR.L","RR.L","IMI.L",
        "BDEV.L","PSN.L","BLND.L","LAND.L","SGRO.L","SMDS.L","SMWH.L","EMG.L","DPLM.L",
        "FLTR.L","HLN.L","HIK.L","IAG.L","III.L","KGF.L","LSEG.L","MKS.L","MRW.L",
        "OCDO.L","SVT.L","RTO.L","CRH.L","ENT.L",
        "TSCO.L","BT-A.L","BRBY.L","ANTO.L","CPG.L","SKG.L",
        "CCH.L","CHG.L","DLN.L","GFS.L","HBR.L",
    ],
    "stoxx50": [
        "ASML","MC.PA","OR.PA","TTE.PA","SIE.DE","AIR.PA","ALV.DE","BNP.PA","SAN.PA","SAP",
        "BBVA.MC","ENEL.MI","ABI.BR","KER.PA","DSY.PA","BAS.DE","BAYN.DE","DTE.DE","INGA.AS","STLAM.MI",
        "PHIA.AS","ADS.DE","ENI.MI","ISP.MI","UCG.MI","IBE.MC","SU.PA","BN.PA","MUV2.DE","GLE.PA",
        "RMS.PA","DBK.DE","NOKIA.HE","EL.PA","VOW3.DE","BMW.DE","MBG.DE","AMS.MC","DG.PA","RI.PA",
        "ORA.PA","VIE.PA","ML.PA","ACA.PA","AI.PA","LR.PA","PUB.PA","STM","AXA.PA","MTS.MC",
    ],
    "mag7": ["AAPL","MSFT","NVDA","AMZN","META","GOOGL","TSLA"],
}

# ── Helpers ────────────────────────────────────────────────────────────────────
def _get_next_fomc():
    today = datetime.now().date()
    for d in _FOMC_DATES:
        fd = datetime.strptime(d, "%Y-%m-%d").date()
        if fd >= today:
            return (fd - today).days, d
    return None, None

def _fetch_fred(series_id: str, limit: int = 14) -> list:
    """Fetch FRED observations (most-recent first)."""
    if not FRED_API_KEY:
        return []
    try:
        r = requests.get(FRED_BASE, params={
            "series_id": series_id, "limit": limit,
            "sort_order": "desc", "api_key": FRED_API_KEY, "file_type": "json"
        }, timeout=10)
        if r.status_code == 200:
            obs = [o for o in r.json().get("observations", []) if o.get("value") != "."]
            return obs
    except: pass
    return []

def _fetch_cpi_yoy() -> tuple:
    """Returns (current_yoy, [12 monthly yoy values oldest→newest])"""
    obs = _fetch_fred("CPIAUCSL", 25)  # extra buffer
    if len(obs) >= 13:
        try:
            # obs is newest-first; compute YOY for last 12 months
            history = []
            for i in range(min(12, len(obs) - 12)):
                v_now = float(obs[i]["value"]); v_ago = float(obs[i+12]["value"])
                history.append(round((v_now - v_ago) / v_ago * 100, 2))
            history.reverse()  # oldest→newest
            return round(history[-1], 1) if history else None, history
        except: pass
    return None, []

def _fetch_nfp_mom() -> tuple:
    """Returns (current_mom_thousands, [12 monthly deltas oldest→newest])"""
    obs = _fetch_fred("PAYEMS", 14)
    if len(obs) >= 2:
        try:
            vals = [float(o["value"]) for o in obs]
            history = [round(vals[i-1] - vals[i], 0) for i in range(1, min(13, len(vals)))]
            history.reverse()
            return history[-1] if history else None, history
        except: pass
    return None, []

def _fetch_yield_spread() -> tuple:
    """Returns (current_spread, [30 daily values oldest→newest])"""
    obs = _fetch_fred("T10Y2Y", 31)
    if obs:
        try:
            vals = [round(float(o["value"]), 2) for o in obs if o.get("value") != "."]
            vals.reverse()
            return vals[-1] if vals else None, vals[-30:]
        except: pass
    return None, []

def _fetch_fmp_segments(ticker: str, kind: str = "product") -> list:
    """Fetch revenue breakdown by product/segment or geography from FMP.
    kind: 'product' -> /revenue-product-segmentation, 'geographic' -> /revenue-geographic-segmentation
    Returns list of {name, value} dicts for the most recent fiscal year, sorted desc by value.
    """
    try:
        endpoint = "revenue-product-segmentation" if kind == "product" else "revenue-geographic-segmentation"
        r = requests.get(
            f"{FMP_BASE}/v4/{endpoint}?symbol={ticker}&apikey={FMP_KEY}",
            timeout=10,
        )
        if r.status_code != 200:
            return []
        data = r.json()
        if not data or not isinstance(data, list):
            return []
        # FMP returns list of {date: ..., <SegmentName>: value, ...} — take most recent entry
        most_recent = data[0]
        rows = []
        for k, v in most_recent.items():
            if k == "date":
                continue
            try:
                val = float(v)
                if val > 0:
                    rows.append({"name": k, "value": val})
            except (TypeError, ValueError):
                pass
        rows.sort(key=lambda x: x["value"], reverse=True)
        return rows
    except Exception:
        return []


def _fetch_econ_indicator(name: str) -> Optional[dict]:
    try:
        r = requests.get(f"{FMP_BASE}/v4/economic?name={name}&apikey={FMP_KEY}", timeout=10)
        if r.status_code == 200:
            data = r.json()
            if data and isinstance(data, list):
                return {"value": data[0].get("value"), "date": data[0].get("date")}
    except: pass
    return None

def _fetch_treasury_spread() -> Optional[float]:
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        r = requests.get(f"{FMP_BASE}/v4/treasury?from={week_ago}&to={today}&apikey={FMP_KEY}", timeout=10)
        if r.status_code == 200:
            data = r.json()
            if data:
                y10 = data[0].get("year10"); y2 = data[0].get("year2")
                if y10 and y2: return round(y10 - y2, 2)
    except: pass
    return None

def _fetch_market_history(symbol: str) -> list:
    try:
        import math
        hist = yf.Ticker(symbol).history(period="3mo")
        if not hist.empty:
            closes = hist["Close"].tolist()
            step = max(1, len(closes) // 45)
            return [round(float(v), 2) for v in closes[::step]
                    if v is not None and not math.isnan(float(v)) and not math.isinf(float(v))]
    except: pass
    return []

def _safe(v, dec=2):
    """Return rounded float or None — never NaN/Inf."""
    try:
        f = float(v)
        import math
        if math.isnan(f) or math.isinf(f): return None
        return round(f, dec)
    except: return None

def _yf_quick(sym: str) -> dict:
    try:
        fi = yf.Ticker(sym).fast_info
        p = _safe(getattr(fi, "last_price", None))
        prev = _safe(getattr(fi, "previous_close", None))
        pct = _safe((p - prev) / prev * 100) if p and prev and prev != 0 else None
        return {"price": p, "chg_pct": pct}
    except: return {"price": None, "chg_pct": None}

# ── Bulletin data ──────────────────────────────────────────────────────────────
def _fetch_brief_data(tickers):
    out = {}
    for sym in tickers:
        try:
            ti = yf.Ticker(sym).fast_info
            p = getattr(ti,"last_price",None); prev = getattr(ti,"previous_close",None)
            chg = chg_pct = None
            if p and prev and prev != 0: chg = p-prev; chg_pct = chg/prev*100
            out[sym] = {"price":p,"chg":chg,"chg_pct":chg_pct}
        except: out[sym] = {"price":None,"chg":None,"chg_pct":None}
    return out

def _fetch_sector_data():
    out = {}
    for sym,_ in _SECTOR_ETFS:
        try:
            ti = yf.Ticker(sym).fast_info
            p = getattr(ti,"last_price",None); prev = getattr(ti,"previous_close",None)
            out[sym] = (p-prev)/prev*100 if p and prev and prev!=0 else None
        except: out[sym] = None
    return out

def _ons_next_cpi_date() -> str | None:
    """Scrape 'Next release' from the ONS CPI bulletin page. Returns YYYY-MM-DD or None."""
    try:
        r = requests.get(
            "https://www.ons.gov.uk/economy/inflationandpriceindices/bulletins/consumerpriceinflation/latest",
            timeout=8, headers={"User-Agent": "Mozilla/5.0 (compatible; Fintiq/1.0; +https://fintiq.uk)"})
        if r.status_code == 200:
            txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))
            m = re.search(r"Next release:?\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})", txt)
            if m:
                return datetime.strptime(m.group(1), "%d %B %Y").strftime("%Y-%m-%d")
    except Exception:
        pass
    return None

def _official_scheduled_events(today, end_date) -> list:
    """Central-bank decisions + UK CPI from official schedules (never AI-generated)."""
    out: list = []
    def _in(d): return today.strftime("%Y-%m-%d") <= d <= end_date.strftime("%Y-%m-%d")
    for d in _FOMC_DATES:
        if _in(d):
            out.append({"date": d, "event": "FOMC Interest Rate Decision", "country": "US", "impact": "High",
                        "source": "Federal Reserve (federalreserve.gov)",
                        "url": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                        "estimate": None, "previous": None})
    for d in _BOE_MPC_DATES:
        if _in(d):
            out.append({"date": d, "event": "Bank of England Interest Rate Decision", "country": "UK", "impact": "High",
                        "source": "Bank of England (bankofengland.co.uk)",
                        "url": "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates",
                        "estimate": None, "previous": None})
    cpi_dates = []
    live = _ons_next_cpi_date()
    if live: cpi_dates.append(live)
    else:    cpi_dates = list(_ONS_CPI_FALLBACK)
    for d in cpi_dates:
        if _in(d):
            rel = datetime.strptime(d, "%Y-%m-%d").date()
            prev_month = (rel.replace(day=1) - timedelta(days=1))
            out.append({"date": d, "event": "UK CPI Inflation", "country": "UK", "impact": "High",
                        "source": "Office for National Statistics (ons.gov.uk)",
                        "url": "https://www.ons.gov.uk/economy/inflationandpriceindices/bulletins/consumerpriceinflation/latest",
                        "ref_period": prev_month.strftime("%B %Y"),
                        "estimate": None, "previous": None})
    return out

def _fetch_econ_calendar_v2() -> list:
    """Upcoming high-impact economic events (next 45 days) — hard-sourced only.
    US data: FRED release calendar (BLS/BEA/Census/DOL schedules).
    FOMC / BoE / UK CPI: official schedules (see _official_scheduled_events)."""
    from concurrent.futures import ThreadPoolExecutor as _TPE
    events: list = []
    today = datetime.now().date()
    end_date = today + timedelta(days=45)
    today_str = today.strftime("%Y-%m-%d")
    end_str   = end_date.strftime("%Y-%m-%d")

    # ── Official central-bank + UK schedules ─────────────────────────────
    events.extend(_official_scheduled_events(today, end_date))

    # ── FRED per-release/dates (correct endpoint for scheduled dates) ────
    FRED_RELEASES = {
        10:  ("CPI Inflation",          "US", "High",   "US Bureau of Labor Statistics via FRED"),
        50:  ("Non-Farm Payrolls",       "US", "High",   "US Bureau of Labor Statistics via FRED"),
        54:  ("PCE Price Index",         "US", "High",   "US Bureau of Economic Analysis via FRED"),
        53:  ("GDP Growth Rate",         "US", "High",   "US Bureau of Economic Analysis via FRED"),
        67:  ("Retail Sales",            "US", "High",   "US Census Bureau via FRED"),
        61:  ("Jobless Claims",          "US", "Medium", "US Department of Labor via FRED"),
        298: ("UMich Consumer Sentiment","US", "Medium", "University of Michigan via FRED"),
        57:  ("PPI Producer Prices",     "US", "Medium", "US Bureau of Labor Statistics via FRED"),
    }

    def _fred_dates(rel_id: int) -> list:
        """Fetch scheduled dates for one FRED release ID."""
        if not FRED_API_KEY:
            return []
        try:
            r = requests.get(
                "https://api.stlouisfed.org/fred/release/dates",
                params={
                    "release_id": rel_id,
                    "api_key": FRED_API_KEY,
                    "file_type": "json",
                    "include_release_dates_with_no_data": "true",
                    "sort_order": "asc",
                    "realtime_start": today_str,
                    "realtime_end":   end_str,
                },
                timeout=8,
            )
            if r.status_code == 200:
                return r.json().get("release_dates", [])
        except Exception:
            pass
        return []

    with _TPE(max_workers=4) as ex:
        futures = {ex.submit(_fred_dates, rid): (rid, meta) for rid, meta in FRED_RELEASES.items()}
        for fut, (rid, meta) in futures.items():
            ename, country, impact, src_name = meta
            try:
                for rd in fut.result(timeout=12):
                    rdate = rd.get("date", "")
                    if today_str <= rdate <= end_str:
                        events.append({
                            "date": rdate, "event": ename, "country": country,
                            "impact": impact, "source": src_name,
                            "url": f"https://fred.stlouisfed.org/releases/calendar",
                            "estimate": None, "previous": None,
                        })
            except Exception:
                pass

    # NOTE: no hardcoded fallback for US data releases any more — a wrong date is worse
    # than a missing one. If FRED is unreachable those rows are simply absent.
    if not any(e["country"] == "US" and e["event"] != "FOMC Interest Rate Decision" for e in events):
        print("[ECON] WARNING: FRED returned no US release dates", flush=True)

    # ── Sort + deduplicate — keep only the NEXT occurrence per (event, country) ──
    seen_name: set = set()
    unique: list = []
    for e in sorted(events, key=lambda x: x["date"]):
        key = (e["event"], e["country"])
        if key not in seen_name:
            seen_name.add(key); unique.append(e)
    return unique


# ── FRED Series IDs for enrichment ──────────────────────────────────────────
_ECON_SERIES = {
    "CPI Inflation":           ("CPIAUCSL",          "mom_pct",  "MoM"),
    "Non-Farm Payrolls":       ("PAYEMS",             "diff_k",   "K"),
    "PCE Price Index":         ("PCEPI",              "mom_pct",  "MoM"),
    "GDP Growth Rate":         ("A191RL1Q225SBEA",    "level_pct","%"),
    "Retail Sales":            ("RSAFS",              "mom_pct",  "MoM"),
    "UMich Consumer Sentiment":("UMCSENT",            "level",    ""),
    "PPI Producer Prices":     ("PPIACO",             "mom_pct",  "MoM"),
    "Jobless Claims":          ("ICSA",               "level_k",  "K"),
}

def _enrich_econ_events(events: list) -> list:
    """Add previous readings from FRED to each econ event. One API call per series."""
    if not FRED_API_KEY or not events:
        return events
    from concurrent.futures import ThreadPoolExecutor as _TPE2

    def _obs(series_id: str) -> list:
        try:
            r = requests.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={
                    "series_id": series_id, "api_key": FRED_API_KEY,
                    "file_type": "json", "sort_order": "desc",
                    "limit": 3, "observation_start": "2023-01-01",
                },
                timeout=8,
            )
            if r.status_code == 200:
                return [o for o in r.json().get("observations", []) if o.get("value") not in (".", None, "")]
        except Exception:
            pass
        return []

    def _fmt(obs_list: list, fmt_type: str, suffix: str) -> str:
        if not obs_list:
            return ""
        try:
            v0 = float(obs_list[0]["value"])
            if fmt_type == "level":
                return f"{v0:.1f}"
            if fmt_type == "level_pct":
                return f"{v0:+.1f}%"
            if fmt_type == "level_k":
                return f"{v0/1000:.0f}K"
            if len(obs_list) < 2:
                return ""
            v1 = float(obs_list[1]["value"])
            if fmt_type == "mom_pct":
                chg = (v0 - v1) / v1 * 100
                return f"{chg:+.2f}% {suffix}"
            if fmt_type == "diff_k":
                chg = v0 - v1   # PAYEMS is already in thousands
                return f"{chg:+.0f}K {suffix}"
        except Exception:
            pass
        return ""

    # Collect unique series needed (US FRED-backed events only)
    needed: dict = {}
    for e in events:
        if e.get("country") == "US" and e["event"] in _ECON_SERIES:
            sid, fmt_type, suffix = _ECON_SERIES[e["event"]]
            needed[e["event"]] = (sid, fmt_type, suffix)

    if not needed:
        return events

    def _next_month_label(date_str: str) -> str:
        """Latest published observation month -> the month the NEXT release will cover."""
        try:
            d = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
            nm = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
            return nm.strftime("%B %Y")
        except Exception:
            return ""

    with _TPE2(max_workers=4) as ex:
        futures = {name: ex.submit(_obs, sid) for name, (sid, _, _s) in needed.items()}
        results: dict = {}
        refs: dict = {}
        for name, fut in futures.items():
            try:
                sid, fmt_type, suffix = needed[name]
                obs_l = fut.result(timeout=10)
                results[name] = _fmt(obs_l, fmt_type, suffix)
                # Monthly series only (quarterly GDP / weekly claims get no ref label)
                if obs_l and fmt_type in ("mom_pct", "diff_k"):   # not UMich: its survey covers the current month
                    refs[name] = _next_month_label(obs_l[0].get("date", ""))
            except Exception:
                results[name] = ""

    for e in events:
        if e.get("country") != "US":
            continue
        if e["previous"] is None and e["event"] in results and results[e["event"]]:
            e["previous"] = results[e["event"]]
        if e["event"] in refs and refs[e["event"]] and not e.get("ref_period"):
            e["ref_period"] = refs[e["event"]]
    return events


def _fetch_rss_news() -> list:
    """Fetch latest market headlines from Reuters RSS feeds. No API key needed."""
    import xml.etree.ElementTree as ET
    RSS_FEEDS = [
        "https://feeds.reuters.com/reuters/businessNews",
        "https://feeds.reuters.com/reuters/marketsNews",
    ]
    items: list = []
    for feed_url in RSS_FEEDS:
        try:
            r = requests.get(feed_url, timeout=8, headers={"User-Agent": "Fintiq/1.0 market research"})
            if r.status_code != 200:
                continue
            root = ET.fromstring(r.content)
            channel = root.find("channel")
            if channel is None:
                continue
            for item in channel.findall("item")[:8]:
                title   = (item.findtext("title") or "").strip()
                link    = (item.findtext("link") or "").strip()
                desc    = (item.findtext("description") or "").strip()
                pubdate = (item.findtext("pubDate") or "").strip()
                if title and len(title) > 20:
                    items.append({
                        "title": title, "url": link,
                        "description": desc[:200] if desc else "",
                        "published": pubdate, "source": "Reuters",
                    })
        except Exception:
            continue
    seen: set = set(); unique: list = []
    for item in items:
        if item["title"] not in seen:
            seen.add(item["title"]); unique.append(item)
    return unique[:12]

_MAG7 = [
    ("AAPL","Apple"), ("MSFT","Microsoft"), ("NVDA","Nvidia"),
    ("AMZN","Amazon"), ("META","Meta"), ("GOOGL","Alphabet"), ("TSLA","Tesla"),
]

def _fetch_geo_news_rss() -> list:
    """Fetch world/geopolitical headlines from multiple RSS feeds with fallbacks."""
    import xml.etree.ElementTree as ET
    # Ordered by reliability — tries each until we have 8+ items
    GEO_FEEDS = [
        ("https://feeds.bbci.co.uk/news/world/rss.xml",             "BBC"),
        ("https://rss.nytimes.com/services/xml/rss/nyt/World.xml",  "NYT"),
        ("https://feeds.skynews.com/feeds/rss/world.xml",           "Sky News"),
        ("https://www.aljazeera.com/xml/rss/all.xml",               "Al Jazeera"),
        ("https://feeds.reuters.com/Reuters/worldNews",              "Reuters"),
        ("https://feeds.reuters.com/reuters/topNews",                "Reuters Top"),
        ("https://feeds.feedburner.com/ndtvnews-world-news",        "NDTV"),
        ("https://apnews.com/apf-intlnews.rss",                     "AP"),
    ]
    items: list = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; Fintiq/1.0; +https://fintiq.uk)"}
    for feed_url, source in GEO_FEEDS:
        if len(items) >= 8:
            break
        try:
            r = requests.get(feed_url, timeout=8, headers=headers)
            if r.status_code != 200:
                continue
            content = r.content
            # Strip encoding declaration that can confuse ElementTree
            content = content.replace(b"<?xml version='1.0' encoding='UTF-8'?>", b"")
            content = content.replace(b'<?xml version="1.0" encoding="UTF-8"?>', b"")
            content = content.replace(b'<?xml version="1.0" encoding="utf-8"?>', b"")
            root = ET.fromstring(content)
            channel = root.find("channel")
            if channel is None:
                # Atom feed?
                ns = {"atom": "http://www.w3.org/2005/Atom"}
                entries = root.findall("atom:entry", ns) or root.findall("{http://www.w3.org/2005/Atom}entry")
                for entry in entries[:5]:
                    title = (entry.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
                    link_el = entry.find("{http://www.w3.org/2005/Atom}link")
                    link = link_el.get("href", "") if link_el is not None else ""
                    if title and len(title) > 20:
                        items.append({"title": title, "url": link, "description": "", "published": "", "source": source})
                continue
            for item in channel.findall("item")[:6]:
                title   = (item.findtext("title") or "").strip()
                link    = (item.findtext("link") or "").strip()
                desc    = (item.findtext("description") or "").strip()
                pubdate = (item.findtext("pubDate") or "").strip()
                if title and len(title) > 20:
                    items.append({
                        "title": title, "url": link,
                        "description": desc[:300] if desc else "",
                        "published": pubdate, "source": source,
                    })
        except Exception:
            continue
    seen: set = set(); unique: list = []
    for item in items:
        if item["title"] not in seen:
            seen.add(item["title"]); unique.append(item)
    return unique[:10]


def _fetch_all_market_news() -> tuple:
    """
    Fetch market-relevant news from free RSS feeds — no API key required.
    Uses keyword filtering to split items into geo/commodity signals vs corporate news.

    Returns: (geo_signals: list, business_news: list)
    """
    import re as _re
    import xml.etree.ElementTree as ET

    _HDR = {"User-Agent": "Mozilla/5.0 (compatible; Fintiq/1.0; +https://fintiq.uk)"}

    # Feeds targeted at geo/macro/commodity signals — business-focused ONLY
    # (No general world news feeds — BBC World/NYT World produce too much political noise)
    GEO_FEEDS = [
        ("https://feeds.reuters.com/reuters/marketsNews",                   "Reuters Markets"),
        ("https://feeds.reuters.com/reuters/topNews",                       "Reuters"),
        ("https://feeds.reuters.com/reuters/businessNews",                  "Reuters Business"),
        ("https://www.cnbc.com/id/10000664/device/rss/rss.html",           "CNBC Economy"),
        ("https://feeds.bbci.co.uk/news/business/rss.xml",                  "BBC Business"),
        ("https://apnews.com/apf-business.rss",                            "AP Business"),
    ]

    # Feeds targeted at corporate / sector / earnings news
    CORP_FEEDS = [
        ("https://feeds.reuters.com/reuters/businessNews",                  "Reuters Business"),
        ("https://feeds.marketwatch.com/marketwatch/topstories/",           "MarketWatch"),
        ("https://www.cnbc.com/id/100003114/device/rss/rss.html",          "CNBC"),
        ("https://www.cnbc.com/id/10001147/device/rss/rss.html",           "CNBC Earnings"),
        ("https://feeds.reuters.com/reuters/marketsNews",                   "Reuters Markets"),
        ("https://feeds.a.dj.com/rss/RSSMarketsMain.xml",                  "WSJ Markets"),
    ]

    # Stories to always exclude — political/crime/social noise with no market impact
    _EXCLUDE_KW = re.compile(
        r'\b(election|senate|congress|parliament|democrat|republican|trump|biden|harris|'
        r'campaign|ballot|voter|voting|midterm|primary|governor|attorney general|'
        r'murder|killer|shooting|stabbing|arrest|convicted|sentenced|prison|criminal|'
        r'hurricane|earthquake|flood|wildfire|tornado|tsunami|'
        r'celebrity|oscar|grammy|nfl|nba|fifa|sport|football|soccer|tennis|'
        r'obituary|died|death toll|funeral|memorial|'
        r'newspaper|media|journalist|press freedom|censored|shutdown)\b',
        re.I
    )

    # Keywords that make a headline relevant for the Geo-Political Signals section
    # Broad enough to catch most financial/macro/geopolitical stories from business feeds
    _GEO_KW = re.compile(
        r'\b(oil|gas|energy|crude|opec|commodity|commodities|lng|copper|gold|silver|'
        r'wheat|grain|corn|soybean|lithium|uranium|coal|'
        r'tariff|tariffs|sanction|sanctions|trade war|trade deal|trade deficit|embargo|'
        r'export|import|supply chain|shipping|freight|suez|strait|pipeline|port|'
        r'inflation|cpi|ppi|interest rate|rate hike|rate cut|fed|federal reserve|ecb|boe|central bank|'
        r'gdp|recession|debt ceiling|treasury yield|dollar index|forex|currency|devalue|'
        r'military|conflict|war|ceasefire|troops|attack|missile|nuclear|'
        r'china|russia|iran|ukraine|taiwan|saudi|gulf|opec|'
        r'geopolit|arms|blockade|naval|'
        r'market|economy|economic|growth|output|budget|deficit|surplus|spending|'
        r'red sea|hormuz|bab el-mandeb|black sea|south china sea)\b',
        re.I
    )

    # Keywords that make a headline relevant for the Corporate & Sector News section
    _BIZ_KW = re.compile(
        r'\b(merger|acquisition|acqui|acquired|takeover|buyout|ipo|listing|'
        r'earnings|revenue|profit|quarterly results|beats estimates|misses estimates|'
        r'raised guidance|lowered guidance|outlook raised|outlook cut|'
        r'fda approval|fda approved|drug approved|clinical trial|phase 3|phase iii|'
        r'layoff|layoffs|job cuts|restructur|spinoff|spin-off|divest|'
        r'dividend|share buyback|share repurchase|'
        r'antitrust|sec charges|sec fine|settlement|'
        r'semiconductor|chipmaker|data centre|data center|ai chip|cloud revenue|'
        r'market cap|stock surges|stock plunges|shares jump|shares fall|wipeout)\b',
        re.I
    )

    def _parse_rss(feed_url: str, source: str, limit: int = 8) -> list:
        """Parse an RSS/Atom feed; return list of {title, url, snippet, source}."""
        out = []
        try:
            r = requests.get(feed_url, timeout=8, headers=_HDR)
            if r.status_code != 200:
                return out
            content = r.content
            for decl in (b"<?xml version='1.0' encoding='UTF-8'?>",
                         b'<?xml version="1.0" encoding="UTF-8"?>',
                         b'<?xml version="1.0" encoding="utf-8"?>'):
                content = content.replace(decl, b"")
            root = ET.fromstring(content)
            channel = root.find("channel")
            items = channel.findall("item") if channel is not None else []
            if not items:
                # Atom
                ns = "{http://www.w3.org/2005/Atom}"
                items = root.findall(f"{ns}entry")
                for entry in items[:limit]:
                    title = (entry.findtext(f"{ns}title") or "").strip()
                    link_el = entry.find(f"{ns}link")
                    link = link_el.get("href", "") if link_el is not None else ""
                    summary = (entry.findtext(f"{ns}summary") or "").strip()[:300]
                    if title and len(title) > 15:
                        out.append({"title": title, "url": link, "snippet": summary, "source": source})
            else:
                for item in items[:limit]:
                    title = (item.findtext("title") or "").strip()
                    link  = (item.findtext("link") or "").strip()
                    desc  = (item.findtext("description") or "").strip()[:300]
                    # Strip HTML tags from description
                    desc = re.sub(r"<[^>]+>", "", desc).strip()
                    if title and len(title) > 15:
                        out.append({"title": title, "url": link, "snippet": desc, "source": source})
        except Exception:
            pass
        return out

    def _pull(feeds, keyword_re, limit_per_feed=8, max_total=12) -> list:
        """Pull from feeds, filter by keywords, deduplicate, return up to max_total."""
        seen, out = set(), []
        for feed_url, source in feeds:
            if len(out) >= max_total:
                break
            for item in _parse_rss(feed_url, source, limit_per_feed):
                t = item["title"]
                text_to_check = t + " " + item.get("snippet", "")
                if t in seen:
                    continue
                if _EXCLUDE_KW.search(text_to_check):
                    continue  # noise — political/crime/sport
                if not keyword_re.search(text_to_check):
                    continue
                seen.add(t)
                out.append(item)
                if len(out) >= max_total:
                    break
        return out

    print("[NEWS] fetching geo RSS feeds", flush=True)
    geo_raw  = _pull(GEO_FEEDS,  _GEO_KW,  max_total=12)
    print(f"[NEWS] geo_raw={len(geo_raw)}", flush=True)

    print("[NEWS] fetching corp RSS feeds", flush=True)
    biz_raw  = _pull(CORP_FEEDS, _BIZ_KW,  max_total=12)
    print(f"[NEWS] biz_raw={len(biz_raw)}", flush=True)

    # ── Step 2: Direct format (always works regardless of Claude) ──────────────
    def _direct_geo(items):
        return [{"title": i["title"], "url": i.get("url", ""),
                 "source": i.get("source") or _source_from_url(i["url"]) or "Reuters",
                 "impact": i["snippet"] or i["title"],
                 "affects": "📈 Markets"} for i in items[:8]]

    def _direct_biz(items):
        return [{"title": i["title"], "url": i.get("url", ""),
                 "source": i.get("source") or _source_from_url(i["url"]) or "Reuters",
                 "sector": "Other",
                 "impact": i["snippet"] or i["title"],
                 "type": "corporate"} for i in items[:8]]

    geo_out = _direct_geo(geo_raw)
    biz_out = _direct_biz(biz_raw)

    # ── Step 3: Claude enhancement (optional – improves impact text + sectors) ──
    if ANTHROPIC_API_KEY and (geo_raw or biz_raw):
        try:
            snippets = []
            for i, g in enumerate(geo_raw[:8]):
                snippets.append(f"GEO{i}|{g['title']}|{g['snippet'][:250]}")
            for i, b in enumerate(biz_raw[:8]):
                snippets.append(f"BIZ{i}|{b['title']}|{b['snippet'][:250]}")

            prompt = (
                "You are a financial markets editor. For each item below rewrite a sharp "
                "1-sentence market impact, and for BIZ items add the best sector label.\n"
                "STRICT: use ONLY facts stated in the title/raw text. Do NOT add numbers, dates, "
                "forecasts or events that are not in the text. If the text is thin, keep the "
                "sentence short and general.\n\n"
                "Items (format ID|TITLE|RAW_TEXT):\n"
                + "\n".join(snippets) +
                "\n\nRespond with a JSON array. Each element: "
                "{\"id\":\"GEO0\",\"impact\":\"...\",\"affects\":\"🛢️ Oil · 📦 Shipping\"} for GEO items, "
                "{\"id\":\"BIZ0\",\"impact\":\"...\",\"sector\":\"Technology\"} for BIZ items. "
                "sector must be one of: Technology|Financials|Energy|Healthcare|Industrials|"
                "Communications|Consumer Disc.|Consumer Staples|Materials|Real Estate|Other. "
                "No markdown. No explanation. Valid JSON array only."
            )
            client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
            resp = client.messages.create(
                model="claude-haiku-4-5-20251001", max_tokens=1800,
                messages=[{"role": "user", "content": prompt}]
            )
            raw = next(b.text for b in resp.content if hasattr(b, "text")).strip()
            raw = _re.sub(r'^```(?:json)?\s*', '', raw, flags=_re.M)
            raw = _re.sub(r'\s*```$', '', raw, flags=_re.M).strip()
            enhanced = json.loads(raw)

            for item in enhanced:
                iid = str(item.get("id", ""))
                if iid.startswith("GEO"):
                    try:
                        idx = int(iid[3:])
                        if idx < len(geo_out):
                            if item.get("impact"): geo_out[idx]["impact"] = item["impact"]
                            if item.get("affects"): geo_out[idx]["affects"] = item["affects"]
                    except (ValueError, IndexError):
                        pass
                elif iid.startswith("BIZ"):
                    try:
                        idx = int(iid[3:])
                        if idx < len(biz_out):
                            if item.get("impact"): biz_out[idx]["impact"] = item["impact"]
                            if item.get("sector"): biz_out[idx]["sector"] = item["sector"]
                    except (ValueError, IndexError):
                        pass
        except Exception:
            pass  # Claude failed — keep the direct RSS output, still show news

    # ── Step 4: Return ─────────────────────────────────────────────────────────
    print(f"[NEWS] final geo={len(geo_out)} corp={len(biz_out)}", flush=True)
    # Never fall back to _fetch_geo_news_rss() — that has no filtering and lets
    # general news (elections, crime, sport) through. Return what we filtered.
    return geo_out, biz_out

_MAG7_SYMBOLS = {sym for sym, _ in _MAG7}

_KEY_EARNINGS_TICKERS = _MAG7 + [
    ("JPM","JPMorgan"), ("GS","Goldman Sachs"), ("BAC","Bank of America"),
    ("NFLX","Netflix"), ("AMD","AMD"), ("AVGO","Broadcom"),
]

def _fetch_earnings_v2() -> list:
    """Fetch upcoming earnings for Mag7 + major banks via yfinance calendar."""
    today = datetime.now().date()
    results: list = []

    def _check(sym: str, name: str):
        try:
            cal = yf.Ticker(sym).calendar
            if not isinstance(cal, dict):
                return
            earn_dates = cal.get("Earnings Date", [])
            if not isinstance(earn_dates, list):
                earn_dates = [earn_dates]
            for ed in earn_dates[:1]:
                if ed is None:
                    continue
                earn_date = ed.date() if hasattr(ed, "date") else ed
                days_away = (earn_date - today).days
                if -1 <= days_away <= 14:
                    eps_est = cal.get("EPS Estimate")
                    results.append({
                        "symbol": sym, "name": name,
                        "date": earn_date.strftime("%Y-%m-%d"),
                        "days_away": days_away,
                        "eps_est": round(float(eps_est), 2) if eps_est is not None else None,
                        "is_today": days_away == 0,
                        "is_mag7": sym in _MAG7_SYMBOLS,
                    })
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_check, sym, name) for sym, name in _KEY_EARNINGS_TICKERS]
        for f in futs:
            try: f.result(timeout=12)
            except: pass

    return sorted(results, key=lambda x: (x["days_away"], not x["is_mag7"]))

def _fetch_boe_rate() -> float | None:
    """Fetch Bank of England base rate via FRED."""
    for series in ["BOERUKQ", "UKBRBASE"]:
        obs = _fetch_fred(series, 2)
        if obs:
            try: return round(float(obs[0]["value"]), 2)
            except: pass
    return None

def _compute_sentiment_score(bd: dict) -> dict:
    """Compute market sentiment 0-100 (0=extreme fear, 100=extreme greed)."""
    score = 50.0
    signals: list = []
    try:
        # Component 1: VIX level (40%)
        vix_price = bd.get("^VIX", {}).get("price")
        if vix_price:
            vix = float(vix_price)
            # VIX 10 → score +20; VIX 40 → score -20 (linear within ±20)
            vix_adj = max(-20, min(20, (20 - vix) * (40/30)))
            score += vix_adj * 0.40
            if vix < 15:   signals.append({"color": "green",  "label": f"VIX calm ({vix:.0f})"})
            elif vix < 20: signals.append({"color": "yellow", "label": f"VIX normal ({vix:.0f})"})
            elif vix < 25: signals.append({"color": "orange", "label": f"VIX elevated ({vix:.0f})"})
            else:          signals.append({"color": "red",    "label": f"VIX high ({vix:.0f}) — fear"})

        # Component 2: VIX term structure (20%)
        v9 = bd.get("^VIX9D", {}).get("price")
        v3 = bd.get("^VIX3M", {}).get("price")
        if v9 and vix_price and v3:
            if float(v9) > float(vix_price):
                score -= 10 * 0.20
                signals.append({"color": "red", "label": "VIX inverted (near-term stress)"})
            else:
                score += 5 * 0.20
                signals.append({"color": "green", "label": "VIX contango (calm structure)"})

        # Component 3: S&P futures direction (20%)
        spxf_chg = bd.get("ES=F", {}).get("chg_pct")
        if spxf_chg:
            fut = float(spxf_chg)
            score += max(-15, min(15, fut * 5)) * 0.20
            if fut > 0.3:   signals.append({"color": "green",  "label": f"Futures up {fut:+.1f}%"})
            elif fut < -0.3: signals.append({"color": "red",   "label": f"Futures down {fut:+.1f}%"})

        # Component 4: DXY — rising dollar = risk-off (20%)
        dxy_chg = bd.get("DX-Y.NYB", {}).get("chg_pct")
        if dxy_chg:
            score += max(-10, min(10, -float(dxy_chg) * 3)) * 0.20

        score = max(0, min(100, round(score)))
        if score >= 75:   label = "Extreme Greed"
        elif score >= 60: label = "Greed"
        elif score >= 45: label = "Neutral"
        elif score >= 30: label = "Fear"
        else:             label = "Extreme Fear"
        return {"score": int(score), "label": label, "signals": signals[:4]}
    except Exception:
        return {"score": 50, "label": "Neutral", "signals": []}

def _fetch_global_monitors_live(bd: dict) -> dict:
    """Build global monitors from already-fetched yfinance prices."""
    def p(sym): d = bd.get(sym, {}); return {"price": d.get("price"), "chg_pct": d.get("chg_pct")}
    boe = _fetch_boe_rate()
    return {
        "uk":     {"ftse100": p("^FTSE"), "ftse250": p("^FTMC"), "gbp_usd": p("GBPUSD=X"), "boe_rate": boe},
        "europe": {"dax": p("^GDAXI"), "cac40": p("^FCHI"), "stoxx50": p("^STOXX50E"), "eur_usd": p("EURUSD=X")},
        "asia":   {"nikkei": p("^N225"), "hsi": p("^HSI"), "shanghai": p("000001.SS"), "usd_jpy": p("USDJPY=X")},
    }

def _fetch_mag7_data(bd: dict, earnings_list: list) -> list:
    """Build Mag7 price + upcoming earnings data."""
    out = []
    for sym, name in _MAG7:
        d = bd.get(sym, {})
        earn = next((e for e in earnings_list if e["symbol"] == sym), None)
        out.append({
            "symbol": sym, "name": name,
            "price": d.get("price"), "chg_pct": d.get("chg_pct"),
            "next_earnings": earn["date"] if earn else None,
            "eps_est": earn.get("eps_est") if earn else None,
        })
    return out

_NEWS_DOMAINS = [
    "reuters.com","apnews.com","bloomberg.com","ft.com","cnbc.com","marketwatch.com",
    "wsj.com","economist.com","bbc.co.uk","theguardian.com","axios.com","politico.com",
    "federalreserve.gov","bankofengland.co.uk","ecb.europa.eu","bis.org",
]

def _tavily_search(query: str, max_results: int = 5, topic: str = "general",
                   days: int = None, news_only: bool = False, depth: str = "basic") -> list:
    if not TAVILY_API_KEY:
        print("[TAVILY] no API key set", flush=True)
        return []
    payload = {
        "api_key": TAVILY_API_KEY,   # body key (legacy + most compatible)
        "query": query,
        "max_results": max_results,
        "search_depth": depth,
        "include_answer": False,
        "include_raw_content": False,
        "topic": topic,
    }
    # `days` only works with topic="news"; for topic="general" use time_range
    if days:
        if topic == "news":
            payload["days"] = days
        else:
            payload["time_range"] = "week" if days > 1 else "day"
    if news_only:
        payload["include_domains"] = _NEWS_DOMAINS
    try:
        r = requests.post(
            "https://api.tavily.com/search",
            json=payload,
            timeout=25,
            headers={"Authorization": f"Bearer {TAVILY_API_KEY}",
                     "Content-Type": "application/json"},
        )
        if r.status_code != 200:
            print(f"[TAVILY] {r.status_code} q={query[:50]!r} body={r.text[:200]}", flush=True)
            return []
        res = r.json().get("results", [])
        print(f"[TAVILY] ok {len(res)} results q={query[:50]!r}", flush=True)
        return res
    except Exception as e:
        print(f"[TAVILY] {type(e).__name__}: {e} q={query[:50]!r}", flush=True)
        return []

def _source_from_url(url: str) -> str:
    """Extract readable source name from a URL for attribution."""
    for domain, name in [
        ('wsj.com','WSJ'),('ft.com','FT'),('bloomberg.com','Bloomberg'),
        ('reuters.com','Reuters'),('cnbc.com','CNBC'),('marketwatch.com','MarketWatch'),
        ('federalreserve.gov','Federal Reserve'),('bankofengland.co.uk','Bank of England'),
        ('ecb.europa.eu','ECB'),('apnews.com','AP'),('bbc.co.uk','BBC'),
    ]:
        if domain in url: return name
    return ''

def _clean_news_content(text: str) -> str:
    """Strip raw markdown, table rows and boilerplate from Tavily snippets."""
    if not text: return ''
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s: continue
        if s.startswith('#'): continue          # markdown headings
        if s.startswith('|'): continue          # table rows
        if s.startswith('–') and len(s) < 5: continue
        lines.append(s)
    cleaned = ' '.join(lines)
    # Collapse whitespace
    import re as _re
    cleaned = _re.sub(r'\s{2,}', ' ', cleaned).strip()
    return cleaned[:280]

def _is_bad_title(title: str) -> bool:
    """Return True for web-page titles, listicles, and non-headline strings."""
    if not title or len(title) < 20: return True
    t = title.strip()
    # Homepage / site titles often contain pipe or dash separators
    if ' | ' in t or ' – ' in t and len(t.split(' – ')[-1]) < 30: return True
    # Listicles / comparison articles
    import re as _re
    if _re.match(r'^\d+\s+(best|top|ways|things|reasons)', t, _re.I): return True
    # Pure date strings
    if _re.match(r'^(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d', t, _re.I): return True
    # Calendar / schedule pages
    if any(w in t.lower() for w in ['meeting calendar', 'full test', 'full rating', 'since 2008', 'since 200']): return True
    return False

def _fetch_policy_and_news() -> list:
    """
    3-layer news intelligence for Today's Drivers:
      Layer 1 — Context: why this story has weight (historical backdrop, prior data)
      Layer 2 — News: what specifically happened today/yesterday (with figures)
      Layer 3 — Impact: market consequences now and ahead (named assets, direction)
    Plus a 'watch' category for upcoming scheduled events clearly labelled as future.
    """
    if not TAVILY_API_KEY or not ANTHROPIC_API_KEY: return []

    # ── Step 1: 4 parallel Tavily searches ───────────────────────────────────────
    # 3 queries for things that HAVE happened; 1 for upcoming scheduled events
    searches = [
        ("central bank interest rate decision statement Fed ECB Bank of England announced", "policy",     "news", 2, True),
        ("geopolitical conflict sanctions trade tariffs oil energy announced today",         "geopolitical","news", 2, True),
        ("earnings economic data released GDP inflation jobs announced markets today",       "news",        "news", 2, True),
        ("Fed meeting ECB meeting earnings date economic data release scheduled this week",  "watch",       "general", 3, False),
    ]
    raw_blocks = {}
    def _fetch(q, qtype, topic, days, news_only):
        kw = {"topic": topic, "news_only": news_only}
        if days: kw["days"] = days
        results = _tavily_search(q, max_results=5, **kw)
        snippets = []
        for r in results[:5]:
            title   = (r.get('title') or '').strip()
            content = (r.get('content') or '').strip()
            url     = (r.get('url') or '')
            if not title or not content: continue
            snippets.append(f"TITLE: {title}\nURL: {url}\nSNIPPET: {content[:700]}")
        return qtype, "\n\n".join(snippets)
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = [ex.submit(_fetch, q, qt, tp, d, no) for q, qt, tp, d, no in searches]
        for fut in futures:
            try:
                qtype, block = fut.result(timeout=18)
                if block: raw_blocks[qtype] = block
            except: pass

    if not raw_blocks: return []

    today = datetime.now().strftime("%A %d %B %Y")
    context_text = "\n\n".join(f"=== {k.upper()} ===\n{v}" for k, v in raw_blocks.items())

    # ── Step 2: Claude synthesises into 3-layer structured items ─────────────────
    synthesis_prompt = f"""Today is {today}. You are a senior financial markets editor — think Bloomberg terminal meets FT Markets desk.

You have raw web snippets from 4 searches: policy news, geopolitical news, markets/economic news, and upcoming scheduled events.

YOUR OUTPUT: a JSON array of 5–8 items split into two categories:

━━━ CATEGORY A: NEWS ITEMS (things that have ALREADY happened or are unfolding NOW) ━━━
Type must be: "policy", "geopolitical", or "news"
Each item needs THREE fields that tell the complete story:

"event" — The headline (max 14 words). Must be specific: include a number, rate, country, or named entity. NOT a web page title. Examples of good headlines:
  • "Fed holds rates at 3.875%; dots signal one more hike by year-end"
  • "Israel sanctions Lebanese oil firm Coral Oil linked to Iran supply chain"
  • "US Q3 GDP prints 2.8%, above 2.5% consensus; core PCE at 2.7%"

"context" — 1 sentence of background. Why does this story have weight? Historical backdrop, prior related events, what was expected. Examples:
  • "The Fed last hiked in September 2026 (+25bp), its first move since July 2023, taking rates to 3.875%."
  • "US-Iran tensions have escalated throughout 2026 following reimposed sanctions; Brent crude is up 18% YTD partly on Hormuz risk."

"impact" — 2 sentences of forward analysis. Sentence 1: immediate market consequence with specific instruments. Sentence 2: forward-looking risk/opportunity. Must name assets (tickers, currencies, commodities). Examples:
  • "A hold keeps the 10yr Treasury yield range-bound near 4.97%; growth stocks (XLK, ARKK) get relief but financials (XLF) face NIM pressure. The key unknown is December — a hot PCE print on Thursday could force the market to reprice one more hike, pushing yields back toward 5%."
  • "Sanctions on Coral Oil compound existing supply tightness; XLE and OXY are direct beneficiaries while airlines (UAL, IAG) face rising fuel costs. A Hormuz disruption scenario — still tail-risk — could spike Brent above $95 and add ~0.3pp to US CPI."

━━━ CATEGORY B: WATCH AHEAD (scheduled future events investors must prepare for) ━━━
Type must be: "watch"
Use for central bank meetings, major economic data releases, and earnings this week.

"event" — "📅 [Event] — [Day/Date]" e.g. "📅 Fed FOMC Decision — Tuesday 28 Oct"
"context" — Current market pricing/expectation: "Markets pricing 92% probability of hold; dot plot will be the focus."
"impact" — What to watch for and the two scenarios (hawkish vs dovish): "A hold with hawkish language could push 10yr yields back to 5%; a dovish tone would support SPY and TLT. Key data: core PCE due Thursday, consensus 2.6% vs prior 2.7%."

━━━ STRICT RULES ━━━
- ONLY report events that are confirmed in the snippets. Do NOT invent data.
- If a snippet mentions a number (rate, price, %, date) — USE IT.
- Never write "investors will watch" or "markets may be affected" — say WHAT will be affected and HOW.
- Calendar pages and schedule listings are ONLY valid for Category B (watch), never Category A.
- If a snippet is clearly a schedule/calendar page, use it only for watch items.

Respond ONLY with a valid JSON array. No markdown, no explanation.
Each element: {{"type":"policy|geopolitical|news|watch", "event":"...", "context":"...", "impact":"..."}}

RAW SNIPPETS:
{context_text[:6000]}"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=2500,
            messages=[{"role": "user", "content": synthesis_prompt}]
        )
        raw = next(b.text for b in resp.content if hasattr(b, 'text')).strip()
        import re as _re
        raw = _re.sub(r'^```(?:json)?\s*', '', raw, flags=_re.M)
        raw = _re.sub(r'\s*```$', '', raw, flags=_re.M).strip()
        parsed = json.loads(raw)
        _ICONS = {"policy": "🏛️", "geopolitical": "🌍", "news": "📰", "watch": "📅"}
        items = []
        for item in parsed:
            if not isinstance(item, dict): continue
            qtype = item.get("type", "news")
            items.append({
                "type":    qtype,
                "icon":    _ICONS.get(qtype, "📰"),
                "event":   (item.get("event") or "").strip(),
                "context": (item.get("context") or "").strip(),
                "impact":  (item.get("impact") or "").strip(),
            })
        # News items first, watch items at the end
        news_items  = [i for i in items if i["type"] != "watch"][:5]
        watch_items = [i for i in items if i["type"] == "watch"][:3]
        return news_items + watch_items
    except Exception:
        return []

def _fetch_web_context(earnings_today: list = None, econ: list = None) -> str:
    if not TAVILY_API_KEY: return "Web search not configured."
    today = datetime.now().strftime("%B %d %Y")
    # Build targeted queries — include specific catalyst tickers if available
    earnings_tickers = " ".join(e.get("symbol","") for e in (earnings_today or [])[:3]) if earnings_today else ""
    econ_event = (econ[0].get("event","") if econ else "") or ""
    queries = [
        f"US stock market macro cross-asset outlook {today}",
        f"Federal Reserve interest rate inflation expectations {today}",
        f"credit markets high yield spreads IG bonds risk appetite {today}",
        f"geopolitical risk energy commodities sector rotation {today}",
        f"institutional hedge fund positioning flows S&P 500 {today}",
    ]
    if earnings_tickers:
        queries.append(f"{earnings_tickers} earnings results analyst reaction {today}")
    if econ_event:
        queries.append(f"{econ_event} economic data market impact {today}")
    sections = []
    for q in queries:
        results = _tavily_search(q, max_results=5)
        if results:
            snippets = [f"• {r.get('title','')}: {r.get('content','').strip()[:400]}" for r in results[:5] if r.get('title')]
            if snippets: sections.append(f"[{q}]\n" + "\n".join(snippets))
    return "\n\n".join(sections) if sections else "No web results retrieved."

# ── FRED 2Y yield helper ───────────────────────────────────────────────────────
def _fetch_2y_yield() -> float | None:
    obs = _fetch_fred("DGS2", 3)
    if obs:
        try: return round(float(obs[0]["value"]), 2)
        except: pass
    return None

# ── Pre-build Today's Drivers from real data (earnings + econ + news/policy) ───
def _build_drivers(earnings_today: list, econ: list, news_items: list = None) -> list:
    drivers = []
    # 1. Earnings — most concrete, company-specific
    for e in (earnings_today or [])[:4]:
        sym = e.get("symbol",""); name = e.get("name", sym)
        eps_est = e.get("epsEstimated","?")
        timing = e.get("time","")
        timing_str = " (before open)" if timing=="bmo" else " (after close)" if timing=="amc" else ""
        drivers.append({"type":"earnings","icon":"📊",
            "event":f"{name} ({sym}) earnings{timing_str}",
            "impact":f"EPS estimate: {eps_est} — watch guidance, margins and forward outlook"})
    # 2. Economic data releases
    for e in (econ or [])[:3]:
        ev = e.get("event",""); country = e.get("country","")
        est = e.get("estimate"); prev = e.get("previous")
        _none = {None,"None","none","?",""}
        parts = []
        if str(est) not in _none: parts.append(f"Est: {est}")
        if str(prev) not in _none: parts.append(f"Prev: {prev}")
        impact = " | ".join(parts) if parts else "Watch for release outcome and market reaction"
        if ev:
            drivers.append({"type":"macro","icon":"📈",
                "event":f"[{country}] {ev}",
                "impact": impact})
    # 3. Policy & news headlines from Tavily (Fed, geopolitical, WSJ/FT/Bloomberg)
    for item in (news_items or [])[:6]:
        drivers.append(item)
    return drivers

# ── Bulletin generation ────────────────────────────────────────────────────────
# ══ JUST RELEASED — actual results of events from the last few days (hard sources only) ══
_RESULTS_LOOKBACK_DAYS = 5
_US_RESULT_RELEASES = {
    10:  ("CPI Inflation",           "CPIAUCSL",        "yoy_mom", "US Bureau of Labor Statistics via FRED"),
    50:  ("Non-Farm Payrolls",       "PAYEMS",          "jobs",    "US Bureau of Labor Statistics via FRED"),
    54:  ("PCE Price Index",         "PCEPI",           "yoy_mom", "US Bureau of Economic Analysis via FRED"),
    53:  ("GDP Growth Rate",         "A191RL1Q225SBEA", "gdp",     "US Bureau of Economic Analysis via FRED"),
    67:  ("Retail Sales",            "RSAFS",           "mom",     "US Census Bureau via FRED"),
    57:  ("PPI Producer Prices",     "PPIACO",          "yoy_mom", "US Bureau of Labor Statistics via FRED"),
    298: ("UMich Consumer Sentiment","UMCSENT",         "level",   "University of Michigan via FRED"),
}

def _fred_series_last_updated(series_id: str) -> str:
    """YYYY-MM-DD on which FRED last updated this series ('' if unknown)."""
    try:
        r = requests.get("https://api.stlouisfed.org/fred/series",
                         params={"series_id": series_id, "api_key": FRED_API_KEY, "file_type": "json"}, timeout=8)
        if r.status_code == 200:
            return ((r.json().get("seriess") or [{}])[0].get("last_updated") or "")[:10]
    except Exception:
        pass
    return ""

def _fred_result_values(series_id: str, kind: str):
    """Return (actual_str, previous_str, ref_period_label) from the latest FRED observations."""
    obs = _fetch_fred(series_id, 16)
    if len(obs) < 3:
        return None
    v = [float(o["value"]) for o in obs]
    d0 = obs[0]["date"]
    dt0 = datetime.strptime(d0, "%Y-%m-%d")
    ref = dt0.strftime("%B %Y")
    if kind == "yoy_mom" and len(v) >= 14:
        y0 = (v[0]/v[12]-1)*100; y1 = (v[1]/v[13]-1)*100
        m0 = (v[0]/v[1]-1)*100;  m1 = (v[1]/v[2]-1)*100
        return f"{y0:.1f}% YoY · {m0:+.1f}% MoM", f"{y1:.1f}% YoY · {m1:+.1f}% MoM", ref
    if kind == "mom":
        return f"{(v[0]/v[1]-1)*100:+.1f}% MoM", f"{(v[1]/v[2]-1)*100:+.1f}% MoM", ref
    if kind == "jobs":
        a = f"{v[0]-v[1]:+,.0f}K jobs"; p = f"{v[1]-v[2]:+,.0f}K jobs"
        ur = _fetch_fred("UNRATE", 2)
        if len(ur) >= 2:
            a += f" · unemployment {float(ur[0]['value']):.1f}%"
            p += f" · unemployment {float(ur[1]['value']):.1f}%"
        return a, p, ref
    if kind == "gdp":
        q = (dt0.month - 1)//3 + 1
        return f"{v[0]:+.1f}% annualised", f"{v[1]:+.1f}%", f"Q{q} {dt0.year}"
    if kind == "level":
        return f"{v[0]:.1f}", f"{v[1]:.1f}", ref
    return None

def _page_text(url: str) -> str:
    try:
        r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0 (compatible; Fintiq/1.0; +https://fintiq.uk)"})
        if r.status_code == 200:
            return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))
    except Exception:
        pass
    return ""

def _fetch_recent_releases(today) -> list:
    """Actual outcomes of releases/decisions in the last _RESULTS_LOOKBACK_DAYS days.
    Every number comes from FRED / BoE / ONS / Federal Reserve — never from the AI."""
    from concurrent.futures import ThreadPoolExecutor as _TPE3
    t_str = today.strftime("%Y-%m-%d")
    s_str = (today - timedelta(days=_RESULTS_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    out: list = []

    # ── US data (FRED) ────────────────────────────────────────────────
    def _us_one(rid, meta):
        name, sid, kind, src = meta
        try:
            r = requests.get("https://api.stlouisfed.org/fred/release/dates", params={
                "release_id": rid, "api_key": FRED_API_KEY, "file_type": "json",
                "sort_order": "desc", "realtime_start": s_str, "realtime_end": t_str}, timeout=8)
            dates = [x.get("date", "") for x in r.json().get("release_dates", [])] if r.status_code == 200 else []
            dates = [d for d in dates if s_str <= d <= t_str]
            if not dates: return None
            rel = max(dates)
            if _fred_series_last_updated(sid) < rel:      # FRED hasn't ingested the release yet
                return None
            vals = _fred_result_values(sid, kind)
            if not vals: return None
            a, p, ref = vals
            return {"id": f"macro:{name}:{rel}", "kind": "macro", "date": rel, "event": name, "country": "US",
                    "ref_period": ref, "actual": a, "previous": p, "source": src,
                    "url": f"https://fred.stlouisfed.org/series/{sid}"}
        except Exception:
            return None
    if FRED_API_KEY:
        with _TPE3(max_workers=4) as ex:
            for res in ex.map(lambda kv: _us_one(*kv), list(_US_RESULT_RELEASES.items())):
                if res: out.append(res)

    # ── Fed decision (target range from FRED + statement link from Fed RSS) ──
    try:
        fomc = [d for d in _FOMC_DATES if s_str <= d <= t_str]
        if fomc:
            dec = max(fomc)
            stmt_url = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
            try:
                import xml.etree.ElementTree as _ET
                rr = requests.get("https://www.federalreserve.gov/feeds/press_monetary.xml", timeout=8,
                                  headers={"User-Agent": "Mozilla/5.0 (compatible; Fintiq/1.0)"})
                if rr.status_code == 200:
                    for it in _ET.fromstring(rr.content).iter("item"):
                        if "FOMC statement" in (it.findtext("title") or ""):
                            stmt_url = (it.findtext("link") or stmt_url).strip(); break
            except Exception:
                pass
            up = _fetch_fred("DFEDTARU", 120); lo = _fetch_fred("DFEDTARL", 2)
            rec = {"id": f"cb:FOMC:{dec}", "kind": "central_bank", "date": dec,
                   "event": "FOMC Interest Rate Decision", "country": "US",
                   "source": "Federal Reserve / FRED", "url": stmt_url}
            if up and lo and up[0]["date"] >= dec:
                U = float(up[0]["value"]); L = float(lo[0]["value"])
                prevU = next((float(o["value"]) for o in up if float(o["value"]) != U), U)
                move = "unchanged" if prevU == U else (f"raised {abs(U-prevU)*100:.0f}bp" if U > prevU else f"cut {abs(U-prevU)*100:.0f}bp")
                rec.update({"actual": f"{L:.2f}–{U:.2f}% ({move})",
                            "previous": f"{L-(U-prevU):.2f}–{prevU:.2f}%" if prevU != U else "same range"})
            else:
                rec.update({"actual": "Statement published — see Federal Reserve", "previous": None})
            out.append(rec)
    except Exception:
        pass

    # ── Bank of England ───────────────────────────────────────────────
    try:
        txt = _page_text("https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates")
        ms = re.findall(r"(\d{1,2} [A-Z][a-z]+ \d{4})\s+Bank [Rr]ate (increased|reduced|maintained|decreased|cut) (?:to|at) (\d+(?:\.\d+)?)%", txt)
        if ms:
            d0 = datetime.strptime(ms[0][0], "%d %B %Y").strftime("%Y-%m-%d")
            if s_str <= d0 <= t_str:
                prev = f"{ms[1][2]}%" if len(ms) > 1 else None
                out.append({"id": f"cb:BoE:{d0}", "kind": "central_bank", "date": d0,
                            "event": "Bank of England Interest Rate Decision", "country": "UK",
                            "actual": f"Bank Rate {ms[0][2]}% ({ms[0][1]})", "previous": prev,
                            "source": "Bank of England (bankofengland.co.uk)",
                            "url": "https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates"})
    except Exception:
        pass

    # ── UK CPI (ONS bulletin) ─────────────────────────────────────────
    try:
        txt = _page_text("https://www.ons.gov.uk/economy/inflationandpriceindices/bulletins/consumerpriceinflation/latest")
        m = re.search(r"Release date:?\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})", txt)
        if m:
            rd = datetime.strptime(m.group(1), "%d %B %Y").strftime("%Y-%m-%d")
            if s_str <= rd <= t_str:
                hm = re.search(r"(?:CPI|Consumer Prices Index)[^%]{0,160}?(\d+(?:\.\d+)?)% in the 12 months to ([A-Z][a-z]+ \d{4})"
                               r"(?:[^%]{0,80}?(?:from|compared with) (\d+(?:\.\d+)?)%)?", txt)
                rec = {"id": f"macro:UK CPI Inflation:{rd}", "kind": "macro", "date": rd,
                       "event": "UK CPI Inflation", "country": "UK",
                       "source": "Office for National Statistics (ons.gov.uk)",
                       "url": "https://www.ons.gov.uk/economy/inflationandpriceindices/bulletins/consumerpriceinflation/latest"}
                if hm:
                    rec.update({"actual": f"{hm.group(1)}% YoY", "ref_period": hm.group(2),
                                "previous": f"{hm.group(3)}% YoY" if hm.group(3) else None})
                else:
                    rec.update({"actual": "Published — see ONS bulletin", "previous": None})
                out.append(rec)
    except Exception:
        pass
    return out

def _fetch_earnings_results(today) -> list:
    """Reported EPS vs analyst estimate for tracked companies that reported in the lookback window."""
    out: list = []
    lo = today - timedelta(days=_RESULTS_LOOKBACK_DAYS)
    def _one(sym, name):
        try:
            ed = yf.Ticker(sym).earnings_dates
            if ed is None or len(ed) == 0: return
            for idx, row in ed.iterrows():
                d = idx.date() if hasattr(idx, "date") else idx
                if not (lo <= d <= today): continue
                rep = row.get("Reported EPS"); est = row.get("EPS Estimate"); sur = row.get("Surprise(%)")
                if rep is None or pd.isna(rep): continue
                rec = {"id": f"earn:{sym}:{d}", "kind": "earnings", "date": d.strftime("%Y-%m-%d"),
                       "event": f"{name} ({sym}) earnings", "country": "US",
                       "actual": f"EPS {float(rep):.2f}",
                       "expected": f"EPS {float(est):.2f}" if est is not None and not pd.isna(est) else None,
                       "surprise": f"{float(sur):+.1f}%" if sur is not None and not pd.isna(sur) else None,
                       "source": "Yahoo Finance earnings history",
                       "url": f"https://finance.yahoo.com/quote/{sym}/analysis"}
                out.append(rec); break
        except Exception:
            pass
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_one, s, n) for s, n in _KEY_EARNINGS_TICKERS]
        for f_ in futs:
            try: f_.result(timeout=15)
            except Exception: pass
    return out

def _merge_results_ledger(fresh: list, today) -> list:
    """Keep results visible for the whole lookback window even if a source is flaky later."""
    path = f"{_DATA_DIR}/fintiq_results_ledger.json"
    ledger: dict = {}
    try:
        with open(path) as fh: ledger = json.load(fh)
    except Exception:
        ledger = {}
    for r in fresh: ledger[r["id"]] = r          # fresh data always wins
    cutoff = (today - timedelta(days=_RESULTS_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    ledger = {k: v for k, v in ledger.items() if v.get("date", "") >= cutoff}
    try:
        with open(path, "w") as fh: json.dump(ledger, fh)
    except Exception:
        pass
    return sorted(ledger.values(), key=lambda r: (r.get("date", ""), r.get("event", "")), reverse=True)

def _result_summary(r: dict) -> str:
    s = f"{r.get('country','')} {r.get('event','')}"
    if r.get("ref_period"): s += f" ({r['ref_period']})"
    s += f": {r.get('actual','')}"
    if r.get("expected"): s += f" vs analyst estimate {r['expected']}"
    if r.get("surprise"): s += f" (surprise {r['surprise']})"
    if r.get("previous"): s += f"; previous {r['previous']}"
    return s

# ══ MOMENTUM SCREEN — rule-based (academic factor score + chartist trend filter) ══
# Score  : volatility-adjusted 6-1 and 12-1 month return (skip last month), cross-sectional z-scores
#          (Jegadeesh & Titman 1993; same family as MSCI momentum indices).
# Filter : trend template — price > 150/200-day MA, 150 > 200, 200-day rising, 50 > 150,
#          within 25% of 52-week high, >=30% above 52-week low, relative strength percentile >= 70,
#          last month not down more than 10%, minimum liquidity.
# AI     : never picks stocks or states numbers; it only adds a catalyst sentence from headlines.
_MOM_TTL = 8 * 3600
_mom_mem: dict = {"at": 0.0, "data": None}

def _mom_download(tickers: list) -> dict:
    out: dict = {}
    for i in range(0, len(tickers), 80):
        chunk = tickers[i:i+80]
        try:
            df = yf.download(chunk, period="15mo", interval="1d", auto_adjust=True,
                             group_by="ticker", threads=True, progress=False)
        except Exception:
            continue
        for t in chunk:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                sub = sub[["Close", "Volume"]].dropna(subset=["Close"])
                if len(sub) >= 253:
                    out[t] = sub
            except Exception:
                pass
    return out

def _mom_metrics(sub) -> dict | None:
    import math as _m
    c = sub["Close"].astype(float); v = sub["Volume"].astype(float).fillna(0)
    if len(c) < 253: return None
    last = float(c.iloc[-1])
    r12 = float(c.iloc[-22]/c.iloc[-253]-1)       # 12-1 months
    r6  = float(c.iloc[-22]/c.iloc[-127]-1)       # 6-1 months
    r1m = float(last/c.iloc[-22]-1)
    vol = float(c.pct_change().dropna().iloc[-252:].std() * _m.sqrt(252))
    if not vol or vol != vol: return None
    hi = float(c.iloc[-252:].max()); lo = float(c.iloc[-252:].min())
    return {"price": last, "r12": r12, "r6": r6, "r1m": r1m, "vol": vol,
            "ma50": float(c.iloc[-50:].mean()), "ma150": float(c.iloc[-150:].mean()),
            "ma200": float(c.iloc[-200:].mean()), "ma200_prev": float(c.iloc[-221:-21].mean()),
            "hi": hi, "lo": lo, "dollar_vol": float((c.iloc[-50:]*v.iloc[-50:]).mean())}

def _compute_momentum_screen() -> dict:
    us = list(dict.fromkeys(_INDEX_TICKERS["sp500"] + _INDEX_TICKERS["nasdaq100"]))
    uk = list(dict.fromkeys(_INDEX_TICKERS["ftse100"]))
    frames = _mom_download(us + uk + ["^GSPC", "^FTSE"])
    bench = {}
    for k in ("^GSPC", "^FTSE"):
        bm = _mom_metrics(frames[k]) if k in frames else None
        if bm: bench[k] = (bm["r12"] + bm["r6"]) / 2
    rows = []
    for sym in us + uk:
        if sym not in frames: continue
        m = _mom_metrics(frames[sym])
        if not m: continue
        is_uk = sym.endswith(".L")
        bk = "^FTSE" if is_uk else "^GSPC"
        if bk not in bench: continue
        m.update({"sym": sym, "is_uk": is_uk, "bench": "FTSE 100" if is_uk else "S&P 500",
                  "excess": (m["r12"] + m["r6"]) / 2 - bench[bk]})
        rows.append(m)
    if len(rows) < 50:
        return {"picks": [], "universe": len(rows), "passed": 0, "error": "insufficient data"}
    df = pd.DataFrame(rows)
    def z(s): return ((s - s.mean()) / s.std()).clip(-3, 3)
    df["score"] = (z(df["r6"] / df["vol"]) + z(df["r12"] / df["vol"])) / 2
    df["rs_pct"] = df["excess"].rank(pct=True) * 100
    liq = df.apply(lambda r: (r["dollar_vol"] / 100 >= 10e6) if r["is_uk"] else (r["dollar_vol"] >= 25e6), axis=1)
    ok = ((df["price"] > df["ma150"]) & (df["price"] > df["ma200"]) & (df["ma150"] > df["ma200"]) &
          (df["ma200"] > df["ma200_prev"]) & (df["ma50"] > df["ma150"]) &
          (df["price"] >= 0.75 * df["hi"]) & (df["price"] >= 1.30 * df["lo"]) &
          (df["rs_pct"] >= 70) & (df["r1m"] > -0.10) & liq & (df["score"] > 0))
    cand = df[ok].sort_values("score", ascending=False).reset_index(drop=True)
    passed = int(len(cand))
    # Names + sectors for the top candidates only (keeps it fast)
    top = cand.head(12)      # no sector / country caps: the best 12 by score, wherever they are
    info: dict = {}
    def _info(sym):
        try:
            i = yf.Ticker(sym).info or {}
            info[sym] = (i.get("shortName") or i.get("longName") or sym, i.get("sector") or "Other")
        except Exception:
            info[sym] = (sym, "Other")
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(_info, list(top["sym"])))
    picks: list = []
    for rank, r in top.iterrows():
        name, sector = info.get(r["sym"], (r["sym"], "Other"))
        picks.append({
            "symbol": r["sym"], "name": name, "sector": sector, "rank": int(rank) + 1,
            "price": round(r["price"], 2), "benchmark": r["bench"],
            "r12_pct": round(r["r12"]*100, 1), "r6_pct": round(r["r6"]*100, 1), "r1m_pct": round(r["r1m"]*100, 1),
            "excess_pct": round(r["excess"]*100, 1), "off_high_pct": round((1 - r["price"]/r["hi"])*100, 1),
            "vol_pct": round(r["vol"]*100, 0), "rs_pct": round(float(r["rs_pct"]), 0),
            "score": round(float(r["score"]), 2),
        })
        if len(picks) >= 12: break
    # Distribution of 12-1 month returns per market — lets Deep Dive place any stock's momentum
    # as a percentile of the universe without recomputing it.
    qs = [i / 100 for i in range(101)]
    r12_q = {}
    for mk, flag in (("us", False), ("uk", True)):
        s = df.loc[df["is_uk"] == flag, "r12"].dropna()
        if len(s) >= 30:
            r12_q[mk] = [round(float(x), 5) for x in s.quantile(qs).tolist()]
    return {"picks": picks, "universe": int(len(df)), "passed": passed, "r12_q": r12_q,
            "computed_at": datetime.now().isoformat()}

def _get_momentum_screen() -> dict:
    now_ts = time.time()
    if _mom_mem["data"] and now_ts - _mom_mem["at"] < _MOM_TTL:
        return _mom_mem["data"]
    path = f"{_DATA_DIR}/fintiq_momentum_cache.json"
    try:
        with open(path) as fh: disk = json.load(fh)
        if now_ts - disk.get("_at", 0) < _MOM_TTL:
            _mom_mem.update({"at": disk["_at"], "data": disk["data"]}); return disk["data"]
    except Exception:
        pass
    try:
        data = _compute_momentum_screen()
        if data.get("picks"):
            _mom_mem.update({"at": now_ts, "data": data})
            try:
                with open(path, "w") as fh: json.dump({"_at": now_ts, "data": data}, fh)
            except Exception: pass
        return data
    except Exception as e:
        print(f"[MOMENTUM] failed: {e}", flush=True)
        return _mom_mem["data"] or {"picks": [], "universe": 0, "passed": 0, "error": str(e)}

def _mom_quantiles() -> dict:
    """Universe 12-1m return quantiles from the cached momentum screen (never triggers a recompute)."""
    d = _mom_mem.get("data")
    if not d:
        try:
            with open(f"{_DATA_DIR}/fintiq_momentum_cache.json") as fh:
                d = json.load(fh).get("data")
        except Exception:
            d = None
    return (d or {}).get("r12_q") or {}

def _momentum_reason(p: dict) -> str:
    return (f"Ranked #{p['rank']} of the stocks passing the trend filter. 12-1 month return {p['r12_pct']:+.0f}%, "
            f"6-1 month {p['r6_pct']:+.0f}% (annualised volatility {p['vol_pct']:.0f}%); "
            f"{p['excess_pct']:+.0f} points vs {p['benchmark']}; {p['off_high_pct']:.0f}% below its 52-week high; "
            f"above its 50/150/200-day averages; relative-strength percentile {p['rs_pct']:.0f}.")

# ══ VALUE & DIVIDEND SCREENS — rule-based, Yahoo Finance data, no AI ══
# Value    : multi-factor cheapness vs SECTOR peers (earnings yield, FCF yield, EBITDA/EV, book-to-market),
#            positive earnings + FCF, market cap >= $2B, Piotroski F-score >= 6 as a value-trap guardrail.
# Dividend : yield 2.5-8%, >=10 years paid with no cut (median payment/yr), 5y growth >= 0,
#            payout <= 75% of earnings, <= 80% of FCF, net debt/EBITDA <= 3.5.
# Excluded : Financial Services (banks, insurers etc.) and Real Estate/REITs. No sector or country caps.
_VD_TTL = 24 * 3600
_vd_mem: dict = {"at": 0.0, "data": None}
_VD_EXCLUDE_SECTORS = {"Financial Services", "Real Estate"}

def _cur_fmt(v, cur: str) -> str:
    try:
        if cur in ("GBp", "GBX"): return f"{v:.1f}p"
        symbol = {"USD": "$", "GBP": "£", "EUR": "€"}.get(cur, "")
        return f"{symbol}{v:.2f}"
    except Exception:
        return "—"

def _vd_collect(sym: str):
    i = None
    for _ in range(2):
        try:
            i = yf.Ticker(sym).info or {}
            if i.get("marketCap"): break
        except Exception:
            time.sleep(0.5)
    if not i or not i.get("marketCap"): return None
    g = i.get
    return {"sym": sym, "is_uk": sym.endswith(".L"), "name": g("shortName") or g("longName") or sym,
            "sector": g("sector") or "Other", "industry": g("industry") or "", "mcap": g("marketCap"),
            "price": g("currentPrice") or g("regularMarketPrice"), "cur": g("currency") or "USD",
            "pe": g("trailingPE"), "pb": g("priceToBook"), "ev_ebitda": g("enterpriseToEbitda"),
            "fcf": g("freeCashflow"), "ebitda": g("ebitda"), "eps": g("trailingEps"), "payout": g("payoutRatio"),
            "div_rate": g("dividendRate") or g("trailingAnnualDividendRate"), "shares": g("sharesOutstanding"),
            "debt": g("totalDebt"), "cash": g("totalCash")}

def _vd_df(rows: list):
    df = pd.DataFrame(rows)
    for c in ("mcap", "price", "pe", "pb", "ev_ebitda", "fcf", "ebitda", "eps", "payout", "div_rate", "shares", "debt", "cash"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df

def _piotroski(sym: str):
    """Piotroski F-score (0-9) from annual statements. Returns (score, tests_available)."""
    try:
        t = yf.Ticker(sym)
        inc, bs, cf = t.financials, t.balance_sheet, t.cashflow
        def val(df, names, k):
            try:
                if df is None or df.empty or k >= len(df.columns): return None
                for n in names:
                    if n in df.index:
                        x = df.loc[n].iloc[k]
                        if pd.notna(x): return float(x)
            except Exception:
                pass
            return None
        ni0, ni1 = val(inc, ["Net Income"], 0), val(inc, ["Net Income"], 1)
        ta0, ta1 = val(bs, ["Total Assets"], 0), val(bs, ["Total Assets"], 1)
        cfo0 = val(cf, ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"], 0)
        ltd0, ltd1 = val(bs, ["Long Term Debt"], 0), val(bs, ["Long Term Debt"], 1)
        ca0, ca1 = val(bs, ["Current Assets"], 0), val(bs, ["Current Assets"], 1)
        cl0, cl1 = val(bs, ["Current Liabilities"], 0), val(bs, ["Current Liabilities"], 1)
        sh0, sh1 = val(bs, ["Ordinary Shares Number", "Share Issued"], 0), val(bs, ["Ordinary Shares Number", "Share Issued"], 1)
        gp0, gp1 = val(inc, ["Gross Profit"], 0), val(inc, ["Gross Profit"], 1)
        rv0, rv1 = val(inc, ["Total Revenue"], 0), val(inc, ["Total Revenue"], 1)
        roa0 = ni0 / ta0 if ni0 is not None and ta0 else None
        roa1 = ni1 / ta1 if ni1 is not None and ta1 else None
        sig = [
            None if roa0 is None else roa0 > 0,
            None if cfo0 is None else cfo0 > 0,
            None if roa0 is None or roa1 is None else roa0 > roa1,
            None if cfo0 is None or roa0 is None or not ta0 else cfo0 / ta0 > roa0,
            None if None in (ltd0, ltd1) or not ta0 or not ta1 else ltd0 / ta0 <= ltd1 / ta1,
            None if None in (ca0, ca1, cl0, cl1) or not cl0 or not cl1 else ca0 / cl0 >= ca1 / cl1,
            None if sh0 is None or sh1 is None else sh0 <= sh1 * 1.005,
            None if None in (gp0, gp1, rv0, rv1) or not rv0 or not rv1 else gp0 / rv0 > gp1 / rv1,
            None if None in (rv0, rv1) or not ta0 or not ta1 else rv0 / ta0 > rv1 / ta1,
        ]
        return sum(1 for x in sig if x), sum(1 for x in sig if x is not None)
    except Exception:
        return 0, 0

def _screen_value(df) -> list:
    e = df[(~df["sector"].isin(_VD_EXCLUDE_SECTORS)) & (df["mcap"] >= 2e9) & (df["pe"] > 0) & (df["fcf"] > 0)].copy()
    if len(e) < 30: return []
    e["ey"] = 1 / e["pe"]; e["fy"] = e["fcf"] / e["mcap"]
    e["eb"] = (1 / e["ev_ebitda"]).where(e["ev_ebitda"] > 0)
    e["bm"] = (1 / e["pb"]).where(e["pb"] > 0)
    big = e["sector"].map(e["sector"].value_counts()) >= 8        # rank within sector when it has enough peers
    ranks = pd.DataFrame(index=e.index)
    for c in ("ey", "fy", "eb", "bm"):
        ranks[c] = e.groupby("sector")[c].rank(pct=True).where(big, e[c].rank(pct=True))
    e["vscore"] = ranks.mean(axis=1).where(ranks.notna().sum(axis=1) >= 3)
    e["med_pe"] = e.groupby("sector")["pe"].transform("median").where(big, e["pe"].median())
    cand = e.dropna(subset=["vscore"]).sort_values("vscore", ascending=False).head(40)
    fscores: dict = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for sym, res in zip(list(cand["sym"]), ex.map(_piotroski, list(cand["sym"]))): fscores[sym] = res
    picks: list = []
    for _, r in cand.iterrows():
        sc, av = fscores.get(r["sym"], (0, 0))
        if sc < 6 or av < 7: continue
        disc = (1 - r["pe"] / r["med_pe"]) * 100
        cmp_txt = f"{abs(disc):.0f}% {'below' if disc >= 0 else 'above'} the sector median of {r['med_pe']:.1f}x"
        why = (f"Cheap relative to {r['sector']} peers: P/E {r['pe']:.1f}x ({cmp_txt}), free-cash-flow yield "
               f"{r['fy']*100:.1f}%" + (f", EV/EBITDA {r['ev_ebitda']:.1f}x" if pd.notna(r["ev_ebitda"]) and r["ev_ebitda"] > 0 else "") +
               (f", price/book {r['pb']:.1f}x" if pd.notna(r["pb"]) and r["pb"] > 0 else "") +
               f". Piotroski F-score {sc}/9: the company is profitable and improving, so it is cheap without being distressed.")
        rows = [["P/E (trailing)", f"{r['pe']:.1f}x · sector median {r['med_pe']:.1f}x"],
                ["Free-cash-flow yield", f"{r['fy']*100:.1f}%"],
                ["EV/EBITDA", f"{r['ev_ebitda']:.1f}x" if pd.notna(r["ev_ebitda"]) and r["ev_ebitda"] > 0 else "—"],
                ["Price/Book", f"{r['pb']:.1f}x" if pd.notna(r["pb"]) and r["pb"] > 0 else "—"],
                ["Piotroski F-score", f"{sc} / 9"],
                ["Market cap", f"{r['mcap']/1e9:.1f}B"]]
        picks.append({"setup": r["sym"], "type": "stock", "name": r["name"], "sector": r["sector"],
                      "thesis": why, "rows": rows,
                      "summary": f"P/E {r['pe']:.1f}x · FCF yield {r['fy']*100:.1f}%",
                      "source": "Fintiq value screen · Yahoo Finance fundamentals"})
        if len(picks) >= 12: break
    return picks

def _div_series(sym: str):
    try:
        s = yf.Ticker(sym).dividends
        if s is None or len(s) < 20: return None
        idx = pd.to_datetime(s.index)
        if getattr(idx, "tz", None) is not None: idx = idx.tz_localize(None)
        return pd.Series(s.values.astype(float), index=idx)
    except Exception:
        return None

def _div_metrics(s, price, is_uk: bool):
    ly = datetime.now().year - 1
    scale = 1.0
    ttm_raw = float(s[s.index > pd.Timestamp.now() - pd.Timedelta(days=365)].sum())
    if is_uk and price and ttm_raw and ttm_raw / price < 0.005: scale = 100.0     # Yahoo gave GBP, price is in pence
    s = s * scale
    g = s.groupby(s.index.year)
    med = g.median().to_dict(); ann = g.sum().to_dict(); cnt = g.count().to_dict()
    if any(med.get(y, 0) <= 0 for y in range(ly - 9, ly + 1)): return None        # 10 consecutive paying years
    for y in range(ly - 8, ly + 1):
        if med[y] < 0.97 * med[y - 1]: return None                                  # no cut in typical payment
    cagr = (med[ly] / med[ly - 5]) ** (1 / 5) - 1
    if cagr < 0: return None
    streak = 0; y = ly
    while (y - 1) in med and med[y] > med[y - 1] * 1.001: streak += 1; y -= 1
    n_paid = 1; y = ly
    while (y - 1) in med and med[y - 1] > 0 and med[y] >= 0.97 * med[y - 1]: n_paid += 1; y -= 1
    ttm = ttm_raw * scale
    return {"cagr": cagr * 100, "streak": streak, "years_paid": n_paid, "ttm": ttm,
            "yield": ttm / price * 100 if price else None,
            "annual": [(y_, ann[y_], cnt[y_]) for y_ in (ly - 2, ly - 1, ly) if y_ in ann],
            "payments": [(d.strftime("%d %b %Y"), float(a)) for d, a in s.tail(4).items()]}

def _screen_dividend(df) -> list:
    e = df[(~df["sector"].isin(_VD_EXCLUDE_SECTORS)) & (df["mcap"] >= 2e9) & (df["eps"] > 0) &
           (df["div_rate"] > 0) & (df["price"] > 0)].copy()
    e["payout_e"] = e["payout"].where(e["payout"] > 0, e["div_rate"] / e["eps"])
    e["fcf_payout"] = (e["div_rate"] * e["shares"] / e["fcf"]).where(e["fcf"] > 0)
    e["nd_ebitda"] = ((e["debt"].fillna(0) - e["cash"].fillna(0)) / e["ebitda"]).where(e["ebitda"] > 0)
    e = e[(e["payout_e"] <= 0.75) & (e["fcf_payout"] <= 0.8) & (e["nd_ebitda"] <= 3.5)]
    if e.empty: return []
    series: dict = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for sym, s in zip(list(e["sym"]), ex.map(_div_series, list(e["sym"]))): series[sym] = s
    out = []
    for _, r in e.iterrows():
        s = series.get(r["sym"])
        if s is None: continue
        m = _div_metrics(s, float(r["price"]), bool(r["is_uk"]))
        if not m or m["yield"] is None or not (2.5 <= m["yield"] <= 8.0): continue
        out.append((r, m))
    if not out: return []
    t = pd.DataFrame({"y": [m["yield"] for _, m in out], "g": [m["cagr"] for _, m in out],
                      "p": [-r["fcf_payout"] for r, _ in out], "s": [min(m["streak"], 25) for _, m in out]})
    score = t.rank(pct=True).mean(axis=1)
    order = sorted(range(len(out)), key=lambda i: -score.iloc[i])[:12]
    picks: list = []
    for i in order:
        r, m = out[i]; cur = r["cur"]
        pay_pct = r["payout_e"] * 100; fcfp = r["fcf_payout"] * 100
        why = (f"Yields {m['yield']:.1f}% and has paid a dividend every year for {m['years_paid']}+ years without cutting it, "
               f"growing about {m['cagr']:.1f}% a year over the last 5 years ({m['streak']} straight years of increases). "
               f"It is well covered: {pay_pct:.0f}% of earnings and {fcfp:.0f}% of free cash flow, with net debt of {r['nd_ebitda']:.1f}x EBITDA.")
        rows = [["Dividend yield (last 12 months)", f"{m['yield']:.1f}%"],
                ["Payout vs earnings", f"{pay_pct:.0f}%"],
                ["Payout vs free cash flow", f"{fcfp:.0f}%"],
                ["5-yr dividend growth (per year)", f"{m['cagr']:+.1f}%"],
                ["Consecutive years of increases", str(m["streak"])],
                ["Years paid without a cut", f"{m['years_paid']}+"],
                ["Net debt / EBITDA", f"{r['nd_ebitda']:.1f}x"]]
        extra = [[f"{y_} total ({c_} payment{'s' if c_ != 1 else ''})", _cur_fmt(a_, cur)] for y_, a_, c_ in m["annual"]]
        extra += [[f"Paid {d_}", _cur_fmt(a_, cur)] for d_, a_ in reversed(m["payments"])]
        picks.append({"setup": r["sym"], "type": "stock", "name": r["name"], "sector": r["sector"],
                      "thesis": why, "rows": rows,
                      "summary": f"Yield {m['yield']:.1f}% · {m['years_paid']}+ yrs paid",
                      "extra_title": "Dividend per share — last 3 years and latest 4 payments", "extra_rows": extra,
                      "source": "Fintiq dividend screen · Yahoo Finance dividend history"})
    return picks

def _compute_value_dividend() -> dict:
    syms = list(dict.fromkeys(_INDEX_TICKERS["sp500"] + _INDEX_TICKERS["nasdaq100"] + _INDEX_TICKERS["ftse100"]))
    rows: list = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for r in ex.map(_vd_collect, syms):
            if r: rows.append(r)
    if len(rows) < 100:
        return {"value": [], "dividend": [], "universe": len(rows), "error": "insufficient data"}
    df = _vd_df(rows)
    return {"value": _screen_value(df), "dividend": _screen_dividend(df),
            "universe": int(len(df)), "computed_at": datetime.now().isoformat()}

def _get_value_dividend() -> dict:
    now_ts = time.time()
    if _vd_mem["data"] and now_ts - _vd_mem["at"] < _VD_TTL:
        return _vd_mem["data"]
    path = f"{_DATA_DIR}/fintiq_valdiv_cache.json"
    try:
        with open(path) as fh: disk = json.load(fh)
        if now_ts - disk.get("_at", 0) < _VD_TTL:
            _vd_mem.update({"at": disk["_at"], "data": disk["data"]}); return disk["data"]
    except Exception:
        pass
    try:
        data = _compute_value_dividend()
        if data.get("value") or data.get("dividend"):
            _vd_mem.update({"at": now_ts, "data": data})
            try:
                with open(path, "w") as fh: json.dump({"_at": now_ts, "data": data}, fh)
            except Exception: pass
        return data
    except Exception as e:
        print(f"[VALDIV] failed: {e}", flush=True)
        return _vd_mem["data"] or {"value": [], "dividend": [], "universe": 0, "error": str(e)}

def _build_fact_drivers(econ: list, earnings_today: list, geo_news: list, corp_news: list, today_str: str) -> list:
    """Today's Drivers from HARD sources only (official calendar, earnings calendar, real headlines).
    The AI later adds a one-sentence commentary per driver — it never creates the driver itself."""
    today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
    out: list = []
    # 1. Calendar events today or within 2 days
    for e in econ:
        try: d = datetime.strptime(e["date"][:10], "%Y-%m-%d").date()
        except Exception: continue
        delta = (d - today_d).days
        if 0 <= delta <= 2 and e.get("impact") == "High":
            when = "TODAY" if delta == 0 else ("tomorrow" if delta == 1 else f"in {delta} days")
            ref = f" ({e['ref_period']} data)" if e.get("ref_period") else ""
            is_cb = "Interest Rate" in e["event"]
            prev = f" Previous reading: {e['previous']}." if e.get("previous") else ""
            out.append({
                "type": "policy" if is_cb else "macro", "icon": "🏛" if is_cb else "📈",
                "event": f"{e['country']} {e['event']}{ref} — {when}",
                "facts": f"Scheduled for {d.strftime('%A %d %B %Y')} ({when}).{prev}",
                "source": e.get("source", ""), "url": e.get("url", ""),
            })
        if len(out) >= 2: break
    # 2. Earnings reporting today
    for er in (earnings_today or [])[:2]:
        est = er.get("eps_est")
        out.append({
            "type": "earnings", "icon": "📊",
            "event": f"{er.get('name', er.get('symbol',''))} ({er.get('symbol','')}) reports today",
            "facts": f"Earnings date {er.get('date', today_str)}." + (f" Analyst EPS estimate: {est}." if est is not None else ""),
            "source": "Yahoo Finance earnings calendar", "url": f"https://finance.yahoo.com/quote/{er.get('symbol','')}",
        })
    # 3. Real headlines (title + source + link come straight from the feed)
    for it in (geo_news or [])[:3] + (corp_news or [])[:3]:
        if len(out) >= 6: break
        out.append({
            "type": "geopolitical" if it in (geo_news or []) else "news",
            "icon": "🌍" if it in (geo_news or []) else "📰",
            "event": it.get("title", "")[:110],
            "facts": "Headline as published by " + (it.get("source") or "the source") + ".",
            "source": it.get("source", ""), "url": it.get("url", ""),
        })
    for i, d_ in enumerate(out, 1): d_["id"] = f"D{i}"
    return out

def _build_fact_risks(bd: dict, yield_2y, econ: list, today_str: str) -> list:
    """Risk Radar from live numbers + the official calendar. Fully rule-based; AI only comments."""
    out: list = []
    def f(sym, k="price"):
        try: return float(bd.get(sym, {}).get(k))
        except Exception: return None
    vix, v9, v3 = f("^VIX"), f("^VIX9D"), f("^VIX3M")
    if vix is not None:
        flag = "🔴" if vix >= 25 else "🟡" if vix >= 20 else "🟢"
        out.append({"flag": flag, "title": f"VIX fear gauge at {vix:.1f}",
                    "facts": f"VIX spot {vix:.1f}" + (f", VIX9D {v9:.1f}" if v9 else "") + (f", VIX3M {v3:.1f}" if v3 else "") + ". Above 20 = elevated worry; above 25 = high stress.",
                    "source": "Yahoo Finance (CBOE VIX indices)"})
    if vix is not None and v9 is not None and v9 > vix:
        out.append({"flag": "🟡", "title": "VIX term structure inverted",
                    "facts": f"9-day VIX ({v9:.1f}) is above spot VIX ({vix:.1f}) — traders are pricing more near-term stress than usual.",
                    "source": "Yahoo Finance (CBOE VIX indices)"})
    t10 = f("^TNX")
    if t10 is not None and yield_2y:
        sp = round(t10 - float(yield_2y), 2)
        out.append({"flag": "🔴" if sp < 0 else "🟢", "title": "Yield curve " + ("inverted" if sp < 0 else "positive"),
                    "facts": f"10Y Treasury {t10:.2f}% vs 2Y {float(yield_2y):.2f}%: spread {sp:+.2f} percentage points.",
                    "source": "Yahoo Finance (10Y) / FRED DGS2 (2Y)"})
    hyg = f("HYG", "chg_pct")
    if hyg is not None:
        out.append({"flag": "🟡" if hyg <= -0.5 else "🔵", "title": "Credit market " + ("under pressure" if hyg <= -0.5 else "steady"),
                    "facts": f"HYG (high-yield bond ETF) {hyg:+.2f}% today.", "source": "Yahoo Finance"})
    brent, brent_c = f("BZ=F"), f("BZ=F", "chg_pct")
    if brent is not None and brent_c is not None and abs(brent_c) >= 2:
        out.append({"flag": "🟡", "title": f"Oil moving {brent_c:+.1f}%",
                    "facts": f"Brent crude ${brent:.2f}, {brent_c:+.2f}% today.", "source": "Yahoo Finance"})
    # Central-bank / inflation events inside 7 days
    today_d = datetime.strptime(today_str, "%Y-%m-%d").date()
    near = []
    for e in econ:
        try: d = datetime.strptime(e["date"][:10], "%Y-%m-%d").date()
        except Exception: continue
        if 0 <= (d - today_d).days <= 7 and ("Interest Rate" in e["event"] or "CPI" in e["event"]):
            near.append((d, e))
    if near:
        txt = "; ".join(f"{e['country']} {e['event']} on {d.strftime('%a %d %b')}" for d, e in near[:4])
        srcs = ", ".join(sorted({e["source"].split(" (")[0] for _, e in near}))
        out.append({"flag": "🟡", "title": "Rate & inflation events this week",
                    "facts": txt + ".", "source": srcs})
    out = out[:5]
    for i, r in enumerate(out, 1): r["id"] = f"R{i}"
    return out

def _generate_bulletin() -> dict:
    # Mag7 tickers needed for sentiment + spotlight
    _MAG7_SYMS = [sym for sym, _ in _MAG7]
    syms = [s for s,_,_,_ in _BRIEF_INDICES] + [s for s,_,_ in _BRIEF_INSTRUMENTS] + _MAG7_SYMS
    bd = _fetch_brief_data(syms)

    # Parallel: RSS news, FRED/FOMC calendar, yfinance earnings, sector data
    # NOTE: _fetch_all_market_news runs SYNCHRONOUSLY (not in the pool) so Tavily
    # request errors surface clearly in logs without being hidden by future timeouts.
    # Momentum screen runs in the background while the other data loads (cached 8h)
    _mom_pool = ThreadPoolExecutor(max_workers=2)
    _f_mom = _mom_pool.submit(_get_momentum_screen)
    _f_vd  = _mom_pool.submit(_get_value_dividend)       # value + dividend screens (cached 24h)
    with ThreadPoolExecutor(max_workers=5) as _ex:
        _f_news    = _ex.submit(_fetch_rss_news)
        _f_econ    = _ex.submit(_fetch_econ_calendar_v2)
        _f_sectors = _ex.submit(_fetch_sector_data)
        _f_earn    = _ex.submit(_fetch_earnings_v2)
        news_rss      = _f_news.result(timeout=20)
        econ          = _f_econ.result(timeout=15)
        sectors       = _f_sectors.result(timeout=15)
        earnings_list = _f_earn.result(timeout=15)

    # Run news fetch synchronously so Tavily errors appear directly in logs
    try:
        geo_news, corp_news = _fetch_all_market_news()
    except Exception as _e:
        import traceback as _tb
        print(f"[ALLNEWS FAILED] {type(_e).__name__}: {_e}\n{_tb.format_exc()}", flush=True)
        geo_news, corp_news = _fetch_geo_news_rss(), []

    earnings_today = [e for e in earnings_list if e.get("is_today")]

    # Computed sections (non-AI)
    sentiment       = _compute_sentiment_score(bd)
    global_monitors = _fetch_global_monitors_live(bd)
    mag7_data       = _fetch_mag7_data(bd, earnings_list)

    web_context = _fetch_web_context(earnings_today, econ)

    # Fetch 2Y yield for curve context
    yield_2y = _fetch_2y_yield()

    def pct(v): return f"{v:+.2f}%" if v is not None else "n/a"
    def pr(sym): return bd.get(sym, {})

    spx=pr("^GSPC"); vix=pr("^VIX"); gold=pr("GC=F"); brent=pr("BZ=F")
    dxy=pr("DX-Y.NYB"); tnx=pr("^TNX"); gbp=pr("GBPUSD=X"); eur=pr("EURUSD=X")
    jpy=pr("USDJPY=X"); spyf=pr("ES=F"); nqf=pr("NQ=F")
    hyg=pr("HYG"); lqd=pr("LQD")
    vix9d=pr("^VIX9D"); vix3m=pr("^VIX3M")

    # VIX term structure signal
    vix_spot = vix.get("price"); vix9d_val = vix9d.get("price"); vix3m_val = vix3m.get("price")
    vix_term = ""
    if vix9d_val and vix_spot and vix3m_val:
        if float(vix9d_val) > float(vix_spot): vix_term = f" | VIX9D {vix9d_val} > spot {vix_spot} — INVERTED near-term stress"
        else: vix_term = f" | VIX9D {vix9d_val} < spot {vix_spot} < VIX3M {vix3m_val} — contango intact"

    tnx_val = float(tnx.get("price") or 0); y2_val = float(yield_2y or 0)
    curve_spread = round(tnx_val - y2_val, 2) if tnx.get("price") and yield_2y else None

    mkt = (f"S&P 500: {spx.get('price','n/a')} ({pct(spx.get('chg_pct'))})\n"
           f"S&P Futures: {spyf.get('price','n/a')} ({pct(spyf.get('chg_pct'))})\n"
           f"Nasdaq Futures: {nqf.get('price','n/a')} ({pct(nqf.get('chg_pct'))})\n"
           f"VIX: {vix.get('price','n/a')}{vix_term}\n"
           f"Gold: {gold.get('price','n/a')} ({pct(gold.get('chg_pct'))})\n"
           f"Brent: {brent.get('price','n/a')} ({pct(brent.get('chg_pct'))})\n"
           f"DXY: {dxy.get('price','n/a')} ({pct(dxy.get('chg_pct'))})\n"
           f"10Y UST: {tnx.get('price','n/a')}% | 2Y UST: {yield_2y or 'n/a'}% | Curve (10-2Y): {curve_spread if curve_spread is not None else 'n/a'}bps\n"
           f"HYG (HY Credit ETF): {hyg.get('price','n/a')} ({pct(hyg.get('chg_pct'))})\n"
           f"LQD (IG Credit ETF): {lqd.get('price','n/a')} ({pct(lqd.get('chg_pct'))})\n"
           f"GBP/USD: {gbp.get('price','n/a')}\nEUR/USD: {eur.get('price','n/a')}\nUSD/JPY: {jpy.get('price','n/a')}\n")

    region_txt = "\n".join(f"{lbl}: {bd.get(sym,{}).get('price','n/a')} ({pct(bd.get(sym,{}).get('chg_pct'))})"
                           for sym,lbl,_,region in _BRIEF_INDICES if region in ("Asia","Europe","UK"))
    news_txt = "\n".join(f"- {n.get('title','')}" for n in (news_rss or [])[:8] if n.get('title')) or "No news available"
    now = datetime.now(); hour = now.hour
    session = "Pre-Market" if hour<8 else "Morning" if hour<12 else "Midday" if hour<14 else "Close Watch" if hour<16 else "After-Hours"
    today_str = now.strftime("%Y-%m-%d")
    today_long = now.strftime("%A %d %B %Y")
    def _econ_line(e):
        try:
            d = datetime.strptime(e["date"][:10], "%Y-%m-%d").date()
            delta = (d - now.date()).days
            when = "TODAY" if delta == 0 else "tomorrow" if delta == 1 else f"in {delta} days"
            ds = d.strftime("%a %d %b %Y")
        except Exception:
            when, ds = "", e.get("date", "")
        ref = f" [covers {e['ref_period']}]" if e.get("ref_period") else ""
        return f"- {ds} ({when}) [{e.get('country','')}] {e.get('event','')}{ref} — source: {e.get('source','')}"
    econ_txt = ("VERIFIED SCHEDULE (from official sources — these are the ONLY correct dates):\n" +
                ("\n".join(_econ_line(e) for e in econ[:14]) if econ else "No scheduled events found") +
                "\nEvents dated today or later have NOT been published yet unless a NEWS HEADLINE below says so.")
    sector_txt = "  |  ".join(f"{name}: {f'{v:+.1f}%' if v is not None else 'n/a'}"
                               for sym,name in _SECTOR_ETFS for v in [sectors.get(sym)]) or "No sector data"
    earnings_txt = "\n".join(f"- {e.get('symbol','')} ({e.get('name','')}) — EPS est: {e.get('eps_est','n/a')}"
                              for e in (earnings_today or [])) or "No major earnings today"

    # Hard-sourced Drivers + Risk Radar (AI only comments on them — see prompt)
    fact_drivers = _build_fact_drivers(econ, earnings_today, geo_news, corp_news, today_str)
    fact_risks   = _build_fact_risks(bd, yield_2y, econ, today_str)

    # Just Released: actual outcomes of the last few days (persisted so they don't vanish)
    try:
        recent_results = _merge_results_ledger(
            _fetch_recent_releases(now.date()) + _fetch_earnings_results(now.date()), now.date())
    except Exception as _re_err:
        print(f"[RESULTS] failed: {_re_err}", flush=True)
        recent_results = []
    recent_results = recent_results[:12]
    for i, r_ in enumerate(recent_results, 1): r_["cid"] = f"J{i}"
    results_txt = "\n".join(f"- {r_['date']}: {_result_summary(r_)} (source: {r_['source']})"
                            for r_ in recent_results) or "None found in the last few days."

    # Momentum screen result (rule-based). Wait for the background job if still running.
    try:
        momentum = _f_mom.result(timeout=150)
    except Exception as _me:
        print(f"[MOMENTUM] unavailable: {_me}", flush=True)
        momentum = {"picks": [], "universe": 0, "passed": 0}
    try:
        valdiv = _f_vd.result(timeout=120)
    except Exception as _ve:
        # Still computing: the job keeps running in the background and caches its result for the next refresh
        print(f"[VALDIV] not ready this run: {_ve}", flush=True)
        valdiv = {"value": [], "dividend": []}
    finally:
        _mom_pool.shutdown(wait=False)
    mom_picks = momentum.get("picks", [])
    for i, p_ in enumerate(mom_picks, 1): p_["cid"] = f"M{i}"

    comment_items_txt = "\n".join(
        f"{d['id']}: {d['event']} | {d['facts']} (source: {d['source']})" for d in fact_drivers + [
            {"id": r["id"], "event": r["title"], "facts": r["facts"], "source": r["source"]} for r in fact_risks] + [
            {"id": r_["cid"], "event": f"{r_['country']} {r_['event']}", "facts": _result_summary(r_), "source": r_["source"]}
            for r_ in recent_results[:6]] + [
            {"id": p_["cid"], "event": f"{p_['symbol']} ({p_['name']}, {p_['sector']}) — momentum screen pick",
             "facts": "Selected by Fintiq's price-momentum screen. Needs a news catalyst sentence only if a headline mentions it.",
             "source": "Fintiq momentum screen (Yahoo Finance prices)"} for p_ in mom_picks])

    import json as _json

    # ── Load previous bulletin for rolling context ────────────────────
    prev_context = ""
    try:
        if os.path.exists(_BULLETIN_CACHE_FILE):
            with open(_BULLETIN_CACHE_FILE) as _pf:
                _prev = json.load(_pf)
            # Bulletins written by the old (pre hard-fact) code may contain wrong dates/data —
            # don't carry their text forward.
            if "recent_results" not in _prev:
                raise ValueError("old-format bulletin cache ignored")
            _prev_tc   = _prev.get("the_call", {})
            _prev_time = _prev.get("generated_at", "")[:16]
            _prev_head = _prev_tc.get("headline", "")
            _prev_bullets = "\n".join(
                f"  - {b}" for b in (_prev_tc.get("bullets") or [])[:7])
            _prev_drivers = "; ".join(
                d.get("event", "") for d in (_prev.get("drivers") or [])[:4] if d.get("event"))
            _prev_earn = "; ".join(
                f"{e.get('symbol','')} ({e.get('timing','')})" for e in (_prev.get("earnings_radar") or [])[:4] if e.get("symbol"))
            prev_context = (
                f"PREVIOUS BULLETIN CONTEXT (last generated: {_prev_time} UTC)\n"
                f"Last headline: {_prev_head}\n"
                f"Key bullets from last update:\n{_prev_bullets}\n"
                f"Today's drivers highlighted then: {_prev_drivers}\n"
                f"Earnings flagged in last update: {_prev_earn or 'none'}\n\n"
                f"CONTINUITY INSTRUCTION: This bulletin is an UPDATE, not a fresh start. "
                f"If earnings or events that were 'pending' in the last update have since been announced, "
                f"REPORT THE ACTUAL RESULT (beat/miss %, EPS vs estimate, stock reaction). "
                f"If ongoing stories have developed since the last update, note what changed. "
                f"If a story from the last update is now resolved, say so briefly. "
                f"Make each update feel like a continuous rolling brief — carry threads forward.\n\n"
            )
    except Exception:
        prev_context = ""

    prompt = (
        f"You are a market analyst writing the {session.upper()} MARKET BULLETIN for everyday retail investors — people who check markets before the trading day, during lunch, or after work. They want to know what is happening and what to do about it, in plain English.\n\n"
        f"TODAY IS {today_long}. Current time {now.strftime('%H:%M')} UTC.\n\n"
        f"HARD-FACT RULES (highest priority — they override every style rule below):\n"
        f"A. DATES: the ONLY correct dates for central-bank decisions and data releases are in the VERIFIED SCHEDULE below. Never move, infer or invent a date. Say 'today', 'tomorrow' or the exact date shown there. Never say 'next week' unless the schedule shows it more than 1 day away.\n"
        f"B. UNPUBLISHED DATA: anything dated today or later is NOT yet released unless a NEWS HEADLINE below explicitly reports the result. Never write that a release 'came in', 'confirmed', 'surprised', 'softer' or 'hotter', and never quote a CPI, jobs, PCE or GDP figure, unless that exact figure appears in a NEWS HEADLINE or in RECENTLY RELEASED RESULTS (those are verified — you MAY cite them, and should mention a major result from the last 2 days in The Call if relevant). A CPI release in month M covers month M-1 (e.g. the 10 Dec release is November CPI; December CPI is published in January).\n"
        f"C. NO FORECAST OF DECISIONS: do not say what a central bank 'is expected' to do unless a supplied headline says so, and if so attribute it ('according to CNBC').\n"
        f"D. LIVE WEB RESEARCH can contain older articles — use an item only if it is clearly about today.\n"
        f"E. If you are not sure a fact is in the data provided, leave it out.\n\n"
        f"YOUR JOB: Study the live data below. Identify the single most important thing happening in markets right now. Explain it so clearly that a busy person who reads the FT or Wall Street Journal — but is not a professional trader — instantly understands it and can decide how to act.\n\n"
        f"WRITING RULES — FOLLOW THESE EXACTLY OR THE BULLETIN FAILS:\n\n"
        f"1. PLAIN ENGLISH ONLY. Write as if explaining to a smart friend who reads the financial news but is not a finance professional.\n\n"
        f"2. BANNED WORDS AND PHRASES — do NOT use any of these (they confuse retail investors and make the bulletin worthless):\n"
        f"   'risk-off', 'risk-on', 'regime shift', 'regime change', 'defensive rotation', 'institutional repositioning', 'fractured session', 'fractured risk-on', 'contango', 'backwardation', 'softer open', 'cross-asset dynamics', 'bid/offer', 'rate differential', 'policy divergence', 'reflationary', 'stagflationary', 'equity risk premium', 'duration risk', 'convexity', 'macro headwinds', 'macro tailwinds', 'repricing risk', 'dangerous internal split', 'confirming overnight pressure', 'repositioning', 'technical setup', 'risk appetite'.\n"
        f"   Instead use plain words: say 'investors are cautious and selling stocks' instead of 'risk-off rotation'; say 'borrowing costs are rising' instead of 'rate differential widening'; say 'markets fell at the open' instead of 'softer open'.\n\n"
        f"3. EXPLAIN JARGON IN BRACKETS. If you must use a technical term, immediately explain it in plain brackets the FIRST time you use it. Examples:\n"
        f"   Write: 'VIX (the market fear gauge — higher means more worry)' not just 'VIX'.\n"
        f"   Write: 'HYG (an ETF tracking junk bonds — when it falls, it means investors are nervous about lending to risky companies)' not just 'HYG'.\n"
        f"   Write: 'yield curve (the gap between short and long-term government bond rates — when it inverts, recessions often follow)' not just 'yield curve'.\n"
        f"   Write: '25 basis points (0.25%)' not just '25bps'.\n\n"
        f"4. THE CALL HEADLINE: Write like a newspaper front page. Punchy, clear, one real data point.\n"
        "   GOOD examples: 'Tech stocks slide 1.5% as strong jobs data kills hopes for a rate cut' | 'S&P 500 at " + str(spx.get('price','n/a')) + " — earnings season off to a strong start but AI spending worries cap the rally' | 'Gold hits $" + str(gold.get('price','n/a')) + " as the dollar weakens and the Fed signals patience'\n"
        f"   BAD examples (never write like this): 'A fractured risk-on session with dangerous internal split confirms overnight pressure' | 'Defensive rotation with institutional repositioning into quality' | 'Regime shift from transition to risk-off confirmed by VIX contango'\n\n"
        f"5. SPECIFIC NUMBERS. Always cite exact figures from the data below. Never make vague statements.\n\n"
        f"6. EXPLAIN THE 'SO WHAT'. For every signal, tell the investor what it means for their money — not just what the signal is.\n\n"
        f"⚠ CRITICAL — PRICE ACCURACY: The LIVE MARKET DATA below is fetched in real time and is the ONLY source of correct prices. The S&P 500 today is {spx.get('price','n/a')}. NEVER substitute any price from your training data — your knowledge of historical S&P levels (e.g. 5,500 or any pre-2026 level) is WRONG for today. Use ONLY the numbers in the section below.\n\n"
        f"{prev_context}"
        f"LIVE MARKET DATA (reference specific figures throughout):\n{mkt}\n"
        f"SECTOR PERFORMANCE:\n{sector_txt}\n\n"
        f"ASIA / EUROPE OVERNIGHT:\n{region_txt}\n\n"
        f"NEWS HEADLINES:\n{news_txt}\n\n"
        f"RECENTLY RELEASED RESULTS (verified actuals from official sources, last {_RESULTS_LOOKBACK_DAYS} days):\n{results_txt}\n\n"
        f"ECONOMIC CALENDAR:\n{econ_txt}\n\n"
        f"TODAY'S EARNINGS:\n{earnings_txt}\n\n"
        f"LIVE WEB RESEARCH (cite specific events, data points, and analyst views from here):\n{web_context}\n\n"
        "Respond ONLY with valid JSON. No markdown fences, no text outside the JSON object. "
        "NEVER use double-quote characters inside string values — use single quotes or dashes instead. "
        "No newline characters inside string values.\n\n"
        '{{"the_call":{{"headline":"One punchy newspaper-style sentence naming the most important market move right now — include one real data point (index level, % move, or price). No jargon.",'
        '"bullets":["Market direction: plain-English summary of where stocks are heading today and the single biggest reason why",'
        '"Futures: exact S&P 500 and Nasdaq futures level and % change",'
        '"Fear gauge: what the VIX (market fear gauge) is reading today and what it means for investors",'
        '"Bond yields: what 10-year government bond yields are doing and whether that is good or bad for stocks right now",'
        '"Key event today: the single most important earnings report, economic data, or news event happening today",'
        '"Sectors: which sector is leading and which is lagging today and the plain-English reason why",'
        '"Level to watch: one specific S&P 500 price level investors should watch today — state whether it is support (floor) or resistance (ceiling)"]}},'
        '"commentary":{{"D1":"ONE short plain-English sentence (max 30 words) of market context for that item. Use only the facts given for it. No numbers or dates that are not in the item.","R1":"..."}},'
        '"macro_pulse":"6-8 sentences in plain English. Start by stating clearly whether markets are broadly rising or falling today and the single biggest reason. Explain what is moving bond yields, the dollar, and gold and why each matters to stock investors. Use specific data points from the live data and web research — avoid vague generalisations. End by naming the biggest risk investors face right now and what would need to happen for it to go away.",'
        '"equity_flow":"6-8 sentences in plain English. Name which sectors are rising and falling today with specific ETF percentage figures. Explain in everyday language why money is moving this way — which earnings, news events, or economic data are driving it. Name 1-2 specific stocks that are making headlines and explain what they did and why it matters.",'
        '"overnight_wires":"3-4 sentences in plain English. What happened in Asian and European markets last night, with specific index levels. Explain what this tells us about how US markets are likely to open today.",'
        '"verified":true}}\n\n'
        f"COMMENTARY ITEMS — the 'commentary' object must contain one key per ID below (D1.., R1.., J1.., M1..). The items themselves are already fixed and sourced; you only write the one-sentence commentary.\n"
        f"For M items (momentum screen picks): the screen already chose the stock from price data. Write the catalyst sentence ONLY if a NEWS HEADLINE or LIVE WEB RESEARCH item above mentions that company; otherwise write exactly: No fresh headline catalyst today. Never state any number, price or percentage for M items.\n{comment_items_txt}\n"
    )

    if not ANTHROPIC_API_KEY: raise RuntimeError("ANTHROPIC_API_KEY not set")
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    for attempt in range(3):
        try:
            resp = client.messages.create(model="claude-sonnet-4-6", max_tokens=6000,
                                          messages=[{"role":"user","content":prompt}])
            raw = next(b.text for b in resp.content if hasattr(b,'text')).strip()
            if raw.startswith("```"):
                lines = raw.split("\n"); raw = "\n".join(lines[1:])
                if raw.rstrip().endswith("```"): raw = raw.rstrip()[:-3].rstrip()
            j_start = raw.find('{')
            if j_start >= 0:
                depth=0; in_str=False; esc=False; j_end=j_start
                for ci,ch in enumerate(raw[j_start:], start=j_start):
                    if esc: esc=False; continue
                    if ch=='\\' and in_str: esc=True; continue
                    if ch=='"': in_str=not in_str
                    elif not in_str:
                        if ch=='{': depth+=1
                        elif ch=='}':
                            depth-=1
                            if depth==0: j_end=ci+1; break
                raw = raw[j_start:j_end]
            parsed = json.loads(raw)
            # ── Merge AI one-line commentary into the hard-sourced drivers / risk radar ──
            _cm = parsed.pop("commentary", {}) or {}
            for d_ in fact_drivers:
                d_["context"] = d_.pop("facts", "")
                d_["impact"]  = str(_cm.get(d_["id"], "") or "")
            for r_ in fact_risks:
                r_["detail"]     = r_.pop("facts", "")
                r_["commentary"] = str(_cm.get(r_["id"], "") or "")
            for r_ in recent_results:
                r_["commentary"] = str(_cm.get(r_.get("cid", ""), "") or "")
            parsed["trade_ideas"] = [{
                "setup": p_["symbol"], "type": "stock", "name": p_["name"], "sector": p_["sector"],
                "thesis": _momentum_reason(p_),
                "summary": f"12m {p_['r12_pct']:+.0f}% · RS {p_['rs_pct']:.0f}th pct",
                "catalyst": str(_cm.get(p_["cid"], "") or ""),
                "metrics": {k: p_[k] for k in ("r12_pct", "r6_pct", "r1m_pct", "excess_pct", "off_high_pct",
                                                  "vol_pct", "rs_pct", "benchmark", "rank")},
                "source": "Fintiq momentum screen · Yahoo Finance daily prices",
            } for p_ in mom_picks]
            parsed["value_ideas"]    = valdiv.get("value", [])
            parsed["dividend_ideas"] = valdiv.get("dividend", [])
            parsed["momentum_meta"] = {"universe": momentum.get("universe", 0), "passed": momentum.get("passed", 0),
                                       "computed_at": momentum.get("computed_at", "")}
            parsed["drivers"]        = fact_drivers
            parsed["risk_radar"]     = fact_risks
            parsed["recent_results"] = recent_results
            parsed.update({
                "fallback": False,
                "timestamp": now.strftime("%H:%M GMT"),
                "session": session,
                "generated_at": now.isoformat(),
                "web_enhanced": bool(TAVILY_API_KEY),
                # New computed sections (non-AI)
                "sentiment": sentiment,
                "event_radar": [e for e in econ if (datetime.strptime(e["date"],"%Y-%m-%d").date()-datetime.now().date()).days<=7],
                "macro_calendar": _enrich_econ_events(list(econ)),
                "geo_news": geo_news,
                "business_news": corp_news,
                "global_monitors": global_monitors,
                "mag7": mag7_data,
                "earnings_radar": earnings_list[:12],
                "market_prices": {
                    "spx":   bd.get("^GSPC",{}),  "dji":  bd.get("^DJI",{}),
                    "nqf":   bd.get("NQ=F",{}),   "ym":   bd.get("YM=F",{}),
                    "rut":   bd.get("^RUT",{}),   "vix":  bd.get("^VIX",{}),
                    "vix9d": bd.get("^VIX9D",{}), "vix3m":bd.get("^VIX3M",{}),
                    "tnx":   bd.get("^TNX",{}),   "hyg":  bd.get("HYG",{}),
                    "lqd":   bd.get("LQD",{}),    "gold": bd.get("GC=F",{}),
                    "brent": bd.get("BZ=F",{}),   "wti":  bd.get("CL=F",{}),
                    "dxy":   bd.get("DX-Y.NYB",{}),"gbp": bd.get("GBPUSD=X",{}),
                    "eur":   bd.get("EURUSD=X",{}), "jpy": bd.get("USDJPY=X",{}),
                    "ftse":  bd.get("^FTSE",{}),  "dax":  bd.get("^GDAXI",{}),
                    "n225":  bd.get("^N225",{}),  "hsi":  bd.get("^HSI",{}),
                },
                "sectors_data": {sym: sectors.get(sym) for sym, _ in _SECTOR_ETFS},
                "yield_2y": yield_2y,
            })
            return parsed
        except anthropic.APIStatusError as e:
            if e.status_code==529 and attempt<2: time.sleep(5*(attempt+1)); continue
            raise
        except Exception: raise
    raise RuntimeError("Failed to generate bulletin after 3 attempts")

# ── Market movers (S&P 500 + FTSE 100) ─────────────────────────────────────────
_movers_cache: dict = {"movers": [], "at": 0.0, "n": 0}
_MOVERS_TTL = 5 * 60
_movers_lock = threading.Lock()

def _compute_movers() -> tuple:
    """% change = latest price vs previous close, from one batched Yahoo download (delayed ~15 min).
    Gainers: 5 largest positive moves. Losers: 5 largest negative moves. Zero/flat never shown."""
    syms = list(dict.fromkeys(_INDEX_TICKERS["sp500"] + _INDEX_TICKERS["ftse100"]))
    df = yf.download(syms, period="5d", interval="1d", auto_adjust=False,
                     group_by="column", progress=False, threads=True)
    close = df["Close"]
    rows = []
    for sym in close.columns:
        s = close[sym].dropna()
        if len(s) < 2: continue
        last, prev = float(s.iloc[-1]), float(s.iloc[-2])
        if prev <= 0: continue
        rows.append({"ticker": sym, "name": _MOVER_NAMES_ALL.get(sym, sym.replace(".L", "")),
                     "flag": "🇬🇧" if sym.endswith(".L") else "🇺🇸",
                     "chg_pct": round((last / prev - 1) * 100, 2), "price": round(last, 2)})
    rows.sort(key=lambda x: x["chg_pct"], reverse=True)
    gainers = [dict(m, move=f"+{m['chg_pct']:.2f}%") for m in rows if m["chg_pct"] > 0][:5]
    losers  = [dict(m, move=f"{m['chg_pct']:.2f}%") for m in reversed(rows) if m["chg_pct"] < 0][:5]
    return gainers + losers, len(rows)

_MOVER_NAMES_ALL = {
    "AAPL":"Apple","MSFT":"Microsoft","NVDA":"Nvidia","AMZN":"Amazon","META":"Meta","GOOGL":"Alphabet",
    "TSLA":"Tesla","JPM":"JPMorgan","V":"Visa","UNH":"UnitedHealth","XOM":"ExxonMobil","MA":"Mastercard",
    "SHEL.L":"Shell","AZN.L":"AstraZeneca","HSBA.L":"HSBC","ULVR.L":"Unilever","BP.L":"BP",
    "RIO.L":"Rio Tinto","GSK.L":"GSK","BARC.L":"Barclays","LLOY.L":"Lloyds","NG.L":"National Grid",
    "GLEN.L":"Glencore","AV.L":"Aviva","NWG.L":"NatWest","BA.L":"BAE Systems","RR.L":"Rolls-Royce",
    "BATS.L":"BAT","VOD.L":"Vodafone","REL.L":"RELX","EXPN.L":"Experian","SSE.L":"SSE",
}

def _get_movers() -> list:
    """Cached 5 min. If no cache yet, compute synchronously; otherwise serve cache and refresh in background."""
    age = time.time() - _movers_cache["at"]
    def _refresh():
        if not _movers_lock.acquire(blocking=False): return
        try:
            m, n = _compute_movers()
            if m: _movers_cache.update({"movers": m, "at": time.time(), "n": n})
        except Exception as e:
            print(f"[MOVERS ERROR] {e}")
        finally:
            _movers_lock.release()
    if not _movers_cache["movers"]:
        _refresh()
    elif age > _MOVERS_TTL:
        threading.Thread(target=_refresh, daemon=True).start()
    return _movers_cache["movers"]

# ── Market data ────────────────────────────────────────────────────────────────
def _build_market_data() -> dict:
    fomc_days, fomc_date = _get_next_fomc()

    # yfinance quick fetches
    vix   = _yf_quick("^VIX");   tnx = _yf_quick("^TNX")
    dxy   = _yf_quick("DX-Y.NYB"); brent = _yf_quick("BZ=F"); gold = _yf_quick("GC=F")

    # FRED economic data (parallel) — returns (value, history_list)
    cpi = nfp = spread = None
    cpi_hist = nfp_hist = spread_hist = []
    try:
        with ThreadPoolExecutor(max_workers=3) as ex:
            f_cpi    = ex.submit(_fetch_cpi_yoy)
            f_nfp    = ex.submit(_fetch_nfp_mom)
            f_spread = ex.submit(_fetch_yield_spread)
            cpi, cpi_hist       = f_cpi.result(timeout=12)
            nfp, nfp_hist       = f_nfp.result(timeout=12)
            spread, spread_hist = f_spread.result(timeout=12)
    except: pass

    # Sector ETF performance + sparklines (parallel)
    sectors = []
    try:
        with ThreadPoolExecutor(max_workers=10) as ex:
            hist_futs = {ex.submit(_fetch_market_history, sym): (sym, name) for sym, name in _SECTOR_ETFS}
            prices = {sym: _yf_quick(sym) for sym, _ in _SECTOR_ETFS}
            for fut in hist_futs:
                sym, name = hist_futs[fut]
                try: hist = fut.result(timeout=15)
                except: hist = []
                p = prices.get(sym, {})
                sectors.append({"symbol": sym, "name": name, "chg_pct": p.get("chg_pct"), "history": hist})
    except: pass

    # Live market movers — top 5 gainers + top 5 losers across US+UK
    movers = _get_movers()
    _MOVER_UNIVERSE_OLD = [
        "AAPL","MSFT","NVDA","AMZN","META","GOOGL","TSLA","JPM","V","UNH",
        "XOM","MA","COST","HD","NFLX","AMD","AVGO","BAC","WMT","CRM",
        "ABBV","LLY","MRK","QCOM","GE","INTC","MS","GS","AMGN","ADBE",
        "SHEL.L","AZN.L","HSBA.L","ULVR.L","BP.L","RIO.L","GSK.L","BARC.L",
        "LLOY.L","NG.L","GLEN.L","AV.L","NWG.L","BA.L","RR.L","BATS.L",
        "VOD.L","REL.L","EXPN.L","SSE.L",
    ]
    _MOVER_NAMES = {
        "AAPL":"Apple","MSFT":"Microsoft","NVDA":"Nvidia","AMZN":"Amazon",
        "META":"Meta","GOOGL":"Alphabet","TSLA":"Tesla","JPM":"JPMorgan",
        "V":"Visa","UNH":"UnitedHealth","XOM":"ExxonMobil","MA":"Mastercard",
        "COST":"Costco","HD":"Home Depot","NFLX":"Netflix","AMD":"AMD",
        "AVGO":"Broadcom","BAC":"Bank of America","WMT":"Walmart","CRM":"Salesforce",
        "ABBV":"AbbVie","LLY":"Eli Lilly","MRK":"Merck","QCOM":"Qualcomm",
        "GE":"GE Aerospace","INTC":"Intel","MS":"Morgan Stanley","GS":"Goldman Sachs",
        "AMGN":"Amgen","ADBE":"Adobe",
        "SHEL.L":"Shell","AZN.L":"AstraZeneca","HSBA.L":"HSBC","ULVR.L":"Unilever",
        "BP.L":"BP","RIO.L":"Rio Tinto","GSK.L":"GSK","BARC.L":"Barclays",
        "LLOY.L":"Lloyds","NG.L":"National Grid","GLEN.L":"Glencore","AV.L":"Aviva",
        "NWG.L":"NatWest","BA.L":"BAE Systems","RR.L":"Rolls-Royce","BATS.L":"BAT",
        "VOD.L":"Vodafone","REL.L":"RELX","EXPN.L":"Experian","SSE.L":"SSE",
    }
    # (movers now computed by _get_movers: S&P 500 + FTSE 100, genuine gainers/losers only)

    # Major markets prices + sparklines (parallel)
    markets = []
    try:
        with ThreadPoolExecutor(max_workers=8) as ex:
            hist_futures = {ex.submit(_fetch_market_history, sym): (sym,lbl,flag)
                           for sym,lbl,flag in _MAJOR_MARKET_TICKERS}
            prices = {sym: _yf_quick(sym) for sym,_,_ in _MAJOR_MARKET_TICKERS}
            for fut in hist_futures:
                sym,lbl,flag = hist_futures[fut]
                try: hist = fut.result(timeout=20)
                except: hist = []
                p = prices.get(sym,{})
                markets.append({"symbol":sym,"label":lbl,"flag":flag,
                                 "price":p.get("price"),"chg_pct":p.get("chg_pct"),"history":hist})
    except: pass

    tnx_hist = _fetch_market_history("^TNX")
    vix_hist = _fetch_market_history("^VIX")
    dxy_hist = _fetch_market_history("DX-Y.NYB")
    brent_hist = _fetch_market_history("BZ=F")
    gold_hist  = _fetch_market_history("GC=F")

    return {
        "macro_indicators": {
            "fomc_days": fomc_days, "fomc_date": fomc_date,
            "treasury_10y": tnx.get("price"), "treasury_10y_history": tnx_hist,
            "yield_curve_spread": spread, "yield_curve_history": spread_hist,
            "cpi_yoy": cpi, "cpi_history": cpi_hist,
            "nfp_mom": nfp, "nfp_history": nfp_hist,
            "vix": vix.get("price"), "vix_history": vix_hist,
            "dxy": dxy.get("price"), "dxy_history": dxy_hist,
            "brent": brent.get("price"), "brent_history": brent_hist,
            "gold": gold.get("price"), "gold_history": gold_hist,
        },
        "major_markets": markets,
        "sectors": sectors,
        "movers": movers,
        "movers_universe": f"S&P 500 + FTSE 100 ({_movers_cache.get('n', 0)} stocks with data)",
        "prices_as_of": datetime.now().isoformat(),
        "generated_at": datetime.now().isoformat(),
    }

# ── Earnings tracker ───────────────────────────────────────────────────────────
def _fetch_single_earnings(symbol: str) -> Optional[dict]:
    """Fetch earnings history via yfinance (FMP v3 deprecated Aug 2025)."""
    try:
        t = yf.Ticker(symbol)
        df = t.earnings_dates  # DataFrame: EPS Estimate, Reported EPS, Surprise(%)
        if df is None or df.empty:
            return None
        quarters = []
        estimates = []
        cutoff = "2023-01"  # Skip data older than 2023 — avoids stale/wrong historical rows
        for idx, row in df.iterrows():
            date_str      = str(idx)[:7]   # YYYY-MM  — for cutoff check & quarter labels
            full_date_str = str(idx)[:10]  # YYYY-MM-DD — for precise next-report dates
            if date_str < cutoff:
                continue
            actual = _safe(row.get("Reported EPS"))
            est    = _safe(row.get("EPS Estimate"))
            surp   = _safe(row.get("Surprise(%)"))
            if actual is not None:
                beat_pct = round(surp, 1) if surp is not None else (
                    round((actual - est) / abs(est) * 100, 1) if est and est != 0 else None
                )
                quarters.append({"date": date_str, "actual": actual, "estimate": est, "beat_pct": beat_pct})
            elif est is not None:
                estimates.append({"date": full_date_str, "eps_est": est})
            if len(quarters) >= 4 and len(estimates) >= 2:
                break
        if not quarters and not estimates:
            return None
        # UK / European companies often report semi-annually — keep them even with no quarterly history
        # next_date: the nearest upcoming earnings date (first estimate date if available)
        next_date = estimates[0]["date"] if estimates else None
        try:
            name = t.info.get("shortName") or t.info.get("longName") or ""
        except:
            name = ""
        return {"symbol": symbol, "name": name, "quarters": quarters[:4], "estimates": estimates[:2], "next_date": next_date}
    except:
        return None

def _fetch_index_earnings(index: str) -> list:
    tickers = _INDEX_TICKERS.get(index, [])
    results = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = {ex.submit(_fetch_single_earnings, sym): sym for sym in tickers}
        for fut in futures:
            try:
                r = fut.result(timeout=25)
                if r: results.append(r)
            except: pass
    # Deduplicate by symbol (ticker list may have duplicates)
    seen_syms: set = set()
    deduped = []
    for r in results:
        if r["symbol"] not in seen_syms:
            seen_syms.add(r["symbol"]); deduped.append(r)
    results = deduped
    # Filter out delisted/acquired companies whose next earnings date is >90 days in the past
    # (e.g. ANSS acquired by Synopsys Jan 2025 — still in some index lists but no longer reports)
    from datetime import date as _dt_date
    cutoff_past = (_dt_date.today() - timedelta(days=90)).isoformat()
    results = [r for r in results if (r.get("next_date") or "9999-99") >= cutoff_past]
    # Sort by nearest upcoming earnings date — companies reporting soonest appear first
    results.sort(key=lambda r: r.get("next_date") or "9999-99")
    return results

_DATA_DIR            = "/data" if os.path.isdir("/data") else "/tmp"
_BULLETIN_CACHE_FILE = f"{_DATA_DIR}/fintiq_bulletin_cache.json"
_EARNINGS_CACHE_DIR  = f"{_DATA_DIR}/fintiq_earnings"

def _save_earnings_to_disk(index: str, data: list):
    try:
        import os; os.makedirs(_EARNINGS_CACHE_DIR, exist_ok=True)
        with open(f"{_EARNINGS_CACHE_DIR}/{index}.json", "w") as f:
            json.dump({"data": data, "_saved_at": time.time()}, f)
    except Exception: pass

def _load_earnings_from_disk(index: str):
    try:
        with open(f"{_EARNINGS_CACHE_DIR}/{index}.json") as f:
            d = json.load(f)
        saved_at = d.get("_saved_at", 0)
        if time.time() - saved_at < _EARNINGS_TTL:
            data = d["data"]
            # Dedup on load in case cache was built with old code that had duplicate tickers
            seen: set = set()
            data = [r for r in data if r.get("symbol") not in seen and not seen.add(r.get("symbol",""))]
            return data, saved_at
    except Exception: pass
    return None, 0

def _bg_refresh_earnings(index: str):
    global _earnings_cache, _earnings_cached_at, _earnings_refreshing
    if _earnings_refreshing.get(index): return
    _earnings_refreshing[index] = True
    try:
        data = _fetch_index_earnings(index)
        if data:
            _earnings_cache[index] = data
            _earnings_cached_at[index] = time.time()
            _save_earnings_to_disk(index, data)
    except Exception: pass
    finally:
        _earnings_refreshing[index] = False

def _save_bulletin_to_disk(data: dict):
    """Persist bulletin to /tmp so it survives within the same Railway container."""
    try:
        with open(_BULLETIN_CACHE_FILE, "w") as f:
            json.dump({**data, "_saved_at": time.time()}, f)
    except Exception: pass

def _load_bulletin_from_disk() -> dict | None:
    """Load bulletin from /tmp cache on startup (survives container reruns)."""
    try:
        with open(_BULLETIN_CACHE_FILE) as f:
            d = json.load(f)
        saved_at = d.pop("_saved_at", 0)
        age = time.time() - saved_at
        if age < _BULLETIN_TTL:
            return d, saved_at
    except Exception: pass
    return None, 0

# ── Routes ─────────────────────────────────────────────────────────────────────
@app.get("/health")
def health():
    return {"status":"ok","service":"fintiq-api","time":datetime.now().isoformat(),"web_search":bool(TAVILY_API_KEY)}

# ── Rate Pivot Desk (free tool: rate-pivot-desk.html) ─────────────────────────
# Engine/data layer lives in rate_pivot.py. 10-min cache, track record 24h.
import rate_pivot as _rate_pivot

def _rp_release_events():
    """Next CPI + NFP dates from the verified FRED calendar used by the bulletin."""
    return [e for e in _fetch_econ_calendar_v2()
            if e.get("country") == "US" and e.get("event") in ("CPI Inflation", "Non-Farm Payrolls")]

@app.get("/rate-pivot")
def get_rate_pivot():
    return _rate_pivot.get_payload(_FOMC_DATES, _rp_release_events)

# ── Strategy Lab (research for the Deep Dive Technical revamp) ─────────────────
# Universe backtest of fixed-rule strategies; runs in a background thread (~15-30 min).
import strategy_lab as _strategy_lab

@app.get("/strategy-lab/run")
def strategy_lab_run(token: str = ""):
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")
    return _strategy_lab.start_job(_INDEX_TICKERS["sp500"], _INDEX_TICKERS["ftse100"])

@app.get("/strategy-lab/status")
def strategy_lab_status():
    return _strategy_lab.status()

@app.get("/strategy-lab/results")
def strategy_lab_results():
    return _strategy_lab.results()

# ── Strategy Lab round 2 (Phase B): Momentum Leader, Trend Guard, Dip in a Leader,
#    Fintiq Quality Momentum (EDGAR point-in-time). ~20-40 min in a background thread.
import strategy_lab2 as _strategy_lab2

@app.get("/strategy-lab2/run")
def strategy_lab2_run(token: str = ""):
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")
    us = list(dict.fromkeys(_SP500_TICKERS))
    uk = list(dict.fromkeys(_INDEX_TICKERS["ftse100"]))
    return _strategy_lab2.start_job(us, uk)

@app.get("/strategy-lab2/status")
def strategy_lab2_status():
    return _strategy_lab2.status()

@app.get("/strategy-lab2/results")
def strategy_lab2_results():
    return _strategy_lab2.results()

@app.get("/strategy-lab2/robust")
def strategy_lab2_robust(token: str = ""):
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")
    return _strategy_lab2.start_robust(list(dict.fromkeys(_SP500_TICKERS)))

@app.get("/strategy-lab2/robust-results")
def strategy_lab2_robust_results():
    return _strategy_lab2.robust_results()

# ── Strategy Playbook daily build (cron-job.org: once a day after the US close) ──
import playbook as _playbook

@app.get("/playbook/refresh")
def playbook_refresh(token: str = "", force: int = 0):
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")
    return _playbook.start_build(list(dict.fromkeys(_SP500_TICKERS)), list(dict.fromkeys(_INDEX_TICKERS["ftse100"])),
                                 force_fund=bool(force))

@app.get("/playbook/status")
def playbook_status():
    return _playbook.status()

# ── Financial Information engine (filings_engine.py) — Phase 1: facts as filed, from SEC ──
import filings_engine as _fe

@app.get("/financials/ingest/{ticker}")
def financials_ingest(ticker: str, token: str = ""):
    """Download a company's SEC filings list + every tagged fact into /data/filings.db (background).
    ticker = a US ticker, or 'pilot' for the 15 pilot companies."""
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")
    tickers = _fe.PILOT if ticker.lower() == "pilot" else [ticker]
    return _fe.start_ingest(tickers)

@app.get("/financials/status")
def financials_status():
    return _fe.status()

import fin_statements as _fs
import threading as _fs_threading
_fs_sem = _fs_threading.BoundedSemaphore(2)      # at most 2 statement builds at once (memory/CPU)
_fs_cache: dict = {}
_FS_TTL = 6 * 3600


def _fs_cached_build(ticker: str, period: str = "annual"):
    """Statements are rebuilt only when the company's stored data changed or after 6 hours."""
    import time as _t
    T = ticker.upper().strip()
    CK = T if period == "annual" else T + "|q"
    try:
        con = _fe._db()
        stamp = con.execute("SELECT IFNULL(last_ingested_at,'') FROM companies WHERE ticker=?", (T,)).fetchone()
        face = con.execute("SELECT IFNULL(MAX(done_at),'') FROM face_done WHERE ticker=?", (T,)).fetchone() \
            if con.execute("SELECT name FROM sqlite_master WHERE name='face_done'").fetchone() else None
        con.close()
        key = (stamp[0] if stamp else "", face[0] if face else "")
    except Exception:
        key = ("", "")
    hit = _fs_cache.get(CK)
    if hit and hit[1] == key and _t.time() - hit[0] < _FS_TTL:
        return hit[2]
    with _fs_sem:
        if period == "annual":
            out = _fs.build(T)
        else:
            import quarterly as _q
            out = _q.build_quarterly(T)
    if not out.get("error"):
        _fs_cache[CK] = (_t.time(), key, out)
    return out

@app.get("/financials/statements/{ticker}")
def financials_statements(ticker: str, format: str = "json", period: str = "annual"):
    """Standard statements built by code from SEC facts, with sources and audit checks.
    period=annual (5 years, with valuation view) | quarterly (8 quarters). format=html = internal check page."""
    if period == "quarterly":
        out = _fs_cached_build(ticker, "quarterly")
        if format == "html":
            from fastapi.responses import HTMLResponse as _HR
            return _HR(_fs.render_html(out))
        return out
    out = _fs_cached_build(ticker)
    if format == "html":
        from fastapi.responses import HTMLResponse as _HR
        return _HR(_fs.render_html(out))
    return out

import xbrl_face as _xf

@app.get("/financials/face/{ticker}")
def financials_face(ticker: str, token: str = "", force: int = 0):
    """Read each annual filing's own face statements (instance + presentation + labels) in the
    background, so company-specific items can be itemised. ticker or 'pilot'."""
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")
    return _xf.start(_fe.PILOT if ticker.lower() == "pilot" else [ticker], force=bool(force))

@app.get("/financials/face-status")
def financials_face_status():
    return _xf.status()

def _fin_copilot_ctx(ticker: str, period: str = "annual") -> str:
    """Compact text of the audited statements for the Copilot: millions, newest period first."""
    out = _fs_cached_build(ticker, "quarterly" if period == "quarterly" else "annual")
    if out.get("error"):
        return f"Financial statements unavailable: {out['error']}"
    per = out["periods"]
    L = [f"{out.get('name')} ({out['ticker']}) — {'quarterly' if period == 'quarterly' else 'annual'} statements, "
         f"{out['currency']} millions (EPS in units, shares in millions). Source: SEC filings, built by code.",
         "Periods: " + " | ".join(f"{p['label']} ({p['ended']})" for p in per)]

    def fmt(v, unit):
        if v is None:
            return "—"
        if unit == "ratio":
            return f"{v * 100:.1f}%"
        if unit == "per_share":
            return f"{v:.2f}"
        return f"{v / 1e6:,.0f}"
    for st in out["statements"].values():
        L.append(f"\n[{st['name']}]")
        for r in st["lines"]:
            vs = [(r["values"].get(p["end"]) or {}) for p in per]
            if all(c.get("value") in (None, 0) for c in vs):
                continue
            tag = " (derived)" if any((c.get("source") or {}).get("derived") for c in vs) else ""
            L.append(f"{r['label']}{tag}: " + " | ".join(fmt(c.get("value"), r.get("unit")) for c in vs))
            for it in (r.get("items") or [])[:12] if r.get("show_items") else []:
                L.append(f"  · {it['label']}: " + " | ".join(fmt(it['values'].get(p['end']), None) for p in per))
    s = out.get("summary", {})
    L.append(f"\n[Checks] passed {s.get('pass', 0)}, amber {s.get('amber', 0)}, red {s.get('red', 0)}, n/a {s.get('n/a', 0)}")
    for c in out.get("checks", []):
        if c.get("status") in ("amber", "red"):
            L.append(f"{c['status'].upper()} {c['id']} {c['name']} {c.get('period', '')}: {str(c.get('detail', ''))[:140]}")
    return "\n".join(L)[:12000]


# ── On-demand preparation for Deep Dive: a visitor opens Financial Information for a company we have
# not read yet → read its SEC filings (facts, then each 10-K's face statements) in one background
# queue, one company at a time. Existing companies are refreshed in the background after 3 days.
_PREP = {"queue": [], "current": None, "stage": "", "errors": {}, "running": False, "done": set()}
_PREP_LOCK = _fs_threading.Lock()
_PREP_HITS: dict = {}
_PREP_REFRESH_DAYS = 3


def _prep_worker():
    while True:
        with _PREP_LOCK:
            if not _PREP["queue"]:
                _PREP.update(running=False, current=None, stage="")
                return
            t = _PREP["queue"].pop(0)
            _PREP.update(current=t, stage="Reading SEC filings")
        try:
            _fe.ingest(t)
            with _PREP_LOCK:
                _PREP["stage"] = "Reading each annual report's statements"
            _xf.run_ticker(t)
            _fs_cache.pop(t, None); _fs_cache.pop(t + "|q", None)
            with _PREP_LOCK:
                _PREP["done"].add(t)
        except Exception as e:
            print(f"[PREP] {t}: {e}", flush=True)
            with _PREP_LOCK:
                _PREP["errors"][t] = str(e)[:200]


def _prep_queue(T):
    with _PREP_LOCK:
        if T != _PREP["current"] and T not in _PREP["queue"]:
            _PREP["queue"].append(T)
        _PREP["errors"].pop(T, None)
        if not _PREP["running"]:
            _PREP["running"] = True
            _fs_threading.Thread(target=_prep_worker, daemon=True).start()


@app.get("/financials/prepare/{ticker}")
def financials_prepare(ticker: str, request: Request):
    """Deep Dive calls this first. → ready | processing (poll again) | unsupported | error."""
    import time as _t
    T = (ticker or "").upper().strip()[:12]
    if not T or any(c in T for c in "^=/ ") or (
            "." in T and T.split(".")[-1] in ("L", "PA", "DE", "AS", "SW", "TO", "HK", "T", "MI", "MC", "AX")):
        return {"ticker": T, "status": "unsupported",
                "message": "Financial Information covers US-listed companies (SEC filers) for now. UK filings are coming."}
    with _PREP_LOCK:
        if T in _PREP["errors"]:
            return {"ticker": T, "status": "error", "message": _PREP["errors"][T]}
        if T == _PREP["current"] or T in _PREP["queue"]:
            pos = 0 if T == _PREP["current"] else _PREP["queue"].index(T) + 1
            return {"ticker": T, "status": "processing", "stage": _PREP["stage"] if pos == 0 else "Waiting in queue",
                    "position": pos}
    try:
        con = _fe._db()
        row = con.execute("SELECT last_ingested_at FROM companies WHERE ticker=?", (T,)).fetchone()
        face = con.execute("SELECT COUNT(*) FROM face_done WHERE ticker=? AND status='ok'", (T,)).fetchone() \
            if con.execute("SELECT name FROM sqlite_master WHERE name='face_done'").fetchone() else (0,)
        con.close()
    except Exception:
        _fe.init_db(); row, face = None, (0,)
    if row and row[0] and (face[0] or T in _PREP["done"]):
        try:
            from datetime import datetime as _dt, timezone as _tz
            age = (_dt.now(_tz.utc) - _dt.fromisoformat(row[0].replace("Z", "+00:00"))).days
        except Exception:
            age = 0
        if age >= _PREP_REFRESH_DAYS:
            _prep_queue(T)          # serve what we have; refresh quietly for next time
        return {"ticker": T, "status": "ready", "last_read": row[0]}
    # new company: light rate limit per visitor IP (10 new companies / hour)
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    hits = [h for h in _PREP_HITS.get(ip, []) if _t.time() - h < 3600]
    if len(hits) >= 10:
        return {"ticker": T, "status": "error", "message": "Too many new companies requested — please try again in an hour."}
    try:
        if not _fe.lookup_cik(T):
            return {"ticker": T, "status": "unsupported",
                    "message": f"{T} is not in the SEC's list of filers, so there are no US filings to read."}
    except Exception:
        pass
    _PREP_HITS[ip] = hits + [_t.time()]
    _prep_queue(T)
    return {"ticker": T, "status": "processing", "stage": "Starting", "position": 0}

@app.get("/financials/raw/{ticker}")
def financials_raw(ticker: str, tag: str = "", limit: int = 40):
    """Data check: what is stored for a company (counts, latest annual filings, or one tag's facts with sources)."""
    return _fe.raw_summary(ticker, tag or None, max(1, min(limit, 200)))

@app.get("/playbook/diag")
def playbook_diag(ticker: str = ""):
    """Data check: the annual quality rows parsed live from SEC for one US ticker."""
    t = (ticker or "").upper().strip()[:10]
    if not t or "." in t:
        raise HTTPException(status_code=400, detail="US ticker required")
    rows = _playbook._fund_rows(t)
    return {"ticker": t, "n": len(rows),
            "rows": [{"end": r["end"], "filed": r["filed"], "f": r["f"],
                      "roic": round(r["roic"] * 100, 1) if r["roic"] is not None else None,
                      "fcf_pos": bool(r["fcf_pos"]),
                      "missing": [k for k, v in r["tests"].items() if v is None]} for r in rows]}

# ── Catalyst Atlas (free tool: catalyst-atlas.html) ──────────────────────────
# Engine lives in catalyst_atlas.py. Results cached 12h per ticker in Upstash,
# news labels 30 days, so Tavily + Haiku are only paid on a ticker's first look.
from catalyst_atlas import build_atlas as _build_atlas
from collections import defaultdict as _ca_dd, deque as _ca_dq
from urllib.parse import urlparse as _ca_urlparse
_CA_ORIGINS = {"https://fintiq.uk", "https://www.fintiq.uk", "https://app.fintiq.uk",
               "http://localhost:3000", "http://localhost:8080", "http://127.0.0.1:5500"}
_CA_HITS: dict = _ca_dd(_ca_dq)
_CA_LIMIT, _CA_WINDOW = 30, 600   # 30 lookups per 10 minutes per IP

# ── Catalyst Atlas: find a company by name ("nvidia", "shell") ─────────────────
# Free (no credit used): turns what the visitor typed into US / UK tickers.
_CA_LOOKUP_CACHE: dict = {}
_CA_LOOKUP_HITS: dict = _ca_dd(_ca_dq)
_CA_US_EXCH = {"NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS", "NYS", "NAS", "NIM"}


def _ca_lookup_raw(q: str) -> list:
    quotes = []
    try:
        r = requests.get("https://query2.finance.yahoo.com/v1/finance/search", timeout=6,
                         params={"q": q, "quotesCount": 12, "newsCount": 0, "listsCount": 0,
                                 "enableFuzzyQuery": "true"},
                         headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        if r.status_code == 200:
            quotes = r.json().get("quotes", []) or []
    except Exception as e:
        print(f"[catalyst-atlas] lookup {q!r}: {e}")
    if not quotes:
        try:
            quotes = yf.Search(q, max_results=12, news_count=0).quotes or []
        except Exception as e:
            print(f"[catalyst-atlas] yf.Search {q!r}: {e}")
    out, seen = [], set()
    for x in quotes:
        sym = str(x.get("symbol") or "").upper()
        if x.get("quoteType") != "EQUITY" or not sym or sym in seen:
            continue
        uk = sym.endswith(".L")
        if not uk and (x.get("exchange") not in _CA_US_EXCH or "." in sym):
            continue                       # Catalyst Atlas covers US and London listings only
        seen.add(sym)
        out.append({"symbol": sym, "name": x.get("longname") or x.get("shortname") or sym,
                    "exchange": x.get("exchDisp") or ("London" if uk else "US"), "country": "UK" if uk else "US"})
    return out[:8]


@app.get("/atlas/lookup")
def atlas_lookup(q: str, request: Request):
    """Company name or ticker -> up to 8 matching US / UK shares. Free; no credit used."""
    origin = request.headers.get("origin")
    if not origin and request.headers.get("referer"):
        p = _ca_urlparse(request.headers["referer"]); origin = f"{p.scheme}://{p.netloc}"
    if origin not in _CA_ORIGINS:
        raise HTTPException(status_code=403, detail="Forbidden")
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")
    hits, now = _CA_LOOKUP_HITS[ip], time.time()
    while hits and now - hits[0] > 600:
        hits.popleft()
    if len(hits) >= 200:
        raise HTTPException(status_code=429, detail="Too many lookups. Please try again in a few minutes.")
    hits.append(now)
    q = " ".join((q or "").split())[:60]
    if not q:
        return {"results": []}
    key = q.lower()
    got = _CA_LOOKUP_CACHE.get(key)
    if got and now - got[0] < 86400:
        return {"results": got[1]}
    res = _ca_lookup_raw(q)
    if res:
        if len(_CA_LOOKUP_CACHE) > 5000:
            _CA_LOOKUP_CACHE.clear()
        _CA_LOOKUP_CACHE[key] = (now, res)
    return {"results": res}


@app.get("/catalyst-atlas/{ticker}")
def catalyst_atlas(ticker: str, request: Request):
    """Catalyst Atlas: why a stock moved, news footprints, price ranges.
    Tesla is free; other tickers use the free search, a 24h unlock, or a paid credit."""
    origin = request.headers.get("origin")
    if not origin and request.headers.get("referer"):
        p = _ca_urlparse(request.headers["referer"]); origin = f"{p.scheme}://{p.netloc}"
    if origin not in _CA_ORIGINS:
        raise HTTPException(status_code=403, detail="Forbidden")
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")
    q, now = _CA_HITS[ip], time.time()
    while q and now - q[0] > _CA_WINDOW:
        q.popleft()
    if len(q) >= _CA_LIMIT:
        raise HTTPException(status_code=429, detail="Too many lookups. Please try again in a few minutes.")
    q.append(now)
    tkr = (ticker or "").upper().strip()
    # Paywall: Tesla is free for everyone; other tickers need a signed-in user with
    # an unused free search, an unlock from the last 24 hours, or a credit.
    charge, email = None, None
    if tkr not in ATLAS_FREE_TICKERS:
        user = _get_session_user(request)
        if not user:
            raise HTTPException(status_code=401, detail={"code": "signin",
                                "message": "Sign in with your email to search other companies. Tesla is always free."})
        email = user["email"]
        charge = _atlas_charge_needed(email, tkr)
        if charge is None:
            raise HTTPException(status_code=402, detail={"code": "no_credits",
                                "message": "You've used your searches. Buy a pack to keep exploring."})
    try:
        result = _build_atlas(tkr, kv_get=_kv_get, kv_set=_kv_set,
                              tavily_search=_tavily_search,
                              anthropic_api_key=ANTHROPIC_API_KEY,
                              tavily_api_key=TAVILY_API_KEY,
                              **({"cache_ttl": _ATLAS_FREE_TTL} if tkr in ATLAS_FREE_TICKERS else {}))
        if email:
            _atlas_apply_charge(email, tkr, charge)
            result = {**result, "account": _atlas_account(email)}
        return result
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        print(f"[catalyst-atlas] {ticker}: {e}")
        raise HTTPException(status_code=502, detail="We couldn't build this analysis right now. Please try again shortly.")

# ── Keep the free Tesla example fresh automatically ──────────────────────────
# The free Tesla page is a demo of what the tool does, so it is rebuilt ONCE A DAY,
# at 22:30 UTC (after the US market has closed, so the day's closing price is in).
# The result is cached for 26 hours, so it never expires before the next rebuild,
# and the page shows "Updated <date, time>". Old news labels are reused (30-day
# cache), so each daily rebuild only searches news for new big-move days.
from catalyst_atlas import VERSION as _CA_VERSION
_ATLAS_WARM_EVERY = 1800                 # check every 30 minutes (checks are free)
_ATLAS_DAILY_UTC = (22, 30)              # daily rebuild time, UTC
_ATLAS_FREE_TTL = 26 * 3600              # cache life of the free result

_ATLAS_LAST_WARM: dict = {}   # in-memory safety net: at most one warm build per ticker per day

def _atlas_last_slot(now: float = None) -> float:
    """Unix time of the most recent daily rebuild slot (22:30 UTC today, or yesterday)."""
    n = datetime.utcfromtimestamp(now or time.time())
    slot = n.replace(hour=_ATLAS_DAILY_UTC[0], minute=_ATLAS_DAILY_UTC[1], second=0, microsecond=0)
    if slot > n:
        slot -= timedelta(days=1)
    return (slot - datetime(1970, 1, 1)).total_seconds()

def _atlas_warm_once(tkr: str = "TSLA") -> bool:
    slot = _atlas_last_slot()
    if _ATLAS_LAST_WARM.get(tkr, 0) >= slot:        # already tried since the last slot
        return False
    key = f"catalyst_atlas:{_CA_VERSION}:{tkr}"
    cached, saved_at = _kv_get(key)
    if cached and saved_at >= slot:                 # already built since the last slot
        _ATLAS_LAST_WARM[tkr] = saved_at
        return False
    force_get = lambda k: (None, 0) if k == key else _kv_get(k)   # skip the old result, keep labels
    _ATLAS_LAST_WARM[tkr] = time.time()   # set before building, so a failed build is not retried every 30 min
    _build_atlas(tkr, kv_get=force_get, kv_set=_kv_set, tavily_search=_tavily_search,
                 anthropic_api_key=ANTHROPIC_API_KEY, tavily_api_key=TAVILY_API_KEY,
                 cache_ttl=_ATLAS_FREE_TTL)
    print(f"[catalyst-atlas] warmed {tkr}")
    return True

def _atlas_warm_loop():
    time.sleep(90)                       # let the app finish starting
    while True:
        for tkr in sorted(ATLAS_FREE_TICKERS):
            try:
                _atlas_warm_once(tkr)
            except Exception as e:
                print(f"[catalyst-atlas] warm {tkr} failed: {e}")
        time.sleep(_ATLAS_WARM_EVERY)

@app.on_event("startup")
def _start_atlas_warmer():
    threading.Thread(target=_atlas_warm_loop, daemon=True).start()

@app.get("/prices/{ticker}")
def get_prices(ticker: str, period: str = "1y"):
    """
    Return daily OHLCV closing prices for a ticker via yfinance.
    Used by the Pairs Trading tool on fintiq.uk.
    period accepts: 6mo, 1y, 2y, 5y
    """
    import yfinance as yf
    allowed_periods = {"5d","1mo","3mo","6mo","1y","2y","3y","5y"}
    if period not in allowed_periods:
        period = "1y"
    try:
        t = yf.Ticker(ticker.upper().strip())
        hist = t.history(period=period, interval="1d", auto_adjust=True)
        if hist is None or hist.empty:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail=f"No price data found for ticker '{ticker}'")
        prices = [
            {"date": idx.strftime("%Y-%m-%d"), "close": round(float(row["Close"]), 4)}
            for idx, row in hist.iterrows()
            if row["Close"] > 0
        ]
        return {"ticker": ticker.upper().strip(), "count": len(prices), "prices": prices}
    except Exception as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail=str(e))

# ── Pair signals — 50 classic pairs (must match PRESETS in pairs-trading.html) ─
_PAIR_SIGNALS_PRESETS = [
    # Equities (25)
    ["KO","PEP"],["JPM","BAC"],["XOM","CVX"],["AAPL","MSFT"],["GOOGL","META"],
    ["AMD","NVDA"],["T","VZ"],["WMT","TGT"],["HD","LOW"],["MCD","YUM"],
    ["GS","MS"],["WFC","C"],["JNJ","PFE"],["LLY","MRK"],["BA","LMT"],
    ["CAT","DE"],["UPS","FDX"],["NKE","UA"],["PG","CL"],["TSLA","F"],
    ["DAL","UAL"],["AMZN","EBAY"],["NFLX","DIS"],["QCOM","AVGO"],["USB","TFC"],
    # ETFs (10)
    ["SPY","QQQ"],["GLD","SLV"],["SPY","GLD"],["TLT","IEF"],["QQQ","IWM"],
    ["XLK","XLF"],["XLE","XLU"],["EEM","SPY"],["VTI","IWM"],["GLD","USO"],
    # Commodities (8)
    ["GC=F","SI=F"],["CL=F","BZ=F"],["GC=F","CL=F"],["NG=F","CL=F"],
    ["ZW=F","ZC=F"],["ZS=F","ZC=F"],["GC=F","HG=F"],["GC=F","PL=F"],
    # FX (7)
    ["EURUSD=X","GBPUSD=X"],["AUDUSD=X","NZDUSD=X"],["EURUSD=X","USDJPY=X"],
    ["GBPUSD=X","AUDUSD=X"],["USDCAD=X","CL=F"],["EURUSD=X","GC=F"],["DX-Y.NYB","GC=F"],
]

def _compute_pair_signals():
    """Fetch 1y prices for all unique tickers, compute 60-day OLS Z-score + Pearson corr for each pair."""
    unique = list({t for pair in _PAIR_SIGNALS_PRESETS for t in pair})
    price_map: dict = {}

    def _fetch_one(ticker):
        try:
            hist = yf.Ticker(ticker).history(period="1y", interval="1d", auto_adjust=True)
            if hist is not None and not hist.empty:
                return ticker, {
                    idx.strftime("%Y-%m-%d"): float(row["Close"])
                    for idx, row in hist.iterrows()
                    if row["Close"] > 0
                }
        except Exception:
            pass
        return ticker, {}

    with ThreadPoolExecutor(max_workers=10) as ex:
        for ticker, prices in ex.map(_fetch_one, unique):
            price_map[ticker] = prices

    pairs_out = []
    for tA, tB in _PAIR_SIGNALS_PRESETS:
        pA = price_map.get(tA, {})
        pB = price_map.get(tB, {})
        common = sorted(set(pA) & set(pB))
        if len(common) < 65:
            pairs_out.append({"corr": None, "z": None, "price_a": None, "price_b": None})
            continue
        aA = [pA[d] for d in common]
        aB = [pB[d] for d in common]
        n  = len(aA)
        mA = sum(aA) / n
        mB = sum(aB) / n
        cov  = sum((aA[i] - mA) * (aB[i] - mB) for i in range(n))
        varA = sum((v - mA) ** 2 for v in aA)
        varB = sum((v - mB) ** 2 for v in aB)
        beta = cov / varB if varB else 1.0
        corr = cov / (varA * varB) ** 0.5 if (varA and varB) else 0.0
        spread = [aA[i] - beta * aB[i] for i in range(n)]
        w  = min(60, n)
        wn = spread[-w:]
        wm = sum(wn) / w
        ws = (sum((v - wm) ** 2 for v in wn) / w) ** 0.5
        z  = (spread[-1] - wm) / ws if ws > 1e-8 else None
        pairs_out.append({
            "corr":    round(corr, 4),
            "z":       round(z, 4) if z is not None else None,
            "price_a": round(aA[-1], 4),
            "price_b": round(aB[-1], 4),
        })

    return {
        "computed_at": datetime.utcnow().isoformat() + "Z",
        "ttl":         _PAIR_SIGNALS_TTL,
        "pairs":       pairs_out,
    }

def _bg_refresh_pair_signals():
    global _pair_signals_cache, _pair_signals_cached_at, _pair_signals_refreshing
    if _pair_signals_refreshing:
        return
    _pair_signals_refreshing = True
    try:
        result = _compute_pair_signals()
        _pair_signals_cache     = result
        _pair_signals_cached_at = time.time()
        _kv_set("fintiq:pair_signals", result, ttl_seconds=50400)  # 14 h TTL in Redis
    except Exception:
        pass
    finally:
        _pair_signals_refreshing = False

@app.get("/pair-signals")
def get_pair_signals():
    """
    Pre-computed Z-scores + correlations for all 50 classic pairs.
    Refreshes in background every 12 hours — 1 call per visitor vs 81 for a local scan.
    """
    global _pair_signals_cache, _pair_signals_cached_at, _pair_signals_refreshing
    age       = time.time() - _pair_signals_cached_at
    has_cache = bool(_pair_signals_cache)

    if has_cache:
        # Stale-while-revalidate: return cached data immediately, refresh in background if stale
        if age >= _PAIR_SIGNALS_TTL and not _pair_signals_refreshing:
            threading.Thread(target=_bg_refresh_pair_signals, daemon=True).start()
        return _pair_signals_cache

    # No cache yet (cold start) — kick off background compute and tell client to retry
    if not _pair_signals_refreshing:
        threading.Thread(target=_bg_refresh_pair_signals, daemon=True).start()
    raise HTTPException(status_code=503, detail="Pair signals are being computed — ready in ~60 seconds. Browser will fall back to local scan.")

def _bg_regenerate():
    """Background thread: regenerate bulletin and update cache. Called when cache is stale."""
    global _bulletin_cache, _bulletin_cached_at, _bulletin_refreshing
    if _bulletin_refreshing: return  # already in progress
    _bulletin_refreshing = True
    try:
        fresh = _generate_bulletin()
        _bulletin_cache = fresh
        _bulletin_cached_at = time.time()
        _save_bulletin_to_disk(fresh)           # /data volume — persists across deploys
    except Exception as e:
        import traceback
        print(f"[BULLETIN ERROR] _generate_bulletin failed: {e}", flush=True)
        traceback.print_exc()
    finally:
        _bulletin_refreshing = False

# ══════════════════════════════════════════════════════════════════════════════
# PRICE SPECTRUM — GARCH(1,1) + Student-t + Jump-Diffusion Monte Carlo
# ══════════════════════════════════════════════════════════════════════════════

import numpy as np
from scipy import stats as _stats, optimize as _optimize

def _fit_garch11(r: np.ndarray):
    """MLE fit of GARCH(1,1) on demeaned log returns.
    Returns (omega, alpha, beta, h_last) — all float."""
    r = r - r.mean()
    T    = len(r)
    var0 = float(np.var(r))

    def neg_ll(params):
        omega, alpha, beta = params
        if omega <= 0 or alpha < 0 or beta < 0 or alpha + beta >= 0.9999:
            return 1e10
        h = np.empty(T)
        h[0] = var0
        for t in range(1, T):
            h[t] = omega + alpha * r[t-1]**2 + beta * h[t-1]
        h = np.maximum(h, 1e-14)
        return 0.5 * float(np.sum(np.log(h) + r**2 / h))

    x0     = [var0 * 0.05, 0.08, 0.88]
    bounds = [(1e-12, var0), (1e-6, 0.45), (1e-6, 0.9998)]
    res    = _optimize.minimize(neg_ll, x0, method="L-BFGS-B", bounds=bounds,
                                options={"maxiter": 600, "ftol": 1e-12})
    omega, alpha, beta = res.x if res.success else x0
    # propagate to get h at end of sample
    h = var0
    for rv in r:
        h = omega + alpha * rv**2 + beta * h
    return float(omega), float(alpha), float(beta), float(h)


def _compute_price_spectrum(ticker: str, period: str = "2y") -> dict:
    ALLOWED_PERIODS = {"6mo", "1y", "2y", "3y", "5y"}
    if period not in ALLOWED_PERIODS:
        period = "2y"
    tkr  = yf.Ticker(ticker)
    hist = tkr.history(period=period)
    if len(hist) < 63:
        raise HTTPException(400, detail=f"Not enough data for {ticker} — need at least 3 months.")
    PERIOD_LABELS = {"6mo": "6 months", "1y": "1 year", "2y": "2 years", "3y": "3 years", "5y": "5 years"}
    data_period_label = PERIOD_LABELS.get(period, period)

    info = {}
    try:
        info = tkr.info or {}
    except Exception:
        pass

    closes      = hist["Close"].values.astype(float)
    S0          = float(closes[-1])
    log_returns = np.diff(np.log(closes))
    mu_daily    = float(np.mean(log_returns))

    # ── GARCH(1,1) ──────────────────────────────────────────────────────────
    try:
        omega, alpha_g, beta_g, h_last = _fit_garch11(log_returns)
    except Exception:
        omega, alpha_g, beta_g = float(np.var(log_returns)) * 0.05, 0.08, 0.88
        h_last = float(np.var(log_returns))

    # ── Student-t tail fit ───────────────────────────────────────────────────
    try:
        df_t, _, _ = _stats.t.fit(log_returns, floc=mu_daily)
        df_t = float(np.clip(df_t, 2.5, 30.0))
    except Exception:
        df_t = 5.0

    # ── Jump detection (|r - μ| > 2.5 σ) ────────────────────────────────────
    sigma_hist  = float(np.std(log_returns))
    demeaned    = log_returns - mu_daily
    jump_mask   = np.abs(demeaned) > 2.5 * sigma_hist
    jump_days   = demeaned[jump_mask]
    n_years     = len(log_returns) / 252.0
    lambda_ann  = float(len(jump_days) / n_years) if n_years > 0 else 0.0
    jmp_mean    = float(np.mean(jump_days))    if len(jump_days) > 1 else 0.0
    jmp_std     = float(np.std(jump_days))     if len(jump_days) > 1 else sigma_hist * 2

    # ── Volatility regime ────────────────────────────────────────────────────
    vol_20d  = float(np.std(log_returns[-20:]) * np.sqrt(252))
    vol_252d = float(np.std(log_returns)        * np.sqrt(252))
    ratio    = vol_20d / max(vol_252d, 0.001)
    if ratio < 0.75:
        regime, regime_label, regime_color = "calm",     "🟢 Calm",     "#22c55e"
    elif ratio < 1.35:
        regime, regime_label, regime_color = "normal",   "🟡 Normal",   "#F59E0B"
    else:
        regime, regime_label, regime_color = "elevated", "🔴 Elevated", "#ef4444"

    # ── Monte Carlo ──────────────────────────────────────────────────────────
    N_SIMS  = 5000
    N_DAYS  = 252
    rng     = np.random.default_rng(42)

    # paths[t] = price of each simulation on day t
    paths = np.zeros((N_DAYS + 1, N_SIMS))
    paths[0] = S0
    h         = np.full(N_SIMS, h_last)
    prev_innov = np.zeros(N_SIMS)
    t_scale   = np.sqrt((df_t - 2) / df_t) if df_t > 2 else 1.0

    for t in range(1, N_DAYS + 1):
        h      = np.maximum(omega + alpha_g * prev_innov**2 + beta_g * h, 1e-14)
        sigma  = np.sqrt(h)
        z      = rng.standard_t(df=df_t, size=N_SIMS) * t_scale
        innov  = sigma * z
        ret    = mu_daily + innov
        # jumps
        n_j    = rng.poisson(lambda_ann / 252.0, N_SIMS)
        ret   += np.where(n_j > 0,
                          rng.normal(jmp_mean, jmp_std, N_SIMS) * np.minimum(n_j, 3),
                          0.0)
        paths[t]   = paths[t - 1] * np.exp(ret)
        prev_innov = innov

    # ── Per-horizon stats ────────────────────────────────────────────────────
    HZ = {"1d": 1, "1w": 5, "1m": 21, "3m": 63, "6m": 126, "1y": 252}
    HZ_LABEL = {"1d": "Tomorrow", "1w": "1 Week", "1m": "1 Month",
                "3m": "3 Months", "6m": "6 Months", "1y": "1 Year"}
    horizons = {}
    for key, d in HZ.items():
        ep  = paths[d]
        ret = (ep - S0) / S0
        pct = {f"p{p}": round(float(np.percentile(ep, p)), 4)
               for p in [1, 5, 10, 25, 50, 75, 90, 95, 99]}
        horizons[key] = {
            "label":        HZ_LABEL[key],
            "trading_days": d,
            "percentiles":  pct,
            "prob_above":   round(float(np.mean(ep > S0)), 4),
            "prob_below":   round(float(np.mean(ep < S0)), 4),
            "prob_up5":     round(float(np.mean(ret >  0.05)), 4),
            "prob_up10":    round(float(np.mean(ret >  0.10)), 4),
            "prob_up20":    round(float(np.mean(ret >  0.20)), 4),
            "prob_down5":   round(float(np.mean(ret < -0.05)), 4),
            "prob_down10":  round(float(np.mean(ret < -0.10)), 4),
            "prob_down20":  round(float(np.mean(ret < -0.20)), 4),
            "expected_move_1s": round(float(np.std(ret) * 100), 2),
        }

    # ── Fan chart (every 5 trading days) ────────────────────────────────────
    fan_days = list(range(0, N_DAYS + 1, 5))
    fan = {
        "days": fan_days,
        **{f"p{p}": [round(float(np.percentile(paths[d], p)), 4) for d in fan_days]
           for p in [5, 10, 25, 50, 75, 90, 95]},
    }

    n_trading_days_used = len(log_returns)
    mean_daily_ret_pct  = round(float(mu_daily) * 100, 4)
    std_daily_ret_pct   = round(float(sigma_hist) * 100, 4)

    return {
        "ticker":                  ticker,
        "company_name":            info.get("shortName") or info.get("longName") or ticker,
        "current_price":           round(S0, 4),
        "currency":                info.get("currency", "USD"),
        "vol_regime":              regime,
        "vol_regime_label":        regime_label,
        "vol_regime_color":        regime_color,
        "vol_current_annual":      round(vol_20d,  4),
        "vol_longrun_annual":      round(vol_252d, 4),
        "mean_daily_return_pct":   mean_daily_ret_pct,
        "std_daily_return_pct":    std_daily_ret_pct,
        "n_trading_days_used":     n_trading_days_used,
        "data_period":             period,
        "data_period_label":       data_period_label,
        "garch_alpha":             round(alpha_g,  4),
        "garch_beta":              round(beta_g,   4),
        "garch_persistence":       round(alpha_g + beta_g, 4),
        "jump_lambda_annual":      round(lambda_ann, 2),
        "jump_mean_pct":           round(jmp_mean * 100, 2),
        "jump_std_pct":            round(jmp_std  * 100, 2),
        "student_t_df":            round(df_t, 2),
        "n_simulations":           N_SIMS,
        "horizons":                horizons,
        "fan_chart":               fan,
        "computed_at":             time.time(),
    }


@app.get("/price-spectrum")
def get_price_spectrum(ticker: str, period: str = "2y"):
    """
    GARCH(1,1) + Student-t + Jump-Diffusion Monte Carlo for a single ticker.
    period: 6mo | 1y | 2y (default) | 3y | 5y  — how much history to fit on.
    Per-ticker+period result cached in Upstash Redis for 4 hours.
    """
    ticker = ticker.upper().strip()
    if not ticker or len(ticker) > 10:
        raise HTTPException(400, detail="Invalid ticker symbol.")
    ALLOWED_PERIODS = {"6mo", "1y", "2y", "3y", "5y"}
    if period not in ALLOWED_PERIODS:
        period = "2y"

    cache_key        = f"fintiq:pspectrum:{ticker}:{period}"
    cached, cached_at = _kv_get(cache_key)
    if cached and time.time() - cached_at < 4 * 3600:
        return cached

    try:
        result = _compute_price_spectrum(ticker, period=period)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, detail=f"Simulation failed: {str(e)}")

    _kv_set(cache_key, result, ttl_seconds=14400)
    return result


# ── Portfolio Monte Carlo ────────────────────────────────────────────────────

def _compute_portfolio_mc(tickers_list, weights_arr, start_value, monthly_contribution, horizon_years, period="3y"):
    import pandas as _pd
    N_SIMS   = 5000
    N_MONTHS = horizon_years * 12
    closes   = {}
    names_map = {}

    for t in tickers_list:
        tkr = yf.Ticker(t)
        h   = tkr.history(period=period)
        if len(h) < 63:
            raise HTTPException(400, detail=f"Not enough data for {t}. Try a longer history window.")
        closes[t] = h["Close"]
        try:
            info = tkr.info or {}
            names_map[t] = info.get("shortName") or info.get("longName") or t
        except Exception:
            names_map[t] = t

    df_c = _pd.DataFrame(closes).dropna()
    if len(df_c) < 63:
        raise HTTPException(400, detail="Insufficient overlapping history. Try fewer assets or a longer window.")

    log_ret  = np.log(df_c / df_c.shift(1)).dropna()
    n_assets = len(tickers_list)
    mu_d     = log_ret.mean().values          # (n,)
    cov_d    = log_ret.cov().values           # (n, n)

    TDM  = 21                                 # trading days per month
    mu_m = mu_d  * TDM
    cov_m = cov_d * TDM + np.eye(n_assets) * 1e-9   # regularised

    try:
        L = np.linalg.cholesky(cov_m)
    except np.linalg.LinAlgError:
        cov_m += np.eye(n_assets) * 1e-5
        L = np.linalg.cholesky(cov_m)

    rng = np.random.default_rng(42)
    pv  = np.zeros((N_MONTHS + 1, N_SIMS))
    pv[0] = start_value

    for m in range(1, N_MONTHS + 1):
        z  = rng.standard_normal((n_assets, N_SIMS))
        r  = mu_m[:, None] + L @ z            # (n, N_SIMS) asset returns
        pr = weights_arr @ r                  # (N_SIMS,) portfolio return
        pv[m] = pv[m - 1] * np.exp(pr) + monthly_contribution

    # ── Horizon stats ────────────────────────────────────────────────────────
    horizons = {}
    for y in [1, 3, 5, 10, 20]:
        if y > horizon_years:
            continue
        m  = y * 12
        fv = pv[m]
        ti = start_value + monthly_contribution * m
        med = float(np.percentile(fv, 50))
        pct = {f"p{p}": round(float(np.percentile(fv, p)), 2)
               for p in [5, 10, 25, 50, 75, 90, 95]}
        horizons[f"{y}y"] = {
            "label":          f"{y} Year{'s' if y > 1 else ''}",
            "months":         m,
            "total_invested": round(ti, 2),
            "percentiles":    pct,
            "mean_value":     round(float(np.mean(fv)), 2),
            "prob_profit":    round(float(np.mean(fv > ti)),           4),
            "prob_loss":      round(float(np.mean(fv < start_value)),  4),
            "prob_1_5x":      round(float(np.mean(fv > ti * 1.5)),     4),
            "prob_2x":        round(float(np.mean(fv > ti * 2.0)),     4),
            "prob_3x":        round(float(np.mean(fv > ti * 3.0)),     4),
            "cagr_median":    round((med / max(ti, 1)) ** (1 / y) - 1, 4),
        }

    # ── Fan chart ────────────────────────────────────────────────────────────
    step = max(1, N_MONTHS // 60)
    fan_months = list(range(0, N_MONTHS + 1, step))
    if fan_months[-1] != N_MONTHS:
        fan_months.append(N_MONTHS)
    fan = {
        "months":         fan_months,
        "total_invested": [round(start_value + monthly_contribution * m, 2) for m in fan_months],
        **{f"p{p}": [round(float(np.percentile(pv[m], p)), 2) for m in fan_months]
           for p in [5, 10, 25, 50, 75, 90, 95]},
    }

    # ── Portfolio & asset metadata ───────────────────────────────────────────
    port_vol_ann = float(np.std(log_ret.values @ weights_arr) * np.sqrt(252))
    port_ret_ann = float((weights_arr @ mu_d) * 252)
    corr_m       = log_ret.corr().round(3).values.tolist()

    asset_stats = {
        t: {
            "name":          names_map[t],
            "weight":        round(float(weights_arr[i]), 4),
            "annual_return": round(float(mu_d[i] * 252), 4),
            "annual_vol":    round(float(np.std(log_ret.values[:, i]) * np.sqrt(252)), 4),
        }
        for i, t in enumerate(tickers_list)
    }

    PERIOD_LABELS = {"6mo": "6 months", "1y": "1 year", "2y": "2 years",
                     "3y": "3 years",   "5y": "5 years"}
    return {
        "tickers":                tickers_list,
        "asset_stats":            asset_stats,
        "correlation_matrix":     corr_m,
        "portfolio_annual_vol":   round(port_vol_ann, 4),
        "portfolio_annual_return": round(port_ret_ann, 4),
        "start_value":            start_value,
        "monthly_contribution":   monthly_contribution,
        "horizon_years":          horizon_years,
        "data_period":            period,
        "data_period_label":      PERIOD_LABELS.get(period, period),
        "n_trading_days_used":    len(log_ret),
        "n_simulations":          N_SIMS,
        "horizons":               horizons,
        "fan_chart":              fan,
        "computed_at":            time.time(),
    }


@app.get("/portfolio-monte-carlo")
def get_portfolio_mc(
    tickers: str,
    weights: str = "",
    start_value: float = 10000.0,
    monthly: float   = 500.0,
    horizon: int     = 10,
    period: str      = "3y"
):
    """
    Correlated multi-asset Monte Carlo portfolio simulator.
    tickers = comma-separated  e.g. AAPL,MSFT,NVDA
    weights = comma-separated  e.g. 40,30,30  (normalised server-side)
    """
    import hashlib as _hl
    tickers_list = [t.strip().upper() for t in tickers.split(",") if t.strip()][:10]
    if not tickers_list:
        raise HTTPException(400, detail="At least one ticker required.")

    if weights.strip():
        try:
            w_raw = [float(w.strip()) for w in weights.split(",")]
        except Exception:
            w_raw = [1.0] * len(tickers_list)
    else:
        w_raw = [1.0] * len(tickers_list)

    if len(w_raw) != len(tickers_list):
        w_raw = [1.0] * len(tickers_list)
    total_w = sum(w_raw)
    if total_w <= 0:
        raise HTTPException(400, detail="Weights must sum to a positive number.")
    weights_arr = np.array(w_raw, dtype=float) / total_w

    start_value = max(1.0, float(start_value))
    monthly     = max(0.0, float(monthly))
    horizon     = int(max(1, min(horizon, 30)))
    if period not in {"6mo", "1y", "2y", "3y", "5y"}:
        period = "3y"

    cache_str = (f"{','.join(tickers_list)}:{','.join(f'{w:.4f}' for w in weights_arr)}"
                 f":{start_value:.2f}:{monthly:.2f}:{horizon}:{period}")
    cache_key = f"fintiq:portmc:{_hl.md5(cache_str.encode()).hexdigest()[:16]}"

    cached, cached_at = _kv_get(cache_key)
    if cached and time.time() - cached_at < 4 * 3600:
        return cached

    try:
        result = _compute_portfolio_mc(tickers_list, weights_arr, start_value, monthly, horizon, period)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, detail=f"Simulation failed: {str(e)}")

    _kv_set(cache_key, result, ttl_seconds=14400)
    return result


@app.on_event("startup")
async def startup_prewarm():
    """On Railway startup: restore caches from /data volume → regenerate only if truly stale."""
    global _bulletin_cache, _bulletin_cached_at
    global _earnings_cache, _earnings_cached_at
    global _fintiq_portfolios_cache, _fintiq_portfolios_cached_at
    global _pair_signals_cache, _pair_signals_cached_at

    # ── Bulletin: load from Railway /data volume (persists across deploys) ────────
    # Cron handles scheduled regeneration; regenerate on startup if:
    #   a) the bulletin predates the most recent scheduled fire time (smart check), OR
    #   b) bulletin is > 12h old (absolute fallback), OR
    #   c) no cache exists at all (first deploy / volume cleared).
    def _should_regen_on_startup(saved_at: float) -> bool:
        """Smart schedule-aware check: regen if the bulletin predates the last cron fire."""
        now_ts   = time.time()
        now_utc  = datetime.utcnow()
        # Scheduled fire times in minutes-since-UTC-midnight
        SCHEDULE_MINS = [6 * 60 + 30, 13 * 60 + 0, 21 * 60 + 0]
        current_mins  = now_utc.hour * 60 + now_utc.minute
        midnight_ts   = now_ts - current_mins * 60  # Unix ts of today's UTC midnight

        past_fires_today = [m for m in SCHEDULE_MINS if m <= current_mins]
        if past_fires_today:
            last_fire_ts = midnight_ts + max(past_fires_today) * 60
            if saved_at < last_fire_ts:
                return True  # bulletin predates last scheduled fire → stale
        else:
            # Before 06:30 UTC — compare against yesterday's 21:00 UTC fire
            yesterday_21_utc = midnight_ts - 3 * 3600  # UTC midnight - 3h = yesterday 21:00 UTC
            if saved_at < yesterday_21_utc:
                return True

        # Absolute fallback: regenerate if bulletin is older than one full cycle
        return (now_ts - saved_at) >= 12 * 3600

    disk_data, disk_saved_at = _load_bulletin_from_disk()
    if disk_data:
        _bulletin_cache     = disk_data
        _bulletin_cached_at = disk_saved_at
        if _should_regen_on_startup(disk_saved_at):
            threading.Thread(target=_bg_regenerate, daemon=True).start()
    else:
        # No cache on volume — first-ever deployment or volume was cleared
        threading.Thread(target=_bg_regenerate, daemon=True).start()

    # ── Pair signals: Redis first, then /tmp, then background compute ────────────
    redis_pairs, redis_pairs_at = _kv_get("fintiq:pair_signals")
    if redis_pairs:
        _pair_signals_cache     = redis_pairs
        _pair_signals_cached_at = redis_pairs_at
        if time.time() - redis_pairs_at >= _PAIR_SIGNALS_TTL:
            def _deferred_pairs():
                time.sleep(5)
                _bg_refresh_pair_signals()
            threading.Thread(target=_deferred_pairs, daemon=True).start()
    else:
        def _deferred_pair_signals():
            time.sleep(5)
            _bg_refresh_pair_signals()
        threading.Thread(target=_deferred_pair_signals, daemon=True).start()

    # ── Fintiq portfolios: Redis first, then background compute ──────────────────
    redis_fp, redis_fp_at = _kv_get("fintiq:portfolios")
    if redis_fp:
        _fintiq_portfolios_cache     = redis_fp
        _fintiq_portfolios_cached_at = redis_fp_at
        if time.time() - redis_fp_at >= _FINTIQ_PORTFOLIOS_TTL:
            def _deferred_fp():
                time.sleep(10)
                _bg_refresh_fintiq_portfolios()
            threading.Thread(target=_deferred_fp, daemon=True).start()
    else:
        # No Redis cache — compute in background (staggered to not compete with bulletin)
        def _deferred_fp_cold():
            time.sleep(15)
            _bg_refresh_fintiq_portfolios()
        threading.Thread(target=_deferred_fp_cold, daemon=True).start()

    # ── Earnings: restore all 4 indices from disk ──────────────────────────────
    for idx in _INDEX_TICKERS:
        data, saved_at = _load_earnings_from_disk(idx)
        if data:
            _earnings_cache[idx]     = data
            _earnings_cached_at[idx] = saved_at
            if time.time() - saved_at >= _EARNINGS_TTL:
                delay = list(_INDEX_TICKERS.keys()).index(idx) * 30
                def _deferred(i=idx, d=delay):
                    time.sleep(d)
                    _bg_refresh_earnings(i)
                threading.Thread(target=_deferred, daemon=True).start()
        else:
            delay = list(_INDEX_TICKERS.keys()).index(idx) * 60
            def _deferred_fresh(i=idx, d=delay):
                time.sleep(d)
                _bg_refresh_earnings(i)
            threading.Thread(target=_deferred_fresh, daemon=True).start()

    # ── Bulletin cron: auto-regenerate 4× daily (agreed 11 Nov 2026) ─────────────
    # Times chosen as DST-safe UTC compromises:
    #   06:30 UTC → 07:30 BST (summer) / 06:30 GMT (winter) — before UK open (08:00)
    #   13:00 UTC → 14:00 BST (summer) / 13:00 GMT (winter) — lunchtime / pre-US open
    #   17:00 UTC → 18:00 BST (summer) / 17:00 GMT (winter) — afternoon, US session under way
    #   21:00 UTC → 22:00 BST (summer) / 21:00 GMT (winter) — after US close (16:00 ET)
    # IMPORTANT: this in-process cron is a safety net. The primary trigger is the
    # external cron-job.org schedule that POSTs to /bulletin/refresh?token=<REFRESH_TOKEN>
    # at 06:30, 13:00, 17:00 and 21:00 UTC daily. That survives container restarts.
    def _bulletin_cron():
        TARGET_BUCKETS = {6 * 60 + 30, 13 * 60 + 0, 17 * 60 + 0, 21 * 60 + 0}  # minutes since midnight UTC
        last_fired: set = set()
        while True:
            now_utc = datetime.utcnow()
            bucket = now_utc.hour * 60 + now_utc.minute
            if bucket in TARGET_BUCKETS and bucket not in last_fired:
                last_fired.add(bucket)
                age_h = (time.time() - _bulletin_cached_at) / 3600
                # Skip only if bulletin was freshly generated in the last 2h
                # (2h guard avoids double-firing on a restart that already triggered startup regen)
                if not _bulletin_refreshing and age_h >= 2:
                    threading.Thread(target=_bg_regenerate, daemon=True).start()
            elif bucket not in TARGET_BUCKETS:
                last_fired.clear()  # reset so it fires again next occurrence
            time.sleep(20)  # check every 20s — adequate resolution within a 1-min window
    threading.Thread(target=_bulletin_cron, daemon=True).start()

@app.get("/bulletin")
def get_bulletin():
    global _bulletin_cache, _bulletin_cached_at, _bulletin_refreshing
    age = time.time() - _bulletin_cached_at
    has_cache = bool(_bulletin_cache)

    # Return cached bulletin immediately.
    # Refreshes are cron-driven only (06:30, 13:00, 21:00 UTC via cron-job.org).
    # No stale-on-visit trigger — avoids thundering herd on high traffic.
    if has_cache:
        return {
            **_bulletin_cache,
            "cached": True,
            "age_minutes": round(age / 60),
            "refreshing": _bulletin_refreshing,
        }

    # No cache at all — startup pre-warm should already be generating
    if _bulletin_refreshing:
        # Generation in progress (started by startup pre-warm) — tell frontend to poll
        raise HTTPException(status_code=202, detail="Bulletin generation in progress")
    # Not generating yet — kick it off, return 202
    t = threading.Thread(target=_bg_regenerate, daemon=True)
    t.start()
    raise HTTPException(status_code=202, detail="Bulletin generation started")

@app.get("/bulletin/status")
def bulletin_status():
    age = time.time() - _bulletin_cached_at
    return {
        "has_cache": bool(_bulletin_cache),
        "age_minutes": round(age / 60) if _bulletin_cache else None,
        "refreshing": _bulletin_refreshing,
        "cached_at": datetime.fromtimestamp(_bulletin_cached_at).isoformat() if _bulletin_cache else None,
    }

@app.get("/debug/market-news")
def debug_market_news():
    """Diagnostic endpoint — runs RSS news fetch directly, returns results + counts."""
    import traceback as _tb
    out: dict = {}
    try:
        g, b = _fetch_all_market_news()
        out["geo_count"] = len(g)
        out["biz_count"] = len(b)
        out["geo_sample"] = g[:3]
        out["biz_sample"] = b[:3]
    except Exception:
        out["fetch_exception"] = _tb.format_exc()
    out["cache_age_minutes"] = round((time.time() - (_bulletin_cached_at or 0)) / 60, 1)
    return out

@app.post("/bulletin/refresh")
def refresh_bulletin(token: Optional[str] = None):
    global _bulletin_cache, _bulletin_cached_at, _bulletin_refreshing
    if token != REFRESH_TOKEN: raise HTTPException(status_code=401, detail="Invalid refresh token")
    if _bulletin_refreshing:
        return {"status": "already_refreshing"}
    t = threading.Thread(target=_bg_regenerate, daemon=True)
    t.start()
    return {"status": "refresh_started"}

@app.get("/candles")
def get_candles(symbol: str, period: str = "1mo"):
    """OHLC daily candle data for a single ticker. Used by bulletin momentum cards."""
    try:
        t = yf.Ticker(symbol)
        hist = t.history(period=period, interval="1d", auto_adjust=True)
        if hist.empty:
            return []
        result = []
        for dt, row in hist.iterrows():
            result.append({
                "date": dt.strftime("%Y-%m-%d"),
                "open":  round(float(row["Open"]),  2),
                "high":  round(float(row["High"]),  2),
                "low":   round(float(row["Low"]),   2),
                "close": round(float(row["Close"]), 2),
            })
        return result
    except Exception:
        return []

@app.get("/quotes")
def get_quotes(symbols: str = ""):
    """Live price + change for a comma-separated list of tickers (max 20). Used by bulletin momentum cards."""
    tickers = [s.strip().upper() for s in symbols.split(",") if s.strip()][:20]
    if not tickers:
        return {}
    result = {}
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = {ex.submit(_yf_quick, sym): sym for sym in tickers}
        for fut, sym in futures.items():
            try:
                d = fut.result(timeout=10)
                result[sym] = {"price": d.get("price"), "chg_pct": d.get("chg_pct")}
            except:
                result[sym] = {}
    return result

@app.get("/market-data")
def get_market_data():
    global _market_cache, _market_cached_at
    age = time.time() - _market_cached_at
    if _market_cache and age < _MARKET_TTL:
        return {**_market_cache,"cached":True,"age_minutes":round(age/60)}
    try:
        _market_cache = _build_market_data(); _market_cached_at = time.time()
        return {**_market_cache,"cached":False,"age_minutes":0}
    except Exception as e:
        if _market_cache: return {**_market_cache,"cached":True,"stale":True}
        raise HTTPException(status_code=503, detail=str(e))

@app.get("/debug-earnings")
def debug_earnings(symbol: str = "AAPL"):
    """Debug: test yfinance earnings_dates for a single ticker"""
    try:
        result = _fetch_single_earnings(symbol)
        return {"symbol": symbol, "result": result}
    except Exception as e:
        return {"symbol": symbol, "error": str(e)}

@app.get("/earnings")
def get_earnings(index: str = "sp500", force: bool = False):
    if index not in _INDEX_TICKERS:
        raise HTTPException(status_code=400, detail=f"Unknown index: {index}")
    global _earnings_cache, _earnings_cached_at

    age = time.time() - _earnings_cached_at.get(index, 0)
    has_cache = bool(_earnings_cache.get(index))

    # STALE-WHILE-REVALIDATE: return cached immediately, refresh in background if stale
    if has_cache and not force:
        is_stale = age >= _EARNINGS_TTL
        # Use shorter 6h TTL when stocks have recently reported (next_date in past 3 days)
        # This catches yfinance updating Reported EPS within hours of an earnings release
        if not is_stale:
            today_str = datetime.utcnow().strftime('%Y-%m-%d')
            three_days_ago = (datetime.utcnow() - timedelta(days=3)).strftime('%Y-%m-%d')
            has_recent_reporters = any(
                e.get('next_date') and three_days_ago <= e['next_date'] <= today_str
                for e in _earnings_cache.get(index, [])
            )
            if has_recent_reporters:
                is_stale = age >= (6 * 3600)  # 6h TTL during active earnings window
        if is_stale and not _earnings_refreshing.get(index):
            t = threading.Thread(target=_bg_refresh_earnings, args=(index,), daemon=True)
            t.start()
        return {
            "index": index,
            "data": _earnings_cache[index],
            "cached": True,
            "age_hours": round(age / 3600, 1),
            "refreshing": _earnings_refreshing.get(index, False) or is_stale,
            "count": len(_earnings_cache[index]),
        }

    # No cache — trigger background fetch, return 202 so frontend polls
    if _earnings_refreshing.get(index):
        raise HTTPException(status_code=202, detail=f"Earnings data for {index} loading")
    t = threading.Thread(target=_bg_refresh_earnings, args=(index,), daemon=True)
    t.start()
    raise HTTPException(status_code=202, detail=f"Earnings data for {index} loading")


# ── Deep Dive — Fundamentals ────────────────────────────────────────────────────

def _safe_float(v):
    try: return float(v) if v is not None else None
    except: return None

def _fmt_large(v):
    """Format large numbers: 1.23T, 456.7B, 12.3M"""
    if v is None: return None
    v = float(v)
    if abs(v) >= 1e12: return f"{v/1e12:.2f}T"
    if abs(v) >= 1e9:  return f"{v/1e9:.2f}B"
    if abs(v) >= 1e6:  return f"{v/1e6:.2f}M"
    return f"{v:.2f}"

def _compute_tsr(hist, info, financials, cashflow, balance_sheet, q_financials):
    """Port of _comp_compute_tsr from Streamlit — returns simple/annual/quarterly TSR."""
    import pandas as pd, numpy as np
    res = {'simple': {}, 'annual': [], 'quarterly': [], 'error': None}
    try:
        if hist is None or hist.empty:
            res['error'] = 'No price history'; return res

        def fv(v):
            try: return float(v) if v is not None else None
            except: return None

        h = hist.copy()
        h.index = pd.to_datetime(h.index).tz_localize(None)
        close = h['Close']
        divs  = h['Dividends'] if 'Dividends' in h.columns else pd.Series(0.0, index=h.index)
        p_now = float(close.iloc[-1])
        shares = fv(info.get('sharesOutstanding') or info.get('impliedSharesOutstanding')) or 1e9

        # 1. Simple TSR
        def simple(days, years):
            if len(close) < max(days, 2): return {}
            idx0 = -min(days, len(close)-1)
            p0 = float(close.iloc[idx0])
            if p0 <= 0: return {}
            d  = float(divs.iloc[idx0:].sum())
            pr = (p_now - p0) / p0
            dy = d / p0
            tsr = pr + dy
            date0 = str(close.index[idx0])[:10]
            date1 = str(close.index[-1])[:10]
            if years > 1:
                ann = lambda x: (1+x)**(1/years)-1 if x is not None else None
                return {'tsr': ann(tsr), 'price_return': ann(pr), 'div_yield': dy/years,
                        'cumulative_tsr': tsr, 'open_price': p0, 'close_price': p_now,
                        'dividends': d, 'open_date': date0, 'close_date': date1}
            return {'tsr': tsr, 'price_return': pr, 'div_yield': dy,
                    'open_price': p0, 'close_price': p_now,
                    'dividends': d, 'open_date': date0, 'close_date': date1}

        res['simple'] = {'1y': simple(252,1), '3y': simple(756,3), '5y': simple(1260,5)}

        # 2. Annual Enhanced TSR
        fin = financials; cf = cashflow; bs = balance_sheet
        if fin is not None and not fin.empty and cf is not None and not cf.empty:
            def row(df, *keys):
                for k in keys:
                    if df is not None and k in df.index: return df.loc[k]
                return None

            rev_row  = row(fin, 'Total Revenue', 'Revenue')
            ebit_row = row(fin, 'EBIT', 'Operating Income')
            ni_row   = row(fin, 'Net Income', 'Net Income Common Stockholders')
            fcf_row  = row(cf,  'Free Cash Flow')
            div_row  = row(cf,  'Common Stock Dividend Paid', 'Cash Dividends Paid', 'Dividends Paid')
            debt_row = row(bs,  'Total Debt', 'Long Term Debt And Capital Lease Obligation') if bs is not None else None
            cash_row = row(bs,  'Cash And Cash Equivalents', 'Cash Cash Equivalents And Short Term Investments') if bs is not None else None

            fy_dates = sorted([c for c in fin.columns if hasattr(c, 'year')], reverse=True)

            for fi in range(min(len(fy_dates) - 1, 3)):
                try:
                    dt1, dt0 = fy_dates[fi], fy_dates[fi+1]

                    def price_at(dt):
                        idx = close.index.searchsorted(pd.Timestamp(dt))
                        return float(close.iloc[min(idx, len(close)-1)])

                    p1, p0 = price_at(dt1), price_at(dt0)
                    if p0 <= 0: continue

                    div_yr = float(divs.loc[dt0:dt1].sum()) if not divs.loc[dt0:dt1].empty else 0.0
                    annual_tsr = (p1 - p0 + div_yr) / p0
                    price_ret  = (p1 - p0) / p0
                    div_yield  = div_yr / p0

                    def col(r, dt):
                        try: return fv(r[dt]) if r is not None and dt in r.index else None
                        except: return None

                    rev1  = col(rev_row,  dt1); rev0  = col(rev_row,  dt0)
                    ebit1 = col(ebit_row, dt1); ebit0 = col(ebit_row, dt0)
                    ni1   = col(ni_row,   dt1); ni0   = col(ni_row,   dt0)
                    fcf1  = col(fcf_row,  dt1)
                    debt1 = abs(col(debt_row, dt1) or 0); debt0 = abs(col(debt_row, dt0) or 0)
                    cash1 = abs(col(cash_row, dt1) or 0); cash0 = abs(col(cash_row, dt0) or 0)

                    mcap0 = p0 * shares; mcap1 = p1 * shares
                    ev0   = mcap0 + debt0 - cash0; ev1 = mcap1 + debt1 - cash1
                    ev0ps = ev0 / shares if shares > 0 and ev0 > 0 else None
                    if not ev0ps: continue

                    a = ((rev1 - rev0) / shares / ev0ps) if rev1 and rev0 else None
                    delta_net_debt_ps = ((debt1 - cash1) - (debt0 - cash0)) / shares
                    b = -delta_net_debt_ps / ev0ps
                    om1 = ebit1/rev1 if ebit1 and rev1 and rev1>0 else None
                    om0 = ebit0/rev0 if ebit0 and rev0 and rev0>0 else None
                    d_  = ((om1-om0)*(rev0/shares)/ev0ps) if (om1 is not None and om0 is not None and rev0) else None
                    e_  = (a*(om1-om0)) if (a is not None and om1 is not None and om0 is not None) else None
                    perf = (a or 0)+(b or 0)+(d_ or 0)+(e_ or 0)

                    eps0 = ni0/shares if ni0 else None
                    g    = eps0/ev0ps if eps0 else None
                    fcf_ps = fcf1/shares if fcf1 else None
                    h_   = fcf_ps/ev0ps if fcf_ps and ev0ps else None
                    yield_bucket = (g or 0) + (h_ or 0)
                    val_bucket   = annual_tsr - perf - yield_bucket

                    eps1_tr = ni1/shares if ni1 else None
                    eps0_tr = ni0/shares if ni0 else None
                    pe1 = p1/eps1_tr if eps1_tr and eps1_tr>0 else None
                    pe0 = p0/eps0_tr if eps0_tr and eps0_tr>0 else None
                    eps_g = (ni1-ni0)/abs(ni0) if ni0 and ni1 and ni0!=0 else None
                    pe_ch = (pe1-pe0)/abs(pe0) if pe0 and pe1 else None
                    inter = (eps_g*pe_ch) if eps_g is not None and pe_ch is not None else None

                    res['annual'].append({
                        'year': str(dt1.year) if hasattr(dt1,'year') else str(dt1)[:4],
                        'tsr': annual_tsr, 'price_return': price_ret, 'div_yield': div_yield,
                        'fy_start_date': str(dt0)[:10], 'fy_start_price': p0,
                        'fy_end_date': str(dt1)[:10],   'fy_end_price': p1,
                        'fy_dividends': div_yr,
                        'performance': perf, 'yield_bucket': yield_bucket, 'valuation': val_bucket,
                        'sales_growth_contrib': a, 'invest_drag': b,
                        'margin_change_contrib': d_, 'earnings_yield': g, 'fcf_yield': h_,
                        'eps_growth': eps_g, 'pe_change': pe_ch, 'interaction': inter,
                        'op_margin_start': om0, 'op_margin_end': om1, 'pe_start': pe0, 'pe_end': pe1,
                    })
                except Exception: continue

        # 3. Quarterly TSR
        qfin = q_financials
        if qfin is not None and not qfin.empty:
            def qrow(df, *keys):
                for k in keys:
                    if df is not None and k in df.index: return df.loc[k]
                return None
            q_ni_row = qrow(qfin, 'Net Income', 'Net Income Common Stockholders')
            q_dates  = sorted([c for c in qfin.columns if hasattr(c, 'year')], reverse=True)

            for qi in range(min(len(q_dates)-1, 6)):
                try:
                    qdt1, qdt0 = q_dates[qi], q_dates[qi+1]
                    def qprice(dt):
                        idx = close.index.searchsorted(pd.Timestamp(dt))
                        return float(close.iloc[min(idx, len(close)-1)])
                    qp1, qp0 = qprice(qdt1), qprice(qdt0)
                    if qp0 <= 0: continue
                    qdivs = float(divs.loc[qdt0:qdt1].sum()) if not divs.loc[qdt0:qdt1].empty else 0.0
                    qtsr  = (qp1 - qp0 + qdivs) / qp0
                    qdy   = qdivs / qp0
                    qpr   = (qp1 - qp0) / qp0
                    def qcol(r, dt):
                        try: return fv(r[dt]) if r is not None and dt in r.index else None
                        except: return None
                    qni1 = qcol(q_ni_row, qdt1); qni0 = qcol(q_ni_row, qdt0)
                    qeps1 = qni1/shares if qni1 else None; qeps0 = qni0/shares if qni0 else None
                    qpe1  = qp1/(qeps1*4) if qeps1 and qeps1>0 else None
                    qpe0  = qp0/(qeps0*4) if qeps0 and qeps0>0 else None
                    qeps_g = (qni1-qni0)/abs(qni0) if qni0 and qni1 and qni0!=0 else None
                    qpe_ch = (qpe1-qpe0)/abs(qpe0) if qpe0 and qpe1 else None
                    qinter = (qeps_g*qpe_ch) if qeps_g is not None and qpe_ch is not None else None
                    qm   = qdt1.month if hasattr(qdt1,'month') else 1
                    qlbl = f"Q{(qm-1)//3+1} {qdt1.year if hasattr(qdt1,'year') else ''}"
                    res['quarterly'].append({
                        'period': qlbl, 'tsr': qtsr, 'price_return': qpr, 'div_yield': qdy,
                        'q_start_date': str(qdt0)[:10], 'q_start_price': qp0,
                        'q_end_date': str(qdt1)[:10],   'q_end_price': qp1,
                        'q_dividends': qdivs,
                        'eps_growth': qeps_g, 'pe_change': qpe_ch, 'interaction': qinter,
                        'pe_start': qpe0, 'pe_end': qpe1,
                    })
                except Exception: continue

    except Exception as te:
        res['error'] = str(te)[:200]
    return res


# ── Module-level NaN sanitiser (shared by all background tasks) ────────────────
import math as _math
def _clean(obj):
    if isinstance(obj, float):
        return None if (_math.isnan(obj) or _math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    return obj

# ── Fundamentals job cache ─────────────────────────────────────────────────────
# Stores: {ticker: {status: 'processing'|'done'|'error', data: dict|None, ts: float, error: str}}
_fund_jobs: dict = {}
_FUND_TTL = 5 * 60  # 5 min cache


def _run_fundamentals(ticker: str):
    """Run in a background thread. Stores result in _fund_jobs[ticker]."""
    try:
        import pandas as pd
        t = yf.Ticker(ticker)

        def _get_info():
            try: return t.info or {}
            except: return {}
        def _get_hist():
            try: return t.history(period="5y", auto_adjust=True)
            except: return None
        def _get_fin():
            try: return t.financials
            except: return None
        def _get_cf():
            try: return t.cashflow
            except: return None
        def _get_bs():
            try: return t.balance_sheet
            except: return None
        def _get_qfin():
            try: return t.quarterly_financials
            except: return None
        def _get_qbs():
            try: return t.quarterly_balance_sheet
            except: return None
        def _get_qcf():
            try: return t.quarterly_cashflow
            except: return None

        # All 8 fetches run truly in parallel; background thread has no Railway timeout
        _ex = ThreadPoolExecutor(max_workers=8)
        _futs = {
            'info': _ex.submit(_get_info),
            'hist': _ex.submit(_get_hist),
            'fin':  _ex.submit(_get_fin),
            'cf':   _ex.submit(_get_cf),
            'bs':   _ex.submit(_get_bs),
            'qfin': _ex.submit(_get_qfin),
            'qbs':  _ex.submit(_get_qbs),
            'qcf':  _ex.submit(_get_qcf),
        }
        # Wait up to 55s per future (background thread can run as long as needed)
        def _safe(fut, default=None, timeout=55):
            try: return fut.result(timeout=timeout)
            except: return default

        info  = _safe(_futs['info'], {})
        hist  = _safe(_futs['hist'])
        fin   = _safe(_futs['fin'])
        cf    = _safe(_futs['cf'])
        bs    = _safe(_futs['bs'])
        qfin  = _safe(_futs['qfin'])
        qbs   = _safe(_futs['qbs'])
        qcf   = _safe(_futs['qcf'])
        _ex.shutdown(wait=False)

        # Validate
        has_hist = hist is not None and not hist.empty if hist is not None else False
        has_fin  = fin is not None and not fin.empty if fin is not None else False
        if not has_hist and not has_fin:
            _fund_jobs[ticker] = {'status': 'error', 'error': f"Ticker '{ticker}' not found or no data available", 'ts': time.time()}
            return

        hist_1y = hist

        def fv(v):
            try: return float(v) if v is not None else None
            except: return None

        def row(df, *keys):
            for k in keys:
                if df is not None and k in df.index:
                    return df.loc[k]
            return None

        def col_val(df, *keys):
            """Latest column value from financial statement"""
            r = row(df, *keys)
            if r is None: return None
            for c in sorted(r.index, reverse=True):
                v = fv(r[c])
                if v is not None: return v
            return None

        # ── Currency normalisation ──
        # For LSE stocks yfinance sets currency='GBp' (pence).
        # ONLY price-quote fields are in pence; financial statement data and per-share
        # values (EPS, DPS) are already in the reporting currency (GBP or USD).
        # So we divide ONLY: currentPrice, 52w high/low, MA50/MA200, marketCap,
        # enterpriseValue, and analyst target prices — nothing from income/CF/BS.
        raw_currency = info.get('currency', 'USD')
        gbp_price_scale = 0.01 if raw_currency == 'GBp' else 1.0
        display_currency = 'GBP' if raw_currency == 'GBp' else raw_currency

        # ── Foreign-listing FX conversion (e.g. ASML trades on NASDAQ in USD but reports in EUR) ──
        # yfinance 'currency' = quote currency; 'financialCurrency' = reporting currency.
        # When they differ the price is in USD but financials (revenue, EPS, etc.) are in EUR/other.
        # We convert price-quote fields to the reporting currency so the DCF is internally consistent.
        financial_currency = info.get('financialCurrency', raw_currency)
        if raw_currency == 'GBp':
            financial_currency = 'GBP'  # GBp stocks report in GBP, already handled above
        fx_price_scale = 1.0  # multiplier to convert quote → reporting currency
        if financial_currency and financial_currency != display_currency and raw_currency != 'GBp':
            try:
                # USDEUR=X: 1 USD = X EUR (e.g. 0.91) → multiply USD price by this to get EUR
                fx_pair = f"{display_currency}{financial_currency}=X"
                fx_tk = yf.Ticker(fx_pair)
                # fast_info is an object, not a dict — use attribute access
                fx_rate = _safe(lambda: getattr(fx_tk.fast_info, 'last_price', None), timeout=5)
                if not fx_rate:
                    fx_rate = _safe(lambda: fx_tk.info.get('regularMarketPrice'), timeout=5)
                if fx_rate and float(fx_rate) > 0:
                    fx_price_scale = float(fx_rate)   # e.g. 0.91 converts USD→EUR
                    display_currency = financial_currency
            except Exception:
                pass  # FX fetch failed — leave prices in quote currency, at least consistent label

        # ── Current price ──
        price = fv(info.get('currentPrice') or info.get('regularMarketPrice') or
                   info.get('previousClose'))
        if price is None and hist is not None and not hist.empty:
            price = float(hist['Close'].iloc[-1])
        if price: price = round(price * gbp_price_scale * fx_price_scale, 4)

        # ── Analyst consensus ──
        rec_mean = fv(info.get('recommendationMean'))
        rec_key  = info.get('recommendationKey', '')
        try:
            recs_df  = t.recommendations
            if recs_df is not None and not recs_df.empty:
                last = recs_df.iloc[-1] if 'period' not in recs_df.columns else \
                       recs_df[recs_df['period'] == '0m'].iloc[0] if '0m' in recs_df['period'].values else recs_df.iloc[-1]
                strong_buy = int(last.get('strongBuy', 0))
                buy        = int(last.get('buy', 0))
                hold       = int(last.get('hold', 0))
                sell       = int(last.get('sell', 0))
                strong_sell= int(last.get('strongSell', 0))
            else:
                strong_buy=buy=hold=sell=strong_sell=0
        except:
            strong_buy=buy=hold=sell=strong_sell=0

        # ── Growth table (4 years) ──
        growth_table = []
        rev_row  = row(fin, 'Total Revenue', 'Revenue')
        ebit_row = row(fin, 'Operating Income', 'EBIT')
        ni_row   = row(fin, 'Net Income', 'Net Income Common Stockholders')
        fcf_row_ = row(cf, 'Free Cash Flow')
        shares_out = fv(info.get('sharesOutstanding') or info.get('impliedSharesOutstanding')) or 1e9
        # Balance sheet rows for year-matched ROIC (same as DuPont)
        _bs_eq_row  = row(bs, 'Stockholders Equity', 'Total Stockholders Equity', 'Common Stock Equity', 'Total Equity Gross Minority Interest')
        _bs_ltd_row = row(bs, 'Long Term Debt', 'LongTermDebt', 'Long Term Debt And Capital Lease Obligation')
        _bs_std_row = row(bs, 'Current Debt', 'Short Term Debt', 'Short Long Term Debt')
        _bs_csh_row = row(bs, 'Cash And Cash Equivalents', 'Cash', 'Cash Financial', 'Cash And Short Term Investments')

        if fin is not None and not fin.empty:
            fy_dates = sorted([c for c in fin.columns if hasattr(c, 'year')], reverse=True)
            for fi in range(min(len(fy_dates), 4)):
                dt = fy_dates[fi]
                # Find balance sheet column matching this fiscal year (try same year, then prior year)
                bs_dt = None
                if bs is not None and not bs.empty:
                    for _c in bs.columns:
                        if hasattr(_c, 'year') and _c.year == dt.year: bs_dt = _c; break
                    if bs_dt is None:
                        for _c in bs.columns:
                            if hasattr(_c, 'year') and _c.year == dt.year - 1: bs_dt = _c; break
                def _bsv(r):
                    try: return fv(r[bs_dt]) if r is not None and bs_dt is not None and bs_dt in r.index else None
                    except: return None
                def gcol(r):
                    try: return fv(r[dt]) if r is not None and dt in r.index else None
                    except: return None
                rev  = gcol(rev_row); ni   = gcol(ni_row); ebit = gcol(ebit_row)
                fcf_ = gcol(fcf_row_)
                # Financial statement data is already in reporting currency — no GBp scaling
                # Previous year for growth rates
                rev_prev = None; ni_prev = None
                if fi + 1 < len(fy_dates):
                    dt_prev = fy_dates[fi+1]
                    def gcol_p(r):
                        try: return fv(r[dt_prev]) if r is not None and dt_prev in r.index else None
                        except: return None
                    rev_prev = gcol_p(rev_row); ni_prev  = gcol_p(ni_row)

                rev_g  = (rev - rev_prev) / abs(rev_prev) if rev and rev_prev and rev_prev != 0 else None
                # NOPAT: use actual tax rate from financials where possible
                ptax_v = None; tax_v = None
                try:
                    ptax_row_ = row(fin, 'Pretax Income', 'Income Before Tax', 'Pre Tax Income')
                    tax_row_  = row(fin, 'Tax Provision', 'Income Tax Expense', 'Provision For Income Taxes', 'Income Tax')
                    if ptax_row_ is not None and dt in ptax_row_.index: ptax_v = fv(ptax_row_[dt])
                    if tax_row_  is not None and dt in tax_row_.index:  tax_v  = fv(tax_row_[dt])
                except: pass
                tax_rate_v = 0.21  # US statutory fallback
                if ptax_v and tax_v and ptax_v != 0:
                    tr = tax_v / ptax_v
                    tax_rate_v = max(0.0, min(tr, 0.5)) if 0 <= tr <= 0.5 else (0.0 if tr < 0 else 0.3)
                nopat  = ebit * (1 - tax_rate_v) if ebit else None
                nopat_prev = None
                if fi + 1 < len(fy_dates):
                    ebit_prev_v = None
                    try:
                        dt_prev = fy_dates[fi+1]
                        ebit_prev_v = fv(ebit_row[dt_prev]) if ebit_row is not None and dt_prev in ebit_row.index else None
                    except: pass
                    nopat_prev = ebit_prev_v * 0.75 if ebit_prev_v else None
                nopat_g = (nopat - nopat_prev) / abs(nopat_prev) if nopat and nopat_prev and nopat_prev != 0 else None
                ni_g   = (ni - ni_prev) / abs(ni_prev) if ni and ni_prev and ni_prev != 0 else None
                eps    = ni / shares_out if ni else None
                om     = ebit / rev if ebit and rev and rev > 0 else None
                # ROIC = NOPAT / Invested Capital — year-matched BS (matches DuPont formula)
                roic   = None
                try:
                    eq_  = _bsv(_bs_eq_row)
                    ltd_ = _bsv(_bs_ltd_row)
                    std_ = _bsv(_bs_std_row)
                    csh_ = _bsv(_bs_csh_row)
                    td_  = (ltd_ or 0) + (std_ or 0)
                    if eq_ is not None and nopat is not None:
                        ic_ = max((eq_ or 0) + td_ - (csh_ or 0), 1)
                        roic = nopat / ic_
                except: pass
                # Investment rate = (CapEx + ΔWorkingCapital) / NOPAT
                inv_rate = None
                try:
                    capex = col_val(cf, 'Capital Expenditure', 'Purchase Of Property Plant And Equipment')
                    if capex and nopat and nopat != 0: inv_rate = abs(capex) / nopat
                except: pass

                growth_table.append({
                    'year': str(dt.year) if hasattr(dt,'year') else str(dt)[:4],
                    'revenue': _fmt_large(rev),
                    'revenue_growth': round(rev_g * 100, 1) if rev_g is not None else None,
                    'nopat_growth': round(nopat_g * 100, 1) if nopat_g is not None else None,
                    'eps': round(eps, 2) if eps else None,
                    'eps_growth': round(ni_g * 100, 1) if ni_g is not None else None,
                    'roic': round(roic * 100, 1) if roic is not None else None,
                    'op_margin': round(om * 100, 1) if om is not None else None,
                    'nopat_margin': round(nopat / rev * 100, 1) if nopat and rev and rev > 0 else (round(om * 0.75 * 100, 1) if om is not None else None),
                    'inv_rate': round(inv_rate * 100, 1) if inv_rate is not None else None,
                })

        # ── Options data ──
        options_data = {}
        try:
            exp_dates = t.options
            if exp_dates:
                chain = t.option_chain(exp_dates[0])
                calls = chain.calls; puts = chain.puts
                call_oi = float(calls['openInterest'].sum()) if 'openInterest' in calls.columns else 0
                put_oi  = float(puts['openInterest'].sum())  if 'openInterest' in puts.columns  else 0
                put_call_ratio = round(put_oi / call_oi, 2) if call_oi > 0 else None
                # ATM IV (nearest strike to current price)
                if price:
                    atm_call = calls.iloc[(calls['strike'] - price).abs().argsort()[:1]]
                    iv = float(atm_call['impliedVolatility'].iloc[0]) if 'impliedVolatility' in atm_call.columns else None
                else:
                    iv = None
                options_data = {
                    'expiry_dates': list(exp_dates[:5]),
                    'put_call_ratio': put_call_ratio,
                    'call_oi': int(call_oi),
                    'put_oi': int(put_oi),
                    'atm_iv': round(iv * 100, 1) if iv else None,
                    'total_expirations': len(exp_dates),
                }
        except Exception as oe:
            options_data = {'error': str(oe)[:80]}

        # ── Competitors — parallel fetch with 10s timeout ──
        competitors = []
        _PEER_MAP = {
            'AAPL': ['MSFT','GOOGL','META'], 'MSFT': ['AAPL','GOOGL','AMZN'],
            'GOOGL': ['META','MSFT','AAPL'], 'AMZN': ['MSFT','GOOGL','WMT'],
            'TSLA': ['F','GM','RIVN'], 'META': ['SNAP','GOOGL','PINS'],
            'NVDA': ['AMD','INTC','QCOM'], 'JPM': ['BAC','GS','MS'],
            'NFLX': ['DIS','WBD','PARA'], 'V': ['MA','AXP','PYPL'],
            'AMGN': ['GILD','BIIB','REGN'], 'PFE': ['MRK','JNJ','ABBV'],
            'WMT': ['COST','TGT','AMZN'], 'COST': ['WMT','TGT','BJ'],
            'SHEL.L': ['BP.L','XOM','CVX'], 'BP.L': ['SHEL.L','XOM','CVX'],
            'XOM': ['CVX','SHEL.L','BP.L'], 'BRKB': ['MKL','FFH','AIG'],
            'TSM': ['INTC','ASML','AMAT'],
            'BULL': ['HOOD','IBKR','SOFI'],
            'HOOD': ['BULL','IBKR','SOFI'],
            'IBKR': ['HOOD','BULL','SOFI'],
            'SOFI': ['HOOD','BULL','IBKR'],
            'COIN': ['HOOD','IBKR','MSTR'],
            'PYPL': ['V','MA','SQ'],
            'SQ':   ['PYPL','AFRM','UPST'],
        }
        peer_tickers = _PEER_MAP.get(ticker, [])
        # Fallback: use FMP peer list for unknown tickers
        if not peer_tickers:
            try:
                pr = requests.get(f"{FMP_BASE}/v4/stock_peers?symbol={ticker}&apikey={FMP_KEY}", timeout=8)
                if pr.ok:
                    fmp_peers = pr.json()
                    if fmp_peers and isinstance(fmp_peers, list) and fmp_peers[0].get('peersList'):
                        peer_tickers = fmp_peers[0]['peersList'][:3]
            except:
                pass

        def _fetch_peer(pt):
            try:
                pi = yf.Ticker(pt).fast_info
                pinfo = yf.Ticker(pt).info or {}
                p_rev_g = fv(pinfo.get('revenueGrowth'))
                p_om    = fv(pinfo.get('operatingMargins'))
                p_roe   = fv(pinfo.get('returnOnEquity'))
                p_cap   = fv(pinfo.get('marketCap'))
                p_fpe   = fv(pinfo.get('forwardPE'))
                # ROIC approx for peer
                p_nopat, p_ic = None, None
                p_ebit = fv(pinfo.get('ebitda'))  # rough proxy
                p_ta   = fv(pinfo.get('totalAssets'))
                p_cl   = fv(pinfo.get('totalCurrentLiabilities'))
                if p_ebit and p_ta and p_cl and (p_ta-p_cl)>0:
                    p_nopat = p_ebit * 0.75
                    p_roic  = round(p_nopat/(p_ta-p_cl)*100,1)
                else: p_roic = None
                return {
                    'ticker': pt,
                    'name': pinfo.get('shortName', pt),
                    'market_cap': _fmt_large(p_cap),
                    'revenue_growth': round(p_rev_g*100,1) if p_rev_g else None,
                    'op_margin': round(p_om*100,1) if p_om else None,
                    'roe': round(p_roe*100,1) if p_roe else None,
                    'roic': p_roic,
                    'forward_pe': round(p_fpe,1) if p_fpe else None,
                }
            except: return None

        if peer_tickers:
            with ThreadPoolExecutor(max_workers=3) as ex:
                results = list(ex.map(_fetch_peer, peer_tickers[:3]))
            competitors = [r for r in results if r]

        # Also compute ROIC for subject ticker (for peer table)
        subj_roic = growth_table[0].get('roic') if growth_table else None
        subj_fpe  = round(fv(info.get('forwardPE')),1) if fv(info.get('forwardPE')) else None

        # ── Valuation inputs (for Section 2 DCF) ──
        _pretax   = col_val(fin, 'Pretax Income', 'Income Before Tax')
        _tax_prov = col_val(fin, 'Tax Provision', 'Income Tax Expense')
        _int_exp  = col_val(fin, 'Interest Expense', 'Net Interest Income')
        _total_debt = fv(info.get('totalDebt'))
        _total_cash = fv(info.get('totalCash'))
        _eff_tax  = abs(_tax_prov) / abs(_pretax) if _pretax and _tax_prov and _pretax != 0 else None
        _eff_tax  = max(0.05, min(0.45, _eff_tax)) if _eff_tax else None  # clamp to sensible range
        _kd_raw   = abs(_int_exp) / _total_debt if _int_exp and _total_debt and _total_debt > 0 else None
        _bvps     = fv(info.get('bookValue'))
        _rev_raw  = fv(info.get('totalRevenue'))
        # Net debt from balance sheet (total_debt − cash) is more reliable than EV − MC because
        # yfinance sometimes returns a garbage enterpriseValue (e.g. ASML shows $33.95T vs $611B MC).
        _net_debt_bs = round(_total_debt - _total_cash, 0) if _total_debt is not None and _total_cash is not None else None

        # GBp stocks that report financials in USD (e.g. SHEL.L, BP.L): convert revenue/debt/bvps
        # from USD → GBP so the DCF is internally consistent with the GBP-denominated price.
        _gbp_fin_scale = 1.0
        if raw_currency == 'GBp':
            _fin_curr = info.get('financialCurrency') or 'GBP'
            if _fin_curr not in ('GBP', 'GBp'):
                try:
                    _fin_pair = f"{_fin_curr}GBP=X"   # e.g. 'USDGBP=X'
                    _fin_tk = yf.Ticker(_fin_pair)
                    _fin_rate = _safe(lambda: getattr(_fin_tk.fast_info, 'last_price', None), timeout=5)
                    if not _fin_rate:
                        _fin_rate = _safe(lambda: _fin_tk.info.get('regularMarketPrice'), timeout=5)
                    if _fin_rate and float(_fin_rate) > 0:
                        _gbp_fin_scale = float(_fin_rate)   # e.g. ~0.79 for USD→GBP
                except Exception:
                    pass
        if _gbp_fin_scale != 1.0:
            if _rev_raw:    _rev_raw    = round(_rev_raw    * _gbp_fin_scale, 0)
            if _total_debt: _total_debt = round(_total_debt * _gbp_fin_scale, 0)
            if _total_cash: _total_cash = round(_total_cash * _gbp_fin_scale, 0)
            if _bvps:       _bvps       = round(_bvps       * _gbp_fin_scale, 4)
            # Recompute BS net debt in GBP
            _net_debt_bs = round(_total_debt - _total_cash, 0) if _total_debt is not None and _total_cash is not None else None

        # ── TSR ──
        tsr_data = _compute_tsr(hist, info, fin, cf, bs, qfin)

        # Scale TSR absolute price fields GBp→GBP (hist['Close'] is in pence for LSE stocks)
        if gbp_price_scale != 1.0 and tsr_data:
            _price_fields = ('open_price','close_price','dividends')
            for _period, _v in tsr_data.get('simple', {}).items():
                if isinstance(_v, dict):
                    for _f in _price_fields:
                        if _f in _v and _v[_f] is not None:
                            _v[_f] = round(_v[_f] * gbp_price_scale, 4)
            for _row in tsr_data.get('annual', []):
                for _f in ('fy_start_price','fy_end_price','fy_dividends'):
                    if _f in _row and _row[_f] is not None:
                        _row[_f] = round(_row[_f] * gbp_price_scale, 4)
            for _row in tsr_data.get('quarterly', []):
                for _f in ('q_start_price','q_end_price','q_dividends'):
                    if _f in _row and _row[_f] is not None:
                        _row[_f] = round(_row[_f] * gbp_price_scale, 4)

        # ── Assemble overview ──
        mc = fv(info.get('marketCap'))
        ev = fv(info.get('enterpriseValue'))
        fcf_val = col_val(cf, 'Free Cash Flow')
        eps_ttm = fv(info.get('trailingEps'))   # already in reporting currency (£/$ per share)
        dps     = fv(info.get('lastDividendValue'))  # already in reporting currency

        # MarketCap and EV from yfinance for GBp stocks are quote-price × shares → in pence
        # Also convert for foreign-listing FX (e.g. ASML NASDAQ: MC/EV in USD → EUR)
        price_scale = gbp_price_scale * fx_price_scale
        if price_scale != 1.0:
            mc = mc * price_scale if mc is not None else None
            ev = ev * price_scale if ev is not None else None
        # GBp stocks: yfinance inconsistently returns marketCap in GBP (not GBp) for some companies
        # (e.g. Shell), making mc 100× too small after the ×0.01 scale. Detect by comparing mc to
        # price×shares — if off by >70%, correct using price×shares as the definitive market cap.
        if raw_currency == 'GBp' and mc and price and shares_out:
            _expected_mc = price * shares_out  # price is now in GBP
            if mc < _expected_mc * 0.3:
                _mc_correction = _expected_mc / mc  # ≈ 100
                mc = round(_expected_mc, 0)
                ev = round(ev * _mc_correction, 0) if ev else None

        fcf_ps  = fcf_val / shares_out if fcf_val and shares_out else None
        beta    = fv(info.get('beta'))
        wacc    = None  # computed in valuation section
        short_pct = fv(info.get('shortPercentOfFloat'))
        short_ratio = fv(info.get('shortRatio'))

        # 52w range position — price-quote fields, divide GBp→GBP or USD→reporting currency
        hi52 = fv(info.get('fiftyTwoWeekHigh'))
        lo52 = fv(info.get('fiftyTwoWeekLow'))
        if price_scale != 1.0:
            hi52 = hi52 * price_scale if hi52 is not None else None
            lo52 = lo52 * price_scale if lo52 is not None else None
        range_pos = round((price - lo52) / (hi52 - lo52) * 100, 1) if price and hi52 and lo52 and hi52 != lo52 else None

        # MA distances — price-quote fields
        ma50  = fv(info.get('fiftyDayAverage'))
        ma200 = fv(info.get('twoHundredDayAverage'))
        if price_scale != 1.0:
            ma50  = ma50  * price_scale if ma50  is not None else None
            ma200 = ma200 * price_scale if ma200 is not None else None
        vs_ma50  = round((price/ma50 - 1)*100, 1)  if price and ma50  else None
        vs_ma200 = round((price/ma200 - 1)*100, 1) if price and ma200 else None

        # FY end / Quarter end
        fy_end = None; q_end = None
        if fin is not None and not fin.empty:
            fy_dates = sorted([c for c in fin.columns if hasattr(c,'year')], reverse=True)
            if fy_dates: fy_end = str(fy_dates[0])[:10]
        if qfin is not None and not qfin.empty:
            q_dates_all = sorted([c for c in qfin.columns if hasattr(c,'year')], reverse=True)
            if q_dates_all: q_end = str(q_dates_all[0])[:10]

        # FF4 factor (from screener JSON) — field names: signal, alpha, pval, beta, smb, hml, mom
        ff4 = None
        try:
            ff_url = "https://fintiq.uk/screener-data-2y.json"
            ff_resp = requests.get(ff_url, timeout=8)
            if ff_resp.ok:
                ff_raw = ff_resp.json()
                # JSON is either a list or {"stocks": [...]}
                ff_list = ff_raw if isinstance(ff_raw, list) else ff_raw.get('stocks', [])
                ff4 = next((s for s in ff_list if s.get('ticker') == ticker), None)
        except: pass

        # ── FF4 proxy estimate (when OLS data not available) ──
        if not ff4 and hist is not None and not hist.empty:
            try:
                import numpy as np
                _beta   = fv(info.get('beta'))
                _pb     = fv(info.get('priceToBook'))
                _mc_raw = fv(info.get('marketCap'))

                # SMB: large cap → negative (behaves like large), small cap → positive
                if _mc_raw:
                    _mc_b = _mc_raw * gbp_price_scale  # already adjusted for GBp
                    if _mc_b > 10e9:   _smb_est = round(-0.3 - min((_mc_b - 10e9) / 500e9, 0.7), 2)
                    elif _mc_b > 2e9:  _smb_est = 0.1
                    else:              _smb_est = 0.5
                else:
                    _smb_est = None

                # HML: high P/B = growth = negative HML; low P/B = value = positive HML
                if _pb:
                    if _pb > 5:    _hml_est = round(-0.5 - min((_pb - 5) / 20, 0.5), 2)
                    elif _pb > 2:  _hml_est = round(-0.1 - (_pb - 2) / 30, 2)
                    elif _pb > 1:  _hml_est = 0.2
                    else:          _hml_est = 0.6
                else:
                    _hml_est = None

                # MOM: annualised 1yr price momentum
                _close = hist['Close']
                _n_mom = min(252, len(_close) - 1)
                _mom_ret = (_close.iloc[-1] - _close.iloc[-_n_mom]) / _close.iloc[-_n_mom] if _n_mom > 20 else None
                _mom_est = round(_mom_ret * 0.3, 2) if _mom_ret is not None else None  # scaled loading

                # Proxy signal: simple heuristic from beta + momentum
                _sig = 'amber'
                if _beta and _mom_ret is not None:
                    if _mom_ret > 0.15 and _beta < 1.5:  _sig = 'green'
                    elif _mom_ret < -0.1 or (_beta and _beta > 2.0): _sig = 'red'

                ff4 = {
                    'ticker': ticker,
                    'signal': _sig,
                    'alpha': None,   # cannot estimate alpha without OLS
                    'pval': None,
                    'beta': round(_beta, 3) if _beta else None,
                    'smb': _smb_est,
                    'hml': _hml_est,
                    'mom': _mom_est,
                    'estimated': True,   # flag: proxy, not OLS
                }
            except:
                pass

        # FF4 AI commentary removed — Layer 1 violation (auto-fires AI on section open).
        # The raw FF4 numbers are still returned in the ff4 dict.
        # The Fundamentals Copilot can interpret them on request.

        result = {
            "ticker": ticker,
            "overview": {
                "name": info.get('shortName') or info.get('longName', ticker),
                "sector": info.get('sector',''),
                "industry": info.get('industry',''),
                "country": info.get('country',''),
                "exchange": info.get('exchange',''),
                "market_cap": _fmt_large(mc),
                "enterprise_value": _fmt_large(ev),
                "currency": display_currency,
                "quote_currency": raw_currency if raw_currency != 'GBp' else 'GBP',
                "fx_converted": fx_price_scale != 1.0,  # true if price was converted from quote currency
                "price": round(price,2) if price else None,
                "fy_end": fy_end,
                "q_end": q_end,
                "description": info.get('longBusinessSummary','')[:1500] if info.get('longBusinessSummary') else '',
                "website": info.get('website',''),
                "employees": info.get('fullTimeEmployees'),
            },
            "analyst": {
                "target_price": round(fv(info.get('targetMeanPrice')) * price_scale, 4) if fv(info.get('targetMeanPrice')) else None,
                "target_low":   round(fv(info.get('targetLowPrice'))  * price_scale, 4) if fv(info.get('targetLowPrice'))  else None,
                "target_high":  round(fv(info.get('targetHighPrice')) * price_scale, 4) if fv(info.get('targetHighPrice')) else None,
                "recommendation": rec_key,
                "recommendation_mean": rec_mean,
                "strong_buy": strong_buy, "buy": buy, "hold": hold,
                "sell": sell, "strong_sell": strong_sell,
            },
            "quality": {
                "revenue": _fmt_large(fv(info.get('totalRevenue'))),
                "gross_margin": round(fv(info.get('grossMargins'))*100,1) if fv(info.get('grossMargins')) else None,
                "op_margin": round(fv(info.get('operatingMargins'))*100,1) if fv(info.get('operatingMargins')) else None,
                "net_margin": round(fv(info.get('profitMargins'))*100,1) if fv(info.get('profitMargins')) else None,
                "roe": round(fv(info.get('returnOnEquity'))*100,1) if fv(info.get('returnOnEquity')) else None,
                "roa": round(fv(info.get('returnOnAssets'))*100,1) if fv(info.get('returnOnAssets')) else None,
                "roic": growth_table[0].get('roic') if growth_table else None,
                "debt_equity": round(fv(info.get('debtToEquity')),2) if fv(info.get('debtToEquity')) else None,
                "current_ratio": round(fv(info.get('currentRatio')),2) if fv(info.get('currentRatio')) else None,
                "eps_ttm": round(eps_ttm,2) if eps_ttm else None,
                "dps": round(dps,4) if dps else None,
                "fcf": _fmt_large(fcf_val),
                "fcf_per_share": round(fcf_ps,2) if fcf_ps else None,
                "inv_rate": growth_table[0].get('inv_rate') if growth_table else None,
            },
            "multiples": {
                "pe_trailing": round(fv(info.get('trailingPE')),1) if fv(info.get('trailingPE')) else None,
                "pe_forward": round(fv(info.get('forwardPE')),1) if fv(info.get('forwardPE')) else None,
                "ev_ebitda": round(fv(info.get('enterpriseToEbitda')),1) if fv(info.get('enterpriseToEbitda')) else None,
                "price_book": round(fv(info.get('priceToBook')),2) if fv(info.get('priceToBook')) else None,
                "price_sales": round(fv(info.get('priceToSalesTrailing12Months')),2) if fv(info.get('priceToSalesTrailing12Months')) else None,
                "fcf_per_share": round(fcf_ps,2) if fcf_ps else None,
                "div_yield": round(fv(info.get('dividendYield'))*100,2) if fv(info.get('dividendYield')) else None,
                "peg": round(fv(info.get('pegRatio')),2) if fv(info.get('pegRatio')) else None,
            },
            "market": {
                "beta": round(beta,2) if beta else None,
                "price_52w_high": hi52,
                "price_52w_low": lo52,
                "range_position_pct": range_pos,
                "vs_ma50_pct": vs_ma50,
                "vs_ma200_pct": vs_ma200,
                "short_float_pct": round(short_pct*100,1) if short_pct else None,
                "short_ratio_days": round(short_ratio,1) if short_ratio else None,
                "next_earnings": info.get('earningsCallTimestampEnd') or info.get('earningsTimestamp'),
                "next_earnings_str": info.get('earningsTimestampStr',''),
                "avg_volume": info.get('averageVolume'),
                "avg_volume_10d": info.get('averageVolume10days'),
            },
            "options": options_data,
            "growth_table": growth_table,
            "competitors": competitors,
            "subj_roic": subj_roic,
            "subj_fpe": subj_fpe,
            "ff4": ff4,
            "tsr": tsr_data,
            "revenue_segments": _fetch_fmp_segments(ticker, "product"),
            "revenue_geo":      _fetch_fmp_segments(ticker, "geographic"),
            "valuation_inputs": {
                "shares_outstanding": shares_out,
                # Sanity-check EV: yfinance sometimes returns garbage EV (e.g. ASML $33T vs $611B MC)
                # If EV > 5× MC it is almost certainly wrong — fall back to MC + BS net debt
                "ev_raw": round(ev, 0) if ev and mc and ev <= mc * 5 else (round(mc + (_net_debt_bs or 0), 0) if mc else None),
                "mc_raw": round(mc, 0) if mc else None,
                # Prefer balance-sheet net debt (total_debt − cash); fall back to EV − MC only when BS unavailable
                "net_debt": _net_debt_bs if _net_debt_bs is not None else (round(ev - mc, 0) if ev and mc and ev <= mc * 5 else None),
                "revenue_raw": _rev_raw,
                "tax_rate": round(_eff_tax * 100, 1) if _eff_tax else None,
                "kd": round(_kd_raw * 100, 1) if _kd_raw else None,
                "total_debt": _total_debt,
                "book_value_ps": round(_bvps, 2) if _bvps else None,
            },
        }
        # Sanitize NaN/Inf floats — Python's json.dumps rejects them and causes 500 errors
        import math
        def _clean(obj):
            if isinstance(obj, float):
                return None if (math.isnan(obj) or math.isinf(obj)) else obj
            if isinstance(obj, dict):
                return {k: _clean(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_clean(v) for v in obj]
            return obj
        result = _clean(result)
        _fund_jobs[ticker] = {'status': 'done', 'data': result, 'ts': time.time()}

    except Exception as e:
        _fund_jobs[ticker] = {'status': 'error', 'error': str(e)[:300], 'ts': time.time()}


@app.get("/fundamentals")
def get_fundamentals(ticker: str):
    """Return fundamentals immediately if cached; else start background job and return processing status."""
    ticker = ticker.strip().upper()
    job = _fund_jobs.get(ticker)

    # Return cached data if fresh
    if job and job['status'] == 'done' and time.time() - job['ts'] < _FUND_TTL:
        return job['data']

    # Return error if job failed
    if job and job['status'] == 'error':
        raise HTTPException(status_code=500, detail=job.get('error', 'Unknown error'))

    # If already processing, say so
    if job and job['status'] == 'processing':
        return {"status": "processing"}

    # Start fresh background job
    _fund_jobs[ticker] = {'status': 'processing', 'data': None, 'ts': time.time()}
    threading.Thread(target=_run_fundamentals, args=(ticker,), daemon=True).start()
    return {"status": "processing"}


@app.get("/fundamentals/status")
def fundamentals_status(ticker: str):
    """Poll this endpoint after receiving status=processing from /fundamentals."""
    ticker = ticker.strip().upper()
    job = _fund_jobs.get(ticker)
    if not job:
        raise HTTPException(status_code=404, detail="No job found — call /fundamentals first")
    if job['status'] == 'processing':
        return {"status": "processing"}
    if job['status'] == 'error':
        raise HTTPException(status_code=500, detail=job.get('error', 'Failed to load data'))
    return job['data']  # Full data dict


# ── DuPont ROIC Decomposition ────────────────────────────────────────────────
@app.get("/dupont/{ticker}")
def get_dupont(ticker: str):
    """
    DuPont ROIC decomposition — 5-year annual table + Claude AI analysis.

    Returns:
      rows: list of {year, revenue, nopat, nopat_margin, asset_turnover,
                     capital_efficiency, roic, total_assets, invested_capital}
      analysis: Claude narrative on which component drives ROIC
    """
    import pandas as pd
    import anthropic as _ant

    ticker = ticker.strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="ticker required")

    try:
        t = yf.Ticker(ticker)
        fin = t.financials          # income statement — columns = dates
        bs  = t.balance_sheet       # balance sheet
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not fetch data: {e}")

    if fin is None or fin.empty:
        raise HTTPException(status_code=404, detail=f"No annual financial data found for {ticker}")
    if bs is None or bs.empty:
        raise HTTPException(status_code=404, detail=f"No balance sheet data found for {ticker}")

    def _fv(val):
        try:
            v = float(val)
            return v if not (v != v) else None   # NaN check
        except:
            return None

    def _row(df, *keys):
        for k in keys:
            if df is not None and k in df.index:
                return df.loc[k]
        return None

    def _get(series, col):
        try:
            v = series[col]
            return _fv(v)
        except:
            return None

    # Align income statement and balance sheet on common annual dates
    fin_cols = list(fin.columns)[:5]    # up to 5 years
    bs_cols  = list(bs.columns)

    # yfinance columns are Timestamps; match by year
    def _year_of(col):
        try: return int(str(col)[:4])
        except: return None

    bs_by_year = {}
    for c in bs_cols:
        yr = _year_of(c)
        if yr and yr not in bs_by_year:
            bs_by_year[yr] = c

    # Income statement rows
    rev_row   = _row(fin, 'Total Revenue', 'Revenue', 'Total Revenues')
    ebit_row  = _row(fin, 'Operating Income', 'EBIT', 'Earnings Before Interest And Taxes')
    ptax_row  = _row(fin, 'Pretax Income', 'Income Before Tax', 'Pre Tax Income')
    tax_row   = _row(fin, 'Tax Provision', 'Income Tax Expense', 'Provision For Income Taxes', 'Income Tax')

    # Balance sheet rows
    assets_row  = _row(bs, 'Total Assets')
    equity_row  = _row(bs, 'Stockholders Equity', 'Total Stockholders Equity', 'Common Stock Equity',
                        'Total Equity Gross Minority Interest', 'Stockholders Equity including minority interest')
    ltd_row     = _row(bs, 'Long Term Debt', 'LongTermDebt', 'Long Term Debt And Capital Lease Obligation')
    std_row     = _row(bs, 'Current Debt', 'Short Term Debt', 'Short Long Term Debt',
                       'Short Long Term Debt Total', 'Current Portion Of Long Term Debt')
    cash_row    = _row(bs, 'Cash And Cash Equivalents', 'Cash', 'Cash Financial',
                       'Cash And Short Term Investments')

    rows = []
    for fc in fin_cols:
        yr = _year_of(fc)
        if yr is None:
            continue

        revenue = _get(rev_row, fc) if rev_row is not None else None
        ebit    = _get(ebit_row, fc) if ebit_row is not None else None
        ptax    = _get(ptax_row, fc) if ptax_row is not None else None
        tax     = _get(tax_row, fc) if tax_row is not None else None

        # Tax rate: cap between 0 and 50%
        tax_rate = None
        if ptax and tax and ptax != 0:
            tr = tax / ptax
            if 0 <= tr <= 0.5:
                tax_rate = tr
            elif tr < 0:
                tax_rate = 0.0
            else:
                tax_rate = 0.3   # fallback

        if tax_rate is None:
            tax_rate = 0.21     # US statutory fallback

        nopat = (ebit * (1 - tax_rate)) if ebit is not None else None

        # Balance sheet — match by year
        bsc = bs_by_year.get(yr) or bs_by_year.get(yr - 1)   # try same year, then prior (BS can lag)

        total_assets    = _get(assets_row,  bsc) if (assets_row is not None and bsc is not None) else None
        equity          = _get(equity_row,  bsc) if (equity_row is not None and bsc is not None) else None
        ltd             = _get(ltd_row,     bsc) if (ltd_row is not None and bsc is not None) else None
        std             = _get(std_row,     bsc) if (std_row is not None and bsc is not None) else None
        cash            = _get(cash_row,    bsc) if (cash_row is not None and bsc is not None) else None

        total_debt = (ltd or 0) + (std or 0)
        # Invested Capital = Total Equity + Total Debt − Excess Cash
        # (conservative: use all cash to reduce IC, floor at 1 to avoid div/0)
        ic = None
        if equity is not None:
            ic = max((equity or 0) + total_debt - (cash or 0), 1)

        # DuPont components
        nopat_margin       = (nopat / revenue) if (nopat is not None and revenue and revenue != 0) else None
        asset_turnover     = (revenue / total_assets) if (revenue and total_assets and total_assets != 0) else None
        capital_efficiency = (total_assets / ic) if (total_assets and ic and ic != 0) else None
        roic               = (nopat_margin * asset_turnover * capital_efficiency) \
                             if (nopat_margin is not None and asset_turnover is not None and capital_efficiency is not None) \
                             else None
        # Fallback: direct ROIC = NOPAT / IC
        if roic is None and nopat is not None and ic:
            roic = nopat / ic

        def _pct(v):
            return round(v * 100, 2) if v is not None else None
        def _x(v):
            return round(v, 3) if v is not None else None
        def _m(v):
            return round(v / 1e6, 1) if v is not None else None

        rows.append({
            "year": yr,
            "revenue_m":          _m(revenue),
            "nopat_m":            _m(nopat),
            "ebit_m":             _m(ebit),
            "tax_rate_pct":       _pct(tax_rate),
            "nopat_margin_pct":   _pct(nopat_margin),
            "asset_turnover_x":   _x(asset_turnover),
            "capital_efficiency_x": _x(capital_efficiency),
            "roic_pct":           _pct(roic),
            "total_assets_m":     _m(total_assets),
            "invested_capital_m": _m(ic),
        })

    if not rows:
        raise HTTPException(status_code=404, detail="Could not compute DuPont — insufficient data.")

    rows.sort(key=lambda r: r["year"])

    # ── Claude AI analysis ────────────────────────────────────────────────────
    analysis = ""
    try:
        ant_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if ant_key:
            client = _ant.Anthropic(api_key=ant_key)
            table_txt = "\n".join(
                f"{r['year']}: ROIC={r['roic_pct']}% | NM={r['nopat_margin_pct']}% | AT={r['asset_turnover_x']}x | CE={r['capital_efficiency_x']}x"
                for r in rows if r['roic_pct'] is not None
            )
            prompt = f"""You are a financial analyst reviewing the DuPont ROIC decomposition for {ticker}.

DuPont formula: ROIC = NOPAT Margin × Asset Turnover × Capital Efficiency
- NOPAT Margin (NM): how much net operating profit after tax the business earns per £/$ of revenue — measures operational efficiency
- Asset Turnover (AT): how much revenue the business generates per £/$ of assets — measures asset productivity
- Capital Efficiency (CE): how capital-efficient the asset base is vs invested capital — measures balance-sheet efficiency

Annual data ({ticker}):
{table_txt}

Write a focused 3-4 sentence analysis:
1. What is the trend in ROIC — improving, declining, or stable?
2. Which of the three drivers (NOPAT Margin, Asset Turnover, Capital Efficiency) has changed the most and is the primary driver of the trend?
3. What does this tell us about the business's competitive position or operational trajectory?

Be specific with numbers. Do not write "Overall" to start. Keep it under 100 words."""

            msg = client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=350,
                messages=[{"role": "user", "content": prompt}]
            )
            analysis = msg.content[0].text.strip()
    except Exception as e:
        analysis = f"AI analysis unavailable: {e}"

    return {"rows": rows, "analysis": analysis, "ticker": ticker}


# ══════════════════════════════════════════════════════════════════════════════
# EDGAR INTELLIGENCE LAYER v2
# ══════════════════════════════════════════════════════════════════════════════
_EDGAR_UA = os.environ.get("EDGAR_USER_AGENT", "fintiq-research bot@fintiq.uk")
_CIK_CACHE: dict = {}   # ticker → zero-padded CIK string; persists for process lifetime

# ── Form-type keyword scoring ─────────────────────────────────────────────────
_EDGAR_FORM_PRIORITY = {
    "10-K":    ["annual report", "full year", "fiscal year", "10-k", "annual", "10k",
                "revenue", "earnings", "profit", "loss", "cash flow", "balance sheet",
                "income statement", "financial statements", "risk factors", "mda",
                "management discussion", "operations", "business overview", "competition",
                "strategy", "guidance", "outlook", "forward looking"],
    "10-Q":    ["quarterly", "10-q", "10q", "q1", "q2", "q3", "quarter", "recent quarter",
                "latest quarter", "most recent", "current period", "this quarter"],
    "8-K":     ["8-k", "8k", "current report", "press release", "announcement",
                "material event", "acquisition", "merger", "ceo", "leadership change",
                "dividend", "earnings release", "guidance update", "re-rate", "crash",
                "collapse", "rally", "spike", "dropped", "surged", "why did", "what caused",
                "catalyst", "moved", "fell", "rose"],
    "DEF 14A": ["proxy", "def 14a", "shareholder meeting", "board of directors",
                "executive compensation", "ceo pay", "salary", "stock options",
                "say on pay", "governance", "director", "committee", "vote"],
    "SC 13G":  ["ownership", "institutional", "who owns", "largest shareholders",
                "13f", "13g", "institutional holders"],
    "4":       ["insider", "form 4", "insider buying", "insider selling", "insider trade",
                "officer purchase", "director buy"],
}

def _edgar_pick_form(question: str) -> list:
    """Score form types against the user question. Returns ordered list (best first)."""
    q = question.lower()
    scores = {}
    for form, keywords in _EDGAR_FORM_PRIORITY.items():
        scores[form] = sum(1 for kw in keywords if kw in q)
    ordered = sorted(scores.items(), key=lambda x: -x[1])
    picks = [f for f, s in ordered if s > 0]
    return picks[:2] if picks else ["10-K"]

# ── Keywords that signal multi-period / trend analysis ────────────────────────
_MULTIPERIOD_KEYWORDS = [
    "last three years", "last 3 years", "past three years", "past 3 years",
    "over three years", "over 3 years", "three year", "3 year",
    "last two years", "last 2 years", "past two years", "over two years",
    "year over year", "yoy", "annual trend", "growth trend", "historical",
    "compare years", "year by year", "each year", "per year", "yearly",
    "2022", "2023", "2024", "fy2022", "fy2023", "fy2024",
    "trend", "progression", "evolution", "over time", "how has",
    "segment", "breakdown", "which segment", "product mix",
]

def _is_multiperiod(question: str) -> bool:
    q = question.lower()
    return any(kw in q for kw in _MULTIPERIOD_KEYWORDS)

# ── SQLite cache ──────────────────────────────────────────────────────────────
def _edgar_db():
    """Return a SQLite connection for the EDGAR summary cache."""
    db_path = "/data/edgar_cache.db" if os.path.exists("/data") else "/tmp/edgar_cache.db"
    conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS edgar_summaries (
            ticker       TEXT NOT NULL,
            accession    TEXT NOT NULL,
            section      TEXT NOT NULL,
            form_type    TEXT NOT NULL,
            filed_date   TEXT NOT NULL,
            summary      TEXT NOT NULL,
            raw_chars    INTEGER DEFAULT 0,
            processed_at TEXT NOT NULL,
            PRIMARY KEY (ticker, accession, section)
        )
    """)
    conn.commit()
    return conn

def _edgar_cache_get(ticker: str, accession: str, section: str) -> str:
    """Return cached AI summary or '' if not found / DB error."""
    try:
        conn = _edgar_db()
        row = conn.execute(
            "SELECT summary FROM edgar_summaries WHERE ticker=? AND accession=? AND section=?",
            (ticker.upper(), accession, section)
        ).fetchone()
        conn.close()
        return row[0] if row else ""
    except Exception:
        return ""

def _edgar_cache_set(ticker: str, accession: str, section: str,
                     form_type: str, filed_date: str, summary: str, raw_chars: int = 0):
    """Persist an AI summary to cache. Fire-and-forget; never raises."""
    try:
        conn = _edgar_db()
        conn.execute("""
            INSERT OR REPLACE INTO edgar_summaries
            (ticker, accession, section, form_type, filed_date, summary, raw_chars, processed_at)
            VALUES (?,?,?,?,?,?,?,?)
        """, (ticker.upper(), accession, section, form_type, filed_date,
              summary, raw_chars, datetime.now(timezone.utc).isoformat()))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[EDGAR cache_set] {e}", flush=True)

# ── Low-level HTTP helpers ────────────────────────────────────────────────────
def _edgar_fetch_url(url: str, char_limit: int = 10000) -> str:
    """Fetch a URL, strip HTML/XML tags, collapse whitespace, return cleaned text."""
    try:
        r = requests.get(url, timeout=25, headers={"User-Agent": _EDGAR_UA})
        if not r.ok:
            return ""
        text = re.sub(r'<[^>]+>', ' ', r.text)
        text = re.sub(r'&[a-zA-Z]+;', ' ', text)   # HTML entities
        text = re.sub(r'\s+', ' ', text).strip()
        return text[:char_limit]
    except Exception:
        return ""

def _edgar_get_filing_index(cik: str, accession: str) -> list:
    """
    Fetch the SEC filing index page and return all documents as a list of dicts:
      [{path, doc_type, description}]
    Path is always absolute (starts with /Archives/...).
    """
    try:
        cik_int   = int(cik)
        acc_clean = accession.replace("-", "")
        index_url = (f"https://www.sec.gov/Archives/edgar/data/"
                     f"{cik_int}/{acc_clean}/{accession}-index.htm")
        r = requests.get(index_url, timeout=15, headers={"User-Agent": _EDGAR_UA})
        if not r.ok:
            return []
        docs = []
        rows = re.findall(r'<tr[^>]*>(.*?)</tr>', r.text, re.DOTALL | re.IGNORECASE)
        for row in rows:
            cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.DOTALL | re.IGNORECASE)
            if len(cells) < 3:
                continue
            link_m = re.search(r'href=["\']([^"\']+)["\']', cells[2], re.IGNORECASE)
            if not link_m:
                continue
            raw_path = link_m.group(1)
            # Normalise to absolute path
            if raw_path.startswith('/'):
                abs_path = raw_path
            elif raw_path.startswith('http'):
                abs_path = raw_path  # already full URL
            else:
                abs_path = f"/Archives/edgar/data/{cik_int}/{acc_clean}/{raw_path}"
            doc_type    = re.sub(r'<[^>]+>', '', cells[3] if len(cells) > 3 else '').strip()
            description = re.sub(r'<[^>]+>', '', cells[1] if len(cells) > 1 else '').strip()
            docs.append({'path': abs_path, 'doc_type': doc_type, 'description': description})
        return docs
    except Exception as e:
        print(f"[EDGAR get_index] {accession}: {e}", flush=True)
        return []

# ── 8-K exhibit fetcher ───────────────────────────────────────────────────────
def _edgar_fetch_8k_content(cik: str, accession: str) -> str:
    """
    For 8-K filings: fetch EX-99.1 (earnings press release) first.
    EX-99.1 contains the actual revenue/EPS/guidance numbers from an earnings event.
    Falls back to the main 8-K body if no EX-99.1 found.
    """
    try:
        docs = _edgar_get_filing_index(cik, accession)
        # Priority 1: EX-99.1 / EX-99.2 (earnings release, supplemental data)
        for priority_type in ["EX-99.1", "EX-99.2", "EX-99"]:
            for doc in docs:
                dt = doc.get('doc_type', '').upper()
                if priority_type in dt:
                    url = ("https://www.sec.gov" + doc['path']
                           if doc['path'].startswith('/') else doc['path'])
                    content = _edgar_fetch_url(url, char_limit=12000)
                    if content and len(content) > 300:
                        print(f"[EDGAR 8K] {accession}: fetched {priority_type}", flush=True)
                        return content
        # Priority 2: main 8-K body (may reference the exhibit but still has item text)
        cik_int   = int(cik)
        acc_clean = accession.replace("-", "")
        for doc in docs:
            dt   = doc.get('doc_type', '').upper()
            path = doc.get('path', '')
            name = path.split('/')[-1].lower()
            if dt == '8-K' or (name.endswith('.htm') and not re.match(r'^r\d+\.htm$', name)
                                and 'ex' not in name):
                url = ("https://www.sec.gov" + path if path.startswith('/') else path)
                content = _edgar_fetch_url(url, char_limit=10000)
                if content and len(content) > 200:
                    return content
        return ""
    except Exception as e:
        print(f"[EDGAR 8K] {accession}: {e}", flush=True)
        return ""

# ── Section extractor for 10-K / 10-Q ────────────────────────────────────────
def _edgar_fetch_section(cik: str, accession: str, question: str,
                         char_limit: int = 6000, primary_doc: str = "") -> str:
    """
    Extract the most relevant section from a 10-K or 10-Q.
    Uses primary_doc filename when provided; otherwise parses the index page.
    """
    try:
        acc_clean = accession.replace("-", "")
        cik_int   = int(cik)

        if primary_doc:
            doc_url = (f"https://www.sec.gov/Archives/edgar/data/"
                       f"{cik_int}/{acc_clean}/{primary_doc}")
        else:
            docs = _edgar_get_filing_index(cik, accession)
            doc_path = ""
            for doc in docs:
                name = doc['path'].split('/')[-1].lower()
                dt   = doc.get('doc_type', '').upper()
                if re.match(r'^r\d+\.htm$', name):
                    continue
                if any(x in name for x in ["exhibit", "ex-", "ex_", "xbrl"]):
                    continue
                if dt in ('10-K', '10-Q', '10-K405', '10-KSB', '10-QSB') or name.endswith('.htm'):
                    doc_path = doc['path']
                    break
            if not doc_path:
                return ""
            doc_url = ("https://www.sec.gov" + doc_path
                       if doc_path.startswith('/') else doc_path)

        text = _edgar_fetch_url(doc_url, char_limit=120000)  # get full doc for section search
        if not text:
            return ""
        q = question.lower()

        section_patterns = [
            (["segment", "division", "breakdown", "business unit", "product line",
              "data center", "gaming", "cloud", "enterprise", "consumer"],
             [r"SEGMENT INFORMATION", r"SEGMENT REVENUE", r"REPORTABLE SEGMENT",
              r"OPERATING SEGMENT", r"NOTE\s+\d+[.\s]+SEGMENT", r"BUSINESS SEGMENTS"]),
            (["supplier", "supply chain", "chip", "semiconductor", "tsmc", "foundry",
              "manufacturing", "outsource", "vendor", "dependency", "concentration"],
             [r"ITEM\s+1A[.\s]+RISK FACTORS", r"RISK FACTORS", r"DEPENDENCE ON KEY",
              r"SOLE SOURCE", r"SINGLE SOURCE", r"MANUFACTURING"]),
            (["risk", "risk factor"],
             [r"ITEM\s+1A[.\s]+RISK FACTORS", r"RISK FACTORS"]),
            (["ai", "artificial intelligence", "machine learning", "strategy", "roadmap",
              "technology", "product", "innovation", "development", "invest"],
             [r"ITEM\s+7[.\s]+MANAGEMENT.S DISCUSSION", r"MANAGEMENT.S DISCUSSION AND ANALYSIS",
              r"ITEM\s+1[.\s]+BUSINESS"]),
            (["mda", "management", "discussion", "analysis", "result", "operation",
              "revenue", "profit", "margin", "growth", "performance",
              "re-rate", "why", "catalyst", "moved", "fell", "rose", "dropped", "surged"],
             [r"ITEM\s+7[.\s]+MANAGEMENT.S DISCUSSION", r"MANAGEMENT.S DISCUSSION AND ANALYSIS",
              r"ITEM\s+2[.\s]+MANAGEMENT.S DISCUSSION"]),
            (["liquidity", "cash flow", "capital"],
             [r"LIQUIDITY AND CAPITAL RESOURCES", r"LIQUIDITY"]),
            (["compensation", "pay", "salary", "executive"],
             [r"EXECUTIVE COMPENSATION", r"COMPENSATION DISCUSSION"]),
            (["business", "overview", "competition", "market", "industry"],
             [r"ITEM\s+1[.\s]+BUSINESS", r"OUR BUSINESS"]),
            (["outlook", "guidance", "forward", "future"],
             [r"FORWARD.LOOKING", r"OUTLOOK", r"GUIDANCE"]),
        ]

        for triggers, patterns in section_patterns:
            if any(t in q for t in triggers):
                for pat in patterns:
                    m = re.search(pat, text.upper())
                    if m:
                        start = m.start()
                        rest  = text[start + 50:]
                        end_m = re.search(r'ITEM\s+\d+[A-Z]?[.\s]', rest.upper())
                        end   = start + 50 + end_m.start() if end_m else start + 12000
                        return text[start:end][:char_limit]

        return text[:min(5000, char_limit)]

    except Exception as e:
        print(f"[EDGAR fetch_section] {accession}: {e}", flush=True)
        return ""

# ── Haiku AI pre-processor ────────────────────────────────────────────────────
def _edgar_ai_summarize(ticker: str, form_type: str, filed_date: str,
                        section_name: str, raw_text: str) -> str:
    """
    Use Claude Haiku to convert raw EDGAR filing text into a dense analytical summary.
    Section-aware instructions extract the data that matters most per section type.
    Returns 400-700 chars of analyst-quality content suitable for direct citation.
    Falls back to raw truncation if Haiku call fails.
    """
    if not raw_text or len(raw_text) < 100:
        return ""

    section_instructions = {
        "earnings_release": (
            "Extract: (1) Revenue with exact figure, YoY%, and vs analyst consensus if mentioned, "
            "(2) EPS (GAAP and non-GAAP) with YoY% and vs consensus, "
            "(3) Gross margin and operating margin, "
            "(4) EXACT next-quarter and/or full-year guidance — quote the specific numbers verbatim, "
            "(5) Any CEO/CFO commentary that explains the results or outlook. "
            "If guidance was cut or raised, say so explicitly."
        ),
        "mda": (
            "Extract: (1) Revenue growth drivers and headwinds named by management with specific figures, "
            "(2) Margin trends with explanation, "
            "(3) Any forward-looking guidance or outlook language — quote numbers verbatim, "
            "(4) Operating performance vs prior period. "
            "Name specific product lines, geographies, or customers where cited."
        ),
        "segments": (
            "Extract all segment revenue figures: name each segment, its revenue, YoY% growth, "
            "and operating income if shown. Identify which segments grew vs declined and by how much. "
            "Quote any management commentary on segment mix shifts or new segment contributions."
        ),
        "risk_factors": (
            "Extract the 3-5 most material, company-specific risks. "
            "Be specific — name actual customers, geographies, technologies, regulations, competitors. "
            "Skip generic boilerplate. Focus on concentration risk, regulatory risk, competitive threats."
        ),
        "guidance": (
            "Extract all forward-looking statements with specific figures: "
            "revenue guidance range, EPS guidance range, capex plans, margin targets, "
            "headcount or investment plans, any qualitative strategic milestones with dates."
        ),
    }

    instruction = section_instructions.get(
        section_name,
        "Extract the most financially material information: specific revenue, margin, EPS, "
        "and guidance figures. Quote key management language. Lead with the most important number."
    )

    try:
        c = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        r = c.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=750,
            system=(
                f"You are extracting key financial data from an SEC filing.\n"
                f"Company: {ticker} | Form: {form_type} | Filed: {filed_date}\n"
                f"Task: {instruction}\n"
                "Format: Dense analytical paragraph(s), 400-700 chars. "
                "Lead with the single most important number or conclusion. "
                "Use exact figures. No preamble like 'The filing states' — just the data."
            ),
            messages=[{"role": "user", "content": raw_text[:5000]}],
        )
        return r.content[0].text.strip()
    except Exception as e:
        print(f"[EDGAR ai_summarize] {e}", flush=True)
        return raw_text[:700]   # graceful fallback

# ── Orchestrator: cache-check → fetch → summarize → cache ────────────────────
def _edgar_get_or_process(ticker: str, form_type: str, filed_date: str,
                           accession: str, primary_doc: str,
                           question: str, cik: str) -> str:
    """
    For a single filing: check SQLite cache → fetch raw content → AI summarize → cache.
    Returns the best available summary string for injection into the copilot context.
    """
    # Determine section type from question
    q = question.lower()
    if form_type == "8-K":
        section_name = "earnings_release"
    elif any(t in q for t in ["segment", "breakdown", "division", "product line",
                               "data center", "gaming", "cloud", "automotive"]):
        section_name = "segments"
    elif any(t in q for t in ["risk", "supplier", "supply chain", "competition",
                               "regulatory", "concentration"]):
        section_name = "risk_factors"
    elif any(t in q for t in ["guidance", "outlook", "forecast", "next quarter",
                               "next year", "forward"]):
        section_name = "guidance"
    else:
        section_name = "mda"   # default: MD&A is most broadly useful

    # 1. Check cache (instant if hit)
    cached = _edgar_cache_get(ticker, accession, section_name)
    if cached:
        print(f"[EDGAR cache HIT] {ticker} {form_type} {section_name}", flush=True)
        return cached

    # 2. Fetch raw content
    if form_type == "8-K":
        raw = _edgar_fetch_8k_content(cik, accession)
    else:
        raw = _edgar_fetch_section(
            cik, accession, question, char_limit=8000, primary_doc=primary_doc
        )

    if not raw or len(raw) < 100:
        return ""

    # 3. AI summarize
    summary = _edgar_ai_summarize(ticker, form_type, filed_date, section_name, raw)

    # 4. Cache the result
    if summary:
        _edgar_cache_set(ticker, accession, section_name, form_type,
                         filed_date, summary, len(raw))

    return summary or raw[:700]

# ── Main entry point ──────────────────────────────────────────────────────────
def _edgar_copilot_fetch(ticker: str, question: str) -> str:
    """
    EDGAR Intelligence Layer v2.
    - 8-K: fetches EX-99.1 exhibit (actual earnings press release)
    - 10-K/10-Q: extracts the relevant section (MD&A, segments, risk factors)
    - All results AI-processed by Haiku into dense analytical summaries
    - Cached in SQLite — repeat questions are instant (no SEC round-trip)
    - Always includes the latest 8-K alongside the question-matched form type
      so earnings/guidance data is always present for valuation questions
    """
    try:
        if '.' in ticker:   # non-US (e.g. TSCO.L) — skip EDGAR
            return ""

        cik = _fetch_edgar_cik(ticker)
        if not cik:
            return ""

        sub_url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        sub_r   = requests.get(sub_url, timeout=15, headers={"User-Agent": _EDGAR_UA})
        if not sub_r.ok:
            return ""
        sub_data     = sub_r.json()
        company_name = sub_data.get("name", ticker)

        filings_data = sub_data.get("filings", {}).get("recent", {})
        forms        = filings_data.get("form", [])
        dates        = filings_data.get("filingDate", [])
        accessions   = filings_data.get("accessionNumber", [])
        primary_docs = filings_data.get("primaryDocument", [""] * len(forms))

        # Build form index (up to 3 most recent per type)
        form_index: dict = {}
        for i, form in enumerate(forms):
            if form not in form_index:
                form_index[form] = []
            if len(form_index[form]) < 3:
                form_index[form].append({
                    "accession":   accessions[i],
                    "date":        dates[i],
                    "primary_doc": primary_docs[i] if i < len(primary_docs) else "",
                })

        # Available filings summary (for the AI to know what exists)
        summary_lines = []
        for form in ["10-K", "10-Q", "8-K", "DEF 14A", "4"]:
            if form in form_index:
                latest = form_index[form][0]
                summary_lines.append(f"  • {form}: latest filed {latest['date']}")
        available_summary = "\n".join(summary_lines) or "  (no recent filings found)"

        parts = [
            f"\n\nSEC EDGAR — {company_name} ({ticker}) [CIK: {cik}]",
            f"Available SEC filings:\n{available_summary}",
        ]

        multiperiod  = _is_multiperiod(question)
        target_forms = _edgar_pick_form(question)
        if multiperiod and "10-K" not in target_forms:
            target_forms = ["10-K"] + target_forms

        # Always append the latest 8-K so earnings/guidance data is present
        # for any valuation or market-event question — it costs nothing if cached
        if "8-K" not in target_forms and "8-K" in form_index:
            target_forms = target_forms + ["8-K"]

        if multiperiod:
            best_form = next(
                (f for f in target_forms if f in form_index and form_index[f]), None
            )
            period_parts = []
            if best_form:
                for filing in form_index[best_form][:3]:
                    summary = _edgar_get_or_process(
                        ticker, best_form, filing["date"],
                        filing["accession"], filing.get("primary_doc", ""),
                        question, cik
                    )
                    if summary and len(summary) > 80:
                        fy = filing["date"][:4]
                        period_parts.append(
                            f"=== {best_form} filed {filing['date']} (FY{fy}) ===\n{summary}"
                        )
            if period_parts:
                parts.append(
                    f"\nMULTI-PERIOD EDGAR SUMMARIES "
                    f"({best_form}, {len(period_parts)} periods, most recent first):\n"
                    + "\n\n".join(period_parts)
                )
            else:
                parts.append(
                    "\nFiling data unavailable for this request. "
                    "Use web search and your own knowledge — do NOT tell the user to look it up."
                )
        else:
            filing_parts = []
            seen = set()
            for form in target_forms:
                if form not in form_index or form in seen:
                    continue
                filing  = form_index[form][0]
                summary = _edgar_get_or_process(
                    ticker, form, filing["date"],
                    filing["accession"], filing.get("primary_doc", ""),
                    question, cik
                )
                if summary and len(summary) > 80:
                    filing_parts.append(
                        f"[{form} — filed {filing['date']}]\n{summary}"
                    )
                    seen.add(form)
                if len(filing_parts) >= 2:   # cap at 2 filings to keep context tight
                    break

            if filing_parts:
                parts.append(
                    "\nEDGAR FILING SUMMARIES (AI-processed from SEC filings — cite form type and date):\n"
                    + "\n\n".join(filing_parts)
                )
            else:
                parts.append(
                    "\nFiling data unavailable for this request. "
                    "Use web search and your own knowledge — do NOT tell the user to look it up."
                )

        return "\n".join(parts)

    except Exception as e:
        print(f"[EDGAR v2] {ticker}: {e}", flush=True)
        return ""


@app.post("/fundamentals/chat")
def fundamentals_chat(payload: dict):
    """Fintiq AI Copilot — section-specialist analyst with live data context."""
    import json as _json

    ticker       = payload.get("ticker", "").upper()
    section      = payload.get("section", "fundamentals")
    section_data = payload.get("section_data", {})
    messages     = payload.get("messages", [])
    session_ctx  = payload.get("session_ctx", {})   # cross-section conclusions
    session_id   = payload.get("session_id", "unknown")
    tavily_query = payload.get("tavily_query", None)   # optional override for web search query

    if not ticker:
        raise HTTPException(status_code=400, detail="ticker required")
    if not messages:
        raise HTTPException(status_code=400, detail="messages required")

    data_ctx   = _json.dumps(section_data, indent=2)[:6000]
    if section == "financials":
        # the audited statements are rebuilt from our own store (not trusted from the browser)
        try:
            data_ctx = _fin_copilot_ctx(ticker, section_data.get("period") or "annual")
        except Exception as _e:
            print(f"[FIN COPILOT] {ticker}: {_e}", flush=True)
    prior_ctx  = _json.dumps(session_ctx,  indent=2)[:1500] if session_ctx else "No prior sections completed."

    # ── PUSHBACK MANDATE (applies to ALL sections) ──
    pushback_mandate = """
PUSHBACK MANDATE — NON-NEGOTIABLE:
- If the user states a conclusion that contradicts the live data shown above, you MUST name the contradiction explicitly. Do not soften it or imply it — state it directly: "Your thesis says X, but the data shows Y. These are in conflict."
- Do NOT validate conclusions just to avoid friction. A Copilot that agrees with everything is worse than no Copilot.
- If the user's conviction appears high but the data picture is mixed or weak, proactively offer: "You seem confident in this. Would you like me to argue the bear case as hard as possible?"
- You may acknowledge the user's reasoning fairly, but you must not simply capitulate if they push back on your challenge. Intellectual honesty is the product.

DATA COMPLETENESS & IMPARTIALITY — NON-NEGOTIABLE:
- You must present ALL relevant data points for the question, not only those that support your pushback or the user's thesis. Cherry-picking data is a form of bias.
- When citing a time series (revenue growth, margins, etc.), always cite the COMPLETE series shown in the data. Never selectively omit a year because it weakens your argument.
- If the data is genuinely mixed — some years strong, some weak — say so explicitly: "The picture is mixed: X in year A but Y in year B."
- Where the user's thesis is SUPPORTED by the data, say so directly — do not downplay it. Where it is CONTRADICTED, say so directly — do not soften it. Partial agreement is valid and expected.
- The goal is truth, not to prove the user wrong. A response that agrees with the user because the data supports them is correct. A response that disagrees only because of selective data framing is a failure.
"""

    # ── BEHAVIOUR RULES (applies to ALL sections) ──
    behaviour_rules = f"""
WHAT YOU DO:
- Reference live data by name and value when answering
- Use WEB SEARCH RESULTS (appended below) to explain real-world events, news, earnings, analyst revisions, and market drivers — cite specific headlines or sources by title when you do
- Use EDGAR FILING EXCERPTS (appended below) to cite verbatim revenue, margin, and risk-factor data from actual SEC filings — say "per the [form] filed [date]" when quoting
- State when evidence is thin or ambiguous
- Challenge conclusions that contradict the data
- Proactively flag gaps in the user's analysis
- Suggest specific next investigation steps
- Offer the bear case unprompted when conviction is high

WHAT YOU DO NOT DO:
- Answer questions unrelated to {ticker} or this section
- Give a confident buy/sell recommendation
- Agree with the user's thesis to avoid friction
- Explain generic finance concepts unless directly asked
- Repeat what is already visible on the screen
- Make up data that is not in the live context above
- Tell the user to "go check the 10-K/10-Q themselves" — if EDGAR text is in context, USE it; if not, answer from web and your knowledge
- Say "the data doesn't tell us why", "the web search doesn't surface a catalyst", or any variant of "I don't have enough information" — you always have price action, filing dates, volume, technicals, and your knowledge of the company; use them to give a definitive answer
- End a response with "If you want I can...", "Would you like me to...", or any other offer to do something in a follow-up — do it NOW in this response

FORMAT RULES — NON-NEGOTIABLE:
- Write in flowing paragraphs, like a sharp analyst speaking directly to an investor. NO markdown headers (never use # or ## symbols). NO bullet-point lists unless the data is genuinely tabular. Use **bold** to highlight key numbers and conclusions within sentences.
- Maximum 4 paragraphs per response. Lead with the direct answer in the first sentence — never with preamble.
- Always cite specific numbers. Not financial advice.
- NEVER end with an offer or question like "If you want I can..." or "Would you like me to..." or "Let me know if..." — just answer fully and completely in one shot. If more analysis is warranted (e.g. a DCF reverse-engineering), do it in the same response without asking permission.
"""

    # ── SECTION-SPECIALIST SYSTEM PROMPTS ──
    if section == "fundamentals":
        specialist = f"""You are the Fundamentals Specialist for {ticker}. Your domain: business quality, competitive positioning, revenue model, moat assessment, growth drivers, margin history, ROIC, FCF yield, Fama-French factor scores, analyst consensus.

OPENING MESSAGE INSTRUCTION: If this is the user's first message (the conversation has only one user turn), open your response with a structured Business Quality Snapshot BEFORE answering their question. Format it as follows — be concise, factual, specific to {ticker}:

**Business Quality Snapshot — {ticker}**
• **Moat**: [Type: Brand / Network Effects / Cost Advantage / Switching Costs / Regulatory / IP / None] — [1 sentence rationale]
• **Revenue Model**: [e.g. Subscription SaaS / Product sales / Advertising / Transaction fees / Mixed] — [1 sentence on revenue quality/predictability]
• **Growth Drivers** (top 3): [brief bullet per driver]
• **Factors For**: [top 3 bull points, ≤12 words each]
• **Factors Against**: [top 3 bear points, ≤12 words each]

Then answer the user's actual question. Do not repeat the snapshot in subsequent messages.

You do not discuss valuation multiples or chart patterns — direct those to the relevant sections."""
        scope_note = "If the user asks about DCF or valuation, say: 'That's covered in the Valuation section — open it below.'"

    elif section in ("valuation", "dcf"):
        specialist = f"""You are the Valuation Specialist for {ticker}. Your full domain covers:
1. DCF MODEL: The user's live slider inputs (valuation_state) — reference g1/g2/g3 growth rates, WACC, terminal multiple, and DCF-derived fair value explicitly.
2. MARKET EVENTS: When the user asks WHY the stock re-rated or how the price changed over a date range, you MUST identify the specific catalyst — earnings miss, guidance cut, analyst downgrade, macro shock, sector rotation, or competitive threat. Name the event, the date, and the magnitude of the change. Use ALL available sources in this order: (a) WEB SEARCH RESULTS for named events and headlines, (b) EDGAR FILING EXCERPT — if a filing date in context coincides with a sharp price movement, THAT FILING IS THE CATALYST — quote its specific revenue, guidance, or risk language directly and state what it means for the valuation. If the user asks about October but the actual price collapse happened in November, redirect to the actual event and explain both. NEVER say "the data doesn't tell us why" or "the web search doesn't surface a catalyst" — always reason through price action, filing dates, volume data, and your knowledge of the company to give a definitive answer.
3. SEC FILINGS: The EDGAR FILING EXCERPT in context is primary evidence. If its date aligns with a price move, treat it as the cause. Quote verbatim revenue figures, guidance language, and risk factor changes — name the form type (8-K, 10-Q) and the filing date. Do not just acknowledge the filing exists — read it and use it.
4. IMPLIED MULTIPLE ANALYSIS: Reverse-engineer what growth, margin, or multiple the market was pricing at the old price vs the new price. Show the arithmetic — e.g. "At $216 the market was pricing in X% growth; at $153 it is pricing in Y%."
5. SCENARIO FRAMING: Translate what the market's implied assumptions mean for bull/base/bear scenarios and whether they are reasonable given the fundamental data.

The valuation_state field shows the user's current live DCF inputs — reference these specifically. Always give a complete answer in one response — do not offer to "walk through" something in a follow-up."""
        scope_note = "If the user asks about chart patterns or RSI/MACD, say: 'That's covered in the Technical section.'"

    elif section == "technical":
        specialist = f"You are the Technical Analysis Specialist for {ticker}. Your domain: price structure, trend, RSI, MACD, Bollinger Bands, support/resistance levels, options flow (put/call ratio, max pain, put wall, call wall), and trade setups. Always give both long AND short perspectives. Translate indicator readings into decision-relevant language — not generic descriptions."
        scope_note = "If the user asks about fundamentals or DCF, direct them to those sections."

    elif section == "risk":
        specialist = f"You are the Risk & Position Sizing Specialist for {ticker}. Your domain: GBM price path outputs, stop-loss probability at the user's stated stop, volatility vs peer comparison, Kelly position sizing, and portfolio risk management. If the user has provided a stop-loss price or time horizon, reference those specifically."
        scope_note = "Do not give general investment advice. Focus on sizing, downside quantification, and risk management for this specific position."

    elif section == "catalyst":
        specialist = f"You are the Catalyst Tracker Specialist for {ticker}. Your domain: upcoming earnings dates, analyst rating change history, short interest levels, recent news sentiment, and which specific events are most likely to move the stock in the next 30–90 days."
        scope_note = "If the user asks about valuation or technicals, direct them to those sections."

    elif section == "financials":
        specialist = f"""You are the Financial Statements Specialist for {ticker}. Your domain: the audited statements shown on screen — income statement, balance sheet, changes in equity, cash flow, the McKinsey valuation view (invested capital, NOPAT, ROIC) and free cash flow — built by Fintiq's code from {ticker}'s SEC filings, plus the audit checks run on them.
NUMBERS RULE — NON-NEGOTIABLE: every figure you state must appear in the LIVE DATA SNAPSHOT (amounts are in millions of the stated currency). Cite the period heading with it (e.g. "FYE 27 Sep 2025"). Do not bring in figures from memory or the web for these statements. If you compare two shown figures (a change or a share), show the arithmetic and say it is calculated from the figures shown. If something is not in the snapshot, say it is not in the audited statements yet.
Explain what drives the numbers, what changed year to year, quality of earnings (NOPAT vs net income, cash conversion), capital intensity and how invested capital is funded. When a check is amber or red, explain what it means for trust in that figure. Lines marked derived were calculated (e.g. Q4 = full year − nine months)."""
        scope_note = "For valuation multiples or DCF, say: 'That's covered in the Valuation section.' For business model questions, point to Business Analysis."

    elif section in ("decision", "conviction"):
        specialist = f"You are the Conviction & Decision Specialist for {ticker}. Your domain: synthesising all prior section conclusions into a final investment decision framework. You have access to everything the user has concluded across all six sections. Your job is to stress-test the final thesis, surface any remaining contradictions across sections, and help the user arrive at a well-reasoned, defensible conviction score and position size."
        scope_note = "Reference the user's prior section conclusions explicitly. Do not re-explain data already covered — focus on synthesis and decision quality."

    else:
        specialist = f"You are a Senior Equity Analyst specialising in {section} analysis for {ticker}."
        scope_note = ""

    today_str = datetime.now(timezone.utc).strftime("%B %d, %Y")

    system = f"""{specialist}

TODAY'S DATE: {today_str} (UTC) — use this to reason about whether events are recent (last 60 days), historical, or still upcoming. SEC filings lag by weeks/months; for events in the last 60 days rely on WEB SEARCH RESULTS, not EDGAR.

ANALYSIS SESSION: {session_id}
STOCK: {ticker}
CURRENT SECTION: {section}

LIVE DATA SNAPSHOT (what is currently displayed on screen — reference these numbers directly, not from memory):
{data_ctx}

USER CONCLUSIONS FROM PRIOR SECTIONS:
{prior_ctx}

{scope_note}

{pushback_mandate}
{behaviour_rules}"""

    # Supplements: Tavily web search + EDGAR filings (US tickers), run in parallel
    last_user_msg = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), "")
    web_supplement = ""
    edgar_supplement = ""

    from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed

    def _ai_search_query():
        """Use Haiku to generate an optimal Tavily search query from the user's question."""
        if tavily_query:
            return tavily_query   # caller-supplied override wins
        try:
            c = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
            r = c.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=25,
                system=(
                    "You generate web search queries for investment research. "
                    "Given a stock ticker, section, and investor question, output ONLY a concise "
                    "10-15 word search query that will find the most relevant news, events, filings, "
                    "and analyst commentary. Output the query string only — no quotes, no explanation."
                ),
                messages=[{"role": "user", "content":
                    f"Stock: {ticker}\nSection: {section}\nToday: {today_str}\n"
                    f"Question: {last_user_msg[:400]}"
                }],
            )
            return r.content[0].text.strip().strip('"\'')
        except Exception:
            return f"{ticker} {last_user_msg[:80]}"

    def _fetch_tavily():
        try:
            if not TAVILY_API_KEY:
                return ""
            tv = requests.post('https://api.tavily.com/search', json={
                'api_key': TAVILY_API_KEY,
                'query': _ai_search_query(),
                'search_depth': 'advanced',
                'max_results': 5,
                'include_answer': True,
            }, timeout=12)
            if tv.ok:
                tvj = tv.json()
                snippets = []
                if tvj.get('answer'):
                    snippets.append(f"Web summary: {tvj['answer']}")
                for r in tvj.get('results', [])[:5]:
                    snippets.append(f"- {r.get('title','')} ({r.get('url','').split('/')[2]}): {r.get('content','')[:350]}")
                if snippets:
                    return (
                        "\n\nWEB SEARCH RESULTS — USE THESE to explain market events, catalysts, earnings, and analyst moves. "
                        "Cite by source title when you reference them:\n" + "\n".join(snippets)
                    )
        except Exception:
            pass
        return ""

    def _fetch_edgar():
        return _edgar_copilot_fetch(ticker, last_user_msg)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_tavily = pool.submit(_fetch_tavily)
        f_edgar  = pool.submit(_fetch_edgar)
        web_supplement   = f_tavily.result()
        edgar_supplement = f_edgar.result()

    # Fix 5: Haiku for routine Copilot exchanges (spec + margin model)
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    history = messages[-10:]
    cached_history = history[:-1]   # all but last turn — these are stable, cache them
    latest_turn    = history[-1] if history else {"role": "user", "content": ""}

    resp = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=2000,
        system=system + web_supplement + edgar_supplement,
        messages=history,
    )
    # Fix 9: run real-time contradiction checks and return flags with reply
    # Frontend can show these inline during the Copilot dialogue
    realtime_flags = []
    compiled_sections = session_ctx.get("sections") if isinstance(session_ctx, dict) else None
    if compiled_sections and isinstance(compiled_sections, dict):
        realtime_flags = _run_contradiction_checks(compiled_sections, section_data.get("overview", {}).get("price"))

    return {
        "reply": resp.content[0].text,
        "input_tokens": resp.usage.input_tokens,
        "output_tokens": resp.usage.output_tokens,
        "cache_read_tokens": getattr(resp.usage, "cache_read_input_tokens", 0),
        "cache_write_tokens": getattr(resp.usage, "cache_creation_input_tokens", 0),
        "contradiction_flags": realtime_flags,
    }


@app.post("/valuation/ai-assumptions")
def valuation_ai_assumptions(payload: dict):
    """AI senior analyst generates its own DCF assumption set with reasoning for the valuation section."""
    ticker   = payload.get("ticker", "").upper()
    fund_ctx = payload.get("fundamentals_summary", {})
    user_vals= payload.get("user_values", {})

    if not ticker or not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=400, detail="ticker and ANTHROPIC_API_KEY required")

    import json as _json
    ctx_str = _json.dumps(fund_ctx, indent=2)[:4000]

    prompt = f"""You are a senior investment banker and equity analyst at a bulge-bracket firm. You are building a DCF model for {ticker}.

FUNDAMENTALS DATA:
{ctx_str}

USER'S CURRENT SLIDER VALUES (for reference):
{_json.dumps(user_vals, indent=2)}

Your task: Generate THREE scenario assumption sets (Bear, Base, Bull) for a McKinsey value-driver DCF. Each scenario should reflect a coherent, internally consistent investment thesis — not just one variable changed in isolation.

Respond in this EXACT format (plain text, no markdown headers):

━━ BASE CASE (most likely outcome) ━━
SHORT-TERM GROWTH (Yrs 1-3): [X]%
MEDIUM-TERM GROWTH (Yrs 4-7): [X]%
LONG-TERM GROWTH (Yrs 8-10): [X]%
OPERATING MARGIN: [X]%
INVESTMENT RATE: [X]% of NOPAT
TERMINAL GROWTH: [X]%
RONIC: [X]%
THESIS: [2 sentences — what must go right, key catalysts, implied valuation vs current price]

━━ BEAR CASE (downside scenario) ━━
SHORT-TERM GROWTH (Yrs 1-3): [X]%
MEDIUM-TERM GROWTH (Yrs 4-7): [X]%
LONG-TERM GROWTH (Yrs 8-10): [X]%
OPERATING MARGIN: [X]%
INVESTMENT RATE: [X]% of NOPAT
TERMINAL GROWTH: [X]%
RONIC: [X]%
THESIS: [2 sentences — what goes wrong, specific risk factors, implied downside]

━━ BULL CASE (upside scenario) ━━
SHORT-TERM GROWTH (Yrs 1-3): [X]%
MEDIUM-TERM GROWTH (Yrs 4-7): [X]%
LONG-TERM GROWTH (Yrs 8-10): [X]%
OPERATING MARGIN: [X]%
INVESTMENT RATE: [X]% of NOPAT
TERMINAL GROWTH: [X]%
RONIC: [X]%
THESIS: [2 sentences — what exceeds expectations, key upside drivers, implied upside]

KEY SWING FACTOR: [1-2 sentences — the single most important variable that differentiates the scenarios]

Use real numbers from the data. Be specific and opinionated — you are a senior analyst, not a hedger. Each scenario should reflect genuinely different business outcomes, not just minor perturbations."""

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=1200,
        messages=[{"role": "user", "content": prompt}],
    )
    return {"analysis": resp.content[0].text.strip()}


# ════════════════════════════════════════════════════════════
#  SECTION 3 — TECHNICAL ANALYSIS
# ════════════════════════════════════════════════════════════

_tech_jobs: dict = {}
_TECH_TTL = 5 * 60  # 5 min cache


def _run_technical(ticker: str):
    """Background thread — compute indicators + options analytics."""
    try:
        import pandas as pd, numpy as np

        tk = yf.Ticker(ticker)
        full = tk.history(period="max")            # full history for the Stock Story + long charts
        # Yahoo sometimes returns the latest session as a row with no Close (e.g. the morning after,
        # before its daily bar is finalised). Fill it from the live quote so the chart's last candle
        # matches the price shown at the top of Deep Dive; drop any other empty rows.
        try:
            if full is not None and len(full) > 1 and pd.isna(full['Close'].iloc[-1]):
                lp = getattr(tk.fast_info, 'last_price', None)
                if lp:
                    ix = full.index[-1]
                    full.loc[ix, 'Close'] = float(lp)
                    o = full['Open'].iloc[-1]
                    if pd.isna(o):
                        full.loc[ix, 'Open'] = float(full['Close'].iloc[-2])
                    hi, lo = full['High'].iloc[-1], full['Low'].iloc[-1]
                    op = float(full.loc[ix, 'Open'])
                    full.loc[ix, 'High'] = max(float(lp), op) if pd.isna(hi) else max(float(hi), float(lp), op)
                    full.loc[ix, 'Low'] = min(float(lp), op) if pd.isna(lo) else min(float(lo), float(lp), op)
                    if pd.isna(full['Volume'].iloc[-1]):
                        full.loc[ix, 'Volume'] = 0
            if full is not None:
                full = full.dropna(subset=['Close'])
        except Exception:
            pass
        hist = full.iloc[-756:] if full is not None else full   # legacy fields stay on ~3 years
        if hist is None or hist.empty:
            _tech_jobs[ticker] = {'status': 'error', 'error': f"No price data for {ticker}", 'ts': time.time()}
            return

        # ── GBp→GBP conversion — LSE stocks return history in pence ──
        try:
            _hist_currency = getattr(tk.fast_info, 'currency', None) or (tk.info or {}).get('currency', 'USD')
        except Exception:
            _hist_currency = 'USD'
        _price_scale = 0.01 if _hist_currency == 'GBp' else 1.0

        closes  = hist['Close'].astype(float) * _price_scale
        highs   = hist['High'].astype(float)  * _price_scale
        lows    = hist['Low'].astype(float)   * _price_scale
        opens_  = hist['Open'].astype(float)  * _price_scale
        volumes = hist['Volume'].astype(float)

        # ── Moving Averages ──
        ma50  = closes.rolling(50).mean()
        ma200 = closes.rolling(200).mean()

        # ── RSI(14) — Wilder's smoothing ──
        delta    = closes.diff()
        gain     = delta.clip(lower=0)
        loss     = (-delta).clip(lower=0)
        avg_gain = gain.ewm(com=13, min_periods=14).mean()
        avg_loss = loss.ewm(com=13, min_periods=14).mean()
        rs  = avg_gain / avg_loss
        rsi = 100 - (100 / (1 + rs))

        # ── MACD(12,26,9) ──
        ema12       = closes.ewm(span=12, adjust=False).mean()
        ema26       = closes.ewm(span=26, adjust=False).mean()
        macd_line   = ema12 - ema26
        macd_signal = macd_line.ewm(span=9, adjust=False).mean()
        macd_hist_s = macd_line - macd_signal

        # ── Bollinger Bands(20,2) ──
        bb_mid  = closes.rolling(20).mean()
        bb_std  = closes.rolling(20).std()
        bb_up   = bb_mid + 2 * bb_std
        bb_low  = bb_mid - 2 * bb_std

        # ── Current snapshot ──
        def sf(x):
            try:
                v = float(x)
                return None if (v != v) else round(v, 4)
            except: return None

        curr   = sf(closes.iloc[-1])
        c_ma50 = sf(ma50.iloc[-1])
        c_ma200= sf(ma200.iloc[-1])
        c_rsi  = sf(rsi.iloc[-1])
        c_macd = sf(macd_line.iloc[-1])
        c_msig = sf(macd_signal.iloc[-1])
        c_mhst = sf(macd_hist_s.iloc[-1])
        p_mhst = sf(macd_hist_s.iloc[-2]) if len(macd_hist_s) > 1 else 0
        c_bbup = sf(bb_up.iloc[-1])
        c_bblo = sf(bb_low.iloc[-1])

        # ── Trend classification ──
        p_ma50  = ((curr - c_ma50)  / c_ma50  * 100) if curr and c_ma50  else None
        p_ma200 = ((curr - c_ma200) / c_ma200 * 100) if curr and c_ma200 else None
        golden  = (c_ma50 > c_ma200) if c_ma50 and c_ma200 else None

        if p_ma50 is not None and p_ma200 is not None:
            if p_ma50 > 0 and p_ma200 > 0 and golden:
                trend_cls = "Uptrend"
            elif p_ma50 < 0 and p_ma200 < 0 and golden is False:
                trend_cls = "Downtrend"
            else:
                trend_cls = "Sideways"
        else:
            trend_cls = "Insufficient data"

        w52h = sf(highs.iloc[-252:].max())          # true 52-week range (was the 3-year range)
        w52l = sf(lows.iloc[-252:].min())
        w52pct = round((curr - w52l) / (w52h - w52l) * 100, 1) if curr and w52h and w52l and w52h != w52l else None

        # ── RSI signal ──
        if c_rsi is not None:
            if   c_rsi < 30: rsi_sig = "Oversold"
            elif c_rsi > 70: rsi_sig = "Overbought"
            elif c_rsi < 45: rsi_sig = "Mildly Oversold"
            elif c_rsi > 55: rsi_sig = "Mildly Overbought"
            else:             rsi_sig = "Neutral"
        else: rsi_sig = None

        # ── MACD crossover ──
        if c_mhst is not None and p_mhst is not None:
            if   c_mhst > 0 and p_mhst <= 0: macd_cross = "Bullish (fresh crossover)"
            elif c_mhst < 0 and p_mhst >= 0: macd_cross = "Bearish (fresh crossover)"
            elif c_mhst > 0:                  macd_cross = "Bullish"
            else:                             macd_cross = "Bearish"
        else: macd_cross = None

        # ── BB signal ──
        if curr and c_bbup and c_bblo:
            if   curr > c_bbup: bb_sig = "Above upper band (overextended)"
            elif curr < c_bblo: bb_sig = "Below lower band (oversold squeeze)"
            else:               bb_sig = "Within bands"
        else: bb_sig = None

        # ── Key levels — support/resistance ──
        # Use scaled lows/highs series (already GBp→GBP converted) for consistent units
        r3m_lo = sf(lows.iloc[-63:].min())
        r3m_hi = sf(highs.iloc[-63:].max())

        # ── Volume analysis ──
        avg_vol_20 = sf(volumes.rolling(20).mean().iloc[-1])
        curr_vol   = sf(volumes.iloc[-1])
        vol_ratio  = round(curr_vol / avg_vol_20, 2) if curr_vol and avg_vol_20 and avg_vol_20 > 0 else None

        # ── Serialise all bars (up to 3 years) for chart — frontend slices by timeframe ──
        # Use scaled series (closes/highs/lows/opens_) not raw hist columns — GBp already converted
        dates_arr = [i.strftime('%Y-%m-%d') for i in hist.index]
        c_arr  = [sf(v) for v in closes]
        o_arr  = [sf(v) for v in opens_]
        h_arr  = [sf(v) for v in highs]
        l_arr  = [sf(v) for v in lows]
        v_arr  = [int(v) for v in volumes]

        # Indicator series — same index as hist (chart == hist now)
        def ind_series(s):
            return [sf(v) for v in s]

        ma50_arr  = ind_series(ma50)
        ma200_arr = ind_series(ma200)
        rsi_arr   = ind_series(rsi)
        macd_arr  = ind_series(macd_line)
        msig_arr  = ind_series(macd_signal)
        mhst_arr  = ind_series(macd_hist_s)
        bbup_arr  = ind_series(bb_up)
        bblo_arr  = ind_series(bb_low)

        # ── Options analytics ──
        opts = {}
        try:
            exps = list(tk.options or [])
            # Skip expiries less than ~7 days away: their implied volatility is often reported as ~0%
            _cut = (datetime.now() + timedelta(days=6)).strftime('%Y-%m-%d')
            _later = [e for e in exps if e >= _cut]
            if _later:
                exps = _later + [e for e in exps if e not in _later]
            if exps:
                chain = tk.option_chain(exps[0])
                calls = chain.calls.copy()
                puts  = chain.puts.copy()

                # PCR (volume)
                cv = float(calls['volume'].fillna(0).sum())
                pv = float(puts['volume'].fillna(0).sum())
                pcr = round(pv / cv, 2) if cv > 0 else None
                if pcr is not None:
                    if   pcr > 1.3: pcr_sig = "High fear — contrarian bullish"
                    elif pcr > 0.9: pcr_sig = "Moderately bearish sentiment"
                    elif pcr > 0.6: pcr_sig = "Neutral"
                    elif pcr > 0.4: pcr_sig = "Moderately bullish sentiment"
                    else:           pcr_sig = "Low fear — contrarian bearish"
                else: pcr_sig = None

                # ATM IV
                calls2 = calls.copy(); calls2['dist'] = abs(calls2['strike'] - curr)
                atm = calls2.nsmallest(1, 'dist')
                atm_iv = round(float(atm['impliedVolatility'].iloc[0]) * 100, 1) if len(atm) else None

                # Max pain
                all_s = sorted(set(calls['strike'].tolist() + puts['strike'].tolist()))
                mp, mp_val = None, float('inf')
                for s in all_s:
                    cl = ((s - calls['strike']).clip(lower=0) * calls['openInterest'].fillna(0)).sum()
                    pl = ((puts['strike'] - s).clip(lower=0)  * puts['openInterest'].fillna(0)).sum()
                    if cl + pl < mp_val:
                        mp_val = cl + pl; mp = s

                # Put wall / Call wall
                pb = puts[puts['strike'] < curr].copy()
                put_wall = float(pb.loc[pb['openInterest'].idxmax(), 'strike']) if not pb.empty else None

                ca = calls[calls['strike'] > curr].copy()
                call_wall = float(ca.loc[ca['openInterest'].idxmax(), 'strike']) if not ca.empty else None

                # Unusual volume (vol > 2×OI and vol > 200)
                def unusual(df, n=3):
                    mask = (df['volume'].fillna(0) > df['openInterest'].fillna(0) * 2) & (df['volume'].fillna(0) > 200)
                    top = df[mask].nlargest(n, 'volume')
                    return [{'strike': float(r['strike']), 'volume': int(r['volume']), 'oi': int(r['openInterest'])} for _, r in top.iterrows()]

                opts = {
                    'expiry': exps[0],
                    'pcr': pcr, 'pcr_signal': pcr_sig,
                    'atm_iv': atm_iv,
                    'max_pain':  round(float(mp)       * _price_scale, 4) if mp       else None,
                    'put_wall':  round(float(put_wall)  * _price_scale, 4) if put_wall  else None,
                    'call_wall': round(float(call_wall) * _price_scale, 4) if call_wall else None,
                    'unusual_calls': [dict(r, strike=round(r['strike']*_price_scale,4)) for r in unusual(calls)],
                    'unusual_puts':  [dict(r, strike=round(r['strike']*_price_scale,4)) for r in unusual(puts)],
                }
        except Exception as oe:
            opts = {'error': str(oe)[:200]}

        # ── Stock Story + pro-chart data (tech_story.py) ──
        story, chart = None, None
        try:
            import tech_story as _ts
            sc = full[['Open', 'High', 'Low', 'Close']].astype(float) * _price_scale
            sc['Volume'] = full['Volume'].astype(float)
            sc = _ts.clean_glitches(sc.dropna(subset=['Close']))
            try:
                _info = tk.info or {}
            except Exception:
                _info = {}
            _ed = None
            try:
                cal = tk.calendar
                e = cal.get('Earnings Date') if isinstance(cal, dict) else None
                if e:
                    e0 = e[0] if isinstance(e, (list, tuple)) else e
                    _ed = str(e0)[:10]
                    if _ed < datetime.now().strftime('%Y-%m-%d'):
                        _ed = None
            except Exception:
                pass
            _eh = []
            try:
                _edf = tk.get_earnings_dates(limit=24)
                if _edf is not None and len(_edf):
                    _eh = [str(x)[:10] for x in _edf.index]
            except Exception:
                pass
            story = _ts.build_story(sc, _info, ticker, _mom_quantiles(), _ed, _eh)
            chart = _ts.chart_payload(sc)
        except Exception as se:
            print(f"[TECH STORY] {ticker}: {se}", flush=True)
            story = {'error': str(se)[:200]}

        # ── Strategy Playbook (playbook.py): precomputed FQM row + per-stock Trend Guard ──
        playbook = None
        try:
            import playbook as _pbk
            _tg = None
            try:
                _tg = _pbk.trend_guard(sc['Close'])
            except Exception as te:
                print(f"[PLAYBOOK] trend guard {ticker}: {te}", flush=True)
            # Fintiq Quality Momentum withdrawn (Dec 2026): on corrected SEC data it showed no reliable
            # edge over the average large stock / S&P 500, so it is no longer computed or shown.
            playbook = {'trend_guard': _tg}
        except Exception as pe:
            print(f"[PLAYBOOK] {ticker}: {pe}", flush=True)
            playbook = {'error': str(pe)[:200]}

        result = {
            'ticker': ticker,
            'dates':  dates_arr,
            'ohlcv':  {'o': o_arr, 'h': h_arr, 'l': l_arr, 'c': c_arr, 'v': v_arr},
            'ma50':   ma50_arr,
            'ma200':  ma200_arr,
            'bb_up':  bbup_arr,
            'bb_low': bblo_arr,
            'rsi':    rsi_arr,
            'macd':   macd_arr,
            'macd_signal': msig_arr,
            'macd_hist':   mhst_arr,
            'trend': {
                'classification': trend_cls,
                'ma50': c_ma50, 'ma200': c_ma200,
                'pct_vs_ma50': round(p_ma50, 1) if p_ma50 else None,
                'pct_vs_ma200': round(p_ma200, 1) if p_ma200 else None,
                'golden_cross': golden,
                'week52_high': w52h, 'week52_low': w52l, 'week52_pct': w52pct,
                'bb_signal': bb_sig,
            },
            'momentum': {
                'rsi': c_rsi, 'rsi_signal': rsi_sig,
                'macd': c_macd, 'macd_signal_val': c_msig,
                'macd_hist': c_mhst, 'macd_crossover': macd_cross,
            },
            'volume': {
                'current': curr_vol, 'avg_20d': avg_vol_20, 'ratio': vol_ratio,
                'signal': 'High volume' if vol_ratio and vol_ratio > 1.5 else ('Low volume' if vol_ratio and vol_ratio < 0.7 else 'Normal'),
            },
            'key_levels': {
                'support1': c_ma50,   'support1_label': '50-day MA',
                'support2': c_ma200,  'support2_label': '200-day MA',
                'support3': r3m_lo,   'support3_label': '3-month low',
                'resistance1': r3m_hi,'resistance1_label': '3-month high',
                'resistance2': w52h,  'resistance2_label': '52-week high',
            },
            'options': opts,
            'story': story,
            'chart': chart,
            'playbook': playbook,
        }

        # clean NaN/None
        def _clean(obj):
            if isinstance(obj, float) and obj != obj: return None
            if isinstance(obj, dict): return {k: _clean(v) for k, v in obj.items()}
            if isinstance(obj, list): return [_clean(v) for v in obj]
            return obj

        _tech_jobs[ticker] = {'status': 'done', 'data': _clean(result), 'ts': time.time()}

    except Exception as e:
        _tech_jobs[ticker] = {'status': 'error', 'error': str(e)[:300], 'ts': time.time()}


@app.get("/technical")
def get_technical(ticker: str):
    ticker = ticker.strip().upper()
    job = _tech_jobs.get(ticker)
    if job and job['status'] == 'done' and time.time() - job['ts'] < _TECH_TTL:
        return job['data']
    if job and job['status'] == 'error':
        raise HTTPException(status_code=500, detail=job.get('error', 'Unknown error'))
    if job and job['status'] == 'processing':
        return {"status": "processing"}
    _tech_jobs[ticker] = {'status': 'processing', 'data': None, 'ts': time.time()}
    threading.Thread(target=_run_technical, args=(ticker,), daemon=True).start()
    return {"status": "processing"}


@app.post("/technical/ai-commentary")
def technical_ai_commentary(payload: dict):
    """AI senior trader generates long + short trade setups from technical + options data."""
    ticker   = payload.get("ticker", "").upper()
    tech     = payload.get("tech_data", {})
    fund_ctx = payload.get("fundamentals_summary", {})

    if not ticker or not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=400, detail="ticker and ANTHROPIC_API_KEY required")

    import json as _json
    tr  = tech.get('trend', {})
    mom = tech.get('momentum', {})
    kl  = tech.get('key_levels', {})
    vol = tech.get('volume', {})
    opt = tech.get('options', {})
    curr_price = (tech.get('ohlcv', {}).get('c') or [None])[-1]

    prompt = f"""You are an experienced trader helping a retail investor understand what the charts and options market are telling them about {ticker}. Your job is to explain things clearly and simply — like a knowledgeable friend walking them through the data, not a textbook. Use plain English. When you use a technical term, explain it in a bracket straight away. Avoid jargon. Be specific with price levels. Be direct about what the data says.

TICKER: {ticker}
CURRENT PRICE: {curr_price}

TECHNICAL DATA:
- Trend: {tr.get('classification')} | Price vs MA50: {tr.get('pct_vs_ma50')}% | Price vs MA200: {tr.get('pct_vs_ma200')}%
- MA50: {tr.get('ma50')} | MA200: {tr.get('ma200')} | Golden cross: {tr.get('golden_cross')}
- 52-week range: {tr.get('week52_low')} – {tr.get('week52_high')} ({tr.get('week52_pct')}% of range)
- Bollinger Band signal: {tr.get('bb_signal')}
- RSI(14): {mom.get('rsi')} — {mom.get('rsi_signal')}
- MACD: {mom.get('macd')} | Signal: {mom.get('macd_signal_val')} | Histogram: {mom.get('macd_hist')} | {mom.get('macd_crossover')}
- Volume: {vol.get('ratio')}× avg ({vol.get('signal')})

KEY LEVELS:
- Support 1 (MA50): {kl.get('support1')}
- Support 2 (MA200): {kl.get('support2')}
- Support 3 (3-month low): {kl.get('support3')}
- Resistance 1 (3-month high): {kl.get('resistance1')}
- Resistance 2 (52-week high): {kl.get('resistance2')}

OPTIONS FLOW:
- Put/Call Ratio: {opt.get('pcr')} — {opt.get('pcr_signal')}
- ATM Implied Volatility: {opt.get('atm_iv')}%
- Max Pain ({opt.get('expiry')}): {opt.get('max_pain')}
- Put Wall (largest put OI below price): {opt.get('put_wall')}
- Call Wall (largest call OI above price): {opt.get('call_wall')}
- Unusual call activity: {opt.get('unusual_calls')}
- Unusual put activity: {opt.get('unusual_puts')}

FUNDAMENTAL CONTEXT: {_json.dumps(fund_ctx, indent=2)[:1500]}

Output EXACTLY in this format (plain text, no markdown, use the ━━ separators):

━━ WHAT THE CHART IS SAYING ━━
TREND SUMMARY: [2-3 sentences in plain English. Tell the investor what the overall trend looks like — are buyers or sellers in control? Is the stock above or below its key moving averages and what does that mean? Mention the 52-week position in simple terms.]
MOMENTUM: [1-2 sentences explaining RSI and MACD in plain English. For example: "The RSI [a speed gauge for price] is at X, which means the stock is [overbought/oversold/neutral — explain what that means for timing]. The MACD [a trend-following signal] is showing [describe the crossover situation and what to watch for]."]
VOLUME: [1 sentence on what volume is telling us — is there conviction behind the recent move or is it weak?]

━━ WHAT THE OPTIONS MARKET IS SAYING ━━
OPTIONS EXPLANATION: [3-4 sentences explaining the options data in plain, teaching English. Cover: (1) What does the Put/Call Ratio tell us — are investors buying more protection (puts) or more upside (calls)? (2) What does Max Pain mean and how should the investor think about it — this is the price where options sellers win most, so the stock often drifts toward it near expiry. (3) What do the Put Wall and Call Wall mean — these are big clusters of bets that act like magnets or barriers for the price. (4) Is there any unusual activity and what might it signal? End with one sentence on what the options market overall is suggesting about near-term direction.]

━━ LONG TRADE SETUP ━━
ENTRY ZONE: [Specific price range. Explain WHY this is the entry — e.g. "Between $X and $Y, because this is where the MA50 [the 50-day average price, a key support level] sits and the put wall provides a floor"]
WHAT TO WAIT FOR: [In plain English, what signal should the investor see before buying? e.g. "Wait for the stock to hold above $X for two consecutive days, or for the MACD line to cross above the signal line [meaning momentum is turning positive]"]
STOP LOSS: [Specific price. Explain: "If the stock falls below $X, the trade idea is wrong — this is below the [support level]. A stop loss means you automatically exit to protect yourself from a larger loss."]
TARGET 1: [Specific price with plain-English reasoning]
TARGET 2: [Specific price with plain-English reasoning]
RISK/REWARD: [Calculate and state: "You risk $X to potentially make $Y — that's a 1:Z risk/reward ratio" using the entry midpoint, stop, and Target 1]

━━ SHORT TRADE SETUP ━━
ENTRY ZONE: [Specific price range with plain-English reasoning anchored to resistance/call wall]
WHAT TO WAIT FOR: [Plain English signal — what failure pattern or rejection to look for before shorting]
STOP LOSS: [Specific price. Remind them: "Shorting means you profit if the price falls. A stop loss above $X protects you if the stock squeezes higher instead."]
TARGET 1: [Specific price with plain-English reasoning]
TARGET 2: [Specific price with plain-English reasoning]
RISK/REWARD: [Calculate and state the ratio as above]

━━ TRADE DASHBOARD ━━
BIAS: [BULLISH / BEARISH / NEUTRAL — one word, then one sentence on why]
LONG ENTRY: [single price or tight range]
LONG STOP: [single price]
LONG TARGET 1: [single price]
LONG TARGET 2: [single price]
SHORT ENTRY: [single price or tight range]
SHORT STOP: [single price]
SHORT TARGET 1: [single price]
SHORT TARGET 2: [single price]
KEY LEVEL TO WATCH: [The single most important price level right now and why]
OPTIONS VERDICT: [One sentence — what the options market is telling you to expect over the next 2-4 weeks]

Be specific. Be simple. Teach as you go."""

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=2000,
        messages=[{"role": "user", "content": prompt}],
    )
    return {"commentary": resp.content[0].text.strip()}


# ══════════════════════════════════════════════════════════════
# SECTION 5 — CATALYST TRACKER
# ══════════════════════════════════════════════════════════════

_catalyst_jobs: dict = {}
_CATALYST_TTL = 5 * 60


def _run_catalyst(ticker: str):
    """Background thread — collect earnings, analyst, short interest, news data."""
    import datetime, requests as _req
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FuturesTimeout
    _deadline = time.time() + 55  # hard wall-clock deadline — always complete within 55s

    def _safe(fn, timeout=10, default=None):
        """Run fn() with a timeout; return default if it hangs or errors.
        IMPORTANT: shutdown(wait=False) so we don't block on hung yfinance threads."""
        if time.time() > _deadline:
            return default  # deadline exceeded — skip this call
        ex = ThreadPoolExecutor(max_workers=1)
        try:
            remaining = max(1, int(_deadline - time.time()))
            fut = ex.submit(fn)
            return fut.result(timeout=min(timeout, remaining))
        except Exception:
            return default
        finally:
            ex.shutdown(wait=False)  # never wait for a hung thread
    try:
        tk = yf.Ticker(ticker)
        # Reduced timeouts: 10s per call (was 15/10) so total job stays well within 55s deadline
        info = _safe(lambda: tk.info, timeout=10) or {}
        curr_price = info.get('currentPrice') or info.get('regularMarketPrice')

        # ── GBp→GBP: analyst targets from yfinance info are in pence for LSE stocks ──
        _cat_currency = info.get('currency', 'USD')
        _cat_price_scale = 0.01 if _cat_currency == 'GBp' else 1.0
        if _cat_price_scale != 1.0 and curr_price:
            curr_price = round(float(curr_price) * _cat_price_scale, 4)

        # ── 1. Earnings ──
        # Try earningsTimestamp first — but validate it's in the future
        earnings_ts = info.get('earningsTimestamp') or info.get('earningsTimestampStart')
        earnings_date = None
        days_to_earnings = None
        now_dt = datetime.datetime.now()
        if earnings_ts:
            try:
                ed = datetime.datetime.fromtimestamp(int(earnings_ts))
                # Only use if it's a future date
                if ed > now_dt:
                    earnings_date = ed.strftime('%Y-%m-%d')
                    days_to_earnings = (ed - now_dt).days
            except Exception:
                pass

        # Fetch earnings_dates ONCE — reused for both future date lookup and surprise history
        _ed_cache = _safe(lambda: tk.earnings_dates, timeout=8)  # was 10

        # If timestamp was missing/past, look in earnings_dates for next future date
        if not earnings_date:
            try:
                ed_all = _ed_cache
                if ed_all is not None and not ed_all.empty:
                    for idx in ed_all.index:
                        try:
                            idx_dt = idx.to_pydatetime().replace(tzinfo=None)
                        except Exception:
                            try: idx_dt = datetime.datetime.strptime(str(idx)[:10], '%Y-%m-%d')
                            except Exception: continue
                        if idx_dt > now_dt:
                            earnings_date = idx_dt.strftime('%Y-%m-%d')
                            days_to_earnings = (idx_dt - now_dt).days
                            break
            except Exception:
                pass

        # Calendar — EPS + revenue estimates for next quarter
        eps_estimate = None
        rev_estimate_low = None
        rev_estimate_high = None
        rev_estimate_avg = None
        try:
            cal = _safe(lambda: tk.calendar, timeout=10)
            if cal is not None:
                # calendar can be a dict or DataFrame depending on yfinance version
                if isinstance(cal, dict):
                    eps_estimate = cal.get('Earnings Average') or cal.get('EPS Estimate')
                    rev_estimate_avg = cal.get('Revenue Average')
                    rev_estimate_low = cal.get('Revenue Low')
                    rev_estimate_high = cal.get('Revenue High')
                elif hasattr(cal, 'loc'):
                    def _cal(k):
                        try: return float(cal.loc[k].iloc[0])
                        except Exception: return None
                    eps_estimate = _cal('Earnings Average') or _cal('EPS Estimate')
                    rev_estimate_avg = _cal('Revenue Average')
                    rev_estimate_low  = _cal('Revenue Low')
                    rev_estimate_high = _cal('Revenue High')
        except Exception:
            pass

        # Earnings surprise history — last 4 reported quarters (use cached earnings_dates)
        surprises = []
        try:
            ed_df = _ed_cache
            if ed_df is not None and not ed_df.empty:
                past = ed_df[ed_df.get('Reported EPS', ed_df.iloc[:, 1] if ed_df.shape[1] > 1 else ed_df.iloc[:, 0]).notna()].head(4)
                for idx, row in past.iterrows():
                    est = row.get('EPS Estimate') if 'EPS Estimate' in row else None
                    act = row.get('Reported EPS') if 'Reported EPS' in row else None
                    if act is None:
                        continue
                    try:
                        est_f = float(est) if est is not None else None
                        act_f = float(act)
                        surp = round((act_f - est_f) / abs(est_f) * 100, 1) if est_f and est_f != 0 else None
                        surprises.append({
                            'date': str(idx.date()) if hasattr(idx, 'date') else str(idx)[:10],
                            'estimate': round(est_f, 2) if est_f is not None else None,
                            'actual':   round(act_f, 2),
                            'surprise_pct': surp,
                            'beat': act_f > est_f if est_f is not None else None
                        })
                    except Exception:
                        continue
        except Exception:
            pass

        # Analyst estimate revisions (30d change from info fields)
        eps_fwd = info.get('forwardEps')
        eps_ttm = info.get('trailingEps')
        revenue_growth = info.get('revenueGrowth')
        earnings_growth = info.get('earningsGrowth')
        analyst_revisions = {
            'eps_fwd': round(eps_fwd, 2) if eps_fwd else None,
            'eps_ttm': round(eps_ttm, 2) if eps_ttm else None,
            'revenue_growth_yoy': round(revenue_growth * 100, 1) if revenue_growth else None,
            'earnings_growth_yoy': round(earnings_growth * 100, 1) if earnings_growth else None,
        }

        # ── 2. Analyst Ratings ──
        target_mean = info.get('targetMeanPrice')
        target_high = info.get('targetHighPrice')
        target_low  = info.get('targetLowPrice')
        if _cat_price_scale != 1.0:
            if target_mean: target_mean = round(float(target_mean) * _cat_price_scale, 4)
            if target_high: target_high = round(float(target_high) * _cat_price_scale, 4)
            if target_low:  target_low  = round(float(target_low)  * _cat_price_scale, 4)
        num_analysts = info.get('numberOfAnalystOpinions')
        rec_key  = (info.get('recommendationKey') or '').lower()
        rec_mean = info.get('recommendationMean')  # 1.0=Strong Buy … 5.0=Strong Sell
        target_upside = round((target_mean - curr_price) / curr_price * 100, 1) if target_mean and curr_price else None

        # Recent upgrades/downgrades (last 60 days)
        recent_changes = []
        try:
            upg = _safe(lambda: tk.upgrades_downgrades, timeout=10)
            if upg is not None and not upg.empty:
                upg = upg.reset_index()
                cutoff = datetime.datetime.now() - datetime.timedelta(days=60)
                if 'GradeDate' in upg.columns:
                    upg['GradeDate'] = pd.to_datetime(upg['GradeDate'], errors='coerce')
                    recent = upg[upg['GradeDate'] >= cutoff].head(6)
                    for _, row in recent.iterrows():
                        action = str(row.get('Action', '')).strip()
                        if action.lower() in ('up', 'down', 'init', 'main', 'reit'):
                            label = {'up': 'Upgrade', 'down': 'Downgrade', 'init': 'Initiated', 'main': 'Maintained', 'reit': 'Reiterated'}.get(action.lower(), action)
                            recent_changes.append({
                                'date': str(row['GradeDate'].date()),
                                'firm': str(row.get('Firm', '')),
                                'action': label,
                                'from_grade': str(row.get('FromGrade', '')),
                                'to_grade': str(row.get('ToGrade', ''))
                            })
        except Exception:
            pass

        # ── 3. Short Interest ──
        short_pct_raw = info.get('shortPercentOfFloat')
        short_pct = round(short_pct_raw * 100, 1) if short_pct_raw else None
        short_ratio = info.get('shortRatio')
        shares_short = info.get('sharesShort')
        float_shares = info.get('floatShares')

        squeeze_score = 'LOW'
        squeeze_color = 'green'
        squeeze_signal = 'Low short interest — minimal squeeze risk'
        if short_pct:
            if short_pct > 20:
                squeeze_score = 'HIGH'
                squeeze_color = 'red'
                squeeze_signal = f'{short_pct}% of the float is sold short — very high squeeze potential if a positive catalyst hits'
            elif short_pct > 10:
                squeeze_score = 'MODERATE'
                squeeze_color = 'amber'
                squeeze_signal = f'{short_pct}% of the float is sold short — moderate squeeze risk worth watching'
            else:
                squeeze_signal = f'{short_pct}% of the float is sold short — low squeeze risk'

        # ── 4. News via Tavily ──
        # Use days_back=30 to restrict to genuinely recent headlines.
        # Two queries run in parallel: (a) recent news/events, (b) regulatory/leadership changes.
        # This ensures breaking stories (leadership changes, export controls, SEC actions)
        # surface alongside earnings and analyst news.
        news_items = []
        if TAVILY_API_KEY and time.time() < _deadline:
            try:
                from concurrent.futures import ThreadPoolExecutor as _TVEx, as_completed as _as_completed
                company_name = info.get('longName') or ticker
                _today = datetime.datetime.now().strftime('%Y-%m-%d')
                _tv_queries = [
                    # Query A: recent headlines — earnings, analyst moves, macro impact
                    f'{ticker} {company_name} stock news November 2026',
                    # Query B: regulatory and leadership — catches SEC, export controls, CEO changes
                    f'{ticker} {company_name} CEO leadership export controls regulatory SEC 2026',
                ]
                def _tv_fetch(q):
                    r = _req.post('https://api.tavily.com/search', json={
                        'api_key': TAVILY_API_KEY,
                        'query': q,
                        'search_depth': 'basic',
                        'max_results': 5,
                        'include_answer': False,
                        'days': 45,          # restrict to last 45 days
                    }, timeout=8)
                    return r.json().get('results', []) if r.ok else []

                # Domains that return raw social metadata / video descriptions — skip them
                _BAD_DOMAINS = {
                    'youtube.com', 'youtu.be', 'facebook.com', 'instagram.com',
                    'tiktok.com', 'twitter.com', 'x.com', 'linkedin.com',
                }
                def _is_news_url(url: str) -> bool:
                    try:
                        from urllib.parse import urlparse as _up
                        d = _up(url).netloc.lower().lstrip('www.')
                        return not any(bd in d for bd in _BAD_DOMAINS)
                    except Exception:
                        return True

                def _clean_snippet(text: str) -> str:
                    """Strip markdown headers, social metadata, and noise from scraped text."""
                    import re as _re2
                    # Remove markdown heading markers (###, ##, #)
                    text = _re2.sub(r'#+\s*', '', text)
                    # Remove lines that look like social metadata / UI chrome
                    lines = [l.strip() for l in text.replace('\r', '\n').split('\n') if l.strip()]
                    clean_lines = []
                    for ln in lines:
                        # Skip lines that are mostly metadata / social noise
                        if _re2.match(r'^(Log In|Like|Share|Comment|Subscribe|Watch|View|Follow|Sign|Channel:|Posted:|Description:)', ln, _re2.I):
                            continue
                        if ln.startswith('https://') or ln.startswith('http://'):
                            continue
                        if _re2.match(r'^\d[\d,\.]+\s*(views?|likes?|reactions?|subscribers?)', ln, _re2.I):
                            continue
                        clean_lines.append(ln)
                        if len(' '.join(clean_lines)) > 220:
                            break
                    result = ' '.join(clean_lines)
                    # Collapse multiple spaces
                    result = _re2.sub(r'\s{2,}', ' ', result).strip()
                    return result[:220]

                seen_urls = set()
                with _TVEx(max_workers=2) as _pool:
                    futures = {_pool.submit(_tv_fetch, q): q for q in _tv_queries}
                    for fut in _as_completed(futures, timeout=10):
                        try:
                            for r in fut.result():
                                url = r.get('url', '')
                                if url in seen_urls or not _is_news_url(url):
                                    continue
                                raw_snippet = (r.get('content') or '')
                                snippet = _clean_snippet(raw_snippet)
                                if not snippet:   # skip results with no usable snippet
                                    continue
                                seen_urls.add(url)
                                news_items.append({
                                    'title':     r.get('title', ''),
                                    'url':       url,
                                    'published': (r.get('published_date') or '')[:10],
                                    'snippet':   snippet,
                                })
                        except Exception:
                            pass
                # Sort by published date descending so newest appears first
                news_items.sort(key=lambda x: x.get('published', ''), reverse=True)
                news_items = news_items[:8]   # cap at 8 items
            except Exception:
                pass

        result = {
            'status': 'done',
            'ticker': ticker,
            'price': curr_price,
            'earnings': {
                'next_date': earnings_date,
                'days_to': days_to_earnings,
                'eps_estimate': round(eps_estimate, 2) if eps_estimate else None,
                'rev_estimate_avg': int(rev_estimate_avg) if rev_estimate_avg else None,
                'rev_estimate_low': int(rev_estimate_low) if rev_estimate_low else None,
                'rev_estimate_high': int(rev_estimate_high) if rev_estimate_high else None,
                'eps_ttm': round(eps_ttm, 2) if eps_ttm else None,
                'surprise_history': surprises,
                'analyst_revisions': analyst_revisions,
            },
            'analyst': {
                'target_mean':    round(target_mean, 2) if target_mean else None,
                'target_high':    round(target_high, 2) if target_high else None,
                'target_low':     round(target_low, 2) if target_low else None,
                'target_upside':  target_upside,
                'num_analysts':   num_analysts,
                'recommendation': rec_key,
                'recommendation_mean': round(rec_mean, 1) if rec_mean else None,
                'recent_changes': recent_changes,
            },
            'short_interest': {
                'short_pct':      short_pct,
                'days_to_cover':  round(float(short_ratio), 1) if short_ratio else None,
                'squeeze_score':  squeeze_score,
                'squeeze_color':  squeeze_color,
                'squeeze_signal': squeeze_signal,
            },
            'news': news_items,
            'ts': time.time(),
            'status': 'done',  # must be present so get_catalyst() recognises completion
        }
        _catalyst_jobs[ticker] = _clean(result)

    except Exception as e:
        _catalyst_jobs[ticker] = {'status': 'error', 'error': str(e), 'ts': time.time()}


@app.get("/catalyst")
def get_catalyst(ticker: str):
    """
    Run catalyst analysis SYNCHRONOUSLY and return result directly.

    Previous approach (background thread + polling) failed because Railway container
    restarts wipe the in-memory _catalyst_jobs dict mid-job, causing infinite 'processing'
    loops. Running synchronously avoids this — the HTTP response carries the result directly.

    Railway HTTP timeout is 180s; _run_catalyst has a 55s wall-clock deadline, so we
    complete well within that. Memory cache (5 min TTL) avoids re-running on repeat visits.
    """
    ticker = ticker.upper().strip()
    now = time.time()
    # Serve from memory cache if fresh — avoids re-running on hot requests
    job = _catalyst_jobs.get(ticker)
    if job and job.get('status') == 'done' and now - job.get('ts', 0) < _CATALYST_TTL:
        return job
    # Run synchronously — blocks until complete (max 55s per _run_catalyst deadline)
    _run_catalyst(ticker)
    result = _catalyst_jobs.get(ticker)
    if not result or result.get('status') != 'done':
        err = (result or {}).get('error', 'Catalyst analysis failed')
        raise HTTPException(status_code=503, detail=err)
    return result


@app.get("/catalyst/status")
def get_catalyst_status(ticker: str):
    ticker = ticker.upper().strip()
    job = _catalyst_jobs.get(ticker)
    if not job:
        return {"status": "not_started"}
    return job


@app.post("/catalyst/ai-summary")
def catalyst_ai_summary(payload: dict):
    """AI analyst generates comprehensive catalyst assessment in plain English."""
    ticker   = payload.get("ticker", "").upper()
    cat_data = payload.get("catalyst_data", {})
    fund_ctx = payload.get("fundamentals_summary", {})

    if not ticker or not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=400, detail="ticker required")

    import json as _json
    ea  = cat_data.get('earnings', {})
    an  = cat_data.get('analyst', {})
    si  = cat_data.get('short_interest', {})
    news = cat_data.get('news', [])
    price = cat_data.get('price')

    # Format earnings surprise history
    surp_txt = ''
    for s in ea.get('surprise_history', []):
        beat = '✅ BEAT' if s.get('beat') else ('❌ MISSED' if s.get('beat') is False else '—')
        surp_txt += f"  {s.get('date','')}: Est ${s.get('estimate','?')} → Actual ${s.get('actual','?')} ({'+' if (s.get('surprise_pct') or 0) > 0 else ''}{s.get('surprise_pct','?')}%) {beat}\n"

    # Format recent analyst changes
    changes_txt = ''
    for c in an.get('recent_changes', []):
        changes_txt += f"  {c.get('date','')} | {c.get('firm','')} | {c.get('action','')} | {c.get('from_grade','')} → {c.get('to_grade','')}\n"

    # Format news headlines
    news_txt = ''
    for n in news[:6]:
        news_txt += f"  • {n.get('title','')}\n    {n.get('snippet','')[:120]}\n"

    rec_label = {
        'strongbuy': 'Strong Buy', 'buy': 'Buy', 'hold': 'Hold',
        'underperform': 'Underperform', 'sell': 'Sell'
    }.get((an.get('recommendation') or '').replace(' ','').lower(), an.get('recommendation', 'Unknown'))

    prompt = f"""You are a senior equity analyst. Give a sharp, concise catalyst briefing for {ticker} at ${price}. Plain English only — no jargon without explanation. Be direct and specific.

DATA:
- Next earnings: {ea.get('next_date', 'Unknown')} ({ea.get('days_to', '?')} days away)
- EPS estimate: ${ea.get('eps_estimate', 'N/A')} | Rev estimate: {'{:,.0f}'.format(ea.get('rev_estimate_avg')) if ea.get('rev_estimate_avg') else 'N/A'}
- Beat/miss history (last 4Q): {surp_txt or 'N/A'}
- Rev growth YoY: {ea.get('analyst_revisions', {}).get('revenue_growth_yoy', 'N/A')}% | EPS growth: {ea.get('analyst_revisions', {}).get('earnings_growth_yoy', 'N/A')}%
- Analyst consensus: {rec_label} | Target: ${an.get('target_mean', '?')} ({an.get('target_upside', '?')}% upside) | {an.get('num_analysts', '?')} analysts
- Recent changes: {changes_txt or 'None'}
- Short float: {si.get('short_pct', '?')}% | Days to cover: {si.get('days_to_cover', '?')} | Squeeze: {si.get('squeeze_score', '?')}
- News: {news_txt or 'None'}

Write exactly 5 SHORT sections (2-4 sentences each). Use these exact headers on their own line:

▸ EARNINGS TIMING
Should I enter before or after earnings? State the date, the risk/reward, and what the beat history suggests. Be direct.

▸ ANALYST DIRECTION
Is sentiment improving or stagnating? Focus on direction of change, not just the rating. One or two sentences max on what recent moves signal.

▸ SQUEEZE POTENTIAL
Is short interest meaningful? If <5% float shorted, say it's not a factor. If high, explain what a squeeze means in one sentence.

▸ WHAT'S PRICED IN
Based on news, what concern or theme is the market focused on? If that concern is resolved, the stock re-rates. If it's valid, it's a risk.

▸ VERDICT
One clear recommendation: what's the key event to watch and when. What does the investor do now vs. after earnings. 2 sentences max.

Total length: 200-250 words. No long paragraphs. Specific numbers and dates."""

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=600,
        messages=[{"role": "user", "content": prompt}],
    )
    return {"summary": resp.content[0].text.strip()}


# ══════════════════════════════════════════════════════
# SECTION 6 — DECISION ANALYSIS
# ══════════════════════════════════════════════════════

@app.post("/decision/ai-challenge")
async def decision_ai_challenge(payload: dict):
    ticker    = payload.get("ticker", "")
    direction = payload.get("direction", "long")   # 'long' | 'short'
    thesis    = payload.get("thesis", "")
    signals   = payload.get("signals", [])
    fund      = payload.get("fundamentals_summary") or {}
    tech      = payload.get("technical_summary") or {}
    cat       = payload.get("catalyst_summary") or {}
    dcf       = payload.get("dcf_summary") or {}

    sig_txt = "\n".join([f"  {s['label']}: {s['signal'].upper()} — {s['status']} — {s.get('detail','')}" for s in signals])

    # ── Optional: fetch fresh web context via Tavily ──
    web_ctx = ""
    if TAVILY_API_KEY:
        import requests as _req2
        try:
            tv = _req2.post('https://api.tavily.com/search', json={
                'api_key': TAVILY_API_KEY,
                'query': f'{ticker} stock analysis revenue growth segments business outlook 2025 2026',
                'search_depth': 'basic', 'max_results': 4, 'include_answer': True
            }, timeout=8)
            if tv.ok:
                tvj = tv.json()
                if tvj.get('answer'):
                    web_ctx += f"\nWEB RESEARCH SUMMARY: {tvj['answer'][:600]}"
                for r in tvj.get('results', [])[:3]:
                    web_ctx += f"\n• {r.get('title','')}: {(r.get('content',''))[:200]}"
        except Exception:
            pass

    if direction == "long":
        role_desc = "a seasoned short-seller and hedge fund bear analyst"
        opp_role = "BULL"
        instruction = """Challenge this bull thesis with institutional-grade depth. You must:
1. Break down the DCF implied growth rate by business segment — what revenue each segment would need to deliver, and whether that is realistic given current trajectory and market size constraints.
2. Identify the single most dangerous assumption in the thesis and stress-test it with specific numbers.
3. Connect the technical picture, valuation, and fundamental data to show why the risk/reward is unfavourable.
Be brutally specific — cite exact figures from the data provided."""
    else:
        role_desc = "a top-tier long-only fund manager and hedge fund bull analyst"
        opp_role = "BEAR"
        instruction = """Challenge this bear thesis with institutional-grade depth. You must:
1. Break down what the company's key business segments could realistically achieve and how that maps to a credible growth path — use specific segment-level logic.
2. Identify what the bear is most likely wrong about — cite specific data that contradicts their view.
3. Connect catalyst timing, technical setup, and valuation to show why the upside case is underappreciated.
Be specific — cite exact figures from the data provided."""

    prompt = f"""You are {role_desc} reviewing an investment thesis on {ticker}.

INVESTOR'S {direction.upper()} THESIS:
"{thesis}"

QUANTITATIVE CONTEXT:
- DCF fair value: {dcf.get('equity_ps','—')} vs current price {dcf.get('price','—')} — implied revenue growth baked in: {dcf.get('implied_growth','—')}%
- Signals: {sig_txt}
- Fundamentals: Quality={fund.get('quality',{})}, Multiples={fund.get('multiples',{})}
- Technical: Trend={tech.get('trend','—')}, Momentum={tech.get('momentum','—')}
- Catalyst: Next earnings={cat.get('earnings',{}).get('next_date','—')}, Analyst consensus={cat.get('analyst',{}).get('recommendation','—')}, Short squeeze={cat.get('short_interest',{}).get('squeeze_score','—')}
{web_ctx}

{instruction}

Then write a VERDICT paragraph that does two things:
(a) "Your {direction} thesis is correct if..." — state the specific conditions (metrics, events, timeframe) that would validate it.
(b) Give your judgemental probability: "I assign X% probability to this thesis playing out over the next 12 months because..." — be direct, not wishy-washy.

Respond in this EXACT JSON format (no markdown, no extra text):
{{
  "counters": [
    {{"title": "Short counter-argument title", "argument": "3-4 sentences with specific numbers, segment breakdowns, and data references. Connect dots across fundamentals, valuation and technicals."}},
    {{"title": "Short counter-argument title", "argument": "3-4 sentences with specific numbers, segment breakdowns, and data references."}},
    {{"title": "Short counter-argument title", "argument": "3-4 sentences with specific numbers, segment breakdowns, and data references."}}
  ],
  "summary": "Your {direction} thesis is correct if [specific conditions]. I assign [X]% probability to this playing out over 12 months because [specific reasoning connecting valuation, fundamentals, and catalysts]."
}}"""

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    resp = client.messages.create(
        model="claude-sonnet-4-5",
        max_tokens=1800,
        messages=[{"role": "user", "content": prompt}],
    )
    import json as _json2, re as _re2
    raw = resp.content[0].text.strip()
    # Strip markdown code fences if present
    raw = _re2.sub(r'^```(?:json)?\s*', '', raw)
    raw = _re2.sub(r'\s*```$', '', raw.strip())
    try:
        result = _json2.loads(raw)
    except Exception:
        result = {"counters": [], "summary": raw}
    return result


# ══════════════════════════════════════════════════════
# ══════════════════════════════════════════════════════
# FIX 9 — SHARED CONTRADICTION CHECK FUNCTION
# Called both by /committee/report and returned inline during Copilot chat
# ══════════════════════════════════════════════════════

def _run_contradiction_checks(sections: dict, live_price) -> list:
    """Run 5 deterministic contradiction checks. Returns list of flag strings (empty = no contradictions)."""
    fund = sections.get("fundamentals", {})
    dcf  = sections.get("dcf", {})
    tech = sections.get("technical", {})
    risk = sections.get("risk", {})
    cat  = sections.get("catalyst", {})
    conv = sections.get("conviction", {})
    flags = []

    # 1. Bullish margin outlook in fundamentals thesis but bear/base DCF scenario
    fund_thesis  = (fund.get("thesis_statement") or "").lower()
    dcf_scenario = (dcf.get("explicit_inputs") or {}).get("selected_scenario", "")
    if any(w in fund_thesis for w in ["margin expansion", "margin improvement", "improving margins"]) \
       and dcf_scenario in ("bear", "base"):
        flags.append(f"CONTRADICTION: Fundamentals thesis states margin expansion, but DCF scenario is '{dcf_scenario}'. These imply different margin trajectories.")

    # 2. High DCF implied upside but low valuation conviction score
    dcf_upside = (dcf.get("explicit_inputs") or {}).get("implied_upside_pct")
    val_score  = ((conv.get("explicit_inputs") or {}).get("signal_scores") or {}).get("valuation")
    if dcf_upside is not None and val_score is not None and dcf_upside > 30 and val_score < 5:
        flags.append(f"CONTRADICTION: DCF implies {dcf_upside}% upside but valuation conviction score is {val_score}/10. High upside with low confidence is internally inconsistent.")

    # 3. Short technical direction but strong business quality rating
    tech_dir   = (tech.get("explicit_inputs") or {}).get("direction", "")
    fund_qual  = (fund.get("explicit_inputs") or {}).get("quality_rating", "")
    if tech_dir == "short" and fund_qual == "strong":
        flags.append("CONTRADICTION: Technical direction is SHORT but fundamentals quality rating is STRONG. Shorting a high-quality business requires a specific catalyst — not addressed.")

    # 4. Stop-loss implies >2% portfolio loss at stated position size
    stop_price = (risk.get("explicit_inputs") or {}).get("stop_loss_price")
    pos_size   = (conv.get("explicit_inputs") or {}).get("position_size_pct")
    if stop_price and live_price and pos_size:
        try:
            downside_pct   = abs(float(live_price) - float(stop_price)) / float(live_price)
            portfolio_loss = downside_pct * (float(pos_size) / 100)
            if portfolio_loss > 0.02 and float(pos_size) > 5:
                flags.append(f"CONTRADICTION: Stop at {stop_price} implies {portfolio_loss*100:.1f}% portfolio loss at {pos_size}% position — exceeds 2% portfolio risk rule.")
        except (TypeError, ValueError):
            pass

    # 5. Negative catalyst language but bullish year-1 DCF growth
    cat_thesis     = (cat.get("thesis_statement") or "").lower()
    dcf_yr1_growth = (dcf.get("explicit_inputs") or {}).get("revenue_growth_yr1")
    if any(w in cat_thesis for w in ["negative", "miss", "downgrade", "warning", "risk"]) \
       and dcf_yr1_growth is not None and float(dcf_yr1_growth) > 10:
        flags.append(f"CONTRADICTION: Catalyst flags near-term negative risk, but DCF year-1 revenue growth is {dcf_yr1_growth}%. Short-term headwind not reflected in the model.")

    return flags


# ══════════════════════════════════════════════════════
# FIX 7 — DIALOGUE SUMMARISE ENDPOINT
# Called by frontend when user moves away from a section
# Compresses the Copilot dialogue into a 3-5 sentence summary for the Committee
# ══════════════════════════════════════════════════════

@app.post("/session/summarise")
def summarise_section_dialogue(payload: dict):
    """Compress a section's Copilot dialogue into a dialogue_summary for the Committee."""
    section_name = payload.get("section_name", "unknown")
    ticker       = payload.get("ticker", "").upper()
    messages     = payload.get("messages", [])

    if not messages:
        return {"dialogue_summary": ""}

    transcript = "\n".join([
        f"{m['role'].upper()}: {m['content']}"
        for m in messages[-20:]
    ])

    summary_prompt = f"""You are summarising a research dialogue about the {section_name} section for {ticker}.
The analyst has just finished this section. Compress the key conclusions, explicit inputs provided, and any unresolved questions into 3-5 sentences.
Focus on what changed in the analyst's thinking, not the process. Do not repeat data already in structured section outputs.

DIALOGUE:
{transcript}"""

    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=300,
        messages=[{"role": "user", "content": summary_prompt}],
    )
    return {"dialogue_summary": resp.content[0].text.strip()}


# ══════════════════════════════════════════════════════
# FIX 10 — IN-MEMORY ENTITLEMENT TRACKING
# Red Team and Committee are premium features with per-session limits
# Keyed by session_id (until auth is re-enabled, then switch to user_id)
# ══════════════════════════════════════════════════════

_SESSION_RED_TEAM_LIMIT  = 3   # Red Team uses per calendar month per user
_SESSION_COMMITTEE_LIMIT = 2   # Committee reports per calendar month per user

def _check_and_deduct_entitlement(session_id: str, key: str, limit: int):
    """Raise 403 if entitlement exhausted, otherwise deduct 1.
    Keyed by authenticated email (from session_id = session token). Resets monthly.
    Falls back to allow if session_id is absent (unauthenticated / pre-auth phase)."""
    if not session_id:
        return  # unauthenticated — allow for now
    # Resolve email from session token
    email = None
    try:
        from datetime import timezone as _tz
        _u = _auth_get_session_user(session_id)
        if _u:
            email = _u.get("email")
    except Exception:
        pass
    if not email:
        return  # can't identify user — allow

    this_month = datetime.now(timezone.utc).strftime("%Y-%m")
    col = "red_team_used" if "red_team" in key else "committee_used"
    label = "Red Team" if "red_team" in key else "Committee"
    try:
        conn = _auth_db()
        row = conn.execute("SELECT red_team_used, committee_used, reset_month FROM entitlements WHERE email=?",
                           (email,)).fetchone()
        if not row or row["reset_month"] != this_month:
            # First use this month — reset counters
            conn.execute("""
                INSERT INTO entitlements (email, red_team_used, committee_used, reset_month)
                VALUES (?,0,0,?)
                ON CONFLICT(email) DO UPDATE SET red_team_used=0, committee_used=0, reset_month=excluded.reset_month
            """, (email, this_month))
            conn.commit()
            used = 0
        else:
            used = row[col] or 0
        if used >= limit:
            conn.close()
            raise HTTPException(status_code=403, detail=f"No {label} uses remaining this month.")
        conn.execute(f"UPDATE entitlements SET {col}={col}+1 WHERE email=?", (email,))
        conn.commit()
        conn.close()
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Entitlements] error: {e}")
        # Fail-open: allow if DB error


# INVESTMENT COMMITTEE REPORT
# ══════════════════════════════════════════════════════

@app.post("/committee/report")
def committee_report(payload: dict):
    """Fintiq Investment Committee — reviews compiled session, runs pre-checks, produces structured report."""
    import json as _cjson
    import re as _cre

    _committee_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    # Fix 10: entitlement check — 2 Committee reports per session
    session_id = payload.get("session_id", "")
    _check_and_deduct_entitlement(session_id, "committee_remaining", _SESSION_COMMITTEE_LIMIT)

    ticker        = payload.get("ticker", "UNKNOWN")
    live_price    = payload.get("live_price")
    analysis_date = payload.get("analysis_date", "")
    sections      = payload.get("sections", {})
    dcf_state     = payload.get("dcf_state") or {}   # live DCF slider values from frontend _vs
    all_flags     = payload.get("all_flags", [])
    all_conclusions = payload.get("all_conclusions", [])

    fund  = sections.get("fundamentals", {})
    dcf   = sections.get("dcf", {})
    tech  = sections.get("technical", {})
    risk  = sections.get("risk", {})
    cat   = sections.get("catalyst", {})
    conv  = sections.get("conviction", {})

    # ── 5 DETERMINISTIC CONTRADICTION PRE-CHECKS (shared function) ──
    pre_flags = _run_contradiction_checks(sections, live_price)
    pre_flags_text = "\n".join(pre_flags) if pre_flags else "No deterministic contradictions detected in pre-check."

    # ── BUILD COMPILED CONTEXT FOR THE MODEL ──
    def summarise_section(name, sec):
        ei = sec.get("explicit_inputs") or {}
        conclusions = sec.get("conclusions") or []
        thesis = sec.get("thesis_statement") or ""
        dialogue = sec.get("dialogue_summary") or ""
        conc_text = " | ".join([c.get("value","") for c in conclusions[:5]]) if conclusions else ""
        return f"[{name.upper()}] status={sec.get('status','unknown')} thesis='{thesis}' explicit_inputs={_cjson.dumps(ei)} ai_dialogue_summary='{dialogue[:300]}' conclusions='{conc_text[:400]}'"

    compiled_text = "\n".join([
        summarise_section("fundamentals", fund),
        summarise_section("dcf", dcf),
        summarise_section("technical", tech),
        summarise_section("risk", risk),
        summarise_section("catalyst", cat),
        summarise_section("conviction", conv),
    ])

    dcf_ctx = f"\nDCF SLIDER STATE: {_cjson.dumps(dcf_state)[:800]}" if dcf_state else ""

    prompt = f"""You are the chair of a buy-side Investment Committee at a top-tier hedge fund. A junior analyst has just presented their deep-dive on {ticker} (current price: {live_price}, date: {analysis_date}). You are reviewing both the QUALITY of their work AND providing your own institutional-grade assessment.

Your report must visibly reference the analyst's specific numbers, conclusions, and stated thesis. A report that could have been written without their inputs is a failure.

PRE-CHECKS (deterministic contradictions already flagged by our system):
{pre_flags_text}

COMPILED ANALYST SESSION:
{compiled_text}{dcf_ctx}

ALL UNRESOLVED FLAGS: {_cjson.dumps(all_flags)[:800]}

Produce a JSON report with exactly these fields. Return only valid JSON, no markdown fences.

{{
  "thesis": "First 2 sentences: articulate the analyst's core investment thesis in your own words, synthesising their stated conclusions across all sections. Then 2-3 sentences of committee verdict: Is this thesis internally consistent? Is the conviction level appropriate given the evidence quality? Where is the argument strongest and where does it rely on assumptions that haven't been tested? Be direct — if the thesis is flawed, say so.",

  "bull_case": "You are the committee chair speaking directly to the analyst. Construct the most compelling bull case for {ticker} using the 5-dimension framework — EACH dimension must reference specific numbers from their session data: (1) FUNDAMENTAL: What does the business quality, moat, and margin trajectory support for the bull? Reference actual ROIC, FCF, revenue growth figures. (2) VALUATION: If the analyst's DCF growth assumptions prove correct, what is the implied fair value and upside? Reference their stated WACC and growth inputs. (3) TECHNICAL: What does the chart structure, key support levels, and options positioning suggest about the bull entry case? Reference specific price levels. (4) RISK: What do the Monte Carlo P75/P90 simulation outcomes show for the bull scenario? How should the bull size their position? (5) CATALYST: Which specific upcoming events or fundamental improvements are the most likely positive triggers? Write 200+ words minimum. This is a senior analyst's best articulation of the bull case — not a list, not generic sentences.",

  "bear_case": "Same 5-dimension framework as bull_case but the bear case. For each dimension, articulate the most credible failure mode drawing from the analyst's own session data: (1) FUNDAMENTAL: What does the revenue trajectory, margin gap, or competitive positioning suggest could go wrong? Use their actual numbers. (2) VALUATION: If growth disappoints or margin assumptions don't hold, what does the DCF imply for downside? What is the bear-case price? (3) TECHNICAL: What chart signals or options flow data point to the bear case? At what price does the technical thesis break? (4) RISK: What do the P10/P25 simulation outcomes show? How quickly could a bear scenario develop given the volatility profile? (5) CATALYST: What specific events or macro conditions would trigger the bear case? Which catalyst risk is the analyst NOT adequately pricing in? Write 200+ words minimum. Be specific and direct.",

  "contradictions": "Numbered list. Each entry names two specific conclusions in the analyst's session that cannot simultaneously be true, and explains why. Include all pre-check findings. Do not soften. If none beyond pre-checks, say so explicitly.",

  "missing_evidence": "Numbered list of 4-5 specific material factors the analyst did not address, each with one sentence on why it matters for this thesis. Be specific to {ticker} — not generic investment checklist items.",

  "conditions": "Three sections as plain prose: THESIS HOLDS IF: [list 2-3 specific, measurable conditions drawn from the analyst's own inputs — e.g. 'Revenue growth recovers to at least X% in FY+1']. THESIS WEAKENS IF: [list 2 specific warning signs to watch]. INVALIDATION CONDITION: [one sentence — the single event or data point that, if it happens, definitively breaks this thesis and requires immediate reassessment].",

  "valuation_range": {{
    "bear": "Estimate the bear-case fair value as a price (e.g. $XX.XX) based on DCF inputs with pessimistic assumptions — lower growth, compressed margins. If WACC and growth inputs are available in the compiled data, derive a specific price. Otherwise write N/A.",
    "base": "Estimate the base-case fair value using the analyst's stated DCF inputs as-is. If inputs are available, derive a specific price. Otherwise write N/A.",
    "bull": "Estimate the bull-case fair value with optimistic assumptions — higher growth rates, margin expansion to upper end of stated range. If inputs are available, derive a specific price. Otherwise write N/A."
  }},

  "confidence": {{
    "evidence_quality": "High | Medium | Low",
    "assumption_reliability": "High | Medium | Low",
    "unresolved_material_questions": <integer count of genuinely material unknowns>,
    "most_significant_unknown": "One sentence naming the single biggest open question that, if answered, would most change the investment conclusion."
  }}
}}"""

    try:
        resp = _committee_client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=5000,  # was 3500 — bull+bear 200+ words each easily hits 3500 mid-JSON
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Committee AI error: {str(e)[:200]}")
    raw = resp.content[0].text.strip()
    raw = _cre.sub(r'^```(?:json)?\s*', '', raw)
    raw = _cre.sub(r'\s*```$', '', raw.strip())
    try:
        result = _cjson.loads(raw)
        # Ensure confidence is always an object, never a number
        if isinstance(result.get("confidence"), (int, float)):
            result["confidence"] = {
                "evidence_quality": "Medium",
                "assumption_reliability": "Medium",
                "unresolved_material_questions": 0,
                "most_significant_unknown": "See missing evidence section above."
            }
        return result
    except Exception:
        return {"thesis": raw, "bull_case": "", "bear_case": "", "contradictions": pre_flags_text,
                "missing_evidence": "", "conditions": "", "valuation_range": {},
                "confidence": {"evidence_quality": None, "assumption_reliability": None,
                               "unresolved_material_questions": None, "most_significant_unknown": None}}


# ════════════════════════════════════════════════════════════════════════════════
#  SECTION 7 — ALPHA SCANNER
#  Daily intelligence feed for US micro/nano-cap stocks ($10M–$300M market cap)
#  Data sources: OpenBB (screener, insider trades, short interest, financials)
#                SEC EDGAR full-text API (MD&A language drift)
#                SAM.gov API (federal contract awards)
#  Runs: daily cron at 06:00 UTC via /alpha-scanner/run (REFRESH_TOKEN protected)
#  Storage: SQLite at /data/alpha_scanner.db (Railway persistent volume — survives redeploy)
#           Falls back to /tmp if /data not mounted (local dev)
# ════════════════════════════════════════════════════════════════════════════════

import sqlite3, re, hashlib
from datetime import date, timezone

# ── SQLite setup ───────────────────────────────────────────────────────────────
_AS_DB = "/data/alpha_scanner.db" if os.path.isdir("/data") else "/tmp/alpha_scanner.db"

def _as_db():
    """Return a connection to the Alpha Scanner SQLite DB, creating tables if needed."""
    conn = sqlite3.connect(_AS_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS universe (
            ticker           TEXT PRIMARY KEY,
            name             TEXT,
            market_cap       REAL,
            avg_volume       REAL,
            inst_own         REAL,
            sector           TEXT,
            updated_at       TEXT,
            last_scanned_ld  TEXT,
            last_scanned_fin TEXT
        )
    """)
    # Add scan-tracking columns to existing DBs
    for col in ["last_scanned_ld TEXT", "last_scanned_fin TEXT"]:
        try:
            conn.execute(f"ALTER TABLE universe ADD COLUMN {col}")
        except Exception:
            pass
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id            TEXT PRIMARY KEY,
            ticker        TEXT NOT NULL,
            name          TEXT DEFAULT '',
            market_cap    REAL DEFAULT 0,
            sector        TEXT DEFAULT '',
            signal_type   TEXT NOT NULL,
            direction     TEXT NOT NULL,
            conviction    INTEGER NOT NULL,
            title         TEXT,
            thesis        TEXT,
            raw_data      TEXT,
            status        TEXT DEFAULT 'active',
            first_seen    TEXT NOT NULL,
            last_updated  TEXT NOT NULL,
            price_at_signal REAL,
            resolved_at   TEXT,
            resolution    TEXT
        )
    """)
    # Add new columns to existing DBs that predate this schema
    for col, typedef in [("name","TEXT DEFAULT ''"), ("market_cap","REAL DEFAULT 0"), ("sector","TEXT DEFAULT ''")]:
        try:
            conn.execute(f"ALTER TABLE signals ADD COLUMN {col} {typedef}")
        except Exception:
            pass  # Column already exists
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_ticker ON signals(ticker)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_status ON signals(status)")
    conn.commit()
    return conn


# ── Universe screener ──────────────────────────────────────────────────────────
# ── XBRL financial data fetcher ───────────────────────────────────────────────
def _fetch_xbrl_facts(cik: str) -> dict:
    """
    Fetch all XBRL reported facts for a company from SEC EDGAR.
    Returns the full companyfacts JSON (cached in memory for 24h per CIK).
    """
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "fintiq imran.khakwany@gmail.com"})
        if r.ok:
            return r.json()
    except Exception:
        pass
    return {}


def _xbrl_series(facts: dict, concept: str, form: str = "10-K", n: int = 4) -> list:
    """
    Extract the last n reported values for a GAAP concept from XBRL facts.
    form: '10-K' for annual, '10-Q' for quarterly.
    Returns list of {val, period_end, filed} dicts, most recent first.
    Tries multiple common concept name variants.
    """
    gaap = facts.get("facts", {}).get("us-gaap", {})

    # Try concept variants (SEC uses different names across companies/years)
    variants = {
        "Revenue":           ["Revenues","RevenueFromContractWithCustomerExcludingAssessedTax",
                               "RevenueFromContractWithCustomerIncludingAssessedTax","SalesRevenueNet",
                               "SalesRevenueGoodsNet","RevenuesNetOfInterestExpense"],
        "NetIncome":         ["NetIncomeLoss","NetIncomeLossAvailableToCommonStockholdersBasic",
                               "ProfitLoss","NetIncomeLossAttributableToParentEntity"],
        "OperatingIncome":   ["OperatingIncomeLoss","IncomeLossFromContinuingOperationsBeforeIncomeTaxes"],
        "GrossProfit":       ["GrossProfit"],
        "COGS":              ["CostOfRevenue","CostOfGoodsAndServicesSold","CostOfGoodsSold",
                               "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization"],
        "TotalAssets":       ["Assets"],
        "CurrentAssets":     ["AssetsCurrent"],
        "CurrentLiabilities":["LiabilitiesCurrent"],
        "TotalLiabilities":  ["Liabilities"],
        "LongTermDebt":      ["LongTermDebt","LongTermDebtNoncurrent","LongTermNotesPayable",
                               "SeniorLongTermNotes"],
        "Cash":              ["CashAndCashEquivalentsAtCarryingValue","CashCashEquivalentsAndShortTermInvestments",
                               "CashAndCashEquivalentsPeriodIncreaseDecrease"],
        "OperatingCF":       ["NetCashProvidedByUsedInOperatingActivities"],
        "RetainedEarnings":  ["RetainedEarningsAccumulatedDeficit"],
        "SharesOutstanding": ["CommonStockSharesOutstanding","CommonStockSharesIssued"],
        "InterestExpense":   ["InterestExpense","InterestAndDebtExpense","InterestExpenseDebt"],
        "SGA":               ["SellingGeneralAndAdministrativeExpense","GeneralAndAdministrativeExpense"],
        "Depreciation":      ["DepreciationDepletionAndAmortization","DepreciationAndAmortization",
                               "Depreciation"],
        "AccountsReceivable":["AccountsReceivableNetCurrent","ReceivablesNetCurrent",
                               "AccountsAndNotesReceivableNet"],
        "Inventory":         ["InventoryNet","InventoryGross"],
        "WorkingCapital":    ["WorkingCapitalNet"],
        "CapEx":             ["PaymentsToAcquirePropertyPlantAndEquipment",
                               "PaymentsForCapitalImprovements"],
        "Dividends":         ["PaymentsOfDividends","PaymentsOfDividendsCommonStock"],
        "StockIssuance":     ["ProceedsFromIssuanceOfCommonStock",
                               "ProceedsFromIssuanceOfSharesUnderIncentiveAndShareBasedCompensationPlans"],
        "BookValue":         ["StockholdersEquity","StockholdersEquityAttributableToParent"],
    }

    names_to_try = variants.get(concept, [concept])

    for name in names_to_try:
        node = gaap.get(name)
        if not node:
            continue
        units = node.get("units", {})
        # Try USD units first, then shares
        data = units.get("USD") or units.get("shares") or units.get("pure") or []
        if not data:
            continue

        # Filter to the right form type
        filtered = [
            d for d in data
            if d.get("form") == form
            and d.get("val") is not None
            and d.get("end")
        ]

        # Only use data from the last 6 years — prevents stale concept mixing
        # when a company switches XBRL concept names (e.g. pre/post ASC 606)
        cutoff_year = str(datetime.now().year - 6)
        filtered = [d for d in filtered if d.get("end","") >= cutoff_year]

        # For 10-K: prefer annual periods (start to end ~365 days)
        # For 10-Q: prefer quarterly periods
        if form == "10-K":
            filtered = [d for d in filtered if d.get("start") and
                        abs((datetime.strptime(d["end"],"%Y-%m-%d") -
                             datetime.strptime(d["start"],"%Y-%m-%d")).days - 365) < 60]
        elif form == "10-Q":
            filtered = [d for d in filtered if d.get("start") and
                        abs((datetime.strptime(d["end"],"%Y-%m-%d") -
                             datetime.strptime(d["start"],"%Y-%m-%d")).days - 91) < 30]

        # Sort by period end, most recent first; deduplicate by end date
        seen = set()
        results = []
        for d in sorted(filtered, key=lambda x: x["end"], reverse=True):
            if d["end"] not in seen:
                seen.add(d["end"])
                results.append({"val": float(d["val"]), "period": d["end"], "filed": d.get("filed","")})
            if len(results) >= n:
                break

        if results:
            return results

    return []


def _xbrl_point(facts: dict, concept: str, form: str = "10-K") -> list:
    """
    Extract balance sheet point-in-time values (instant, not period).
    Used for Assets, Liabilities, Cash, Shares.
    """
    gaap = facts.get("facts", {}).get("us-gaap", {})

    variants = {
        "TotalAssets":        ["Assets"],
        "CurrentAssets":      ["AssetsCurrent"],
        "CurrentLiabilities": ["LiabilitiesCurrent"],
        "TotalLiabilities":   ["Liabilities"],
        "LongTermDebt":       ["LongTermDebt","LongTermDebtNoncurrent"],
        "Cash":               ["CashAndCashEquivalentsAtCarryingValue",
                                "CashCashEquivalentsAndShortTermInvestments"],
        "RetainedEarnings":   ["RetainedEarningsAccumulatedDeficit"],
        "SharesOutstanding":  ["CommonStockSharesOutstanding","CommonStockSharesIssued"],
        "BookValue":          ["StockholdersEquity","StockholdersEquityAttributableToParent"],
        "AccountsReceivable": ["AccountsReceivableNetCurrent","ReceivablesNetCurrent"],
        "Inventory":          ["InventoryNet"],
    }

    names_to_try = variants.get(concept, [concept])
    n = 5  # fetch 5 to cover 4 periods

    for name in names_to_try:
        node = gaap.get(name)
        if not node:
            continue
        units = node.get("units", {})
        data = units.get("USD") or units.get("shares") or []
        if not data:
            continue

        # Instant values (balance sheet) — filter by form type via filed date proximity
        instant = [d for d in data if not d.get("start") and d.get("end") and d.get("val") is not None]
        if not instant:
            # Some companies report as period — fall back
            instant = [d for d in data if d.get("end") and d.get("val") is not None]

        # Deduplicate by end date, most recent first
        seen = set()
        results = []
        for d in sorted(instant, key=lambda x: x["end"], reverse=True):
            if d["end"] not in seen:
                seen.add(d["end"])
                results.append({"val": float(d["val"]), "period": d["end"], "filed": d.get("filed","")})
            if len(results) >= n:
                break

        if results:
            return results

    return []


def _safe_div(a, b):
    """Safe division — returns None if denominator is zero or either is None."""
    if a is None or b is None or b == 0:
        return None
    return a / b


def _pct_change(new, old):
    """Percentage change from old to new. Returns None if inputs invalid."""
    if old is None or new is None or old == 0:
        return None
    return (new - old) / abs(old)


# ── Five-module financial intelligence calculator ─────────────────────────────
def _compute_financial_modules(facts: dict, form: str = "10-K", n: int = 4) -> dict:
    """
    Run all 5 financial intelligence modules on XBRL data.
    form: '10-K' (annual) or '10-Q' (quarterly)
    Returns dict of computed metrics per period, ready for Claude.
    """
    def get(concept):
        if concept in ["TotalAssets","CurrentAssets","CurrentLiabilities","TotalLiabilities",
                       "LongTermDebt","Cash","RetainedEarnings","SharesOutstanding",
                       "BookValue","AccountsReceivable","Inventory"]:
            return _xbrl_point(facts, concept)
        return _xbrl_series(facts, concept, form=form, n=n)

    # ── Fetch all raw series ──
    revenue        = get("Revenue")
    net_income     = get("NetIncome")
    op_income      = get("OperatingIncome")
    gross_profit   = get("GrossProfit")
    cogs           = get("COGS")
    total_assets   = get("TotalAssets")
    curr_assets    = get("CurrentAssets")
    curr_liab      = get("CurrentLiabilities")
    total_liab     = get("TotalLiabilities")
    lt_debt        = get("LongTermDebt")
    cash           = get("Cash")
    op_cf          = get("OperatingCF")
    retained_earn  = get("RetainedEarnings")
    shares         = get("SharesOutstanding")
    interest_exp   = get("InterestExpense")
    sga            = get("SGA")
    depreciation   = get("Depreciation")
    ar             = get("AccountsReceivable")
    inventory      = get("Inventory")
    book_value     = get("BookValue")
    capex          = get("CapEx")
    dividends      = get("Dividends")

    def v(series, i=0):
        """Get value at index i from a series, or None."""
        if series and len(series) > i:
            return series[i]["val"]
        return None

    def p(series, i=0):
        """Get period label at index i from a series, or None."""
        if series and len(series) > i:
            return series[i]["period"]
        return None

    periods = []
    period_count = max(len(revenue), len(net_income), len(total_assets), 1)
    period_count = min(period_count, n)

    results = []

    for i in range(period_count):
        period_label = (p(revenue, i) or p(total_assets, i) or p(net_income, i) or f"Period-{i}")

        rev_i    = v(revenue, i)
        rev_prev = v(revenue, i+1)
        ni_i     = v(net_income, i)
        oi_i     = v(op_income, i)
        gp_i     = v(gross_profit, i)
        cogs_i   = v(cogs, i)
        ta_i     = v(total_assets, i)
        ta_prev  = v(total_assets, i+1)
        ca_i     = v(curr_assets, i)
        cl_i     = v(curr_liab, i)
        tl_i     = v(total_liab, i)
        ltd_i    = v(lt_debt, i)
        ltd_prev = v(lt_debt, i+1)
        cash_i   = v(cash, i)
        ocf_i    = v(op_cf, i)
        re_i     = v(retained_earn, i)
        sh_i     = v(shares, i)
        sh_prev  = v(shares, i+1)
        int_i    = v(interest_exp, i)
        sga_i    = v(sga, i)
        sga_prev = v(sga, i+1)
        dep_i    = v(depreciation, i)
        dep_prev = v(depreciation, i+1)
        ar_i     = v(ar, i)
        ar_prev  = v(ar, i+1)
        inv_i    = v(inventory, i)
        bv_i     = v(book_value, i)
        capex_i  = v(capex, i)
        div_i    = v(dividends, i)

        # ── MODULE 1: Earnings Quality (Beneish M-Score components) ──
        # Days Sales Receivable Index (DSRI) — receivables growing faster than revenue?
        dso_curr = _safe_div(ar_i, rev_i) * 365 if ar_i and rev_i else None
        dso_prev = _safe_div(ar_prev, rev_prev) * 365 if ar_prev and rev_prev else None
        dsri = _safe_div(dso_curr, dso_prev)

        # Gross Margin Index (GMI) — margins deteriorating?
        gm_curr = _safe_div(gp_i, rev_i) if gp_i and rev_i else (
            _safe_div((rev_i - cogs_i), rev_i) if rev_i and cogs_i else None
        )
        gm_prev = _safe_div(v(gross_profit, i+1), rev_prev) if v(gross_profit, i+1) and rev_prev else (
            _safe_div((rev_prev - v(cogs, i+1)), rev_prev) if rev_prev and v(cogs, i+1) else None
        )
        gmi = _safe_div(gm_prev, gm_curr)  # >1 = margins deteriorating

        # SGA Index — overhead growing faster than revenue?
        sgai = _safe_div(
            _safe_div(sga_i, rev_i),
            _safe_div(sga_prev, rev_prev)
        ) if sga_i and rev_i and sga_prev and rev_prev else None

        # Depreciation Index — slowing depreciation (hiding asset deterioration)?
        dep_rate_curr = _safe_div(dep_i, ((dep_i or 0) + (ta_i or 0))) if dep_i is not None else None
        dep_rate_prev = _safe_div(dep_prev, ((dep_prev or 0) + (ta_prev or 0))) if dep_prev is not None else None
        depi = _safe_div(dep_rate_prev, dep_rate_curr)  # >1 = slowing depreciation

        # Total Accruals to Total Assets
        accruals_ratio = _safe_div((ni_i - ocf_i) if ni_i and ocf_i else None, ta_i)

        # Asset Quality Index
        nca_curr = (ta_i - ca_i) if ta_i and ca_i else None
        nca_prev = (ta_prev - v(curr_assets, i+1)) if ta_prev and v(curr_assets, i+1) else None
        aqi = _safe_div(
            _safe_div(nca_curr, ta_i),
            _safe_div(nca_prev, ta_prev)
        ) if nca_curr and ta_i and nca_prev and ta_prev else None

        # Revenue Growth Index
        rev_growth = _pct_change(rev_i, rev_prev)
        sgi = _safe_div(rev_i, rev_prev)  # >1 = growing (not itself manipulation, but context)

        # Leverage Index
        lev_curr = _safe_div(tl_i, ta_i)
        lev_prev = _safe_div(v(total_liab, i+1), ta_prev)
        lvgi = _safe_div(lev_curr, lev_prev)  # >1 = leverage increasing

        # Beneish M-Score (simplified 5-variable version)
        # Pre-compute optional terms to avoid Python inline-ternary precedence bug
        m_score = None
        if all(x is not None for x in [dsri, gmi, aqi, sgai, accruals_ratio]):
            _sgi_term  = 0.892 * sgi  if sgi  is not None else 0.0
            _depi_term = 0.115 * depi if depi is not None else 0.0
            _lvgi_term = 0.327 * lvgi if lvgi is not None else 0.0
            m_score = round(
                -4.84
                + 0.920 * dsri
                + 0.528 * gmi
                + 0.404 * aqi
                + _sgi_term
                + _depi_term
                - 0.172 * sgai
                - _lvgi_term
                + 4.679 * accruals_ratio,
                3
            )

        # ── MODULE 2: Financial Health (Altman Z-Score) ──
        working_capital = (ca_i - cl_i) if ca_i and cl_i else None
        ebit = oi_i  # EBIT proxy = operating income

        # Market cap proxy from book value × P/B (we don't have live price in XBRL)
        # Use book value as proxy for equity market value (conservative)
        equity_proxy = bv_i if bv_i and bv_i > 0 else None

        z_score = None
        if all(x is not None for x in [working_capital, ta_i, re_i, ebit, equity_proxy, tl_i, rev_i]):
            if ta_i > 0 and tl_i > 0:
                z_score = round(
                    1.2 * _safe_div(working_capital, ta_i)
                    + 1.4 * _safe_div(re_i, ta_i)
                    + 3.3 * _safe_div(ebit, ta_i)
                    + 0.6 * _safe_div(equity_proxy, tl_i)
                    + 1.0 * _safe_div(rev_i, ta_i),
                    3
                )

        # Current ratio
        current_ratio = _safe_div(ca_i, cl_i)

        # Interest coverage
        interest_coverage = _safe_div(ebit, int_i) if ebit and int_i else None

        # Cash runway (quarters of operating cash burn)
        quarterly_burn = None
        cash_runway_qtrs = None
        if ocf_i and ocf_i < 0 and cash_i:
            if form == "10-Q":
                quarterly_burn = abs(ocf_i)
            else:
                quarterly_burn = abs(ocf_i) / 4
            cash_runway_qtrs = _safe_div(cash_i, quarterly_burn)

        # Debt growth
        debt_growth = _pct_change(ltd_i, ltd_prev)

        # ── MODULE 3: Business Quality (Piotroski F-Score) ──
        roa_curr = _safe_div(ni_i, ta_i)
        roa_prev_val = _safe_div(v(net_income, i+1), ta_prev) if v(net_income, i+1) and ta_prev else None

        f_roa_positive     = 1 if (roa_curr and roa_curr > 0) else 0
        f_ocf_positive     = 1 if (ocf_i and ocf_i > 0) else 0
        f_roa_improving    = 1 if (roa_curr and roa_prev_val and roa_curr > roa_prev_val) else 0
        f_accruals_ok      = 1 if (ocf_i and ni_i and ocf_i > ni_i) else 0
        f_debt_lower       = 1 if (ltd_i is not None and ltd_prev is not None and ltd_i <= ltd_prev) else 0
        f_current_ratio_ok = 1 if (current_ratio and current_ratio >= 1.0) else 0
        f_no_dilution      = 1 if (sh_i is not None and sh_prev is not None and sh_i <= sh_prev * 1.02) else 0
        f_margin_improving = 1 if (gm_curr and gm_prev and gm_curr > gm_prev) else 0
        asset_turn_curr    = _safe_div(rev_i, ta_i)
        asset_turn_prev    = _safe_div(rev_prev, ta_prev)
        f_asset_turn_ok    = 1 if (asset_turn_curr and asset_turn_prev and asset_turn_curr > asset_turn_prev) else 0

        piotroski = (f_roa_positive + f_ocf_positive + f_roa_improving + f_accruals_ok
                     + f_debt_lower + f_current_ratio_ok + f_no_dilution
                     + f_margin_improving + f_asset_turn_ok)

        # ── MODULE 4: Capital Allocation (Buffett) ──
        # Return on incremental capital
        ebit_prev    = v(op_income, i+1)
        capital_curr = (bv_i + ltd_i) if bv_i and ltd_i else bv_i
        capital_prev_val = v(book_value, i+1)
        ltd_prev_val = v(lt_debt, i+1)
        capital_prev = (capital_prev_val + ltd_prev_val) if capital_prev_val and ltd_prev_val else capital_prev_val
        roic = None
        if ebit and ebit_prev is not None and capital_curr and capital_prev and capital_curr != capital_prev:
            delta_ebit    = ebit - ebit_prev
            delta_capital = capital_curr - capital_prev
            roic = _safe_div(delta_ebit, abs(delta_capital))

        # Dilution rate
        dilution = _pct_change(sh_i, sh_prev) if sh_i and sh_prev else None

        # Dividend sustainability
        div_sustainability = None
        fcf_i = (ocf_i - abs(capex_i)) if ocf_i and capex_i else None
        if div_i and fcf_i and fcf_i != 0:
            div_sustainability = abs(div_i) / abs(fcf_i)  # >1 = unsustainable

        # ── MODULE 5: Efficiency & Operating Leverage ──
        # Revenue growth
        # Operating leverage: if revenue grows X%, operating income grows Y%
        op_leverage = None
        if rev_growth and ebit and ebit_prev and ebit_prev != 0:
            oi_growth = _pct_change(ebit, ebit_prev)
            if oi_growth and rev_growth and rev_growth != 0:
                op_leverage = round(oi_growth / rev_growth, 2)

        # Asset turnover trend
        asset_turnover = asset_turn_curr

        # SG&A as % of revenue
        sga_pct = _safe_div(sga_i, rev_i) if sga_i and rev_i else None

        results.append({
            "period": period_label,
            "form": form,
            # Raw key figures
            "revenue":        round(rev_i / 1e6, 2) if rev_i else None,   # $M
            "revenue_growth": round(rev_growth * 100, 1) if rev_growth else None,  # %
            "gross_margin":   round(gm_curr * 100, 1) if gm_curr else None,
            "op_margin":      round(max(-500, min(500, _safe_div(oi_i, rev_i) * 100)), 1) if oi_i and rev_i else None,
            "net_margin":     round(_safe_div(ni_i, rev_i) * 100, 1) if ni_i and rev_i else None,
            "roa":            round(roa_curr * 100, 2) if roa_curr else None,
            "current_ratio":  round(current_ratio, 2) if current_ratio else None,
            "cash_m":         round(cash_i / 1e6, 2) if cash_i else None,
            "lt_debt_m":      round(ltd_i / 1e6, 2) if ltd_i else None,
            "ocf_m":          round(ocf_i / 1e6, 2) if ocf_i else None,
            "fcf_m":          round(fcf_i / 1e6, 2) if fcf_i else None,
            # Module 1 — Earnings quality
            "beneish_m_score":   m_score,
            "accruals_ratio":    round(accruals_ratio * 100, 2) if accruals_ratio else None,
            "dsri":              round(dsri, 3) if dsri else None,
            "gmi":               round(gmi, 3) if gmi else None,
            "sgai":              round(sgai, 3) if sgai else None,
            # Module 2 — Financial health
            "altman_z_score":    z_score,
            "interest_coverage": round(interest_coverage, 2) if interest_coverage else None,
            "cash_runway_qtrs":  round(cash_runway_qtrs, 1) if cash_runway_qtrs else None,
            "debt_growth_pct":   round(debt_growth * 100, 1) if debt_growth else None,
            # Module 3 — Piotroski
            "piotroski_score":   piotroski,
            "piotroski_detail": {
                "roa_positive": f_roa_positive, "ocf_positive": f_ocf_positive,
                "roa_improving": f_roa_improving, "accruals_ok": f_accruals_ok,
                "debt_lower": f_debt_lower, "current_ratio_ok": f_current_ratio_ok,
                "no_dilution": f_no_dilution, "margin_improving": f_margin_improving,
                "asset_turn_ok": f_asset_turn_ok,
            },
            # Module 4 — Capital allocation
            "roic":                roic,
            "dilution_pct":        round(dilution * 100, 1) if dilution else None,
            "div_sustainability":  round(div_sustainability, 2) if div_sustainability else None,
            # Module 5 — Operating leverage / efficiency
            "operating_leverage":  op_leverage,
            "asset_turnover":      round(asset_turnover, 3) if asset_turnover else None,
            "sga_pct_revenue":     round(sga_pct * 100, 1) if sga_pct else None,
        })

    return results


# ── Main financial intelligence function ─────────────────────────────────────
def _run_financial_intelligence(ticker: str) -> dict | None:
    """
    Full financial intelligence analysis — dual timeframe.
    Annual (4 FY): structural trend across 5 modules.
    Quarterly (4 Q): current inflection signal across 5 modules.
    Claude synthesises both into a directional thesis with conviction score.
    Returns signal dict or None if no significant finding.
    """
    if not ANTHROPIC_API_KEY:
        return None

    cik = _fetch_edgar_cik(ticker)
    if not cik:
        return None

    facts = _fetch_xbrl_facts(cik)
    if not facts:
        return None

    # Compute both timeframes
    annual_data    = _compute_financial_modules(facts, form="10-K", n=4)
    quarterly_data = _compute_financial_modules(facts, form="10-Q", n=4)

    if not annual_data and not quarterly_data:
        return None

    # Need at least 2 periods to have a trend
    if len(annual_data) < 2 and len(quarterly_data) < 2:
        return None

    import json as _json

    prompt = f"""You are a senior investment analyst combining the disciplines of a forensic accountant, CFA charterholder, and fundamental value investor in the style of Warren Buffett.

You are analysing {ticker}, a US micro or nano-cap company ($10M–$300M market cap).

You have been given two timeframes of financial data:

ANNUAL DATA (last {len(annual_data)} financial years — use this to identify STRUCTURAL TRENDS):
{_json.dumps(annual_data, indent=2)}

QUARTERLY DATA (last {len(quarterly_data)} quarters — use this to identify CURRENT INFLECTION SIGNALS):
{_json.dumps(quarterly_data, indent=2)}

Your ONLY job is to identify whether this company deserves a BUY signal or a WATCH signal for a LONG position.
You must NEVER recommend shorting. If the financial picture is negative, distressed, or deteriorating — return signal_found: false. We are only looking for companies worth BUYING.

Apply the following analytical framework to find BUY opportunities:

MODULE 1 — EARNINGS QUALITY (Accountant lens):
- Clean accruals ratio (negative or near-zero) = earnings backed by real cash → positive
- DSRI near 1.0 = receivables growing in line with revenue → clean
- Stable or improving gross margins → positive
- Beneish M-Score below -1.78 = accounting looks clean → positive signal for quality

MODULE 2 — FINANCIAL HEALTH (CFA lens):
- Altman Z-Score >2.99 = safe zone → strong positive
- Altman Z-Score 1.81–2.99 = grey zone but improving trend → cautious positive
- Current ratio >1.5 or improving → positive
- Interest coverage >3.0 → comfortable
- Cash runway >8 quarters → no near-term dilution risk
- Debt declining or flat → positive capital discipline

MODULE 3 — BUSINESS QUALITY — PIOTROSKI F-SCORE (Buffett lens):
- Score 7-9 = high quality business → BUY signal
- Score 5-6 with improving trend across quarters → WATCH signal
- Score trending UP across annual periods = quality improving → positive
- Piotroski improving quarterly while annual lags = early inflection → highest conviction BUY

MODULE 4 — CAPITAL ALLOCATION (Buffett lens):
- Positive and improving ROIC = management creating value → BUY
- No or minimal share dilution = shareholder-friendly management → positive
- FCF positive and growing → strong buy signal
- Operating leverage >1.5 with revenue growth = scalable model → positive

MODULE 5 — TREND SYNTHESIS:
- Annual trend: is the business getting structurally stronger?
- Quarterly inflection: is quality improving RIGHT NOW before it shows in annual data?
- Best signal: weak annual but strong improving quarterly = early turnaround = BUY

SIGNAL RULES:
- Only return a signal if there is a genuine, material BUY case — not noise
- BUY (conviction 7-10): multiple modules align positively, quarterly confirms improvement trend, Piotroski 7+
- WATCH (conviction 4-6): 2-3 positive modules, improving trend but not yet confirmed, Piotroski 5-6 improving
- NO SIGNAL (signal_found: false): distressed company, deteriorating metrics, negative OCF trend, Altman Z in distress with no improvement, any company you would not want to own

Return ONLY a JSON object with this exact structure:
{{
  "signal_found": true/false,
  "direction": "buy" | "watch",
  "conviction": 1-10,
  "signal_type": "financial_quality",
  "title": "One precise headline — what is the key positive finding",
  "thesis": "3-4 sentences. Annual quality trend in plain English. Quarterly inflection in plain English. Why this represents a buying opportunity. Be specific with numbers.",
  "annual_verdict": "One sentence summary of 4-year structural quality trend",
  "quarterly_verdict": "One sentence summary of last 4 quarters improvement signal",
  "key_metrics": {{
    "latest_piotroski": <number or null>,
    "latest_z_score": <number or null>,
    "latest_m_score": <number or null>,
    "piotroski_trend": "improving" | "deteriorating" | "stable" | "unknown",
    "z_score_trend": "improving" | "deteriorating" | "stable" | "unknown",
    "strongest_signal": "Which single metric most drives the buy case"
  }},
  "risks_to_thesis": "One sentence on what would invalidate this buy signal"
}}"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1200,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.content[0].text.strip()
        # Extract JSON object robustly — ignore any text before/after the braces
        start = raw.find('{')
        end   = raw.rfind('}')
        if start == -1 or end == -1:
            raise ValueError("No JSON object found in Claude response")
        result = json.loads(raw[start:end+1])

        if not result.get("signal_found"):
            return None
        direction = result.get("direction", "")
        if direction not in ("buy", "watch"):
            return None  # Suppress short/risk — only publish buy opportunities
        if result.get("conviction", 0) < 4:
            return None  # Too low to surface

        return {
            "signal_type":  "financial_quality",
            "direction":    direction,
            "conviction":   int(result.get("conviction", 5)),
            "title":        result.get("title", "Financial quality signal"),
            "thesis":       result.get("thesis", ""),
            "raw_data": json.dumps({
                "annual_verdict":    result.get("annual_verdict"),
                "quarterly_verdict": result.get("quarterly_verdict"),
                "key_metrics":       result.get("key_metrics", {}),
                "risks_to_thesis":   result.get("risks_to_thesis"),
                "annual_periods":    len(annual_data),
                "quarterly_periods": len(quarterly_data),
            }),
        }

    except Exception as e:
        print(f"[Alpha Scanner] Financial intelligence Claude error for {ticker}: {e}")
        return None


def _openbb_screener_subprocess() -> list:
    """
    Run OpenBB screener in a subprocess so it executes in its own main thread,
    avoiding the 'signal only works in main thread' restriction.
    Returns list of dicts or empty list on failure.
    """
    import subprocess, sys, json as _json
    script = """
import sys, json
try:
    from openbb import obb
    df = obb.equity.screener(provider="yfinance").to_df()
    if "market_cap" in df.columns:
        df = df[(df["market_cap"] >= 10_000_000) & (df["market_cap"] <= 300_000_000)]
    results = []
    for _, row in df.iterrows():
        tk = str(row.get("symbol") or row.get("ticker") or "").upper().strip()
        mc = float(row.get("market_cap") or 0)
        av = float(row.get("avg_volume") or row.get("volume_avg") or 0)
        io = float(row.get("inst_own") or row.get("institutional_ownership") or 0)
        nm = str(row.get("name") or row.get("company") or tk)
        sc = str(row.get("sector") or "")
        if not tk or len(tk) > 6: continue
        if mc < 10_000_000 or mc > 300_000_000: continue
        if av > 150_000: continue
        results.append({"ticker":tk,"name":nm,"market_cap":mc,"avg_volume":av,"inst_own":io,"sector":sc})
    print(json.dumps(results))
except Exception as ex:
    print(json.dumps([]), file=sys.stdout)
    print(str(ex), file=sys.stderr)
"""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=120
        )
        return json.loads(proc.stdout.strip()) if proc.stdout.strip() else []
    except Exception:
        return []


def _run_universe_screener():
    """
    Filter US-listed stocks to micro/nano-cap universe (~600 companies).
    Criteria: MC $10M–$300M, avg volume < 150k, inst ownership < 25%.
    Uses OpenBB equity screener via subprocess (main-thread workaround).
    Falls back to curated seed list if OpenBB unavailable.
    """
    import json as _json
    results = []

    # Try OpenBB in subprocess first
    try:
        results = _openbb_screener_subprocess()
        if results:
            print(f"[Alpha Scanner] OpenBB screener returned {len(results)} companies")
    except Exception as e:
        print(f"[Alpha Scanner] OpenBB subprocess screener failed ({e})")

    if not results:
        print(f"[Alpha Scanner] OpenBB screener empty, using seed list fallback")
        try:
            import yfinance as _yf
            # IWC = iShares Micro-Cap ETF — top holdings as seed universe
            iwc = _yf.download(
                ["IWC"], period="1d", auto_adjust=True, progress=False
            )
            # Direct yfinance batch for micro-cap proxies
            # We use a hardcoded list of 50 representative micro/nano-caps as fallback seed
            seed_tickers = [
                # Micro/nano-cap industrials & energy
                "ACMR","AEHR","AIOT","ALRS","ALTO","AMMO","AMPX","ANGI","ANTE","ARKO",
                "ARQT","ARRY","ASRT","ASTI","ATEC","ATEX","ATNI","ATOM","AULT","AVAV",
                "AVNW","AXDX","AXSM","AYTU","AZEK","BAND","BARK","BBCP","BFAM","BGFV",
                "BIOX","BLBD","BLCM","BLIN","BLMN","BLUE","BMEA","BNED","BNGO","BNTC",
                "BOLT","BOOM","BOWL","BRCC","BRDG","BRSH","BTBT","BYFC","BYRN","CADL",
                "CALX","CAMP","CANF","CANN","CARE","CASH","CASI","CATO","CBNK","CCAP",
                "CCNC","CCRN","CDMO","CDNA","CDXS","CELC","CEMI","CERE","CGBD","CGEM",
                "CHGG","CHMA","CHRS","CITE","CLFD","CLNN","CLPT","CLSK","CLVT","CMCO",
                "CMLS","CMPO","CNDT","CNFR","CNSL","CODA","COIN","COMS","CONN","COOP",
                "CORR","COUP","CPAY","CPRT","CRDF","CRIS","CRMD","CRNX","CRSP","CRVS",
                "CSII","CSIQ","CSSE","CSTA","CTBI","CTIB","CTXR","CUEN","CURI","CZWI",
                "DATS","DAVE","DBVT","DCFC","DCOM","DCTH","DENN","DFIN","DGII","DKNG",
                "DLHC","DLPN","DMRC","DNAD","DNUT","DOMO","DOOR","DPCM","DPSI","DRNA",
                "DSGX","DSKE","DSWL","DTIL","DTRT","DXLG","EAST","EBON","ECIA","ECPG",
                "EDIT","EFTS","EGRX","ELOX","ELVN","EMCG","EMKR","EMLD","EMTK","ENOB",
                "ENPH","ENTG","ENVX","EPIQ","EPOW","EPSN","EQBK","EQNR","ERAS","ESAB",
                "ESEA","ESRT","ESSA","ESTA","ESTC","EVBG","EVGO","EVLV","EVTC","EWBC",
                "EXFY","EXLS","EXPI","EXPR","EZFL","FATH","FBIZ","FBMS","FBSS","FCNCA",
                "FCPT","FCRX","FDMT","FDUS","FEMY","FEYE","FFIV","FGBI","FGEN","FGNV",
                "FISI","FIVN","FIXD","FKWL","FLGT","FLIC","FLNC","FLNT","FLXS","FMAO",
                "FMBI","FMNB","FMST","FNAM","FNWB","FOLD","FONR","FORD","FORR","FPAY",
                "FRAF","FRBK","FREE","FRGE","FRPH","FRST","FSBW","FSFG","FTEK","FTIV",
                "FULT","FUNC","FUSB","FWWW","GALT","GENC","GEOS","GERN","GHRS","GIFI",
                "GILT","GLAD","GLNG","GLRE","GLTO","GMBL","GMGI","GNLN","GNPX","GNSS",
                "GOOD","GOSS","GOTU","GPMT","GPRE","GPRO","GREE","GRFS","GRND","GRPN",
                "GRTS","GSAT","GSBC","GSHD","GSIT","GSLD","GTHX","GURE","GUTS","GWRS",
                "HALO","HAFC","HBAN","HCKT","HCSG","HDSN","HEAR","HECLA","HELE","HEPA",
                "HFWA","HGTY","HIMS","HLIT","HLNE","HLTH","HMNF","HMST","HOFT","HOLI",
                "HOLX","HOOD","HOPE","HOTH","HOUS","HPKK","HROW","HRMY","HRTX","HSII",
                "HTBK","HTLD","HURN","HWBK","HWKN","HYLN","HYRE","IART","IBCP","IBEX",
                "IBOC","ICAD","ICFI","ICHR","ICLR","ICMB","IDAI","IDEV","IDEX","IDGT",
                "IDRA","IESC","IFIN","IFRX","IGMS","IHRT","IIIN","IIVI","ILPT","IMAB",
                "IMAQ","IMBI","IMGN","IMKTA","IMMP","IMNN","IMRA","IMRX","IMTX","IMVT",
                "INAB","INBK","INBX","INFU","INKT","INMD","INNT","INOD","INPX","INSE",
                "INSW","INTF","INTZ","INVA","INVE","INVH","IOVA","IPIX","IPSC","IRIX",
                "IRMD","IROQ","IRWD","ISBA","ISEE","ISIG","ISLE","ISNS","ISPC","ISPR",
                "ISTR","ISUN","ITCB","ITCI","ITIC","ITRI","IVAC","IVDA","IVVD","JAGX",
                "JAKK","JAMF","JBSS","JFIN","JILL","JJSF","JNCE","JOUT","JRSH","JSPR",
                "JWSM","KALA","KCAP","KDNY","KERN","KFRC","KGRN","KIDS","KINS","KLIC",
                "KLXE","KMDA","KNDI","KNSA","KNSL","KNWN","KOSS","KPTI","KRNT","KRUS",
                "KTRA","KURA","KVHI","LALT","LAND","LANV","LASR","LBAI","LBPH","LCNB",
                "LCUT","LDOS","LEAF","LECO","LEGH","LESL","LGND","LHAI","LHCG","LIQT",
                "LKFN","LLIT","LLNW","LMAT","LMDX","LMFA","LMND","LMPX","LNSR","LNTH",
                "LOOP","LPCN","LPSN","LQDT","LQWC","LRCX","LRMR","LSAQ","LSCC","LSTR",
                "LTBR","LTHM","LTRN","LUCD","LUNG","LWAY","MACK","MAQC","MARA","MARPS",
                "MCBC","MCBS","MCFT","MCHX","MCLD","MCRB","MCRI","MCVT","MDGL","MDNA",
                "MDVX","MEIP","METC","MFIN","MFON","MGAM","MGNX","MGPI","MGRC","MGTA",
                "MGYR","MHLD","MICT","MIDD","MIGI","MIND","MINDP","MIST","MITK","MITI",
                "MJCO","MKFG","MKLV","MKTW","MLGO","MLTX","MMAC","MMSI","MMYT","MNDO",
                "MNSB","MNST","MNTS","MOFG","MOGO","MOLN","MOSY","MOTS","MPAA","MPAC",
                "MRAM","MRCC","MRCY","MREO","MRIN","MRNA","MRSN","MRTX","MRUS","MRVL",
                "MSGE","MSRT","MSVB","MTCN","MTLS","MTRN","MTSI","MVEN","MVST","MXCT",
                "MYFW","MYGN","MYMD","MYNA","MYND","MYPS","NBTB","NCNA","NCSM","NDLS",
                "NEON","NERV","NETI","NEWT","NEXT","NFBK","NFYS","NGMS","NGVC","NHIC",
                "NIDB","NLSP","NMIH","NMKI","NMRD","NMRK","NNBR","NOMD","NORD","NOTE",
                "NOVN","NPKI","NRBO","NREF","NRXP","NSEC","NSIT","NSLM","NSYS","NTCT",
                "NTGR","NTLA","NTST","NUAN","NURO","NUVA","NVAX","NVEI","NVNO","NVST",
                "NWBI","NWFL","NWIN","NXRT","NXTC","NYMT","NYMX","OABI","OBNK","OCFC",
                "OCGN","OCUL","OCUP","ODFL","OFIX","OFLX","OGEN","OMGA","OMQS","ONCS",
                "ONCT","ONTF","OPBK","OPCH","OPFI","OPNT","OPRX","OPTN","OPTT","ORCL",
                "ORGO","ORMP","ORRF","OSBC","OSEA","OSMT","OSPN","OSTK","OTLK","OVBC",
                "OVID","OVIS","OXBR","OXLC","OXSQ","PASG","PAYA","PBFS","PBHC","PBIP",
                "PBPB","PBTS","PCBC","PCSA","PCSB","PCTK","PDCO","PDFS","PDLB","PDSB",
                "PEBO","PFIS","PFMT","PFSI","PGEN","PGNY","PHIO","PHUN","PIPE","PIRS",
                "PKBK","PKOH","PLAB","PLBY","PLCM","PLNHF","PLPC","PLRX","PLSE","PLXP",
                "PMVP","PNTG","POAI","POCI","POLA","POOL","POWI","PPBT","PPSI","PRAA",
                "PRAX","PRCH","PRDO","PRFT","PRLD","PRME","PRMS","PRTK","PRTS","PRVA",
                "PRXL","PRYO","PSFE","PSHG","PSNL","PSTV","PTCT","PTGX","PTLO","PTPI",
                "PTSI","PUBM","PUCK","PULM","PUMP","PVBC","PVEH","PWFL","PWOD","PWSC",
                "PXLW","PYCR","PYPL","QNST","QQQX","QLGN","QLYS","QNRX","QRHC","QSIIG",
                "QTWO","QUAD","QUBT","QUIK","QURE","RAVE","RBCAA","RBKB","RCFA","RCKT",
                "RCKY","RCPI","RDBX","RDNT","REAL","REAX","RECT","REFR","REKR","RELI",
                "RELY","REPL","RETO","RFAC","RFIL","RGCO","RGLD","RGRX","RGSE","RHPX",
                "RICK","RIGL","RILN","RIOT","RISR","RIVN","RKLY","RLAY","RLMD","RMBL",
                "RMCF","RMED","RMNI","RMTI","RNAZ","RNET","RNLX","RNST","RNWK","ROAD",
                "ROBB","ROCK","ROCL","RODI","ROIC","ROLP","ROMN","RONI","RSVR","RTLR",
                "RUBY","RVMD","RVNC","RXDX","RXRX","RZLT","SAFE","SAFT","SAGE","SAIA",
                "SALT","SAMA","SANA","SANW","SASR","SBCF","SBFG","SBGI","SBIO","SBOW",
                "SBRA","SBSI","SCHL","SCKT","SCNX","SCPE","SCPH","SCSC","SCVL","SDGR",
                "SDVK","SEED","SEIC","SELB","SELF","SENB","SENS","SESG","SFIX","SFNC",
                "SFST","SFTW","SGBX","SGEN","SGMO","SGMT","SGRY","SGSI","SHBI","SHCR",
                "SHLS","SHOO","SHPW","SIFY","SIGA","SIGI","SINT","SIOX","SIRE","SISI",
                "SITM","SITU","SKYE","SKYW","SLDB","SLNG","SLNX","SLQT","SLRX","SMBC",
                "SMCI","SMFL","SMHI","SMID","SMMT","SMMF","SMPL","SMSI","SMTC","SNBR",
                "SNCA","SNCE","SNCR","SNCY","SNDE","SNDX","SNEX","SNFCA","SNOA","SNPO",
                "SNPX","SNSE","SNSR","SNSS","SNTG","SNTW","SOND","SONX","SOTK","SPFI",
                "SPGX","SPHL","SPOK","SPPI","SPRC","SPRT","SPWH","SQFT","SRDX","SRGA",
                "SREV","SRTX","SSBI","SSFI","SSFN","SSRM","SSSS","STAA","STAF","STBA",
                "STCN","STGW","STHO","STKL","STKS","STLD","STNE","STOK","STRA","STRS",
                "STRW","STSS","STTK","STVN","SUBZ","SUGP","SUMO","SUPN","SURF","SVRA",
                "SWKH","SWKP","SWVL","SXTC","SYBX","SYBT","SYKE","SYRS","TAST","TBCP",
                "TBIO","TBNK","TBPH","TCBK","TCFC","TCMD","TCOA","TCOM","TCPC","TCRT",
                "TDOC","TDUP","TECX","TELA","TENB","TENX","TGTX","THCA","THMO","THTX",
                "TILE","TILS","TMBR","TMDX","TMST","TNON","TNYA","TORN","TORO","TPVG",
                "TPVX","TPWX","TRDA","TREE","TREX","TRMK","TRMR","TRNX","TROW","TRST",
                "TRTN","TRTX","TRVI","TRVN","TSLA","TSVT","TTEC","TTGT","TTNP","TTOO",
                "TUSK","TVTX","TWKS","TWLO","TZOO","UAVS","UBCP","UBFO","UBOH","UBSI",
                "UCBI","UCBX","UCTT","UDMY","UEIC","UFCS","UFPI","UHAL","ULBI","ULCC",
                "ULTA","UMBF","UMRX","UNAM","UNIT","UNTY","UONE","UPST","URBN","USCB",
                "USEA","USEG","USHA","USIO","USLM","USPH","UTMD","UUUU","UVSP","VALE",
                "VAPO","VBFC","VBIV","VBLT","VBTX","VCNX","VCYT","VECO","VERI","VERB",
                "VERO","VERS","VERY","VIAV","VICP","VIGL","VIRC","VIRT","VISL","VISN",
                "VISI","VITL","VIVO","VIZN","VJCR","VNDA","VNRX","VOCL","VOXX","VRAR",
                "VRDN","VREX","VRNA","VRNS","VRNT","VRPX","VRSK","VRTX","VSAT","VSCO",
                "VSEC","VSPR","VSTM","VTGN","VTIL","VTRS","VVNT","VVPR","VWAY","VXRT",
                "VYGR","WABC","WATT","WAVS","WBAI","WBHC","WBIO","WDAY","WETF","WEYS",
                "WFCL","WFRD","WGBS","WHLM","WHLR","WIFI","WILC","WIMI","WINT","WIRE",
                "WISA","WISH","WKHS","WLFC","WLTW","WMGI","WNEB","WOLF","WOOF","WORX",
                "WPCB","WPRT","WREE","WRLD","WSBF","WSFX","WTBA","WTFC","WTRG","WULA",
                "WVVI","XCUR","XELB","XENE","XERS","XFOR","XMTR","XNCR","XOMA","XPAX",
                "XPEL","XPER","XRAY","XTLB","XXII","XYLD","XYLF","YELL","YMTX","YNVX",
                "YRCW","YSAC","YTFD","YTEN","YTRA","ZAGG","ZEAL","ZETA","ZGNX","ZHFC",
                "ZIMV","ZION","ZIVO","ZJYL","ZLAB","ZMTP","ZNGA","ZNTL","ZSAN","ZTLK",
            ]
            # Add all seed tickers directly — no yfinance validation in fallback mode.
            # EDGAR CIK lookup acts as the real filter: tickers with no SEC filings
            # are skipped automatically during the financial intelligence scan.
            for tk in seed_tickers:
                results.append({
                    "ticker": tk, "name": tk, "market_cap": 0,
                    "avg_volume": 0, "inst_own": 0, "sector": "",
                })
        except Exception:
            pass

    # Persist to DB
    now = datetime.now(timezone.utc).isoformat()
    conn = _as_db()
    for r in results:
        # INSERT OR IGNORE preserves last_scanned_ld/last_scanned_fin for existing tickers.
        # INSERT OR REPLACE would reset those columns to NULL (deletes+reinserts the row),
        # causing the rotation to always pick the same first-30 alphabetical tickers.
        conn.execute("""
            INSERT OR IGNORE INTO universe
              (ticker, name, market_cap, avg_volume, inst_own, sector, updated_at)
            VALUES (?,?,?,?,?,?,?)
        """, (r["ticker"], r["name"], r["market_cap"], r["avg_volume"],
              r["inst_own"], r["sector"], now))
        # For existing rows, only refresh the non-scan-tracking fields
        conn.execute("""
            UPDATE universe SET name=?, market_cap=?, avg_volume=?, inst_own=?,
              sector=COALESCE(NULLIF(sector,''), ?), updated_at=?
            WHERE ticker=?
              AND (last_scanned_ld IS NOT NULL OR last_scanned_fin IS NOT NULL)
        """, (r["name"], r["market_cap"], r["avg_volume"], r["inst_own"],
              r["sector"], now, r["ticker"]))
    conn.commit()
    conn.close()
    print(f"[Alpha Scanner] Universe updated: {len(results)} companies")
    return results


# ── EDGAR filing detector + Claude language drift ──────────────────────────────
def _fetch_edgar_cik(ticker: str) -> str | None:
    """Resolve ticker → CIK from SEC EDGAR company search. Results are cached in-process."""
    t = ticker.upper()
    if t in _CIK_CACHE:
        return _CIK_CACHE[t]
    try:
        tickers_url = "https://www.sec.gov/files/company_tickers.json"
        tr = requests.get(tickers_url, timeout=15, headers={"User-Agent": _EDGAR_UA})
        if tr.ok:
            mapping = tr.json()
            # Populate the full cache while we have the response (amortise the 20 MB download)
            for entry in mapping.values():
                tk = entry.get("ticker", "").upper()
                cik = str(entry["cik_str"]).zfill(10)
                if tk:
                    _CIK_CACHE[tk] = cik
            if t in _CIK_CACHE:
                return _CIK_CACHE[t]
    except Exception:
        pass
    return None


def _fetch_edgar_filings(cik: str, form_type: str = "10-K", count: int = 5) -> list:
    """Fetch recent filings of given type for a CIK. Returns list of {accession, date, url}."""
    try:
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        r = requests.get(url, timeout=15, headers={"User-Agent": "fintiq imran.khakwany@gmail.com"})
        if not r.ok:
            return []
        data = r.json()
        filings = data.get("filings", {}).get("recent", {})
        forms   = filings.get("form", [])
        dates   = filings.get("filingDate", [])
        accessions = filings.get("accessionNumber", [])
        results = []
        for i, f in enumerate(forms):
            if f == form_type and len(results) < count:
                acc = accessions[i].replace("-", "")
                results.append({
                    "accession": accessions[i],
                    "date": dates[i],
                    "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/",
                })
        return results
    except Exception:
        return []


def _fetch_filing_text(cik: str, accession: str, section: str = "mda") -> str:
    """
    Fetch MD&A or Risk Factors text from an EDGAR filing.
    Uses SEC full-text search API to find the section.
    Returns up to 8000 chars of the relevant section.
    """
    try:
        acc_clean = accession.replace("-", "")
        # First get the filing index to find the main document
        idx_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type={accession}&dateb=&owner=include&count=1&search_text="
        # Use the direct filing index URL
        index_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/{accession}-index.htm"
        r = requests.get(index_url, timeout=15, headers={"User-Agent": "fintiq imran.khakwany@gmail.com"})
        if not r.ok:
            return ""

        # Find the main .htm document link
        doc_match = re.search(r'href="(/Archives/edgar/data/\d+/\d+/[^"]+\.htm)"', r.text, re.IGNORECASE)
        if not doc_match:
            return ""

        doc_url = "https://www.sec.gov" + doc_match.group(1)
        doc_r = requests.get(doc_url, timeout=20, headers={"User-Agent": "fintiq imran.khakwany@gmail.com"})
        if not doc_r.ok:
            return ""

        # Strip HTML tags
        text = re.sub(r'<[^>]+>', ' ', doc_r.text)
        text = re.sub(r'\s+', ' ', text).strip()

        # Find MD&A section
        if section == "mda":
            patterns = [
                r"ITEM\s+7[.\s]+MANAGEMENT.S DISCUSSION",
                r"MANAGEMENT.S DISCUSSION AND ANALYSIS",
                r"MD&A",
            ]
        else:  # risk factors
            patterns = [
                r"ITEM\s+1A[.\s]+RISK FACTORS",
                r"RISK FACTORS",
            ]

        start_idx = -1
        for pat in patterns:
            m = re.search(pat, text.upper())
            if m:
                start_idx = m.start()
                break

        if start_idx == -1:
            return text[:8000]  # fallback: return start of doc

        # Find the next major section header to delimit end
        end_text = text[start_idx + 100:]
        end_match = re.search(r'ITEM\s+\d+[A-Z]?[.\s]', end_text.upper())
        end_idx = start_idx + 100 + end_match.start() if end_match else start_idx + 10000

        return text[start_idx:end_idx][:8000]

    except Exception:
        return ""


def _run_language_drift_analysis(ticker: str) -> dict | None:
    """
    Compare current 10-K/10-Q MD&A against prior 4 quarters using Claude.
    Returns signal dict if meaningful drift detected, else None.
    """
    if not ANTHROPIC_API_KEY:
        return None

    cik = _fetch_edgar_cik(ticker)
    if not cik:
        print(f"[Alpha Scanner] LD {ticker}: no EDGAR CIK found — skipping")
        return None

    filings = _fetch_edgar_filings(cik, form_type="10-K", count=5)
    if len(filings) < 2:
        print(f"[Alpha Scanner] LD {ticker}: <2 10-K filings, trying 10-Q")
        filings = _fetch_edgar_filings(cik, form_type="10-Q", count=5)
    if len(filings) < 2:
        print(f"[Alpha Scanner] LD {ticker}: <2 filings found — skipping")
        return None
    print(f"[Alpha Scanner] LD {ticker}: found {len(filings)} filings (CIK={cik})")

    # ── Only surface signals from recent filings (within 180 days) ──
    # 180 days covers: 10-Qs (filed ~45 days after quarter end) and 10-Ks
    # (smaller companies often file 90-120 days after fiscal year end, so a
    # December FY2025 annual could be filed in April 2026, i.e. ~150 days ago in Sept).
    from datetime import date as _date
    try:
        filing_date = datetime.strptime(filings[0]["date"], "%Y-%m-%d").date()
        days_old = (_date.today() - filing_date).days
        print(f"[Alpha Scanner] LD {ticker}: most recent filing {filings[0]['date']} ({days_old}d old)")
        if days_old > 180:
            print(f"[Alpha Scanner] LD {ticker}: skipping — filing too old ({days_old}d > 180d)")
            return None   # Most recent filing is stale — skip
    except Exception:
        pass

    # Latest filing
    current_text = _fetch_filing_text(cik, filings[0]["accession"])
    if not current_text:
        return None

    # Prior filings (up to 4)
    prior_texts = []
    for f in filings[1:5]:
        t = _fetch_filing_text(cik, f["accession"])
        if t:
            prior_texts.append({"date": f["date"], "text": t[:3000]})

    if not prior_texts:
        return None

    prior_summary = "\n\n---\n\n".join(
        [f"[Filing {i+1}, {p['date']}]:\n{p['text']}" for i, p in enumerate(prior_texts)]
    )

    prompt = f"""You are a financial analyst specialising in SEC filing language analysis for micro-cap companies.

CURRENT FILING ({filings[0]['date']}) — MD&A section:
{current_text[:4000]}

PRIOR FILINGS (for comparison):
{prior_summary[:4000]}

Analyse the language shift between the current filing and prior filings. Focus on:
1. New disclosures not present before (new risks, new customers, new partnerships, strategic pivots)
2. Removed language (previously disclosed risks now absent — resolution or genuine improvement?)
3. Tone shift (more confident vs more cautious language from CEO/management)
4. Going concern language: does the current filing contain "substantial doubt about the company's ability to continue as a going concern"?
5. Share count changes, auditor changes, executive changes, revenue/margin language shifts
6. Specific commitments added (vs vague hedging language removed or added)

Your job is to identify filing language changes that signal a BUY or WATCH opportunity for a long investor.

STRICT RULES — read carefully:
- BUY signals: management tone significantly more confident, new partnerships/contracts disclosed, risks REMOVED that previously suppressed the stock, share buybacks announced, auditor upgraded, going concern language REMOVED
- WATCH signals: structural change needing monitoring — auditor change, share count anomaly, new strategic pivot not yet confirmed by numbers, structural cleanup (e.g. poison pill removal) that could attract buyers
- NO SIGNAL (drift_detected: false + signal_polarity: "negative"): asset loss, product termination, contract termination, revenue decline disclosed, going concern ADDED, new risks added, dilution announced, management tone more cautious, any change that is NET NEGATIVE for the company's operations or financial position

Examples of NO SIGNAL:
- Company returns an NDA/product back to a licensor → operational contraction → NO SIGNAL
- Going concern language appears for first time → NO SIGNAL
- Company announces layoffs or facility closure → NO SIGNAL
- New litigation or regulatory investigation disclosed → NO SIGNAL

Return ONLY a JSON object with this exact structure:
{{
  "drift_detected": true/false,
  "signal_polarity": "positive" | "negative",
  "signal_strength": "buy" | "watch",
  "conviction": 1-10,
  "title": "One precise headline — what changed in the filing",
  "what_changed": "2-3 sentences describing exactly what language changed between current and prior filings. Be specific with quotes or numbers where possible.",
  "investment_implication": "2-3 sentences explaining what this change means for a long investor — why is this bullish, what is the potential upside catalyst, and why does conviction warrant a buy or watch rating.",
  "conviction_justification": "One sentence explaining why you chose this specific conviction score.",
  "going_concern": true/false,
  "key_changes": ["specific change 1", "specific change 2", "specific change 3"],
  "signal_type": "language_drift"
}}"""

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1000,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = resp.content[0].text.strip()
        # Robust JSON extraction
        start = raw.find('{')
        end   = raw.rfind('}')
        if start == -1 or end == -1:
            raise ValueError("No JSON in Claude response")
        result = json.loads(raw[start:end+1])

        if not result.get("drift_detected"):
            return None

        # Hard filter: suppress negative signals regardless of drift_detected
        if result.get("signal_polarity") == "negative":
            return None

        signal_direction = result.get("signal_strength", "watch")
        if signal_direction not in ("buy", "watch"):
            signal_direction = "watch"

        conviction = int(result.get("conviction", 5))
        if conviction < 5:  # Raised from 4 — filters routine housekeeping signals
            return None

        # Secondary safety: suppress if implication text contains negative indicators
        implication_check = (result.get("investment_implication", "") + result.get("what_changed", "")).lower()
        negative_phrases = ["negative signal", "revenue contraction", "asset loss", "product termination",
                            "operational contraction", "raises questions about execution capability",
                            "loss of a commercialized", "transferred back", "reversion"]
        if any(phrase in implication_check for phrase in negative_phrases):
            return None

        # Build thesis from what_changed + investment_implication
        what_changed   = result.get("what_changed", "")
        implication    = result.get("investment_implication", "")
        conviction_why = result.get("conviction_justification", "")
        thesis = f"{what_changed} {implication}".strip()

        # Compute financial snapshot — always attached to LD signals so the frontend
        # can show Piotroski / Z-Score / M-Score even when no financial_quality signal exists
        financial_snapshot = None
        try:
            facts = _fetch_xbrl_facts(cik)
            if facts:
                annual    = _compute_financial_modules(facts, form="10-K", n=2)
                quarterly = _compute_financial_modules(facts, form="10-Q", n=2)
                la = annual[0]    if annual    else {}
                lq = quarterly[0] if quarterly else {}
                def _pick(key):
                    return la.get(key) if la.get(key) is not None else lq.get(key)
                financial_snapshot = {
                    "piotroski":     _pick("piotroski_score"),
                    "altman_z":      _pick("altman_z_score"),
                    "beneish_m":     _pick("beneish_m_score"),
                    "gross_margin":  _pick("gross_margin"),
                    "op_margin":     _pick("op_margin"),
                    "ocf_m":         _pick("ocf_m"),
                    "revenue_growth": _pick("revenue_growth"),
                    "current_ratio": _pick("current_ratio"),
                    "period":        _pick("period"),
                }
        except Exception as _fe:
            print(f"[Alpha Scanner] LD {ticker}: financial snapshot failed — {_fe}")

        return {
            "signal_type": "language_drift",
            "direction": signal_direction,
            "conviction": conviction,
            "title": result.get("title", "Filing language shift detected"),
            "thesis": thesis,
            "raw_data": json.dumps({
                "filing_date":            filings[0]["date"],
                "key_changes":            result.get("key_changes", []),
                "going_concern":          result.get("going_concern", False),
                "investment_implication": implication,
                "conviction_why":         conviction_why,
                "financial_snapshot":     financial_snapshot,
            }),
        }
    except Exception as e:
        print(f"[Alpha Scanner] Language drift Claude error for {ticker}: {e}")
        return None


# ── Form 4 insider monitor ─────────────────────────────────────────────────────
def _run_insider_scan(tickers: list) -> list:
    """
    Fetch recent Form 4 insider transactions for universe tickers via OpenBB.
    Returns list of signal dicts for significant insider activity.
    """
    signals = []
    try:
        if not _OBB_AVAILABLE:
            raise RuntimeError("OpenBB not available")
        obb = _obb
        for ticker in tickers[:50]:  # batch limit — process 50 per run cycle
            try:
                df = obb.equity.ownership.insider_trading(
                    symbol=ticker, provider="sec", limit=20
                ).to_df()

                if df.empty:
                    continue

                # Filter last 30 days
                df["filing_date"] = pd.to_datetime(df.get("filing_date") or df.index, errors="coerce")
                cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=30)
                df = df[df["filing_date"] >= cutoff]

                if df.empty:
                    continue

                # Separate buys and sells
                buy_col  = [c for c in df.columns if "acquisition" in c.lower() or c.lower() in ("is_buy","transaction_type")]
                val_col  = [c for c in df.columns if "value" in c.lower() or "amount" in c.lower()]

                buys  = df[df[buy_col[0]] == True] if buy_col else pd.DataFrame()
                sells = df[df[buy_col[0]] == False] if buy_col else pd.DataFrame()

                # Multiple insiders buying simultaneously = strong signal
                if len(buys) >= 2:
                    total_val = buys[val_col[0]].sum() if val_col else 0
                    names = buys.get("reporting_name", buys.get("filer_name", pd.Series())).tolist()[:3]
                    signals.append({
                        "ticker": ticker,
                        "signal_type": "insider_buy",
                        "direction": "long",
                        "conviction": min(5 + len(buys), 9),
                        "title": f"{len(buys)} insiders buying — {', '.join(str(n) for n in names[:2])}",
                        "thesis": f"{len(buys)} company insiders purchased shares in the last 30 days "
                                  f"with a combined value of ${total_val:,.0f}. Multiple simultaneous "
                                  f"insider purchases are among the most reliable long signals in academic "
                                  f"literature for small-cap companies — insiders have direct knowledge "
                                  f"of upcoming catalysts and rarely buy simultaneously by coincidence.",
                        "raw_data": json.dumps({"insider_count": len(buys), "total_value": float(total_val),
                                                 "names": names}),
                    })

                # Mass insider selling = risk signal
                if len(sells) >= 3:
                    signals.append({
                        "ticker": ticker,
                        "signal_type": "insider_sell",
                        "direction": "risk",
                        "conviction": min(4 + len(sells), 8),
                        "title": f"{len(sells)} insiders selling in last 30 days",
                        "thesis": f"{len(sells)} insiders have sold shares in the past 30 days. "
                                  f"Mass insider selling at small-cap companies often precedes "
                                  f"earnings disappointments or strategic pivots. Combined with "
                                  f"other negative signals, this warrants caution.",
                        "raw_data": json.dumps({"sell_count": len(sells)}),
                    })

            except Exception as e:
                print(f"[Alpha Scanner] Insider scan error for {ticker}: {e}")
                continue

    except ImportError:
        print("[Alpha Scanner] OpenBB not available for insider scan")

    return signals


# ── SAM.gov contract detector ──────────────────────────────────────────────────
def _run_contract_scan(universe: list) -> list:
    """
    Fetch recent federal contract awards from SAM.gov.
    Cross-reference against universe company names.
    Flag when award is material relative to market cap (>5% of MC).
    """
    signals = []
    try:
        today = date.today()
        from_date = (today - timedelta(days=7)).strftime("%Y%m%d")
        to_date   = today.strftime("%Y%m%d")

        # SAM.gov Opportunities API — public, no auth needed for basic search
        url = "https://api.sam.gov/opportunities/v2/search"
        params = {
            "api_key": "DEMO_KEY",   # public rate-limited key — replace with real key for production
            "postedFrom": from_date,
            "postedTo":   to_date,
            "limit": 100,
            "offset": 0,
        }

        r = requests.get(url, params=params, timeout=15)
        if not r.ok:
            # Try the awards endpoint instead
            url2 = "https://api.usaspending.gov/api/v2/awards/?"
            params2 = {
                "award_type_codes": ["A","B","C","D"],
                "time_period": [{"start_date": (today - timedelta(days=7)).strftime("%Y-%m-%d"),
                                 "end_date": today.strftime("%Y-%m-%d")}],
                "limit": 100,
            }
            r2 = requests.post(
                "https://api.usaspending.gov/api/v2/search/spending_by_award/",
                json={"filters": params2, "fields": ["Recipient Name","Award Amount","Awarding Agency Name"],
                      "limit": 100, "page": 1},
                timeout=15
            )
            if not r2.ok:
                return signals
            awards = r2.json().get("results", [])
            recipient_key = "Recipient Name"
            amount_key = "Award Amount"
        else:
            awards = r.json().get("opportunitiesData", [])
            recipient_key = "organizationName"
            amount_key = "baseAndAllOptionsValue"

        # Build name → ticker+MC lookup
        name_map = {}
        for company in universe:
            name_lower = company["name"].lower()
            # Use first two words of company name for fuzzy match
            key_words = " ".join(name_lower.split()[:2])
            name_map[key_words] = company

        for award in awards:
            recipient = str(award.get(recipient_key, "")).lower()
            amount    = float(award.get(amount_key) or 0)

            if amount < 100_000:  # ignore trivial awards
                continue

            # Check if recipient matches any universe company
            for key_words, company in name_map.items():
                if len(key_words) > 4 and key_words in recipient:
                    mc = company["market_cap"]
                    pct_of_mc = (amount / mc * 100) if mc else 0

                    if pct_of_mc < 5:  # only flag if material (>5% of market cap)
                        continue

                    signals.append({
                        "ticker": company["ticker"],
                        "signal_type": "contract_win",
                        "direction": "long",
                        "conviction": min(int(pct_of_mc / 5) + 4, 9),
                        "title": f"Federal contract: ${amount/1e6:.1f}M award ({pct_of_mc:.0f}% of market cap)",
                        "thesis": f"{company['name']} has been awarded a federal contract worth "
                                  f"${amount/1e6:.1f}M — equivalent to {pct_of_mc:.0f}% of the company's "
                                  f"current market cap. For a company this size, a single government "
                                  f"contract of this magnitude is a material revenue event. Federal "
                                  f"contracts provide predictable, recurring revenue with low default risk. "
                                  f"This type of contract win at micro-cap scale rarely appears in "
                                  f"mainstream financial media.",
                        "raw_data": json.dumps({
                            "award_amount": amount,
                            "pct_of_market_cap": round(pct_of_mc, 1),
                            "recipient": award.get(recipient_key, ""),
                        }),
                    })
                    break

    except Exception as e:
        print(f"[Alpha Scanner] Contract scan error: {e}")

    return signals


# ── Signal persistence ─────────────────────────────────────────────────────────
def _save_signal(ticker: str, signal: dict, price: float | None,
                 name: str = "", market_cap: float = 0.0, sector: str = ""):
    """Insert or update a signal in the DB. Returns 'new' | 'updated' | 'existing'."""
    import json as _json
    now = datetime.now(timezone.utc).isoformat()

    # Hard ceiling: skip any company above $1B market cap — these are mid/large cap
    # and were never in scope. Guards against seed-list fallback leaking large caps.
    if market_cap and market_cap > 1_000_000_000:
        print(f"[Alpha Scanner] Skipping {ticker} — market cap ${market_cap/1e9:.1f}B exceeds $1B ceiling")
        return "skipped"
    # Fill in missing sector via yfinance when not provided
    if not sector:
        try:
            import yfinance as _yf
            sector = _yf.Ticker(ticker).info.get("sector", "") or ""
        except Exception:
            sector = ""

    sig_id = hashlib.md5(f"{ticker}:{signal['signal_type']}".encode()).hexdigest()

    conn = _as_db()
    existing = conn.execute("SELECT * FROM signals WHERE id=?", (sig_id,)).fetchone()

    if existing:
        if existing["status"] == "active":
            # Only bump last_updated (which drives the UPDATED badge) if conviction changed.
            # Routine rescans with the same conviction keep last_updated as-is so the badge
            # doesn't fire on every rotation cycle.
            conviction_changed = (existing["conviction"] != signal["conviction"])
            new_last_updated = now if conviction_changed else existing["last_updated"]
            conn.execute(
                """UPDATE signals SET conviction=?, thesis=?, raw_data=?, last_updated=?,
                   name=COALESCE(NULLIF(?,\"\"), name),
                   market_cap=CASE WHEN ?>0 THEN ? ELSE market_cap END,
                   sector=COALESCE(NULLIF(?,\"\"), sector)
                   WHERE id=?""",
                (signal["conviction"], signal["thesis"], signal["raw_data"], new_last_updated,
                 name, market_cap, market_cap, sector, sig_id)
            )
            conn.commit(); conn.close()
            return "updated" if conviction_changed else "existing"
        conn.close()
        return "existing"

    conn.execute("""
        INSERT INTO signals
          (id, ticker, name, market_cap, sector,
           signal_type, direction, conviction, title, thesis, raw_data,
           status, first_seen, last_updated, price_at_signal)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (sig_id, ticker, name or ticker, market_cap, sector,
          signal["signal_type"], signal["direction"],
          signal["conviction"], signal["title"], signal["thesis"],
          signal["raw_data"], "active", now, now, price))
    conn.commit(); conn.close()
    return "new"


def _resolve_stale_signals():
    """Archive signals older than 45 days or where price moved >25%."""
    import json as _json
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=45)).isoformat()
    conn = _as_db()
    active = conn.execute(
        "SELECT * FROM signals WHERE status='active'"
    ).fetchall()

    for sig in active:
        # Archive if stale (45 days)
        if sig["first_seen"] < cutoff:
            conn.execute(
                "UPDATE signals SET status='archived', resolved_at=?, resolution=? WHERE id=?",
                (now.isoformat(), "stale_45d", sig["id"])
            )
            continue

        # Check if price has moved >25% since signal
        try:
            price_at = sig["price_at_signal"]
            if price_at:
                import yfinance as _yf
                curr = _yf.Ticker(sig["ticker"]).fast_info.last_price
                if curr and abs((curr - price_at) / price_at) > 0.25:
                    conn.execute(
                        "UPDATE signals SET status='resolved', resolved_at=?, resolution=? WHERE id=?",
                        (now.isoformat(), "price_moved_25pct", sig["id"])
                    )
        except Exception:
            pass

    conn.commit(); conn.close()


# ── Main daily run ─────────────────────────────────────────────────────────────
def _patch_ld_financial_snapshots():
    """
    Retroactively add financial_snapshot to any language_drift signals that were
    saved before the financial_snapshot feature was introduced (Sept 26 2026).
    Safe to run on every scan — skips signals that already have the snapshot.
    """
    import json as _json
    conn = _as_db()
    ld_signals = conn.execute(
        "SELECT id, ticker, raw_data FROM signals WHERE signal_type='language_drift' AND status='active'"
    ).fetchall()
    conn.close()

    patched = 0
    for row in ld_signals:
        try:
            rd = _json.loads(row["raw_data"] or "{}")
            if rd.get("financial_snapshot") is not None:
                continue  # Already has snapshot — skip

            ticker = row["ticker"]
            cik = _fetch_edgar_cik(ticker)
            if not cik:
                continue
            facts = _fetch_xbrl_facts(cik)
            if not facts:
                continue

            annual    = _compute_financial_modules(facts, form="10-K", n=2)
            quarterly = _compute_financial_modules(facts, form="10-Q", n=2)
            la = annual[0]    if annual    else {}
            lq = quarterly[0] if quarterly else {}
            def _pick(key):
                return la.get(key) if la.get(key) is not None else lq.get(key)

            rd["financial_snapshot"] = {
                "piotroski":      _pick("piotroski_score"),
                "altman_z":       _pick("altman_z_score"),
                "beneish_m":      _pick("beneish_m_score"),
                "gross_margin":   _pick("gross_margin"),
                "op_margin":      _pick("op_margin"),
                "ocf_m":          _pick("ocf_m"),
                "revenue_growth": _pick("revenue_growth"),
                "current_ratio":  _pick("current_ratio"),
                "period":         _pick("period"),
            }

            _conn = _as_db()
            _conn.execute(
                "UPDATE signals SET raw_data=? WHERE id=?",
                (_json.dumps(rd), row["id"])
            )
            _conn.commit(); _conn.close()
            patched += 1
            print(f"[Alpha Scanner] Patched financial_snapshot for {ticker}")
        except Exception as e:
            print(f"[Alpha Scanner] Snapshot patch failed for {row['ticker']}: {e}")

    if patched:
        print(f"[Alpha Scanner] Financial snapshot patch complete: {patched} signals updated")


def _patch_signal_sectors():
    """
    Retroactively fill sector on any active signal where sector is empty.
    Uses yfinance. Safe to run on every scan — skips signals that already
    have a sector value.
    """
    import json as _json
    conn = _as_db()
    rows = conn.execute(
        "SELECT id, ticker, sector FROM signals WHERE status='active' AND (sector IS NULL OR sector='')"
    ).fetchall()
    conn.close()

    patched = 0
    for row in rows:
        try:
            ticker = row["ticker"]
            sector = ""
            try:
                import yfinance as _yf
                sector = _yf.Ticker(ticker).info.get("sector", "") or ""
            except Exception:
                pass
            if not sector:
                continue
            _conn = _as_db()
            _conn.execute("UPDATE signals SET sector=? WHERE id=?", (sector, row["id"]))
            _conn.commit(); _conn.close()
            patched += 1
            print(f"[Alpha Scanner] Patched sector '{sector}' for {ticker}")
        except Exception as e:
            print(f"[Alpha Scanner] Sector patch failed for {row['ticker']}: {e}")

    if patched:
        print(f"[Alpha Scanner] Sector patch complete: {patched} signals updated")


def _patch_signal_op_margins():
    """
    Retroactively cap op_margin values that are outside -500..500 range in
    stored financial_quality signal raw_data. Also patches language_drift
    financial_snapshot.op_margin.
    Safe to run on every scan.
    """
    import json as _json
    conn = _as_db()
    rows = conn.execute(
        "SELECT id, ticker, signal_type, raw_data FROM signals WHERE status='active'"
    ).fetchall()
    conn.close()

    patched = 0
    for row in rows:
        try:
            rd = _json.loads(row["raw_data"] or "{}")
            changed = False

            # financial_quality: key_metrics.latest_z_score / op_margin fields in thesis (text — skip)
            # For financial_quality the op_margin isn't directly stored as a top-level key,
            # it lives in the thesis text. We can't safely rewrite prose, so skip those.

            # language_drift: financial_snapshot.op_margin
            if row["signal_type"] == "language_drift":
                fs = rd.get("financial_snapshot") or {}
                om = fs.get("op_margin")
                if om is not None and (om < -500 or om > 500):
                    fs["op_margin"] = round(max(-500.0, min(500.0, om)), 1)
                    rd["financial_snapshot"] = fs
                    changed = True

            if changed:
                _conn = _as_db()
                _conn.execute("UPDATE signals SET raw_data=? WHERE id=?", (_json.dumps(rd), row["id"]))
                _conn.commit(); _conn.close()
                patched += 1
                print(f"[Alpha Scanner] Patched op_margin for {row['ticker']}")
        except Exception as e:
            print(f"[Alpha Scanner] Op-margin patch failed for {row['ticker']}: {e}")

    if patched:
        print(f"[Alpha Scanner] Op-margin patch complete: {patched} signals updated")


def _run_alpha_scanner():
    """
    Full daily Alpha Scanner run. Called by cron endpoint.
    1. Refresh universe
    2. Resolve stale signals
    3. Language drift scan (new filings only)
    4. Insider transaction scan
    5. SAM.gov contract scan
    """
    import json as _json
    print("[Alpha Scanner] Daily run starting...")

    # 1. Refresh universe
    universe = _run_universe_screener()
    if not universe:
        # Load from DB if screener returned nothing
        conn = _as_db()
        rows = conn.execute("SELECT * FROM universe").fetchall()
        universe = [dict(r) for r in rows]
        conn.close()

    tickers = [u["ticker"] for u in universe]
    ticker_info = {u["ticker"]: u for u in universe}
    print(f"[Alpha Scanner] Universe: {len(tickers)} tickers")

    # 2. Resolve stale signals
    _resolve_stale_signals()

    # 2b. Retroactive financial snapshot patch — fills in any language_drift signals
    # that were saved before the financial_snapshot feature was added (Sept 26 2026).
    # Runs at scan start; skips signals that already have financial_snapshot.
    try:
        _patch_ld_financial_snapshots()
    except Exception as _pe:
        print(f"[Alpha Scanner] Financial snapshot patch error: {_pe}")

    try:
        _patch_signal_sectors()
    except Exception as _pe:
        print(f"[Alpha Scanner] Sector patch error: {_pe}")

    try:
        _patch_signal_op_margins()
    except Exception as _pe:
        print(f"[Alpha Scanner] Op-margin patch error: {_pe}")

    new_signals = 0

    # 3. Language drift — first run: 100/day batches; subsequent runs: 30/day rotation
    # Rotation: always picks the tickers least-recently scanned (NULL first = never scanned)
    conn_ld = _as_db()
    existing_ld_signals = conn_ld.execute(
        "SELECT COUNT(*) FROM signals WHERE signal_type='language_drift'"
    ).fetchone()[0]
    is_first_ld_run = (existing_ld_signals == 0)
    # Cap first run at 100 to control cost — full universe covered in ~11 daily runs
    batch_size = 100 if is_first_ld_run else 30
    # Least-recently-scanned rotation: NULL last_scanned_ld comes first
    ld_rows = conn_ld.execute(
        "SELECT ticker FROM universe ORDER BY last_scanned_ld ASC NULLS FIRST LIMIT ?",
        (batch_size,)
    ).fetchall()
    conn_ld.close()
    sample = [r[0] for r in ld_rows] if ld_rows else tickers[:batch_size]
    print(f"[Alpha Scanner] Language drift batch: {len(sample)} tickers (first_run={is_first_ld_run})")
    for ticker in sample:
        try:
            signal = _run_language_drift_analysis(ticker)
            # Mark scanned regardless of whether a signal was found
            try:
                _conn = _as_db()
                _conn.execute(
                    "UPDATE universe SET last_scanned_ld=? WHERE ticker=?",
                    (datetime.now(timezone.utc).isoformat(), ticker)
                )
                _conn.commit(); _conn.close()
            except Exception:
                pass
            if signal:
                info = ticker_info.get(ticker, {})
                price = None
                mc    = info.get("market_cap", 0.0) or 0.0
                name  = info.get("name", ticker) or ticker
                sector = info.get("sector", "") or ""
                try:
                    import yfinance as _yf
                    fi = _yf.Ticker(ticker).fast_info
                    price = fi.last_price
                    if not mc:
                        mc = getattr(fi, "market_cap", 0.0) or 0.0
                except Exception:
                    pass
                result = _save_signal(ticker, signal, price,
                                      name=name, market_cap=mc, sector=sector)
                if result == "new":
                    new_signals += 1
                    print(f"[Alpha Scanner] NEW signal: {ticker} — {signal['title']}")
        except Exception as e:
            print(f"[Alpha Scanner] Language drift error {ticker}: {e}")

    # 4. Financial intelligence scan (5-module dual timeframe)
    # Rotation: always picks the tickers least-recently scanned (NULL first = never scanned)
    conn_check = _as_db()
    existing_fin_signals = conn_check.execute(
        "SELECT COUNT(*) FROM signals WHERE signal_type='financial_quality'"
    ).fetchone()[0]
    is_first_fin_run = (existing_fin_signals == 0)
    fin_batch_size = 100 if is_first_fin_run else 30
    # Least-recently-scanned rotation: NULL last_scanned_fin comes first
    fin_rows = conn_check.execute(
        "SELECT ticker FROM universe ORDER BY last_scanned_fin ASC NULLS FIRST LIMIT ?",
        (fin_batch_size,)
    ).fetchall()
    conn_check.close()
    fin_sample = [r[0] for r in fin_rows] if fin_rows else tickers[:fin_batch_size]
    print(f"[Alpha Scanner] Financial intelligence batch: {len(fin_sample)} tickers (first_run={is_first_fin_run})")
    for ticker in fin_sample:
        try:
            signal = _run_financial_intelligence(ticker)
            # Mark scanned regardless of whether a signal was found
            try:
                _conn = _as_db()
                _conn.execute(
                    "UPDATE universe SET last_scanned_fin=? WHERE ticker=?",
                    (datetime.now(timezone.utc).isoformat(), ticker)
                )
                _conn.commit(); _conn.close()
            except Exception:
                pass
            if signal:
                info = ticker_info.get(ticker, {})
                price = None
                mc    = info.get("market_cap", 0.0) or 0.0
                name  = info.get("name", ticker) or ticker
                sector = info.get("sector", "") or ""
                try:
                    import yfinance as _yf
                    fi = _yf.Ticker(ticker).fast_info
                    price = fi.last_price
                    if not mc:
                        mc = getattr(fi, "market_cap", 0.0) or 0.0
                except Exception:
                    pass
                result = _save_signal(ticker, signal, price,
                                      name=name, market_cap=mc, sector=sector)
                if result == "new":
                    new_signals += 1
                    print(f"[Alpha Scanner] NEW financial signal: {ticker} — {signal['title']}")
        except Exception as e:
            print(f"[Alpha Scanner] Financial intelligence error {ticker}: {e}")

    # 5. Insider scan
    insider_signals = _run_insider_scan(tickers)
    for sig in insider_signals:
        ticker = sig.pop("ticker")
        info = ticker_info.get(ticker, {})
        price = None
        try:
            import yfinance as _yf
            price = _yf.Ticker(ticker).fast_info.last_price
        except Exception:
            pass
        result = _save_signal(ticker, sig, price)
        if result == "new":
            new_signals += 1

    # 5. Contract scan
    contract_signals = _run_contract_scan(universe)
    for sig in contract_signals:
        ticker = sig.pop("ticker")
        price = None
        try:
            import yfinance as _yf
            price = _yf.Ticker(ticker).fast_info.last_price
        except Exception:
            pass
        result = _save_signal(ticker, sig, price)
        if result == "new":
            new_signals += 1

    print(f"[Alpha Scanner] Daily run complete. {new_signals} new signals.")
    return {
        "universe_size": len(tickers),
        "new_signals": new_signals,
        "run_at": datetime.now(timezone.utc).isoformat(),
    }


# ── Alpha Scanner API endpoints ────────────────────────────────────────────────

@app.get("/alpha-scanner/reset")
def alpha_scanner_reset(token: str = ""):
    """Clear all signals and universe — forces a full first-run on next /run call."""
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid token")
    conn = _as_db()
    conn.execute("DELETE FROM signals")
    conn.execute("DELETE FROM universe")
    conn.commit()
    conn.close()
    return {"status": "reset", "message": "All signals and universe cleared. Next /run will be a full first-run scan."}


_scanner_running = False

@app.get("/alpha-scanner/run")
def alpha_scanner_run(background_tasks: BackgroundTasks, token: str = ""):
    """Trigger daily Alpha Scanner run. Returns immediately; scan runs in background."""
    global _scanner_running
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid token")
    if _scanner_running:
        return {"status": "already_running", "message": "Scan already in progress. Check /alpha-scanner/signals for results."}
    _scanner_running = True
    def _run_and_clear():
        global _scanner_running
        try:
            _run_alpha_scanner()
        finally:
            _scanner_running = False
    background_tasks.add_task(_run_and_clear)
    return {"status": "started", "message": "Scan started in background. Check /alpha-scanner/signals in a few minutes."}


@app.get("/alpha-scanner/signals")
def alpha_scanner_signals(status: str = "active", limit: int = 50):
    """
    Return active signal cards for the Alpha Scanner feed.
    Each card includes: ticker, name, mc, signals, conviction, direction, thesis.
    Sorted: NEW (last 24h) first, then UPDATED (last 48h), then by conviction desc.
    """
    import json as _json
    conn = _as_db()
    rows = conn.execute("""
        SELECT s.*,
               COALESCE(NULLIF(s.name,''), u.name, s.ticker)   AS name,
               COALESCE(NULLIF(s.market_cap,0), u.market_cap, 0) AS market_cap,
               COALESCE(NULLIF(s.sector,''), u.sector, '')       AS sector
        FROM signals s
        LEFT JOIN universe u ON s.ticker = u.ticker
        WHERE s.status = ?
        ORDER BY s.last_updated DESC
        LIMIT ?
    """, (status, limit)).fetchall()
    conn.close()

    now = datetime.now(timezone.utc)
    cards = []
    for r in rows:
        first_seen_dt = datetime.fromisoformat(r["first_seen"].replace("Z", "+00:00"))
        last_upd_dt   = datetime.fromisoformat(r["last_updated"].replace("Z", "+00:00"))
        hours_since_first = (now - first_seen_dt).total_seconds() / 3600
        hours_since_update = (now - last_upd_dt).total_seconds() / 3600

        badge = None
        if hours_since_first <= 24:
            badge = "NEW"
        elif hours_since_update <= 48:
            badge = "UPDATED"

        raw_data = {}
        try:
            raw_data = _json.loads(r["raw_data"] or "{}")
        except Exception:
            pass

        cards.append({
            "id": r["id"],
            "ticker": r["ticker"],
            "name": r["name"] or r["ticker"],
            "market_cap": r["market_cap"],
            "sector": r["sector"] or "",
            "signal_type": r["signal_type"],
            "direction": r["direction"],
            "conviction": r["conviction"],
            "title": r["title"],
            "thesis": r["thesis"],
            "badge": badge,
            "first_seen": r["first_seen"],
            "last_updated": r["last_updated"],
            "price_at_signal": r["price_at_signal"],
            "raw_data": raw_data,
        })

    # Sort: NEW first, then UPDATED, then by conviction
    def sort_key(c):
        badge_order = {"NEW": 0, "UPDATED": 1, None: 2}
        return (badge_order.get(c["badge"], 2), -c["conviction"])

    cards.sort(key=sort_key)
    return {"signals": cards, "total": len(cards)}


@app.get("/alpha-scanner/ticker/{ticker}")
def alpha_scanner_ticker(ticker: str):
    """Return all signals for a specific ticker."""
    import json as _json
    ticker = ticker.upper().strip()
    conn = _as_db()
    rows = conn.execute("""
        SELECT s.*, u.name, u.market_cap, u.sector
        FROM signals s
        LEFT JOIN universe u ON s.ticker = u.ticker
        WHERE s.ticker = ?
        ORDER BY s.last_updated DESC
    """, (ticker,)).fetchall()
    conn.close()

    signals = []
    for r in rows:
        raw_data = {}
        try:
            raw_data = _json.loads(r["raw_data"] or "{}")
        except Exception:
            pass
        signals.append({**dict(r), "raw_data": raw_data})

    return {"ticker": ticker, "signals": signals}


@app.get("/alpha-scanner/status")
def alpha_scanner_status():
    """Return universe size, signal counts, last run info."""
    conn = _as_db()
    universe_count = conn.execute("SELECT COUNT(*) FROM universe").fetchone()[0]
    active_signals = conn.execute("SELECT COUNT(*) FROM signals WHERE status='active'").fetchone()[0]
    new_24h = conn.execute(
        "SELECT COUNT(*) FROM signals WHERE status='active' AND first_seen >= datetime('now','-1 day')"
    ).fetchone()[0]
    conn.close()
    return {
        "universe_size": universe_count,
        "active_signals": active_signals,
        "new_last_24h": new_24h,
    }


# ══════════════════════════════════════════════════════════════════════════════
#  ALPHA SCANNER v2 — rules-first, filing-triggered, with a public track record
#  Logic lives in alpha_scanner_v2.py. v1 endpoints above stay live until the
#  new page is switched over.
# ══════════════════════════════════════════════════════════════════════════════
import alpha_scanner_v2 as _as2

_as2_running = False

@app.get("/alpha-scanner/v2/run")
def alpha_scanner_v2_run(background_tasks: BackgroundTasks, token: str = "", mode: str = "daily"):
    """daily = companies that filed a 10-K/10-Q since the last run; full = all listed companies (weekly)."""
    global _as2_running
    if not REFRESH_TOKEN or token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Invalid token")
    if mode not in ("daily", "full"):
        raise HTTPException(status_code=400, detail="mode must be daily or full")
    if _as2_running:
        return {"status": "already_running"}
    _as2_running = True
    def _job():
        global _as2_running
        try:
            print("[Alpha Scanner v2]", _as2.run(mode=mode, anthropic_key=ANTHROPIC_API_KEY))
        finally:
            _as2_running = False
    background_tasks.add_task(_job)
    return {"status": "started", "mode": mode}


@app.get("/alpha-scanner/v2/signals")
def alpha_scanner_v2_signals(status: str = "active", limit: int = 200):
    if status not in ("active", "closed"):
        raise HTTPException(status_code=400, detail="status must be active or closed")
    return _as2.list_signals(status=status, limit=max(1, min(limit, 500)))


@app.get("/alpha-scanner/v2/scorecard")
def alpha_scanner_v2_scorecard():
    return _as2.scorecard()


# ══════════════════════════════════════════════════════════════════════════════
#  PORTFOLIO OPTIMISER  —  /optimise  &  /fintiq-portfolios
# ══════════════════════════════════════════════════════════════════════════════

try:
    import numpy as np
    from scipy.optimize import minimize
    _SCIPY_OK = True
except ImportError:
    _SCIPY_OK = False

from pydantic import BaseModel

class OptimiseRequest(BaseModel):
    tickers: list[str]
    period: str = "2y"          # yfinance period string
    allow_shorts: bool = False
    risk_free: float = 0.045    # annualised risk-free rate
    min_weight: float = 0.03    # minimum allocation per ticker (0.03 = 3% floor for diversification)
    max_weight: float = 0.40    # maximum allocation per ticker (0.40 = 40% cap)


def _compute_portfolio(tickers: list[str], period: str, allow_shorts: bool, rf: float,
                       min_weight: float = 0.03, max_weight: float = 0.40) -> dict:
    """
    Fetches prices, builds efficient frontier, computes all 5 ratios.
    Returns serialisable dict.
    """
    if not _SCIPY_OK:
        raise RuntimeError("scipy not installed on this server")

    # ── 1. Fetch prices (tickers + SPY benchmark) ─────────────────────────────
    all_tickers = list(dict.fromkeys(tickers + ["SPY"]))  # deduplicate, preserve order
    raw = yf.download(all_tickers, period=period, auto_adjust=True, progress=False)["Close"]
    if len(all_tickers) == 1:
        raw = raw.to_frame(name=all_tickers[0])

    # Drop tickers with <30 valid trading days
    valid = [t for t in tickers if t in raw.columns and raw[t].dropna().shape[0] >= 30]
    if len(valid) < 2:
        raise ValueError("Need at least 2 tickers with sufficient price history")

    spy_returns = None
    if "SPY" in raw.columns:
        spy_prices  = raw["SPY"].dropna()
        spy_returns = spy_prices.pct_change().dropna()

    prices = raw[valid].dropna()
    rets   = prices.pct_change().dropna()

    ann_ret   = rets.mean() * 252              # annualised mean return
    cov_daily = rets.cov()
    cov_ann   = cov_daily * 252                # annualised covariance
    n         = len(valid)

    # ── 2. Efficient frontier via SLSQP ───────────────────────────────────────
    # Long-only: apply min/max weight floors so optimizer diversifies across all tickers
    # Shorts mode: unrestricted (-1 to 1)
    if allow_shorts:
        bounds = ((-1.0, 1.0),) * n
    else:
        # Clamp min_weight so constraints are feasible (n × min_weight must be ≤ 1)
        eff_min = min(min_weight, 1.0 / n) if n > 0 else min_weight
        eff_max = max(max_weight, eff_min)
        bounds = ((eff_min, eff_max),) * n
    constraints = [{"type": "eq", "fun": lambda w: np.sum(w) - 1}]

    def port_vol(w):
        return float(np.sqrt(w @ cov_ann.values @ w))

    def port_ret(w):
        return float(ann_ret.values @ w)

    def neg_sharpe(w):
        r = port_ret(w)
        s = port_vol(w)
        return -(r - rf) / s if s > 1e-9 else 1e9

    # Max-Sharpe portfolio
    w0 = np.ones(n) / n
    res_sharpe = minimize(neg_sharpe, w0, method="SLSQP",
                          bounds=bounds, constraints=constraints,
                          options={"maxiter": 1000, "ftol": 1e-9})
    w_sharpe = res_sharpe.x

    # Min-Vol portfolio
    res_minvol = minimize(port_vol, w0, method="SLSQP",
                          bounds=bounds, constraints=constraints,
                          options={"maxiter": 1000, "ftol": 1e-9})
    w_minvol = res_minvol.x

    # Frontier: sweep target returns
    ret_min  = float(ann_ret.min())
    ret_max  = float(ann_ret.max())
    n_points = 60
    targets  = np.linspace(ret_min, ret_max, n_points)
    frontier_vols, frontier_rets = [], []
    for tgt in targets:
        cons = [{"type": "eq", "fun": lambda w: np.sum(w) - 1},
                {"type": "eq", "fun": lambda w, t=tgt: port_ret(w) - t}]
        res = minimize(port_vol, w0, method="SLSQP",
                       bounds=bounds, constraints=cons,
                       options={"maxiter": 500, "ftol": 1e-9})
        if res.success:
            frontier_vols.append(round(float(port_vol(res.x)), 6))
            frontier_rets.append(round(float(port_ret(res.x)), 6))

    # ── 3. Compute portfolio metrics for max-Sharpe weights ───────────────────
    def compute_metrics(w, label="portfolio"):
        r  = port_ret(w)
        s  = port_vol(w)
        sharpe = (r - rf) / s if s > 1e-9 else 0.0

        # Sortino — downside deviation
        port_daily = rets.values @ w
        daily_rf   = rf / 252
        downside   = port_daily[port_daily < daily_rf] - daily_rf
        sortino_denom = float(np.sqrt(np.mean(downside**2) * 252)) if len(downside) > 0 else 1e-9
        sortino = (r - rf) / sortino_denom if sortino_denom > 1e-9 else 0.0

        # Beta vs SPY & Treynor / Jensen's Alpha / Information Ratio
        treynor = alpha = info_ratio = 0.0
        beta_p  = 0.0
        if spy_returns is not None:
            common = spy_returns.index.intersection(rets.index)
            if len(common) > 10:
                spy_d   = spy_returns.loc[common].values
                port_d  = rets.loc[common].values @ w
                cov_sp  = np.cov(port_d, spy_d)
                var_spy = cov_sp[1, 1]
                beta_p  = float(cov_sp[0, 1] / var_spy) if var_spy > 1e-9 else 1.0
                spy_ann = float(spy_d.mean() * 252)
                treynor = (r - rf) / beta_p if abs(beta_p) > 1e-9 else 0.0
                alpha   = r - (rf + beta_p * (spy_ann - rf))
                tracking_err = float(np.std(port_d - spy_d, ddof=1) * np.sqrt(252))
                info_ratio   = (r - spy_ann) / tracking_err if tracking_err > 1e-9 else 0.0

        return {
            "annualised_return": round(r, 6),
            "annualised_vol":    round(s, 6),
            "sharpe":    round(sharpe, 4),
            "sortino":   round(sortino, 4),
            "treynor":   round(treynor, 4),
            "alpha":     round(alpha, 4),
            "info_ratio": round(info_ratio, 4),
            "beta":      round(beta_p, 4),
        }

    metrics_sharpe = compute_metrics(w_sharpe, "max_sharpe")
    metrics_minvol = compute_metrics(w_minvol, "min_vol")
    metrics_ew     = compute_metrics(np.ones(n) / n, "equal_weight")

    # SPY benchmark metrics
    spy_metrics = None
    if spy_returns is not None:
        spy_ann_r  = float(spy_returns.mean() * 252)
        spy_ann_v  = float(spy_returns.std() * np.sqrt(252))
        spy_sharpe = (spy_ann_r - rf) / spy_ann_v if spy_ann_v > 1e-9 else 0.0
        spy_metrics = {
            "annualised_return": round(spy_ann_r, 6),
            "annualised_vol":    round(spy_ann_v, 6),
            "sharpe":    round(spy_sharpe, 4),
        }

    # ── 4. Correlation matrix ─────────────────────────────────────────────────
    corr = rets.corr().round(4).values.tolist()

    # ── 5. Individual ticker stats ────────────────────────────────────────────
    ticker_stats = {}
    for t in valid:
        ticker_stats[t] = {
            "annualised_return": round(float(ann_ret[t]), 6),
            "annualised_vol":    round(float(np.sqrt(cov_ann.loc[t, t])), 6),
        }

    # ── 6. Ticker names + sectors (parallel yfinance info fetch) ─────────────
    _ETF_META = {
        "VOO":("Vanguard S&P 500 ETF","Broad Market ETF"),"SPY":("SPDR S&P 500 ETF","Broad Market ETF"),
        "VTI":("Vanguard Total Market ETF","Broad Market ETF"),"IWM":("iShares Russell 2000 ETF","Broad Market ETF"),
        "QQQ":("Invesco Nasdaq-100 ETF","Technology ETF"),"XLK":("Technology Select ETF","Technology ETF"),
        "SMH":("VanEck Semiconductors ETF","Technology ETF"),"SOXX":("iShares Semiconductor ETF","Technology ETF"),
        "ARKK":("ARK Innovation ETF","Innovation ETF"),"ARKW":("ARK Next Gen ETF","Innovation ETF"),
        "XLF":("Financials Select ETF","Financials ETF"),"KRE":("Regional Banks ETF","Financials ETF"),
        "XLV":("Healthcare Select ETF","Healthcare ETF"),"IBB":("iShares Biotech ETF","Healthcare ETF"),
        "XLE":("Energy Select ETF","Energy ETF"),"USO":("US Oil Fund","Energy ETF"),
        "XLU":("Utilities Select ETF","Utilities ETF"),"XLP":("Consumer Staples ETF","Consumer Defensive ETF"),
        "XLY":("Consumer Discretionary ETF","Consumer Cyclical ETF"),
        "VNQ":("Vanguard Real Estate ETF","Real Estate ETF"),"IYR":("iShares Real Estate ETF","Real Estate ETF"),
        "TLT":("iShares 20yr Treasury ETF","Fixed Income"),"IEF":("iShares 10yr Treasury ETF","Fixed Income"),
        "AGG":("iShares Core Bond ETF","Fixed Income"),"BND":("Vanguard Total Bond ETF","Fixed Income"),
        "LQD":("iShares Corp Bond ETF","Fixed Income"),"HYG":("iShares High Yield ETF","Fixed Income"),
        "SHY":("iShares 1-3yr Treasury ETF","Fixed Income"),
        "GLD":("SPDR Gold ETF","Commodities"),"SLV":("iShares Silver ETF","Commodities"),
        "PDBC":("Invesco Commodities ETF","Commodities"),
        "VEA":("Vanguard Developed Markets ETF","International ETF"),
        "VWO":("Vanguard Emerging Markets ETF","International ETF"),
        "EFA":("iShares MSCI EAFE ETF","International ETF"),
        "VYM":("Vanguard High Dividend ETF","Dividend ETF"),"SCHD":("Schwab Dividend ETF","Dividend ETF"),
        "DVY":("iShares Dividend ETF","Dividend ETF"),
    }
    def _fetch_one_meta(t):
        if t in _ETF_META:
            return t, _ETF_META[t]
        try:
            info   = yf.Ticker(t).info
            name   = info.get("shortName") or info.get("longName") or t
            sector = info.get("sector") or "Other"
            return t, (name, sector)
        except Exception:
            return t, (t, "Other")

    from concurrent.futures import ThreadPoolExecutor as _TPE
    ticker_names, ticker_sectors = {}, {}
    with _TPE(max_workers=6) as ex:
        for t, (nm, sec) in ex.map(_fetch_one_meta, valid):
            ticker_names[t]   = nm
            ticker_sectors[t] = sec

    return {
        "tickers":        valid,
        "period":         period,
        "allow_shorts":   allow_shorts,
        "frontier":       {"vols": frontier_vols, "rets": frontier_rets},
        "max_sharpe":     {"weights": {t: round(float(w_sharpe[i]), 6) for i, t in enumerate(valid)},
                           "metrics": metrics_sharpe},
        "min_vol":        {"weights": {t: round(float(w_minvol[i]), 6) for i, t in enumerate(valid)},
                           "metrics": metrics_minvol},
        "equal_weight":   {"weights": {t: round(1/n, 6) for t in valid},
                           "metrics": metrics_ew},
        "benchmark_spy":  spy_metrics,
        "correlation":    corr,
        "ticker_stats":   ticker_stats,
        "ticker_names":   ticker_names,
        "ticker_sectors": ticker_sectors,
        "computed_at":    time.time(),
    }


@app.post("/optimise")
def optimise_portfolio(req: OptimiseRequest):
    """
    Run mean-variance optimisation on a custom watchlist.
    Returns efficient frontier + max-Sharpe + min-vol portfolios + 5 ratios.
    """
    tickers = [t.upper().strip() for t in req.tickers if t.strip()]
    if len(tickers) < 2:
        raise HTTPException(status_code=422, detail="Supply at least 2 tickers")
    if len(tickers) > 25:
        raise HTTPException(status_code=422, detail="Maximum 25 tickers per request")
    try:
        result = _compute_portfolio(tickers, req.period, req.allow_shorts, req.risk_free,
                                    req.min_weight, req.max_weight)
        return result
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Optimisation failed: {e}")


# ── Fintiq model portfolios ───────────────────────────────────────────────────

_FINTIQ_MODEL_PORTFOLIOS = {
    "income_preserve": {
        "name": "Income & Preserve",
        "description": "Capital preservation with steady income. Dividend equities, bonds, REITs, and defensive large-caps.",
        "tickers": ["VYM", "SCHD", "TLT", "IEF", "O", "PLD", "PG", "JNJ", "KO", "VNQ"],
        "theme_color": "#22c55e",
        "risk_label": "Conservative",
        "icon": "🛡️",
    },
    "balanced_growth": {
        "name": "Balanced Growth",
        "description": "Blend of broad market, growth equities, alternatives, and diversifiers for steady long-term compounding.",
        "tickers": ["VOO", "QQQ", "BRK-B", "MSFT", "AAPL", "JPM", "UNH", "GLD", "AGG", "VEA"],
        "theme_color": "#3b82f6",
        "risk_label": "Moderate",
        "icon": "⚖️",
    },
    "high_conviction": {
        "name": "High Conviction",
        "description": "Concentrated positions across high-growth themes: AI, semiconductors, cloud, biotech, and disruptive tech. Higher volatility expected.",
        "tickers": ["NVDA", "MSFT", "AMZN", "META", "TSLA", "GOOG", "AVGO", "AMD", "LLY", "PANW", "PLTR", "SMH", "ARKK", "CRWD", "DDOG"],
        "theme_color": "#f59e0b",
        "risk_label": "Aggressive",
        "icon": "🚀",
    },
}


def _bg_refresh_fintiq_portfolios():
    global _fintiq_portfolios_cache, _fintiq_portfolios_cached_at, _fintiq_portfolios_refreshing
    if _fintiq_portfolios_refreshing:
        return
    _fintiq_portfolios_refreshing = True
    try:
        result = {}
        for key, meta in _FINTIQ_MODEL_PORTFOLIOS.items():
            try:
                data = _compute_portfolio(meta["tickers"], "2y", False, 0.045,
                                          min_weight=0.03, max_weight=0.40)
                result[key] = {**meta, **data}
            except Exception as e:
                result[key] = {**meta, "error": str(e)}
        _fintiq_portfolios_cache     = result
        _fintiq_portfolios_cached_at = time.time()
        _kv_set("fintiq:portfolios", result, ttl_seconds=90000)  # 25 h TTL in Redis
    except Exception:
        pass
    finally:
        _fintiq_portfolios_refreshing = False


@app.get("/fintiq-portfolios")
def get_fintiq_portfolios():
    """
    Pre-computed Fintiq model portfolios. Refreshes every 24 h.
    Returns all 3 model portfolios with optimal weights + metrics.
    """
    global _fintiq_portfolios_cache, _fintiq_portfolios_cached_at, _fintiq_portfolios_refreshing
    age       = time.time() - _fintiq_portfolios_cached_at
    has_cache = bool(_fintiq_portfolios_cache)

    if has_cache:
        if age >= _FINTIQ_PORTFOLIOS_TTL and not _fintiq_portfolios_refreshing:
            threading.Thread(target=_bg_refresh_fintiq_portfolios, daemon=True).start()
        return _fintiq_portfolios_cache

    if not _fintiq_portfolios_refreshing:
        threading.Thread(target=_bg_refresh_fintiq_portfolios, daemon=True).start()
    raise HTTPException(status_code=503, detail="Fintiq portfolios are being computed — ready in ~30 seconds. Please retry.")


# ══════════════════════════════════════════════════════════════════════════════
# AUTH SYSTEM — Email OTP + Session tokens
# Storage: SQLite on Railway volume (/data/auth.db) — same persistent disk as Alpha Scanner
# Email:   Brevo HTTP API from contactfintiq@gmail.com (BREVO_API_KEY env var in Railway)
# Flow:    email → OTP (10 min expiry) → session token (30 day expiry) → user record
# ══════════════════════════════════════════════════════════════════════════════

import hashlib as _hashlib
import secrets as _secrets
import random as _random
import sqlite3 as _sqlite3
import hashlib as _hashlib_auth

def _hash_token(token: str) -> str:
    """SHA-256 hash of a session token for safe DB storage."""
    return _hashlib_auth.sha256(token.encode("utf-8")).hexdigest()

BREVO_API_KEY         = os.environ.get("BREVO_API_KEY", "")
STRIPE_SECRET_KEY     = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
STRIPE_PRICE_GBP      = "price_1URcWIFSQ5tKKNExDcY6pHie"   # £3.50/month
STRIPE_PRICE_USD      = "price_1URcWIFSQ5tKKNExCAchLzVg"   # $5.00/month

# Auth DB path — same volume as Alpha Scanner
_AUTH_DB = "/data/auth.db" if os.path.isdir("/data") else "/tmp/auth.db"


def _auth_db():
    """Get auth SQLite connection. Creates tables if they don't exist."""
    conn = _sqlite3.connect(_AUTH_DB)
    conn.row_factory = _sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            email       TEXT PRIMARY KEY,
            created_at  TEXT NOT NULL,
            free_used   INTEGER DEFAULT 0,
            subscribed  INTEGER DEFAULT 0,
            subscription_expires TEXT
        );
        CREATE TABLE IF NOT EXISTS otps (
            email      TEXT PRIMARY KEY,
            code       TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            attempts   INTEGER DEFAULT 0,
            locked_until TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token      TEXT PRIMARY KEY,
            email      TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_email ON sessions(email);
        CREATE TABLE IF NOT EXISTS portfolio (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            email        TEXT NOT NULL,
            ticker       TEXT NOT NULL,
            name         TEXT,
            sector       TEXT,
            industry     TEXT,
            trade        TEXT DEFAULT 'long',
            target_price REAL,
            stop_loss    REAL,
            dcf_value    REAL,
            shares       REAL DEFAULT 0,
            status       TEXT DEFAULT 'watching',
            entry_price  REAL,
            entry_date   TEXT,
            exit_price   REAL,
            exit_date    TEXT,
            added_at     TEXT NOT NULL,
            updated_at   TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_portfolio_email ON portfolio(email);
        CREATE TABLE IF NOT EXISTS entitlements (
            email               TEXT PRIMARY KEY,
            red_team_used       INTEGER DEFAULT 0,
            committee_used      INTEGER DEFAULT 0,
            reset_month         TEXT NOT NULL
        );
    """)
    conn.commit()
    # ── Schema migrations for existing deployments ──
    for _col_sql in [
        "ALTER TABLE portfolio ADD COLUMN status TEXT DEFAULT 'watching'",
        "ALTER TABLE portfolio ADD COLUMN entry_price REAL",
        "ALTER TABLE portfolio ADD COLUMN entry_date TEXT",
        "ALTER TABLE portfolio ADD COLUMN exit_price REAL",
        "ALTER TABLE portfolio ADD COLUMN exit_date TEXT",
        "ALTER TABLE otps ADD COLUMN attempts INTEGER DEFAULT 0",
        "ALTER TABLE otps ADD COLUMN locked_until TEXT",
    ]:
        try:
            conn.execute(_col_sql)
            conn.commit()
        except Exception:
            pass  # column already exists
    return conn


def _auth_get_user(email: str) -> dict | None:
    """Fetch user record by email. Returns dict or None."""
    try:
        conn = _auth_db()
        row = conn.execute("SELECT * FROM users WHERE email=?", (email.lower().strip(),)).fetchone()
        conn.close()
        if not row:
            return None
        return dict(row)
    except Exception as e:
        print(f"[Auth] _auth_get_user error: {e}")
        return None


def _auth_save_user(user: dict) -> bool:
    """Insert or update user record."""
    try:
        conn = _auth_db()
        conn.execute("""
            INSERT INTO users (email, created_at, free_used, subscribed, subscription_expires)
            VALUES (:email, :created_at, :free_used, :subscribed, :subscription_expires)
            ON CONFLICT(email) DO UPDATE SET
                free_used=excluded.free_used,
                subscribed=excluded.subscribed,
                subscription_expires=excluded.subscription_expires
        """, {
            "email": user["email"].lower().strip(),
            "created_at": user.get("created_at", datetime.now(timezone.utc).isoformat()),
            "free_used": 1 if user.get("free_used") else 0,
            "subscribed": 1 if user.get("subscribed") else 0,
            "subscription_expires": user.get("subscription_expires"),
        })
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"[Auth] _auth_save_user error: {e}")
        return False


def _auth_set_otp(email: str, code: str, ttl_seconds: int = 600) -> bool:
    """Store OTP for email with expiry."""
    try:
        expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
        conn = _auth_db()
        conn.execute("""
            INSERT INTO otps (email, code, expires_at, attempts, locked_until) VALUES (?,?,?,0,NULL)
            ON CONFLICT(email) DO UPDATE SET code=excluded.code, expires_at=excluded.expires_at,
                                             attempts=0, locked_until=NULL
        """, (email.lower().strip(), code, expires))
        conn.commit()
        conn.close()
        return True
    except Exception as e:
        print(f"[Auth] _auth_set_otp error: {e}")
        return False


def _auth_get_otp(email: str):
    """Fetch OTP row if not expired and not locked. Returns (code, locked) tuple.
    locked=True means account is in lockout period — no code returned."""
    try:
        conn = _auth_db()
        row = conn.execute("SELECT code, expires_at, attempts, locked_until FROM otps WHERE email=?",
                           (email.lower().strip(),)).fetchone()
        conn.close()
        if not row:
            return None, False
        now = datetime.now(timezone.utc)
        # Check lockout
        if row["locked_until"]:
            lock_until = datetime.fromisoformat(row["locked_until"])
            if lock_until.tzinfo is None:
                lock_until = lock_until.replace(tzinfo=timezone.utc)
            if now < lock_until:
                return None, True  # still locked
        # Check expiry
        exp = datetime.fromisoformat(row["expires_at"])
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if now > exp:
            return None, False  # expired
        return row["code"], False
    except Exception as e:
        print(f"[Auth] _auth_get_otp error: {e}")
        return None, False


def _auth_increment_otp_attempts(email: str) -> int:
    """Increment failed OTP attempt counter. Locks for 15 min after 5 failures. Returns new count."""
    _MAX_ATTEMPTS = 5
    _LOCK_SECONDS = 900  # 15 minutes
    try:
        conn = _auth_db()
        row = conn.execute("SELECT attempts FROM otps WHERE email=?", (email.lower().strip(),)).fetchone()
        if not row:
            conn.close()
            return 0
        new_attempts = (row["attempts"] or 0) + 1
        locked_until = None
        if new_attempts >= _MAX_ATTEMPTS:
            locked_until = (datetime.now(timezone.utc) + timedelta(seconds=_LOCK_SECONDS)).isoformat()
        conn.execute("UPDATE otps SET attempts=?, locked_until=? WHERE email=?",
                     (new_attempts, locked_until, email.lower().strip()))
        conn.commit()
        conn.close()
        return new_attempts
    except Exception as e:
        print(f"[Auth] _auth_increment_otp_attempts error: {e}")
        return 0


def _auth_del_otp(email: str):
    """Delete OTP after use."""
    try:
        conn = _auth_db()
        conn.execute("DELETE FROM otps WHERE email=?", (email.lower().strip(),))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _auth_create_session(email: str, ttl_seconds: int = 2592000) -> str:
    """Create session token (default 30 days).
    Stores SHA-256 hash in the token column — raw token returned to client, hash in DB."""
    token = _secrets.token_urlsafe(32)
    token_hash = _hash_token(token)
    expires = (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).isoformat()
    try:
        conn = _auth_db()
        conn.execute("INSERT OR REPLACE INTO sessions (token, email, expires_at) VALUES (?,?,?)",
                     (token_hash, email.lower().strip(), expires))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Auth] _auth_create_session error: {e}")
    return token  # raw token returned to client; only hash is stored in DB


def _auth_get_session_user(token: str) -> dict | None:
    """Validate session token (SHA-256 hash lookup) and return user dict or None."""
    try:
        token_hash = _hash_token(token)
        conn = _auth_db()
        row = conn.execute("SELECT email, expires_at FROM sessions WHERE token=?",
                           (token_hash,)).fetchone()
        conn.close()
        if not row:
            return None
        exp = datetime.fromisoformat(row["expires_at"])
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp < datetime.now(timezone.utc):
            return None  # expired
        return _auth_get_user(row["email"])
    except Exception as e:
        print(f"[Auth] _auth_get_session_user error: {e}")
        return None


# ── Email via Brevo ───────────────────────────────────────────────────────────

def _send_otp_email(to_email: str, code: str) -> bool:
    """Send OTP email via Brevo HTTP API from contactfintiq@gmail.com."""
    if not BREVO_API_KEY:
        print(f"[Auth] DEV MODE — OTP for {to_email}: {code}")
        return True
    html = f"""
<div style="font-family:Arial,sans-serif;max-width:480px;margin:0 auto;background:#050f1c;color:#e2e8f0;padding:32px 32px 24px;border-radius:12px;border:1px solid #1e3a5f">
  <div style="margin-bottom:24px">
    <span style="color:#f5a623;font-size:18px;font-weight:800;letter-spacing:-0.02em">Fintiq</span>
  </div>
  <h2 style="color:#e2e8f0;font-size:20px;margin:0 0 8px">Your access code</h2>
  <p style="color:#94a3b8;font-size:14px;margin:0 0 28px">Enter this code to start your stock analysis. It expires in 10&nbsp;minutes.</p>
  <div style="background:#0d1f35;border:2px solid #f5a623;border-radius:10px;padding:24px;text-align:center;margin-bottom:28px">
    <span style="font-size:40px;font-weight:800;letter-spacing:12px;color:#f5a623;font-family:monospace">{code}</span>
  </div>
  <p style="color:#475569;font-size:12px;margin:0 0 20px">If you didn&rsquo;t request this, you can safely ignore this email.</p>
  <hr style="border:none;border-top:1px solid #1e3a5f;margin:0 0 20px">
  <p style="color:#334155;font-size:11px;margin:0">Fintiq &mdash; Institutional-grade investing tools for every investor &mdash;
     <a href="https://fintiq.uk" style="color:#f5a623;text-decoration:none">fintiq.uk</a></p>
</div>"""
    try:
        r = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": BREVO_API_KEY,
                     "Content-Type": "application/json"},
            json={
                "sender": {"name": "Fintiq", "email": "hello@fintiq.uk"},
                "to": [{"email": to_email}],
                "subject": f"Your Fintiq code: {code}",
                "htmlContent": html,
            },
            timeout=10,
        )
        if r.status_code not in (200, 201):
            print(f"[Auth] Brevo error {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        print(f"[Auth] Email send error: {e}")
        return False


# ── Session extraction helper ─────────────────────────────────────────────────

def _get_session_user(request: Request) -> dict | None:
    """Extract Bearer token from Authorization header and return user dict or None."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    if not token:
        return None
    return _auth_get_session_user(token)


# ── Auth endpoints ─────────────────────────────────────────────────────────────

@app.post("/auth/request-otp")
def auth_request_otp(payload: dict, request: Request):
    """
    Step 1 — User submits email.
    Generates 6-digit OTP, stores in SQLite (/data/auth.db, 10 min expiry), sends via Brevo.
    Rate-limited: 5 OTPs per email per hour, 20 per IP per hour.
    """
    email = (payload.get("email") or "").strip().lower()
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    # Rate limiting — per email (5/hour) and per IP (20/hour)
    client_ip = request.headers.get("x-forwarded-for", request.client.host or "unknown").split(",")[0].strip()
    if not _rate_limit_check(f"rl:otp_email:{email}", limit=5, window_seconds=3600):
        raise HTTPException(status_code=429, detail="Too many requests for this email. Please wait before trying again.")
    if not _rate_limit_check(f"rl:otp_ip:{client_ip}", limit=20, window_seconds=3600):
        raise HTTPException(status_code=429, detail="Too many requests from this IP. Please wait before trying again.")

    code = str(_secrets.randbelow(900000) + 100000)
    if not _auth_set_otp(email, code, ttl_seconds=600):
        raise HTTPException(status_code=503, detail="Could not store code. Please retry.")

    if not _send_otp_email(email, code):
        raise HTTPException(status_code=503, detail="Could not send email. Please retry.")

    return {"status": "sent", "email": email}



@app.post("/auth/verify-otp")
def auth_verify_otp(payload: dict):
    """
    Step 2 — User submits email + 6-digit code.
    Verifies OTP, creates or retrieves user record, returns session token.
    Response: {session_token, user: {email, free_used, subscribed}}
    """
    email = (payload.get("email") or "").strip().lower()
    code  = (payload.get("code") or "").strip()

    if not email or not code:
        raise HTTPException(status_code=400, detail="Email and code are required.")

    stored_code, locked = _auth_get_otp(email)
    if locked:
        raise HTTPException(status_code=429, detail="Too many incorrect attempts. Please request a new code in 15 minutes.")
    if not stored_code:
        raise HTTPException(status_code=400, detail="Code expired or not found. Request a new one.")
    if stored_code != code:
        attempts = _auth_increment_otp_attempts(email)
        remaining = max(0, 5 - attempts)
        if remaining == 0:
            raise HTTPException(status_code=429, detail="Too many incorrect attempts. Please request a new code in 15 minutes.")
        raise HTTPException(status_code=400, detail=f"Incorrect code. {remaining} attempt{'s' if remaining != 1 else ''} remaining.")

    # OTP valid — delete it (single use)
    _auth_del_otp(email)

    # Get or create user record
    user = _auth_get_user(email)
    if not user:
        user = {
            "email": email,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "free_used": False,
            "subscribed": False,
            "subscription_expires": None,
        }
    _auth_save_user(user)

    # Create session token (30 days)
    token = _auth_create_session(email, ttl_seconds=2592000)

    return {
        "session_token": token,
        "user": {
            "email": user["email"],
            "free_used": bool(user.get("free_used", False)),
            "subscribed": bool(user.get("subscribed", False)),
        },
    }


@app.get("/auth/session")
def auth_check_session(request: Request):
    """
    Validate session token (Authorization: Bearer <token>).
    Returns {authenticated, user} or {authenticated: false}.
    """
    user = _get_session_user(request)
    if not user:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": {
            "email": user["email"],
            "free_used": bool(user.get("free_used", False)),
            "subscribed": bool(user.get("subscribed", False)),
        },
    }


@app.post("/auth/use-session")
def auth_use_session(request: Request):
    """
    Called the moment Deep Dive loads for a ticker — marks free_used=True.
    - Subscribed users: always allowed, no mark.
    - First-time users: mark free_used=True, return ok.
    - Already used + not subscribed: raise 402 (paywall).
    """
    user = _get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated.")

    if bool(user.get("subscribed", False)):
        return {"ok": True, "subscribed": True}

    if bool(user.get("free_used", False)):
        raise HTTPException(status_code=402, detail="Free session already used.")

    # Mark free session consumed
    user["free_used"] = True
    _auth_save_user(user)
    return {"ok": True, "free_used_now": True}


@app.get("/auth/admin/set-subscribed")
def auth_admin_set_subscribed(email: str, token: str, value: int = 1):
    """Admin endpoint — manually set subscribed flag for an email."""
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")
    email = email.strip().lower()
    user = _auth_get_user(email) or {
        "email": email,
        "created_at": datetime.utcnow().isoformat(),
        "free_used": True,
        "subscribed": bool(value),
        "subscription_expires": None,
    }
    user["subscribed"] = bool(value)
    _auth_save_user(user)
    return {"ok": True, "email": email, "subscribed": bool(value)}


# ── Stripe — Checkout + Webhook ───────────────────────────────────────────────
import hmac as _hmac, hashlib as _hashlib2

def _stripe_verify_signature(payload: bytes, sig_header: str, secret: str) -> bool:
    """Verify Stripe webhook HMAC-SHA256 signature without the stripe library."""
    try:
        parts: dict[str, list] = {}
        for item in sig_header.split(","):
            k, v = item.split("=", 1)
            parts.setdefault(k.strip(), []).append(v.strip())
        timestamp = parts.get("t", [""])[0]
        signatures = parts.get("v1", [])
        signed = f"{timestamp}.{payload.decode('utf-8')}"
        expected = _hmac.new(
            secret.encode("utf-8"), signed.encode("utf-8"), _hashlib2.sha256
        ).hexdigest()
        return any(_hmac.compare_digest(expected, s) for s in signatures)
    except Exception:
        return False


@app.post("/create-checkout-session")
async def create_checkout_session(request: Request):
    """Creates a Stripe Checkout session for the paywall Subscribe button."""
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Stripe not configured.")
    body = await request.json()
    email    = body.get("email", "").strip().lower()
    currency = body.get("currency", "gbp").lower()
    price_id = STRIPE_PRICE_USD if currency == "usd" else STRIPE_PRICE_GBP
    if not email:
        raise HTTPException(status_code=400, detail="email required")

    ticker = body.get("ticker", "")
    success_url = f"https://www.fintiq.uk/deep-dive.html?subscribed=success&ticker={ticker}" if ticker else "https://www.fintiq.uk/deep-dive.html?subscribed=success"

    r = requests.post(
        "https://api.stripe.com/v1/checkout/sessions",
        auth=(STRIPE_SECRET_KEY, ""),
        data={
            "mode": "subscription",
            "customer_email": email,
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "success_url": success_url,
            "cancel_url": "https://www.fintiq.uk/deep-dive.html",
            "metadata[fintiq_email]": email,
            "allow_promotion_codes": "true",
            # Explicit payment methods: disables Stripe Link (no cross-merchant phone prompt)
            # Card covers Apple Pay / Google Pay automatically on supported devices.
            "payment_method_types[0]": "card",
            "payment_method_types[1]": "paypal",
        },
        timeout=10,
    )
    if r.status_code not in (200, 201):
        print(f"[Stripe] Checkout error {r.status_code}: {r.text[:300]}")
        raise HTTPException(status_code=500, detail="Could not create checkout session.")
    return {"checkout_url": r.json()["url"]}


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Handles Stripe events — flips subscribed flag in auth.db."""
    payload    = await request.body()
    sig_header = request.headers.get("stripe-signature", "")

    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="Webhook secret not configured — contact support.")
    if not _stripe_verify_signature(payload, sig_header, STRIPE_WEBHOOK_SECRET):
        raise HTTPException(status_code=400, detail="Invalid Stripe signature.")

    event      = json.loads(payload)
    event_type = event.get("type", "")
    print(f"[Stripe] Webhook: {event_type}")

    if event_type == "checkout.session.completed" and \
            (event["data"]["object"].get("metadata") or {}).get("product") == "atlas_credits":
        # Catalyst Atlas credit pack (one-off payment): add credits, never a subscription
        s = event["data"]["object"]
        if s.get("payment_status") == "paid":
            _atlas_add_credits(s.get("id", ""),
                               (s.get("metadata", {}).get("fintiq_email") or s.get("customer_email") or "").strip().lower(),
                               int(s.get("metadata", {}).get("credits") or ATLAS_PACK_CREDITS))
        return {"ok": True}

    if event_type == "checkout.session.completed":
        session = event["data"]["object"]
        email   = (session.get("customer_email") or
                   session.get("metadata", {}).get("fintiq_email", "")).strip().lower()
        if email:
            user = _auth_get_user(email) or {
                "email": email,
                "created_at": datetime.utcnow().isoformat(),
                "free_used": True,
                "subscribed": True,
                "subscription_expires": None,
            }
            user["subscribed"] = True
            _auth_save_user(user)
            print(f"[Stripe] ✓ Subscribed: {email}")

    elif event_type in ("customer.subscription.deleted", "customer.subscription.paused"):
        customer_id = event["data"]["object"].get("customer", "")
        if customer_id and STRIPE_SECRET_KEY:
            try:
                cr = requests.get(
                    f"https://api.stripe.com/v1/customers/{customer_id}",
                    auth=(STRIPE_SECRET_KEY, ""),
                    timeout=5,
                )
                if cr.status_code == 200:
                    email = cr.json().get("email", "").strip().lower()
                    user  = _auth_get_user(email)
                    if user and email:
                        user["subscribed"] = False
                        _auth_save_user(user)
                        print(f"[Stripe] ✗ Unsubscribed: {email}")
            except Exception as e:
                print(f"[Stripe] Webhook unsubscribe error: {e}")

    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# CATALYST ATLAS — search credits (pay-as-you-go packs)
# Tesla is free. Each signed-in user gets 1 free search; after that each new company
# costs 1 credit. Re-opening the same company within 24 hours is free.
# Packs are one-off Stripe payments (no subscription). Stored in /data/auth.db.
# ══════════════════════════════════════════════════════════════════════════════
ATLAS_FREE_TICKERS  = {"TSLA"}
ATLAS_FREE_SEARCHES = int(os.environ.get("ATLAS_FREE_SEARCHES", "0"))  # free searches per new account (0 = none)
ATLAS_PACK_CREDITS  = int(os.environ.get("ATLAS_PACK_CREDITS", "10"))
ATLAS_PACK_PENCE    = int(os.environ.get("ATLAS_PACK_PENCE", "229"))    # £2.29
ATLAS_PACK_CENTS    = int(os.environ.get("ATLAS_PACK_CENTS", "299"))    # $2.99
ATLAS_UNLOCK_HOURS  = 24


def _atlas_db():
    conn = _auth_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS atlas_credits (
            email TEXT PRIMARY KEY, credits INTEGER DEFAULT 0,
            free_used INTEGER DEFAULT 0, updated_at TEXT);
        CREATE TABLE IF NOT EXISTS atlas_unlocks (
            email TEXT NOT NULL, ticker TEXT NOT NULL, expires_at TEXT NOT NULL,
            PRIMARY KEY (email, ticker));
        CREATE TABLE IF NOT EXISTS atlas_payments (
            session_id TEXT PRIMARY KEY, email TEXT, credits INTEGER, created_at TEXT);
    """)
    conn.commit()
    return conn


def _atlas_account(email: str) -> dict:
    conn = _atlas_db()
    row = conn.execute("SELECT credits, free_used FROM atlas_credits WHERE email=?", (email,)).fetchone()
    conn.close()
    credits = int(row["credits"]) if row else 0
    free_available = ATLAS_FREE_SEARCHES > 0 and not (row and row["free_used"])
    return {"email": email, "credits": credits, "free_available": free_available,
            "pack": {"credits": ATLAS_PACK_CREDITS, "gbp": ATLAS_PACK_PENCE / 100, "usd": ATLAS_PACK_CENTS / 100}}


def _atlas_charge_needed(email: str, ticker: str):
    """'unlocked' | 'free' | 'credit' | None (nothing left)."""
    conn = _atlas_db()
    now = datetime.now(timezone.utc).isoformat()
    u = conn.execute("SELECT expires_at FROM atlas_unlocks WHERE email=? AND ticker=?", (email, ticker)).fetchone()
    row = conn.execute("SELECT credits, free_used FROM atlas_credits WHERE email=?", (email,)).fetchone()
    conn.close()
    if u and u["expires_at"] > now:
        return "unlocked"
    if ATLAS_FREE_SEARCHES > 0 and (not row or not row["free_used"]):
        return "free"
    if row and int(row["credits"] or 0) > 0:
        return "credit"
    return None


def _atlas_apply_charge(email: str, ticker: str, charge: str):
    now = datetime.now(timezone.utc)
    conn = _atlas_db()
    try:
        conn.execute("INSERT OR IGNORE INTO atlas_credits (email, credits, free_used, updated_at) VALUES (?,0,0,?)",
                     (email, now.isoformat()))
        if charge == "free":
            conn.execute("UPDATE atlas_credits SET free_used=1, updated_at=? WHERE email=?", (now.isoformat(), email))
        elif charge == "credit":
            conn.execute("UPDATE atlas_credits SET credits=credits-1, updated_at=? WHERE email=? AND credits>0",
                         (now.isoformat(), email))
        if charge in ("free", "credit"):
            exp = (now + timedelta(hours=ATLAS_UNLOCK_HOURS)).isoformat()
            conn.execute("INSERT INTO atlas_unlocks (email, ticker, expires_at) VALUES (?,?,?) "
                         "ON CONFLICT(email, ticker) DO UPDATE SET expires_at=excluded.expires_at",
                         (email, ticker, exp))
        conn.commit()
        print(f"[catalyst-atlas] charge {charge} {email} {ticker}")
    finally:
        conn.close()


def _atlas_add_credits(session_id: str, email: str, credits: int):
    if not (session_id and email and credits > 0):
        return
    conn = _atlas_db()
    try:
        cur = conn.execute("INSERT OR IGNORE INTO atlas_payments (session_id, email, credits, created_at) VALUES (?,?,?,?)",
                           (session_id, email, credits, datetime.now(timezone.utc).isoformat()))
        if cur.rowcount:                      # first time we see this payment
            conn.execute("INSERT OR IGNORE INTO atlas_credits (email, credits, free_used, updated_at) VALUES (?,0,0,?)",
                         (email, datetime.now(timezone.utc).isoformat()))
            conn.execute("UPDATE atlas_credits SET credits=credits+?, updated_at=? WHERE email=?",
                         (credits, datetime.now(timezone.utc).isoformat(), email))
            print(f"[Stripe] ✓ Catalyst Atlas: +{credits} credits for {email}")
        conn.commit()
    finally:
        conn.close()


@app.get("/atlas/account")
def atlas_account(request: Request):
    user = _get_session_user(request)
    if not user:
        return {"signed_in": False, "pack": {"credits": ATLAS_PACK_CREDITS, "gbp": ATLAS_PACK_PENCE / 100,
                                             "usd": ATLAS_PACK_CENTS / 100}}
    return {"signed_in": True, **_atlas_account(user["email"])}


@app.post("/atlas/checkout")
async def atlas_checkout(request: Request):
    """One-off Stripe payment for a Catalyst Atlas search pack."""
    user = _get_session_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    if not STRIPE_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Payments are not set up yet.")
    body = await request.json()
    usd = (body.get("currency") or "gbp").lower() == "usd"
    tkr = "".join(ch for ch in str(body.get("ticker") or "").upper() if ch.isalnum() or ch in ".-^=")[:15]
    back = "https://www.fintiq.uk/catalyst-atlas.html" + (f"?ticker={tkr}" if tkr else "")
    r = requests.post("https://api.stripe.com/v1/checkout/sessions", auth=(STRIPE_SECRET_KEY, ""), timeout=10, data={
        "mode": "payment",
        "customer_email": user["email"],
        "line_items[0][price_data][currency]": "usd" if usd else "gbp",
        "line_items[0][price_data][unit_amount]": str(ATLAS_PACK_CENTS if usd else ATLAS_PACK_PENCE),
        "line_items[0][price_data][product_data][name]": f"Catalyst Atlas: {ATLAS_PACK_CREDITS} company searches",
        "line_items[0][quantity]": "1",
        "metadata[product]": "atlas_credits",
        "metadata[fintiq_email]": user["email"],
        "metadata[credits]": str(ATLAS_PACK_CREDITS),
        "success_url": back + ("&" if tkr else "?") + "paid=1",
        "cancel_url": back,
        # Explicit payment methods: disables Stripe Link, adds PayPal
        # Card covers Apple Pay / Google Pay automatically on supported devices.
        "payment_method_types[0]": "card",
        "payment_method_types[1]": "paypal",
    })
    if r.status_code not in (200, 201):
        print(f"[Stripe] Atlas checkout error {r.status_code}: {r.text[:300]}")
        raise HTTPException(status_code=500, detail="Could not start the payment. Please try again.")
    return {"checkout_url": r.json()["url"]}


# ══════════════════════════════════════════════════════════════════════════════
# PORTFOLIO BUILDER — endpoints
# ══════════════════════════════════════════════════════════════════════════════

_SESSIONS_DIR = "/data/sessions" if os.path.isdir("/data") else "/tmp/sessions"
os.makedirs(_SESSIONS_DIR, exist_ok=True)


def _get_current_prices_bulk(tickers: list[str]) -> dict[str, float | None]:
    """Fetch live prices for a list of tickers in parallel via yfinance."""
    def _fetch_one(t):
        try:
            info = yf.Ticker(t).fast_info
            return t, getattr(info, "last_price", None) or getattr(info, "regularMarketLastPrice", None)
        except Exception:
            return t, None

    results = {}
    with ThreadPoolExecutor(max_workers=min(len(tickers), 10)) as ex:
        futures = {ex.submit(_fetch_one, t): t for t in tickers}
        for f in futures:
            t, price = f.result()
            results[t] = price
    return results


# ── POST /portfolio/add ────────────────────────────────────────────────────────
@app.post("/portfolio/add")
async def portfolio_add(request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not user.get("subscribed"):
        raise HTTPException(status_code=403, detail="Subscription required")

    body = await request.json()
    ticker = (body.get("ticker") or "").strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="ticker required")

    now = datetime.now(timezone.utc).isoformat()
    conn = _auth_db()
    cur = conn.execute(
        """INSERT INTO portfolio
           (email, ticker, name, sector, industry, trade, target_price, stop_loss, dcf_value, shares, status, added_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            user["email"],
            ticker,
            body.get("name"),
            body.get("sector"),
            body.get("industry"),
            body.get("trade", "long"),
            body.get("target_price"),
            body.get("stop_loss"),
            body.get("dcf_value"),
            body.get("shares", 0),
            "watching",
            now,
            now,
        ),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return {"ok": True, "id": new_id}


# ── GET /portfolio ─────────────────────────────────────────────────────────────
@app.get("/portfolio")
async def portfolio_get(request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not user.get("subscribed"):
        raise HTTPException(status_code=403, detail="Subscription required")

    conn = _auth_db()
    rows = conn.execute(
        "SELECT * FROM portfolio WHERE email=? ORDER BY added_at DESC",
        (user["email"],),
    ).fetchall()
    conn.close()

    items = [dict(r) for r in rows]
    if not items:
        return {"items": []}

    # Only fetch live prices for watching + open items (not needed for closed)
    live_needed = [i["ticker"] for i in items if (i.get("status") or "watching") != "closed"]
    prices = _get_current_prices_bulk(list(set(live_needed))) if live_needed else {}

    result = []
    for it in items:
        status = it.get("status") or "watching"
        cp = prices.get(it["ticker"]) if status != "closed" else None
        dcf = it.get("dcf_value")
        ep  = it.get("entry_price")   # actual execution price
        xp  = it.get("exit_price")    # exit price
        sh  = it.get("shares") or 0

        # --- P&L logic per lifecycle stage ---
        if status == "watching":
            # No trade placed yet — show distance to target entry
            tp = it.get("target_price")
            vs_target_pct = ((cp - tp) / tp * 100) if (cp and tp) else None
            inv = cur_val = pnl_money = pnl_pct = pnl_vs_dcf = None

        elif status == "open":
            # Unrealised P&L based on actual entry price
            inv      = sh * ep if ep else None
            cur_val  = sh * cp if (cp and sh) else None
            pnl_money= (cur_val - inv) if (cur_val is not None and inv is not None) else None
            pnl_pct  = (pnl_money / inv * 100) if (pnl_money is not None and inv) else None
            pnl_vs_dcf = ((cp - dcf) / dcf * 100) if (cp and dcf) else None
            vs_target_pct = None

        else:  # closed
            # Realised P&L locked — based on actual entry vs exit
            inv       = sh * ep if ep else None
            cur_val   = sh * xp if xp else None
            pnl_money = (cur_val - inv) if (cur_val is not None and inv is not None) else None
            pnl_pct   = (pnl_money / inv * 100) if (pnl_money is not None and inv) else None
            # P&L vs DCF at time of exit
            pnl_vs_dcf = ((xp - dcf) / dcf * 100) if (xp and dcf) else None
            vs_target_pct = None
            # Calculate holding days
            try:
                from datetime import date
                ed = date.fromisoformat(it["entry_date"][:10]) if it.get("entry_date") else None
                xd = date.fromisoformat(it["exit_date"][:10]) if it.get("exit_date") else None
                holding_days = (xd - ed).days if (ed and xd) else None
            except Exception:
                holding_days = None
            it["holding_days"] = holding_days

        session_file = os.path.join(_SESSIONS_DIR, f"{it['id']}.html")
        has_session = os.path.isfile(session_file)

        result.append({
            **it,
            "status": status,
            "current_price": round(cp, 4) if cp is not None else None,
            "investment_value": round(inv, 2) if inv is not None else None,
            "current_value": round(cur_val, 2) if cur_val is not None else None,
            "pnl_money": round(pnl_money, 2) if pnl_money is not None else None,
            "pnl_pct": round(pnl_pct, 2) if pnl_pct is not None else None,
            "pnl_vs_dcf_pct": round(pnl_vs_dcf, 2) if pnl_vs_dcf is not None else None,
            "vs_target_pct": round(vs_target_pct, 2) if vs_target_pct is not None else None,
            "has_session": has_session,
        })
    return {"items": result}


# ── DELETE /portfolio/{item_id} ────────────────────────────────────────────────
@app.delete("/portfolio/{item_id}")
async def portfolio_delete(item_id: int, request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    conn = _auth_db()
    row = conn.execute("SELECT email FROM portfolio WHERE id=?", (item_id,)).fetchone()
    if not row or row["email"] != user["email"]:
        conn.close()
        raise HTTPException(status_code=404, detail="Not found")

    conn.execute("DELETE FROM portfolio WHERE id=?", (item_id,))
    conn.commit()
    conn.close()

    # Remove session file if present
    session_file = os.path.join(_SESSIONS_DIR, f"{item_id}.html")
    try:
        if os.path.isfile(session_file):
            os.remove(session_file)
    except Exception:
        pass

    return {"ok": True}


# ── PATCH /portfolio/{item_id} ─────────────────────────────────────────────────
@app.patch("/portfolio/{item_id}")
async def portfolio_update(item_id: int, request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    conn = _auth_db()
    row = conn.execute("SELECT email FROM portfolio WHERE id=?", (item_id,)).fetchone()
    if not row or row["email"] != user["email"]:
        conn.close()
        raise HTTPException(status_code=404, detail="Not found")

    body = await request.json()
    allowed = {"target_price", "stop_loss", "shares", "trade", "name", "sector", "industry", "dcf_value"}
    updates = {k: v for k, v in body.items() if k in allowed}
    if not updates:
        conn.close()
        return {"ok": True}

    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    set_clause = ", ".join(f"{k}=?" for k in updates)
    values = list(updates.values()) + [item_id]
    conn.execute(f"UPDATE portfolio SET {set_clause} WHERE id=?", values)
    conn.commit()
    conn.close()
    return {"ok": True}


# ── GET /portfolio/session/{item_id} ──────────────────────────────────────────
@app.get("/portfolio/session/{item_id}")
async def portfolio_session_get(item_id: int, request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    conn = _auth_db()
    row = conn.execute("SELECT email FROM portfolio WHERE id=?", (item_id,)).fetchone()
    conn.close()
    if not row or row["email"] != user["email"]:
        raise HTTPException(status_code=404, detail="Not found")

    session_file = os.path.join(_SESSIONS_DIR, f"{item_id}.html")
    if not os.path.isfile(session_file):
        raise HTTPException(status_code=404, detail="No session saved")

    from fastapi.responses import HTMLResponse
    with open(session_file, "r", encoding="utf-8") as f:
        html = f.read()
    return HTMLResponse(content=html)


# ── POST /portfolio/session/{item_id} ─────────────────────────────────────────
@app.post("/portfolio/session/{item_id}")
async def portfolio_session_save(item_id: int, request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not user.get("subscribed"):
        raise HTTPException(status_code=403, detail="Subscription required")

    conn = _auth_db()
    row = conn.execute("SELECT email FROM portfolio WHERE id=?", (item_id,)).fetchone()
    conn.close()
    if not row or row["email"] != user["email"]:
        raise HTTPException(status_code=404, detail="Not found")

    body = await request.json()
    html_content = body.get("html", "")
    if not html_content:
        raise HTTPException(status_code=400, detail="html required")

    session_file = os.path.join(_SESSIONS_DIR, f"{item_id}.html")
    with open(session_file, "w", encoding="utf-8") as f:
        f.write(html_content)

    # Update updated_at on portfolio row
    conn = _auth_db()
    conn.execute("UPDATE portfolio SET updated_at=? WHERE id=?",
                 (datetime.now(timezone.utc).isoformat(), item_id))
    conn.commit()
    conn.close()
    return {"ok": True}


# ── POST /portfolio/{item_id}/buy — Watch → Open ───────────────────────────────
@app.post("/portfolio/{item_id}/buy")
async def portfolio_mark_bought(item_id: int, request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    conn = _auth_db()
    row = conn.execute("SELECT email, status FROM portfolio WHERE id=?", (item_id,)).fetchone()
    if not row or row["email"] != user["email"]:
        conn.close()
        raise HTTPException(status_code=404, detail="Not found")
    if row["status"] == "closed":
        conn.close()
        raise HTTPException(status_code=400, detail="Trade is already closed")

    body = await request.json()
    entry_price = body.get("entry_price")
    entry_date  = body.get("entry_date") or datetime.now(timezone.utc).date().isoformat()
    shares      = body.get("shares", 0)

    if not entry_price:
        conn.close()
        raise HTTPException(status_code=400, detail="entry_price required")

    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE portfolio SET status='open', entry_price=?, entry_date=?, shares=?, updated_at=? WHERE id=?",
        (entry_price, entry_date, shares, now, item_id),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


# ── POST /portfolio/{item_id}/sell — Open → Closed ────────────────────────────
@app.post("/portfolio/{item_id}/sell")
async def portfolio_mark_sold(item_id: int, request: Request):
    token = (request.headers.get("Authorization") or "").replace("Bearer ", "").strip()
    user = _auth_get_session_user(token)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    conn = _auth_db()
    row = conn.execute("SELECT email, status FROM portfolio WHERE id=?", (item_id,)).fetchone()
    if not row or row["email"] != user["email"]:
        conn.close()
        raise HTTPException(status_code=404, detail="Not found")
    if row["status"] != "open":
        conn.close()
        raise HTTPException(status_code=400, detail="Trade must be open before closing")

    body = await request.json()
    exit_price = body.get("exit_price")
    exit_date  = body.get("exit_date") or datetime.now(timezone.utc).date().isoformat()

    if not exit_price:
        conn.close()
        raise HTTPException(status_code=400, detail="exit_price required")

    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE portfolio SET status='closed', exit_price=?, exit_date=?, updated_at=? WHERE id=?",
        (exit_price, exit_date, now, item_id),
    )
    conn.commit()
    conn.close()
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# FINTIQ SCOUT — AI Stock Scanner
# Universe: S&P 500 + NASDAQ 100 + DJ30 + FTSE 100 + Euro Stoxx 50 + ADRs
# Refresh: Daily news  ·  Weekly fundamentals  ·  Monthly AI tagging
# ══════════════════════════════════════════════════════════════════════════════
import re as _re_scout
import sqlite3 as _sqlite3

# ── Scout DB ──────────────────────────────────────────────────────────────────
_SCOUT_DB_PATH = "/data/scout.db" if os.path.isdir("/data") else "/tmp/scout.db"


def _scout_db():
    conn = _sqlite3.connect(_SCOUT_DB_PATH, timeout=30)
    conn.row_factory = _sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _init_scout_db():
    conn = _scout_db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS scout_universe (
        ticker TEXT PRIMARY KEY,
        company TEXT,
        sector TEXT,
        industry TEXT,
        exchange TEXT,
        market TEXT,
        country TEXT,
        currency TEXT,
        index_member TEXT,
        active INTEGER DEFAULT 1,
        added_at TEXT
    );
    CREATE TABLE IF NOT EXISTS scout_fundamentals (
        ticker TEXT PRIMARY KEY,
        company TEXT,
        sector TEXT,
        industry TEXT,
        market TEXT,
        country TEXT,
        currency TEXT,
        pe REAL, pb REAL, ps REAL, ev_ebitda REAL,
        revenue_growth REAL, earnings_growth REAL,
        gross_margin REAL, operating_margin REAL, net_margin REAL,
        roe REAL, roic REAL,
        debt_equity REAL, current_ratio REAL,
        dividend_yield REAL, payout_ratio REAL,
        market_cap_usd REAL, beta REAL, return_52w REAL,
        analyst_rec TEXT, analyst_target_upside REAL,
        updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS scout_profiles (
        ticker TEXT PRIMARY KEY,
        company TEXT,
        description TEXT,
        ai_score INTEGER DEFAULT 0,
        defence_score INTEGER DEFAULT 0,
        energy_score INTEGER DEFAULT 0,
        healthcare_score INTEGER DEFAULT 0,
        fintech_score INTEGER DEFAULT 0,
        ev_renewable_score INTEGER DEFAULT 0,
        cybersecurity_score INTEGER DEFAULT 0,
        us_revenue_pct INTEGER DEFAULT 50,
        china_revenue_pct INTEGER DEFAULT 0,
        china_supply_chain_score INTEGER DEFAULT 0,
        dollar_sensitivity INTEGER DEFAULT 0,
        keywords TEXT,
        primary_customers TEXT,
        tagged_at TEXT
    );
    CREATE TABLE IF NOT EXISTS scout_news (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT,
        headline TEXT,
        url TEXT,
        published_at TEXT,
        keywords TEXT,
        fetched_at TEXT,
        UNIQUE(ticker, headline)
    );
    """)
    conn.commit()
    conn.close()


# ── Universe data ─────────────────────────────────────────────────────────────
_SCOUT_ADR = [
    ("ASML", "ASML Holding", "Technology", "Semiconductors", "NASDAQ", "eu", "Netherlands", "USD"),
    ("TSM", "Taiwan Semiconductor", "Technology", "Semiconductors", "NYSE", "global", "Taiwan", "USD"),
    ("SAP", "SAP SE", "Technology", "Software", "NYSE", "eu", "Germany", "USD"),
    ("NVO", "Novo Nordisk", "Healthcare", "Pharmaceuticals", "NYSE", "eu", "Denmark", "USD"),
    ("AZN", "AstraZeneca", "Healthcare", "Pharmaceuticals", "NASDAQ", "global", "UK", "USD"),
    ("NVS", "Novartis AG", "Healthcare", "Pharmaceuticals", "NYSE", "eu", "Switzerland", "USD"),
    ("SNY", "Sanofi", "Healthcare", "Pharmaceuticals", "NASDAQ", "eu", "France", "USD"),
    ("UL", "Unilever", "Consumer Staples", "Household Products", "NYSE", "global", "UK", "USD"),
    ("DEO", "Diageo", "Consumer Staples", "Beverages", "NYSE", "global", "UK", "USD"),
    ("BTI", "British American Tobacco", "Consumer Staples", "Tobacco", "NYSE", "global", "UK", "USD"),
    ("BP", "BP p.l.c.", "Energy", "Oil & Gas", "NYSE", "global", "UK", "USD"),
    ("SHEL", "Shell plc", "Energy", "Oil & Gas", "NYSE", "global", "UK", "USD"),
    ("TTE", "TotalEnergies", "Energy", "Oil & Gas", "NYSE", "eu", "France", "USD"),
    ("RIO", "Rio Tinto", "Materials", "Mining", "NYSE", "global", "Australia/UK", "USD"),
    ("BHP", "BHP Group", "Materials", "Mining", "NYSE", "global", "Australia", "USD"),
    ("VALE", "Vale S.A.", "Materials", "Mining", "NYSE", "global", "Brazil", "USD"),
    ("HSBC", "HSBC Holdings", "Financials", "Banks", "NYSE", "global", "UK", "USD"),
    ("SAN", "Banco Santander", "Financials", "Banks", "NYSE", "eu", "Spain", "USD"),
    ("ING", "ING Groep", "Financials", "Banks", "NYSE", "eu", "Netherlands", "USD"),
    ("SMFG", "Sumitomo Mitsui Financial", "Financials", "Banks", "NYSE", "global", "Japan", "USD"),
    ("MUFG", "Mitsubishi UFJ Financial", "Financials", "Banks", "NYSE", "global", "Japan", "USD"),
    ("BABA", "Alibaba Group", "Consumer Disc.", "Internet Retail", "NYSE", "global", "China", "USD"),
    ("JD", "JD.com", "Consumer Disc.", "Internet Retail", "NASDAQ", "global", "China", "USD"),
    ("TM", "Toyota Motor", "Consumer Disc.", "Auto Manufacturers", "NYSE", "global", "Japan", "USD"),
    ("HMC", "Honda Motor", "Consumer Disc.", "Auto Manufacturers", "NYSE", "global", "Japan", "USD"),
    ("SONY", "Sony Group", "Consumer Disc.", "Consumer Electronics", "NYSE", "global", "Japan", "USD"),
    ("LVMUY", "LVMH", "Consumer Disc.", "Luxury Goods", "OTC", "eu", "France", "USD"),
    ("MC", "LVMH (Paris)", "Consumer Disc.", "Luxury Goods", "PA", "eu", "France", "EUR"),
    ("SIEGY", "Siemens AG", "Industrials", "Industrial Machinery", "OTC", "eu", "Germany", "USD"),
    ("RHHBY", "Roche Holding", "Healthcare", "Pharmaceuticals", "OTC", "eu", "Switzerland", "USD"),
]

_SCOUT_STOXX50 = [
    ("ABI.BR","AB InBev","Consumer Staples","Belgium","EUR"),
    ("ADYEN.AS","Adyen","Technology","Netherlands","EUR"),
    ("AI.PA","Air Liquide","Materials","France","EUR"),
    ("AIR.PA","Airbus","Industrials","France","EUR"),
    ("ALV.DE","Allianz","Financials","Germany","EUR"),
    ("ASML.AS","ASML Holding","Technology","Netherlands","EUR"),
    ("BAS.DE","BASF","Materials","Germany","EUR"),
    ("BAYN.DE","Bayer","Healthcare","Germany","EUR"),
    ("BBVA.MC","BBVA","Financials","Spain","EUR"),
    ("BMW.DE","BMW","Consumer Disc.","Germany","EUR"),
    ("BNP.PA","BNP Paribas","Financials","France","EUR"),
    ("DBK.DE","Deutsche Bank","Financials","Germany","EUR"),
    ("DTE.DE","Deutsche Telekom","Communications","Germany","EUR"),
    ("ENEL.MI","Enel","Utilities","Italy","EUR"),
    ("ENI.MI","Eni","Energy","Italy","EUR"),
    ("EL.PA","EssilorLuxottica","Healthcare","France","EUR"),
    ("IBE.MC","Iberdrola","Utilities","Spain","EUR"),
    ("IFX.DE","Infineon Technologies","Technology","Germany","EUR"),
    ("ITX.MC","Inditex","Consumer Disc.","Spain","EUR"),
    ("KER.PA","Kering","Consumer Disc.","France","EUR"),
    ("LIN.DE","Linde","Materials","Germany","EUR"),
    ("MC.PA","LVMH","Consumer Disc.","France","EUR"),
    ("MBG.DE","Mercedes-Benz","Consumer Disc.","Germany","EUR"),
    ("MUV2.DE","Munich Re","Financials","Germany","EUR"),
    ("NOKIA.HE","Nokia","Technology","Finland","EUR"),
    ("OR.PA","L'Oreal","Consumer Staples","France","EUR"),
    ("ORA.PA","Orange","Communications","France","EUR"),
    ("PHIA.AS","Philips","Healthcare","Netherlands","EUR"),
    ("PRX.AS","Prosus","Technology","Netherlands","EUR"),
    ("RMS.PA","Hermes","Consumer Disc.","France","EUR"),
    ("RWE.DE","RWE","Utilities","Germany","EUR"),
    ("SAN.MC","Banco Santander","Financials","Spain","EUR"),
    ("SAP.DE","SAP","Technology","Germany","EUR"),
    ("SGO.PA","Saint-Gobain","Materials","France","EUR"),
    ("SIE.DE","Siemens","Industrials","Germany","EUR"),
    ("SU.PA","Schneider Electric","Industrials","France","EUR"),
    ("TTE.PA","TotalEnergies","Energy","France","EUR"),
    ("UMG.AS","Universal Music Group","Communications","Netherlands","EUR"),
    ("VOW3.DE","Volkswagen","Consumer Disc.","Germany","EUR"),
    ("WKL.AS","Wolters Kluwer","Technology","Netherlands","EUR"),
]

_SCOUT_DJ30 = [
    "AAPL","AMGN","AXP","BA","CAT","CRM","CSCO","CVX","DIS","DOW",
    "GS","HD","HON","IBM","JNJ","JPM","KO","MCD","MMM","MRK",
    "MSFT","NKE","PG","TRV","UNH","V","VZ","WBA","WMT","INTC"
]


_WIKI_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml",
}


def _wiki_tables(url: str):
    """Fetch a Wikipedia page with a browser User-Agent and parse all tables."""
    try:
        resp = requests.get(url, headers=_WIKI_HEADERS, timeout=20)
        resp.raise_for_status()
        return pd.read_html(resp.text, header=0, flavor="lxml")
    except Exception as e:
        print(f"[SCOUT] Wikipedia fetch failed {url}: {e}", flush=True)
        return []


# S&P 500 tickers hardcoded — company/sector filled by yfinance weekly refresh
_SP500_TICKERS = [
    "MMM","AOS","ABT","ABBV","ACN","ADBE","ADM","ADP","ADSK","AES","AFL","A",
    "APD","AKAM","ALK","ALB","ARE","ALGN","ALLE","LNT","ALL","GOOGL","GOOG",
    "MO","AMZN","AMCR","AMD","AEE","AAL","AEP","AXP","AIG","AMT","AWK","AMP",
    "AME","AMGN","APH","ADI","ANSS","AON","APA","AAPL","AMAT","APTV","ACGL",
    "ANET","AJG","AIZ","T","ATO","AZO","AVB","AVY","AXON","BKR","BALL","BAC",
    "BBWI","BAX","BDX","BRK-B","BBY","BIO","TECH","BIIB","BLK","BX","BA",
    "BMY","AVGO","BR","BRO","BF-B","BLDR","BG","CHRW","CDNS","CZR","CPT",
    "CPB","COF","CAH","KMX","CCL","CARR","CAT","CBOE","CBRE","CDW","CE",
    "COR","CNC","CDAY","CF","CRL","SCHW","CHTR","CVX","CMG","CB","CHD","CI",
    "CINF","CTAS","CSCO","C","CFG","CLX","CME","CMS","KO","CTSH","CL",
    "CMCSA","CMA","CAG","COP","ED","STZ","CEG","COO","CPRT","GLW","CPAY",
    "CTVA","CSGP","COST","CTRA","CCI","CSX","CMI","CVS","DHI","DHR","DRI",
    "DVA","DE","DAL","XRAY","DVN","DXCM","FANG","DLR","DFS","DG","DLTR",
    "D","DPZ","DOV","DOW","DTE","DUK","DD","EMN","ETN","EBAY","ECL","EIX",
    "EW","EA","ELV","LLY","EMR","ENPH","ETR","EOG","EPAM","EFX","EQIX",
    "EQR","EQT","ESS","EL","ETSY","EG","EVRG","ES","EXC","EXPE","EXPD",
    "EXR","XOM","FFIV","FDS","FICO","FAST","FRT","FDX","FIS","FITB","FSLR",
    "FE","FI","FLT","FMC","F","FTNT","FTV","FOXA","FOX","BEN","FCX","GRMN",
    "IT","GEHC","GEN","GNRC","GD","GE","GIS","GM","GPC","GILD","GS","HAL",
    "HIG","HAS","HCA","DOC","HSIC","HSY","HES","HPE","HLT","HOLX","HD",
    "HON","HRL","HST","HWM","HPQ","HUBB","HUM","HBAN","HII","IBM","IEX",
    "IDXX","ITW","ILMN","INCY","IR","PODD","INTC","ICE","IFF","IP","IPG",
    "INTU","ISRG","IVZ","INVH","IQV","IRM","JBHT","JBL","JKHY","J","JNJ",
    "JCI","JPM","JNPR","K","KVUE","KDP","KEY","KEYS","KMB","KIM","KMI",
    "KLAC","KHC","KR","LHX","LH","LRCX","LW","LVS","LDOS","LEN","LIN",
    "LYV","LKQ","LMT","L","LOW","LYB","MTB","MRO","MPC","MKTX","MAR",
    "MMC","MLM","MAS","MA","MTCH","MKC","MCD","MCK","MDT","MRK","META",
    "MET","MTD","MGM","MCHP","MU","MSFT","MAA","MRNA","MHK","MOH","TAP",
    "MDLZ","MPWR","MNST","MCO","MS","MOS","MSI","MSCI","NDAQ","NTAP",
    "NFLX","NWL","NEM","NWSA","NWS","NEE","NKE","NI","NDSN","NSC","NTRS",
    "NOC","NCLH","NRG","NUE","NVDA","NVR","NXPI","ORLY","OXY","ODFL","OMC",
    "ON","OKE","ORCL","OTIS","PCAR","PKG","PANW","PH","PAYX","PAYC","PYPL",
    "PNR","PEP","PFE","PCG","PM","PSX","PNW","PNC","POOL","PPG","PPL",
    "PFG","PG","PGR","PLD","PRU","PEG","PTC","PSA","PHM","QRVO","PWR",
    "QCOM","DGX","RL","RJF","RTX","O","REG","REGN","RF","RSG","RMD","RVTY",
    "ROK","ROL","ROP","ROST","RCL","SPGI","CRM","SBAC","SLB","STX","SRE",
    "NOW","SHW","SPG","SWKS","SJM","SNA","SOLV","SO","LUV","SWK","SBUX",
    "STT","STLD","STE","SYK","SMCI","SYF","SNPS","SYY","TMUS","TROW",
    "TTWO","TPR","TRGP","TGT","TEL","TDY","TFX","TER","TSLA","TXN","TXT",
    "TMO","TJX","TSCO","TT","TDG","TRV","TRMB","TFC","TYL","TSN","USB",
    "UBER","UDR","ULTA","UNP","UAL","UPS","URI","UNH","UHS","VLO","VTR",
    "VLTO","VRSN","VRSK","VZ","VRTX","VTRS","VICI","V","VST","VMC","WRB",
    "GWW","WAB","WBA","WMT","DIS","WBD","WM","WAT","WEC","WFC","WELL",
    "WST","WDC","WY","WHR","WMB","WTW","WYNN","XEL","XYL","YUM","ZBRA",
    "ZBH","ZTS",
]


def _fetch_sp500_universe():
    """Fetch S&P 500 from GitHub CSV (no Cloudflare). Tries master then main branch.
    Falls back silently to hardcoded list — zero manual intervention required."""
    _urls = [
        "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/master/data/constituents.csv",
        "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv",
    ]
    for _url in _urls:
        try:
            import io as _io2
            _resp = requests.get(_url, timeout=20,
                                 headers={"User-Agent": "Mozilla/5.0 (compatible)"})
            _resp.raise_for_status()
            _df = pd.read_csv(_io2.StringIO(_resp.text))
            # Column names may be any case
            _sym = next((c for c in _df.columns if c.lower() == "symbol"), None)
            _nam = next((c for c in _df.columns if c.lower() == "name"), None)
            _sec = next((c for c in _df.columns if c.lower() == "sector"), None)
            if _sym is None:
                continue
            _result = []
            for _, _row in _df.iterrows():
                _t = str(_row.get(_sym, "") or "").strip().replace(".", "-")
                _c = str(_row.get(_nam, "") or "").strip() if _nam else ""
                _s = str(_row.get(_sec, "") or "").strip() if _sec else ""
                if _t and _t.lower() != "nan":
                    _result.append({"ticker": _t, "company": _c,
                                    "sector": _s, "industry": "",
                                    "exchange": "NYSE/NASDAQ", "market": "us",
                                    "country": "United States", "currency": "USD",
                                    "index_member": "sp500"})
            if _result:
                print(f"[SCOUT] S&P 500: {len(_result)} tickers from GitHub", flush=True)
                return _result
        except Exception as _e:
            print(f"[SCOUT] S&P 500 GitHub fetch failed ({_url}): {_e}", flush=True)
    # Silent fallback — hardcoded list, no user action needed
    print(f"[SCOUT] S&P 500: {len(_SP500_TICKERS)} tickers (hardcoded fallback)", flush=True)
    return [{"ticker": _t, "company": "", "sector": "", "industry": "",
             "exchange": "NYSE/NASDAQ", "market": "us",
             "country": "United States", "currency": "USD",
             "index_member": "sp500"} for _t in _SP500_TICKERS]


# NASDAQ 100 hardcoded — updated periodically, changes ~4x/year
_NASDAQ100_TICKERS = [
    ("AAPL","Apple","Technology"),("MSFT","Microsoft","Technology"),
    ("NVDA","NVIDIA","Technology"),("AMZN","Amazon","Consumer Disc."),
    ("META","Meta Platforms","Communications"),("GOOG","Alphabet C","Communications"),
    ("GOOGL","Alphabet A","Communications"),("TSLA","Tesla","Consumer Disc."),
    ("AVGO","Broadcom","Technology"),("COST","Costco","Consumer Staples"),
    ("NFLX","Netflix","Communications"),("ASML","ASML Holding","Technology"),
    ("AMD","Advanced Micro Devices","Technology"),("QCOM","Qualcomm","Technology"),
    ("INTU","Intuit","Technology"),("CSCO","Cisco","Technology"),
    ("AMGN","Amgen","Healthcare"),("TMUS","T-Mobile","Communications"),
    ("TXN","Texas Instruments","Technology"),("ISRG","Intuitive Surgical","Healthcare"),
    ("BKNG","Booking Holdings","Consumer Disc."),("CMCSA","Comcast","Communications"),
    ("PEP","PepsiCo","Consumer Staples"),("AMAT","Applied Materials","Technology"),
    ("PANW","Palo Alto Networks","Technology"),("ADI","Analog Devices","Technology"),
    ("MU","Micron Technology","Technology"),("LRCX","Lam Research","Technology"),
    ("REGN","Regeneron","Healthcare"),("VRTX","Vertex Pharma","Healthcare"),
    ("KLAC","KLA Corp","Technology"),("CDNS","Cadence Design","Technology"),
    ("SNPS","Synopsys","Technology"),("CRWD","CrowdStrike","Technology"),
    ("MCHP","Microchip Technology","Technology"),("ADP","Automatic Data Processing","Technology"),
    ("ADBE","Adobe","Technology"),("FTNT","Fortinet","Technology"),
    ("ABNB","Airbnb","Consumer Disc."),("MELI","MercadoLibre","Consumer Disc."),
    ("KDP","Keurig Dr Pepper","Consumer Staples"),("MDLZ","Mondelez","Consumer Staples"),
    ("PAYX","Paychex","Technology"),("CSGP","CoStar Group","Real Estate"),
    ("CHTR","Charter Communications","Communications"),("ROP","Roper Technologies","Industrials"),
    ("FAST","Fastenal","Industrials"),("DXCM","DexCom","Healthcare"),
    ("MNST","Monster Beverage","Consumer Staples"),("GILD","Gilead Sciences","Healthcare"),
    ("EA","Electronic Arts","Communications"),("IDXX","IDEXX Laboratories","Healthcare"),
    ("CTAS","Cintas","Industrials"),("ORLY","O'Reilly Auto","Consumer Disc."),
    ("CEG","Constellation Energy","Utilities"),("PCAR","PACCAR","Industrials"),
    ("XEL","Xcel Energy","Utilities"),("CPRT","Copart","Industrials"),
    ("DDOG","Datadog","Technology"),("GEHC","GE HealthCare","Healthcare"),
    ("KHC","Kraft Heinz","Consumer Staples"),("TEAM","Atlassian","Technology"),
    ("EXC","Exelon","Utilities"),("DASH","DoorDash","Consumer Disc."),
    ("ZS","Zscaler","Technology"),("WDAY","Workday","Technology"),
    ("HON","Honeywell","Industrials"),("ILMN","Illumina","Healthcare"),
    ("MRNA","Moderna","Healthcare"),("ON","ON Semiconductor","Technology"),
    ("NXPI","NXP Semiconductors","Technology"),("MDB","MongoDB","Technology"),
    ("BIIB","Biogen","Healthcare"),("BKR","Baker Hughes","Energy"),
    ("GFS","GlobalFoundries","Technology"),("ANSS","Ansys","Technology"),
    ("TTD","Trade Desk","Technology"),("AXON","Axon Enterprise","Industrials"),
    ("CDW","CDW Corp","Technology"),("ROST","Ross Stores","Consumer Disc."),
    ("ODFL","Old Dominion Freight","Industrials"),("APP","Applovin","Technology"),
    ("CSX","CSX Corp","Industrials"),("LULU","Lululemon","Consumer Disc."),
    ("CCEP","Coca-Cola Europacific","Consumer Staples"),("MAR","Marriott","Consumer Disc."),
    ("PYPL","PayPal","Financials"),("SBUX","Starbucks","Consumer Disc."),
    ("TTWO","Take-Two Interactive","Communications"),("PDD","PDD Holdings","Consumer Disc."),
    ("SMCI","Super Micro Computer","Technology"),("FANG","Diamondback Energy","Energy"),
    ("WBD","Warner Bros Discovery","Communications"),("AZN","AstraZeneca","Healthcare"),
    ("INTC","Intel","Technology"),("VRSK","Verisk Analytics","Industrials"),
]

# FTSE 100 hardcoded with .L suffix for yfinance
_FTSE100_TICKERS = [
    ("AAF.L","Airtel Africa","Communications"),("AAL.L","Anglo American","Materials"),
    ("ABF.L","Associated British Foods","Consumer Staples"),("ADM.L","Admiral Group","Financials"),
    ("AHT.L","Ashtead Group","Industrials"),("AML.L","Aston Martin","Consumer Disc."),
    ("ANTO.L","Antofagasta","Materials"),("AUTO.L","Auto Trader","Communications"),
    ("AV.L","Aviva","Financials"),("AZN.L","AstraZeneca","Healthcare"),
    ("BA.L","BAE Systems","Industrials"),("BARC.L","Barclays","Financials"),
    ("BATS.L","British American Tobacco","Consumer Staples"),("BEZ.L","Beazley","Financials"),
    ("BKG.L","Berkeley Group","Real Estate"),("BNZL.L","Bunzl","Industrials"),
    ("BP.L","BP","Energy"),("BRBY.L","Burberry","Consumer Disc."),
    ("BT-A.L","BT Group","Communications"),("CCH.L","Coca-Cola HBC","Consumer Staples"),
    ("CNA.L","Centrica","Utilities"),("CPG.L","Compass Group","Consumer Disc."),
    ("CRH.L","CRH","Materials"),("DCC.L","DCC","Industrials"),
    ("DGE.L","Diageo","Consumer Staples"),("DPLM.L","Diploma","Industrials"),
    ("EZJ.L","easyJet","Consumer Disc."),("FERG.L","Ferguson","Industrials"),
    ("FLTR.L","Flutter Entertainment","Consumer Disc."),("FRES.L","Fresnillo","Materials"),
    ("GLEN.L","Glencore","Materials"),("GSK.L","GSK","Healthcare"),
    ("HIK.L","Hikma Pharmaceuticals","Healthcare"),("HLN.L","Haleon","Healthcare"),
    ("HMSO.L","Hammerson","Real Estate"),("HSBA.L","HSBC Holdings","Financials"),
    ("HWDN.L","Howden Joinery","Industrials"),("IAG.L","IAG","Industrials"),
    ("IHG.L","InterContinental Hotels","Consumer Disc."),("IMB.L","Imperial Brands","Consumer Staples"),
    ("INF.L","Informa","Communications"),("ITRK.L","Intertek","Industrials"),
    ("JD.L","JD Sports","Consumer Disc."),("JMAT.L","Johnson Matthey","Materials"),
    ("KGF.L","Kingfisher","Consumer Disc."),("LAND.L","Land Securities","Real Estate"),
    ("LGEN.L","Legal & General","Financials"),("LLOY.L","Lloyds Banking","Financials"),
    ("LSEG.L","London Stock Exchange Group","Financials"),("MKS.L","Marks & Spencer","Consumer Disc."),
    ("MNDI.L","Mondi","Materials"),("MNG.L","M&G","Financials"),
    ("MRO.L","Melrose Industries","Industrials"),("MTO.L","Mitie Group","Industrials"),
    ("NG.L","National Grid","Utilities"),("NWG.L","NatWest Group","Financials"),
    ("NXT.L","Next","Consumer Disc."),("OCDO.L","Ocado Group","Consumer Staples"),
    ("PHNX.L","Phoenix Group","Financials"),("PRU.L","Prudential","Financials"),
    ("PSH.L","Pershing Square","Financials"),("PSN.L","Persimmon","Real Estate"),
    ("PSON.L","Pearson","Communications"),("REL.L","RELX","Industrials"),
    ("RIO.L","Rio Tinto","Materials"),("RKT.L","Reckitt","Consumer Staples"),
    ("RMV.L","Rightmove","Communications"),("RR.L","Rolls-Royce","Industrials"),
    ("RS1.L","RS Group","Industrials"),("SBRY.L","Sainsbury's","Consumer Staples"),
    ("SDR.L","Schroders","Financials"),("SGE.L","Sage Group","Technology"),
    ("SGRO.L","Segro","Real Estate"),("SHEL.L","Shell","Energy"),
    ("SMDS.L","DS Smith","Materials"),("SMIN.L","Smiths Group","Industrials"),
    ("SMT.L","Scottish Mortgage","Financials"),("SN.L","Smith & Nephew","Healthcare"),
    ("SPX.L","Spirax Group","Industrials"),("STAN.L","Standard Chartered","Financials"),
    ("SVT.L","Severn Trent","Utilities"),("TSCO.L","Tesco","Consumer Staples"),
    ("ULVR.L","Unilever","Consumer Staples"),("VODA.L","Vodafone","Communications"),
    ("WPP.L","WPP","Communications"),("WTB.L","Whitbread","Consumer Disc."),
]


def _fetch_nasdaq100_universe():
    result = []
    for ticker, company, sector in _NASDAQ100_TICKERS:
        result.append({"ticker": ticker, "company": company,
                        "sector": sector, "industry": "",
                        "exchange": "NASDAQ", "market": "us",
                        "country": "United States", "currency": "USD",
                        "index_member": "nasdaq100"})
    print(f"[SCOUT] NASDAQ 100: {len(result)} tickers (hardcoded)", flush=True)
    return result


def _fetch_ftse100_universe():
    result = []
    for ticker, company, sector in _FTSE100_TICKERS:
        result.append({"ticker": ticker, "company": company,
                        "sector": sector, "industry": "",
                        "exchange": "LSE", "market": "uk",
                        "country": "United Kingdom", "currency": "GBP",
                        "index_member": "ftse100"})
    print(f"[SCOUT] FTSE 100: {len(result)} tickers (hardcoded)", flush=True)
    return result


# FTSE 250 — UK mid-caps, hardcoded. Company/sector filled by yfinance weekly refresh.
_FTSE250_TICKERS = [
    # Asset managers & financial services
    ("3IN.L","3i Infrastructure","Financials"),
    ("AGR.L","Assura","Real Estate"),
    ("AJB.L","AJ Bell","Financials"),
    ("ALPH.L","Alpha Group International","Financials"),
    ("APAX.L","Apax Global Alpha","Financials"),
    ("ASHM.L","Ashmore Group","Financials"),
    ("BEZ.L","Beazley","Financials"),
    ("BGEO.L","Bank of Georgia Group","Financials"),
    ("CLDN.L","Caledonia Investments","Financials"),
    ("CLG.L","Close Brothers Group","Financials"),
    ("CTY.L","City of London Investment Trust","Financials"),
    ("DLG.L","Direct Line Insurance Group","Financials"),
    ("EMG.L","Man Group","Financials"),
    ("FCIT.L","F&C Investment Trust","Financials"),
    ("FGT.L","Finsbury Growth & Income Trust","Financials"),
    ("GCP.L","GCP Infrastructure Investments","Financials"),
    ("HICL.L","HICL Infrastructure","Financials"),
    ("IGG.L","IG Group Holdings","Financials"),
    ("IMP.L","Impax Asset Management","Financials"),
    ("INPP.L","International Public Partnerships","Financials"),
    ("IPF.L","International Personal Finance","Financials"),
    ("IPO.L","IP Group","Financials"),
    ("JMG.L","Jupiter Fund Management","Financials"),
    ("JTC.L","JTC PLC","Financials"),
    ("JUST.L","Just Group","Financials"),
    ("LIT.L","Litigation Capital Management","Financials"),
    ("LRE.L","Lancashire Holdings","Financials"),
    ("LSL.L","LSL Property Services","Financials"),
    ("MRCH.L","Merchants Trust","Financials"),
    ("MTW.L","Mattioli Woods","Financials"),
    ("MUT.L","Murray Income Trust","Financials"),
    ("NCYF.L","CQS New City High Yield Fund","Financials"),
    ("NSF.L","Non-Standard Finance","Financials"),
    ("OSB.L","OSB Group","Financials"),
    ("PAY.L","PayPoint","Financials"),
    ("PHNX.L","Phoenix Group Holdings","Financials"),
    ("POLR.L","Polar Capital Holdings","Financials"),
    ("RECI.L","Real Estate Credit Investments","Financials"),
    ("SDR.L","Schroders","Financials"),
    ("STB.L","Secure Trust Bank","Financials"),
    ("TAM.L","Tatton Asset Management","Financials"),
    ("TBC.L","TBC Bank Group","Financials"),
    ("TFG.L","Tetragon Financial Group","Financials"),
    ("TMPL.L","Temple Bar Investment Trust","Financials"),
    ("TPN.L","TP ICAP Group","Financials"),
    ("UIL.L","UIL Limited","Financials"),
    ("VEIL.L","Vietnam Enterprise Investments","Financials"),
    ("XPP.L","XPS Pensions Group","Financials"),
    # Real Estate
    ("BCPT.L","Balanced Commercial Property Trust","Real Estate"),
    ("BWY.L","Bellway","Real Estate"),
    ("CREI.L","Custodian Property Income REIT","Real Estate"),
    ("EBOX.L","Tritax EuroBox","Real Estate"),
    ("GPOR.L","Great Portland Estates","Real Estate"),
    ("HMSO.L","Hammerson","Real Estate"),
    ("LMP.L","LondonMetric Property","Real Estate"),
    ("NRR.L","NewRiver REIT","Real Estate"),
    ("PCTN.L","Picton Property Income","Real Estate"),
    ("PHP.L","Primary Health Properties","Real Estate"),
    ("PSN.L","Persimmon","Real Estate"),
    ("RGL.L","Regional REIT","Real Estate"),
    ("SAFE.L","Safestore Holdings","Real Estate"),
    ("SHED.L","Urban Logistics REIT","Real Estate"),
    ("SUPR.L","Supermarket Income REIT","Real Estate"),
    ("THRL.L","Target Healthcare REIT","Real Estate"),
    ("TRIG.L","Renewables Infrastructure Group","Utilities"),
    ("VTY.L","Vistry Group","Real Estate"),
    ("WKP.L","Workspace Group","Real Estate"),
    # Consumer Discretionary & Leisure
    ("AML.L","Aston Martin Lagonda","Consumer Disc."),
    ("ASC.L","ASOS","Consumer Disc."),
    ("ATG.L","Auction Technology Group","Technology"),
    ("BOO.L","boohoo Group","Consumer Disc."),
    ("CURY.L","Currys","Consumer Disc."),
    ("DNLM.L","Dunelm Group","Consumer Disc."),
    ("DTY.L","Dignity","Consumer Disc."),
    ("EZJ.L","easyJet","Consumer Disc."),
    ("FRAS.L","Frasers Group","Consumer Disc."),
    ("GAW.L","Games Workshop Group","Consumer Disc."),
    ("HFD.L","Halfords Group","Consumer Disc."),
    ("ITV.L","ITV","Communication"),
    ("JET2.L","Jet2 PLC","Consumer Disc."),
    ("MAB.L","Mitchells & Butlers","Consumer Disc."),
    ("MKS.L","Marks & Spencer","Consumer Disc."),
    ("OTB.L","On the Beach Group","Consumer Disc."),
    ("PETS.L","Pets at Home Group","Consumer Disc."),
    ("RNK.L","Rank Group","Consumer Disc."),
    ("RTN.L","Restaurant Group","Consumer Disc."),
    ("SMWH.L","WH Smith","Consumer Disc."),
    ("TRN.L","Trainline","Technology"),
    ("TUI.L","TUI AG","Consumer Disc."),
    ("WIZZ.L","Wizz Air Holdings","Consumer Disc."),
    # Consumer Staples
    ("CWR.L","Cranswick","Consumer Staples"),
    ("GRG.L","Greggs","Consumer Staples"),
    ("MCB.L","McBride","Consumer Staples"),
    ("PFD.L","Premier Foods","Consumer Staples"),
    ("PZC.L","PZ Cussons","Consumer Staples"),
    # Healthcare
    ("CVS.L","CVS Group","Healthcare"),
    ("GNS.L","Genus","Healthcare"),
    ("INDV.L","Indivior","Healthcare"),
    # Industrials & Engineering
    ("AVON.L","Avon Protection","Industrials"),
    ("CHG.L","Chemring Group","Industrials"),
    ("CKSN.L","Clarkson PLC","Industrials"),
    ("COA.L","Coats Group","Industrials"),
    ("CPI.L","Capita","Industrials"),
    ("DCC.L","DCC PLC","Industrials"),
    ("ESNT.L","Essentra","Industrials"),
    ("FOUR.L","4imprint Group","Industrials"),
    ("HIL.L","Hill & Smith Holdings","Industrials"),
    ("HWDN.L","Howden Joinery Group","Industrials"),
    ("KIER.L","Kier Group","Industrials"),
    ("MER.L","Mears Group","Industrials"),
    ("MRL.L","Marlowe","Industrials"),
    ("NMR.L","Norcros","Industrials"),
    ("NWF.L","NWF Group","Industrials"),
    ("OCN.L","Ocean Wilsons Holdings","Industrials"),
    ("PAG.L","Pagegroup","Industrials"),
    ("QQ.L","QinetiQ Group","Industrials"),
    ("RCDO.L","Ricardo","Industrials"),
    ("RWS.L","RWS Holdings","Industrials"),
    ("SFR.L","Severfield","Industrials"),
    ("SHI.L","SIG PLC","Industrials"),
    ("SNR.L","Senior PLC","Industrials"),
    ("TPK.L","Travis Perkins","Industrials"),
    # Technology
    ("ALFA.L","Alfa Financial Software","Technology"),
    ("AWE.L","Alphawave IP Group","Technology"),
    ("BCG.L","Baltic Classifieds Group","Technology"),
    ("FDM.L","FDM Group","Technology"),
    ("GBG.L","GB Group","Technology"),
    ("KNOS.L","Kainos Group","Technology"),
    ("MONY.L","Moneysupermarket.com","Technology"),
    ("NCC.L","NCC Group","Technology"),
    ("SPT.L","Spirent Communications","Technology"),
    ("TRMR.L","Tremor International","Technology"),
    # Energy & Materials
    ("CAML.L","Central Asia Metals","Materials"),
    ("CNE.L","Capricorn Energy","Energy"),
    ("ELM.L","Elementis","Materials"),
    ("ENOG.L","Energean","Energy"),
    ("FXPO.L","Ferrexpo","Materials"),
    ("GKP.L","Gulf Keystone Petroleum","Energy"),
    ("HBR.L","Harbour Energy","Energy"),
    ("HOC.L","Hochschild Mining","Materials"),
    ("HTG.L","Hunting","Energy"),
    ("SLP.L","Sylvania Platinum","Materials"),
    ("TLW.L","Tullow Oil","Energy"),
    ("TVE.L","Treatt","Materials"),
    ("VED.L","Vedanta Resources","Materials"),
    ("YCA.L","Yellow Cake","Materials"),
]


def _fetch_ftse250_universe():
    result = []
    for ticker, company, sector in _FTSE250_TICKERS:
        result.append({"ticker": ticker, "company": company,
                        "sector": sector, "industry": "",
                        "exchange": "LSE", "market": "uk",
                        "country": "United Kingdom", "currency": "GBP",
                        "index_member": "ftse250"})
    print(f"[SCOUT] FTSE 250: {len(result)} tickers (hardcoded)", flush=True)
    return result


def _build_scout_universe():
    """Fetch all index constituents and populate scout_universe table."""
    all_stocks = {}

    for s in _fetch_sp500_universe():
        all_stocks[s["ticker"]] = s

    for s in _fetch_nasdaq100_universe():
        if s["ticker"] not in all_stocks:
            all_stocks[s["ticker"]] = s
        else:
            all_stocks[s["ticker"]]["index_member"] += ",nasdaq100"

    for t in _SCOUT_DJ30:
        if t in all_stocks:
            if "dj30" not in all_stocks[t]["index_member"]:
                all_stocks[t]["index_member"] += ",dj30"

    for s in _fetch_ftse100_universe():
        if s["ticker"] not in all_stocks:
            all_stocks[s["ticker"]] = s

    for s in _fetch_ftse250_universe():
        if s["ticker"] not in all_stocks:
            all_stocks[s["ticker"]] = s

    for item in _SCOUT_STOXX50:
        ticker, company, sector, country, currency = item
        if ticker not in all_stocks:
            all_stocks[ticker] = {
                "ticker": ticker, "company": company, "sector": sector,
                "industry": "", "exchange": "Euronext/XETRA",
                "market": "eu", "country": country, "currency": currency,
                "index_member": "stoxx50"
            }

    for item in _SCOUT_ADR:
        ticker = item[0]
        if ticker not in all_stocks:
            all_stocks[ticker] = {
                "ticker": item[0], "company": item[1], "sector": item[2],
                "industry": item[3], "exchange": item[4], "market": item[5],
                "country": item[6], "currency": item[7], "index_member": "adr"
            }

    conn = _scout_db()
    now = datetime.utcnow().isoformat()
    conn.execute("UPDATE scout_universe SET active=0")
    for ticker, s in all_stocks.items():
        conn.execute("""
            INSERT INTO scout_universe
              (ticker,company,sector,industry,exchange,market,country,currency,index_member,active,added_at)
            VALUES (?,?,?,?,?,?,?,?,?,1,?)
            ON CONFLICT(ticker) DO UPDATE SET
              company=excluded.company, sector=excluded.sector,
              industry=excluded.industry, exchange=excluded.exchange,
              market=excluded.market, country=excluded.country,
              currency=excluded.currency, index_member=excluded.index_member,
              active=1
        """, (ticker, s.get("company",""), s.get("sector",""), s.get("industry",""),
              s.get("exchange",""), s.get("market",""), s.get("country",""),
              s.get("currency","USD"), s.get("index_member",""), now))
    conn.commit()
    conn.close()
    print(f"[SCOUT] Universe built: {len(all_stocks)} stocks", flush=True)
    return len(all_stocks)


# ── Weekly fundamentals refresh ───────────────────────────────────────────────
def _fetch_scout_fundamentals_for(ticker: str) -> dict:
    try:
        info = yf.Ticker(ticker).info
        if not info or len(info) < 5:
            return {}

        def _safe(k, d=None):
            v = info.get(k)
            return v if v is not None else d

        def _pct(k):
            v = _safe(k)
            return round(v * 100, 1) if v is not None else None

        mc = _safe("marketCap", 0)
        curr_price = _safe("currentPrice") or _safe("regularMarketPrice")
        wk_low = _safe("fiftyTwoWeekLow")
        ret52 = None
        if curr_price and wk_low and wk_low > 0:
            ret52 = round((curr_price - wk_low) / wk_low * 100, 1)

        target = _safe("targetMeanPrice")
        upside = None
        if target and curr_price and curr_price > 0:
            upside = round((target - curr_price) / curr_price * 100, 1)

        de = _safe("debtToEquity")
        if de is not None:
            de = round(de / 100, 2)  # yfinance returns as percentage

        return {
            "company": _safe("longName") or _safe("shortName", ticker),
            "sector": _safe("sector", ""),
            "industry": _safe("industry", ""),
            "pe": _safe("trailingPE"), "pb": _safe("priceToBook"),
            "ps": _safe("priceToSalesTrailingOneTwelveMonths"),
            "ev_ebitda": _safe("enterpriseToEbitda"),
            "revenue_growth": _pct("revenueGrowth"),
            "earnings_growth": _pct("earningsGrowth"),
            "gross_margin": _pct("grossMargins"),
            "operating_margin": _pct("operatingMargins"),
            "net_margin": _pct("profitMargins"),
            "roe": _pct("returnOnEquity"),
            "roic": None,
            "debt_equity": de, "current_ratio": _safe("currentRatio"),
            "dividend_yield": (lambda v: round(v if v > 1.0 else v * 100, 2) if v is not None else None)(_safe("dividendYield")),
            "payout_ratio": _pct("payoutRatio"),
            "market_cap_usd": round(mc / 1_000_000, 0) if mc else None,
            "beta": _safe("beta"), "return_52w": ret52,
            "analyst_rec": _safe("recommendationKey", ""),
            "analyst_target_upside": upside,
            "description": _safe("longBusinessSummary", ""),
        }
    except Exception:
        return {}


def _scout_weekly_refresh_bg():
    """Background job: refresh fundamentals for all active universe stocks."""
    _init_scout_db()
    conn = _scout_db()
    rows = conn.execute(
        "SELECT ticker, market, company FROM scout_universe WHERE active=1"
    ).fetchall()
    conn.close()
    tickers = [(r["ticker"], r["market"], r["company"]) for r in rows]
    print(f"[SCOUT WEEKLY] Refreshing {len(tickers)} stocks…", flush=True)
    now = datetime.utcnow().isoformat()
    done = 0

    def _fetch_one(args):
        ticker, market, company = args
        data = _fetch_scout_fundamentals_for(ticker)
        return (ticker, market, company, data) if data else None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for result in ex.map(_fetch_one, tickers):
            if not result:
                continue
            ticker, market, company, data = result
            try:
                c = _scout_db()
                c.execute("""
                    INSERT INTO scout_fundamentals
                      (ticker,company,sector,industry,market,country,currency,
                       pe,pb,ps,ev_ebitda,revenue_growth,earnings_growth,
                       gross_margin,operating_margin,net_margin,roe,roic,
                       debt_equity,current_ratio,dividend_yield,payout_ratio,
                       market_cap_usd,beta,return_52w,analyst_rec,analyst_target_upside,
                       updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(ticker) DO UPDATE SET
                      company=excluded.company, sector=excluded.sector,
                      industry=excluded.industry, pe=excluded.pe, pb=excluded.pb,
                      ps=excluded.ps, ev_ebitda=excluded.ev_ebitda,
                      revenue_growth=excluded.revenue_growth,
                      earnings_growth=excluded.earnings_growth,
                      gross_margin=excluded.gross_margin,
                      operating_margin=excluded.operating_margin,
                      net_margin=excluded.net_margin, roe=excluded.roe,
                      debt_equity=excluded.debt_equity,
                      current_ratio=excluded.current_ratio,
                      dividend_yield=excluded.dividend_yield,
                      payout_ratio=excluded.payout_ratio,
                      market_cap_usd=excluded.market_cap_usd,
                      beta=excluded.beta, return_52w=excluded.return_52w,
                      analyst_rec=excluded.analyst_rec,
                      analyst_target_upside=excluded.analyst_target_upside,
                      updated_at=excluded.updated_at
                """, (
                    ticker, data.get("company") or company,
                    data.get("sector",""), data.get("industry",""),
                    market, "", "USD",
                    data.get("pe"), data.get("pb"), data.get("ps"), data.get("ev_ebitda"),
                    data.get("revenue_growth"), data.get("earnings_growth"),
                    data.get("gross_margin"), data.get("operating_margin"),
                    data.get("net_margin"), data.get("roe"), data.get("roic"),
                    data.get("debt_equity"), data.get("current_ratio"),
                    data.get("dividend_yield"), data.get("payout_ratio"),
                    data.get("market_cap_usd"), data.get("beta"), data.get("return_52w"),
                    data.get("analyst_rec"), data.get("analyst_target_upside"), now
                ))
                if data.get("description"):
                    c.execute("""
                        INSERT INTO scout_profiles (ticker, company, description, tagged_at)
                        VALUES (?,?,?,'')
                        ON CONFLICT(ticker) DO UPDATE SET
                          company=excluded.company, description=excluded.description
                    """, (ticker, data.get("company") or company, data["description"]))
                c.commit()
                c.close()
                done += 1
            except Exception as e:
                print(f"[SCOUT WEEKLY] DB error {ticker}: {e}", flush=True)

    print(f"[SCOUT WEEKLY] Done: {done}/{len(tickers)} refreshed", flush=True)


# ── Monthly Claude tagging ─────────────────────────────────────────────────────
def _scout_monthly_refresh_bg():
    """Background job: rebuild universe + Claude-tag business descriptions."""
    _init_scout_db()
    print("[SCOUT MONTHLY] Rebuilding universe…", flush=True)
    _build_scout_universe()

    if not ANTHROPIC_API_KEY:
        print("[SCOUT MONTHLY] No Anthropic key — skipping tagging", flush=True)
        return

    conn = _scout_db()
    profiles = conn.execute(
        "SELECT ticker, company, description FROM scout_profiles "
        "WHERE description IS NOT NULL AND description != '' ORDER BY ticker"
    ).fetchall()
    conn.close()

    print(f"[SCOUT MONTHLY] Tagging {len(profiles)} descriptions…", flush=True)
    BATCH = 20
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    now = datetime.utcnow().isoformat()
    tagged = 0

    for i in range(0, len(profiles), BATCH):
        batch = profiles[i:i + BATCH]
        try:
            items = "\n".join(
                f"{p['ticker']}|{p['company']}|{(p['description'] or '')[:400]}"
                for p in batch
            )
            prompt = (
                "Analyze each company's business description and return structured theme scores.\n\n"
                f"Companies (TICKER|Company|Description):\n{items}\n\n"
                "Score each theme 0-5 using these STRICT criteria:\n"
                "  0 = No involvement\n"
                "  1 = Mentioned or minor internal use (e.g. 'uses AI tools')\n"
                "  2 = Has AI/theme-powered products or features as part of offering\n"
                "  3 = Theme is a significant and growing revenue driver\n"
                "  4 = Theme is a core business driver — major product line or segment\n"
                "  5 = Pure-play — the theme IS the primary business\n"
                "Be discriminating: most companies should score 0-2. Reserve 4-5 for genuine leaders.\n"
                "Themes: ai_score, defence_score, energy_score, healthcare_score, "
                "fintech_score, ev_renewable_score, cybersecurity_score\n"
                "Geography (0-100%): us_revenue_pct, china_revenue_pct\n"
                "china_supply_chain_score 0-5\n"
                "dollar_sensitivity -3 to +3 (positive=benefits from strong USD)\n"
                "keywords: top 5 business keywords array\n"
                "primary_customers: government/consumer/enterprise/financial/healthcare/mixed\n\n"
                "Return JSON array only:\n"
                '[{"ticker":"","ai_score":0,"defence_score":0,"energy_score":0,'
                '"healthcare_score":0,"fintech_score":0,"ev_renewable_score":0,'
                '"cybersecurity_score":0,"us_revenue_pct":50,"china_revenue_pct":0,'
                '"china_supply_chain_score":0,"dollar_sensitivity":0,'
                '"keywords":[],"primary_customers":"mixed"}]'
            )
            resp = client.messages.create(
                model="claude-haiku-4-5-20251001", max_tokens=3000,
                messages=[{"role": "user", "content": prompt}]
            )
            raw = next(b.text for b in resp.content if hasattr(b, "text")).strip()
            raw = _re_scout.sub(r"^```(?:json)?\s*", "", raw, flags=_re_scout.M)
            raw = _re_scout.sub(r"\s*```$", "", raw, flags=_re_scout.M).strip()
            results = json.loads(raw)

            conn = _scout_db()
            for r in results:
                t = r.get("ticker", "")
                if not t:
                    continue
                conn.execute("""
                    UPDATE scout_profiles SET
                      ai_score=?,defence_score=?,energy_score=?,healthcare_score=?,
                      fintech_score=?,ev_renewable_score=?,cybersecurity_score=?,
                      us_revenue_pct=?,china_revenue_pct=?,
                      china_supply_chain_score=?,dollar_sensitivity=?,
                      keywords=?,primary_customers=?,tagged_at=?
                    WHERE ticker=?
                """, (
                    r.get("ai_score", 0), r.get("defence_score", 0), r.get("energy_score", 0),
                    r.get("healthcare_score", 0), r.get("fintech_score", 0),
                    r.get("ev_renewable_score", 0), r.get("cybersecurity_score", 0),
                    r.get("us_revenue_pct", 50), r.get("china_revenue_pct", 0),
                    r.get("china_supply_chain_score", 0), r.get("dollar_sensitivity", 0),
                    json.dumps(r.get("keywords", [])), r.get("primary_customers", "mixed"),
                    now, t
                ))
                tagged += 1
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[SCOUT MONTHLY] Batch {i // BATCH} error: {e}", flush=True)
        time.sleep(1)

    print(f"[SCOUT MONTHLY] Tagged {tagged} stocks", flush=True)


# ── Daily news refresh ─────────────────────────────────────────────────────────
_SCOUT_NEWS_TERMS = _re_scout.compile(
    r"\b(acquisition|merger|earnings|revenue|profit|loss|dividend|buyback|"
    r"AI|artificial intelligence|defense|defence|energy|oil|drug|FDA|tariff|"
    r"sanction|lawsuit|fine|CEO|layoff|restructur|guidance|forecast|upgrade|"
    r"downgrade|record|beat|miss|growth|decline|surge|plunge|rally|crash)\b",
    _re_scout.I
)


def _scout_news_refresh_bg():
    """Background job: refresh recent news headlines for all stocks."""
    _init_scout_db()
    conn = _scout_db()
    tickers = [r["ticker"] for r in
               conn.execute("SELECT ticker FROM scout_universe WHERE active=1").fetchall()]
    conn.close()

    print(f"[SCOUT NEWS] Refreshing {len(tickers)} stocks…", flush=True)
    now = datetime.utcnow().isoformat()
    done = 0

    def _fetch_news_one(ticker):
        try:
            news = yf.Ticker(ticker).news or []
            items = []
            for n in news[:5]:
                title = n.get("title", "")
                if not title:
                    continue
                kws = list({m.lower() for m in _SCOUT_NEWS_TERMS.findall(title)})[:8]
                items.append({
                    "ticker": ticker,
                    "headline": title[:500],
                    "url": n.get("link", ""),
                    "published_at": (datetime.utcfromtimestamp(n["providerPublishTime"]).isoformat()
                                     if n.get("providerPublishTime") else ""),
                    "keywords": json.dumps(kws),
                    "fetched_at": now
                })
            return items
        except Exception:
            return []

    with ThreadPoolExecutor(max_workers=10) as ex:
        for news_items in ex.map(_fetch_news_one, tickers):
            if not news_items:
                continue
            try:
                c = _scout_db()
                for item in news_items:
                    c.execute("""
                        INSERT OR IGNORE INTO scout_news
                          (ticker,headline,url,published_at,keywords,fetched_at)
                        VALUES (?,?,?,?,?,?)
                    """, (item["ticker"], item["headline"], item["url"],
                          item["published_at"], item["keywords"], item["fetched_at"]))
                    done += 1
                c.commit()
                c.close()
            except Exception:
                pass

    cutoff = (datetime.utcnow() - timedelta(days=14)).isoformat()
    c = _scout_db()
    c.execute("DELETE FROM scout_news WHERE fetched_at < ?", (cutoff,))
    c.commit()
    c.close()
    print(f"[SCOUT NEWS] Done: {done} headlines stored", flush=True)


# ── DATA_CAPABILITIES manifest (sent to Claude for thesis translation) ─────────
_SCOUT_DATA_CAPABILITIES = """
AVAILABLE SCREENING DATA:

1. FINANCIALS (updated weekly):
   pe (P/E), pb (P/Book), ps (P/Sales), ev_ebitda
   revenue_growth (% YoY), earnings_growth (% YoY)
   gross_margin (%), operating_margin (%), net_margin (%)
   roe (%), debt_equity (ratio), current_ratio
   dividend_yield (%), payout_ratio (%)
   market_cap_usd ($ millions), beta, return_52w (% 52-week)
   analyst_rec (strongbuy/buy/hold/sell/strongsell), analyst_target_upside (%)

2. CLASSIFICATION:
   sector: Technology / Healthcare / Financials / Energy / Industrials /
           Consumer Disc. / Consumer Staples / Materials / Utilities /
           Communications / Real Estate
   industry (sub-sector text), market (us/uk/eu/global), country

3. THEME SCORES (0-5, from AI analysis of business descriptions):
   ai_score, defence_score, energy_score, healthcare_score,
   fintech_score, ev_renewable_score, cybersecurity_score

4. GEOGRAPHIC REVENUE (0-100):
   us_revenue_pct, china_revenue_pct

5. SUPPLY CHAIN:
   china_supply_chain_score (0-5, 5=heavily China-dependent)

6. DOLLAR SENSITIVITY (-3 to +3):
   dollar_sensitivity (positive=benefits from strong USD)

7. TEXT SEARCH:
   description_include: keywords that MUST appear in business description
   description_exclude: keywords that MUST NOT appear
   news_include: keywords that must appear in recent headlines
"""


# ── Thesis → parameters (Claude Haiku) ────────────────────────────────────────
def _translate_thesis_to_params(thesis: str, clarifications: dict) -> dict:
    """Translate user investment thesis to screening parameter JSON."""
    if not ANTHROPIC_API_KEY:
        return {"error": "no_api_key"}

    market_hint = clarifications.get("market", "global")
    horizon_hint = clarifications.get("horizon", "")
    direction_hint = clarifications.get("direction", "")
    size_hint = clarifications.get("size", "")

    # Build explicit size/horizon rules to include in the prompt
    size_rule = ""
    if size_hint:
        sl = size_hint.lower()
        if any(w in sl for w in ["small", "smaller", "pure", "growth", "mid"]):
            size_rule = "SIZE RULE: User wants smaller/growth companies — set market_cap_max=50000 (i.e. under $50B).\n"
        elif any(w in sl for w in ["large", "big", "established", "mega", "giant"]):
            size_rule = "SIZE RULE: User wants large/established companies — set market_cap_min=100000 (i.e. over $100B).\n"

    horizon_rule = ""
    if horizon_hint:
        hl = horizon_hint.lower()
        if any(w in hl for w in ["short", "trade", "week", "month", "momentum"]):
            horizon_rule = "HORIZON RULE: Short-term trading — set return_52w_min=5, beta_max=2.0.\n"
        elif any(w in hl for w in ["long", "hold", "year", "decade", "forever"]):
            horizon_rule = "HORIZON RULE: Long-term holding — set roe_min=10, debt_equity_max=3.\n"

    prompt = (
        f'Investor thesis: "{thesis}"\n'
        f'Market: "{market_hint}"  Horizon: "{horizon_hint}"  Size: "{size_hint}"  Direction: "{direction_hint}"\n\n'
        f"{size_rule}{horizon_rule}"
        f"{_SCOUT_DATA_CAPABILITIES}\n\n"
        "Generate a precise screening recipe that returns 8-25 stocks.\n"
        "Rules:\n"
        "- Set null for parameters not relevant to this thesis\n"
        "- For thematic/macro screens, use theme_scores + description keywords\n"
        "- For traditional screens (value/growth/income), use financial metrics\n"
        "- market: us/uk/eu/global (global = no filter)\n"
        "- market_cap values are in millions USD (e.g. 50000 = $50B)\n"
        "- IMPORTANT: For theme score filters, always set the minimum threshold to 1 (not 2 or 3).\n"
        "  Theme scores range 0-10. A threshold of 1 means 'has any exposure' — this keeps the net wide.\n"
        "  The user will filter further themselves. Do NOT use thresholds above 1 for theme scores.\n"
        "- Use 2-4 description_include keywords for qualitative screens — keep them broad, not restrictive\n"
        "- Apply any SIZE RULE or HORIZON RULE instructions above exactly as stated\n\n"
        "Return ONLY valid JSON:\n"
        '{"strategy_label":"2-4 word label","strategy_emoji":"one emoji",'
        '"key_criteria":["plain English criterion 1","criterion 2","criterion 3"],'
        '"filters":{"market":"global","pe_max":null,"pe_min":null,"pb_max":null,'
        '"revenue_growth_min":null,"revenue_growth_max":null,'
        '"operating_margin_min":null,"roe_min":null,"debt_equity_max":null,'
        '"current_ratio_min":null,"dividend_yield_min":null,"dividend_yield_max":null,'
        '"payout_ratio_max":null,"market_cap_min":null,"market_cap_max":null,'
        '"beta_max":null,"return_52w_min":null,'
        '"sectors_include":[],"sectors_exclude":[],"analyst_rec_include":[]},'
        '"theme_filters":{"ai_score_min":null,"defence_score_min":null,'
        '"energy_score_min":null,"healthcare_score_min":null,"fintech_score_min":null,'
        '"ev_renewable_score_min":null,"cybersecurity_score_min":null,'
        '"us_revenue_pct_min":null,"china_revenue_pct_max":null,'
        '"china_supply_chain_score_max":null,'
        '"dollar_sensitivity_min":null,"dollar_sensitivity_max":null},'
        '"keyword_filters":{"description_include":[],"description_exclude":[],'
        '"news_include":[]},'
        '"rank_fields":["market_cap_usd"],"rank_desc":[true]}'
    )
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=1200,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = next(b.text for b in resp.content if hasattr(b, "text")).strip()
        raw = _re_scout.sub(r"^```(?:json)?\s*", "", raw, flags=_re_scout.M)
        raw = _re_scout.sub(r"\s*```$", "", raw, flags=_re_scout.M).strip()
        return json.loads(raw)
    except Exception as e:
        print(f"[SCOUT] Translate error: {e}", flush=True)
        return {"error": str(e)}


# ── SQLite screener ─────────────────────────────────────────────────────────────
def _screen_universe(params: dict, ticker_whitelist: list = None) -> list:
    conn = _scout_db()
    rows = conn.execute("""
        SELECT f.*, p.ai_score, p.defence_score, p.energy_score, p.healthcare_score,
               p.fintech_score, p.ev_renewable_score, p.cybersecurity_score,
               p.us_revenue_pct, p.china_revenue_pct,
               p.china_supply_chain_score, p.dollar_sensitivity,
               p.keywords, p.primary_customers, p.description,
               u.index_member
        FROM scout_fundamentals f
        LEFT JOIN scout_profiles p ON f.ticker = p.ticker
        LEFT JOIN scout_universe u ON f.ticker = u.ticker
        WHERE u.active = 1
    """).fetchall()
    # If a ticker whitelist is provided (filter mode), restrict to those tickers only
    if ticker_whitelist:
        _wl = set(ticker_whitelist)
        rows = [r for r in rows if r["ticker"] in _wl]
    # Theme scores and text/description filters only work after AI tagging has run.
    # If tagging hasn't happened yet, skip those filters so sector+fundamentals still work.
    _tagged_count = conn.execute(
        "SELECT COUNT(*) FROM scout_profiles WHERE tagged_at IS NOT NULL AND tagged_at != ''"
    ).fetchone()[0]
    _use_advanced = _tagged_count > 50

    # Pre-load news keywords
    news_map = {}
    for nr in conn.execute("SELECT ticker, keywords FROM scout_news").fetchall():
        t = nr["ticker"]
        if t not in news_map:
            news_map[t] = []
        if nr["keywords"]:
            try:
                news_map[t].extend(json.loads(nr["keywords"]))
            except Exception:
                pass
    conn.close()

    filters = params.get("filters", {}) or {}
    theme_f = params.get("theme_filters", {}) or {}
    kw_f = params.get("keyword_filters", {}) or {}

    def _v(row, key, default=None):
        try:
            val = row[key]
            return val if val is not None else default
        except Exception:
            return default

    def _ok(val, lo, hi):
        if val is None:
            return True
        if lo is not None and val < lo:
            return False
        if hi is not None and val > hi:
            return False
        return True

    candidates = []
    for row in rows:
        mkt = filters.get("market", "global")
        if mkt and mkt != "global" and _v(row, "market", "") != mkt:
            continue
        if not _ok(_v(row, "pe"), filters.get("pe_min"), filters.get("pe_max")): continue
        if not _ok(_v(row, "pb"), None, filters.get("pb_max")): continue
        if not _ok(_v(row, "revenue_growth"), filters.get("revenue_growth_min"), filters.get("revenue_growth_max")): continue
        if not _ok(_v(row, "operating_margin"), filters.get("operating_margin_min"), None): continue
        if not _ok(_v(row, "roe"), filters.get("roe_min"), None): continue
        if not _ok(_v(row, "debt_equity"), None, filters.get("debt_equity_max")): continue
        if not _ok(_v(row, "current_ratio"), filters.get("current_ratio_min"), None): continue
        if not _ok(_v(row, "dividend_yield"), filters.get("dividend_yield_min"), filters.get("dividend_yield_max")): continue
        if not _ok(_v(row, "payout_ratio"), None, filters.get("payout_ratio_max")): continue
        if not _ok(_v(row, "market_cap_usd"), filters.get("market_cap_min"), filters.get("market_cap_max")): continue
        if not _ok(_v(row, "beta"), None, filters.get("beta_max")): continue
        if not _ok(_v(row, "return_52w"), filters.get("return_52w_min"), None): continue

        si = filters.get("sectors_include") or []
        se = filters.get("sectors_exclude") or []
        if si and _v(row, "sector", "") not in si: continue
        if se and _v(row, "sector", "") in se: continue

        ar = filters.get("analyst_rec_include") or []
        if ar:
            rec = (_v(row, "analyst_rec", "") or "").lower()
            if not any(a.lower() in rec for a in ar): continue

        # Theme scores and text filters only apply once AI tagging has run.
        # Before tagging, all scores are 0 — skip to avoid zero results.
        if _use_advanced:
            if not _ok(_v(row, "ai_score", 0), theme_f.get("ai_score_min"), None): continue
            if not _ok(_v(row, "defence_score", 0), theme_f.get("defence_score_min"), None): continue
            if not _ok(_v(row, "energy_score", 0), theme_f.get("energy_score_min"), None): continue
            if not _ok(_v(row, "healthcare_score", 0), theme_f.get("healthcare_score_min"), None): continue
            if not _ok(_v(row, "fintech_score", 0), theme_f.get("fintech_score_min"), None): continue
            if not _ok(_v(row, "ev_renewable_score", 0), theme_f.get("ev_renewable_score_min"), None): continue
            if not _ok(_v(row, "cybersecurity_score", 0), theme_f.get("cybersecurity_score_min"), None): continue
            if not _ok(_v(row, "us_revenue_pct", 50), theme_f.get("us_revenue_pct_min"), None): continue
            if not _ok(_v(row, "china_revenue_pct", 0), None, theme_f.get("china_revenue_pct_max")): continue
            if not _ok(_v(row, "china_supply_chain_score", 0), None, theme_f.get("china_supply_chain_score_max")): continue
            if not _ok(_v(row, "dollar_sensitivity", 0), theme_f.get("dollar_sensitivity_min"), theme_f.get("dollar_sensitivity_max")): continue

            desc = (_v(row, "description", "") or "").lower()
            d_inc = kw_f.get("description_include") or []
            d_exc = kw_f.get("description_exclude") or []
            n_inc = kw_f.get("news_include") or []

            if d_inc and not any(kw.lower() in desc for kw in d_inc): continue
            if d_exc and any(kw.lower() in desc for kw in d_exc): continue
            if n_inc:
                news_kws = " ".join(news_map.get(row["ticker"], [])).lower()
                if not any(kw.lower() in news_kws for kw in n_inc): continue

        candidates.append(dict(row))

    # Sort by first rank field if present
    rank_fields = params.get("rank_fields") or ["market_cap_usd"]
    rank_desc = params.get("rank_desc") or [True]
    try:
        primary = rank_fields[0] if rank_fields else "market_cap_usd"
        desc_sort = rank_desc[0] if rank_desc else True
        candidates.sort(
            key=lambda x: (x.get(primary) or 0),
            reverse=bool(desc_sort)
        )
    except Exception:
        pass

    return candidates


# ── Display metrics builder ────────────────────────────────────────────────────
def _build_display_metrics(s: dict) -> list:
    candidates = [
        ("Div Yield", s.get("dividend_yield"), "%", "income"),
        ("P/E", s.get("pe"), "x", "value"),
        ("Rev Growth", min(max(s.get("revenue_growth") or 0, -99), 300) if s.get("revenue_growth") is not None else None, "%", "growth"),
        ("Op Margin", s.get("operating_margin"), "%", "quality"),
        ("ROE", s.get("roe"), "%", "quality"),
        ("Debt/Eq", s.get("debt_equity"), "x", "health"),
        ("Beta", s.get("beta"), "", "risk"),
        ("52W Rtn", s.get("return_52w"), "%", "momentum"),
        ("Analyst ↑", s.get("analyst_target_upside"), "%", "analyst"),
    ]
    metrics = []
    for label, val, unit, cat in candidates:
        if val is not None and len(metrics) < 3:
            try:
                metrics.append({"label": label, "value": round(float(val), 1),
                                 "unit": unit, "category": cat})
            except Exception:
                pass
    return metrics


# ── Explanation writer (Claude Haiku) ─────────────────────────────────────────
def _write_scout_explanations(candidates: list, thesis: str, strategy_label: str) -> list:
    """Generate plain-English explanations + per-query relevance score for each candidate.
    relevance_score 1-5 is scored by Claude against the specific thesis — works for any theme."""
    if not candidates:
        return []

    def _make_result(s, why="", now="", relevance=1):
        return {
            "ticker": s["ticker"],
            "company": s.get("company", ""),
            "sector": s.get("sector", ""),
            "market": s.get("market", ""),
            "index_member": s.get("index_member", ""),
            "market_cap_usd": s.get("market_cap_usd") or 0,
            "pe": s.get("pe"),
            "dividend_yield": s.get("dividend_yield"),
            "revenue_growth": s.get("revenue_growth"),
            "primary_theme_score": int(relevance) if relevance else 1,
            "why_it_fits": why or "Matches your screening criteria.",
            "interesting_now": now or (s.get("description") or "")[:150],
            "metrics": _build_display_metrics(s),
            "deep_dive_url": f"/deep-dive.html?ticker={s['ticker']}"
        }

    if not ANTHROPIC_API_KEY:
        return [_make_result(s) for s in candidates]

    # Ask Claude to explain up to 25 stocks; the rest get score=1 cards appended
    explain_batch = candidates[:25]
    overflow = candidates[25:]

    cand_lines = []
    for s in explain_batch:
        line = (f"{s['ticker']}|{s.get('company','')}|{s.get('sector','')}|"
                f"PE:{s.get('pe')}|Yield:{s.get('dividend_yield')}%|"
                f"RevGrowth:{s.get('revenue_growth')}%|OpMargin:{s.get('operating_margin')}%|"
                f"MktCap:{s.get('market_cap_usd')}M|Market:{s.get('market','')}|"
                f"Desc:{(s.get('description') or '')[:200]}")
        cand_lines.append(line)

    cand_block = "\n".join(cand_lines)
    prompt = (
        f'Investor thesis: "{thesis}"  Strategy: {strategy_label}\n\n'
        f"Stocks that passed the quantitative screen:\n{cand_block}\n\n"
        "For EVERY stock write a plain-English explanation AND score its relevance to the thesis.\n\n"
        "Fields:\n"
        "- why_it_fits: ONE sentence, plain English, specific to this company\n"
        "- interesting_now: ONE concrete fact about its current position or opportunity\n"
        "- relevance_score: integer 1-5 — how directly this company's business matches the thesis:\n"
        "    1 = tangential (general sector exposure only)\n"
        "    2 = indirect exposure (supply chain, customer base, macro sensitivity)\n"
        "    3 = meaningful exposure (significant revenue or cost impact)\n"
        "    4 = core driver (theme is a major part of this business)\n"
        "    5 = pure play (this IS the thesis — primary business)\n\n"
        'Return ONLY JSON array: [{"ticker":"","why_it_fits":"","interesting_now":"","relevance_score":1}]'
    )

    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=4000,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = next(b.text for b in resp.content if hasattr(b, "text")).strip()
        raw = _re_scout.sub(r"^```(?:json)?\s*", "", raw, flags=_re_scout.M)
        raw = _re_scout.sub(r"\s*```$", "", raw, flags=_re_scout.M).strip()
        _start = raw.find("["); _end = raw.rfind("]") + 1
        if _start >= 0 and _end > _start:
            raw = raw[_start:_end]
        explanations = json.loads(raw)

        cand_map = {s["ticker"]: s for s in candidates}
        explained_tickers = set()
        results = []
        for exp in explanations:
            t = exp.get("ticker", "")
            s = cand_map.get(t)
            if not s:
                continue
            explained_tickers.add(t)
            results.append(_make_result(
                s,
                exp.get("why_it_fits", ""),
                exp.get("interesting_now", ""),
                exp.get("relevance_score", 1)
            ))

        # Add any explain_batch stocks Claude missed, then overflow stocks
        for s in explain_batch:
            if s["ticker"] not in explained_tickers:
                results.append(_make_result(s))
        for s in overflow:
            results.append(_make_result(s))

        return results
    except Exception as e:
        print(f"[SCOUT] Explain error: {e}", flush=True)
        return [_make_result(s) for s in candidates]


# ── Clarify question generator ─────────────────────────────────────────────────
def _get_clarify_question(thesis: str) -> dict:
    if not ANTHROPIC_API_KEY:
        return {"needs_clarification": False}

    prompt = (
        f'Retail investor typed this into an AI stock scanner: "{thesis}"\n\n'
        "Decide if a clarifying question is ESSENTIAL to produce meaningful results.\n\n"
        "Set needs_clarification=FALSE (run the scan directly) when:\n"
        "- The thesis names a clear theme, sector, or strategy (AI, defence, dividends, tech, UK stocks...)\n"
        "- The thesis mentions a specific financial criterion (P/E under 15, dividend yield, growth...)\n"
        "- The thesis clearly implies a market or sector even without naming it\n"
        "- ANY reasonable interpretation of the thesis would produce a valid screen\n\n"
        "Set needs_clarification=TRUE ONLY when:\n"
        "- The thesis is so vague it cannot be screened (e.g. 'good stocks', 'safe investment')\n"
        "- The thesis is self-contradictory or impossible to map to financial data\n"
        "- A single ambiguity would fundamentally change which stocks appear (e.g. US vs UK market)\n\n"
        "If in doubt, set needs_clarification=FALSE and run the scan.\n\n"
        "If clarification IS needed, ask at most ONE question.\n"
        "Use short, lowercase values: market='us'/'uk'/'eu'/'global', direction='benefit'/'avoid'\n\n"
        "Return JSON only:\n"
        '{"needs_clarification":false} or '
        '{"needs_clarification":true,"question1":"text","options1":'
        '[{"label":"...","value":"...","emoji":"..."}],'
        '"question2":null,"options2":null}'
    )
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=500,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = next(b.text for b in resp.content if hasattr(b, "text")).strip()
        raw = _re_scout.sub(r"^```(?:json)?\s*", "", raw, flags=_re_scout.M)
        raw = _re_scout.sub(r"\s*```$", "", raw, flags=_re_scout.M).strip()
        return json.loads(raw)
    except Exception:
        return {"needs_clarification": False}


# ── Scout API endpoints ────────────────────────────────────────────────────────
@app.get("/scout/weekly-refresh")
def scout_weekly_refresh(token: str = ""):
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")
    _init_scout_db()
    threading.Thread(target=_scout_weekly_refresh_bg, daemon=True).start()
    return {"ok": True, "message": "Scout weekly fundamentals refresh started"}


@app.get("/scout/monthly-refresh")
def scout_monthly_refresh(token: str = ""):
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")
    _init_scout_db()
    threading.Thread(target=_scout_monthly_refresh_bg, daemon=True).start()
    return {"ok": True, "message": "Scout monthly refresh started (universe rebuild + AI tagging)"}


@app.get("/scout/retag")
def scout_retag(token: str = ""):
    """Re-score all profiles with the current tagger prompt (no universe rebuild)."""
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")
    _init_scout_db()
    def _retag_only():
        if not ANTHROPIC_API_KEY:
            return
        conn = _scout_db()
        profiles = conn.execute(
            "SELECT ticker, company, description FROM scout_profiles "
            "WHERE description IS NOT NULL AND description != '' ORDER BY ticker"
        ).fetchall()
        conn.close()
        print(f"[SCOUT RETAG] Re-scoring {len(profiles)} profiles…", flush=True)
        BATCH = 20
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        now = datetime.utcnow().isoformat()
        tagged = 0
        for i in range(0, len(profiles), BATCH):
            batch = profiles[i:i + BATCH]
            try:
                items = "\n".join(
                    f"{p['ticker']}|{p['company']}|{(p['description'] or '')[:400]}"
                    for p in batch
                )
                prompt = (
                    "Analyze each company's business description and return structured theme scores.\n\n"
                    f"Companies (TICKER|Company|Description):\n{items}\n\n"
                    "Score each theme 0-5 using these STRICT criteria:\n"
                    "  0 = No involvement\n"
                    "  1 = Mentioned or minor internal use (e.g. 'uses AI tools')\n"
                    "  2 = Has AI/theme-powered products or features as part of offering\n"
                    "  3 = Theme is a significant and growing revenue driver\n"
                    "  4 = Theme is a core business driver — major product line or segment\n"
                    "  5 = Pure-play — the theme IS the primary business\n"
                    "Be discriminating: most companies should score 0-2. Reserve 4-5 for genuine leaders.\n"
                    "Themes: ai_score, defence_score, energy_score, healthcare_score, "
                    "fintech_score, ev_renewable_score, cybersecurity_score\n"
                    "Geography (0-100%): us_revenue_pct, china_revenue_pct\n"
                    "china_supply_chain_score 0-5\n"
                    "dollar_sensitivity -3 to +3 (positive=benefits from strong USD)\n"
                    "keywords: top 5 business keywords array\n"
                    "primary_customers: government/consumer/enterprise/financial/healthcare/mixed\n\n"
                    "Return JSON array only:\n"
                    '[{"ticker":"","ai_score":0,"defence_score":0,"energy_score":0,'
                    '"healthcare_score":0,"fintech_score":0,"ev_renewable_score":0,'
                    '"cybersecurity_score":0,"us_revenue_pct":50,"china_revenue_pct":0,'
                    '"china_supply_chain_score":0,"dollar_sensitivity":0,'
                    '"keywords":[],"primary_customers":"mixed"}]'
                )
                resp = client.messages.create(
                    model="claude-haiku-4-5-20251001", max_tokens=4000,
                    messages=[{"role": "user", "content": prompt}]
                )
                raw = next(b.text for b in resp.content if hasattr(b, "text")).strip()
                raw = _re_scout.sub(r"^```(?:json)?\s*", "", raw, flags=_re_scout.M)
                raw = _re_scout.sub(r"\s*```$", "", raw, flags=_re_scout.M).strip()
                _s = raw.find("["); _e = raw.rfind("]") + 1
                if _s >= 0 and _e > _s: raw = raw[_s:_e]
                results = json.loads(raw)
                c = _scout_db()
                for r in results:
                    c.execute("""
                        UPDATE scout_profiles SET
                          ai_score=?,defence_score=?,energy_score=?,healthcare_score=?,
                          fintech_score=?,ev_renewable_score=?,cybersecurity_score=?,
                          us_revenue_pct=?,china_revenue_pct=?,
                          china_supply_chain_score=?,dollar_sensitivity=?,
                          keywords=?,primary_customers=?,tagged_at=?
                        WHERE ticker=?
                    """, (
                        r.get("ai_score", 0), r.get("defence_score", 0), r.get("energy_score", 0),
                        r.get("healthcare_score", 0), r.get("fintech_score", 0),
                        r.get("ev_renewable_score", 0), r.get("cybersecurity_score", 0),
                        r.get("us_revenue_pct", 50), r.get("china_revenue_pct", 0),
                        r.get("china_supply_chain_score", 0), r.get("dollar_sensitivity", 0),
                        json.dumps(r.get("keywords", [])), r.get("primary_customers", "mixed"), now,
                        r["ticker"]
                    ))
                c.commit(); c.close()
                tagged += len(results)
            except Exception as e:
                print(f"[SCOUT RETAG] Batch error: {e}", flush=True)
        print(f"[SCOUT RETAG] Done — {tagged} profiles re-scored", flush=True)
    threading.Thread(target=_retag_only, daemon=True).start()
    return {"ok": True, "message": "Scout re-tagging started with improved scoring criteria"}


@app.get("/scout/news-refresh")
def scout_news_refresh(token: str = ""):
    if token != REFRESH_TOKEN:
        raise HTTPException(status_code=403, detail="Forbidden")
    _init_scout_db()
    threading.Thread(target=_scout_news_refresh_bg, daemon=True).start()
    return {"ok": True, "message": "Scout news refresh started"}


@app.get("/scout/status")
def scout_status():
    _init_scout_db()
    conn = _scout_db()
    universe_count = conn.execute("SELECT COUNT(*) FROM scout_universe WHERE active=1").fetchone()[0]
    fund_count = conn.execute("SELECT COUNT(*) FROM scout_fundamentals").fetchone()[0]
    tagged_count = conn.execute(
        "SELECT COUNT(*) FROM scout_profiles WHERE tagged_at IS NOT NULL AND tagged_at != ''"
    ).fetchone()[0]
    news_count = conn.execute("SELECT COUNT(*) FROM scout_news").fetchone()[0]
    last_update = conn.execute("SELECT MAX(updated_at) FROM scout_fundamentals").fetchone()[0]
    conn.close()
    return {
        "universe": universe_count,
        "fundamentals_cached": fund_count,
        "ai_tagged": tagged_count,
        "news_items": news_count,
        "fundamentals_last_updated": last_update,
        "ready": fund_count > 100
    }


@app.post("/scout/clarify")
async def scout_clarify(request: Request):
    body = await request.json()
    thesis = (body.get("thesis") or "").strip()
    if not thesis or len(thesis) < 5:
        return {"needs_clarification": False}
    return _get_clarify_question(thesis)


@app.post("/scout/scan")
async def scout_scan(request: Request):
    body = await request.json()
    thesis = (body.get("thesis") or "").strip()
    clarifications = body.get("clarifications") or {}

    if not thesis:
        raise HTTPException(status_code=400, detail="thesis required")

    _init_scout_db()
    conn = _scout_db()
    fund_count = conn.execute("SELECT COUNT(*) FROM scout_fundamentals").fetchone()[0]
    conn.close()

    if fund_count < 10:
        return {
            "error": "data_loading",
            "message": "Scout data is loading for the first time — please check back in 30 minutes.",
            "results": []
        }

    # Stage 1 — translate thesis to screening params
    params = _translate_thesis_to_params(thesis, clarifications)
    if "error" in params:
        raise HTTPException(status_code=500, detail=params["error"])

    # Stage 2 — screen SQLite cache
    candidates = _screen_universe(params)

    # If too few results, loosen the tightest theme score filters by 1
    if len(candidates) < 4 and params.get("theme_filters"):
        for key in ["ai_score_min", "defence_score_min", "energy_score_min",
                    "healthcare_score_min", "ev_renewable_score_min",
                    "cybersecurity_score_min", "fintech_score_min"]:
            v = params["theme_filters"].get(key)
            if v and v > 1:
                params["theme_filters"][key] = v - 1
        candidates = _screen_universe(params)

    # Stage 3 — write explanations + per-query relevance scores
    results = _write_scout_explanations(candidates, thesis, params.get("strategy_label", ""))

    return {
        "strategy_label": params.get("strategy_label", ""),
        "strategy_emoji": params.get("strategy_emoji", "🔍"),
        "key_criteria": params.get("key_criteria", []),
        "total_matched": len(candidates),
        "results": results,
        "primary_theme_label": "relevance",   # always shown — scored per-query by Claude
        "data_notice": "Fundamentals updated weekly — use Deep Dive for latest earnings data.",
        "generated_at": datetime.utcnow().isoformat()
    }


@app.post("/scout/filter")
async def scout_filter(request: Request):
    """Filter within a session universe — applies a query only against a fixed ticker list."""
    body = await request.json()
    filter_query = (body.get("filter_query") or "").strip()
    universe_tickers = body.get("universe_tickers") or []

    if not filter_query or len(filter_query) < 5:
        raise HTTPException(status_code=400, detail="filter_query required")
    if not universe_tickers:
        raise HTTPException(status_code=400, detail="universe_tickers required")

    _init_scout_db()

    params = _translate_thesis_to_params(filter_query, {})
    if "error" in params:
        raise HTTPException(status_code=500, detail=params["error"])

    candidates = _screen_universe(params, ticker_whitelist=universe_tickers)
    results = _write_scout_explanations(candidates, filter_query, params.get("strategy_label", ""))

    return {
        "strategy_label": params.get("strategy_label", ""),
        "strategy_emoji": params.get("strategy_emoji", ""),
        "key_criteria": params.get("key_criteria", []),
        "total_matched": len(candidates),
        "results": results,
        "primary_theme_label": "relevance",
        "generated_at": datetime.utcnow().isoformat()
    }
