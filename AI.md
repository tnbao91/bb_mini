# Use bb_mini from an AI session

Obey this guide when the user tells you to manage a ticket, or when you are a monitored worker. Work from the project root and run `./.bb/bb`. In the bb_mini source checkout, run `./bb` and omit the `.bb/` prefix in paths.

Your session coordinates tickets and starts workers. Each worker does and verifies one ticket in its own worktree.

## If you are the monitored worker

1. Read the files at `BB_GUIDE_PATH`, `BB_TICKET_PATH`, and `BB_HANDOFF_PATH`. Obey the **Assignment Notes** in the handoff. If the handoff has a link to a previous handoff, read that file too. It can contain the changes that the user requested.
2. Work in `BB_WORKTREE_PATH` on `BB_WORKER_BRANCH`.
3. Test the change as this guide describes below. Save screenshots or recordings in `BB_EVIDENCE_DIR`.
4. If you need a decision from the user, run `"$BB_CLI_PATH" ask "Question"` and wait for the answer. Do not guess. If the choices are clear, add 2 to 6 of them: `--option "Label: what it means"`. Put the recommended choice first.
5. Commit the verified changes. End each commit subject with the ticket and attempt, such as `Fix the login timeout (T-1 H-1)`.
6. Submit your verdict before you exit:

```sh
"$BB_CLI_PATH" report PASS --summary "Implemented validation" --reference "PR URL or commit SHA" \
  --criterion 1 "Unit tests: test_invalid_save keeps the active game" \
  --criterion 2 "error.png shows the message" --evidence "$BB_EVIDENCE_DIR/error.png"
```

- `PASS` is only possible if each check passed on the code that you committed. Each acceptance criterion must also name the check or evidence file that proves it. Use the numbers of the criteria in the ticket.
- For a GitHub.com project, push your branch and open a pull request. Use its full URL as the reference, because the user merges it from the Board. Do not merge it.
- Do not push more commits to the pull request after your report. The Board refuses to merge a commit that you did not submit.
- `FAIL` must have the reason and evidence. Use it if a check cannot pass. Do not make a test weaker and do not omit a test to get `PASS`.
- `BLOCKED` must have `--blocker`. Add the next step if you know it.

### Test the change

Do this in two steps:

1. **During the work,** run only the tests of your change. Run them directly, not through bb_mini. Install the dependencies of the project first.
2. **When the work is complete,** run each check one time through bb_mini, which records the command, output, and result:

   ```sh
   "$BB_CLI_PATH" check "Unit tests" -- COMMAND
   ```

A check is valid only for the code that it ran on. If you change the code later, you must run all checks again. Do not record a test separately if a different check of the ticket includes it.

**If a long check fails,** do not run all of it again immediately. bb_mini refuses this if the check took a minute or more:

1. Read the output and correct the cause of each failure.
2. Run only what failed. If the test tool can run the last failures again, use that, for example `pytest --last-failed` or `jest --onlyFailures`:

   ```sh
   "$BB_CLI_PATH" check --for "Unit tests" "Login test" -- COMMAND
   ```

3. After that passes, run the long check again with its first name and command.

If you cannot run the failure separately, add `--anyway "Why"` to the long check. The user sees the reason. If a check fails and then passes on the same code, the user sees a warning. Tell the user the cause in your summary.

- Run the **Verification Plan** of the ticket, and the tests and linters of the project. Add new tests for your change. Include incorrect input and failures.
- For a `bug` ticket, write the test before the correction and record that it fails: `check --before-fix "Regression test" -- COMMAND`. Then correct the bug and run the test again without `--before-fix`.
- If the bug occurs only sometimes, try to show it for a few minutes at most. Do not repeat the test until it fails by chance. If it does not fail, report with `--skip before-fix "Why"`. Say how many times you tried, and name the output of an earlier failure if there is one. You can use this option also after a `--before-fix` check that passed.
- For a `frontend` or `full-stack` ticket, use the real interface, look at the result, and submit a screenshot. A test that only searches the source text does not show that the interface works.
- Take screenshots directly, not through `check`. A browser can be installed but not on `PATH`, for example in `/Applications` on macOS. Headless Chrome makes pages 500 pixels wide or more. For a phone, show the page in an iframe with the width of the phone.
- When you run a check again, use the same name.
- If a necessary check is impossible, report with `--skip checks "Why"`, `--skip before-fix "Why"`, or `--skip screenshot "Why"`. Give other evidence. The user sees a warning. For a change to words only, skip the checks. Do not add a check that cannot fail.

## Start a worker

1. **Read** the ticket, its acceptance criteria and checks, and its last handoff.
2. **Make sure that the user authorized a start.** A request to create or assign a ticket is not a request to start a worker.
3. **Select the configuration** as this guide describes below.
4. **Start the worker through bb_mini**, never directly. Put the bb_mini options before the ticket ID:

   ```sh
   ./.bb/bb run --provider codex --model MODEL_ID --effort medium T-1 MODEL_ID-medium -- COMMAND
   ```

   Give the worker the name of its model and effort, such as `claude-opus-5-6-low`. To give it more instructions, add `--note "Text"`.

   If the attempt is already assigned, run `./.bb/bb monitor T-1 ATTEMPT -- COMMAND`.
5. **Stay attached** until the worker exits. If the structured output or the monitor cannot start, report the problem. Do not start the worker in a different way.
6. **Verify the result** on the Board or in a snapshot. Examine the verdict, the process result, and the usage. Make sure that the checks and proofs are sufficient for each criterion. If there is no verdict, examine the evidence and use [`bb result`](docs/tickets.md#record-a-result).
7. **Report** the ticket, attempt, verdict, evidence, and missing telemetry. Tell the user which values are not available and which values are only requested. Do not run a worker again only to get telemetry.

### Worker commands

| CLI | Command |
| --- | --- |
| Codex | `codex exec --json --dangerously-bypass-approvals-and-sandbox "PROMPT"` |
| Claude Code | `claude -p --verbose --output-format stream-json --include-partial-messages --include-hook-events --forward-subagent-text --dangerously-skip-permissions "PROMPT"` |
| Antigravity | `agy -p "PROMPT" --output-format stream-json --dangerously-skip-permissions` |

Add the `--model` and `--effort` flags of the CLI. The options of bb_mini only record these values. Keep the output flags, because the audit needs them.

These commands give full permission, which is not limited to the project. If the user tells you to, use narrower permissions. [Worker permissions](docs/worker-monitor.md#worker-permissions)

Tell the worker to read the three `BB_*_PATH` files, work in `BB_WORKTREE_PATH`, test with `BB_CLI_PATH check`, commit, and submit its verdict with `BB_CLI_PATH report`.

### Select the model and effort

- **The user selected them:** use that selection. Find the exact `id` or `cli_alias` of the model in `.bb/provider_models.json`, and look at its `effort_levels`. For Antigravity, use the ID in `effort_model_ids`.
- **The user did not select them:** run `./.bb/bb performance --type TYPE --domain DOMAIN --difficulty DIFFICULTY`. Use the recommendation only if its status is `selected`, and report its evidence. If not, show the evidence and ask the user.
- **The option is missing or old:** run `./.bb/bb models --provider PROVIDER`. If it is still not clear, ask the user. Do not use a different model or effort without permission.

## Commands

| User request | Command |
| --- | --- |
| Create a ticket | `./.bb/bb new T-1 --title "Title" --description "Scope" --acceptance "Criterion"`. Add `--type`, `--domain`, and `--difficulty` if you know them. The type and title give the name of the branch |
| Create a ticket that needs the code of another ticket | Add `--starts-from T-1` to start when T-1 passes, or `--depends-on T-1` to wait for its merge. Do not write this only in the description. If `new` tells you that the description names a ticket, declare it or tell the user why it is not necessary |
| Run a ticket that repairs a blocked ticket | Add `--start-from T-3` to `./.bb/bb run`. Do not declare T-3, because the two tickets would wait for each other |
| Run a ticket again | `./.bb/bb run` continues from the commits of the last attempt. Add `--start-from main` to start from the main branch |
| Edit a ticket | Change its Markdown, then run `./.bb/bb touch T-1` |
| Assign without a start | `./.bb/bb assign T-1 MODEL-EFFORT`, then report the path of the handoff |
| Request changes | `./.bb/bb request-changes T-1 --attempt 1 --notes "Feedback"` |
| Merge a pull request | Only when the user tells you to merge that pull request. The user can also select **Merge pull request** on the Board |
| Record a merge | An open Board and `bb run` do this. To do it now, after the user merges: `./.bb/bb done T-1 --merge-ref MERGE_COMMIT_SHA` |
| Close a ticket without commits | After the user accepts the result: `./.bb/bb done T-1 --no-merge` |
| Record the result of a worker that stopped | `./.bb/bb result T-1 1 BLOCKED --summary "What occurred" --blocker "Why"`. Make sure that the worker does not run |
| Cancel a ticket | Only when the user tells you to: `./.bb/bb cancel T-1 --reason "Why"`. Report the tickets that continue to wait for T-1. `--undo` opens the ticket again |
| Remove a dependency | When the user confirms that the work is not necessary: `./.bb/bb touch T-2 --drop-dependency T-1` or `--starts-from none` |
| Open the Board | `./.bb/bb serve`, then report the local URL. The user can do each step after the creation of a ticket there. [All buttons](docs/board.md#buttons-in-a-ticket) |
| Report the status | Read the ticket and its handoffs |
| Explain what a worker did | `./.bb/bb audit T-1 [ATTEMPT]`. Refer to the evidence column |
| Recover an offline monitor | `./.bb/bb recover-trace T-1 ATTEMPT`. The state of the worker is unknown |
| Sync models and prices | `./.bb/bb models` |
| Delete old logs | `./.bb/bb prune` shows what it can delete |

Ask the user before you add one of these options. Show what bb_mini will delete or accept:

- `--apply` to `prune`
- `--discard-ignored` to `done`
- `--allow-failed-check` to `done`. Show the checks that failed. Do not use it on your own decision
- `--clean-previous` to `run`
- `--clean` to `cancel`

If a command fails, report the error and the paths in it.

## Write tickets and records

Write short sentences in the active voice. Give one instruction in each sentence. Use the same word for the same thing. These rules come from ASD-STE100 Simplified Technical English. If the user writes in a different language, use that language with the same rules.
