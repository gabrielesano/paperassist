"""Exact-file sidecar notes and the right-column comment composer."""
from copy import deepcopy
import math
import re

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QAction, QGuiApplication, QTextCursor
from PySide6.QtWidgets import QLabel, QPushButton, QScrollArea, QTextEdit, QVBoxLayout, QWidget

from .theme import FlowLayout, set_props

DEFAULT_COLOR = "#aa700f"


def quote(note):
    return note.get("quote") or note.get("selection") or ""


def note_color(note):
    value = note.get("color", "")
    return value if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) else DEFAULT_COLOR


def format_notes_markdown(title: str, notes: list[dict], citation: str = "") -> str:
    """Format a paper's saved comments as readable Markdown."""
    sections = [f"# {title or 'Notes'}"]
    if citation:
        sections.append(f"*{citation}*")
    for note in notes:
        if not isinstance(note, dict):
            continue
        lines = [f"## Page {note.get('page', '?')}"]
        if quoted := quote(note).strip():
            lines.append("\n".join(f"> {line}" for line in quoted.splitlines()))
        if body := str(note.get("text", "")).strip():
            lines.append(body)
        sections.append("\n\n".join(lines))
    return "\n\n".join(sections) + "\n"


def line_bands(rects, vertical=False):
    def inside(a, b):
        return a.x0 >= b.x0 - .5 and a.y0 >= b.y0 - .5 and a.x1 <= b.x1 + .5 and a.y1 <= b.y1 + .5
    rects = [rect for i, rect in enumerate(rects) if not any(
        j != i and inside(rect, other) and (not inside(other, rect) or j < i) for j, other in enumerate(rects))]
    along, across = (1, 0) if vertical else (0, 1)
    lines = []
    for rect in sorted(rects, key=lambda rect: rect[along]):
        for i, line in enumerate(lines):
            thickness, other = rect[across + 2] - rect[across], line[across + 2] - line[across]
            if (abs((rect[across] + rect[across + 2] - line[across] - line[across + 2]) / 2) < min(thickness, other) * .4
                    and rect[along] - line[along + 2] <= max(thickness, other) * 2):
                lines[i] = line.union(rect)
                break
        else:
            lines.append(rect)
    return lines


def note_rects(note, pdf):
    """Read PDF.js user-space anchors through the same crop/rotation map as text."""
    anchor = note.get("anchor")
    if not isinstance(anchor, dict) or anchor.get("version") != 1:
        return []
    result = []
    parts = anchor.get("pages")
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, dict):
            continue
        page = part.get("page")
        if type(page) is not int or not 1 <= page <= len(pdf.sizes):
            continue
        bands, frame = [], pdf.frame(page - 1)
        rects = part.get("rects")
        for rect in rects if isinstance(rects, list) else []:
            if (isinstance(rect, (list, tuple)) and len(rect) == 4 and
                    all(type(value) in (int, float) and math.isfinite(value) for value in rect)):
                band = frame.rect(*rect)
                if band.width > 0 and band.height > 0:
                    bands.append(band)
        # Anchor boxes describe displayed text; page rotation alone says nothing
        # about its baseline. Small punctuation must not outweigh a full word span.
        span = max(bands, key=lambda rect: rect.width * rect.height, default=None)
        vertical = span is not None and span.height > 3 * span.width
        result.extend((page - 1, rect) for rect in line_bands(bands, vertical=vertical))
    return result


def capture_anchor(view, *, whole_document=False):
    pages = {}
    selection = list(view.all_text_lines() if whole_document else view.selected_lines())
    for page, rect, _ in selection:
        frame = view.doc.pdf.frame(page)
        a, b = frame.to_pdf(rect.x0, rect.y0), frame.to_pdf(rect.x1, rect.y1)
        pages.setdefault(page + 1, []).append([min(a[0], b[0]), min(a[1], b[1]),
                                               max(a[0], b[0]), max(a[1], b[1])])
    quote = view.doc.flowing_text(selection, complete=whole_document or view.all_selected).strip()
    if not quote:
        return None
    return {"page": min(pages), "quote": quote,
            "anchor": {"version": 1, "pages": [{"page": page, "rects": rects} for page, rects in pages.items()]}}


class NotesModel(QObject):
    changed = Signal()
    failed = Signal(str)

    def __init__(self, library, document_id, parent=None):
        super().__init__(parent)
        self.library, self.document_id = library, document_id
        self.notes, self.deleted = [], None
        self.error = ""
        self.reload()

    def reload(self):
        try:
            self.notes = self.library.get_notes(self.document_id)
            self.error = ""
            self.changed.emit()
            return True
        except Exception as error:
            return self._fail(error)

    def _fail(self, error):
        self.error = str(error)
        self.failed.emit(self.error)
        return False

    def _write(self, change):
        try:
            notes = self.library.get_notes(self.document_id)
            result = change(notes)
            self.library.save_notes(self.document_id, notes)
            self.notes, self.error = notes, ""
            return result
        except Exception as error:
            self._fail(error)
            return None

    def append(self, note):
        result = self._write(lambda notes: notes.append(deepcopy(note)) or True)
        if result:
            self.deleted = None
            self.changed.emit()
        return bool(result)

    def update(self, note, color=None, *, text=None):
        deleting = color is None and text is None
        def change(notes):
            try:
                index = notes.index(note)
            except ValueError:
                raise ValueError("Comment changed; refresh and try again.") from None
            if deleting:
                removed = notes.pop(index)
                return index, removed
            updated = dict(notes[index])
            if color is not None:
                updated["color"] = color
            if text is not None:
                updated["text"] = text
            notes[index] = updated
            return updated
        result = self._write(change)
        if result is None:
            return False
        self.deleted = result if deleting else None
        self.changed.emit()
        return True

    def undo_delete(self):
        if self.deleted is None:
            return False
        index, note = self.deleted
        if self._write(lambda notes: notes.insert(min(index, len(notes)), deepcopy(note)) or True):
            self.deleted = None
            self.changed.emit()
            return True
        return False


class CommentsPanel(QWidget):
    def __init__(self, controller):
        super().__init__()
        self.controller, self.view = controller, None
        self._built, self._rows = object(), []
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(10, 8, 10, 8)
        self.column.setSpacing(6)
        self.status = QLabel(objectName="muted-note", wordWrap=True)
        self.column.addWidget(self.status)

        self.add_box = QWidget()
        add_flow = FlowLayout(self.add_box, margin=0, h_spacing=8, v_spacing=2)
        self.add = QPushButton("Add comment")
        self.add.setProperty("link", True)
        self.add.clicked.connect(lambda _=False: controller.compose())
        self.copy_notes = QPushButton("Copy notes")
        self.copy_notes.setProperty("link", True)
        self.copy_notes.setToolTip("Copy all saved comments on this paper as Markdown")
        self.copy_notes.clicked.connect(self._copy_notes)
        add_flow.addWidget(self.add)
        add_flow.addWidget(self.copy_notes)
        self.column.addWidget(self.add_box)

        self.composer = QWidget()
        form = QVBoxLayout(self.composer)
        form.setContentsMargins(0, 2, 0, 8)
        form.setSpacing(6)
        self.head = QLabel(objectName="muted-note", wordWrap=True, textFormat=Qt.PlainText)
        self.quote_preview = QLabel(objectName="comment-quote", wordWrap=True, textFormat=Qt.PlainText)
        self.text = QTextEdit(placeholderText="Write a comment…", objectName="comment-text")
        self.text.setAccessibleName("Comment text")
        self.text.setMaximumHeight(130)
        self.text.textChanged.connect(self._typed)

        actions_flow = FlowLayout(margin=0, h_spacing=8, v_spacing=4)
        self.save_button = QPushButton("Save comment")
        self.save_button.setProperty("primary", True)
        cancel = QPushButton("Cancel")
        self.save_button.clicked.connect(lambda: controller.save_draft(controller.window.pane()))
        cancel.clicked.connect(lambda: controller.discard_draft(controller.window.pane()))
        actions_flow.addWidget(self.save_button)
        actions_flow.addWidget(cancel)

        form.addWidget(self.head)
        form.addWidget(self.quote_preview)
        form.addWidget(self.text)
        form.addLayout(actions_flow)
        self.column.addWidget(self.composer)

        self.scroll = QScrollArea(objectName="comments-scroll", widgetResizable=True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.column.addWidget(self.scroll, 1)
        self.undo = QPushButton("Comment deleted · Undo")
        self.undo.clicked.connect(lambda: self.view and self.view.notes_model.undo_delete())
        self.column.addWidget(self.undo)
        self.refresh(None)

    def _typed(self):
        if self.view and self.view.comment_draft is not None:
            self.view.comment_draft["text"] = self.text.toPlainText()
            self.save_button.setEnabled(bool(self.text.toPlainText().strip()))
            self.controller.draft_changed.emit()

    def keyPressEvent(self, event):
        # Keys the list and buttons leave unhandled act on the selected comment, as in the PDF.
        if self.view and self.view.selected_comment is not None and event.modifiers() == Qt.NoModifier:
            if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
                return self.view.delete_annotation()
            if event.key() == Qt.Key_Escape:
                return self.view.select_comment(None)
        super().keyPressEvent(event)

    def refresh(self, view):
        self.view = view
        model = view.notes_model if view else None
        has_error = bool(model and model.error)
        set_props(self.status, tone="error" if has_error else "")
        self.status.setText(("Comments unavailable: " + model.error) if has_error else
                            "Comments belong to the active paper." if model else
                            "Comments are available for papers in the library.")
        self.add.setEnabled(model is not None)
        draft = view.comment_draft if view else None
        self.composer.setVisible(draft is not None)
        self.add_box.setVisible(draft is None)
        self.add.setVisible(draft is None)
        if draft is not None:
            editing = "_editing" in draft
            self.head.setText(f"{'Edit comment' if editing else 'Comment'} · Page {draft['page']}")
            snippet = "All selectable text" if draft.get("all_text") else quote(draft)
            self.quote_preview.setText(snippet or "Page comment. Select PDF text to anchor it to a phrase.")
            if self.text.toPlainText() != draft.get("text", ""):
                self.text.blockSignals(True)
                self.text.setPlainText(draft.get("text", ""))
                self.text.blockSignals(False)
            self.save_button.setEnabled(bool(draft.get("text", "").strip()))
        notes = [note for note in (model.notes if model else []) if isinstance(note, dict)]
        self.copy_notes.setVisible(draft is None and bool(notes))
        self.copy_notes.setEnabled(bool(notes))
        if (view, model) != self._built or notes != [note for note, _ in self._rows]:
            self._build_rows(view, model, notes)
        selected = view.selected_comment if view else None
        for note, row in self._rows:
            set_props(row, selected=(selected == note))
        self.undo.setVisible(bool(model and model.deleted is not None))

    def _copy_notes(self):
        if not self.view or not self.view.notes_model:
            return
        notes = [note for note in self.view.notes_model.notes if isinstance(note, dict)]
        if not notes:
            return
        source = self.view.doc.source
        pages = len(self.view.doc)
        citation = source.citation(f"{pages} page{'s' if pages != 1 else ''}") if hasattr(source, "citation") else ""
        QGuiApplication.clipboard().setText(format_notes_markdown(source.title, notes, citation))
        window = self.controller.window
        if hasattr(window, "statusBar"):
            window.statusBar().showMessage(f"Copied {len(notes)} comment{'s' if len(notes) != 1 else ''} as Markdown.", 4500)

    def _build_rows(self, view, model, notes):
        self._built, self._rows = (view, model), []
        host = QWidget()
        rows = QVBoxLayout(host)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        for note in notes:
            row = QWidget(objectName="comment-row")
            row.setAttribute(Qt.WA_StyledBackground, True)
            column = QVBoxLayout(row)
            column.setContentsMargins(6, 8, 6, 10)
            column.setSpacing(5)
            header = FlowLayout(margin=0, h_spacing=12, v_spacing=2)
            jump = QPushButton(f"Page {note.get('page', '?')}")
            jump.setProperty("link", True)
            jump.clicked.connect(lambda _=False, note=note: view.select_comment(note, scroll=True))
            edit = QPushButton("Edit comment")
            edit.setProperty("link", True)
            edit.clicked.connect(lambda _=False, note=note: getattr(self.controller, "edit_note", lambda _n: None)(note))
            remove = QPushButton("Delete comment")
            remove.setProperty("link", True)
            remove.clicked.connect(lambda _=False, note=note: model.update(note))
            header.addWidget(jump)
            header.addWidget(edit)
            header.addWidget(remove)
            column.addLayout(header)
            if quote(note):
                selected = QLabel(str(quote(note)), objectName="comment-quote", wordWrap=True, textFormat=Qt.PlainText)
                selected.setTextInteractionFlags(Qt.TextSelectableByMouse)
                column.addWidget(selected)
            text = QLabel(str(note.get("text", "")), wordWrap=True, textFormat=Qt.PlainText)
            text.setTextInteractionFlags(Qt.TextSelectableByMouse)
            column.addWidget(text)
            rows.addWidget(row)
            self._rows.append((note, row))
        if model and not notes:
            rows.addWidget(QLabel("No comments on this document yet.", objectName="muted-note", wordWrap=True))
        rows.addStretch()
        old = self.scroll.takeWidget()
        self.scroll.setWidget(host)
        if old:
            old.deleteLater()


class CommentsController(QObject):
    draft_changed = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.window, self.models, self._views_by_key = window, {}, {}
        self.panel = CommentsPanel(self)
        if hasattr(window, "pane_added"):
            window.pane_added.connect(self.bind)
        for key, mode in (("1", "references"), ("2", "comments")):
            action = QAction(window, shortcut=key)  # plain keys: text fields claim them first
            action.triggered.connect(lambda _=False, mode=mode: self.show_mode(mode))
            window.addAction(action)

    def bind(self, pane):
        source = pane.view.doc.source
        if not self.window.workspace or source.document_id is None:
            return
        if pane.key not in self.models:
            model = self.models[pane.key] = NotesModel(self.window.workspace.library, source.document_id, self)
            model.changed.connect(self.refresh)
            model.failed.connect(lambda message: self.window.statusBar().showMessage(f"Could not save comment: {message}", 8000))
        self._views_by_key.setdefault(pane.key, set()).add(pane.view)
        pane.view.set_comment_model(self.models[pane.key])
        pane.released.connect(self._released)
        pane.view.comment_selection_changed.connect(self._selected)
        pane.view.comment_requested.connect(self.compose)
        pane.view.comment_edit_requested.connect(self.edit_note)
        pane.view.selection_changed.connect(lambda view=pane.view: self._selection(view))

    def _released(self):
        pane = self.sender()
        view, model = pane.view, pane.view.notes_model
        if views := self._views_by_key.get(pane.key):
            views.discard(view)
            if not views:
                self._views_by_key.pop(pane.key, None)
        if model is None:
            return
        model.changed.disconnect(view._comments_changed)
        view.notes_model = None
        if pane.key not in self._views_by_key:
            self.models.pop(pane.key, None)
            model.deleteLater()

    def refresh(self, *_):
        pane = self.window.pane()
        self.panel.refresh(pane.view if pane else None)
        if getattr(self.window, "annotation_bar", None) is not None:
            self.window.annotation_bar.refresh()

    def show_mode(self, mode):
        self.window.set_columns(details=True)
        self.window.detail_switch.show_mode(mode)
        self.refresh()

    def _selected(self, note):
        if note is not None:
            self.show_mode("comments")
        else:
            self.refresh()

    def compose(self, page=None):
        pane = self.window.pane()
        if not pane or pane.view.notes_model is None:
            return
        view = pane.view
        anchor = capture_anchor(view)
        if view.comment_draft is None:
            if type(page) is not int:
                top_page, _ = view.pages.anchor(view._scroll_top())
                page = top_page + 1
            view.comment_draft = {"page": page, "text": ""}
        if anchor:
            view.comment_draft.pop("all_text", None)
            view.comment_draft.update(anchor)
        view.set_tool("comment")
        view.select_comment(None)
        self.window.highlight_action.setChecked(False)
        view.focus_comment(view.comment_draft, scroll=False)
        self.show_mode("comments")
        self.panel.text.setFocus()
        self.draft_changed.emit()

    def edit_note(self, note):
        pane = self.window.pane()
        if not pane or pane.view.notes_model is None or not isinstance(note, dict):
            return
        view = pane.view
        view.comment_draft = {**deepcopy(note), "_editing": deepcopy(note)}
        view.set_tool("comment")
        view.select_comment(None)
        if hasattr(self.window, "highlight_action"):
            self.window.highlight_action.setChecked(False)
        view.focus_comment(note, scroll=False)
        self.show_mode("comments")
        self.panel.text.setFocus()
        cursor = self.panel.text.textCursor()
        cursor.movePosition(QTextCursor.End)
        self.panel.text.setTextCursor(cursor)
        self.draft_changed.emit()

    def _selection(self, view):
        if not view.commenting or view.comment_draft is None or "_editing" in view.comment_draft:
            return
        draft = view.comment_draft
        if view.all_selected:
            draft.pop("quote", None)
            draft.pop("anchor", None)
            draft["all_text"] = True
        elif anchor := capture_anchor(view):
            draft.pop("all_text", None)
            draft.update(anchor)
        else:
            return
        view.focus_comment(draft, scroll=False)
        self.refresh()

    def has_draft(self, pane):
        draft = pane.view.comment_draft
        if not draft:
            return False
        body = draft.get("text", "").strip()
        if "_editing" in draft:
            return bool(body and body != str(draft["_editing"].get("text", "")).strip())
        return bool(body)

    def save_draft(self, pane):
        view = pane.view
        draft = view.comment_draft
        if draft is not None and "_editing" in draft:
            body = draft.get("text", "").strip()
            if not body:
                return False
            original = draft["_editing"]
            if body != str(original.get("text", "")).strip():
                if not view.notes_model.update(original, text=body):
                    self.refresh()
                    return False
            self.discard_draft(pane)
            return True
        if not self.has_draft(pane):
            return True
        note = deepcopy(draft)
        if note.pop("all_text", False):
            note.update(capture_anchor(view, whole_document=True) or {})
        note["text"] = note["text"].strip()
        if not view.notes_model.append(note):
            self.refresh()
            return False
        self.discard_draft(pane)
        return True

    def discard_draft(self, pane):
        pane.view.comment_draft = None
        pane.view.commenting = False
        pane.view.focus_comment(None, scroll=False)
        self.refresh()
        self.draft_changed.emit()
