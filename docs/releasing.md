[Konro](../README.md) / [Documentation](README.md)

# Releasing Konro

## Before tagging

1. Run the release tests and use a new version in both `pyproject.toml` and `src/act_ci/__init__.py`.
2. Confirm the release workflow's `GITHUB_TOKEN` can read and write both GHCR packages. For an existing package, check its **Manage Actions access** for `Oni-giri/Konro`. Both packages must be publicly readable for standalone pulls and the Umbrel checks. If the canonical package has yet to be initialized, a maintainer needs to provision it before the guarded release. A non-release bootstrap tag can establish package access without occupying the release version. See [GitHub package access and visibility](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility).
3. Confirm the intended version is absent from both packages and from GitHub Releases. The release guard stops on duplicates and registry or API authorization errors. If one destination was published during a failed run, inspect both packages and use a new version for the next release attempt.

The workflow builds one Linux amd64 and arm64 image index and publishes it to `ghcr.io/oni-giri/konro` and `ghcr.io/oni-giri/act-ci`. It checks that both version tags resolve to the build's digest and include both platforms. Umbrel verification uses the canonical digest in a temporary copy of the package. Update deployment references after verification, using the published tag and digest together.
