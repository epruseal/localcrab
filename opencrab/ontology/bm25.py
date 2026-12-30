"""
BM25 keyword search index over ontology node properties.

Operates on the doc store — no external deps.
Provides fast, deterministic keyword matching as a complement to vector search.

BM25 parameters:
  k1 = 1.5  (term frequency saturation)
  b  = 0.75 (length normalisation)
  delta = 1.0 (BM25+ lower bound, #550)
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Container, Iterable, Mapping, Set
from typing import Any

from opencrab.common.provenance import without_object
from opencrab.ontology.code_spell import codes, split_names
from opencrab.ontology.pack_provenance import in_pack_scope, scope_pack_id
from opencrab.ontology.text_cues import (
    HANGUL_RE,
    RARE_NAME,
    RARE_NAME_DOCS,
    SURE_NAMES,
    Form,
    WordCounts,
    WordHits,
    code_phrases,
    names_before_endings,
    names_before_words,
    question_names,
    question_words,
    sure_names,
)
from opencrab.ontology.text_cues import query_terms as _query_terms
from opencrab.ontology.text_cues import tokenize as _tokenize

logger = logging.getLogger(__name__)

# BM25 hyper-parameters
_K1 = 1.5
_B = 0.75
# #550: BM25+ (Lv and Zhai, CIKM 2011). Each query term that the document
# contains adds at least idf * _DELTA, so length normalisation cannot push a
# long document that holds a rare term below short documents that only repeat
# a common term. 1.0 is the fixed value of the paper.
_DELTA = 1.0

# Properties to include when building the text representation of a node
_TEXT_FIELDS = (
    "name",
    "description",
    "text",
    "title",
    "label",
    "summary",
    "content",
    "reason",
    "rationale",
    "change_reason",
    "revision_reason",
    "applicability",
    "limitation",
    "limitations",
    "risk",
    "law",
    "standard",
    "evidence",
    "source",
    "heading_path",
)

# #506: per-node tokenising cut. ``OPENCRAB_BM25_MAX_NODE_CHARS`` <= 0 turns it off.
_MAX_NODE_CHARS_DEFAULT = 65536
_MAX_PROPERTY_TEXT = _MAX_NODE_CHARS_DEFAULT
# Keep the old limit for each head so the node text starts with the old text.
_PROPERTY_HEAD_CHARS = 1200


def max_text_chars_setting() -> int | None:
    """Return the per-node tokenising cut, or ``None`` when the rule is off.

    The memory index reads it per build. The SQLite node index (#541) records
    the value in its ``meta`` table when it is initialised.
    """
    value = int(os.getenv("OPENCRAB_BM25_MAX_NODE_CHARS", str(_MAX_NODE_CHARS_DEFAULT)))
    return value if value > 0 else None


def bm25_idf(n: int, df: int) -> float:
    """Return the IDF of a term with document frequency ``df`` among ``n`` docs."""
    return math.log((n - df + 0.5) / (df + 0.5) + 1)


def _said_names(question: str, df: Mapping[str, int], forms: dict[str, Form]) -> dict[str, list[str]]:
    """The terms with a document in ``df`` that say each name of ``question``: the name and its joined forms.

    The fragments of a word say nothing here, because a similar word has them too. The word of a name
    and an ending ("KT4417용") says the name, and so do its forms (#1379).
    """
    ended, before = names_before_endings(question.lower()), names_before_words(question.lower())
    whole = {term: ended[token] for token, stems in question_words(question.lower()) if token in ended for term in (token, *stems)}
    said: dict[str, list[str]] = {name: [] for name in question_names(question)}
    for term, count in df.items():
        form = forms.get(term)
        # The ASCII part of "LG전자" is a name of the question and also a form of that word (#1154).
        name = term if term in said else whole.get(term, "")
        if not name and form is not None and form.joined:
            name = before.get(form.name, "") if form.other else whole.get(form.name, form.name)
        if count > 0 and name in said:
            said[name].append(term)
    return said


def unread_names(question: str) -> set[str]:
    """Each word of the codes of ``question``, and each code in one word: what the documents with another form say (#1332)."""
    return {word for code in codes(question) for word in (code.name, *code.node_words)}


class RareNames(dict[str, set[str]]):
    """The terms that say each rare name of a question (#1218)."""

    as_asked: frozenset[str] = frozenset()  # The ones that are rare only in the form of the question (#1332).


def rare_names(
    question: str, df: Mapping[str, int], forms: dict[str, Form], as_asked: Mapping[str, int], respelled: Respelled,
) -> RareNames:
    """The rare names of ``question`` that a document has, with the terms of ``df`` that say each (#1218).

    ``df`` counts the documents of the requested packs. The counts of a name and its joined
    forms add up, so a document with two of them counts twice and a name in ``RARE_NAME_DOCS``
    documents or fewer can stay without the mark, but a name in more never gets it.

    ``as_asked`` counts only the documents with the form of the question (#1332). A name that is rare in it stays rare,
    but only for these documents. Else many texts with another form would hide the text that the question names.
    """
    def rare(df: Mapping[str, int], expanded: bool) -> dict[str, set[str]]:
        found = {}
        for name, terms in _said_names(question, df, forms).items():
            if not terms:
                continue
            count = sum(df[t] for t in terms)
            if expanded and count > RARE_NAME_DOCS and len(terms) > 1 and not respelled.df.keys().isdisjoint(terms):
                # 원래 꼴로 이미 센 글에 다른 꼴로 읽은 낱말이 더 있어도 문서 수는 늘지 않는다.
                group = set(terms)
                for original, read in respelled.terms.values():
                    extra = group.intersection(read) - original.keys()
                    if extra:
                        count -= len(extra) - int(group.isdisjoint(original))
            if count <= RARE_NAME_DOCS:
                found[name] = set(terms)
        return found

    every = rare(df, True)
    own = {name: terms for name, terms in rare(as_asked, False).items() if name not in every}
    found = RareNames({**every, **own})
    found.as_asked = frozenset(own)
    return found


def absent_names(question: str, df: Mapping[str, int], forms: dict[str, Form]) -> frozenset[str]:
    """The names of ``question`` that no document of the requested packs holds (#1302). ``df`` is as in ``rare_names``."""
    return frozenset(name for name, terms in _said_names(question, df, forms).items() if not terms)


def common_names(question: str, df: Mapping[str, int], forms: dict[str, Form], rare: RareNames, too_many: bool = False) -> frozenset[str]:
    """The sure names of ``question`` that are not ``rare`` (#1322). ``df`` is as in ``rare_names``.

    ``too_many`` tells that more than ``MOST_RESPELLED`` documents write a code in another form (#1332). ``df`` does not
    have them, or not the ones with a mixed form (#1438). With two codes nobody knows which one has the many documents, so neither is common for that reason.
    """
    said, sure = _said_names(question, df, forms).items(), sure_names(question) - rare.keys()
    many = unread_names(question) if too_many and len(codes(question)) == 1 else set()
    return frozenset(name for name, terms in said if name in sure and (name in many or sum(df[t] for t in terms) > RARE_NAME_DOCS))


def name_marks(terms: Set[str], rare: RareNames, sure: Set[str], as_asked: Set[str] | None = None) -> dict[str, Any]:
    """The marks of a hit whose document has ``terms`` (#1218, #1322). ``rare`` comes from ``rare_names``.

    ``as_asked`` are the terms without another form of a code (``Respelled.as_asked``), when they differ from ``terms``.
    """
    own = terms if as_asked is None else as_asked
    held = sorted(name for name, said in rare.items() if not said.isdisjoint(own if name in rare.as_asked else terms))
    surely = tuple(name for name in held if name in sure)
    return {**({RARE_NAME: True} if held else {}), **({SURE_NAMES: surely} if surely else {})}


def query_idf(n: int, df: dict[str, int], forms: dict[str, Form], present: Container[str] = ()) -> dict[str, float]:
    """Return the IDF of each term in ``df``. ``forms`` comes from ``query_terms`` (#1062, #1154).

    A form of a name or a word has the IDF of the name at most, times its weight.
    A form is often rarer than the name, but it does not say more.

    The documents choose what "250kg이면" is (#1379), as they do for a particle. A document with that word, alone or
    with a particle, shows that it is a word there. Then ``Form.other`` does not count, else a short text with
    "250kg은" would pass the text with the written word. ``present`` has terms of other documents, which ``df`` does not count.
    """
    idf = {}
    words = {form.name for form in forms.values() if form.other}
    says = [*((word, word) for word in words), *((term, form.name) for term, form in forms.items()
            if form.name in words and form.joined and not form.other and HANGUL_RE.search(term))]
    written = {word for term, word in says if df.get(term) or term in present}
    for term, count in df.items():
        if term in forms and forms[term].other and forms[term].name in written:
            continue
        idf[term] = bm25_idf(n, count)
        if term in forms:
            form = forms[term]
            idf[term] = form.weight * min(idf[term], bm25_idf(n, df.get(form.name, 0)))
    return idf


# The places of a term in the share of a name.
ALONE, JOINED, FRAGMENT, READING = 0, 1, 2, 3
LARGEST = (JOINED, READING)  # One term counts, however many the document has.
Slots = dict[str, tuple[str, int]]


def name_slots(forms: dict[str, Form]) -> Slots:
    """Map each term that says a name or a Hangul word of the question to ``(name, place)`` (#1062, #1154)."""
    slots = {term: (form.name, READING if form.reading else JOINED if form.joined else FRAGMENT)
             for term, form in forms.items()}
    slots.update({form.name: (form.name, ALONE) for form in forms.values()})
    return slots


def name_share(alone: Any, joined: Any, fragments: Any, reading: Any, larger: Callable[[Any, Any], Any] = max) -> Any:
    """Return what one document gets for one name or word, in any number of forms (#1062, #1154)."""
    return larger(larger(alone, reading), joined + fragments)


def add_up(parts: Iterable[tuple[str, float]], slots: Slots) -> float:
    """Return the sum of the term scores of one document, with one share for each name in ``slots``.

    The order of ``parts`` is that of the words in the question. ``fsum`` rounds once, so
    that order does not decide between two documents with the same score.
    """
    scores = []
    shares: dict[str, list[float]] = {}
    for term, part in parts:
        if term not in slots:
            scores.append(part)
            continue
        name, place = slots[term]
        share = shares.setdefault(name, [0.0] * 4)
        share[place] = max(share[place], part) if place in LARGEST else share[place] + part
    return math.fsum([*scores, *(name_share(*share) for share in shares.values())])


def bm25_score(
    q_tokens: list[str],
    tf_map: Any,
    idf: dict[str, float],
    dl: float,
    avgdl: float,
    slots: Slots | None = None,
) -> float:
    """Return the BM25 score of one document (#541: shared by both indexes).

    ``q_tokens`` keeps the query order and duplicates. ``tf_map`` maps a term to
    its count in the document. The memory index and the SQLite node index call
    this one function, so both give the same float.

    #550: a term with ``tf > 0`` also adds ``idf * _DELTA`` (BM25+). A term
    with ``tf == 0`` adds nothing, so the set of documents that score above 0
    does not change.

    ``slots`` (``name_slots``) are the terms that say one name or word (#1062, #1154).
    """
    parts = []
    for term in q_tokens:
        if term not in idf:
            continue
        tf = tf_map.get(term, 0)
        if tf <= 0:
            continue
        term_idf = idf[term]
        numerator = tf * (_K1 + 1)
        denominator = tf + _K1 * (1 - _B + _B * dl / max(avgdl, 1))
        parts.append((term, term_idf * (numerator / denominator + _DELTA)))
    return add_up(parts, slots or {})


# #1332: a code that more documents of the scope write in another form is left as it is, because the search reads each of them again.
MOST_RESPELLED = 300


_REST_OF_WORD = re.compile(r"\w*")


class Respelled:
    """The documents that write a code of the question in another form, read in the form of the question (#1332).

    ``add`` takes the terms of a document and its text. ``df`` is then the number of documents that each term
    gets in addition. It also counts the sure names that the question splits ("kt4417" for "KT-4417").
    ``own_df`` counts these names only in the documents with the form of the question.
    """

    def __init__(self, question: str, q_terms: Iterable[str]) -> None:
        self._question, self._q_terms, self._names = question, frozenset(q_terms), split_names(question)
        self.df: Counter[str] = Counter()
        self.own_df: Counter[str] = Counter()
        self.terms: dict[Any, tuple[Counter[str], Counter[str]]] = {}
        self._said: dict[Any, tuple[set[str], set[str]]] = {}

    def add(self, key: Any, terms: Iterable[str], text: str, stored: Callable[[str], str] = str) -> None:
        own = read = Counter(terms)
        said = [(code, ways) for code in codes(self._question) if code.name in self._names and (ways := code.said(text))]
        names, as_asked = {code.name for code, _ways in said}, {code.name for code, ways in said if code.asked.lower() in ways}
        for code in codes(self._question):
            # Only the words of the code change, so the other words of a long text are not split again.
            lost: list[str] = []
            got: list[str] = []
            for match in code.found(text):
                end = _REST_OF_WORD.match(text, match.end())[0]  # type: ignore[index]
                lost += _tokenize(match[0] + end)
                got += _tokenize(code.asked + end)
            if lost != got:
                read = read + Counter(map(stored, got))
                read.subtract(map(stored, lost))
                read, text = +read, code.read(text)
        self.df.update((read.keys() & self._q_terms) - own.keys())
        self.df.update(names)
        self.own_df.update(as_asked)
        self.terms[key], self._said[key] = (own, read), (names, as_asked)

    def held(self, key: Any) -> set[str]:
        """Each term that the document has in one of the two readings, and its split names."""
        own, read = self.terms[key]
        return (own.keys() | read.keys()) - self._names | self._said[key][0]

    def as_asked(self, key: Any) -> set[str]:
        """``held`` without the forms that the question does not have. "KT4417" does not say "KT-4417" here."""
        return self.terms[key][0].keys() - self._names | self._said[key][1]

    def score(self, key: Any, q_tokens: list[str], idf: dict[str, float], avgdl: float, slots: Slots) -> float:
        """The better score of the two readings, so another form never costs a document its place."""
        return max(bm25_score(q_tokens, tf, idf, tf.total(), avgdl, slots) for tf in self.terms[key])


def says_phrase(tokens: list[str], counts: Mapping[str, int], phrases: Mapping[str, Set[tuple[str, ...]]]) -> bool:
    """Whether ``tokens`` have one of ``phrases`` (``code_phrases``). ``counts`` are their counts."""
    ends = phrases.keys() & counts.keys()
    return bool(ends) and any(
        token in ends and any(tuple(tokens[max(0, at - len(before)):at]) == before for before in phrases[token])
        for at, token in enumerate(tokens))


def _flatten_property_text(value: Any, tails: list[str], depth: int = 0) -> list[str]:
    """Return the original parts and collect the tails of long strings."""
    if value is None or depth > 2:
        return []
    if isinstance(value, str):
        value = value[:_MAX_PROPERTY_TEXT]
        head = value[:_PROPERTY_HEAD_CHARS]
        if len(value) > len(head):
            start = len(head)
            # Repeat up to 64 characters of a word that crosses the cut.
            if re.match(r"\w", value[start]) and (word := re.search(r"\w+\Z", head[-64:])):
                start -= len(word[0])
            tails.append(value[start:])
        return [head]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, list):
        parts: list[str] = []
        for item in value[:50]:
            parts.extend(_flatten_property_text(item, tails, depth + 1))
        return parts
    if isinstance(value, dict):
        parts = []
        for key, item in list(value.items())[:80]:
            parts.append(str(key).replace("_", " "))
            parts.extend(_flatten_property_text(item, tails, depth + 1))
        return parts
    return _flatten_property_text(str(value), tails, depth)


def _node_text(node: dict[str, Any]) -> str:
    """Build a flat text string from a node document for indexing."""
    props = without_object(node.get("properties") or {})
    parts: list[str] = []
    # Include node_id and node_type as searchable terms
    if node.get("node_id"):
        parts.append(str(node["node_id"]).replace("_", " ").replace("-", " "))
    if node.get("node_type"):
        parts.append(str(node["node_type"]))
    for field in _TEXT_FIELDS:
        val = props.get(field)
        if val:
            parts.append(str(val))
    tails: list[str] = []
    for key, val in props.items():
        if key in _TEXT_FIELDS:
            continue
        parts.append(str(key).replace("_", " "))
        parts.extend(_flatten_property_text(val, tails))
    parts.extend(sorted(tails, key=len))
    return " ".join(parts)


class BM25Index:
    """
    In-memory BM25 index built from a list of node documents.

    Usage:
        index = BM25Index.build(doc_store.list_nodes(limit=10000))
        results = index.search("machine learning", pack_ids=["my-pack"], limit=10)

    The index is a build-time snapshot. ``build`` computes token lists and
    pack membership (``_pack_buckets``) once. Do not mutate the input nodes
    afterwards. ``search`` re-checks each candidate's pack against the
    requested scope, so a node moved out of a pack never appears for it. A
    node moved into a pack stays invisible until a rebuild.

    #781: a search takes N, the average length and each query term's document
    frequency from the documents of the requested packs only. Documents of
    other packs in the index do not change its results or scores.
    """

    def __init__(self) -> None:
        self._docs: list[dict[str, Any]] = []       # raw node docs
        self._tokens: list[list[str]] = []           # tokenised docs
        # #411: scope_pack_id -> ascending doc positions. Lets a search walk
        # only the requested packs' documents instead of the whole index.
        self._pack_buckets: dict[str, list[int]] = {}
        # #781: N, avgdl and df come from the requested packs at search time, so the
        # index keeps no corpus-wide statistics.
        # Build-time fingerprint of the source doc set; consumers compare it
        # against the live store fingerprint to decide whether to rebuild.
        self._fingerprint: tuple[int, str] = (0, "")
        self._max_text_chars: int | None = None

    # ------------------------------------------------------------------
    # Build
    # ------------------------------------------------------------------

    @classmethod
    def build(
        cls,
        nodes: list[dict[str, Any]],
        fingerprint: tuple[int, str] | None = None,
        *,
        max_text_chars: int | None = None,
    ) -> BM25Index:
        """
        Build a BM25 index from a list of node dicts.

        Each dict must have at least 'node_id', 'space', 'node_type'.
        Properties are read from the 'properties' sub-dict.

        fingerprint: optional override for the recorded staleness fingerprint
        (see ``fingerprint`` property). Pass the doc store's whole-table
        ``bm25_fingerprint()`` here so the recorded value means "the store
        looked like this when the index was (re)built", not "these are the
        (possibly capped) N nodes we happened to index" (#63) — the two stop
        being comparable once the corpus exceeds the indexing cap otherwise,
        and every query would schedule a rebuild forever. Defaults to
        ``compute_fingerprint(nodes)`` for callers with no store probe (e.g.
        tests, or one-off CLI builds from an already-fetched node list).

        max_text_chars: when set, only the first ``max_text_chars`` characters
        of each node's ``_node_text`` are tokenised (#506). The index keeps
        every node object as given, so a hit returns the full ``text`` and
        ``properties``. Which nodes match and their scores follow the tokenised
        part.
        """
        idx = cls()
        idx._docs = nodes
        idx._max_text_chars = max_text_chars
        # #506: one str object per distinct token. A per-document tokenize()
        # result holds a fresh str for every occurrence, which made the token
        # lists most of the index's memory. Sharing leaves scores unchanged.
        vocab: dict[str, str] = {}
        idx._tokens = [
            [
                vocab.setdefault(tok, tok)
                for tok in _tokenize(_node_text(n)[:max_text_chars])
            ]
            for n in nodes
        ]
        del vocab
        for pos, node in enumerate(nodes):
            pid = scope_pack_id(node)
            if pid is not None:
                idx._pack_buckets.setdefault(pid, []).append(pos)

        idx._fingerprint = fingerprint if fingerprint is not None else compute_fingerprint(nodes)
        logger.debug("BM25Index built: %d nodes, %d packs", len(nodes), len(idx._pack_buckets))
        return idx

    @property
    def fingerprint(self) -> tuple[int, str]:
        return self._fingerprint

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        spaces: list[str] | None = None,
        limit: int = 10,
        *,
        pack_ids: list[str],
        include_unpackaged: bool = False,
        exclude_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Return top-k nodes ranked by BM25 score.

        Parameters
        ----------
        query:
            Search text.
        spaces:
            Optional space filter.
        limit:
            Maximum results.
        pack_ids:
            REQUIRED (#256). The readable pack scope (#147). Docs whose
            pack_id is not in it are skipped, and so are docs with no
            pack_id. An EMPTY list means nothing matches -- it is not "no
            filter" (#147 contract, unchanged). This index is a
            process-wide singleton holding every user's nodes, so this
            filter is the only thing separating them; there is no per-user
            index. There used to be a ``None`` default here, which made an
            unscoped call like ``search(query, limit=10)`` compile fine and
            silently search nothing -- a trap that #256 removes by making
            the parameter keyword-only with no default, so an omitted
            ``pack_ids`` now raises ``TypeError`` at the call site instead
            of returning an empty result.
        include_unpackaged:
            IGNORED (#147). Kept for signature compatibility. Data belonging
            to no pack is outside every read scope (#143 invariant 5), so
            passing True does not surface legacy rows.
        exclude_prefix:
            #810 HS1 (design 6.3): documents whose node id starts with this
            prefix are not candidates. They still count in the statistics. The
            cut comes after the exclusion, so an excluded document never takes
            the place of another hit.
        """
        scored, marks, counts, common = self._scored(query, spaces, pack_ids, exclude_prefix)

        def shown(found: list[tuple[int, float]]) -> list[dict[str, Any]]:
            return [{**self._hit(i, score), **marks.get(i, {})} for i, score in found]

        hits, behind = shown(scored[:limit]), []
        if limit > 0:
            behind = shown([(i, score) for i, score in scored[limit:] if SURE_NAMES in marks.get(i, {})])
        return WordHits(hits, counts, more=behind, common_names=common)

    def _scored(
        self, query: str, spaces: list[str] | None, pack_ids: list[str],
        exclude_prefix: str | None = None,
    ) -> tuple[list[tuple[int, float]], dict[int, dict[str, Any]], WordCounts, frozenset[str]]:
        """``(position, score)`` of each match, best first, ties by position.

        Also the name marks by position (``name_marks``), the document counts (#1305) and the
        common sure names (#1322).
        """
        q_tokens, forms = _query_terms(query)
        if not q_tokens or not self._docs:
            return [], {}, (0, {}), frozenset()

        # #147: an empty scope means "nothing is readable", never "no filter".
        # include_unpackaged is accepted for signature compatibility but is
        # not honoured -- rows outside every pack are outside every read
        # scope (#143 invariant 5).
        _pack_set: set[str] = set(pack_ids or ())
        q_set = set(q_tokens)

        # #781: N, the total length and the document frequency count every
        # document of the requested packs, also those the space filter drops.
        n_docs = 0
        total_len = 0
        df: Counter[str] = Counter()
        candidates: list[tuple[int, dict[str, int], int]] = []
        phrases = code_phrases(query)
        written: list[int] = []  # The documents with another form of a code, also those that the filters below drop.
        dropped: set[int] = set()

        # #411: walk only the documents of the requested packs. The bucket is
        # a build-time snapshot, so each candidate's pack is re-checked with
        # the same strict rule (see the class docstring).
        for pack_id in _pack_set:
            for i in self._pack_buckets.get(pack_id, ()):
                doc = self._docs[i]
                # Pack filter (#147). Unconditional: an EMPTY pack set never
                # reaches this loop, and a document with no pack_id is in no
                # bucket. The index is a process-wide singleton holding every
                # user's nodes; isolation rests on this scope check.
                if not in_pack_scope(doc, _pack_set):
                    continue
                toks = self._tokens[i]
                n_docs += 1
                total_len += len(toks)
                counts = Counter(toks)
                tf = {term: counts[term] for term in q_set if term in counts}
                df.update(tf.keys())
                if phrases and says_phrase(toks, counts, phrases):
                    written.append(i)
                # Space filter
                if (spaces and doc.get("space") not in spaces) or (
                        exclude_prefix is not None and str(doc.get("node_id") or "").startswith(exclude_prefix)):
                    dropped.add(i)
                elif tf:
                    candidates.append((i, tf, len(toks)))

        if not n_docs:
            return [], {}, (0, {}), frozenset()
        avgdl = total_len / n_docs
        respelled = Respelled(query, q_set)
        if too_many := len(written) > MOST_RESPELLED:  # Without the mixed forms they can be few (#1438).
            phrases = code_phrases(query, mixed=False)
            written = [i for i in written if says_phrase(self._tokens[i], Counter(self._tokens[i]), phrases)]
        if len(written) <= MOST_RESPELLED:
            for i in written:
                respelled.add(i, self._tokens[i], _node_text(self._docs[i])[:self._max_text_chars])
        own_df = {**df, **respelled.own_df}
        df.update(respelled.df)
        idf = query_idf(n_docs, df, forms)
        slots = name_slots(forms)
        scores: list[tuple[int, float]] = []
        candidates = [each for each in candidates if each[0] not in respelled.terms]
        for i in respelled.terms.keys() - dropped:
            candidates.append((i, dict.fromkeys(respelled.held(i), 1), 0))
        for i, tf, dl in candidates:
            if i in respelled.terms:
                score = respelled.score(i, q_tokens, idf, avgdl, slots)
            else:
                score = bm25_score(q_tokens, tf, idf, dl, avgdl, slots)
            if score > 0:
                scores.append((i, score))

        # Ties keep ascending document position, as the old stable
        # reverse-sort over a position-ordered scan did.
        scores.sort(key=lambda x: (-x[1], x[0]))
        marks: dict[int, dict[str, Any]] = {}
        if rare := rare_names(query, df, forms, own_df, respelled):
            sure = sure_names(query)
            marks = {i: mark for i, tf, _dl in candidates if (mark := name_marks(
                tf.keys(), rare, sure, respelled.as_asked(i) if i in respelled.terms else None))}
        return scores, marks, (n_docs, df), common_names(query, df, forms, rare, too_many)

    def _hit(self, idx: int, score: float) -> dict[str, Any]:
        doc = self._docs[idx]
        # #147: the same strict rule the filter above used. Reporting a
        # pack_id derived by a looser rule than the one that admitted the
        # row would put a value in the response that no access decision
        # was ever made on.
        return {
            "node_id": doc.get("node_id"),
            "space": doc.get("space"),
            "node_type": doc.get("node_type"),
            "score": round(score, 4),
            "properties": doc.get("properties") or {},
            "text": _node_text(doc),
            "pack_id": scope_pack_id(doc),
        }

    def __len__(self) -> int:
        return len(self._docs)


def node_size(node: dict[str, Any]) -> int:
    """Return the stored-JSON length of a node's properties (the #506 window unit).

    The SQL doc stores write ``dump_props`` text, which escapes non-ASCII
    characters. This function measures the same text. A value that JSON cannot
    carry, such as a ``datetime``, counts as its
    ``str``. A size that cannot be measured at all falls back to ``repr``, so
    sizing never fails an index build. PostgreSQL JSONB does not escape
    non-ASCII, so the unit is a per-backend estimate.
    """
    props = node.get("properties") or {}
    try:
        return len(json.dumps(props, ensure_ascii=True, default=str))
    except (TypeError, ValueError):
        return len(repr(props))


def trim_to_budget(
    nodes: list[dict[str, Any]],
    *,
    max_chars: int | None,
) -> list[dict[str, Any]]:
    """Return the nodes the #506 budget loop keeps, in the order given.

    The loop keeps a node when the sum of ``node_size`` over the nodes kept
    before it is below ``max_chars``. ``None`` keeps every node.
    ``LocalSQLDocStore.list_nodes_within_budget`` runs the same loop in SQL, and
    a test pins that the two agree.
    """
    kept: list[dict[str, Any]] = []
    total = 0
    for node in nodes:
        if max_chars is not None and total >= max_chars:
            break
        kept.append(node)
        total += node_size(node)
    return kept


def compute_fingerprint(nodes: list[dict[str, Any]]) -> tuple[int, str]:
    """Return ``(doc_count, max_timestamp)`` used for stale-cache detection.

    ``max_timestamp`` falls back to the empty string when nodes lack
    ``updated_at`` / ``ingested_at`` keys; the count alone is still a useful
    signal in that case.
    """
    count = len(nodes)
    latest = ""
    for node in nodes:
        for key in ("updated_at", "ingested_at"):
            value = node.get(key) if isinstance(node, dict) else None
            if value and isinstance(value, str) and value > latest:
                latest = value
    return count, latest
