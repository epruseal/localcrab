"""#924: 문서마다 하는 게시물 대조가 어휘 전체를 읽는 토큰 열 비교와 같은 답을 낸다."""
from __future__ import annotations

import random
import re
import sqlite3

import pytest

from opencrab.stores import _fts_rowid_guard as guard
from opencrab.stores import _node_bm25_postings as postings
from opencrab.stores import _node_bm25_sqlite as bm25

_VOCAB_READ = re.compile(rf"FROM\s+(?:main\.)?{bm25.VINST}\s+(?!WHERE term=)", re.IGNORECASE)
_TERMS = ["a", "b", "c", "b", "d", "한글", "한글자", bm25.fts_term("가" * 2000), "e_1"]


@pytest.fixture
def conn():
    value = sqlite3.connect(":memory:", isolation_level=None)
    for ddl in bm25.ddl_statements():
        if ddl.startswith("CREATE VIRTUAL TABLE") or f" {bm25.STATS} (" in ddl or f" {bm25.DOCS} (" in ddl:
            value.execute(ddl)
    # 큰 색인으로 보이게 해 문서마다 대조하게 한다. 싼 쪽을 고르는 시험만 이 값을 바꾼다.
    value.execute(f"INSERT INTO {bm25.STATS}(id,doc_count,total_len) VALUES (1,0,?)", (1 << 60,))
    yield value
    value.close()


def _put(conn, rowid, terms):
    conn.execute(f"DELETE FROM {bm25.FTS} WHERE rowid=?", (rowid,))
    conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (?,?)", (rowid, " ".join(terms)))


def _exact(conn, expected):
    """수정 전의 비교. 문서마다 어휘 전체를 읽는다. docsize 행이 없는 문서는 늘 다르다(#980)."""
    return all(
        conn.execute(f"SELECT 1 FROM {bm25.FTS}_docsize WHERE id=?", (doc_key,)).fetchone() is not None and
        [tuple(row) for row in conn.execute(
            f"SELECT offset,term FROM {bm25.VINST} WHERE doc=? ORDER BY offset,term", (doc_key,))]
        == list(enumerate(terms)) for doc_key, terms in expected.items())


def _both(conn, expected):
    """두 대조의 답이 수정 전 비교와 같은지 보고 (답, 문서별 대조의 어휘 전체 읽기 수)를 낸다."""
    answer = _exact(conn, expected)
    assert postings.scan_matches(conn, expected) is answer
    certificate = guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        assert postings.postings_match(conn, certificate, expected) is answer
    finally:
        conn.set_trace_callback(None)
    return answer, sum(1 for sql in seen if _VOCAB_READ.search(sql))


def test_the_scan_also_finds_postings_without_a_document(conn):
    """고른 문서만 보는 훑기는 문서가 없는 자리를 지나치고, ``orphans``는 같은 훑기 한 번으로 찾는다."""
    expected = {1: ["a", "b"]}
    conn.execute(f"INSERT INTO {bm25.DOCS} VALUES (1,'s','n','p',2,''), (3,'s','other','p',1,'')")
    _put(conn, 1, ["a", "b"])
    _put(conn, 3, ["another"])
    assert postings.scan_matches(conn, expected, orphans=True)
    _put(conn, 2, ["stray"])
    assert postings.scan_matches(conn, expected)
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        assert not postings.scan_matches(conn, expected, orphans=True)
    finally:
        conn.set_trace_callback(None)
    assert sum(1 for sql in seen if _VOCAB_READ.search(sql)) == 1
    # 고른 문서가 없으면 색인을 읽지 않는다.
    assert postings.scan_matches(conn, {}, orphans=True)


@pytest.mark.parametrize("limit", [postings.PHRASE_MAX_TERMS, 4])
@pytest.mark.parametrize(("indexed", "same"), [
    (_TERMS, True),
    (["x", *_TERMS], False),
    ([*_TERMS[:4], "x", *_TERMS[4:]], False),
    ([*_TERMS, "x"], False),
    (_TERMS[1:], False),
    (_TERMS[:3] + _TERMS[4:], False),
    (_TERMS[:-1], False),
    (["b", "a", *_TERMS[2:]], False),
    ([*_TERMS[:-2], _TERMS[-1], _TERMS[-2]], False),
    (_TERMS[::-1], False),
    (_TERMS[4:] + _TERMS[:4], False),
    ([*_TERMS[:3], "c", *_TERMS[4:]], False),
    ([], False),
], ids=["same", "extra_first", "extra_middle", "extra_last", "missing_first", "missing_middle", "missing_last",
        "swap_first", "swap_last", "reversed", "rotated", "repeat_count", "empty_index"])
def test_document_check_answers_like_the_vocabulary_scan(conn, monkeypatch, limit, indexed, same):
    monkeypatch.setattr(postings, "PHRASE_MAX_TERMS", limit)
    _put(conn, 1, _TERMS)
    _put(conn, 7, indexed)
    _put(conn, 9, ["other"])
    assert _both(conn, {7: _TERMS}) == (same, 0)
    assert _both(conn, {1: _TERMS, 7: _TERMS, 9: ["other"]}) == (same, 0)


def test_empty_and_unindexed_documents(conn):
    _put(conn, 1, [])
    _put(conn, 2, ["a"])
    assert _both(conn, {}) == (True, 0)
    assert _both(conn, {1: []}) == (True, 0)
    assert _both(conn, {2: []}) == (False, 0)
    # 색인에 없는 문서는 docsize 행이 없다. 토큰이 없는 문서도 색인에 있으면 행이 있다.
    assert _both(conn, {3: ["a"]}) == (False, 0)
    assert _both(conn, {3: [], 1: [], 2: ["a"]}) == (False, 0)


@pytest.mark.parametrize(("changed", "same"), [
    (["a", "b", "c", "a", "b", "c", "a", "b", "c"], True),
    (["a", "b", "c", "a", "c", "b", "a", "b", "c"], False),
    (["a", "b", "c", "a", "b", "c", "c", "b", "a"], False),
    (["a", "b", "c", "a", "b", "c", "x", "y", "z"], False),
])
def test_repeated_chunks_are_checked_without_a_scan(conn, monkeypatch, changed, same):
    """조각이 문서 안에서 되풀이되면 구문만으로는 자리를 정할 수 없다."""
    monkeypatch.setattr(postings, "PHRASE_MAX_TERMS", 3)
    text = ["a", "b", "c"] * 3
    _put(conn, 1, text)
    _put(conn, 2, changed)
    assert _both(conn, {1: text, 2: text}) == (same, 0)


_REPEATED = [["a", "b", "c"], ["a", "c", "b"], ["b", "a", "c"], ["a", "b", "c"]]


@pytest.mark.parametrize(("order", "same"), [
    ((0, 1, 2, 3), True),
    ((3, 1, 2, 0), True),
    ((1, 0, 2, 3), False),
    ((0, 2, 1, 3), False),
    ((0, 1, 3, 2), False),
    ((0, 1, 1, 3), False),
    ((0, 1, 2, 2), False),
    ((0, 1, 2), False),
    ((0, 1, 2, 3, 3), False),
], ids=["same", "equal_chunks_swapped", "swap_first", "swap_middle", "swap_last", "duplicate_replaces_middle",
        "duplicate_replaces_last", "chunk_missing", "chunk_duplicated"])
@pytest.mark.parametrize("repeat", [1, 1000])
def test_chunks_of_repeated_terms_are_not_accepted_out_of_place(conn, monkeypatch, order, same, repeat):
    """모든 용어가 되풀이되는 문서에서 조각의 순서 바꿈, 중복, 누락을 받지 않는다."""
    chunks = _REPEATED if repeat == 1 else [
        [f"{term}{index}" for index in range(repeat) for term in chunk] for chunk in _REPEATED]
    if repeat == 1:
        monkeypatch.setattr(postings, "PHRASE_MAX_TERMS", 3)
    expected = [term for chunk in chunks for term in chunk]
    _put(conn, 1, [term for number in order for term in chunks[number]])
    assert _both(conn, {1: expected}) == (same, 0)


@pytest.mark.parametrize("place", range(12))
def test_same_length_substitution_among_repeated_terms(conn, monkeypatch, place):
    monkeypatch.setattr(postings, "PHRASE_MAX_TERMS", 3)
    expected = [term for chunk in _REPEATED for term in chunk]
    for other in {"a", "b", "c", "x"} - {expected[place]}:
        _put(conn, 1, [*expected[:place], other, *expected[place + 1:]])
        assert _both(conn, {1: expected}) == (False, 0)


def _long_text(kind):
    words = [f"w{index}" for index in range(3000)]
    return {
        "distinct": [f"d{index}" for index in range(9000)],
        "no_unique_term": words + words[::-1] + words[::2] + words[1::2],
        "copied": words * 3,
        "one_term": ["w0"] * 9000,
        "common_tail": [f"d{index}" for index in range(postings.PHRASE_MAX_TERMS)] + ["d0", "d1", "d2"],
    }[kind]


@pytest.mark.parametrize("kind", ["distinct", "no_unique_term", "copied", "one_term", "common_tail"])
def test_long_documents_are_checked_with_bounded_phrases_and_no_scan(conn, kind):
    text = _long_text(kind)
    _put(conn, 1, text)
    certificate = guard.acquire(conn, bm25.FTS, f"main.{bm25.VINST}")
    seen = []
    conn.set_trace_callback(seen.append)
    try:
        assert postings.postings_match(conn, certificate, {1: text})
    finally:
        conn.set_trace_callback(None)
    phrases = [len(re.findall(r"\b[dw]\d+\b", sql)) for sql in seen if " MATCH " in sql]
    assert phrases and max(phrases) <= postings.PHRASE_MAX_TERMS
    assert not any(_VOCAB_READ.search(sql) for sql in seen)
    if kind != "one_term":
        swapped = [*text[:-2], text[-1], text[-2]]
        _put(conn, 1, swapped)
        assert _both(conn, {1: text}) == (False, 0)


def test_anchor_must_stand_once_at_its_own_place(conn, monkeypatch):
    """조각의 구문이 다른 자리에서 맞는 것만으로는 받지 않는다."""
    monkeypatch.setattr(postings, "PHRASE_MAX_TERMS", 2)
    expected = ["p", "q", "r", "s", "t", "u"]
    _put(conn, 1, ["p", "q", "t", "u", "r", "s"])
    assert _both(conn, {1: expected}) == (False, 0)
    _put(conn, 1, expected)
    assert _both(conn, {1: expected}) == (True, 0)


@pytest.mark.parametrize("limit", [2, 3, 5, 64])
def test_random_sequences_answer_like_the_vocabulary_scan(conn, monkeypatch, limit):
    monkeypatch.setattr(postings, "PHRASE_MAX_TERMS", limit)
    rng = random.Random(limit)
    answers = {True: 0, False: 0}
    for _ in range(300):
        expected = rng.choices("abc", k=rng.randint(0, 9)) + rng.sample("uvwxyz", rng.randint(0, 4))
        rng.shuffle(expected)
        indexed = list(expected)
        change = rng.randrange(5)
        if change == 1 and len(indexed) > 1:
            left, right = rng.sample(range(len(indexed)), 2)
            indexed[left], indexed[right] = indexed[right], indexed[left]
        elif change == 2 and indexed:
            cut = rng.randrange(len(indexed))
            indexed = indexed[cut:] + indexed[:cut]
        elif change == 3 and indexed:
            indexed[rng.randrange(len(indexed))] = rng.choice("abcuvwxyz")
        elif change == 4:
            indexed.insert(rng.randint(0, len(indexed)), rng.choice("abcuvwxyz"))
        _put(conn, 5, indexed)
        answer, _ = _both(conn, {5: expected})
        assert answer is (indexed == expected)
        answers[answer] += 1
    assert min(answers.values()) > 50


@pytest.mark.parametrize("damage", ["overlaid", "docsize_missing"])
def test_uncertified_rows_are_read_exactly(conn, damage):
    expected = ["a", "b"]
    if damage == "overlaid":
        # docsize 행을 잃은 게시물 위에 문서가 겹쳐 있다. 토큰 수와 구문은 맞지만 여분 용어가 있다.
        _put(conn, 4, ["ghost", "z"])
        conn.execute(f"DELETE FROM {bm25.FTS}_docsize WHERE id=4")
        conn.execute(f"INSERT INTO {bm25.FTS}(rowid,tokens) VALUES (4,'a b')")
        assert _both(conn, {4: expected}) == (False, 1)
    else:
        _put(conn, 4, expected)
        conn.execute(f"DELETE FROM {bm25.FTS}_docsize WHERE id=4")
        assert _both(conn, {4: expected}) == (False, 0)


@pytest.mark.parametrize("damage", ["none", "extra", "order", "missing"])
@pytest.mark.parametrize(("beyond", "scans"), [(0, 0), (-1, 1)], ids=["checked", "scanned"])
def test_the_cheaper_check_is_used_on_each_side_of_the_boundary(conn, damage, beyond, scans):
    """대조할 토큰의 비용이 색인 크기를 넘을 때만 훑는다. 어느 쪽이든 답은 같다."""
    texts = {1: ["a", "b", "c"], 2: ["c", "d"], 3: []}
    for doc_key, terms in texts.items():
        _put(conn, doc_key, terms)
    changed = {"none": ["c", "d"], "extra": ["c", "d", "x"], "order": ["d", "c"], "missing": ["c"]}[damage]
    _put(conn, 2, changed)
    conn.execute(f"UPDATE {bm25.STATS} SET total_len=?", (5 * postings.SCANNED_PER_CHECKED + beyond,))
    # 토큰 수가 다르면 어느 쪽도 읽기 전에 답이 난다.
    assert _both(conn, texts) == (damage == "none", scans if damage in ("none", "order") else 0)


@pytest.mark.parametrize("total", [None, 0, 1 << 60])
def test_a_wrong_index_size_does_not_change_the_answer(conn, total):
    _put(conn, 1, ["a", "b"])
    if total is None:
        conn.execute(f"DELETE FROM {bm25.STATS}")
    else:
        conn.execute(f"UPDATE {bm25.STATS} SET total_len=?", (total,))
    assert _both(conn, {1: ["a", "b"]})[0] is True
    assert _both(conn, {1: ["b", "a"]})[0] is False
