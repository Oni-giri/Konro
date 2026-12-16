[Konro](../README.md) / [Documentation](README.md)

# How Konro differs from GitHub-hosted runners

Konro runs Linux jobs in containers on the Docker host. If a workflow passes on GitHub but fails here, start with the following checks.

| Symptom | What to check |
| --- | --- |
| A tool is missing | Konro maps Ubuntu labels to `catthehacker/ubuntu:act-22.04` by default. Use a `setup-*` action or [preinstall tools](runner-images.md). |
| A binary won't run | Match downloads to the host architecture, typically `amd64` or `arm64`. |
| Private dependencies fail to download | Konro doesn't issue a `GITHUB_TOKEN` or pass its GitHub integration tokens to jobs. Add a read-only credential as a [workflow secret](repositories.md#secrets-only-for-the-default-branch). |
| Files disappear after a run | Enable [artifact downloads](storage.md#run-artifacts) for output or [dependency caching](storage.md#dependency-cache) for future installs. Artifacts aren't shared between runs. |
| A system service fails to start | Workflows that need `systemctl`, custom kernel modules, or nested KVM aren't supported. |

## Workspaces and cleanup

Konro uses the default copy mode of `act` without `--bind`. By default it also passes `--container-daemon-socket -` to keep the Docker socket out of jobs.

A slot is a dedicated Docker daemon that handles one run at a time. The default installation has one slot. [Multi-slot Compose](../docker-compose.multi.yml) adds more. **Repositories** shows whether a slot is ready, busy, cleaning up, unavailable, or switched off.

Before and after each run Konro deletes every container, unused networks and volumes, including the tool cache. If cleanup fails, the slot stays unavailable until cleanup succeeds. Repositories with Docker access can change images and build caches on the slot. Only grant this access to repositories you trust.

## Build the runner image from the repository

This is **off by default**. Turn it on when editing the repository, with one of:

- **On; if the build fails, fail the run (recommended):** the run stops before any job starts, with the reason in the log.
- **On; if the build fails, use the default runner image:** the run goes on with the repository's **Default Runner Image**. The **Build runner image** step in the run's log shows as failed, with the reason and a `WARNING` line, but **the run can still pass**, without the tools the image would have added. Anyone reading only the result, such as an agent, won't notice.

Then add a Dockerfile at **`.act-ci/runner.Dockerfile`**. Before each run, Konro builds it on the run's slot Docker and uses the image instead of the default runner image, for the same `ubuntu-*` labels. Jobs with `container:` or other `runs-on` labels don't use it. A commit without the file uses the default runner image.

- **Build context:** the `.act-ci` folder only. `COPY` can't reach other files in the repository. The folder can't hold symbolic links or special files, and is limited to 64 MB and 1000 files and folders.
- **Rebuilds:** the image is tagged `act-ci-runner/<repository id>:<hash>`, where the hash covers every file in `.act-ci` (paths, contents and executable bits). Runs reuse the image until a file there changes. Changes elsewhere in the repository don't rebuild it. A base image tag that changes upstream doesn't either: pin versions, or change a file (even a comment) to rebuild.
- **Base image:** each build pulls its `FROM` image from the registry again (`docker build --pull`), so the slot needs to reach the registry, and an image a job put under that name on the slot isn't used.
- **Builder:** Docker's classic builder, as the Konro image has no BuildKit client. `# syntax=` lines and BuildKit-only features such as `RUN --mount` don't work.
- **Limits:** a build may take 30 minutes, and counts towards the run's timeout. With RAM and CPU budgets on (`docker-compose.multi.yml`), each build step gets the run's RAM (without swap) and CPUs, the build runs inside the run's whole-run limits too, and its RAM peak and CPU time count in the run's numbers. In `fallback` mode, a build killed for using too much RAM doesn't fail the jobs that then run with the default image. A built image larger than `KONRO_RUNNER_BUILD_MAX_MB` (8 GiB) is deleted and not used. Each slot keeps at most the 2 newest built images of a repository: older ones are deleted after each build, so a few pushes can't fill the slot's disk. A build can still use the disk while it runs, up to the size it reaches before it ends.
- **Security:** the build gets no secrets, clone credentials, build arguments, registry logins or host folders. Its steps use the sidecar's default network, so the [job firewall](security.md#what-jobs-can-reach-on-the-network) and the run's allowed networks apply, as for jobs. Its output is in the run's log, with secrets masked.
- **Fork pull requests:** runs of untrusted fork code never build. They use the repository's **Default Runner Image**, and the log says so, so a fork can't put an image under a tag that later trusted runs would use.
- **Image cleanup:** the built image is kept while runs use it, like any other image, and deleted once no run has used it for `KONRO_PRUNE_UNTIL` (default 7 days), or when two newer builds of the repository replace it. The next run after that builds it again. Each slot builds its own copy. Removing a repository makes Konro forget the images it built for it, so they're never reused, and the same cleanup deletes them.
- **Repositories allowed to use Docker** control the slot's Docker, so they could change the image under a tag. Konro remembers the image it built for each tag on each slot and builds again if the tag points to another image, but such repositories can still change the build cache and other repositories' images on the same slot, so only turn Docker on for repositories you trust.

See [Runner images with tools preinstalled](runner-images.md) for an example Dockerfile.
