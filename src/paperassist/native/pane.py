"""A pane is one PDF view with its own top find bar, and a title/nav bar when it is a quick view or read-only."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QToolBar, QToolButton, QVBoxLayout, QWidget)

from .document import PdfDocument
from .positions import current_page
from .theme import INK, icon, set_props
from .toolbar import PageField, install_overflow, reserve_zoom_width, step_page
from .view import PdfView


class FindBar(QWidget):
    def __init__(self, view):
        super().__init__()
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.view, self._last = view, None
        self.field = QLineEdit(placeholderText="Find in document", clearButtonEnabled=True)
        self.field.setAccessibleName("Find in document")
        self.status = QLabel(objectName="muted-note")
        self.ocr_button = QToolButton(
            text="OCR scan",
            objectName="find-ocr-button",
            toolTip="Recognize scanned text (OCR)",
            accessibleName="OCR scan",
            visible=False,
        )
        self.ocr_button.clicked.connect(self._request_ocr)
        view.search_updated.connect(self._on_search_updated)
        self.field.textChanged.connect(self._clear_search)
        previous = QToolButton(toolTip="Previous match (Shift+Enter)", accessibleName="Previous match")
        previous.setIcon(icon("up", INK, 15))
        following = QToolButton(toolTip="Next match (Enter)", accessibleName="Next match")
        following.setIcon(icon("down", INK, 15))
        close = QToolButton(toolTip="Close find bar (Esc)", accessibleName="Close find bar")
        close.setIcon(icon("close", INK, 14))
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(4)
        row.addWidget(self.field, 1)
        row.addWidget(self.status)
        row.addWidget(self.ocr_button)
        for widget in (previous, following, close):
            row.addWidget(widget)
        self.field.returnPressed.connect(self._enter)
        following.clicked.connect(lambda: self._run(1))
        previous.clicked.connect(lambda: self._run(-1))
        close.clicked.connect(self.close_bar)
        self.hide()

    def _on_search_updated(self, status):
        self.status.setText(status)
        self._sync_ocr_button()

    def _sync_ocr_button(self):
        view = self.view
        show = (
            view.doc.source.document_id is not None
            and not view.search_pending
            and not view.hits
            and bool(view._query)
            and len(view.doc) > 0
            and not view.doc.words(current_page(view))
        )
        self.ocr_button.setVisible(show)

    def _request_ocr(self):
        if (doc_id := self.view.doc.source.document_id) is not None:
            self.view.ocr_requested.emit(doc_id)

    def _enter(self):
        self._run(-1 if QGuiApplication.keyboardModifiers() & Qt.ShiftModifier else 1)

    def _run(self, direction):
        if self.field.text() != self._last:
            self._last = self.field.text()
            self.view.find(self._last, direction)
        else:
            self.view.step_hit(direction)

    def _clear_search(self):
        self._last = None
        self.view.find("")

    def open(self):
        self.show()
        self._sync_ocr_button()
        self.field.setFocus()
        self.field.selectAll()

    def close_bar(self):
        self.hide()
        self._clear_search()
        self.view.setFocus()


class Pane(QFrame):
    quick_layout_toggled = Signal()
    promote_requested = Signal()
    close_requested = Signal()
    released = Signal()  # the document is about to close; last chance to store its reading position
    split_changed = Signal()  # the tab stacked or unstacked its panes

    def __init__(self, source, client):
        document = PdfDocument(source)  # this can fail, and then no half-built widget must be left behind
        super().__init__()
        self.setObjectName("pane")
        self.view = PdfView(document, client)
        self.find_bar = FindBar(self.view)
        self.quick, self.vertical = False, True  # vertical: the other pane sits above or below
        self.title_label = QLabel()
        self.head, self.note = "", ""  # the label elides the head, never the note: a toolbar widget needs an exact width or it overlaps the buttons
        self.bar = self.navigation_bar = QToolBar("Quick view", objectName="pane-bar")
        self.bar.setMovable(False)
        self.title_action = self.bar.addWidget(self.title_label)
        self.navigation_field = PageField("Second paper")
        self.navigation_actions = self._build_navigation()
        self.quick_buttons = []
        for text, tooltip, signal in (
            ("Side by side", "Stack the papers or put them side by side", self.quick_layout_toggled),
            ("Open in tab", "Move the quick view to a tab", self.promote_requested),
            ("Close", "Close the quick view (Esc)", self.close_requested),
        ):
            action = self.bar.addAction(text)
            action.setToolTip(tooltip)
            action.triggered.connect(signal)
            self.quick_buttons.append(self.bar.widgetForAction(action))
        self.layout_button = self.quick_buttons[0]
        install_overflow(self.bar)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        for widget in (self.bar, self.find_bar, self.view):
            column.addWidget(widget)
        self.view.edited.connect(self.refresh_bar)
        self.view.moved.connect(self.refresh_navigation)
        self.set_quick(False)

    def _build_navigation(self):
        bar, view = self.bar, self.view
        before = set(bar.actions())

        def button(text, glyph, slot):
            action = QAction(icon(glyph, INK, 15), f"Second paper: {text}", bar)
            action.triggered.connect(slot)
            bar.addAction(action)
            widget = bar.widgetForAction(action)
            widget.setToolButtonStyle(Qt.ToolButtonIconOnly)
            widget.setAccessibleName(action.text())
            return action

        button("previous page", "chevron_left", lambda: step_page(view, -1))
        bar.addWidget(self.navigation_field)
        button("next page", "chevron_right", lambda: step_page(view, 1))
        button("find", "find", self.find_bar.open)
        button("zoom out", "minus", lambda: view.zoom_by(0.8))
        self.navigation_fit = QAction("Fit width", bar)
        self.navigation_fit.triggered.connect(view.fit_width)
        bar.addAction(self.navigation_fit)
        self.navigation_fit.setToolTip("Second paper: fit width")
        bar.widgetForAction(self.navigation_fit).setAccessibleName("Second paper: fit width")
        button("zoom in", "plus", lambda: view.zoom_by(1.25))
        return [action for action in bar.actions() if action not in before]

    # ---- what the rules and the window need to know -------------------------------------
    @property
    def key(self):
        return self.view.doc.source.key

    @property
    def title(self):
        return self.view.doc.source.title

    @property
    def state(self):
        return self.view.doc.state

    @property
    def modified(self):
        return self.view.doc.modified

    def save(self):
        return self.view.save()

    def set_locked(self, locked):
        self.view.locked = locked
        self.refresh_bar()

    def set_quick(self, quick):
        self.quick = quick
        for button in self.quick_buttons:
            button.defaultAction().setVisible(quick)
        for action in self.navigation_actions:
            action.setVisible(quick)
        if quick:
            self.refresh_navigation()
        self.refresh_bar()

    def refresh_navigation(self):
        if not self.quick:
            return
        self.navigation_field.show_page(self.view)
        text = "Fit width" if self.view.fit else f"{round(self.view.zoom * 100)}%"
        button = self.bar.widgetForAction(self.navigation_fit)
        if button is not None:
            reserve_zoom_width(self.navigation_fit, button, text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_title()
        self.bar.setToolTip(self.title_label.toolTip())

    def _fit_title(self):
        label = self.title_label
        tail = (" · " if self.head and self.note else "") + self.note
        buttons_w = sum(button.sizeHint().width() for button in self.quick_buttons if button.defaultAction().isVisible())
        navigation_w = sum(max(widget.sizeHint().width(), widget.minimumWidth()) for action in self.navigation_actions
                           if action.isVisible() and (widget := self.bar.widgetForAction(action)))
        room = min(160, self.width() - buttons_w - navigation_w - 44 - label.fontMetrics().horizontalAdvance(tail))
        self.title_action.setVisible(bool(self.note) or room >= 60)
        text = label.fontMetrics().elidedText(self.head, Qt.ElideRight, max(room, 60)) + tail
        label.setText(text)
        label.setFixedWidth(max(room + label.fontMetrics().horizontalAdvance(tail), label.fontMetrics().horizontalAdvance(text) + 12))

    def set_vertical_split(self, vertical, narrow=False):
        """narrow: the reader is too small for two columns, so the saved preference waits."""
        action = self.layout_button.defaultAction()
        action.setText("Side by side" if vertical else "Stacked")
        action.setEnabled(not narrow)
        action.setToolTip("The reader is too narrow for two columns" if narrow else "Stack the papers or put them side by side")
        changed, self.vertical = vertical != self.vertical, vertical
        if changed:
            self.split_changed.emit()

    def refresh_bar(self):
        self.head = ("Quick view: " + self.title) if self.quick else ""
        self.note = "Last saved version" if self.view.locked else ""
        self._fit_title()
        self.title_label.setToolTip(self.title + ("\nAnother view of this paper has unsaved changes; save it there." if self.view.locked else ""))
        self.bar.setVisible(self.quick or self.view.locked)

    def set_active(self, active):
        set_props(self, active=active)

    def keyPressEvent(self, event):
        if event.key() != Qt.Key_Escape:
            return super().keyPressEvent(event)
        if self.find_bar.isVisible():
            self.find_bar.close_bar()
        elif self.quick:
            self.close_requested.emit()

    def release(self):
        self.released.emit()
        self.view.release()
        self.view.doc.close()
