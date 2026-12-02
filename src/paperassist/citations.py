"""Citation matching and geometry. Rectangles use the engine's displayed points."""
import math
import re
import unicodedata
from collections import defaultdict

from .citation import (BRACKET_RANGE_MARKER, NUMERIC_MARKER, PAREN_NUMERIC_MARKER, PAREN_RANGE_MARKER,
                       PROSE_NUMERIC_MARKER, SCIENTIFIC_UNITS, SUPERSCRIPT_MARKER, _RANGE_OP, _SUP_DASHES,
                       citation_numbers, first_surname, superscript_to_ascii, surnames)
from .native.engine import Pdf, Rect

IGNORED = set("\u00ad\u2010\u2011\u2012\u2013\u2014\u2015\u2212-`¨¯´¸ˆ˘˙˚˛˜˝\ufffe\x02")


def bibliography_destination(name):
    """Recognize explicit bibliography targets without treating figure or affiliation links as citations."""
    return bool(name and re.search(r"(?:^|[._:-])(?:bib|ref|cite)(?:[._:\d-]|$)|bib\d+$|^apj[ls]?\d+r\d+$", name, re.I))


def visible_chars(text):
    for at, original in enumerate(text):
        for char in unicodedata.normalize("NFKD", original).lower():
            if char.isspace() or unicodedata.category(char).startswith("M") or char in IGNORED:
                continue
            if char == "˒":
                char = ","
            yield ("i" if char == "ı" else char), at


def normalize(text):
    return "".join(char for char, _ in visible_chars(text))


def build_text_index(items):
    text, owner = [], []
    for number, item in enumerate(items):
        if not isinstance(item.get("str"), str):
            continue
        for char, at in visible_chars(item["str"]):
            text.append(char)
            owner.append((number, at))
    return {"text": "".join(text), "owner": owner}


def find_markers(index, markers):
    used, found = defaultdict(int), []
    for marker in markers:
        needle = normalize(marker or "")
        at, start = -1, 0
        if needle:
            for _ in range(used[needle] + 1):
                at = index["text"].find(needle, start)
                if at < 0:
                    break
                start = at + len(needle)
            used[needle] += 1
        found.append({"start": at, "end": at + len(needle)} if at >= 0 else None)
    return found


def item_rect(item, start=0, end=1):
    if "rect" in item:
        x0, y0, x1, y1 = item["rect"]
        return Rect(x0 + (x1 - x0) * start, y0, x0 + (x1 - x0) * end, y1)
    a, b, c, d, e, f = item["transform"]
    along, up = math.hypot(a, b) or 1, math.hypot(c, d) or 1
    corners = []
    for part in (start, end):
        x, y = e + a / along * item["width"] * part, f + b / along * item["width"] * part
        corners.extend(((x, y), (x + c / up * item["height"], y + d / up * item["height"])))
    return Rect(min(x for x, _ in corners), min(y for _, y in corners),
                max(x for x, _ in corners), max(y for _, y in corners))


def same_line(a, b):
    return abs(a[1] - b[1]) < (a[3] - a[1]) * 0.5


def match_rects(items, index, match):
    first, first_char = index["owner"][match["start"]]
    last, last_char = index["owner"][match["end"] - 1]
    rects = []
    for number in range(first, last + 1):
        item = items[number]
        if not isinstance(item.get("str"), str) or not item["str"].strip():
            continue
        size = len(item["str"])
        rect = item_rect(item, (first_char if number == first else 0) / size,
                         (last_char + 1 if number == last else size) / size)
        if rects and same_line(rects[-1], rect):
            rects[-1] = rects[-1].union(rect)
        else:
            rects.append(rect)
    return rects


def nearest_item(items, rect):
    cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    def distance(pair):
        _, item = pair
        x0, y0, x1, y1 = item_rect(item)
        return math.hypot(max(x0 - cx, 0, cx - x1), max(y0 - cy, 0, cy - y1))
    return min(((i, item) for i, item in enumerate(items) if item.get("str", "").strip()),
               key=distance, default=(0, None))[0]


def merge_links(links, displayed=False):
    merged = []
    for link in links:
        previous = merged[-1] if merged else None
        last = previous["rects"][-1] if previous else None
        rect = link["rects"][0]
        height = max(rect[3] - rect[1], last[3] - last[1] if last else 0, 8)
        gap = (rect[1] - last[3] if displayed else last[1] - rect[3]) if previous else math.inf
        text = previous.get("text", "").strip() if previous else ""
        complete = complete_citation(text)
        # Geometry alone cannot distinguish a wrapped citation from a new citation on the next line.
        wrapped = -height * .5 < gap <= (height * 2.2 if text else 2) and not complete
        touches = previous and previous["page"] == link["page"] and previous["dest"] == link["dest"] and (
            (abs(last[1] - rect[1]) < height * .5 and -3 <= rect[0] - last[2] < height * 2 and rect[0] > last[0]
             and (not text or text != link.get("text", "").strip())
             and not (complete and complete_citation(link.get("text", "")))) or
            (wrapped and rect[0] <= last[0] + height * 2.5))
        if touches:
            previous["rects"].extend(link["rects"])
            previous["text"] = (previous.get("text", "") + " " + link.get("text", "")).strip()
        else:
            merged.append({**link, "rects": list(link["rects"])})
    return merged


def complete_citation(text):
    text = text.strip()
    contents = text.removeprefix('[').removesuffix(']')
    marker = NUMERIC_MARKER.fullmatch(f'[{contents}]')
    bracket_range = BRACKET_RANGE_MARKER.fullmatch(text)
    paren = PAREN_NUMERIC_MARKER.fullmatch(text)
    paren_range = PAREN_RANGE_MARKER.fullmatch(text)
    sup = SUPERSCRIPT_MARKER.fullmatch(text)
    return bool(
        re.search(r"\b(?:19|20)\d{2}[a-z]?\s*[\])}.,;]*$", text)
        or (marker and citation_numbers(marker[1]))
        or (bracket_range and citation_numbers(f'{bracket_range[1]}-{bracket_range[2]}'))
        or (paren and citation_numbers(paren[1]))
        or (paren_range and citation_numbers(f'{paren_range[1]}-{paren_range[2]}'))
        or (sup and citation_numbers(sup[1]))
    )


def pdf_rect(frame, rect):
    points = [frame.to_pdf(x, y) for x in (rect[0], rect[2]) for y in (rect[1], rect[3])]
    return Rect(min(p[0] for p in points), min(p[1] for p in points),
                max(p[0] for p in points), max(p[1] for p in points))


def citation_parts(citation):
    return [(citation["page"], citation.get("rects", []))] + [
        (part["page"], part.get("rects", [])) for part in citation.get("continuations", [])]


def map_citation_rects(citation, convert):
    result = {**citation, "rects": [convert(citation["page"], rect) for rect in citation.get("rects", [])]}
    if citation.get("continuations"):
        result["continuations"] = [{"page": page, "rects": [convert(page, rect) for rect in rects]}
                                   for page, rects in citation_parts(citation)[1:]]
    return result


def next_citation_index(positions, last, here):
    if not positions:
        return -1
    if last is not None:
        return (last + 1) % len(positions)
    return next((i for i, position in enumerate(positions) if position >= here), 0)


def _numeric_refs(refs, numbers):
    if not numbers:
        return []
    groups = [[ref for ref in refs if re.sub(r"[\[\].\s]", "", str(ref.get("label", ""))) == str(n)]
              for n in numbers]
    return list({ref["id"]: ref for group in groups for ref in group}.values()) if all(groups) else []


def _valid_superscript_prefix(prefix):
    prefix = prefix.rstrip(' ')
    if not prefix:
        return True
    if prefix[-1] in '-+=^/*×<>~0123456789':
        return False
    if prefix[-1] in '.,;:)"\'”’]':
        stem = re.split(r'\s+', prefix.rstrip('.,;:)"\'”’]'))[-1].lstrip('("\'“‘[')
        if stem.lower() in SCIENTIFIC_UNITS or (stem.isdigit() and int(stem) < 1000):
            return False
        return True
    word = re.split(r'\s+', prefix)[-1].lstrip('("\'“‘[')
    return len(word) >= 3 and any(c.isalpha() for c in word) and not any(c.isdigit() for c in word) and word.lower() not in SCIENTIFIC_UNITS


def citation_matches(refs, text, destination=None):
    """Only recognized markers consume links; uncertain candidates remain an explicit choice."""
    if destination is not None:
        named = [ref for ref in refs if destination in ref.get("destinations", [])]
        if named:
            return named
        if re.search(r"(?:^|[._:-])(?:fig(?:ure)?|sec(?:tion)?|eq(?:uation)?|table|tab)\*?(?=[._:\d-]|$)",
                     destination, re.I):
            return []
    raw_text = text.strip()
    text = raw_text.rstrip(".,;")
    bracket_range = BRACKET_RANGE_MARKER.fullmatch(text)
    if bracket_range:
        return _numeric_refs(refs, citation_numbers(f"{bracket_range[1]}-{bracket_range[2]}"))
    marker = NUMERIC_MARKER.fullmatch(text)
    if marker:
        return _numeric_refs(refs, citation_numbers(marker[1]))
    numeric_labels = [int(lbl) for ref in refs
                      if (lbl := re.sub(r"[\[\].\s]", "", str(ref.get("label", "")))).isdigit()]
    if numeric_labels:
        sup = SUPERSCRIPT_MARKER.fullmatch(text)
        if not sup and (trailing := re.search(rf'([⁰¹²³⁴⁵⁶⁷⁸⁹][⁰¹²³⁴⁵⁶⁷⁸⁹,;˒{_SUP_DASHES}\s-]*)$', raw_text)):
            cand = trailing.group(1).strip()
            if SUPERSCRIPT_MARKER.fullmatch(cand) and _valid_superscript_prefix(raw_text[:trailing.start()]):
                sup = SUPERSCRIPT_MARKER.fullmatch(cand)
        if sup:
            nums = [n for n in citation_numbers(superscript_to_ascii(sup[1])) if not (1900 <= n <= 2099)]
            if nums:
                return _numeric_refs(refs, nums)
        max_entry = max(numeric_labels)
        paren_range = PAREN_RANGE_MARKER.fullmatch(text)
        if paren_range:
            nums = citation_numbers(f"{paren_range[1]}-{paren_range[2]}")
            if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                return _numeric_refs(refs, nums)
        paren = PAREN_NUMERIC_MARKER.fullmatch(text)
        if paren:
            nums = citation_numbers(paren[1])
            if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                return _numeric_refs(refs, nums)
        prose = PROSE_NUMERIC_MARKER.fullmatch(text)
        if prose:
            group = prose.group('ref_nums') or prose.group('sing_nums') or prose.group('paper_nums')
            nums = citation_numbers(group)
            if nums and all(1 <= n <= max_entry and not (1900 <= n <= 2099) for n in nums):
                return _numeric_refs(refs, nums)
    if alias := re.fullmatch(r'[Pp]aper\s+([IVXL]+)', text):
        return [ref for ref in refs if ref.get('printed_alias') == alias[1]]
    return _author_year_matches(refs, text)


def _author_year_matches(refs, text):
    text = text.strip().rstrip('.,;')
    year_token = r'(?:1[89]|20)\d{2}[a-z]?'
    year_list = rf'{year_token}(?:\s*[,;]\s*{year_token})*'
    author_year = (re.fullmatch(rf'([^()\[\]]+?)\s*\[\s*({year_list})\s*\]', text, re.I)
                   or re.fullmatch(rf'\(?((?!\d)[^()\[\]]+?)\s*[.,]?\s+\(?({year_list})\)?\)?', text, re.I))
    if not author_year:
        return []
    cited = re.sub(r',?\s+et\s+al\.?$', '', author_year[1].rstrip(',. '), flags=re.I)
    years = re.split(r'\s*[,;]\s*', author_year[2].casefold())
    cited_names = [name for name in re.split(r'\s*(?:,\s*(?:&|\band\b)\s*|&|\band\b|,)\s*', cited, flags=re.I) if name]
    found = []
    for ref in refs:
        authors = str(ref.get('authors') or '')
        names = surnames(str(ref.get('raw') or authors)) or [first_surname(part) for part in re.split(r';|&|\band\b', authors, flags=re.I)]
        year = str(ref.get('citation_year') or ref.get('year') or '')
        raw_year = re.search(r'\b(?:19|20)\d{2}[a-z]?\b', str(ref.get('raw') or ''), re.I)
        if not ref.get('citation_year') and len(year) == 4 and raw_year and raw_year[0][:4] == year:
            year = raw_year[0]
        author_match = (len(names) >= len(cited_names)
                        and all(normalize(name) == normalize(other) for name, other in zip(names, cited_names)))
        org_match = bool(authors) and normalize(authors) == normalize(cited)
        if (author_match or org_match) and year.casefold() in years:
            found.append(ref)
    return found


class CitationIndex:
    """Per-document index of named links and cached word boxes for citation stepping."""
    def __init__(self, data):
        if isinstance(data, Pdf):
            self._pdf, self._owns_pdf = data, False
        else:
            self._pdf, self._owns_pdf = Pdf(data), True
        self._pages = {}
        self._links_loaded = False
        self.links, self.destination_pages = [], {}
        self._bibliography = None

    def _load_links(self):
        if self._links_loaded:
            return
        self._links_loaded = True
        self.destination_pages = self._pdf.named_destinations()
        if not self.destination_pages:
            return
        for page_number in range(len(self._pdf.sizes)):
            for link in self._pdf.links(page_number):
                if link.destination is not None:
                    self.links.append({"page": page_number + 1, "dest": link.destination, "rects": [link.rect]})
                    self.destination_pages[link.destination] = link.page

    def _items(self, number):
        if number not in self._pages:
            self._pages[number] = [{"str": word[4], "rect": Rect(*word[:4]), "line": word[5]}
                                   for word in self._pdf.words(number - 1)]
        return self._pages[number]

    def prepare_bibliography(self, refs, heading_page):
        """Mask recognized entry rows, preserving body text and appendices on the same page."""
        self._load_links()
        self._bibliography = defaultdict(list)
        entries = ["".join(c for c in normalize(ref["raw"]) if c.isalnum()) for ref in refs]
        last = max((self.destination_pages[name] + 1 for ref in refs for name in ref.get("destinations", [])
                    if name in self.destination_pages), default=heading_page)
        for page in range(heading_page, last + 1):
            rows = defaultdict(list)
            for item in self._items(page):
                rows[item["line"]].append(item)
            for row in rows.values():
                text = " ".join(item["str"] for item in row)
                text = re.sub(r"^\s*(?:\[\d+\]|\d+\.?)\s*", "", text)
                normalized = "".join(c for c in normalize(text) if c.isalnum())
                if len(normalized) >= 12 and any(normalized in raw for raw in entries):
                    rects = [item["rect"] for item in row]
                    self._bibliography[page].append(Rect(min(r.x0 for r in rects) - 3, min(r.y0 for r in rects) - 2,
                                                         max(r.x1 for r in rects) + 3, max(r.y1 for r in rects) + 2))
            # Analysis visits bibliography pages once; keep only pages used by citation locations.
            self._pages.pop(page, None)

    def _in_bibliography(self, page, rect):
        return self._bibliography is not None and any(
            band.contains((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)
            for band in self._bibliography.get(page, []))

    def _running_margin(self, link, ref, *, footer):
        page = link["page"] - 1
        frame = self._pdf.frame(page)
        rect = link["rects"][0]
        height = frame.top - frame.origin[1]
        at_edge = (rect.y1 < frame.origin[1] + .15 * height if footer else rect.y0 > frame.top - .15 * height)
        if not at_edge:
            return False
        width = self._pdf.sizes[page][1 if frame.rotation % 180 else 0]
        page_number = link["text"].strip(" –—-") == str(link["page"])
        return (page_number or rect.width > .6 * width) and not citation_matches([ref], link["text"])

    def _continued_marker(self, last, first, ref, skipped_margin):
        prefix, suffix = last["text"].rstrip(), first["text"].lstrip()
        if not prefix or not suffix or complete_citation(prefix) or _author_year_matches([ref], suffix):
            return None
        bottom, top = self._pdf.frame(last["page"] - 1), self._pdf.frame(first["page"] - 1)
        if last["rects"][-1].y0 >= bottom.origin[1] + (bottom.top - bottom.origin[1]) * .25:
            return None
        near_top = first["rects"][0].y1 > top.top - (top.top - top.origin[1]) * .25
        hyphen = re.search(r'([^\W\d_]+)[-‐‑\u00ad]$', prefix)
        if not (near_top or skipped_margin or hyphen):
            return None
        if hyphen and (tail := re.match(r'[^\W\d_]+', suffix)):
            # Keep a lexical hyphen when the bibliography prints the same compound name.
            spelling = (hyphen[1] + '-' + tail[0]).casefold()
            source = (ref.get("raw") or ref["authors"]).casefold().replace('‐', '-').replace('‑', '-')
            joined = prefix[:-1] + ('-' if spelling in source else '') + suffix
        elif prefix[-1].isdigit() and suffix[0].isdigit():
            joined = prefix + suffix
        else:
            joined = prefix + " " + suffix
        return joined if _author_year_matches([ref], joined) else None

    def _merge_destination_links(self, group, ref):
        pages = defaultdict(list)
        for link in sorted(group, key=lambda link: (link["page"], link["key"], link["rects"][0][0])):
            pages[link["page"]].append(link)

        events = []
        for page, links in pages.items():
            following = pages.get(page + 1)
            if not (links and following and ref.get("authors") and (ref.get("citation_year") or ref.get("year"))):
                events.extend(merge_links(links))
                continue

            # Some PDFs extend a citation hyperlink across any running headers or footers.
            # Discard those rectangles only if the remaining fragments form one complete citation.
            end, start = len(links), 0
            while end > 1 and self._running_margin(links[end - 1], ref, footer=True):
                end -= 1
            while start + 1 < len(following) and self._running_margin(following[start], ref, footer=False):
                start += 1
            left = merge_links(links[:end])
            last, first = left[-1], merge_links(following[start:])[0]
            if joined := self._continued_marker(last, first, ref, start > 0 or end < len(links)):
                last.update(text=joined, continuations=[{"page": page + 1, "rects": first["rects"]}])
                events.extend(left)
                pages[page + 1] = following[start + len(first["rects"]):]
            else:
                events.extend(left if end == len(links) else merge_links(links))
        return events

    def locate(self, ref):
        if ref.get("occurrence_geometry") == "pdf":
            return [map_citation_rects(occurrence, lambda page, rect: self._pdf.frame(page - 1).rect(*rect))
                    for occurrence in ref.get("occurrences", [])]
        names = ref.get("destinations") or []
        if names and any(name in self._pdf.named_destinations() for name in names):
            self._load_links()
        bibliography = min((self.destination_pages[name] + 1 for name in names if name in self.destination_pages), default=math.inf)
        by_destination = defaultdict(list)
        seen = set()
        for link in self.links:
            if link["dest"] not in names or self._in_bibliography(link["page"], link["rects"][0]):
                continue
            if self._bibliography is None and link["page"] == bibliography:
                continue  # old callers without entry geometry cannot classify this page safely
            identity = (link["page"], tuple(link["rects"][0]))
            if identity in seen:
                continue
            seen.add(identity)
            items, rect = self._items(link["page"]), link["rects"][0]
            text = " ".join(item["str"] for item in items
                            if overlaps(item_rect(item), rect)
                            and min(item["rect"].height, rect.height) >= 2
                            and (min(item["rect"].y1, rect.y1) - max(item["rect"].y0, rect.y0))
                            > min(item["rect"].height, rect.height) * .5)
            native = pdf_rect(self._pdf.frame(link["page"] - 1), rect)
            by_destination[link["dest"]].append({**link, "rects": [native], "text": text,
                                                 "key": nearest_item(items, rect)})
        links = [event for group in by_destination.values() for event in self._merge_destination_links(group, ref)]
        links = [map_citation_rects(event, lambda page, rect: self._pdf.frame(page - 1).rect(*rect))
                 for event in links]
        markers = defaultdict(list)
        for occurrence in ref.get("occurrences", []):
            if 1 <= occurrence.get("page", 0) <= len(self._pdf.sizes):
                markers[occurrence["page"]].append(occurrence)
        citations = []
        for page, values in sorted(markers.items()):
            text = self._items(page)
            index = build_text_index(text)
            found = []
            for occurrence, match in zip(values, find_markers(index, [o.get("marker", "") for o in values])):
                rects = match_rects(text, index, match) if match else []
                continuations = []
                if occurrence.get("marker_parts"):
                    parts = []
                    for part_number, part in enumerate(occurrence["marker_parts"]):
                        items = self._items(part["page"])
                        part_index = build_text_index(items)
                        needle = normalize(part["marker"])
                        candidates = [match_rects(items, part_index, {"start": hit.start(), "end": hit.end()})
                                      for hit in re.finditer(re.escape(needle), part_index["text"])] if needle else []
                        frame = self._pdf.frame(part["page"] - 1)
                        # PDFium may reorder text on rotated pages; a page-break prefix is the bottom occurrence.
                        candidates.sort(key=lambda boxes: pdf_rect(frame, boxes[0]).y0, reverse=part_number != 0)
                        parts.append({"page": part["page"], "rects": candidates[0] if candidates else []})
                    rects, continuations = parts[0]["rects"], parts[1:]
                if rects and self._in_bibliography(page, rects[0]):
                    continue
                candidate = {**occurrence, "rects": rects, **({"continuations": continuations} if continuations else {})}
                if any(link_page == text_page and any(overlaps(a, b) for a in text_rects for b in link_rects)
                       for link in links for link_page, link_rects in citation_parts(link)
                       for text_page, text_rects in citation_parts(candidate)):
                    continue
                found.append({**candidate,
                              "key": nearest_item(text, rects[0]) if rects else math.inf})
            citations.extend(sorted(found, key=lambda item: item["key"]))
        if self._bibliography is None:
            self._pages.clear()
        return sorted(links + citations, key=lambda item: (item["page"], item["key"]))

    def linked_ranges(self, refs):
        """Yield (page, n1, n2, band, text) for adjacent numeric links bracketing a printed range."""
        self._load_links()
        dest_nums = defaultdict(set)
        for ref in refs:
            if str(ref.get("label", "")).isdigit() and ref.get("citation_count") is not None:
                num = int(ref["label"])
                for dest in ref.get("destinations") or ():
                    dest_nums[dest].add(num)
        dest_to_num = {dest: next(iter(nums)) for dest, nums in dest_nums.items() if len(nums) == 1}
        if not dest_to_num:
            return
        by_page = defaultdict(list)
        seen = set()
        for link in self.links:
            num = dest_to_num.get(link["dest"])
            if num is None or self._in_bibliography(link["page"], link["rects"][0]):
                continue
            rect = link["rects"][0]
            identity = (link["page"], tuple(rect), num)
            if identity in seen:
                continue
            seen.add(identity)
            by_page[link["page"]].append((num, rect))
        for page, entries in sorted(by_page.items()):
            entries.sort(key=lambda item: (item[1].y0, item[1].x0))
            rows = []
            for num, rect in entries:
                if rows and abs(rows[-1][0][1].y0 - rect.y0) < max(rows[-1][0][1].height, rect.height, 8) * 0.5:
                    rows[-1].append((num, rect))
                else:
                    rows.append([(num, rect)])
            items = self._items(page)
            for row in rows:
                row.sort(key=lambda item: item[1].x0)
                for (n1, r1), (n2, r2) in zip(row, row[1:]):
                    if not (1 < n2 - n1 <= 100):
                        continue
                    gap = r2.x0 - r1.x1
                    height = max(r1.height, r2.height, 8.0)
                    if not (-2.0 <= gap <= height * 3.5):
                        continue
                    band = r1.union(r2)
                    span_text = " ".join(
                        item["str"] for item in items
                        if overlaps(item_rect(item), band)
                        and min(item["rect"].height, band.height) >= 2
                        and (min(item["rect"].y1, band.y1) - max(item["rect"].y0, band.y0))
                        > min(item["rect"].height, band.height) * .5
                    )
                    if re.search(rf'(?<!\d){n1}\s*[\])]?\s*{_RANGE_OP}\s*[\[(]?\s*{n2}(?!\d)',
                                 superscript_to_ascii(span_text)):
                        yield page, n1, n2, band, span_text

    def pdf_occurrences(self, ref):
        """Persist geometry in PDF coordinates so crop and rotation cannot move saved events."""
        result = []
        for event in self.locate(ref):
            converted = map_citation_rects(event, lambda page, rect: list(pdf_rect(self._pdf.frame(page - 1), rect)))
            result.append({"page": event["page"], "marker": event.get("marker", event.get("text", "")),
                           "context": event.get("context", event.get("text", "")), "rects": converted["rects"],
                           "source": "link" if event.get("dest") else "text",
                           **({"continuations": converted["continuations"]} if converted.get("continuations") else {})})
        return result

    def close(self):
        self._pages.clear()
        if self._owns_pdf and not self._pdf.is_closed:
            self._pdf.close()


def overlaps(a, b):
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])
