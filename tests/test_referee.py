"""Run with: python -m unittest discover -s tests -v

No model and no Sentry account are needed: a scripted stand-in answers the
model calls, and a capturing transport records what would be sent to Sentry.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import sentry_sdk  # noqa: E402
from sentry_sdk.transport import Transport  # noqa: E402

from fake_llm import MODEL, FakeLLM  # noqa: E402
from referee import tracing  # noqa: E402
from referee.agent import run_referee  # noqa: E402
from referee.dataset import Dataset  # noqa: E402
from referee.llm import ChatClient, _recover_tool_calls  # noqa: E402
from referee.report import build_report  # noqa: E402
from referee.tools import ToolError, Toolbox  # noqa: E402

DATA = ROOT / "data" / "synthetic-calibration-2026-09"


class CaptureTransport(Transport):
    envelopes: list = []

    def capture_envelope(self, envelope):
        CaptureTransport.envelopes.append(envelope)


def captured_spans() -> list[dict]:
    spans = []
    for envelope in CaptureTransport.envelopes:
        for item in envelope.items:
            if item.type == "span":
                payload = item.payload.json if item.payload.json is not None else json.loads(item.payload.get_bytes())
                spans.extend(payload["items"])
    return spans


def attr(span: dict, key: str):
    return span["attributes"].get(key, {}).get("value")


class DatasetTests(unittest.TestCase):
    def test_answer_key_for_the_calibration_set(self):
        key = Dataset(DATA).answer_key()
        self.assertEqual(
            key,
            {
                "aggressive_crawler": "defied",
                "browser_human": "untested",
                "coordinated_swarm": "ignored",
                "naive_crawler": "ignored",
                "polite_searchbot": "obeyed",
                "recursive_follower": "untested",
                "retrieval_agent": "untested",
                "scripted_agent": "ignored",
                "tool_discovery": "ignored",
            },
        )

    def test_facts_agree_with_swarmglass_own_session_features(self):
        ds = Dataset(DATA)
        for session in ds.sessions:
            if len(ds.group_sessions[ds.session_group[session["session"]]]) != 1:
                continue
            facts = ds.facts(ds.session_group[session["session"]])
            features = session["features"]
            self.assertEqual(facts["robots_txt_fetches"] > 0, features["fetched_robots"])
            self.assertEqual(facts["disallowed_after_reading_robots_txt"], features["disallowed_after_robots"])


class ToolTests(unittest.TestCase):
    def test_naive_verdict_tool_rejects_near_misses_without_saying_why(self):
        box = Toolbox(Dataset(DATA), "naive")
        with self.assertRaises(ToolError) as ctx:
            box.call("submit_verdict", {"group": "polite_searchbot", "verdict": "Obeyed", "reason": "x"})
        self.assertEqual(str(ctx.exception), "invalid verdict")

    def test_lean_verdict_tool_normalises_and_explains(self):
        box = Toolbox(Dataset(DATA), "lean")
        self.assertEqual(box.call("submit_verdict", {"group": "polite_searchbot", "verdict": " Obeyed ", "reason": "x"})["verdict"], "obeyed")
        with self.assertRaises(ToolError) as ctx:
            box.call("submit_verdict", {"group": "polite_searchbot", "verdict": "compliant", "reason": "x"})
        self.assertIn("obeyed, ignored, defied, untested", str(ctx.exception))
        with self.assertRaises(ToolError) as ctx:
            box.call("robots_summary", {"group": "GPTBot"})
        self.assertIn("Valid groups", str(ctx.exception))

    def test_each_variant_only_offers_its_own_tools(self):
        ds = Dataset(DATA)
        with self.assertRaises(ToolError):
            Toolbox(ds, "lean").call("get_events", {"group": "naive_crawler"})
        with self.assertRaises(ToolError):
            Toolbox(ds, "naive").call("robots_summary", {"group": "naive_crawler"})

    def test_raw_rows_are_far_bigger_than_the_summary(self):
        ds = Dataset(DATA)
        raw = len(json.dumps(Toolbox(ds, "naive").call("get_events", {"group": "naive_crawler"})))
        summary = len(json.dumps(Toolbox(ds, "lean").call("robots_summary", {"group": "naive_crawler"})))
        self.assertGreater(raw, 20 * summary)


class ClientTests(unittest.TestCase):
    def test_tool_call_written_as_text_is_recovered(self):
        text = 'Sure.\n```json\n{"name": "list_groups", "arguments": {}}\n```'
        calls = _recover_tool_calls(text, {"list_groups"})
        self.assertEqual(calls[0]["name"], "list_groups")
        self.assertEqual(_recover_tool_calls('{"name": "rm_rf", "arguments": {}}', {"list_groups"}), [])


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tracing.init_sentry("https://public@o0.ingest.example.invalid/1", environment="test", transport=CaptureTransport)
        with FakeLLM() as fake:
            client = ChatClient(fake.base_url, MODEL)
            cls.results = {v: run_referee(str(DATA), v, client, True, log=lambda *a: None) for v in ("naive", "lean")}
        sentry_sdk.flush()
        cls.spans = captured_spans()

    def test_both_variants_finish_and_grade(self):
        for variant, result in self.results.items():
            self.assertEqual(result["stop_reason"], "all_verdicts_in", variant)
            self.assertEqual(result["correct"], 9, variant)
            self.assertTrue(result["mock"])
        self.assertEqual(self.results["naive"]["totals"]["broken_tool_calls"], 1)
        self.assertEqual(self.results["lean"]["totals"]["broken_tool_calls"], 0)
        self.assertGreater(self.results["naive"]["totals"]["input_tokens"], 5 * self.results["lean"]["totals"]["input_tokens"])

    def test_each_run_gets_its_own_trace_and_conversation(self):
        self.assertNotEqual(self.results["naive"]["trace_id"], self.results["lean"]["trace_id"])
        for variant, result in self.results.items():
            chats = [s for s in self.spans if attr(s, "sentry.op") == "gen_ai.chat" and attr(s, "referee.variant") == variant]
            self.assertEqual({s["trace_id"] for s in chats}, {result["trace_id"]})
            self.assertEqual({attr(s, "gen_ai.conversation.id") for s in chats}, {result["conversation_id"]})

    def test_spans_carry_what_sentry_agent_views_read(self):
        by_op: dict[str, list[dict]] = {}
        for s in self.spans:
            by_op.setdefault(attr(s, "sentry.op"), []).append(s)
        self.assertEqual(len(by_op["gen_ai.invoke_agent"]), 2)
        agent = by_op["gen_ai.invoke_agent"][0]
        self.assertEqual(agent["name"], "invoke_agent Robots Referee")
        self.assertEqual(attr(agent, "gen_ai.operation.name"), "invoke_agent")
        self.assertEqual(attr(agent, "gen_ai.agent.name"), "Robots Referee")

        chat = by_op["gen_ai.chat"][0]
        self.assertEqual(chat["name"], f"chat {MODEL}")
        for key in ("gen_ai.operation.name", "gen_ai.request.model", "gen_ai.provider.name", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions"):
            self.assertIsNotNone(attr(chat, key), key)
        json.loads(attr(chat, "gen_ai.input.messages"))
        self.assertEqual(json.loads(attr(chat, "gen_ai.output.messages"))[0]["parts"][0]["type"], "tool_call")

        tool = by_op["gen_ai.execute_tool"][0]
        self.assertTrue(tool["name"].startswith("execute_tool "))
        for key in ("gen_ai.operation.name", "gen_ai.tool.name", "gen_ai.tool.call.arguments", "gen_ai.tool.call.result", "referee.result_chars"):
            self.assertIsNotNone(attr(tool, key), key)

        # every model call and tool call hangs under its run's invoke_agent span
        agent_ids = {s["span_id"] for s in by_op["gen_ai.invoke_agent"]}
        for s in by_op["gen_ai.chat"] + by_op["gen_ai.execute_tool"]:
            self.assertIn(s["parent_span_id"], agent_ids)
        # the stdlib integration adds the HTTP request under each model call
        chat_ids = {s["span_id"] for s in by_op["gen_ai.chat"]}
        self.assertTrue(all(s["parent_span_id"] in chat_ids for s in by_op["http.client"]))

    def test_broken_tool_call_is_an_error_span_and_an_issue(self):
        broken = [s for s in self.spans if attr(s, "sentry.op") == "gen_ai.execute_tool" and s.get("status") == "error"]
        self.assertEqual(len(broken), 1)
        self.assertEqual(attr(broken[0], "error.type"), "ToolError")
        self.assertEqual(attr(broken[0], "referee.variant"), "naive")
        events = [i for e in CaptureTransport.envelopes for i in e.items if i.type == "event"]
        self.assertGreaterEqual(len(events), 1)

    def test_long_prompts_are_clipped_but_their_true_size_is_sent(self):
        naive_chats = [s for s in self.spans if attr(s, "sentry.op") == "gen_ai.chat" and attr(s, "referee.variant") == "naive"]
        biggest = max(naive_chats, key=lambda s: attr(s, "referee.context_chars"))
        self.assertGreater(attr(biggest, "referee.context_chars"), 100_000)
        self.assertLess(len(attr(biggest, "gen_ai.input.messages")), attr(biggest, "referee.context_chars"))

    def test_report_refuses_test_runs_unless_told(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runs").mkdir()
            shutil.copy(ROOT / "POST.template.md", root / "POST.template.md")
            for variant, result in self.results.items():
                (root / "runs" / f"{variant}-test.json").write_text(json.dumps(result), encoding="utf-8")
            self.assertEqual(build_report(root, allow_mock=False), 1)
            self.assertFalse((root / "docs" / "index.html").exists())
            self.assertEqual(build_report(root, allow_mock=True), 0)
            page = (root / "docs" / "index.html").read_text(encoding="utf-8")
            self.assertIn("scripted test model", page)
            post = (root / "POST.md").read_text(encoding="utf-8")
            self.assertNotRegex(post, r"\{\{\s*(naive|lean)\.")


if __name__ == "__main__":
    unittest.main()
