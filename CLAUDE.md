# JobFinder — instructions for Claude

Andy's internship pipeline. Three stages, three owners:

1. **Finding** — `python3 main.py` (plain code, no AI). Pulls the Greenhouse / Lever / Ashby boards
   listed in `config.toml`, the extra companies from the `jobwatch-engine` clone (`[engine]`:
   its Greenhouse/Lever/Ashby boards via our fetchers, plus Workday / Oracle / Amazon / IBM via
   `jobfinder/engine_export.py` in the engine's venv; never edit that repo), plus the community Summer 2027 list, filters by keywords, **checks each
   posting is still open** (`jobfinder/verify.py`), saves to `data/`, and pushes to Google Sheets.
2. **Scoring & tailoring** — you (Claude). Judgment and writing.
3. **Submitting** — Andy, with Claude in Chrome pre-filling forms. **Never submit an application.**

## Candidate profile (from `resumes/`, verify against the latest resume)

- Binghamton University, B.S. Computer Science, **graduating May 2029** (sophomore in 2026–27),
  GPA 3.8. Courses: DSA, Operating Systems, Hardware Fundamentals.
- Data Science Intern, PatternGeeks (Aug–Sep 2026): PyTorch, transformers on pooled EEG data,
  seizure detection, Azure, frequency-domain signal processing.
- Projects: EEG sleep-stage analysis (MNE, YASA, LightGBM), Arduino/C++ autonomous vehicle,
  Bootstrap e-commerce site with PayPal checkout, ChatGPT-API diet chatbot (America on Tech).
- Skills: Python, Java, JavaScript, Lua, HTML/CSS; PyTorch, Pandas; Azure, Docker, Git.
- Based in New York. *Assumed* preferences (ask Andy to confirm and update this section):
  ML / data science / SWE roles; NYC preferred, other US cities and remote fine.

## Scoring jobs

1. `python3 main.py unscored -n 20` shows unscored jobs that aren't closed, with a qualifications excerpt.
   Open the full `data/descriptions/<key>.txt` when the excerpt isn't enough.
2. Score each job **1–10** using this rubric:
   - **Eligibility (gate).** If the posting requires a graduation window that excludes May 2029
     (for example "graduating Dec 2027 – Jun 2028"), or requires a PhD/MS or junior/senior standing,
     score **≤ 3** and say why. Programs aimed at freshmen and sophomores (e.g. "Explore",
     "STEP", "early talent", "sophomore") get **+2**.
   - **Skill match.** Python/PyTorch/ML/data/signal processing are strongest; general SWE is
     good; web frontend is OK; hardware/FPGA/trading-only roles are weaker.
   - **Location.** NYC or remote: small boost. Non-US: ≤ 2.
   - **Season.** Summer 2027 is the target. Earlier seasons that have already passed: ≤ 2.
3. Record each score:
   `python3 main.py update <key> --score 7 --notes "one short sentence: why, plus any blocker"`
   This saves locally and updates the sheet.

## Tailoring a resume

- **First run `python3 main.py verify <key>`.** If it says Closed, stop and tell Andy. If it
  says Unverified or Likely open, mention that and suggest he open the link to confirm.
- Needs the LaTeX source at `resumes/resume.tex`. If it's missing, ask Andy for it.
- Write to `resumes/tailored/<company>_<short-role>.tex`. Never edit `resume.tex` itself.
- Reorder and rephrase existing bullets, skills and projects so the strongest matches with the
  posting come first and use its vocabulary **where that's truthful**. **Never invent**
  experience, metrics, tools or dates. Keep it to one page and make sure it still compiles.
- Afterwards, list the changes in 3–5 bullets so Andy can review them.
- `pdflatex` isn't installed. Suggest Overleaf, or `brew install --cask basictex`.
- If asked, draft short answers to application questions ("Why X?") as plain text in
  `resumes/tailored/<company>_<short-role>_answers.md`.

## Preparing an application

- `profile.toml` is Andy's applicant info. Read it for facts about him, but **never edit it
  without asking**, and never fill blanks with guesses.
- `python3 main.py prep <key>` verifies the job is open and creates `applications/not_applied/<company>_<role>/` (moved to `applications/applied/` once marked Applied; `python3 main.py organize` re-sorts them).
- When Andy pastes a form's custom questions into that folder's `answers.md`, draft answers
  below each question. Use only facts from `profile.toml` and the resume, tie them to the
  job description in `job.md`, and match the length limit. Use a plain, specific, first-person
  voice and keep it honest. Then tell him to edit them and re-run `prep` so the prompt includes them.
- Andy submits. After he does, `python3 main.py applied <key>`.

## Filling applications with Claude in Chrome (from Claude Code)

When Andy asks to "fill the top N applications" (or similar):
1. Pick jobs with `python3 main.py list --min-score 7 --sort oldest` (skip Applied / closed). Oldest
   postings go first because they're the likeliest to fill or close soon; score breaks ties. Run `prep <key>`
   with `--no-open` for each so the job is verified and `applications/{applied,not_applied}/<…>/` exists.
2. Use the connected Chrome ("Main email"). Work only in your own tab group, one new tab per job.
3. Fill fields only from `profile.toml`, the resume, and that job's `answers.md`. Never invent.
4. **Never click Submit / Send / Complete.** Never create accounts, enter passwords, or solve
   CAPTCHAs; stop and list those for Andy. Leave essay questions blank unless `answers.md` has them.
5. Try `file_upload` with the resume PDF; if it's rejected, list "upload resume" for Andy.
6. **If you get stuck on a field or section** (a dropdown that won't select, an iframe you can't reach,
   autocomplete that won't register, a widget that misbehaves after one or two retries), don't keep
   retrying. Note it (field + what went wrong), skip it, and move on to the next field. Report all
   skipped items in the final list so Andy can finish them.
7. Leave each filled tab open. After each job, write `progress.md` in its application folder: URL,
   date, fields filled, fields skipped (and why), what's left for Andy. This way nothing is lost if the
   Chrome tab group goes away (the extension deletes its group when Claude Code exits).
   Finish with a list: job, tab, what's left for Andy. End by reminding him to **ungroup or drag the
   tabs out of the Claude tab group before quitting Claude Code**, or the filled tabs get closed.
8. Only after Andy says he submitted: `python3 main.py applied <key>`.

**Hands-off runs** (when Andy says "hands-off", "run it yourself", or passes `--hands-off`):
- Use `prep <key> --hands-off` (add `--autofill` if the posting has an autofill button) so the
  prompt carries the autonomy rules. Don't pause between fields or between jobs to ask Andy.
- Decide costly or optional items yourself (skip them and log them). Keep going to the next job
  without waiting for Andy. Only Submit, accounts, passwords and CAPTCHAs are hard stops: skip
  the rest of that job, note it, and move on.
- Work in order through the batch, leaving each tab open. Finish with one list covering every job:
  filled / skipped with reason / needs Andy.

## Status values used in the sheet

The script writes into Andy's own tracker tab (headers on row 9). Use his vocabulary:
- **App Status:** `Applied`, `Not Applied`, `Not Avaliable` (his spelling; keep it so it matches his existing rows).
- **Decision:** `Pending`, `Rejected`, `Offer` (and `Interview` / `OA` if he adds them).

Set them with `python3 main.py update <key> --status "Not Applied"` or `--decision Rejected`.
`applied <key>` sets App Status = Applied, Date Applied = today, Decision = Pending.
Andy may also edit the sheet directly.
`python3 main.py list` pulls those edits back into the local data.

## Code notes

- Standard library only (Python 3.11+, uses `tomllib`). Don't add dependencies without asking.
- `data/jobs.json` is the local store and duplicate check. Keys look like `greenhouse:stripe:12345`.
- Sheet bridge: `apps_script/Code.gs` (an Apps Script web app) and `jobfinder/sheet.py`. Columns
  are matched by header name. A sync only fills blank cells, so edits made in the sheet win;
  `update` overwrites them.
