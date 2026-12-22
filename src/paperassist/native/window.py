"""Main window: one paper per tab, save state everywhere, and the Save/Discard/Cancel rules."""
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
                               QLineEdit, QMainWindow, QMessageBox, QPushButton, QSplitter,
                               QStackedWidget, QTabBar, QTabWidget, QToolButton, QVBoxLayout, QWidget)

from paperassist import settings
from paperassist.library import MAX_LABEL

from .about import AboutDialog
from .acquisition import AcquisitionController
from .annotation_bar import AnnotationBar
from .app_menu import BrandButton
from .bookmarks import BookmarksController
from .comments import CommentsController
from .document import SaveState
from .jobs import JobWatcher
from .library_dialog import LibraryDialog
from .outline import OutlinePanel, read_outline
from .pane import Pane
from .positions import PositionKeeper, current_page
from .preferences_dialog import PreferencesDialog
from .references_panel import ReferencesPanel
from .rules import CANCEL, DISCARD, SAVE, apply_decisions, collect_decisions, locked_by_other
from .shortcuts import Shortcuts
from .sidebar import DetailsPanel, NavigationPanel, SideColumn
from .source import FileSource, LibrarySource
from .tab import DocTab
from .theme import INK, MUTED, icon, install_window_outline, serif_heading_font, set_props, style_resize_grip
from .toolbar import PageField, install_overflow, reserve_zoom_width, step_page

MARKERS = {SaveState.UNSAVED: " ●", SaveState.SAVING: " …", SaveState.FAILED: " !"}
WORST_FIRST = [SaveState.FAILED, SaveState.SAVING, SaveState.UNSAVED, SaveState.SAVED]


def _dropped_pdf_files(mime_data) -> list[str]:
    if not mime_data or not mime_data.hasUrls():
        return []
    return [
        str(path)
        for url in mime_data.urls()
        if url.isLocalFile() and (path := Path(url.toLocalFile())).is_file() and path.suffix.lower() == ".pdf"
    ]


class RenameEdit(QLineEdit):
    done = Signal(bool)  # True keeps the text

    def __init__(self, bar, text):
        super().__init__(text, bar, maxLength=MAX_LABEL)
        self.setAccessibleName("Paper tab name")
        self.returnPressed.connect(lambda: self.done.emit(True))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.done.emit(False)
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.done.emit(True)


class WelcomeView(QWidget):
    """Editorial empty-reader surface matching the warm-paper welcome screen."""

    def __init__(self, window):
        super().__init__(window, objectName="welcome-screen")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAccessibleName("Welcome to PaperAssist")
        outer = QHBoxLayout(self)
        outer.setContentsMargins(72, 48, 72, 48)
        card = QWidget()
        card.setMaximumWidth(520)
        column = QVBoxLayout(card)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(10)

        rule = QFrame(objectName="welcome-rule")
        rule.setFixedSize(44, 3)
        eyebrow = QLabel("LOCAL RESEARCH LIBRARY", objectName="welcome-eyebrow")
        self.heading = QLabel("Read with your references in reach.", wordWrap=True)
        self.heading.setProperty("headingScale", "welcome")
        self.heading.setFont(serif_heading_font(self.font(), 2.05))
        body = QLabel(
            "Open a paper from your library to inspect its outline, follow citations, "
            "and consult cited PDFs in a split view or separate tab.",
            objectName="muted-note",
            wordWrap=True,
        )
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.library_button = None
        if window.workspace is not None:
            self.library_button = QPushButton("Open library", accessibleName="Open library")
            self.library_button.setProperty("primary", True)
            self.library_button.clicked.connect(window.show_library)
            actions.addWidget(self.library_button)
        self.open_file_button = QPushButton("Open PDF…", accessibleName="Open a PDF file")
        if window.workspace is None:
            self.open_file_button.setProperty("primary", True)
        self.open_file_button.clicked.connect(window.open_dialog)
        actions.addWidget(self.open_file_button)
        actions.addStretch(1)

        column.addStretch(1)
        column.addWidget(rule)
        column.addSpacing(12)
        column.addWidget(eyebrow)
        column.addWidget(self.heading)
        column.addWidget(body)
        column.addSpacing(6)
        column.addLayout(actions)
        column.addStretch(1)
        outer.addWidget(card, 1)
        outer.addStretch(1)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange) and hasattr(self, "heading"):
            self.heading.setFont(serif_heading_font(self.font(), 2.05))


class MainWindow(QMainWindow):
    refreshed = Signal()  # documents, panes or save states changed
    pane_added = Signal(object)  # emitted whenever a new Pane is created

    def __init__(self, client, workspace=None):
        """workspace is the opened library, or None for loose files."""
        super().__init__()
        self.client, self.workspace, self.library_dialog, self.switch_target = client, workspace, None, None
        self.annotation_bar = None
        self.tab_editor = None
        self._restoring_session = False
        self._ocr_watchers = {}
        saved = settings.preferences()
        self.side_by_side = saved.get("quick_view_layout") == "side"
        self.resize(1400, 900)
        self.setMinimumSize(800, 600)
        self.setAcceptDrops(True)
        self.setContentsMargins(1, 1, 1, 1)  # Keep the window border clear of the toolbars and status bar.
        install_window_outline(self)
        self.tabs = QTabWidget(tabsClosable=False, movable=True, documentMode=True)
        self.tabs.currentChanged.connect(lambda _: self.refresh())
        bar = self.tabs.tabBar()
        bar.installEventFilter(self)
        bar.setFocusPolicy(Qt.StrongFocus)  # a clicked title holds the focus that F2 needs
        rename = QShortcut(QKeySequence("F2"), bar, lambda: self.rename_tab(self.tabs.currentIndex()))
        rename.setContext(Qt.WidgetShortcut)

        self._build_columns(saved)
        self.state_label = QLabel()
        self.statusBar().addWidget(self.state_label)
        style_resize_grip(self.statusBar())
        self._build_actions()

        self.annotation_bar = AnnotationBar(self)
        self.addToolBarBreak(Qt.TopToolBarArea)
        self.addToolBar(Qt.TopToolBarArea, self.annotation_bar)
        install_overflow(self.main_bar)
        install_overflow(self.annotation_bar)

        self.preferences_dialog = PreferencesDialog(self)
        self.about_dialog = AboutDialog(self)
        self._build_app_menu()
        self.shortcuts = Shortcuts(self)
        self.preferences_dialog.apply_zoom(saved.get("ui_zoom"))

        self.comments.draft_changed.connect(self.refresh_save_state)
        QApplication.instance().focusChanged.connect(self._focus_pane)
        self.refresh()

    def _build_actions(self):
        self.main_bar = bar = self.addToolBar("Main")
        bar.setMovable(False)
        bar.setIconSize(QSize(16, 16))

        self._action(bar, "Library", ["Ctrl+L"], self.show_library)
        self._action(bar, "Open", ["Ctrl+O"], self.open_dialog)
        self.save_action = self._action(bar, "Save", ["Ctrl+S"], self.save)
        if save_btn := bar.widgetForAction(self.save_action):
            save_btn.setObjectName("save-button")
        self._action(bar, "Panels", ["Ctrl+B"], self.toggle_columns, glyph="panels")
        self._action(bar, "Find", ["Ctrl+F"], lambda: self._on_pane(lambda p: p.find_bar.open()), glyph="find")
        bar.addSeparator()

        prev = QAction(icon("chevron_left", INK, 15), "Main paper: previous page", self)
        prev.triggered.connect(lambda: step_page(self.main_view(), -1))
        self.page_field = PageField("Main paper")
        following = QAction(icon("chevron_right", INK, 15), "Main paper: next page", self)
        following.triggered.connect(lambda: step_page(self.main_view(), 1))
        self.page_field.toolbar_actions = [
            bar.addAction(prev) or prev,
            bar.addWidget(self.page_field),
            bar.addAction(following) or following,
            bar.addSeparator(),
        ]

        self._action(bar, "Zoom out", [], lambda: self._on_main(lambda p: p.view.zoom_by(0.8)), glyph="minus")
        self.fit_action = self._action(bar, "Fit width", [], lambda: self._on_main(lambda p: p.view.fit_width()))
        if btn := bar.widgetForAction(self.fit_action):
            btn.setAccessibleName("Main paper: fit width")
        self._action(bar, "Zoom in", [], lambda: self._on_main(lambda p: p.view.zoom_by(1.25)), glyph="plus")
        for text, keys, operation in (("Zoom out", ["Ctrl+-"], lambda p: p.view.zoom_by(0.8)),
                                      ("Fit width", ["Ctrl+0"], lambda p: p.view.fit_width()),
                                      ("Zoom in", ["Ctrl+=", "Ctrl++"], lambda p: p.view.zoom_by(1.25))):
            self._window_action(text, keys, lambda operation=operation: self._on_pane(operation))
        bar.addSeparator()

        self.highlight_action = self._action(bar, "Highlight", ["H"], self._set_highlighting, checkable=True)
        self.after_tools_action = bar.addSeparator()

        # Keep secondary navigation shortcuts active and listed in Help without cluttering the bar.
        for text, keys, slot in (
            ("Set reading mark", ["Ctrl+Shift+J"], lambda: self._on_pane(lambda p: p.view.set_reading_mark())),
            ("Return to reading mark", ["Ctrl+J"], lambda: self._on_pane(lambda p: p.view.return_to_mark())),
            ("Bookmarks", ["Ctrl+Shift+B"], self.bookmarks.show_bookmarks),
            ("Back", ["Alt+Left"], lambda: self._on_pane(lambda p: p.view.go_back())),
            ("Quick view", ["Ctrl+E"], self.quick_dialog),
            ("Close tab", ["Ctrl+W"], lambda: self.close_tab(self.tabs.currentIndex())),
        ):
            self._window_action(text, keys, slot)

    def _build_app_menu(self):
        button = BrandButton(self)
        first = self.main_bar.actions()[0] if self.main_bar.actions() else None
        if first is not None:
            self.main_bar.insertWidget(first, button)
            self.main_bar.insertSeparator(first)
        else:
            self.main_bar.addWidget(button)
        self.app_menu_button = button
        self.app_menu = button.menu()
        self.preferences_action = button.preferences_action
        self.sources_action = button.sources_action
        self.shortcuts_action = button.shortcuts_action
        self.about_action = button.about_action

    def show_preferences(self, focus="zoom"):
        self.preferences_dialog.open_preferences(focus)

    def show_about(self):
        self.about_dialog.open_about()

    # ---- side columns ----------------------------------------------------------------------
    def _build_columns(self, saved):
        self.outline = OutlinePanel()
        self.outline.navigate.connect(lambda page, y: self.tab() and self.tab().main.view.goto(page, y, remember=True))
        self.bookmarks = BookmarksController(self)
        self.navigation_switch = NavigationPanel(self.outline, self.bookmarks.panel)
        self.details = ReferencesPanel(self.workspace)
        self.details.ocr_requested.connect(self.start_ocr)
        self.details.open_requested.connect(self.open_library_document_in_quick_view)
        self.comments = CommentsController(self)
        self.detail_switch = DetailsPanel(self.details, self.comments.panel)
        self.acquisition = AcquisitionController(self)
        self.details.set_acquisition(self.acquisition)
        self.details.references_loaded.connect(self.acquisition.set_reference_data)
        self.acquisition.open_requested.connect(self.open_library_document_in_quick_view)
        self.acquisition.preferences_requested.connect(self.show_preferences)
        self.details.reveal_requested.connect(lambda: self.comments.show_mode("references"))
        self.outline_column = SideColumn("Outline", self.navigation_switch, header_widget=self.navigation_switch.tab_bar)
        self.details_column = SideColumn("References / Comments", self.detail_switch, header_widget=self.detail_switch.tab_bar)
        self.outline_column.hide_requested.connect(lambda: self.set_columns(outline=False))
        self.details_column.hide_requested.connect(lambda: self.set_columns(details=False))
        self.outline_column.setVisible(saved.get("outline_expanded") is not False)
        self.details_column.setVisible(saved.get("details_expanded") is not False)
        self._shown_for, self.outlines = {}, {}  # column -> key of the paper it shows; bookmarks by paper key
        splitter = QSplitter(Qt.Horizontal, childrenCollapsible=False)
        splitter.setHandleWidth(1)
        self.reader_stack = QStackedWidget()
        self.welcome = WelcomeView(self)
        self.reader_stack.addWidget(self.welcome)
        self.reader_stack.addWidget(self.tabs)
        reader_workspace = QWidget()
        row = QHBoxLayout(reader_workspace)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.outline_show_button = QToolButton(toolTip="Show Outline", accessibleName="Show Outline")
        self.details_show_button = QToolButton(toolTip="Show References / Comments", accessibleName="Show References / Comments")
        for button in (self.outline_show_button, self.details_show_button):
            button.setIcon(icon("plus", INK, 14))
        self.outline_show_button.clicked.connect(lambda: self.set_columns(outline=True))
        self.details_show_button.clicked.connect(lambda: self.set_columns(details=True))
        row.addWidget(self.outline_show_button, 0, Qt.AlignTop)
        row.addWidget(self.reader_stack, 1)
        row.addWidget(self.details_show_button, 0, Qt.AlignTop)
        for widget in (self.outline_column, reader_workspace, self.details_column):
            splitter.addWidget(widget)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([230, 840, 330])
        self.setCentralWidget(splitter)
        self._sync_column_buttons()

    def _sync_column_buttons(self):
        self.outline_show_button.setVisible(self.outline_column.isHidden())
        self.details_show_button.setVisible(self.details_column.isHidden())

    def set_columns(self, outline=None, details=None):
        changes = {}
        for column, name, visible in ((self.outline_column, "outline_expanded", outline),
                                      (self.details_column, "details_expanded", details)):
            if visible is not None:
                column.setVisible(visible)
                changes[name] = visible
        self._remember(**changes)
        self._sync_column_buttons()
        self._update_columns()

    def toggle_columns(self):
        """Hide both columns when both show; otherwise show both, which also restores a lone collapsed one."""
        both = self.outline_column.isVisibleTo(self) and self.details_column.isVisibleTo(self)
        self.set_columns(outline=not both, details=not both)

    def _remember(self, **changes):
        try:
            settings.update_preferences(changes)
        except (OSError, ValueError) as error:
            self.statusBar().showMessage(f"Could not save the interface preferences: {error}", 8000)

    def _update_columns(self):
        """Fill the visible columns for the main paper of the current tab, once per paper."""
        main = self.tab().main if self.tab() else None
        key = main.key if main else None
        if self.outline_column.isVisibleTo(self):
            if self._shown_for.get("outline", False) != key:
                self._shown_for["outline"] = key
                self.outline.show_outline(self._outline_entries(main) if main else [], len(main.view.doc) if main else 0)
            self.outline.sync_position(main.view if main else None)
        self.details.bind_view(main.view if main else None)
        if self._shown_for.get("details", False) != key:
            self._shown_for["details"] = key
            self.details.show_for(main.view.doc.source.document_id if main else None)
        self.comments.refresh()
        self.bookmarks.refresh()

    def _outline_entries(self, main):
        if main.key not in self.outlines:
            self.outlines[main.key] = read_outline(main.view.doc.pdf)
        return self.outlines[main.key]

    # ---- library --------------------------------------------------------------------------
    def show_library(self):
        if self.workspace is None:
            self.statusBar().showMessage("Start PaperAssist without file arguments to open the library.", 6000)
            return
        if self.library_dialog is None:
            self.library_dialog = LibraryDialog(self.workspace, self)
            self.library_dialog.open_requested.connect(self.open_library_document)
            self.library_dialog.quick_requested.connect(self.open_library_document_in_quick_view)
        self.library_dialog.show()
        self.library_dialog.raise_()
        self.library_dialog.activateWindow()

    def library_source(self, document_id):
        return LibrarySource(self.workspace.library, self.workspace.library.get_document(document_id))

    def open_library_document(self, document_id):
        return self.open_source(self.library_source(document_id))

    def open_library_document_in_quick_view(self, document_id, *, tab=None):
        source = self.library_source(document_id)
        tab = self.tab() if tab is None else tab
        if tab is None:
            return self.open_source(source)
        if tab.quick and tab.quick.key == source.key:
            return tab.quick  # clicking the paper that is already there changes nothing
        return self.open_quick(source, tab=tab)

    def _focus_pane(self, previous, current):
        if current is not None and (tab := self.tab()):
            for pane in tab.panes():
                if pane is current or pane.isAncestorOf(current):
                    tab.activate(pane)
                    break

    def _on_pane(self, action):
        if self.pane():
            action(self.pane())

    def _on_main(self, action):
        if self.tab():
            action(self.tab().main)

    def _window_action(self, text, keys, slot):
        action = QAction(text, self)
        action.setShortcuts([QKeySequence(key) for key in keys])
        action.setToolTip(f"{text} ({keys[0]})" if keys else text)
        action.triggered.connect(lambda _=False: slot())
        self.addAction(action)
        return action

    def _action(self, bar, text, keys, slot, checkable=False, glyph=None):
        action = QAction(icon(glyph, INK, 16), text, self, checkable=checkable) if glyph else QAction(text, self, checkable=checkable)
        action.setShortcuts([QKeySequence(key) for key in keys])
        action.setToolTip(f"{text} ({keys[0]})" if keys else text)
        action.toggled.connect(slot) if checkable else action.triggered.connect(lambda _=False: slot())
        bar.addAction(action)
        if glyph and (btn := bar.widgetForAction(action)):
            btn.setToolButtonStyle(Qt.ToolButtonIconOnly)
            btn.setAccessibleName(text)
        return action

    # ---- what is open --------------------------------------------------------------------
    def tab(self):
        return self.tabs.currentWidget()

    def main_view(self):
        return self.tab().main.view if self.tab() else None

    def pane(self):
        """The pane the toolbar acts on: the one last clicked in the current tab, or None."""
        return self.tab().active if self.tab() else None

    def all_panes(self):
        return [pane for i in range(self.tabs.count()) if (tab := self.tabs.widget(i)) for pane in tab.panes()]

    def _new_pane(self, source):
        pane = Pane(source, self.client)
        pane.view.highlighting = self.highlight_action.isChecked()
        pane.view.message.connect(lambda text: self.statusBar().showMessage(text, 4500))
        pane.view.edited.connect(self.refresh)
        pane.view.moved.connect(self._on_view_moved)
        pane.view.ocr_requested.connect(self.start_ocr)
        if self.workspace and source.document_id is not None:
            PositionKeeper(pane, self.workspace).failed.connect(lambda message: self.statusBar().showMessage(message, 8000))
        self.pane_added.emit(pane)
        return pane

    def _on_view_moved(self):
        if self.sender() is self.main_view():
            self.page_field.show_page(self.main_view())
            self.sync_zoom_label()
            if self.outline_column.isVisibleTo(self):
                self.outline.sync_position(self.main_view())

    def _add_tab(self, tab):
        index = self.tabs.addTab(tab, "")
        close_btn = QToolButton(objectName="tab-close-button", autoRaise=True, focusPolicy=Qt.NoFocus)
        close_btn.setIcon(icon("close", MUTED, 12))
        close_btn.setIconSize(QSize(12, 12))
        close_btn.setFixedSize(18, 18)
        close_btn.clicked.connect(lambda _=False, target=tab: self.close_tab(self.tabs.indexOf(target)))
        self.tabs.tabBar().setTabButton(index, QTabBar.RightSide, close_btn)
        self.tabs.setCurrentIndex(index)
        self.refresh()
        document_id = tab.main.view.doc.source.document_id
        if document_id is not None and not self._restoring_session:
            self.acquisition.main_opened(document_id)
        return tab

    def open_source(self, source):
        """Open a paper in a tab; a paper that already has a tab is selected instead of opened twice."""
        matches = [(self.tabs.widget(i), pane) for i in range(self.tabs.count())
                   for pane in self.tabs.widget(i).panes() if pane.key == source.key]
        if matches:
            tab, pane = next((pair for pair in matches if pair[1].modified), matches[0])
            self.tabs.setCurrentWidget(tab)
            tab.activate(pane)
            pane.view.setFocus()
            return tab
        pane = self._open_pane(source)
        return self._add_tab(self._wrap(pane)) if pane else None

    def _open_pane(self, source):
        try:
            try:
                pane = self._new_pane(source)
            except Exception:
                if not self._accept_older_version(source):
                    raise
                pane = self._new_pane(source)
        except Exception as error:
            self.statusBar().showMessage(f"Could not open {source.title}: {error}")
            return None
        self.statusBar().clearMessage()  # an earlier failure no longer describes what is open
        return pane

    def _accept_older_version(self, source):
        """Point a library source at an older version, if its saved one is unreadable and the user agrees."""
        if not isinstance(source, LibrarySource):
            return False
        try:
            current = source.library.get_document(source.document_id)["revision"]
            older = source.library.newest_intact(source.document_id)
        except (KeyError, OSError, ValueError):
            return False
        # An intact current revision means the paper failed to open for another reason.
        if older >= current or not self.ask_older_version(source.title, older, current):
            return False
        source.instead = (current, older)
        return True

    def ask_older_version(self, title, older, current):
        detail = (f"You can open the previous intact version (revision {older} of {current}). "
                  "Annotations saved after it are not included." if older else
                  "You can open the original PDF, without its saved annotations.")
        box = QMessageBox(QMessageBox.Warning, "Saved version unavailable",
                          f'The last saved version of "{title}" is missing or damaged.', QMessageBox.Cancel, self)
        box.setTextFormat(Qt.PlainText)  # a paper title is not markup
        box.setInformativeText(f"{detail} Nothing is deleted, and saving creates a new version.")
        accept = box.addButton("Open older version", QMessageBox.AcceptRole)
        box.setDefaultButton(QMessageBox.Cancel)
        box.exec()
        return box.clickedButton() == accept

    def _wrap(self, main):
        tab = DocTab(main, self.side_by_side)
        tab.active_changed.connect(self.refresh)
        return tab

    def _set_highlighting(self, on):
        for pane in self.all_panes():
            pane.view.highlighting = on

    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Open PDF", "", "PDF (*.pdf)")
        if path:
            if opener := getattr(self, 'file_opener', None):
                opener.receive([path])
            else:
                self.open_source(FileSource(path))

    def dragEnterEvent(self, event):
        if _dropped_pdf_files(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        paths = _dropped_pdf_files(event.mimeData())
        if not paths:
            event.ignore()
            return
        if opener := getattr(self, "file_opener", None):
            opener.receive(paths)
        else:
            for path in paths:
                self.open_source(FileSource(path))
        event.acceptProposedAction()

    # ---- renaming a tab --------------------------------------------------------------------
    def rename_tab(self, index):
        tab = self.tabs.widget(index)
        if tab is None or self.tab_editor:
            return
        bar = self.tabs.tabBar()
        self.tab_editor = RenameEdit(bar, tab.title)
        self.tab_editor.setGeometry(bar.tabRect(index))
        self.tab_editor.done.connect(lambda keep, editor=self.tab_editor: self._renamed(editor, tab, keep))
        self.tab_editor.show()
        self.tab_editor.setFocus()
        self.tab_editor.selectAll()

    def _renamed(self, editor, tab, keep):
        if editor is not self.tab_editor:  # Enter hides the editor, whose focus loss reports a second time
            return
        self.tab_editor = None
        text, had_focus = editor.text(), editor.hasFocus()
        editor.hide()
        editor.deleteLater()
        if had_focus:
            self.tabs.tabBar().setFocus()
        if keep and self.tabs.indexOf(tab) >= 0:
            self.set_tab_label(tab, text)

    def set_tab_label(self, tab, text):
        """Set a session-only name for this tab without changing its paper."""
        tab.label = " ".join(text.split())
        self.refresh_save_state()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonDblClick and watched is self.tabs.tabBar():
            index = watched.tabAt(event.position().toPoint())
            if index >= 0:
                self.rename_tab(index)
                return True
        return super().eventFilter(watched, event)

    # ---- quick view -----------------------------------------------------------------------
    def quick_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Quick view", "", "PDF (*.pdf)")
        if path and self.tab():
            if opener := getattr(self, 'file_opener', None):
                opener.receive([path], quick=True)
            else:
                self.open_quick(FileSource(path))

    def open_quick(self, source, *, tab=None):
        tab = self.tab() if tab is None else tab
        if tab.quick and not self.confirm([tab.quick]):  # replacing a modified quick view asks first
            return None
        pane = self._open_pane(source)
        if pane is None:
            return None
        if tab.quick:
            old_quick = tab.quick
            tab.close_quick()
            self._evict_closed([old_quick])
        pane.quick_layout_toggled.connect(self.toggle_quick_layout)
        pane.promote_requested.connect(self.promote_quick)
        pane.close_requested.connect(self.close_quick)
        tab.set_quick(pane)
        self.refresh()
        return pane

    def close_quick(self, ask=True):
        tab = self.tab()
        if tab and tab.quick and (not ask or self.confirm([tab.quick])):
            old_quick = tab.quick
            tab.close_quick()
            self._evict_closed([old_quick])
            self.refresh()

    def toggle_quick_layout(self):
        self.side_by_side = not self.tab().side_by_side
        self._remember(quick_view_layout="side" if self.side_by_side else "stacked")
        for i in range(self.tabs.count()):
            self.tabs.widget(i).set_side_by_side(self.side_by_side)

    def promote_quick(self):
        """Move the quick pane into its own tab with its page, zoom and unsaved edits.

        A clean view of an already-open paper returns to its owner at the preview's page,
        fitted to the owner's width, without creating a second tab.
        """
        quick = self.tab().quick
        others = [pane for pane in self.all_panes() if pane is not quick and pane.key == quick.key]
        if others and not quick.modified and not self.comments.has_draft(quick):
            source = quick.view.doc.source
            page = current_page(quick.view)
            self.close_quick(ask=False)
            self.open_source(source)
            view = self.pane().view
            view.fit_width()
            view.goto(page)
        else:
            self._add_tab(self._wrap(self.tab().take_quick()))

    def sync_zoom_label(self):
        pane = self.tab().main if self.tab() else None
        text = "Fit width" if not pane or pane.view.fit else f"{round(pane.view.zoom * 100)}%"
        if btn := self.main_bar.widgetForAction(self.fit_action):
            reserve_zoom_width(self.fit_action, btn, text)

    # ---- save state -----------------------------------------------------------------------
    def refresh_save_state(self, *_):
        """Lightweight update of tab markers, save button, status bar, and window title."""
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            state = min((p.state for p in tab.panes()), key=WORST_FIRST.index)
            draft = any(self.comments.has_draft(p) for p in tab.panes())
            self.tabs.setTabText(i, tab.title[:28].replace("&", "&&") + (MARKERS.get(state, "") or (" ●" if draft else "")))
            self.tabs.setTabToolTip(i, f"{tab.title} — {state.value}")
            self.tabs.tabBar().setAccessibleTabName(i, f"{tab.title} — {state.value}"
                                                   + (" — Comment draft" if draft else ""))
            for side in (QTabBar.LeftSide, QTabBar.RightSide):
                if button := self.tabs.tabBar().tabButton(i, side):
                    button.setAccessibleName(f"Close {tab.title}")
        pane = self.pane()
        self.reader_stack.setCurrentWidget(self.tabs if pane else self.welcome)
        dirty = bool(pane and pane.modified and not pane.view.locked)
        self.save_action.setEnabled(dirty)
        if save_btn := self.main_bar.widgetForAction(self.save_action):
            set_props(save_btn, dirty=dirty)
        if pane is None:
            self.setWindowTitle("PaperAssist")
            self.state_label.clear()
            return
        detail = f"{pane.state.value}: {pane.view.doc.error}. Use Save to retry." if pane.state is SaveState.FAILED else pane.state.value
        if pane.view.locked:
            detail = "Read-only, last saved version"
        if self.comments.has_draft(pane):
            detail += " · Comment draft"
        self.state_label.setText(f"{pane.title} — {detail}")
        marker = MARKERS.get(pane.state, "").strip()
        self.setWindowTitle(f"{marker} {pane.title} — PaperAssist".strip() if marker else f"{pane.title} — PaperAssist")

    def refresh(self, *_):
        """Recompute locks, columns, toolbars, tab labels, window title and status line."""
        panes = self.all_panes()
        for pane in panes:
            locked = locked_by_other(pane, panes)
            if pane.view.locked and not locked:
                try:
                    pane.view.reload()  # the other view saved: this one showed an older version
                except (OSError, ValueError) as error:
                    self.statusBar().showMessage(f"Could not reload {pane.title}: {error}", 8000)
                    continue
            pane.set_locked(locked)
            if pane.quick:
                pane.refresh_navigation()
        self.refresh_save_state()
        if self.annotation_bar is not None:
            self.annotation_bar.refresh()
        self._update_columns()
        self.page_field.show_page(self.main_view())
        self.sync_zoom_label()
        self.refreshed.emit()

    def save(self):
        pane = self.pane()
        if pane and pane.modified and not pane.view.locked:
            self._save_pane(pane)

    def _save_pane(self, pane):
        saved = pane.save()
        if not saved:
            self.report_failure(pane)
        return saved

    def report_failure(self, pane):
        QMessageBox.warning(self, "Save failed", f"{pane.title} could not be saved:\n{pane.view.doc.error}\n\n"
                            "Your changes are still open. Fix the problem and save again.")

    # ---- closing ----------------------------------------------------------------------------
    def _evict_closed(self, closed_panes):
        remaining = self.all_panes()
        open_keys = {pane.key for pane in remaining}
        open_docs = {pane.view.doc.source.document_id for pane in remaining if pane.view.doc.source.document_id is not None}
        for pane in closed_panes:
            if pane.key not in open_keys:
                self.outlines.pop(pane.key, None)
            doc_id = pane.view.doc.source.document_id
            if doc_id is not None and doc_id not in open_docs:
                self.details.evict(doc_id)
                self.acquisition.evict(doc_id)

    def ask_decision(self, pane):
        box = QMessageBox(QMessageBox.Question, "Unsaved changes", f"Save changes to {pane.title}?",
                          QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, self)
        box.setInformativeText("Your changes will be lost if you discard them.")
        return {QMessageBox.Save: SAVE, QMessageBox.Discard: DISCARD}.get(box.exec(), CANCEL)

    def confirm(self, panes):
        """True when closing these panes may go ahead: every modified one was saved or discarded."""
        for pane in panes:
            pane.view.finish_interaction()
        if any(pane.state is SaveState.SAVING for pane in panes):  # a close request can arrive while the save repaints
            self.statusBar().showMessage("Wait for the save to finish before closing.", 6000)
            return False
        decisions = collect_decisions(panes, self.ask_decision,
                                      lambda p: p.modified or self.comments.has_draft(p))
        if decisions is None or not apply_decisions(decisions, self._save_pending):
            return False
        for pane, answer in decisions:
            if answer == DISCARD:
                self.comments.discard_draft(pane)
        return True

    def _save_pending(self, pane):
        if pane.modified and not self._save_pane(pane):
            return False
        return not self.comments.has_draft(pane) or self.comments.save_draft(pane)

    def close_documents(self, document_ids):
        """Close any open tabs or quick views showing these document IDs before deleting them."""
        targets = set(document_ids)
        if not targets:
            return
        for doc_id in targets:
            if watcher := self._ocr_watchers.pop(doc_id, None):
                watcher.cancel()
                watcher.stop()
                watcher.deleteLater()
        closed = []
        for i in range(self.tabs.count() - 1, -1, -1):
            tab = self.tabs.widget(i)
            if tab.main.view.doc.source.document_id in targets:
                panes = tab.panes()
                for pane in panes:
                    if pane.view.comment_draft is not None:
                        self.comments.discard_draft(pane)
                self.tabs.removeTab(i)
                for pane in panes:
                    pane.release()
                closed.extend(panes)
                tab.deleteLater()
            elif tab.quick and tab.quick.view.doc.source.document_id in targets:
                quick = tab.quick
                if quick.view.comment_draft is not None:
                    self.comments.discard_draft(quick)
                tab.close_quick()
                closed.append(quick)
        if closed:
            self._evict_closed(closed)
            self.refresh()

    def close_tab(self, index):
        tab = self.tabs.widget(index)
        if tab is None or not self.confirm(tab.panes()):
            return False
        panes = tab.panes()
        self.tabs.removeTab(index)
        for pane in panes:
            pane.release()
        self._evict_closed(panes)
        tab.deleteLater()
        self.refresh()
        return True

    def _session_payload(self):
        tabs = []
        active_tab = self.tabs.currentIndex()
        saved_active = 0
        for i in range(self.tabs.count()):
            tab = self.tabs.widget(i)
            main_id = tab.main.view.doc.source.document_id
            if main_id is None:
                continue
            if i == active_tab:
                saved_active = len(tabs)
            quick_id = tab.quick.view.doc.source.document_id if tab.quick else None
            active_pane = "quick" if (tab.quick is not None and tab.active is tab.quick) else "main"
            tabs.append({
                "main_id": main_id,
                "quick_id": quick_id,
                "label": tab.label,
                "active_pane": active_pane,
                "shares": {
                    "vertical": float(tab.shares.get(Qt.Vertical, 0.4)),
                    "horizontal": float(tab.shares.get(Qt.Horizontal, 0.5)),
                },
            })
        return {"version": 1, "active_tab": saved_active if tabs else 0, "tabs": tabs}

    def save_session(self):
        if self.workspace is None:
            return
        try:
            self.workspace.save_session(self._session_payload())
        except (OSError, ValueError):
            pass

    def restore_session(self):
        if self.workspace is None:
            return
        session = self.workspace.get_session()
        if not session or not session.get("tabs"):
            return
        self._restoring_session = True
        try:
            for entry in session["tabs"]:
                try:
                    tab = self.open_library_document(entry["main_id"])
                except (KeyError, OSError, ValueError):
                    continue
                if tab is None:
                    continue
                shares = entry.get("shares") or {}
                tab.shares[Qt.Vertical] = float(shares.get("vertical", 0.4))
                tab.shares[Qt.Horizontal] = float(shares.get("horizontal", 0.5))
                if entry.get("label"):
                    self.set_tab_label(tab, entry["label"])
                quick_id = entry.get("quick_id")
                if quick_id is not None:
                    try:
                        quick_pane = self.open_library_document_in_quick_view(quick_id, tab=tab)
                    except (KeyError, OSError, ValueError):
                        quick_pane = None
                    if quick_pane is not None:
                        tab._arrange()
                        if entry.get("active_pane") == "main":
                            tab.activate(tab.main)
                        elif entry.get("active_pane") == "quick":
                            tab.activate(quick_pane)
            if self.tabs.count():
                active_tab = max(0, min(session.get("active_tab", 0), self.tabs.count() - 1))
                self.tabs.setCurrentIndex(active_tab)
                self.refresh()
        finally:
            self._restoring_session = False

    def start_ocr(self, document_id):
        if self.workspace is None or document_id is None:
            return
        if document_id in self._ocr_watchers:
            self.statusBar().showMessage("Offline OCR is already running for this paper.", 4500)
            return
        try:
            job = self.workspace.ocr_document(document_id)
        except Exception as error:
            self.statusBar().showMessage(f"Could not start offline OCR: {error}", 8000)
            return
        watcher = self._ocr_watchers[document_id] = JobWatcher(self.workspace, job, self)
        watcher.progress.connect(lambda record, doc_id=document_id: self._ocr_progress(doc_id, record))
        watcher.finished.connect(lambda record, doc_id=document_id: self._ocr_finished(doc_id, record))
        self.statusBar().showMessage("Recognizing scanned text (OCR)…")

    def _ocr_progress(self, document_id, job):
        progress = job.get("progress") or {}
        if page := progress.get("page"):
            stage = "rendering" if progress.get("stage") == "rendering" else "recognizing"
            self.statusBar().showMessage(f"Offline OCR: {stage} page {page}…")
        else:
            self.statusBar().showMessage("Recognizing scanned text (OCR)…")

    def _ocr_finished(self, document_id, job):
        if watcher := self._ocr_watchers.pop(document_id, None):
            watcher.deleteLater()
        if job["status"] != "completed":
            detail = job.get("error") or job["status"]
            self.statusBar().showMessage(f"Offline OCR {detail}.", 8000)
            return
        result = job.get("result") or {}
        status = result.get("status", "completed")
        if status in ("completed", "empty"):
            for pane in self.all_panes():
                if pane.view.doc.source.document_id != document_id:
                    continue
                pane.view.doc.invalidate_text_cache()
                pane.view._visible_selection.clear()
                if pane.find_bar.isVisible() and (query := pane.find_bar.field.text()):
                    pane.find_bar._last = query
                    pane.view.find(query, pane.view._direction)
                else:
                    pane.find_bar._sync_ocr_button()
        if status == "completed":
            if result.get("pages_recognized", 0) > 0 or self.details.loaded.get(document_id, {}).get("body_ocr_pending"):
                self.details.analyze(document_id)
            if result.get("cache_hit"):
                message = "Offline OCR ready from cache."
            else:
                count = result.get("pages_recognized", 0)
                message = f"Offline OCR finished ({count} page{'s' if count != 1 else ''})."
        elif status == "empty":
            message = result.get("message") or "Offline OCR found no readable text."
        else:
            message = result.get("message") or f"Offline OCR {status}."
        self.statusBar().showMessage(message, 8000)

    def closeEvent(self, event):
        if getattr(self, '_closing', False):
            return event.ignore()
        self._closing = True
        accepted = False
        try:
            if (opener := getattr(self, 'file_opener', None)) and opener.busy:
                self.statusBar().showMessage('PDFs are still opening. Wait for opening to finish before closing.', 8000)
                return event.ignore()
            if not self.confirm(self.all_panes()):
                return event.ignore()
            self.save_session()
            for watcher in self._ocr_watchers.values():
                watcher.stop()
            self._ocr_watchers.clear()
            for pane in self.all_panes():
                pane.release()  # also stores the reading positions
            self.details.close()
            self.acquisition.close()
            for dialog in self.findChildren(QDialog):
                dialog.close()
            event.accept()
            accepted = True
        finally:
            self._closing = accepted
