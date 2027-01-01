"""MCP tools that let LLM clients manage Luna Lexia documents."""

from collections.abc import Callable
from typing import Annotated, Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP, Image as MCPImage
from pydantic import BaseModel, ConfigDict, WithJsonSchema

from app.core.models import MetadataChange, MetadataRules
from app.core.schemas import DocTypeName
from app.integrations.remote import DocumentSourceResolver
from app.services.application import LexiaService, PreviewResult


# ChatGPT passes attachments to parameters listed here as {download_url, file_id}.
FILE_PARAMS_META = {"openai/fileParams": ["file"]}


class FileReference(BaseModel):
    """A client-hosted attachment, as passed by ChatGPT for file parameters."""

    model_config = ConfigDict(extra="allow")

    download_url: str
    file_id: str | None = None


# Inline (no $ref) so every LLM client can read the parameter shape.
FileInput = Annotated[
    FileReference | None,
    WithJsonSchema(
        {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "download_url": {"type": "string"},
                        "file_id": {"type": "string"},
                    },
                    "required": ["download_url"],
                },
                {"type": "null"},
            ],
            "description": "An attached document file passed by the chat client.",
        }
    ),
]


class MetadataUpdate(BaseModel):
    """One document's title, summary, tag, and extracted-field change within a batch."""

    name: str
    title: str | None = None
    summary: str | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None
    extracted: dict[str, Any] | None = None
    mark_reviewed: bool = False


class RenameRequest(BaseModel):
    """One document rename within a batch."""

    name: str
    new_name: str


TAG_LIST_SCHEMA = {"type": "array", "items": {"type": "string"}}

MetadataUpdates = Annotated[
    list[MetadataUpdate],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "add_tags": TAG_LIST_SCHEMA,
                    "remove_tags": TAG_LIST_SCHEMA,
                    "extracted": {"type": "object"},
                    "mark_reviewed": {"type": "boolean"},
                },
                "required": ["name"],
            },
            "description": "One entry per document: its exact name and the changes to apply.",
        }
    ),
]

RenameRequests = Annotated[
    list[RenameRequest],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "new_name": {"type": "string"}},
                "required": ["name", "new_name"],
            },
            "description": "One entry per document: its exact current name and the new name.",
        }
    ),
]

DocTypes = list[DocTypeName] | None


class UploadItem(BaseModel):
    """One document in a bulk upload: exactly one source, plus optional hints."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    file: FileReference | None = None
    document_url: str | None = None
    content_base64: str | None = None
    drive_file_id: str | None = None
    gmail_attachment: str | None = None
    password: str | None = None
    doc_type: str | None = None


UploadItems = Annotated[
    list[UploadItem],
    WithJsonSchema(
        {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "file": {
                        "type": "object",
                        "properties": {"download_url": {"type": "string"}, "file_id": {"type": "string"}},
                        "required": ["download_url"],
                    },
                    "document_url": {"type": "string"},
                    "content_base64": {"type": "string"},
                    "drive_file_id": {"type": "string"},
                    "gmail_attachment": {"type": "string"},
                    "password": {"type": "string"},
                    "doc_type": {"type": "string"},
                },
            },
            "description": (
                "Documents to upload. Each has exactly one source: file (a chat attachment), "
                "document_url, content_base64, drive_file_id, or gmail_attachment; plus optional name, password, doc_type."
            ),
        }
    ),
]


async def offload[Result](function: Callable[..., Result], *args: Any) -> Result:
    """Run slow, blocking work (model analysis, rendering, archives) off the event loop.

    FastMCP calls synchronous tools on the event loop, so a blocking tool would
    stall every other request, including the web UI and health checks.
    """
    return await anyio.to_thread.run_sync(function, *args)


class LexiaMCPTools:
    """Register Luna Lexia's MCP tool surface on a FastMCP server.

    Hidden documents are never reachable through these public tools.
    """

    def __init__(
        self,
        server: FastMCP,
        service: LexiaService,
        sources: DocumentSourceResolver,
    ) -> None:
        self.server = server
        self.service = service
        self.sources = sources
        self._register_library_tools()
        self._register_delivery_tools()
        self._register_mutation_tools()
        if service.imports is not None:
            self._register_import_tools()
        if service.semantic is not None:
            self._register_semantic_tools()
        self._register_reanalysis_tools()
        if service.lab_tests is not None:
            self._register_lab_test_tools()
        if service.spending is not None:
            self._register_spending_tools()

    @staticmethod
    def content(result: PreviewResult) -> list:
        """Return a rendered preview as image content plus a JSON key to it."""
        return [MCPImage(data=result.jpeg, format="jpeg"), result.summary()]

    def preview(self, names: list[str]) -> list:
        return self.content(self.service.previews.preview(names))

    async def with_preview(self, listing: dict[str, Any], items_key: str, include_preview: bool):
        """Return ``listing``, adding a sheet of its first documents' first pages on request."""
        names = [item["name"] for item in listing[items_key]][: self.service.previews.max_documents]
        if not include_preview or not names:
            return listing
        image, summary = await offload(self.preview, names)
        return [listing, image, {"preview": summary}]

    def _register_library_tools(self) -> None:
        server, visible, search, service = (
            self.server,
            self.service.visible,
            self.service.search,
            self.service,
        )

        @server.tool()
        async def list_documents(
            limit: int = 50,
            offset: int = 0,
            doc_types: DocTypes = None,
            financial_year: str | None = None,
            include_preview: bool = False,
        ):
            """List visible documents newest first, one page at a time.

            Each document has its exact name, doc_type, title, financial_year
            (Indian April-March year such as "2024-25"), document_date, issuer,
            primary_amount, tags, favorite flag, page count, size, and public_url.
            Filter by doc_types and/or financial_year. Follow next_offset for the
            next page (null on the last page). Set include_preview=true to also
            get a numbered sheet of the first pages of up to 20 documents.
            """
            listing = await offload(
                visible.list_page, limit, offset, search.limit_max, doc_types, financial_year
            )
            return await self.with_preview(listing, "documents", include_preview)

        @server.tool()
        async def search_documents(
            query: str = "",
            tags: list[str] | None = None,
            match_all_tags: bool = False,
            doc_types: DocTypes = None,
            financial_year: str | None = None,
            limit: int = 50,
            offset: int = 0,
            include_preview: bool = False,
        ):
            """Search visible documents by words, tags, type, and financial year.

            The query matches filenames, titles, issuers, summaries, tags, and the
            documents' own text (for example an employer, PAN, or policy number).
            Tags must be lowercase; every document carries its type tag (such as
            "payslip" or "form 16") and an "fy 2024-25" style year tag. Results
            include public_url; follow next_offset for more. Set
            include_preview=true for a sheet of the first 20 results' first pages.
            """
            MetadataRules.require_lowercase_tags(tags, "tags")
            results = await offload(
                search.search, query, tags, match_all_tags, limit, offset, doc_types, financial_year
            )
            return await self.with_preview(results, "results", include_preview)

        @server.tool()
        async def get_document(name: str) -> dict[str, Any]:
            """Return everything known about one visible document.

            Includes doc_type, title, summary, tags, key facts (financial_year,
            document_date, issuer, primary_amount), the full "extracted" details
            for its type (see list_document_types for each type's fields),
            review_flags (business rules the details break, such as net pay not
            matching gross minus deductions; also tagged "needs review"),
            extraction_error when extraction failed, the model's confidence, size,
            SHA-256, timestamps, public_url, and a "file" object with the format,
            page count, text-layer flag, and embedded PDF metadata.
            """
            return await offload(visible.details, name)

        @server.tool()
        async def list_document_data(
            limit: int = 50,
            offset: int = 0,
            names: list[str] | None = None,
            doc_types: DocTypes = None,
            financial_year: str | None = None,
        ) -> dict[str, Any]:
            """Return the extracted details of many visible documents at once.

            Use this to gather supporting data for tax filing or financial
            tracking, for example every payslip and Form 16 of financial_year
            "2024-25". Pages newest first (up to 100 per call; follow
            next_offset), or pass names for an exact batch, with missing or hidden
            names listed under "unavailable". Each item has the list_documents
            summary plus summary, extracted, review_flags, and extraction_error.
            Fields absent from a document are null: they were not printed, so do
            not assume 0. Treat details with review_flags as unconfirmed until the
            user checks them.
            """
            return await offload(
                visible.data_page, limit, offset, search.limit_max, names, doc_types, financial_year
            )

        @server.tool()
        async def read_document_text(
            name: str, first_page: int = 1, last_page: int | None = None
        ) -> dict[str, Any]:
            """Return a visible document's parsed text, page by page, as Markdown.

            The text comes from Docling: the PDF text layer, OCR of scanned
            pages, and tables as Markdown tables. Use it for details the
            extracted fields do not cover. Output is capped at about 40,000
            characters; continue from next_page when it is not null.
            """
            return await offload(visible.read_text, name, first_page, last_page, service.max_read_chars)

        @server.tool()
        def list_document_types() -> dict[str, Any]:
            """List every document type Luna Lexia recognizes and the JSON schema of
            the details it extracts for each, to know which fields to read or correct."""
            return {"document_types": service.document_types()}

        @server.tool()
        async def get_vault_stats(top_tags: int = 10) -> dict[str, Any]:
            """Return statistics for the visible library, computed from stored metadata.

            Includes total_documents, total_pages, favorite_count,
            needs_review_count, extraction_failed_count, counts by_doc_type and by_financial_year,
            total and average size, the largest document, a count per file format,
            unique_tag_count, the top_tags most used tags, and the oldest and
            newest updated_at. Hidden documents are not counted.
            """
            return await offload(visible.stats, top_tags)

    def _register_delivery_tools(self) -> None:
        server, visible, urls, downloads, previews = (
            self.server,
            self.service.visible,
            self.service.urls,
            self.service.downloads,
            self.service.previews,
        )

        @server.tool()
        async def view_document(name: str, page: int = 1):
            """Show one page of a visible document as an image, with its title and public_url.

            page is 1-based; the result includes page_count for paging through.
            """
            return await offload(lambda: self.content(previews.page(name, page)))

        @server.tool()
        def get_document_url(name: str) -> dict[str, str]:
            """Return the public HTTPS URL that opens one non-hidden stored document."""
            return {"name": name, "url": visible.public_url(name)}

        @server.tool()
        def set_public_base_url(public_base_url: str) -> dict[str, Any]:
            """Change the public HTTPS origin used by all Luna Lexia document URLs.

            Supply the full externally reachable base, including any path prefix,
            for example https://device.tailnet.ts.net/lexia. Every stored document
            URL is regenerated immediately; no service restart is required.
            """
            return urls.update(public_base_url)

        @server.tool()
        async def fetch_documents(names: list[str], delivery: Literal["display", "zip"] = "display"):
            """Show visible documents in chat, or package them as a downloadable ZIP.

            Use exact filenames returned by list_documents or search_documents.
            - display: the first page of one document, or a numbered sheet of first
              pages for up to 20 documents, plus each one's title and public_url.
              Names that are no longer available are listed under "unavailable".
            - zip: packages the original files on the server and returns a
              download_url (at most 200 documents, 2 GiB). Give the user that link
              exactly as returned; it expires at expires_at (24 hours) and the
              ZIP is not embedded in this result.
            Hidden documents are never available through this public tool.
            """
            if delivery == "zip":
                return await offload(downloads.create_zip, names)
            return await offload(self.preview, names)

    def _register_semantic_tools(self) -> None:
        server, semantic = self.server, self.service.semantic

        @server.tool()
        async def semantic_search_documents(
            query: str,
            limit: int = 8,
            doc_types: DocTypes = None,
            financial_year: str | None = None,
            mode: Literal["hybrid", "semantic", "keyword"] = "hybrid",
        ) -> dict[str, Any]:
            """Find the passages of visible documents that best answer a question or phrase.

            Unlike search_documents, which returns whole documents, this returns the
            matching passages themselves (up to 1,500 characters each) with their
            document name, title, and page, so you can answer from them directly.
            Every document has an "overview" passage (title, issuer, year, summary,
            and every extracted field) plus its page text in overlapping windows.

            mode "hybrid" (default) fuses meaning-based and exact word matching, so
            it handles both "how much tax was deducted last year" and an exact PAN
            or policy number; "semantic" uses meaning only; "keyword" exact words
            only. similarity is the cosine similarity (0-1) of the passage to the
            query; score is the fused rank score used for ordering. Cite the
            document name and page when you use a passage.
            """
            hits = await offload(semantic.search, query, limit, doc_types, financial_year, mode)
            return {"query": query, "mode": mode, "results": hits}

        @server.tool()
        async def ask_documents(
            question: str,
            sources: int = 6,
            doc_types: DocTypes = None,
            financial_year: str | None = None,
        ) -> dict[str, Any]:
            """Answer a question from the user's documents with Luna's local model, citing sources.

            Retrieves the best passages with hybrid search, then the local model
            (DOCUMENT_MODEL in Luna Sentia) answers using only them and cites each
            fact as [n]; "sources" lists what each number refers to. Takes 10-60
            seconds. When you can read passages yourself, semantic_search_documents
            is faster and lets you reason over them directly.
            """
            return await offload(semantic.ask, question, sources, doc_types, financial_year)

        @server.tool()
        async def sort_documents(
            order: Literal["similarity", "newest"] = "similarity", start: str | None = None
        ) -> dict[str, Any]:
            """Arrange the visible library so alike documents sit together, or return it to newest first.

            - similarity: orders every visible document so neighbors are about
              alike things, by the cosine similarity of the mean of each
              document's stored passage embeddings; nothing is embedded again.
              It starts from start (an exact document name) or the newest
              document. The order is saved: the web library, favorites, and
              list_documents follow it. Documents added or restored later are
              slotted in next to their most similar neighbors; sort again now
              and then to tidy the order.
            - newest: clears the saved order.
            """
            return await offload(self.service.showcase.sort, order, start)

        @server.tool()
        async def get_semantic_index_status() -> dict[str, Any]:
            """Report the semantic index: embedding model, documents indexed or pending, passage
            count, the similarity measure used, and the last embedding error, if any."""
            return await offload(semantic.status)

        @server.tool()
        async def reindex_semantic_search(names: list[str] | None = None) -> dict[str, Any]:
            """Embed the given documents again (or every document when names is omitted).

            Not needed after uploads or edits, which are indexed automatically within
            seconds; use it after changing the embedding model or passage settings.
            """
            return await offload(semantic.reindex, names)

    def _register_reanalysis_tools(self) -> None:
        server, reanalysis = self.server, self.service.reanalysis

        @server.tool()
        async def preview_reanalysis(
            names: list[str] | None = None, doc_types: DocTypes = None, include_current: bool = False
        ) -> dict[str, Any]:
            """List the documents start_reanalysis would analyze again, with why, without starting.

            By default these are files never indexed, changed on disk, or analyzed by a
            different model or schema version than the current DOCUMENT_MODEL (shown as
            "model"). names and doc_types narrow the selection; include_current also
            selects documents already analyzed by the current model.
            """
            return await offload(reanalysis.preview, names, doc_types, include_current)

        @server.tool()
        async def start_reanalysis(
            names: list[str] | None = None, doc_types: DocTypes = None, include_current: bool = False
        ) -> dict[str, Any]:
            """Re-run parsing, classification, and extraction on stored documents in the background.

            Use after changing the document model or schemas, to bring previously
            extracted details up to date. Selection is as in preview_reanalysis; each
            document keeps its stored type. Titles, summaries, tags, details, and review
            flags are replaced by the new analysis; favorites, hidden status, and public
            URLs are kept. Each document takes about a minute; follow progress with
            get_reanalysis_status. After a restart or stop_reanalysis, start again to
            continue with the documents still left.
            """
            return await offload(reanalysis.start, names, doc_types, include_current)

        @server.tool()
        def get_reanalysis_status() -> dict[str, Any]:
            """Progress of the current or last re-analysis: counts, the document in progress,
            failures, and documents whose new analysis has review flags."""
            return reanalysis.status()

        @server.tool()
        def stop_reanalysis() -> dict[str, Any]:
            """Stop the running re-analysis after the document in progress."""
            return reanalysis.stop()

    def _register_spending_tools(self) -> None:
        server, spending = self.server, self.service.spending

        @server.tool()
        async def spending_patterns(financial_year: str | None = None, limit: int = 10) -> dict[str, Any]:
            """Where the money goes: recurring payments and the largest single payments.

            Reads every visible bank and credit card statement's transactions from
            Lexia's graph, where each transaction links to a counterparty (its
            description without reference numbers and payment-rail words such as
            UPI, NEFT, or the bank code: "UPI/DR/4123/SWIGGY/YESB" is Swiggy).
            recurring lists counterparties paid more than once, the most spent on
            first, with how many times, in how many months, the total, the largest
            payment, the first and last dates, and the statements they came from.
            largest lists single payments, biggest first. A payment listed in two
            overlapping statements counts once. Pass financial_year ("2024-25") to
            keep to one year. Hidden documents are never included.
            """
            limit = max(1, min(int(limit), 50))
            return {
                "financial_year": financial_year,
                "recurring": await offload(spending.recurring, financial_year, limit),
                "largest": await offload(spending.largest, financial_year, limit),
            }

    def _register_lab_test_tools(self) -> None:
        server, lab_tests = self.server, self.service.lab_tests

        @server.tool()
        async def list_lab_tests(missing_only: bool = False) -> dict[str, Any]:
            """List every test in the user's health reports with what it measures.

            Each test has its panel, how many reports have it, about (its short
            explanation, shown in Luna Vita when the person opens the test), and
            source: "model" when Luna Sentia's local model wrote it on upload,
            "assistant" when an assistant did, or null when none exists yet.
            missing_only lists only the tests without one. Use this after a health
            report is uploaded, then write explanations with explain_lab_tests.
            """
            return await offload(lab_tests.listing, missing_only)

        @server.tool()
        async def explain_lab_tests(explanations: list[dict[str, str]]) -> dict[str, Any]:
            """Save what lab tests measure, shown in Luna Vita when the person opens a test.

            explanations is a list of {"test_name": ..., "about": ...}, up to 200,
            with test_name as list_lab_tests gives it. Write about in plain English,
            one or two short sentences (under 400 characters): what the test measures
            and why it is checked, expanding abbreviations. Give no reference ranges,
            advice, or reading of the person's own results. A saved explanation
            replaces the local model's (source "model") or an earlier one, and the
            local model never overwrites it. Write them for the tests without one,
            and replace a model's explanation that is wrong, vague, or unclear.
            """
            return await offload(lab_tests.save, explanations)

    def _register_import_tools(self) -> None:
        server, imports = self.server, self.service.imports

        @server.tool()
        async def google_drive_status() -> dict[str, Any]:
            """Show whether Google Drive is connected, and the sign-in link when it needs one.

            Give the user authorization_url to open in a browser, also when
            sign_in_expired is true: Google has ended the saved sign-in, and signing in
            again fixes it. Lexia only ever asks for read-only access to their Drive.
            """
            status = await offload(imports.drive_status)
            if status["configured"] and (not status["connected"] or status["sign_in_expired"]):
                status["authorization_url"] = imports.authorization_url()
            return status

        @server.tool()
        async def list_drive_folders(parent_folder_id: str | None = None) -> dict[str, Any]:
            """List the folders in My Drive's root, or inside parent_folder_id."""
            return {"folders": await offload(imports.drive_folders, parent_folder_id)}

        @server.tool()
        async def import_drive_folder(
            folder: str, recursive: bool = True, doc_type: DocTypeName | None = None
        ) -> dict[str, Any]:
            """Import every PDF, image, Word, and Excel file in a Google Drive folder into Lexia, as a background job.

            folder is a folder link, ID, or exact name (if several folders share
            the name, the error lists their IDs to choose from). Subfolders are
            included unless recursive=false; Google Docs, Sheets, and Slides, and
            Word and Excel files, are imported as PDFs. Files already imported unchanged are skipped, so
            re-running a folder only adds what is new. Returns a job; follow its
            progress with get_import_job. Each document takes about 20-40 seconds.
            """
            return await offload(imports.import_drive_folder, folder, recursive, doc_type)

        @server.tool()
        async def gmail_status() -> dict[str, Any]:
            """Show whether Gmail is connected, and the sign-in link when it needs one.

            Give the user authorization_url to open in a browser, also when
            sign_in_expired is true: Google has ended the saved sign-in, and signing in
            again fixes it. Lexia only ever asks for read-only access to their Gmail.
            """
            status = await offload(imports.gmail_status)
            if status["configured"] and (not status["connected"] or status["sign_in_expired"]):
                status["authorization_url"] = imports.gmail_authorization_url()
            return status

        @server.tool()
        async def preview_gmail_import(query: str) -> dict[str, Any]:
            """List the first attachments a Gmail search finds, without importing anything.

            query uses Gmail's search syntax, such as
            from:icicibank.com "credit card" statement after:2024/01/01. Only mails with
            attachments count. Check this with the user before import_gmail: a broad
            search can pull in unrelated files.
            """
            return await offload(imports.preview_gmail, query)

        @server.tool()
        async def import_gmail(
            query: str,
            doc_type: DocTypeName | None = None,
            password: str | None = None,
            password_details: str | None = None,
        ) -> dict[str, Any]:
            """Import every PDF, image, Word, and Excel attachment of the mails a Gmail search finds, as a background job.

            Use this for requests like "load all my ICICI credit card statements". query
            uses Gmail's search syntax; preview it first with preview_gmail_import.
            Attachments imported before are skipped, so re-running a search only adds
            what is new. A locked PDF is tried with password, then any password that
            opened an earlier file of this job, then what the local model works out
            from its mail. Password rules usually need personal details: pass what the
            user gives you in password_details, such as "Name: Asha Rao, born
            07-03-1990, card ending 1234". Those stay in memory and are not stored.
            Files still locked are reported as needs_password; running the import again
            with better details retries them. Follow the job with get_import_job.
            """
            return await offload(imports.import_gmail, query, doc_type, password, password_details)

        @server.tool()
        async def upload_documents(items: UploadItems) -> dict[str, Any]:
            """Upload many documents at once, as a background job.

            Each item has exactly one source: file (a chat attachment),
            document_url, content_base64, drive_file_id, or gmail_attachment, plus an optional name,
            password, and doc_type. Each file is classified and extracted like
            upload_document; follow the job with get_import_job. Photos and scans are
            typed out by the local model here; to transcribe them yourself, which is more
            reliable, use upload_document for each. To retry Drive
            files reported as needs_password, pass their drive_file_id with the password;
            for Gmail ones, pass their source_id as gmail_attachment.
            """
            payload = [
                {**item.model_dump(exclude={"file"}), "file": item.file.model_dump() if item.file else None}
                for item in items
            ]
            return await offload(imports.upload_batch, payload)

        @server.tool()
        async def get_import_job(job_id: str, include_files: bool = True) -> dict[str, Any]:
            """Report an import job's progress and each file's outcome.

            status is queued, listing, running, done, or failed; a job a restart cut
            off resumes by itself at the file it was on. outcomes counts imported, duplicate (already in Lexia),
            skipped (imported before, unchanged), needs_password, unsupported,
            and failed files; each file lists its name, Drive path, outcome, the
            Lexia document_name it became, and any error. While running,
            current_item is the file being imported and current_started_at when
            it started. retryable says whether retry_import_job has anything to retry.
            """
            return await offload(imports.job, job_id, include_files)

        @server.tool()
        async def retry_import_job(job_id: str) -> dict[str, Any]:
            """Retry a finished import job's failed files as a new background job.

            Failed files (for example ones the model was unavailable for) are
            queued again with their original type and password; a folder import
            whose listing failed lists the folder again. Locked PDFs
            (needs_password) are not retried here: pass their drive_file_id and
            password to upload_documents. A job can be retried once; retry the
            new job if files fail again. Follow the new job with get_import_job.
            """
            return await offload(imports.retry, job_id)

        @server.tool()
        async def list_import_jobs(limit: int = 10) -> dict[str, Any]:
            """List recent import jobs, newest first, with their progress."""
            return {"jobs": await offload(imports.jobs_list, limit)}

    def _register_mutation_tools(self) -> None:
        server, visible, sources, uploads = (
            self.server,
            self.service.visible,
            self.sources,
            self.service.uploads,
        )
        assistant = self.service.assistant

        def upload(
            name: str | None,
            base64_data=None,
            document_url=None,
            file=None,
            password=None,
            doc_type=None,
        ) -> dict[str, Any]:
            source = sources.resolve(base64_data, document_url, file.model_dump() if file else None)
            return assistant.upload(name or source.suggested_name, source.data, password, doc_type)

        def copies(base64_data=None, document_url=None, file=None) -> dict[str, Any]:
            source = sources.resolve(base64_data, document_url, file.model_dump() if file else None)
            same = visible.same_documents(source.data)
            return {"exists": bool(same), "same": same}

        @server.tool(meta=FILE_PARAMS_META)
        async def check_document_exists(
            file: FileInput = None,
            document_url: str | None = None,
            content_base64: str | None = None,
        ) -> dict[str, Any]:
            """Check whether a document is already in Luna Lexia before adding it.

            Provide exactly one source, as for upload_document. "same" lists stored documents
            that are this one: the identical file, or the same PDF saved again with other bytes
            (its text layer matches; a re-downloaded statement, say). "exists" is true when there
            is any. A scan or photo only matches an identical file. Only visible documents are checked.
            """
            return await offload(copies, content_base64, document_url, file)

        @server.tool(meta=FILE_PARAMS_META)
        async def upload_document(
            name: str | None = None,
            file: FileInput = None,
            document_url: str | None = None,
            content_base64: str | None = None,
            password: str | None = None,
            doc_type: DocTypeName | None = None,
        ) -> dict[str, Any]:
            """Add a PDF, a photo/scan (PNG, JPEG, WebP), or a Word or Excel file to Luna Lexia.

            The document is parsed (with OCR for scans), classified (payslip,
            Form 16, bank statement...), and its type's details are extracted
            and checked; the result includes them and any review_flags. Provide
            exactly one source:
            - file: a document the user attached in chat (ChatGPT supplies it).
            - document_url: a public HTTPS URL or a data URL.
            - content_base64: Base64 bytes; only practical for small files.
            To upload a local file from a shell or code sandbox, use
            create_upload_link instead of Base64.

            A photo or scan is stored as a typed PDF, which you write: the reply is
            then status "needs_transcription" and nothing is stored yet. Look at it with
            view_photo_upload, then call finish_photo_upload with what it says.

            A protected PDF is stored unlocked. It is tried with password, then
            with the user's saved passwords (those saved for doc_type first): so
            pass doc_type when the user says what it is ("my card statement" ->
            credit_card_statement). The reply's opened_with_saved_password names
            the one that worked. If none opens it, tell the user, ask for the
            password, upload again with it, and offer to save it with
            save_document_password.
            Word (DOCX, DOC) and Excel (XLSX, XLS) files are converted to a PDF,
            one page per sheet, and stored under the same name with .pdf.
            doc_type skips guessing when the type is known. name is optional: the
            extension is corrected to match the format, a taken name gets a
            numeric suffix, and an exact duplicate returns status "duplicate".
            Maximum size: 50 MiB. Analysis can take a minute.
            For a health_report, then call list_lab_tests and write a plain explanation
            of each test with explain_lab_tests: Luna Vita shows it when the person
            opens that test.
            """
            return await offload(upload, name, content_base64, document_url, file, password, doc_type)

        @server.tool()
        async def add_document(
            name: str,
            content_base64: str,
            password: str | None = None,
            doc_type: DocTypeName | None = None,
        ) -> dict[str, Any]:
            """Add a small document from Base64. Prefer upload_document for attachments and URLs."""
            return await offload(upload, name, content_base64, None, None, password, doc_type)

        @server.tool()
        async def view_photo_upload(upload_id: str, page: int = 1) -> list:
            """Look at a photo or scan you uploaded that waits to be transcribed (status "needs_transcription")."""
            return [MCPImage(data=await offload(assistant.page, upload_id, page), format="jpeg"), {"page": page}]

        @server.tool()
        async def finish_photo_upload(upload_id: str, pages: list[str] | None = None) -> dict[str, Any]:
            """Store a photo or scan you uploaded as a typed PDF, from your transcription of it.

            pages has one Markdown text per page: everything printed or written on it, in
            reading order. Use # for the letterhead or title, ## for section headings,
            **Label:** value lines for details (one per line), - bullets, and tables for
            tabular data. Copy names, numbers, dates, and doses exactly, write [illegible]
            for what you cannot read, and add nothing of your own. Look at every page with
            view_photo_upload first. Only if you cannot see images, leave pages out: a local
            model then transcribes it, less reliably.

            Lexia checks your numbers against its own OCR and reports differences in
            review_flags: look at the photo again and tell the user about any that remain.
            The original picture is kept inside the PDF as an attachment.
            """
            return await offload(assistant.photos.finish, upload_id, pages)

        passwords = self.service.passwords
        if passwords is not None:

            @server.tool()
            async def save_document_password(
                label: str, password: str, doc_type: DocTypeName | None = None
            ) -> dict[str, Any]:
                """Save the password of a kind of locked PDF, so the next one opens by itself.

                label names it for the user ("HDFC card statement"); doc_type is the
                kind of document it opens (credit_card_statement, payslip...), whose
                locked uploads try it first; without one it is tried on any locked
                PDF after the others. Stored encrypted; never shown again.
                """
                return await offload(passwords.save, label, password, doc_type)

            @server.tool()
            async def list_document_passwords() -> dict[str, Any]:
                """List the saved passwords by label and doc_type, with when each last opened a PDF.

                The passwords themselves are never returned.
                """
                return await offload(passwords.listing)

            @server.tool()
            async def forget_document_password(password_id: int) -> dict[str, Any]:
                """Delete a saved password by its password_id from list_document_passwords."""
                return await offload(passwords.forget, password_id)

        @server.tool()
        def create_upload_link(name: str, replace: bool = False) -> dict[str, Any]:
            """Create a single-use HTTPS link for uploading a local document file.

            Use this when you can run commands (a shell or code sandbox) and have
            the document as a file: POST its bytes to upload_url, for example with
            the returned curl_example. The link expires after 15 minutes. If the reply is
            status "needs_transcription", the file is a photo: view_photo_upload, then
            finish_photo_upload. With
            replace=true, name must be an existing visible document to overwrite.
            """
            return uploads.create_link(name, replace)

        @server.tool(meta=FILE_PARAMS_META)
        async def replace_document(
            name: str,
            content_base64: str | None = None,
            document_url: str | None = None,
            file: FileInput = None,
            password: str | None = None,
            doc_type: DocTypeName | None = None,
        ) -> dict[str, Any]:
            """Re-analyze and atomically replace a non-hidden document and its details.

            Provide exactly one of file, document_url, or content_base64; the new
            file must have the same format as the existing file's extension. A photo or
            scan can replace a PDF: it is then typed out first, as with upload_document.
            """

            def replace() -> dict[str, Any]:
                source = sources.resolve(content_base64, document_url, file.model_dump() if file else None)
                return assistant.replace(name, source.data, password, doc_type)

            return await offload(replace)

        @server.tool()
        async def reextract_document(name: str, doc_type: DocTypeName | None = None) -> dict[str, Any]:
            """Classify a visible document again and re-extract its details.

            Pass doc_type when the stored type is wrong; the details are then
            extracted with that type's schema. Manual corrections are replaced.
            """
            return await offload(visible.reextract, name, doc_type)

        @server.tool()
        def update_document_metadata(
            name: str,
            title: str | None = None,
            summary: str | None = None,
            add_tags: list[str] | None = None,
            remove_tags: list[str] | None = None,
            extracted: dict[str, Any] | None = None,
            mark_reviewed: bool = False,
        ) -> dict[str, Any]:
            """Edit a visible document's title, summary, tags, or extracted fields.

            extracted holds corrected values for top-level fields of the
            document's type, for example {"net_pay": 85000, "pay_date":
            "2025-03-31"}; they are validated against the type's schema (see
            list_document_types), and the key facts and review_flags are
            recomputed. Set mark_reviewed=true only after the user confirms the
            details are correct; it clears review_flags and the "needs review"
            tag. Tags must be lowercase; a tag containing capital letters is
            rejected and nothing is changed.
            """
            MetadataRules.require_lowercase_tags(add_tags, "add_tags")
            MetadataRules.require_lowercase_tags(remove_tags, "remove_tags")
            change = MetadataChange(title, summary, add_tags, remove_tags, extracted, mark_reviewed)
            return {"status": "metadata_updated", **visible.update_metadata(name, change)}

        @server.tool()
        async def update_documents_metadata(updates: MetadataUpdates) -> dict[str, Any]:
            """Edit titles, summaries, tags, and extracted fields on up to 100 documents.

            Each entry is applied independently: successes are listed under
            "updated" and per-document errors under "failed" (for example a
            missing name or a field that does not belong to the document's type).
            Tags must be lowercase; any capitalized tag rejects the whole batch
            and nothing is changed.
            """
            for update in updates:
                MetadataRules.require_lowercase_tags(update.add_tags, f"add_tags for {update.name!r}")
                MetadataRules.require_lowercase_tags(update.remove_tags, f"remove_tags for {update.name!r}")
            changes = [
                (
                    update.name,
                    MetadataChange(
                        update.title,
                        update.summary,
                        update.add_tags,
                        update.remove_tags,
                        update.extracted,
                        update.mark_reviewed,
                    ),
                )
                for update in updates
            ]
            return {"status": "metadata_updated", **await offload(visible.update_metadata_many, changes)}

        @server.tool()
        async def rename_documents(renames: RenameRequests) -> dict[str, Any]:
            """Rename up to 100 visible documents at once, applied in the given order.

            The same rules as rename_document apply to each: only letters,
            numbers, and underscores, the extension unchanged, and the immutable
            ID and public URL kept. Each rename is independent: successes are
            listed under "renamed" and per-document errors under "failed".
            """
            pairs = [(rename.name, rename.new_name) for rename in renames]
            return {"status": "renamed", **await offload(visible.rename_many, pairs)}

        @server.tool()
        def rename_document(name: str, new_name: str) -> dict[str, Any]:
            """Rename a document using only letters, numbers, and underscores.

            Keep the existing extension. Spaces, hyphens, and other special
            characters are not allowed. The immutable ID and public URL remain
            unchanged.
            """
            return visible.rename(name, new_name)

        @server.tool()
        def set_favorite_documents(names: list[str], favorite: bool) -> dict[str, Any]:
            """Add or remove visible documents from Favorites.

            Use exact filenames returned by list_documents or search_documents.
            Set favorite to true to add the documents or false to remove them.
            """
            return visible.set_favorite(names, favorite)

        @server.tool()
        def remove_document(name: str) -> dict[str, str]:
            """Remove a non-hidden document and its persisted metadata consistently."""
            return visible.remove(name)

        @server.tool()
        async def remove_documents(names: list[str]) -> dict[str, Any]:
            """Permanently remove up to 100 visible documents and their metadata at once.

            Use exact names from list_documents, search_documents, or
            list_document_data; for example, to clear out every statement from one
            bank, page search_documents and pass the names here. Deletion cannot be
            undone, so confirm the selection with the user first. Each removal is independent:
            successes are listed under "removed" and per-document errors (such as a
            missing or hidden name) under "failed".
            """
            return {"status": "deleted", **await offload(visible.remove_many, names)}
