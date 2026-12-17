---
ticket: DEV-1063
branch: philip/dev-1063-review-and-release-the-existing-service
base: e05809361083e62bac3f6aeaee57fc0a36831c3b
mode: Full
verification: none
---

# DEV-1063: Review and release the existing service manager and setup wizard

## Outcome

Review the existing `feat/local-service` branch through 5d83d98 against e058093,
preserving its three commits and avoiding a second implementation.

Mode: **Full**. The range adds a new subsystem (registry management, a setup wizard,
and launchd and systemd user-service installers) across 14 files. It is not
High-stakes: the merge and production verification are attended by the operator,
and this run never touches the live gateway.

## Delivery

1. **Apply the commits (done by the orchestrator, no worker).** The base was verified:
   3773240's parent is e058093, and 3773240 -> 95e26f1 -> 5d83d98 is a linear chain.
   The run branch was fast-forwarded to 5d83d98, so the three commits keep their
   SHAs. `feat/local-service` is untouched.
2. **Integration review (Phase 3)** of `e058093..HEAD` by the cross-family reviewer.
   Validated severe findings and small normal findings are repaired as ordinary fix
   commits on top of the three commits, never by rewriting them. No reimplementation.
3. **Task T1: verification evidence and operator checklist** (plans-only, run by the
   orchestrator). Files: `plans/DEV-1063-30849f121881/verification.md`,
   `plans/DEV-1063-30849f121881/evidence/DEV-1063.json`. The committed text uses
   synthetic names, temporary paths shown as `$TMP`, and no host paths, hostnames,
   credentials or logs from the operator's machine.

## How verification stays isolated

- The live gateway on this machine listens on 127.0.0.1:18790. It is never stopped,
  restarted or reconfigured; its PID and listener are recorded before and after.
- Tests that need a running gateway use a throwaway copy of the checkout in a temp
  directory whose `PORT` constant is patched to an unused port (checked free first).
  The patch exists only in that copy and is never committed.
- macOS launchd: the throwaway copy also patches `LABEL` to a test-only label, and
  the installer runs with `HOME` pointing at a temp directory, so the plist,
  registry and env file live under the temp home. The test service uses a synthetic
  env file (`chmod 600`) and the bundled `examples/custom.json` check-in server.
  Lifecycle: install -> status -> stop -> start -> restart -> uninstall. A snapshot
  of `launchctl list` before and after shows only the test label appeared and left.
- Linux systemd: a disposable Docker container (Ubuntu 24.04) booting systemd as
  PID 1, a synthetic unprivileged user with lingering enabled, and the checkout
  copied in. Same lifecycle, plus a pre-existing unrelated user unit that must stay
  enabled and running, plus the refusal when `poolhouse.service` already exists.
  Reboot coverage: restart the container and check the enabled user unit comes back
  under the lingering user manager. The container is removed at the end.

## Acceptance

- **P1.** In a fresh clone of the run branch: `uv run --locked python -m unittest
  discover -s tests -v` passes with a nonzero test count and `uv run --locked demo.py` shows two guests with one process ID.
  On a test-port copy: two clients get the same PID from one gateway; killing one
  child leaves the other serving and the killed one recovers; `init` previews and
  cancels on Enter without writing the registry (run under a temp `HOME`, with
  `CODEX_HOME`/`HERMES_HOME` unset and explicit synthetic `--source` files); `add` then restart is reflected in
  `status`, and `status` flags a saved-but-not-restarted change.
- **P2.** launchd and systemd lifecycles pass on isolated test services. Login and
  reboot coverage is recorded separately and honestly (what was exercised, what was
  not). Unrelated services are untouched by install and uninstall.
- **P3.** The PR diff has no private material (host paths, user names, emails,
  tokens, logs). Site links and the config snippets on the site match the README,
  OPERATIONS and `./poolhouse config` output. The PR body carries an operator
  checklist for the attended merge, the exact main commit and the Cloudflare result.
  No production gateway change.

## Carried findings

Bound plan-review corrections (must-pass):

Critical PL-1: Run explicit locked discovery with uv run --locked python -m unittest discover -s tests -v from the clean checkout and require a nonzero test count.
Critical PL-2: Isolate all P1 CLI commands with a temporary HOME and synthetic environment and registry, pass explicit synthetic init sources, and verify the final-prompt cancel leaves inputs unchanged.

Advisory (not acceptance criteria):

- PL-3: use a unique per-run launchd label, invoke the copy by absolute path, verify the
  effective label, test authority and synthetic env; check ownership before any cleanup.
- PL-4: query the exact launchd target or systemd unit after each lifecycle step; observe a
  running synthetic unrelated job/unit (PID and enablement) through install and uninstall.
- PL-5: preflight systemd PID 1, logind and the synthetic user's bus inside the container;
  for the collision test verify the incumbent unit is preserved.
- PL-6: test container reboot persistence while Poolhouse is still enabled, then uninstall;
  record macOS GUI-session lifecycle separately from real login/reboot coverage.
- PL-7: use two routes and two passes; show the unaffected route keeps serving and its PID
  while the killed child recovers with a new PID under the same gateway PID; show pending
  status before restart and a working new route after.
- PL-8: scan each of the three commit patches, not only the aggregate diff.
- PL-9: check static and generated site links and anchors; compare site snippets to
  `./poolhouse config` output parsed as JSON/TOML/YAML.
