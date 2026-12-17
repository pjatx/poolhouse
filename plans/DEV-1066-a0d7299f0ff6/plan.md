---
ticket: DEV-1066
branch: philip/dev-1066-implement-the-approved-b-demo-and-setup
base: 3eb149e8e63fb9565c5a2e12f275fd0c069cce26
mode: Lightweight
verification: none
---

# DEV-1066: Implement the approved B demo and setup walkthrough

## Outcome

Implement the approved B demo for the next poolhouse.wtf walkthrough using the
existing pool illustration, the real release and one complete local MCP example.

Mode: **Lightweight**. One task, three site files, no schema or API change. The page
publishes only after an attended merge, so the run is not High-stakes. Plan review
is skipped: the copy and interactions are a port of an approved design, so the
task is mechanical. Its single combined review folds in the integration pass.

## Approved design (P1)

- Approved variant: **B · Demo**, approved by Phil on 2026-12-17.
- Source of record: local branch `feat/DEV-1066-walkthrough-design`, commit
  `dc07654ef691746bb9bafc1bec35a34b4993b3de`, directory
  `logs/2026-12-17-walkthrough-prototype/`:
  - `B-390.png` (phone) and `B-1440.png` (desktop) are the artboards.
  - `index.html?variant=B#config` holds the approved copy and interactions.
  - `walk.js` (`VariantB`, the `steps` array and the copy handler) and `walk.css`
    are the implementation references. `editor.json` and `terminal.toml` hold the
    two client snippets generated with the released CLI.
- The design files stay on that branch. They are not copied into this branch or PR.
- The live page before this change was captured at 390 px and 1440 px:
  `screenshots/live-390.png`, `screenshots/live-1440.png`.

## Task T1: Port design B into the site

Files: `site/index.html`, `site/poolhouse.js`, `site/style.css`.

Replace the current `#config` section ("Get your feet wet", three-step tabs, server
select, client radio group) with design B. Keep the hero and pool illustration, the
`#access` section and everything else unchanged.

1. **Demo first.** A "Try it locally" label with the pool mark, the heading "Two
   clients. *One MCP server.*", the uv sentence, and a Terminal code box (Copy
   button) with `git clone https://github.com/pjatx/poolhouse.git`, `cd poolhouse`,
   `uv run --locked demo.py`. Beside it (stacked on phones) the dark sample-output
   card: "Sample output · your ID will differ", rows `builder` and `reviewer`, each
   with the same sample `PID 4812`, "Same number?", the sharing sentence and the
   "Set up my clients ↓" button, which opens the first step, scrolls to it and
   focuses its summary.
2. **Five expandable steps** under "From demo to daily use." as native
   `<details>/<summary>`, numbered 01-05, with the exact copy of design B's steps
   1-5: Server (`./poolhouse init`, choose `custom`, clients `editor terminal`, keep
   hosted MCP direct), Passes (`POOLHOUSE_EDITOR`, `POOLHOUSE_TERMINAL`,
   `./poolhouse serve`, `./poolhouse list`, `./poolhouse status`), Clients (Editor
   JSON and Terminal TOML snippets from `editor.json`/`terminal.toml`, `check_in`,
   `./poolhouse config editor --format json`), Startup (`service.env`,
   `./poolhouse install --env-file ...`, macOS launchd at login, Linux systemd user
   session and lingering), Changes (Context7 add, list, restart, status; remove
   context7, restart, status).
3. **Footer line and links**: "Poolhouse runs on the same computer as your
   clients. This site only shows instructions.", Operations guide and MCP recipes
   links. Advanced options stay in OPERATIONS.md / COOKBOOK.md / README links.
4. Write the content as static HTML in `index.html` so it reads without JavaScript.
   `poolhouse.js` keeps the illustration and access-demo code and replaces the old
   walkthrough code with: copy buttons (clipboard, then select-and-copy fallback,
   as today), and the "Set up my clients" button. Remove CSS and JS that only the
   old walkthrough used. Port `walk.css` rules for B only.
5. **Leave out** the prototype switcher (`#modes`), arrow-key variant switching,
   variants A and C, the prototype's `html{overflow:hidden}` / body scroll hacks,
   private links, local paths and any research artifact.
6. Respect `prefers-reduced-motion` (no smooth scrolling when reduced), keep
   visible focus styles, 44 px targets, and no horizontal overflow at 320, 390 and
   1440 px.

## Acceptance (from the ticket)

- P1. Live page captured on phone and desktop; approved design paths recorded
  above before implementation; setup and service copy reused from the release.
- P2. Walk from init through passes, list, status, restart and removal. Show one
  local example (`custom`) and two client formats (JSON, TOML); distinguish hosted
  MCP, macOS login and Linux lingering; keep advanced options in the docs.
- P3. Copy and paste checked against a clean checkout in a scratch HOME; keyboard
  and reduced-motion behaviour; narrow layouts; links point to released code.
  Verify the published page after attended review (post-merge, outside this run).

## Verification

- Every command shown on the page runs against a clean clone of this branch in a
  temporary HOME: `demo.py`, `poolhouse config editor --format json` output equals
  the Editor snippet, the TOML format equals the Terminal snippet, `add`/`list`/
  `remove` round-trip `examples/context7.json` in the registry, and `--help` for
  `init`, `serve`, `status`, `restart` and `install --env-file`. No service install,
  no live gateway change, no publishing.
- agent-browser at 320, 390 and 1440 px with and without reduced motion: no
  horizontal overflow, no console errors, details open by keyboard, Copy works,
  "Set up my clients" opens step 01 and moves focus. Screenshots at 390 and 1440
  committed under `screenshots/`.
- Every link on the page resolves (GitHub anchors exist in the released docs).
- Repo gate: `uv run --locked python -m unittest discover -s tests`.

## Carried findings

None (plan review skipped: mechanical Lightweight port).
