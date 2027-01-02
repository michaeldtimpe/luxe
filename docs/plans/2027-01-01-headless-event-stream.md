# Headless mode and turn event stream for `luxe chat` / `luxe code`: design

Status: design of 2027-01-01. Slices 1 to 7 are built; slice 8 (the stdin input channel, `--input-format stream-json`) is not. Owner decisions in section 7 are taken as recommended unless noted.

Paths are relative to the repo root; `chat/` means `src/luxe/chat/`.

## Surprises that shaped the design
1. **Stdout is not clean.** The loop has a bare `print("[token-progress] …")` every 5,000 completion tokens (`agents/loop.py:1798`, interval at `:304`). `launch.py`'s console also writes to stdout (`chat/launch.py:37`). Either would corrupt JSONL.
2. **An exception in `on_token` looks like a dead server.** Tool, notice and progress hooks go through `_display`, which swallows exceptions (`loop.py:361-369`). `on_token` runs inside `backend.chat`, whose `except Exception` makes it `Backend error: …` (`loop.py:1977-1993`). That triggers self-repair or model degrade (`chat/turn.py:742-760`). So a closed pipe must never raise from a hook.
3. **Tool calls have no usable id.** `dispatch_tool` builds `ToolCall(id="")` (`tools/base.py:55`) and the loop never fills it in. The sink must number calls itself.
4. **Only bash announces its start** (`tools/shell.py:671-680`). Schema-rejected calls fire no hook at all (`loop.py:1611-1620`).
5. **A failed `--resume` is silent.** `resume_into` returns False (`chat/resume.py:65-84`) and the hook drops it (`chat/controller.py:183-190`). A one-shot would answer without its context.
6. **Notes can follow a resumed one-shot.** They need two answered turns (`chat/notes.py:46,118`), and resumed turns count. `-p --resume` could therefore spend up to 90 s (`notes.py:219`) and write `.luxe/memory.md`.
7. **`--approve all` is the strictest mode** (ask for bash too, `chat/approval.py:11`). `--mcp-approve all` is the permissive one (`approval.py:20`).

## 1. Event schema: `luxe.turn-stream`, version `1.0`
One UTF-8 JSON object per line. Every event has `v` (major, 1), `seq` (gapless from 1), `ts`, `type`; turn events add `turn`. Minor versions only add fields or types, and consumers ignore unknown ones. This is separate from `~/.luxe/runs/<id>/events.jsonl`, which `run_id` points to.

| Event | Fields | Produced by |
|---|---|---|
| `session.started` | schema, version, luxe build, session_id, resumed_from, ephemeral, repo, project_kind, backend, model, modes (write, bash, web, approve, mcp), mcp_servers (name, up, reason) | after `ctl.start()` (`controller.py:546`) |
| `turn.started` | run_id, slot, model, num_ctx, carried | `turn_prepared(prep)` |
| `step.started` | step, ctx_pressure | `on_progress`, called once per step before the model call (`loop.py:467,1970`) |
| `text.delta` | step, text | `on_token`, coalesced (about 100 ms) |
| `reasoning.progress` | chars, at most 1/s | `on_reasoning` |
| `tool.started` | call, name, command (bash only) | `on_tool_start` |
| `tool.completed` | call, name, args (strings capped at 2,000 chars, flagged), ok, error, duplicate, bytes_out, wall_s | `on_tool` |
| `approval.requested` | request_id, call, tool, body (complete), choices, always_asks | `sink.approve` |
| `approval.resolved` | request_id, decision, reason (`no_channel`, `answered`, `cancelled`, `channel_closed`) | same |
| `notice` | source (`loop`, `session`, `slots`), text | `on_notice`, `sink.print`, `SlotManager.on_status` |
| `turn.completed` | status (`completed`, `failed`, `interrupted`, `refused`), text, error {kind, message, hint}, steps, tool_calls, schema_rejects, files_changed, approvals_refused, tokens, context use, cost_usd, wall_s | `render_outcome`, `refused`, or the new `failed` callback |
| `session.result` | last turn's payload plus session_id, resumable, exit_code | last line, always |
| `protocol.error` | message | bad input line (bidirectional only) |

**Contract rules**
- `turn.completed.text` is authoritative. Joined deltas may differ, because the final text is composed and stripped of leaked reasoning (`turn.py:628-638`).
- No `session.result` line means the run did not finish, whatever came before it.

**Rich output.** Printed renderables become `notice.text`: plain text from an off-screen, colourless, fixed-width Console. No severity is guessed from colour. Only outcome, abort, refusal, approval and backend error are structured, and they come from data (`TurnOutcome`, `AbortReport`), never from `outcome_lines`.

**Deliberately not in the stream**
- Tool result bodies. They are already redacted when `on_tool` fires (`loop.py:1649`, then `:1681`/`:1502`), but only for *known* values, and OCR and image-description text lives there. Opt-in later, capped.
- Reasoning text (the TUI also keeps only a counter, `chat/tui.py:993`), the prompt, system prompt and history.
- Image bytes: `media.sdd` forbids them outside the one look request. Args may still show an image *path*.

Every outgoing string also passes `secrets.redact`. Deltas hold back any tail that is a prefix of a known secret, so a split value cannot slip through.

## 2. CLI surface
**New shared flags** (in `_shared_chat_options`, `launch.py:129`)
- `-p/--print TEXT`; `-p -` reads all of stdin. Plain `-p "x"` never touches stdin, since an inherited open pipe would hang it.
- `--output text|json|stream-json`, default `text`, needs `-p` or `--input-format`. `--input-format stream-json` comes later and excludes `-p`.
- Piping without `-p` keeps today's line REPL unchanged.

**Output modes**
- `text`: final answer only on stdout, everything else on stderr.
- `json`: exactly the `session.result` object.
- `stream-json`: all events.

**Slash text.** If `cmd.is_command(prompt)` is true (pasted paths are already exempt, `chat/commands.py:168`), exit 2 and name the matching flag.

| Need | Flag today |
|---|---|
| web, ctx, limits bundle, MCP mode, refs, guard, backend, models | `--web`, `--ctx`, `--frontier`, `--mcp-approve`, `--ref`, `--guard`, `--backend`, `--*-model` |
| `/write` in chat | **missing**: only `--dev` (adds unrestricted bash) or `luxe code`. Add `--write` |
| `/bash` | **missing** alone. Add `--bash`; usage error unless write is on |
| `/steps`, `/maxtokens`, `/loopguard`, `/reasoning <level>`, `/attach`, `/sys` | missing; defer |
| `/plan`, `/goal`, `/research` | missing; out of v1 |

**Combinations**
- `--resume`: headless calls `resume_into` directly and exits 2 on False. Each run gets a *new* session id, so callers chain the id from the last result.
- `--ephemeral`: luxe writes no file; stdout belongs to the caller. `resumable` is false. `--resume` stays a usage error (`launch.py:395`).
- `--mcp`: a down server is skipped today (`launch.py:647`); it also shows in `session.started`.
- Notes are skipped. Model unload follows `--keep-loaded` as now, so loops should pass it.

| Exit | Meaning |
|---|---|
| 0 | turn completed (check `approvals_refused`) |
| 1 | turn failed: backend error, abort (including max steps), crash |
| 2 | usage, config, no project, bad resume; stdout may be empty for flag errors |
| 3 | repo locked (unchanged, `launch.py:450`); applies to read-only chat in a project too |
| 4 | refused before dispatch: spend cap |
| 5 | consumer gone or stalled |
| 130 / 143 | SIGINT or cancel message / SIGTERM |

**Cancel**
- The first signal sets the cancel token. That lands only at the next token or tool boundary (`controller.py:742-749`), so a long prefill would ignore it.
- A second signal, or 5 s, raises `ChatCancelled` in the main thread. It is a `BaseException`, so the loop does not swallow it (`src/luxe/cancel.py:8`).
- The partial turn is saved by `finalize_turn`, then `turn.completed{interrupted}` and `session.result` are written.
- SIGTERM has no handler in the chat path today, so this is new.

**Turn error.** The existing error record and recovery run first, then `turn.completed{failed}` with the hint.

## 3. Approvals without a human

| Mode | No channel (`-p`) | With channel | Why |
|---|---|---|---|
| `gated` (default) | refuse gated MCP and unrestricted bash, emit both events | ask | same as today's `CannotAsk` (`chat/repl.py:294-304`) |
| `all` | also refuse allowlisted bash | ask for each | allowlist holds `python` and `git` |
| `off` | bash runs unasked; gated MCP still refused | gated MCP asks | explicit flag; `off` never opens the MCP gate (`chat.sdd` Must not) |
| `--mcp-approve off` (default) | refusal stubs, no event | same | unchanged |
| `--mcp-approve ask` | refuse | ask | nobody to ask |
| `--mcp-approve all` | runs, except `always_ask` | same | explicit flag; the invariant holds |
| `always_ask` tools | always refuse | refuse in v1 | a script on the channel would be auto-approval, which `chat.sdd` forbids |

- `--guard` still refuses first in every mode (`turn.py:443`).
- `write_file` and `edit_file` are never prompted (`approval.py:40`), so `luxe code -p` edits files unasked, as piping does today.
- No new flag means "approve everything".

**Bidirectional input** (one JSON object per line)
- `user_message{text}`: one turn at a time; extras queue in order.
- `approval_response{request_id, decision: once|turn|session|no}`
- `cancel`, `end`.

**Channel rules**
- Ids are random and single use. An answer with no open request is a `protocol.error`, never stored, so nobody can pre-approve (the terminal path flushes typed-ahead keys for the same reason, `repl.py:324`).
- A decision the request did not offer counts as no. EOF while waiting means refused, then cancel.
- The stdin reader is a thread; the turn stays on the main thread, and `cancel` signals it with `pthread_kill`.
- A web server would own this process and its pipes, one process per session, because of the process-wide state.

## 4. Where the code goes
**New**
- `chat/events.py`: schema builders, redaction, writer. Imports nothing from the front ends.
- `chat/headless.py`: `HeadlessSink(TurnSink)`, `run_headless(...)`, signals, exit codes.
- Later, `chat/headless_input.py`.

**Changes in `launch.py`**
- Add the flags.
- Claim stdout before the first print: keep a private copy of fd 1 for events, point `sys.stdout` and fd 1 at stderr. This fixes surprise 1 without touching the loop.
- Choose headless instead of `_pick_front_end` (`:328`). Turn the `SystemExit` 2 and 3 paths into a `session.result`.

**Additive changes in `controller.py`**
- `contain` returns None for interrupt, backend error and crash alike (`:647-655`). Have `contain` and the two `report_*` methods call an optional `sink.failed(kind, text, hint)` through `getattr`, so existing sinks are unaffected.
- `shutdown(..., notes=True)` gains a switch for headless.

**Do not touch:** `agents/`, `backend.py`, `tools/`, `maintain.py`, `benchmarks/`, `turn.py`, `approval.py` decisions, `tui.py`, `LineSink`.

**Shared behaviour hidden in front ends**
- Draining `/plan`, `/research` and `/goal` flags is duplicated in `repl.py:207-227` and `tui.py:805-812`.
- The message queue is TUI-only (`tui.py:356,577-597`); the input channel needs its own.
- Status update happens inside `outcome_lines` (`controller.py:838`). Headless must call `apply_turn_status` itself.
- `model_origin_notice` also sets state at startup (`controller.py:299`), so headless must call it.
- `LineSink` resets the cancel token in `turn_prepared` (`repl.py:343`), losing a cancel during setup. Headless resets only before the turn.
- `choose` defaults to `s`, which *saves* a plan (`chat/supervisor.py:445`). Headless must answer `d`.

## 5. Slices, in order

| # | Slice, files | Interface | Proof | Model |
|---|---|---|---|---|
| 1 | Schema and writer: `chat/events.py` | `EventWriter(fd, mode).emit(type, **fields)`, `.broken`; never raises | each event shape; split-secret deltas; closed pipe; stalled pipe; concurrent emits keep `seq` gapless | strongest (redaction, pipe) |
| 2 | Controller seam: `controller.py` | `sink.failed(...)`, `shutdown(notes=)` | existing chat tests unchanged; three failure kinds told apart | mid-tier |
| 3 | Sink and runner: `chat/headless.py` | `run_headless(cfg, repo, languages, *, flags, prompt, writer) -> int` | golden stream (below); refused approval; abort, crash and spend cap each give the right status and code | strongest |
| 4 | CLI and stdout claim: `launch.py` | flags of section 2 | subprocess tests: every stdout line parses with `LUXE_TOKEN_LOG_INTERVAL=1`; exits 2 and 3; open stdin does not hang; piped REPL test still passes | strongest for the claim, mid-tier for flags |
| 5 | Cancel: `headless.py` | signal handling | SIGINT and SIGTERM during silent prefill, during bash, and twice; partial transcript saved | strongest |
| 6 | `--write`, `--bash`: `launch.py`, `StartupFlags` | flags | same tool surface as `/write` and `/bash` | mid-tier |
| 7 | Docs and contract: `chat.sdd`, README, OUTAGE | "one controller, three renderers" | sdd checks | mid-tier |
| 8 | Input channel: `headless_input.py` | section 3 | stale, duplicate and early answers; EOF mid-request; cancel; two queued turns | strongest |

- **Golden stream:** a scripted fake backend runs text, one bash call, one refused approval, then the answer. Normalise `ts`, ids and timings, and compare with `tests/golden/`. Also assert that a planted secret and planted image base64 never appear.
- **Bench untouched:** `tests/test_golden_request.py` passes with no regeneration. A new test checks that importing `luxe.maintain` does not load `chat.headless` or `chat.events`, and that maintain's `run_single` call gets no hooks. The diff shows no change under `agents/`, `backend.py` or `tools/`.

## 6. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Partial output lost on a crash | write each line whole and unbuffered; the transcript stays the durable record (except ephemeral) |
| Consumer closes the pipe | writer marks itself broken and sets cancel, never raises; exit 5 |
| Consumer stops reading | `poll` plus writes of at most `PIPE_BUF`, 30 s limit, then as above. Stays below the 120 s decode stall limit (`backend.py:842`) |
| Secrets in events | no result bodies, `redact` on every string, held-back delta tails. Unknown secrets in args or prose can still appear: document it |
| Image content in events | bodies excluded; golden test plants base64 |
| Stream claims success wrongly | `completed` only if there is a result, no interrupt, no crash and no abort; refused approvals counted; `session.result` always last |
| Token and tool events out of order | hooks run on the turn thread; one lock assigns `seq`; flush pending deltas before any other event |
| Schema drift | golden file, version constant, and a test that fails if a field is removed without a major bump |

## 7. Decisions for the owner
1. Exit code when the turn completed but approvals were refused? **Recommend 0 plus the count; scripts can check it.**
2. May a stream client ever answer `always_ask` tools? **Recommend no until the web client authenticates a person.**
3. Tool result bodies for the web client? **Recommend a later opt-in flag, redacted and capped.**
4. Should one-shots keep the model loaded by default? **Recommend no: keep today's unload and document `--keep-loaded`.**
5. Should session notes be skipped for one-shots? **Recommend yes.**
6. Retire the `printf … | luxe chat` recipe? **Recommend keeping it, since it is the only way to script slash commands, and pointing agents to `-p`.**
