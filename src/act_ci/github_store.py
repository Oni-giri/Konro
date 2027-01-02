"""SQLite access for the GitHub integration tables (created by migration 14 in db.py)."""

from __future__ import annotations

import re
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from act_ci.db import Database, utc_now_iso

SETTINGS_DEFAULTS: dict[str, Any] = {
    "encrypted_read_token": "",
    "encrypted_status_token": "",
    "webhook_enabled": 0,
    "encrypted_webhook_secret": "",
    "public_base_url": "",
}
REPO_SETTINGS_DEFAULTS: dict[str, Any] = {
    "pr_auto_run": 0,
    "pr_baseline_done": 0,
    "post_statuses": 0,
    "statuses_since": None,
    "push_auto_run": 0,
    "push_branches": "",
    "pr_workflow": "",
    "test_merge": 0,
    "push_workflow": "",
    "post_job_statuses": 0,
    "job_statuses_since": None,
}
DELIVERY_RETENTION_DAYS = 7


def _iso_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )


# ---- Global settings ----


def get_settings(db: Database) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM github_settings WHERE id = 1").fetchone()
    return {**SETTINGS_DEFAULTS, **(dict(row) if row else {})}


def update_settings(db: Database, **fields: Any) -> dict[str, Any]:
    unknown = set(fields) - set(SETTINGS_DEFAULTS)
    if unknown:
        raise ValueError(f"Unknown GitHub settings: {sorted(unknown)}")
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO github_settings (id, updated_at) VALUES (1, ?)", (now,)
        )
        for key, value in fields.items():
            conn.execute(
                f"UPDATE github_settings SET {key} = ?, updated_at = ? WHERE id = 1",
                (value, now),
            )
    return get_settings(db)


# ---- Per-repository settings ----


def get_repo_settings(db: Database, repo_id: int) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT * FROM github_repo_settings WHERE repo_id = ?", (repo_id,)
        ).fetchone()
    return {**REPO_SETTINGS_DEFAULTS, "repo_id": repo_id, **(dict(row) if row else {})}


def list_repo_settings(db: Database) -> dict[int, dict[str, Any]]:
    with db.connection() as conn:
        rows = conn.execute("SELECT * FROM github_repo_settings").fetchall()
    return {int(r["repo_id"]): dict(r) for r in rows}


def set_repo_settings(
    db: Database,
    repo_id: int,
    *,
    pr_auto_run: bool | None = None,
    post_statuses: bool | None = None,
    push_auto_run: bool | None = None,
    push_branches: str | None = None,
    pr_workflow: str | None = None,
    test_merge: bool | None = None,
    push_workflow: str | None = None,
    post_job_statuses: bool | None = None,
) -> dict[str, Any]:
    """Merge a partial save inside the same transaction that sets each opt-in time."""
    with db.connection(write=True) as conn:
        now = utc_now_iso()
        old = conn.execute(
            "SELECT * FROM github_repo_settings WHERE repo_id = ?", (repo_id,)
        ).fetchone() or REPO_SETTINGS_DEFAULTS
        if pr_auto_run is None:
            pr_auto_run = bool(old["pr_auto_run"])
        if post_statuses is None:
            post_statuses = bool(old["post_statuses"])
        if push_auto_run is None:
            push_auto_run = bool(old["push_auto_run"])
        if push_branches is None:
            push_branches = old["push_branches"]
        if test_merge is None:
            test_merge = bool(old["test_merge"])
        if pr_workflow is None:
            pr_workflow = old["pr_workflow"]
        if push_workflow is None:
            push_workflow = old["push_workflow"]
        if post_job_statuses is None:
            post_job_statuses = bool(old["post_job_statuses"])
        if not (test_merge and pr_auto_run) or pr_workflow != old["pr_workflow"]:
            from act_ci.github_merge import retire

            retire(conn, repo_id, now)
        if test_merge and not old["test_merge"]:
            # An approval for a head must never authorize its proposed merge.
            conn.execute(
                """UPDATE github_pr_commits SET state='superseded',updated_at=?
                    WHERE mode='head' AND state='awaiting_approval' AND repo_id=?""", (now, repo_id)
            )
        # Turning auto-runs on (again) records the PRs already open without running them.
        baseline_done = int(old["pr_baseline_done"]) if old["pr_auto_run"] and pr_auto_run else 0
        # Statuses are only posted for runs created after they were turned on.
        statuses_since = (old["statuses_since"] or now) if post_statuses else None
        job_statuses_since = (old["job_statuses_since"] or now) if post_job_statuses else None
        conn.execute(
            """
            INSERT INTO github_repo_settings
                (repo_id, pr_auto_run, pr_baseline_done, post_statuses, statuses_since, updated_at,
                 push_auto_run, push_branches, pr_workflow, push_workflow,
                 post_job_statuses, job_statuses_since, test_merge)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_id) DO UPDATE SET
                pr_auto_run = excluded.pr_auto_run,
                pr_baseline_done = excluded.pr_baseline_done,
                post_statuses = excluded.post_statuses,
                statuses_since = excluded.statuses_since,
                push_auto_run = excluded.push_auto_run,
                push_branches = excluded.push_branches,
                pr_workflow = excluded.pr_workflow,
                test_merge = excluded.test_merge,
                push_workflow = excluded.push_workflow,
                post_job_statuses = excluded.post_job_statuses,
                job_statuses_since = excluded.job_statuses_since,
                updated_at = excluded.updated_at
            """,
            (
                repo_id,
                1 if pr_auto_run else 0,
                baseline_done,
                1 if post_statuses else 0,
                statuses_since,
                now,
                int(push_auto_run),
                push_branches,
                pr_workflow,
                push_workflow,
                int(post_job_statuses),
                job_statuses_since,
                int(test_merge),
            ),
        )
    return get_repo_settings(db, repo_id)


def list_auto_run_repos(db: Database) -> list[dict[str, Any]]:
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.*, s.pr_baseline_done AS pr_baseline_done, s.pr_workflow, s.test_merge
            FROM repos r
            JOIN github_repo_settings s ON s.repo_id = r.id
            WHERE s.pr_auto_run = 1
            ORDER BY r.name ASC
            """
        ).fetchall()
    return [dict(r) for r in rows]


_PUSH_REPOS = """
    SELECT r.id, r.name, r.git_url, r.default_branch, r.cancel_outdated_branches, s.push_branches, s.push_workflow
    FROM repos r JOIN github_repo_settings s ON s.repo_id = r.id
    JOIN github_settings g ON g.id = 1
    WHERE s.push_auto_run = 1 AND g.webhook_enabled = 1 AND g.encrypted_webhook_secret != ''
"""


def list_push_repos(db: Database) -> list[dict[str, Any]]:
    with db.connection() as conn:
        return [dict(row) for row in conn.execute(_PUSH_REPOS + " ORDER BY r.name")]


def push_settings_unchanged(conn: sqlite3.Connection, repo: dict[str, Any]) -> bool:
    """Recheck the opt-in, repository identity and branch rules inside the queue transaction."""
    row = conn.execute(_PUSH_REPOS + " AND r.id = ?", (repo["id"],)).fetchone()
    return row is not None and dict(row) == repo


def claim_pr_workflow(
    conn: sqlite3.Connection, repo: dict[str, Any], selection: str, *, approved: bool, merge: bool
) -> bool:
    row = conn.execute(
        """SELECT r.git_url, r.name, s.pr_auto_run, s.test_merge, COALESCE(s.pr_workflow, '') AS pr_workflow
           FROM repos r LEFT JOIN github_repo_settings s ON s.repo_id = r.id WHERE r.id = ?""",
        (repo["id"],),
    ).fetchone()
    return bool(
        row and row["git_url"] == repo["git_url"] and row["name"] == repo["name"]
        and row["pr_workflow"] == selection and bool(row["test_merge"]) == merge
        and (not merge or row["pr_auto_run"])
        # Auto-run listings always include pr_workflow. Older callers that
        # queue an explicit commit directly need no GitHub settings row.
        and (approved or "pr_workflow" not in repo or row["pr_auto_run"])
    )


def audit_workflow(conn: sqlite3.Connection, run: dict[str, Any], actor: str) -> None:
    if run.get("workflow_path"):
        conn.execute(
            """INSERT INTO audit_logs(created_at,source,token_name,role,action,repo_name,run_id,result)
               VALUES(?, 'api', ?, 'operator', 'github.workflow', ?, ?, ?)""",
            (utc_now_iso(), actor, run["repo_name"], run["id"], run["workflow_path"]),
        )


def mark_baseline_done(db: Database, repo_id: int) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE github_repo_settings SET pr_baseline_done = 1 WHERE repo_id = ? AND pr_auto_run = 1",
            (repo_id,),
        )


# ---- PR head commits ----


def pr_commit_exists(db: Database, repo_id: int, pr_number: int, head_sha: str) -> bool:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND pr_number = ? AND head_sha = ? AND mode = 'head'",
            (repo_id, pr_number, head_sha),
        ).fetchone()
    return row is not None


def pr_was_fork(db: Database, repo_id: int, pr_number: int) -> bool:
    """Once a PR has been seen as coming from a fork, it always counts as one."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND pr_number = ? AND is_fork = 1 LIMIT 1",
            (repo_id, pr_number),
        ).fetchone()
    return row is not None


_HEX_REF_RE = re.compile(r"[0-9a-f]{7,64}")
_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")  # a whole SHA-1 or SHA-256
# pull/<n> anywhere in a ref, such as refs/pull/9/head or refs/remotes/origin/pull/9/merge.
_PULL_REF_RE = re.compile(r"(?:^|/)pull/([0-9]+)(?:/|$)")


def is_fork_head_sha(db: Database, repo_id: int, commit_sha: str) -> bool:
    """True if ``commit_sha`` is a fork pull request commit Konro has seen for this repo."""
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND is_fork = 1 "
            "AND (lower(head_sha) = ? OR merge_sha = ?) LIMIT 1",
            (repo_id, commit_sha.strip().lower(), commit_sha.strip().lower()),
        ).fetchone()
    return row is not None


def fork_ref_reason(db: Database, repo_id: int, ref: str) -> str | None:
    """Why a run asked for by hand can't use ``ref``, or None.

    Fork pull request code only runs through the approval flow (ACT-3), which links the run to
    the approved commit so the runner treats it as untrusted. A run asked for by hand isn't
    linked, so it would get secrets. This refuses the fork commits Konro knows (by SHA or SHA
    prefix) and GitHub's pull request refs, which fetch fork code from the base repository.
    """
    text = ref.strip()
    lowered = text.lower()
    if _HEX_REF_RE.fullmatch(lowered):
        with db.connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM github_pr_commits WHERE repo_id = ? AND is_fork = 1 "
                "AND (substr(lower(head_sha), 1, ?) = ? OR substr(merge_sha, 1, ?) = ?) LIMIT 1",
                (repo_id, len(lowered), lowered, len(lowered), lowered),
            ).fetchone()
        if row is not None:
            return "That commit is from a fork pull request"
    pull = _PULL_REF_RE.search(text.lstrip("+"))
    if pull:
        settings = get_repo_settings(db, repo_id)
        if settings.get("pr_auto_run") or pr_was_fork(db, repo_id, int(pull.group(1))):
            return "Pull request refs may hold fork code"
    return None


def insert_pr_commit(
    conn: sqlite3.Connection,
    *,
    repo_id: int,
    pr_number: int,
    head_sha: str,
    head_ref: str,
    base_ref: str,
    head_repo: str,
    is_fork: bool,
    state: str,
    source: str,
    run_id: str | None = None,
    ignore_duplicate: bool = False,
    base_sha: str = "",
) -> bool:
    """Insert a PR commit row on an open write connection. Returns False for a duplicate
    when ``ignore_duplicate`` is set; otherwise a duplicate raises ``sqlite3.IntegrityError``."""
    now = utc_now_iso()
    verb = "INSERT OR IGNORE" if ignore_duplicate else "INSERT"
    cur = conn.execute(
        f"""
        {verb} INTO github_pr_commits (
            repo_id, pr_number, head_sha, head_ref, base_ref, head_repo, is_fork,
            state, run_id, source, created_at, updated_at, base_sha
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            repo_id,
            pr_number,
            head_sha,
            head_ref,
            base_ref,
            head_repo,
            1 if is_fork else 0,
            state,
            run_id,
            source,
            now,
            now,
            base_sha,
        ),
    )
    return cur.rowcount == 1


def add_pr_commit(db: Database, **kwargs: Any) -> bool:
    with db.connection(write=True) as conn:
        return insert_pr_commit(conn, ignore_duplicate=True, **kwargs)


def supersede_older_commits(db: Database, repo_id: int, pr_number: int, head_sha: str) -> int:
    """A new head commit means older commits of the PR can no longer be approved."""
    with db.connection(write=True) as conn:
        cur = conn.execute(
            """
            UPDATE github_pr_commits SET state = 'superseded', updated_at = ?
            WHERE repo_id = ? AND pr_number = ? AND head_sha != ? AND state = 'awaiting_approval'
            """,
            (utc_now_iso(), repo_id, pr_number, head_sha),
        )
        return cur.rowcount


def close_prs(db: Database, repo_id: int, *, keep_open: Iterable[int] | None = None,
              pr_number: int | None = None) -> int:
    """Mark commits waiting for approval as closed, for one PR or for every PR not still open."""
    now = utc_now_iso()
    with db.connection(write=True) as conn:
        if pr_number is not None:
            cur = conn.execute(
                """
                UPDATE github_pr_commits SET state = 'closed', updated_at = ?
                WHERE repo_id = ? AND pr_number = ? AND state = 'awaiting_approval'
                """,
                (now, repo_id, pr_number),
            )
            return cur.rowcount
        open_numbers = sorted(set(keep_open or ()))
        still_open = (
            f"AND pr_number NOT IN ({','.join('?' for _ in open_numbers)})" if open_numbers else ""
        )
        cur = conn.execute(
            f"""
            UPDATE github_pr_commits SET state = 'closed', updated_at = ?
            WHERE repo_id = ? AND state = 'awaiting_approval' {still_open}
            """,
            (now, repo_id, *open_numbers),
        )
        return cur.rowcount


def get_pr_commit(db: Database, commit_id: int) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM github_pr_commits WHERE id = ?", (commit_id,)).fetchone()
    return dict(row) if row else None


def pr_revisions_for_runs(db: Database, rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    ids = [r.get("pr_origin_run_id") or r["id"] for r in rows if r.get("event_name") == "pull_request"]
    if not ids:
        return {}
    with db.connection() as conn:
        return {
            row["run_id"]: dict(row) for row in conn.execute(
                f"SELECT * FROM github_pr_commits WHERE run_id IN ({','.join('?' * len(ids))})",
                ids,
            )
        }


def pr_commit_for_run(db: Database, run_id: str) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute(
            """SELECT * FROM github_pr_commits
               WHERE run_id = COALESCE((SELECT pr_origin_run_id FROM runs WHERE id = ?), ?)""",
            (run_id, run_id),
        ).fetchone()
    return dict(row) if row else None


def pr_commit_for_run_or_original(db: Database, run_id: str) -> dict[str, Any] | None:
    """The pull request commit of a run, or of the run it reruns failed jobs of (ACT-37).

    A rerun of failed jobs runs the same commit with the same trust as the original: a rerun
    of a fork pull request run stays untrusted, and a pull request run keeps its event.
    """
    seen: set[str] = set()
    current: str | None = run_id
    while current and current not in seen:
        seen.add(current)
        commit = pr_commit_for_run(db, current)
        if commit is not None:
            return commit
        with db.connection() as conn:
            row = conn.execute(
                "SELECT rerun_of_run_id FROM runs WHERE id = ?", (current,)
            ).fetchone()
        current = row["rerun_of_run_id"] if row else None
    return None


def list_pr_commits(
    db: Database, *, states: tuple[str, ...] | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    clauses = ""
    params: list[Any] = []
    if states:
        clauses = f"WHERE c.state IN ({','.join('?' for _ in states)})"
        params.extend(states)
    params.append(max(1, min(limit, 500)))
    with db.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, r.name AS repo_name
            FROM github_pr_commits c JOIN repos r ON r.id = c.repo_id
            {clauses}
            ORDER BY c.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [dict(r) for r in rows]


# ---- Webhook deliveries ----


def delivery_seen(db: Database, delivery_id: str) -> bool:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM github_webhook_deliveries WHERE delivery_id = ?", (delivery_id,)
        ).fetchone()
    return row is not None


def record_delivery(
    db: Database, delivery_id: str, *, connection: sqlite3.Connection | None = None
) -> bool:
    """Claim a delivery, returning False if another request already handled it."""
    with (
        nullcontext(connection) if connection is not None else db.connection(write=True)
    ) as conn:
        conn.execute(
            "DELETE FROM github_webhook_deliveries WHERE received_at < ?",
            (_iso_ago(DELIVERY_RETENTION_DAYS),),
        )
        cur = conn.execute(
            "INSERT OR IGNORE INTO github_webhook_deliveries (delivery_id, received_at) VALUES (?, ?)",
            (delivery_id, utc_now_iso()),
        )
        return cur.rowcount == 1


# ---- Commit statuses ----


STATUS_WINDOW_DAYS = 7
_REPORT_RUN = """
    s.post_statuses = 1 AND r.created_at >= s.statuses_since AND COALESCE(cs.done, 0) = 0
"""
_REPORT_JOBS = """
    s.post_job_statuses = 1 AND r.created_at >= s.job_statuses_since AND r.job_statuses_done = 0
    AND (r.status != 'queued' OR (
        (r.commit_sha IS NOT NULL OR p.head_sha IS NOT NULL OR r.rerun_of_run_id IS NOT NULL)
        AND (r.job_filter IS NOT NULL OR EXISTS (SELECT 1 FROM run_steps WHERE run_id = r.id))
    ))
"""
_STATUS_COLUMNS = f"""
    r.id, r.repo_id, r.status, r.commit_sha, r.workflow_path, r.job_filter, r.created_at,
    r.started_at, r.finished_at, r.exit_code, r.replaced_by_run_id,
    p.head_sha AS pr_head_sha, p.pr_number AS pr_number, p.mode AS pr_mode,
    p.merge_sha AS pr_merge_sha, p.state AS pr_state, p.base_repo AS pr_base_repo,
    cs.posted_state AS posted_state, cs.attempts AS attempts,
    cs.next_attempt_at AS next_attempt_at, cs.context AS cs_context,
    cs.commit_sha AS cs_commit_sha, r.rerun_of_run_id AS rerun_of_run_id,
    r.requested_ref AS requested_ref, r.reused_from_run_id,
    (r.job_filter IS NOT NULL AND EXISTS(SELECT 1 FROM group_retries gr WHERE gr.run_id=r.id)) AS group_retry,
    ({_REPORT_RUN}) AS report_run, ({_REPORT_JOBS}) AS report_jobs
"""
_STATUS_FILTER = f"""
    r.is_private = 0 AND r.has_overlay = 0 AND r.has_replacement_workflow = 0
    AND (p.mode IS NULL OR p.mode != 'merge' OR (
        s.test_merge=1 AND s.pr_auto_run=1 AND p.state IN ('started','approved')
        AND r.requested_ref = p.merge_sha AND (r.commit_sha IS NULL OR r.commit_sha=p.merge_sha)
        AND (r.status!='passed' OR r.commit_sha IS NOT NULL)
    ))
    AND (({_REPORT_RUN}) OR ({_REPORT_JOBS}))
"""


def list_status_candidates(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    """Runs of repos posting statuses whose status on GitHub may still need updating.

    Private runs and runs with overlay files or a replacement workflow never post: they don't
    test the commit as it is.

    This runs every few seconds, so it only looks at runs created in the last
    ``STATUS_WINDOW_DAYS`` days (through an index on runs.created_at) and at runs
    still queued or running (through the runs(status, created_at) index). For a long queue
    wait we also finish pending jobs on runs that ended recently, via a partial index.
    Returns at once when no repository posts statuses.
    """
    limit = max(1, min(limit, 500))
    with db.connection() as conn:
        posting = conn.execute(
            "SELECT 1 FROM github_repo_settings WHERE "
            "(post_statuses = 1 AND statuses_since IS NOT NULL) OR "
            "(post_job_statuses = 1 AND job_statuses_since IS NOT NULL) LIMIT 1"
        ).fetchone()
        if posting is None:
            return []
        # A long queue of unchanged, pending statuses must never crowd out the
        # results of finished runs. Give each set a share of the batch.
        finished = conn.execute(
            f"""
            SELECT {_STATUS_COLUMNS}, r.rowid AS _rowid
            FROM github_repo_settings s
            JOIN runs r ON r.repo_id = s.repo_id AND r.created_at >= ?
            LEFT JOIN github_pr_commits p ON p.run_id = COALESCE(r.pr_origin_run_id, r.id)
            LEFT JOIN github_commit_statuses cs ON cs.run_id = r.id
            WHERE r.status NOT IN ('queued', 'running') AND {_STATUS_FILTER}
            ORDER BY r.created_at ASC, r.rowid ASC
            LIMIT ?
            """,
            (_iso_ago(STATUS_WINDOW_DAYS), limit),
        ).fetchall()
        active = conn.execute(
            f"""
            SELECT {_STATUS_COLUMNS}, r.rowid AS _rowid
            FROM runs r
            JOIN github_repo_settings s ON s.repo_id = r.repo_id
            LEFT JOIN github_pr_commits p ON p.run_id = COALESCE(r.pr_origin_run_id, r.id)
            LEFT JOIN github_commit_statuses cs ON cs.run_id = r.id
            WHERE (r.status IN ('queued', 'running') OR
                   (r.finished_at >= ? AND r.id IN (
                       SELECT run_id FROM github_job_statuses
                       WHERE posted_state = 'pending' AND done = 0
                   )))
                AND {_STATUS_FILTER}
            ORDER BY r.created_at ASC, r.rowid ASC
            LIMIT ?
            """,
            (_iso_ago(STATUS_WINDOW_DAYS), limit),
        ).fetchall()
    reserved = min(len(active), limit // 2)
    found = {row["id"]: dict(row) for row in finished[:limit - reserved]}
    for row in active:
        if len(found) >= limit:
            break
        found.setdefault(row["id"], dict(row))
    ordered = sorted(found.values(), key=lambda r: (r["created_at"], r["_rowid"]))
    for row in ordered:
        del row["_rowid"]
        if row.get("rerun_of_run_id"):
            _fill_rerun_status_fields(db, row)
    return ordered


def _fill_rerun_status_fields(db: Database, row: dict[str, Any]) -> None:
    """A rerun of failed jobs (ACT-37) reports like the run it reruns: under the pull request's
    context when that was a pull request run, and on its commit, known before it starts (it's
    the SHA the rerun asks for)."""
    if row.get("pr_number") is None:
        commit = pr_commit_for_run_or_original(db, str(row["rerun_of_run_id"]))
        if commit is not None:
            row["pr_number"] = commit["pr_number"]
            row["pr_head_sha"] = commit["head_sha"]
            row["pr_mode"] = commit["mode"]
            row["pr_merge_sha"] = commit["merge_sha"]
            row["pr_state"] = commit["state"]
            row["pr_base_repo"] = commit["base_repo"]
    ref = str(row.get("requested_ref") or "").lower()
    if not row.get("commit_sha") and _FULL_SHA_RE.fullmatch(ref):
        row["commit_sha"] = ref


def list_job_statuses(db: Database, run_id: str) -> dict[str, dict[str, Any]]:
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT * FROM github_job_statuses WHERE run_id = ?", (run_id,)
        ).fetchall()
    return {row["context"]: dict(row) for row in rows}


def finish_job_statuses(db: Database, run_id: str) -> None:
    """Stop polling a finished run once every job has been handled (including no jobs)."""
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET job_statuses_done = 1 WHERE id = ?", (run_id,))


def upsert_commit_status(
    db: Database,
    run_id: str,
    *,
    repo_id: int,
    commit_sha: str,
    context: str,
    run_created_at: str,
    job: bool = False,
    **fields: Any,
) -> None:
    allowed = {"posted_state", "done", "attempts", "next_attempt_at", "last_error"}
    if job:
        allowed.add("attempted_state")
    unknown = set(fields) - allowed
    if unknown:
        raise ValueError(f"Unknown status fields: {sorted(unknown)}")
    table = "github_job_statuses" if job else "github_commit_statuses"
    key = "run_id, context" if job else "run_id"
    fields.update(commit_sha=commit_sha, context=context, updated_at=utc_now_iso())
    with db.connection(write=True) as conn:
        conn.execute(
            f"""
            INSERT INTO {table} (run_id, repo_id, run_created_at, {", ".join(fields)})
            VALUES (?, ?, ?, {", ".join("?" for _ in fields)})
            ON CONFLICT ({key}) DO UPDATE SET
                {", ".join(f"{name} = excluded.{name}" for name in fields)}
            """,
            (run_id, repo_id, run_created_at, *fields.values()),
        )


def newer_status_exists(
    db: Database, *, run_id: str, repo_id: int, commit_sha: str, context: str,
    run_created_at: str, job: bool = False,
) -> bool:
    """True if a newer run reports to the same commit and context, so this one mustn't."""
    table = "github_job_statuses" if job else "github_commit_statuses"
    with db.connection() as conn:
        row = conn.execute(
            f"""
            SELECT 1 FROM {table} cs JOIN runs r ON r.id = cs.run_id
            WHERE cs.repo_id = ? AND cs.commit_sha = ? AND cs.context = ?
              AND (cs.run_created_at, r.rowid) > (?, (SELECT rowid FROM runs WHERE id = ?))
            LIMIT 1
            """,
            (repo_id, commit_sha, context, run_created_at, run_id),
        ).fetchone()
    return row is not None


def get_commit_status(db: Database, run_id: str) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT * FROM github_commit_statuses WHERE run_id = ?", (run_id,)
        ).fetchone()
    return dict(row) if row else None
