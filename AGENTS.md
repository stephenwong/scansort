# AGENTS.md — Agent & Contributor Guide for ScanSort

This document defines repository instructions, architectural invariants, coding conventions, and operational workflows for autonomous AI coding agents and human contributors working on **ScanSort**.

---

## 1. Project Overview & Philosophy

**ScanSort** is a zero-touch, privacy-conscious desktop document organizer for Windows (with cross-platform support). It monitors a physical scanner drop folder, waits for scan completion, discovers pre-existing `Documents` taxonomies, classifies documents via Google Gemini, rights page orientation, embeds XMP metadata for Windows Search, and dispatches files atomically to the deepest matching subfolder.

### Core Tenets
1. **Zero-Leak Security:** API keys are encrypted at the OS level (Windows Credential Manager / DPAPI via `keyring`). Keys must **NEVER** be written to `config.json`, committed to Git, or exposed in plaintext in logs or exception traces.
2. **Non-Destructive Routing:** ScanSort never deletes unmatched files or invents rogue directory paths. Unmatched, ambiguous (<70% confidence), or error states strictly route to `Documents/_Review_Needed/`.
3. **Atomic File Safety:** All file movements must be atomic with automatic collision resolution (`YYMMDD_Desc_1.pdf`) to guarantee zero data loss.
4. **Offline First & Rate Limited:** Sequential queue-based processing prevents scanner write collisions and avoids hitting Google Gemini API rate limits.

---

## 2. Repository Layout & Module Map

```
scansort/
├── .github/workflows/          # CI and Release workflows (Windows runners)
├── working-docs/               # Working documentation & PRD
│   └── PRD.md                  # Comprehensive technical specification & requirements
├── scansort/                   # Core Python package (Python >=3.15)
│   ├── __init__.py             # Version definition
│   ├── __main__.py             # Thin CLI entrypoint shim
│   ├── classification/         # Multimodal Gemini classification & taxonomy mapping
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── client.py           # Multimodal Gemini structured classification client
│   │   ├── doctor.py           # Offline taxonomy-health analyzer & guarded mutation engine
│   │   ├── hints.py            # User keyword aliases loader (folder_hints.json)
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
│   │   ├── fs.py               # Atomic writes, collision resolution, safe path validation, & advisory locks
│   │   └── timeutil.py         # Australia/Sydney wall-clock time helpers
│   ├── document/               # Document conversion, normalization, and PDF manipulation
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── converter.py        # Lossless JPEG/PNG/TIFF to PDF stream wrapping (img2pdf / Pillow)
│   │   ├── metadata.py         # XMP metadata embedding & pikepdf auto-rotation
│   │   ├── ocr.py              # Tesseract + pypdf invisible text-layer engine & bundled-binary resolver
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
│   │   ├── stabilizer.py       # Exclusive file-lock polling and size growth tracker
│   │   ├── undo.py             # Filing move reversal, drop folder restoration, & audit update
│   │   ├── watcher.py          # Rust-powered watchfiles monitor with debouncing
│   │   └── worker.py           # Sequential queue worker with shutdown draining
│   ├── platform/               # Platform and OS integrations (Windows Registry, toasts, credentials, locks, console)
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── _commands.py        # Shared quoted executable-invocation formatter (frozen/dev)
│   │   ├── _linux.py           # Shared Linux XDG file write/remove helpers
│   │   ├── _winreg_seam.py     # Shared lazy-import seam for the winreg test mock
│   │   ├── autorun.py          # Windows Registry (HKCU Run) & Linux autostart manager
│   │   ├── console.py          # Windows GUI-subsystem console attachment (AttachConsole/stdout/stderr)
│   │   ├── context_menu.py     # Windows Explorer (HKCU SystemFileAssociations) & Linux context menu manager
│   │   ├── instance_guard.py   # Non-blocking single-instance lock (fcntl/msvcrt)
│   │   ├── notifications.py    # Reusable filing-lifecycle toast messages (success/failure/stranded)
│   │   ├── secrets.py          # OS credential vault, key masking, & regex log redaction
│   │   └── toasts.py           # Windows native toast notifications (lazy optional 'windows' extra)
│   ├── ui/                     # Desktop system tray and settings user interface
│   │   ├── __init__.py         # Package interface re-exports
│   │   ├── drop_zone.py        # Tkinter quick-filing drop zone window
│   │   ├── icon.py             # Procedural high-DPI Pillow icons (active & paused badge states)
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
│   ├── classification/         # Tests for client, doctor, hints, models, and taxonomy
│   ├── cli/                    # Tests for modular CLI subcommands (including file) and parser
│   ├── core/                   # Tests for config, constants, and fs utilities
│   ├── document/               # Tests for converter, metadata, and OCR engines
│   ├── logging/                # Tests for audit, setup, cost, and gemini_logger
│   ├── pipeline/               # Tests for coordinator, dispatcher, hasher, review, ocr_backfill, stabilizer, undo, watcher, worker
│   ├── platform/               # Tests for autorun, console, context_menu, instance_guard, notifications, secrets, toasts
│   ├── ui/                     # Tests for tray application, procedural icon, review/settings/drop-zone dialogs, and singleton window
│   ├── updater/                # Tests for downloader, feed, installer, process, and state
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
- When displaying keys in UI or CLI, always wrap with `scansort.platform.secrets.mask_api_key()` (`AIza••••••••XXXX`).
- When logging exception strings that may touch the API client, wrap with `scansort.platform.secrets.redact_secrets_from_text()`.

### B. Filename & Path Sanitization
- Generated filenames must strictly adhere to `YYMMDD_<Description>.pdf`.
- Document descriptions must be sanitized via `sanitize_description()`:
  - English only (translated if foreign).
  - Format: `Title_Case_With_Underscores`.
  - Strip Windows-illegal characters: `< > : " / \ | ? *` and excessive punctuation.
  - Maximum character cap: 60 characters (whole-word truncation; NFKC-normalized, Unicode format characters removed).
- Dates are validated as real calendar dates; date-stamped fallbacks use **Australia/Sydney** wall-clock time (see `scansort.core.timeutil`, bundled `tzdata` dependency).

### C. File Ingestion & Stability
- Physical scanners write files progressively. **Never** process an incoming file immediately on filesystem notification.
- Always wait for write stabilization via `scansort.pipeline.stabilizer.wait_for_file_stability()` which verifies file size stagnation and non-blocking exclusive file handle availability.
- Advisory lock probes cannot detect plain `write()`-based writers: the pipeline requires a ~1 s size-quiescence window and re-verifies the source (size + mtime) immediately before dispatch; defer rather than file a partial snapshot. Stabilization must fail fast only when the file is confirmed gone (`FileNotFoundError`); transient `stat()` errors (AV/SMB locks) are retried within the timeout window rather than skipping an otherwise-fileable scan.
- The watcher must sweep pre-existing drop-folder files at every cycle start so scans that arrived while the app was off are still filed, and must re-sweep once after watchfiles registers its baseline (the generator's first wake) so a file created in the sweep/registration gap is never stranded. Sweep/event dedup is keyed on `(path, mtime_ns)` in a shared registry so a file still growing after a stabilization timeout is retried by a later sweep, while an unchanged file is not double-enqueued (`resume()` sweeps and cycle sweeps share this registry, and `_enqueue_candidate` re-checks the paused flag under the lock so a batch racing `pause()` cannot slip through).

### D. Duplicate Prevention & Safe Move Reversal
- Compute streaming SHA-256 before invoking Gemini OCR.
- Check against `history.jsonl`. Duplicates must be routed to `Documents/_Review_Needed/Duplicates/` with status `DUPLICATE` without invoking Gemini, saving API quota. A history read failure (`OSError`) must fail **closed**: propagate so the item is routed to `_Review_Needed/` rather than being misread as "not a duplicate". The duplicate check must be re-verified under `operations.lock` immediately before dispatch so a concurrent process filing identical content cannot be raced.
- When reversing moves via `scansort undo`, restored files in the drop folder are prefixed with `_undone_` (e.g., `_undone_YYMMDD_Desc.pdf`). The drop folder watcher strictly ignores files with this prefix to prevent automated re-filing loops. Both `history.jsonl` and `history.csv` are atomically updated with `UNDONE` status.
- Manual review filing (`file_reviewed_item`) must also re-check the SHA-256 against `history.jsonl` under `operations.lock` before moving. On a hit the presentation layer asks the user to confirm; declining routes the item to `_Review_Needed/Duplicates/` with `DUPLICATE` status, and confirming files it normally. The digest is always computed from the original bytes before the in-place metadata rewrite.
- `undo_last_move` may raise `OSError` on a failed physical restore (the CLI reports it); records lacking `original_path` or whose recorded destination is a directory are skipped.

### E. Orientation & Windows Search Indexing
- If Gemini returns non-zero `orientation_correction` (90°, 180°, 270°), rotate pages using `pikepdf` (`page.rotate(angle, relative=True)` so `/Rotate` stays canonical mod 360).
- When a PDF already carries an XMP packet, merge the new `Title`/`Subject`/`Keywords` into that packet (preserving unrelated XMP nodes, with `update_docinfo=False`) instead of returning the stale pre-existing bytes; malformed pre-existing XMP must degrade to a fresh packet rather than aborting processing.
- Embed DocInfo and XMP metadata (`Title`, `Subject`, `Keywords`, `Author`) into every output PDF to enable native Windows Start Menu search indexing: generate an XMP packet on every output and preserve any pre-existing `/Metadata` stream.

### F. In-Place PDF Modification on Windows
- Always buffer PDF bytes into `io.BytesIO` before parsing with `pikepdf`/`pypdf` when replacing files in-place. On Windows, active file handles cause `PermissionError: [WinError 32]` during atomic replacement (`tmp_path.replace(target_path)`).
- Always clean up temporary files in `try...finally` blocks.

### G. Path Traversal & Destination Defenses
- Never trust model-generated `target_folder` values or user-specified `fallback_folder` settings. Reject leading slashes, Windows drive letters (e.g., `C:\`, `D:/`), and `..` traversal segments.
- Verify that destination directories strictly satisfy `target_dir.is_relative_to(docs_root)`.
- Enforce that `watch_folder` and `documents_root` cannot be the same directory **or contain each other** (containment in either direction enables self-filing feedback loops). Paths located under a regular file are rejected.
- Only the exact `_Review_Needed` literal may bypass the taxonomy membership gate — never a `_Review_Needed*` prefix — so model-invented subfolders are never auto-created.
- Semantically invalid `config.json` settings cause fail-fast `ValueError`s naming the offending fields; never silently reset a parseable config to defaults or persist a fallback model.
- Taxonomy discovery must skip symlinks/junctions (escape- or cycle-prone) and, on Windows, hidden-attribute folders; the folder cache is revalidated on a TTL (and on the in-memory fast path) so deleted folders are never advertised/re-created. Cached entries replaced by symlinks/junctions/hidden folders are pruned, and a malformed cache (non-string `documents_root`, non-dict JSON) falls back to a rescan rather than raising.
- Resolved `_Review_Needed` and `_Review_Needed/Duplicates` directories must themselves satisfy `is_relative_to(docs_root)`; a symlinked/junctioned review directory must raise `ValueError` rather than moving files outside the managed root. Review-queue discovery skips candidates whose resolved path escapes `docs_root`, and `dismiss_review_item` refuses (raises `ValueError`) to unlink an item outside the managed root when a `docs_root` is supplied.
- `config.json` load-modify-save spans are serialized under `operations.lock` (CLI `config` mutations and the Settings dialog save) so concurrent writers cannot silently drop each other's field changes. The Settings dialog additionally re-loads the on-disk config inside the lock and overlays only the fields it manages (`_DIALOG_MANAGED_FIELDS`), so a concurrent CLI mutation to any other field is preserved rather than reverted by the dialog's stale snapshot.
- `relative_folder_is_safe` rejects embedded NUL bytes and whitespace-padded `..` segments. Unknown `config.json` keys are logged and ignored (forward-compatible); non-UTF-8 config bytes fall back to defaults.
- The Gemini classification system instruction explicitly instructs recognition of event and trip folders (e.g., conferences, marathons, vacations) and cross-references document dates (billing date, stay check-in/out, travel dates) and locations against event timing to route travel, lodging, and logistics receipts with high confidence ($\ge 0.70$).

### H. Intermediate File Isolation
- Never write intermediate PDFs or temporary conversion files into the monitored drop folder. Always store working files in the application temp directory (`app_dir / "tmp"`).

### I. Worker Fault Tolerance & Rate Limiting
- The background processing worker must never crash on transient API rate limits (429/503) or network disconnects.
- Route failing items to `_Review_Needed/` (fallback folder) with a `FAILED` audit record and diagnostic logging, and keep the queue worker alive. The worker drains the queue on shutdown.
- Staging failures in `process_file` must route to `_Review_Needed/` with a `FAILED` record and notification, like every other failure mode — never a silent `return None`.
- Resolve-then-move critical sections (`dispatch_file`, duplicate routing, `_route_failed_to_review`, `file_reviewed_item`, `undo_last_move`) must hold the cross-process advisory lock (`app_dir/operations.lock`, `scansort.core.fs.interprocess_file_lock`); on a move failure, clean up any partial destination before re-raising.
- Audit CSV headers must be created without truncation (`"x"`/append-when-empty, never `"w"`) while holding an interprocess lock (two writers observing a zero-byte file must not emit duplicate headers), cells are neutralized against spreadsheet-formula prefixes and un-encodable surrogates, and CSV/JSONL writes guard `(OSError, UnicodeError, TypeError, ValueError)` (JSON is serialized with `default=str` so a stray non-JSON value can never abort both sinks).
- **CSV schema migration:** when an existing `history.csv`/mirror CSV carries a header that is a strict prefix of the canonical `CSV_HEADERS` (i.e. new columns were appended in a later release), `AuditLogger._migrate_csv_header` rewrites it under the interprocess lock via `atomic_write`, padding every data row with empty cells so positional readers (e.g. `pandas`) stay aligned. Unrecognized/foreign header shapes are never rewritten, and any read/write failure degrades to a logged error rather than aborting the audit.

### J. Strict Test-Driven Development (TDD) & Zero "Test Slop"
- **Always write tests first:** For any new feature, bug fix, or behavioral change, write failing automated tests before writing production code.
- **Purposeful & Functional Tests:** Every test must have a distinct functional purpose and test a real contract, behavior, edge condition, or failure mode.
- **Zero Test Slop:** Never write shallow, hollow, or meaningless tests purely to inflate coverage metrics (e.g., testing tautologies, over-mocking until no production logic executes, or executing code paths without meaningful assertions). All tests must rigorously validate expected outputs and side-effects.

### K. Mandatory Documentation Synchronization
- **Always Update Context & Documentation:** Whenever modifying, adding, or refactoring features, CLI options, architectural invariants, configuration settings, or error handling, you **MUST** update `README.md` and repository context files (`AGENTS.md`) to reflect the changes before committing. Never leave user documentation or agent context files stale or out of sync with production code.

### L. Windows Text File & BOM Compatibility
- Always use `encoding="utf-8-sig"` when reading user configuration and hint files (`config.json`, `folder_hints.json`) to transparently support files saved with a UTF-8 Byte Order Mark (BOM) by Windows Notepad.

### M. Single-Instance Guard & Self-Update Safety
- The background watcher must hold the non-blocking single-instance lock (`app_dir/instance.lock`, `scansort.platform.instance_guard.instance_guard`) for its entire lifetime; a second `watch` process exits immediately instead of running a duplicate, double-filing watcher. The self-update swap must re-acquire this guard (plus `app_dir/update.lock`) before touching the install directory.
- `scansort.updater` must **never** run an update check, download, or install outside a frozen Windows build with `auto_update` enabled: development runs (Linux or `python -m scansort`) are inert. Do not add API keys, tokens, or other secrets to the update channel or state files.
- Release candidates must satisfy every gate: tag parses as clean `vMAJOR.MINOR.PATCH` (no pre-releases), asset name is exactly `ScanSort-<tag>-windows-x64.zip`, and the version is strictly newer than both the embedded `__version__` and the last applied version recorded in `app_dir/update_state.json` (malformed/missing state must count as "due for a check"). Updates check on every launch by default (`update_check_interval_days: 0`, bounded `0..60`). Users can manually check for updates anytime via `scansort check-update`. Persist check timestamps only after a completed decision/hand-off so failed installs retry on the next launch.
- Downloads must be streamed to `app_dir/tmp` and verified against the declared size and, when GitHub publishes one, the SHA-256 digest. The asset `browser_download_url` must match the expected `https://github.com/<repo>/releases/download/<tag>/` prefix. Archive extraction must reject absolute paths, `..` segments, and Windows drive prefixes (ZipSlip), enforce an aggregate uncompressed-size cap, and require a root `ScanSort.exe` before any swap.
- The auto-update download/stage/hand-off must hold `app_dir/update.lock` (non-blocking, skip-and-retry-later on contention) so its sibling-directory cleanup cannot delete a live `--self-update` helper's directory. A staging directory that cannot be fully cleared must abort the stage (`UpdateError`) rather than overlaying a hybrid install tree.
- **Installer & Process Separation (`scansort.updater.installer`, `scansort.updater.process`):** Installation swapping, directory management, process waiting, and helper execution are encapsulated in the modular `scansort.updater` package. Install swaps are rollback-safe: rename the current install aside, rename the staged tree into place, and only then remove the backup; on any step failure rename the backup back and exit nonzero — the auto-start target must never point at a missing directory. Staging lives in a sibling directory of the install directory (same volume).
- **CWD Safety & Transient Lock Tolerance:** On Windows, holding a directory as CWD prevents rename or deletion. The parent process shifts CWD to `install_dir.parent` before spawning the helper, the helper is spawned with `cwd=install_dir.parent`, and `perform_self_update` ensures its own CWD is outside `install_dir` and `staged_dir`. Directory renames (`_rename_dir_with_retry`) retry with backoff on transient sharing violations (`WinError 32` / `WinError 5`) while antivirus (Windows Defender) and kernel handle teardown finish clearing.
- **Isolated Helper Execution (`helper-*`):** On Windows, actively mapped executables and DLLs lock their directory from rename/deletion (`[WinError 5] Access is denied`). To ensure `staged_dir` can be renamed into `install_dir` without collision, `spawn_update_helper` copies the staged build to an isolated sibling helper directory (`<install_dir>.helper-<version>`) and launches `helper_dir / "ScanSort.exe"` with `--self-update`, leaving `staged_dir` completely unlocked. `cleanup_stale_updates` prunes `*.helper-*` sibling directories alongside `*.stage-*` and `*.old-*`, skipping the active executable's own directory so the running helper avoids self-deletion locks (`[WinError 5] Access is denied`), while `announce_applied_update` cleans leftover helper directories upon relaunch of the newly installed application.
- The helper (spawned from the isolated helper copy, hidden `--self-update` mode) waits for the old PID using a native `OpenProcess`/`WaitForSingleObject` handle — never `os.kill(pid, 0)`, which is not an existence probe on Windows. If `OpenProcess` fails with `ERROR_ACCESS_DENIED` during parent termination, it polls until handle acquisition or `ERROR_INVALID_PARAMETER` (process gone). Detached children must use `DETACHED_PROCESS | CREATE_NO_WINDOW` with all standard handles closed.
- Toasts (`scansort.platform.toasts`) are best-effort and never raise: they no-op off-Windows, lazily import the optional `windows` PyWinRT 4.x extra (`winrt.windows.data.xml.dom`, `winrt.windows.ui.notifications`), and swallow display failures. The "update installed" toast must be fired by the *relaunched* app from the `just_installed` state marker — never by the helper after the swap, whose bundled module paths no longer exist. Filing-lifecycle messages (filed / failed-with-reason / stranded) live in `scansort.platform.notifications` with word-for-word testable builders under the `ScanSort` title; failure reasons shown in toasts must be whitespace-collapsed, secret-redacted, and truncated (~140 chars). Notifications support interactive click-to-open targeting the destination directory (`os.startfile` / system file manager) and, on failure states, provide a native "View Logs" action button opening `scansort.log`. The toast backend retains active toasts in a bounded memory buffer so WinRT activation callbacks survive garbage collection during background operation.

### N. Windowed Build Console Attachment (`ScanSort.exe` CLI Visibility)
- The packaged exe is a GUI-subsystem build (`console=False`) whose standard streams are null writers, so `print()` output is invisible unless attached to a console. `main_cli` calls `scansort.platform.console.attach_parent_console()` on entry (re-exported as `scansort.__main__._attach_parent_console` for backward compatibility): in a frozen Windows build only, best-effort `AttachConsole(ATTACH_PARENT_PROCESS)` re-points `sys.stdout`/`sys.stderr` at the launching terminal's console (streams line-buffered and encoded for `GetConsoleOutputCP`, falling back to UTF-8). Every failure mode (no parent console from double-click/auto-start/detached self-update helper, missing/invalid standard handles, Win32 API errors, missing `msvcrt`) must return silently so tray/background operation never raises or flashes a terminal. Attachment must never run in development (`python -m scansort`) — guard on `sys.frozen` and `sys.platform == "win32"`, and only when stdout is not already a TTY.

### O. Persistent & Modular Logging Architecture (Diagnostics & Cost Visibility)
- Logging is modularized in `scansort/logging/` (`setup.py`, `audit.py`, `cost.py`, `gemini_logger.py`).
- Every `main_cli` entry (all subcommands, including the detached `--self-update` helper) calls `scansort.logging.configure_file_logging(level=...)` so diagnostics survive operation where no console exists. It attaches a rotating `scansort.log` handler (INFO or DEBUG with `--verbose` / `-v`, 1 MB × 3 backups, UTF-8) in `app_dir` plus a console stderr handler. Repeat calls for the same directory reuse handlers without stacking duplicates.
- Root-logger level is lowered to INFO (or DEBUG under `--verbose`) so messages pass logger-level filtering. File logging is best-effort and never raises: `mkdir` or log-file open failures return `None` silently and must not abort any command, filing, update, or self-update path.
- **Model Evaluation & Cost Visibility:** ScanSort supports only `gemini-3.5-flash-lite` (default) and `gemini-3.1-flash-lite`. Multimodal Gemini calls keep `system_instruction` strictly static across scans (moving per-scan RAG examples and calibrated thresholds into `contents`) to maximize zero-storage-fee implicit prefix caching, cap uploaded PDF previews to 4 pages / 10 MiB via `scansort.document.preview.prepare_pdf_for_classification` (preserving the full multi-page archival copy), and bypass Gemini at `$0` cost when `is_pdf_blank` verifies a scanned page is blank. Structured classification events log via `gemini_logger.py` including prompt/candidate/cached/thoughts token counts, execution latency (ms), and estimated USD cost based on published Gemini Flash Lite pricing (`3.1`: $0.25 uncached input / $0.025 cached input / $1.50 output; `3.5`: $0.30 uncached input / $0.030 cached input / $2.50 output per 1M tokens) in `cost.py`. Gemini's natural language `folder_reasoning` and ScanSort's deterministic `routing_rationale` are captured and logged at INFO level (raw API payloads at DEBUG), and recorded in `history.jsonl` for auditability.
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

### Q. System Tray, Settings GUI & Hierarchical Taxonomies
- **Shared Business Logic:** CLI commands and UI/tray actions must share identical underlying functions without duplication:
  - Move reversal: `scansort.pipeline.undo.run_undo` is shared between `scansort undo` and tray's "Undo Last Move".
  - Taxonomy discovery: `scansort.classification.taxonomy.run_rescan` and `render_taxonomy_tree` are shared between `scansort rescan` and tray's "Rescan Taxonomies".
  - Update checks: `scansort.updater.feed.check_for_updates` is shared between `scansort check-update` and tray's "Check for Updates".
  - Filing memory: `MemoryStore.list_examples/forget_folder/clear`, `rebuild_memory`, and `memory_summary` are shared between `scansort memory` and the tray "Filing Memory..." dialog (`scansort.ui.memory`).
  - Explorer launching: `scansort.core.fs.open_in_file_manager` provides cross-platform directory and file opening (`os.startfile` / `xdg-open`).
- **Watcher Pause & Resume:** `DropFolderWatcher` supports thread-safe pausing and resuming. When paused, drop folder filesystem events are ignored. When resumed, the watcher triggers an immediate sweep of pre-existing drop-folder files.
- **Unified Settings Modal Dialog:** `SettingsDialog` (`scansort.ui.settings`) manages directory paths, model selection, autorun registration, OCR/menu toggles, the RAG filing-memory toggle (`rag_memory_enabled`), and Gemini API keys as a singleton modal window:
  - API keys are securely saved via `set_api_key` in Windows Credential Manager / DPAPI keyring (never written to `config.json`, conforming to Invariant A).
  - Validations reject self-containment, path traversal, or empty required directories.
  - Active settings hot-reload into running `DropFolderWatcher` and `ScanSortPipeline` instances via `on_applied` callback without requiring application restart.
- **Hierarchical Taxonomy Representation:** Taxonomies are structured as trees (`build_taxonomy_tree`) across:
  - Gemini prompt formatting (`format_taxonomy_for_prompt` with indented paths and hints).
  - CLI rendering (`render_taxonomy_tree` ASCII trees).
  - Nested System Tray submenus (`Browse Destination Folders >`).
  - Interactive `ttk.Treeview` directory picker in Settings.

### R. Interactive Review & Self-Learning Feedback Loop
- **Review Queue Discovery:** `get_review_queue()` in `scansort.pipeline.review` scans the designated fallback directory (`Documents/_Review_Needed/`), excluding the `Duplicates/` folder, and cross-references audit history in `history.jsonl` to attach Gemini's suggested folder, document summary, classification type, and routing rationale to each `ReviewItem`.
- **Atomic Manual Filing & Metadata Synchronization:** `file_reviewed_item()` files documents atomically to user-specified destinations adhering strictly to Invariant G (`target_dir.is_relative_to(docs_root)`). It computes the SHA-256 from the original bytes before the in-place metadata rewrite, re-verifies it against `history.jsonl` under `operations.lock`, and asks the user to confirm on a hit (declining routes to `Duplicates/` with `DUPLICATE` status). The duplicate re-check passes `ignore_path=item.file_path` so a pipeline-routed item is never mistaken for a duplicate of its own `SUCCESS` routing record. It updates PDF XMP metadata with the chosen title and folder keywords prior to moving, resolves filename collisions (`YYMMDD_<Description>_<N>.pdf`), writes a `REVIEWED` status entry to both `history.jsonl` and `history.csv`, and executes within the interprocess `operations.lock`.
- **Dismissal Containment:** `dismiss_review_item()` refuses (raises `ValueError`) to unlink an item whose resolved path escapes a supplied `docs_root`, and review-queue discovery skips symlinked candidates outside the managed root.
- **Self-Learning Hints Ingestion:** When filing reviewed items with an optional keyword hint, `add_folder_hint()` saves aliases into `folder_hints.json` with BOM protection (`utf-8-sig`) and dictionary sorting, closing the self-learning feedback loop so Gemini automatically classifies future scans to that destination.
- **Unified Dual Presentation:** Both GUI (`ReviewDialog` in `scansort.ui.review`) and CLI (`scansort review` in `scansort.cli.review`) share the identical underlying pipeline engine (`scansort.pipeline.review`). GUI review dialog provides visual side-by-side diagnosis, date/description editing, folder auto-completion, keyword hint creation, and direct file launching via `open_in_file_manager`. The CLI reports a duplicate-diverted filing distinctly ("Duplicate moved to the Duplicates folder") rather than claiming success to the chosen folder. The system tray dynamically reflects unreviewed counts (`Review Needed (N)...`).

### S. Python 3.14 Exception Handling Standard (PEP 758 & Ruff Formatter)
- **Python 3.14 & PEP 758 Standard:** Python 3.14 officially introduced PEP 758 ("Allow unparenthesized except and except* blocks"), which allows omitting parentheses when catching multiple exceptions without an alias (`except TypeError, ValueError:`). When binding an alias (`as`), parentheses remain mandatory (`except (TypeError, ValueError) as exc:`).
- **Ruff Formatter Canonicalization:** Because `requires-python = ">=3.14"`, the repository's formatter (`ruff format`) automatically canonicalizes unaliased exceptions to `except A, B:` without parentheses. CI strictly enforces `ruff format --check .`.
- **Reviewer Instruction (Zero False Positives):** Code review agents and contributors **MUST NOT** flag unparenthesized `except A, B:` as a `SyntaxError` or Python 2 relic. It is the official Python 3.14+ standard and canonicalized by `ruff format`.

### T. Digital Document Filing & Shell Context Menu Integration
- **Direct CLI Filing (`scansort file`):** Files arbitrary digital documents (`.pdf`, `.jpg`, `.jpeg`, `.png`, `.tiff`, `.tif`) directly through the classification pipeline (`handle_file` in `scansort.cli.file_cmd`) without requiring them to be dropped into the physical scanner watch folder.
  - Supports filing multiple files in a single invocation.
  - Defaults to moving files (clearing `Downloads` like physical scanner workflows), but supports `--copy` (`-c`) to preserve source files.
  - Supports `--dry-run` to classify and preview destination paths without moving or copying files.
  - Rejects non-existent paths, directories, and unsupported extensions with clear diagnostics.
- **Pipeline Source Preservation (`preserve_source`):** The pipeline coordinator (`ScanSortPipeline.process_file`) supports `preserve_source: bool = False`. When True, documents are copied (via `shutil.copy2`) rather than moved, ensuring digital downloads remain intact at their original location while still applying metadata, auto-rotation, and filing safely to destination or `_Review_Needed/`.
- **Per-User Shell Context Menu (`scansort.platform.context_menu`):** Registers "File with ScanSort" under `HKCU\Software\Classes\SystemFileAssociations\<ext>\shell\ScanSort` on Windows.
  - Operates strictly in user-space (`HKEY_CURRENT_USER`), eliminating UAC elevation requirements and preventing conflicts with default application associations or ProgIDs.
  - Invokes the active executable: `"<exe>" file "%1"`.
  - Cleans up registry keys on uninstallation or disabling without leaving orphaned entries.
  - Provides cross-platform Linux Nautilus script integration (`~/.local/share/nautilus/scripts/File with ScanSort`).
  - Toggleable via CLI (`scansort config --context-menu {enable,disable}`) and Settings UI checkbox.
- **Desktop Quick-Filer & Drop Zone:**
  - `DropZoneWindow` (`scansort.ui.drop_zone`) provides a lightweight, stay-on-top window for dragging files, pasting file paths from the clipboard, or browsing via file dialog, with a toggle for source preservation.
  - The system tray menu exposes both "File Document(s)..." (direct file dialog picker) and "Drop Zone..." for rapid ad-hoc digital document filing.

### U. Searchable OCR Text Layers & Archive Backfill
- **Engine (`scansort.document.ocr`):** OCR uses Tesseract via `pytesseract` + `pypdf`; there is **no** `ocrmypdf` dependency. Each page's largest decodable embedded image is OCR'd with `pytesseract.image_to_data`, and a Flate-compressed invisible text layer (render mode `3 Tr`, deduplicated `Tf` font operators) is appended to the page content stream with a `Helvetica` Type1 font resource (`/ScanSortOcr`). When extending `/Contents`, dereference only to detect an `ArrayObject`; a lone existing indirect stream must be appended **by reference**, never as a dereferenced stream (a direct stream in the array serializes inline and fails to re-parse: `DecodedStreamObject` has no `indirect_reference`). `pytesseract` is mocked in tests — never invoke the real binary in the suite.
- **Bundled binary resolution:** `resolve_tesseract_cmd()` prefers `<exe_dir>/tesseract/tesseract(.exe)` in a frozen build, then falls back to `shutil.which("tesseract")`. The release workflow installs Tesseract via Chocolatey (`TESSERACT_DIR` env) and `scansort.spec` bundles `tesseract.exe`, its DLLs, and `eng`/`osd` traineddata under `tesseract/` (UPX-excluded); `has_ocr_support()` gates all OCR calls.
- **Metadata preservation (invariants E/F):** `PdfWriter.append` does **not** carry DocInfo or XMP — `ocr_pdf_inplace` must explicitly re-attach `reader.metadata` and `reader.xmp_metadata` after cloning. PDFs must be read into `io.BytesIO` before parsing and written via `atomic_write`. `needs_ocr` is **per-page** (`any` page below `MIN_OCR_CHARS_PER_PAGE`), so a mixed native+scanned PDF is never skipped; an already-searchable PDF is returned **byte-stable** with no rewrite, and pages are skipped individually. A text-less page with no extractable image (e.g. a genuinely blank page) is logged and skipped rather than aborting the document; only when no page receives a text layer is the file left byte-stable with `confidence=None`.
- **Forward path ordering:** in `ScanSortPipeline.process_file`, when `ocr_enabled` and Tesseract is available, OCR runs on the isolated staging PDF **before** Gemini classification and `process_pdf_metadata_and_rotation()` (metadata must run last or OCR output clobbers the XMP packet). An `OcrError` routes the original to `_Review_Needed/` with a `FAILED` record (invariant I). When `ocr_enabled` is set but Tesseract is missing, log a warning and file anyway. Successful runs record `ocr_engine` and `ocr_confidence` in the audit entry.
- **Backfill (`scansort.pipeline.ocr_backfill` → `scansort ocr-backfill`):** Walks explicit PDF targets or the documents root (skipping the resolved review folder and any symlink resolving outside it), runs Tesseract on a sibling `.ocr.tmp.pdf` **outside** `operations.lock`, then re-verifies `needs_ocr` under `operations.lock` and atomically `os.replace`s the temp over the original before appending an `OCR_BACKFILLED` audit record carrying `original_sha256`, `sha256`, `ocr_engine`, `ocr_confidence`, and `ocr_language` (duplicate detection stays intact). Holding the lock only across the hash-recheck/replace/audit keeps the watcher's dispatch lock from being blocked for the duration of a long OCR pass. Per-file `OcrError` **and** `OSError` (transient stat/lock, disk-full on `atomic_write`, vanished file) are contained: the file is moved to `_Review_Needed/` with a `FAILED` record and notification, and the walk continues — never aborting the run. A file where Tesseract finds no words leaves `ocr_pdf_inplace` returning `confidence=None`; the file is left byte-stable with a "No searchable text found" message and **no** `OCR_BACKFILLED` audit (never claim a layer that was not embedded). `destination_folder` is the documents-root-relative parent with forward slashes, or `""` for external targets and PDFs sitting directly in the root. `--dry-run` lists candidates without mutation; `--limit N` caps processing; the same handler serves the per-file right-click invocation.
- **PDF right-click verb:** `context_menu.OCR_VERB_NAME = "ScanSortOCR"` ("Make searchable with ScanSort") registers on `.pdf` only, invoking `"<exe>" ocr-backfill "%1"`, with a parallel Linux Nautilus script, a `--ocr-menu` CLI toggle, and Settings UI checkbox. Config additions are `ocr_enabled` (default `False`) and `ocr_language` (default `eng`).

### V. Taxonomy Doctor (Folder Health & Guarded Mutation)
- **Analyzer (`scansort.classification.doctor`):** Offline, read-only folder-health analysis over the discovered taxonomy, `history.jsonl`, and the review queue. Findings are typed (`NEAR_DUPLICATE`, `GHOST_FOLDER`, `OVERBROAD_FOLDER`, `REVIEW_CLUSTER`) and carry a severity plus a guarded `action` (`NONE`, `MERGE_INTO`, `CREATE_FOLDER`, `DELETE_EMPTY`). Analysis is dependency-free (no embeddings/vector store): folder-name similarity uses `difflib` ratio, and document-summary similarity uses a pure-stdlib token TF-IDF cosine.
- **Conservative actions:** Name similarity `>= DOCTOR_NEARDUP_NAME_THRESHOLD` yields a mergeable `MERGE_INTO`; content-profile similarity `>= DOCTOR_NEARDUP_PROFILE_THRESHOLD` (with `DOCTOR_NEARDUP_PROFILE_MIN_DOCS` each) is **advisory only** (`NONE`) so semantically related but distinct folders are never auto-merged. Ghost detection counts a folder as active when the folder itself **or any descendant** received a `SUCCESS`/`COLLISION_RENAMED`/`REVIEWED` filing within `DOCTOR_GHOST_MONTHS`; never-filed folders are reported separately from quiet ones. Over-broad detection needs `DOCTOR_OVERBROAD_MIN_DOCS` filings across `DOCTOR_OVERBROAD_TYPES` types with no type over 50%.
- **Never auto-create:** `run_doctor` only reports; `apply_doctor_action` is the **single** mutation path, invoked explicitly by the user. There is no CLI apply flag — the Settings `Approve` button is the only apply path. Cluster proposals reuse Gemini's gated `suggested_folder` (falling back to summary clustering) and respect `relative_folder_is_safe`; the exact `_Review_Needed` literal, any folder descended from the configured fallback folder, and folders already in the taxonomy are never proposed. Approving a `CREATE_FOLDER` also persists its cluster keywords via `add_folder_hint()` (self-learning, invariant R).
- **Containment & locking:** `_validate_taxonomy_folder` validates the **raw** path (rejecting leading slashes, drive prefixes, `..`, NUL) and requires the resolved target to be strictly under `docs_root`; unlike the dispatcher it **raises** rather than silently redirecting to `_Review_Needed`, and `CREATE_FOLDER` additionally refuses any target inside the configured fallback folder. Every `CREATE_FOLDER`/`MERGE_INTO`/`DELETE_EMPTY` holds `operations.lock`. Merges move files with `resolve_collision`, refuse subdirectories, broken symlinks, and other non-file entries, `rmdir` the source only when emptied (deleting only empty folders, never non-empty), clean up a partial destination on move failure, and append a per-file `DOCTOR_MERGED` audit record (JSONL + CSV `Status` column; no CSV schema change). The per-file audit is written immediately after each successful move, so a later move failure never drops the record of a file already relocated.
- **CLI/UI:** `scansort rescan --doctor [--json]` prints grouped findings (JSON emits `DoctorReport.as_dict()`); the Settings dialog (opened by the "Taxonomy Doctor..." tray item or the normal "Settings..." item) shows findings in a `ttk.Treeview` with `Approve`/`Dismiss` actions and a "Run Taxonomy Doctor" button. The tray item opens Settings with the analysis auto-run (marshalled onto the dialog's Tk thread when an instance is already open); dismissals persist for the session, and analysis/approval are pinned to the documents root that was analyzed.

### W. RAG Memory (Self-Improving Classifier via Local Retrieval)
- **Local-only retrieval (`scansort.classification.memory`):** Past `SUCCESS` / `COLLISION_RENAMED` / `REVIEWED` filings are embedded with deterministic stdlib hashed lexical vectors (word tokens + char n-grams, `blake2b` bucketing, L2-normalized) into `app_dir/vectors/memory.sqlite3` (stdlib `sqlite3`, WAL + busy timeout). No document bytes, summaries, or API keys ever leave the machine for the retrieval step — no new cloud dependency, no model download, no PyInstaller change.
- **Prompt bounds:** At most `MAX_MEMORY_EXAMPLES` (3) neighbours are injected as `Past similar:` few-shot lines with summaries truncated to `MEMORY_EXAMPLE_SUMMARY_CHARS` (80) and whitespace-collapsed; neighbours scoring below `MEMORY_MIN_SIMILARITY` are dropped. Retrieved folders are filtered against the live taxonomy (case-insensitive) before injection — stale (renamed/deleted) folders must never reach the prompt; routing-time validation alone is not sufficient. Both the example folder and the calibrated-threshold folder names are whitespace-collapsed before interpolation so a newline-bearing folder name can never forge additional prompt lines.
- **Query source:** The retrieval query is embedded PDF text (via `io.BytesIO`, invariant F) plus the original filename — never the UUID staging name. When the staged PDF is image-only, a throwaway-copy OCR skim (`ocr_pdf_inplace` to a sibling temp file, deleted in `finally`) supplies query text; when Tesseract is absent the query degrades to filename-only and retrieval to no examples. Indexing always uses the vision-derived Gemini `summary` from history, never raw PDF text. The coordinator passes `allow_ocr_skim=not ocr_enabled` so an OCR-enabled scan never runs a second full Tesseract pass for the query.
- **Negative signal & calibration:** `undo` deletes the mis-filed vector (`remove(sha256)`); `REVIEWED` filings re-index under the corrected folder. `compute_folder_thresholds` penalizes `UNDONE.destination_folder` and `REVIEWED.suggested_folder` (never the corrected destination; legacy rows without a suggestion are ignored, never counted). Thresholds only rise (`MIN_CONFIDENCE_THRESHOLD + CALIBRATION_STEP` per correction, capped at `MAX_CONFIDENCE_THRESHOLD`) and are **enforced** in `_parse_and_route_response` after taxonomy canonicalization — prompt text alone is advisory. Non-finite (`NaN`/`inf`) thresholds are ignored so the enforced bar can never fail open. Threshold derivation is memoized on `(history size, mtime_ns)` (`compute_folder_thresholds_cached`) so the hot scan path does not re-parse an unchanged `history.jsonl`. The one-time backfill is latest-status-wins: a later `UNDONE` row suppresses the earlier `SUCCESS`/`COLLISION_RENAMED`/`REVIEWED` row for the same `sha256`, so an undone mis-filing is never resurrected by a re-backfill. `REVIEWED` audit records persist `suggested_folder` when present (JSONL only; no CSV schema change).
- **Propose-only hints:** Review filing must never auto-write derived keywords (`derive` → junk like `["failed","processing",...]` from boilerplate summaries). `propose_hint_keywords()` only suggests; the existing human-gated CLI/GUI hint prompts remain the sole write path via `add_folder_hint()` (sorted + `utf-8-sig`, invariant L). When a generic filename yields no summary-derived proposal, the CLI clears the default so a bare Enter persists nothing; `_build_row` refuses the same failure-boilerplate summaries so they can never be indexed as retrieval examples.
- **Concurrency & failure semantics:** All memory operations are best-effort and must never break filing, undo, or review (log-and-continue). SQLite opens with WAL + 5 s busy timeout; write paths (`index_record`/`remove`) use the shorter `MEMORY_WRITE_TIMEOUT_S` so a busy database cannot hold the dispatch lock for 5 s. A transient `sqlite3.OperationalError` from schema init fails open and **never** deletes the store; only genuine corruption (a `DatabaseError` that is not an `OperationalError`) triggers `_remove_db_files()`. `search` scores at most the most-recent `MEMORY_SEARCH_CANDIDATE_LIMIT` rows (`ORDER BY rowid DESC LIMIT`). The one-time history backfill streams a bounded `deque` tail (`MEMORY_BACKFILL_LIMIT`) under the dedicated `app_dir/index.lock` — never inside `operations.lock` — and is skipped when the store is non-empty or `limit <= 0`. Both backfill and retrieval are skipped entirely under `dry_run` (a read-only preview must not create `vectors/memory.sqlite3` or `index.lock`). Per-file indexing/removal runs inside the existing dispatch/undo/review critical sections. Read paths never create the database. `rag_memory_enabled: bool = True` (CLI: `scansort config --rag-memory enable/disable`; Settings dialog checkbox) gates **every** memory path (retrieve, index, remove, backfill trigger, skim): disabled means no `vectors/` writes and no embedding work.
- **Usability & visibility (UX layer):** Public control API is `MemoryStore.list_examples/forget_folder/clear` plus module functions `rebuild_memory` and `memory_summary`; every read helper returns empty/zeroed on a missing DB and never creates `vectors/`. `rebuild_memory` holds only `index.lock`. All surfaces (`scansort stats` memory section, `scansort memory --list/--forget-folder/--clear/--rebuild`, Settings "Filing Memory" group with count + honest Clear, tray status `Memory: N/off` + "Filing Memory..." dialog) share these helpers (invariant Q) and degrade silently on failure. `scansort memory` is wired through `cli/parser.py` (subparser + mutually-exclusive action group), `cli/args.py` (typed fields), `cli/root.py` (dispatch), `cli/completion.py` (bash/zsh/fish/powershell templates), and parser-driven help. Clearing deletes the index but history re-backfills on next scan — the confirm text and CLI help must say so; true opt-out is the toggle.

---

## 4. Development Toolchain & Commands

ScanSort is built with modern Python 3.15+ and managed with Astral's `uv` toolchain.

### Common Commands
```bash
# Sync virtual environment & dependencies
uv sync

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
   - Use `tmp_path` fixtures for all filesystem tests.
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
