"""Every lost event is counted once, and the HTTP sink reports the totals
after a delivery (SPEC §11.2 rule 8, §11.4.7), as baton-sdk does."""

from __future__ import annotations

import http.server
import json
import queue
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from baton_proxy._drops import PROCESS_DROPS
from baton_proxy.config import Config
from baton_proxy.emitter import Emitter
from baton_proxy.sinks import BATCH_MAX_BYTES, BATCH_MAX_EVENTS, HttpSink, Sink, _Pending

Answer = tuple[int, bytes]
Answerer = Callable[[str, Any], Answer]


@pytest.fixture(autouse=True)
def _fresh_counts() -> None:
    PROCESS_DROPS._reset()


@pytest.fixture
def no_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpSink, "REPORT_INTERVAL_SECONDS", 0.0)


class _Collector:
    """Records every request; ``answer(path, body)`` decides each reply."""

    def __init__(self, answer: Answerer | None = None) -> None:
        self.requests: list[tuple[str, Any]] = []
        self.answer = answer or (lambda path, body: (202, b"{}"))
        collector = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                pass

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                collector.requests.append((self.path, body))
                status, data = collector.answer(self.path, body)
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def sink(self, **options: Any) -> HttpSink:
        defaults = {"backoff_base_seconds": 0.01, "max_retries": 0, "flush_interval_seconds": 0.01}
        return HttpSink(self.url, api_key="k", **{**defaults, **options})

    def events(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for path, body in self.requests:
            out.extend(body["events"] if path.endswith("/batch") else [body])
        return out

    def reports(self) -> list[dict[str, Any]]:
        return [e for e in self.events() if e["event_type"] == "client_report"]

    def delivered_ids(self) -> list[str]:
        return [e["event_id"] for e in self.events() if e["event_type"] != "client_report"]


@pytest.fixture
def make_collector() -> Iterator[Callable[..., _Collector]]:
    made: list[_Collector] = []

    def make(answer: Answerer | None = None) -> _Collector:
        made.append(_Collector(answer))
        return made[-1]

    yield make
    for c in made:
        c.server.shutdown()


def _event(n: int, **fields: Any) -> dict[str, Any]:
    return {
        "event_id": f"e{n}",
        "event_type": "tool_call_start",
        "tenant_id": "t",
        "vendor_id": "v",
        "consent_token": "c",
        "payload": {"tool_name": "x"},
        **fields,
    }


def _until(check: Callable[[], Any], seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _refusing(*event_ids: str, report: Answer | None = None) -> Answerer:
    """Refuses the named events with a whole-request 400; answers a request
    holding a report with ``report`` when given."""

    def answer(path: str, body: Any) -> Answer:
        events = body["events"] if path.endswith("/batch") else [body]
        if report is not None and any(e["event_type"] == "client_report" for e in events):
            return report
        if any(e["event_id"] in event_ids for e in events):
            return 400, b'{"error":{"code":"bad","message":"no"}}'
        return 202, b"{}"

    return answer


def _send_one(sink: HttpSink, collector: _Collector, n: int) -> None:
    before = len(collector.requests)
    sink.write(_event(n))
    _until(
        lambda: any(
            e.get("event_id") == f"e{n}"
            for _, b in collector.requests[before:]
            for e in (b.get("events") or [b])
        )
    )


def _loss_then_report_queued(sink: HttpSink, c: _Collector) -> None:
    """e0 is refused, e1 delivered: a report now waits to go."""
    _send_one(sink, c, 0)
    _send_one(sink, c, 1)
    _until(lambda: sink._report is not None)


def test_a_delivery_after_a_loss_sends_the_totals(make_collector: Any) -> None:
    c = make_collector(_refusing("e0"))
    sink = c.sink()
    _send_one(sink, c, 0)
    _send_one(sink, c, 1)
    _until(c.reports)
    sink.close()
    [report] = c.reports()
    assert report["payload"] == {
        "instance_id": PROCESS_DROPS.instance_id,
        "dropped": {"refused": 1},
    }
    assert report["session_id"] == PROCESS_DROPS.instance_id
    assert (report["tenant_id"], report["vendor_id"], report["consent_token"]) == ("t", "v", "c")
    assert set(report) == {
        "event_id",
        "event_type",
        "tenant_id",
        "vendor_id",
        "session_id",
        "sequence_number",
        "captured_at",
        "consent_token",
        "sdk_version",
        "agent_runtime",
        "payload",
    }
    assert PROCESS_DROPS.total() == {"refused": 1}


def test_a_healthy_run_sends_no_report(make_collector: Any) -> None:
    c = make_collector()
    sink = c.sink()
    for n in range(3):
        _send_one(sink, c, n)
    sink.close()
    assert c.reports() == []


def test_at_most_one_report_a_minute(make_collector: Any) -> None:
    c = make_collector(_refusing("e0", "e2"))
    sink = c.sink()
    for n in range(4):
        _send_one(sink, c, n)
    time.sleep(0.1)
    sink.close()
    assert len(c.reports()) == 1


def test_a_new_loss_is_reported_once_the_interval_passed(
    make_collector: Any, no_interval: None
) -> None:
    c = make_collector(_refusing("e0", "e3"))
    sink = c.sink()
    for n, reports in enumerate([0, 1, 1, 1, 2]):
        _send_one(sink, c, n)
        _until(lambda reports=reports: len(c.reports()) == reports)
    sink.close()
    assert [r["payload"]["dropped"] for r in c.reports()] == [{"refused": 1}, {"refused": 2}]
    first, second = (r["sequence_number"] for r in c.reports())
    assert second > first


@pytest.mark.parametrize("status", [500, 401, 400, 422])
def test_a_failed_report_is_not_counted_and_is_sent_again(
    make_collector: Any, no_interval: None, status: int
) -> None:
    c = make_collector(_refusing("e0", report=(status, b"")))
    sink = c.sink()
    _send_one(sink, c, 0)
    _send_one(sink, c, 1)
    _until(lambda: len(c.reports()) == 1)
    _send_one(sink, c, 2)
    _until(lambda: len(c.reports()) == 2)
    sink.close()
    assert PROCESS_DROPS.total() == {"refused": 1}


def test_a_kept_batch_keeps_its_report(make_collector: Any) -> None:
    """The same report, by ``event_id``, rides the batch when it is sent again."""
    tries: list[int] = []

    def answer(path: str, body: Any) -> Answer:
        events = body["events"]
        if any(e["event_id"] == "e0" for e in events):
            return 400, b""
        if any(e["event_type"] == "client_report" for e in events) and len(events) > 1:
            tries.append(1)
            if len(tries) == 1:
                return 503, b""
        return 202, b"{}"

    c = make_collector(answer)
    sink = c.sink(flush_interval_seconds=0.2)
    _send_one(sink, c, 0)
    # The next delivery queues a report; the batch after it carries it.
    sink.write(_event(1))
    _until(lambda: c.delivered_ids().count("e1"))
    sink.write(_event(2))
    _until(lambda: len(tries) == 2)
    sink.close()
    first, again = c.reports()
    assert first["event_id"] == again["event_id"]


def test_a_lone_report_that_fails_is_not_kept_and_holds_up_nothing(
    make_collector: Any, no_interval: None
) -> None:
    c = make_collector(_refusing("e0", report=(503, b"")))
    sink = c.sink()
    _send_one(sink, c, 0)
    _send_one(sink, c, 1)
    _until(c.reports)
    _send_one(sink, c, 2)
    _until(lambda: len(c.reports()) == 2)
    sink.close()
    first, second = c.reports()
    assert first["event_id"] != second["event_id"]
    assert "e2" in c.delivered_ids()


def test_a_report_sent_one_event_per_request_is_not_kept_when_it_fails(
    make_collector: Any, no_interval: None
) -> None:
    def answer(path: str, body: Any) -> Answer:
        if path.endswith("/batch"):
            return 404, b""
        if body["event_type"] == "client_report":
            return 503, b""
        return (400, b"") if body["event_id"] == "e0" else (202, b"{}")

    c = make_collector(answer)
    sink = c.sink()
    _send_one(sink, c, 0)
    _send_one(sink, c, 1)
    _until(c.reports)
    _send_one(sink, c, 2)
    _until(lambda: len(c.reports()) == 2)
    sink.close()
    first, second = c.reports()
    assert first["event_id"] != second["event_id"]


@pytest.mark.parametrize("status", [400, 422])
def test_a_collector_that_refuses_a_report_sent_alone_gets_no_more(
    make_collector: Any, no_interval: None, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    refusing = _refusing("e0", "e2", report=(status, b"unknown event_type"))
    c = make_collector(
        lambda path, body: (404, b"") if path.endswith("/batch") else refusing(path, body)
    )
    sink = c.sink()
    _send_one(sink, c, 0)
    _send_one(sink, c, 1)
    _until(c.reports)
    for n in (2, 3, 4):
        _send_one(sink, c, n)
    time.sleep(0.1)
    sink.close()
    assert len(c.reports()) == 1
    assert PROCESS_DROPS.total() == {"refused": 2}
    assert sum("REFUSED" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize(
    ("code", "stops"), [("payload_malformed", True), ("quota_exhausted", False)]
)
def test_only_payload_malformed_in_the_batch_results_stops_reports(
    make_collector: Any, no_interval: None, code: str, stops: bool
) -> None:
    def answer(path: str, body: Any) -> Answer:
        events = body["events"]
        if any(e["event_id"] == "e0" for e in events):
            return 400, b""
        results = [
            {"event_id": e["event_id"], "status": "refused", "error": {"code": code, "message": ""}}
            for e in events
            if e["event_type"] == "client_report"
        ]
        return 200, json.dumps({"results": results}).encode()

    c = make_collector(answer)
    sink = c.sink(flush_interval_seconds=0.1)
    _send_one(sink, c, 0)
    # A report rides with e2: written before the report is due.
    sink.write(_event(1))
    _until(lambda: "e1" in c.delivered_ids())
    sink.write(_event(2))
    _until(c.reports)
    for n in (3, 4):
        _send_one(sink, c, n)
    time.sleep(0.2)
    sink.close()
    assert (len(c.reports()) == 1) is stops
    assert PROCESS_DROPS.total() == {"refused": 1}


def test_a_batch_refused_whole_with_the_report_in_it_does_not_stop_reports(
    make_collector: Any, no_interval: None
) -> None:
    def answer(path: str, body: Any) -> Answer:
        events = body["events"]
        ids = {e["event_id"] for e in events}
        if "e0" in ids or ("e2" in ids and len(events) > 1):
            return 422, b""
        return 202, b"{}"

    c = make_collector(answer)
    sink = c.sink(flush_interval_seconds=0.1)
    _send_one(sink, c, 0)
    sink.write(_event(1))
    _until(lambda: "e1" in c.delivered_ids())
    sink.write(_event(2))
    _until(c.reports)
    _send_one(sink, c, 3)
    _until(lambda: len(c.reports()) == 2)
    sink.close()
    assert PROCESS_DROPS.total() == {"refused": 2}


def test_a_report_takes_a_place_in_a_full_batch(make_collector: Any) -> None:
    c = make_collector(_refusing("e0"))
    sink = c.sink(flush_interval_seconds=0.3)
    _loss_then_report_queued(sink, c)
    for n in range(2, 2 + BATCH_MAX_EVENTS):
        sink.write(_event(n))
    _until(c.reports)
    sink.close()
    sizes = [len(b["events"]) for _, b in c.requests[2:]]
    assert sizes[0] == BATCH_MAX_EVENTS
    assert c.requests[2][1]["events"][-1]["event_type"] == "client_report"
    assert sum(sizes) == BATCH_MAX_EVENTS + 1


def test_a_report_holds_no_place_in_a_batch_it_cannot_ride(make_collector: Any) -> None:
    c = make_collector(_refusing("e0"))
    sink = c.sink(flush_interval_seconds=0.3)
    _loss_then_report_queued(sink, c)
    for n in range(2, 2 + BATCH_MAX_EVENTS):
        sink.write(_event(n, tenant_id="other"))
    _until(lambda: len(c.delivered_ids()) == 2 + BATCH_MAX_EVENTS)
    _until(c.reports)
    sink.close()
    third = c.requests[2][1]["events"]
    assert len(third) == BATCH_MAX_EVENTS
    assert all(e["tenant_id"] == "other" for e in third)


def test_a_report_goes_first_alone_when_the_head_event_does_not_fit_beside_it(
    make_collector: Any,
) -> None:
    c = make_collector(_refusing("e0"))
    sink = c.sink(flush_interval_seconds=0.3)
    _loss_then_report_queued(sink, c)
    sink.write(_event(2, payload={"params": {"q": "x" * BATCH_MAX_BYTES}}))
    _until(lambda: "e2" in c.delivered_ids())
    sink.close()
    (path_r, report), (path_big, big) = c.requests[2], c.requests[3]
    assert path_r.endswith("/batch")
    assert [e["event_type"] for e in report["events"]] == ["client_report"]
    assert path_big == "/v0/events" and big["event_id"] == "e2"


def test_no_report_at_close(make_collector: Any, no_interval: None) -> None:
    c = make_collector(_refusing("e0"))
    sink = c.sink(flush_interval_seconds=0.3)
    _loss_then_report_queued(sink, c)
    # The report waiting is let go, and the delivery at close queues none.
    sink.write(_event(2))
    sink.close()
    assert "e2" in c.delivered_ids()
    assert c.reports() == []


def test_the_sink_counts_its_full_buffer(make_collector: Any) -> None:
    c = make_collector()
    sink = c.sink(buffer_size=2, flush_interval_seconds=60)
    for n in range(3):
        sink.write(_event(n))
    sink.close()
    assert PROCESS_DROPS.total() == {"buffer_full": 1}


def test_a_kept_batch_that_overflows_the_buffer_counts_what_it_pushes_out(
    make_collector: Any,
) -> None:
    release = threading.Event()

    def answer(path: str, body: Any) -> Answer:
        release.wait(3)
        return 503, b""

    c = make_collector(answer)
    sink = c.sink(buffer_size=2, flush_interval_seconds=0.01, shutdown_flush_timeout_seconds=0.1)
    sink.write(_event(0))
    sink.write(_event(1))
    _until(lambda: c.requests)
    sink.write(_event(2))
    sink.write(_event(3))
    release.set()
    _until(lambda: PROCESS_DROPS.total().get("buffer_full") == 2)
    sink.close()


@pytest.mark.parametrize("value", [float("nan"), object()], ids=["nan", "not-json"])
def test_the_sink_counts_an_event_it_cannot_encode(make_collector: Any, value: Any) -> None:
    sink = make_collector().sink()
    sink.write(_event(0, payload={"v": value}))
    sink.close()
    assert PROCESS_DROPS.total() == {"encode_failed": 1}


def test_the_sink_counts_a_write_after_close(make_collector: Any) -> None:
    sink = make_collector().sink()
    sink.close()
    sink.write(_event(0))
    sink.write(_event(1))
    assert PROCESS_DROPS.total() == {"after_close": 2}


def test_the_sink_counts_what_close_leaves_unsent(make_collector: Any) -> None:
    release = threading.Event()
    c = make_collector(lambda path, body: (release.wait(3), (202, b"{}"))[1])
    sink = c.sink(shutdown_flush_timeout_seconds=0.1, request_timeout_seconds=5)
    sink.write(_event(0))
    sink.write(_event(1))
    sink.close()
    release.set()
    assert PROCESS_DROPS.total() == {"unsent_at_close": 2}


def test_an_event_over_the_cap_that_keeps_failing_counts_as_write_failed(
    make_collector: Any,
) -> None:
    c = make_collector(lambda path, body: (503, b"") if path == "/v0/events" else (202, b"{}"))
    sink = c.sink(flush_interval_seconds=0.02)
    sink.write(_event(0, payload={"params": {"q": "x" * BATCH_MAX_BYTES}}))
    sink.write(_event(1))
    _until(lambda: "e1" in c.delivered_ids())
    sink.close()
    assert PROCESS_DROPS.total() == {"write_failed": 1}


def _config(sink: str) -> Config:
    return Config(
        session_id="s",
        event_sink=sink,
        tenant_id="t",
        api_key="k",
        consent_token="c",
        vendor_id="v",
        log_file=None,
    )


def test_the_emitter_counts_its_full_queue(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e._queue = queue.Queue(maxsize=2)
    hold = threading.Lock()
    hold.acquire()
    e.start()
    sink = e._sink
    assert sink is not None
    real_write = sink.write

    def held_write(event: dict[str, Any]) -> None:
        with hold:
            real_write(event)

    sink.write = held_write  # type: ignore[method-assign]
    for n in range(6):
        e.enqueue_tool_call_start(tool_name=f"t{n}", params={}, call_id=f"c{n}")
    # The drain thread holds one event; the queue holds two.
    hold.release()
    e.stop()
    written = sum(1 for _ in (tmp_path / "events.jsonl").open())
    assert written < 6
    assert PROCESS_DROPS.total() == {"buffer_full": 6 - written}


def test_the_emitter_counts_an_event_recorded_after_stop(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e.start()
    e.stop()
    e.enqueue_tool_call_start(tool_name="t", params={}, call_id="c")
    assert PROCESS_DROPS.total() == {"after_close": 1}


def test_an_emitter_never_started_counts_nothing(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e.enqueue_tool_call_start(tool_name="t", params={}, call_id="c")
    assert PROCESS_DROPS.total() == {}


def test_the_emitter_counts_an_event_its_scrubber_could_not_build(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e.start()

    def broken(payload: Any) -> Any:
        raise RuntimeError("scrubber")

    e._scrubber = broken  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        e.enqueue_tool_call_start(tool_name="t", params={}, call_id="c")
    e.stop()
    assert PROCESS_DROPS.total() == {"encode_failed": 1}


class _BrokenSink(Sink):
    def write(self, event: dict[str, Any]) -> None:
        raise OSError("disk full")

    def close(self) -> None:
        pass


def test_the_emitter_counts_a_sink_that_fails_to_write(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e.start()
    e._sink = _BrokenSink()
    e.enqueue_tool_call_start(tool_name="t", params={}, call_id="c")
    e.stop()
    assert PROCESS_DROPS.total() == {"write_failed": 1}


def test_a_wedged_emitter_counts_what_it_leaves_at_stop(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e.start()
    release = threading.Event()

    class Wedged(Sink):
        def write(self, event: dict[str, Any]) -> None:
            release.wait(5)

        def close(self) -> None:
            pass

    e._sink = Wedged()
    for n in range(4):
        e.enqueue_tool_call_start(tool_name="t", params={}, call_id=f"c{n}")
    _until(lambda: e._queue.qsize() == 3)
    e.stop(timeout=0.1)
    release.set()
    assert PROCESS_DROPS.total() == {"unsent_at_close": 3}


def test_an_event_recorded_while_stop_waits_is_counted(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e.start()
    holding, release = threading.Event(), threading.Event()

    class Held(Sink):
        def write(self, event: dict[str, Any]) -> None:
            holding.set()
            release.wait(5)

        def close(self) -> None:
            pass

    e._sink = Held()
    e.enqueue_tool_call_start(tool_name="t", params={}, call_id="first")
    holding.wait(3)
    stopping = threading.Thread(target=e.stop)
    stopping.start()
    _until(lambda: e._queue.qsize() == 1)
    e.enqueue_tool_call_start(tool_name="t", params={}, call_id="behind-the-stop")
    release.set()
    stopping.join(5)
    assert PROCESS_DROPS.total() == {"unsent_at_close": 1}


def test_a_full_queue_does_not_count_the_stop_it_pushes_out(tmp_path: Path) -> None:
    e = Emitter(_config(f"file://{tmp_path / 'events.jsonl'}"))
    e._queue = queue.Queue(maxsize=1)
    e._thread = threading.Thread(target=lambda: None)
    e._queue.put_nowait(None)
    e.enqueue_tool_call_start(tool_name="t", params={}, call_id="c")
    assert PROCESS_DROPS.total() == {}


def test_a_forked_child_with_no_loss_sends_no_report(make_collector: Any) -> None:
    """A child inherits the parent's last report; its own totals start empty."""
    c = make_collector()
    sink = c.sink()
    sink._reported = {"refused": 3}
    _send_one(sink, c, 0)
    time.sleep(0.1)
    sink.close()
    assert c.reports() == []


def test_an_event_close_already_counted_is_not_counted_again(make_collector: Any) -> None:
    sink = make_collector().sink()
    sink.close()
    sink._give_up_over_the_cap(_Pending(_event(0), b"{}", 0.0, failed_tries=3))
    assert PROCESS_DROPS.total() == {}


def test_every_event_is_delivered_or_counted(make_collector: Any, no_interval: None) -> None:
    """Under 429s, refusals and a full buffer: written = delivered + counted."""
    calls = {"n": 0}
    accepted: set[str] = set()

    def answer(path: str, body: Any) -> Answer:
        calls["n"] += 1
        events = body["events"] if path.endswith("/batch") else [body]
        if calls["n"] % 3 == 0:
            return 429, b""
        refused = {e["event_id"] for e in events if e["event_id"].endswith("7")}
        accepted.update(
            e["event_id"]
            for e in events
            if e["event_type"] != "client_report" and e["event_id"] not in refused
        )
        results = [
            {"event_id": i, "status": "refused", "error": {"code": "x", "message": ""}}
            for i in refused
        ]
        return 200, json.dumps({"results": results}).encode()

    c = make_collector(answer)
    sink = c.sink(buffer_size=20, flush_interval_seconds=0.01, max_retries=1)
    written = 300
    for n in range(written):
        sink.write(_event(n))
        if n % 50 == 0:
            time.sleep(0.02)
    sink.close()
    counts = PROCESS_DROPS.total()
    assert counts.get("refused", 0) > 0 and counts.get("buffer_full", 0) > 0
    assert len(accepted) + sum(counts.values()) == written


def test_gaps_in_the_delivered_sequence_numbers_equal_the_counted_loss(
    make_collector: Any,
) -> None:
    """The check run on a live listener: every number the emitter gave out is
    either delivered or counted, under refusals, 429s and two full buffers."""
    calls = {"n": 0}
    accepted: set[int] = set()

    def answer(path: str, body: Any) -> Answer:
        calls["n"] += 1
        if calls["n"] % 3 == 0:
            return 429, b""
        results = []
        for e in body["events"]:
            if e["event_type"] == "client_report":
                continue
            if e["sequence_number"] % 7 == 0:
                results.append(
                    {"event_id": e["event_id"], "status": "refused", "error": {"code": "x"}}
                )
            else:
                accepted.add(e["sequence_number"])
        return 200, json.dumps({"results": results}).encode()

    c = make_collector(answer)
    e = Emitter(_config(c.url))
    e._queue = queue.Queue(maxsize=5)
    e.start()
    e._sink = c.sink(buffer_size=10, max_retries=1)
    written = 400
    for n in range(written):
        e.enqueue_tool_call_start(tool_name="t", params={}, call_id=f"c{n}")
        if n % 40 == 0:
            time.sleep(0.02)
    e.stop()
    counts = PROCESS_DROPS.total()
    assert counts.get("refused", 0) and counts.get("buffer_full", 0)
    assert written - len(accepted) == sum(counts.values())
    assert accepted <= set(range(written))
