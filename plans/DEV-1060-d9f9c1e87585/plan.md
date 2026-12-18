---
ticket: DEV-1060
title: Preserve per-client MCP names and separate profile access
mode: Full
base: 3eb149e8e63fb9565c5a2e12f275fd0c069cce26
branch: philip/dev-1060-preserve-per-client-mcp-names-and-separate
verification: none
---

# DEV-1060 plan

Mode: Full. Reason: six files and a backward-compatible extension of the registry
schema (a server's `clients` may now be a map), so not Lightweight.

## Outcome (verbatim)

Let multiple profiles use distinct grants and client aliases for the same shared
route while keeping the simple clients list supported.

## Acceptance (verbatim)

- P1. Generate JSON, TOML and YAML from synthetic profiles. Two aliases for one route
  must resolve to the same child. Distinct profiles must retain distinct permissions.
- P2. Reject ambiguous aliases and colliding pass names. Verify permitted and denied
  calls, unchanged legacy configs, and output containing only environment variable
  names.

Lead guidance: synthetic profiles only. Preserve the instance-specific behavior
from DEV-1062 (open PR #5, not on this base) when integrating: keep every existing
function signature and only add optional keyword parameters, so DEV-1062's
`command=`/`authority=`/`instance=` additions merge without behavior changes.

## Design

Terms. A **profile** is a caller identity with its own pass. It is what the
registry has always called a client (`editor`, `codex`). A Hermes profile such as
`hermes-work` or `hermes-home` is just another profile name. An **alias** is the
MCP server name a profile uses for a route in its own client config.

Registry. A server entry's `clients` accepts either form:

```json
{"docs": {"command": "npx", "args": ["-y", "@example/docs"],
          "clients": ["editor", "codex"]}}
{"docs": {"command": "npx", "args": ["-y", "@example/docs"],
          "clients": {"editor": "docs", "hermes-work": "reference", "hermes-home": "docs"}}}
```

The list form means "alias = server name" for every listed profile, exactly as
today. The map form names each profile's alias. Both forms grant the listed
profiles access to `/servers/<name>/mcp`; there is still one child per server
name, so every alias of a route resolves to the same child.

Names.

- Profile names: `[a-z][a-z0-9_-]{0,62}` (hyphen newly allowed, so Hermes profile
  names fit). Pass name: `POOLHOUSE_` + upper-case name with `-` replaced by `_`.
  One shared helper `management.pass_name(profile)` computes it and every site
  that built `"POOLHOUSE_" + client.upper()` uses it (poolhouse.prepare,
  onboarding.render, onboarding.instructions). Legacy names produce the same
  pass names as before.
- Aliases: same rule as server names, `[a-z][a-z0-9_-]{0,62}`, so TOML bare keys
  and YAML/JSON keys stay safe.

Validation (`poolhouse.validate`, called for every registry load, add, init and
config):

- `clients` is a non-empty list of profile names, or a non-empty object mapping
  profile names to alias strings. Anything else is rejected as before.
- Ambiguous alias: within one profile, two different servers resolve to the same
  alias (map entries, list entries or a mix). Error names the profile and alias.
- Colliding pass names: two different profile names anywhere in the registry map
  to the same pass name (`hermes-work` and `hermes_work`). Error names only the
  pass environment variable.
- Errors never include pass values or upstream environment values.

Gateway (`poolhouse.prepare`): callers are the union of profile names across both
forms; the pass for each is read from `pass_name(profile)`. Grants per route are
the route's profiles' passes. Duplicate-value and format checks are unchanged.
The missing-pass message uses `pass_name`. Routes, health and children are
unchanged.

Client config (`onboarding.render(entries, client, authority, fmt=None)`): select
routes whose `clients` include the profile; key each by that profile's alias; URL
stays `/servers/<server name>/mcp`; the header/bearer env var is
`pass_name(profile)`. Default format: existing lookup (`codex` → toml, `hermes` →
yaml, else json); a hyphenated profile name falls back to the lookup of its part
before the first hyphen (`hermes-work` → yaml, `codex-ci` → toml). Hyphens were
not valid before, so legacy outputs are byte-identical. `--format` still wins.

Other readers of `clients`:

- `onboarding.clients()` returns profile names from either form.
- `onboarding.instructions()` prints `pass_name(profile)`.
- `management` `list` prints `profile` for list form and `profile as alias` where
  the alias differs from the server name.
- `management.edit` `--client` override still writes a list (unchanged).
- `onboarding.discover`/`choose` keep producing list form (unchanged); `choose`
  accepts hyphenated profile names through validate.

Docs: OPERATIONS.md gains a short "Profiles and aliases" section with a synthetic
example registry (map form), the pass names it needs, the `config` commands for
each profile, and the two rejection rules.

## Tasks

### Task 1: Profiles and aliases for shared routes

Files: `poolhouse.py`, `management.py`, `onboarding.py`, `tests/test_poolhouse.py`,
`tests/test_onboarding.py`, `OPERATIONS.md`.

Implement the Design above. Tests, by behaviour, synthetic data only:

- Rendering a synthetic map-form registry for profiles in JSON, TOML and YAML
  gives each profile its own alias keys and its own pass env var, and parses with
  `json`, `tomllib` and `yaml`; two aliases of one server carry the same route URL.
- A live loopback gateway (as in `TestSharing`) with one server reached by two
  profiles under different aliases: both profiles' calls reach the same child
  (same process ID); a profile not granted that server gets 401 on it while its
  own server works.
- `validate` rejects an alias reused by one profile for two servers (map/map and
  list/map), a malformed alias, a non-string alias, an empty map, and two profile
  names with the same pass name.
- Legacy list registries: `validate`, `prepare` grants, `revision`, `list` and
  `config` output for existing tests and examples are unchanged (existing tests
  keep passing untouched).
- Rendered configs and validation/startup error messages contain pass
  environment variable names and never a pass value set in the environment.

Proof: `uv run --python 3.13 --locked python -m unittest discover -s tests -v`
and `uv run --python 3.13 --locked demo.py`.

## Carried findings

Plan review 0001 (one cycle, zero Critical, accepted). The entries below are advice
for the implementer and code reviewers, not acceptance criteria.

- Advice PL-1 (normal): `onboarding.sources` still applies the old client regex to
  `--source client=path`; use the same profile grammar so `hermes-work=<file>` works.
- Advice PL-2 (normal): `choose` validates only the new selections before the
  preview; validate the saved entries plus the selections so alias and pass-name
  collisions with saved profiles are refused before the preview. The locked
  `save_changes` validation stays the authority.
- Advice PL-3 (normal): DEV-1062 (open PR #5) adds a positional-capable
  `command="./poolhouse"` parameter to `render`, `instructions` and `choose`. Do not
  add or reorder positional parameters on those functions here; add nothing that
  would conflict with that parameter. Check a trial merge with the DEV-1062 branch
  and run the suite there as an integration check.
- Advice PL-4 (normal): the live loopback test should take the URL and pass
  variable from the rendered configs, not a hard-coded path, and mix list and map
  entries in one registry.
- Advice PL-5 (normal): pin the valid boundaries too: a repeated legacy list
  client on one route, the same alias used by different profiles, one profile
  with different aliases on several routes, a pass-name collision split across
  routes, and missing or duplicate pass values in map form keeping the existing
  blocked-route and error behaviour with the normalized name.
