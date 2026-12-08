"""Bridge to the jobwatch-engine repo (a separate clone, see [engine] in config.toml).

Two things come from the engine:

1. Its company list (`jobwatch/db/initial_data/companies.json`). Companies on Greenhouse,
   Lever or Ashby are fetched by JobFinder's own fetchers (they return real posting dates,
   the "Intern" employment type and full descriptions, which the engine drops).
2. Its scrapers for boards JobFinder can't read itself (Workday, Oracle, Amazon, IBM,
   SmartRecruiters, Rippling). Those run inside the engine's own virtualenv through
   `engine_export.py`, so JobFinder stays standard-library only.

Nothing here edits the engine repo.
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.parse
from pathlib import Path

from .sources import get_json, html_to_text
from .store import ROOT

NATIVE = {"GREENHOUSE": "greenhouse", "LEVER": "lever", "ASHBY": "ashby"}
# Key prefixes for postings that come through the engine (used to spot the first run).
SOURCES = ("workday", "oracle", "amazon", "ibm", "smartrecruiters", "rippling")
EXPORT_SCRIPT = Path(__file__).with_name("engine_export.py")


def engine_dir(cfg: dict) -> Path | None:
    e = cfg.get("engine", {})
    if not e.get("enabled"):
        return None
    d = (ROOT / e.get("path", "../jobwatch-engine")).resolve()
    return d if (d / "jobwatch").is_dir() else None


def load_companies(d: Path) -> list[dict]:
    data = json.loads((d / "jobwatch" / "db" / "initial_data" / "companies.json").read_text())
    return [c for c in data if c.get("active", True)]


def _native_token(c: dict) -> str | None:
    api = c.get("api_config") or {}
    board = c["job_board_type"].upper()
    if board == "ASHBY":
        return api.get("organizationHostedJobsPageName")
    url = api.get("url") or ""
    pattern = {"GREENHOUSE": r"/boards/([^/?]+)/jobs", "LEVER": r"/postings/([^/?]+)"}[board]
    m = re.search(pattern, url)
    return m.group(1) if m else None


def merge_native_boards(cfg: dict, companies: list[dict]) -> int:
    """Add the engine's Greenhouse/Lever/Ashby boards to cfg["companies"] (in memory only).
    Returns how many boards were added."""
    added = 0
    names = cfg.setdefault("display_names", {})
    for c in companies:
        src = NATIVE.get(c["job_board_type"].upper())
        tok = _native_token(c) if src else None
        if not tok:
            continue
        current = cfg["companies"].setdefault(src, [])
        if tok.lower() in {t.lower() for t in current}:
            continue
        current.append(tok)
        names.setdefault(tok, c["company_name"])
        added += 1
    return added


def _key_id(board: str, job_id: str) -> str:
    """Short, stable id for the job key (Workday ids are whole URL paths)."""
    tail = job_id.rstrip("/").rsplit("/", 1)[-1] if board == "workday" else job_id
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", tail)[:80]


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def fetch_other_boards(cfg: dict, d: Path, companies: list[dict]) -> tuple[list[dict], list[str]]:
    """Run the engine's scrapers for non-native boards. Returns (postings, errors)."""
    e = cfg.get("engine", {})
    others = [c for c in companies if c["job_board_type"].upper() not in NATIVE]
    if not others:
        return [], []
    python = d / e.get("python", ".venv/bin/python")
    if not python.exists():
        return [], [f"engine: {python} not found — set up the engine's venv "
                    f"(cd {d} && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt)"]
    req = {"engine_dir": str(d), "search": e.get("search", "intern"),
           "max_pages": e.get("max_pages", 10), "companies": others}
    notes: list[str] = []
    try:
        # stderr isn't captured, so per-company progress ("[engine] NVIDIA: 40 postings…") shows live.
        proc = subprocess.run([str(python), str(EXPORT_SCRIPT)], input=json.dumps(req), cwd=d,
                              stdout=subprocess.PIPE, text=True, timeout=e.get("timeout", 900))
        stdout = proc.stdout
        if proc.returncode != 0:
            notes.append(f"export stopped early (exit code {proc.returncode}; see the output above)")
    except subprocess.TimeoutExpired as exc:  # keep the companies that finished
        stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        notes.append("timed out; kept the companies that finished (raise [engine] timeout in config.toml)")
    rows, errors = [], []
    for line in stdout.splitlines():
        try:
            chunk = json.loads(line)
        except json.JSONDecodeError:
            continue
        rows += chunk.get("jobs", [])
        errors += chunk.get("errors", [])
    out = {"jobs": rows, "errors": errors + notes}

    postings = []
    for j in out["jobs"]:
        board = j["board"].lower()
        loc = j["location"]
        m = re.search(r",\s*([A-Z]{2})$", loc) if board == "ibm" else None
        if m and m.group(1) != "US":  # IBM writes "Vilnius, LT": make non-US codes filterable
            loc = f"{loc} (outside US)"
            j = dict(j, location=loc)
        postings.append({
            "key": f"{board}:{_slug(j['company'])}:{_key_id(board, j['job_id'])}",
            "source": board.title() if board != "ibm" else "IBM",
            "company": j["company"],
            "title": j["title"].strip(),
            "location": j["location"],
            "url": j["url"],
            "posted": j["posted"],
            "employment_type": "",
            "description": "",
            "detail_url": j.get("detail_url", ""),
        })
    return postings, [f"engine: {m}" for m in out["errors"]]


def add_description(p: dict) -> None:
    """Fill in a Workday posting's description from its detail endpoint (best effort)."""
    url = p.pop("detail_url", "")
    if not url:
        return
    try:
        # one quick try: a missing description is fine, a stalled run isn't
        info = get_json(urllib.parse.quote(url, safe=":/%?=&"), retries=0, timeout=15).get("jobPostingInfo") or {}
    except Exception:
        return
    p["description"] = html_to_text(info.get("jobDescription"))
    p["location"] = p["location"] or info.get("location", "")
    if info.get("startDate") and not p["posted"]:
        p["posted"] = str(info["startDate"])[:10]  # Workday's "posted on" date
