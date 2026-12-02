"""Tests for PaperAssist desktop entry, application icons, and launch contract."""

from __future__ import annotations

import configparser
import os
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_DIR = REPO_ROOT / "packaging" / "desktop"
DESKTOP_FILE = DESKTOP_DIR / "paperassist.desktop"
SVG_FILE = DESKTOP_DIR / "paperassist.svg"
PNG_FILE = DESKTOP_DIR / "paperassist.png"
GENERATE_SCRIPT = DESKTOP_DIR / "generate_icons.py"
SAMPLE_PDF = REPO_ROOT / "tests" / "fixtures" / "pdfjs-annotations.pdf"
FROZEN_BINARY = REPO_ROOT / "dist" / "PaperAssist" / "PaperAssist"

# Import helper from generate_icons
sys.path.insert(0, str(DESKTOP_DIR))
from generate_icons import quote_exec_path  # noqa: E402


class DesktopEntryTestCase(unittest.TestCase):
    """Test suite for desktop file specification, icon assets, and unrelated-CWD launching."""

    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(prefix="pa-desk-test-")
        self.test_root = Path(self._temp_dir.name)
        self.fake_home = self.test_root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)

        self.env = os.environ.copy()
        self.env["HOME"] = str(self.fake_home)
        self.env["QT_QPA_PLATFORM"] = "offscreen"

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def test_desktop_entry_fields(self) -> None:
        """Validate desktop file follows Freedesktop 1.0 specification and brand requirements."""
        self.assertTrue(DESKTOP_FILE.is_file(), f"Missing desktop entry: {DESKTOP_FILE}")

        content = DESKTOP_FILE.read_text(encoding="utf-8")
        lines = content.splitlines()

        # 1. Header comment
        self.assertTrue(
            any(line.strip() == "# Managed-By: PaperAssist-Linux-Installer" for line in lines),
            "Desktop file must contain '# Managed-By: PaperAssist-Linux-Installer' header",
        )

        # 2. Parse INI format
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(content)

        self.assertIn("Desktop Entry", config.sections(), "Missing [Desktop Entry] section")
        entry = config["Desktop Entry"]

        self.assertEqual(entry.get("Version"), "1.0")
        self.assertEqual(entry.get("Type"), "Application")
        self.assertEqual(entry.get("Name"), "PaperAssist")
        self.assertEqual(entry.get("GenericName"), "Research Paper Reader")
        self.assertEqual(
            entry.get("Comment"),
            "Read research PDFs locally and consult cited references",
        )
        self.assertEqual(entry.get("Exec"), "paperassist %F")
        self.assertEqual(entry.get("Icon"), "paperassist")
        self.assertEqual(entry.get("Terminal"), "false")
        self.assertEqual(entry.get("Categories"), "Office;Viewer;Science;Literature;")
        self.assertEqual(
            entry.get("Keywords"),
            "PDF;research;papers;citations;bibliography;academic;",
        )
        self.assertEqual(entry.get("StartupNotify"), "true")
        self.assertEqual(entry.get("StartupWMClass"), "PaperAssist")

    def test_pdf_handler_accepts_files_without_forcing_a_default(self) -> None:
        """Declare PDF support and file arguments; the desktop user chooses the default reader."""
        content = DESKTOP_FILE.read_text(encoding="utf-8")
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(content)
        entry = config["Desktop Entry"]

        self.assertEqual(entry.get('MimeType'), 'application/pdf;')
        self.assertEqual(entry.get('Exec'), 'paperassist %F')
        self.assertNotIn('X-Default', entry)

    def test_desktop_file_validate(self) -> None:
        """Run freedesktop desktop-file-validate validator if installed."""
        validator = shutil.which("desktop-file-validate")
        if not validator:
            self.skipTest("desktop-file-validate is not installed on this system")

        res = subprocess.run(
            [validator, str(DESKTOP_FILE)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"desktop-file-validate failed on {DESKTOP_FILE}:\n{res.stdout}\n{res.stderr}",
        )

    def test_desktop_file_validate_with_spaces_in_exec(self) -> None:
        """Verify desktop-file-validate accepts Exec paths with spaces when properly quoted."""
        validator = shutil.which("desktop-file-validate")
        if not validator:
            self.skipTest("desktop-file-validate is not installed on this system")

        spaced_exec = quote_exec_path("/tmp/dir with spaces/paperassist-app/PaperAssist")
        self.assertTrue(spaced_exec.startswith('"') and spaced_exec.endswith('"'))

        custom_desktop = self.test_root / "paperassist-spaced.desktop"
        content = DESKTOP_FILE.read_text(encoding="utf-8")
        modified = "\n".join(
            f"Exec={spaced_exec}" if line.startswith("Exec=") else line
            for line in content.splitlines()
        )
        custom_desktop.write_text(modified, encoding="utf-8")

        res = subprocess.run(
            [validator, str(custom_desktop)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"desktop-file-validate failed on spaced Exec desktop file:\n{res.stdout}\n{res.stderr}",
        )

    def test_quote_exec_path_helper(self) -> None:
        """Test the Freedesktop Exec= quoting and escaping helper."""
        # Simple path without spaces or quotes remains unquoted
        self.assertEqual(quote_exec_path("/usr/bin/paperassist"), "/usr/bin/paperassist")

        # Paths with spaces must be enclosed in quotes
        quoted_space = quote_exec_path("/home/user name/.local/bin/paperassist")
        self.assertEqual(quoted_space, '"/home/user name/.local/bin/paperassist"')

        # Special characters $, `, ", \ must be escaped
        special_path = '/home/user/app "$test"`dir\\PaperAssist'
        quoted_special = quote_exec_path(special_path)
        self.assertTrue(quoted_special.startswith('"') and quoted_special.endswith('"'))
        self.assertIn('\\"', quoted_special)
        self.assertIn("\\$", quoted_special)
        self.assertIn("\\`", quoted_special)
        self.assertIn("\\\\", quoted_special)

    def _decode_svg_png(self, svg_path: Path) -> bytes:
        import base64

        root = ET.fromstring(svg_path.read_text(encoding="utf-8"))
        self.assertTrue(root.tag.endswith("svg"), f"Root tag should be svg, got {root.tag}")
        self.assertEqual(root.get("width"), "256")
        self.assertEqual(root.get("height"), "256")
        self.assertEqual(root.get("viewBox"), "0 0 256 256")

        titles = [e for e in root.iter() if e.tag.endswith("title")]
        self.assertTrue(titles and titles[0].text == "PaperAssist")

        images = [e for e in root.iter() if e.tag.endswith("image")]
        self.assertTrue(len(images) >= 1, "SVG must contain embedded PNG image")
        href = images[0].get("href") or images[0].get("{http://www.w3.org/1999/xlink}href") or ""
        prefix = "data:image/png;base64,"
        self.assertTrue(href.startswith(prefix), "SVG image must embed base64 PNG data")
        decoded = base64.b64decode(href[len(prefix):])
        self.assertEqual(decoded[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", decoded[16:24]), (256, 256))
        return decoded

    def test_svg_icon_validity(self) -> None:
        """Verify scalable SVG icon is valid XML, standard dimensions, and embeds a 256x256 PNG."""
        self.assertTrue(SVG_FILE.is_file(), f"Missing SVG icon: {SVG_FILE}")
        self._decode_svg_png(SVG_FILE)

    def test_png_icon_magic_and_dimensions(self) -> None:
        """Verify PNG icon has standard magic bytes, 256x256 dimensions, and artwork tokens."""
        self.assertTrue(PNG_FILE.is_file(), f"Missing PNG icon: {PNG_FILE}")

        png_data = PNG_FILE.read_bytes()
        # Standard 8-byte PNG header: \x89PNG\r\n\x1a\n
        self.assertEqual(
            png_data[:8],
            b"\x89PNG\r\n\x1a\n",
            "File does not have PNG magic header",
        )

        # IHDR chunk dimensions (width and height at bytes 16-24)
        width, height = struct.unpack(">II", png_data[16:24])
        self.assertEqual(width, 256, f"Expected PNG width 256, got {width}")
        self.assertEqual(height, 256, f"Expected PNG height 256, got {height}")

        # Check using PySide6 QImage
        from PySide6.QtGui import QImage

        qimg = QImage(str(PNG_FILE))
        self.assertFalse(qimg.isNull(), "QImage failed to load PNG icon")
        self.assertEqual(qimg.width(), 256)
        self.assertEqual(qimg.height(), 256)
        self.assertTrue(qimg.hasAlphaChannel())

        # All four corners outside rounded badge are transparent
        for corner in ((0, 0), (255, 0), (0, 255), (255, 255)):
            self.assertEqual(qimg.pixelColor(*corner).alpha(), 0)

        # Inside badge is opaque dark warm brown
        badge_px = qimg.pixelColor(32, 128)
        self.assertEqual(badge_px.alpha(), 255)
        self.assertGreater(badge_px.red(), badge_px.blue())
        self.assertLess(badge_px.lightness(), 120)

        # Center area contains brighter cream/gold artwork (non-uniform badge)
        has_light_artwork = any(
            qimg.pixelColor(x, y).lightness() > 180
            for y in range(88, 168, 4)
            for x in range(88, 168, 4)
        )
        self.assertTrue(has_light_artwork)

    def test_generate_icons_script(self) -> None:
        """Verify generate_icons.py generates both SVG and PNG deterministically."""
        self.assertTrue(GENERATE_SCRIPT.is_file())

        out_dir = self.test_root / "generated_icons"
        cmd = [
            sys.executable,
            str(GENERATE_SCRIPT),
            "--output-dir",
            str(out_dir),
            "--ico",
            str(out_dir / "PaperAssist.ico"),
        ]
        res = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
        self.assertEqual(
            res.returncode,
            0,
            f"generate_icons.py failed:\n{res.stdout}\n{res.stderr}",
        )

        gen_svg = out_dir / "paperassist.svg"
        gen_png = out_dir / "paperassist.png"
        self.assertTrue(gen_svg.is_file())
        self.assertTrue(gen_png.is_file())

        # PNG dimensions and SVG payload must match locally and render equivalent pixels across hosts
        data = gen_png.read_bytes()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        w, h = struct.unpack(">II", data[16:24])
        self.assertEqual((w, h), (256, 256))

        gen_svg_png = self._decode_svg_png(gen_svg)
        self.assertEqual(gen_svg_png, data)

        ref_svg_png = self._decode_svg_png(SVG_FILE)
        from PySide6.QtGui import QImage

        gen_img = QImage.fromData(gen_svg_png, "PNG").convertToFormat(QImage.Format_RGBA8888)
        ref_img = QImage.fromData(ref_svg_png, "PNG").convertToFormat(QImage.Format_RGBA8888)
        self.assertEqual((gen_img.width(), gen_img.height()), (256, 256))
        self.assertEqual((ref_img.width(), ref_img.height()), (256, 256))
        max_diff = 0
        for y in range(0, 256, 4):
            for x in range(0, 256, 4):
                a = gen_img.pixelColor(x, y)
                b = ref_img.pixelColor(x, y)
                max_diff = max(
                    max_diff,
                    abs(a.red() - b.red()),
                    abs(a.green() - b.green()),
                    abs(a.blue() - b.blue()),
                    abs(a.alpha() - b.alpha()),
                )
        self.assertLessEqual(max_diff, 6)

        ico = (out_dir / "PaperAssist.ico").read_bytes()
        self.assertEqual(struct.unpack_from("<HHH", ico), (0, 1, 6))
        for index, size in enumerate((16, 32, 48, 64, 128, 256)):
            width, height, _, _, planes, depth, length, offset = struct.unpack_from("<BBBBHHII", ico, 6 + index * 16)
            self.assertEqual((width or 256, height or 256, planes, depth), (size, size, 1, 32))
            image = ico[offset:offset + length]
            self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack_from(">II", image, 16), (size, size))

    def _get_target_binary(self) -> tuple[list[str], dict[str, str]]:
        """Return ([executable, ...], env) targeting the frozen binary or native module."""
        env = self.env.copy()
        if FROZEN_BINARY.is_file() and os.access(FROZEN_BINARY, os.X_OK):
            return [str(FROZEN_BINARY)], env
        # Fallback to python -m paperassist.native
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        return [sys.executable, "-m", "paperassist.native"], env

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux launcher uses a POSIX shell")
    def test_launch_wrapper_in_spaced_path_from_unrelated_cwd(self) -> None:
        """Verify launching via a POSIX wrapper script in a spaced path from an unrelated CWD."""
        self.assertTrue(SAMPLE_PDF.is_file(), f"Sample PDF missing: {SAMPLE_PDF}")

        target_cmd, base_env = self._get_target_binary()

        spaced_dir = self.test_root / "dir with spaces" / "paperassist-bin"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        wrapper_path = spaced_dir / "paperassist"

        escaped_target = " ".join(shlex.quote(arg) for arg in target_cmd)
        wrapper_content = f"""#!/bin/sh
exec {escaped_target} "$@"
"""
        wrapper_path.write_text(wrapper_content, encoding="utf-8")
        wrapper_path.chmod(0o755)

        # Unrelated current working directory
        unrelated_cwd = self.test_root / "completely unrelated cwd"
        unrelated_cwd.mkdir(parents=True, exist_ok=True)

        res = subprocess.run(
            [str(wrapper_path), "--self-test", str(SAMPLE_PDF)],
            cwd=str(unrelated_cwd),
            env=base_env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        self.assertEqual(
            res.returncode,
            0,
            f"Wrapper launch failed from {unrelated_cwd}:\nstdout: {res.stdout}\nstderr: {res.stderr}",
        )
        self.assertIn("self-test ok", res.stdout)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Freedesktop launcher requires Linux")
    def test_desktop_exec_command_execution_from_unrelated_cwd(self) -> None:
        """Verify launching via desktop Exec= line quoting paths with spaces from an unrelated CWD."""
        target_cmd, base_env = self._get_target_binary()

        # Create wrapper at path with spaces
        spaced_dir = self.test_root / "app folder with spaces"
        spaced_dir.mkdir(parents=True, exist_ok=True)
        launcher = spaced_dir / "PaperAssist"

        escaped_target = " ".join(shlex.quote(arg) for arg in target_cmd)
        launcher.write_text(f'#!/bin/sh\nexec {escaped_target} "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)

        # Construct desktop entry Exec line with Freedesktop quoting
        exec_value = quote_exec_path(launcher)

        # Simulate desktop environment: parse Exec line per Freedesktop spec
        cmd = shlex.split(exec_value)
        cmd.extend(["--self-test", str(SAMPLE_PDF)])

        unrelated_cwd = self.test_root / "unrelated desktop cwd"
        unrelated_cwd.mkdir(parents=True, exist_ok=True)

        res = subprocess.run(
            cmd,
            cwd=str(unrelated_cwd),
            env=base_env,
            capture_output=True,
            text=True,
            timeout=15,
        )

        self.assertEqual(
            res.returncode,
            0,
            f"Desktop Exec command failed:\nstdout: {res.stdout}\nstderr: {res.stderr}",
        )
        self.assertIn("self-test ok", res.stdout)


if __name__ == "__main__":
    unittest.main()
