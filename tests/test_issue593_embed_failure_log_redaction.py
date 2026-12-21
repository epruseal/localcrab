"""#593: 임베딩 호출의 로그가 예외 문장과 엔드포인트 URL을 싣지 않는다.

대상은 ``opencrab.stores.resilient_embedding``의 실패, 건너뜀, 헬스체크 로그와 httpx가 요청마다 남기는
``HTTP Request`` 기록이다. 실제 ``OpenAIEmbeddingFunction``과 httpx 클라이언트를 쓰고 전송 계층
(``httpx.HTTPTransport.handle_request``)만 바꾼다. 그래서 httpx의 실제 요청 기록과 실제 예외 문장
(``raise_for_status``의 ``for url '...'``)이 로그 경로를 지난다.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from opencrab.stores import openai_embedding
from opencrab.stores.openai_embedding import REDACTED_URL, OpenAIEmbeddingFunction
from opencrab.stores.resilient_embedding import ResilientEmbeddingFunction

LOGGER = "opencrab.stores.resilient_embedding"

# 엔드포인트마다 사용자 정보, 호스트, 포트, 경로 표지를 둔다. 어느 조각도 로그에 나오면 안 된다.
ENDPOINTS = [
    "http://leakuser0:leakpass0@leak-host-zero.invalid:41230/leakpath0/v1",
    "http://leakuser1:leakpass1@leak-host-one.invalid:41231/leakpath1/v1",
]
FORBIDDEN = [
    "://",
    "leakuser",
    "leakpass",
    "leak-host",
    ".invalid",
    "4123",
    "leakpath",
    "/v1",
    "/embeddings",
    "/models",
    "LEAK-MARK",
]

Handler = Callable[[httpx.Request], httpx.Response]


class _Fallback:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, input: list[str]) -> list[list[float]]:
        self.calls += 1
        return [[1.0, 0.0] for _ in input]

    def name(self) -> str:
        return "kure_v1"


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _primaries() -> list[OpenAIEmbeddingFunction]:
    return [OpenAIEmbeddingFunction(api_base=url, model="m", dim=2, timeout=1.0) for url in ENDPOINTS]


def _use_transport(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    """httpx 기본 전송만 바꾼다. 클라이언트, 요청 기록, ``raise_for_status``는 실제 코드다."""

    def handle_request(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        return handler(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)


def _status(code: int) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if code == 200 and request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [3.0, 4.0]}]})
        return httpx.Response(code, text="LEAK-MARK body")

    return handler


def _all_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    # caplog.text 는 handler 가 포맷한 출력이라 exc_info 추적까지 담는다.
    return [r.getMessage() for r in caplog.records] + [caplog.text]


def _failure_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    records = [
        r
        for r in caplog.records
        if r.name == LOGGER and r.levelno == logging.WARNING and r.getMessage().startswith("임베딩 primary 실패")
    ]
    # 실패 경고는 추적을 싣지 않는다(추적의 마지막 줄이 예외 문장이다).
    assert all(r.exc_info is None and r.exc_text is None for r in records)
    return [r.getMessage() for r in records]


def _httpx_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "httpx"]


def _assert_no_leak(messages: list[str]) -> None:
    assert messages
    for message in messages:
        for piece in FORBIDDEN:
            assert piece not in message, (piece, message)


def test_http_status_failure_logs_type_status_and_index_only(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use_transport(monkeypatch, _status(503))
    # 대조군: httpx 예외 문장 자체는 URL을 담는다. 그래서 이 시험은 실제 누출 경로를 지난다.
    with pytest.raises(httpx.HTTPStatusError) as raised:
        _primaries()[0](["x"])
    assert "leak-host-zero" in str(raised.value)
    caplog.clear()

    fb = _Fallback()
    ef = ResilientEmbeddingFunction(primary=_primaries()[:1], fallback=fb, clock=_Clock())
    with caplog.at_level(logging.INFO):
        assert ef(["x"]) == [[1.0, 0.0]]
    assert fb.calls == 1
    failures = _failure_messages(caplog)
    assert len(failures) == 1
    assert "(primary[0]): HTTPStatusError status=503 →" in failures[0]
    # httpx 요청 기록은 남되 URL 자리는 고정 문구다.
    requests = _httpx_messages(caplog)
    assert len(requests) == 1
    assert requests[0].startswith(f"HTTP Request: POST {REDACTED_URL} ")
    assert "503" in requests[0]
    _assert_no_leak(_all_messages(caplog))


def test_successful_call_request_log_has_no_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use_transport(monkeypatch, _status(200))
    fb = _Fallback()
    ef = ResilientEmbeddingFunction(primary=_primaries()[:1], fallback=fb, clock=_Clock())
    with caplog.at_level(logging.INFO):
        assert ef(["x"]) == [[0.6, 0.8]]
    assert fb.calls == 0
    assert ef.primary_calls == 1
    requests = _httpx_messages(caplog)
    assert len(requests) == 1
    assert requests[0].startswith(f"HTTP Request: POST {REDACTED_URL} ")
    assert "200" in requests[0]
    _assert_no_leak(_all_messages(caplog))


def test_connect_error_logs_type_without_status(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"LEAK-MARK cannot reach {request.url}", request=request)

    _use_transport(monkeypatch, handler)
    fb = _Fallback()
    ef = ResilientEmbeddingFunction(primary=_primaries()[:1], fallback=fb, clock=_Clock())
    with caplog.at_level(logging.INFO):
        ef(["x"])
    failures = _failure_messages(caplog)
    assert len(failures) == 1
    assert "(primary[0]): ConnectError →" in failures[0]
    assert "status=" not in failures[0]
    _assert_no_leak(_all_messages(caplog))


def test_two_primaries_are_distinguished_by_index(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "leak-host-zero.invalid":
            raise httpx.ReadTimeout(f"LEAK-MARK {request.url}", request=request)
        return httpx.Response(401, text="LEAK-MARK denied")

    _use_transport(monkeypatch, handler)
    fb = _Fallback()
    ef = ResilientEmbeddingFunction(primary=_primaries(), fallback=fb, clock=_Clock())
    with caplog.at_level(logging.INFO):
        ef(["x"])
    assert fb.calls == 1
    assert ef.fallback_calls == 1
    assert ef.primary_calls == 0
    failures = _failure_messages(caplog)
    assert len(failures) == 2
    assert "(primary[0]): ReadTimeout →" in failures[0]
    assert "(primary[1]): HTTPStatusError status=401 →" in failures[1]
    _assert_no_leak(_all_messages(caplog))


def test_skip_and_health_check_logs_use_index_labels(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(500, text="LEAK-MARK boom")

    _use_transport(monkeypatch, handler)
    ef = ResilientEmbeddingFunction(primary=_primaries(), fallback=_Fallback(), clock=_Clock())
    with caplog.at_level(logging.INFO):
        ef(["x"])
        assert ef.force_check() is True
    messages = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    skips = [m for m in messages if "건너뜀" in m]
    checks = [m for m in messages if "헬스체크 성공" in m]
    assert [m.split(")")[0] for m in skips] == ["primary(primary[0]", "primary(primary[1]"]
    assert [m.split(")")[0] for m in checks] == ["primary(primary[0]", "primary(primary[1]"]
    # 헬스체크 GET 도 httpx 요청 기록을 남긴다. 그 기록에도 URL 이 없다.
    gets = [m for m in _httpx_messages(caplog) if m.startswith("HTTP Request: GET")]
    assert len(gets) == 2
    _assert_no_leak(_all_messages(caplog))


class _ResponseRaisesError(Exception):
    @property
    def response(self) -> Any:
        raise RuntimeError("LEAK-MARK response read")


class _OddStatusError(Exception):
    def __init__(self, status: Any) -> None:
        super().__init__("LEAK-MARK odd status")
        self.response = type("R", (), {"status_code": status})()


class _Raiser:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.api_base = ENDPOINTS[0]

    def __call__(self, input: list[str]) -> list[list[float]]:
        raise self.exc

    def name(self) -> str:
        return "kure_v1"


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_ResponseRaisesError("LEAK-MARK"), "_ResponseRaisesError →"),
        (_OddStatusError("503"), "_OddStatusError →"),
        (_OddStatusError(True), "_OddStatusError →"),
        (_OddStatusError(None), "_OddStatusError →"),
        (RuntimeError("LEAK-MARK plain"), "RuntimeError →"),
    ],
)
def test_odd_exceptions_keep_type_and_flow(
    exc: BaseException, expected: str, caplog: pytest.LogCaptureFixture
) -> None:
    fb = _Fallback()
    ok = _Fallback()
    ef = ResilientEmbeddingFunction(primary=[_Raiser(exc), ok], fallback=fb, clock=_Clock())
    with caplog.at_level(logging.INFO):
        assert ef(["x"]) == [[1.0, 0.0]]
    # 첫 primary 실패 뒤 다음 primary 가 처리하고 폴백은 쓰지 않는다.
    assert ok.calls == 1
    assert fb.calls == 0
    assert ef.primary_calls == 1
    failures = _failure_messages(caplog)
    assert len(failures) == 1
    assert f"(primary[0]): {expected}" in failures[0]
    assert "status=" not in failures[0]
    _assert_no_leak(_all_messages(caplog))


def test_httpx_filter_redacts_url_args_and_installs_once() -> None:
    httpx_logger = logging.getLogger("httpx")

    def installed() -> list[logging.Filter]:
        return [f for f in httpx_logger.filters if isinstance(f, openai_embedding._HttpxUrlRedactionFilter)]

    # import 만으로 정확히 하나가 걸려 있어야 한다(설치 함수를 부르기 전에 확인한다).
    assert len(installed()) == 1
    openai_embedding._install_httpx_url_redaction()
    filters = installed()
    assert len(filters) == 1
    record = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1, "%s %s %s %d", (
            "POST", httpx.URL(ENDPOINTS[0]), "http://leakuser0@leak-host-zero.invalid/x", 200,
        ), None,
    )
    assert filters[0].filter(record) is True
    assert record.getMessage() == f"POST {REDACTED_URL} {REDACTED_URL} 200"
    # URL 인자가 없는 기록은 바꾸지 않는다.
    plain = logging.LogRecord("httpx", logging.INFO, __file__, 1, "%s %d", ("x", 1), None)
    assert filters[0].filter(plain) is True
    assert plain.args == ("x", 1)
