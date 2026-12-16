[Konro](../README.md) / [Documentation](README.md)

# Running Konro on a Private VPS or Home Server

Use a private Linux server with Git, Docker, and Docker Compose. This setup builds Konro from source and binds it to the server's loopback address.

## 1. Start Konro

```bash
git clone https://github.com/Oni-giri/Konro.git
cd Konro
```

Create a `.env` file in the checkout. Replace the placeholder with a long random password before starting the server.

```bash
umask 077
cat > .env <<'EOF'
KONRO_ADMIN_PASSWORD=replace-with-a-long-random-password
KONRO_LISTEN_HOST=127.0.0.1
KONRO_ALLOW_DIND_JOBS=0
EOF
```

> [!IMPORTANT]
> Run trusted code only. Compose runs a privileged Docker sidecar for jobs. Never mount the host Docker socket. Leave Docker access inside jobs disabled unless you fully trust the repository and everyone who can run its workflows.

```bash
docker compose -p konro up -d --build
curl -fsS http://127.0.0.1:8755/healthz
```

Once the health check returns `{"status":"ok"}`, [run your first workflow](../README.md#run-your-first-workflow). For more settings, see [configuration](configuration.md).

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

### Direct connections

The web container listens on port 8080. Docker publishes it at `127.0.0.1:8755` by default. If you change `KONRO_LISTEN_HOST` to a non-loopback address, Konro requires `KONRO_ADMIN_PASSWORD` to start.

## 3. Backups (Database **and** Master Key)

Keep a database backup and a separate copy of the master key. Without the key, Konro cannot recover saved credentials, workflow secrets, or private overlays.

- If you set `KONRO_MASTER_KEY`, save its value in a password manager.
- Otherwise, save the generated `/data/master.key` from the web container in a secure location. The **Backup** page shows the key ID so you can match it to the backup.

### Make a backup

- **Admin pages:** open **Backup** and select **Download backup**. Only one backup is made at a time.
- **Command line** (for example from cron):
  ```bash
  umask 077
  BACKUP_DIR="$HOME/konro-backups"
  mkdir -p "$BACKUP_DIR" && chmod 700 "$BACKUP_DIR"
  FILE="$BACKUP_DIR/konro-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
  docker compose -p konro exec -T web \
    konro backup --out - > "$FILE.partial" && mv "$FILE.partial" "$FILE"
  chmod 600 "$BACKUP_DIR"/*.tar.gz
  ```
  `--out` also takes a file or folder path inside the container, such as `--out /data/backups/` (the folder must exist).

The backup is a `.tar.gz` file with:

- `act_ci.db`: a consistent copy of the database made with SQLite's `VACUUM INTO`, while runs keep writing. Secrets in it stay encrypted.
- `manifest.json`: the Konro version, schema version, time, a checksum of the database and the Key ID, signed with a key derived from the master key (an HMAC).

It does **not** include the master key, run artifacts or the dependency cache kept in the data folder, `/data/slots` (temporary workspaces), or `dind-storage` (Docker images can be pulled again). It does include repository URLs, run logs and hashed API tokens, so keep it private and store it off the VPS. Keep the backup storage as safe from changes as the server itself: the signature stops a changed backup from being restored, but someone who can delete or replace your backups can still lose them for you. Each backup is recorded in the **Activity log** (`backup.download` or `backup.create`).

### Restore a backup

`konro restore FILE` checks everything before it changes anything:

- the file is a Konro backup, signed with the master key in place (a backup changed after it was made, or made before backups were signed, is refused), and the database matches its checksum,
- the database has no triggers or views Konro doesn't make,
- SQLite's `PRAGMA integrity_check` passes,
- the backup does not require a newer version of Konro,
- the master key in place can decrypt the backup's secrets (it says so clearly if not).

It refuses to run while Konro is running on the same data folder. Then it moves the current database aside as `/data/act_ci.db.before-restore-<time>` (with its `-wal` and `-shm` files, also when `act_ci.db` itself is missing) and puts the backup in its place.

1. [Drain the queue](queue.md#drain-before-a-restart), wait for active jobs to finish, then stop `web`.
   ```bash
   docker compose -p konro stop web
   ```
2. **Restore** (the backup's folder is mounted read-only at `/backup`):
   ```bash
   docker compose -p konro run --rm -T --no-deps \
     -v "$HOME/konro-backups:/backup:ro" web \
     konro restore /backup/konro-backup-20261209T101500Z.tar.gz
   ```
   On a new server, put the original master key in place before running the restore command.
3. **Start `web`:**
   ```bash
   docker compose -p konro up -d web
   curl -fsS http://127.0.0.1:8755/healthz
   ```

Runs that were active when the backup was made show as failed (`Run interrupted by service restart`), and runs that were queued start again.
