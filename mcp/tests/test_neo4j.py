"""Lexia's graph queries against a real Neo4j, so the Cypher itself is tested and not a stand-in for it.

They run when TEST_NEO4J_URL (bolt://host:7687) and TEST_NEO4J_PASSWORD (for the user neo4j) name a throwaway
Neo4j 5 Community, and are skipped otherwise. Luna Sentia's sonar/coverage.sh and CI start one for them. Every test
empties the graph first, so they refuse a graph holding nodes that these tests did not make: never point them at
one with data in it.
"""

import os
import shutil
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace

from neo4j.time import Date, DateTime

from app.core import tenancy
from app.core.models import DocumentRecord
from app.core.schemas import KeyFacts
from app.data import facts as fact_graph
from app.data.graph import Graph, plain, remove_folder
from app.data.repositories import (
    ChunkRepository,
    DocumentRepository,
    ImportRepository,
    LabTestRepository,
    PasswordRepository,
    PublicURLRepository,
    SpendingRepository,
)

URL = os.environ.get("TEST_NEO4J_URL")
PASSWORD = os.environ.get("TEST_NEO4J_PASSWORD", "")
DIMENSIONS = 4
# Marks a graph as these tests' own; a graph with other nodes and no marker is never emptied.
MARKER = "LexiaTestGraph"
MODEL = "test-embedder"
STATEMENT = {
    "bank_name": "HDFC Bank",
    "account_holder": "Asha Rao",
    "transactions": [
        {"date": "2025-04-02", "description": "UPI/Swiggy/food order", "debit": 250.0},
        {"date": "2025-05-03", "description": "UPI/Swiggy/food order", "debit": 300.5},
        {"date": "2025-05-04", "description": "NEFT/Green Acres Landlord/rent", "debit": 20000.0},
        {"date": "2025-05-05", "description": "Salary credit", "credit": 90000.0},
    ],
}


def record(name: str, **changes) -> DocumentRecord:
    values = {
        "name": name, "size_bytes": 2048, "content_sha256": f"sha-{name}", "file_format": "pdf", "page_count": 2,
        "doc_type": "bank_statement", "title": f"Statement {name}", "summary": "April and May at HDFC Bank",
        "tags": ["bank", "2025"], "confidence": 0.9, "extracted": STATEMENT, "extraction_error": None,
        "review_flags": [], "financial_year": "FY2025-26", "document_date": date(2025, 5, 31),
        "issuer": "HDFC Bank Ltd.", "primary_amount": 1234.5, "page_texts": ["Opening balance", "Closing balance"],
        "parser": "pymupdf", "analysis_model": "vision", "schema_version": 3,
    }
    return DocumentRecord(**{**values, **changes})


@unittest.skipUnless(URL, "No Neo4j to test against: set TEST_NEO4J_URL and TEST_NEO4J_PASSWORD")
class GraphTestCase(unittest.TestCase):
    graph: Graph

    @classmethod
    def setUpClass(cls) -> None:
        cls.graph = Graph(URL, PASSWORD, DIMENSIONS, user="neo4j")
        cls.graph.wait(60)
        with cls.graph.driver.session() as session:
            others = session.run(f"MATCH (n) WHERE NOT n:{MARKER} RETURN count(n) AS n").single()["n"]
            marked = session.run(f"MATCH (m:{MARKER}) RETURN count(m) AS n").single()["n"]
        if others and not marked:
            raise RuntimeError(f"{URL} holds a graph these tests did not make; they empty it, so they will not run.")
        cls.graph.initialize()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.graph.close()

    def setUp(self) -> None:
        with self.graph.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
            session.run(f"CREATE (:{MARKER})").consume()
        self.graph.tenants._ready.clear()
        self.graph.tenants.after_create = None
        self.documents = DocumentRepository(self.graph)


class GraphTests(GraphTestCase):
    def test_runs_and_reads_name_the_current_person(self) -> None:
        self.graph.run("CREATE (:Note {user: $user, text: 'mine'})")
        with tenancy.acting_as("guest"):
            self.graph.run("CREATE (:Note {user: $user, text: 'theirs'})")
            self.assertEqual(self.graph.read("MATCH (n:Note {user: $user}) RETURN n.text AS text"), [{"text": "theirs"}])
        self.assertEqual(self.graph.read("MATCH (n:Note {user: $user}) RETURN n.text AS text"), [{"text": "mine"}])

    def test_a_read_refuses_to_write(self) -> None:
        with self.assertRaises(Exception):
            self.graph.read("CREATE (:Note {user: $user})")

    def test_a_failed_transaction_leaves_nothing(self) -> None:
        with self.assertRaises(ZeroDivisionError), self.graph.transaction() as tx:
            tx.run("CREATE (:Note {user: $user})")
            raise ZeroDivisionError
        self.assertEqual(self.graph.run("MATCH (n:Note) RETURN count(n) AS n"), [{"n": 0}])

    def test_one_is_the_first_row_or_none(self) -> None:
        with self.graph.transaction() as tx:
            self.assertEqual(tx.one("RETURN $user AS user"), {"user": tenancy.OWNER})
            self.assertIsNone(tx.one("MATCH (n:Nothing) RETURN n"))

    def test_temporal_values_come_back_as_iso_text(self) -> None:
        self.assertEqual(plain([Date(2025, 5, 31), {"at": DateTime(2025, 5, 31, 8, 30)}, 3]),
                         ["2025-05-31", {"at": "2025-05-31T08:30:00"}, 3])
        found = self.graph.run("RETURN date('2025-05-31') AS day")
        self.assertEqual(found, [{"day": "2025-05-31"}])

    def test_a_new_person_is_made_once_with_their_defaults(self) -> None:
        made: list[str] = []
        self.graph.tenants.after_create = lambda: made.append(tenancy.current())
        with tenancy.acting_as("newcomer"):
            self.graph.run("RETURN 1 AS one")
            self.graph.run("RETURN 1 AS one")
        self.assertEqual(made, ["newcomer"])
        self.assertEqual(self.graph.tenants.users(), ["newcomer"])

    def test_everyone_is_listed_the_owner_first(self) -> None:
        for user_id in ("zed", "amy"):
            with tenancy.acting_as(user_id):
                self.graph.run("RETURN 1 AS one")
        self.graph.run("RETURN 1 AS one")
        with self.graph.driver.session() as session:
            session.run("CREATE (:User {id: 'Not Valid'})").consume()
        self.assertEqual(self.graph.tenants.users(), [tenancy.OWNER, "amy", "zed"])

    def test_removing_a_person_deletes_all_of_theirs(self) -> None:
        with tenancy.acting_as("leaving"):
            self.documents.upsert(record("theirs.pdf"))
        self.documents.upsert(record("mine.pdf"))
        try:
            self.graph.tenants.remove("leaving")
            self.graph.tenants.remove("leaving")
            with self.graph.driver.session() as session:
                left = session.run("MATCH (n {user: 'leaving'}) RETURN count(n) AS n").single()["n"]
            self.assertEqual(left, 0)
            self.assertNotIn("leaving", self.graph.tenants.users())
            self.assertIsNotNone(self.documents.get("mine.pdf"))
        finally:
            tenancy._removed.discard("leaving")

    def test_a_removed_persons_folder_goes_too(self) -> None:
        root = Path(tempfile.mkdtemp())
        try:
            (root / tenancy.space_name("leaving")).mkdir()
            remove_folder(root, "leaving")
            remove_folder(root, "leaving")
            self.assertFalse((root / tenancy.space_name("leaving")).exists())
        finally:
            tenancy._removed.discard("leaving")
            shutil.rmtree(root)

    def test_a_new_embedding_size_drops_the_old_passages(self) -> None:
        stored = self.documents.upsert(record("a.pdf"))
        ChunkRepository(self.graph).replace(stored["document_id"], "f", MODEL, [(1, "text", [0.1, 0.2, 0.3, 0.4])])
        resized = Graph(URL, PASSWORD, DIMENSIONS + 2, user="neo4j")
        try:
            resized.initialize()
            self.assertEqual(self.graph.run("MATCH (p:Passage) RETURN count(p) AS n"), [{"n": 0}])
        finally:
            resized.close()
            self.graph.initialize()


class DocumentTests(GraphTestCase):
    def test_a_document_is_stored_with_its_pages_details_and_links(self) -> None:
        PublicURLRepository(self.graph).replace("https://lexia.example")
        stored = self.documents.upsert(record("april.pdf"))
        self.assertEqual(stored["name"], "april.pdf")
        self.assertEqual(stored["extracted"], STATEMENT)
        self.assertEqual(stored["document_date"], "2025-05-31")
        self.assertEqual(stored["public_url"], f"https://lexia.example/api/public/documents/{stored['document_id']}")
        self.assertFalse(stored["hidden"] or stored["favorite"])
        self.assertEqual(self.documents.pages("april.pdf"), ["Opening balance", "Closing balance"])
        self.assertIsNone(self.documents.pages("april.pdf", hidden=True))
        links = self.graph.run(
            """MATCH (d:Document {user: $user})-[:ISSUED_BY]->(o:Organization), (d)-[:IN_YEAR]->(y:FinancialYear)
               RETURN o.key AS key, o.name AS issuer, y.name AS year"""
        )
        self.assertEqual(links, [{"key": "hdfc bank", "issuer": "HDFC Bank Ltd.", "year": "FY2025-26"}])

    def test_storing_again_replaces_pages_and_details_and_keeps_the_id(self) -> None:
        first = self.documents.upsert(record("april.pdf"))
        again = self.documents.upsert(record("april.pdf", page_texts=["Only page"], extracted={"bank_name": "Axis"},
                                             issuer=None, financial_year=None))
        self.assertEqual(again["document_id"], first["document_id"])
        self.assertEqual(self.documents.pages("april.pdf"), ["Only page"])
        self.assertEqual(again["extracted"], {"bank_name": "Axis"})
        # Nothing points at the old issuer, year or counterparties any more.
        self.assertEqual(self.graph.run("MATCH (n:Organization|FinancialYear|Counterparty) RETURN count(n) AS n"), [{"n": 0}])

    def test_hidden_and_visible_documents_stay_apart(self) -> None:
        self.documents.upsert(record("open.pdf"))
        self.documents.upsert(record("secret.pdf", hidden=True))
        self.assertEqual([row["name"] for row in self.documents.list()], ["open.pdf"])
        self.assertEqual([row["name"] for row in self.documents.list(hidden=True)], ["secret.pdf"])
        self.assertEqual(len(self.documents.list(hidden=None)), 2)
        self.assertIsNone(self.documents.get("secret.pdf"))
        self.assertIsNotNone(self.documents.get("secret.pdf", hidden=None))
        self.assertTrue(self.documents.is_hidden("secret.pdf"))
        self.assertFalse(self.documents.is_hidden("open.pdf"))
        with self.assertRaises(FileNotFoundError):
            self.documents.is_hidden("missing.pdf")

    def test_listings_filter_by_type_and_year(self) -> None:
        self.documents.upsert(record("bank.pdf"))
        self.documents.upsert(record("labs.pdf", doc_type="health_report", financial_year="FY2024-25",
                                     extracted={"results": [{"test_name": "Haemoglobin", "value": "13.5"}]}))
        self.assertEqual([r["name"] for r in self.documents.list(doc_types=["health_report"])], ["labs.pdf"])
        self.assertEqual([r["name"] for r in self.documents.list(financial_year="FY2025-26")], ["bank.pdf"])
        self.assertEqual(self.documents.list(doc_types=["payslip"]), [])

    def test_copies_are_found_by_content_and_text_fingerprint(self) -> None:
        stored = self.documents.upsert(record("a.pdf", text_fingerprint="text-1"))
        self.documents.upsert(record("b.pdf", content_sha256="sha-hidden", hidden=True))
        self.assertEqual(self.documents.find_by_content("sha-a.pdf", False)["name"], "a.pdf")
        self.assertEqual(self.documents.find_visible_by_content("sha-a.pdf")["name"], "a.pdf")
        self.assertIsNone(self.documents.find_visible_by_content("sha-hidden"))
        self.documents.upsert(record("typed.pdf", source_sha256="sha-photo"))
        self.assertEqual(self.documents.find_visible_by_content("sha-photo")["source_sha256"], "sha-photo")
        self.assertEqual(self.documents.find_by_content("sha-hidden", True)["name"], "b.pdf")
        self.assertEqual(self.documents.find_by_fingerprint("text-1", False)["name"], "a.pdf")
        self.assertIsNone(self.documents.find_by_fingerprint("text-1", True))
        self.assertEqual(self.documents.user_of_document_id(stored["document_id"]), tenancy.OWNER)
        self.assertEqual(self.documents.name_for_document_id(stored["document_id"]), "a.pdf")
        self.assertIsNone(self.documents.name_for_document_id("no-such-id"))
        self.assertIsNone(self.documents.user_of_document_id("no-such-id"))

    def test_a_rename_keeps_everything_else_and_refuses_a_taken_name(self) -> None:
        stored = self.documents.upsert(record("old.pdf"))
        self.documents.upsert(record("taken.pdf"))
        renamed = self.documents.rename("old.pdf", "new.pdf")
        self.assertEqual((renamed["document_id"], renamed["extracted"]), (stored["document_id"], STATEMENT))
        self.assertIsNone(self.documents.get("old.pdf"))
        with self.assertRaises(FileExistsError):
            self.documents.rename("new.pdf", "taken.pdf")
        with self.assertRaises(FileNotFoundError):
            self.documents.rename("missing.pdf", "other.pdf")

    def test_metadata_edits_rewrite_details_and_key_facts(self) -> None:
        self.documents.upsert(record("a.pdf"))
        changed = self.documents.update_metadata(
            "a.pdf", "New title", "New summary", ["edited"], {"bank_name": "ICICI Bank"}, None, ["check"],
            KeyFacts(financial_year="FY2024-25", document_date=date(2024, 6, 1), issuer="ICICI Bank", amount=9.5),
        )
        self.assertEqual((changed["title"], changed["tags"], changed["issuer"], changed["primary_amount"]),
                         ("New title", ["edited"], "ICICI Bank", 9.5))
        self.assertEqual(changed["extracted"], {"bank_name": "ICICI Bank"})
        self.assertEqual(changed["review_flags"], ["check"])
        with self.assertRaises(FileNotFoundError):
            self.documents.update_metadata("missing.pdf", "t", "s", [], {}, None, [], KeyFacts())

    def test_delete_takes_the_document_its_parts_and_orphans(self) -> None:
        stored = self.documents.upsert(record("a.pdf"))
        ChunkRepository(self.graph).replace(stored["document_id"], "f", MODEL, [(1, "text", [1, 0, 0, 0])])
        self.documents.delete("a.pdf")
        self.documents.delete("a.pdf")
        left = self.graph.run("MATCH (n) WHERE n.user = $user RETURN labels(n)[0] AS label")
        self.assertEqual(left, [])

    def test_favorites_and_hiding_report_what_changed(self) -> None:
        self.documents.upsert(record("a.pdf"))
        self.documents.upsert(record("b.pdf"))
        self.assertEqual(self.documents.set_favorite(["a.pdf", "b.pdf"], True), ["a.pdf", "b.pdf"])
        self.assertEqual(self.documents.set_favorite(["a.pdf"], True), [])
        self.assertEqual(self.documents.set_favorite([], True), [])
        self.assertEqual(self.documents.set_hidden(["b.pdf"], True), ["b.pdf"])
        self.assertEqual(self.documents.set_hidden([], True), [])
        self.assertEqual([row["name"] for row in self.documents.list_favorites()], ["a.pdf"])

    def test_the_saved_order_ranks_listed_documents_and_new_ones_come_first(self) -> None:
        for name in ("a.pdf", "b.pdf", "c.pdf"):
            self.documents.upsert(record(name))
        self.documents.save_showcase_order(["b.pdf", "a.pdf"])
        self.assertEqual([row["name"] for row in self.documents.list()], ["c.pdf", "b.pdf", "a.pdf"])
        self.documents.insert_showcase_rank("c.pdf", 1)
        self.assertEqual([row["name"] for row in self.documents.list()], ["c.pdf", "b.pdf", "a.pdf"])
        ranks = {row["name"]: row["showcase_rank"] for row in self.documents.showcase_candidates(MODEL)}
        self.assertEqual(ranks, {"c.pdf": 1, "b.pdf": 2, "a.pdf": 3})
        self.assertEqual(self.documents.clear_showcase_order(), 3)

    def test_showcase_candidates_average_their_passage_embeddings(self) -> None:
        stored = self.documents.upsert(record("a.pdf"))
        self.documents.upsert(record("b.pdf"))
        ChunkRepository(self.graph).replace(stored["document_id"], "f", MODEL,
                                            [(1, "one", [1, 0, 0, 0]), (2, "two", [0, 1, 0, 0])])
        found = {row["name"]: row["embedding"] for row in self.documents.showcase_candidates(MODEL)}
        self.assertEqual(found, {"a.pdf": [0.5, 0.5, 0.0, 0.0], "b.pdf": None})

    def test_search_ranks_words_and_filters_by_tags(self) -> None:
        self.documents.upsert(record("hdfc.pdf", page_texts=["closing balance for April"]))
        self.documents.upsert(record("labs.pdf", doc_type="health_report", tags=["health"], title="Blood test",
                                     summary="Haemoglobin and sugar", issuer="Thyrocare", extracted={},
                                     page_texts=["haemoglobin 13.5"]))
        self.documents.upsert(record("hidden.pdf", hidden=True, page_texts=["closing balance"]))
        total, page = self.documents.search("closing balance", [], False, None, None, 10, 0)
        self.assertEqual((total, [row["name"] for row in page]), (1, ["hdfc.pdf"]))
        total, page = self.documents.search("", ["health", "bank"], False, None, None, 10, 0)
        self.assertEqual(total, 2)
        total, page = self.documents.search("", ["health", "bank"], True, None, None, 10, 0)
        self.assertEqual(total, 0)
        total, page = self.documents.search("", [], False, ["health_report"], None, 10, 5)
        self.assertEqual((total, page), (1, []))


class SettingsTests(GraphTestCase):
    def test_the_public_url_is_seeded_once_and_replaced(self) -> None:
        urls = PublicURLRepository(self.graph)
        self.assertEqual(urls.get(), "")
        self.assertEqual(urls.seed(""), "")
        self.assertEqual(urls.seed("https://first.example"), "https://first.example")
        self.assertEqual(urls.seed("https://second.example"), "https://first.example")
        self.documents.upsert(record("a.pdf"))
        self.assertEqual(urls.replace("https://third.example"), 1)
        self.assertEqual(urls.get(), "https://third.example")

    def test_saved_passwords_are_listed_without_their_secret(self) -> None:
        passwords = PasswordRepository(self.graph)
        first = passwords.add("HDFC", "bank_statement", "secret-1")
        second = passwords.add("Aadhaar", None, "secret-2")
        self.assertEqual((first["password_id"], second["password_id"]), (1, 2))
        self.assertNotIn("encrypted_password", passwords.listing()[0])
        self.assertEqual([row["label"] for row in passwords.listing()], ["Aadhaar", "HDFC"])
        passwords.worked(1)
        self.assertEqual([row["password_id"] for row in passwords.to_try()], [1, 2])
        self.assertEqual(passwords.secret(2)["encrypted_password"], "secret-2")
        self.assertIsNone(passwords.secret(9))
        passwords.update(2, "UIDAI", "id_card", None)
        self.assertEqual(passwords.secret(2)["encrypted_password"], "secret-2")
        self.assertEqual(passwords.update(2, "UIDAI", None, "secret-3")["label"], "UIDAI")
        self.assertEqual(passwords.secret(2)["encrypted_password"], "secret-3")
        self.assertIsNone(passwords.update(9, "x", None, None))
        self.assertTrue(passwords.delete(1))
        self.assertFalse(passwords.delete(1))

    def test_lab_tests_keep_an_assistants_explanation_over_the_models(self) -> None:
        tests = LabTestRepository(self.graph)
        self.assertEqual(tests.save([], "model"), 0)
        self.assertEqual(tests.known([]), set())
        self.assertEqual(tests.save([("hb", "Haemoglobin", "Carries oxygen")], "model"), 1)
        self.assertEqual(tests.save([("hb", "Haemoglobin", "Changed by the model")], "model"), 0)
        self.assertEqual(tests.save([("hb", "Haemoglobin", "Oxygen in red cells"), ("tsh", "TSH", "Thyroid")], "assistant"), 2)
        self.assertEqual([(row["test_key"], row["about"]) for row in tests.all()],
                         [("hb", "Oxygen in red cells"), ("tsh", "Thyroid")])
        self.assertEqual(tests.known(["hb", "ldl"]), {"hb"})

    def test_a_lab_result_points_at_its_test(self) -> None:
        self.documents.upsert(record("labs.pdf", doc_type="health_report",
                                     extracted={"results": [{"test_name": "Haemoglobin", "value": "13.5"}]}))
        found = self.graph.run("MATCH (:LabResult)-[:OF_TEST]->(t:LabTest {user: $user}) RETURN t.test_name AS name")
        self.assertEqual(found, [{"name": "Haemoglobin"}])


class ImportTests(GraphTestCase):
    def test_connections_are_saved_and_removed(self) -> None:
        imports = ImportRepository(self.graph)
        self.assertIsNone(imports.drive_connection())
        imports.save_drive_connection("me@example.com", "token-1")
        imports.save_gmail_connection("me@example.com", "token-2")
        imports.save_drive_connection("other@example.com", "token-3")
        self.assertEqual(imports.drive_connection()["email"], "other@example.com")
        self.assertEqual(imports.gmail_connection()["encrypted_refresh_token"], "token-2")
        imports.delete_drive_connection()
        imports.delete_gmail_connection()
        self.assertIsNone(imports.gmail_connection())

    def test_a_job_counts_its_items_by_outcome(self) -> None:
        imports = ImportRepository(self.graph)
        job = imports.create_job("drive", "Folder", {"folder": "abc"})["job_id"]
        self.assertEqual(imports.job_request(job), {"folder": "abc"})
        self.assertIsNone(imports.job_request("no-such-job"))
        self.assertEqual(imports.unfinished_jobs(), [job])
        imports.update_job(job, status="running", started=True, total=3, current_item="a.pdf", request={"folder": "x"})
        imports.record_item(job, {"source": "drive", "source_id": "1", "content_md5": "m1", "name": "a.pdf",
                                  "outcome": "imported", "document_name": "a.pdf", "position": 0})
        imports.record_item(job, {"source": "drive", "source_id": "1", "name": "a.pdf", "outcome": "imported",
                                  "position": 0})
        imports.record_item(job, {"source": "drive", "source_id": "2", "name": "b.pdf", "outcome": "failed",
                                  "error": "unreadable", "position": 1})
        self.assertTrue(imports.item_recorded(job, 0))
        self.assertFalse(imports.item_recorded(job, 2))
        imports.update_job(job, status="done", finished=True, current_item=None)
        found = imports.job(job)
        self.assertEqual((found["status"], found["total"], found["processed"], found["outcomes"]),
                         ("done", 3, 2, {"imported": 1, "failed": 1}))
        self.assertIsNone(found["current_item"])
        self.assertEqual([item["name"] for item in imports.items(job)], ["a.pdf", "b.pdf"])
        self.assertEqual([row["job_id"] for row in imports.jobs(5)], [job])
        self.assertIsNone(imports.job("no-such-job"))
        self.assertEqual(imports.unfinished_jobs(), [])
        with self.assertRaises(ValueError):
            imports.update_job(job, **{"status = 'x', j.kind": "y"})

    def test_an_imported_file_version_is_known_again(self) -> None:
        imports = ImportRepository(self.graph)
        job = imports.create_job("gmail", "Inbox", {})["job_id"]
        imports.record_item(job, {"source": "gmail", "source_id": "m1", "content_md5": "v1", "name": "bill.pdf",
                                  "outcome": "imported", "document_name": "bill.pdf"})
        self.assertEqual(imports.already_imported("gmail", "m1", "v1")["document_name"], "bill.pdf")
        self.assertEqual(imports.already_imported("gmail", "m1", None)["name"], "bill.pdf")
        self.assertIsNone(imports.already_imported("gmail", "m1", "v2"))
        self.assertIsNone(imports.already_imported("drive", "m1", None))


class PassageTests(GraphTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.chunks = ChunkRepository(self.graph)

    def stored(self, name: str, **changes) -> dict:
        document = self.documents.upsert(record(name, **changes))
        fingerprint = self.graph.run("MATCH (d:Document {user: $user, name: $name}) RETURN d.content_md5 AS f",
                                     name=name)[0]["f"]
        return {**document, "fingerprint": fingerprint}

    def test_documents_wait_for_passages_until_their_current_content_has_them(self) -> None:
        document = self.stored("a.pdf")
        pending = self.chunks.pending(MODEL, 10)
        self.assertEqual([row["name"] for row in pending], ["a.pdf"])
        self.assertEqual(pending[0]["page_texts"], ["Opening balance", "Closing balance"])
        self.assertEqual(pending[0]["extracted"], STATEMENT)
        self.chunks.replace(document["document_id"], document["fingerprint"], MODEL, [(1, "text", [1, 0, 0, 0])])
        self.assertEqual(self.chunks.pending(MODEL, 10), [])
        self.assertEqual(self.chunks.status(MODEL), {"documents": 1, "indexed": 1, "chunks": 1})
        self.chunks.replace(document["document_id"], document["fingerprint"], MODEL, [])
        self.assertEqual(self.chunks.status(MODEL)["chunks"], 0)

    def test_forgetting_passages_by_name_or_all(self) -> None:
        for name in ("a.pdf", "b.pdf"):
            document = self.stored(name)
            self.chunks.replace(document["document_id"], document["fingerprint"], MODEL,
                                [(1, "one", [1, 0, 0, 0]), (2, "two", [0, 1, 0, 0])])
        self.assertEqual(self.chunks.forget(["a.pdf"]), 2)
        self.assertEqual(self.chunks.forget(), 2)

    def test_search_fuses_meaning_and_words_over_visible_passages(self) -> None:
        rent = self.stored("rent.pdf", title="Rent receipt")
        food = self.stored("food.pdf", doc_type="other", financial_year="FY2024-25")
        secret = self.stored("secret.pdf", hidden=True)
        self.chunks.replace(rent["document_id"], rent["fingerprint"], MODEL, [(1, "rent paid to the landlord", [1, 0, 0, 0])])
        self.chunks.replace(food["document_id"], food["fingerprint"], MODEL, [(2, "food delivered at home", [0, 1, 0, 0])])
        self.chunks.replace(secret["document_id"], secret["fingerprint"], MODEL, [(1, "rent in secret", [1, 0, 0, 0])])
        both = self.chunks.search([0.9, 0.1, 0, 0], "rent landlord", MODEL, None, None, 5, 5, 60)
        self.assertEqual([hit["name"] for hit in both], ["rent.pdf", "food.pdf"])
        self.assertEqual((both[0]["semantic_rank"], both[0]["keyword_rank"], both[0]["page"]), (1, 1, 1))
        self.assertGreater(both[0]["similarity"], 0.9)
        words = self.chunks.search(None, "food rent", MODEL, None, None, 5, 5, 60, any_word=True)
        self.assertEqual(sorted(hit["name"] for hit in words), ["food.pdf", "rent.pdf"])
        self.assertIsNone(words[0]["similarity"])
        filtered = self.chunks.search([0, 1, 0, 0], "", MODEL, ["other"], "FY2024-25", 5, 5, 60)
        self.assertEqual([hit["name"] for hit in filtered], ["food.pdf"])
        self.assertEqual(self.chunks.search(None, "   ", MODEL, None, None, 5, 5, 60), [])
        self.assertEqual(self.chunks.search(None, "nothing matches", MODEL, None, None, 5, 5, 60), [])


class SpendingTests(GraphTestCase):
    def test_payments_are_grouped_by_who_was_paid_and_counted_once(self) -> None:
        self.documents.upsert(record("april.pdf"))
        # An overlapping statement lists the same payments again.
        self.documents.upsert(record("overlap.pdf"))
        spending = SpendingRepository(self.graph)
        swiggy = fact_graph.counterparty("UPI/Swiggy/food order")[1]
        recurring = spending.recurring(None, 10)
        self.assertEqual([(row["counterparty"], row["times"], row["total"]) for row in recurring],
                         [(swiggy, 2, 550.5)])
        self.assertEqual(recurring[0]["months"], 2)
        largest = spending.largest(None, 2)
        self.assertEqual([row["amount"] for row in largest], [20000.0, 300.5])
        self.assertEqual(spending.largest("FY2020-21", 5), [])


class MigrationTests(GraphTestCase):
    """scripts/postgres_to_graph.py, which copied Lexia 2.x's Postgres into the graph, from rows like Postgres's."""

    def setUp(self) -> None:
        super().setUp()
        sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
        # The service's image has no Postgres driver; the script only names it to connect, which these tests do not.
        if "psycopg" not in sys.modules:
            try:
                import psycopg  # noqa: F401
            except ImportError:
                sys.modules["psycopg"] = SimpleNamespace(connect=None, Connection=object)
                sys.modules["psycopg.rows"] = SimpleNamespace(dict_row=None)
        import postgres_to_graph
        self.script = postgres_to_graph

    def test_a_persons_documents_passwords_tests_connections_and_jobs_are_copied(self) -> None:
        stored = record("april.pdf")
        row = {**{field: getattr(stored, field) for field in self.script.RECORD_FIELDS},
               "document_id": "11111111-2222-3333-4444-555555555555", "created_at": date(2025, 6, 1),
               "updated_at": date(2025, 6, 2), "favorite": True, "showcase_rank": 1, "old_fingerprint": "old"}
        tables = FakePostgres({
            "SELECT public_base_url": [{"public_base_url": "https://old.example"}],
            "SELECT *, ": [row],
            "SELECT page, content": [{"page": 1, "content": "text", "embedding_model": MODEL,
                                      "embedding": "[1, 0, 0, 0]", "source_md5": "old"}],
            "SELECT * FROM document_passwords": [{"password_id": 4, "label": "HDFC", "doc_type": None,
                                                  "encrypted_password": "s", "created_at": date(2025, 1, 1),
                                                  "last_worked_at": None, "times_worked": 0}],
            "SELECT * FROM lab_tests": [{"test_key": "hb", "test_name": "Haemoglobin", "about": "Oxygen",
                                         "source": "model", "updated_at": date(2025, 1, 1)}],
            "SELECT * FROM drive_connection": [{"email": "me@example.com", "encrypted_refresh_token": "t",
                                                "connected_at": date(2025, 1, 1)}],
            "SELECT * FROM gmail_connection": [],
            "SELECT * FROM import_jobs": [{"job_id": "job-1", "kind": "drive", "source": "Folder", "status": "done",
                                           "total": 1, "error": None, "created_at": date(2025, 1, 1),
                                           "started_at": None, "finished_at": None, "current_item": None,
                                           "current_started_at": None, "request": {"folder": "f"}}],
            "SELECT * FROM import_items": [{"item_id": 1, "job_id": "job-1", "source": "drive", "source_id": "1",
                                            "name": "april.pdf", "outcome": "imported"}],
        })
        counts = self.script.copy_user(tables, self.graph, "u_owner")
        self.assertEqual(counts, {"documents": 1, "passages": 1, "passwords": 1, "lab_tests": 1, "jobs": 1, "items": 1})
        copied = self.documents.get("april.pdf")
        self.assertEqual((copied["document_id"], copied["favorite"], copied["extracted"]),
                         (row["document_id"], True, STATEMENT))
        self.assertEqual(PublicURLRepository(self.graph).get(), "https://old.example")
        self.assertEqual(PasswordRepository(self.graph).add("next", None, "x")["password_id"], 5)
        self.assertEqual(ImportRepository(self.graph).job("job-1")["outcomes"], {"imported": 1})
        self.assertEqual(ChunkRepository(self.graph).status(MODEL)["indexed"], 1)
        self.assertEqual(self.script.copy_user(tables, self.graph, "u_owner"), dict.fromkeys(counts, 0))


class FakePostgres:
    """Answers each query with the rows of the first table whose SQL it starts with."""

    def __init__(self, tables: dict[str, list[dict]]) -> None:
        self.tables = tables

    def execute(self, sql: str, params: tuple = ()) -> SimpleNamespace:
        text = " ".join(sql.split())
        found = next((rows for start, rows in self.tables.items() if text.startswith(start)), [])
        return FakeCursor([dict(row) for row in found])


class FakeCursor(list):
    def fetchone(self) -> dict | None:
        return self[0] if self else None

    def fetchall(self) -> list[dict]:
        return list(self)


if __name__ == "__main__":
    unittest.main()
