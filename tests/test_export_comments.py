"""Export PDF can write the library's comments into the exported copy as standard annotations."""
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from support import QtTestCase, make_pdf, needs_qt, pdf_available

if pdf_available:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import RectangleObject
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

    from paperassist.native import library_dialog
    from paperassist.native.annotations import add_comments, apply
    from paperassist.native.comments import note_rects
    from paperassist.native.engine import Pdf, Rect
    from paperassist.native.source import LibrarySource
    from paperassist.native.window import MainWindow
    from paperassist.workspace import Workspace

RED, TEAL = "#d42020", "#1c6f62"


def comment(pdf, *spans, **fields):
    """A sidecar note anchored to words[first:last] of each (page index, first, last) span."""
    parts, quoted = [], []
    for page, first, last in spans:
        frame, words = pdf.frame(page), pdf.words(page)[first:last]
        rects = []
        for x0, y0, x1, y1, text, _line in words:
            (ax, ay), (bx, by) = frame.to_pdf(x0, y0), frame.to_pdf(x1, y1)
            rects.append([min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)])
            quoted.append(text)
        parts.append({"page": page + 1, "rects": rects})
    return {"page": spans[0][0] + 1, "quote": " ".join(quoted), "text": "", "color": RED,
            "anchor": {"version": 1, "pages": parts}, **fields}


def added(before, after):
    """The annotations of each page of `after` that `before` did not have."""
    old, new = PdfReader(io.BytesIO(before)), PdfReader(io.BytesIO(after))
    return [[ref.get_object() for ref in page.get("/Annots", [])][len(first.get("/Annots", [])):]
            for first, page in zip(old.pages, new.pages)]


def displayed_quads(pdf, page, annotation):
    frame, points = pdf.frame(page), [float(v) for v in annotation["/QuadPoints"]]
    result = []
    for i in range(0, len(points), 8):
        corners = [frame.point(*points[j:j + 2]) for j in range(i, i + 8, 2)]
        xs, ys = zip(*corners)
        result.append(Rect(min(xs), min(ys), max(xs), max(ys)))
    return result


def reddish(data, rendered, x, y):
    start = y * (len(data) // rendered.height) + x * (len(data) // rendered.height // rendered.width)
    pixel = data[start:start + 3]
    return pixel[0] > 150 and pixel[1] < 110 and pixel[2] < 110


@needs_qt
class AddCommentsTests(QtTestCase):
    use_client = False

    def setUp(self):
        super().setUp()
        writer = PdfWriter(clone_from=str(make_pdf(self.dir / "base.pdf", pages=3)))
        writer.pages[1].rotate(90)
        writer.pages[2].cropbox = RectangleObject((25, 60, 370, 460))
        output = io.BytesIO()
        writer.write(output)
        self.data = output.getvalue()
        self.pdf = Pdf(self.data)
        self.addCleanup(self.pdf.close)

    def test_a_phrase_becomes_an_outlined_highlight_carrying_the_comment(self):
        text = "Nanoflares?\nÈ così: ω ≈ 10⁶ K, 中文 (50%) \\ " + "very long " * 2000
        note = comment(self.pdf, (0, 4, 16), text=text, color=TEAL)
        result = add_comments(self.data, [note])
        self.assertTrue(result.startswith(self.data))
        (annotation,), *rest = added(self.data, result)
        self.assertEqual(rest, [[], []])
        self.assertEqual(annotation["/Subtype"], "/Highlight")
        self.assertEqual(annotation["/Contents"], text.replace("\n", "\r"))
        self.assertEqual(annotation["/T"], "PaperAssist")
        self.assertEqual(annotation["/F"], 4)
        for value, expected in zip(annotation["/C"], (0x1c, 0x6f, 0x62)):
            self.assertAlmostEqual(float(value), expected / 255, places=5)
        self.assertNotIn("/CreationDate", annotation)
        self.assertNotIn("/M", annotation)
        bands = [rect for _, rect in note_rects(note, self.pdf)]
        self.assertGreater(len(bands), 1, "the phrase spans more than one line")
        self.assertEqual(len(annotation["/QuadPoints"]), 8 * len(bands))
        stream = annotation["/AP"]["/N"].get_object().get_data().split()
        self.assertIn(b"d", stream)  # dashed
        self.assertIn(b"S", stream)
        self.assertFalse({b"f", b"f*", b"B", b"b"} & set(stream), "the outline must not fill the text")

    def test_outlines_follow_rotated_and_cropped_pages(self):
        notes = [comment(self.pdf, (page, 14, 24), text="here") for page in (1, 2)]
        result = add_comments(self.data, notes)
        pages = added(self.data, result)
        rendered = Pdf(result)
        self.addCleanup(rendered.close)
        for page, note in zip((1, 2), notes):
            with self.subTest(page=page):
                (annotation,) = pages[page]
                bands = [rect for _, rect in note_rects(note, self.pdf)]
                quads = displayed_quads(self.pdf, page, annotation)
                for quad, band in zip(quads, bands, strict=True):
                    for got, expected in zip(quad, band):
                        self.assertAlmostEqual(got, expected, places=2)
                # PDFium draws the dashes along the top edge of the first line, where the reader shows it.
                image = rendered.render(page, 4)
                pixels = bytes(image.rgb)
                band = bands[0]
                top = round(band.y0 * 4)
                hits = sum(any(reddish(pixels, image, x, y) for y in range(top - 2, top + 3))
                           for x in range(int(band.x0 * 4) + 4, int(band.x1 * 4) - 4))
                self.assertGreater(hits, (band.x1 - band.x0) * 4 * .4)

    def test_a_phrase_across_two_pages_is_listed_once(self):
        note = comment(self.pdf, (0, -12, None), (1, 0, 6), text="Across")
        first, second, third = added(self.data, add_comments(self.data, [note]))
        self.assertEqual([a["/Contents"] for a in first], ["Across"])
        self.assertEqual(len(second), 1)
        self.assertNotIn("/Contents", second[0])
        self.assertEqual(third, [])

    def test_comments_without_an_anchor_become_stacked_notes_at_the_top_left(self):
        broken = {"version": 1, "pages": [{"page": 9, "rects": [[1, 2, 3, 4]]}]}
        notes = [{"page": page, "text": f"page {page} #{i}"} for page in (1, 2, 3) for i in (1, 2)]
        notes += [{"page": 1, "text": "body", "quote": "an old phrase"},
                  {"page": 2, "text": "broken anchor", "anchor": broken, "selection": "older"},
                  {"page": 99, "text": "too far"}, {"text": "no page"}, {"page": "2", "text": "not a number"},
                  None, "junk", 3]
        result = add_comments(self.data, notes)
        pages = added(self.data, result)
        self.assertEqual([len(page) for page in pages], [6, 3, 2])
        self.assertEqual(sorted(a["/Contents"] for page in pages for a in page), sorted([
            "page 1 #1", "page 1 #2", "“an old phrase”\r\rbody", "too far", "no page", "not a number",
            "page 2 #1", "page 2 #2", "“older”\r\rbroken anchor", "page 3 #1", "page 3 #2"]))
        for number, annotations in enumerate(pages):
            frame, (width, height) = self.pdf.frame(number), self.pdf.sizes[number]
            icons = []
            for annotation in annotations:
                self.assertEqual((annotation["/Subtype"], annotation["/Name"], annotation["/F"]),
                                 ("/Text", "/Comment", 28))
                self.assertFalse(annotation["/Open"].value)
                # With NoRotate the icon hangs from the rectangle's top left corner, upright.
                left, _, _, top = (float(v) for v in annotation["/Rect"])
                icons.append(frame.point(left, top))
            for x, y in icons:
                self.assertTrue(0 <= x < width / 4 and 0 <= y < height / 2, (number, x, y))
            for i, (x, y) in enumerate(icons):
                for other_x, other_y in icons[i + 1:]:
                    self.assertTrue(abs(x - other_x) >= 24 or abs(y - other_y) >= 24, (x, y, other_x, other_y))

    def test_many_notes_on_one_page_stay_on_the_page(self):
        result = add_comments(self.data, [{"page": 1, "text": str(i)} for i in range(40)])
        rects = [tuple(float(v) for v in a["/Rect"]) for a in added(self.data, result)[0]]
        self.assertEqual(len(set(rects)), 40)
        width, height = self.pdf.sizes[0]
        self.assertTrue(all(x0 >= 0 and y0 >= 0 and x1 <= width and y1 <= height for x0, y0, x1, y1 in rects))

    def test_the_reader_highlight_underneath_is_kept_and_nothing_to_add_changes_nothing(self):
        word = self.pdf.words(0)[4]
        (ax, ay), (bx, by) = self.pdf.frame(0).to_pdf(*word[:2]), self.pdf.frame(0).to_pdf(*word[2:4])
        marked = apply(self.data, "highlight", 0, rects=[(ax, by, bx, ay)], color=(1, 1, 0))
        result = add_comments(marked, [comment(self.pdf, (0, 4, 5), text="on yellow")])
        self.assertTrue(result.startswith(marked))
        (outline,) = added(marked, result)[0]
        self.assertEqual(outline["/Contents"], "on yellow")
        self.assertEqual(add_comments(marked, []), marked)
        self.assertEqual(add_comments(marked, ["junk", None]), marked)


@needs_qt
class ExportDialogTests(QtTestCase):
    def setUp(self):
        super().setUp()
        self.workspace = Workspace(self.dir / "library")
        self.addCleanup(self.workspace.close)
        self.library = self.workspace.library
        source = make_pdf(self.dir / "paper.pdf", pages=2).read_bytes()
        self.document = self.library.import_stream(io.BytesIO(source), "paper.pdf")
        self.original = source
        self.dialog = library_dialog.LibraryDialog(self.workspace)
        self.addCleanup(self.dialog.deleteLater)
        self.addCleanup(self.dialog.typing.stop)
        self.dialog.show()
        self.dialog.table.setCurrentItem(self.dialog.table.topLevelItem(0))
        self.exports = self.dir / "exports"
        self.exports.mkdir()

    def annotate(self):
        pdf = Pdf(self.original)
        self.addCleanup(pdf.close)
        notes = [comment(pdf, (0, 4, 10), text="private remark"), {"page": 2, "text": "second"}]
        self.library.save_notes(self.document["id"], notes)
        return notes

    def export(self, answer=None, name="out"):
        with patch.object(self.dialog, "confirm_export_comments", return_value=answer) as confirm, \
             patch.object(QFileDialog, "getSaveFileName",
                          return_value=(str(self.exports / name), "PDF (*.pdf)")) as chooser:
            self.dialog.export_selected()
        return confirm, chooser

    def test_without_comments_there_is_no_question(self):
        confirm, _ = self.export()
        confirm.assert_not_called()
        self.assertEqual((self.exports / "out.pdf").read_bytes(), self.original)
        self.assertEqual(self.dialog.message.text(), "Exported out.pdf.")

    def test_included_comments_go_into_the_copy_only(self):
        notes = self.annotate()
        confirm, _ = self.export(True)
        confirm.assert_called_once_with(2)
        self.assertEqual(self.dialog.message.text(), "Exported out.pdf with 2 comments.")
        pages = added(self.original, (self.exports / "out.pdf").read_bytes())
        self.assertEqual([[a["/Contents"] for a in page] for page in pages], [["private remark"], ["second"]])
        self.assertEqual(self.library.get_notes(self.document["id"]), notes)
        self.assertEqual(self.library.get_document(self.document["id"])["revision"], 0)
        self.assertEqual(self.library.read_pdf(self.document["id"])[0], self.original)
        self.assertEqual(list(self.library.working.iterdir()), [])

    def test_leaving_comments_out_and_cancelling(self):
        self.annotate()
        self.export(False)
        self.assertEqual((self.exports / "out.pdf").read_bytes(), self.original)
        self.assertEqual(self.dialog.message.text(), "Exported out.pdf.")
        _, chooser = self.export(None, name="cancelled")
        chooser.assert_not_called()
        self.assertFalse((self.exports / "cancelled.pdf").exists())

    def test_one_comment_is_counted_in_the_singular(self):
        self.library.save_notes(self.document["id"], [{"page": 1, "text": "only"}, "junk"])
        confirm, _ = self.export(True)
        confirm.assert_called_once_with(1)
        self.assertEqual(self.dialog.message.text(), "Exported out.pdf with 1 comment.")

    def test_any_failure_is_reported_and_leaves_no_file(self):
        from pypdf.errors import PyPdfError

        self.annotate()
        existing = self.exports / "out.pdf"
        existing.write_bytes(b"keep me")
        for error in (PyPdfError("broken object"), AssertionError("unexpected structure"), RecursionError("too deep")):
            with self.subTest(error=error), patch.object(library_dialog, "add_comments", side_effect=error):
                self.export(True)
                self.assertEqual(self.dialog.message.text(), f"Could not export PDF: {error}")
                self.assertEqual(self.dialog.message.property("tone"), "error")
                self.assertEqual([p.name for p in self.exports.iterdir()], ["out.pdf"])
                self.assertEqual(existing.read_bytes(), b"keep me")
        with patch.object(self.library, "get_notes", side_effect=ValueError("unreadable notes")):
            confirm, chooser = self.export(True)
        chooser.assert_not_called()
        self.assertEqual(self.dialog.message.text(), "Could not export PDF: unreadable notes")

    def answer(self, count, act):
        """Run the real question and act on it once it is on screen."""
        seen = {}

        def respond():
            box = QApplication.activeModalWidget()
            seen.update(title=box.windowTitle(), text=box.text(), detail=box.informativeText(),
                        buttons=sorted(b.text().replace("&", "") for b in box.buttons()),
                        default=box.defaultButton().text().replace("&", ""))
            act(box)

        QTimer.singleShot(0, respond)
        return self.dialog.confirm_export_comments(count), seen

    def test_enter_leaves_comments_out_and_escape_cancels(self):
        answer, seen = self.answer(3, lambda box: QTest.keyClick(box.focusWidget() or box, Qt.Key_Return))
        self.assertIs(answer, False)
        self.assertEqual(seen, {
            "title": "Export PDF", "text": "Include 3 comments in the exported PDF?",
            "detail": "Other PDF readers will show them. Your library does not change.",
            "buttons": ["Cancel", "Include comments", "Without comments"], "default": "Without comments"})
        answer, seen = self.answer(1, lambda box: QTest.keyClick(box, Qt.Key_Escape))
        self.assertIsNone(answer)
        self.assertEqual(seen["text"], "Include 1 comment in the exported PDF?")

        def include(box):
            next(b for b in box.buttons() if b.text().replace("&", "") == "Include comments").click()

        self.assertIs(self.answer(2, include)[0], True)
        self.assertIsNone(self.answer(2, lambda box: box.button(QMessageBox.Cancel).click())[0])


@needs_qt
class ExportedPdfInTheReaderTests(QtTestCase):
    def test_an_imported_export_opens_and_its_outline_is_deleted_like_a_highlight(self):
        data = make_pdf(self.dir / "paper.pdf", pages=2).read_bytes()
        pdf = Pdf(data)
        self.addCleanup(pdf.close)
        note = comment(pdf, (0, 4, 8), text="Kept in the file")
        exported = add_comments(data, [note, {"page": 1, "text": "page note"}])
        workspace = Workspace(self.dir / "fresh")
        self.addCleanup(workspace.close)
        document = workspace.library.import_stream(io.BytesIO(exported), "exported.pdf")

        window = MainWindow(self.client)
        self.addCleanup(lambda: self.cleanup_window(window))
        window.resize(1200, 800)
        window.show()
        view = window.open_source(LibrarySource(workspace.library, document)).main.view
        self.pump(lambda: view.has_page(0))
        (item,) = view.doc.annotations(0)
        self.assertEqual(item["subtype"], "highlight")
        band = note_rects(note, pdf)[0][1]
        centre = view._band(0, band).center().toPoint()
        QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, centre)
        self.assertEqual(view.selected_annotation, (0, item["index"]))
        view.delete_annotation()
        self.assertEqual(view.doc.annotations(0), [])
        self.assertTrue(view.doc.modified)
        view.doc.undo()
        self.assertEqual(len(view.doc.annotations(0)), 1)
        self.assertFalse(view.doc.modified)
        self.assertEqual(Path(workspace.library.get_path(document["id"])).read_bytes(), exported)


if __name__ == "__main__":
    unittest.main()
