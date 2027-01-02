[Konro](../README.md) / [Documentation](README.md)

# Repositories and secrets

- [Add a repository](#add-a-repository)
- [Secrets only for the default branch](#secrets-only-for-the-default-branch)
- [Failure alerts](#failure-alerts)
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
   - **Allow runs on rented machines.** Optional, off by default. Allows eligible queued runs to use configured [rented machines](queue.md#rented-machines) when the server and profile allowlists also permit this repository.
   - **Allow Docker inside workflow jobs (risky):** shown only when the server allows it with [`KONRO_ALLOW_DIND_JOBS`](configuration.md#environment-variables).
3. Click **Save repository**.
   - Locally saved clone credentials and workflow secrets are encrypted at rest with Fernet (`AES-128-CBC` + `HMAC-SHA256`), never returned by any API or UI response, and automatically masked (`***`) in run logs.
   - With [Infisical configured](infisical.md#bind-git-and-workflow-credentials), choose **Infisical bindings** to assign an authorized alias to a Git connection or a workflow secret. Change its branch restriction or remove the binding there. Ordinary repository edits apply to local secrets only.
4. Click **Run HEAD** next to the repository to queue a run of `HEAD` at once, or use **Run workflow** on the **Runs** page to choose a branch, tag, commit SHA, workflow file or job.

To change a repository, click **Edit** next to it, then **Save changes**. **Limits** and **Schedules** next to it open its [RAM and CPU limits](queue.md#ram-and-cpu-limits) and [schedules](queue.md#scheduled-runs). To remove it, press and hold **Hold to remove**.

## Secrets only for the default branch

Regular workflow secrets are available across branches. [Fork pull requests](github.md#fork-pull-requests) receive no secrets. Anyone who can push a branch, or trigger a run with an `operator` token, can read them. For deploy keys and other secrets a branch must not read, put them in **Default branch only secrets**, or tick them under that box when editing the repository.

A run gets these secrets only if the commit it checked out is the latest commit on the repository's default branch. Konro asks the Git server (`git ls-remote`) just after checkout; the ref someone asked for doesn't count. Runs of other branches, tags and older commits don't get them, and neither do runs with an overlay or a replacement workflow. The run's log says which secrets it didn't get and why. Other secrets work as before.

## Failure alerts

Failure alerts are off by default. To enable them, open **Repositories**, choose **Edit** and scroll to **Failure alerts**. Enter a webhook URL and an optional bearer token, then select **Save alerts**. **Send test alert** sends a sample to the saved destination. **Hold to remove alerts** clears the rule, its credentials and outstanding deliveries.

Konro encrypts both fields. Leave them blank to keep them. Entering a URL replaces the destination, clears the previous token and discards pending alerts. Enter a new token at the same time if needed. Prefer HTTPS, since HTTP sends the token and payload in plain text. Konro checks every resolved address on save and before each POST. It refuses loopback, link-local, multicast and unspecified addresses and never follows redirects.

By default, the rule reports failures and timeouts for these runs.

- **Pushes** to the default branch. For [GitHub pushes](github.md), Konro uses the recorded branch even when it checked out a SHA. For other runs explicitly using the `push` event, Konro matches the requested branch against the repository default (or `main`). Enter exact names separated by commas to replace the default branch filter.
- **Scheduled runs** on any ref. This includes [Konro schedules](queue.md#scheduled-runs) regardless of the event passed to the workflow, and runs started with the `schedule` event. If a schedule joins a queued manual run, that run counts for the first schedule that joined it.

Private runs, pull requests, individual jobs, runs with overlays or replacement workflows, and cancellations do not send alerts. **First passing run after a failure** adds one recovery message per branch or schedule. Runs with the `schedule` event but no saved schedule are grouped by ref.

The webhook receives JSON with `run_id`, `repo`, `event`, `ref`, `commit_sha`, `status`, a masked `error_message` and `failed_jobs`. Setting the public address on the GitHub page adds `run_url`. The `text` and `content` fields hold a short summary. A test sends only the repository name, `event` and `status` set to `test`, and the two summary fields.

Delivery runs in the background. Connection failures and unsuccessful HTTP responses can retry after 10 seconds, one minute and five minutes. A recovery stops outstanding failure retries for that branch or schedule. Konro saves attempts in SQLite and resumes queued work after a restart. If a response is lost or the worker stops during a POST, Konro skips the retry because the recipient may already have the message. An undelivered message can be lost in this case. Receivers can deduplicate retries with the `Idempotency-Key` header, which holds the run ID.

The admin UI uses `GET`, `PUT` and `DELETE` on `/admin/api/repos/{repo_id}/alerts` and `POST` on `/admin/api/repos/{repo_id}/alerts/test`. These require admin access, and changes and tests require the admin CSRF token.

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
