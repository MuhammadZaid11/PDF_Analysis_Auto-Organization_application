# SD-PMS PDF Analyzer

A local Windows application that reads a large collection of PDFs (about 4,400), finds which ones relate to the
**SD-PMS (Sindh Development Portfolio Management System)** workflow, shows the evidence for every decision, and
copies matching PDFs into category folders. Nothing is uploaded anywhere and no paid AI service is used.

**What it will never do:** move, rename, delete or edit your original PDFs; copy anything without a dry-run preview
and explicit confirmation; start analysing or copying on its own; treat a document as "irrelevant" just because no
keyword was found (those go to `REVIEW_REQUIRED` for a person to decide).

The dashboard is the main way to configure everything: **keywords, folders, how many PDFs to process, and copying**.
You do not have to edit any file by hand.

## How it works

```
word_analysis.json  ->  Classifier  ->  SQLite database  ->  Dashboard / Excel + CSV reports
 (edited in the          ^                  ^                      |
  Keyword Management)   PDFs (read-only) -> inventory -> PyMuPDF   +-> safe copy into category folders
```

| File / folder | Purpose |
|---|---|
| `app.py` | Streamlit dashboard (sidebar navigation) |
| `ui/` | One module per dashboard page (`keywords`, `folders`, `inventory`, `jobs`, `explorer`, `review`, `copying`, `reports`, `app_settings`) |
| `word_analysis.json` | **All keywords and category rules** - edited from the *Keyword Management* page |
| `.env` | **First-run defaults** for folders and options (copy of `.env.example`) |
| `data/app_settings.json` | Folders and options you saved in the dashboard (created on first save, ignored by Git) |
| `data/config_backups/` | Timestamped backups made before each save of the rules or the settings |
| `src/config.py` | Loads/validates `.env` and the rules, folder safety checks, atomic writes |
| `src/settings_store.py` | Reads/writes the saved dashboard settings, backups and recovery |
| `src/keyword_config.py` | Draft editing, validation, diff preview, import/export and safe saving of the rules |
| `src/pdf_inventory.py` | Finds PDFs recursively, computes SHA-256 |
| `src/pdf_extractor.py` | Page-by-page text extraction, scanned/corrupted/password detection, optional OCR |
| `src/classifier.py` | Rule-based classifier with evidence snippets |
| `src/database.py` | SQLite: inventory, results, reviews, copy manifest, jobs, rule snapshots, checkpoints |
| `src/processor.py` | Job planning, batch processing, resume, retry, hash verification |
| `src/organizer.py` | Dry-run plan, held-back rules, verified copying, reconciliation and failure report |
| `src/search.py` | Document Explorer queries (filters, FTS5 full-text search with a fallback, pagination) |
| `src/pdf_preview.py` | Safe path resolution (document IDs only) and in-memory page previews with highlights |
| `src/review_service.py` | Review decisions, corrections, undo and the audit trail |
| `src/review_insights.py` | Agreement metrics on reviewed documents, per-keyword statistics, term suggestions |
| `src/reporting.py` | Excel and CSV reports |

Scores shown by the application are **rule-based scores** that rank categories for one document. They are *not*
calibrated probabilities or AI confidence.

### Where each kind of data lives (and what survives what)

| Data | Stored in | Notes |
|---|---|---|
| Keyword rules | `word_analysis.json` | Saved atomically (temp file + replace); a backup is kept before every save |
| Folder paths and options | `data/app_settings.json` | Overrides `.env`; survives restarts; a backup is kept before every save |
| Inventory, results, reviews, jobs, copy manifest | SQLite database (`DATABASE_PATH`) | Changing keywords never deletes any of it |
| Rules used by each job | `config_versions` / `jobs` tables | Exact copy of the rules for every job |
| Reports | `REPORT_DIR` | Created only when you generate a report |

`.env` is read **first**; anything you save in the dashboard overrides it. Use *Folder Configuration -> Reset to .env
defaults* to go back. The rules file location (`WORD_ANALYSIS_FILE`) is only read from `.env`.

---

## 1. Check Python

Open **PowerShell** and run:

```powershell
python --version
```

You need Python 3.12 (3.11 or newer also works). If the command is not found, install Python from
<https://www.python.org/downloads/> and tick **Add python.exe to PATH**.

## 2. Create a virtual environment

```powershell
cd D:\SDPMS-PDF-Analyzer
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell says scripts are disabled, run this once and try again:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

(Alternatively skip activation and always type `.\.venv\Scripts\python.exe` instead of `python`.)

## 3. Install dependencies

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

## 4. Create your `.env` (first-run defaults)

```powershell
Copy-Item .env.example .env
notepad .env
```

Set at least:

```
PDF_SOURCE_DIR=D:/SDPMS/PDFs
PDF_OUTPUT_DIR=D:/SDPMS/PDF-Analysis-Output
```

Use forward slashes. The output folder must be **outside** the source folder (and the source must not be inside
the output). It is only created when you start copying. After the first start you can change every folder in the
dashboard (*Folder Configuration*), and the saved choice is remembered.

> The application lives in `D:\SDPMS-PDF-Analyzer`. If you have notes that say `C:\SDPMS-PDF-Analyzer`, that was an
> older location; nothing in the program depends on the drive letter.

## 5. Start the dashboard

```powershell
streamlit run app.py
```

A browser tab opens at <http://localhost:8501>. Nothing is analysed or copied until you press a button. Stop the
dashboard with `Ctrl+C` in PowerShell.

## 6. The ten pages

| Page | What you do there |
|---|---|
| **Overview** | Headline counts, match strength, measured speed, category chart, current state. Read-only |
| **Keyword Management** | Add / rename / delete categories, add / edit / remove keywords, import / export JSON, preview and save |
| **Folder Configuration** | Source, output, report, database and optional OCR work folders with a *Browse* picker |
| **Document Inventory** | Counts, *Refresh Inventory*, new / changed / removed files, duplicate detection |
| **Processing Jobs** | Choose how many PDFs, see the plan, start, stop, resume, retry, re-analyse, OCR, job history |
| **Document Explorer** | Search and filter documents, see why one was classified, preview the matching page, open it |
| **Classification Review** | Human decisions, history with undo/correction, rule-quality insights and term suggestions |
| **Copy Management** | Dry-run preview, held-back documents, explicit confirmation, verified copy, reconciliation, failure report |
| **Reports** | Excel and CSV reports, operational metrics, review feedback |
| **Application Settings** | Batch size, page limit, minimum keyword floor, copy defaults, OCR; rule versions used |

Task progress, a *Stop* button and the current rules version always show in the sidebar.

### Keyword Management

* **Categories & keywords** - pick a category, edit its keyword table (term, weight, aliases), paste several keywords
  (one per line), set exclusion phrases, rename or delete it. Duplicates (ignoring upper/lower case and
  space/hyphen/underscore differences) are rejected with a message. `REVIEW_REQUIRED` and `PROCESSING_ERROR` are
  protected system categories.
* **Matching settings** - minimum distinct keywords, ambiguity ratio, weak-score threshold, manual review of ambiguous
  documents.
* **Import / export** - export the saved rules or your current draft as JSON; import a JSON file into the draft. A file
  that is not valid is rejected with the exact problems and **your current rules stay untouched**.
* **Preview & save** - validation, a list of every change (added / deleted / renamed / edited), then *Save changes*.
  Deleting or renaming a category needs an extra confirmation. If the file was changed outside the dashboard since you
  started editing, saving needs an explicit overwrite tick (a backup of that file is kept).

Matching ignores upper/lower case, matches whole words only, and treats spaces, hyphens and underscores inside a
phrase as the same (`PC-I`, `pc i` and `PC_I` all match; `PC-II` does not match `PC-I`).

**What saving does to existing results:** nothing is deleted. Document records, review decisions, reports and the copy
manifest are kept. Documents analysed with older rules are listed as *analysed with older rules* and can be
re-analysed from *Processing Jobs* when you decide. Renaming a category moves the existing records and review decisions
to the new name; deleting one leaves records in place (they show up for re-analysis).

**Jobs keep their own copy of the rules.** When a job starts it records the rules version and keeps using it until it
finishes. Saving new keywords while a job runs only affects the *next* job. *Application Settings* lists which rules
version each job used.

**If `word_analysis.json` is missing or broken** the app shows what is wrong and **does not fall back to hidden
defaults**. Keyword Management then offers: restore the newest valid backup, import a JSON file, or fix the file and
check again. Pages that need rules are blocked until it is valid.

### Folder Configuration

* Type a path or press **Browse...** (a Windows folder dialog). If the dialog is not available the typed path is used.
* The page checks the paths live: source exists, shows how many PDFs are discoverable, output is not inside the source,
  report/database/OCR folders are sensible. Output and report folders are **not** created by saving.
* Switching the source folder or database warns you and needs a confirmation. Previous results are kept; files from the
  old source are marked *missing* after the next refresh.
* Folders being used for output, reports, logs, the database and the project are never scanned as input.
* Saving is blocked while a job is running. Settings persist in `data/app_settings.json`.

### Document Inventory

Press **Refresh Inventory** to re-scan the source folder. It only reads file names, sizes and dates: no PDF text is
extracted, no result is reset, and no duplicate records are created. It then lists **new**, **changed**, **removed**
(and restored) files; the history of scans is kept.

Counts shown: discovered, processed, pending, failed, matched, review required, processing errors, scanned/no-text,
duplicates, missing and others, plus counts per category. **Duplicates** are found by SHA-256 while analysing, or by the
*Verify hashes* job (also detects files whose content changed without a date change and queues them for re-analysis).

### How a document is classified

For every document the classifier normalises the text (case, Unicode form, Arabic/Urdu letter variants, hyphenated line
breaks, hyphens/underscores/slashes as spaces), finds whole-word matches of each keyword and its aliases page by page,
and scores each category as the sum of keyword weights (a repeated keyword counts a little more, capped), minus
penalties for any *negative keywords*, times the category weight. An `exclusion` phrase switches a category off
completely for that document. The result is one of:

| Strength | Meaning |
|---|---|
| `strong` | Enough distinct keywords and a clear lead over the next category |
| `weak` | Some evidence but below the thresholds - sent to review (`REVIEW_REQUIRED`) |
| `ambiguous` | Two or more categories score close together (`ambiguity_ratio`) - sent to a person |
| `unmatched` | No keyword found, or no readable text - sent to review |
| `error` | The file could not be processed (`PROCESSING_ERROR`) |

Every result stores the evidence (keyword, page, snippet), the decision rule that applied, a plain-language explanation
and the **rules version**. *Keyword Management -> Test rules* shows the decision for pasted text, using the draft or the saved rules, without saving
anything. Scores are rule-based rankings, not probabilities. A document with no evidence is never called "irrelevant".

### Document Explorer

Search by file name or path, by text, or both; filter by category, department (first sub-folder), match strength,
processing / extraction / OCR / review status, duplicates and dates; sort and page through results (25/50/100 per page).
Pick a document to see the matched keywords with page numbers, the decision explanation, the file facts, the review
history and a **preview of the matching page with the terms highlighted**.

Where the text search looks (choose under *Search the text in*):

* **Keywords and evidence snippets** - always available, nothing extra is stored.
* **Stored page text** - fastest, uses an SQLite FTS5 index (a slower substring search is used if your SQLite has no
  FTS5). It only works for documents analysed while **Store page text for search** was on (*Application Settings*,
  `STORE_FULL_TEXT` in `.env`). This keeps document text in the database file, so it is **off by default**; you can
  delete the stored text again from *Application Settings*.
* **Live PDF search** - reads the PDFs for this one search only and stores nothing.

Safety: the Explorer works with document IDs, never typed paths. A file can only be previewed or opened when it lies
inside the configured source folder (symbolic links are resolved first), is a `.pdf` and still exists. Previews are
rendered in memory; nothing is saved or modified. The dashboard only accepts connections from this computer
(`localhost`).

### Classification Review, history and insights

*Queue*: choose a document, then *Approve automated category*, pick another category, mark *not relevant* or
*uncertain*, and add notes. *History*: see every decision, correct one (the earlier decision is kept and marked
superseded) or undo it (with confirmation). The automated result is never overwritten - the automated and the human
decision are stored separately, with your name, the time and the rules version that produced the automated result.
`AUTHORIZED_REVIEWERS` (or *Application Settings*) can list the names allowed to record decisions; this identifies
people, it is **not authentication**.

*Insights* shows, for the reviewed sample only: how often the rules and the reviewers agree per category, examples of
documents the rules put in a category that a reviewer rejected (and the other way round), and per-keyword statistics.
It can **suggest** terms (frequent phrases in documents reviewers placed in a category but the rules missed). A
suggestion is only added to the Keyword Management *draft* when you click; nothing is saved or re-classified until you
save the draft and choose to re-analyse.

## 7. Run the automated tests

```powershell
python -m pytest
```

The tests only use synthetic PDFs in temporary folders; your real PDFs and your real settings are never touched.

## 8. Pilot analysis (always do this first)

1. **Folder Configuration** - check the source folder and PDF count.
2. **Document Inventory -> Refresh Inventory**.
3. **Processing Jobs** - choose **First 20 PDFs** (or 50, or a custom number), read the plan, press **Start job**.
4. Watch the sidebar progress. When done, look at **Overview**, **Document Inventory** and **Classification Review**
   (click a row to see matched keywords, evidence snippets and page numbers).
5. Adjust keywords in **Keyword Management**, save, then use **Re-analyze ...** in *Processing Jobs* until the pilot
   looks right.

### Job choices

| Choice | What it does |
|---|---|
| First 20 / 50 / 100 PDFs | The first N PDFs of the inventory. Already processed and unchanged files are skipped, so repeating it does not redo work |
| Custom number of PDFs | Same, with your own N |
| All discovered PDFs | Everything discovered; unchanged processed files are skipped unless you tick *also re-analyse* |
| Only pending PDFs | Not yet analysed, new or changed. Optional limit |
| Retry failed PDFs | Only files whose last attempt failed. Optional limit |

The plan (how many will be processed, how many are skipped) is shown **before** you start. Starting is always an
explicit button press; plans above 100 PDFs also need a confirmation tick. Each PDF is saved separately in SQLite
(a checkpoint), so *Stop*, closing the window or a crash loses at most the file being analysed. Running the same
choice again resumes without duplicates.

## 9. Review the Excel report

Open **Reports** and press **Generate Excel + CSV reports**. Files appear in the report folder:
`sdpms_report_<date>_<time>.xlsx` and a matching `..._csv` folder (UTF-8 CSV; opens correctly in Excel with Urdu text).

Sheets: `Summary`, `Category Summary`, `Operational Metrics`, `All Documents`, `Matched Documents`, `Review Required`,
`Duplicates`, `Processing Errors`, `Review Feedback`, `Review Audit`, `Keyword Summary`, `Copy Manifest`.
"Automated Category" is the program's decision; "Final Category" includes human review decisions, and "Automated vs
Human" shows where a person changed it. `All Documents` also carries the rules version, match strength, decision rule,
processing/OCR time, department, copy verification and why a document is held back from copying. Cells that would
start with `=`, `+` or `@` get a leading `'` so Excel never runs them as formulas.

* **Operational Metrics** - documents per minute (from finished analysis jobs lasting at least a second), average and
  median processing time, failure rate, share needing review, category distribution. These describe speed and
  workload only.
* **Review Feedback** - how often the rules and the reviewers agree, **on the documents a person decided**. Reviewers
  mostly see the documents the rules were unsure about, so this is *not* the accuracy of the rules; the caveat is
  printed beside the numbers. No accuracy is claimed without a representative, labeled test set.
* **Review Audit** - every review event, including corrected and undone ones.

In **Classification Review** enter your name, pick a document, choose relevant / not relevant / uncertain, select the
correct category and save notes. The automated result is kept separately and every decision is stored with your name
and a timestamp. Review decisions survive keyword changes.

## 10. Dry-run copy preview

Open **Copy Management** and press **Generate dry-run preview**. It shows, per category, how many files would be copied,
already exist, or are skipped, and how many documents are awaiting copy. Nothing is written to disk and the output
folder is not created.

Options: also copy `REVIEW_REQUIRED` documents (off by default); skip identical duplicates. `PROCESSING_ERROR`
documents are never copied. Copying into the source folder (or any sub-folder) is refused.

**Held back.** Documents that still need a person are never copied automatically, even with copying enabled:
ambiguous results, and documents whose category is waiting for a review decision (pending or uncertain). They show in
the preview as *held back*. A human "relevant" decision releases a document (into the category the person chose); a
"not relevant" decision removes it. `REVIEW_REQUIRED` documents only copy if you tick the opt-in box.

**Changed or missing originals.** The dry run compares each original's size and date with what was recorded at
analysis. A missing or changed file is shown as *blocked* and is not copied; refresh the inventory and re-analyse it.

## 11. Explicitly enable and run copying

1. Turn on **Enable copying** (it starts off, regardless of the saved settings).
2. Re-generate the preview if you changed options.
3. Type `COPY` in the confirmation box.
4. Press **Start copying**. The *Copy manifest* (also exported to `<output>\manifest\copy_manifest.csv`) records
   source, destination, category, hash, status and error.

Every copy is written to a temporary `.part` file, its SHA-256 is compared with the hash recorded at analysis time,
and only then is it published under its final name. Existing files are never overwritten: a different file with the
same name gets a deterministic suffix such as `report__1a2b3c4d.pdf`; an identical file already present is skipped.
Running copy again is safe (it skips verified copies and resumes where it stopped).

### Reconciliation and failure report

*Copy Management -> Reconciliation* compares the classification results, the manifest and the files on disk. It only
reads: nothing is repaired, moved or deleted. *Quick* checks existence and size; *Full SHA-256 verification* (a
background job) also re-computes the hash of every copy and original and writes
`<output>\manifest\reconciliation.csv`. Issues it can report: copy missing, copy size or hash differs, original missing,
original changed, category changed after copying (the copy is kept in its old folder), a PDF in the output folder that
is not in the manifest, a leftover `.part` file, and an unresolved copy failure. The *Failure report* lists copy
attempts that failed and were not copied successfully later.

## 12. Resume after interruption

* **Stop** button (sidebar): finishes the current file, saves, and stops.
* Closed the window, power cut, or crash: restart the dashboard and start the same job again. A file that was
  mid-analysis is retried automatically; jobs left "running" are shown as *interrupted* in the history.
* Files that failed (corrupted, password-protected, unreadable) stay failed until you choose **Retry failed PDFs**.
* Files changed on disk since the last refresh are detected (size/time, or hash verification) and re-analysed.

## 13. Troubleshooting

| Problem | What to do |
|---|---|
| `Activate.ps1 cannot be loaded` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, or use `.\.venv\Scripts\python.exe` directly |
| `Settings file not found: ...\.env` | `Copy-Item .env.example .env` |
| Red "`.env` defaults are invalid" page | Read the listed lines, fix `.env`, refresh the page |
| "Saved settings cannot be read" | The dashboard shows recovery options: restore the newest backup, or reset to `.env` defaults (with confirmation). The unreadable file is never silently replaced; resetting moves it aside as `app_settings.json.broken_<time>` |
| "The database cannot be opened" | Check the database path/permissions (*Folder Configuration*), or reset to defaults via the recovery buttons |
| Rules file invalid or missing | *Keyword Management* shows the problems and offers *restore backup* or *import JSON* |
| JSON import rejected | Read the listed problems; the current rules were not changed |
| `The destination folder must not be ... inside the source` | Choose an output folder outside the source folder |
| `Source folder does not exist` | Fix it in *Folder Configuration* |
| Browse button does nothing | The folder dialog is unavailable (remote session?) - type the path instead |
| Many files `scanned` / `empty` | Image-only PDFs; they go to `REVIEW_REQUIRED`. See OCR below |
| `password` status | The PDF is protected; remove the password outside this tool and choose **Retry failed PDFs** |
| `source file changed since it was analyzed` while copying | Refresh inventory, re-analyse, preview and copy again |
| Port 8501 busy | `streamlit run app.py --server.port 8502` |
| `database is locked` | Close other copies of the dashboard using the same database |
| Excel will not open the report | Close the previously opened copy; each report has a unique name |
| Logs | `logs\app.jsonl` (one JSON event per line, rotating; contains no document text) |

## 14. Optional OCR (scanned PDFs)

OCR is **off by default** and never runs on all files automatically.

1. Install Tesseract for Windows from <https://github.com/UB-Mannheim/tesseract/wiki>. During setup tick the extra
   languages you need (for example **Urdu**).
2. Verify in a new PowerShell window: `tesseract --list-langs`
3. In **Application Settings** enable OCR, set the language codes (e.g. `eng` or `eng+urd`) and, if needed, the path to
   `tesseract.exe`. The page tells you if Tesseract or a language is missing. (Defaults can also be set in `.env`:
   `OCR_ENABLED`, `OCR_LANGUAGES`, `TESSERACT_CMD`.)
4. Optionally set an OCR work folder in *Folder Configuration* (temporary page images; created only when OCR runs;
   must not be inside the source folder).
5. Open the OCR section of **Processing Jobs**, select documents, tick the confirmation and press **Run OCR**.

The *Processing Jobs -> OCR* section only offers OCR when Tesseract is found, and only offers a language when its
language data is installed. Documents that already have OCR text for the same file content are not OCR'd again, and an
interrupted OCR job can be resumed. The OCR code is tested with a fake Tesseract; it has **not** been run against a
real Tesseract installation or real scans in this repository, so run a small OCR pilot (and check Urdu quality) before
relying on it.

Limitations: OCR is slow (seconds per page), less accurate than real text (especially for poor scans and Urdu
handwriting), and only the first `MAX_PAGES_PER_PDF` pages are read. OCR status is recorded separately from normal
extraction (`OCR Status` column).

## Known limitations

* Classification is keyword-based: it finds documents that *use your words*. Documents without them are routed to human review, not discarded.
* Only the primary category of a document decides its destination folder (other matched categories are recorded in the report).
* PDFs are processed one at a time (no multiprocessing - nothing measured so far justifies it); speed depends on file
  size, so time the pilot to estimate the full run. The *Operational Metrics* sheet reports the measured speed.
* One background task at a time (analysis, hash verification, OCR, copy or full reconciliation). Pressing a start
  button twice, or refreshing the page, does not start a second job.
* Several dashboard users/windows on the same database are not supported (a second window is refused while one job runs).
* The stored-text search tokenizer does not normalise Arabic/Urdu letter variants and does not rejoin words hyphenated
  across lines; the evidence search (which uses the classifier's normalisation) does.
* The rules were tuned only on synthetic documents. No classification accuracy is claimed: measure it by reviewing a
  random sample of your own documents (the *Review Feedback* sheet shows agreement on whatever you reviewed).
* The dashboard has been exercised through automated Streamlit tests; look at every page yourself during the pilot.
* The Browse button needs a desktop session (Windows folder dialog); typed paths always work.
* Windows paths longer than ~240 characters are handled for reading, but destination names are shortened to fit.
* The rules file location itself (`WORD_ANALYSIS_FILE`) can only be changed in `.env`.
