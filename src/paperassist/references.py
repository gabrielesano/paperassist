"""Conservative, per-file bibliography extraction and citation counts."""

import ctypes
import json
import math
import re
import statistics
import threading
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import closing
from functools import wraps
from itertools import groupby
from pathlib import Path
from urllib.parse import unquote
from weakref import WeakValueDictionary

from paperassist.citation import (ARXIV_ID, BRACKET_RANGE_MARKER, COMBINING, DOI, INITIALS_FIRST_AUTHOR, NAME_LETTER, NUMERIC_MARKER,
                                  PAREN_NUMERIC_MARKER, PAREN_RANGE_MARKER, PARTICLES, PROSE_NUMERIC_MARKER,
                                  SCIENTIFIC_UNITS, SUPERSCRIPT_MARKER, SURNAME, _HYPHENATED_NAME, _RANGE_DASHES,
                                  arxiv_id, citation_numbers, clean_text as _clean, describe, first_surname, fold,
                                  has_surname, normalize_doi, pdf_name, publication as _publication, reference_key as _normalize,
                                  squash, strip_arxiv_version, superscript_to_ascii, surnames)
from paperassist.library import Library, manual_fields, sync_manual_links
from paperassist.retrieval import identify

try:
    import pypdfium2.raw as raw
    from paperassist.native.engine import Pdf, pdf_locked
except ModuleNotFoundError:  # CLI import must stay usable when reader packages are absent
    raw = None
    Pdf = None

    def pdf_locked(method):
        return method

HEADING = re.compile(r'^\s*(?:\d+\.?\s+)?(?:references|bibliography|literature\s+cited)\s*[.:]?\s*$', re.I | re.M)
FALLBACK_HEADING = re.compile(
    r'^\s*(?:(?:\d+\s+)?(?:references|bibliography|literature\s+cited)(?:\s*\d+|\s*[.:])?'
    r'|references\s+and\s+notes\s*[.:]?|appendix\s+[a-z]\s*[-–—:]\s*references\s*[.:]?)\s*$', re.I | re.M)
_ASCII_DIGITS = re.compile(r'^[0-9]{1,5}$')
ENTRY = re.compile(r'^\s*(?:\[(\d+)\]|(\d+)\.)\s+(.+)$')
# Some author-year styles print a compact citation key before each bibliography entry.
AUTHOR_KEY = re.compile(r"^\[(?P<author>[^\W\d_]+(?:[-’'][^\W\d_]+)*)(?:\s+(?:et al\.|and [^\W\d_]+))?\s*(?P<year>(?:1[89]|20)\d\d[a-z]?)\]\s+(?=\S)")
ROMAN_ALIAS = re.compile(r'^([IVXL]+)\s*=\s*(?=\S)')
TITLED_AUTHOR = re.compile(r'^((?:Dame|Lady|Lord|Sir)\s+[A-Z][^\W\d_]+),\s*(?=(?:1[89]|20)\d\d,)')
SPACE_ENTRY = re.compile(r'^\s*(\d+)\s+([A-Z].*|URL:\s*\S+.*|https?://\S+.*)$')
_UPPER_INITIAL = rf'(?:Ch|Dz|Kh|Ph|Sh|Th|Ts|Ya|Yu|Zh|(?![a-zß-öø-ÿ]){NAME_LETTER})'
# A spelled-out given name is an entry cue when the author list ends in a parenthesized publication year.
_GIVEN_NAME = r"[A-Z][^\W\d_]{2,}(?:\s+[A-Z]\.)*(?=\s*(?:(?:,|and\b|et al\.)[^():;!?]{0,100})?\s*\((?:19|20)\d\d[a-z]?\)\.)"
AUTHOR_ENTRY = re.compile(rf'^\s*({SURNAME}),\s*(?:{_UPPER_INITIAL}\s?\.|[^\W\d_]+\s*,|[JS]r\.|{_GIVEN_NAME})')
_LIST_YEAR = re.compile(r',\s*(?:19|20)\d\d[a-z]?,\s*\S')

# The same shape as "Hood A. W., Browning P. K." can appear inside a wrapped author list.
INITIALS_ENTRY = re.compile(
    r"^\s*([^\W\d_]+(?:[-'’][^\W\d_]+)*),?\s[A-Z][a-z]?\.(?:(?:\s?[-–]\s?|\s?)[A-Z][a-z]?\.){0,2}(?:,|\s+(?:&|and\b|et\s+al\b))"
)
_ORG_NAME = r'[A-Z][A-Za-z0-9&/.-]*(?:\s+(?:[A-Z][A-Za-z0-9&/.-]*|of|for|and|on|in|the)){0,6}'
ORG_ENTRY = re.compile(rf'^\s*({_ORG_NAME}),\s+([A-Z0-9].+)$')
# "NASA (2006). Title": a collective author in the same "(YEAR)." style as the entries before it.
ORG_YEAR_ENTRY = re.compile(rf'^\s*({_ORG_NAME})\s+\((?:19|20)\d\d[a-z]?\)\.\s+\S')
_LEAD_ORG_WORD = r'(?:[A-Z][A-Za-z0-9&/-]*|[a-z][A-Z][A-Za-z0-9&/-]*)'
_LEAD_ORG_NAME = rf'[A-Z][A-Za-z0-9&/-]*(?:\s+(?:{_LEAD_ORG_WORD}|of|for|and|on|in|the|team)){{0,6}}'
ORG_DOTTED_YEAR = re.compile(rf'^({_LEAD_ORG_NAME})\.\s+(?:19|20)\d\d[a-z]?,\s+[A-Z]')
_LEAD_ORG_AUTHORS = re.compile(rf'^\s*({_LEAD_ORG_NAME}),\s+(?={INITIALS_FIRST_AUTHOR.pattern})')
_LEAD_ORG_DOT = re.compile(rf'^\s*({_LEAD_ORG_NAME})\.\s+([A-Z0-9](?:\S| (?=[a-z])).*|https?://\S.*)')
_PRODUCT_NAME = re.compile(r'(?=[A-Za-z0-9]*(?:[a-z][A-Z]|[A-Z]{2}|\d))[A-Za-z0-9]+$')
_WEB_ADDRESS = re.compile(r'https?:\s*//[\w.-]+\.[a-z]{2,}', re.I)
_LEAD_ORG_CUE = re.compile(r'\b(?:https?://|url\b|arxiv|doi|accessed:|blog\b|pull\s+request)', re.I)
_FULL_NAME_STOP = frozenset({
    'in', 'proceedings', 'advances', 'journal', 'transactions', 'international', 'association',
    'workshop', 'conference', 'annual', 'second', 'third', 'fourth', 'fifth', 'technical',
    'preprint', 'arxiv', 'url', 'table', 'figure', 'section', 'appendix', 'contents', 'abstract',
    'introduction', 'conclusion', 'discussion', 'experiments', 'references', 'bibliography',
    'published', 'under', 'review', 'volume', 'pages', 'editors', 'edited', 'available',
    'retrieved', 'copyright', 'january', 'february', 'march', 'april', 'may', 'june', 'july',
    'august', 'september', 'october', 'november', 'december', 'neural', 'machine', 'learning',
    'deep', 'computer', 'vision', 'natural', 'language', 'computational', 'statistical',
    'science', 'university', 'press',
})
_FULL_NAME_TOKEN = rf"(?:[A-Z]\.|[A-Z](?=\s+[A-Z])|{_HYPHENATED_NAME}|(?:van|von|de|der|den|del|della|di|da|du|le|la|ben|al))"
_FULL_NAME_LAST = rf"[A-Z][^\W\d_]{{1,}}(?:[-'’][A-Z]?[^\W\d_]+)*"
FULL_NAME_AUTHOR = re.compile(
    rf"^\s*([A-Z][^\W\d_]+(?:[-'’][A-Z]?[^\W\d_]+)*(?:\s+{_FULL_NAME_TOKEN}){{0,3}}\s+{_FULL_NAME_LAST})"
    rf"(?=,|\s+(?:and|&)\s+[A-Z]|\.\s+(?:(?:19|20)\d\d[a-z]?\.|[A-Z]))"
)
_FULL_NAME_VENUE_CUE = re.compile(
    r'\b(?:preprint|proceedings|conference|workshop|symposium|transactions|journal|press|springer'
    r'|mit|acl|iclr|icml|neurips|emnlp|cvpr|iccv|eccv|aaai|arxiv|abs/\d{4})', re.I
)
_PAREN_YEAR_STYLE = re.compile(r'\((?:19|20)\d\d[a-z]?\)\.')
_ORG_ACRONYM = re.compile(r'[A-Z]{2,12}(?:\s+[A-Z][A-Za-z0-9&/.-]*){0,5}')
_ORG_TERMINAL_YEAR = re.compile(r'(?:,\s*(?:[A-Z][a-z]+\s+\d{1,2}\s*,\s*)?|\(\s*)(?:19|20)\d\d[a-z]?\s*\)?[.]\s*$')
_BARE_PAGE_NUMBER = re.compile(r'(?:\d{1,4}|[–-]\s*\d{1,4}\s*[–-])')
# Initials-first lists ("M.H. Acuña et al., ...") wrap long author lists onto lines that look like entry starts,
# so a new entry needs a finished citation before it: one that is not still waiting for its next word.
_OPEN_END = re.compile(r'(?:[,;:/-]|\b(?:and|&))$')
# A year or link that ends the sentence ("..., 2026." or "URL https://arxiv.org/abs/2406.12793.") finishes an
# entry; a bare year ("the eclipse of 1954 June 30") may not. Entries without citation cues rely on this.
_FINAL_MARK = re.compile(r'(?:\b(?:19|20)\d\d[a-z]?\.|\((?:19|20)\d\d[a-z]?\)\.?|(?:https?://|\bdoi:)\S*(?:\s\S+)?\.)$')
# ArXiv numbers, DOIs, URLs and access dates contain year-like digits that are not the publication year.
_YEAR_NOISE = re.compile(rf'\b\d{{4}}\.\d{{4,5}}(?:v\d+)?\b|https?://\S+|{DOI.pattern}|Accessed:\s*\d{{4}}-\d{{2}}-\d{{2}}', re.I)
# Text extraction sometimes inserts a space inside a year ("200 8") or after "[".
YEAR = re.compile(r'\b(?:(?:19|20)\d\s?\d[a-z]?\b|18\d\d[a-z]?(?=,\s*(?:[^\d\s]|18\d\d)))')
# Publishers can wrap the DOI at a slash and put it in parentheses.
PAREN_DOI = re.compile(r'\(doi:\s*(10\.\d{4,9}/(?:[-._;/:A-Za-z0-9 ]|\([-._;/:A-Za-z0-9]+\))+)\)', re.I)
JOINED_ENTRIES = re.compile(
    r"(?<=[\d.])(?<!\bSt\.)\s+(?=[A-Z][^\W\d_]+(?:[-'’][^\W\d_]+)*,\s[A-Z]\.|[.;]\s*(?:1[89]|20)\d\d)"
    rf"|(?:(?<=\d)|(?<=\d{{4}}\))|(?<=(?i:thesis)))(?={SURNAME},\s*{NAME_LETTER}\.)"
)
IBID = re.compile(r'^[.;:—–_-]{1,8}\s*[.,]?\s*(\(?(?:1[89]|20)\d\d[a-z]?\b.*)')
ENTRY_LIKE = re.compile(r"[A-Z][^\W\d_]+,\s[A-Z]\..*\b(?:1[89]|20)\d\d\b")
# A second author may carry particles ("Rouppe van der Voort") but never a whole phrase,
# so prose after "Smith &" cannot be mistaken for a name.
PARTICLE = '(?:' + '|'.join(sorted(PARTICLES, key=len, reverse=True)) + ')'
# A few trailing letters after a space are a kerning gap ("Spi cer"), not another word.
SECOND_AUTHOR = rf"(?:[^\W\d_]+\s+(?={PARTICLE}\s))?(?:{PARTICLE}\s+)*[^\W\d_]+(?:[-'’][^\W\d_]+)*(?:\s[a-z]{{2,4}}(?![a-z]))?"
# "B" in "A & B 2001" is a second author, not a citation of B.
AFTER_NAME = re.compile(r'[^\W\d_]{2},?\s*(?:&|\band)\s+$', re.I)
DESTINATION_VERSION = 9
# Sections printed after the references. Bare words must fill the line, so a wrapped title such as
# "Table of integrals" stays in its entry.
END_HEADING = re.compile(
    r'\s*(?:\d+\.?\s+)?(?:(?:figure|table)s?(?:\s+(?:captions?|legends?))?|captions?|list\s+of\s+(?:figures|tables)'
    r'|acronyms|abbreviations|glossary|nomenclature|data\s+availability|author\s+contributions?|funding'
    r'|conflicts?\s+of\s+interests?)\s*[:.]?\s*', re.I)
END_START = re.compile(r'\s*(?:appendi(?:x|ces)\b|supplement(?:ary|al)\b|supporting\s+information|acknowledg)', re.I)
LETTERED_HEADING = re.compile(r'\s*[A-Z](?:\.\d+)*[.)]?\s+[A-Z][^\n,;]{2,}\s*$')
PAGE_LIST = re.compile(r'\d+(?:\s*[,–−-]\s*\d+)*[.]?')
# Preprints and emulateapj papers float figures and tables between reference pages, so a caption
# only closes the entry before it; the list resumes at the next entry.
FLOAT = re.compile(r'\s*(?:fig(?:ure)?|table)s?\.?\s*(?:\d|[IVX]+\b)', re.I)
# A journal reference ends a citation: "ApJ, 745, 152", "Phys. Rev. Lett. 99, 1 (2007)" or, in year-last
# styles, "Journal 4, 2020". Numbers tolerate a kerning gap ("73 4"); "AR 11158, 11159" is not a journal.
_NUMBER = r'[A-Z]?\d(?:\s?\d){0,5}'
_ARTICLE = rf'(?:{_NUMBER}|e\d{{4,8}}(?:[A-Z]{{1,3}}\d{{4,8}})?|\d{{4}}[A-Z]{{2}}\d{{4,8}}|\d{{7,8}})'
_JOURNAL_REF = (rf'(?<!\w)(?!(?:AR|NOAA|NGC|Fig|Table|Eq)\b)[A-Z][\w.&]*\)?\.?,?\s*(?:[Vv]ol\.?\s*)?{_NUMBER}\s*(?:\(\d+\))?[,:]\s*'
                rf'(?:p{{1,2}}\.\s*|id\.\s*)?{_ARTICLE}(?:\s?[-–−]\s?(?:{_ARTICLE}|\+))?')
_STATUS = (r'(?:submitted(?:\s+to\s+[\w. &]{1,40})?|in\s+press|in\s+prep(?:aration)?|to\s+appear|accepted|unpublished'
           r'|priv(?:ate|\.)\s+comm(?:unication|\.))')
_BOOK = (r'(?:(?:thesis|dissertation)\b(?:[^.]|\b(?:Univ|Inst|Dept|Obs|Lab|Coll|Tech|St)\.){0,80}'
         r'|(?:Press|Springer|Wiley|Elsevier|Kluwer|Reidel|Dover|Pergamon|Verlag'
         r'|Publish\w*|Books)\b[^.]{0,25})')
# Conference papers and book chapters end on a page: "(San Francisco: ASP), 235", "..., 235–+" or "..., p. 105620F".
_PAGES = (r'(?:\)\s*,?\s*(?:pp?\.\s*)?\d+|[,)]\s*(?:pp?\.\s*)?\d+\s?[-–−]\s?(?:\d+|\+)'
          r'|[.,]\s*pp?\.\s*[A-Z]?\d+[A-Za-z]?(?!\s*,)|\bpp\.?\s+[A-Z]{2}\d{2}[A-Z]?\s?[-–−]\s?\d+)')
_TAIL = (r'(?:\s*\(\d+\s?pp\)|\s*\[[\w.-]+\]|\s*[\[(]?(?i:arXiv|doi)[^\])]*[\])]?|\s*\(?(?:19|20)\d\d[a-z]?\)?|[\s.,;:)\]]'
         r'|,?\s*pp?\.\s*\d+(?:\s?[-–−]\s?\d+)?)*')
CITATION_END = re.compile(rf'(?:(?P<strong>{_JOURNAL_REF}|(?i:arXiv:\s*[\w./-]+|{DOI.pattern}))|(?i:{_STATUS}|{_BOOK}|{_PAGES}|(?:available\s+at|retrieved\s+from):\s*https?://\S+(?<!\.))){_TAIL}')
ENDS_ENTRY = re.compile(CITATION_END.pattern + r'$')
# What may still follow a finished citation: wrapped URLs and DOIs, page ranges, parenthetical notes.
CONTINUATION = re.compile(r'(?:[-–−]\s?\d+[.,;)]?$|\d+\s?[-–−]\s?\d+[.,;)]?$|[(\[]|\S+/\S+$|10\.\d{4}'
                          r'|(?:arXiv|doi|https?:|www\.|erratum|errata|addendum|isbn|issn|url)\b)', re.I)
# A bibliography page made mostly of short lines holds axis ticks and labels, not entries.
SHORT_LINE, MIN_LINES = 16, 8
# An entry this many times longer than the median entry is suspect, however long real author lists are.
OUTLIER = 6
EXTRACTION_VERSION = 25
_BLANK = {' ', '\r', '\n', '\t', '\ufffe'}
_SUP_DIGITS_MAP = str.maketrans('0123456789,;' + _RANGE_DASHES, '⁰¹²³⁴⁵⁶⁷⁸⁹˒˒' + '⁻' * len(_RANGE_DASHES))
_SUP_ASCII_GROUP = re.compile(rf'\d+(?:(?:[,;]|[{_RANGE_DASHES}]{{1,2}})\d+)*')
_PROSE_PAPER_PREFIX = re.compile(r'\b(?:this|our|present|current)\s+$', re.I)
_UNIT_AFTER = re.compile(r'^\s*([A-Za-z]+)\b')
_PAREN_PREFIX_IGNORE = re.compile(
    r'(?:\b(?:eqs?|equations?|figs?|figures?|tables?|tabs?|secs?|sections?|models?|cases?|steps?)\.?\s*$'
    r'|(?:=|\+|-|–|—|−|/|\*|×|<|>|≤|≥|≈|∼|∝|\^|_)\s*$)',
    re.I,
)
_PAREN_CONT_IGNORE = re.compile(
    r'\b(?:eqs?|equations?|figs?|figures?|tables?|tabs?|secs?|sections?|models?|cases?|steps?)'
    r'\.?\s*\(\s*\d+(?:\s*[,;–—−-]\s*\d+)*\s*\)\s*(?:,\s*|and\s+|or\s+|to\s+|[–—−-]\s*)$',
    re.I,
)
_MATH_TRAILING = re.compile(r'^\s*(?:=|\+|\*|/|×|\^|_)')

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


def _citation_end(pattern, raw):
    """First match of a citation-ending cue in the text, or None.

    Status, publisher and page cues count only after the year: "Springer" or "Press" can be a
    surname in the author list.
    """
    year = YEAR.search(raw)
    if year:
        return next((m for m in pattern.finditer(raw) if m['strong'] or m.start() >= year.start()), None)


def _name_start(line):
    """Surnames start with a capital or a particle ("de Groof"); prose such as "appearance, i.e." does not."""
    return line[:1].isupper() or bool(re.match(PARTICLE + r'[\s-]', line))


def _ended(raw):
    """Whether the text stops at the end of a citation, so what follows is no longer part of it."""
    return bool(_citation_end(ENDS_ENTRY, raw.rstrip()))


def _continues(raw, line):
    """Whether a line can still belong to an entry whose citation has ended."""
    return raw.endswith(('-', '/', ',', ';', ':')) or bool(CONTINUATION.match(line))


def _lettered_heading(line):
    return bool(LETTERED_HEADING.fullmatch(line) and not YEAR.search(line) and not AUTHOR_ENTRY.match(line))


def _appendix_heading(line):
    return bool(re.match(r'\s*(?:appendi(?:x|ces)\b|supplement(?:ary|al)\b|supporting\s+information)', line, re.I)
                or _lettered_heading(line))


def _figure_page(text):
    """A page of axis ticks and labels: most of its lines are very short."""
    # Page numbers such as "– 21 –" say nothing about the layout.
    lines = [line for line in map(str.strip, text.splitlines()) if line and not _BARE_PAGE_NUMBER.fullmatch(line)]
    if sum(_looks_like_entry(line) or bool(SPACE_ENTRY.match(line)) for line in lines) >= 2:
        return False
    return len(lines) >= MIN_LINES and sum(len(line) < SHORT_LINE for line in lines) * 2 >= len(lines)


def _expand_joined(line):
    if m := ENTRY.match(line):
        prefix = f'[{m[1]}] ' if m[1] else f'{m[2]}. '
        parts = JOINED_ENTRIES.split(m[3])
        parts[0] = prefix + parts[0]
        return parts
    if sm := SPACE_ENTRY.match(line):
        parts = JOINED_ENTRIES.split(sm[2])
        parts[0] = f'{sm[1]} ' + parts[0]
        return parts
    return JOINED_ENTRIES.split(line)


def _full_name_start(line):
    """Surname of a "First [Middle] Last" bibliography start, rejecting venue and prose phrases."""
    if not (match := FULL_NAME_AUTHOR.match(line)):
        return None
    name = match.group(1).strip()
    if name.split()[0].casefold() in _FULL_NAME_STOP:
        return None
    return first_surname(name) or None


def _full_name_ended(text):
    """Whether a full-first-name ML/ACL entry has reached its terminating period or venue."""
    stripped = text.rstrip()
    if _ended(stripped) or _FINAL_MARK.search(stripped):
        return True
    if not stripped.endswith('.') or _OPEN_END.search(stripped):
        return False
    year = _entry_year(stripped, True)
    if not year:
        return False
    return bool(_has_pub_cue(stripped) or _LEAD_ORG_CUE.search(stripped)
                or _FULL_NAME_VENUE_CUE.search(stripped) or len(stripped) > year.end() + 25)


def _split_entries(lines, page_starts=(), running_headers=(), *, initials_first=False, org_entries=False, allow_acronyms=False,
                   leading_initials=False, full_names=False, unheaded_authors=False):
    """Return entries, leading text, and the source-line index of the ending section.

    Each entry is open until its citation ends. A line that is neither a continuation nor a new
    entry then closes it, so running headers and whatever follows the list stay out of it.
    """
    entries, leading, state, previous_index = [], [], 'open', None
    structured = leading_initials or full_names
    # Scanned two-column pages can run several entries together on one line.
    # An initials-first line such as "D. Webb, O.C. St. Cyr, Space Sci. Rev." would be cut in the middle.
    expanded = [(i, part) for i, line in enumerate(lines) for part in ([line] if structured else _expand_joined(line))]
    for pos, (index, line) in enumerate(expanded):
        same_line, previous_index = index == previous_index, index
        line = line.strip()
        if entries and (state != 'open' or structured and not YEAR.fullmatch(line)) and _BARE_PAGE_NUMBER.fullmatch(line):
            continue
        if structured and line and re.sub(r'^\d+\s+|\s+\d+$', '', line).casefold() in running_headers:
            continue
        alias = ROMAN_ALIAS.match(line) if not structured else None
        if alias and AUTHOR_ENTRY.match(line[alias.end():]):
            line = line[alias.end():]
        numeric = None if structured else ENTRY.match(line)
        space_numeric = False
        if numeric and (number := numeric[2]):
            previous = entries[-1]['label'] if entries else ''
            expected = int(previous) + 1 if previous.isdigit() else None
            # A wrapped year or article number can look like an entry before the next sequential label.
            # An author-year list has no numbered entries: once the open entry states its year, a number
            # at a line start is a wrapped article number. Before the year it may be the wrapped year.
            if ((YEAR.fullmatch(number) and (PAGE_LIST.fullmatch(numeric[3])
                                             or (entries and (expected is None or int(number) != expected))))
                    or (state == 'open' and entries and not entries[0]['label'].isdigit() and YEAR.search(entries[-1]['raw']))
                    or (state == 'open' and expected is not None and int(number) != expected
                        and re.search(r'\bvol\.\s*$', entries[-1]['raw'], re.I))
                    or (state == 'open' and expected is not None and int(number) > expected
                        and next((m[2] for text in lines[index + 1:index + 4] if (m := ENTRY.match(text))), None)
                        == str(expected))):
                numeric = None
        elif not structured and not numeric and (space_match := SPACE_ENTRY.match(line)):
            if not entries and space_match[1] == '1':
                if any((m := SPACE_ENTRY.match(t.strip())) and m[1] == '2' for _, t in expanded[pos + 1:pos + 11]):
                    numeric, space_numeric = space_match, True
            elif entries and entries[0]['label'].isdigit() and int(space_match[1]) == int(entries[-1]['label']) + 1:
                numeric, space_numeric = space_match, True
        author = not structured and _name_start(line) and AUTHOR_ENTRY.match(line)
        if author and (line.startswith('Journal of ') or re.match(r'^[A-Z]{2,} [a-z]+ [a-z]+,', line)):
            author = None
        raw = entries[-1]['raw'] if entries else ''
        lead = structured and INITIALS_FIRST_AUTHOR.match(line)
        # "R. C. Colaninno and A. Vourlidas. Title" reads like "A. Appendix title" but names its authors after the initials.
        lettered = _lettered_heading(line) and not (lead and lead.end() < len(line))
        if lettered and re.sub(r'\s+\d+$', '', line).casefold() in running_headers:
            continue
        completed = False
        if entries and lettered:
            year = YEAR.search(raw)
            completed = (_citation_end(CITATION_END, raw)
                         or (leading_initials and bool(_FINAL_MARK.search(raw.rstrip())))
                         or (full_names and _full_name_ended(raw))
                         or (index in page_starts and entries[0]['label'].isdigit() and year
                             and len(raw[:year.start()]) >= 40))
        if entries and (END_HEADING.fullmatch(line) or END_START.match(line)
                        or (lettered and not raw.endswith((',', ';', ':', '-', '/')) and completed)):
            return entries, leading, index
        if entries and FLOAT.match(line):
            state = 'closed'
            continue
        org = None
        lead_org = None
        full_name = None
        if structured and not lead and not lettered and not FLOAT.match(line):
            if not entries or (state != 'open' and not _OPEN_END.search(raw.rstrip()) and not _continues(raw, line)):
                if full_names and (cand_surname := _full_name_start(line)):
                    full_name = cand_surname
                elif (cand := _LEAD_ORG_AUTHORS.match(line)):
                    for _, text in expanded[pos:pos + 12]:
                        text = text.strip()
                        if END_HEADING.fullmatch(text) or END_START.match(text):
                            break
                        if YEAR.search(text):
                            lead_org = cand
                            break
                elif (cand := _LEAD_ORG_DOT.match(line)):
                    window = []
                    for j in range(pos, min(pos + 6, len(expanded))):
                        text = expanded[j][1].strip()
                        next_org = _LEAD_ORG_DOT.match(text)
                        if j > pos and ((next_org and _PRODUCT_NAME.fullmatch(next_org[1]))
                                        or INITIALS_FIRST_AUTHOR.match(text) or END_HEADING.fullmatch(text)
                                        or END_START.match(text) or _lettered_heading(text)
                                        or (full_names and _full_name_start(text))):
                            break
                        window.append(text)
                    preview = ' '.join(window)
                    web_entry = _WEB_ADDRESS.search(preview)
                    if ((YEAR.search(preview) and (_has_pub_cue(preview) or _FINAL_MARK.search(preview.rstrip())
                                                  or _LEAD_ORG_CUE.search(preview) or web_entry))
                            or (_PRODUCT_NAME.fullmatch(cand[1]) and web_entry)):
                        lead_org = cand
                elif full_names and (cand := ORG_ENTRY.match(line)):
                    window = []
                    for j in range(pos, min(pos + 6, len(expanded))):
                        text = expanded[j][1].strip()
                        if j > pos and (END_HEADING.fullmatch(text) or END_START.match(text)
                                        or _lettered_heading(text) or _full_name_start(text)):
                            break
                        window.append(text)
                    preview = ' '.join(window)
                    if YEAR.search(preview) and (_has_pub_cue(preview) or _LEAD_ORG_CUE.search(preview)):
                        lead_org = cand
        if not structured and entries and YEAR.search(raw) and (titled := TITLED_AUTHOR.match(line)):
            org = titled
        elif not numeric and not author and not FLOAT.match(line) and not lettered and not structured:
            if (allow_acronyms and (not entries or (state != 'open' and not entries[0]['label'].isdigit()
                                                    and not _continues(raw, line)))
                    and (cand := ORG_DOTTED_YEAR.match(line))):
                org = cand
            elif (org_entries or allow_acronyms) and (not entries or state != 'open') and (cand := ORG_ENTRY.match(line)):
                if (org_entries or _ORG_ACRONYM.fullmatch(cand[1])) and any(
                        YEAR.search(t) for _, t in expanded[pos:pos + 6]):
                    org = cand
            # Only after a finished "(YEAR)." entry, so a wrapped title cannot be mistaken for one.
            elif (entries and state != 'open' and not entries[0]['label'].isdigit()
                  and _PAREN_YEAR_STYLE.search(entries[-1]['raw']) and not _continues(entries[-1]['raw'], line)):
                org = ORG_YEAR_ENTRY.match(line)
        def _entry_ended(text):
            return (_ended(text)
                    or (leading_initials and bool(_FINAL_MARK.search(text.rstrip())))
                    or (full_names and _full_name_ended(text))
                    or (structured and entries and entries[-1].get('lead_org')
                        and bool(re.search(r'(?:https?:\s*//|\bdoi:|Accessed:\s*\d{4})', text, re.I))
                        and text.rstrip().endswith('.'))
                    or ((org_entries or (entries and entries[-1].get('org')))
                        and bool(_ORG_TERMINAL_YEAR.search(text.rstrip()))))

        if (ibid := IBID.match(line)) and (state != 'open' or not structured):
            if entries:  # "———. 1988, ..." repeats the previous author list
                entries.append({'label': '', 'raw': YEAR.split(entries[-1]['raw'], maxsplit=1)[0].rstrip('(') + ibid.group(1)})
                state = 'done' if _entry_ended(entries[-1]['raw']) else 'open'
        elif numeric:
            if unheaded_authors:
                # The opposite column may still contain numbered conclusions.
                state = 'closed'
                continue
            label = numeric.group(1) if space_numeric else (numeric.group(1) or numeric.group(2))
            body_text = numeric.group(2) if space_numeric else numeric.group(3)
            entries.append({'label': label, 'raw': body_text})
            state = 'done' if _entry_ended(entries[-1]['raw']) else 'open'
        elif (author and (not same_line or YEAR.search(line) or state == 'done')
              and (not entries or not entries[0]['label'].isdigit() and YEAR.search(entries[-1]['raw']))):
            entries.append({'label': author.group(1), 'raw': line})
            if alias:
                entries[-1]['printed_alias'] = alias[1]
            state = 'done' if _entry_ended(line) else 'open'
        elif lead and (
                not entries or (not _OPEN_END.search(raw.rstrip())
                                and ((YEAR.search(raw) and (not full_names or state != 'open')) or _ended(raw)
                                     or (full_names and state != 'open')))):
            entries.append({'label': lead[1], 'raw': line})
            state = 'done' if _entry_ended(line) else 'open'
        elif full_name:
            entries.append({'label': full_name, 'raw': line, 'full_name': True})
            state = 'done' if _entry_ended(line) else 'open'
        elif lead_org:
            entries.append({'label': lead_org.group(1).strip(), 'raw': line, 'org': True, 'lead_org': True})
            state = 'done' if _entry_ended(line) else 'open'
        elif (not structured and (initials := _name_start(line) and INITIALS_ENTRY.match(line))
              and (initials_first and not entries and YEAR.search(line)
                   or entries and not entries[0]['label'].isdigit() and (
                       state != 'open' or (not same_line and INITIALS_ENTRY.match(raw) and not _OPEN_END.search(raw)
                                           and _LIST_YEAR.search(raw) and _LIST_YEAR.search(line))))):
            entries.append({'label': initials.group(1), 'raw': line})
            state = 'done' if _entry_ended(line) else 'open'
        elif (not structured and entries and not entries[0]['label'].isdigit() and state != 'open'
              and not _OPEN_END.search(raw.rstrip()) and not _continues(raw, line) and not lettered
              and not FLOAT.match(line)
              and re.sub(r'^\d+\s+|\s+\d+$', '', line).casefold() not in running_headers
              and (mixed_lead := INITIALS_FIRST_AUTHOR.match(line))
              and (YEAR.search(line) or any(YEAR.search(t) for _, t in expanded[pos:pos + 8]))):
            entries.append({'label': mixed_lead[1], 'raw': line})
            state = 'done' if _entry_ended(line) else 'open'
        elif org:
            entries.append({'label': org.group(1).strip(), 'raw': line, 'org': True})
            state = 'done' if _entry_ended(line) else 'open'
        elif entries and line:
            if state == 'done' and not _continues(entries[-1]['raw'], line):
                state = 'closed'
            if state != 'closed':
                entries[-1]['raw'] += ' ' + line
                state = 'done' if state == 'done' or _entry_ended(entries[-1]['raw']) else 'open'
        elif line:
            leading.append(line)
    return entries, leading, None


def _trim_outliers(entries):
    """Cut an entry far longer than its list's typical one at the end of its first citation.

    Entries that never state a citation end cannot be cut and stay as they are.
    """
    if len(entries) < 5:
        return
    limit = OUTLIER * statistics.median(len(entry['raw']) for entry in entries)
    for entry in entries:
        raw = entry['raw']
        end = len(raw) > limit and _citation_end(CITATION_END, raw)
        if end and raw[end.end():].strip():
            entry['raw'] = raw[:end.end()].rstrip()


def _citation_name(author):
    name = re.escape(author).replace(r'\-', r'-\s*').replace(r'\ ', r'\s+')
    return name[0] + r'\s?' + name[1:]


def _citation_year(year):
    base, suffix = year[:4], year[4:]
    year_part = r'\s*'.join(base) + (rf'(?:{suffix}|[a-z](?:\s*,\s*[a-z])*?\s*,\s*{suffix})' if suffix else '')
    other_year = r'(?:19|20)\d\d[a-z]?'
    # In "Smith [2001, 2003]" both years belong to Smith. Require the closing
    # bracket so a bracketed measurement cannot supply the year of a citation.
    return (rf'(?P<bracket>\[\s*)?(?:{other_year}\s*[,;]\s*)*{year_part}(?![A-Za-z0-9])'
            rf'(?(bracket)(?:\s*[,;]\s*{other_year})*\s*\])')


def _citation(author, year, names=()):
    """Match citation grammar, using known surnames for explicit multi-author lists."""
    second = rf'(?:{_citation_name(names[1])}|{SECOND_AUTHOR})' if len(names) >= 2 else SECOND_AUTHOR
    explicit = ''
    if len(names) >= 3:
        separator = r'(?:\s*,\s*(?:(?:and|&)\s+)?|\s+(?:and|&)\s+)'
        explicit = rf'(?P<explicit>{separator.join(_citation_name(name) for name in names[1:])})'
        explicit = rf'(?:\s*,\s*|\s+(?:and|&)\s+){explicit}|'
    return re.compile(rf"\b{_citation_name(author)}\b(?:['’]s)?(?:{explicit}(?P<more>,?\s+et\s+a\s*l\.?)"
                      rf'|\s*(?:and|&)\s+(?P<second>{second}))?'
                      rf'\s*[,\(]?\s*{_citation_year(year)}', re.I)


def _fits(names, count, second, citation):
    """Only a compatible author list can own a citation shared by homonymous entries."""
    if 'more' not in citation.groupdict():
        return True  # An organization citation supplies no individual coauthors to distinguish reports.
    if explicit := citation.groupdict().get('explicit'):
        listed = [fold(name) for name in re.split(r'\s*(?:,|&|\band\b)\s*', explicit) if name]
        return listed == [fold(name) for name in names[1:]]
    if citation['more']:
        return count >= 3
    if citation['second']:
        return count == 2 and second == fold(citation['second'])
    return count == 1


def _share(group, found):
    """Share citations between entries with the same first author and year.

    "Smith & Jones 2001" belongs to the two-author entry and "Smith et al. 2001" to an
    entry with three or more authors. A citation that fits none or several entries makes
    all of them ambiguous rather than guessing.
    """
    authors = []
    for entry in group:
        names = surnames(entry['raw'])
        # "Smith, A., et al." lists one name but stands for three or more authors.
        count = max(len(names), 3) if re.search(r'\bet\s+al\b', re.split(YEAR, entry['raw'], maxsplit=1)[0]) else len(names)
        authors.append((names, count, fold(names[1]) if len(names) > 1 else None))
    owned, ambiguous = [[] for _ in group], set()
    events = {(page, m.start(), m.end()): m for hits in found for page, m in hits}
    for (page, _, _), m in sorted(events.items()):
        fits = [i for i, (names, count, second) in enumerate(authors) if _fits(names, count, second, m)]
        if len(fits) == 1:
            owned[fits[0]].append((page, m))
        elif not m.groupdict().get('bracket'):
            # Bracketed years supplement the existing counts only when the author
            # list identifies one owner. PDF links may still resolve the marker.
            ambiguous.update(fits or range(len(group)))
    return owned, ambiguous


def _org_citation(name, year):
    """Match organization- or title-led citations such as '(ORG, 1982)' or '(Gemma Team et al., 2026)'."""
    return re.compile(
        rf'\b{_citation_name(name)}\b(?:,?\s+et\s+a\s*l\.?)?\s*[.,\(]?\s*{_citation_year(year)}',
        re.I,
    )


def _looks_like_entry(line):
    return bool(ENTRY.match(line) or AUTHOR_ENTRY.match(line) or INITIALS_ENTRY.match(line) or ENTRY_LIKE.search(line))


def _has_pub_cue(raw):
    return bool(
        _citation_end(CITATION_END, raw)
        or (YEAR.search(raw) and (_publication(raw) or DOI.search(raw) or ARXIV_ID.search(raw)))
        or re.search(r'\b(?:https?://|URL:)', raw, re.I)
    )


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


def _find_unheaded_bibliography(pages):
    """Recover a bibliography printed without a heading from sequence, publication cues, and body citations."""
    for page_idx, page in enumerate(pages):
        offset = 0
        for raw_line in page.splitlines(keepends=True):
            stripped = raw_line.strip()
            starts_at_one = bool((m := ENTRY.match(stripped)) and (m[1] or m[2]) == '1')
            if not starts_at_one and (sm := SPACE_ENTRY.match(stripped)):
                starts_at_one = sm[1] == '1'
            if starts_at_one:
                tail = [page[offset:].splitlines()] + [_continuation_page_lines(pages[i]) for i in range(page_idx + 1, len(pages))]
                lines = [ln for block in tail for ln in block]
                entries, _, _ = _split_entries(lines)
                if len(entries) >= 4 and all(e['label'].isdigit() for e in entries) and entries[0]['label'] == '1':
                    nums = [int(e['label']) for e in entries]
                    step_ones = sum(b - a == 1 for a, b in zip(nums, nums[1:]))
                    pub_cues = sum(_has_pub_cue(e['raw']) for e in entries)
                    med_len = statistics.median(len(e['raw']) for e in entries)
                    if (nums == sorted(nums) and nums[-1] >= 4
                            and step_ones >= max(3, int(0.8 * (len(nums) - 1)))
                            and med_len <= 450
                            and pub_cues >= max(3, int(0.6 * len(entries)))):
                        body_text = '\n'.join([*pages[:page_idx], page[:offset]])
                        cited = set(_collect_numeric_markers(body_text, set(nums)))
                        if len(cited) >= 2:
                            return page_idx, re.compile(r'').search(page, offset)
            offset += len(raw_line)
    return _find_unheaded_author_list(pages)


def _find_unheaded_author_list(pages):
    """Some scans retain the reference text but omit the heading from the text layer."""
    for page_idx in range(len(pages) // 2, len(pages)):
        page = pages[page_idx]
        for start in re.finditer(r'^[^\S\n]*\S[^\n]*', page, re.M):
            line = start[0].strip()
            if not _name_start(line) or not AUTHOR_ENTRY.match(line):
                continue
            # A compact run of publication records must begin here, and at least two
            # different authors in it must have matching citations in the preceding body.
            preview = page[start.start():].splitlines()[:16]
            if len(preview) < 16 and page_idx + 1 < len(pages):
                preview.extend(pages[page_idx + 1].splitlines()[:16 - len(preview)])
            entries, _, _ = _split_entries(preview, unheaded_authors=True)
            records = {}
            for entry in entries:
                author, year = AUTHOR_ENTRY.match(entry['raw']), YEAR.search(entry['raw'])
                if author and year and _has_pub_cue(entry['raw']):
                    records[author[1], year[0]] = entry['raw']
            if len({author for author, _ in records}) < 4 or entries[0]['raw'] not in records.values():
                continue
            body = '\n'.join([*pages[:page_idx], page[:start.start()]])
            cited = {author for (author, year), raw in records.items()
                     if _citation(author, year, surnames(raw)).search(body)}
            if len(cited) >= 2:
                return page_idx, re.compile('').match(page, start.start())
    return None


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
            raw = page.extract_text(visitor_text=visit) or ''
        except TypeError:
            raw = page.extract_text() or ''
            chunks = []
        pages_raw.append(raw)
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


def _prepare_bibliography(pages, *, allow_unheaded=True):
    pages = [_clean(page) for page in pages]
    heading = _find_heading(pages)
    if heading is None and allow_unheaded:
        heading = _find_unheaded_bibliography(pages)
    return pages, heading


@pdf_locked
def _pdfium_page_text(pdf, index, left=None):
    with closing(pdf._doc[index]) as page, closing(page.get_textpage()) as text:
        if left is None:
            return text.get_text_bounded()
        frame = pdf.frame(index)
        x0, y0 = frame.to_pdf(left, 0)
        x1, y1 = frame.to_pdf(*pdf.sizes[index])
        return text.get_text_bounded(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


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


def _valid_superscript_context(text, start):
    before = text[:start].rstrip(' ')
    if not before:
        return False
    if before[-1] in '-+=^/*×<>~⁻0123456789':
        return False
    if before[-1] in '.,;:)"\'”’]':
        stem = re.split(r'\s+', before.rstrip('.,;:)"\'”’]'))[-1].lstrip('("\'“‘[')
        if not stem or stem.lower() in SCIENTIFIC_UNITS or (stem.isdigit() and int(stem) < 1000):
            return False
        return True
    word = re.split(r'\s+', before)[-1].lstrip('("\'“‘[')
    return (len(word) >= 3 and any(c.isalpha() for c in word)
            and not any(c.isdigit() for c in word) and word.lower() not in SCIENTIFIC_UNITS)


def _valid_paren_context(text, match):
    start, end = match.start(), match.end()
    line_start = text.rfind('\n', 0, start) + 1
    line_end = text.find('\n', end)
    if line_end < 0:
        line_end = len(text)
    before_on_line = text[line_start:start]
    if _PAREN_PREFIX_IGNORE.search(before_on_line) or _PAREN_CONT_IGNORE.search(before_on_line):
        return False
    if _MATH_TRAILING.match(text[end:line_end]):
        return False
    # Reject standalone or line-end/margin equation numbers like "(1)" or "x = y   (1)".
    line_after = text[end:line_end].strip()
    if not line_after:
        if not before_on_line.strip():
            return False
        if not (',' in match[1] or ';' in match[1] or any(d in match[1] for d in '–—−-')):
            prose_words = [w for w in re.findall(r'[A-Za-z]+', before_on_line) if len(w) >= 2]
            if (len(before_on_line) - len(before_on_line.rstrip(' ')) >= 2
                    or re.search(r'[=+×÷∑∫]|(?:^|\s)/(?:\s|$)', before_on_line)
                    or len(prose_words) < 3):
                return False
    return True


def _valid_prose_context(text, match):
    cue = (match.group('ref_cue') or match.group('sing_cue') or match.group('paper_cue') or '').casefold()
    if cue == 'references':
        line_start = text.rfind('\n', 0, match.start()) + 1
        if not text[line_start:match.start()].strip() and '\n' in match.group(0):
            return False
    if match.group('paper_cue') and _PROSE_PAPER_PREFIX.search(text[:match.start()]):
        return False
    if unit := _UNIT_AFTER.match(text[match.end():]):
        if unit.group(1).lower() in SCIENTIFIC_UNITS:
            return False
    return True


def _overlaps_span(consumed, start, end):
    return any(s < end and start < e for s, e in consumed)


def _collect_numeric_markers(body_text, numeric_labels):
    numeric_markers = {}
    seen_spans = set()
    consumed = []
    max_entry = max(numeric_labels) if numeric_labels else None

    def record(match, nums, *, is_sup=False):
        consumed.append((match.start(), match.end()))
        for number in nums:
            span = (number, match.start(), match.end())
            if span not in seen_spans:
                seen_spans.add(span)
                numeric_markers.setdefault(number, []).append((match, is_sup))

    for match in BRACKET_RANGE_MARKER.finditer(body_text):
        nums = citation_numbers(f'{match[1]}-{match[2]}')
        if nums and (max_entry is None or all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums)):
            record(match, nums)
    for match in NUMERIC_MARKER.finditer(body_text):
        if _overlaps_span(consumed, match.start(), match.end()):
            continue
        nums = citation_numbers(match[1])
        if nums:
            record(match, nums)
    if numeric_labels:
        for match in SUPERSCRIPT_MARKER.finditer(body_text):
            if _overlaps_span(consumed, match.start(), match.end()):
                continue
            if not _valid_superscript_context(body_text, match.start()):
                continue
            nums = citation_numbers(match[1])
            if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                record(match, nums, is_sup=True)
        if 1 in numeric_labels:
            for match in PAREN_RANGE_MARKER.finditer(body_text):
                if _overlaps_span(consumed, match.start(), match.end()) or not _valid_paren_context(body_text, match):
                    continue
                nums = citation_numbers(f'{match[1]}-{match[2]}')
                if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                    record(match, nums)
            for match in PAREN_NUMERIC_MARKER.finditer(body_text):
                if _overlaps_span(consumed, match.start(), match.end()) or not _valid_paren_context(body_text, match):
                    continue
                nums = citation_numbers(match[1])
                if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                    record(match, nums)
        for match in PROSE_NUMERIC_MARKER.finditer(body_text):
            if _overlaps_span(consumed, match.start(), match.end()) or not _valid_prose_context(body_text, match):
                continue
            group = match.group('ref_nums') or match.group('sing_nums') or match.group('paper_nums')
            nums = citation_numbers(group)
            if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                record(match, nums)
    return numeric_markers


def _continuation_page_lines(text):
    """Lines of a continuation page, dropping any figure axis-tick block before a FLOAT caption."""
    if _figure_page(text):
        return []
    page_lines = text.splitlines()
    float_at = next((k for k, ln in enumerate(page_lines) if FLOAT.match(ln.strip())), None)
    if float_at:
        prefix = [ln.strip() for ln in page_lines[:float_at] if ln.strip()]
        if len(prefix) >= 4 and sum(len(ln) < SHORT_LINE for ln in prefix) * 2 >= len(prefix):
            return page_lines[float_at:]
    return page_lines


def _initials_lead(lines, entries):
    """Whether an unnumbered list is written with initials before the surname ("M.H. Acuña et al.").

    Counted over the whole list: the surname-first split of such a list latches onto fragments in the
    middle of lines, so a list where initials-first lines outnumber surname-first ones, and make up a
    fair share of all lines (an appendix may follow), is read the other way. A few stray footnotes do not make a numbered list.
    """
    if len(entries) >= 5 and entries[0]['label'].isdigit():
        return False
    stripped = [line.strip() for line in lines if line.strip()]
    lead = sum(bool(INITIALS_FIRST_AUTHOR.match(line)) for line in stripped)
    surname_first = sum(bool(AUTHOR_ENTRY.match(line) or INITIALS_ENTRY.match(line)) for line in stripped)
    return lead >= 3 and lead * 10 >= len(stripped) and lead > surname_first


def _full_names_lead(lines, entries):
    """Whether an unparsed list is written with full first names ("Michael S. Albergo and ...")."""
    if len(entries) > 3 or (len(entries) >= 2 and all(e['label'].isdigit() and int(e['label']) <= 10 for e in entries)):
        return False
    full_hits = surname_first = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if (full_hits >= 5
                and (END_HEADING.fullmatch(stripped) or END_START.match(stripped)
                     or (_lettered_heading(stripped) and not INITIALS_FIRST_AUTHOR.match(stripped)))):
            break
        if _full_name_start(stripped):
            full_hits += 1
        elif AUTHOR_ENTRY.match(stripped) or INITIALS_ENTRY.match(stripped):
            surname_first += 1
    return full_hits >= 5 and full_hits > surname_first


def _entry_year(raw, lead):
    """The publication year: last one in an initials-first entry, as ML styles end on it ("..., 2017.")."""
    if lead:
        return next(iter(reversed(list(YEAR.finditer(_YEAR_NOISE.sub(' ', raw))))), None)
    first = YEAR.search(raw)
    if first and AUTHOR_ENTRY.match(raw) and not re.search(r'\.\s*[,:(]?\s*$', raw[:first.start()]):
        # A title date precedes the journal volume, pages (or DOI), and publication year.
        terminal = re.search(r',\s*(?:[A-Z]?\d[\d(),A-Z–— -]*|doi:\S+),\s*((?:19|20)\d\d[a-z]?)\.$', raw, re.I)
        if terminal and not re.search(r'\b(?:accessed|retrieved)\b', raw, re.I):
            return YEAR.match(raw, terminal.start(1))
    return first


def _mixed_initials_suffix(lines, entries, ending, page_starts, running_headers, strict_heading):
    if len(page_starts) > 1 and entries and AUTHOR_ENTRY.match(entries[0]['raw']):
        # Some papers switch styles on the last page. Require several initial-led rows
        # immediately after complete publication coordinates before switching parsers.
        last = max(page_starts)
        starts = [i for i in range(max(1, last), len(lines))
                  if INITIALS_FIRST_AUTHOR.match(lines[i].strip())
                  and re.search(r'(?:,\s*[A-Z]?\d+|\b10\.\d{4,9}/\S+)\.$', lines[i - 1].strip())]
        if len(starts) >= 4 and (ending is None or starts[0] < ending):
            cut = starts[0]
            prefix, before, stop = _split_entries(lines[:cut], page_starts, running_headers, allow_acronyms=strict_heading)
            suffix, _, tail = _split_entries(lines[cut:], running_headers=running_headers, leading_initials=True)
            if prefix and stop is None and len(suffix) >= len(starts) and all(_entry_year(e['raw'], True) for e in suffix):
                return prefix + suffix, before, cut + tail if tail is not None else None
    return None


_BACKREF_END = re.compile(r'\(Cited\s+on\s+pages?\s+\d+(?:(?:\s*[,–-]\s*(?:and\s+)?|\s+and\s+)\d+)*\.\s*\)', re.I)
_AUTHOR_LIST_YEAR = re.compile(r',\s*((?:1[89]|20)\d\d[a-z]?),')


def _backreferenced_entries(bibliography, preceding_pages):
    """Recognize a complete surname-first list with a printed page backreference on every entry."""
    if not any('(cited' in line.lower() for _, line in bibliography):
        return None

    def margin_key(line):
        return re.sub(r'^\d+\s+|\s+\d+$', '', line).casefold()

    headers, footers = Counter(), Counter()
    for page in preceding_pages:
        lines = [text.strip() for text in page.splitlines() if text.strip()]
        headers.update({margin_key(line) for line in lines[:2]})
        footers.update({margin_key(line) for line in lines[-2:]})

    content = []
    for _, group in groupby(bibliography, key=lambda row: row[0]):
        lines = [line.strip() for _, line in group if line.strip()]
        for i, line in enumerate(lines):
            key = margin_key(line)
            if (i < 2 and headers[key] >= 2) or (i >= len(lines) - 2 and footers[key] >= 2):
                continue
            content.append(line)
    text = '\n'.join(content).strip()
    entries, start = [], 0
    for end in _BACKREF_END.finditer(text):
        block = text[start:end.start()].strip()
        author = AUTHOR_ENTRY.match(block)
        year = _AUTHOR_LIST_YEAR.search(block)
        if not author or not year:
            return None
        # A missing backreference must not swallow a separately dated author list.
        tail = block[year.end():]
        for newline in re.finditer(r'\n', tail):
            rest = tail[newline.end():]
            if AUTHOR_ENTRY.match(rest) and _AUTHOR_LIST_YEAR.search(rest):
                return None
        entries.append({'label': author[1], 'raw': ' '.join(text[start:end.end()].split()),
                        '_publication_year': year[1]})
        start = end.end()
    return entries if len(entries) >= 3 and not text[start:].strip() else None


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
        raw = entry['raw']
        if doi_match := PAREN_DOI.search(raw):
            doi = doi_match[1].replace(' ', '')
        else:
            doi_match = DOI.search(raw)
            doi = doi_match.group().rstrip('.,;') if doi_match else ''
        if entry.get('printed_key'):
            author, org_lead = entry['label'], ''
            year = YEAR.search(raw) or YEAR.search(entry['citation_year'])
        elif entry.get('lead_org'):
            author, lead = None, False
            publication = re.sub(r'\[Online;\s*accessed\b[^\]]*\]', '', raw, flags=re.I)
            year = _entry_year(publication, True)
            org_lead = entry['label']
        elif entry.get('full_name'):
            author, lead = entry['label'], True
            year = _entry_year(raw, True)
            org_lead = ''
        else:
            author = AUTHOR_ENTRY.match(raw) or INITIALS_ENTRY.match(raw)
            lead = not author and not entry['label'].isdigit() and INITIALS_FIRST_AUTHOR.match(raw)
            author = author or lead
            year = YEAR.search(entry.pop('_publication_year', '')) or _entry_year(raw, lead)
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
            pattern = _citation(surname, entry.get('citation_year', year_text), surnames(raw))
            matches = [(m, False) for m in pattern.finditer(body_text)
                       if not AFTER_NAME.search(body_text[max(0, m.start() - 30):m.start()])]
        else:
            matches = []
        if alias := entry.get('printed_alias'):
            matches.extend((m, False) for m in re.finditer(rf'\b[Pp]aper\s+{alias}\b', body_text))
        found.append([(bisect_right(page_starts, m.start()), m, is_sup) for m, is_sup in matches
                      if bisect_right(page_starts, m.end() - 1) - bisect_right(page_starts, m.start()) <= 1])
        entry.update(id=str(index), title=raw, authors=surname,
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


def _entry_anchor(ref, raw):
    from paperassist.citations import bibliography_destination
    names = [name for name in ref.get('destinations', ()) if bibliography_destination(name)]
    return (raw[:32], names[0]) if len(raw) >= 32 and len(names) == 1 else None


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
        counts = Counter(_entry_anchor(ref, raw) for ref, raw in entries)
        for old, raw in previous_entries:
            if 'id' in old and (key := _entry_anchor(old, raw)) and counts[key] == 1:
                anchored.setdefault(key, []).append(old)
    retained = {}
    for ref, raw in entries:
        previous_raw = _normalize(ref.pop('_previous_raw', ''))
        matches = [old for old, old_raw in previous_entries if 'id' in old and str(old['id']) not in retained
                   and (raw == old_raw or (previous_raw and previous_raw == old_raw) or
                        (str(ref['label']).isdigit() and ref['label'] == old.get('label')
                         and min(len(raw), len(old_raw)) >= 20
                         and (raw.startswith(old_raw) or old_raw.startswith(raw))))]
        if not matches and anchored and _BACKREF_END.search(ref['raw']):
            matches = [old for old in anchored.get(_entry_anchor(ref, raw), ()) if str(old['id']) not in retained]
        if len(matches) == 1:
            ref['id'] = str(matches[0]['id'])
            retained[ref['id']] = matches[0]
        else:
            # Never reuse removed IDs: a download may still hold an older selection.
            ref['id'] = str(next_id)
            next_id += 1
    preserved = [(old, raw) for old, raw in previous_entries
                 if old.get('manual_link') or old.get('retrieval') or old.get('identity')]
    claimed = set()
    for ref, raw in entries:
        matches = []
        for i, (old, old_raw) in enumerate(preserved):
            old_id = str(old['id']) if 'id' in old else None
            if i in claimed or (old_id in retained and ref['id'] != old_id):
                continue
            if (old_raw == raw and raw) or retained.get(ref['id']) is old:
                matches.append(i)
                continue
            # An older parser may have merged the next entry into this one.
            if (len(raw) >= 12 and old_raw.startswith(raw) and old.get('year') == ref.get('year')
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
    return _resolve(library, document_id, payload, library.list_documents()) if resolve else payload


def crosscheck_links(data, pages, refs):
    """Reconcile link and text events by position, retaining ambiguous counts as unknown."""
    _, heading = _prepare_bibliography(pages)
    _crosscheck_links(data, heading, refs)


def _crosscheck_links(data, heading, refs):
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


STRUCTURAL_DESTINATION = re.compile(
    r'^(?:page|section|subsection|subsubsection|chapter|appendix|part|figure|table|equation|footnote|Hfootnote)\.')
_STARRED_HEADING = re.compile(r'^(?:section|subsection|subsubsection|chapter|part)\*\.')
_IOP_REF_DEST = re.compile(r'^(apj[ls]?\d+r)(\d+)$', re.I)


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
                    if len(norm) >= 12 and any(raw.startswith(norm) for raw, _ in entries):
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


def map_destinations(reader, pages, refs, _ignored=None):
    """Match the nearest bibliography row; unrecognized or ambiguous rows stay unmapped."""
    _, heading = _prepare_bibliography(pages)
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
        return len(normalized) >= 20 and any(raw.startswith(normalized) for raw, _ in entries)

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

    owners = {name: raw for raw, ref in entries for name in ref['destinations']}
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
                    matches = [(raw, ref) for raw, ref in entries if raw.startswith(text)]
                    prefix = text
                    for _, _, continuation in column[i + 1:i + 5]:
                        if len(matches) <= 1:
                            break
                        prefix += continuation
                        narrowed = [(raw, ref) for raw, ref in matches if raw.startswith(prefix)]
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
            return [ref for raw, ref in entries if normalized
                    and ((repeated and len(normalized) >= 12 and normalized in raw)
                         or (not repeated and raw.startswith(normalized)
                             and (len(normalized) >= 20 or raw == normalized and len(normalized) >= 12)))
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
                for name in (*names, *( [author] if author else [] )) if name}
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


def _first_page_text(pdf):
    if _is_pdfium(pdf):
        width, segments, _, _ = _extract_pdfium_page_segments(pdf, 0)
        return _order_pdfium_page_lines(segments, width)
    return pdf.pages[0].extract_text() or ''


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
            for sha, raw in db.execute(f'SELECT sha, payload FROM publication_evidence_v4 WHERE sha IN ({placeholders})', chunk):
                cached[sha] = json.loads(raw)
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
            verified = d.get('metadata', {}).get('verified', {}).get('publication')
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
    return _resolve(library, document_id, payload, library.list_documents()) if resolve else payload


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
    _resolve(library, document_id, payload, library.list_documents())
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
    squash = lambda text: fold(text).replace(' ', '')
    if not identity or not identity.get('first_author') or squash(identity['first_author']) not in squash(lines):
        return {**result, 'message': message or 'First author not on the first page'}
    ref['identity'], ref['doi'] = identity, ref.get('doi') or identity['doi']
    name = pdf_name(ref.get('authors') or identity['first_author'], identity['year'], identity.get('publication'))
    library.apply_verified(target, identity, name)
    _save(library, document_id, payload)
    return {**result, 'status': 'repaired', 'message': name}
