"""Fetch job postings from public ATS job-board APIs (no auth, no AI).

Each fetcher returns a list of normalized dicts:
    key, source, company, title, location, url, posted, employment_type, description
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

USER_AGENT = "JobFinder/1.0 (personal internship tracker)"


# ---------------------------------------------------------------- helpers

def get_json(url: str, retries: int = 2, timeout: int = 30):
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:  # bad board token — retrying won't help
                raise
            last_err = e
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            last_err = e
        time.sleep(1.5 * (attempt + 1))
    raise last_err


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "tr", "section"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    p = _TextExtractor()
    p.feed(html.unescape(raw))
    text = "".join(p.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text)
    return text.strip()


def to_date(value) -> str:
    """ISO string or epoch-ms -> YYYY-MM-DD ('' if unknown)."""
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).date().isoformat()
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return str(value)[:10]


# ---------------------------------------------------------------- fetchers

def fetch_greenhouse(token: str, display: str | None = None) -> list[dict]:
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
    jobs = []
    for j in data.get("jobs", []):
        jobs.append({
            "key": f"greenhouse:{token}:{j['id']}",
            "source": "Greenhouse",
            "company": display or j.get("company_name") or token,
            "title": j.get("title", "").strip(),
            "location": (j.get("location") or {}).get("name", ""),
            "url": j.get("absolute_url", ""),
            "posted": to_date(j.get("first_published") or j.get("updated_at")),
            "employment_type": "",
            "description": html_to_text(j.get("content")),
        })
    return jobs


def fetch_lever(token: str, display: str | None = None) -> list[dict]:
    data = get_json(f"https://api.lever.co/v0/postings/{token}?mode=json")
    jobs = []
    for j in data:
        cats = j.get("categories") or {}
        desc_parts = [j.get("descriptionPlain", "")]
        for lst in j.get("lists") or []:
            desc_parts.append(f"{lst.get('text', '').strip()}:\n{html_to_text(lst.get('content'))}")
        desc_parts.append(j.get("additionalPlain", ""))
        loc = cats.get("location", "")
        all_locs = cats.get("allLocations") or []
        if len(all_locs) > 1:
            loc = " • ".join(all_locs)
        jobs.append({
            "key": f"lever:{token}:{j['id']}",
            "source": "Lever",
            "company": display or token.title(),
            "title": j.get("text", "").strip(),
            "location": loc,
            "url": j.get("hostedUrl", ""),
            "posted": to_date(j.get("createdAt")),
            "employment_type": cats.get("commitment", ""),
            "description": "\n\n".join(p for p in desc_parts if p).strip(),
        })
    return jobs


def fetch_ashby(token: str, display: str | None = None) -> list[dict]:
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(token)}")
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        if j.get("isRemote"):
            locs.append("Remote")
        jobs.append({
            "key": f"ashby:{token}:{j['id']}",
            "source": "Ashby",
            "company": display or token.title(),
            "title": j.get("title", "").strip(),
            "location": " • ".join(dict.fromkeys(l for l in locs if l)),
            "url": j.get("jobUrl", ""),
            "posted": to_date(j.get("publishedAt")),
            "employment_type": j.get("employmentType", ""),
            "description": j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
        })
    return jobs


FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
}


# ---------------------------------------------------------------- community list

SIMPLIFY_DEFAULT_URL = ("https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/"
                        "dev/.github/scripts/listings.json")
_TRACKING_PARAMS = re.compile(r"^(utm_.*|ref|source)$", re.I)


def clean_url(url: str) -> str:
    """Drop tracking params (utm_*, ref=Simplify) but keep ids like gh_jid."""
    p = urllib.parse.urlsplit(url.strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if not _TRACKING_PARAMS.match(k)]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))


def fetch_simplify(url: str = SIMPLIFY_DEFAULT_URL) -> list[dict]:
    """SimplifyJobs' community-maintained internship list (covers Workday/custom sites too).

    Returns normalized dicts plus list-specific fields: active, terms, category, degrees.
    The list's own `active` flag can lag, so callers should still run verify.verify().
    """
    data = get_json(url, timeout=90)
    jobs = []
    for j in data:
        if not j.get("is_visible", True):
            continue
        posted = j.get("date_posted")
        jobs.append({
            "key": f"simplify:{j['id']}",
            "source": "Simplify list",
            "company": (j.get("company_name") or "").strip(),
            "title": (j.get("title") or "").strip(),
            "location": " • ".join(j.get("locations") or []),
            "url": clean_url(j.get("url", "")),
            "posted": to_date(posted * 1000) if isinstance(posted, (int, float)) else to_date(posted),
            "employment_type": "Intern",
            "description": "",
            "active": bool(j.get("active")),
            "terms": j.get("terms") or [],
            "category": j.get("category") or "",
            "degrees": j.get("degrees") or [],
        })
    return jobs
