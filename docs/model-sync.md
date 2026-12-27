# Model and effort catalog

Run from the root of an installed project:

```sh
./.bb/bb models
./.bb/bb models --provider antigravity
./.bb/bb models --provider claude-code --provider codex --output /path/to/catalog.json
```

From the source checkout, use `./bb models` or `python3 sync_models.py`. The script uses local provider CLI metadata:

| Provider flag | Source |
| --- | --- |
| `claude-code` | Claude Code initialization metadata and supported effort options |
| `codex` | Codex app server `model/list`, with a local catalog fallback |
| `antigravity` | `agy models`, including effort-specific IDs when the CLI reports them |

For recognized families, the catalog keeps the highest reported model version. The default output is `.bb/provider_models.json` in an installed project, or `provider_models.json` in the source checkout. Provider entries record their source and update time.

If a provider fails, existing data for it is retained and successful providers are still saved. The command exits nonzero on any failure. Confirm the failing CLI is installed and authenticated, then retry that provider alone.

Concurrent refreshes for different providers merge into the same catalog. If the existing catalog cannot be read, correct the file or choose a fresh destination with `--output`.

Model sync reads metadata and does not start a model inference turn. Use the catalog to choose options and pass them to the actual worker CLI when [launching a run](worker-monitor.md).
