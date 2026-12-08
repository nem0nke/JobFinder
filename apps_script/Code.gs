/**
 * JobFinder ↔ Google Sheets bridge.
 *
 * Paste this into the spreadsheet's Extensions → Apps Script editor and deploy it as a
 * Web app (Execute as: Me, Who has access: Anyone). After editing, use
 * Deploy → Manage deployments → Edit → Version: New version, so the URL stays the same.
 *
 * It runs as YOUR Google account, so no Cloud project / OAuth setup is needed.
 * Requests without the matching SECRET are rejected.
 *
 * Actions (POST JSON {token, action, ...}):
 *   ping    → tab name, header row, row count, which header each field maps to
 *   list    → all job rows as objects (so the terminal can read the sheet)
 *   upsert  → add new rows / update existing ones, matched by job link
 */

const SECRET = 'IOIGVIwis7N34Qka_iDFFfa0pyqNteDn';  // must match secrets.toml
const SHEET_GID = 433218799;  // the tab from your sheet URL (#gid=...)
const HEADER_ROW = 9;         // the row with "Job Title | Company/Organization | …"
                              // (everything above it — your to-do area — is never touched)

// Field → accepted header names (compared lower-case, punctuation removed).
// Your existing headers are matched against these; missing ones are added to the right.
const FIELDS = {
  role:         ['job title', 'role', 'title', 'position', 'job', 'position title'],
  company:      ['company organization', 'company', 'company name', 'organization', 'employer', 'firm'],
  status:       ['app status', 'application status', 'status', 'stage'],
  decision:     ['decision', 'outcome', 'result'],
  location:     ['location', 'locations', 'city'],
  date_applied: ['date applied', 'applied on', 'applied date'],
  link:         ['link', 'url', 'job link', 'posting link', 'application link', 'apply link', 'job url'],
  posting:      ['still open', 'open', 'posting status', 'is open', 'open status'],
  score:        ['fit score', 'score', 'fit', 'match', 'rating'],
  notes:        ['notes', 'note', 'comments'],
  date_found:   ['date found', 'found', 'date added', 'added'],
  posted:       ['posted', 'date posted', 'posted on'],
  source:       ['source', 'ats', 'board'],
};
const DEFAULT_HEADERS = {
  role: 'Job Title', company: 'Company/Organization', status: 'App Status', decision: 'Decision',
  location: 'Location', date_applied: 'Date Applied', link: 'Link', posting: 'Still Open?',
  score: 'Fit Score', notes: 'Notes', date_found: 'Date Found', posted: 'Posted', source: 'Source',
};
// Machine-owned fields: always refreshed (the script re-checks whether postings are open).
const ALWAYS_OVERWRITE = ['posting'];

function doPost(e) {
  try {
    const body = JSON.parse(e.postData.contents);
    if (body.token !== SECRET) return out_({ ok: false, error: 'bad token' });
    const lock = LockService.getScriptLock();
    lock.waitLock(30000);
    try {
      const sh = getSheet_();
      cleanupLegacyHeaders_(sh);
      if (body.action === 'ping') {
        const cols = mapColumns_(sh, false);
        const headers = headers_(sh);
        const named = {};
        for (const f in cols) named[f] = cols[f] ? headers[cols[f] - 1] : '';
        return out_({ ok: true, sheet: sh.getName(), header_row: HEADER_ROW,
                      rows: Math.max(sh.getLastRow() - HEADER_ROW, 0), columns: named,
                      size: { max_rows: sh.getMaxRows(), max_cols: sh.getMaxColumns(),
                              last_row: sh.getLastRow(), last_col: sh.getLastColumn() } });
      }
      if (body.action === 'list') return out_({ ok: true, rows: list_(sh) });
      if (body.action === 'upsert') return out_(Object.assign({ ok: true }, upsert_(sh, body.rows || [])));
      return out_({ ok: false, error: 'unknown action ' + body.action });
    } finally {
      lock.releaseLock();
    }
  } catch (err) {
    return out_({ ok: false, error: String(err) + (err && err.stack ? ' | ' + err.stack : '') });
  }
}

function doGet() {
  return out_({ ok: true, message: 'JobFinder bridge is running. Use POST.' });
}

// ------------------------------------------------------------------ helpers

function out_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}

function getSheet_() {
  const sh = SpreadsheetApp.getActiveSpreadsheet().getSheets().find(s => s.getSheetId() === SHEET_GID);
  if (!sh) throw new Error('No tab with gid ' + SHEET_GID + ' — update SHEET_GID in Code.gs');
  return sh;
}

/** An earlier version wrote its own headers into row 1. Clear them only if they match exactly. */
function cleanupLegacyHeaders_(sh) {
  if (HEADER_ROW === 1 || sh.getLastColumn() < 10) return;
  const legacy = ['Date Found', 'Company', 'Role', 'Location', 'Link', 'Posted', 'Source', 'Fit Score', 'Status', 'Notes'];
  const row1 = sh.getRange(1, 1, 1, 10).getValues()[0].map(v => String(v).trim());
  if (legacy.every((h, i) => row1[i] === h)) sh.getRange(1, 1, 1, 10).clearContent().setFontWeight('normal');
}

function headers_(sh) {
  if (sh.getLastColumn() === 0) return [];
  return sh.getRange(HEADER_ROW, 1, 1, sh.getLastColumn()).getValues()[0].map(h => String(h).trim());
}

const norm_ = s => String(s).toLowerCase().replace(/[^a-z ]/g, ' ').replace(/\s+/g, ' ').trim();

/** Returns {field: 1-based column or 0}. With create=true, missing columns are appended. */
function mapColumns_(sh, create) {
  const headers = headers_(sh);
  const cols = {};
  const used = new Set();
  // pass 1: exact alias match; pass 2: header contains alias as a word
  for (const pass of [1, 2]) {
    for (const f in FIELDS) {
      if (cols[f]) continue;
      const idx = headers.findIndex((h, i) => {
        if (used.has(i) || !h) return false;
        const n = norm_(h);
        return pass === 1 ? FIELDS[f].includes(n)
                          : FIELDS[f].some(a => (' ' + n + ' ').includes(' ' + a + ' '));
      });
      if (idx >= 0) { cols[f] = idx + 1; used.add(idx); }
    }
  }
  for (const f in FIELDS) cols[f] = cols[f] || 0;
  if (create) {
    let last = 0;
    headers.forEach((h, i) => { if (h) last = i + 1; });
    const missing = Object.keys(FIELDS).filter(f => !cols[f]).length;
    ensureSize_(sh, sh.getMaxRows(), last + missing);
    const styleFrom = last ? sh.getRange(HEADER_ROW, last) : null;
    for (const f in FIELDS) {
      if (!cols[f]) {
        last += 1;
        const cell = sh.getRange(HEADER_ROW, last);
        if (styleFrom) styleFrom.copyTo(cell, SpreadsheetApp.CopyPasteType.PASTE_FORMAT, false);
        cell.setValue(DEFAULT_HEADERS[f]);
        cols[f] = last;
      }
    }
  }
  return cols;
}

function cellString_(v, tz) {
  if (v instanceof Date) return Utilities.formatDate(v, tz, 'yyyy-MM-dd');
  return v === null || v === undefined ? '' : String(v).trim();
}

/** Reads the link column, preferring the real URL behind hyperlinked text. */
function readLinks_(sh, col, nRows) {
  if (!col || nRows < 1) return [];
  const range = sh.getRange(HEADER_ROW + 1, col, nRows, 1);
  const rich = range.getRichTextValues();
  const vals = range.getValues();
  return vals.map((r, i) => {
    const rt = rich[i][0];
    const url = rt && (rt.getLinkUrl() || (rt.getRuns().map(x => x.getLinkUrl()).find(Boolean)));
    return String(url || r[0] || '').trim();
  });
}

/** Grow the tab if needed — writing outside its current rows/columns is an error. */
function ensureSize_(sh, rows, cols) {
  if (cols > sh.getMaxColumns()) sh.insertColumnsAfter(sh.getMaxColumns(), cols - sh.getMaxColumns());
  if (rows > sh.getMaxRows()) sh.insertRowsAfter(sh.getMaxRows(), rows - sh.getMaxRows());
}

// keep the query string: some boards put the job id there (…/jobs?gh_jid=123)
const normLink_ = u => String(u).trim().replace(/#.*$/, '').replace(/\/+$/, '').toLowerCase();

function list_(sh) {
  const cols = mapColumns_(sh, false);
  const n = sh.getLastRow() - HEADER_ROW;
  if (n < 1) return [];
  const tz = SpreadsheetApp.getActiveSpreadsheet().getSpreadsheetTimeZone();
  const data = sh.getRange(HEADER_ROW + 1, 1, n, sh.getLastColumn()).getValues();
  const links = readLinks_(sh, cols.link, n);
  const rows = [];
  data.forEach((r, i) => {
    const o = { row: HEADER_ROW + 1 + i };
    for (const f in cols) o[f] = cols[f] ? cellString_(r[cols[f] - 1], tz) : '';
    if (cols.link) o.link = links[i];
    if (o.company || o.role || o.link) rows.push(o);
  });
  return rows;
}

/**
 * Existing rows (same link): only BLANK cells are filled, unless row.overwrite is true
 * (used by `main.py update` / `applied`). So edits you make in the sheet are never
 * clobbered by a sync. Exception: 'Still Open?' is always refreshed.
 */
function upsert_(sh, rows) {
  const cols = mapColumns_(sh, true);
  const tz = SpreadsheetApp.getActiveSpreadsheet().getSpreadsheetTimeZone();
  const width = sh.getLastColumn();
  const n = Math.max(sh.getLastRow() - HEADER_ROW, 0);
  const data = n ? sh.getRange(HEADER_ROW + 1, 1, n, width).getValues() : [];
  const links = readLinks_(sh, cols.link, n);
  const index = {};
  links.forEach((l, i) => { if (l) index[normLink_(l)] = i; });

  let added = 0, updated = 0;
  const toAppend = [];
  for (const row of rows) {
    const key = normLink_(row.link || '');
    const i = key ? index[key] : undefined;
    if (i === -1) continue;  // already appended in this request
    if (i !== undefined) {
      let changed = false;
      for (const f in cols) {
        const v = row[f];
        if (v === undefined || v === null || v === '' || f === 'link') continue;
        const current = cellString_(data[i][cols[f] - 1], tz);
        if (current === String(v)) continue;
        if (current !== '' && !row.overwrite && !ALWAYS_OVERWRITE.includes(f)) continue;
        sh.getRange(HEADER_ROW + 1 + i, cols[f]).setValue(v);
        changed = true;
      }
      if (changed) updated++;
    } else {
      const line = new Array(width).fill('');
      for (const f in cols) if (row[f] !== undefined) line[cols[f] - 1] = row[f];
      toAppend.push(line);
      if (key) index[key] = -1;  // guard against duplicates within one request
      added++;
    }
  }
  if (toAppend.length) {
    const start = sh.getLastRow() + 1;
    ensureSize_(sh, start + toAppend.length - 1, width);
    const target = sh.getRange(start, 1, toAppend.length, width);
    // new rows look like your first job row (formatting + dropdowns)
    if (n >= 1) {
      sh.getRange(HEADER_ROW + 1, 1, 1, width).copyTo(target, SpreadsheetApp.CopyPasteType.PASTE_FORMAT, false);
      sh.getRange(HEADER_ROW + 1, 1, 1, width).copyTo(target, SpreadsheetApp.CopyPasteType.PASTE_DATA_VALIDATION, false);
    }
    target.setValues(toAppend);
  }
  return { added, updated };
}
