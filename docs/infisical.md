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
docker compose exec -T web python3 -I - <<'PY'
import asyncio
from act_ci.config import load_settings
from act_ci.infisical import Resolver, Target, Unavailable

async def check():
    source = Resolver(load_settings().infisical)
    try:
        await source.resolve("runner-free", Target("overflow", profile="instabox", adapter="instabox"))
    except Unavailable:
        raise SystemExit("Connection check failed") from None
    print("Binding readable")

asyncio.run(check())
PY
```

Check success, revoke read access and expect failure, then restore access and
repeat. The normal CI suite uses a synthetic loopback HTTPS service and fake
providers. It never needs a live account.
