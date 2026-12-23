"""``write.lock``을 얻지 못해 시작하지 못한 쓰기는 503이고 다시 보내라고 답한다(#1054).

잠금은 다른 파일 핸들이 쥔다. 대기는 짧은 상한이나 서버의 정지로 끝난다.
"""

from __future__ import annotations

import pytest

from opencrab import locking
from opencrab.config import get_settings
from opencrab.pack.ownership import ensure_default_pack
from opencrab.versions import entry
from tests._version_entry import api_module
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
