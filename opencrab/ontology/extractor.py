"""
LLM-based entity and relationship extractor for MetaOntology.

Given raw text, calls Claude to extract nodes and edges in 9-Space grammar
format, then writes them into the ontology stores.
"""

from __future__ import annotations

import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from opencrab.common.text import read_text_file
from opencrab.grammar import causal
from opencrab.grammar.manifest import SPACES
from opencrab.grammar.meanings import NODE_TYPE_MEANINGS, describe_meanings
from opencrab.observability.error_origin import with_log_reason
from opencrab.schemas.loader import installed_schemas, load_type_schema, required_properties

logger = logging.getLogger(__name__)


def _inside_character(text: str, pos: int, start: int) -> bool:
    """Keep marks, Hangul syllables and emoji sequences together at a cut."""
    left, right = text[pos - 1], text[pos]
    if (
        unicodedata.category(right).startswith("M")
        or "\u200d" in (left, right)
        or "\U0001f3fb" <= right <= "\U0001f3ff"  # Skin tone
        or "\U000e0020" <= right <= "\U000e007f"  # Flag tags
        or (left == "\r" and right == "\n")
    ):
        return True
    if "\U0001f1e6" <= right <= "\U0001f1ff":
        # Regional indicators form flag pairs from the start of the run.
        i = pos
        while i > start and "\U0001f1e6" <= text[i - 1] <= "\U0001f1ff":
            i -= 1
        return (pos - i) % 2 == 1
    if "\u1160" <= right <= "\u11a7":
        return "\u1100" <= left <= "\u11a7"
    if "\u11a8" <= right <= "\u11ff":
        return "\u1160" <= left <= "\u11ff" or "\uac00" <= left <= "\ud7a3"
    return False


_CLOSE = r"""["'\u2019\u201d)\]}\u3009\u300b\u300d\u300f\u3011\uff09]*+"""
_BREAK = re.compile(rf"\n|[\u3002\uff01\uff1f]{_CLOSE}|[.!?]{_CLOSE}(?=\s|\Z)|(?P<space>\s)")


def _cut(text: str, start: int, limit: int) -> int:
    """Prefer a sentence or line end, then whitespace, then a character boundary."""
    end = start + limit
    preferred = space = None
    # Let the lookahead see the character just past the limit.
    for match in _BREAK.finditer(text, start, end + 1):
        pos = match.end()
        if pos > end or _inside_character(text, pos, start):
            continue
        # Keep spaces after punctuation, but leave indentation on the next line.
        if match["space"] and (match.start() != preferred or text[match.start() - 1] == "\n"):
            space = pos
        else:
            preferred = pos
    if preferred:
        return preferred
    # Keep indentation with the first word even when that word exceeds the limit.
    line_start = start == 0 or text[start - 1] == "\n"
    if space and not (line_start and text[start:space].isspace()):
        return space
    while end > start and _inside_character(text, end, start):
        end -= 1
    if end <= start:
        raise ValueError("chunk_size is too small for one character")
    return end


def _required_hint(schema: dict[str, Any] | None) -> str:
    """Show the required keys, their allowed values and any non-string types."""
    fields = []
    for key, spec in required_properties(schema or {}).items():
        details = []
        kind = spec.get("type")
        if kind and kind != "string":
            details.append(str(kind))
        if isinstance(values := spec.get("enum"), list):
            details.extend(map(str, values))
        fields.append(f"{key} ({', '.join(details)})" if details else key)
    return f", required properties: {', '.join(fields)}" if fields else ""


def _grammar_text() -> str:
    """The grammar for the extraction prompt: the canonical tables and the installed types (#1135)."""
    installed = installed_schemas()
    lines = ["Spaces and their node types:"]
    for space, spec in SPACES.items():
        lines.append(f"{space}: {spec['description']}")
        lines.extend(
            f"  {name}: {NODE_TYPE_MEANINGS[name]['meaning']}" + _required_hint(load_type_schema(name))
            for name in spec["node_types"]
        )
        lines.extend(
            f"  {name}: type of the schema pack {own.get('pack') or '(no name)'}" + _required_hint(own)
            for name, own in installed.items() if own["space"] == space
        )
    lines += ["", "Relations, written as: from_space relation to_space: meaning"]
    for edge in describe_meanings()["relations"]:
        note = f" {edge['note']}" if "note" in edge else ""
        lines.append(f"  {edge['from_space']} {edge['relation']} {edge['to_space']}: {edge['meaning']}{' (causal)' if edge.get('causal') else ''}{note}")
    return "\n".join(lines)


@dataclass
class ExtractedNode:
    space: str
    node_type: str
    node_id: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractedEdge:
    from_space: str
    from_id: str
    relation: str
    to_space: str
    to_id: str
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractionResult:
    source_id: str
    nodes: list[ExtractedNode]
    edges: list[ExtractedEdge]
    errors: list[str] = field(default_factory=list)
    skipped_empty: bool = False

    @property
    def total(self) -> int:
        return len(self.nodes) + len(self.edges)


class LLMExtractor:
    """
    Extracts ontology nodes and edges from text using Claude.

    Parameters
    ----------
    api_key:
        Anthropic API key. Defaults to ANTHROPIC_API_KEY env var.
        Unused when backend='cli'.
    model:
        Claude model to use for extraction (API backend only).
    chunk_size:
        Maximum number of code points per text chunk.
    backend:
        'api'  — call Anthropic SDK directly (requires api_key / ANTHROPIC_API_KEY).
        'cli'  — call the locally-installed `claude -p` CLI (uses existing
                 subscription auth, no API key needed).
        'auto' — use 'api' if ANTHROPIC_API_KEY is set, else fall back to 'cli'.
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str = "claude-haiku-4-5-20251001",
        chunk_size: int = 3000,
        backend: str = "auto",
    ) -> None:
        resolved_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")

        if backend == "auto":
            backend = "api" if resolved_key else "cli"

        self.backend = backend
        self.model = model
        self.chunk_size = chunk_size

        if self.backend == "api":
            import anthropic
            self._client = anthropic.Anthropic(api_key=resolved_key)
        else:
            self._client = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def extract_from_text(self, text: str, source_id: str) -> ExtractionResult:
        """Extract nodes and edges from a single text document."""
        try:
            chunks = self._split(text)
        except ValueError as exc:
            return ExtractionResult(source_id, [], [], errors=[str(exc)])
        all_nodes: list[ExtractedNode] = []
        all_edges: list[ExtractedEdge] = []
        errors: list[str] = []

        for i, chunk in enumerate(chunks):
            try:
                nodes, edges = self._extract_chunk(chunk, source_id, chunk_index=i)
                all_nodes.extend(nodes)
                all_edges.extend(edges)
            except Exception as exc:
                logger.warning("Chunk %d extraction failed: %s", i, exc)
                errors.append(str(exc))

        # De-duplicate nodes by node_id
        seen: set[str] = set()
        unique_nodes = []
        for n in all_nodes:
            if n.node_id not in seen:
                seen.add(n.node_id)
                unique_nodes.append(n)

        return ExtractionResult(
            source_id=source_id,
            nodes=unique_nodes,
            edges=all_edges,
            errors=errors,
        )

    def extract_from_file(self, path: str | Path) -> ExtractionResult:
        """Extract ontology elements from a file."""
        p = Path(path)
        text, _ = read_text_file(p)
        source_id = str(p.resolve())
        if not text.strip():
            return ExtractionResult(source_id, [], [], skipped_empty=True)
        return self.extract_from_text(text, source_id=source_id)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _split(self, text: str) -> list[str]:
        """Pack paragraphs, split long ones and omit whitespace-only chunks."""
        if self.chunk_size < 1:
            raise ValueError("chunk_size must be positive")
        chunks: list[str] = []
        current = ""
        stripped = text.strip()
        if not stripped:
            return [] if text else [""]
        paragraphs = re.split(r"\n{2,}", stripped)
        for para in paragraphs:
            if current and len(current) + 2 + len(para) > self.chunk_size:
                chunks.append(current)
                current = ""
            start = 0
            while len(para) - start > self.chunk_size:
                end = _cut(para, start, self.chunk_size)
                chunks.append(para[start:end])
                start = end
            current = current + "\n\n" + para if current else para[start:]
        if current:
            chunks.append(current)
        return [chunk for chunk in chunks if chunk.strip()]

    def _call_llm(self, prompt: str) -> str:
        """Dispatch prompt to the configured LLM backend and return raw text."""
        if self.backend == "api":
            response = self._client.messages.create(
                model=self.model,
                max_tokens=2048,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text.strip()

        # CLI backend — subprocess call to `claude -p`
        import subprocess
        result = subprocess.run(
            [
                "claude", "-p",
                "--output-format", "text",
                "--no-session-persistence",
            ],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            reason = f"claude CLI exited {result.returncode}"
            raise with_log_reason(RuntimeError(f"{reason}: {result.stderr[:300]}"), reason)
        return result.stdout.strip()

    def _extract_chunk(
        self, chunk: str, source_id: str, chunk_index: int
    ) -> tuple[list[ExtractedNode], list[ExtractedEdge]]:
        """Send one chunk to Claude without changing its whitespace."""
        prompt = f"""
            You are an expert knowledge graph builder using the MetaOntology OS grammar.

            {_grammar_text()}

            Source file: {source_id}

            Analyze the following text and extract ALL meaningful entities (nodes) and
            relationships (edges) according to the grammar above.

            Rules:
            - node_id must be a stable snake_case identifier (e.g. "alexlee_agent", "albabot_project")
            - Only use spaces and node_types listed in the grammar
            - Only use relations listed in the grammar for the given space pair
            - Use a relation marked (causal) only when the text says that one thing changes the other
            - Extract at least 3-5 nodes if there is meaningful content
            - If no clear entities exist, return empty arrays

            Text:
            ---
            {chunk}
            ---

            Respond ONLY with valid JSON in this exact format:
            {{
              "nodes": [
                {{"space": "subject", "node_type": "Agent", "node_id": "example_agent", "properties": {{"name": "Example", "description": "..."}}}}
              ],
              "edges": [
                {{"from_space": "subject", "from_id": "example_agent", "relation": "owns", "to_space": "resource", "to_id": "example_project", "properties": {{}}}}
              ]
            }}
        """.strip()

        raw = self._call_llm(prompt)

        # Extract JSON block if wrapped in markdown
        json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
        if json_match:
            raw = json_match.group(1)
        elif raw.startswith("{"):
            pass
        else:
            # Try to find first { ... }
            brace_match = re.search(r"\{.*\}", raw, re.DOTALL)
            if brace_match:
                raw = brace_match.group(0)
            else:
                logger.debug("No JSON found in LLM response for chunk %d", chunk_index)
                return [], []

        data = json.loads(raw)
        nodes = [
            ExtractedNode(
                space=n["space"],
                node_type=n["node_type"],
                node_id=n["node_id"],
                properties=n.get("properties", {}),
            )
            for n in data.get("nodes", [])
        ]
        edges = [
            ExtractedEdge(
                from_space=e["from_space"],
                from_id=e["from_id"],
                relation=e["relation"],
                to_space=e["to_space"],
                to_id=e["to_id"],
                properties=e.get("properties", {}),
            )
            for e in data.get("edges", [])
        ]
        # #1091: a model took these relations out of the text, whatever the model says about them.
        # An edge with a value of a wrong type stays as it is. The write refuses that edge only.
        for edge in edges:
            triple = (edge.from_space, edge.relation, edge.to_space)
            if (all(isinstance(name, str) for name in triple) and causal.is_causal(*triple)
                    and (not edge.properties or isinstance(edge.properties, dict))):
                edge.properties = {**(edge.properties or {}), causal.METHOD: causal.MODEL_EXTRACTION}
        return nodes, edges
