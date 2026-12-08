"""Plain keyword filters — decide which postings are worth tracking."""
from __future__ import annotations

import re

INTERN_RE = re.compile(r"\b(intern|interns|internship|internships|co-?op|apprentice(ship)?)\b", re.I)
US_STATE_RE = re.compile(
    r",\s*(AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|"
    r"NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY)\b"
)


def _any(terms: list[str], text: str) -> bool:
    """Whole-word-ish, case-insensitive match of any term."""
    for t in terms:
        if re.search(rf"(?<![A-Za-z]){re.escape(t)}(?![A-Za-z])", text, re.I):
            return True
    return False


def is_internship(job: dict) -> bool:
    return bool(INTERN_RE.search(job["title"])) or job.get("employment_type", "").lower() == "intern"


SEGMENT_SPLIT = re.compile(r"\s*(?:•|;|\||/|\n)\s*")


def _classify(text: str, cfg: dict) -> str:
    """'foreign' if it names an excluded place, 'us' if it names a US place, else 'neutral'."""
    if _any(cfg.get("exclude", []), text):
        return "foreign"
    if _any(cfg.get("include", []), text) or US_STATE_RE.search(text):
        return "us"
    return "neutral"


def location_ok(job: dict, cfg: dict) -> bool:
    """Keep a posting if any of its locations is in the US (or unspecified).

    Multi-location strings ("Toronto • New York, NY") are judged per segment, and
    some companies put the city in the title ("SWE Intern - London, UK"), so the
    title is checked when the location field itself says nothing useful.
    """
    if not cfg.get("enabled", True):
        return True
    segments = [s for s in SEGMENT_SPLIT.split(job.get("location", "")) if s.strip()]
    kinds = {_classify(s, cfg) for s in segments}
    if "us" in kinds:
        return True
    if segments and kinds == {"foreign"}:
        return False
    return _classify(job["title"], cfg) != "foreign"


def matches(job: dict, cfg: dict) -> tuple[bool, str]:
    """Return (keep?, reason-if-rejected)."""
    f = cfg["filters"]
    title = job["title"]
    if not is_internship(job):
        return False, "not internship"
    if _any(f.get("title_exclude", []), title):
        return False, "excluded title"
    if f.get("title_include") and not _any(f["title_include"], title):
        return False, "role not relevant"
    if not location_ok(job, cfg.get("location", {})):
        return False, "location"
    return True, ""


def matches_simplify(job: dict, cfg: dict) -> tuple[bool, str]:
    """Filters for the community list: it's already internships-only and categorized,
    so use its category/term/degree tags plus the shared title-exclude and location rules."""
    s = cfg.get("simplify", {})
    if s.get("terms") and not any(t in job["terms"] for t in s["terms"]):
        return False, "term"
    if s.get("categories") and job["category"] not in s["categories"]:
        return False, "category"
    if s.get("skip_grad_only", True) and job["degrees"] and "Bachelor's" not in job["degrees"]:
        return False, "grad-only"
    title = job["title"]
    if _any(cfg["filters"].get("title_exclude", []), title):
        return False, "excluded title"
    if s.get("title_include") and not _any(s["title_include"], title):
        return False, "role not relevant"
    if _any(s.get("title_exclude", []), title) and not _any(s.get("title_always", []), title):
        return False, "excluded title"
    if not location_ok(job, cfg.get("location", {})):
        return False, "location"
    return True, ""
