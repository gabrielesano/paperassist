"""What a library keeps after removals, power cuts and damaged files."""
import errno
import gc
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch

from paperassist import paths, references
from paperassist.library import Library
from support import QtTestCase, make_pdf, needs_qt
from test_library import pdf


class LibraryCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.library = self.open_library()

    def open_library(self):
        library = Library(self.root / 'library')
        self.addCleanup(library.close)
        return library

    def add(self, width, name='paper.pdf'):
        return self.library.import_stream(io.BytesIO(pdf(width)), name)['id']

    def store_references(self, source, *refs):
        payload = {'references': list(refs), 'status': 'partial',
                   'extraction_version': references.EXTRACTION_VERSION,
                   'destination_version': references.DESTINATION_VERSION}
        with self.library._connect() as db:
            db.execute('INSERT OR REPLACE INTO reference_analyses VALUES (?, ?)', (str(source), json.dumps(payload)))


class RemovedIdentityTests(LibraryCase):
    def setUp(self):
        super().setUp()
        self.source, self.target = self.add(80), self.add(90)  # the target is the newest paper
        self.store_references(self.source, {'id': '1', 'raw': 'Smith, A. 2020, ApJ, 1, 2', 'authors': 'Smith',
                                            'year': '2020', 'doi': '', 'citation_count': 1})
        references.link(self.library, self.source, '1', self.target)

    def link(self):
        return references.get(self.library, self.source, allow_ocr=False)['references'][0]

    def test_another_pdf_never_takes_a_removed_id(self):
        self.library.remove_documents([self.target])
        self.assertNotEqual(self.add(100), self.target)
        ref = self.link()
        self.assertIsNone(ref['local_document_id'])
        self.assertTrue(ref['local_missing'])

    def test_the_same_pdf_comes_back_with_its_id_and_link(self):
        for _ in range(2):  # removing it again must work too
            self.library.remove_documents([self.target])
            unrelated = self.add(100)
            self.assertEqual(self.add(90), self.target)
            self.assertEqual(self.link()['local_document_id'], self.target)
            self.library.remove_documents([unrelated])

    def test_ids_taken_by_an_older_version_are_respected(self):
        self.library.remove_documents([self.target])
        with self.library._connect() as db:  # older versions know nothing of removed_documents
            columns = 'filename, size, title, pages, metadata_status, extracted'
            for document_id, sha in ((self.target, 'reused'), (10, 'higher')):
                db.execute(f'INSERT INTO documents (id, sha256, {columns}) '
                           f'SELECT ?, ?, {columns} FROM documents WHERE id = ?', (document_id, sha, self.source))
        self.assertEqual(self.add(90), 11)

    def test_an_existing_library_retires_the_ids_its_manual_links_still_name(self):
        with self.library._connect() as db:
            db.execute('DROP TABLE removed_documents')
            db.execute("INSERT INTO reference_analyses VALUES ('90', 'not json')")
            db.execute("INSERT INTO reference_analyses VALUES ('91', '[]')")
            db.execute("""INSERT INTO reference_analyses VALUES ('92', '{"references": [7]}')""")
        self.store_references(self.source,
                              {'manual_link': True, 'manual_target_id': 7},
                              {'manual_link': True, 'local_document_id': '8'},
                              {'manual_link': True, 'manual_target_id': self.target},
                              {'manual_link': True},  # no target: must not retire some new ID
                              {'manual_link': True, 'manual_target_id': 'x'},
                              {'manual_link': True, 'manual_target_id': 10 ** 30},
                              {'local_document_id': 30})
        reopened = self.open_library()
        with reopened._connect() as db:
            rows = [tuple(row) for row in db.execute('SELECT id, sha256 FROM removed_documents ORDER BY id')]
        self.assertEqual(rows, [(7, None), (8, None)])
        self.assertEqual(self.add(100), 9)

        self.store_references(self.source, {'manual_link': True, 'manual_target_id': 50})
        with self.open_library()._connect() as db:  # the backfill runs once
            self.assertEqual(db.execute('SELECT COUNT(*) FROM removed_documents').fetchone()[0], 2)


class DurableWriteTests(LibraryCase):
    def record(self, action):
        """File flushes and renames during action, each with what another process sees in the catalog."""
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def catalog():
            db = sqlite3.connect(self.library.db_path)
            try:
                return db.execute('SELECT COUNT(*), TOTAL(revision) FROM documents').fetchone()
            finally:
                db.close()

        def fsync(descriptor):
            kind = 'directory' if stat.S_ISDIR(os.fstat(descriptor).st_mode) else 'file'
            events.append((f'flush {kind}', catalog()))
            real_fsync(descriptor)

        def replace(source, target):
            events.append(('rename', catalog()))
            real_replace(source, target)

        with patch('os.fsync', fsync), patch('os.replace', replace):
            action()
        return events

    def expected(self, catalog):
        steps = ['flush file', 'rename'] + ([] if os.name == 'nt' else ['flush directory'])
        return [(step, catalog) for step in steps]

    def test_files_reach_the_disk_before_the_catalog_names_them(self):
        self.assertEqual(self.record(lambda: self.add(80)), self.expected((0, 0)))
        document = self.library.list_documents()[0]
        self.assertEqual(self.record(lambda: self.library.save_pdf(document['id'], pdf(80), 0)), self.expected((1, 0)))
        self.library.get_path(document['id'], annotated=False).unlink()
        self.assertEqual(self.record(lambda: self.add(80)), self.expected((1, 1)))  # the repaired original
        self.assertEqual(self.record(lambda: self.add(80)), [])  # a discarded duplicate costs no flush

    def test_a_failed_flush_changes_nothing(self):
        document_id = self.add(80)
        self.library.save_pdf(document_id, pdf(80) + b'\n%one', 0)
        with patch('os.fsync', side_effect=OSError('disk failure')):
            with self.assertRaisesRegex(OSError, 'disk failure'):
                self.library.save_pdf(document_id, pdf(80) + b'\n%two', 1)
            with self.assertRaisesRegex(OSError, 'disk failure'):
                self.add(90)
        self.assertEqual(self.library.read_pdf(document_id), (pdf(80) + b'\n%one', 1))
        self.assertEqual(self.library.document_ids(), [document_id])
        self.assertEqual([path.name for path in self.library.working.iterdir()], [f'{document_id}-1.pdf'])
        self.assertEqual([path.suffix for path in self.library.originals.iterdir()], ['.pdf'])

    @unittest.skipIf(os.name == 'nt', 'Windows does not flush directories')
    def test_a_file_system_that_cannot_flush_directories_still_publishes(self):
        real_fsync = os.fsync

        def fsync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError(errno.EINVAL, 'Invalid argument')
            real_fsync(descriptor)

        temp, target = self.root / 'temp', self.root / 'target'
        temp.write_bytes(b'bytes')
        with patch('os.fsync', fsync):
            paths.publish(temp, target)
        self.assertEqual(target.read_bytes(), b'bytes')


@needs_qt
class FileSourceSaveTests(unittest.TestCase):
    @unittest.skipIf(os.name == 'nt', 'Windows refuses to replace a read-only file')
    def test_a_read_only_file_is_still_replaced_and_keeps_its_permissions(self):
        from paperassist.native.source import FileSource

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'paper.pdf'
            path.write_bytes(pdf())
            path.chmod(0o444)
            source = FileSource(path)
            document = source.open()
            self.addCleanup(document.close)
            source.save(document)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o444)
            self.assertEqual(os.listdir(folder), ['paper.pdf'])


class DamagedRevisionTests(LibraryCase):
    def setUp(self):
        super().setUp()
        self.id = self.add(80)
        self.versions = [pdf(80), pdf(80) + b'\n%one', pdf(80) + b'\n%two']
        for revision in (0, 1):
            self.library.save_pdf(self.id, self.versions[revision + 1], revision)
        self.files = [self.library.get_path(self.id, annotated=False),
                      *(self.library.working / f'{self.id}-{revision}.pdf' for revision in (1, 2))]

    def test_an_older_version_is_read_only_on_request_and_the_next_save_keeps_the_damaged_file(self):
        self.files[2].write_bytes(b'')
        for strict in (lambda: self.library.read_pdf(self.id),
                       lambda: self.library.export_pdf(self.id, self.root / 'export.pdf')):
            with self.assertRaisesRegex(ValueError, 'revision has changed'):
                strict()
        self.assertEqual(self.library.newest_intact(self.id), 1)
        self.assertEqual(self.library.read_pdf(self.id, instead=(2, 1)), (self.versions[1], 2))
        self.assertEqual(self.library.save_pdf(self.id, self.versions[2], 2)['revision'], 3)
        self.assertEqual(self.files[2].read_bytes(), b'')
        self.assertEqual(self.library.read_pdf(self.id, instead=(2, 1)), (self.versions[2], 3))

    def test_the_search_for_an_intact_version_ends_at_the_original(self):
        document = self.library.get_document(self.id)
        self.files[2].unlink()
        self.files[1].write_bytes(b'%PDF-1.7 something else')
        self.assertEqual(self.library.newest_intact(self.id), 0)
        self.assertTrue(self.library.has_pdf(document))  # citing papers may still offer it
        with self.assertRaises(FileNotFoundError):
            self.library.get_path(self.id)
        self.files[0].write_bytes(b'')
        with self.assertRaisesRegex(FileNotFoundError, 'revision 2'):  # the current version's own error
            self.library.newest_intact(self.id)
        self.files[0].unlink()
        self.assertFalse(self.library.has_pdf(document))


@needs_qt
class OlderVersionWindowTests(QtTestCase):
    def setUp(self):
        super().setUp()
        from paperassist.native.window import MainWindow
        from paperassist.workspace import Workspace

        self.workspace = Workspace(self.dir / 'library')
        self.addCleanup(self.workspace.close)
        self.library = self.workspace.library
        source = make_pdf(self.dir / 'paper.pdf', pages=2)
        self.id = self.library.import_paths([source])['documents'][0]['id']
        original = source.read_bytes()
        self.versions = [original, original + b'\n%one\n', original + b'\n%two\n']
        for revision in (0, 1):
            self.library.save_pdf(self.id, self.versions[revision + 1], revision)
        self.damaged = self.library.get_path(self.id)
        self.window = MainWindow(self.client, self.workspace)
        self.addCleanup(self.cleanup_window, self.window)

    def open(self, accept=True):
        with patch.object(self.window, 'ask_older_version', return_value=accept) as ask:
            tab = self.window.open_library_document(self.id)
        return tab, ask

    def assert_refused(self, message):
        self.assertIsNone(self.window.tab())
        self.assertIn('Could not open', self.window.statusBar().currentMessage())
        self.assertIn(message, self.window.statusBar().currentMessage())

    def test_accepting_opens_the_older_version_until_something_newer_is_saved(self):
        self.damaged.write_bytes(b'')
        tab, ask = self.open()
        ask.assert_called_once_with(tab.title, 1, 2)
        document = tab.main.view.doc
        self.assertEqual(document.pdf.data, self.versions[1])
        document.hibernate()
        self.assertEqual(document.pdf.data, self.versions[1])  # a hidden tab reopens the same choice
        document.source.save(document.pdf)
        self.assertEqual(self.library.get_document(self.id)['revision'], 3)
        self.assertEqual(self.damaged.read_bytes(), b'')
        self.library.save_pdf(self.id, self.versions[2], 3)  # another view saves
        document.reload()
        self.assertEqual(document.pdf.data, self.versions[2])

    def test_declining_reports_the_damage(self):
        self.damaged.unlink()
        _, ask = self.open(accept=False)
        ask.assert_called_once()
        self.assert_refused('Missing saved PDF')

    def test_another_failure_is_not_blamed_on_the_saved_version(self):
        with patch('paperassist.native.source.Pdf', side_effect=ValueError('engine failure')):
            _, ask = self.open()
        ask.assert_not_called()
        self.assert_refused('engine failure')

    def test_nothing_readable_reports_the_current_error(self):
        for path in (*self.library.working.iterdir(), self.library.get_path(self.id, annotated=False)):
            path.write_bytes(b'')
        _, ask = self.open()
        ask.assert_not_called()
        self.assert_refused('revision has changed')

    def test_a_failed_opening_leaves_no_widget_behind(self):
        from paperassist.native.pane import Pane
        from shiboken6 import isValid

        for path in (*self.library.working.iterdir(), self.library.get_path(self.id, annotated=False)):
            path.write_bytes(b'')
        gc.collect()
        gc.disable()  # whatever the failure leaves unreachable must still be there to be found
        self.addCleanup(gc.enable)
        self.open()
        self.assert_refused('revision has changed')
        self.assertEqual([thing for thing in gc.get_objects() if type(thing) is Pane and isValid(thing)], [])

    def test_background_jobs_never_collect_garbage_in_their_own_thread(self):
        threads = []

        def record(phase, info):
            threads.append(threading.current_thread())

        gc.collect()
        gc.callbacks.append(record)
        self.addCleanup(gc.callbacks.remove, record)
        job = self.workspace.submit(lambda job, cancel: 'done')
        self.pump(lambda: self.workspace.job_status(job['id'])['status'] == 'completed')
        self.pump()  # what follows the result in the background thread has run too
        self.assertEqual([t for t in threads if t is not threading.main_thread()], [])

    def test_the_question_defaults_to_cancel_and_says_what_is_lost(self):
        from PySide6.QtWidgets import QMessageBox

        seen = []

        def answer(press):
            def run(box):
                seen.append((box.windowTitle(), box.text(), box.informativeText(), box.defaultButton().text()))
                next(button for button in box.buttons() if press in button.text()).click()
            return run

        with patch.object(QMessageBox, 'exec', answer('Open older version')):
            self.assertTrue(self.window.ask_older_version('A <b> title', 1, 2))
        with patch.object(QMessageBox, 'exec', answer('Cancel')):
            self.assertFalse(self.window.ask_older_version('A <b> title', 0, 2))
        self.assertIn('"A <b> title" is missing or damaged.', seen[0][1])
        self.assertIn('revision 1 of 2', seen[0][2])
        self.assertIn('original PDF, without its saved annotations', seen[1][2])
        self.assertIn('Cancel', seen[0][3])


if __name__ == '__main__':
    unittest.main()
