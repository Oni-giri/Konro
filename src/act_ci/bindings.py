"""Server-scoped alias bindings. An alias never supplies a value to storage or public views."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import TYPE_CHECKING, Any

from act_ci import infisical
from act_ci.branch_secrets import default_branch_only_keys
from act_ci.models import ApiError, ValidationApiError
from act_ci.security import SecretMasker

if TYPE_CHECKING:
    from act_ci.admin_api_repos_models import BindingChange, BindingCheck
    from act_ci.db import Database
    from act_ci.security import SecretBox

Row = dict[str, Any]
CHANGED = (
    "The saved credential settings changed. Reload the page and check the new settings."
)


def migrate(conn: sqlite3.Connection, now: str) -> None:
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=32").fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for table, field, default in (
            ("repos", "credential_alias", ""),
            ("repos", "external_secrets_json", "{}"),
            ("global_settings", "git_credential_alias", ""),
        ):
            if field not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {field} TEXT NOT NULL DEFAULT '{default}'"
                )
        conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES(32,?)", (now,))


def aliases(repo: Row) -> dict[str, str]:
    try:
        result = json.loads(repo.get("external_secrets_json", "{}"))
        if isinstance(result, dict) and all(
            isinstance(k, str)
            and re.fullmatch(infisical.KEY, k)
            and isinstance(v, str)
            and re.fullmatch(infisical.ALIAS, v)
            for k, v in result.items()
        ):
            return result
    except (TypeError, ValueError, RecursionError):
        pass
    raise infisical.Unavailable


def git_target(repo: Row, method: str, *, shared: bool) -> infisical.Target:
    return infisical.Target(
        "shared_git" if shared else "git", repo["name"], repo["git_url"], method
    )


def workflow_target(repo: Row, key: str) -> infisical.Target:
    return infisical.Target("workflow", repo["name"], repo["git_url"], name=key)


def guard_shared(
    conn: sqlite3.Connection,
    config: infisical.Config | None,
    name: str,
    url: str,
    *,
    admin: bool,
) -> None:
    row = conn.execute("SELECT * FROM global_settings WHERE id=1").fetchone()
    if row and row["git_credential_alias"]:
        dest = infisical.Target("shared_git", name, url, row["git_credential_type"])
        if (
            not admin
            or not config
            or not config.permits(row["git_credential_alias"], dest)
        ):
            raise ValidationApiError(
                "The shared Git connection cannot be assigned to this repository."
            )


def guard_edit(
    config: infisical.Config | None,
    repo: Row,
    name: str,
    url: str,
    method: str,
    local: dict[str, str],
) -> dict[str, str]:
    external = aliases(repo)
    combined = [k.upper() for k in (*external, *local)]
    if external and len(set(combined)) != len(combined):
        raise ValidationApiError(
            "Choose only one source per workflow secret. Change the Infisical binding separately."
        )
    if (name, url) != (repo["name"], repo["git_url"]):
        updated = dict(repo, name=name, git_url=url)
        checks = [
            (alias, workflow_target(updated, key)) for key, alias in external.items()
        ]
        if repo["credential_alias"]:
            checks.append(
                (repo["credential_alias"], git_target(updated, method, shared=False))
            )
        if any(
            not config or not config.permits(alias, target) for alias, target in checks
        ):
            raise ValidationApiError(
                "Remove existing Infisical bindings before changing the repository destination."
            )
    return external


def local_marks(repo: Row, keys: list[str]) -> list[str]:
    """Ordinary repository edits can only change marks on local secrets.

    Changing a binding's protection requires a versioned change to that
    binding. In particular a stale or replacement local form may omit it.
    """
    external = set(aliases(repo))
    return sorted((set(keys) - external) | (default_branch_only_keys(repo) & external))


def _destinations(
    config: infisical.Config | None,
    repos: list[Row],
    alias: str,
    method: str,
) -> tuple[infisical.Target, ...]:
    """A shared Git alias must be safe for *all* repositories using the account connection."""
    ref = config.aliases.get(alias) if config else None
    if (
        not ref
        or ref.targets[0].kind != "shared_git"
        or ref.targets[0].credential_type != method
    ):
        return ()
    if any(
        git_target(r, method, shared=True) not in ref.targets
        for r in repos
        if r["credential_type"] == "global"
    ):
        return ()
    return ref.targets


def _rows(conn: sqlite3.Connection) -> tuple[list[Row], Row]:
    repos = [dict(r) for r in conn.execute("SELECT * FROM repos ORDER BY name ASC")]
    shared = conn.execute("SELECT * FROM global_settings WHERE id=1").fetchone()
    if not shared:
        raise ApiError(409, CHANGED)
    return repos, dict(shared)


def _views(repos: list[Row], shared: Row, config: infisical.Config | None) -> list[Row]:
    """Admin metadata only. Never return project IDs, folders, source keys or provider aliases."""
    by_name = {r["name"]: r for r in repos}
    options: dict[tuple[int, str, str, str], list[str]] = {}

    def add(
        repo_id: int, kind: str, method: str, key: str, alias: str | None = None
    ) -> None:
        choices = options.setdefault((repo_id, kind, method, key), [])
        if alias:
            choices.append(alias)

    for alias, ref in config.aliases.items() if config else ():
        dest = ref.targets[0]
        if dest.kind == "shared_git":
            if _destinations(config, repos, alias, dest.credential_type):
                add(0, dest.kind, dest.credential_type, "", alias)
        elif dest.kind in ("git", "workflow"):
            repo = by_name.get(dest.repo)
            if repo and dest.url == repo["git_url"]:
                add(repo["id"], dest.kind, dest.credential_type, dest.name, alias)
    if shared["git_credential_alias"]:
        add(0, "shared_git", shared["git_credential_type"], "")
    external = {}
    local_names = {}
    for repo in repos:
        rid = repo["id"]
        if repo["credential_alias"]:
            add(rid, "git", repo["credential_type"], "")
        external[rid] = aliases(repo)
        local_names[rid] = (
            set(json.loads(repo["secret_keys_json"])) - external[rid].keys()
        )
        for key in external[rid]:
            add(rid, "workflow", "", key)
    rows = {r["id"]: r for r in repos}
    views = []
    for (rid, kind, method, key), available in sorted(options.items()):
        row = rows[rid] if rid else shared
        protected = False
        if kind == "workflow":
            current = external[rid].get(key, "")
            local = key in local_names[rid]
            protected = key in default_branch_only_keys(row)
        else:
            prefix = "" if rid else "git_"
            current = row[prefix + "credential_alias"]
            local = bool(row["encrypted_" + prefix + "credential"])
            if current and method != row[prefix + "credential_type"]:
                continue
        views.append(
            {
                "kind": kind,
                "repo_id": rid,
                "credential_type": method,
                "name": key,
                "alias": current,
                "local": local,
                "default_branch_only": protected,
                "options": sorted(available),
                "updated_at": row["updated_at"],
            }
        )
    return views


def snapshot(
    db: Database, config: infisical.Config | None
) -> tuple[list[Row], Row, list[Row]]:
    """One consistent version of all settings for the admin Repositories page."""
    with db.connection(snapshot=True) as conn:
        repos, shared = _rows(conn)
    return repos, shared, _views(repos, shared, config)


def _selected(
    conn: sqlite3.Connection, config: infisical.Config | None, body: BindingCheck
) -> Row:
    for row in _views(*_rows(conn), config):
        if all(
            row[k] == getattr(body, k)
            for k in ("kind", "repo_id", "name", "credential_type")
        ):
            if (
                row["updated_at"] != body.updated_at
                or row["alias"] != body.current_alias
            ):
                raise ApiError(409, CHANGED)
            return row
    raise ValidationApiError(
        "No matching credential destination. Check the server configuration."
    )


def _check_destination(
    db: Database,
    config: infisical.Config | None,
    body: BindingCheck,
) -> infisical.Target:
    with db.connection(snapshot=True) as conn:
        row = _selected(conn, config, body)
        if not config or not row["alias"] or row["alias"] not in row["options"]:
            raise ValidationApiError(
                "This binding is unavailable. Check the alias configuration."
            )
        return config.aliases[row["alias"]].targets[0]


def validate_value(target: infisical.Target, value: str) -> str:
    # The runner reads output line by line. A long value made entirely of
    # short lines could otherwise be logged in full. Preserve the input bytes.
    if (
        "\0" in value
        or not SecretMasker.can_mask_line(value)
        or (target.credential_type == "token" and not re.fullmatch(r"[!-~]+", value))
    ):
        raise infisical.Unavailable
    return value


async def check(db: Database, resolver: infisical.Resolver, body: BindingCheck) -> bool:
    """Check only a saved binding. No persistent verification state survives a restore."""
    import asyncio

    try:
        dest = await asyncio.to_thread(_check_destination, db, resolver.config, body)
        validate_value(dest, await resolver.resolve(body.current_alias, dest))
        return dest == await asyncio.to_thread(
            _check_destination, db, resolver.config, body
        )
    except infisical.Unavailable:
        return False


def change(
    db: Database, box: SecretBox, config: infisical.Config | None, body: BindingChange
) -> None:
    from act_ci.db import utc_now_iso

    with db.connection(write=True) as conn:
        saved = _selected(conn, config, body)
        alias = body.alias
        value = body.local_value
        if alias and (alias not in saved["options"] or value is not None):
            raise ValidationApiError("Use one allowed source for this destination.")
        if not alias and not saved["alias"]:
            raise ValidationApiError("There is no binding to replace or remove.")
        if saved["local"] and not body.replace_local:
            raise ValidationApiError(
                "Confirm replacement of the locally stored credential."
            )
        if value is not None and (not value.strip() or "\0" in value):
            raise ValidationApiError("A local replacement needs a non-empty value.")
        now = utc_now_iso()
        if body.kind == "workflow":
            row = dict(
                conn.execute(
                    "SELECT * FROM repos WHERE id=?", (body.repo_id,)
                ).fetchone()
            )
            local = box.decrypt_dict(row["encrypted_secrets"])
            external = aliases(row)
            active = bool(alias or value)
            local.pop(body.name, None)
            external.pop(body.name, None)
            if alias:
                external[body.name] = alias
            elif value:
                local[body.name] = value
            keys = sorted([*local, *external])
            if active and len({key.upper() for key in keys}) != len(keys):
                raise ValidationApiError(
                    "Resolve case-insensitive duplicate secret names before binding."
                )
            if len(keys) > 1000:
                raise ValidationApiError("Too many workflow secrets.")
            marks = default_branch_only_keys(row)
            if active and (
                saved["default_branch_only"]
                if body.default_branch_only is None
                else body.default_branch_only
            ):
                marks.add(body.name)
            else:
                marks.discard(body.name)
            conn.execute(
                """UPDATE repos SET external_secrets_json=?,encrypted_secrets=?,secret_keys_json=?,
                   default_branch_secret_keys_json=?,updated_at=? WHERE id=?""",
                (
                    json.dumps(external),
                    box.encrypt_dict(local),
                    json.dumps(keys),
                    json.dumps(sorted(marks)),
                    now,
                    body.repo_id,
                ),
            )
        else:
            if body.default_branch_only is not None:
                raise ValidationApiError(
                    "Default branch restrictions apply only to workflow secrets."
                )
            method = body.credential_type if alias or value else "none"
            encrypted = box.encrypt_str(value.strip()) if value else ""
            if body.kind == "git":
                conn.execute(
                    "UPDATE repos SET credential_type=?,encrypted_credential=?,credential_alias=?,updated_at=? WHERE id=?",
                    (method, encrypted, alias, now, body.repo_id),
                )
            else:
                conn.execute(
                    """UPDATE global_settings SET git_credential_type=?,encrypted_git_credential=?,
                       git_credential_alias=?,updated_at=? WHERE id=1""",
                    (method, encrypted, alias, now),
                )
                conn.execute(
                    "UPDATE repos SET updated_at=? WHERE credential_type='global'",
                    (now,),
                )
        # Record the operation with the credential update. No input values or alias metadata.
        action = "bind" if alias else "local" if value else "remove"
        conn.execute(
            """INSERT INTO audit_logs(created_at,source,token_name,role,action,repo_name,result)
               VALUES(?, 'api', 'Admin', 'admin', ?, (SELECT name FROM repos WHERE id=?), 'ok')""",
            (now, f"credentials.{body.kind}.{action}", body.repo_id),
        )
