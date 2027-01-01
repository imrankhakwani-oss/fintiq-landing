"""
Face statements from each annual filing's own XBRL files (code only, no AI).

For every 10-K / 20-F in the 5-year window this reads three files from the filing folder:
  instance (*_htm.xml or the .xml instance)  → every tagged value, including company-specific
                                               (extension) items that SEC's summary data leaves out
  presentation linkbase (*_pre.xml)          → the order of lines on the face of each statement
  label linkbase (*_lab.xml)                 → the company's own wording for each line
and stores the balance sheet, income statement and cash flow statement exactly as presented:
  face_items(accession_no, statement, seq, concept, label, depth, period_end, value)

fin_statements.py then itemises each residual "Other" line from these face items and reconciles it.
"""
import re, threading, traceback
import xml.etree.ElementTree as ET

import filings_engine as fe

XL = "{http://www.w3.org/1999/xlink}"
_state = {"running": False, "queue": [], "current": None, "done": [], "errors": {}}
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS face_items (
  accession_no TEXT, statement TEXT, seq INTEGER, concept TEXT, label TEXT, depth INTEGER,
  period_end TEXT, value REAL, sign INTEGER DEFAULT 1, PRIMARY KEY (accession_no, statement, seq, period_end));
CREATE TABLE IF NOT EXISTS face_done (
  accession_no TEXT PRIMARY KEY, ticker TEXT, status TEXT, detail TEXT, done_at TEXT);
"""

STATEMENT_ROLES = {   # words in the presentation role URI that identify each primary statement
    "BS": ("BALANCESHEET", "FINANCIALPOSITION", "FINANCIALCONDITION", "STATEMENTOFCONDITION"),
    "IS": ("STATEMENTSOFOPERATIONS", "STATEMENTOFOPERATIONS", "INCOMESTATEMENT", "STATEMENTSOFINCOME",
           "STATEMENTOFINCOME", "STATEMENTSOFEARNINGS", "STATEMENTOFEARNINGS", "PROFITORLOSS",
           "COMPREHENSIVEINCOME"),
    "CF": ("CASHFLOW",),
}


def init():
    fe.init_db()
    con = fe._db()
    con.executescript(SCHEMA)
    con.commit()
    con.close()


def _get_text(url):
    import requests, time
    wait = fe.SEC_GAP - (time.time() - fe._last_sec_call[0])
    if wait > 0:
        time.sleep(wait)
    fe._last_sec_call[0] = time.time()
    r = requests.get(url, headers={"User-Agent": fe.UA}, timeout=60)
    r.raise_for_status()
    return r.content


def _files(cik, accn):
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accn.replace('-', '')}"
    idx = fe._sec_get(base + "/index.json")
    names = [i["name"] for i in (idx.get("directory") or {}).get("item", [])]
    inst = next((n for n in names if n.endswith("_htm.xml")), None)
    if not inst:
        inst = next((n for n in names if n.endswith(".xml") and not re.search(r"_(cal|def|lab|pre)\.xml$", n)
                     and n not in ("FilingSummary.xml",) and not n.startswith("R")), None)
    pre = next((n for n in names if n.endswith("_pre.xml")), None)
    lab = next((n for n in names if n.endswith("_lab.xml")), None)
    # some filers embed the linkbases inside the taxonomy schema (.xsd) instead of separate files
    xsd = next((n for n in names if n.endswith(".xsd")), None)
    return base, inst, pre or xsd, lab or xsd


def _concept_id(uri, local, prefixes):
    p = prefixes.get(uri)
    if not p:
        p = "us-gaap" if "fasb.org/us-gaap" in uri else ("ifrs-full" if "xbrl.ifrs.org" in uri else "ext")
    return f"{p}_{local}"


def parse_instance(raw, with_units=False):
    """→ {concept_id: [(start, end, value)]} for contexts WITHOUT dimensions (face values).
    with_units=True → values are (start, end, value, unit) with unit as 'USD', 'shares', 'USD/shares'."""
    import io
    prefixes, contexts, facts, units = {}, {}, {}, {}
    for ev, el in ET.iterparse(io.BytesIO(raw), events=("start-ns", "end")):
        if ev == "start-ns":
            pfx, uri = el
            if pfx and uri not in prefixes:
                prefixes[uri] = pfx
            continue
        tag = el.tag
        if tag.endswith("}unit"):
            # simple unit (iso4217:USD, xbrli:shares) or a divide (numerator USD / denominator shares)
            ms = [m.text.split(":")[-1] for m in el.iter() if m.tag.endswith("}measure") and m.text]
            units[el.get("id")] = "/".join(ms) if len(ms) > 1 else (ms[0] if ms else "")
            el.clear()
            continue
        if tag.endswith("}context"):
            cid = el.get("id")
            seg = any(c.tag.endswith("}segment") or c.tag.endswith("}scenario") for c in el.iter())
            inst = el.find(".//{*}instant")
            st, en = el.find(".//{*}startDate"), el.find(".//{*}endDate")
            contexts[cid] = (None if inst is not None else (st.text.strip() if st is not None else None),
                             (inst.text.strip() if inst is not None else (en.text.strip() if en is not None else None)),
                             seg)
            el.clear()
        elif el.get("contextRef") and el.text and el.get("unitRef"):
            try:
                val = float(el.text.strip().replace(",", ""))
            except ValueError:
                continue
            if el.get("sign") == "-":
                val = -val
            uri, local = tag[1:].split("}", 1)
            facts.setdefault((uri, local), []).append((el.get("contextRef"), val, el.get("unitRef")))
    out = {}
    for (uri, local), items in facts.items():
        cid = _concept_id(uri, local, prefixes)
        for ctx, val, uref in items:
            c = contexts.get(ctx)
            if c and not c[2]:
                out.setdefault(cid, []).append((c[0], c[1], val, units.get(uref, "")) if with_units
                                               else (c[0], c[1], val))
    return out


def store_facts(ticker, accn, cik, values_u):
    """Add every non-dimensional fact of a filing we read ourselves to facts_raw (append only). This fills
    gaps in SEC's summary feed (e.g. a recent 20-F not yet in it) and adds company-specific items."""
    con = fe._db()
    f = con.execute("SELECT form, filed_date FROM filings WHERE accession_no=?", (accn,)).fetchone()
    form, filed = (f["form"], f["filed_date"]) if f else (None, None)
    rows, now = [], fe._now()
    for cid, items in values_u.items():
        prefix, local = cid.split("_", 1) if "_" in cid else ("ext", cid)
        tax = prefix if prefix in ("us-gaap", "ifrs-full", "dei") else prefix
        for st, en, val, unit in items:
            if not en:
                continue
            rows.append((ticker, tax, local, unit, val, st, en, "", None, None, form, accn, filed, None, now, cik))
    before = con.total_changes
    con.executemany("""INSERT OR IGNORE INTO facts_raw(ticker,taxonomy,tag,unit,value,period_start,period_end,
                       dimensions,fy,fp,form,accession_no,filed_date,frame,ingested_at,cik)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    added = con.total_changes - before
    con.commit()
    con.close()
    return added


def parse_labels(raw):
    root = ET.fromstring(raw)
    loc_to_concept, lab_text, arcs = {}, {}, []
    for link in root.iter():
        t = link.tag
        if t.endswith("}loc"):
            loc_to_concept[link.get(XL + "label")] = link.get(XL + "href", "").split("#")[-1]
        elif t.endswith("}label"):
            role = link.get(XL + "role", "")
            key = link.get(XL + "label")
            if role.endswith("/label") or role.endswith("/terseLabel"):
                lab_text.setdefault(key, {})[role.rsplit("/", 1)[-1]] = (link.text or "").strip()
        elif t.endswith("}labelArc"):
            arcs.append((link.get(XL + "from"), link.get(XL + "to")))
    out = {}
    for frm, to in arcs:
        c = loc_to_concept.get(frm)
        texts = lab_text.get(to)
        if c and texts:
            prev = out.get(c)
            best = texts.get("terseLabel") or texts.get("label")
            if not prev or "terseLabel" in texts:
                out[c] = best
    return out


def parse_presentation(raw):
    """→ {"BS"|"IS"|"CF": [(concept_id, depth, sign)] in face order}. sign = −1 where the company shows
    the line with a negated label (e.g. "Payments for ..." in the cash flow), else +1."""
    root = ET.fromstring(raw)
    cands = {}
    for link in root.iter():
        if not link.tag.endswith("}presentationLink"):
            continue
        role = (link.get(XL + "role") or "").upper().replace("_", "").replace("-", "")
        if any(w in role for w in ("PARENTHETICAL", "DETAIL", "TABLES", "POLICIES", "NARRATIVE")):
            continue
        stmt = next((s for s, words in STATEMENT_ROLES.items() if any(w in role for w in words)), None)
        if not stmt:
            continue
        # prefer the income statement proper over a separate statement of comprehensive income
        rank = 1 if (stmt == "IS" and "COMPREHENSIVE" in role and "OPERATIONS" not in role
                     and "EARNINGS" not in role) else 0
        if stmt in cands and cands[stmt][0] <= rank:
            continue
        locs, kids, has_parent, sign_of = {}, {}, set(), {}
        for el in link:
            if el.tag.endswith("}loc"):
                locs[el.get(XL + "label")] = el.get(XL + "href", "").split("#")[-1]
            elif el.tag.endswith("}presentationArc"):
                frm, to = el.get(XL + "from"), el.get(XL + "to")
                kids.setdefault(frm, []).append((float(el.get("order") or 0), to))
                has_parent.add(to)
                if (el.get("preferredLabel") or "").lower().endswith("negatedlabel") or \
                        "negated" in (el.get("preferredLabel") or "").lower():
                    sign_of[to] = -1
        roots = [k for k in kids if k not in has_parent]
        seq = []

        def walk(node, depth):
            seq.append((locs.get(node, node), depth, sign_of.get(node, 1)))
            for _, ch in sorted(kids.get(node, [])):
                walk(ch, depth + 1)
        for r in roots:
            walk(r, 0)
        cands[stmt] = (rank, seq)
    return {k: v[1] for k, v in cands.items()}


def extract(ticker, accn, cik, period_end):
    """Parse one annual filing's face statements and store them."""
    base, inst, pre, lab = _files(cik, accn)
    if not (inst and pre):
        raise ValueError(f"instance or presentation file not found (instance={inst}, pre={pre})")
    raw_inst = _get_text(f"{base}/{inst}")
    values = parse_instance(raw_inst)
    try:
        facts_added = store_facts(ticker, accn, cik, parse_instance(raw_inst, with_units=True))
    except Exception as e:
        facts_added = f"error: {str(e)[:80]}"
    pres = parse_presentation(_get_text(f"{base}/{pre}"))
    labels = parse_labels(_get_text(f"{base}/{lab}")) if lab else {}
    rows = []
    for stmt, seq in pres.items():
        for i, (cid, depth, sign) in enumerate(seq):
            vals = values.get(cid) or []
            kept = {}
            for st, en, v in vals:
                if stmt == "BS" and st is None:
                    kept[en] = v
                elif stmt != "BS" and st and 330 <= fe_days(st, en) <= 400:
                    kept[en] = v
            lab_text = labels.get(cid) or pretty(cid)
            if not kept:
                rows.append((accn, stmt, i, cid, lab_text, depth, "", None, sign))
            for en, v in kept.items():
                rows.append((accn, stmt, i, cid, lab_text, depth, en, v, sign))
    con = fe._db()
    con.execute("DELETE FROM face_items WHERE accession_no=?", (accn,))
    con.executemany("INSERT OR REPLACE INTO face_items VALUES(?,?,?,?,?,?,?,?,?)", rows)
    con.execute("INSERT OR REPLACE INTO face_done VALUES(?,?,?,?,?)",
                (accn, ticker, "ok", f"{len(rows)} rows; statements: {', '.join(pres)}", fe._now()))
    con.commit()
    con.close()
    return {"accession_no": accn, "period_end": period_end, "rows": len(rows), "statements": list(pres),
            "facts_added": facts_added}


def pretty(concept):
    """Readable fallback name when the label file has none: 'us-gaap_OtherAssetsCurrent' → 'Other assets current'."""
    local = concept.split("_", 1)[-1]
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", local).split()
    return " ".join([words[0]] + [w.lower() for w in words[1:]]) if words else concept


def fe_days(a, b):
    from datetime import date
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def annual_filings(ticker, n=6):
    con = fe._db()
    rows = con.execute(
        "SELECT accession_no, IFNULL(cik,(SELECT registry_id FROM companies WHERE ticker=?)) AS cik, period_end, form "
        "FROM filings WHERE ticker=? AND form IN ('10-K','20-F','40-F','10-KT') AND period_end IS NOT NULL "
        "ORDER BY period_end DESC, filed_date DESC", (ticker, ticker)).fetchall()
    con.close()
    seen, out = set(), []
    for r in rows:
        if r["period_end"] in seen:
            continue
        seen.add(r["period_end"])
        out.append(dict(r))
        if len(out) >= n:
            break
    return out


def run_ticker(ticker, force=False):
    init()
    T = ticker.upper()
    done = []
    con = fe._db()
    have = {r[0] for r in con.execute("SELECT accession_no FROM face_done WHERE ticker=? AND status='ok'", (T,))}
    con.close()
    for f in annual_filings(T):
        if f["accession_no"] in have and not force:
            continue
        try:
            done.append(extract(T, f["accession_no"], f["cik"], f["period_end"]))
        except Exception as e:
            con = fe._db()
            con.execute("INSERT OR REPLACE INTO face_done VALUES(?,?,?,?,?)",
                        (f["accession_no"], T, "error", str(e)[:300], fe._now()))
            con.commit(); con.close()
            done.append({"accession_no": f["accession_no"], "error": str(e)[:200]})
    return {"ticker": T, "filings": done}


def _worker(force):
    while True:
        with _lock:
            if not _state["queue"]:
                _state.update(running=False, current=None)
                return
            t = _state["queue"].pop(0)
            _state["current"] = t
        try:
            res = run_ticker(t, force)
            with _lock:
                _state["done"].append(res)
        except Exception as e:
            print(f"[FACE] {t}: {e}\n{traceback.format_exc()}", flush=True)
            with _lock:
                _state["errors"][t] = str(e)[:300]


def start(tickers, force=False):
    with _lock:
        for t in tickers:
            if t.upper() not in _state["queue"]:
                _state["queue"].append(t.upper())
        if _state["running"]:
            return {"status": "queued", "queue": list(_state["queue"])}
        _state.update(running=True, done=[], errors={})
    threading.Thread(target=_worker, args=(force,), daemon=True).start()
    return {"status": "started", "queue": list(tickers)}


def status():
    with _lock:
        return {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v) for k, v in _state.items()}


def face_for(ticker):
    """→ {statement: {period_end: [ {seq, concept, label, depth, value} ]}} using, for each period, the
    LATEST filing that presents it (restated figures win, as in the statements)."""
    init()
    con = fe._db()
    rows = con.execute(
        "SELECT fi.*, f.filed_date FROM face_items fi JOIN filings f ON f.accession_no=fi.accession_no "
        "WHERE f.ticker=? ORDER BY f.filed_date DESC", (ticker.upper(),)).fetchall()
    con.close()
    # For each (statement, period) use the LATEST filing that presents that period in full. A newer
    # filing can carry a few values for an older date (e.g. equity at the start of its equity
    # statement) without presenting that year's statement, so completeness is judged by how many
    # face lines have a value compared with the most complete filing for that period.
    counts, latest_filed = {}, {}
    for r in rows:
        if r["period_end"] and r["value"] is not None:
            k = (r["statement"], r["period_end"], r["accession_no"])
            counts[k] = counts.get(k, 0) + 1
            latest_filed[r["accession_no"]] = r["filed_date"]
    best = {}
    by_period = {}
    for (st, pe, acc), n in counts.items():
        by_period.setdefault((st, pe), []).append((acc, n))
    for key, lst in by_period.items():
        top = max(n for _, n in lst)
        full = [(latest_filed[a], a) for a, n in lst if n >= 0.8 * top]
        best[key] = max(full)[1]
    out = {}
    order = {}
    for r in rows:
        key = (r["statement"], r["period_end"])
        if r["period_end"] and best.get(key) == r["accession_no"]:
            out.setdefault(r["statement"], {}).setdefault(r["period_end"], []).append(
                {"seq": r["seq"], "concept": r["concept"], "label": r["label"], "depth": r["depth"], "value": r["value"],
                 "sign": r["sign"] or 1, "accession_no": r["accession_no"]})
    # full face order per accession (including concepts with no value in that period, e.g. totals of other years)
    for st in out.values():
        for pe in st:
            st[pe].sort(key=lambda x: x["seq"])
    return out
