# AGENTS.md — Agent & Contributor Guide for ScanSort

This document defines repository instructions, architectural invariants, coding conventions, and operational workflows for autonomous AI coding agents and human contributors working on **ScanSort**.

---

## 1. Project Overview & Philosophy

**ScanSort** is a zero-touch, privacy-conscious desktop document organizer for Windows (with cross-platform support). It monitors a physical scanner drop folder, waits for scan completion, discovers pre-existing `Documents` taxonomies, classifies documents via Google Gemini, rights page orientation, embeds XMP metadata for Windows Search, and dispatches files atomically to the deepest matching subfolder.

### Core Tenets
1. **Zero-Leak Security:** API keys are encrypted at the OS level (Windows Credential Manager / DPAPI via `keyring`). Keys must **NEVER** be written to `config.json`, committed to Git, or exposed in plaintext in logs or exception traces.
2. **Non-Destructive Routing:** ScanSort never deletes unmatched files or invents rogue directory paths. Unmatched, ambiguous (<70% confidence), blank, or failed scans strictly route to the configured fallback folder (default `Documents/_Review_Needed/`).
3. **Atomic File Safety:** All file movements must be atomic with automatic collision resolution (`YYMMDD_Desc_1.pdf`) to guarantee zero data loss.
4. **Offline First & Rate Limited:** Sequential queue-based processing prevents scanner write collisions and avoids hitting Google Gemini API rate limits.

---

## 2. Repository Layout & Module Map

```
scansort/
├── .github/workflows/          # CI and Release workflows (Windows runners)
├── docs/images/                # Pictures for README.md
├── working-docs/               # Working documentation & PRD (local only, ignored by Git)
│   └── PRD.md                  # Comprehensive technical specification & requirements
├── scansort/                   # Core Python package (Python >=3.15)
│   ├── __init__.py             # Version definition
│   ├── __main__.py             # Thin CLI entrypoint shim
│   ├── classification/         # Multimodal Gemini classification & taxonomy mapping
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── client.py           # Multimodal Gemini structured classification client
│   │   ├── doctor.py           # Offline taxonomy-health analyzer & guarded mutation engine
│   │   ├── hints.py            # User keyword aliases loader (folder_hints.json)
│   │   ├── memory.py           # Local store of filing examples, retrieval, & confidence calibration
│   │   ├── models.py           # Classification domain models & sanitizers
│   │   └── taxonomy.py         # Recursive taxonomy scanner with noise filtering & caching
│   ├── cli/                    # Modular CLI subcommands and entrypoint router
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── args.py             # Typed, default-complete view over the argparse namespace
│   │   ├── completion.py       # Shell completion generator handler (bash, zsh, fish, powershell)
│   │   ├── config.py           # Configuration viewing and editing handler
│   │   ├── file_cmd.py         # Direct document filing handler (scansort file)
│   │   ├── help.py             # Contextual subcommand and program help handler
│   │   ├── history.py          # Filing history and audit trail inspection handler
│   │   ├── logs.py             # Log viewing, filtering, tailing, and maintenance handler
│   │   ├── memory.py           # Filing-memory inspection and control handler (scansort memory)
│   │   ├── ocr.py              # OCR backfill handler (scansort ocr-backfill)
│   │   ├── parser.py           # Unified argument parser builder
│   │   ├── rescan.py           # Taxonomy discovery and display handler
│   │   ├── review.py           # Interactive review session handler (--gui, --cli, --limit)
│   │   ├── root.py             # Main CLI execution router and console attachment
│   │   ├── stats.py            # Aggregate metrics, token usage, and cost analytics handler
│   │   ├── undo.py             # Reversal command handler
│   │   ├── update.py           # Check-update and self-update handlers
│   │   └── watch.py            # Watch and background monitor handler
│   ├── core/                   # Shared foundational utilities, constants, and configuration
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── config.py           # Pydantic configuration loader (%APPDATA%\ScanSort\config.json)
│   │   ├── constants.py        # Shared domain constants & defaults
│   │   ├── fs.py               # Atomic writes & moves, collision resolution, safe path validation, & advisory locks
│   │   └── timeutil.py         # Australia/Sydney wall-clock time helpers
│   ├── document/               # Document conversion, normalization, and PDF manipulation
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── converter.py        # Lossless JPEG/PNG/TIFF to PDF stream wrapping (img2pdf / Pillow)
│   │   ├── metadata.py         # XMP metadata embedding & pikepdf auto-rotation
│   │   ├── ocr.py              # Tesseract + pypdf invisible text-layer engine & bundled-binary resolver
│   │   ├── pictures.py         # Decoding & placement of pictures in PDF pages (blank check, preview, & OCR)
│   │   └── preview.py          # PDF 4-page / 10 MiB preview cap (pikepdf) & conservative local blank-page detector
│   ├── logging/                # Modular diagnostics, auditing, and cost accounting
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── audit.py            # Dual crash-safe JSONL and CSV logging engine
│   │   ├── cost.py             # Gemini API token usage accounting & USD cost estimation (3.1 & 3.5 Flash Lite)
│   │   ├── gemini_logger.py    # Structured model response, reasoning, and token logging
│   │   └── setup.py            # Persistent rotating file + stderr console logging (scansort.log)
│   ├── pipeline/               # Ingestion pipeline, watcher, stabilizer, hasher, dispatcher, & worker
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── coordinator.py      # End-to-end ScanSortPipeline coordinator
│   │   ├── dispatcher.py       # Destination safety resolution, collision handling, and atomic filing
│   │   ├── hasher.py           # Streaming SHA-256 duplicate scan interception
│   │   ├── ocr_backfill.py     # In-place OCR backfill orchestration, audit, & review routing
│   │   ├── review.py           # Review queue discovery, atomic filing, & dismissal under lock
│   │   ├── stabilizer.py       # File-lock polling, open-writer detection, & growth tracker
│   │   ├── undo.py             # Filing move reversal, drop folder restoration, & audit update
│   │   ├── watcher.py          # Rust-powered watchfiles monitor with debouncing
│   │   └── worker.py           # Sequential queue worker with rate limiting
│   ├── platform/               # Platform and OS integrations (Windows Registry, toasts, credentials, locks, console)
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── _commands.py        # Shared quoted executable-invocation formatter (frozen/dev)
│   │   ├── _linux.py           # Shared Linux XDG file write/remove helpers
│   │   ├── _winreg_seam.py     # Shared lazy-import seam for the winreg test mock
│   │   ├── autorun.py          # Windows Registry (HKCU Run) & Linux autostart manager
│   │   ├── console.py          # Windows GUI-subsystem console attachment & detachment (AttachConsole/FreeConsole)
│   │   ├── context_menu.py     # Windows Explorer (HKCU SystemFileAssociations) & Linux context menu manager
│   │   ├── instance_guard.py   # Non-blocking single-instance lock (fcntl/msvcrt)
│   │   ├── notifications.py    # Reusable filing-lifecycle toast messages (success/failure/stranded/folder unavailable)
│   │   ├── secrets.py          # OS credential vault, key masking, & regex log redaction
│   │   └── toasts.py           # Windows native toast notifications (lazy optional 'windows' extra)
│   ├── ui/                     # Desktop system tray and settings user interface
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── drop_zone.py        # Tkinter quick-filing drop zone window
│   │   ├── icon.py             # Procedural high-DPI Pillow icons (active & paused badge states)
│   │   ├── memory.py           # Tkinter filing-memory window (forget, clear, & rebuild)
│   │   ├── review.py           # Tkinter review dialog with live suggestions & keyword hints
│   │   ├── settings.py         # Tkinter settings modal dialog with treeview folder picker & hot-reload
│   │   ├── singleton_window.py # Shared singleton Toplevel lifecycle (root ownership, mainloop guard)
│   │   └── tray.py             # Pystray background system tray application & menu actions
│   └── updater/                # Modular GitHub Releases self-update engine
│       ├── __init__.py         # Package interface re-exports
│       ├── downloader.py       # Chunked streaming, SHA-256 verification, zip extraction, & staging
│       ├── feed.py             # Release feed query, tag parsing, & candidate evaluation
│       ├── installer.py        # Rollback-safe directory swap, collision handling, & lock retry
│       ├── process.py          # Process waiting, detached child spawn, & helper orchestration
│       └── state.py            # Update state persistence & check interval tracking
├── tests/                      # Pytest automated test suite (>=95% coverage enforced)
│   ├── classification/         # Tests for client, doctor, hints, memory, models, and taxonomy
│   ├── cli/                    # Tests for modular CLI subcommands (including file) and parser
│   ├── core/                   # Tests for config, constants, fs, and time utilities
│   ├── document/               # Tests for converter, metadata, OCR engine, pictures, and preview
│   ├── logging/                # Tests for audit, setup, cost, and gemini_logger
│   ├── pipeline/               # Tests for coordinator, dispatcher, hasher, review, ocr_backfill, stabilizer, undo, watcher, worker
│   ├── platform/               # Tests for autorun, console, context_menu, instance_guard, notifications, secrets, toasts
│   ├── ui/                     # Tests for tray application, procedural icon, review/settings/memory/drop-zone dialogs, and singleton window
│   ├── updater/                # Tests for downloader, feed, installer, process, and state
│   ├── test_release_workflow.py # Checks of the release workflow (tag filter, smoke test, latest release)
│   └── conftest.py             # Global test isolation fixtures & hermetic mocks
├── pyproject.toml              # Astral uv project config, ruff, & pytest-cov settings
├── scansort.spec               # PyInstaller standalone Windows executable build spec (embeds dynamic PE version info)
├── config.example.json         # Reference configuration template
├── folder_hints.example.json   # Reference keyword hints template
└── README.md                   # User-facing manual with Mermaid architecture diagrams
```

---

## 3. Mandatory Development Invariants

When modifying or extending ScanSort, you **MUST** uphold the following rules:

### A. Secret Protection
- **Never** add fields to `AppConfig` that serialize API keys to `config.json`.
- When displaying keys in UI or CLI, always wrap with `scansort.platform.secrets.mask_api_key()` (`AIza••••••••XXXX`; a value of fewer than 16 characters shows bullets only).
- When logging exception strings that may touch the API client, wrap with `scansort.platform.secrets.redact_secrets_from_text()`.
- Keys must pass `scansort.platform.secrets.validate_api_key()` (printable ASCII without spaces) before they are stored or sent, because the HTTP library quotes a broken key in its error text.
- **Vault access:** Each keyring backend raises its own exception types, so vault calls catch `Exception`.
  - `set_api_key` reads the key back after storing it, because a disabled keyring accepts it silently.
  - `get_api_key(include_env=False)` returns only what the vault holds; use it to remember the key for a rollback.

### B. Filename & Path Sanitization
- Generated filenames must strictly adhere to `YYMMDD_<Description>.pdf`.
- Document descriptions must be sanitized via `sanitize_description()`:
  - English only (translated if foreign).
  - Format: `Title_Case_With_Underscores`.
  - Strip Windows-illegal characters: `< > : " / \ | ? *` and excessive punctuation.
  - Apostrophes are removed (`Driver's` gives `Drivers`); typographic dashes, quotes, and bullets separate words.
  - Maximum character cap: 60 characters (whole-word truncation; NFKC-normalized, Unicode format characters removed).
- Dates are NFKC-normalized, returned in ASCII digits, and validated as real calendar dates; date-stamped fallbacks use **Australia/Sydney** wall-clock time (see `scansort.core.timeutil`, bundled `tzdata` dependency). Gemini does not know the current date: the system instruction asks for `000000` when a document has no date, and `sanitize_date` then supplies the current one.

### C. File Ingestion & Stability
- Physical scanners write files progressively. **Never** process an incoming file immediately on filesystem notification.
- Always wait for write stabilization via `scansort.pipeline.stabilizer.wait_for_file_stability()`. It requires all of the following:
  - **No change:** The size and the modification time stay the same, and the file is not empty.
  - **No lock:** A non-blocking lock can be taken. On POSIX it is a **shared** one, because NFSv4 refuses an exclusive lock on a file opened for reading.
  - **No open writer:** On Windows `CreateFileW` opens the file without write sharing. On Linux a read lease (`F_SETLEASE`) is requested, but only for `OPEN_FILE_MAX_AGE_S` (60 s) after the last write, because some network mounts always report a writer.
- A writer on another computer (SMB) is not noticed by its open handle. The pipeline therefore still requires a ~1 s window without a change and re-verifies the source (size + mtime) immediately before dispatch; defer rather than file a partial snapshot.
- Stabilization must fail fast only when the file is missing from a folder that still exists. A missing folder (unplugged drive, offline share) and transient `stat()` errors (AV/SMB locks) are retried within the timeout window rather than skipping an otherwise-fileable scan.
- **Deleting and moving the source:** A source is deleted after filing only if it is still the snapshot that was filed and no program has it open. A failed scan is moved to the review folder only after it has been unchanged for `FAILED_SOURCE_QUIET_S` (10 s).
- **Scans that are still open:** `ScanSortPipeline.run_worker(file_queue, stop_event, on_processed=None)` hands a scan that it cannot read, because another program still has it open or because the drop folder is out of reach, to `self.requeue`. The monitor sets this to `DropFolderWatcher.requeue`, which returns False for a file outside the drop folder.
  - The regular sweep queues the scan again once it is closed, unless ScanSort is paused or a newer version of the scan has got its own entry meanwhile.
  - A scan that never stabilizes, or that changes while it is processed, shows the stranded toast, unless the monitor tries it again. Nobody else does, so a file outside the drop folder and every file of `scansort file` show it.
  - A scan that ScanSort may not read (`lacks_read_permission`) shows the toast although the watcher keeps it, because only the user can correct the permission.
  - `on_processed` is called after every scan until the pipeline closes; the monitor uses it to refresh the tray menu.
- The watcher must sweep pre-existing drop-folder files at every cycle start so scans that arrived while the app was off are still filed, and must re-sweep once after watchfiles registers its baseline (the generator's first wake) so a file created in the sweep/registration gap is never stranded. Sweep/event dedup is keyed on `(path, mtime_ns)` in a shared registry so a file still growing after a stabilization timeout is retried by a later sweep, while an unchanged file is not double-enqueued (`resume()` sweeps and cycle sweeps share this registry, and `_enqueue_candidate` re-checks the paused flag under the lock so a batch racing `pause()` cannot slip through).
- **Lost events and outages:** Native change events can be lost. The watcher therefore also sweeps at every wake (after each batch of changes, and about every 5 s without one) and checks each time that the drop folder still exists. If it is gone, the cycle ends and `start()` retries. An outage is reported through `unavailable` and `on_availability_change`; each error text is logged as a warning once per outage and again after `ERROR_REMINDER_S` (1 hour).
  - **Listing:** A listing that fails changes nothing, so that waiting scans are not queued again. A listed time that differs from the known one is checked against the file, because Windows can list an older time while a file is open.
- **One way into the queue:** Queue scans only through `DropFolderWatcher._queue_changed`, with the watcher lock held. It allows one waiting entry per file, and `pause()`, `switch_folder()`, and `rescan()` rely on the lock to take back every waiting entry.
  - **Returning files:** The version of a deleted path is forgotten (`_GONE`), so a scan that returns with its old modification time is new. The path itself stays known while its entry waits in the queue, so that it does not get a second one.
  - **After dry run:** `rescan()` queues the whole folder again when dry run is switched off.

### D. Duplicate Prevention & Safe Move Reversal
- Compute streaming SHA-256 before invoking Gemini OCR.
- Check against `history.jsonl`. Duplicates must be routed to `Documents/_Review_Needed/Duplicates/` with status `DUPLICATE` without invoking Gemini, saving API quota. A history read failure (`OSError`) must fail **closed**: propagate so the item is routed to `_Review_Needed/` rather than being misread as "not a duplicate". The duplicate check must be re-verified under `operations.lock` immediately before dispatch so a concurrent process filing identical content cannot be raced.
  - **Only real filings count:** `check_duplicate()` ignores `DUPLICATE` rows, which describe a parked extra copy. An `UNDONE` row cancels the filings to its own `destination_path`, and those to its `original_path` if the document went back under another name (`restored_path`). `DISMISSED` cancels the rows before it, unless the deleted file was an extra copy and not the filed document. With `docs_root` a filing counts only while the filed copy still exists somewhere below it (outside a `Duplicates/` folder).
  - **Older filings:** With `docs_root` all remaining filings are tried, newest first, because an older copy can still be there after a newer one was deleted. A filed PDF that was filed again is followed through its `filed_sha256`. The path in the review folder that a `REVIEWED` filing has emptied does not count, because such names are used again.
  - **Two digests:** A row is found by the digest of the scan (`sha256`) and by that of the filed PDF (`filed_sha256`, taken after the metadata step).
  - **Own output:** The digest of a PDF that ScanSort wrote (`filed_sha256`, `OCR_BACKFILLED`) counts only while that very PDF has the recorded path.
  - **Own row:** A file never matches the row that describes the file itself (`ignore_path`).
  - **Parallel runs:** If another run has filed the same source meanwhile, `process_file` returns that destination (`find_recorded_filing`) instead of reporting a failure.
  - **Damaged lines:** Bytes that are not valid UTF-8 must never stop filing: every line is decoded with `errors="replace"`.
- **Undo:** `scansort undo` moves a document back to the folder it came from, with the prefix `_undone_` (e.g., `_undone_YYMMDD_Desc.pdf`). The drop folder watcher strictly ignores files with this prefix to prevent automated re-filing loops. The result message names the reversed document and its folder, and both `history.jsonl` and `history.csv` get an `UNDONE` record.
  - **Reviewed documents:** A `REVIEWED` filing returns to the review folder under its old name **without** the prefix, because that folder is not watched and the review queue finds the date, summary, and suggestion by name. The `UNDONE` row records the place in `restored_path`, so that the queue does not show the context of another document that had the same name in the meantime. A scan that had failed stays `FAILED` in the queue, because its title is only a file name and must not be offered as a keyword hint.
  - **Unreachable folder:** If the old folder is out of reach, the document goes to the drop folder, always with the prefix. The preview mentions this if the old folder does not exist.
  - **Leftover original:** An original scan that could not be deleted after its filing and is still in the drop folder gets the prefix too, or the user is told that it will be filed again.
  - **Skipped records:** A record is skipped when it lacks `original_path`, when its destination is not an existing file, or when a newer record shows that another action has emptied or refilled the path. Each `UNDONE` row, and each `DISMISSED` row for its `original_path`, cancels only the next older row of that path, because an undone review filing can bring an earlier document back to the same path. A skipped `REVIEWED` row whose filed copy is gone does the same for its `original_path`. `OCR_BACKFILLED` does not count as such an action, because it rewrites the same document.
  - **Errors:** `undo_last_move` raises `OSError` when the history cannot be read or the physical restore fails; `run_undo` turns it into a message.
- **Unreadable history:** It must never look like an empty one (undo, `scansort history`, Taxonomy Doctor).
- **Dry-Run Mode changes no document:** Undo only names the document and its target (`preview_undo`, `dry_run_message`). `file_reviewed_item` and `apply_doctor_action` refuse with `DRY_RUN_REFUSAL`. `dismiss_review_item` does not know the setting, so the review window checks it before the call and the terminal session before its first question.
- Manual review filing (`file_reviewed_item`) must also re-check the SHA-256 against `history.jsonl` under `operations.lock` before moving. On a hit the presentation layer asks the user to confirm; declining routes the item to `_Review_Needed/Duplicates/` with `DUPLICATE` status, and confirming files it normally. Cancelling the question (Ctrl+C or end of input in the terminal) is not an answer and must change nothing. The digest is always computed from the original bytes before the in-place metadata rewrite and stays on the `ReviewItem`, so a retry after a failed move records the same digest.

### E. Orientation & Windows Search Indexing
- If Gemini returns non-zero `orientation_correction` (90°, 180°, 270°), rotate pages using `pikepdf` (`page.rotate(angle, relative=True)` so `/Rotate` stays canonical mod 360). The one angle is applied to every page, so the prompt asks for a value other than 0 only if every page shown needs the same turn.
- When a PDF already carries an XMP packet, merge the new `Title`/`Subject`/`Keywords` into that packet (preserving unrelated XMP nodes, with `update_docinfo=False`) instead of returning the stale pre-existing bytes; malformed pre-existing XMP must degrade to a fresh packet rather than aborting processing.
- Embed DocInfo and XMP metadata (`Title`, `Subject`, `Keywords`, `Author`) into every output PDF that is not digitally signed, to enable native Windows Start Menu search indexing: generate an XMP packet on every output and preserve any pre-existing `/Metadata` stream.
- **Exception for signed PDFs:** A digitally signed PDF (`is_signed_pdf`: `/ByteRange` in the bytes) is filed byte for byte, without embedded metadata, rotation, or text layer, because any rewrite invalidates the signature.
- **Damaged page trees:** `ensure_all_pages_readable` compares the `/Count` of the page tree with the pages that `pypdf` finds, before any rewrite. The metadata step also compares them with the pages that `pikepdf` will write, because qpdf drops an object with a syntax error that `pypdf` tolerates. For the same reason it compares, page by page, the number of content streams, pictures and forms that both find. A PDF that would lose any of these is routed unchanged to `_Review_Needed/`. Read `/Count` with `pypdf`, not with `pikepdf`: qpdf corrects it while it opens the file.
- **Copy and print restrictions:** A rewrite removes the encryption of a PDF that opens without a password. Automatic filing names this in the toast and the log, filing from review in the log (which a terminal session shows) and in the toast of the review window, the OCR backfill in its output and the log.
- **Pictures in PDF pages (`scansort.document.pictures`):** `decode_picture()` is the one place that decodes a picture of a PDF page, for the blank check, the preview, and OCR.
  - **Decoder:** It reads PNG-filtered pictures with `pikepdf`, because `pypdf` garbles rows whose pixels do not fill whole bytes and needs many seconds for a page at 600 dpi. All other pictures go through `pypdf`, and so do PNG-filtered ones with whole-byte pixels that have a mask or that `pikepdf` cannot read.
  - **Limits:** Put `apply_configuration(**PDF_DECODE_LIMITS)` around every function that touches a picture, text extraction included. The default limits of `pypdf` refuse colour pages above 18.75 megapixels and streams above 75 MB, `pypdf` does not read an object again that it has refused once, and the setting is a context variable that new threads do not inherit by default. `pikepdf` has limits of its own, which apply to the whole process; `pictures.py` sets them when it is imported.
  - **Direction:** OCR and the preview take a picture out of its page, so they turn it by `shown_turn()` to the way the page shows it: `/Rotate` plus the turn in the matrix that draws it.
- **Image conversion (`scansort.document.converter`):** It is lossless, because the original is deleted afterwards: JPEG streams are wrapped unchanged, and every PNG or TIFF page is embedded on its own by `img2pdf` with its own horizontal and vertical DPI.
  - **Exceptions:** 16-bit gray becomes 8-bit, transparent parts become white, and other colour models such as CMYK become RGB.
  - Pass 1-bit pages as Group 4 TIFF, never as PNG, because `pypdf` misreads those.
  - Convert one frame at a time, so that a long TIFF never holds all uncompressed pages in memory.
  - Pillow's JPEG-based PDF writer is only the fallback.

### F. In-Place PDF Modification on Windows
- Always buffer PDF bytes into `io.BytesIO` before parsing with `pikepdf`/`pypdf` when replacing files in-place. On Windows, active file handles cause `PermissionError: [WinError 32]` during atomic replacement (`tmp_path.replace(target_path)`).
- Always clean up temporary files in `try...finally` blocks.
- **Writing (`scansort.core.fs.atomic_write`):** It repeats a rename that Windows refuses for up to 1 s. On POSIX it also gives the file the mode of the file it replaces (or the usual mode of a new file) and syncs the folder after the rename. It replaces a symbolic link; `save_config` and `save_folder_hints` therefore resolve a link first.
- **Moving (`scansort.core.fs.move_into`):** This is the only way to move a document. It reserves a free name with an empty file, copies through `atomic_write` when a rename is impossible, removes a partial or empty destination after a failure, and never deletes a destination with content while the source is gone. `remove_file` also deletes a write-protected file, but leaves the mode of a file that it cannot delete as it was.

### G. Path Traversal & Destination Defenses
- Never trust model-generated `target_folder` values or user-specified `fallback_folder` settings. Reject leading slashes, Windows drive letters (e.g., `C:\`, `D:/`), and `..` traversal segments.
- Verify that destination directories strictly satisfy `target_dir.is_relative_to(docs_root)`.
- Enforce that `watch_folder` and `documents_root` cannot be the same directory **or contain each other** (containment in either direction enables self-filing feedback loops). Paths located under a regular file are rejected.
- Only the exact `_Review_Needed` literal may bypass the taxonomy membership gate — never a `_Review_Needed*` prefix — so model-invented subfolders are never auto-created. The classifier always answers with this literal; `ScanSortPipeline._use_fallback_folder` replaces it by the configured `fallback_folder` directly after classification. Elsewhere in this document `_Review_Needed/` stands for the configured folder.
- Semantically invalid `config.json` settings cause fail-fast `ValueError`s naming the offending fields; never silently reset a parseable config to defaults or persist a fallback model. A `config` change is passed to `load_config(overrides=...)`, which replaces the stored values before validation, so a command can correct the value that is invalid. When the requested value itself is invalid, the `ValidationError` is passed on unchanged, because the message must not blame the file.
- Taxonomy discovery must skip symlinks/junctions (escape- or cycle-prone) and, on Windows, hidden-attribute folders.
  - **Ignore list:** Names in `DEFAULT_IGNORED_FOLDERS` are skipped only directly below the documents root, where programs create their folders, so `Subscriptions/Adobe` is a normal destination.
  - **Check of one folder:** `folder_is_discoverable()` answers whether the scan would list a folder and must follow the same rules.
  - **Speed:** Take the entry type from the listing (`Path.info`), never with one query per file.
- The folder cache is revalidated on a TTL (and on the in-memory fast path) so deleted folders are never advertised/re-created.
  - **Pruning:** Cached entries replaced by symlinks/junctions/hidden folders are pruned together with everything below them; other reparse points (OneDrive folders) stay, as in the live scan.
  - **Validity:** The cache file stores `documents_root`, `max_depth`, and `fallback_folder` and is used only when all three match; a malformed cache (non-string `documents_root`, non-dict JSON) falls back to a rescan rather than raising. A scan with unreadable folders is incomplete: return it, but never cache it. After a failed write of the cache file the folders are scanned again, because the file still holds the older list.
  - **Threads:** `FolderMapper` is used by the worker, the tray, and Settings at the same time: every access to its cache holds its lock, and settings change only through `reconfigure()`.
- Compare folder names only with `scansort.core.fs.folder_key` (letter case, slashes, blanks around a name, composed or decomposed accents), and continue with the name on disk (`find_existing_folder`). Never create a folder from a spelling that only looks new.
  - **Exact names:** An exact name on disk always wins, then the name without stray blanks and slashes, then a look-alike. Pass the raw text to `find_existing_folder`, because two folders can differ only in an invisible blank.
  - **Trailing periods:** `normalize_relative_folder` drops them on Windows, as Windows does when it creates the folder.
- Resolved `_Review_Needed` and `_Review_Needed/Duplicates` directories must themselves satisfy `is_relative_to(docs_root)`; a symlinked/junctioned review directory must raise `ValueError` for every document meant for it rather than moving files outside the managed root. Ordinary folders stay usable, and the tray menu, `scansort review`, and `scansort rescan --doctor` handle that error. Review-queue discovery skips candidates whose resolved path escapes `docs_root`, and `dismiss_review_item` refuses (raises `ValueError`) to unlink an item outside the managed root when a `docs_root` is supplied.
- `config.json` load-modify-save spans are serialized under `operations.lock` (CLI `config` mutations and the Settings dialog save) so concurrent writers cannot silently drop each other's field changes. Read-only calls (`config`, `--show`, `--json`, `--get`, `--path`) never take the lock; a change that cannot get it exits with 1 and saves nothing.
  - **Settings dialog:** It re-loads the on-disk config inside the lock and overlays only those of its fields (`_DIALOG_MANAGED_FIELDS`) that the user changed, plus `start_on_boot`, which comes from the operating system. So the dialog's stale snapshot never reverts a concurrent CLI mutation, and a one-time option such as `watch --dry-run` is never written to the file. The running session still receives every value that the dialog shows.
- `relative_folder_is_safe` rejects embedded NUL bytes and whitespace-padded `..` segments. Unknown `config.json` keys are logged and ignored (forward-compatible).
- A damaged `config.json` (unreadable, not UTF-8, not JSON, not an object, a link to a missing file) falls back to defaults only in plain `load_config()`. Every caller that saves the result or files documents with it uses `load_config(strict=True)` (CLI commands through `_load_config_or_exit`), which raises `ValueError`; otherwise the defaults would replace the user's settings. With `strict` the error is not logged, because the caller reports it; `_load_config_or_exit` also writes it to the log file (INFO), because nobody sees what the start at login prints on Linux.
- Folder settings go through `absolute_folder()` (expands `~` and environment variables, rejects anything but a full path); one-off command-line folders go through `expand_folder()` and may be relative. Where a setting is read or checked, resolve the folder with `resolve_folder()`, never with `Path.resolve()`, which raises `OSError` on Windows for an unreachable share. The parser rejects blank paths for these folders and for the `ocr-backfill` targets (`_path_arg`).
- The default Documents root on Windows is the folder the shell reports (`SHGetKnownFolderPath`), not `%USERPROFILE%\Documents`, because OneDrive backup may have moved it.
- The Gemini classification system instruction explicitly instructs recognition of event and trip folders (e.g., conferences, marathons, vacations) and cross-references document dates (billing date, stay check-in/out, travel dates) and locations against event timing to route travel, lodging, and logistics receipts with high confidence ($\ge 0.70$).

### H. Intermediate File Isolation
- Never write intermediate PDFs or temporary conversion files into the monitored drop folder. Always store working files in the application temp directory (`app_dir / "tmp"`).
- Names of working copies use at most 40 characters of the original name, because that name can already be as long as the file system allows.
- Before the worker starts, `scansort watch` deletes the `*.pdf` and `*.tmp` files in this directory that are older than 24 hours (by `st_ctime`). Update archives are kept.

### I. Worker Fault Tolerance & Rate Limiting
- The background processing worker must never crash on transient API rate limits (429/503) or network disconnects.
- The Gemini client must keep its time limit (300 s per request), its retries (4 attempts for 429/5xx), and `vertexai=False`. A reply without a usable JSON object (blocked, cut off, empty) is a failure and names its `block_reason`/`finish_reason`; a confidence outside 0 to 1 counts as 0.0, and characters that XML 1.0 forbids are replaced by blanks in all text fields.
- Route failing items to `_Review_Needed/` (fallback folder) with a `FAILED` audit record and diagnostic logging, and keep the queue worker alive.
- **Shutdown:** The worker finishes the scan in progress and takes no further one; the scans that wait stay in the drop folder for the sweep at the next start. `watch` waits at most `SHUTDOWN_WAIT_S` (20 s) for it. A scan that needs longer, for example because Gemini does not answer, is cut off and also stays there. `ScanSortPipeline.close()` refuses new documents and waits for filings that were started from the tray or the Drop Zone, so windows of the running app must use its pipeline and not create their own.
- Staging failures in `process_file` must route to `_Review_Needed/` with a `FAILED` record and notification, like every other failure mode — never a silent `return None`.
- Resolve-then-move critical sections (`dispatch_file`, duplicate routing, `_route_failed_to_review`, `file_reviewed_item`, `undo_last_move`, the OCR backfill) must hold the cross-process advisory lock (`app_dir/operations.lock`, `scansort.core.fs.interprocess_file_lock`).
  - **Inside the lock:** The history row belongs inside the same lock, because on Windows two processes that append at the same moment can overwrite each other's record. The pipeline also deletes the source there. Toasts belong outside.
  - **Waiting:** On Windows a busy lock is requested again for up to `LOCK_WAIT_S` (5 minutes).
- **Last check before dispatch:** A target folder that no longer exists is replaced by the configured review folder; a folder that the user has renamed, merged, or deleted meanwhile must not come back. A filing whose planned name was taken is recorded as `COLLISION_RENAMED`.
- **Appending to the history (`scansort.logging.audit`):** `history.jsonl` and the CSV files are appended through `_append_line`: one write per complete line, never onto the end of a cut-off line. A fragment that a full drive has left is removed, so that the line can be repeated, and in a CSV file the open quote of a cut-off row is closed first.
  - **`history.jsonl`:** The append is repeated for up to `JSONL_RETRY_S` (1 s). `log_scan` returns whether the record was written, and the filing toast says when Undo cannot reverse a filing.
  - **CSV lock:** The header check and the append share one interprocess lock (`<file>.lock`), so that two writers never write the header twice. If the lock cannot be taken, the row is still written.
  - **Files open in Excel:** Excel locks a CSV file that it shows. Rows that cannot be written are kept in memory as encoded lines, per file (`_PENDING_LINES`), and written before the next one. "View Scan History" in the tray opens a copy, never the live `history.csv`.
- Audit CSV headers must be created without truncation (append-when-empty, never `"w"`), and cells are neutralized against spreadsheet-formula prefixes and un-encodable surrogates. An error of one sink must never abort the other: JSONL writes guard `(OSError, UnicodeError, TypeError, ValueError)` and serialize with `default=str`, CSV writes guard `(OSError, UnicodeError)`.
  - **Encoding:** New CSV files start with a UTF-8 mark so that Excel recognises the encoding; read them with `utf-8-sig`.
  - **Mirror:** A missing or empty mirror starts as a copy of `history.csv`. From then on exactly the rows that `history.csv` still lacks wait for the mirror too.
- **CSV schema migration:** when an existing `history.csv`/mirror CSV carries a header that is a strict prefix of the canonical `CSV_HEADERS` (i.e. new columns were appended in a later release), `AuditLogger._migrate_csv_header` rewrites it under the interprocess lock via `atomic_write`, padding every data row with empty cells so positional readers (e.g. `pandas`) stay aligned. Unrecognized/foreign header shapes are never rewritten, and any read/write failure, including `csv.Error` from a damaged file, degrades to a logged error rather than aborting the audit. A rewritten file starts with a UTF-8 mark.

### J. Strict Test-Driven Development (TDD) & Zero "Test Slop"
- **Always write tests first:** For any new feature, bug fix, or behavioral change, write failing automated tests before writing production code.
- **Purposeful & Functional Tests:** Every test must have a distinct functional purpose and test a real contract, behavior, edge condition, or failure mode.
- **Zero Test Slop:** Never write shallow, hollow, or meaningless tests purely to inflate coverage metrics (e.g., testing tautologies, over-mocking until no production logic executes, or executing code paths without meaningful assertions). All tests must rigorously validate expected outputs and side-effects.

### K. Mandatory Documentation Synchronization
- **Always Update Context & Documentation:** Whenever modifying, adding, or refactoring features, CLI options, architectural invariants, configuration settings, or error handling, you **MUST** update `README.md` and repository context files (`AGENTS.md`) to reflect the changes before committing. Never leave user documentation or agent context files stale or out of sync with production code.

### L. Windows Text File & BOM Compatibility
- Always use `encoding="utf-8-sig"` when reading user configuration and hint files (`config.json`, `folder_hints.json`) to transparently support files saved with a UTF-8 Byte Order Mark (BOM) by Windows Notepad.

### M. Single-Instance Guard & Self-Update Safety
- The background watcher must hold the non-blocking single-instance lock (`app_dir/instance.lock`, `scansort.platform.instance_guard.instance_guard`) for its entire lifetime; a second `watch` process exits immediately instead of running a duplicate, double-filing watcher, and says so with a toast, because the first one may still be closing. The self-update swap must re-acquire this guard (plus the update lock of the install folder, see below) before touching the install directory. These two locks decide whether a ScanSort still runs, not the wait for the old PID.
- `watch` must not apply an update when `--dry-run`, `--watch-folder`, or `--documents-root` was given: the restart after the update would lose these options and, for example, file documents for real.
- `watch --minimized` (the start at login) waits up to `FOLDER_WAIT_S` (10 minutes) for folders that are out of reach; the monitor must not start without them. Every early exit of `watch` must reach the user through `report_outcome` or a toast, because the packaged app often has no console.
- `scansort.updater` must **never** run an update check, download, or install outside a frozen Windows build with `auto_update` enabled: development runs (Linux or `python -m scansort`) are inert. Do not add API keys, tokens, or other secrets to the update channel or state files.
- Release candidates must satisfy every gate: tag parses as clean `vMAJOR.MINOR.PATCH` (no pre-releases), asset name is exactly `ScanSort-<tag>-windows-x64.zip`, and the version is strictly newer than the embedded `__version__`.
  - The **automatic** update also refuses versions that are not newer than the last applied version in `app_dir/update_state.json`, which prevents install loops.
  - `check_for_updates` (`scansort check-update` and the tray) only reports and must not apply that gate: after going back to an older build the newer version has to be offered again.
- **Update state (`app_dir/update_state.json`):** Updates check on every launch by default (`update_check_interval_days: 0`, bounded `0..60`). Missing, malformed, or future timestamps must count as expired in both checks:
  - `checked_at` is written only when a check found nothing newer, so a failed download or hand-off is tried again at the next launch.
  - `attempted_version` / `attempted_at` are written after the hand-off to the helper: a version whose install then failed is held back for 7 days (`recently_failed`) and a toast says so at every launch. Without that pause the old build, which the helper starts again after a failure, would hand off the same release in an endless loop.
- Downloads must be streamed to `app_dir/tmp` and verified against the declared size and, when GitHub publishes one, the SHA-256 digest. The asset `browser_download_url` must match the expected `https://github.com/<repo>/releases/download/<tag>/` prefix. Archive extraction must reject absolute paths, `..` segments, and Windows drive prefixes (ZipSlip), enforce an aggregate uncompressed-size cap, and require a root `ScanSort.exe` before any swap.
  - **Waiting time:** A toast announces the download, because monitoring starts only afterwards, and the transfer stops with `UpdateError` after `DOWNLOAD_TIME_LIMIT` (10 minutes).
  - **Errors:** `extract_bundle` must turn every kind of archive damage (also `zlib.error`, `LZMAError`, `ZstdError`, `EOFError`, and `UnicodeDecodeError`) into `UpdateError`, and no error in `maybe_apply_auto_update` may keep `watch` from starting.
- **One update lock per install folder:** The auto-update download/stage/hand-off and the swap in the helper must hold `update_lock_path(install_dir)`, which is `<install_dir>.lock/update.lock` beside the install folder (non-blocking in the app: skip and retry later).
  - It must not lie in `app_dir`: several Windows accounts can share one install folder, and the sibling-directory cleanup of one account would delete the live `--self-update` helper of another. The lock has a folder of its own because standard users cannot create files in the root of a drive.
  - A failed hand-off removes the staged and the helper folder while it still holds the lock, and the toast "Restarting to install it" may only follow a successful hand-off.
  - A staging directory that cannot be fully cleared must abort the stage (`UpdateError`) rather than overlaying a hybrid install tree.
- **Installer & Process Separation (`scansort.updater.installer`, `scansort.updater.process`):** Installation swapping, directory management, process waiting, and helper execution are encapsulated in the modular `scansort.updater` package. Staging lives in a sibling directory of the install directory (same volume). Install swaps are rollback-safe:
  - **Order:** Rename the staged tree to `<staged name>-ready` (this waits for locks on the new files while the old install is still in place), rename the current install aside, rename the ready tree into place, move everything back that ScanSort did not bring (all entries except `ScanSort.exe` and `_internal`, and added `*.traineddata` files), and only then remove the backup.
  - **Rollback:** If the ready tree cannot be moved in, rename the backup back and exit nonzero: the auto-start target must never point at a missing directory. An `.old-*` folder that still holds files of the user must never be deleted, also when the new install already has an entry of the same name.
  - **Restart:** After every failure the helper starts the old build again. A toast tells the user when the old build, or the new one after a successful swap, cannot be started. When `recently_failed` does not hold the version back (the state file is not writable, or the old build is 2.1.0 or older and never records an attempt), the helper also holds `app_dir/update.lock` and the update lock of the install folder for `RESTART_GUARD_SECONDS`, so that the old build skips the update at this start.
- **CWD Safety & Transient Lock Tolerance:** On Windows, holding a directory as CWD prevents rename or deletion. The parent process shifts CWD to `install_dir.parent` before spawning the helper, the helper is spawned with `cwd=install_dir.parent`, and `perform_self_update` ensures its own CWD is outside `install_dir` and `staged_dir`. Directory renames (`_rename_dir_with_retry`) retry with backoff on transient sharing violations (`WinError 32` / `WinError 5`) while antivirus (Windows Defender) and kernel handle teardown finish clearing.
- **Isolated Helper Execution (`helper-*`):** On Windows, actively mapped executables and DLLs lock their directory from rename/deletion (`[WinError 5] Access is denied`). To ensure `staged_dir` can be renamed into `install_dir` without collision, `spawn_update_helper` copies the staged build to an isolated sibling helper directory (`<install_dir>.helper-<version>`) and launches `helper_dir / "ScanSort.exe"` with `--self-update`, leaving `staged_dir` completely unlocked. `cleanup_stale_updates` prunes `*.helper-*` sibling directories alongside `*.stage-*` and `*.old-*`, skipping the active executable's own directory so the running helper avoids self-deletion locks (`[WinError 5] Access is denied`), while `announce_applied_update` cleans leftover helper directories and the cached release zip in `app_dir/tmp` upon relaunch of the newly installed application.
- The helper (spawned from the isolated helper copy, hidden `--self-update` mode) waits for the old PID using a native `OpenProcess`/`WaitForSingleObject` handle — never `os.kill(pid, 0)`, which is not an existence probe on Windows. If `OpenProcess` fails with `ERROR_ACCESS_DENIED` during parent termination, it polls until handle acquisition or `ERROR_INVALID_PARAMETER` (process gone). This wait comes before every other check, because a failure starts the old build again, which ends at once while the old process holds `instance.lock`. If the PID still exists after the wait, log a warning and go on to the locks: Windows may have given the ID to another program, and a live ScanSort still holds `instance.lock`. Detached children must use `DETACHED_PROCESS | CREATE_NO_WINDOW` with all standard handles closed.
- Toasts (`scansort.platform.toasts`) are best-effort and never raise: they no-op off-Windows, lazily import the optional `windows` PyWinRT 4.x extra (`winrt.windows.data.xml.dom`, `winrt.windows.ui.notifications`), and swallow display failures. The "update installed" toast must be fired by the *relaunched* app from the `just_installed` state marker, because only a running new build proves that the update works; after the swap the helper only reports a build that cannot be started. It is shown only when the recorded version is the running one, so a restored older build stays silent. Filing-lifecycle messages (filed / failed-with-reason / stranded / folder unavailable) live in `scansort.platform.notifications` with word-for-word testable builders under the `ScanSort` title; failure reasons shown in toasts must be whitespace-collapsed, secret-redacted, and truncated (~140 chars).
  - **Click targets:** A click on a notification opens the destination directory, and on failure states a native "View Logs" button opens `scansort.log`. Both use `activationType="protocol"` with a `file:` URI, so that Windows opens the target itself, also from the notification centre and after the process has ended. Non-ASCII characters must stay unencoded in these URIs.
  - **Callbacks:** A callback (`on_click`) works only while the pop-up is on screen and the process is running. The backend keeps recent toasts in a bounded buffer so that their callbacks survive garbage collection.
  - **Stranded scans:** The stranded toast opens the folder in which the file was left, which need not be the drop folder.
  - **Duplicates:** A duplicate shows exactly one toast. It is the same as for a filed document, with a second line that names the earlier file (`Duplicate scan of <name>`).
  - **Explorer commands:** Explorer starts `file` and `ocr-backfill` without a console. Their errors, the summary of `ocr-backfill`, and the configuration errors of every command therefore go through `report_outcome` (`scansort.cli.config`).
    - Files that have already shown their own toasts are not followed by a summary toast.
    - A dry run shows no toast per file, so `file` reports each result there, and `ocr-backfill` always its summary.

### N. Windowed Build Console Attachment (`ScanSort.exe` CLI Visibility)
- The packaged exe is a GUI-subsystem build (`console=False`) whose standard streams are `None` unless they are redirected, so `print()` output is invisible unless attached to a console, and any use of `sys.stdout` or `sys.stderr` as an object must allow for `None`.
- `main_cli` calls `scansort.platform.console.attach_parent_console()` on entry (re-exported as `scansort.__main__._attach_parent_console` for backward compatibility): in a frozen Windows build only, best-effort `AttachConsole(ATTACH_PARENT_PROCESS)` points the missing ones of `sys.stdout`/`sys.stderr` at the launching terminal's console (streams line-buffered and encoded for `GetConsoleOutputCP`, falling back to UTF-8). A stream that is redirected to a file or pipe already exists and must be left alone.
  - Every failure mode (no parent console from double-click/auto-start/detached self-update helper, missing/invalid standard handles, Win32 API errors, missing `msvcrt`) must return silently so tray/background operation never raises or flashes a terminal.
  - Attachment must never run in development (`python -m scansort`) — guard on `sys.frozen` and `sys.platform == "win32"`, and only when stdout is not already a TTY.
- `watch` calls `detach_parent_console()` directly before it starts monitoring, because Windows ends every process of a console whose window is closed. It closes only the streams that were bound to the console. Afterwards these are `None`, so a later error needs the log or a toast (`report_outcome`).
- `sys.stdin` is `None` in the packaged exe: every command that asks a question must check for it first, print a message that names the window or command to use instead, and return 1.

### O. Persistent & Modular Logging Architecture (Diagnostics & Cost Visibility)
- Logging is modularized in `scansort/logging/` (`setup.py`, `audit.py`, `cost.py`, `gemini_logger.py`).
- Every `main_cli` entry (all subcommands, including the detached `--self-update` helper) calls `scansort.logging.configure_file_logging(level=...)` so diagnostics survive operation where no console exists. It attaches a rotating `scansort.log` handler (INFO or DEBUG with `--verbose` / `-v`, 1 MB × 3 backups, UTF-8) in `app_dir` plus a console stderr handler. Repeat calls for the same directory reuse handlers without stacking duplicates. The console handler is attached even when the log file cannot be opened.
- The file handler (`_LogFileHandler`) keeps appending past 1 MB while Windows refuses to rename the log because another process has it or a backup open; no record and no backup is lost. Long-running readers must not hold the file: `scansort logs -f` calls `release_log_file()` and opens the log only for each read.
- `main_cli` writes the redacted traceback of every unexpected exception to `scansort.log` before it re-raises it, except when the reader of the output has closed the pipe (`scansort history | head`); Ctrl+C exits with 130.
- Root-logger level is lowered to INFO (or DEBUG under `--verbose`) so messages pass logger-level filtering. File logging is best-effort and never raises: `mkdir` or log-file open failures return `None` silently and must not abort any command, filing, update, or self-update path.
- **Model Evaluation & Cost Visibility:** ScanSort supports only `gemini-3.5-flash-lite` (default) and `gemini-3.1-flash-lite`. Multimodal Gemini calls keep `system_instruction` strictly static across scans (moving per-scan RAG examples and calibrated thresholds into `contents`) to maximize zero-storage-fee implicit prefix caching, cap uploaded PDF previews to 4 pages / 10 MiB via `scansort.document.preview.prepare_pdf_for_classification` (starting at the first page that is not blank, and preserving the full multi-page archival copy), and bypass Gemini at `$0` cost when `is_pdf_blank` verifies a scanned page is blank. Structured classification events log via `gemini_logger.py` including prompt/candidate/cached/thoughts token counts, execution latency (ms), and estimated USD cost based on published Gemini Flash Lite pricing (`3.1`: $0.25 uncached input / $0.025 cached input / $1.50 output; `3.5`: $0.30 uncached input / $0.030 cached input / $2.50 output per 1M tokens) in `cost.py`. Gemini's natural language `folder_reasoning` and ScanSort's deterministic `routing_rationale` are captured and logged at INFO level (raw API payloads at DEBUG), and recorded in `history.jsonl` for auditability.
  - The history row of a scan carries the model, tokens, and cost of its Gemini call, also when the scan then failed or turned out to be a duplicate.
  - The model is read once per call, so a change in Settings during the request cannot give the wrong name or price. The logged latency covers only `generate_content`.
- **Local Blank Check (`scansort.document.preview`):** A page is blank only if nothing speaks against it. These count as content: annotations other than links and pop-ups; shapes or text drawn in addition to a white picture; pictures that cannot be decoded; and encodings that `pypdf` can silently turn white (16-bit samples, byte-aligned or damaged fax data). Pictures stored inline in the page content always count, because their encoding is not checked, and so does page content that cannot be found or unpacked. Pictures are read as invariant E prescribes.
- Secrets stay covered by invariant A: only pre-redacted text (via `scansort.platform.secrets.redact_secrets_from_text()`) may ever reach the log file — Gemini `folder_reasoning`/`routing_rationale`/raw responses are redacted and newline-collapsed before logging; keyring error text in `set_api_key` is redacted with the submitted key — audit summaries in `history.jsonl` remain truncated to 100 chars, the full redacted reason lives in `scansort.log`.

### P. Version Bumping (Single Source of Truth)
- `scansort/__init__.py::__version__` is the **only place** the version is defined.
- **To bump the version:**
  1. Edit `__version__ = "X.Y.Z"` in `scansort/__init__.py`.
  2. Commit and push the matching git tag:
     ```bash
     git commit -am "chore: bump version to X.Y.Z"
     git tag vX.Y.Z
     git push origin main --tags
     ```
- `pyproject.toml`, the CLI (`--version`), and `scansort.spec` (Windows `ProductVersion`) all derive the version automatically. Never hardcode version strings anywhere else.
- The release workflow runs only for tags of the form `vMAJOR.MINOR.PATCH`, stops when the tag does not equal `v` plus `__version__`, and marks a release as the latest one only when no newer version is published. After a wrong tag: delete the tag, correct it, and push again.
- **Packaging (`scansort.spec`):** Many `scansort` modules are imported by name at run time (`_LAZY_EXPORTS`, `_LAZY_HANDLERS`), which PyInstaller cannot see. `collect_submodules("scansort")` in `hiddenimports` is what makes the packaged app start; never remove it.
- **Smoke test:** The release job starts the packaged program with `--version`, `watch --dry-run --watch-folder README.md`, and `ocr-backfill dist --dry-run`. Keep the `| Out-Host`: without it PowerShell neither waits for a windowed program nor sets `$LASTEXITCODE`.
  - The `watch` start is the only one that loads the watcher, the Gemini client, and the windows. It always ends with 1, because a file cannot be the drop folder, so the step checks its message. It must not be the last start, because GitHub ends the step with the exit code of the last one.

### Q. System Tray, Settings GUI & Hierarchical Taxonomies
- **Shared Business Logic:** CLI commands and UI/tray actions must share identical underlying functions without duplication:
  - Move reversal: `scansort.pipeline.undo.run_undo` is shared between `scansort undo` and tray's "Undo Last Move"; `dry_run_message` gives both the same preview in Dry-Run Mode.
  - Taxonomy discovery: `FolderMapper.refresh()` is shared between `scansort rescan` (through `scansort.classification.taxonomy.run_rescan`) and tray's "Rescan / Refresh Taxonomies", which calls it on the mapper of the running pipeline. Both name a Documents folder that cannot be found instead of reporting 0 folders.
  - Update checks: `scansort.updater.feed.check_for_updates` is shared between `scansort check-update` and tray's "Check for Updates".
  - Filing memory: `MemoryStore.list_examples/remove/forget_folder/clear`, `rebuild_memory`, and `memory_summary` are shared between `scansort memory` and the tray "Filing Memory..." dialog (`scansort.ui.memory`). The dialog forgets one example with `remove(sha256, forget=True)`; only the CLI forgets a whole folder.
  - Explorer launching: `scansort.core.fs.open_in_file_manager` provides cross-platform directory and file opening (`os.startfile` / `xdg-open`).
- **Watcher Pause & Resume:** `DropFolderWatcher` supports thread-safe pausing and resuming. When paused, drop folder filesystem events are ignored, and scans that wait in the queue are taken back; only the scan in progress is finished. When resumed, the watcher triggers an immediate sweep of pre-existing drop-folder files.
- **Tray Menu & Threads:** Use `SystemTrayApp.refresh_menu()` to update the menu from the scan worker or from a window: it rebuilds the menu on a thread of its own, because a rebuild can be slow. Rebuilds are numbered so that a slow older one never replaces a newer menu.
  - **Folder list:** The menu takes its folders from the `FolderMapper` of the running pipeline and keeps no list of its own. That one knows every change made in the app and never keeps an incomplete list. The windows that can change folders rebuild the menu when they close.
  - **Menu lock:** Never list folders or call the pipeline or the watcher while holding `SystemTrayApp._lock`, because a click on Pause or Exit needs it.
  - **State in the menu:** Menu texts that depend on the state (status line, Pause/Resume) are functions, so that an older menu cannot show a wrong state.
  - **Import:** Import pystray with `lazy import`, because on Linux its import already opens the display.
  - **Icon thread:** On Linux the icon runs in a daemon thread, elsewhere with `run_detached()`.
  - **Closed windows:** `_offload` collects garbage on its own thread, because the variables of a closed Tk window must be freed on the thread that created them.
- **Statistics:** `scansort stats` counts each scan once. `UNDONE`, `DISMISSED`, and `DOCTOR_MERGED` rows appear only in the status list; `REVIEWED` and `OCR_BACKFILLED` rows are not new scans. The same holds for the `FAILED` rows of the OCR backfill (known by their summary) and for `DUPLICATE` rows with a `document_type`, which come from review; the pipeline must therefore not write this key into its own `DUPLICATE` rows. The success rate is the share of scans that were filed outside the review folder. Estimates stored by releases 0.3.0 to 2.0.0 used a rate that was too low; `is_retired_estimate()` recognises them and they are recalculated.
- **JSON output:** With `--json` a command prints only JSON on stdout, also when there is no data; questions and progress messages go to stderr. The exceptions are `scansort config --set`, `--get`, and `--path`, which always answer in plain text.
- **Unified Settings Modal Dialog:** `SettingsDialog` (`scansort.ui.settings`) manages directory paths, the fallback folder, model selection, autorun registration, Dry-Run Mode, OCR/menu toggles, the RAG filing-memory toggle (`rag_memory_enabled`), and Gemini API keys as a singleton modal window:
  - API keys are securely saved via `set_api_key` in Windows Credential Manager / DPAPI keyring (never written to `config.json`, conforming to Invariant A).
  - Validations reject self-containment, path traversal, or empty required directories.
  - Active settings hot-reload into running `DropFolderWatcher` and `ScanSortPipeline` instances and an open Review window via `on_applied` callback without requiring application restart. The watcher comes first: it takes back the waiting scans of the old drop folder before the pipeline has the new settings. The pipeline is updated once per save, because each update lists all folders.
  - The tray passes its `ScanSortPipeline` to the dialog, which hands it on to the Drop Zone it opens, so that saved settings also reach a batch that is already running.
- **Window Rules (`scansort.ui.singleton_window`):** Every window started without a master has its own `tk.Tk()` root. The tray opens each window on a thread of its own, so several can be open at once.
  - **Variables:** Create every `StringVar`/`BooleanVar` with `master=self`; without it the variable belongs to the window that was opened first, and the form silently shows and files other values.
  - **Registry lock:** Never make a Tk call on an open window while holding the lock of a window registry: Tk answers on the window's thread, which needs the same lock to close. Read the instance under the lock and call `bring_to_front()` after releasing it.
  - **Failed constructor:** A constructor that fails must destroy the window and its hidden root (`_tear_down()` where the opener already holds the lock); a leftover root stays tkinter's default root and breaks all other windows.
  - **Unexpected errors:** The root of every window uses `report_callback_error`, which logs the traceback of a failed button command and shows a toast.
  - **One batch:** Only one Drop Zone batch runs at a time, also after its window was closed and opened again. The batch thread never calls or references the window: such a call never returns when the window closes first, and the batch lock would stay held. The window looks at `_BATCH_LOCK` at intervals on its own thread and stops that in `destroy()`.
  - **Questions in a constructor:** A constructor must not open a message box, because the window is registered only afterwards and a second click would open another one. Use `self.after(0, ...)`, as Settings does for the Taxonomy Doctor.
- **Hierarchical Taxonomy Representation:** Taxonomies are structured as trees (`build_taxonomy_tree`) across:
  - Gemini prompt formatting (`format_taxonomy_for_prompt` with indented paths and hints).
  - CLI rendering (`render_taxonomy_tree` ASCII trees).
  - Nested System Tray submenus (`Browse Destination Folders >`).
  - Interactive `ttk.Treeview` directory picker in Settings.

### R. Interactive Review & Self-Learning Feedback Loop
- **Review Queue Discovery:** `get_review_queue()` in `scansort.pipeline.review` scans the designated fallback directory (`Documents/_Review_Needed/`), excluding the `Duplicates/` folder, and cross-references audit history in `history.jsonl` to attach Gemini's suggested folder, document summary, classification type, and routing rationale to each `ReviewItem`.
  - **Folder:** It is resolved with `resolve_destination_dir()` like in the dispatcher, so a fallback folder of `.` means `_Review_Needed/`.
  - **Matching:** A history row belongs to a file when its destination path matches, else when the folder below the documents root and the file name match (never by the bare name). An `UNDONE` row belongs to the file at its `restored_path`. Only the row of the very path supplies the digest.
  - **Suggestion and title:** A suggestion follows the merges recorded in `merged_from` and is dropped when it means the review folder. The offered title leaves out the counter that a name collision added.
- **Atomic Manual Filing & Metadata Synchronization:** `file_reviewed_item()` files documents atomically to user-specified destinations adhering strictly to Invariant G (`target_dir.is_relative_to(docs_root)`). It computes the SHA-256 from the original bytes before the in-place metadata rewrite, re-verifies it against `history.jsonl` under `operations.lock`, and asks the user to confirm on a hit (declining routes to `Duplicates/` with `DUPLICATE` status). The duplicate re-check passes `ignore_path=item.file_path` so a pipeline-routed item is never mistaken for a duplicate of its own `SUCCESS` routing record. It updates PDF XMP metadata with the chosen title and folder keywords prior to moving, resolves filename collisions (`YYMMDD_<Description>_<N>.pdf`), writes a `REVIEWED` status entry to both `history.jsonl` and `history.csv`, and executes within the interprocess `operations.lock`.
  - **Target folder:** A typed name that means an existing folder is replaced by the name on disk (invariant G), and a new subfolder goes into the existing parent, so no look-alike folder is created. The target is refused with a `ValueError` when it is the review folder, or when it does not resolve to the typed folder (`.`, a linked folder); the dispatcher's silent redirect to `_Review_Needed/` must not be reported as a filing. The folder is created only by the move itself. A folder missing from `folder_map.json` is announced to the running classifier by refreshing that file, unless the folder scan never lists it (`folder_is_discoverable`).
  - **Date:** A typed date must be a real date in a year-first form (`YYMMDD`, `YYYYMMDD`, `YYYY-MM-DD`, `YYYY/MM/DD`); every other form is refused. Digits are always read year first, so `010926` means 26 September 2001.
  - **Listed document:** Before the file is touched, `_check_still_listed` compares its size and modification time with the listed document.
  - **Links:** Of a symbolic link in the review folder the document is copied, and only the link is removed.
  - **Side effects:** A status notice (`_is_boilerplate_summary`) never replaces the PDF's own Subject. After the move, a hint that cannot be saved or an original image that cannot be deleted is only logged.
- **Dismissal Containment:** `dismiss_review_item()` refuses (raises `ValueError`) to unlink an item whose resolved path escapes a supplied `docs_root`, and review-queue discovery skips symlinked candidates outside the managed root. It also refuses (`FileNotFoundError`) a file that is no longer the listed document. A file that is already gone was not deleted by ScanSort, so no `DISMISSED` row is written, `False` is returned, and the terminal says so.
- **Self-Learning Hints Ingestion:** When filing reviewed items with an optional keyword hint, `add_folder_hint()` saves aliases into `folder_hints.json` with BOM protection (`utf-8-sig`) and dictionary sorting, closing the self-learning feedback loop so Gemini automatically classifies future scans to that destination.
  - It raises `OSError` and leaves the file unchanged when the stored file is damaged. It changes only the entry of its folder: all others are the user's own text and are written back as they are.
  - There is one entry per folder, however its name was typed (`folder_key`); a file with several entries for one folder is joined when the prompt is built.
  - At the terminal question Enter, `y`, and `yes` accept the proposal, `n` and `no` save nothing, and any other text is the hint.
  - In the dialog the proposal follows the description. A box that the user has unticked stays unticked for that document.
- **Unified Dual Presentation:** Both GUI (`ReviewDialog` in `scansort.ui.review`) and CLI (`scansort review` in `scansort.cli.review`) share the identical underlying pipeline engine (`scansort.pipeline.review`). GUI review dialog provides visual side-by-side diagnosis, date/description editing, folder auto-completion, keyword hint creation, and direct file launching via `open_in_file_manager`. The CLI reports a duplicate-diverted filing distinctly ("Duplicate moved to the Duplicates folder") rather than claiming success to the chosen folder. The system tray dynamically reflects unreviewed counts (`Review Needed (N)...`).
  - **Reload:** Opening the dialog while it is open, or saving in Settings, reloads its list with the current settings. The form is kept only while the very same document (path, size, and modification time) is listed, and typed values are kept per document while another one is shown. Settings can also be saved while a question of the dialog is open, so check Dry-Run Mode again after the question.
  - **Double click:** 'File Document' stays disabled for 500 ms after a filing, because the second click of a double click would file the next document unseen.
  - **Unreachable folder:** Both presentations tell an unreachable Documents folder apart from an empty queue (`scansort review` then exits with 1).

### S. Python 3.14 Exception Handling Standard (PEP 758 & Ruff Formatter)
- **Python 3.14 & PEP 758 Standard:** Python 3.14 officially introduced PEP 758 ("Allow unparenthesized except and except* blocks"), which allows omitting parentheses when catching multiple exceptions without an alias (`except TypeError, ValueError:`). When binding an alias (`as`), parentheses remain mandatory (`except (TypeError, ValueError) as exc:`).
- **Ruff Formatter Canonicalization:** Because `requires-python = ">=3.15"`, the repository's formatter (`ruff format`) automatically canonicalizes unaliased exceptions to `except A, B:` without parentheses. CI strictly enforces `ruff format --check .`.
- **Reviewer Instruction (Zero False Positives):** Code review agents and contributors **MUST NOT** flag unparenthesized `except A, B:` as a `SyntaxError` or Python 2 relic. It is the official Python 3.14+ standard and canonicalized by `ruff format`.

### T. Digital Document Filing & Shell Context Menu Integration
- **Direct CLI Filing (`scansort file`):** Files arbitrary digital documents (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.tiff`, `.tif`) directly through the classification pipeline (`handle_file` in `scansort.cli.file_cmd`) without requiring them to be dropped into the physical scanner watch folder.
  - Supports filing multiple files in a single invocation. An error with one file is reported and the others are still filed; the exit code is then 1.
  - Defaults to moving files (clearing `Downloads` like physical scanner workflows), but supports `--copy` (`-c`) to preserve source files.
  - A symbolic link is filed like `mv` would do it: the document it points to stays, a copy is filed, and only the link is removed (`remove_link`). The Drop Zone and the tray file dialog do the same.
  - Supports `--dry-run` to classify and preview destination paths without moving or copying files.
  - Rejects non-existent paths, directories, and unsupported extensions with clear diagnostics.
- **Pipeline Source Preservation (`preserve_source`):** The pipeline coordinator (`ScanSortPipeline.process_file`) supports `preserve_source: bool = False`. When True, documents are copied (content and modification time, not a write protection) rather than moved, ensuring digital downloads remain intact at their original location while still applying metadata, auto-rotation, and filing safely to destination or `_Review_Needed/`.
- **Per-User Shell Context Menu (`scansort.platform.context_menu`):** Registers "File with ScanSort" under `HKCU\Software\Classes\SystemFileAssociations\<ext>\shell\ScanSort` on Windows.
  - Operates strictly in user-space (`HKEY_CURRENT_USER`), eliminating UAC elevation requirements and preventing conflicts with default application associations or ProgIDs.
  - Invokes the active executable: `"<exe>" file "%1"`, or `"<python>" -P -m scansort file "%1"` in a source install. `-P` is required: Explorer starts the command in the folder of the document, and without it Python would import modules from there.
  - Cleans up registry keys on uninstallation or disabling without leaving orphaned entries.
  - Provides cross-platform Linux Nautilus script integration (`~/.local/share/nautilus/scripts/File with ScanSort`), which starts the same installation, quotes the program path for the shell (`shell_script=True`), and puts `--` before the file name.
  - Toggleable via CLI (`scansort config --context-menu {enable,disable}`) and Settings UI checkbox.
- **Login & Right-Click Entries (`scansort.platform.autorun`):**
  - `watch` calls `renew_integrations()` at every start of the packaged Windows build: enabled login and right-click entries are pointed at the running `ScanSort.exe` after its folder was moved; disabled ones stay disabled.
  - Auto-start counts as disabled when it was switched off in Task Manager (`StartupApproved\Run`) or by the Linux desktop (`Hidden=true`, or `X-GNOME-Autostart-enabled=false` from GNOME and Cinnamon). A Windows source install registers `pythonw.exe`, which opens no console window.
- **Desktop Quick-Filer & Drop Zone:**
  - `DropZoneWindow` (`scansort.ui.drop_zone`) provides a lightweight window for pasting file paths from the clipboard (one per line) or browsing via file dialog, with toggles for source preservation and "Always on top". Dragging files onto it is not supported.
  - The system tray menu exposes both "File Document(s)..." (direct file dialog picker) and "Drop Zone..." for rapid ad-hoc digital document filing.
  - The Drop Zone, the tray picker, and `scansort file` name documents that went to review, were set aside as duplicates, or were only simulated separately (`filing_outcome`). If the folder cannot be reached any more, the document counts as filed and the batch goes on. All three refuse to start without an API key.

### U. Searchable OCR Text Layers & Archive Backfill
- **Engine (`scansort.document.ocr`):** OCR uses Tesseract via `pytesseract` + `pypdf`; there is **no** `ocrmypdf` dependency. The largest picture that the page itself draws is OCR'd with `pytesseract.image_to_data` (pages can share one `/Resources`, so never pick from all listed pictures), turned the way the page shows it (`/Rotate` plus the turn in the matrix that draws it) and with a time limit of `OCR_PAGE_TIMEOUT_S` per page. Pictures are read as invariant E prescribes. A page is skipped with a warning when its other pictures, including unreadable ones, add up to more than half the pixels of the chosen one (strips, layers); a mask that is larger than its picture counts instead of it. `pytesseract` is mocked in tests — never invoke the real binary in the suite.
- **Text layer:** A Flate-compressed invisible text layer (render mode `3 Tr`, deduplicated `Tf` font operators, `cp1252` text) with a `Helvetica` Type1 font resource in `/WinAnsiEncoding` (`/ScanSortOcr`) is put **in front of** the page content, where the coordinate system is still unchanged, and mapped through the matrix with which the page draws the picture.
  - Always write a **new** `/Contents` array, because pages can share one.
  - Dereference `/Contents` only to detect an `ArrayObject`; a lone existing indirect stream must be added **by reference**, never as a dereferenced stream (a direct stream in the array serializes inline and fails to re-parse: `DecodedStreamObject` has no `indirect_reference`).
- **Bundled binary resolution:** `resolve_tesseract_cmd()` prefers the bundled `tesseract/tesseract(.exe)` in a frozen build (in `sys._MEIPASS`, the `_internal` folder, then beside the exe), then searches the absolute folders of `PATH` only (a bare `shutil.which("tesseract")` would start a `tesseract.exe` from the current folder on Windows). The release workflow installs Tesseract via Chocolatey (`TESSERACT_DIR` env) and `scansort.spec` bundles `tesseract.exe`, its DLLs, and `eng`/`osd` traineddata under `tesseract/` (passed to `COLLECT` as `DATA` entries, so that PyInstaller neither collects the DLLs a second time at the top level, where they would replace Python's own DLLs, nor compresses them with UPX); `has_ocr_support()` gates all OCR calls.
  - **Language data:** `TESSDATA_PREFIX` is dropped for the bundled engine when that folder holds none of the requested languages. `installed_ocr_languages()` names the requested languages that the engine really has.
  - **Version check:** On Windows ScanSort runs `--version` itself without a window, directly before the first page is read, and fills the version cache of `pytesseract`.
- **Metadata preservation (invariants E/F):** `PdfWriter.append` does **not** carry DocInfo, XMP, or most catalog entries — `ocr_pdf_inplace` must explicitly re-attach `reader.metadata` and `reader.xmp_metadata` and call `copy_catalog_entries` (attachments, layers, page labels, language) after cloning. When a broken annotation makes `append` fail, the whole document is cloned instead. PDFs must be read into `io.BytesIO` before parsing and written via `atomic_write`. `needs_ocr` is **per-page** (`any` page below `MIN_OCR_CHARS_PER_PAGE`), so a mixed native+scanned PDF is never skipped; an already-searchable PDF is returned **byte-stable** with no rewrite, and pages are skipped individually. A text-less page with no extractable image (e.g. a genuinely blank page) is logged and skipped rather than aborting the document; only when no page receives a text layer is the file left byte-stable with `confidence=None`.
  - **Finished pages:** A page that already carries a `/ScanSortOcr` layer counts as finished, even with fewer than `MIN_OCR_CHARS_PER_PAGE` characters, so repeated runs never stack layers.
- **Forward path ordering:** in `ScanSortPipeline.process_file`, when `ocr_enabled` and Tesseract is available, OCR runs on the isolated staging PDF **before** Gemini classification and `process_pdf_metadata_and_rotation()` (metadata must run last or OCR output clobbers the XMP packet). An `OcrError` routes the original to `_Review_Needed/` with a `FAILED` record (invariant I). If Gemini reports an `orientation_correction`, the first pass saw a turned page and read wrong text or none: OCR then runs again on the PDF from before the first pass, with `ocr_pdf_inplace(..., turn=<degrees>)`. When `ocr_enabled` is set but Tesseract or the data of all requested languages is missing, log a warning and file anyway. A digitally signed PDF is filed without OCR. Successful runs record `ocr_engine` and `ocr_confidence` in the audit entry.
- **Backfill (`scansort.pipeline.ocr_backfill` → `scansort ocr-backfill`):** Walks explicit PDF targets or the documents root, runs Tesseract into a sibling with the short random name `.xxxxxxxx.tmp` **outside** `operations.lock`, then checks under `operations.lock`, directly before the replace, that the PDF still has the digest, size, and time stamp from before the OCR, and atomically `os.replace`s the temp over the original before appending an `OCR_BACKFILLED` audit record carrying `original_sha256`, `sha256`, `ocr_engine`, `ocr_confidence`, and `ocr_language` (duplicate detection stays intact). Holding the lock only across the hash-recheck/replace/audit keeps the watcher's dispatch lock from being blocked for the duration of a long OCR pass. The `FAILED` row of a routed file is written inside the lock too, and the rewritten PDF keeps its file mode (POSIX).
  - **Skipped entries:** The walk skips the resolved review folder, symlinks, entries whose name starts with `.` or `~`, `$RECYCLE.BIN`, and `System Volume Information`. A file or folder that is named explicitly is still processed, except that a named PDF that waits in the review folder is reported and skipped. Digitally signed PDFs are left unchanged and counted separately.
  - **Errors of one file:** `OcrError` **and** `OSError` are contained and the walk continues. A PDF below the documents root that is damaged, or on which Tesseract fails or runs into its time limit, is moved to `_Review_Needed/`, with a `FAILED` record and notification. The PDF stays where it is, counts as failed, and shows a toast when it needs a password (`OcrPasswordError`), when the cause is an `OSError` (full disk, lock, missing permission), when it lies outside the documents root, or when its size or time stamp has changed since it was read (it was still being saved or filed).
  - **Errors that stop the run:** An unusable engine (`OcrUnavailableError`), missing language data, and a missing documents folder stop the run, because no PDF is to blame.
  - **No words found:** A file where Tesseract finds no words leaves `ocr_pdf_inplace` returning `confidence=None`; the file is left byte-stable with a "No searchable text found" message and **no** `OCR_BACKFILLED` audit (never claim a layer that was not embedded).
  - **Audit folder:** `destination_folder` is the documents-root-relative parent with forward slashes, or `""` for external targets and PDFs sitting directly in the root.
  - **Options:** `--dry-run` lists candidates and planned moves to review without mutation; `--limit N` stops after N PDFs were changed or moved (PDFs that stay as they are do not count); the same handler serves the per-file right-click invocation.
- **PDF right-click verb:** `context_menu.OCR_VERB_NAME = "ScanSortOCR"` ("Make searchable with ScanSort") registers on `.pdf` only, invoking `"<exe>" ocr-backfill "%1"`, with a parallel Linux Nautilus script, a `--ocr-menu` CLI toggle, and Settings UI checkbox. Config additions are `ocr_enabled` (default `False`) and `ocr_language` (default `eng`).

### V. Taxonomy Doctor (Folder Health & Guarded Mutation)
- **Analyzer (`scansort.classification.doctor`):** Offline, read-only folder-health analysis over the discovered taxonomy, `history.jsonl`, and the review queue. Findings are typed (`NEAR_DUPLICATE`, `GHOST_FOLDER`, `OVERBROAD_FOLDER`, `REVIEW_CLUSTER`) and carry a severity plus a guarded `action` (`NONE`, `MERGE_INTO`, `CREATE_FOLDER`, `DELETE_EMPTY`). Analysis is dependency-free (no embeddings/vector store): folder names are compared level by level with the `difflib` ratio and the lowest level decides, and document-summary similarity uses a pure-stdlib token TF-IDF cosine. A history that cannot be read raises `OSError`; it must not make every folder look unused.
  - **Levels and numbers:** Folders with a different number of levels or with different numbers in their names (`Taxes/2025`, `Taxes/2026`) are never similar.
  - **Words:** Names and summaries are split into words of any script (NFKC; letters, combining marks, digits), never with an ASCII pattern.
  - **Speed:** `_FolderName.similarity()` uses the cheap `difflib` upper bounds before `ratio()`; keep that, because the Settings window waits for the analysis.
- **Conservative actions:** Name similarity `>= DOCTOR_NEARDUP_NAME_THRESHOLD` yields a mergeable `MERGE_INTO`; content-profile similarity `>= DOCTOR_NEARDUP_PROFILE_THRESHOLD` (with `DOCTOR_NEARDUP_PROFILE_MIN_DOCS` each) is **advisory only** (`NONE`) so semantically related but distinct folders are never auto-merged. Over-broad detection needs `DOCTOR_OVERBROAD_MIN_DOCS` filings across `DOCTOR_OVERBROAD_TYPES` types with no type over 50%.
  - **Ghost folders:** A folder counts as active when the folder itself **or any descendant** received a `SUCCESS`/`COLLISION_RENAMED`/`REVIEWED` filing or a merged document (`DOCTOR_MERGED`) within `DOCTOR_GHOST_MONTHS`. Never-filed folders are reported separately from quiet ones, and only when the folder itself was created before that period. `DELETE_EMPTY` is offered only for an empty folder.
  - **History:** Undone filings do not count (each `UNDONE` row cancels the next older filing to the same path), and folder names from history are matched to their spelling on disk (`folder_key`).
  - **Merge direction:** A merge keeps the folder with more filings; ties go to the folder with more entries on disk, then the shallower path, then the name that sorts first.
- **Never auto-create:** `run_doctor` only reports; `apply_doctor_action` is the **single** mutation path, invoked explicitly by the user. There is no CLI apply flag — the Settings `Approve` button is the only apply path. Cluster proposals reuse Gemini's gated `suggested_folder` (falling back to summary clustering for items without a usable suggestion) and respect `relative_folder_is_safe`.
  - **Exclusions:** Never proposed are the review folder under either of its names (`_Review_Needed` and the configured fallback folder) with everything below it, a folder already in the taxonomy, a name that differs from one of these folders only in letter case or word separator, and a folder that the taxonomy scan would not list (`folder_is_discoverable`). Blank pages and ScanSort's own status texts belong to no theme.
  - **Existing parents:** An approved `CREATE_FOLDER` goes through `find_existing_folder` (invariant G), so that a new subfolder never gets a second parent that looks the same.
  - **Hints:** Approving a `CREATE_FOLDER` also persists its cluster keywords via `add_folder_hint()` (self-learning, invariant R); when they cannot be saved, the folder stays and the message says so.
- **Containment & locking:** `_validate_taxonomy_folder` validates the **raw** path (rejecting leading slashes, drive prefixes, `..`, NUL) and requires the resolved target to be strictly under `docs_root`; unlike the dispatcher it **raises** rather than silently redirecting to `_Review_Needed`, and `CREATE_FOLDER` additionally refuses any target inside the configured fallback folder. Every `CREATE_FOLDER`/`MERGE_INTO`/`DELETE_EMPTY` holds `operations.lock`. Merges move files with `move_into` (invariant F), refuse subdirectories, broken symlinks, and other non-file entries, `rmdir` the source only when emptied (deleting only empty folders, never non-empty), and append a per-file `DOCTOR_MERGED` audit record (JSONL + CSV `Status` column; no CSV schema change). The per-file audit is written immediately after each successful move, so a later move failure never drops the record of a file already relocated.
  - **Hints and examples:** The keyword hints and learned examples of the merged folder follow it to the target (`move_folder_hints()` and `MemoryStore.move_folder()`, one transaction because the operations lock is held; best effort, never a reason for a failed merge). An `OSError` during a merge says how many files were already moved.
  - **Trace:** Every `DOCTOR_MERGED` row names the removed folder in `merged_from` (JSONL only); merging an empty folder writes one such row without a file name. Settings rescans the taxonomy after an approved action, so the running classifier knows the change at once.
- **CLI/UI:** `scansort rescan --doctor [--json]` prints grouped findings (JSON emits `DoctorReport.as_dict()`). A missing documents folder is an error in both places (CLI: message on stderr and exit code 1; Settings: message box), never an empty and therefore healthy report; the CLI treats a folder that it cannot list in the same way. The Settings dialog (opened by the "Taxonomy Doctor..." tray item or the normal "Settings..." item) shows findings in a `ttk.Treeview` with `Approve`/`Dismiss` actions and a "Run Taxonomy Doctor" button. The tray item opens Settings with the analysis auto-run (marshalled onto the dialog's Tk thread when an instance is already open); dismissals persist for the session, and analysis/approval are pinned to the documents root that was analyzed.

### W. RAG Memory (Self-Improving Classifier via Local Retrieval)
- **Local-only retrieval (`scansort.classification.memory`):** Past `SUCCESS` / `COLLISION_RENAMED` / `REVIEWED` filings are embedded with deterministic stdlib hashed lexical vectors (word tokens + char n-grams, `blake2b` bucketing, L2-normalized) into `app_dir/vectors/memory.sqlite3` (stdlib `sqlite3`, WAL + busy timeout). No document bytes, summaries, or API keys ever leave the machine for the retrieval step — no new cloud dependency, no model download, no PyInstaller change.
  - Tokens are words of every script (plus character pairs for Chinese and Japanese), taken from NFC text. Raise `_VECTOR_VERSION` with every change of the vectors; stored rows are then embedded again on the next access. The new vectors are computed before the write transaction starts, so that an undo in another process does not run into its time limit.
  - Scans parked in the review folder are never learned (`MemoryStore(db_path, review_folder)`).
- **Prompt bounds:** At most `MAX_MEMORY_EXAMPLES` (3) neighbours are injected as `Past similar:` few-shot lines with summaries truncated to `MEMORY_EXAMPLE_SUMMARY_CHARS` (80) and whitespace-collapsed; neighbours scoring below `MEMORY_MIN_SIMILARITY` are dropped. Retrieved folders are filtered against the live taxonomy (compared with `folder_key`) before injection — stale (renamed/deleted) folders must never reach the prompt; routing-time validation alone is not sufficient. Both the example folder and the calibrated-threshold folder names are whitespace-collapsed before interpolation so a newline-bearing folder name can never forge additional prompt lines.
- **Query source:** The retrieval query is embedded PDF text (via `io.BytesIO`, invariant F) plus the original filename — never the UUID staging name. When the staged PDF is image-only, a throwaway-copy OCR skim of the first two pages without text (`ocr_pdf_inplace(..., max_pages=2)` to a sibling temp file, deleted in `finally`) supplies query text; when Tesseract is absent the query degrades to filename-only and retrieval to no examples. Indexing always uses the vision-derived Gemini `summary` from history, never raw PDF text. The coordinator passes `allow_ocr_skim=not ocr_enabled` so an OCR-enabled scan never runs a second full Tesseract pass for the query.
- **Negative signal & calibration:** `undo` deletes the mis-filed vector (`remove(sha256)`), also while memory is switched off, so that it is not used again later; `REVIEWED` filings re-index under the corrected folder. `compute_folder_thresholds` penalizes `UNDONE.destination_folder` (not for an undone `REVIEWED` filing, whose folder the user chose; path and digest identify it) and `REVIEWED.suggested_folder` (never the corrected destination; legacy rows without a suggestion are ignored, never counted). Thresholds only rise (`MIN_CONFIDENCE_THRESHOLD + CALIBRATION_STEP` per correction, capped at `MAX_CONFIDENCE_THRESHOLD`) and are **enforced** in `_parse_and_route_response` after taxonomy canonicalization — prompt text alone is advisory. Non-finite (`NaN`/`inf`) thresholds are ignored so the enforced bar can never fail open. Threshold derivation is memoized on `(history size, mtime_ns, review folder)` (`compute_folder_thresholds_cached`) so the hot scan path does not re-parse an unchanged `history.jsonl`. The one-time backfill is latest-status-wins: a later `UNDONE` row suppresses the earlier `SUCCESS`/`COLLISION_RENAMED`/`REVIEWED` row for the same `sha256`, so an undone mis-filing is never resurrected by a re-backfill. `REVIEWED` audit records persist `suggested_folder` when present (JSONL only; no CSV schema change).
- **Propose-only hints:** Review filing must never auto-write derived keywords (`derive` → junk like `["failed","processing",...]` from boilerplate summaries). `propose_hint_keywords()` only suggests; the existing human-gated CLI/GUI hint prompts remain the sole write path via `add_folder_hint()` (sorted + `utf-8-sig`, invariant L). When a generic filename yields no summary-derived proposal, the CLI clears the default so a bare Enter persists nothing; `_build_row` refuses the same boilerplate summaries (failed processing, duplicates, failed OCR backfills, blank scans) so they can never be indexed as retrieval examples. Every notice that ScanSort writes into `summary` itself must be listed in `_GENERIC_SUMMARY_PREFIXES`, otherwise it is learned as an example and stamped into the PDF Subject. Only `OCR_BACKFILLED` and `DOCTOR_MERGED` rows need no entry: they are never learned and never describe a document in the review folder.
- **Concurrency & failure semantics:** All memory operations are best-effort and must never break filing, undo, or review (log-and-continue). SQLite opens with WAL + 5 s busy timeout; write paths (`index_record`/`remove`/`forget_folder`/`move_folder`) use the shorter `MEMORY_WRITE_TIMEOUT_S` so a busy database cannot hold the dispatch lock for 5 s. A transient `sqlite3.OperationalError` from schema init fails open and **never** deletes the store; only genuine corruption (a `DatabaseError` that is not an `OperationalError`) triggers `_remove_db_files()`. `search` scores at most the most-recent `MEMORY_SEARCH_CANDIDATE_LIMIT` rows (`ORDER BY rowid DESC LIMIT`). Per-file indexing/removal runs inside the existing dispatch/undo/review critical sections. Read paths never create the database. `rag_memory_enabled: bool = True` (CLI: `scansort config --rag-memory enable/disable`; Settings dialog checkbox) gates every memory path except the removal by `undo` (retrieve, index, backfill trigger, skim): disabled means no new `vectors/` content and no embedding work. A failed lookup drops the examples but keeps the calibrated thresholds.
  - **History backfill:** The one-time history backfill reads the newest `MEMORY_BACKFILL_LIMIT` filing and undo lines (other lines do not count) under the dedicated `app_dir/index.lock` — never inside `operations.lock`. It needs `limit > 0` and runs while the store has no `backfilled_history_size` marker (`MemoryStore.needs_backfill()`), not when the store is empty: a document may be stored first, and a store that the user has emptied must stay empty. It writes in one `BEGIN IMMEDIATE` transaction and first folds in lines appended since the read; this works because filing, undo, and review append to the history **before** they touch the store. The backfill is skipped under `dry_run` (a read-only preview must not create `vectors/memory.sqlite3` or `index.lock`); examples that are already stored are still retrieved.
  - **Damaged store:** `count()` runs `PRAGMA quick_check(1)` and drops a damaged store so that the next scan learns it again.
- **Usability & visibility (UX layer):** Public control API is `MemoryStore.list_examples/remove/forget_folder/clear` plus module functions `rebuild_memory` and `memory_summary`; every read helper returns empty/zeroed on a missing DB and never creates `vectors/`. All surfaces share these helpers (invariant Q): the `scansort stats` memory section, `scansort memory --list/--forget-folder/--clear/--rebuild`, the Settings "Filing Memory" group (count and Clear), the tray status `Memory: N/off`, and the "Filing Memory..." dialog.
  - **Forget:** `forget_folder`, and `remove(sha256, forget=True)` from the window, write the backfill marker, so that forgotten examples do not come back with the next scan. ScanSort reads the history again only after Clear or Rebuild, or after a damaged store was dropped.
  - **Clear:** Clearing deletes the index, but the next scan learns the history again. The confirm text and the CLI help must say so; the true opt-out is the toggle.
  - **Rebuild:** `rebuild_memory` holds only `index.lock`, replaces all examples in one transaction, and keeps the old ones on any failure or when the history holds no filing; only a store file that is itself damaged is cleared first. The CLI and the dialog refuse a rebuild while memory is turned off.
  - **Errors:** The surfaces degrade silently on failure, except for actions that the user started: `scansort memory --list`, forget, clear, and rebuild pass `raise_errors=True` and show the error.
  - **CLI wiring:** `scansort memory` is wired through `cli/parser.py` (subparser + mutually-exclusive action group), `cli/args.py` (typed fields), `cli/root.py` (dispatch), `cli/completion.py` (bash/zsh/fish/powershell templates), and parser-driven help.

---

## 4. Development Toolchain & Commands

ScanSort is built with modern Python 3.15+ and managed with Astral's `uv` toolchain.

### Common Commands
```bash
# Sync virtual environment & dependencies (the dev group includes PyInstaller)
uv sync --all-extras

# Run complete test suite (automatically enforces >=95% coverage)
uv run pytest

# Run tests in quiet mode
uv run pytest -q

# Run Ruff linter
uv run ruff check .

# Auto-fix Ruff lint errors
uv run ruff check --fix .

# Check code formatting
uv run ruff format --check .

# Format code
uv run ruff format .

# Build standalone Windows executable via PyInstaller
uv run pyinstaller scansort.spec
```

---

## 5. Testing & Code Quality Standards

1. **Mandatory Test-Driven Development (TDD):**
   - **Step 1 (Red):** Before implementing any bug fix, enhancement, or new feature, write automated unit tests that reproduce the defect or specify the intended behavior. Run `uv run pytest` and verify that the tests fail for the expected reason.
   - **Step 2 (Green):** Write the minimal clean production code necessary to satisfy the test requirements.
   - **Step 3 (Refactor):** Refactor for code quality, clarity, and architectural adherence while keeping tests 100% passing.
2. **Zero Test "Slop" Policy:**
   - Tests must have a concrete, functional purpose. Every test must validate real business logic, error propagation, safety invariants, or edge conditions.
   - **No Coverage Hacks / Dummy Tests:** Do not write tests whose only goal is to artificially satisfy coverage lines (e.g., executing code without asserting results, asserting trivial tautologies like `assert True`, or mocking away all actual behavior).
   - **Meaningful Assertions:** Always assert specific return values, raised exception types and messages, file mutations, and filesystem side-effects.
3. **Coverage Threshold:** Every file in `scansort/` must maintain at least **95% line coverage**. Total repository coverage must not fall below **95%**. This is strictly enforced in `pyproject.toml` via:
   ```toml
   [tool.pytest.ini_options]
   addopts = "--cov=scansort --cov-report=term-missing --cov-fail-under=95"
   ```
4. **Mocking Standards:**
   - Never make live network requests to Google Gemini in unit tests. Mock `google.genai.Client` and `types.GenerateContentConfig`.
   - Never write to real OS credential managers during test execution. Mock `keyring.get_password`, `keyring.set_password`, and `keyring.delete_password`.
   - Never make live requests to the GitHub Releases API in unit tests. Inject a fake `opener` (a callable accepting `(Request, timeout)` and returning a context-managed byte stream) into `fetch_latest_release` / `download_release`.
   - Simulate the optional `winrt` notification modules by injecting fake modules via `patch.dict("sys.modules", {"winrt": ..., "winrt.windows.data.xml.dom": ..., "winrt.windows.ui.notifications": ...})`; never construct the real WinRT backend in tests.
   - Windows-native branches (`sys.platform == "win32"`) must be exercised with `monkeypatch.setattr("sys.platform", "win32")` plus fakes injected for `msvcrt`/`ctypes`, mirroring the existing `winreg` seam pattern, so coverage is identical on Linux and Windows runners.
   - UI tests must run fully unattended: `tests/ui/conftest.py` autouse-patches `tkinter.messagebox` and `tkinter.filedialog` so a real modal can never block the run waiting for a human click. Individual tests may still override a specific function to assert behaviour.
   - Use `tmp_path` fixtures for all filesystem tests. As a safety net, `tests/conftest.py` gives every test a temporary home and app data folder, an empty credential vault, a fake registry, and no `GEMINI_API_KEY`.
5. **Style & Linting:** Code must adhere to strict Ruff rules (`E`, `F`, `I`, `B`, `SIM`, `DTZ`, `BLE`). Do not use bare `except Exception:` unless re-raising or wrapping specific expected I/O and network exceptions.

---

## 6. CI/CD Build Pipeline & Pre-Push Verification Protocol

GitHub Actions runs the `.github/workflows/ci.yml` pipeline on a `windows-latest` runner for every pull request and push to `main`. To ensure the build **NEVER goes red**, agents and contributors must execute and verify the exact 3 gates that CI checks before pushing:

### The 3 Mandatory CI Gates (Run before every push):
```bash
# Gate 1: Lint check (Must exit 0 with 0 errors)
uv run ruff check .

# Gate 2: Code formatting check (Must exit 0 with 0 unformatted files)
# IMPORTANT: Always run `uv run ruff format .` before pushing!
uv run ruff format --check .

# Gate 3: Test suite & Coverage check (Must exit 0, 100% tests passing, >=95% coverage)
uv run pytest
```

### Why Builds Fail & How to Prevent It:
1. **Unformatted Code (`ruff format --check` failure):**
   - *Cause:* Code or tests were written/edited without running `uv run ruff format .`.
   - *Fix:* Always run `uv run ruff format .` before staging files with `git add`.
2. **Coverage Drop below 95% (`--cov-fail-under=95` failure):**
   - *Cause:* New branches, conditions, or exception blocks were introduced without corresponding test coverage.
   - *Fix:* Add unit tests for both happy and error paths so coverage stays $\ge 95\%$.
3. **OS-Specific Assumptions (Windows Runner):**
   - *Cause:* Paths hardcoded as strings instead of `pathlib.Path`, or platform-specific modules invoked without `sys.platform == "win32"` checks.
   - *Fix:* Use `pathlib.Path` objects everywhere and mock platform-specific APIs (`winreg`, `msvcrt`) properly.
