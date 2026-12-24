"""Unit tests for scansort.ui.memory dialog."""

import contextlib
import json
import sqlite3
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

import pytest

from scansort.classification.memory import MemoryStore, memory_db_path_for
from scansort.core.config import AppConfig
from scansort.core.constants import HISTORY_JSONL_NAME
from scansort.ui.memory import MemoryDialog, open_memory_dialog


@pytest.fixture
def tk_root():
    try:
        root = tk.Tk()
        root.withdraw()
    except tk.TclError:
        pytest.skip("Tkinter display not available")
    yield root
    with contextlib.suppress(tk.TclError):
        root.destroy()


def _make_cfg(tmp_path: Path) -> AppConfig:
    inbox = tmp_path / "Inbox"
    docs = tmp_path / "Docs"
    inbox.mkdir(exist_ok=True)
    docs.mkdir(exist_ok=True)
    return AppConfig(watch_folder=inbox, documents_root=docs)


def _seed(app_dir: Path) -> None:
    store = MemoryStore(memory_db_path_for(app_dir))
    store.index_record(
        {
            "sha256": "a" * 64,
            "status": "SUCCESS",
            "destination_folder": "Finances/Utilities",
            "summary": "Origin Energy bill",
            "timestamp": "2026-09-13T14:00:00",
        }
    )


def test_memory_dialog_lists_examples(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        assert len(dialog._rows) == 1
        assert len(dialog.tree.get_children()) == 1
        dialog.destroy()


def test_memory_dialog_forget_selected(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    notified: list[bool] = []
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(
            master=tk_root, config=cfg, on_changed=lambda: notified.append(True)
        )
        dialog.tree.selection_set("0")
        dialog.forget_selected()
        assert MemoryStore(memory_db_path_for(app_dir)).count() == 0
        assert notified
        dialog.destroy()


def test_memory_dialog_clear_confirmed(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        with patch("tkinter.messagebox.askyesno", return_value=True):
            dialog.clear_all()
        assert MemoryStore(memory_db_path_for(app_dir)).count() == 0
        dialog.destroy()


def test_memory_dialog_rebuild(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    (app_dir / HISTORY_JSONL_NAME).write_text(
        json.dumps(
            {
                "sha256": "b" * 64,
                "status": "SUCCESS",
                "destination_folder": "Health/Dental",
                "summary": "Dental invoice",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = _make_cfg(tmp_path)
    with (
        patch.object(mem_mod, "get_default_app_dir", return_value=app_dir),
        patch.object(mem_mod, "load_config", return_value=cfg),
    ):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        dialog.rebuild_from_history()
        assert MemoryStore(memory_db_path_for(app_dir)).count() == 1
        dialog.destroy()


def test_open_memory_dialog_singleton(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        d1 = open_memory_dialog(config=cfg)
        d2 = open_memory_dialog(config=cfg)
        assert d1 is d2
        d1.destroy()


def test_memory_dialog_invalid_config_falls_back(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    with (
        patch.object(mem_mod, "get_default_app_dir", return_value=app_dir),
        patch("scansort.ui.memory.load_config", side_effect=ValueError("bad")),
    ):
        dialog = MemoryDialog(master=tk_root, config=None)
        assert isinstance(dialog.app_config, AppConfig)
        dialog.destroy()


def test_memory_dialog_on_changed_exception_isolated(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)

    def _boom():
        raise RuntimeError("menu rebuild crashed")

    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg, on_changed=_boom)
        dialog.tree.selection_set("0")
        dialog.forget_selected()
        assert MemoryStore(memory_db_path_for(app_dir)).count() == 0
        dialog.destroy()


def test_memory_dialog_refresh_failure_does_not_crash(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        with patch(
            "scansort.classification.memory.MemoryStore.list_examples",
            side_effect=RuntimeError("locked"),
        ):
            dialog.refresh_examples()
            assert dialog._rows == []
        dialog.destroy()


def test_memory_dialog_forget_without_selection_shows_info(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        with patch("tkinter.messagebox.showinfo") as mock_info:
            dialog.forget_selected()
            mock_info.assert_called_once()
        dialog.destroy()


def test_memory_dialog_forget_error_shows_error(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        dialog.tree.selection_set("0")
        with (
            patch(
                "scansort.classification.memory.MemoryStore.remove",
                side_effect=RuntimeError("db locked"),
            ),
            patch("tkinter.messagebox.showerror") as mock_err,
        ):
            dialog.forget_selected()
            mock_err.assert_called_once()
        dialog.destroy()


def test_memory_dialog_clear_declined_does_nothing(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        with patch("tkinter.messagebox.askyesno", return_value=False):
            dialog.clear_all()
        assert MemoryStore(memory_db_path_for(app_dir)).count() == 1
        dialog.destroy()


def test_memory_dialog_clear_error_shows_error(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    _seed(app_dir)
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        with (
            patch("tkinter.messagebox.askyesno", return_value=True),
            patch(
                "scansort.classification.memory.MemoryStore.clear",
                side_effect=RuntimeError("disk full"),
            ),
            patch("tkinter.messagebox.showerror") as mock_err,
        ):
            dialog.clear_all()
            mock_err.assert_called_once()
        dialog.destroy()


def test_memory_dialog_rebuild_error_shows_error(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    cfg = _make_cfg(tmp_path)
    with (
        patch.object(mem_mod, "get_default_app_dir", return_value=app_dir),
        patch.object(mem_mod, "load_config", return_value=cfg),
    ):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        with (
            patch(
                "scansort.classification.memory.rebuild_memory",
                side_effect=RuntimeError("locked"),
            ),
            patch("tkinter.messagebox.showerror") as mock_err,
        ):
            dialog.rebuild_from_history()
            mock_err.assert_called_once()
        dialog.destroy()


def test_memory_dialog_invalid_selection_returns_none(tk_root, tmp_path: Path):
    import scansort.ui.memory as mem_mod

    app_dir = tmp_path / "appdata"
    app_dir.mkdir()
    cfg = _make_cfg(tmp_path)
    with patch.object(mem_mod, "get_default_app_dir", return_value=app_dir):
        dialog = MemoryDialog(master=tk_root, config=cfg)
        dialog._rows = []
        with patch.object(dialog.tree, "selection", return_value=["99"]):
            assert dialog._selected_sha() is None
        dialog.destroy()


@pytest.fixture
def app_dir(tmp_path: Path, monkeypatch) -> Path:
    """App data folder that the window, its store, and its settings use."""
    folder = tmp_path / "appdata"
    folder.mkdir()
    monkeypatch.setattr("scansort.ui.memory.get_default_app_dir", lambda: folder)
    monkeypatch.setattr("scansort.ui.memory.load_config", lambda: _make_cfg(tmp_path))
    return folder


def _filed(index: int, folder: str = "Finances/Utilities", **fields) -> dict:
    return {
        "sha256": f"{index:064d}",
        "status": "SUCCESS",
        "destination_folder": folder,
        "summary": f"Origin Energy bill {index}",
        "timestamp": "2026-09-13T14:00:00",
    } | fields


def _write_history(app_dir: Path, records: list[dict]) -> Path:
    history = app_dir / HISTORY_JSONL_NAME
    history.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    return history


def test_forget_selected_removes_only_the_selected_example(
    tk_root, tmp_path: Path, app_dir: Path
):
    store = MemoryStore(memory_db_path_for(app_dir))
    for index in range(3):
        store.index_record(_filed(index))
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    selected = dialog._rows[0]["sha256"]
    dialog.tree.selection_set("0")

    dialog.forget_selected()

    left = {row["sha256"] for row in store.list_examples()}
    assert left == {f"{index:064d}" for index in range(3)} - {selected}
    assert len(dialog.tree.get_children()) == 2
    dialog.destroy()


def test_window_lists_the_examples_that_the_search_uses(
    tk_root, tmp_path: Path, app_dir: Path
):
    history = _write_history(
        app_dir,
        [_filed(index, "Old/School") for index in range(30)]
        + [_filed(index) for index in range(30, 280)],
    )
    MemoryStore(memory_db_path_for(app_dir)).backfill_from_history(history)

    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    folders = {row["folder"] for row in dialog._rows}
    assert folders == {"Old/School", "Finances/Utilities"}
    assert dialog.list_note_var.get() == ""

    with patch("scansort.ui.memory.MEMORY_SEARCH_CANDIDATE_LIMIT", 100):
        dialog.refresh_examples()
    assert dialog.list_note_var.get() == "Showing the newest 100 of 280 examples."
    dialog.destroy()


def test_window_shows_learned_times_in_local_time(
    tk_root, tmp_path: Path, app_dir: Path
):
    MemoryStore(memory_db_path_for(app_dir)).index_record(
        _filed(1, timestamp="2026-12-14T21:05:00+00:00")
    )
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    assert dialog.tree.set("0", "learned") == "2026-12-15 08:05"
    dialog.destroy()


def test_failed_storage_actions_are_shown(tk_root, tmp_path: Path, app_dir: Path):
    history = _write_history(app_dir, [_filed(1), _filed(2)])
    db_path = memory_db_path_for(app_dir)
    store = MemoryStore(db_path)
    store.backfill_from_history(history)
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    dialog.tree.selection_set("0")

    other_process = sqlite3.connect(db_path, isolation_level=None)
    with patch("tkinter.messagebox.showerror") as show_error:
        other_process.execute("BEGIN IMMEDIATE")
        dialog.forget_selected()
        other_process.execute("ROLLBACK")
        other_process.close()
        assert show_error.call_count == 1

        with (
            patch("tkinter.messagebox.askyesno", return_value=True),
            patch.object(Path, "unlink", side_effect=PermissionError("in use")),
        ):
            dialog.clear_all()
        assert show_error.call_count == 2

        with patch(
            "scansort.classification.memory.iter_lines_reversed",
            side_effect=PermissionError("in use"),
        ):
            dialog.rebuild_from_history()
        assert show_error.call_count == 3
        assert "were kept" in show_error.call_args.args[1]

    assert store.count() == 2
    dialog.destroy()


def test_failed_rebuild_of_a_damaged_store_does_not_claim_kept_examples(
    tk_root, tmp_path: Path, app_dir: Path
):
    """A damaged store is cleared before the second attempt, which fails here."""
    _seed(app_dir)
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    assert len(dialog._rows) == 1
    with (
        patch.object(
            MemoryStore,
            "backfill_from_history",
            side_effect=[sqlite3.DatabaseError("malformed"), OSError("disk full")],
        ),
        patch("tkinter.messagebox.showerror") as show_error,
    ):
        dialog.rebuild_from_history()

    assert show_error.call_args.args[1] == "Could not rebuild memory: disk full"
    assert dialog.tree.get_children() == ()
    dialog.destroy()


def test_rebuild_without_history_says_that_the_examples_were_kept(
    tk_root, tmp_path: Path, app_dir: Path
):
    _seed(app_dir)
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    with patch("tkinter.messagebox.showinfo") as show_info:
        dialog.rebuild_from_history()
    assert "were kept" in show_info.call_args.args[1]
    assert len(dialog._rows) == 1
    dialog.destroy()


def test_rebuild_is_refused_while_memory_is_turned_off(
    tk_root, tmp_path: Path, app_dir: Path, monkeypatch
):
    _write_history(app_dir, [_filed(1)])
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    # Turned off in Settings while the window is open.
    turned_off = _make_cfg(tmp_path).model_copy(update={"rag_memory_enabled": False})
    monkeypatch.setattr("scansort.ui.memory.load_config", lambda: turned_off)

    with patch("tkinter.messagebox.showinfo") as show_info:
        dialog.rebuild_from_history()

    assert "turned off" in show_info.call_args.args[1]
    assert not (app_dir / "vectors").exists()
    dialog.destroy()


def test_forgotten_example_is_not_learned_again(tk_root, tmp_path: Path, app_dir: Path):
    """The next scan must not read the last example from the history once more."""
    _write_history(app_dir, [_filed(0)])
    store = MemoryStore(memory_db_path_for(app_dir))
    store.index_record(_filed(0))
    assert store.needs_backfill()
    dialog = MemoryDialog(master=tk_root, config=_make_cfg(tmp_path))
    dialog.tree.selection_set("0")

    dialog.forget_selected()

    assert store.count() == 0
    assert not store.needs_backfill()
    dialog.destroy()
