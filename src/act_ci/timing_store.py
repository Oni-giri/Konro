"""Freeze a reproducible timing plan and learn only from trusted, complete runs."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

from act_ci import group_timings as timings
from act_ci import overflow_budget, overflow_config, runner_build
from act_ci.group_plan import Group, Plan
from act_ci.group_timings import digest
from act_ci.workflow_yaml import WorkflowRefused

if TYPE_CHECKING:
    from act_ci.config import Settings
    from act_ci.db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS timing_plans(
    parent TEXT PRIMARY KEY REFERENCES group_plans(run_id) ON DELETE CASCADE,
    mode TEXT NOT NULL, scope TEXT NOT NULL, machines TEXT NOT NULL,
    width INTEGER NOT NULL, learn INTEGER NOT NULL, job TEXT NOT NULL, inventory TEXT NOT NULL,
    assignments TEXT NOT NULL, predicted_ms INTEGER, together_ms INTEGER, forecast_ms INTEGER
);
CREATE TABLE IF NOT EXISTS timing_attempts(
    execution TEXT PRIMARY KEY REFERENCES group_attempts(execution_id) ON DELETE CASCADE,
    parent TEXT NOT NULL REFERENCES timing_plans(parent) ON DELETE CASCADE,
    item TEXT NOT NULL, predicted_ms INTEGER, provisioning_ms INTEGER, transfer_ms INTEGER,
    test_ms INTEGER, test_count INTEGER
);
CREATE INDEX IF NOT EXISTS timing_parent ON timing_attempts(parent);
CREATE TABLE IF NOT EXISTS timing_locks(
    execution TEXT NOT NULL REFERENCES timing_attempts(execution) ON DELETE CASCADE,
    resource TEXT NOT NULL, PRIMARY KEY(execution,resource)
);
CREATE TABLE IF NOT EXISTS timing_samples(
    execution TEXT NOT NULL REFERENCES timing_attempts(execution) ON DELETE CASCADE,
    scope TEXT NOT NULL, machine TEXT NOT NULL, item TEXT NOT NULL,
    observed_at TEXT NOT NULL, ms INTEGER NOT NULL,
    PRIMARY KEY(execution,item)
);
CREATE INDEX IF NOT EXISTS recent_timings ON timing_samples(scope,machine,item,observed_at DESC);
CREATE INDEX IF NOT EXISTS stale_timings ON timing_samples(observed_at)
"""


def migrate(conn: sqlite3.Connection, now: str) -> None:
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=31").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if "timing" not in {r[1] for r in conn.execute("PRAGMA table_info(group_policies)")}:
            conn.execute("ALTER TABLE group_policies ADD COLUMN timing TEXT NOT NULL DEFAULT 'off'")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES(31,?)", (now,))


@dataclass(frozen=True)
class Capacity:
    local: int
    ram: int
    cpus: float
    remote: overflow_config.Overflow | None = None
    timeout_seconds: int = 1800


def capacity(
    settings: Settings, repo: dict[str, Any], slots: int, ram: int, cpus: float, *, external: bool,
) -> Capacity:
    """Upper bound. Each actual claim still goes through resource and budget admission."""
    if ram < 1 or cpus <= 0:
        raise WorkflowRefused("Invalid resources for timing-based planning.")
    if settings.ram_budget_mb is not None:
        slots = min(slots, settings.ram_budget_mb // ram)
    if settings.cpu_budget is not None:
        slots = min(slots, int((settings.cpu_budget + 1e-9) / cpus))
    if repo.get("allow_dind") and settings.allow_dind_jobs:
        slots = min(1, slots)
    remote = None
    if (external and repo.get("allow_overflow") and not runner_build.builds_runner_image(repo)
            and not overflow_config.origin_has_embedded_credentials(repo["git_url"])):
        remote = settings.overflow
    return Capacity(max(0, slots), ram, cpus, remote, int(repo.get("timeout_seconds") or 1800))


def delegated(db: Database, run: dict[str, Any]) -> bool:
    with db.connection() as conn:
        return bool(conn.execute(
            "SELECT 1 FROM group_policies WHERE repo_id=? AND workflow_path=? AND timing='balance'",
            (run["repo_id"], run["workflow_path"]),
        ).fetchone())


def _cutoff(now: str) -> str:
    return (datetime.fromisoformat(now) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _recent(conn: sqlite3.Connection, scope: str, machine: str, item: str, now: str) -> int | None:
    rows = conn.execute(
        """SELECT s.ms FROM timing_samples s
           JOIN timing_attempts t ON t.execution=s.execution JOIN runs p ON p.id=t.parent
           JOIN runs c ON c.id=t.execution
           WHERE s.scope=? AND s.machine=? AND s.item=? AND s.observed_at BETWEEN ? AND ?
             AND p.status='passed' AND c.status='passed'
           ORDER BY s.observed_at DESC, s.execution DESC LIMIT 9""",
        (scope, machine, item, _cutoff(now), now),
    ).fetchall()
    return int(median(row[0] for row in rows)) if rows else None


def _item(group: Group) -> str:
    return digest("group", group.job, group.values(), group.index, group.total)


def _workers(
    conn: sqlite3.Connection, parent: sqlite3.Row, capacity: Capacity, policy: sqlite3.Row,
) -> tuple[dict[str, str], list[str]]:
    machines = {"": "local"}
    workers = [""] * min(capacity.local, policy["parallel"])
    remote = capacity.remote
    if remote and policy["rentals"] and not parent["job_filter"]:
        from act_ci.db import utc_now_iso

        admission = overflow_budget.AdmissionContext(conn, remote, datetime.fromisoformat(utc_now_iso()))
        available = max(0, remote.slot_limit - admission.global_active)
        allowed = min(policy["parallel"] - len(workers), policy["rentals"], available)
        for profile in remote.effective_profiles:
            chosen, _ = admission.select_profile(
                candidates=(profile,), repo_name=parent["repo_name"], timeout_seconds=capacity.timeout_seconds,
                req_ram_mb=capacity.ram, req_cpus=capacity.cpus,
            )
            if chosen is None:
                continue
            machines[profile.id] = digest(profile.id, profile.adapter, profile.image, profile.cpus, profile.ram_mb)
            busy = admission.active_by_profile.get(profile.id, 0)
            n = allowed if profile.max_machines is None else min(allowed, max(0, profile.max_machines - busy))
            workers.extend([profile.id] * n)
            allowed -= n
    if not workers:
        raise WorkflowRefused("No eligible test worker.")
    return machines, workers


def _split(
    conn: sqlite3.Connection, parent: sqlite3.Row, plan: Plan, inventory: timings.Inventory, scope: str,
    machines: dict[str, str], workers: list[str], capacity: Capacity,
) -> timings.Balance:
    limit = timings.validate_job(plan, inventory)
    now = parent["started_at"]
    lanes: dict[str, timings.Lane] = {}
    for key in dict.fromkeys(workers[:limit]):
        history = {}
        for case in inventory.cases:
            ms = _recent(conn, scope, machines[key], digest("test", inventory.job, case.name), now)
            if ms is not None:
                history[case.name] = max(1, ms)
        setup = _recent(conn, scope, machines[key], digest("setup", inventory.job), now)
        delay = capacity.remote.after_seconds * 1000 if key and capacity.remote else 0
        lanes[key] = timings.Lane(capacity.ram, history, (setup or inventory.setup_ms) + delay)
    return timings.balance(inventory, [lanes[key] for key in workers[:limit]], limit)


def freeze(
    conn: sqlite3.Connection, parent: sqlite3.Row, plan: Plan, policy: sqlite3.Row,
    repo: dict[str, Any], retry: sqlite3.Row | None, capacity: Capacity | None,
    inventory: timings.Inventory | None,
) -> None:
    key, mode = parent["id"], policy["timing"]
    if retry:
        old = conn.execute("SELECT * FROM timing_plans WHERE parent=?", (retry["source_id"],)).fetchone()
        if not old:
            return  # A retry cannot delegate a previously project-owned selection.
        if old["job"] and (mode != "balance" or not inventory or old["inventory"] != inventory.digest):
            raise WorkflowRefused("The original test inventory or its authorization changed.")
        if mode == "off":
            return
        conn.execute(
            """INSERT INTO timing_plans SELECT ?,mode,scope,machines,width,0,job,inventory,
               assignments,NULL,NULL,NULL FROM timing_plans WHERE parent=?""",
            (key, retry["source_id"]),
        )
        return
    if mode == "off":
        return
    if not capacity or (inventory and mode != "balance"):
        raise WorkflowRefused("The timing policy changed during checkout.")
    machines, workers = _workers(conn, parent, capacity, policy)
    scope = digest(parent["repo_id"], parent["workflow_path"], plan.digest, repo["default_image"],
                   capacity.ram, capacity.cpus, inventory.runtime if inventory else "",
                   inventory.browser if inventory else "")
    # Only signed GitHub default-branch deliveries supply these fields. A PR, arbitrary ref,
    # retry or in-repository runner build never supplies training data.
    learn = bool(parent["event_name"] == "push" and parent["push_default_branch"]
                 and parent["push_branch"] == parent["push_default_branch"]
                 and parent["triggered_by"] == "github-push (webhook)"
                 and not parent["pr_origin_run_id"] and not runner_build.builds_runner_image(repo))
    assignments = []
    predicted = together = None
    if inventory:
        balance = _split(conn, parent, plan, inventory, scope, machines, workers, capacity)
        predicted, together = balance.predicted_ms, balance.together_ms
        assignments = [{"indices": a.indexes, "estimate": a.ms,
                        "locks": [digest(parent["repo_id"], name) for name in a.locks]}
                       for a in balance.groups]
    conn.execute(
        "INSERT INTO timing_plans VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
        (key, mode, scope, json.dumps(machines), len(workers), int(learn),
         inventory.job if inventory else "", inventory.digest if inventory else "",
         json.dumps(assignments), predicted, together),
    )


def members(conn: sqlite3.Connection, parent: str, job: str, groups: tuple[Group, ...]) -> tuple[Group, ...]:
    row = conn.execute("SELECT assignments FROM timing_plans WHERE parent=? AND job=?", (parent, job)).fetchone()
    if not row:
        return groups
    size = len(json.loads(row["assignments"]))
    if not 1 <= size <= len(groups):
        raise WorkflowRefused("Incomplete delegated test plan.")
    return groups[:size]


def register(conn: sqlite3.Connection, parent: str, execution: str, group: Group, now: str) -> None:
    plan = conn.execute("SELECT * FROM timing_plans WHERE parent=?", (parent,)).fetchone()
    if not plan:
        return
    locks = []
    item = _item(group)
    if plan["job"] == group.job:
        assignment = json.loads(plan["assignments"])[group.index]
        predicted = assignment["estimate"]
        locks = assignment["locks"]
    else:
        predicted = _recent(conn, plan["scope"], "local", item, now)
    conn.execute("INSERT INTO timing_attempts(execution,parent,item,predicted_ms) VALUES(?,?,?,?)",
                 (execution, parent, item, predicted))
    conn.executemany("INSERT INTO timing_locks VALUES(?,?)", [(execution, key) for key in locks])


# Check only this group's requests and the running set. Past attempts keep
# their lock names for replay and must never be scanned under the claim lock.
_LOCK_CONFLICT = """
    SELECT 1 FROM timing_locks mine WHERE mine.execution=? AND EXISTS (
        SELECT 1 FROM runs r CROSS JOIN timing_locks held
        WHERE r.status='running' AND held.execution=r.id AND held.resource=mine.resource
    ) LIMIT 1
"""


def locked(conn: sqlite3.Connection, execution: str) -> bool:
    return bool(conn.execute(_LOCK_CONFLICT, (execution,)).fetchone())


def reorder(rows: list[sqlite3.Row]) -> None:
    """Only reorder siblings inside the queue positions that the fairness policy awarded them."""
    positions: dict[str, list[int]] = defaultdict(list)
    for i, row in enumerate(rows):
        if row["plan_run_id"]:
            positions[row["plan_run_id"]].append(i)
    for indexes in positions.values():
        siblings = sorted((rows[i] for i in indexes), key=lambda r: -(r["timing_ms"] or 0))
        for index, row in zip(indexes, siblings, strict=True):
            rows[index] = row


def selection(
    db: Database, run: dict[str, Any], group: Group, root: Path,
) -> timings.Selection | None:
    with db.connection() as conn:
        plan = conn.execute("SELECT * FROM timing_plans WHERE parent=? AND job=?",
                            (run["plan_run_id"], group.job)).fetchone()
    if not plan:
        return None
    inventory = timings.checkout(root, run["workflow_path"])
    if not inventory or inventory.digest != plan["inventory"] or inventory.job != group.job:
        raise WorkflowRefused("The pinned test inventory changed.")
    assignments = json.loads(plan["assignments"])
    if (group.index >= len(assignments) or not all(a["indices"] for a in assignments)
            or sorted(i for a in assignments for i in a["indices"]) != list(range(len(inventory.cases)))):
        raise WorkflowRefused("Incomplete delegated test plan.")
    indices = assignments[group.index]["indices"]
    return timings.Selection(tuple(inventory.cases[i].name for i in indices), len(assignments))


def _elapsed(a: str, b: str) -> int:
    return max(0, round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() * 1000))


def forecast(conn: sqlite3.Connection, parent: sqlite3.Row, plan: Plan, now: str) -> None:
    """Best-case list schedule on a quiet server. No invented measurements for unknown jobs."""
    key = parent["id"]
    row = conn.execute("SELECT * FROM timing_plans WHERE parent=?", (key,)).fetchone()
    if not row or parent["job_filter"] or conn.execute("SELECT 1 FROM group_retries WHERE run_id=?", (key,)).fetchone():
        return
    if any(n.splitter or n.condition not in ("true", "success()") for n in plan.graph):
        return
    tasks = list(plan.groups)
    if plan.graph:
        tasks = [g for node in plan.graph for g in members(conn, key, node.job, node.groups)]
    duration = {}
    groups = json.loads(row["assignments"])
    needs = {n.job: n.needs for n in plan.graph}
    for group in tasks:
        ms = (groups[group.index]["estimate"] if row["job"] == group.job
              else _recent(conn, row["scope"], "local", _item(group), now))
        if ms is None:
            return
        duration[group] = ms
    at = 0
    active: dict[Group, int] = {}
    while tasks or active:
        active = {g: end for g, end in active.items() if end > at}
        for group in sorted(tasks, key=lambda g: -duration[g]):
            if len(active) >= row["width"]:
                break
            if (any(g.job in needs.get(group.job, ()) for g in (*tasks, *active))
                    or sum(g.job == group.job for g in active) >= group.parallel):
                continue
            active[group] = at + duration[group]
            tasks.remove(group)
        if active:
            at = min(active.values())
        elif tasks:
            return
    conn.execute("UPDATE timing_plans SET forecast_ms=? WHERE parent=?",
                 (at + _elapsed(parent["created_at"], now), key))


def record_transfer(db: Database, execution: str, metrics: dict[str, int]) -> None:
    """Preserve remote overhead even for a failed or interrupted transfer or a local fallback."""
    with db.connection(write=True) as conn:
        conn.execute(
            """UPDATE timing_attempts SET provisioning_ms=COALESCE(provisioning_ms,0)+?,
               transfer_ms=COALESCE(transfer_ms,0)+? WHERE execution=?""",
            (metrics.get("provisioning", 0), metrics.get("transfer", 0), execution),
        )


def observe(
    db: Database, run: dict[str, Any], result: dict[str, int] | None, *, remote: bool,
) -> None:
    """Leave a sample pending until its child and the entire parent both pass."""
    from act_ci.db import utc_now_iso

    with db.connection(write=True) as conn:
        now = utc_now_iso()
        row = conn.execute(
            """SELECT t.item,p.*,r.started_at,a.started_act,cfg.timing,l.profile_id
               FROM timing_attempts t JOIN timing_plans p ON p.parent=t.parent
               JOIN group_attempts a ON a.execution_id=t.execution JOIN runs r ON r.id=t.execution
               JOIN group_policies cfg ON cfg.repo_id=r.repo_id AND cfg.workflow_path=r.workflow_path
               LEFT JOIN overflow_leases l ON l.run_id=r.id
               WHERE r.id=? AND r.status='running' AND r.cancel_requested=0""", (run["id"],)
        ).fetchone()
        if not row:
            return
        if result:
            conn.execute(
                "UPDATE timing_attempts SET test_ms=?,test_count=? WHERE execution=?",
                (sum(result.values()), len(result), run["id"]),
            )
        machine = json.loads(row["machines"]).get(row["profile_id"] if remote else "")
        if not row["learn"] or row["mode"] != row["timing"] or not machine or not row["started_act"]:
            return
        wall = _elapsed(row["started_at"], now)
        if not 0 < wall <= timings.MAX_MS:
            return
        if result is None:
            if row["job"] == run["job_filter"]:
                return
            samples = {row["item"]: wall}
        else:
            tests = sum(result.values())
            if (not result or any(type(ms) is not int or ms < 1 for ms in result.values())
                    or tests > _elapsed(row["started_act"], now) + len(result)):
                return
            samples = {digest("test", row["job"], name): ms for name, ms in result.items()}
            samples[digest("setup", row["job"])] = max(1, wall - tests)
        conn.execute("DELETE FROM timing_samples WHERE observed_at < ?", (_cutoff(now),))
        conn.executemany(
            "INSERT OR IGNORE INTO timing_samples VALUES(?,?,?,?,?,?)",
            [(run["id"], row["scope"], machine, item, now, ms) for item, ms in samples.items()],
        )


def public(db: Database, parent: str, mask: Any) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute(
            """SELECT p.*,r.created_at,r.started_at,r.finished_at FROM timing_plans p
               JOIN runs r ON r.id=p.parent WHERE p.parent=?""", (parent,)
        ).fetchone()
        if not row:
            return None
        attempts = conn.execute(
            """SELECT t.provisioning_ms,t.transfer_ms,t.test_ms,t.test_count,r.started_at,r.finished_at,a.ready_at,a.job,a.started_act,
                      rr.peak_ram_bytes FROM timing_attempts t JOIN group_attempts a ON a.execution_id=t.execution
               JOIN runs r ON r.id=t.execution LEFT JOIN run_resources rr ON rr.run_id=t.execution
               WHERE t.parent=?""", (parent,)
        ).fetchall()
        charges = [overflow_budget.summarize_lease(dict(r)) for r in conn.execute(
            """SELECT l.* FROM overflow_leases l JOIN timing_attempts t ON l.run_id=t.execution
               WHERE t.parent=?""", (parent,)
        )]
    measured = [a for a in attempts if a["started_at"] and a["finished_at"]]
    selected = [a for a in measured if row["job"] == a["job"]]
    actual = _elapsed(row["created_at"], row["finished_at"]) if row["finished_at"] else None
    job_ms = None
    if row["finished_at"] and selected and row["predicted_ms"] is not None:
        job_ms = _elapsed(min(a["ready_at"] for a in selected), max(a["finished_at"] for a in selected))
    return {
        "mode": row["mode"], "delegated_job": mask(row["job"]) if row["job"] else None,
        "workers": row["width"], "forecast_ms": row["forecast_ms"], "actual_ms": actual,
        "predicted_job_ms": row["predicted_ms"], "actual_job_ms": job_ms, "together_ms": row["together_ms"],
        "worker_ms": sum(_elapsed(a["started_at"], a["finished_at"]) for a in measured),
        "reported_test_ms": sum(a["test_ms"] or 0 for a in selected) if selected else None,
        "reported_tests": sum(a["test_count"] or 0 for a in selected),
        "setup_ms": sum(_elapsed(a["started_at"], a["started_act"]) for a in measured if a["started_act"]),
        "transfer_ms": sum(a["transfer_ms"] or 0 for a in attempts),
        "provisioning_ms": sum(a["provisioning_ms"] or 0 for a in attempts),
        "peak_worker_ram_bytes": max((a["peak_ram_bytes"] for a in attempts if a["peak_ram_bytes"] is not None), default=None),
        "estimated_usd_micros": (None if any(c.cost_unknown for c in charges)
                              else sum(c.estimated_usd_micros or 0 for c in charges)),
        "cost_pending": any(c.state not in ("settled", "released") for c in charges),
    }
