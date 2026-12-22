"""노드 BM25 색인의 게시물이 기대 토큰 열과 같은지 대조한다(#924).

``fts5vocab instance``에는 문서로 찾아갈 길이 없다. 문서마다 읽으면 매번 색인 전체를 읽는다.
그래서 두 방법을 둔다.

- `scan_matches`: 고른 문서 전체를 색인을 한 번 훑어 대조한다. 같은 훑기로 문서가 없는 자리도 볼 수 있다.
- `postings_match`: 유효한 인증(`_fts_rowid_guard`)으로 문서마다 대조한다. 쓰기 잠금 안에서 쓴다.
  대조할 토큰이 색인 크기에 견주어 많으면 한 번 훑는 쪽이 싸므로 그때는 `scan_matches`를 쓴다.

문서마다 대조하는 근거는 다음과 같다. 인증이 유효하고 rowid가 어긋난 집합에 없으면 그 문서의 게시물
수는 docsize의 토큰 수와 같다. 그 수가 기대 토큰 수 n과 다르면 여분 용어나 빠진 용어가 있다. 같으면
기대한 게시물 n개가 모두 제자리에 있는지만 보면 된다. 나머지 게시물이 있을 자리가 없기 때문이다.
자리는 구문 조회로 본다. 구문만으로는 뒤에 남은 여분 용어를 찾지 못하므로 두 검사는 함께 있어야 한다.

두 방법의 답이 다른 상태가 하나 있다. 보호 쓰기를 거치지 않은 쓰기가 한 자리에 게시물을 겹쳐 넣고
위의 문서만 지워지면, 옛 게시물은 FTS5가 세그먼트를 병합할 때까지 어휘 표에도 보이지 않을 수 있다.
그동안 만든 인증은 그 자리를 어긋난 집합에 넣지 못한다. 병합 뒤 드러난 여분 용어를 `scan_matches`는
찾고 문서마다 하는 대조는 찾지 못한다. 그래서 이동의 계획, 첫 쓰기 전 확인, 마지막 확인은
`scan_matches`를 쓴다. 배치 안에서는 고른 방법에 따라 이 손상을 그 배치에서 거부하거나 마지막 확인에서 거부한다.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from itertools import groupby
from operator import itemgetter

from opencrab.stores._fts_rowid_guard import Certificate, size_total
from opencrab.stores._node_bm25_sqlite import DOCS, FTS, STATS, VINST

# 구문 조회는 용어마다 세그먼트별 읽기 상태를 연다. 메모리는 토큰당 20KB에서 43KB였고, 다시 쓴
# 문서가 많은 색인에서 컸다(#924 측정).
PHRASE_MAX_TERMS = 4096

# 문서마다 대조하는 토큰 하나의 시간은 훑는 토큰 몇 개의 시간과 같은가. 훑기는 색인의 토큰 100만 개당
# 약 0.18초였다. 문서마다 하는 대조는 토큰당 62에서 137마이크로초였고 비율로는 340에서 750이다. 큰
# 색인에서 비율이 크다(#924 측정). 가운데 값을 쓴다. 이 값은 속도와
# 위에 적은 숨은 손상을 찾는 시점을 바꾼다. 손상을 성공으로 바꾸지는 않는다.
SCANNED_PER_CHECKED = 500


def scan_matches(conn: sqlite3.Connection, expected: Mapping[int, Sequence[str]], *, orphans: bool = False) -> bool:
    """``expected``(doc_key별 토큰 열)가 색인과 모두 같은지 답한다. 색인 전체를 한 번 읽는다.

    docsize 행이 없는 문서도 불일치다. 토큰 열이 같아도 다음 보호 쓰기가 거부한다. ``orphans``이면 문서가 없는
    자리의 게시물도 불일치로 본다. 읽는 횟수는 같다(#980).
    """
    if not expected:
        return True
    chosen = json.dumps(sorted(expected))
    if conn.execute(f"SELECT count(*) FROM main.{FTS}_docsize WHERE id IN (SELECT value FROM json_each(?))",
                    (chosen,)).fetchone()[0] != len(expected):
        return False
    unowned = f"OR doc NOT IN (SELECT doc_key FROM main.{DOCS}) " if orphans else ""
    rows = conn.execute(
        f"SELECT doc,offset,term FROM main.{VINST} WHERE doc IN (SELECT value FROM json_each(?)) {unowned}"
        "ORDER BY doc,offset,term", (chosen,))
    absent = {doc_key for doc_key, terms in expected.items() if terms}
    for doc_key, postings in groupby(rows, key=itemgetter(0)):
        if doc_key not in expected or [
                (offset, term) for _, offset, term in postings] != list(enumerate(expected[doc_key])):
            return False
        absent.discard(doc_key)
    return not absent


def postings_match(conn: sqlite3.Connection, certificate: Certificate,
                   expected: Mapping[int, Sequence[str]]) -> bool:
    """싼 쪽으로 대조한다. ``certificate``는 지금 색인에 유효해야 한다.

    인증을 만든 뒤 드러난 게시물만 고른 방법에 따라 답이 다르다(위 설명).

    인증이 보증하지 않는 손상된 문서가 있으면 어차피 훑어야 하므로 모두 한 번에 훑는다.
    """
    for doc_key, terms in expected.items():
        size = conn.execute(f"SELECT sz FROM main.{FTS}_docsize WHERE id=?", (doc_key,)).fetchone()
        if size is None or (doc_key not in certificate.dirty and size_total(size[0]) != len(terms)):
            return False
    if not certificate.dirty.isdisjoint(expected) or _scan_is_cheaper(conn, sum(map(len, expected.values()))):
        return scan_matches(conn, expected)
    return all(_placed(conn, doc_key, terms) for doc_key, terms in expected.items())


def _scan_is_cheaper(conn: sqlite3.Connection, tokens: int) -> bool:
    """``tokens``개를 문서마다 대조하는 것보다 색인 전체를 훑는 것이 싼지 답한다. 통계 행 하나만 읽는다."""
    row = conn.execute(f"SELECT total_len FROM main.{STATS} WHERE id=1").fetchone()
    return row is not None and tokens * SCANNED_PER_CHECKED > row[0]


def _placed(conn: sqlite3.Connection, doc_key: int, terms: Sequence[str]) -> bool:
    """모든 토큰이 제자리에 있는지 답한다. 긴 문서는 조각으로 나눠 본다."""
    if len(terms) <= PHRASE_MAX_TERMS:
        return not terms or _phrase_matches(conn, doc_key, terms, first=True)
    places = defaultdict(list)
    for offset, term in enumerate(terms):
        places[term].append(offset)
    proven: set[str] = set()
    return _phrase_matches(conn, doc_key, terms[:PHRASE_MAX_TERMS], first=True) and all(
        _chunk_placed(conn, doc_key, terms[start:start + PHRASE_MAX_TERMS], start, places, proven)
        for start in range(PHRASE_MAX_TERMS, len(terms), PHRASE_MAX_TERMS))


def _chunk_placed(conn: sqlite3.Connection, doc_key: int, chunk: Sequence[str], start: int,
                  places: Mapping[str, list[int]], proven: set[str]) -> bool:
    """``start``에서 시작하는 조각이 제자리에 있는지 답한다.

    구문 조회는 조각이 문서 어딘가에 있다고만 답한다. 그래서 조각의 용어를 하나씩 골라 이 문서에서의 실제
    자리 전체가 기대(``places``)와 같은지 본다. 그 용어들과 맞는 조각의 시작이 ``start`` 하나로 줄면 구문
    조회 한 번이 조각의 자리를 증명한다. 조각이 문서 안에서 되풀이되면 끝까지 줄지 않는다. 그때는 모든
    용어의 자리를 확인한 것이므로 구문 조회가 필요 없다. ``proven``은 이 문서에서 자리를 확인한 용어다.
    """
    inside = defaultdict(list)
    for index, term in enumerate(chunk):
        inside[term].append(index)
    starts = None
    # 문서에 적게 나오고 긴 용어가 대개 빨리 줄이고 출현 목록도 짧다. 순서는 답을 바꾸지 않는다.
    for term in sorted(inside, key=lambda item: (len(places[item]), -len(item))):
        if term not in proven:
            if [row[0] for row in conn.execute(
                f"SELECT offset FROM main.{VINST} WHERE term=? AND doc=? ORDER BY offset", (term, doc_key)
            )] != places[term]:
                return False
            proven.add(term)
        expected, head, tail = set(places[term]), inside[term][0], inside[term][-1]
        if starts is None:
            starts = {place - head for place in expected}
        starts = {place for place in starts if place + head in expected and place + tail in expected}
        if starts == {start}:
            return _phrase_matches(conn, doc_key, chunk, first=False)
    return True


def _phrase_matches(conn: sqlite3.Connection, doc_key: int, terms: Sequence[str], *, first: bool) -> bool:
    """``terms``가 그 문서에 이어서 나오는지 답한다. ``first``이면 첫 자리에서 시작해야 한다."""
    phrase = " ".join(terms).replace('"', '""')
    return conn.execute(
        f"SELECT 1 FROM main.{FTS} WHERE {FTS} MATCH ? AND rowid=?",
        (f'{"^" if first else ""}"{phrase}"', doc_key),
    ).fetchone() is not None
