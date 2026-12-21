# Run Poolhouse on your machine

Run one gateway on the computer where your MCP clients run. An editor, a terminal session and a scheduled job on that computer can use the same server. The website has no part in the connection.

The commands below run from a stable checkout of this repo with [uv](https://docs.astral.sh/uv/getting-started/installation/) installed. On macOS and Linux with systemd you can leave Poolhouse running after you close the terminal. For a one-off session, use the foreground command.

## Guided setup

Run `./poolhouse init`. Pick server numbers separated by spaces. For each one, accept the detected clients or enter your own list, such as `editor terminal`. Clients on a shared server use the same upstream account. Review the launch commands and HTTP snippets. Press Enter at the final prompt to cancel, or type `y` to add the selections to `~/.config/poolhouse/servers.json`.

By default the wizard checks only the top-level MCP entries in `~/.claude.json`, `~/.codex/config.toml` and `~/.hermes/config.yaml`. It respects `CODEX_HOME` and `HERMES_HOME`. It doesn't scan projects. To read **only** specific files, pass one or more sources.

```sh
./poolhouse init --source editor=/path/to/.mcp.json --source terminal=/path/to/config.toml
```

- Files can use JSON, TOML or YAML with a top-level `mcpServers` or `mcp_servers` map. The wizard groups identical launches under the same server name. Choose one when commands differ, or use separate named recipes for different accounts.
- Discovery supports simple executable names or absolute paths, single-package npx and uvx launches, and common GitHub and Sentry commands. It skips saved names, hosted connections, disabled servers, literal environment values and unsupported options. Use [a reviewed recipe](COOKBOOK.md) for custom arguments and wrappers.
- The wizard never launches commands or changes your clients. If you have no local servers yet, choose the **custom** bundled example to try the check-in tool.

For a new gateway, [generate client settings](#generate-client-settings). If you already manage secrets, supply [client passes](README.md#client-passes) and any required upstream environment variables. [Start the gateway](#in-the-foreground) or use `./poolhouse restart` for an installed service. Check `./poolhouse status` before replacing local entries. To print all saved routes for a client, run one of these commands with a name you selected.

```sh
./poolhouse config editor
./poolhouse config terminal --format toml
```

The defaults are TOML for `codex`, YAML for `hermes` and JSON for other names. These are [client-specific templates](README.md#connect-a-client). Check that your client supports the header and environment variable syntax. Merge just the relevant entries, keep a backup of your original launch settings and reconnect. Try a read from each client.

## Generate client settings

After `./poolhouse init` or `./poolhouse add`, run these commands in the checkout.

```sh
./poolhouse setup
./poolhouse serve --setup
```

Setup writes a private folder next to the saved registry, normally `~/.config/poolhouse/setup`. A named instance has its own folder. Put the same `--instance` and `--port` options before both commands when using them. Supply any upstream variables listed by setup separately. Keep the checkout and the generated files private. No client files or existing `service.env` are edited.

- **Gateway** uses `gateway.env` with one random pass per profile. `serve --setup` loads these passes only with the saved registry and refuses conflicting environment values. For a background service, stop the foreground process and run `./poolhouse install --env-file ~/.config/poolhouse/setup/gateway.env` instead. The service must also receive any upstream credentials. Existing service environment variables take precedence.
- **Client** gets its settings file and only its own `client-NAME.env`. For example, `codex.toml` refers to the variable defined in `client-codex.env`. Load the latter through the client launcher. Use the settings file directly when supported, or back up the old configuration and merge the relevant entries. Replace any matching local launch to avoid running two copies. Never load `gateway.env` into a client.
- **Formats** default to TOML for Codex, YAML for Hermes and JSON otherwise. For a different format run `./poolhouse setup --format terminal=toml` on the first run. Repeat the flag for other profiles.

For a clean [Claude Code session](https://code.claude.com/docs/en/cli-reference) with a profile named `claude`, you can try the generated settings without pasting JSON. Run this in another terminal with no old pass exported.

```sh
dir="$HOME/.config/poolhouse/setup"
uv run --no-project --env-file "$dir/client-claude.env" claude --strict-mcp-config --mcp-config "$dir/claude.json"
```

The strict flag limits that session to the selected MCP config. Close the session to return to your usual configuration. See [uv environment files](https://docs.astral.sh/uv/concepts/projects/run/#environment-files).

**Repeat setup.** Running the same setup command again checks the files and reuses the passes. If profiles, aliases, formats or ports change, use `./poolhouse config NAME` for updated settings where the passes are still valid. To regenerate everything, stop the gateway, move the existing `setup` folder to a private backup, run setup again, then update all clients and restart. This rotates every pass. To roll back, stop the gateway and restore the original registry, setup folder and client settings together.

## Start with one server

```sh
./poolhouse add examples/custom.json --client editor --client terminal
./poolhouse list
```

This imports the included check-in server into `~/.config/poolhouse/servers.json`. Each entry contains a local command, arguments, optional environment variable names and allowed clients. The command runs as you. Review files before importing them. Use environment names for secrets and keep their values out of the registry.

Give each client its own [pass](README.md#client-passes). In this example the gateway needs both `POOLHOUSE_EDITOR` and `POOLHOUSE_TERMINAL`. Give the editor only its own pass and the terminal client only its own pass.

Choose one way to start.

### In the foreground

If you generated passes with `./poolhouse setup`, use `./poolhouse serve --setup` every time you start the gateway. Otherwise supply the passes in the gateway's environment and start the process.

```sh
./poolhouse serve
```

Leave this terminal open. Ctrl-C stops the gateway. To load a different registry, use `./poolhouse serve path/to/servers.json`. The original `uv run --locked poolhouse.py examples/linear.json` form still works.

### Install a background service

Stop any foreground gateway first. Run the installer as the account that runs your agents. Poolhouse uses launchd on macOS and systemd on Linux. On machines without a user service manager, use [foreground mode](#in-the-foreground).

A background service needs its environment on every launch. Shell exports alone won't survive a reboot. Pick one of these options.

- **Secret manager.** Provide an executable wrapper that supplies the environment using your manager and ends by running the supplied command with `exec "$@"`. Run `./poolhouse install --wrapper /absolute/path/to/your-wrapper`.
- **Private environment file.** Run this from the checkout to create the file or set an existing file to mode `600`. It prints the path and preserves all entries. If it fails, stop and check that you own the directories and that other users cannot write to them. Use real directories and a regular file with no other links.

```sh
./poolhouse prepare-env
```

Use your secret manager to fill in `~/.config/poolhouse/service.env` with one `NAME=value` per line. For the example above, add `POOLHOUSE_EDITOR` and `POOLHOUSE_TERMINAL`. Preserve any other entries and keep the file owned by you with mode `600`. Values set by the service manager take precedence. Keep each pass in one place.

Once the file is ready, install the service and check it.

```sh
./poolhouse install --env-file ~/.config/poolhouse/service.env
./poolhouse status
```

The installer records your startup command, executable search path and checkout location. Keep the checkout in place. To move it or change the startup environment source, uninstall from the old location first, then reinstall. To apply edits to the existing environment file, run `./poolhouse restart`.

### At login on macOS

Installation creates `~/Library/LaunchAgents/wtf.poolhouse.gateway.plist` and starts the service in your macOS GUI login.

Apple’s [launchd](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) supervises the gateway. Poolhouse supervises each MCP server separately. The service starts **after you log in** following a reboot. A Mac waiting at the login screen has no active user LaunchAgent. For a headless machine, account for that before relying on scheduled jobs. Automatic login is outside Poolhouse’s control.

### On Linux with systemd

The installer creates `poolhouse.service` in `~/.config/systemd/user/` (or `$XDG_CONFIG_HOME/systemd/user/`) and enables and starts it with `systemctl --user`. Use the same Poolhouse commands as on macOS. To check the service manager and recent startup logs, run the following as your usual user.

```sh
systemctl --user status poolhouse.service
journalctl --user -u poolhouse.service -n 50
loginctl show-user "$USER" -p Linger
```

**For unattended machines**, check the last line. With `Linger=yes`, the user manager starts at boot and stays up after logout. Otherwise, expect Poolhouse to start when you sign in and potentially stop after the last session closes. On a dedicated host, you can opt into boot-time startup with `loginctl enable-linger "$USER"`. Your system may require administrator approval. Ensure the checkout and startup environment are available before login.

[User lingering](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html) affects all services for that user. Poolhouse leaves this setting alone on both install and uninstall. To undo a change you made solely for Poolhouse, use `loginctl disable-linger "$USER"` after checking other user services.

### Connect and check

`./poolhouse list` prints each saved entry, its allowed clients and its URL. `./poolhouse status` shows live readiness, retries and pending configuration changes. It exits with `0` when every saved server is up and the saved registry matches the live one. It exits with `1` when no Poolhouse gateway answers, another service answers or the response is unrecognized. It exits with `2` when the gateway answers but a server isn't up, the saved and live server names differ, or the saved registry differs from the live version. For a one-off file, use `./poolhouse status path/to/servers.json`.

In each client, use Streamable HTTP at `http://127.0.0.1:18790/servers/custom/mcp` with the matching pass in the Authorization bearer header. Ask both clients to call `check_in` with different guest names. Each reply should have its own name and the same process ID. See [client examples](README.md#connect-a-client).

## Run a second instance

To run another gateway beside the default one, for example to try a new server without touching the gateway your clients use, give it a name and a port. Put both options before the command.

```sh
alias poolhouse-b='./poolhouse --instance b --port 18791'
poolhouse-b add examples/custom.json --client editor
poolhouse-b serve
```

A name starts with a lowercase letter and has up to 32 characters in total, all lowercase letters, digits or hyphens, so `b2` works and `2nd` does not. The port must be from 1024 to 65535 and free. Poolhouse always listens on `127.0.0.1`. Instance `b` has its own registry at `~/.config/poolhouse/instances/b/servers.json`, its own login service `wtf.poolhouse.gateway.b` on macOS or `poolhouse-b.service` on Linux, and its own URLs such as `http://127.0.0.1:18791/servers/custom/mcp`. Give it its own client passes too. For a private environment file, run `poolhouse-b prepare-env` and use the printed path with `poolhouse-b install --env-file`.

Every command for that instance needs the same two options, so use an alias. `serve`, `status`, `config` and `list` use the port you give, or 18790 without `--port`: `status` then probes 18790 and reports a different Poolhouse instance only if one answers there. An installed service keeps the port it was installed with: `start`, `restart`, `stop` and `uninstall` read that port from the installed service, so they reach it even without `--port` and refuse a different one. `start` and `restart` also refuse to start while another program holds that port. The default instance, its registry, service and port stay as they are.

To remove a second instance, first stop its gateway. If you ran `poolhouse-b serve` in the foreground, press Ctrl-C in that terminal. If you installed it as a service with `poolhouse-b install`, run `poolhouse-b uninstall`. Then delete `~/.config/poolhouse/instances/b/`. Deleting the registry alone does not stop a running gateway.

## Add or remove a server

1. Choose a [recipe](COOKBOOK.md) or provide your own registry file. Use `--client` once per client to replace a recipe's client list. Without that option Poolhouse keeps the original list. Supply any new passes and upstream variables to the gateway's startup environment.
2. Import the file. Duplicate names are rejected and invalid imports leave the existing registry intact. The registry is a saved copy. Changing the original example later has no effect.
3. Restart when clients are idle, then check health. The `restart` commands below are for an installed service. In the foreground, press Ctrl-C and repeat your original command. Use `./poolhouse serve --setup` for generated passes or `./poolhouse serve` for passes supplied by your shell. Keep the same instance and port options.

```sh
./poolhouse add examples/context7.json --client editor --client terminal
./poolhouse list
./poolhouse restart
./poolhouse status
```

Once the server is up, use `./poolhouse config editor` and `./poolhouse config terminal --format toml` to get the updated URLs. The files generated by `setup` are snapshots. If the set of client profiles changes, [update the passes](#generate-client-settings) before restarting. Remove any direct launch command for the same server to avoid starting extra copies.

To remove a server, disconnect its URL in the clients. Then remove its registry entry and restart the gateway.

```sh
./poolhouse remove context7
./poolhouse restart
./poolhouse status
```

**Removal takes effect at restart.** Until then, the old route can still be used. If access must end immediately, stop the gateway first. Removing a server preserves its executable and upstream account. Revoke any unneeded access with the upstream provider. Poolhouse never rewrites your client configuration.

To add tools to an existing server, change that server's own configuration or implementation. Restart the gateway and refresh the tool list in your clients. A pass covers the whole server. Use separate entries for different access levels.

## Profiles and aliases

A profile is a client with its own pass, such as `editor` or `hermes-work`. Profile names use lowercase letters, digits, `_` and `-`. A list of clients gives each profile the server under its registry name. To keep the name a profile already uses for a server, map the profile to that alias instead.

```json
{
  "docs": {
    "command": "npx",
    "args": ["-y", "@example/docs"],
    "clients": {"editor": "docs", "hermes-work": "reference", "hermes-home": "docs"}
  }
}
```

All three profiles reach the same server process at `/servers/docs/mcp`, each with its own pass. The pass name is `POOLHOUSE_` and the profile name in upper case, with `-` changed to `_`. This example needs `POOLHOUSE_EDITOR`, `POOLHOUSE_HERMES_WORK` and `POOLHOUSE_HERMES_HOME`. Print each profile's settings separately.

```sh
./poolhouse config editor
./poolhouse config hermes-work
./poolhouse config hermes-home
```

The `hermes-work` settings name the server `reference`. A hyphenated profile takes the default format of the name before the hyphen, so `hermes-work` gets YAML and `codex-ci` gets TOML. `./poolhouse list` shows `hermes-work as reference`. The `--client` option of `add` replaces a map with a plain list.

Poolhouse rejects a registry in which one profile uses the same alias for two servers, or two profile names share a pass name, such as `hermes-work` and `hermes_work`.

## Audit log (optional)

Poolhouse keeps no record of calls unless you ask it to. To append one line per call outcome to a local file, add `--audit-log` to the foreground command or the installer.

```sh
./poolhouse serve --audit-log ~/.local/state/poolhouse/calls.log
./poolhouse install --env-file ~/.config/poolhouse/service.env --audit-log ~/.local/state/poolhouse/calls.log
```

The path is made absolute when you run the command. The installer saves it in the service's start command, so reinstall to change or remove it. Without the option, no file is created.

Each line is a JSON object with exactly these fields.

```json
{"time": "2026-12-17T22:00:00Z", "client": "builder", "route": "custom", "tool": "check_in", "elapsed_ms": 12, "outcome": "success"}
```

- `time` is UTC to the second. `route` is the server name from the URL. `elapsed_ms` runs from request arrival to the end of the response.
- `client` is the client whose pass was accepted. For a denial it names the client that owns the presented pass, if any, and is otherwise `null`.
- `tool` is the called tool's name only if that server listed the name itself and the name contains no client pass. Other names are recorded as `"unknown"`. It is `null` when no tool was called.
- `outcome` is `success`, `denied` (a missing pass or one not allowed on that server, HTTP 401), `timeout` (Poolhouse reached the configured `call_timeout` for this route, 60 seconds by default) or `failure` (the tool reported an error including a server-reported 408, the call failed, or the server was unavailable with HTTP 503).

Only tool calls, denials and calls to unavailable servers are recorded. Session setup, tool listings, `/healthz`, `/readyz` and requests rejected with 403, 404 or 405 are not. **Arguments, results, headers, passes, request and response bodies, server output and error text are never written.**

The file and up to two rotated copies (`calls.log.1`, `calls.log.2`) each hold at most 1 MiB, so the log never takes more than 3 MiB. When the active file would exceed that size, the oldest copy is dropped and a fresh file is started. A single record larger than the limit is skipped. The files are readable only by you (`0600`). On the first write to a directory and after each rotation, Poolhouse narrows any older copy whose permissions were wider, through the file itself rather than its name, so a copy swapped for a link is never followed. It removes a copy that is too large, is not a regular file or cannot be narrowed due to permissions. A temporary inspection error leaves the backup in place and retries cleanup on a later call. The active file is never repaired: if someone else owns it or others can read it, writes fail until you narrow it to `0600` or remove it. A missing directory is created as `0700`. The log's directory must be owned by you and must not be writable by everyone (group write is allowed). The log path must be a regular file. Poolhouse refuses symlinks, pipes and devices there.

**A failed write never changes a call's status or result.** Poolhouse writes each line synchronously, so a slow disk can delay that response and other requests. If a line can't be written, for example because the directory is read-only, the disk is full or the path is a symlink, the call proceeds as usual. The gateway prints one warning to its error output, `Poolhouse: audit log write failed; calls continue unrecorded.`, and keeps trying on later calls without repeating the warning. If a failed write leaves an incomplete last line, it is trimmed before the next record. If the file can't be read reliably for that, the write fails, is warned about once and is retried on the next call.

## Give a slow server more time

Each registry entry can set two deadlines in whole seconds, from 1 to 3600.

- `startup_timeout` covers launching the command and the MCP handshake. The default is 30.
- `call_timeout` bounds each request Poolhouse sends to the server. The default is 60. The first tool call after a server starts can also need a tool-list request, so it can take up to twice as long.

```json
{
  "reports": {
    "command": "reports-mcp",
    "clients": ["editor"],
    "startup_timeout": 90,
    "call_timeout": 300
  }
}
```

Poolhouse rejects other values when you add a file and when the gateway starts. A rejected import leaves the registry unchanged. Restart the gateway to apply a change.

## Switch back to direct launches

Before changing a client, save its original MCP entry privately. To switch back, restore that entry and restart the client. Verify a read you already know works. Leave the gateway running while other clients still depend on it.

Once the last client has switched back, stop the foreground gateway with Ctrl-C or run `./poolhouse uninstall` for a user service. For a named instance, use the same instance options as at install. Uninstall keeps the registry and environment file.

## What happens on failure?

| Event | What happens |
| --- | --- |
| A child exits, fails to start or stops answering an idle health check | Its route returns 503 while unavailable. Poolhouse retries that child after 2, 4, 8 seconds and so on, up to 60 seconds. Other children keep running. |
| A child doesn't finish starting within its `startup_timeout` | The start counts as failed. Poolhouse stops that copy and retries it on the same schedule. |
| A call runs past its `call_timeout` | That caller gets an error: a tool call returns an error result and other requests return a JSON-RPC error. Poolhouse doesn't resend the request. It pings the child, and if the child answers, the child keeps running along with its other calls. A late result is discarded. |
| A child stops answering while calls keep arriving | When a call times out and the ping gets no answer within 10 seconds, Poolhouse restarts that child even under traffic. Its route returns 503 until it is back. Other children keep running. |
| A required setting is absent or a client pass is invalid | The affected route stays disabled. Check the client passes and required variables, then restart. |
| A tool call is in progress during a restart | It may fail. Poolhouse doesn't replay it. Check whether a write landed before retrying. |
| The gateway exits while installed | Linux systemd waits 30 seconds before relaunching it. macOS launchd throttles repeated starts to 30-second intervals. On each start it reloads the saved registry and startup environment and starts a fresh copy of each configured server. |
| You stop the service | `./poolhouse stop` stops it until you run `./poolhouse start` or the next user manager startup. With Linux lingering, logging out and back in can leave it stopped. |
| The audit log can't be written | Calls continue normally and go unrecorded. The gateway prints one warning. Check the path, its permissions and free disk space, then restart to see a fresh warning if the problem persists. |
| You want to disable automatic startup | `./poolhouse uninstall` removes the user service. The registry, credentials and client settings remain yours. |

## Health and readiness

Two loopback-only endpoints report on the gateway. Both report server names, states, restart counts and a registry fingerprint. A named gateway also reports its `instance`. Neither includes passes, environment values, commands or tool-call content. Other processes on the same machine can read them. Use this on a computer you trust. Poolhouse forwards tool requests only to a server allowed for the presented pass.

- `GET /healthz` checks that the gateway is alive. It returns 200 whenever the gateway answers, whatever the state of its servers.

  ```json
  {"service": "poolhouse", "registry": "<sha256>", "servers": {"docs": {"state": "up", "restarts": 0}}}
  ```

- `GET /readyz` checks that every server is ready. It returns 200 when every configured server is `up` and 503 otherwise. A gateway with no configured servers is ready. `unavailable` lists, in name order, every server whose state isn't `up`.

  ```json
  {"service": "poolhouse", "registry": "<sha256>", "ready": false, "unavailable": ["docs"], "servers": {"docs": {"state": "retrying", "restarts": 1}}}
  ```

Both responses use `Cache-Control: no-store`. A request with an `Origin` header or a host other than the gateway’s configured loopback address and port (default `127.0.0.1:18790`) gets 403, and a query string or a method other than GET gets 404.

| State | Server `state` | `/healthz` | `/readyz` | `status` exit |
| --- | --- | --- | --- | --- |
| Startup (child launching) | `starting` | 200 | 503, name in `unavailable` | 2 |
| All up | `up` | 200 | 200, `ready: true` | 0 |
| Degraded (one child down, others up) | that child `retrying` or `down`, others `up` | 200 | 503, only that child in `unavailable` | 2 |
| Missing setting or invalid pass | `check environment` | 200 | 503 | 2 |
| Retrying after a failure | `retrying` (briefly `down`) | 200 | 503 | 2 |
| Recovered | `up`, `restarts` above 0 | 200 | 200 | 0 |
| Pending registry change | live states | 200 | live readiness; `registry` differs from the saved file | 2 |
| Dead gateway | none | no connection | no connection | 1 |

A server can show `starting` with a restart count above 0 while it relaunches. Any state other than `up` counts as unavailable. The gateway knows only the registry it started with, so only `./poolhouse status` detects a pending registry change. It compares the live fingerprint with the saved file and prints `Live settings differ from this file`.
