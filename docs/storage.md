[Konro](../README.md) / [Documentation](README.md)

# Dependency cache and run artifacts

- [Dependency cache](#dependency-cache)
- [Run artifacts](#run-artifacts)

Use the cache to avoid repeating downloads. Use artifacts to keep files you want to inspect after a run. Both features are optional.

## Dependency cache

This makes `actions/cache` work, and the built-in caching in actions such as `setup-go`, `setup-node` and `setup-python`. It's **off by default**.

**What it speeds up:** only downloads that workflows save with these actions, usually dependency installs such as `pip install` or `npm ci`. It doesn't keep tools, Docker images, build output or browsers between runs, and it doesn't make slow tests faster. In one test with `act`'s own cache, a run that installed Python and Node packages went from 59 s to 48 s.

**Cache API version:** it uses version 1 of GitHub's cache API, the same as `act`'s own cache server, so actions that work with `act`'s cache work here too. GitHub has moved to a newer API, and a future release of these actions may drop version 1. If that happens, pin the older action version, or turn the cache off.

**To turn it on with Compose**, set both of these, for example in `.env`, then run your `docker compose ... up -d` command again, with the same `-p` and `-f` options:

```bash
KONRO_CACHE_MAX_MB=5120
COMPOSE_PROFILES=cache
```

`COMPOSE_PROFILES=cache` starts a small cache proxy for each slot (`cache`, or `cache-0` and `cache-1` in `docker-compose.multi.yml`). Use the same profile when you stop the stack, or the proxies keep running. Without a proxy, runs go ahead without the cache, and the **Repositories** page says why. Without Compose, set `KONRO_CACHE_ADDRESS` instead.

- **Each repository has its own cache.** If you delete a repository or change its Git URL, its old cache is never used again.
- **Branches:** as on GitHub, a run of the latest commit on a branch saves to that branch's entries. It reads its branch's entries first, then the default branch's. Other branches never see them. Runs of the latest commit on the default branch save to the default branch's entries, which every branch can read. Konro checks which branch a commit is on with the Git server, not from what the run asked for. **Run the default branch after merging**, so new branches start with its cache.
- **Who can't save:** runs with an overlay or replacement workflow, runs of tagged commits, and runs that are cancelled, time out or go over their memory budget. They can still read the cache. Jobs in a run that can't save can share entries with each other, but those entries are deleted when the run ends. Other commits, including those only in pull requests from forks, can't use the cache at all.
- **Saving at the same time:** runs can save at the same time without replacing each other's entries. If they save the same key, the first one is kept.
- **Expiry:** entries are deleted after 7 days without use, or 30 days in total, checked every hour. As on GitHub, entries never change, so use a new key when the contents change.
- **Disk space:** all repositories share one limit. When saved entries go over it, the ones that haven't been used for longest are deleted first, from any repository. **So one repository that saves a lot can push out other repositories' entries.** Set the limit large enough for all of them. Each active run can also upload up to the same limit. Uploads are refused if they would leave less than 1 GiB of disk space free. Deleted entries that are still being downloaded use space until those downloads finish. If a cache can't be saved or used, the run continues without it.
- **Network:** jobs never reach the `web` container. Each slot's proxy is only on that slot's jobs network, and only passes requests on to `web`'s cache server through `KONRO_CACHE_DIR`. That server only answers cache requests. Each run gets a random token in its cache address, which is hidden in logs, and every request must include it. A run's token only works while the run is active, and only for its own repository's entries. Connections that don't send a valid token within 10 seconds are closed, and can't use the connections a run needs. The [job firewall](security.md#what-jobs-can-reach-on-the-network) lets jobs reach only the proxy's address and port, and only for runs that use the cache.
- **Clearing:** admins can clear every cache on the **Repositories** page.

Workflows should never cache secrets. Repositories allowed to use Docker can still affect later runs on that slot's Docker, which could also affect what those runs save, so only allow this for repositories you trust.

**Umbrel:** the Umbrel app doesn't include the cache proxy yet, so leave the cache off there.

## Run artifacts

Konro can keep the files a workflow uploads with `actions/upload-artifact` (v3 and v4), such as Playwright traces and screenshots, so you can download them after the run. It's **off by default**.

**To turn it on with Compose**, set both of these, for example in `.env`, then run your `docker compose ... up -d` command again, with the same `-p` and `-f` options (with the cache too, use `COMPOSE_PROFILES=cache,artifacts`):

```bash
KONRO_ARTIFACTS_MAX_MB=2048
COMPOSE_PROFILES=artifacts
```

`COMPOSE_PROFILES=artifacts` starts a small artifact proxy for each slot (`artifacts`, or `artifacts-0` and `artifacts-1` in `docker-compose.multi.yml`). It requires version 0.4.0 or newer: with an older image, the `artifacts` service restarts again and again (`executable file not found`). Without a proxy, runs go ahead, but jobs can't upload artifacts and the run's log says why.

- **Where they come from:** `act`'s artifact server stores uploads in the run's temporary folder. When the run ends, whether it passed, failed, was cancelled or timed out, Konro copies them to `artifacts/` in the data folder. A v4 artifact is one zip file; a v3 artifact is kept file by file. The run's log gets a **Keep artifacts** step that says what was kept.
- **Upload limit:** `act`'s artifact server has no size limit of its own, and it writes into the data folder, next to the database. So while a run's jobs upload, Konro counts what they send through the slot's relay and closes their connections once it passes `KONRO_ARTIFACTS_RUN_MAX_MB` (plus 5% and 1 MiB for the HTTP around it): that upload fails, later ones in the run are refused, and the log gets an **Artifact upload limit** step. Konro also measures the upload folder every 2 seconds; when it's over that size, holds more than 20,000 files and folders, or the disk has less than 256 MiB free, uploads are stopped the same way, and where jobs reach `act` directly (without the relay), `act` is stopped and the run fails.
- **Limits:** each run keeps up to `KONRO_ARTIFACTS_RUN_MAX_MB` (100 MiB) and 2,000 files. Sizes are counted while copying. A file that doesn't fit isn't kept at all, copying stops there, and the run page says the artifacts were cut. When kept artifacts would go over `KONRO_ARTIFACTS_MAX_MB`, the oldest runs' artifacts are deleted to make room, but never for a file that's then not kept because it's over the run's limit. If the disk fills up, copying stops and the run still finishes normally.
- **Deleted:** `KONRO_ARTIFACTS_DAYS` (7) days after the run ends (checked every hour), when its repository is removed, and oldest first when newer runs need room. If you turn keeping off, artifacts already kept stay until they expire.
- **Downloads:** the run page lists them, as do `GET /api/v1/runs/{run_id}/artifacts` and the MCP tool `list_run_artifacts`. Each file has a `download_url`; API and MCP clients download it with their bearer token. Access is the same as the run's logs (viewers can't see a private run's artifacts), with one more rule: **viewer tokens can list artifacts but not download them**, unless you set `KONRO_ARTIFACTS_VIEWER_DOWNLOAD=1`. Logs are masked, but artifact files can't be: Playwright traces, for example, record the requests a test made, including logins and cookies. Operators and admins can always download them. Files are always sent as downloads (`Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`), never shown as a page.
- **Secrets:** Konro hides secrets in logs, but it can't hide them inside artifact files. Don't upload files that contain secrets, and keep viewer downloads off if traces or reports might hold them.
- **Only safe files are kept:** symlinks, special files and names with `..` or control characters are skipped.
- **Fork pull requests:** fork pull request runs, and reruns of their failed jobs, keep no artifacts, their jobs get no route to the proxy, and `act` starts no artifact server for them (unless `KONRO_ARTIFACT_SERVER=1`).
- **Partial runs** (one job, or a [rerun of failed jobs](api.md#rerun-only-the-failed-jobs)) keep their own artifacts, under their own run.
- **Backups** don't include kept artifacts. After a restore, artifacts whose files aren't in the data folder are dropped from the list.
- **Network:** `act`'s artifact server runs inside the `web` container and listens only on its loopback address (port `34567` plus the slot number). Jobs never reach `web`: each slot's proxy is only on that slot's jobs network, and passes connections through `KONRO_CACHE_DIR` to a relay in `web` that only connects to that port. `act` checks every request itself: each run gets its own token, and v4 upload and download links are signed. The [job firewall](security.md#what-jobs-can-reach-on-the-network) lets jobs reach only the proxy's address and port, and only while keeping artifacts is on.
- **Without Compose** (no `KONRO_CACHE_DIR`), `act` chooses the artifact server's address itself, so it only works where jobs can reach the server running Konro. `KONRO_ARTIFACT_SERVER=1` starts the artifact server without keeping artifacts, as before.
- **Umbrel:** the Umbrel app doesn't include the artifact proxy yet, so leave this off there.
