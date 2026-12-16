[Konro](../README.md) / [Documentation](README.md)

# Running Konro on a Private VPS or Home Server

This guide covers deploying the published multi-arch image (`linux/amd64` and `linux/arm64`) on a standalone Linux VPS or home server using [`docker-compose.vps.yml`](../docker-compose.vps.yml), without building from source on the server. The default pin remains Act-CI 0.4.1 until a verified Konro image is available. To start Konro before then, [build from source](../README.md#with-docker-compose).

> **Security model:** Konro runs a privileged Docker-in-Docker sidecar (`docker:27.2.0-dind`) and never mounts the host Docker socket. Keep it on a private network (Tailscale or LAN behind HTTPS), protect the Admin Web UI with `KONRO_ADMIN_PASSWORD`, and do not run untrusted fork pull requests on a server that holds sensitive credentials.

---

## 1. Quick Start

For a new deployment, create a directory and download the Compose file. The examples use the established project name `act-ci`. Keep your current project name if you already have a deployment.

```bash
mkdir -p ~/act-ci && cd ~/act-ci
curl -fsSLO https://raw.githubusercontent.com/Oni-giri/Konro/main/docker-compose.vps.yml
```

Create a `.env` file (`chmod 600 .env`) with at least an admin password:

```bash
cat <<'EOF' > .env
# Keep bound to loopback when using Tailscale Serve or a local HTTPS reverse proxy.
# If you bind a non-loopback address (e.g. 0.0.0.0 or a Tailscale IP), Konro
# refuses to start unless KONRO_ADMIN_PASSWORD is set.
KONRO_LISTEN_HOST=127.0.0.1
KONRO_LISTEN_PORT=8755

# Required whenever KONRO_LISTEN_HOST is not loopback, and recommended even behind a proxy.
KONRO_ADMIN_PASSWORD=replace-with-a-long-random-password

# Docker inside workflow jobs is off. Turning it on lets jobs of the repositories you
# allow it for control the privileged Docker sidecar, which probably means root on
# this server, including the master key, the database and every secret. Set it to 1
# only if a repository you fully trust needs Docker in its jobs.
KONRO_ALLOW_DIND_JOBS=0

# Optional: pin a specific release digest (defaults to the version in docker-compose.vps.yml)
# KONRO_IMAGE=ghcr.io/oni-giri/act-ci:0.4.1@sha256:d9f5e970e4823a09f1947b7519dfd4c894dd5a649e87d8c0cbb4a52efa622d68

# Optional: the dependency cache (see docs/storage.md). Needs an image newer than 0.2.1.
# KONRO_CACHE_MAX_MB=5120
# COMPOSE_PROFILES=cache
EOF
chmod 600 .env
```

`KONRO_ALLOW_DIND_JOBS` defaults to `0` in `docker-compose.vps.yml` and `docker-compose.multi.yml`. Versions up to 0.2.1 set it to `1`, so check this when you update. If a repository needs Docker in its jobs, set `KONRO_ALLOW_DIND_JOBS=1` in `.env`, then turn on **Allow Docker inside workflow jobs** for that repository only. Every other repository keeps it off.

Start the stack:

```bash
docker compose -p act-ci -f docker-compose.vps.yml up -d
curl -fsS http://127.0.0.1:8755/healthz
```

---

## Setting precedence with Docker Compose

For host-side settings such as `KONRO_IMAGE`, `KONRO_LISTEN_HOST` and `KONRO_LISTEN_PORT`, Compose uses the first nonempty value from `KONRO_*`, then `ACT_CI_*`, then the file's default. Use an empty value or remove the line to fall back. Compose treats a quoted whitespace-only value as set. Use empty values for Compose settings and use `0` when you intend to turn a numeric option off.

For the admin password, master key and CSRF secret, the container receives both spellings. Konro ignores whitespace-only values and uses a nonblank `KONRO_*` value ahead of its corresponding `ACT_CI_*` value. The pre-Konro image reads only the legacy names. The VPS and multi-slot files pass new settings through to that image and refuse to start it if the two names would produce different credentials. When rolling back, keep one spelling or give both the same existing value.

## 2. Remote Access: Tailscale Serve or HTTPS Reverse Proxy

### Option A: Tailscale Serve (recommended — automatic HTTPS, no public ports)

Keep `KONRO_LISTEN_HOST=127.0.0.1` and publish over your tailnet with automatic TLS:

```bash
tailscale serve --bg http://127.0.0.1:8755
tailscale serve status
```

Your browser UI, `/api/v1/*`, and `/mcp` are now reachable at `https://<your-host>.<your-tailnet>.ts.net` only to devices on your tailnet. **Keep `KONRO_ADMIN_PASSWORD` set.** Jobs are blocked from the tailnet by default (see [What jobs can reach on the network](security.md#what-jobs-can-reach-on-the-network)), but a repository you allow it for, or one allowed to use Docker inside jobs, may reach this address too, and without a password Konro refuses to open the admin pages through a proxy. With it, browser UI routes require sign-in, while `/api/*` and `/mcp` continue using bearer tokens.

### Option B: Caddy (HTTPS reverse proxy)

Keep `KONRO_LISTEN_HOST=127.0.0.1` and proxy from Caddy (restricted to your private network or VPN):

```caddyfile
ci.example.internal {
    reverse_proxy 127.0.0.1:8755 {
        header_up X-Forwarded-Proto {scheme}
        header_up X-Forwarded-Host {host}
    }
}
```

### Direct non-loopback bind safeguard

The app binds `0.0.0.0:8080` inside its container. The VPS Compose file takes the published address from `KONRO_LISTEN_HOST`, then `ACT_CI_LISTEN_HOST`, and defaults to `127.0.0.1`. It passes that address to the `web` container as `ACT_CI_PUBLISHED_HOST` so the pinned pre-Konro image can enforce the same safeguard. Konro accepts either `KONRO_PUBLISHED_HOST` or `ACT_CI_PUBLISHED_HOST` and requires an administrator password when the published address is outside loopback.

---

## 3. Backups (Database **and** Master Key)

Konro encrypts saved Git credentials, workflow secrets, and private overlays with Fernet using a master key. A full backup has two parts, kept apart. The commands below use the `act-ci` compatibility entry point, which works on the current pin and on Konro:

1. **The database backup**, made by Konro (below). It's safe to make while runs are active.
2. **The master key.** It's **never** in the database backup, so someone who steals a backup can't read your secrets. But without the key you can't either, so back it up separately (for example in a password manager), away from the database backups:
   - `/data/master.key` (auto-generated on first boot if `KONRO_MASTER_KEY` is unset):
     ```bash
     docker compose -p act-ci -f docker-compose.vps.yml exec -T web cat /data/master.key
     ```
   - **or** the `KONRO_MASTER_KEY` value in your `.env` file if you set it explicitly.

   The key doesn't change, so one copy is enough. The admin **Backup** page shows where the key is and its Key ID; each backup records it, and a restore checks it.

### Make a backup

- **Admin pages:** open **Backup** and select **Download backup**. Only one backup is made at a time.
- **Command line:** `konro backup --out FILE`, where `--out -` writes to standard output. For example, from cron:
  ```bash
  BACKUP_DIR="$HOME/act-ci-backups"
  mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
  FILE="$BACKUP_DIR/konro-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
  docker compose -p act-ci -f docker-compose.vps.yml exec -T web \
    act-ci backup --out - > "$FILE.partial" && mv "$FILE.partial" "$FILE"
  chmod 600 "$BACKUP_DIR"/*.tar.gz
  ```
  `--out` also takes a file or folder path inside the container, such as `--out /data/backups/` (the folder must exist).

The backup is a `.tar.gz` file with:

- `act_ci.db`: a consistent copy of the database made with SQLite's `VACUUM INTO`, while runs keep writing. Secrets in it stay encrypted.
- `manifest.json`: the Konro version, schema version, time, a checksum of the database and the Key ID, signed with a key derived from the master key (an HMAC).

It includes schedules, rerun links and the other settings in the database. It does **not** include the master key, run artifacts or the dependency cache kept in the data folder, `/data/slots` (temporary workspaces), or `dind-storage` (Docker images can be pulled again). It does include repository URLs, run logs and hashed API tokens, so keep it private and store it off the VPS. Keep the backup storage as safe from changes as the server itself: the signature stops a changed backup from being restored, but someone who can delete or replace your backups can still lose them for you. Each backup is recorded in the **Activity log** (`backup.download` or `backup.create`).

### Restore a backup

`act-ci restore FILE` checks everything before it changes anything:

- the file is a Konro backup, signed with the master key in place (a backup changed after it was made, or made before backups were signed, is refused), and the database matches its checksum,
- the database has no triggers or views Konro doesn't make,
- SQLite's `PRAGMA integrity_check` passes,
- it was made by this version of Konro or an older one (older databases are upgraded; a backup from a **newer** Konro is refused, so update first),
- the master key in place can decrypt the backup's secrets (it says so clearly if not).

The signature is checked before the database is copied out of the file. It refuses to run while Konro is running on the same data folder. Then it moves the current database aside as `/data/act_ci.db.before-restore-<time>` (with its `-wal` and `-shm` files, also when `act_ci.db` itself is missing) and puts the backup in its place.

1. **Stop `web`:**
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml stop web
   ```
2. **Restore** (the backup's folder is mounted read-only at `/backup`):
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps \
     -v "$HOME/act-ci-backups:/backup:ro" web \
     act-ci restore /backup/konro-backup-20261209T101500Z.tar.gz
   ```
   **On a new server**, put the master key in place first: set the same `KONRO_MASTER_KEY` in `.env`, or copy your saved `master.key` into the `app-data` volume in the same command:
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps \
     -v "$HOME/act-ci-backups:/backup:ro" --entrypoint /bin/sh web -ec '
       install -m 600 /backup/master.key /data/master.key
       act-ci restore /backup/konro-backup-20261209T101500Z.tar.gz
     '
   ```
3. **Start `web`:**
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml up -d web
   curl -fsS http://127.0.0.1:8755/healthz
   ```

Runs that were active when the backup was made show as failed (`Run interrupted by service restart`), and runs that were queued start again. Artifacts whose files aren't in the data folder are removed from the run pages. Once everything works, delete `/data/act_ci.db.before-restore-<time>`. To undo the restore, stop `web` and move that file back to `/data/act_ci.db`.

---

## 4. Updates

**Important:** restarting Konro marks any currently `running` runs as `failed` (`Run interrupted by service restart`). Always check for active runs before updating.

1. **Check for active runs.** [Drain mode](queue.md#drain-before-a-restart) stops new runs from starting and tells you when it's safe to restart. Or check by hand:
   - Open **Runs** in the web UI and select **Running**, or query the API:
     ```bash
     curl -fsS -H "Authorization: Bearer $KONRO_TOKEN" \
       "http://127.0.0.1:8755/api/v1/runs?status=running"
     ```
   - Wait until the list is empty (`[]`).
2. **Take a backup** (see [Section 3](#3-backups-database-and-master-key)) before upgrading, and check you have a copy of the master key — schema migrations run automatically on startup.
   - **From 0.2.1 or older:** the first start moves all step logs into a new format, once (about 1 s per 200 MiB of logs). The move happens in one transaction and needs free space on the data volume up to about the size of all saved logs (the size of `act_ci.db` is an upper bound). If the disk fills up, the move is undone and Konro doesn't start; free some space and start it again. Nothing is lost. After the move, 0.2.1 can't read the logs: if you go back to 0.2.1 with the upgraded database, every run shows an empty log. Restore this backup instead (Section 5); runs made after the upgrade are then lost.
3. Save the current Compose file, `.env` and image reference for rollback. Keep the same Compose project name, volume names and mount paths. Leave existing password, CSRF and master key values in place. Both variable prefixes work in the new image, so you can rename settings after verifying the upgrade.
4. Set `KONRO_IMAGE` in `.env` to the verified digest reference from [GitHub Releases](https://github.com/Oni-giri/Konro/releases). Future release images use `ghcr.io/oni-giri/konro`, with the same build published at `ghcr.io/oni-giri/act-ci`. Keep the old pin until the new digest exists in the registry.
5. Pull the new image and start the same services, including any cache and artifact profiles already enabled in `.env`.
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml pull
   docker compose -p act-ci -f docker-compose.vps.yml up -d
   curl -fsS http://127.0.0.1:8755/healthz
   ```
   The admin pages are a React app inside the image (since ACT-50), so there's nothing else to install. After an update, reload any open admin tab; bookmarked page addresses still work. A page that returns `503` means the image has no web interface build: check the `web` logs.

---

## 5. Rollback

If an update misbehaves, wait for active runs to finish. The port itself requires no database migration. A rollback to a version with an older schema may need the pre-upgrade backup.

1. **Stop `web`:**
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml stop web
   ```
2. Restore the previous Compose file and `.env`, including the previous image pin and key values. If you keep the new Compose file, set `KONRO_IMAGE` to the previous digest. For a previous Compose file, use `ACT_CI_IMAGE`. Use the same project name and volumes.
3. **If the upgrade ran a schema migration**, restore the pre-upgrade database backup with that previous image (the commands use the image set in `.env`). Don't restore with the new image: it would upgrade the database again. If the previous version has the `restore` command, follow step 2 of [Restore a backup](#restore-a-backup). Otherwise copy the database in by hand (from a `.tar.gz` backup, `act_ci.db` is extracted first):
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps --entrypoint /bin/sh \
     -v "$HOME/act-ci-backups:/backup:ro" web -ec '
       rm -f /data/act_ci.db-wal /data/act_ci.db-shm
       if [ -f /backup/act_ci.db ]; then cp /backup/act_ci.db /data/act_ci.db
       else tar -xzf /backup/konro-backup-20261209T101500Z.tar.gz -C /data act_ci.db; fi
       chmod 600 /data/act_ci.db
     '
   ```
4. **Start `web`:**
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml up -d web
   curl -fsS http://127.0.0.1:8755/healthz
   ```

---

## 6. Running a run's jobs in parallel

By default, `act` runs a run's jobs one after another (`KONRO_CONCURRENT_JOBS=1`). On a server with idle cores, a higher value can make runs faster, but each job that runs at the same time needs its own RAM. Measure first, as [Parallel jobs](queue.md#parallel-jobs) explains. Without `KONRO_RAM_BUDGET_MB` and `KONRO_CPU_BUDGET`, peaks are sampled and can miss short spikes, so also watch `free -m` on the server during a run.

To change it, add the value to `.env`, then restart `web` (check for active runs first, see [Updates](#4-updates)):

```bash
echo 'KONRO_CONCURRENT_JOBS=2' >> .env
docker compose -p act-ci -f docker-compose.vps.yml up -d web
```

Run the same workflow again and compare the duration and peak RAM. Keep the new value only if runs are faster and none ran out of memory; otherwise remove the line and restart `web` again.
