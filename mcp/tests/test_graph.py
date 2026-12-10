"""The graph's pure parts: extracted details as facts and back, counterparties, and search queries."""

import unittest

from app.data import facts
from app.data.repositories import lucene_query, organization_key


class RecordingTransaction:
    """Answers READ_FACTS from the nodes and edges a FactTree would write."""

    def __init__(self, tree: facts.FactTree) -> None:
        self.tree = tree

    def run(self, query: str, **params):
        assert query == facts.READ_FACTS
        children = {node["uid"]: [] for node in self.tree.nodes}
        for edge in self.tree.edges:
            children[edge["from"]].append({"field": edge["field"], "position": edge["position"], "child": edge["to"]})
        return [
            {
                "document_id": self.tree.document_id,
                "uid": node["uid"],
                "root": "Details" in node["labels"],
                "props": node["props"],
                "children": children[node["uid"]],
            }
            for node in self.tree.nodes
        ]


class FactTreeTests(unittest.TestCase):
    STATEMENT = {
        "bank_name": "HDFC Bank",
        "account_number": None,
        "notes": ["one", "two"],
        "amounts": [1, 2.5],
        "nested": [[1, 2], [3]],
        "empty": [],
        "address": {"city": "Pune", "pin": None},
        "transactions": [
            {"date": "2025-04-03", "description": "UPI/DR/412345/SWIGGY/YESB", "debit": 450.0, "credit": None},
            {"date": "2025-05-03", "description": "NEFT CR SALARY ACME", "debit": None, "credit": 90000},
        ],
    }

    def test_details_come_back_exactly_with_order_and_nulls(self) -> None:
        tree = facts.FactTree("doc", "bank_statement", self.STATEMENT)
        rebuilt = facts.read(RecordingTransaction(tree), ["doc"])["doc"]
        self.assertEqual(rebuilt, {**self.STATEMENT, "amounts": [1.0, 2.5]})
        self.assertEqual(list(rebuilt), list(self.STATEMENT))

    def test_rows_take_their_schema_class_as_label_and_link_to_shared_nodes(self) -> None:
        tree = facts.FactTree("doc", "bank_statement", self.STATEMENT)
        labels = {tuple(node["labels"]) for node in tree.nodes}
        self.assertIn(("Fact", "Details", "BankStatement"), labels)
        self.assertIn(("Fact", "BankTransaction"), labels)
        self.assertEqual(
            {(edge["type"], edge["position"]) for edge in tree.edges},
            {("ADDRESS", None), ("TRANSACTIONS", 0), ("TRANSACTIONS", 1)},
        )
        self.assertEqual([party["name"] for party in tree.counterparties], ["Swiggy", "Salary Acme"])
        report = facts.FactTree("lab", "health_report", {"results": [{"test_name": "Red Blood Cells"}]})
        self.assertEqual(report.tests, [{"uid": "lab:1", "key": "redbloodcell", "name": "Red Blood Cells"}])

    def test_counterparty_drops_rails_and_reference_numbers(self) -> None:
        self.assertEqual(facts.counterparty("UPI/DR/998877/Swiggy/ybl")[0], "swiggy")
        self.assertEqual(facts.counterparty("POS 4111XXXX AMAZON PAY INDIA")[0], "amazon pay")
        self.assertIsNone(facts.counterparty("NEFT/12345"))
        self.assertIsNone(facts.counterparty(None))


class SearchQueryTests(unittest.TestCase):
    FIELDS = {"title": 4, "body": 1}

    def test_every_word_is_required_in_any_field(self) -> None:
        self.assertEqual(lucene_query("form 16", self.FIELDS), "+(title:form^4 body:form) +(title:16^4 body:16)")

    def test_phrases_exclusions_and_or(self) -> None:
        self.assertEqual(
            lucene_query('"closing balance" -draft', {"c": 1}), '+(c:"closing balance") -(c:draft)'
        )
        self.assertEqual(lucene_query("pan or aadhaar", {"c": 1}), "+((c:pan) OR (c:aadhaar))")

    def test_any_word_and_lucene_syntax_is_neutralized(self) -> None:
        self.assertEqual(lucene_query("tax? deducted", {"c": 1}, any_word=True), "(c:tax) (c:deducted)")
        self.assertEqual(lucene_query("AND OR: *", {"c": 1}), "+(c:and) +(c:or)")

    def test_organization_key_ignores_case_and_suffixes(self) -> None:
        self.assertEqual(organization_key("HDFC Bank Ltd."), "hdfc bank")
        self.assertEqual(organization_key("Acme Pvt. Limited"), "acme")


if __name__ == "__main__":
    unittest.main()
