"""W-T11 프로세스 중단 시험의 자식 프로세스(#839).

인자: 단일 파일 경로, 사용자 id. 판본 묶음 하나를 쓰다가 확정 직전에 프로세스를 끝낸다.
"""

from __future__ import annotations

import os
import sys

from opencrab.auth import Principal
from opencrab.stores._single_file import SharedSqliteFile
from opencrab.stores.local_graph_store import LocalGraphStore
from opencrab.stores.local_sql_doc_store import LocalSQLDocStore
from opencrab.stores.sql_store import SQLStore
from opencrab.stores.sqlite_vec_store import SqliteVecStore
from opencrab.versions import write as vwrite
from tests._version_env import DIM, batch, embed, law_item


def main(path: str, user_id: str) -> None:
    shared = SharedSqliteFile(path)
    kw = {"shared": shared}
    graph = LocalGraphStore(path, **kw)
    docs = LocalSQLDocStore(path, **kw)
    vec = SqliteVecStore(path, embedding_function=embed, dim=DIM, **kw)
    sql = SQLStore(f"sqlite:///{path}", **kw)

    def die(_conn):
        sys.stdout.flush()
        os._exit(9)

    vwrite._before_commit_hook = die
    vwrite.record_versions(
        batch(law_item("law:K:art1", body="killed body", chunks=["k1", "k2"])),
        graph=graph, docs=docs, vec=vec, sql=sql,
        principal=Principal(user_id=user_id, is_local=True, disabled=False), channel="loader")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
