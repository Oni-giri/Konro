[Konro](../README.md) / [Documentation](README.md)

# Install and run Konro on a server

- [Choose how to install](#choose-how-to-install)
- [Install from source](#install-from-source)
- [Install with the published image](#install-with-the-published-image)
- [Allow remote access](#allow-remote-access)
- [Back up Konro](#back-up-konro)
- [Restore a backup](#restore-a-backup)
- [Update Konro](#update-konro)
- [Upgrade from Act-CI](#upgrade-from-act-ci)
- [Roll back an update](#roll-back-an-update)
- [Change a setting](#change-a-setting)
- [How Compose combines the two setting names](#how-compose-combines-the-two-setting-names)

This guide covers a standalone Linux VPS or home server with Docker Compose: installing, remote access, backups, updates and rollback.

> **Security model:** Konro runs a privileged Docker-in-Docker sidecar (`docker:27.2.0-dind`) and never mounts the host Docker socket. Keep it on a private network (Tailscale or LAN behind HTTPS), protect the admin pages with `KONRO_ADMIN_PASSWORD`, and do not run untrusted fork pull requests on a server that holds sensitive credentials.

## Choose how to install

Konro was called Act-CI until 0.4.1. There are two ways to run it:

| | Built from source | Published image |
| --- | --- | --- |
| What runs | Konro, as of the commit you checked out | **Act-CI 0.4.1** for now, the previous release: older admin pages under the old name, with the same data and settings. A Konro image isn't published yet. |
| How to install | [Install from source](#install-from-source) (recommended) | [Install with the published image](#install-with-the-published-image) |
| Folder | `~/konro-src`, your clone of the repository (or wherever you cloned it) | `~/konro` (an existing installation keeps its own, such as `~/act-ci`) |
| Compose command | `docker compose -p act-ci …` | `docker compose -p act-ci -f docker-compose.vps.yml …` |
| Backup and restore command | `konro` (`act-ci` in a clone on Act-CI 0.4.0 or 0.4.1; older Act-CI has neither command) | `act-ci` (Act-CI 0.4.1 has no `konro` command; Konro accepts both) |

To run Konro today, build from source. Every block of commands in this guide is for one of the two, and says which just above it. Use only your install's commands: a clone of the repository also contains `docker-compose.vps.yml`, so a published-image command run there would switch your server to Act-CI 0.4.1, on the same data.

Run each command from the install's folder, where its `.env` file is. Both use the Compose project name `act-ci`, which existing installations already have, so keep it. An installation started without `-p` is named after its folder instead (`docker compose ls` lists the names): put that name after `-p` in every command.

Commands that only run something inside the running `web` container (`docker compose -p act-ci exec …`) work from any folder: with `-p`, Compose v2 finds the containers by project name and doesn't read a Compose file.

**More slots:** [`docker-compose.multi.yml`](../docker-compose.multi.yml) runs two job slots with [RAM and CPU limits](queue.md#ram-and-cpu-limits). It builds from source too: add `-f docker-compose.multi.yml` after `-p act-ci` in every source-build command, and it uses the same `.env`. Unlike `docker-compose.yml`, it runs the image `KONRO_IMAGE` or `ACT_CI_IMAGE` names if `.env` sets one, such as a pin copied from a published-image install, instead of the one it builds: remove those lines to run your build.

## Install from source

This builds Konro on the server from a clone of the repository, with [`docker-compose.yml`](../docker-compose.yml).

**Built from source:**

1. Clone the repository:
   ```bash
   git clone https://github.com/Oni-giri/Konro.git ~/konro-src
   cd ~/konro-src
   ```
2. Create a private `.env` file with an admin password, and Docker inside workflow jobs turned off. Replace the password with a long random one, such as the output of `openssl rand -base64 32`. Git ignores `.env`, so it stays out of commits.
   ```bash
   touch .env && chmod 600 .env
   cat <<'EOF' >> .env
   # Keep bound to loopback when using Tailscale Serve, an SSH tunnel or a local HTTPS reverse proxy.
   # On any other address (e.g. 0.0.0.0 or a Tailscale IP), Konro refuses to start without
   # KONRO_ADMIN_PASSWORD.
   KONRO_LISTEN_HOST=127.0.0.1
   KONRO_LISTEN_PORT=8755

   # Required whenever KONRO_LISTEN_HOST is not loopback, and recommended even behind a proxy.
   KONRO_ADMIN_PASSWORD=replace-with-a-long-random-password

   # docker-compose.yml lets you allow Docker inside workflow jobs unless this is 0. Jobs of the
   # repositories you allow it for control the privileged Docker sidecar, which probably means
   # root on this server, including the master key, the database and every secret. Set it to 1
   # only if a repository you fully trust needs Docker in its jobs.
   KONRO_ALLOW_DIND_JOBS=0
   EOF
   ```
3. Build and start it. The first build takes a few minutes. If `curl` can't connect yet, wait a few seconds and run it again.
   ```bash
   docker compose -p act-ci up -d --build
   curl -fsS http://127.0.0.1:8755/healthz
   ```
4. [Back up the master key](#back-up-konro), which Konro made when it first started.

Then [open Konro](#allow-remote-access) and [run your first workflow](../README.md#run-your-first-workflow). To change a setting later, see [Change a setting](#change-a-setting). To change something in the Compose file itself, such as an extra mount, put the change in a `docker-compose.override.yml` next to it rather than editing `docker-compose.yml`: Compose reads that file whenever you don't pass `-f`, and [updates](#update-a-source-build) leave it alone. The address and port are the exception: set them with `KONRO_LISTEN_HOST` and `KONRO_LISTEN_PORT` in `.env`, as [Publish on another address](#publish-on-another-address) explains.

## Install with the published image

This uses the published multi-arch image (`linux/amd64` and `linux/arm64`) with [`docker-compose.vps.yml`](../docker-compose.vps.yml), without building on the server. Its default pin is **Act-CI 0.4.1** until a Konro image is published, so the admin pages are the older ones and say Act-CI, and some labels in these guides aren't there yet. Your data and settings carry over when you move to Konro later.

**Published image:**

1. Create a folder and download the Compose file:
   ```bash
   mkdir -p ~/konro && cd ~/konro
   curl -fsSLO https://raw.githubusercontent.com/Oni-giri/Konro/main/docker-compose.vps.yml
   ```
2. Create a private `.env` file with at least an admin password (replace it with a long random one):
   ```bash
   touch .env && chmod 600 .env
   cat <<'EOF' >> .env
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
   ```
3. Start the stack:
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml up -d
   curl -fsS http://127.0.0.1:8755/healthz
   ```
4. [Back up the master key](#back-up-konro).

`KONRO_ALLOW_DIND_JOBS` defaults to `0` in `docker-compose.vps.yml` and `docker-compose.multi.yml`. Versions up to 0.2.1 set it to `1`, so check this when you update. If a repository needs Docker in its jobs, set `KONRO_ALLOW_DIND_JOBS=1` in `.env`, then turn on **Allow Docker inside workflow jobs** for that repository only. Every other repository keeps it off.

To change a setting later, see [Change a setting](#change-a-setting), and [how Compose combines the two setting names](#how-compose-combines-the-two-setting-names) for the `KONRO_*` and older `ACT_CI_*` names.

## Allow remote access

First set an admin password: `KONRO_ADMIN_PASSWORD=…`, a long random value, in `.env` (keep the file private with `chmod 600 .env`), then restart as in [Change a setting](#change-a-setting).

To open Konro from another computer before remote access is set up, use an SSH tunnel: `ssh -L 8755:127.0.0.1:8755 <server>`, then open <http://127.0.0.1:8755> on your computer.

### Tailscale Serve (recommended)

Tailscale Serve gives automatic HTTPS and opens no public ports. Keep `KONRO_LISTEN_HOST=127.0.0.1` and publish over your tailnet:

```bash
tailscale serve --bg http://127.0.0.1:8755
tailscale serve status
```

Your browser UI, `/api/v1/*`, and `/mcp` are now reachable at `https://<your-host>.<your-tailnet>.ts.net` only to devices on your tailnet. **Keep `KONRO_ADMIN_PASSWORD` set.** Jobs are blocked from the tailnet by default (see [What jobs can reach on the network](security.md#what-jobs-can-reach-on-the-network)), but a repository you allow it for, or one allowed to use Docker inside jobs, may reach this address too, and without a password Konro refuses to open the admin pages through a proxy. With it, browser UI routes require sign-in, while `/api/*` and `/mcp` continue using bearer tokens.

### Caddy (HTTPS reverse proxy)

Keep `KONRO_LISTEN_HOST=127.0.0.1` and proxy from Caddy (restricted to your private network or VPN):

```caddyfile
ci.example.internal {
    reverse_proxy 127.0.0.1:8755 {
        header_up X-Forwarded-Proto {scheme}
        header_up X-Forwarded-Host {host}
    }
}
```

### Publish on another address

To publish Konro on another address, such as the server's Tailscale IP or `0.0.0.0` for every interface, set `KONRO_LISTEN_HOST` to it in `.env`, keep `KONRO_ADMIN_PASSWORD` set there, and restart as in [Change a setting](#change-a-setting). `KONRO_LISTEN_PORT` changes the port the same way. Konro refuses to start without an admin password when `KONRO_LISTEN_HOST` is outside loopback.

Change the address and port only with these two settings, not with `ports` in a `docker-compose.override.yml`: Compose adds an override's ports to the file's own `127.0.0.1:8755` instead of replacing them, and Konro learns the address only from `KONRO_LISTEN_HOST`, so it would start on the extra address without asking for a password.

How this works: the app always listens on `0.0.0.0:8080` inside its container. The Compose files publish it at `KONRO_LISTEN_HOST` (then `ACT_CI_LISTEN_HOST`, default `127.0.0.1`) and pass that address to the `web` container as `ACT_CI_PUBLISHED_HOST`, so the pinned pre-Konro image enforces the same safeguard. Konro accepts either `KONRO_PUBLISHED_HOST` or `ACT_CI_PUBLISHED_HOST`.

## Back up Konro

Konro encrypts saved Git credentials, workflow secrets, and private overlays with Fernet using a master key. A full backup has two parts, kept apart:

1. **The database backup**, made by Konro (below). It's safe to make while runs are active.
2. **The master key.** It's **never** in the database backup, so someone who steals a backup can't read your secrets. But without the key you can't either, so back it up separately (for example in a password manager), away from the database backups. It's either:
   - `/data/master.key`, made on first start if `KONRO_MASTER_KEY` is unset. Print it with `docker compose -p act-ci exec -T web cat /data/master.key` (the same for both installs, as it only reads from the running container);
   - **or** the `KONRO_MASTER_KEY` value in your `.env` file if you set it explicitly.

   The key doesn't change, so one copy is enough. The admin **Backup** page shows where the key is and its Key ID; each backup records it, and a restore checks it.

### Make a backup

- **Admin pages:** open **Backup** and select **Download backup**. Only one backup is made at a time.
- **Command line:** `konro backup --out FILE`, or `act-ci backup --out FILE` on Act-CI 0.4.0 and 0.4.1 (Konro accepts both names; older Act-CI has no `backup` command, see [Upgrade from Act-CI](#upgrade-from-act-ci)). `--out -` writes to standard output. For example, from cron:
  - Built from source (a clone on Act-CI 0.4.0 or 0.4.1 has no `konro` command: use the next block):
    ```bash
    BACKUP_DIR="$HOME/konro-backups"
    mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
    FILE="$BACKUP_DIR/konro-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
    docker compose -p act-ci exec -T web \
      konro backup --out - > "$FILE.partial" && mv "$FILE.partial" "$FILE"
    chmod 600 "$BACKUP_DIR"/*.tar.gz
    ```
  - Published image, and Act-CI 0.4.0 or 0.4.1 however you run it (it runs `act-ci backup` in the running container, so it also works in an Act-CI clone):
    ```bash
    BACKUP_DIR="$HOME/konro-backups"
    mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
    FILE="$BACKUP_DIR/konro-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
    docker compose -p act-ci exec -T web \
      act-ci backup --out - > "$FILE.partial" && mv "$FILE.partial" "$FILE"
    chmod 600 "$BACKUP_DIR"/*.tar.gz
    ```

  `--out` also takes a file or folder path inside the container, such as `--out /data/backups/` (the folder must exist). An existing installation can keep its backup folder, such as `~/act-ci-backups`; use it in place of `~/konro-backups` below.

  The backups folder stays private to you. The container runs as uid 1000, which may not be your user, so the restore commands below don't mount the folder: they send the backup into the container on standard input.

The backup is a `.tar.gz` file with:

- `act_ci.db`: a consistent copy of the database made with SQLite's `VACUUM INTO`, while runs keep writing. Secrets in it stay encrypted.
- `manifest.json`: the Konro version, schema version, time, a checksum of the database and the Key ID, signed with a key derived from the master key (an HMAC).

It includes schedules, rerun links and the other settings in the database. It does **not** include the master key, run artifacts or the dependency cache kept in the data folder, `/data/slots` (temporary workspaces), or `dind-storage` (Docker images can be pulled again). It does include repository URLs, run logs and hashed API tokens, so keep it private and store it off the server. Keep the backup storage as safe from changes as the server itself: the signature stops a changed backup from being restored, but someone who can delete or replace your backups can still lose them for you. Each backup is recorded in the **Activity log** (`backup.download` or `backup.create`).

## Restore a backup

`konro restore FILE` (`act-ci restore FILE` on Act-CI 0.4.0 and 0.4.1) checks everything before it changes anything:

- the file is a Konro backup, signed with the master key in place (a backup changed after it was made, or made before backups were signed, is refused), and the database matches its checksum,
- the database has no triggers or views Konro doesn't make,
- SQLite's `PRAGMA integrity_check` passes,
- it was made by this version of Konro or an older one (older databases are upgraded; a backup from a **newer** Konro is refused, so update first),
- the master key in place can decrypt the backup's secrets (it says so clearly if not).

The signature is checked before the database is copied out of the file. It refuses to run while Konro is running on the same data folder. Then it moves the current database aside as `/data/act_ci.db.before-restore-<time>` (with its `-wal` and `-shm` files, also when `act_ci.db` itself is missing) and puts the backup in its place.

1. **Stop `web`:**
   - Built from source, in your clone:
     ```bash
     docker compose -p act-ci stop web
     ```
   - Published image, in `~/konro`:
     ```bash
     docker compose -p act-ci -f docker-compose.vps.yml stop web
     ```
2. **Restore.** Put the name of your backup in place of `konro-backup-20261209T101500Z.tar.gz`. The command copies it into the container's own temporary folder, which is deleted with the container, and restores from there:
   - Built from source:
     ```bash
     docker compose -p act-ci run --rm -T --no-deps --entrypoint /bin/sh web -ec '
         cat > /tmp/backup.tar.gz
         konro restore /tmp/backup.tar.gz
       ' < "$HOME/konro-backups/konro-backup-20261209T101500Z.tar.gz"
     ```
   - Published image:
     ```bash
     docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps --entrypoint /bin/sh web -ec '
         cat > /tmp/backup.tar.gz
         act-ci restore /tmp/backup.tar.gz
       ' < "$HOME/konro-backups/konro-backup-20261209T101500Z.tar.gz"
     ```

   **On a new server**, put the old master key in place first, in one of two ways:
   - If it was the `KONRO_MASTER_KEY` value in `.env`, set the same value in the new `.env`, then restore as above.
   - If it was `/data/master.key`, save the key you backed up in a file of its own: `~/master.key`, with `chmod 600 ~/master.key`. Write it to `/data/master.key` with the first command below, then restore with the second. Then delete `~/master.key`: your saved copy stays where you keep it.
     - Built from source:
       ```bash
       docker compose -p act-ci run --rm -T --no-deps --entrypoint /bin/sh web -ec '
           umask 077
           cat > /data/master.key
         ' < "$HOME/master.key"
       docker compose -p act-ci run --rm -T --no-deps --entrypoint /bin/sh web -ec '
           cat > /tmp/backup.tar.gz
           konro restore /tmp/backup.tar.gz
         ' < "$HOME/konro-backups/konro-backup-20261209T101500Z.tar.gz"
       ```
     - Published image:
       ```bash
       docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps --entrypoint /bin/sh web -ec '
           umask 077
           cat > /data/master.key
         ' < "$HOME/master.key"
       docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps --entrypoint /bin/sh web -ec '
           cat > /tmp/backup.tar.gz
           act-ci restore /tmp/backup.tar.gz
         ' < "$HOME/konro-backups/konro-backup-20261209T101500Z.tar.gz"
       ```
3. **Start `web`:**
   - Built from source:
     ```bash
     docker compose -p act-ci up -d web
     curl -fsS http://127.0.0.1:8755/healthz
     ```
   - Published image:
     ```bash
     docker compose -p act-ci -f docker-compose.vps.yml up -d web
     curl -fsS http://127.0.0.1:8755/healthz
     ```

Runs that were active when the backup was made show as failed (`Run interrupted by service restart`), and runs that were queued start again. Artifacts whose files aren't in the data folder are removed from the run pages.

The restore printed where it kept the old database, such as `/data/act_ci.db.before-restore-20261209T103000Z`, with its `-wal` and `-shm` files if there were any. Use that name in place of the example in the commands below.

**Once everything works**, delete the old database. This runs in the running `web` container, so the command is the same for both installs:
```bash
docker compose -p act-ci exec -T web sh -ec '
    old=/data/act_ci.db.before-restore-20261209T103000Z
    rm -f "$old" "$old-wal" "$old-shm"
  '
```

**To undo the restore**, stop `web` as in step 1, put the old database back with the command for your install, which also drops the restored database's `-wal` and `-shm` files, then start `web` as in step 3:
- Built from source:
  ```bash
  docker compose -p act-ci run --rm -T --no-deps --entrypoint /bin/sh web -ec '
      old=/data/act_ci.db.before-restore-20261209T103000Z
      rm -f /data/act_ci.db-wal /data/act_ci.db-shm
      mv "$old" /data/act_ci.db
      for side in -wal -shm; do
        if [ -e "$old$side" ]; then mv "$old$side" "/data/act_ci.db$side"; fi
      done
    '
  ```
- Published image:
  ```bash
  docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps --entrypoint /bin/sh web -ec '
      old=/data/act_ci.db.before-restore-20261209T103000Z
      rm -f /data/act_ci.db-wal /data/act_ci.db-shm
      mv "$old" /data/act_ci.db
      for side in -wal -shm; do
        if [ -e "$old$side" ]; then mv "$old$side" "/data/act_ci.db$side"; fi
      done
    '
  ```

## Update Konro

**Important:** restarting Konro marks any currently `running` runs as `failed` (`Run interrupted by service restart`). Always check for active runs before updating.

### Before you update

Before upgrading a source build, [check the running revision and preserve its installation defaults](installation-defaults.md#before-moving-from-an-older-build). A server with an unknown previous overflow delay pauses new rentals until you choose. To keep the earlier two-minute wait, set `KONRO_OVERFLOW_AFTER_SECONDS=120`. To start immediately on overflow, use `0`. Use the matching Compose file. Review Docker access when the previous profile is unknown.

1. **Check for active runs.** [Drain mode](queue.md#drain-before-a-restart) stops new runs from starting and tells you when it's safe to restart. Or check by hand:
   - Open **Runs** in the web UI and select **Running**, or query the API with an [API token](repositories.md#api-tokens) (operator or viewer) in `KONRO_TOKEN`, set as in the [REST API guide](api.md):
     ```bash
     curl -fsS -H "Authorization: Bearer $KONRO_TOKEN" \
       "http://127.0.0.1:8755/api/v1/runs?status=running"
     ```
   - Wait until the list is empty (`[]`).
2. **Take a backup** (see [Back up Konro](#back-up-konro)) before upgrading, and check you have a copy of the master key: schema migrations run automatically on startup.
   - **From 0.2.1 or older:** the first start moves all step logs into a new format, once (about 1 s per 200 MiB of logs). The move happens in one transaction and needs free space on the data volume up to about the size of all saved logs (the size of `act_ci.db` is an upper bound). If the disk fills up, the move is undone and Konro doesn't start; free some space and start it again. Nothing is lost. After the move, 0.2.1 can't read the logs: if you go back to 0.2.1 with the upgraded database, every run shows an empty log. Restore this backup instead (see [Roll back an update](#roll-back-an-update)); runs made after the upgrade are then lost.
3. **Check `.env` for settings that now take effect.** Up to Act-CI 0.4.1, the Compose files passed only some settings on to `web`; now they pass every documented one. So a line in `.env`, or a variable in the shell you run Compose from, that the old file ignored now applies. Look for these, with either prefix (`KONRO_` or `ACT_CI_`):
   - In every Compose file: `PRUNE_UNTIL`, `ENABLE_WORKER`, `GITHUB_POLL_SECONDS`, `METRICS_SAMPLE_INTERVAL_SECONDS`, `RUN_WAIT_MAX_SECONDS`, `RUN_WAIT_MAX_WAITERS` and `ARTIFACT_SERVER`.
   - In `docker-compose.yml` and `docker-compose.vps.yml`: `RAM_BUDGET_MB`, `CPU_BUDGET`, `DEFAULT_RUN_RAM_MB`, `DEFAULT_RUN_CPUS` and `MAX_SKIP_WAIT_SECONDS`.
   - In `docker-compose.yml` and `docker-compose.multi.yml`: `DEFAULT_RUNNER_IMAGE`.
   - In `docker-compose.yml` (a source build): `MASTER_KEY` and `CSRF_SECRET`. If `.env` sets a master key that isn't the one in `/data/master.key`, Konro can't read the saved secrets: remove the line, or make sure it's the same key. A new CSRF secret only means open admin pages need a reload.

   Keep a line only if you want its value, as described in the [configuration reference](configuration.md#environment-variables). In particular, `RAM_BUDGET_MB` needs `CPU_BUDGET` too (and the other way round), and `DEFAULT_RUN_RAM_MB` and `DEFAULT_RUN_CPUS` must fit within them, or `web` won't start. `ENABLE_WORKER=0` stops runs from starting, and `ARTIFACT_SERVER=1` starts `act`'s artifact server for every run, fork pull requests included.

Keep the same Compose project name, volume names and mount paths. Leave existing password, CSRF and master key values in place.

### Update a source build

**Built from source**, in your clone:

1. Follow [Before you update](#before-you-update): drain, back up the database and the master key, check `.env`.
2. Note the commit you're on, so you can [roll back](#roll-back-an-update) to it: `git rev-parse --short HEAD`.
3. Get the new version and rebuild:
   ```bash
   git switch main
   git pull --ff-only
   docker compose -p act-ci up -d --build
   curl -fsS http://127.0.0.1:8755/healthz
   git log -1 --oneline
   docker compose -p act-ci ps web
   ```
   `git switch main` takes the clone back to the main branch after a rollback. `git log` shows the commit you built, and `ps` should show `web` up for only a few seconds, as it was started again from the new build. (`konro --version` can't tell you: it prints 0.4.1 until the first Konro release, like the last Act-CI release.)

If `git pull` stops because you changed a tracked file such as `docker-compose.yml`, move your changes into a `docker-compose.override.yml` next to it (Compose reads it whenever you don't pass `-f`; with `-f docker-compose.multi.yml`, add `-f docker-compose.override.yml` after it), then run `git checkout docker-compose.yml` and the steps again. A changed address or port goes in `.env` instead, as `KONRO_LISTEN_HOST` and `KONRO_LISTEN_PORT` (see [Publish on another address](#publish-on-another-address)).

There's no Konro release tag yet: the tags so far, up to `v0.4.1`, are Act-CI releases, so checking one out goes back to Act-CI. Once Konro releases are tagged, you can update to one with `git fetch --tags && git checkout <tag>` in place of the `git switch` and `git pull` lines.

### Update the published image

**Published image**, in `~/konro` (or your installation's folder):

1. Follow [Before you update](#before-you-update): drain, back up the database and the master key, check `.env`.
2. **Save the current Compose file and `.env`** for rollback:
   ```bash
   cp docker-compose.vps.yml docker-compose.vps.yml.before-update
   cp .env .env.before-update
   ```
3. **Download the new Compose file**, then re-apply any changes you made to the old one (`diff docker-compose.vps.yml.before-update docker-compose.vps.yml` shows them along with the new release's changes):
   ```bash
   curl -fsSLO https://raw.githubusercontent.com/Oni-giri/Konro/main/docker-compose.vps.yml
   ```
   An older Compose file reads only `ACT_CI_IMAGE` and the older setting names, so without this step `KONRO_IMAGE` and new `KONRO_*` settings would be ignored.
4. **Choose the image.** The new file's default pin is its tested release. But an image pin in `.env` wins over it, and earlier versions of these steps told you to set one: `grep -n '_IMAGE=' .env` finds `ACT_CI_IMAGE` or `KONRO_IMAGE`. Delete both lines to use the new file's release, or set `KONRO_IMAGE` to the verified digest reference you want from [GitHub Releases](https://github.com/Oni-giri/Konro/releases) and delete `ACT_CI_IMAGE`. Future release images use `ghcr.io/oni-giri/konro`, with the same build published at `ghcr.io/oni-giri/act-ci`. Keep the old pin until the new digest exists in the registry.
5. **Pull the new image and start the same services**, including any cache and artifact profiles already enabled in `.env`:
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml pull
   docker compose -p act-ci -f docker-compose.vps.yml up -d
   curl -fsS http://127.0.0.1:8755/healthz
   ```
6. **Check what runs.** The first command prints the images the file asks for: its `ghcr.io/oni-giri/…` line is the one you chose. The second prints the digests of the image `web` runs now: one of them must end with that line's `sha256:…`.
   ```bash
   docker compose -p act-ci -f docker-compose.vps.yml config --images web
   docker image inspect --format '{{json .RepoDigests}}' \
     "$(docker compose -p act-ci -f docker-compose.vps.yml images -q web)"
   ```
   If they differ, look for a pin you missed in step 4.

The admin pages are built into the image (the React pages came after 0.4.1), so there's nothing else to install. After an update, reload any open admin tab; bookmarked page addresses still work. A page that returns `503` means the image has no web interface build: check the `web` logs.

## Upgrade from Act-CI

Konro was called Act-CI until 0.4.1. An existing installation keeps its names: the Compose project `act-ci`, its volumes and data paths, `ACT_CI_*` settings, `actci_` tokens and the master key all keep working.

1. Follow [Before you update](#before-you-update): drain, then back up the database and the master key. How you back up the database depends on your Act-CI version. This prints it, and as it only runs something in the running `web` container, it's the same for both installs:
   ```bash
   docker compose -p act-ci exec -T web python3 -c 'from importlib.metadata import version; print(version("act-ci"))'
   ```
   Don't use `act-ci --version` for this: Act-CI has no such option, and it starts a second Act-CI server in the container instead.
   - **Act-CI 0.4.0 or 0.4.1:** make the backup with the [Make a backup](#make-a-backup) block that runs `act-ci backup` (the published-image one), whichever way you run Act-CI, as Act-CI has no `konro` command.
   - **Act-CI 0.3.0 or older:** it has no `backup` command and no **Backup** page (there, `act-ci backup` would start a second server too, and write nothing). Copy the database with SQLite's online backup instead, which is safe while Act-CI runs. It writes a plain copy of `act_ci.db`, which you'd put back by hand if you go back to Act-CI (step 5). The same for both installs:
     ```bash
     BACKUP_DIR="$HOME/konro-backups"
     mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
     FILE="$BACKUP_DIR/act-ci-backup-$(date -u +%Y%m%dT%H%M%SZ).db"
     docker compose -p act-ci exec -T web python3 -c '
     import os, shutil, sqlite3, sys, tempfile
     fd, copy = tempfile.mkstemp(suffix=".db")
     os.close(fd)
     try:
         src = sqlite3.connect("file:/data/act_ci.db?mode=rw", uri=True)
         dst = sqlite3.connect(copy)
         src.backup(dst)
         dst.close()
         src.close()
         with open(copy, "rb") as f:
             shutil.copyfileobj(f, sys.stdout.buffer)
     finally:
         os.remove(copy)
     ' > "$FILE.partial" && mv "$FILE.partial" "$FILE"
     chmod 600 "$BACKUP_DIR"/*.db
     ```
     The copy is made in the container's temporary folder and deleted once it's sent. This also works on 0.4.0 and 0.4.1, if you'd rather have a plain copy.

   Then check `.env` as in [Before you update](#before-you-update) step 3: Konro's Compose files pass on settings that Act-CI's ignored.
2. Keep the same project name (`-p act-ci`, or whatever yours is), volumes and `.env`, including the password, CSRF secret and master key values. Keep the `ACT_CI_*` names too while you may still go back: Konro reads both prefixes, but Act-CI reads only `ACT_CI_*`. A setting you rename to `KONRO_*`, or add under that name, as these guides write them, would be lost to Act-CI, so going back renames them first (step 5).
3. Get Konro, depending on how you run Act-CI:
   - **Act-CI built from source:** in your clone, follow [Update a source build](#update-a-source-build) from its step 2. Note the tag or commit you're on first (`git describe --tags`, such as `v0.4.1`): that's your way back.
   - **Act-CI from the published image:** use [Update the published image](#update-the-published-image) with the verified Konro release digest from [GitHub Releases](https://github.com/Oni-giri/Konro/releases). Check that the selected version is 0.5.0 or later before starting the services. If the release is unavailable, you can build Konro from source next to the previous install instead. Clone the repository into a new folder, copy your `.env` into it without its image pin, and start it under the same project name, so it uses the same volumes. **Leave your Act-CI folder as it is**: it's your way back (step 5).

     **Built from source**, from your Act-CI install (use its folder in place of `~/act-ci`):
     ```bash
     git clone https://github.com/Oni-giri/Konro.git ~/konro-src
     touch ~/konro-src/.env && chmod 600 ~/konro-src/.env
     grep -Ev '^[[:space:]]*(KONRO|ACT_CI)_IMAGE=' ~/act-ci/.env > ~/konro-src/.env
     grep -Eq '^[[:space:]]*(KONRO|ACT_CI)_ALLOW_DIND_JOBS=[^[:space:]]' ~/konro-src/.env \
       || echo 'KONRO_ALLOW_DIND_JOBS=0' >> ~/konro-src/.env
     cd ~/konro-src
     docker compose -p act-ci up -d --build
     curl -fsS http://127.0.0.1:8755/healthz
     docker compose -p act-ci exec -T web konro --version
     ```
     The first `grep` copies every line except `KONRO_IMAGE` and `ACT_CI_IMAGE`, the published image's pin: a source build doesn't use it, and `docker-compose.multi.yml` would run that Act-CI image instead of your build. The next line turns Docker inside workflow jobs off before Konro first starts, unless `.env` already sets it: the published file's default is off, but `docker-compose.yml` lets you allow it (the per-repository switch) unless `.env` says `0`. Set it to `1` only if a repository you fully trust needs Docker in its jobs. The last line prints `Konro …` (Act-CI has no `konro` command). If you changed your Act-CI Compose file, carry the changes over: a different address or port as `KONRO_LISTEN_HOST` and `KONRO_LISTEN_PORT` in `~/konro-src/.env` (not as `ports` in an override file, see [Publish on another address](#publish-on-another-address)), and anything else, such as extra mounts, in a `docker-compose.override.yml` in `~/konro-src`. From now on, use the source-build commands in this guide.
4. Reload any open admin tab: the pages change from the old server-rendered ones to Konro's.
5. **To go back to Act-CI**, drain, then start your Act-CI install again:
   - If you used published images throughout, follow the published-image steps in [Roll back an update](#roll-back-an-update). Restore the old Compose file, settings and pre-upgrade backup before starting the old service.
   - If it was built from source, follow [Roll back an update](#roll-back-an-update) with the tag or commit you noted. Its step 2 renames the `KONRO_*` settings in `.env` back to `ACT_CI_*` before Act-CI starts. In step 3, put back the pre-upgrade backup you made in step 1 above.
   - If it ran the published image and you moved to a source build, start it again from its own folder, which you left as it was. Its `.env` is the one Act-CI used, with the `ACT_CI_*` names it reads: a setting you changed or added since only in `~/konro-src/.env`, such as a new admin password, isn't in it, so copy it over under its `ACT_CI_*` name. It recreates `web` and the other services from Act-CI's Compose file and image, on the same volumes. Restore the pre-upgrade backup before starting any version of Act-CI. First, stop Konro's `web` (**Built from source**, in `~/konro-src`: `docker compose -p act-ci stop web`), then follow step 3 of [Roll back an update](#roll-back-an-update) from your Act-CI folder with the old image and your backup. Then start Act-CI:

     **Published image**, in your Act-CI folder:
     ```bash
     cd ~/act-ci
     docker compose -p act-ci -f docker-compose.vps.yml up -d
     curl -fsS http://127.0.0.1:8755/healthz
     ```

   **Rollback discards runs and settings changed after the backup.** Konro migrates even a 0.4.1 database (schema 22). Keep the upgraded database separately before restoring, together with the version and key it uses. Never start the older server against the upgraded database.

## Roll back an update

If an update misbehaves, wait for active runs to finish. Rollback to a version with an older schema may need the pre-upgrade backup. Rollback uses only what the update steps had you keep: the commit you noted (source build), the `.before-update` files (published image), and the backup.

1. **Stop `web`:**
   - Built from source, in your clone: `docker compose -p act-ci stop web`
   - Published image, in `~/konro`: `docker compose -p act-ci -f docker-compose.vps.yml stop web`
2. **Go back to the previous version:**
   - Built from source: check out the commit you noted, then rebuild every service without starting them:
     ```bash
     git checkout <the commit you noted>
     docker compose -p act-ci build
     ```
     **Back to Act-CI**, which is the case if `grep -c KONRO_ docker-compose.yml` now prints `0` (every tag up to `v0.4.1`): Act-CI reads only `ACT_CI_*` settings, so rename the `KONRO_*` lines in `.env` back first. Otherwise Act-CI starts without the admin password, master key or `ALLOW_DIND_JOBS=0` you set under the new name: its `docker-compose.yml` turns Docker inside jobs back on, and with `docker-compose.multi.yml` a master key kept only in `.env` is lost: Act-CI makes a new one that can't read your saved secrets. This keeps a copy as `.env.konro`, then writes each `KONRO_X` line as `ACT_CI_X`, in place of any `ACT_CI_X` line, as Konro used them (an empty `KONRO_X` line is dropped instead, as Konro used `ACT_CI_X` then):
     ```bash
     cp .env .env.konro
     awk '{ name = ""; konro = 0; legacy = 0; blank = 0; eq = index($0, "=")
       if (eq) { name = substr($0, 1, eq - 1); sub(/^[[:space:]]*(export[[:space:]]+)?/, "", name)
         konro = sub(/^KONRO_/, "", name); if (!konro) legacy = sub(/^ACT_CI_/, "", name)
         blank = substr($0, eq + 1) ~ /^[[:space:]]*("[[:space:]]*"|\047[[:space:]]*\047)?[[:space:]]*$/ } }
       NR == FNR { if (konro && !blank) given[name] = 1; next }
       konro && !(name in given) { next }
       legacy && (name in given) { next }
       konro { sub(/KONRO_/, "ACT_CI_") }
       { print }' .env.konro .env.konro > .env
     grep -nE '^[[:space:]]*(export[[:space:]]+)?KONRO_' .env
     ```
     The last line must print nothing. `.env.konro` holds the same secrets as `.env`, and Act-CI's `.gitignore` lists neither, so don't commit them.
   - Published image: restore the Compose file and `.env` you saved, with the previous image pin and key values, under the names the previous version reads. Redo any setting you changed since the update, under its `ACT_CI_*` name if the previous version is Act-CI (its Compose file has no `KONRO_`):
     ```bash
     cp docker-compose.vps.yml.before-update docker-compose.vps.yml
     cp .env.before-update .env
     ```
   - Moved from an Act-CI published image to a source build: see step 5 of [Upgrade from Act-CI](#upgrade-from-act-ci) instead.

   Use the same project name and volumes.
3. **If the upgrade ran a schema migration**, restore the pre-upgrade database backup with that previous version. Don't restore with the new one: it would upgrade the database again. If the previous version has the `restore` command (Act-CI 0.4.0 and later) and your backup is a `.tar.gz`, follow step 2 of [Restore a backup](#restore-a-backup); when back on Act-CI 0.4.0 or 0.4.1 (source build or published image), write `act-ci restore` in place of `konro restore`. Otherwise copy the database in by hand. Set `BACKUP` to your backup: a `.tar.gz` backup, whose `act_ci.db` is extracted, or a plain copy of `act_ci.db`, such as the `act-ci-backup-….db` file [Upgrade from Act-CI](#upgrade-from-act-ci) makes for Act-CI 0.3.0 or older. Like a restore, the command sends it into the container on standard input:
   - Built from source:
     ```bash
     BACKUP="$HOME/konro-backups/konro-backup-20261209T101500Z.tar.gz"
     docker compose -p act-ci run --rm -T --no-deps --entrypoint /bin/sh \
       -e BACKUP="$BACKUP" web -ec '
         rm -f /data/act_ci.db-wal /data/act_ci.db-shm
         case "$BACKUP" in
           *.tar.gz) tar -xzf - -C /data act_ci.db ;;
           *) cat > /data/act_ci.db ;;
         esac
         chmod 600 /data/act_ci.db
       ' < "$BACKUP"
     ```
   - Published image:
     ```bash
     BACKUP="$HOME/konro-backups/konro-backup-20261209T101500Z.tar.gz"
     docker compose -p act-ci -f docker-compose.vps.yml run --rm -T --no-deps --entrypoint /bin/sh \
       -e BACKUP="$BACKUP" web -ec '
         rm -f /data/act_ci.db-wal /data/act_ci.db-shm
         case "$BACKUP" in
           *.tar.gz) tar -xzf - -C /data act_ci.db ;;
           *) cat > /data/act_ci.db ;;
         esac
         chmod 600 /data/act_ci.db
       ' < "$BACKUP"
     ```
4. **Start every service** and check it:
   - Built from source:
     ```bash
     docker compose -p act-ci up -d
     curl -fsS http://127.0.0.1:8755/healthz
     ```
   - Published image:
     ```bash
     docker compose -p act-ci -f docker-compose.vps.yml up -d
     curl -fsS http://127.0.0.1:8755/healthz
     ```

The next [source-build update](#update-a-source-build) starts with `git switch main`, which takes the clone off the commit you rolled back to.

## Change a setting

Every setting in the [configuration reference](configuration.md#environment-variables) can go in the `.env` file next to your Compose file, except the few the Compose file sets itself (listed under the table). Check for active runs first ([Before you update](#before-you-update) step 1), as a restart fails them. Then change the line in `.env` and restart, so Konro reads it:

- **Built from source**, in your clone: `docker compose -p act-ci up -d`
- **Published image**, in `~/konro`: `docker compose -p act-ci -f docker-compose.vps.yml up -d`

Some settings need more than that: measure before raising `KONRO_CONCURRENT_JOBS`, as [Parallel jobs](queue.md#parallel-jobs) explains, and change the address and port as [Publish on another address](#publish-on-another-address) explains.

## How Compose combines the two setting names

For host-side settings such as `KONRO_IMAGE`, `KONRO_LISTEN_HOST` and `KONRO_LISTEN_PORT`, Compose uses the first nonempty value from `KONRO_*`, then `ACT_CI_*`, then the file's default. Use an empty value or remove the line to fall back. Compose treats a quoted whitespace-only value as set. Use empty values for Compose settings and use `0` when you intend to turn a numeric option off.

For the admin password, master key and CSRF secret, the container receives both spellings. Konro ignores whitespace-only values and uses a nonblank `KONRO_*` value ahead of its corresponding `ACT_CI_*` value. The pre-Konro image reads only the legacy names. The VPS and multi-slot files pass new settings through to that image and refuse to start it if the two names would produce different credentials. Act-CI reads only the `ACT_CI_*` names: when going back to it, keep that spelling, or give both names the same value ([Roll back an update](#roll-back-an-update) step 2 renames them).
