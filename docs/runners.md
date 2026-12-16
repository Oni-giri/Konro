[Konro](../README.md) / [Documentation](README.md)

# How Konro differs from GitHub-hosted runners

- [Common differences](#common-differences)
- [Workspaces and cleanup](#workspaces-and-cleanup)
- [Build the runner image from the repository](#build-the-runner-image-from-the-repository)

Konro runs Linux jobs in containers on a Docker-in-Docker sidecar, not in full virtual machines. If a workflow passes on GitHub but fails here, start with these checks.

## Common differences

| Symptom | What to check |
| --- | --- |
| A tool is missing | GitHub's `ubuntu-latest` VMs bundle about 70 GB of SDKs and browsers. By default Konro maps `ubuntu-*` labels to `catthehacker/ubuntu:act-22.04` (configurable per repository). Install tools with `setup-*` actions, or set a richer runner image on the repository. Because the tool cache is deleted after each run, `setup-*` steps download again every time: [preinstall tools in a runner image](runner-images.md) instead. |
| A binary won't run | Job containers run natively on the server's CPU architecture: `x86_64` on PCs and most servers, `arm64` on a Raspberry Pi 4 or 5. Workflows that download x86-only binaries may need architecture-aware steps on ARM. |
| Private dependencies fail to download | `GITHUB_TOKEN` isn't created, because Konro has no GitHub App or OAuth integration, and the optional [GitHub tokens](github.md#tokens-and-secrets) are never given to workflows. Pass a read-only token as a [workflow secret](repositories.md#add-a-repository). |
| Files disappear after a run | `actions/upload-artifact` files can be [kept for download](storage.md#run-artifacts) after the run, but not shared between runs. `actions/cache` needs the optional [dependency cache](storage.md#dependency-cache). |
| A system service fails to start | Workflows that need `systemctl`, custom kernel modules, or nested KVM aren't supported. |

## Workspaces and cleanup

Konro runs `act` in its default copy mode, never with `--bind`, so jobs don't get host folders. It also passes `--container-daemon-socket -`, so workflow steps don't get the Docker-in-Docker socket by default.

A slot is a dedicated Docker daemon that runs one workflow at a time; other runs wait in the queue. The default installation has one slot, and [`docker-compose.multi.yml`](../docker-compose.multi.yml) adds more. The **Repositories** page shows each slot's state: ready, busy (with its run), cleaning up, unavailable (with the reason), or runner off.

Before and after each run, Konro deletes every container, unused networks and **all volumes** on that run's Docker daemon, including `act`'s shared tool cache, so tools and packages from one run can't affect the next. If cleanup fails, the run doesn't start and the slot isn't used until it's clean. Repositories allowed to use Docker can control the daemon, including its images and build cache, so **only allow this for repositories you trust**.

## Build the runner image from the repository

This is **off by default**. Turn it on when editing the repository, with one of:

- **On; if the build fails, fail the run (recommended):** the run stops before any job starts, with the reason in the log.
- **On; if the build fails, use the default runner image:** the run goes on with the repository's **Default runner container image**. The **Build runner image** step in the run's log shows as failed, with the reason and a `WARNING` line, but **the run can still pass**, without the tools the image would have added. Anyone reading only the result, such as an agent, won't notice.

Then add a Dockerfile at **`.act-ci/runner.Dockerfile`**. Before each run, Konro builds it on the run's slot Docker and uses the image instead of the default runner image, for the same `ubuntu-*` labels. Jobs with `container:` or other `runs-on` labels don't use it. A commit without the file uses the default runner image.

- **Build context:** the `.act-ci` folder only. `COPY` can't reach other files in the repository. The folder can't hold symbolic links or special files, and is limited to 64 MB and 1000 files and folders.
- **Rebuilds:** the image is tagged `act-ci-runner/<repository id>:<hash>`, where the hash covers every file in `.act-ci` (paths, contents and executable bits). Runs reuse the image until a file there changes. Changes elsewhere in the repository don't rebuild it. A base image tag that changes upstream doesn't either: pin versions, or change a file (even a comment) to rebuild.
- **Base image:** each build pulls its `FROM` image from the registry again (`docker build --pull`), so the slot needs to reach the registry, and an image a job put under that name on the slot isn't used.
- **Builder:** Docker's classic builder, as the Konro image has no BuildKit client. `# syntax=` lines and BuildKit-only features such as `RUN --mount` don't work.
- **Limits:** a build may take 30 minutes, and counts towards the run's timeout. With RAM and CPU budgets on (`docker-compose.multi.yml`), each build step gets the run's RAM (without swap) and CPUs, the build runs inside the run's whole-run limits too, and its RAM peak and CPU time count in the run's numbers. In `fallback` mode, a build killed for using too much RAM doesn't fail the jobs that then run with the default image. A built image larger than `KONRO_RUNNER_BUILD_MAX_MB` (8 GiB) is deleted and not used. Each slot keeps at most the 2 newest built images of a repository: older ones are deleted after each build, so a few pushes can't fill the slot's disk. A build can still use the disk while it runs, up to the size it reaches before it ends.
- **Security:** the build gets no secrets, clone credentials, build arguments, registry logins or host folders. Its steps use the sidecar's default network, so the [job firewall](security.md#what-jobs-can-reach-on-the-network) and the run's allowed networks apply, as for jobs. Its output is in the run's log, with secrets masked.
- **Fork pull requests:** runs of untrusted fork code never build. They use the repository's **Default runner container image**, and the log says so, so a fork can't put an image under a tag that later trusted runs would use.
- **Image cleanup:** the built image is kept while runs use it, like any other image, and deleted once no run has used it for `KONRO_PRUNE_UNTIL` (default 7 days), or when two newer builds of the repository replace it. The next run after that builds it again. Each slot builds its own copy. Removing a repository makes Konro forget the images it built for it, so they're never reused, and the same cleanup deletes them.
- **Repositories allowed to use Docker** control the slot's Docker, so they could change the image under a tag. Konro remembers the image it built for each tag on each slot and builds again if the tag points to another image, but such repositories can still change the build cache and other repositories' images on the same slot, so only turn Docker on for repositories you trust.

See [Runner images with tools preinstalled](runner-images.md) for an example Dockerfile.
