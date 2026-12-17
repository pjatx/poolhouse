# DEV-1063 verification

Range: `e058093..5d83d98` (3773240, 95e26f1, 5d83d98), applied by fast-forward so the
three commits keep their SHAs. `feat/local-service` was not modified.

Every check below used synthetic registries, synthetic client files and random
throwaway passes. Temporary locations are written as `$TMP`, `$TMP_HOME` and
`$TMP_CHECKOUT`. No host paths, account names, credentials or logs from the operator's
machine are recorded here.

**Live gateway.** A gateway was already listening on 127.0.0.1:18790. Its listener PID
was read before and after each block. It was the same each time. Nothing stopped,
restarted or reconfigured it. Runtime tests on the host used throwaway copies of the
checkout with `PORT` patched to 28791 (P1) or 28792 (P2 macOS). Those patches lived only
in the copies and were never committed.

## P1. Unit suite, demo and runtime behaviour

Fresh clone of the run branch, then:

| Check | Result |
| --- | --- |
| `uv run --locked python -m unittest discover -s tests -v` | **19 tests, OK** (nonzero count; PL-1) |
| `uv run --locked demo.py` | builder and reviewer got the same MCP server PID: "Two clients. One MCP server. Separate replies." |

All P1 CLI commands ran with `HOME=$TMP_HOME`, with `CODEX_HOME` and `HERMES_HOME`
unset, a synthetic registry and explicit synthetic `--source` files (PL-2). The test
gateway was a foreground `./poolhouse serve` owned by the harness on 127.0.0.1:28791.
It had two routes (`alpha`, `beta`, both the bundled check-in server) and two clients
(`editor`, `terminal`), each with its own random pass.

| Check | Observation | Result |
| --- | --- | --- |
| Same process across two clients | `alpha` called with the editor pass and the terminal pass returned the same child PID | PASS |
| Wrong pass | 401 | PASS |
| One-child recovery | Killed `alpha`'s child with SIGKILL. `beta` kept answering from the same PID. `alpha` returned 503 during the outage, then answered from a new PID. `/healthz` showed `alpha restarts=1`, `beta restarts=0`, and the gateway process stayed the same | PASS |
| Registry addition before restart | `add gamma` while running: `status` printed "Live settings differ from this file", listed `gamma pending addition` and exited 1. `gamma` returned 404 | PASS |
| Registry addition after restart | Restarted the foreground gateway. `status` showed all three routes up and exited 0. `gamma` answered | PASS |
| Registry removal | `remove beta` warned that the old route stays live until restart. `status` showed `beta ... (absent from saved registry)` and exited 1. After restart `status` exited 0 and `beta` returned 404 | PASS |
| `init` preview and cancel | Synthetic `editor` JSON and `terminal` TOML sources: the wizard listed the detected `timekeeper` server and five bundled examples, and skipped one hosted entry. Selecting 1 and accepting detected clients printed the proposed registry and one HTTP snippet per client. Enter at the final `[y/N]` prompt printed "Nothing saved." No registry file was created and both source files kept their SHA-256 | PASS |
| `init` cancel at first prompt | Enter at the server prompt exits without saving | PASS |
| `init` save | `y` saved only `timekeeper` to `$TMP_HOME/.config/poolhouse/servers.json` and printed next steps. Source files were unchanged. `config editor` (JSON) and `config terminal --format toml` printed the expected HTTP settings | PASS |

## P2. Service lifecycle on isolated test services

### macOS launchd (host GUI session)

Isolation: a throwaway checkout copy with `LABEL` patched to a random per-run label
(`wtf.poolhouse.verify-<random>`, checked absent first) and `PORT` 28792. The installer
ran with `HOME=$TMP_HOME`, so the plist, registry and env file were all under the temp
home. The env file was synthetic, `chmod 600`. An unrelated sentinel LaunchAgent
(`/bin/sleep`, its own random label) was bootstrapped before the test.

| Step | Observation | Result |
| --- | --- | --- |
| install `--env-file` | Exit 0. Plist written with mode 600, containing no pass value. launchd target running, `runs=1`. `status` showed `alpha up`. A synthetic tool call succeeded | PASS |
| install again | Refused: "Already installed. Use start or restart, or uninstall before reinstalling." | PASS |
| stop | Target unloaded. Plist kept. Test port free | PASS |
| start | Target running with a new PID. Ready. Tool call OK | PASS |
| restart | `kickstart -k` gave a new PID with `runs=2`. Ready. Tool call OK | PASS |
| gateway SIGKILL | launchd relaunched it after the 30 s throttle: new PID, `runs=3`, ready | PASS |
| uninstall | Target not loaded. Plist removed. Registry and env file kept. Port free | PASS |
| Unrelated services | The sentinel kept the same PID throughout. Persistent launchd labels in the GUI domain numbered 567 before and after, with no differing labels; transient UUID-suffixed XPC instances were excluded because they churn when idle. No poolhouse-named label remained | PASS |

### Linux systemd (disposable container)

Isolation: a disposable Ubuntu 24.04 container with systemd as PID 1, its own network
namespace and no published ports. A synthetic user `tester` had lingering enabled. The
checkout came from `git archive` of the run branch. The default unpatched port 18790 ran
inside the container. Commands ran as `tester` with `XDG_RUNTIME_DIR` pointing at the
container's user manager. An unrelated `sentinel.service` user unit was enabled and
running first. The container and image were removed afterwards.

| Step | Observation | Result |
| --- | --- | --- |
| Preflight | PID 1 `systemd`, system `running`, `Linger=yes`, `user@1001.service` loaded, user manager `running` | PASS |
| Incumbent `poolhouse.service` (foreign unit) | install refused ("already exists"). Incumbent fragment unchanged (same SHA-256), still enabled and active with the same PID. `stop` and `uninstall` refused: "This unit does not belong to this checkout" | PASS |
| Port collision (another listener on 18790) | install refused ("already in use. No running service was changed."). No unit file written | PASS |
| install `--env-file` | Exit 0. Unit mode 600, no pass value inside. `Type=exec`, `Restart=always`, `RestartSec=30s`, `SuccessExitStatus=143`, `WantedBy=default.target`. Enabled and active. `status` up. Tool call OK | PASS |
| install again | Refused | PASS |
| stop | `enabled/inactive`, MainPID 0 ("Automatic startup remains enabled.") | PASS |
| start / restart | Active. Restart changed MainPID. Tool call OK | PASS |
| gateway SIGKILL | `activating`, then active again after `RestartSec`: new MainPID, `NRestarts=1` | PASS |
| Unrelated unit | `sentinel.service` stayed enabled and active with the same PID through install, stop, start, restart and kill | PASS |
| uninstall (after reboot test) | Unit file removed, `LoadState=not-found`. Registry and env file kept. Port free. Sentinel still enabled and active. `Linger` unchanged (`yes`) | PASS |

## Login and reboot coverage

| Platform | Exercised | Not exercised |
| --- | --- | --- |
| macOS | `launchctl bootstrap` into the live GUI domain (the same path `RunAtLoad` takes at login), and KeepAlive relaunch after SIGKILL | A real logout/login or reboot. Automatic discovery of `~/Library/LaunchAgents` at login: the test plist lived under a temp home and was bootstrapped explicitly. A reboot needs the operator's attended check |
| Linux | **Container reboot**: `docker restart` with Poolhouse still installed. With no login and no manual start, the lingering user manager started `poolhouse.service`. It was `enabled/active`, `status` showed `alpha up`, and a tool call succeeded | A real kernel/host reboot, and an interactive login session without lingering |

## P3. Public material, site links and snippets

- **Private material.** Each of the three commit patches, not just the combined diff,
  was scanned for home-directory paths, user and host names, email addresses, token
  shapes (`ghp_`, `sk-`, `xox*`, PEM headers, 64-hex strings) and non-loopback IPs.
  The only hits were the public repository URL `github.com/<owner>/poolhouse`,
  generic documentation of `~/.claude.json`, `~/.codex/config.toml` and
  `~/.hermes/config.yaml`, and package hashes in `uv.lock`. The only IP was
  `127.0.0.1`. The commit author is the GitHub noreply address. No private
  material was found.
- **Anchors.** 26 anchored links from `site/index.html`, `site/poolhouse.js`,
  `README.md`, `OPERATIONS.md` and `COOKBOOK.md` resolve to headings on this branch.
  That includes `OPERATIONS.md#guided-setup`, `#install-a-background-service` and
  `#add-or-remove-a-server`, `README.md#quick-start`, and the five generated
  `COOKBOOK.md#<recipe>` anchors.
- **External links.** `poolhouse.wtf`, the uv install guide, the repo, the issue
  tracker and `COOKBOOK.md` on `main` returned 200. `OPERATIONS.md` on `main` returns
  **404 until this PR merges**, because this range adds that file. The new site links
  depend on the merge landing before or with the site deploy (see the operator
  checklist).
- **Config snippets.** The site's `clientSnippets()` was run under Node for all five
  recipes and parsed as JSON, TOML and YAML. It matched the parsed output of
  `./poolhouse config claude|codex|hermes` from a synthetic registry at the default
  authority: 15 of 15 matched.

## Operator checklist (attended merge; not done by this run)

- [ ] Review and merge the PR (attended). Merge method: ________
- [ ] Record the exact `main` commit after the merge: `git rev-parse origin/main` = ________
- [ ] Confirm the three original commits (3773240, 95e26f1, 5d83d98) are ancestors of that commit (`git merge-base --is-ancestor <sha> origin/main`)
- [ ] Cloudflare static Worker deploy for `site/`: deployment ID ________, deployed commit ________ (must equal the main commit above), result ________
- [ ] After the deploy, open `https://poolhouse.wtf/` and confirm the three new OPERATIONS.md links resolve, including the anchors: `#guided-setup`, `#install-a-background-service` and `#add-or-remove-a-server`
- [ ] Production gateway: no change is part of this release. If you choose to adopt the service, do it as a separate attended step: stop the foreground gateway, run `./poolhouse install --env-file|--wrapper ...`, then `./poolhouse status`
- [ ] Optional attended coverage this run could not do: a real macOS logout/login or reboot with the LaunchAgent installed, and a Linux host reboot with lingering
