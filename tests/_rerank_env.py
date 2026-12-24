"""재정렬 서버의 흉내(#663). 루프백의 진짜 HTTP 서버이고, 글마다 점수를 시험이 정한다."""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeServer:
    """``score``는 (자리, 글)의 점수다. ``answer``를 정하면 그 (상태, 본문)을 그대로 준다."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []
        self.paths: list[str] = []
        self.score: Callable[[int, str], float] = lambda place, _text: -float(place)
        self.shape = "results"
        self.answer: tuple[int, bytes] | None = None
        self.hold = threading.Event()
        self.hold.set()
        self.base = ""

    def reply(self, body: dict[str, Any]) -> tuple[int, bytes]:
        if self.answer is not None:
            return self.answer
        rows = [(place, self.score(place, text)) for place, text in enumerate(body["documents"])]
        rows.sort(key=lambda row: -row[1])  # 진짜 서버는 점수의 차례로 준다.
        if self.shape == "list":
            return 200, json.dumps([{"index": i, "score": s} for i, s in rows]).encode()
        return 200, json.dumps({"results": [{"index": i, "relevance_score": s} for i, s in rows]}).encode()


@contextlib.contextmanager
def fake_server() -> Iterator[FakeServer]:
    fake = FakeServer()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.requests.append(body)
            fake.headers.append(dict(self.headers.items()))
            fake.paths.append(self.path)
            fake.hold.wait(30)
            status, answer = fake.reply(body)
            with contextlib.suppress(OSError):  # 부른 쪽이 시한을 넘겨 끊었을 수 있다.
                self.send_response(status)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.base = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        fake.hold.set()
        server.shutdown()
        server.server_close()
        thread.join(10)
