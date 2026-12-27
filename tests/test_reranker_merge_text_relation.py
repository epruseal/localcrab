"""How ``_merge_duplicate`` joins the texts of one node for the ranking (#516 G5, #1381).

The joined text is for the ranking only. A result shows the texts of its source rows and its node
(#1068), and their proofs come from the rows. The last test reads a long source through a real query.
"""

from __future__ import annotations

from typing import Any

import pytest

from opencrab.ontology.reranker import _merge_duplicate
from opencrab.services import result_caps as caps
from tests import _issue516_flow as flow
from tests import test_query_result_caps as _caps

# Reuse the real-store fixture of the query cap tests. Assigning it keeps the
# fixture visible to pytest without an import that the test arguments shadow.
stack = _caps.stack

pytestmark = pytest.mark.usefixtures("bind_test_principal")

LIMIT = 4000
X = "alpha beta " + ("한글본문 " * 1200)  # more than 4000 characters
T = "t" * 300


def _hit(source: str, text: str) -> dict[str, Any]:
    return {"source": source, "node_id": "n1", "score": 1.0, "text": text, "metadata": {}}


# name: (text, later texts, joined text)
CASES = {
    "same-text": (T, [T], T),
    "large-old-contains-new": (X, [X[100:200]], X),
    "large-old-graph-appended": (X, ["n1 TextUnit " + X], X[:LIMIT]),
    "prefix-then-same": (X, ["n1 TextUnit " + X, X], X[:LIMIT]),
    "short-old-concat": ("o" * 3000, ["n" * 500], "o" * 3000 + "\n" + "n" * 500),
    "trailing-space": ("abc ", ["\t"], "abc"),
    "leading-space-large-old": (" " + X, ["n1 TextUnit " + X], X[:LIMIT]),
    "exactly-4000-old": ("a" * LIMIT, ["graph text"], "a" * LIMIT),
    "old-empty": ("", ["  " + "t" * 5000], "t" * LIMIT),
    "both-empty": ("", [""], ""),
}


@pytest.mark.parametrize("case", list(CASES))
def test_merge_text_relation(case):
    text, later, joined = CASES[case]
    existing = _hit("vector", text)
    for each in later:
        _merge_duplicate(existing, _hit("bm25", each))
    assert existing["text"] == joined
    assert not {key for key in existing if key.startswith("_")}


@pytest.mark.parametrize("limit", [LIMIT, 1000])
def test_a_long_source_that_a_blank_row_joins_keeps_its_length_and_its_locator(stack, monkeypatch, limit):
    """The ranking keeps 4000 characters of the text. The result tells the length of the whole source."""
    text = "a" * LIMIT + " "
    flow.seed_source_rows(stack["docs"], _caps.PACK, ["src:trail"], text)
    hits = [
        {"id": key, "document": body, "distance": 0.1, "metadata": {"pack_id": _caps.PACK, "space": "evidence", "node_id": "src:trail"}}
        for key, body in (("src:trail", text), ("src:trail#lost", "\t"))
    ]
    monkeypatch.setattr(stack["vec"], "query", lambda **_kw: [{**hit, "metadata": dict(hit["metadata"])} for hit in hits])
    [result] = stack["hybrid"].query(
        question="alpha", pack_ids=[_caps.PACK], full_scope={_caps.PACK}, use_rerank=True, use_bm25=False, limit=5).results
    item = caps.cap_query_item(result.to_cap_item(), limit=limit)
    assert item["text"] == text[:limit] and item["truncation"]["limit_chars"] == limit
    assert item["truncation"]["fields"] == [{"path": ["text"], "original_chars": LIMIT + 1}]
    locator = item["truncation"]["source_locator"]
    assert locator["source_id"] == "src:trail" and _caps._read_source(stack, locator) == text
    assert flow.find_reserved(item) == []
