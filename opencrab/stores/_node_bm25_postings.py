"""노드 BM25 색인의 게시물이 기대 토큰 열과 같은지 대조한다(#924).

``fts5vocab instance``에는 문서로 찾아갈 길이 없다. 문서마다 읽으면 매번 색인 전체를 읽는다.
그래서 두 방법을 둔다.

- `scan_matches`: 고른 문서 전체를 색인을 한 번 훑어 대조한다.
- `postings_match`: 유효한 인증(`_fts_rowid_guard`)으로 문서마다 대조한다. 색인을 훑지 않으므로
  쓰기 잠금 안에서 쓴다.

문서마다 대조하는 근거는 다음과 같다. 인증이 유효하고 rowid가 어긋난 집합에 없으면 그 문서의 게시물
수는 docsize의 토큰 수와 같다. 그 수가 기대 토큰 수 n과 다르면 여분 용어나 빠진 용어가 있다. 같으면
기대한 게시물 n개가 모두 제자리에 있는지만 보면 된다. 나머지 게시물이 있을 자리가 없기 때문이다.
자리는 구문 조회로 본다. 구문만으로는 뒤에 남은 여분 용어를 찾지 못하므로 두 검사는 함께 있어야 한다.

두 방법의 답이 다른 상태가 하나 있다. docsize 행을 잃은 게시물 위에 문서가 겹쳐 색인되고 그 문서가
지워지면, 옛 게시물은 FTS5가 세그먼트를 병합할 때까지 어휘 표에도 보이지 않는다. 그동안 만든 인증은
그 자리를 어긋난 집합에 넣지 못한다. 병합 뒤 드러난 여분 용어를 `scan_matches`는 찾고
`postings_match`는 찾지 못한다. 그래서 이동의 계획과 마지막 확인은 `scan_matches`를 쓴다.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import groupby
from operator import itemgetter

from opencrab.stores._fts_rowid_guard import Certificate, size_total
from opencrab.stores._node_bm25_sqlite import FTS, VINST

# 구문 조회는 용어마다 세그먼트별 읽기 상태를 연다. 메모리는 토큰당 20KB에서 43KB였고, 다시 쓴
# 문서가 많은 색인에서 컸다(#924 측정).
PHRASE_MAX_TERMS = 4096


def scan_matches(conn: sqlite3.Connection, expected: Mapping[int, Sequence[str]]) -> bool:
    """``expected``(doc_key별 토큰 열)가 색인과 모두 같은지 답한다. 색인 전체를 한 번 읽는다."""
    if not expected:
        return True
    rows = conn.execute(
        f"SELECT doc,offset,term FROM main.{VINST} WHERE doc IN (SELECT value FROM json_each(?)) "
        "ORDER BY doc,offset,term", (json.dumps(sorted(expected)),))
    absent = {doc_key for doc_key, terms in expected.items() if terms}
    for doc_key, postings in groupby(rows, key=itemgetter(0)):
        if [(offset, term) for _, offset, term in postings] != list(enumerate(expected[doc_key])):
            return False
        absent.discard(doc_key)
    return not absent


def postings_match(conn: sqlite3.Connection, certificate: Certificate,
                   expected: Mapping[int, Sequence[str]]) -> bool:
    """`scan_matches`와 같은 답을 문서마다 낸다. ``certificate``는 지금 색인에 유효해야 한다.

    인증이 보증하지 않는 문서와 자리를 정할 수 없는 긴 문서만 모아 한 번 훑는다.
    """
    scan = {}
    for doc_key, terms in expected.items():
        size = conn.execute(f"SELECT sz FROM main.{FTS}_docsize WHERE id=?", (doc_key,)).fetchone()
        if size is None or doc_key in certificate.dirty:
            scan[doc_key] = terms
        elif size_total(size[0]) != len(terms):
            return False
        elif (placed := _placed(conn, doc_key, terms)) is None:
            scan[doc_key] = terms
        elif not placed:
            return False
    return scan_matches(conn, scan)


def _placed(conn: sqlite3.Connection, doc_key: int, terms: Sequence[str]) -> bool | None:
    """모든 토큰이 제자리에 있는지 답한다. 조각의 자리를 정할 용어가 없으면 ``None``이다.

    첫 조각은 ``^``로 첫 자리에 묶는다. 다음 조각은 이 문서에 한 번만 나오는 용어의 실제 자리로 묶는다.
    """
    if not terms:
        return True
    # 조각을 고르게 나눈다. 짧은 끝 조각에는 자리를 정할 용어가 없기 쉽다.
    chunks = -(-len(terms) // PHRASE_MAX_TERMS)
    size = -(-len(terms) // chunks)
    counts = Counter(terms) if chunks > 1 else {}
    for start in range(0, len(terms), size):
        chunk = terms[start:start + size]
        if start:
            # 긴 용어가 대개 드물어 출현 목록이 짧다. 어느 용어를 골라도 답은 같다.
            anchor = max((term for term in chunk if counts[term] == 1), key=len, default=None)
            if anchor is None:
                return None
            offsets = [row[0] for row in conn.execute(
                f"SELECT offset FROM main.{VINST} WHERE term=? AND doc=?", (anchor, doc_key))]
            if offsets != [start + chunk.index(anchor)]:
                return False
        phrase = " ".join(chunk).replace('"', '""')
        if conn.execute(
            f"SELECT 1 FROM main.{FTS} WHERE {FTS} MATCH ? AND rowid=?",
            (f'{"" if start else "^"}"{phrase}"', doc_key),
        ).fetchone() is None:
            return False
    return True
