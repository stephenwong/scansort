# ScanSort

[![CI](https://github.com/stephenwong/scansort/actions/workflows/ci.yml/badge.svg)](https://github.com/stephenwong/scansort/actions/workflows/ci.yml)
[![GitHub Release](https://img.shields.io/github/v/release/stephenwong/scansort)](https://github.com/stephenwong/scansort/releases/latest)
[![Python](https://img.shields.io/badge/python-≥3.15-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![Platform](https://img.shields.io/badge/platform-Windows-0078D4?logo=windows&logoColor=white)](https://github.com/stephenwong/scansort/releases/latest)
[![Powered by Gemini](https://img.shields.io/badge/powered%20by-Google%20Gemini-4285F4?logo=google&logoColor=white)](https://ai.google.dev/)

> **Scan it. Drop it. Done.**

ScanSort is a set-and-forget Windows desktop app that watches your scanner's output folder, automatically classifies each document using Google Gemini AI, and files it into the right place in your existing Documents folder — correctly named, right-side up, and searchable.

---

## ⚡ How It Works

```mermaid
flowchart LR
    A["📄 Scan a document"] --> B["📂 Appears in Drop Folder"]
    B --> C["🤖 AI reads & classifies"]
    C --> D["✏️ Renamed & tagged"]
    D --> E["🗂️ Filed to correct folder"]
```

You scan a document. ScanSort picks it up, waits for the scanner to finish writing, sends it to Gemini AI for classification, renames it with a clean date-stamped title, embeds searchable metadata, fixes the page orientation if needed, and moves it to the deepest matching subfolder in your Documents directory. If it can't confidently classify something, it places it in `_Review_Needed` for you to handle — it never invents folders or loses files.

---

## Features

### 🤖 Smart AI Classification

- 📖 **Reads your documents** — Gemini AI examines the full content of each scan (text, logos, layouts) and picks the best folder from your existing directory structure.
- 🌳 **Uses your folder structure** — ScanSort discovers your real Documents hierarchy and matches scans to the deepest, most specific subfolder. No setup or folder configuration required.
- ✈️ **Event & trip awareness** — Folders like `2026 Sydney Marathon` or `Tokyo Trip 2025` are recognised automatically. ScanSort cross-references document dates and locations against event timing to route related receipts, tickets, and invoices correctly.
- 💡 **Keyword hints** — Optionally provide a `folder_hints.json` file to help the AI with ambiguous folder names (see [Folder Hints](#-folder-hints) below).
- 🧠 **Self-improving memory (RAG)** — Every filing teaches ScanSort: past filings are retrieved as few-shot examples for the next classification, so repeat bills file correctly after a single correction. See [Filing memory](#-filing-memory) below; disable anytime with `scansort config --rag-memory disable` or the Settings dialog toggle.
- 🎯 **Confidence gating** — Documents below 70% classification confidence go to `_Review_Needed` instead of being misfiled.

#### 🧠 Filing memory

ScanSort remembers your past filings on this computer and uses them as examples for the next classification. The memory and its search stay on this computer; up to three matching examples, each a folder name and a short summary, are added to the request that goes to Gemini.

```bash
scansort memory                    # overview: status, examples learned, calibration
scansort memory --list -n 20       # newest learned examples (-n 0 lists all)
scansort memory --forget-folder "Finances/Utilities"  # forget one folder
scansort memory --rebuild          # re-index filing history
scansort memory --clear            # forget everything (re-learns from history unless memory is off)
```

Manage it from the tray (**Filing Memory...**) or **Settings → Filing Memory** (live count + **Clear Memory...**). Clearing only deletes the learned index — ScanSort re-learns from filing history on the next scan unless memory is turned off.

- **Forget:** The **Forget Selected** button in the window forgets one example; `--forget-folder` forgets all examples of a folder. Forgotten examples come back only if you clear or rebuild the memory.
- **Rebuild:** A rebuild replaces the examples only when it succeeds: if the history is missing or cannot be read, they are kept. It is refused while memory is turned off.
- **Waiting scans:** Scans that wait for review are never learned.

---

### 🗂️ Interactive Review & Self-Learning

- 📋 **Triage unfiled scans** — Documents placed in `_Review_Needed` (low confidence or missing folder) can be reviewed and filed interactively through a visual desktop dialog or in your terminal (`scansort review`).
- 💡 **AI routing suggestions** — ScanSort preserves what Gemini understood from the document (document type, summary, and suggested folder) so you can accept suggestions with a single click.
- 🧠 **Self-learning feedback loop** — When you choose or refine a destination folder, you can optionally teach ScanSort a new keyword hint. It automatically updates `folder_hints.json`, ensuring future scans match that folder with high confidence.
- ↩️ **Corrections stick** — Undoing a filing removes its bad example from memory, and folders with a history of corrections require higher confidence before auto-filing again.
- 🧠 **Honest memory feedback** — Filing a reviewed document re-indexes the corrected folder; the CLI and tray confirm only when it was actually learned, and tell you when no keyword hint was saved instead of implying otherwise.
- 🖱️ **System tray counter** — The system tray menu dynamically indicates pending reviews (e.g. `Review Needed (3)...`), allowing 1-click access to triage scans.

---

### 🖥️ Desktop Integration

- 🔲 **System tray app** — Runs quietly in your notification area. Pause/resume monitoring, undo moves, browse your folder taxonomy, open settings, and check for updates — all from the tray icon.
- 🖱️ **Windows Explorer context menu** — Right-click any PDF or image in Windows Explorer → **"File with ScanSort"** to file digital downloads (Amazon invoices, flight tickets, emailed statements) directly without moving them into a scanner folder. Windows offers the entry for at most 15 selected files; for more, use **File Document(s)...** in the tray menu or pass several paths to `scansort file`.
- ⚡ **Direct CLI filing** — Run `scansort file <path>` to file documents without the drop folder; `--copy` keeps the originals.
- 🎯 **Drop Zone & Quick Filer** — Access a minimalist desktop Drop Zone from the system tray or settings window to select documents, or paste their paths, for instant filing.
- ⚙️ **Settings dialog** — A visual settings window to configure folders, pick your Gemini model, manage your API key securely, toggle auto-start and Explorer context menu, and explore your folder tree with a built-in folder picker. Changes apply instantly to the running watcher.
- 🔔 **Windows notifications** — Native toast notifications tell you when a document is filed or recognised as a duplicate (click to open the folder), when something fails (with a "View Logs" button), or when an update is available.
- 🚀 **Auto-start on login** — Optionally starts when you log in, so your scans are always filed, even if you forget to open the app. If a folder is on a drive that is not connected yet, ScanSort tells you and waits up to ten minutes for it.

<p align="center">
  <img src="docs/images/tray-menu.png" alt="System tray menu">
</p>

---

### 🔒 Safety & Reliability

- 🛡️ **Never loses files** — All moves are atomic with automatic collision resolution. If `260901_Electricity_Bill.pdf` already exists, ScanSort creates `260901_Electricity_Bill_1.pdf`.
- 🔁 **Duplicate detection** — SHA-256 hashing catches re-scans before they hit the AI, saving API quota and avoiding duplicates.
- ↩️ **Undo support** — Misplaced a document? Undo from the tray menu or command line. Run it multiple times to roll back successive filings. If the original folder cannot be reached, for example on an unplugged USB stick, the document goes to your drop folder.
- ⏳ **Scan stability** — Waits for your scanner to finish writing and to close the file before processing, so multi-page and slow scans are never partially filed.
- 📥 **Catches up on startup** — Files that arrived while the app was closed are automatically processed when monitoring starts. A scan that was interrupted because the drop folder was out of reach is filed once the folder is back.
- 🔐 **Secure API key storage** — Your Gemini key is stored in the OS credential vault (Windows Credential Manager), never in a config file.

---

### 🔍 Search & Organisation

- 📝 **Standardised filenames** — Every document becomes `YYMMDD_Description.pdf` (e.g. `260901_Origin_Energy_Electricity_Bill.pdf`).
- 🔎 **Windows Search indexing** — Embeds title, summary, and keywords as PDF metadata so documents appear in Windows Start Menu and Explorer searches.
- 🔤 **Searchable OCR text layer** — Optionally embed an invisible text layer (`--ocr enable`) so every page is Ctrl+F-able, not just metadata-tagged. The standalone Windows build bundles Tesseract, so no extra installation is needed.
- 🗄️ **OCR backfill for existing archives** — Retrofit text layers into already-filed PDFs in place with `scansort ocr-backfill`, preserving DocInfo and XMP metadata. Right-click any PDF in Explorer and choose **"Make searchable with ScanSort"**. The limit of 15 selected files applies here too; for more, pass several paths to `scansort ocr-backfill`.
- ✍️ **Signed and protected PDFs** — Digitally signed PDFs are filed exactly as they are, so the signature stays valid; they get no embedded title, rotation, or text layer. PDFs that open without a password but restrict copying or printing lose those restrictions when they are filed or made searchable, and ScanSort tells you so. PDFs that need a password are never changed.
- 🔄 **Auto page orientation** — Corrects sideways and upside-down pages automatically.
- 🖼️ **Image support** — JPEGs, PNGs, and multi-page TIFFs are converted to searchable PDFs before filing.

---

## 🔧 What Happens Under the Hood

```mermaid
flowchart TD
    A["New file in Drop Folder"] --> B{"Supported format?"}
    B -- No --> C["Ignored"]
    B -- Yes --> D["Wait for write stability"]
    D --> E["Compute SHA-256 hash"]
    E --> F{"Duplicate?"}
    F -- Yes --> G["Route to _Review_Needed/Duplicates"]
    F -- No --> H{"Image file?"}
    H -- Yes --> I["Convert to PDF"]
    H -- No --> J["Use original PDF"]
    I --> K["Stage in app temp dir"]
    J --> K
    K --> K2{"OCR enabled?"}
    K2 -- Yes --> K3["Embed invisible OCR text layer"]
    K2 -- No --> L
    K3 --> L["Send to Gemini AI"]
    L --> M["Fix orientation · Embed metadata"]
    M --> N["Move to destination folder"]
    N --> O["Log to audit history · Notify"]
```

---

## 🚀 Getting Started

### Prerequisites

- A Google Gemini API key — get one free at [Google AI Studio](https://aistudio.google.com/)

For the standalone Windows build (`ScanSort.exe`), that's all you need — no Python required.

For running from source:
- Python 3.15+
- [Astral `uv`](https://docs.astral.sh/uv/)
- (Optional) [Tesseract OCR](https://github.com/tesseract-ocr/tesseract) — only needed for OCR text layers when running from source; the standalone Windows build bundles it.

### Install from Source

```bash
git clone https://github.com/stephenwong/scansort.git
cd scansort
uv sync --all-extras
```

`--all-extras` includes the `windows` extra, which ScanSort needs to show notifications on Windows. A later plain `uv sync` removes it again.

### First Run

**Option A — GUI (recommended):**
```bash
uv run scansort watch
```
This starts ScanSort with the system tray icon. Right-click it and choose **Settings...** to set your folders and API key.

> **Linux:** On many desktops the tray icon has no menu; ScanSort then writes a warning to the log. Use Option B for the settings, `scansort review` for the review queue, and `scansort undo` to reverse a filing. `Ctrl+C` ends `scansort watch`.

**Option B — Command line:**
```bash
# Store your API key securely
uv run scansort config --set-key AIzaSyYourActualKeyHere

# Set your scanner drop folder and documents root
uv run scansort config --watch-folder "C:\Scans\Inbox"
uv run scansort config --documents-folder "D:\My Documents"

# Start monitoring
uv run scansort watch
```

---

## ⚙️ Configuration

The most common settings are in the **Settings dialog** (tray → Settings...); every setting can be changed with `scansort config`. Configuration is stored in `%APPDATA%\ScanSort\config.json`.

| Setting | CLI Flag | Description | Default |
| :--- | :--- | :--- | :--- |
| Watch folder | `--watch-folder` | Scanner output directory to monitor. Only one user account on one computer may watch a folder; otherwise a scan can be filed twice | `%USERPROFILE%\Scans\Inbox` |
| Documents folder | `--documents-folder` | Root of your filing destination | The Documents folder that Windows reports, also when OneDrive has moved it (elsewhere `~/Documents`) |
| Gemini model | `--gemini-model` | AI model for classification | `gemini-3.5-flash-lite` |
| API key | `--set-key` | Stored in OS credential vault | — |
| Auto-start | `--autostart enable/disable` | Launch on login | Disabled |
| Context menu | `--context-menu enable/disable` | Windows Explorer right-click integration | Disabled |
| OCR text layer | `--ocr enable/disable` | Embed a searchable text layer in new scans | Disabled |
| Filing memory | `--rag-memory enable/disable` | Retrieve past filings as classification examples (Settings → Filing Memory) | Enabled |
| OCR context menu | `--ocr-menu enable/disable` | Explorer right-click "Make searchable with ScanSort" (PDF only) | Disabled |
| Dry-run | `--dry-run enable/disable` | Preview without moving files, also with "File with ScanSort", which then shows the planned destination; Undo, Review, and the Taxonomy Doctor change nothing either | Disabled |
| Auto-update | `--auto-update enable/disable` | Check for updates on launch | Enabled |
| Max folder depth | `--max-depth` | How deep to scan taxonomy (1–10) | 3 |
| Fallback folder | `--fallback-folder` | Where unclassified, blank, and failed scans wait for review; duplicates are set aside in its `Duplicates` subfolder | `_Review_Needed` |
| Mirror CSV | `--mirror-csv enable/disable` | Copy audit CSV to Documents; a new copy starts with all earlier filings | Disabled |

View current settings: `uv run scansort config --show`

- **Folder depth:** Folders below the maximum depth are not offered to the AI. To include deeper folders, run `scansort config --max-depth N` and restart ScanSort.
- **Folder paths:** `~` and environment variables such as `%USERPROFILE%` are expanded. In `config.json` and in the Settings dialog a folder must be a full path. `scansort config` creates a new folder at once and saves nothing if that fails.
- **Damaged `config.json`:** If the file cannot be read, is a link to a missing file, or holds an invalid value, every command that needs the settings stops with a message and leaves the file unchanged. Correct the file, or replace an invalid value with the matching `scansort config` command.

---

## 💻 CLI Quick Reference

| Command | What it does |
| :--- | :--- |
| `scansort watch` | Start monitoring with system tray |
| `scansort watch --dry-run` | Preview classifications without moving files |
| `scansort watch --minimized` | Start without banner output |
| `scansort file <path...>` | File one or more digital documents directly |
| `scansort file <path...> --copy` | File documents while preserving original source files |
| `scansort config --show` | View current configuration |
| `scansort config --set-key <KEY>` | Store API key securely |
| `scansort config --context-menu enable` | Enable Explorer right-click "File with ScanSort" |
| `scansort config --ocr enable` | Embed searchable OCR text layers in new scans |
| `scansort config --ocr-menu enable` | Enable Explorer right-click "Make searchable with ScanSort" |
| `scansort ocr-backfill` | Retrofit text layers into all filed PDFs (in place) |
| `scansort ocr-backfill --dry-run` | List PDFs that would be made searchable, and damaged ones that would move to `_Review_Needed` |
| `scansort ocr-backfill --limit 25` | Stop after 25 PDFs were made searchable (or moved to review) |
| `scansort ocr-backfill path\to\file.pdf` | Make a single PDF searchable (used by the right-click menu) |
| `scansort review` | Interactively review & file documents in `_Review_Needed` |
| `scansort review --gui` | Open the graphical review dialog |
| `scansort review --cli` | Review unfiled scans in the terminal |
| `scansort review --limit 10` | Limit review session to first 10 documents |
| `scansort undo` | Reverse the last filing (repeatable); a document filed from the review queue returns to `_Review_Needed` |
| `scansort --dry-run undo` | Show which document would be moved back, and where to, without moving it |
| `scansort rescan` | Refresh & display folder taxonomy |
| `scansort rescan --doctor` | Analyze folder health (near-duplicates, ghosts, catch-alls, review themes) |
| `scansort rescan --doctor --json` | Machine-readable Taxonomy Doctor report |
| `scansort history` | View recent filing history |
| `scansort history -q "electricity"` | Search filing history |
| `scansort stats` | View filing totals & API cost summary |
| `scansort memory` | Inspect and control filing memory (`--list`, `--forget-folder`, `--clear`, `--rebuild`) |
| `scansort logs` | View recent log entries |
| `scansort logs -f` | Show the last 50 log lines, then stream new ones (`-n N` changes the number) |
| `scansort check-update` | Check for new versions |
| `scansort help <command>` | Help for any subcommand |
| `scansort --verbose watch` | Enable debug-level logging |

> **Notes:**
>
> - **Review queue:** `scansort review --limit N` applies to the `--cli` session; the GUI always shows the full queue. Dates in review are always read year first, for example `260901` or `2026-09-01`; other forms, such as `01/09/2026`, are refused.
> - **Duplicates in review:** Manually filing a document from the review queue re-checks its SHA-256 against history and asks you to confirm before filing content that has already been filed; declining moves it to `_Review_Needed/Duplicates/`, and Ctrl+C at this question changes nothing.
> - **History filters:** Filter reviewed filings with `scansort history --status REVIEWED`, and scans dismissed from the queue with `--status DISMISSED`. Filings that got a number because their name was taken have the status `COLLISION_RENAMED`, not `SUCCESS`.
> - **Exit codes:** `scansort history` and `scansort stats` exit non-zero when the audit log cannot be read. `scansort rescan` and `scansort review` do so when the Documents folder cannot be reached, for example because its drive is not connected; `scansort rescan` also when the folder cannot be listed. `scansort memory --list` does so when the filing memory cannot be read.
> - **Success rate:** `scansort stats` shows the share of scans that were filed without a stop in the review folder. Undone, reviewed, merged, and backfilled documents are not counted as additional scans.
> - **Settings:** `scansort config --set` changes one setting per command (it is rejected when repeated or combined with other mutation flags), and unrecognised `config.json` keys are logged and ignored. A running ScanSort uses settings changed with `scansort config` only after a restart.
> - **OCR backfill:** `scansort ocr-backfill` moves a PDF from your Documents folder to `_Review_Needed` when it is damaged, or when Tesseract fails on it or needs too long for a page. Password-protected PDFs, files outside the Documents folder, files that another program saves while the command replaces them, and files that could not be read or written because of a disk error stay where they are. The command exits non-zero when a PDF failed, when the Documents folder is missing, or when Tesseract or its language data cannot be used.
> - **Taxonomy Doctor:** `scansort rescan --doctor` is read-only: it reports near-duplicate folders, ghost folders (no recent filings), over-broad catch-alls, and recurring review themes.
>   - Apply suggestions from **Settings → Taxonomy Doctor Findings** (or the tray's "Taxonomy Doctor..." item) with 1-click Approve; nothing is created, merged, or deleted without your confirmation, and every change stays strictly inside your Documents root.
>   - Approving a proposed new folder also saves its detected keywords as classification hints for future scans, and merging a folder moves its hints and learned examples to the folder that is kept.
> - **Program folders:** Folders that programs create directly in Documents, such as `Zoom`, `Adobe`, or `My Games`, are never offered as destinations; folders with the same name further down, such as `Subscriptions/Adobe`, are.

> **Tip:** The packaged `ScanSort.exe` works the same way — just replace `scansort` with `ScanSort.exe` in the commands above. When launched from a terminal, CLI output appears there; when launched by double-click or auto-start, it runs silently in the tray.
>
> - **Questions:** `ScanSort.exe` cannot ask questions in a terminal. Clear the filing memory with **Clear Memory...** in the Settings window instead of `memory --clear`, and review scans with `ScanSort.exe review --gui` instead of `review --cli`.
> - **Output to a file:** Output can be redirected, for example `ScanSort.exe history --json > history.json`.
> - **Closing the terminal:** You may close the terminal while the tray app runs.

---

## 💡 Folder Hints

If some of your folder names are ambiguous, you can help the AI with a `folder_hints.json` file in `%APPDATA%\ScanSort\` (or `~/.config/scansort/` on Linux):

```json
{
  "Finances/Utilities/Electricity": ["Origin Energy", "AGL", "power bill", "kWh"],
  "Medical/Dental": ["Bupa Dental", "cleaning", "orthodontics"],
  "Taxes/2026": ["ATO", "group certificate", "PAYG", "tax return"]
}
```

These keywords are injected into the AI classification prompt to improve accuracy. You can edit this file manually, or let ScanSort learn them automatically: whenever you file a document using the Review Dialog (`scansort review`), you can teach ScanSort a new keyword hint in one step. While the file contains a typing error, ScanSort works without hints and adds no new ones, so your own entries are never overwritten.

Event and trip folders (conferences, vacations, marathons) generally don't need hints — ScanSort recognises them automatically from dates and context.

---

## 📝 File Naming

All documents are renamed to a clean, consistent format:

```
YYMMDD_Description.pdf
```

- **Date** — extracted from the document content (statement date, invoice date, etc.). Falls back to today's date if none is found.
- **Description** — English summary in `Title_Case_With_Underscores`, max 60 characters.
- **Collisions** — if the name already exists, a counter is appended: `_1`, `_2`, etc.

Example: `260901_Origin_Energy_Electricity_Bill.pdf`

---

## 🔄 Automatic Updates

Standalone Windows builds check for updates from GitHub Releases on each launch. When a new version is found, ScanSort downloads and verifies it, then restarts to install it with a rollback-safe swap — no admin rights needed. Notifications tell you when the download starts and when the update is installed.

- **Monitoring starts after the download.** Scans that arrive meanwhile are filed afterwards. A download that takes longer than 10 minutes is stopped and tried again at the next launch.
- **Your own files stay.** Everything else in the ScanSort folder, such as a scan inbox or added OCR language files, is kept.
- **Starts with one-off options do not update.** With `--dry-run`, `--watch-folder`, or `--documents-root` no update is installed, because the restart would lose these options.
- **If an update cannot be installed,** the old version starts again, tells you so, and tries that version again after 7 days. If ScanSort cannot be started again after an update, a notification says so.

Disable with `scansort config --auto-update disable`, or check manually with `scansort check-update`.

---

## 🛠️ For Developers

### Running Tests

ScanSort enforces ≥95% test coverage:

```bash
# Lint
uv run ruff check .

# Format check
uv run ruff format --check .

# Test suite with coverage
uv run pytest
```

### Project Structure

```
scansort/
├── scansort/              # Core Python package
│   ├── classification/    # Gemini AI client, taxonomy scanner, prompt hints
│   ├── cli/               # CLI subcommands and argument parser
│   ├── core/              # Configuration, constants, filesystem utilities
│   ├── document/          # PDF conversion, metadata embedding, orientation
│   ├── logging/           # Audit logs, cost tracking, diagnostics
│   ├── pipeline/          # Watcher, stabiliser, hasher, review queue, dispatcher, worker
│   ├── platform/          # OS integrations (autorun, credentials, toasts)
│   ├── ui/                # System tray, review dialog, settings dialog, icon generator
│   └── updater/           # GitHub Releases self-update engine
├── tests/                 # Pytest test suite (mirrors package structure)
├── docs/images/           # Pictures for this README
├── pyproject.toml         # Project config (uv, ruff, pytest-cov)
└── scansort.spec          # PyInstaller build spec
```

### Tech Stack

| Library | Role |
| :--- | :--- |
| [google-genai](https://pypi.org/project/google-genai/) | Multimodal Gemini AI client for document classification |
| [watchfiles](https://pypi.org/project/watchfiles/) | Rust-powered filesystem watcher (wraps `notify` crate) |
| [pikepdf](https://pypi.org/project/pikepdf/) | Fast PDF page rotation, XMP/DocInfo metadata embedding, preview slicing, and decoding of the pictures in scanned pages |
| [pypdf](https://pypi.org/project/pypdf/) | PDF text extraction, blank-page inspection, page assembly for converted images, and OCR text-layer embedding |
| [img2pdf](https://pypi.org/project/img2pdf/) / [Pillow](https://pypi.org/project/pillow/) | Lossless image-to-PDF conversion |
| [pystray](https://pypi.org/project/pystray/) | Cross-platform system tray integration |
| [pydantic](https://pypi.org/project/pydantic/) | Configuration validation and structured AI response models |
| [keyring](https://pypi.org/project/keyring/) | OS credential vault for API key storage |
| [winrt](https://pypi.org/project/winrt-runtime/) | Native Windows toast notifications via PyWinRT 4.x (optional) |

### Key Conventions

- **Test-first** — write failing tests before production code. Every test must validate real behaviour, not inflate coverage.
- **≥95% coverage enforced** — `pytest` fails the build below this threshold.
- **Ruff** for linting and formatting — `ruff check .` and `ruff format --check .` must pass.
- **Secrets never in plaintext** — API keys go through `keyring`, are masked in output (`mask_api_key()`), and redacted from logs (`redact_secrets_from_text()`).
- **Atomic file operations** — all moves use advisory locks and collision resolution. No partial writes to the drop folder.

See [AGENTS.md](AGENTS.md) for detailed architectural invariants, development rules, and contribution guidelines.


