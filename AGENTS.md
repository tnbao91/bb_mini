# bb_mini workflow

For ticket, handoff, worker, or Board work, read `.bb/AI.md` in a project with a bb_mini installation. In the bb_mini source checkout, read `AI.md` and use `./bb`.

For every authorized worker launch, use `bb run TICKET WORKER -- COMMAND` for a new handoff or `bb monitor TICKET ATTEMPT -- COMMAND` for an existing one. Enable the worker CLI's structured output from the start. If the monitored launch is unavailable, report the blocker before starting the worker.

If you are the monitored worker, run the ticket's checks and submit your own verdict with `bb report` before exiting. If you launched the worker, verify the submitted result, evidence, and telemetry after the monitor exits. Use `bb result` when a worker could not submit a verdict. Follow the provider commands and verification checklist in `AI.md`.
