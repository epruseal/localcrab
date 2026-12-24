"""#657 -- the local GGUF fallback splits an input over its token limit into
windows and pools the window vectors. It never drops the tail silently.

Design: docs/issue-657-fallback-long-input.md. The fake ``Llama`` counts
tokens per word and, like llama-cpp-python 0.3.29, keeps only the first
``n_batch`` tokens in ``create_embedding`` without a word to the caller. Its
vector says which marker words survived that cut.
"""
from __future__ import annotations

import logging
import math
import re
import sys
import threading
import types

import pytest

from opencrab.stores.llamacpp_embedding import LlamaCppEmbeddingFunction, _middle_cut
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction, fallback_trace

_WAIT = 30.0
LIMIT = 16
MARKERS = ("앞쪽", "가운", "끝쪽")
# One character that costs many tokens.
DENSE = "@"
DENSE_TOKENS = 5
TOO_DENSE = "#"


class _Llama:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.n_batch = min(kwargs["n_ctx"], kwargs.get("n_batch", 512))
        self.texts: list[str] = []
        self.on_embed = None
        self._guard = threading.Lock()
        self.active = 0
        self.max_active = 0

    def tokenize(self, text: bytes) -> list[str]:
        pieces = ["<s>"]
        for part in re.findall(r"[@#]|[^\s@#]+", text.decode("utf-8")):
            if part == DENSE:
                pieces += [part] * DENSE_TOKENS
            elif part == TOO_DENSE:
                pieces += [part] * (LIMIT + 1)
            else:
                pieces += [part[i : i + 4] for i in range(0, len(part), 4)]
        return [*pieces, "</s>"]

    def create_embedding(self, text: str):
        with self._guard:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.texts.append(text)
        if self.on_embed is not None:
            self.on_embed(text)
        kept = self.tokenize(text.encode("utf-8"))[: self.n_batch]
        with self._guard:
            self.active -= 1
        # Not normalised, and the length differs per window: the caller has to
        # normalise each window before it applies the token weights.
        scale = 1.0 + len(self.texts)
        return {"data": [{"embedding": [scale] + [scale * kept.count(m) for m in MARKERS]}]}


@pytest.fixture
def make(tmp_path, monkeypatch):
    fake = types.ModuleType("llama_cpp")
    fake.Llama = _Llama
    monkeypatch.setitem(sys.modules, "llama_cpp", fake)
    gguf = tmp_path / "model.gguf"
    gguf.write_bytes(b"not a real gguf")

    def build(**kw) -> LlamaCppEmbeddingFunction:
        kw.setdefault("idle_unload_seconds", 0)
        kw.setdefault("n_ctx", LIMIT)
        kw.setdefault("dim", 1 + len(MARKERS))
        return LlamaCppEmbeddingFunction(gguf_path=str(gguf), **kw)

    return build


def _words(count: int, separator: str = " ") -> str:
    return separator.join(f"w{i % 100}" for i in range(count))


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector]


# LIMIT counts the two tokens that the tokenizer adds itself.
FITS = LIMIT - 2


def test_input_at_the_limit_is_embedded_whole(make) -> None:
    emb = make()
    text = _words(FITS)
    vectors = emb([text])

    assert emb._llm.texts == [text]
    assert vectors == [_unit([2.0, 0.0, 0.0, 0.0])]


def test_input_one_token_over_the_limit_is_split(make) -> None:
    emb = make()
    text = _words(FITS + 1)
    emb([text])

    assert len(emb._llm.texts) == 2
    assert "".join(emb._llm.texts) == text


@pytest.mark.parametrize(
    "text",
    [
        _words(200),
        _words(200, "\n"),
        "가" * 1000,
        "w " * 100 + DENSE * 40 + " " * 300 + "x" * 90,
        " \n" * 200 + _words(50) + "\n\n" + DENSE,
        DENSE * 3 + "a",
    ],
    ids=["spaces", "newlines", "no-separator", "uneven-density", "blank-run", "tiny-and-dense"],
)
def test_windows_cover_the_whole_text_within_the_limit(make, text) -> None:
    emb = make()
    vectors = emb([text])

    llm = emb._llm
    assert len(vectors) == 1
    assert "".join(llm.texts) == text
    assert len(llm.texts) > 1
    assert all(len(llm.tokenize(part.encode("utf-8"))) <= LIMIT for part in llm.texts)


def test_a_cut_prefers_a_newline_then_a_space(make) -> None:
    emb = make()
    lines = "\n".join(_words(9) for _ in range(2))
    emb([lines, _words(FITS + 6)])

    first, second, third, fourth = emb._llm.texts
    assert first.endswith("\n") and first + second == lines
    assert third.endswith(" ") and not fourth.startswith(" ")


@pytest.mark.parametrize("separator", ["\n", " "])
def test_a_cut_takes_the_separator_nearest_to_the_middle(separator) -> None:
    # 80 characters: the middle is 40 and separators from 30 to 49 are in reach.
    for near, far in ((38, 45), (42, 31)):
        text = "".join(separator if i in (near, far) else "a" for i in range(80))
        assert _middle_cut(text) == near + 1


def test_every_part_of_a_long_text_reaches_the_vector(make) -> None:
    emb = make()
    front, middle, end = MARKERS
    text = " ".join([front, _words(60), middle, _words(60), end])
    [vector] = emb([text])

    assert all(component > 0 for component in vector[1:])
    assert math.isclose(sum(x * x for x in vector), 1.0)


def test_pooling_weights_normalised_windows_by_token_count(make) -> None:
    emb = make()
    # The newline after the marker is the cut, so the two windows differ in size.
    text = " ".join(["w1"] * 8) + " " + MARKERS[0] + "\n" + " ".join(["w2"] * 10)
    [vector] = emb([text])

    llm = emb._llm
    assert len(llm.texts) == 2
    left, right = (len(llm.tokenize(part.encode("utf-8"))) for part in llm.texts)
    assert left != right
    half = math.sqrt(0.5)
    expected = _unit([left * half + right, left * half, 0.0, 0.0])
    assert vector == pytest.approx(expected)


def test_mixed_inputs_keep_their_order_and_count(make) -> None:
    emb = make()
    front, _, end = MARKERS
    vectors = emb([front, _words(40) + " " + end, "w1", _words(40)])

    assert len(vectors) == 4
    assert vectors[0][1] > 0 and vectors[0][3] == 0
    assert vectors[1][1] == 0 and vectors[1][3] > 0
    assert vectors[2][1:] == [0.0, 0.0, 0.0]
    assert vectors[3][1:] == [0.0, 0.0, 0.0]


def test_a_character_over_the_limit_fails_and_returns_the_lease(make) -> None:
    emb = make()
    with pytest.raises(ValueError):
        emb(["ok", "w1 " + TOO_DENSE])

    # Nothing was embedded, and the lease does not leak.
    assert emb._llm.texts == []
    assert emb._inflight == 0
    assert len(emb(["w1"])) == 1


def test_batch_sizes_follow_the_context_length(make) -> None:
    emb = make(n_ctx=600)
    emb([_words(598)])
    kwargs = emb._llm.kwargs

    # llama-cpp-python cuts at n_batch, whose own default is 512.
    assert (kwargs["n_ctx"], kwargs["n_batch"], kwargs["n_ubatch"]) == (600, 600, 600)
    assert len(emb._llm.texts) == 1


def test_another_caller_can_run_between_two_windows(make) -> None:
    emb = make()
    emb(["w1"])
    llm = emb._llm
    llm.texts.clear()

    class _HandOver:
        """Runs a second caller to completion at the first release."""

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.other: threading.Thread | None = None

        def __enter__(self):
            self._lock.acquire()

        def __exit__(self, *exc) -> None:
            self._lock.release()
            if self.other is None:
                self.other = threading.Thread(target=lambda: emb(["query"]), daemon=True)
                self.other.start()
                self.other.join(timeout=_WAIT)

    lock = _HandOver()
    emb._infer_lock = lock
    emb([_words(60)])

    assert lock.other is not None and not lock.other.is_alive()
    position = llm.texts.index("query")
    assert 0 < position < len(llm.texts) - 1
    assert llm.max_active == 1


def test_idle_release_is_refused_between_windows(make) -> None:
    now = [0.0]
    emb = make(idle_unload_seconds=120.0, clock=lambda: now[0])
    emb._timer_factory = lambda delay, fn: types.SimpleNamespace(start=lambda: None)
    answers = []

    class _BetweenWindows:
        """Tries an idle release each time the inference lock is free again."""

        def __enter__(self) -> None:
            pass

        def __exit__(self, *exc) -> None:
            now[0] += 1000.0
            answers.append(emb.release_if_idle())

    emb._infer_lock = _BetweenWindows()
    emb([_words(60)])

    assert len(answers) > 2 and not any(answers)
    assert emb.load_count == 1
    now[0] += 1000.0
    emb._llm.close = lambda: None
    assert emb.release_if_idle() is True


def test_only_a_split_call_logs_and_the_log_has_no_text(make, caplog) -> None:
    emb = make()
    emb(["w1"])
    caplog.set_level(logging.INFO, logger="opencrab.stores.llamacpp_embedding")
    emb(["w1", "w2"])
    assert not caplog.records

    secret = "비밀문장"
    emb(["w1", secret + " " + _words(40)])
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    windows = len(emb._llm.texts) - 3
    assert f"입력 2건 중 1건이 {LIMIT}토큰 초과, 창 {windows}개" in messages[0]
    assert f"창 {windows}개" in messages[1]
    assert not any(secret in message or "w1" in message for message in messages)


def test_a_tokenizer_failure_does_not_carry_the_text(make) -> None:
    emb = make()
    emb(["w1"])

    def fail(text: bytes):
        raise RuntimeError(f'Failed to tokenize: text="{text!r}"')

    emb._llm.tokenize = fail
    with pytest.raises(RuntimeError) as caught:
        emb(["secret"])
    assert "secret" not in str(caught.value)
    # Neither link of the chain may bring the text into a traceback.
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert emb._inflight == 0


class _Dead:
    def __call__(self, input: list[str]) -> list[list[float]]:
        raise TimeoutError("down")

    def name(self) -> str:
        return "kure_v1"


def test_a_failure_in_a_later_window_reaches_the_caller(make) -> None:
    emb = make()
    chain = ResilientEmbeddingFunction(primary=_Dead(), fallback=emb)
    with fallback_trace() as trace:
        emb(["w1"])

        def fail_third(text: str) -> None:  # noqa: ARG001
            if len(emb._llm.texts) == 3:
                raise RuntimeError("decode failed")

        emb._llm.on_embed = fail_third
        with pytest.raises(RuntimeError, match="decode failed"):
            chain([_words(60)])

        assert not trace.last_from_fallback
    assert emb._inflight == 0
    # #89: the fallback did not serve this call, so it counts as a failure.
    assert chain.fallback_calls == 0
    assert chain._usage.snapshot()["fallback_failures"] == 1


def test_the_tail_survives_through_the_resilient_chain(make) -> None:
    chain = ResilientEmbeddingFunction(primary=_Dead(), fallback=make())
    # Longer than the 9000-character window of the remote path as well.
    text = MARKERS[0] + " " + _words(4000) + " " + MARKERS[2]
    with fallback_trace() as trace:
        vectors = chain([text, "w1"])

    assert len(vectors) == 2
    assert vectors[0][1] > 0 and vectors[0][3] > 0
    assert chain.fallback_calls == 1
    assert trace.last_from_fallback
