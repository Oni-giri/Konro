[Konro](../README.md) / [Documentation](README.md)

# GitHub pushes, pull requests and commit statuses

Konro can start runs for [pushes](#run-pushes) and [pull requests](#run-new-pull-request-commits).
You can also [post results](#commit-statuses) for a whole workflow, individual jobs, or both.

**Everything here is off by default.** Until you turn it on in the **GitHub** page, Konro
never contacts GitHub's API and the webhook address answers `404 Not Found`.

Only `github.com` repositories are supported.

---

## Choose one entry workflow per trigger

On **GitHub → Repositories**, enter an exact **PR workflow** and **Push workflow** independently.
For Konro itself, use `.github/workflows/tests.yml` for both. The [CI pilot](ci-pilot.md)
inlines the web jobs from `.github/workflows/frontend.yml` so they can be scheduled independently.
Manual runs keep their own selection.

**A blank field runs all workflows matching the event name.** Existing installations start in
this mode. The runner may select tag-only release workflows for a branch push, including jobs
that share IDs with tests. Choose a file explicitly before enabling automatic runs on such a
repository. Keep release credentials away from test workflows.

Use one case-sensitive `.yml` or `.yaml` file under `.github/workflows/`, including subdirectories.
No globs, absolute paths, traversal or symlinks. At checkout Konro verifies the selected file,
the trigger and branch, and local reusable workflows. Missing or incompatible files fail the
run. The selector supports literal branch names and `*` or `**` filters. A PR uses the target
branch and a `synchronize` event. Use a dedicated test entry without path filters or conflicting
`.actrc` flags. Existing branch restrictions, fork approval and access rules still apply.

The selection is saved when queued, including when approving a fork. The run details, API and
activity log identify the file. Reruns keep that choice even after a setting changes. In the
admin API, set `pr_workflow` or `push_workflow` to an empty string to clear it. An omitted or
null field keeps the previous value.

**Before changing branch protection**, watch the new status on a PR. Choosing `tests.yml`
changes the whole-run status from `act-ci/pr/all` to `act-ci/pr/tests.yml` for pull requests
and from `act-ci/all` to `act-ci/tests.yml` for pushes. Choose distinct basenames for workflows
that need separate statuses.

## Run pushes

1. Set up a [signed webhook](#webhooks-optional) for **Pushes**. Pushes need no polling token.
2. On the **GitHub** page, under **Repositories**, tick **Run pushes** for the repository.
3. Leave **Push branches** blank for the default branch. Konro uses the default branch configured
   for the repository, then the one in GitHub's event, falling back to `main`. To select branches
   explicitly, enter exact, case-sensitive names such as `main,release/next` and click **Save**.
   Include the default branch in that list if you want to keep running it.

Only enable branches whose contributors you trust. A push runs with the repository's normal
permissions. The checks for secrets marked default branch only still use the Git server's
current default branch head.

Each matching push tests the exact commit from the event's `after` field, even if the branch
moves before checkout. The workflow sees a `push` event with the branch ref and SHA.
Tags and branch deletions are ignored. **Cancel outdated branch runs** lets a newer push
replace a push on the same feature branch. When GitHub supplies the previous tip, only that
commit's run can be replaced, even if deliveries arrive out of order. This leaves the default branch, `main`,
`master`, pull requests and manual runs alone.

You can also [send failure alerts](repositories.md#failure-alerts) for these runs.

## Run new pull request commits

1. Create a fine-grained token at <https://github.com/settings/personal-access-tokens> with
   access to the repositories you want, and only the repository permission
   **Pull requests: Read-only**. This token is separate from the clone credential.
   Public repositories work without it, but GitHub then allows only 60 checks an hour.
2. In Konro, open **GitHub**, paste it as the **Pull request token**, and save.
3. On the same **GitHub** page, under **Repositories**, tick **Run new PR commits** for each
   repository and click the **Save** button in its row.

Konro then checks GitHub's list of open pull requests every 60 seconds
(`KONRO_GITHUB_POLL_SECONDS`, at least 15). By default it tests the **PR head**.
For each new head commit it queues one run.

- The run tests exactly that commit, with the `pull_request` event. act gets a small event file,
  so `github.event.pull_request.number`, `github.head_ref` and `github.base_ref` work.
- The run uses `cancel_outdated` with group `pr-<number>`, so a new commit replaces the older
  run of the same pull request. Other pull requests and branch runs aren't affected.
  Runs you start for `main`, releases or deployments never use a group, so they're never
  cancelled this way.
  Only runs of that same pull request are replaced, even if another run uses the group
  `pr-<number>` (such as a branch called `pr-7` when **Cancel outdated branch runs** is on).
  Those runs never cancel a pull request run or merge into one either.
- Each commit runs only once, even after a restart, a failed check, or when a webhook and a
  check both find it.
- Pull requests that are already open when you turn this on are recorded but not run. They run
  from their next commit. To test one now, start a run on the **Runs** page with its commit SHA.
- If GitHub is down or rate limits Konro, the check is logged and tried again later. It never
  affects runs.

Pull requests from forks never start on their own. See below.

## Test the proposed merge

Enable **Test proposed merge** alongside **Run new PR commits** for a repository. The same
pull request read token and repository checkout permissions apply. Use a separate commit
status token if you want to publish results. No publishing token or privileged PR event is
needed. The default remains PR head on existing installations.

For each open PR, Konro reads [GitHub's test merge](https://docs.github.com/en/rest/pulls/pulls#get-a-pull-request).
A signed PR or push event wakes the poller. Reordered events cannot directly queue an older
revision. Each revision records the repository, PR, branch, head, base, proposed merge and
selected workflow. At checkout Konro fetches `refs/pull/<number>/merge` from the base
repository, verifies the commit and its ordered base and head parents, and runs that tree.
The event keeps both parent SHAs. A change to either parent or to the merge object replaces
the old run. This follows the [GitHub pull request event](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request).

- **Pending** means GitHub is computing a merge. Konro backs off between checks and respects
  rate limits. **Conflicted** requires resolving the conflict on GitHub. For **inaccessible**,
  check repository visibility and token permissions. A closed PR stops further testing.
- If the merge ref changes or disappears during checkout, Konro retries the fetch, then
  reports a failure. The next poll reconciles the current PR. A historical retry requests
  only the recorded object and can fail if GitHub no longer serves it.
- A fork always requires approval for the particular proposed merge. Inspect the base, head
  and merge before approving. Changing the merge requires fresh approval. All fork
  restrictions below still apply.
- Check **Run details** or the `pull_request` field in the API and MCP for both parents and
  the target revision. `commit_sha` records the actual checkout. Old head records may lack
  a base SHA. Roll back with the database backup made before the schema upgrade.

With a selected `tests.yml`, the whole-workflow context is `konro/merge/tests.yml` on the
merge commit. With no selection it is `konro/merge/all`. A head check and a partial retry
cannot publish a passing whole-merge status. Before requiring it, compare both systems on
a disposable PR, confirm the tested SHAs and inspect GitHub's merge box, including after a
base change. GitHub [may use head checks when no merge status exists](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/collaborating-on-repositories-with-code-quality-features/troubleshooting-required-status-checks#conflicts-between-head-commit-and-test-merge-commit).
Keep the existing gate while evaluating. Merge queues and `merge_group` events are separate.

## Fork pull requests

Code from a fork is written by someone you may not trust. The Docker sidecars are privileged,
so resource limits don't contain hostile code. **For untrusted code, use a dedicated server
that has nothing else on it and no access to your private network.**

When a fork pull request gets a new commit, Konro lists the commit under **Fork commits
waiting for approval** and does nothing else. Once a pull request has been seen as coming from
a fork, it's always treated as one, even if its details on GitHub change.

Before approving, read the changes on GitHub, including `.github/workflows`. Then enter your
name and click **Approve and run**:

- Only that commit is approved. A new commit, or a force-push, needs a new approval, and older
  unapproved commits of the pull request can no longer be approved.
- Konro records who approved which commit and when. The run shows
  `github-fork-pr (approved by <name>)`, and **Recent pull request commits** lists every
  approval.
- Konro checks that the commit it checked out is exactly the approved one, and fails the run
  otherwise.

An approved fork run gets:

- **no workflow secrets** (the secrets file is empty),
- **no saved credentials**: the code is cloned anonymously, so the repository's clone URL must
  be a public `https://` URL. The GitHub tokens are never available to any workflow.
- **no Docker access**, even if the repository allows Docker in jobs.
- **no private network exceptions**: jobs can't reach the networks allowed on the Repositories page or
  in `KONRO_JOB_ALLOWED_NETWORKS`. The server-wide list is meant for your own repositories, and
  one approval can miss something, so fork code never gets past the job firewall.
- **no secrets marked default branch only**, even if the commit is also on the default branch
  (it gets no secrets at all).
- **no dependency cache**: it can't read or save entries, even if the commit is also on a branch.
- **no Run again**: each run of fork code needs its own approval.
- **no reused results**: a fork run always runs, and no other run reuses its result.

Konro also refuses to run a fork commit that could ask act for more access:

- `.actrc` in the repository is deleted, and act runs from an empty folder, so the pull request
  can't add act options such as `--privileged`.
- Symbolic links that point outside the repository are refused.
- Workflows (in `.github/workflows`, including subfolders) are refused if a job sets
  `container.options`, `container.volumes`, or the same keys on a service, sets `container`
  or `services` with an expression, or calls a reusable workflow from another repository.
  Workflow files that can't be read are refused too.

A fork commit can't be run any other way. Runs asked for by hand (UI, API or MCP) refuse fork
commits Konro has seen and, for repositories with **Run new PR commits** on, refs containing
`pull/<number>`, and fork runs have no **Re-run commit** button. A run that checks out a known
fork commit without approval fails, unless the Git server lists that commit as the head of one of
the repository's branches (for example after a fast-forward merge).

These checks reduce the risk; they don't make hostile code safe. Approved code still runs with
network access, and a container escape could reach the sidecar and the server.

## Webhooks (optional)

Webhooks require GitHub to reach your server. Push runs start only from webhooks. For pull
requests, polling continues and a commit found by both methods runs only once. The same
fork approvals apply.

1. Create a random secret, for example with `openssl rand -hex 32`.
2. In **GitHub > Webhook**, paste the secret, tick **Turn the webhook on**, and save.
3. In the GitHub repository, open **Settings > Webhooks > Add webhook**:
   - Payload URL: `https://<your public address>/api/v1/github/webhook`
   - Content type: `application/json`
   - Secret: the same secret
   - Under **Let me select individual events**, choose **Pushes**, **Pull requests** or both.

Konro checks the `X-Hub-Signature-256` signature of every request and refuses requests that
don't match. Konro keeps delivery IDs for seven days to ignore duplicate deliveries.
If queueing a push fails, Konro returns HTTP 503 with `{"ok": false, "result": "queue_error"}`.
Redelivering that event retries only the repositories that still need a run. Responses
never include run details.

Accepted requests are recorded in
the **Activity log** as `github-webhook`. Refused ones (bad signature, too large) are recorded at
most once a minute per reason, with how many more there were, so anyone sending requests can't
fill the log. Requests while the webhook is off aren't recorded.

### Expose only the webhook address

Never make the whole app reachable from the internet. Forward exactly the path
`/api/v1/github/webhook` and answer everything else with `404`. Also set
`KONRO_ADMIN_PASSWORD` if a proxy on the same computer forwards to Konro (see
[Who can open the admin pages](security.md#who-can-open-the-admin-pages)).

**Caddy:**

```caddy
hooks.example.com {
	handle /api/v1/github/webhook {
		reverse_proxy 127.0.0.1:8755
	}
	handle {
		respond 404
	}
}
```

**nginx:**

```nginx
location = /api/v1/github/webhook {
    proxy_pass http://127.0.0.1:8755;
    client_max_body_size 5m;
}
location / {
    return 404;
}
```

**Cloudflare Tunnel** (`cloudflared` config, also usable from the Cloudflare app on Umbrel):

```yaml
ingress:
  - hostname: hooks.example.com
    path: ^/api/v1/github/webhook$
    service: http://127.0.0.1:8755
  - service: http_status:404
```

### On Umbrel

Umbrel's app proxy asks for the Umbrel login on every path except those in
`PROXY_AUTH_WHITELIST`, which for Konro is `/api/*,/mcp,/mcp/*`. The webhook is under
`/api/`, so it already passes through without the Umbrel login and uses its own signature
check instead. **Don't add anything to `PROXY_AUTH_WHITELIST`**: no change is needed, and
any other path you add would skip the Umbrel login.

Umbrel isn't reachable from the internet by default. To let GitHub reach the webhook, use a
tunnel (such as the Cloudflare Tunnel example above, with `service:` pointing at Konro's address
on your Umbrel, for example `http://umbrel.local:8755`) and forward **only** the path
`/api/v1/github/webhook`. Don't forward `/`, `/api/*` or `/mcp`: the admin pages rely on the
Umbrel login, and the API and MCP don't need to be public.

## Commit statuses

Konro can show each run's result on the commit it tested.

1. Create a second fine-grained token with only the repository permission
   **Commit statuses: Read and write**. Konro never uses the pull request token for this, and
   cloning stays read-only.
2. Paste it as the **Commit status token** on the **GitHub** page.
3. Optionally set **Link results to**, the address people use to open Konro, such as
   `https://ci.example.com`. Results then link to the run page. Leave it blank if Konro is only
   on your private network: a link GitHub users can't open is worse than none.
4. Under **Repositories**, tick **Post results** for the run, **Post job results** for each
   job, or both. Click **Save** in that repository's row.

### Job results and branch protection

Use `konro/<job_id>` as the required status. For example, a job declared under `jobs.lint`
reports as `konro/lint` on pushes, pull requests and reruns. Renaming a workflow or changing
the job's display name keeps this context when act supplies the same job ID. Use distinct
IDs for different required jobs across workflows. Jobs sharing an ID share a status.

Konro discovers jobs from act's step logs. A job that never appears in the logs has no
status, so choose required jobs that run on every relevant commit. When the job ID and SHA
are known, a queued or running job reports `pending`. A skipped job reports `success`.
A timeout ends unfinished jobs with `failure`, and cancellation ends them with `error`.
Rerunning one failed job updates just that job on the original commit, even if act also
runs dependencies. Each status links to the run when **Link results to** is set.

### Run results

| Run | Commit status | Description |
| --- | --- | --- |
| queued or running | `pending` | Waiting in the Konro queue / Running in Konro |
| passed | `success` | Passed in Konro |
| failed | `failure` | Failed in Konro (exit code N) |
| timed out | `failure` | Timed out in Konro |
| cancelled | `error` | Cancelled in Konro, or Cancelled: replaced by a newer Konro run |

- The status name (context) is `act-ci/<workflow file>`, or `act-ci/all` when the run runs every
  workflow. Pull request runs use `act-ci/pr/<workflow file>`, so a PR run and a branch run of
  the same commit don't overwrite each other. Use these names in branch protection rules.
- A run of only one job adds the job: `act-ci/<workflow file>/<job>`. It never changes the
  status of the whole workflow, so a passing job can't hide a failing workflow.
- Konro can post `pending` once the commit is known. A webhook push or PR has a known SHA
  at queue time. A manual branch run gets its SHA at checkout.

### Delivery rules for both options

- Each option applies only to runs created after you enable it. Private runs and runs with
  overlay files or a replacement workflow are never posted, because they don't test the commit
  as it is. A finished run more than 7 days old whose result couldn't be posted (for example
  because GitHub was unreachable all that time) is no longer retried.
- An older run of the same commit never overwrites a newer run's result.
- If GitHub can't be reached, Konro tries again a few times with growing delays, then gives up.
  The run's own result never changes.

## Tokens and secrets

All three GitHub credentials (pull request token, commit status token, webhook secret) are
encrypted at rest like the other credentials, never shown again, never returned by the API or
MCP, never given to workflows, and masked (`***`) in run logs and error messages. Tick
**Remove this token** to delete one.
