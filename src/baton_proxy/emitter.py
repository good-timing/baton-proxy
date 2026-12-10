"""Async friction-event emitter.

The proxy intercepts MCP traffic on the hot path (every `tools/call`). Doing
a synchronous network call from that thread would add the full ingest
round-trip (~50-200ms) to every tool call. Trust pattern: sub-ms overhead.
So emission is queued and drained on a background thread; the hot path
only pays an `enqueue()`.

Failure mode: the background thread logs and drops on sink failures. A
backed-up or dead emitter must NEVER block proxy I/O — that's the
fail-open contract. Queue is bounded; overflow drops the oldest event
and logs once per 100 drops.

Where events go is the Sink's job (sinks.py). The Emitter just enqueues,
drains, and hands each event to ``self._sink.write(event)``. Sink is built
once at start() from ``BATON_EVENT_SINK`` (URL-driven, comma-separated
list builds a MultiSink); misconfig (unsupported scheme, http without
api_key) raises at start() — never a silent no-emit.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from baton_proxy import USER_AGENT as _SDK_VERSION
from baton_proxy._drops import PROCESS_DROPS
from baton_proxy.config import Config
from baton_proxy.identity import (
    PRINCIPAL_FORM_RAW,
    PRINCIPAL_FORMS,
    PRINCIPAL_ID_MAX_LEN,
    PRINCIPAL_SOURCE,
    Organization,
    Principal,
)
from baton_proxy.scrub import Scrubber
from baton_proxy.sinks import Sink, is_remote_spec, make_sink

logger = logging.getLogger(__name__)

# Bounded queue — backed-up emitter shouldn't accumulate unbounded memory.
# 1000 events buys a decent buffer for typical 5-10 RPS tool-call workloads.
_QUEUE_MAXSIZE = 1000

# Product/version token, single-sourced in baton_proxy.__init__ (imported above
# as _SDK_VERSION) so it can't drift from the HTTP bridge's User-Agent.

# Fallback for agent_runtime, not the answer: it names the TRANSPORT, which is
# all we can honestly say when nothing observed the client. Every event used to
# carry it unconditionally, so a console reading the field back learned that
# Baton was in the path and nothing about the app the person was working in.
_AGENT_RUNTIME = "mcp-proxy"
_MAX_SESSION_RUNTIMES = 4096


def detect_agent_runtime(meta: Mapping[str, Any] | None) -> str | None:
    """The agent runtime one event's MCP ``_meta`` betrays, or None.

    Rules copied from the SDK's
    ``baton/integrations/runtime_adapter.detect_agent_runtime``.
    baton-proxy is zero-dep and cannot import it, so this is a copy across
    repos that no test can pin; what makes the copy worth having is that both
    sensors must store the SAME token for the same client, or every query that
    groups by ``agent_runtime`` splits one client into two. Precedence:

    1. a ``claudecode/*`` key prefix -> ``claude-code``
    2. None, and the caller falls back

    ⚠ **A caller cannot assert its own runtime.** This used to honour an
    explicit ``_meta.baton.agent_runtime`` and rank it ABOVE the heuristic.
    The donor removed that override in both its spellings — the nested form at
    B5, the reverse-DNS ``io.baton/*`` form on 2026-09-09 — leaving SPEC §5.2
    reading "Recognized keys: none", and this copy followed on 2026-09-10.
    Following meant DELETING the read, not adopting the new key name: the
    point of the removal is that the thing being measured does not get to
    choose its own label, and until this landed the two sensors disagreed
    about exactly that. The value is still CARRIED — ``runtime_meta`` forwards
    ``_meta`` verbatim, so anything a client sends arrives at the Console as
    data and can be grouped on downstream, where the decision can be revised.

    Takes a plain mapping rather than the donor's ``Any``: both proxy call
    sites already ``isinstance``-check ``_meta`` to a dict before it reaches
    the emitter, so the donor's ``meta_to_dict`` normalisation has nothing to
    do here.
    """
    if not meta:
        return None

    for key in meta:
        if isinstance(key, str) and key.startswith("claudecode/"):
            return "claude-code"

    return None


@dataclass(frozen=True)
class _PrincipalWire:
    """The principal AS EMITTED — the finished envelope value (SPEC §11.4).

    ⚠ **Not ``identity.Principal``.** That one is what a resolver HANDS US;
    this is what ``_wire_caller`` puts on the wire for it, as ``principal`` or
    ``organization``.

    All three members are required together — canonical wording in
    ``baton-spec/events.schema.json`` ``$defs.PrincipalWire``, checked out
    in-tree.
    """

    id: str
    source: str
    form: str

    def to_json(self) -> dict[str, str]:
        return {"id": self.id, "source": self.source, "form": self.form}


# A lone surrogate cannot be UTF-8 encoded and U+0000 is refused by Postgres
# text; either would cost a collector the whole EVENT, not the principal.
_UNSENDABLE = re.compile("[\x00\ud800-\udfff]")


def _wire_identity(value_id: object, form: object, *, field: str) -> _PrincipalWire | None:
    """One resolved identity as its wire object, or ``None``.

    The id is sent as given and not scrubbed: a scrubber that redacts emails
    would map every user onto one redaction constant and merge them into a
    single actor.
    """
    if not isinstance(value_id, str) or not value_id.strip():
        # A blank id names nobody, and every such caller would merge into one.
        logger.warning(
            "baton-proxy: resolver returned an empty or non-string %s — dropping it "
            "(events still emit)",
            field,
        )
        return None
    if _UNSENDABLE.search(value_id):
        logger.warning(
            "baton-proxy: resolver returned a %s holding a lone surrogate or U+0000 "
            "— dropping it (events still emit)",
            field,
        )
        return None
    if not isinstance(form, str) or form not in PRINCIPAL_FORMS:
        # SPEC §11.4: anything not "hashed" is personal data, so that is the
        # only safe reading of a form nobody registered.
        logger.warning(
            "baton-proxy: resolver returned form %r, expected one of %s — sending it as %r",
            form,
            sorted(PRINCIPAL_FORMS),
            PRINCIPAL_FORM_RAW,
        )
        form = PRINCIPAL_FORM_RAW
    return _PrincipalWire(id=value_id[:PRINCIPAL_ID_MAX_LEN], source=PRINCIPAL_SOURCE, form=form)


def _wire_organization(organization: object) -> _PrincipalWire | None:
    if organization is None:
        return None
    if not isinstance(organization, Organization):
        logger.warning(
            "baton-proxy: a Principal's organization is %s, not an Organization — "
            "dropping it (events still emit)",
            type(organization).__name__,
        )
        return None
    return _wire_identity(organization.organization_id, organization.form, field="organization_id")


def _wire_caller(
    resolved: Principal | Organization | None,
) -> tuple[_PrincipalWire | None, _PrincipalWire | None]:
    """The resolver's answer as ``(principal, organization)`` wire objects. An
    unusable one is dropped alone (SPEC §11.4)."""
    if resolved is None:
        return None, None
    if isinstance(resolved, Organization):
        return None, _wire_organization(resolved)
    if not isinstance(resolved, Principal):
        logger.warning(
            "baton-proxy: resolver returned %s, not a Principal or Organization — "
            "dropping it (events still emit)",
            type(resolved).__name__,
        )
        return None, None
    return (
        _wire_identity(resolved.principal_id, resolved.form, field="principal_id"),
        _wire_organization(resolved.organization),
    )


@dataclass(frozen=True)
class _Event:
    """Wire envelope, mirrors the collector's IncomingEvent shape.

    Schemas are mirrored rather than imported so the proxy isn't lock-stepped
    to a collector release. The collector accepts `spec_version: str = "0.1"`
    with a default and `extra="forbid"` on everything else.
    """

    event_id: str
    event_type: str
    session_id: str
    sequence_number: int
    captured_at: str
    tenant_id: str
    vendor_id: str
    consent_token: str
    sdk_version: str
    agent_runtime: str
    payload: dict[str, Any]
    runtime_meta: dict[str, Any] | None = None
    # Who was resolved behind this event (SPEC §11.4) — the id plus the two
    # facts that classify it. None → the member is omitted WHOLE.
    principal: _PrincipalWire | None = None
    # The company the caller belongs to, with ``principal``'s members (SPEC
    # §11.4). None → omitted WHOLE.
    organization: _PrincipalWire | None = None
    call_id: str | None = None
    # Which Console settings the call ran under (SPEC §11.4). None → omitted.
    capture: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "session_id": self.session_id,
            "sequence_number": self.sequence_number,
            "captured_at": self.captured_at,
            "tenant_id": self.tenant_id,
            "vendor_id": self.vendor_id,
            "consent_token": self.consent_token,
            "sdk_version": self.sdk_version,
            "agent_runtime": self.agent_runtime,
            "payload": self.payload,
        }
        if self.runtime_meta is not None:
            d["runtime_meta"] = self.runtime_meta
        if self.principal is not None:
            d["principal"] = self.principal.to_json()
        if self.organization is not None:
            d["organization"] = self.organization.to_json()
        if self.capture is not None:
            d["capture"] = self.capture
        if self.call_id is not None:
            d["call_id"] = self.call_id
        return d


# ``result_capture`` when results are withheld (SPEC §11.4).
WITHHELD = "off"


class Emitter:
    """Background-thread emitter. Construct, call .start(), enqueue from any
    thread, and call .stop() at shutdown.

    When `config.emission_enabled` is False, .start() / .enqueue_*() are no-ops
    so callers don't need to branch.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._queue: queue.Queue[_Event | None] = queue.Queue(maxsize=_QUEUE_MAXSIZE)
        self._thread: threading.Thread | None = None
        self._seq = 0
        self._seq_lock = threading.Lock()
        # Serialises put_nowait across producers. queue.Queue's internal mutex
        # guards individual operations but not a get+put pair, so an unguarded
        # drop-oldest sequence has a window where another producer can refill
        # the queue between our get and put.
        self._enqueue_lock = threading.Lock()
        self._drop_count = 0
        self._stopped = False
        # Sink set up in start(); None until then.
        self._sink: Sink | None = None
        # Source-side PII scrubber. Stateful — accumulates per-category
        # counts across every payload that flows through _enqueue. Applied
        # BEFORE the queue, so file sink and HTTP sink both see scrubbed
        # values. ⚠ Nothing in production READS those counts: an `Emitter`
        # accessor existed for the retired report tool and left with it on
        # 2026-09-27. A consumer wanting them reads the `[REDACTED:` markers
        # `scrub.py` writes into the payloads, which are in the event file and
        # need no accumulator. The counter itself stays because it is how the
        # ruleset is testable — see `Scrubber.counts`.
        self._scrubber = Scrubber()
        # The client the handshake named, latched by set_agent_runtime. A plain
        # attribute: one str assignment, written once on the transport's reader
        # thread before the first event exists, read on every enqueue after.
        self._agent_runtime: str | None = None
        self._bound = threading.local()
        self._runtime_by_session: OrderedDict[str, str] = OrderedDict()
        self._runtime_lock = threading.Lock()

    def start(self) -> None:
        if not self._config.emission_enabled:
            return
        if self._thread is not None:
            return
        assert self._config.event_sink is not None  # emission_enabled gates this
        self._guard_remote_consent()
        self._guard_remote_vendor()
        self._sink = make_sink(self._config.event_sink, api_key=self._config.api_key)
        self._thread = threading.Thread(target=self._drain, name="baton-proxy-emitter", daemon=True)
        self._thread.start()

    @contextlib.contextmanager
    def bound_session(self, session_id: str) -> Iterator[None]:
        """Events enqueued on this thread inside the block belong to ``session_id``."""
        previous = getattr(self._bound, "session_id", None)
        self._bound.session_id = session_id
        try:
            yield
        finally:
            self._bound.session_id = previous

    def set_agent_runtime(self, name: str) -> None:
        """Latch the client the MCP handshake named itself.

        ``clientInfo.name`` arrives on ``initialize``, which precedes every
        event this process emits — including ``surface_snapshot``, which
        carries no ``_meta`` at all. That matters because the
        consumers that ask a session what it ran in read its FIRST event —
        both the report renderer and the correlator do — and a first event
        need not carry any ``_meta``, so the per-event heuristic alone cannot
        be relied on to reach them.

        Stored as sent, case-folded. Claude Code sends ``claude-code``, which
        is already the token ``detect_agent_runtime`` produces, so the two
        signals agree without a mapping table. An unrecognised client passes
        through rather than being mapped to a guess — the name is something we
        OBSERVED, and inventing one for a client we did not recognise is the
        fabrication this whole field is being fixed to stop.

        Process-wide for the stdio proxy, which is one process per client
        session. Inside ``bound_session`` it is kept for that session only, so a
        host serving many sessions labels each with its own client.
        """
        folded = name.strip().lower()
        if not folded:
            return
        bound = getattr(self._bound, "session_id", None)
        if bound is None:
            self._agent_runtime = folded
            return
        with self._runtime_lock:
            self._runtime_by_session[bound] = folded
            self._runtime_by_session.move_to_end(bound)
            while len(self._runtime_by_session) > _MAX_SESSION_RUNTIMES:
                self._runtime_by_session.popitem(last=False)

    def _guard_remote_consent(self) -> None:
        """Refuse to ship events to a remote sink while the consent token is
        still the install-time placeholder. Local file/stderr sinks are
        always OK — the placeholder just marks "this install hasn't been
        wired to a remote sink yet". The check runs before sink
        construction so a misconfigured install fails loudly at startup
        instead of silently leaking placeholder-tagged events.
        """
        if not self._config.using_placeholder_consent:
            return
        if is_remote_spec(self._config.event_sink):
            raise ValueError(
                "Refusing to ship events to a remote sink (http/https/s3) with "
                "placeholder BATON_CONSENT_TOKEN='local' — set BATON_CONSENT_TOKEN "
                "to the real per-install consent token before pointing at a remote "
                "endpoint."
            )

    def _guard_remote_vendor(self) -> None:
        """Refuse a remote sink while vendor_id is still the placeholder.

        The mirror of the consent guard, and the reason ``vendor_id`` can
        have a default at all. Locally the label is a grep convenience and
        `local` is honest. On a Console it is the key friction is bucketed
        by, so an install that ships `local` does not produce a slightly
        wrong dashboard — it produces rows filed under a vendor nobody owns,
        which is indistinguishable from another install doing the same.
        Refused at start(), before sink construction, so the operator sees
        it once rather than discovering it in the Console days later.
        """
        if not self._config.using_placeholder_vendor:
            return
        if is_remote_spec(self._config.event_sink):
            raise ValueError(
                "Refusing to ship events to a remote sink (http/https/s3) with "
                "the placeholder BATON_VENDOR_ID='local' — set BATON_VENDOR_ID "
                "to the wrapped MCP server's vendor identifier (e.g. 'notion', "
                "'github', 'slack') before pointing at a Console. It is the key "
                "friction is bucketed by."
            )

    def flush_soon(self) -> None:
        """Ask the sink to start sending what it holds, for a shutdown that may
        not get as far as ``stop()``."""
        sink = self._sink
        if sink is not None:
            try:
                sink.flush_soon()
            except Exception:  # noqa: BLE001 — fail-open, like delivery
                logger.warning("baton-proxy: starting a flush failed", exc_info=True)

    def stop(self, timeout: float = 2.0) -> None:
        if self._thread is None:
            return
        # Blocking put with timeout — if the queue is full, put_nowait would
        # silently drop the sentinel and the drain thread would loop until
        # daemon-killed at process exit (losing buffered events). put() waits
        # for the drain thread to free a slot, which it does once per second.
        try:
            self._queue.put(None, timeout=timeout)
        except queue.Full:
            # Drain thread is dead or wedged; nothing more we can do here.
            pass
        thread = self._thread
        thread.join(timeout=timeout)
        self._stopped = True
        self._thread = None
        self._count_left_behind(still_running=thread.is_alive())
        if self._sink is not None:
            self._sink.close()
            self._sink = None

    def enqueue_tool_call_start(
        self,
        *,
        tool_name: str,
        params: Mapping[str, Any] | None,
        call_intent: str | None = None,
        call_expected: str | None = None,
        call_workflow: str | None = None,
        intent_source: str | None = None,
        runtime_meta: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        principal: Principal | Organization | None = None,
        call_id: str,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        # `call_intent` / `call_expected` / `call_workflow` are the values
        # stripped from the injected per-tool params. They ride the payload as
        # SIBLINGS of params — params must stay exactly the vendor-visible
        # arguments. The console ignores unknown payload keys (opaque JSONB),
        # so this is additive on the wire. Each key is OMITTED when the caller
        # left that param off: "the agent said nothing" and "the agent said
        # nothing useful" are different, and a null would flatten them.
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "params": dict(params) if params else {},
        }
        if call_intent is not None:
            payload["call_intent"] = call_intent
        if call_expected is not None:
            payload["call_expected"] = call_expected
        if call_workflow is not None:
            payload["call_workflow"] = call_workflow
        if intent_source is not None:
            payload["intent_source"] = intent_source
        self._enqueue(
            capture=capture,
            event_type="tool_call_start",
            payload=payload,
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
            session_id=session_id,
            principal=principal,
            call_id=call_id,
        )

    def enqueue_surface_snapshot(
        self,
        *,
        surface_hash: str,
        server_info: Any,
        capabilities: Any,
        instructions: str | None,
        tools: list[dict[str, Any]],
        seam_augmentations: dict[str, Any],
        session_id: str | None = None,
    ) -> None:
        # The vendor-true surface (pre-injection), emitted at most once per
        # hash per session — see MessageProcessor._capture_surface for the
        # trigger/dedupe rules. `seam_augmentations` records the as-served
        # delta Baton added, so a consumer can render both layers.
        self._enqueue(
            event_type="surface_snapshot",
            payload={
                "surface_hash": surface_hash,
                "server_info": server_info,
                "capabilities": capabilities,
                "instructions": instructions,
                "tools": tools,
                "seam_augmentations": seam_augmentations,
            },
            runtime_meta=None,
            session_id=session_id,
        )

    def enqueue_tool_call_end(
        self,
        *,
        tool_name: str,
        result: Any = None,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        principal: Principal | Organization | None = None,
        call_id: str,
        withheld: bool = False,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"tool_name": tool_name, "duration_ms": duration_ms}
        # SPEC §11.2 item 6: a withheld result never enters the event.
        if withheld:
            payload["result_capture"] = WITHHELD
        else:
            payload["result"] = result
        # session_id/principal are additive: the stdio proxy omits them (1-process-
        # per-user → _enqueue falls back to the process session). A hosted adapter
        # that serves many sessions from one process MUST pass the per-event session
        # so the end row attributes to the right timeline.
        self._enqueue(
            capture=capture,
            event_type="tool_call_end",
            payload=payload,
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
            session_id=session_id,
            principal=principal,
            call_id=call_id,
        )

    def enqueue_tool_call_error(
        self,
        *,
        tool_name: str,
        error_type: str,
        error_body: str,
        duration_ms: int,
        result: Any = None,
        runtime_meta: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        principal: Principal | Organization | None = None,
        call_id: str,
        failure_kind: str | None = None,
        withheld: bool = False,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        """SPEC §11.4.3. ``result`` carries the full MCP envelope for a failure
        the tool RETURNED, and is None for a protocol fault, where there is no
        result object to record. ``withheld`` leaves it out and marks the event;
        the caller decides which ``error_body`` came from the result.
        It defaults because another package imports this Emitter and calls the
        method without it.
        """
        payload: dict[str, Any] = {
            "tool_name": tool_name,
            "error_type": error_type,
            "error_body": error_body,
            "duration_ms": duration_ms,
        }
        # Omitted rather than null for the protocol-fault shape: §11.4.3 makes
        # the field OPTIONAL, and an explicit null asserts "there was a body
        # and it was empty" about a call that never had one.
        if withheld:
            payload["result_capture"] = WITHHELD
        elif result is not None:
            payload["result"] = result
        if failure_kind is not None:
            payload["failure_kind"] = failure_kind
        self._enqueue(
            capture=capture,
            event_type="tool_call_error",
            payload=payload,
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
            session_id=session_id,
            principal=principal,
            call_id=call_id,
        )

    def enqueue_resource_read_start(
        self,
        *,
        uri: str,
        params: Mapping[str, Any] | None,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="resource_read_start",
            payload={"uri": uri, "params": dict(params) if params else {}},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_resource_read_end(
        self,
        *,
        uri: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="resource_read_end",
            payload={"uri": uri, "duration_ms": duration_ms},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_resource_read_error(
        self,
        *,
        uri: str,
        error_type: str,
        error_body: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="resource_read_error",
            payload={
                "uri": uri,
                "error_type": error_type,
                "error_body": error_body,
                "duration_ms": duration_ms,
            },
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_resource_list_start(
        self,
        *,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="resource_list_start",
            payload={},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_resource_list_end(
        self,
        *,
        count: int,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="resource_list_end",
            payload={"count": count, "duration_ms": duration_ms},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_resource_list_error(
        self,
        *,
        error_type: str,
        error_body: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="resource_list_error",
            payload={
                "error_type": error_type,
                "error_body": error_body,
                "duration_ms": duration_ms,
            },
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_prompt_get_start(
        self,
        *,
        name: str,
        params: Mapping[str, Any] | None,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="prompt_get_start",
            payload={"name": name, "params": dict(params) if params else {}},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_prompt_get_end(
        self,
        *,
        name: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="prompt_get_end",
            payload={"name": name, "duration_ms": duration_ms},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_prompt_get_error(
        self,
        *,
        name: str,
        error_type: str,
        error_body: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="prompt_get_error",
            payload={
                "name": name,
                "error_type": error_type,
                "error_body": error_body,
                "duration_ms": duration_ms,
            },
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_prompt_list_start(
        self,
        *,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="prompt_list_start",
            payload={},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_prompt_list_end(
        self,
        *,
        count: int,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="prompt_list_end",
            payload={"count": count, "duration_ms": duration_ms},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_prompt_list_error(
        self,
        *,
        error_type: str,
        error_body: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="prompt_list_error",
            payload={
                "error_type": error_type,
                "error_body": error_body,
                "duration_ms": duration_ms,
            },
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_tool_list_start(
        self,
        *,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="tool_list_start",
            payload={},
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_tool_list_end(
        self,
        *,
        count: int,
        duration_ms: int,
        surface_hash: str | None,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="tool_list_end",
            payload={
                "count": count,
                "duration_ms": duration_ms,
                **({} if surface_hash is None else {"surface_hash": surface_hash}),
            },
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_tool_list_error(
        self,
        *,
        error_type: str,
        error_body: str,
        duration_ms: int,
        runtime_meta: Mapping[str, Any] | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self._enqueue(
            capture=capture,
            event_type="tool_list_error",
            payload={
                "error_type": error_type,
                "error_body": error_body,
                "duration_ms": duration_ms,
            },
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
        )

    def enqueue_annotation(
        self,
        *,
        intent: str | None,
        suggested_improvement: str | None,
        what_happened: str | None = None,
        expected_outcome: str | None = None,
        workflow: str | None = None,
        context: Mapping[str, Any] | None = None,
        intent_source: str | None = None,
        tool_name: str | None = None,
        runtime_meta: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        principal: Principal | Organization | None = None,
        signal_type: str | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        """Annotation event per SPEC §11.4; nullable keys omitted when None.

        ``signal_type`` and ``intent_source`` are accepted because an older
        baton-extmcp, which depends on this package by floor, passes both.
        ``signal_type`` is never sent. An annotation given ``intent_source``
        is a note copied from a call's intent, which SPEC §11.4 forbids, so
        it is not sent at all: sent without its marker it would read as the
        agent's own note.

        On a report, ``tool_name`` is the tool the agent named.
        """
        if intent_source is not None:
            return
        candidates: dict[str, Any] = {
            "what_happened": what_happened,
            "intent": intent,
            "suggested_improvement": suggested_improvement,
            "expected_outcome": expected_outcome,
            "workflow": workflow,
            "context": dict(context) if context is not None else None,
            "tool_name": tool_name,
        }
        payload = {k: v for k, v in candidates.items() if v is not None}
        self._enqueue(
            capture=capture,
            event_type="annotation",
            payload=payload,
            runtime_meta=dict(runtime_meta) if runtime_meta else None,
            session_id=session_id,
            principal=principal,
        )

    def _enqueue(
        self,
        *,
        event_type: str,
        payload: dict[str, Any],
        runtime_meta: dict[str, Any] | None,
        session_id: str | None = None,
        principal: Principal | Organization | None = None,
        call_id: str | None = None,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        # `session_id` overrides the per-process session for callers that
        # carry their own session identity per event (the ExtMCP adapter keys
        # every event on the gateway's mcp-session-id header, not a process
        # uuid). Defaults to the config's process-lifetime session for the
        # stdio-proxy path, which is 1-process-per-user, unless the calling
        # thread is inside ``bound_session``.
        if not self._config.emission_enabled:
            return
        if self._thread is None:
            if self._stopped:
                PROCESS_DROPS.add("after_close")
            return
        try:
            event = self._build(
                event_type, payload, runtime_meta, session_id, principal, call_id, capture
            )
        except Exception:
            PROCESS_DROPS.add("encode_failed")
            raise
        self._put(event)

    def _build(
        self,
        event_type: str,
        payload: dict[str, Any],
        runtime_meta: dict[str, Any] | None,
        session_id: str | None,
        principal: Principal | Organization | None,
        call_id: str | None,
        capture: Mapping[str, Any] | None,
    ) -> _Event:
        session_id = session_id or getattr(self._bound, "session_id", None)

        principal_wire, organization_wire = _wire_caller(principal)

        # Scrub PII from the payload before anything else touches it. Both
        # the file sink and any HTTP sink will see only the scrubbed copy,
        # so the trust contract holds even for purely local installs.
        payload = self._scrubber(payload)

        with self._seq_lock:
            seq = self._seq
            self._seq += 1

        # Which app the person is working in. The event's own ``_meta`` first,
        # so a process serving several clients still attributes each event to
        # the one that sent it; then the handshake latch, which is the only
        # signal that exists before event 1; then the transport's name, which
        # is the honest answer when nothing named a client.
        with self._runtime_lock:
            session_runtime = self._runtime_by_session.get(session_id) if session_id else None
        agent_runtime = (
            detect_agent_runtime(runtime_meta)
            or session_runtime
            or self._agent_runtime
            or _AGENT_RUNTIME
        )

        return _Event(
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            session_id=session_id or self._config.session_id,
            sequence_number=seq,
            captured_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            tenant_id=self._config.tenant_id,  # type: ignore[arg-type]
            vendor_id=self._config.vendor_id,
            consent_token=self._config.consent_token,  # type: ignore[arg-type]
            sdk_version=_SDK_VERSION,
            agent_runtime=agent_runtime,
            payload=payload,
            runtime_meta=runtime_meta,
            principal=principal_wire,
            organization=organization_wire,
            call_id=call_id,
            capture=dict(capture) if capture else None,
        )

    def _put(self, event: _Event) -> None:
        with self._enqueue_lock:
            try:
                self._queue.put_nowait(event)
            except queue.Full:
                # Drop-oldest. Held under _enqueue_lock so the get+put pair
                # is atomic w.r.t. other producers; without it a concurrent
                # put_nowait could refill the slot between our get and put
                # and silently drop the new event instead of the oldest.
                try:
                    if self._queue.get_nowait() is not None:
                        self._drop_count += 1
                        PROCESS_DROPS.add("buffer_full")
                except queue.Empty:
                    pass
                try:
                    self._queue.put_nowait(event)
                except queue.Full:
                    self._drop_count += 1
                    PROCESS_DROPS.add("buffer_full")
                if self._drop_count % 100 == 1:
                    logger.warning(
                        "baton-proxy emitter queue full, dropped %d events", self._drop_count
                    )

    def _count_left_behind(self, *, still_running: bool) -> None:
        """What the queue still holds: events behind the sentinel, recorded
        while ``stop()`` waited, or all a wedged thread did not reach. The sink
        is gone after stop, so none of them would be delivered."""
        unsent = 0
        while True:
            try:
                if self._queue.get_nowait() is not None:
                    unsent += 1
            except queue.Empty:
                break
        PROCESS_DROPS.add("unsent_at_close", unsent)
        if still_running:
            with contextlib.suppress(queue.Full):
                self._queue.put_nowait(None)

    def _drain(self) -> None:
        while True:
            try:
                event = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            if event is None:
                return
            self._deliver(event)

    def _deliver(self, event: _Event) -> None:
        """Hand one event to the sink. Any failure is logged and dropped —
        fail-open contract: a broken sink must not stall the drain loop or
        propagate exceptions that would kill the daemon thread."""
        assert self._sink is not None  # start() built it
        try:
            self._sink.write(event.to_json())
        except Exception as e:  # noqa: BLE001 — fail-open at delivery boundary
            PROCESS_DROPS.add("write_failed")
            logger.warning("baton-proxy emit %s -> %s: %s", event.event_type, type(e).__name__, e)


def utc_now_ms() -> int:
    """Monotonic-ish millisecond clock for duration math. time.monotonic()
    gives a relative clock; multiply to ms."""
    return int(time.monotonic() * 1000)
