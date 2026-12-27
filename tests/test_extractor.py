"""
Contract tests for opencrab.ontology.extractor.LLMExtractor.

Covers:
  - _split: paragraph-boundary chunk packing (pure function)
  - _extract_chunk: JSON salvage from raw LLM text + dataclass mapping
  - extract_from_text: per-chunk failure isolation (never crashes the caller)
  - _call_llm: dual backend dispatch (api / cli / auto resolution)

Contract established by reading opencrab/cli.py:358-392 and
opencrab/mcp/tools.py:551-631 (ontology_extract): a malformed or missing LLM
response must degrade gracefully — extract_from_text always returns an
ExtractionResult (never raises), recording per-chunk failures in
`.errors` rather than propagating exceptions.
"""

from __future__ import annotations

import subprocess
import sys
import types
from unittest.mock import MagicMock

import pytest

from opencrab.ontology.extractor import ExtractedEdge, ExtractedNode, LLMExtractor

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

class _FakeMessages:
    def create(self, **kwargs):
        raise AssertionError("test must override .create before calling _call_llm")


class _FakeAnthropicClient:
    def __init__(self, api_key=None):
        self.api_key = api_key
        self.messages = _FakeMessages()


@pytest.fixture
def fake_anthropic_module(monkeypatch):
    """Inject a fake `anthropic` module so backend='api' can be constructed
    without the real SDK installed (it is not a project dependency here)."""
    mod = types.ModuleType("anthropic")
    mod.Anthropic = _FakeAnthropicClient
    monkeypatch.setitem(sys.modules, "anthropic", mod)
    return mod


def _api_response(text):
    return types.SimpleNamespace(content=[types.SimpleNamespace(text=text)])


# ===========================================================================
# _split — 정상 (Normal)
# ===========================================================================

class TestSplitNormal:
    def test_packs_multiple_paragraphs_under_max(self):
        ext = LLMExtractor(backend="cli", chunk_size=20)
        p1, p2, p3 = "A" * 10, "B" * 5, "C" * 15
        text = f"{p1}\n\n{p2}\n\n{p3}"

        chunks = ext._split(text)

        # 줄바꿈까지 세면 앞 두 문단은 17자다. 셋째 문단은 다음 조각에 들어간다.
        assert chunks == [f"{p1}\n\n{p2}", p3]

    def test_single_paragraph_stays_whole(self):
        ext = LLMExtractor(backend="cli", chunk_size=100)
        assert ext._split("just one paragraph") == ["just one paragraph"]


# ===========================================================================
# _split — 오류/설계 결정 (Error / design-intent)
# ===========================================================================

class TestSplitErrors:
    def test_splits_each_oversized_paragraph(self):
        ext = LLMExtractor(backend="cli", chunk_size=3)
        chunks = ext._split("aaaa\n\nbbbb\n\ncccc")
        assert chunks == ["aaa", "a", "bbb", "b", "ccc", "c"]

    def test_splits_without_punctuation_at_limit(self):
        ext = LLMExtractor(backend="cli", chunk_size=20)
        assert ext._split("Z" * 50) == ["Z" * 20, "Z" * 20, "Z" * 10]

    @pytest.mark.parametrize("size", [0, 1])
    def test_unsplittable_character_reports_error(self, size):
        ext = LLMExtractor(backend="cli", chunk_size=size)
        ext._call_llm = MagicMock(return_value="{}")
        result = ext.extract_from_text("e\u0301", "sample")
        assert result.errors and "chunk_size" in result.errors[0]
        ext._call_llm.assert_not_called()


# ===========================================================================
# _split — 엣지 (Edge)
# ===========================================================================

class TestSplitEdges:
    def test_empty_text_returns_single_empty_chunk_not_empty_list(self):
        """빈 문자열의 분할 결과는 빈 문자열 하나다."""
        ext = LLMExtractor(backend="cli", chunk_size=100)
        assert ext._split("") == [""]

    def test_single_char_text(self):
        ext = LLMExtractor(backend="cli", chunk_size=100)
        assert ext._split("x") == ["x"]

    def test_limit_includes_paragraph_separator(self):
        ext = LLMExtractor(backend="cli", chunk_size=10)
        assert ext._split("11111\n\n66666") == ["11111", "66666"]
        assert ext._split("1111\n\n6666") == ["1111\n\n6666"]

    @pytest.mark.parametrize("end", [". ", "! ", "? ", "\n", "\u3002"])
    def test_prefers_sentence_or_line_end(self, end):
        ext = LLMExtractor(backend="cli", chunk_size=7)
        first = "앞" + end + "뒤" + end
        assert ext._split(first + "마지막문장") == [first, "마지막문장"]

    @pytest.mark.parametrize(("size", "expected"), [
        (16, ["주소는 ", "example.com/a?b=", "1 이다 그리고 더"]),
        (10, ["파일은 ", "cli.py 확인"]),
        (6, ["보기는 ", "e.g 문장"]),
        (9, ["가나다. ", "v1.2.3 ", "마바사"]),
        (5, ["값은 ", "3.14다"]),
        (6, ["했다.그리고", " 다음"]),
        (9, ['"Done!" ', "Next word"]),
        (8, ['그는 "OK!"', " 그랬다"]),
        (7, ["앞 ", "(A!)B 뒤"]),
        (8, ["(끝?)다음 ", "문장이다"]),
        (7, ["앞 ", "한글.py 뒤"]),
        (6, ["前!\u201d다음 ", "글이다"]),
        (6, ["Go\uff1f", "Next 글"]),
    ])
    def test_cut_prefers_sentence_then_space_then_character(self, size, expected):
        text = "".join(expected)
        chunks = _sent_bodies(text, size)
        assert chunks == expected
        assert "".join(chunks) == text
        assert all(0 < len(chunk) <= size for chunk in chunks)

    @pytest.mark.parametrize("unit", [
        "e\u0301", "!\ufe0f", "👍🏽", "👩\u200d💻", "🇰🇷", "1\ufe0f\u20e3", "각",
        "가\u11a8", "\U0001f3f4\U000e0067\U000e0062\U000e007f", "\r\n",
    ])
    def test_keeps_combining_marks_and_emoji(self, unit):
        for cut in range(1, len(unit)):
            prefix = "a" * (5 - cut)
            assert _sent_bodies(prefix + unit + "z", 5) == [prefix, unit + "z"]

    @pytest.mark.parametrize("mark", ["!", "\uff01"])
    def test_mark_after_sentence_punctuation(self, mark):
        tail = mark + "\ufe0f끝"
        assert _sent_bodies("좋아" + tail, 3) == ["좋아", tail]


def _sent_bodies(text, size=3000):
    """모델에 보낸 안내문의 고정 구분자 사이에서 본문만 꺼낸다."""
    ext = LLMExtractor(backend="cli", chunk_size=size)
    ext._call_llm = MagicMock(return_value="{}")
    result = ext.extract_from_text(text, "sample")
    assert not result.errors
    bodies = []
    for call in ext._call_llm.call_args_list:
        _, header, rest = call.args[0].partition("\n            Text:\n            ---\n            ")
        body, footer, _ = rest.rpartition("\n            ---\n\n            Respond ONLY")
        assert header and footer
        bodies.append(body)
    return bodies


def test_prompt_keeps_spaces_on_blank_lines_and_at_the_cut():
    assert _sent_bodies("앞\n \t \n뒤") == ["앞\n \t \n뒤"]
    assert _sent_bodies("앞!  다음줄", 4) == ["앞!  ", "다음줄"]


def test_no_whitespace_only_requests():
    a, b = "a" * 3000, "b" * 3000
    assert _sent_bodies(a + " " + b) == [a, b]
    assert _sent_bodies(" \n\t") == []


@pytest.mark.parametrize("indent", ["  ", "\t"])
def test_new_line_keeps_its_indent(indent):
    assert _sent_bodies("앞\n" + indent + "다음줄", 5) == ["앞\n", indent + "다음줄"]
    line = indent + "abcdef"
    assert _sent_bodies("앞\n" + line, 5) == ["앞\n", line[:5], line[5:]]
    assert _sent_bodies("앞! 다음줄", 5) == ["앞! ", "다음줄"]


def test_korean_url_stays_in_one_prompt():
    address = "https://예시.한국/경로"
    assert _sent_bodies(f"주소 {address} 확인 부탁", 20) == [f"주소 {address} ", "확인 부탁"]


@pytest.mark.parametrize("paragraphs", [
    [f"{i:03}" + "가" * 195 for i in range(40)],
    [" ".join(f"w{i:05}" for i in range(1500))],
], ids=["paragraphs", "long"])
def test_prompts_cover_all_text(paragraphs):
    """모델에 실제로 보낸 글을 이으면 문단과 낱말이 순서대로 모두 남는다."""
    chunks = _sent_bodies("\n\n".join(paragraphs))
    assert all(0 < len(chunk) <= 3000 for chunk in chunks)
    assert ("\n\n" if len(paragraphs) > 1 else "").join(chunks) == "\n\n".join(paragraphs)


@pytest.mark.parametrize(("text", "expected_body"), [
    ("  처음\n\n\n끝  ", "처음\n\n끝"), ("가" * 2386, "가" * 2386),
], ids=["paragraphs", "short"])
def test_short_prompt_preserves_paragraph_format(text, expected_body):
    assert _sent_bodies(text) == [expected_body]


# ===========================================================================
# _extract_chunk (JSON salvage + dataclass mapping) — 정상 (Normal)
# ===========================================================================

class TestExtractChunkNormal:
    def test_markdown_fenced_json_is_parsed(self):
        ext = LLMExtractor(backend="cli")
        ext._call_llm = lambda prompt: (
            '```json\n'
            '{"nodes": [{"space": "subject", "node_type": "Agent", '
            '"node_id": "a1", "properties": {"name": "A"}}], "edges": []}\n'
            '```'
        )
        nodes, edges = ext._extract_chunk("chunk text", "src", 0)
        assert nodes == [
            ExtractedNode(space="subject", node_type="Agent", node_id="a1", properties={"name": "A"})
        ]
        assert edges == []

    def test_bare_json_object_is_parsed(self):
        ext = LLMExtractor(backend="cli")
        ext._call_llm = lambda prompt: (
            '{"nodes": [], "edges": [{"from_space": "subject", "from_id": "a", '
            '"relation": "owns", "to_space": "resource", "to_id": "b"}]}'
        )
        nodes, edges = ext._extract_chunk("chunk text", "src", 0)
        assert nodes == []
        assert edges == [
            ExtractedEdge(from_space="subject", from_id="a", relation="owns",
                           to_space="resource", to_id="b", properties={})
        ]

    def test_json_embedded_in_surrounding_prose_is_salvaged(self):
        ext = LLMExtractor(backend="cli")
        ext._call_llm = lambda prompt: (
            'Sure! {"nodes": [{"space": "concept", "node_type": "Concept", '
            '"node_id": "c1"}], "edges": []} Hope that helps.'
        )
        nodes, edges = ext._extract_chunk("chunk text", "src", 0)
        assert [n.node_id for n in nodes] == ["c1"]

    def test_missing_properties_key_defaults_to_empty_dict(self):
        ext = LLMExtractor(backend="cli")
        ext._call_llm = lambda prompt: (
            '{"nodes": [{"space": "subject", "node_type": "Agent", "node_id": "a1"}], "edges": []}'
        )
        nodes, _ = ext._extract_chunk("chunk text", "src", 0)
        assert nodes[0].properties == {}


# ===========================================================================
# _extract_chunk / extract_from_text — 오류 (Error)
# ===========================================================================

class TestExtractChunkErrors:
    def test_no_json_found_returns_empty_without_raising(self):
        ext = LLMExtractor(backend="cli")
        ext._call_llm = lambda prompt: "I could not find any entities here."
        nodes, edges = ext._extract_chunk("chunk text", "src", 0)
        assert (nodes, edges) == ([], [])

    def test_malformed_json_raises_in_extract_chunk(self):
        """_extract_chunk itself does not catch json.JSONDecodeError — the
        catching responsibility belongs to extract_from_text's per-chunk loop."""
        ext = LLMExtractor(backend="cli")
        ext._call_llm = lambda prompt: '{"nodes": [}'
        with pytest.raises(ValueError):  # json.JSONDecodeError is a ValueError subclass
            ext._extract_chunk("chunk text", "src", 0)

    def test_extract_from_text_degrades_gracefully_on_malformed_json(self):
        """Public contract (relied on by cli.py extract and the ontology_extract
        MCP tool): a malformed LLM reply must not crash extract_from_text —
        it is recorded in .errors and extraction continues."""
        ext = LLMExtractor(backend="cli", chunk_size=3000)
        ext._call_llm = lambda prompt: '{"nodes": [}'
        result = ext.extract_from_text("hello world", "src1")
        assert result.nodes == []
        assert result.edges == []
        assert len(result.errors) == 1
        assert "Expecting value" in result.errors[0]

    def test_extract_from_text_survives_backend_exception_per_chunk(self):
        """A backend-level exception (e.g. CLI nonzero exit, API error) for
        one chunk must not abort extraction of other chunks."""
        ext = LLMExtractor(backend="cli", chunk_size=5)
        calls = {"n": 0}

        def flaky_call(prompt):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("backend exploded")
            return '{"nodes": [{"space": "subject", "node_type": "Agent", "node_id": "ok"}], "edges": []}'

        ext._call_llm = flaky_call
        text = "first paragraph long enough\n\nsecond paragraph long enough too"
        result = ext.extract_from_text(text, "src2")

        assert len(result.errors) == 1
        assert "backend exploded" in result.errors[0]
        assert [n.node_id for n in result.nodes] == ["ok"]


# ===========================================================================
# extract_from_text — 엣지 (Edge): de-duplication
# ===========================================================================

class TestExtractFromTextEdges:
    def test_duplicate_node_ids_across_chunks_are_deduplicated(self):
        ext = LLMExtractor(backend="cli", chunk_size=5)
        ext._call_llm = lambda prompt: (
            '{"nodes": [{"space": "subject", "node_type": "Agent", "node_id": "dup"}], "edges": []}'
        )
        text = "para one is long enough\n\npara two is long enough too"
        result = ext.extract_from_text(text, "src3")
        assert [n.node_id for n in result.nodes] == ["dup"]


# ===========================================================================
# _call_llm — 정상 (Normal)
# ===========================================================================

class TestCallLlmNormal:
    def test_api_backend_returns_stripped_reply_text(self, fake_anthropic_module):
        ext = LLMExtractor(api_key="test-key", backend="api", model="test-model")
        ext._client.messages.create = MagicMock(return_value=_api_response("  hello reply  "))
        assert ext._call_llm("prompt") == "hello reply"
        kwargs = ext._client.messages.create.call_args.kwargs
        assert kwargs["model"] == "test-model"
        assert kwargs["messages"] == [{"role": "user", "content": "prompt"}]

    def test_cli_backend_returns_stripped_stdout(self, monkeypatch):
        ext = LLMExtractor(backend="cli")

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="  cli reply  ", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert ext._call_llm("prompt") == "cli reply"

    def test_backend_auto_resolves_to_api_when_key_present(self, monkeypatch, fake_anthropic_module):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "somekey")
        ext = LLMExtractor(backend="auto")
        assert ext.backend == "api"

    def test_backend_auto_resolves_to_cli_when_key_absent(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        ext = LLMExtractor(backend="auto")
        assert ext.backend == "cli"


# ===========================================================================
# _call_llm — 오류 (Error)
# ===========================================================================

class TestCallLlmErrors:
    def test_api_exception_propagates(self, fake_anthropic_module):
        ext = LLMExtractor(api_key="test-key", backend="api")

        def boom(**kwargs):
            raise RuntimeError("api down")

        ext._client.messages.create = boom
        with pytest.raises(RuntimeError, match="api down"):
            ext._call_llm("prompt")

    def test_cli_nonzero_returncode_raises_runtime_error(self, monkeypatch):
        ext = LLMExtractor(backend="cli")

        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="boom detail")

        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="claude CLI exited 1"):
            ext._call_llm("prompt")

    def test_cli_timeout_propagates(self, monkeypatch):
        ext = LLMExtractor(backend="cli")

        def fake_run(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=["claude"], timeout=120)

        monkeypatch.setattr(subprocess, "run", fake_run)
        with pytest.raises(subprocess.TimeoutExpired):
            ext._call_llm("prompt")


# ===========================================================================
# _call_llm — 엣지 (Edge)
# ===========================================================================

class TestCallLlmEdges:
    def test_api_empty_completion_content_raises_index_error(self, fake_anthropic_module):
        """An empty `content` list from the API is not handled specially —
        it surfaces as IndexError, which extract_from_text's per-chunk
        try/except then absorbs into `.errors` (see TestExtractChunkErrors)."""
        ext = LLMExtractor(api_key="test-key", backend="api")
        ext._client.messages.create = MagicMock(return_value=types.SimpleNamespace(content=[]))
        with pytest.raises(IndexError):
            ext._call_llm("prompt")
