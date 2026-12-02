"""Generate application icons (SVG and 256x256 PNG) and desktop helpers for PaperAssist.

All desktop, Windows (.ico), and macOS (.icns) icons are derived from the master
asset at src/paperassist/native/assets/paperassist.png (shared with theme.brand_icon).
"""

from __future__ import annotations

import argparse
import base64
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

# Ensure offscreen Qt platform before importing QtGui/QtWidgets
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, QRectF, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter

MASTER_ICON = Path(__file__).resolve().parents[2] / "src" / "paperassist" / "native" / "assets" / "paperassist.png"
_APP: QGuiApplication | None = None


def _ensure_app() -> QGuiApplication:
    global _APP
    app = QGuiApplication.instance()
    if app is None:
        _APP = QGuiApplication(["generate_icons", "-platform", "offscreen"])
        app = _APP
    return app


def _render_icon(size: int = 256) -> QImage:
    """Render a crisp transparent RGBA QImage from MASTER_ICON with standard desktop padding."""
    _ensure_app()
    source = QImage(str(MASTER_ICON))
    if source.isNull():
        raise FileNotFoundError(f"Master icon asset missing or unreadable: {MASTER_ICON}")

    image = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)

    # Standard desktop badge padding (~12px inset on 256x256 -> 232x232 badge)
    inset = max(1, round(size * 12 / 256)) if size >= 24 else 1
    inner = max(1, size - 2 * inset)
    scaled = source.scaled(inner, inner, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    ox = (size - scaled.width()) / 2.0
    oy = (size - scaled.height()) / 2.0
    painter.drawImage(QRectF(ox, oy, scaled.width(), scaled.height()), scaled)
    painter.end()
    return image


def quote_exec_path(path: str | Path) -> str:
    """Format an executable path for Freedesktop Exec= desktop entry key.

    Per the Freedesktop Desktop Entry Specification:
    If the path contains spaces or special characters, it must be enclosed
    in double quotes, with backslashes, double quotes, dollar signs, and
    backticks escaped with backslashes.
    """
    path_str = str(path)
    if any(c in path_str for c in (" ", "\t", '"', "\\", "$", "`")):
        escaped = (
            path_str.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("`", "\\`")
            .replace("$", "\\$")
        )
        return f'"{escaped}"'
    return path_str


def generate_svg(output_path: Path) -> str:
    """Write the scalable SVG icon (wrapping the 256x256 RGBA PNG) to output_path."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    image = _render_icon(256)
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    image.save(buf, "PNG")
    encoded = base64.b64encode(bytes(buf.data())).decode("ascii")
    buf.close()
    svg_text = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
        ' version="1.1" width="256" height="256" viewBox="0 0 256 256">\n'
        "  <title>PaperAssist</title>\n"
        "  <desc>PaperAssist application icon</desc>\n"
        f'  <image x="0" y="0" width="256" height="256" href="data:image/png;base64,{encoded}"'
        f' xlink:href="data:image/png;base64,{encoded}"/>\n'
        "</svg>\n"
    )
    output_path.write_text(svg_text, encoding="utf-8")
    return svg_text


def generate_png(output_path: Path, size: int = 256) -> None:
    """Render a crisp RGBA PNG icon using PySide6 offscreen."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    image = _render_icon(size)
    image.save(str(output_path), "PNG")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate PaperAssist desktop icons.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Target directory for generated icons (default: script directory)",
    )
    parser.add_argument("--icns", type=Path, help="Also generate a macOS ICNS icon (requires iconutil)")
    parser.add_argument("--ico", type=Path, help="Also generate a Windows ICO icon")
    args = parser.parse_args()

    out_dir = args.output_dir
    svg_file = out_dir / "paperassist.svg"
    png_file = out_dir / "paperassist.png"

    generate_svg(svg_file)
    generate_png(png_file)
    if args.ico:
        args.ico.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="paperassist-icon-") as temporary:
            images = []
            for size in (16, 32, 48, 64, 128, 256):
                path = Path(temporary) / f"{size}.png"
                generate_png(path, size)
                images.append((size, path.read_bytes()))
            header = struct.pack("<HHH", 0, 1, len(images))
            offset = len(header) + 16 * len(images)
            entries = []
            for size, data in images:
                entries.append(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset))
                offset += len(data)
            args.ico.write_bytes(header + b"".join(entries) + b"".join(data for _, data in images))
    if args.icns:
        args.icns.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="paperassist-icon-") as temporary:
            iconset = Path(temporary) / "PaperAssist.iconset"
            iconset.mkdir()
            for size in (16, 32, 128, 256, 512):
                for scale in (1, 2):
                    suffix = "@2x" if scale == 2 else ""
                    generate_png(iconset / f"icon_{size}x{size}{suffix}.png", size * scale)
            subprocess.run(["iconutil", "-c", "icns", "-o", str(args.icns), str(iconset)], check=True)
    print(f"Generated {svg_file} ({svg_file.stat().st_size} bytes)")
    print(f"Generated {png_file} ({png_file.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
