[Konro](../README.md) / [Documentation](README.md)

# Development and tests

- [Unit tests](#unit-tests)
- [Level 2 (Real isolated Docker-in-Docker daemon + `act` v0.2.98)](#level-2-real-isolated-docker-in-docker-daemon--act-v0298)
- [Level 3 (Plain Docker Compose stack smoke test)](#level-3-plain-docker-compose-stack-smoke-test)
- [Design system (Omakase)](#design-system-omakase)
- [UI speed](#ui-speed)

Run commands from the repository root in a Python 3.11 or newer virtual environment.

## Unit tests

```bash
python -m pip install -e ".[dev]"
pytest -m "not docker" -v
```

## Level 2 (Real isolated Docker-in-Docker daemon + `act` v0.2.98)

> **Warning:** These tests delete every container on this Docker daemon, plus unused networks and volumes. Use a temporary one that nothing else needs.

```bash
KONRO_TEST_DOCKER_HOST=tcp://127.0.0.1:23750 pytest -m "docker" -v
```

The dependency cache test also needs `KONRO_TEST_CACHE_ADDRESS`: an IPv4 address on this computer that jobs in that Docker can reach. Without it, that test is skipped.

## Level 3 (Plain Docker Compose stack smoke test)

Use a disposable Docker environment for the stack. Install the project first so the script can read both setting prefixes.

```bash
python3 -m pip install .
python3 scripts/level3_smoke_test.py
```

## Design system (Omakase)

The admin pages use [Omakase](https://github.com/Oni-giri/omakase-design). `src/act_ci/static/omakase/` (CSS, self-hosted fonts, docs) and `frontend/src/omakase/` (React components) are copies of one release, written by one script; don't edit them. The version is in each folder's `VERSION`. To update, run the script, then apply the "Upgrade steps" in `CHANGELOG.md` and bump `?v=` where the templates link `omakase.css`:

```bash
python3 scripts/update_omakase.py https://github.com/Oni-giri/omakase-design --ref v0.3.0
```

## UI speed

`scripts/ui_bench` measures page loads, page changes and live updates of the admin UI in Chromium, with 200 test runs and a growing 2 MiB log. It doesn't use Docker. See [scripts/ui_bench/README.md](../scripts/ui_bench/README.md).

```bash
pip install -e ".[dev,bench]" && python -m playwright install chromium
PYTHONPATH=src python -m scripts.ui_bench --out /tmp/ui-bench/run1
```

`frontend/route-map.json` says where each UI route goes in the React UI; `tests/test_ui_route_inventory.py` fails when a route is missing from it.

See [releasing Konro](releasing.md) for image publishing and package checks.
