"""Unit tests for scansort.ui.review module."""

import contextlib
import gc
import hashlib
import json
import tkinter as tk
import weakref
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pypdf import PdfWriter

from scansort.core.config import AppConfig
from scansort.pipeline.review import ReviewItem
from scansort.ui.review import (
    ReviewDialog,
    apply_settings_to_open_review,
    open_review_dialog,
)


@pytest.fixture
def tk_root():
    """Create a headless root Tkinter instance and destroy it after test."""
    try:
        root = tk.Tk()
        root.withdraw()
    except tk.TclError:
        pytest.skip("Tkinter display not available")
    yield root
    with contextlib.suppress(tk.TclError):
        root.destroy()


def _create_dummy_pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with open(path, "wb") as f:
        writer.write(f)
    return path


def test_review_dialog_empty_queue(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    dialog = ReviewDialog(master=tk_root, config=cfg)
    assert len(dialog.queue) == 0
    dialog.destroy()


def test_review_dialog_populated_and_navigation(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf1 = _create_dummy_pdf(review_dir / "260815_Doc1.pdf")
    pdf2 = _create_dummy_pdf(review_dir / "260816_Doc2.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")

    item1 = ReviewItem(
        file_path=pdf1,
        filename=pdf1.name,
        file_size_bytes=1024,
        modified_time=1000.0,
        summary="Doc 1 summary",
        suggested_folder="Health/Dental",
        confidence=0.6,
        document_date="260815",
        description="Doc1",
    )
    item2 = ReviewItem(
        file_path=pdf2,
        filename=pdf2.name,
        file_size_bytes=2048,
        modified_time=2000.0,
        summary="Doc 2 summary",
        suggested_folder="Utilities/Power",
        confidence=0.55,
        document_date="260816",
        description="Doc2",
    )

    with patch("scansort.ui.review.get_review_queue", return_value=[item1, item2]):
        dialog = ReviewDialog(master=tk_root, config=cfg)

        assert len(dialog.queue) == 2
        assert dialog._current_index == 0
        assert dialog.desc_var.get() == "Doc1"
        assert dialog.date_var.get() == "260815"

        # Apply suggestion
        dialog._use_suggestion()
        assert dialog.folder_var.get() == "Health/Dental"

        # Navigate next
        dialog._next_item()
        assert dialog._current_index == 1
        assert dialog.desc_var.get() == "Doc2"

        # Navigate previous
        dialog._prev_item()
        assert dialog._current_index == 0

        dialog.destroy()


def test_review_dialog_file_action(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "260815_Bill.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    item = ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=1024,
        modified_time=1000.0,
        summary="Electricity bill",
        suggested_folder="Utilities/Electricity",
        confidence=0.65,
        document_date="260815",
        description="Bill",
    )

    filed_calls = []

    def _on_filed(dest):
        filed_calls.append(dest)

    with patch("scansort.ui.review.get_review_queue", side_effect=[[item], []]):
        dialog = ReviewDialog(master=tk_root, config=cfg, on_filed=_on_filed)
        dialog.folder_var.set("Utilities/Electricity")
        dialog.hint_var.set(False)  # disable hint for this test

        dialog._file_current_item()

        assert len(filed_calls) == 1
        assert len(dialog.queue) == 0
        dialog.destroy()


def _review_item_for_toast(tmp_path: Path, docs: Path, pdf: Path) -> ReviewItem:
    return ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=1024,
        modified_time=1000.0,
        summary="Electricity bill",
        suggested_folder="Utilities/Electricity",
        confidence=0.65,
        document_date="260815",
        description="Bill",
    )


def test_review_toast_mentions_memory_when_enabled(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "260815_Bill.pdf")
    cfg = AppConfig(
        documents_root=docs, fallback_folder="_Review_Needed", rag_memory_enabled=True
    )
    item = _review_item_for_toast(tmp_path, docs, pdf)
    dest = docs / "Utilities" / "Electricity" / "260815_Bill.pdf"

    def _filed(**kwargs):
        kwargs["on_indexed"](True)
        return dest

    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("scansort.ui.review.file_reviewed_item", side_effect=_filed),
        patch("scansort.ui.review.show_toast") as mock_toast,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog.folder_var.set("Utilities/Electricity")
        dialog.hint_var.set(False)
        dialog._file_current_item()
        assert "remembered for future documents" in mock_toast.call_args.args[1]
        dialog.destroy()


def test_review_toast_omits_memory_when_not_indexed(tk_root, tmp_path: Path):
    """Memory enabled but the record was ineligible: no false claim."""
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "260815_Bill.pdf")
    cfg = AppConfig(
        documents_root=docs, fallback_folder="_Review_Needed", rag_memory_enabled=True
    )
    item = _review_item_for_toast(tmp_path, docs, pdf)
    dest = docs / "Utilities" / "Electricity" / "260815_Bill.pdf"

    def _filed(**kwargs):
        kwargs["on_indexed"](False)
        return dest

    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("scansort.ui.review.file_reviewed_item", side_effect=_filed),
        patch("scansort.ui.review.show_toast") as mock_toast,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog.folder_var.set("Utilities/Electricity")
        dialog.hint_var.set(False)
        dialog._file_current_item()
        assert "remembered" not in mock_toast.call_args.args[1]
        dialog.destroy()


def test_review_toast_unchanged_when_disabled(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "260815_Bill.pdf")
    cfg = AppConfig(
        documents_root=docs, fallback_folder="_Review_Needed", rag_memory_enabled=False
    )
    item = _review_item_for_toast(tmp_path, docs, pdf)
    dest = docs / "Utilities" / "Electricity" / "260815_Bill.pdf"
    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("scansort.ui.review.file_reviewed_item", return_value=dest),
        patch("scansort.ui.review.show_toast") as mock_toast,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog.folder_var.set("Utilities/Electricity")
        dialog.hint_var.set(False)
        dialog._file_current_item()
        assert "remembered" not in mock_toast.call_args.args[1]
        dialog.destroy()


@pytest.mark.parametrize("unlocked", [True, False])
def test_review_toast_names_removed_restrictions(
    tk_root, tmp_path: Path, unlocked: bool
):
    docs = tmp_path / "Documents"
    pdf = _create_dummy_pdf(docs / "_Review_Needed" / "260815_Bill.pdf")
    item = _review_item_for_toast(tmp_path, docs, pdf)

    def _filed(**kwargs):
        kwargs["item"].unlocked = unlocked
        return docs / "Utilities" / "260815_Bill.pdf"

    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("scansort.ui.review.file_reviewed_item", side_effect=_filed),
        patch("scansort.ui.review.show_toast") as mock_toast,
    ):
        dialog = ReviewDialog(master=tk_root, config=AppConfig(documents_root=docs))
        dialog.folder_var.set("utilities")
        dialog._file_current_item()

    text = "Filed '260815_Bill.pdf' into 'Utilities'."
    if unlocked:
        text += "\nCopy and print restrictions removed."
    mock_toast.assert_called_once_with("ScanSort", text)
    dialog.destroy()


def test_review_dialog_dismiss_action(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "junk.pdf")

    cfg = AppConfig(documents_root=docs, fallback_folder="_Review_Needed")
    item = ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=1024,
        modified_time=1000.0,
    )

    with patch("scansort.ui.review.get_review_queue", side_effect=[[item], []]):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog._dismiss_current_item(confirm=False)

        assert not pdf.exists()
        assert len(dialog.queue) == 0
        dialog.destroy()


def test_open_review_dialog_singleton(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    docs.mkdir()
    cfg = AppConfig(documents_root=docs)

    d1 = open_review_dialog(config=cfg)
    d2 = open_review_dialog(config=cfg)
    assert d1 is d2
    d1.destroy()


def test_review_dialog_open_in_viewer(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "scan.pdf")
    cfg = AppConfig(documents_root=docs)

    item = ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=1024,
        modified_time=1000.0,
    )
    opened = []
    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch(
            "scansort.ui.review.open_in_file_manager",
            lambda p: (opened.append(p), True)[1],
        ),
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog._open_in_viewer()
        assert len(opened) == 1
        dialog.destroy()


def test_review_dialog_empty_folder_warning(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=tmp_path / "file.pdf",
        filename="file.pdf",
        file_size_bytes=100,
        modified_time=100.0,
    )
    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("tkinter.messagebox.showwarning") as mock_warn,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog.folder_var.set("")
        dialog._file_current_item()
        mock_warn.assert_called_once()
        dialog.destroy()


def test_review_dialog_dismiss_cancelled(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=tmp_path / "file.pdf",
        filename="file.pdf",
        file_size_bytes=100,
        modified_time=100.0,
    )
    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("tkinter.messagebox.askyesno", return_value=False),
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog._dismiss_current_item(confirm=True)
        assert len(dialog.queue) == 1
        dialog.destroy()


def test_review_dialog_mainloop_safe(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    with (
        patch("scansort.ui.review.get_review_queue", return_value=[]),
        patch.object(tk.Toplevel, "mainloop") as mock_base_mainloop,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog.mainloop()
        mock_base_mainloop.assert_called_once()
        dialog.destroy()


def test_review_dialog_empty_queue_frame_cleanup(tk_root, tmp_path: Path):
    from tkinter import ttk

    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    with patch("scansort.ui.review.get_review_queue", return_value=[]):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        frames = [c for c in dialog.winfo_children() if isinstance(c, ttk.Frame)]
        assert len(frames) == 1
        # Calling _load_current_item again should not leave an orphaned frame
        dialog._load_current_item()
        frames_after = [c for c in dialog.winfo_children() if isinstance(c, ttk.Frame)]
        assert len(frames_after) == 1
        dialog.destroy()


def test_review_dialog_on_filed_callback_exception_isolation(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=tmp_path / "file.pdf",
        filename="file.pdf",
        file_size_bytes=100,
        modified_time=100.0,
    )

    def _failing_callback(_dest):
        raise RuntimeError("Tray menu rebuild crashed")

    with (
        patch("scansort.ui.review.get_review_queue", side_effect=[[item], []]),
        patch(
            "scansort.ui.review.file_reviewed_item",
            return_value=docs / "Finance" / "dest.pdf",
        ),
        patch("scansort.ui.review.show_toast"),
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg, on_filed=_failing_callback)
        dialog.folder_var.set("Finance")
        dialog._file_current_item()
        assert len(dialog.queue) == 0
        dialog.destroy()


def test_review_dialog_dismiss_oserror_handled(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=tmp_path / "file.pdf",
        filename="file.pdf",
        file_size_bytes=100,
        modified_time=100.0,
    )

    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("tkinter.messagebox.askyesno", return_value=True),
        patch(
            "scansort.ui.review.dismiss_review_item",
            side_effect=OSError("Permission denied"),
        ),
        patch("tkinter.messagebox.showerror") as mock_err,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog._dismiss_current_item(confirm=True)
        mock_err.assert_called_once()
        assert len(dialog.queue) == 1
        dialog.destroy()


def test_review_dialog_open_in_viewer_failure_warns(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    review_dir = docs / "_Review_Needed"
    review_dir.mkdir(parents=True)
    pdf = _create_dummy_pdf(review_dir / "scan.pdf")
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=pdf,
        filename=pdf.name,
        file_size_bytes=1024,
        modified_time=1000.0,
    )
    with (
        patch("scansort.ui.review.get_review_queue", return_value=[item]),
        patch("scansort.ui.review.open_in_file_manager", return_value=False),
        patch("scansort.ui.review.messagebox.showwarning") as mock_warn,
    ):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        dialog._open_in_viewer()
    mock_warn.assert_called_once()


def test_review_dialog_shows_calibration_explainer(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=tmp_path / "file.pdf",
        filename="file.pdf",
        file_size_bytes=100,
        modified_time=100.0,
        routing_rationale="Confidence 0.65 below 0.75 calibrated threshold for 'X'",
        suggested_folder="Finances/Utilities",
    )
    with patch("scansort.ui.review.get_review_queue", return_value=[item]):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        assert "higher confidence because past filings" in dialog.reasoning_var.get()
        dialog.destroy()


def test_review_dialog_omits_explainer_without_calibration(tk_root, tmp_path: Path):
    docs = tmp_path / "Documents"
    cfg = AppConfig(documents_root=docs)
    item = ReviewItem(
        file_path=tmp_path / "file.pdf",
        filename="file.pdf",
        file_size_bytes=100,
        modified_time=100.0,
        routing_rationale="Matched discovered taxonomy folder",
    )
    with patch("scansort.ui.review.get_review_queue", return_value=[item]):
        dialog = ReviewDialog(master=tk_root, config=cfg)
        assert "higher confidence" not in dialog.reasoning_var.get()
        dialog.destroy()


class _Review:
    """Review windows on a real documents folder and an app folder with a history."""

    def __init__(self, root: tk.Tk, tmp_path: Path) -> None:
        self.root = root
        self.docs = tmp_path / "Documents"
        self.folder = self.docs / "_Review_Needed"
        self.folder.mkdir(parents=True)
        self.config = AppConfig(documents_root=self.docs)
        self.app_dir = tmp_path / "app_dir"
        self.app_dir.mkdir()

    def add(self, name: str, **row) -> Path:
        """Put a document in the review folder, with a history row if any is given."""
        path = self.folder / name
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_metadata({"/Title": name})  # no two documents are identical
        writer.write(path)
        if row:
            self.log(path, **row)
        return path

    def log(self, path: Path, **row) -> None:
        entry = {"new_filename": path.name, "destination_path": str(path), **row}
        with open(self.app_dir / "history.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    def open(self) -> ReviewDialog:
        return ReviewDialog(master=self.root, config=self.config)

    def hints(self) -> dict:
        path = self.app_dir / "folder_hints.json"
        return json.loads(path.read_text("utf-8-sig")) if path.exists() else {}


@pytest.fixture
def review(tk_root, tmp_path: Path, monkeypatch) -> _Review:
    review = _Review(tk_root, tmp_path)
    for module in ("scansort.pipeline.review", "scansort.classification.hints"):
        monkeypatch.setattr(f"{module}.get_default_app_dir", lambda: review.app_dir)
    return review


def _texts(widget: tk.Misc) -> str:
    """Return the texts of all labels below *widget*."""
    own = str(widget.cget("text")) if widget.winfo_class() == "TLabel" else ""
    return " ".join([own, *map(_texts, widget.winfo_children())]).strip()


def _form(dialog: ReviewDialog) -> tuple:
    return (
        dialog.folder_var.get(),
        dialog.date_var.get(),
        dialog.desc_var.get(),
        dialog.hint_kw_var.get(),
        dialog.hint_var.get(),
    )


def test_review_form_works_while_another_window_is_open(review):
    """Every ScanSort window has its own Tk root; the first one is the default."""
    review.add("260815_Letter.pdf", suggested_folder="Finances")
    review.root = tk.Tk()
    try:
        dialog = review.open()
        assert dialog.folder_combo.get() == "Finances"
        dialog.folder_combo.set("Medical/Dental")

        dialog._file_current_item()

        assert (review.docs / "Medical" / "Dental" / "260815_Letter.pdf").exists()
    finally:
        review.root.destroy()


def test_reopening_review_reloads_the_list_and_keeps_the_form(review):
    dialog = open_review_dialog(review.config)
    try:
        assert dialog.queue == []
        review.add("260815_First.pdf")
        assert open_review_dialog(review.config) is dialog
        dialog.update()
        assert [i.filename for i in dialog.queue] == ["260815_First.pdf"]
        assert dialog.desc_var.get() == "First"

        dialog.folder_var.set("Typed Folder")
        review.add("260816_Second.pdf")
        open_review_dialog(review.config)
        dialog.update()
        assert len(dialog.queue) == 2
        assert dialog.queue[dialog._current_index].filename == "260815_First.pdf"
        assert dialog.folder_var.get() == "Typed Folder"
    finally:
        dialog.destroy()


def test_reload_takes_over_a_row_that_was_written_after_the_listing(review):
    """The pipeline moves a scan into the review folder before it logs the row."""
    pdf = review.add("260815_Letter.pdf")
    dialog = review.open()
    dialog.folder_var.set("Typed Folder")
    review.log(
        pdf,
        sha256="a" * 64,
        suggested_folder="Health",
        summary="Letter of the dentist",
        confidence=0.57,
    )

    dialog.reload_queue()

    assert dialog.queue[0].sha256 == "a" * 64
    assert "Letter of the dentist" in dialog.summary_var.get()
    assert "Confidence: 57%" in dialog.diagnosis_var.get()
    assert dialog.folder_var.get() == "Typed Folder"
    dialog.sugg_btn.invoke()
    assert dialog.folder_var.get() == "Health"


def test_open_review_window_takes_over_changed_settings(review):
    """Settings can be saved while the Review window is open."""
    first = review.add("260815_Letter.pdf", suggested_folder="Finances")
    dialog = open_review_dialog(review.config)
    try:
        dialog.withdraw()
        dialog.folder_var.set("Typed Folder")
        dry_run = review.config.model_copy(update={"dry_run": True})
        apply_settings_to_open_review(dry_run)
        dialog.update()
        with (
            patch("scansort.ui.review.messagebox.askyesno", return_value=True),
            patch("scansort.ui.review.messagebox.showinfo") as mock_info,
        ):
            dialog._dismiss_current_item()
            dialog._file_current_item()
        mock_info.assert_called_once()
        assert first.exists()
        assert dialog.folder_var.get() == "Typed Folder"

        # Dry run is switched off, and another Documents folder is chosen.
        review.docs = review.docs.with_name("Other")
        review.folder = review.docs / "_Review_Needed"
        review.folder.mkdir(parents=True)
        (review.docs / "Health").mkdir()
        second = review.add("260816_Scan.pdf", suggested_folder="Health")
        other = review.config.model_copy(update={"documents_root": review.docs})
        with patch("scansort.ui.review.bring_to_front", return_value=True):
            assert open_review_dialog(other) is dialog
        dialog.update()
        assert [i.filename for i in dialog.queue] == ["260816_Scan.pdf"]
        assert dialog.folder_combo["values"] == ("Health",)
        dialog._file_current_item()
        assert not second.exists()
        assert (review.docs / "Health" / "260816_Scan.pdf").exists()
    finally:
        dialog.destroy()


@pytest.fixture
def ask(review):
    """Review of a duplicate; ``ask(changes, answer)`` changes Settings meanwhile."""
    content = review.add("260815_Letter.pdf").read_bytes()
    filed = review.docs / "Health" / "260815_Letter.pdf"
    filed.parent.mkdir()
    filed.write_bytes(content)
    review.log(filed, sha256=hashlib.sha256(content).hexdigest(), status="SUCCESS")
    dialog = review.open()
    dialog.folder_var.set("Health")

    def _ask(changes: dict, answer: bool):
        def _answer(*_args, **_kwargs) -> bool:
            dialog.reload_queue(review.config.model_copy(update=changes))
            return answer

        return patch("scansort.ui.review.messagebox.askyesno", side_effect=_answer)

    with (
        patch("scansort.ui.review.messagebox.showinfo") as _ask.info,
        patch("scansort.ui.review.messagebox.showerror") as _ask.error,
        patch("scansort.ui.review.show_toast") as _ask.toast,
    ):
        _ask.dialog = dialog
        yield _ask


@pytest.mark.parametrize("action", ["_dismiss_current_item", "_file_current_item"])
def test_dry_run_switched_on_during_a_question_is_respected(review, ask, action: str):
    with ask({"dry_run": True}, answer=True) as question:
        getattr(ask.dialog, action)()

    question.assert_called_once()
    (refusal,) = ask.info.call_args_list + ask.error.call_args_list
    assert "Dry-Run Mode is on. No files were changed." in refusal.args[1]
    assert (review.folder / "260815_Letter.pdf").exists()


def test_documents_folder_changed_during_a_question_does_not_confuse_the_answer(
    review, ask
):
    other = review.docs.with_name("Other")
    other.mkdir()
    with ask({"documents_root": other}, answer=False):
        ask.dialog._file_current_item()
    assert ask.toast.call_args.args[1] == (
        "Duplicate '260815_Letter.pdf' moved to the Duplicates folder."
    )

    second = review.add("260816_Scan.pdf")
    ask.dialog.reload_queue(review.config)
    with ask({"documents_root": other}, answer=True):
        ask.dialog._dismiss_current_item()
    ask.error.assert_not_called()
    assert not second.exists()


def test_retry_after_a_reload_still_names_the_removed_restrictions(review):
    """The failed attempt has already rewritten the PDF."""
    path = review.folder / "260815_Statement.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.encrypt(user_password="", owner_password="owner")
    writer.write(path)
    dialog = review.open()
    dialog.folder_var.set("Finances")

    with (
        patch("scansort.pipeline.review.move_into", side_effect=OSError("disk full")),
        patch("scansort.ui.review.messagebox.showerror"),
    ):
        dialog._file_current_item()
    dialog.reload_queue()
    with patch("scansort.ui.review.show_toast") as toast:
        dialog._file_current_item()

    assert "Copy and print restrictions removed." in toast.call_args.args[1]


def test_empty_review_window_takes_over_another_documents_folder(review):
    dialog = open_review_dialog(review.config)
    try:
        dialog.withdraw()
        offline = review.docs.with_name("Offline")
        apply_settings_to_open_review(
            review.config.model_copy(update={"documents_root": offline})
        )
        dialog.update()
        assert str(offline) in _texts(dialog)
    finally:
        dialog.destroy()


def test_closed_review_window_does_not_stay_in_memory(review):
    review.add("260815_Letter.pdf")
    dialog = review.open()
    closed = weakref.ref(dialog)

    dialog.destroy()
    del dialog
    gc.collect()

    assert closed() is None


def test_reload_does_not_keep_the_form_for_another_document(review):
    listed = review.add("260815_Letter.pdf")
    dialog = review.open()
    dialog.folder_var.set("Junk")
    listed.unlink()
    listed.write_bytes(b"%PDF-1.4 a document that the user has not seen")

    dialog.reload_queue()

    assert dialog.folder_var.get() == ""


def test_double_click_files_only_the_document_on_screen(review):
    for name in ("260815_A.pdf", "260816_B.pdf", "260817_C.pdf"):
        review.add(name, suggested_folder="Finances")
    dialog = review.open()
    dialog.update()

    for event in ("<ButtonPress-1>", "<ButtonRelease-1>") * 2:
        dialog.btn_file.event_generate(event, x=5, y=5, when="tail")
    dialog.update()
    assert len(dialog.queue) == 2

    # After a moment the button works again.
    dialog.after(600, dialog.quit)
    dialog.mainloop()
    dialog.btn_file.invoke()
    assert len(dialog.queue) == 1


def test_file_button_works_again_after_an_error(review):
    review.add("260815_A.pdf")
    dialog = review.open()
    dialog.folder_var.set("Finances")
    dialog.date_var.set("01/09/2026")

    dialog.btn_file.invoke()

    assert dialog.btn_file.instate(["disabled"])
    dialog.after(600, dialog.quit)
    dialog.mainloop()
    assert dialog.btn_file.instate(["!disabled"])
    assert len(dialog.queue) == 1


def test_typed_values_are_kept_while_another_document_is_shown(review):
    for name in ("260815_Letter.pdf", "260816_Contract.pdf"):
        review.add(name, suggested_folder="Finances", summary=f"About {name}")
    dialog = review.open()
    first = dialog.queue[0]
    dialog.folder_var.set("Insurance")
    dialog.date_var.set("260930")
    dialog.desc_var.set("Claim Form")
    dialog.hint_kw_var.set("crown claim")
    dialog.hint_var.set(False)
    typed = _form(dialog)

    dialog._next_item()
    second = dialog.queue[1]
    assert _form(dialog)[:3] == ("Finances", second.document_date, second.description)
    dialog._prev_item()

    assert _form(dialog) == typed
    dialog._use_suggestion()
    assert dialog.folder_var.get() == first.suggested_folder


def test_review_goes_on_with_scans_that_arrived_meanwhile(review):
    review.add("260815_A.pdf", suggested_folder="Finances")
    dialog = review.open()
    review.add("260816_B.pdf")
    review.add("260817_C.pdf")

    dialog._file_current_item()

    names = {i.filename for i in dialog.queue}
    assert names == {"260816_B.pdf", "260817_C.pdf"}
    assert "Item 1 of 2" in dialog.header_var.get()


def test_review_does_not_offer_a_filed_image_again(review, sample_jpeg_bytes: bytes):
    images = [review.folder / f"26081{n}_Photo.jpg" for n in (5, 6)]
    for n, image in enumerate(images):
        image.write_bytes(sample_jpeg_bytes + bytes([n]))
    dialog = review.open()

    with patch("scansort.pipeline.review._remove_leftover"):
        for _ in images:
            dialog.folder_var.set("Photos")
            dialog._file_current_item()

    assert all(image.exists() for image in images)
    assert dialog.queue == []


def test_review_names_an_unreachable_documents_folder(review):
    review.docs.rename(review.docs.with_name("Offline"))
    text = _texts(review.open())
    assert "The Documents folder cannot be reached." in text
    assert "have been organized" not in text


def test_dismissal_reports_the_document_to_the_tray(review):
    path = review.add("260815_A.pdf")
    dialog = review.open()
    left_queue = MagicMock(side_effect=RuntimeError("the tray is gone"))
    dialog.on_filed = left_queue

    dialog._dismiss_current_item(confirm=False)

    left_queue.assert_called_once_with(path)
    assert not path.exists()
    assert dialog.queue == []  # an error of the tray is not one of the dismissal


def test_refused_dismissal_is_shown_and_keeps_the_document(review):
    review.add("260815_A.pdf")
    dialog = review.open()
    dialog.on_filed = MagicMock()

    with (
        patch(
            "scansort.ui.review.dismiss_review_item",
            side_effect=ValueError("outside the review folder"),
        ),
        patch("tkinter.messagebox.showerror") as mock_error,
    ):
        dialog._dismiss_current_item(confirm=False)

    assert "outside the review folder" in mock_error.call_args.args[1]
    assert [i.filename for i in dialog.queue] == ["260815_A.pdf"]
    dialog.on_filed.assert_not_called()


def test_skip_is_offered_only_while_another_document_follows(review):
    review.add("260815_A.pdf")
    review.add("260816_B.pdf")
    dialog = review.open()
    assert dialog.btn_skip.instate(["!disabled"])
    dialog.btn_skip.invoke()
    assert dialog.btn_skip.instate(["disabled"])

    dialog.folder_var.set("Finances")
    dialog._file_current_item()
    assert len(dialog.queue) == 1
    assert dialog.btn_skip.instate(["disabled"])


def test_review_does_not_save_a_placeholder_or_replaced_title_as_hint(review):
    review.add("260815_Scan1.pdf", status="FAILED")
    dialog = review.open()
    dialog.folder_var.set("Health")
    dialog._file_current_item()
    assert review.hints() == {}

    review.add("260815_Dental_Invoice.pdf", status="FAILED")
    dialog = review.open()
    dialog.folder_var.set("Utilities")
    dialog.desc_var.set("Sydney Water Bill")
    dialog._file_current_item()
    assert review.hints() == {"Utilities": ["sydney water bill"]}


def test_unticked_hint_stays_unticked_while_the_description_is_edited(review):
    review.add("260815_Dental_Invoice.pdf", suggested_folder="Health")
    review.add("260814_Other.pdf", suggested_folder="Health")
    dialog = review.open()
    first = dialog.queue[0].filename
    dialog.chk_hint.invoke()
    # Whoever selects all and types empties the field first.
    for text in ("", "D", "Dental Crown"):
        dialog.desc_var.set(text)
    assert dialog.hint_var.get() is False

    dialog._next_item()
    assert dialog.hint_var.get() is True
    dialog._prev_item()
    dialog.desc_var.set("Dental Crown Invoice")
    dialog._file_current_item()
    assert first not in [i.filename for i in dialog.queue]
    assert review.hints() == {}

    dialog.chk_hint.invoke()
    dialog.desc_var.set("")
    assert dialog.hint_var.get() is False
    dialog.chk_hint.invoke()
    dialog.desc_var.set("Letter")
    assert dialog.hint_var.get() is True


def test_review_rounds_the_confidence(review):
    review.add("260815_Letter.pdf", confidence=0.57)
    assert "Confidence: 57%" in review.open().diagnosis_var.get()


def test_nothing_is_filed_or_deleted_in_dry_run_mode(review):
    pdf = review.add("260815_Letter.pdf", suggested_folder="Finances")
    before = pdf.read_bytes()
    review.config = review.config.model_copy(update={"dry_run": True})
    dialog = review.open()

    with (
        patch("scansort.ui.review.messagebox.askyesno", return_value=True) as ask,
        patch("scansort.ui.review.messagebox.showinfo") as info,
        patch("scansort.ui.review.messagebox.showerror") as error,
    ):
        dialog.btn_file.invoke()
        dialog._dismiss_current_item()

    ask.assert_not_called()
    refusal = "Dry-Run Mode is on. No files were changed."
    assert refusal in error.call_args.args[1]
    assert info.call_args.args[1] == refusal
    assert pdf.read_bytes() == before
    assert not (review.docs / "Finances").exists()
    assert len(dialog.queue) == 1


def test_folder_that_differs_only_in_an_invisible_blank_is_used_exactly(review):
    for name in ("Tax", "\u00a0Tax"):
        (review.docs / name).mkdir()
    review.add("260815_Letter.pdf", suggested_folder="\u00a0Tax")
    dialog = review.open()
    dialog.btn_file.invoke()
    assert (review.docs / "\u00a0Tax" / "260815_Letter.pdf").exists()
