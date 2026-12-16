[Konro](../README.md) / [Documentation](README.md)

# Repositories and secrets

- [Add a repository](#add-a-repository)
- [Secrets only for the default branch](#secrets-only-for-the-default-branch)
- [API tokens](#api-tokens)

## Add a repository

1. Open the Konro web UI and navigate to **Repositories**.
2. Fill in:
   - **Name:** Short slug used in API and MCP calls (for example, `my-service`).
   - **Git URL:** HTTPS (`https://github.com/owner/repo.git`) or SSH (`git@github.com:owner/repo.git`) clone URL.
   - **Read-Only Clone Credential:**
     - **Public repository** for anonymous HTTPS access, or **Git account connection** to use saved credentials.
     - *HTTPS Read-Only Token / PAT* (for example, a fine-grained GitHub Personal Access Token with read-only `Contents` access).
     - *SSH Read-Only Deploy Key* (private key for a repository deploy key without write access).
   - **Default Runner Image:** Container image mapped to `ubuntu-latest` / `ubuntu-24.04` / `ubuntu-22.04` / `ubuntu-20.04` (defaults to `catthehacker/ubuntu:act-22.04`).
   - **Build the runner image from the repository:** optional, off by default, see [Build the runner image from the repository](runners.md#build-the-runner-image-from-the-repository).
   - **Per-Run Timeout:** Maximum run wall-clock duration in seconds before overdue containers are terminated (`timed_out`).
   - **Workflow Secrets:** Optional `KEY=VALUE` lines passed to `act`.
   - **Max Active Runs** and **Queue Priority:** optional, see [Sharing the queue fairly](queue.md#sharing-the-queue-fairly).
   - **Cancel Outdated Branch Runs** and **Default Branch:** optional, off by default, see [Cancel outdated branch runs by default](api.md#cancel-outdated-branch-runs-by-default).
   - **Default branch only secrets:** Use this field for deploy keys and anything a branch must not read. See [Secrets only for the default branch](#secrets-only-for-the-default-branch).
3. Click **Save repository**.
   - Clone credentials and workflow secrets are encrypted at rest with Fernet (`AES-128-CBC` + `HMAC-SHA256`), never returned by any API or UI response, and automatically masked (`***`) in run logs.
4. Click **Run HEAD** next to any repository to queue an immediate run from `HEAD`, or use the **Runs** page to specify a branch, tag, commit SHA, or workflow file.

## Secrets only for the default branch

Regular workflow secrets are available across branches. [Fork pull requests](github.md#fork-pull-requests) receive no secrets. Anyone who can push a branch, or trigger a run with an `operator` token, can read them. For deploy keys and other secrets a branch must not read, put them in **Default branch only secrets**, or tick them under that box when editing the repository.

A run gets these secrets only if the commit it checked out is the latest commit on the repository's default branch. Konro asks the Git server (`git ls-remote`) just after checkout; the ref someone asked for doesn't count. Runs of other branches, tags and older commits don't get them, and neither do runs with an overlay or a replacement workflow. The run's log says which secrets it didn't get and why. Other secrets work as before.

## API tokens

1. Open **API tokens** (**Tokens** on mobile) in the web UI.
2. Enter a **Token name** (for example, `coding-agent`) and choose an **Access role**.
3. Click **Create token** and copy the `actci_...` token immediately.
   - The plaintext token is shown **once**; only its `SHA-256` hash is stored in SQLite.
   - Every API and MCP request (reads and denials included) is recorded in the append-only **Activity** audit log.
   - Click **Revoke** at any time to immediately invalidate a token.

| Role | Capabilities |
| --- | --- |
| `operator` | Trigger runs (including overlays, replacement workflows, and `private` runs), cancel runs, list repos, set repository and workflow RAM and CPU limits, and read all run statuses and logs. |
| `viewer` | List repos, list runs, read run status for all runs, and read logs of **non-private** runs only (`private: true` logs and overlays are forbidden). |

Use the token with the [REST API](api.md) or an [MCP client](mcp.md).
