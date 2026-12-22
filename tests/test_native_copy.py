"""Copied text reads as running text; only the real breaks stay newlines."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from support import (PySide6, QtTestCase, make_pdf, needs_pdf, needs_qt, pdf_available,
                     DecodedStreamObject, DictionaryObject, NameObject, PdfWriter)

if pdf_available:
    from paperassist.native.document import PdfDocument, is_wrapped
    from paperassist.native.source import FileSource

if pdf_available and PySide6:
    from PySide6.QtGui import QGuiApplication

    from paperassist.native.comments import capture_anchor
    from paperassist.native.view import PdfView

SIZE, PITCH = 10, 13
LEFT, RIGHT, WIDTH = 50, 320, 240  # two columns of Courier, 0.6 of the size wide per character


def line(x, y, text, width=None, size=SIZE):
    """Text with its baseline y points below the page top, stretched to width as justified text is."""
    return x, y, text, width, size


def block(y, *texts, x=LEFT, width=WIDTH):
    """Lines of one paragraph, all justified except the last."""
    return [line(x, y + i * PITCH, text, width if i < len(texts) - 1 else None) for i, text in enumerate(texts)]


def write_pdf(path, *pages):
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"), NameObject("/BaseFont"): NameObject("/Courier")}))
    for lines in pages:
        page = writer.add_blank_page(600, 800)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = []
        for x, y, text, width, size in lines:
            stretch = 100 * width / (0.6 * size * len(text)) if width else 100
            escaped = (text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
                       .replace("\u2013", "\\261"))  # the en dash of the standard encoding
            content.append(f"BT /F1 {size} Tf {stretch:.3f} Tz {x} {800 - y} Td ({escaped}) Tj ET")
        stream = DecodedStreamObject()
        stream.set_data("\n".join(content).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)
    return path


# The paragraph of a two-column demo paper, as it is set there.
SENTENCES = ("Over the past decade, linear and nonlinear stability analy-",
             "ses have established that Sweet\u2013Parker sheets become violently",
             "unstable to secondary tearing modes above Sc ~ 104, breaking",
             "the diffusive layer into chains of interacting magnetic islands or",
             "plasmoids (Loureiro 2007; Uzdensky 2010). Kinetic particle",
             "studies further demonstrate this.")
FLOWING = ("Over the past decade, linear and nonlinear stability analyses have established that "
           "Sweet\u2013Parker sheets become violently unstable to secondary tearing modes above Sc ~ 104, "
           "breaking the diffusive layer into chains of interacting magnetic islands or plasmoids "
           "(Loureiro 2007; Uzdensky 2010). Kinetic particle studies further demonstrate this.")
FULL = "the current sheet breaks up into islands"  # a line as wide as its column


@needs_pdf
class CopyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "paper.pdf"

    def open(self, *pages):
        doc = PdfDocument(FileSource(write_pdf(self.path, *pages)))
        self.addCleanup(doc.close)
        return doc

    def copied(self, *pages):
        """Everything, both as a selection from the first word to the last and as Select all."""
        doc = self.open(*pages)
        everything = doc.selection_lines((0, 0), (len(doc) - 1, len(doc.words(len(doc) - 1)) - 1))
        text = doc.flowing_text(everything)
        self.assertEqual(doc.flowing_text(everything, complete=True), text)
        return text

    def test_a_wrapped_paragraph_is_one_line(self):
        self.assertEqual(self.copied(block(100, *SENTENCES)), FLOWING)

    def test_two_columns_keep_their_own_text(self):
        right = block(100, "A second column talks about", "something else entirely here.", x=RIGHT)
        self.assertEqual(self.copied(block(100, *SENTENCES) + right),
                         FLOWING + "\nA second column talks about something else entirely here.")

    def test_an_indented_line_starts_a_paragraph_even_after_a_full_line(self):
        first = block(100, "Magnetic energy is stored in the corona", "and released by reconnection of fields.")
        second = [line(LEFT + 15, 126, "A new paragraph begins with an indent", WIDTH - 15),
                  line(LEFT, 139, "and goes on at the usual left margin.")]
        first = [line(x, y, text, WIDTH, size) for x, y, text, _, size in first]
        self.assertEqual(self.copied(first + second),
                         "Magnetic energy is stored in the corona and released by reconnection of fields.\n"
                         "A new paragraph begins with an indent and goes on at the usual left margin.")

    def test_a_short_last_line_ends_its_paragraph(self):
        self.assertEqual(
            self.copied(block(100, "Magnetic energy is stored in the corona", "and then released.")
                        + block(126, "Flares follow from that release of the", "stored energy in active regions.")),
            "Magnetic energy is stored in the corona and then released.\n"
            "Flares follow from that release of the stored energy in active regions.")

    def test_headings_stay_on_their_own_lines(self):
        body = block(129, "The models used in this work are listed", "in the table and described below here.")
        page = [line(LEFT, 90, "Numerical setup of the runs", size=14), line(LEFT, 116, "Methods and data used")]
        self.assertEqual(self.copied(page + body),
                         "Numerical setup of the runs\nMethods and data used\n"
                         "The models used in this work are listed in the table and described below here.")

    def test_equations_and_table_rows_keep_their_lines(self):
        rows = ["E = -v x B + J", "div B = 0", "R1 5.0 0.0186", "R2 2.0 0.0138"]
        self.assertEqual(self.copied([line(LEFT, 100 + i * PITCH, row) for i, row in enumerate(rows)]), "\n".join(rows))

    def test_short_list_items_keep_their_lines(self):
        page = [line(LEFT, 100, "The pipeline takes these steps in turn:", WIDTH),
                line(LEFT + 15, 113, "- read the data"), line(LEFT + 15, 126, "- remove bad rows"),
                line(LEFT + 15, 139, "- fit the model to what is left")]
        self.assertEqual(self.copied(page), "The pipeline takes these steps in turn:\n- read the data\n"
                                            "- remove bad rows\n- fit the model to what is left")

    def test_a_line_end_hyphen_goes_unless_the_paper_prints_the_word_with_it(self):
        broken = block(100, "the inner layer with a strong guide-", "field alters the structure of islands.")
        self.assertEqual(self.copied(broken),
                         "the inner layer with a strong guidefield alters the structure of islands.")
        for elsewhere in ("Runs at a finite Guide-field are shown.", "A guide-field-aligned grid is used."):
            with self.subTest(elsewhere):
                doc = self.open(broken, [line(LEFT, 100, elsewhere)])
                lines = doc.page_selection(0)
                self.assertEqual(doc.flowing_text(lines),
                                 "the inner layer with a strong guide-field alters the structure of islands.")

    def test_a_hyphen_is_kept_when_the_rest_of_the_word_has_one_too(self):
        compound = block(100, "a set of three-dimensional particle-", "in-cell runs was made for this work.")
        self.assertEqual(self.copied(compound),
                         "a set of three-dimensional particle-in-cell runs was made for this work.")
        before_only = block(100, "the structure of a fully two-dimen-", "sional sheet is described in here.")
        self.assertEqual(self.copied(before_only),
                         "the structure of a fully two-dimensional sheet is described in here.")

    def test_only_nearby_pages_are_read_for_a_hyphenated_word(self):
        broken = block(100, "the inner layer with a strong guide-", "field alters the structure of islands.")
        doc = self.open(broken, *[[line(LEFT, 100, "nothing here")]] * 45, [line(LEFT, 100, "a guide-field")])
        self.assertIn("guidefield", doc.flowing_text(doc.page_selection(0)))

    def test_pages_that_are_slow_to_read_do_not_hold_up_a_copy(self):
        broken = block(100, "the inner layer with a strong guide-", "field alters the structure of islands.")
        doc = self.open(broken, *[[line(LEFT, 100, "nothing here")]] * 20)
        read = []
        with patch.object(doc.pdf, "raw_text", side_effect=lambda page: read.append(page) or time.sleep(.06) or ""):
            doc.flowing_text(doc.page_selection(0))
        self.assertLess(len(read), 6)

    def test_dashes_never_get_a_space_and_only_broken_words_lose_one(self):
        cases = {("a model of the kind proposed by Sweet-", "Parker and others for this problem."): "Sweet-Parker",
                 ("the rate is found to grow by at least 10-", "fold in all the runs that we tried."): "10-fold",
                 ("a current sheet of the type of Sweet\u2013", "parker is assumed in all the runs."): "Sweet\u2013parker",
                 ("the value of the second term is then a -", "which is small in all of these runs."): "a - which"}
        for texts, expected in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, self.copied(block(100, *texts)))

    def test_a_broken_word_is_joined_even_into_an_indented_line(self):
        page = [line(LEFT, 100, "3. Impulsive mergers generate bursty heat-", WIDTH),
                line(LEFT + 18, 113, "ing signatures seen in the corona.")]
        self.assertEqual(self.copied(page), "3. Impulsive mergers generate bursty heating signatures seen in the corona.")

    def test_a_reference_with_a_hanging_indent_is_one_line_and_the_next_one_stays_apart(self):
        page = [line(LEFT, 100, "Antolin, P., Verwichte, E. 2011, ApJ,", WIDTH), line(LEFT + 12, 113, "736, 121"),
                line(LEFT, 126, "Reale, F. 2014, Living Reviews in Solar", WIDTH), line(LEFT + 12, 139, "Physics, 11, 4")]
        self.assertEqual(self.copied(page), "Antolin, P., Verwichte, E. 2011, ApJ, 736, 121\n"
                                            "Reale, F. 2014, Living Reviews in Solar Physics, 11, 4")

    def test_a_centred_title_is_one_line(self):
        page = [line(LEFT, 100, "Magnetic reconnection and plasmoid cascades", 400, size=14),
                line(LEFT + 45, 118, "in solar current sheets", 310, size=14)]
        self.assertEqual(self.copied(page), "Magnetic reconnection and plasmoid cascades in solar current sheets")

    def test_a_bullet_starts_a_line_even_after_a_full_one(self):
        item = "the current sheet breaks up into isles"
        page = [line(LEFT, 100 + i * PITCH, "* " + item, WIDTH) for i in range(2)]
        doc = self.open(page)
        rows = [(rect, "\u2022" + text[1:]) for _, rect, text in doc.page_selection(0)]
        self.assertFalse(is_wrapped(rows, 0))
        self.assertTrue(is_wrapped([(rect, text[2:]) for rect, text in rows], 0))

    def test_a_first_line_indent_does_not_split_its_paragraph(self):
        page = [line(LEFT + 15, 100, "The first line of this paragraph is", WIDTH - 15),
                line(LEFT, 113, "indented and the second one is not.")]
        self.assertEqual(self.copied(page),
                         "The first line of this paragraph is indented and the second one is not.")

    def test_a_selection_that_starts_and_ends_inside_lines(self):
        doc = self.open(block(100, *SENTENCES))
        words = [w[4] for w in doc.words(0)]
        lines = doc.selection_lines((0, words.index("decade,")), (0, words.index("chains")))
        self.assertEqual(doc.flowing_text(lines), FLOWING[FLOWING.index("decade,"):FLOWING.index(" of interacting")])

    def test_a_sentence_goes_on_in_the_next_column_and_on_the_next_page(self):
        left = block(600, "Above the threshold the whole sheet very", "quickly breaks up into a long chain of")
        left = [line(x, y, text, WIDTH, size) for x, y, text, _, size in left]
        right = block(100, "magnetic islands that merge and grow", "until the sheet is disrupted.", x=RIGHT)
        sentence = ("Above the threshold the whole sheet very quickly breaks up into a long chain of "
                    "magnetic islands that merge and grow until the sheet is disrupted.")
        self.assertEqual(self.copied(left + right), sentence)
        self.assertEqual(self.copied(left, right), sentence)

    def test_a_new_sentence_in_the_next_column_or_page_stays_apart(self):
        left = block(600, "Above the threshold the whole sheet very", "quickly breaks up into a long chain.")
        right = block(100, "islands merge and grow in the later", "phase of the run.", x=RIGHT)
        self.assertIn("chain.\nislands", self.copied(left + right))
        heading = block(100, "Results of the runs that were made", "for this paper.")
        self.assertIn("chain.\nResults", self.copied(left, heading))

    def test_a_superscript_that_splits_a_printed_line(self):
        page = [line(LEFT, 100, "unstable above Sc near 10", 150), line(200, 95, "4", size=7),
                line(204.2, 100, ", breaking the layer", 90), line(LEFT, 113, "into a chain of islands.")]
        doc = self.open(page)
        self.assertEqual(len(doc.page_selection(0)), 3)  # PDFium ends a line after the superscript
        self.assertEqual(doc.flowing_text(doc.page_selection(0)),
                         "unstable above Sc near 104, breaking the layer into a chain of islands.")

    def test_lines_that_are_not_lines_of_the_page_keep_their_newline(self):
        doc = self.open(block(100, *SENTENCES))
        first, second = doc.page_selection(0)[:2]
        lines = [(0, first[1], "something else"), (0, second[1], "and more")]
        self.assertEqual(doc.flowing_text(lines), "something else\nand more")

    def test_nothing_selected_is_empty_text(self):
        self.assertEqual(self.open(block(100, *SENTENCES)).flowing_text([]), "")


@needs_qt
class CopyFromViewTests(QtTestCase):
    def setUp(self):
        super().setUp()
        doc = PdfDocument(FileSource(write_pdf(self.dir / "paper.pdf", block(100, *SENTENCES))))
        self.view = PdfView(doc, self.client)
        self.addCleanup(doc.close)
        self.addCleanup(self.view.release)
        self.view.selection_lines = doc.selection_lines((0, 0), (0, len(doc.words(0)) - 1))

    def test_copy_copy_with_source_select_all_and_a_new_comment_read_the_same(self):
        clipboard = QGuiApplication.clipboard()
        self.view.copy()
        self.assertEqual(clipboard.text(), FLOWING)
        self.view.copy_with_source()
        self.assertEqual(clipboard.text(), FLOWING + "\n\npaper.pdf, PDF p. 1")
        note = capture_anchor(self.view)
        self.assertEqual(note["quote"], FLOWING)
        self.assertEqual(len(note["anchor"]["pages"][0]["rects"]), len(SENTENCES))  # still one box per line
        self.view.select_all()
        self.assertEqual(self.view.selected_text(), FLOWING)
        self.assertEqual(capture_anchor(self.view)["quote"], FLOWING)
        self.assertEqual(capture_anchor(self.view, whole_document=True)["quote"], FLOWING)

    def test_select_all_does_not_read_the_words_of_a_page_twice(self):
        path = make_pdf(self.dir / "many.pdf", pages=3)
        doc = PdfDocument(FileSource(path))
        self.addCleanup(doc.close)
        view = PdfView(doc, self.client)
        self.addCleanup(view.release)
        read, words = [], doc.pdf.words
        doc.pdf.words = lambda page: read.append(page) or words(page)
        view.select_all()
        view.selected_text()
        self.assertEqual(sorted(read), [0, 1, 2])


if __name__ == "__main__":
    unittest.main()
