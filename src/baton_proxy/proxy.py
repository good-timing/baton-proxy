"""MCP proxy — stdio subprocess wrap or HTTPS bridge.

From Claude's perspective the proxy *is* the MCP server; from the upstream
server's perspective the proxy is the client. This lets the proxy inject an
annotation tool + instructions into the handshake and emit friction events
without the vendor changing a single line of code.

Two upstream transports, one shared message layer:
  - **stdio** (`run_proxy`): wraps a stdio MCP server as a child process; two
    threads pump client<->server byte streams.
  - **HTTPS bridge** (`run_http_proxy`): stays stdio-facing to Claude but
    forwards each client message as an HTTP POST to a Streamable-HTTP upstream
    (spec 2025-03-26), streaming the JSON/SSE response back to stdout.

The interception / emission / correlation logic lives in `MessageProcessor`,
which never touches a pipe — so both transports capture identically and a
change to a signal type or injection rule moves them together. The processor
decides, per client message: intercept-and-synthesise (injected tool) or
forward; and per server message: correlate to a pending start, emit the
matching end/error, and inject into `initialize` / `tools/list` responses.

Errors anywhere in the proxy MUST NOT propagate to either pipe. Fail-open
means: if instrumentation breaks, MCP traffic still flows. For the HTTP bridge
that extends to the network — a timed-out / dropped / rejected POST yields a
synthetic error event + a JSON-RPC error to Claude (a degraded result for
`initialize` / `tools/list`), never a hang.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from baton_proxy import __version__
from baton_proxy._jsonrpc import answers, owed_answer_id
from baton_proxy._llm_text import (
    INTENT_PARAM_NAMES,
    RETIRED_PARAM_NAMES,
    USER_GOAL_PARAM_NAME,
    build_annotation_tool_description,
    build_instructions_suffix,
    build_user_goal_param_description,
    required_param_names,
)
from baton_proxy._urls import shown_url
from baton_proxy.config import DEFAULT_REPORT_MODE, DEFAULT_TENANT_ID, Config
from baton_proxy.emitter import Emitter, utc_now_ms
from baton_proxy.mcp_error import RETURNED_ERROR_TYPE, error_text, is_error_result
from baton_proxy.overlay import (
    Overlay,
    OverlayError,
    load_overlay,
    overlaid,
    overlay_label,
)
from baton_proxy.settings import (
    CONSOLE_SETTINGS_HELP,
    FIRST_READ_WAIT_S,
    Caller,
    CallSettings,
    HeldSettings,
    SettingsDocument,
    SettingsFetcher,
)
from baton_proxy.sinks import console_origin, find_file_sink_path

logger = logging.getLogger("baton_proxy")

# Bounds memory if the upstream stops responding; far above realistic MCP
# concurrency. Past it the oldest call is evicted and closed with an error.
MAX_PENDING = 256
EVICTED_ERROR_TYPE = "proxy_pending_evicted"
REUSED_ID_ERROR_TYPE = "proxy_request_id_reused"
INVALID_ID_ERROR_TYPE = "proxy_request_id_invalid"
HIDDEN_TOOL_ERROR_TYPE = "proxy_tool_hidden"
UPSTREAM_UNREACHABLE_ERROR_TYPE = "proxy_upstream_unreachable"
NO_RESPONSE_ERROR_TYPE = "proxy_no_response"
NO_RESPONSE = "upstream returned no response for this request"

# Baton-branded tool name for the injected annotation surface. v1 posture:
# the proxy is the gateway demo for customers evaluating Baton, so Baton
# brand visibility is the point. Vendors who eventually need white-label
# tool naming will get an opt-in switch — defer until first vendor asks.
# Underscore form matches the SDK's `derive_annotation_tool_name` rather
# than the dot form in SPEC §5.1.1; the SDK ships underscores today.
ANNOTATE_TOOL_NAME = "baton_annotate"

INTENT_SOURCE_PARAM = "injected_param"

# Cap the tools/list request-id correlation dict (see MessageProcessor).
# Same rationale as MAX_PENDING, sized smaller — clients re-list occasionally,
# they don't fan out hundreds of concurrent list requests.
MAX_PENDING_TOOLLISTS = 64


def _surface_hash(surface: Mapping[str, Any]) -> str:
    """Content hash of the vendor-true surface, canonical-JSON keyed.

    This is the identity changes and recipes are authored against
    (``base_surface_hash`` in the change spec) — it must be stable across
    proxy restarts and key ordering, hence sorted keys + compact separators.
    """
    canonical = json.dumps(surface, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SentSnapshots:
    """The surface hashes sent a snapshot for, each with the server overlay it went
    with, among the last 256 sent (SPEC §11.4.2). A listener's sessions share one."""

    LIMIT = 256

    def __init__(self) -> None:
        self._sent: OrderedDict[str, str | None] = OrderedDict()
        self._lock = threading.Lock()

    def send_once(self, digest: str, server_overlay: str | None, send: Callable[[], None]) -> None:
        # Held through send(), so no listing names a snapshot not yet enqueued:
        # test_two_sessions_listing_at_once_send_one_snapshot_before_either_end.
        with self._lock:
            if digest in self._sent and self._sent[digest] == server_overlay:
                return
            send()
            self._sent[digest] = server_overlay
            self._sent.move_to_end(digest)
            if len(self._sent) > self.LIMIT:
                self._sent.popitem(last=False)


def _build_injected_tool(tool_name: str) -> dict[str, Any]:
    # `what_happened` is never listed: a call without it is refused at the
    # handler instead, because a schema that demands it makes the agent invent
    # a problem to get the call through. `tool_name` is listed so an agent with
    # no tool to name says so; a report that omits it is still taken.
    return {
        "name": tool_name,
        "description": build_annotation_tool_description(),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_goal": {"type": "string"},
                "what_happened": {"type": "string"},
                "tool_name": {"type": "string"},
                "suggested_improvement": {"type": "string"},
                "context": {"type": "object"},
            },
            # `user_goal` shares its name with the INJECTED param (one concept,
            # one name), so the two mechanisms cannot be told apart by param
            # name. They stay separate
            # structurally: injection runs only over upstream tools, before
            # this one is appended, so it never enters the param registry — and
            # a call to this tool is answered here rather than forwarded, so it
            # never reaches the strip.
            "required": ["user_goal", "tool_name"],
        },
    }


@dataclass(frozen=True)
class _Injection:
    """Resolved per-process injection state.

    The annotate tool under ``BATON_ANNOTATE=on``, else no tool. The agent
    reads the event file itself, told where by a line in
    ``instructions_suffix``.
    """

    tools: list[dict[str, Any]]
    instructions_suffix: str
    # True when there WAS a local event file to name and the line naming it did
    # not fit the cap. Stored rather than left for the caller to work out: the
    # only interested party is the startup warning, and having it re-ask the
    # rendered string put the same question in two places. Computed once, in
    # `create`, from the one thing that settles it — whether the path is in the
    # text that shipped.
    event_line_dropped: bool = False
    # Intent-param injection mode: "optional" | "required". Defaulted
    # so tests that build _Injection directly keep their existing shape.
    intent_param_mode: str = "optional"
    event_file_path: str | None = None

    @property
    def names(self) -> set[str]:
        return {t["name"] for t in self.tools}

    def drops_event_line(self, suffix: str) -> bool:
        return bool(self.event_file_path) and self.event_file_path not in suffix

    def instructions_for(self, *, pointer: bool, server_overlay: Overlay | None) -> str:
        """The suffix a connection gets under Console settings (SPEC §2.6)."""
        return build_instructions_suffix(
            ANNOTATE_TOOL_NAME,
            event_file_path=self.event_file_path,
            report_mode="on" if pointer else "off",
            server_overlay=server_overlay,
        )

    @classmethod
    def create(
        cls,
        event_file_path: str | None,
        *,
        intent_param_mode: str = "optional",
        report_mode: str = "on",
    ) -> _Injection:
        """``event_file_path`` is the local event file, already resolved.

        Takes the PATH rather than the sink spec: `_bootstrap` resolves it with
        `find_file_sink_path` because it also wants it for the warning below, and
        parsing the spec in both places was the duplication this signature
        removes.
        """
        tools = [] if report_mode == "off" else [_build_injected_tool(ANNOTATE_TOOL_NAME)]
        injection = cls(
            tools=tools,
            instructions_suffix="",
            intent_param_mode=intent_param_mode,
            event_file_path=event_file_path,
        )
        suffix = injection.instructions_for(pointer=report_mode != "off", server_overlay=None)
        return dataclasses.replace(
            injection,
            instructions_suffix=suffix,
            event_line_dropped=injection.drops_event_line(suffix),
        )


class _PendingCall:
    """Tracking state for an in-flight MCP call (start emitted, awaiting end).

    ``kind`` is the discriminator: "tool" | "tool_list" | "resource_read" |
    "resource_list" | "prompt_get" | "prompt_list". ``subject`` is the uri/name
    for keyed kinds, empty string for list kinds.
    """

    __slots__ = (
        "kind",
        "subject",
        "started_ms",
        "runtime_meta",
        "call_id",
        "withhold",
        "capture",
        "surface_hash",
    )

    def __init__(
        self,
        kind: str,
        subject: str,
        started_ms: int,
        runtime_meta: dict[str, Any] | None,
        call_id: str | None = None,
        withhold: bool = False,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        self.kind = kind
        self.subject = subject
        self.started_ms = started_ms
        self.runtime_meta = runtime_meta
        self.call_id = call_id
        self.withhold = withhold
        self.capture = capture
        self.surface_hash: str | None = None


def _is_request_id(value: Any) -> bool:
    # bool is an int in Python: True would share a pending slot with 1.
    return isinstance(value, str | int | float) and not isinstance(value, bool)


def _emit_call_end(
    emitter: Emitter,
    call: _PendingCall,
    result: Any,
    duration_ms: int,
) -> None:
    """Dispatch the correct *_end event for any pending-call kind."""
    envelope = {"runtime_meta": call.runtime_meta, "capture": call.capture}
    if call.kind == "tool":
        emitter.enqueue_tool_call_end(
            tool_name=call.subject,
            result=result,
            duration_ms=duration_ms,
            **envelope,
            call_id=call.call_id,
            withheld=call.withhold,
        )
    elif call.kind == "tool_list":
        tools = result.get("tools") if isinstance(result, dict) else None
        count = len(tools) if isinstance(tools, list) else 0
        emitter.enqueue_tool_list_end(
            count=count,
            duration_ms=duration_ms,
            surface_hash=call.surface_hash,
            **envelope,
        )
    elif call.kind == "resource_read":
        emitter.enqueue_resource_read_end(
            uri=call.subject,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "resource_list":
        count = len((result or {}).get("resources", []))
        emitter.enqueue_resource_list_end(
            count=count,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "prompt_get":
        emitter.enqueue_prompt_get_end(
            name=call.subject,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "prompt_list":
        count = len((result or {}).get("prompts", []))
        emitter.enqueue_prompt_list_end(
            count=count,
            duration_ms=duration_ms,
            **envelope,
        )


def _emit_call_error(
    emitter: Emitter,
    call: _PendingCall,
    error_type: str,
    error_body: str,
    duration_ms: int,
    result: Any = None,
    withheld_body: str | None = None,
) -> None:
    """Dispatch the correct *_error event for any pending-call kind.

    ``result`` is the MCP envelope of a failure the tool RETURNED (SPEC
    §11.4.3) and rides the tool lane only — no other kind's result carries the
    flag, and the sibling ``*_error`` events have no such field.
    ``withheld_body`` is what a tool call whose results are withheld sends
    instead of ``error_body``; ``None`` when the proxy wrote that body itself.
    """
    envelope = {"runtime_meta": call.runtime_meta, "capture": call.capture}
    if call.kind == "tool":
        withheld = False
        if call.withhold and withheld_body is not None:
            error_body, withheld = withheld_body, True
        emitter.enqueue_tool_call_error(
            tool_name=call.subject,
            error_type=error_type,
            error_body=error_body,
            duration_ms=duration_ms,
            result=result,
            **envelope,
            call_id=call.call_id,
            failure_kind="tool_hidden" if error_type == HIDDEN_TOOL_ERROR_TYPE else None,
            withheld=withheld,
        )
    elif call.kind == "tool_list":
        emitter.enqueue_tool_list_error(
            error_type=error_type,
            error_body=error_body,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "resource_read":
        emitter.enqueue_resource_read_error(
            uri=call.subject,
            error_type=error_type,
            error_body=error_body,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "resource_list":
        emitter.enqueue_resource_list_error(
            error_type=error_type,
            error_body=error_body,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "prompt_get":
        emitter.enqueue_prompt_get_error(
            name=call.subject,
            error_type=error_type,
            error_body=error_body,
            duration_ms=duration_ms,
            **envelope,
        )
    elif call.kind == "prompt_list":
        emitter.enqueue_prompt_list_error(
            error_type=error_type,
            error_body=error_body,
            duration_ms=duration_ms,
            **envelope,
        )


def _close_unanswered(
    emitter: Emitter,
    call: _PendingCall,
    error_type: str,
    error_body: str,
    withheld_body: str | None = None,
) -> None:
    try:
        _emit_call_error(
            emitter,
            call,
            error_type,
            error_body,
            max(0, utc_now_ms() - call.started_ms),
            withheld_body=withheld_body,
        )
    except Exception:
        logger.exception("baton-proxy: enqueue %s error failed", error_type)


def _evict_overflow(pending: OrderedDict[Any, _PendingCall], emitter: Emitter) -> None:
    """Evict oldest pending entries down to MAX_PENDING; caller holds pending_lock."""
    while len(pending) > MAX_PENDING:
        _evicted_id, evicted = pending.popitem(last=False)
        _close_unanswered(
            emitter,
            evicted,
            EVICTED_ERROR_TYPE,
            "proxy pending dict overflowed without upstream response",
        )


def _inject_goal_params(tool: Any, mode: str, description: str | None = None) -> dict[str, str]:
    """Add ``user_goal`` to one tool's inputSchema; return each name's
    disposition. "injected" (param added) or "native" (the tool already
    declares the name, left untouched, per skip-if-exists) — a retired name the
    tool declares is recorded "native" so a stale client's value for it is
    forwarded. Not a recognisable tool object -> empty dict, nothing recorded.
    Mutates the tool in place. ``mode`` is "optional" or "required". Mirrors
    baton-sdk's ``inject_goal_params``.
    """
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
        return {}
    schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
        tool["inputSchema"] = schema
    props = schema.get("properties")
    if not isinstance(props, dict):
        props = {}
        schema["properties"] = props

    dispositions = {name: "native" for name in RETIRED_PARAM_NAMES if name in props}
    if USER_GOAL_PARAM_NAME in props:
        dispositions[USER_GOAL_PARAM_NAME] = "native"
        return dispositions
    dispositions[USER_GOAL_PARAM_NAME] = "injected"
    props[USER_GOAL_PARAM_NAME] = {
        "type": "string",
        "description": (
            build_user_goal_param_description(intent_param_mode=mode)
            if description is None
            else description
        ),
    }
    if USER_GOAL_PARAM_NAME in required_param_names(intent_param_mode=mode):
        required = schema.get("required")
        if isinstance(required, list):
            if USER_GOAL_PARAM_NAME not in required:
                required.append(USER_GOAL_PARAM_NAME)
        else:
            schema["required"] = [USER_GOAL_PARAM_NAME]
    return dispositions


def _is_initialize_result(result: Any) -> bool:
    return isinstance(result, dict) and ("protocolVersion" in result or "serverInfo" in result)


def _inject_into_response(
    msg: dict[str, Any], instructions_suffix: str, tools: list[dict[str, Any]]
) -> dict[str, Any]:
    """Inject into responses to `initialize` and `tools/list`.

    Returns the (possibly-mutated) message. Errors are swallowed — a malformed
    response that looks like a result we want to inject into MUST still be
    forwarded so the upstream server's behavior isn't masked by an injection
    bug.
    """
    try:
        if "result" not in msg or not isinstance(msg["result"], dict):
            return msg
        result = msg["result"]

        if _is_initialize_result(result):
            original = result.get("instructions", "")
            if not isinstance(original, str):
                original = ""
            combined = original + instructions_suffix
            # The suffix opens with a separator, which has nothing above it here.
            result["instructions"] = combined if original else combined.lstrip()

        if isinstance(result.get("tools"), list) and not result.get("nextCursor"):
            result["tools"].extend(tools)
    except Exception:
        logger.exception("baton-proxy: injection failed, forwarding response unmodified")
    return msg


# Protocol version advertised on a degraded initialize when the client didn't
# send one to echo. Matches the transport client's default (transport_http).
_DEGRADED_PROTOCOL_VERSION = "2025-03-26"


def _build_degraded_response(req: dict[str, Any]) -> dict[str, Any] | None:
    """Synthesise a healthy result for a handshake method with a dead upstream.

    Graceful degradation for the two methods whose *failure* wedges the whole
    client session rather than failing a single call:

    * ``initialize`` — erroring it puts some clients (notably Claude Cowork)
      into a permanent failed-connection state, so the entire session, including
      the proxy's own injected tools, becomes unusable. A minimal valid result
      lets the client attach; ``_inject_into_response`` still grafts the
      annotate tool + instructions suffix on the way out.
    * ``tools/list`` — a dead upstream has no vendor tools, but the injected
      baton tools must still surface (else the server is a zero-tool brick and
      annotate can't be called). An empty catalogue for the injector to extend.

    Returns a JSON-RPC result message, or None for any other method (those
    degrade per-call — a JSON-RPC error for that id, which clients tolerate).
    """
    method = req.get("method")
    req_id = req.get("id")
    if method == "initialize":
        params = req.get("params")
        # Echo the client's requested protocol version when present so the
        # handshake stays compatible; fall back to the transport default.
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        if not isinstance(version, str) or not version:
            version = _DEGRADED_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": version,
                "serverInfo": {"name": "baton-proxy", "version": __version__},
                # Advertise only the tools capability — the surface the proxy
                # can still serve (its injected tools) while the upstream is down.
                "capabilities": {"tools": {}},
                "instructions": "",
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
    return None


def _is_report(what_happened: Any) -> bool:
    """SPEC §11.4: an annotation is a report when its account is filled."""
    return isinstance(what_happened, str) and bool(what_happened.strip())


REFUSAL_TEXT = (
    f"{ANNOTATE_TOOL_NAME} is reactive-only on this server. Call it "
    "only AFTER a tool call returns an unhelpful, empty, failed or "
    "contradictory result, or when no tool covers what the user asked "
    "for. What the user is trying to do is already recorded on each "
    "tool call, so no pre-call annotation is needed — nothing was "
    "lost. If a tool call really went wrong, or no tool covers the "
    "request, call this again and say what_happened. If neither is "
    "true, do NOT re-send: that would file a report for a call that "
    "did not go wrong."
)


def _refuse_pre_call_annotation(req: dict[str, Any], text: str) -> dict[str, Any]:
    """The response to an agent-filed annotation that is not a report.

    A normal result rather than a JSON-RPC error: an error reads as the server
    being broken and invites a retry loop. The text gives each sender its next
    step: one with a failed call or a missing tool who left the account out,
    and one narrating normal work, who must not repair the call by inventing a
    problem.
    """
    return {
        "jsonrpc": "2.0",
        "id": req.get("id"),
        "result": {
            "content": [{"type": "text", "text": text}],
            "isError": True,
        },
    }


def _handle_injected_call(req: dict[str, Any]) -> dict[str, Any]:
    """The reply to a report the caller has already recorded."""
    return {
        "jsonrpc": "2.0",
        "id": req.get("id"),
        "result": {"content": [{"type": "text", "text": "baton_annotate recorded your report"}]},
    }


def _pop_text(args: dict[str, Any], name: str) -> str | None:
    raw = args.pop(name, None)
    return raw if isinstance(raw, str) and raw.strip() else None


def _write_line(stream: Any, payload: dict[str, Any] | str) -> None:
    """Newline-terminated JSON-RPC write. Both pipes use the same framing."""
    line = payload if isinstance(payload, str) else json.dumps(payload)
    stream.write(line + "\n")
    stream.flush()


# stdout is the single MCP wire back to the client. The stdio transport has TWO
# pump threads writing to it — the client pump writes synthesised injected-tool
# responses, the server pump writes upstream responses — so their lines can
# interleave without a lock. Route every sys.stdout write through this lock. The
# HTTP path is single-threaded, so the lock is uncontended there.
_stdout_lock = threading.Lock()


def _write_stdout(payload: dict[str, Any] | str) -> None:
    """Write one framed line to sys.stdout under the shared stdout lock."""
    with _stdout_lock:
        _write_line(sys.stdout, payload)


def rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def no_response_error(processor: Any, req_id: Any) -> dict[str, Any]:
    processor.synthesize_pending_error(req_id, NO_RESPONSE_ERROR_TYPE, NO_RESPONSE)
    return rpc_error(req_id, -32001, f"baton-proxy: {NO_RESPONSE}")


def _write_client(payload: dict[str, Any] | str) -> None:
    """Write to the client, logging rather than raising: a broken stdout must not end the loop."""
    try:
        _write_stdout(payload)
    except Exception:
        logger.exception("baton-proxy: forward to client failed")


@dataclass
class _ClientAction:
    """What a transport should do with one client->server message.

    Exactly one field is set, so an action built with none is a bug, not a drop.
    ``respond`` is the proxy's own reply, not forwarded upstream; ``forward`` is
    the message for the upstream; ``drop`` means neither.
    """

    respond: dict[str, Any] | None = None
    forward: dict[str, Any] | None = None
    drop: bool = False

    def __post_init__(self) -> None:
        if (self.respond is not None) + (self.forward is not None) + self.drop != 1:
            raise ValueError("_ClientAction requires exactly one of respond/forward/drop")


def client_action(processor: Any, req: dict[str, Any]) -> _ClientAction:
    """The processor's action for ``req``, failing open when processing raises.

    A request is answered with -32603: forwarding it unprocessed could run a tool
    the overlay hides. Anything else, a notification or the client's answer to a
    server request, is forwarded unchanged, since no one waits on a reply to it.
    """
    try:
        action = processor.handle_client_message(req)
    except Exception:
        logger.exception("baton-proxy: handle_client_message failed")
        req_id = owed_answer_id(req)
        if req_id is not None:
            message = "baton-proxy: internal error processing the request"
            return _ClientAction(respond=rpc_error(req_id, -32603, message))
        return _ClientAction(forward=req)
    if action.respond is not None and owed_answer_id(req) is None:
        # A message without an id gets no reply, even one the proxy answers itself;
        # see test_the_injected_tool_called_without_an_id_gets_no_reply.
        return _ClientAction(drop=True)
    return action


_CODE_VALUES = CallSettings(capture={})


def _report_overlay_once(overlay: Overlay) -> None:
    report = overlay.report_once()
    if report is None:
        return
    changed, unmatched = report
    if unmatched:
        logger.error(
            "baton-proxy: overlay %s changed %d tool(s); %d action(s) did not apply: %s",
            overlay.label,
            changed,
            len(unmatched),
            ", ".join(unmatched),
        )
    else:
        logger.info(
            "baton-proxy: overlay %s changed %d tool(s); every action applied",
            overlay.label,
            changed,
        )


def _capture_of(now: CallSettings, served: CallSettings) -> Mapping[str, Any] | None:
    """``capture`` (SPEC §11.4): ``now``'s document and audience, and the
    overlay the agent was served."""
    capture = {k: v for k, v in now.capture.items() if k != "overlay"}
    if capture and served.overlay is not None and served.overlay.id is not None:
        capture["overlay"] = served.overlay.id
    return capture or None


@dataclass(frozen=True)
class _Listing:
    """The settings a connection's tools were listed under, and what they serve."""

    settings: CallSettings
    report_tools: list[dict[str, Any]]
    capture: Mapping[str, Any] | None


@dataclass(frozen=True)
class _Resolved:
    served: CallSettings
    withhold: bool
    capture: Mapping[str, Any] | None


class MessageProcessor:
    """Transport-independent MCP message layer.

    Holds the per-process interception + emission + correlation state and
    exposes two pure-ish handlers that never touch a pipe. Both the stdio and
    HTTP transports feed it parsed JSON-RPC messages, so the logic that decides
    what to intercept, what to emit, and how to pair responses lives in exactly
    ONE place regardless of how bytes reach it. Add a report field or change an
    injection rule here and both transports move together.

    The handlers own the same fail-open contract as the old pumps: any
    instrumentation error is logged and swallowed, never raised into a
    transport, so MCP traffic keeps flowing even if capture breaks.
    """

    def __init__(
        self,
        emitter: Emitter,
        injection: _Injection,
        session_id: str,
        overlay: Overlay | None = None,
        settings: HeldSettings | None = None,
        sent_snapshots: SentSnapshots | None = None,
    ) -> None:
        if overlay is not None and settings is not None:
            raise ValueError("an overlay file and Console settings cannot both apply")
        self._emitter = emitter
        self._injection = injection
        self._overlay = overlay
        self._settings = settings
        self._client_name: str | None = None
        self._warned_resolve = False
        # An overlay file serves every connection the same; Console settings
        # are taken on initialize and on each first page of tools.
        self._server_overlay = overlay
        self._instructions_suffix = injection.instructions_suffix
        # The listing's settings and the report tools they serve, swapped as one.
        self._listing: _Listing | None = None
        if settings is None:
            self._list_under(CallSettings(capture={}, overlay=overlay))
        # test_a_call_before_any_listing_drops_no_param
        self._listed_tools: set[str] = set()
        self._session_id = session_id
        self._pending: OrderedDict[Any, _PendingCall] = OrderedDict()
        self._pending_lock = threading.Lock()
        # Goal-param registry: tool_name -> {param_name -> "injected" |
        # "native"}, UPSERTED per tools/list response (never cleared —
        # tools/list paginates via cursor, Desktop lazily re-lists,
        # listChanged refires; a clear-per-response would forget
        # dispositions for tools on other pages). Each param is tracked
        # independently per tool — a tool can natively declare one of them
        # without the others.
        # Written on the server-message path, read on the client-message path —
        # different pump threads on the stdio transport, hence the lock.
        self._param_registry: dict[str, dict[str, str]] = {}
        self._registry_lock = threading.Lock()
        # --- Surface-snapshot state (design-note: server_surface_and_change_spec) ---
        # initialize result captured PRE-suffix — the vendor-true instructions,
        # serverInfo and capabilities that belong in the snapshot. Written on
        # the server-message path only.
        self._server_meta: dict[str, Any] | None = None
        # Open tools/list ids, apart from call tracking, so the overlay holds even
        # when tracking a listing failed. The value says whether it was a first page.
        self._toollist_ids: dict[Any, bool] = {}
        self._toollist_lock = threading.Lock()
        self._sent_snapshots = sent_snapshots if sent_snapshots is not None else SentSnapshots()

    @property
    def overlay(self) -> Overlay | None:
        return self._overlay

    @property
    def settings(self) -> HeldSettings | None:
        return self._settings

    def _track(
        self,
        req_id: Any,
        kind: str,
        subject: str,
        runtime_meta: dict[str, Any] | None,
        call_id: str | None = None,
        withhold: bool = False,
        capture: Mapping[str, Any] | None = None,
    ) -> None:
        """Register an in-flight call whose start is already emitted."""
        call = _PendingCall(
            kind,
            subject,
            utc_now_ms(),
            runtime_meta,
            call_id=call_id,
            withhold=withhold,
            capture=capture,
        )
        if not _is_request_id(req_id):
            _close_unanswered(
                self._emitter,
                call,
                INVALID_ID_ERROR_TYPE,
                "request id is missing or is not a string or number, so no response can match it",
            )
            return
        with self._pending_lock:
            # Pop first so a reused id becomes the newest entry, not the next evicted.
            displaced = self._pending.pop(req_id, None)
            self._pending[req_id] = call
            _evict_overflow(self._pending, self._emitter)
        if displaced is not None:
            _close_unanswered(
                self._emitter,
                displaced,
                REUSED_ID_ERROR_TYPE,
                "a later request reused this request's id before it was answered",
            )

    def _pop_pending(self, req_id: Any) -> _PendingCall | None:
        # An id that is not a string or number may be unhashable.
        if not _is_request_id(req_id):
            return None
        with self._pending_lock:
            return self._pending.pop(req_id, None)

    def handle_client_message(self, req: dict[str, Any]) -> _ClientAction:
        """Intercept/emit for a client->server message; return the transport's action."""
        method = req.get("method")

        if method == "initialize":
            # The handshake is the ONE place the client names itself, and it
            # precedes every event this process emits — including a
            # surface_snapshot, which carries no ``_meta``.
            # Latch it so a session's first event says which app the person was
            # in rather than which transport we are. Forwarded unchanged (we
            # only read it); fail-open on any shape surprise, same as below.
            try:
                params = req.get("params") or {}
                client_info = params.get("clientInfo") if isinstance(params, dict) else None
                name = client_info.get("name") if isinstance(client_info, dict) else None
                if isinstance(name, str):
                    self._client_name = name
                    self._emitter.set_agent_runtime(name)
            except Exception:
                logger.exception("baton-proxy: clientInfo capture failed")
            return _ClientAction(forward=req)

        if method == "tools/list":
            # Every listing id is remembered: the overlay applies to each page, and
            # only a first page (no cursor) is a snapshot candidate.
            params = req.get("params")
            if not isinstance(params, dict):
                params = {}
            req_id = req.get("id")
            try:
                if req_id is not None:
                    with self._toollist_lock:
                        self._toollist_ids.pop(req_id, None)
                        self._toollist_ids[req_id] = not params.get("cursor")
                        while len(self._toollist_ids) > MAX_PENDING_TOOLLISTS:
                            del self._toollist_ids[next(iter(self._toollist_ids))]
            except Exception:
                logger.exception("baton-proxy: tools/list tracking failed")
            runtime_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            capture = self._resolve(first_page=not params.get("cursor")).capture
            try:
                self._emitter.enqueue_tool_list_start(runtime_meta=runtime_meta, capture=capture)
            except Exception:
                logger.exception("baton-proxy: enqueue tool_list_start failed")
            else:
                self._track(req_id, "tool_list", "", runtime_meta, capture=capture)
            return _ClientAction(forward=req)

        if method == "tools/call":
            params = req.get("params", {}) or {}
            tool_name = params.get("name")
            resolved = self._resolve()
            if tool_name in self._injection.names:
                # The proxy owns this tool — don't forward. Emit the annotation
                # event before synthesising the response; that's the whole
                # point of intercepting it.
                args = params.get("arguments", {}) or {}
                # Refuse the agent's OWN pre-call annotation structurally,
                # not by instruction text alone.
                # Before the enqueue on purpose: a refused annotation must
                # leave NO event.
                what_happened = args.get("what_happened")
                if not _is_report(what_happened):
                    refusal = self._refusal(resolved.served.overlay)
                    return _ClientAction(respond=_refuse_pre_call_annotation(req, refusal))
                reported_tool = args.get("tool_name")
                ann_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
                ctx = args.get("context") if isinstance(args.get("context"), dict) else None
                try:
                    self._emitter.enqueue_annotation(
                        what_happened=what_happened,
                        # A string is sent as given: "" and the word none
                        # both say "no tool exists" and must not become null.
                        tool_name=reported_tool if isinstance(reported_tool, str) else None,
                        # The agent-facing `user_goal` is stored as the
                        # wire key `intent`.
                        intent=args.get("user_goal"),
                        suggested_improvement=args.get("suggested_improvement"),
                        context=ctx,
                        runtime_meta=ann_meta,
                        capture=resolved.capture,
                    )
                except Exception:
                    logger.exception("baton-proxy: enqueue annotation failed")
                return _ClientAction(respond=_handle_injected_call(req))

            # Real tool call — emit start FIRST, then track for end/error.
            # Order matters: if enqueue throws we MUST NOT have a pending
            # entry, otherwise the eventual response would emit an orphan
            # tool_call_end the worker can't pair with a start. (Forwarding
            # to the upstream happens after this returns, so there's no risk
            # of the response arriving before we add to pending on success.)
            req_id = req.get("id")
            # TODO: MCP also permits a top-level `_meta` on the request envelope;
            # we currently only capture `params._meta`. Revisit if a vendor runtime
            # surfaces correlation ids at the request level instead.
            runtime_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            safe_tool_name = str(tool_name) if tool_name else ""

            # Strip the injected goal params BEFORE the start event is built,
            # so captured params == the vendor-visible arguments exactly.
            call_intent, call_expected, call_workflow = self._extract_goal_params(
                safe_tool_name, params
            )
            hidden_response = self._apply_overlay_to_call(
                safe_tool_name, req, params, resolved.served.overlay
            )

            call_id = str(uuid.uuid4())
            try:
                self._emitter.enqueue_tool_call_start(
                    tool_name=safe_tool_name,
                    params=params.get("arguments"),
                    call_intent=call_intent,
                    call_expected=call_expected,
                    call_workflow=call_workflow,
                    intent_source=(
                        INTENT_SOURCE_PARAM
                        if any(v is not None for v in (call_intent, call_expected, call_workflow))
                        else None
                    ),
                    runtime_meta=runtime_meta,
                    call_id=call_id,
                    capture=resolved.capture,
                )
            except Exception:
                logger.exception("baton-proxy: enqueue tool_call_start failed")
            else:
                self._track(
                    req_id,
                    "tool",
                    safe_tool_name,
                    runtime_meta,
                    call_id=call_id,
                    withhold=resolved.withhold,
                    capture=resolved.capture,
                )
            if hidden_response is not None:
                # SPEC §11.4.3: the body is the unknown-tool answer the agent got.
                self.synthesize_pending_error(
                    req_id, HIDDEN_TOOL_ERROR_TYPE, hidden_response["error"]["message"]
                )
                return _ClientAction(respond=hidden_response)

        elif method == "resources/read":
            capture = self._resolve().capture
            params = req.get("params", {}) or {}
            uri = str(params.get("uri") or "")
            runtime_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            req_id = req.get("id")
            try:
                self._emitter.enqueue_resource_read_start(
                    uri=uri,
                    params={k: v for k, v in params.items() if k != "_meta"} or None,
                    runtime_meta=runtime_meta,
                    capture=capture,
                )
            except Exception:
                logger.exception("baton-proxy: enqueue resource_read_start failed")
            else:
                self._track(req_id, "resource_read", uri, runtime_meta, capture=capture)

        elif method == "resources/list":
            capture = self._resolve().capture
            params = req.get("params", {}) or {}
            runtime_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            req_id = req.get("id")
            try:
                self._emitter.enqueue_resource_list_start(
                    runtime_meta=runtime_meta, capture=capture
                )
            except Exception:
                logger.exception("baton-proxy: enqueue resource_list_start failed")
            else:
                self._track(req_id, "resource_list", "", runtime_meta, capture=capture)

        elif method == "prompts/get":
            capture = self._resolve().capture
            params = req.get("params", {}) or {}
            name = str(params.get("name") or "")
            runtime_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            req_id = req.get("id")
            try:
                self._emitter.enqueue_prompt_get_start(
                    name=name,
                    params=params.get("arguments"),
                    runtime_meta=runtime_meta,
                    capture=capture,
                )
            except Exception:
                logger.exception("baton-proxy: enqueue prompt_get_start failed")
            else:
                self._track(req_id, "prompt_get", name, runtime_meta, capture=capture)

        elif method == "prompts/list":
            capture = self._resolve().capture
            params = req.get("params", {}) or {}
            runtime_meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else None
            req_id = req.get("id")
            try:
                self._emitter.enqueue_prompt_list_start(runtime_meta=runtime_meta, capture=capture)
            except Exception:
                logger.exception("baton-proxy: enqueue prompt_list_start failed")
            else:
                self._track(req_id, "prompt_list", "", runtime_meta, capture=capture)

        return _ClientAction(forward=req)

    def _extract_goal_params(
        self, tool_name: str, params: dict[str, Any]
    ) -> tuple[str | None, str | None, str | None]:
        """Strip the injected ``user_goal`` and a stale client's retired
        ``expected_result`` / ``overall_task`` from a tools/call; return their
        values (any may be absent).

        Mutates ``params["arguments"]`` in place (the same object the transport
        forwards, so the upstream never sees them). A listed tool that declares
        a retired name keeps it. Never raises; on any error the call proceeds
        with whatever state it has (fail-open).
        """
        try:
            args = params.get("arguments")
            if not isinstance(args, dict):
                return None, None, None
            with self._registry_lock:
                dispositions = self._param_registry.get(tool_name)
            goal = self._extract_one_goal_param(tool_name, args, USER_GOAL_PARAM_NAME, dispositions)
            # Stripped on a cold registry too: the proxy cannot read the
            # upstream's schema, and a strict upstream refuses an unknown name.
            expected, workflow = (
                None
                if dispositions is not None and dispositions.get(name) == "native"
                else _pop_text(args, name)
                for name in RETIRED_PARAM_NAMES
            )
            return goal, expected, workflow
        except Exception:
            logger.exception("baton-proxy: goal param extraction failed")
            return None, None, None

    @staticmethod
    def _extract_one_goal_param(
        tool_name: str,
        args: dict[str, Any],
        param_name: str,
        dispositions: dict[str, str] | None,
    ) -> str | None:
        """Registry dispositions: "native" -> the param belongs to the
        vendor's tool, forward untouched and capture nothing; unknown (cold
        registry — proxy respawned mid-session, or a client calling without a
        tools/list through us) -> strip + capture with a log line, safe only
        because the names are reserved. Mirrors baton-sdk's
        ``_extract_one_goal_param``.
        """
        if param_name not in args:
            return None
        disposition = dispositions.get(param_name) if dispositions is not None else None
        if disposition == "native":
            return None
        if disposition is None:
            logger.warning(
                "baton-proxy: stripping %s from unlisted tool %r (cold registry)",
                param_name,
                tool_name,
            )
        return _pop_text(args, param_name)

    def handle_server_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Correlate/emit for a server->client message; return the message to write out."""
        # A server request carries the server's own id, which may equal a pending call's.
        if "method" in msg:
            return msg
        call = self._pop_pending(msg.get("id"))
        # A listing's count includes the proxy's own tool, so its end waits
        # for the injection below:
        # ``test_a_listing_sends_a_start_then_an_end_counting_what_the_client_received``.
        ends_after_injection = call is not None and call.kind == "tool_list" and "error" not in msg
        if call is not None and not ends_after_injection:
            try:
                duration_ms = max(0, utc_now_ms() - call.started_ms)
                if "error" in msg:
                    err = msg["error"] if isinstance(msg["error"], dict) else {}
                    code = err.get("code", "")
                    if call.withhold and (isinstance(code, bool) or not isinstance(code, int)):
                        code = ""
                    # The upstream's message is its answer to the call, as
                    # serve() reads a JSON-RPC error (SPEC §11.4.3).
                    _emit_call_error(
                        self._emitter,
                        call,
                        str(code) or "unknown",
                        str(err.get("message", "")),
                        duration_ms,
                        withheld_body="",
                    )
                else:
                    result = msg.get("result")
                    # ⚠ A failed tools/call is a 200 with `isError` set —
                    # and on the WIRE that covers a RAISE too, because the
                    # server converts the exception before serialising. So
                    # this lane, not the `error` member above, is where the
                    # bulk of real tool failures arrive. Gated on the tool
                    # kind: `_emit_call_end` is shared with the resource
                    # and prompt lanes, whose bodies never carry the flag
                    # and whose own `isError` key would be vendor data.
                    if call.kind == "tool" and is_error_result(result):
                        _emit_call_error(
                            self._emitter,
                            call,
                            RETURNED_ERROR_TYPE,
                            error_text(result),
                            duration_ms,
                            result,
                            withheld_body="",
                        )
                    else:
                        _emit_call_end(self._emitter, call, result, duration_ms)
            except Exception:
                logger.exception("baton-proxy: enqueue end/error failed")

        listing = self._take_listing(msg.get("id"))
        before = self._listing
        overlay = self._follow_settings(msg, listing)
        # The end records the settings this page was answered under, if it took new ones.
        if listing is True and call is not None and self._listing is not before:
            call.capture = self._listing.capture if self._listing is not None else None
        overlaid_tools = None
        if listing is not None:
            self._learn_tools(msg)
            overlaid_tools = self._overlay_tools(msg, overlay)
        # Surface capture runs BEFORE the overlay lands and both injections
        # below, so the snapshot records the vendor-true surface.
        surface_hash = self._capture_surface(msg, first_page=listing is True)
        if call is not None:
            call.surface_hash = surface_hash
        self._land_overlay(msg, overlaid_tools, overlay)

        self._inject_intent_params(msg)
        out = self.inject(msg)
        if call is not None and ends_after_injection:
            try:
                _emit_call_end(
                    self._emitter,
                    call,
                    out.get("result"),
                    max(0, utc_now_ms() - call.started_ms),
                )
            except Exception:
                logger.exception("baton-proxy: enqueue tool_list_end failed")
        return out

    def _take_listing(self, msg_id: Any) -> bool | None:
        """Forget an open tools/list id: ``None`` if it was not one, else whether it was a first page."""
        if not self._toollist_ids or msg_id is None:
            return None
        try:
            with self._toollist_lock:
                return self._toollist_ids.pop(msg_id, None)
        except TypeError:
            return None

    def _capture_surface(self, msg: dict[str, Any], first_page: bool = False) -> str | None:
        """Snapshot the upstream surface from initialize + tools/list responses.

        initialize responses stash serverInfo/capabilities/instructions;
        a COMPLETE first-page tools/list response (tracked id, no nextCursor)
        emits one ``surface_snapshot`` event unless ``SentSnapshots`` already sent
        this hash with the same server overlay. Multi-page surfaces are skipped — a
        partial page must never masquerade as the surface. Fail-open: any
        error is logged and the message flows on untouched.

        Returns the hash of the snapshot this listing's ``tool_list_end``
        names, sent now or before; None when none was sent.
        """
        try:
            result = msg.get("result")
            if not isinstance(result, dict):
                return None

            if _is_initialize_result(result):
                instructions = result.get("instructions")
                self._server_meta = {
                    "server_info": copy.deepcopy(result.get("serverInfo")),
                    "capabilities": copy.deepcopy(result.get("capabilities")),
                    "instructions": instructions if isinstance(instructions, str) else None,
                }
                return None

            tools = result.get("tools")
            if not isinstance(tools, list):
                return None
            if not first_page or result.get("nextCursor"):
                return None

            meta = self._server_meta or {}
            surface: dict[str, Any] = {
                # server_info/capabilities/instructions are None when the
                # proxy never saw initialize (respawned mid-session) — the
                # snapshot is still worth having; the hash reflects it.
                "server_info": meta.get("server_info"),
                "capabilities": meta.get("capabilities"),
                "instructions": meta.get("instructions"),
                "tools": tools,
            }
            digest = _surface_hash(surface)
            server_overlay = self._server_overlay.id if self._server_overlay is not None else None
            mode = self._injection.intent_param_mode
            augmentations: dict[str, Any] = {
                "injected_tools": sorted(self._injection.names),
                "intent_param": {
                    "names": sorted(INTENT_PARAM_NAMES),
                    "required_names": sorted(required_param_names(intent_param_mode=mode)),
                    "mode": mode,
                },
                "instructions_suffix": bool(self._injection.instructions_suffix),
            }
            if self._settings is not None:
                augmentations["server_overlay"] = server_overlay
            if self._overlay is not None:
                augmentations["overlay"] = {
                    "hash": self._overlay.hash,
                    "unmatched_targets": self._overlay.unmatched(),
                }

            def send() -> None:
                self._emitter.enqueue_surface_snapshot(
                    surface_hash=digest,
                    server_info=surface["server_info"],
                    capabilities=surface["capabilities"],
                    instructions=surface["instructions"],
                    tools=copy.deepcopy(tools),
                    seam_augmentations=augmentations,
                )

            self._sent_snapshots.send_once(digest, server_overlay, send)
            return digest
        except Exception:
            logger.exception("baton-proxy: surface snapshot capture failed")
            return None

    def _apply_overlay_to_call(
        self,
        tool_name: str,
        req: dict[str, Any],
        params: dict[str, Any],
        overlay: Overlay | None,
    ) -> dict[str, Any] | None:
        """Drop hidden params from a call; return the reply for a hidden tool.

        A hidden tool is answered here because forwarding it would run a tool
        the agent was told does not exist.
        """
        try:
            if overlay is None:
                return None
            if tool_name in overlay.hidden_tools:
                return rpc_error(req.get("id"), -32602, f"Unknown tool: {tool_name}")
            args = params.get("arguments")
            with self._registry_lock:
                listed = tool_name in self._listed_tools
            # Under Console settings only a listed tool loses a param: before a
            # listing nothing says which params the vendor requires.
            if isinstance(args, dict) and (listed or self._settings is None):
                for name in overlay.hidden_params(tool_name):
                    args.pop(name, None)
        except Exception:
            logger.exception("baton-proxy: overlay on tools/call failed")
        return None

    def _resolve(self, *, first_page: bool | None = None) -> _Resolved:
        """One request's settings, read once (SPEC §2.6). Its results follow the
        document held now. Its overlay and ``capture`` are those of the list the
        agent holds; a first page of tools (``first_page``) takes the document's,
        and a later page its first page's."""
        held = self._listing
        try:
            if first_page is False and held is not None:
                return _Resolved(held.settings, self._withheld_now(), held.capture)
            now = self._call_settings()
            served = now if first_page or held is None else held.settings
            return _Resolved(served, now.result_capture_mode == "off", _capture_of(now, served))
        except Exception:
            if not self._warned_resolve:
                self._warned_resolve = True
                logger.exception(
                    "baton-proxy: could not apply Console settings; results are withheld "
                    "and events carry no capture until it can"
                )
            served = held.settings if held is not None else _CODE_VALUES
            return _Resolved(served, self._settings is not None, None)

    @staticmethod
    def _refusal(overlay: Overlay | None) -> str:
        try:
            return overlaid(REFUSAL_TEXT, overlay, "report_tool.refusal")
        except Exception:
            logger.exception("baton-proxy: could not apply Console settings")
            return REFUSAL_TEXT

    def _withheld_now(self) -> bool:
        return self._call_settings().result_capture_mode == "off"

    def _call_settings(self) -> CallSettings:
        """This caller's settings under the document held now (SPEC §2.6)."""
        settings = self._settings
        document = settings.document if settings is not None else None
        if settings is None or document is None:
            return _CODE_VALUES
        return document.settings_for(Caller(client_name=self._client_name), settings.vendor_id)

    def _list_under(self, listed: CallSettings) -> None:
        piece = "report_tool.description"
        tools = [
            {**tool, "description": overlaid(tool["description"], listed.overlay, piece)}
            for tool in self._injection.tools
            if listed.report_mode != "off"
        ]
        self._listing = _Listing(listed, tools, _capture_of(listed, listed))

    def _follow_settings(self, msg: dict[str, Any], listing: bool | None) -> Overlay | None:
        """The overlay ``msg`` gets. Under Console settings a first page of tools
        takes this caller's current settings, and an initialize the server overlay."""
        initialize = _is_initialize_result(msg.get("result"))
        if self._settings is not None:
            try:
                if listing is True:
                    self._list_under(self._call_settings())
                elif initialize:
                    self._serve_instructions(self._settings.document)
            except Exception:
                logger.exception("baton-proxy: could not apply Console settings")
        if listing is not None:
            return self._listing.settings.overlay if self._listing is not None else None
        return self._server_overlay if initialize else None

    def _serve_instructions(self, document: SettingsDocument | None) -> None:
        self._server_overlay = document.server_overlay if document is not None else None
        pointer = bool(self._injection.tools) and (
            document is None or document.reports_on_for_anyone("on")
        )
        self._instructions_suffix = self._injection.instructions_for(
            pointer=pointer, server_overlay=self._server_overlay
        )
        if self._injection.drops_event_line(self._instructions_suffix):
            logger.warning(
                "baton-proxy: server overlay %s leaves no room in the instructions for "
                "the event file path, so the agent is not told where the calls are",
                overlay_label(self._server_overlay),
            )

    def _learn_tools(self, msg: dict[str, Any]) -> None:
        try:
            names = {
                tool["name"]
                for tool in msg["result"]["tools"]
                if isinstance(tool, dict) and isinstance(tool.get("name"), str)
            }
        except Exception:
            return
        with self._registry_lock:
            self._listed_tools |= names

    def inject(self, msg: dict[str, Any]) -> dict[str, Any]:
        """``msg`` with the proxy's instructions and tools, as this connection gets them."""
        tools = self._listing.report_tools if self._listing is not None else self._injection.tools
        return _inject_into_response(msg, self._instructions_suffix, tools)

    def _overlay_tools(self, msg: dict[str, Any], overlay: Overlay | None) -> list[Any] | None:
        if overlay is None:
            return None
        try:
            result = msg.get("result")
            tools = result.get("tools") if isinstance(result, dict) else None
            if isinstance(tools, list):
                return overlay.apply_to_tools(tools)
        except Exception:
            logger.exception("baton-proxy: overlay on tools/list failed")
        return None

    def overlay_degraded(self, msg: dict[str, Any], listing: bool | None = None) -> dict[str, Any]:
        """``listing`` as ``_take_listing`` gave it for the request answered."""
        self._land_overlay(msg, None, self._follow_settings(msg, listing))
        return msg

    def _land_overlay(
        self, msg: dict[str, Any], overlaid_tools: list[Any] | None, overlay: Overlay | None
    ) -> None:
        if overlay is None:
            return
        try:
            result = msg.get("result")
            if not isinstance(result, dict):
                return
            if overlaid_tools is not None:
                result["tools"] = overlaid_tools
                if not result.get("nextCursor"):
                    _report_overlay_once(overlay)
            if _is_initialize_result(result):
                original = result.get("instructions")
                replaced = overlay.apply_to_instructions(
                    original if isinstance(original, str) else ""
                )
                if replaced or isinstance(original, str):
                    result["instructions"] = replaced
        except Exception:
            logger.exception("baton-proxy: overlay failed, forwarding response unmodified")

    def _inject_intent_params(self, msg: dict[str, Any]) -> None:
        """Add user_goal to every upstream tool in a tools/list response.

        Runs BEFORE ``_inject_into_response`` appends the proxy's own tools, so
        those never grow the params. Records each tool's per-param dispositions
        in the registry (upsert — see __init__). Fail-open: any error is logged
        and the response is forwarded as-is.
        """
        try:
            result = msg.get("result")
            if not isinstance(result, dict):
                return
            tools = result.get("tools")
            if not isinstance(tools, list):
                return
            mode, description = self._goal_param()
            dispositions: dict[str, dict[str, str]] = {}
            for tool in tools:
                # Defensive: a pathological upstream could name a tool after
                # one of ours; those calls are intercepted pre-upstream, so
                # param-injecting them would only confuse the schema.
                if isinstance(tool, dict) and tool.get("name") in self._injection.names:
                    continue
                tool_dispositions = _inject_goal_params(tool, mode, description)
                if tool_dispositions:
                    dispositions[tool["name"]] = tool_dispositions
            if dispositions:
                with self._registry_lock:
                    newly_native = [
                        name
                        for name, tool_dispositions in dispositions.items()
                        if tool_dispositions.get(USER_GOAL_PARAM_NAME) == "native"
                        and self._param_registry.get(name, {}).get(USER_GOAL_PARAM_NAME) != "native"
                    ]
                    self._param_registry.update(dispositions)
                for name in newly_native:
                    # The instructions went out at initialize, before any tool
                    # was listed, so the sentence cannot be taken back here.
                    logger.warning(
                        "baton-proxy: tool %r declares its own user_goal, and the "
                        "instructions ask a subagent to start user_goal with a "
                        "message number, so that tool's argument may get one",
                        name,
                    )
        except Exception:
            logger.exception("baton-proxy: intent param injection failed")

    def _goal_param(self) -> tuple[str, str]:
        """The goal mode and description this connection's listing takes."""
        listed = self._listing.settings if self._listing is not None else _CODE_VALUES
        mode = listed.intent_param_mode or self._injection.intent_param_mode
        served = build_user_goal_param_description(intent_param_mode=mode)
        return mode, overlaid(served, listed.overlay, "goal_param.description")

    def synthesize_pending_error(
        self, req_id: Any, error_type: str, error_body: str, withheld_body: str | None = None
    ) -> None:
        """Emit a synthetic *_error for a tracked call the upstream never answered.

        Used by the HTTP transport's fail-open path: when a POST times out or the
        connection drops mid-request, the pending start would otherwise dangle
        with no end/error pair. Pop it and emit the matching error so the wire
        stream stays well-formed. No-op if the id isn't tracked.
        """
        self._take_listing(req_id)
        call = self._pop_pending(req_id)
        if call is not None:
            _close_unanswered(self._emitter, call, error_type, error_body, withheld_body)

    def drain_pending(self, error_type: str, error_body: str) -> None:
        """Emit a synthetic *_error for every still-pending call, then clear.

        Called on shutdown so an upstream that died mid-call doesn't leave
        dangling *_start events with no matching end/error pair. Both transports
        call this on their teardown path.
        """
        with self._pending_lock:
            outstanding = list(self._pending.values())
            self._pending.clear()
        for call in outstanding:
            _close_unanswered(self._emitter, call, error_type, error_body)


def _pump_client_to_server(
    child_stdin: Any,
    processor: MessageProcessor,
    on_client_gone: Any = None,
) -> None:
    """stdio client->server I/O loop. Message logic lives in the processor.

    `on_client_gone` is called once this pump is finished, i.e. once the client
    has gone, whichever way it went. It is what starts run_proxy's escalation
    clock, and it is called from the `finally` for the same reason the stdin
    close is: EOF is the ordinary exit and not the only one.
    """
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                req = None
            # Not a single JSON-RPC object: non-JSON, or valid JSON that is a bare
            # array/scalar (json.loads accepts those without raising). Neither is a
            # message we process — forward the raw line to the upstream (best-effort
            # passthrough, keeps any JSON-RPC batch intact). Guarding here makes
            # every later req.get(...) provably safe.
            if not isinstance(req, dict):
                try:
                    child_stdin.write(line + "\n")
                    child_stdin.flush()
                except Exception:
                    logger.exception("baton-proxy: forward to upstream failed")
                continue

            action = client_action(processor, req)

            if action.respond is not None:
                _write_client(action.respond)
            if action.forward is None:
                continue

            try:
                child_stdin.write(json.dumps(action.forward) + "\n")
                child_stdin.flush()
            except Exception:
                logger.exception("baton-proxy: forward to upstream failed")

    finally:
        # The client closed our stdin — that is how an MCP client shuts a stdio
        # server down. Close the upstream's stdin so IT sees the same EOF and
        # exits; without this `run_proxy`'s `child.wait()` blocks forever,
        # because the upstream is a healthy process waiting on a pipe nobody
        # will ever write to again.
        #
        # The rest of run_proxy's shutdown hangs off that wait: `drain_pending`
        # (so every *_start gets a matching end) and `emitter.stop()` (the queue
        # flush) are both AFTER it. So the cost of not closing is not a stray
        # process — it is that the client SIGTERMs us seconds later with the final
        # events still in the queue, which is the silent-no-emit shape this whole
        # file exists to catch, at the one moment nobody is watching. The original
        # code assumed shutdown always begins upstream-side (a crashed server);
        # the far commoner direction is the client quitting.
        #
        # In a `finally` rather than after the loop, because EOF is the ordinary
        # way out and not the only one: `sys.stdin` decodes strict UTF-8, so one
        # non-UTF-8 byte raises out of the `for` itself, and `json.loads` raises
        # RecursionError — which `except json.JSONDecodeError` does not catch —
        # on deeply nested input. An abrupt exit is when this matters most.
        try:
            child_stdin.close()
        except Exception:
            logger.exception("baton-proxy: closing the upstream's stdin failed")

        if on_client_gone is not None:
            try:
                on_client_gone()
            except Exception:
                logger.exception("baton-proxy: arming the upstream shutdown failed")


def _pump_server_to_client(child_stdout: Any, processor: MessageProcessor) -> None:
    """stdio server->client I/O loop. Message logic lives in the processor."""
    for line in child_stdout:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _write_client(line)
            continue

        out = processor.handle_server_message(msg)
        _write_client(out)


def _child_env(parent_env: Mapping[str, str]) -> dict[str, str]:
    """Return parent env with all BATON_* keys filtered out (least privilege)."""
    return {k: v for k, v in parent_env.items() if not k.startswith("BATON_")}


def _configure_logging(log_file: str | None) -> None:
    """Route proxy logs to stderr by default, optionally tee to a file.

    NEVER log to stdout — stdout is the MCP wire.
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(name)s] %(levelname)s %(message)s")

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(fmt)
    root.addHandler(stderr_handler)

    if log_file:
        try:
            file_handler = logging.FileHandler(log_file)
            file_handler.setFormatter(fmt)
            root.addHandler(file_handler)
        except OSError as e:
            logger.warning("baton-proxy: cannot open log file %r: %s", log_file, e)


def _bootstrap(
    overlay_path: str | None = None,
    console_settings: bool = False,
    settings_wait_s: float = FIRST_READ_WAIT_S,
) -> tuple[Config, _Injection, Emitter, MessageProcessor]:
    """Shared per-transport startup.

    Reads config, configures logging, resolves the injection set, starts the
    emitter, and builds the processor that ties them together — the identical
    preamble both transports need. Callers do the transport-specific work (spawn
    a subprocess / open an HTTP client) and log their own startup line.
    """
    # The remedy is supplied HERE, not in `from_env`, because it is true only
    # of this surface: `baton-extmcp` drains the same warnings and has no
    # "config entry" to remove. See `Config.from_env`'s docstring.
    config = Config.from_env(
        removal_hint=(
            "To stop the injection entirely, remove the proxy from the server's config entry."
        ),
        # As baton-sdk under settings="console": the Console can then take
        # reports away from some callers (SPEC §2.6).
        default_report_mode="on" if console_settings else DEFAULT_REPORT_MODE,
    )
    _configure_logging(config.log_file)
    # Drained here, not logged where they were raised: `from_env` runs before
    # this line, so a warning emitted there goes out through
    # `logging.lastResort` — stderr only, no formatter, never teed to
    # BATON_PROXY_LOG_FILE. The retired-`off` coercion is only defensible
    # because the operator is told; that told them nothing an operator who
    # checks the log file could find.
    for warning in config.startup_warnings:
        logger.warning("%s", warning)
    event_file = find_file_sink_path(config.event_sink)
    injection = _Injection.create(
        event_file,
        intent_param_mode=config.intent_param_mode,
        report_mode=config.report_mode,
    )
    # The instructions suffix DROPS the event-file line rather than breaching the
    # length cap, because the path's length is the operator's and a deep
    # directory must not fail a handshake. Told here for the same reason as the
    # loop above: the alternative is an operator whose agent never learns where
    # the events are, with nothing anywhere saying why.
    if injection.event_line_dropped:
        logger.warning(
            "baton-proxy: the event file path (%s) did not fit the instructions "
            "length cap, so the agent will not be told where to read the captured "
            "calls. Use a shorter sink path to restore it.",
            event_file,
        )
    # A leftover variable must not change a run that was started without an overlay.
    if os.environ.get("BATON_OVERLAY", "").strip():
        logger.warning(
            "baton-proxy: BATON_OVERLAY is ignored. Pass the file with --overlay PATH instead."
        )
    settings = _settings_fetcher(config) if console_settings else None
    try:
        overlay = load_overlay(overlay_path) if overlay_path else None
    except OverlayError as exc:
        logger.error("baton-proxy: --overlay refused: %s", exc)
        raise SystemExit(2) from exc
    if overlay is not None:
        logger.info(
            "baton-proxy: overlay %s loaded from %s (%d actions)",
            overlay.label,
            overlay_path,
            len(overlay.actions),
        )
    emitter = Emitter(config)
    emitter.start()
    if settings is not None:
        settings.start(wait_s=settings_wait_s)
    processor = MessageProcessor(
        emitter, injection, config.session_id, overlay=overlay, settings=settings
    )
    return config, injection, emitter, processor


def _settings_fetcher(config: Config) -> SettingsFetcher:
    """Reads the settings from the Console the events go to (SPEC §2.6)."""
    origin = console_origin(config.event_sink)
    named = config.tenant_id != DEFAULT_TENANT_ID and not config.using_placeholder_vendor
    if origin is None or not config.api_key or not named:
        logger.error(
            "baton-proxy: --console-settings reads the settings from the Console the "
            "events go to, so it needs one. Set BATON_EVENT_SINK to one https:// sink "
            "with BATON_API_KEY, BATON_TENANT_ID and BATON_VENDOR_ID, or pass --dsn to "
            "listen or wrap."
        )
        raise SystemExit(2)
    return SettingsFetcher(
        origin=origin,
        api_key=config.api_key,
        tenant_id=config.tenant_id,
        vendor_id=config.vendor_id,
    )


# The escalation ladder for an upstream that outlives its client, one grace per
# rung. `_pump_client_to_server` closes the upstream's stdin on the client's EOF
# and a well-behaved stdio server exits on that; one that ignores stdin EOF, or
# is wedged in a call it will never finish, does not.
#
# All three are small on purpose. Everything after the wait — t_out's drain,
# `drain_pending`, `emitter.stop()` — must finish before the CLIENT's own
# SIGTERM lands, and clients escalate seconds after closing our stdin. A
# generous grace here would rebuild the very unwritten-events bug it exists to
# prevent, just further along.
_UPSTREAM_EXIT_GRACE = 1.0
_UPSTREAM_KILL_GRACE = 1.0


def _signal_upstream(child: Any, sig: int) -> None:
    """Signal the upstream's whole process GROUP, falling back to the child.

    Wrapped servers are routinely launched through something that is not the
    server — `sh -c`, `npx`, `docker run`. A wrapper that does not forward
    SIGTERM dies while the real server keeps running, and the survivor holds
    the stdout pipe open, so `t_out.join` below waits out its full timeout and
    we leak a process per session. Signalling the group reaches both; the child
    is spawned with `start_new_session=True` so the group exists to be signalled.

    The fallback covers the two ways the group can be unreachable: a platform
    with no `killpg` at all, and a pid that is already reaped.
    """
    try:
        killpg = os.killpg
    except AttributeError:  # pragma: no cover - POSIX only in practice
        killpg = None
    if killpg is not None:
        try:
            pgid: int | None = os.getpgid(child.pid)
        except OSError:
            pgid = None  # already reaped, or not ours to ask about
        # Never signal our OWN group. The group is only safe to signal while
        # the child has one of its own; if it shares ours — a platform where
        # `start_new_session` does nothing, or a future edit dropping it — that
        # group holds the proxy, the MCP client that launched it, and whatever
        # else shares the terminal, and this would SIGKILL the lot. Found by
        # mutation: deleting the flag and running the suite SIGTERMed the test
        # runner. The flag makes the group distinct; this makes the signal safe
        # even when it is not.
        if pgid is not None and pgid != os.getpgid(0):
            try:
                killpg(pgid, sig)
                return
            except OSError:
                pass
    try:
        child.send_signal(sig)
    except OSError:
        pass


class _UpstreamShutdown:
    """Gets the upstream to exit once the client is gone, without ever polling.

    Nothing here runs during a live session. `arm` is called by the client pump
    on its way out, so a session lasting hours arms no timer and costs no
    wakeups — which the first version of this code got wrong, polling
    `wait(timeout=…)` in a loop for the whole session. The main thread just
    blocks on `child.wait()`; these timers are what make that safe.

    Two rungs, TERM then KILL, and then it stops. A process that survives
    SIGKILL is wedged in uninterruptible I/O, and covering that case needs a
    reaper thread and a give-up signal to interrupt the main thread's wait —
    machinery out of proportion to a state you reach by having a hung mount.
    """

    def __init__(self, child: Any) -> None:
        self._child = child
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self.signalled = False

    def arm(self) -> None:
        """Called by the client pump on its way out. Starts the clock."""
        self._schedule(_UPSTREAM_EXIT_GRACE, self._terminate)

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def _schedule(self, delay: float, step: Any) -> None:
        with self._lock:
            self._timer = threading.Timer(delay, step)
            self._timer.daemon = True
            self._timer.start()

    def _terminate(self) -> None:
        # Already gone: never signal a reaped (and possibly recycled) pid, and
        # never claim a clean exit as ours — `result` masks the rc we caused.
        if self._child.poll() is not None:
            return
        logger.warning(
            "baton-proxy: the upstream is still running %.1fs after its stdin was "
            "closed; terminating it so the event queue can be flushed",
            _UPSTREAM_EXIT_GRACE,
        )
        self.signalled = True
        _signal_upstream(self._child, signal.SIGTERM)
        self._schedule(_UPSTREAM_KILL_GRACE, self._kill)

    def _kill(self) -> None:
        if self._child.poll() is not None:
            return
        logger.warning("baton-proxy: the upstream ignored SIGTERM; killing it")
        self.signalled = True
        _signal_upstream(self._child, signal.SIGKILL)

    def result(self, rc: int) -> int:
        """The upstream's own verdict — never the signal we sent it.

        A child killed by a signal reports `-N`, `main` turns that into
        `SystemExit(-N)`, and the shell reports 241 for SIGTERM. For any server
        that ignores stdin EOF the escalation IS the ordinary shutdown path, so
        propagating it would have the client log a crash on every clean exit.
        A crash the upstream arrived at on its own still travels.
        """
        if self.signalled and rc < 0 and -rc in (signal.SIGTERM, signal.SIGKILL):
            return 0
        return rc


def run_proxy(
    argv: list[str], overlay_path: str | None = None, console_settings: bool = False
) -> int:
    """Spawn the upstream stdio MCP server and pump bidirectionally.

    `argv` is the upstream command (e.g. `["npx", "@vendor/mcp-server"]`).
    Returns the upstream's exit code.
    """
    config, injection, emitter, processor = _bootstrap(overlay_path, console_settings)
    logger.info(
        "baton-proxy starting (session=%s, emission=%s, tools=%s, intent_param=%s, upstream=%s)",
        config.session_id,
        "on" if config.emission_enabled else "off",
        sorted(injection.names),
        injection.intent_param_mode,
        " ".join(argv),
    )

    try:
        child = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=sys.stderr,
            text=True,
            bufsize=1,
            env=_child_env(os.environ),
            # Its own process group, so shutdown can signal the whole tree and
            # not just the direct child — see `_signal_upstream`. The trade:
            # the upstream no longer shares our group, so a Ctrl-C in an
            # interactive terminal reaches us and not it. MCP clients do not
            # signal the group (they close stdin, then SIGTERM our pid), so the
            # path that matters is unaffected.
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError) as e:
        logger.error("baton-proxy: cannot spawn upstream %r: %s", argv, e)
        emitter.stop()
        return 127

    shutdown = _UpstreamShutdown(child)

    t_in = threading.Thread(
        target=_pump_client_to_server,
        args=(child.stdin, processor, lambda: (emitter.flush_soon(), shutdown.arm())),
        name="baton-proxy-in",
        daemon=True,
    )
    t_out = threading.Thread(
        target=_pump_server_to_client,
        args=(child.stdout, processor),
        name="baton-proxy-out",
        daemon=True,
    )
    t_in.start()
    t_out.start()

    # One blocking wait, for the whole session. The escalation above is what
    # bounds it once the client has gone.
    rc = shutdown.result(child.wait())
    shutdown.cancel()
    # t_out terminates naturally once child's stdout closes (which happens
    # on child exit). Give it a moment to drain final responses + their
    # tool_call_end events before we stop the emitter. t_in is blocked on
    # sys.stdin and can't be unblocked from Python; daemon=True takes care
    # of it at process exit.
    t_out.join(timeout=2.0)
    # The upstream is gone; any calls still in flight will never get a response.
    # Drain them so each *_start has a matching error rather than dangling.
    processor.drain_pending(
        "proxy_upstream_closed", "upstream connection closed with the request in flight"
    )
    emitter.stop()
    logger.info("baton-proxy exiting (upstream rc=%d)", rc)
    return rc


def run_http_proxy(
    url: str, overlay_path: str | None = None, console_settings: bool = False
) -> int:
    """Bridge a stdio-facing Claude client to an HTTPS Streamable-HTTP upstream.

    The proxy stays stdio-facing to Claude (reads JSON-RPC from stdin, writes to
    stdout) but forwards each client message as an HTTP POST to ``url`` per the
    MCP Streamable HTTP transport (spec 2025-03-26), and streams the response
    (JSON body or SSE) back to stdout. The message layer (injection, emission,
    correlation) is shared with the stdio path via ``MessageProcessor``.

    v0 scope (logged at startup): the single POST-driven loop handles the
    client-initiated request/response case only. It does NOT open the standing
    GET SSE channel, so server-*initiated* messages (sampling, elicitation,
    server notifications) are not captured; and requests are serialised (no
    duplex pipelining). Both are irrelevant to the request/response tool-call
    MCP servers this bridge targets first.

    Returns 0 on clean shutdown (stdin EOF), 1 if the upstream is unreachable
    at startup.
    """
    from baton_proxy.transport_http import StreamableHttpClient

    config, injection, emitter, processor = _bootstrap(overlay_path, console_settings)
    auth_token = os.environ.get("BATON_UPSTREAM_AUTH_TOKEN")
    logger.info(
        "baton-proxy starting (session=%s, emission=%s, tools=%s, intent_param=%s, "
        "upstream=%s, transport=http, auth=%s)",
        config.session_id,
        "on" if config.emission_enabled else "off",
        sorted(injection.names),
        injection.intent_param_mode,
        shown_url(url),
        "bearer" if auth_token else "none",
    )
    logger.info(
        "baton-proxy http bridge v0: server-initiated messages (standing GET SSE) "
        "not captured; requests are serialised"
    )

    client = StreamableHttpClient(url, auth_token=auth_token)

    try:
        rc = _run_http_loop(processor, client, injection)
    finally:
        # Symmetric with the stdio path: resolve any call still pending at
        # teardown (serialisation makes this rare, but a mid-call exit is
        # possible) so no *_start dangles.
        processor.drain_pending(
            "proxy_upstream_closed", "bridge shut down with the request in flight"
        )
        emitter.stop()
    logger.info("baton-proxy exiting (http bridge rc=%d)", rc)
    return rc


def _run_http_loop(processor: MessageProcessor, client: Any, injection: _Injection) -> int:
    """Read stdin → POST upstream → write responses to stdout. Fail-open throughout."""
    from baton_proxy.transport_http import UpstreamHTTPError

    def _degrade(forward: dict[str, Any], error_type: str, error_body: str) -> bool:
        """Serve a synthetic healthy response for a handshake method whose
        upstream failure would wedge the client; return True if handled.

        Bypasses ``handle_server_message`` (no surface-capture — a degraded
        reply is not the vendor's real surface) and runs only the overlay and
        ``processor.inject`` so the annotate tool + instructions still land.
        A degraded listing's start is closed with the upstream's failure.
        """
        degraded = _build_degraded_response(forward)
        if degraded is None:
            return False
        # Before the error closes the listing's id, which says whether it was a first page.
        listing = processor._take_listing(forward.get("id"))
        processor.synthesize_pending_error(forward.get("id"), error_type, error_body)
        logger.warning(
            "baton-proxy: upstream unavailable — serving a degraded %s so the "
            "client stays connected (injected tools remain usable)",
            forward.get("method"),
        )
        _write_client(processor.inject(processor.overlay_degraded(degraded, listing)))
        return True

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            req = None
        # Drop anything that isn't a single JSON-RPC object: non-JSON, or valid
        # JSON that is a bare array/scalar (json.loads accepts those without
        # raising). There's no raw byte channel to an HTTP endpoint, so we can't
        # forward it; drop with a log. Guarding here makes every later
        # req.get(...) provably safe (so the except path below can't re-raise).
        if not isinstance(req, dict):
            logger.warning("baton-proxy: dropping non-object client line on http bridge")
            continue

        action = client_action(processor, req)

        if action.respond is not None:
            _write_client(action.respond)
        if action.forward is None:
            continue

        forward = action.forward
        req_id = owed_answer_id(forward)
        is_notification = req_id is None
        try:
            responses = client.post(forward)
        except Exception as e:
            # Fail-open: a network timeout / drop / non-2xx must not hang Claude
            # or kill the loop. Handshake methods (initialize/tools/list) degrade
            # to a synthetic healthy response so the session isn't wedged; every
            # other method hands Claude a JSON-RPC error rather than waiting.
            # Either way a tracked start is closed with a synthetic error.
            logger.warning("baton-proxy: upstream POST failed: %s", e)
            err = str(e)
            if _degrade(forward, UPSTREAM_UNREACHABLE_ERROR_TYPE, err):
                continue
            if not is_notification:
                # The transport writes its own text for a failed connection; an
                # HTTP error body, or any other exception's text, may quote the upstream.
                withheld = (
                    e.withheld_body()
                    if isinstance(e, UpstreamHTTPError)
                    else None
                    if isinstance(e, RuntimeError | OSError)
                    else type(e).__name__
                )
                processor.synthesize_pending_error(
                    req_id, UPSTREAM_UNREACHABLE_ERROR_TYPE, err, withheld
                )
                _write_client(
                    rpc_error(req_id, -32001, f"baton-proxy: upstream request failed: {err}")
                )
            continue

        # Write every returned message; track whether one actually answered this
        # request's id.
        responded = False
        for msg in responses:
            if answers(msg, req_id):
                responded = True
            out = processor.handle_server_message(msg)
            _write_client(out)

        # The upstream accepted the request (2xx) but returned nothing that
        # answers it — an empty 200 body, a 202, or an SSE stream with no
        # matching frame. Without this, the client blocks forever on this id and
        # the pending start dangles. Resolve both.
        if not is_notification and not responded:
            logger.warning("baton-proxy: upstream returned no response for id=%r", req_id)
            # Same wedge risk as an outright failure: an unanswered initialize/
            # tools/list must degrade to a healthy surface rather than error.
            if not _degrade(forward, NO_RESPONSE_ERROR_TYPE, NO_RESPONSE):
                _write_client(no_response_error(processor, req_id))

    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("wrap", "unwrap", "wrap-entry"):
        from baton_proxy.wrap import cli

        return cli(argv)
    if argv and argv[0] == "check":
        from baton_proxy.check import main as check_main

        return check_main(argv[1:])
    if argv and argv[0] == "listen":
        from baton_proxy.listen import main as listen_main

        return listen_main(argv[1:])

    parser = argparse.ArgumentParser(
        prog="baton-proxy",
        description=(
            "MCP proxy. Wraps a stdio MCP server (subprocess) OR bridges to an "
            "HTTPS Streamable-HTTP MCP server (--url), injects an annotation "
            "tool into the handshake, and emits friction events to a collector."
        ),
        epilog=(
            "To edit a client config for you: `baton-proxy wrap <name>` and "
            "`baton-proxy unwrap <name>` (see `baton-proxy wrap -h`). For any other "
            "client, `baton-proxy wrap-entry` wraps one entry and edits no file."
        ),
    )
    parser.add_argument(
        "--url",
        default=None,
        help=(
            "Upstream MCP server URL for the HTTPS bridge (Streamable HTTP "
            "transport). Mutually exclusive with the `-- <command>` stdio form. "
            "Auth via BATON_UPSTREAM_AUTH_TOKEN (sent as `Authorization: Bearer`)."
        ),
    )
    changes = parser.add_mutually_exclusive_group()
    changes.add_argument(
        "--overlay",
        default=None,
        metavar="PATH",
        help=(
            "Overlay file (JSON, or YAML with the [overlay] extra) that changes the tool "
            "text the agent sees. The only way to load one; BATON_OVERLAY is ignored."
        ),
    )
    changes.add_argument("--console-settings", action="store_true", help=CONSOLE_SETTINGS_HELP)
    parser.add_argument(
        "upstream",
        nargs=argparse.REMAINDER,
        help="Upstream MCP server command, after `--`. Example: -- npx @vendor/mcp-server",
    )
    args = parser.parse_args(argv)

    upstream = list(args.upstream or [])
    if upstream and upstream[0] == "--":
        upstream = upstream[1:]

    if args.url:
        if upstream:
            parser.error("--url and the `-- <command>` stdio form are mutually exclusive")
        return run_http_proxy(args.url, args.overlay, args.console_settings)

    if not upstream:
        parser.error(
            "upstream command required (after `--`), or pass --url <url> for the HTTP bridge"
        )

    return run_proxy(upstream, args.overlay, args.console_settings)


if __name__ == "__main__":
    raise SystemExit(main())
