"""Unified reading marks / bookmarks: SQLite persistence, red edge ribbons, and sidebar manager."""
import io
import unittest
from unittest.mock import patch

from paperassist.library import Library
from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QContextMenuEvent, QMouseEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QLineEdit, QPushButton

    from paperassist.native.positions import current_page
    from paperassist.native.source import FileSource
    from paperassist.native.window import MainWindow
    from paperassist.workspace import Workspace


class LibraryBookmarksTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.library = Library(self.dir / "lib")
        self.addCleanup(self.library.close)
        pdf = make_pdf(self.dir / "sample.pdf", pages=4)
        self.doc = self.library.import_stream(io.BytesIO(pdf.read_bytes()), "sample.pdf")

    def test_roundtrip_validation_and_cascade_delete(self):
        self.assertEqual(self.library.get_bookmarks(self.doc["id"]), [])
        saved = self.library.save_bookmarks(
            self.doc["id"],
            [{"id": "b1", "page": 2, "offset": 0.35, "left": 0.5, "label": "  Key   equation  "}],
        )
        self.assertEqual(saved, [{"id": "b1", "page": 2, "offset": 0.35, "left": 0.5, "label": "Key equation"}])
        self.assertEqual(self.library.get_bookmarks(self.doc["id"]), saved)

        for bad in (
            "not-a-list",
            [123],
            [{"id": "", "page": 1, "offset": 0.0}],
            [{"id": "a", "page": 1, "offset": 0.0}, {"id": "a", "page": 2, "offset": 0.0}],
            [{"id": "b", "page": 99, "offset": 0.0}],
            [{"id": "b", "page": True, "offset": 0.0}],
            [{"id": "b", "page": 1, "offset": float("nan")}],
            [{"id": "b", "page": 1, "offset": 0.0, "left": 1.5}],
            [{"id": "b", "page": 1, "offset": 0.0, "label": 42}],
        ):
            with self.assertRaises(ValueError):
                self.library.save_bookmarks(self.doc["id"], bad)

        self.assertEqual(self.library.remove_documents([self.doc["id"]]), 1)
        with self.library._connect() as db:
            rows = db.execute("SELECT * FROM bookmarks WHERE document_id = ?", (self.doc["id"],)).fetchall()
        self.assertEqual(rows, [])


@needs_qt
class NativeBookmarksTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.workspace = Workspace(self.dir / "library")
        self.addCleanup(self.workspace.close)
        self.window = MainWindow(self.client, self.workspace)
        self.window.acquisition.main_opened = lambda _doc_id: None
        self.window.resize(1280, 820)
        self.window.show()
        self.addCleanup(lambda: self.cleanup_window(self.window))
        QTest.qWaitForWindowActive(self.window)
        self.pdf_path = make_pdf(self.dir / "paper.pdf", pages=5)
        self.doc = self.workspace.library.import_stream(io.BytesIO(self.pdf_path.read_bytes()), "paper.pdf")

    def open_library_paper(self):
        tab = self.window.open_library_document(self.doc["id"])
        for dlg in list(self.window.acquisition.dialogs.values()):
            dlg.close()
        self.pump(lambda: tab.main.view.has_page(0))
        return tab

    def _open_context_menu(self, view, pos: QPoint):
        view._context_menu.close()
        QApplication.sendEvent(
            view.viewport(),
            QContextMenuEvent(QContextMenuEvent.Mouse, pos, view.viewport().mapToGlobal(pos)),
        )
        self.pump(lambda: view._context_menu.isVisible())
        return {action.text(): action for action in view._context_menu.actions() if not action.isSeparator()}

    def test_multiple_reading_marks_cycle_survive_zoom_and_preserve_history(self):
        tab = self.open_library_paper()
        view = tab.main.view
        view.setFocus()

        # Mark 1 via Ctrl+Shift+J on page 1
        view.restore_position(0, 0.15)
        QTest.keyClick(view, Qt.Key_J, Qt.ControlModifier | Qt.ShiftModifier)
        # Mark 2 via Ctrl+Shift+J on zoomed page 3 with horizontal scroll
        view.zoom_by(2.0)
        view.restore_position(2, 0.45)
        hbar = view.horizontalScrollBar()
        hbar.setValue(hbar.maximum() // 2)
        QTest.keyClick(view, Qt.Key_J, Qt.ControlModifier | Qt.ShiftModifier)
        # Mark 3 via context menu click on page 5
        view.goto(4)
        self.pump(lambda: current_page(view) == 4)
        px, py, pw, ph = view.pages.rect(4)
        off = view._offset()
        click_pos = QPoint(int(px + pw / 2 + off.x()), int(py + ph * 0.25 + off.y()))
        actions = self._open_context_menu(view, click_pos)
        self.assertIn("Set reading mark", actions)
        actions["Set reading mark"].trigger()
        view._context_menu.close()
        self.pump()

        self.assertEqual(len(view.bookmarks_model.bookmarks), 3)
        self.assertEqual([b["page"] for b in view.bookmarks_model.bookmarks], [1, 3, 5])
        self.assertFalse(view.doc.modified)
        self.assertEqual(view.history, [])

        # Jump away to page 2, then press Ctrl+J: returns to active mark (page 5), then cycles 1 -> 3 -> 5
        view.goto(1)
        view.zoom_by(1.1)
        QTest.keyClick(view, Qt.Key_J, Qt.ControlModifier)
        self.assertEqual(current_page(view), 4)
        QTest.keyClick(view, Qt.Key_J, Qt.ControlModifier)
        self.assertEqual(current_page(view), 0)
        QTest.keyClick(view, Qt.Key_J, Qt.ControlModifier)
        self.assertEqual(current_page(view), 2)
        self.assertAlmostEqual(view.reading_position()[1], 0.45, delta=0.01)
        self.assertAlmostEqual(hbar.value() / max(1, hbar.maximum()), 0.5, delta=0.02)
        self.assertEqual(view.history, [])

    def test_red_bookmark_ribbon_hover_delete_and_context_menu(self):
        tab = self.open_library_paper()
        view = tab.main.view
        b1 = view.set_reading_mark(0, 0.2, 0.0, label="Intro")
        b2 = view.set_reading_mark(0, 0.6, 0.0, label="Method")
        self.pump()

        geoms = view._bookmark_geometries()
        self.assertEqual(len(geoms), 2)
        # Zoom way in and verify ribbons clamp inside the viewport right edge
        view.zoom_by(2.5)
        self.pump()
        clamped = view._bookmark_geometries()
        self.assertTrue(all(item["rect"].right() <= view.viewport().width() for item in clamped))
        view.fit_width()
        self.pump()

        first = next(item for item in view._bookmark_geometries() if item["bookmark"]["id"] == b1["id"])
        idle_width = first["rect"].width()
        hover_pos = first["rect"].center().toPoint()
        QTest.mouseMove(view.viewport(), hover_pos)
        self.pump()
        hovered = next(item for item in view._bookmark_geometries() if item["bookmark"]["id"] == b1["id"])
        self.assertGreater(hovered["rect"].width(), idle_width)
        self.assertFalse(hovered["delete_rect"].isNull())

        # Leaving viewport clears hover
        QApplication.sendEvent(view.viewport(), QEvent(QEvent.Leave))
        self.pump()
        self.assertIsNone(view._hovered_bookmark)

        # Hover again (dispatch MouseMove directly so macOS Cocoa does not coalesce zero-delta warps) and click ×
        QApplication.sendEvent(
            view.viewport(),
            QMouseEvent(
                QEvent.MouseMove,
                QPointF(hover_pos),
                QPointF(view.viewport().mapToGlobal(hover_pos)),
                Qt.NoButton,
                Qt.NoButton,
                Qt.NoModifier,
            ),
        )
        self.pump()
        hovered = next(item for item in view._bookmark_geometries() if item["bookmark"]["id"] == b1["id"])
        self.assertFalse(hovered["delete_rect"].isNull())
        delete_pos = hovered["delete_rect"].center().toPoint()
        QApplication.sendEvent(
            view.viewport(),
            QMouseEvent(
                QEvent.MouseMove,
                QPointF(delete_pos),
                QPointF(view.viewport().mapToGlobal(delete_pos)),
                Qt.NoButton,
                Qt.NoButton,
                Qt.NoModifier,
            ),
        )
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, delete_pos)
        self.pump()
        self.assertEqual([b["id"] for b in view.bookmarks_model.bookmarks], [b2["id"]])
        self.assertFalse(view.doc.modified)

        # Right-click the remaining red bookmark ribbon
        remaining = view._bookmark_geometries()[0]
        actions = self._open_context_menu(view, remaining["rect"].center().toPoint())
        self.assertIn("Rename bookmark…", actions)
        self.assertIn("Delete bookmark", actions)
        with patch("paperassist.native.bookmarks.QInputDialog.getText", return_value=("Renamed spot", True)):
            actions["Rename bookmark…"].trigger()
        view._context_menu.close()
        self.pump()
        self.assertEqual(view.bookmarks_model.bookmarks[0]["label"], "Renamed spot")

        actions = self._open_context_menu(view, view._bookmark_geometries()[0]["rect"].center().toPoint())
        actions["Delete bookmark"].trigger()
        view._context_menu.close()
        self.pump()
        self.assertEqual(view.bookmarks_model.bookmarks, [])

    def test_sidebar_tabs_inline_rename_undo_and_ctrl_shift_b(self):
        tab = self.open_library_paper()
        view = tab.main.view
        self.assertEqual(self.window.navigation_switch.mode, "outline")
        self.window.set_columns(outline=False)
        self.assertFalse(self.window.outline_column.isVisibleTo(self.window))

        # Ctrl+Shift+B opens the left column on the Bookmarks tab
        view.setFocus()
        QTest.keyClick(view, Qt.Key_B, Qt.ControlModifier | Qt.ShiftModifier)
        self.pump()
        self.assertTrue(self.window.outline_column.isVisibleTo(self.window))
        self.assertEqual(self.window.navigation_switch.mode, "bookmarks")

        panel = self.window.bookmarks.panel
        panel.add_button.click()
        self.pump()
        self.assertEqual(len(view.bookmarks_model.bookmarks), 1)
        bid = view.bookmarks_model.bookmarks[0]["id"]

        # Rename inline
        panel.start_rename(bid)
        self.pump()
        editor = panel.findChild(QLineEdit)
        self.assertIsNotNone(editor)
        editor.selectAll()
        QTest.keyClicks(editor, "Discussion start")
        QTest.keyClick(editor, Qt.Key_Return)
        self.pump()
        self.assertEqual(view.bookmarks_model.bookmarks[0]["label"], "Discussion start")

        # Clicking jump in sidebar records Back history
        view.goto(3)
        self.pump(lambda: current_page(view) == 3)
        jump_btn = next(b for b in panel.findChildren(QPushButton) if b.text() == "Discussion start")
        jump_btn.click()
        self.pump()
        self.assertEqual(current_page(view), 0)
        self.assertEqual(len(view.history), 1)
        view.go_back()
        self.assertEqual(current_page(view), 3)

        # Delete and Undo via sidebar
        delete_btn = next(b for b in panel.findChildren(QPushButton) if b.text() == "Delete")
        delete_btn.click()
        self.pump()
        self.assertEqual(view.bookmarks_model.bookmarks, [])
        self.assertTrue(panel.undo_button.isVisibleTo(panel))
        panel.undo_button.click()
        self.pump()
        self.assertEqual(len(view.bookmarks_model.bookmarks), 1)
        self.assertEqual(view.bookmarks_model.bookmarks[0]["label"], "Discussion start")

    def test_library_bookmarks_sync_across_panes_and_persist_across_reopen(self):
        tab = self.open_library_paper()
        quick = self.window.open_library_document_in_quick_view(self.doc["id"])
        self.pump(lambda: quick.view.has_page(0))
        tab.main.view.set_reading_mark(1, 0.3, 0.0, label="Shared mark")
        self.pump()
        self.assertEqual(len(quick.view.bookmarks_model.bookmarks), 1)
        self.assertEqual(quick.view.bookmarks_model.bookmarks[0]["label"], "Shared mark")

        # Loose FileSource panes keep independent session marks
        loose_path = make_pdf(self.dir / "loose.pdf", pages=3)
        loose_tab = self.window.open_source(FileSource(loose_path))
        self.pump(lambda: loose_tab.main.view.has_page(0))
        loose_tab.main.view.set_reading_mark(2, 0.4, 0.0, label="Loose mark")
        self.assertEqual(len(loose_tab.main.view.bookmarks_model.bookmarks), 1)
        self.assertEqual(len(tab.main.view.bookmarks_model.bookmarks), 1)

        # Close window and reopen a fresh MainWindow on the same workspace
        self.cleanup_window(self.window)
        self.window = MainWindow(self.client, self.workspace)
        self.window.acquisition.main_opened = lambda _doc_id: None
        self.window.resize(1280, 820)
        self.window.show()
        QTest.qWaitForWindowActive(self.window)
        reopened = self.open_library_paper()
        self.assertEqual(len(reopened.main.view.bookmarks_model.bookmarks), 1)
        restored = reopened.main.view.bookmarks_model.bookmarks[0]
        self.assertEqual((restored["page"], restored["offset"], restored["label"]), (2, 0.3, "Shared mark"))


if __name__ == "__main__":
    unittest.main()
