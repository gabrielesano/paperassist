"""Internal PDF link crosschecking, destination anchor mapping, and printed DOI link recovery."""

import ctypes
import math
import re
import statistics
from bisect import bisect_right
from urllib.parse import unquote

from paperassist._ref_entries import ENTRY, SPACE_ENTRY, _BACKREF_END
from paperassist._ref_pdfium import _extract_pdfium_page_segments, _is_pdfium, pdf_locked, raw
from paperassist.citation import first_surname, normalize_doi, squash

STRUCTURAL_DESTINATION = re.compile(
    r'^(?:page|section|subsection|subsubsection|chapter|appendix|part|figure|table|equation|footnote|Hfootnote)\.')
_STARRED_HEADING = re.compile(r'^(?:section|subsection|subsubsection|chapter|part)\*\.')
_IOP_REF_DEST = re.compile(r'^(apj[ls]?\d+r)(\d+)$', re.I)


def _crosscheck_links_with_pdf(data, heading, refs, *, pdf_cls=None):
    linked = [ref for ref in refs if ref.get('destinations') and ref.get('citation_count') is not None]
    if not linked or heading is None:
        return
    from paperassist.citations import CitationIndex, citation_parts, overlaps, pdf_rect

    index = CitationIndex(data)
    try:
        index.prepare_bibliography(refs, heading[0] + 1)
        for ref in linked:
            # Rebuild link events from the PDF, rather than treating saved geometry as new text.
            ref.pop('occurrence_geometry', None)
            occurrences = index.pdf_occurrences(ref)
            ref.update(occurrences=occurrences, citation_count=len(occurrences), occurrence_geometry='pdf')
        numeric_by_label = {
            int(ref['label']): ref
            for ref in refs
            if str(ref.get('label', '')).isdigit() and ref.get('citation_count') is not None
        }
        if numeric_by_label:
            for page, n1, n2, band, span_text in index.linked_ranges(refs):
                pdf_box = list(pdf_rect(index._pdf.frame(page - 1), band))
                for mid in range(n1 + 1, n2):
                    ref = numeric_by_label.get(mid)
                    if ref is None:
                        continue
                    if ref.get('occurrence_geometry') != 'pdf':
                        ref.pop('occurrence_geometry', None)
                        occurrences = index.pdf_occurrences(ref)
                        ref.update(occurrences=occurrences, citation_count=len(occurrences), occurrence_geometry='pdf')
                    if any(
                        part_page == page and any(overlaps(rect, pdf_box) for rect in part_rects)
                        for occ in ref['occurrences']
                        for part_page, part_rects in citation_parts(occ)
                    ):
                        continue
                    ref['occurrences'].append({
                        'page': page,
                        'marker': span_text,
                        'context': span_text,
                        'rects': [pdf_box],
                        'source': 'link',
                    })
                    ref['occurrences'].sort(
                        key=lambda occ: (
                            (occ['page'], (r := index._pdf.frame(occ['page'] - 1).rect(*occ['rects'][0])).y0, r.x0)
                            if occ.get('rects') else (occ['page'], math.inf, math.inf)
                        )
                    )
                    ref['citation_count'] = len(ref['occurrences'])
    finally:
        index.close()


def _height_only_columns(targets, lines, page_right, shift, entries, top_down):
    """Infer left/right column ownership for sequential height-only IOP anchors on a page."""
    groups = {}
    for name, left, top in targets:
        if left is None and (match := _IOP_REF_DEST.fullmatch(name)):
            groups.setdefault(match[1].lower(), []).append((int(match[2]), name, top))
    mid = (page_right or 600) * 0.5
    hints = {}
    for items in groups.values():
        if len(items) < 2:
            continue
        items.sort()
        jumps = [i for i in range(1, len(items)) if items[i][2] > items[i - 1][2] + 20]
        if len(jumps) == 1:
            cut = jumps[0]
            if (all(items[i][2] <= items[i - 1][2] + 5 for i in range(1, cut))
                    and all(items[i][2] <= items[i - 1][2] + 5 for i in range(cut + 1, len(items)))):
                for _, name, _ in items[:cut]:
                    hints[name] = 'left'
                for _, name, _ in items[cut:]:
                    hints[name] = 'right'
        elif not jumps and all(items[i][2] <= items[i - 1][2] + 5 for i in range(1, len(items))):
            hits = {'left': 0, 'right': 0}
            for _, _, top in items:
                t = top - shift
                for side in ('left', 'right'):
                    side_lines = [ln for ln in lines if (ln[0] < mid if side == 'left' else ln[0] >= mid)]
                    nearby = [(t - b, b) for _, b, y, _ in side_lines if -5 <= t - y <= 14 and t >= b - 1]
                    if not nearby:
                        continue
                    _, baseline = min(nearby)
                    row = sorted(((x, order, text) for order, (x, y0, _, text) in enumerate(side_lines)
                                  if abs(y0 - baseline) < .8), key=lambda span: (round(span[0], 1), span[1]))
                    norm = squash((' ' if top_down else '').join(text for _, _, text in row))
                    if len(norm) >= 12 and any(raw_entry.startswith(norm) for raw_entry, _ in entries):
                        hits[side] += 1
            if hits['left'] >= 3 and hits['right'] == 0:
                for _, name, _ in items:
                    hints[name] = 'left'
            elif hits['right'] >= 3 and hits['left'] == 0:
                for _, name, _ in items:
                    hints[name] = 'right'
    return hints


def _destination_coordinates(destination):
    left, top = destination.left, destination.top
    if destination.typ == '/FitR' and top is not None:
        bottom = destination.bottom
        top = max(float(top), float(bottom)) if bottom is not None else top
    elif destination.typ in ('/FitH', '/FitBH'):
        left = None
    elif destination.typ != '/XYZ':
        return None, None
    return float(left) if left is not None else None, float(top) if top is not None else None


@pdf_locked
def _pdfium_named_destinations(pdf, heading_page):
    destinations = {}
    page_count = len(pdf.sizes)
    for index in range(raw.FPDF_CountNamedDests(pdf._doc)):
        length = ctypes.c_long()
        raw.FPDF_GetNamedDest(pdf._doc, index, None, length)
        if length.value <= 0:
            continue
        name_buf = ctypes.create_string_buffer(length.value)
        dest = raw.FPDF_GetNamedDest(pdf._doc, index, name_buf, length)
        if not dest:
            continue
        name = name_buf.raw.decode('utf-16-le', errors='replace').rstrip('\0')
        if STRUCTURAL_DESTINATION.match(name):
            continue
        page, top = pdf._dest_target(dest)
        if page is None or not (heading_page <= page < page_count):
            continue
        has_x, has_y, has_zoom = (ctypes.c_int() for _ in range(3))
        x, y, zoom = (ctypes.c_float() for _ in range(3))
        raw.FPDFDest_GetLocationInPage(dest, has_x, has_y, has_zoom, x, y, zoom)
        frame = pdf.frame(page)
        left = None
        if has_x.value:
            left = frame.point(x.value, y.value if has_y.value else frame.top)[0]
        else:
            count, params = ctypes.c_ulong(4), (ctypes.c_float * 4)()
            view = raw.FPDFDest_GetView(dest, count, params)
            if view == raw.PDFDEST_VIEW_FITR:
                # The higher edge is the anchor, as in pypdf, even when a producer inverts the rectangle.
                box = frame.rect(params[0], params[1], params[2], params[3])
                left, top = box.x0, box.y0
            elif view in (raw.PDFDEST_VIEW_FITV, raw.PDFDEST_VIEW_FITBV):
                left = frame.point(params[0], frame.top)[0]
        destinations.setdefault(page, []).append((name, left, top))
    return destinations


def map_destinations(reader, pages, refs, _ignored=None, *, prepare_bibliography=None):
    """Match the nearest bibliography row; unrecognized or ambiguous rows stay unmapped."""
    if prepare_bibliography is None:
        from paperassist.references import _prepare_bibliography as prepare_bibliography
    _, heading = prepare_bibliography(pages)
    _map_destinations(reader, heading, refs, _ignored)


def _anchor_shift(pages, entries):
    """Vertical offset shared by every anchor when a producer misplaces all of them.

    Some producers put every anchor a fixed distance above its entry (about 90 pt in Solar Physics,
    62 pt in some ApJ and 147 pt in some A&A papers). Anchors normally sit within a few points of an entry's first line,
    so a shift is used only when that usual offset fails and one other offset fits most anchors.
    """
    def first_line(text):
        numbered = ENTRY.match(text)
        normalized = squash(numbered[3] if numbered else text)
        return len(normalized) >= 20 and any(raw_entry.startswith(normalized) for raw_entry, _ in entries)

    zero_ok = 0
    offsets = []
    for targets, lines, _ in pages:
        tagged = [(x, b, y1, first_line(text)) for x, b, y1, text in lines]
        starts = [(x, y1) for x, _, y1, is_first in tagged if is_first]
        for _, left, top in targets:
            near = [top - y1 for x, y1 in starts if abs(top - y1) < 150 and (left is None or -10 <= x - left <= 120)]
            if near:
                offsets.append(near)
                scoped = [(x, b, y1, is_first) for x, b, y1, is_first in tagged
                          if left is None or -10 <= x - left <= 120]
                nearby = [(top - b, b) for _, b, y1, _ in scoped if -5 <= top - y1 <= 14 and top >= b - 1]
                if nearby:
                    min_b = min(nearby)[1]
                    if any(abs(b - min_b) < .8 and is_first for _, b, _, is_first in scoped):
                        zero_ok += 1

    def support(shift):
        return sum(any(abs(d - shift) <= 2 for d in near) for near in offsets)

    # Evenly spaced entries let many offsets fit some first line, so the tolerance stays tight.
    if zero_ok >= 0.8 * len(offsets) and max(map(support, range(-5, 15)), default=0) >= 0.8 * len(offsets):
        return 0
    best = max(sorted({round(d) for near in offsets for d in near}, key=abs), key=support, default=0)
    return best if support(best) >= max(5, 0.75 * len(offsets)) else 0


def _dest_matches_ref(name, ref):
    """Whether an internal destination name agrees with a reference's first author and year."""
    key = squash(name)
    author = ref.get('authors') or first_surname(ref.get('raw') or '')
    author_key = squash(author)
    last_key = squash(author.split()[-1]) if author.split() else ''
    surname_ok = ((len(author_key) >= 3 and author_key in key)
                  or (len(last_key) >= 3 and last_key in key)
                  or (len(last_key) == 2 and bool(re.search(rf'(?:^|cite){re.escape(last_key)}(?=\d|etal|cite)', key))))
    if not surname_ok:
        return False
    year = str(ref.get('year') or '').lower()
    if year and re.search(r'\d', key):
        y4, y2, suffix = year[:4], year[2:4], year[4:]
        if not (y4 in key or re.search(rf'(?<!\d){re.escape(y2)}(?!\d)', key)):
            return False
        if suffix and (m := re.search(rf'(?:{re.escape(y4)}|(?<!\d){re.escape(y2)})([a-z])(?=$|cite)', key)):
            return m.group(1) == suffix
    return True


def _source_link_years(pdf, heading_page, names):
    """Read the printed years of incoming citations, retaining links that have no year."""
    result = {}
    for page in range(heading_page + 1):
        links = [link for link in pdf.links(page) if not link.uri and link.destination in names]
        if not links:
            continue
        words = pdf.words(page)
        for link in links:
            box = link.rect
            text = ' '.join(word[4] for word in words if box.contains((word[0] + word[2]) / 2, (word[1] + word[3]) / 2))
            years = re.findall(r'\b(?:1[89]|20)\d\d[a-z]?\b', text, re.I)
            hits = result.setdefault(link.destination, set())
            if len(years) == 1:
                hits.add(years[0].lower())
    return result


def _recover_anchor_rows(pdf, heading_page, pages, entries):
    """Calibrate uncertain destinations on a page against its already identified first lines."""
    from paperassist.citations import bibliography_destination

    owners = {name: raw_entry for raw_entry, ref in entries for name in ref['destinations']}
    missing = {n for targets, _, _ in pages for n, _, _ in targets if n not in owners and bibliography_destination(n)}
    if not missing:
        return
    cited = _source_link_years(pdf, heading_page, missing)
    for targets, lines, width in pages:
        if not any(n in cited for n, _, _ in targets):
            continue
        # Keep the columns independent when a FitH destination omits its horizontal coordinate.
        rows = {}
        for x, baseline, _, text in lines:
            rows.setdefault((x >= width / 2, round(baseline, 1)), []).append((x, text))
        columns = [[], []]
        for (right_column, baseline), spans in sorted(rows.items(), reverse=True):
            ordered = sorted(spans, key=lambda span: span[0])
            columns[right_column].append((baseline, ordered[0][0], squash(' '.join(t for _, t in ordered))))

        offsets = []
        for name, left, top in targets:
            if name in owners:
                distances = [top - baseline for column in columns for baseline, x, text in column
                             if len(text) >= 20 and owners[name].startswith(text)
                             and (left is None or -10 <= x - left <= 120)]
                if len(distances) == 1:
                    offsets.append(distances[0])
        if len(offsets) < 4:
            continue
        offset = statistics.median(offsets)
        if sum(abs(d - offset) <= 2 for d in offsets) < .85 * len(offsets):
            continue
        for name, left, top in targets:
            if name not in cited:
                continue
            hits = []
            for column in columns:
                for i, (baseline, x, text) in enumerate(column):
                    if (len(text) < 20 or abs(top - baseline - offset) > 2
                            or (left is not None and not -10 <= x - left <= 120)):
                        continue
                    matches = [(raw_entry, ref) for raw_entry, ref in entries if raw_entry.startswith(text)]
                    prefix = text
                    for _, _, continuation in column[i + 1:i + 5]:
                        if len(matches) <= 1:
                            break
                        prefix += continuation
                        narrowed = [(raw_entry, ref) for raw_entry, ref in matches if raw_entry.startswith(prefix)]
                        if not narrowed:
                            break
                        matches = narrowed
                    hits.extend(ref for _, ref in matches)
            years = cited[name]
            if years:
                hits = [ref for ref in hits if (year := ref.get('citation_year') or ref.get('year', ''))
                        and (year in years or year[:4] in years)]
            if len(hits) == 1:
                hits[0]['destinations'].append(name)


def _map_destinations(reader, heading, refs, ignored, page_chunks=None):
    for ref in refs:
        ref['destinations'] = []
    if heading is None:
        return
    heading_page, _ = heading
    top_down = _is_pdfium(reader)
    if top_down:
        destinations = _pdfium_named_destinations(reader, heading_page)
        page_count = len(reader.sizes)
    else:
        destinations = {}
        page_count = len(reader.pages)
        for name, dest in reader.named_destinations.items():
            if STRUCTURAL_DESTINATION.match(str(name)):
                continue
            try:
                page = reader.get_destination_page_number(dest)
                left, top = _destination_coordinates(dest)
                if page is not None and heading_page <= page < page_count and top is not None:
                    destinations.setdefault(page, []).append((name, left, top))
            except (TypeError, ValueError, AttributeError):
                continue
    entries = [(squash(ref.get('printed_key', '') + ref['raw']), ref) for ref in refs]
    has_numeric = any(str(ref.get('label')).isdigit() for ref in refs)
    pages = []
    for page_number, targets in destinations.items():
        lines = []
        skip_coords = (ignored or {}).get(page_number, set())
        chunks = page_chunks[page_number] if page_chunks and page_number < len(page_chunks) else None
        if chunks is not None:
            for text, x, y, height, *geometry in chunks:
                if not text.strip() or (round(x, 1), round(y, 1)) in skip_coords or not height:
                    continue
                if top_down:  # flip display y so both readers share pypdf's bottom-up geometry
                    y, height = -geometry[-2], geometry[-1]
                lines.append((x, y, y + height, text.splitlines()[0]))
            page_right = (float(reader.sizes[page_number][0]) if top_down
                          else float(reader.pages[page_number].mediabox.right)
                          if hasattr(reader.pages[page_number], 'mediabox') else None)
        elif top_down:
            _, segments, _, _ = _extract_pdfium_page_segments(reader, page_number)
            for text, x, y, height, _, _, base, size in segments:
                if not text.strip() or (round(x, 1), round(y, 1)) in skip_coords or not height:
                    continue
                lines.append((x, -base, -base + size, text.splitlines()[0]))
            page_right = float(reader.sizes[page_number][0])
        else:
            page = reader.pages[page_number]

            def visit(text, cm, tm, font, size):
                if not text.strip():
                    return
                x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
                y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
                if (round(x, 1), round(y, 1)) in skip_coords:
                    return
                height = abs(size) * math.hypot(tm[2] * cm[0] + tm[3] * cm[2],
                                                tm[2] * cm[1] + tm[3] * cm[3])
                if height:
                    lines.append((x, y, y + height, text.splitlines()[0]))

            page.extract_text(visitor_text=visit)
            page_right = float(page.mediabox.right) if hasattr(page, 'mediabox') else None
        if top_down:  # same flip as the line geometry above
            targets = [(name, left, -top) for name, left, top in targets]
        pages.append((targets, lines, page_right))

    shift = _anchor_shift(pages, entries)
    for targets, lines, page_right in pages:
        col_hints = (_height_only_columns(targets, lines, page_right, shift, entries, top_down)
                     if any(left is None for _, left, _ in targets) else {})
        mid = (page_right or 600) * 0.5

        def row_matches(scope_lines, baseline, left_bound, right_bound):
            row = sorted(((x, order, text) for order, (x, y0, y1, text) in enumerate(scope_lines)
                          if abs(y0 - baseline) < .8 and (left_bound is None or left_bound <= x < right_bound)),
                         key=lambda span: (round(span[0], 1), span[1]))
            line = (' ' if top_down else '').join(text for _, _, text in row)
            repeated = re.match(r'^\s*[—–-]{1,3}\.?\s*(.+)', line)
            numbered = ENTRY.match(line) or (SPACE_ENTRY.match(line) if has_numeric else None)
            if numbered and numbered.lastindex == 2:
                label, rest = numbered[1], numbered[2]
            elif numbered:
                label, rest = (numbered[1] or numbered[2]), numbered[3]
            else:
                label, rest = None, None
            normalized = squash(repeated[1] if repeated else rest if rest is not None else line)
            return [ref for raw_entry, ref in entries if normalized
                    and ((repeated and len(normalized) >= 12 and normalized in raw_entry)
                         or (not repeated and raw_entry.startswith(normalized)
                             and (len(normalized) >= 20 or raw_entry == normalized and len(normalized) >= 12)))
                    and (label is None or str(ref.get('label')) == label)]

        for name, left, top in targets:
            # A heading anchor can locate a column boundary but never identifies a paper.
            if _STARRED_HEADING.match(name):
                continue
            top -= shift
            side = col_hints.get(name)
            cand_lines = ([ln for ln in lines if (ln[0] < mid if side == 'left' else ln[0] >= mid)]
                          if side else lines)
            # Anchors sit just above their entry's first line (IOP: at the previous baseline), so a
            # line only counts when the anchor is at most 5 pt below its font top; a looser bound
            # would hand the anchor to the entry above.
            nearby = [(top - baseline, baseline, x) for x, baseline, y, _ in cand_lines
                      if -5 <= top - y <= 14 and top >= baseline - 1
                      and (left is None or -10 <= x - left <= 120)]
            if not nearby:
                continue
            distance, baseline, line_x = min(nearby)
            # A height-only anchor cannot choose a column geometrically, but a named anchor encoding
            # author and year ("Bergtholdt06.cite") can still disambiguate the two column candidates.
            if left is None and side is None and any(abs(x - line_x) > .4 * (page_right or 600) for _, _, x in nearby):
                column_hits = []
                for col_lines in ([ln for ln in lines if ln[0] < mid], [ln for ln in lines if ln[0] >= mid]):
                    col_nearby = [(top - b, b) for _, b, y, _ in col_lines if -5 <= top - y <= 14 and top >= b - 1]
                    if col_nearby:
                        col_dist, col_base = min(col_nearby)
                        if not any(abs(dy - col_dist) < .1 and abs(b - col_base) >= .8 for dy, b in col_nearby):
                            column_hits.extend(ref for ref in row_matches(col_lines, col_base, None, None)
                                               if _dest_matches_ref(name, ref))
                if len(column_hits) == 1:
                    column_hits[0]['destinations'].append(name)
                continue
            # Do not try another row when this row's text cannot be recognized.
            if any(abs(dy - distance) < .1 and abs(b - baseline) >= .8 for dy, b, _ in nearby):
                continue
            right = min((x - 10 for _, x, _ in targets if left is not None and x is not None and x > left + 150),
                        default=page_right if page_right is not None else (left or 0) + 260)
            matches = row_matches(cand_lines, baseline, None if left is None else left - 10, right)
            if len(matches) > 1:
                narrowed = [ref for ref in matches if _dest_matches_ref(name, ref)]
                if len(narrowed) == 1:
                    matches = narrowed
            if len(matches) == 1:
                matches[0]['destinations'].append(name)

    if top_down:
        _recover_anchor_rows(reader, heading_page, pages, entries)
        _recover_printed_doi_links(reader, destinations, refs)


def _recover_printed_doi_links(pdf, destinations, refs):
    """Read linked [DOI] labels in a single-column, backreferenced bibliography."""
    if not any('[DOI]' in ref['raw'] and not ref.get('doi') for ref in refs):
        return
    if not all(_BACKREF_END.search(ref['raw']) and len(ref['destinations']) == 1 for ref in refs):
        return
    owners = {ref['destinations'][0]: i for i, ref in enumerate(refs)}
    starts = []
    for page, targets in sorted(destinations.items()):
        anchors = [(top, left, owners[name]) for name, left, top in targets if name in owners]
        if not anchors:
            continue
        columns = [left for _, left, _ in anchors if left is not None]
        if len(columns) != len(anchors) or max(columns) - min(columns) > 4:
            return
        starts.extend(((page, top), index) for top, _, index in sorted(anchors))
    if [index for _, index in starts] != list(range(len(refs))):
        return
    positions = [position for position, _ in starts]
    if len(set(positions)) != len(positions):
        return
    found = {}
    for page in range(positions[0][0], len(pdf.sizes)):
        words = None
        for link in pdf.links(page):
            match = re.fullmatch(r'https?://(?:dx\.)?doi\.org/([^?#]+)(?:[?#].*)?', link.uri or '', re.I)
            if not match:
                continue
            rect = link.rect
            row = bisect_right(positions, (page, (rect.y0 + rect.y1) / 2)) - 1
            if row < 0 or refs[row]['raw'].count('[DOI]') != 1:
                continue
            if words is None:
                words = pdf.words(page)
            label = ''.join(w[4] for w in words if rect.contains((w[0] + w[2]) / 2, (w[1] + w[3]) / 2))
            if label.strip('[](),.;') == 'DOI':
                if doi := normalize_doi(unquote(match[1]), strict=False):
                    found.setdefault(row, set()).add(doi)
    for row, dois in found.items():
        if len(dois) == 1 and not refs[row].get('doi'):
            refs[row]['doi'] = next(iter(dois))
