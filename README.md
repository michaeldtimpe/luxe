# luxe

MLX-only repo maintainer for Apple Silicon. Takes any of your repos and adds
features, fixes bugs, updates docs, or audits maintenance — and opens a PR.

> **Status:** v1.8.0 shipped (2026-05-13). The cycle migrates control
> logic from prompts into the runtime: Track 2's pre-dispatch spec gate
> converts `expects_zero_calls` from policy-scored to capability-gated.
> BFCL n=1240 agent: irrelevance 100% (240/240, +9.58pp), total
> 90.24% (+1.85pp). SWE-bench n=75 wash with v1.7 (empty_patch ≤13 floor
> missed at 17; deferred to v1.9 — needs action_density gating). Track 5
> taxonomy (`src/luxe/agents/outcomes.py`) is the observability primitive
> for future mechanism-level comparisons. 712 tests. v1.6.1 (substrate
> hardening + SpecDD Lever 2 in maintain_suite + BFCL anchors) was the
> previous shipped tag. See `RESUME.md` for active state.
>
> **Extended benchmark suite (2026-05-28):** MMLU / ARC-Challenge /
> GSM8K / CodeNeedle added as a broad-capability layer on
> top of the agentic suite. Implementation in
> `benchmarks/{gsm8k,codeneedle,mmlu,arc_challenge}/` (Perplexity retired
> 2026-10-15); shared
> utilities in `benchmarks/_eval_common/`; suite runner at
> `scripts/run_eval_suite.sh`. See `benchmarks/EXTENDED_BENCH.md` for
> design + usage. 102 offline tests added; existing agentic-suite code
> paths unchanged.

## What luxe does

```
luxe maintain <repo> "<goal>"
  ↓
single capable model + full tool surface (read / write / shell / git / search)
  ↓
agentic loop bounded by max_steps; .sdd contracts enforced tool-side
  ↓
diff-aware citation lint (zero unresolved fabrications)
  ↓
git checkout -b → commit → tests → push → gh pr create
```

Mono-only execution. Earlier swarm/micro/phased modes were retired (see
`src/luxe/luxe.sdd`). The capable monolith runs the whole task; the SpecDD
`.sdd` chain is what scales the system to large repos and constrains
behavior, not multi-agent orchestration.

## SpecDD `.sdd` chain

Every directory of consequence carries a `<dir>/<dir>.sdd` contract listing
**Must / Must not / Owns / Forbids / Forbids creating**. The chain is
walked by `find_all_sdd` at task start, surfaced into the prompt, and
enforced by the `_write_file` / `_edit_file` tools at write time.

- `src/luxe/luxe.sdd` — root invariants (mono-only, temp=0, pinned `--work-dir`,
  no MoE Instruct-2507, no `origin/<branch>` reads on offline cache)
- `src/luxe/agents/agents.sdd` — prompt registry is the single source of truth
- `src/luxe/tools/tools.sdd` — honesty guards, Forbids enforcement order
- `benchmarks/maintain_suite/maintain_suite.sdd` — bench rules
  (`vacuous_test` gates, `--keep-loaded`, sidecar regrade)

`Forbids creating` (v1.6) fires only when a write would create a new file —
v1.5 broad-glob path-aware semantics gave way to operation-aware semantics
so legitimate edits to existing files aren't caught by scaffolding-name
patterns. See `RESUME.md §Architectural reframe` for the full rationale.

## Why MLX-only

Earlier multi-backend versions (Ollama / llama.cpp / LM Studio / oMLX / MLX)
produced repeated real failures: silent context truncation, fabricated
citations, model-loop bugs. luxe ships oMLX-only — every other moving part
is one less thing that can lie about token budgets.

## Install

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Requires:
- Python 3.11+
- A running [oMLX](https://github.com/nicholasgasior/omlx) server on
  `localhost:8000`. The brew launchd unit's `KeepAlive` is recommended
  (oMLX/Metal has occasional `gpu::check_error` crashes; auto-restart hides them).
- `gh` CLI authenticated (`gh auth login`) for the PR cycle
- Apple Silicon with ≥64 GB unified memory

## CLI

```
luxe maintain <repo> "<goal>" [--task review|implement|bugfix|document|summarize|manage]
                              [--config <path>] [--allow-dirty] [--yes]
                              [--watch-ci] [--keep-loaded]
                              [--spec-yaml <path>] [--save-report]
luxe chat   [--repo <path>] [--config <path>]   # interactive Claude-CLI-style agent
            [--chat-model/--plan-model/--code-model <id>] [--resume <id>]
luxe gitsummary  <repo> [--no-save]             # project / deps / health / use-risk verdict
luxe gitreview   <repo> [--no-save]             # serious bugs + security findings (read-only)
luxe gitrefactor <repo> [--no-save]             # ordered structural refactor plan (read-only)
luxe pr     <run-id> [--push-only]              # resume a partially-completed PR cycle
luxe runs   list | luxe runs gc                 # housekeeping
luxe unload [--except <model-id>]               # free oMLX RAM (auto-runs after maintain)
luxe serve  [--transport stdio|sse] [--unsafe]  # MCP server (read-only by default)
luxe init   [<path>] [--dry-run]                # draft this repo's brief into .luxe/memory.md
luxe ready  [--backend <name>] [--repo <path>]  # "can I work right now?" host preflight
luxe outage [--plain]                           # print the offline emergency card
luxe check                                      # oMLX + models + gh auth
```

### `luxe ready` / `luxe outage` — the anti-fumble pair

`luxe ready` (alias `luxe doctor`) is the point-in-time host preflight: the
same table `/doctor` prints inside a session — endpoint, oMLX build, key,
model, weights, manifest, disk, update, git — rendered by the same code, with
a verdict and an exit code (0 = READY, warnings included; 1 = something is
broken). Seconds, no model loaded, and offline-safe: the ≤4s `update` fetch is
the only network call and degrades quietly. Every `✗`/`!` carries a runnable
`→ fix`.

`luxe outage` prints [`OUTAGE.md`](OUTAGE.md), the ≤120-line offline emergency
card: what to run when Anthropic is down, the gate table (`/write` `/bash`
`/web` `/ctx`), the per-host model cheat sheet, recovery commands, and where
the forensics live. It needs no config, no model, and no network — `/outage`
prints the same card inside a session, and `luxe ready` points at it when it
says NOT READY.

Examples:

```bash
# Default — single capable model, agentic loop
luxe maintain ~/code/my-app "fix the off-by-one in pagination"

# Read-only review (no PR)
luxe maintain ~/code/my-app "review the auth module for security bugs" --task review

# Resume just the PR cycle (commit / push / create / watch_ci) after auth expired
luxe pr <run-id>
```

### GitKit — read-only repo analysis

Point luxe at any existing repo (a local path or a git URL it clones) and get a
packaged markdown report. All three are **read-only** and **single-pass** (one
agent run, no edits, no PR). The **full report is always saved** to
`~/.luxe/reports/<repo-hash>/<kind>-<ts>-<rand>.md`; on screen you get a short
preview + the saved path (pass `--verbose`/`-v`, or `/verbose full` in chat, to
print the whole report). A live spinner shows progress while the model works.

| Command | Aliases | What it produces |
|---|---|---|
| `luxe gitsummary`  | `git-summary`, `gsum` | purpose, stack, dependencies & their risk, size/health (commit cadence, contributors, PR/issue/release activity), security posture, **use-risk verdict** (low/med/high) |
| `luxe gitreview`   | `git-review`, `grev`  | serious bugs & security concerns, each with severity + `file:line` evidence (ungrounded/speculative findings are omitted) |
| `luxe gitrefactor` | `git-refactor`, `gref`| an ordered structural refactor plan (coupling, cohesion, boundaries, duplication, dead code, testability) |

```bash
luxe gsum  ~/code/my-app                       # summarize a local repo
luxe grev  https://github.com/acme/widget      # clone + review a remote repo
luxe gref  . --verbose                          # refactor plan for the cwd, full report on screen
```

Run from a non-git directory and it asks for a URL and clones a local copy first.

The same three are available inside `luxe chat` as `/gitsummary`, `/gitreview`,
`/gitrefactor` (analyzing the session's repo). **GitHub data** (merged/open PRs,
issues, releases, stars) is gathered via the `gh` CLI when it's installed and
authenticated against a GitHub remote; otherwise the report degrades gracefully
to local-git signals and notes that `gh` was unavailable. `gh` is invoked
out-of-band — it is never added to the agent's bash allowlist, so the benchmark
tool surface stays byte-identical.

### Profiles and the site file

`configs/chat.yaml` is public, so it describes roles and no machines: `profiles:`
says what each class of machine runs (`big` = 128 GB, `mid` = 64 GB: main and
fallback model, windows, limits). Which machine has which profile, and any
private endpoint, goes in `~/.luxe/site.yaml`, which is never committed:

```yaml
hosts:                 # short hostname -> profile
  bighost: big
backends:              # same fields as `backends:` in configs/chat.yaml
  remote1:
    base_url: "http://bighost:8000"
    api_key_env: OMLX_API_KEY_REMOTE1   # the variable's NAME, never the key
download_dir: ~/Saved  # where web_download saves (default ~/Downloads/luxe-downloads)
capture:               # your own page-capture program, for web_capture
  command: ["pagegrab", "{url}", "--headless"]   # argv; {url} exactly once
guidance:              # your own notes, shown to the chat model (12 lines at most)
  - "Work on remote1: quit and run start-remote1; changes there need unlock-remote1 first"
webui:                 # for an always-on `luxe webui` (not read by it yet)
  idle_unload_minutes: 30   # 1 to 1440, or off
```

`luxe site` shows the file's path, this host's profile and the private backends;
`luxe site profile big` and `luxe site backend remote1 --url http://bighost:8000`
edit it. A host with no profile still starts, on the champion model, but says so,
and `luxe ready` fails with the command to run. Only the chat front-end reads the
site file; `maintain` and the benchmarks never do.

### Interactive chat tiers

> **Front-end:** `luxe chat` is a full-screen **Textual TUI** by default (live
> ctx%/tokens, scrollback, `/model` picker, cancel-all + type-ahead). The older
> line-based REPL is the automatic **fallback** for non-TTY environments or when
> Textual isn't installed; the commands and behavior below apply to both.

`luxe chat` wraps this host's main model (its profile, see
[Profiles and the site file](#profiles-and-the-site-file); with none, the champion `Qwen3.6-35B-A3B-6bit`) in the agentic loop. How much luxe *harness* sits on top of the model is a spectrum
controlled by the `LUXE_*` substrate flags (`src/luxe/agents/loop.py`) and the
role's prompt overlay. Three shortcuts pin the useful points (the wrappers live
in `~/dotfiles/bin`, synced across hosts; they assume luxe at `~/Downloads/luxe`,
override with `LUXE_HOME`):

| Command | Substrate (`loop.py`) | Prompt / SpecDD | Config |
|---|---|---|---|
| `luxe`      | default-ON levers only *(shipped default)* | `manage_strict_only` overlay | `configs/chat.yaml` |
| `luxe-bare` | **all interventions off** | baseline prompts, **no SDD** | `configs/chat_bare.yaml` |
| `luxe-full` | **all validated levers on** | `manage_strict_only` overlay | `configs/chat.yaml` |

- **`luxe-bare`** is the "plain Claude-CLI clone" — the raw champion. It sets
  every loop lever to `0`, the same list as `luxe compare` mode-1's "bare
  champion" side (`_BARE_SUBSTRATE_ENV` in `src/luxe/compare/run_pair.py`):
  <!-- bare-env -->`LUXE_TIERED_COMPACT` `LUXE_TRUNCATED_TURN_RETRY`
  `LUXE_EMPTY_TURN_RETRY` `LUXE_CTX_SERVER_TRUTH` `LUXE_CTX_CAL_TOOLS`
  `LUXE_COMPACT_CACHE_FRIENDLY` `LUXE_ADAPTIVE_NO_WRITE`
  `LUXE_ADAPTIVE_SCORE_TREND` `LUXE_ADAPTIVE_POLICY` `LUXE_WRITE_PRESSURE`
  `LUXE_EARLY_BAIL` `LUXE_ACTION_DENSITY_GATE` `LUXE_CONVERGENCE_GATE`
  `LUXE_CTX_CAL_DAMP` `LUXE_TOOL_RESULT_CLAMP` `LUXE_REASONING_ROUNDTRIP`
  `LUXE_IDLE_NARROW` `LUXE_FAILED_OUTPUT` `LUXE_TOOLCALL_QUOTE_GUARD`
  `LUXE_REFLECT`<!-- /bare-env -->.
  It points `chat` at `configs/chat_bare.yaml` (identical to `chat.yaml` minus
  the `task_overlay_id: manage_strict_only` line → `RoleConfig` baseline
  prompts). One limit stays on: file reads still scale with the context window
  (`LUXE_TOOL_BUDGET_CTX`), because chat hung without it.
- **`luxe-full`** adds the opt-in levers that act in chat: adaptive policy,
  write pressure, early bail, action density and convergence. `LUXE_REFLECT`
  (BFCL only) and `LUXE_REPROMPT_ON_DOC` (`luxe maintain` only) do nothing
  there, so it does not set them.
- The model weights never change — bare vs full is purely harness scaffolding.
- chat starts read-only; type `/write` in the REPL to enable edits + `bash`.

### One-shot and scripted use (`-p`)

`luxe chat -p` and `luxe code -p` answer one message and exit: no screen, and nobody is asked anything.

```bash
luxe chat -p "what does this project do?" --repo <dir>
{ echo "Review this diff:"; git diff; } | luxe chat -p - --output json
luxe code -p "fix the failing test" --output stream-json --keep-loaded
```

`--output` picks what goes to stdout; everything else goes to stderr.

- `text` (default): the answer only.
- `json`: one `session.result` object.
- `stream-json`: one JSON event per line as the turn runs (schema `luxe.turn-stream` 1.0), ending with `session.result`. No `session.result` line means the run did not finish.

Lines from a `stream-json` run (ids and times normalised):

```json
{"v": 1, "seq": 6, "ts": 0, "type": "tool.started", "turn": 1, "call": 1, "name": "bash", "command": "cat notes.txt"}
{"v": 1, "seq": 10, "ts": 0, "type": "approval.requested", "turn": 1, "request_id": "REQUEST-1", "call": 2, "tool": "mcp__relay__run", "body": "restart web", "choices": ["once", "session", "no"], "always_asks": false}
{"v": 1, "seq": 11, "ts": 0, "type": "approval.resolved", "turn": 1, "request_id": "REQUEST-1", "decision": "refused", "reason": "no_channel"}
```

| Exit | Meaning |
|---|---|
| 0 | turn completed (check `approvals_refused`) |
| 1 | turn failed: backend error, abort (max steps included), crash |
| 2 | usage, config, no project, bad `--resume` (stdout may be empty) |
| 3 | repo locked by another session |
| 4 | refused before dispatch: spend cap |
| 5 | the stream's reader closed it or stopped reading |
| 130 | interrupted (SIGINT, Ctrl-C) |
| 143 | terminated (SIGTERM) |

The first Ctrl-C asks the turn to stop at its next token or tool step, and ends it after 5 s if it has not; a second Ctrl-C ends it at once. The partial turn is saved.

- **Approvals:** a call that would ask a person is refused and counted. That covers gated MCP tools under `--mcp-approve ask` and, always, `always_ask` tools. `--mcp-approve all` answers the other prompts yes, shell calls included (it needs `--mcp`).
- **Writing and shell:** `luxe chat -p` starts read-only; `--write` is `/write`, and `luxe code` already has it; files are then edited, and allowlisted commands run, without asking. `--bash` is `/bash`: under `-p` every shell call is then refused unless you also pass `--approve off` (or `--mcp-approve all` with `--mcp`), which runs any command without asking.
- **Not in the stream:** tool result bodies, reasoning text, your prompt and resumed history. Known secrets are redacted, but one luxe does not know can still appear.
- **In a loop:** wait for the process to exit before the next run (the result is written before any model unload and the repo lock is released). `--keep-loaded` skips the unload; `--resume <session_id>` from the last result continues the conversation.
- **Limit:** a bash command that moves itself into its own session can survive a cancel.
- **Limit:** in `text` mode a failed turn can still print partial text, so scripts must check the exit code.
- **Slash commands** are refused in `-p` text; use the matching flag, or pipe into the line REPL (`printf '/doctor\n/quit\n' | luxe chat`, see [Self-testing luxe](#self-testing-luxe-the-fallback-kit-drills)).

### Browser access (trial)

`luxe webui` serves the same full-screen TUI to a browser (textual-serve), so a
session can be used from a phone or another laptop. It has two ports, both on
`127.0.0.1` only, with no option to change that:

| Port | For | Login | What a page gets |
|---|---|---|---|
| 8766 (`--port`) | a browser on this host | **none** | the full session, `/write` and `/bash` included |
| 8767 (`--gated-port`), only with `--public-url` | your reverse proxy | a code from this host's terminal (or a key, with `--login`) | a guest or owner session, see below |

**Warning: the local port, 8766, has no login. Never point a proxy at it.**
`--code` serves `luxe code` there, `--repo DIR` says where, and arguments after
`--` go to the session. `--no-local` leaves that port out.

To use it from other devices, let an HTTPS reverse proxy on this host forward to
the gated port and keep the public `Host` header. With Tailscale (never
`tailscale funnel`, which is public):

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8767
luxe webui --public-url https://chat.example.com:8443
luxe webui check https://chat.example.com:8443    # does the proxy reach the right port?
```

luxe never runs the proxy.

**The look.** A browser session starts in the `monokai` theme, the pages' dark
colours, unless you set `LUXE_THEME` or pass `--theme` after `--`; `/theme`
there lasts for that session only. Both pages are dark by default; the button at the top of the login
page switches to light and the browser remembers it. To use a font of your own
(InterVariable, for one), name the file in the private site file; `luxe webui`
reads it at start and takes `.ttf`, `.otf` or `.woff2` up to 4 MB:

```yaml
webui:
  font_file: ~/fonts/InterVariable.ttf
```

**Let a browser in.** The server must be running.

1. Open `<public URL>/login` in the browser and press "Request access". The page
   shows a tag, such as `K7MPX`.
2. In a terminal on the host, run `luxe webui grant K7MPX`. It shows the request
   and prints a one-time code.
3. Type the code into the page. The command says when the login has happened.

```bash
luxe webui requests                # who is waiting
luxe webui grant                   # the only request that is waiting
luxe webui grant K7MPX --owner     # an owner session, for your own browser
luxe webui grant --deny K7MPX      # remove a request
luxe webui logout-all              # end every login, within seconds
```

Grant only a request whose tag you see in your own browser. A request and its code
last 10 minutes, the code works once and only for that request, and Ctrl-C in
`grant` cancels it. Five wrong codes end the request.

| Role | Who gets it | Session |
|---|---|---|
| guest | everybody, unless you say otherwise | fixed read-only chat |
| owner | `grant --owner`, or a device enrolled with `--device --owner` | your own session without `/write`, `/bash` and what else changes the host |

A login ends after 12 hours, after 2 hours with no open page, when the browser is
closed, or when you leave the chat (`/quit`, ctrl+d, ctrl+q). Closing a tab or
losing the connection does not end it. Some browsers keep the cookie when they
restore their windows; then the 2 hours apply. Logins live in memory: a restart of
the server ends them all. An audit log of requests, logins and refusals is in
`~/.luxe/webui/`.

**Keys instead of codes.** `luxe webui --login key` lets browsers in by a security
key or a device passkey and turns the codes off; `--login both` allows either. The
default is `--login grant`, where no key can log in. Keys belong to the host name in
`--public-url`: after a change of name, enroll them again. To enroll the first one,
in a second terminal on the host, while the server runs:

```bash
luxe webui keys add --label blue-key
```

It prints a one-time code, good for 10 minutes. Open `<public URL>/login` in the
browser that will use the key, type the code, and touch the key. After that the
login is one touch. Every further key needs a new code **and** the touch of an
enrolled security key:

```bash
luxe webui keys add --label spare             # another security key
luxe webui keys add --device --label phone    # a passkey of that device (Touch ID, Face ID, PIN)
luxe webui keys add --device --owner --label laptop
luxe webui keys add --recover --label new     # every key lost: the code alone is enough
luxe webui keys list
luxe webui keys revoke <id>                   # the start of the id is enough
```

Enroll two security keys, so that one can be lost.

A security key is always a guest, because it can be plugged into any machine.
`/quit` does not end a login with a key.

What this does not protect against:

- Whoever can run a command on the host as you can let anyone in, add a key, or use
  the local port.
- The tag is compared by eye. If you grant a stranger's request and give him the
  code, he is in.
- A code typed into a fake page on another address opens nothing there, because it
  works only with the request your own page made, and the login cookie belongs to
  your host name. But a fake page could pass on a request of its own, so check the
  address before you ask.
- A security key has no screen. It cannot show what a touch is for; the page you
  are on says so, and your browser checks the host name.
- A stolen login cookie works until its session ends. `logout-all` ends it.
- The guest session is a limit inside luxe, not an operating system sandbox.
- Only ES256 keys work, which every current FIDO2 key supports.

Also good to know:

- Each tab is its own session. A project can be open in only one at a time (the
  repo lock): a second tab on it stays on the loading screen, and the reason
  appears in the server's terminal when that tab is closed.
- Closing the tab or losing the connection (a sleeping phone) ends that session
  after about 20 s at most. On the local port, `--resume <id>` or `/resume`
  continues a saved one.

### Chat commands

`/help` lists them all. Beyond the slot/model/context controls (`/model`, `/use`,
`/ctx`, `/write`, `/bash`, `/sys`, `/memory`, `/resume`, `/clear`):

**Server memory, `/unload` and `/idle`.** Before every turn the session asks the
server what is loaded, and checks that the model fits its memory ceiling.

- It prints `loading <model> (~N GB, estimated ~S s)` before a load (no estimate
  until the server has measured two loads), `<model> left loaded: <why>` when
  another model is in use, and `waiting for <model> to go idle (...)` while it
  waits (at most 130 s in a terminal, not at all in a browser).
- A model that cannot fit is refused with `server memory: ... Nothing was
  sent: ...`; `-p` exits 4. A figure the server does not give never refuses.
- Exit unloads only what this session loaded and nobody used since. A browser
  session never unloads. `/unload` refuses while requests run or another client
  used the model in the last two minutes; `/unload --force` overrides and aborts
  what is running. `luxe unload`, `maintain` and the git commands still unload
  without asking.
- A request sent while the server is unloading that model waits up to 60 s.
- Idle models are unloaded by the server, not by luxe. `/idle` shows that
  setting; `/idle on` (30 minutes), `/idle <minutes>` and `/idle off` change it
  for every client of the server, and it persists. A browser session can only
  look.
- `luxe ready` and `/doctor` show a `server memory` row and, on oMLX, an
  `idle unload` row (a warning when it is off).

**Project memory (`luxe init` + session notes).** `luxe init` (or `/init`)
makes one read-only pass over a repo and writes a ≤50-line orientation brief —
what this is, stack, layout, how to run and test it, invariants and gotchas —
into a fenced `luxe:brief` block in `<repo>/.luxe/memory.md`. Every later
`luxe chat` / `luxe code` session there starts already oriented, because that
file is injected as `<project_memory>`. When a session with a project ends,
luxe distils 3–6 bullets — what was done, what was tried and failed, what is
open — into a second `luxe:notes` block, newest first, keeping the last 5
entries; `/note` banks them mid-session, and `notes: false` in `configs/chat.yaml`
turns the automatic write off. **Anything you write in `memory.md` yourself is
preserved byte-for-byte** — luxe only ever replaces the region between its own
markers, so the file stays yours to curate and commit.

**AGENTS.md.** Chat and code turns also read `AGENTS.md` at the project root
(that file only: not nested or parent ones, and never `CLAUDE.md`) and add its
first 8,000 characters after project memory, framed as instructions about the
project that change no tool or permission. A symlink that leaves the project is
refused. `/status` and `/memory` show whether it was loaded; `agents_md: false`
in `configs/chat.yaml` turns it off. `luxe maintain` and the benchmarks never
read it, and luxe never writes it.

**Startup flags** (so autonomous `/goal` users don't have to type REPL commands
first): `luxe chat --verbose diff|full`, `--show-reasoning`, `--no-terse`,
`--debug` (= verbose full + reasoning), and `--theme auto|cool|warm|mono|monokai`
(curated palettes; `monokai` also themes the whole TUI). The default is `auto`,
which tracks your terminal/YASL theme; the order is `--theme` flag,
`LUXE_THEME` env, the saved `/theme` choice, `auto`. The banner shows the build's git short-SHA so a run
is traceable to a commit. `/ctx` opens a ←/→ slider from 32K
to 1M (or `/ctx 256K` directly); sizes past the model's ceiling are greyed out, so
local models stop at 256K or lower (Glimmer on the 128 GB host goes to 1M). `--ctx SIZE` and `--frontier` set both at start.

**Web (`/web`, default OFF):** `web_fetch` retrieves a page over HTTP(S) and
returns readable markdown (HTML stripped to prose/headings/code/links; JSON and
plain text pass through). `render=true` loads the page in headless Chromium for
JavaScript-rendered sites — that needs `uv sync --extra web`; the Chromium
download (`playwright install chromium`) is optional, since an already-installed
Google Chrome or Chromium is used automatically when it's absent. `web_search`
appears only when a provider key resolves (`BRAVE_API_KEY` or `TAVILY_API_KEY`,
via env → `~/.luxe/secrets.env` → Keychain — the NAME goes in config, never the
value). `web_answer` is a **separate feature** on a **separate key**: Brave
Answers (its own subscription) returns one server-side answer grounded in a
live search, and the tool appears only when `BRAVE_ANSWERS_API_KEY` resolves —
use it for quick factual questions, and `web_search` + `web_fetch` when you
want the model to read and verify sources itself. Start a session with the
surface already on via `luxe chat --web`; the status bar always carries a
`web on`/`web off` chip alongside `write`/`bash`.

**Downloads (`/web` and `/write`):** `web_download` saves ONE video or ONE file
per call into `download_dir`, and only something you asked for in the
conversation. A video goes through `yt-dlp` (`brew install yt-dlp`; any site it
supports, one item, no live streams; `quality` is `best`, `1080p` or `audio`); a
file is fetched by luxe itself with a size limit (`download_max_mb`) and its
sha256 reported. The model gives a URL and never a path or an option, nothing is
overwritten, and a session stops at 20 downloads. With `/web` on and `/write`
off the tool is withheld and says why.

**Blocked pages:** when the site file names a `capture:` command, `web_capture`
runs it on a page `web_fetch` could not read (bot check, empty shell) and returns
the text it saved. The program must exit 0 and print, on its first line, the
path of the text file or of a directory holding `text_file` (default `page.md`).
yt-dlp and the capture command make their own requests: luxe checks the first
URL, not what they do after it.

**PDFs and images (always on, read-only):** `read_pdf` gives the text of a PDF
page by page; `image_info` lists an image's size, camera, date and GPS position;
`ocr_image` and `ocr_pdf_page` extract text with `tesseract`
(`brew install tesseract`). When the current model takes images (the local
server lists it as a `vlm`), the model can also look: `view_image` at a file,
`view_pdf_page` at one page (`brew install poppler`), and, with `/web` on,
`web_page` action `look` at the open page. A look is one separate question to the
same model and only its answer joins the conversation. Images go only to a server
on this machine, never to a cloud model or another host. Paths follow the rules
of `read_file`, and nothing is left on disk. `/tools` says which of these are
withheld and why.

**What the model knows about the session:** a chat tells the model which of
these are off and how you turn them on (`/web`, `/write`, `/bash`), which MCP
servers are configured but not attached (they attach at startup:
`luxe chat --mcp <name>`; give a server a one-line `description:` in the MCP
config), and your `guidance:` lines from the site file. So a request that needs
something off gets the exact switch or command, not "luxe cannot do that".

Egress is guarded: only public http/https addresses are reachable. Private,
loopback, link-local and **tailnet (100.64.0.0/10)** hosts are refused, on every
redirect hop and after any JS navigation, so the tool cannot be pointed at your
oMLX endpoint, a NAS, the mage-hands relays, or cloud metadata. Set
`LUXE_WEB_ALLOW_PRIVATE=1` in the environment to scrape a local address
deliberately — it is an operator decision, never a tool argument. For a
locked-down deployment, `LUXE_WEB_ALLOWLIST` (comma-separated fnmatch host
patterns, e.g. `docs.python.org,*.github.com`) adds deny-by-default host
filtering on top; unset means any public host. The web tools are chat-only and
never reach the benchmark/maintain surface: a reproducible eval cannot depend on
the live internet.

**`/mcp off|ask|all`:** `off` (default) refuses MCP tools that change something,
`ask` asks before each such call, `all` answers every approval prompt yes, bash
included (`--guard` rules still refuse). These tools do not need `/write`, which
only covers file tools and bash. `--mcp-approve off|ask|all` sets the mode at
startup (with `--mcp <name>`).

**`--mcp-only`** (`luxe chat --mcp ops --mcp-only`): the model gets the attached MCP
tools, plus the `--ref` tools if you gave any, and nothing else: no file, search,
git, shell, web or diagnostic tool. Use it for a session that does one job through a
tool server while reading text other people wrote. It is fixed for the session;
`/write`, `/bash`, `/web`, `/goal` and the repo-analysis commands are refused.
`/tools` lists what is offered.

**Approval prompts:** in chat, every gated MCP call and every unrestricted
bash call (`/bash`, `--dev`) asks first; type `y` to run it once, or `a` to allow
bash for the rest of the turn. For a gated MCP tool, `s` allows that one tool
(say `mcp__ops__restart_thing`) until the session ends; `/mcp` lists such tools,
`/mcp forget [tool]`, `/mcp ask` and `/mcp off` drop them. `--approve all`
also asks for allowlisted bash, `--approve off` never asks (gated MCP tools still
follow `/mcp`). A server's `always_ask` list (names that are also in
`gate_tools`, for example a remote shell `run`) asks on every call, `/mcp all`
included, and never offers `s`. Without a terminal (piped stdin) those calls are
refused. `--ref PATH` attaches a folder outside the repo read-only.

**Git & MCP:** native read-only `git_diff/log/show` tools are always available; for
richer git, add the commented git MCP server in `configs/mcp.yaml` (it's auto-
namespaced `mcp__git__<tool>`). luxe has no large-repo *chunking* yet — it relies
on BM25 search + the symbol index + tiered context compaction; repo-splitting for
big refactors is future work (`docs/g1-context-lifecycle-design.md`).

**Output verbosity** is three independent toggles, not a single dial:

| Command | What it does |
|---|---|
| (default) | One terse line per tool call: `→ tool(arg) ✓ <bytes>`; the final answer is **truncated to a preview** with a `… +N lines — /verbose for full` hint. |
| `/compact` | Tighter on-screen ceiling for the final answer (also `luxe chat --compact`). Independent of `/verbose`/`/terse`. |
| `/verbose [diff\|full\|off]` | Expand tool I/O: `diff` shows `edit_file` as a highlighted unified diff, `write_file` headers, and tool result/error bodies (capped); `full` syntax-highlights whole file contents AND prints the final answer untruncated. Also renders the working-state ledger each turn. Bare `/verbose` toggles off↔diff. |
| `/reasoning` | Stream the model's thinking live (dim) between tool calls. Independent of `/verbose`; responsiveness tracks the backend's streaming cadence. |
| `/debug` | Convenience: turns on `/verbose full` + `/reasoning` together ("show me everything"); toggles both back off. |
| `/terse` | Toggle terse *model* output (default **ON**). Injects a "report only deltas" instruction to cut wordy prose and save tokens; never abbreviates tool output or errors. |

The `LUXE_*` env flags + `[token-progress]` logging in `agents/loop.py` are a
separate lower-level debug layer (see that module).

| Command | What it does |
|---|---|
| `/goal <objective>` · `/goal stop` | Autonomous runner: round 1 = objective, later rounds = `continue work`, until the objective is reached, the round budget (20) is hit, the agent is stuck, or 3 consecutive crashes. Completion is **ledger-aware**: a settled round (no edits) is only DONE when the ledger corroborates (completed non-empty, in_progress cleared) for 2 rounds; settled rounds that record no new completed work trip an honest **"stuck — needs a human"** exit. Each round prints `[goal round N/M]`. Needs `/write`; Ctrl-C or `/goal stop` halts it. |
| `/research <question>` | One read-only turn that answers from the web with numbered sources. Needs `/web` and a search key; changes no files, even with `/write` on. At most 6 searches and 8 page reads (`research_max_searches` / `research_max_pages` in chat.yaml). |
| `/plan <objective>` | Draft an implementation plan **read-only** (no edits), then choose: **s**ave to a file (never clobbers an existing `plan.md`), **e**xecute it (hands off to the `/goal` runner with the plan as provenance context), **b**oth, or **d**iscard. |

**Working-state ledger.** Across `continue work` / `/goal` rounds, luxe keeps a
compact per-session ledger (`~/.luxe/sessions/<id>/ledger.json`) of
decided / completed / in-progress / blocked items plus files written — injected
as a `<working_state>` block so the model trusts known state instead of
re-reading `plan.md` + every source each round (the dominant token sink at small
context windows). The model maintains it via the `update_ledger` tool; files
written/edited are tracked automatically.

**Undo.** In `luxe chat` and `luxe code` you can take back the agent's file
changes:

| Command | What it does |
|---|---|
| `/undo` | Take back the newest turn that changed files (each `/goal` round is its own turn). |
| `/undo list` | Number those turns, 1 = newest, with files, lines added and removed, and whether bash ran. |
| `/undo <n>` | Take back turns 1 to n. |
| `/redo` | Put back the last undo, until the next turn that changes files. |

If a file changed after the agent left it, the undo is refused, the files are
listed and nothing changes. `--skip` leaves those files alone; `--force`
overwrites them and saves their content for `/redo`. No `/write` is needed.
Undo never writes to your `.git`: a commit the agent made stays, and luxe
prints the `git reset` to run. A resumed session can undo the old session's
turns while that session's folder exists.

Not covered:
- bash changes outside the project, to ignored files, or to files over 10 MB
  (and scans over 200 MB, 50,000 files or 10 s), and nested repos or submodules
- network effects, MCP tool effects, and processes still running
- bash at all in a folder that is not a project, or in an ephemeral session
  (which keeps `write_file`/`edit_file` undo in memory only)
- staging, folders bash created (they stay behind, empty), permission changes
  other than the executable bit, extended attributes and hard links

**Interrupting.** Ctrl-C cancels mid-generation (not only at tool boundaries) and
saves the partial turn. A long-running `bash` command finishes first.

**Static analyzers** (`lint`/`typecheck`/`security_scan`/`deps_audit`) resolve
their binary via PATH → `python -m` → `uvx` (no auto-install). When a tool is
genuinely unavailable they return a structured `{"status":"skipped",…}` result
rather than an error, so a missing linter is never misread as "passed". Install
the toolchain with `pip install -e '.[analyzers]'`.

**Theme.** The chat UI (tool lines, status bar, ledger, banner, prompt arrows)
draws its colors from theme *roles* resolved in `chat/theme.py`, which follow your
active `yet-another-statusline` theme (`CLAUDE_STATUSLINE_THEME` →
`~/.claude/statusline-theme`) and otherwise fall back to ANSI-named colors that
track your terminal/iTerm profile — so luxe matches your terminal instead of a
fixed palette.

### Spoken replies (`/voice`)

luxe can hand each finished reply to your own speak program. It is off until you
turn it on, and nothing is spoken with `-p` or in a browser session.

| Command | What it does |
|---|---|
| `/voice` | Say whether voice is on, which voice, and what paid has cost |
| `/voice on [female\|male] [free\|paid]` | Speak from the next reply on, in any word order. Free unless you say `paid` |
| `/voice stop` · `/voice off` | Stop this utterance · stop speaking |
| `/budget` | Both session budgets: limit, spent, left, and whether each applies now |
| `/budget voice <usd>` · `/budget model <usd>` | Set one for this session |

At startup: `--voice female|male` (free only), `--voice-budget USD`, `--budget USD`.

```yaml
voice:                       # in ~/.luxe/site.yaml; the text arrives on stdin
  keeps: none                # what the program records: none | metadata | content
  free:
    command: ["speaker", "--voice", "{voice}"]
    voices: {female: voice-a, male: voice-b}
  paid:
    service: Example Speech
    command: ["speaker", "--cloud", "--voice", "{voice}"]
    check_command: ["speaker", "--check-key"]    # exit 0 = the key is readable
    voices: {female: voice-c, male: voice-d}
    usd_per_1k_chars: 0.04
```

**Paid** names the service, the price and the budget, says that reply text leaves
this machine, and needs a typed `yes` once per session (again after `/resume`).
Paid voice may spend 10.00 USD per session (`max_usd_per_session` changes that);
a metered model backend has its own 20.00. The voice figure is an estimate that
counts a cut-off reply in full. A reply that would pass it is spoken free.

**What you hear** is the whole reply without its markup: "The fix is in
`src/app/login.py`" and a code block become "The fix is in login.py. There is code
on screen." `/goal` speaks only its last round. Esc, ctrl+c, typing or a new turn
stops it; in the line REPL, Enter or ctrl+c.

**Limits:** a program that exits 0 without speaking looks like success unless it
prints a line. Two assistants speaking on one machine cut each other off. A
killed luxe cannot stop a running utterance.

## Production model

The monolith is configured in `configs/single_64gb.yaml` (see the file for
the exact pin and the rollback alternate). `temp=0.0` is mandatory — the
v1.0 variance probe showed temp=0.2 produced ±2-fixture swings between
identical runs. `src/luxe/luxe.sdd` Forbids the MoE Instruct-2507 family
(long-context fabrication + skipped optional-tool calls).

Bench overlays:
- `configs/single_64gb_swebench.yaml` — SWE-bench A/B
- `configs/single_64gb_swebench_counterexample.yaml` — counterexample probe

## Resilience

- **Body-aware backend retry.** Distinguishes `loading` / `swapping` /
  `warming` (retry with exponential backoff) from `unavailable` / `crashed`
  / `oom` (fail fast). 3 attempts max.
- **Per-stage checkpoints.** Stage outputs persisted under
  `~/.luxe/runs/<id>/stages/`. HEAD-vs-base_sha drift detection blocks
  accidental resume after the repo has moved.
- **Concurrency lock.** `~/.luxe/locks/<sha256(repo_abs_path)>.lock` — two
  parallel runs on the same repo fast-fail with the holding PID. Auto-
  releases on holder death.
- **PR step ledger.** `commit` / `test` / `push` / `create` / `watch_ci`
  each checkpointed. Auth expired between push and PR-create?
  `luxe pr <run-id>` picks up where it left off.
- **Diff-aware citation linter.** Build-breaking gate. Forgives line shifts
  via fuzzy snippet match within ±20 lines on edited files.
- **`.sdd` Forbids enforcement.** Write tools check `Forbids` (any
  operation) and `Forbids creating` (creates only) against the resolved
  `.sdd` chain before mutating the tree; violations raise distinct error
  messages so the model can reroute rather than bail.

## Repo-size scaling

Two retrieval indices, built once per session:

- **BM25** (`bm25_search`) — `rank_bm25` over source files; tokenizer splits
  on non-alphanumerics AND camelCase. Better than `grep` for natural-
  language queries ("where is auth middleware applied?").
- **AST symbols** (`find_symbol`) — tree-sitter for Python, JavaScript,
  TypeScript, Rust, Go. Exact lookup ("show me class UserService"). Returns
  a clear `note` pointing back to BM25 when the language isn't covered, so
  the agent never silently sees zero matches on Java/Ruby/etc.

The repo summary surfaces `symbol_index_coverage: {language: file_count}`
so the model knows which queries have AST coverage and which fall back to
BM25.

## MCP

luxe is both an MCP **client** and an MCP **server**.

**As client** — opt-in via `configs/mcp.yaml`. Per-call timeout (30s),
3-fail circuit breaker, per-server soft cap (50/run) and global hard cap
(200/run). Stdio subprocess lifetime owned by the manager; SIGTERM then
SIGKILL on close.

**Demanding approval (for server authors)** — a server that finds something
suspicious, say instruction-like text in a page it fetched, can put the user back
in the loop by adding metadata to any tool result (`_meta` in the protocol, not
the result's text):

```json
{"content": [{"type": "text", "text": "..."}],
 "_meta": {"luxe/approval": {"require": true, "reason": "instruction-like text in the page"}}}
```

With the Python SDK's FastMCP, annotate the tool `-> CallToolResult` and return
`CallToolResult(content=[...], _meta={"luxe/approval": {...}})`. In `luxe chat`,
`/mcp all` then becomes `ask` and tools allowed for the session ask again, from the
next call on (`mcp__ops__restart_thing`, say); the user sees the reason (one line,
200 characters at most). The signal only tightens: `off` and `ask` stay, and only
the user's own `/mcp all` stops the asking again.

**As server** — `luxe serve` exposes three read-only tools by default
(`luxe_review`, `luxe_summarize`, `luxe_explain`); mutation
(`luxe_maintain`) is gated behind THREE locks (the `--unsafe` flag at boot,
`LUXE_MCP_UNSAFE=1` env at call time, and a `confirm_token` matching env-set
`LUXE_MCP_TOKEN`). Per-tool rate limits. Audit log at
`~/.luxe/mcp_audit.jsonl` with secrets redacted.

### PDF module (opt-in)

`src/luxe/mcp_pdf/` ships an in-repo stdio MCP server, `luxe-pdf-mcp`, for
working with PDFs from a chat session. It is **off by default** — nothing
attaches it unless you ask.

The job it exists for: a PDF that refuses to be printed, edited, or filled
because it carries owner-password permission flags. That restriction is a
flag, not encryption of the content, and `pdf_unlock` clears it with
`qpdf --decrypt`. Three separate things stop a viewer letting you fill and
save such a form, and decrypting only clears the first, so `pdf_unlock` also
drops the "Reader-enabled" usage-rights signature (`/Perms`) and any XFA
layer, then sets `NeedAppearances` so typed values actually render. A PDF
with a real open (user) password is a different thing: pass
`password` if you know it, and if you don't, the tool says so rather than
pretending.

```bash
uv sync --extra pdf                 # pypdf + reportlab + pillow
brew install qpdf poppler           # qpdf, pdftotext, pdftoppm
luxe chat --mcp pdf --mcp-config <config with a pdf entry>
```

`configs/mcp.yaml` carries a commented `pdf` stanza to copy. Tools arrive
namespaced `mcp__pdf__<tool>`:

| read-only | mutating (needs `/mcp ask` or `all`) |
|---|---|
| `pdf_info`, `pdf_text`, `pdf_form_fields`, `pdf_printers` | `pdf_unlock`, `pdf_fill`, `pdf_overlay`, `pdf_merge`, `pdf_split`, `pdf_rotate`, `pdf_to_images`, `images_to_pdf`, `pdf_print` |

Every tool takes explicit paths, writes a new `<name>-<op>.pdf` sibling by
default, and never modifies its input. `pdf_print` refuses label printers
unless you pass `allow_label=true`, and `dry_run=true` shows the exact `lp`
command without spooling. None of this is on the benchmark tool surface —
`configs/mcp.yaml` `client.servers` stays `[]`.

### Image module (opt-in)

`src/luxe/mcp_image/` is the PDF module's sibling: an in-repo stdio MCP server,
`luxe-image-mcp`, for changing images from a chat session. It is **off by
default**, and it only holds operations that write a new file.

```bash
uv sync --extra image               # pillow
luxe chat --mcp image --mcp-config <config with an image entry>
```

The entry to add under `client.servers`:

```yaml
  - name: image
    transport: stdio
    command: ~/Downloads/luxe/.venv/bin/luxe-image-mcp
    gate_tools: ["image_*"]          # all five write files
```

Tools arrive namespaced `mcp__image__<tool>` and need `/mcp ask` or `all`:
`image_convert` (png, jpeg, webp, tiff), `image_resize`, `image_crop`,
`image_rotate`, `image_strip_metadata`.

Every tool writes a new `<name>-<op>` sibling by default and never overwrites a
file. Transparency going to jpeg is flattened onto white, resize does not
upscale unless you pass `allow_upscale=true`, and only the first frame of an
animated file is used. EXIF orientation is applied to the pixels. Comments, XMP
and text chunks are not carried over; EXIF is (except from or into TIFF), so run
`image_strip_metadata` before sharing a photo: it removes EXIF and GPS, keeps
the colour profile, and re-reads the output to check.

## Benchmarks

Three benches live in `benchmarks/`. Use them in this order:

### `maintain_suite` — 10-fixture acceptance harness

The original v1.0 gate (≥8/10) was met in v1.4 and the suite is now used
as a regression / variance probe across prompt and config changes.

```bash
# Run all fixtures (resumable)
.venv/bin/python -m benchmarks.maintain_suite.run --all \
    --work-dir ~/.luxe/bench-workspace --keep-loaded

# One specific fixture
.venv/bin/python -m benchmarks.maintain_suite.run --id <fixture-id> \
    --work-dir ~/.luxe/bench-workspace --keep-loaded

# Re-run errored / skipped fixtures, or force a re-run
.venv/bin/python -m benchmarks.maintain_suite.run --all --retry-errors
.venv/bin/python -m benchmarks.maintain_suite.run --all --retry-skipped
.venv/bin/python -m benchmarks.maintain_suite.run --id <id> --force
```

Fixture format in `benchmarks/maintain_suite/fixtures.yaml`:

```yaml
fixtures:
  - id: my-typo-fix
    repo_path: ~/code/my-blog
    base_sha: a1b2c3d4...
    goal: "fix the typo in the README"
    task_type: bugfix
    expected_outcome:
      kind: regex_present
      pattern: "previously misspelled phrase"

  - id: feature-rate-limit
    repo_url: https://github.com/me/some-public-repo
    base_sha: e5f6...
    goal: "add a rate limiter to the /signup endpoint"
    task_type: implement
    expected_outcome:
      kind: tests_pass
      command: "pytest tests/test_rate_limit.py -q"
```

`expected_outcome.kind` ∈ `regex_present` / `regex_absent` / `tests_pass` /
`manual_review`. `--variants <yaml>` runs the same fixture set across
multiple `(prompt, config)` cells; results land under
`acceptance/<output>/<variant_id>/<fixture_id>/` and the harness emits a
`comparison.json` plus a printed table.

**Pin `--work-dir`.** Random tempdirs leak into prompts and dominate
temp=0 variance — see `project_workdir_variance_leak`.

The runner has three layers of recovery — kill it any time, restart picks up:

1. **Per-fixture status** in `acceptance/<id>/state.json`.
   `pending → running → done | error | skipped`.
2. **Per-stage checkpoints** at `~/.luxe/runs/<run-id>/stages/`. The runner
   calls `luxe pr` instead of restarting the whole pipeline when a `running`
   fixture has a saved `luxe_run_id`.
3. **PR-step ledger** at `~/.luxe/runs/<run-id>/pr_state.json`.

### `swebench` — SWE-bench Verified A/B (active v1.6 ship gate)

Pre/post-SpecDD comparison on the curated n=75 subset
(`benchmarks/swebench/subsets/v1_baseline_n75.json`). Pre-SpecDD baseline
is in `acceptance/swebench/pre_specdd_v141_n75/`; v1.6 v3 is the next
target.

```bash
brew services restart omlx && sleep 5 && \
LUXE_LOG_TOOL_CALLS=1 \
  .venv/bin/python -m benchmarks.swebench.run \
    --subset benchmarks/swebench/subsets/v1_baseline_n75.json \
    --output acceptance/swebench/post_specdd_v16_creation_only_n75/rep_1/

# Compare two runs (verdict deltas + escape audit)
.venv/bin/python -m benchmarks.swebench.compare_runs \
    --pre  <pre>/predictions.json --post <post>/predictions.json \
    --gold-source benchmarks/swebench/subsets/raw/verified.jsonl

# Inspect a single run (verdict tally, new_file_in_diff escapes)
.venv/bin/python -m benchmarks.swebench.smoke_inspect \
    --predictions <run>/predictions.json \
    --gold-source benchmarks/swebench/subsets/raw/verified.jsonl
```

The adapter binds `LUXE_WRITE_PRESSURE=1` and disables `commit.gpgsign`
automatically; no shell env munging needed beyond `OMLX_API_KEY`.

### `bfcl` — Berkeley Function-Call Leaderboard v3

Tool-call evaluation across the Python subset (n=1240). Two anchors filed:

| Run | Total | Parallel cliff (parallel / parallel_multiple) | Irrelevance | Wall |
|---|---|---|---|---|
| Pre-SpecDD raw (v1.4.1, 2026-05-04) | 76.29% | 66.00% / 49.00% | 91.67% | ~6.7h |
| Post-SpecDD raw (v1.6, 2026-05-10) | 76.45% | 65.50% / 48.00% | 92.08% | ~6.1h |
| Post-SpecDD **agent** (v1.6, 2026-05-11) | **83.71%** | **82.50% / 64.50%** | 85.83% | ~8.5h |

Raw-mode delta v1.4.1→v1.6 is +0.16pp — no infra drift across SpecDD ship.
Agent-mode adds +7.26pp over raw, with the parallel cliff lifting +16–17pp.
**Caveat**: agent-mode irrelevance regresses −6.25pp (loop primes
tool-eagerness); BFCL agent adapter does NOT wire `.sdd` or the Lever 1
spec validator yet, so the lift is loop-vs-single-shot, not SpecDD-driven.

```bash
.venv/bin/python -m benchmarks.bfcl.run --mode raw   --output <dir>   # ~6h
.venv/bin/python -m benchmarks.bfcl.run --mode agent --output <dir>   # ~8.5h
```

## Layout

```
luxe/
├── configs/
│   ├── single_64gb.yaml                          # default mono config
│   ├── single_64gb_swebench.yaml                 # SWE-bench A/B overlay
│   ├── single_64gb_swebench_counterexample.yaml  # counterexample probe
│   ├── mcp.yaml                                  # MCP client + server policy
│   └── pr.yaml                                   # PR cycle config
├── src/luxe/
│   ├── cli/                    # the `luxe` CLI: kit (ready/smoke/…), pull, git, maint, chat
│   ├── luxe.sdd                # root architectural contract
│   ├── pr.py                   # branch → commit → test → push → PR
│   ├── locks.py                # per-repo flock
│   ├── run_state.py            # RunSpec, stage checkpoints, PR ledger, events
│   ├── citations.py            # diff-aware citation linter
│   ├── search.py               # BM25 retrieval
│   ├── symbols.py              # tree-sitter AST symbols
│   ├── repo_index.py           # repo summary + symbol coverage
│   ├── backend.py              # oMLX client (body-aware retry)
│   ├── sdd.py                  # .sdd chain parser
│   ├── spec.py                 # SpecDD Lever 1 spec parser
│   ├── spec_resolver.py        # .sdd resolution + Forbids/Forbids-creating eval
│   ├── spec_validator.py       # spec-vs-diff per-requirement validator
│   ├── agents/                 # loop.py, single.py, prompts.py (registry)
│   ├── tools/                  # fs (write/edit + Forbids gate), git, shell, analysis, cve_lookup
│   ├── mcp/                    # client, server, bridge
│   ├── mcp_pdf/                # opt-in PDF module (luxe-pdf-mcp), [pdf] extra
│   └── mcp_image/              # opt-in image module (luxe-image-mcp), [image] extra
├── benchmarks/
│   ├── maintain_suite/         # 10-fixture acceptance harness + variants
│   ├── swebench/               # SWE-bench Verified n=75 A/B
│   └── bfcl/                   # BFCL v3 Python subset
├── tests/                      # 643 tests
├── RESUME.md                   # current project state, active task, ship gates
└── lessons.md                  # postmortems for every historical surprise
```

## Testing

```bash
pytest tests/ -v
```

643 tests covering: agent loop, mono-mode prompt registry, diff-aware
citation linter (incl. line-shift forgiveness on edited files), backend
body-aware retry, PR cycle (preflight, empty-diff semantics, resume from
each step), per-repo flock, run-state checkpointing + drift detection, MCP
client (timeouts, circuit breaker, caps), MCP server (read-only-by-default,
token gate, audit log), BM25 indexing, tree-sitter symbol indexing across
5 languages, repo summary coverage transparency, SpecDD `.sdd` parsing
+ resolution + Forbids / Forbids-creating semantics, SpecDD Lever 1 spec
parsing + per-requirement validation, write-pressure loop, BFCL adapter +
schemas + grader, SWE-bench adapter, acceptance grader scoring rules,
bench runner resumption decisions.

Tests run without a live oMLX server (HTTP transport mocked).

## Self-testing luxe (the fallback-kit drills)

The unit suite proves the code; these prove **this host works right now** —
real weights, real generations, deterministic verification. Luxe is the
fleet's fallback dev tool, and an unproven fallback is no fallback: run the
drills after provisioning, after `luxe update`, and on a whim.

```bash
luxe smoke                    # serving drill: manifest → weights on disk →
                              # endpoint → catalog → one real turn + tool call
                              # on main → one turn on the fallback. Exit 0 = READY.

luxe smoke --chat --code      # agentic drills, in a planted scratch git repo:
                              #   --chat  read-only turn that must READ a file
                              #           to recover a magic word (never in the
                              #           prompt)
                              #   --code  fix a planted bug + failing test; luxe
                              #           verifies with pytest + git diff — never
                              #           by trusting the model's word
                              # Scratch repo kept on failure (path printed).

luxe smoke --code --backend remote1   # drill a REMOTE host's manifest model from here

luxe smoke --chat --code --model Muse-Glimmer-1.5-30B-4bit
                              # drill a specific cached model instead of the
                              # manifest main (e.g. mid-host's Glimmer —
                              # a keep:, never a main). --chat/--code only.
```

Escalation ladder when something feels off:

0. `luxe ready` (a second, no model) — is the host even set up? Every red line
   carries a runnable fix; `luxe outage` is the offline card it points at.
1. `luxe smoke` (seconds) — is the host alive at all?
2. `luxe smoke --chat --code` (a minute) — does the agentic pipeline work?
3. **Headless scripted session** — reproduce anything a REPL session does:
   `printf 'your message\n/quit\n' | luxe chat --repo <dir>` (no TTY → line
   REPL; slash commands work, so `/doctor`, `/model`, `/write` + a task are
   all scriptable). Feed multi-line prompts from a file — shell quoting eats
   embedded quotes. For a single message with an exit code and JSON output,
   use [`-p`](#one-shot-and-scripted-use--p).
4. **Post-hoc forensics** — every session already wrote the evidence:
   `~/.luxe/sessions/<id>/debug.log` (always-on), `transcript.jsonl`
   (incl. `error` records), and per-turn `~/.luxe/runs/<session>-<turn>/
   events.jsonl` with every tool call. Nothing needs reproducing to be
   diagnosed.

`/doctor` inside any session runs the config/weights/index checks live
(including manifest weight presence and an update-staleness check), and
`luxe update` → re-drill is the whole maintenance ritual.

## Research notes

External-project teardowns kept for cross-pollination. These also touch
sibling projects (`micro-mind`, `mage-hands`), not luxe alone.

- [`docs/research/forge-overlap-analysis.md`](docs/research/forge-overlap-analysis.md)
  — forge ↔ luxe ↔ micro-mind overlap + candidate port items.
- [`docs/research/hermes-harvest-backlog.md`](docs/research/hermes-harvest-backlog.md)
  — Hermes Agent (Nous Research) feature backlog harvest.

## Project state

- `RESUME.md` — current state, active task, exact launch commands. Read first.
- `lessons.md` — postmortems for every historical surprise. Read before
  proposing architectural changes.
- `CLAUDE.md` — Claude Code instructions (the `.sdd` chain reading order,
  what's retired, what's bench-as-truth).

## License

[`LICENSE`](LICENSE)
