"""Overflow actions remain reachable and owned by their toolbar across openings."""
from pathlib import Path
import unittest

from support import QtTestCase, needs_qt, qt_app
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QLineEdit, QMainWindow, QMenu, QStyle, QToolBar, QToolButton
from shiboken6 import isValid

from paperassist.native.annotation_bar import COLORS, ColorSwatches
from paperassist.native.source import FileSource
from paperassist.native.theme import APP_STYLE, build_stylesheet
from paperassist.native.toolbar import install_overflow
from paperassist.native.window import MainWindow


@needs_qt
class ToolbarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def test_overflow_reserves_space_inside_styled_toolbars_at_each_zoom(self):
        for name in ('', 'pane-bar'):
            for zoom in (.8, 1, 1.5):
                with self.subTest(toolbar=name, zoom=zoom):
                    window = QMainWindow()
                    self.addCleanup(window.deleteLater)
                    window.setStyleSheet(build_stylesheet(window.font(), zoom))
                    toolbar = QToolBar('Quick view', objectName=name)
                    window.addToolBar(toolbar)
                    for number in range(10):
                        toolbar.addAction(f'Long action {number}')
                    overflow = install_overflow(toolbar)
                    window.resize(364, 240)
                    window.show()
                    window.activateWindow()
                    self.app.processEvents()
                    extension = overflow.button
                    self.assertTrue(extension.isVisible())
                    self.assertGreaterEqual(toolbar.style().pixelMetric(QStyle.PM_ToolBarExtensionExtent), 24)
                    self.assertGreaterEqual(extension.width(), 24)
                    self.assertTrue(toolbar.rect().contains(extension.geometry()))
                    extension.clearFocus()
                    self.app.processEvents()
                    resting = extension.geometry()
                    extension.setFocus()
                    self.app.processEvents()
                    self.assertEqual(extension.geometry(), resting)
                    QTest.keyClick(extension, Qt.Key_Space)
                    self.assertTrue(overflow.menu.isVisible())
                    self.assertTrue(overflow.menu.actions())
                    overflow.menu.hide()
                    window.close()

    def test_keyboard_and_mouse_menu_retain_original_actions(self):
        window = QMainWindow()
        self.addCleanup(window.close)
        toolbar = QToolBar("Test actions")
        window.addToolBar(toolbar)
        actions = [toolbar.addAction(f"Long action {number}") for number in range(10)]
        install_overflow(toolbar)
        window.resize(320, 200)
        window.show()
        self.app.processEvents()
        extension = toolbar.findChild(QToolButton, "qt_toolbar_ext_button")
        hidden = [action for action in actions if not toolbar.widgetForAction(action).isVisible()]
        self.assertTrue(hidden)
        self.assertEqual(extension.focusPolicy(), Qt.StrongFocus)
        observed = QSignalSpy(hidden[0].triggered)
        for key in (Qt.Key_Space, Qt.Key_Return):
            extension.setFocus()
            QTest.keyClick(extension, key)
            menu = self.app.activePopupWidget()
            self.assertIsInstance(menu, QMenu)
            self.assertEqual(menu.actions(), hidden)
            QTest.keyClick(menu, Qt.Key_Return)
            self.app.processEvents()
        self.assertEqual(observed.count(), 2)
        QTest.mouseClick(extension, Qt.LeftButton)
        menu = self.app.activePopupWidget()
        self.assertEqual(menu.actions(), hidden)
        QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(hidden[0]).center())
        self.assertEqual(observed.count(), 3)
        self.assertEqual(toolbar.actions(), actions)

    def test_proxy_outlives_late_widget_actions_and_is_freed_after_toolbar(self):
        window = QMainWindow()
        window.setStyleSheet(APP_STYLE)
        toolbar = QToolBar('Test actions')
        window.addToolBar(toolbar)
        overflow = install_overflow(toolbar)
        toolbar.addWidget(QLineEdit('Page'))
        window.show()
        self.app.processEvents()
        style = overflow.style
        window.deleteLater()
        # Deleting the toolbar queues its proxy for a subsequent deferred-delete pass.
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.assertFalse(isValid(window))
        self.assertFalse(isValid(style))

    def test_hidden_color_swatches_are_usable_from_overflow(self):
        window = QMainWindow()
        self.addCleanup(window.close)
        toolbar = QToolBar('Annotations')
        window.addToolBar(toolbar)
        toolbar.addAction('A long preceding action')
        colors = ColorSwatches(COLORS)
        toolbar.addWidget(colors)
        overflow = install_overflow(toolbar)
        window.resize(160, 200)
        window.show()
        self.app.processEvents()
        self.assertFalse(colors.isVisible())
        extension = toolbar.findChild(QToolButton, 'qt_toolbar_ext_button')
        QTest.keyClick(extension, Qt.Key_Space)
        submenu = next(action.menu() for action in overflow.menu.actions() if action.text() == 'Annotation color')
        submenu.setActiveAction(submenu.actions()[1])
        QTest.keyClick(submenu, Qt.Key_Return)
        self.assertEqual(colors.currentIndex(), 1)

    def test_selected_swatch_has_a_distinct_focus_indicator(self):
        colors = ColorSwatches(COLORS)
        self.addCleanup(colors.close)
        colors.setCurrentIndex(0)
        colors.show()
        colors.activateWindow()
        chip = colors.buttons[0][1]
        other = colors.buttons[1][1]
        other.setFocus()
        self.app.processEvents()
        without_focus = chip.grab().toImage()
        chip.setFocus()
        self.app.processEvents()
        self.assertTrue(chip.hasFocus())
        self.assertNotEqual(without_focus, chip.grab().toImage())

    def test_overflow_keeps_existing_action_submenus(self):
        window = QMainWindow()
        self.addCleanup(window.close)
        toolbar = QToolBar('Test')
        window.addToolBar(toolbar)
        toolbar.addAction('A long preceding action')
        submenu = QMenu('Existing submenu', toolbar)
        submenu.addAction('Choice')
        action = toolbar.addAction('With submenu')
        action.setMenu(submenu)
        overflow = install_overflow(toolbar)
        window.resize(160, 200)
        window.show()
        self.app.processEvents()
        extension = toolbar.findChild(QToolButton, 'qt_toolbar_ext_button')
        for _ in range(2):
            QTest.mouseClick(extension, Qt.LeftButton)
            self.assertIn(action, overflow.menu.actions())
            self.assertIs(action.menu(), submenu)
            overflow.menu.hide()


@needs_qt
class AnnotationBarHeightTests(QtTestCase):
    def test_hidden_width_control_keeps_its_minimum_height_with_toolbar_margins(self):
        window = MainWindow(self.client)
        self.addCleanup(lambda: self.cleanup_window(window))
        bar = window.annotation_bar
        bar.setContentsMargins(0, 1, 0, 0)
        bar.thickness.setMinimumHeight(48)
        window.show()
        bar.show()
        bar.width_action.setVisible(True)
        self.app.processEvents()
        height_with_width = bar.height()
        self.assertGreater(height_with_width, 48)

        bar.width_action.setVisible(False)
        self.app.processEvents()
        self.assertEqual(bar.height(), height_with_width)

    def test_instrument_row_height_is_stable_across_tools_and_zooms(self):
        window = MainWindow(self.client)
        window.resize(1280, 800)
        window.show()
        self.addCleanup(lambda: self.cleanup_window(window))
        fixture = Path(__file__).resolve().parent / 'fixtures' / 'pdfjs-annotations.pdf'
        tab = window.open_source(FileSource(fixture))
        view = tab.main.view
        view.set_highlights_visible(False)
        self.app.processEvents()

        ann_bar = window.annotation_bar
        main_bar = window.main_bar
        undo_btn = ann_bar.widgetForAction(ann_bar.undo)
        anns = view.doc.annotations(0)
        highlight_ann = next((a for a in anns if a['subtype'] == 'highlight'), None)
        ink_ann = next((a for a in anns if a['subtype'] == 'ink'), None)
        baseline_100 = None

        for ui_zoom in (1.0, 0.8, 1.25, 1.5, 1.0):
            with self.subTest(ui_zoom=ui_zoom):
                window.preferences_dialog.apply_zoom(ui_zoom)
                self.app.processEvents()

                def measure(trigger_fn):
                    trigger_fn()
                    self.app.processEvents()
                    return (
                        main_bar.height(),
                        ann_bar.height(),
                        ann_bar.colors.geometry().center().y(),
                        undo_btn.geometry().center().y(),
                    )

                states = [
                    ('highlight', lambda: window.highlight_action.trigger()),
                    ('select', lambda: ann_bar.select.trigger()),
                    ('draw', lambda: ann_bar.draw.trigger()),
                    ('pan', lambda: ann_bar.pan.trigger()),
                ]
                if highlight_ann is not None:
                    def select_highlight():
                        ann_bar.select.trigger()
                        view.selected_annotation = (0, highlight_ann['index'])
                        ann_bar.refresh()
                    states.append(('selected_highlight', select_highlight))
                if ink_ann is not None:
                    def select_ink():
                        ann_bar.select.trigger()
                        view.selected_annotation = (0, ink_ann['index'])
                        ann_bar.refresh()
                    states.append(('selected_ink', select_ink))

                measured = {}
                for name, fn in states:
                    view.selected_annotation = None
                    measured[name] = measure(fn)
                view.selected_annotation = None

                self.assertEqual(len({v[0] for v in measured.values()}), 1, measured)
                self.assertEqual(len({v[1] for v in measured.values()}), 1, measured)
                self.assertEqual(measured['highlight'][2:], measured['select'][2:], measured)
                if ui_zoom == 1.0:
                    if baseline_100 is None:
                        baseline_100 = measured['highlight'][:2]
                    else:
                        self.assertEqual(measured['highlight'][:2], baseline_100)
