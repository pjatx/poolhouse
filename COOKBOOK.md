# Who’s in the pool?

[GitHub](#github) · [Context7](#context7) · [Sentry](#sentry) · [Linear](#linear) · [Your own server](#custom)

Use these recipes when multiple trusted clients on **one machine** each launch the same local stdio server. Hosted MCP endpoints already run remotely. Leave those connections direct. Keep stateful tools such as browsers in their own lane.

Use the commands below for a foreground trial. To keep a recipe running across logins, [import it into your saved registry](OPERATIONS.md#add-or-remove-a-server).

## Before you start

1. Run the [local demo](README.md#quick-start) first. Pick a recipe and review its JSON. Each file runs a command on your machine.
2. Choose the clients. The recipes include Claude Code, Codex and Hermes. For fewer clients, copy the file to `servers.local.json`, remove the extra names from `clients` and use that filename in the start command.
3. [Set a separate pass for each client](README.md#client-passes). Give the gateway all the passes for the selected clients. Give each client its own pass. A pass grants access to every tool on the allowed server, using the same upstream account.
4. Run the chosen command from the repo root. Leave the gateway running. In the [interactive guide](https://poolhouse.wtf/#config), pick the same server in step 2. Copy the settings for your client in step 3. Replace its old launch command so it won’t start a second copy.

Run **one gateway at a time**. To share more than one server, merge their top-level JSON entries into a single object in `servers.local.json`. Supply every required environment variable and run `uv run --locked poolhouse.py servers.local.json`. Restart after editing the file.

## GitHub

**Review a pull request from two sessions.** [This recipe](examples/github.json) runs [GitHub’s official server](https://github.com/github/github-mcp-server) in read-only mode with the repository, issue and pull request toolsets.

Install the native `github-mcp-server` executable on your PATH. Supply `GITHUB_PERSONAL_ACCESS_TOKEN` to the gateway with read access limited to the repositories and data you need.

```sh
uv run --locked poolhouse.py examples/github.json
```

Use `http://127.0.0.1:18790/servers/github/mcp`. Ask each agent to summarize the same open pull request. Check the repository, PR number and title.

## Context7

**Look up library docs without a service account.** Install [Node.js](https://nodejs.org/) with `npx`. [This recipe](examples/context7.json) starts the pinned [Context7 server](https://context7.com/docs/resources/developer) locally. Public lookups are rate limited. The server sends queries to Context7.

```sh
uv run --locked poolhouse.py examples/context7.json
```

Use `http://127.0.0.1:18790/servers/context7/mcp`. Ask both agents how to define a route in FastAPI using Context7. Look for the library resolution and documentation calls.

## Sentry

**Share a view of the same error.** Install the [Sentry CLI](https://cli.sentry.dev/) and sign in with the account you intend to share. [This recipe](examples/sentry.json) runs [`sentry mcp`](https://github.com/getsentry/toolkit) under that login. It can expose write actions. To narrow its scope, copy the example and replace `["mcp"]` with `["mcp", "my-org/my-project"]` using your own slugs.

```sh
uv run --locked poolhouse.py examples/sentry.json
```

Use `http://127.0.0.1:18790/servers/sentry/mcp`. Ask for a summary of a known issue in the project.

## Linear

**Share a local issue tracker integration.** If you already connect directly to [Linear’s hosted MCP](https://linear.app/docs/mcp), keep it. [This example](examples/linear.json) is for [Streamlinear](https://github.com/prime-radiant-inc/streamlinear), a third-party local server. Install Node.js with `npx`. Supply a [read-only Linear API key](https://linear.app/docs/api-and-webhooks) to the gateway as `LINEAR_API_TOKEN`.

```sh
uv run --locked poolhouse.py examples/linear.json
```

Use `http://127.0.0.1:18790/servers/linear/mcp`. Ask for the title and status of a ticket you can read.

## Custom

**Bring your own stdio server.** [This example](examples/custom.json) starts the included [check-in tool](examples/float.py). No upstream credentials are required.

```sh
uv run --locked poolhouse.py examples/custom.json
```

Use `http://127.0.0.1:18790/servers/custom/mcp`. Ask two clients to call `check_in` with different guest names. Expect the same process ID with two distinct names.

To use your own executable, copy the file and change `command` and `args`. If the process needs additional environment variables, list their names in `env`. The top-level key sets the URL path. Keep `custom` to reuse this client example, or change the key and URL together.
