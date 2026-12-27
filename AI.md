# Use bb_mini from an AI session

Use this guide when the user asks you to manage a ticket in a project with a bb_mini installation. Work from the project root and run `./.workflow/bb` through the session's terminal or shell tool. In the bb_mini source checkout, use `./bb` and omit the `.workflow/` prefix from the data paths below.

## Common requests

| User request | Command or action |
| --- | --- |
| Create a ticket | Run `./.workflow/bb new T-1 --title "Title" --description "Scope" --acceptance "Acceptance criterion"`. |
| Assign a ticket | Read `.workflow/tickets/T-1.md`. Run `./.workflow/bb assign T-1 worker-1` and report the handoff path, such as `.workflow/handoffs/T-1/H-1.md`. |
| Run an assigned worker | Use `./.workflow/bb monitor T-1 1 -- COMMAND` with the requested headless CLI. Include the ticket and handoff paths in the worker's prompt. |
| Record a result | Run `./.workflow/bb result T-1 1 PASS --summary "Summary" --check "Check and outcome" --reference "PR #12"` with actual verification evidence. For `BLOCKED`, supply `--blocker`. |
| Request changes after review | Run `./.workflow/bb request-changes T-1 --attempt 1 --notes "Review feedback"`. |
| Record a merge | After the merge has happened, run `./.workflow/bb done T-1 --merge-ref "Merge reference"`. |
| Report status | Read the ticket and numbered handoff files. A `*.runtime.json` file stores optional monitoring evidence. |
| Open the local board | Run `./.workflow/bb serve` and report the local URL. |
| Sync provider options | Run `./.workflow/bb models`. Inspect `.workflow/provider_models.json` for the available catalog and its source. |

Use the ticket ID, worker name, attempt number, provider, model, effort, and branch from the user's request when they apply. Record optional assignment metadata with `--provider`, `--model`, `--effort`, `--branch`, `--note`, or `--attach`. The selected CLI's own flags control the actual model and effort.

Assigning a ticket records a handoff. Launch the worker separately when the request includes execution. Use the active attempt number when recording a result. A process exit or runtime alert alone does not establish a verification result. Report command errors and the affected paths to the user.

The command interface is shared across AI sessions. A session needs a terminal tool and access to the project. Native slash commands are specific to the application hosting that session.
