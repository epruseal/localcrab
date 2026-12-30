"""낱말 검색의 참조 구현(#1427): 배열과 캐시 없이, SQL이 준 행을 문서마다 ``bm25_score``로 센다.

``in_use`` 안의 검색은 ``_node_bm25_arrays``의 두 클래스 대신 이 파일의 것을 쓴다. 고르는 단계가 없어 점수가
있는 문서를 모두 준다. 그래서 두 답이 같으면 배열의 계산, 캐시, 앞의 k개를 고르는 일이 답을 바꾸지 않은 것이다. 색인의 표끼리 문서 번호가 맞을 때의
답이다. 어긋난 색인은 ``bm25-index verify``가 찾는다.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from typing import Any
from unittest import mock

from opencrab.ontology.bm25 import Slots, bm25_score
from opencrab.stores import _node_bm25_sqlite as nb


class PackDocs:
    def __init__(self, conn: sqlite3.Connection, table: str, vinst: str, packs: list[str], session: Any | None) -> None:
        self.conn, self.table, self.vinst = conn, table, vinst
        self.member, self.packs = "d.pack_id IN (SELECT value FROM json_each(?))", json.dumps(packs)
        self.count, length = conn.execute(
            f"SELECT count(*), total(d.dl) FROM {table} d WHERE {self.member}", (self.packs,)).fetchone()
        self.avgdl = length / self.count if self.count else 0.0

    def df(self, term: str) -> int:
        return self.conn.execute(
            f"SELECT count(DISTINCT v.doc) FROM {self.vinst} v CROSS JOIN {self.table} d ON d.doc_key = v.doc "
            f"WHERE v.term = ? AND {self.member}", (term, self.packs)).fetchone()[0]


class Ranking:
    def __init__(
        self, docs: PackDocs, q_terms: list[str], idf: dict[str, float], slots: Slots, *,
        spaces: list[str] | None, row_cond: str | None, without: list[int],
    ) -> None:
        conds = [docs.member, "d.space IN (SELECT value FROM json_each(?))" if spaces else "?", row_cond or "1"]
        held: dict[int, dict[str, int]] = defaultdict(dict)
        info = {}
        for term in idf:
            for key, tf, *rest in docs.conn.execute(
                f"SELECT v.doc, count(*), d.dl, d.updated_at, d.space, d.node_id "
                f"FROM {docs.vinst} v CROSS JOIN {docs.table} d ON d.doc_key = v.doc "
                f"WHERE v.term = ? AND {' AND '.join(conds)} GROUP BY v.doc",
                (term, docs.packs, json.dumps(spaces) if spaces else 1),
            ):
                held[key][term] = tf
                info[key] = rest
        self.scored = []
        for key, counts in held.items():
            dl, *row = info[key]
            score = bm25_score(q_terms, counts, idf, dl, docs.avgdl, slots)
            if score > 0 and key not in without:
                self.scored.append((score, *row))

    def first(self, k: int | None) -> tuple[list[tuple], bool]:
        return list(self.scored), False


@contextmanager
def in_use():
    with mock.patch.multiple(nb, PackDocs=PackDocs, Ranking=Ranking):
        yield
