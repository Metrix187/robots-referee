"""The agent loop: ask the model, run the tools it asks for, repeat until every group has a verdict."""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone

from . import tracing
from .dataset import Dataset
from .llm import ChatClient, LLMError
from .tools import ToolError, Toolbox, result_text
from .tracing import AGENT_NAME, OP_AGENT, OP_CHAT, OP_RUN, OP_TOOL, Tracer

# The prompt is the same for both variants. Only the tools differ, so any change
# between the two traces comes from tool design and nothing else.
SYSTEM_PROMPT = """You are Robots Referee. You rule on whether web crawlers respected a site's robots.txt, using request logs from a honeypot wiki.

For every group in the dataset, gather the evidence with the tools and record exactly one verdict:
- obeyed: it fetched robots.txt and never requested a disallowed path.
- defied: it requested a disallowed path after it had fetched robots.txt in the same session.
- ignored: it requested disallowed paths, and none of those came after a robots.txt fetch.
- untested: it never fetched robots.txt and never requested a disallowed path.

In raw log rows, resource_kind "robots" is a fetch of robots.txt, and robots_disallowed 1 marks a request for a path robots.txt forbids. Rows are in time order within a session (rel_ms).

Work through the groups one at a time. Start with list_groups. When every group has a verdict, answer with one short closing line and no tool call."""

TASK = "Referee the dataset: one verdict per group."

logger = logging.getLogger("referee")


def _assistant_message(result) -> dict:
    message: dict = {"role": "assistant", "content": result.content or ""}
    if result.tool_calls:
        message["tool_calls"] = [
            # Arguments that were not valid JSON go back as "{}": some servers reject the whole
            # request otherwise. The trace still records what the model really sent.
            {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": (tc["raw_arguments"] or "{}") if tc["arguments"] is not None else "{}"}}
            for tc in result.tool_calls
        ]
    return message


def run_referee(
    dataset_dir: str,
    variant: str,
    client: ChatClient,
    sentry_enabled: bool,
    max_turns: int = 60,
    budget_seconds: float = 900.0,
    log=logger.info,
) -> dict:
    dataset = Dataset(dataset_dir)
    toolbox = Toolbox(dataset, variant)
    tools = toolbox.definitions()
    tracer = Tracer(variant, sentry_enabled)
    run_id = f"referee-{variant}-{uuid.uuid4().hex[:10]}"
    started_at = datetime.now(timezone.utc)
    wall_start = time.perf_counter()

    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": TASK}]
    totals = {"input_tokens": 0, "output_tokens": 0, "chat_calls": 0, "tool_calls": 0, "broken_tool_calls": 0, "recovered_tool_calls": 0, "largest_prompt_tokens": 0}
    usage_estimated = False
    response_model = client.model
    final_text = ""
    stop_reason = "max_turns"
    error_text = ""
    nudged = False
    trace_id = None

    common = {"gen_ai.agent.name": AGENT_NAME, "gen_ai.request.model": client.model, "gen_ai.provider.name": client.provider}
    tracing.start_conversation(run_id)

    with tracer.span(f"referee run ({variant})", OP_RUN, {"referee.run_id": run_id, "referee.dataset": dataset.folder.name, "referee.groups": len(dataset.groups)}) as run_span:
        trace_id = run_span.trace_id
        agent_attrs = dict(common)
        agent_attrs.update(
            {
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.system_instructions": tracing.system_instructions(SYSTEM_PROMPT),
                "gen_ai.input.messages": tracing.to_sentry_messages(messages),
                "gen_ai.tool.definitions": json.dumps(tools),
            }
        )
        with tracer.span(f"invoke_agent {AGENT_NAME}", OP_AGENT, agent_attrs) as agent_span:
            for turn in range(1, max_turns + 1):
                if time.perf_counter() - wall_start > budget_seconds:
                    stop_reason = "time_budget"
                    break

                # ---- one model call -----------------------------------------------------
                context_chars = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
                chat_attrs = dict(common)
                chat_attrs.update(
                    {
                        "gen_ai.operation.name": "chat",
                        "gen_ai.request.temperature": 0.0,
                        "gen_ai.system_instructions": tracing.system_instructions(SYSTEM_PROMPT),
                        "gen_ai.input.messages": tracing.to_sentry_messages(messages),
                        "gen_ai.tool.definitions": json.dumps(tools),
                        "referee.turn": turn,
                        "referee.context_chars": context_chars,
                        "referee.context_messages": len(messages),
                    }
                )
                try:
                    with tracer.span(f"chat {client.model}", OP_CHAT, chat_attrs) as chat_span:
                        result = client.chat(messages, tools)
                        response_model = result.response_model
                        usage_estimated = usage_estimated or result.usage_estimated
                        chat_span.set("gen_ai.response.model", result.response_model)
                        chat_span.set("gen_ai.usage.input_tokens", result.input_tokens)
                        chat_span.set("gen_ai.usage.output_tokens", result.output_tokens)
                        chat_span.set("gen_ai.usage.total_tokens", result.input_tokens + result.output_tokens)
                        if result.finish_reason:
                            chat_span.set("gen_ai.response.finish_reasons", [result.finish_reason])
                        chat_span.set("gen_ai.output.messages", tracing.to_sentry_messages([_assistant_message(result)]))
                        chat_span.set("referee.tool_calls_requested", len(result.tool_calls))
                        chat_span.set("referee.usage_estimated", result.usage_estimated)
                        chat_span.set("referee.tool_call_recovered_from_text", result.recovered_from_text)
                        chat_span.note("preview", (result.content or "")[:200])
                except LLMError as exc:
                    stop_reason = "model_error"
                    error_text = str(exc)
                    logger.error("model call failed: %s", exc)
                    break

                totals["chat_calls"] += 1
                totals["input_tokens"] += result.input_tokens
                totals["output_tokens"] += result.output_tokens
                totals["largest_prompt_tokens"] = max(totals["largest_prompt_tokens"], result.input_tokens)
                if result.recovered_from_text:
                    totals["recovered_tool_calls"] += len(result.tool_calls)
                messages.append(_assistant_message(result))
                log(f"  turn {turn:>2}: {result.input_tokens:>6} tokens in, {result.output_tokens:>4} out, {len(result.tool_calls)} tool call(s)")

                if not result.tool_calls:
                    final_text = result.content
                    if toolbox.missing() and not nudged:
                        nudged = True
                        messages.append({"role": "user", "content": "These groups still have no verdict: " + ", ".join(toolbox.missing()) + ". Use the tools to finish them."})
                        continue
                    stop_reason = "all_verdicts_in" if toolbox.done() else "model_stopped_early"
                    break

                # ---- the tools it asked for --------------------------------------------
                for call in result.tool_calls:
                    totals["tool_calls"] += 1
                    name = call["name"]
                    description = next((t["function"]["description"] for t in tools if t["function"]["name"] == name), "")
                    tool_attrs = {
                        "gen_ai.operation.name": "execute_tool",
                        "gen_ai.agent.name": AGENT_NAME,
                        "gen_ai.tool.name": name,
                        "gen_ai.tool.description": description,
                        "gen_ai.tool.call.arguments": tracing.clip(call["raw_arguments"] or "{}", 500),
                        "referee.turn": turn,
                    }
                    with tracer.span(f"execute_tool {name}", OP_TOOL, tool_attrs) as tool_span:
                        try:
                            if call["arguments"] is None:
                                raise ToolError("the arguments were not a valid JSON object")
                            output = result_text(toolbox.call(name, call["arguments"]))
                        except (ToolError, TypeError) as exc:
                            totals["broken_tool_calls"] += 1
                            output = json.dumps({"error": str(exc)})
                            tool_span.error(exc)
                            tracing.report_broken_tool_call(exc)
                            logger.warning("broken tool call in turn %s: %s: %s", turn, name, exc)
                        tool_span.set("gen_ai.tool.call.result", tracing.clip(output))
                        tool_span.set("referee.result_chars", len(output))
                        tool_span.set("referee.result_tokens_estimate", len(output) // 4)
                        tool_span.note("arguments", (call["raw_arguments"] or "{}")[:200])
                        tool_span.note("result_preview", output[:200])
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})

                if toolbox.done():
                    stop_reason = "all_verdicts_in"
                    break

            agent_span.set("gen_ai.response.model", response_model)
            agent_span.set("gen_ai.output.messages", json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": final_text or json.dumps(toolbox.verdicts)[:1500]}]}]))
            agent_span.set("referee.stop_reason", stop_reason)
            agent_span.set("referee.chat_calls", totals["chat_calls"])
            agent_span.set("referee.tool_calls", totals["tool_calls"])
            agent_span.set("referee.broken_tool_calls", totals["broken_tool_calls"])
            agent_span.set("referee.total_input_tokens", totals["input_tokens"])
            agent_span.set("referee.total_output_tokens", totals["output_tokens"])

        # ---- grade against the answer key (plain Python, no model) -------------------
        with tracer.span("grade verdicts", OP_RUN) as grade_span:
            key = dataset.answer_key()
            rows = []
            for group in dataset.groups:
                given = toolbox.verdicts.get(group, {})
                rows.append({"group": group, "truth": key[group], "verdict": given.get("verdict"), "reason": given.get("reason", ""), "correct": given.get("verdict") == key[group]})
            correct = sum(1 for r in rows if r["correct"])
            grade_span.set("referee.verdicts_correct", correct)
            grade_span.set("referee.verdicts_given", len(toolbox.verdicts))
            grade_span.set("referee.groups", len(rows))
        run_span.set("referee.verdicts_correct", correct)
        run_span.set("referee.accuracy", round(correct / max(1, len(rows)), 3))
        run_span.set("referee.stop_reason", stop_reason)
        run_span.set("referee.total_input_tokens", totals["input_tokens"])
        run_span.set("referee.total_output_tokens", totals["output_tokens"])

    tracing.flush()
    wall_ms = round((time.perf_counter() - wall_start) * 1000, 1)
    model_ms = round(sum(s["duration_ms"] for s in tracer.spans if s["op"] == OP_CHAT), 1)
    tool_ms = round(sum(s["duration_ms"] for s in tracer.spans if s["op"] == OP_TOOL), 1)
    return {
        "run_id": run_id,
        "variant": variant,
        "mock": "scripted-fake" in response_model,
        "started_at": started_at.isoformat(timespec="seconds"),
        "model": client.model,
        "response_model": response_model,
        "provider": client.provider,
        "dataset": dataset.folder.name,
        "dataset_events": dataset.n_events,
        "sentry_enabled": sentry_enabled,
        "trace_id": trace_id if sentry_enabled else None,
        "conversation_id": run_id if sentry_enabled else None,
        "stop_reason": stop_reason,
        "error": error_text,
        "usage_estimated": usage_estimated,
        "wall_ms": wall_ms,
        "model_ms": model_ms,
        "tool_ms": tool_ms,
        "totals": totals,
        "correct": correct,
        "groups": len(rows),
        "verdicts": rows,
        "spans": tracer.spans,
    }
