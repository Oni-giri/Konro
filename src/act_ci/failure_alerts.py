"""Per-repository failure webhooks. Only the background task claims completed runs.

A claim is durable *before* a POST. On restart a claim with an unknown outcome stays
claimed, like a run callback. Only known failures are scheduled for another attempt.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import re
import socket
import time
from typing import Any

import httpx

from act_ci import github_store, rerun_failed
from act_ci.admin_api_repos_models import AlertFilters, AlertRule, AlertUpdate
from act_ci.db import Database
from act_ci.git_refs import clean_branch_list
from act_ci.models import ApiError, ValidationApiError
from act_ci.security import SecretBox
from act_ci.service import CiService, is_disallowed_callback_ip, validate_callback_url

logger = logging.getLogger(__name__)
RETRY_DELAYS = (10, 60, 300)
POLL_SECONDS = 5


def _rule(db: Database, repo_id: int) -> dict[str, Any]:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM failure_alert_rules WHERE repo_id = ?", (repo_id,)).fetchone()
    return dict(row) if row else {}


def rule_view(db: Database, repo_id: int) -> AlertRule:
    row = _rule(db, repo_id)
    return AlertRule(
        configured=bool(row),
        has_token=bool(row.get("encrypted_token")),
        **{key: row[key] for key in AlertFilters.model_fields if key in row},
    )


def secret_values(db: Database, box: SecretBox, repo_id: int | None = None) -> list[str]:
    """The same URL and token masking in runner logs, reads and alert payloads."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT encrypted_url, encrypted_token FROM failure_alert_rules"
            + (" WHERE repo_id = ?" if repo_id is not None else ""),
            (repo_id,) if repo_id is not None else (),
        ).fetchall()
    values = []
    for row in rows:
        for encrypted in row:
            # One unreadable destination must never prevent a run.
            with contextlib.suppress(Exception):
                if encrypted:
                    values.append(box.decrypt_str(encrypted))
    return values


async def _destination(url: str) -> tuple[httpx.URL, str]:
    """Validate the URL and all DNS answers at save time and again for every delivery."""
    try:
        if not validate_callback_url(url) or any(c.isspace() or ord(c) < 32 for c in url):
            raise ValueError
        target = httpx.URL(url)
        if target.userinfo or target.fragment or not target.host:
            raise ValueError
        if target.port is not None and not 1 <= target.port <= 65535:
            raise ValueError
        port = target.port or (443 if target.scheme == "https" else 80)
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, target.raw_host.decode(), port, type=socket.SOCK_STREAM),
            timeout=5,
        )
        ips = [ipaddress.ip_address(a[4][0].split("%", 1)[0]) for a in infos]
        if not ips or any(is_disallowed_callback_ip(ip) for ip in ips):
            raise ValueError
        return target, str(ips[0])
    except Exception:
        # Even the host and the URL parser's exception may contain a secret.
        raise ValidationApiError("Enter a reachable, permitted HTTP or HTTPS alert URL") from None


async def save_rule(svc: CiService, repo_id: int, body: AlertUpdate) -> AlertRule:
    if not (body.on_push or body.on_schedule) or not (body.on_failed or body.on_timed_out):
        raise ValidationApiError("Select at least one event and one failure status")
    branches = clean_branch_list(body.branches)
    url, token = body.url.strip(), body.bearer_token.strip()
    if token and (body.clear_token or not re.fullmatch(r"[!-~]{3,2048}", token)):
        raise ValidationApiError("Enter a bearer token without spaces or clear it")
    if url:
        await _destination(url)

    box = svc.secret_box
    with svc.db.connection(write=True) as conn:
        old = conn.execute("SELECT * FROM failure_alert_rules WHERE repo_id = ?", (repo_id,)).fetchone()
        if not url and not old:
            raise ValidationApiError("Enter an alert URL")
        if url:
            # Replacing a destination never forwards the previous token or queued alerts to it.
            conn.execute("DELETE FROM failure_alert_rules WHERE repo_id = ?", (repo_id,))
        encrypted_url = box.encrypt_str(url) if url else old["encrypted_url"]
        encrypted_token = box.encrypt_str(token)
        if not url and not token and not body.clear_token:
            encrypted_token = old["encrypted_token"]
        conn.execute(
            """
            INSERT INTO failure_alert_rules
                (repo_id, encrypted_url, encrypted_token, on_push, on_schedule, branches,
                 on_failed, on_timed_out, notify_on_recovery)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_id) DO UPDATE SET
                encrypted_token = excluded.encrypted_token, on_push = excluded.on_push,
                on_schedule = excluded.on_schedule, branches = excluded.branches,
                on_failed = excluded.on_failed, on_timed_out = excluded.on_timed_out,
                notify_on_recovery = excluded.notify_on_recovery
            """,
            (repo_id, encrypted_url, encrypted_token, body.on_push, body.on_schedule, branches,
             body.on_failed, body.on_timed_out, body.notify_on_recovery),
        )
    return rule_view(svc.db, repo_id)


def remove_rule(db: Database, repo_id: int) -> AlertRule:
    with db.connection(write=True) as conn:
        conn.execute("DELETE FROM failure_alert_rules WHERE repo_id = ?", (repo_id,))
    return rule_view(db, repo_id)


async def _post(box: SecretBox, rule: dict[str, Any], payload: dict[str, Any]) -> bool | None:
    """Return True on success, False on failure, None if the server may have accepted it."""
    sending = False
    try:
        async with asyncio.timeout(10):
            target, address = await _destination(box.decrypt_str(rule["encrypted_url"]))
            token = box.decrypt_str(rule["encrypted_token"])
            headers = {"Host": target.netloc.decode()}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if payload.get("run_id"):
                headers["Idempotency-Key"] = payload["run_id"]
            # Pin the checked IP, keeping the original HTTP host and TLS certificate name.
            request = httpx.Request(
                "POST", target.copy_with(host=address), headers=headers, json=payload,
                extensions={"sni_hostname": target.raw_host.decode(), "timeout": {"connect": 4.0}},
            )
            async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
                sending = True
                response = await transport.handle_async_request(request)
                await response.aclose()
                return response.is_success
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return False
    except Exception:
        # Network exceptions and webhook responses may contain the entire URL or token.
        # A lost response is ambiguous. A generic receiver might ignore Idempotency-Key.
        return None if sending else False


async def send_test(svc: CiService, repo: dict[str, Any]) -> None:
    rule = _rule(svc.db, repo["id"])
    if not rule:
        raise ValidationApiError("Save the alert settings first")
    text = f"Konro test alert for {repo['name']}"
    payload = {"event": "test", "repo": repo["name"], "status": "test", "text": text, "content": text}
    if not await _post(svc.secret_box, rule, payload):
        raise ApiError(503, "Test alert failed. Check the saved destination and token.")


def _stream(row: dict[str, Any]) -> str | None:
    """Recovery belongs to one schedule or one branch, independently of the workflow event."""
    # A single job cannot establish the state of a whole branch or scheduled run.
    if row["job_filter"] or row["rerun_of_run_id"]:
        return None
    # A real schedule may ask act for another event or none.
    scheduled = row["schedule_id"]
    if scheduled is not None or row["event_name"] == "schedule":
        if not row["on_schedule"]:
            return None
        return f"schedule:{scheduled}" if scheduled is not None else f"schedule:ref:{row['requested_ref']}"
    if row["event_name"] == "push" and row["on_push"]:
        branch = row["push_branch"] or row["requested_ref"].removeprefix("refs/heads/")
        default = row["push_default_branch"] or row["default_branch"] or "main"
        allowed = row["branches"].split(",") if row["branches"] else [default]
        if branch in allowed:
            return f"push:{branch}"
    return None


def _claim(db: Database) -> dict[str, Any] | None:
    """Claim the next due alert, in completion order. No transaction spans a network call."""
    with db.connection(write=True) as conn:
        rows = conn.execute(
            """
            SELECT d.rowid AS seq, d.run_id, d.attempts, d.state, f.*, p.default_branch,
                   r.repo_name, r.requested_ref, r.commit_sha, r.event_name, r.status,
                   r.error_message, r.push_branch, r.push_default_branch,
                   COALESCE(r.schedule_id, r.joined_schedule_id) AS schedule_id,
                   r.job_filter, r.rerun_of_run_id
            FROM failure_alert_deliveries d
            JOIN failure_alert_rules f ON f.repo_id = d.repo_id
            JOIN repos p ON p.id = d.repo_id
            JOIN runs r ON r.id = d.run_id
            WHERE d.next_attempt <= ?
            ORDER BY d.next_attempt, d.rowid LIMIT 32
            """,
            (time.time(),),
        ).fetchall()
        for candidate in rows:
            row = dict(candidate)
            stream = _stream(row)
            if row["status"] == "passed":
                previous = conn.execute(
                    """
                    SELECT r.status FROM failure_alert_deliveries d JOIN runs r ON r.id = d.run_id
                    WHERE d.repo_id = ? AND d.stream = ? AND d.rowid < ?
                    ORDER BY d.rowid DESC LIMIT 1
                    """,
                    (row["repo_id"], stream, row["seq"]),
                ).fetchone()
                if not previous or previous["status"] == "passed":
                    stream = None
            elif not row.get("on_" + row["status"]):
                stream = None
            if stream is None:
                conn.execute("DELETE FROM failure_alert_deliveries WHERE run_id = ?", (row["run_id"],))
                continue

            # Never retry an older failure after a recovery, or a recovery after a new failure.
            conn.execute(
                """
                UPDATE failure_alert_deliveries SET state = 'superseded', next_attempt = NULL
                WHERE repo_id = ? AND stream = ? AND rowid < ? AND state = 'retry'
                  AND (SELECT status = 'passed' FROM runs WHERE id = failure_alert_deliveries.run_id) != ?
                """,
                (row["repo_id"], stream, row["seq"], row["status"] == "passed"),
            )
            if row["status"] == "passed" and (row["state"] == "silent" or not row["notify_on_recovery"]):
                conn.execute(
                    "UPDATE failure_alert_deliveries SET state = 'silent', stream = ?, "
                    "next_attempt = NULL WHERE run_id = ?",
                    (stream, row["run_id"]),
                )
                continue
            conn.execute(
                "UPDATE failure_alert_deliveries SET state = 'sending', stream = ?, "
                "attempts = attempts + 1, next_attempt = NULL WHERE run_id = ?",
                (stream, row["run_id"]),
            )
            return {**row, "stream": stream}
    return None


def _payload(svc: CiService, row: dict[str, Any]) -> dict[str, Any]:
    masker = svc.build_masker_for_repo(svc.db.get_repo_by_id(row["repo_id"]))
    run_id, status = row["run_id"], row["status"]
    jobs = svc.db.failed_job_ids(run_id, include_cancelled=status == "timed_out")
    repo, ref = masker.mask(row["repo_name"]), masker.mask(row["push_branch"] or row["requested_ref"])
    event = row["stream"].split(":", 1)[0]
    text = f"Konro: {repo} {event} {ref} {status}"
    payload = {
        "run_id": run_id, "repo": repo, "event": event, "ref": ref, "status": status,
        "commit_sha": row["commit_sha"], "error_message": masker.mask(row["error_message"]),
        "failed_jobs": [masker.mask(job) for job in jobs if not rerun_failed.is_pseudo_job(job)],
    }
    base = github_store.get_settings(svc.db)["public_base_url"]
    if base:
        payload["run_url"] = f"{base}/runs/{run_id}"
        text += f" {payload['run_url']}"
    return {**payload, "text": text, "content": text}


def _record(db: Database, row: dict[str, Any], sent: bool | None) -> None:
    state = "unknown" if sent is None else "sent" if sent else "failed"
    due = None
    if sent is False and row["attempts"] < len(RETRY_DELAYS):
        state = "retry"
        due = time.time() + RETRY_DELAYS[row["attempts"]]
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE failure_alert_deliveries SET state = ?, next_attempt = ? WHERE run_id = ?",
            (state, due, row["run_id"]),
        )


async def deliver_once(svc: CiService) -> bool:
    row = await asyncio.to_thread(_claim, svc.db)
    if row is None:
        return False
    try:
        payload = await asyncio.to_thread(_payload, svc, row)
        sent = await _post(svc.secret_box, row, payload)
    except Exception:
        sent = False
    await asyncio.to_thread(_record, svc.db, row, sent)
    return True


async def deliver_alerts(svc: CiService) -> None:
    while True:
        try:
            if await deliver_once(svc):
                continue
        except Exception:
            logger.warning("Failure alert processing failed")
        await asyncio.sleep(POLL_SECONDS)
