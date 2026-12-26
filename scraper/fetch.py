"""
Aransas County TX foreclosure lead scraper v0.1  (Rockport / Port Aransas / Fulton / Aransas Pass edge)

Source 1: Aransas County Clerk "Self-Service Web" (Tyler), search DOCSEARCH613S1
          "Public Notices, Notice of Foreclosure" -- document type NOTICE OF FORECLOSURE.
          The index lists, per notice: recording date + every party name (borrower(s),
          lender / MERS nominee / servicer, substitute trustees). There is NO street
          address, instrument number or sale date in the index, so:
            * sale date  = first Tuesday of the first month that is >= 21 days after the
                           recording date (Texas Prop. Code 51.002 posting rule; the clerk's
                           own foreclosure page says sales are the first Tuesday).
            * borrowers  = personal-name parties that are not lenders/servicers and do not
                           recur across many notices (recurring names are substitute trustees).
Source 2: Aransas CAD eSearch (esearch.aransascad.org, same BIS platform as San Patricio/
          Wilson CAD) -- owner-name lookup -> situs address, property id, value. Accepted only
          when the match is unambiguous.

The portal shows a clerk disclaimer (public-service / hold-harmless). The user approved
accepting it on 2026-12-03; this scraper clicks "I Accept" once per browser session.

Output: dashboard/records.json (same field names as the other county repos).
"""
import json
import logging
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from removed import drop_removed   # only drops leads the user asked to remove

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

PORTAL = "https://aransascountytx-web.tylerhost.net/web"
SEARCH_URL = f"{PORTAL}/search/DOCSEARCH613S1"
CAD_URL = "https://esearch.aransascad.org/"
RECORDS_PATH = Path("dashboard/records.json")
LOOKBACK_DAYS = 400          # long window so recurring trustee names are recognised
TRUSTEE_MIN_NOTICES = 3      # a personal name on >= this many notices = substitute trustee

LENDER_RE = re.compile(
    r"\b(MORTGAGE|BANK|LOAN|LOANS|LENDING|FINANCIAL|FINANCE|CREDIT UNION|SERVIC|FUNDING|MERS|NOM|BY NOM|LLC|LLP|PLLC|"
    r"LP|INC|CORP|CORPORATION|ASSOCIATION|N\.?A\.?|FSB|HOLDINGS|TRUST|CAPITAL|GROUP|LAW|FIRM|DEFAULT|ABSTRACT|"
    r"TRUSTEES|COMPANY|HOMESIDE|AUCTION|MAC|MIDFIRST|PENNYMAC|ROCKET|LAKEVIEW|GUILD|PNC|UMB)\b", re.I)
SKIP_ENTITY_RE = re.compile(r"LAND SERVICES|ABSTRACTS|PRESTIGE|F-T SERVICE|HUGHES WATTERS|MARINOSCI|MCCARTHY|AUCTION\.COM", re.I)
SUFFIX_RE = re.compile(r"\b(JR|SR|II|III|IV)\.?$", re.I)


def get_driver():
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1280,1600")
    opts.add_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
    return webdriver.Chrome(options=opts)


# ---- sale date ---------------------------------------------------------------
def first_tuesday(y, m):
    d = date(y, m, 1)
    return d + timedelta(days=(1 - d.weekday()) % 7)


def sale_date_for(rec_date):
    """First Tuesday of a month that falls at least 21 days after the recording date."""
    earliest = rec_date + timedelta(days=21)
    y, m = earliest.year, earliest.month
    for _ in range(3):
        t = first_tuesday(y, m)
        if t >= earliest:
            return t
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return None


# ---- portal ------------------------------------------------------------------
def open_notice_search(drv):
    drv.get(SEARCH_URL)
    time.sleep(3)
    if "disclaimer" in drv.current_url:
        for b in drv.find_elements(By.CSS_SELECTOR, "button"):
            if b.text.strip() == "I Accept":
                drv.execute_script("arguments[0].click();", b)
                break
        time.sleep(3)
        drv.get(SEARCH_URL)
        time.sleep(3)


def run_search(drv, start, end):
    inputs = []
    for _ in range(20):
        inputs = [i for i in drv.find_elements(By.CSS_SELECTOR, "input[placeholder='mm/dd/yyyy']") if i.is_displayed()]
        if len(inputs) >= 2:
            break
        time.sleep(1)
    if len(inputs) < 2:
        body = drv.find_element(By.TAG_NAME, "body").text[:500].replace(chr(10), " | ")
        log.error(f"date inputs not found. url={drv.current_url} title={drv.title!r} body={body!r}")
        raise RuntimeError("date inputs not found")
    for el, val in zip(inputs[:2], (start.strftime("%m/%d/%Y"), end.strftime("%m/%d/%Y"))):
        el.click()
        el.send_keys(val)
    btn = next(b for b in drv.find_elements(By.CSS_SELECTOR, "button, a") if b.text.strip() == "Search" and b.is_displayed())
    drv.execute_script("arguments[0].click();", btn)
    for _ in range(40):
        time.sleep(1)
        if "Showing page" in drv.find_element(By.TAG_NAME, "body").text:
            return
    raise RuntimeError("search did not return")


ROWS_JS = """
return Array.from(document.querySelectorAll('li.ss-search-row')).map(li => {
  const av = li.querySelector('.ss-facet-avatar');
  const lines = li.innerText.split('\\n').map(s => s.trim()).filter(Boolean);
  const gi = lines.findIndex(l => l.startsWith('Grantor/Party 1'));
  const ge = lines.findIndex(l => l.startsWith('Grantee/Party 2'));
  const rd = lines.findIndex(l => l === 'Recording Date');
  return {docid: li.getAttribute('data-documentid'), kind: av ? av.textContent.trim() : '',
          recorded: rd >= 0 ? lines[rd + 1] : '', grantors: gi >= 0 ? lines.slice(gi + 1, ge >= 0 ? ge : undefined) : [],
          grantees: ge >= 0 ? lines.slice(ge + 1) : []};
});
"""


def collect_rows(drv):
    rows, seen, page = [], set(), 1
    while True:
        added = 0
        for r in drv.execute_script(ROWS_JS):
            if r["docid"] not in seen:
                seen.add(r["docid"])
                rows.append(r)
                added += 1
        if page > 1 and not added:
            break                      # "Next" produced nothing new -- done
        body = drv.find_element(By.TAG_NAME, "body").text
        m = re.search(r"Page (\d+) of (\d+)", body)
        if not m or int(m.group(1)) >= int(m.group(2)) or page >= 30:
            break
        nxt = [a for a in drv.find_elements(By.CSS_SELECTOR, "a, button") if a.text.strip() == "Next" and a.is_displayed()]
        if not nxt:
            break
        drv.execute_script("arguments[0].click();", nxt[0])
        page += 1
        time.sleep(4)
    log.info(f"Portal rows collected: {len(rows)} over {page} page(s)")
    return rows


# ---- party classification -------------------------------------------------------
def base_name(n):
    """Drop the index's ' ET AL' / ' IN RE' / ' BY NOM' tails: 'MENDOZA SANDRA ET AL' -> 'MENDOZA SANDRA'."""
    return re.sub(r"\s+(ET AL|IN RE|BY NOM).*$", "", n.strip(), flags=re.I)


def name_key(n):
    return re.sub(r"[^A-Z ]", "", base_name(n).upper()).strip()


def classify(rows):
    """Return per-notice (borrowers, lenders, trustees) using cross-notice frequency."""
    freq = Counter()
    for r in rows:
        if r["kind"] != "N":
            continue
        for p in set(name_key(x) for x in r["grantors"]):
            freq[p] += 1
    out = {}
    for r in rows:
        if r["kind"] != "N":
            continue
        borrowers, lenders, trustees = [], [], []
        for raw in r["grantors"]:
            k = name_key(raw)
            if not k:
                continue
            if LENDER_RE.search(raw) or SKIP_ENTITY_RE.search(raw):
                (trustees if SKIP_ENTITY_RE.search(raw) else lenders).append(base_name(raw).title())
            elif freq[k] >= TRUSTEE_MIN_NOTICES:
                trustees.append(base_name(raw).title())
            else:
                borrowers.append(base_name(raw))
        out[r["docid"]] = (borrowers, lenders, trustees)
    return out


# ---- CAD owner lookup ----------------------------------------------------------------
def cad_lookup(drv, last_first):
    """Owner-name search on Aransas CAD eSearch. Returns list of row-lists (may be empty)."""
    from selenium.webdriver.support.ui import WebDriverWait
    drv.get(CAD_URL)
    time.sleep(2)
    drv.execute_script("const a=Array.from(document.querySelectorAll('a')).find(a=>a.textContent.trim()==='Advanced'); if(a) a.click();")
    time.sleep(1)
    drv.execute_script(
        """
        function setVal(el, v){const s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
          s.call(el,v); el.dispatchEvent(new Event('input',{bubbles:true})); el.dispatchEvent(new Event('change',{bubbles:true}));}
        const el=document.querySelector('input[name="OwnerName"]'); if(el) setVal(el, arguments[0]);
        document.dispatchEvent(new MouseEvent('mousemove',{bubbles:true,clientX:100,clientY:100}));
        """, last_first)
    time.sleep(0.5)
    drv.execute_script("if (typeof AdvancedSearch === 'function') AdvancedSearch();")
    try:
        WebDriverWait(drv, 25).until(lambda d: "/search/result" in d.current_url)
    except Exception:
        return []
    time.sleep(2)
    return drv.execute_script(
        """const t=document.querySelector('table'); if(!t) return [];
           return Array.from(t.querySelectorAll('tbody tr')).filter(tr=>tr.querySelectorAll('td').length>0)
             .map(tr=>Array.from(tr.querySelectorAll('td')).map(td=>td.innerText.trim()));""") or []


def to_last_first(raw):
    """'KELLEY MARK S' -> 'KELLEY MARK' (CAD wants Last First; drop middle initial / suffix)."""
    toks = [t for t in re.sub(r"[^A-Za-z ]", " ", raw).split() if not SUFFIX_RE.match(t)]
    return " ".join(toks[:2])


def parse_cad_row(row):
    # Property ID, Year, Geo ID, Nbrhd, Type, Owner Name, Owner ID, Situs Address, Legal, Value, ...
    g = lambda i: row[i].strip() if len(row) > i else ""
    return {"prop_id": g(0), "type": g(4), "owner": g(5), "situs": g(7), "legal": g(8),
            "value": re.sub(r"[^0-9]", "", g(9))}


def enrich_from_cad(drv, rec, borrowers):
    best = None
    for b in borrowers[:3]:
        q = to_last_first(b)
        if len(q.split()) < 2:
            continue
        rows = [parse_cad_row(r) for r in cad_lookup(drv, q)]
        rows = [r for r in rows if r["type"].upper().startswith("R") or not r["type"]]   # Real property
        time.sleep(1.5)
        if len(rows) == 1:
            best = rows[0]
            break
        if len(rows) > 1:                 # try to disambiguate by the co-borrower being on the same account
            others = [to_last_first(x).split()[1].upper() for x in borrowers if x != b and len(to_last_first(x).split()) == 2]
            hits = [r for r in rows if any(o in r["owner"].upper() for o in others)]
            if len(hits) == 1:
                best = hits[0]
                break
    if not best:
        return False
    rec["prop_id"] = best["prop_id"]
    rec["owner"] = best["owner"].title()
    if best["value"]:
        rec["appraised_value"] = best["value"]
    m = re.match(r"(.+?)\s*(?:\n|,)\s*([A-Za-z .]+?),?\s+(?:TX|TEXAS)\s*(\d{5})?", best["situs"], re.S)
    rec["address"] = re.sub(r"\s+", " ", best["situs"]).strip()
    if m:
        rec["city"] = m.group(2).title()
        rec["zip"] = m.group(3) or ""
    rec["legal_desc"] = best["legal"]
    rec["enrich_source"] = "ARANSASCAD:owner"
    return True


# ---- main ------------------------------------------------------------------------
def main():
    run_ts = datetime.now(timezone.utc).isoformat()
    existing = {}
    if RECORDS_PATH.exists():
        for r in json.loads(RECORDS_PATH.read_text(encoding="utf-8")):
            existing[r["doc_number"]] = r
    today = date.today()
    drv = get_driver()
    try:
        open_notice_search(drv)
        run_search(drv, today - timedelta(days=LOOKBACK_DAYS), today)
        rows = collect_rows(drv)
        parties = classify(rows)
        out = dict(existing)
        n_new = 0
        for r in rows:
            if r["kind"] != "N":
                continue
            try:
                rec_dt = datetime.strptime(r["recorded"].split()[0], "%m/%d/%Y").date()
            except Exception:
                continue
            sale = sale_date_for(rec_dt)
            if not sale or sale < today:
                continue                      # past sale -- not a lead
            borrowers, lenders, trustees = parties[r["docid"]]
            rec = out.get(r["docid"]) or {
                "doc_number": r["docid"], "county": "aransas", "type": "NOF", "source": "tyler-selfservice",
                "owner": "", "address": "", "city": "", "zip": "", "date_filed": rec_dt.strftime("%m/%Y"),
                "legal_desc": "", "ghl_tag": "aransas_lead", "dash_dispo": "new", "ghl_pushed": False, "ghl_id": "",
                "duplicate": False, "run_ts": run_ts, "is_new": True, "flags": ["NEW"],
            }
            n_new += r["docid"] not in existing
            rec["recorded"] = r["recorded"]
            rec["sale_date"] = sale.strftime("%m/%d/%Y")
            rec["days_until_sale"] = (sale - today).days
            rec["borrowers"] = [b.title() for b in borrowers]
            _tidy = lambda xs: ", ".join(re.sub(r"\s+(Et Al|In Re|By Nom)\b.*$", "", x, flags=re.I) for x in xs[:3])
            rec["lender"] = _tidy(lenders)
            rec["trustee"] = _tidy(trustees)
            if not rec["owner"] and borrowers:
                rec["owner"] = " & ".join(b.title() for b in borrowers[:2])
            out[r["docid"]] = rec
        log.info(f"{n_new} new future-sale notices; {len(out)} total")
        # owner/address from CAD for records still lacking an address
        looked = hits = 0
        for rec in out.values():
            if rec.get("address") or not rec.get("borrowers") or looked >= 40:
                continue
            looked += 1
            if enrich_from_cad(drv, rec, rec["borrowers"]):
                hits += 1
        log.info(f"CAD lookups: {hits}/{looked} matched")
    finally:
        drv.quit()
    for x in out.values():                # records not re-seen this run would keep an old countdown
        if x.get("sale_date"):
            x["days_until_sale"] = (datetime.strptime(x["sale_date"], "%m/%d/%Y").date() - today).days
    final = drop_removed(sorted(out.values(), key=lambda x: (x.get("days_until_sale") is None, x.get("days_until_sale") or 0)))
    RECORDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RECORDS_PATH.write_text(json.dumps(final, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info(f"wrote {len(final)} records to {RECORDS_PATH}")


if __name__ == "__main__":
    main()
