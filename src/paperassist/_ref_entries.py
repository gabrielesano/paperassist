"""Bibliography entry splitting, regex patterns, and citation marker helpers."""

import re
import statistics
from collections import Counter
from itertools import groupby

from paperassist.citation import (ARXIV_ID, BRACKET_RANGE_MARKER, DOI, INITIALS_FIRST_AUTHOR, NAME_LETTER,
                                  NUMERIC_MARKER, PAREN_NUMERIC_MARKER, PAREN_RANGE_MARKER, PARTICLES,
                                  PROSE_NUMERIC_MARKER, SCIENTIFIC_UNITS, SUPERSCRIPT_MARKER, SURNAME,
                                  _HYPHENATED_NAME, citation_numbers, first_surname, fold,
                                  publication as _publication, surnames)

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
_BACKREF_END = re.compile(r'\(Cited\s+on\s+pages?\s+\d+(?:(?:\s*[,–-]\s*(?:and\s+)?|\s+and\s+)\d+)*\.\s*\)', re.I)
_AUTHOR_LIST_YEAR = re.compile(r',\s*((?:1[89]|20)\d\d[a-z]?),')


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
