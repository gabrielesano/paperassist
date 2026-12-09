"""Conservative, per-file bibliography extraction and citation counts."""

import json
import re
import threading
import unicodedata
from bisect import bisect_right
from collections import Counter
from functools import wraps
from pathlib import Path
from weakref import WeakValueDictionary

from paperassist import _ref_links
from paperassist._ref_entries import (AFTER_NAME, AUTHOR_ENTRY, AUTHOR_KEY, CITATION_END, CONTINUATION, ENDS_ENTRY,
                                      END_HEADING, END_START, ENTRY, ENTRY_LIKE, FALLBACK_HEADING, FLOAT,
                                      FULL_NAME_AUTHOR, HEADING, IBID, INITIALS_ENTRY, JOINED_ENTRIES,
                                      LETTERED_HEADING, MIN_LINES, ORG_DOTTED_YEAR, ORG_ENTRY, ORG_YEAR_ENTRY,
                                      OUTLIER, PAGE_LIST, PAREN_DOI, PARTICLE, ROMAN_ALIAS, SECOND_AUTHOR,
                                      SHORT_LINE, SPACE_ENTRY, TITLED_AUTHOR, YEAR, _BACKREF_END, _BARE_PAGE_NUMBER,
                                      _appendix_heading, _backreferenced_entries, _citation, _citation_end,
                                      _citation_name, _citation_year, _collect_numeric_markers,
                                      _continuation_page_lines, _continues, _ended, _entry_year, _expand_joined,
                                      _figure_page, _find_unheaded_author_list, _find_unheaded_bibliography, _fits,
                                      _full_name_ended, _full_name_start, _full_names_lead, _has_pub_cue,
                                      _initials_lead, _lettered_heading, _looks_like_entry, _mixed_initials_suffix,
                                      _name_start, _org_citation, _share, _split_entries, _trim_outliers)
from paperassist._ref_links import (STRUCTURAL_DESTINATION, _anchor_shift, _crosscheck_links_with_pdf,
                                    _dest_matches_ref, _destination_coordinates, _height_only_columns,
                                    _map_destinations, _pdfium_named_destinations, _recover_anchor_rows,
                                    _recover_printed_doi_links, _source_link_years)
from paperassist._ref_pdfium import (_attach_pdfium_accents, _chain_line_numbers, _column_gutter,
                                     _detect_line_numbers, _extract_pages, _extract_pages_with_chunks,
                                     _extract_pdfium_page_segments, _extract_pdfium_pages_with_chunks,
                                     _first_page_text, _format_pdfium_bands, _format_segment_tokens, _is_pdfium,
                                     _join_band_lines, _ocr_page_segments, _order_pdfium_page_lines,
                                     _pdfium_baseline, _pdfium_page_text, _valid_sup_prev, _weighted_median,
                                     pdf_locked, raw)
from paperassist.citation import (ARXIV_ID, DOI, INITIALS_FIRST_AUTHOR, arxiv_id, clean_text as _clean, describe,
                                  fold, has_surname, pdf_name, publication as _publication,
                                  reference_key as _normalize, squash, strip_arxiv_version, superscript_to_ascii,
                                  surnames)
from paperassist.library import Library, manual_fields, sync_manual_links
from paperassist.retrieval import identify

try:
    from paperassist.native.engine import Pdf
except ModuleNotFoundError:  # CLI import must stay usable when reader packages are absent
    Pdf = None

DESTINATION_VERSION = 9
EXTRACTION_VERSION = 25

_locks = WeakValueDictionary()
_locks_guard = threading.Lock()


def _synchronized(function):
    @wraps(function)
    def synchronized(library, *args, **kwargs):
        # Separate Library objects may share a database. Keep its JSON updates atomic.
        key = str(Path(library.db_path).resolve())
        with _locks_guard:
            lock = _locks.get(key)
            if lock is None:
                lock = _locks[key] = threading.RLock()
        with lock:
            return function(library, *args, **kwargs)
    return synchronized


def _find_heading(pages):
    """Locate the bibliography heading, tolerating trailing margin numbers when entries follow."""
    strict = [(i, m) for i, page in enumerate(pages) for m in HEADING.finditer(page)]
    if strict:
        if len(strict) > 1:
            # A contents entry or table heading may use the same title as the bibliography.
            for i, match in strict:
                following = [line for line in pages[i][match.end():].splitlines() if line.strip()][:16]
                if len(following) < 3 and i + 1 < len(pages):
                    following.extend(line for line in pages[i + 1].splitlines()[:16] if line.strip())
                entries, leading, _ = _split_entries(following, initials_first=True)
                if len(leading) <= 3 and (sum(_has_pub_cue(entry['raw']) for entry in entries) >= 2
                                          or sum(bool(YEAR.search(entry['raw'])) for entry in entries) >= 3):
                    return i, match
        return strict[0]
    for i, page in enumerate(pages):
        for m in FALLBACK_HEADING.finditer(page):
            following = [line.strip() for line in page[m.end():].splitlines() if line.strip()]
            if len(following) < 12 and i + 1 < len(pages):
                following.extend(line.strip() for line in pages[i + 1].splitlines() if line.strip())
            if sum(_looks_like_entry(line) for line in following[:12]) >= 2:
                return i, m
    return None


def _prepare_bibliography(pages, *, allow_unheaded=True):
    pages = [_clean(page) for page in pages]
    heading = _find_heading(pages)
    if heading is None and allow_unheaded:
        heading = _find_unheaded_bibliography(pages)
    return pages, heading


def _recover_pdfium_bibliography(pdf, page_chunks, prefix=()):
    start = len(prefix)
    pages, heading = _prepare_bibliography([_pdfium_page_text(pdf, i) for i in range(start, len(pdf.sizes))],
                                           allow_unheaded=False)
    pages = [*prefix, *pages]
    if heading is None:
        return pages, heading
    index, match = heading
    index += start
    heading = index, match
    chunks = page_chunks[index]
    anchors = [(x, y, height) for text, x, y, height, *_ in chunks if text.strip().casefold() == match[0].strip().casefold()]
    if len(anchors) == 1:
        left, y, height = anchors[0]
        # An acknowledgments sidebar can appear after the first entries in the PDF's text order.
        if any(x < left - 24 and min(y + height, top + h) > max(y, top)
               and text.lstrip().lower().startswith('acknowledg') for text, x, top, h, *_ in chunks):
            cropped = _clean(_pdfium_page_text(pdf, index, left - 5))
            if cropped_heading := HEADING.search(cropped):
                pages[index], heading = cropped, (index, cropped_heading)
    return pages, heading


def extract(pages):
    """Return detected references and occurrences; coverage is always partial."""
    pages, heading = _prepare_bibliography(pages)
    return _extract_references(pages, heading)


def _extract_references(pages, heading):
    if not heading:
        return []
    page_index, match = heading
    # Scanned two-column pages can print the left column of entries before the heading.
    above = pages[page_index][:match.start()].splitlines()
    top = len(above)
    if match.end() > match.start():
        while top and ENTRY_LIKE.search(above[top - 1]):
            top -= 1
    bibliography = [(page_index, line) for line in above[top:] + pages[page_index][match.end():].splitlines()]
    for i in range(page_index + 1, len(pages)):
        bibliography.extend((i, line) for line in _continuation_page_lines(pages[i]))
    first_lines = {}
    for index, (page, line) in enumerate(bibliography):
        if line.strip():
            first_lines.setdefault(page, index)
    running_headers = {re.sub(r'^\d+\s+|\s+\d+$', '', line.strip()).casefold()
                       for page in pages[:page_index] for line in page.splitlines()[:2]}
    lines = [line for _, line in bibliography]
    page_starts = set(first_lines.values())
    strict_heading = bool(HEADING.search(pages[page_index]) and match.end() > match.start())
    unheaded_authors = not match.group() and bool(AUTHOR_ENTRY.match(pages[page_index][match.start():].lstrip()))
    entries, leading, ending = _split_entries(lines, page_starts, running_headers, allow_acronyms=strict_heading,
                                              unheaded_authors=unheaded_authors)
    mixed = _mixed_initials_suffix(lines, entries, ending, page_starts, running_headers, strict_heading)
    if mixed:
        entries, leading, ending = mixed
    elif _initials_lead(lines, entries):
        entries, leading, ending = _split_entries(lines, page_starts, running_headers, leading_initials=True)
    elif not entries:
        entries, leading, ending = _split_entries(lines, page_starts, running_headers, initials_first=True)
    if _full_names_lead(lines, entries):
        entries, leading, ending = _split_entries(lines, page_starts, running_headers, full_names=True)
    if strict_heading and (not entries or all(e.get('org') for e in entries)):
        org_only, org_lead, org_end = _split_entries(lines, page_starts, running_headers, org_entries=True)
        if len(org_only) > len(entries):
            entries, leading, ending = org_only, org_lead, org_end
    # A sequence of explicit keys gives both more reliable boundaries and the years used in the body.
    first = next((i for i, line in enumerate(lines) if line.strip()), None)
    if strict_heading and first is not None and AUTHOR_KEY.match(lines[first].strip()):
        keyed_entries = []
        keyed_end = None
        for line_index in range(first, len(lines)):
            line = lines[line_index].strip()
            if END_HEADING.fullmatch(line) or END_START.match(line):
                keyed_end = line_index
                break
            if key := AUTHOR_KEY.match(line):
                keyed_entries.append({'label': key['author'], 'citation_year': key['year'],
                                      'printed_key': key[0].strip(), 'raw': line[key.end():]})
            elif line and not _BARE_PAGE_NUMBER.fullmatch(line) and line.casefold() not in running_headers:
                keyed_entries[-1]['raw'] += ' ' + line
        if len({entry['printed_key'] for entry in keyed_entries}) >= 2:
            entries, leading, ending = keyed_entries, lines[:first], keyed_end
    marked = _backreferenced_entries(bibliography[:ending], pages[:page_index]) if strict_heading else None
    if marked:
        entries, leading = marked, []
    elif entries and not entries[0].get('printed_key'):
        _trim_outliers(entries)
    if unheaded_authors:
        entries = [e for e in entries if YEAR.search(e['raw']) and _has_pub_cue(e['raw'])]
    # In two-column layouts a mid-page heading can precede the rest of the body text.
    body = pages[:page_index] + ['\n'.join([*above[:top], *leading])]
    body.extend('' for _ in pages[page_index + 1:])
    if ending is not None and _appendix_heading(bibliography[ending][1]):
        ending_page = bibliography[ending][0]
        body[ending_page] += '\n' + '\n'.join(line for page, line in bibliography[ending:] if page == ending_page)
        body[ending_page + 1:] = pages[ending_page + 1:]
    body_text = '\n'.join(body)
    page_starts, offset = [], 0
    for text in body:
        page_starts.append(offset)
        offset += len(text) + 1
    numeric_labels = {int(entry['label']) for entry in entries if entry['label'].isdigit()}
    numeric_markers = _collect_numeric_markers(body_text, numeric_labels)
    found = []
    for index, entry in enumerate(entries):
        raw_entry = entry['raw']
        if doi_match := PAREN_DOI.search(raw_entry):
            doi = doi_match[1].replace(' ', '')
        else:
            doi_match = DOI.search(raw_entry)
            doi = doi_match.group().rstrip('.,;') if doi_match else ''
        if entry.get('printed_key'):
            author, org_lead = entry['label'], ''
            year = YEAR.search(raw_entry) or YEAR.search(entry['citation_year'])
        elif entry.get('lead_org'):
            author, lead = None, False
            publication = re.sub(r'\[Online;\s*accessed\b[^\]]*\]', '', raw_entry, flags=re.I)
            year = _entry_year(publication, True)
            org_lead = entry['label']
        elif entry.get('full_name'):
            author, lead = entry['label'], True
            year = _entry_year(raw_entry, True)
            org_lead = ''
        else:
            author = AUTHOR_ENTRY.match(raw_entry) or INITIALS_ENTRY.match(raw_entry)
            lead = not author and not entry['label'].isdigit() and INITIALS_FIRST_AUTHOR.match(raw_entry)
            author = author or lead
            year = YEAR.search(entry.pop('_publication_year', '')) or _entry_year(raw_entry, lead)
            org_lead = entry['label'] if entry.get('org') and not author else ''
        year_text = re.sub(r'\s', '', year.group()) if year else ''
        surname = org_lead or (author if entry.get('full_name') or entry.get('printed_key')
                               else re.sub(r'\b([A-Z])\s(?=[a-z]{2})', r'\1', author.group(1)) if author else '')
        numeric = entry['label'].isdigit()
        if not numeric and surname and year:
            entry['label'] = f'{surname} {entry.get("citation_year", year_text)}'
        if numeric:
            matches = numeric_markers.get(int(entry['label']), [])
        elif org_lead and year:
            pattern = _org_citation(org_lead, year_text)
            matches = [(m, False) for m in pattern.finditer(body_text)]
        elif author and year:
            pattern = _citation(surname, entry.get('citation_year', year_text), surnames(raw_entry))
            matches = [(m, False) for m in pattern.finditer(body_text)
                       if not AFTER_NAME.search(body_text[max(0, m.start() - 30):m.start()])]
        else:
            matches = []
        if alias := entry.get('printed_alias'):
            matches.extend((m, False) for m in re.finditer(rf'\b[Pp]aper\s+{alias}\b', body_text))
        found.append([(bisect_right(page_starts, m.start()), m, is_sup) for m, is_sup in matches
                      if bisect_right(page_starts, m.end() - 1) - bisect_right(page_starts, m.start()) <= 1])
        entry.update(id=str(index), title=raw_entry, authors=surname,
                     year=year_text, doi=doi,
                     count_status='partial', local_document_id=None)
    homonyms = {}
    for i, entry in enumerate(entries):
        if not entry['label'].isdigit():
            homonyms.setdefault(entry['label'].lower(), []).append(i)
    ambiguous = set()
    for members in homonyms.values():
        if len(members) > 1:
            owned, unclear = _share([entries[i] for i in members],
                                    [[(page, m) for page, m, _ in found[i]] for i in members])
            for i, hits in zip(members, owned):
                found[i] = [(page, m, False) for page, m in hits]
            ambiguous.update(members[j] for j in unclear)
    for i, entry in enumerate(entries):
        entry['occurrences'] = []
        for page, m, is_sup in found[i]:
            marker_text = superscript_to_ascii(m.group()) if is_sup else m.group()
            occurrence = {'page': page, 'context': body_text[max(0, m.start()-60):m.end()+60], 'marker': marker_text}
            last = bisect_right(page_starts, m.end() - 1)
            if last > page:
                parts = []
                for number in range(page, last + 1):
                    start = max(m.start() - page_starts[number - 1], 0)
                    end = min(m.end() - page_starts[number - 1], len(body[number - 1]))
                    marker = body[number - 1][start:end].strip()
                    ordinal = body[number - 1][:start].casefold().count(marker.casefold()) if marker else 0
                    parts.append({'page': number, 'marker': marker, 'ordinal': ordinal})
                occurrence['marker_parts'] = parts
            entry['occurrences'].append(occurrence)
        entry['citation_count'] = len(entry['occurrences'])
        if i in ambiguous:
            entry.update(citation_count=None, count_status='ambiguous', occurrences=[])
    return entries


def _ocr_context(library, document_id):
    data_dir = getattr(library, 'data_dir', None)
    if not data_dir:
        return None, None, None
    try:
        doc = library.get_document(document_id)
        pdf_path = Path(library.get_path(document_id, annotated=False))
    except (AttributeError, KeyError, FileNotFoundError, OSError, TypeError):
        return None, None, None
    sha256 = (doc or {}).get('sha256')
    if not sha256 or not pdf_path.is_file():
        return None, None, None
    return pdf_path, sha256, Path(data_dir) / 'cache' / 'ocr'


def _recover_ocr_bibliography(pdf, pdf_path, sha256, ocr_cache_dir, pages, native_counts):
    """Run bounded local OCR on trailing scanned or heading-less bibliography pages."""
    from paperassist import ocr
    recognized = False
    sparse = [i for i, n in enumerate(native_counts) if n < 40 and not ocr.has_sidecar_page(ocr_cache_dir, sha256, i)]
    working_pages = list(pages)
    tail_sparse = sparse[-8:]
    for end in range(len(tail_sparse), 0, -3):
        batch = tail_sparse[max(0, end - 3):end]
        summary = ocr.recognize_pages(pdf_path, ocr_cache_dir, sha256, batch)
        if summary.get('pages_recognized', 0) > 0:
            recognized = True
        if summary.get('status') not in ('completed', 'empty'):
            break
        for page_idx in batch:
            width, segs, _, _ = _ocr_page_segments(ocr_cache_dir, sha256, page_idx, pdf.sizes[page_idx])
            if segs:
                working_pages[page_idx] = _clean(_order_pdfium_page_lines(segs, width))
        if _find_heading(working_pages) or _find_unheaded_bibliography(working_pages):
            return recognized
    if not _find_heading(working_pages) and not _find_unheaded_bibliography(working_pages):
        # Incomplete text layers may omit only the printed References heading above native entries.
        candidates = [
            i for i, n in enumerate(native_counts)
            if n >= 40 and not ocr.has_sidecar_page(ocr_cache_dir, sha256, i)
            and sum(bool(AUTHOR_ENTRY.match(ln.strip()) or INITIALS_ENTRY.match(ln.strip())
                         or ENTRY_LIKE.search(ln.strip())) for ln in working_pages[i].splitlines()) >= 5
        ]
        if candidates:
            summary = ocr.recognize_pages(pdf_path, ocr_cache_dir, sha256, candidates[-3:])
            if summary.get('pages_recognized', 0) > 0:
                recognized = True
    return recognized


def _has_uncached_ocr_candidates(ocr_cache_dir, sha256, pages, native_counts):
    from paperassist import ocr
    if not ocr_cache_dir or not sha256:
        return False
    for i, n in enumerate(native_counts):
        if ocr.has_sidecar_page(ocr_cache_dir, sha256, i):
            continue
        if n < 40:
            return True
        if sum(bool(AUTHOR_ENTRY.match(ln.strip()) or INITIALS_ENTRY.match(ln.strip())
                    or ENTRY_LIKE.search(ln.strip())) for ln in pages[i].splitlines()) >= 5:
            return True
    return False


def analyze(library, document_id, *, resolve=True, allow_ocr=True):
    coverage = {}
    refs = _analyze_pdf(library, document_id, allow_ocr=allow_ocr, coverage=coverage)
    return _store_analysis(library, document_id, refs, resolve=resolve, **coverage)


def _find_bibliography_heading(pdf, pages, page_chunks):
    pages, heading = _prepare_bibliography(pages, allow_unheaded=False)
    if heading is None and _is_pdfium(pdf):
        rec_pages, rec_heading = _recover_pdfium_bibliography(pdf, page_chunks)
        if rec_heading is not None:
            pages, heading = rec_pages, rec_heading
    if heading is None:
        heading = _find_unheaded_bibliography(pages)
    return pages, heading


def _bibliography_keys(refs):
    if refs and all(ref['label'].isdigit() for ref in refs):
        # Running page numbers and wrapped years can look like labels far outside a list.
        return {('number', int(ref['label'])) for ref in refs if 0 < int(ref['label']) <= 2 * len(refs)}
    keys = set()
    for ref in refs:
        if pub := _publication(ref['raw'], ref['year']):
            keys.add(('publication', *pub))
        elif ref['doi']:
            keys.add(('doi', ref['doi'].casefold().rstrip(')')))
        elif ref['authors'] and ref['year'] and _has_pub_cue(ref['raw']):
            keys.add(('author', fold(ref['authors']), ref['year']))
    return keys


def _better_bibliography(current, candidate):
    if len(candidate) < len(current):
        return False
    if candidate and all(r.get('printed_key') for r in candidate):
        old_keys = {r['printed_key'] for r in current if r.get('printed_key')}
        if old_keys < {r['printed_key'] for r in candidate}:
            return True
    if current and [r['label'] for r in current] == [r['label'] for r in candidate] and all(
            r['label'].isdigit() for r in current):
        starts = [{r['label'] for r in rows if INITIALS_FIRST_AUTHOR.match(r['raw'])} for rows in (current, candidate)]
        if starts[0] <= starts[1] and len(starts[1] - starts[0]) >= 2:
            return True
    if len(candidate) == len(current):
        # A detached initial can become a false one-letter surname in visual text order.
        corrected = [(a, b) for a, b in zip(current, candidate) if a['label'] != b['label']]
        if corrected and all(re.fullmatch(r'[A-Z](?: [A-Z])*', a['authors']) and len(b['authors']) > 1
                             and a['year'] == b['year'] and a['doi'] == b['doi']
                             and a['raw'][-40:] == b['raw'][-40:] for a, b in corrected):
            return True
    kept, recovered = _bibliography_keys(current), _bibliography_keys(candidate)
    if len(kept - recovered) > max(1, len(kept) // 5) or len(recovered) < len(kept):
        return False
    if current and kept == recovered and len(current) == len(candidate):
        # Column interleaving can move a detached accent onto a different row's lead author.
        changed = [(a, b) for a, b in zip(current, candidate) if a['label'] != b['label']]
        if changed and all(a['year'] == b['year'] and fold(a['authors']) == fold(b['authors'])
                           and any(unicodedata.combining(ch) for ch in unicodedata.normalize('NFC', a['authors']))
                           and not any(unicodedata.combining(ch) for ch in unicodedata.normalize('NFC', b['authors']))
                           for a, b in changed):
            return True
    if len(recovered) > len(kept):
        return True
    # A damaged journal abbreviation can mask a separately recovered citation in the key count.
    if len(candidate) > len(current):
        before, after = (
            {(fold(ref['authors']), ref['year']) for ref in refs if ref['authors'] and ref['year']}
            for refs in (current, candidate)
        )
        return len(after) > len(before)
    return False


def _restore_entry_word_order(refs, flow_refs, page_chunks, sizes, start):
    """Use PDF text order when a split visual line misplaced words within the same entry."""
    flow_by_label = {}
    for ref in flow_refs:
        flow_by_label.setdefault(ref['label'], []).append(ref)
    pairs = []
    for ref in refs:
        matches = flow_by_label.get(ref['label'], [])
        if len(matches) == 1 and (flow_raw := matches[0]['raw']) != ref['raw']:
            if sorted(flow_raw.split()) == sorted(ref['raw'].split()):
                pairs.append((ref, flow_raw))
    if not pairs:
        return
    for page in range(start, len(page_chunks)):
        rows = {}
        for text, x, _, _, _, band, baseline, _ in page_chunks[page]:
            rows.setdefault((round(baseline, 1), x >= sizes[page][0] / 2), []).append((x, text, band))
        for spans in rows.values():
            if len({band for _, _, band in spans}) < 2:
                continue
            printed = squash(' '.join(t for _, t, _ in sorted(spans)))
            for ref, flow_raw in pairs:
                if len(printed) >= 20 and squash(flow_raw).startswith(printed) and not squash(ref['raw']).startswith(printed):
                    ref['_previous_raw'] = ref['raw']
                    ref['raw'] = ref['title'] = flow_raw


def _compare_pdfium_bibliographies(pdf, pages, heading, refs, page_chunks, column_alternatives):
    start, visual_match = heading
    changed = {i: version for i, version in column_alternatives.items() if i >= start}
    if changed:
        columns = [_clean(changed[i][0]) if i in changed else page for i, page in enumerate(pages)]
        if column_heading := _find_heading(columns[start:]):
            column_heading = column_heading[0] + start, column_heading[1]
            candidate = _extract_references(columns, column_heading)
            if _better_bibliography(refs, candidate):
                refs, heading = candidate, column_heading
                page_chunks = [changed[i][1] if i in changed else chunks
                               for i, chunks in enumerate(page_chunks)]
    # Visual bands can interleave columns even when the heading itself remains intact.
    flow, flow_heading = _recover_pdfium_bibliography(pdf, page_chunks, pages[:start])
    if flow_heading is None and start + 1 < len(pages):
        flow[start] = pages[start]
        flow_heading = start, visual_match
    candidate = _extract_references(flow, flow_heading)
    if _better_bibliography(refs, candidate):
        refs, heading = candidate, flow_heading
    # Destination rows need the column split even when the split text added no entries.
    page_chunks = [changed[i][1] if i in changed else chunks for i, chunks in enumerate(page_chunks)]
    if refs is not candidate:
        _restore_entry_word_order(refs, candidate, page_chunks, pdf.sizes, start)
    return refs, heading, page_chunks


def _analyze_pdf(library, document_id, refs=None, *, allow_ocr=True, coverage=None):
    data, _ = library.read_pdf(document_id, annotated=False)
    pdf_path, sha256, ocr_cache_dir = _ocr_context(library, document_id)
    pdf = Pdf(data, sha256=sha256, ocr_cache_dir=ocr_cache_dir) if (sha256 and ocr_cache_dir) else Pdf(data)
    try:
        column_alternatives = {}
        if _is_pdfium(pdf):
            pages, ignored, page_chunks, native_counts = _extract_pdfium_pages_with_chunks(
                pdf, ocr_cache_dir=ocr_cache_dir, sha256=sha256, return_native_counts=True,
                column_alternatives=column_alternatives if refs is None else None
            )
        else:
            pages, ignored, page_chunks = _extract_pages_with_chunks(pdf)
            native_counts = []
        pages, heading = _find_bibliography_heading(pdf, pages, page_chunks)
        extracted = _extract_references(pages, heading) if refs is None else refs
        if (refs is None and len(extracted) > 1 and heading is not None
                and heading[1].group() and _is_pdfium(pdf)):
            extracted, heading, page_chunks = _compare_pdfium_bibliographies(
                pdf, pages, heading, extracted, page_chunks, column_alternatives
            )
        if allow_ocr and refs is None and not extracted and pdf_path and sha256 and ocr_cache_dir and _is_pdfium(pdf):
            if _recover_ocr_bibliography(pdf, pdf_path, sha256, ocr_cache_dir, pages, native_counts):
                pages, ignored, page_chunks = _extract_pdfium_pages_with_chunks(
                    pdf, ocr_cache_dir=ocr_cache_dir, sha256=sha256
                )
                pages, heading = _find_bibliography_heading(pdf, pages, page_chunks)
                extracted = _extract_references(pages, heading)
        if coverage is not None and pdf_path and sha256 and ocr_cache_dir and native_counts:
            from paperassist import ocr
            if not allow_ocr and not extracted:
                coverage['ocr_pending'] = _has_uncached_ocr_candidates(ocr_cache_dir, sha256, pages, native_counts)
            body = native_counts[:heading[0]] if heading else native_counts
            if body and sum(n < 40 for n in body) * 2 >= len(body):
                coverage['body_ocr_pending'] = any(n < 40 and not ocr.has_sidecar_page(ocr_cache_dir, sha256, i)
                                                   for i, n in enumerate(body))
        refs = extracted
        _map_destinations(pdf, heading, refs, ignored, page_chunks=page_chunks)
        _crosscheck_links(pdf, heading, refs)
        return refs
    finally:
        pdf.close()


def _entry_anchor(ref, raw_entry):
    from paperassist.citations import bibliography_destination
    names = [name for name in ref.get('destinations', ()) if bibliography_destination(name)]
    return (raw_entry[:32], names[0]) if len(raw_entry) >= 32 and len(names) == 1 else None


def _catalog_documents(library):
    if type(library).list_documents is Library.list_documents and hasattr(library, 'list_resolution_documents'):
        return library.list_resolution_documents()
    return library.list_documents()


@_synchronized
def _store_analysis(library, document_id, refs, *, resolve=True, ocr_pending=False, body_ocr_pending=False):
    # Extraction can be slow; merge the latest user changes only after it finishes.
    previous_payload = _load(library, document_id)
    previous = previous_payload.get('references', [])
    reserved = {str(old['id']) for old in previous if 'id' in old}
    next_id = max(previous_payload.get('next_reference_id', 0),
                  max((int(value) for value in reserved if value.isdigit()), default=-1) + 1)
    entries = [(ref, _normalize(ref['raw'])) for ref in refs]
    previous_entries = [(old, _normalize(old['raw'])) for old in previous]
    # When a backreference restores the rest of a truncated entry, the printed opening
    # and its unique PDF citation destination still identify the same saved work.
    anchored = {}
    if previous_entries and any(_BACKREF_END.search(ref['raw']) for ref, _ in entries):
        counts = Counter(_entry_anchor(ref, raw_entry) for ref, raw_entry in entries)
        for old, raw_entry in previous_entries:
            if 'id' in old and (key := _entry_anchor(old, raw_entry)) and counts[key] == 1:
                anchored.setdefault(key, []).append(old)
    retained = {}
    for ref, raw_entry in entries:
        previous_raw = _normalize(ref.pop('_previous_raw', ''))
        matches = [old for old, old_raw in previous_entries if 'id' in old and str(old['id']) not in retained
                   and (raw_entry == old_raw or (previous_raw and previous_raw == old_raw) or
                        (str(ref['label']).isdigit() and ref['label'] == old.get('label')
                         and min(len(raw_entry), len(old_raw)) >= 20
                         and (raw_entry.startswith(old_raw) or old_raw.startswith(raw_entry))))]
        if not matches and anchored and _BACKREF_END.search(ref['raw']):
            matches = [old for old in anchored.get(_entry_anchor(ref, raw_entry), ()) if str(old['id']) not in retained]
        if len(matches) == 1:
            ref['id'] = str(matches[0]['id'])
            retained[ref['id']] = matches[0]
        else:
            # Never reuse removed IDs: a download may still hold an older selection.
            ref['id'] = str(next_id)
            next_id += 1
    preserved = [(old, raw_entry) for old, raw_entry in previous_entries
                 if old.get('manual_link') or old.get('retrieval') or old.get('identity')]
    claimed = set()
    for ref, raw_entry in entries:
        matches = []
        for i, (old, old_raw) in enumerate(preserved):
            old_id = str(old['id']) if 'id' in old else None
            if i in claimed or (old_id in retained and ref['id'] != old_id):
                continue
            if (old_raw == raw_entry and raw_entry) or retained.get(ref['id']) is old:
                matches.append(i)
                continue
            # An older parser may have merged the next entry into this one.
            if (len(raw_entry) >= 12 and old_raw.startswith(raw_entry) and old.get('year') == ref.get('year')
                    and old.get('authors') and _normalize(ref.get('authors', '')).startswith(_normalize(old['authors']))
                    and sum(old_raw.startswith(text) for _, text in entries) == 1):
                matches.append(i)
        old = preserved[matches[0]][0] if len(matches) == 1 else {}
        if old:
            claimed.add(matches[0])
            if 'id' in old:
                ref['id'] = str(old['id'])
                retained[ref['id']] = old
        if state := old.get('retrieval'):
            ref['retrieval'], ref['status'] = state, state['status']
        if identity := old.get('identity'):
            ref['identity'], ref['doi'] = identity, ref['doi'] or identity['doi']
        linked = (old.get('manual_target_id') or old.get('local_document_id')) if old.get('manual_link') else None
        if linked:
            ref['local_document_id'], ref['manual_link'] = linked, True
    for i, (old, _) in enumerate(preserved):
        if i not in claimed:
            reference_id = str(old['id']) if 'id' in old else str(next_id)
            next_id += 'id' not in old
            refs.append({**old, 'id': reference_id, 'destinations': [], 'occurrences': [],
                         'citation_count': None, 'count_status': 'ambiguous', 'legacy': True,
                         'status': 'Previous reference — verify link'})
    payload = {'references': sorted(refs, key=lambda r: -(r['citation_count'] if r['citation_count'] is not None else -1)), 'status': 'partial', 'destination_version': DESTINATION_VERSION, 'extraction_version': EXTRACTION_VERSION,
               'next_reference_id': next_id,
               'message': 'Detected citations only; bibliography and counts may be incomplete.'}
    if body_ocr_pending:
        payload['body_ocr_pending'] = True
    if ocr_pending:
        payload['ocr_pending'] = True
    _save(library, document_id, payload)
    return _resolve(library, document_id, payload, _catalog_documents(library)) if resolve else payload


def crosscheck_links(data, pages, refs):
    """Reconcile link and text events by position, retaining ambiguous counts as unknown."""
    _, heading = _prepare_bibliography(pages)
    _crosscheck_links(data, heading, refs)


def _crosscheck_links(data, heading, refs):
    _ref_links._crosscheck_links_with_pdf(data, heading, refs, pdf_cls=Pdf)


def map_destinations(reader, pages, refs, _ignored=None):
    """Match the nearest bibliography row; unrecognized or ambiguous rows stay unmapped."""
    _ref_links.map_destinations(reader, pages, refs, _ignored, prepare_bibliography=_prepare_bibliography)


def _prepare_documents(documents, source_id):
    """Precompute per-document tokens once per resolution pass instead of per reference."""
    source = str(source_id)
    prepared = []
    for document in documents:
        if str(document['id']) == source:
            continue
        title_words = frozenset(w for w in re.findall(r'[a-z0-9]+', (document.get('title') or '').lower()) if len(w) > 3)
        doc_authors = fold(document.get('authors') or '')
        years = frozenset(int(value) for value in document.get('metadata', {}).get('candidates', {}).get('year', []))
        prepared.append((document, title_words, doc_authors, years, str(document.get('year') or ''),
                         {'id': document['id'], 'title': document.get('title'),
                          'authors': document.get('authors'), 'year': document.get('year')}))
    return prepared


def _local_candidates(ref, prepared, evidence=None):
    raw_words = frozenset(re.findall(r'[a-z0-9]+', ref['raw'].lower()))
    names = list(dict.fromkeys(fold(name) for name in surnames(ref['raw'])))
    author = fold(ref.get('authors', ''))
    year = (ref.get('year') or '')[:4]
    patterns = {name: re.compile(r'(?<!\w)' + re.escape(name) + r'(?!\w)')
                for name in (*names, *([author] if author else [])) if name}
    candidates = []
    for document, title_words, doc_authors, years, year_str, summary in prepared:
        if year and year_str not in ('', year):
            continue
        def position(name):
            if not name or name not in doc_authors:
                return None
            match = patterns[name].search(doc_authors)
            return match.start() if match else None
        author_pos = position(author) if author else None
        if author and doc_authors and author_pos is None:
            continue
        title_match = len(title_words) >= 3 and len(title_words & raw_words) / len(title_words) >= .8
        if not title_match:
            if not (author and author_pos is not None):
                continue
            positions = [pos for name in names if (pos := position(name)) is not None]
            if len(positions) < 2 or positions != sorted(positions):
                continue
        if has_conflict(ref, document, evidence(document) if evidence else None):
            continue
        # A paper almost always prints its own year on the first page.
        if years and year and not any(abs(value - int(year)) <= 1 for value in years):
            continue
        candidates.append(((bool(author) and author_pos == 0, int(year or 0) in years), summary))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    return [candidate for _, candidate in candidates[:5]]


def local_candidates(ref, documents, source_id, evidence=None):
    """Suggest possible matches without silently merging different works.

    `evidence` maps a document to its publication evidence; a document whose own
    journal, volume, page or year contradicts the reference is never suggested.
    """
    return _local_candidates(ref, _prepare_documents(documents, source_id), evidence)


def has_conflict(ref, document, evidence):
    """Short reason why the document cannot be the cited work, or '' when none is known."""
    cited = _publication(ref['raw'], ref.get('year', ''))
    found = (evidence or {}).get('publication')
    if cited and found and (cited[:3] != found[:3] or abs(int(cited[3]) - int(found[3])) > 1):
        return f'Linked PDF is {describe(found)}; reference is {describe(cited)}'
    doi, own = (ref.get('doi') or '').lower(), (document.get('doi') or '').lower()
    if doi and own and doi != own:
        return f'Linked PDF has DOI {own}; reference has DOI {doi}'
    year = (ref.get('year') or '')[:4]
    if year and document.get('year') and abs(int(document['year']) - int(year)) > 1:
        return f'Linked PDF is from {document["year"]}; reference is from {year}'
    return ''


def _save(library, document_id, payload):
    with library._connect() as db:
        db.execute('INSERT OR REPLACE INTO reference_analyses VALUES (?, ?)', (str(document_id), json.dumps(payload)))
        sync_manual_links(db, str(document_id), payload.get('references', []))


def _load(library, document_id):
    with library._connect() as db:
        row = db.execute('SELECT payload FROM reference_analyses WHERE source_id = ?', (str(document_id),)).fetchone()
    if not row:
        return {'references': [], 'status': 'not_analyzed'}
    return json.loads(row[0])


def _available(library, document):
    if type(library).get_path is Library.get_path:
        return library.has_pdf(document)
    try:
        library.get_path(document['id'])
        return True
    except (KeyError, FileNotFoundError, OSError):
        return False


def _publication_evidence(library, document):
    sha = document.get('sha256')
    if not sha:
        return None
    with library._connect() as db:
        row = db.execute('SELECT payload FROM publication_evidence_v4 WHERE sha = ?', (sha,)).fetchone()
        if row:
            return json.loads(row[0])
        try:
            data, _ = library.read_pdf(document['id'], annotated=False)
            pdf = Pdf(data)
            try:
                text = _first_page_text(pdf)
            finally:
                pdf.close()
            lines = text.splitlines()
            evidence = {'publication': _publication('\n'.join(lines[:6])), 'lines': lines[:15]}
        except Exception:
            return None
        db.execute('INSERT OR REPLACE INTO publication_evidence_v4 VALUES (?, ?)', (sha, json.dumps(evidence)))
        return evidence


def _load_evidence_batch(library, documents):
    shas = list({d['sha256'] for d in documents if d.get('sha256')})
    cached = {}
    if not shas:
        return cached
    with library._connect() as db:
        for start in range(0, len(shas), 900):
            chunk = shas[start:start + 900]
            placeholders = ','.join('?' * len(chunk))
            for sha, raw_payload in db.execute(f'SELECT sha, payload FROM publication_evidence_v4 WHERE sha IN ({placeholders})', chunk):
                cached[sha] = json.loads(raw_payload)
    return cached


def _resolve(library, document_id, payload, documents):
    source = str(document_id)
    with library._connect() as db:
        rows = db.execute('SELECT raw_key, target_id FROM reference_manual_links WHERE source_id != ?', (source,)).fetchall()
    shared = {}
    for raw_key, target_id in rows:
        shared.setdefault(raw_key, set()).add(target_id)
    available = {str(d['id']): d for d in documents if _available(library, d)}
    possible = [d for key, d in available.items() if key != source]
    possible_by_id = {str(d['id']): d for d in possible}
    by_doi = {}
    by_first_page_doi = {}
    by_arxiv = {}
    by_first_page_arxiv = {}
    by_bibcode = {}
    folded_authors = {}
    manual_authors = {}
    for d in possible:
        doi = (d.get('doi') or '').lower()
        if doi:
            by_doi.setdefault(doi, []).append(d)
        meta = d.get('metadata') or {}
        candidates = meta.get('candidates') or {}
        for printed_doi in {value.lower() for value in candidates.get('doi', [])}:
            by_first_page_doi.setdefault(printed_doi, []).append(d)
        verified = meta.get('verified') or {}
        doc_arxiv_ids = set()
        if aid := strip_arxiv_version(verified.get('arxiv_id') or ''):
            if ARXIV_ID.fullmatch(aid):
                doc_arxiv_ids.add(aid)
        if doi.startswith('10.48550/arxiv.'):
            aid = strip_arxiv_version(doi.removeprefix('10.48550/arxiv.'))
            if ARXIV_ID.fullmatch(aid):
                doc_arxiv_ids.add(aid)
        for aid in doc_arxiv_ids:
            by_arxiv.setdefault(aid, []).append(d)
        for printed_arxiv in {strip_arxiv_version(value) for value in candidates.get('arxiv', [])}:
            if ARXIV_ID.fullmatch(printed_arxiv):
                by_first_page_arxiv.setdefault(printed_arxiv, []).append(d)
        if bib := str(verified.get('bibcode') or '').strip().lower():
            by_bibcode.setdefault(bib, []).append(d)
        folded_authors[d['id']] = fold(d.get('authors') or '')
        manual_authors[d['id']] = 'authors' in manual_fields(d)

    evidence_by_sha = _load_evidence_batch(library, documents)
    evidence_cache = {}

    def evidence_for(d):
        if d['id'] not in evidence_cache:
            sha = d.get('sha256')
            found = evidence_by_sha[sha] if sha and sha in evidence_by_sha else _publication_evidence(library, d)
            # PDFs without a printed journal header (preprints) keep the verified citation.
            verified = (d.get('metadata', {}).get('verified') or {}).get('publication')
            if verified and not (found and found['publication']):
                found = {'lines': (found or {}).get('lines', []), 'publication': verified}
            evidence_cache[d['id']] = found
        return evidence_cache[d['id']]

    by_publication = None
    prepared = _prepare_documents(documents, document_id)

    for ref in payload['references']:
        ref['local_candidates'] = _local_candidates(ref, prepared, evidence_for)
        for key in ('local_match', 'local_missing', 'local_invalid', 'local_conflict'):
            ref.pop(key, None)
        if ref.get('manual_link'):
            target = ref.get('manual_target_id') or ref.get('local_document_id')
            ref['manual_target_id'] = target
            ref['local_invalid'] = str(target) == source
            ref['local_document_id'] = target if str(target) in available and not ref['local_invalid'] else None
            ref['local_missing'] = str(target) not in available and not ref['local_invalid']
            ref['local_match'] = 'manual'
            if ref['local_document_id'] and (reason := has_conflict(ref, available[str(target)], evidence_for(available[str(target)]))):
                ref['local_conflict'] = reason  # flagged for review; the user's link is kept
            continue
        ref['local_document_id'] = None
        ref_doi = (ref.get('doi') or '').lower()
        matches = by_doi.get(ref_doi, []) if ref_doi else []
        reason = 'doi'
        if not matches and ref_doi:
            matches = [d for d in by_first_page_doi.get(ref_doi, []) if _first_page_doi(ref, d, evidence_for)]
            reason = 'first_page_doi'
        if not matches and (ref_arxiv := strip_arxiv_version(arxiv_id(ref))) and ARXIV_ID.fullmatch(ref_arxiv):
            matches = by_arxiv.get(ref_arxiv, [])
            reason = 'arxiv'
            if not matches:
                matches = [d for d in by_first_page_arxiv.get(ref_arxiv, []) if _first_page_arxiv(ref, d, ref_arxiv, evidence_for)]
                reason = 'first_page_arxiv'
        if not matches and (ref_bib := str((ref.get('identity') or {}).get('bibcode') or '').strip().lower()):
            matches = by_bibcode.get(ref_bib, [])
            reason = 'bibcode'
        if not matches:
            targets = shared.get(_normalize(ref['raw']), set())
            matches = [possible_by_id[t] for t in targets if t in possible_by_id] if len(targets) == 1 else []
            reason = 'shared_manual'
        else:
            targets = set()
        if not matches and len(targets) <= 1 and (fingerprint := _publication(ref['raw'], ref.get('year', ''))):
            author = fold(ref.get('authors', ''))
            matches = []
            if author:
                if by_publication is None:
                    by_publication = {}
                    for d in possible:
                        ev = evidence_for(d)
                        if ev and ev.get('publication'):
                            by_publication.setdefault(tuple(ev['publication']), []).append((d, ev))
                author_word = re.compile(r'(?<!\w)' + re.escape(author) + r'(?!\w)')
                first_author = re.compile(r'^\s*(?:[A-Z]\.\s*)+' + re.escape(author) + r'(?![^\W\d_])', re.I)
                for d, evidence in by_publication.get(tuple(fingerprint), ()):
                    authors = folded_authors[d['id']]
                    in_metadata = author in authors and bool(author_word.search(authors))
                    # Authors the user typed outrank the printed header; extracted ones do not.
                    if manual_authors[d['id']] and authors and not in_metadata:
                        continue
                    if d.get('year') and str(d['year']) != fingerprint[3]:
                        continue
                    in_header = any(first_author.search(unicodedata.normalize('NFKC', line)) for line in evidence['lines'])
                    if in_metadata or in_header:
                        matches.append(d)
            reason = 'publication'
        if len(matches) == 1:
            ref['local_document_id'], ref['local_match'] = matches[0]['id'], reason
    return payload


def _first_page_doi(ref, document, evidence_for):
    """The reference's DOI is printed on the PDF's first page and nothing else disagrees."""
    printed = {value.lower() for value in document.get('metadata', {}).get('candidates', {}).get('doi', [])}
    if ref['doi'].lower() not in printed:
        return False
    evidence = evidence_for(document)
    author = ref.get('authors', '')
    seen = f"{document.get('authors') or ''} {' '.join((evidence or {}).get('lines', []))}"
    return bool(author) and not has_conflict(ref, document, evidence) and has_surname(seen, author)


def _first_page_arxiv(ref, document, ref_arxiv, evidence_for):
    """The reference's arXiv ID is printed on the PDF's first page and nothing else disagrees."""
    printed = {strip_arxiv_version(value) for value in document.get('metadata', {}).get('candidates', {}).get('arxiv', [])}
    if ref_arxiv not in printed:
        return False
    evidence = evidence_for(document)
    author = ref.get('authors', '')
    seen = f"{document.get('authors') or ''} {' '.join((evidence or {}).get('lines', []))}"
    return bool(author) and not has_conflict(ref, document, evidence) and has_surname(seen, author)


@_synchronized
def get(library, document_id, *, resolve=True, allow_ocr=True):
    """Load or update the analysis, optionally skipping local matching."""
    payload = _load(library, document_id)
    if payload['status'] == 'not_analyzed':
        return payload
    if payload.get('extraction_version') != EXTRACTION_VERSION:
        return analyze(library, document_id, resolve=resolve, allow_ocr=allow_ocr)
    if allow_ocr and payload.get('ocr_pending'):
        return analyze(library, document_id, resolve=resolve, allow_ocr=True)
    if payload.get('destination_version') != DESTINATION_VERSION:
        _analyze_pdf(library, document_id, payload['references'], allow_ocr=False)
        payload['destination_version'] = DESTINATION_VERSION
        _save(library, document_id, payload)
    return _resolve(library, document_id, payload, _catalog_documents(library)) if resolve else payload


def _reference_update(library, document_id, reference_id, target_id):
    if target_id is not None:
        if str(document_id) == str(target_id):
            raise ValueError('A reference cannot link to its source document')
        library.get_document(target_id)
    payload = get(library, document_id, resolve=False)
    ref = next((r for r in payload['references'] if r['id'] == str(reference_id)), None)
    if ref is None:
        raise KeyError('Reference not found')
    if target_id is not None:
        ref['local_document_id'], ref['manual_target_id'], ref['manual_link'] = target_id, target_id, True
        # A stale self-link flag would hide this valid link from other papers.
        ref.pop('local_invalid', None)
    return payload, ref


@_synchronized
def link(library, document_id, reference_id, target_id):
    payload, ref = _reference_update(library, document_id, reference_id, target_id)
    if target_id is None:
        for key in ('manual_link', 'manual_target_id', 'local_document_id', 'local_match', 'local_missing', 'local_invalid'):
            ref.pop(key, None)
    _save(library, document_id, payload)
    _resolve(library, document_id, payload, _catalog_documents(library))
    return ref


@_synchronized
def set_retrieval(library, document_id, reference_id, result, *, target_id=None):
    """Save a retrieval outcome and any associated manual link in one update."""
    from datetime import datetime, timezone
    payload, ref = _reference_update(library, document_id, reference_id, target_id)
    identity = result.get('identity')
    ref['retrieval'] = {**{k: v for k, v in result.items() if k != 'identity'}, 'checked_at': datetime.now(timezone.utc).isoformat()}
    ref['status'] = result['status']
    if identity:
        ref['identity'], ref['doi'] = identity, ref.get('doi') or identity['doi']
    _save(library, document_id, payload)


def repair_downloads(library, document_id, find=identify):
    """Name and describe documents that were downloaded before identities existed.

    Only unnamed, uncorrected PDFs linked from this paper are touched, and only when
    the identified first author appears on the PDF's first page.
    """
    payload = get(library, document_id)
    report = []
    for ref in payload['references']:
        target = ref.get('local_document_id')
        doc = library.get_document(target) if target else None
        if not doc or doc['filename'] != 'download.pdf' or doc['metadata_status'] == 'corrected':
            continue
        try:
            _, message, identity = ('found', '', ref['identity']) if ref.get('identity') else find(ref)
        except OSError as error:
            message, identity = str(error), None
        report.append(_repair_reference(library, document_id, ref['id'], target, identity, message))
    return report


@_synchronized
def _repair_reference(library, document_id, reference_id, target, identity, message):
    payload = get(library, document_id, resolve=False)
    ref = next((ref for ref in payload['references'] if ref['id'] == reference_id), None)
    if ref is not None and not ref.get('manual_link'):
        payload = get(library, document_id)
        ref = next((ref for ref in payload['references'] if ref['id'] == reference_id), None)
    result = {'reference': reference_id, 'document': target, 'status': 'skipped'}
    current_target = (ref.get('manual_target_id') or ref.get('local_document_id')) if ref else None
    if ref is None or str(current_target) != str(target):
        return {**result, 'message': 'Reference link changed during lookup'}
    doc = library.get_document(target)
    if doc['filename'] != 'download.pdf' or doc['metadata_status'] == 'corrected':
        return {**result, 'message': 'Document changed during lookup'}
    identity = ref.get('identity') or identity
    lines = ' '.join((_publication_evidence(library, doc) or {}).get('lines', []))
    # Small-caps headers extract as "D AHLBURG", so compare without spaces.
    compact = lambda text: fold(text).replace(' ', '')
    if not identity or not identity.get('first_author') or compact(identity['first_author']) not in compact(lines):
        return {**result, 'message': message or 'First author not on the first page'}
    ref['identity'], ref['doi'] = identity, ref.get('doi') or identity['doi']
    name = pdf_name(ref.get('authors') or identity['first_author'], identity['year'], identity.get('publication'))
    library.apply_verified(target, identity, name)
    _save(library, document_id, payload)
    return {**result, 'status': 'repaired', 'message': name}
