"""``write.lock``을 얻지 못해 시작하지 못한 쓰기는 503이고 다시 보내라고 답한다(#1054).

잠금은 다른 파일 핸들이 쥔다. 대기는 짧은 상한이나 서버의 정지로 끝난다.
"""

from __future__ import annotations

import fcntl
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from opencrab import locking
from opencrab.config import get_settings
from opencrab.pack.ownership import ensure_default_pack, find_default_pack
from opencrab.versions import entry
from tests._version_entry import api_module, loader_line
from tests._version_env import PACK, batch, law_item
from tests.test_analysis_reads_only import (  # noqa: F401 -- fixtures
    busy,
    rest,
    rows,
    seeded,
    short_wait,
)
from tests.test_embed_outside_write_lock import dep, single, versioned  # noqa: F401 -- fixtures
from tests.test_issue932_http_shutdown import clean_state  # noqa: F401 -- fixture

ADVICE = "the write did not start; send it again"

NODE = {"space": "resource", "node_type": "Document", "node_id": "n-1054", "properties": {"title": "t"}}
WRITES = {
    "/api/ingest": {"text": "source text 1054", "source_id": "s-1054"},
    "/api/nodes": {**NODE, "pack_id": PACK},
    "/api/edges": {"from_space": "lever", "from_id": "lev", "relation": "stabilizes", "to_space": "outcome",
                   "to_id": "o-name", "pack_id": PACK},
}


@pytest.fixture(params=["timeout", "stop"])
def give_up(request, clean_state):  # noqa: F811
    """대기가 끝나는 두 가지: 상한과 서버의 정지."""
    if request.param == "stop":
        locking.cancel_write_lock_waits()


def assert_send_again(response, folder):
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "5"
    assert str(folder) not in response.text and "write.lock" not in response.text and "pid=" not in response.text


@pytest.mark.parametrize("path", WRITES)
def test_a_rest_write_without_the_lock_is_a_503_and_stores_nothing(seeded, rest, give_up, path):  # noqa: F811
    ensure_default_pack(seeded.sql, seeded.user_id)  # /api/ingest writes to this pack
    before = rows(seeded)
    with busy(seeded.folder):
        response = rest(path, WRITES[path])
    assert_send_again(response, seeded.folder)
    assert response.json() == {"detail": {"error": ADVICE, "stores": {}}}
    assert rows(seeded) == before
    # 같은 요청을 다시 보내면 저장된다.
    locking.cancel_write_lock_waits(False)
    assert rest(path, WRITES[path]).status_code == 200


def test_a_first_write_without_a_pack_leaves_at_most_the_default_pack(seeded, rest):  # noqa: F811
    """기본 팩은 본 쓰기보다 먼저 만들어진다. 다시 보내면 그 팩을 쓴다."""
    assert find_default_pack(seeded.sql, seeded.user_id) != PACK
    seeded.rows(f"DELETE FROM packs WHERE pack_id <> '{PACK}'")  # noqa: S608
    assert find_default_pack(seeded.sql, seeded.user_id) is None
    before = rows(seeded)
    with busy(seeded.folder):
        response = rest("/api/nodes", NODE)
    assert_send_again(response, seeded.folder)
    assert {name.rsplit(":", 1)[-1] for name, held in rows(seeded).items() if held != before[name]} <= {"packs"}
    assert rest("/api/nodes", NODE).status_code == 200


def test_a_timeout_after_the_lock_does_not_ask_for_a_resend(seeded, rest, monkeypatch):  # noqa: F811
    """잠금을 얻은 뒤의 시한 초과는 저장한 뒤일 수 있다."""
    def slow(*_args, **_kwargs):
        raise TimeoutError("/srv/private/store.db")

    monkeypatch.setattr("opencrab.ontology.builder.OntologyBuilder.add_node", slow)
    monkeypatch.setattr("opencrab.ontology.builder.OntologyBuilder.add_edge", slow)
    monkeypatch.setattr("opencrab.pack.source_writer.write_source", slow)
    monkeypatch.setattr(entry, "record", slow)
    for path, body in {**WRITES, "/api/versions": batch(law_item())}.items():
        response = rest(path, body)
        assert response.status_code == 500 and "retry-after" not in response.headers, path
        assert "TimeoutError" in response.text and ADVICE not in response.text and "/srv" not in response.text


def test_a_timeout_at_the_end_of_a_write_does_not_ask_for_a_resend(seeded, rest, monkeypatch):  # noqa: F811
    from opencrab.ontology.builder import OntologyBuilder

    real = OntologyBuilder.add_node

    def committed(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise TimeoutError("after the commit")

    monkeypatch.setattr(OntologyBuilder, "add_node", committed)
    response = rest("/api/nodes", WRITES["/api/nodes"])
    stored = seeded.graph.get_node_by_id_scoped(NODE["node_id"], [PACK]) is not None
    assert stored is (seeded.mode != "single")  # 단일 파일은 예외가 나면 한 트랜잭션을 되돌린다.
    assert response.status_code == 500 and "retry-after" not in response.headers and ADVICE not in response.text


def test_a_version_write_without_the_lock_is_a_503(versioned, give_up):  # noqa: F811
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token

    api = api_module()
    api.app.state.context = api.ApiContext(
        settings=get_settings(), graph=versioned.graph, vector=versioned.vec, docs=versioned.docs, sql=versioned.sql,
        hybrid=None, impact=None,
    )
    headers = {"Authorization": f"Bearer {issue_token(versioned.sql, versioned.user_id, 'issue1054')[1]}"}
    before = rows(versioned)
    with busy(versioned.folder):
        response = TestClient(api.app).post("/api/versions", json=batch(law_item()), headers=headers)
    assert_send_again(response, versioned.folder)
    detail = response.json()["detail"]
    assert detail["error"] == "version_write_failed" and ADVICE in detail["detail"]
    assert rows(versioned) == before


def test_a_visibility_change_without_the_lock_is_a_503(single, give_up):  # noqa: F811
    """공개 범위 변경은 단일 파일에서만 이 잠금을 기다린다."""
    from fastapi.testclient import TestClient

    from opencrab.auth import issue_token

    api = api_module()
    api.app.state.context = api.ApiContext(
        settings=get_settings(), graph=single.graph, vector=single.vec, docs=single.docs, sql=single.sql,
        hybrid=None, impact=None,
    )
    headers = {"Authorization": f"Bearer {issue_token(single.sql, single.user_id, 'issue1054')[1]}"}
    client = TestClient(api.app, raise_server_exceptions=False)
    before = rows(single)
    with busy(single.folder):
        response = client.post(f"/api/packs/{PACK}/visibility", json={"visibility": "public-read"}, headers=headers)
    assert_send_again(response, single.folder)
    assert response.json() == {"detail": {"error": ADVICE, "stores": {}}}
    assert rows(single) == before


def test_only_a_wait_that_started_with_nothing_held_says_that_nothing_was_written(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DATA_DIR", str(tmp_path))
    with locking.write_lock(str(tmp_path)):
        pass
    with busy(tmp_path):
        with pytest.raises(TimeoutError) as alone, locking.write_lock(str(tmp_path)):
            pytest.fail("the lock is busy")
        with locking.file_lock("other.lock", str(tmp_path)):
            with pytest.raises(TimeoutError) as nested, locking.write_lock(str(tmp_path)):
                pytest.fail("the lock is busy")
    assert type(alone.value) is locking.WriteLockBusyError and type(nested.value) is TimeoutError
    with pytest.raises(TimeoutError) as inside, locking.write_lock(str(tmp_path)):
        raise TimeoutError("a store was slow")
    assert type(inside.value) is TimeoutError


@pytest.mark.parametrize(("channel", "told"), [("mcp", True), ("rest", True), ("cli", False)])
def test_a_command_that_stores_line_by_line_does_not_say_that_nothing_was_written(channel, told):
    detail = entry.failure(channel, locking.WriteLockBusyError("/srv/private/write.lock"))["detail"]
    assert (ADVICE in detail) is told and "/srv" not in detail


def test_a_load_whose_second_line_cannot_get_the_lock_keeps_the_first_line(versioned, tmp_path):  # noqa: F811
    """줄마다 저장하므로, 앞줄이 남은 명령은 쓰기가 시작되지 않았다고 말하지 않는다."""
    from click.testing import CliRunner

    from opencrab import cli

    build = {"id": "b1", "built_at": "2026-12-01T00:00:00Z"}
    path = tmp_path / "versions.jsonl"
    path.write_text("".join(
        json.dumps(loader_line(batch(law_item(f"law:L:{n}", body=f"body {n}")), build)) + "\n" for n in range(2)
    ), encoding="utf-8")
    stores = SimpleNamespace(graph=versioned.graph, vector=versioned.vec, doc=versioned.docs, sql=versioned.sql)
    with (versioned.folder / "write.lock").open("ab") as holder:

        def another_process_writes(texts):
            if len(versioned.embedder.calls) == 2:  # the second line, before its lock
                fcntl.flock(holder, fcntl.LOCK_EX)

        versioned.embedder.before = another_process_writes
        with mock.patch.object(cli, "_versions_write_stores", lambda *, embeds: stores), \
                mock.patch("opencrab.auth.require_local_principal", lambda: versioned.principal):
            got = CliRunner().invoke(cli.main, ["versions", "load", "--input", str(path), "--pack", PACK])
    assert got.exit_code == 1, got.output
    answer = json.loads(got.output.strip().splitlines()[-1])
    assert answer["error"] == "version_write_failed" and "WriteLockBusyError" in answer["detail"]
    assert ADVICE not in got.output and str(versioned.folder) not in got.output
    assert versioned.rows("SELECT count(*) FROM versions") == [(1,)]
