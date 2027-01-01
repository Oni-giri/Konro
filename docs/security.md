[Konro](../README.md) / [Documentation](README.md)

# Security and networking

- [Dedicated Docker daemon](#dedicated-docker-daemon)
- [Who can open the admin pages](#who-can-open-the-admin-pages)
- [What jobs can reach on the network](#what-jobs-can-reach-on-the-network)
- [Container options](#container-options)
- [On Umbrel](#on-umbrel)

## Dedicated Docker daemon

Use trusted code on a private network. Konro runs jobs on a privileged Docker-in-Docker sidecar and never needs the host Docker socket: never mount it. Restrict access to your LAN or Tailscale.

> **Warning:** Konro needs a Docker daemon that nothing else uses. Before and after each run, it **deletes every container** on that daemon, plus unused networks and volumes. The Compose files include a private one. If you run Konro another way, never set `KONRO_DOCKER_HOST` or `KONRO_DOCKER_HOSTS` to your own Docker or Podman. Konro ignores `DOCKER_HOST`.

If you opt a repository into [rented machines](queue.md#rented-machines), its checkout, Git history, workflow inputs and regular workflow secrets can reach a remote Docker host. The server's local job firewall does not apply there. Use a dedicated provider workspace with trusted members and restrict the provider key to machine operations. InstaBox jobs run on disposable machines with Vault disabled and no workspace Secrets selected.

## Who can open the admin pages

Anyone who can use the admin pages controls Konro, including every repository's secrets. Workflow jobs must never be able to open them, so Konro has two protections:

- **Separate networks:** in the included Compose files, jobs are on different networks from the web app. If you use your own Compose file, do the same: put each Docker sidecar on its own network, and keep `web` off it. Konro uses the sidecar's Docker through the shared socket file. The optional [dependency cache](storage.md#dependency-cache) and [artifact](storage.md#run-artifacts) proxies are the only other services on a jobs network, and they can only reach the cache and `act`'s artifact server.
- **Checks in the app:** without `KONRO_ADMIN_PASSWORD`, the admin pages only open if you connect directly from the same computer, using a local address such as `http://localhost:8755`. An SSH tunnel that ends on that computer works too. Other computers, other containers, other host names and requests that show they came through a proxy are refused. The only exception is a proxy listed in `KONRO_LOGIN_PROXIES`.

**If you use Tailscale Serve, Caddy, nginx or any other reverse proxy, set `KONRO_ADMIN_PASSWORD`.** Jobs may be able to reach a proxy on the same server, and some proxies don't show that they passed on a request. On Umbrel, keep **Require Umbrel login** on for Konro.

The API and MCP always need a bearer token.

The admin pages' own JSON endpoints, under `/admin/api`, follow the same rules as the pages and refuse bearer tokens. They're for the admin pages only: agents and scripts should use `/api/v1` or MCP. Requests there that change something also need the CSRF token from `/admin/api/session` (sent as `X-CSRF-Token`, with its cookie) and must come from the same site, and their bodies are limited to 1 MiB. These checks run before Konro reads the request body. The admin pages can't be shown inside another website (frame protection), so their buttons can't be clicked through a hidden frame.

## What jobs can reach on the network

Each Docker sidecar in the included Compose files has a firewall for jobs. Jobs can use DNS and the internet, but not:

- private networks: `10.0.0.0/8`, `172.16.0.0/12` and `192.168.0.0/16`, which includes this server through its Docker networks
- the tailnet and carrier-grade NAT: `100.64.0.0/10`
- link-local addresses, including cloud metadata: `169.254.0.0/16` (`169.254.169.254`) and `fe80::/10`
- IPv6 unique local addresses: `fc00::/7`, including `fd00:ec2::254` and Tailscale's IPv6 addresses

If a workflow needs a private service, such as a package server on your LAN, list its address in the repository's **Private networks jobs may reach** field on the **Repositories** page. Use `KONRO_JOB_ALLOWED_NETWORKS` for addresses every repository may reach, such as a private registry mirror. Before each run, Konro tells the sidecar which networks that run may reach. If the sidecar doesn't confirm within 20 seconds, the run fails without starting.

### Exceptions and limitations

- Jobs can still reach this server's public IP addresses, like anything else on the internet.
- When a run uses the [dependency cache](storage.md#dependency-cache), Konro also lets its jobs reach the cache's address on its one TCP port (usually the slot's cache proxy). You don't need to add an exception for it. Everything else on that network stays blocked.
- In the same way, while Konro [keeps run artifacts](storage.md#run-artifacts), each run's jobs may reach the slot's artifact proxy on its one TCP port. Fork pull request runs don't get this, so they can't upload artifacts.
- Job containers of repositories not allowed to use Docker inside workflow jobs run without the `NET_RAW` capability (act's `--container-cap-drop NET_RAW`), so they can't send hand-made packets. In those jobs `ping` doesn't work, nor do other tools that need raw sockets, such as `tcpdump`, `arping` or `nmap`'s SYN scan. act applies this to job containers only: service containers and Docker container actions may keep `NET_RAW`. Jobs of repositories allowed to use Docker keep it.
- Jobs of a repository allowed to use Docker inside workflow jobs can turn the firewall off, and the [container option checks](#container-options) don't apply to them.
- If the sidecar can't set up its firewall, it stops, and Compose restarts it. If only IPv6 rules fail, it turns IPv6 off for jobs.
- If you use your own Compose file, copy the sidecar's start-up script, including the part between `# >>> act-ci job firewall` and `# <<< act-ci job firewall`. Without it, jobs aren't blocked, and approved fork pull request runs fail without starting. The umbrelOS app needs the same change in its own Compose file.

## Container options

These rules apply to every run of a repository that isn't allowed to use Docker inside workflow jobs. `act` starts with `--container-options-policy restrict`, and Konro also checks what `act` will run, after any overlay files and replacement workflow are written. If a check fails, Konro refuses the run before `act` starts.

When you choose a workflow file, Konro checks that workflow. Otherwise it checks the workflows whose `on:` includes the run's event (`push` if none), and any whose `on:` it can't read. It also checks the local reusable workflows (`./.github/workflows/...`) they call. Reusable workflows from other repositories are allowed, but Konro can't check them: `act` fetches them itself, and only its `--container-options-policy restrict` limits their containers. Fork pull request runs refuse them.

### Allowed flags

Use these flags in `jobs.<job>.container.options` or a service's `options`. Konro rejects everything else, including `--privileged`, `--cap-add`, `--network`, `--pid`, `--device`, `--security-opt`, `--userns`, `-v`, and `--mount`.

| Purpose | Allowed options |
| --- | --- |
| Memory | `--shm-size`, `--memory` (`-m`), `--memory-swap`, `--memory-reservation`, `--memory-swappiness` |
| CPU | `--cpus`, `--cpu-shares` (`-c`), `--cpuset-cpus`, `--cpuset-mems`, `--cpu-period`, `--cpu-quota` |
| Other limits | `--blkio-weight`, `--pids-limit`, `--ulimit` |
| Process | `--env` (`-e`), `--user` (`-u`), `--workdir` (`-w`), `--entrypoint`, `--init`, `--stop-signal`, `--stop-timeout` |
| Identity | `--name`, `--label` (`-l`), `--platform`, `--hostname` (`-h`), `--domainname` |
| Networking | `--add-host`, `--dns`, `--dns-search`, `--dns-option`, `--expose`, `--network-alias` |
| Health checks | `--health-cmd`, `--health-interval`, `--health-retries`, `--health-timeout`, `--health-start-period`, `--health-start-interval`, `--no-healthcheck` |
| Filesystem | `--read-only`, `--tmpfs` except over `/`, `/proc`, `/sys`, `/dev`, `/run`, or `/var/run` |
| Interprocess communication | `--ipc` with `host`, `private`, `shareable`, or `none` |

`--ipc=host`, which Playwright recommends for Chromium, is fine: jobs run on the slot's Docker sidecar, so `host` is the sidecar's own IPC namespace, not the server's.

### Other workflow checks

- **Volumes.** Use named volumes (`name:/path`) or anonymous volumes (`/path`). Host folders and Docker socket mounts are refused.
- **Expressions.** Konro refuses expressions in `options` and `volumes`, expressions used as keys anywhere in a workflow (`act` evaluates them, and `${{ insert }}` can add a whole `container`), and a `container` or service set by one expression. It allows `container: ${{ matrix.image }}` when every value of `image`, including `include` entries, is plain text. Otherwise use `container: {image: ${{ matrix.image }}}`.
- **Workflow selection.** Choose the workflow when you start the run. Konro rejects a repository `.actrc` that sets `-W`, `--workflows`, `-C`, `--directory`, or uses `$` for environment variables. `act` ignores access overrides such as `--privileged`, `--container-options`, `--network`, `--userns`, `--container-cap-add`, and `--secret-file` in that file.
- **YAML.** Konro refuses YAML that `act` could read differently from Konro, such as tags (`!!binary`), merge keys (`<<`) and repeated keys.

## On Umbrel

- Umbrel's own login protects the browser UI and all admin routes automatically.
- Only `/api/*` and `/mcp` are exempted from Umbrel's cookie proxy (`PROXY_AUTH_WHITELIST`), where Konro enforces named bearer-token authentication and role-based access control. The only exception is the optional GitHub webhook, `/api/v1/github/webhook`, which is off by default and checks GitHub's signature instead.
- All mutable data lives under `${APP_DATA_DIR}/data`, and encryption/CSRF secrets are deterministically derived per install in `exports.sh` via `derive_entropy`. No `.env` editing or SSH is needed.
