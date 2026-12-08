"""Runs INSIDE the jobwatch-engine venv (not JobFinder's Python): scrape the engine's
non-Greenhouse/Lever/Ashby companies and print JSON to stdout.

JobFinder calls this through `jobfinder/engine.py`; it isn't meant to be run by hand,
but you can for debugging:

    echo '{"engine_dir": "../jobwatch-engine", "search": "intern", "companies": [...]}' \\
        | ../jobwatch-engine/.venv/bin/python jobfinder/engine_export.py

Why not just call `process_jobs_from_companies`? The engine is built to catch
*new* postings, so most of its scrapers only fetch the newest 20-30 jobs per company.
Here, where the board supports it, we call the engine's own lower-level functions
with a keyword search ("intern") and paging, so older internships aren't missed.
Anything that fails falls back to the engine's standard scrape (newest postings only).
The engine repo itself is never modified.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

# Boards whose scrapers report the real posting date (the others use "today").
REAL_DATE_BOARDS = {"ORACLE", "AMAZON", "SMARTRECRUITERS", "LEVER"}
# Workday answers python-requests' default User-Agent with HTTP 429; an honest, descriptive one works.
HEADERS = {"User-Agent": "JobFinder/1.0 (personal internship tracker)", "Accept": "application/json"}


def _workday(eng, c, search, max_pages):
    # Called with plain `requests`, not the engine's client: its 60-second waits on HTTP 429
    # can stall a run for half an hour. Here a 429 just ends this company's paging.
    import requests
    from jobwatch.scrapers import workday_util as wd
    url = c["api_config"]["url"]
    headers = dict(HEADERS, **{"Content-Type": "application/json"})
    jobs, offset, total = [], 0, 0
    for _ in range(max_pages):
        body = {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": search}
        r = requests.post(url, json=body, headers=headers, timeout=20)
        if r.status_code == 429:
            if not jobs:
                raise RuntimeError("HTTP 429 rate-limited")
            break  # keep the pages we already have
        r.raise_for_status()
        data = r.json()
        total = total or data.get("total") or 0  # Workday only sends the total on page 1
        page = wd.extract_jobs(data, c["company_id"], c["company_job_url"])
        jobs += page
        offset += 20
        # Results are relevance-sorted: once a page has no matching titles, the rest are
        # postings that only mention the word in their description.
        if not page or offset >= total or not any(search.lower() in j.job_title.lower() for j in page):
            break
        time.sleep(1)  # be gentle; Workday rate-limits quickly
    # Workday's detail endpoint: <api url minus /jobs><externalPath>
    detail_base = url.rstrip("/")[:-len("/jobs")] if url.rstrip("/").endswith("/jobs") else ""
    return jobs, {j.job_id: detail_base + j.job_id for j in jobs} if detail_base else {}


def _oracle(eng, c, search, max_pages):
    # Oracle's keyword finder parameter is ignored by these sites, so page through the newest
    # postings (sorted by posting date) and let JobFinder's filters pick the internships.
    from urllib.parse import urlparse
    from jobwatch.scrapers import oraclecloud_util as oc
    from jobwatch.scrapers.client import request_json
    url = re.sub(r",?offset=\d+", "", re.sub(r"limit=\d+", "limit=100", c["api_config"]["url"]))
    parsed = urlparse(url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    jobs = []
    for page in range(max_pages):
        page_url = url.replace("limit=100", f"limit=100,offset={page * 100}", 1)
        data = request_json("GET", page_url, headers=HEADERS, timeout=30)
        found = oc.extract_jobs(data, c["company_id"], base)
        jobs += found
        total = ((data.get("items") or [{}])[0].get("TotalJobsCount") or 0) if isinstance(data, dict) else 0
        if not found or (page + 1) * 100 >= total:
            break
    return jobs, {}


def _amazon(eng, c, search, max_pages):
    from jobwatch.scrapers.client import request_json
    from jobwatch.scrapers.custom_scrapers.amazon import amazon_scraper as az
    jobs, offset = [], 0
    for _ in range(max_pages):
        params = dict(az.API_PARAMS, base_query=search, result_limit=100, offset=offset)
        data = request_json("GET", az.API_URL, params=params,
                            headers=dict(HEADERS, **{"Accept-Encoding": "identity"}), timeout=20)
        page = az.extract_jobs(data, c["company_id"])
        jobs += page
        offset += 100
        if not page or offset >= (data.get("hits") or 0):
            break
    return jobs, {}


def _ibm(eng, c, search, max_pages):
    from jobwatch.scrapers.client import request_json
    from jobwatch.scrapers.custom_scrapers.ibm import ibm_scraper as ibm
    payload = copy.deepcopy(ibm.API_PAYLOAD)
    payload["size"] = 100
    # The free-text "sm" field is ignored; a title match in the query works.
    payload["query"] = {"bool": {"must": [{"multi_match": {"query": search, "fields": ["title"]}}]}}
    data = request_json("POST", ibm.API_URL, json=payload,
                        headers=dict(HEADERS, **{"Content-Type": "application/json"}), timeout=20)
    return ibm.extract_jobs(data, c["company_id"]), {}


def _smartrecruiters(eng, c, search, max_pages):
    from jobwatch.scrapers import smartrecruiters_util as sr
    cfg = dict(c["api_config"])
    sep = "&" if "?" in cfg["url"] else "?"
    cfg["url"] = re.sub(r"limit=\d+", "limit=100", cfg["url"]) + f"{sep}q={search}"
    return sr.get_smartrecruiters_jobs(cfg, c["company_id"], c["company_name"]), {}


SEARCHERS = {"WORKDAY": _workday, "ORACLE": _oracle, "AMAZON": _amazon, "IBM": _ibm,
             "SMARTRECRUITERS": _smartrecruiters}


def main() -> None:
    req = json.load(sys.stdin)
    real_stdout = sys.stdout
    # The engine's HTTP client prints a cURL line per request: discard those so stdout carries
    # only the JSON lines. Progress lines go to stderr, which JobFinder shows live.
    lock = threading.Lock()

    def emit(rows: list[dict], errs: list[str]) -> None:
        # One JSON line per company, flushed right away, so a timeout keeps what's done.
        with lock:
            real_stdout.write(json.dumps({"jobs": rows, "errors": errs}) + "\n")
            real_stdout.flush()

    with open(os.devnull, "w") as devnull, contextlib.redirect_stdout(devnull):
        scrape(req, emit)


def scrape(req: dict, emit) -> None:
    sys.path.insert(0, req["engine_dir"])
    import jobwatch  # noqa: F401  (fails loudly if the engine isn't importable)
    from jobwatch import CompanyConfig
    from jobwatch.helpers.mapper import api_mapper

    search, max_pages = req.get("search", "intern"), int(req.get("max_pages", 10))

    def one(c: dict) -> tuple[list[dict], list[str]]:
        c = dict(c, company_id=c.get("company_id", c.get("id", 0)))  # companies.json calls it "id"
        board = c["job_board_type"].upper()
        t0 = time.time()
        detail, note, errs = {}, "search", []
        try:
            if board in SEARCHERS and search:
                found, detail = SEARCHERS[board](None, c, search, max_pages)
            else:
                raise LookupError("no keyword search for this board")
        except Exception as e:  # fall back to the engine's normal scrape (newest postings)
            if "429" in str(e)[:60] or getattr(e, "status_code", None) == 429:
                return [], [f"{c['company_name']} ({board}): rate-limited (HTTP 429), skipped this run"]
            note = "standard" if isinstance(e, LookupError) else f"fallback ({type(e).__name__}: {str(e)[:120]})"
            try:
                found = api_mapper(CompanyConfig(
                    company_id=c["company_id"], company_name=c["company_name"],
                    company_job_url=c["company_job_url"], job_board_type=board,
                    api_config=c["api_config"]))
            except Exception as e2:
                return [], [f"{c['company_name']} ({board}): {str(e2)[:200]}"]
        print(f"[engine] {c['company_name']} ({board}): {len(found)} postings, {note}, "
              f"{time.time() - t0:.1f}s", file=sys.__stderr__)
        if note.startswith("fallback"):
            errs.append(f"{c['company_name']} ({board}): intern search failed, used newest postings only — {note}")
        rows = []
        for j in found:
            jd = j.job_date.isoformat() if isinstance(j.job_date, date) else ""
            rows.append({
                "board": board, "company": c["company_name"], "job_id": j.job_id,
                "title": j.job_title or "", "url": j.job_posting_url, "location": j.location or "",
                "posted": jd if board in REAL_DATE_BOARDS else "",
                "detail_url": detail.get(j.job_id, ""),
            })
        return rows, errs

    # One worker per board type (different hosts in parallel); a board's companies run in
    # order so one site isn't hit concurrently.
    groups: dict[str, list[dict]] = {}
    for c in req["companies"]:
        groups.setdefault(c["job_board_type"].upper(), []).append(c)
    def run_group(cs: list[dict]) -> None:
        for c in cs:
            try:
                emit(*one(c))
            except Exception as e:  # never let one company kill the run
                emit([], [f"{c.get('company_name')}: {type(e).__name__}: {str(e)[:200]}"])

    with ThreadPoolExecutor(max_workers=max(1, len(groups))) as ex:
        list(ex.map(run_group, groups.values()))


if __name__ == "__main__":
    main()
