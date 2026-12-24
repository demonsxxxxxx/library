"""Recognize encrypted originals without attempting to open their contents."""

from io import BytesIO
from zipfile import BadZipFile, ZipFile


class EncryptedDocument(ValueError):
    """This original is retained, but parsing must not retry it."""


def read_unencrypted_pdf(data: bytes):
    """Reject encrypted trailers before pypdf initializes its optional crypto provider."""
    from pypdf import PdfReader

    class PlainReader(PdfReader):
        def read(self, stream):
            super().read(stream)
            if self.is_encrypted:
                raise EncryptedDocument("encrypted_document_skipped")

    return PlainReader(BytesIO(data))


def reject_encrypted_input(data: bytes, fmt: str) -> None:
    if fmt == "pdf":
        from pypdf.errors import PdfReadError

        try:
            read_unencrypted_pdf(data)
        except PdfReadError:
            return  # Leave malformed PDFs to the parser's normal error path.
        return
    if fmt in {"docx", "xlsx", "pptx"}:
        if data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
            import olefile  # Also used by the existing MarkItDown Outlook extra.

            try:
                with olefile.OleFileIO(BytesIO(data)) as compound:
                    encrypted = compound.exists("EncryptionInfo") and compound.exists("EncryptedPackage")
            except OSError:
                return
        else:
            try:
                with ZipFile(BytesIO(data)) as package:
                    encrypted = any(part.flag_bits & 1 for part in package.infolist())
            except BadZipFile:
                return
    else:
        return
    if encrypted:
        raise EncryptedDocument("encrypted_document_skipped")
