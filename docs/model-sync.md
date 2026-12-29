# Models and prices

```sh
./.bb/bb models                    # All providers
./.bb/bb models --provider codex   # One provider; repeat the option for more
```

This saves each provider's models, effort levels, and prices in `.bb/provider_models.json`. The installer runs it once; run it again to refresh. It does not use model tokens.

If a provider fails, its earlier data is kept, the others are still saved, and the command exits with an error. Check that the CLI is installed and signed in, then retry. `--output PATH` writes another file.

## Models

| Provider | Source |
| --- | --- |
| `claude-code` | Claude Code's initialization metadata |
| `codex` | Codex app server, or its local catalog |
| `antigravity` | `agy models` |

The catalog keeps the newest version of each model family. For Antigravity, `effort_model_ids` holds the exact ID for each effort. `bb performance` recommends a configuration only when the catalog confirms it.

## Prices

| Provider | Official page |
| --- | --- |
| `claude-code` | [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing.md) |
| `codex` | [OpenAI](https://developers.openai.com/api/docs/pricing.md) |
| `antigravity` | [Google](https://ai.google.dev/gemini-api/docs/pricing.md.txt) |

The command downloads these pages with `curl`, about 0.2 MB in total, and sends no project data. It reads standard API prices, including long-context rates and announced changes with their start dates. A price it does not fully understand is left out. If a page changes its layout, the command says so.

Prices are used to [estimate the cost](worker-monitor.md#cost) of runs whose CLI reports none.
