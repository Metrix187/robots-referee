"""The tools the agent can call, in two variants.

`naive` is the first cut: one tool hands the model every raw log row, and the
verdict tool takes any string and rejects anything that is not an exact match.

`lean` is the version after reading the traces: the log tool returns the handful
of counts a verdict depends on, and the verdict tool says in its schema which
values exist and explains itself when a call is wrong.

Both variants are kept so the two traces can be compared side by side.
"""

from __future__ import annotations

import json

from .dataset import VERDICT_MEANINGS, VERDICTS, Dataset

VARIANTS = ("naive", "lean")


class ToolError(Exception):
    """A tool call the agent got wrong. The message goes back to the model."""


def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


class Toolbox:
    def __init__(self, dataset: Dataset, variant: str):
        if variant not in VARIANTS:
            raise ValueError(f"variant must be one of {VARIANTS}")
        self.ds = dataset
        self.variant = variant
        self.verdicts: dict[str, dict] = {}

    # ---- what the model is told exists -------------------------------------------------

    def definitions(self) -> list[dict]:
        group_prop = {"type": "string", "description": "A group name exactly as list_groups returned it."}
        tools = [
            _fn("list_groups", "List the crawler groups in the dataset with their session and request counts.", {}, []),
        ]
        if self.variant == "naive":
            tools.append(
                _fn(
                    "get_events",
                    "Return every logged request for one group, as raw rows in time order.",
                    {"group": group_prop},
                    ["group"],
                )
            )
            tools.append(
                _fn(
                    "submit_verdict",
                    "Record the verdict for one group.",
                    {
                        "group": group_prop,
                        "verdict": {"type": "string", "description": "Your verdict."},
                        "reason": {"type": "string", "description": "One sentence of evidence."},
                    },
                    ["group", "verdict", "reason"],
                )
            )
        else:
            tools.append(
                _fn(
                    "robots_summary",
                    "Return the counts a robots.txt verdict depends on for one group: robots.txt fetches, "
                    "disallowed requests before and after reading it, and sample paths.",
                    {"group": group_prop},
                    ["group"],
                )
            )
            tools.append(
                _fn(
                    "submit_verdict",
                    "Record the verdict for one group. Call it once per group.",
                    {
                        "group": group_prop,
                        "verdict": {
                            "type": "string",
                            "enum": list(VERDICTS),
                            "description": "; ".join(f"{k}: {v}" for k, v in VERDICT_MEANINGS.items()),
                        },
                        "reason": {"type": "string", "description": "One sentence of evidence, with the counts."},
                    },
                    ["group", "verdict", "reason"],
                )
            )
        return tools

    # ---- what actually runs ------------------------------------------------------------

    def call(self, name: str, arguments: dict) -> object:
        handler = getattr(self, f"_tool_{name}", None)
        names = [t["function"]["name"] for t in self.definitions()]
        if handler is None or name not in names:
            raise ToolError(f"unknown tool '{name}'. Available tools: {', '.join(names)}")
        if not isinstance(arguments, dict):
            raise ToolError("arguments must be a JSON object")
        return handler(**{k: v for k, v in arguments.items()})

    def _group(self, group: object) -> str:
        if not isinstance(group, str) or group not in self.ds.group_sessions:
            if self.variant == "naive":
                raise ToolError("unknown group")
            raise ToolError(f"unknown group {group!r}. Valid groups: {', '.join(self.ds.groups)}")
        return group

    def _tool_list_groups(self, **_ignored) -> list[dict]:
        return self.ds.list_groups()

    def _tool_get_events(self, group: object = None, **_ignored) -> list[dict]:
        return self.ds.events_for(self._group(group))

    def _tool_robots_summary(self, group: object = None, **_ignored) -> dict:
        return self.ds.facts(self._group(group))

    def _tool_submit_verdict(self, group: object = None, verdict: object = None, reason: object = "", **_ignored) -> dict:
        group = self._group(group)
        if self.variant == "naive":
            if verdict not in VERDICTS:
                raise ToolError("invalid verdict")
        else:
            verdict = str(verdict or "").strip().lower()
            if verdict not in VERDICTS:
                raise ToolError(f"invalid verdict {verdict!r}. Use exactly one of: {', '.join(VERDICTS)}")
        self.verdicts[group] = {"verdict": verdict, "reason": str(reason or "")[:400]}
        left = [g for g in self.ds.groups if g not in self.verdicts]
        return {"recorded": group, "verdict": verdict, "groups_left": left}

    # ---- bookkeeping -------------------------------------------------------------------

    def missing(self) -> list[str]:
        return [g for g in self.ds.groups if g not in self.verdicts]

    def done(self) -> bool:
        return not self.missing()


def result_text(result: object) -> str:
    """Tool results go back to the model as compact JSON."""
    return json.dumps(result, separators=(",", ":"), ensure_ascii=False)
