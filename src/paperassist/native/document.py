"""One PDF seen from the UI process: text, links, search, highlights and saving.

Pixels come from the render process; this object does the cheap structural work and
is the only writer of the file, on explicit save. It works on the plain data of
engine.py: coordinates are what the user sees, in PDF points.
"""
from enum import Enum
from itertools import groupby
from operator import itemgetter
import re
import time
import unicodedata

from .engine import Rect, _PDF_LOCK

_LINE_NUMBER = re.compile(r"^[0-9]{1,5}$")

# Copied text must tell the breaks that are only typesetting from the real ones. These thresholds were
# measured on real papers; h is the height of a line, the smaller one when two are compared.
_PROSE_WORD = re.compile(r"[^\W\d_]{3,}")
PROSE_WORDS = 3          # fewer words of three letters: an equation, a table row, a label
TALLER = 2               # a line more than this many times taller than the other is not its continuation
PITCH = (0.5, 2.1)       # h between the centres of consecutive lines of one block
SHIFT = 6                # h between the left edges of one block, at most
INDENT = (0.6, 4)        # h of the first line of a new paragraph
SLACK = 1                # h a line may stop short of the column beyond where the next word would end
WORD_SPACE = 0.2         # h of a visible gap between two pieces of one printed row
COLUMN_NEIGHBOURS = 8    # rows above and below that show how wide the column is
SEARCH_PAGES = 40        # pages read to learn whether a hyphenated word is also printed unbroken
SEARCH_SECONDS = 0.15    # some pages are drawings that take seconds to read, and Copy must feel immediate
_HYPHENS = ("-", "\u2010")
_DASHES = (*_HYPHENS, "\u2013")
_BULLETS = ("\u2022", "\u2023", "\u25e6", "\u25aa")


class SaveState(Enum):
    SAVED = "Saved"
    UNSAVED = "Unsaved changes"
    SAVING = "Saving…"
    FAILED = "Save failed"


def same(a, b):
    """Equal annotation state; rewriting a PDF only keeps about seven digits of every number."""
    if isinstance(a, (list, tuple)):
        return isinstance(b, (list, tuple)) and len(a) == len(b) and all(map(same, a, b))
    return abs(a - b) < 1e-3 if isinstance(a, float) else a == b


def _chain_margin_candidates(ordered, step):
    seqs = []
    for item in ordered:
        _, val, _, y0, _, _ = item
        if step > 1 and val % step != 0:
            continue
        max_jump = 20 * step
        for seq in reversed(seqs):
            _, prev_val, _, prev_y0, _, _ = seq[-1]
            if val <= prev_val or y0 <= prev_y0 + 1:
                continue
            if val - prev_val <= max_jump:
                seq.append(item)
                break
        else:
            seqs.append([item])
    if not seqs:
        return []
    best = max(seqs, key=len)
    if len(best) < (3 if step == 10 else 4):
        return []
    pairs = list(zip(best, best[1:]))
    exact = sum(1 for a, b in pairs if b[1] - a[1] == step)
    if step == 10 and len(best) == 3:
        return best if exact == len(pairs) else []
    return best if exact * 2 >= len(pairs) else []


def _contiguous_span(words, from_left, gap=18.0):
    if from_left:
        intervals = sorted((w[0], w[2]) for w in words)
        start, end = intervals[0]
        for x0, x1 in intervals[1:]:
            if x0 > end + gap:
                break
            end = max(end, x1)
        return end - start
    intervals = sorted(((w[0], w[2]) for w in words), key=lambda pair: pair[1], reverse=True)
    start, end = intervals[0]
    for x0, x1 in intervals[1:]:
        if x1 < start - gap:
            break
        start = min(start, x0)
    return end - start


def _line_edges(prose):
    """Per-line (min_x0, max_x1) of prose words grouped by PDFium line index."""
    edges = {}
    for w in prose:
        line = w[5]
        if line in edges:
            x0, x1 = edges[line]
            edges[line] = (min(x0, w[0]), max(x1, w[2]))
        else:
            edges[line] = (w[0], w[2])
    return list(edges.values())


def _margin_or_gutter(band_x0, band_x1, prose, cluster_y0, cluster_y1, page_width):
    """True when a vertical digit band sits in an outer margin or a two-column gutter."""
    local = [w for w in prose if w[3] >= cluster_y0 - 2 and w[1] <= cluster_y1 + 2]
    if not local:
        return False
    crossing = sum(1 for w in local if w[0] < band_x1 + 1 and w[2] > band_x0 - 1)
    if crossing > max(1, len(local) // 40):
        return False
    left = [w for w in local if w[2] <= band_x0 + 1]
    right = [w for w in local if w[0] >= band_x1 - 1]
    edges = _line_edges(prose)
    if not left:
        starts = sorted(x0 for x0, _ in edges)
        return band_x1 < starts[int(len(starts) * 0.04)] - 1
    if not right:
        ends = sorted(x1 for _, x1 in edges)
        return band_x0 > ends[min(len(ends) - 1, int(len(ends) * 0.96))] + 1
    return (len(left) >= 4 and len(right) >= 4
            and _contiguous_span(left, False) > page_width * 0.15
            and _contiguous_span(right, True) > page_width * 0.15)


def detect_margin_line_numbers(words, page_width):
    """Word indices of margin or inter-column gutter line numbers on a single page."""
    prose = [w for w in words if any(ch.isalpha() for ch in w[4])]
    if len(prose) < 4:
        return set()
    candidates = []
    for index, w in enumerate(words):
        text = w[4].strip()
        if not _LINE_NUMBER.match(text):
            continue
        val = int(text)
        if val < 1:
            continue
        x0, y0, x1, y1 = w[:4]
        line_prose = [p for p in prose if min(p[3], y1) > max(p[1], y0)]
        if not line_prose or any(p[0] < x1 + 1 and p[2] > x0 - 1 for p in line_prose):
            continue
        candidates.append((index, val, x0, y0, x1, y1))
    if len(candidates) < 3:
        return set()

    # Cluster by x-alignment (right edge or left edge within 10 pt) so outer margins and gutters are independent.
    clusters = []
    for item in sorted(candidates, key=lambda c: (c[4], c[2])):
        for cluster in clusters:
            anchor = cluster[0]
            if abs(item[4] - anchor[4]) <= 10 or abs(item[2] - anchor[2]) <= 10:
                cluster.append(item)
                break
        else:
            clusters.append([item])

    ignored = set()
    for cluster in clusters:
        if len(cluster) < 3:
            continue
        band_x0 = min(c[2] for c in cluster)
        band_x1 = max(c[4] for c in cluster)
        cluster_y0 = min(c[3] for c in cluster)
        cluster_y1 = max(c[5] for c in cluster)
        if not _margin_or_gutter(band_x0, band_x1, prose, cluster_y0, cluster_y1, page_width):
            continue
        ordered = sorted(cluster, key=lambda c: (c[3], c[0]))
        chain = max((_chain_margin_candidates(ordered, step) for step in (10, 5, 1)), key=len)
        if chain:
            ignored.update(c[0] for c in chain)
    return ignored


def _same_row(a, b):
    """What joins b to a when PDFium split one printed row (often at a superscript); None for another row."""
    h = min(a.height, b.height)
    if min(a.y1, b.y1) - max(a.y0, b.y0) <= h / 2 or not -h < b.x0 - a.x1 < h:
        return None
    return " " if b.x0 - a.x1 > WORD_SPACE * h else ""


def printed_rows(lines):
    """The (rect, text) printed rows of one page's lines, and (row index, joint) for every line."""
    rows, places = [], []
    for _, rect, text in lines:
        joint = _same_row(rows[-1][0], rect) if rows else None
        if joint is None:
            rows.append((rect, text))
        else:
            rows[-1] = (rows[-1][0].union(rect), rows[-1][1] + joint + text)
        places.append((len(rows) - 1, joint))
    return rows, places


def _is_prose(text):
    return len(_PROSE_WORD.findall(text)) >= PROSE_WORDS


def _ends_sentence(text):
    return text.rstrip("\u201d\u2019\")]").endswith((".", ":", "?", "!"))


def _ends_mid_word(left, right):
    """Whether left stops at the hyphen of a word that right goes on with."""
    return left.endswith(_HYPHENS) and left[-2:-1].isalpha() and right[:1].islower()


def _compounds(text):
    """The adjacent pairs of the hyphenated words in a text: "state-of-the" gives state-of and of-the."""
    text = unicodedata.normalize("NFKC", text).lower().replace("\u2010", "-")
    for compound in re.findall(r"[^\W\d_]+(?:-[^\W\d_]+)+", text):
        parts = compound.split("-")
        yield from map("-".join, zip(parts, parts[1:]))


def _runs_on(above, below):
    """A sentence that visibly goes on: the only evidence there is across columns and pages."""
    (a, left), (b, right) = above, below
    return (max(a.height, b.height) <= TALLER * min(a.height, b.height) and _is_prose(left) and _is_prose(right)
            and right[:1].islower() and not _ends_sentence(left))


def _column_edge(rows, index):
    """Right edge of the column around a row: the widest of its neighbours that start about where it does."""
    left, top, edge, bottom = rows[index][0]
    h = bottom - top
    above = rows[max(0, index - COLUMN_NEIGHBOURS):index][::-1]
    for step, neighbours in ((-1, above), (1, rows[index + 1:index + 1 + COLUMN_NEIGHBOURS])):
        previous_top, previous_bottom = top, bottom
        for (x0, y0, x1, y1), _ in neighbours:
            gap = y0 - previous_bottom if step > 0 else previous_top - y1
            if not (-3 * h <= x0 - left <= 3 * h and -h < gap < 1.5 * h):
                break
            if x1 > edge:
                edge = x1
            previous_top, previous_bottom = y0, y1
    return edge


def is_wrapped(rows, index):
    """Whether the break after rows[index], among the printed rows of a page, is only typesetting."""
    (a, left), (b, right) = rows[index], rows[index + 1]
    h, tallest = sorted((a.height, b.height))
    if tallest > TALLER * h or not (_is_prose(left) or _is_prose(right)) or right.startswith(_BULLETS):
        return False
    pitch = (b.y0 + b.y1 - a.y0 - a.y1) / 2
    if not PITCH[0] * h < pitch < PITCH[1] * h or abs(b.x0 - a.x0) >= SHIFT * h:
        return b.y1 < a.y0 and _runs_on(rows[index], rows[index + 1])  # on to the top of the next column
    if _ends_mid_word(left, right):
        return True  # no line stops on purpose, and no paragraph starts, in the middle of a word
    if INDENT[0] * h <= b.x0 - a.x0 <= INDENT[1] * h and _ends_sentence(left):
        return False  # a new paragraph; in mid-sentence it is a hanging indent, as in reference lists
    next_word = b.width * len(right.split(" ", 1)[0]) / max(1, len(right))
    # Were there room for the next word, the line would have ended on purpose.
    return a.x1 + next_word + 0.25 * h >= _column_edge(rows, index) - SLACK * h


def _separator(before, after):
    """What stands between two selected lines, each placed as (page, line index, rows, places).

    None means a typesetting break, where the caller still has to deal with a hyphen.
    """
    if before is None or after is None:
        return "\n"
    page, line, rows, places = before
    next_page, next_line, next_rows, next_places = after
    if page == next_page and line == next_line:
        return " "  # a selection may band in two what is one line of the whole page
    if page == next_page and next_line == line + 1:
        row, joint = next_places[next_line]
        if joint is not None:
            return joint
        return None if is_wrapped(rows, row - 1) else "\n"
    if next_page == page + 1 and line == len(places) - 1 and next_line == 0:
        return None if _runs_on(rows[-1], next_rows[0]) else "\n"
    return "\n"


def _part_of(rect, text, line):
    _, whole, words = line
    return (rect.x0 >= whole.x0 - .01 and rect.y0 >= whole.y0 - .01 and rect.x1 <= whole.x1 + .01
            and rect.y1 <= whole.y1 + .01 and text in words)


class PdfDocument:
    def __init__(self, source):
        self.source = source
        self._pdf = source.open()
        self.sizes = self._pdf.sizes
        self.state, self.error = SaveState.SAVED, ""
        self._words, self._links, self._line_numbers = {}, {}, {}
        self._undo, self._redo = [], []
        self._saved = {}  # page -> annotation state at the last save, for every page edited since
        self._annotations = {}
        self._width_coalesce = None

    @property
    def pdf(self):
        if self._pdf is None:
            self._pdf = self.source.open()
        return self._pdf

    @pdf.setter
    def pdf(self, value):
        self._pdf = value

    def hibernate(self):
        """Release the UI-side PDF handle and text caches while an unmodified tab is hidden."""
        if not self.modified and not self._undo and not self._redo and self._pdf is not None:
            self._pdf.close()
            self._pdf = None
            self._words.clear()
            self._links.clear()
            self._line_numbers.clear()
            self._annotations.clear()
            self._width_coalesce = None

    def __len__(self):
        return len(self.sizes)

    @property
    def modified(self):
        return self.state is not SaveState.SAVED

    def words(self, page):
        """(x0, y0, x1, y1, text, block) in the engine's reading order."""
        if page not in self._words:
            self._words[page] = self.pdf.words(page)
        return self._words[page]

    def invalidate_text_cache(self, pages=None):
        """Clear cached word and margin-line-number lookups after OCR sidecars are written."""
        if pages is None:
            self._words.clear()
            self._line_numbers.clear()
        else:
            for page in pages:
                self._words.pop(page, None)
                self._line_numbers.pop(page, None)

    def links(self, page):
        if page not in self._links:
            self._links[page] = self.pdf.links(page)
        return self._links[page]

    def link_at(self, page, x, y):
        return next((link for link in self.links(page) if link.rect.contains(x, y)), None)

    def try_link_at(self, page, x, y):
        """Non-blocking hover lookup: skip populating uncached links if another thread holds PDFium."""
        if page not in self._links:
            if not _PDF_LOCK.acquire(blocking=False):
                return None
            try:
                self._links[page] = self.pdf.links(page)
            finally:
                _PDF_LOCK.release()
        return next((link for link in self._links[page] if link.rect.contains(x, y)), None)

    def _line_number_indices(self, page):
        if page not in self._line_numbers:
            self._line_numbers[page] = detect_margin_line_numbers(self.words(page), self.sizes[page][0])
        return self._line_numbers[page]

    def word_at(self, page, x, y):
        """Index of the word under the point, or the nearest one (lines weigh more than columns)."""
        def distance(w):
            return max(w[0] - x, 0, x - w[2]) ** 2 + 4 * max(w[1] - y, 0, y - w[3]) ** 2
        words = self.words(page)
        ignored = self._line_number_indices(page)
        indices = [i for i in range(len(words)) if i not in ignored] or range(len(words))
        return min(indices, key=lambda i: distance(words[i]), default=None)

    def word_near(self, page, x, y, max_dist_sq=64.0):
        """Closest word index within max_dist_sq (weighted points^2), or None in blank margins."""
        def distance(w):
            return max(w[0] - x, 0, x - w[2]) ** 2 + 4 * max(w[1] - y, 0, y - w[3]) ** 2
        words = self.words(page)
        ignored = self._line_number_indices(page)
        indices = [i for i in range(len(words)) if i not in ignored] or range(len(words))
        best = min(indices, key=lambda i: distance(words[i]), default=None)
        return best if best is not None and distance(words[best]) <= max_dist_sq else None

    @staticmethod
    def _same_visual_band(band, rect):
        across_y = min(band.y1, rect.y1) - max(band.y0, rect.y0)
        across_x = min(band.x1, rect.x1) - max(band.x0, rect.x0)
        # A gap wider than two line heights is a column gutter, not a word space.
        gap_x = max(rect.x0 - band.x1, band.x0 - rect.x1)
        gap_y = max(rect.y0 - band.y1, band.y0 - rect.y1)
        horizontal = across_y > 0.5 * min(band.height, rect.height) and -2 <= gap_x <= 2 * max(band.height, rect.height)
        vertical = across_x > 0.5 * min(band.width, rect.width) and -2 <= gap_y <= 2 * max(band.width, rect.width)
        return horizontal or vertical

    def line_word_range(self, page, word_index) -> tuple[int, int]:
        """(first_idx, last_idx) of the visual line band containing word_index."""
        words = self.words(page)
        ignored = self._line_number_indices(page)
        bands = []
        for idx, w in enumerate(words):
            if idx in ignored:
                continue
            rect = Rect(*w[:4])
            if bands and bands[-1][0] == w[5] and self._same_visual_band(bands[-1][1], rect):
                key, band, first_idx, _ = bands[-1]
                bands[-1] = (key, band.union(rect), first_idx, idx)
            else:
                bands.append((w[5], rect, idx, idx))
        for _, _, first_idx, last_idx in bands:
            if first_idx <= word_index <= last_idx:
                return (first_idx, last_idx)
        return (word_index, word_index)

    def selection_lines(self, start, end):
        """[(page, rect, text)], one band per visual line, between two (page, word index) ends.

        A PDF may split a justified line into several 'lines', so words join the current
        band by geometry: same block, mostly overlapping vertically, further to the right.
        """
        start, end = sorted([start, end])
        lines = []
        for page in range(start[0], end[0] + 1):
            first = start[1] if page == start[0] else 0
            last = end[1] if page == end[0] else None
            lines.extend(self.page_selection(page, first, last))
        return lines

    def page_selection(self, page, first=0, last=None, *, transient=False):
        # Whole-document operations can consume a page without retaining its word geometry.
        if transient and page not in self._words:
            words = self.pdf.words(page)
            ignored = detect_margin_line_numbers(words, self.sizes[page][0])
        else:
            words = self.words(page)
            ignored = self._line_number_indices(page)
        if last is None:
            last = len(words) - 1
        bands = []
        for idx in range(first, last + 1):
            if idx in ignored:
                continue
            w = words[idx]
            rect = Rect(*w[:4])
            if bands and bands[-1][0] == w[5]:
                key, band, texts = bands[-1]
                if self._same_visual_band(band, rect):
                    bands[-1] = (key, band.union(rect), texts + [w[4]])
                    continue
            bands.append((w[5], rect, [w[4]]))
        return [(page, rect, " ".join(texts)) for _, rect, texts in bands]

    def flowing_text(self, lines, *, complete=False):
        """Selected lines as running text: typesetting breaks become spaces and hyphenation is undone.

        Whether a break is real is decided on the whole lines of the page, because a selection usually
        starts and ends inside one. complete=True says that these already are all the lines of their pages.
        """
        pieces, broken, wholes, before = [], {}, {}, None  # broken: piece index -> hyphenated word
        for page, selected in groupby(lines, key=itemgetter(0)):
            selected = list(selected)
            whole = wholes[page] = selected if complete else self.page_selection(page)
            rows, places = printed_rows(whole)
            line = 0
            for position, (_, rect, text) in enumerate(selected):
                found = position if complete else next(
                    (i for i in range(line, len(whole)) if _part_of(rect, text, whole[i])), None)
                line = line if found is None else found
                place = None if found is None else (page, found, rows, places)
                if pieces:
                    separator = _separator(before, place)
                    if separator is None:
                        left = pieces[-1]
                        attached = left.endswith(_DASHES) and left[-2:-1].strip()
                        separator = "" if attached else " "
                        # "particle-/in-cell": a hyphen further on in the word shows that it is a compound.
                        if _ends_mid_word(left, text) and not re.match(r"[^\W\d_]+[-\u2010][^\W\d_]", text):
                            broken[len(pieces) - 1] = "-".join((re.search(r"[^\W\d_]+$", left[:-1])[0],
                                                                re.match(r"[^\W\d_]+", text)[0])).lower()
                    pieces.append(separator)
                pieces.append(text)
                before = place
        if broken:
            printed = self._printed_compounds(set(broken.values()), wholes)
            for index, word in broken.items():
                if word not in printed:
                    pieces[index] = pieces[index][:-1]
        return "".join(pieces)

    def _printed_compounds(self, words, wholes):
        """Which of these "two-parts" words the paper prints unbroken: in the pages at hand, or nearby."""
        found = words.intersection(_compounds(" ".join(text for lines in wholes.values() for _, _, text in lines)))
        first, last = min(wholes), max(wholes)
        others = sorted((page for page in range(len(self)) if page not in wholes),
                        key=lambda page: max(first - page, page - last))
        deadline = time.monotonic() + SEARCH_SECONDS
        for page in others[:SEARCH_PAGES]:
            if found == words or time.monotonic() > deadline:
                break
            found |= words.intersection(_compounds(self.pdf.raw_text(page)))
        return found

    def search(self, text):
        return self.pdf.search(text)

    def annotations(self, page):
        if page not in self._annotations:
            self._annotations[page] = self.pdf.annotations(page)
        return self._annotations[page]

    def annotation_at(self, page, x, y, tolerance=4, highlights=True):
        def near(a, b):
            dx, dy = b[0] - a[0], b[1] - a[1]
            fraction = max(0, min(1, ((x - a[0]) * dx + (y - a[1]) * dy) / (dx * dx + dy * dy or 1)))
            return (x - a[0] - fraction * dx) ** 2 + (y - a[1] - fraction * dy) ** 2
        for item in reversed(self.annotations(page)):
            if not highlights and (item['subtype'] == 'highlight' or item['freehand']):
                continue  # hidden highlights must not be clickable
            if item['subtype'] == 'highlight':
                if any(rect.contains(x, y) for rect in item['quads'] or [item['rect']]):
                    return item
            elif any(near(a, b) <= (item['width'] / 2 + tolerance) ** 2
                     for stroke in item['strokes'] for a, b in zip(stroke, stroke[1:])):
                return item
        return None

    def _state(self, page):
        return [(a['subtype'], a['quads'], a['strokes'], a['color'], a['opacity'], a['width'], a['freehand'])
                for a in self.annotations(page)]

    def _remember_saved(self, pages):
        # A page that was not edited since the last save still shows its saved annotations.
        unseen = [page for page in pages if page not in self._saved]
        missing = [page for page in unseen if page not in self._annotations]
        if missing:
            self._annotations.update(self.pdf.annotations_for_pages(missing))
        for page in unseen:
            self._saved[page] = self._state(page)

    def _change(self, pages, apply):
        self._width_coalesce = None
        self._remember_saved(pages)
        before = len(self.pdf.data)
        apply()
        # Only offsets are retained: every previous revision is already a prefix of these bytes.
        self._undo.append((before, len(self.pdf.data), pages))
        self._redo.clear()
        self._changed(pages)

    def _changed(self, pages):
        # Like the web reader's serialized hash: changing something back is not a change.
        self._annotations.clear()
        if len(pages) > 1:
            self._annotations.update(self.pdf.annotations_for_pages(self._saved))
        clean = all(same(self._state(page), saved) for page, saved in self._saved.items())
        self.state = SaveState.SAVED if clean else SaveState.UNSAVED
        self.error = ''

    def add_highlight(self, page, rects, color=None):
        options = {} if color is None else {'color': color}
        self._change([page], lambda: self.pdf.add_highlight(page, rects, **options))

    def add_highlights(self, pages, color):
        if pages:
            self._change(list(pages), lambda: self.pdf.add_highlights(pages, color))

    def add_ink(self, page, strokes, color=(0, 0, 0), width=2, freehand=False):
        self._change([page], lambda: self.pdf.add_ink(page, strokes, color, width, freehand))

    def update_annotation(self, page, index, color=None, width=None):
        item = next(item for item in self.annotations(page) if item['index'] == index)
        if (color is None or all(abs(a - b) < 1e-6 for a, b in zip(color, item['color']))) and (width is None or width == item['width']):
            return False
        if width is not None and item['subtype'] != 'ink':
            return False
        if color is None and width is not None and self._undo and not self._redo and self._width_coalesce is not None:
            prev_page, prev_index, orig_width, prev_ts = self._width_coalesce
            if (prev_page, prev_index) == (page, index) and (time.monotonic() - prev_ts) <= 0.8:
                # Re-apply from the pre-burst prefix so rapid thickness ticks stay one undo step and one trailer.
                before = self._undo[-1][0]
                if width == orig_width:
                    self.pdf._replace(self.pdf.data[:before])
                    self._undo.pop()
                    self._changed([page])
                    self._width_coalesce = None
                    return True
                from . import annotations
                self.pdf._replace(annotations.apply(self.pdf.data[:before], 'update', page, index=index, width=width))
                self._undo[-1] = (before, len(self.pdf.data), [page])
                self._changed([page])
                self._width_coalesce = (page, index, orig_width, time.monotonic())
                return True
        orig_width = item['width']
        self._change([page], lambda: self.pdf.update_annotation(page, index, color, width))
        if color is None and width is not None:
            self._width_coalesce = (page, index, orig_width, time.monotonic())
        return True

    def transform_annotation(self, page, index, rect):
        item = next(item for item in self.annotations(page) if item['index'] == index)
        if (item['subtype'] != 'ink' or item['rect'].width <= 0 or item['rect'].height <= 0
                or rect.width <= 0 or rect.height <= 0 or same(item['rect'], rect)):
            return False
        self._change([page], lambda: self.pdf.transform_annotation(page, index, rect))
        return True

    def delete_annotation(self, page, index):
        self._change([page], lambda: self.pdf.delete_annotation(page, index))

    def undo(self):
        return self._step(self._undo, self._redo, 0)

    def redo(self):
        return self._step(self._redo, self._undo, 1)

    def _step(self, source, target, revision):
        if not source:
            return []
        self._width_coalesce = None
        entry = source[-1]
        self._remember_saved(entry[2])
        self.pdf.restore_annotations(self.pdf.data[:entry[revision]], entry[2])
        source.pop()
        target.append(entry)
        self._changed(entry[2])
        return entry[2]

    def save(self, on_saving=lambda: None):
        """Explicit save only. A failure keeps the edits and the unsaved state for a retry."""
        self.state = SaveState.SAVING
        on_saving()
        try:
            self.source.save(self.pdf)
        except Exception as error:  # the disk, permissions or the PDF engine: all are shown to the user
            self.state, self.error = SaveState.FAILED, str(error) or type(error).__name__
            return False
        self._saved.clear()
        self._width_coalesce = None
        self.state, self.error = SaveState.SAVED, ""
        return True

    def reload(self, keep_history=False):
        """Read the saved file again."""
        previous = self._pdf.data if self._pdf is not None else None
        replacement = self.source.open()
        if self._pdf is not None:
            self._pdf.close()
        self._pdf = replacement
        self._annotations.clear()
        if not keep_history or self._pdf.data != previous:
            self._undo.clear()
            self._redo.clear()
            self._saved.clear()
        self._words.clear()
        self._links.clear()
        self._line_numbers.clear()
        self._width_coalesce = None

    def close(self):
        if self._pdf is not None:
            self._pdf.close()
            self._pdf = None
