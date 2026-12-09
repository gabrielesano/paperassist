"""Tests for LibraryDialog PDF export, drag-and-drop import, and button layout."""
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    from PySide6.QtWidgets import QApplication, QFileDialog

    from paperassist.native.library_dialog import LibraryDialog
    from paperassist.workspace import Workspace


def _mime_for_paths(*paths: Path) -> QMimeData:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths])
    return mime


@needs_qt
class LibraryExportAndDropsTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.workspace = Workspace(self.dir / "library")
        self.addCleanup(self.workspace.close)
        self.pdf_a = make_pdf(self.dir / "alpha.pdf", pages=1)
        self.pdf_b = make_pdf(self.dir / "beta.pdf", pages=2)
        self.doc_a = self.workspace.library.import_stream(io.BytesIO(self.pdf_a.read_bytes()), "alpha.pdf")
        self.doc_b = self.workspace.library.import_stream(io.BytesIO(self.pdf_b.read_bytes()), "beta.pdf")
        self.export_dir = self.dir / "exports"
        self.export_dir.mkdir()

    def _open_dialog(self, size=(960, 600)) -> LibraryDialog:
        dialog = LibraryDialog(self.workspace)
        dialog.resize(*size)
        dialog.show()
        self.addCleanup(dialog.close)
        self.addCleanup(dialog.deleteLater)
        QApplication.processEvents()
        return dialog

    def test_export_button_exports_selected_paper_and_handles_errors(self):
        annotated = self.pdf_a.read_bytes() + b"\n% saved annotation\n"
        self.workspace.library.save_pdf(self.doc_a["id"], annotated, 0)

        dialog = self._open_dialog()
        self.assertFalse(dialog.export_button.isEnabled())

        # Select both items -> export disabled (only enabled for single selection).
        dialog.table.selectAll()
        QApplication.processEvents()
        self.assertFalse(dialog.export_button.isEnabled())

        # Select only doc_a -> export enabled.
        dialog.table.clearSelection()
        for idx in range(dialog.table.topLevelItemCount()):
            item = dialog.table.topLevelItem(idx)
            if item.data(0, Qt.UserRole) == self.doc_a["id"]:
                item.setSelected(True)
                dialog.table.setCurrentItem(item)
                break
        QApplication.processEvents()
        self.assertTrue(dialog.export_button.isEnabled())

        # Missing .pdf suffix is appended automatically.
        target_no_ext = self.export_dir / "exported_alpha"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target_no_ext), "PDF (*.pdf)")):
            dialog.export_button.click()
        expected = self.export_dir / "exported_alpha.pdf"
        self.assertTrue(expected.is_file())
        self.assertEqual(expected.read_bytes(), annotated)
        self.assertEqual(dialog.message.text(), "Exported exported_alpha.pdf.")

        # Target inside the library folder surfaces an error message.
        inside = self.workspace.data_dir / "bad.pdf"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(inside), "PDF (*.pdf)")):
            dialog.export_button.click()
        self.assertIn("Could not export PDF:", dialog.message.text())
        self.assertEqual(dialog.message.property("tone"), "error")
        self.assertFalse(inside.exists())

    def test_drag_and_drop_stages_pdfs_and_folders_and_ignores_while_busy(self):
        dialog = self._open_dialog()
        drop_folder = self.dir / "incoming"
        drop_folder.mkdir()
        dropped_pdf = make_pdf(self.dir / "dropped.pdf", pages=3)
        folder_pdf = make_pdf(drop_folder / "nested.pdf", pages=4)
        txt_file = self.dir / "notes.txt"
        txt_file.write_text("not a pdf", encoding="utf-8")

        # Non-PDF file is rejected on drag enter.
        bad_mime = _mime_for_paths(txt_file)
        bad_enter = QDragEnterEvent(QPoint(20, 20), Qt.CopyAction, bad_mime, Qt.LeftButton, Qt.NoModifier)
        dialog.dragEnterEvent(bad_enter)
        self.assertFalse(bad_enter.isAccepted())

        # PDF file + folder is accepted and stages select_import.
        mime = _mime_for_paths(dropped_pdf, drop_folder, txt_file)
        enter = QDragEnterEvent(QPoint(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        dialog.dragEnterEvent(enter)
        self.assertTrue(enter.isAccepted())

        drop = QDropEvent(QPointF(20, 20), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        dialog.dropEvent(drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(dialog.pending, [str(dropped_pdf), str(drop_folder)])
        self.assertIn("2 PDFs", dialog.estimate.text())
        self.assertFalse(dialog.export_button.isEnabled())
        self.assertTrue(folder_pdf.is_file())

        # Drops are rejected while a job watcher is active.
        dialog._discard_selection()
        dialog.watcher = object()
        busy_mime = _mime_for_paths(dropped_pdf)
        busy_enter = QDragEnterEvent(QPoint(20, 20), Qt.CopyAction, busy_mime, Qt.LeftButton, Qt.NoModifier)
        dialog.dragEnterEvent(busy_enter)
        self.assertFalse(busy_enter.isAccepted())
        busy_drop = QDropEvent(QPointF(20, 20), Qt.CopyAction, busy_mime, Qt.LeftButton, Qt.NoModifier)
        dialog.dropEvent(busy_drop)
        self.assertFalse(busy_drop.isAccepted())
        self.assertEqual(dialog.pending, [])
        dialog.watcher = None

    def test_dialog_buttons_fit_without_clipping(self):
        # Create a superseded revision so compact_button is visible too.
        payload = self.pdf_a.read_bytes()
        self.workspace.library.save_pdf(self.doc_a["id"], payload + b"\n% r1\n", 0)
        self.workspace.library.save_pdf(self.doc_a["id"], payload + b"\n% r2\n", 1)

        for size in ((960, 600), (720, 440)):
            with self.subTest(size=size):
                dialog = self._open_dialog(size=size)
                self.assertTrue(dialog.compact_button.isVisible())
                rect = dialog.rect()
                for button in (
                    dialog.import_button,
                    dialog.folder_button,
                    dialog.compact_button,
                    dialog.export_button,
                    dialog.quick_button,
                    dialog.open_button,
                ):
                    self.assertTrue(button.isVisible(), button.text())
                    geom = button.geometry()
                    self.assertGreaterEqual(geom.width(), button.sizeHint().width(), button.text())
                    self.assertGreaterEqual(geom.height(), button.sizeHint().height(), button.text())
                    self.assertTrue(rect.contains(geom), f"{button.text()} clipped: {geom} not in {rect}")


if __name__ == "__main__":
    unittest.main()
