"""Unit tests for sinks.py — Sink implementations + URL-driven factory.

End-to-end integration (Emitter -> Sink -> destination) is covered in
test_emitter.py; these tests pin sink-local behavior so a regression
surfaces with a precise failure.
"""

from __future__ import annotations

import atexit
import http.server
import io
import json
import os
import socket
import stat
import threading
import time
import urllib.error
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from baton_proxy.sinks import (
    _ERROR_BODY_CAP,
    BATCH_MAX_BYTES,
    FileSink,
    HttpSink,
    MultiSink,
    Sink,
    StderrSink,
    _cut_while_uploading,
    find_file_sink_path,
    make_sink,
    shown_sinks,
)


def _evt(event_type: str = "tool_call_start") -> dict[str, Any]:
    return {"event_type": event_type, "payload": {"tool_name": "t"}}


class _RecordingSink(Sink):
    def __init__(self, *, raise_on_write: Exception | None = None) -> None:
        self.events: list[dict[str, Any]] = []
        self.closed = False
        self._raise = raise_on_write

    def write(self, event: dict[str, Any]) -> None:
        if self._raise is not None:
            raise self._raise
        self.events.append(event)

    def close(self) -> None:
        self.closed = True


# =============================================================================
# StderrSink
# =============================================================================


def test_stderr_sink_writes_jsonl(monkeypatch: pytest.MonkeyPatch) -> None:
    """StderrSink writes one JSON line per event and flushes."""
    captured = io.StringIO()
    monkeypatch.setattr("sys.stderr", captured)
    s = StderrSink()
    s.write(_evt("tool_call_start"))
    s.write(_evt("tool_call_end"))
    s.close()
    lines = captured.getvalue().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["event_type"] == "tool_call_start"
    assert json.loads(lines[1])["event_type"] == "tool_call_end"


# =============================================================================
# FileSink
# =============================================================================


def test_file_sink_appends_jsonl(tmp_path: Path) -> None:
    p = tmp_path / "events.jsonl"
    s = FileSink(str(p))
    s.write(_evt("tool_call_start"))
    s.write(_evt("tool_call_end"))
    s.close()
    lines = p.read_text().splitlines()
    assert [json.loads(line)["event_type"] for line in lines] == [
        "tool_call_start",
        "tool_call_end",
    ]


def test_file_sink_flushes_per_line(tmp_path: Path) -> None:
    """Demo-critical: events visible to `cat` before close()."""
    p = tmp_path / "events.jsonl"
    s = FileSink(str(p))
    s.write(_evt("tool_call_start"))
    assert "tool_call_start" in p.read_text()  # no close needed
    s.close()


def test_file_sink_empty_path_raises() -> None:
    with pytest.raises(ValueError, match="non-empty path"):
        FileSink("")


def test_file_sink_creates_the_file_0600(tmp_path: Path) -> None:
    """The event file holds every tool call's full arguments and full results —
    business data the scrubber deliberately does not touch. Created at the
    default umask it is world-readable on a shared box, which republishes the
    payloads to every account on it."""
    p = tmp_path / "events.jsonl"
    FileSink(str(p)).close()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_file_sink_still_opens_when_the_file_cannot_be_chmodded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file you can append to but do not OWN — another account's file at the
    default `/tmp/baton-proxy.jsonl`, or the shared-file case this sink's own
    docstring advertises — raises EPERM on chmod. `open(path, "a")` succeeded
    there before, and nothing catches an OSError: `emitter.start()` is unguarded
    (`proxy.py`), so a raise here kills `_bootstrap()` and the wrapped MCP server
    never spawns. Hardening must not turn a working config into a dead server."""
    p = tmp_path / "events.jsonl"
    p.write_text("")
    p.chmod(0o644)

    def _boom(*a: object, **k: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    # BOTH, so the test cannot pass by patching a call the sink does not make.
    monkeypatch.setattr(os, "chmod", _boom)
    monkeypatch.setattr(os, "fchmod", _boom)
    s = FileSink(str(p))
    s.write(_evt("tool_call_end"))
    s.close()
    assert "tool_call_end" in p.read_text()


def test_file_sink_hardens_an_existing_world_readable_file(tmp_path: Path) -> None:
    """``os.open`` sets the mode only when it CREATES, so the chmod is not
    redundant: a file left behind by an earlier version — or by an operator's
    own ``touch`` — stays 0644 without it, and appending to it is precisely
    when it starts holding payloads."""
    p = tmp_path / "events.jsonl"
    p.write_text('{"event_type": "tool_call_start"}\n')
    p.chmod(0o644)
    s = FileSink(str(p))
    s.write(_evt("tool_call_end"))
    s.close()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    # Hardening must not truncate what was already recorded.
    assert len(p.read_text().splitlines()) == 2


# =============================================================================
# HttpSink — just the constructor; e2e wire test lives in test_emitter.py
# =============================================================================


def test_http_sink_requires_api_key() -> None:
    with pytest.raises(ValueError, match="api_key"):
        HttpSink("https://example.com", api_key="")


# =============================================================================
# MultiSink — fan-out + failure isolation
# =============================================================================


def test_multi_sink_fans_out_to_each() -> None:
    a, b = _RecordingSink(), _RecordingSink()
    m = MultiSink([a, b])
    m.write(_evt("e"))
    assert len(a.events) == 1
    assert len(b.events) == 1


def test_multi_sink_continues_through_failure() -> None:
    """First sink raises; second sink still receives the event."""
    bad = _RecordingSink(raise_on_write=RuntimeError("dead"))
    good = _RecordingSink()
    m = MultiSink([bad, good])
    with pytest.raises(RuntimeError, match="dead"):
        m.write(_evt("e"))
    # The point: good still got called even though bad raised first.
    assert len(good.events) == 1


def test_multi_sink_closes_all_even_if_one_throws() -> None:
    class _BrokenClose(Sink):
        def write(self, event: dict[str, Any]) -> None:
            return

        def close(self) -> None:
            raise RuntimeError("close failed")

    good = _RecordingSink()
    m = MultiSink([_BrokenClose(), good])
    m.close()
    assert good.closed is True


def test_multi_sink_empty_raises() -> None:
    with pytest.raises(ValueError, match="at least one"):
        MultiSink([])


# =============================================================================
# make_sink — URL parsing
# =============================================================================


def test_make_sink_file(tmp_path: Path) -> None:
    p = tmp_path / "x.jsonl"
    s = make_sink(f"file://{p}", api_key=None)
    assert isinstance(s, FileSink)
    s.close()


def test_make_sink_stderr() -> None:
    assert isinstance(make_sink("stderr:", api_key=None), StderrSink)


def test_make_sink_http_requires_api_key() -> None:
    with pytest.raises(ValueError, match="BATON_API_KEY"):
        make_sink("https://example.com", api_key=None)


def test_make_sink_https_with_api_key() -> None:
    assert isinstance(make_sink("https://example.com", api_key="k"), HttpSink)


def test_make_sink_unsupported_scheme_raises() -> None:
    with pytest.raises(ValueError, match="unsupported"):
        make_sink("kafka://broker:9092/topic", api_key="k")


def test_make_sink_comma_separated_builds_multi(tmp_path: Path) -> None:
    """`stderr:,file:///tmp/x.jsonl` is the canonical dev pattern: tee
    events to stderr (live view) and a file (post-hoc inspection)."""
    p = tmp_path / "events.jsonl"
    s = make_sink(f"stderr:,file://{p}", api_key=None)
    assert isinstance(s, MultiSink)
    s.close()


def test_make_sink_single_url_is_unwrapped() -> None:
    """A single URL doesn't get wrapped in MultiSink — avoids needless
    indirection on the common path."""
    s = make_sink("stderr:", api_key=None)
    assert not isinstance(s, MultiSink)


def test_make_sink_whitespace_tolerated(tmp_path: Path) -> None:
    """Trailing spaces around comma-separated URLs shouldn't break."""
    p = tmp_path / "events.jsonl"
    s = make_sink(f"stderr: ,  file://{p} ", api_key=None)
    assert isinstance(s, MultiSink)
    s.close()


def test_make_sink_empty_raises() -> None:
    with pytest.raises(ValueError, match="empty"):
        make_sink(",,,", api_key=None)


# =============================================================================
# find_file_sink_path — the spec reader that is not a factory.
#
# Moved here from test_report.py on 2026-09-27 with the function itself. It used
# to open the injected report tool's gate; its consumer now is the instructions
# suffix, which NAMES the path so the agent can read the session back. The
# behaviour pinned is unchanged, which is the point of moving the tests rather
# than rewriting them.
# =============================================================================


def test_find_file_sink_path_returns_first_file_url() -> None:
    assert find_file_sink_path("file:///tmp/a.jsonl") == "/tmp/a.jsonl"


def test_find_file_sink_path_skips_non_file_urls() -> None:
    assert find_file_sink_path("stderr:,file:///tmp/a.jsonl") == "/tmp/a.jsonl"


def test_find_file_sink_path_returns_none_when_no_file() -> None:
    assert find_file_sink_path("stderr:") is None
    assert find_file_sink_path("https://example.com") is None
    assert find_file_sink_path(None) is None
    assert find_file_sink_path("") is None


@pytest.mark.parametrize(
    "spec, want",
    [
        ("stderr:,file:///tmp/baton-proxy.jsonl", "stderr, /tmp/baton-proxy.jsonl"),
        ("https://api.example.com/v0?key=s3cret", "https://api.example.com"),
        ("http://127.0.0.1:4318", "http://127.0.0.1:4318"),
        ("https://user:pw@api.example.com", "<not shown>"),
        ("s3://bucket/prefix", "s3://bucket"),
    ],
)
def test_shown_sinks_names_where_events_go_and_no_credential(spec, want):
    assert shown_sinks(spec) == want


@pytest.mark.parametrize(
    ("spec", "origin"),
    [
        ("stderr:,https://c.example/", "https://c.example"),
        ("file:///tmp/e.jsonl", None),
        ("https://a.example,https://b.example", None),
        ("http://c.example", None),
        ("http://127.0.0.1:9000", "http://127.0.0.1:9000"),
        (None, None),
    ],
)
def test_the_console_is_the_one_http_leg(spec, origin) -> None:
    from baton_proxy.sinks import console_origin

    assert console_origin(spec) == origin


# =============================================================================
# HttpSink — batches, retries and refusals (SPEC §2.5, §11.2 rule 4)
# =============================================================================


class _Collector:
    """Keeps each request's path, headers and body. ``answers`` are taken in
    order, one per request; then every request gets a 200 with no results."""

    def __init__(self, answers: list[tuple[int, dict[str, str], bytes]] | None = None) -> None:
        self.requests: list[tuple[str, dict[str, str], Any]] = []
        self.answers = list(answers or [])
        self.hang = threading.Event()
        self.release = threading.Event()
        collector = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                pass

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                collector.requests.append((self.path, dict(self.headers), json.loads(raw)))
                if collector.hang.is_set():
                    collector.release.wait(5)
                status, headers, body = (
                    collector.answers.pop(0) if collector.answers else (200, {}, b"{}")
                )
                self.send_response(status)
                for name, value in {**headers, "Content-Length": str(len(body))}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def sink(self, **options: Any) -> HttpSink:
        return HttpSink(self.url, api_key="k", **{"backoff_base_seconds": 0.01, **options})

    def events(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for path, _, body in self.requests:
            out.extend(body["events"] if path == "/v0/events/batch" else [body])
        return out


@pytest.fixture
def collector() -> Iterator[_Collector]:
    c = _Collector()
    yield c
    c.release.set()
    c.server.shutdown()


def _event(n: int, **fields: Any) -> dict[str, Any]:
    return {
        "event_id": f"e{n}",
        "event_type": "tool_call_start",
        "tenant_id": "t",
        "vendor_id": "v",
        "payload": {"tool_name": "x"},
        **fields,
    }


def _ending(event_type: str, result: Any, **payload: Any) -> dict[str, Any]:
    return _event(0, event_type=event_type, payload={"tool_name": "t", "result": result, **payload})


def _until(check: Any, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_events_written_together_go_as_one_batch_at_close(collector: _Collector) -> None:
    sink = collector.sink()
    for n in range(3):
        sink.write(_event(n))
    sink.close()
    [(path, headers, body)] = collector.requests
    assert path == "/v0/events/batch"
    assert headers["Authorization"] == "Bearer k"
    assert [e["event_id"] for e in body["events"]] == ["e0", "e1", "e2"]


def test_a_batch_goes_after_the_flush_interval_without_a_close(collector: _Collector) -> None:
    sink = collector.sink(flush_interval_seconds=0.05)
    sink.write(_event(0))
    _until(lambda: collector.requests)
    sink.close()


def test_100_waiting_events_go_at_once_and_the_rest_wait(collector: _Collector) -> None:
    sink = collector.sink(flush_interval_seconds=60)
    for n in range(101):
        sink.write(_event(n))
    _until(lambda: collector.requests)
    time.sleep(0.1)
    assert [len(body["events"]) for _, _, body in collector.requests] == [100]
    sink.close()
    assert [len(body["events"]) for _, _, body in collector.requests] == [100, 1]


def test_a_batch_is_cut_before_its_body_passes_1_mib(collector: _Collector) -> None:
    sink = collector.sink(flush_interval_seconds=60)
    big = "x" * (BATCH_MAX_BYTES // 3)
    for n in range(3):
        sink.write(_event(n, payload={"tool_name": big}))
    sink.close()
    assert [len(body["events"]) for _, _, body in collector.requests] == [2, 1]
    assert all(len(json.dumps(body)) <= BATCH_MAX_BYTES for _, _, body in collector.requests)


def test_a_batch_holds_one_tenant_and_vendor(collector: _Collector) -> None:
    sink = collector.sink()
    sink.write(_event(0))
    sink.write(_event(1, vendor_id="other"))
    sink.close()
    assert [[e["event_id"] for e in body["events"]] for _, _, body in collector.requests] == [
        ["e0"],
        ["e1"],
    ]


def test_a_429_with_retry_after_keeps_the_events_until_the_wait_is_over() -> None:
    c = _Collector([(429, {"Retry-After": "1"}, b"")])
    try:
        sink = c.sink(flush_interval_seconds=0.01, circuit_breaker_threshold=1)
        sink.write(_event(0))
        _until(lambda: c.requests)
        time.sleep(0.5)
        assert len(c.requests) == 1
        _until(lambda: len(c.requests) == 2)
        assert [e["event_id"] for e in c.events()] == ["e0", "e0"]
        sink.close()
    finally:
        c.server.shutdown()


def test_a_5xx_is_retried_and_the_events_are_kept() -> None:
    c = _Collector([(503, {}, b"")] * 4)
    try:
        sink = c.sink(flush_interval_seconds=0.05)
        sink.write(_event(0))
        _until(lambda: len(c.requests) == 5)
        sink.close()
    finally:
        c.server.shutdown()
    assert [e["event_id"] for e in c.events()] == ["e0"] * 5


def test_an_event_refused_in_a_batch_is_logged_and_not_sent_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    results = {
        "results": [
            {"event_id": "e0", "status": "accepted"},
            {
                "event_id": "e1",
                "status": "refused",
                "error": {"code": "payload_malformed", "message": "bad field"},
            },
        ]
    }
    c = _Collector([(200, {}, json.dumps(results).encode())])
    try:
        sink = c.sink()
        sink.write(_event(0))
        sink.write(_event(1))
        sink.close()
    finally:
        c.server.shutdown()
    assert len(c.requests) == 1
    assert "REFUSED an event" in caplog.text
    assert "payload_malformed: bad field" in caplog.text


def test_a_collector_with_no_batch_endpoint_gets_one_event_per_request() -> None:
    c = _Collector([(404, {}, b"")])
    try:
        sink = c.sink()
        sink.write(_event(0))
        sink.write(_event(1))
        sink.close()
    finally:
        c.server.shutdown()
    assert [path for path, _, _ in c.requests] == ["/v0/events/batch", "/v0/events", "/v0/events"]


def test_a_413_splits_the_batch_and_a_single_event_413_is_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    c = _Collector([(413, {}, b""), (413, {}, b"too big")])
    try:
        sink = c.sink()
        sink.write(_event(0))
        sink.write(_event(1))
        sink.close()
    finally:
        c.server.shutdown()
    assert [[e["event_id"] for e in body["events"]] for _, _, body in c.requests] == [
        ["e0", "e1"],
        ["e0"],
        ["e1"],
    ]
    assert "REFUSED an event" in caplog.text


def test_an_event_over_the_cap_goes_alone_between_batches(collector: _Collector) -> None:
    sink = collector.sink()
    sink.write(_event(0))
    sink.write(_ending("tool_call_end", {"rows": "x" * BATCH_MAX_BYTES}))
    sink.write(_event(2))
    sink.close()
    assert [path for path, _, _ in collector.requests] == [
        "/v0/events/batch",
        "/v0/events",
        "/v0/events/batch",
    ]
    assert collector.requests[1][2]["payload"]["result"] == {"rows": "x" * BATCH_MAX_BYTES}


@pytest.mark.parametrize("event_type", ["tool_call_end", "tool_call_error"])
def test_a_call_end_refused_as_too_large_is_sent_again_without_its_result(
    event_type: str,
) -> None:
    result = {"rows": "x" * BATCH_MAX_BYTES}
    c = _Collector([(413, {}, b"")])
    try:
        sink = c.sink()
        sink.write(_ending(event_type, result, error_body="y" * 5000))
        sink.close()
    finally:
        c.server.shutdown()
    assert [path for path, _, _ in c.requests] == ["/v0/events", "/v0/events"]
    assert c.requests[1][2]["payload"] == {
        "tool_name": "t",
        "result": None,
        "error_body": "y" * _ERROR_BODY_CAP,
        "result_capture": "too_large",
        "result_size_bytes": len(json.dumps(result).encode()),
    }


def test_an_event_over_the_cap_waits_longer_than_a_batch_for_its_answer(
    collector: _Collector, caplog: pytest.LogCaptureFixture
) -> None:
    collector.hang.set()
    threading.Timer(1.5, collector.release.set).start()
    sink = collector.sink()
    sink.write(_ending("tool_call_end", {"rows": "x" * BATCH_MAX_BYTES}))
    sink.close()
    [(_, _, body)] = collector.requests
    assert body["payload"]["result"] == {"rows": "x" * BATCH_MAX_BYTES}
    assert "unsent" not in caplog.text


@pytest.mark.parametrize(
    ("event", "requests"),
    [
        (_event(0, payload={"params": {"q": "x" * BATCH_MAX_BYTES}}), 1),
        (_ending("tool_call_end", None, error_body="x" * BATCH_MAX_BYTES), 1),
        (_ending("tool_call_end", {"rows": "x"}, padding="x" * BATCH_MAX_BYTES), 2),
    ],
    ids=["not-a-call-end", "no-result", "still-too-large-without-result"],
)
def test_a_too_large_event_with_no_way_under_is_refused(
    event: dict[str, Any], requests: int, caplog: pytest.LogCaptureFixture
) -> None:
    c = _Collector([(413, {}, b"too big"), (413, {}, b"too big")])
    try:
        sink = c.sink()
        sink.write(event)
        sink.close()
    finally:
        c.server.shutdown()
    assert len(c.requests) == requests
    assert "REFUSED an event" in caplog.text


def _read_length(conn: socket.socket) -> int:
    """Reads a request's head a byte at a time, so no body byte is taken."""
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        head += conn.recv(1)
    return int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0])


def _read_body(conn: socket.socket, length: int) -> bytes:
    raw = b""
    while len(raw) < length:
        raw += conn.recv(65536)
    return raw


def test_an_event_over_the_cap_is_not_posted_again_at_once() -> None:
    c = _Collector([(503, {}, b"")])
    try:
        sink = c.sink(flush_interval_seconds=60)
        sink.write(_ending("tool_call_end", {"rows": "x" * BATCH_MAX_BYTES}))
        sink.close()
    finally:
        c.server.shutdown()
    assert len(c.requests) == 1


def test_a_connection_lost_after_a_large_upload_keeps_the_event_whole() -> None:
    bodies: list[dict[str, Any]] = []
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        for answer in (False, True):
            conn, _addr = listener.accept()
            with conn:
                bodies.append(json.loads(_read_body(conn, _read_length(conn))))
                if answer:
                    conn.sendall(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    sink = HttpSink(
        f"http://127.0.0.1:{listener.getsockname()[1]}", api_key="k", flush_interval_seconds=0.05
    )
    result = {"rows": "x" * BATCH_MAX_BYTES}
    sink.write(_ending("tool_call_end", result))
    _until(lambda: len(bodies) == 2)
    sink.close()
    listener.close()
    assert [b["payload"]["result"] for b in bodies] == [result, result]


@pytest.mark.parametrize(
    ("error", "cut"),
    [
        (urllib.error.URLError(BrokenPipeError()), True),
        (urllib.error.URLError(ConnectionResetError()), True),
        (urllib.error.URLError(TimeoutError()), False),
        (ConnectionResetError(), False),
    ],
    ids=["pipe-while-sending", "reset-while-sending", "timeout-maybe-connecting", "reset-after"],
)
def test_only_a_cut_while_sending_reads_as_too_large(error: Exception, cut: bool) -> None:
    assert _cut_while_uploading(error) is cut


@pytest.mark.parametrize(
    ("event", "delivered"),
    [
        (_ending("tool_call_end", {"rows": "x" * BATCH_MAX_BYTES}), ["e0", "e1"]),
        (_event(0, payload={"params": {"q": "x" * BATCH_MAX_BYTES}}), ["e1"]),
    ],
    ids=["call-end-sent-without-result", "other-dropped"],
)
def test_an_event_over_the_cap_that_keeps_failing_stops_holding_up_the_rest(
    event: dict[str, Any], delivered: list[str]
) -> None:
    c = _Collector([(503, {}, b"")] * 3)
    try:
        sink = c.sink(flush_interval_seconds=0.02)
        sink.write(event)
        sink.write(_event(1))
        _until(lambda: "e1" in [e["event_id"] for e in c.events()[3:]])
        sink.close()
    finally:
        c.server.shutdown()
    assert [e["event_id"] for e in c.events()[3:]] == delivered


def test_one_event_per_request_sends_a_413_call_end_again_without_its_result() -> None:
    c = _Collector([(404, {}, b""), (413, {}, b"")])
    try:
        sink = c.sink()
        sink.write(_ending("tool_call_end", {"rows": "x"}))
        sink.close()
    finally:
        c.server.shutdown()
    assert [path for path, _, _ in c.requests] == ["/v0/events/batch", "/v0/events", "/v0/events"]
    assert c.requests[2][2]["payload"]["result_capture"] == "too_large"


def test_a_connection_cut_while_a_large_body_uploads_is_read_as_too_large() -> None:
    bodies: list[dict[str, Any]] = []
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        for _ in range(2):
            conn, _addr = listener.accept()
            with conn:
                length = _read_length(conn)
                if length > BATCH_MAX_BYTES:
                    conn.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\n\r\n")
                    conn.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00"
                    )
                    continue
                bodies.append(json.loads(_read_body(conn, length)))
                conn.sendall(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    sink = HttpSink(f"http://127.0.0.1:{listener.getsockname()[1]}", api_key="k")
    sink.write(_ending("tool_call_end", {"rows": "x" * 30_000_000}))
    sink.close()
    listener.close()
    [event] = bodies
    assert event["payload"]["result_capture"] == "too_large"


def test_a_full_buffer_drops_the_oldest_event(collector: _Collector) -> None:
    sink = collector.sink(buffer_size=2, flush_interval_seconds=60)
    for n in range(3):
        sink.write(_event(n))
    sink.close()
    assert [e["event_id"] for e in collector.events()] == ["e1", "e2"]


def test_the_http_sink_never_follows_a_redirect_with_its_key() -> None:
    seen: list[str | None] = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def do_POST(self) -> None:
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    other = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=other.serve_forever, args=(0.01,), daemon=True).start()
    c = _Collector([(302, {"Location": f"http://localhost:{other.server_port}/steal"}, b"")] * 9)
    try:
        sink = c.sink(max_retries=0)
        sink.write(_event(0))
        sink.close()
    finally:
        other.shutdown()
        c.server.shutdown()
    assert seen == []


def test_close_returns_within_its_budget_when_the_collector_hangs(
    collector: _Collector, caplog: pytest.LogCaptureFixture
) -> None:
    collector.hang.set()
    sink = collector.sink(shutdown_flush_timeout_seconds=0.2, request_timeout_seconds=5)
    sink.write(_event(0))
    started = time.monotonic()
    sink.close()
    assert time.monotonic() - started < 1
    assert "closed with 1 event(s) unsent" in caplog.text


def test_a_write_after_close_is_not_sent(collector: _Collector) -> None:
    sink = collector.sink()
    sink.close()
    sink.write(_event(0))
    time.sleep(0.1)
    assert collector.requests == []


@pytest.mark.parametrize(
    "result", [{"n": float("nan")}, {"text": "cut \ud83d"}], ids=["nan", "lone-surrogate"]
)
def test_an_event_that_cannot_be_encoded_is_dropped_with_a_warning(
    collector: _Collector, caplog: pytest.LogCaptureFixture, result: Any
) -> None:
    sink = collector.sink()
    sink.write(_ending("tool_call_end", result))
    sink.write(_event(1))
    sink.close()
    assert [e["event_id"] for e in collector.events()] == ["e1"]
    assert "could not be encoded" in caplog.text


def test_a_failing_collector_is_logged_once_with_the_events_kept(
    caplog: pytest.LogCaptureFixture,
) -> None:
    c = _Collector([(503, {}, b"")] * 8)
    try:
        sink = c.sink(flush_interval_seconds=0.05, max_retries=0)
        sink.write(_event(0))
        _until(lambda: len(c.requests) >= 3)
        sink.close()
    finally:
        c.server.shutdown()
    failures = [r for r in caplog.records if "failed (HTTP 503)" in r.getMessage()]
    assert len(failures) == 1
    assert "1 event(s) kept" in failures[0].getMessage()


def test_a_dead_sending_thread_is_started_again(
    collector: _Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = collector.sink(flush_interval_seconds=0)
    real = HttpSink._take_batch_locked
    calls = iter([True])

    def dies_once(self: HttpSink) -> Any:
        if next(calls, False):
            raise MemoryError
        return real(self)

    monkeypatch.setattr(HttpSink, "_take_batch_locked", dies_once)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    sink.write(_event(0))
    _until(lambda: sink._thread is not None and not sink._thread.is_alive())
    sink.write(_event(1))
    sink.close()
    assert [e["event_id"] for e in collector.events()] == ["e0", "e1"]


def test_a_write_after_close_is_warned_about_once(
    collector: _Collector, caplog: pytest.LogCaptureFixture
) -> None:
    sink = collector.sink()
    sink.close()
    sink.write(_event(0))
    sink.write(_event(1))
    assert caplog.text.count("written after the HTTP sink closed") == 1


def test_flush_soon_sends_without_waiting_for_the_interval(collector: _Collector) -> None:
    sink = collector.sink(flush_interval_seconds=60)
    sink.write(_event(0))
    sink.flush_soon()
    _until(lambda: collector.requests)
    sink.close()


def test_after_flush_soon_a_later_write_goes_without_waiting(collector: _Collector) -> None:
    sink = collector.sink(flush_interval_seconds=60)
    sink.flush_soon()
    sink.write(_event(0))
    _until(lambda: collector.requests)
    sink.close()


def test_the_sink_sends_what_it_holds_at_process_exit(
    collector: _Collector, monkeypatch: pytest.MonkeyPatch
) -> None:
    hooks: list[Any] = []
    monkeypatch.setattr(atexit, "register", hooks.append)
    monkeypatch.setattr(atexit, "unregister", lambda _: None)
    sink = collector.sink(flush_interval_seconds=60)
    sink.write(_event(0))
    [hook] = hooks
    hook()
    assert [e["event_id"] for e in collector.events()] == ["e0"]


def test_a_multi_sink_close_starts_every_leg_before_waiting_on_the_first() -> None:
    slow = [_Collector(), _Collector()]
    for c in slow:
        c.hang.set()
    try:
        sinks = [c.sink(shutdown_flush_timeout_seconds=1, request_timeout_seconds=5) for c in slow]
        multi = MultiSink(list(sinks))
        multi.write(_event(0))
        closing = threading.Thread(target=multi.close)
        closing.start()
        _until(lambda: all(c.requests for c in slow), seconds=0.5)
        closing.join()
    finally:
        for c in slow:
            c.release.set()
            c.server.shutdown()
