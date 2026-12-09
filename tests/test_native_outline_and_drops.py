"""Outline active-section tracking, damaged-outline safety, and window drag-and-drop."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import Fit

from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDragEnterEvent, QDropEvent
    from paperassist.native.engine import Pdf
    from paperassist.native.source import FileSource
    from paperassist.native.window import MainWindow


def make_outlined_pdf(path: Path) -> Path:
    """Three-page PDF with nested bookmarks at distinct vertical positions."""
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(400, 500)
    writer.add_outline_item("1 Introduction", 0, fit=Fit.xyz(top=480))
    sec2 = writer.add_outline_item("2 Methods", 1, fit=Fit.xyz(top=480))
    writer.add_outline_item("2.1 Dataset", 1, parent=sec2, fit=Fit.xyz(top=200))
    writer.add_outline_item("3 Results", 2, fit=Fit.xyz(top=480))
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def _mime_with_urls(urls):
    mime = QMimeData()
    mime.setUrls(urls)
    return mime


@needs_qt
class OutlineAndDropsTests(QtTestCase):
    def make_window(self):
        window = MainWindow(self.client)
        window.resize(1200, 800)
        window.show()
        self.app.processEvents()
        self.addCleanup(window.close)
        return window

    def test_outline_sync_position_tracks_bookmarks_on_scroll_and_click(self):
        pdf_path = make_outlined_pdf(self.dir / "outlined.pdf")
        window = self.make_window()
        window.set_columns(outline=True)
        window.open_source(FileSource(pdf_path))
        self.app.processEvents()

        view = window.main_view()
        self.assertEqual(window.outline.currentItem().text(0), "1 Introduction")

        # Navigating to page 2 top selects "2 Methods"; scrolling down to y=320 selects "2.1 Dataset".
        view.goto(1, 0.0)
        self.app.processEvents()
        self.assertEqual(window.outline.currentItem().text(0), "2 Methods")

        view.goto(1, 320.0)
        self.app.processEvents()
        self.assertEqual(window.outline.currentItem().text(0), "2.1 Dataset")

        # Clicking an outline entry jumps there and keeps that entry highlighted.
        results_item = window.outline.topLevelItem(2)
        self.assertEqual(results_item.text(0), "3 Results")
        window.outline.itemClicked.emit(results_item, 0)
        self.app.processEvents()
        self.assertEqual(window.outline.currentItem().text(0), "3 Results")

    def test_outline_sync_position_tracks_fallback_page_list(self):
        pdf_path = make_pdf(self.dir / "plain.pdf", pages=3)
        window = self.make_window()
        window.set_columns(outline=True)
        window.open_source(FileSource(pdf_path))
        self.app.processEvents()

        self.assertTrue(window.outline._is_page_list)
        self.assertEqual(window.outline.currentItem().text(0), "Page 1")

        view = window.main_view()
        view.goto(1, 0.0)
        self.app.processEvents()
        self.assertEqual(window.outline.currentItem().text(0), "Page 2")

        view.goto(2, 0.0)
        self.app.processEvents()
        self.assertEqual(window.outline.currentItem().text(0), "Page 3")

    def test_damaged_outline_falls_back_safely_in_main_window(self):
        pdf_path = make_outlined_pdf(self.dir / "broken-outline.pdf")
        window = self.make_window()
        window.set_columns(outline=True)

        with patch.object(Pdf, "outline", side_effect=RuntimeError("corrupt outline")):
            window.open_source(FileSource(pdf_path))
            self.app.processEvents()

        self.assertTrue(window.outline._is_page_list)
        self.assertEqual(window.outline.topLevelItemCount(), 3)
        self.assertEqual(window.outline.currentItem().text(0), "Page 1")

    def test_drag_and_drop_accepts_local_pdfs_and_rejects_others(self):
        pdf_a = make_pdf(self.dir / "drop-a.pdf", pages=1)
        pdf_b = make_pdf(self.dir / "drop-b.pdf", pages=1)
        txt = self.dir / "notes.txt"
        txt.write_text("not a pdf")
        window = self.make_window()

        # Non-PDF local file is rejected.
        bad_mime = _mime_with_urls([QUrl.fromLocalFile(str(txt))])
        bad_drag = QDragEnterEvent(
            QPointF(10, 10).toPoint(),
            Qt.CopyAction,
            bad_mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        window.dragEnterEvent(bad_drag)
        self.assertFalse(bad_drag.isAccepted())

        # Remote PDF URL is rejected.
        remote_mime = _mime_with_urls([QUrl("https://example.com/paper.pdf")])
        remote_drag = QDragEnterEvent(
            QPointF(10, 10).toPoint(),
            Qt.CopyAction,
            remote_mime,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        window.dragEnterEvent(remote_drag)
        self.assertFalse(remote_drag.isAccepted())

        # Local PDF opens directly via FileSource when no file_opener is attached.
        good_mime = _mime_with_urls([QUrl.fromLocalFile(str(txt)), QUrl.fromLocalFile(str(pdf_a))])
        good_drag = QDragEnterEvent(QPointF(10, 10).toPoint(), Qt.CopyAction, good_mime, Qt.LeftButton, Qt.NoModifier)
        window.dragEnterEvent(good_drag)
        self.assertTrue(good_drag.isAccepted())

        drop = QDropEvent(QPointF(10, 10), Qt.CopyAction, good_mime, Qt.LeftButton, Qt.NoModifier)
        window.dropEvent(drop)
        self.assertTrue(drop.isAccepted())
        self.assertEqual(window.tabs.count(), 1)
        self.assertEqual(window.tab().main.view.doc.source.path, pdf_a.resolve())

        # When file_opener is present, dropped local PDFs are forwarded to it.
        received = []
        window.file_opener = SimpleNamespace(busy=False, receive=lambda paths: received.append(paths))
        mixed_mime = _mime_with_urls([
            QUrl("https://example.com/remote.pdf"),
            QUrl.fromLocalFile(str(txt)),
            QUrl.fromLocalFile(str(pdf_b)),
        ])
        drop_opener = QDropEvent(QPointF(10, 10), Qt.CopyAction, mixed_mime, Qt.LeftButton, Qt.NoModifier)
        window.dropEvent(drop_opener)
        self.assertTrue(drop_opener.isAccepted())
        self.assertEqual(received, [[str(pdf_b)]])


if __name__ == "__main__":
    unittest.main()
