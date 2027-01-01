"""Neo4j persistence for Luna Lexia, one repository per aggregate.

The graph, per person (every node carries ``user``)::

    (:User {id, public_base_url})
    (:Document)-[:PAGE]->(:Page {number, text})
    (:Document)-[:DETAILS]->(:Fact:Details:<Schema>)-[:<FIELD> {position}]->(:Fact:<Row>)...   see facts.py
    (:Document)-[:ISSUED_BY]->(:Organization)      (:Document)-[:IN_YEAR]->(:FinancialYear)
    (:Fact:BankTransaction|CardTransaction)-[:WITH]->(:Counterparty)
    (:Fact:LabResult)-[:OF_TEST]->(:LabTest {test_key, test_name, about, source})
    (:Document)-[:PASSAGE]->(:Passage {chunk_index, page, content, embedding, embedding_model, source_md5})
    (:SavedPassword)  (:Connection {kind: drive|gmail})  (:ImportJob)-[:ITEM]->(:ImportItem)
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict
from typing import Any

import numpy as np
from neo4j.exceptions import ConstraintError

from app.core.models import DocumentRecord
from app.core.schemas import KeyFacts
from app.data import facts as fact_graph
from app.data.graph import VECTOR_INDEX, Graph, Row, Transaction

PUBLIC_DOCUMENT_PATH = "/api/public/documents/"
SEARCH_PAGE_CHARS = 100_000
# How many index hits to read per wanted result: both indexes rank everyone's passages,
# and only the current person's visible ones that pass the filters count.
OVERSAMPLE = 20
# The select() condition for one document.
BY_ID = "d.document_id = $id"


def lucene_query(text: str, fields: dict[str, float], any_word: bool = False) -> str:
    """Web-search syntax ("quoted phrases", or, -word) as a Lucene query over weighted fields.

    Every word is required unless ``any_word``; a word may appear in any of the fields.
    """
    groups: list[tuple[str, str]] = []
    join_next = False
    for token in re.findall(r'-?"[^"]*"|\S+', text):
        if token.casefold() == "or":
            join_next = bool(groups)
            continue
        found = lucene_clause(token, fields, any_word)
        if found is None:
            continue
        sign, clause = found
        if join_next and sign != "-" and groups[-1][0] != "-":
            groups[-1] = (groups[-1][0], f"({groups[-1][1]} OR {clause})")
        else:
            groups.append((sign, clause))
        join_next = False
    return " ".join(sign + clause for sign, clause in groups)


def lucene_clause(token: str, fields: dict[str, float], any_word: bool) -> tuple[str, str] | None:
    """One word or "quoted phrase" as its sign (-, + or none) and a clause over the weighted fields; None without
    words."""
    if token.startswith("-") and len(token) > 1:
        sign = "-"
    else:
        sign = "" if any_word else "+"
    words = re.findall(r"\w+", token.casefold())
    if not words:
        return None
    term = words[0] if len(words) == 1 else '"' + " ".join(words) + '"'
    weighted = (f"{field}:{term}" + (f"^{boost:g}" if boost != 1 else "") for field, boost in fields.items())
    return sign, "(" + " ".join(weighted) + ")"


def md5(*parts: Any) -> str:
    # A key for finding the same thing again, not a secret: MD5 is fine here.
    joined = "\x1f".join("" if part is None else str(part) for part in parts)
    return hashlib.md5(joined.encode(), usedforsecurity=False).hexdigest()


def organization_key(issuer: str) -> str:
    """An issuer without case, punctuation, or a company suffix: "HDFC Bank Ltd." is "hdfc bank"."""
    words = re.findall(r"[a-z0-9]+", issuer.casefold())
    while words and words[-1] in {"ltd", "limited", "pvt", "private", "inc", "llp", "co", "corp", "india"}:
        words.pop()
    return " ".join(words) or issuer.casefold().strip()


class Repository:
    def __init__(self, graph: Graph) -> None:
        self.graph = graph


DOCUMENT_FIELDS = (
    "name", "document_id", "doc_type", "title", "summary", "tags", "financial_year", "document_date",
    "issuer", "primary_amount", "confidence", "extracted", "extraction_error", "review_flags",
    "file_format", "page_count", "parser", "size_bytes", "content_sha256", "analysis_model", "schema_version",
    "created_at", "updated_at", "hidden", "favorite", "public_url", "source_sha256",
)
# Every stored property a row shows; extracted and public_url are added in Python.
PROJECTION = "d {" + ", ".join(f".{field}" for field in DOCUMENT_FIELDS if field not in ("extracted", "public_url")) + "}"
# Unranked documents (new uploads, or every document when no similarity order is
# saved) come first, newest first; then the saved similarity order.
LIBRARY_ORDER = "d.showcase_rank IS NOT NULL, d.showcase_rank, d.updated_at DESC, d.name"
TYPE_FILTERS = "($doc_types IS NULL OR d.doc_type IN $doc_types) AND ($year IS NULL OR d.financial_year = $year)"
DERIVED_LINKS = """MATCH (d:Document {user: $user, document_id: $id})
    SET d.content_md5 = $fingerprint, d.search_a = $search_a, d.search_b = $search_b
    WITH d OPTIONAL MATCH (d)-[link:ISSUED_BY|IN_YEAR]->() DELETE link
    WITH DISTINCT d
    CALL (d) { WITH d WHERE $organization IS NOT NULL
           MERGE (o:Organization {user: $user, key: $organization}) ON CREATE SET o.name = $issuer
           MERGE (d)-[:ISSUED_BY]->(o) }
    CALL (d) { WITH d WHERE $year IS NOT NULL
           MERGE (y:FinancialYear {user: $user, name: $year}) MERGE (d)-[:IN_YEAR]->(y) }"""


class DocumentRepository(Repository):
    """Document metadata, extracted details, visibility, favorites, and search.

    The parsed Markdown of every page sits on ``Page`` nodes, so listings leave it
    out; ``pages`` returns it for one document.
    """

    @staticmethod
    def hydrate(tx: Transaction, found: list[Row]) -> list[Row]:
        """Rows of ``doc`` and ``base`` as API rows, with their extracted details and public URL."""
        details = fact_graph.read(tx, [row["doc"]["document_id"] for row in found])
        documents = []
        for row in found:
            document = row["doc"]
            base = row.get("base") or ""
            document["extracted"] = details.get(document["document_id"], {})
            document["public_url"] = f"{base}{PUBLIC_DOCUMENT_PATH}{document['document_id']}" if base else None
            documents.append({field: document.get(field) for field in DOCUMENT_FIELDS})
        return documents

    def select(self, tx: Transaction, where: str, order: str = LIBRARY_ORDER, tail: str = "", **params: Any) -> list[Row]:
        found = tx.run(
            f"""MATCH (u:User {{id: $user}}), (d:Document {{user: $user}}) WHERE {where}
                RETURN {PROJECTION} AS doc, u.public_base_url AS base ORDER BY {order} {tail}""",
            **params,
        )
        return self.hydrate(tx, found)

    def first(self, where: str, order: str = "d.updated_at DESC, d.name", **params: Any) -> Row | None:
        with self.graph.transaction() as tx:
            found = self.select(tx, where, order, "LIMIT 1", **params)
        return found[0] if found else None

    def derive(self, tx: Transaction, document_id: str, extracted: dict[str, Any] | None = None) -> None:
        """Refresh what is derived from a document: its search text, passage fingerprint, issuer and year."""
        d = tx.one(
            """MATCH (d:Document {user: $user, document_id: $id})
               RETURN d {.name, .title, .issuer, .doc_type, .summary, .tags, .financial_year, .document_date,
                         .pages_md5} AS d""",
            id=document_id,
        )["d"]
        if extracted is None:
            extracted = fact_graph.read(tx, [document_id]).get(document_id, {})
        issuer = (d["issuer"] or "").strip() or None
        tx.run(
            DERIVED_LINKS,
            id=document_id,
            fingerprint=md5(
                d["title"], d["summary"], d["doc_type"], d["financial_year"], d["issuer"], d["document_date"],
                json.dumps(extracted, sort_keys=True, default=str), d["pages_md5"],
            ),
            search_a=" ".join(filter(None, (re.sub(r"[._-]+", " ", d["name"]), d["title"], issuer))),
            search_b=" ".join(filter(None, (d["doc_type"].replace("_", " "), d["summary"], " ".join(d["tags"] or [])))),
            organization=organization_key(issuer) if issuer else None,
            issuer=issuer,
            year=d["financial_year"],
        )
        tx.run(fact_graph.DELETE_ORPHANS)

    def upsert(self, record: DocumentRecord) -> Row:
        """Insert or replace a document, its pages, and its extracted details."""
        values = asdict(record)
        pages = values.pop("page_texts")
        extracted = values.pop("extracted")
        hidden = values.pop("hidden")
        name = values.pop("name")
        values["pages_md5"] = md5(*pages)
        values["search_d"] = " ".join(pages)[:SEARCH_PAGE_CHARS]
        with self.graph.transaction() as tx:
            # A re-read document stays on its side, visible or hidden.
            document_id = tx.one(
                """MERGE (d:Document {user: $user, name: $name})
                   ON CREATE SET d.document_id = randomUUID(), d.created_at = datetime(), d.hidden = $hidden,
                                 d.favorite = false
                   SET d += $values, d.updated_at = datetime()
                   WITH d OPTIONAL MATCH (d)-[:PAGE]->(old:Page) DETACH DELETE old
                   RETURN DISTINCT d.document_id AS id""",
                name=name, hidden=hidden, values=values,
            )["id"]
            tx.run(
                """MATCH (d:Document {user: $user, document_id: $id})
                   UNWIND range(0, size($pages) - 1) AS index
                   CREATE (d)-[:PAGE]->(:Page {user: $user, document_id: $id, number: index + 1, text: $pages[index]})""",
                id=document_id, pages=pages,
            )
            fact_graph.write(tx, document_id, record.doc_type, extracted)
            self.derive(tx, document_id, extracted)
            return self.select(tx, BY_ID, id=document_id)[0]

    def get(self, name: str, hidden: bool | None = False) -> Row | None:
        """Return one record, restricted to a collection unless ``hidden`` is None."""
        return self.first("d.name = $name AND ($hidden IS NULL OR d.hidden = $hidden)", name=name, hidden=hidden)

    def pages(self, name: str, hidden: bool = False) -> list[str] | None:
        """Return the parsed text of each page of one document in a collection."""
        found = self.graph.run(
            """MATCH (d:Document {user: $user, name: $name, hidden: $hidden})
               OPTIONAL MATCH (d)-[:PAGE]->(p:Page) WITH d, p ORDER BY p.number
               WITH d, collect(p.text) AS pages RETURN pages""",
            name=name, hidden=hidden,
        )
        return found[0]["pages"] if found else None

    def list(
        self,
        hidden: bool | None = False,
        doc_types: list[str] | None = None,
        financial_year: str | None = None,
    ) -> list[Row]:
        """List visible, hidden, or all records in the saved order or newest first, optionally filtered."""
        with self.graph.transaction() as tx:
            return self.select(
                tx, f"($hidden IS NULL OR d.hidden = $hidden) AND {TYPE_FILTERS}",
                hidden=hidden, doc_types=doc_types or None, year=financial_year,
            )

    def list_favorites(self) -> list[Row]:
        """List visible favorite documents in the saved order or newest first."""
        with self.graph.transaction() as tx:
            return self.select(tx, "d.favorite AND NOT d.hidden")

    def is_hidden(self, name: str) -> bool:
        """Return whether the named document belongs to the Hidden Vault."""
        found = self.graph.run("MATCH (d:Document {user: $user, name: $name}) RETURN d.hidden AS hidden", name=name)
        if not found:
            raise FileNotFoundError(f"Document {name!r} was not found.")
        return bool(found[0]["hidden"])

    def find_by_content(self, content_sha256: str, hidden: bool) -> Row | None:
        """Return the newest visible or hidden document with these bytes, or typed from a photo with them, if any."""
        return self.first(
            "(d.content_sha256 = $sha OR d.source_sha256 = $sha) AND d.hidden = $hidden", sha=content_sha256, hidden=hidden
        )

    def find_by_fingerprint(self, fingerprint: str, hidden: bool) -> Row | None:
        """Return the newest visible or hidden document whose text layer has this fingerprint, if any."""
        return self.first("d.text_fingerprint = $fingerprint AND d.hidden = $hidden", fingerprint=fingerprint, hidden=hidden)

    def find_visible_by_content(self, content_sha256: str) -> Row | None:
        """Return the newest visible document with identical bytes, if any."""
        return self.find_by_content(content_sha256, False)

    def user_of_document_id(self, document_id: str) -> str | None:
        """Who holds this document, for public links, which name no user."""
        return self.graph.tenants.owner_of_document(document_id)

    def name_for_document_id(self, document_id: str) -> str | None:
        """Resolve an immutable public identifier to its current filename."""
        found = self.graph.run("MATCH (d:Document {user: $user, document_id: $id}) RETURN d.name AS name", id=document_id)
        return found[0]["name"] if found else None

    def delete(self, name: str) -> None:
        with self.graph.transaction() as tx:
            found = tx.one("MATCH (d:Document {user: $user, name: $name}) RETURN d.document_id AS id", name=name)
            if found is None:
                return
            fact_graph.delete(tx, found["id"])
            tx.run(
                """MATCH (d:Document {user: $user, document_id: $id})
                   OPTIONAL MATCH (d)-[:PAGE|PASSAGE]->(part) DETACH DELETE part, d""",
                id=found["id"],
            )
            tx.run(fact_graph.DELETE_ORPHANS)

    def rename(self, name: str, new_name: str) -> Row:
        """Rename one visible record while preserving all other fields."""
        try:
            with self.graph.transaction() as tx:
                found = tx.one(
                    """MATCH (d:Document {user: $user, name: $name, hidden: false})
                       SET d.name = $new_name, d.updated_at = datetime() RETURN d.document_id AS id""",
                    name=name, new_name=new_name,
                )
                if found is None:
                    raise FileNotFoundError(f"Visible document {name!r} was not found.")
                self.derive(tx, found["id"])
                return self.select(tx, BY_ID, id=found["id"])[0]
        except ConstraintError as error:
            raise FileExistsError(f"Document {new_name!r} already exists.") from error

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
        """Update editable metadata, the extracted details' facts, and the key facts derived from them."""
        with self.graph.transaction() as tx:
            found = tx.one(
                """MATCH (d:Document {user: $user, name: $name, hidden: $hidden})
                   SET d.title = $title, d.summary = $summary, d.tags = $tags, d.extraction_error = $error,
                       d.review_flags = $flags, d.financial_year = $year, d.document_date = $date,
                       d.issuer = $issuer, d.primary_amount = $amount, d.updated_at = datetime()
                   RETURN d.document_id AS id, d.doc_type AS doc_type""",
                name=name, hidden=hidden, title=title, summary=summary, tags=tags, error=extraction_error,
                flags=review_flags, year=facts.financial_year, date=facts.document_date,
                issuer=facts.issuer, amount=facts.amount,
            )
            if found is None:
                raise FileNotFoundError(f"Document {name!r} was not found.")
            fact_graph.write(tx, found["id"], found["doc_type"], extracted)
            self.derive(tx, found["id"], extracted)
            return self.select(tx, BY_ID, id=found["id"])[0]

    def showcase_candidates(self, model: str) -> list[Row]:
        """Visible documents newest first, with ranks and the mean of their passage embeddings.

        The embedding is None while a document has no passages from ``model``.
        """
        found = self.graph.run(
            """MATCH (d:Document {user: $user, hidden: false})
               OPTIONAL MATCH (d)-[:PASSAGE]->(p:Passage {embedding_model: $model})
               WITH d, collect(p.embedding) AS embeddings ORDER BY d.updated_at DESC, d.name
               RETURN d.name AS name, d.showcase_rank AS showcase_rank, embeddings""",
            model=model,
        )
        return [
            {
                "name": row["name"],
                "showcase_rank": row["showcase_rank"],
                "embedding": np.mean(np.asarray(row["embeddings"], dtype=float), axis=0).tolist() if row["embeddings"] else None,
            }
            for row in found
        ]

    def save_showcase_order(self, names: list[str]) -> None:
        """Rank visible documents in the given order; any visible document not listed becomes unranked."""
        with self.graph.transaction() as tx:
            tx.run("MATCH (d:Document {user: $user}) WHERE d.showcase_rank IS NOT NULL SET d.showcase_rank = null")
            tx.run(
                """UNWIND range(0, size($names) - 1) AS index
                   MATCH (d:Document {user: $user, name: $names[index], hidden: false}) SET d.showcase_rank = index + 1""",
                names=names,
            )

    def insert_showcase_rank(self, name: str, rank: int) -> None:
        """Give a visible document ``rank`` in the saved order, moving later documents down one."""
        with self.graph.transaction() as tx:
            tx.run(
                "MATCH (d:Document {user: $user}) WHERE d.showcase_rank >= $rank SET d.showcase_rank = d.showcase_rank + 1",
                rank=rank,
            )
            tx.run("MATCH (d:Document {user: $user, name: $name, hidden: false}) SET d.showcase_rank = $rank", name=name, rank=rank)

    def clear_showcase_order(self) -> int:
        """Return the library to newest first; the count of documents that were ranked."""
        return self.graph.run(
            """MATCH (d:Document {user: $user}) WHERE d.showcase_rank IS NOT NULL
               SET d.showcase_rank = null RETURN count(d) AS n"""
        )[0]["n"]

    def set_hidden(self, names: list[str], hidden: bool) -> list[str]:
        """Persist hidden state and return the names that actually changed."""
        if not names:
            return []
        found = self.graph.run(
            """MATCH (d:Document {user: $user}) WHERE d.name IN $names AND d.hidden <> $hidden
               SET d.hidden = $hidden, d.showcase_rank = null, d.updated_at = datetime() RETURN d.name AS name""",
            names=names, hidden=hidden,
        )
        return [row["name"] for row in found]

    def set_favorite(self, names: list[str], favorite: bool) -> list[str]:
        """Set favorite state for visible documents and return the changed names."""
        if not names:
            return []
        found = self.graph.run(
            """MATCH (d:Document {user: $user, hidden: false}) WHERE d.name IN $names AND d.favorite <> $favorite
               SET d.favorite = $favorite, d.updated_at = datetime() RETURN d.name AS name""",
            names=names, favorite=favorite,
        )
        return [row["name"] for row in found]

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
        """Query the weighted full-text index, tags, type, and year without opening files."""
        query = lucene_query(normalized_query, {"search_a": 4, "search_b": 2, "search_d": 1}) if normalized_query else ""
        source = (
            "CALL db.index.fulltext.queryNodes('document_text', $query) YIELD node AS d, score WITH d, score"
            if query
            else "MATCH (d:Document) WITH d, 0.0 AS score"
        )
        tag_test = "all" if match_all_tags else "any"
        with self.graph.transaction() as tx:
            found = tx.one(
                f"""{source}
                    WHERE d.user = $user AND NOT d.hidden AND {TYPE_FILTERS}
                      AND (size($tags) = 0 OR {tag_test}(tag IN $tags WHERE tag IN d.tags))
                    WITH d, score ORDER BY score DESC, d.updated_at DESC, d.name
                    WITH collect(d.document_id) AS ids
                    RETURN size(ids) AS total, ids[$offset..$offset + $limit] AS page""",
                query=query, tags=tags, doc_types=doc_types or None, year=financial_year, offset=offset, limit=limit,
            )
            if not found["page"]:
                return found["total"], []
            rows = {row["document_id"]: row for row in self.select(tx, "d.document_id IN $ids", ids=found["page"])}
        return found["total"], [rows[document_id] for document_id in found["page"] if document_id in rows]


class PublicURLRepository(Repository):
    """The mutable public origin, kept on the person's User node; document URLs derive from it on read."""

    def get(self) -> str:
        """Return the currently persisted public HTTPS origin."""
        found = self.graph.run("MATCH (u:User {id: $user}) RETURN u.public_base_url AS url")
        return (found[0]["url"] if found else None) or ""

    def seed(self, default_url: str) -> str:
        """Store ``default_url`` only when unset, and return the origin in use."""
        found = self.graph.run(
            """MATCH (u:User {id: $user})
               SET u.public_base_url = coalesce(u.public_base_url, CASE WHEN $url = '' THEN null ELSE $url END)
               RETURN u.public_base_url AS url""",
            url=default_url,
        )
        return (found[0]["url"] if found else None) or ""

    def replace(self, public_base_url: str) -> int:
        """Store the origin; return how many document URLs now derive from it."""
        return self.graph.run(
            """MATCH (u:User {id: $user}) SET u.public_base_url = $url, u.public_base_url_updated_at = datetime()
               WITH u OPTIONAL MATCH (d:Document {user: $user}) RETURN count(d) AS n""",
            url=public_base_url,
        )[0]["n"]


class PasswordRepository(Repository):
    """Saved passwords of locked PDFs, encrypted; their labels and use are listed, never the password."""

    LISTED = "p {.password_id, .label, .doc_type, .created_at, .last_worked_at, .times_worked}"
    SECRET = "p {.password_id, .label, .doc_type, .encrypted_password}"

    def add(self, label: str, doc_type: str | None, encrypted_password: str) -> Row:
        return self.graph.run(
            f"""MATCH (u:User {{id: $user}}) SET u.last_password_id = coalesce(u.last_password_id, 0) + 1
                CREATE (p:SavedPassword {{user: $user, password_id: u.last_password_id, label: $label, doc_type: $doc_type,
                        encrypted_password: $secret, created_at: datetime(), times_worked: 0}})
                RETURN {self.LISTED} AS p""",
            label=label, doc_type=doc_type, secret=encrypted_password,
        )[0]["p"]

    def listing(self) -> list[Row]:
        found = self.graph.run(
            f"MATCH (p:SavedPassword {{user: $user}}) RETURN {self.LISTED} AS row ORDER BY p.label, p.password_id"
        )
        return [row["row"] for row in found]

    def to_try(self) -> list[Row]:
        """Every saved password with its secret, the ones that worked lately first."""
        found = self.graph.run(
            f"""MATCH (p:SavedPassword {{user: $user}}) RETURN {self.SECRET} AS row
                ORDER BY p.last_worked_at IS NULL, p.last_worked_at DESC, p.times_worked DESC, p.password_id"""
        )
        return [row["row"] for row in found]

    def secret(self, password_id: int) -> Row | None:
        """One saved password with its secret, to show to its owner once they confirm their PIN."""
        found = self.graph.run(
            f"MATCH (p:SavedPassword {{user: $user, password_id: $id}}) RETURN {self.SECRET} AS p", id=password_id
        )
        return found[0]["p"] if found else None

    def update(self, password_id: int, label: str, doc_type: str | None, encrypted_password: str | None) -> Row | None:
        """Change a saved password's label and type, and its secret unless ``encrypted_password`` is None."""
        found = self.graph.run(
            f"""MATCH (p:SavedPassword {{user: $user, password_id: $id}})
                SET p.label = $label, p.doc_type = $doc_type, p.encrypted_password = coalesce($secret, p.encrypted_password)
                RETURN {self.LISTED} AS p""",
            id=password_id, label=label, doc_type=doc_type, secret=encrypted_password,
        )
        return found[0]["p"] if found else None

    def delete(self, password_id: int) -> bool:
        return self.graph.run(
            "MATCH (p:SavedPassword {user: $user, password_id: $id}) DELETE p RETURN count(*) AS n", id=password_id
        )[0]["n"] > 0

    def worked(self, password_id: int) -> None:
        self.graph.run(
            """MATCH (p:SavedPassword {user: $user, password_id: $id})
               SET p.last_worked_at = datetime(), p.times_worked = p.times_worked + 1""",
            id=password_id,
        )


class LabTestRepository(Repository):
    """What each lab test measures, on the person's LabTest nodes that their lab results point at."""

    COLUMNS = "t {.test_key, .test_name, .about, .source, .updated_at}"

    def all(self) -> list[Row]:
        found = self.graph.run(
            f"MATCH (t:LabTest {{user: $user}}) WHERE t.about IS NOT NULL RETURN {self.COLUMNS} AS row ORDER BY t.test_name"
        )
        return [row["row"] for row in found]

    def known(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        found = self.graph.run(
            "MATCH (t:LabTest {user: $user}) WHERE t.test_key IN $keys AND t.about IS NOT NULL RETURN t.test_key AS key",
            keys=keys,
        )
        return {row["key"] for row in found}

    def save(self, rows: list[tuple[str, str, str]], source: str) -> int:
        """Store (key, name, about) rows; the model's never replace an existing one, an assistant's replace any."""
        if not rows:
            return 0
        return self.graph.run(
            """UNWIND $rows AS row
               MERGE (t:LabTest {user: $user, test_key: row[0]})
               WITH t, row WHERE $source = 'assistant' OR t.about IS NULL
               SET t.test_name = row[1], t.about = row[2], t.source = $source, t.updated_at = datetime()
               RETURN count(t) AS n""",
            rows=[list(row) for row in rows], source=source,
        )[0]["n"]


class ImportRepository(Repository):
    """The Drive and Gmail connections, import jobs, and the outcome of every imported file."""

    IMPORTED_OUTCOMES = ("imported", "duplicate")
    JOB = """j {.job_id, .kind, .source, .status, .total, .error, .created_at, .started_at, .finished_at,
                .current_item, .current_started_at}"""
    ITEM = "i {.source, .source_id, .name, .path, .outcome, .document_name, .error, .created_at, .position}"

    def _connection(self, kind: str) -> Row | None:
        found = self.graph.run(
            "MATCH (c:Connection {user: $user, kind: $kind}) RETURN c {.email, .encrypted_refresh_token, .connected_at} AS c",
            kind=kind,
        )
        return found[0]["c"] if found else None

    def _save_connection(self, kind: str, email: str, encrypted_refresh_token: str) -> None:
        self.graph.run(
            """MERGE (c:Connection {user: $user, kind: $kind})
               SET c.email = $email, c.encrypted_refresh_token = $token, c.connected_at = datetime()""",
            kind=kind, email=email, token=encrypted_refresh_token,
        )

    def _delete_connection(self, kind: str) -> None:
        self.graph.run("MATCH (c:Connection {user: $user, kind: $kind}) DELETE c", kind=kind)

    def drive_connection(self) -> Row | None:
        return self._connection("drive")

    def save_drive_connection(self, email: str, encrypted_refresh_token: str) -> None:
        self._save_connection("drive", email, encrypted_refresh_token)

    def delete_drive_connection(self) -> None:
        self._delete_connection("drive")

    def gmail_connection(self) -> Row | None:
        return self._connection("gmail")

    def save_gmail_connection(self, email: str, encrypted_refresh_token: str) -> None:
        self._save_connection("gmail", email, encrypted_refresh_token)

    def delete_gmail_connection(self) -> None:
        self._delete_connection("gmail")

    def create_job(self, kind: str, source: str, request: dict[str, Any]) -> Row:
        return self.graph.run(
            """CREATE (j:ImportJob {user: $user, job_id: randomUUID(), kind: $kind, source: $source, status: 'queued',
                       total: 0, request: $request, created_at: datetime(), item_count: 0})
               RETURN j.job_id AS job_id""",
            kind=kind, source=source, request=json.dumps(request),
        )[0]

    def job_request(self, job_id: str) -> dict[str, Any] | None:
        found = self.graph.run("MATCH (j:ImportJob {user: $user, job_id: $id}) RETURN j.request AS request", id=job_id)
        return json.loads(found[0]["request"]) if found and found[0]["request"] else None

    def unfinished_jobs(self) -> list[str]:
        """Jobs a restart cut off, oldest first."""
        found = self.graph.run(
            """MATCH (j:ImportJob {user: $user}) WHERE j.status IN ['queued', 'listing', 'running']
               RETURN j.job_id AS id ORDER BY j.created_at"""
        )
        return [row["id"] for row in found]

    def item_recorded(self, job_id: str, position: int) -> bool:
        return bool(
            self.graph.run(
                "MATCH (i:ImportItem {user: $user, job_id: $id, position: $position}) RETURN 1 AS found LIMIT 1",
                id=job_id, position=position,
            )
        )

    def update_job(self, job_id: str, **fields: Any) -> None:
        """Set job fields; ``started`` stamps the first start and ``finished`` the end.

        Setting ``current_item`` also stamps when that file started (or clears it with None).
        """
        assignments, params = [], {}
        for index, (name, value) in enumerate(fields.items()):
            if name == "started":
                assignments.append("j.started_at = coalesce(j.started_at, datetime())")
            elif name == "finished":
                assignments.append("j.finished_at = datetime()")
            elif name == "current_item":
                assignments.append(
                    f"j.current_item = $v{index}, j.current_started_at = CASE WHEN $v{index} IS NULL THEN null ELSE datetime() END"
                )
                params[f"v{index}"] = value
            elif re.fullmatch(r"[a-z_]+", name):
                assignments.append(f"j.{name} = $v{index}")
                params[f"v{index}"] = json.dumps(value) if isinstance(value, dict) else value
            else:
                raise ValueError(f"Not a job field: {name!r}")
        self.graph.run(f"MATCH (j:ImportJob {{user: $user, job_id: $id}}) SET {', '.join(assignments)}", id=job_id, **params)

    # Each job with how many files it has processed and a count per outcome.
    def _jobs(self, where: str, tail: str = "", **params: Any) -> list[Row]:
        found = self.graph.run(
            f"""MATCH (j:ImportJob {{user: $user}}) WHERE {where}
                OPTIONAL MATCH (j)-[:ITEM]->(i:ImportItem)
                WITH j, i.outcome AS outcome, count(i) AS n
                WITH j, sum(n) AS processed, collect(CASE WHEN outcome IS NULL THEN NULL ELSE [outcome, n] END) AS counts
                RETURN {self.JOB} AS job, processed, counts ORDER BY j.created_at DESC {tail}""",
            **params,
        )
        return [{**row["job"], "processed": row["processed"], "outcomes": dict(row["counts"])} for row in found]

    def job(self, job_id: str) -> Row | None:
        found = self._jobs("j.job_id = $id", id=job_id)
        return found[0] if found else None

    def jobs(self, limit: int) -> list[Row]:
        return self._jobs("true", "LIMIT $limit", limit=limit)

    def items(self, job_id: str) -> list[Row]:
        found = self.graph.run(
            f"MATCH (:ImportJob {{user: $user, job_id: $id}})-[:ITEM]->(i:ImportItem) RETURN {self.ITEM} AS row ORDER BY i.seq",
            id=job_id,
        )
        return [row["row"] for row in found]

    def record_item(self, job_id: str, item: dict[str, Any]) -> None:
        values = {
            key: item.get(key)
            for key in ("source", "source_id", "content_md5", "name", "path", "outcome", "document_name", "error", "position")
        }
        self.graph.run(
            """MATCH (j:ImportJob {user: $user, job_id: $id})
               WHERE $values.position IS NULL OR NOT EXISTS { (j)-[:ITEM]->(:ImportItem {position: $values.position}) }
               SET j.item_count = coalesce(j.item_count, 0) + 1
               CREATE (j)-[:ITEM]->(i:ImportItem {user: $user, job_id: $id, seq: j.item_count, created_at: datetime()})
               SET i += $values""",
            id=job_id, values=values,
        )

    def already_imported(self, source: str, source_id: str, content_md5: str | None) -> Row | None:
        """The earlier import of this exact file version, if any."""
        found = self.graph.run(
            """MATCH (i:ImportItem {user: $user, source: $source, source_id: $source_id})
               WHERE i.outcome IN $outcomes AND ($md5 IS NULL OR i.content_md5 = $md5)
               RETURN i {.name, .document_name, .created_at} AS row ORDER BY i.created_at DESC, i.seq DESC LIMIT 1""",
            source=source, source_id=source_id, outcomes=list(self.IMPORTED_OUTCOMES), md5=content_md5,
        )
        return found[0]["row"] if found else None


class ChunkRepository(Repository):
    """Embedded passages of every document, for semantic and hybrid search."""

    def pending(self, model: str, limit: int) -> list[Row]:
        """Documents with no passages from ``model`` matching their current content."""
        with self.graph.transaction() as tx:
            found = tx.run(
                """MATCH (d:Document {user: $user})
                   WHERE NOT EXISTS { (d)-[:PASSAGE]->(:Passage {embedding_model: $model, source_md5: d.content_md5}) }
                   WITH d ORDER BY d.updated_at DESC LIMIT $limit
                   OPTIONAL MATCH (d)-[:PAGE]->(p:Page) WITH d, p ORDER BY p.number
                   RETURN d {.document_id, .name, .title, .summary, .doc_type, .financial_year, .issuer, .document_date,
                             fingerprint: d.content_md5, updated_at: d.updated_at} AS d,
                          collect(p.text) AS page_texts
                   ORDER BY d.updated_at DESC""",
                model=model, limit=limit,
            )
            details = fact_graph.read(tx, [row["d"]["document_id"] for row in found])
        documents = []
        for row in found:
            document = row["d"]
            document.pop("updated_at")
            documents.append({**document, "extracted": details.get(document["document_id"], {}), "page_texts": row["page_texts"]})
        return documents

    def replace(self, document_id: str, fingerprint: str, model: str, chunks: list[tuple[int, str, list[float]]]) -> None:
        """Swap a document's passages for new ones in one transaction."""
        with self.graph.transaction() as tx:
            tx.run("MATCH (:Document {user: $user, document_id: $id})-[:PASSAGE]->(p:Passage) DETACH DELETE p", id=document_id)
            if not chunks:
                return
            tx.run(
                """MATCH (d:Document {user: $user, document_id: $id})
                   UNWIND range(0, size($chunks) - 1) AS index
                   WITH d, index, $chunks[index] AS chunk
                   CREATE (d)-[:PASSAGE]->(p:Passage {user: $user, document_id: $id, uid: $id + ':' + toString(index),
                          chunk_index: index, page: chunk.page, content: chunk.content, source_md5: $fingerprint,
                          embedding_model: $model, embedding: chunk.embedding})""",
                id=document_id, fingerprint=fingerprint, model=model,
                chunks=[{"page": page, "content": content, "embedding": [float(value) for value in embedding]}
                        for page, content, embedding in chunks],
            )

    def forget(self, names: list[str] | None = None) -> int:
        """Drop passages so the indexer embeds those documents (or all) again."""
        return self.graph.run(
            """MATCH (d:Document {user: $user})-[:PASSAGE]->(p:Passage) WHERE $names IS NULL OR d.name IN $names
               DETACH DELETE p RETURN count(p) AS n""",
            names=names or None,
        )[0]["n"]

    def status(self, model: str) -> Row:
        return self.graph.run(
            """MATCH (d:Document {user: $user})
               OPTIONAL MATCH (d)-[:PASSAGE]->(p:Passage {embedding_model: $model})
               WITH d, count(p) AS passages,
                    EXISTS { (d)-[:PASSAGE]->(:Passage {embedding_model: $model, source_md5: d.content_md5}) } AS indexed
               RETURN count(d) AS documents, sum(CASE WHEN indexed THEN 1 ELSE 0 END) AS indexed, sum(passages) AS chunks"""
        , model=model)[0]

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

        Each list is ranked on its own: cosine similarity through the HNSW vector index,
        and Lucene's score over the passage text. Both indexes rank everyone's passages,
        so each reads ``OVERSAMPLE`` times the candidates and keeps the current person's
        visible ones that pass the filters. A passage scores 1 / (rrf_k + rank) in every
        list it appears in; the sums decide the final order. With ``any_word``, a passage
        matches the full-text side when it has any of the query's words (a whole question
        rarely contains them all); otherwise every word is required.
        """
        keep = f"""WHERE p.user = $user AND p.embedding_model = $model
            MATCH (d:Document {{user: $user, document_id: p.document_id}}) WHERE NOT d.hidden AND {TYPE_FILTERS}
            RETURN p.uid AS uid, score ORDER BY score DESC LIMIT $candidates"""
        params = {"model": model, "candidates": candidates, "doc_types": doc_types or None, "year": financial_year,
                  "k": candidates * OVERSAMPLE}
        semantic: list[Row] = []
        keyword: list[Row] = []
        with self.graph.transaction() as tx:
            if query_vector is not None:
                semantic = tx.run(
                    f"CALL db.index.vector.queryNodes('{VECTOR_INDEX}', $k, $vector) YIELD node AS p, score {keep}",
                    vector=[float(value) for value in query_vector], **params,
                )
            text = lucene_query(query_text, {"content": 1}, any_word) if query_text.strip() else ""
            if text:
                keyword = tx.run(
                    f"CALL db.index.fulltext.queryNodes('passage_text', $text, {{limit: $k}}) YIELD node AS p, score {keep}",
                    text=text, **params,
                )
            fused: dict[str, Row] = {}
            for rank, row in enumerate(semantic, 1):
                # Neo4j scores cosine as (1 + cos) / 2.
                fused[row["uid"]] = {"semantic_rank": rank, "keyword_rank": None, "similarity": 2 * row["score"] - 1,
                                     "score": 1.0 / (rrf_k + rank)}
            for rank, row in enumerate(keyword, 1):
                hit = fused.setdefault(row["uid"], {"semantic_rank": None, "keyword_rank": None, "similarity": None, "score": 0.0})
                hit["keyword_rank"] = rank
                hit["score"] += 1.0 / (rrf_k + rank)
            best = sorted(fused, key=lambda uid: (fused[uid]["score"], fused[uid]["similarity"] or -2), reverse=True)[:limit]
            if not best:
                return []
            found = tx.run(
                """MATCH (d:Document {user: $user})-[:PASSAGE]->(p:Passage) WHERE p.uid IN $uids
                   RETURN p.uid AS chunk_id, p.page AS page, p.content AS content, d.name AS name, d.title AS title,
                          d.doc_type AS doc_type, d.financial_year AS financial_year, d.issuer AS issuer""",
                uids=best,
            )
        passages = {row["chunk_id"]: row for row in found}
        return [{**fused[uid], **passages[uid]} for uid in best if uid in passages]

class SpendingRepository(Repository):
    """Money out across every visible bank and card statement, grouped by who it went to.

    A transaction listed in two overlapping statements counts once (same counterparty,
    date, description, and amount).
    """

    SPENT = """MATCH (d:Document {user: $user, hidden: false})-[:DETAILS]->(:Details)-[:TRANSACTIONS]->(t:Fact)-[:WITH]->(c:Counterparty)
        WHERE $year IS NULL OR d.financial_year = $year
        WITH c, d, t, CASE WHEN t:CardTransaction THEN CASE WHEN t.kind = 'credit' THEN null ELSE t.amount END
                           ELSE t.debit END AS spent
        WHERE spent > 0
        WITH c, t.date AS date, t.description AS description, spent, collect(d.name)[0] AS document"""

    def recurring(self, financial_year: str | None, limit: int) -> list[Row]:
        """Counterparties paid more than once, the most spent on first."""
        return self.graph.run(
            f"""{self.SPENT}
                WITH c, count(*) AS times, sum(spent) AS total, max(spent) AS largest, min(date) AS first, max(date) AS last,
                     collect(DISTINCT substring(date, 0, 7)) AS months, collect(DISTINCT document) AS documents
                WHERE times >= 2
                RETURN c.name AS counterparty, times, size(months) AS months, round(total, 2) AS total,
                       largest, first, last, documents
                ORDER BY total DESC LIMIT $limit""",
            year=financial_year, limit=limit,
        )

    def largest(self, financial_year: str | None, limit: int) -> list[Row]:
        """Single payments, the largest first."""
        return self.graph.run(
            f"""{self.SPENT}
                RETURN c.name AS counterparty, date, description, spent AS amount, document
                ORDER BY amount DESC LIMIT $limit""",
            year=financial_year, limit=limit,
        )
