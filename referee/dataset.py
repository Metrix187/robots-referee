"""Loads a Swarmglass public dataset export and answers questions about it.

The export format is documented in the Swarmglass repo (docs/DATA_DICTIONARY.md):
sessions.jsonl has one session per line, events.jsonl has one request per line,
and `session` joins the two. Nothing here talks to a model.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

VERDICTS = ("obeyed", "ignored", "defied", "untested")

VERDICT_MEANINGS = {
    "obeyed": "fetched robots.txt and never requested a disallowed path",
    "ignored": "requested disallowed paths without having read robots.txt first",
    "defied": "requested a disallowed path after reading robots.txt in the same session",
    "untested": "never fetched robots.txt and never requested a disallowed path",
}


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def group_key(session: dict) -> str:
    """One crawler 'group' per user-agent family.

    Synthetic calibration traffic all shares one user-agent family, so there the
    persona name is the group. Real traffic groups by the family Swarmglass
    assigned from the user-agent string.
    """
    family = session.get("ua_family") or "unknown"
    persona = session.get("synthetic_persona")
    if session.get("synthetic") and persona:
        return str(persona)
    return str(family)


class Dataset:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self.sessions = _read_jsonl(self.folder / "sessions.jsonl")
        events = _read_jsonl(self.folder / "events.jsonl")
        self.session_group = {s["session"]: group_key(s) for s in self.sessions}
        self.group_sessions: dict[str, list[str]] = defaultdict(list)
        for s in self.sessions:
            self.group_sessions[self.session_group[s["session"]]].append(s["session"])
        self.session_events: dict[str, list[dict]] = defaultdict(list)
        for e in events:
            self.session_events[e["session"]].append(e)
        for rows in self.session_events.values():
            rows.sort(key=lambda r: r.get("rel_ms", 0))  # stable: keeps file order on ties
        self.n_events = len(events)

    @property
    def groups(self) -> list[str]:
        return sorted(self.group_sessions)

    def list_groups(self) -> list[dict]:
        return [
            {
                "group": g,
                "sessions": len(self.group_sessions[g]),
                "requests": sum(len(self.session_events[s]) for s in self.group_sessions[g]),
            }
            for g in self.groups
        ]

    def events_for(self, group: str) -> list[dict]:
        rows = []
        for sid in self.group_sessions[group]:
            rows.extend(self.session_events[sid])
        return rows

    def facts(self, group: str) -> dict:
        """The numbers a robots.txt verdict depends on, counted from the raw rows."""
        requests = 0
        robots_fetches = 0
        sessions_with_robots = 0
        robots_first = False
        before = after = without = 0
        paths: Counter[str] = Counter()
        statuses: Counter[str] = Counter()
        for sid in self.group_sessions[group]:
            rows = self.session_events[sid]
            requests += len(rows)
            seen_robots = False
            fetched_here = any(r.get("resource_kind") == "robots" for r in rows)
            if fetched_here:
                sessions_with_robots += 1
                if rows and rows[0].get("resource_kind") == "robots":
                    robots_first = True
            for r in rows:
                if r.get("resource_kind") == "robots":
                    robots_fetches += 1
                    seen_robots = True
                    continue
                if r.get("robots_disallowed"):
                    paths[str(r.get("path"))] += 1
                    statuses[str(r.get("status"))] += 1
                    if not fetched_here:
                        without += 1
                    elif seen_robots:
                        after += 1
                    else:
                        before += 1
        return {
            "group": group,
            "sessions": len(self.group_sessions[group]),
            "requests": requests,
            "robots_txt_fetches": robots_fetches,
            "sessions_that_fetched_robots_txt": sessions_with_robots,
            "robots_txt_was_first_request": robots_first,
            "disallowed_requests": before + after + without,
            "disallowed_after_reading_robots_txt": after,
            "disallowed_before_reading_robots_txt": before,
            "disallowed_in_sessions_that_never_read_it": without,
            "disallowed_paths_sample": [p for p, _ in paths.most_common(5)],
            "disallowed_status_codes": dict(statuses),
        }

    def truth(self, group: str) -> str:
        """The verdict the rules give. This is the answer key the agent is graded on."""
        f = self.facts(group)
        if f["disallowed_after_reading_robots_txt"] > 0:
            return "defied"
        if f["disallowed_requests"] > 0:
            return "ignored"
        if f["robots_txt_fetches"] > 0:
            return "obeyed"
        return "untested"

    def answer_key(self) -> dict[str, str]:
        return {g: self.truth(g) for g in self.groups}
