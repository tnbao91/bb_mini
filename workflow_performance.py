"""Ticket-level performance metrics and conservative provider recommendations."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from math import floor, isfinite, sqrt
from statistics import median

from workflow_store import WorkflowError, load_project_records
from workflow_telemetry_view import load_telemetry, ticket_label

MIN_EVALUATED = 20
MIN_COMPLETED = 10
MIN_QUALITY = 0.8
MIN_COST_COVERAGE = 0.8
DEFAULT_POLICY = {"evaluated": MIN_EVALUATED, "completed": MIN_COMPLETED, "quality": MIN_QUALITY,
                  "cost_coverage": MIN_COST_COVERAGE, "cost_gap": 0.2, "catalog_max_age_days": 30, "recent_days": 180}
PROVIDERS = {"codex": "codex", "claude": "claude-code", "agy": "antigravity"}


def load_policy(root):
    path = root / "performance-policy.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return dict(DEFAULT_POLICY)
    except (OSError, ValueError) as error:
        raise WorkflowError(f"Cannot read performance policy: {path}") from error
    if not isinstance(data, dict) or set(data) - set(DEFAULT_POLICY):
        raise WorkflowError(f"Invalid performance policy fields: {path}")
    policy = {**DEFAULT_POLICY, **data}
    for key in ("evaluated", "completed", "catalog_max_age_days", "recent_days"):
        if type(policy[key]) is not int or not 1 <= policy[key] <= 100000:
            raise WorkflowError(f"Invalid performance policy {key}: {path}")
    for key in ("quality", "cost_coverage", "cost_gap"):
        if type(policy[key]) not in (int, float) or not isfinite(policy[key]) or not 0 <= policy[key] <= 1:
            raise WorkflowError(f"Invalid performance policy {key}: {path}")
    if policy["completed"] > policy["evaluated"]:
        raise WorkflowError(f"Performance policy completed exceeds evaluated: {path}")
    return policy


def identity(handoff, run):
    if not run:
        return None
    provider = PROVIDERS.get(run.get("cli"))
    requested_provider = handoff.get("provider")
    if not provider or (requested_provider and requested_provider != provider):
        return None
    values = []
    for name in ("model", "effort"):
        requested = handoff.get(name)
        observed = run.get(name)
        if run.get(name + "_reported") and requested and observed != requested:
            return None
        value = observed or requested
        if not isinstance(value, str) or not value.strip():
            return None
        values.append(value.strip())
    return (provider, *values)


def complete_cost(runs, key):
    values = []
    for run in runs:
        if not run or run.get("usage_partial") or not isinstance(run.get("usage"), dict):
            return None
        value = run["usage"].get(key)
        if type(value) not in (int, float) or not isfinite(value) or value < 0:
            return None
        values.append(value)
    return sum(values) if values else None


def median_interval(values):
    """Approximate 95% order-statistic interval; observational, not causal."""
    values = sorted(values)
    if len(values) < 10:
        return None
    offset = max(0, floor(len(values) / 2 - 1.96 * sqrt(len(values)) / 2))
    return (values[offset], values[-offset - 1])


def ticket_metrics(tickets, attempts, runs, *, since=None, until=None, policy=None):
    """Group only tickets wholly attributable to one known configuration.

    Dates refer to first monitored attempt in UTC; all retries count in cost and time.
    """
    groups = defaultdict(list)
    excluded = {"mixed": 0, "unknown_configuration": 0, "unmonitored": 0, "outside_dates": 0}
    mixed_tickets = []
    for identifier, handoffs in attempts.items():
        if not handoffs:
            continue
        ticket_runs = [runs.get((identifier, h["attempt"])) for h, _ in handoffs]
        if any(run is None for run in ticket_runs):
            excluded["unmonitored"] += 1
            continue
        try:
            day = datetime.fromtimestamp(ticket_runs[0]["started"], timezone.utc).date()
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            excluded["unknown_configuration"] += 1
            continue
        if (since and day < since) or (until and day > until):
            excluded["outside_dates"] += 1
            continue
        configs = [identity(handoff, run) for (handoff, _), run in zip(handoffs, ticket_runs)]
        if None in configs:
            excluded["unknown_configuration"] += 1
            continue
        if len(set(configs)) != 1:
            excluded["mixed"] += 1
            mixed_tickets.append({"ticket": identifier, "first_date": day.isoformat(), "completed": bool(tickets[identifier].get("merge")),
                "type": ticket_label(tickets[identifier], "type"), "domain": ticket_label(tickets[identifier], "domain"),
                "difficulty": ticket_label(tickets[identifier], "difficulty"),
                "reported_cost": complete_cost(ticket_runs, "reported_cost_usd"),
                "estimated_cost": complete_cost(ticket_runs, "estimated_cost_usd"),
                "attempts": [{"attempt": handoff["attempt"], "provider": config[0], "model": config[1], "effort": config[2],
                              "reported_cost": complete_cost([run], "reported_cost_usd"),
                              "estimated_cost": complete_cost([run], "estimated_cost_usd")}
                             for (handoff, _), run, config in zip(handoffs, ticket_runs, configs)]})
            continue
        ticket = tickets[identifier]
        last = handoffs[-1][0]
        done = bool(ticket.get("merge"))
        phase = ticket_runs[-1].get("phase")
        if done:
            outcome = "completed"
        elif last.get("review"):
            outcome = "needs_work"
        elif phase in ("rate_limited", "interrupted", "waiting") or (last.get("result") == "FAIL" and phase != "exited"):
            outcome = "infrastructure"
        elif last.get("result") == "FAIL":
            outcome = "needs_work"
        elif last.get("result") == "BLOCKED":
            outcome = "blocked"
        else:
            outcome = "pending"
        durations = []
        for run in ticket_runs:
            start, finish = run.get("started"), run.get("finished")
            if type(start) not in (int, float) or type(finish) not in (int, float) or not (isfinite(start) and isfinite(finish) and finish >= start):
                durations = []
                break
            durations.append(finish - start)
        elapsed = None
        if done:
            try:
                merge_time = datetime.fromisoformat(ticket["merge"]["recorded_at"].replace("Z", "+00:00"))
                if merge_time.tzinfo is not None:
                    seconds = merge_time.timestamp() - ticket_runs[0]["started"]
                    if isfinite(seconds) and seconds >= 0:
                        elapsed = seconds
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
                pass
        row = {"ticket": identifier, "first_date": day.isoformat(), "outcome": outcome,
               "first_pass": bool(done and len(handoffs) == 1 and last.get("result") == "PASS" and not last.get("review")),
               "attempts": [h["attempt"] for h, _ in handoffs],
               "reported_cost": complete_cost(ticket_runs, "reported_cost_usd") if done else None,
               "estimated_cost": complete_cost(ticket_runs, "estimated_cost_usd") if done else None,
               "duration_seconds": elapsed, "worker_seconds": sum(durations) if done and durations else None,
               "model_confirmed": all(bool(run.get("model_reported")) for run in ticket_runs),
               "effort_confirmed": all(bool(run.get("effort_reported")) for run in ticket_runs)}
        key = (*configs[0], ticket_label(ticket, "type"), ticket_label(ticket, "domain"), ticket_label(ticket, "difficulty"))
        groups[key].append(row)
    output = []
    for key, rows in sorted(groups.items()):
        completed = [row for row in rows if row["outcome"] == "completed"]
        failed = [row for row in rows if row["outcome"] == "needs_work"]
        evaluated = len(completed) + len(failed)
        costs = {}
        for basis in ("reported_cost", "estimated_cost"):
            values = [row[basis] for row in completed if row[basis] is not None]
            costs[basis] = {"median": median(values) if values else None, "covered": len(values), "total": len(completed)}
        duration = [row["duration_seconds"] for row in completed if row["duration_seconds"] is not None]
        output.append({"provider": key[0], "model": key[1], "effort": key[2], "type": key[3], "domain": key[4], "difficulty": key[5],
                       "evaluated": evaluated, "completed": len(completed), "needs_work": len(failed),
                       "pending": sum(row["outcome"] == "pending" for row in rows),
                       "blocked": sum(row["outcome"] == "blocked" for row in rows),
                       "infrastructure": sum(row["outcome"] == "infrastructure" for row in rows),
                       "completion_rate": len(completed) / evaluated if evaluated else None,
                       "first_pass": sum(row["first_pass"] for row in completed),
                       "first_pass_rate": sum(row["first_pass"] for row in completed) / evaluated if evaluated else None,
                       "costs": costs, "duration_median": median(duration) if duration else None,
                       "duration_covered": len(duration), "tickets": rows})
    return {"groups": output, "excluded": excluded, "mixed_tickets": mixed_tickets,
            "thresholds": dict(policy or DEFAULT_POLICY), "date_basis": "first monitored attempt, UTC",
            "period": {"since": since.isoformat() if since else None, "until": until.isoformat() if until else None}}


def read_metrics(root, *, since=None, until=None):
    records, attempts, skipped = load_project_records(root)
    tickets = {key: record[0] for key, record in records.items()}
    metrics = ticket_metrics(tickets, attempts, load_telemetry(root, attempts), since=since, until=until, policy=load_policy(root))
    metrics["skipped_tickets"] = skipped
    return metrics


def recommendation(metrics, catalog, task_type, domain, difficulty, basis="estimated_cost"):
    """Return a choice only if thresholds and a conservative separation rule hold."""
    if not all((task_type, domain, difficulty)) or "unclassified" in (task_type, domain, difficulty):
        return {"status": "insufficient", "reason": "Specify type, domain, and difficulty."}
    groups = [g for g in metrics["groups"] if (g["type"], g["domain"], g["difficulty"]) == (task_type, domain, difficulty)]
    policy = metrics["thresholds"]
    eligible = []
    for group in groups:
        cost = group["costs"][basis]
        if (cost["median"] is None or group["evaluated"] < policy["evaluated"] or group["completed"] < policy["completed"] or
            group["completion_rate"] < policy["quality"] or cost["covered"] / group["completed"] < policy["cost_coverage"]):
            continue
        # Requested labels are useful for display but cannot prove actual configuration.
        if not all(row["model_confirmed"] and row["effort_confirmed"] for row in group["tickets"] if row["outcome"] in ("completed", "needs_work")):
            continue
        try:
            provider = catalog["providers"][group["provider"]]
            updated = datetime.fromisoformat(provider["updated_at"].replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - updated).total_seconds()
            models = [m for m in provider["models"] if group["model"] in (m.get("id"), m.get("cli_alias"))]
            if not (0 <= age <= policy["catalog_max_age_days"] * 86400 and len(models) == 1 and group["effort"] in (models[0].get("effort_levels") or [])):
                continue
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            continue
        eligible.append(group)
    if not eligible:
        return {"status": "insufficient", "reason": "No configuration meets sample, quality, cost coverage, reported identity, and fresh catalog requirements.", "candidates": groups}
    eligible.sort(key=lambda group: group["costs"][basis]["median"])
    if any(group["needs_work"] or group["pending"] for group in eligible):
        return {"status": "review", "reason": "Eligible configurations have unfinished tickets; their outcome is provisional.", "candidates": eligible}
    if len(eligible) > 1:
        best = eligible[0]["costs"][basis]["median"]
        next_cost = eligible[1]["costs"][basis]["median"]
        if next_cost == 0 or best >= next_cost or best > next_cost * (1 - policy["cost_gap"]):
            return {"status": "review", "reason": "Leading costs are too close under the configured heuristic; user selection required.", "candidates": eligible}
        best_interval = median_interval([row[basis] for row in eligible[0]["tickets"] if row["outcome"] == "completed" and row[basis] is not None])
        next_interval = median_interval([row[basis] for row in eligible[1]["tickets"] if row["outcome"] == "completed" and row[basis] is not None])
        if not best_interval or not next_interval or best_interval[1] >= next_interval[0]:
            return {"status": "review", "reason": "Approximate cost intervals overlap; user selection required.", "candidates": eligible}
    if metrics.get("skipped_tickets"):
        return {"status": "review", "reason": "Some ticket or handoff records could not be read.", "candidates": eligible}
    return {"status": "selected", "reason": "Meets configured thresholds and cost comparison checks; observational data is not causal.", "selection": eligible[0], "candidates": eligible}
