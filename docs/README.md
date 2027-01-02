[Konro](../README.md) / Documentation

# Konro documentation

New to Konro? [Start the server](../README.md#quickstart) and [run your first workflow](../README.md#run-your-first-workflow).

## Run workflows

| I want to… | Guide |
| --- | --- |
| Follow a run, read long logs, or retry a failure | [Follow and investigate runs](runs.md) |
| Connect a private repo or protect deployment secrets | [Repositories and secrets](repositories.md) |
| Understand why a workflow behaves differently on GitHub | [Runner compatibility](runners.md) |
| Run pushes and pull requests or post job results to GitHub | [GitHub integration](github.md) |
| Receive failure and recovery notifications | [Failure alerts](repositories.md#failure-alerts) |
| Schedule runs, prioritize work, or limit CPU and memory | [Queue and resources](queue.md) |
| Save dependencies or download files from a run | [Cache and artifacts](storage.md) |
| Preinstall tools and browsers | [Runner images](runner-images.md) |

## Connect scripts and agents

Start with [a bearer token](repositories.md#api-tokens). Choose a viewer for read access or an operator to start runs.

- [REST API](api.md) covers queuing a run, adding test files, waiting for results, and retrieving logs.
- [Model Context Protocol](mcp.md) covers client setup, tool permissions, and a sample call.

## Operate a server

- [Installation and remote access](vps.md) covers [installing from source](vps.md#install-from-source) with Docker Compose, Tailscale, HTTPS, updates, moving an existing installation to Konro, and rollback.
- [Configuration](configuration.md) covers environment variables and the Python CLI.
- [Security and networking](security.md) covers admin access, the job firewall, permitted container options, and Umbrel.
- [Backups and recovery](vps.md#back-up-konro) explains how to protect your data and restore an installation.

## Work on Konro

[Development and tests](development.md) · [CI pilot and recovery](ci-pilot.md) · [Web app](../frontend/DEVELOPMENT.md) · [Release guide](releasing.md) · [Back to the project](../README.md)
