"""The mouse Back side button returns to the previous location of the view under the cursor."""
import unittest

from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from paperassist.native.engine import Rect
    from paperassist.native.source import FileSource
    from paperassist.native.window import MainWindow


@needs_qt
class BackButtonTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.window = MainWindow(self.client)
        self.window.resize(1200, 800)
        self.window.show()
        self.addCleanup(lambda: self.cleanup_window(self.window))
        QTest.qWaitForWindowActive(self.window)

    def open_view(self, name):
        path = make_pdf(self.dir / f"{self.id()}-{name}.pdf", pages=4)
        view = self.window.open_source(FileSource(path)).main.view
        self.pump(lambda: view.has_page(0))
        return view

    def follow_link(self, view):
        link = view.doc.links(0)[0]
        r = link.rect
        point = view._band(0, Rect((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2, r.x1, r.y1)).topLeft().toPoint()
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, point)

    def press_back(self, view, point=QPoint(200, 200)):
        QTest.mousePress(view.viewport(), Qt.BackButton, Qt.NoModifier, point)
        QTest.mouseRelease(view.viewport(), Qt.BackButton, Qt.NoModifier, point)

    def test_back_button_returns_after_following_a_link(self):
        view = self.open_view("link")
        view.goto(0)
        start = view.verticalScrollBar().value()
        self.follow_link(view)
        self.assertEqual(len(view.history), 1)
        self.assertGreater(view.verticalScrollBar().value(), start)

        self.press_back(view)
        self.assertEqual(view.verticalScrollBar().value(), start)
        self.assertEqual(view.history, [])

    def test_back_button_with_empty_history_changes_nothing(self):
        view = self.open_view("empty")
        for tool in ("select", "highlight", "ink"):
            with self.subTest(tool=tool):
                view.set_tool(tool)
                self.app.processEvents()  # the tool row reflows the workspace; measure afterwards
                view.verticalScrollBar().setValue(120)
                self.press_back(view)
                self.assertEqual(view.verticalScrollBar().value(), 120)
                self.assertIsNone(view.selection)
                self.assertIsNone(view._pan)
                self.assertIsNone(view._press)
                self.assertFalse(view.doc.modified)
                self.assertEqual(view.doc.annotations(0), [])

    def test_back_button_keeps_selection_and_does_not_pan(self):
        view = self.open_view("selection")
        view.zoom_by(2.0)
        self.app.processEvents()
        view.select_all()
        selected = view.selected_text()
        self.assertTrue(selected)
        h, v = view.horizontalScrollBar().value(), view.verticalScrollBar().value()

        QTest.mousePress(view.viewport(), Qt.BackButton, Qt.NoModifier, QPoint(300, 300))
        self.assertIsNone(view._pan)
        QTest.mouseMove(view.viewport(), QPoint(250, 220))
        QTest.mouseRelease(view.viewport(), Qt.BackButton, Qt.NoModifier, QPoint(250, 220))
        self.assertEqual(view.selected_text(), selected)
        self.assertEqual((view.horizontalScrollBar().value(), view.verticalScrollBar().value()), (h, v))
        self.assertFalse(view.doc.modified)

    def test_back_button_release_does_not_end_a_left_drag(self):
        view = self.open_view("drag")
        QTest.mousePress(view.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(60, 120))
        self.assertIsNotNone(view._press)
        QTest.mouseRelease(view.viewport(), Qt.BackButton, Qt.NoModifier, QPoint(60, 120))
        self.assertIsNotNone(view._press)
        QTest.mouseRelease(view.viewport(), Qt.LeftButton, Qt.NoModifier, QPoint(60, 120))
        self.assertIsNone(view._press)

    def test_only_the_view_under_the_cursor_goes_back(self):
        main = self.open_view("main")
        quick_path = make_pdf(self.dir / f"{self.id()}-quick.pdf", pages=4)
        quick = self.window.open_quick(FileSource(quick_path)).view
        self.pump(lambda: quick.has_page(0))
        for view in (main, quick):
            view.goto(0)
            view.goto(2, remember=True)
        main_pos, quick_pos = main.verticalScrollBar().value(), quick.verticalScrollBar().value()

        self.press_back(quick)
        self.assertEqual(quick.history, [])
        self.assertLess(quick.verticalScrollBar().value(), quick_pos)
        self.assertEqual(len(main.history), 1)
        self.assertEqual(main.verticalScrollBar().value(), main_pos)


if __name__ == "__main__":
    unittest.main()
