[Konro](../README.md) / [Configuration](configuration.md)

# Keep installation defaults across upgrades

On a fresh installation, the first validated configuration records a small set of defaults in SQLite. An explicit setting wins even when it equals the release default. The first nonblank name wins, starting with `KONRO_` and then its [legacy alias](configuration.md). Remove both to reveal the saved default. Changing the environment never changes the saved default.

On **Impact → Installation defaults**, expand the preview. Compare the running value, saved value and origin, proposed default and impact. Check only the changes you want, then choose **Adopt selected defaults**. Restart the server to apply them. An override continues to mask the saved value. A disabled provider stays disabled. You need administrator access. API and MCP bearer tokens cannot inspect or adopt defaults.

## Before moving from an older build

1. Save a database backup and its separate master key. Record the **running** revision and deployment profile. For a build from a clean checkout that still matches the running container, use `git rev-parse HEAD`. Package version 0.4.1 and schema 25 cannot distinguish the two overflow policies.
2. Run the new CLI's read-only check below. Use `single` for the source Compose file, `multi` for the multi-slot file, `vps` for the published-image file, or `standalone` for Python. Use the original profile. Check the output against the previous deployment.
3. Drain and stop the old server. Select the same data volume and environment when running the new CLI. Import the verified choice **before** starting the new server. The first successful write can migrate the database. Start the new server, inspect the preview and verify its queue policy.

For example, the last source build with the two-minute wait used this revision. Substitute the full verified revision and profile of your own installation.

```bash
revision=f03e68334607df44e5e373bd1ae3f1850344eb30
konro defaults check --revision "$revision" --profile single
konro defaults import --revision "$revision" --profile single
konro defaults preview
```

With Compose, use the new image and the existing project and volume. For example, run `docker compose -p "${COMPOSE_PROJECT_NAME:?Set the existing project name}" run --rm --no-deps --entrypoint konro web defaults preview`. Use the same prefix for `defaults import`, `defaults adopt` and `defaults set-delay`. The three supplied Compose files carry the original inputs separately so an injected fallback for an old image cannot become an override. Update the Compose file along with the image. Custom templates must distinguish omitted settings from explicit values. Avoid copying resolved defaults into your environment.

**Compose override files** — Use `KONRO_*` names directly under `services.web.environment`, especially when upgrading from 0.5.0. That release could overlook [legacy aliases](configuration.md) added directly by an override file. With the updated application and Compose templates, changes to those aliases also take effect. Compose does not tell the container when a direct alias repeats the exact compatibility fallback for Docker access, concurrent jobs, RAM or CPUs. To pin one of those values, use the canonical name or supply the alias through the host environment. All three overflow settings have an empty compatibility fallback, so a direct legacy zero remains explicit. Check the preview after upgrading.

The import accepts only reviewed Git revisions and profiles. The implicit queue delay was 120 seconds on the main revisions from #76 through #79 and zero on #81 and #87. See the [complete list](../src/act_ci/installation.py). Existing saved decisions take precedence over a later import. The pre-overflow schemas introduce the new overflow setting with today's default and keep providers disabled unless you configure one.

**Unknown previous revision** — Choose the delay deliberately. For example, `konro defaults set-delay 120` keeps the two-minute wait. Use `konro defaults set-delay 0` for immediate overflow. An explicit environment delay also works until you remove it. With an unrecognized overflow-era database and no choice, the server holds new rentals at zero capacity. Local CI and cleanup of existing rentals remain available. Docker inside jobs stays restricted when the old profile is unknown. To enable it, review the permissions and explicitly set `KONRO_ALLOW_DIND_JOBS=1` or adopt the single-slot source profile's default. Per-repository trust checks still apply.

## Headless operation

- `konro defaults preview` opens the database read-only and shows the values that the next startup will use with this environment. It never writes the baseline. The running server's preview shows current values until restart.
- `konro defaults adopt OVERFLOW_AFTER_SECONDS DEFAULT_RUN_CPUS` adopts just those two defaults. Use unprefixed names. The local administrator needs write access to the data folder. Stop the server for CLI changes. Writes are transactional, and repeated choices produce no new audit entry.
- If a security fix makes a saved numeric value unsupported, startup refuses it. Inspect the reported name, then adopt a supported default with the stopped-server CLI. Repair invalid or damaged metadata from a trusted backup.
- A backup carries the baseline. Restore replaces it with the backup's baseline. The prior database saved during restore retains its own settings. For [rollback](vps.md#roll-back-an-update), use the matching old binary, Compose file and pre-upgrade backup. Older binaries ignore the new policy, so keep any explicit limits in place.

## What is protected

| Scope | Recorded defaults |
| --- | --- |
| Rental timing and capacity | `OVERFLOW_AFTER_SECONDS`, `OVERFLOW_MAX_MACHINES`, `OVERFLOW_MAX_HOURS` |
| Docker inside jobs | `ALLOW_DIND_JOBS`. A move to a more restrictive profile also restricts its implicit value. |
| Local work and reservations | `CONCURRENT_JOBS`, `DEFAULT_RUN_RAM_MB`, `DEFAULT_RUN_CPUS` |

Provider selection, credentials, prices, per-profile limits, spending caps and repository opt-ins remain explicit. Server-wide RAM and CPU budgets, slot topology, network exceptions and artifact visibility are separate deployment controls. Inspect those settings during upgrades. The baseline never grants repository permissions, removes provider limits or disables mandatory checks. InstaBox Free still allows only one machine.

### Release checklist

- Review every change in cost, access, CPU, RAM, concurrency and storage defaults. Keep old cohorts and origin labels readable. Record a safe introduction value for newly protected fields and test skipped releases. Exclude secrets, free text, URLs and provider documents.
- For each template, render both aliases and blank and explicit inputs. Compare fresh, upgraded, unknown, adopted and restored installations, including interrupted writes and a real queue admission decision.
- For mandatory security restrictions, reject unsupported values, test the repair path, and document the operator action before release.
