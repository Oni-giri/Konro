<p align="center">
  <img src="assets/icon.svg" width="96" height="96" alt="">
</p>

<h1 align="center">Konro</h1>

<p align="center"><strong>Run GitHub Actions on your own server.</strong></p>

<p align="center">
  <a href="#quickstart">Quickstart</a> ·
  <a href="docs/README.md">Documentation</a> ·
  <a href="docs/api.md">REST API</a> ·
  <a href="docs/mcp.md">MCP</a>
</p>

Pick a branch, tag, or commit. Konro runs your workflow in Docker while you follow each job and step in your browser. If a test fails, open the failed step, or retry just the failed jobs on the same commit, even if the branch has moved on.

![Konro's page for a failed run of my-service: the failed test, expected 2 attempts after a timeout but got 1, its step log, and buttons to rerun the failed jobs or re-run the commit](assets/run-detail.png)

Konro clones the revision you ask for and uses [`nektos/act`](https://github.com/nektos/act) to run the Linux workflows you already have in `.github/workflows/`. It manages its own queue: you don't register a runner with GitHub or set up a GitHub App, OAuth, or webhooks. You start runs from the browser, a script, or a coding agent, and you can also [schedule them](docs/queue.md#scheduled-runs) or [run new pull request commits and post results to GitHub](docs/github.md).

## Quickstart

> [!IMPORTANT]
> Run trusted code on a private network, such as your LAN or Tailscale. Konro runs jobs on a privileged Docker-in-Docker sidecar, and before and after each run it **deletes every container** on that Docker daemon, plus unused networks and volumes. The Compose files include a private one. **Never mount your host Docker socket**, and never point Konro at your own Docker or Podman ([why](docs/security.md#dedicated-docker-daemon)).

### With Docker Compose

On a Linux machine with Git, Docker, and Docker Compose, build Konro from source:

```bash
git clone https://github.com/Oni-giri/Konro.git
cd Konro
docker compose -p act-ci up -d --build
```

Use this project name for a new installation too: the update, backup and restore commands in these guides use it. Konro was called Act-CI until 0.4.1, and existing installations keep their names (the `act-ci` Compose project, `ACT_CI_*` settings, `actci_` tokens): see [Upgrade from Act-CI](docs/vps.md#upgrade-from-act-ci). To update a source build later, see [Update a source build](docs/vps.md#update-a-source-build).

This Compose file lets you allow Docker inside workflow jobs (`KONRO_ALLOW_DIND_JOBS` is `1` in it): the **Allow Docker inside workflow jobs (risky)** switch then appears on the **Repositories** page, off for each repository until you turn it on. Jobs with it can probably take over the server. To remove the switch, put `KONRO_ALLOW_DIND_JOBS=0` in a `.env` file next to `docker-compose.yml` and run the command above again (see [`KONRO_ALLOW_DIND_JOBS`](docs/configuration.md#environment-variables)).

Open [http://127.0.0.1:8755](http://127.0.0.1:8755) on the Docker host. On a server without a browser, run `ssh -L 8755:127.0.0.1:8755 <server>` on your computer and open the same address there. The Compose files bind to loopback by default. For remote access, [set an admin password and configure HTTPS or Tailscale](docs/vps.md#allow-remote-access).

The published image still runs **Act-CI 0.4.1**, the previous release: older admin pages under the old name, with the same data and settings. For Konro today, build from source as above. To run the published image anyway, start [`docker-compose.vps.yml`](docker-compose.vps.yml) from the folder that contains it; [Install with the published image](docs/vps.md#install-with-the-published-image) has the full setup.

```bash
docker compose -p act-ci -f docker-compose.vps.yml up -d
```

### On [umbrelOS](https://umbrel.com/)

1. On your Umbrel, open the **App Store**, click the **⋯** button at the top right and choose **Community App Stores**.
2. Paste `https://github.com/Oni-giri/yakitoris-app-store`, click **Add**, then open the community app store containing `yakitori-act-ci` (or open it directly once synced).
3. Install **Konro** and click **Open**. Store releases before the rename list the app as **Act-CI**.

Umbrel's own login protects the admin pages. See [Konro on Umbrel](docs/security.md#on-umbrel) for what that covers.

## Run your first workflow

Choose a repository you trust with a Linux workflow that runs on `push`. The example uses `.github/workflows/ci.yml`; use the path of your own workflow.

1. Open **Repositories** (**Repos** on a phone). Enter a **Repository name** such as `my-service` and the **Git clone URL**.
2. Under **Read-only clone credential**, select **Public repository** for anonymous HTTPS access. For a private repository, keep **Use the Git account connection** (the default) after saving one at the top of the page, or [add a read-only token or SSH deploy key](docs/repositories.md). Click **Save repository**.
3. Go to **Runs → Run workflow**, choose the repository, fill in the form and click **Queue run**:

   | Field | Example | What it does |
   | --- | --- | --- |
   | Branch, tag or commit SHA | `HEAD` | Checks out the tip of the default branch. |
   | Event name | `push` | Tells `act` which event to simulate. This doesn't push anything to Git. |
   | Workflow path | `.github/workflows/ci.yml` | Selects one workflow file. Leave it blank to let `act` find the workflows for the event. |

4. Open the run in **Runs** to follow its logs live. If a job fails, expand the failed step to read its output.

For a quick repeat on the latest default branch, **Run HEAD** next to the repository queues a run without choosing a workflow. To start runs from scripts or agents, [create an operator token](docs/repositories.md#api-tokens). An operator token can run any code with the repository's regular secrets, so it can read them: give agents a viewer token unless they must start runs, and keep deploy keys in [default branch only secrets](docs/repositories.md#secrets-only-for-the-default-branch).

## What else can I do?

- **Investigate a failure.** [Read the logs and failed tests](docs/runs.md), use **Re-run commit** to test the same revision again, or [rerun only the failed jobs](docs/api.md#rerun-only-the-failed-jobs).
- **Try a test before committing it.** Ask your [coding agent](docs/mcp.md) to [add files or replace the workflow for one run](docs/api.md#one-off-tests). Konro changes only that run's checkout; your repository stays untouched.
- **Keep up with a changing branch.** A script can [cancel older runs in the same group](docs/api.md#cancel-outdated-runs-in-the-same-group-opt-in) when it queues a newer commit.
- **Run checks automatically.** [Schedule a nightly run](docs/queue.md#scheduled-runs) or [run new pull request commits](docs/github.md).
- **Speed up the next run.** [Cache dependencies](docs/storage.md#dependency-cache) or [build a runner image](docs/runner-images.md) with your tools already installed.

[Browse the docs](docs/README.md) · [Compare with GitHub-hosted runners](docs/runners.md) · [Contribute](docs/development.md) · [MIT license](LICENSE)
