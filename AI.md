# Use bb_mini from an AI session

Follow this guide when the user asks you to manage a ticket, or when you are a monitored worker. Work from the project root and run `./.bb/bb`. In the bb_mini source checkout, run `./bb` and leave out the `.bb/` prefix in paths.

Your session coordinates tickets and launches workers. Each worker implements and verifies one ticket in its own worktree.

## If you are the monitored worker

1. Read the files at `BB_GUIDE_PATH`, `BB_TICKET_PATH`, and `BB_HANDOFF_PATH`.
2. Work in `BB_WORKTREE_PATH` on `BB_WORKER_BRANCH`.
3. Test the change as described below. Save screenshots or recordings in `BB_EVIDENCE_DIR`.
4. If you need a user decision, run `"$BB_CLI_PATH" ask "Question"` and wait for the printed answer. Do not guess. When the choices are clear, add 2 to 6 of them, recommended first: `--option "Label: what it means"`.
5. Commit the verified changes. End every commit subject with the ticket and attempt, such as `Fix the login timeout (T-1 H-1)`. Then submit your verdict before you exit:

```sh
"$BB_CLI_PATH" report PASS --summary "Implemented validation" --reference "PR URL or commit SHA" \
  --criterion 1 "Unit tests: test_invalid_save keeps the active game" \
  --criterion 2 "error.png shows the message" --evidence "$BB_EVIDENCE_DIR/error.png"
```

- `PASS` is refused, with the reasons, unless every check passed on the code you committed and each acceptance criterion, numbered in ticket order, names the check or evidence file that proves it. For a GitHub.com project, use the full pull request URL as the reference.
- `FAIL` requires the reason and evidence. Report it when you cannot make a check pass; never weaken or skip a test to get `PASS`.
- `BLOCKED` requires `--blocker`, and the next step when known.

### Test the change

Run every check through bb_mini, which records the command, output, and result:

```sh
"$BB_CLI_PATH" check "Unit tests" -- COMMAND
```

- Run the ticket's **Verification Plan**, the project's existing tests and linters, and new tests for what you changed, including invalid input and failures.
- For a `bug` ticket, write the test first and record that it fails: `check --before-fix "Regression test" -- COMMAND`. Then fix the bug and run it again without `--before-fix`.
- For a `frontend` or `full-stack` ticket, use the real interface, look at the result, and submit a screenshot. A test that only searches the source text does not show that the interface works. Take screenshots directly, not through `check`. A browser may be installed without being on `PATH`, for example in `/Applications` on macOS. Headless Chrome lays out pages at least 500 pixels wide, so for a phone, show the page in an iframe of the phone's width.
- After a failure or any later edit, run the check again under the same name.
- `PASS` needs all of these. If one is impossible, report with `--skip checks "Why"`, `--skip before-fix "Why"`, or `--skip screenshot "Why"`, and give other evidence. The reviewer sees a warning. For a wording change, skip the checks; do not add a check that cannot fail.

## Launch a worker

1. **Read** the ticket, its acceptance criteria and checks, and any current handoff.
2. **Confirm that a launch is authorized.** A request to create or assign a ticket is not a request to start a worker.
3. **Choose the configuration** as described below.
4. **Launch through bb_mini**, never directly. Put bb_mini options before the ticket ID:

   ```sh
   ./.bb/bb run --provider codex --model MODEL_ID --effort medium T-1 MODEL_ID-medium -- COMMAND
   ```

   Name the worker after its model and effort, such as `claude-opus-5-6-low`.

   For an attempt that is already assigned, run `./.bb/bb monitor T-1 ATTEMPT -- COMMAND`.
5. **Stay attached** until the worker exits. If structured output or monitoring cannot start, report the problem instead of starting the worker another way.
6. **Verify the result** on the Board or in a snapshot: the verdict, whether the checks and proofs really cover each criterion, the process result, and the usage. If the worker submitted no verdict, review the evidence and use [`bb result`](docs/tickets.md#record-a-result).
7. **Report** the ticket, attempt, verdict, evidence, and any missing telemetry. Say which values are unavailable or only requested. Do not run a worker again only to recover telemetry.

### Worker commands

| CLI | Command |
| --- | --- |
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox "PROMPT"` |
| Claude Code | `claude -p --verbose --output-format stream-json --include-partial-messages --include-hook-events --forward-subagent-text --dangerously-skip-permissions "PROMPT"` |
| Antigravity | `agy -p "PROMPT" --output-format stream-json --dangerously-skip-permissions` |

Add the CLI's own `--model` and `--effort` flags; bb_mini's options only record them. Keep the output flags, which the audit needs.

These commands give full permission, which is not limited to the project. Use narrower permissions when the user asks for them. [Worker permissions](docs/worker-monitor.md#worker-permissions)

Tell the worker to read the three `BB_*_PATH` files, work in `BB_WORKTREE_PATH`, test with `BB_CLI_PATH check`, commit, and submit its verdict with `BB_CLI_PATH report`.

### Choose the model and effort

- **The user chose:** keep that choice. Find the model's exact `id` or `cli_alias` in `.bb/provider_models.json` and check its `effort_levels`. For Antigravity, use the ID in `effort_model_ids`.
- **The user did not choose:** run `./.bb/bb performance --type TYPE --domain DOMAIN --difficulty DIFFICULTY`. Use the recommendation only when its status is `selected`, and report its evidence. Otherwise, show the evidence and ask the user.
- **The option is missing or outdated:** run `./.bb/bb models --provider PROVIDER`. If it is still unclear, ask. Never substitute another model or effort on your own.

## Commands

| User request | Command |
| --- | --- |
| Create a ticket | `./.bb/bb new T-1 --title "Title" --description "Scope" --acceptance "Criterion"`, plus `--type`, `--domain`, and `--difficulty` when known. The type and title name the worker's branch |
| Create a ticket that needs another ticket's code | Add `--starts-from T-1` to start as soon as T-1 passes, or `--depends-on T-1` to wait for its merge. Never leave this only in the description. If `new` says that the description names an undeclared ticket, declare it or tell the user why it is not needed |
| Run a ticket again | `./.bb/bb run` continues the last attempt's commits; add `--start-from main` to start over |
| Edit a ticket | Change its Markdown, then `./.bb/bb touch T-1` |
| Assign without launching | `./.bb/bb assign T-1 MODEL-EFFORT`, then report the handoff path |
| Request changes | `./.bb/bb request-changes T-1 --attempt 1 --notes "Feedback"` |
| Record a merge | An open Board and `bb run` do this. To do it now, after the user merges: `./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA` |
| Close a ticket without commits | After the user accepts the result, `./.bb/bb done T-1 --no-merge` |
| Cancel a ticket | Only when the user asks: `./.bb/bb cancel T-1 --reason "Why"`. Report the tickets it says still wait for T-1. `--undo` reopens it |
| Stop waiting for a ticket | When the user confirms that its work is not needed: `./.bb/bb touch T-2 --drop-dependency T-1` or `--starts-from none` |
| Open the Board | `./.bb/bb serve`, then report the local URL |
| Report status | Read the ticket and its handoffs |
| Explain what a worker did | `./.bb/bb audit T-1 [ATTEMPT]`; cite the evidence column |
| Recover an offline monitor | `./.bb/bb recover-trace T-1 ATTEMPT`; treat the worker's state as unknown |
| Sync models and prices | `./.bb/bb models` |
| Remove old logs | `./.bb/bb prune` to preview |

Ask the user before you add `--apply` to `prune`, `--discard-ignored` to `done`, `--clean-previous` to `run`, or `--clean` to `cancel`, and show what would be deleted. Report command errors with the affected paths.
