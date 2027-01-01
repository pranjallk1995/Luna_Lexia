"""Validated runtime configuration for the Luna Lexia backend."""

import base64
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar
from urllib.parse import urlparse

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF



def companion_token() -> str:
    """LUNALEXIA_COMPANION_TOKEN, when it is long enough to be a secret; otherwise blank (the route is off)."""
    token = os.getenv("LUNALEXIA_COMPANION_TOKEN", "").strip()
    if token and len(token) < 32:
        raise RuntimeError("LUNALEXIA_COMPANION_TOKEN must contain at least 32 characters.")
    return token

def refuse(problem: bool, message: str) -> None:
    """Stop at start-up with ``message`` when a setting has ``problem``."""
    if problem:
        raise RuntimeError(message)


@dataclass(frozen=True)
class AppConfig:
    """Immutable backend settings loaded from environment variables."""

    LOCAL_HOSTS: ClassVar[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})
    DOCLING_DEVICES: ClassVar[frozenset[str]] = frozenset({"auto", "cuda", "cpu"})
    GOOGLE_AUTH_URI: ClassVar[str] = "https://accounts.google.com/o/oauth2/auth"
    GOOGLE_TOKEN_URI: ClassVar[str] = "https://oauth2.googleapis.com/token"
    DRIVE_STATE_MAX_AGE_SECONDS: ClassVar[int] = 900
    # The most of a mail's text the model reads for a password hint, and of what it may try.
    PASSWORD_EMAIL_CHARS: ClassVar[int] = 6_000
    PASSWORD_DETAILS_CHARS: ClassVar[int] = 500
    PASSWORD_CANDIDATES: ClassVar[int] = 6
    # Attachments a Gmail preview lists before saying there are more.
    GMAIL_PREVIEW_ITEMS: ClassVar[int] = 20
    ASSET_DIR: ClassVar[Path] = Path(__file__).resolve().parent.parent / "assets"
    DOCLING_ARTIFACTS_PATH: ClassVar[Path] = Path("/root/.cache/docling/models")
    # Docling reads on the GPU only while this much is free (a scanned page peaks near
    # 1.1 GB above its loaded models), so Sentia's Ollama and Vibia's CLAP keep theirs.
    DOCLING_GPU_MIN_FREE_MB: ClassVar[int] = 2048
    # Docling runs in its own process, which exits after this many idle seconds so the
    # GPU is fully free for Luna Sentia's resident chat model (see gpu_worker.py).
    GPU_MODEL_IDLE_SECONDS: ClassVar[float] = float(os.getenv("GPU_MODEL_IDLE_SECONDS", "120") or 120)
    OFFICE_BINARY: ClassVar[str] = "soffice"
    OFFICE_TIMEOUT_SECONDS: ClassVar[int] = 120
    REMOTE_FETCH_TIMEOUT_SECONDS: ClassVar[float] = 30.0
    OLLAMA_TIMEOUT_SECONDS: ClassVar[float] = 600.0
    OLLAMA_CONNECT_TIMEOUT_SECONDS: ClassVar[float] = 10.0
    OLLAMA_MAX_REPLY_TOKENS: ClassVar[int] = 8192
    EMBEDDING_TIMEOUT_SECONDS: ClassVar[float] = 120.0
    EMBEDDING_BATCH: ClassVar[int] = 16
    # Largest page image edge sent to the model, and how much text classification reads.
    MODEL_IMAGE_EDGE: ClassVar[int] = 1600
    CLASSIFY_TEXT_CHARS: ClassVar[int] = 6000
    # Documents parsed ahead or kept with their rendered page images, for overlapping
    # Docling with the model calls of the document before.
    PREPARED_DOCUMENTS: ClassVar[int] = 4
    # Photos and scans typed out as documents (services/photos.py): a scanned PDF of more pages is stored as it is.
    PHOTO_MAX_PAGES: ClassVar[int] = 10
    PHOTO_IMAGE_EDGE: ClassVar[int] = 2048
    PHOTO_MAX_CHARS: ClassVar[int] = 20_000
    # How long, and how many, photos wait in memory for the assistant that uploaded them to transcribe them.
    PHOTO_WAIT_SECONDS: ClassVar[int] = 60 * 60
    PHOTO_MAX_WAITING: ClassVar[int] = 8
    # Statement table rows read per model reply; longer tables are read in batches.
    EXTRACTION_ROWS_PER_CALL: ClassVar[int] = 25
    # Below this classification confidence a document is flagged for review.
    LOW_CONFIDENCE: ClassVar[float] = 0.6
    SEMANTIC_POLL_SECONDS: ClassVar[int] = 10
    SEMANTIC_BATCH_DOCUMENTS: ClassVar[int] = 8
    SEMANTIC_SNIPPET_CHARS: ClassVar[int] = 1500
    BATCH_MAX_DOCUMENTS: ClassVar[int] = 100
    # Leftover archives without a ticket are only removed once clearly abandoned, so a
    # concurrent purge never deletes an archive whose ticket is being written.
    DOWNLOAD_LEFTOVER_GRACE_SECONDS: ClassVar[int] = 60 * 60

    document_dir: Path
    ollama_url: str
    document_model: str
    public_base_url: str = ""
    # Luna Sentia's Neo4j graph, which holds every person's documents, their extracted details, and passages;
    # Lexia signs in as its own user there (Sentia's graph-init creates it).
    graph_url: str = "bolt://luna-sentia-graph:7687"
    graph_user: str = "lunalexia"
    graph_password: str = "lunalexia-dev"
    api_token: str = ""
    # Lets Luna Socia add documents (POST /api/companion/documents) and nothing else: LUNALEXIA_COMPANION_TOKEN,
    # the same value in Luna_Socia/.env. Blank turns the route off.
    companion_token: str = ""
    host: str = "0.0.0.0"
    port: int = 8000
    allowed_formats: dict[str, str] = field(
        default_factory=lambda: {
            ".jpeg": "JPEG",
            ".jpg": "JPEG",
            ".pdf": "PDF",
            ".png": "PNG",
            ".webp": "WEBP",
        }
    )
    max_document_bytes: int = 50 * 1024 * 1024
    max_fetch_documents: int = 20
    max_upload_redirects: int = 3
    # ZIPs are served as download links, so they are not bound by MCP message size.
    max_archive_documents: int = 200
    max_archive_bytes: int = 2 * 1024 * 1024 * 1024
    download_ttl_seconds: int = 24 * 60 * 60
    max_download_store_bytes: int = 10 * 1024 * 1024 * 1024
    upload_ttl_seconds: int = 15 * 60
    # A persistent volume, so download links keep working across restarts.
    download_dir: Path = Path("/data/downloads")
    display_max_edge: int = 1280
    # Page images sent to the model when even OCR finds no usable text.
    max_vision_pages: int = 3
    # Whether those page images also go beside the parsed text, to show the layout.
    page_images_with_text: bool = True
    # Text sent to the model; stored text (for search and reading) may be longer.
    max_prompt_chars: int = 24_000
    # Ollama context window per request; must hold the prompt, schema, and reply. Visia
    # and Fiora request the same, so the apps share one loaded copy of the model.
    context_tokens: int = 16_384
    # Semantic search: the Sentia embedding model, its vector size, and passage sizes.
    embedding_model: str = "qwen3-embedding:0.6b"
    embedding_dimensions: int = 1024
    chunk_chars: int = 1200
    chunk_overlap_chars: int = 200
    # Where Docling runs its layout, table, and OCR models: auto uses a GPU when present.
    docling_device: str = "auto"
    # Google Drive import: a Google OAuth client and a key, derived from the API token,
    # that encrypts the stored refresh token.
    google_client_id: str = ""
    google_client_secret: str = ""
    drive_redirect_uri: str = ""
    # Gmail import uses the same Google client and key, with its own sign-in.
    gmail_redirect_uri: str = ""
    token_encryption_key: str = ""
    # Files one Drive folder import or bulk upload may queue.
    max_import_items: int = 500
    max_stored_text_chars: int = 200_000
    max_read_chars: int = 40_000
    max_tags: int = 32
    search_limit_max: int = 100
    search_stop_words: frozenset[str] = frozenset(
        {
            "about",
            "all",
            "are",
            "count",
            "do",
            "doc",
            "docs",
            "document",
            "documents",
            "file",
            "files",
            "find",
            "for",
            "how",
            "many",
            "me",
            "my",
            "of",
            "show",
            "that",
            "the",
            "there",
            "what",
            "with",
        }
    )
    # Public HTTPS origin of this MCP server, used for its icon URLs ("" = embedded icons only).
    mcp_public_url: str = ""

    @staticmethod
    def derive_encryption_key(api_token: str) -> str:
        """A Fernet key derived from the API token; rotating the token means reconnecting Drive."""
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"lexia-drive-refresh-token").derive(
            api_token.encode()
        )
        return base64.urlsafe_b64encode(key).decode()

    @classmethod
    def from_env(cls) -> "AppConfig":
        """Build and validate backend configuration from the environment."""
        graph_url = os.getenv("GRAPH_URL", "bolt://luna-sentia-graph:7687").strip()
        refuse(urlparse(graph_url).scheme not in {"bolt", "neo4j"}, "GRAPH_URL must be a bolt:// or neo4j:// URL.")
        ollama_url = os.getenv("OLLAMA_URL", "http://luna-sentia-ollama:11434").rstrip("/")
        parsed = urlparse(ollama_url)
        refuse(parsed.scheme not in {"http", "https"} or not parsed.netloc, "OLLAMA_URL must be a valid HTTP(S) URL.")
        document_model = os.getenv("DOCUMENT_MODEL", "huihui_ai/qwen3-vl-abliterated:8b-instruct").strip()
        refuse(not document_model, "DOCUMENT_MODEL cannot be blank.")
        public_base_url = os.getenv("LUNALEXIA_PUBLIC_BASE_URL", "").strip().rstrip("/")
        if public_base_url:
            public_url = urlparse(public_base_url)
            refuse(
                public_url.scheme != "https" or not public_url.netloc,
                "LUNALEXIA_PUBLIC_BASE_URL must be a valid HTTPS URL.",
            )
        api_token = os.getenv("LUNALEXIA_API_TOKEN", "").strip()
        refuse(len(api_token) < 32, "LUNALEXIA_API_TOKEN must contain at least 32 characters.")
        docling_device = os.getenv("DOCLING_DEVICE", "auto").strip().lower()
        refuse(
            docling_device not in cls.DOCLING_DEVICES,
            f"DOCLING_DEVICE must be one of: {', '.join(sorted(cls.DOCLING_DEVICES))}.",
        )
        page_images_with_text = os.getenv("PAGE_IMAGES_WITH_TEXT", "true").strip().lower()
        refuse(page_images_with_text not in {"true", "false"}, "PAGE_IMAGES_WITH_TEXT must be true or false.")
        mcp_public_url = os.getenv("MCP_PUBLIC_URL", "").strip().rstrip("/")
        if mcp_public_url:
            parsed_public_url = urlparse(mcp_public_url)
            local_http = (
                parsed_public_url.scheme == "http"
                and parsed_public_url.hostname in cls.LOCAL_HOSTS
            )
            refuse(
                not (parsed_public_url.scheme == "https" or local_http) or not parsed_public_url.netloc,
                "MCP_PUBLIC_URL must be an HTTPS URL, or HTTP on localhost.",
            )
        return cls(
            google_client_id=os.getenv("GOOGLE_CLIENT_ID", "").strip(),
            google_client_secret=os.getenv("GOOGLE_CLIENT_SECRET", "").strip(),
            drive_redirect_uri=f"{mcp_public_url or 'http://localhost:18001'}/api/drive/callback",
            gmail_redirect_uri=f"{mcp_public_url or 'http://localhost:18001'}/api/gmail/callback",
            token_encryption_key=cls.derive_encryption_key(api_token),
            mcp_public_url=mcp_public_url,
            document_dir=Path(os.getenv("DOCUMENT_DIR", "/data/documents")),
            graph_url=graph_url,
            graph_user=os.getenv("GRAPH_USER", "lunalexia").strip() or "lunalexia",
            graph_password=os.getenv("GRAPH_PASSWORD", "lunalexia-dev"),
            ollama_url=ollama_url,
            document_model=document_model,
            page_images_with_text=page_images_with_text == "true",
            embedding_model=os.getenv("EMBEDDING_MODEL", "qwen3-embedding:0.6b").strip(),
            embedding_dimensions=int(os.getenv("EMBEDDING_DIMENSIONS", "1024")),
            public_base_url=public_base_url,
            api_token=api_token,
            companion_token=companion_token(),
            docling_device=docling_device,
        )
