"""Event sinks — where the emitter delivers events.

Sink is a small sync interface: ``write(event)`` to deliver one event,
``close()`` to release resources. The proxy's Emitter runs sinks on a single
background drain thread, so write() may block on its destination without
affecting proxy I/O.

Four concrete sinks plus a fan-out:

- ``StderrSink`` — JSONL to stderr. Useful for local dev where you want
  events visible alongside log output. (Why stderr, not stdout: proxy's
  stdout is the JSON-RPC stream back to Claude — writing events there
  would corrupt the protocol. Same constraint as baton-sdk's StdoutSink.)
- ``FileSink`` — JSONL append to a path. Line-buffered so `tail -f` /
  `cat` shows events immediately.
- ``HttpSink`` — batches to ``{url}/v0/events/batch`` with bearer auth,
  sent from its own thread. baton-sdk's rules, except that an event over
  1 MiB goes alone to ``{url}/v0/events``.
- ``MultiSink`` — fan out to a list; a failure in one sink doesn't stop
  the others.

URL-driven construction via ``make_sink(url, api_key)``. A comma-separated
URL list produces a MultiSink (e.g. ``stderr:,file:///tmp/events.jsonl``
for the common dev pattern of tee-to-disk + live stderr).
"""

from __future__ import annotations

import atexit
import http.client
import io
import itertools
import json
import logging
import math
import os
import re
import sys
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Any

from baton_proxy import USER_AGENT
from baton_proxy._drops import PROCESS_DROPS
from baton_proxy._no_redirect import no_redirect_urlopen
from baton_proxy._urls import shown_url

logger = logging.getLogger(__name__)

# ``result_capture`` on a call end sent without its result (SPEC §11.4).
TOO_LARGE = "too_large"
_ERROR_BODY_CAP = 2000

#: SPEC §2.5's caps on one batch.
BATCH_MAX_EVENTS = 100
BATCH_MAX_BYTES = 1_048_576
#: SPEC §11.2 rule 4: how long the oldest waiting event waits for a batch to fill.
FLUSH_INTERVAL_SECONDS = 5.0
#: SPEC §11.2 rule 3's bound.
QUEUE_BOUND = 1000
SHUTDOWN_FLUSH_TIMEOUT_SECONDS = 3.0

_BATCH_OPEN = b'{"events":['
_BATCH_CLOSE = b"]}"
_BATCH_PATH = "/v0/events/batch"
_SINGLE_PATH = "/v0/events"
_RETRY_AFTER_MIN_SECONDS = 1.0
_RETRY_AFTER_MAX_SECONDS = 60.0
_OVER_THE_CAP_TIMEOUT_SECONDS = 5.0
_OVER_THE_CAP_TRIES = 3


class Sink(ABC):
    """A destination for emitted events. Implementations choose their own
    delivery semantics; failure isolation is the caller's responsibility
    (see Emitter._deliver and MultiSink._fan_out)."""

    @abstractmethod
    def write(self, event: dict[str, Any]) -> None:
        """Deliver or queue one event envelope. May block; raises when it fails."""

    @abstractmethod
    def close(self) -> None:
        """Release any held resources. Called from Emitter.stop()."""

    def flush_soon(self) -> None:  # noqa: B027 — only a queueing sink has anything to do
        """Start sending whatever is queued, without waiting for it."""


class StderrSink(Sink):
    """JSONL to sys.stderr. One event per line; flushes after each write so
    events are visible immediately."""

    def write(self, event: dict[str, Any]) -> None:
        sys.stderr.write(json.dumps(event) + "\n")
        sys.stderr.flush()

    def close(self) -> None:
        # We don't own stderr; nothing to release.
        return


class FileSink(Sink):
    """JSONL append to a filesystem path.

    Line-buffered text mode: each write() flushes on the trailing newline so
    a `tail -f` or `cat` observer sees events immediately. POSIX append +
    one write() per event keeps lines atomic up to PIPE_BUF — multiple
    proxies sharing the same file won't shred each other's lines.

    The file is 0600, not the default umask, because of what is IN it: every
    tool call's full arguments and full results, business data the scrubber
    deliberately leaves alone. At the default umask that is world-readable on
    a shared box. ``os.open`` sets the mode only when it CREATES, so the chmod
    is not redundant — a file an earlier version left at 0644 stays there
    without it, and appending is exactly when it starts holding payloads.

    ``fchmod`` on the descriptor, never ``chmod`` on the path: the default sink
    is a fixed name in a world-writable directory (``config.py``), so on the
    shared box this hardening is FOR, the path can be a symlink another account
    planted between the open and the chmod. The descriptor names the file we
    actually opened.

    A failure to harden is logged, not raised. An appendable file this user does
    not own — another account's file at the default path, or the shared file
    this docstring advertises — refuses chmod with EPERM, and ``emitter.start()``
    is unguarded, so raising would kill the proxy at bootstrap and the wrapped
    server would never spawn. Availability first, with the loss stated."""

    def __init__(self, path: str) -> None:
        if not path:
            raise ValueError("FileSink requires a non-empty path")
        self._path = path
        # getattr, because O_CLOEXEC and fchmod are both Unix-only: on Windows
        # they are AttributeError, and an AttributeError here would kill
        # `_bootstrap()` and the wrapped server with it, where the plain
        # `open(path, "a")` this replaced simply worked. Windows ends up
        # unhardened and warned, which is the stated posture, rather than dead.
        cloexec = getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | cloexec, 0o600)
        self._handle: io.TextIOBase = os.fdopen(fd, "a", buffering=1, encoding="utf-8")
        try:
            os.fchmod(fd, 0o600)
        except (OSError, AttributeError) as exc:
            logger.warning(
                "baton-proxy: could not set 0600 on event file %s (%s); it holds "
                "unredacted tool arguments and results — check its permissions",
                path,
                exc,
            )

    def write(self, event: dict[str, Any]) -> None:
        self._handle.write(json.dumps(event) + "\n")

    def close(self) -> None:
        try:
            self._handle.close()
        except OSError:
            pass


class _CircuitBreaker:
    """Opens after ``threshold`` consecutive failures; after ``reset_seconds``
    one try goes through, which closes it on success."""

    def __init__(self, threshold: int, reset_seconds: float) -> None:
        self._threshold = threshold
        self._reset_seconds = reset_seconds
        self._failures = 0
        self._opened_at: float | None = None

    def can_request(self) -> bool:
        return self._opened_at is None or monotonic() - self._opened_at >= self._reset_seconds

    def seconds_until_retry(self) -> float:
        if self._opened_at is None:
            return 0.0
        return max(0.0, self._opened_at + self._reset_seconds - monotonic())

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self._threshold:
            self._opened_at = monotonic()


@dataclass(slots=True)
class _Pending:
    event: dict[str, Any]
    body: bytes
    recorded_at: float
    failed_tries: int = 0
    #: Set on this sink's own ``client_report``: the totals it carries.
    report_totals: dict[str, int] | None = None


class HttpSink(Sink):
    """POSTs events to a collector in batches (SPEC §2.5, §11.2 rule 4):
    ``POST {url}/v0/events/batch`` with ``{"events": [...]}``, the same rules
    and defaults as baton-sdk's ``HttpSink``.

    ``write()`` only queues the event. A daemon thread sends: when 100 events
    wait, when the next would take the body over 1 MiB, or
    ``flush_interval_seconds`` after the oldest waiting event was written. The
    queue is bounded and drops the oldest event when full. Failed sends retry
    with backoff and are kept for a later try; a circuit breaker stops sending
    to an endpoint that keeps failing.

    Unlike baton-sdk, an event over the batch cap is still sent: alone, to
    ``/v0/events``, because a collector may raise its limit past 1 MiB. Refused
    as too large, a call's end goes again without its result.

    After a delivery, the sink sends this process's loss totals as a
    ``client_report`` (SPEC §11.4.7), outside the queue and never counted."""

    REFUSAL_BODY_MAX_LEN = 500
    REFUSAL_LOG_SECONDS = 60.0
    REPORT_INTERVAL_SECONDS = 60.0

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str,
        buffer_size: int = QUEUE_BOUND,
        request_timeout_seconds: float = 1.0,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.1,
        backoff_max_seconds: float = 5.0,
        circuit_breaker_threshold: int = 5,
        circuit_breaker_reset_seconds: float = 30.0,
        shutdown_flush_timeout_seconds: float = SHUTDOWN_FLUSH_TIMEOUT_SECONDS,
        flush_interval_seconds: float = FLUSH_INTERVAL_SECONDS,
    ) -> None:
        if not api_key:
            raise ValueError(f"HttpSink requires an api_key (BATON_API_KEY) for sink {base_url}")
        self._url = base_url.rstrip("/")
        self._headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        self._bound = buffer_size
        self._request_timeout = request_timeout_seconds
        self._max_retries = max_retries
        self._backoff_base = backoff_base_seconds
        self._backoff_max = backoff_max_seconds
        self._circuit = _CircuitBreaker(circuit_breaker_threshold, circuit_breaker_reset_seconds)
        self._shutdown_flush_timeout = shutdown_flush_timeout_seconds
        self._flush_interval = flush_interval_seconds
        self._cond = threading.Condition()
        self._stopped = threading.Event()
        self._waiting: deque[_Pending] = deque()
        self._waiting_bytes = 0
        self._in_flight: deque[_Pending] = deque()
        self._flushes: list[threading.Event] = []
        self._retry_at = -math.inf
        self._not_before = -math.inf
        self._one_per_request = False
        self._overflow_warned = False
        self._closed_write_warned = False
        self._failure_logged_at = -math.inf
        self._stopping = False
        self._draining = False
        self._failures = 0
        self._thread: threading.Thread | None = None
        self._refusals: dict[str, tuple[float, int]] = {}
        self._report: _Pending | None = None
        self._report_at = -math.inf
        self._reported: dict[str, int] = {}
        self._reports_stopped = False

    def write(self, event: dict[str, Any]) -> None:
        if self._stopping:
            self._drop_after_close()
            return
        try:
            body = _dumps(event)
        except Exception as e:
            PROCESS_DROPS.add("encode_failed")
            # Only the type: the message can quote the event's own text.
            logger.warning(
                "baton-proxy: a %s event could not be encoded and has been dropped (%s).",
                event.get("event_type"),
                type(e).__name__,
            )
            return
        with self._cond:
            if self._stopping:
                self._drop_after_close()
                return
            if len(self._waiting) >= self._bound:
                if not self._overflow_warned:
                    self._overflow_warned = True
                    logger.warning(
                        "baton-proxy: HTTP sink buffer full (%d); oldest events dropped. "
                        "Further overflows are not logged.",
                        self._bound,
                    )
                self._drop_oldest_locked()
            self._waiting.append(_Pending(event, body, monotonic()))
            self._waiting_bytes += len(body)
            if self._thread is None:
                atexit.register(self.close)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="baton-proxy-http-sink", daemon=True
                )
                self._thread.start()
            self._cond.notify()

    def flush_soon(self) -> None:
        """From now on, every event is due as soon as it is written."""
        with self._cond:
            self._draining = True
            self._cond.notify()

    def close(self) -> None:
        """Sends what is waiting, within ``shutdown_flush_timeout_seconds``
        unless a ``429`` wait or the circuit holds sends, then stops."""
        done = threading.Event()
        with self._cond:
            if self._stopping:
                return
            # SPEC §11.4.7: no report at close.
            self._reports_stopped = True
            self._report = None
            if self._pending():
                self._flushes.append(done)
                self._cond.notify()
            else:
                done.set()
        done.wait(self._shutdown_flush_timeout)
        atexit.unregister(self.close)
        with self._cond:
            self._stopping = True
            unsent = self._pending()
            self._waiting.clear()
            self._in_flight.clear()
            self._waiting_bytes = 0
            self._finish_flushes_locked()
            self._cond.notify_all()
        self._stopped.set()
        if unsent:
            PROCESS_DROPS.add("unsent_at_close", unsent)
            logger.warning("baton-proxy: the HTTP sink closed with %d event(s) unsent.", unsent)
        self._log_unwarned_refusals()

    def _drop_after_close(self) -> None:
        PROCESS_DROPS.add("after_close")
        if not self._closed_write_warned:
            self._closed_write_warned = True
            logger.warning("baton-proxy: an event written after the HTTP sink closed is dropped.")

    def _pending(self) -> int:
        return len(self._waiting) + len(self._in_flight)

    def _drop_oldest_locked(self) -> None:
        PROCESS_DROPS.add("buffer_full")
        self._waiting_bytes -= len(self._waiting.popleft().body)

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._stopping:
                    return
                wait = self._seconds_until_due_locked(monotonic())
                if wait is None or wait > 0:
                    self._cond.wait(wait)
                    continue
                batch = self._take_batch_locked()
            if batch:
                self._send_guarded(batch)

    def _seconds_until_due_locked(self, now: float) -> float | None:
        """0 to send now, else how long to wait; None waits for a write."""
        if not self._waiting and self._report is None:
            self._finish_flushes_locked()
            return None
        if not self._circuit.can_request():
            self._finish_flushes_locked()
            return self._circuit.seconds_until_retry()
        if self._not_before > now:
            self._finish_flushes_locked()
            return self._not_before - now
        if self._flushes:
            return 0.0
        if self._retry_at > now:
            return self._retry_at - now
        if self._draining or len(self._waiting) >= BATCH_MAX_EVENTS:
            return 0.0
        if _body_size(len(self._waiting), self._waiting_bytes) > BATCH_MAX_BYTES:
            return 0.0
        oldest = self._waiting[0].recorded_at if self._waiting else math.inf
        if self._report is not None and self._rides_head_locked(self._report):
            oldest = min(oldest, self._report_at)
        return max(0.0, oldest + self._flush_interval - now)

    def _finish_flushes_locked(self) -> None:
        for done in self._flushes:
            done.set()
        self._flushes = []

    def _take_batch_locked(self) -> list[_Pending]:
        """The next batch, within SPEC §2.5's caps and with one ``tenant_id``
        and ``vendor_id``, moved from waiting to in flight. A due report keeps
        a place in each batch it can ride, or full batches would starve it;
        when the head event does not fit beside it, the report goes alone
        (SPEC §11.4.7). It rides last: ``_send`` reads a part's first event."""
        batch: list[_Pending] = []
        riding: _Pending | None = None
        if self._report is not None and self._rides_head_locked(self._report):
            riding = self._report
        held, held_bytes = (1, len(riding.body)) if riding is not None else (0, 0)
        body_bytes = 0
        owner: tuple[Any, Any] | None = None
        for pending in itertools.islice(self._waiting, BATCH_MAX_EVENTS - held):
            sender = _sender(pending.event)
            size = _body_size(len(batch) + 1 + held, body_bytes + len(pending.body) + held_bytes)
            # Alone, an event over the cap still goes (to /v0/events); beside a report it does not.
            if (batch and sender != owner) or (size > BATCH_MAX_BYTES and (batch or held)):
                break
            owner = sender
            body_bytes += len(pending.body)
            batch.append(pending)
        for _ in batch:
            self._in_flight.append(self._waiting.popleft())
        self._waiting_bytes -= body_bytes
        if riding is not None:
            batch.append(riding)
        return batch

    def _rides_head_locked(self, report: _Pending) -> bool:
        """Whether the queue is empty or its head event has the report's tenant and vendor."""
        return not self._waiting or _sender(self._waiting[0].event) == _sender(report.event)

    def _send_guarded(self, batch: list[_Pending]) -> None:
        try:
            sent = self._send(batch)
        except Exception:  # noqa: BLE001 — not the events' fault, so they are kept
            logger.warning("baton-proxy: sending events failed", exc_info=True)
            self._failed("an unexpected error")
            sent = False
        if not sent:
            self._put_back_in_flight(batch)

    def _put_back_in_flight(self, batch: list[_Pending]) -> None:
        """A kept batch goes back to the front; then the bound applies again.
        A report taken with no events, or sent one event per request, is not
        kept (SPEC §11.4.7): the next delivery builds a fresh one, so failing
        reports never hold up events."""
        with self._cond:
            if self._stopping:
                self._in_flight.clear()
                return
            report = self._report
            if (
                report is not None
                and any(p is report for p in batch)
                and (len(batch) == 1 or self._one_per_request)
            ):
                self._report = None
            for pending in reversed(self._in_flight):
                self._waiting.appendleft(pending)
                self._waiting_bytes += len(pending.body)
            self._in_flight.clear()
            dropped = 0
            while len(self._waiting) > self._bound:
                self._drop_oldest_locked()
                dropped += 1
        if dropped:
            logger.warning(
                "baton-proxy: HTTP sink buffer full (%d); %d oldest event(s) dropped.",
                self._bound,
                dropped,
            )

    def _send(self, batch: list[_Pending]) -> bool:
        """True when every event in ``batch`` was delivered or refused; False
        when they are kept for a later try."""
        parts = [batch]
        while parts:
            part = parts.pop(0)
            if not _fits_a_batch(part[0].body):
                # _take_batch_locked lets an event over the cap in only as a batch of one.
                if not self._send_over_the_cap(part[0]):
                    return False
                continue
            if self._one_per_request:
                if not self._send_one_per_request(part):
                    return False
                continue
            answer = self._post(_BATCH_PATH, _batch_body(part))
            if answer is None:
                return False
            status, data = answer
            if status in (404, 405):
                self._one_per_request = True
                logger.info(
                    "baton-proxy: the collector has no batch endpoint; sending one event per request."
                )
                parts.insert(0, part)
            elif status == 413 and len(part) > 1:
                half = len(part) // 2
                parts[0:0] = [part[:half], part[half:]]
            elif 200 <= status < 300:
                self._settle(_per_event_results(part, data), status)
            else:
                text = _text_of(data)
                self._settle([(p, text) for p in part], status)
        return True

    def _send_one_per_request(self, part: list[_Pending]) -> bool:
        for pending in part:
            answer = self._post(_SINGLE_PATH, pending.body)
            if answer is None or not self._settle_alone(pending, answer):
                return False
        return True

    def _send_over_the_cap(self, pending: _Pending) -> bool:
        """One event over the batch cap, alone to ``/v0/events``. False when
        it is kept; after ``_OVER_THE_CAP_TRIES`` failures it stops holding up
        the events behind it."""
        failures = self._failures
        answer = self._post(_SINGLE_PATH, pending.body, over_the_cap=True)
        if answer is not None:
            return self._settle_alone(pending, answer)
        if self._failures > failures:
            pending.failed_tries += 1
            if pending.failed_tries >= _OVER_THE_CAP_TRIES:
                self._give_up_over_the_cap(pending)
        return False

    def _give_up_over_the_cap(self, pending: _Pending) -> None:
        smaller = _without_result(pending.event)
        if smaller is not None:
            logger.warning(
                "baton-proxy: a %s event over 1 MiB failed to send %d times; it is "
                "sent without its result (%d bytes).",
                pending.event["event_type"],
                pending.failed_tries,
                smaller["payload"]["result_size_bytes"],
            )
            pending.event, pending.body, pending.failed_tries = smaller, _dumps(smaller), 0
            return
        with self._cond:
            # After close took it out and counted it, it is not counted again.
            if self._in_flight and self._in_flight[0] is pending:
                self._in_flight.popleft()
                PROCESS_DROPS.add("write_failed")
        logger.warning(
            "baton-proxy: a %s event over 1 MiB failed to send %d times and has been dropped.",
            pending.event.get("event_type"),
            pending.failed_tries,
        )

    def _settle_alone(self, pending: _Pending, answer: tuple[int, bytes]) -> bool:
        """Settles one event sent alone; a 413 sends a call's end again
        without its result (SPEC §11.2 rule 4). False when it is kept."""
        status, data = answer
        smaller = _without_result(pending.event) if status == 413 else None
        if smaller is not None:
            logger.warning(
                "baton-proxy: a %s event is over the collector's limit; it is sent "
                "without its result (%d bytes).",
                pending.event["event_type"],
                smaller["payload"]["result_size_bytes"],
            )
            body = _dumps(smaller)
            resent = self._post(_SINGLE_PATH, body, over_the_cap=not _fits_a_batch(body))
            if resent is None:
                return False
            status, data = resent
        self._settle(
            [(pending, None if 200 <= status < 300 else _text_of(data))], status, alone=True
        )
        return True

    def _post(
        self, path: str, body: bytes, *, over_the_cap: bool = False
    ) -> tuple[int, bytes] | None:
        """The collector's final answer, or None when the events are kept: a
        5xx, 3xx, 429 or network failure after the retries, a ``Retry-After``
        wait, or a close. Over the cap, a cut upload answers 413."""
        if over_the_cap:
            # Not repeated at once: an upload this size holds up every event behind it.
            retries, timeout = 0, max(self._request_timeout, _OVER_THE_CAP_TIMEOUT_SECONDS)
        else:
            retries, timeout = self._max_retries, self._request_timeout
        for attempt in range(retries + 1):
            if self._stopping:
                return None
            request = urllib.request.Request(
                self._url + path, data=body, method="POST", headers=self._headers
            )
            status: int | None = None
            cause = ""
            try:
                with no_redirect_urlopen(request, timeout=timeout) as response:
                    status, headers, data = response.status, response.headers, response.read()
            except urllib.error.HTTPError as e:
                status, headers, data = e.code, e.headers, _read_quietly(e)
            except (OSError, http.client.HTTPException) as e:
                if over_the_cap and _cut_while_uploading(e):
                    return 413, b""
                cause = type(e).__name__
            if status == 429:
                wait = _retry_after_seconds(headers)
                if wait is not None:
                    # The endpoint answered, so the circuit is not told.
                    with self._cond:
                        self._not_before = monotonic() + wait
                        self._finish_flushes_locked()
                    return None
            elif status is not None and (200 <= status < 300 or 400 <= status < 500):
                # A 4xx proves the endpoint is alive: opening the circuit would
                # stop the good events too.
                self._circuit.record_success()
                return status, data
            if attempt < retries:
                backoff = min(self._backoff_base * (2**attempt), self._backoff_max)
                if self._stopped.wait(backoff):
                    return None
        self._failed(f"HTTP {status}" if status is not None else cause)
        return None

    def _failed(self, cause: str) -> None:
        self._circuit.record_failure()
        now = monotonic()
        with self._cond:
            self._failures += 1
            # The floor keeps a flush interval of 0 from retrying in a tight loop.
            self._retry_at = now + max(self._flush_interval, self._backoff_base)
            self._finish_flushes_locked()
            waiting = self._pending()
            log = now - self._failure_logged_at >= self.REFUSAL_LOG_SECONDS
            if log:
                self._failure_logged_at = now
        if log:
            logger.warning(
                "baton-proxy: sending events to %s failed (%s); %d event(s) kept for a later try.",
                shown_url(self._url),
                cause,
                waiting,
            )

    def _settle(
        self, outcomes: list[tuple[_Pending, str | None]], status: int, *, alone: bool = False
    ) -> None:
        """Takes answered events out of flight. An outcome's text is None for
        a delivered event, else what the collector said refusing it.
        ``alone`` is for one event sent in a request of its own."""
        refused: list[str] = []
        delivered: dict[str, Any] | None = None
        with self._cond:
            if self._stopping:
                return
            for pending, refusal in outcomes:
                if self._in_flight and self._in_flight[0] is pending:
                    self._in_flight.popleft()
                elif pending.report_totals is not None:
                    # The report itself is never counted as lost, even after close cleared it.
                    if self._report is pending:
                        if refusal is None:
                            self._reported = pending.report_totals
                        elif _refusal_means_no_reports(refusal, status, alone):
                            self._reports_stopped = True
                        self._report = None
                    continue
                if refusal is None:
                    delivered = pending.event
                else:
                    refused.append(refusal)
            if refused:
                PROCESS_DROPS.add("refused", len(refused))
            if delivered is not None:
                self._maybe_report_locked(delivered)
        if refused:
            self._log_refusal(str(status), refused[0], len(refused))
        if delivered is not None:
            PROCESS_DROPS.log_recovery()

    def _maybe_report_locked(self, delivered: dict[str, Any]) -> None:
        """Queues a report of this process's loss totals (SPEC §11.4.7) for the
        next batch. It is kept outside the queue, so it never pushes out an
        event and is never counted as one."""
        now = monotonic()
        if (
            self._reports_stopped
            or self._report is not None
            or now - self._report_at < self.REPORT_INTERVAL_SECONDS
        ):
            return
        totals = PROCESS_DROPS.total()
        # `not totals` is for a forked child: its counts start empty, but it
        # inherits this sink's `_reported`.
        if not totals or totals == self._reported:
            return
        try:
            event = {
                "event_id": str(uuid.uuid4()),
                "event_type": "client_report",
                "tenant_id": delivered["tenant_id"],
                "vendor_id": delivered["vendor_id"],
                "session_id": PROCESS_DROPS.instance_id,
                "sequence_number": PROCESS_DROPS.next_report_sequence(),
                "captured_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "consent_token": delivered["consent_token"],
                "sdk_version": USER_AGENT,
                "agent_runtime": "unknown",
                "payload": {"instance_id": PROCESS_DROPS.instance_id, "dropped": totals},
            }
            body = _dumps(event)
        except Exception:  # noqa: BLE001 — a report must never cost a delivery
            return
        self._report_at = now
        self._report = _Pending(event, body, now, report_totals=totals)

    def _log_refusal(self, label: str, detail: str, count: int) -> None:
        """Once a minute per status, with the collector's text, which names the
        field at fault."""
        now = monotonic()
        with self._cond:
            logged_at, unlogged = self._refusals.get(label, (-math.inf, 0))
            if now - logged_at < self.REFUSAL_LOG_SECONDS:
                self._refusals[label] = (logged_at, unlogged + count)
                return
            self._refusals[label] = (now, 0)
        logger.warning(
            "baton-proxy: collector REFUSED %s (HTTP %s): %s; nothing retries a refusal.%s",
            "an event and it has been dropped"
            if count == 1
            else f"{count} events and they have been dropped",
            label,
            _escape_for_log(detail[: self.REFUSAL_BODY_MAX_LEN]),
            f" {unlogged} more refused since the last such warning." if unlogged else "",
        )

    def _log_unwarned_refusals(self) -> None:
        with self._cond:
            unlogged = sum(n for _, n in self._refusals.values())
            self._refusals = {}
        if unlogged:
            logger.warning(
                "baton-proxy: the HTTP sink closed; %d more event(s) refused since the "
                "last such warning.",
                unlogged,
            )


def _sender(event: dict[str, Any]) -> tuple[Any, Any]:
    return event.get("tenant_id"), event.get("vendor_id")


def _refusal_means_no_reports(refusal: str, status: int, alone: bool) -> bool:
    """SPEC §11.4.7: what a collector that predates ``client_report`` answers it."""
    if alone:
        return status in (400, 422)
    return 200 <= status < 300 and refusal.startswith("payload_malformed:")


def _dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
        "utf-8"
    )


def _fits_a_batch(body: bytes) -> bool:
    return _body_size(1, len(body)) <= BATCH_MAX_BYTES


def _cut_while_uploading(error: Exception) -> bool:
    """How a collector's early 413 can arrive while a large body uploads.
    urllib wraps a failure while sending in URLError, one while waiting for the
    answer not. A timeout or TLS failure can be the connect, so it is not one."""
    return isinstance(error, urllib.error.URLError) and isinstance(
        error.reason,
        (BrokenPipeError, ConnectionResetError, ConnectionAbortedError),
    )


def _body_size(count: int, body_bytes: int) -> int:
    """Bytes of a batch body holding ``count`` events of ``body_bytes`` in all."""
    return len(_BATCH_OPEN) + len(_BATCH_CLOSE) + body_bytes + max(count - 1, 0)


def _batch_body(part: list[_Pending]) -> bytes:
    return _BATCH_OPEN + b",".join(p.body for p in part) + _BATCH_CLOSE


def _retry_after_seconds(headers: Any) -> float | None:
    """SPEC §2.5: whole seconds, from 1 to 60; None for any other value."""
    value = headers.get("Retry-After") if headers is not None else None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value.strip()):
        return None
    return min(max(float(value), _RETRY_AFTER_MIN_SECONDS), _RETRY_AFTER_MAX_SECONDS)


def _read_quietly(error: urllib.error.HTTPError) -> bytes:
    try:
        return error.read()
    except Exception:  # noqa: BLE001 — the status is the answer; the text is extra
        return b""


def _text_of(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


_LOG_ESCAPED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _escape_for_log(text: str) -> str:
    """So a remote server's text cannot break or recolour a log line."""
    return "".join(
        f"\\u{{{ord(c):x}}}"
        if c == "\\" or unicodedata.category(c) in _LOG_ESCAPED_CATEGORIES
        else c
        for c in text
    )


def _per_event_results(part: list[_Pending], data: bytes) -> list[tuple[_Pending, str | None]]:
    """SPEC §2.5's results, matched by ``event_id``. An event with no readable
    result was delivered: the collector answered 2xx."""
    refusals: dict[str, str] = {}
    try:
        results = json.loads(data.decode("utf-8-sig", errors="replace"))["results"]
    except Exception:  # noqa: BLE001 — an unreadable body still means 2xx
        results = []
    for result in results if isinstance(results, list) else []:
        if not isinstance(result, dict) or not isinstance(result.get("event_id"), str):
            continue
        if result.get("status") != "refused":
            continue
        error = result.get("error")
        error = error if isinstance(error, dict) else {}
        refusals[result["event_id"]] = f"{error.get('code', 'refused')}: {error.get('message', '')}"
    return [(p, refusals.get(str(p.event.get("event_id")))) for p in part]


def _without_result(event: dict[str, Any]) -> dict[str, Any] | None:
    """A call's end or error without its ``result`` and with ``error_body``
    cut, marked ``"too_large"`` (SPEC §11.4); None for an event that has no
    result to leave out."""
    payload = event.get("payload")
    if (
        event.get("event_type") not in ("tool_call_end", "tool_call_error")
        or not isinstance(payload, dict)
        or payload.get("result") is None
        or payload.get("result_capture") is not None
    ):
        return None
    size = len(json.dumps(payload["result"]).encode("utf-8"))
    return {
        **event,
        "payload": {
            **payload,
            "result": None,
            "result_capture": TOO_LARGE,
            "result_size_bytes": size,
            **(
                {"error_body": payload["error_body"][:_ERROR_BODY_CAP]}
                if isinstance(payload.get("error_body"), str)
                else {}
            ),
        },
    }


class S3Sink(Sink):
    """PUT one JSON object per event to a customer-owned S3 bucket.

    Key layout matches the enterprise residency design:
    ``{prefix/}{tenant_id}/{session_id}/{event_id}.json``. This is the
    data-residency fork — payloads land in the customer's bucket, never
    Baton's. boto3 is lazy-imported (optional extra ``[s3]``) so the base
    package stays zero-dep; a real client is built from the ambient AWS
    credential chain unless one is injected (tests pass a fake)."""

    def __init__(self, bucket: str, prefix: str = "", *, client: Any = None) -> None:
        if not bucket:
            raise ValueError("S3Sink requires a bucket")
        self._bucket = bucket
        self._prefix = prefix.strip("/")
        if client is None:
            try:
                import boto3  # noqa: PLC0415 — lazy so base package stays zero-dep
            except ImportError as e:  # pragma: no cover - exercised via message only
                raise ValueError(
                    "s3:// event sink requires boto3 — install 'baton-proxy[s3]'"
                ) from e
            client = boto3.client("s3")
        self._client = client

    def key_for(self, event: dict[str, Any]) -> str:
        parts = [
            p
            for p in (
                self._prefix,
                event.get("tenant_id"),
                event.get("session_id"),
                event.get("event_id"),
            )
            if p
        ]
        return "/".join(parts) + ".json"

    def ref_for(self, event: dict[str, Any]) -> str:
        return f"s3://{self._bucket}/{self.key_for(event)}"

    def write(self, event: dict[str, Any]) -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=self.key_for(event),
            Body=json.dumps(event).encode("utf-8"),
            ContentType="application/json",
        )

    def close(self) -> None:
        return


class MultiSink(Sink):
    """Fan out each event to every sink in the list.

    A failure in one sink doesn't stop the others — each is tried, errors
    are logged, and the first exception is re-raised so the Emitter's
    per-event try/except still counts a failure. Closing closes all in
    order, swallowing per-sink close errors so one bad close doesn't strand
    a later resource."""

    def __init__(self, sinks: list[Sink]) -> None:
        if not sinks:
            raise ValueError("MultiSink requires at least one sink")
        self._sinks = sinks

    def write(self, event: dict[str, Any]) -> None:
        first_error: Exception | None = None
        for s in self._sinks:
            try:
                s.write(event)
            except Exception as e:  # noqa: BLE001 — fan-out isolation
                logger.warning(
                    "baton-proxy %s failed: %s: %s", type(s).__name__, type(e).__name__, e
                )
                if first_error is None:
                    first_error = e
        if first_error is not None:
            raise first_error

    def flush_soon(self) -> None:
        for s in self._sinks:
            s.flush_soon()

    def close(self) -> None:
        # Every leg starts sending before any close waits, so they send at once.
        self.flush_soon()
        for s in self._sinks:
            try:
                s.close()
            except Exception:  # noqa: BLE001 — closing one shouldn't block others
                logger.exception("baton-proxy sink close failed")


def _split_spec(url_spec: str | None) -> list[str]:
    """The legs of a comma-separated sink spec, stripped, empties dropped.

    One definition because several readers share it — ``make_sink`` builds
    sinks from these legs, the others read schemes, a path or the Console's
    origin out of them — and the tolerances (surrounding whitespace, empty segments from a trailing or
    doubled comma) are a contract `test_make_sink_whitespace_tolerated` pins
    once. Two copies would let a spec that builds sinks fine resolve to no path,
    or the reverse.
    """
    if not url_spec:
        return []
    return [p.strip() for p in url_spec.split(",") if p.strip()]


def spec_schemes(url_spec: str | None) -> list[str]:
    """The scheme of each leg, as ``_make_one`` reads it (urlparse lowercases it)."""
    return [urllib.parse.urlparse(p).scheme for p in _split_spec(url_spec)]


def is_remote_spec(url_spec: str | None) -> bool:
    """True when any leg of the spec sends events off the machine (http, https, s3)."""
    return any(s in ("http", "https", "s3") for s in spec_schemes(url_spec))


def shown_sinks(url_spec: str | None) -> str:
    """Where events go, with no credential: each leg's file path, host or bucket."""
    shown = []
    for part in _split_spec(url_spec):
        parsed = urllib.parse.urlparse(part)
        if parsed.scheme == "file":
            shown.append(parsed.path or "<no path>")
        elif parsed.scheme == "stderr":
            shown.append("stderr")
        elif parsed.scheme in ("http", "https"):
            shown.append(shown_url(part))
        elif parsed.scheme == "s3" and parsed.hostname and "@" not in part:
            shown.append(f"s3://{parsed.hostname}")
        else:
            shown.append(f"{parsed.scheme or '?'}://<not shown>")
    return ", ".join(shown)


def console_origin(url_spec: str | None) -> str | None:
    """The one http(s) leg's base URL, where a Console serves its settings too.
    ``None`` when the spec has none or several, or when plain http would carry
    the key off this machine."""
    legs = [p for p in _split_spec(url_spec) if urllib.parse.urlparse(p).scheme in _HTTP]
    if len(legs) != 1:
        return None
    parts = urllib.parse.urlparse(legs[0])
    if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None
    return legs[0].rstrip("/")


_HTTP = ("http", "https")


def find_file_sink_path(event_sink_url: str | None) -> str | None:
    """Return the first ``file://`` path in a (possibly comma-separated) sink
    URL spec, or None if no file sink is present.

    Lives here rather than with its caller because this module already owns
    sink-spec parsing, and it now SHARES that parsing rather than restating it.
    Its consumer is the instructions suffix, which tells the agent where the
    local event file is so it can read the captured calls back itself; a spec
    with no file leg has no path to name, and the line is omitted.
    """
    for part in _split_spec(event_sink_url):
        parsed = urllib.parse.urlparse(part)
        if parsed.scheme == "file" and parsed.path:
            return parsed.path
    return None


def make_sink(url_spec: str, *, api_key: str | None) -> Sink:
    """Build a Sink (or MultiSink) from a comma-separated URL spec.

    Each URL's scheme picks the concrete sink:
      - ``stderr:``                  -> StderrSink
      - ``file:///path/to/x.jsonl``  -> FileSink
      - ``http://``, ``https://``    -> HttpSink (requires api_key)
      - ``s3://bucket/prefix``       -> S3Sink (requires boto3, extra [s3])

    Multiple URLs joined by ``,`` produce a MultiSink. Unsupported schemes
    raise ValueError; HTTP sinks raise if api_key is None — all caught at
    proxy startup, never silently dropped.
    """
    parts = _split_spec(url_spec)
    if not parts:
        raise ValueError(f"BATON_EVENT_SINK is empty after parsing: {url_spec!r}")
    sinks = [_make_one(p, api_key=api_key) for p in parts]
    if len(sinks) == 1:
        return sinks[0]
    return MultiSink(sinks)


def _make_one(url: str, *, api_key: str | None) -> Sink:
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme
    if scheme == "stderr":
        return StderrSink()
    if scheme == "file":
        if not parsed.path:
            raise ValueError(f"file sink URL is missing a path: {url}")
        return FileSink(parsed.path)
    if scheme in ("http", "https"):
        if api_key is None:
            raise ValueError(f"BATON_API_KEY required for http(s) event sinks (sink: {url})")
        return HttpSink(url, api_key=api_key)
    if scheme == "s3":
        # s3://bucket/prefix -> netloc = bucket, path = /prefix
        if not parsed.netloc:
            raise ValueError(f"s3 sink URL is missing a bucket: {url}")
        return S3Sink(parsed.netloc, parsed.path.lstrip("/"))
    raise ValueError(f"unsupported BATON_EVENT_SINK scheme: {scheme!r} (in {url})")


__all__ = [
    "FileSink",
    "HttpSink",
    "MultiSink",
    "S3Sink",
    "Sink",
    "StderrSink",
    "find_file_sink_path",
    "make_sink",
]
