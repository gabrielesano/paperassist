"""Two-column bibliography pages read through PDFium: block order, fused gutters, shifted anchors."""
import unittest
from types import SimpleNamespace

from pypdf import PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject,
                           NameObject, TextStringObject)

from paperassist import references
from paperassist.native.engine import Pdf

# Courier advances exactly 0.6 em, so 10 pt text ends where the tests need it.
LEFT, RIGHT, SIZE = 40, 296, 10


def build_pdf(rows, anchors=()):
    """rows: (text, x, baseline, size) in PDF coordinates; anchors: (name, x, top)."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject('/Type'): NameObject('/Font'),
        NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Courier')}))
    page = writer.add_blank_page(600, 800)
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    stream = DecodedStreamObject()
    stream.set_data('\n'.join(f'BT /F1 {size} Tf {x} {y} Td ({text}) Tj ET' for text, x, y, size in rows).encode())
    page[NameObject('/Contents')] = writer._add_object(stream)
    for name, x, top in anchors:
        writer.add_named_destination_array(TextStringObject(name), ArrayObject([
            writer.pages[0].indirect_reference, NameObject('/XYZ'), FloatObject(x), FloatObject(top), FloatObject(0)]))
    from io import BytesIO
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def analyze(data):
    return references._analyze_pdf(SimpleNamespace(read_pdf=lambda document_id, annotated: (data, 0)), 1)


def page_lines(data):
    pdf = Pdf(data)
    try:
        pages, _ = references._extract_pages(pdf)
        return pages[0].splitlines()
    finally:
        pdf.close()


ENTRIES = [f'{name}, {name[0]}. {2000 + i}, Solar loops, ApJ {i + 1}:{i + 10}'
           for i, name in enumerate(['Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon', 'Zeta', 'Eta', 'Theta'])]


class HeadingOpensColumnBlockTests(unittest.TestCase):
    def back_matter_page(self, right_entries_from):
        rows = [(f'Funding line {i} of the back matter text.', LEFT, 760 - 12 * i, SIZE) for i in range(4)]
        rows += [('Conflict of interest', 310, 760, 12),
                 ('JP, MR, and LM were employed by Space LLC.', 310, 745, SIZE),
                 ('The remaining authors declare no conflict.', 310, 733, SIZE),
                 ('Publisher note: claims are the authors.', 310, 721, SIZE)]
        rows.append(('References', LEFT, 660, 12))
        rows += [(text, LEFT, right_entries_from - 14 * i, SIZE) for i, text in enumerate(ENTRIES[:4])]
        rows += [(text, 310, right_entries_from - 14 * i, SIZE) for i, text in enumerate(ENTRIES[4:])]
        return rows

    def test_other_column_back_matter_above_a_left_heading_stays_out_of_the_bibliography(self):
        data = build_pdf(self.back_matter_page(635), anchors=[('cite.epsilon', 310, 645)])
        lines = page_lines(data)
        self.assertLess(lines.index('JP, MR, and LM were employed by Space LLC.'), lines.index('References'))
        self.assertEqual(lines[lines.index('References') + 1:], ENTRIES)
        refs = analyze(data)
        self.assertEqual([ref['raw'] for ref in refs], ENTRIES)
        self.assertEqual(refs[4]['destinations'], ['cite.epsilon'])

    def test_references_continuing_beside_the_heading_keep_column_order(self):
        rows = [(f'Body line {i} ends the paper text here.', LEFT, 760 - 12 * i, SIZE) for i in range(4)]
        rows.append(('References', LEFT, 700, 12))
        rows += [(text, LEFT, 675 - 14 * i, SIZE) for i, text in enumerate(ENTRIES[:4])]
        # The right column continues the list from the top, through the heading's height.
        rows += [(text, 310, 760 - 14 * i, SIZE) for i, text in enumerate(ENTRIES[4:] * 2)]
        lines = page_lines(build_pdf(rows))
        self.assertEqual(lines[lines.index('References') + 1:], ENTRIES + ENTRIES[4:])

    def test_a_right_column_ending_above_the_heading_stays_after_it(self):
        rows = [(f'Body line {i} ends the paper text here.', LEFT, 760 - 12 * i, SIZE) for i in range(4)]
        rows.append(('References', LEFT, 660, 12))
        rows += [(text, LEFT, 635 - 14 * i, SIZE) for i, text in enumerate(ENTRIES[:4])]
        # A short list ends in the right column before the heading's height.
        rows += [(text, 310, 760 - 14 * i, SIZE) for i, text in enumerate(ENTRIES[4:])]
        lines = page_lines(build_pdf(rows))
        self.assertEqual(lines[lines.index('References') + 1:], ENTRIES)


class FusedGutterTests(unittest.TestCase):
    @staticmethod
    def fused_page(left_lines):
        """Left body lines end 10 pt before the right column, so PDFium joins them across the gutter."""
        body = 'Body text that fills the left column xxx.'  # 41 Courier characters: 246 pt
        rows = [(body, LEFT, 700 - 14 * i, SIZE) for i in range(left_lines)]
        rows.append(('References', RIGHT, 700, SIZE))
        rows += [(text, RIGHT, 686 - 14 * i, SIZE) for i, text in enumerate(ENTRIES[:7])]
        anchors = [(f'cite.{i}', RIGHT, 686 - 14 * i + 10) for i in range(7)]
        return build_pdf(rows, anchors)

    def assert_all_mapped(self, data):
        refs = analyze(data)
        self.assertEqual([ref['raw'] for ref in refs], ENTRIES[:7])
        self.assertEqual([ref['destinations'] for ref in refs], [[f'cite.{i}'] for i in range(7)])

    def test_destinations_use_the_column_split_when_the_text_was_already_complete(self):
        self.assert_all_mapped(self.fused_page(8))

    def test_a_fused_heading_sets_the_gutter_when_few_lines_cross_it(self):
        self.assert_all_mapped(self.fused_page(4))


class ShiftedAnchorTests(unittest.TestCase):
    def test_anchors_misplaced_by_one_shared_offset_map_to_their_entries(self):
        rows, anchors, y = [('References', LEFT, 760, 12)], [], 740
        for i, text in enumerate(ENTRIES):
            rows.append((text, LEFT, y, SIZE))
            # Some producers put every anchor about 90 pt above its entry.
            anchors.append((f'cite.{i}', LEFT - 65, y + SIZE + 90))
            for k in range((0, 2, 1, 0, 3, 1, 0, 2)[i]):  # uneven entry heights, as in real lists
                y -= 12
                rows.append(('continued title words of this entry', LEFT + 15, y, SIZE))
            y -= 16
        refs = analyze(build_pdf(rows, anchors))
        self.assertEqual(len(refs), len(ENTRIES))
        self.assertEqual([ref['destinations'] for ref in refs], [[f'cite.{i}'] for i in range(len(ENTRIES))])


if __name__ == '__main__':
    unittest.main()
