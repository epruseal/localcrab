"""등록부에 없는 팩 id 하나를 로컬 사용자의 비공개 팩으로 등록한다(#1044).

``opencrab packs register``의 본체다. 쓰는 것은 등록 행 하나이고 내용 행은 바꾸지 않는다. 단일 SQLite, 다섯 파일과
PostgreSQL이 같은 함수를 쓴다.

내용은 새 팩 생성이 쓰는 술어(``has_pack_rows``)로 찾는다. 그래서 생성이 남은 내용 때문에 거부하는 id를 여기서
등록할 수 있다. id의 형식은 보지 않는다. 그 id를 가진 행이 이미 있어서, 거부하면 서비스를 띄울 길이 없다.
내용이 온전한지는 판정하지 않는다. 그 일은 ``packs audit``이 한다.

``set_title``은 등록된 팩의 등록 행에서 제목과 설명을 바꾼다(#1119). ``opencrab packs set-title``의 본체다.
"""

from __future__ import annotations

import contextlib
import secrets
from typing import Any

from opencrab.auth import Principal
from opencrab.locking import write_lock
from opencrab.pack import ownership
from opencrab.stores._pg_data_dir import check_data_dir
from opencrab.versions.admin import AdminError

SCHEMA = "localcrab.pack-register/v1"
TITLE_SCHEMA = "localcrab.pack-title/v1"
TITLE_LIMIT = 512  # PostgreSQL의 ``packs.title`` 열 길이


def register(stores: Any, principal: Principal, pack_id: str, *, data_dir: str, apply: bool) -> dict[str, Any]:
    """확인하고, ``apply``이면 등록한다. 거부는 ``AdminError``이고 아무것도 쓰지 않는다.

    ``stores``는 이미 열린 저장소 넷이다. 적용은 확인부터 등록 행의 커밋까지 ``write.lock``을 놓지 않는다.
    """
    lock = write_lock(data_dir, purpose="packs register") if apply else contextlib.nullcontext()
    with lock:
        if apply:
            # 등록부의 INSERT는 접속의 첫 스키마만 대조한다. 내용이 있는 스키마도 이 디렉터리의 것이어야 한다(#947).
            check_data_dir(stores.sql, stores.graph, stores.doc, stores.vector)
        content = _content(stores, pack_id)
        if apply and not ownership._insert_pack(
            # 세대를 직접 준다. 세대를 넣는 트리거가 없는 단일 파일에서 세대 없는 팩이 생기지 않는다.
            stores.sql, pack_id, principal.user_id, None, None, None, incarnation=secrets.token_hex(16),
        ):
            raise AdminError("registered", "another writer registered the pack id")
    return {"schema": SCHEMA, "mode": "apply" if apply else "plan", "pack_id": pack_id, "content": content,
            "visibility": "private", "registered": apply}


def _content(stores: Any, pack_id: str) -> dict[str, bool]:
    """저장소마다 이 id의 행이 있는지. 등록할 수 없으면 이유를 알리고 거부한다."""
    if not stores.sql.available:
        raise AdminError("store_unavailable", "the pack registry is not available")
    if len(pack_id) > ownership.PACK_ID_COLUMN_LIMIT:
        # PostgreSQL은 넘친 부분이 공백뿐이면 오류 없이 잘라 다른 id로 저장한다.
        raise AdminError("id_too_long", f"the registry holds ids of {ownership.PACK_ID_COLUMN_LIMIT} characters or fewer")
    row = ownership.get_pack(stores.sql, pack_id)
    if row is not None:
        raise AdminError("registered", "the pack id has a registry row", status=row["status"])
    # 단일 SQLite는 삭제 기록을 표에 두지만, 다섯 파일 때의 저널 파일이 남아 있을 수 있다. 백업과 삭제도 둘을 본다.
    if ownership._deletion_pending(stores.sql, pack_id) or ownership._delete_journal_exists(pack_id):
        raise AdminError("deletion_pending", "an unfinished deletion holds the pack id")
    found = {"graph": stores.graph.has_pack_rows(pack_id), "document": stores.doc.has_pack_rows(pack_id),
             "vector": stores.vector.has_pack_rows(pack_id)}
    if not any(found.values()):
        detail = "no graph, document or vector row has this pack id"
        if ownership._loader_build_recorded(stores.sql, pack_id):
            detail += "; only a version loader record is left"
        raise AdminError("no_content", detail)
    return found


def set_title(
    stores: Any, principal: Principal, pack_id: str, *, title: str | None, description: str | None,
    data_dir: str, apply: bool,
) -> dict[str, Any]:
    """등록 행의 제목과 설명을 바꾼다. 거부는 ``AdminError``이고 아무것도 쓰지 않는다. ``None``인 값은 그대로 둔다.

    ``stores``에서 등록부만 쓴다. 앵커 노드의 값은 팩 파일을 다시 적재해야 바뀐다.
    """
    changes = _changes(title, description)
    if not stores.sql.available:
        raise AdminError("store_unavailable", "the pack registry is not available")
    try:
        with write_lock(data_dir, purpose="packs set-title") if apply else contextlib.nullcontext():
            row = ownership.assert_writable(stores.sql, principal, pack_id)
            if apply:
                ownership.set_pack_texts(stores.sql, principal, pack_id, changes)
    except (ownership.PackNotFoundError, ownership.PackForbiddenError) as exc:
        raise AdminError("pack_not_found", "the local user owns no ready pack with this id") from exc
    before = {key: row[key] for key in ("title", "description")}
    return {"schema": TITLE_SCHEMA, "mode": "apply" if apply else "plan", "pack_id": pack_id,
            "before": before, "after": {**before, **changes}, "applied": apply,
            "note": "the title of the anchor node stays; load the changed pack file again to change it"}


def _changes(title: str | None, description: str | None) -> dict[str, str]:
    given = {"title": title, "description": description}
    changes = {key: value.encode("utf-8", errors="replace").decode("utf-8").strip()
               for key, value in given.items() if value is not None}
    if not changes:
        raise AdminError("nothing_to_change", "give --title, --description or both")
    if changes.get("title") == "":
        raise AdminError("empty_title", "the title must have a character that is not a space")
    if len(changes.get("title", "")) > TITLE_LIMIT:
        raise AdminError("title_too_long", f"the registry holds titles of {TITLE_LIMIT} characters or fewer")
    return changes
