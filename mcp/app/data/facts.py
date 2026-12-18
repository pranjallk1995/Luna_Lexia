"""A document's extracted details as a graph of facts, and back again.

The details of every document type are a tree: a map of fields whose values are text,
numbers, lists of them, nested maps, or lists of maps (rows such as bank transactions
or lab results). Each map becomes one node labelled ``Fact`` and its schema's class
(``BankStatement``, ``BankTransaction``, ``LabResult``) with its plain values as
properties; each nested map hangs off its parent by a relationship named after the
field (``TRANSACTIONS {field, position}``). ``_keys`` keeps a map's field order, so a
field the model left empty (null, which Neo4j does not store) reads back as None, and
``_json`` names the rare values a property cannot hold (lists of lists, lists with
nulls), kept as JSON text.

Rows also link to nodes shared across documents, which is what makes the graph worth
asking: every bank or card transaction ``-[:WITH]->`` a ``Counterparty`` (its
description without reference numbers and payment-rail noise), and every lab result
``-[:OF_TEST]->`` the person's ``LabTest`` (by ``test_key``), the node that also holds
what the test measures.
"""

import json
import math
import re
import types
import typing
from typing import Any

from pydantic import BaseModel

from app.core.schemas import DOCUMENT_TYPES, test_key

FIELD_TYPE = re.compile(r"^[A-Za-z_]\w*$", re.ASCII)
INTERNAL = {"user", "uid", "document_id", "_keys", "_json"}
TRANSACTIONS = {"BankTransaction", "CardTransaction"}
# Words in transaction descriptions that name the payment rail or direction, not who was paid.
RAIL_WORDS = {
    "upi", "neft", "imps", "rtgs", "ach", "nach", "ecs", "pos", "ecom", "atm", "dr", "cr", "debit", "credit",
    "to", "from", "by", "for", "the", "and", "transfer", "trf", "tfr", "ref", "txn", "payment", "paid",
    "mb", "ib", "inb", "net", "banking", "mobile", "p2a", "p2m", "via", "on", "at", "of", "no", "inr", "rs",
    "chq", "cheque", "card", "visa", "mastercard", "rupay", "int", "bil", "billpay", "autopay", "si",
    "pvt", "ltd", "private", "limited", "india", "com", "www", "http", "https", "yesb", "hdfc", "icic",
    "sbin", "utib", "kkbk", "barb", "punb", "ybl", "okaxis", "oksbi", "okhdfcbank", "okicici", "paytm",
}


def counterparty(description: str | None) -> tuple[str, str] | None:
    """The key and display name of who a transaction was with: "UPI/DR/4123/SWIGGY/YESB" is swiggy."""
    words = [
        word
        for word in re.findall(r"[a-z]+", (description or "").casefold())
        # Card numbers are masked as XXXX.
        if len(word) > 2 and word not in RAIL_WORDS and word.strip("x")
    ][:2]
    if not words:
        return None
    return " ".join(words), " ".join(word.capitalize() for word in words)


def _row_model(model: type[BaseModel] | None, field: str) -> type[BaseModel] | None:
    """The schema class of a nested map or row field, if the schema names one."""
    if model is None or field not in model.model_fields:
        return None
    pending = [model.model_fields[field].annotation]
    while pending:
        annotation = pending.pop()
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return annotation
        if isinstance(annotation, (types.UnionType, typing._GenericAlias, types.GenericAlias)) or typing.get_args(annotation):
            pending.extend(typing.get_args(annotation))
    return None


def _storable_list(values: list[Any]) -> list[Any] | None:
    """The list as a Neo4j property (one primitive type, no nulls), or None if it cannot be one."""
    if all(isinstance(value, str) for value in values) or all(isinstance(value, bool) for value in values):
        return values
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
        return values if all(isinstance(value, int) for value in values) else [float(value) for value in values]
    return None


class FactTree:
    """Nodes and relationships for one document's details, ready to write in a few queries."""

    def __init__(self, document_id: str, doc_type: str, extracted: dict[str, Any]) -> None:
        self.document_id = document_id
        self.nodes: list[dict[str, Any]] = []
        self.edges: list[dict[str, Any]] = []
        self.counterparties: list[dict[str, str]] = []
        self.tests: list[dict[str, str]] = []
        schema = DOCUMENT_TYPES[doc_type].schema if doc_type in DOCUMENT_TYPES else None
        root_label = schema.__name__ if schema is not None else "OtherDetails"
        self.root = self._add(extracted, schema, ["Details", root_label])

    def _add(self, values: dict[str, Any], model: type[BaseModel] | None, labels: list[str]) -> str:
        uid = f"{self.document_id}:{len(self.nodes)}"
        props: dict[str, Any] = {"uid": uid, "document_id": self.document_id, "_keys": list(values)}
        kept_as_json: list[str] = []
        node = {"uid": uid, "labels": ["Fact", *labels], "props": props}
        self.nodes.append(node)
        for key, value in values.items():
            if value is not None and not (isinstance(value, float) and not math.isfinite(value)):
                self._value(uid, key, value, model, props, kept_as_json)
        if kept_as_json:
            props["_json"] = kept_as_json
        self._link_shared(uid, labels[-1], values)
        return uid

    def _value(self, uid: str, key: str, value: Any, model: type[BaseModel] | None, props: dict[str, Any],
               kept_as_json: list[str]) -> None:
        """One field of a fact: a child fact, child facts in order, a list property (as JSON if it must be), or a
        plain property."""
        if isinstance(value, dict):
            self._child(uid, key, None, value, model)
        elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            for position, item in enumerate(value):
                self._child(uid, key, position, item, model)
        elif isinstance(value, list):
            stored = _storable_list(value)
            if stored is None:
                props[key] = json.dumps(value)
                kept_as_json.append(key)
            else:
                props[key] = stored
        else:
            props[key] = value

    def _link_shared(self, uid: str, name: str, values: dict[str, Any]) -> None:
        """A transaction's counterparty and a lab result's test, shared between documents."""
        if name in TRANSACTIONS and (party := counterparty(values.get("description"))):
            self.counterparties.append({"uid": uid, "key": party[0], "name": party[1]})
        if name == "LabResult" and values.get("test_name"):
            self.tests.append({"uid": uid, "key": test_key(values["test_name"]), "name": values["test_name"]})

    def _child(self, parent: str, field: str, position: int | None, values: dict, model: type[BaseModel] | None) -> None:
        row_model = _row_model(model, field)
        label = row_model.__name__ if row_model is not None else "".join(part.capitalize() for part in field.split("_"))
        uid = self._add(values, row_model, [label if FIELD_TYPE.match(label) else "Item"])
        kind = field.upper() if FIELD_TYPE.match(field) else "FIELD"
        self.edges.append({"from": parent, "to": uid, "type": kind, "field": field, "position": position})


WRITE_NODES = "UNWIND $nodes AS row CREATE (f:$(row.labels)) SET f = row.props, f.user = $user"
WRITE_EDGES = """UNWIND $edges AS e
    MATCH (a:Fact {uid: e.from}), (b:Fact {uid: e.to})
    CREATE (a)-[r:$(e.type)]->(b) SET r.field = e.field, r.position = e.position"""
LINK_ROOT = "MATCH (d:Document {user: $user, document_id: $id}), (f:Fact {uid: $root}) CREATE (d)-[:DETAILS]->(f)"
LINK_COUNTERPARTIES = """UNWIND $links AS l MATCH (f:Fact {uid: l.uid})
    MERGE (c:Counterparty {user: $user, key: l.key}) ON CREATE SET c.name = l.name
    CREATE (f)-[:WITH]->(c)"""
LINK_TESTS = """UNWIND $links AS l MATCH (f:Fact {uid: l.uid})
    MERGE (t:LabTest {user: $user, test_key: l.key}) ON CREATE SET t.test_name = l.name
    CREATE (f)-[:OF_TEST]->(t)"""
DELETE_FACTS = "MATCH (f:Fact {document_id: $id}) DETACH DELETE f"
# Shared nodes no fact or document points at any more; a lab test keeps its explanation.
DELETE_ORPHANS = """MATCH (n:Counterparty|Organization|FinancialYear) WHERE n.user = $user AND NOT (n)--()
    DELETE n"""
READ_FACTS = """MATCH (f:Fact) WHERE f.document_id IN $ids
    OPTIONAL MATCH (f)-[r]->(c:Fact)
    RETURN f.document_id AS document_id, f.uid AS uid, f:Details AS root, properties(f) AS props,
           collect(CASE WHEN c IS NULL THEN NULL ELSE {field: r.field, position: r.position, child: c.uid} END) AS children"""


def write(tx: Any, document_id: str, doc_type: str, extracted: dict[str, Any]) -> None:
    """Replace a document's facts with ``extracted`` inside the caller's transaction."""
    tx.run(DELETE_FACTS, id=document_id)
    tree = FactTree(document_id, doc_type, extracted or {})
    tx.run(WRITE_NODES, nodes=tree.nodes)
    if tree.edges:
        tx.run(WRITE_EDGES, edges=tree.edges)
    tx.run(LINK_ROOT, id=document_id, root=tree.root)
    if tree.counterparties:
        tx.run(LINK_COUNTERPARTIES, links=tree.counterparties)
    if tree.tests:
        tx.run(LINK_TESTS, links=tree.tests)
    tx.run(DELETE_ORPHANS)


def delete(tx: Any, document_id: str) -> None:
    tx.run(DELETE_FACTS, id=document_id)
    tx.run(DELETE_ORPHANS)


def read(tx: Any, document_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Each document's extracted details, rebuilt exactly as they were written."""
    if not document_ids:
        return {}
    by_uid = {row["uid"]: row for row in tx.run(READ_FACTS, ids=document_ids)}
    return {row["document_id"]: _built(by_uid, row["uid"]) for row in by_uid.values() if row["root"]}


def _built(by_uid: dict[str, Any], uid: str) -> dict[str, Any]:
    """One fact's values, with its child facts built in place."""
    props = by_uid[uid]["props"]
    as_json = set(props.get("_json") or [])
    nested: dict[str, list[tuple[int | None, str]]] = {}
    for child in by_uid[uid]["children"]:
        nested.setdefault(child["field"], []).append((child["position"], child["child"]))
    values: dict[str, Any] = {}
    for key in props.get("_keys") or []:
        if key in nested:
            values[key] = _built_children(by_uid, nested[key])
        elif key in as_json:
            values[key] = json.loads(props[key])
        else:
            values[key] = props.get(key)
    return values


def _built_children(by_uid: dict[str, Any], children: list[tuple[int | None, str]]) -> Any:
    """One child fact (no position), or the children in order."""
    if children[0][0] is None:
        return _built(by_uid, children[0][1])
    return [_built(by_uid, child) for _, child in sorted(children, key=lambda pair: pair[0])]
