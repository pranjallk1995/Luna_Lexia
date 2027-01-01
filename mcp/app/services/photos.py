"""Photos and scans become typed documents before they are stored.

A photo of a document (PNG, JPEG, WebP), or a PDF that only holds pictures of its pages, is read with OCR and
transcribed as Markdown, which ``Typesetter`` prints as a PDF with real text. Luna Sentia's vision model
transcribes what the web page, Drive, Gmail, and the other apps send; an AI assistant transcribes its own uploads
(``PhotoUploads`` holds the photo until it has). Either way, every number is checked against the OCR's own reading,
and the original goes inside the PDF as an attachment.
"""

import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.core import tenancy
from app.core.config import AppConfig
from app.core.models import DocumentContent
from app.integrations.typesetting import Typesetter, attach_original, original_of
from app.services.documents import DocumentReader

WORD = re.compile(r"\w")


@dataclass(frozen=True)
class TypedDocument:
    """The typed PDF, and what to check against the original."""

    pdf: bytes
    review_flags: list[str]


class NumberCheck:
    """Compare a transcription's numbers with the OCR's: two readings that disagree need a person's eyes."""

    PREFIX = "Typed from a photo: "
    SHOWN = 8
    MISSING_SHARE = 0.25
    # Letters OCR prints for digits, next to a digit: "6OO MG", "l0".
    LOOKALIKES = str.maketrans({"O": "0", "o": "0", "l": "1", "I": "1"})
    MIXED = re.compile(r"\b(?=[OolI]*\d)[\dOolI]+(?=\b|[A-Za-z])")

    @classmethod
    def numbers(cls, text: str) -> list[str]:
        """Runs of two or more digits, without thousands separators."""
        text = cls.MIXED.sub(lambda match: match.group().translate(cls.LOOKALIKES), text)
        return re.findall(r"\d{2,}", re.sub(r"(?<=\d),(?=\d)", "", text))

    @classmethod
    def flags(cls, transcription: str, ocr: str) -> list[str]:
        typed, read = dict.fromkeys(cls.numbers(transcription)), dict.fromkeys(cls.numbers(ocr))
        if not read:
            return [f"{cls.PREFIX}OCR read no numbers to check it against; compare it with the original."] if typed else []
        # Long numbers may be split by spaces in one reading and not in the other.
        joined = {"typed": "".join(typed), "read": re.sub(r"\D", "", ocr.translate(cls.LOOKALIKES))}
        unsure = [number for number in typed if number not in read and not (len(number) > 4 and number in joined["read"])]
        missing = [number for number in read if number not in typed and not (len(number) > 4 and number in joined["typed"])]
        flags = []
        if unsure:
            flags.append(f"{cls.PREFIX}check these against the original, OCR read them differently: {cls.listed(unsure)}.")
        if len(missing) >= 3 and len(missing) > cls.MISSING_SHARE * len(read):
            flags.append(f"{cls.PREFIX}some of the page may be missing, such as: {cls.listed(missing)}.")
        return flags

    @classmethod
    def listed(cls, numbers: list[str]) -> str:
        more = len(numbers) - cls.SHOWN
        return ", ".join(numbers[: cls.SHOWN]) + (f" and {more} more" if more > 0 else "")


class PhotoConverter:
    """Turn a photo or scan into a typed PDF, transcribed by the local model or given by an assistant."""

    def __init__(
        self, reader: DocumentReader, parse: Callable[[bytes], DocumentContent], typesetter: Typesetter,
        transcribe: Callable[[bytes, str], str],
    ) -> None:
        self.reader, self.parse, self.typesetter, self.transcribe = reader, parse, typesetter, transcribe

    def is_photo(self, data: bytes, file_format: str) -> bool:
        """Whether this is a picture of a document: an image, or a short PDF without text."""
        if file_format != "PDF":
            return True
        if self.reader.page_count(data) > AppConfig.PHOTO_MAX_PAGES or original_of(data) is not None:
            return False
        return len(WORD.findall("".join(self.reader.text_layer(data)))) < DocumentContent.MIN_TEXT_CHARACTERS

    def images(self, data: bytes) -> list[bytes]:
        return self.reader.page_jpegs(data, AppConfig.PHOTO_MAX_PAGES, AppConfig.PHOTO_IMAGE_EDGE)

    def typed(self, data: bytes, file_format: str, transcription: list[str] | None = None) -> TypedDocument | None:
        """The typed PDF; None when the picture has no text worth typing (it is then stored as it is)."""
        ocr = self.parse(data).page_texts
        if transcription is None:
            pages = [
                self.transcribe(image, ocr[index] if index < len(ocr) else "")
                for index, image in enumerate(self.images(data))
            ]
            if len(WORD.findall("".join(pages))) < DocumentContent.MIN_TEXT_CHARACTERS:
                return None
        else:
            pages = transcription
            expected = self.reader.page_count(data)
            if len(pages) != expected:
                raise ValueError(f"Give one transcription per page: {expected} expected, {len(pages)} given.")
            if not WORD.search("".join(pages)):
                raise ValueError("The transcription is empty.")
            if max(map(len, pages)) > AppConfig.PHOTO_MAX_CHARS:
                raise ValueError(f"A page's transcription can have at most {AppConfig.PHOTO_MAX_CHARS} characters.")
        pdf = attach_original(self.typesetter.pdf(pages), data, file_format)
        return TypedDocument(pdf, NumberCheck.flags("\n".join(pages), "\n".join(ocr)))


@dataclass(frozen=True)
class PendingPhoto:
    """A photo an assistant uploaded and has yet to transcribe."""

    data: bytes
    file_format: str
    # Stores the document, given its transcription (None: the local model's).
    store: Callable[[list[str] | None], dict[str, Any]]
    user: str
    expires_at: float


class PhotoUploads:
    """Photos waiting, in memory, for the assistant that uploaded them to type them out."""

    MARKDOWN = (
        "Transcribe everything printed or written on the page, in reading order, as Markdown: # for the letterhead or "
        "title, ## for section headings, **Label:** value lines for details (one per line), - bullets, and tables for "
        "tabular data. Copy every name, number, date, and dose exactly, also where it looks wrong; write [illegible] "
        "for what cannot be read, and add nothing of your own."
    )

    def __init__(self, ttl_seconds: int, max_waiting: int) -> None:
        self.ttl_seconds, self.max_waiting = ttl_seconds, max_waiting
        self._waiting: dict[str, PendingPhoto] = {}
        self._lock = threading.Lock()

    def hold(self, data: bytes, file_format: str, pages: int, store) -> dict[str, Any]:
        upload_id = secrets.token_urlsafe(12)
        with self._lock:
            self._purge()
            while len(self._waiting) >= self.max_waiting:
                self._waiting.pop(next(iter(self._waiting)))
            self._waiting[upload_id] = PendingPhoto(data, file_format, store, tenancy.current(), time.time() + self.ttl_seconds)
        return {
            "status": "needs_transcription",
            "upload_id": upload_id,
            "page_count": pages,
            "expires_in_minutes": self.ttl_seconds // 60,
            "message": (
                "NOT stored yet. This is a photo or scan, which Lexia stores as a typed PDF that you transcribe. Look at it "
                "with view_photo_upload, then call finish_photo_upload with the transcription, one entry per page."
            ),
            "how_to_transcribe": self.MARKDOWN,
        }

    def get(self, upload_id: str) -> PendingPhoto:
        with self._lock:
            self._purge()
            photo = self._waiting.get(upload_id)
        if photo is None or photo.user != tenancy.current():
            raise ValueError("This photo upload has expired, was finished, or does not exist; upload the photo again.")
        return photo

    def finish(self, upload_id: str, transcription: list[str] | None) -> dict[str, Any]:
        """Store the document; the photo keeps waiting when that fails, so it can be tried again."""
        stored = self.get(upload_id).store(transcription)
        with self._lock:
            self._waiting.pop(upload_id, None)
        return stored

    def _purge(self) -> None:
        now = time.time()
        for upload_id in [key for key, photo in self._waiting.items() if photo.expires_at <= now]:
            del self._waiting[upload_id]
