[Konro](../README.md) / [Documentation](README.md)

# Configuration

- [Setting values](#setting-values)
- [Python CLI](#python-cli)
- [Environment variables](#environment-variables)

For a new installation, start with the [quickstart](../README.md#quickstart). For a remote server, read [admin access](security.md#who-can-open-the-admin-pages) before opening a port.

## Setting values

Set `KONRO_*` variables in the environment or in a `.env` file beside your Compose file. Use `0` to disable a numeric option that supports it. Leave optional settings unset to use their defaults.

If you supply `KONRO_MASTER_KEY` or `KONRO_CSRF_SECRET`, use a separate random value for each, at least 16 characters long excluding surrounding whitespace. [Back up the master key separately](vps.md#3-backups-database-and-master-key).

## Python CLI

Install the Python package in a virtual environment with `python -m pip install .`. Run `konro --help` to see the available commands. To run the server directly with `konro`, first configure a [dedicated Docker daemon](security.md#dedicated-docker-daemon).

## Environment variables

| Variable | Default (Compose / Python) | Purpose |
| --- | --- | --- |
| `KONRO_ADMIN_PASSWORD` | unset | **Recommended.** Requires a password to open the admin pages. `/api/*` and `/mcp` still use bearer tokens, and `/healthz` stays open. Without a password, see [Who can open the admin pages](security.md#who-can-open-the-admin-pages). |
| `KONRO_LOGIN_PROXIES` | unset | Only used without a password. Proxies that **check logins themselves**, as a comma-separated list of IP addresses, networks such as `10.0.0.0/24`, or `gateway` for the container's default gateway. **Every request from these addresses can open the admin pages**, so never include an address that jobs can use. If the proxy runs on this computer, make sure jobs can't reach Konro through another one there. |
| `KONRO_PUBLISHED_HOST` | `KONRO_LISTEN_HOST` (`127.0.0.1`) in Compose | Host address published by Compose. If set to a non-loopback address without `KONRO_ADMIN_PASSWORD`, Konro refuses to start. |
| `KONRO_ALLOW_DIND_JOBS` | `0` in `docker-compose.vps.yml`, `docker-compose.multi.yml` and when unset / `1` in `docker-compose.yml` | Enables the per-repository **Allow Docker inside workflow jobs** toggle on the Repos page (exposing the isolated DinD sidecar daemon and shared temp mounts to workflow steps). **Jobs of a repository with it on can probably take over the server**, including the master key, the database and every repository's secrets, because the sidecar is privileged. Only allow it for repositories you fully trust. |
| `KONRO_JOB_ALLOWED_NETWORKS` | unset | Private IP addresses or networks that **every** repository's jobs may reach, separated by commas, such as `192.168.1.20, 10.0.5.0/24`. See [What jobs can reach on the network](security.md#what-jobs-can-reach-on-the-network). |
| `KONRO_DEFAULT_RUNNER_IMAGE` | `catthehacker/ubuntu:act-22.04` | Default runner image pre-filled for new repositories (for non-root GitHub Actions parity, use `ghcr.io/catthehacker/ubuntu:runner-24.04`). |
| `KONRO_CONCURRENT_JOBS` | `1` | How many jobs of one run `act` runs at the same time. Each extra job needs its own RAM, so measure first: see [Running a run's jobs in parallel](queue.md#parallel-jobs). |
| `KONRO_PRUNE_UNTIL` | `168h` | How long an image can go unused before image cleanup (every 6 hours) deletes it from a slot's Docker. An image counts as used when a run creates a container from it, so an image used at least once a week is never deleted. An image no run has used yet counts from when Konro first saw it. Images in use are never deleted. Unused build cache older than this is also deleted. |
| `KONRO_RAM_BUDGET_MB` | unset | RAM in MB that all running runs may share. Set it together with `KONRO_CPU_BUDGET` to enforce [RAM and CPU limits](queue.md#ram-and-cpu-limits). |
| `KONRO_CPU_BUDGET` | unset | CPU cores that all running runs may share. |
| `KONRO_DEFAULT_RUN_RAM_MB` | `4096` | RAM limit for a run when nothing else sets one (only with a budget). |
| `KONRO_DEFAULT_RUN_CPUS` | `2` | CPU limit for a run when nothing else sets one (only with a budget). |
| `KONRO_GITHUB_POLL_SECONDS` | `60` | How often Konro checks GitHub for new pull request commits, in seconds (at least 15). Only used for repositories with **Run new PR commits** turned on. |
| `KONRO_CACHE_MAX_MB` | `0` (off) | Maximum total size of saved dependency caches, in MiB, for example `5120`. In Compose, also set `COMPOSE_PROFILES=cache`. See [Dependency cache](storage.md#dependency-cache). |
| `KONRO_CACHE_DIR` | `/var/run/actci-cache` in Compose / unset | Folder shared only between `web` and the cache and artifact proxies. `web`'s cache server and artifact relay listen there, and each proxy writes the address jobs use to reach it. |
| `KONRO_RUN_WAIT_MAX_SECONDS` | `300` | The longest one [wait for a run](api.md#wait-for-a-run-to-finish) call may wait, in seconds. Longer requests are lowered to this. |
| `KONRO_RUN_WAIT_MAX_WAITERS` | `100` | How many wait calls may wait at the same time (each token at most 10). Calls over the limit return the current status at once. `0` turns waiting off. |
| `KONRO_CACHE_ADDRESS` | unset | Only for setups without a cache proxy. An IPv4 address on the server running Konro that jobs can reach, but that isn't public. Konro's cache server listens there, on a random port, instead of in `KONRO_CACHE_DIR`. |
| `KONRO_ARTIFACTS_MAX_MB` | `0` (off) | Keep the files runs upload with `actions/upload-artifact`, up to this many MiB in total, for example `2048`. Also starts `act`'s artifact server. In Compose, also set `COMPOSE_PROFILES=artifacts`. See [Run artifacts](storage.md#run-artifacts). |
| `KONRO_ARTIFACTS_RUN_MAX_MB` | `100` | The most one run can keep, in MiB. Never more than `KONRO_ARTIFACTS_MAX_MB`. |
| `KONRO_ARTIFACTS_DAYS` | `7` | Days after a run ends that its artifacts are deleted. `0` keeps them until newer runs need the room. |
| `KONRO_ARTIFACTS_VIEWER_DOWNLOAD` | `0` | `1` lets viewer tokens download kept artifacts, not only list them. Konro can't hide secrets inside artifact files (such as Playwright traces with logins), so by default only operators and admins download them. |
| `KONRO_RUNNER_BUILD_MAX_MB` | `8192` | The largest runner image Konro uses when it [builds one from a repository](runners.md#build-the-runner-image-from-the-repository), in MiB. A larger image is deleted, and the repository's setting decides whether the run uses the default runner image or fails. `0` means no limit. |
