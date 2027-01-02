# Server memory, idle unload and unload safety: design

Status (2027-01-01): slices 1 to 8 built. Not built: the `--idle-unload` flag on `luxe webui` and its start check (the rule is written, `cmd_idle.apply_idle_default`, but nothing calls it), and the change to `luxe maintain`, git command and smoke teardown (decision 3: approved by the owner as its own change). See "As built" at the end.

Design of 2027-01-01 for running `luxe webui` always on. The owner asked for lazy load, a 30-minute idle unload with an override and an `/idle` switch, and a memory check, built before the service gets a name. Section 9 lists the open decisions with recommendations. oMLX paths are relative to its installed package (0.8.9); luxe paths to the repo root.

I read the installed oMLX 0.8.9, its logs and settings (key names and memory/idle values only), and the luxe code. Nothing was loaded, unloaded, generated or changed. oMLX paths are relative to its package.

**Main result:** oMLX already unloads idle models itself. The setting is 1800 s, has been in that settings file since at least June, and fired in the log on 12-30 and 12-31. The real hazard is luxe's own unload calls, which **abort running requests**.

## 1. Facts about oMLX, and who owns the idle unload

**Idle unload**
- `idle_timeout.idle_timeout_seconds` is the global value (`settings.py:664`). A per-model `ttl_seconds` overrides it (`model_settings.py:546`).
- `check_ttl_expirations` (`engine_pool.py:5275-5339`) runs under the pool lock. It skips loading, pinned, leased and active models, and refreshes `last_access` on active ones, so it cannot cut a request.
- The clock is refreshed by model acquire, load and release (`engine_pool.py:418, 3159, 3419`). I found no status route that touches it.
- It can be changed live: admin `GET/POST /admin/api/global-settings` (`admin/routes.py:5087, 5514`). The value has a 60 s minimum, null or 0 disables it (`:982-997`), it applies at once (`:6701-6707`), and it is **persisted** (`:6956`).

**What each endpoint returns**

| Endpoint | Key | Useful fields |
|---|---|---|
| `/health` (`server.py:3589`) | none | `final_ceiling`, `current_model_memory`, `loaded_count`, `pid`; 503 while preloading |
| `/api/status` (`server.py:3639-3715`) | Bearer | `active_requests`, `waiting_requests`, `loaded_models`, `models_loading` (server-wide) |
| `/v1/models/status` (`server.py:4209`, `engine_pool.py:5200-5250`) | Bearer (401 without) | per model: `loaded`, `is_loading`, `resident_estimated_size`, `actual_size`, `last_access`, `pinned`, `max_context_window`; also `load_seconds_per_gb_estimate` |
| `/admin/api/stats` (`admin/routes.py:7712`, fields near 8060-8110) | admin cookie | per model: active and waiting requests, `idle_seconds`, `ttl_remaining_seconds` |

No endpoint says **who** is using a model. Pending unload is not in the status fields either.

**Unload with active requests**
- The public route uses the default `abort_active=True` (`server.py:4294`, `engine_pool.py:2866-2910`). It aborts active requests, returns **202**, and rejects new work until drained.
- The 409 is raised at `engine_pool.py:3075`. It clears when the drain finishes.
- Today's 409 was luxe's own doing: unload queued at 20:49:20.550, request refused at .915, unload began at .924.
- The log shows "Aborted 1 requests … being unloaded" four times across 12-31 and 01-01. On this version the cut request gets an error, not the permanent hang the project note describes.

**Memory ceiling**
- `final_ceiling` is min(static, dynamic free memory, Metal cap), and 0 means the guard is off (`process_memory_enforcer.py:820-841`). It therefore moves with the host's free memory.
- A load first evicts least-recently-used models that are neither pinned nor active (`engine_pool.py:3521-3544`). It is refused only above the ceiling, with **507** (`:3361, 3374`; `server.py:1645-1648`).

**Load and concurrency**
- An explicit blocking load exists: `POST /v1/models/{id}/load` (`server.py:4308`). First request also loads.
- `scheduler.max_concurrent_requests` is 8. The waiting queue is capped at 32, then 503 (`scheduler.py:12303-12330`).

**Recommendation: oMLX owns the only idle timer. luxe adds none.**
- The `luxe webui` process loses: it cannot see benchmark or terminal use without polling, and its only unload call aborts requests. A check-then-unload always leaves a race.
- Each session loses: there are N timers, none of which sees the others.
- "Is something else using it?" cannot be known by identity, only by activity. oMLX checks that atomically. A benchmark that pauses over 30 minutes pays one reload (3-6 s in today's log).

## 2. Idle unload design

- **Timer owner:** the oMLX server. **Activity:** any request to that model from any client. Open tabs and status reads do not count.
- **Override:** `luxe webui --idle-unload MINUTES|off`, then site key `webui: {idle_unload_minutes: N}`, then the default. The flag wins.
- **Default rule at service start:** with no override, a non-null server value is kept and printed. A null value is set to 30 minutes.
- **`/idle` scope is the server**, because the setting is global and persisted. The output must say so.
  - `/idle` shows the value, the time left and any per-model override.
  - `/idle on` sets 30 minutes, `/idle <minutes>` sets that value, `/idle off` disables it.
  - In a web tab it is show-only, so a visitor cannot disable it for the house.
- **What the user sees:** nothing at unload time, since luxe does not poll. On the next message: `loading <model> (~29 GB, estimated ~N s)`.
  - N is size × `load_seconds_per_gb_estimate`, used only with at least 2 observations. Otherwise print "load time not measured yet".
- **Failure paths:**
  - Server reachable but the setting cannot be read or applied: `luxe webui` exits 1 with the reason.
  - Server down at start (boot order): the service starts with a warning and retries the check when a tab opens. Until confirmed, each tab shows `idle unload: NOT CONFIRMED`.
  - Someone ran `/idle off` elsewhere: tabs show `idle unload: OFF`. luxe does not silently reset it until the service restarts.
  - Request arrives during an unload: section 6.

## 3. Lazy load

**Confirmed from the code: opening a session loads nothing.**
- `SlotManager.__init__` only assumes residency (`chat/slots.py:110-113`).
- The startup notice reads `/v1/models/status` (`chat/controller.py:299-321`, called at `chat/tui.py:451`). Health checks use `/v1/models` (`backend.py:1434-1456`).
- Loading starts in the turn: `backend_for` (`chat/turn.py:234`), then the first completion.

**What must change**
1. **First message evicts others.** On loopback, `backend_for` unloads every other model (`slots.py:695-699`), and so does a swap (`:732`). One web message would abort a benchmark's running request on a different model.
2. **Closing a tab can reload the model.** Exit notes call `backend_for` and generate (`chat/notes.py:156, 229-236`) when a project is attached and there are 2 or more answered turns. Web tabs should call `shutdown(notes=False)` at `tui.py:1048`.
3. **Residency is believed, not checked.** After an idle unload `_resident` is stale (`slots.py:701-703`), so the preflight must run before that early return on every turn.

## 4. Memory check

**Inputs**

| Number | Source | Kind |
|---|---|---|
| Ceiling, committed model memory | backend's `/health` | measured by the server |
| Weights | `resident_estimated_size` from `/v1/models/status` | server estimate (29.18 GB for the main; 27.4 GB actual) |
| KV per token | new profile map `kv_bytes_per_token` in `configs/chat.yaml` | configured |
| Window | session `num_ctx`, capped by `max_context_window` | configured |

- Do not use `actual_size` for the estimate. Today's log shows 5.81 GB for the champion when it loaded right after an eviction.
- Glimmer's KV figure is corroborated: oMLX logs 832 KB per 64 tokens, which is 13 KB per token. Qwen is about 80 KiB per token (`chat/session.py:126-131`).
- Example: 29.2 + 3.3 (256K window) = about 32.5 GB estimated, against a ceiling of about 92.4 GB.

**Where it runs:** a `server memory` line in `run_doctor` (`chat/doctor.py:375`, which `luxe ready` shares through `cli/kit.py:294`); a startup notice; and the gate in `SlotManager.backend_for` before a load. It always reads the active backend, never local RAM.

**Policy**

| Case | Web tab | Terminal |
|---|---|---|
| Already loaded | proceed | proceed |
| Weights fit, full window does not | warn, proceed | warn, proceed |
| Weights alone exceed the ceiling | refuse with both numbers | refuse |
| Fits only by evicting another model | refuse, name the model and its idle time | wait up to 60 s for it to go quiet, then refuse |
| Ceiling 0, missing field, or `/health` unreadable | say so, proceed; a server 507 is the backstop | same |
| Non-oMLX backend | skip, say "not reported by this engine" | same |

Wording for no number: `server memory: not reported (guard off or field missing); fit NOT checked`.

## 5. Unload safety

**No cross-process registry.** It would miss other machines and go stale on a crash. The server's `active_requests` and `last_access` cover every client.

**Two policies on `SlotManager`**
- **`server` (web tabs):** never sends an unload at first use, swap, exit or `/unload`. oMLX eviction and the idle timer do the work. Selected by the existing `_served_by_textual()` (`chat/launch.py:43`).
- **`owner` (terminal):** every unload goes through one helper, `release_model(id, reason)`. It unloads only if all of these hold:
  - this session loaded the model (loopback included, which changes `slots.py:766-767`);
  - active and waiting requests are both 0;
  - `last_access` is not newer than this session's own last request, with ages taken from the response `Date` header to avoid clock skew.
  - If any state is unreadable, it does not unload, and prints why.

**Terminal first use and swap** keep single residency, but evict only a model idle for at least 120 s with no active requests. This amends the chat.sdd policy near lines 468-476.

**`/unload`** (`chat/cmd_models.py:590-606`): in a web tab it is refused, with the idle time left. In a terminal it refuses while requests run or another client used the model in the last 2 minutes. `/unload --force` overrides, and says it aborts N requests.

**Residual risks**
- A request landing between the check and the unload is still aborted. oMLX exposes no "unload if idle" route.
- `luxe maintain` (`maintain.py:945-957`), the git commands (`cli/_common.py:111-131`) and smoke (`cli/kit.py:257-264`) still unload everything on loopback. Web tabs must survive that (section 6).

## 6. 409 and concurrency

**Retry rule:** today any 4xx except 429 fails at once (`backend.py:521-525`).
- Add an opt-in `Backend(unload_wait_s=0)`. Only chat passes 60, so maintain behaviour is unchanged.
- It matches a 409 containing "unload is pending" or "being unloaded". It retries every 1 s, outside the 3-attempt budget, and shows `server is unloading <model>; waiting (Ns of 60)`.
- On expiry the turn fails with the server's text and a `/retry` hint.
- An abort arriving inside a stream (`_stream_error`, `backend.py:1409`) is retried only if no output was shown. After output, the turn fails, matching the existing `-after-output` rule.
- `looks_stale` (`repair.py:58-72`) does not match this 409, so self-repair will not restart the server over it.

**Concurrency evidence on 0.8.9 is better than the June result.** The logs hold 51 pairs that overlapped by more than 1 s with both prompts over 2,000 tokens, and both completed: 42 on the same model, 9 on different models. This counts only survivors, and the prompts I saw were about 4-6K, so large simultaneous prefills remain untested.

**Probe.** The archived `scripts/_archive/probe_omlx_concurrency.py` is unsuitable: its prompts are identical, so the prefix cache hides prefill, and `Backend` retries hide killed connections. Run this on the host with nothing else using the server. I have not run it.

```
curl -s http://127.0.0.1:8000/health      # note pid
OMLX_API_KEY=... uv run python - <<'E'
import os,uuid,httpx
from concurrent.futures import ThreadPoolExecutor as P
def go(i):
    t=f"{uuid.uuid4()}\n"+"".join(f"line {n}: value {n*7919%10007}\n" for n in range(2500))
    try:
        r=httpx.post("http://127.0.0.1:8000/v1/chat/completions",timeout=900,
          headers={"Authorization":"Bearer "+os.environ["OMLX_API_KEY"]},
          json={"model":"Muse-Glimmer-1.5-30B-6bit","max_tokens":512,"temperature":0,
                "messages":[{"role":"user","content":t+"Summarise the pattern."}]})
        return r.status_code,r.json().get("usage"),r.elapsed.total_seconds()
    except Exception as e: return "FAIL",repr(e)
for c in (1,2,2,2,4):
    with P(c) as p: print(c,list(p.map(go,range(c))))
E
curl -s http://127.0.0.1:8000/health      # pid must match
```

- **Pass:** every row is 200 with non-zero completion tokens, each prompt is at least 20K tokens, the `pid` is unchanged, and the server log has no abort or memory error in that window.
- **Fail at 2:** allow one turn at a time through a host-wide file lock with a visible "waiting for another session". **Fail only at 4:** cap at 2.

## 7. Slices for builders, in order

| # | Slice | Files and interface | Proof | Model |
|---|---|---|---|---|
| 1 | Server state reader | new `chat/serverstate.py`: `read_state(backend, timeout_s=4) -> ServerState`, every field optional | fake server: full, missing fields, 401, 503, hang | mid |
| 2 | Fit check | `fit(state, model, window, kv) -> Fit` (pure); `kv_bytes_per_token` in `config.py`, `chat.yaml` | table tests for each policy row | mid |
| 3 | Unload safety | `slots.py`: `unload_policy`, `release_model`; `/unload`; `controller.shutdown`; `tui.py:1048`; `launch.py` | two managers on one fake server: closing A never unloads under B; web policy sends zero unload POSTs | **strongest** |
| 4 | 409 wait | `backend.py` `unload_wait_s`; passed from `slots._build_backend` | fake clock; default 0 gives today's result; `tests/test_golden_request.py` | **strongest** |
| 5 | Load gate | `backend_for` preflight before the residency return; loading notice | opening a tab sends no completion, load or unload; stale residency detected | **strongest** |
| 6 | Doctor and startup line | `doctor.py`, startup notice | `/doctor` and `ready` agree; "not reported" text | mid |
| 7 | Idle setting | `OmlxAdmin.idle_timeout()/set_idle_timeout()` in `modelstore.py`; `/idle`; `--idle-unload`; site key (`sitefile.py:54`) | fake admin: null, set, refused, down then up; web tab is show-only | mid |
| 8 | Docs | `chat.sdd`, README, CLAUDE.md, correct the substrate note | review | mid |

Slices 3-5 share `slots.py`, so run them one after another. The owner's probe can run any time, and its result decides whether a turn lock is added before the service is named.

## 8. Risks and Mitigations

| Risk | Mitigation |
|---|---|
| An oMLX upgrade changes the idle setting or its fields | service start reads the value back and fails loudly; doctor shows it |
| Maintain or git commands abort a web user's turn | 409 wait; visible failure after output; decision 3 |
| Web chat slows a running benchmark (shared GPU) | not solved by memory checks; decision 4 |
| `/idle off` persists and is forgotten | shown in every tab and in `ready`; reapplied at service restart |
| Memory changes between check and load | server 507 remains the final gate |
| KV figure wrong for a new model | no figure means "window not estimated", never a guess |
| Tab closed during a long prefill keeps running until the first token (`tui.py:669-684`) | accept; the request counts as active |
| The page has no login and offers `/write` and `/bash` (`cli/webui.py:120-123`) | settle before naming it on the network; decision 5 |

## 9. Open decisions for the owner

1. **Use oMLX's timer instead of one in luxe?** Yes: it already works and cannot cut a request.
2. **May web tabs change `/idle`?** No, show-only; change it from a terminal or the service flag.
3. **Should maintain, git and smoke teardown stop unloading everything on that host?** Yes, as a separate change, since it touches the maintain path's teardown.
4. **May household chat run during a benchmark?** Stop `luxe webui` during timed runs for now.
5. **Should household tabs have `/write`, `/bash`, `/pull`, `/repair` and `/backend`?** No; add a restricted web mode before the service gets a name.
6. **Refuse or evict when a web tab needs room another model holds?** Refuse; the idle timer frees it within 30 minutes of last use.

**Stale notes found:** the substrate note's "no idle unload" is wrong for this host. Its wired cap of 98304 is also out of date: the host reports 120000.

## As built

Where the code differs from the text above, the code is right.

- A terminal turn waits up to 130 s (idle 120 s plus 10), not 60. Calls outside a turn (`/init`, exit notes) do not wait.
- The wait evicts a model that only this session used without waiting 120 s.
- `release_model` requires "this session loaded it" at exit only. First use and a swap require 120 s idle; `/unload` and a load that needs room also accept a model this session used last.
- A session that joins a loaded model never unloads it at exit.
- An engine that does not report memory is silent, not "not reported by this engine".
- `/unload` in a web tab is refused without the idle time left.
- `/idle` does not show the time left. It shows per-model `ttl_seconds` from `/admin/api/models`; the global-settings answer has none.
- The POST body is flat (`idle_timeout_seconds`); the GET answer nests it under `idle_timeout`.
- The doctor shows the idle value as its own `idle unload` row, read with one GET and the Bearer key.
- The site key `webui: {idle_unload_minutes: N}` is read and shown by `luxe site`; the web UI does not use it yet, so none of section 2's service-start failure paths exist yet.
- The startup notice and the doctor read the active backend; nothing shows `NOT CONFIRMED` in a tab yet.
