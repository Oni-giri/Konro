[Konro](../README.md) / [Documentation](README.md)

# Releasing Konro

## Before tagging

1. Run the release tests and use a new version in both `pyproject.toml` and `src/act_ci/__init__.py`. The current 0.4.1 tag and image are already in use.
2. Confirm the release workflow's `GITHUB_TOKEN` can read and write both GHCR packages. For an existing package, check its **Manage Actions access** for `Oni-giri/Konro`. Both packages must be publicly readable for standalone pulls and the Umbrel checks. If the canonical package has yet to be initialized, a maintainer needs to provision it before the guarded release. A non-release bootstrap tag can establish package access without occupying the release version. See [GitHub package access and visibility](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility).
3. Confirm the intended version is absent from both packages and from GitHub Releases. The release guard stops on duplicates and registry or API authorization errors. If one destination was published during a failed run, inspect both packages and use a new version for the next release attempt.

The workflow builds one Linux amd64 and arm64 image index and publishes it to `ghcr.io/oni-giri/konro` and `ghcr.io/oni-giri/act-ci`. It checks that both version tags resolve to the build's digest and include both platforms. Umbrel verification uses the canonical digest in a temporary copy of the package. Update deployment references after verification, using the published tag and digest together. Keep the existing VPS and Umbrel pins available for rollback.

For the follow-up in the Umbrel store, update the display name to **Konro**, the website, repository and support links to `https://github.com/Oni-giri/Konro`, the release notes, and the image pin and version. Keep app ID `yakitori-act-ci`, app data paths, port 8755, proxy whitelist and entropy labels so installed apps keep their data and derived keys.

## Release notes

Act-CI is now **Konro**, a self-hosted service for running GitHub Actions workflows with nektos/act. Use `konro` and `KONRO_*` for new installations. Existing `act-ci` commands and `ACT_CI_*` settings keep working. Existing repositories, credentials, bearer tokens, API and MCP tools carry forward with the same data directory and keys. The MCP server now identifies itself as `konro`.

For standalone installations, keep the same Compose project name and volumes. Drain active runs and save a database backup and its master key before switching to the published Konro image. Follow the [upgrade and rollback instructions](vps.md#upgrade-from-act-ci).

The Compose files now pass every documented setting on to Konro, so settings in `.env` (or in the shell that runs Compose) that Act-CI 0.4.1's files ignored take effect after the update, under either prefix (`KONRO_` or `ACT_CI_`): `PRUNE_UNTIL`, `ENABLE_WORKER`, `GITHUB_POLL_SECONDS`, `METRICS_SAMPLE_INTERVAL_SECONDS`, `RUN_WAIT_MAX_SECONDS`, `RUN_WAIT_MAX_WAITERS`, `ARTIFACT_SERVER`, `RAM_BUDGET_MB`, `CPU_BUDGET`, `DEFAULT_RUN_RAM_MB`, `DEFAULT_RUN_CPUS`, `MAX_SKIP_WAIT_SECONDS` and `DEFAULT_RUNNER_IMAGE`, and in `docker-compose.yml` also `MASTER_KEY` and `CSRF_SECRET`. Check `.env` before updating: `RAM_BUDGET_MB` needs `CPU_BUDGET`, and `DEFAULT_RUN_RAM_MB` and `DEFAULT_RUN_CPUS` must fit within them, or `web` won't start. A master key in `.env` that differs from `/data/master.key` leaves saved secrets unreadable. See [Before you update](vps.md#before-you-update).
