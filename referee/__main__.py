"""Command line: python -m referee check | run | report"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import tracing
from .agent import run_referee
from .dataset import Dataset
from .llm import ChatClient, LLMError
from .tools import VARIANTS

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASET = ROOT / "data" / "synthetic-calibration-2026-09"
RUNS = ROOT / "runs"


def load_env(path: Path) -> None:
    """Read KEY=value lines from .env without overriding what is already set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def make_client(args) -> ChatClient:
    base = args.base_url or os.environ.get("LLM_BASE_URL") or "http://localhost:11434/v1"
    model = args.model or os.environ.get("LLM_MODEL") or ""
    if not model:
        sys.exit("No model set. Put LLM_MODEL=<model name> in .env or pass --model.")
    return ChatClient(base, model, os.environ.get("LLM_API_KEY", ""), timeout=args.request_timeout)


def cmd_check(args) -> int:
    dataset = Dataset(args.dataset)
    print(f"dataset   {dataset.folder.name}: {len(dataset.sessions)} sessions, {dataset.n_events} requests, {len(dataset.groups)} groups")
    for group, verdict in dataset.answer_key().items():
        print(f"          answer key  {group:<22} {verdict}")
    dsn = os.environ.get("SENTRY_DSN", "")
    print("sentry    DSN is set, traces will be sent" if dsn else "sentry    no SENTRY_DSN: the run would work but nothing would reach Sentry")
    client = make_client(args)
    print(f"model     {client.model} via {client.provider}")
    try:
        probe = client.chat([{"role": "user", "content": "Call the ping tool."}], [{"type": "function", "function": {"name": "ping", "description": "Answers pong.", "parameters": {"type": "object", "properties": {}}}}])
    except LLMError as exc:
        print(f"          NOT READY: {exc}")
        return 1
    called = any(tc["name"] == "ping" for tc in probe.tool_calls)
    print("          answers, and it can call tools" if called else "          answers, but it did not call the test tool; pick a model with tool calling")
    return 0 if called and dsn else 1


def cmd_run(args) -> int:
    variants = list(VARIANTS) if args.variant == "both" else [args.variant]
    dsn = None if args.no_sentry else os.environ.get("SENTRY_DSN")
    enabled = tracing.init_sentry(dsn, environment=os.environ.get("SENTRY_ENVIRONMENT", "local"))
    if not enabled:
        print("No SENTRY_DSN: running without sending traces.")
    client = make_client(args)
    RUNS.mkdir(exist_ok=True)
    failed = False
    for variant in variants:
        print(f"\n== {variant} run, model {client.model} via {client.provider} ==")
        result = run_referee(args.dataset, variant, client, enabled, max_turns=args.max_turns, budget_seconds=args.budget_seconds)
        out = RUNS / f"{variant}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        out.write_text(json.dumps(result, indent=1), encoding="utf-8")
        t = result["totals"]
        print(f"   stopped: {result['stop_reason']}  |  verdicts right: {result['correct']}/{result['groups']}")
        print(f"   {t['chat_calls']} model calls, {t['tool_calls']} tool calls ({t['broken_tool_calls']} broken), {t['input_tokens']} tokens in, {t['output_tokens']} out, {result['wall_ms'] / 1000:.1f}s")
        if result["trace_id"]:
            print(f"   Sentry trace id: {result['trace_id']}   conversation: {result['conversation_id']}")
        print(f"   saved {out.relative_to(ROOT)}")
        failed = failed or result["stop_reason"] == "model_error"
    return 1 if failed else 0


def cmd_report(args) -> int:
    from .report import build_report

    return build_report(ROOT, allow_mock=args.allow_mock)


def main(argv=None) -> int:
    load_env(ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(prog="referee", description="Robots Referee: an agent that rules on robots.txt compliance, traced with Sentry.")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--dataset", default=str(DEFAULT_DATASET), help="folder with sessions.jsonl and events.jsonl")
        p.add_argument("--model", help="model name (or LLM_MODEL)")
        p.add_argument("--base-url", help="OpenAI-compatible endpoint (or LLM_BASE_URL, default Ollama on localhost)")
        p.add_argument("--request-timeout", type=float, default=600.0)

    p_check = sub.add_parser("check", help="show the answer key and test the model endpoint")
    common(p_check)
    p_check.set_defaults(fn=cmd_check)

    p_run = sub.add_parser("run", help="run the agent")
    common(p_run)
    p_run.add_argument("--variant", choices=[*VARIANTS, "both"], default="both")
    p_run.add_argument("--max-turns", type=int, default=60)
    p_run.add_argument("--budget-seconds", type=float, default=900.0, help="stop a run that takes longer than this")
    p_run.add_argument("--no-sentry", action="store_true", help="do not send anything to Sentry")
    p_run.set_defaults(fn=cmd_run)

    p_report = sub.add_parser("report", help="build runs/summary.md, the demo page and the filled-in post")
    p_report.add_argument("--allow-mock", action="store_true", help="for tests only: accept runs made with the scripted fake model")
    p_report.set_defaults(fn=cmd_report)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
