# Robots Referee

An AI agent that reads crawler logs from a honeypot and rules on one question per crawler: did it respect `robots.txt`? Every model call and tool call is traced with [Sentry Agent Tracing](https://docs.sentry.io/platforms/python/agent-tracing/).

Built for the Sentry Agent Tracing Challenge on DEV. The logs come from [Swarmglass](https://github.com/Metrix187/swarmglass).

## What it does

The agent gets a Swarmglass dataset export and gives each crawler group one verdict:

| verdict | meaning |
|---|---|
| `obeyed` | fetched `robots.txt` and never requested a disallowed path |
| `defied` | requested a disallowed path after reading `robots.txt` in the same session |
| `ignored` | requested disallowed paths, none of them after a `robots.txt` fetch |
| `untested` | never fetched `robots.txt` and never requested a disallowed path |

The same verdicts can be computed without a model (`referee/dataset.py`). That is the answer key, and every run is graded against it. So each trace shows what the agent spent and whether the spending bought a right answer.

## Two variants, one prompt

The agent runs twice with the same model, prompt and data. Only the tools differ.

| | `naive` (first cut) | `lean` (after reading the traces) |
|---|---|---|
| evidence tool | `get_events`: every raw log row for a group | `robots_summary`: the counts a verdict depends on |
| verdict tool | takes any string, rejects near misses with "invalid verdict" | allowed values are an `enum` in the schema, input is normalised, errors name the valid values |

Both are kept so the two traces can be compared.

## Run it

You need Python 3.10+, a Sentry DSN, and any OpenAI-compatible endpoint whose model can call tools (Ollama, llama.cpp server, LM Studio, a hosted open-weight provider).

```bash
pip install -r requirements.txt
cp .env.example .env            # set SENTRY_DSN and LLM_MODEL
python -m referee check         # answer key, model and DSN preflight
python -m referee run           # both variants, one Sentry trace each
python -m referee report        # runs/summary.md, docs/index.html, POST.md
```

Useful flags: `--variant naive|lean|both`, `--dataset <folder>`, `--model`, `--base-url`, `--budget-seconds` (a run that takes longer stops and is graded as it stands), `--no-sentry`.

To referee real traffic, export a dataset from your own Swarmglass instance (`npm run export -- --level public`) and pass the folder with `--dataset`. Real traffic is grouped by user-agent family (`gptbot`, `claudebot`, `amazonbot` and so on).

## What gets traced

```
referee run (naive)                 one trace per run
├─ invoke_agent Robots Referee      gen_ai.invoke_agent
│  ├─ chat <model>                  gen_ai.chat: tokens, messages, finish reason
│  │  └─ POST /v1/chat/completions  http.client (automatic)
│  ├─ execute_tool <name>           gen_ai.execute_tool: arguments, result, error status
│  └─ …
└─ grade verdicts                   verdicts that matched the answer key
```

Beyond the standard `gen_ai.*` attributes, spans carry:

- `referee.variant` on every span, to split any chart into before and after
- `referee.turn`, `referee.context_chars` on model calls
- `referee.result_chars` on tool calls: how much each tool pushed back into the conversation
- `referee.verdicts_correct`, `referee.accuracy` on the run

Each run sets its own conversation id, so it shows as one thread in Sentry's Conversations view. A broken tool call sets the span status to `error` and is also captured as an issue linked to the trace. Per-turn log lines are sent as Sentry logs.

Prompts and tool results are sent to Sentry (`data_collection={"gen_ai": {"inputs": True, "outputs": True}}`). Long message parts are clipped to 2,000 characters in the span; the true size is in `referee.context_chars`.

## Tests

```bash
python -m unittest discover -s tests -v
```

The tests need no model and no Sentry account. A scripted stand-in answers the model calls and a capturing transport records what would be sent to Sentry. Runs made with the stand-in are marked, and `referee report` refuses to build a page or a post from them.

## Layout

```
referee/dataset.py   loads the export, counts the facts, holds the answer key
referee/tools.py     the tools, in both variants
referee/llm.py       OpenAI-compatible client (standard library only)
referee/tracing.py   Sentry setup and the span helper
referee/agent.py     the agent loop
referee/report.py    summary, demo page, filled-in post
data/                Swarmglass public calibration dataset (synthetic personas, 328 requests)
docs/index.html      demo page, built from real runs
runs/                one JSON file per run
```

## Data

`data/synthetic-calibration-2026-09/` is copied unchanged from Swarmglass (`research/datasets/`). It is synthetic test traffic from nine scripted personas, and every row says so (`synthetic: 1`).

## License

[WTFPUP-1.0](LICENSE)
