"""Persistent per-PDF bookmarks (reading marks) and the left-sidebar Bookmarks manager."""
from copy import deepcopy
import uuid

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QHBoxLayout, QInputDialog, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QVBoxLayout, QWidget)

from .theme import BOOKMARK_RED, FlowLayout, icon, set_props

MAX_BOOKMARK_LABEL = 120
SAME_SPOT_TOLERANCE = 0.015


def normalize_label(label: str) -> str:
    return " ".join(label.split())[:MAX_BOOKMARK_LABEL]


def _bookmark_sort_key(bookmark: dict) -> tuple[int, float, str]:
    return (bookmark["page"], bookmark["offset"], bookmark["id"])


class _BookmarkRenameEdit(QLineEdit):
    done = Signal(bool)  # True keeps the edited label

    def __init__(self, text: str, parent=None):
        super().__init__(text, parent, maxLength=MAX_BOOKMARK_LABEL)
        self.setPlaceholderText("Bookmark label…")
        self.setAccessibleName("Bookmark label")
        self.returnPressed.connect(lambda: self.done.emit(True))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.done.emit(False)
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.done.emit(True)


class BookmarksModel(QObject):
    """Reading marks for one PDF, backed by SQLite for library docs or memory for loose files."""
    changed = Signal()
    failed = Signal(str)

    def __init__(self, library=None, document_id=None, parent=None):
        super().__init__(parent)
        self.library = library
        self.document_id = document_id
        self.bookmarks: list[dict] = []
        self.active_id: str | None = None
        self.deleted: tuple[int, dict] | None = None
        self.error = ""
        if self.persistent:
            self.reload()

    @property
    def persistent(self) -> bool:
        return self.library is not None and self.document_id is not None

    def reload(self) -> bool:
        if not self.persistent:
            return True
        try:
            loaded = [deepcopy(b) for b in self.library.get_bookmarks(self.document_id) if isinstance(b, dict)]
            loaded.sort(key=_bookmark_sort_key)
            self.bookmarks = loaded
            self.error = ""
            if not any(b["id"] == self.active_id for b in self.bookmarks):
                self.active_id = self.bookmarks[-1]["id"] if self.bookmarks else None
            self.changed.emit()
            return True
        except Exception as error:
            return self._fail(error)

    def _fail(self, error) -> bool:
        self.error = str(error)
        self.failed.emit(self.error)
        return False

    def _write(self, change):
        try:
            items = (
                [deepcopy(b) for b in self.library.get_bookmarks(self.document_id) if isinstance(b, dict)]
                if self.persistent
                else deepcopy(self.bookmarks)
            )
            result = change(items)
            if result is None:
                return None
            items.sort(key=_bookmark_sort_key)
            if self.persistent:
                items = self.library.save_bookmarks(self.document_id, items)
            self.bookmarks, self.error = items, ""
            return result
        except Exception as error:
            self._fail(error)
            return None

    def add(self, page: int, offset: float, left: float = 0.0, label: str = "") -> tuple[dict | None, bool]:
        """Add a bookmark at 1-based page, or update an existing mark at nearly the same spot."""
        clean_label = normalize_label(label)
        clamped_left = max(0.0, min(1.0, float(left)))
        created = True
        target_id = None

        def change(items):
            nonlocal created, target_id
            existing = next(
                (b for b in items if b["page"] == page and abs(b["offset"] - offset) < SAME_SPOT_TOLERANCE),
                None,
            )
            if existing is not None:
                created = False
                existing["offset"] = float(offset)
                existing["left"] = clamped_left
                if clean_label:
                    existing["label"] = clean_label
                target_id = existing["id"]
                return existing
            entry = {
                "id": uuid.uuid4().hex,
                "page": int(page),
                "offset": float(offset),
                "left": clamped_left,
                "label": clean_label,
            }
            items.append(entry)
            target_id = entry["id"]
            return entry

        result = self._write(change)
        if result is None:
            return None, False
        self.active_id = target_id
        if created:
            self.deleted = None
        self.changed.emit()
        return self.find(target_id), created

    def rename(self, bookmark_id: str, label: str) -> bool:
        clean_label = normalize_label(label)

        def change(items):
            target = next((b for b in items if b["id"] == bookmark_id), None)
            if target is None:
                return None
            target["label"] = clean_label
            return target

        result = self._write(change)
        if result is None:
            return False
        self.changed.emit()
        return True

    def remove(self, bookmark_id: str) -> dict | None:
        removed_entry = None
        new_active = self.active_id

        def change(items):
            nonlocal removed_entry, new_active
            items.sort(key=_bookmark_sort_key)
            idx = next((i for i, b in enumerate(items) if b["id"] == bookmark_id), None)
            if idx is None:
                return None
            removed_entry = items.pop(idx)
            if self.active_id == bookmark_id:
                new_active = items[min(idx, len(items) - 1)]["id"] if items else None
            return (idx, removed_entry)

        result = self._write(change)
        if result is None:
            return None
        self.deleted = result
        self.active_id = new_active
        self.changed.emit()
        return removed_entry

    def undo_delete(self) -> bool:
        if self.deleted is None:
            return False
        index, entry = self.deleted

        def change(items):
            if any(b["id"] == entry["id"] for b in items):
                return entry
            items.insert(min(index, len(items)), deepcopy(entry))
            return entry

        result = self._write(change)
        if result is None:
            return False
        self.active_id = entry["id"]
        self.deleted = None
        self.changed.emit()
        return True

    def find(self, bookmark_id: str | None) -> dict | None:
        if not bookmark_id:
            return None
        return next((b for b in self.bookmarks if b["id"] == bookmark_id), None)

    def active(self) -> dict | None:
        if not self.bookmarks:
            return None
        return self.find(self.active_id) or self.bookmarks[-1]

    def next_after(self, bookmark_id: str) -> dict | None:
        if not self.bookmarks:
            return None
        if len(self.bookmarks) == 1:
            return self.bookmarks[0]
        idx = next((i for i, b in enumerate(self.bookmarks) if b["id"] == bookmark_id), None)
        if idx is None:
            return self.active()
        return self.bookmarks[(idx + 1) % len(self.bookmarks)]


class BookmarksPanel(QWidget):
    """Left-sidebar manager for adding, jumping to, renaming, and deleting bookmarks."""

    def __init__(self, controller):
        super().__init__()
        self.controller = controller
        self.view = None
        self._built = object()
        self._rows: list[tuple[dict, QWidget]] = []
        self._editing_id: str | None = None
        self._inline_editor: _BookmarkRenameEdit | None = None

        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(10, 8, 10, 8)
        self.column.setSpacing(6)

        self.status = QLabel(objectName="muted-note", wordWrap=True)
        self.column.addWidget(self.status)

        add_box = QWidget()
        add_flow = FlowLayout(add_box, margin=0, h_spacing=8, v_spacing=2)
        self.add_button = QPushButton("Add bookmark")
        self.add_button.setProperty("link", True)
        self.add_button.setToolTip("Set a reading mark at the current position (Ctrl+Shift+J)")
        self.add_button.clicked.connect(lambda _=False: controller.add_at_current())
        add_flow.addWidget(self.add_button)
        self.column.addWidget(add_box)

        self.scroll = QScrollArea(objectName="bookmarks-scroll", widgetResizable=True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.column.addWidget(self.scroll, 1)

        self.undo_button = QPushButton("Bookmark deleted · Undo")
        self.undo_button.clicked.connect(lambda: self.view and self.view.bookmarks_model.undo_delete())
        self.column.addWidget(self.undo_button)
        self.refresh(None)

    def keyPressEvent(self, event):
        if (
            self.view is not None
            and self._editing_id is None
            and event.modifiers() == Qt.NoModifier
            and event.key() in (Qt.Key_Delete, Qt.Key_Backspace)
        ):
            if active := self.view.bookmarks_model.active():
                self.view.delete_bookmark(active["id"])
                return
        super().keyPressEvent(event)

    def start_rename(self, bookmark_id: str):
        if not self.view or not self.view.bookmarks_model.find(bookmark_id):
            return
        self._editing_id = bookmark_id
        self.refresh(self.view)
        if self._inline_editor is not None:
            self._inline_editor.setFocus()
            self._inline_editor.selectAll()

    def _finish_rename(self, editor, bookmark_id: str, keep: bool):
        if editor is not self._inline_editor:
            return
        self._inline_editor = None
        self._editing_id = None
        text = editor.text()
        if keep and self.view is not None:
            self.view.bookmarks_model.rename(bookmark_id, text)
        self.refresh(self.view)

    def refresh(self, view):
        self.view = view
        model = view.bookmarks_model if view else None
        has_error = bool(model and model.error)
        set_props(self.status, tone="error" if has_error else "")
        if has_error:
            self.status.setText(f"Bookmarks unavailable: {model.error}")
        elif model and model.persistent:
            self.status.setText("Bookmarks on the active paper.")
        elif model:
            self.status.setText("Session bookmarks on the active paper.")
        else:
            self.status.setText("Open a paper to manage bookmarks.")
        self.add_button.setEnabled(bool(view and len(view.doc) > 0))
        bookmarks = list(model.bookmarks) if model else []
        if self._editing_id and not any(b["id"] == self._editing_id for b in bookmarks):
            self._editing_id = None
            self._inline_editor = None
        if (view, model, self._editing_id) != self._built or bookmarks != [b for b, _ in self._rows]:
            self._build_rows(view, model, bookmarks)
        active = model.active() if model else None
        active_id = active["id"] if active else None
        for bookmark, row in self._rows:
            set_props(row, selected=(active_id == bookmark["id"]))
        self.undo_button.setVisible(bool(model and model.deleted is not None))

    def _build_rows(self, view, model, bookmarks: list[dict]):
        self._built = (view, model, self._editing_id)
        self._rows = []
        self._inline_editor = None
        host = QWidget()
        rows = QVBoxLayout(host)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        for bookmark in bookmarks:
            row = QWidget(objectName="bookmark-row")
            row.setAttribute(Qt.WA_StyledBackground, True)
            column = QVBoxLayout(row)
            column.setContentsMargins(6, 8, 6, 8)
            column.setSpacing(4)
            if self._editing_id == bookmark["id"]:
                editor = _BookmarkRenameEdit(bookmark["label"], row)
                editor.done.connect(lambda keep, ed=editor, bid=bookmark["id"]: self._finish_rename(ed, bid, keep))
                self._inline_editor = editor
                column.addWidget(editor)
            else:
                top = QHBoxLayout()
                top.setContentsMargins(0, 0, 0, 0)
                top.setSpacing(6)
                badge = QLabel(row)
                badge.setPixmap(icon("bookmark", BOOKMARK_RED, 14).pixmap(14, 14))
                title = bookmark["label"] or f"Page {bookmark['page']}"
                display_title = title if len(title) <= 32 else title[:31] + "…"
                jump = QPushButton(display_title, row)
                jump.setProperty("link", True)
                jump.setToolTip(title)
                jump.setAccessibleName(f"Go to {title}")
                jump.clicked.connect(lambda _=False, bid=bookmark["id"]: view.jump_to_bookmark(bid, remember=True))
                top.addWidget(badge)
                top.addWidget(jump)
                if bookmark["label"]:
                    top.addWidget(QLabel(f"p. {bookmark['page']}", objectName="muted-note"))
                top.addStretch(1)
                column.addLayout(top)

                actions = FlowLayout(margin=0, h_spacing=12, v_spacing=2)
                rename = QPushButton("Rename", row)
                rename.setProperty("link", True)
                rename.clicked.connect(lambda _=False, bid=bookmark["id"]: self.start_rename(bid))
                remove = QPushButton("Delete", row)
                remove.setProperty("link", True)
                remove.clicked.connect(lambda _=False, bid=bookmark["id"]: view.delete_bookmark(bid))
                actions.addWidget(rename)
                actions.addWidget(remove)
                column.addLayout(actions)
            rows.addWidget(row)
            self._rows.append((deepcopy(bookmark), row))
        if model and not bookmarks:
            rows.addWidget(
                QLabel(
                    "No bookmarks yet. Press Ctrl+Shift+J or right-click a page to set a reading mark.",
                    objectName="muted-note",
                    wordWrap=True,
                )
            )
        rows.addStretch()
        old = self.scroll.takeWidget()
        self.scroll.setWidget(host)
        if old:
            old.deleteLater()


class BookmarksController(QObject):
    """Shares per-document BookmarksModels across open panes and drives the Bookmarks panel."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.models: dict[object, BookmarksModel] = {}
        self._views_by_key: dict[object, set] = {}
        self.panel = BookmarksPanel(self)
        if hasattr(window, "pane_added"):
            window.pane_added.connect(self.bind)

    def bind(self, pane):
        source = pane.view.doc.source
        if self.window.workspace and source.document_id is not None:
            if pane.key not in self.models:
                model = self.models[pane.key] = BookmarksModel(self.window.workspace.library, source.document_id, self)
                model.changed.connect(self.refresh)
                model.failed.connect(
                    lambda message: self.window.statusBar().showMessage(f"Could not save bookmark: {message}", 8000)
                )
            self._views_by_key.setdefault(pane.key, set()).add(pane.view)
            pane.view.set_bookmarks_model(self.models[pane.key])
            pane.released.connect(self._released)
        else:
            pane.view.bookmarks_model.changed.connect(self.refresh)
        pane.view.bookmark_manage_requested.connect(self.show_bookmarks)
        pane.view.bookmark_rename_requested.connect(
            lambda bid, view=pane.view: self.rename_bookmark(view, bid)
        )

    def _released(self):
        pane = self.sender()
        view, model = pane.view, pane.view.bookmarks_model
        if views := self._views_by_key.get(pane.key):
            views.discard(view)
            if not views:
                self._views_by_key.pop(pane.key, None)
        if model is None or not model.persistent:
            return
        model.changed.disconnect(view._bookmarks_changed)
        view.bookmarks_model = BookmarksModel(None, None, view)
        if pane.key not in self._views_by_key:
            self.models.pop(pane.key, None)
            model.deleteLater()

    def refresh(self, *_):
        pane = self.window.pane()
        self.panel.refresh(pane.view if pane else None)

    def show_bookmarks(self):
        self.window.set_columns(outline=True)
        self.window.navigation_switch.show_mode("bookmarks")
        self.refresh()

    def add_at_current(self):
        if pane := self.window.pane():
            pane.view.set_reading_mark()
            self.refresh()

    def rename_bookmark(self, view, bookmark_id: str):
        bookmark = view.bookmarks_model.find(bookmark_id)
        if bookmark is None:
            return
        if self.window.outline_column.isVisibleTo(self.window) and self.window.navigation_switch.mode == "bookmarks":
            self.panel.start_rename(bookmark_id)
            return
        text, ok = QInputDialog.getText(self.window, "Rename bookmark", "Bookmark label:", text=bookmark["label"])
        if ok:
            view.bookmarks_model.rename(bookmark_id, text)
