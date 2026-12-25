"""Ingest faxed/scanned records: OCR + text extraction + content-hash dedup (m1).

Reads a folder of de-identified faxed/scanned medical records (PDFs,
TIFFs/PNGs, and plain-text files), runs OCR where needed, computes a
content hash, and de-duplicates repeat faxes. The output is a list of
``Record`` objects ready for clinical NER + linking.

All work is local — no file, image, or extracted text ever leaves the host.
"""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Iterable, Optional

from .audit import sha256_text
from .dedup import Deduplicator, content_sha256
from .models import Record

log = logging.getLogger("clinrec.ingest")

# Mime detection by extension. We avoid a heavyweight sniff; the file-drop
# folder is operator-controlled and extensions are reliable for faxed
# records.
_EXT_MIME = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".text": "text/plain",
    ".md": "text/markdown",
    ".rtf": "application/rtf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".webp": "image/webp",
}

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".gif", ".bmp", ".webp"}


def detect_mime(path: Path) -> str:
    return _EXT_MIME.get(path.suffix.lower(), "application/octet-stream")


def _read_pdf(path: Path) -> str:
    """Extract text from a PDF via pdfplumber (page by page)."""
    import pdfplumber

    chunks: list[str] = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            txt = page.extract_text() or ""
            if txt.strip():
                chunks.append(txt)
    return "\n\n".join(chunks)


def _read_image(path: Path) -> str:
    """OCR an image via pytesseract (tesseract must be on PATH)."""
    import pytesseract

    return pytesseract.image_to_string(str(path))


def _read_text(path: Path) -> str:
    """Decode a TXT/MD file, honoring UTF-8/UTF-16 byte-order marks.

    v0.11.0 — m6_fix_text_decode_bom_utf16: a UTF-8 BOM previously survived
    into ``ocr_text`` so the canonical dedup key carried U+FEFF and a BOM copy
    never collapsed with its plain twin; UTF-16 bytes decoded with
    ``errors="replace"`` silently turned into U+FFFD/NUL garbage that produced
    zero entities. Sniff the BOM, decode strictly, and skip (with a warning
    naming the file) when the bytes are not valid text.
    """
    data = path.read_bytes()
    try:
        if data.startswith(b"\xef\xbb\xbf"):
            return data.decode("utf-8-sig")
        if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
            return data.decode("utf-16")
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        log.warning("undecodable text file skipped: %s (%s)", path, exc)
        return ""


def _read_rtf(path: Path) -> str:
    """Strip RTF markup to plain text via the striprtf package.

    RTF files contain control-word markup (``{\\rtf1\\ansi\\deff0...}``) that
    would shift NER span offsets and feed garbage to the entity extractor.
    Falls back to raw ``read_text`` when striprtf is not installed so the CLI
    never crashes.
    """
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        from striprtf.striprtf import rtf_to_text

        return rtf_to_text(raw)
    except Exception:  # noqa: BLE001 — fail-soft to raw text
        log.warning("striprtf unavailable — returning raw RTF text for %s", path)
        return raw


def extract_text(path: Path) -> str:
    """Extract text from a single file according to its mime/extension.

    PDFs use pdfplumber; images use tesseract OCR; everything else is read
    as UTF-8 text (so a de-identified OCR dump or a hand-typed fixture
    works without a PDF/Image pipeline). Returns empty string on failure.
    """
    ext = path.suffix.lower()
    try:
        if ext == ".pdf":
            return _read_pdf(path)
        if ext == ".rtf":
            return _read_rtf(path)
        if ext in _IMAGE_EXTS:
            return _read_image(path)
        return _read_text(path)
    except Exception as exc:  # noqa: BLE001 — ingest must not abort the batch
        log.warning("extraction failed for %s: %s", path, exc)
        return ""


def file_sha256(path: Path) -> str:
    """Byte-level sha-256 of a file's contents (audit fingerprint)."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def ingest_file(
    path: Path,
    dedup: Deduplicator,
    source_root: Optional[Path] = None,
) -> Optional[Record]:
    """Ingest one file. Returns ``Record`` or ``None`` if a duplicate/empty.

    ``source_root`` (if given) makes ``source_uri`` relative to the drop
    folder so the audit log does not leak absolute operator paths.
    """
    mime = detect_mime(path)
    text = extract_text(path)
    if not text.strip():
        log.info("skipping empty file: %s", path)
        return None

    sha = content_sha256(text)
    if not dedup.add(sha):
        log.info("duplicate fax skipped (content_sha=%s): %s", sha[:10], path.name)
        return None

    if source_root is not None:
        try:
            source_uri = str(path.relative_to(source_root))
        except ValueError:
            source_uri = path.name
    else:
        source_uri = path.name

    # v0.5.0 — fix-ingest-audit-output-hash-mismatch: carry the raw extracted
    # text hash (the actual NER input) and the byte-level file fingerprint on
    # the Record so the ingest audit op can bind file bytes -> raw text ->
    # NER input verbatim. content_sha256 stays the lossy normalized dedup key.
    raw_text_sha = sha256_text(text)
    file_sha = file_sha256(path)

    return Record(
        source_uri=source_uri,
        mime=mime,
        ocr_text=text,
        content_sha256=sha,
        raw_text_sha256=raw_text_sha,
        file_sha256=file_sha,
    )


def ingest_folder(
    folder: Path | str,
    dedup: Optional[Deduplicator] = None,
    recursive: bool = True,
) -> tuple[list[Record], Deduplicator]:
    """Walk a folder of faxed/scanned records and return de-duplicated Records.

    Returns ``(records, dedup)`` so the caller can persist the dedup set and
    report duplicate counts in the audit summary.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise NotADirectoryError(f"not a directory: {folder}")

    if dedup is None:
        dedup = Deduplicator()

    records: list[Record] = []
    iterator: Iterable[Path]
    if recursive:
        iterator = sorted(folder.rglob("*"))
    else:
        iterator = sorted(folder.glob("*"))

    for path in iterator:
        if not path.is_file():
            continue
        if path.suffix.lower() not in _EXT_MIME:
            continue
        rec = ingest_file(path, dedup, source_root=folder)
        if rec is not None:
            records.append(rec)

    log.info(
        "ingested %d unique records (%d duplicates skipped) from %s",
        len(records),
        dedup.duplicates_seen,
        folder,
    )
    return records, dedup


__all__ = [
    "Deduplicator",
    "content_sha256",
    "detect_mime",
    "extract_text",
    "file_sha256",
    "ingest_file",
    "ingest_folder",
]
