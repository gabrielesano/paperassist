"""Local PDF storage, metadata and notes."""

import hashlib
from contextlib import contextmanager
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import threading
import unicodedata
from collections.abc import Callable
from pathlib import Path

from pypdf import PdfReader

from . import paths
from .bibtex import export_documents_bibtex
from .citation import ARXIV_ID, first_surname, normalize_doi, pdf_name, reference_key, strip_arxiv_version
from .metadata import PARSER_VERSION, extract_metadata, useful

MAX_LABEL = 80
RESERVED_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", re.I)
# Names that say nothing about the paper; the document id is a better label than these.
GENERIC_NAME = re.compile(r"(?:download|document|file|untitled)[\d_()-]*|[\d_-]+|[0-9a-f]{16,}", re.I)
_SNAPSHOT_NAME = re.compile(r"^(\d+)-(\d+)\.pdf$")
_LIGHTWEIGHT_SELECT = """
    id, sha256, filename, source_path, size, title, authors, year, doi, pages,
    metadata_status, work_id, revision, created_at, stored_name, label, revision_sha256,
    json_extract(extracted, '$.verified.provider') AS verified_provider,
    json_extract(extracted, '$.refresh.message') AS refresh_message,
    json_extract(extracted, '$.sources') AS sources_json,
    json_extract(extracted, '$.manual') AS manual_json,
    CASE WHEN json_extract(extracted, '$.verified') IS NOT NULL THEN 1 ELSE 0 END AS has_verified
"""
_RESOLUTION_SELECT = """
    id, sha256, filename, source_path, size, title, authors, year, doi, pages,
    metadata_status, work_id, revision, created_at, stored_name, label, revision_sha256,
    json_extract(extracted, '$.candidates') AS candidates_json,
    json_extract(extracted, '$.verified') AS verified_json,
    json_extract(extracted, '$.manual') AS manual_json,
    json_extract(extracted, '$.sources') AS sources_json,
    CASE WHEN metadata_status = 'corrected' AND json_extract(extracted, '$.manual') IS NULL
         THEN json_extract(extracted, '$.title') END AS extracted_title,
    CASE WHEN metadata_status = 'corrected' AND json_extract(extracted, '$.manual') IS NULL
         THEN json_extract(extracted, '$.authors') END AS extracted_authors,
    CASE WHEN metadata_status = 'corrected' AND json_extract(extracted, '$.manual') IS NULL
         THEN json_extract(extracted, '$.year') END AS extracted_year
"""


def _fts_expr(prefix: str = "") -> str:
    p = f"{prefix}." if prefix else ""
    return (
        f"COALESCE({p}title,'') || ' ' || COALESCE({p}label,'') || ' ' || COALESCE({p}authors,'') || ' ' || "
        f"COALESCE(CAST({p}year AS TEXT),'') || ' ' || COALESCE({p}doi,'') || ' ' || COALESCE({p}filename,'') || ' ' || "
        f"COALESCE({p}metadata_status,'') || ' ' || COALESCE(json_extract({p}extracted, '$.verified.arxiv_id'),'') || ' ' || "
        f"COALESCE(json_extract({p}extracted, '$.verified.bibcode'),'') || ' ' || "
        f"COALESCE(json_extract({p}extracted, '$.candidates.arxiv'),'') || "
        f"CASE WHEN {p}metadata_status IN ('needs_review', 'incomplete') THEN ' Metadata needs review' ELSE '' END"
    )


def _normalize_session(payload) -> dict | None:
    if not isinstance(payload, dict) or payload.get("version") != 1:
        return None
    raw_tabs = payload.get("tabs")
    if not isinstance(raw_tabs, list):
        return None
    tabs = []
    for entry in raw_tabs:
        if not isinstance(entry, dict):
            continue
        main_id = entry.get("main_id")
        if type(main_id) is not int or main_id <= 0:
            continue
        quick_id = entry.get("quick_id")
        if quick_id is not None and (type(quick_id) is not int or quick_id <= 0):
            quick_id = None
        label = entry.get("label")
        label = " ".join(label.split())[:MAX_LABEL] if isinstance(label, str) else ""
        active_pane = entry.get("active_pane")
        if active_pane not in ("main", "quick") or quick_id is None:
            active_pane = "main"
        raw_shares = entry.get("shares") if isinstance(entry.get("shares"), dict) else {}
        shares = {}
        for axis, default in (("vertical", 0.4), ("horizontal", 0.5)):
            value = raw_shares.get(axis, default)
            shares[axis] = (
                max(0.2, min(0.75, float(value)))
                if type(value) in (int, float) and math.isfinite(value)
                else default
            )
        tabs.append({
            "main_id": main_id,
            "quick_id": quick_id,
            "label": label,
            "active_pane": active_pane,
            "shares": shares,
        })
    active_tab = payload.get("active_tab", 0)
    if type(active_tab) is not int or active_tab < 0:
        active_tab = 0
    active_tab = min(active_tab, len(tabs) - 1) if tabs else 0
    return {"version": 1, "active_tab": active_tab, "tabs": tabs}


def safe_filename(name: str) -> str:
    """Portable PDF file name (Linux, macOS, Windows), or '' when nothing meaningful is left."""
    name = re.sub(r"\.pdf$", "", unicodedata.normalize("NFC", name), flags=re.I)
    name = "".join("\0" if c in '<>:"/\\|?*' or c.isspace() or unicodedata.category(c) in ("Cc", "Cf", "Cs") else c
                   for c in name)
    stem = re.sub(r"\0+", "_", name)[:120]
    while len(stem.encode()) > 200:  # file systems limit bytes, not characters
        stem = stem[:-1]
    # Leading dots would hide the file; Windows drops trailing dots and spaces.
    stem = stem.strip("._ ")
    if not stem or GENERIC_NAME.fullmatch(stem):
        return ""
    return f"_{stem}.pdf" if RESERVED_NAME.fullmatch(stem) else f"{stem}.pdf"


FIELDS = ("title", "authors", "year", "doi")


def sync_manual_links(db, source_id: str, refs: list[dict]) -> None:
    """Keep the indexed manual-link projection in lockstep with reference_analyses."""
    source = str(source_id)
    db.execute("DELETE FROM reference_manual_links WHERE source_id = ?", (source,))
    rows = []
    for ref in refs:
        target = ref.get("manual_target_id") or ref.get("local_document_id")
        if (ref.get("manual_link") and not ref.get("legacy") and not ref.get("local_invalid")
                and target and str(target) != source):
            rows.append((source, reference_key(ref.get("raw", "")), str(target)))
    if rows:
        db.executemany("INSERT OR IGNORE INTO reference_manual_links VALUES (?, ?, ?)", rows)


def _create_removed_documents(db):
    """Retired document IDs, so that an ID only ever stands for one exact PDF.

    Earlier versions removed papers without recording them, but a manual reference link
    may still name one: those IDs are retired here, their PDF unknown. One transaction
    covers the table and this backfill, so an interrupted first run repeats both.
    """
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("CREATE TABLE IF NOT EXISTS removed_documents (id INTEGER PRIMARY KEY, sha256 TEXT)")
    targets = set()
    for (payload,) in db.execute("SELECT payload FROM reference_analyses").fetchall():
        try:
            for ref in json.loads(payload)["references"]:
                if ref.get("manual_link"):
                    target = str(ref.get("manual_target_id") or ref.get("local_document_id"))
                    # Anything else would fail to insert, or (NULL) silently retire a new ID.
                    if target.isdecimal() and len(target) < 16:
                        targets.add(int(target))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    db.executemany("""INSERT OR IGNORE INTO removed_documents (id)
        SELECT ?1 WHERE NOT EXISTS (SELECT 1 FROM documents WHERE id = ?1)""", [(target,) for target in targets])


def _work_identifiers(doi: str | None, metadata: dict) -> list[tuple[str, str]]:
    found = []
    if doi:
        doi_lower = doi.lower()
        found.append(("doi", doi_lower))
        if doi_lower.startswith("10.48550/arxiv."):
            aid = strip_arxiv_version(doi_lower.removeprefix("10.48550/arxiv."))
            if ARXIV_ID.fullmatch(aid):
                found.append(("arxiv", aid))
    verified = metadata.get("verified") or {}
    if not ("doi" in metadata.get("manual", []) and not doi):
        aid = strip_arxiv_version(verified.get("arxiv_id") or "")
        if aid and ARXIV_ID.fullmatch(aid) and ("arxiv", aid) not in found:
            found.append(("arxiv", aid))
        bib = str(verified.get("bibcode") or "").strip().lower()
        if bib and ("bibcode", bib) not in found:
            found.append(("bibcode", bib))
    return found


def manual_fields(document) -> list[str]:
    """The fields the user typed; no automatic source may replace them."""
    metadata = document.get("metadata") or {}
    if "manual" in metadata:
        return metadata["manual"]
    if document.get("metadata_status") != "corrected":
        return []
    # A paper corrected before fields were recorded: a value is the user's unless stored automatic
    # evidence explains it, because guessing "automatic" would let a refresh overwrite a real correction.
    verified = metadata.get("verified") or {}
    return [key for key in FIELDS if document.get(key) not in (None, "")
            and document[key] not in (metadata.get(key) if key != "doi" else None, verified.get(key))]


def _recorded(document, metadata):
    """Persist an inferred legacy list, because later rereads replace the evidence it was inferred from."""
    if "manual" in metadata or document["metadata_status"] != "corrected":
        return metadata
    return {**metadata, "manual": manual_fields(document)}


def _ocr_candidates(metadata):
    """Keep OCR evidence across a native reparse without making its identifiers authoritative."""
    ocr = metadata.get("ocr") or {}
    candidates = {key: list(values) for key, values in metadata.get("candidates", {}).items()}
    for key, values in ocr.get("candidates", {}).items():
        candidates[key] = list(dict.fromkeys([*candidates.get(key, []), *values]))
    identifiers = {key: dict(values) for key, values in metadata.get("identifier_sources", {}).items()}
    for key, values in ocr.get("identifier_sources", {}).items():
        identifiers[key] = {**values, **identifiers.get(key, {})}
    return {**metadata, "candidates": candidates, "identifier_sources": identifiers}


def _local_metadata(document, extracted):
    metadata = _ocr_candidates({**document["metadata"], **extracted})
    values = {key: extracted.get(key) for key in ("title", "authors", "year")}
    values["year"] = values["year"] or document["year"]
    previous = document["metadata"].get("sources", {})
    metadata["sources"] = dict(metadata.get("sources", {}))
    for key in ("title", "authors"):
        if str(previous.get(key, "")).startswith("ocr") and (
                not values[key] or key == "title" and metadata["sources"].get(key) in ("filename", "arxiv_id")):
            values[key] = document[key]
            metadata["sources"][key] = previous[key]
    if values["year"] and not extracted.get("year") and previous.get("year"):
        metadata["sources"]["year"] = previous["year"]
    metadata = _recorded(document, metadata)
    if document["metadata_status"] == "verified":  # the provider's values win over a reread
        values = {key: document[key] for key in values}
        metadata["sources"] = dict(previous)
    for key in metadata.get("manual", []):
        if key in values:
            values[key] = document[key]
        metadata["sources"][key] = "manual"
    if any(str(source).startswith("ocr") for source in metadata["sources"].values()):
        metadata["header_text"] = (metadata.get("ocr") or {}).get("header_text") or metadata.get("header_text", "")
    return values, metadata


def _store_local(db, document, extracted):
    """Write a reread. Fields the user typed, and a verified paper's fields, keep their values."""
    values, metadata = _local_metadata(document, extracted)
    db.execute("UPDATE documents SET extracted = ? WHERE id = ?", (json.dumps(metadata), document["id"]))
    if document["metadata_status"] != "verified":
        status = "corrected" if metadata.get("manual") else "needs_review"
        db.execute("UPDATE documents SET title = ?, authors = ?, year = ?, metadata_status = ? WHERE id = ?",
                   (values["title"], values["authors"], values["year"], status, document["id"]))


def pdf_files(paths, errors: list[dict] | None = None) -> list[Path]:
    """The PDFs under these files and folders: no symlinks, any case of .pdf."""
    found = []
    for path in map(Path, paths):
        try:
            if path.is_symlink():
                continue
            if path.is_dir():
                with os.scandir(path) as entries:
                    found += pdf_files(sorted(Path(entry.path) for entry in entries), errors)
            elif path.is_file() and path.suffix.lower() == ".pdf":
                found.append(path)
            elif not path.exists():
                raise FileNotFoundError(path)
        except OSError as exc:
            if errors is not None:
                errors.append({"path": str(path), "error": str(exc)})
    return found


class Library:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.originals = self.data_dir / "originals"
        self.working = self.data_dir / "working"
        self.originals.mkdir(exist_ok=True)
        self.working.mkdir(exist_ok=True)
        self.db_path = self.data_dir / "library.sqlite3"
        self._lock = threading.RLock()
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: list[sqlite3.Connection] = []
        with self._connect() as db:
            had_manual_links = bool(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reference_manual_links'"
            ).fetchone())
            had_removed_documents = bool(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'removed_documents'"
            ).fetchone())
            db.executescript("""
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE,
                    filename TEXT NOT NULL, source_path TEXT, size INTEGER NOT NULL,
                    title TEXT NOT NULL, authors TEXT NOT NULL DEFAULT '', year INTEGER,
                    doi TEXT, pages INTEGER NOT NULL, metadata_status TEXT NOT NULL,
                    extracted TEXT NOT NULL, work_id INTEGER, revision INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    stored_name TEXT, label TEXT NOT NULL DEFAULT '', revision_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS works (
                    id INTEGER PRIMARY KEY, preferred_file_id INTEGER REFERENCES documents(id)
                );
                CREATE TABLE IF NOT EXISTS work_identifiers (
                    work_id INTEGER NOT NULL REFERENCES works(id),
                    scheme TEXT NOT NULL, value TEXT NOT NULL, UNIQUE(scheme, value)
                );
                CREATE TABLE IF NOT EXISTS notes (
                    document_id INTEGER PRIMARY KEY REFERENCES documents(id),
                    content TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS document_views (
                    document_id INTEGER PRIMARY KEY REFERENCES documents(id),
                    content TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bookmarks (
                    document_id INTEGER PRIMARY KEY REFERENCES documents(id),
                    content TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reference_analyses (source_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS reference_manual_links (
                    source_id TEXT NOT NULL,
                    raw_key TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    PRIMARY KEY (source_id, raw_key, target_id)
                );
                CREATE INDEX IF NOT EXISTS reference_manual_links_raw ON reference_manual_links(raw_key);
                CREATE TABLE IF NOT EXISTS publication_evidence_v4 (sha TEXT PRIMARY KEY, payload TEXT NOT NULL);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
            if "stored_name" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN stored_name TEXT")
            if "label" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN label TEXT NOT NULL DEFAULT ''")
            if "revision_sha256" not in columns:
                db.execute("ALTER TABLE documents ADD COLUMN revision_sha256 TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS documents_stored_name ON documents(stored_name)")
            new_expr = _fts_expr("NEW")
            db.executescript(f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(search_text, tokenize='trigram');
                CREATE TRIGGER IF NOT EXISTS documents_fts_insert AFTER INSERT ON documents BEGIN
                    INSERT INTO documents_fts(rowid, search_text) VALUES (NEW.id, {new_expr});
                END;
                CREATE TRIGGER IF NOT EXISTS documents_fts_update AFTER UPDATE ON documents BEGIN
                    DELETE FROM documents_fts WHERE rowid = OLD.id;
                    INSERT INTO documents_fts(rowid, search_text) VALUES (NEW.id, {new_expr});
                END;
                CREATE TRIGGER IF NOT EXISTS documents_fts_delete AFTER DELETE ON documents BEGIN
                    DELETE FROM documents_fts WHERE rowid = OLD.id;
                END;
            """)
            fts_count = db.execute("SELECT COUNT(*) FROM documents_fts").fetchone()[0]
            doc_count = db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            if fts_count != doc_count:
                db.execute("DELETE FROM documents_fts")
                db.execute(f"INSERT INTO documents_fts(rowid, search_text) SELECT id, {_fts_expr()} FROM documents")
            if not had_manual_links:
                for source_id, payload in db.execute("SELECT source_id, payload FROM reference_analyses").fetchall():
                    try:
                        refs = json.loads(payload).get("references", [])
                    except (ValueError, TypeError, AttributeError):
                        continue
                    if isinstance(refs, list):
                        sync_manual_links(db, source_id, refs)
                for row in db.execute(
                        "SELECT id, doi, work_id, extracted FROM documents WHERE metadata_status IN ('verified', 'corrected')"
                ).fetchall():
                    try:
                        metadata = json.loads(row["extracted"])
                    except (ValueError, TypeError):
                        metadata = {}
                    identifiers = _work_identifiers(row["doi"], metadata)
                    if not identifiers:
                        continue
                    work_id = row["work_id"]
                    if work_id is None:
                        for scheme, val in identifiers:
                            found = db.execute("SELECT work_id FROM work_identifiers WHERE scheme = ? AND value = ?",
                                               (scheme, val)).fetchone()
                            if found:
                                work_id = found[0]
                                break
                    if work_id is None:
                        work_id = db.execute("INSERT INTO works (preferred_file_id) VALUES (?)", (row["id"],)).lastrowid
                    if row["work_id"] != work_id:
                        db.execute("UPDATE documents SET work_id = ? WHERE id = ?", (work_id, row["id"]))
                    for scheme, val in identifiers:
                        db.execute("INSERT OR IGNORE INTO work_identifiers VALUES (?, ?, ?)", (work_id, scheme, val))
            if not had_removed_documents:
                _create_removed_documents(db)
        self._reconcile()
        # Release the init connection so constructing Library() alone leaves no WAL sidecars or locks.
        self.close()

    def close(self) -> None:
        conn_lock = getattr(self, "_conn_lock", None)
        if conn_lock is None:
            return
        with conn_lock:
            connections = list(self._connections)
            self._connections.clear()
        for db in connections:
            try:
                db.close()
            except sqlite3.Error:
                pass
        self._local = threading.local()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def __del__(self):
        self.close()

    @contextmanager
    def _connect(self):
        db = getattr(self._local, "db", None)
        if db is None:
            # Each thread keeps its own connection; check_same_thread=False lets close() clean up across threads.
            db = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("PRAGMA busy_timeout = 30000")
                db.execute("PRAGMA foreign_keys = ON")
            except BaseException:
                # An exception traceback can retain the connection and lock a corrupt DB on Windows.
                db.close()
                raise
            self._local.db = db
            self._local.depth = 0
            with self._conn_lock:
                self._connections.append(db)
        depth = self._local.depth
        self._local.depth = depth + 1
        try:
            if depth == 0:
                with db:
                    yield db
            else:
                yield db
        finally:
            self._local.depth = depth

    @staticmethod
    def _document(row):
        result = dict(row)
        result["metadata"] = json.loads(result.pop("extracted"))
        return result

    @staticmethod
    def _lightweight_document(row):
        result = dict(row)
        verified_provider = result.pop("verified_provider", None)
        refresh_message = result.pop("refresh_message", None)
        sources_json = result.pop("sources_json", None)
        manual_json = result.pop("manual_json", None)
        has_verified = result.pop("has_verified", 0)
        result.pop("_search_text", None)
        metadata = {"sources": json.loads(sources_json) if sources_json else {}}
        if has_verified or verified_provider:
            metadata["verified"] = {"provider": verified_provider}
        if refresh_message:
            metadata["refresh"] = {"message": refresh_message}
        if manual_json is not None:
            metadata["manual"] = json.loads(manual_json)
        result["metadata"] = metadata
        return result

    @staticmethod
    def _resolution_document(row):
        result = dict(row)
        candidates_json = result.pop("candidates_json", None)
        verified_json = result.pop("verified_json", None)
        manual_json = result.pop("manual_json", None)
        sources_json = result.pop("sources_json", None)
        extracted_title = result.pop("extracted_title", None)
        extracted_authors = result.pop("extracted_authors", None)
        extracted_year = result.pop("extracted_year", None)
        metadata = {
            "candidates": json.loads(candidates_json) if candidates_json else {},
            "sources": json.loads(sources_json) if sources_json else {},
        }
        if verified_json is not None:
            metadata["verified"] = json.loads(verified_json)
        if manual_json is not None:
            metadata["manual"] = json.loads(manual_json)
        if extracted_title is not None:
            metadata["title"] = extracted_title
        if extracted_authors is not None:
            metadata["authors"] = extracted_authors
        if extracted_year is not None:
            metadata["year"] = extracted_year
        result["metadata"] = metadata
        return result

    @staticmethod
    def _search_blob(doc: dict) -> str:
        verified = doc["metadata"].get("verified") or {}
        fields = [str(doc.get(key) or "") for key in
                  ("title", "label", "authors", "year", "doi", "filename", "metadata_status")]
        fields.extend(str(verified.get(key) or "") for key in ("arxiv_id", "bibcode"))
        fields.extend(doc["metadata"].get("candidates", {}).get("arxiv", []))
        if doc["metadata_status"] in ("needs_review", "incomplete"):
            fields.append("Metadata needs review")
        return " ".join(fields)

    @staticmethod
    def _stored_name(doc) -> str:
        # Libraries created before readable names keep <sha256>.pdf until the next open.
        return doc["stored_name"] or f'{doc["sha256"]}.pdf'

    @staticmethod
    def _base_name(doc) -> str:
        """The name shown in the file manager: the identified paper, else the name the user gave."""
        verified = doc["metadata"].get("verified")
        if doc["year"] and (doc["metadata_status"] == "verified" or (verified and doc["metadata_status"] == "corrected")):
            # A user correction wins over the provider's author, but keeps the identified journal reference.
            surname = "" if "authors" in manual_fields(doc) else (verified or {}).get("first_author")
            try:
                name = safe_filename(pdf_name(surname or first_surname(doc["authors"]), doc["year"], (verified or {}).get("publication")))
            except (KeyError, IndexError, TypeError):
                name = ""
            if name:
                return name
        return safe_filename(doc["filename"]) or f'Untitled_{doc["id"]}.pdf'

    def _free_name(self, db, doc, base: str) -> str:
        """Add _2, _3, ... until no other file matches, ignoring case as macOS and Windows do."""
        own = self._stored_name(doc)
        used = {(row[1] or row[0] + ".pdf").lower() for row in
                db.execute("SELECT sha256, stored_name FROM documents WHERE id != ?", (doc["id"],))}
        used |= {name.lower() for name in os.listdir(self.originals) if name != own}
        name, number = base, 1
        while name.lower() in used:
            number += 1
            name = f"{base[:-4]}_{number}.pdf"
        return name

    def _rename(self, document_id: int) -> None:
        """Move the original to its current readable name; a locked file just keeps the old one until the next try."""
        with self._lock:
            with self._connect() as db:
                doc = self._document(db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone())
                base = self._base_name(doc)
                current = self._stored_name(doc)
                # A numbered variant (Name_2.pdf) of the wanted name is already right; do not churn.
                if re.fullmatch(re.escape(base[:-4]) + r"(?:_\d+)?\.pdf", current, re.I):
                    return
                new = self._free_name(db, doc, base)
            old, target = self.originals / current, self.originals / new
            if not old.is_file():
                return
            try:
                os.replace(old, target)  # `new` is free, so nothing is overwritten
            except OSError:
                return
            try:
                with self._connect() as db:
                    db.execute("UPDATE documents SET stored_name = ? WHERE id = ?", (new, document_id))
            except sqlite3.Error:
                os.replace(target, old)
                raise

    def _reconcile(self) -> None:
        """Finish an interrupted rename, then give legacy <sha256>.pdf originals readable names."""
        with self._connect() as db:
            rows = db.execute("SELECT id, sha256, stored_name FROM documents").fetchall()
        files = {entry.name for entry in os.scandir(self.originals) if entry.is_file() and entry.name.lower().endswith(".pdf")}
        names = {row["id"]: row["stored_name"] or row["sha256"] + ".pdf" for row in rows}
        strays = sorted(files - set(names.values()))
        # A crash between the file move and the database update leaves a missing file and a stray one.
        # Hashing is the only safe way to tell which stray belongs to which row, so do it only then.
        for row in rows:
            if strays and names[row["id"]] not in files:
                for name in strays:
                    with open(self.originals / name, "rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"]:
                            with self._connect() as db:
                                db.execute("UPDATE documents SET stored_name = ? WHERE id = ?",
                                           (None if name == row["sha256"] + ".pdf" else name, row["id"]))
                            strays.remove(name)
                            break
        with self._connect() as db:
            legacy = [row[0] for row in db.execute("SELECT id FROM documents WHERE stored_name IS NULL")]
        for document_id in legacy:
            self._rename(document_id)

    def list_documents(self, query: str = "", *, lightweight: bool = False) -> list[dict]:
        """Papers containing every word of the query, in any order; all papers for a blank query."""
        words = query.split()
        needles = [word.casefold() for word in words]
        cols = _LIGHTWEIGHT_SELECT if lightweight else "*"
        if lightweight and words:
            cols += ", (SELECT search_text FROM documents_fts WHERE rowid = documents.id) AS _search_text"
        # The trigram index cannot look up words under three characters; the filter below checks all of them.
        match = " AND ".join('"' + word.replace('"', '""') + '"' for word in words if len(word) >= 3)
        where = " WHERE id IN (SELECT rowid FROM documents_fts WHERE documents_fts MATCH ?)" if match else ""
        sql = f"SELECT {cols} FROM documents{where} ORDER BY title COLLATE NOCASE, id"
        with self._connect() as db:
            rows = db.execute(sql, (match,) if match else ()).fetchall()
        documents = []
        for row in rows:
            if lightweight:
                text = (row["_search_text"] or "") if words else ""
                doc = self._lightweight_document(row)
            else:
                doc = self._document(row)
                text = self._search_blob(doc) if words else ""
            text = text.casefold()
            if all(needle in text for needle in needles):
                documents.append(doc)
        return documents

    def list_resolution_documents(self) -> list[dict]:
        """Lean projection for reference matching without loading header_text, ocr, or evidence."""
        sql = f"SELECT {_RESOLUTION_SELECT} FROM documents ORDER BY title COLLATE NOCASE, id"
        with self._connect() as db:
            rows = db.execute(sql).fetchall()
        return [self._resolution_document(row) for row in rows]

    def status_counts(self) -> tuple[int, list[int]]:
        with self._connect() as db:
            rows = db.execute("SELECT id, metadata_status FROM documents ORDER BY title COLLATE NOCASE, id").fetchall()
        review_ids = [row["id"] for row in rows if row["metadata_status"] in ("needs_review", "incomplete")]
        return len(rows), review_ids

    def document_ids(self) -> list[int]:
        with self._connect() as db:
            return [row[0] for row in db.execute("SELECT id FROM documents ORDER BY title COLLATE NOCASE, id").fetchall()]

    def _superseded_snapshot_paths(self) -> list[tuple[Path, int]]:
        verified_revs: dict[int, int | None] = {}
        targets: list[tuple[Path, int]] = []
        with os.scandir(self.working) as entries:
            for entry in entries:
                if not entry.is_file():
                    continue
                match = _SNAPSHOT_NAME.fullmatch(entry.name)
                if not match:
                    continue
                doc_id, file_rev = int(match.group(1)), int(match.group(2))
                if file_rev < 1:
                    continue
                if doc_id not in verified_revs:
                    try:
                        doc = self.get_document(doc_id)
                        rev = doc["revision"]
                        if rev > 1 and self._pdf_path(doc, rev).is_file():
                            self._read_pdf(doc, rev)
                            verified_revs[doc_id] = rev
                        else:
                            verified_revs[doc_id] = None
                    except (KeyError, FileNotFoundError, ValueError, OSError):
                        verified_revs[doc_id] = None
                current_rev = verified_revs[doc_id]
                if current_rev is not None and 1 <= file_rev < current_rev:
                    try:
                        size = entry.stat().st_size
                    except OSError:
                        size = 0
                    targets.append((Path(entry.path), size))
        return targets

    def superseded_snapshots(self) -> dict:
        with self._lock:
            targets = self._superseded_snapshot_paths()
            return {"count": len(targets), "bytes": sum(size for _, size in targets)}

    def compact_snapshots(self) -> dict:
        with self._lock:
            removed = bytes_freed = 0
            for path, size in self._superseded_snapshot_paths():
                try:
                    path.unlink()
                except OSError:
                    continue
                removed += 1
                bytes_freed += size
            return {"removed": removed, "bytes_freed": bytes_freed}

    def get_session(self) -> dict | None:
        try:
            data = json.loads((self.data_dir / "session.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return _normalize_session(data)

    def save_session(self, payload: dict) -> None:
        normalized = _normalize_session(payload)
        if normalized is None:
            raise ValueError("Invalid session payload")
        paths.write_json_atomic(self.data_dir / "session.json", normalized)

    def export_bibtex(self, document_ids: list[int]) -> tuple[str, int, int]:
        if not isinstance(document_ids, (list, tuple, set)) or any(type(v) is not int or v <= 0 for v in document_ids):
            raise ValueError("document_ids must contain positive integers")
        ids = list(dict.fromkeys(document_ids))
        if not ids:
            return "", 0, 0
        documents = [self.get_document(doc_id) for doc_id in ids]
        return export_documents_bibtex(documents)

    def default_export_name(self, document_id: int) -> str:
        return self._base_name(self.get_document(document_id))

    def export_pdf(self, document_id: int, target_path: str | Path, *, annotated: bool = True,
                   transform: Callable[[bytes], bytes] | None = None) -> Path:
        """Write a copy of the paper outside the library; transform, if given, changes the copy only."""
        target = Path(target_path).expanduser()
        if not target.name or target.name in (".", ".."):
            raise ValueError("Choose a valid PDF filename.")
        parent = target.parent.resolve(strict=True)
        if not parent.is_dir():
            raise ValueError("Destination folder does not exist.")
        dest = parent / target.name
        library_root = self.data_dir.resolve()
        if dest == library_root or library_root in dest.parents:
            raise ValueError("Choose a destination outside the PaperAssist library folder.")
        data, _ = self.read_pdf(document_id, annotated=annotated)
        if transform:
            data = transform(data)
        fd, temp_name = tempfile.mkstemp(dir=parent, suffix=".part")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
            os.replace(temp, dest)
            return dest
        finally:
            temp.unlink(missing_ok=True)

    def remove_documents(self, document_ids: list[int]) -> int:
        """Delete library copies, annotations, notes, and cached analyses for these document IDs."""
        if not isinstance(document_ids, (list, tuple, set)) or any(type(v) is not int or v <= 0 for v in document_ids):
            raise ValueError("document_ids must contain positive integers")
        ids = list(dict.fromkeys(document_ids))
        if not ids:
            return 0
        with self._lock:
            docs = [self.get_document(doc_id) for doc_id in ids]
            files = [self._pdf_path(doc, 0) for doc in docs]
            pattern = re.compile(rf"(?:{'|'.join(map(str, ids))})-\d+\.pdf")
            with os.scandir(self.working) as entries:
                files.extend(Path(entry.path) for entry in entries if entry.is_file() and pattern.fullmatch(entry.name))
            placeholders = ",".join("?" * len(ids))
            str_ids = [str(doc_id) for doc_id in ids]
            shas = [doc["sha256"] for doc in docs if doc.get("sha256")]
            work_ids = list({doc["work_id"] for doc in docs if doc.get("work_id") is not None})
            with self._connect() as db:
                for work_id in work_ids:
                    db.execute(
                        f"""UPDATE works SET preferred_file_id = (
                                SELECT id FROM documents WHERE work_id = ? AND id NOT IN ({placeholders}) ORDER BY id LIMIT 1
                            )
                            WHERE id = ? AND preferred_file_id IN ({placeholders})""",
                        (work_id, *ids, work_id, *ids),
                    )
                for table, column in (("notes", "document_id"), ("document_views", "document_id"), ("bookmarks", "document_id")):
                    db.execute(f"DELETE FROM {table} WHERE {column} IN ({placeholders})", ids)
                db.execute(f"DELETE FROM reference_analyses WHERE source_id IN ({placeholders})", str_ids)
                db.execute(
                    f"DELETE FROM reference_manual_links WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders})",
                    (*str_ids, *str_ids),
                )
                if shas:
                    sha_placeholders = ",".join("?" * len(shas))
                    db.execute(f"DELETE FROM publication_evidence_v4 WHERE sha IN ({sha_placeholders})", shas)
                db.execute(f"INSERT OR REPLACE INTO removed_documents (id, sha256) "
                           f"SELECT id, sha256 FROM documents WHERE id IN ({placeholders})", ids)
                db.execute(f"DELETE FROM documents WHERE id IN ({placeholders})", ids)
            for path in files:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            return len(docs)

    def get_document(self, document_id: int) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        if row is None:
            raise KeyError(document_id)
        return self._document(row)

    def import_paths(self, paths: list[str | Path], progress=None, cancel=None) -> dict:
        result = {"documents": [], "imported": 0, "duplicates": 0, "errors": [], "cancelled": False}
        found = pdf_files(paths, result["errors"])
        for index, path in enumerate(found):
            if cancel is not None and cancel.is_set():
                result["cancelled"] = True
                break
            try:
                with path.open("rb") as stream:
                    doc = self._import_stream(stream, path.name, str(path.resolve()))
                result["documents"].append(doc)
                result["duplicates" if doc["duplicate"] else "imported"] += 1
            except Exception as exc:
                result["errors"].append({"path": str(path), "error": str(exc)})
            if progress:
                progress(index + 1, len(found))
        return result

    def import_stream(self, stream, filename: str) -> dict:
        return self._import_stream(stream, filename, None)

    def open_file(self, path: str | Path) -> dict:
        """Reuse this library's original/current revision, or import a managed copy of an external file."""
        path = Path(path).expanduser()
        path = path.parent.resolve() / path.name
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or path.suffix.lower() != '.pdf':
            raise ValueError('Choose a PDF file, not a folder or another file type.')
        # A replaced managed filename still belongs to its catalog entry, even if it is a symlink.
        if self._managed_path(path):
            return self._open_managed(path)
        if self._managed_path(resolved):
            return self._open_managed(resolved)
        with resolved.open('rb') as stream:
            document = self._import_stream(stream, resolved.name, str(resolved))
        if document['duplicate']:
            # A damaged current revision must not keep the paper shut: the reader offers an older one.
            self.newest_intact(document['id'])
        return document

    @staticmethod
    def _managed_path(path):
        return path.parent.name in ('originals', 'working') and (path.parent.parent / 'library.sqlite3').is_file()

    def _open_managed(self, path):
        if path.parent.parent != self.data_dir.resolve():
            raise ValueError('This PDF belongs to another PaperAssist library. Open that library to use it.')
        original = path.parent.name == 'originals'
        with self._connect() as db:
            if original:
                lookup = ("SELECT * FROM documents WHERE {} = ? "
                          "OR (sha256 = ? AND nullif(stored_name, '') IS NULL)")
                row = db.execute(lookup.format('stored_name'), (path.name, path.stem)).fetchone()
                if row is None and os.name == 'nt':
                    # Match Windows paths with a different case, including Unicode filenames.
                    db.create_function('filename_lower', 1, lambda name: name and name.lower())
                    row = db.execute(lookup.format('filename_lower(stored_name)'),
                                     (path.name.lower(), path.stem.lower())).fetchone()
            else:
                document_id = path.stem.rpartition('-')[0]
                row = db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        if row is not None:
            document = self._document(row)
            revision = document['revision']
            expected = self._pdf_path(document, 0 if original else revision)
            if (original or revision) and path == expected.parent.resolve() / expected.name:
                # Only the requested file must be intact; a damaged revision is reported when the paper opens.
                self._read_pdf(document, 0 if original else revision)
                return document
        raise ValueError('This managed PDF is missing from the catalog or is an older revision. Open the paper from Library.')

    def _import_stream(self, stream, filename, source_path):
        filename = Path(filename.replace("\\", "/")).name or "document.pdf"
        with self._lock:
            fd, temp = tempfile.mkstemp(dir=self.originals, suffix=".part")
            temp = Path(temp)
            try:
                digest = hashlib.sha256()
                size = 0
                with os.fdopen(fd, "wb") as output:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                        output.write(chunk)
                sha = digest.hexdigest()
                with self._connect() as db:
                    row = db.execute("SELECT * FROM documents WHERE sha256 = ?", (sha,)).fetchone()
                    if row:
                        doc = self._document(row)
                        dest = self._pdf_path(doc, 0)
                        verified_copy = temp
                        if not dest.exists():  # repair an original that was deleted from disk
                            name = row["stored_name"] or self._free_name(db, doc, self._base_name(doc))
                            dest = self.originals / name
                            paths.publish(temp, dest)
                            db.execute("UPDATE documents SET stored_name = ? WHERE id = ?", (name, row["id"]))
                            verified_copy = dest
                        if doc["metadata"].get("parser_version", 0) < PARSER_VERSION:
                            _store_local(db, doc, extract_metadata(verified_copy, doc["filename"]))
                        result = self._document(db.execute("SELECT * FROM documents WHERE id = ?", (row["id"],)).fetchone())
                        result["duplicate"] = True
                        return result
                    with temp.open("rb") as check:
                        if not check.read(1024).lstrip().startswith(b"%PDF-"):
                            raise ValueError("File is not a PDF")
                    metadata = extract_metadata(temp, filename)
                    # An ID stands for one exact PDF for good: saved reference links name it. A removed PDF
                    # takes its own ID back; any other gets one above all IDs ever used. Older app versions
                    # do not fill removed_documents, so both tables are always consulted.
                    cursor = db.execute("""INSERT INTO documents
                        (id, sha256, filename, source_path, size, title, authors, year, doi, pages,
                         metadata_status, extracted) VALUES (COALESCE(
                            (SELECT MAX(id) FROM removed_documents
                             WHERE sha256 = ?1 AND id NOT IN (SELECT id FROM documents)),
                            (SELECT COALESCE(MAX(id), 0) + 1 FROM
                             (SELECT id FROM documents UNION ALL SELECT id FROM removed_documents))
                         ), ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)""",
                        (sha, filename, source_path, size, metadata["title"], metadata["authors"],
                         metadata.get("year"), None, metadata["pages"], "needs_review", json.dumps(metadata)))
                    document_id = cursor.lastrowid
                    # The row exists first because an unnamed file is called Untitled_<id>.
                    doc = self._document(db.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone())
                    name = self._free_name(db, doc, self._base_name(doc))
                    paths.publish(temp, self.originals / name)  # `name` is free, so nothing is overwritten
                    db.execute("UPDATE documents SET stored_name = ? WHERE id = ?", (name, document_id))
                result = self.get_document(document_id)
                result["duplicate"] = False
                return result
            finally:
                temp.unlink(missing_ok=True)

    def get_path(self, document_id: int, annotated: bool = True) -> Path:
        document = self.get_document(document_id)
        return self._existing_pdf_path(document, document['revision'] if annotated else 0)

    def has_pdf(self, document: dict, annotated: bool = True) -> bool:
        """Whether the paper can be offered: the original can stand in for a missing saved revision."""
        revision = document.get('revision', 0) if annotated else 0
        return self._pdf_path(document, revision).is_file() or self._pdf_path(document, 0).is_file()

    def _pdf_path(self, document, revision):
        if revision:
            return self.working / f"{document['id']}-{revision}.pdf"
        return self.originals / self._stored_name(document)

    def _existing_pdf_path(self, document, revision):
        path = self._pdf_path(document, revision)
        if path.is_file():
            return path
        if revision:
            raise FileNotFoundError(f"Missing saved PDF for document {document['id']}, revision {revision}")
        raise FileNotFoundError(f"Missing original PDF for document {document['id']}")

    def read_pdf(self, document_id: int, annotated: bool = True, *,
                 instead: tuple[int, int] | None = None) -> tuple[bytes, int]:
        """Return verified bytes and the revision from the same catalog lookup.

        instead=(damaged, older) returns the older version's bytes, but only while damaged is still
        the current revision. The revision returned stays the current one, so the next save creates
        a new file and leaves the damaged one in place.
        """
        document = self.get_document(document_id)
        revision = document['revision'] if annotated else 0
        source = instead[1] if instead and instead[0] == revision else revision
        return self._read_pdf(document, source), revision

    def newest_intact(self, document_id: int) -> int:
        """The current revision if its file is intact, else the newest older one that is (0: the original).

        Raises the current revision's own error when no version can be read.
        """
        document = self.get_document(document_id)
        current = document['revision']
        for revision in range(current, -1, -1):
            try:
                self._read_pdf(document, revision)
                return revision
            except (OSError, ValueError):
                continue
        # Read it again rather than keep the first error: a stored exception keeps its whole call stack alive.
        self._read_pdf(document, current)
        return current

    @staticmethod
    def _matches_original(document, data):
        return hashlib.sha256(memoryview(data)[:document['size']]).hexdigest() == document['sha256']

    def _read_pdf(self, document, revision):
        data = self._existing_pdf_path(document, revision).read_bytes()
        if not revision:
            if hashlib.sha256(data).hexdigest() != document['sha256']:
                raise ValueError('The managed original has changed. Restore its original bytes before opening it.')
        # The catalog keeps the digest of the current revision only.
        elif revision == document['revision'] and (digest := document['revision_sha256']):
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError('The saved PDF revision has changed. Restore its saved bytes before opening it.')
        # Older saves were incremental too, so their original PDF is still the prefix.
        elif not self._matches_original(document, data):
            raise ValueError('The saved PDF revision does not match its managed original.')
        return data

    def save_pdf(self, document_id: int, payload: bytes, expected_revision: int) -> dict:
        with self._lock:
            doc = self.get_document(document_id)
            if doc["revision"] != expected_revision:
                raise ValueError("Revision conflict")
            if not payload.lstrip().startswith(b"%PDF-"):
                raise ValueError("File is not a PDF")
            if not self._matches_original(doc, payload):
                raise ValueError('The PDF does not match its managed original.')
            digest = hashlib.sha256(payload).hexdigest()
            fd, temp = tempfile.mkstemp(dir=self.working, suffix=".part")
            temp = Path(temp)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(payload)
                reader = PdfReader(temp)
                if reader.is_encrypted or not len(reader.pages):
                    raise ValueError("Invalid PDF")
                paths.publish(temp, self._pdf_path(doc, expected_revision + 1))
                with self._connect() as db:
                    db.execute("UPDATE documents SET revision = revision + 1, revision_sha256 = ? WHERE id = ?",
                               (digest, document_id))
                return self.get_document(document_id)
            finally:
                temp.unlink(missing_ok=True)

    def _save_fields(self, doc, values: dict, status: str, metadata: dict, filename: str | None = None) -> None:
        """Write fields, their DOI-to-work link, the status and the metadata JSON in one transaction."""
        values = dict(values)
        with self._connect() as db:
            if "doi" in values or metadata.get("verified") != doc["metadata"].get("verified"):
                effective_doi = values["doi"] if "doi" in values else doc["doi"]
                identifiers = _work_identifiers(effective_doi, metadata)
                work_id = None
                if identifiers:
                    for scheme, val in identifiers:
                        row = db.execute("SELECT work_id FROM work_identifiers WHERE scheme = ? AND value = ?",
                                         (scheme, val)).fetchone()
                        if row:
                            work_id = row[0]
                            break
                    if work_id is None:
                        work_id = db.execute("INSERT INTO works (preferred_file_id) VALUES (?)", (doc["id"],)).lastrowid
                    for scheme, val in identifiers:
                        db.execute("INSERT OR IGNORE INTO work_identifiers VALUES (?, ?, ?)", (work_id, scheme, val))
                    if (doc["doi"] and doc["doi"] != effective_doi and work_id == doc["work_id"]
                            and not doc["doi"].startswith("10.48550/arxiv.")):
                        other = db.execute("SELECT 1 FROM documents WHERE work_id = ? AND id != ? AND doi = ?",
                                           (work_id, doc["id"], doc["doi"])).fetchone()
                        if not other:
                            db.execute("DELETE FROM work_identifiers WHERE work_id = ? AND scheme = 'doi' AND value = ?",
                                       (work_id, doc["doi"]))
                values["work_id"] = work_id
            values.update(metadata_status=status, extracted=json.dumps(metadata))
            if filename:
                values["filename"] = filename
            db.execute("UPDATE documents SET " + ", ".join(f"{key} = ?" for key in values) + " WHERE id = ?",
                       (*values.values(), doc["id"]))
            if values.get("work_id"):
                db.execute("UPDATE works SET preferred_file_id = ? WHERE id = ? AND preferred_file_id IS NULL",
                           (doc["id"], values["work_id"]))
            old_work = doc["work_id"]
            if "work_id" in values and old_work and old_work != values["work_id"]:
                db.execute("""UPDATE works SET preferred_file_id = (SELECT id FROM documents
                    WHERE work_id = ? ORDER BY id LIMIT 1)
                    WHERE id = ? AND preferred_file_id = ?""", (old_work, old_work, doc["id"]))

    def update_metadata(self, document_id: int, values: dict) -> dict:
        """Record the user's corrections. Only fields that really change become manual, so
        saving a form untouched does not freeze values a refresh could still improve."""
        allowed = {key: values[key] for key in FIELDS if key in values}
        if "year" in allowed:
            allowed["year"] = int(allowed["year"]) if allowed["year"] not in (None, "") else None
        for key in ("title", "authors"):
            if key in allowed:
                allowed[key] = str(allowed[key] or "").strip()
        if "title" in allowed and not allowed["title"]:
            raise ValueError("Title cannot be empty")
        if "doi" in allowed:
            allowed["doi"] = normalize_doi(allowed["doi"])
        with self._lock:
            doc = self.get_document(document_id)
            changed = {key: value for key, value in allowed.items() if (value or None) != (doc[key] or None)}
            if changed:
                metadata = {**doc["metadata"], "manual": list(dict.fromkeys([*manual_fields(doc), *changed])),
                            "sources": {**doc["metadata"].get("sources", {}), **dict.fromkeys(changed, "manual")}}
                self._save_fields(doc, changed, "corrected", metadata)
                self._rename(doc["id"])
        return self.get_document(document_id)

    def set_label(self, document_id: int, label) -> dict:
        """Set the name shown on this PDF's tab. It is a nickname, so it leaves the
        bibliographic metadata, its status and the stored file name alone."""
        if not isinstance(label, str):
            raise ValueError("Label must be a string")
        label = " ".join(label.split())
        if len(label) > MAX_LABEL:
            raise ValueError(f"Label cannot be longer than {MAX_LABEL} characters")
        with self._lock:
            self.get_document(document_id)
            with self._connect() as db:
                db.execute("UPDATE documents SET label = ? WHERE id = ?", (label, document_id))
        return self.get_document(document_id)

    def refresh_metadata(self, document_id: int) -> dict:
        """Reread the immutable PDF, keeping confirmed values and manual corrections."""
        doc = self.get_document(document_id)
        extracted = extract_metadata(self.get_path(document_id, annotated=False), doc["filename"])
        with self._lock:
            # A correction made while extraction was running takes precedence.
            current = self.get_document(document_id)
            with self._connect() as db:
                _store_local(db, current, extracted)
        return self.get_document(document_id)

    def apply_ocr_metadata(self, document_id: int, extracted: dict, report: dict) -> dict:
        """Fill provisional gaps from OCR; the PDF, confirmed fields and corrections stay authoritative."""
        with self._lock:
            document = self.get_document(document_id)
            metadata = dict(document["metadata"])
            outcome = {key: report[key] for key in ("status", "message", "cache_key", "cache_hit", "language",
                       "engine_version", "config") if key in report}
            if extracted:
                outcome.update({key: extracted.get(key, {}) for key in ("candidates", "identifier_sources", "evidence")})
                outcome["header_text"] = extracted.get("header_text", "")
            else:
                previous = metadata.get("ocr") or {}
                outcome = {**previous, **outcome}
            metadata["ocr"] = outcome
            metadata = _ocr_candidates(metadata)
            metadata = _recorded(document, metadata)
            manual = metadata.get("manual", [])
            values = {}
            if document["metadata_status"] != "verified":
                sources = metadata["sources"] = dict(metadata.get("sources", {}))
                if extracted.get("title") and "title" not in manual and (
                        not useful(document["title"]) or sources.get("title") in ("filename", "arxiv_id")):
                    values["title"] = extracted["title"]
                if extracted.get("authors") and "authors" not in manual and not document["authors"].strip():
                    values["authors"] = extracted["authors"]
                if extracted.get("year") and "year" not in manual and not document["year"]:
                    values["year"] = extracted["year"]
                for key in values:
                    sources[key] = extracted.get("sources", {}).get(key, "ocr")
                if values:
                    metadata["header_text"] = extracted.get("header_text", "")
            with self._connect() as db:
                db.execute("UPDATE documents SET extracted = ? WHERE id = ?", (json.dumps(metadata), document_id))
                if values:
                    db.execute("UPDATE documents SET " + ", ".join(f"{key} = ?" for key in values) +
                               " WHERE id = ?", (*values.values(), document_id))
        return self.get_document(document_id)

    def record_metadata_refresh(self, document_id: int, status: str, message: str) -> dict:
        """Keep the outcome visible so a local reread is not mistaken for online verification."""
        with self._lock:
            document = self.get_document(document_id)
            metadata = _recorded(document, {**document["metadata"], "refresh": {"status": status, "message": message}})
            with self._connect() as db:
                db.execute("UPDATE documents SET extracted = ? WHERE id = ?", (json.dumps(metadata), document_id))
        return self.get_document(document_id)

    def apply_verified(self, document_id: int, record: dict, filename: str | None = None, *, refresh=False) -> dict:
        """Apply an identified record to the fields the user has not typed. Only an explicit
        refresh replaces a confirmed year or DOI."""
        with self._lock:
            doc = self.get_document(document_id)
            metadata = _recorded(doc, doc["metadata"])
            manual = metadata.get("manual", [])
            # Extracted PDF properties are only candidates (e.g. "rdbpf_6.eps"), so a record
            # verified against the citation replaces them.
            values = {key: record[key] for key in FIELDS if record.get(key) and key not in manual
                      and (refresh or not (key in ("year", "doi") and doc[key]))}
            metadata = {**metadata, "sources": {**metadata.get("sources", {}), **dict.fromkeys(values, record["provider"])},
                        "verified": {key: record.get(key) for key in ("provider", "doi", "arxiv_id", "bibcode", "journal", "publication", "first_author", "evidence")}}
            rename = Path(filename).name if filename and doc["filename"] == "download.pdf" else None
            self._save_fields(doc, values, "verified", metadata, rename)
            self._rename(document_id)
            return self.get_document(document_id)

    def find_by_identifier(self, scheme: str, value: str | None) -> list[dict]:
        if not value:
            return []
        with self._connect() as db:
            rows = db.execute("""SELECT documents.* FROM documents JOIN work_identifiers
                ON documents.work_id = work_identifiers.work_id
                WHERE work_identifiers.scheme = ? AND work_identifiers.value = ?
                ORDER BY documents.id""", (scheme, value)).fetchall()
        return [self._document(row) for row in rows]

    def find_by_arxiv(self, arxiv: str) -> list[dict]:
        value = strip_arxiv_version(arxiv)
        return self.find_by_identifier("arxiv", value) if ARXIV_ID.fullmatch(value) else []

    def find_by_doi(self, doi: str) -> list[dict]:
        return self.find_by_identifier("doi", normalize_doi(doi))

    def get_notes(self, document_id: int) -> list:
        self.get_document(document_id)
        with self._connect() as db:
            row = db.execute("SELECT content FROM notes WHERE document_id = ?", (document_id,)).fetchone()
        return json.loads(row[0]) if row else []

    def get_view(self, document_id: int) -> dict | None:
        self.get_document(document_id)
        with self._connect() as db:
            row = db.execute("SELECT content FROM document_views WHERE document_id = ?", (document_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_view(self, document_id: int, view: dict) -> dict:
        doc = self.get_document(document_id)
        if not isinstance(view, dict) or set(view) not in ({'page', 'scale'}, {'page', 'scale', 'offset'}):
            raise ValueError('View must contain page and scale')
        if 'offset' in view:
            offset = view['offset']
            if type(offset) not in (int, float) or not -sys.float_info.max <= offset <= 1:
                raise ValueError('Invalid page offset')
        page, scale = view['page'], view['scale']
        if type(page) is not int or not 1 <= page <= doc['pages']:
            raise ValueError('Page must be a page number in this PDF')
        if scale not in ('auto', 'page-width', 'page-fit', 'page-actual'):
            try:
                number = float(scale)
            except (TypeError, ValueError):
                raise ValueError('Invalid zoom scale') from None
            if isinstance(scale, bool) or not math.isfinite(number) or not 0 < number <= 100:
                raise ValueError('Invalid zoom scale')
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO document_views VALUES (?, ?) ON CONFLICT(document_id) DO UPDATE SET content = excluded.content",
                       (document_id, json.dumps(view)))
            row = db.execute("SELECT content FROM document_views WHERE document_id = ?", (document_id,)).fetchone()
        return json.loads(row[0])

    def save_notes(self, document_id: int, notes: list) -> list:
        if not isinstance(notes, list):
            raise ValueError("Notes must be a list")
        with self._lock:
            self.get_document(document_id)
            with self._connect() as db:
                db.execute("INSERT INTO notes VALUES (?, ?) ON CONFLICT(document_id) DO UPDATE SET content = excluded.content", (document_id, json.dumps(notes)))
        return notes

    def get_bookmarks(self, document_id: int) -> list[dict]:
        self.get_document(document_id)
        with self._connect() as db:
            row = db.execute("SELECT content FROM bookmarks WHERE document_id = ?", (document_id,)).fetchone()
        return json.loads(row[0]) if row else []

    def save_bookmarks(self, document_id: int, bookmarks: list[dict]) -> list[dict]:
        if not isinstance(bookmarks, list):
            raise ValueError("Bookmarks must be a list")
        with self._lock:
            doc = self.get_document(document_id)
            normalized = []
            seen_ids = set()
            for item in bookmarks:
                if not isinstance(item, dict):
                    raise ValueError("Each bookmark must be a dictionary")
                bid = item.get("id")
                if not isinstance(bid, str) or not bid.strip():
                    raise ValueError("Bookmark id must be a non-empty string")
                if bid in seen_ids:
                    raise ValueError(f"Duplicate bookmark id: {bid}")
                seen_ids.add(bid)
                page = item.get("page")
                if type(page) is not int or not 1 <= page <= doc["pages"]:
                    raise ValueError("Bookmark page must be a valid page number in this PDF")
                offset = item.get("offset")
                if type(offset) not in (int, float) or not math.isfinite(offset) or not -10.0 <= float(offset) <= 10.0:
                    raise ValueError("Invalid bookmark offset")
                left = item.get("left", 0.0)
                if type(left) not in (int, float) or not math.isfinite(left) or not 0.0 <= float(left) <= 1.0:
                    raise ValueError("Invalid bookmark horizontal position")
                label = item.get("label", "")
                if not isinstance(label, str):
                    raise ValueError("Bookmark label must be a string")
                normalized.append({
                    "id": bid,
                    "page": page,
                    "offset": float(offset),
                    "left": float(left),
                    "label": " ".join(label.split())[:120],
                })
            with self._connect() as db:
                db.execute(
                    "INSERT INTO bookmarks VALUES (?, ?) ON CONFLICT(document_id) DO UPDATE SET content = excluded.content",
                    (document_id, json.dumps(normalized)),
                )
        return normalized
