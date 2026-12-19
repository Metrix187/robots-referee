"""A very small client for any OpenAI-compatible chat endpoint.

Ollama, llama.cpp's server, LM Studio, vLLM and the hosted open-weight providers
all speak this, so the agent stays on open harnesses and open-weight models.
Only the standard library is used; Sentry's stdlib integration adds an
http.client span under each model call without any extra code.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlparse


class LLMError(Exception):
    pass


@dataclass
class ChatResult:
    content: str
    tool_calls: list[dict]  # [{"id", "name", "arguments" (dict or None), "raw_arguments" (str)}]
    input_tokens: int
    output_tokens: int
    usage_estimated: bool
    response_model: str
    finish_reason: str
    recovered_from_text: bool = False
    raw_message: dict = field(default_factory=dict)


def provider_name(base_url: str) -> str:
    host = (urlparse(base_url).hostname or "").lower()
    port = urlparse(base_url).port
    if port == 11434 or "ollama" in host:
        return "ollama"
    if "openrouter" in host:
        return "openrouter"
    if "groq" in host:
        return "groq"
    if "together" in host:
        return "together"
    if "fireworks" in host:
        return "fireworks"
    if port == 1234:
        return "lmstudio"
    if host in ("localhost", "127.0.0.1"):
        return "local"
    return host or "unknown"


_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
_TAG = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def _parse_arguments(raw: object) -> tuple[dict | None, str]:
    if isinstance(raw, dict):
        return raw, json.dumps(raw)
    text = "" if raw is None else str(raw)
    if not text.strip():
        return {}, text
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None, text
    return (parsed if isinstance(parsed, dict) else None), text


def _recover_tool_calls(content: str, tool_names: set[str]) -> list[dict]:
    """Some small models write the tool call as text instead of using the tool-call field."""
    candidates = _TAG.findall(content) + _FENCE.findall(content)
    stripped = content.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    calls = []
    for i, blob in enumerate(candidates):
        try:
            obj = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        name = obj.get("name") or (obj.get("function") or {}).get("name")
        args = obj.get("arguments", obj.get("parameters", (obj.get("function") or {}).get("arguments")))
        if name in tool_names:
            parsed, raw = _parse_arguments(args)
            calls.append({"id": f"recovered_{i}", "name": name, "arguments": parsed, "raw_arguments": raw})
    return calls


class ChatClient:
    def __init__(self, base_url: str, model: str, api_key: str = "", timeout: float = 600.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.provider = provider_name(self.base_url)

    def chat(self, messages: list[dict], tools: list[dict]) -> ChatResult:
        body = {"model": self.model, "messages": messages, "tools": tools, "temperature": 0, "stream": False}
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "robots-referee/0.1"},
            method="POST",
        )
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise LLMError(f"model endpoint answered HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"could not reach the model endpoint at {self.base_url}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError("model endpoint did not answer with JSON") from exc

        try:
            choice = payload["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected answer shape: {str(payload)[:300]}") from exc

        content = _THINK.sub("", message.get("content") or "").strip()
        calls = []
        for i, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function") or {}
            parsed, raw = _parse_arguments(fn.get("arguments"))
            calls.append({"id": tc.get("id") or f"call_{i}", "name": fn.get("name") or "", "arguments": parsed, "raw_arguments": raw})
        recovered = False
        if not calls and content:
            names = {t["function"]["name"] for t in tools}
            calls = _recover_tool_calls(content, names)
            recovered = bool(calls)

        usage = payload.get("usage") or {}
        estimated = "prompt_tokens" not in usage or "completion_tokens" not in usage
        if estimated:
            # No usage in the answer: fall back to a rough 4-characters-per-token estimate and say so.
            in_tok = sum(len(json.dumps(m)) for m in messages) // 4
            out_tok = max(1, len(json.dumps(message)) // 4)
        else:
            in_tok, out_tok = int(usage["prompt_tokens"]), int(usage["completion_tokens"])

        return ChatResult(
            content=content,
            tool_calls=calls,
            input_tokens=in_tok,
            output_tokens=out_tok,
            usage_estimated=estimated,
            response_model=str(payload.get("model") or self.model),
            finish_reason=str(choice.get("finish_reason") or ""),
            recovered_from_text=recovered,
            raw_message=message,
        )
