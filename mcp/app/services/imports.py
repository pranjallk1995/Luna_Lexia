"""Bulk imports into Lexia, from Google Drive folders, Gmail searches, or batches of uploads, as background jobs.

A job is stored with its request: a Drive folder or Gmail search to list, or the items to
import. Once a folder is listed, its file list replaces the request, and every
imported file is recorded with its position in that list. A job a restart cut
off therefore resumes by itself: it skips every recorded position and starts
over only the file that was in progress, without listing the folder again.

Each file is inspected (skipped if imported before unchanged, or not a PDF,
image, or Word or Excel file), downloaded, uploaded through Lexia's normal
upload (so it goes through the analysis pipeline, duplicate detection, PDF
unlocking, and Word and Excel conversion), and recorded. A
password-protected PDF is recorded as ``needs_password`` so it can be retried
with its password. A locked Gmail attachment is first tried with the job's password,
any password that opened an earlier file of the job, and what the model works out from
its mail; those and the person's details stay in memory only, for the job's length, so
one a restart cuts off reports those files as ``needs_password``. Jobs run one at a time on a background worker, because each
file takes seconds of model time and a folder can hold dozens.
"""

from __future__ import annotations

import contextvars
import itertools
import logging
import queue
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core import tenancy
from app.core.schemas import document_type
from app.data.repositories import ImportRepository, Row
from app.core.config import AppConfig
from app.integrations.drive import DriveSignInExpired, DriveClient, DriveFile, DriveOAuth
from app.integrations.extraction import PasswordFinder
from app.integrations.gmail import GmailClient, GmailDownload, GmailOAuth, GmailSignInExpired
from app.integrations.remote import DocumentSourceResolver

logger = logging.getLogger(__name__)

SOURCES = ("drive_file_id", "gmail_attachment", "document_url", "content_base64", "file")


class FileImporter:
    """Import one file into Lexia and record its outcome.

    Once an item is downloaded, the next one (``upcoming``) is downloaded and
    parsed on a background thread, so its Drive download and Docling pass overlap
    this item's model calls. Downloads never run at the same time, because the
    Drive client is not thread-safe: the next one starts after this one ends, and
    ``run`` waits for a pending one before using Drive itself.
    """

    def __init__(
        self,
        visible,
        sources: DocumentSourceResolver,
        imports: ImportRepository,
        password_finder: PasswordFinder | None = None,
    ) -> None:
        self.visible = visible
        self.sources = sources
        self.imports = imports
        self.password_finder = password_finder
        # Set by ImportService: the connected Gmail client, or None.
        self.gmail_provider: Callable[[], GmailClient | None] = lambda: None
        # Each running job's password, details, and the passwords that have worked. Memory only.
        self._secrets: dict[str, dict[str, Any]] = {}
        self._ahead: dict[tuple[str, int | None], Future] = {}
        self._fetcher = ThreadPoolExecutor(1, thread_name_prefix="lexia-import-ahead")

    def check_importable(self, item: dict[str, Any], file: Any) -> None:
        """Refuse a Drive file that is not a document, or was imported before unchanged."""
        if not file.importable:
            raise ImportSkipped("unsupported", f"{file.mime_type} files are not imported; Lexia stores PDFs, images, and Word and Excel files.")
        if not item.get("password") and self.imports.already_imported("drive", file.file_id, file.version):
            raise ImportSkipped("skipped")

    def prefetch(self, job_id: str, upcoming: dict[str, Any] | None, drive: DriveClient | None) -> None:
        """Start downloading the next item while this one is analyzed."""
        if upcoming is not None:
            self._ahead[(job_id, upcoming.get("position"))] = self._fetcher.submit(
                contextvars.copy_context().run, self.fetch_ahead, upcoming, drive
            )

    def record(self, job_id: str, item: dict[str, Any], file: Any, name: str, outcome: str,
               document_name: str | None, error: str | None) -> None:
        """Note one item's outcome on its job."""
        self.imports.record_item(
            job_id,
            {
                "source": "drive" if file or item.get("drive_file_id") else self.source_of(item),
                "source_id": file.file_id if file else item.get("drive_file_id") or item.get("document_url"),
                "content_md5": file.version if file else None,
                "name": name or "(unnamed)",
                "path": file.path if file else None,
                "outcome": outcome,
                "document_name": document_name,
                "error": error,
                "position": item.get("position"),
            },
        )

    def run(
        self, item: dict[str, Any], job_id: str, drive: DriveClient | None, upcoming: dict[str, Any] | None = None
    ) -> str:
        """Import one item, fetching ``upcoming`` ahead; return the item's outcome."""
        if item.get("gmail_attachment"):
            return self.run_gmail(item, job_id)
        fetched = self._fetched(job_id, item.get("position"))
        file, name = None, item.get("name") or item.get("drive_file_id") or ""
        try:
            if item.get("drive_file") or item.get("drive_file_id"):
                if drive is None:
                    raise ImportSkipped("failed", "Google Drive is not connected.")
                file = self.drive_file(item, drive)
                name = item.get("name") or file.upload_name
                self.check_importable(item, file)
            data, name = fetched or self.download(item, file, drive, name)
            self.prefetch(job_id, upcoming, drive)
            outcome, document_name, error = *self.upload(item, name, data), None
        except ImportSkipped as stop:
            outcome, document_name, error = stop.outcome, None, stop.error
        self.record(job_id, item, file, name, outcome, document_name, error)
        return outcome

    def remember(self, job_id: str, password: str | None, details: str | None) -> None:
        self._secrets[job_id] = {"password": password, "details": details, "worked": []}

    def forget(self, job_id: str) -> None:
        self._secrets.pop(job_id, None)

    def run_gmail(self, item: dict[str, Any], job_id: str) -> str:
        """Import one attachment, opening it first if it is locked; return its outcome."""
        source_id, name = item["gmail_attachment"], item.get("name") or ""
        try:
            gmail = self.gmail_provider()
            if gmail is None:
                raise ImportSkipped("failed", "Gmail is not connected.")
            if not item.get("password") and self.imports.already_imported("gmail", source_id, None):
                raise ImportSkipped("skipped")
            try:
                download = gmail.download(source_id)
            except Exception as error:  # noqa: BLE001 - a deleted mail is reported, not raised
                raise ImportSkipped("failed", f"Download failed: {error}"[:500]) from error
            name = name or download.attachment.upload_name
            data = self.opened(download, item, job_id)
            outcome, document_name, error = *self.upload({**item, "password": None}, name, data), None
        except ImportSkipped as stop:
            outcome, document_name, error = stop.outcome, None, stop.error
        self.imports.record_item(
            job_id,
            {
                "source": "gmail",
                "source_id": source_id,
                "content_md5": None,
                "name": name or "(unnamed)",
                "path": item.get("path"),
                "outcome": outcome,
                "document_name": document_name,
                "error": error,
                "position": item.get("position"),
            },
        )
        return outcome

    def opened(self, download: GmailDownload, item: dict[str, Any], job_id: str) -> bytes:
        """The attachment without its password, trying the cheapest source of one first."""
        decoder = self.visible.decoder
        try:
            if decoder.detect_format(download.data) != "PDF":
                return download.data
            return decoder.unlock(download.data, saved=False)
        except ValueError as error:
            if "password" not in str(error).lower():
                raise ImportSkipped("failed", str(error)[:500]) from error
        secrets = self._secrets.get(job_id) or {}
        given = [password for password in (item.get("password"), secrets.get("password")) if password]
        for password in given:
            try:
                return decoder.unlock(download.data, password, saved=False)
            except ValueError:
                continue
        try:
            # The person's saved passwords, those of the job's document type first.
            return decoder.unlock(download.data, None, item.get("doc_type"))
        except ValueError:
            pass
        for password in itertools.chain(list(secrets.get("worked", [])), self.guesses(download, secrets)):
            try:
                unlocked = decoder.unlock(download.data, password, saved=False)
            except ValueError:
                continue
            if "worked" in secrets and password not in secrets["worked"]:
                secrets["worked"].insert(0, password)
            return unlocked
        raise ImportSkipped(
            "needs_password",
            "This PDF is locked, and nothing tried opened it. Give its password, or import again with "
            "the details its mail's password rule needs, such as your name and date of birth.",
        )

    def guesses(self, download: GmailDownload, secrets: dict[str, Any]) -> Iterable[str]:
        """What the model works out, as printed and in each case; asked only if reached."""
        if self.password_finder is None:
            return
        for candidate in self.password_finder.candidates(download.attachment.subject, download.text, secrets.get("details")):
            yield from dict.fromkeys((candidate, candidate.upper(), candidate.lower()))

    @staticmethod
    def drive_file(item: dict[str, Any], drive: DriveClient) -> DriveFile:
        return DriveFile(**item["drive_file"]) if item.get("drive_file") else drive.file(item["drive_file_id"])

    def fetch_ahead(self, item: dict[str, Any], drive: DriveClient | None) -> tuple[bytes, str] | None:
        """Download an upcoming item and start parsing it; None when it will not be imported."""
        file = None
        if item.get("drive_file") or item.get("drive_file_id"):
            if drive is None:
                return None
            file = self.drive_file(item, drive)
            if not file.importable or (
                not item.get("password") and self.imports.already_imported("drive", file.file_id, file.version)
            ):
                return None
        name = item.get("name") or (file.upload_name if file else item.get("drive_file_id") or "")
        data, name = self.download(item, file, drive, name)
        self.visible.indexer.pipeline.prefetch(data)
        return data, name

    def _fetched(self, job_id: str, position: int | None) -> tuple[bytes, str] | None:
        """Wait for this item's download ahead, if one was started; None if it failed or was skipped."""
        pending = self._ahead.pop((job_id, position), None)
        try:
            return pending.result() if pending else None
        except Exception:  # noqa: BLE001 - downloaded again in the foreground, which reports the error
            return None

    def download(self, item: dict[str, Any], file: DriveFile | None, drive, name: str) -> tuple[bytes, str]:
        try:
            if file is not None:
                return drive.download(file), name
            source = self.sources.resolve(item.get("content_base64"), item.get("document_url"), item.get("file"))
            return source.data, name or source.suggested_name or ""
        except Exception as error:  # noqa: BLE001 - a missing or private file is reported, not raised
            raise ImportSkipped("failed", f"Download failed: {error}"[:500]) from error

    def upload(self, item: dict[str, Any], name: str, data: bytes) -> tuple[str, str | None]:
        try:
            result = self.visible.upload(name or None, data, item.get("password"), item.get("doc_type"))
        except ValueError as error:
            message = str(error)[:500]
            raise ImportSkipped("needs_password" if "password" in message.lower() else "failed", message) from error
        except Exception as error:  # noqa: BLE001 - e.g. the model being unavailable
            raise ImportSkipped("failed", str(error)[:500]) from error
        return ("duplicate" if result.get("status") == "duplicate" else "imported"), result.get("name")

    @staticmethod
    def source_of(item: dict[str, Any]) -> str:
        if item.get("document_url"):
            return "url"
        return "file" if item.get("file") else "base64"


class ImportSkipped(Exception):
    """Ends one file's import early with an outcome other than imported."""

    def __init__(self, outcome: str, error: str | None = None) -> None:
        super().__init__(error or outcome)
        self.outcome = outcome
        self.error = error


class ImportJobs:
    """Run import jobs one at a time on a background thread, resuming any a restart cut off.

    ``request`` is what a job was asked to do: ``{"folder_id", "recursive",
    "doc_type", "max_items"}`` for a Drive folder, ``{"gmail_query", "doc_type",
    "max_items"}`` for a Gmail search, or ``{"items": [...]}``.
    """

    def __init__(self, imports: ImportRepository, files: FileImporter, run_inline: bool = False) -> None:
        self.imports = imports
        self.files = files
        self.run_inline = run_inline
        # Set by ImportService: the connected Drive client, or None.
        self.drive_provider: Callable[[], DriveClient | None] = lambda: None
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        self._lock = threading.Lock()

    def submit(
        self, kind: str, source: str, request: dict[str, Any], password: str | None = None, details: str | None = None
    ) -> Row:
        job_id = str(self.imports.create_job(kind, source, request)["job_id"])
        self.files.remember(job_id, password, details)
        self._enqueue(job_id)
        return self.imports.job(job_id)

    def resume_unfinished(self) -> list[str]:
        """Queue every job a restart interrupted, oldest first; return their IDs."""
        job_ids = [str(job_id) for job_id in self.imports.unfinished_jobs()]
        for job_id in job_ids:
            self._enqueue(job_id)
        return job_ids

    def _enqueue(self, job_id: str) -> None:
        if self.run_inline:
            self._run(job_id)
            return
        self._queue.put((tenancy.current(), job_id))
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._loop, name="lexia-imports", daemon=True)
                self._worker.start()

    def _loop(self) -> None:
        while True:
            user_id, job_id = self._queue.get()
            try:
                with tenancy.acting_as(user_id):
                    try:
                        self._run(job_id)
                    except Exception:  # noqa: BLE001 - one broken job never stops the worker
                        logger.exception("Import job %s failed", job_id)
                        self.imports.update_job(
                            job_id, status="failed", error="Unexpected error; see the logs.", finished=True
                        )
            except tenancy.NoUserError:
                logger.info("Dropped an import job of someone deleted.")
            finally:
                self._queue.task_done()

    def _run(self, job_id: str) -> None:
        try:
            self._work(job_id)
        finally:
            self.files.forget(job_id)

    def _list(self, job_id: str, request: dict[str, Any], drive: DriveClient | None) -> dict[str, Any] | None:
        """List a new job's files, which then replace its request; None when listing failed."""
        self.imports.update_job(job_id, status="listing", started=True)
        try:
            listed = {"items": self.plan_gmail(request) if "gmail_query" in request else self.plan(request, drive)}
        except Exception as error:  # noqa: BLE001 - recorded on the job
            # Kept so a retry can list the folder again.
            self.imports.update_job(
                job_id, status="failed", error=str(error)[:1000], request={"rerun": request}, finished=True
            )
            return None
        # The listed files replace the request, so a resume never lists the folder again.
        self.imports.update_job(job_id, request=listed)
        return listed

    def _run_item(self, job_id: str, items: list[dict[str, Any]], position: int, drive: DriveClient | None) -> None:
        item = items[position]
        self.imports.update_job(job_id, current_item=self.item_name(item))
        upcoming = {**items[position + 1], "position": position + 1} if position + 1 < len(items) else None
        try:
            self.files.run({**item, "position": position}, job_id, drive, upcoming)
        except Exception as error:  # noqa: BLE001 - one bad file never stops the job
            logger.exception("Import item failed")
            self.imports.record_item(job_id, {"source": "unknown", "name": str(item.get("name") or "?"),
                                              "outcome": "failed", "error": str(error)[:500], "position": position})

    def _work(self, job_id: str) -> None:
        """Start a job, or continue it past the files it already recorded."""
        request, drive = self.imports.job_request(job_id) or {}, self.drive_provider()
        if "items" not in request:
            request = self._list(job_id, request, drive)
            if request is None:
                return
        items = request["items"]
        self.imports.update_job(job_id, status="running", total=len(items), started=True)
        for position, item in enumerate(items):
            if not self.imports.item_recorded(job_id, position):
                self._run_item(job_id, items, position, drive)
        # The request may hold Base64 uploads, so only the failed files' items are
        # kept, for a retry.
        failed = [
            items[row["position"]]
            for row in self.imports.items(job_id)
            if row["outcome"] == "failed" and row.get("position") is not None and row["position"] < len(items)
        ]
        self.imports.update_job(
            job_id, status="done", current_item=None, request={"retry": failed} if failed else None, finished=True
        )

    @staticmethod
    def item_name(item: dict[str, Any]) -> str:
        """What to call an item while it is being imported."""
        drive_file = item.get("drive_file") or {}
        file = item.get("file") or {}
        return str(
            item.get("name")
            or f"{drive_file.get('path') or ''}{drive_file.get('name') or ''}"
            or file.get("file_name")
            or file.get("name")
            or item.get("document_url")
            or item.get("drive_file_id")
            or item.get("gmail_attachment")
            or "upload"
        )[:300]

    @staticmethod
    def plan(request: dict[str, Any], drive: DriveClient | None) -> list[dict[str, Any]]:
        """List a Drive folder's files as import items."""
        if drive is None:
            raise ValueError("Google Drive is not connected.")
        files = drive.walk(request["folder_id"], request.get("recursive", True))
        limit = request.get("max_items")
        if limit and len(files) > limit:
            raise ValueError(f"One import may hold at most {limit} files; this one has {len(files)}.")
        return [{"drive_file": asdict(file), "doc_type": request.get("doc_type")} for file in files]

    def plan_gmail(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        """List a Gmail search's attachments as import items."""
        gmail = self.files.gmail_provider()
        if gmail is None:
            raise ValueError("Gmail is not connected.")
        limit = request.get("max_items") or AppConfig.max_import_items
        found = list(itertools.islice(gmail.search(request["gmail_query"]), limit + 1))
        if len(found) > limit:
            raise ValueError(f"One import may hold at most {limit} files; this search finds more. Narrow it, for example with after:2024/01/01.")
        return [
            {
                "gmail_attachment": attachment.source_id,
                "name": attachment.upload_name,
                "path": f"{attachment.subject[:80]} / " if attachment.subject else None,
                "doc_type": request.get("doc_type"),
            }
            for attachment in found
        ]


class ImportService:
    """Connect Google Drive and Gmail and queue bulk imports; the transport adapters call this."""

    def __init__(
        self,
        imports: ImportRepository,
        oauth: DriveOAuth,
        jobs: ImportJobs,
        encryption_key: str,
        max_items: int,
        drive_factory: Callable[[str], DriveClient] | None = None,
        gmail_oauth: GmailOAuth | None = None,
        gmail_factory: Callable[[str], GmailClient] | None = None,
    ) -> None:
        self.imports = imports
        self.oauth = oauth
        self.jobs = jobs
        self.cipher = Fernet(encryption_key.encode()) if encryption_key else None
        self.max_items = max_items
        self.drive_factory = drive_factory or (
            lambda token: DriveClient.from_refresh_token(token, oauth.client_id, oauth.client_secret)
        )
        jobs.drive_provider = self.connected_drive
        self.gmail_oauth = gmail_oauth
        self.gmail_factory = gmail_factory or (
            lambda token: GmailClient.from_refresh_token(token, gmail_oauth.client_id, gmail_oauth.client_secret)
        )
        jobs.files.gmail_provider = self.connected_gmail

    # Connection

    def drive_status(self) -> dict[str, Any]:
        connection = self.imports.drive_connection()
        check = self.sign_in_check(lambda: self.drive().account_email(), DriveSignInExpired, "Google Drive") \
            if connection else "ok"
        return {
            "configured": self.oauth.configured and self.cipher is not None,
            "connected": connection is not None,
            "email": connection["email"] if connection else None,
            "connected_at": connection["connected_at"] if connection else None,
            "sign_in_expired": check == "expired",
            # Google could not be asked (an outage, no network): the sign-in may be fine, but nothing imports now.
            "unreachable": check == "unreachable",
        }

    @staticmethod
    def sign_in_check(ask: Any, expired: type[Exception], name: str) -> str:
        """Ask Google whether a saved sign-in still works: "ok", "expired", or "unreachable" (other trouble,
        which must not look like a lost sign-in)."""
        try:
            ask()
        except expired:
            return "expired"
        except Exception as error:  # noqa: BLE001 - reported as unreachable
            logger.warning("Could not check the %s sign-in: %s", name, type(error).__name__)
            return "unreachable"
        return "ok"

    def sign_in_expired(self) -> bool:
        """Ask Google whether the saved sign-in still works; other trouble is not an expiry."""
        return self.sign_in_check(lambda: self.drive().account_email(), DriveSignInExpired, "Google Drive") == "expired"

    def authorization_url(self) -> str:
        if self.cipher is None:
            raise ValueError("Set LUNALEXIA_TOKEN_ENCRYPTION_KEY before connecting Google Drive.")
        return self.oauth.authorization_url()

    def connect(self, callback_url: str, state: str) -> str:
        email, refresh_token = self.oauth.exchange(callback_url, state)
        self.imports.save_drive_connection(email, self.cipher.encrypt(refresh_token.encode()).decode())
        return email

    def disconnect(self) -> dict[str, Any]:
        self.imports.delete_drive_connection()
        return {"status": "disconnected"}

    def drive(self) -> DriveClient:
        connection = self.imports.drive_connection()
        if connection is None or self.cipher is None:
            raise ValueError("Google Drive is not connected; connect it from Lexia's upload dialog first.")
        try:
            token = self.cipher.decrypt(connection["encrypted_refresh_token"].encode()).decode()
        except InvalidToken as error:
            raise DriveSignInExpired("The saved Google Drive sign-in cannot be read. Reconnect Google Drive from Lexia's upload dialog to continue; your documents are safe.") from error
        return self.drive_factory(token)

    def connected_drive(self) -> DriveClient | None:
        """The Drive client for a job about to run, or None when Drive is disconnected."""
        try:
            return self.drive()
        except ValueError:
            return None

    def drive_folders(self, parent_id: str | None = None) -> list[dict]:
        return self.drive().folders(parent_id)

    # Gmail

    def gmail_status(self) -> dict[str, Any]:
        connection = self.imports.gmail_connection()
        check = self.sign_in_check(lambda: self.gmail().account_email(), GmailSignInExpired, "Gmail") \
            if connection else "ok"
        return {
            "configured": bool(self.gmail_oauth and self.gmail_oauth.configured and self.cipher is not None),
            "connected": connection is not None,
            "email": connection["email"] if connection else None,
            "connected_at": connection["connected_at"] if connection else None,
            "sign_in_expired": check == "expired",
            "unreachable": check == "unreachable",
        }

    def gmail_sign_in_expired(self) -> bool:
        """Ask Google whether the saved sign-in still works; other trouble is not an expiry."""
        return self.sign_in_check(lambda: self.gmail().account_email(), GmailSignInExpired, "Gmail") == "expired"

    def gmail_authorization_url(self) -> str:
        if self.gmail_oauth is None or self.cipher is None:
            raise ValueError("Gmail is not configured; set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.")
        return self.gmail_oauth.authorization_url()

    def gmail_connect(self, callback_url: str, state: str) -> str:
        email, refresh_token = self.gmail_oauth.exchange(callback_url, state)
        self.imports.save_gmail_connection(email, self.cipher.encrypt(refresh_token.encode()).decode())
        return email

    def gmail_disconnect(self) -> dict[str, Any]:
        self.imports.delete_gmail_connection()
        return {"status": "disconnected"}

    def gmail(self) -> GmailClient:
        connection = self.imports.gmail_connection()
        if connection is None or self.cipher is None:
            raise ValueError("Gmail is not connected; connect it from Lexia's upload dialog first.")
        try:
            token = self.cipher.decrypt(connection["encrypted_refresh_token"].encode()).decode()
        except InvalidToken as error:
            raise GmailSignInExpired("The saved Gmail sign-in cannot be read. Reconnect Gmail from Lexia's upload dialog to continue; your documents are safe.") from error
        return self.gmail_factory(token)

    def connected_gmail(self) -> GmailClient | None:
        """The Gmail client for a job about to run, or None when Gmail is disconnected."""
        try:
            return self.gmail()
        except ValueError:
            return None

    @staticmethod
    def _gmail_query(query: str) -> str:
        query = (query or "").strip()
        if not query:
            raise ValueError("Say which mails to look for, for example: from:icicibank.com credit card statement")
        return query

    def preview_gmail(self, query: str) -> dict[str, Any]:
        """The first attachments a search finds, to check it before importing them."""
        found = list(itertools.islice(self.gmail().search(self._gmail_query(query)), AppConfig.GMAIL_PREVIEW_ITEMS + 1))
        return {
            "query": query.strip(),
            "attachments": [
                {**attachment.summary(), "imported": bool(self.imports.already_imported("gmail", attachment.source_id, None))}
                for attachment in found[: AppConfig.GMAIL_PREVIEW_ITEMS]
            ],
            "more": len(found) > AppConfig.GMAIL_PREVIEW_ITEMS,
        }

    def import_gmail(
        self, query: str, doc_type: str | None = None, password: str | None = None, password_details: str | None = None
    ) -> Row:
        """Queue every attachment of the mails matching a Gmail search."""
        query = self._gmail_query(query)
        if doc_type:
            document_type(doc_type)
        self.gmail()
        request = {"gmail_query": query, "doc_type": doc_type, "max_items": self.max_items}
        return self.jobs.submit("gmail_search", f"Gmail: {query}"[:300], request, password or None, password_details or None)

    # Jobs

    def _check_count(self, count: int) -> None:
        if count > self.max_items:
            raise ValueError(f"One import may hold at most {self.max_items} files; this one has {count}.")

    def import_drive_folder(self, folder: str, recursive: bool = True, doc_type: str | None = None) -> Row:
        """Queue every file under a Drive folder (link, ID, or exact name)."""
        if doc_type:
            document_type(doc_type)
        target = self.drive().resolve_folder(folder)
        request = {"folder_id": target["folder_id"], "recursive": recursive, "doc_type": doc_type,
                   "max_items": self.max_items}
        return self.jobs.submit("drive_folder", f"{target['name']} ({target['folder_id']})", request)

    def upload_batch(self, items: list[dict[str, Any]]) -> Row:
        """Queue many uploads from attachments, URLs, Base64, or Drive file IDs."""
        if not items:
            raise ValueError("Provide at least one document to upload.")
        self._check_count(len(items))
        for index, item in enumerate(items, start=1):
            given = [key for key in SOURCES if item.get(key)]
            if len(given) != 1:
                raise ValueError(f"Item {index} must have exactly one of {', '.join(SOURCES)}.")
            if item.get("doc_type"):
                document_type(item["doc_type"])
        if any(item.get("drive_file_id") for item in items):
            self.drive()
        if any(item.get("gmail_attachment") for item in items):
            self.gmail()
        return self.jobs.submit("batch_upload", f"{len(items)} upload(s)", {"items": items})

    def job(self, job_id: str, include_items: bool = True) -> Row:
        job = self.imports.job(job_id)
        if job is None:
            raise FileNotFoundError(f"No import job has ID {job_id}.")
        job["retryable"] = self._retry_request(job) is not None
        if include_items:
            job["items"] = self.imports.items(job_id)
        return job

    def jobs_list(self, limit: int = 20) -> list[Row]:
        jobs = self.imports.jobs(max(1, min(limit, 100)))
        for job in jobs:
            job["retryable"] = self._retry_request(job) is not None
        return jobs

    def _retry_request(self, job: Row) -> dict[str, Any] | None:
        """What retrying a finished job queues: its failed files, or a folder whose listing failed.

        Jobs from before failed items were kept fall back to their recorded
        Drive files and URLs. A job that was already retried has nothing left.
        """
        if job["status"] not in ("done", "failed"):
            return None
        request = self.imports.job_request(str(job["job_id"])) or {}
        if "retried" in request:
            return None
        if "rerun" in request:
            return request["rerun"]
        if job["status"] == "failed" and "items" in request:
            return request  # an unexpected error stopped it; files already imported come back as duplicates
        items = request.get("retry") or [
            {"drive_file_id": row["source_id"]} if row["source"] == "drive"
            else {"gmail_attachment": row["source_id"]} if row["source"] == "gmail"
            else {"document_url": row["source_id"]}
            for row in self.imports.items(str(job["job_id"]))
            if row["outcome"] == "failed" and row["source"] in ("drive", "gmail", "url") and row.get("source_id")
        ]
        return {"items": items} if items else None

    def retry(self, job_id: str) -> Row:
        """Queue a finished job's failed files (or its whole folder, if listing it failed) as a new job."""
        job = self.job(job_id, include_items=False)
        request = self._retry_request(job)
        if request is None:
            if job["status"] not in ("done", "failed"):
                raise ValueError("This import is still running; retry it once it has finished.")
            raise ValueError("This import has no failed files to retry, or was already retried.")
        if any(item.get("drive_file_id") or item.get("drive_file") for item in request.get("items", [])):
            self.drive()
        if any(item.get("gmail_attachment") for item in request.get("items", [])) or "gmail_query" in request:
            self.gmail()
        source = f"Retry of {job['source'].removeprefix('Retry of ')}"
        retry = self.jobs.submit(job["kind"], source, request)
        self.imports.update_job(job_id, request={"retried": str(retry["job_id"])})
        return retry
