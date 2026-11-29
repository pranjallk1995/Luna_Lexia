"""PostgreSQL persistence for Luna Lexia, one repository per aggregate."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app.core.models import DocumentRecord
from app.core.schemas import KeyFacts
from app.data.database import Database

Row = dict[str, Any]

PUBLIC_DOCUMENT_PATH = "/api/public/documents/"


def public_url_sql(base_url_parameter: str) -> str:
    """Build a stable public URL from the base and immutable document ID (null without a base)."""
    return f"NULLIF({base_url_parameter}, '') || '{PUBLIC_DOCUMENT_PATH}' || document_id::text"


class Repository:
    """Shared query helpers that serialize rows into JSON-friendly dicts."""

    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def serialize(row: Row | None) -> Row | None:
        if row is None:
            return None
        return {
            key: (
                value.isoformat()
                if hasattr(value, "isoformat")
                else str(value) if isinstance(value, UUID) else value
            )
            for key, value in row.items()
        }

    def fetch_one(self, sql: str, params: Any = ()) -> Row | None:
        with self.database.connect() as connection:
            return self.serialize(connection.execute(sql, params).fetchone())

    def fetch_all(self, sql: str, params: Any = ()) -> list[Row]:
        with self.database.connect() as connection:
            return [self.serialize(row) for row in connection.execute(sql, params).fetchall()]


class DocumentRepository(Repository):
    """Document metadata, extracted details, visibility, favorites, and search.

    ``page_texts`` (the parsed Markdown of every page) is large, so listings
    leave it out; ``pages`` returns it for one document.
    """

    COLUMNS = (
        "name, document_id, doc_type, title, summary, tags, financial_year, document_date, "
        "issuer, primary_amount, confidence, extracted, extraction_error, review_flags, "
        "file_format, page_count, parser, size_bytes, content_sha256, analysis_model, schema_version, "
        "created_at, updated_at, hidden, favorite, public_url"
    )
    # Unranked documents (new uploads, or every document when no similarity order is
    # saved) come first, newest first; then the saved similarity order.
    LIBRARY_ORDER = "showcase_rank NULLS FIRST, updated_at DESC, name"

    @staticmethod
    def _filters(doc_types: list[str] | None, financial_year: str | None) -> tuple[list[str], list[Any]]:
        clauses, params = [], []
        if doc_types:
            clauses.append("doc_type = ANY(%s)")
            params.append(doc_types)
        if financial_year:
            clauses.append("financial_year = %s")
            params.append(financial_year)
        return clauses, params

    def upsert(self, record: DocumentRecord, public_base_url: str) -> Row:
        """Insert or replace metadata and assign its stable public URL."""
        values = {**asdict(record), "extracted": Jsonb(record.extracted)}
        columns = list(values)
        # A re-read document stays on its side, visible or hidden.
        updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in columns if column not in ("name", "hidden"))
        with self.database.connect() as connection:
            connection.execute(
                f"""INSERT INTO document_metadata ({', '.join(columns)})
                    VALUES ({', '.join(f'%({column})s' for column in columns)})
                    ON CONFLICT (name) DO UPDATE SET {updates}, updated_at = now()""",
                values,
            )
            row = connection.execute(
                f"""UPDATE document_metadata SET public_url = {public_url_sql('%s')}
                    WHERE name = %s RETURNING {self.COLUMNS}""",
                (public_base_url, record.name),
            ).fetchone()
        return self.serialize(row)

    def get(self, name: str, hidden: bool | None = False) -> Row | None:
        """Return one record, restricted to a collection unless ``hidden`` is None."""
        return self.fetch_one(
            f"""SELECT {self.COLUMNS} FROM document_metadata
                WHERE name = %s AND (%s::boolean IS NULL OR hidden = %s)""",
            (name, hidden, hidden),
        )

    def pages(self, name: str, hidden: bool = False) -> list[str] | None:
        """Return the parsed text of each page of one document in a collection."""
        row = self.fetch_one(
            "SELECT page_texts FROM document_metadata WHERE name = %s AND hidden = %s",
            (name, hidden),
        )
        return row["page_texts"] if row else None

    def list(
        self,
        hidden: bool | None = False,
        doc_types: list[str] | None = None,
        financial_year: str | None = None,
    ) -> list[Row]:
        """List visible, hidden, or all records in the saved order or newest first, optionally filtered."""
        clauses, params = self._filters(doc_types, financial_year)
        clauses.insert(0, "(%s::boolean IS NULL OR hidden = %s)")
        return self.fetch_all(
            f"""SELECT {self.COLUMNS} FROM document_metadata
                WHERE {' AND '.join(clauses)}
                ORDER BY {self.LIBRARY_ORDER}""",
            (hidden, hidden, *params),
        )

    def list_favorites(self) -> list[Row]:
        """List visible favorite documents in the saved order or newest first."""
        return self.fetch_all(
            f"""SELECT {self.COLUMNS} FROM document_metadata
                WHERE favorite = true AND hidden = false
                ORDER BY {self.LIBRARY_ORDER}"""
        )

    def is_hidden(self, name: str) -> bool:
        """Return whether the named document belongs to the Hidden Vault."""
        row = self.fetch_one("SELECT hidden FROM document_metadata WHERE name = %s", (name,))
        if row is None:
            raise FileNotFoundError(f"Document {name!r} was not found.")
        return bool(row["hidden"])

    def find_by_content(self, content_sha256: str, hidden: bool) -> Row | None:
        """Return the newest visible or hidden document with identical bytes, if any."""
        return self.fetch_one(
            f"""SELECT {self.COLUMNS} FROM document_metadata
                WHERE content_sha256 = %s AND hidden = %s
                ORDER BY updated_at DESC, name LIMIT 1""",
            (content_sha256, hidden),
        )

    def find_by_fingerprint(self, fingerprint: str, hidden: bool) -> Row | None:
        """Return the newest visible or hidden document whose text layer has this fingerprint, if any."""
        return self.fetch_one(
            f"""SELECT {self.COLUMNS} FROM document_metadata
                WHERE text_fingerprint = %s AND hidden = %s
                ORDER BY updated_at DESC, name LIMIT 1""",
            (fingerprint, hidden),
        )

    def find_visible_by_content(self, content_sha256: str) -> Row | None:
        """Return the newest visible document with identical bytes, if any."""
        return self.fetch_one(
            f"""SELECT {self.COLUMNS} FROM document_metadata
                WHERE content_sha256 = %s AND hidden = false
                ORDER BY updated_at DESC, name LIMIT 1""",
            (content_sha256,),
        )

    def user_of_document_id(self, document_id: str) -> str | None:
        """Who holds this document, for public links, which name no user."""
        return self.database.tenants.user_with(
            "SELECT 1 FROM document_metadata WHERE document_id::text = %s", (document_id,)
        )

    def name_for_document_id(self, document_id: str) -> str | None:
        """Resolve an immutable public identifier to its current filename."""
        row = self.fetch_one(
            "SELECT name FROM document_metadata WHERE document_id::text = %s", (document_id,)
        )
        return row["name"] if row else None

    def delete(self, name: str) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM document_metadata WHERE name = %s", (name,))

    def rename(self, name: str, new_name: str) -> Row:
        """Rename one visible record while preserving all other fields."""
        try:
            row = self.fetch_one(
                f"""UPDATE document_metadata SET name = %s, updated_at = now()
                    WHERE name = %s AND hidden = false
                    RETURNING {self.COLUMNS}""",
                (new_name, name),
            )
        except psycopg.errors.UniqueViolation as error:
            raise FileExistsError(f"Document {new_name!r} already exists.") from error
        if row is None:
            raise FileNotFoundError(f"Visible document {name!r} was not found.")
        return row

    def update_metadata(
        self,
        name: str,
        title: str,
        summary: str,
        tags: list[str],
        extracted: dict[str, Any],
        extraction_error: str | None,
        review_flags: list[str],
        facts: KeyFacts,
        hidden: bool = False,
    ) -> Row:
        """Update editable metadata and the key facts derived from extracted details."""
        row = self.fetch_one(
            f"""UPDATE document_metadata
                SET title = %s, summary = %s, tags = %s, extracted = %s,
                    extraction_error = %s, review_flags = %s, financial_year = %s,
                    document_date = %s, issuer = %s, primary_amount = %s, updated_at = now()
                WHERE name = %s AND hidden = %s
                RETURNING {self.COLUMNS}""",
            (
                title,
                summary,
                tags,
                Jsonb(extracted),
                extraction_error,
                review_flags,
                facts.financial_year,
                facts.document_date,
                facts.issuer,
                facts.amount,
                name,
                hidden,
            ),
        )
        if row is None:
            raise FileNotFoundError(f"Document {name!r} was not found.")
        return row

    def showcase_candidates(self, model: str) -> list[Row]:
        """Visible documents newest first, with ranks and the mean of their passage embeddings.

        The embedding is None while a document has no passages from ``model``.
        """
        rows = self.fetch_all(
            """SELECT d.name, d.showcase_rank,
                      (SELECT avg(c.embedding)::text FROM document_chunks c
                       WHERE c.document_id = d.document_id AND c.embedding_model = %s) AS embedding
               FROM document_metadata d WHERE d.hidden = false ORDER BY d.updated_at DESC, d.name""",
            (model,),
        )
        return [
            {
                **row,
                "embedding": [float(value) for value in row["embedding"].strip("[]").split(",")]
                if row["embedding"]
                else None,
            }
            for row in rows
        ]

    def save_showcase_order(self, names: list[str]) -> None:
        """Rank visible documents in the given order; any visible document not listed becomes unranked."""
        with self.database.connect() as connection:
            connection.execute("UPDATE document_metadata SET showcase_rank = NULL WHERE showcase_rank IS NOT NULL")
            connection.execute(
                """UPDATE document_metadata AS document SET showcase_rank = ordered.rank
                   FROM unnest(%s::text[]) WITH ORDINALITY AS ordered(name, rank)
                   WHERE document.name = ordered.name AND document.hidden = false""",
                (names,),
            )

    def insert_showcase_rank(self, name: str, rank: int) -> None:
        """Give a visible document ``rank`` in the saved order, moving later documents down one."""
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE document_metadata SET showcase_rank = showcase_rank + 1 WHERE showcase_rank >= %s", (rank,)
            )
            connection.execute(
                "UPDATE document_metadata SET showcase_rank = %s WHERE name = %s AND hidden = false", (rank, name)
            )

    def clear_showcase_order(self) -> int:
        """Return the library to newest first; the count of documents that were ranked."""
        rows = self.fetch_all(
            "UPDATE document_metadata SET showcase_rank = NULL WHERE showcase_rank IS NOT NULL RETURNING name"
        )
        return len(rows)

    def set_hidden(self, names: list[str], hidden: bool) -> list[str]:
        """Persist hidden state and return the names that actually changed."""
        if not names:
            return []
        rows = self.fetch_all(
            """UPDATE document_metadata SET hidden = %s, showcase_rank = NULL, updated_at = now()
               WHERE name = ANY(%s) AND hidden <> %s RETURNING name""",
            (hidden, names, hidden),
        )
        return [row["name"] for row in rows]

    def set_favorite(self, names: list[str], favorite: bool) -> list[str]:
        """Set favorite state for visible documents and return the changed names."""
        if not names:
            return []
        rows = self.fetch_all(
            """UPDATE document_metadata SET favorite = %s, updated_at = now()
               WHERE name = ANY(%s) AND hidden = false AND favorite <> %s
               RETURNING name""",
            (favorite, names, favorite),
        )
        return [row["name"] for row in rows]

    def search(
        self,
        normalized_query: str,
        tags: list[str],
        match_all_tags: bool,
        doc_types: list[str] | None,
        financial_year: str | None,
        limit: int,
        offset: int,
    ) -> tuple[int, list[Row]]:
        """Query persisted full-text, tag, type, and year indexes without opening files."""
        clauses = ["hidden = false"]
        filters: list[Any] = []
        if normalized_query:
            clauses.append("search_vector @@ websearch_to_tsquery('english', %s)")
            filters.append(normalized_query)
        if tags:
            clauses.append(f"tags {'@>' if match_all_tags else '&&'} %s")
            filters.append(tags)
        type_clauses, type_params = self._filters(doc_types, financial_year)
        clauses.extend(type_clauses)
        filters.extend(type_params)
        rank_sql = (
            "ts_rank_cd(search_vector, websearch_to_tsquery('english', %s))"
            if normalized_query
            else "0"
        )
        params = ([normalized_query] if normalized_query else []) + filters + [limit, offset]
        rows = self.fetch_all(
            f"""SELECT {self.COLUMNS}, count(*) OVER() AS total_count, {rank_sql} AS rank
                FROM document_metadata WHERE {' AND '.join(clauses)}
                ORDER BY rank DESC, updated_at DESC, name LIMIT %s OFFSET %s""",
            params,
        )
        count = rows[0]["total_count"] if rows else 0
        return count, [
            {key: value for key, value in row.items() if key not in {"total_count", "rank"}}
            for row in rows
        ]


class PublicURLRepository(Repository):
    """The mutable public origin and every document URL derived from it."""

    SELECT_BASE_URL = "SELECT public_base_url FROM vault_config WHERE singleton = true"

    def get(self) -> str:
        """Return the currently persisted public HTTPS origin."""
        row = self.fetch_one(self.SELECT_BASE_URL)
        return row["public_base_url"] if row else ""

    def seed(self, default_url: str) -> str:
        """Store ``default_url`` only when unset, then refresh stored document URLs."""
        with self.database.connect() as connection:
            if default_url:
                connection.execute(
                    """INSERT INTO vault_config (singleton, public_base_url)
                       VALUES (true, %s) ON CONFLICT (singleton) DO NOTHING""",
                    (default_url,),
                )
            row = connection.execute(self.SELECT_BASE_URL).fetchone()
            public_base_url = row["public_base_url"] if row else ""
            if public_base_url:
                self._regenerate(connection, public_base_url)
        return public_base_url

    def replace(self, public_base_url: str) -> int:
        """Atomically store the origin and regenerate every document URL."""
        with self.database.connect() as connection:
            connection.execute(
                """INSERT INTO vault_config (singleton, public_base_url)
                   VALUES (true, %s)
                   ON CONFLICT (singleton) DO UPDATE SET
                       public_base_url = EXCLUDED.public_base_url,
                       updated_at = now()""",
                (public_base_url,),
            )
            return self._regenerate(connection, public_base_url)

    @staticmethod
    def _regenerate(connection: psycopg.Connection, public_base_url: str) -> int:
        cursor = connection.execute(
            f"UPDATE document_metadata SET public_url = {public_url_sql('%s')}",
            (public_base_url,),
        )
        return cursor.rowcount


class PasswordRepository(Repository):
    """Saved passwords of locked PDFs, encrypted; their labels and use are listed, never the password."""

    LISTED = "password_id, label, doc_type, created_at, last_worked_at, times_worked"

    def add(self, label: str, doc_type: str | None, encrypted_password: str) -> Row:
        return self.fetch_one(
            f"""INSERT INTO document_passwords (label, doc_type, encrypted_password) VALUES (%s, %s, %s)
                RETURNING {self.LISTED}""",
            (label, doc_type, encrypted_password),
        )

    def listing(self) -> list[Row]:
        return self.fetch_all(f"SELECT {self.LISTED} FROM document_passwords ORDER BY label, password_id")

    def to_try(self) -> list[Row]:
        """Every saved password with its secret, the ones that worked lately first."""
        return self.fetch_all(
            """SELECT password_id, label, doc_type, encrypted_password FROM document_passwords
               ORDER BY last_worked_at DESC NULLS LAST, times_worked DESC, password_id"""
        )

    def secret(self, password_id: int) -> Row | None:
        """One saved password with its secret, to show to its owner once they confirm their PIN."""
        return self.fetch_one(
            "SELECT password_id, label, doc_type, encrypted_password FROM document_passwords WHERE password_id = %s",
            (password_id,),
        )

    def update(self, password_id: int, label: str, doc_type: str | None, encrypted_password: str | None) -> Row | None:
        """Change a saved password's label and type, and its secret unless ``encrypted_password`` is None."""
        return self.fetch_one(
            f"""UPDATE document_passwords
                   SET label = %s, doc_type = %s, encrypted_password = COALESCE(%s, encrypted_password)
                 WHERE password_id = %s
             RETURNING {self.LISTED}""",
            (label, doc_type, encrypted_password, password_id),
        )

    def delete(self, password_id: int) -> bool:
        with self.database.connect() as connection:
            return connection.execute(
                "DELETE FROM document_passwords WHERE password_id = %s", (password_id,)
            ).rowcount > 0

    def worked(self, password_id: int) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """UPDATE document_passwords SET last_worked_at = now(), times_worked = times_worked + 1
                   WHERE password_id = %s""",
                (password_id,),
            )


class LabTestRepository(Repository):
    """What each lab test measures, one row per test key."""

    COLUMNS = "test_key, test_name, about, source, updated_at"

    def all(self) -> list[Row]:
        return self.fetch_all(f"SELECT {self.COLUMNS} FROM lab_tests ORDER BY test_name")

    def known(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        rows = self.fetch_all("SELECT test_key FROM lab_tests WHERE test_key = ANY(%s)", (keys,))
        return {row["test_key"] for row in rows}

    def save(self, rows: list[tuple[str, str, str]], source: str) -> int:
        """Store (key, name, about) rows; the model's never replace an existing one, an assistant's replace any."""
        if not rows:
            return 0
        conflict = (
            "DO NOTHING"
            if source == "model"
            else "DO UPDATE SET test_name = EXCLUDED.test_name, about = EXCLUDED.about, "
            "source = EXCLUDED.source, updated_at = now()"
        )
        with self.database.connect() as connection:
            saved = 0
            for key, name, about in rows:
                saved += connection.execute(
                    f"""INSERT INTO lab_tests (test_key, test_name, about, source) VALUES (%s, %s, %s, %s)
                        ON CONFLICT (test_key) {conflict}""",
                    (key, name, about, source),
                ).rowcount
            return saved


class ImportRepository(Repository):
    """The Drive and Gmail connections, import jobs, and the outcome of every imported file."""

    IMPORTED_OUTCOMES = ("imported", "duplicate")

    def drive_connection(self) -> Row | None:
        return self.fetch_one("SELECT email, encrypted_refresh_token, connected_at FROM drive_connection")

    def save_drive_connection(self, email: str, encrypted_refresh_token: str) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """INSERT INTO drive_connection (singleton, email, encrypted_refresh_token)
                   VALUES (true, %s, %s)
                   ON CONFLICT (singleton) DO UPDATE SET email = EXCLUDED.email,
                       encrypted_refresh_token = EXCLUDED.encrypted_refresh_token, connected_at = now()""",
                (email, encrypted_refresh_token),
            )

    def delete_drive_connection(self) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM drive_connection")

    def gmail_connection(self) -> Row | None:
        return self.fetch_one("SELECT email, encrypted_refresh_token, connected_at FROM gmail_connection")

    def save_gmail_connection(self, email: str, encrypted_refresh_token: str) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """INSERT INTO gmail_connection (singleton, email, encrypted_refresh_token)
                   VALUES (true, %s, %s)
                   ON CONFLICT (singleton) DO UPDATE SET email = EXCLUDED.email,
                       encrypted_refresh_token = EXCLUDED.encrypted_refresh_token, connected_at = now()""",
                (email, encrypted_refresh_token),
            )

    def delete_gmail_connection(self) -> None:
        with self.database.connect() as connection:
            connection.execute("DELETE FROM gmail_connection")

    def create_job(self, kind: str, source: str, request: dict[str, Any]) -> Row:
        return self.fetch_one(
            "INSERT INTO import_jobs (kind, source, request) VALUES (%s, %s, %s) RETURNING job_id",
            (kind, source, Jsonb(request)),
        )

    def job_request(self, job_id: str) -> dict[str, Any] | None:
        row = self.fetch_one("SELECT request FROM import_jobs WHERE job_id::text = %s", (job_id,))
        return row["request"] if row else None

    def unfinished_jobs(self) -> list[str]:
        """Jobs a restart cut off, oldest first."""
        rows = self.fetch_all(
            """SELECT job_id FROM import_jobs WHERE status IN ('queued', 'listing', 'running')
               ORDER BY created_at""",
        )
        return [str(row["job_id"]) for row in rows]

    def item_recorded(self, job_id: str, position: int) -> bool:
        return self.fetch_one(
            "SELECT 1 AS found FROM import_items WHERE job_id::text = %s AND position = %s", (job_id, position)
        ) is not None

    def update_job(self, job_id: str, **fields: Any) -> None:
        """Set job columns; ``started`` stamps the first start and ``finished`` the end.

        Setting ``current_item`` also stamps when that file started (or clears it with None).
        """
        assignments, params = [], []
        for name, value in fields.items():
            if name == "started":
                assignments.append("started_at = coalesce(started_at, now())")
            elif name == "finished":
                assignments.append("finished_at = now()")
            elif name == "current_item":
                assignments.append("current_item = %s, current_started_at = CASE WHEN %s::text IS NULL THEN NULL ELSE now() END")
                params.extend([value, value])
            else:
                assignments.append(f"{name} = %s")
                params.append(Jsonb(value) if isinstance(value, dict) else value)
        with self.database.connect() as connection:
            connection.execute(
                f"UPDATE import_jobs SET {', '.join(assignments)} WHERE job_id = %s", (*params, job_id)
            )

    # Each job with how many files it has processed and a count per outcome.
    _JOB_SELECT = """SELECT j.job_id, j.kind, j.source, j.status, j.total, j.error,
            j.created_at, j.started_at, j.finished_at, j.current_item, j.current_started_at,
            (SELECT count(*) FROM import_items i WHERE i.job_id = j.job_id) AS processed,
            coalesce((SELECT jsonb_object_agg(outcome, n) FROM (
                SELECT outcome, count(*) AS n FROM import_items i
                WHERE i.job_id = j.job_id GROUP BY outcome) counts), '{}'::jsonb) AS outcomes
        FROM import_jobs j"""

    def job(self, job_id: str) -> Row | None:
        return self.fetch_one(f"{self._JOB_SELECT} WHERE j.job_id::text = %s", (job_id,))

    def jobs(self, limit: int) -> list[Row]:
        return self.fetch_all(f"{self._JOB_SELECT} ORDER BY j.created_at DESC LIMIT %s", (limit,))

    def items(self, job_id: str) -> list[Row]:
        return self.fetch_all(
            """SELECT source, source_id, name, path, outcome, document_name, error, created_at, position
               FROM import_items WHERE job_id::text = %s ORDER BY item_id""",
            (job_id,),
        )

    def record_item(self, job_id: str, item: dict[str, Any]) -> None:
        with self.database.connect() as connection:
            connection.execute(
                """INSERT INTO import_items (job_id, source, source_id, content_md5, name, path,
                       outcome, document_name, error, position)
                   VALUES (%(job_id)s, %(source)s, %(source_id)s, %(content_md5)s, %(name)s, %(path)s,
                       %(outcome)s, %(document_name)s, %(error)s, %(position)s)
                   ON CONFLICT (job_id, position) DO NOTHING""",
                {
                    "job_id": job_id,
                    **{key: item.get(key) for key in (
                        "source", "source_id", "content_md5", "name", "path", "outcome", "document_name", "error",
                        "position",
                    )},
                },
            )

    def already_imported(self, source: str, source_id: str, content_md5: str | None) -> Row | None:
        """The earlier import of this exact file version, if any."""
        return self.fetch_one(
            """SELECT name, document_name, created_at FROM import_items
               WHERE source = %s AND source_id = %s AND outcome = ANY(%s)
                 AND (%s::text IS NULL OR content_md5 IS NOT DISTINCT FROM %s)
               ORDER BY item_id DESC LIMIT 1""",
            (source, source_id, list(self.IMPORTED_OUTCOMES), content_md5, content_md5),
        )


class ChunkRepository(Repository):
    """Embedded passages of every document, for semantic and hybrid search."""

    # What the passages are built from; a change means the document needs new embeddings.
    FINGERPRINT = """md5(concat_ws(E'\\x1f', d.title, d.summary, d.doc_type, d.financial_year, d.issuer,
        d.document_date::text, d.extracted::text, array_to_string(d.page_texts, E'\\x1e')))"""
    SOURCE_COLUMNS = (
        "d.document_id, d.name, d.title, d.summary, d.doc_type, d.financial_year, d.issuer, "
        "d.document_date, d.extracted, d.page_texts"
    )

    @staticmethod
    def vector(values: list[float]) -> str:
        return "[" + ",".join(repr(float(value)) for value in values) + "]"

    def pending(self, model: str, limit: int) -> list[Row]:
        """Documents with no passages from ``model`` matching their current content."""
        return self.fetch_all(
            f"""SELECT {self.SOURCE_COLUMNS}, {self.FINGERPRINT} AS fingerprint
                FROM document_metadata d
                WHERE NOT EXISTS (
                    SELECT 1 FROM document_chunks c
                    WHERE c.document_id = d.document_id AND c.embedding_model = %s
                      AND c.source_md5 = {self.FINGERPRINT})
                ORDER BY d.updated_at DESC LIMIT %s""",
            (model, limit),
        )

    def replace(self, document_id: str, fingerprint: str, model: str, chunks: list[tuple[int, str, list[float]]]) -> None:
        """Swap a document's passages for new ones in one transaction."""
        with self.database.connect() as connection:
            connection.execute("DELETE FROM document_chunks WHERE document_id = %s", (document_id,))
            if not chunks:
                return
            with connection.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO document_chunks
                           (document_id, chunk_index, page, content, source_md5, embedding_model, embedding)
                       VALUES (%s, %s, %s, %s, %s, %s, %s::vector)""",
                    [
                        (document_id, index, page, content, fingerprint, model, self.vector(embedding))
                        for index, (page, content, embedding) in enumerate(chunks)
                    ],
                )

    def forget(self, names: list[str] | None = None) -> int:
        """Drop passages so the indexer embeds those documents (or all) again."""
        with self.database.connect() as connection:
            if names:
                cursor = connection.execute(
                    """DELETE FROM document_chunks c USING document_metadata d
                       WHERE c.document_id = d.document_id AND d.name = ANY(%s)""",
                    (names,),
                )
            else:
                cursor = connection.execute("DELETE FROM document_chunks")
            return cursor.rowcount

    def status(self, model: str) -> Row:
        return self.fetch_one(
            f"""SELECT
                    (SELECT count(*) FROM document_metadata) AS documents,
                    (SELECT count(*) FROM document_metadata d WHERE EXISTS (
                        SELECT 1 FROM document_chunks c WHERE c.document_id = d.document_id
                          AND c.embedding_model = %s AND c.source_md5 = {self.FINGERPRINT})) AS indexed,
                    (SELECT count(*) FROM document_chunks WHERE embedding_model = %s) AS chunks""",
            (model, model),
        )

    def search(
        self,
        query_vector: list[float] | None,
        query_text: str,
        model: str,
        doc_types: list[str] | None,
        financial_year: str | None,
        candidates: int,
        limit: int,
        rrf_k: int,
        any_word: bool = False,
    ) -> list[Row]:
        """Rank visible passages by vector similarity, full-text match, or both (Reciprocal Rank Fusion).

        Each list is ranked on its own: cosine distance (``<=>``) through the HNSW index,
        and ``ts_rank_cd`` over the passage text. A passage scores 1 / (rrf_k + rank) in
        every list it appears in; the sums decide the final order. With ``any_word``,
        a passage matches the full-text side when it has any of the query's words (a
        whole question rarely contains them all); otherwise every word is required.
        """
        filters = ["d.hidden = false", "c.embedding_model = %(model)s"]
        params: dict[str, Any] = {"model": model, "candidates": candidates, "limit": limit, "k": rrf_k,
                                  "text": query_text}
        if doc_types:
            filters.append("d.doc_type = ANY(%(doc_types)s)")
            params["doc_types"] = doc_types
        if financial_year:
            filters.append("d.financial_year = %(financial_year)s")
            params["financial_year"] = financial_year
        where = " AND ".join(filters)
        semantic = "SELECT NULL::bigint AS chunk_id, NULL::bigint AS rank, NULL::float AS similarity WHERE false"
        if query_vector is not None:
            params["vector"] = self.vector(query_vector)
            semantic = f"""SELECT c.chunk_id,
                    row_number() OVER (ORDER BY c.embedding <=> %(vector)s::vector) AS rank,
                    1 - (c.embedding <=> %(vector)s::vector) AS similarity
                FROM document_chunks c JOIN document_metadata d USING (document_id)
                WHERE {where}
                ORDER BY c.embedding <=> %(vector)s::vector LIMIT %(candidates)s"""
        keyword = "SELECT NULL::bigint AS chunk_id, NULL::bigint AS rank WHERE false"
        if query_text.strip():
            keyword = f"""SELECT c.chunk_id,
                    row_number() OVER (ORDER BY ts_rank_cd(c.search_vector, q) DESC) AS rank
                FROM document_chunks c JOIN document_metadata d USING (document_id),
                     {"to_tsquery('english', replace(plainto_tsquery('english', %(text)s)::text, ' & ', ' | '))"
                      if any_word else "websearch_to_tsquery('english', %(text)s)"} q
                WHERE {where} AND c.search_vector @@ q
                ORDER BY ts_rank_cd(c.search_vector, q) DESC LIMIT %(candidates)s"""
        with self.database.connect() as connection:
            # Keep scanning the HNSW index until enough passages pass the filters.
            connection.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            connection.execute("SELECT set_config('hnsw.ef_search', %s, true)", (str(max(40, candidates)),))
            rows = connection.execute(
                f"""WITH semantic AS ({semantic}), keyword AS ({keyword}),
                    fused AS (
                        SELECT chunk_id, s.similarity, s.rank AS semantic_rank, k.rank AS keyword_rank,
                               coalesce(1.0 / (%(k)s + s.rank), 0) + coalesce(1.0 / (%(k)s + k.rank), 0) AS score
                        FROM semantic s FULL OUTER JOIN keyword k USING (chunk_id))
                    SELECT f.score, f.similarity, f.semantic_rank, f.keyword_rank,
                           c.chunk_id, c.page, c.content, d.name, d.title, d.doc_type, d.financial_year, d.issuer
                    FROM fused f JOIN document_chunks c USING (chunk_id) JOIN document_metadata d USING (document_id)
                    ORDER BY f.score DESC, f.similarity DESC NULLS LAST LIMIT %(limit)s""",
                params,
            ).fetchall()
        return [self.serialize(row) for row in rows]
