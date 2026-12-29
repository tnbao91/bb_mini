# Models and prices

```sh
./.bb/bb models                    # All providers
./.bb/bb models --provider codex   # One provider; repeat the option for more
```

This command saves the models, effort levels, and prices of each provider in `.bb/provider_models.json`. The installer runs it one time. To update the data, run it again, or select **Sync models** in the [Run dialog](board.md#run-a-ticket). The button syncs only the CLIs that are installed. The sync does not use model tokens.

If a provider fails, the command keeps the old data of that provider and saves the data of the others. It then exits with an error. Make sure that the CLI is installed and signed in, and try again. `--output PATH` writes a different file.

## Models

| Provider | Source |
| --- | --- |
| `claude-code` | The initialization metadata of Claude Code |
| `codex` | The Codex app server, or its local catalog |
| `antigravity` | `agy models` |

The catalog keeps the newest version of each model family. For Antigravity, `effort_model_ids` contains the exact ID for each effort. `bb performance` recommends a configuration only if the catalog contains it.

## Prices

| Provider | Official page |
| --- | --- |
| `claude-code` | [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing.md) |
| `codex` | [OpenAI](https://developers.openai.com/api/docs/pricing.md) |
| `antigravity` | [Google](https://ai.google.dev/gemini-api/docs/pricing.md.txt) |

The command downloads these pages with `curl`, approximately 0.2 MB in total. It does not send project data. It reads the standard API prices, the prices for long contexts, and announced changes with their start dates. It omits a price that it does not fully understand. If the layout of a page changes, the command tells you.

bb_mini uses the prices to [estimate the cost](worker-monitor.md#cost) of runs if the CLI does not report a cost.
