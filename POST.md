---
title: I pointed an AI referee at AI crawlers, then used Sentry to referee the referee
published: false
tags: devchallenge, sentrychallenge, ai, python
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02)*

## What I Built

**Robots Referee** is a small agent that reads request logs from a honeypot and rules on one question per crawler: did it respect `robots.txt`?

The logs come from [Swarmglass](https://github.com/Metrix187/swarmglass), my own research project. It is a fake engineering wiki that keeps careful notes on every bot that reads it. The agent gets a dataset export, looks at each crawler group, and hands down one of four verdicts:

- **obeyed**: fetched `robots.txt` and never asked for a disallowed path
- **defied**: asked for a disallowed path after reading `robots.txt`
- **ignored**: asked for disallowed paths without reading it first
- **untested**: never read it and never went near a disallowed path

It runs on an open-weight model, `qwen3:8b`, served through ollama. The harness is about 700 lines of plain Python with no agent framework, and it talks to any OpenAI-compatible endpoint.

The part I care about: every verdict has an answer key. The same logs can be judged by about 60 lines of ordinary Python, so I always know whether the agent was right. That turns the traces into an audit. Sentry tells me what the agent spent, and the answer key tells me what that spending bought.

The run in this post uses Swarmglass's public calibration dataset: 328 requests from 9 scripted crawler personas whose behaviour is known. Real-traffic exports aren't public yet, and the agent reads those the same way.

## Demo

**Replay of the real runs:** https://metrix187.github.io/robots-referee/

The page is built from the same spans that went to Sentry. It shows both runs call by call: prompt sizes, the timeline, every tool call and every verdict against the answer key.

To run it yourself you need Python, a Sentry DSN and any tool-calling model:

```bash
pip install -r requirements.txt
cp .env.example .env        # add SENTRY_DSN and LLM_MODEL
python -m referee check     # answer key + model and DSN preflight
python -m referee run       # runs both variants, one trace each
python -m referee report    # numbers, demo page
```

## Code

https://github.com/Metrix187/robots-referee

Swarmglass and its calibration dataset are my own earlier work, reused here as the thing the agent reads. Everything in the `referee/` folder was written for this challenge.

## How I Traced My Agent with Sentry

I instrumented the agent by hand with the Sentry Python SDK (`sentry-sdk` 3.x). No framework integration was involved, so every span in the trace is one I chose to create.

One run is one trace:

```
referee run (naive)                    one trace per run
└─ invoke_agent Robots Referee         gen_ai.invoke_agent
   ├─ chat qwen3:8b              gen_ai.chat: tokens in and out, messages, finish reason
   │  └─ POST /v1/chat/completions     http.client, added by the SDK for free
   ├─ execute_tool list_groups         gen_ai.execute_tool: arguments, result, result size
   ├─ chat …
   ├─ execute_tool get_events
   └─ …
└─ grade verdicts                      how many verdicts matched the answer key
```

Each model call is a `gen_ai.chat` span. It closes before any tool runs, so model latency never includes tool time:

```python
with sentry_sdk.start_span(
    name=f"chat {model}",
    attributes={
        "sentry.op": "gen_ai.chat",
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": model,
        "gen_ai.provider.name": provider,
        "gen_ai.input.messages": to_sentry_messages(messages),
        "referee.turn": turn,
        "referee.context_chars": context_chars,
    },
) as span:
    result = client.chat(messages, tools)
    span.set_attribute("gen_ai.usage.input_tokens", result.input_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", result.output_tokens)
    span.set_attribute("gen_ai.output.messages", ...)
```

Each tool call is a `gen_ai.execute_tool` span with its arguments and result. A call the model gets wrong sets the span status to `error`, records `error.type`, and is also captured as a Sentry issue, so the broken call shows up in Issues with a link back to the exact trace.

Three things I added on top of the standard attributes:

- **`referee.variant`** on every span. The same agent runs twice with different tools, and this attribute is what lets me split any Sentry chart into before and after.
- **`referee.result_chars`** on every tool span. This is the size of what the tool pushes back into the conversation. Tokens are counted on the model call, but they are caused by the tool call before it. This attribute points at the cause.
- **`referee.verdicts_correct`** on the run. Tokens and latency mean little without knowing whether the answer was right.

Each run also sets a conversation id with `sentry_sdk.ai.set_conversation_id(run_id)`, so the whole back-and-forth appears as one thread in the Conversations view.

Where things show up in Sentry:

- **Dashboards → AI Agents → Models**: token usage and latency per model call
- **Dashboards → AI Agents → Tools**: call counts and error rate per tool
- **A trace → AI Spans**: the run in order, with the messages and tool calls
- **Conversations**: each run as one readable thread

## What the Traces Showed

I ran the agent twice on the same data, with the same model and the same prompt. Only the tools changed.

**First cut (`naive`).** One tool, `get_events`, returns every raw log row for a crawler group. The verdict tool takes any string.

**After the fix (`lean`).** `robots_summary` returns the handful of counts a verdict depends on. The verdict tool lists its four allowed values in the schema and explains itself when a call is wrong.

| | First cut (`naive`) | After the fix (`lean`) |
|---|---|---|
| Verdicts right | 7 of 9 | 9 of 9 |
| How the run ended | all verdicts in | all verdicts in |
| Model calls | 18 | 19 |
| Tool calls | 18 | 18 |
| Broken tool calls | 0 | 0 |
| Input tokens, all calls | 370,672 | 32,314 |
| Output tokens, all calls | 6,905 | 8,234 |
| Largest single prompt (tokens) | 31,585 | 2,718 |
| Tokens per correct verdict | 53,940 | 4,505 |
| Wall time | 914.4 s | 536.5 s |
| Time inside model calls | 914.2 s | 536.3 s |
| Slowest model call | 204.8 s (turn 9) | 64.0 s (turn 1) |
| Time inside tools | 9.3 ms | 11.4 ms |
| Evidence the tools sent back (characters) | 153,254 | 3,250 |
| Sentry trace id | `50ce47918f48472d8257ce4a3e74d6cc` | `c9f03f3f8031446d8381cabf1f4414af` |

The model ran on my own laptop, so nobody billed me per token.
TODO(sky): open the AI Agents dashboard and look at the cost column for `qwen3:8b`. Write one or two sentences saying what it showed: a number, zero, or nothing. If it was empty, say that tokens are the cost measure here. Don't put a price on it.

### What went wrong

**The prompt kept growing.** These are the input tokens for each model call in the first cut:

483, 651, 11,642, 11,769, 14,798, 14,900, 24,334, 24,435, 24,705, 24,804, 24,898, 31,500, 31,585, 24,572, 24,654, 26,119, 26,202, 28,621

Every `get_events` call dumped a whole group's raw rows into the conversation, and nothing ever came back out. The biggest single result was 34,208 characters from `get_events`. The largest prompt was 31,585 tokens.

Then the prompt shrank. It went from 31,585 tokens on one call to 24,572 on the next. The agent never removes a message, so something cut the conversation.
TODO(sky): in the naive trace, compare `referee.context_chars` with `gen_ai.usage.input_tokens` on the chat spans for turns 13 and 14. The run file shows the characters still rising (156,340 to 165,730) while the tokens fell. If Sentry shows the same thing, say plainly that the model's context window was silently cutting the conversation. Also look at turns 7 to 11: the characters climb from 81,728 to 122,121 while the tokens barely move.

**No broken tool calls.** The model got every tool call right in both runs. The loose verdict tool never got a bad string.

**Two wrong verdicts.** The first cut called `coordinated_swarm` "untested" when it was "ignored". It called `polite_searchbot` "ignored" when it was "obeyed". That second one is the only crawler in the set that did everything right, and the first cut flagged it.
TODO(sky): check both in the naive trace (AI Spans or Conversations). The run file shows that the model never called `get_events` for `polite_searchbot`. It submitted that verdict in turn 10, right after `naive_crawler`, with the same reason word for word. For `coordinated_swarm` it read 26,677 characters of rows and said it saw no disallowed requests. Confirm both on screen before you write them in.

**It finished.** The run ended with all verdicts in after 914.4 s. Almost all of that was spent inside model calls (914.2 s). The slowest call took 204.8 s, at turn 9.

### How I fixed it

The traces pointed at the tools, so I changed the tools and left the prompt alone.

1. **Stop shipping raw rows.** The model was being handed whole log dumps so it could count three things. `robots_summary` does the counting in Python and returns the counts. The tool results for evidence went from 153,254 characters to 3,250.
2. **Make the verdict tool hard to misuse.** The four verdicts are now an `enum` in the tool schema. Input is trimmed and lower-cased before checking. When a call is still wrong, the error names the allowed values instead of saying "invalid verdict".

### What the fix did

Input tokens fell from 370,672 to 32,314, a factor of 11.5. Wall time went from 914.4 s to 536.5 s, and verdicts right from 7 to 9 of 9. Broken tool calls stayed at 0 vs 0, so the verdict-tool fix had nothing to fix in these runs. The lean run was not better everywhere: it wrote more output tokens (8,234 vs 6,905) and made one more model call (19 vs 18).

| Group | Answer key | First cut | After the fix |
|---|---|---|---|
| aggressive_crawler | defied | defied ✓ | defied ✓ |
| browser_human | untested | untested ✓ | untested ✓ |
| coordinated_swarm | ignored | untested ✗ | ignored ✓ |
| naive_crawler | ignored | ignored ✓ | ignored ✓ |
| polite_searchbot | obeyed | ignored ✗ | obeyed ✓ |
| recursive_follower | untested | untested ✓ | untested ✓ |
| retrieval_agent | untested | untested ✓ | untested ✓ |
| scripted_agent | ignored | ignored ✓ | ignored ✓ |
| tool_discovery | ignored | ignored ✓ | ignored ✓ |

The uncomfortable footnote: the answer key is about 60 lines of Python and uses zero tokens. For this task the agent is the expensive way to do it, and the traces put a number on how expensive: 4,505 tokens per correct verdict even after the fix. I'd rather know that than not.

## Traces and Screenshots

<!-- SCREENSHOTS: replace each line below with the uploaded image. Shot list is in SCREENSHOTS.md. -->

**1. The first-cut trace, AI Spans view.** Trace `50ce47918f48472d8257ce4a3e74d6cc`.

![AI Spans view of the first-cut run](SCREENSHOT_1_naive_trace)

**2. The same view after the fix.** Trace `c9f03f3f8031446d8381cabf1f4414af`.

![AI Spans view of the run after the fix](SCREENSHOT_2_lean_trace)

**3. A broken tool call.** The `execute_tool` span with its error status, the argument the model sent and the error it got back.

![A broken tool call span](SCREENSHOT_3_broken_tool_call)

**4. Tokens per model call, split by `referee.variant`.**

![Input tokens by variant](SCREENSHOT_4_tokens_by_variant)

**5. AI Agents dashboard, Tools tab.** Calls and errors per tool.

![AI Agents dashboard, tools](SCREENSHOT_5_tools_dashboard)

**6. Conversations view.** One run as one thread.

![Conversations view](SCREENSHOT_6_conversation)

## Bonus

**Conversations.** Each run sets its own conversation id, so the Conversations view shows the entire run as one thread: the task, each tool call, each result, each verdict. It was the fastest way to read what the model was looking at when it made a call I disagreed with.

**Broken tool calls.** There were none in either run. If there had been, the `execute_tool` span would have shown an `error` status with `error.type`, the arguments the model sent and the error it got back. The same call would also have shown up as a Sentry issue linked to that trace.

**Wasted tokens.** `referee.result_chars` on tool spans is the attribute I'd add to any agent. Token counts live on the model call, but the waste is decided one span earlier, by whatever the tool returned. In the first cut the biggest tool result was 34,208 characters from `get_events`.
TODO(sky): finish that sentence with how many later model calls carried it. Find the `get_events` span with `referee.result_chars` 34,208 in the naive trace and count the chat spans after it. The run file puts it at turn 8, which would make it 10 calls. If the prompt got cut at turn 14, say that it was carried until the cut.

---

*AI disclosure: the code and this write-up were drafted with an AI coding assistant. The runs, the traces and every number above come from my own machine and my own Sentry project.*

<!-- Thanks for reading! -->
