# Screenshots for the post

Take these in Sentry after `python -m referee run` has finished. The two trace ids are printed by the run and are in `runs/summary.md`. Crop each shot to the part named. Keep account email, organisation name and the DSN out of frame.

| # | What | Where in Sentry | Must be visible |
|---|---|---|---|
| 1 | First-cut trace | Open the `naive` trace, AI Spans view | `invoke_agent Robots Referee`, the `chat` and `execute_tool` rows, token counts |
| 2 | Trace after the fix | Open the `lean` trace, AI Spans view | the same rows, with the smaller token counts |
| 3 | A broken tool call | In the `naive` trace, click an `execute_tool` span with error status | tool name, the arguments, the error message |
| 4 | Tokens by variant | A span query or chart of `gen_ai.usage.input_tokens` grouped by `referee.variant` | both variants side by side |
| 5 | Tools | Dashboards → AI Agents → Tools | calls and errors per tool |
| 6 | Conversation | Conversations view, open one run | the thread of messages and tool calls |

If there was no broken tool call in either run, skip shot 3 and say so in the post.

In `POST.md`, each shot has a placeholder line like `![...](SCREENSHOT_1_naive_trace)`. Upload the image in the DEV editor and put its address in place of the placeholder.
