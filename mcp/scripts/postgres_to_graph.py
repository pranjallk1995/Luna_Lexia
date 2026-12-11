"""Copy Luna Lexia 2.x's PostgreSQL data into the Neo4j graph, once, when upgrading to 3.0.

usage (in a container on luna_sentia_network, with psycopg installed beside the app):
    POSTGRES_URL=postgresql://lunalexia:...@luna-sentia-db:5432/lunalexia \\
    GRAPH_URL=bolt://luna-sentia-graph:7687 GRAPH_PASSWORD=... python scripts/postgres_to_graph.py [--fresh]

Every person's schema (u_<id>) is copied through the same repositories the app writes
with, so each document's extracted details become facts. Document IDs (public links),
dates, hidden and favorite flags, the saved library order, saved passwords (still
encrypted), lab test explanations, Drive and Gmail connections, and import history are
kept. Passages whose embeddings were current are copied too, so nothing is embedded
again. PostgreSQL is only read. ``--fresh`` empties the graph first; without it, a person
who already has documents in the graph is skipped.
"""

import argparse
import json
import os
import sys

import psycopg
from psycopg.rows import dict_row

from app.core import tenancy
from app.core.models import DocumentRecord
from app.data.graph import Graph
from app.data.repositories import ChunkRepository, DocumentRepository

# Lexia 2.x's passage fingerprint: passages whose source_md5 still matches were current.
OLD_FINGERPRINT = """md5(concat_ws(E'\\x1f', d.title, d.summary, d.doc_type, d.financial_year, d.issuer,
    d.document_date::text, d.extracted::text, array_to_string(d.page_texts, E'\\x1e')))"""
RECORD_FIELDS = [name for name in DocumentRecord.__dataclass_fields__]


def copy_user(pg: psycopg.Connection, graph: Graph, schema: str) -> dict[str, int]:
    user_id = schema.removeprefix(tenancy.SCHEMA_PREFIX)
    pg.execute(f'SET search_path = "{schema}", public')
    counts = dict.fromkeys(("documents", "passages", "passwords", "lab_tests", "jobs", "items"), 0)
    with tenancy.acting_as(user_id):
        graph.tenants.ensure(user_id)
        documents = DocumentRepository(graph)
        if graph.run("MATCH (d:Document {user: $user}) RETURN count(d) AS n")[0]["n"]:
            print(f"{schema}: already has documents in the graph, skipped (use --fresh)")
            return counts
        config = pg.execute("SELECT public_base_url FROM vault_config").fetchone()
        if config:
            graph.run("MATCH (u:User {id: $user}) SET u.public_base_url = $url", url=config["public_base_url"])
        for row in pg.execute(f"SELECT *, {OLD_FINGERPRINT} AS old_fingerprint FROM document_metadata d ORDER BY created_at"):
            # The node first, so the document keeps its ID, dates, and flags; upsert fills in the rest.
            graph.run(
                """CREATE (d:Document {user: $user, name: $name, document_id: $id, created_at: $created,
                                       hidden: $hidden, favorite: $favorite})""",
                name=row["name"], id=str(row["document_id"]), created=row["created_at"],
                hidden=row["hidden"], favorite=row["favorite"],
            )
            stored = documents.upsert(DocumentRecord(**{field: row.get(field) for field in RECORD_FIELDS}))
            fingerprint = graph.run(
                """MATCH (d:Document {user: $user, document_id: $id})
                   SET d.updated_at = $updated, d.showcase_rank = $rank RETURN d.content_md5 AS fingerprint""",
                id=stored["document_id"], updated=row["updated_at"], rank=row["showcase_rank"],
            )[0]["fingerprint"]
            counts["documents"] += 1
            chunks = pg.execute(
                """SELECT page, content, embedding_model, embedding::text AS embedding, source_md5
                   FROM document_chunks WHERE document_id = %s ORDER BY chunk_index""",
                (row["document_id"],),
            ).fetchall()
            models = {chunk["embedding_model"] for chunk in chunks}
            if chunks and len(models) == 1 and all(chunk["source_md5"] == row["old_fingerprint"] for chunk in chunks):
                ChunkRepository(graph).replace(
                    stored["document_id"], fingerprint, models.pop(),
                    [(c["page"], c["content"], json.loads(c["embedding"])) for c in chunks],
                )
                counts["passages"] += len(chunks)
        passwords = pg.execute("SELECT * FROM document_passwords ORDER BY password_id").fetchall()
        for password in passwords:
            graph.run(
                """CREATE (:SavedPassword {user: $user, password_id: $id, label: $label, doc_type: $doc_type,
                           encrypted_password: $secret, created_at: $created, last_worked_at: $worked,
                           times_worked: $times})""",
                id=password["password_id"], label=password["label"], doc_type=password["doc_type"],
                secret=password["encrypted_password"], created=password["created_at"],
                worked=password["last_worked_at"], times=password["times_worked"],
            )
        if passwords:
            graph.run("MATCH (u:User {id: $user}) SET u.last_password_id = $last", last=passwords[-1]["password_id"])
        counts["passwords"] = len(passwords)
        tests = pg.execute("SELECT * FROM lab_tests").fetchall()
        graph.run(
            """UNWIND $tests AS t MERGE (l:LabTest {user: $user, test_key: t.test_key})
               SET l.test_name = t.test_name, l.about = t.about, l.source = t.source, l.updated_at = t.updated_at""",
            tests=tests,
        )
        counts["lab_tests"] = len(tests)
        for kind in ("drive", "gmail"):
            connection = pg.execute(f"SELECT * FROM {kind}_connection").fetchone()
            if connection:
                graph.run(
                    """CREATE (:Connection {user: $user, kind: $kind, email: $email, encrypted_refresh_token: $token,
                               connected_at: $at})""",
                    kind=kind, email=connection["email"], token=connection["encrypted_refresh_token"],
                    at=connection["connected_at"],
                )
        for job in pg.execute("SELECT * FROM import_jobs ORDER BY created_at").fetchall():
            items = pg.execute("SELECT * FROM import_items WHERE job_id = %s ORDER BY item_id", (job["job_id"],)).fetchall()
            graph.run(
                """CREATE (j:ImportJob {user: $user, job_id: $id, kind: $job.kind, source: $job.source, status: $job.status,
                           total: $job.total, error: $job.error, created_at: $job.created_at, started_at: $job.started_at,
                           finished_at: $job.finished_at, current_item: $job.current_item,
                           current_started_at: $job.current_started_at, request: $request, item_count: size($items)})
                   WITH j UNWIND range(0, size($items) - 1) AS index
                   WITH j, index, $items[index] AS item
                   CREATE (j)-[:ITEM]->(i:ImportItem {user: $user, job_id: $id, seq: index + 1})
                   SET i += item""",
                id=str(job["job_id"]), job={key: value for key, value in job.items() if key not in ("job_id", "request")},
                request=json.dumps(job["request"]) if job["request"] is not None else None,
                items=[{key: value for key, value in item.items() if key not in ("item_id", "job_id")} for item in items],
            )
            counts["jobs"] += 1
            counts["items"] += len(items)
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fresh", action="store_true", help="empty the graph before copying")
    options = parser.parse_args()
    graph = Graph(
        os.environ["GRAPH_URL"],
        os.environ["GRAPH_PASSWORD"],
        int(os.getenv("EMBEDDING_DIMENSIONS", "1024")),
        os.getenv("GRAPH_USER", "lunalexia"),
    )
    if options.fresh:
        with graph.driver.session() as session:
            session.run("MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 1000 ROWS").consume()
    graph.initialize()
    with psycopg.connect(os.environ["POSTGRES_URL"], row_factory=dict_row) as pg:
        schemas = [
            row["nspname"]
            for row in pg.execute(
                "SELECT nspname FROM pg_namespace WHERE starts_with(nspname, %s) ORDER BY nspname", (tenancy.SCHEMA_PREFIX,)
            )
        ]
        for schema in schemas:
            print(schema, copy_user(pg, graph, schema), flush=True)
    graph.close()


if __name__ == "__main__":
    sys.exit(main())
