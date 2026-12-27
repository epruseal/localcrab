"""#1370: 질문의 단위 m2를 품번으로 읽지 않고, 글의 CO₂를 CO2로 읽는다. 자료는 지어낸 것이다."""

from __future__ import annotations

import pytest

from opencrab.ontology import article_refs as refs
from tests.test_issue664_article_refs import _line, _warnings
from tests.test_issue1302_missing_names import env as env  # noqa: F401 -- fixture


@pytest.mark.parametrize("unit", ["m2", "m3", "mm2", "cm2", "CM3", "km2", "ft2", "in3", "yd3"])
def test_a_unit_is_no_name(unit):
    assert refs.model_names(f"넓이 100 {unit} 이상", {unit.lower(), "kt4425"}) == []


@pytest.mark.parametrize("name", ["m4", "m22", "m2a", "dm2x", "nm3", "KT4425", "CO2", "k2"])
def test_another_name_is_one(name):
    assert refs.model_names(f"{name} 규격", {name.lower()}) == [name]


@pytest.mark.parametrize(("name", "text", "held"), [
    ("CO2", "온실의 CO₂ 농도", True), ("CO2", "온실의 CO² 농도", True), ("QX10", "qx₁₀ 규격", True), ("CO2", "CO₃ 농도", False),
    ("KT4425", "KT4425² 규격", True), ("KT4425R", "KT4425R² 규격", True), ("KT44252", "KT4425² 규격", False), ("CO2", "CO₂¹ 농도", True), ("KT44251", "KT4425₁ 규격", False), ("KT4425", "KT4425₁ 규격", True), ("CO21", "CO₂¹ 농도", False), ("KT4425", "KT442 규격", False), ("CO2", "CO₂₁", False),
])
def test_small_digits_are_digits_of_a_name(name, text, held):
    assert refs.missing("", [text], [name]) == ([] if held else [name])


def test_a_small_digit_is_no_digit_of_an_article():
    """각주의 표시가 조문의 번호를 바꾸지 않는다."""
    assert refs.missing("제3조", ["제3²조"]) == ["제3조"] and refs.missing("제3조", ["제3조²"]) == []
    assert refs.missing("별표 3", ["별표 3²"]) == [] and refs.missing("별표 32", ["별표 3²"]) == ["별표 32"]


@pytest.mark.parametrize(("text", "question", "written"), [
    ("바닥면적이 100m2 이상이면 신고한다", "바닥면적 100 m2 이상이면 신고하나", None),
    ("바닥면적이 100㎡ 이상이면 신고한다", "바닥면적 100 m2 이상이면 신고하나", None),
    ("저수조의 용량은 10m3 이하로 한다", "저수조 용량이 10 m3 이하인가", None),
    ("온실의 CO₂ 농도는 1,000 ppm 아래로 둔다", "온실 CO2 농도 기준", None),
    ("온실의 CO₂ 농도는 1,000 ppm 아래로 둔다", "온실 KT4425 농도 기준", "KT4425"),
])
def test_the_three_entries_warn_only_about_a_name(env, text, question, written):  # noqa: F811
    env.seed_source("text", text, node_id="text")
    assert _warnings(env, question) == [[_line(written)] if written else []] * 3
