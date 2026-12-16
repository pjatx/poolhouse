# Run Poolhouse on your machine

Run one gateway on the computer where your MCP clients run. An editor, a terminal session and a scheduled job on that computer can use the same server. The website has no part in the connection.

The commands below run from a stable checkout of this repo with [uv](https://docs.astral.sh/uv/getting-started/installation/) installed. On macOS you can leave Poolhouse running after you close the terminal. For a one-off session, use the foreground command.

## Guided setup

Run `./poolhouse init`. Pick server numbers separated by spaces. For each one, accept the detected clients or enter your own list, such as `editor terminal`. Clients on a shared server use the same upstream account. Review the launch commands and HTTP snippets. Press Enter at the final prompt to cancel, or type `y` to add the selections to `~/.config/poolhouse/servers.json`.

By default the wizard checks only the top-level MCP entries in `~/.claude.json`, `~/.codex/config.toml` and `~/.hermes/config.yaml`. It respects `CODEX_HOME` and `HERMES_HOME`. It doesn't scan projects. To read **only** specific files, pass one or more sources.

```sh
./poolhouse init --source editor=/path/to/.mcp.json --source terminal=/path/to/config.toml
```

- Files can use JSON, TOML or YAML with a top-level `mcpServers` or `mcp_servers` map. The wizard groups identical launches under the same server name. Choose one when commands differ, or use separate named recipes for different accounts.
- Discovery supports simple executable names or absolute paths, single-package npx and uvx launches, and common GitHub and Sentry commands. It skips saved names, hosted connections, disabled servers, literal environment values and unsupported options. Use [a reviewed recipe](COOKBOOK.md) for custom arguments and wrappers.
- The wizard never launches commands or changes your clients. If you have no local servers yet, choose the **custom** bundled example to try the check-in tool.

Next, supply [client passes](README.md#client-passes) and any required upstream environment variables. [Start the gateway](#in-the-foreground) or use `./poolhouse restart` for an installed service. Check `./poolhouse status` before replacing local entries. To print all saved routes for a client, run one of these commands with a name you selected.

```sh
./poolhouse config editor
./poolhouse config terminal --format toml
```

The defaults are TOML for `codex`, YAML for `hermes` and JSON for other names. These are [client-specific templates](README.md#connect-a-client). Check that your client supports the header and environment variable syntax. Merge just the relevant entries, keep a backup of your original launch settings and reconnect. Try a read from each client.

## Start with one server

```sh
./poolhouse add examples/custom.json --client editor --client terminal
./poolhouse list
```

This imports the included check-in server into `~/.config/poolhouse/servers.json`. Each entry contains a local command, arguments, optional environment variable names and allowed clients. The command runs as you. Review files before importing them. Use environment names for secrets and keep their values out of the registry.

Give each client its own [pass](README.md#client-passes). In this example the gateway needs both `POOLHOUSE_EDITOR` and `POOLHOUSE_TERMINAL`. Give the editor only its own pass and the terminal client only its own pass.

Choose one way to start.

### In the foreground

Supply the passes in the gateway's environment and start the process.

```sh
./poolhouse serve
```

Leave this terminal open. Ctrl-C stops the gateway. To load a different registry, use `./poolhouse serve path/to/servers.json`. The original `uv run --locked poolhouse.py examples/linear.json` form still works.

### At login on macOS

Stop any foreground gateway first. The login service needs the same environment on every launch. A login service doesn't inherit the exports from your current terminal. Pick one of these options.

- **Secret manager.** Provide an executable wrapper that supplies the environment using your manager and ends by running the supplied command with `exec "$@"`. Run `./poolhouse install --wrapper /absolute/path/to/your-wrapper`.
- **Private environment file.** Use your existing secret manager to provision a file outside the checkout with one `NAME=value` entry per required variable. Keep the file readable only by you. Then run the following commands.

```sh
chmod 600 ~/.config/poolhouse/service.env
./poolhouse install --env-file ~/.config/poolhouse/service.env
./poolhouse status
```

Installation creates `~/Library/LaunchAgents/wtf.poolhouse.gateway.plist` and starts the service in your macOS GUI login. The plist records the checkout path, startup command and executable search path. It contains no generated passes. Keep the checkout in place. To move it or change how the environment loads, uninstall from the old location first, then reinstall.

Apple’s [launchd](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) supervises the gateway. Poolhouse supervises each MCP server separately. The service starts **after you log in** following a reboot. A Mac waiting at the login screen has no active user LaunchAgent. For a headless machine, account for that before relying on scheduled jobs. Automatic login is outside Poolhouse’s control.

### Connect and check

`./poolhouse list` prints each saved entry, its allowed clients and its URL. `./poolhouse status` shows live readiness, retries and pending configuration changes. It returns a nonzero exit code if the gateway is unavailable, a server is unhealthy or the saved registry differs from the live version. For a one-off file, use `./poolhouse status path/to/servers.json`.

In each client, use Streamable HTTP at `http://127.0.0.1:18790/servers/custom/mcp` with the matching pass in the Authorization bearer header. Ask both clients to call `check_in` with different guest names. Each reply should have its own name and the same process ID. See [client examples](README.md#connect-a-client).

## Add or remove a server

1. Choose a [recipe](COOKBOOK.md) or provide your own registry file. Use `--client` once per client to replace a recipe's client list. Without that option Poolhouse keeps the original list. Supply any new passes and upstream variables to the gateway's startup environment.
2. Import the file. Duplicate names are rejected and invalid imports leave the existing registry intact. The registry is a saved copy. Changing the original example later has no effect.
3. Restart when clients are idle, then check health. For a foreground process, use Ctrl-C and run `./poolhouse serve` again in place of `restart`.

```sh
./poolhouse add examples/context7.json --client editor --client terminal
./poolhouse list
./poolhouse restart
./poolhouse status
```

Once the server is up, configure its URL in each client. Remove any direct launch command for the same server to avoid starting extra copies.

To remove a server, disconnect its URL in the clients. Then remove its registry entry and restart the gateway.

```sh
./poolhouse remove context7
./poolhouse restart
./poolhouse status
```

**Removal takes effect at restart.** Until then, the old route can still be used. If access must end immediately, stop the gateway first. Removing a server preserves its executable and upstream account. Revoke any unneeded access with the upstream provider. Poolhouse never rewrites your client configuration.

To add tools to an existing server, change that server's own configuration or implementation. Restart the gateway and refresh the tool list in your clients. A pass covers the whole server. Use separate entries for different access levels.

## What happens on failure?

| Event | What happens |
| --- | --- |
| A child exits, fails to start or stops answering an idle health check | Its route returns 503 while unavailable. Poolhouse retries that child after 2, 4, 8 seconds and so on, up to 60 seconds. Other children keep running. |
| A required setting is absent or a client pass is invalid | The affected route stays disabled. Check the client passes and required variables, then restart. |
| A tool call is in progress during a restart | It may fail. Poolhouse doesn't replay it. Check whether a write landed before retrying. |
| The gateway exits while installed | macOS relaunches it with a 30-second throttle. On each start it reloads the saved registry and startup environment and starts a fresh copy of each configured server. |
| You stop the login service | `./poolhouse stop` unloads it for this login. `./poolhouse start` starts it again. It starts automatically at the next login. |
| You want to disable automatic startup | `./poolhouse uninstall` removes the login agent. The registry, credentials and client settings remain yours. |

The loopback-only `GET /healthz` endpoint reports server names, states, restart counts and a registry fingerprint. Other processes on the same machine can read it. Use this on a computer you trust. Poolhouse forwards tool requests only to a server allowed for the presented pass.
