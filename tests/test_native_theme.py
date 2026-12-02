"""Accessibility and zoom behavior of the native theme."""
import unittest

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QToolButton, QVBoxLayout, QWidget

from support import qt_app
from paperassist.native.theme import (APP_STYLE, DIALOG_BG, MUTED, PAPER, SURFACE, TEAL_SOFT,
                                      WELCOME_BG, brand_icon, brand_pixmap, build_stylesheet, serif_heading_font)


app = qt_app()


def contrast(foreground, background):
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))
    dark, light = sorted((luminance(foreground), luminance(background)))
    return (light + 0.05) / (dark + 0.05)


class NativeThemeTest(unittest.TestCase):
    def test_muted_text_meets_aa_on_theme_surfaces(self):
        for background in (PAPER, SURFACE, WELCOME_BG, DIALOG_BG, TEAL_SOFT):
            with self.subTest(background=background):
                self.assertGreaterEqual(contrast(MUTED, background), 4.5)

    def test_heading_remains_larger_through_zoom_and_reset(self):
        dialog = QDialog()
        layout = QVBoxLayout(dialog)
        heading = QLabel('Heading')
        heading.setProperty('headingScale', 'dialog')
        heading.setFont(serif_heading_font(dialog.font()))
        body = QLabel('Body')
        layout.addWidget(heading)
        layout.addWidget(body)
        base_font = dialog.font()
        dialog.setStyleSheet(APP_STYLE)
        dialog.show()
        app.processEvents()
        original = heading.font().pointSizeF()
        dialog.setStyleSheet(build_stylesheet(base_font, 1.5))
        app.processEvents()
        self.assertAlmostEqual(heading.font().pointSizeF(), base_font.pointSizeF() * 1.5 * 1.55, places=2)
        self.assertGreater(heading.font().pointSizeF(), body.font().pointSizeF())
        dialog.setStyleSheet(build_stylesheet(base_font, 1))
        app.processEvents()
        self.assertAlmostEqual(heading.font().pointSizeF(), original, places=2)
        dialog.close()

    def test_welcome_heading_remains_large_at_150_percent(self):
        dialog = QDialog()
        layout = QVBoxLayout(dialog)
        welcome = QWidget(objectName="welcome-screen")
        inner = QVBoxLayout(welcome)
        heading = QLabel('Welcome')
        heading.setProperty('headingScale', 'welcome')
        heading.setFont(serif_heading_font(dialog.font(), 2.05))
        inner.addWidget(heading)
        layout.addWidget(welcome)
        base_font = dialog.font()
        dialog.setStyleSheet(build_stylesheet(base_font, 1.5))
        dialog.show()
        app.processEvents()
        self.assertAlmostEqual(heading.font().pointSizeF(), base_font.pointSizeF() * 1.5 * 2.05, places=2)
        dialog.close()

    def test_keyboard_focus_changes_button_rendering_without_clearing_checked_state(self):
        dialog = QDialog()
        dialog.setStyleSheet(APP_STYLE)
        layout = QVBoxLayout(dialog)
        checked = QToolButton(text='Checked', checkable=True, checked=True)
        link = QPushButton('Link')
        link.setProperty('link', True)
        primary = QPushButton('Primary')
        primary.setProperty('primary', True)
        layout.addWidget(checked)
        layout.addWidget(link)
        layout.addWidget(primary)
        dialog.show()
        dialog.activateWindow()
        app.processEvents()
        for button, other in ((checked, link), (link, checked), (primary, checked)):
            other.setFocus(Qt.TabFocusReason)
            app.processEvents()
            before = button.grab().toImage()
            button.setFocus(Qt.TabFocusReason)
            app.processEvents()
            after = button.grab().toImage()
            self.assertTrue(button.hasFocus())
            self.assertNotEqual(before, after)
        self.assertTrue(checked.isChecked())
        dialog.close()

    def test_window_outline_thickness_stays_constant_across_resizes_and_fractional_scales(self):
        import os
        import subprocess
        import sys
        from pathlib import Path

        script = """
import math, sys
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QDialog
from paperassist.native.dialogs import setup_dialog
from paperassist.native.theme import DIALOG_BG, WINDOW_BORDER, apply_theme

app = QApplication([])
apply_theme(app)
dialog = QDialog()
setup_dialog(dialog, "Outline")
dialog.show()
for w in range(680, 686):
    for h in range(560, 566):
        dialog.resize(w, h)
        app.processEvents()
        img = dialog.grab().toImage()
        dpr = img.devicePixelRatio()
        t = max(1, math.floor(dpr + 0.5))
        iw, ih = img.width(), img.height()
        cx, cy = iw // 2, ih // 2
        border = QColor(WINDOW_BORDER)
        bg = QColor(DIALOG_BG)
        edges = (
            [img.pixelColor(x, cy) for x in range(t + 1)],
            [img.pixelColor(iw - 1 - x, cy) for x in range(t + 1)],
            [img.pixelColor(cx, y) for y in range(t + 1)],
            [img.pixelColor(cx, ih - 1 - y) for y in range(t + 1)],
        )
        for idx, samples in enumerate(edges):
            if samples[:t] != [border] * t or samples[t] != bg:
                raise AssertionError((w, h, dpr, t, idx, [c.name() for c in samples]))
dialog.close()
"""
        tests_dir = str(Path(__file__).resolve().parent)
        for scale in ("1.25", "1.5"):
            with self.subTest(scale=scale):
                env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "QT_SCALE_FACTOR": scale, "PYTHONPATH": tests_dir}
                res = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_brand_icon_renders_transparent_corners_and_opaque_artwork(self):
        for size in (24, 64):
            with self.subTest(size=size):
                ic = brand_icon(size)
                self.assertFalse(ic.isNull())
                img = ic.pixmap(size, size).toImage()
                self.assertFalse(img.isNull())
                self.assertEqual(img.pixelColor(0, 0).alpha(), 0)
                center = img.pixelColor(img.width() // 2, img.height() // 2)
                self.assertEqual(center.alpha(), 255)
        pm = brand_pixmap(56)
        self.assertFalse(pm.isNull())
        pm_img = pm.toImage()
        self.assertEqual(pm_img.pixelColor(0, 0).alpha(), 0)
        self.assertEqual(pm_img.pixelColor(pm_img.width() // 2, pm_img.height() // 2).alpha(), 255)


if __name__ == '__main__':
    unittest.main()
