# Poolhouse

[![Pool rule No. 1. No running duplicate MCP servers. Five coding sessions share three servers through Poolhouse.](site/social.png)](https://poolhouse.wtf/)

[MIT License](LICENSE) · [Try the interactive pool](https://poolhouse.wtf/) · [Quick start](#quick-start) · [Run in the background](OPERATIONS.md#install-a-background-service) · [Server cookbook](COOKBOOK.md) · [Connect a client](#connect-a-client)

Open a second coding session and you might start a second copy of every local MCP server. Open five sessions with the same three servers and you can end up running 15 processes.

Poolhouse starts each local server once. Your agents connect to it over Streamable HTTP on the same machine. In that example, you run **three MCP servers and one gateway**. The difference in RAM depends on the servers.

It works across sessions of the same client, different clients and scheduled jobs. Configure the MCP client inside your editor, terminal or worktree manager. The app you use to organize sessions needs no plugin.

## Quick start

Install [Git](https://git-scm.com/downloads) and [uv](https://docs.astral.sh/uv/getting-started/installation/). Run these commands on the machine where your agents run.

```sh
git clone https://github.com/pjatx/poolhouse.git
cd poolhouse
uv run --locked demo.py
```

The first run downloads Python 3.13 and the locked dependencies if needed. The demo opens no network port and uses no external accounts. It starts [a tiny MCP server](examples/float.py) and sends two guests through the same gateway using an in-memory HTTP transport.

Look for the **same process ID** on both lines and a different name in each reply.

```text
builder  →  MCP server PID 12345
reviewer  →  MCP server PID 12345
Two clients. One MCP server. Separate replies.
```

## Share your own servers

Run `./poolhouse init` to choose from detected local MCP servers or a bundled example. Select which clients can use each server. Review the commands and HTTP settings before saving. The wizard only writes to the Poolhouse registry.

For a new setup, generate private passes and client settings, then start the gateway.

```sh
./poolhouse setup
./poolhouse serve --setup
```

Poolhouse prints the settings folder and filenames. Each client gets a config and a private environment file. [Connect with the generated files](OPERATIONS.md#generate-client-settings) or [use your own passes](#client-passes). Run `./poolhouse config editor` to print the settings again, using your own client name. [See supported formats and setup steps](OPERATIONS.md#guided-setup).

## Keep it running

Poolhouse runs on the machine where your agents run. Use the foreground command for a quick trial, or install the macOS or Linux user service for daily use. If one server crashes, Poolhouse retries that server while the others keep running.

| I want to… | Command |
| --- | --- |
| Add a server from a recipe | `./poolhouse add examples/context7.json --client editor --client terminal` |
| See configured servers and client URLs | `./poolhouse list` |
| Run with my current environment | `./poolhouse serve` |
| Prepare an optional private settings file for the service | `./poolhouse prepare-env` |
| Run in the background on macOS or Linux | [Install with launchd or systemd](OPERATIONS.md#install-a-background-service) |
| Check [health and readiness](OPERATIONS.md#health-and-readiness) | `./poolhouse status` |
| Keep different server names in each client | [Profiles and aliases](OPERATIONS.md#profiles-and-aliases) |
| Adjust startup and call deadlines | [Server timeouts](OPERATIONS.md#give-a-slow-server-more-time) |
| Log outcomes without request or response bodies | [Optional audit log](OPERATIONS.md#audit-log-optional) |
| Remove a server | `./poolhouse remove context7` |
| Apply registry changes to the user service | `./poolhouse restart` |
| Run a second gateway on another port | [Run a second instance](OPERATIONS.md#run-a-second-instance) |

Set up [client passes](#client-passes) before starting. Registry edits take effect on restart. [Read the operations guide](OPERATIONS.md) for service controls, recovery and removal.

## Pool rule No. 2 · Check passes at the gate

A pass is a client-specific bearer token. Each server lists the clients allowed to use it. A pass covers every tool on that server, with the permissions of its upstream account. Two sessions with the same pass have the same access.

Use Poolhouse on a single machine you control, with trusted local processes. Keep it bound to loopback. Give different accounts separate entries. Keep stateful browser sessions and tools that rely on a private working directory separate. If you already use a hosted MCP service, there’s no local process to pool.

## Pick a server

| Share one local process | What to try |
| --- | --- |
| [GitHub](COOKBOOK.md#github) | Review a pull request with the official server in read-only mode. |
| [Context7](COOKBOOK.md#context7) | Look up public library docs without an API key. |
| [Sentry](COOKBOOK.md#sentry) | Investigate one project’s errors using the Sentry CLI. |
| [Streamlinear](COOKBOOK.md#linear) | Share a local Linear integration. Keep hosted Linear connections direct. |
| [Your own server](COOKBOOK.md#custom) | Start with the included check-in tool and swap in your command. |

## Client passes

The [setup command](OPERATIONS.md#generate-client-settings) can make the passes for you. If you manage them yourself, give every client a different random pass. Use your secret manager to generate a 32-byte value in lowercase hex for each one. Keep these values outside the repo. The gateway needs each pass listed by the registry. Each client needs just its own.

| Environment variable | Used by |
| --- | --- |
| `POOLHOUSE_CLAUDE` | Gateway and Claude Code |
| `POOLHOUSE_CODEX` | Gateway and Codex |
| `POOLHOUSE_HERMES` | Gateway and Hermes |

To use fewer clients, copy the registry to `servers.local.json` and remove the unused names from `clients`. Start the gateway with the edited file.

## Connect a client

For [GitHub](COOKBOOK.md#github), install the official `github-mcp-server` executable, set the client passes and supply `GITHUB_PERSONAL_ACCESS_TOKEN` to the gateway. Start it from the repo root.

```sh
uv run --locked poolhouse.py examples/github.json
```

Replace the client’s old launch command with its HTTP entry below. Merge it into your existing settings and restart the client. For another server, replace `github` in the alias and URL with the registry key, or use the [interactive setup](https://poolhouse.wtf/#config).

### [Claude Code](https://code.claude.com/docs/en/mcp) · `.mcp.json`

```json
{
  "mcpServers": {
    "github": {
      "type": "http",
      "url": "http://127.0.0.1:18790/servers/github/mcp",
      "headers": { "Authorization": "Bearer ${POOLHOUSE_CLAUDE}" }
    }
  }
}
```

### [Codex](https://developers.openai.com/codex/mcp/) · `~/.codex/config.toml`

```toml
[mcp_servers.github]
url = "http://127.0.0.1:18790/servers/github/mcp"
bearer_token_env_var = "POOLHOUSE_CODEX"
```

### [Hermes](https://hermesagent.com/docs/user-guide/features/mcp) · `~/.hermes/config.yaml`

```yaml
mcp_servers:
  github:
    url: "http://127.0.0.1:18790/servers/github/mcp"
    headers:
      Authorization: "Bearer ${POOLHOUSE_HERMES}"
```

### Other clients

Use the same URL with Streamable HTTP and an Authorization bearer header. Add a lowercase name such as `reviewer` to the server's `clients` list. Supply `POOLHOUSE_REVIEWER` to the gateway and the matching client. Restart the gateway. Use clients that support stateless POST requests with JSON replies.

Ask two clients to find the title of the same pull request. They should agree. Stop the gateway with Ctrl-C. To switch back, [restore the previous MCP registration](OPERATIONS.md#switch-back-to-direct-launches).

## Bring another server

Copy [examples/custom.json](examples/custom.json) to `servers.local.json`. Each top-level key becomes a route at `/servers/<name>/mcp`. Set `command`, optional `args`, optional `env` (environment variable names) and `clients`. Run `uv run --locked poolhouse.py servers.local.json`. Only run registries you trust. The commands run as your user.

The [gateway](poolhouse.py) keeps one stdio session per entry using the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy). Each server has its own retry loop. All permitted clients share its upstream account and enabled tools. Sharing a process alone doesn’t reduce the tool descriptions in an agent’s context.

## What changes when clients share a server?

In a [local benchmark](https://github.com/pjatx/poolhouse/tree/d2b77bfbc3591209f3e442b9d2d31ea6dcdeb06c/examples/benchmark), five and ten clients used less peak memory with Poolhouse. A single client used more. Repeat calls took longer on average through the gateway. At five and ten clients the difference fell within the benchmark’s variability threshold.

Each comparison shows **direct → Poolhouse**. [Compare the setups](https://poolhouse.wtf/#measure) or [inspect the saved aggregates and checks](examples/benchmark/2026-12-20.json).

| Concurrent clients | Processes | Peak summed RSS | First reply | Later calls |
|---|---|---|---|---|
| 1 | 1 → 2 | 57.1 MiB → 120.2 MiB | 0.5 s → 1.1 s | 3.0 ms → 6.6 ms |
| 5 | 5 → 2 | 286.2 MiB → 121.5 MiB | 1.5 s → 2.5 s | 10.3 ms → 24.1 ms |
| 10 | 10 → 2 | 572.2 MiB → 122.0 MiB | 4.2 s → 2.2 s | 26.4 ms → 80.3 ms |

We ran one synthetic Python server on macOS with Apple silicon on December 20, 2026, using Poolhouse 0.1.0, Python 3.13.15 and MCP SDK 1.30.0. All 1,760 replies matched across 30 trials. The test used no external providers.

Each setup ran five times. We counted processes while all sessions were open, including the gateway when pooled. Memory is the mean of the five peak sums of resident memory, including the gateway and benchmark shim and excluding clients. Shared pages may count twice. Times average the five trial medians. The JSON records both times in seconds. Multiply the warm call means by 1,000 to get milliseconds. The first reply includes startup. Each client then made ten more calls on the same connection. Results depend on the server, hardware and workload.

To repeat the [tested workload](https://github.com/pjatx/poolhouse/tree/d2b77bfbc3591209f3e442b9d2d31ea6dcdeb06c/examples/benchmark), run this from the repository root. Choose a different port if 18791 is in use.

```sh
uv run --locked --python 3.13 python examples/benchmark/run.py --clients 1,5,10 --trials 5 --warm-calls 10 --timeout 60 --instance bench --port 18791
```

## Development

```sh
uv run --locked python -m unittest discover -s tests -v
python3 -m http.server 8080 --bind 127.0.0.1 -d site
```

The tests use an ephemeral loopback port and a local tool. The [marketing site](site/) is plain HTML, CSS, JavaScript and SVG. The [Workers config](wrangler.jsonc) publishes just that directory as static assets. The gateway runs on your machine.
