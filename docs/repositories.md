[Konro](../README.md) / [Documentation](README.md)

# Repositories and secrets

- [Add a repository](#add-a-repository)
- [Secrets only for the default branch](#secrets-only-for-the-default-branch)
- [API tokens](#api-tokens)

## Add a repository

1. Open **Repositories** in the web UI (**Repos** on a phone).
2. Fill in **Add repository**:
   - **Repository name:** a short name used in API and MCP calls, for example `my-service`.
   - **Git clone URL:** HTTPS (`https://github.com/owner/repo.git`) or SSH (`git@github.com:owner/repo.git`).
   - **Read-only clone credential:**
     - **Use the Git account connection** (the default) uses the credential saved under **Git account connection** at the top of the page, so you paste nothing per repository.
     - **Public repository** clones anonymously over HTTPS.
     - **Per-repo HTTPS token**, for example a fine-grained GitHub personal access token with read-only `Contents` access, or **Per-repo SSH deploy key**, the private key of a deploy key without write access. Paste it in **Credential secret**.
   - **Default runner container image:** the image used for `ubuntu-latest`, `ubuntu-24.04`, `ubuntu-22.04` and `ubuntu-20.04` (`catthehacker/ubuntu:act-22.04` unless [`KONRO_DEFAULT_RUNNER_IMAGE`](configuration.md#environment-variables) says otherwise). See [runner images](runner-images.md).
   - **Run timeout (seconds):** the longest a run may take (1800 by default, at most 86400). Overdue runs are stopped and end as `timed_out`.
   - **Workflow secrets:** optional `KEY=VALUE` lines passed to `act`.
   - **Default branch only secrets:** the same, for deploy keys and anything a branch must not read. See [Secrets only for the default branch](#secrets-only-for-the-default-branch).
   - **Private networks jobs may reach:** see [What jobs can reach on the network](security.md#what-jobs-can-reach-on-the-network).
   - **Build the runner image from the repository:** optional, off by default. See [Build the runner image from the repository](runners.md#build-the-runner-image-from-the-repository).
   - **Reuse a recent passing result (hours, 0 = off):** optional, off by default. See [Reuse a recent passing result](api.md#reuse-a-recent-passing-result-opt-in).
   - **Max active runs** and **Queue priority:** optional. See [Sharing the queue fairly](queue.md#sharing-the-queue-fairly).
   - **Cancel outdated branch runs** and **Default branch:** optional, off by default. See [Cancel outdated branch runs by default](api.md#cancel-outdated-branch-runs-by-default).
   - **Allow Docker inside workflow jobs (risky):** shown only when the server allows it with [`KONRO_ALLOW_DIND_JOBS`](configuration.md#environment-variables).
3. Click **Save repository**.
   - Clone credentials and workflow secrets are encrypted at rest with Fernet (`AES-128-CBC` + `HMAC-SHA256`), never returned by any API or UI response, and automatically masked (`***`) in run logs.
4. Click **Run HEAD** next to the repository to queue a run of `HEAD` at once, or use **Run workflow** on the **Runs** page to choose a branch, tag, commit SHA, workflow file or job.

To change a repository, click **Edit** next to it, then **Save changes**. **Limits** and **Schedules** next to it open its [RAM and CPU limits](queue.md#ram-and-cpu-limits) and [schedules](queue.md#scheduled-runs). To remove it, press and hold **Hold to remove**.

## Secrets only for the default branch

Regular workflow secrets are available across branches. [Fork pull requests](github.md#fork-pull-requests) receive no secrets. Anyone who can push a branch, or trigger a run with an `operator` token, can read them. For deploy keys and other secrets a branch must not read, put them in **Default branch only secrets**, or tick them under that box when editing the repository.

A run gets these secrets only if the commit it checked out is the latest commit on the repository's default branch. Konro asks the Git server (`git ls-remote`) just after checkout; the ref someone asked for doesn't count. Runs of other branches, tags and older commits don't get them, and neither do runs with an overlay or a replacement workflow. The run's log says which secrets it didn't get and why. Other secrets work as before.

## API tokens

1. Open **API tokens** in the web UI (in the **Menu** on a phone).
2. Under **Create bearer token**, enter a **Token name** (for example, `coding-agent`) and choose an **Access role**: **Operator** or **Viewer**.
3. Click **Create token** and copy the `actci_...` token immediately.
   - The plaintext token is shown **once**; only its `SHA-256` hash is stored in SQLite.
   - Every API and MCP request (reads and denials included) is recorded in the append-only **Activity log**.
   - To invalidate a token at once, press and hold **Hold to revoke** next to it under **Issued tokens**.

| Role | Capabilities |
| --- | --- |
| `operator` | Trigger runs (including overlays, replacement workflows, and `private` runs), cancel runs, list repos, set repository and workflow RAM and CPU limits, and read all run statuses and logs. A run can be any code, so an operator token can read the repository's regular secrets: only [default branch only secrets](#secrets-only-for-the-default-branch) are held back from runs with overlays or a replacement workflow, and from other commits. |
| `viewer` | List repos, list runs, read run status for all runs, and read logs of **non-private** runs only (`private: true` logs and overlays are forbidden). |

Use the token with the [REST API](api.md) or an [MCP client](mcp.md).
