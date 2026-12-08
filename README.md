# JobFinder

Finds internship postings, tracks them in Google Sheets, and hands the judgment work to Claude.

cd ~/Projects/JobFinder && python3 main.py


| Stage | Who | How |
|---|---|---|
| Find | this script | Greenhouse / Lever / Ashby job boards, the jobwatch-engine company list (adds Workday / Oracle / Amazon / IBM), and the community Summer 2027 list, keyword filters |
| Verify open | this script | Checks every posting is still accepting applications (see below) |
| Score & tailor | Claude (Claude Code in this folder) | Follows `CLAUDE.md` |
| Submit | you | Claude in Chrome pre-fills the form; you review and click Submit |

No API keys and no `pip install`. It's standard-library Python 3.11+.

**Optional: jobwatch-engine.** If `../jobwatch-engine` is cloned, `[engine]` in `config.toml` pulls in its
companies. Its Greenhouse/Lever/Ashby boards use JobFinder's own fetchers. Workday, Oracle, Amazon and IBM
run through `jobfinder/engine_export.py` inside the engine's own venv (`cd ../jobwatch-engine && python3 -m venv
.venv && .venv/bin/pip install -r requirements.txt`), so JobFinder itself still needs no installs. Jobs from
the first engine run that have no posting date are marked as backlog (age `?`) so `--sort recent` isn't fooled.

## Quick start

```bash
cd ~/Projects/JobFinder
python3 main.py                 # fetch new internships (pushes to the sheet once set up)
python3 main.py list            # pull the sheet and show everything in the terminal
python3 main.py list --min-score 7
python3 main.py list --status applied
```

New postings also go into `data/digests/<date>.md` (a table with links) and `data/jobs.csv`.

## Sources

1. **Company boards** in `config.toml` (Greenhouse, Lever, Ashby): about 65 companies.
2. **Community internship list**: [SimplifyJobs/Summer2027-Internships](https://github.com/SimplifyJobs/Summer2027-Internships).
   This adds companies on Workday, Oracle and custom career sites (NVIDIA, AMD, banks…). It's
   filtered by season, category, degree level, location and stricter title keywords (all under
   `[simplify]` in `config.toml`), and anything already found on a company board is skipped.
   Filter changes only affect listings found from then on.

LinkedIn and Handshake aren't scraped: both forbid it, and it could get your accounts locked.
Use their email alerts and add good finds to the sheet by hand. `list` picks them up, and the
next run checks whether they're still open.

## "Is it still open?" verification

Every job has an open state, shown in the **Still Open?** sheet column and in `list`:

| State | Meaning |
|---|---|
| Open | The company's hiring system says the posting is live |
| Likely open | The page loads with no "closed" notice, but the site can't be checked more precisely |
| Closed | It's gone (removed from the board, 404/410, "no longer accepting applications"…) |
| Unverified | The site blocks automated checks (e.g. Tesla). Check by hand. |

How each posting is checked:
- **Company-board jobs:** open if they're still listed. Once they disappear from the board they're marked Closed.
- **Community-list jobs:** checked through the hiring system's own API where there is one
  (Greenhouse, Lever, Ashby, Workday, Oracle, Workable), otherwise by loading the page.
  They're checked **before** being added (already-closed ones are skipped) and re-checked every
  `recheck_days` (default 2).
- **Rows you add by hand:** checked the same way.
- A failed check (timeout, blocked) never downgrades an Open job; it's retried next run.
- If something you've applied to closes, `fetch` prints a ⚠ line.
- `list` hides closed postings unless you've set a status on them (`--all` shows everything).

Before applying, re-check a job with `python3 main.py verify <key or link>`.

## Google Sheet setup (one time, about 3 minutes)

The script talks to your sheet through a small Apps Script that runs as your Google account,
so there's no Google Cloud project or OAuth setup.

1. Open the sheet in Chrome (your main Gmail account) → **Extensions → Apps Script**.
2. Delete the placeholder code. Paste in all of `apps_script/Code.gs` (the secret token is
   already filled in) and click **Save**.
3. **Deploy → New deployment** → gear icon → **Web app**.
   - Execute as: **Me**
   - Who has access: **Anyone** (requests still need the secret token)
   - Click **Deploy** and approve the permissions prompt. Google warns that the app is
     "unverified" because it's your own script: **Advanced → Go to (project) → Allow**.
4. Copy the **Web app URL** (ends in `/exec`) into `secrets.toml` as `webapp_url`.
5. Check the connection: `python3 main.py sheet-check`. It shows which of your existing columns
   each field maps to. Missing columns are added on the first push.

   The script writes into your tracker tab below your header row (`HEADER_ROW = 9` in `Code.gs`)
   and never touches the to-do area above it. It uses your columns (Job Title,
   Company/Organization, App Status, Decision, Location, Date Applied) and adds Link, Still Open?,
   Fit Score, Notes, Date Found, Posted and Source to the right. New rows copy the formatting and
   dropdowns of your first job row.
6. Push everything found so far: `python3 main.py sync`.

Claude in Chrome can do steps 1–4 for you: ask it to "open Extensions → Apps Script on this
sheet, paste this code, and deploy it as a web app".

If you change `Code.gs` later, use **Deploy → Manage deployments → Edit → New version** so the
URL stays the same.

## Daily workflow

1. `python3 main.py` finds new postings.
2. In Claude Code (in this folder): **"score the unscored jobs"**. Claude reads the
   descriptions and writes a 1–10 score and a short note to the sheet.
3. For the ones worth applying to: **"tailor my resume for `<job key or link>`"**. Claude
   re-checks that the posting is open first. This needs
   `resumes/resume.tex` (your LaTeX source).
   **Or just run `python3 main.py apply`:** it walks through every open job you haven't applied to,
   best score first, and does steps 4–6 for each one. Enter = prep, s = skip, x = not interested, q = quit.
   **Picking a job:** wherever a command takes `<key>`, you can give the key (`"greenhouse:lyft:8796124002"`),
   the posting link copied from the sheet, or a few search words (`"lyft data science new york"`).
   Always use quotes, and never type the `< >`. If several jobs match, it lists them with their keys.
4. `python3 main.py prep <key>` re-checks the job is open and builds
   `applications/not_applied/<company>_<role>/` (moved to `applications/applied/` once marked Applied), which holds `job.md`, `answers.md` and `chrome_prompt.txt`.
   The prompt is copied to your clipboard.
5. `prep` opens the posting in Chrome and shows your resume in Finder. Paste the prompt into the
   Claude side panel and drag the resume onto the upload field (Claude can't attach files).
   Claude fills the form and stops before Submit. **Review everything and submit it yourself.**
6. `python3 main.py applied <key>` marks it Applied in the sheet, with the date.

## Your applicant profile (`profile.toml`)

This file holds everything application forms ask: contact info, address, education, work
authorization, availability, common yes/no questions, voluntary demographic (EEO) answers,
work history and reusable short answers. It's pre-filled from your resume; fill in the blanks.

- Blank fields are never guessed. Claude in Chrome leaves them empty and lists them for you.
- Blank EEO answers become "Decline to self-identify".
- `prep` warns if fields most forms require are still blank, such as work authorization and address.
- Claude in Chrome can't read files on your computer, so `prep` puts the profile into the prompt.
- `profile.toml` and `applications/` are private (in `.gitignore`).

## All commands

```
python3 main.py [fetch] [--no-sheet]   find new postings, verify they're open, update open states
python3 main.py verify [KEY_OR_URL…] [--all]   re-check postings now (default: those due)
python3 main.py list [--status S] [--min-score N] [--company C] [--all] [--offline]
python3 main.py unscored [-n N]        unscored open jobs + qualifications excerpt (for Claude)
python3 main.py update KEY_OR_URL [--score N] [--notes TEXT] [--status S]
python3 main.py apply [--min-score 7]   go through open, unapplied jobs one by one (q to stop)
python3 main.py prep KEY_OR_URL        verify open + build application packet & Chrome prompt
python3 main.py applied KEY_OR_URL     mark Applied (date added to notes)
python3 main.py sync                   pull sheet edits, then push all jobs
python3 main.py sheet-check            test the sheet connection
```

How the sheet and the local data stay in step:
- The script only fills **blank** sheet cells, so edits you make in the sheet always win.
- `list` and `sync` pull those edits back into `data/jobs.json`.
- Rows you add to the sheet by hand show up in `list` too.

## Adding companies and tuning filters

Everything lives in `config.toml`:
- **Companies:** look at where a company's "Apply" button goes (`boards.greenhouse.io/<token>`,
  `jobs.lever.co/<token>`, `jobs.ashbyhq.com/<token>`) and add the token to that list.
  Workday and custom career sites aren't supported; add those rows to the sheet by hand.
  Big early-career programs like Google STEP and Microsoft Explore fall in that group.
- **Filters:** `title_include`, `title_exclude`, and the location include/exclude lists.
  Each January, change `"2026"` in `title_exclude` to the year that just ended.

## Run it automatically (optional)

Run daily at 9am with cron (`crontab -e`):

```
0 9 * * * cd /Users/andy/Projects/JobFinder && /opt/homebrew/bin/python3 main.py >> data/cron.log 2>&1
```

## Files

```
main.py               CLI
config.toml           companies + filters
secrets.toml          sheet URL + token (private)
jobfinder/sources.py  Greenhouse / Lever / Ashby / community-list fetchers
jobfinder/verify.py   "is it still open?" checks, one per hiring system
jobfinder/prep.py     application packets + Claude-in-Chrome prompt
profile.toml          your applicant info (private; fill this in)
applications/         one folder per job you prep; applied/ and not_applied/ (private)
jobfinder/filters.py  keyword + location filters
jobfinder/store.py    data/jobs.json, descriptions, CSV
jobfinder/sheet.py    talks to the Apps Script web app
apps_script/Code.gs   paste into the sheet's Apps Script editor
CLAUDE.md             scoring rubric + tailoring rules for Claude
data/                 local data (created on first run)
resumes/              your resume (add resume.tex for tailoring)
```
