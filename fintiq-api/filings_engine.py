"""
Fintiq Filings Engine — Phase 1, step 1 (spec: "Deep Dive Financial Information — specification v1").

Builds /data/filings.db and stores every SEC XBRL fact EXACTLY AS FILED, with its source
(accession number, form, filed date, link). Nothing is overwritten: a restated value arrives as a
new row with a later filed date. No AI is involved anywhere in this module.

Steps covered here:
  - schema for all spec tables (companies, filings, facts_raw, line_map, statements, checks,
    filing_sections) — only companies / filings / facts_raw are filled in step 1
  - ticker → CIK lookup (SEC company_tickers.json)
  - filing list (SEC submissions API) → filings
  - all tagged facts (SEC companyfacts API: us-gaap, ifrs-full, dei) → facts_raw
  - background ingest for one ticker or the 15-company pilot, with status

SEC fair-access rules: a User-Agent with a contact address, and well under 10 requests/second.
"""
import os, json, time, sqlite3, threading, traceback
from datetime import datetime, date, timedelta, timezone

import requests

DB_PATH = os.environ.get("FILINGS_DB", "/data/filings.db")
UA = os.environ.get("EDGAR_USER_AGENT", "fintiq-research bot@fintiq.uk")
SEC_GAP = 0.15                      # seconds between SEC requests (≈6–7 per second at most)
YEARS_KEPT = 7                      # facts with a period ending in the last 7 years (5 shown + 2 for comparisons)
TAXONOMIES = ("us-gaap", "ifrs-full", "dei")
FORMS_KEPT = {"10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-KT", "10-KT/A"}

PILOT = ["AAPL", "MSFT", "AMZN", "TSLA", "XOM", "KO", "JNJ", "BA", "NFLX", "COST",
         "NVDA", "GOOGL", "TSM", "ETSY", "CAVA"]

# Earlier filers whose history belongs to today's ticker (holding-company reorganisations, re-domiciles).
# ticker -> [(predecessor CIK, a word its SEC name must contain — a safety check against a wrong CIK)]
PREDECESSORS = {
    "XOM": [("0000034088", "EXXON")],     # Exxon Mobil Corp → ExxonMobil Holdings Corp (2026)
}

_state = {"running": False, "queue": [], "current": None, "done": [], "errors": {},
          "started": None, "finished": None}
_lock = threading.Lock()
_last_sec_call = [0.0]
_cik_cache = {"at": 0.0, "map": {}}


# ── database ────────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
  ticker TEXT PRIMARY KEY, name TEXT, jurisdiction TEXT, registry_id TEXT, exchange TEXT,
  sic TEXT, sic_description TEXT, fiscal_year_end TEXT, entity_type TEXT,
  last_checked_at TEXT, last_ingested_at TEXT, latest_filing_date TEXT);
CREATE TABLE IF NOT EXISTS filings (
  accession_no TEXT PRIMARY KEY, ticker TEXT, form TEXT, period_end TEXT, filed_date TEXT,
  primary_doc TEXT, url TEXT, index_url TEXT, is_xbrl INTEGER);
CREATE INDEX IF NOT EXISTS ix_filings_ticker ON filings(ticker, filed_date);
CREATE TABLE IF NOT EXISTS facts_raw (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticker TEXT, taxonomy TEXT, tag TEXT, unit TEXT, value REAL,
  period_start TEXT, period_end TEXT, dimensions TEXT DEFAULT '',
  fy INTEGER, fp TEXT, form TEXT, accession_no TEXT, filed_date TEXT, frame TEXT,
  ingested_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ux_facts ON facts_raw(
  ticker, taxonomy, tag, unit, IFNULL(period_start,''), period_end, dimensions, accession_no);
CREATE INDEX IF NOT EXISTS ix_facts_lookup ON facts_raw(ticker, tag, period_end);
CREATE TABLE IF NOT EXISTS line_map (
  id INTEGER PRIMARY KEY AUTOINCREMENT, map_version INTEGER, statement TEXT, standard_line TEXT,
  taxonomy TEXT, tag TEXT, sign INTEGER, priority INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS statements (
  ticker TEXT, period TEXT, period_type TEXT, statement TEXT, standard_line TEXT, value REAL,
  source_facts TEXT, formula TEXT, map_version INTEGER, built_at TEXT,
  PRIMARY KEY (ticker, period, period_type, statement, standard_line));
CREATE TABLE IF NOT EXISTS checks (
  ticker TEXT, period TEXT, period_type TEXT, check_id TEXT, expected REAL, actual REAL,
  difference REAL, tolerance REAL, status TEXT, detail TEXT, run_at TEXT,
  PRIMARY KEY (ticker, period, period_type, check_id));
CREATE TABLE IF NOT EXISTS filing_sections (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, accession_no TEXT, form TEXT,
  filed_date TEXT, fiscal_year INTEGER, section_name TEXT, content TEXT);
CREATE TABLE IF NOT EXISTS ingest_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, started_at TEXT, finished_at TEXT,
  facts_added INTEGER, filings_added INTEGER, status TEXT, detail TEXT);
"""


def _db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


_init_done = [False]


def init_db():
    if _init_done[0]:
        return
    _init_done[0] = True
    con = _db()
    con.executescript(SCHEMA)
    for tbl, col in (("filings", "cik"), ("facts_raw", "cik"), ("companies", "notes")):
        try:   # columns added after the first deployment
            con.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    # facts/filings saved before the CIK column existed belong to the company's own CIK
    con.execute("UPDATE facts_raw SET cik=(SELECT registry_id FROM companies c WHERE c.ticker=facts_raw.ticker) "
                "WHERE cik IS NULL")
    con.execute("UPDATE filings SET cik=(SELECT registry_id FROM companies c WHERE c.ticker=filings.ticker) "
                "WHERE cik IS NULL")
    try:   # full-text index over filing text (used from phase 3)
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS filing_sections_fts USING fts5("
                    "content, section_name, ticker UNINDEXED, accession_no UNINDEXED, "
                    "content='filing_sections', content_rowid='id')")
    except sqlite3.OperationalError as e:
        print(f"[FILINGS] FTS5 unavailable: {e}", flush=True)
    con.commit()
    con.close()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── SEC access ──────────────────────────────────────────────────────────────────
def _sec_get(url: str, timeout: int = 40):
    wait = SEC_GAP - (time.time() - _last_sec_call[0])
    if wait > 0:
        time.sleep(wait)
    _last_sec_call[0] = time.time()
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip, deflate"}, timeout=timeout)
    if r.status_code == 429:            # back off once if SEC throttles us
        time.sleep(2)
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _norm(t: str) -> str:
    return (t or "").upper().strip().replace(".", "-")


def lookup_cik(ticker: str):
    """SEC's own ticker list → (cik, sec_name). Refreshed weekly."""
    if not _cik_cache["map"] or time.time() - _cik_cache["at"] > 7 * 86400:
        m = _sec_get("https://www.sec.gov/files/company_tickers.json")
        _cik_cache["map"] = {_norm(v["ticker"]): (str(v["cik_str"]).zfill(10), v.get("title"))
                             for v in m.values()}
        _cik_cache["at"] = time.time()
    return _cik_cache["map"].get(_norm(ticker))


def filing_urls(cik: str, accession_no: str, primary_doc: str = None):
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_no.replace('-', '')}"
    return (f"{base}/{primary_doc}" if primary_doc else None), f"{base}/{accession_no}-index.htm"


# ── ingestion ───────────────────────────────────────────────────────────────────
def ingest(ticker: str) -> dict:
    """Fetch a US-listed company's filings list and all its tagged facts; append only."""
    T = ticker.upper().strip()
    # BRK.B style is fine (SEC uses BRK-B); exchange suffixes such as .L are not SEC filers
    if T.endswith((".L", ".PA", ".DE", ".AS", ".SW", ".TO", ".HK", ".T", ".MI", ".MC", ".AX")) or "^" in T or "=" in T:
        raise ValueError("Not a US SEC filer (UK and other markets come in a later phase).")
    init_db()
    started = _now()
    hit = lookup_cik(T)
    if not hit:
        raise ValueError(f"{T} not found in SEC's ticker list.")
    cik, sec_name = hit

    sub = _sec_get(f"https://data.sec.gov/submissions/CIK{cik}.json")
    con = _db()
    cur = con.cursor()
    cutoff = (date.today() - timedelta(days=int(365.25 * YEARS_KEPT))).isoformat()
    now = _now()

    # company row
    exch = (sub.get("exchanges") or [None])[0]
    cur.execute("""INSERT INTO companies(ticker,name,jurisdiction,registry_id,exchange,sic,sic_description,
                   fiscal_year_end,entity_type,last_checked_at) VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ticker) DO UPDATE SET name=excluded.name, exchange=excluded.exchange,
                   sic=excluded.sic, sic_description=excluded.sic_description,
                   fiscal_year_end=excluded.fiscal_year_end, entity_type=excluded.entity_type,
                   last_checked_at=excluded.last_checked_at""",
                (T, sub.get("name") or sec_name, "US", cik, exch, sub.get("sic"), sub.get("sicDescription"),
                 sub.get("fiscalYearEnd"), sub.get("entityType"), _now()))

    fa, latest, read, facts_added = _load_cik(T, cik, sub, cur, con, cutoff, now)
    filings_added = fa

    # predecessor filers (e.g. a new holding company took over the ticker): their history is
    # stored under the same ticker, each fact and filing keeping the CIK that actually filed it
    pred_notes = []
    for pcik, must_contain in PREDECESSORS.get(T, []):
        try:
            psub = _sec_get(f"https://data.sec.gov/submissions/CIK{pcik}.json")
            pname = (psub.get("name") or "")
            if must_contain.upper() not in pname.upper():
                pred_notes.append(f"predecessor {pcik} skipped: name '{pname}' does not match")
                continue
            pfa, platest, pread, pfacts = _load_cik(T, pcik, psub, cur, con, cutoff, now)
            filings_added += pfa; read += pread; facts_added += pfacts
            pred_notes.append(f"predecessor {pcik} ({pname}): {pfacts} facts, {pfa} filings")
        except Exception as e:
            pred_notes.append(f"predecessor {pcik} failed: {str(e)[:120]}")

    cur.execute("UPDATE companies SET last_ingested_at=?, latest_filing_date=?, notes=? WHERE ticker=?",
                (now, latest, "; ".join(pred_notes) or None, T))
    cur.execute("""INSERT INTO ingest_log(ticker,started_at,finished_at,facts_added,filings_added,status,detail)
                   VALUES(?,?,?,?,?,?,?)""", (T, started, _now(), facts_added, filings_added, "ok",
                                              f"{read} facts read in window. " + "; ".join(pred_notes)))
    con.commit()
    con.close()
    return {"ticker": T, "cik": cik, "facts_read": read, "facts_added": facts_added,
            "filings_added": filings_added, "latest_filing": latest, "predecessors": pred_notes}


def _load_cik(T, cik, sub, cur, con, cutoff, now):
    """Filings list + all tagged facts for ONE filer (CIK), stored under ticker T. Append only."""
    # the "recent" block holds the latest ~1,000 filings; companies with many insider filings
    # (Form 4) need the older pages too to cover the 7-year window
    blocks = [(sub.get("filings") or {}).get("recent") or {}]
    for f in (sub.get("filings") or {}).get("files") or []:
        if (f.get("filingTo") or "9999") >= cutoff and f.get("name"):
            try:
                blocks.append(_sec_get(f"https://data.sec.gov/submissions/{f['name']}"))
            except Exception as e:
                print(f"[FILINGS] {T}: older filings page {f.get('name')} failed: {e}", flush=True)
    filings_added, latest = 0, None
    for rec in blocks:
        n = len(rec.get("accessionNumber", []))
        for i in range(n):
            form = rec["form"][i]
            if form not in FORMS_KEPT:
                continue
            accn, filed = rec["accessionNumber"][i], rec["filingDate"][i]
            pdoc = (rec.get("primaryDocument") or [None] * n)[i]
            url, idx = filing_urls(cik, accn, pdoc)
            cur.execute("""INSERT OR IGNORE INTO filings(accession_no,ticker,form,period_end,filed_date,primary_doc,
                           url,index_url,is_xbrl,cik) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (accn, T, form, (rec.get("reportDate") or [None] * n)[i], filed, pdoc, url, idx,
                         int(bool((rec.get("isXBRL") or [0] * n)[i])), cik))
            filings_added += cur.rowcount
            latest = max(latest or filed, filed)

    facts = _sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json", timeout=60)
    rows = []
    for tax in TAXONOMIES:
        for tag, body in (facts.get("facts", {}).get(tax) or {}).items():
            for unit, items in (body.get("units") or {}).items():
                for it in items:
                    end = it.get("end")
                    if not end or end < cutoff or it.get("form") not in FORMS_KEPT:
                        continue
                    rows.append((T, tax, tag, unit, float(it["val"]), it.get("start"), end, "",
                                 it.get("fy"), it.get("fp"), it.get("form"), it.get("accn"),
                                 it.get("filed"), it.get("frame"), now, cik))
    before = con.total_changes
    cur.executemany("""INSERT OR IGNORE INTO facts_raw(ticker,taxonomy,tag,unit,value,period_start,period_end,
                       dimensions,fy,fp,form,accession_no,filed_date,frame,ingested_at,cik)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    return filings_added, latest, len(rows), con.total_changes - before


def _worker():
    while True:
        with _lock:
            if not _state["queue"]:
                _state.update(running=False, current=None, finished=_now())
                return
            t = _state["queue"].pop(0)
            _state["current"] = t
        try:
            res = ingest(t)
            with _lock:
                _state["done"].append(res)
        except Exception as e:
            print(f"[FILINGS] {t}: {e}\n{traceback.format_exc()}", flush=True)
            with _lock:
                _state["errors"][t] = str(e)[:300]
            try:
                con = _db()
                con.execute("INSERT INTO ingest_log(ticker,started_at,finished_at,status,detail) VALUES(?,?,?,?,?)",
                            (t, _now(), _now(), "error", str(e)[:300]))
                con.commit(); con.close()
            except Exception:
                pass


def start_ingest(tickers: list) -> dict:
    tickers = [t.upper().strip() for t in tickers if t and t.strip()]
    with _lock:
        for t in tickers:
            if t not in _state["queue"] and t != _state["current"]:
                _state["queue"].append(t)
        if _state["running"]:
            return {"status": "queued", "queue": list(_state["queue"])}
        _state.update(running=True, done=[], errors={}, started=_now(), finished=None)
    threading.Thread(target=_worker, daemon=True).start()
    return {"status": "started", "queue": tickers}


def status() -> dict:
    with _lock:
        s = {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v) for k, v in _state.items()}
    try:
        init_db()
        con = _db()
        s["db"] = {"companies": con.execute("SELECT COUNT(*) FROM companies").fetchone()[0],
                   "filings": con.execute("SELECT COUNT(*) FROM filings").fetchone()[0],
                   "facts": con.execute("SELECT COUNT(*) FROM facts_raw").fetchone()[0]}
        con.close()
    except Exception as e:
        s["db"] = {"error": str(e)[:200]}
    return s


# ── read-back for checking (no calculations yet) ────────────────────────────────
def raw_summary(ticker: str, tag: str = None, limit: int = 40) -> dict:
    T = ticker.upper().strip()
    init_db()
    con = _db()
    co = con.execute("SELECT * FROM companies WHERE ticker=?", (T,)).fetchone()
    if not co:
        con.close()
        return {"ticker": T, "ingested": False}
    out = {"ticker": T, "ingested": True, "company": dict(co)}
    out["filings"] = [dict(r) for r in con.execute(
        "SELECT form, period_end, filed_date, accession_no, url FROM filings WHERE ticker=? "
        "AND form IN ('10-K','10-K/A','20-F','20-F/A','40-F') ORDER BY filed_date DESC LIMIT 8", (T,))]
    out["counts"] = {
        "filings": con.execute("SELECT COUNT(*) FROM filings WHERE ticker=?", (T,)).fetchone()[0],
        "facts": con.execute("SELECT COUNT(*) FROM facts_raw WHERE ticker=?", (T,)).fetchone()[0],
        "tags": con.execute("SELECT COUNT(DISTINCT tag) FROM facts_raw WHERE ticker=?", (T,)).fetchone()[0],
        "by_taxonomy": {r[0]: r[1] for r in con.execute(
            "SELECT taxonomy, COUNT(*) FROM facts_raw WHERE ticker=? GROUP BY taxonomy", (T,))},
        "by_filer": {r[0]: r[1] for r in con.execute(
            "SELECT IFNULL(cik,'?'), COUNT(*) FROM facts_raw WHERE ticker=? GROUP BY cik", (T,))}}
    n_annual = con.execute("SELECT COUNT(DISTINCT period_end) FROM filings WHERE ticker=? AND form IN "
                           "('10-K','20-F','40-F','10-KT')", (T,)).fetchone()[0]
    out["counts"]["annual_reports"] = n_annual
    if n_annual < 5:
        out["history_warning"] = (f"Only {n_annual} annual report(s) found. The company may be newly listed, "
                                  "or its history may sit under a predecessor filer (see PREDECESSORS).")
    if tag:
        cik = co["registry_id"]
        rows = con.execute(
            "SELECT f.*, fl.url AS doc_url FROM facts_raw f LEFT JOIN filings fl ON fl.accession_no=f.accession_no "
            "WHERE f.ticker=? AND f.tag=? ORDER BY f.period_end DESC, f.filed_date ASC LIMIT ?", (T, tag, limit)).fetchall()
        out["tag"] = tag
        out["facts"] = [{"value": r["value"], "unit": r["unit"], "start": r["period_start"], "end": r["period_end"],
                         "fy": r["fy"], "fp": r["fp"], "form": r["form"], "filed": r["filed_date"],
                         "accession_no": r["accession_no"],
                         "source": r["doc_url"] or filing_urls(cik, r["accession_no"])[1]} for r in rows]
    else:
        out["top_tags"] = [{"tag": r[0], "facts": r[1]} for r in con.execute(
            "SELECT tag, COUNT(*) c FROM facts_raw WHERE ticker=? AND taxonomy!='dei' GROUP BY tag "
            "ORDER BY c DESC LIMIT 25", (T,))]
    con.close()
    return out
