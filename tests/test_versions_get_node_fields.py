"""Direct reads add version fields (#841, #809 10.2, Q-T15).

``ontology_get_node`` still finds a revision node by id. It adds
``version_ref`` for a revision id and ``version_axis`` for a logical target
id. Both fields appear only when version rows exist. The data is written with
the real version write function (#839) into a real single SQLite file.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from opencrab.auth import Principal, create_user, principal_scope
from opencrab.versions import read as version_read
from opencrab.versions.schema import CONTENT_PREFIX
from tests._version_env import OTHER, PACK, VersionEnv, batch, event_item, law_item
from tests._version_read_pg import PG_URL, PgMirror

ARTICLE = "law:L:art3"
TARGET = "law:L"
PLAIN_KEYS = {"found", "node_id", "node_type", "space", "node", "properties"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = VersionEnv(tmp_path / "store", monkeypatch)
    yield e
    assert e.violations() == {}
    e.close()


def _ctx(env):
    return {"neo4j": env.graph, "chroma": env.vec, "mongo": env.docs, "sql": env.sql,
            "hybrid": MagicMock(), "billing": MagicMock(), "rebac": MagicMock()}


def _get(env, node_id, principal=None):
    from opencrab.mcp.tools import graph as graph_tools

    with principal_scope(principal or env.principal), patch("opencrab.mcp.tools._get_context",
                                                            return_value=_ctx(env)):
        return graph_tools.ontology_get_node(node_id)


def _expected(env, version_id):
    seq = env.scalar("SELECT recorded_from_seq FROM version_states WHERE version_id = ? "
                     "AND recorded_to_seq IS NULL", (version_id,))
    return {"epoch": env.scalar("SELECT epoch FROM record_clock"), "recorded_from_seq": seq}


def _item(out):
    return out["items"][0]


def _last_seq(env):
    return env.scalar("SELECT max(seq) FROM record_tx")


def test_store_without_version_tables_keeps_the_response_shape(tmp_path, monkeypatch):
    plain = VersionEnv(tmp_path / "plain", monkeypatch, install=False)
    try:
        plain.seed_node("plain-a")
        out = _get(plain, "plain-a")
        assert out["found"] is True
        assert set(out) == PLAIN_KEYS
    finally:
        plain.close()


def test_plain_node_in_a_version_store_has_no_version_fields(env):
    env.seed_node("plain-a")
    env.record(batch(law_item(ARTICLE)))
    out = _get(env, "plain-a")
    assert out["found"] is True and set(out) == PLAIN_KEYS


def test_revision_id_gets_version_ref_for_the_open_state(env):
    env.record(batch(law_item(TARGET, version_key="base")))
    out = _item(env.record(batch(law_item(ARTICLE, "v2024", body="current text", valid_from="2024-01-01",
                                          valid_to="2030-01-01"))))
    cid = out["content_id"]
    assert cid.startswith(CONTENT_PREFIX)
    got = _get(env, cid)
    assert got["found"] is True and set(got) == PLAIN_KEYS | {"version_ref"}
    ref = got["version_ref"]
    assert ref["version_id"] == out["version_id"]
    assert (ref["logical_id"], ref["jurisdiction"], ref["source_key"], ref["version_key"]) == (
        ARTICLE, "KR", "src-a", "v2024")
    assert ref["epoch"] == env.scalar("SELECT epoch FROM record_clock")
    assert ref["known_seq"] == _last_seq(env) == 2
    assert ref["current_use"] is True and ref["closed_by"] is None
    state = ref["state"]
    assert state["recorded"]["from_seq"] == 2 and state["recorded"]["to_seq"] is None
    assert state["valid_from"]["at"].startswith("2023-12-31T15:00:00")  # 2024-01-01 in Asia/Seoul
    assert state["valid_to"]["at"].startswith("2029-12-31T15:00:00")
    assert state["event_at"] is None


def test_content_correction_closes_the_old_revision(env):
    first = _item(env.record(batch(law_item(ARTICLE, body="one"))))
    vid, old = first["version_id"], first["content_id"]
    new = _item(env.record(batch(law_item(ARTICLE, body="two", expected=_expected(env, vid)))))["content_id"]
    assert new != old
    old_ref = _get(env, old)["version_ref"]
    assert old_ref["current_use"] is False and old_ref["closed_by"] == "correction"
    assert old_ref["state"]["recorded"]["from_seq"] == 1 and old_ref["state"]["recorded"]["to_seq"] == 2
    assert old_ref["known_seq"] == 2
    new_ref = _get(env, new)["version_ref"]
    assert new_ref["current_use"] is True and new_ref["closed_by"] is None
    assert new_ref["version_id"] == old_ref["version_id"] == vid


def test_retraction_closes_the_revision(env):
    first = _item(env.record(batch(law_item(ARTICLE))))
    env.record(batch(law_item(ARTICLE, op="retract", expected=_expected(env, first["version_id"]))))
    ref = _get(env, first["content_id"])["version_ref"]
    assert ref["current_use"] is False and ref["closed_by"] == "retraction"
    assert ref["state"]["recorded"]["to_seq"] == 2 and ref["known_seq"] == 2


def test_reused_revision_is_in_use_again(env):
    first = _item(env.record(batch(law_item(ARTICLE, body="one"))))
    vid, one = first["version_id"], first["content_id"]
    two = _item(env.record(batch(law_item(ARTICLE, body="two", expected=_expected(env, vid)))))["content_id"]
    back = _item(env.record(batch(law_item(ARTICLE, body="one", expected=_expected(env, vid)))))["content_id"]
    assert back == one
    ref = _get(env, one)["version_ref"]
    assert ref["current_use"] is True and ref["closed_by"] is None
    assert ref["state"]["recorded"]["from_seq"] == 3
    closed = _get(env, two)["version_ref"]
    assert closed["current_use"] is False and closed["closed_by"] == "correction"


def test_time_only_correction_keeps_the_revision_in_use(env):
    first = _item(env.record(batch(law_item(ARTICLE, chunks=["a"]))))
    item = law_item(ARTICLE, valid_from="2026-02-01", expected=_expected(env, first["version_id"]))
    item["content"] = {"content_id": first["content_id"]}
    assert _item(env.record(batch(item)))["result"] == "corrected"
    ref = _get(env, first["content_id"])["version_ref"]
    assert ref["current_use"] is True
    assert ref["state"]["recorded"]["from_seq"] == 2
    assert ref["state"]["valid_from"]["at"].startswith("2026-01-31T15:00:00")


def test_event_revision_carries_event_time(env):
    out = _item(env.record(batch(event_item("e1"))))
    ref = _get(env, out["content_id"])["version_ref"]
    assert ref["current_use"] is True
    assert ref["state"]["event_at"]["kind"] == "value"
    assert ref["state"]["event_at"]["at"].startswith("2026-03-01T10:00:00")


def test_logical_targets_get_version_axis(env):
    env.record(batch(law_item(ARTICLE)))
    event_logical = _item(env.record(batch(event_item("e1"))))
    lid = env.scalar("SELECT logical_id FROM versions WHERE version_id = ?", (event_logical["version_id"],))
    assert lid.startswith("evt:")
    article = _get(env, ARTICLE)
    assert article["version_axis"] == "valid" and "version_ref" not in article
    assert set(article) == PLAIN_KEYS | {"version_axis"}
    assert _get(env, lid)["version_axis"] == "event"


def test_out_of_scope_ids_keep_the_absent_response(env):
    env.seed_node("plain-a")
    out = _item(env.record(batch(law_item(ARTICLE))))
    uid = create_user(env.sql, "stranger", is_local=False)
    stranger = Principal(user_id=uid, is_local=False, disabled=False)
    # Control: the stranger cannot read the pack at all.
    assert _get(env, "plain-a", stranger) == {"found": False, "node_id": "plain-a"}
    for node_id in (out["content_id"], ARTICLE):
        assert _get(env, node_id, stranger) == {"found": False, "node_id": node_id}
    # The owner sees both fields for the same ids.
    assert "version_ref" in _get(env, out["content_id"])
    assert _get(env, ARTICLE)["version_axis"] == "valid"


def test_version_fields_check_the_scope_in_their_own_snapshot(env):
    out = _item(env.record(batch(law_item(ARTICLE))))
    kw = {"graph": env.graph, "docs": env.docs, "vec": env.vec, "sql": env.sql}
    assert "version_ref" in version_read.node_version_fields(out["content_id"], [PACK], **kw)
    assert version_read.node_version_fields(out["content_id"], [OTHER], **kw) == {}
    assert version_read.node_version_fields(ARTICLE, [OTHER], **kw) == {}
    assert version_read.node_version_fields(out["content_id"], [], **kw) == {}
    assert version_read.node_version_fields("missing", [PACK], **kw) == {}


def test_mocked_stores_add_no_fields():
    """A context without a version-capable store answers as before."""
    graph = MagicMock()
    assert version_read.node_version_fields("x", ["p"], graph=graph, docs=None, vec=None, sql=MagicMock()) == {}


@pytest.mark.skipif(not PG_URL, reason="OPENCRAB_PG_TEST_URL not set")
@pytest.mark.parametrize("incarnation", [False, True])
def test_postgres_version_fields_match_sqlite(env, incarnation):
    env.record(batch(law_item(TARGET, version_key="base")))
    first = _item(env.record(batch(law_item(ARTICLE, body="one"))))
    vid, one = first["version_id"], first["content_id"]
    two = _item(env.record(batch(law_item(ARTICLE, body="two", expected=_expected(env, vid)))))["content_id"]
    ev = _item(env.record(batch(event_item("e1"))))
    lid = env.scalar("SELECT logical_id FROM versions WHERE version_id = ?", (ev["version_id"],))
    mirror = PgMirror(env, incarnation=incarnation)
    try:
        lite = {"graph": env.graph, "docs": env.docs, "vec": env.vec, "sql": env.sql}
        pg = {"graph": mirror.graph, "docs": mirror.docs, "vec": None, "sql": mirror.sql}
        ids = [one, two, ev["content_id"], ARTICLE, TARGET, lid, "missing"]
        for node_id in ids:
            want = version_read.node_version_fields(node_id, [PACK], **lite)
            assert version_read.node_version_fields(node_id, [PACK], **pg) == want, node_id
        assert version_read.node_version_fields(one, [PACK], **pg)["version_ref"]["closed_by"] == "correction"
        assert version_read.node_version_fields(lid, [PACK], **pg) == {"version_axis": "event"}
        assert version_read.node_version_fields(one, [OTHER], **pg) == {}
    finally:
        mirror.close()
