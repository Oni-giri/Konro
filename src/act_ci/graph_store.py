"""Advance a workflow DAG under the queue's write transaction. No runner calls in here."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from act_ci.group_graph import Context, Node, artifact_name
from act_ci.group_plan import MAX_GROUPS, Group, Plan
from act_ci.workflow_yaml import WorkflowRefused

if TYPE_CHECKING:
    from act_ci.db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_runs (
    parent TEXT PRIMARY KEY REFERENCES group_plans(run_id) ON DELETE CASCADE,
    pr_origin TEXT, attempt INTEGER NOT NULL, partial INTEGER NOT NULL,
    local_only INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_jobs (
    parent TEXT NOT NULL REFERENCES graph_runs(parent) ON DELETE CASCADE,
    job TEXT NOT NULL, ordinal INTEGER NOT NULL, spec TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'waiting',
    ancestor_failed INTEGER NOT NULL DEFAULT 0, reason TEXT, frozen TEXT,
    inputs TEXT, outputs TEXT NOT NULL DEFAULT '{}', source TEXT,
    PRIMARY KEY (parent,job)
);
CREATE TABLE IF NOT EXISTS graph_failures (
    execution TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS graph_files (
    parent TEXT NOT NULL REFERENCES graph_runs(parent) ON DELETE CASCADE,
    name TEXT COLLATE NOCASE NOT NULL, producer TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    digest TEXT, PRIMARY KEY(parent,name)
);
CREATE TABLE IF NOT EXISTS graph_reads (
    consumer TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    name TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(consumer,name)
);
"""


def migrate(conn: sqlite3.Connection, now: str) -> None:
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=30").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if "dependencies" not in {r[1] for r in conn.execute("PRAGMA table_info(group_policies)")}:
            conn.execute("ALTER TABLE group_policies ADD COLUMN dependencies INTEGER NOT NULL DEFAULT 0")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES(30,?)", (now,))


def enabled(db: Database, run: dict[str, Any]) -> bool:
    with db.connection() as conn:
        if parent := run.get("plan_run_id"):
            return bool(conn.execute("SELECT 1 FROM graph_runs WHERE parent=?", (parent,)).fetchone())
        retry = conn.execute(
            """SELECT g.parent FROM group_retries r LEFT JOIN graph_runs g ON g.parent=r.source_id
               WHERE r.run_id=?""", (run["id"],),
        ).fetchone()
        if retry:
            return bool(retry[0])
        return bool(conn.execute(
            """SELECT 1 FROM group_policies WHERE repo_id=? AND workflow_path=? AND dependencies=1""",
            (run["repo_id"], run["workflow_path"]),
        ).fetchone())


def start(
    conn: sqlite3.Connection, parent: sqlite3.Row, plan: Plan, pr_origin: str | None,
    retry: sqlite3.Row | None, *, local_only: bool,
) -> int:
    """Persist the topology. A partial can read only its own prior, validated direct inputs."""
    key = parent["id"]
    job = parent["job_filter"]
    if job and not retry:
        raise WorkflowRefused("The original test groups are missing.")
    if retry and retry["digest"] != plan.digest:
        raise WorkflowRefused("The original workflow changed.")
    if job:
        same = conn.execute(
            """SELECT 1 FROM group_plans p JOIN group_plans old ON old.run_id=?
               JOIN graph_runs previous ON previous.parent=old.run_id
               JOIN runs r ON r.id=old.run_id JOIN runs current ON current.id=p.run_id
               WHERE p.run_id=? AND old.repo_version=p.repo_version AND r.repo_id=current.repo_id
               AND r.commit_sha=current.commit_sha AND r.workflow_path=current.workflow_path
               AND r.event_name IS current.event_name AND old.branch IS p.branch
               AND r.push_branch IS current.push_branch AND r.push_default_branch IS current.push_default_branch
               AND previous.pr_origin IS ?""",
            (retry["source_id"], key, pr_origin),
        ).fetchone()
        if not same:
            raise WorkflowRefused("The original data is no longer authorized. Repeat the full workflow.")
    conn.execute(
        "INSERT INTO graph_runs VALUES(?,?,?,?,?)",
        (key, pr_origin, retry["attempt"] if retry else 1, int(bool(job)), int(local_only or bool(job))),
    )
    for ordinal, node in enumerate(plan.graph):
        if job and node.job != job:
            continue
        frozen = inputs = source = None
        if retry:
            original = conn.execute("SELECT * FROM graph_jobs WHERE parent=? AND job=?",
                                    (retry["source_id"], node.job)).fetchone()
            if not original or Node.decode(original["spec"], pinned_limit=node.timeout_seconds) != node:
                raise WorkflowRefused("The original job graph is unavailable.")
            frozen = original["frozen"]
            if job:
                if not frozen or not original["inputs"]:
                    raise WorkflowRefused("This job never became ready. Repeat the full workflow.")
                inputs = original["inputs"]
                source = original["source"] or original["parent"]
        conn.execute(
            """INSERT INTO graph_jobs(parent,job,ordinal,spec,frozen,inputs,source) VALUES(?,?,?,?,?,?,?)""",
            (key, node.job, ordinal, node.encode(), frozen, inputs, source),
        )
    nodes = advance(conn, key, parent["created_at"])
    count = conn.execute("SELECT COUNT(*) FROM group_attempts WHERE parent_id=?", (key,)).fetchone()[0]
    if not count:
        reason = next((node["reason"] for node in nodes if node["reason"]), None)
        raise WorkflowRefused(reason or "No job was eligible to run. Check dependencies, conditions and inputs.")
    return count


def _cancel(conn: sqlite3.Connection, parent: str, job: str, now: str) -> None:
    conn.execute(
        """UPDATE runs SET cancel_requested=1,
           status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
           finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END
           WHERE plan_run_id=? AND job_filter=? AND status IN ('queued','running')""", (now, parent, job),
    )


def record_failure(db: Database, run_id: str) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            """INSERT OR IGNORE INTO graph_failures(execution)
               SELECT id FROM runs WHERE id=? AND status='running' AND cancel_requested=0""", (run_id,),
        )


def _result(conn: sqlite3.Connection, parent: str, node: Node, now: str) -> str:
    rows = conn.execute(
        """SELECT r.status,r.exit_code,f.execution FROM group_attempts a JOIN runs r ON r.id=a.execution_id
           LEFT JOIN graph_failures f ON f.execution=r.id
           WHERE a.parent_id=? AND a.job=?""", (parent, node.job),
    ).fetchall()
    # Only ordinary test failures can be tolerated. An interrupted or refused
    # execution (including an invalid output) never produces a usable result.
    failed = any(
        r["status"] not in ("running", "queued", "passed")
        and not (node.tolerate and r["status"] == "failed" and r["exit_code"] == 1
                 and r["execution"])
        for r in rows
    )
    if any(r["status"] in ("running", "queued") for r in rows):
        if failed and node.fail_fast:
            _cancel(conn, parent, node.job, now)
            if not any(r["status"] == "running" for r in rows):
                return "failure"
        return "active"
    return "failure" if failed or not rows else "success"


def _bind_artifacts(
    conn: sqlite3.Connection, record: sqlite3.Row, node: Node, group: Group, execution: str,
) -> None:
    parent = record["parent"]
    for template in node.uploads:
        name = artifact_name(template, group)
        if conn.execute("SELECT 1 FROM graph_files WHERE parent=? AND name=?", (parent, name)).fetchone():
            raise WorkflowRefused("A group tried to reuse an artifact name.")
        conn.execute("INSERT INTO graph_files(parent,name,producer) VALUES(?,?,?)", (parent, name, execution))
    for template in node.downloads:
        name = artifact_name(template, group)
        source = record["source"] or parent
        file = conn.execute(
            """SELECT a.job,f.name,f.digest FROM graph_files f JOIN group_attempts a ON a.execution_id=f.producer
               JOIN runs r ON r.id=f.producer AND r.status='passed' WHERE f.parent=? AND f.name=?""",
            (source, name),
        ).fetchone()
        if not file or file["job"] not in node.needs or file["name"] != name or not file["digest"]:
            raise WorkflowRefused("A dependency did not publish the required artifact.")
        conn.execute("INSERT OR IGNORE INTO graph_reads VALUES(?,?,?)", (execution, name, source))


def _publish(
    conn: sqlite3.Connection, graph: sqlite3.Row, record: sqlite3.Row, node: Node, context: Context,
    position: int, now: str, available: int,
) -> int:
    from act_ci import timing_store
    from act_ci.group_store import insert_group

    all_groups = timing_store.members(conn, graph["parent"], node.job, node.expand(context.outputs))
    if record["frozen"] and all_groups != tuple(
        Group.from_saved(g, pinned_limit=node.timeout_seconds) for g in json.loads(record["frozen"])
    ):
        raise WorkflowRefused("The splitter changed its output on replay. Start a new run.")
    parent = graph["parent"]
    groups = all_groups
    if graph["partial"]:
        subset = conn.execute("SELECT groups_json FROM group_retries WHERE run_id=?", (parent,)).fetchone()
        groups = tuple(Group.from_saved(g, pinned_limit=node.timeout_seconds) for g in json.loads(subset[0]))
        if not groups or len(set(groups)) != len(groups) or any(g not in all_groups for g in groups):
            raise WorkflowRefused("The original test groups are missing.")
    if len(groups) > available or position + len(groups) > MAX_GROUPS:
        raise WorkflowRefused("The splitter exceeded the remaining capacity of the workflow plan.")
    conn.execute(
        """UPDATE graph_jobs SET inputs=?,frozen=? WHERE parent=? AND job=?""",
        (json.dumps([context.results, context.outputs]), json.dumps([asdict(g) for g in all_groups]),
         parent, node.job),
    )
    for index, group in enumerate(groups, position + 1):
        execution = insert_group(conn, parent, group, index, graph["attempt"], graph["pr_origin"], now)
        _bind_artifacts(conn, record, node, group, execution)
    return len(groups)


def advance(conn: sqlite3.Connection, parent: str, now: str, *, publish: bool = True) -> list[sqlite3.Row]:
    """One topological pass settles finished jobs and publishes only newly ready groups."""
    graph = conn.execute("SELECT * FROM graph_runs WHERE parent=?", (parent,)).fetchone()
    if not graph:
        return []
    records = conn.execute("SELECT * FROM graph_jobs WHERE parent=? ORDER BY ordinal", (parent,)).fetchall()
    position = conn.execute("SELECT COUNT(*) FROM group_attempts WHERE parent_id=?", (parent,)).fetchone()[0]
    nodes = [Node.decode(record["spec"]) for record in records]
    remaining = sum(max(1, len(node.groups)) for node, record in zip(nodes, records, strict=True)
                    if record["state"] == "waiting")
    states: dict[str, str] = {}
    failed: set[str] = set()
    outputs: dict[str, dict[str, str]] = {}
    for node, record in zip(nodes, records, strict=True):
        state = record["state"]
        reason = None
        inherited = bool(failed.intersection(node.needs))
        if state == "active":
            state = _result(conn, parent, node, now)
        elif state == "waiting":
            if graph["partial"]:
                context = Context(node, *json.loads(record["inputs"]))
            elif any(states[key] in ("waiting", "active") for key in node.needs):
                states[node.job] = state
                continue
            else:
                context = Context(node, {key: states[key] for key in node.needs},
                                  {key: outputs[key] for key in node.needs})
            remaining -= max(1, len(node.groups))
            if not graph["partial"] and not node.ready(states, inherited):
                state = "skipped"
            elif publish:
                # A bad last row cannot leave any of this producer's consumers queued.
                conn.execute("SAVEPOINT publish_job")
                try:
                    count = _publish(conn, graph, record, node, context, position, now,
                                     MAX_GROUPS - position - remaining)
                except WorkflowRefused as exc:
                    conn.execute("ROLLBACK TO publish_job")
                    state, reason = "failure", str(exc)
                else:
                    position += count
                    state = "active"
                finally:
                    conn.execute("RELEASE publish_job")
        if state != record["state"]:
            conn.execute(
                "UPDATE graph_jobs SET state=?,reason=?,ancestor_failed=? WHERE parent=? AND job=?",
                (state, reason, int(inherited), parent, node.job),
            )
        states[node.job] = state
        if state == "failure" or inherited:
            failed.add(node.job)
        outputs[node.job] = json.loads(record["outputs"]) if state == "success" else {}
    return conn.execute("SELECT * FROM graph_jobs WHERE parent=? ORDER BY ordinal", (parent,)).fetchall()


def context(db: Database, run: dict[str, Any]) -> Context:
    with db.connection() as conn:
        record = conn.execute(
            """SELECT j.* FROM graph_jobs j JOIN group_attempts a ON a.parent_id=j.parent AND a.job=j.job
               WHERE j.parent=? AND a.execution_id=? AND j.state='active'""",
            (run["plan_run_id"], run["id"]),
        ).fetchone()
    if not record or not record["inputs"]:
        raise WorkflowRefused("No active dependency record for this group.")
    return Context(Node.decode(record["spec"]), *json.loads(record["inputs"]))


def record_outputs(
    db: Database, run: dict[str, Any], outputs: dict[str, str], files: dict[str, str], *, remote: bool,
) -> None:
    from act_ci.db import utc_now_iso
    from act_ci.group_store import authorized

    with db.connection(write=True) as conn:
        if not authorized(conn, run["id"], utc_now_iso(), remote):
            raise WorkflowRefused("The workflow no longer permits publishing group outputs.")
        if not conn.execute(
            """SELECT 1 FROM runs WHERE id=? AND plan_run_id=? AND status='running' AND cancel_requested=0""",
            (run["id"], run["plan_run_id"]),
        ).fetchone():
            raise WorkflowRefused("The group is no longer active.")
        if outputs:
            changed = conn.execute(
                "UPDATE graph_jobs SET outputs=? WHERE parent=? AND job=? AND state='active'",
                (json.dumps(outputs), run["plan_run_id"], run["job_filter"]),
            )
            if changed.rowcount != 1:
                raise WorkflowRefused("The producer job is no longer active.")
        for name, digest in files.items():
            if not conn.execute(
                "UPDATE graph_files SET digest=? WHERE producer=? AND name=? AND digest IS NULL",
                (digest, run["id"], name),
            ).rowcount:
                raise WorkflowRefused("Unexpected artifact or duplicate producer.")


def job_states(conn: sqlite3.Connection, parent: str, *, github: bool = False) -> dict[str, str]:
    statuses = {"waiting": "queued", "active": "running", "success": "passed", "failure": "failed",
                "cancelled": "cancelled", "skipped": "skipped"}
    return {
        job: "blocked" if github and state == "skipped" and failed else statuses[state]
        for job, state, failed in conn.execute(
            "SELECT job,state,ancestor_failed FROM graph_jobs WHERE parent=? ORDER BY ordinal", (parent,),
        )
    }


def public_jobs(db: Database, parent: str, mask: Any) -> list[dict[str, Any]]:
    """Include jobs that have not produced any attempts yet. Exclude captured output data."""
    with db.connection() as conn:
        records = conn.execute(
            "SELECT job,state,reason,spec FROM graph_jobs WHERE parent=? ORDER BY ordinal", (parent,),
        ).fetchall()
    return [
        {"job": mask(job), "state": state, "reason": mask(reason) if reason else None,
         "needs": [mask(key) for key in Node.decode(spec).needs]}
        for job, state, reason, spec in records
    ]
