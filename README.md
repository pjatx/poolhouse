# Poolhouse

[![Pool rule No. 1. No running duplicate MCP servers. Five coding sessions share three servers through Poolhouse.](site/social.png)](https://poolhouse.plj.workers.dev/)

[Try the interactive pool](https://poolhouse.plj.workers.dev/) · [Quick start](#quick-start) · [Share Linear](#share-linear) · [Connect a client](#connect-a-client)

Open a second coding session and you might start a second copy of every local MCP server. Open five sessions with the same three servers and you can end up running 15 processes.

Poolhouse starts each local server once. Your agents connect to it over Streamable HTTP on the same machine. In that example, you run **three MCP servers and one gateway**. The difference in RAM depends on the servers.

It works across sessions of the same client, different clients and overnight jobs. Configure the MCP client inside your editor, terminal or worktree manager. The app you use to organize sessions needs no plugin.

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

## Pool rule No. 2 · Check passes at the gate

A pass is a client-specific bearer token. Each server lists the clients allowed to use it. A pass covers every tool on that server, with the permissions of its upstream account. Two sessions with the same pass have the same access.

Use Poolhouse on a single machine you control, with trusted local processes. Keep it bound to loopback. Give different accounts separate entries. Keep stateful browser sessions and tools that rely on a private working directory separate. If you already use a hosted MCP service, there’s no local process to pool.

## Share Linear

This example uses the third-party [Streamlinear](https://github.com/prime-radiant-inc/streamlinear) stdio server. If you use [Linear’s hosted MCP](https://linear.app/docs/mcp), keep your existing connection.

1. Install [Node.js](https://nodejs.org/) with `npx`. Review [examples/linear.json](examples/linear.json) before running it. The first start downloads the pinned package.
2. Create a [Linear API key](https://linear.app/docs/api-and-webhooks) with read-only access. Have your secret manager supply it to the gateway as `LINEAR_API_TOKEN`.
3. Generate a distinct random pass for each client. For each pass, run `openssl rand -hex 32` in a private terminal and save the result in your secret manager. Keep the values out of source control and chat.
4. Give the gateway process all the variables below. Give each client process only its matching pass. To use fewer clients, copy the example to `linear.local.json`, remove the extra names from `clients` and run the gateway with that file instead.

| Environment variable | Used by |
| --- | --- |
| `LINEAR_API_TOKEN` | Gateway and its Streamlinear child |
| `POOLHOUSE_CLAUDE` | Gateway and Claude Code |
| `POOLHOUSE_CODEX` | Gateway and Codex |
| `POOLHOUSE_HERMES` | Gateway and Hermes |

From the repo root, start the gateway and leave it running.

```sh
uv run --locked poolhouse.py examples/linear.json
```

## Connect a client

Replace the client’s previous local launch command for Linear with the HTTP entry. Merge the entry into your existing settings. Keeping both registrations can start an extra copy. Restart the client after setting its environment variable.

### [Claude Code](https://code.claude.com/docs/en/mcp) · `.mcp.json`

```json
{
  "mcpServers": {
    "linear": {
      "type": "http",
      "url": "http://127.0.0.1:18790/servers/linear/mcp",
      "headers": { "Authorization": "Bearer ${POOLHOUSE_CLAUDE}" }
    }
  }
}
```

### [Codex](https://developers.openai.com/codex/mcp/) · `~/.codex/config.toml`

```toml
[mcp_servers.linear]
url = "http://127.0.0.1:18790/servers/linear/mcp"
bearer_token_env_var = "POOLHOUSE_CODEX"
```

### [Hermes](https://hermesagent.com/docs/user-guide/features/mcp) · `~/.hermes/config.yaml`

```yaml
mcp_servers:
  linear:
    url: "http://127.0.0.1:18790/servers/linear/mcp"
    headers:
      Authorization: "Bearer ${POOLHOUSE_HERMES}"
```

### Other clients

Use the same URL with Streamable HTTP and an Authorization bearer header. Add a lowercase name such as `reviewer` to the server's `clients` list. Supply `POOLHOUSE_REVIEWER` to the gateway and the matching client. Restart the gateway. Use clients that support stateless POST requests with JSON replies.

Ask two clients to find the title and status of a ticket you can read. They should agree. Stop the gateway with Ctrl-C. To switch back, restore the previous MCP registration.

## Bring another server

Copy [examples/local.json](examples/local.json) to `servers.local.json`. Each top-level key becomes a route at `/servers/<name>/mcp`. Set `command`, optional `args`, optional `env` (environment variable names) and `clients`. Run `uv run --locked poolhouse.py servers.local.json`. Only run registries you trust. The commands run as your user.

The [gateway](poolhouse.py) keeps one stdio session per entry using the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy). This first version runs in the foreground. Restart it after a config change or a child failure. It has no service installer, automatic recovery, tool-level permissions or per-client account isolation. Sharing a process alone doesn’t reduce the tool descriptions in an agent’s context.

## Development

```sh
uv run --locked python -m unittest discover -s tests -v
python3 -m http.server 8080 --bind 127.0.0.1 -d site
```

The tests use an ephemeral loopback port and a local tool. The [marketing site](site/) is plain HTML, CSS, JavaScript and SVG. The [Workers config](wrangler.jsonc) publishes just that directory as static assets. The gateway runs on your machine.
