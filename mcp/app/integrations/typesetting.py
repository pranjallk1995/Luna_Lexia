"""Typeset a transcription (Markdown) as a PDF that reads like the printed document, not a picture of it."""

import re
from collections.abc import Iterator
from io import BytesIO
from itertools import batched

import pypdfium2 as pdfium
from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from markdown_it import MarkdownIt
from markdown_it.token import Token

from app.integrations.office import OfficeConverter
from app.services.documents import is_pdf, open_pdf

ORIGINAL_STEM = "original"


def attach_original(pdf: bytes, original: bytes, file_format: str) -> bytes:
    """The PDF with the photo or scan it was typed from attached inside it."""
    with open_pdf(pdf) as document:
        attachment = document.new_attachment(f"{ORIGINAL_STEM}.{file_format.lower()}")
        attachment.set_data(original)
        output = BytesIO()
        document.save(output)
        return output.getvalue()


def original_of(pdf: bytes) -> tuple[str, bytes] | None:
    """The attached photo or scan a typed document was made from, as (filename, bytes); None without one."""
    if not is_pdf(pdf):
        return None
    try:
        with open_pdf(pdf) as document:
            for index in range(document.count_attachments()):
                attachment = document.get_attachment(index)
                name = attachment.get_name()
                if name.rpartition(".")[0] == ORIGINAL_STEM:
                    return name, bytes(attachment.get_data())
    except pdfium.PdfiumError:
        return None
    return None


class Typesetter:
    """Lay out Markdown on A4 with Word's own building blocks, then let LibreOffice print it to PDF.

    The Markdown is a transcription, so nothing in it is followed: raw HTML, links, and pictures stay plain text.
    Lines of ``**Label:** value`` become an aligned block, two to a row when they are short, as letterheads and
    forms print them.
    """

    FONT, SIZE = "Liberation Sans", 9.5
    HEADINGS = {1: 16, 2: 11, 3: 10}
    LABEL = re.compile(r"^\*\*(?P<label>[^*:]+?)\s*(?::\s*\*\*|\*\*\s*:)\s*(?P<value>.+)$")
    # Characters Word files cannot hold.
    CONTROL = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
    WIDTH_CM = 17.0
    # Label lines this short sit two to a row, once there are this many.
    SHORT_VALUE, PAIRED_FROM = 42, 4
    NOTE = "Typed by Luna Lexia from a photo or scan, not issued by the sender. The original is attached to this PDF."

    def __init__(self, converter: OfficeConverter) -> None:
        self.converter = converter
        self.markdown = MarkdownIt("commonmark", {"html": False}).enable("table").disable(
            ["image", "link", "autolink", "html_block", "html_inline", "reference", "code", "lheading"]
        )

    def pdf(self, pages: list[str]) -> bytes:
        """One PDF of the transcribed pages, each starting on a page of its own."""
        document = self.blank()
        for number, page in enumerate(pages):
            if number:
                document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
            self.write(document, self.CONTROL.sub("", page))
        output = BytesIO()
        document.save(output)
        return self.converter.to_pdf(output.getvalue(), "DOCX")

    def blank(self):
        document = Document()
        section = document.sections[0]
        section.page_width, section.page_height = Cm(21), Cm(29.7)
        section.left_margin = section.right_margin = Cm(2)
        section.top_margin = section.bottom_margin = Cm(1.8)
        style = document.styles["Normal"]
        style.font.name, style.font.size = self.FONT, Pt(self.SIZE)
        style.paragraph_format.space_before = Pt(0)
        style.paragraph_format.space_after = Pt(4)
        note = section.footer.paragraphs[0].add_run(self.NOTE)
        note.font.size = Pt(7)
        return document

    def write(self, document, text: str) -> None:
        """Write a page: runs of label lines as aligned blocks, everything between them as Markdown."""
        for labelled, lines in self.sections(text):
            if labelled:
                self.labels(document, lines)
            else:
                self.blocks(document, "\n".join(lines))

    @classmethod
    def sections(cls, text: str) -> list[tuple[bool, list[str]]]:
        """The lines in runs of label lines (True) and other text (False); a blank line does not end a run."""
        sections: list[tuple[bool, list[str]]] = []
        for line in text.splitlines():
            labelled = bool(cls.LABEL.match(line.strip()))
            if not line.strip() and sections and sections[-1][0]:
                continue
            if not sections or sections[-1][0] != labelled:
                sections.append((labelled, []))
            sections[-1][1].append(line.strip() if labelled else line)
        return sections

    def blocks(self, document, text: str) -> None:
        tokens = iter(self.markdown.parse(text))
        bullets: list[int | None] = []  # one per open list: None for bullets, else the next number
        marker = None
        for token in tokens:
            match token.type:
                case "heading_open":
                    self.heading(document, next(tokens), int(token.tag[1]))
                case "bullet_list_open":
                    bullets.append(None)
                case "ordered_list_open":
                    bullets.append(int(token.attrs.get("start", 1)))
                case "bullet_list_close" | "ordered_list_close":
                    bullets.pop()
                case "list_item_open":
                    marker = "•" if bullets[-1] is None else f"{bullets[-1]}{token.markup}"
                    if bullets[-1] is not None:
                        bullets[-1] += 1
                case "inline":
                    self.paragraph(document, token, len(bullets), marker)
                    marker = None
                case "hr":
                    self.rule(document.add_paragraph())
                case "table_open":
                    self.table(document, tokens)
                case "fence":
                    document.add_paragraph(token.content.rstrip())

    def heading(self, document, inline: Token, level: int) -> None:
        paragraph = document.add_paragraph()
        paragraph.paragraph_format.keep_with_next = True
        paragraph.paragraph_format.space_before = Pt(0 if level == 1 else 8)
        self.runs(paragraph, inline, bold=True, size=self.HEADINGS.get(level, self.SIZE))

    def paragraph(self, document, inline: Token, depth: int, marker: str | None) -> None:
        paragraph = document.add_paragraph()
        if depth:
            layout = paragraph.paragraph_format
            layout.left_indent, layout.space_after = Cm(0.6 * depth + 0.2), Pt(2)
            if marker:
                layout.first_line_indent = Cm(-0.5)
                layout.tab_stops.add_tab_stop(layout.left_indent)
                paragraph.add_run(f"{marker}\t")
        self.runs(paragraph, inline)

    @staticmethod
    def runs(paragraph, inline: Token, bold: bool = False, size: float | None = None) -> None:
        strong = emphasis = 0
        for child in inline.children or []:
            if child.type in ("softbreak", "hardbreak"):
                paragraph.add_run().add_break()
            elif child.type in ("strong_open", "strong_close"):
                strong += child.nesting
            elif child.type in ("em_open", "em_close"):
                emphasis += child.nesting
            elif child.content:
                run = paragraph.add_run(child.content)
                run.bold, run.italic = bold or bool(strong), bool(emphasis)
                if size:
                    run.font.size = Pt(size)

    @staticmethod
    def rule(paragraph) -> None:
        """A horizontal line: the paragraph's bottom border."""
        borders, bottom = OxmlElement("w:pBdr"), OxmlElement("w:bottom")
        for key, value in {"val": "single", "sz": "6", "space": "1", "color": "444444"}.items():
            bottom.set(qn(f"w:{key}"), value)
        borders.append(bottom)
        paragraph._p.get_or_add_pPr().append(borders)

    def labels(self, document, lines: list[str]) -> None:
        pairs = [(match["label"], match["value"]) for match in map(self.LABEL.match, lines) if match]
        paired = len(pairs) >= self.PAIRED_FROM and all(len(value) <= self.SHORT_VALUE for _, value in pairs)
        rows = list(batched(pairs, 2 if paired else 1))
        widths = [3.4, 5.1] * 2 if paired else [4.2, self.WIDTH_CM - 4.2]
        table = document.add_table(len(rows), len(widths))
        for row, entries in zip(table.rows, rows):
            for index, (label, value) in enumerate(entries):
                self.cell(row.cells[2 * index], label, bold=True)
                self.cell(row.cells[2 * index + 1], f": {value}")
        self.size(table, widths)
        document.add_paragraph().paragraph_format.space_after = Pt(0)

    def table(self, document, tokens: Iterator[Token]) -> None:
        rows: list[list[Token]] = []
        for token in tokens:
            if token.type == "table_close":
                break
            if token.type == "tr_open":
                rows.append([])
            elif token.type == "inline":
                rows[-1].append(token)
        columns = max(map(len, rows))
        table = document.add_table(len(rows), columns)
        table.style = "Table Grid"
        for number, (row, cells) in enumerate(zip(table.rows, rows)):
            for cell, inline in zip(row.cells, cells):
                self.cell(cell, inline, bold=number == 0)
        # Each column as wide as its longest text needs, within reason.
        needs = [min(max(len(cells[index].content) if index < len(cells) else 0 for cells in rows), 40) + 4 for index in range(columns)]
        self.size(table, [self.WIDTH_CM * need / sum(needs) for need in needs])
        document.add_paragraph().paragraph_format.space_after = Pt(0)

    def cell(self, cell, content: Token | str, bold: bool = False) -> None:
        paragraph = cell.paragraphs[0]
        paragraph.paragraph_format.space_after = Pt(1)
        if isinstance(content, str):
            content = self.markdown.parseInline(content)[0]
        self.runs(paragraph, content, bold=bold)

    @staticmethod
    def size(table, widths: list[float]) -> None:
        table.autofit = False
        for column, width in zip(table.columns, widths):
            column.width = Cm(width)
            for cell in column.cells:
                cell.width = Cm(width)
