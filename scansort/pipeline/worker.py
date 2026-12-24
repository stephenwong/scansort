"""Sequential queue worker with rate limiting."""

import logging
import queue
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scansort.core.constants import DEFAULT_RATE_LIMIT_DELAY_S

logger = logging.getLogger(__name__)


def run_pipeline_worker(
    process_fn: Callable[[Path], Any],
    file_queue: queue.Queue,
    stop_event: threading.Event,
    rate_limit_delay: float = DEFAULT_RATE_LIMIT_DELAY_S,
) -> None:
    """Sequential background worker processing items from the queue with rate-limiting.

    On shutdown the worker finishes the scan in progress, however long it takes, and
    then stops; only an idle worker still takes a scan that arrives at that moment.
    Scans that still wait stay in the drop folder, where the sweep at the
    next start finds them.
    """
    logger.info("ScanSort pipeline worker started.")
    while True:
        try:
            item = file_queue.get(timeout=0.5)
        except queue.Empty:
            if not stop_event.is_set():
                continue
            # Shutdown requested and the queue momentarily looks empty: wait a
            # short bounded period so a producer that enqueued concurrently with
            # the emptiness check is still drained rather than stranded (F05).
            try:
                item = file_queue.get(timeout=0.2)
            except queue.Empty:
                break

        try:
            process_fn(item)
        except Exception as e:  # noqa: BLE001 - Worker loop must survive unexpected task errors
            logger.error("Unexpected error processing %s: %s", item, e)
        finally:
            file_queue.task_done()
            if rate_limit_delay > 0:
                stop_event.wait(rate_limit_delay)  # Gentle spacing for API rate limits
        if stop_event.is_set():
            break

    logger.info("ScanSort pipeline worker stopped.")
