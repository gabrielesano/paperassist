"""Back returns from outline, page-field and search jumps, but not from ordinary navigation."""
import unittest

from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from paperassist.native.source import FileSource
    from paperassist.native.toolbar import step_page
    from paperassist.native.window import MainWindow


@needs_qt
class NavigationHistoryTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.window = MainWindow(self.client)
        self.window.resize(1200, 800)
        self.window.show()
        self.addCleanup(lambda: self.cleanup_window(self.window))
        QTest.qWaitForWindowActive(self.window)
        path = make_pdf(self.dir / f"{self.id()}.pdf", pages=6)
        self.tab = self.window.open_source(FileSource(path))
        self.view = self.tab.main.view
        self.pump(lambda: self.view.has_page(0))
        self.bar = self.view.verticalScrollBar()

    def anchor(self):
        return self.view.pages.anchor(self.bar.value())

    def type_page(self, number):
        field = self.window.page_field
        field.show_page(self.view)
        field.edit.setText(str(number))
        field.commit()

    def test_outline_jump_then_back(self):
        self.view.goto(1)
        start = self.bar.value()
        self.window.outline.navigate.emit(4, 0.0)
        self.assertGreater(self.bar.value(), start)
        self.window.outline.navigate.emit(4, 0.0)  # the same entry again leaves one step to undo
        self.assertEqual(len(self.view.history), 1)

        self.view.go_back()
        self.assertEqual(self.bar.value(), start)

    def test_page_field_jump_then_back_but_page_buttons_do_not_remember(self):
        self.view.goto(1)
        for step in (1, 1, -1):
            step_page(self.view, step)
        self.assertEqual(self.view.history, [])
        start = self.bar.value()

        self.type_page(5)
        self.assertEqual(len(self.view.history), 1)
        self.view.go_back()
        self.assertEqual(self.bar.value(), start)

    def test_one_back_after_browsing_search_hits_returns_to_the_reading_position(self):
        self.view.goto(2)
        start = self.bar.value()
        self.view.find("Smith")
        self.pump(lambda: not self.view.search_pending)
        self.assertEqual(len(self.view.hits), 2)
        self.assertEqual(len(self.view.history), 1)
        for _ in range(5):
            self.view.step_hit(1)
        self.assertEqual(len(self.view.history), 1)

        self.view.go_back()
        self.assertEqual(self.bar.value(), start)

        # A second, different query remembers again; re-running the same one does not.
        self.view.find("Page 6")
        self.pump(lambda: not self.view.search_pending)
        self.assertEqual(len(self.view.history), 1)
        self.view.find("Page 6")
        self.pump(lambda: not self.view.search_pending)
        self.assertEqual(len(self.view.history), 1)

    def test_back_after_zoom_returns_to_the_same_page_and_fraction(self):
        self.view.goto(1)
        self.bar.setValue(self.bar.value() + 90)
        before = self.anchor()
        self.window.outline.navigate.emit(5, 0.0)
        self.view.zoom_by(1.6)
        self.app.processEvents()

        self.view.go_back()
        page, fraction = self.anchor()
        self.assertEqual(page, before[0])
        self.assertAlmostEqual(fraction, before[1], places=2)

    def test_plain_navigation_adds_no_history(self):
        self.view.goto(2)
        self.view.goto(4)
        self.view.set_reading_mark()
        self.view.return_to_mark()
        self.view.setFocus()
        QTest.keyClick(self.view, Qt.Key_End)
        self.assertEqual(self.view.history, [])


if __name__ == "__main__":
    unittest.main()
