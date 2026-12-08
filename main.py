#!/usr/bin/env python3
"""JobFinder — find internship postings, verify they're still open, track them
locally and in Google Sheets. Scoring & tailoring are done by Claude (see
CLAUDE.md); submitting is done by you.

Sources: Greenhouse / Lever / Ashby boards in config.toml, plus the community
Summer 2027 internship list (SimplifyJobs on GitHub).

Commands:
  python3 main.py                 fetch new postings (same as `fetch`)
  python3 main.py fetch           fetch, filter, verify open, save, push to the sheet
  python3 main.py verify [KEY…] [--all]
                                  re-check whether postings are still open
  python3 main.py list [--status S] [--min-score N] [--company C] [--sort score|oldest|recent] [--all] [--offline]
                                  pull the sheet, merge your edits locally, print a table
  python3 main.py unscored [-n N] print unscored open jobs with a qualifications excerpt (for Claude)
  python3 main.py update KEY_OR_URL [--score 8] [--notes "..."] [--status Applied]
  python3 main.py prep KEY_OR_URL verify open + build an application packet & Claude-in-Chrome prompt
  python3 main.py applied KEY_OR_URL   mark Applied: App Status, Date Applied, Decision=Pending
  python3 main.py sync            pull sheet edits, then push every tracked job (upsert)
  python3 main.py sheet-check     verify the sheet connection and show detected columns
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

from jobfinder import sheet, store
from jobfinder import verify as V
from jobfinder.filters import matches, matches_simplify
from jobfinder.sources import FETCHERS, SIMPLIFY_DEFAULT_URL, fetch_simplify

CONFIG_FILE = store.ROOT / "config.toml"
BOARD_SOURCES = tuple(FETCHERS)          # "greenhouse", "lever", "ashby"
DONE_STATUSES = {"rejected", "offer", "skip", "withdrawn", "declined", "not avaliable", "not available"}


def is_done(rec: dict) -> bool:
    """Finished with this one: rejected/offer/skipped (App Status or Decision column)."""
    return (str(rec.get("status", "")).strip().lower() in DONE_STATUSES
            or str(rec.get("decision", "")).strip().lower() in DONE_STATUSES)


def load_config() -> dict:
    return tomllib.loads(CONFIG_FILE.read_text())


# ------------------------------------------------------------------ helpers

def fetch_all(cfg: dict) -> tuple[list[dict], list[str], set[tuple[str, str]]]:
    names = cfg.get("display_names", {})
    tasks = [(src, tok) for src in FETCHERS for tok in cfg["companies"].get(src, [])]
    results, errors, ok = [], [], set()
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(FETCHERS[src], tok, names.get(tok)): (src, tok) for src, tok in tasks}
        for fut in as_completed(futs):
            src, tok = futs[fut]
            try:
                results.extend(fut.result())
                ok.add((src, tok))
            except Exception as e:  # one bad board shouldn't kill the run
                errors.append(f"{src}:{tok} — {e}")
    return results, errors, ok


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def name_key(job: dict) -> str:
    """Company's first word + title, for spotting the same posting from two sources."""
    first = (job.get("company") or "").split()[:1]
    return _norm(first[0] if first else "") + "|" + _norm(job.get("title", ""))


def record_ats_id(rec: dict) -> str | None:
    src, _, rest = rec["key"].partition(":")
    if src in BOARD_SOURCES:
        return {"greenhouse": "gh", "lever": "lever", "ashby": "ashby"}[src] + ":" + rest.split(":")[-1]
    return V.ats_id(rec.get("url", ""))


def check_url(rec: dict) -> str:
    """Board jobs are checked through their ATS API (canonical URL), others via their link."""
    src, _, rest = rec["key"].partition(":")
    if src in BOARD_SOURCES:
        token, jid = rest.split(":", 1)
        return {"greenhouse": f"https://boards.greenhouse.io/{token}/jobs/{jid}",
                "lever": f"https://jobs.lever.co/{token}/{jid}",
                "ashby": f"https://jobs.ashbyhq.com/{token}/{jid}"}[src]
    return rec.get("url", "")


def set_state(rec: dict, state: str, how: str, today: str, changed: dict) -> None:
    prev = rec.get("open_state")
    if state == V.UNKNOWN and prev in (V.OPEN, V.LIKELY):
        rec["check_note"] = f"last check inconclusive ({how}); was {V.LABELS[prev]}"
        return  # don't downgrade on a transient error, and retry next run
    if prev != state:
        changed[rec["key"]] = rec
    rec.update(open_state=state, open_label=V.LABELS[state], checked=today, check_note=how)


def add_job(jobs: dict, posting: dict, today: str) -> dict:
    store.save_description(posting["key"], posting)
    skip = {"description", "active", "terms", "degrees"}
    rec = {k: v for k, v in posting.items() if k not in skip}
    rec.update(first_seen=today, last_seen=today, score="", status="", notes="")
    jobs[posting["key"]] = rec
    return rec


def run_verify(urls: list[str], workers: int) -> list[tuple[str, str, str]]:
    out: list = [None] * len(urls)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(V.verify, u): i for i, u in enumerate(urls)}
        for n, fut in enumerate(as_completed(futs), 1):
            out[futs[fut]] = fut.result()
            if n % 100 == 0:
                print(f"    checked {n}/{len(urls)}…")
    return out


def _days_since(d: str | None) -> float:
    try:
        return (date.today() - date.fromisoformat(d)).days
    except (TypeError, ValueError):
        return float("inf")


# ------------------------------------------------------------------ fetch

def cmd_fetch(cfg: dict, args) -> None:
    today = date.today().isoformat()
    jobs = store.load()
    changed: dict[str, dict] = {}
    new: list[dict] = []

    # 0) jobwatch-engine: extra companies (see [engine] in config.toml)
    from jobfinder import engine
    eng_dir = engine.engine_dir(cfg)
    eng_companies: list[dict] = []
    if eng_dir:
        eng_companies = engine.load_companies(eng_dir)
        added = engine.merge_native_boards(cfg, eng_companies)
        print(f"jobwatch-engine: +{added} Greenhouse/Lever/Ashby boards from its company list")
    elif cfg.get("engine", {}).get("enabled"):
        print("(jobwatch-engine is enabled but wasn't found at [engine] path — skipping it)")

    # 1) company boards — the board APIs only list open postings, so being listed = open
    print("Fetching company boards…")
    postings, errors, ok_boards = fetch_all(cfg)
    kept = [p for p in postings if matches(p, cfg)[0]]
    print(f"  {len(postings)} postings scanned, {len(kept)} relevant internships")
    on_board = {p["key"] for p in postings}
    for p in kept:
        if p["key"] in jobs:
            jobs[p["key"]]["last_seen"] = today
            set_state(jobs[p["key"]], V.OPEN, "listed on company board", today, changed)
        else:
            rec = add_job(jobs, p, today)
            set_state(rec, V.OPEN, "listed on company board", today, {})
            new.append(rec)
    for key, rec in jobs.items():  # postings that disappeared from a board we fetched OK
        src, _, rest = key.partition(":")
        if src in BOARD_SOURCES and (src, rest.split(":")[0]) in ok_boards and key not in on_board:
            set_state(rec, V.CLOSED, "removed from company board", today, changed)

    # 1b) boards only the engine can read (Workday, Oracle, Amazon, IBM…)
    if eng_dir:
        new += engine_step(cfg, eng_dir, eng_companies, jobs, today, changed, errors)

    # 2) community list — every new listing is verified before it's added
    if cfg.get("simplify", {}).get("enabled"):
        new += simplify_step(cfg, jobs, postings, today, changed)

    # 3) re-check older non-board jobs (community list, rows added by hand)
    recheck(cfg, jobs, today, changed, skip={r["key"] for r in new}, ok_boards=ok_boards)
    store.save(jobs)

    closed_now = [r for r in changed.values() if r.get("open_state") == V.CLOSED]
    print(f"\n{len(new)} NEW · {len(closed_now)} newly closed · {len(jobs)} tracked")
    if new:
        digest = write_digest(new, today)
        print(f"  digest: {digest.relative_to(store.ROOT)}")
        for j in sorted(new, key=lambda j: j["company"])[:25]:
            print(f"   • {j['company']}: {j['title']} [{j['location'][:35]}] ({j['open_label']})")
        if len(new) > 25:
            print(f"   … and {len(new) - 25} more")
    for r in closed_now:
        if r.get("status") and not is_done(r):
            print(f"  ⚠ closed but status is '{r['status']}': {r['company']} — {r['title']}")

    if (new or changed) and not args.no_sheet:
        new_keys = {r["key"] for r in new}
        push(new + [r for k, r in changed.items() if k not in new_keys])
    if errors:
        print(f"\n{len(errors)} board(s) failed (check token in config.toml):")
        for e in errors:
            print("  -", e)


def _link_sig(u: str) -> tuple[str, str, str]:
    """(host, last path segment, query): the same posting linked two slightly different ways
    (e.g. Workday with or without /en-US/) gives the same signature."""
    p = urllib.parse.urlsplit(norm_link(u))
    return p.netloc.removeprefix("www."), p.path.rstrip("/").rsplit("/", 1)[-1], p.query


def engine_step(cfg: dict, eng_dir, companies: list[dict], jobs: dict, today: str,
                changed: dict, errors: list[str]) -> list[dict]:
    from jobfinder import engine
    print("Fetching Workday / Oracle / Amazon / IBM boards through jobwatch-engine…")
    postings, errs = engine.fetch_other_boards(cfg, eng_dir, companies)
    errors += errs
    kept = [p for p in postings if matches(p, cfg)[0]]
    print(f"  {len(postings)} postings scanned, {len(kept)} relevant internships")
    first_run = not any(k.split(":", 1)[0] in engine.SOURCES for k in jobs)
    known_links = {_link_sig(j["url"]) for j in jobs.values() if j.get("url")}
    known_names = {name_key(j) for j in jobs.values()}
    new: list[dict] = []
    fresh: list[dict] = []
    for p in kept:
        if p["key"] in jobs:
            jobs[p["key"]]["last_seen"] = today
            set_state(jobs[p["key"]], V.OPEN, f"listed on {p['source']}", today, changed)
            continue
        if _link_sig(p["url"]) in known_links or name_key(p) in known_names:
            continue  # already tracked (community list, another board, or an identical repost)
        known_links.add(_link_sig(p["url"]))
        known_names.add(name_key(p))
        fresh.append(p)
    if any(p.get("detail_url") for p in fresh):
        print(f"  fetching descriptions for {sum(1 for p in fresh if p.get('detail_url'))} Workday posting(s)…")
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(engine.add_description, fresh))
    for p in fresh:
        p.pop("detail_url", None)
        rec = add_job(jobs, p, today)
        set_state(rec, V.OPEN, f"listed on {p['source']}", today, {})
        if first_run and not rec.get("posted"):
            rec["backfill"] = True  # first import: "first seen today" doesn't mean "posted today"
        new.append(rec)
    if first_run and new:
        n = sum(1 for r in new if r.get("backfill"))
        print(f"  first engine run: {n} job(s) with no posting date marked as backlog (age shows '?')")
    return new


def simplify_step(cfg: dict, jobs: dict, postings: list[dict], today: str, changed: dict) -> list[dict]:
    s = cfg["simplify"]
    print("Fetching community internship list…")
    try:
        listings = fetch_simplify(s.get("url") or SIMPLIFY_DEFAULT_URL)
    except Exception as e:
        print(f"  community list FAILED: {e}")
        return []

    seen_ids, seen_names = set(), set()
    for r in list(jobs.values()) + postings:
        if a := record_ats_id(r):
            seen_ids.add(a)
        seen_names.add(name_key(r))

    # listings the community list calls active but we found closed — don't re-check for 14 days
    skipped_file = store.DATA / "skipped_closed.json"
    skipped = json.loads(skipped_file.read_text()) if skipped_file.exists() else {}
    skipped = {k: d for k, d in skipped.items() if _days_since(d) < 14}

    candidates = []
    for job in listings:
        if not matches_simplify(job, cfg)[0]:
            continue
        if job["key"] in jobs:
            if not job["active"]:
                set_state(jobs[job["key"]], V.CLOSED, "marked closed on community list", today, changed)
            continue
        if not job["active"] or job["key"] in skipped:
            continue
        a, nk = V.ats_id(job["url"]), name_key(job)
        if (a and a in seen_ids) or nk in seen_names:
            continue  # already tracked from a company board
        seen_names.add(nk)
        if a:
            seen_ids.add(a)
        candidates.append(job)

    if not candidates:
        print("  nothing new on the community list")
        skipped_file.write_text(json.dumps(skipped))
        return []
    print(f"  {len(candidates)} new listing(s) — checking each is still open…")
    results = run_verify([c["url"] for c in candidates], s.get("workers") or cfg.get("verify", {}).get("workers", 10))
    added, closed = [], 0
    for c, (state, how, desc) in zip(candidates, results):
        if state == V.CLOSED:
            closed += 1
            skipped[c["key"]] = today
            continue
        c["description"] = desc or "(no description captured — open the link)"
        rec = add_job(jobs, c, today)
        set_state(rec, state, how, today, {})
        added.append(rec)
    skipped_file.write_text(json.dumps(skipped))
    counts = {lbl: sum(r["open_state"] == st for r in added) for st, lbl in V.LABELS.items() if st != V.CLOSED}
    print(f"  added {len(added)} ({', '.join(f'{v} {k.lower()}' for k, v in counts.items())}); "
          f"skipped {closed} already closed")
    return added


def recheck(cfg: dict, jobs: dict, today: str, changed: dict, skip: set = frozenset(),
            ok_boards: set = frozenset(), force: bool = False, keys: list[str] | None = None) -> list[dict]:
    days = cfg.get("verify", {}).get("recheck_days", 2)
    if keys is not None:
        due = [jobs[k] for k in keys]
    else:
        due = []
        for r in jobs.values():
            src, _, rest = r["key"].partition(":")
            if r["key"] in skip or r.get("open_state") == V.CLOSED or not check_url(r):
                continue
            if is_done(r):
                continue
            if src in BOARD_SOURCES and (src, rest.split(":")[0]) in ok_boards:
                continue  # already settled by this run's board fetch
            if force or _days_since(r.get("checked")) >= days:
                due.append(r)
    if not due:
        return []
    print(f"Re-checking {len(due)} posting(s)…")
    results = run_verify([check_url(r) for r in due], cfg.get("verify", {}).get("workers", 10))
    before = len(changed)
    for r, (state, how, desc) in zip(due, results):
        set_state(r, state, how, today, changed)
        p = store.desc_path(r["key"])
        if desc and (not p.exists() or "no description captured" in p.read_text()[:600]):
            store.save_description(r["key"], {**r, "description": desc})
    print(f"  {len(changed) - before} changed state")
    return due


def cmd_verify(cfg: dict, args) -> None:
    jobs = store.load()
    today = date.today().isoformat()
    changed: dict[str, dict] = {}
    keys = None
    if args.jobs:
        keys = []
        for k in args.jobs:
            j = store.find(jobs, k)
            if not j:
                sys.exit(f"No tracked job matches {k!r}")
            keys.append(j["key"])
    checked = recheck(cfg, jobs, today, changed, force=args.all or bool(keys), keys=keys)
    store.save(jobs)
    for r in checked if keys else changed.values():
        print(f"  {r['open_label']:<11} {r['company']} — {r['title']}  ({r.get('check_note', '')})")
    if not checked:
        print("Nothing due for a re-check (use --all to force).")
    if changed and not args.no_sheet:
        push(list(changed.values()))


def push(records: list[dict], overwrite: bool = False) -> None:
    if not sheet.load_secrets():
        print("  (sheet not configured — skipped; see README 'Google Sheet setup')")
        return
    records = [r for r in records if r.get("url")]  # rows without a link can't be matched
    try:
        res = sheet.upsert(records, overwrite=overwrite)
        print(f"  sheet: {res['added']} added, {res['updated']} updated")
    except Exception as e:
        print(f"  sheet push FAILED: {e}\n  (data is saved locally; run `python3 main.py sync` later)")


def write_digest(new: list[dict], today: str):
    d = store.DATA / "digests"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{today}.md"
    lines = [f"# New internships — {today}\n",
             "| Company | Role | Location | Posted | Still open? | Key |", "|---|---|---|---|---|---|"]
    for j in sorted(new, key=lambda j: (j["company"], j["title"])):
        lines.append(f"| {j['company']} | [{j['title']}]({j['url']}) | {j['location']} | "
                     f"{j['posted']} | {j.get('open_label', '')} | `{j['key']}` |")
    mode = "a" if path.exists() else "w"
    with path.open(mode) as fh:
        fh.write("\n".join(lines) + "\n\n")
    return path


# ------------------------------------------------------------------ unscored

QUAL_TERMS = (r"(minimum qualifications|basic qualifications|preferred qualifications|qualifications|"
              r"requirements|what you.?ll need|what you bring|you have|you might be a fit|who you are|"
              r"what we.?re looking for|about you|you should have|you may be a good fit|experience|"
              r"skills|education)")
QUAL_HEADING_RE = re.compile(rf"^[ \t]*(?:[A-Za-z']+ ){{0,3}}{QUAL_TERMS}\b[^\n]{{0,30}}$", re.I | re.M)
QUAL_ANY_RE = re.compile(QUAL_TERMS, re.I)


def excerpt(text: str, n: int = 1200) -> str:
    """Jump to the qualifications section (a heading if possible) — that's what scoring needs."""
    m = QUAL_HEADING_RE.search(text)
    if not m:  # avoid boilerplate like "pay depends on qualifications…" near the end
        m = next((x for x in QUAL_ANY_RE.finditer(text) if x.start() < len(text) * 0.7), None)
    start = m.start() if m else 0
    chunk = text[start:start + n]
    return re.sub(r"\n{2,}", "\n", chunk).strip()


def cmd_unscored(cfg: dict, args) -> None:
    jobs = store.load()
    todo = [j for j in jobs.values() if not str(j.get("score", "")).strip() and j.get("open_state") != V.CLOSED]
    todo.sort(key=lambda j: j.get("first_seen", ""), reverse=True)
    print(f"{len(todo)} unscored job(s); showing {min(args.n, len(todo))}\n")
    for j in todo[:args.n]:
        p = store.desc_path(j["key"])
        desc = p.read_text() if p.exists() else ""
        print(f"=== {j['key']}\n{j['company']} — {j['title']}\n{j['location']} | posted {j['posted']} | "
              f"{j.get('open_label', 'Unverified')} (checked {j.get('checked', 'never')})\n"
              f"{j['url']}\ndescription file: {p.relative_to(store.ROOT)}\n--- excerpt ---\n"
              f"{excerpt(desc)}\n")


# ------------------------------------------------------------------ pull / list

def norm_link(u: str) -> str:
    # keep the query string: some boards put the job id there (…/jobs?gh_jid=123)
    return re.sub(r"#.*$", "", (u or "").strip()).rstrip("/").lower()


def pull(jobs: dict[str, dict]) -> tuple[int, int]:
    """Merge the sheet into the local store. The sheet wins for score/status/notes;
    rows you added to the sheet by hand are imported as 'sheet:' jobs."""
    by_link = {norm_link(j.get("url", "")): j for j in jobs.values() if j.get("url")}
    changed = imported = 0
    for r in sheet.list_rows():
        local = by_link.get(norm_link(r.get("link", ""))) if r.get("link") else None
        if local:
            for field in ("score", "status", "notes", "decision", "date_applied"):
                if r.get(field) and str(r[field]) != str(local.get(field, "")):
                    local[field] = r[field]
                    changed += 1
            continue
        key = "sheet:" + (r.get("link") or f"{r.get('company')}|{r.get('role')}")
        if key in jobs:
            jobs[key].update({f: r.get(f, "") for f in ("score", "status", "notes", "decision", "date_applied",
                                                         "location", "url")})
            continue
        jobs[key] = {
            "key": key, "source": r.get("source") or "Manual", "company": r.get("company", ""),
            "title": r.get("role", ""), "location": r.get("location", ""), "url": r.get("link", ""),
            "posted": r.get("posted", ""), "first_seen": r.get("date_found", ""), "last_seen": "",
            "score": r.get("score", ""), "status": r.get("status", ""), "notes": r.get("notes", ""),
            "decision": r.get("decision", ""), "date_applied": r.get("date_applied", ""),
        }
        imported += 1
    return changed, imported


def _score(j: dict) -> float:
    try:
        return float(j.get("score") or -1)
    except ValueError:
        return -1


def _age_days(j: dict) -> int | None:
    """Days since the posting went up (falls back to when we first saw it). None if unknown."""
    from datetime import date as _date
    fields = ("posted",) if j.get("backfill") else ("posted", "first_seen")
    for field in fields:
        try:
            return (_date.today() - _date.fromisoformat(str(j.get(field, "")))).days
        except ValueError:
            continue
    return None


def _age_label(j: dict) -> str:
    d = _age_days(j)
    if d is None:
        return "?"
    if d < 60:
        return f"{d}d"
    return f"{d // 30}mo"


def _recency_rank(j: dict) -> str:
    """Sort key: newest posting first. Unknown dates sort last."""
    return j.get("posted") or ("" if j.get("backfill") else j.get("first_seen")) or ""


def _oldest_first_key(j: dict) -> tuple:
    """Sort key: oldest posting first (it's the likeliest to fill or close), best score breaks ties.
    Unknown dates sort last."""
    d = _recency_rank(j)
    return (d == "", d, -_score(j))


def cmd_list(cfg: dict, args) -> None:
    jobs = store.load()
    if not args.offline and sheet.load_secrets():
        try:
            changed, imported = pull(jobs)
            store.save(jobs)
            print(f"(pulled sheet: {changed} field update(s), {imported} manual row(s) imported)\n")
        except Exception as e:
            print(f"(couldn't reach sheet, showing local data: {e})\n")

    rows = list(jobs.values())
    if not args.all:  # hide closed postings unless you've already acted on them
        rows = [j for j in rows if j.get("open_state") != V.CLOSED or j.get("status")]
    if args.status:
        rows = [j for j in rows if args.status.lower() in str(j.get("status", "")).lower()]
    if args.company:
        rows = [j for j in rows if args.company.lower() in j.get("company", "").lower()]
    if args.min_score is not None:
        rows = [j for j in rows if _score(j) >= args.min_score]
    if args.within_days is not None:
        rows = [j for j in rows if (_age_days(j) is not None and _age_days(j) <= args.within_days)]
    if args.sort == "oldest":  # oldest posting first, score breaks ties
        rows.sort(key=_oldest_first_key)
    elif args.sort == "recent":  # newest posting first, score breaks ties
        rows.sort(key=lambda j: (_recency_rank(j), _score(j)), reverse=True)
    else:  # best score first, newest posting breaks ties
        rows.sort(key=lambda j: (_score(j), _recency_rank(j)), reverse=True)

    print(f"{'Score':>5}  {'Age':>4}  {'Status':<11} {'Open?':<11} {'Company':<18} {'Role':<48} Location")
    print("-" * 124)
    for j in rows:
        print(f"{str(j.get('score') or '–'):>5}  {_age_label(j):>4}  {str(j.get('status') or ''):<11.11} "
              f"{j.get('open_label', 'Unverified'):<11.11} {j['company']:<18.18} "
              f"{j['title']:<48.48} {j.get('location', '')[:28]}")
    hidden = "" if args.all else " Closed postings you haven't acted on are hidden (--all shows them)."
    print(f"\n{len(rows)} job(s).{hidden}")


# ------------------------------------------------------------------ update / sync / check

def cmd_update(cfg: dict, args) -> None:
    jobs = store.load()
    j = store.find(jobs, args.job)
    if not j:
        sys.exit(f"No tracked job matches {args.job!r}")
    for field in ("score", "notes", "status", "decision"):
        val = getattr(args, field)
        if val is not None:
            j[field] = val
    store.save(jobs)
    print(f"Updated {j['company']} — {j['title']}: score={j['score']} status={j['status']!r}")
    if args.status is not None:
        _sort_and_report(jobs)
    if not args.no_sheet:
        push([j], overwrite=True)


def prep_job(jobs: dict, j: dict, no_sheet: bool, no_open: bool, in_loop: bool = False,
             autofill: bool = False, hands_off: bool = False) -> bool:
    """Verify the job is open, build its packet, open Chrome + Finder. False if it's closed."""
    from jobfinder import prep
    print(f"Checking {j['company']} — {j['title']} is still open…")
    changed: dict = {}
    state, how, _ = V.verify(check_url(j))
    set_state(j, state, how, date.today().isoformat(), changed)
    store.save(jobs)
    if changed and not no_sheet:
        push(list(changed.values()))
    if j["open_state"] == V.CLOSED:
        print(f"  ✗ Closed ({how}). Not preparing an application.")
        return False
    print(f"  {j['open_label']} ({j.get('check_note', how)})")
    if j["open_state"] != V.OPEN:
        print("  → couldn't fully confirm; open the link and check it's still accepting applications.")

    out = prep.build(j, j["open_label"], j.get("check_note", how), autofill=autofill, hands_off=hands_off)
    rel = out["folder"].relative_to(store.ROOT)
    print(f"\nPacket: {rel}/  (job.md, answers.md, chrome_prompt.txt)")
    if out["missing"]:
        print("  ⚠ profile.toml is missing fields most forms require: " + ", ".join(out["missing"]))
    if not out["has_answers"]:
        print(f"  • No job-specific answers yet. For essay questions, paste them into {rel}/answers.md\n"
              f"    and ask Claude Code to draft answers, then prep this job again.")
    print(f"  • Resume to upload: {out['resume'].relative_to(store.ROOT) if out['resume'] else '(no PDF found in resumes/)'}")

    # Claude in Chrome can't read local files, so open the posting and reveal the resume
    # in Finder — you drag the PDF onto the form's upload field yourself.
    opened = False
    if not no_open:
        import subprocess
        try:
            # -g = open in the background, so whatever you're working on keeps focus
            subprocess.run(["open", "-g", "-a", "Google Chrome", j["url"]], check=True)
            if out["resume"]:
                subprocess.run(["open", "-g", "-R", str(out["resume"])], check=True)
            opened = True
        except (OSError, subprocess.CalledProcessError):
            pass
    print("\nNext:")
    print(f"  1. {'Posting opened in a background Chrome tab' if opened else 'Open ' + j['url'] + ' in Chrome'}")
    from_finder = " from the Finder window" if opened and out["resume"] else ""
    if autofill:
        # The autofill button needs the resume already attached, so drag it first.
        print(f"  2. Drag the resume{from_finder} onto the 'Autofill with resume' button "
              "(or the upload field). Claude can't attach files.")
        print("  3. Open the Claude side panel and paste the prompt " +
              ("(already copied to your clipboard)" if out["copied"] else f"from {rel}/chrome_prompt.txt") +
              " — Claude clicks autofill and checks the fields.")
        print("  4. Review every field and click Submit yourself")
    else:
        print("  2. Open the Claude side panel and paste the prompt " +
              ("(already copied to your clipboard)" if out["copied"] else f"from {rel}/chrome_prompt.txt"))
        print("  3. Drag the resume" + from_finder + " onto the upload field. Claude can't attach files.")
        print("  4. Review every field and click Submit yourself")
    if not in_loop:
        print(f"  5. python3 main.py applied \"{j['key']}\"")
    return True


def cmd_prep(cfg: dict, args) -> None:
    jobs = store.load()
    j = store.find(jobs, args.job)
    if not j:
        sys.exit(f"No tracked job matches {args.job!r}")
    if not prep_job(jobs, j, args.no_sheet, args.no_open, autofill=args.autofill, hands_off=args.hands_off):
        sys.exit(1)


def mark_applied(j: dict) -> None:
    j["status"] = "Applied"
    j["date_applied"] = j.get("date_applied") or date.today().isoformat()
    if not j.get("decision"):
        j["decision"] = "Pending"


def cmd_applied(cfg: dict, args) -> None:
    jobs = store.load()
    j = store.find(jobs, args.job)
    if not j:
        sys.exit(f"No tracked job matches {args.job!r}")
    mark_applied(j)
    store.save(jobs)
    print(f"Marked Applied: {j['company']} — {j['title']}")
    _sort_and_report(jobs)
    if not args.no_sheet:
        push([j], overwrite=True)


def _score(j: dict) -> float:
    try:
        return float(j.get("score"))
    except (TypeError, ValueError):
        return -1.0


def _ask(prompt: str, choices: str) -> str:
    """Read one choice; Enter → first choice. Ctrl+C / Ctrl+D → 'q'."""
    while True:
        try:
            a = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return "q"
        a = a[:1] or choices[0]
        if a in choices:
            return a
        print(f"  (type one of: {', '.join(choices)})")


def cmd_apply(cfg: dict, args) -> None:
    """Go through open, not-yet-applied jobs one at a time until you quit."""
    jobs = store.load()
    if not args.no_sheet and sheet.load_secrets():
        try:
            pull(jobs)  # pick up statuses you changed in the sheet
            store.save(jobs)
        except Exception as e:
            print(f"  (couldn't read the sheet: {e}; using local data)")

    def todo(j: dict) -> bool:
        return (j.get("open_state") != V.CLOSED and not is_done(j)
                and str(j.get("status", "")).strip().lower() != "applied"
                and bool(j.get("url"))
                and (args.include_passed or not j.get("passed"))
                and (args.min_score is None or _score(j) >= args.min_score)
                and (not args.company or args.company.lower() in j.get("company", "").lower()))

    queue = [j for j in jobs.values() if todo(j)]
    if args.within_days is not None:
        queue = [j for j in queue if _age_days(j) is not None and _age_days(j) <= args.within_days]
    if args.sort == "oldest":  # oldest postings first (before they go stale), then best score
        queue.sort(key=_oldest_first_key)
    elif args.sort == "recent":  # newest postings first, then best score
        queue.sort(key=lambda j: -_score(j))
        queue.sort(key=_recency_rank, reverse=True)
    else:  # best score first, newest postings break ties
        queue.sort(key=_recency_rank, reverse=True)
        queue.sort(key=lambda j: -_score(j))
    if not queue:
        sys.exit("Nothing left to apply to with those filters.")
    unscored = sum(1 for j in queue if _score(j) < 0)
    print(f"{len(queue)} job(s) to go through" +
          (f" ({unscored} unscored — ask Claude Code to score them so the best come first)" if unscored else "") +
          ".\nEnter = prep this one · s = skip for now · x = not interested (hide it) · q = quit\n")

    applied = 0
    for n, j in enumerate(queue, 1):
        score = f"score {j['score']}" if _score(j) >= 0 else "unscored"
        print(f"\n[{n}/{len(queue)}] {j['company']} — {j['title']}\n"
              f"  {j.get('location', '')} | {j.get('open_label', 'Unverified')} | {score}"
              + (f" — {j['notes']}" if j.get("notes") else ""))
        a = _ask("  → [Enter] prep  [s] skip  [x] not interested  [q] quit: ", "psxq")
        if a == "q":
            break
        if a == "s":
            continue
        if a == "x":
            j["passed"] = date.today().isoformat()
            store.save(jobs)
            continue
        print()
        if not prep_job(jobs, j, args.no_sheet, args.no_open, in_loop=True, autofill=args.autofill,
                        hands_off=args.hands_off):
            continue
        a = _ask("\n  When you're done → [a] I submitted it  [s] didn't apply, next  [x] not interested  [q] quit: ",
                 "asxq")
        if a == "a":
            mark_applied(j)
            store.save(jobs)
            applied += 1
            print(f"  ✓ Marked Applied")
            _sort_and_report(jobs)
            if not args.no_sheet:
                push([j], overwrite=True)
        elif a == "x":
            j["passed"] = date.today().isoformat()
            store.save(jobs)
        if a == "q":
            break
    print(f"\nDone for now — {applied} marked Applied this session. Run `python3 main.py apply` to pick up again.")


def _sort_and_report(jobs: dict) -> None:
    from jobfinder import prep
    for name, bucket in prep.sort_folders(jobs):
        print(f"  → moved applications/{name}/ to applications/{bucket}/")


def cmd_organize(cfg: dict, args) -> None:
    """Sort every application folder into applied/ or not_applied/ by tracked status."""
    from jobfinder import prep
    jobs = store.load()
    if not args.offline and sheet.load_secrets():
        try:
            pull(jobs)  # pick up statuses you changed in the sheet
            store.save(jobs)
        except Exception as e:
            print(f"  (couldn't read the sheet: {e}; using local data)")
    moved = prep.sort_folders(jobs)
    for name, bucket in moved:
        print(f"  moved {name}/ → {bucket}/")
    print(f"Done: {len(moved)} folder(s) moved. applied/ = {sum(1 for _ in prep.APPLIED_DIR.glob('*')) if prep.APPLIED_DIR.exists() else 0}, "
          f"not_applied/ = {sum(1 for _ in prep.NOT_APPLIED_DIR.glob('*')) if prep.NOT_APPLIED_DIR.exists() else 0}")


def cmd_sync(cfg: dict, args) -> None:
    jobs = store.load()
    if not sheet.load_secrets():
        sys.exit("Sheet not configured — fill in secrets.toml (see README).")
    changed, imported = pull(jobs)  # pull first so your sheet edits win
    store.save(jobs)
    print(f"Pulled: {changed} field update(s), {imported} manual row(s). Pushing {len(jobs)} job(s)…")
    push(list(jobs.values()))


def cmd_sheet_check(cfg: dict, args) -> None:
    try:
        out = sheet.ping()
    except Exception as e:
        sys.exit(f"Sheet check failed: {e}")
    print(f"Connected to tab '{out.get('sheet')}' ({out.get('rows')} rows).")
    if out.get("size"):
        print(f"Tab size: {out['size']}")
    print("Column mapping:")
    for field, header in out.get("columns", {}).items():
        print(f"  {field:<10} -> {header or '(missing — will be added on first push)'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    f = sub.add_parser("fetch")
    f.add_argument("--no-sheet", action="store_true", help="don't push to Google Sheets")
    ls = sub.add_parser("list")
    ls.add_argument("--status")
    ls.add_argument("--company")
    ls.add_argument("--min-score", type=float)
    ls.add_argument("--offline", action="store_true", help="don't pull from the sheet first")
    ls.add_argument("--all", action="store_true", help="include closed postings")
    ls.add_argument("--within-days", type=int, help="only postings that went up in the last N days")
    ls.add_argument("--sort", choices=["score", "oldest", "recent"], default="score",
                    help="score = best fit first (default); oldest = longest-open postings first; "
                         "recent = newest postings first")
    v = sub.add_parser("verify")
    v.add_argument("jobs", nargs="*", help="job keys or URLs (default: everything due)")
    v.add_argument("--all", action="store_true", help="re-check every non-closed job now")
    v.add_argument("--no-sheet", action="store_true")
    u = sub.add_parser("unscored")
    u.add_argument("-n", type=int, default=15)
    up = sub.add_parser("update")
    up.add_argument("job", help="job key (e.g. greenhouse:stripe:123) or posting URL")
    up.add_argument("--score")
    up.add_argument("--notes")
    up.add_argument("--status", help='e.g. "Applied", "Not Applied", "Not Avaliable"')
    up.add_argument("--decision", help='e.g. "Pending", "Rejected", "Offer"')
    up.add_argument("--no-sheet", action="store_true")
    pr = sub.add_parser("prep")
    pr.add_argument("job", help="job key or posting URL")
    pr.add_argument("--no-sheet", action="store_true")
    pr.add_argument("--no-open", action="store_true", help="don't open Chrome / Finder")
    pr.add_argument("--autofill", action="store_true",
                    help="tell Claude in Chrome to click the 'Autofill with resume' button (fewer clicks)")
    pr.add_argument("--hands-off", action="store_true",
                    help="Claude decides on costly/optional fields itself, skips instead of pausing, and moves on")
    ay = sub.add_parser("apply", help="go through open jobs one by one until you quit")
    ay.add_argument("--min-score", type=float, help="only jobs scored at least this")
    ay.add_argument("--company", help="only this company")
    ay.add_argument("--include-passed", action="store_true", help="also show jobs you marked not interested")
    ay.add_argument("--no-open", action="store_true", help="don't open Chrome / Finder")
    ay.add_argument("--autofill", action="store_true",
                    help="tell Claude in Chrome to click the 'Autofill with resume' button (fewer clicks)")
    ay.add_argument("--within-days", type=int, help="only postings that went up in the last N days")
    ay.add_argument("--sort", choices=["score", "oldest", "recent"], default="oldest",
                    help="oldest = longest-open postings first, before they go stale (default); "
                         "score = best fit first; recent = newest postings first")
    ay.add_argument("--hands-off", action="store_true",
                    help="Claude decides on costly/optional fields itself, skips instead of pausing, and moves on")
    ay.add_argument("--no-sheet", action="store_true")
    ap_ = sub.add_parser("applied")
    ap_.add_argument("job", help="job key or posting URL")
    ap_.add_argument("--no-sheet", action="store_true")
    org = sub.add_parser("organize", help="sort application folders into applied/ and not_applied/")
    org.add_argument("--offline", action="store_true", help="don't pull statuses from the sheet first")
    sub.add_parser("sync")
    sub.add_parser("sheet-check")
    args = ap.parse_args()

    cfg = load_config()
    if args.cmd in (None, "fetch"):
        if args.cmd is None:
            args.no_sheet = False
        cmd_fetch(cfg, args)
    else:
        {"list": cmd_list, "verify": cmd_verify, "prep": cmd_prep, "apply": cmd_apply, "applied": cmd_applied, "unscored": cmd_unscored, "update": cmd_update, "sync": cmd_sync,
         "sheet-check": cmd_sheet_check, "organize": cmd_organize}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
