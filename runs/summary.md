# Run summary

Model `qwen3:8b` via ollama. Dataset `synthetic-calibration-2026-09` (328 requests, 9 groups).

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

## Verdicts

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

## Broken tool calls

None in these runs.

## Prompt size per model call (input tokens)

- First cut: 483, 651, 11,642, 11,769, 14,798, 14,900, 24,334, 24,435, 24,705, 24,804, 24,898, 31,500, 31,585, 24,572, 24,654, 26,119, 26,202, 28,621
- After the fix: 578, 746, 906, 1,015, 1,138, 1,239, 1,376, 1,474, 1,628, 1,721, 1,848, 1,939, 2,064, 2,148, 2,229, 2,369, 2,533, 2,645, 2,718
