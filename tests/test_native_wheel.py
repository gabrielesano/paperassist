"""Mouse-wheel gliding in the native PDF reader."""
import unittest

from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from PySide6.QtCore import QAbstractAnimation, QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from paperassist.native.source import FileSource
    from paperassist.native.view import WHEEL_LINE_PX
    from paperassist.native.window import MainWindow


@needs_qt
class WheelGlideTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.window = MainWindow(self.client)
        self.window.resize(1200, 800)
        self.window.show()
        self.addCleanup(lambda: self.cleanup_window(self.window))
        QTest.qWaitForWindowActive(self.window)
        path = make_pdf(self.dir / f"{self.id()}.pdf", pages=6)
        self.view = self.window.open_source(FileSource(path)).main.view
        self.pump(lambda: self.view.has_page(0))
        self.bar = self.view.verticalScrollBar()
        self.assertGreater(self.bar.maximum(), 1000)
        self.bar.setValue(500)
        self.distance = 3 * WHEEL_LINE_PX  # the offscreen platform keeps the default of 3 lines
        self.assertEqual(QApplication.wheelScrollLines(), 3)

    def wheel(self, delta=-120, modifiers=Qt.NoModifier, phase=Qt.NoScrollPhase, pixel=QPoint(),
              pos=QPointF(100, 100), sideways=0):
        event = QWheelEvent(pos, pos, pixel, QPoint(sideways, delta), Qt.NoButton, modifiers, phase, False)
        QApplication.sendEvent(self.view.viewport(), event)
        return event

    def settled(self):
        return self.view._glide.state() != QAbstractAnimation.Running

    def test_notch_glides_monotonically_to_its_distance(self):
        event = self.wheel()
        self.assertTrue(event.isAccepted())
        self.assertEqual(self.bar.value(), 500)  # no instant jump
        seen = []
        self.pump(lambda: seen.append(self.bar.value()) or self.settled())
        self.assertEqual(self.bar.value(), 500 + self.distance)
        self.assertEqual(seen, sorted(seen))
        self.assertGreater(len(set(seen)), 2)

    def test_up_notch_scrolls_up(self):
        self.wheel(120)
        self.pump(self.settled)
        self.assertEqual(self.bar.value(), 500 - self.distance)

    def test_quick_notches_accumulate(self):
        for _ in range(4):
            self.wheel()
            self.pump(seconds=0.02)
        self.pump(self.settled)
        self.assertEqual(self.bar.value(), 500 + 4 * self.distance)

    def test_fractional_notches_accumulate(self):
        for _ in range(8):
            self.wheel(-15)
            self.pump(seconds=0.01)
        self.pump(self.settled)
        self.assertEqual(self.bar.value(), 500 + self.distance)

    def test_reversed_notch_moves_back_up(self):
        self.wheel()
        self.pump(lambda: self.bar.value() > 520)
        mid = self.bar.value()
        self.wheel(120)
        self.pump(self.settled)
        self.assertEqual(self.bar.value(), mid - self.distance)

    def test_target_is_clamped_to_the_document(self):
        self.bar.setValue(self.bar.maximum() - 10)
        self.wheel()
        self.pump(self.settled)
        self.assertEqual(self.bar.value(), self.bar.maximum())
        self.bar.setValue(5)
        self.wheel(120)
        self.pump(self.settled)
        self.assertEqual(self.bar.value(), 0)

    def test_ctrl_wheel_zooms_without_gliding(self):
        zoom = self.view.zoom
        self.wheel(120, Qt.ControlModifier)
        self.assertGreater(self.view.zoom, zoom)
        self.assertTrue(self.settled())

    def cursor(self, across, down):
        area = self.view.viewport()
        return QPointF(round(area.width() * across), round(area.height() * down))

    def drift(self, point, pos):
        """How far (dx, dy) the page point is now from the cursor."""
        x, y = self.view.pages.to_content(*point)
        return (x - self.view.horizontalScrollBar().value() - pos.x(), y - self.bar.value() - pos.y())

    def narrow_window(self):
        """Room below the maximum zoom for ten notches starting with a page wider than the view."""
        self.window.resize(700, 800)
        self.pump()

    def zoom_to(self, zoom):
        """A zoom with the view in the middle of the document, where both scroll bars have room."""
        self.view._set_zoom(zoom)
        self.bar.setValue(self.bar.maximum() // 2)
        sideways = self.view.horizontalScrollBar()
        sideways.setValue(sideways.maximum() // 2)

    def assert_held(self, point, pos):
        for off in self.drift(point, pos):
            self.assertLessEqual(abs(off), 2)

    def test_ctrl_wheel_keeps_the_point_under_the_cursor_through_ten_notches(self):
        self.narrow_window()
        fit = self.view.zoom
        for zoom in (1.05 * fit, 1.25 * fit):  # already wider than the view, so both directions can scroll
            for across, down in ((.5, .5), (.8, .7), (.3, .2)):
                with self.subTest(zoom=zoom, cursor=(across, down)):
                    self.zoom_to(zoom)
                    pos = self.cursor(across, down)
                    point = self.view._locate(pos)
                    for _ in range(10):
                        self.wheel(120, Qt.ControlModifier, pos=pos)
                        self.assert_held(point, pos)
                    for _ in range(10):
                        self.wheel(-120, Qt.ControlModifier, pos=pos)
                        self.assert_held(point, pos)
                    self.assertAlmostEqual(self.view.zoom, zoom)

    def test_a_point_the_scroll_range_cannot_hold_comes_back_under_the_cursor(self):
        self.zoom_to(0.5 * self.view.zoom)
        pos = self.cursor(.6, .5)  # on the page, which is narrower than the view and so stays centered
        point = self.view._locate(pos)
        self.wheel(120, Qt.ControlModifier, pos=pos)
        self.assertGreater(abs(self.drift(point, pos)[0]), 2)
        self.assertLessEqual(abs(self.drift(point, pos)[1]), 1)
        for _ in range(11):  # until the page is wide enough to scroll that far
            self.wheel(120, Qt.ControlModifier, pos=pos)
        self.assert_held(point, pos)

    def test_scrolling_between_notches_holds_the_new_point(self):
        self.zoom_to(1.5 * self.view.zoom)
        pos = self.cursor(.5, .5)
        self.wheel(120, Qt.ControlModifier, pos=pos)
        self.bar.setValue(self.bar.value() + 150)
        point = self.view._locate(pos)
        self.wheel(120, Qt.ControlModifier, pos=pos)
        self.assert_held(point, pos)

    def test_small_ctrl_wheel_steps_add_up_to_one_notch(self):
        start = 1.2 * self.view.zoom
        self.zoom_to(start)
        pos = self.cursor(.7, .6)
        point = self.view._locate(pos)
        self.wheel(15, Qt.ControlModifier, pos=pos)
        self.assertAlmostEqual(self.view.zoom, start * 1.1 ** .125)
        for _ in range(7):
            self.wheel(15, Qt.ControlModifier, pos=pos)
        self.assertAlmostEqual(self.view.zoom, start * 1.1)
        self.assert_held(point, pos)

    def test_horizontal_ctrl_wheel_does_not_zoom(self):
        before = self.view.zoom, self.view.fit, self.bar.value()
        self.wheel(0, Qt.ControlModifier, sideways=-120)
        self.wheel(0, Qt.ControlModifier, sideways=120)
        self.assertEqual((self.view.zoom, self.view.fit, self.bar.value()), before)

    def test_a_page_smaller_than_the_view_stays_centered(self):
        self.zoom_to(0.4)
        pos = self.cursor(.9, .5)
        point = self.view._locate(pos)
        for delta in (120, 120, -120, -120, -120):
            self.wheel(delta, Qt.ControlModifier, pos=pos)
            left, _, width, _ = self.view.pages.rect(0)
            self.assertEqual(self.view.horizontalScrollBar().maximum(), 0)
            self.assertAlmostEqual(left, (self.view.viewport().width() - width) / 2)
            self.assertLessEqual(abs(self.drift(point, pos)[1]), 2)

    def test_button_zoom_still_keeps_the_top_edge(self):
        self.zoom_to(1.5 * self.view.zoom)
        before = self.view.pages.anchor(self.bar.value())
        sideways = self.view.horizontalScrollBar().value()
        self.view.zoom_by(1.25)
        page, fraction = self.view.pages.anchor(self.bar.value())
        self.assertEqual(page, before[0])
        self.assertAlmostEqual(fraction, before[1], delta=.005)
        self.assertEqual(self.view.horizontalScrollBar().value(), sideways)

    def test_touchpad_events_keep_default_scrolling(self):
        self.wheel(-120, phase=Qt.ScrollUpdate, pixel=QPoint(0, -40))
        self.assertTrue(self.settled())
        self.assertGreater(self.bar.value(), 500)  # moved at once, by Qt, not by the glide

    def test_shift_wheel_is_not_glided(self):
        self.wheel(-120, Qt.ShiftModifier)
        self.assertTrue(self.settled())

    def test_other_movement_cancels_the_glide(self):
        jumps = {
            "scrollbar": lambda: self.bar.setValue(900),
            "goto": lambda: self.view.goto(3),
            "key": lambda: QTest.keyClick(self.view, Qt.Key_PageDown),
        }
        for name, jump in jumps.items():
            with self.subTest(name):
                self.bar.setValue(500)
                self.wheel()
                self.pump(lambda: self.bar.value() > 500)
                jump()
                landed = self.bar.value()
                self.pump(seconds=0.3)
                self.assertTrue(self.settled())
                self.assertEqual(self.bar.value(), landed)

    def test_hiding_the_view_stops_the_glide(self):
        self.wheel()
        self.assertFalse(self.settled())
        self.view.hide()
        self.assertTrue(self.settled())


if __name__ == "__main__":
    unittest.main()
