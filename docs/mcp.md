[Konro](../README.md) / [Documentation](README.md)

# Connect a coding agent with MCP

- [MCP client configuration](#mcp-client-configuration)
- [Available tools](#available-tools)
- [Call a tool directly](#call-a-tool-directly)

[Create a bearer token](repositories.md#api-tokens) and add the configuration below to your MCP client. Give the agent a `viewer` token unless it must start runs: an `operator` token can run any code with the repository's regular secrets, so it can read them. Put deploy keys and other sensitive secrets in [Default branch only secrets](repositories.md#secrets-only-for-the-default-branch). Replace the sample token and use your server’s HTTPS URL if the client runs on another machine.

## MCP client configuration

```json
{
  "mcpServers": {
    "konro": {
      "type": "http",
      "url": "http://127.0.0.1:8755/mcp",
      "headers": {
        "Authorization": "Bearer actci_..."
      }
    }
  }
}
```

## Available tools

Konro exposes a Streamable HTTP MCP server at `/mcp` using the same bearer tokens. The `tools/list` response automatically filters tools to match the token's role (`viewer` vs `operator`), and the same role rules apply as for the REST API:

- `list_repos` *(viewer, operator)*
- `register_repo` *(operator: name + URL only, inherits the Git account connection)*
- `get_resource_limits` *(viewer, operator)*
- `set_resource_limits` *(operator)*
- `list_recent_runs` *(viewer, operator)*
- `get_run_status` *(viewer, operator)*
- `get_run_log` *(viewer: non-private runs only; operator: all runs)*
- `wait_for_run` *(viewer, operator: waits until a run finishes, see [Wait for a run to finish](api.md#wait-for-a-run-to-finish))*
- `get_run_failures` *(viewer: non-private runs only; operator: all runs)*: a failed run's failing tests in one small answer; see [Failed tests summary](api.md#failed-tests-summary)
- `list_run_artifacts` *(viewer: non-private runs only; operator: all runs)*: names, sizes and a `download_url` for each kept file. MCP doesn't send the files; download them over HTTP with the same token.
- `trigger_run` *(operator)*
- `cancel_run` *(operator)*
- `rerun_failed_jobs` *(operator)*
- `get_queue_status` *(viewer, operator)*
- `set_drain_mode` *(operator)*
- `list_schedules` *(operator)*

## Call a tool directly

Set `KONRO_URL` and `KONRO_TOKEN` as shown in the [REST API guide](api.md).

```bash
curl -sS -X POST "$KONRO_URL/mcp" \
  -H "Authorization: Bearer $KONRO_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "trigger_run",
      "arguments": {
        "repo": "my-service",
        "ref": "main"
      }
    }
  }'
```
