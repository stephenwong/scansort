"""Update check and self-update CLI command handlers."""

import argparse
import contextlib
import json
import logging
import os
import sys
from pathlib import Path

from scansort import __version__
from scansort.cli.args import CliArgs
from scansort.core.config import AppConfig, get_default_app_dir
from scansort.core.constants import UPDATE_STATE_FILENAME
from scansort.platform.instance_guard import instance_guard
from scansort.platform.toasts import show_toast
from scansort.updater import (
    UpdateError,
    applied_version,
    available_update,
    check_for_updates,
    cleanup_stale_updates,
    clear_applied_notification,
    download_and_stage,
    fetch_latest_release,
    installed_version,
    load_state,
    parse_version,
    perform_self_update,
    prune_old_archives,
    recently_failed,
    record_update_attempt,
    record_update_check,
    spawn_update_helper,
    update_is_due,
    update_lock_path,
)

logger = logging.getLogger(__name__)


def announce_applied_update(app_dir: Path, install_dir: Path | None = None) -> None:
    """Toast once that a self-installed update is now running, then disarm.

    Also removes what the update left behind. A restored older build does not
    announce the version that it replaced.
    """
    state_path = app_dir / UPDATE_STATE_FILENAME
    state = load_state(state_path)
    if not state.get("just_installed"):
        return
    active_install_dir = (
        Path(install_dir) if install_dir is not None else Path(sys.executable).parent
    )
    cleanup_stale_updates(active_install_dir)
    prune_old_archives(app_dir / "tmp")
    version = state.get("applied_version")
    if parse_version(version) in (None, installed_version()):
        label = (
            f"Version {version}"
            if isinstance(version, str) and version
            else "A new version"
        )
        show_toast("ScanSort updated", f"{label} was installed successfully.")
    clear_applied_notification(state_path)


def maybe_apply_auto_update(cfg: AppConfig, app_dir: Path) -> bool:
    """Download and hand off a newer release, returning True when handed off.

    Runs only in frozen Windows builds with auto-update enabled and the check
    interval elapsed. Every failure mode (offline, rate-limited, download or
    spawn errors) is logged and returns False so normal watch startup always
    proceeds. The check timestamp is only recorded when nothing newer exists,
    so a failed download or hand-off is tried again at the next launch. A
    version whose install failed after the hand-off is skipped for seven days.
    """
    if not cfg.auto_update:
        logger.debug(
            "Auto-update check skipped: auto_update is disabled in configuration."
        )
        return False
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        logger.debug(
            "Auto-update check skipped: running in non-frozen/development environment (%s, frozen=%s).",
            sys.platform,
            getattr(sys, "frozen", False),
        )
        return False
    state_path = app_dir / UPDATE_STATE_FILENAME
    try:
        if not update_is_due(state_path, cfg.update_check_interval_days):
            logger.debug(
                "Auto-update check skipped: check interval (%d days) has not elapsed.",
                cfg.update_check_interval_days,
            )
            return False
        payload = fetch_latest_release()
        release = available_update(
            payload,
            installed_version(),
            applied_version(state_path),
        )
        if release is None:
            record_update_check(state_path)
            return False
        install_dir = Path(sys.executable).parent
        # Serialize the download/stage/hand-off with any running self-update
        # helper: cleanup_stale_updates deletes sibling helper directories, so an
        # unlocked pass could destroy a live helper mid-swap (F56). Non-blocking:
        # a concurrent updater means this launch simply retries next time.
        with instance_guard(update_lock_path(install_dir)) as got_update_lock:
            if not got_update_lock:
                logger.info(
                    "Another ScanSort update is in progress; retrying on a later launch."
                )
                return False
            if recently_failed(state_path, release.version):
                cleanup_stale_updates(install_dir)
                logger.warning(
                    "Update %s failed recently; not trying again yet.", release.version
                )
                show_toast(
                    "ScanSort update failed",
                    f"Version {release.version} could not be installed. The current version keeps running.",
                )
                return False
            show_toast(
                "ScanSort update available",
                f"Downloading version {release.version}. Monitoring starts afterwards.",
            )
            staged_dir = download_and_stage(release, install_dir, app_dir / "tmp")
            logger.info(
                "Restarting application to apply update %s via helper...",
                release.version,
            )
            with contextlib.suppress(OSError):
                os.chdir(install_dir.parent)
            try:
                spawn_update_helper(
                    install_dir, staged_dir, release.version, os.getpid()
                )
            except UpdateError, OSError:
                # Otherwise the staged and the helper copy of the app stay on disk.
                cleanup_stale_updates(install_dir)
                raise
            record_update_attempt(state_path, release.version)
            show_toast(
                "ScanSort update available",
                f"Version {release.version} downloaded. Restarting to install it.",
            )
        return True
    except (UpdateError, OSError) as e:
        logger.warning("Automatic update skipped: %s", e)
    except Exception:  # noqa: BLE001
        logger.exception("Automatic update skipped after an unexpected error")
    return False


def handle_self_update(values: list[str]) -> int:
    """Handle the hidden '--self-update' helper invocation from a staged build."""
    try:
        pid = int(values[0])
    except ValueError as e:
        print(f"Invalid --self-update arguments: {e}", file=sys.stderr)
        return 1
    return perform_self_update(pid, values[1], values[2], values[3])


def handle_check_update(parsed: argparse.Namespace) -> int:
    """Check GitHub Releases for newer ScanSort versions and display findings."""
    is_json = CliArgs.from_namespace(parsed).json
    if not is_json:
        print(f"Checking for updates (current version: {__version__})...")
    app_dir = get_default_app_dir()
    release, error = check_for_updates(
        app_dir,
        fetch_fn=fetch_latest_release,
        available_fn=available_update,
    )
    result: dict[str, object] = {
        "update_available": False,
        "current_version": __version__,
    }

    if error is not None:
        result["error"] = error
        if is_json:
            print(json.dumps(result, indent=2))
        else:
            reason = error.removeprefix("Update check failed: ")
            print(f"Update check failed: {reason}", file=sys.stderr)
        return 1

    if release is None:
        result["latest_version"] = __version__
        if is_json:
            print(json.dumps(result, indent=2))
        else:
            print(
                f"ScanSort is up to date (version {__version__}). No new updates available."
            )
        return 0

    result.update(
        {
            "update_available": True,
            "latest_version": release.version,
            "asset_name": release.asset_name,
            "download_url": release.download_url,
            "size_bytes": release.size_bytes,
            "published_at": release.published_at,
        }
    )
    if is_json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"Update available: version {release.version} (current: {__version__})")
    print(f"Release asset:  {release.asset_name}")
    print(f"Download URL:   {release.download_url}")
    if release.size_bytes:
        print(f"Asset size:     {release.size_bytes:,} bytes")
    return 0
