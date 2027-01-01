"""The Neo4j graph: connections, constraints and indexes, and who has data in it.

Neo4j Community holds one database, so every node carries the ``user`` it belongs to
and every query names it: ``Graph.run`` passes the current person as ``$user``, and
each repository query matches on it. A ``(:User {id})`` node marks who has data here
and holds their settings (the public base URL, counters).
"""

import logging
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from neo4j import GraphDatabase, ManagedTransaction, Record
from neo4j.exceptions import ServiceUnavailable
from neo4j.time import Date, DateTime

from app.core import tenancy

logger = logging.getLogger(__name__)

Row = dict[str, Any]

# Uniqueness per person (Community has no node keys, but composite uniqueness works).
CONSTRAINTS = (
    "CREATE CONSTRAINT user_id IF NOT EXISTS FOR (u:User) REQUIRE u.id IS UNIQUE",
    "CREATE CONSTRAINT document_name IF NOT EXISTS FOR (d:Document) REQUIRE (d.user, d.name) IS UNIQUE",
    "CREATE CONSTRAINT document_id IF NOT EXISTS FOR (d:Document) REQUIRE d.document_id IS UNIQUE",
    "CREATE CONSTRAINT fact_uid IF NOT EXISTS FOR (f:Fact) REQUIRE f.uid IS UNIQUE",
    "CREATE CONSTRAINT organization_key IF NOT EXISTS FOR (o:Organization) REQUIRE (o.user, o.key) IS UNIQUE",
    "CREATE CONSTRAINT counterparty_key IF NOT EXISTS FOR (c:Counterparty) REQUIRE (c.user, c.key) IS UNIQUE",
    "CREATE CONSTRAINT financial_year IF NOT EXISTS FOR (y:FinancialYear) REQUIRE (y.user, y.name) IS UNIQUE",
    "CREATE CONSTRAINT lab_test_key IF NOT EXISTS FOR (t:LabTest) REQUIRE (t.user, t.test_key) IS UNIQUE",
    "CREATE CONSTRAINT password_id IF NOT EXISTS FOR (p:SavedPassword) REQUIRE (p.user, p.password_id) IS UNIQUE",
    "CREATE CONSTRAINT connection_kind IF NOT EXISTS FOR (c:Connection) REQUIRE (c.user, c.kind) IS UNIQUE",
    "CREATE CONSTRAINT import_job IF NOT EXISTS FOR (j:ImportJob) REQUIRE j.job_id IS UNIQUE",
    "CREATE CONSTRAINT import_item IF NOT EXISTS FOR (i:ImportItem) REQUIRE (i.job_id, i.position) IS UNIQUE",
)
INDEXES = (
    "CREATE INDEX document_sha IF NOT EXISTS FOR (d:Document) ON (d.user, d.content_sha256)",
    "CREATE INDEX document_source IF NOT EXISTS FOR (d:Document) ON (d.user, d.source_sha256)",
    "CREATE INDEX document_fingerprint IF NOT EXISTS FOR (d:Document) ON (d.user, d.text_fingerprint)",
    "CREATE INDEX fact_document IF NOT EXISTS FOR (f:Fact) ON (f.document_id)",
    "CREATE INDEX page_document IF NOT EXISTS FOR (p:Page) ON (p.document_id)",
    "CREATE INDEX passage_document IF NOT EXISTS FOR (p:Passage) ON (p.document_id)",
    "CREATE INDEX import_item_source IF NOT EXISTS FOR (i:ImportItem) ON (i.user, i.source, i.source_id)",
    # Weighted full-text search: names and titles (a), type, summary and tags (b), page text (d).
    """CREATE FULLTEXT INDEX document_text IF NOT EXISTS FOR (d:Document) ON EACH [d.search_a, d.search_b, d.search_d]
       OPTIONS {indexConfig: {`fulltext.analyzer`: 'english'}}""",
    """CREATE FULLTEXT INDEX passage_text IF NOT EXISTS FOR (p:Passage) ON EACH [p.content]
       OPTIONS {indexConfig: {`fulltext.analyzer`: 'english'}}""",
)
VECTOR_INDEX = "passage_embedding"


def plain(value: Any) -> Any:
    """A Neo4j value as JSON-ready Python: temporal values as ISO text, containers recursively."""
    if isinstance(value, (DateTime, Date)):
        return value.to_native().isoformat()
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    return value


def rows(records: list[Record]) -> list[Row]:
    return [{key: plain(value) for key, value in record.items()} for record in records]


class Graph:
    """Run Cypher as the current person, one transaction at a time."""

    def __init__(self, url: str, password: str, embedding_dimensions: int, user: str = "lunalexia") -> None:
        # Missing-property warnings are expected: optional fields are simply absent on a node.
        self.driver = GraphDatabase.driver(url, auth=(user, password), notifications_min_severity="OFF")
        self.embedding_dimensions = embedding_dimensions
        self.tenants = Tenants(self)

    def initialize(self) -> None:
        """Create constraints and indexes, sizing the passage vector index for the embedding model.

        Embeddings are derived data: when the model's dimensions change, every passage is
        deleted with the old index and the background indexer embeds every document again.
        """
        self.wait()
        with self.driver.session() as session:
            for statement in (*CONSTRAINTS, *INDEXES):
                session.run(statement).consume()
            found = session.run(
                "SHOW VECTOR INDEXES YIELD name, options WHERE name = $name "
                "RETURN options.indexConfig.`vector.dimensions` AS dimensions",
                name=VECTOR_INDEX,
            ).single()
            if found is not None and found["dimensions"] != self.embedding_dimensions:
                logger.warning("Embedding size changed to %d; dropping every passage.", self.embedding_dimensions)
                session.run(f"DROP INDEX {VECTOR_INDEX}").consume()
                session.run("MATCH (p:Passage) CALL { WITH p DETACH DELETE p } IN TRANSACTIONS OF 1000 ROWS").consume()
            session.run(
                f"""CREATE VECTOR INDEX {VECTOR_INDEX} IF NOT EXISTS FOR (p:Passage) ON p.embedding
                    OPTIONS {{indexConfig: {{`vector.dimensions`: $dimensions, `vector.similarity_function`: 'cosine'}}}}""",
                dimensions=self.embedding_dimensions,
            ).consume()
            session.run("CALL db.awaitIndexes(300)").consume()

    def wait(self, seconds: float = 180) -> None:
        """Wait for the graph to accept connections: it starts beside the backend and takes a while."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                self.driver.verify_connectivity()
                return
            except ServiceUnavailable:
                if time.monotonic() > deadline:
                    raise
                logger.info("Waiting for the graph database to start")
                time.sleep(3)

    def close(self) -> None:
        self.driver.close()

    @contextmanager
    def transaction(self) -> Iterator["Transaction"]:
        """One write transaction for the current person; it commits when the block succeeds."""
        user_id = tenancy.current()
        self.tenants.ensure(user_id)
        with self.driver.session() as session, session.begin_transaction() as tx:
            yield Transaction(tx, user_id)
            tx.commit()

    def run(self, query: str, /, **params: Any) -> list[Row]:
        """Run one query for the current person in its own transaction."""
        with self.transaction() as tx:
            return tx.run(query, **params)

    def read(self, query: str, /, **params: Any) -> list[Row]:
        """Run one read-only query; the server refuses any write in it."""
        user_id = tenancy.current()
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(lambda tx: rows(list(tx.run(query, {**params, "user": user_id}))))


class Transaction:
    """A transaction that passes the person it acts for as ``$user`` to every query."""

    def __init__(self, tx: ManagedTransaction, user_id: str) -> None:
        self.tx = tx
        self.user_id = user_id

    def run(self, query: str, /, **params: Any) -> list[Row]:
        return rows(list(self.tx.run(query, {**params, "user": self.user_id})))

    def one(self, query: str, /, **params: Any) -> Row | None:
        found = self.run(query, **params)
        return found[0] if found else None


class Tenants:
    """Each person's ``(:User)`` node, made the first time they are seen in this process."""

    def __init__(self, graph: Graph) -> None:
        self.graph = graph
        # Fills a new person's defaults (public URL); runs acting as that person.
        self.after_create: Callable[[], None] | None = None
        self._ready: set[str] = set()
        self._creating: set[str] = set()
        self._lock = threading.RLock()

    def ensure(self, user_id: str) -> None:
        if user_id in self._ready:
            return
        with self._lock:
            # The creator's own queries arrive here while it fills in the defaults.
            if user_id in self._ready or user_id in self._creating:
                return
            self._creating.add(user_id)
            try:
                with self.graph.driver.session() as session:
                    session.run("MERGE (u:User {id: $id}) ON CREATE SET u.created_at = datetime()", id=user_id).consume()
                if self.after_create is not None:
                    with tenancy.acting_as(user_id):
                        self.after_create()
                self._ready.add(user_id)
            finally:
                self._creating.discard(user_id)

    def remove(self, user_id: str) -> None:
        """Delete everything a person has in the graph for good; repeating this is harmless."""
        tenancy.forbid(user_id)
        with self._lock, self.graph.driver.session() as session:
            session.run(
                "MATCH (n {user: $id}) CALL { WITH n DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS", id=user_id
            ).consume()
            session.run("MATCH (u:User {id: $id}) DETACH DELETE u", id=user_id).consume()
            self._ready.discard(user_id)

    def users(self) -> list[str]:
        """Everyone with data here, the owner first."""
        with self.graph.driver.session() as session:
            found = [record["id"] for record in session.run("MATCH (u:User) RETURN u.id AS id ORDER BY id")]
        return sorted(filter(tenancy.is_valid, found), key=lambda user_id: user_id != tenancy.OWNER)

    def owner_of_document(self, document_id: str) -> str | None:
        """Who holds a document, for public links, which name no user."""
        with self.graph.driver.session() as session:
            found = session.run(
                "MATCH (d:Document {document_id: $id}) RETURN d.user AS user", id=document_id
            ).single()
        return found["user"] if found else None


def remove_folder(root: Path, user_id: str) -> None:
    """Delete a person's vault folder for good; repeating this is harmless."""
    tenancy.forbid(user_id)
    folder = root / tenancy.space_name(user_id)
    if folder.exists():
        shutil.rmtree(folder)
