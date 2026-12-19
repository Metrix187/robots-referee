"""Sentry Agent Tracing, set up by hand.

Every span the agent makes goes through `Tracer.span`, which does two things:

1. opens a Sentry span with the gen_ai attributes Sentry's agent views read
   (`sentry.op`, `gen_ai.operation.name`, model, tokens, messages, tool calls);
2. keeps a small local copy of the same span, so the run report and the demo
   page are built from the very numbers that were sent to Sentry.

The agent works without a DSN too. Then nothing is sent and only the local
copy exists.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

AGENT_NAME = "Robots Referee"
RELEASE = "robots-referee@0.1.0"

OP_RUN = "function"
OP_AGENT = "gen_ai.invoke_agent"
OP_CHAT = "gen_ai.chat"
OP_TOOL = "gen_ai.execute_tool"

MAX_ATTR_CHARS = 2000  # per message part; the true size is always sent in referee.context_chars


def init_sentry(dsn: str | None, environment: str = "local", transport=None) -> bool:
    """Turn tracing on. Returns False when there is no DSN to send to."""
    if not dsn:
        return False
    options = dict(
        dsn=dsn,
        release=RELEASE,
        environment=environment,
        traces_sample_rate=1.0,  # every run is traced; a referee run is a handful of spans
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},  # record prompts and answers
        integrations=[LoggingIntegration()],  # the per-turn log lines show up next to the trace
        _experiments={"agent_setup_complete": True},
    )
    if transport is not None:
        options["transport"] = transport
    sentry_sdk.init(**options)
    return True


def clip(text: object, limit: int = MAX_ATTR_CHARS) -> str:
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return text[:limit] + f"… [{len(text) - limit} more characters not sent]"


def system_instructions(text: str) -> str:
    return json.dumps([{"type": "text", "content": text}])


def to_sentry_messages(messages: list[dict]) -> str:
    """OpenAI-style chat history -> the role/parts shape Sentry's AI views expect."""
    out = []
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue  # sent separately as gen_ai.system_instructions
        parts = []
        if role == "tool":
            parts.append({"type": "tool_call_response", "id": m.get("tool_call_id"), "result": clip(m.get("content") or "")})
        else:
            if m.get("content"):
                parts.append({"type": "text", "content": clip(m["content"])})
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                parts.append({"type": "tool_call", "id": tc.get("id"), "name": fn.get("name"), "arguments": clip(fn.get("arguments") or "", 500)})
        out.append({"role": role, "parts": parts})
    return json.dumps(out, ensure_ascii=False)


class SpanHandle:
    def __init__(self, sentry_span, record: dict):
        self._span = sentry_span
        self.record = record

    def set(self, key: str, value) -> None:
        """Set an attribute on the Sentry span; keep small values in the local copy too."""
        self._span.set_attribute(key, value)
        if isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= 400):
            self.record["attrs"][key] = value

    def note(self, key: str, value) -> None:
        """Local copy only (used for previews on the demo page)."""
        self.record["attrs"][key] = value

    def error(self, exc: BaseException) -> None:
        self._span.status = "error"
        self._span.set_attribute("error.type", type(exc).__name__)
        self._span.set_attribute("sentry.status.message", str(exc)[:300])
        self.record["status"] = "error"
        self.record["attrs"]["error.type"] = type(exc).__name__
        self.record["attrs"]["error.message"] = str(exc)[:300]

    @property
    def trace_id(self) -> str | None:
        try:
            return self._span.trace_id
        except Exception:
            return None


class Tracer:
    def __init__(self, variant: str, enabled: bool):
        self.variant = variant
        self.enabled = enabled
        self.spans: list[dict] = []
        self._t0 = time.perf_counter()

    @contextmanager
    def span(self, name: str, op: str, attributes: dict | None = None):
        attrs = {"sentry.op": op, "referee.variant": self.variant}
        attrs.update(attributes or {})
        record = {
            "name": name,
            "op": op,
            "start_ms": round((time.perf_counter() - self._t0) * 1000, 1),
            "status": "ok",
            "attrs": {k: v for k, v in attrs.items() if isinstance(v, (bool, int, float)) or (isinstance(v, str) and len(v) <= 400)},
        }
        started = time.perf_counter()
        with sentry_sdk.start_span(name=name, attributes=attrs) as sentry_span:
            handle = SpanHandle(sentry_span, record)
            try:
                yield handle
            except BaseException as exc:
                handle.error(exc)
                raise
            finally:
                record["duration_ms"] = round((time.perf_counter() - started) * 1000, 1)
                self.spans.append(record)


def start_conversation(run_id: str) -> None:
    """Give this run its own trace, and group its model calls into one conversation in Sentry's Conversations view."""
    if sentry_sdk.get_client().is_active():
        sentry_sdk.traces.new_trace()
        sentry_sdk.ai.set_conversation_id(run_id)
        sentry_sdk.set_user({"id": "referee-cli"})


def report_broken_tool_call(exc: BaseException) -> None:
    """Also file the broken call as a Sentry issue, linked to the trace it happened in."""
    if sentry_sdk.get_client().is_active():
        sentry_sdk.capture_exception(exc)


def flush() -> None:
    if sentry_sdk.get_client().is_active():
        sentry_sdk.flush(timeout=15)
