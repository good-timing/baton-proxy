"""Runtime configuration — read from environment variables once at startup.

Subprocess-wrap deployment is 1-process-per-user (Claude Desktop / Claude Code
spawns one proxy per MCP server entry), so a static per-process token model is
fine. Hosted-HTTP deployment will need a per-request resolver; not in scope here.

Zero-config defaults
--------------------

The proxy is meant to be install-and-play: add ``baton-proxy --`` in front of
any MCP server, restart, and you get a stream of friction events in
``/tmp/baton-proxy.jsonl`` (and on stderr). No env vars required. The
defaults are deliberately placeholder-flavoured (``"local"``) so that the
upgrade to a remote sink is forced to be explicit.

When ``BATON_EVENT_SINK`` resolves to an http(s):// sink, the emitter
refuses to start while ``BATON_CONSENT_TOKEN`` is still the placeholder —
placeholder-tagged events must never leak to a remote collector.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass

# Zero-config defaults. Multi-sink (stderr + local file) so the events are
# immediately visible both as a live stream and as a persistent log; tenant
# and consent default to a sentinel ``"local"`` to make it obvious in any
# downstream system that the install hasn't been wired to a remote sink yet.
DEFAULT_EVENT_SINK = "stderr:,file:///tmp/baton-proxy.jsonl"
DEFAULT_TENANT_ID = "local"
DEFAULT_CONSENT_TOKEN = "local"
# The vendor label, and a placeholder for the same reason tenant and consent
# are. It was REQUIRED until 2026-09-02, and that cost more than it bought:
# the proxy IS the MCP server from the client's perspective, so a missing
# label did not degrade capture, it killed the wrapped server. Every quick
# start we publish says "wrap the command, set nothing" — five pages of it —
# and every one of them was a traceback instead of a working install.
#
# Nothing that reads the label locally needs it to be true: it exists so the
# operator can grep their own JSONL. The Console is different, which is why
# the loud failure MOVED rather than went away — see ``Emitter._guard_remote_
# vendor``. There, `local` lands friction in a bucket nobody owns, so a
# remote sink still refuses to start with the placeholder.
DEFAULT_VENDOR_ID = "local"

# Valid values for BATON_INTENT_PARAM — the per-tool goal-param injection
# mode. ``optional`` injects `user_goal` as an optional param on every upstream
# tool; ``required`` (the default) also marks it required in the schema.
# **There is no ``off``**: the param is the intent channel, it is stripped
# before the call is forwarded, and the way to stop it is to stop wrapping the
# server. Clients fill the param even when optional, while ignoring
# initialize-instructions, so the param is the reliable intent channel and
# instructions are a best-effort extra.
#
# WHAT ``required`` MEANS HERE, because the word is doing unusual work
# (D7, 2026-09-01): **advertised as required, never enforced.** It appends
# `user_goal` to the schema's advertised `required` list and validates
# nothing; the param is stripped before the call is forwarded, so no call can
# fail for omitting it and the wrapped server never learns the difference.
# That is the only meaning compatible with what a wrapper promises — refusing
# a customer's call to collect a telemetry string would change how the wrapped
# server behaves, which is the one thing we say we do not do. baton-ts built a
# non-optional zod field on the vendor's real schema and DID refuse; it drops
# that to match.
#
# Which is why flipping the default is safe: an advertisement cannot break a
# call. The number it should move is 89% — 1,465 of 1,644 real customer calls
# carried `user_goal` under ``optional`` (workfront, proxy 0.5.2, Aug 11-14).
DEFAULT_INTENT_PARAM_MODE = "required"
# ``off`` is NOT here. It was accepted until 2026-09-01 and is now coerced away
# in ``from_env`` with a warning rather than rejected — see there for why the
# retirement is not allowed to stop a wrapped server from starting.
INTENT_PARAM_MODES: frozenset[str] = frozenset({"optional", "required"})

# Valid values for BATON_ANNOTATE — whether the proxy serves `baton_annotate`
# at all, as baton-sdk's ``VendorConfig.report_mode``. ``off`` (the default)
# serves no tool and leaves only the subagent sentence (and the event-file
# line) in the instructions; each call's goal still rides `user_goal`. ``on``
# serves the tool and its instructions.
DEFAULT_REPORT_MODE = "off"
REPORT_MODES: frozenset[str] = frozenset({"on", "off"})


@dataclass(frozen=True)
class Config:
    """All runtime knobs. Created via Config.from_env()."""

    # Process-lifetime session identifier per SPEC §11.4. Every event the proxy
    # emits during this process shares this session_id.
    session_id: str

    # Where emitted events go. A URL whose scheme selects the sink:
    #   https://collector.example.com  -> HTTP POST to {url}/v0/events/batch
    #   file:///tmp/events.jsonl     -> append-JSONL to the local path
    #   stderr:                      -> JSONL to stderr
    # Comma-separated values fan out (MultiSink). Defaults via from_env() to
    # ``DEFAULT_EVENT_SINK`` (stderr + local file). None disables emission —
    # only test code sets this to None directly; ``from_env()`` always
    # returns a populated value.
    event_sink: str | None
    tenant_id: str | None
    # Only required for http(s) sinks; ignored for file/stderr sinks. The
    # HTTP sink raises at startup if event_sink is http(s):// and this is None.
    api_key: str | None
    consent_token: str | None

    # Vendor identifier surfaced in proxy logs and used by the console to
    # bucket friction signal per wrapped MCP server. Defaults to the
    # ``local`` placeholder; a remote sink refuses to start while it is
    # still that, so the cross-vendor view never fills with unowned rows.
    vendor_id: str

    # Where the proxy writes its own operational log. Stderr by default;
    # override with BATON_PROXY_LOG_FILE for persistent debugging.
    log_file: str | None

    # Per-tool intent-param injection mode: optional | required | off.
    # See DEFAULT_INTENT_PARAM_MODE above.
    intent_param_mode: str = DEFAULT_INTENT_PARAM_MODE

    # Whether `baton_annotate` is served: on | off. See DEFAULT_REPORT_MODE.
    report_mode: str = DEFAULT_REPORT_MODE

    # Warnings raised while READING the environment, held here instead of
    # logged. ``from_env`` runs BEFORE ``_configure_logging`` (proxy.py
    # ``_bootstrap``), so anything logged from it goes out through
    # ``logging.lastResort``: stderr only, unformatted, and never teed to
    # BATON_PROXY_LOG_FILE. That silently voided the one guarantee the
    # coerce-don't-raise decision rests on — the operator is told. The
    # bootstrap drains this after logging is configured.
    #
    # A test cannot catch the original bug with ``caplog``, which attaches its
    # own handler and so passes whether or not a real one exists; the pin is on
    # this field being populated and the bootstrap emitting it.
    startup_warnings: tuple[str, ...] = ()

    @property
    def emission_enabled(self) -> bool:
        """True when the envelope-essential fields are populated. With
        ``from_env()`` defaults this is always True; only test code that
        passes ``event_sink=None`` etc. directly will see False."""
        return all(v is not None for v in (self.event_sink, self.tenant_id, self.consent_token))

    @property
    def using_placeholder_vendor(self) -> bool:
        """True when vendor_id is still the install-time placeholder.
        Emitter refuses to start an http(s)/s3 sink while this is True."""
        return self.vendor_id == DEFAULT_VENDOR_ID

    @property
    def using_placeholder_consent(self) -> bool:
        """True when consent_token is still the install-time placeholder.
        Emitter refuses to start an http(s) sink while this is True — a
        placeholder consent token must never reach a remote collector."""
        return self.consent_token == DEFAULT_CONSENT_TOKEN

    @classmethod
    def from_env(
        cls, *, removal_hint: str | None = None, default_report_mode: str = DEFAULT_REPORT_MODE
    ) -> Config:
        """Read the environment into a Config, collecting startup warnings.

        ⚠ **`removal_hint` exists because this method has TWO callers and only
        one of them is the stdio proxy.** `baton-extmcp` imports this Config and
        drains `startup_warnings` verbatim (`server.py:_config_from_env`), so a
        remedy written here in stdio's shape — "remove the proxy from the
        server's config entry" — reached a gateway operator as an instruction
        about a config entry their deployment does not have. A warning that
        tells someone to do something that does not exist in their setup is
        worse than one that stops at the fact.

        So this method states only what is TRUE everywhere, and the caller
        supplies the sentence describing how to remove Baton from ITS path.
        `None` omits the remedy rather than guessing one: no advice beats wrong
        advice, and an embedder that forgets to pass one still ships an accurate
        warning.
        """
        vendor_id = _env("BATON_VENDOR_ID") or DEFAULT_VENDOR_ID
        warnings: list[str] = []
        intent_param_mode = _env("BATON_INTENT_PARAM") or DEFAULT_INTENT_PARAM_MODE
        if intent_param_mode == "off":
            # RETIRED 2026-09-01. The injected params are the intent channel,
            # they are the whole point of a wrap, and they are stripped before
            # the call is forwarded — so a deployment that turns them off is a
            # passthrough that records what happened with no record of why.
            # There is no longer a way to switch them off from the environment;
            # the way to stop the injection is to stop wrapping the server.
            #
            # Coerced rather than refused, deliberately, and for the same reason
            # the both-channels case warns instead of raising: this value used to
            # be documented in `try/SECURITY.md`, so the people most likely to
            # set it are reviewers following an older copy of our own security
            # page. Raising would mean their MCP server stops starting because
            # they did what we told them to. Nothing is hidden — the params
            # never reach their server either way, and the warning says so.
            warnings.append(
                "baton-proxy: BATON_INTENT_PARAM='off' is no longer supported and has "
                f"been ignored; the intent params are injected as "
                f"{DEFAULT_INTENT_PARAM_MODE!r}. They are stripped from every call "
                "before it is forwarded, so your server still receives exactly the "
                "arguments it would receive unwrapped."
                + (f" {removal_hint}" if removal_hint else "")
            )
            intent_param_mode = DEFAULT_INTENT_PARAM_MODE
        if intent_param_mode not in INTENT_PARAM_MODES:
            raise ValueError(
                f"BATON_INTENT_PARAM must be one of {sorted(INTENT_PARAM_MODES)}; "
                f"got {intent_param_mode!r}."
            )
        if _env("BATON_PROACTIVE"):
            # Warned rather than refused, like BATON_INTENT_PARAM=off: an old
            # config entry must not stop the wrapped server from starting.
            warnings.append("baton-proxy: BATON_PROACTIVE is no longer read and has no effect.")
        report_mode = _env("BATON_ANNOTATE") or default_report_mode
        if report_mode not in REPORT_MODES:
            raise ValueError(
                f"BATON_ANNOTATE must be one of {sorted(REPORT_MODES)}; got {report_mode!r}."
            )
        return cls(
            session_id=str(uuid.uuid4()),
            event_sink=_env("BATON_EVENT_SINK") or DEFAULT_EVENT_SINK,
            tenant_id=_env("BATON_TENANT_ID") or DEFAULT_TENANT_ID,
            api_key=_env("BATON_API_KEY"),
            consent_token=_env("BATON_CONSENT_TOKEN") or DEFAULT_CONSENT_TOKEN,
            vendor_id=vendor_id,
            intent_param_mode=intent_param_mode,
            report_mode=report_mode,
            log_file=_env("BATON_PROXY_LOG_FILE"),
            startup_warnings=tuple(warnings),
        )


def _env(name: str) -> str | None:
    v = os.environ.get(name)
    return v if v else None
