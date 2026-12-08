"""Check whether a job posting is still accepting applications.

verify(url) -> (state, how, description)

state is one of:
  open        the ATS's own API says the posting is live
  likely_open the page loads and shows no "closed" signals (site can't be checked more precisely)
  closed      API/page says it's gone (404/410, "no longer accepting applications", etc.)
  unknown     couldn't tell (blocked, timeout, server error)

Each ATS gets the most reliable check available (tested against known open/closed postings):
  Greenhouse  embed endpoint by job id      200 / 404
  Lever       postings API                  200 / 404
  Ashby       job is listed on board API    listed / not listed
  Workday     /wday/cxs JSON API            canApply / 4xx
  Oracle HCM  requisition REST API          1 item / 0 items
  Workable    v2 jobs API                   200 / 404
  others      HTTP status + page text       404/410 or "closed" phrases
"""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse as up
import urllib.request

from .sources import get_json, html_to_text

OPEN, LIKELY, CLOSED, UNKNOWN = "open", "likely_open", "closed", "unknown"
LABELS = {OPEN: "Open", LIKELY: "Likely open", CLOSED: "Closed", UNKNOWN: "Unverified"}

UA = "Mozilla/5.0 (compatible; JobFinder/1.0; personal internship tracker)"

CLOSED_TEXT = re.compile(
    r"no longer (accepting|available|open|active|posted|being accepted)"
    r"|(position|role|job|requisition) has been (filled|closed|removed)"
    r"|(job|posting|position|requisition) (has )?(expired|closed)"
    r"|(job|position) is (closed|no longer)"
    r"|not (currently )?accepting applications"
    r"|applications (are|have) (now )?closed"
    r"|(job|posting|page|position) (could not|cannot|can.t) be found"
    r"|job not found|position not found",
    re.I,
)
NOT_FOUND_TITLE = re.compile(r"<title[^>]*>[^<]*(404|not found|page unavailable|error)[^<]*</title>", re.I)


def _http(url: str, accept: str = "text/html,application/xhtml+xml,*/*", limit: int = 800_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept,
                                               "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            try:
                body = r.read(limit)
            except http.client.IncompleteRead as e:  # some servers cut the stream short
                body = e.partial
            return r.status, r.geturl(), body.decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return e.code, url, ""
    except Exception as e:  # timeout, DNS, TLS…
        return None, url, f"{type(e).__name__}: {e}"


def _http_json(url: str):
    status, _, body = _http(url, accept="application/json")
    try:
        return status, json.loads(body) if status == 200 else None
    except json.JSONDecodeError:
        return status, None


def _status_only(status, what: str):
    if status in (404, 410):
        return CLOSED, f"{what}: HTTP {status}", ""
    return UNKNOWN, f"{what}: HTTP {status}", ""


# ------------------------------------------------------------------ per-ATS checks

def _greenhouse(job_id: str, token: str | None = None):
    if token:  # board known → official job API (also returns the description)
        status, data = _http_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{job_id}")
        if status == 200 and data:
            return OPEN, "greenhouse api", html_to_text(data.get("content"))
        if status in (404, 410):
            return CLOSED, f"greenhouse api: HTTP {status}", ""
    # company-domain link (…?gh_jid=123): the embed endpoint works with just the job id
    for attempt in range(3):
        status, _, body = _http(f"https://boards.greenhouse.io/embed/job_app?token={job_id}")
        if status not in (403, 429):
            break
        time.sleep(2 * (attempt + 1))  # rate-limited — back off and retry
    if status == 200:
        return OPEN, "greenhouse embed", html_to_text(re.sub(r"(?is)<(script|style).*?</\1>", "", body))[:15000]
    return _status_only(status, "greenhouse embed")


def _lever(token: str, job_id: str):
    status, data = _http_json(f"https://api.lever.co/v0/postings/{token}/{job_id}")
    if status == 200 and data:
        parts = [data.get("descriptionPlain", "")]
        parts += [f"{l.get('text', '')}:\n{html_to_text(l.get('content'))}" for l in data.get("lists") or []]
        return OPEN, "lever api", "\n\n".join(parts)
    return _status_only(status, "lever api")


_ashby_cache: dict[str, dict] = {}
_ashby_lock = threading.Lock()


def _ashby(token: str, job_id: str):
    with _ashby_lock:
        if token not in _ashby_cache:
            try:
                data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{token}")
                _ashby_cache[token] = {j["id"]: j for j in data.get("jobs", [])}
            except Exception as e:
                return UNKNOWN, f"ashby board: {e}", ""
    job = _ashby_cache[token].get(job_id)
    if job and job.get("isListed", True):
        return OPEN, "ashby board", job.get("descriptionPlain", "")
    return CLOSED, "ashby: not on board", ""


def _workday(url: str):
    p = up.urlparse(url)
    parts = [s for s in p.path.split("/") if s]
    if parts and re.fullmatch(r"[a-z]{2}-[A-Za-z]{2}", parts[0]):
        parts = parts[1:]
    if "job" not in parts or not parts:
        return _generic(url)
    if parts[-1] == "apply":
        parts = parts[:-1]
    tenant, site = p.netloc.split(".")[0], parts[0]
    rest = "/".join(parts[parts.index("job"):])
    status, data = _http_json(f"https://{p.netloc}/wday/cxs/{tenant}/{site}/{rest}")
    if status == 200 and data:
        info = data.get("jobPostingInfo", {})
        if info.get("canApply") is False:
            return CLOSED, "workday: canApply=false", ""
        return OPEN, "workday api", html_to_text(info.get("jobDescription"))
    if status in (403, 404, 410, 422):  # tested: removed postings return these, live ones 200
        return CLOSED, f"workday api: HTTP {status}", ""
    return UNKNOWN, f"workday api: HTTP {status}", ""


def _oracle(url: str):
    p = up.urlparse(url)
    m = re.search(r"/sites/([^/]+)/(?:job|requisitions/preview)/(\d+)", p.path)
    if not m:
        return _generic(url)
    site, jid = m.groups()
    api = (f"https://{p.netloc}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
           f"?expand=all&onlyData=true&finder=ById;Id=%22{jid}%22,siteNumber={site}")
    status, data = _http_json(api)
    if status == 200 and data is not None:
        items = data.get("items", [])
        if items:
            it = items[0]
            desc = "\n\n".join(html_to_text(it.get(k)) for k in
                               ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr"))
            return OPEN, "oracle api", desc
        return CLOSED, "oracle api: requisition not found", ""
    return _status_only(status, "oracle api")


def _workable(url: str):
    m = re.search(r"apply\.workable\.com/([^/]+)/j/([A-Za-z0-9]+)", url)
    if not m:
        return _generic(url)
    status, data = _http_json(f"https://apply.workable.com/api/v2/accounts/{m[1]}/jobs/{m[2]}")
    if status == 200 and data:
        if data.get("state") not in (None, "published"):
            return CLOSED, f"workable: {data.get('state')}", ""
        return OPEN, "workable api", html_to_text(data.get("description", "")) + "\n\n" + \
            html_to_text(data.get("requirements", ""))
    return _status_only(status, "workable api")


def _generic(url: str):
    status, final, body = _http(url)
    if status in (404, 410):
        return CLOSED, f"HTTP {status}", ""
    if status != 200:
        return UNKNOWN, f"HTTP {status}" if status else body[:80], ""
    visible = re.sub(r"(?is)<(script|style|noscript).*?</\1>", "", body)
    text = html_to_text(visible)
    m = CLOSED_TEXT.search(text)
    if m:
        return CLOSED, f"page says '{m.group(0)}'", ""
    if NOT_FOUND_TITLE.search(body[:5000]):
        return CLOSED, "page title says not found", ""
    return LIKELY, "page loads, no closed notice", text[:15000]


# ------------------------------------------------------------------ dispatcher

GH_ID = re.compile(r"(?:gh_jid=|greenhouse\.io/(?:[^/]+/)?jobs/)(\d+)")


def ats_id(url: str) -> str | None:
    """A globally unique id for the posting if the URL reveals one (used for de-duplication)."""
    if m := GH_ID.search(url):
        return "gh:" + m[1]
    if m := re.search(r"jobs\.lever\.co/[^/]+/([0-9a-f-]{36})", url):
        return "lever:" + m[1]
    if m := re.search(r"jobs\.ashbyhq\.com/[^/]+/([0-9a-f-]{36})", url):
        return "ashby:" + m[1]
    return None


def verify(url: str) -> tuple[str, str, str]:
    if not url:
        return UNKNOWN, "no link", ""
    try:
        host = up.urlparse(url).netloc.lower()
        if m := re.search(r"greenhouse\.io/([^/?#]+)/jobs/(\d+)", url):
            if m[1] != "embed":
                return _greenhouse(m[2], token=m[1])
        if m := GH_ID.search(url):
            return _greenhouse(m[1])
        if m := re.search(r"jobs\.lever\.co/([^/]+)/([0-9a-f-]{36})", url):
            return _lever(m[1], m[2])
        if m := re.search(r"jobs\.ashbyhq\.com/([^/]+)/([0-9a-f-]{36})", url):
            return _ashby(m[1], m[2])
        if "myworkdayjobs.com" in host:
            return _workday(url)
        if "oraclecloud.com" in host:
            return _oracle(url)
        if "apply.workable.com" in host:
            return _workable(url)
        return _generic(url)
    except Exception as e:  # never let one weird URL break a run
        return UNKNOWN, f"error: {type(e).__name__}: {e}", ""
