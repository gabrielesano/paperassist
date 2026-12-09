"""PDFium and pypdf page-text extraction, column ordering, OCR segments, and line-number stripping."""

import math
import re
import statistics
import unicodedata
from bisect import bisect_left, bisect_right
from contextlib import closing

from paperassist._ref_entries import FALLBACK_HEADING, HEADING, _ASCII_DIGITS
from paperassist.citation import COMBINING, SCIENTIFIC_UNITS, _RANGE_DASHES

try:
    import pypdfium2.raw as raw
    from paperassist.native.engine import pdf_locked
except ModuleNotFoundError:  # CLI import must stay usable when reader packages are absent
    raw = None

    def pdf_locked(method):
        return method

_BLANK = {' ', '\r', '\n', '\t', '\ufffe'}
_SUP_DIGITS_MAP = str.maketrans('0123456789,;' + _RANGE_DASHES, '⁰¹²³⁴⁵⁶⁷⁸⁹˒˒' + '⁻' * len(_RANGE_DASHES))
_SUP_ASCII_GROUP = re.compile(rf'\d+(?:(?:[,;]|[{_RANGE_DASHES}]{{1,2}})\d+)*')


def _chain_line_numbers(ordered, step, n_pages, pagewise=False):
    seqs = []
    for item in ordered:
        page, side, _, val, _, y, _ = item
        if step > 1 and val % step != 0:
            continue
        max_jump = (4 if pagewise else 20) * step
        for seq in reversed(seqs):
            lp, lside, _, lval, _, ly, _ = seq[-1]
            if val <= lval or ((page, side) == (lp, lside) and y >= ly - 2):
                continue
            if val - lval <= max_jump:
                seq.append(item)
                break
        else:
            if not pagewise or val in (1, step):
                seqs.append([item])
    if not seqs:
        return []
    best = max(seqs, key=len)
    same_col = [(a, b) for a, b in zip(best, best[1:]) if (a[0], a[1]) == (b[0], b[1])]
    exact = sum(1 for a, b in same_col if b[3] - a[3] == step)
    if not same_col or exact * 2 < len(same_col):
        return []
    if pagewise:
        return best if len(best) >= 4 else []
    pages_hit = {item[0] for item in best}
    min_pages = 1 if n_pages == 1 else 2
    min_len = (5 if n_pages == 1 else 10) if step == 1 else 5
    min_density = 4 if step == 1 else 2
    if (len(best) >= min_len and len(pages_hit) >= min_pages
            and len(same_col) >= 2 and len(best) >= min_density * len(pages_hit)):
        return best
    return []


def _detect_line_numbers(pages_chunks, page_widths, prose_xs, *, prose_right_xs=None, top_down=False):
    """Identify outer-margin and gutter line-number spans by alignment and step progression."""
    if not prose_xs or not any(pages_chunks):
        return set()
    sorted_xs = sorted(prose_xs)
    body_left = sorted_xs[int(len(sorted_xs) * 0.02)]
    sorted_rxs = sorted(prose_right_xs or prose_xs)
    body_right = sorted_rxs[min(len(sorted_rxs) - 1, int(len(sorted_rxs) * 0.99))]
    by_side = {'left': [], 'gutter': [], 'right': []}
    for page_idx, chunks in enumerate(pages_chunks):
        if not chunks:
            continue
        width = page_widths[page_idx]
        for chunk_idx, chunk in enumerate(chunks):
            text, x, y, _ = chunk[:4]
            x1 = chunk[4] if len(chunk) > 4 else x
            band_idx = chunk[5] if len(chunk) > 5 else None
            stripped = text.strip()
            if not _ASCII_DIGITS.match(stripped):
                continue
            val = int(stripped)
            if val < 1:
                continue
            y_val = -y if top_down else y
            if x < body_left - 2:
                by_side['left'].append((page_idx, 'left', chunk_idx, val, x, y_val, 0))
            elif x > body_right + 2 and x > width * 0.80:
                by_side['right'].append((page_idx, 'right', chunk_idx, val, x, y_val, 0))
            elif (band_idx is not None and width * 0.38 <= x and x1 <= width * 0.62
                  and not any(other_idx != chunk_idx and other[5] == band_idx
                              and min(other[4], x1 + 3) > max(other[1], x - 3)
                              for other_idx, other in enumerate(chunks))
                  and sum(other[4] <= x - 2 for other in chunks) >= 3
                  and sum(other[1] >= x1 + 2 for other in chunks) >= 3):
                by_side['gutter'].append((page_idx, 'gutter', chunk_idx, val, x, y_val, 0))

    candidates = []
    for items in by_side.values():
        if not items:
            continue
        med_x = statistics.median(item[4] for item in items)
        candidates.extend(item for item in items if abs(item[4] - med_x) <= 14.0)
    if len(candidates) < 4:
        return set()

    side_rank = {'left': 0, 'gutter': 1, 'right': 2}
    ordered = sorted(candidates, key=lambda item: (item[0], side_rank[item[1]], -item[5], item[2]))
    n_pages = len(pages_chunks)
    for step in (10, 5, 1):
        chain = _chain_line_numbers(ordered, step, n_pages)
        if chain:
            return {(item[0], item[2]) for item in chain}

    pagewise, pagewise_pages = set(), set()
    for page_idx in range(n_pages):
        page_items = [item for item in ordered if item[0] == page_idx]
        if len(page_items) < 4:
            continue
        for step in (10, 5, 1):
            chain = _chain_line_numbers(page_items, step, n_pages, pagewise=True)
            if chain:
                pagewise.update((item[0], item[2]) for item in chain)
                pagewise_pages.add(page_idx)
                break
    return pagewise if len(pagewise_pages) >= (1 if n_pages == 1 else 2) else set()


def _is_pdfium(source):
    return hasattr(source, '_doc') and hasattr(source, 'frame')


def _weighted_median(pairs):
    """Median of values weighted by positive integer counts."""
    ordered = sorted((val, w) for val, w in pairs if val > 0 and w > 0)
    if not ordered:
        return 0.0
    half = sum(w for _, w in ordered) / 2
    seen = 0
    for val, w in ordered:
        seen += w
        if seen >= half:
            return val
    return ordered[-1][0]


def _valid_sup_prev(prev_text):
    text = prev_text.strip()
    if not text or text[-1] in '-+=^/*×<>~':
        return False
    if text[-1] in '.,;:)"\'”’]':
        stem = text.rstrip('.,;:)"\'”’]').lstrip('("\'“‘[')
        return bool(stem) and stem.lower() not in SCIENTIFIC_UNITS and not (stem.isdigit() and int(stem) < 1000)
    stem = text.lstrip('("\'“‘[')
    return (len(stem) >= 3 and any(c.isalpha() for c in stem) and not any(c.isdigit() for c in stem)
            and stem.lower() not in SCIENTIFIC_UNITS)


def _format_segment_tokens(tokens):
    """Join horizontal tokens into text, promoting geometric superscript citation runs."""
    if not tokens:
        return ''
    alpha_sizes = [(t['fs'], len(t['text'])) for t in tokens if any(c.isalpha() for c in t['text'])]
    body_size = _weighted_median(alpha_sizes or [(t['fs'], len(t['text'])) for t in tokens])
    out = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if out and body_size > 0 and tok['fs'] <= 0.83 * body_size:
            prev = tokens[i - 1]
            prev_h = max(prev['y1'] - prev['y0'], 1.0)
            if (tok['x0'] - prev['x1'] <= max(body_size, 8.0) * 0.8
                    and tok['y1'] < prev['y1'] - 0.15 * prev_h
                    and _valid_sup_prev(prev['text'])
                    and tok['text'][0] not in '-+=^'):
                run = []
                k = i
                while k < len(tokens):
                    cand = tokens[k]
                    is_sep = bool(k > i and re.fullmatch(rf'[,;{_RANGE_DASHES}]+', cand['text']))
                    if ((cand['fs'] > 0.83 * body_size and not is_sep)
                            or cand['y1'] >= prev['y1'] - 0.15 * prev_h
                            or not re.fullmatch(rf'[0-9,;{_RANGE_DASHES}]+', cand['text'])
                            or (k > i and cand['x0'] - tokens[k - 1]['x1'] > max(body_size, 8.0) * 0.6)):
                        break
                    run.append(cand['text'])
                    k += 1
                if run:
                    joined = ''.join(run)
                    trimmed = joined.rstrip(f',;{_RANGE_DASHES}')
                    if trimmed and _SUP_ASCII_GROUP.fullmatch(trimmed):
                        out[-1] = out[-1] + trimmed.translate(_SUP_DIGITS_MAP)
                        if len(trimmed) < len(joined):
                            out.append(joined[len(trimmed):])
                        i = k
                        continue
        if out and (tok['space'] or tok['x0'] - tokens[i - 1]['x1'] > max(tok['fs'], tokens[i - 1]['fs'], 6.0) * 0.15):
            out.append(' ')
        out.append(tok['text'])
        i += 1
    return ''.join(out)


def _column_gutter(bands, width):
    """Find a central gap recurring across rows that reach both columns."""
    lo, hi = int(0.40 * width), int(0.60 * width)
    votes = [0] * (hi - lo + 1)
    clearance = [0.0] * len(votes)
    crossing = 0
    for *_, tokens in bands:
        if (len(tokens) < 4 or tokens[-1]['x1'] - tokens[0]['x0'] < 0.55 * width
                or tokens[0]['x0'] > lo or tokens[-1]['x1'] < hi):
            continue
        crossing += 1
        for before, after in zip(tokens, tokens[1:]):
            left, right = before['x1'], after['x0']
            if left > hi:
                break
            if 5 <= right - left <= 0.16 * width and right >= lo:
                for cut in range(max(lo, math.ceil(left + 1)), min(hi, int(right - 1)) + 1):
                    votes[cut - lo] += 1
                    clearance[cut - lo] += min(cut - left, right - cut)
    best = max(range(len(votes)), key=lambda i: (votes[i], clearance[i]))
    if votes[best] >= 6 and votes[best] >= 0.64 * crossing:
        return lo + best


def _attach_pdfium_accents(tokens, letters, accents):
    """Place separately drawn accent glyphs on the letters they visually overlap."""
    letters.sort(key=lambda item: item[0].x0)
    starts = [rect.x0 for rect, _, _ in letters]
    max_width = max((rect.width for rect, _, _ in letters), default=0)
    attached = set()
    for rect, accent in accents:
        x = (rect.x0 + rect.x1) / 2
        closest = None
        for base, word, offset in letters[bisect_left(starts, x - max_width):bisect_right(starts, x)]:
            height = base.height
            expected_y = base.y1 if accent['text'] == '¸' else base.y0
            if base.x1 < x or abs(rect.y0 - expected_y) > 0.48 * height or rect.height > 0.55 * height:
                continue
            distance = abs(x - (base.x0 + base.x1) / 2) + abs(rect.y0 - expected_y)
            if closest is None or distance < closest[0]:
                closest = distance, word, offset
        if closest is not None:
            _, word, offset = closest
            marks = word.setdefault('accents', {}).setdefault(offset, [])
            mark = COMBINING[accent['text']]
            if mark not in marks:
                marks.append(mark)
            attached.add(id(accent))
    for word in tokens:
        if marks := word.pop('accents', {}):
            word['text'] = unicodedata.normalize('NFC', ''.join(
                (char.replace('ı', 'i') + ''.join(marks[i])) if i in marks else char for i, char in enumerate(word['text'])
            ))
    return [token for token in tokens if id(token) not in attached]


@pdf_locked
def _extract_pdfium_page_segments(pdf, page_idx, *, column_alternatives=None):
    """Extract visual horizontal segments in displayed top-left coordinates for one page."""
    frame = pdf.frame(page_idx)
    page_w, page_h = pdf.sizes[page_idx]
    page_angle = math.radians(frame.rotation)
    tokens = []
    with closing(pdf._doc[page_idx]) as page, closing(page.get_textpage()) as text_page:
        chars = [chr(raw.FPDFText_GetUnicode(text_page, i) or 32) for i in range(text_page.count_chars())]
        track_accents = any(ch in COMBINING for ch in chars)
        letters, accents = [], []
        cur = None
        space_pending = False
        for i, ch in enumerate(chars):
            hyphen = ch in ('\ufffe', '\x02', '-') and bool(raw.FPDFText_IsHyphen(text_page, i))
            if hyphen:
                ch = '-'
            elif ch in _BLANK:
                space_pending = True
                continue
            # Vertical imprints can otherwise join unrelated horizontal lines in the same y-band.
            angle = (raw.FPDFText_GetCharAngle(text_page, i) + page_angle) % math.pi
            if math.pi / 4 < angle < 3 * math.pi / 4:
                cur = None
                continue
            rect = frame.rect(*text_page.get_charbox(i, loose=True))
            fs = float(raw.FPDFText_GetFontSize(text_page, i))
            if rect.height <= 0 and rect.width <= 0:
                if hyphen and cur is not None:
                    cur['text'] += '-'
                continue
            same_tok = False
            if cur is not None and not space_pending and ch not in COMBINING and cur['text'] not in COMBINING:
                cur_h = max(cur['y1'] - cur['y0'], 1.0)
                ch_h = max(rect.y1 - rect.y0, 1.0)
                y_overlap = min(cur['y1'], rect.y1) - max(cur['y0'], rect.y0) > 0.25 * min(cur_h, ch_h)
                x_close = -2.0 <= rect.x0 - cur['x1'] <= max(cur['fs'], fs, 6.0) * 0.35
                sup_edge = ((fs <= 0.83 * cur['fs'] and rect.y1 < cur['y1'] - 0.15 * cur_h)
                            or (cur['fs'] <= 0.83 * fs and cur['y1'] < rect.y1 - 0.15 * ch_h))
                same_tok = y_overlap and x_close and not sup_edge
            if same_tok:
                cur['text'] += ch
                cur['x0'] = min(cur['x0'], rect.x0)
                cur['y0'] = min(cur['y0'], rect.y0)
                cur['x1'] = max(cur['x1'], rect.x1)
                cur['y1'] = max(cur['y1'], rect.y1)
                if fs > 0:
                    cur['fs'] = fs
            else:
                cur = {'text': ch, 'x0': rect.x0, 'y0': rect.y0, 'x1': rect.x1, 'y1': rect.y1,
                       'fs': fs, 'space': space_pending}
                tokens.append(cur)
                cur['base'], cur['size'] = _pdfium_baseline(text_page, i, frame, rect, fs)
            if track_accents:
                if ch in COMBINING:
                    accents.append((frame.rect(*text_page.get_charbox(i)), cur))
                elif ch.isalpha():
                    letters.append((rect, cur, len(cur['text']) - 1))
            space_pending = False

    if accents:
        tokens = _attach_pdfium_accents(tokens, letters, accents)
    if not tokens:
        return page_w, [], [], []

    # Anchor hanging-indent or line-leading raised entry numbers to their line's main token.
    for idx in range(len(tokens) - 1):
        t0, t1 = tokens[idx], tokens[idx + 1]
        h0 = max(t0['y1'] - t0['y0'], 1.0)
        h1 = max(t1['y1'] - t1['y0'], 1.0)
        if (_ASCII_DIGITS.match(t0['text'])
                and any(c.isalpha() for c in t1['text'])
                and t0['fs'] <= 0.85 * t1['fs']
                and -1.0 <= t1['x0'] - t0['x1'] <= max(t1['fs'], 6.0)
                and t0['y1'] < t1['y1'] - 0.12 * h1
                and min(t0['y1'], t1['y1']) - max(t0['y0'], t1['y0']) > 0.25 * h0
                and (idx == 0 or tokens[idx - 1]['x1'] > t0['x0']
                     or abs(tokens[idx - 1]['y1'] - t1['y1']) > 0.4 * h1)):
            t0['lead_sup'] = True
            t0['line_y0'], t0['line_y1'] = t1['y0'], t1['y1']
        elif (re.fullmatch(r'\[\d+\]|\d+\.', t0['text'])
              and 0 <= t1['x0'] - t0['x1'] <= max(t1['fs'], 8.0) * 2.0
              and abs((t0['y0'] + t0['y1']) - (t1['y0'] + t1['y1'])) <= 0.6 * min(h0, h1)):
            t0['line_y0'], t0['line_y1'] = t1['y0'], t1['y1']

    # Group tokens into visual horizontal y-bands sorted top-to-bottom.
    tokens.sort(key=lambda t: ((t.get('line_y0', t['y0']) + t.get('line_y1', t['y1'])) / 2, t['x0']))
    y_bands = []
    page_number = str(page_idx + 1)
    for tok in tokens:
        # An isolated page number between two baselines can bridge both lines.
        if (tok['text'] == page_number and tok['x0'] > 0.9 * page_w and tok['y0'] < 0.1 * page_h
                and not any(other is not tok and min(tok['y1'], other['y1']) > max(tok['y0'], other['y0'])
                            and max(tok['x0'] - other['x1'], other['x0'] - tok['x1']) < 12 for other in tokens)):
            continue
        ty0, ty1 = tok.get('line_y0', tok['y0']), tok.get('line_y1', tok['y1'])
        th = max(ty1 - ty0, 1.0)
        tcy = (ty0 + ty1) / 2
        placed = False
        for band in reversed(y_bands):
            by0, by1, anchor_cy, btoks = band
            bh = max(by1 - by0, 1.0)
            overlap = min(by1, ty1) - max(by0, ty0)
            if overlap > 0.25 * min(bh, th):
                same_center = abs(tcy - anchor_cy) <= 0.55 * min(bh, th) or max(bh, th) > 1.6 * min(bh, th)
                col_stack = any(
                    min(tok['x1'], ot['x1']) - max(tok['x0'], ot['x0']) > 3.5
                    and abs(tcy - (ot.get('line_y0', ot['y0']) + ot.get('line_y1', ot['y1'])) / 2)
                    > 0.35 * min(th, max(ot['y1'] - ot['y0'], 1.0))
                    for ot in btoks
                )
                if same_center and not col_stack:
                    btoks.append(tok)
                    # Keep main baseline bounds anchored by non-tiny, non-giant tokens.
                    if 0.75 * bh <= th <= 1.45 * bh:
                        band[0] = min(by0, ty0)
                        band[1] = max(by1, ty1)
                    placed = True
                    break
            if ty0 > by1 + 2.0:
                break
        if not placed:
            y_bands.append([ty0, ty1, tcy, [tok]])

    for *_, btoks in y_bands:
        btoks.sort(key=lambda t: t['x0'])
    segments, left_xs, right_xs = _format_pdfium_bands(y_bands)
    if column_alternatives is not None:
        gutter = _column_gutter(y_bands, page_w)
        if gutter is None:
            # A figure in the other column may leave too few paired lines to establish the gutter.
            gutter = next((s[1] - 4 for s in segments if 0.48 * page_w <= s[1] <= 0.62 * page_w
                           and HEADING.fullmatch(s[0].strip())), None)
        if gutter is None:
            # The heading can be fused onto a line of the other column; it still starts after the gap.
            gutter = next((btoks[i]['x0'] - 4 for *_, btoks in y_bands for i in range(1, len(btoks))
                           if 0.48 * page_w <= btoks[i]['x0'] <= 0.62 * page_w
                           and btoks[i]['x0'] - btoks[i - 1]['x1'] >= 5
                           and HEADING.fullmatch(' '.join(t['text'] for t in btoks[i:]))), None)
        if gutter is not None and any(s[1] < gutter < s[4] for s in segments):
            alternative, _, _ = _format_pdfium_bands(y_bands, gutter=gutter)
            if alternative != segments:
                column_alternatives[page_idx] = alternative
    return page_w, segments, left_xs, right_xs


def _pdfium_baseline(text_page, index, frame, rect, font_size):
    """Display baseline and effective font size of one character, as pypdf derives them from Tm.

    PDFium reports the bare Tf size, which is 1 when a producer scales the text matrix (as IOP
    does), so the size comes from the character matrix. Loose boxes follow each font's ascent
    and descent, which is why they cannot give the baseline.
    """
    matrix = raw.FS_MATRIX()
    if raw.FPDFText_GetMatrix(text_page, index, matrix) and (matrix.e or matrix.f):
        return frame.point(matrix.e, matrix.f)[1], font_size * math.hypot(matrix.c, matrix.d)
    return rect.y1, rect.height


def _format_pdfium_bands(bands, *, gutter=None):
    segments, prose_left_xs, prose_right_xs = [], [], []
    for band_idx, (_, _, _, btoks) in enumerate(bands):
        groups = [[btoks[0]]]
        for tok in btoks[1:]:
            prev = groups[-1][-1]
            gap = tok['x0'] - prev['x1']
            ref_fs = max(prev['fs'], tok['fs'], 6.0)
            isolated_num = gap >= 5.0 and (_ASCII_DIGITS.match(tok['text']) or _ASCII_DIGITS.match(prev['text']))
            column_break = gutter is not None and prev['x1'] < gutter < tok['x0']
            if not prev.get('lead_sup') and (gap > max(1.3 * ref_fs, 11.0) or isolated_num or column_break):
                groups.append([tok])
            else:
                groups[-1].append(tok)
        for grp in groups:
            if grp[0].get('lead_sup') and len(grp) >= 2:
                text = f"{grp[0]['text']}. {_format_segment_tokens(grp[1:])}"
            else:
                text = _format_segment_tokens(grp)
            x0 = min(t['x0'] for t in grp)
            y0 = min(t['y0'] for t in grp)
            x1 = max(t['x1'] for t in grp)
            y1 = max(t['y1'] for t in grp)
            main = max(grp, key=lambda t: t['size'])  # a raised entry number must not set the baseline
            segments.append((text, x0, y0, max(y1 - y0, 0.5), x1, band_idx, main['base'], main['size']))
            stripped = text.strip()
            if len(stripped) >= 4 and any(c.isalpha() for c in stripped):
                prose_left_xs.append(x0)
                prose_right_xs.append(x1)
    return segments, prose_left_xs, prose_right_xs


def _join_band_lines(segs):
    """Join segments within the same column ordered by (y0, x0), merging same y-band segments."""
    by_band = {}
    for seg in segs:
        by_band.setdefault(seg[5], []).append(seg)
    rows = sorted(by_band.values(), key=lambda items: (min(s[2] for s in items), min(s[1] for s in items)))
    return [' '.join(s[0] for s in sorted(row, key=lambda item: item[1])) for row in rows]


def _order_pdfium_page_lines(segments, page_w):
    """Order page segments with spanning-line band splitting and two-column detection."""
    if not segments:
        return ''
    by_band = {}
    for seg in segments:
        by_band.setdefault(seg[5], []).append(seg)
    ordered_bands = sorted(by_band.values(), key=lambda items: (min(s[2] for s in items), min(s[1] for s in items)))

    def is_spanning(band_segs):
        return any(
            (s[4] - s[1]) > 0.52 * page_w
            or (s[1] < 0.44 * page_w and s[4] > 0.56 * page_w)
            or (len(band_segs) == 1 and s[1] < 0.48 * page_w and s[4] > 0.52 * page_w)
            for s in band_segs
        )

    lines_out = []
    pending = []

    def flush_band(band_items):
        if not band_items:
            return
        start_x = int(0.40 * page_w)
        end_x = int(0.60 * page_w)
        candidates = list(range(start_x, end_x + 1, 2))
        mid = 0.50 * page_w
        if mid not in candidates:
            candidates.append(mid)
        best = None
        max_cross = 0 if len(band_items) < 20 else len(band_items) // 20
        for sx in candidates:
            left = [s for s in band_items if s[4] <= sx + 1.0]
            right = [s for s in band_items if s[1] >= sx - 1.0]
            cross = [s for s in band_items if not (s[4] <= sx + 1.0 or s[1] >= sx - 1.0)]
            if len(cross) > max_cross:
                continue
            if len({s[5] for s in left}) < 3 or len({s[5] for s in right}) < 3:
                continue
            clearance = min(sx - max(s[4] for s in left), min(s[1] for s in right) - sx)
            score = (len(cross), -clearance, abs(sx - mid))
            if best is None or score < best[0]:
                best = (score, sx, left, right, cross)
        if best is not None:
            _, sx, left, right, cross = best
            for s in cross:
                (left if (s[1] + s[4]) / 2 < sx else right).append(s)
            lines_out.extend(_join_band_lines(left))
            lines_out.extend(_join_band_lines(right))
        else:
            lines_out.extend(_join_band_lines(band_items))

    def opens_columns(index, above):
        # A left-column heading with nothing beside it, whose two columns start level below it,
        # opens a new block: other-column text above it (back matter) precedes it in reading order.
        heading_band = ordered_bands[index]
        if len(heading_band) != 1 or not HEADING.fullmatch(heading_band[0][0].strip()):
            return False
        _, _, y0, height, x1, *_ = heading_band[0]
        if x1 > 0.5 * page_w:
            return False
        below = [s for band in ordered_bands[index + 1:] for s in band]

        def other_column(segments):
            return [s for s in segments if s[1] > max(x1 + 10, 0.4 * page_w)]

        other_above, other_below = other_column(above), other_column(below)
        first_same = min((s[2] for s in below if s[4] < 0.55 * page_w), default=None)
        return (bool(other_above) and bool(other_below) and first_same is not None
                and abs(min(s[2] for s in other_below) - first_same) <= height
                and not any(s[2] < y0 + 1.25 * height and s[2] + s[3] > y0 - 0.25 * height
                            for s in other_above + other_below))

    for index, band_segs in enumerate(ordered_bands):
        if is_spanning(band_segs) or opens_columns(index, pending):
            flush_band(pending)
            pending = []
            lines_out.append(' '.join(s[0] for s in sorted(band_segs, key=lambda item: item[1])))
        else:
            pending.extend(band_segs)
    flush_band(pending)
    return '\n'.join(lines_out)


def _ocr_page_segments(ocr_cache_dir, sha256, page_idx, page_size):
    """Build column-aware visual segments from cached local OCR sidecar words."""
    from paperassist import ocr
    page_w = float(page_size[0])
    words = ocr.sidecar_words(ocr_cache_dir, sha256, page_idx, expected_size=page_size)
    if not words:
        return page_w, [], [], []
    lines_by_idx = {}
    for x0, y0, x1, y1, text, line_idx in words:
        if (len(text.strip()) >= 3
                and (y1 - y0) > 1.8 * max(x1 - x0, 0.5)
                and (x1 < 0.12 * page_w or x0 > 0.88 * page_w)):
            continue
        lines_by_idx.setdefault(line_idx, []).append((x0, y0, x1, y1, text))
    raw_lines = []
    for members in lines_by_idx.values():
        line_text = ' '.join(m[4] for m in members).strip()
        if not line_text:
            continue
        lx0 = min(m[0] for m in members)
        ly0 = min(m[1] for m in members)
        lx1 = max(m[2] for m in members)
        ly1 = max(m[3] for m in members)
        raw_lines.append((line_text, lx0, ly0, ly1, lx1))
    raw_lines.sort(key=lambda item: ((item[2] + item[3]) / 2, item[1]))
    y_bands = []
    for line_text, lx0, ly0, ly1, lx1 in raw_lines:
        lh = max(ly1 - ly0, 1.0)
        is_head = bool(HEADING.fullmatch(line_text) or FALLBACK_HEADING.fullmatch(line_text))
        placed = False
        if not is_head:
            for band in reversed(y_bands):
                by0, by1, bitems = band
                bh = max(by1 - by0, 1.0)
                if min(by1, ly1) - max(by0, ly0) > 0.25 * min(bh, lh):
                    if (not any(HEADING.fullmatch(o[0]) or FALLBACK_HEADING.fullmatch(o[0]) for o in bitems)
                            and not any(min(lx1, o[4]) - max(lx0, o[1]) > 4.0 for o in bitems)):
                        bitems.append((line_text, lx0, ly0, ly1, lx1))
                        if 0.75 * bh <= lh <= 1.45 * bh:
                            band[0] = min(by0, ly0)
                            band[1] = max(by1, ly1)
                        placed = True
                        break
                if ly0 > by1 + 2.0:
                    break
        if not placed:
            y_bands.append([ly0, ly1, [(line_text, lx0, ly0, ly1, lx1)]])
    segments, prose_left_xs, prose_right_xs = [], [], []
    for band_idx, (_, _, bitems) in enumerate(y_bands):
        bitems.sort(key=lambda item: item[1])
        for line_text, lx0, ly0, ly1, lx1 in bitems:
            # OCR boxes are tight around the ink, so the bottom edge stands in for the baseline.
            segments.append((line_text, lx0, ly0, max(ly1 - ly0, 0.5), lx1, band_idx, ly1, max(ly1 - ly0, 0.5)))
            if len(line_text) >= 4 and any(c.isalpha() for c in line_text):
                prose_left_xs.append(lx0)
                prose_right_xs.append(lx1)
    return page_w, segments, prose_left_xs, prose_right_xs


def _extract_pdfium_pages_with_chunks(pdf, *, ocr_cache_dir=None, sha256=None, return_native_counts=False,
                                       column_alternatives=None):
    pages_segments, page_widths, prose_left_xs, prose_right_xs, native_counts = [], [], [], [], []
    alternate_segments = {} if column_alternatives is not None else None
    for page_idx in range(len(pdf.sizes)):
        width, segments, left_xs, right_xs = _extract_pdfium_page_segments(
            pdf, page_idx, column_alternatives=alternate_segments
        )
        native_segments = segments
        native_len = sum(len(s[0].strip()) for s in segments)
        native_counts.append(native_len)
        if ocr_cache_dir and sha256:
            if native_len < 40:
                ocr_w, ocr_segs, ocr_l, ocr_r = _ocr_page_segments(
                    ocr_cache_dir, sha256, page_idx, pdf.sizes[page_idx]
                )
                if ocr_segs:
                    width, segments, left_xs, right_xs = ocr_w, ocr_segs, ocr_l, ocr_r
            elif not any(HEADING.fullmatch(s[0].strip()) for s in segments):
                _, ocr_segs, _, _ = _ocr_page_segments(ocr_cache_dir, sha256, page_idx, pdf.sizes[page_idx])
                if ocr_segs:
                    extra = [s for s in ocr_segs
                             if HEADING.fullmatch(s[0].strip()) or FALLBACK_HEADING.fullmatch(s[0].strip())]
                    if extra:
                        next_band = max((s[5] for s in segments), default=-1) + 1
                        segments = list(segments)
                        for offset, seg in enumerate(extra):
                            segments.append((*seg[:5], next_band + offset, *seg[6:]))
        if alternate_segments is not None and segments is not native_segments:
            alternate_segments.pop(page_idx, None)
        page_widths.append(width)
        pages_segments.append(segments)
        prose_left_xs.extend(left_xs)
        prose_right_xs.extend(right_xs)

    stripped_ids = _detect_line_numbers(
        pages_segments, page_widths, prose_left_xs, prose_right_xs=prose_right_xs, top_down=True
    )
    pages, ignored, page_chunks = [], {}, []
    for page_idx, segments in enumerate(pages_segments):
        kept = []
        for seg_idx, seg in enumerate(segments):
            if (page_idx, seg_idx) in stripped_ids:
                ignored.setdefault(page_idx, set()).add((round(seg[1], 1), round(seg[2], 1)))
            else:
                kept.append(seg)
        pages.append(_order_pdfium_page_lines(kept, page_widths[page_idx]))
        page_chunks.append(kept)
        if alternate_segments and page_idx in alternate_segments:
            skip = ignored.get(page_idx, ())
            alternate = [s for s in alternate_segments.pop(page_idx)
                         if (round(s[1], 1), round(s[2], 1)) not in skip]
            column_alternatives[page_idx] = (_order_pdfium_page_lines(alternate, page_widths[page_idx]),
                                             alternate)
    if return_native_counts:
        return pages, ignored, page_chunks, native_counts
    return pages, ignored, page_chunks


def _extract_pages_with_chunks(reader, *, ocr_cache_dir=None, sha256=None):
    """Extract per-page text while stripping verified margin line numbers, returning geometry chunks too."""
    if _is_pdfium(reader):
        return _extract_pdfium_pages_with_chunks(reader, ocr_cache_dir=ocr_cache_dir, sha256=sha256)
    pages_raw, pages_chunks, page_widths, prose_xs = [], [], [], []
    for page in reader.pages:
        box = getattr(page, 'mediabox', None)
        width = float(getattr(box, 'width', getattr(box, 'right', 612.0))) if box is not None else 612.0
        page_widths.append(width)
        chunks = []

        def visit(text, cm, tm, font, size):
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            height = abs(size) * math.hypot(tm[2] * cm[0] + tm[3] * cm[2],
                                            tm[2] * cm[1] + tm[3] * cm[3])
            chunks.append((text, x, y, height))
            stripped = text.strip()
            if len(stripped) >= 4 and any(ch.isalpha() for ch in stripped):
                prose_xs.append(x)

        try:
            raw_text = page.extract_text(visitor_text=visit) or ''
        except TypeError:
            raw_text = page.extract_text() or ''
            chunks = []
        pages_raw.append(raw_text)
        pages_chunks.append(chunks if chunks else None)

    stripped_ids = _detect_line_numbers(pages_chunks, page_widths, prose_xs)
    if not stripped_ids:
        return pages_raw, {}, pages_chunks

    pages, ignored = [], {}
    for page_idx, chunks in enumerate(pages_chunks):
        if chunks is None:
            pages.append(pages_raw[page_idx])
            continue
        out = []
        for chunk_idx, (text, x, y, _) in enumerate(chunks):
            if (page_idx, chunk_idx) in stripped_ids:
                ignored.setdefault(page_idx, set()).add((round(x, 1), round(y, 1)))
                if '\n' in text:
                    out.append('\n' * text.count('\n'))
            else:
                out.append(text)
        pages.append(''.join(out))
    return pages, ignored, pages_chunks


def _extract_pages(reader):
    """Extract per-page text while stripping verified margin line numbers."""
    pages, ignored, _ = _extract_pages_with_chunks(reader)
    return pages, ignored


@pdf_locked
def _pdfium_page_text(pdf, index, left=None):
    with closing(pdf._doc[index]) as page, closing(page.get_textpage()) as text:
        if left is None:
            return text.get_text_bounded()
        frame = pdf.frame(index)
        x0, y0 = frame.to_pdf(left, 0)
        x1, y1 = frame.to_pdf(*pdf.sizes[index])
        return text.get_text_bounded(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _first_page_text(pdf):
    if _is_pdfium(pdf):
        width, segments, _, _ = _extract_pdfium_page_segments(pdf, 0)
        return _order_pdfium_page_lines(segments, width)
    return pdf.pages[0].extract_text() or ''
