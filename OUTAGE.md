# OUTAGE — Anthropic is down. Do this.

Offline emergency card. Print it with `luxe outage` (or `/outage` in a session).
No network needed to read it, no network needed to run anything on it except
`luxe update` and `luxe pull`.

## 1. Can I work right now?

```
luxe ready              # host preflight, seconds, no model. exit 0 = go
luxe ready --backend <name>  # judge another host's endpoint (`luxe site` lists them)
```

Every `✗`/`!` line prints a runnable `→ fix` under it. Do those first.
Then start:

```
luxe chat               # anywhere. read-only, conversation. --repo resolves up to the git root
luxe code               # REQUIRES a project. write tools ON from turn one
luxe-chat / luxe-code   # dotfiles wrappers; they pass --repo "$PWD" for you
```

Useful startup flags (both commands): `--repo <dir>` · `--backend <name>` ·
`--dev` (write + unrestricted bash on) · `--web` · `--ctx <tier>` ·
`--resume <id>` · `--model`-per-slot via `--chat-model/--plan-model/--code-model`.

## 2. Gates — what is off by default and how to turn it on

| gate | default | command | unlocks |
|------|---------|---------|---------|
| write | OFF (`luxe chat`) / ON (`luxe code`) | `/write` | `write_file`, `edit_file`, `bash` |
| bash | allowlisted | `/bash` | unrestricted shell (chains, pipes, redirects); needs write mode |
| web | OFF | `/web` | `web_fetch`, `web_search`, `web_answer` (search/answers need keys) |
| ctx | role default | `/ctx` (←/→ slider) or `/ctx 128K` | bigger context window, clamped to the model's ceiling |
| MCP | none | startup only: `luxe chat --mcp <name>` | namespaced `mcp__<server>__<tool>`; mutating ones need `/mcp ask\|all` (or `--mcp-approve`) |

A read-only session honestly reports it has no file-creation tool. That is the
gate, not a missing feature — `/write`.

## 3. Per-host cheat sheet

| profile | RAM | engine | interactive main | fallback | also cached |
|------|-----|--------|------------------|----------|-------------|
| `big` | 128 GB | oMLX | `Muse-Glimmer-1.5-30B-6bit` | `Qwen3.6-35B-A3B-6bit` | — |
| `mid` | 64 GB | oMLX | `Qwen3.6-35B-A3B-4bit` (`luxe code`: `Qwen3.6-27B-4bit`) | `Qwen3.6-27B-4bit` (`luxe code`: the MoE) | `Muse-Glimmer-1.5-30B-4bit` |
| none | 8 GB | llama-server :8080 | `Qwen3-4B-Instruct-2507` | same model, said loudly | — |

- Which profile is this machine? `luxe site` says; `luxe site profile <name>` sets it
  (`~/.luxe/site.yaml`, private). None = `luxe ready` fails and names the command.
- Weak host, strong model: `luxe chat --backend <name>` (needs that entry's key + the tailnet).
- Main missing or failing? The session auto-degrades to the fallback and says
  so — in the status line, in `/doctor`, and in `debug.log`.

**The 8 GB host is different on purpose**: it can't hold an MLX model at production
context, so it serves a GGUF through llama.cpp. Config lives outside this repo
(`~/dotfiles/luxe/<host>.yaml` — wrappers pass it, `$LUXE_CONFIG` covers the rest).
No API key, no `brew services`, no `luxe pull`. **Its server does not survive a
reboot yet** (a macOS Login-Items approval, not luxe — see
the router README beside that config); after any reboot of it:

```sh
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.micromind.llama-server.plist
curl -s localhost:8080/v1/models        # expect Qwen3-4B-Instruct-2507 "loaded"
```

## 4. Recovery

```
luxe ready                       # what is actually broken
luxe pull --list                 # local models; flags DANGLING store entries
luxe pull <model>                # mount (either NAS) first, then HF — trusted_publishers only
luxe pull <model> --remove       # free disk; refuses manifest models without --force
luxe unload                      # free oMLX RAM
luxe repair                      # restart a STALE oMLX (brew upgraded under it); by hand: brew services restart omlx
luxe update                      # fetch → rebase onto origin/main → uv sync
luxe smoke                       # real generation drill: weights → endpoint → turn → tool call
luxe smoke --chat --code         # agentic drills in a planted scratch repo
luxe smoke --backend <name>      # drill a remote host's manifest from here
luxe net                         # DNS → TCP → TLS → HTTP ladder + every backend
luxe claudecode                  # Anthropic, or your own billing path? plan vs API key
```

**Dangling weights** (the HF-cache-wipe signature): the model is listed but the
server cannot load it. `luxe pull --list` and `luxe ready` both flag it —
`luxe pull <model>` re-provisions.

**Stale oMLX**: a server left running across a `brew upgrade` executes from a
deleted Cellar tree. It passes health and lists its catalog, then fails a lazy
import with a bogus `ModuleNotFoundError` / `[Errno 2]`. `luxe smoke` restarts
it by itself and re-drills; `luxe ready` warns (`--fix` restarts); `luxe repair`
and `/repair` are the explicit forms. One restart per 5 min, local brew only.

## 5. Forensics — every session leaves a trail

```
~/.luxe/sessions/<id>/debug.log        # always-on DEBUG log; tool dispatch, retries, ctx%
~/.luxe/sessions/<id>/transcript.jsonl # turns, incl. kind="error" for failed ones; .md after /export
~/.luxe/runs/<run_id>/events.jsonl     # per-step tool_call events
~/.luxe/webui/audit.jsonl              # luxe webui: logins, refusals, enrollments (keys: credentials.json)
```

Headless diagnosis (no TUI, pipes fine into a log):

```
printf 'your question\n/quit\n' | luxe chat --repo <dir>
```

In-session: `/doctor` (preflight) · `/status` (one-screen dump) · `/tools`
(the real tool surface + what gates each) · `/net` · `/claude` · `/export` · `/diff`.

## 6. If luxe itself is broken

```
cd ~/Downloads/luxe && uv sync --extra chat --extra dev --extra analyzers --extra web
uv run pytest -q
git log --oneline -5          # what changed last
```

Textual missing → the line REPL is the automatic fallback; `uv sync --extra chat`
restores the TUI.
