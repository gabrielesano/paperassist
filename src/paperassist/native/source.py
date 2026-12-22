"""Where a document comes from and where its edits go."""
import shutil
from pathlib import Path
from typing import Protocol

from paperassist import paths

from .engine import Pdf


def display_title(document):
    return document.get("label") or document.get("title") or document.get("filename") or "Untitled paper"


class DocumentSource(Protocol):
    key: str               # identity of the exact PDF; two views with the same key share one save authority
    title: str             # short name for tabs and dialogs
    path: Path             # location of the saved PDF
    document_id: int | None
    sha256: str | None
    ocr_cache_dir: Path | None

    def citation(self, pages: str) -> str: ...

    def open(self) -> Pdf: ...

    def save(self, pdf: Pdf) -> None:
        """Write the edits of pdf so that open() and path show them; raise on failure."""


class FileSource:
    document_id: int | None = None
    sha256: str | None = None
    ocr_cache_dir: Path | None = None

    def __init__(self, path):
        self.path = Path(path).resolve()
        self.key, self.title = str(self.path), self.path.name

    def citation(self, pages):
        return f"{self.path.name}, {pages}"

    def open(self):
        return Pdf(self.path.read_bytes())

    def save(self, pdf):
        """Replace the file atomically: a crash leaves the old version or the new one, never half."""
        temporary = self.path.with_name(f".{self.path.name}.saving")
        try:
            with open(temporary, "wb") as out:
                pdf.write(out)
            shutil.copymode(self.path, temporary)  # a replaced file keeps the permissions the user gave it
            paths.publish(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


class LibrarySource:
    """A library document as a DocumentSource: reads and saves its newest revision."""

    def __init__(self, library, document):
        self.library, self.document_id = library, document["id"]
        self.title = display_title(document)
        self.revision = document["revision"]
        self.sha256 = document["sha256"]
        self.ocr_cache_dir = self.library.data_dir / "cache" / "ocr"
        # The document, not a revision, is the identity: every view of it shares one save authority.
        self.key = f"library:{self.document_id}"
        self.instead = None  # (damaged revision, older version) once the user accepts the older one

    def citation(self, pages):
        doc = self.library.get_document(self.document_id)
        fields = (doc["authors"], doc["year"], doc["title"] or doc["filename"], pages,
                  f"https://doi.org/{doc['doi']}" if doc["doi"] else None)
        return ", ".join(str(field) for field in fields if field)

    @property
    def path(self):
        return self.library.get_path(self.document_id)

    def open(self):
        """Read the newest revision; a view that reloads after another view saved gets that one."""
        data, revision = self.library.read_pdf(self.document_id, instead=self.instead)
        pdf = Pdf(data, sha256=self.sha256, ocr_cache_dir=self.ocr_cache_dir)
        self.revision = revision
        return pdf

    def save(self, pdf):
        try:
            self.revision = self.library.save_pdf(self.document_id, pdf.data, self.revision)["revision"]
        except ValueError as error:
            if str(error) == "Revision conflict":
                raise RuntimeError("This paper was saved again since you opened it, so your changes were not "
                                   "written. They stay open here; reopen the paper to see the newer version.") from None
            raise RuntimeError(f"The library rejected the PDF: {error}") from None
