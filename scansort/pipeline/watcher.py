"""Filesystem drop folder monitor utilizing Rust-powered watchfiles with native debouncing."""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path

from watchfiles import Change, watch

from scansort.core.constants import (
    DEFAULT_WATCH_DEBOUNCE_MS,
    IGNORED_PREFIXES,
    TEMPORARY_EXTENSIONS,
    WATCHER_ERROR_BACKOFF_S,
)
from scansort.document.converter import is_supported_format
from scansort.pipeline.stabilizer import is_file_locked

logger = logging.getLogger(__name__)

# How long an error that repeats with every retry is logged only once.
ERROR_REMINDER_S = 3600.0
# Stands for the modification time of a scan that has left the drop folder.
_GONE = -1


def should_process_path(path: Path) -> bool:
    """Determine whether a detected filesystem entry should be processed.

    Filters out directories, dotfiles, temporary/swap files, and unsupported formats.

    Args:
        path: Path to the candidate file.

    Returns:
        True if the file is a candidate for scan processing, False otherwise.
    """
    if path.is_dir():
        return False

    name = path.name
    lower_name = name.lower()
    if name.startswith(IGNORED_PREFIXES):
        logger.debug("Ignoring prefixed path in drop folder: %s", name)
        return False
    if lower_name.endswith(TEMPORARY_EXTENSIONS):
        logger.debug("Ignoring temporary file in drop folder: %s", name)
        return False

    supported = is_supported_format(path)
    if not supported:
        logger.debug("Ignoring unsupported file in drop folder: %s", name)
        return False
    return True


class DropFolderWatcher:
    """Monitors scanner drop directory and pushes stabilized incoming files to a worker queue."""

    def __init__(
        self,
        watch_folder: Path,
        file_queue: queue.Queue,
        debounce_ms: int = DEFAULT_WATCH_DEBOUNCE_MS,
    ) -> None:
        self.watch_folder = watch_folder
        self.file_queue = file_queue
        self.debounce_ms = debounce_ms

        self._stop_event = threading.Event()
        self._restart_event = threading.Event()
        self._cycle_stop_event: threading.Event | None = None
        self._running = False
        self._paused = False
        self._lock = threading.Lock()
        # Shared path -> mtime_ns dedup registry: the resume sweep, cycle
        # sweeps, and live event batches must agree on what has been queued so a
        # file is not enqueued twice (F03). Keying on mtime lets a file that is
        # still growing be re-queued after a stabilization timeout (F07) while
        # an unchanged file is skipped.
        self._swept: dict[Path, int] = {}
        # Scans the worker gave up on because another program had them open.
        self._still_open: set[Path] = set()
        # True while the drop folder cannot be watched. The callback gets every
        # change; it runs on the watcher thread and must not block.
        self.unavailable = False
        self.on_availability_change: Callable[[bool], None] | None = None
        # Errors of the current outage and when each was logged as a warning.
        self._logged_errors: dict[str, float] = {}

    def _set_unavailable(self, value: bool) -> None:
        """Record whether the drop folder is out of reach and report a change."""
        if self.unavailable != value:
            self.unavailable = value
            if self.on_availability_change is not None:
                self.on_availability_change(value)

    def _log_error(self, message: str) -> None:
        """Log *message* as a warning, but not again at every retry."""
        now = time.monotonic()
        logged_at = self._logged_errors.get(message)
        repeated = logged_at is not None and now - logged_at < ERROR_REMINDER_S
        if not repeated:
            self._logged_errors[message] = now
        logger.log(logging.DEBUG if repeated else logging.WARNING, "%s", message)

    def is_running(self) -> bool:
        """Check if watcher is currently active."""
        return self._running

    def is_paused(self) -> bool:
        """Check if watcher ingestion is currently paused."""
        with self._lock:
            return self._paused

    def pause(self) -> None:
        """Pause watcher ingestion until resumed; waiting scans stay in the folder."""
        with self._lock:
            self._paused = True
            self._take_back_queued()
            logger.info("DropFolderWatcher paused.")

    def resume(self) -> None:
        """Resume watcher ingestion and sweep any files dropped during the pause."""
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            logger.info("DropFolderWatcher resumed.")
            current_folder = self.watch_folder
        self._sweep_preexisting_files(current_folder)

    def _interrupt_cycle(self) -> None:
        """Interrupt the current watchfiles cycle."""
        self._restart_event.set()
        if self._cycle_stop_event is not None:
            self._cycle_stop_event.set()

    def switch_folder(self, new_folder: Path) -> None:
        """Dynamically update the monitored directory and restart the watcher loop."""
        with self._lock:
            if self.watch_folder == new_folder:
                return
            logger.info(
                "Switching monitored folder from %s to %s",
                self.watch_folder,
                new_folder,
            )
            self.watch_folder = new_folder
            self._take_back_queued()
            self._interrupt_cycle()

    def _handle_changes(
        self, changes, seen_paths: dict[Path, int] | None = None
    ) -> None:
        """Process a batch of debounced change events from watchfiles."""
        seen = seen_paths if seen_paths is not None else self._swept
        # First, because a batch is unordered: a scan that has left the folder is
        # new when it comes back, even with its old modification time. The path stays
        # known, because its entry can still wait in the queue: programs that replace
        # a file report it as deleted and added again.
        with self._lock:
            for change_type, path_str in changes:
                path = Path(path_str)
                if change_type is Change.deleted and path in seen:
                    seen[path] = _GONE
        for change_type, path_str in changes:
            if change_type in {Change.added, Change.modified}:
                self._enqueue_candidate(Path(path_str), seen, "Detected incoming scan")

    def _enqueue_candidate(
        self, candidate: Path, seen: dict[Path, int], reason: str
    ) -> bool:
        """Queue *candidate* once if it is a supported, not-yet-seen drop file.

        Re-checks the paused flag under the lock so a batch that raced ``pause()``
        cannot slip an item through (F04), and dedups on ``(path, mtime_ns)`` so a
        file still being written is re-queued after a stabilization timeout (F07).
        The same holds for the rest of a batch when ``switch_folder()`` ends the cycle.
        """
        with self._lock:
            if self._paused or self._restart_event.is_set():
                logger.debug(
                    "Paused, stopped, or folder changed; ignoring candidate %s.",
                    candidate.name,
                )
                return False
            if not should_process_path(candidate):
                return False
            try:
                mtime_ns = candidate.stat().st_mtime_ns
            except OSError:
                return False
            return self._queue_changed(candidate, mtime_ns, seen, reason)

    def _queue_changed(
        self, candidate: Path, mtime_ns: int, seen: dict[Path, int], reason: str
    ) -> bool:
        """Queue *candidate* unless this version is known; the caller holds the lock.

        The entry is put into the queue under the lock too, so that ``pause()`` and
        ``switch_folder()`` can take back every one.
        """
        if seen.get(candidate) == mtime_ns:
            return False
        known = candidate in seen
        seen[candidate] = mtime_ns
        self._still_open.discard(candidate)  # this version gets its own attempt
        if known:
            # A growing file changes many times a second. One waiting entry is
            # enough, because the worker reads the newest content.
            with self.file_queue.mutex:
                if candidate in self.file_queue.queue:
                    return False
        self.file_queue.put(candidate)
        logger.info("%s: %s", reason, candidate.name)
        return True

    def _take_back_queued(self) -> None:
        """Remove waiting scans from the queue; the caller holds the lock.

        They stay in their folder and are forgotten, so that a sweep finds them again.
        """
        taken = 0
        while True:
            try:
                waiting = self.file_queue.get_nowait()
            except queue.Empty:
                break
            self.file_queue.task_done()
            self._swept.pop(waiting, None)
            taken += 1
        if taken:
            logger.info("Took %d waiting scan(s) back from the queue.", taken)

    def requeue(self, path: Path) -> bool:
        """Remember a scan that cannot be read yet, mostly because it is still open.

        The regular sweep queues it once it is closed, unless ScanSort is paused.
        Returns False for a file that is not in the monitored folder.
        """
        with self._lock, self.file_queue.mutex:
            if path.parent != self.watch_folder:
                return False
            if path not in self.file_queue.queue:
                self._still_open.add(path)
            return True

    def _release_closed(self) -> None:
        """Let the sweep find the scans again that have been closed since."""
        with self._lock:
            waiting = list(self._still_open)
        for path in waiting:
            if not path.exists() or not is_file_locked(path):
                with self._lock:
                    # Another sweep can have released it meanwhile.
                    if path in self._still_open:
                        self._still_open.remove(path)
                        self._swept.pop(path, None)

    def rescan(self) -> None:
        """Queue every scan that is still in the drop folder again."""
        with self._lock:
            self._take_back_queued()
            self._swept.clear()
            folder, paused = self.watch_folder, self._paused
        if not paused:
            self._sweep_preexisting_files(folder)

    def _run_watch_cycle(self, folder: Path, cycle_stop_event: threading.Event) -> None:
        """Run a single monitoring cycle on folder using cycle_stop_event."""
        folder.mkdir(parents=True, exist_ok=True)
        with self._lock:
            is_paused = self._paused
        if not is_paused:
            self._sweep_preexisting_files(folder)

        first_wake = True
        for changes in watch(
            folder,
            debounce=self.debounce_ms,
            stop_event=cycle_stop_event,
            recursive=False,
            yield_on_timeout=True,
        ):
            self._handle_changes(changes)
            folder.stat()  # raises if the folder is gone, so that start() retries
            # At every wake, at least every 5 s: native events can be lost, and none
            # covers the gap before watchfiles registered its baseline.
            if not self.is_paused():
                self._sweep_preexisting_files(folder)
            if first_wake:
                logger.info(
                    "DropFolderWatcher listening on %s (debounce: %dms)",
                    folder,
                    self.debounce_ms,
                )
                self._logged_errors.clear()
                self._set_unavailable(False)
                first_wake = False
            if self._stop_event.is_set() or self._restart_event.is_set():
                break

    def _sweep_preexisting_files(
        self, folder: Path, seen: dict[Path, int] | None = None
    ) -> None:
        """Enqueue supported files that lie in the folder; runs at every wake.

        watchfiles only reports changes after registration and can lose events, so
        scans that arrived while the app was stopped, were left queued at shutdown,
        or have been closed since would otherwise never be filed. The shared ``(path, mtime_ns)`` registry prevents
        re-enqueuing across resume/cycle sweeps while still retrying files that
        changed since the last sweep.
        """
        persistent = seen is None
        registry = self._swept if persistent else seen
        present: set[Path] = set()
        if persistent:
            self._release_closed()
        with self._lock:
            known = set(registry)
        try:
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            self._log_error(f"Could not enumerate watch folder {folder}: {e}")
            return

        for entry in entries:
            name = entry.name
            if name.startswith(IGNORED_PREFIXES):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext in TEMPORARY_EXTENSIONS:
                continue
            candidate = Path(entry.path)
            if not is_supported_format(candidate):
                continue
            present.add(candidate)
            try:
                if entry.is_dir():
                    continue
                mtime_ns = entry.stat().st_mtime_ns
                if registry.get(candidate) != mtime_ns:
                    # Windows can list an older time while a file is open.
                    mtime_ns = candidate.stat().st_mtime_ns
            except OSError:
                continue
            with self._lock:
                if self._paused or folder != self.watch_folder:
                    logger.debug("Paused or folder changed; ending the sweep.")
                    return
                self._queue_changed(
                    candidate, mtime_ns, registry, "Queuing pre-existing scan"
                )

        if persistent:
            # Bound the registry to files that are in the drop folder or still wait
            # in the queue: a waiting scan that returns must not get a second entry.
            with self._lock, self.file_queue.mutex:
                for stale in known - present - set(self.file_queue.queue):
                    registry.pop(stale, None)

    def start(self) -> None:
        """Run the blocking watchfiles event loop until stop() is called."""
        with self._lock:
            # Honor a stop() that landed before start(): do not erase the signal.
            if self._stop_event.is_set():
                logger.info("DropFolderWatcher.start() ignored: already stopped.")
                return
            self._running = True

        try:
            while True:
                with self._lock:
                    # Re-check the stop signal under the lock: a stop() that
                    # completed while this thread was between iterations must
                    # not be lost to a freshly re-armed cycle event.
                    if self._stop_event.is_set():
                        break
                    self._restart_event.clear()
                    self._cycle_stop_event = threading.Event()
                    current_folder = self.watch_folder
                    cycle_stop = self._cycle_stop_event

                try:
                    self._run_watch_cycle(current_folder, cycle_stop)
                except (OSError, RuntimeError) as e:
                    # An error of a folder that has just been replaced is no news.
                    if not (self._stop_event.is_set() or self._restart_event.is_set()):
                        self._log_error(
                            f"Watcher encountered error on {current_folder}: {e}"
                        )
                        self._set_unavailable(True)
                        self._stop_event.wait(WATCHER_ERROR_BACKOFF_S)
        finally:
            self._running = False
            logger.info("DropFolderWatcher stopped.")

    def stop(self) -> None:
        """Signal the watcher to exit immediately."""
        with self._lock:
            self._stop_event.set()
            self._interrupt_cycle()
