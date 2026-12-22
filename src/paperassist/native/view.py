"""Continuous vertical PDF view: lazy rendering, selection, links, highlights, search hits."""
from bisect import bisect_left
from collections import deque
from operator import itemgetter
import gc
import math
import sqlite3
import time
from urllib.parse import urlparse

from PySide6.QtCore import (QAbstractAnimation, QEasingCurve, QEvent, QEventLoop, QKeyCombination, QPointF, QRectF,
                            Qt, QTimer, QUrl, QVariantAnimation, Signal)
from PySide6.QtGui import (QColor, QContextMenuEvent, QCursor, QDesktopServices, QGuiApplication, QImage,
                         QKeySequence, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QMenu, QScrollBar, QToolTip

from .bookmarks import BookmarksModel
from .document import SaveState
from .engine import HIGHLIGHT, Rect
from .layout import MARGIN, PageCache, PageLayout
from .platform import trim_heap
from .positions import current_page
from .theme import BOOKMARK_BORDER, BOOKMARK_RED, BOOKMARK_RED_HOVER, BOOKMARK_RED_INACTIVE, MUTED

CACHE_BYTES = 120 * 1024 * 1024  # about five fit-width pages at 1.5x HiDPI
ZOOM_RANGE = (0.2, 4.0)
WHEEL_LINE_PX = 33  # x the OS wheel line count: about 100 px per notch at the default 3 lines
WHEEL_GLIDE_MS = 150
LINK_SCHEMES = {"http", "https", "mailto"}  # a PDF must not be able to launch local files
BACKGROUND = QColor("#dce2dc")
PAGE_SHADOW = QColor(39, 59, 57, 28)
PAGE_BORDER = QColor("#c4cec4")
SELECTION, HIT, CURRENT_HIT = QColor(40, 110, 255, 80), QColor(255, 150, 0, 90), QColor(255, 90, 0, 160)
_MODIFIER_KEYS = {Qt.Key_Shift, Qt.Key_Control, Qt.Key_Alt, Qt.Key_Meta, Qt.Key_AltGr}


class PdfView(QAbstractScrollArea):
    annotation_selection_changed = Signal()
    edited = Signal()     # content or save state changed
    activated = Signal()  # the user clicked or focused this view
    moved = Signal()      # scrolled or zoomed, for reading-position persistence
    message = Signal(str)
    search_updated = Signal(str)
    selection_changed = Signal()
    comment_selection_changed = Signal(object)
    comment_requested = Signal(object)  # 1-based page number at cursor when opened without a text selection
    comment_edit_requested = Signal(object)
    ocr_requested = Signal(object)  # document_id or None
    bookmark_manage_requested = Signal()
    bookmark_rename_requested = Signal(str)

    def __init__(self, doc, client):
        super().__init__()
        self.doc, self.client = doc, client
        self.highlights_visible = True
        self._rendered_data_id = id(doc.pdf.data)
        self.doc_id = client.open(
            self._render_source(),
            highlights=self.highlights_visible,
            ocr_cache_dir=getattr(doc.source, "ocr_cache_dir", None),
            sha256=getattr(doc.source, "sha256", None),
        )
        client.page_ready.connect(self._page_ready)
        client.drawing_changed.connect(self._drawing_changed)
        self.zoom, self.fit = 1.0, True
        self._held = None  # (state it left, (page, x, y) under the cursor) of the last Ctrl+wheel step
        self.cache = PageCache(CACHE_BYTES)  # page -> (scale, render id, QPixmap, highlights_visible)
        self.render_seconds = deque(maxlen=256)  # worker-side time of recent pages this view received
        self.locked = False  # another view of this PDF has unsaved edits
        self.tool = 'select'  # 'select', 'pan', 'highlight', 'ink', or 'comment'
        self.highlight_color, self.ink_color = HIGHLIGHT, (0, 0, 0)
        self.ink_width, self.highlight_width = 2, 12  # a highlight's width only matters for freehand ones
        self.selected_annotation = None
        self.notes_model = None
        self.selected_comment = None
        self.comment_draft = None
        self._comment_bands, self._comment_paths, self._comment_focus = {}, {}, []
        self._comment_pen = QPen(QColor("#d42020"), 1.5, Qt.DashLine)
        self._comment_focus_pen = QPen(QColor("#aa700f"), 1)
        self._stroke, self._stroke_freehand = [], False
        self.selection, self.selection_lines = None, []  # ((page, word), (page, word))
        self.all_selected = False
        self._visible_selection = {}
        self.hits, self.hit = [], -1
        self.search_pending = False
        self._query, self._direction = "", 1
        self.bookmarks_model = BookmarksModel(None, None, self)
        self.bookmarks_model.changed.connect(self._bookmarks_changed)
        self._hovered_bookmark = None
        self._hovered_bookmark_delete = False
        self._bookmark_press = None
        self.history = []  # page anchors (page, fraction) for Back
        self._remember_hit = False
        self.internal_link_handler = None  # return True when a citation consumes an internal link
        self._outlines = []
        self._outline_pen = QPen(QColor("#b24732"), 2, Qt.DashLine)
        self._outline_timer = QTimer(self, singleShot=True, timeout=self.clear_outlines)
        self.first_paint = None
        self._press, self._anchor_word, self._drag = None, None, QPointF()
        self._multi_click = None
        self._pan = None
        self._space_pan, self._space_panned = False, False
        self._transform = None
        self._autoscroll = QTimer(self, interval=40, timeout=self._autoscroll_step)
        self._context_menu = QMenu(self)
        self._context_menu.setToolTipsVisible(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.viewport().setMouseTracking(True)
        self.verticalScrollBar().setSingleStep(48)
        self._glide = QVariantAnimation(self, duration=WHEEL_GLIDE_MS, easingCurve=QEasingCurve.OutCubic)
        self._glide.valueChanged.connect(self._glide_step)
        self._gliding = False  # true only while the animation itself writes the scrollbar
        # Any other movement (jump, key, drag, zoom, resize) must win over the glide, so watch the bar
        # instead of stopping the animation at every call site.
        self.verticalScrollBar().valueChanged.connect(self._stop_foreign_glide)
        self.verticalScrollBar().rangeChanged.connect(self._glide.stop)
        self.pages = PageLayout(doc.sizes, self.zoom, self.viewport().width())
        self._update_scrollbars()

    @property
    def panning(self):
        return self.tool == 'pan'

    @panning.setter
    def panning(self, value):
        if value:
            self.tool = 'pan'
        elif self.tool == 'pan':
            self.tool = 'select'
        self._update_cursor()

    @property
    def highlighting(self):
        return self.tool == 'highlight'

    @highlighting.setter
    def highlighting(self, value):
        if value:
            self.tool = 'highlight'
        elif self.tool == 'highlight':
            self.tool = 'select'
        self._update_cursor()

    @property
    def drawing(self):
        return self.tool == 'ink'

    @drawing.setter
    def drawing(self, value):
        if value:
            self.tool = 'ink'
        elif self.tool == 'ink':
            self.tool = 'select'
        self._update_cursor()

    @property
    def commenting(self):
        return self.tool == 'comment'

    @commenting.setter
    def commenting(self, value):
        if value:
            self.tool = 'comment'
        elif self.tool == 'comment':
            self.tool = 'select'
        self._update_cursor()

    def _render_source(self):
        # Library documents pass their hash-verified byte snapshot so the worker cannot read a tampered file.
        if self.doc.source.document_id is None and not self.doc.modified:
            path = getattr(self.doc.source, "path", None)
            if path is not None and path.is_file():
                return path
        return self.doc.pdf.data

    @property
    def read_only(self):
        """No edit may start while another view holds unsaved edits or this one is being written."""
        return self.locked or self.doc.state is SaveState.SAVING

    # ---- geometry -------------------------------------------------------------------
    def _scale(self):
        return round(self.zoom * self.devicePixelRatioF(), 3)

    def _update_scrollbars(self):
        view = self.viewport().size()
        for bar, total, extent in ((self.verticalScrollBar(), self.pages.height, view.height()),
                                   (self.horizontalScrollBar(), self.pages.width, view.width())):
            bar.setRange(0, max(0, int(total) - extent))
            bar.setPageStep(extent)

    def _relayout(self):
        self.pages = PageLayout(self.doc.sizes, self.zoom, self.viewport().width())
        self._update_scrollbars()

    def _scroll_top(self):
        return self.verticalScrollBar().value()

    def visible_pages(self, margin=0):
        top = self._scroll_top()
        return self.pages.visible(top - margin, top + self.viewport().height() + margin)

    def _set_zoom(self, zoom, fit=False, *, hold=None):
        """Keep the top edge in place, or the point of the page under the viewport position `hold`."""
        if hold is None:
            page, fraction = self.pages.anchor(self._scroll_top())
        else:
            # Scrollbars hold whole pixels and stop at their range. While the cursor rests, keep the point
            # of the first wheel step: read back after every step, it would drift away.
            held = self._held
            point = held[1] if held and held[0] == self._zoom_state(hold) else self._locate(hold)
        self.zoom, self.fit = max(ZOOM_RANGE[0], min(zoom, ZOOM_RANGE[1])), fit
        self._relayout()
        if hold is None:
            self.verticalScrollBar().setValue(int(self.pages.top_of(page, fraction)))
        else:
            x, y = self.pages.to_content(*point)
            self.horizontalScrollBar().setValue(round(x - hold.x()))
            self.verticalScrollBar().setValue(round(y - hold.y()))
            self._held = self._zoom_state(hold), point
        self._after_move()

    def _zoom_state(self, pos):
        return pos, self.zoom, self.horizontalScrollBar().value(), self._scroll_top()

    def zoom_by(self, factor):
        self._set_zoom(self.zoom * factor)

    def fit_width(self):
        widest = max((w for w, _ in self.doc.sizes), default=0)
        if widest <= 0:
            return
        self._set_zoom((self.viewport().width() - 2 * MARGIN) / widest, fit=True)

    def goto(self, page, y=0.0, *, remember=False):
        """Scroll so that the point y (PDF points) of a page sits just below the top edge.

        Only jumps the user may want to undo ask to remember; plain navigation must not fill Back.
        """
        bar = self.verticalScrollBar()
        before, here = bar.value(), self.pages.anchor(bar.value())
        bar.setValue(int(self.pages.top_of(page, 0) + y * self.zoom - (40 if y else MARGIN)))
        # Anchors, not pixels: the user may zoom or resize before coming back. A jump that
        # does not move (the same outline entry clicked twice) leaves nothing to return to.
        if remember and bar.value() != before and (not self.history or self.history[-1] != here):
            self.history.append(here)

    def follow(self, link):
        if link.uri:
            if urlparse(link.uri).scheme in LINK_SCHEMES:
                QDesktopServices.openUrl(QUrl(link.uri))
        else:
            if self.internal_link_handler and self.internal_link_handler(link):
                return
            self.goto(link.page, link.y, remember=True)

    def outline_rects(self, rectangles, milliseconds=1800, color=None):
        """Briefly mark (zero-based page, display-space Rect) pairs without editing PDF bytes."""
        self._outlines = list(rectangles)
        self._outline_pen.setColor(QColor(color or "#b24732"))
        self._outline_timer.start(milliseconds)
        self.viewport().update()

    def clear_outlines(self):
        self._outlines.clear()
        self.viewport().update()

    @property
    def reading_mark(self):
        active = self.bookmarks_model.active()
        return (active["page"] - 1, active["offset"], active.get("left", 0.0)) if active else None

    def set_bookmarks_model(self, model):
        if self.bookmarks_model is not None:
            try:
                self.bookmarks_model.changed.disconnect(self._bookmarks_changed)
            except RuntimeError:
                pass
        self.bookmarks_model = model
        model.changed.connect(self._bookmarks_changed)
        self._bookmarks_changed()

    def _bookmarks_changed(self):
        if self._hovered_bookmark and not self.bookmarks_model.find(self._hovered_bookmark):
            self._hovered_bookmark = None
            self._hovered_bookmark_delete = False
        self.viewport().update()

    def set_reading_mark(self, page=None, offset=None, left=None, label=""):
        if len(self.doc) == 0:
            return None
        if page is None or offset is None:
            page, offset = self.reading_position()
        if left is None:
            horizontal = self.horizontalScrollBar()
            left = horizontal.value() / max(1, horizontal.maximum())
        entry, created = self.bookmarks_model.add(page + 1, offset, left, label=label)
        if entry is not None:
            verb = "set" if created else "updated"
            self.message.emit(f"Reading mark {verb} on page {entry['page']}.")
            self.viewport().update()
        return entry

    def return_to_mark(self):
        model = self.bookmarks_model
        target = model.active()
        if target is None:
            self.message.emit("Set a reading mark in this pane first.")
            return
        if len(model.bookmarks) > 1 and len(self.doc):
            cur_page, cur_offset = self.reading_position()
            if cur_page == target["page"] - 1 and abs(cur_offset - target["offset"]) < 0.03:
                target = model.next_after(target["id"])
        self.jump_to_bookmark(target["id"], remember=False)
        if len(model.bookmarks) > 1:
            idx = next((i + 1 for i, b in enumerate(model.bookmarks) if b["id"] == target["id"]), 1)
            label = f": {target['label']}" if target.get("label") else ""
            self.message.emit(f"Bookmark {idx}/{len(model.bookmarks)}{label} (page {target['page']}).")

    def jump_to_bookmark(self, bookmark_id, *, remember=False):
        bookmark = self.bookmarks_model.find(bookmark_id)
        if bookmark is None or not 1 <= bookmark["page"] <= len(self.doc):
            return False
        bar = self.verticalScrollBar()
        before, here = bar.value(), self.pages.anchor(bar.value())
        self.bookmarks_model.active_id = bookmark["id"]
        self.restore_position(bookmark["page"] - 1, bookmark["offset"])
        hbar = self.horizontalScrollBar()
        hbar.setValue(round(bookmark.get("left", 0.0) * hbar.maximum()))
        if remember and bar.value() != before and (not self.history or self.history[-1] != here):
            self.history.append(here)
        self.bookmarks_model.changed.emit()
        self.viewport().update()
        return True

    def delete_bookmark(self, bookmark_id):
        removed = self.bookmarks_model.remove(bookmark_id)
        if removed is not None:
            self.message.emit(f"Bookmark removed (page {removed['page']}).")
            return True
        return False

    def reading_position(self):
        page = current_page(self)
        _, y, _, height = self.pages.rect(page)
        # A page can be the most visible one while its top is below the viewport.
        return page, (self._scroll_top() - y) / height

    def restore_position(self, page, offset):
        bar = self.verticalScrollBar()
        bar.setValue(round(max(0, min(bar.maximum(), self.pages.top_of(page, offset)))))

    def go_back(self):
        if self.history:
            self.restore_position(*self.history.pop())

    # ---- rendering ------------------------------------------------------------------
    def _after_move(self):
        if self._hovered_bookmark is not None:
            local = self.viewport().mapFromGlobal(QCursor.pos())
            self._update_bookmark_hover(QPointF(local) if self.viewport().rect().contains(local) else None)
        self.viewport().update()
        self._want()
        self.moved.emit()

    def _render_plan(self):
        """Keep all visible pages within the cache budget before considering prefetch."""
        visible = self.visible_pages()
        if not visible:
            return {}
        area = sum(self.doc.sizes[p][0] * self.doc.sizes[p][1] for p in visible)
        # Budget a single visible page alongside its largest neighbor so crossing a page
        # boundary at high zoom / HiDPI keeps the same scale and avoids re-rendering it.
        if len(visible) == 1 and len(self.doc.sizes) > 1:
            p = visible[0]
            neighbor = max((self.doc.sizes[q][0] * self.doc.sizes[q][1]
                            for q in (p - 1, p + 1) if 0 <= q < len(self.doc.sizes)), default=0)
            scale_area = area + neighbor
        else:
            scale_area = area
        # Leave room for PDFium's pixel rounding. Multiple visible pages share one scale.
        scale = min(self._scale(), math.sqrt(self.cache.budget / (4 * scale_area)) * 0.99)
        scale = math.floor(scale * 1000) / 1000
        plan = {page: scale for page in visible}
        used = sum(math.ceil(self.doc.sizes[p][0] * scale) * math.ceil(self.doc.sizes[p][1] * scale) * 4
                   for p in visible)
        for page in self.visible_pages(self.viewport().height() // 2):
            if page in plan:
                continue
            width, height = self.doc.sizes[page]
            size = math.ceil(width * scale) * math.ceil(height * scale) * 4
            if used + size <= self.cache.budget:
                plan[page] = scale
                used += size
        return plan

    def _fresh(self, page, scale=None):
        entry = self.cache.get(page)
        scale = self._render_plan().get(page) if scale is None else scale
        return (entry is not None and entry[0] == scale and entry[1] == self.doc_id
                and entry[3] == self.highlights_visible)

    def _want(self):
        """Ask the render process for what is visible plus half a screen; hidden views ask for nothing."""
        jobs = []
        if self.isVisible():
            jobs = [(page, scale) for page, scale in self._render_plan().items() if not self._fresh(page, scale)]
        self.client.want(self.doc_id, jobs)

    def _page_ready(self, doc_id, page, scale, width, height, rgb, seconds):
        if doc_id != self.doc_id or not self.isVisible() or self._render_plan().get(page) != scale:
            return  # late pixels for a view that was hidden meanwhile must not refill its cache
        if self._fresh(page, scale):
            return  # asked for again while it was being drawn: these are the same pixels
        pixmap = QPixmap.fromImage(QImage(rgb, width, height, width * 3, QImage.Format_RGB888))
        pixmap.setDevicePixelRatio(self.devicePixelRatioF())
        self.cache.put(page, (scale, doc_id, pixmap, self.highlights_visible), width * height * 4,
                       protected=self.visible_pages())
        self.render_seconds.append(seconds)
        self.viewport().update()

    def _drawing_changed(self, process_lost):
        if process_lost:
            if self.isVisible():
                self.message.emit(self.client.failure(self.doc_id) or "Page drawing stopped and was restarted.")
            self._want()
        self.viewport().update()

    def has_page(self, page):
        return self._fresh(page)

    def refresh_render(self, pages=None, *, preserve_citations=True):
        """After the file changed: render from the new bytes, keep showing the old pixels meanwhile."""
        old = self.doc_id
        self._rendered_data_id = id(self.doc.pdf.data)
        self.doc_id = self.client.open(
            self._render_source(),
            inherit_from=old if preserve_citations else None,
            highlights=self.highlights_visible,
            ocr_cache_dir=getattr(self.doc.source, "ocr_cache_dir", None),
            sha256=getattr(self.doc.source, "sha256", None),
        )
        if pages is not None:
            for page, ((scale, _, pixmap, visible), size) in list(self.cache.entries.items()):
                if page not in pages:
                    self.cache.entries[page] = ((scale, self.doc_id, pixmap, visible), size)
        self.client.close(old)
        self._want()
        if self.search_pending or (self._query and not preserve_citations):
            self.find(self._query, self._direction)

    def set_highlights_visible(self, visible):
        if visible != self.highlights_visible:
            self.highlights_visible = visible
            if not visible and self.selected_annotation:  # a hidden highlight must not stay selected
                page, index = self.selected_annotation
                item = next((a for a in self.doc.annotations(page) if a['index'] == index), None)
                if item and (item['subtype'] == 'highlight' or item['freehand']):
                    self.select_annotation(None)
            self.client.set_highlights(self.doc_id, visible)
            self._want()  # the old pixels stay on screen until the new ones arrive
            self.viewport().update()

    def reload(self):
        self._visible_selection.clear()
        self._held = None
        self.doc.reload()
        self.refresh_render(preserve_citations=False)
        self.viewport().update()

    def release(self):
        self.search_pending = False
        self.cache.clear()
        self.client.close(self.doc_id)
        gc.collect()
        trim_heap()

    def showEvent(self, event):
        super().showEvent(event)
        self.fit_width() if self.fit else self._want()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._glide.stop()
        self._space_pan, self._space_panned, self._pan = False, False, None
        self._hovered_bookmark, self._hovered_bookmark_delete, self._bookmark_press = None, False, None
        self._update_cursor()
        self._visible_selection.clear()
        self.cache.clear()  # a hidden tab must not keep ~100 MB of pages
        self.doc.hibernate()
        self.client.want(self.doc_id, [])
        gc.collect()
        trim_heap()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self._space_pan or self._pan:
            self._space_pan, self._space_panned, self._pan = False, False, None
            self._update_cursor()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fit and self.isVisible():
            self.fit_width()
        else:
            self._relayout()
            self._want()

    def scrollContentsBy(self, dx, dy):
        self._after_move()

    def wheelEvent(self, event):
        notches = event.angleDelta().y() / 120
        if event.modifiers() & Qt.ControlModifier:
            if notches:  # touchpads send many small steps; a purely horizontal one must not zoom
                self._set_zoom(self.zoom * 1.1 ** notches, hold=event.position())
        elif event.modifiers() == Qt.NoModifier and event.phase() == Qt.NoScrollPhase and notches:
            self._glide_by(-notches * QApplication.wheelScrollLines() * WHEEL_LINE_PX)
            event.accept()
        else:  # touchpads bring their own momentum; Shift and horizontal wheels keep Qt's behavior
            super().wheelEvent(event)

    def _glide_by(self, delta):
        """Add a wheel notch to the target and glide there, as browsers do."""
        bar = self.verticalScrollBar()
        running = self._glide.state() == QAbstractAnimation.Running
        target = self._glide.endValue() if running and (self._glide.endValue() - bar.value()) * delta > 0 else bar.value()
        target = min(max(target + delta, bar.minimum()), bar.maximum())
        self._glide.stop()
        if round(target) != bar.value():
            self._glide.setStartValue(float(bar.value()))
            self._glide.setEndValue(float(target))
            self._glide.start()

    def _glide_step(self, value):
        self._gliding = True
        try:
            self.verticalScrollBar().setValue(round(value))
        finally:
            self._gliding = False

    def _stop_foreign_glide(self):
        if not self._gliding:
            self._glide.stop()

    def keyPressEvent(self, event):
        bar = self.verticalScrollBar()
        steps = {Qt.Key_Down: QScrollBar.SliderSingleStepAdd, Qt.Key_Up: QScrollBar.SliderSingleStepSub,
                 Qt.Key_PageDown: QScrollBar.SliderPageStepAdd, Qt.Key_PageUp: QScrollBar.SliderPageStepSub,
                 Qt.Key_Home: QScrollBar.SliderToMinimum, Qt.Key_End: QScrollBar.SliderToMaximum}
        if event.matches(QKeySequence.Copy):
            self.copy()
        elif event.matches(QKeySequence.SelectAll):
            self.select_all()
        elif event.matches(QKeySequence.Undo):
            self.undo()
        elif event.matches(QKeySequence.Redo) or event.keyCombination() == QKeyCombination(Qt.ControlModifier, Qt.Key_Y):
            self.redo()
        elif event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_annotation()
        elif event.key() == Qt.Key_Escape and self.selected_annotation:
            self.select_annotation(None)
        elif event.key() == Qt.Key_Escape and self.selected_comment is not None:
            self.select_comment(None)
        elif event.key() in steps:
            bar.triggerAction(steps[event.key()])
        elif event.key() == Qt.Key_Space:
            if event.modifiers() & Qt.ShiftModifier:
                bar.triggerAction(QScrollBar.SliderPageStepSub)
            elif event.modifiers() == Qt.NoModifier:
                if not event.isAutoRepeat() and not self._space_pan:
                    self._space_pan, self._space_panned = True, False
                    self._update_cursor()
            else:
                super().keyPressEvent(event)
        else:
            super().keyPressEvent(event)

    def keyReleaseEvent(self, event):
        if event.key() == Qt.Key_Space and self._space_pan:
            if event.isAutoRepeat():
                return
            panned = self._space_panned
            self._space_pan, self._space_panned = False, False
            self._update_cursor()
            if not panned:
                self.verticalScrollBar().triggerAction(QScrollBar.SliderPageStepAdd)
            return
        super().keyReleaseEvent(event)

    # ---- painting -------------------------------------------------------------------
    def _offset(self):
        return QPointF(-self.horizontalScrollBar().value(), -self._scroll_top())

    def _band(self, page, rect):
        x, y = self.pages.to_content(page, rect.x0, rect.y0)
        return QRectF(x + self._offset().x(), y + self._offset().y(), rect.width * self.zoom, rect.height * self.zoom)

    def _target(self, page, pixmap):
        """Where to draw a page. Snapping to device pixels and using the pixmap's own size keeps
        text crisp at fractional pixel ratios, where a stretched pixmap would be resampled."""
        x, y, w, h = self.pages.rect(page)
        dpr = self.devicePixelRatioF()
        x, y = x + self._offset().x(), y + self._offset().y()
        if pixmap is not None and abs(pixmap.width() / dpr - w) < 2:
            w, h = pixmap.width() / dpr, pixmap.height() / dpr
        return QRectF(round(x * dpr) / dpr, round(y * dpr) / dpr, w, h)

    def paintEvent(self, event):
        painter = QPainter(self.viewport())
        painter.fillRect(event.rect(), BACKGROUND)
        visible = self.visible_pages()
        visible_set = set(visible)
        for page in visible:
            entry = self.cache[page] if page in self.cache else None
            pixmap = entry[2] if entry else None
            box = self._target(page, pixmap)
            painter.fillRect(box.adjusted(1, 2, 2, 3), PAGE_SHADOW)
            if pixmap:
                painter.setRenderHint(QPainter.SmoothPixmapTransform, entry[0] != self._scale())  # stale: smooth stretch
                painter.drawPixmap(box, pixmap, QRectF(pixmap.rect()))
                self.first_paint = self.first_paint or time.perf_counter()
            else:
                painter.fillRect(box, Qt.white)
                if notice := self.client.failure(self.doc_id, page):
                    # Centered in the part on screen, so a zoomed page still shows it.
                    shown = box.intersected(QRectF(self.viewport().rect())).adjusted(16, 0, -16, 0)
                    painter.setPen(QColor(MUTED))
                    painter.drawText(shown, Qt.AlignCenter | Qt.TextWordWrap, notice)
            painter.setPen(PAGE_BORDER)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(box.adjusted(-0.5, -0.5, 0.5, 0.5))
        if self.selected_annotation and self.selected_annotation[0] in visible_set:
            page, index = self.selected_annotation
            item = next((a for a in self.doc.annotations(page) if a['index'] == index), None)
            if item:
                painter.setPen(QColor('#286eb8'))
                painter.setBrush(Qt.NoBrush)
                rect = self._transform['rect'] if self._transform else item['rect']
                box = self._band(page, rect).adjusted(-2, -2, 2, 2)
                painter.drawRect(box)
                if item['subtype'] == 'ink' and not self.read_only:
                    painter.setBrush(Qt.white)
                    for corner in (box.topLeft(), box.topRight(), box.bottomLeft(), box.bottomRight()):
                        painter.drawRect(QRectF(corner.x() - 4, corner.y() - 4, 8, 8))
        if self._stroke:
            color, width = (self.highlight_color, self.highlight_width) if self._stroke_freehand else (self.ink_color, self.ink_width)
            painter.setCompositionMode(QPainter.CompositionMode_Multiply if self._stroke_freehand else QPainter.CompositionMode_SourceOver)
            painter.setPen(QPen(QColor.fromRgbF(*color), width * self.zoom, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            page = self._stroke_page
            for a, b in zip(self._stroke, self._stroke[1:]):
                painter.drawLine(self._band(page, Rect(*a, *a)).topLeft(), self._band(page, Rect(*b, *b)).topLeft())
            painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        for page, rect, _ in self._paint_selection(visible):
            if page in visible_set:
                painter.fillRect(self._band(page, rect), SELECTION)
        if self.hits and visible:
            first = bisect_left(self.hits, visible[0], key=itemgetter(0))
            for i in range(first, len(self.hits)):
                page, rect = self.hits[i]
                if page > visible[-1]:
                    break
                painter.fillRect(self._band(page, rect), CURRENT_HIT if i == self.hit else HIT)
        painter.setBrush(Qt.NoBrush)
        self._comment_pen.setWidthF(1.5 / self.zoom)
        painter.setPen(self._comment_pen)
        for page in visible:
            if page in self._comment_paths:
                x, y, _, _ = self.pages.rect(page)
                offset = self._offset()
                painter.save()
                painter.translate(x + offset.x(), y + offset.y())
                painter.scale(self.zoom, self.zoom)
                painter.drawPath(self._comment_paths[page])
                painter.restore()
        painter.setPen(self._comment_focus_pen)
        for page, rect in self._comment_focus:
            if page in visible_set:
                painter.drawRect(self._band(page, rect))
        if self._outlines:
            painter.setPen(self._outline_pen)
            painter.setBrush(Qt.NoBrush)
            for page, rect in self._outlines:
                if page in visible_set:
                    painter.drawRect(self._band(page, rect))
        if bookmark_items := self._bookmark_geometries(visible):
            active = self.bookmarks_model.active()
            active_id = active["id"] if active else None
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing, True)
            for item in bookmark_items:
                bm = item["bookmark"]
                r = item["rect"]
                hovered = bm["id"] == self._hovered_bookmark
                path = QPainterPath(r.topRight())
                path.lineTo(r.topLeft())
                path.lineTo(r.left() + 5.0, r.center().y())
                path.lineTo(r.bottomLeft())
                path.lineTo(r.bottomRight())
                path.closeSubpath()
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(39, 59, 57, 45))
                painter.drawPath(path.translated(0.0, 1.5))
                fill = (
                    BOOKMARK_RED_HOVER if hovered
                    else BOOKMARK_RED if bm["id"] == active_id
                    else BOOKMARK_RED_INACTIVE
                )
                painter.setPen(QPen(QColor(BOOKMARK_BORDER), 1.0))
                painter.setBrush(QColor(fill))
                painter.drawPath(path)
                if hovered:
                    dr = item["delete_rect"]
                    center = dr.center()
                    if self._hovered_bookmark_delete:
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(0, 0, 0, 55))
                        painter.drawEllipse(center, 6.0, 6.0)
                    painter.setPen(QPen(Qt.white, 1.6, Qt.SolidLine, Qt.RoundCap))
                    painter.drawLine(QPointF(center.x() - 3.0, center.y() - 3.0),
                                     QPointF(center.x() + 3.0, center.y() + 3.0))
                    painter.drawLine(QPointF(center.x() + 3.0, center.y() - 3.0),
                                     QPointF(center.x() - 3.0, center.y() + 3.0))
            painter.restore()

    def _bookmark_geometries(self, visible=None):
        if not len(self.doc) or not self.bookmarks_model.bookmarks:
            return []
        visible = self.visible_pages() if visible is None else visible
        if not visible:
            return []
        by_page = {}
        for bookmark in self.bookmarks_model.bookmarks:
            page_idx = bookmark["page"] - 1
            if 0 <= page_idx < len(self.doc):
                by_page.setdefault(page_idx, []).append(bookmark)
        off = self._offset()
        view_right = self.viewport().width() - 2.0
        items = []
        for page in visible:
            page_bookmarks = by_page.get(page)
            if not page_bookmarks:
                continue
            px, py, pw, ph = self.pages.rect(page)
            page_top = py + off.y()
            page_right = px + pw + off.x()
            page_bottom = page_top + ph
            right_edge = min(page_right + 8.0, view_right)
            min_y = page_top + 4.0
            for bookmark in sorted(page_bookmarks, key=lambda b: b["offset"]):
                hovered = bookmark["id"] == self._hovered_bookmark
                w = 38.0 if hovered else 22.0
                h = 18.0 if hovered else 15.0
                frac = max(0.0, min(1.0, bookmark["offset"]))
                y = max(min_y, min(page_bottom - h - 4.0, page_top + frac * max(0.0, ph - h)))
                min_y = y + h + 2.0
                rect = QRectF(right_edge - w, y, w, h)
                delete_rect = QRectF(right_edge - 17.0, y, 17.0, h) if hovered else QRectF()
                items.append({"bookmark": bookmark, "rect": rect, "delete_rect": delete_rect})
        return items

    def bookmark_at(self, pos):
        for item in self._bookmark_geometries():
            if item["rect"].contains(pos):
                return item["bookmark"], bool(item["delete_rect"] and item["delete_rect"].contains(pos))
        return None, False

    def _update_bookmark_hover(self, pos):
        if pos is None:
            hovered, on_delete = None, False
        else:
            bm, on_delete = self.bookmark_at(pos)
            hovered = bm["id"] if bm else None
        if hovered != self._hovered_bookmark or on_delete != self._hovered_bookmark_delete:
            self._hovered_bookmark = hovered
            self._hovered_bookmark_delete = on_delete
            self.viewport().update()

    def viewportEvent(self, event):
        if event.type() == QEvent.Leave:
            self._update_bookmark_hover(None)
        elif event.type() == QEvent.ToolTip:
            bm, on_delete = self.bookmark_at(QPointF(event.pos()))
            if bm is not None:
                if on_delete:
                    tip = f"Delete bookmark (page {bm['page']})"
                elif bm.get("label"):
                    tip = f"Bookmark: {bm['label']} (page {bm['page']}) — click to jump, × to delete"
                else:
                    tip = f"Reading mark (page {bm['page']}) — click to jump, × to delete"
                QToolTip.showText(event.globalPos(), tip, self.viewport())
                return True
        return super().viewportEvent(event)

    # ---- mouse: pan, selection, links, highlight --------------------------------------
    def _locate(self, pos):
        """(page, x, y in points) for a viewport position, snapped to the nearest page."""
        return self.pages.to_page(pos.x() + self.horizontalScrollBar().value(), pos.y() + self._scroll_top())

    def _update_cursor(self, pos=None):
        if self._pan:
            self.viewport().setCursor(Qt.ClosedHandCursor)
            return
        if self._space_pan:
            self.viewport().setCursor(Qt.OpenHandCursor)
            return
        if pos is None:
            local = self.viewport().mapFromGlobal(QCursor.pos())
            if self.viewport().rect().contains(local):
                pos = QPointF(local)
        if pos is not None and len(self.doc):
            if self.bookmark_at(pos)[0] is not None:
                self.viewport().setCursor(Qt.PointingHandCursor)
                return
            page, x, y = self._locate(pos)
            if self.doc.try_link_at(page, x, y):
                self.viewport().setCursor(Qt.PointingHandCursor)
                return
        self.viewport().setCursor(Qt.OpenHandCursor if self.panning else Qt.IBeamCursor)

    def mousePressEvent(self, event):
        self.setFocus()
        self.activated.emit()
        if self._pan or self._transform or self._stroke:
            return
        if event.button() == Qt.BackButton:  # the mouse side button mirrors the Back action (Alt+Left)
            self.go_back()
            return
        if event.button() == Qt.MiddleButton or (event.button() == Qt.LeftButton and (self._space_pan or self.panning)):
            link = None
            if event.button() == Qt.LeftButton and self.panning and not self._space_pan and len(self.doc):
                page, x, y = self._locate(event.position())
                link = self.doc.link_at(page, x, y)
            if self._space_pan:
                self._space_panned = True
            self._pan = {"pos": event.position(), "button": event.button(), "moved": False, "link": link}
            self._update_cursor(event.position())
            return
        if event.button() != Qt.LeftButton:
            return
        bm, on_delete = self.bookmark_at(event.position())
        if bm is not None:
            self._bookmark_press = (bm["id"], on_delete)
            return
        page, x, y = self._locate(event.position())
        if self._multi_click is not None:
            ts, prev_page, prev_word = self._multi_click
            self._multi_click = None
            if ((time.monotonic() - ts) <= QApplication.doubleClickInterval() / 1000.0
                    and page == prev_page
                    and not (self.drawing or (self.highlighting and not self.doc.words(page)))):
                first_idx, last_idx = self.doc.line_word_range(page, prev_word)
                near = self.doc.word_near(page, x, y)
                if near is not None and first_idx <= near <= last_idx:
                    self.select_annotation(None)
                    self.select_comment(None)
                    self._clear_selection()
                    self._anchor_word = (page, first_idx)
                    self.selection = ((page, first_idx), (page, last_idx))
                    self.selection_lines = self.doc.selection_lines(*self.selection)
                    self._press = {"link": None, "moved": True, "annotation": None, "page": page, "comment": None}
                    self.viewport().update()
                    return
        if self.selected_annotation and not (self.highlighting or self.drawing or self.commenting or self.read_only):
            selected_page, index = self.selected_annotation
            item = next((a for a in self.doc.annotations(selected_page) if a['index'] == index), None)
            if item and item['subtype'] == 'ink':
                box = self._band(selected_page, item['rect']).adjusted(-2, -2, 2, 2)
                corners = (box.topLeft(), box.topRight(), box.bottomLeft(), box.bottomRight())
                handle = next((i for i, corner in enumerate(corners)
                               if abs(event.position().x() - corner.x()) <= 7 and abs(event.position().y() - corner.y()) <= 7), None)
                if handle is not None or box.adjusted(-4, -4, 4, 4).contains(event.position()):
                    self._transform = dict(page=selected_page, index=index, start=event.position(),
                                           original=item['rect'], rect=item['rect'], handle=handle)
                    return
        # Without any text to select (a scan), the Highlight tool paints a freehand stroke instead.
        freehand = self.highlighting and not self.doc.words(page)
        if (self.drawing or freehand) and not self.read_only:
            self.select_annotation(None)
            self._clear_selection()
            self._stroke_page, self._stroke, self._stroke_freehand = page, [(x, y)], freehand
            return
        picked = self.doc.annotation_at(page, x, y, 4 / self.zoom, self.highlights_visible) if not self.highlighting else None
        comment = self.comment_at(page, x, y) if not self.highlighting and not self.drawing else None
        self._press = {"link": self.doc.link_at(page, x, y), "moved": False, "annotation": picked, "page": page, "comment": comment}
        word = self.doc.word_at(page, x, y)
        if event.modifiers() & Qt.ShiftModifier and self._anchor_word and word is not None:
            self._press["moved"] = True  # Shift+click grows the selection like a drag would
            self._extend_selection(event.position())
            return
        self._clear_selection()
        self._anchor_word = None if word is None else (page, word)
        self.viewport().update()

    def mouseDoubleClickEvent(self, event):
        self.setFocus()
        self.activated.emit()
        if (event.button() != Qt.LeftButton or self._pan or self._transform or self._stroke
                or self._space_pan or self.panning or self.drawing or len(self.doc) == 0):
            return
        if self.bookmark_at(event.position())[0] is not None:
            return
        page, x, y = self._locate(event.position())
        if (self.highlighting and not self.doc.words(page)) or self.doc.link_at(page, x, y) is not None:
            return
        word = self.doc.word_near(page, x, y)
        if word is None:
            return
        self.select_annotation(None)
        self.select_comment(None)
        self._clear_selection()
        self._anchor_word = (page, word)
        self.selection = ((page, word), (page, word))
        self.selection_lines = self.doc.selection_lines(*self.selection)
        self._multi_click = (time.monotonic(), page, word)
        self._press = {"link": None, "moved": True, "annotation": None, "page": page, "comment": None}
        self.viewport().update()

    def _extend_selection(self, pos):
        page, x, y = self._locate(pos)
        word = self.doc.word_at(page, x, y)
        if self._anchor_word and word is not None:
            self._clear_selection()
            self.selection = (self._anchor_word, (page, word))
            self.selection_lines = self.doc.selection_lines(*self.selection)
            self.viewport().update()

    def _autoscroll_step(self):
        overshoot = min(0, self._drag.y()) or max(0, self._drag.y() - self.viewport().height())
        if overshoot:  # dragging past an edge keeps scrolling and growing the selection
            self.verticalScrollBar().setValue(self._scroll_top() + int(overshoot / 2) + (1 if overshoot > 0 else -1))
            self._extend_selection(self._drag)

    def mouseMoveEvent(self, event):
        if self._pan:
            delta = event.position() - self._pan["pos"]
            dx, dy = round(delta.x()), round(delta.y())
            if dx or dy:
                self._pan["moved"] = True
                self._pan["pos"] = QPointF(self._pan["pos"].x() + dx, self._pan["pos"].y() + dy)
                self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - dx)
                self.verticalScrollBar().setValue(self.verticalScrollBar().value() - dy)
            return
        if self._transform:
            drag = self._transform
            dx = (event.position().x() - drag['start'].x()) / self.zoom
            dy = (event.position().y() - drag['start'].y()) / self.zoom
            rect = drag['original']
            if drag['handle'] is None:
                drag['rect'] = Rect(rect.x0 + dx, rect.y0 + dy, rect.x1 + dx, rect.y1 + dy)
            else:
                left, top = drag['handle'] in (0, 2), drag['handle'] in (0, 1)
                ax, ay = (rect.x1 if left else rect.x0), (rect.y1 if top else rect.y0)
                vx, vy = (-rect.width if left else rect.width), (-rect.height if top else rect.height)
                scale = max(0.05, 1 + (dx * vx + dy * vy) / (vx * vx + vy * vy or 1))
                drag['rect'] = Rect(ax + (rect.x0 - ax) * scale, ay + (rect.y0 - ay) * scale,
                                    ax + (rect.x1 - ax) * scale, ay + (rect.y1 - ay) * scale)
            self.viewport().update()
            return
        page, x, y = self._locate(event.position())
        if self._stroke:
            if page == self._stroke_page:
                self._stroke.append((x, y))
                self.viewport().update()
            return
        if self._bookmark_press is not None:
            self._update_bookmark_hover(event.position())
            return
        if self._press is None:
            self._update_bookmark_hover(event.position())
            self._update_cursor(event.position())
            return
        self.select_annotation(None)
        self._press["moved"] = True
        self._drag = event.position()
        if not self._autoscroll.isActive():
            self._autoscroll.start()
        self._extend_selection(event.position())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.BackButton:  # must not end a press that another button started
            return
        if self._pan:
            if event.button() != self._pan["button"] and event.buttons() & self._pan["button"]:
                return
            pan, self._pan = self._pan, None
            self._update_cursor(event.position())
            if not pan["moved"] and pan["link"]:
                self.follow(pan["link"])
            return
        if self._transform:
            self._finish_transform()
            return
        if self._stroke:
            self._finish_stroke()
            return
        if self._bookmark_press is not None:
            bid, pressed_delete = self._bookmark_press
            self._bookmark_press = None
            bm, on_delete = self.bookmark_at(event.position())
            if bm is not None and bm["id"] == bid:
                if pressed_delete and on_delete:
                    self.delete_bookmark(bid)
                else:
                    self.jump_to_bookmark(bid, remember=False)
            self._update_bookmark_hover(event.position())
            self._update_cursor(event.position())
            return
        press, self._press = self._press, None
        self._autoscroll.stop()
        if press is None:
            return
        if not press['moved'] and press['comment'] is not None:
            self.select_comment(press['comment'])
        elif not press['moved'] and press['annotation']:
            self.select_annotation((press['page'], press['annotation']['index']))
        elif not press["moved"] and press["link"]:
            self.follow(press["link"])
        elif press["moved"] and self.highlighting and not self.read_only:
            self.highlight_selection()
        elif not press['moved']:
            self.select_annotation(None)
            self.select_comment(None)
        if press['moved']:
            self.selection_changed.emit()

    def contextMenuEvent(self, event):
        self.finish_interaction()
        self.setFocus()
        self.activated.emit()
        page = None
        offset = None
        if event.reason() == QContextMenuEvent.Mouse and len(self.doc):
            bm, _ = self.bookmark_at(QPointF(event.pos()))
            if bm is not None:
                menu = self._build_bookmark_context_menu(bm)
                menu.popup(event.globalPos())
                return
            page, x, y = self._locate(event.pos())
            page_height = self.doc.sizes[page][1]
            offset = y / page_height if page_height else 0.0
            if not (self.all_selected or self.selection_lines):
                comment = self.comment_at(page, x, y) if not self.highlighting and not self.drawing else None
                picked = self.doc.annotation_at(page, x, y, 4 / self.zoom, self.highlights_visible) if not self.highlighting else None
                if comment is not None:
                    self.select_comment(comment)
                elif picked:
                    self.select_annotation((page, picked["index"]))
        menu = self._build_context_menu(page, offset=offset)
        if event.reason() == QContextMenuEvent.Keyboard:
            first = next((action for action in menu.actions() if action.isEnabled() and not action.isSeparator()), None)
            if first is not None:
                menu.setActiveAction(first)
        # popup() uses the main event loop instead of blocking tests inside exec().
        menu.popup(event.globalPos())

    def _build_bookmark_context_menu(self, bookmark):
        menu = self._context_menu
        menu.clear()
        bid = bookmark["id"]
        title = bookmark["label"] or f"Page {bookmark['page']}"
        goto_action = menu.addAction(f"Go to bookmark ({title})")
        goto_action.triggered.connect(lambda _=False, bid=bid: self.jump_to_bookmark(bid, remember=False))
        rename_action = menu.addAction("Rename bookmark…")
        rename_action.triggered.connect(lambda _=False, bid=bid: self.bookmark_rename_requested.emit(bid))
        delete_action = menu.addAction("Delete bookmark")
        delete_action.triggered.connect(lambda _=False, bid=bid: self.delete_bookmark(bid))
        menu.addSeparator()
        manage_action = menu.addAction("Manage bookmarks…")
        manage_action.triggered.connect(self.bookmark_manage_requested.emit)
        return menu

    def _build_context_menu(self, page=None, offset=None):
        menu = self._context_menu
        menu.clear()
        has_selection = self.all_selected or bool(self.selection_lines)

        copy_action = menu.addAction("Copy")
        copy_action.setEnabled(has_selection)
        copy_action.triggered.connect(self.copy)

        copy_source = menu.addAction("Copy with source")
        copy_source.setEnabled(has_selection)
        copy_source.triggered.connect(self.copy_with_source)

        highlight_action = menu.addAction("Highlight")
        highlight_action.setEnabled(has_selection and not self.read_only)
        if self.read_only:
            highlight_action.setToolTip("This view is read-only while another view has unsaved changes.")
        highlight_action.triggered.connect(self.highlight_selection)

        comment_action = menu.addAction("Comment")
        comment_action.setEnabled(self.notes_model is not None)
        if self.notes_model is None:
            comment_action.setToolTip("Comments are available for papers in the library.")
        comment_page = None if (has_selection or page is None) else page + 1
        comment_action.triggered.connect(lambda _=False, p=comment_page: self.comment_requested.emit(p))

        menu.addSeparator()
        select_all_action = menu.addAction("Select all")
        select_all_action.setEnabled(len(self.doc) > 0)
        select_all_action.triggered.connect(self.select_all)

        menu.addSeparator()
        if page is not None and offset is not None:
            horizontal = self.horizontalScrollBar()
            left = horizontal.value() / max(1, horizontal.maximum())
            set_mark = menu.addAction("Set reading mark")
            set_mark.triggered.connect(
                lambda _=False, p=page, off=offset, l=left: self.set_reading_mark(p, off, l)
            )
        else:
            menu.addAction("Set reading mark", self.set_reading_mark)
        active_mark = self.bookmarks_model.active()
        jump = menu.addAction("Return to reading mark", self.return_to_mark)
        jump.setEnabled(active_mark is not None)
        if active_mark is not None:
            label = f": {active_mark['label']}" if active_mark.get("label") else ""
            jump.setText(f"Return to reading mark{label} (page {active_mark['page']})")
        manage = menu.addAction("Manage bookmarks…")
        manage.setEnabled(len(self.doc) > 0)
        manage.triggered.connect(self.bookmark_manage_requested.emit)

        if self.selected_comment is not None:
            menu.addSeparator()
            edit_comment = menu.addAction("Edit comment")
            edit_comment.setEnabled(self.notes_model is not None)
            edit_comment.triggered.connect(
                lambda _=False, note=self.selected_comment: self.comment_edit_requested.emit(note)
            )
            delete_comment = menu.addAction("Delete comment")
            delete_comment.setEnabled(self.notes_model is not None)
            delete_comment.triggered.connect(self.delete_annotation)
        elif self.selected_annotation is not None:
            ann_page, index = self.selected_annotation
            item = next((a for a in self.doc.annotations(ann_page) if a["index"] == index), None)
            kind = "highlight" if item and (item["subtype"] == "highlight" or item["freehand"]) else "ink" if item else "annotation"
            menu.addSeparator()
            delete_annotation = menu.addAction(f"Delete {kind}")
            delete_annotation.setEnabled(not self.read_only)
            delete_annotation.triggered.connect(self.delete_annotation)

        target_page = current_page(self) if page is None else page
        if self.doc.source.document_id is not None and len(self.doc) and not self.doc.words(target_page):
            menu.addSeparator()
            ocr_action = menu.addAction("Recognize scanned text (OCR)")
            ocr_action.triggered.connect(
                lambda _=False, doc_id=self.doc.source.document_id: self.ocr_requested.emit(doc_id)
            )

        return menu

    def _finish_transform(self):
        drag, self._transform = self._transform, None
        if not self.read_only and self.doc.transform_annotation(drag['page'], drag['index'], drag['rect']):
            self._annotation_changed([drag['page']])
        self.viewport().update()

    def _finish_stroke(self):
        stroke, self._stroke = self._stroke, []
        if self.read_only or len(stroke) < 2:
            return
        free = self._stroke_freehand
        color, width = (self.highlight_color, self.highlight_width) if free else (self.ink_color, self.ink_width)
        self.doc.add_ink(self._stroke_page, [stroke], color, width, free)
        self._annotation_changed([self._stroke_page], reveal=free)

    def event(self, event):
        # A shortcut such as Save or Close must see the stroke under the mouse as part of the document.
        if event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress):
            if event.key() == Qt.Key_Escape and (self._transform or self._stroke):
                self._transform, self._stroke = None, []
                self.viewport().update()
                return True
            if event.key() not in _MODIFIER_KEYS:
                if self._transform:
                    self._finish_transform()
                if self._stroke:
                    self._finish_stroke()
        return super().event(event)

    def _clear_selection(self):
        self.all_selected = False
        self.selection, self.selection_lines = None, []
        self._visible_selection.clear()

    def select_all(self):
        self._clear_selection()
        self.all_selected = True
        self._anchor_word = (0, 0)
        self.viewport().update()
        self.selection_changed.emit()

    def _paint_selection(self, visible):
        if not self.all_selected:
            return self.selection_lines
        for page in self._visible_selection.keys() - set(visible):
            del self._visible_selection[page]
        for page in visible:
            if page not in self._visible_selection:
                self._visible_selection[page] = self.doc.page_selection(page, transient=True)
        return (line for page in visible for line in self._visible_selection[page])

    def all_text_lines(self):
        for page in range(len(self.doc)):
            if page in self._visible_selection:
                yield from self._visible_selection[page]
            else:
                yield from self.doc.page_selection(page, transient=True)

    def selected_lines(self):
        return self.all_text_lines() if self.all_selected else self.selection_lines

    def selected_text(self):
        return self.doc.flowing_text(self.selected_lines(), complete=self.all_selected)

    def copy(self):
        if text := self.selected_text():
            QGuiApplication.clipboard().setText(text)

    def copy_with_source(self):
        lines = list(self.selected_lines())
        if lines:
            first, last = lines[0][0] + 1, lines[-1][0] + 1
            pages = f"PDF p. {first}" if first == last else f"PDF pp. {first}–{last}"
            try:
                source = self.doc.source.citation(pages)
            except (OSError, KeyError, sqlite3.Error) as error:
                self.message.emit(f"Could not copy the source: {error}")
                return
            text = self.doc.flowing_text(lines, complete=self.all_selected)
            QGuiApplication.clipboard().setText(text + "\n\n" + source)

    def highlight_selection(self):
        if self.read_only:
            return
        pages = {}
        for page, rect, _ in self.selected_lines():
            pages.setdefault(page, []).append(rect)
        if not pages:
            return
        self.doc.add_highlights(pages, self.highlight_color)
        self._clear_selection()
        self._anchor_word = None
        self._annotation_changed(list(pages), reveal=True)

    def set_tool(self, tool):
        self.tool = tool if tool in ('select', 'pan', 'highlight', 'ink', 'comment') else 'select'
        self.select_annotation(None)
        self.select_comment(None)
        self._update_cursor()

    def select_annotation(self, selection):
        self.selected_annotation = selection
        if selection and self.selected_comment is not None:
            self.select_comment(None)
        self.annotation_selection_changed.emit()
        self.viewport().update()

    def _annotation_changed(self, pages, reveal=False):
        """A new highlight appears at once, even if highlights were hidden: then every page redraws."""
        shown = reveal and not self.highlights_visible
        self.highlights_visible = self.highlights_visible or reveal
        self.refresh_render(None if shown else pages)
        self.viewport().update()
        self.annotation_selection_changed.emit()
        self.edited.emit()

    def set_annotation_color(self, color):
        if self.selected_comment is not None and self.notes_model:
            note = {**self.selected_comment, "color": QColor.fromRgbF(*color).name()}
            if self.notes_model.update(self.selected_comment, note["color"]):
                self.select_comment(note)
            return
        if self.read_only:
            return
        if self.selected_annotation:
            page, index = self.selected_annotation
            if self.doc.update_annotation(page, index, color=color):
                self._annotation_changed([page])
        elif self.drawing:
            self.ink_color = color
        else:
            self.highlight_color = color

    def set_annotation_width(self, width):
        if self.read_only:
            return
        if self.selected_annotation:
            page, index = self.selected_annotation
            if self.doc.update_annotation(page, index, width=width):
                self._annotation_changed([page])
        elif self.highlighting:
            self.highlight_width = width
        else:
            self.ink_width = width

    def delete_annotation(self):
        if self.selected_comment is not None and self.notes_model:
            if self.notes_model.update(self.selected_comment):
                self.select_comment(None)
            return
        if self.selected_annotation and not self.read_only:
            page, index = self.selected_annotation
            self.doc.delete_annotation(page, index)
            self.select_annotation(None)
            self._annotation_changed([page])

    def undo(self):
        if self.notes_model and self.notes_model.deleted is not None:
            self.notes_model.undo_delete()
            return
        if not self.read_only and (pages := self.doc.undo()):
            self.select_annotation(None)
            self._annotation_changed(pages)

    def redo(self):
        if not self.read_only and (pages := self.doc.redo()):
            self.select_annotation(None)
            self._annotation_changed(pages)

    # ---- sidecar comments ------------------------------------------------------------
    def set_comment_model(self, model):
        if self.notes_model:
            self.notes_model.changed.disconnect(self._comments_changed)
        self.notes_model = model
        model.changed.connect(self._comments_changed)
        self._comments_changed()

    def _comments_changed(self):
        from .comments import note_rects
        self._comment_bands = {}
        for note in self.notes_model.notes:
            if isinstance(note, dict):
                for page, rect in note_rects(note, self.doc.pdf):
                    self._comment_bands.setdefault(page, []).append((note, rect))
        self._comment_paths = {}
        for page, bands in self._comment_bands.items():
            path = QPainterPath()
            for rect in dict.fromkeys(rect for _, rect in bands):
                path.addRect(*rect[:2], rect.width, rect.height)
            self._comment_paths[page] = path
        if self.selected_comment is not None and self.selected_comment not in self.notes_model.notes:
            self.select_comment(None)
        self.viewport().update()
        self.annotation_selection_changed.emit()

    def comment_at(self, page, x, y):
        best, area = None, float("inf")
        for note, rect in self._comment_bands.get(page, ()):
            size = rect.width * rect.height
            if size <= area and rect.contains(x, y):
                best, area = note, size
        return best

    def focus_comment(self, note, scroll=True):
        from .comments import note_color, note_rects
        self._comment_focus = note_rects(note, self.doc.pdf) if note else []
        self._comment_focus_pen.setColor(QColor(note_color(note)) if note else QColor("#aa700f"))
        if scroll and note:
            if self._comment_focus:
                page, rect = self._comment_focus[0]
                self.goto(page, max(0, rect.y0 - 40 / self.zoom))
                x, _ = self.pages.to_content(page, rect.x0, rect.y0)
                self.horizontalScrollBar().setValue(max(0, int(x - 40)))
            elif type(note.get("page")) is int and 1 <= note["page"] <= len(self.doc):
                self.goto(note["page"] - 1)
        self.viewport().update()

    def select_comment(self, note, scroll=False):
        self.selected_comment = note
        if note is not None:
            self.selected_annotation = None
        self.focus_comment(note, scroll)
        self.annotation_selection_changed.emit()
        self.comment_selection_changed.emit(note)

    def _show_saving(self):
        self.edited.emit()  # let "Saving…" paint before the possibly slow write blocks the loop
        QGuiApplication.processEvents(QEventLoop.ExcludeUserInputEvents)

    def finish_interaction(self):
        if self._pan:
            self._pan = None
            self._update_cursor()
        if self._transform:
            self._finish_transform()
        if self._stroke:
            self._finish_stroke()

    def save(self):
        """Explicit save of this view's document. False keeps the unsaved state for a retry."""
        self.finish_interaction()
        saved = self.doc.save(on_saving=self._show_saving)
        if saved and id(self.doc.pdf.data) != self._rendered_data_id:
            self.refresh_render()
        self.edited.emit()
        return saved

    # ---- search -----------------------------------------------------------------------
    def _show_hit(self, remember=False):
        page, rect = self.hits[self.hit]
        band = self._band(page, rect)
        if band.top() < 0 or band.bottom() > self.viewport().height():
            self.goto(page, max(0, rect.y0 - 120 / self.zoom), remember=remember)
        self.viewport().update()

    def find(self, text, direction=1):
        if self.search_pending:
            self.client.cancel_search(self.doc_id)
        self.hits, self.hit = [], -1
        # Only a new query remembers where the user was reading; re-running the same one
        # after a reload or OCR must not, and neither may stepping between hits.
        self._remember_hit = bool(text) and text != self._query
        self._query, self._direction = text, direction
        self.search_pending = bool(text)
        self.viewport().update()
        self._search_status()
        if text:
            self.client.search(self.doc_id, text, current_page(self), direction, self._matches)

    def _matches(self, hits, done, error):
        self.search_pending = not done
        if hits:
            # Pages arrive in search order. Keep navigation in document order even after wrapping.
            index = bisect_left(self.hits, hits[0][0], key=itemgetter(0))
            self.hits[index:index] = hits
            if self.hit < 0:
                self.hit = index if self._direction > 0 else index + len(hits) - 1
                self._show_hit(remember=self._remember_hit)
                self._remember_hit = False
            elif index <= self.hit:
                self.hit += len(hits)
            self.viewport().update()
        self._search_status(error)

    def _search_status(self, error=""):
        status = ""
        if error:
            status = f"Search failed: {error}"
        elif self.hits:
            status = f"{self.hit + 1} / {len(self.hits)}" + (" (searching…)" if self.search_pending else "")
        elif self.search_pending:
            status = "Searching…"
        elif self._query:
            status = "No matches"
        self.search_updated.emit(status)

    def step_hit(self, direction):
        if self.hits:
            self.hit = (self.hit + direction) % len(self.hits)
            self._show_hit()
            self._search_status()
