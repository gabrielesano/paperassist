"""Named destinations must map to their own bibliography entry through the PDFium reader."""
import tempfile
import unittest
from types import SimpleNamespace
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject,
                           NameObject, NullObject, TextStringObject)

from paperassist import citations, references
from paperassist.native.engine import Pdf, Rect

ENTRIES = ['Alpha, A. 2000, Journal, 1, 11', 'Beta, B. 2001, Journal, 2, 22',
           'Gamma, C. 2002, Journal, 3, 33', 'Delta, D. 2003, Journal, 4, 44']
SIZE = 8


def make_paper(path, pitch, anchor_offset, *, scaled_matrix=True, fit_h=False, stagger=None,
               dest_prefix='cite.', right_only=False, entries=ENTRIES):
    """One-line entries; each anchor sits anchor_offset points above its own entry's baseline.

    With stagger, the entries fill two columns and the right one is lowered by that many points.
    """
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject('/Type'): NameObject('/Font'),
        NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Times-Roman')}))
    page = writer.add_blank_page(600, 800)
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    # IOP-style producers select a 1 pt font and scale the text matrix, so PDFium reports size 1.
    select = f'/F1 1 Tf {SIZE} 0 0 {SIZE}' if scaled_matrix else f'/F1 {SIZE} Tf 1 0 0 1'
    first = 600
    rows = []
    if right_only:
        rows += [(f'Body line {i} stays in the left column.', 40, first - i * pitch) for i in range(len(entries))]
        rows.append(('References', 340, first + pitch))
        for index, text in enumerate(entries):
            rows.append((text, 340, first - index * pitch))
        entry_rows = rows[-len(entries):]
    else:
        rows.append(('References', 40, first + pitch))
        for index, text in enumerate(entries):
            column, line = divmod(index, len(entries) // 2) if stagger is not None else (0, index)
            rows.append((text, 40 + 300 * column, first - line * pitch - (stagger or 0) * column))
        entry_rows = rows[1:]
    stream = DecodedStreamObject()
    stream.set_data('\n'.join(f'BT {select} {x} {y} Tm ({text}) Tj ET' for text, x, y in rows).encode())
    page[NameObject('/Contents')] = writer._add_object(stream)
    for index, (_, x, y) in enumerate(entry_rows):
        # FitH carries no x, like the IOP anchors, so only the height can pick the entry.
        view = [NameObject('/FitH'), FloatObject(y + anchor_offset)] if fit_h else [
            NameObject('/XYZ'), FloatObject(x), FloatObject(y + anchor_offset), FloatObject(0)]
        start = 1 if dest_prefix != 'cite.' else 0
        writer.add_named_destination_array(TextStringObject(f'{dest_prefix}{index + start}'),
                                           ArrayObject([writer.pages[0].indirect_reference, *view]))
    writer.write(path)


class DestinationAnchorTests(unittest.TestCase):
    def mapped(self, pitch, anchor_offset, *, production=True, entries=ENTRIES, **options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'paper.pdf'
            make_paper(path, pitch, anchor_offset, entries=entries, **options)
            pdf = Pdf(path.read_bytes())
            try:
                pages, ignored, chunks = references._extract_pdfium_pages_with_chunks(pdf)
                if production:
                    pages, heading = references._find_bibliography_heading(pdf, pages, chunks)
                    refs = references._extract_references(pages, heading)
                    references._map_destinations(pdf, heading, refs, ignored, page_chunks=chunks)
                else:
                    refs = references.extract(pages)
                    references.map_destinations(pdf, pages, refs)
            finally:
                pdf.close()
        self.assertEqual(len(refs), len(entries))
        return [ref['destinations'] for ref in refs]

    def test_anchor_at_previous_baseline_maps_to_its_own_entry(self):
        # IOP places the anchor on the previous line's baseline, inside that entry's loose box.
        expected = [[f'cite.{index}'] for index in range(len(ENTRIES))]
        for scaled in (True, False):
            for production in (True, False):
                with self.subTest(scaled_matrix=scaled, production=production):
                    self.assertEqual(self.mapped(9, 9, scaled_matrix=scaled, production=production), expected)

    def test_anchor_above_its_own_line_still_maps_to_that_line(self):
        # The hyperref convention: the anchor is at or just above the entry's own first line.
        expected = [[f'cite.{index}'] for index in range(len(ENTRIES))]
        for offset in (SIZE, 10):
            with self.subTest(offset=offset):
                self.assertEqual(self.mapped(12, offset), expected)

    def test_starred_section_anchor_at_an_entry_is_never_assigned_to_the_paper(self):
        self.assertEqual(self.mapped(12, SIZE, dest_prefix='section*.'), [[]] * len(ENTRIES))

    def test_printed_doi_links_follow_anchored_rows_across_pages(self):
        def link(y, value):
            return SimpleNamespace(rect=Rect(50, y, 80, y + 8), uri='https://doi.org/' + value)

        links = [link(10, '10.1234/first'), link(35, '10.1234/other'), link(70, '10.1234/new')]
        words = [(50, 10, 78, 18, '[DOI],'), (50, 35, 78, 43, '[ADS]'), (50, 70, 78, 78, '[DOI]')]
        pdf = SimpleNamespace(sizes=[(600, 800)] * 2, links=lambda page: links if page else [],
                              words=lambda page: words)
        refs = [dict(raw='Paper [DOI]. (Cited on page 2.)', destinations=[name], doi=doi)
                for name, doi in [('cite.a', ''), ('cite.b', ''), ('cite.c', '10.1234/saved')]]
        targets = {0: [('cite.a', 10, 700)], 1: [('cite.b', 10, 25), ('cite.c', 10, 60)]}
        references._recover_printed_doi_links(pdf, targets, refs)
        self.assertEqual([r['doi'] for r in refs], ['10.1234/first', '', '10.1234/saved'])
        refs[0]['doi'] = ''
        targets[1][-1] = ('cite.c', 310, 60)
        references._recover_printed_doi_links(pdf, targets, refs)
        self.assertFalse(any(r['doi'] for r in refs[:2]))

    def test_height_only_anchor_maps_in_one_column(self):
        self.assertEqual(self.mapped(12, 10, fit_h=True), [[f'cite.{index}'] for index in range(len(ENTRIES))])

    def test_height_only_anchor_abstains_between_staggered_columns(self):
        # Baselines 2.7 pt apart would make one column win by accident; the anchor names neither.
        self.assertEqual(self.mapped(12, 10, fit_h=True, stagger=2.7), [[]] * len(ENTRIES))

    def test_iop_sequential_height_only_anchors_resolve_two_columns_with_shift(self):
        entries = [f'{name}, {name[0]}. {2000 + i}, Journal of Solar Physics, {i + 1}, {10 + i}'
                   for i, name in enumerate(['Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon', 'Zeta'])]
        expected = [[f'apj123456r{index + 1}'] for index in range(len(entries))]
        self.assertEqual(self.mapped(12, 62, fit_h=True, stagger=2.7, dest_prefix='apj123456r', entries=entries), expected)

    def test_iop_sequential_height_only_anchors_resolve_single_right_column(self):
        entries = [f'{name}, {name[0]}. {2000 + i}, Journal of Solar Physics, {i + 1}, {10 + i}'
                   for i, name in enumerate(['Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon', 'Zeta'])]
        expected = [[f'apjl123456r{index + 1}'] for index in range(len(entries))]
        self.assertEqual(self.mapped(12, 62, fit_h=True, right_only=True, dest_prefix='apjl123456r', entries=entries), expected)

    def test_shared_destination_object_preserves_distinct_link_names(self):
        writer = PdfWriter()
        page = writer.add_blank_page(600, 800)
        shared_dest = writer._add_object(
            ArrayObject([page.indirect_reference, NameObject('/XYZ'), NullObject(), FloatObject(700), NullObject()]))
        writer.add_named_destination_array(TextStringObject('apj111r1'), shared_dest)
        writer.add_named_destination_array(TextStringObject('apj111r2'), shared_dest)
        for index, name in enumerate(('apj111r1', 'apj111r2')):
            page.setdefault(NameObject('/Annots'), ArrayObject()).append(writer._add_object(DictionaryObject({
                NameObject('/Type'): NameObject('/Annot'),
                NameObject('/Subtype'): NameObject('/Link'),
                NameObject('/Rect'): ArrayObject([FloatObject(40 + index * 60), FloatObject(700),
                                                  FloatObject(80 + index * 60), FloatObject(712)]),
                NameObject('/Dest'): TextStringObject(name),
            })))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'shared.pdf'
            writer.write(path)
            pdf = Pdf(path.read_bytes())
            try:
                self.assertEqual([link.destination for link in pdf.links(0)], ['apj111r1', 'apj111r2'])
            finally:
                pdf.close()

    def test_recover_calibrated_rows_with_shared_openings_and_ambiguous_columns(self):
        rows, entries, targets = [], [], []

        def entry(name, baseline, first, rest='', x=40, year='', mapped=False):
            ref = {'raw': first + ' ' + rest, 'year': year, 'destinations': [name] if mapped else []}
            entries.append((references.squash(ref['raw']), ref))
            targets.append((name, None, baseline + 12))
            rows.append((x, baseline, baseline + 10, first))
            if rest:
                rows.append((x, baseline - 10, baseline, rest))
            return ref

        for i in range(4):
            entry(f'cite.cal{i}', 700 - i * 22, f'Calibration author number {i}, Example Journal.', mapped=True)
        shared = 'Example, A. and B. Other. Identical paper title.'
        first = entry('cite.shared1', 580, shared, 'Conference edition, 2002a.', year='2002a')
        second = entry('cite.shared2', 540, shared, 'Preprint edition, 2002b.', year='2002b')
        left = entry('cite.left', 480, 'Author, D. Printed entry in the left column.', year='2004')
        right = entry('cite.right', 480, 'Author, E. Printed entry in the right column.', x=340, year='2006b')
        wrong = entry('cite.wrong', 440, 'Another, F. Clearly different publication year.', year='2020')
        unused = entry('cite.unused', 400, 'Uncited, U. Unique but no incoming citation.')
        markers = [('cite.shared1', ''), ('cite.shared2', ''), ('cite.left', ''),
                   ('cite.right', '2006b'), ('cite.wrong', '2018')]
        links = [SimpleNamespace(uri=None, destination=name, rect=Rect(0, i*10, 40, i*10+8))
                 for i, (name, _) in enumerate(markers)]
        words = [(0, i*10, 40, i*10+8, marker, i) for i, (_, marker) in enumerate(markers)]
        pdf = SimpleNamespace(links=lambda _: links, words=lambda _: words)
        references._recover_anchor_rows(pdf, 0, [(targets, rows, 600)], entries)
        self.assertEqual([r['destinations'] for r in (first, second, left, right, wrong, unused)],
                         [['cite.shared1'], ['cite.shared2'], [], ['cite.right'], [], []])

    def test_word_order_repair_requires_agreement_between_flow_and_printed_baseline(self):
        bad = 'Alpha, Gamma, and Delta. Beta Measurements. 1994.'
        good = 'Alpha, Beta Gamma, and Delta. Measurements. 1994.'
        ref = {'raw': bad, 'title': bad, 'label': 'Alpha 1994'}
        candidate = {'raw': good, 'label': ref['label']}
        chunks = [[('Alpha,', 30, 20, 10, 60, 2, 30, 10), ('Beta', 65, 20, 10, 80, 3, 30, 10),
                   ('Gamma, and Delta.', 90, 20, 10, 170, 2, 30, 10)]]
        references._restore_entry_word_order([ref], [candidate], [[]], [(600, 800)], 0)
        self.assertEqual(ref['raw'], bad)
        references._restore_entry_word_order([ref], [candidate], chunks, [(600, 800)], 0)
        self.assertEqual((ref['title'], ref['raw'], ref['_previous_raw']), (good, good, bad))

    def test_digraph_initials_and_iop_bibliography_destination(self):
        refs = references.extract([
            'See Abdel-Naby et al. (2012), Bourdin et al. (2013), Aschwanden (2004), and Kay et al. (2017).\nReferences\n'
            'Abdel-Naby, Sh. A., Nikolic, D., & Badnell, N. R. 2012, A&A, 537, 40\n'
            'Bourdin, Ph.-A., Bingert, S., & Peter, H. 2013, A&A, 555, A123\n'
            'Aschwanden, M. J. 2004, Physics of the Solar Corona. An\n'
            'Introduction, ed. Aschwanden, M. J. (Praxis Publishing Ltd), pp.\n'
            '10-20\n'
            'Kay, C., Gopalswamy, N., Reinard, A., & Opher, M. (2017), Predicting the Magnetic Field of\n'
            'Earth-impacting CMEs, Ap. J., 835, 117.\n'
        ])
        self.assertEqual([ref['label'] for ref in refs],
                         ['Abdel-Naby 2012', 'Bourdin 2013', 'Aschwanden 2004', 'Kay 2017'])
        self.assertTrue(citations.bibliography_destination('apj415883r1'))
        self.assertTrue(citations.bibliography_destination('apjl497548r42'))
        self.assertFalse(citations.bibliography_destination('apj415883f1'))
        self.assertFalse(citations.bibliography_destination('apj415883s1'))
        self.assertFalse(citations.bibliography_destination('apj415883afn1'))
        self.assertFalse(citations.bibliography_destination('apj415883fd1'))

    def test_height_only_named_anchor_resolves_across_two_columns(self):
        writer = PdfWriter()
        font = writer._add_object(DictionaryObject({NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Times-Roman')}))
        page = writer.add_blank_page(600, 800)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        rows = [
            ('References', 40, 640),
            ('Fei-Fei, L., Fergus, R. (2006). Vision. TPAMI.', 40, 600),
            ('Alpha, A. (2001). Title one. Journal, 1, 10.', 40, 580),
            ('Pinto, N., Cox, D. (2008). Hard task. PLOS.', 340, 600),
            ('Beta, B. (2002). Title two. Journal, 2, 20.', 340, 580),
        ]
        stream = DecodedStreamObject()
        stream.set_data('\n'.join(f'BT /F1 8 Tf 1 0 0 1 {x} {y} Tm ({text}) Tj ET' for text, x, y in rows).encode())
        page[NameObject('/Contents')] = writer._add_object(stream)
        writer.add_named_destination_array(
            TextStringObject('FeiFei06.cite'),
            ArrayObject([writer.pages[0].indirect_reference, NameObject('/FitH'), FloatObject(606)]))
        writer.add_named_destination_array(
            TextStringObject('Pinto08.cite'),
            ArrayObject([writer.pages[0].indirect_reference, NameObject('/FitH'), FloatObject(606)]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cols.pdf'
            writer.write(path)
            pdf = Pdf(path.read_bytes())
            try:
                pages, _ = references._extract_pages(pdf)
                _, heading = references._prepare_bibliography(pages, allow_unheaded=False)
                refs = references._extract_references(pages, heading)
                references._map_destinations(pdf, heading, refs, None)
            finally:
                pdf.close()
        self.assertEqual([r['destinations'] for r in refs[:2]], [['FeiFei06.cite'], ['Pinto08.cite']])

    def test_identical_first_line_suffix_and_shifted_wrapped_numbered_anchors(self):
        writer = PdfWriter()
        font = writer._add_object(DictionaryObject({NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Times-Roman')}))
        page = writer.add_blank_page(600, 800)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
        # Multi-line RSPTA-like numbered entries where each cite.N anchor sits 7pt above the entry
        # top (closer unshifted to the previous entry's wrapped tail than to its own first line).
        rows = [('References', 50, 740)]
        y = 710
        for i in range(1, 7):
            rows.append((f'{i}. Author{i} A, Alpha B. 201{i} First line of entry number {i}.', 50, y))
            rows.append((f'Second wrapped tail line of entry {i}.', 60, y - 11))
            y -= 28
        stream = DecodedStreamObject()
        stream.set_data('\n'.join(f'BT /F1 8 Tf 1 0 0 1 {x} {row_y} Tm ({text}) Tj ET' for text, x, row_y in rows).encode())
        page[NameObject('/Contents')] = writer._add_object(stream)
        for i in range(1, 7):
            entry_y = 710 - (i - 1) * 28
            writer.add_named_destination_array(
                TextStringObject(f'cite.{i}'),
                ArrayObject([writer.pages[0].indirect_reference, NameObject('/XYZ'), FloatObject(45), FloatObject(entry_y + 15), FloatObject(0)]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'rspta.pdf'
            writer.write(path)
            pdf = Pdf(path.read_bytes())
            try:
                pages, _ = references._extract_pages(pdf)
                _, heading = references._prepare_bibliography(pages, allow_unheaded=False)
                refs = references._extract_references(pages, heading)
                references._map_destinations(pdf, heading, refs, None)
            finally:
                pdf.close()
        self.assertEqual([r['destinations'] for r in refs], [[f'cite.{i}'] for i in range(1, 7)])
        # Suffix disambiguation when two entries share an identical first line
        self.assertTrue(references._dest_matches_ref('cite.auchere2016a', {'authors': 'Auchere', 'year': '2016a', 'raw': ''}))
        self.assertFalse(references._dest_matches_ref('cite.auchere2016b', {'authors': 'Auchere', 'year': '2016a', 'raw': ''}))


if __name__ == '__main__':
    unittest.main()
