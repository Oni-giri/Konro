"""SQLite coordination for one public workflow run with isolated group attempts."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from act_ci import graph_store, group_timings, timing_store
from act_ci.group_plan import MAX_GROUPS, MAX_PARALLEL, VERSION, Group, Plan
from act_ci.workflow_yaml import WorkflowRefused

if TYPE_CHECKING:
    from act_ci.db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_policies (
    repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    workflow_path TEXT NOT NULL, parallel INTEGER NOT NULL, rentals INTEGER NOT NULL,
    updated_at TEXT NOT NULL, PRIMARY KEY(repo_id, workflow_path)
);
CREATE TABLE IF NOT EXISTS group_plans (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    version INTEGER NOT NULL, digest TEXT NOT NULL, deadline TEXT NOT NULL,
    repo_version TEXT NOT NULL, branch TEXT NOT NULL, parallel INTEGER NOT NULL, rentals INTEGER NOT NULL,
    timed_out INTEGER NOT NULL DEFAULT 0, last_claim TEXT
);
CREATE TABLE IF NOT EXISTS group_attempts (
    execution_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    parent_id TEXT NOT NULL REFERENCES group_plans(run_id) ON DELETE CASCADE,
    position INTEGER NOT NULL, attempt INTEGER NOT NULL,
    job TEXT NOT NULL, group_json TEXT NOT NULL, parallel INTEGER NOT NULL,
    ready_at TEXT NOT NULL, last_slot TEXT, started_act TEXT, rented INTEGER NOT NULL DEFAULT 0,
    UNIQUE (parent_id, position, attempt)
);
CREATE TABLE IF NOT EXISTS group_retries (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    source_id TEXT NOT NULL, digest TEXT NOT NULL,
    groups_json TEXT NOT NULL, attempt INTEGER NOT NULL
);
"""


def migrate(conn: sqlite3.Connection, now: str) -> None:
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=29").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if "plan_run_id" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}:
            conn.execute("ALTER TABLE runs ADD COLUMN plan_run_id TEXT REFERENCES runs(id) ON DELETE CASCADE")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_plan ON runs(plan_run_id, status)")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES(29,?)", (now,))


def set_policy(
    db: Database, repo_id: int, path: str, parallel: int, rentals: int, dependencies: bool = False, timing: str = "off",
) -> None:
    from act_ci.db import utc_now_iso
    from act_ci.github_workflows import clean_selection
    from act_ci.models import ValidationApiError

    selected = clean_selection(path)
    if not selected:
        raise ValidationApiError("Choose one workflow file.")
    path = selected
    if timing not in ("off", "order", "balance"):
        raise ValidationApiError("Choose off, order or balance for past timings.")
    if timing == "balance" and not dependencies:
        raise ValidationApiError("Enable dependency scheduling to delegate test grouping.")
    if not 0 <= parallel <= MAX_PARALLEL or not 0 <= rentals <= MAX_GROUPS or (not parallel and rentals):
        raise ValidationApiError("Check the maximum active groups and total rental starts.")
    with db.connection(write=True) as conn:
        if parallel:
            conn.execute(
                """INSERT INTO group_policies(repo_id,workflow_path,parallel,rentals,updated_at,dependencies,timing)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(repo_id,workflow_path) DO UPDATE SET
                   parallel=excluded.parallel,rentals=excluded.rentals,updated_at=excluded.updated_at,
                   dependencies=excluded.dependencies,timing=excluded.timing""",
                (repo_id, path, parallel, rentals, utc_now_iso(), int(dependencies), timing),
            )
        else:
            conn.execute("DELETE FROM group_policies WHERE repo_id=? AND workflow_path=?", (repo_id, path))


def policies(db: Database, repo_id: int) -> list[dict[str, Any]]:
    with db.connection() as conn:
        return [dict(row, dependencies=bool(row["dependencies"])) for row in conn.execute(
            "SELECT workflow_path, parallel, rentals, dependencies, timing FROM group_policies WHERE repo_id=? ORDER BY workflow_path",
            (repo_id,),
        )]


def enabled(db: Database, run: dict[str, Any]) -> bool:
    if not run["workflow_path"] or run["has_overlay"] or run["has_replacement_workflow"]:
        return False
    with db.connection() as conn:
        if conn.execute("SELECT 1 FROM group_retries WHERE run_id=?", (run["id"],)).fetchone():
            return True
        if run.get("job_filter"):
            return False
        return bool(conn.execute(
            "SELECT 1 FROM group_policies WHERE repo_id=? AND workflow_path=?",
            (run["repo_id"], run["workflow_path"]),
        ).fetchone())


def retry_branch(db: Database, run_id: str) -> str | None:
    with db.connection() as conn:
        row = conn.execute(
            """SELECT p.branch FROM group_retries gr JOIN group_plans p ON p.run_id=gr.source_id
               WHERE gr.run_id=?""", (run_id,)
        ).fetchone()
        return row[0] if row else None


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def freeze(
    db: Database, run_id: str, plan: Plan, repo: dict[str, Any], timeout: int,
    *, pr_origin: str | None, branch: str,
    capacity: timing_store.Capacity | None = None, inventory: group_timings.Inventory | None = None,
    checked_balance: bool = False,
) -> int:
    """Publish every child at once, after checkout and before any act invocation."""
    with db.connection(write=True) as conn:
        run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if run and run["cancel_requested"]:
            return 0
        if not run or run["status"] != "running" or not run["commit_sha"] or run["plan_run_id"]:
            raise WorkflowRefused("The workflow was cancelled or the revision was not pinned.")
        policy = conn.execute(
            """SELECT g.* FROM group_policies g JOIN repos p ON g.repo_id=p.id
               WHERE g.repo_id=? AND g.workflow_path=? AND p.updated_at=?""",
            (run["repo_id"], run["workflow_path"], repo["updated_at"]),
        ).fetchone()
        if not policy:
            raise WorkflowRefused("Parallel execution settings changed during checkout.")
        retry = conn.execute("SELECT * FROM group_retries WHERE run_id=?", (run_id,)).fetchone()
        groups = plan.groups
        attempt = 1
        if retry and not plan.graph:
            if conn.execute("SELECT 1 FROM graph_runs WHERE parent=?", (retry["source_id"],)).fetchone():
                raise WorkflowRefused("The original dependency plan is unavailable.")
            limits = {g.job: g.timeout_seconds for g in plan.groups}
            groups = tuple(
                Group.from_saved(g, pinned_limit=limits.get(g["job"])) for g in json.loads(retry["groups_json"])
            )
            attempt = retry["attempt"]
            if (
                retry["digest"] != plan.digest or len(set(groups)) != len(groups)
                or any(
                    plan.groups.count(g) != 1 or (run["job_filter"] and g.job != run["job_filter"])
                    for g in groups
                )
            ):
                raise WorkflowRefused("The original test groups are unavailable. Retry the full workflow.")
        if not 1 <= len(groups) <= MAX_GROUPS:
            raise WorkflowRefused("The original workflow cannot be split into test groups.")
        deadline = _iso(datetime.fromisoformat(run["started_at"]) + timedelta(seconds=timeout))
        conn.execute(
            """INSERT INTO group_plans(run_id,version,digest,deadline,repo_version,branch,parallel,rentals)
               VALUES (?,?,?,?,?,?,?,?)""",
            (run_id, VERSION, plan.digest, deadline, repo["updated_at"], branch, policy["parallel"], policy["rentals"]),
        )
        conn.execute("UPDATE runs SET skip_reuse=1 WHERE id=?", (run_id,))
        if policy["timing"] == "balance" and not (checked_balance or inventory):
            raise WorkflowRefused("The timing policy changed during checkout.")
        timing_store.freeze(conn, run, plan, policy, repo, retry, capacity, inventory)
        if policy["timing"] != "off":
            from act_ci.db import utc_now_iso

            timing_store.forecast(conn, run, plan, utc_now_iso())
        if plan.graph:
            from act_ci.branch_secrets import default_branch_only_keys

            if not policy["dependencies"]:
                raise WorkflowRefused("Dependency scheduling was disabled during checkout.")
            return graph_store.start(conn, run, plan, pr_origin, retry,
                                     local_only=bool(default_branch_only_keys(repo)))
        for position, group in enumerate(groups, 1):
            insert_group(conn, run_id, group, position, attempt, pr_origin, run["created_at"])
        return len(groups)


def insert_group(
    conn: sqlite3.Connection, run_id: str, group: Group, position: int, attempt: int,
    pr_origin: str | None, ready_at: str,
) -> str:
    # Private execution rows give the scheduler, measurements and lease
    # ledger independent keys. Only the parent posts statuses or alerts.
    execution = "kg_" + uuid.uuid4().hex
    conn.execute(
        """INSERT INTO runs(id,plan_run_id,repo_id,repo_name,requested_ref,commit_sha,workflow_path,
               event_name,is_private,encrypted_payload,status,triggered_by,job_filter,skip_reuse,
               created_at,token_id,push_branch,push_default_branch,pr_origin_run_id)
           SELECT ?,id,repo_id,repo_name,commit_sha,commit_sha,workflow_path,
               event_name,1,encrypted_payload,'queued',triggered_by,?,1,
               ?,token_id,push_branch,push_default_branch,? FROM runs WHERE id=?""",
        (execution, group.job, ready_at, pr_origin, run_id),
    )
    conn.execute(
        """INSERT INTO run_resources(run_id,requested_ram_mb,requested_cpus,ram_limit_source,
               cpu_limit_source,allow_dind,updated_at)
           SELECT ?,requested_ram_mb,requested_cpus,ram_limit_source,cpu_limit_source,allow_dind,updated_at
           FROM run_resources WHERE run_id=?""", (execution, run_id)
    )
    conn.execute(
        """INSERT INTO group_attempts(execution_id,parent_id,position,attempt,job,group_json,
               parallel,ready_at) VALUES(?,?,?,?,?,?,?,?)""",
        (execution, run_id, position, attempt, group.job, json.dumps(asdict(group)),
         group.parallel, ready_at),
    )
    timing_store.register(conn, run_id, execution, group, ready_at)
    return execution


def may_claim(conn: sqlite3.Connection, row: sqlite3.Row, now: str, *, remote: bool) -> bool:
    """Called under the same BEGIN IMMEDIATE as the slot and provider reservation."""
    parent = row["plan_run_id"]
    if not parent:
        if remote and row["workflow_path"] and not row["has_overlay"] and not row["has_replacement_workflow"]:
            # Planning is a local checkout, never an implicit rental.
            if row["job_filter"]:
                return not conn.execute("SELECT 1 FROM group_retries WHERE run_id=?", (row["id"],)).fetchone()
            return not conn.execute(
                "SELECT 1 FROM group_policies WHERE repo_id=? AND workflow_path=?",
                (row["repo_id"], row["workflow_path"]),
            ).fetchone()
        return True
    policy = conn.execute(
        """SELECT MIN(p.parallel, cfg.parallel) AS capacity, MIN(p.rentals, cfg.rentals) AS starts,
                  a.parallel AS job_capacity, a.ready_at, g.local_only, cfg.dependencies
             FROM group_plans p JOIN runs r ON r.id=p.run_id
             JOIN group_attempts a ON a.parent_id=p.run_id
             JOIN repos rp ON rp.id=r.repo_id AND p.repo_version=rp.updated_at
             JOIN group_policies cfg ON cfg.repo_id=r.repo_id AND cfg.workflow_path=r.workflow_path
             LEFT JOIN run_resources rr ON rr.run_id=p.run_id
             LEFT JOIN graph_runs g ON g.parent=p.run_id
             LEFT JOIN timing_plans tp ON tp.parent=p.run_id
            WHERE (tp.job IS NULL OR tp.job='' OR cfg.timing='balance') AND a.execution_id=? AND p.deadline>? AND p.version=?
              AND r.status='running' AND r.cancel_requested=0 AND COALESCE(rr.reservation_active,0)=0""",
        (row["id"], now, VERSION),
    ).fetchone()
    if not policy or policy["ready_at"] > now or timing_store.locked(conn, row["id"]):
        return False
    if policy["local_only"] is not None and (not policy["dependencies"] or (remote and policy["local_only"])):
        return False
    usage = conn.execute(
        """SELECT SUM(a.rented) AS rented, SUM(r.status='running') AS active,
                  SUM(r.status='running' AND a.job=?) AS same_job
           FROM group_attempts a JOIN runs r ON r.id=a.execution_id WHERE a.parent_id=?""",
        (row["job_filter"], parent),
    ).fetchone()
    return (
        usage["active"] < policy["capacity"]
        and usage["same_job"] < policy["job_capacity"]
        and (not remote or usage["rented"] < policy["starts"])
    )


def record_claim(
    conn: sqlite3.Connection, row: sqlite3.Row, now: str, slot: str, *, remote: bool,
) -> None:
    if row["plan_run_id"]:
        conn.execute(
            "UPDATE group_attempts SET last_slot=?, rented=rented+? WHERE execution_id=?",
            (slot, int(remote), row["id"]),
        )
        conn.execute("UPDATE group_plans SET last_claim=? WHERE run_id=?", (now, row["plan_run_id"]))


@dataclass(frozen=True)
class Execution:
    group: Group
    digest: str
    deadline: datetime
    repo_version: str
    branch: str
    position: int
    attempt: int


def execution(db: Database, run: dict[str, Any]) -> Execution | None:
    if not run.get("plan_run_id"):
        return None
    with db.connection() as conn:
        row = conn.execute(
            """SELECT a.*,p.digest,p.deadline,p.repo_version,p.branch FROM group_attempts a
               JOIN group_plans p ON p.run_id=a.parent_id
               WHERE a.execution_id=? AND a.parent_id=? AND p.version=?""",
            (run["id"], run["plan_run_id"], VERSION),
        ).fetchone()
    if not row:
        raise WorkflowRefused("Missing or unsupported test group plan.")
    return Execution(
        Group(**json.loads(row["group_json"])), row["digest"], datetime.fromisoformat(row["deadline"]),
        row["repo_version"], row["branch"], row["position"], row["attempt"],
    )


def authorized(conn: sqlite3.Connection, run_id: str, now: str, remote: bool) -> bool:
    row = conn.execute(
        """SELECT p.rentals, cfg.rentals AS current_limit, g.local_only,
                  (SELECT SUM(rented) FROM group_attempts WHERE parent_id=p.run_id) AS starts
           FROM group_attempts a JOIN group_plans p ON p.run_id=a.parent_id
           JOIN runs parent ON parent.id=p.run_id JOIN runs child ON child.id=a.execution_id
           JOIN group_policies cfg ON cfg.repo_id=parent.repo_id AND cfg.workflow_path=parent.workflow_path
           JOIN repos rp ON rp.id=parent.repo_id
           LEFT JOIN graph_runs g ON g.parent=p.run_id
           LEFT JOIN timing_plans tp ON tp.parent=p.run_id
           WHERE (tp.job IS NULL OR tp.job='' OR cfg.timing='balance')
             AND (g.parent IS NULL OR cfg.dependencies=1) AND a.execution_id=? AND p.version=? AND p.deadline>? AND p.repo_version=rp.updated_at
             AND parent.status='running' AND parent.cancel_requested=0
             AND child.status='running' AND child.cancel_requested=0 AND child.commit_sha=parent.commit_sha""",
        (run_id, VERSION, now),
    ).fetchone()
    return bool(row and (not remote or (
        not row["local_only"] and 0 < row["starts"] <= min(row["rentals"], row["current_limit"])
    )))


def before_execution(db: Database, run_id: str, *, remote: bool, starting: bool) -> bool:
    from act_ci.db import utc_now_iso

    with db.connection(write=starting) as conn:
        now = utc_now_iso()
        if not authorized(conn, run_id, now, remote):
            return False
        return not starting or conn.execute(
            "UPDATE group_attempts SET started_act=? WHERE execution_id=? AND started_act IS NULL",
            (now, run_id),
        ).rowcount == 1


def active_children(db: Database, parent: str) -> set[str]:
    with db.connection() as conn:
        return {r[0] for r in conn.execute(
            "SELECT id FROM runs WHERE plan_run_id=? AND status='running'", (parent,)
        )}


def reconcile(db: Database, now: str | None = None) -> list[dict[str, Any]]:
    """Stop claims on cancel, timeout or opt-out and settle each parent exactly once."""
    from act_ci.db import utc_now_iso

    now = now or utc_now_iso()
    finished: list[dict[str, Any]] = []
    with db.connection(write=True) as conn:
        parents = conn.execute(
            """SELECT r.id, r.cancel_requested, p.deadline, p.timed_out, p.version, cfg.parallel,
                      p.repo_version=rp.updated_at AS current_repo, g.parent AS graph, cfg.dependencies,
                      tp.job AS delegated, cfg.timing
               FROM runs r JOIN group_plans p ON p.run_id=r.id JOIN repos rp ON rp.id=r.repo_id
               LEFT JOIN graph_runs g ON g.parent=p.run_id
               LEFT JOIN timing_plans tp ON tp.parent=p.run_id
               LEFT JOIN group_policies cfg ON cfg.repo_id=r.repo_id AND cfg.workflow_path=r.workflow_path
               WHERE r.status='running'"""
        ).fetchall()
        for row in parents:
            parent = row["id"]
            active = bool(conn.execute(
                "SELECT 1 FROM runs WHERE plan_run_id=? AND status IN ('queued','running') LIMIT 1", (parent,)
            ).fetchone())
            if row["graph"]:
                if not active and not row["cancel_requested"]:
                    # Settle the completed frontier and any conditional skips before
                    # applying a policy change or deadline to still-unfinished work.
                    graph_store.advance(conn, parent, now, publish=False)
                active = active or bool(conn.execute(
                    "SELECT 1 FROM graph_jobs WHERE parent=? AND state='waiting'", (parent,)
                ).fetchone())
            expired = row["timed_out"] or (active and now >= row["deadline"] and not row["cancel_requested"])
            disabled = active and (
                not row["parallel"] or row["version"] != VERSION or not row["current_repo"]
                or (row["graph"] and not row["dependencies"])
                or (row["delegated"] and row["timing"] != "balance")
            )
            nodes = []
            if row["cancel_requested"] or expired or disabled:
                if row["graph"]:
                    stop_reason = None
                    if disabled and not row["cancel_requested"] and not expired:
                        stop_reason = "Parallel execution was disabled or the plan is unsupported."
                    conn.execute(
                        """UPDATE graph_jobs SET state='cancelled',reason=COALESCE(reason,?)
                           WHERE parent=? AND state IN ('waiting','active')""",
                        (stop_reason, parent),
                    )
                if expired:
                    conn.execute("UPDATE group_plans SET timed_out=1 WHERE run_id=?", (parent,))
                conn.execute(
                    """UPDATE runs SET cancel_requested=1,
                           status=CASE WHEN status='queued' THEN 'cancelled' ELSE status END,
                           finished_at=CASE WHEN status='queued' THEN ? ELSE finished_at END
                       WHERE plan_run_id=? AND status IN ('queued','running')""", (now, parent)
                )
            elif row["graph"]:
                nodes = graph_store.advance(conn, parent, now)
            states = [r[0] for r in conn.execute("SELECT status FROM runs WHERE plan_run_id=?", (parent,))]
            if "running" in states or "queued" in states:
                continue
            if expired:
                status, reason = "timed_out", "The shared test group deadline expired."
            elif "timed_out" in states:
                status, reason = "timed_out", "One or more test groups timed out."
            elif row["cancel_requested"]:
                status, reason = "cancelled", "Test groups cancelled."
            elif disabled:
                status, reason = "failed", "Parallel execution was disabled or the plan is unsupported."
            elif nodes:
                first_error = next((node["reason"] for node in nodes if node["reason"]), None)
                if not states or any(node["state"] not in ("success", "skipped") for node in nodes):
                    status, reason = "failed", first_error or "One or more dependent jobs failed."
                else:
                    status, reason = "passed", None
            elif not states or any(s != "passed" for s in states):
                status, reason = "failed", "One or more test groups failed or did not finish."
            else:
                status, reason = "passed", None
            conn.execute(
                """UPDATE run_steps SET status=?, finished_at=COALESCE(finished_at,?)
                   WHERE run_id=? AND status='running'""",
                ("passed" if status == "passed" else "cancelled", now, parent),
            )
            terminal = conn.execute(
                """UPDATE runs SET status=?, exit_code=?, finished_at=?, error_message=COALESCE(error_message,?)
                   WHERE id=? AND status='running' RETURNING *""",
                (status, int(status != "passed"), now, reason, parent),
            ).fetchone()
            if terminal:
                finished.append(dict(terminal))
    db._notify_run_changed(row["id"] for row in finished)
    return finished


def job_states(db: Database, run_id: str, *, github: bool = False) -> dict[str, str]:
    """Combine sibling states before emitting job contexts or choosing failed jobs."""
    with db.connection() as conn:
        if states := graph_store.job_states(conn, run_id, github=github):
            return states
        rows = conn.execute(
            """SELECT a.job,r.status FROM group_attempts a JOIN runs r ON r.id=a.execution_id
               WHERE a.parent_id=? ORDER BY a.position""", (run_id,)
        ).fetchall()
    states: dict[str, set[str]] = {}
    for job, state in rows:
        states.setdefault(job, set()).add(state)
    return {
        job: next((s for s in ("running", "queued", "timed_out", "failed", "cancelled") if s in found), "passed")
        for job, found in states.items()
    }


def copy_retry(
    conn: sqlite3.Connection, original: str, new_id: str, job: str | None, *, failed_only: bool,
) -> None:
    """A repeat retains its original branch and groups, even on a retry of a partial."""
    rows = conn.execute(
        """SELECT a.group_json, a.attempt, p.digest, r.status
           FROM group_attempts a JOIN runs r ON r.id=a.execution_id
           JOIN group_plans p ON p.run_id=a.parent_id
           WHERE a.parent_id=? AND (? IS NULL OR a.job=?) ORDER BY a.position""",
        (original, job, job),
    ).fetchall()
    if not rows and conn.execute("SELECT 1 FROM graph_runs WHERE parent=?", (original,)).fetchone():
        from act_ci.models import ValidationApiError
        raise ValidationApiError("This job never became ready. Repeat the full workflow.")
    if rows:
        groups = [json.loads(row["group_json"]) for row in rows if not failed_only or row["status"] != "passed"]
        if not groups:
            groups = [json.loads(row["group_json"]) for row in rows]
        conn.execute(
            "INSERT INTO group_retries VALUES(?,?,?,?,?)",
            (new_id, original, rows[0]["digest"], json.dumps(groups), rows[0]["attempt"] + 1),
        )
    else:
        conn.execute(
            """INSERT INTO group_retries SELECT ?,source_id,digest,groups_json,attempt+1
               FROM group_retries WHERE run_id=?""", (new_id, original)
        )


def public_groups(db: Database, run_id: str, mask: Any) -> list[dict[str, Any]]:
    """One bounded query on the detail page. Never return credentials or machine IDs."""
    from act_ci.service import compute_duration_seconds

    with db.connection() as conn:
        rows = conn.execute(
            """SELECT a.*,r.status,r.started_at,r.finished_at,r.error_message,rr.peak_ram_bytes,
                      (SELECT COUNT(*) FROM run_artifacts WHERE run_id=a.execution_id) AS artifacts
               FROM group_attempts a JOIN runs r ON r.id=a.execution_id
               LEFT JOIN run_resources rr ON rr.run_id=r.id
               WHERE a.parent_id=? ORDER BY a.position,a.attempt""", (run_id,)
        ).fetchall()
    result = []
    for row in rows:
        group = Group(**json.loads(row["group_json"]))
        result.append(dict(
            position=row["position"], attempt=row["attempt"], job=mask(group.job),
            index=group.index, total=group.total, axis=mask(group.axis), value=mask(group.value),
            matrix={mask(k): mask(v) for k, v in group.values().items()},
            status=row["status"], slot=row["last_slot"],
            queued_at=row["ready_at"], started_at=row["started_at"], finished_at=row["finished_at"],
            queue_seconds=compute_duration_seconds(row["ready_at"], row["started_at"]),
            setup_seconds=compute_duration_seconds(row["started_at"], row["started_act"]),
            execution_seconds=compute_duration_seconds(row["started_act"], row["finished_at"]),
            peak_ram_bytes=row["peak_ram_bytes"], artifacts=row["artifacts"],
            error_message=mask(row["error_message"]) if row["error_message"] else None,
        ))
    return result
