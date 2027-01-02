[Konro](../README.md) / [Configuration](configuration.md)

# Read credentials from Infisical

Enable this on a Konro server that includes Infisical support. The feature is
off by default. Existing encrypted repository secrets and server-supplied
provider keys continue to work. Use one source for each credential.

## Set up the identity

1. In a separate Infisical project or folder, create a
   [machine identity with Universal Auth](https://infisical.com/docs/documentation/platform/identities/universal-auth).
   Grant only read access to the exact environment and folders you intend to use.
   Keep the identity separate from jobs and restrict its allowed addresses where
   practical. Set a short access-token lifetime.
2. Use the organization's approved secret delivery mechanism to mount the client
   secret read-only on **web**. The mount should contain only the client secret,
   with an optional final newline. Restrict its permissions to the server user.
   Keep it outside the checkout, Docker build context, data volume, logs, backups,
   job workspaces, caches and shared volumes. Keep the master key and administrator
   login independent of Infisical.
3. Put the non-secret alias configuration in a separate read-only file and set
   `KONRO_INFISICAL_CONFIG_FILE` to its absolute path **inside web**. Only server
   administrators should be able to change these mounts. Use the exact HTTPS
   origin for the region that hosts the project or the self-hosted server. The
   origin must have no credentials, query, fragment or path. System certificate
   roots are used by default. For a private CA, mount its PEM file read-only and
   add `"ca_file": "/run/konro-vault/ca.pem"` at the top level.

Here is an example of `config.json` for single-provider mode. Substitute the
machine identity's client ID and the project's ID. Use the environment slug and
exact absolute folder path, including `/` for the root folder.

```json
{
  "origin": "https://us.infisical.com",
  "client_id": "replace-with-client-id",
  "client_secret_file": "/run/konro-vault/client-secret",
  "aliases": {
    "runner-free": {
      "project_id": "replace-with-project-id",
      "environment": "prod",
      "path": "/runners",
      "key": "FREE_RUNNER_KEY",
      "target": {
        "kind": "overflow",
        "profile": "instabox",
        "adapter": "instabox"
      }
    }
  }
}
```

An alias may have 1–64 lowercase letters, digits, underscores and hyphens, starting
with a letter or digit. Each source can have only one binding definition. Keep
folder and key names simple, using letters, digits, underscores, dots or hyphens.
Use direct shared secrets. Konro disables imports and expansion of references
when [reading one key](https://infisical.com/docs/api-reference/endpoints/secrets/read).

## Bind Git and workflow credentials

A server administrator may add entries like these inside `aliases`. Each
repository must match its configured name and Git clone URL exactly, including
the trailing `.git` if present. The examples below use three different sources.
Use your own project IDs, folders and secret names.

```json
{
  "docs-tests": {
    "project_id": "replace-with-project-id",
    "environment": "prod",
    "path": "/ci/docs",
    "key": "INTEGRATION_TOKEN",
    "target": {
      "kind": "workflow",
      "repo": "docs",
      "url": "https://github.com/example/docs.git",
      "name": "TEST_TOKEN"
    }
  },
  "docs-clone": {
    "project_id": "replace-with-project-id",
    "environment": "prod",
    "path": "/git",
    "key": "DOCS_READ_TOKEN",
    "target": {
      "kind": "git",
      "credential_type": "token",
      "repo": "docs",
      "url": "https://github.com/example/docs.git"
    }
  },
  "shared-clone": {
    "project_id": "replace-with-project-id",
    "environment": "prod",
    "path": "/git",
    "key": "SHARED_READ_KEY",
    "target": {
      "kind": "shared_git",
      "credential_type": "deploy_key",
      "repositories": {
        "web": "git@github.com:example/web.git",
        "api": "git@github.com:example/api.git"
      }
    }
  }
}
```

Use `token` for HTTPS and `deploy_key` for SSH on either kind of Git binding.
Use read-only credentials. A shared key must already have access to every listed
repository where you intend to use it. If the forge allows a deploy key on just
one repository, use separate keys. Preserve private key line breaks in Infisical.
Keep distinct workflow names even when compared without regard to case.
Konro reads log output one line at a time. External Git and workflow
credentials need a line that the log masker recognizes. Single-line values
need at least three characters after trimming whitespace. For multiline values,
at least one trimmed line must have six or more characters and must not start
with `-----`. Keep sensitive data off shorter lines and PEM headers. Treat
those as visible in line-by-line output.

1. Back up the installation before updating. Keep the master key separately.
   Update the server and mount the configuration as above. For Git and workflow
   bindings alone, omit the overflow settings. Register the repository before
   assigning an alias. Choose no clone credential if you need to save a private
   repository before binding its key.
2. As a signed-in admin, open **Repositories → Infisical bindings**. Choose the
   destination, then the alias under **Credential source**. Only matching choices
   appear. To connect a shared alias, first move any repositories outside its
   allowlist off the shared Git connection. API and MCP operators cannot assign
   a shared external credential when registering a repository.
3. For a workflow secret, review **Default branch only**. New secrets start with
   this selected. Replacing a saved secret keeps its current setting unless you
   change it. Confirm any replacement and choose **Save binding**. Konro removes
   the current local copy in the same transaction. Old backups may still contain
   its encrypted value.
4. Choose **Check saved alias**. This verifies read access to that exact saved
   secret and validates the input format. It cannot test Git login, SSH access or
   the workflow itself. Run a trusted revision to test the destination. A check
   is temporary and starts as **Unverified** after reloading or restoring.

Changing the Git destination requires removing incompatible aliases first. To
roll back one binding, choose **Store a replacement locally**, supply a fresh
value, review the branch restriction, confirm and save. **Remove this binding**
leaves that destination without a credential. Both actions work during a source
outage. Neither changes Infisical. To roll back the server version itself,
restore the matching pre-upgrade backup and master key before starting the old
version. Earlier versions cannot enforce the bindings.

### What reaches a job

Konro resolves clone credentials on the server just before Git checkout. It
does not forward these, the machine identity or the provider key to jobs. A
fork PR receives no clone or workflow lookups. A planner can need Git access
but does not fetch workflow values. Each group that executes gets its own
snapshot. Changing an Infisical value affects later attempts without a restart.

Konro evaluates [default branch restrictions](repositories.md#secrets-only-for-the-default-branch)
and rental eligibility before fetching workflow values. Protected secrets stay
local and are withheld from changed workflows, overlays and older revisions.
Regular workflow secrets can reach code submitted by an operator and, with
overflow enabled for the repository, a rented machine. Only grant them to
repositories where you trust those users and execution environments.

The snapshot supplies the reuse key, masking and actual execution. A changed
value invalidates an otherwise identical pass. Konro writes the authorized
inputs to restricted temporary files and removes them after use. With an
external workflow input, the whole map uses the runner's YAML parser so `$`
references in stored values stay literal. Check local secrets for reliance on
dotenv interpolation before mixing sources. A required lookup failure stops
the affected operation. There is no fallback copy. Log masking limits accidental
exposure. A workflow with access to a value can deliberately disclose it in
output or artifacts. Treat those workflows and the people who can change them
as trusted.

## Configure overflow

This Compose override assumes the server already has a dedicated read-only
directory containing the two files. Change the host path for your secret mount.
Apply it alongside the normal Compose file for every deployment.

```yaml
services:
  web:
    environment:
      KONRO_INFISICAL_CONFIG_FILE: /run/konro-vault/config.json
      KONRO_OVERFLOW_PROVIDER: instabox
      KONRO_OVERFLOW_API_KEY_ALIAS: runner-free
    volumes:
      - type: bind
        source: /run/secrets/konro-vault
        target: /run/konro-vault
        read_only: true
        bind:
          create_host_path: false
```

In single-provider mode, the profile ID is the adapter name (`instabox` or
`daytona`). Remove the corresponding inline API key, including any legacy
environment alias, in the same deployment. In multi-profile mode, omit both
single-provider variables and put `api_key_alias` on the matching entry of
`KONRO_OVERFLOW_PROVIDERS` instead. For example, use the following array and
change `target.profile` in the example above to `free`.

```json
[
  {
    "id": "free", "adapter": "instabox", "api_key_alias": "runner-free",
    "cpus": 4, "ram_mb": 8192, "repos": ["docs"], "max_machines": 1
  }
]
```

Keep only locally managed profile keys in `KONRO_OVERFLOW_API_KEYS`. Omit that
variable if every profile uses an alias. Supply no provider keys in the profile
array. [Repository opt-in, capacity and spending limits](queue.md#rented-machines)
still apply. Keep the same profile ID and provider account when rotating a key.
Drain and reconcile all leases before moving accounts, retiring a profile or
changing IDs.

## Rotate, recover and roll back

Konro validates the alias file and provider scopes at startup without contacting
Infisical. The server reads the bootstrap mount at
[login](https://infisical.com/docs/api-reference/endpoints/universal-auth/login)
and keeps only the bearer token between lookups for at most five minutes, less
than the server's reported TTL. Simultaneous logins share a request. A rejected
access token allows one new login and one more read. Secret values are fetched
again for each allocation and cleanup sweep. Changes to the alias configuration
require a restart. Rotation of values within the same source does not.

- **Provider rotation** — Issue the new key for the same project or workspace.
  Allow existing machines to finish before revoking the old key. Each active
  run holds its existing client through deletion. A later sweep uses the
  current key to retry unconfirmed cleanup. Check the overflow ledger and
  provider console after rotation.
- **Identity rotation** — Replace the server-only bootstrap mount through the
  secret delivery mechanism. Confirm a fresh login after the previous access
  token expires before retiring the old credential. When a file is bind-mounted
  individually, replacing its inode on the host may require remounting it.
- **Outage** — An unreadable provider credential before allocation releases the
  unused reservation and returns the job to the local queue. A lookup failure
  cannot select another paid provider. Unconfirmed deletions stay pending for a
  later sweep. Do not remove the profile to clear a pending charge. Verify the
  account, restore read access, and let cleanup reconcile actual machines.
  Admin sign-in, logs, local jobs with local inputs and database backups remain
  available during an Infisical outage.
- **Rollback** — Drain, back up, and reconcile outstanding rentals. Restore the
  previous server-managed source and remove its corresponding alias selection
  together. Recreate web and verify the configured profiles and bounds before
  resuming. Keep the secret mounts available separately from database backups.

## Optional connection test

Use an isolated installation, a disposable project and a dummy value. Leave
rentals disabled and repositories opted out. The following command checks the
example binding against Infisical without creating a machine, displaying a
value or using a provider API. Run it from the deployment directory with the
same Compose files as the server. It checks access to the configured key only.

```bash
docker compose exec -T web konro check-provider-key instabox
```

Check success, revoke read access and expect failure, then restore access and
repeat. To test a workflow binding with no provider account, use a disposable
repository and a dummy secret in the folder permitted for that repository.
Save the binding and verify read access. Run a job that checks only whether
the dummy value equals an expected test marker. Rotate it, repeat the same
revision and verify the job sees the change. Remove the binding and revoke
the disposable identity when finished. The normal CI suite uses a synthetic loopback HTTPS service and fake
providers. It never needs a live account.
