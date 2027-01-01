"""Photos and scans typed out as documents: by the local model, or by the assistant that uploads them."""

import base64
import shutil
import unittest
from io import BytesIO

from docx import Document
from PIL import Image

from fakes import FakeOfficeConverter, ScriptedChat, image_bytes, minimal_pdf, payslip_pdf

from app.core import tenancy
from app.core.config import AppConfig
from app.core.models import DocumentContent, MetadataChange
from app.integrations.extraction import PhotoTranscriber
from app.integrations.office import OfficeConverter
from app.integrations.typesetting import Typesetter, attach_original, original_of
from app.services.documents import DocumentReader
from app.services.photos import NumberCheck, PhotoConverter, PhotoUploads
from test_services import LexiaServiceTestCase

PAGE = """# City Clinic
**Patient**: Asha Rao
**Date**: 14/03/2026
## Medicines
| Drug | Dose |
|---|---|
| Examplin 600 mg | 1-1-0-1 |

**DRUG NAME**

1) Take after food
- Keep <b>dry</b> & cool"""


def scan_pdf() -> bytes:
    """A PDF that is only a picture of a page."""
    output = BytesIO()
    Image.new("RGB", (200, 300), "white").save(output, format="PDF")
    return output.getvalue()


class CapturingConverter:
    def to_pdf(self, data, file_format):
        self.document, self.file_format = Document(BytesIO(data)), file_format
        return payslip_pdf("typed")


class TypesetterTests(unittest.TestCase):
    def setUp(self):
        self.converter = CapturingConverter()
        Typesetter(self.converter).pdf([PAGE + "\x00", "Second page"])
        self.document = self.converter.document

    def test_it_lays_out_headings_lists_and_tables_as_text(self):
        paragraphs = [paragraph.text for paragraph in self.document.paragraphs]
        for text in ("City Clinic", "Medicines", "DRUG NAME", "1)\tTake after food", "•\tKeep <b>dry</b> & cool", "Second page"):
            self.assertIn(text, paragraphs)
        details, medicines = self.document.tables
        self.assertEqual([cell.text for cell in details.rows[0].cells], ["Patient", ": Asha Rao"])
        self.assertEqual([cell.text for cell in medicines.rows[1].cells], ["Examplin 600 mg", "1-1-0-1"])
        self.assertEqual(len(self.document.inline_shapes), 0)
        self.assertIn("not issued by the sender", self.document.sections[0].footer.paragraphs[0].text)

    def test_many_short_details_sit_two_to_a_row(self):
        Typesetter(self.converter).pdf(["\n".join(f"**Label {n}:** value {n}" for n in range(5))])
        [table] = self.converter.document.tables
        self.assertEqual((len(table.rows), len(table.columns)), (3, 4))

    def test_the_original_travels_inside_the_pdf(self):
        photo = image_bytes()
        self.assertEqual(original_of(attach_original(payslip_pdf(), photo, "PNG")), ("original.png", photo))
        self.assertIsNone(original_of(payslip_pdf()))
        self.assertIsNone(original_of(photo))

    @unittest.skipUnless(shutil.which(AppConfig.OFFICE_BINARY), "LibreOffice is not installed")
    def test_libreoffice_prints_real_text(self):
        pages = DocumentReader.text_layer(Typesetter(OfficeConverter()).pdf([PAGE, "Second page"]))
        self.assertEqual(len(pages), 2)
        self.assertIn("Examplin 600 mg", pages[0])
        self.assertIn("Second page", pages[1])


class NumberCheckTests(unittest.TestCase):
    def test_agreeing_numbers_raise_nothing(self):
        self.assertEqual(NumberCheck.flags("600 mg, ₹1,23,456, 9876543210", "6OO mg, 123456, 98765 43210"), [])

    def test_a_number_ocr_read_differently_is_flagged(self):
        [flag] = NumberCheck.flags("Dose 500 mg on 14/03/2026", "Dose 600 mg on 14/03/2026")
        self.assertIn("500", flag)
        self.assertNotIn("14", flag.removeprefix(NumberCheck.PREFIX))

    def test_a_page_cut_short_is_flagged(self):
        [flag] = NumberCheck.flags("Total 11", "Total 11 22 33 44")
        self.assertIn("missing", flag)

    def test_without_ocr_the_numbers_are_unchecked(self):
        self.assertIn("OCR read no numbers", NumberCheck.flags("600 mg", "")[0])
        self.assertEqual(NumberCheck.flags("no digits", ""), [])


class TranscriberTests(unittest.TestCase):
    def transcribed(self, reply):
        return PhotoTranscriber(ScriptedChat([reply]))(image_bytes("JPEG"), "ocr")

    def test_the_markdown_comes_without_its_fence(self):
        self.assertEqual(self.transcribed("```markdown\n# Title\ntext\n```"), "# Title\ntext")

    def test_a_picture_without_text_is_empty(self):
        self.assertEqual(self.transcribed("[no text]"), "")


class PhotoTestCase(LexiaServiceTestCase):
    def setUp(self):
        super().setUp()
        self.reply, self.ocr, self.transcribed = PAGE, "14/03/2026 600 mg", 0
        self.visible.photos = PhotoConverter(
            DocumentReader(), lambda data: DocumentContent("PNG", [self.ocr], "fake"), Typesetter(FakeOfficeConverter()), self.transcribe
        )
        self.assistant = self.service.assistant

    def transcribe(self, image, ocr):
        self.transcribed += 1
        return self.reply


class LocalModelTests(PhotoTestCase):
    def test_a_photo_from_the_page_is_stored_as_a_typed_pdf(self):
        stored = self.visible.ingest("scan.png", base64.b64encode(image_bytes()).decode())
        self.assertEqual((stored["name"], stored["file_format"], stored["review_flags"]), ("scan.pdf", "PDF", []))
        data = (self.root / "scan.pdf").read_bytes()
        self.assertEqual(original_of(data), ("original.png", image_bytes()))
        self.assertFalse((self.root / "scan.png").exists())

    def test_a_scanned_pdf_is_typed_and_one_with_text_is_not(self):
        self.visible.upload("scan.pdf", scan_pdf())
        self.assertEqual(original_of((self.root / "scan.pdf").read_bytes()), ("original.pdf", scan_pdf()))
        self.visible.upload("text.pdf", payslip_pdf())
        self.assertEqual((self.root / "text.pdf").read_bytes(), payslip_pdf())
        self.assertEqual(self.transcribed, 1)

    def test_a_long_scan_stays_as_it_is(self):
        self.assertFalse(self.visible.photos.is_photo(minimal_pdf([], pages=AppConfig.PHOTO_MAX_PAGES + 1), "PDF"))

    def test_the_same_photo_again_is_a_duplicate(self):
        self.visible.upload("scan.png", image_bytes())
        again = self.visible.upload("other.png", image_bytes())
        self.assertEqual((again["status"], again["name"], self.transcribed), ("duplicate", "scan.pdf", 1))
        self.assertEqual(self.visible.same_documents(image_bytes())[0]["name"], "scan.pdf")

    def test_a_picture_without_text_is_stored_as_it_is(self):
        self.reply = ""
        self.assertEqual(self.visible.upload("cat.png", image_bytes())["name"], "cat.png")
        self.visible.upload("text.pdf", payslip_pdf())
        with self.assertRaisesRegex(ValueError, "No text"):
            self.visible.ingest_bytes("text.pdf", image_bytes("JPEG"), replace=True)

    def test_doubtful_numbers_stay_flagged_until_a_person_checks_them(self):
        self.ocr = "14/03/2026 500 mg"
        stored = self.visible.upload("scan.png", image_bytes())
        self.assertIn("600", stored["review_flags"][0])
        self.assertIn("needs review", stored["tags"])
        self.assertEqual(self.visible.reextract("scan.pdf")["review_flags"], stored["review_flags"])
        self.visible.update_metadata("scan.pdf", MetadataChange(mark_reviewed=True))
        self.assertEqual(self.visible.reextract("scan.pdf")["review_flags"], [])

    def test_a_taken_name_is_refused_before_the_model_works(self):
        self.visible.upload("scan.pdf", payslip_pdf())
        with self.assertRaises(FileExistsError):
            self.visible.ingest_bytes("scan.png", image_bytes())
        self.assertEqual(self.transcribed, 0)

    def test_another_apps_photo_is_typed_too(self):
        self.assertEqual(self.visible.add_from_companion("scan.jpg", image_bytes("JPEG"))["name"], "scan.pdf")


class AssistantTests(PhotoTestCase):
    def finish(self, held, pages):
        return self.assistant.photos.finish(held["upload_id"], pages)

    def test_an_assistant_transcribes_its_own_photo(self):
        held = self.assistant.upload("scan.png", image_bytes(), doc_type="payslip")
        self.assertEqual((held["status"], held["page_count"]), ("needs_transcription", 1))
        self.assertEqual(self.visible.list(), [])
        self.assertEqual(self.assistant.page(held["upload_id"], 1)[:2], b"\xff\xd8")
        self.assertEqual(self.finish(held, [PAGE])["name"], "scan.pdf")
        self.assertEqual(self.transcribed, 0)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.finish(held, [PAGE])

    def test_without_a_transcription_the_local_model_does_it(self):
        self.finish(self.assistant.upload("scan.png", image_bytes()), None)
        self.assertEqual(self.transcribed, 1)

    def test_a_bad_transcription_can_be_sent_again(self):
        held = self.assistant.upload("scan.png", image_bytes())
        for pages in ([], [PAGE, PAGE], ["  "], ["x" * (AppConfig.PHOTO_MAX_CHARS + 1)]):
            with self.assertRaises(ValueError):
                self.finish(held, pages)
        self.assertEqual(self.finish(held, [PAGE])["status"], "created")

    def test_other_files_and_stored_photos_do_not_wait(self):
        self.assertEqual(self.assistant.upload("text.pdf", payslip_pdf())["status"], "created")
        self.visible.upload("scan.png", image_bytes())
        self.assertEqual(self.assistant.upload("again.png", image_bytes())["status"], "duplicate")

    def test_a_photo_can_replace_a_pdf(self):
        self.visible.upload("slip.pdf", payslip_pdf())
        held = self.assistant.replace("slip.pdf", image_bytes())
        self.assertEqual((self.root / "slip.pdf").read_bytes(), payslip_pdf())
        self.assertEqual(self.finish(held, [PAGE])["status"], "replaced")
        self.assertIsNotNone(original_of((self.root / "slip.pdf").read_bytes()))

    def test_an_upload_link_waits_for_the_transcription(self):
        token = self.service.uploads.create_link("scan.png")["upload_url"].rsplit("/", 1)[1]
        held = self.service.uploads.receive(token, image_bytes())
        self.assertEqual(self.finish(held, [PAGE])["name"], "scan.pdf")

    def test_a_waiting_photo_belongs_to_who_uploaded_it_and_expires(self):
        held = self.assistant.upload("scan.png", image_bytes())
        with tenancy.acting_as("someoneelse"), self.assertRaises(ValueError):
            self.finish(held, [PAGE])
        photos = PhotoUploads(0, 2)
        expired = photos.hold(image_bytes(), "PNG", 1, lambda pages: {})
        with self.assertRaises(ValueError):
            photos.get(expired["upload_id"])

    def test_only_so_many_photos_wait(self):
        photos = PhotoUploads(60, 1)
        first, second = (photos.hold(image_bytes(), "PNG", 1, lambda pages: {}) for _ in range(2))
        photos.get(second["upload_id"])
        with self.assertRaises(ValueError):
            photos.get(first["upload_id"])


if __name__ == "__main__":
    unittest.main()
