"""Persist PR test-merge snapshots independently of the original PR head identity."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from act_ci.db import Database
    from act_ci.github import PullRequestHead

ACTIVE = "mode = 'merge' AND state NOT IN ('closed', 'superseded')"
FINAL = {"started", "approved", "awaiting_approval", "skipped"}


def migrate(conn: sqlite3.Connection, now: str) -> None:
    """Replace the UNIQUE head constraint with separate head and active-merge indexes."""
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=28").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if "test_merge" not in {r[1] for r in conn.execute("PRAGMA table_info(github_repo_settings)")}:
            conn.execute(
                "ALTER TABLE github_repo_settings ADD COLUMN test_merge INTEGER NOT NULL "
                "DEFAULT 0 CHECK(test_merge IN (0, 1))"
            )
        if "mode" not in {r[1] for r in conn.execute("PRAGMA table_info(github_pr_commits)")}:
            conn.execute("""CREATE TABLE pr_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL,
                head_ref TEXT NOT NULL DEFAULT '', base_ref TEXT NOT NULL DEFAULT '',
                head_repo TEXT NOT NULL DEFAULT '', is_fork INTEGER NOT NULL CHECK(is_fork IN (0,1)),
                state TEXT NOT NULL CHECK(state IN ('started', 'approved', 'awaiting_approval',
                    'skipped', 'closed', 'superseded', 'pending', 'conflicted', 'inaccessible', 'ready')),
                run_id TEXT, source TEXT NOT NULL, approved_by TEXT, approved_at TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'head' CHECK(mode IN ('head','merge')),
                base_sha TEXT NOT NULL DEFAULT '', merge_sha TEXT NOT NULL DEFAULT '',
                base_repo TEXT NOT NULL DEFAULT '', workflow_path TEXT NOT NULL DEFAULT '',
                retries INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0
            )""")
            columns = (
                "id, repo_id, pr_number, head_sha, head_ref, base_ref, head_repo, is_fork, state, "
                "run_id, source, approved_by, approved_at, created_at, updated_at"
            )
            conn.execute(f"INSERT INTO pr_snapshots({columns}) SELECT {columns} FROM github_pr_commits")
            conn.execute("DROP TABLE github_pr_commits")
            conn.execute("ALTER TABLE pr_snapshots RENAME TO github_pr_commits")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_github_pr_commits_run ON github_pr_commits(run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_github_pr_commits_state ON github_pr_commits(state, repo_id)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_pr_heads ON github_pr_commits(repo_id,pr_number,head_sha) "
            "WHERE mode='head'"
        )
        conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_pr_current_merges ON github_pr_commits(repo_id,pr_number) WHERE {ACTIVE}"
        )
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES(28,?)", (now,))


def current(db: Database, repo_id: int, number: int) -> dict[str, Any] | None:
    with db.connection() as conn:
        row = conn.execute(
            f"SELECT * FROM github_pr_commits WHERE repo_id=? AND pr_number=? AND {ACTIVE}",
            (repo_id, number),
        ).fetchone()
    return dict(row) if row else None


def retire(
    conn: sqlite3.Connection, repo_id: int, now: str, *, closed: bool = False,
    number: int | None = None, keep_open: list[int] | None = None,
) -> None:
    """Invalidate approval and reporting in the same transaction as the change."""
    params = ["closed" if closed else "superseded", now, repo_id]
    where = f"repo_id=? AND {ACTIVE}"
    if number is not None:
        where += " AND pr_number=?"
        params.append(number)
    if keep_open:
        where += " AND pr_number NOT IN (" + ",".join("?" * len(keep_open)) + ")"
        params.extend(keep_open)
    conn.execute(
        f"UPDATE github_pr_commits SET state=?, updated_at=? WHERE {where}", params
    )


def remember(
    db: Database, repo: dict[str, Any], head: PullRequestHead, *, merge: str,
    state: str, is_fork: bool, baseline: bool, previous: dict[str, Any] | None, now: int,
) -> dict[str, Any] | None:
    """Compare the pre-fetch row and settings before accepting a network response."""
    from act_ci.db import utc_now_iso
    from act_ci.github_store import claim_pr_workflow

    repo_id = int(repo["id"])
    path = repo["pr_workflow"]
    with db.connection(write=True) as conn:
        if not claim_pr_workflow(conn, repo, path, approved=False, merge=True):
            return None
        row = conn.execute(
            f"SELECT * FROM github_pr_commits WHERE repo_id=? AND pr_number=? AND {ACTIVE}",
            (repo_id, head.number),
        ).fetchone()
        if (dict(row) if row else None) != previous:
            return None
        when = utc_now_iso()
        same_parents = bool(
            row and row["base_sha"] == head.base_sha and row["head_sha"] == head.head_sha
            and row["head_repo"] == head.head_repo and row["base_ref"] == head.base_ref
            and row["head_ref"] == head.head_ref and row["base_repo"] == head.base_repo
            and bool(row["is_fork"]) == is_fork
        )
        if state == "closed":
            retire(conn, repo_id, when, number=head.number, closed=True)
            return None
        # Older approvals are never reused, even if a force push later restores
        # the same SHA. Historical evidence stays attached to the original run.
        if same_parents and row["workflow_path"] == path:
            # A cache miss or a transient error isn't evidence that a known
            # revision changed. Keep its approval and run. Don't enqueue any
            # new work until GitHub confirms the object again.
            same_object = row["merge_sha"] == merge
            unavailable = state in ("pending", "inaccessible")
            if unavailable or (same_object and state == row["state"] == "conflicted"):
                if row["state"] == state or row["state"] in FINAL or row["state"] == "ready":
                    retries = min(8, row["retries"] + 1)
                    wait = min(300, 5 * (2 ** retries))
                    conn.execute(
                        "UPDATE github_pr_commits SET retries=?,retry_at=?,updated_at=? WHERE id=?",
                        (retries, now + wait, when, row["id"]),
                    )
                    return None
            if same_object and (row["state"] in FINAL or row["state"] == "ready"):
                if row["retries"] or row["retry_at"]:
                    conn.execute(
                        "UPDATE github_pr_commits SET retries=0,retry_at=0 WHERE id=?", (row["id"],)
                    )
                return dict(row)
        if row:
            retire(conn, repo_id, when, number=head.number)
        if baseline or (same_parents and row["state"] == "skipped"):
            state = "skipped"
        elif state == "ready" and is_fork:
            state = "awaiting_approval"
        retry_at = now + 5 if state in ("pending", "inaccessible", "conflicted") else 0
        new = conn.execute(
            """INSERT INTO github_pr_commits(repo_id, pr_number, head_sha, head_ref, base_ref,
               head_repo, is_fork, state, source, created_at, updated_at, mode, base_sha,
               merge_sha, base_repo, workflow_path, retry_at)
               VALUES(?,?,?,?,?,?,?,?, 'poll',?,?,'merge',?,?,?,?,?)""",
            (repo_id, head.number, head.head_sha, head.head_ref, head.base_ref, head.head_repo,
             int(is_fork), state, when, when, head.base_sha, merge, head.base_repo, path, retry_at),
        )
        return dict(conn.execute(
            "SELECT * FROM github_pr_commits WHERE id=?", (new.lastrowid,)
        ).fetchone())


def obsolete_runs(db: Database, repo_id: int) -> list[str]:
    with db.connection() as conn:
        return [r[0] for r in conn.execute(
            # Explicit historical retries *after* retirement may still test
            # the pinned object. Revoking the feature stops even those.
            """SELECT r.id FROM runs r
                JOIN github_pr_commits p ON p.run_id=COALESCE(r.pr_origin_run_id, r.id)
                JOIN github_repo_settings s ON s.repo_id=p.repo_id
                WHERE p.repo_id=? AND p.mode='merge'
                AND (s.pr_auto_run=0 OR s.test_merge=0 OR
                    (p.state IN ('closed','superseded') AND
                        (r.pr_origin_run_id IS NULL OR r.created_at<=p.updated_at)))
                AND r.status IN ('queued','running') AND r.cancel_requested=0""",
            (repo_id,),
        )]
