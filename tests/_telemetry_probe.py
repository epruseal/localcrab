"""추적과 로그 공급자를 켠 프로세스에서 앱마다 요청을 보내고, 내보낸 것을 JSON으로 적는다(#1280).

공급자는 OpenTelemetry의 공개 API로 만든 가짜다. 공급자는 프로세스에 하나이므로 자식 프로세스에서 돈다.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import metrics, trace

from apps.api import main as api
from opencrab.mcp.http_app import create_app

try:
    from opentelemetry import logs
except ImportError:  # OpenTelemetry 1.46 앞
    from opentelemetry import _logs as logs  # type: ignore[no-redef]

SECRET = "sentinel1280"
_spans: list[str] = []
_logs_seen: list[str] = []
_labels: list[str] = []


class _Span(trace.NonRecordingSpan):
    def set_attributes(self, attributes: Any) -> None:
        _spans.append(repr(attributes))


class _Tracer(trace.NoOpTracer):
    def start_span(self, name: str, *args: Any, **kwargs: Any) -> trace.Span:
        _spans.append(f"{name} {args!r} {kwargs!r}")
        return _Span(trace.INVALID_SPAN_CONTEXT)


class _TracerProvider(trace.TracerProvider):
    def get_tracer(self, *args: Any, **kwargs: Any) -> trace.Tracer:
        return _Tracer()


class _Logger(logs.NoOpLogger):
    def emit(self, *args: Any, **kwargs: Any) -> None:
        _logs_seen.append(f"{args!r} {kwargs!r}")


class _LoggerProvider(logs.LoggerProvider):
    def get_logger(self, name: str, *args: Any, **kwargs: Any) -> logs.Logger:
        return _Logger(name)


class _Histogram(metrics.NoOpHistogram):
    def record(self, amount: Any, attributes: Any = None, *args: Any, **kwargs: Any) -> None:
        _labels.append(repr(attributes))


class _Counter(metrics.NoOpUpDownCounter):
    def add(self, amount: Any, attributes: Any = None, *args: Any, **kwargs: Any) -> None:
        _labels.append(repr(attributes))


class _Meter(metrics.NoOpMeter):
    def create_histogram(self, name: str, *args: Any, **kwargs: Any) -> metrics.Histogram:
        return _Histogram(name)

    def create_up_down_counter(self, name: str, *args: Any, **kwargs: Any) -> metrics.UpDownCounter:
        return _Counter(name)


class _MeterProvider(metrics.MeterProvider):
    def get_meter(self, name: str, *args: Any, **kwargs: Any) -> metrics.Meter:
        return _Meter(name)


def _boom() -> None:
    raise ValueError(SECRET)


def _ask(app: FastAPI) -> dict[str, Any]:
    for seen in (_spans, _logs_seen, _labels):
        seen.clear()
    app.add_api_route("/boom", _boom)
    client = TestClient(app, raise_server_exceptions=False)
    paths = (f"/mcp?token={SECRET}", f"/mcp?%74oken={SECRET}", f"/mcp%3Ftoken={SECRET}", "/boom")
    return {"status": [client.post(path, json={}).status_code for path in paths[:3]]
            + [client.get(paths[3]).status_code],
            "spans": [*_spans], "logs": [*_logs_seen], "labels": [*_labels]}


if __name__ == "__main__":
    trace.set_tracer_provider(_TracerProvider())
    logs.set_logger_provider(_LoggerProvider())
    metrics.set_meter_provider(_MeterProvider())
    print(json.dumps({"plain": _ask(FastAPI()), "cli": _ask(create_app(allow_query_token=True)),
                      "rest": _ask(api.app)}))
