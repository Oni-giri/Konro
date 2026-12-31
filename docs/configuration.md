[Konro](../README.md) / [Documentation](README.md)

# Configuration

- [Setting values](#setting-values)
- [Python CLI](#python-cli)
- [Environment variables](#environment-variables)

For a new installation, start with the [quickstart](../README.md#quickstart). For a remote server, read [admin access](security.md#who-can-open-the-admin-pages) before opening a port.

## Setting values

Set `KONRO_*` variables in the environment, or in a `.env` file beside your Compose file. The Compose files pass every setting in the [table below](#environment-variables) on to Konro, except the few they set themselves (listed under the table). Leave optional settings unset to use their defaults, and use `0` to turn off a numeric option that allows it.

Konro accepts `KONRO_*` environment settings and the corresponding `ACT_CI_*` aliases. The application uses the first nonblank value in that order. Unset, empty and whitespace-only application values fall through to the other name or the default. Explicit values such as `0` still take precedence. For example, `KONRO_CACHE_MAX_MB=0` overrides `ACT_CI_CACHE_MAX_MB=5120`, while an empty `KONRO_ADMIN_PASSWORD` leaves a configured `ACT_CI_ADMIN_PASSWORD` in use. The aliases are there so existing installations keep working: you can rename their settings later, keeping passwords and keys identical. The release before Konro reads only the old names, so going back to it means renaming them back first, as [Roll back an update](vps.md#roll-back-an-update) step 2 shows.

If you set `KONRO_MASTER_KEY` or `KONRO_CSRF_SECRET`, use a separate random value for each, at least 16 characters long excluding surrounding whitespace; Konro refuses to start with a shorter one. With legacy settings shorter than 16 characters, Konro continues to use the file-based master key or derived CSRF secret. [Back up the master key separately](vps.md#back-up-konro).

The Compose files also accept both names. Use an empty value to fall back during Compose interpolation. See [how Compose combines the two names](vps.md#how-compose-combines-the-two-setting-names).

## Python CLI

Install the Python package (Python 3.11 or newer) in a virtual environment with `python -m pip install .`, after [building the web app](development.md#web-app-frontend) into it. Run `konro` to start the server, or `konro --help` for help. It listens on every network interface at port 8080 (`0.0.0.0:8080`), not at the `127.0.0.1:8755` the examples use, so set `KONRO_HOST=127.0.0.1` unless a proxy in front of it needs another address, and `KONRO_PORT` for another port. The API and MCP accept bearer tokens from any address that can reach it. The `act-ci` command and `python -m act_ci` still work. Before you run the server directly, give it a [dedicated Docker daemon](security.md#dedicated-docker-daemon).

`konro backup --out FILE` writes a backup of the database (`--out -` writes it to standard output), and `konro restore FILE` restores one; see [backups and restore](vps.md#back-up-konro).

For a Python installation upgrade, use a fresh virtual environment and point Konro to the same data directory and isolated Docker sidecar.

## Environment variables

Optional settings for standalone Linux and Docker Compose installations. Leave them unset on Umbrel, where Umbrel's own proxy handles authentication and isolates the app.

| Variable | Default (Compose / Python) | Purpose |
| --- | --- | --- |
| `KONRO_HOST` | `0.0.0.0` | The address the server listens on. With the Python CLI, use `127.0.0.1` unless a proxy needs another. Compose always listens on `0.0.0.0` inside the container and publishes `KONRO_LISTEN_HOST` instead (see below). |
| `KONRO_PORT` | `8080` | The port the server listens on. Compose publishes it at `KONRO_LISTEN_PORT` (`8755`). |
| `KONRO_ADMIN_PASSWORD` | unset | **Recommended.** Requires a password to open the admin pages. `/api/*` and `/mcp` still use bearer tokens, and `/healthz` stays open. Without a password, see [Who can open the admin pages](security.md#who-can-open-the-admin-pages). |
| `KONRO_LOGIN_PROXIES` | unset | Only used without a password. Proxies that **check logins themselves**, as a comma-separated list of IP addresses, networks such as `10.0.0.0/24`, or `gateway` for the container's default gateway. **Every request from these addresses can open the admin pages**, so never include an address that jobs can use. If the proxy runs on this computer, make sure jobs can't reach Konro through another one there. |
| `KONRO_PUBLISHED_HOST` | `KONRO_LISTEN_HOST` (`127.0.0.1`) in Compose / unset on Umbrel | Host address published by Compose. If set to a non-loopback address without `KONRO_ADMIN_PASSWORD`, Konro refuses to start. |
| `KONRO_ALLOW_DIND_JOBS` | `0` in `docker-compose.vps.yml`, `docker-compose.multi.yml` and when unset / `1` in `docker-compose.yml` | Enables the per-repository **Allow Docker inside workflow jobs** switch on the **Repositories** page (exposing the isolated DinD sidecar daemon and shared temp mounts to workflow steps). **Jobs of a repository with it on can probably take over the server**, including the master key, the database and every repository's secrets, because the sidecar is privileged. Only allow it for repositories you fully trust. Disabled (`0`) when omitted on Umbrel. `docker-compose.vps.yml` and `docker-compose.multi.yml` set it to `1` up to 0.2.1, so check this when you update. |
| `KONRO_JOB_ALLOWED_NETWORKS` | unset | Private IP addresses or networks that **every** repository's jobs may reach, separated by commas, such as `192.168.1.20, 10.0.5.0/24`. See [What jobs can reach on the network](security.md#what-jobs-can-reach-on-the-network). |
| `KONRO_DEFAULT_RUNNER_IMAGE` | `catthehacker/ubuntu:act-22.04` | Default runner image pre-filled for new repositories (for non-root GitHub Actions parity, use `ghcr.io/catthehacker/ubuntu:runner-24.04`). |
| `KONRO_CONCURRENT_JOBS` | `1` | How many jobs of one run `act` runs at the same time. Each extra job needs its own RAM, so measure first: see [Parallel jobs](queue.md#parallel-jobs). |
| `KONRO_OVERFLOW_PROVIDER` | unset | Set to `daytona` to enable [rented machines](queue.md#rented-machines). Each repository also needs to opt in. |
| `KONRO_OVERFLOW_API_KEY` | unset | Daytona project key for the server. Inject through the server environment. |
| `KONRO_OVERFLOW_IMAGE` | unset | Trusted Docker-in-Docker image name or ID already registered on Daytona. Omit to pull `docker:27-dind` automatically. |
| `KONRO_OVERFLOW_CPUS` | `4` | vCPUs per machine. |
| `KONRO_OVERFLOW_RAM_MB` | `8192` | Memory in MiB per machine. |
| `KONRO_OVERFLOW_MAX_MACHINES` | `2` | Maximum number of rented machines running at once. |
| `KONRO_OVERFLOW_AFTER_SECONDS` | `120` | Minimum time in the queue before a run can use a rented machine. |
| `KONRO_OVERFLOW_MAX_HOURS` | `100` | Machine hours per UTC calendar month. Set to `0` to pause rentals. |
| `KONRO_PRUNE_UNTIL` | `168h` | How long an image can go unused before image cleanup (every 6 hours) deletes it from a slot's Docker. An image counts as used when a run creates a container from it, so an image used at least once a week is never deleted. An image no run has used yet counts from when Konro first saw it. Images in use are never deleted. Unused build cache older than this is also deleted. |
| `KONRO_RAM_BUDGET_MB` | `6144` in `docker-compose.multi.yml` / unset | RAM in MB that all running runs may share. Set it together with `KONRO_CPU_BUDGET` to enforce [RAM and CPU limits](queue.md#ram-and-cpu-limits). |
| `KONRO_CPU_BUDGET` | `4` in `docker-compose.multi.yml` / unset | CPU cores that all running runs may share. |
| `KONRO_DEFAULT_RUN_RAM_MB` | `4096` | RAM limit for a run when nothing else sets one (only with a budget). |
| `KONRO_DEFAULT_RUN_CPUS` | `2` | CPU limit for a run when nothing else sets one (only with a budget). |
| `KONRO_GITHUB_POLL_SECONDS` | `60` | How often Konro checks GitHub for new pull request commits, in seconds (at least 15). Only used for repositories with **Run new PR commits** turned on. |
| `KONRO_CACHE_MAX_MB` | `0` (off) | Maximum total size of saved dependency caches, in MiB, for example `5120`. In Compose, also set `COMPOSE_PROFILES=cache`. See [Dependency cache](storage.md#dependency-cache). |
| `KONRO_CACHE_DIR` | `/var/run/actci-cache` in Compose / unset | Folder shared only between `web` and the cache and artifact proxies. `web`'s cache server and artifact relay listen there, and each proxy writes the address jobs use to reach it. |
| `KONRO_RUN_WAIT_MAX_SECONDS` | `300` | The longest one [wait for a run](api.md#wait-for-a-run-to-finish) call may wait, in seconds. Longer requests are lowered to this. |
| `KONRO_RUN_WAIT_MAX_WAITERS` | `100` | How many wait calls may wait at the same time (each token at most 10). Calls over the limit return the current status at once. `0` turns waiting off. |
| `KONRO_CACHE_ADDRESS` | unset | Only for setups without a cache proxy, so the Compose files don't pass it. An IPv4 address on the server running Konro that jobs can reach, but that isn't public. Konro's cache server listens there, on a random port, instead of in `KONRO_CACHE_DIR`. |
| `KONRO_ARTIFACTS_MAX_MB` | `0` (off) | Keep the files runs upload with `actions/upload-artifact`, up to this many MiB in total, for example `2048`. Also starts `act`'s artifact server. In Compose, also set `COMPOSE_PROFILES=artifacts`. See [Run artifacts](storage.md#run-artifacts). |
| `KONRO_ARTIFACTS_RUN_MAX_MB` | `100` | The most one run can keep, in MiB. Never more than `KONRO_ARTIFACTS_MAX_MB`. |
| `KONRO_ARTIFACTS_DAYS` | `7` | Days after a run ends that its artifacts are deleted. `0` keeps them until newer runs need the room. |
| `KONRO_ARTIFACTS_VIEWER_DOWNLOAD` | `0` | `1` lets viewer tokens download kept artifacts, not only list them. Konro can't hide secrets inside artifact files (such as Playwright traces with logins), so by default only operators and admins download them. |
| `KONRO_RUNNER_BUILD_MAX_MB` | `8192` | The largest runner image Konro uses when it [builds one from a repository](runners.md#build-the-runner-image-from-the-repository), in MiB. A larger image is deleted, and the repository's setting decides whether the run uses the default runner image or fails. `0` means no limit. |
| `KONRO_MAX_SKIP_WAIT_SECONDS` | `900` | Only with a RAM and CPU budget. How long smaller runs may start ahead of a run that doesn't fit yet, before Konro saves space for it. See [Sharing the queue fairly](queue.md#sharing-the-queue-fairly). |
| `KONRO_METRICS_SAMPLE_INTERVAL_SECONDS` | `2` | How often Konro samples the RAM and CPU of a run's containers. See [where time and RAM go](api.md#where-time-and-ram-go). |
| `KONRO_ENABLE_WORKER` | `1` | `0` turns off the worker that starts queued runs and schedules. |
| `KONRO_ARTIFACT_SERVER` | unset | `1` starts `act`'s artifact server without keeping artifacts. See [Run artifacts](storage.md#run-artifacts). |
| `KONRO_MASTER_KEY` | unset | The key that encrypts saved credentials and secrets. Without it, Konro makes `master.key` in the data folder. See [Setting values](#setting-values) and [backups](vps.md#back-up-konro). |
| `KONRO_CSRF_SECRET` | unset | The secret for the admin pages' CSRF tokens. Without it, Konro derives one. |
| `KONRO_DATA_DIR` | `/data` in Compose / `./data` | Where Konro keeps its database, `master.key`, kept artifacts and the dependency cache. |
| `KONRO_DOCKER_HOST`, `KONRO_DOCKER_HOSTS` | the sidecar's socket in Compose | The Docker daemon of each slot, one address per slot in `KONRO_DOCKER_HOSTS`. Only ever a [dedicated daemon](security.md#dedicated-docker-daemon): Konro deletes every container on it. |

The three Compose files pass every setting above to Konro, under either name, except the ones that describe the stack itself, which they set: `KONRO_HOST`, `KONRO_PORT`, `KONRO_DATA_DIR`, `KONRO_CACHE_DIR`, `KONRO_PUBLISHED_HOST`, `KONRO_DOCKER_HOST` and `KONRO_DOCKER_HOSTS` (always the stack's own private sidecars), plus `KONRO_CACHE_ADDRESS`. To change one of those, override the `web` service's `environment`: in a source build, in a `docker-compose.override.yml` next to `docker-compose.yml` (Compose reads it whenever you don't pass `-f`, and `git pull` leaves it alone); with the published image, in your copy of `docker-compose.vps.yml` ([updates](vps.md#update-the-published-image) say how to keep your changes). An empty value in `.env` counts as unset, so the file's default applies.

Compose itself also reads `KONRO_LISTEN_HOST` (default `127.0.0.1`) and `KONRO_LISTEN_PORT` (default `8755`) for the address it publishes, and `docker-compose.vps.yml` and `docker-compose.multi.yml` read `KONRO_IMAGE` for the image to run. See [how Compose combines the two names](vps.md#how-compose-combines-the-two-setting-names).

On Linux with glibc (as in the image), Konro fixes glibc's `malloc` mmap and trim thresholds at 128 KiB when it starts, so memory freed after reading large logs goes back to the system. `MALLOC_MMAP_THRESHOLD_`, `MALLOC_TRIM_THRESHOLD_` or those `GLIBC_TUNABLES`, if set, are kept instead.
