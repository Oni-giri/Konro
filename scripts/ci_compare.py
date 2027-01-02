"""Collect numerical CI evidence without exporting logs, credentials or private URLs.

Run only from a reviewed checkout. Use `--help` and docs/ci-pilot.md.
This tool has no permission to change required checks or approve a cutover.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sqlite3
import statistics
import subprocess
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = "Oni-giri/Konro"
ENTRY = ".github/workflows/tests.yml"
STATUS = "konro/merge/tests.yml"
PYTHON = "level1-tests"
FRONTEND = "frontend"
BROWSERS = ("chromium", "firefox", "webkit")
NAMES = {
    "Level 1: Automated Unit & Security Matrix Tests": PYTHON,
    "Frontend / Frontend: type check, API types, unit tests, build and size": FRONTEND,
    **{f"Frontend / Frontend: browser tests ({browser})": browser for browser in BROWSERS},
}
JOBS = tuple(NAMES.values())
OUTCOMES = {"passed", "failed", "cancelled", "timed_out", "skipped"}
MAX_BYTES = 16 * 1024 * 1024
Row = dict[str, Any]


def sha(value: str | None, size: int = 40) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) else None


def number(value: Any) -> int | None:
    return value if type(value) is int and 0 < value < 10**12 else None


def elapsed(start: str | None, end: str | None) -> int | None:
    if not start or not end:
        return None
    diff = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    return max(0, round(diff.total_seconds() * 1000))


def outcome(value: str | None) -> str:
    value = {"failure": "failed", "success": "passed"}.get(value, value)
    return value if value in OUTCOMES else "incomplete"


def one(pattern: str, log: str) -> Any:
    matches = re.findall(pattern, log, flags=re.MULTILINE)
    return matches[0] if len(matches) == 1 else None


def observations(name: str, log: str, status: str) -> Row:
    # Parse complete lines only. In particular, never accept an echo in a
    # workflow listing as proof of execution or interpolate raw output.
    log = re.sub(r"\x1b\[[0-9;]*m", "", log[:MAX_BYTES].replace("\r", ""))
    log = re.sub(r"(?m)^\d{4}-\d\d-\d\dT[0-9:.]+Z ", "", log)
    revision, tree = one(r"^ci-checkout revision=([0-9a-f]{40}) tree=([0-9a-f]{40})$", log) or (None, None)
    proof = one(r"^ci-tests passed=(\d{1,8}) skipped=(\d{1,8})$", log) if name != FRONTEND else None
    if name == FRONTEND:
        frontend = one(r"^ *Tests +(\d{1,8}) passed +\((\d{1,8})\) *$", log)
        if frontend and frontend[0] == frontend[1]:
            proof = frontend[0], "0"
    failed = sum(int(n) for n in re.findall(r"^=+ +(\d{1,8}) failed\b", log, re.MULTILINE))
    return {
        "outcome": outcome(status), "revision": revision, "tree": tree, "failed": failed,
        "passed": int(proof[0]) if proof else None, "skipped": int(proof[1]) if proof else None,
        "cases": one(r"^ci-cases sha256=([0-9a-f]{64})$", log),
        "build": one(r"^([0-9a-f]{64})  (?:frontend/)?dist/index\.html$", log),
    }


def gh(path: str, *, raw: bool = False) -> Any:
    """Never include possibly sensitive CLI output in an error."""
    result = subprocess.run(
        ["gh", "api", f"repos/{REPO}/{path}"], capture_output=True, timeout=90, check=False,
    )
    if result.returncode or len(result.stdout) > MAX_BYTES:
        return None
    return result.stdout.decode("utf-8", errors="replace") if raw else json.loads(result.stdout)


def actions(run_id: int) -> Row:
    if not number(run_id):
        raise ValueError
    run = gh(f"actions/runs/{run_id}")
    if not run or run["path"] != ENTRY or run["repository"]["full_name"].lower() != REPO.lower():
        raise ValueError
    pulls = run.get("pull_requests") or []
    pr = pulls[0] if len(pulls) == 1 and run["event"] == "pull_request" else {}
    jobs = gh(f"actions/runs/{run_id}/jobs?filter=latest&per_page=100") or {}
    results: dict[str, Row] = {}
    versions = set()
    started = []
    for job in jobs.get("jobs", []):
        name = NAMES.get(job["name"])
        if not name or name in results or not number(job["id"]):
            continue
        log = gh(f"actions/jobs/{job['id']}/logs", raw=True) or ""
        version = one(r"Current runner version: '([0-9.]{3,24})'", log)
        if version:
            versions.add(version)
        results[name] = observations(name, log, job["conclusion"])
        if job["started_at"]:
            started.append(job["started_at"])
        results[name]["worker_ms"] = elapsed(job["started_at"], job["completed_at"])
        steps = job.get("steps") or []
        setup = next((s for s in steps if s["name"] == "Verify the tested revision"), None)
        results[name]["setup_ms"] = elapsed(job["started_at"], setup["completed_at"]) if setup else None
    revision = results.get(PYTHON, {}).get("revision")
    commit = gh(f"git/commits/{revision}") if revision else None
    base = sha(pr.get("base", {}).get("sha"))
    head = sha(pr.get("head", {}).get("sha"))
    parents = [sha(p["sha"]) for p in (commit or {}).get("parents", [])]
    tree = sha((commit or {}).get("tree", {}).get("sha"))
    verified = bool(
        pr and base and head and head == run["head_sha"] and parents == [base, head]
        and ((run.get("head_repository") or {}).get("full_name") or "").lower() == REPO.lower()
        and tree and revision == commit.get("sha") and pr["base"]["ref"] == "main"
    )
    source = gh(f"contents/{ENTRY}?ref={revision}") if revision else None
    digest = None
    if source and source.get("encoding") == "base64":
        digest = hashlib.sha256(base64.b64decode(source["content"])).hexdigest()
    live = gh(f"commits/{revision}/status?per_page=100") if verified else None
    posted = next((s for s in (live or {}).get("statuses", []) if s["context"] == STATUS), {})
    return {
        "source": "actions", "run_id": run_id, "pr": number(pr.get("number")), "base": base, "head": head,
        "revision": revision, "tree": tree, "digest": digest, "jobs": results, "runner": sorted(versions),
        "status_verified": bool(posted.get("state") == "success" and live["sha"] == revision),
        "eligible": bool(verified and run["run_attempt"] == 1 and jobs.get("total_count") == len(results) == len(JOBS)
                         and all(j["setup_ms"] is not None for j in results.values())),
        "outcome": outcome(run["conclusion"]), "attempt": number(run["run_attempt"]),
        "elapsed_ms": elapsed(run["created_at"], run["updated_at"]) if run["status"] == "completed" else None,
        "queue_ms": elapsed(run["created_at"], min(started)) if started else None,
    }


def group_log(db: sqlite3.Connection, parent: str, prefix: str) -> str:
    parts = []
    length = 0
    previous = None
    for step, chunk in db.execute(
        """SELECT s.id,c.text FROM run_steps s JOIN run_step_log_chunks c ON c.step_row_id=s.id
           WHERE s.run_id=? AND s.job_id GLOB ? ORDER BY s.seq,s.id,c.chunk_no""", (parent, prefix + "*"),
    ):
        if previous is not None and step != previous:
            parts.append("\n")
            length += 1
        previous = step
        length += len(chunk)
        if length > MAX_BYTES:
            return ""
        parts.append(chunk)
    return "".join(parts)


def konro(db: sqlite3.Connection, run_id: str, server: str, act: str) -> Row:
    if not re.fullmatch(r"run_[a-f0-9]{16,32}", run_id) or not sha(server) or not re.fullmatch(r"\d+\.\d+\.\d+", act):
        raise ValueError
    db.row_factory = sqlite3.Row
    run = db.execute(
        """SELECT r.*, p.digest FROM runs r JOIN repos repo ON repo.id=r.repo_id
           LEFT JOIN group_plans p ON p.run_id=r.id
           WHERE r.id=? AND r.workflow_path=? AND r.repo_name='konro' AND r.is_private=0
           AND repo.git_url=?""", (run_id, ENTRY, f"https://github.com/{REPO}.git"),
    ).fetchone()
    if not run:
        raise ValueError
    pr = db.execute(
        """SELECT * FROM github_pr_commits WHERE run_id=? AND repo_id=? AND mode='merge'
           AND is_fork=0 AND base_ref='main'""", (run_id, run["repo_id"]),
    ).fetchone()
    pr = dict(pr) if pr else {}
    posted = db.execute(
        """SELECT 1 FROM github_commit_statuses WHERE run_id=? AND context=? AND commit_sha=?
           AND done=1 AND posted_state='success'""", (run_id, STATUS, run["commit_sha"]),
    ).fetchone()
    jobs = db.execute(
        """SELECT g.job,g.position,g.attempt,g.group_json,g.started_act,r.started_at,r.finished_at,
                  r.status,r.commit_sha,r.reused_from_run_id,rr.peak_ram_bytes,rr.cpu_seconds,rr.reservation_active
           FROM group_attempts g LEFT JOIN runs r ON r.id=g.execution_id
           LEFT JOIN run_resources rr ON rr.run_id=r.id WHERE g.parent_id=?""", (run_id,),
    ).fetchall()
    results: dict[str, Row] = {}
    eligible = bool(
        pr and pr["state"] == "started" and pr["merge_sha"] == run["commit_sha"]
        and (pr.get("base_repo") or "").lower() == (pr.get("head_repo") or "").lower() == REPO.lower()
        and pr["workflow_path"] == ENTRY
        and not any(run[k] for k in ("job_filter", "has_overlay", "has_replacement_workflow",
                                     "reused_from_run_id", "rerun_of_run_id", "replaced_by_run_id"))
        and run["event_name"] == "pull_request" and len(jobs) == len(JOBS)
    )
    for job in jobs:
        selection = json.loads(job["group_json"])
        name = job["job"]
        if name == "browser":
            name = selection["value"] if selection["axis"] == "browser" else None
            if name not in BROWSERS:
                eligible = False
                continue
        elif name not in (PYTHON, FRONTEND) or selection["axis"]:
            eligible = False
            continue
        if name in results or job["attempt"] != 1 or job["reused_from_run_id"] or job["reservation_active"] != 0:
            eligible = False
        if job["commit_sha"] != run["commit_sha"] or selection["others"]:
            eligible = False
        prefix = f"g{int(job['position'])}_a{int(job['attempt'])}__"
        results[name] = observations(name, group_log(db, run_id, prefix), job["status"])
        results[name].update(
            worker_ms=elapsed(job["started_at"], job["finished_at"]),
            setup_ms=elapsed(job["started_at"], job["started_act"]),
            timeout_seconds=number(selection.get("timeout_seconds")),
            peak_bytes=job["peak_ram_bytes"], cpu_seconds=job["cpu_seconds"],
        )
    leases = db.execute(
        """SELECT COUNT(*) FROM overflow_leases WHERE run_id=? OR run_id IN
           (SELECT execution_id FROM group_attempts WHERE parent_id=?)""", (run_id, run_id),
    ).fetchone()[0]
    return {
        "source": "konro", "run_id": run_id, "pr": number(pr.get("pr_number")), "base": sha(pr.get("base_sha")),
        "head": sha(pr.get("head_sha")), "revision": sha(run["commit_sha"]), "digest": sha(run["digest"], 64),
        "tree": results.get(PYTHON, {}).get("tree"), "jobs": results, "server": server, "runner": act,
        "eligible": eligible and not leases, "status_verified": bool(posted), "outcome": outcome(run["status"]),
        "elapsed_ms": elapsed(run["created_at"], run["finished_at"]), "queue_ms": elapsed(run["created_at"], run["started_at"]),
        "rentals": leases, "rental_usd": 0 if not leases else None,
    }


def differences(a: Row, k: Row) -> list[str]:
    """Fail closed. A failure drill is valuable, but cannot count as a clean PR."""
    problems = []
    for field in ("pr", "base", "head", "revision", "tree", "digest"):
        if not a.get(field) or a[field] != k.get(field):
            problems.append(field)
    if not sha(k.get("server")) or k.get("rental_usd") != 0 or k.get("rentals") != 0:
        problems.append("deployment or rentals")
    for source, record in (("actions", a), ("konro", k)):
        if not record.get("eligible") or record.get("outcome") != "passed":
            problems.append(source + " ineligible")
        if not record.get("status_verified"):
            problems.append(source + " status")
        if not record.get("runner") or not record.get("elapsed_ms") or record.get("queue_ms") is None:
            problems.append(source + " measurement")
        jobs = record.get("jobs", {})
        if set(jobs) != set(JOBS):
            problems.append(source + " job set")
        build = jobs.get(FRONTEND, {}).get("build")
        for name in JOBS:
            job = jobs.get(name, {})
            if source == "konro":
                # Older act-based runs could report a pass after the job timeout.
                # Include teardown in this conservative comparison, even though
                # execution may have stopped on time. Flag close calls for review.
                limit = number(job.get("timeout_seconds"))
                duration = number(job.get("worker_ms"))
                if not limit or limit % 60 or not duration:
                    problems.append(f"konro {name} unverified timeout")
                elif duration > limit * 1000:
                    problems.append(f"konro {name} over time limit")
            if (
                job.get("outcome") != "passed" or not job.get("passed") or job.get("failed") != 0
                or not sha(job.get("cases"), 64)
                or job.get("skipped") is None or (name != PYTHON and job["skipped"])
                or not job.get("revision") or job["revision"] != record.get("revision")
                or not job.get("tree") or job["tree"] != record.get("tree")
                or (name != PYTHON and (not build or job.get("build") != build))
                or job.get("worker_ms") is None or job.get("setup_ms") is None
            ):
                problems.append(source + " " + name)
    for name in JOBS:
        left, right = (r.get("jobs", {}).get(name, {}) for r in (a, k))
        if any(left.get(p) != right.get(p) for p in ("passed", "skipped", "cases", "build")):
            problems.append(name + " coverage or build")
    return problems


def summary(records: list[Row]) -> str:
    """Compare every supplied pair, retaining missing results and repeats for review."""
    pairs: dict[tuple[int | None, str | None], dict[str, list[Row]]] = {}
    for record in records:
        key = number(record.get("pr")), sha(record.get("revision"))
        by_source = pairs.setdefault(key, {"actions": [], "konro": []})
        by_source[record["source"]].append(record)
    lines = [
        "| PR | Merge | Actions (s) | Konro (s) | Actions worker (s) | Konro worker (s) | Review |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- |",
    ]
    clean: dict[int, tuple[int, int]] = {}
    counts = Counter(pr for pr, _ in pairs if pr is not None)

    def seconds(ms: int | None) -> str:
        return f"{ms / 1000:.1f}" if ms is not None else "—"

    for (pr, revision), by_source in pairs.items():
        left, right = by_source["actions"], by_source["konro"]
        a, k = (left or [{}])[0], (right or [{}])[0]
        if len(left) != 1 or len(right) != 1:
            problems = ["missing or duplicate run"]
        else:
            problems = differences(a, k)
        if pr is not None and counts[pr] > 1:
            problems.append("repeated PR")
        if pr and not problems:
            clean[pr] = a["elapsed_ms"], k["elapsed_ms"]
        times = [seconds(r.get("elapsed_ms")) for r in (a, k)]
        for r in (a, k):
            durations = [j.get("worker_ms") for j in r.get("jobs", {}).values()]
            times.append(seconds(sum(durations)) if len(durations) == len(JOBS) and None not in durations else "—")
        status = ", ".join(problems) if problems else "match"
        lines.append(f"| {pr or '—'} | {(revision or '—')[:12]} | {' | '.join(times)} | {status} |")
    lines += ["", f"Distinct clean PRs {len(clean)}. Pairs requiring review {len(pairs) - len(clean)}."]
    if clean:
        for runner, values in zip(("Actions", "Konro"), zip(*clean.values(), strict=True), strict=True):
            lines.append(f"{runner} median {statistics.median(values) / 1000:.1f} s, "
                         f"range {min(values) / 1000:.1f}–{max(values) / 1000:.1f} s.")
    lines.append("Verify consecutive PRs, source identity, recovery and outliers before any cutover.")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gh_parser = commands.add_parser("github", help="Read one Tests run via gh api")
    gh_parser.add_argument("run", type=int)
    local = commands.add_parser("konro", help="Read one published pilot run from SQLite in read-only mode")
    local.add_argument("run")
    local.add_argument("--db", type=Path, default=Path("/data/act_ci.db"))
    local.add_argument("--server", required=True, help="Deployed server commit")
    local.add_argument("--act", required=True, help="Pinned act version, e.g. 0.2.98")
    compare = commands.add_parser("compare", help="Compare one or more files of newline-delimited records")
    compare.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "github":
            record = actions(args.run)
        elif args.command == "konro":
            with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                record = konro(db, args.run, args.server, args.act)
        else:
            records = [json.loads(line) for path in args.files for line in path.read_text().splitlines() if line.strip()]
            print(summary(records))
            return
        print(json.dumps(record, sort_keys=True))
    except (OSError, sqlite3.Error, subprocess.SubprocessError, KeyError, ValueError, TypeError, AttributeError):
        sys.exit("Unable to verify this record. Check access, schema, run ID and the retained evidence.")


if __name__ == "__main__":
    main()
