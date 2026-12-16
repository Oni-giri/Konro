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

Pick a branch, tag, or commit. Konro runs your workflow in Docker while you follow the logs in your browser. If a test fails, open the failed step or retry just the failed jobs on the same commit, even if the branch has moved on.

![Konro showing a retry test that expected two attempts but got one, with a button to rerun failed jobs](assets/run-detail.png)

Konro uses [`nektos/act`](https://github.com/nektos/act) to run the Linux workflows you already have in `.github/workflows/`. You can start a run from the browser, a script, or a coding agent without setting up a GitHub App or webhooks.

## Quickstart

On a Linux machine with Git, Docker, and Docker Compose installed, build Konro from source.

> [!IMPORTANT]
> Run trusted code on a private server. Compose gives Konro a dedicated, privileged Docker daemon. Konro deletes every container on that daemon between runs. **Never mount your host Docker socket.**

```bash
git clone https://github.com/Oni-giri/Konro.git
cd Konro
docker compose -p konro up -d --build
```

Open [127.0.0.1:8755](http://127.0.0.1:8755) on the Docker host. For remote access, [set an admin password and configure HTTPS or Tailscale](docs/vps.md#2-remote-access-tailscale-serve-or-https-reverse-proxy).

## Run your first workflow

Choose a repository you trust with a Linux workflow that runs on `push`.

1. Open **Repositories**, give the repo a name like `my-service`, and paste its Git URL. Select **Public repository** or [add read-only credentials](docs/repositories.md), then click **Save repository**.
2. Go to **Runs → Run workflow** and choose your repository. Leave the revision at `HEAD` for the default branch.
3. Set **Event name** to `push` and enter your **Workflow path**, for example `.github/workflows/ci.yml`. Click **Queue run**.

Open the run to follow the logs. Konro simulates the push event, so you can test the same commit again without pushing anything.

## What else can I do?

- **Run checks automatically.** [Schedule a nightly run](docs/queue.md#scheduled-runs) or [check new pull request commits](docs/github.md).
- **Try a test before committing it.** Ask your [coding agent](docs/mcp.md) to [add a regression test for one run](docs/api.md#one-off-tests). Your repository stays untouched.
- **Speed up the next run.** [Cache dependencies](docs/storage.md#dependency-cache) or [build a runner image](docs/runner-images.md) with your tools already installed.

[Browse the docs](docs/README.md) · [Compare with GitHub-hosted runners](docs/runners.md) · [Contribute](docs/development.md) · [MIT license](LICENSE)
