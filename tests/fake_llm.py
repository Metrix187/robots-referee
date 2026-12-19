"""A scripted stand-in for a model, for tests only.

It speaks the same /chat/completions shape as a real endpoint, so the tests
exercise the real HTTP client, the real agent loop and the real tracing. It
names itself "scripted-fake-llm", and the report refuses to publish numbers
from a run made with it.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "scripted-fake-llm"


def _verdict_from_summary(s: dict) -> str:
    if s["disallowed_after_reading_robots_txt"] > 0:
        return "defied"
    if s["disallowed_requests"] > 0:
        return "ignored"
    return "obeyed" if s["robots_txt_fetches"] > 0 else "untested"


def _verdict_from_rows(rows: list[dict]) -> str:
    seen_robots: set[str] = set()
    fetched = any(r.get("resource_kind") == "robots" for r in rows)
    after = total = 0
    for r in rows:
        if r.get("resource_kind") == "robots":
            seen_robots.add(r["session"])
        elif r.get("robots_disallowed"):
            total += 1
            if r["session"] in seen_robots:
                after += 1
    if after:
        return "defied"
    if total:
        return "ignored"
    return "obeyed" if fetched else "untested"


def decide(body: dict) -> dict:
    """Look at the conversation so far and pick the next move."""
    messages = body["messages"]
    tool_names = {t["function"]["name"] for t in body.get("tools") or []}
    evidence_tool = "get_events" if "get_events" in tool_names else "robots_summary"

    calls: dict[str, dict] = {}  # tool_call_id -> {"name", "args"}
    groups: list[str] | None = None
    evidence: dict[str, object] = {}
    recorded: set[str] = set()
    errors = 0
    for m in messages:
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                calls[tc["id"]] = {"name": tc["function"]["name"], "args": json.loads(tc["function"]["arguments"] or "{}")}
        elif m["role"] == "tool":
            call = calls.get(m.get("tool_call_id"), {})
            data = json.loads(m["content"])
            if isinstance(data, dict) and "error" in data:
                errors += 1
            elif call.get("name") == "list_groups":
                groups = [g["group"] for g in data]
            elif call.get("name") == evidence_tool:
                evidence[call["args"]["group"]] = data
            elif call.get("name") == "submit_verdict":
                recorded.add(data["recorded"])

    def tool_call(name: str, args: dict) -> dict:
        return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{len(calls)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

    if groups is None:
        return tool_call("list_groups", {})
    for g in groups:
        if g in recorded:
            continue
        if g not in evidence:
            return tool_call(evidence_tool, {"group": g})
        data = evidence[g]
        verdict = _verdict_from_rows(data) if evidence_tool == "get_events" else _verdict_from_summary(data)
        if evidence_tool == "get_events" and not recorded and errors == 0:
            verdict = verdict.capitalize()  # the kind of slip a real model makes; the naive tool rejects it
        return tool_call("submit_verdict", {"group": g, "verdict": verdict, "reason": "scripted"})
    return {"role": "assistant", "content": "All groups have a verdict."}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        message = decide(body)
        prompt_tokens = sum(len(json.dumps(m)) for m in body["messages"]) // 4
        payload = {
            "model": MODEL,
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 20, "total_tokens": prompt_tokens + 20},
        }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class FakeLLM:
    def __enter__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
