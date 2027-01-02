[Konro](../README.md) / [Documentation](README.md)

# Development and tests

- [Level 1 (No Docker required)](#level-1-no-docker-required)
- [Run the CI pilot and recover GitHub checks](ci-pilot.md)
- [Web app (frontend)](#web-app-frontend)
- [Overflow budgets two-profile walkthrough (offline)](#overflow-budgets-two-profile-walkthrough-offline)
- [Level 2 (Real isolated Docker-in-Docker daemon + `act` v0.2.98)](#level-2-real-isolated-docker-in-docker-daemon--act-v0298)
- [Level 3 (Plain Docker Compose stack smoke test)](#level-3-plain-docker-compose-stack-smoke-test)
- [Design system (Omakase)](#design-system-omakase)
- [UI speed and screenshots](#ui-speed-and-screenshots)

Run commands from the repository root in a Python 3.11 or newer virtual environment.

## Level 1 (No Docker required)

```bash
python -m pip install -e ".[dev]"
pytest -m "not docker" -v
```

The browser tests are skipped in this run. They need the built web app and Playwright:

```bash
(cd frontend && npm ci && npm run build)
pip install -e ".[dev,browser]" && python -m playwright install chromium
pytest -m browser -v
```

See [browser tests](../frontend/DEVELOPMENT.md#browser-tests) for what they check and the settings they read (`KONRO_UI_DIST`, `KONRO_REQUIRE_BROWSER_TESTS`, `KONRO_SCREENSHOTS_DIR`).

## Web app (frontend)

The admin pages are a React app in [`frontend/`](../frontend/README.md) (built with Node 24). The server sends the same `index.html` for every page URL, after the usual access checks, and the app gets its data from `/admin/api`. Only the login page (`/login`) is still made by the server. A browser that opens an unknown address gets the app's "Page not found" page with a `404` status; the API, MCP and other clients get the usual JSON `404`.

The Docker image builds the app. Python tests and the API don't need Node. To run from source, build it and copy it into the package before `pip install .`:

```bash
(cd frontend && npm ci && npm run build)
rm -rf src/act_ci/static/app && cp -r frontend/dist src/act_ci/static/app
pip install .
```

Without a build, the pages return a `503` with these instructions. A damaged or incomplete build gets its own `503`, and Konro logs why when it starts; the Docker image refuses to build with one. The app's TypeScript types come from the `/admin/api` routes: after changing one, run `python scripts/admin_api_types.py` and commit `frontend/src/api/`; a Level 1 test fails until you do.

[frontend/DEVELOPMENT.md](../frontend/DEVELOPMENT.md) covers the checks (including `npm run brand`), size limits, the dev server (`python scripts/dev_server.py` with `npm run dev`, which reads `KONRO_DEV_BACKEND`) and CI. [frontend/README.md](../frontend/README.md) explains `frontend/route-map.json`, which says where each old UI route went in the React UI; `tests/test_ui_route_inventory.py` fails when a route is missing from it.

## Overflow budgets two-profile walkthrough (offline)

You can verify multi-profile overflow configuration, UTC monthly accounting, failover, pause persistence, admin API security, and the React UI locally without network access, Docker, or real provider credentials. Every test below uses fake clocks, fake provider clients, temporary SQLite files, and synthetic placeholder keys.

### 1. Check a two-profile limit configuration offline

A typical two-profile setup caps a preferred profile at `$20.00` (`$0.40/h` plus `$0.02/start`), a backup profile at `$50.00` (`$0.80/h`), and the combined server at `$60.00` alongside the server-wide machine and hour limits. Keep real keys out of `.env` files committed to source control and use synthetic placeholder keys for local checks.

```bash
export KONRO_OVERFLOW_PROVIDERS='[{"id":"daytona-primary","adapter":"daytona","cpus":4,"ram_mb":8192,"max_machines":2,"max_hours":60,"max_usd":"20.00","usd_per_hour":"0.40","usd_per_start":"0.02","repos":["alpha","beta"]},{"id":"daytona-backup","adapter":"daytona","cpus":8,"ram_mb":16384,"max_usd":"50.00","usd_per_hour":"0.80","repos":["alpha"]}]'
export KONRO_OVERFLOW_API_KEYS='{"daytona-primary":"SYNTHETIC_PRIMARY_KEY","daytona-backup":"SYNTHETIC_BACKUP_KEY"}'
export KONRO_OVERFLOW_MAX_USD='60.00'
```

Verify that all three Compose files pass these settings through, that the example in [Configuration](configuration.md#overflow-provider-profiles) parses cleanly, and that invalid or conflicting configurations fail safely without echoing secrets.

```bash
python -m pytest -q tests/test_compose_settings.py -k overflow
python -m pytest -q tests/test_overflow_budgets.py -k test_config
```

### 2. Run the automated overflow and budget suites

Run the focused backend tests covering exact microdollar quotes, UTC month boundaries, independent SQLite connection races, multi-profile failover, uncertain allocations, legacy schema migration, admin API auth/CSRF, Compose setting pass-through, and documentation checks.

```bash
python -m pytest -q \
  tests/test_overflow_budgets.py \
  tests/test_overflow_worker_multi.py \
  tests/test_overflow.py \
  tests/test_overflow_daytona.py \
  tests/test_overflow_instabox.py \
  tests/test_admin_api_overflow.py \
  tests/test_compose_settings.py \
  tests/test_konro_port.py \
  tests/test_konro_brand.py \
  tests/test_docs_links.py
```

To inspect specific acceptance scenarios individually, run named tests directly.

```bash
# Worked example 1 (900 s reservation, $0.12 exact fit vs $0.119999, 180 s settlement to $0.04)
python -m pytest -q tests/test_overflow_budgets.py::test_worked_example_one_exact_quote_fit_and_settlement

# Worked example 2 (23:55 UTC Dec 31 boundary split, midnight rollover, and settlement)
python -m pytest -q tests/test_overflow_budgets.py::test_worked_example_two_utc_boundary_dec_to_jan_midnight_delay_and_settlement

# Independent SQLite connection race across two profiles sharing global caps
python -m pytest -q tests/test_overflow_budgets.py::test_concurrent_claims_across_two_profiles_sharing_global_caps

# Definitive refusal reassigning to backup and settling at frozen prices
python -m pytest -q tests/test_overflow_worker_multi.py::test_two_profile_worker_reassignment_on_not_provisioned_and_pricing_settlement

# Cross-profile ownership isolation including legacy daytona labels
python -m pytest -q tests/test_overflow_worker_multi.py::test_shared_account_and_overlapping_machine_id_isolation_including_legacy

# Legacy v24 upgrade preserving open leases and failing closed on unpriced USD caps
python -m pytest -q tests/test_overflow_budgets.py::test_upgrade_from_v24_preserves_open_and_finished_leases_and_fails_closed_on_unknown_cost
```

### 3. Verify API types, frontend checks, and browser views

Check that generated admin API types match the server, run frontend unit tests and build checks, and exercise the Impact overflow budget controls and run page states in Chromium with fake data.

```bash
python scripts/admin_api_types.py --check
(cd frontend && npm run api-types -- --check && npm run typecheck && npm test && npm run build && npm run size && npm run brand)
python -m pytest -q -m browser tests/browser/test_overflow_budgets.py
```

Leave `--daytona-live` and `--instabox-live` off for offline verification.

## Level 2 (Real isolated Docker-in-Docker daemon + `act` v0.2.98)

> **Warning:** These tests delete every container on this Docker daemon, plus unused networks and volumes. Use a temporary one that nothing else needs.

```bash
KONRO_TEST_DOCKER_HOST=tcp://127.0.0.1:23750 pytest -m "docker" -v
```

The dependency cache test also needs `KONRO_TEST_CACHE_ADDRESS`: an IPv4 address on this computer that jobs in that Docker can reach. Without it, that test is skipped.

### Optional live InstaBox Free test

Use an empty, card-verified [InstaBox Free workspace](configuration.md#instabox-free). Supply only its key as `INSTABOX_API_KEY` in the test environment. The server uses `KONRO_OVERFLOW_API_KEY` in single-provider mode. Use the pinned Linux `act` on `PATH` or set `KONRO_ACT_BINARY` to its path. No local Docker daemon is needed.

```sh
pytest -q -s tests/test_overflow_live.py::test_live_instabox --instabox-live
```

The test uses one start from the Free quota and runs the synthetic Docker and Compose workflow described below. It verifies that the job runs as a non-root user in `ghcr.io/catthehacker/ubuntu:runner-24.04` and can use the guest Docker socket. It also checks that Konro confirms deletion and records a settled $0 estimate. Without the explicit switch it skips even when the key is available. The switch leaves the separate paid Daytona test disabled.

### Optional live Daytona test

This test rents one **billable** machine. Supply `DAYTONA_API_KEY` in the test
environment and put the pinned Linux `act` binary on `PATH` or set
`KONRO_ACT_BINARY` to its path. For a sandbox-only key, set `DAYTONA_TEST_IMAGE`
to a trusted Docker-in-Docker image registered in the project. No local Docker
daemon is needed.

```sh
pytest -q -s tests/test_overflow_live.py --daytona-live
```

With the local slot busy, Konro sends a synthetic repository with an 8 MiB
payload to Daytona. The workflow checks a long Unicode path, a test secret
and non-root access to the shared temporary directory. It builds an image,
runs 256 Python tests and checks HTTP between two Compose services. The test reports time to first job
log, total duration and machine minutes, and verifies deletion. Without
`--daytona-live`, pytest skips it even when a key is available.

## Level 3 (Plain Docker Compose stack smoke test)

Use a disposable Docker environment for the stack. Install the project first so the script can read both setting prefixes.

```bash
python3 -m pip install .
python3 scripts/level3_smoke_test.py
```

## Design system (Omakase)

The admin pages use [Omakase](https://github.com/Oni-giri/omakase-design). `src/act_ci/static/omakase/` (CSS, self-hosted fonts, docs) and `frontend/src/omakase/` (React components) are copies of one release, written by one script; don't edit them. The version is in each folder's `VERSION`. To update, run the script, then apply the "Upgrade steps" in `CHANGELOG.md` and bump `?v=` where `templates/login.html` and `frontend/index.html` link `omakase.css` (at the current version the stylesheet and its fonts are cached for a year):

```bash
python3 scripts/update_omakase.py https://github.com/Oni-giri/omakase-design --ref v0.3.0
```

## UI speed and screenshots

`scripts/ui_bench` measures page loads, page changes and live updates of the admin UI in Chromium, with 200 test runs and a growing 2 MiB log, and compares them with the old Jinja pages' numbers (kept in `scripts/ui_bench/baseline/jinja.json`). It doesn't use Docker. See [scripts/ui_bench/README.md](../scripts/ui_bench/README.md).

```bash
pip install -e ".[dev,bench]" && python -m playwright install chromium
PYTHONPATH=src python -m scripts.ui_bench --out /tmp/ui-bench/run1
```

To look at every page, `scripts/capture_ui_screenshots.py` takes screenshots at desktop and phone width, in light and dark, with the same test data, and writes `summary.html` (needs the build and Playwright).

The picture at the top of the README comes from the same script: `PYTHONPATH=src:. python scripts/capture_ui_screenshots.py --readme --out assets` replaces `assets/run-detail.png` with a failed run's page, drawn from a few generic repositories. Update the picture's alt text in the README if what it shows changes.

See [releasing Konro](releasing.md) for image publishing and package checks.
