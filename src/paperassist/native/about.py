"""About dialog: version, license, active library path, and installed runtime components."""
from importlib import metadata

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QVBoxLayout

import paperassist

from .dialogs import setup_dialog
from .theme import brand_pixmap

# PySide6 ships as PySide6-Essentials in minimal native installs and as PySide6 in full ones.
COMPONENTS = (
    ("Qt for Python (PySide6)", ("PySide6", "PySide6-Essentials")),
    ("PDFium through pypdfium2", ("pypdfium2",)),
    ("pypdf", ("pypdf",)),
)


def component_info(distributions):
    """Read version and license from installed package metadata, supporting PEP 639 License-Expression."""
    for name in distributions:
        try:
            meta = metadata.metadata(name)
            break
        except metadata.PackageNotFoundError:
            continue
    else:
        return "not installed", "unknown license"
    lic = (meta.get("License-Expression") or meta.get("License") or "").strip()
    if not lic or lic.upper() == "UNKNOWN":
        classifiers = [
            item.rsplit("::", 1)[-1].strip()
            for item in (meta.get_all("Classifier") or ())
            if item.startswith("License ::")
        ]
        lic = ", ".join(classifiers) or "unknown license"
    return meta["Version"], lic.splitlines()[0].strip()


class AboutDialog(QDialog):
    def __init__(self, host):
        super().__init__(host, objectName="about-dialog")
        self.host = host
        self.setMinimumWidth(420)
        layout, self.heading_label = setup_dialog(self, "About PaperAssist", spacing=8)
        layout.removeWidget(self.heading_label)

        self.icon_label = QLabel(objectName="about-icon", alignment=Qt.AlignTop | Qt.AlignHCenter)
        self.summary_label = self._selectable(
            f"PaperAssist {paperassist.__version__}: a lightweight local reader and shared library "
            "for research papers."
        )
        header_text = QVBoxLayout()
        header_text.setContentsMargins(0, 0, 0, 0)
        header_text.setSpacing(4)
        header_text.addWidget(self.heading_label)
        header_text.addWidget(self.summary_label)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 2)
        header.setSpacing(14)
        header.addWidget(self.icon_label, 0, Qt.AlignTop)
        header.addLayout(header_text, 1)
        layout.addLayout(header)

        self.license_label = self._selectable("License: GPL-3.0-or-later", muted=True)
        self.library_label = self._selectable("", muted=True)
        self.components_label = self._selectable("", muted=True)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        self._close_button = buttons.button(QDialogButtonBox.Close)

        for widget in (self.license_label, self.library_label, self.components_label, buttons):
            layout.addWidget(widget)

        self._sync_icon()
        self.finished.connect(lambda _: host.activateWindow())
        # Package metadata is read on open: reading it costs a noticeable part of window startup.

    def _sync_icon(self):
        side = max(56, round(self.fontMetrics().height() * 3.1))
        self.icon_label.setPixmap(brand_pixmap(side))
        self.icon_label.setFixedSize(side, side)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange) and hasattr(self, "icon_label"):
            self._sync_icon()

    def _selectable(self, text, muted=False):
        label = QLabel(text, wordWrap=True, textInteractionFlags=Qt.TextSelectableByMouse)
        if muted:
            label.setObjectName("muted-note")
        return label

    def refresh(self):
        library = str(self.host.workspace.data_dir) if self.host.workspace is not None else "No library open"
        self.library_label.setText(f"Library: {library}")
        lines = ["{} {} ({})".format(title, *component_info(names)) for title, names in COMPONENTS]
        self.components_label.setText("Components:\n" + "\n".join(lines))

    def text_content(self):
        return "\n".join(label.text() for label in (
            self.summary_label, self.license_label, self.library_label, self.components_label))

    def open_about(self):
        self.refresh()
        self.adjustSize()
        self.open()
        self.activateWindow()
        self._close_button.setFocus()
