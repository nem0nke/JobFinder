"""Local storage: data/jobs.json (source of truth for dedupe), descriptions, CSV export."""
from __future__ import annotations

import csv
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
JOBS_FILE = DATA / "jobs.json"
DESC_DIR = DATA / "descriptions"
CSV_FILE = DATA / "jobs.csv"

CSV_FIELDS = ["first_seen", "company", "title", "location", "url", "posted", "source",
              "score", "status", "notes", "key"]


def desc_path(key: str) -> Path:
    return DESC_DIR / (re.sub(r"[^A-Za-z0-9_.-]+", "_", key) + ".txt")


def load() -> dict[str, dict]:
    if JOBS_FILE.exists():
        return json.loads(JOBS_FILE.read_text())
    return {}


def save(jobs: dict[str, dict]) -> None:
    DATA.mkdir(exist_ok=True)
    tmp = JOBS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(jobs, indent=1, ensure_ascii=False))
    tmp.replace(JOBS_FILE)
    with CSV_FILE.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for j in sorted(jobs.values(), key=lambda j: j.get("first_seen", ""), reverse=True):
            w.writerow(j)


def save_description(key: str, job: dict) -> Path:
    DESC_DIR.mkdir(parents=True, exist_ok=True)
    p = desc_path(key)
    header = (f"{job['title']} — {job['company']}\n{job['location']}\n{job['url']}\n"
              f"Posted: {job.get('posted', '')}\n\n")
    p.write_text(header + (job.get("description") or "(no description provided)"))
    return p


def _norm_url(u: str) -> str:
    return u.strip().split("#", 1)[0].rstrip("/").lower()


def search(jobs: dict[str, dict], query: str) -> list[dict]:
    """Jobs whose company + title + location contain every word of the query."""
    words = query.lower().split()
    hits = []
    for j in jobs.values():
        text = f"{j.get('company', '')} {j.get('title', '')} {j.get('location', '')}".lower()
        if words and all(w in text for w in words):
            hits.append(j)
    return hits


def find(jobs: dict[str, dict], key_or_url: str) -> dict | None:
    """Look a job up by key, posting URL (as copied from the sheet), or search words.

    If search words match several jobs, list them and exit so you can pick one.
    """
    q = key_or_url.strip()
    if q in jobs:
        return jobs[q]
    nq = _norm_url(q)
    for j in jobs.values():
        if j.get("url") and _norm_url(j["url"]) == nq:
            return j
    if q.startswith("http"):
        return None
    hits = search(jobs, q)
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        lines = [f"{len(hits)} jobs match {q!r}. Add more words, or use the key (in quotes):"]
        for j in sorted(hits, key=lambda j: (j.get("company", ""), j.get("title", "")))[:25]:
            lines.append(f"  \"{j['key']}\"   {j.get('company', '')} | {j.get('title', '')} | "
                         f"{j.get('location', '')[:30]} | {j.get('open_label', '')}")
        if len(hits) > 25:
            lines.append(f"  … and {len(hits) - 25} more")
        raise SystemExit("\n".join(lines))
    return None
