"""공간을 지정한 질의는 지정하지 않은 질의와 같은 경고를 준다(#1191)."""

from __future__ import annotations

import json

import pytest

from opencrab.grammar.manifest import SPACES
from tests.test_issue1128_leg_failures import (  # noqa: F401
    _NO_TEXT,
    _NO_VECTOR,
    _empty_bm25,
    ask,
    cli,
    quiet,
    rest,
    world,
)

ALL = list(SPACES)


def _warnings(answer):
    return answer.get("warnings", []), answer.get("spaces_filter_warnings", [])


def _ranks(answer):
    return [(hit["node_id"], hit["score"]) for hit in answer["results"]]


@pytest.mark.parametrize("entry", [ask, None], ids=["mcp", "rest"])
def test_a_space_adds_no_warning_and_every_space_changes_no_result(world, monkeypatch, entry):  # noqa: F811
    send = entry or (lambda w, **args: rest(w, monkeypatch, **args))
    plain, every, one = send(world), send(world, spaces=ALL), send(world, spaces=["evidence"])
    assert plain["results"] and _ranks(every) == _ranks(plain)
    assert one["results"] and {i for i, _ in _ranks(one)} <= {i for i, _ in _ranks(plain)}
    assert _warnings(plain) == _warnings(every) == _warnings(one) == ([], [])


def test_a_wrong_space_name_still_gives_its_own_warning(world, monkeypatch):  # noqa: F811
    one, wrong = (rest(world, monkeypatch, spaces=spaces) for spaces in (["evidence"], ["evidence", "nowhere"]))
    [line] = wrong["warnings"]
    assert "nowhere" in line and _ranks(wrong) == _ranks(one)


def test_the_command_line_adds_no_warning(world, monkeypatch):  # noqa: F811
    answers = []
    for options in ((), ("--spaces", ",".join(ALL)), ("--spaces", "evidence")):
        done = cli(world, monkeypatch, "나사 점검 습기 부품", *options)
        assert done.exit_code == 0
        assert not [line for line in done.stderr.splitlines() if line.startswith("warning:")]
        answers.append(json.loads(done.stdout))
    assert _ranks(answers[0]) == _ranks(answers[1]) and answers[2]["results"]


def test_the_keyword_fallback_adds_no_warning(world, monkeypatch):  # noqa: F811
    for prepare in (_NO_VECTOR, _empty_bm25, _NO_TEXT):
        prepare(world, monkeypatch)
    answers = [rest(world, monkeypatch, question="설치", spaces=spaces) for spaces in (None, ALL, ["evidence"])]
    assert all(a["results"] == [] and a["keyword_fallback"] and _warnings(a) == ([], []) for a in answers)
    assert answers[0]["keyword_fallback"] == answers[1]["keyword_fallback"]
