"""Build an application packet for one job: job details, answers file, and a
ready-to-paste prompt for Claude in Chrome (which can't read local files, so the
profile is embedded in the prompt). Nothing here submits anything."""
from __future__ import annotations

import re
import subprocess
import tomllib
from datetime import date
from pathlib import Path

from .store import ROOT, desc_path

PROFILE_FILE = ROOT / "profile.toml"
APPS_DIR = ROOT / "applications"
APPLIED_DIR = APPS_DIR / "applied"
NOT_APPLIED_DIR = APPS_DIR / "not_applied"
RESUME_DIR = ROOT / "resumes"

# Fields that almost every form asks — warn if they're blank.
REQUIRED = [
    ("work_authorization", "authorized_to_work_in_us"),
    ("work_authorization", "require_sponsorship_now"),
    ("work_authorization", "require_sponsorship_future"),
    ("address", "city"), ("address", "state"), ("address", "zip"),
    ("application_defaults", "over_18"),
    ("availability", "earliest_start_date"),
]
HANDS_OFF_BUDGET = 40  # browser actions per job before Claude stops and reports
EEO_BLANK = "Decline to self-identify / I don't wish to answer"


def load_profile() -> dict:
    if not PROFILE_FILE.exists():
        raise SystemExit("profile.toml not found — it's the applicant info file (see README).")
    try:
        return tomllib.loads(PROFILE_FILE.read_text())
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"profile.toml has a typo: {e}\n"
                         "  Common cause: a value without quotes, e.g. [\"New York, NY\", anywhere] "
                         "should be [\"New York, NY\", \"Anywhere\"].")


def missing_required(profile: dict) -> list[str]:
    return [f"{sec}.{key}" for sec, key in REQUIRED if not str(profile.get(sec, {}).get(key, "")).strip()]


def slug(text: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].rstrip("-")


def _fmt(v) -> str:
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    return str(v).strip()


def profile_text(profile: dict) -> str:
    """Flatten the profile into labeled lines, skipping blanks (EEO blanks become 'decline')."""
    lines = []
    for section, body in profile.items():
        if section in ("experience", "projects"):
            continue
        if not isinstance(body, dict):
            continue
        rows = []
        for k, v in body.items():
            val = _fmt(v)
            if section == "eeo" and not val:
                val = EEO_BLANK
            if val:
                rows.append(f"- {k.replace('_', ' ')}: {val}")
        if rows:
            lines.append(f"[{section.replace('_', ' ').upper()}]")
            lines += rows
    for i, e in enumerate(profile.get("experience", []), 1):
        lines.append(f"[EXPERIENCE {i}] {e.get('title')} — {e.get('company')}, {e.get('location')} "
                     f"({e.get('start')} – {e.get('end')})\n{e.get('description', '').strip()}")
    for p in profile.get("projects", []):
        lines.append(f"[PROJECT] {p.get('name')} ({p.get('tech')}): {p.get('description')}")
    return "\n".join(lines)


def find_resume(job: dict) -> Path | None:
    """Prefer a tailored PDF for this job, else the newest PDF in resumes/."""
    tailored = RESUME_DIR / "tailored"
    if tailored.exists():
        key = slug(job["company"], 20)
        hits = sorted(tailored.glob(f"*{key}*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
        if hits:
            return hits[0]
    pdfs = sorted(RESUME_DIR.glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
    return pdfs[0] if pdfs else None


AUTOFILL_RULE = """4. AUTOFILL FROM RESUME: My resume is already attached to the page's resume field or
   autofill control (I drag it there before pasting this prompt). If the page has an
   "Autofill with resume", "Autofill from resume" or similar button, click it ONCE, wait for the
   fields to populate, then check every auto-filled field against the info below and fix any
   mistakes. If there is no such button, fill the fields manually as usual. Do not upload or
   re-upload a file yourself."""

MANUAL_RULE = ("4. I will upload my resume file myself. If the site auto-fills fields from the resume, "
               "check them against the info below and fix any mistakes.")


def folder_name(job: dict) -> str:
    return f"{slug(job['company'], 30)}_{slug(job['title'])}"


def find_folder(name: str) -> Path | None:
    """Where a job's folder currently lives (applied/, not_applied/, or the old flat location)."""
    for d in (APPLIED_DIR, NOT_APPLIED_DIR, APPS_DIR):
        p = d / name
        if p.is_dir():
            return p
    return None


def sort_folders(jobs: dict) -> list[tuple[str, str]]:
    """Move each job folder into applied/ or not_applied/ based on its tracked status.

    A folder counts as applied if any job sharing its name is marked Applied. Folders already in
    applied/ are never moved back, since they may have been filed by hand (e.g. Workday jobs
    completed manually). Returns the (folder, bucket) moves that were made. Folders with no
    matching job are left alone."""
    applied_names = {folder_name(j) for j in jobs.values()
                     if str(j.get("status", "")).strip().lower() == "applied"}
    known = {folder_name(j) for j in jobs.values()}
    moved = []
    for name in sorted(known):
        src = find_folder(name)
        if src is None:
            continue
        dest_dir = APPLIED_DIR if name in applied_names else NOT_APPLIED_DIR
        if src.parent == dest_dir:
            continue
        if src.parent == APPLIED_DIR:  # already filed as applied (maybe by hand): never demote it
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / name
        if dest.exists():  # shouldn't happen, but never overwrite someone's files
            continue
        src.rename(dest)
        moved.append((name, dest_dir.name))
    return moved


HANDS_OFF_RULES = """
AUTONOMY — work through this on your own. Don't wait for me:
- Don't stop to ask me questions mid-form. Decide yourself and keep going. Only rules 2 and 3
  (Submit, accounts, passwords, CAPTCHAs) are hard stops, and for those you skip the rest of this
  job and report it, you don't wait.
- Before a costly step (a custom dropdown or multi-step widget, a long search list, anything that
  needs many retries or screenshots), decide: is the field required, and is the answer in my info?
  If it's optional or my info doesn't cover it, skip it and log it. If it's required and covered,
  try at most twice (type to search, then click the option). If it still won't work, skip and log it.
- Prefer cheap actions: read the page text once, fill several fields per step, use form_input or
  typing rather than repeated clicking, and take at most one screenshot per page to check it.
- Budget: about {budget} browser actions for this job. If you reach it, stop, leave the tab open,
  and log what's left.
- Don't touch other tabs, and don't navigate away from this job's page.
- End with ONE short report: filled / skipped (with the reason) / needs me.
""".replace("{budget}", str(HANDS_OFF_BUDGET))


def build(job: dict, open_label: str, check_note: str, autofill: bool = False,
          hands_off: bool = False) -> dict:
    profile = load_profile()
    folder = find_folder(folder_name(job)) or NOT_APPLIED_DIR / folder_name(job)
    folder.mkdir(parents=True, exist_ok=True)

    # job.md — everything about the posting in one place
    dp = desc_path(job["key"])
    description = dp.read_text() if dp.exists() else "(no description saved — open the link)"
    (folder / "job.md").write_text(
        f"# {job['title']} — {job['company']}\n\n"
        f"- Link: {job['url']}\n- Location: {job.get('location', '')}\n- Posted: {job.get('posted', '')}\n"
        f"- Still open? {open_label} ({check_note}, checked {date.today().isoformat()})\n"
        f"- Fit score: {job.get('score') or '—'}  {job.get('notes') or ''}\n- Key: `{job['key']}`\n\n"
        f"## Description\n\n{description}\n")

    # answers.md — job-specific answers (Claude drafts these on request; you edit)
    answers = folder / "answers.md"
    if not answers.exists():
        answers.write_text(
            f"# Application answers — {job['company']}, {job['title']}\n\n"
            "<!-- Paste the form's custom questions here and ask Claude Code to draft answers.\n"
            "     Edit them so they sound like you. Everything below is sent to Claude in Chrome. -->\n\n")
    answers_text = re.sub(r"<!--.*?-->", "", answers.read_text(), flags=re.S).strip()
    answers_body = answers_text.split("\n", 1)[1].strip() if "\n" in answers_text else ""

    resume = find_resume(job)
    missing = missing_required(profile)

    prompt = f"""Please help me fill out this internship application in the current tab.

JOB: {job['title']} at {job['company']}
LINK: {job['url']}

RULES — follow these strictly:
1. Fill in fields using ONLY the information below. Never invent facts, dates, numbers or answers.
2. Do NOT click the final Submit / Send / Complete application button. Stop on the last page and tell me it's ready for my review.
3. Do NOT create accounts, enter passwords, or complete CAPTCHAs — ask me to do those.
{AUTOFILL_RULE if autofill else MANUAL_RULE}
5. If a question isn't covered below, or a required field's answer isn't given, leave it empty and list it for me at the end.
6. For voluntary demographic (EEO) questions, use exactly what's given below.
7. For yes/no questions like "previously employed here", use the defaults below unless the page makes clear otherwise.
8. When you're done, give me a short summary: what you filled, what you skipped, and anything that looked off.
{HANDS_OFF_RULES if hands_off else ""}
MY INFORMATION:
{profile_text(profile)}

JOB-SPECIFIC ANSWERS (use these for matching questions; otherwise adapt the [ANSWERS] section above):
{answers_body or "(none written for this job)"}
"""
    (folder / "chrome_prompt.txt").write_text(prompt)

    copied = False
    try:
        subprocess.run(["pbcopy"], input=prompt.encode(), check=True)
        copied = True
    except (OSError, subprocess.CalledProcessError):
        pass
    return {"folder": folder, "resume": resume, "missing": missing, "copied": copied,
            "has_answers": bool(answers_body)}
