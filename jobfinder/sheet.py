"""Push rows to the Google Sheet via the Apps Script web app in apps_script/Code.gs.

Why Apps Script instead of the Sheets API: it runs as *your* Google account, so there's
no Google Cloud project, OAuth client, or service account to set up.
"""
from __future__ import annotations

import json
import tomllib
import urllib.error
import urllib.request

from .store import ROOT

SECRETS_FILE = ROOT / "secrets.toml"


def load_secrets() -> dict | None:
    if not SECRETS_FILE.exists():
        return None
    s = tomllib.loads(SECRETS_FILE.read_text()).get("sheet", {})
    if not s.get("webapp_url") or "PASTE" in s.get("webapp_url", "") or not s.get("token"):
        return None
    return s


def _post(payload: dict) -> dict:
    s = load_secrets()
    if not s:
        raise RuntimeError("Sheet not configured — fill in secrets.toml (see README).")
    payload = {"token": s["token"], **payload}
    req = urllib.request.Request(
        s["webapp_url"],
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # Apps Script answers with a 302 to googleusercontent.com; urllib follows it with a GET.
    with urllib.request.urlopen(req, timeout=180) as resp:
        body = resp.read().decode()
    try:
        out = json.loads(body)
    except json.JSONDecodeError:
        raise RuntimeError(
            "Sheet web app returned non-JSON (is it deployed with access 'Anyone'?):\n" + body[:300]
        )
    if not out.get("ok"):
        raise RuntimeError(f"Sheet error: {out.get('error')}")
    return out


def to_row(job: dict, overwrite: bool = False) -> dict:
    """Map a local job record to the field names Code.gs understands."""
    return {
        "overwrite": overwrite,
        "date_found": job.get("first_seen", ""),
        "company": job.get("company", ""),
        "role": job.get("title", ""),
        "location": job.get("location", ""),
        "link": job.get("url", ""),
        "posted": job.get("posted", ""),
        "source": job.get("source", ""),
        "score": job.get("score", ""),
        "status": job.get("status", ""),
        "notes": job.get("notes", ""),
        "posting": job.get("open_label", ""),
        "date_applied": job.get("date_applied", ""),
        "decision": job.get("decision", ""),
    }


def upsert(jobs: list[dict], overwrite: bool = False, batch: int = 50) -> dict:
    """Insert new rows / update existing ones (matched by link).

    By default only blank sheet cells are filled, so edits made in the sheet win.
    overwrite=True (used by `main.py update`) replaces non-blank cells too.
    """
    totals = {"added": 0, "updated": 0}

    def send(chunk: list[dict]) -> None:
        try:
            out = _post({"action": "upsert", "rows": [to_row(j, overwrite) for j in chunk]})
        except urllib.error.HTTPError as e:
            # Apps Script sometimes 500s on a batch it handles fine in smaller pieces.
            # Upserts are idempotent (matched by link), so splitting and resending is safe.
            if e.code >= 500 and len(chunk) > 1:
                mid = len(chunk) // 2
                send(chunk[:mid])
                send(chunk[mid:])
                return
            raise
        totals["added"] += out.get("added", 0)
        totals["updated"] += out.get("updated", 0)

    for i in range(0, len(jobs), batch):
        send(jobs[i:i + batch])
    return totals


def list_rows() -> list[dict]:
    return _post({"action": "list"}).get("rows", [])


def ping() -> dict:
    return _post({"action": "ping"})
