"""REST routes used by the Luna Lexia Streamlit interface, peer apps, and public links.

Unlike public image links, document metadata holds PANs, salaries, and account
details, so every metadata and mutation route requires the private API token.
Only health, icons, public document links (unguessable IDs), and single-use
upload and download links are open.
"""

import inspect

import html
from collections.abc import Callable
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response

from app.core import tenancy
from app.integrations import model_usage
from app.core.models import MetadataChange
from app.services.application import LexiaService
from app.services.documents import display_name
from app.services.uploads import UploadLinkNotFound
from app.transport.auth import APIAuthenticator
from app.transport.branding import ServerBranding


async def answer(handler, request):
    """A route's answer: a plain handler runs on the event loop as it is, a coroutine handler is awaited."""
    result = handler(request)
    return await result if inspect.isawaitable(result) else result


# A route handler: a plain function, or a coroutine function when it awaits something.
Handler = Callable[[Request], Any]


class LexiaHTTPRoutes:
    """Translate HTTP requests into service calls and results into JSON."""

    PUBLIC_DOCUMENT_HEADERS = {
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }
    ICON_HEADERS = {
        "Cache-Control": "public, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }

    def __init__(
        self,
        server: FastMCP,
        service: LexiaService,
        branding: ServerBranding,
        api_token: str,
        companion_token: str = "",
    ) -> None:
        self.server = server
        self.service = service
        self.branding = branding
        self.authenticator = APIAuthenticator(api_token)
        self.companion = APIAuthenticator(companion_token) if companion_token else None
        self._register()
        self._register_companion_documents()

    def _register_companion_documents(self) -> None:
        """Let Luna Socia add a document the owner sent in its chat, hidden unless asked otherwise.

        The body is {"content_base64": ..., "name": optional, "hidden": true by default}. The same
        document already on that side (the same file, or the same PDF saved again) comes back as
        "duplicate". A hidden one is answered with its name, title and type only, never a link.
        """
        visible = self.service.visible

        async def add(request: Request):
            if self.companion is None:
                return JSONResponse(
                    {"error": "Companion uploads are off; set LUNALEXIA_COMPANION_TOKEN in Luna Lexia."}, status_code=503
                )
            rejection = self.companion.rejection(request)
            if rejection is not None:
                return rejection
            payload = await self.payload(request)
            encoded = payload.get("content_base64")
            if not isinstance(encoded, str) or not encoded:
                raise ValueError("Send the document as content_base64.")
            hidden = payload.get("hidden", True)
            if not isinstance(hidden, bool):
                raise ValueError("hidden must be true or false.")
            data = visible.decoder.decode_base64(encoded)
            return await anyio.to_thread.run_sync(visible.add_from_companion, payload.get("name"), data, hidden)

        self.route("POST", "/api/companion/documents", add, 201, protected=False)

    @staticmethod
    def error(error: Exception) -> JSONResponse:
        status = 400
        if isinstance(error, PermissionError):
            status = 401
        elif isinstance(error, FileNotFoundError):
            status = 404
        return JSONResponse({"error": str(error)}, status_code=status)

    @staticmethod
    async def payload(request: Request) -> dict[str, Any]:
        """Parse a JSON object request body."""
        value = await request.json()
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    @classmethod
    async def metadata_change(cls, request: Request) -> MetadataChange:
        payload = await cls.payload(request)
        mark_reviewed = payload.get("mark_reviewed", False)
        if not isinstance(mark_reviewed, bool):
            raise ValueError("mark_reviewed must be true or false.")
        extracted = payload.get("extracted")
        if extracted is not None and not isinstance(extracted, dict):
            raise ValueError("extracted must be an object of field values.")
        return MetadataChange(
            title=payload.get("title"),
            summary=payload.get("summary"),
            add_tags=payload.get("add_tags"),
            remove_tags=payload.get("remove_tags"),
            extracted=extracted,
            mark_reviewed=mark_reviewed,
        )

    @classmethod
    async def metadata_changes(cls, request: Request) -> list[tuple[str, MetadataChange]]:
        """Parse ``{"changes": [{"name", "title", "summary", "add_tags", "remove_tags", ...}, ...]}``."""
        changes = (await cls.payload(request)).get("changes")
        if not isinstance(changes, list) or not all(
            isinstance(change, dict) and isinstance(change.get("name"), str) for change in changes
        ):
            raise ValueError("changes must be a list of objects that each have a name.")
        parsed = []
        for change in changes:
            mark_reviewed = change.get("mark_reviewed", False)
            extracted = change.get("extracted")
            if not isinstance(mark_reviewed, bool) or (extracted is not None and not isinstance(extracted, dict)):
                raise ValueError("mark_reviewed must be true or false, and extracted an object.")
            parsed.append((change["name"], MetadataChange(
                title=change.get("title"), summary=change.get("summary"), add_tags=change.get("add_tags"),
                remove_tags=change.get("remove_tags"), extracted=extracted, mark_reviewed=mark_reviewed,
            )))
        return parsed

    @staticmethod
    def name(request: Request) -> str:
        return request.path_params["name"]

    @staticmethod
    def filters(request: Request) -> tuple[list[str] | None, str | None]:
        """Read repeatable ``doc_type`` and a single ``financial_year`` query parameter."""
        doc_types = request.query_params.getlist("doc_type") or None
        return doc_types, request.query_params.get("financial_year") or None

    def route(
        self,
        method: str,
        path: str,
        handler: Handler,
        status: int = 200,
        *,
        protected: bool = True,
    ) -> None:
        """Register ``handler`` with uniform error translation and, by default, auth."""

        async def endpoint(request: Request) -> Response:
            try:
                if protected:
                    rejection = self.authenticator.rejection(request)
                    if rejection is not None:
                        return rejection
                result = await answer(handler, request)
                if isinstance(result, Response):
                    return result
                return JSONResponse(result, status_code=status)
            except Exception as error:
                return self.error(error)

        self.server.custom_route(path, methods=[method])(endpoint)

    def _register(self) -> None:
        self.route("GET", "/health", self.health, protected=False)
        self.route("GET", "/api/models", self.models)
        self._register_icons()
        self._register_documents()
        self._register_favorites()
        self._register_downloads()
        self._register_uploads()
        self._register_hidden_documents()
        if self.service.imports is not None:
            self._register_imports()
        if self.service.passwords is not None:
            self._register_passwords()

    def health(self, request: Request) -> dict:
        return {"status": "ok", "service": "luna-lexia"}

    def models(self, request: Request) -> dict:
        """For Luna Sentia's model monitor: the models this app runs itself, outside Ollama.

        They run on the home's GPU, so only the owner sees them.
        """
        tenancy.require_owner("Seeing the app's own models")
        return model_usage.report("lexia")

    def _register_icons(self) -> None:
        branding = self.branding

        def favicon(request: Request):
            return FileResponse(
                branding.favicon_path(), media_type="image/x-icon", headers=self.ICON_HEADERS
            )

        def icon(request: Request):
            return FileResponse(
                branding.icon_path(self.name(request)),
                media_type="image/png",
                headers=self.ICON_HEADERS,
            )

        def home(request: Request):
            return HTMLResponse(branding.home_page(), headers=self.ICON_HEADERS)

        self.route("GET", "/", home, protected=False)
        self.route("GET", "/favicon.ico", favicon, protected=False)
        self.route("GET", "/icons/{name}", icon, protected=False)

    def _register_documents(self) -> None:
        visible, service = self.service.visible, self.service

        async def metadata(request: Request):
            doc_types, financial_year = self.filters(request)
            return {"documents": await anyio.to_thread.run_sync(visible.list, doc_types, financial_year)}

        def document_types(request: Request):
            return {"document_types": service.document_types()}

        async def details(request: Request):
            return await anyio.to_thread.run_sync(visible.details, self.name(request))

        async def text(request: Request):
            first = int(request.query_params.get("first_page", 1))
            last = request.query_params.get("last_page")
            return await anyio.to_thread.run_sync(
                visible.read_text,
                self.name(request),
                first,
                int(last) if last else None,
                service.max_read_chars,
            )

        def public_document(request: Request):
            identifier = self.name(request)
            # An unknown identifier may be a filename from an old link: only the owner's work.
            with tenancy.acting_as(visible.documents.user_of_document_id(identifier) or tenancy.OWNER):
                path = visible.public_path(identifier)
            return FileResponse(
                path,
                headers={
                    "Content-Disposition": f'inline; filename="{display_name(path.name)}"',
                    **self.PUBLIC_DOCUMENT_HEADERS,
                },
            )

        async def upload(request: Request):
            payload = await self.payload(request)
            created = await anyio.to_thread.run_sync(
                lambda: visible.ingest(
                    payload["name"],
                    payload["content_base64"],
                    password=payload.get("password") or None,
                    doc_type=payload.get("doc_type") or None,
                )
            )
            return {"status": "created", **created}

        def delete(request: Request):
            return visible.remove(self.name(request))

        async def rename(request: Request):
            payload = await self.payload(request)
            return visible.rename(self.name(request), payload.get("new_name", ""))

        async def update_metadata(request: Request):
            change = await self.metadata_change(request)
            return {
                "status": "metadata_updated",
                **visible.update_metadata(self.name(request), change),
            }

        async def reextract(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(
                visible.reextract, self.name(request), payload.get("doc_type") or None
            )

        async def delete_many(request: Request):
            names = (await self.payload(request)).get("names", [])
            return await anyio.to_thread.run_sync(visible.remove_many, names)

        async def update_metadata_many(request: Request):
            changes = await self.metadata_changes(request)
            return await anyio.to_thread.run_sync(visible.update_metadata_many, changes)

        self.route("GET", "/api/metadata", metadata)
        async def lab_tests(request: Request):
            return await anyio.to_thread.run_sync(self.service.lab_tests.explanations)

        self.route("GET", "/api/document-types", document_types)
        if self.service.lab_tests is not None:
            self.route("GET", "/api/lab-tests", lab_tests)
        self.route("GET", "/api/documents/{name}", details)
        self.route("GET", "/api/documents/{name}/text", text)
        self.route("GET", "/api/public/documents/{name}", public_document, protected=False)
        self.route("POST", "/api/documents", upload, 201)
        self.route("POST", "/api/documents/delete", delete_many)
        self.route("POST", "/api/documents/metadata", update_metadata_many)
        self.route("DELETE", "/api/documents/{name}", delete)
        self.route("POST", "/api/documents/{name}/rename", rename)
        self.route("POST", "/api/documents/{name}/metadata", update_metadata)
        self.route("POST", "/api/documents/{name}/reextract", reextract)

    def _register_downloads(self) -> None:
        downloads = self.service.downloads

        def download(request: Request):
            try:
                ticket, path = downloads.archive(request.path_params["token"])
            except FileNotFoundError as error:
                return JSONResponse({"error": str(error)}, status_code=404)
            return FileResponse(
                path,
                media_type="application/zip",
                filename=ticket.file_name,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )

        self.route("GET", "/api/downloads/{token}", download, protected=False)

    @staticmethod
    async def read_upload(request: Request, max_bytes: int) -> tuple[bytes, str | None, str | None]:
        """Read a raw or multipart (field ``file``) upload body, enforcing ``max_bytes``.

        A PDF password may come as a multipart field or a query parameter named
        ``password``; returns the bytes, the client's filename, and the password.
        """
        too_large = ValueError(f"Upload exceeds the {max_bytes // (1024 * 1024)} MiB limit.")
        password = request.query_params.get("password") or None
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            async with request.form(max_files=1) as form:
                upload = form.get("file")
                if upload is None or isinstance(upload, str):
                    raise ValueError("Send the document in a multipart field named 'file'.")
                data = await upload.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise too_large
                form_password = form.get("password")
                if isinstance(form_password, str) and form_password:
                    password = form_password
                return data, upload.filename, password
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > max_bytes:
                raise too_large
        return bytes(data), None, password

    def _register_uploads(self) -> None:
        uploads = self.service.uploads

        async def receive(request: Request):
            data, file_name, password = await self.read_upload(request, uploads.max_bytes)
            try:
                return await anyio.to_thread.run_sync(
                    uploads.receive, request.path_params["token"], data, file_name, password
                )
            except UploadLinkNotFound as error:
                return JSONResponse({"error": str(error)}, status_code=404)

        self.route("POST", "/api/uploads/{token}", receive, 201, protected=False)

    def _register_favorites(self) -> None:
        visible = self.service.visible

        def favorites(request: Request):
            return {"documents": visible.favorites()}

        async def update_favorites(request: Request):
            payload = await self.payload(request)
            favorite = payload.get("favorite")
            if not isinstance(favorite, bool):
                raise ValueError("favorite must be true or false.")
            return visible.set_favorite(payload.get("names", []), favorite)

        self.route("GET", "/api/favorites", favorites)
        self.route("POST", "/api/favorites", update_favorites)

    def _register_imports(self) -> None:
        imports = self.service.imports

        def page(title: str, message: str) -> HTMLResponse:
            return HTMLResponse(
                f"<!doctype html><title>Luna Lexia</title><body style='font-family:sans-serif;padding:2rem'>"
                f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p></body>"
            )

        async def status(request: Request):
            return await anyio.to_thread.run_sync(imports.drive_status)

        def authorization_url(request: Request):
            return {"url": imports.authorization_url()}

        async def callback(request: Request):
            if request.query_params.get("error"):
                return page("Google Drive was not connected", request.query_params["error"])
            try:
                state = request.query_params.get("state", "")
                # Google's redirect carries no session: the signed state says who started it.
                with tenancy.acting_as(imports.oauth.user_of(state)):
                    email = await anyio.to_thread.run_sync(imports.connect, str(request.url), state)
            except Exception as error:  # noqa: BLE001 - shown to the person who signed in
                return page("Google Drive was not connected", str(error))
            return page("Google Drive connected to Luna Lexia", f"Signed in as {email}. You can close this tab.")

        def disconnect(request: Request):
            return imports.disconnect()

        async def gmail_status(request: Request):
            return await anyio.to_thread.run_sync(imports.gmail_status)

        def gmail_authorization_url(request: Request):
            return {"url": imports.gmail_authorization_url()}

        async def gmail_callback(request: Request):
            if request.query_params.get("error"):
                return page("Gmail was not connected", request.query_params["error"])
            try:
                state = request.query_params.get("state", "")
                # Google's redirect carries no session: the signed state says who started it.
                with tenancy.acting_as(imports.gmail_oauth.user_of(state)):
                    email = await anyio.to_thread.run_sync(imports.gmail_connect, str(request.url), state)
            except Exception as error:  # noqa: BLE001 - shown to the person who signed in
                return page("Gmail was not connected", str(error))
            return page("Gmail connected to Luna Lexia", f"Signed in as {email}. You can close this tab.")

        def gmail_disconnect(request: Request):
            return imports.gmail_disconnect()

        async def gmail_preview(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(imports.preview_gmail, payload.get("query", ""))

        async def gmail_import(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(
                imports.import_gmail,
                payload.get("query", ""),
                payload.get("doc_type") or None,
                payload.get("password") or None,
                payload.get("password_details") or None,
            )

        async def folders(request: Request):
            parent = request.query_params.get("parent") or None
            return {"folders": await anyio.to_thread.run_sync(imports.drive_folders, parent)}

        async def drive_folder(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(
                imports.import_drive_folder,
                payload.get("folder", ""),
                bool(payload.get("recursive", True)),
                payload.get("doc_type") or None,
            )

        async def batch(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(imports.upload_batch, payload.get("items") or [])

        def jobs(request: Request):
            return {"jobs": imports.jobs_list(int(request.query_params.get("limit", 10)))}

        def job(request: Request):
            return imports.job(request.path_params["job_id"])

        async def retry(request: Request):
            return await anyio.to_thread.run_sync(imports.retry, request.path_params["job_id"])

        self.route("GET", "/api/drive/status", status)
        self.route("GET", "/api/drive/authorization-url", authorization_url)
        self.route("GET", "/api/drive/callback", callback, protected=False)
        self.route("POST", "/api/drive/disconnect", disconnect)
        self.route("GET", "/api/drive/folders", folders)
        self.route("GET", "/api/gmail/status", gmail_status)
        self.route("GET", "/api/gmail/authorization-url", gmail_authorization_url)
        self.route("GET", "/api/gmail/callback", gmail_callback, protected=False)
        self.route("POST", "/api/gmail/disconnect", gmail_disconnect)
        self.route("POST", "/api/gmail/preview", gmail_preview)
        self.route("POST", "/api/imports/gmail", gmail_import, 201)
        self.route("POST", "/api/imports/drive-folder", drive_folder, 201)
        self.route("POST", "/api/imports/batch", batch, 201)
        self.route("GET", "/api/imports", jobs)
        self.route("GET", "/api/imports/{job_id}", job)
        self.route("POST", "/api/imports/{job_id}/retry", retry, 201)

    def _register_passwords(self) -> None:
        """Saved passwords of locked PDFs: listed by label, saved, changed, deleted, and shown to the UI gateway."""
        passwords = self.service.passwords

        async def listing(request: Request):
            return await anyio.to_thread.run_sync(passwords.listing)

        async def save(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(
                passwords.save, str(payload.get("label") or ""), str(payload.get("password") or ""),
                payload.get("doc_type") or None,
            )

        async def forget(request: Request):
            return await anyio.to_thread.run_sync(passwords.forget, int(request.path_params["password_id"]))

        async def update(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(
                passwords.update, int(request.path_params["password_id"]), str(payload.get("label") or ""),
                str(payload.get("password") or ""), payload.get("doc_type") or None,
            )

        async def reveal(request: Request):
            # Only the UI gateway calls this, once the person has typed their PIN.
            answer = await anyio.to_thread.run_sync(passwords.reveal, int(request.path_params["password_id"]))
            return JSONResponse(answer, headers={"Cache-Control": "no-store"})

        self.route("GET", "/api/passwords", listing)
        self.route("POST", "/api/passwords", save, 201)
        self.route("POST", "/api/passwords/{password_id:int}", update)
        self.route("GET", "/api/passwords/{password_id:int}/password", reveal)
        self.route("DELETE", "/api/passwords/{password_id:int}", forget)

    def _register_hidden_documents(self) -> None:
        hidden = self.service.hidden

        def documents(request: Request):
            return {"documents": hidden.list()}

        async def update_metadata(request: Request):
            change = await self.metadata_change(request)
            return {
                "status": "metadata_updated",
                **hidden.update_metadata(self.name(request), change),
            }

        async def reextract(request: Request):
            payload = await self.payload(request)
            return await anyio.to_thread.run_sync(
                hidden.reextract, self.name(request), payload.get("doc_type") or None
            )

        async def update_metadata_many(request: Request):
            changes = await self.metadata_changes(request)
            return await anyio.to_thread.run_sync(hidden.update_metadata_many, changes)

        # Off the event loop: a long selection means many file and database touches.
        async def hide(request: Request):
            names = (await self.payload(request)).get("names", [])
            return await anyio.to_thread.run_sync(hidden.set_hidden, names, True)

        async def restore(request: Request):
            names = (await self.payload(request)).get("names", [])
            return await anyio.to_thread.run_sync(hidden.set_hidden, names, False)

        async def delete(request: Request):
            names = (await self.payload(request)).get("names", [])
            return await anyio.to_thread.run_sync(hidden.remove_many, names)

        self.route("GET", "/api/hidden/documents", documents)
        self.route("POST", "/api/hidden/documents/metadata", update_metadata_many)
        self.route("POST", "/api/hidden/documents/{name}/metadata", update_metadata)
        self.route("POST", "/api/hidden/documents/{name}/reextract", reextract)
        self.route("POST", "/api/hidden/hide", hide)
        self.route("POST", "/api/hidden/delete", delete)
        self.route("POST", "/api/hidden/restore", restore)
