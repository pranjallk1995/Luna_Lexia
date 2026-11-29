"""Whether a document is already stored: the same file, or the same PDF saved again.

A PDF downloaded twice (a statement fetched again, a report re-exported) often differs in its
bytes, by a timestamp or an ID in its metadata, while its text is the same. The text layer's
fingerprint, its words with case and spacing evened out, tells those apart from different
documents. A scan or photo has no text layer, so only identical bytes count for it.
"""

from __future__ import annotations

import hashlib
import re

# Fewer characters than this say too little to tell one document from another (a blank form, a cover page).
MIN_TEXT_CHARS = 200


def text_fingerprint(data: bytes) -> str | None:
    """A hash of a PDF's text layer with case and spacing evened out, or None without enough text."""
    if not data.startswith(b"%PDF"):
        return None
    try:
        import pypdfium2 as pdfium

        document = pdfium.PdfDocument(data)
        try:
            text = " ".join(page.get_textpage().get_text_range() for page in document)
        finally:
            document.close()
    except Exception:  # noqa: BLE001 - an unreadable text layer is no fingerprint
        return None
    words = re.sub(r"\s+", " ", text).strip().casefold()
    if len(words) < MIN_TEXT_CHARS:
        return None
    return hashlib.sha256(words.encode("utf-8")).hexdigest()
