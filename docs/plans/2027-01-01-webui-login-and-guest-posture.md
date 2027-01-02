# Design: security-key login and guest posture for `luxe webui`

Note of 2027-01-01: the default login is now a code made in the host's terminal (`luxe webui grant`), for a request made in the browser. The WebAuthn login described here remains, behind `--login key|both`. The rules as built are in `src/luxe/webui/webui.sdd`.

Status: design of 2027-01-01; slices 3 to 8 (verifier, credential store, sessions, gate, login and enrollment, `keys` commands) are built on `feat/webui-login`, and `src/luxe/webui/webui.sdd` has the rules as built. Added since: credential roles (`owner` for a device enrolled with `--owner`, otherwise `guest`). Step-up is not built. Decided by the owner: the login lives in `luxe webui`; a hardware security key first, device passkeys by a controlled enrollment; one touch lasts 12 hours; a browser on the host itself stays open; web sessions are fixed read-only, step-up later. Section 11 lists the open decisions with recommendations.

Paths are relative to the repo root. `TS/` is `.venv/lib/python3.11/site-packages/textual_serve/`. `REF/` is a private reference implementation of the same ceremony by the owner, not in this repo; its line numbers are kept for the port.

**Five findings that shape the design**
- **Blocking `/write` is not enough.** Choosing "execute" after `/plan` sets `session.write_enabled = True` directly (`src/luxe/chat/supervisor.py:458-461`). The posture must be enforced where tools are built.
- **`/attach` reads any file the account can read** (`src/luxe/chat/cmd_agentic.py:117-122`). `/export <path>` writes anywhere (`src/luxe/chat/inspection.py:127-131`).
- **`/memory edit` starts `$EDITOR` on the host** (`src/luxe/chat/cmd_project.py:167-187`).
- **Closing one tab can unload everyone's model.** On a non-shared endpoint, session end calls `unload_all_loaded()` (`src/luxe/chat/controller.py:609-612`, `src/luxe/chat/slots.py:767`).
- **textual-serve logs tracebacks with local variables** (`TS/server.py:120-125`, used at 347). Those could include requests and cookies.

## 1. Threat model and trust boundaries

| Who | Can reach | Stopped by | Not stopped |
|---|---|---|---|
| Anyone who reaches the public URL | Login page, challenge endpoint, opaque credential ids | Session gate on every other path | Seeing that the service exists; load within the limits |
| Logged-in household member (not trusted with the host) | Guest chat | Fixed posture, section 5 | Model time; what the model says |
| A member with a tampered browser | As above, plus one owner touch | Each challenge is bound to one action; enrollment also needs a host-side window | A touch meant for something else (a key has no screen) |
| Another website | Nothing | Origin check, SameSite=Strict, CSP | - |
| Local process or SSH port-forward on the host | The open local port, full posture | Nothing, as today | Accepted, see section 2 |
| Host account or root | Everything | Nothing | Can add a key or read memory |

The guest posture is enforced **inside a process running as the owner's account**. It is not an OS sandbox, so a bug in an allowed tool runs with the owner's rights. A stolen cookie works until the session ends.

## 2. Listeners and request gating

**Decision: two listeners in one process, both on 127.0.0.1.** With one listener, "no forwarding header" would have to mean "local". A proxy with default settings can look exactly like that, so it fails open.

**Local port** (`--port`, 8766): full posture, no login. Refuse with 403 unless all of these hold:
- Exactly one Host header, equal to `127.0.0.1:<port>` or `localhost:<port>`.
- No `Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `Via`, `CF-*` or `Tailscale-*` header.
- `/ws` also passes `_guard_origin`, unchanged (`src/luxe/cli/webui.py:59-79`).

**Gated port** (`--gated-port`, 8767): exists only with `--public-url`.
- Exactly one Host header, equal to the public host (421 otherwise). `X-Forwarded-Proto`, if present, must be `https`.
- **Default deny by middleware.** Without a session only `/login`, its two static files, `/auth/*` and `/healthz` answer. `/` redirects to `/login`; everything else is 401. Per-route wrapping would miss `/static` and `/download` (`TS/server.py:145-150`).
- `/ws` needs a session and an Origin equal to the public origin. A missing Origin is refused here; today's guard allows it (`webui.py:74-75`).
- POST needs the exact Origin, `application/json`, an `X-Luxe-Webui: 1` header, at most 16 KB and bounded nesting (after `REF/server.py:809-841`).
- `/download` is off: its keys are global to the server, not tied to a user (`TS/download_manager.py:91`).

If either port cannot bind, exit 1. Never run with only one.

**Residual bypasses**
- **SSH port-forward or local process:** indistinguishable from a local browser. Acceptable where SSH means a shell as that user. Not acceptable with forward-only SSH accounts or untrusted local users; `--no-local` closes the port.
- **Proxy pointed at the local port with Host rewritten and no forwarding headers:** a browser is stopped by its public Origin, but a hand-made client is not. `luxe webui check` fetches `<public-url>/healthz` and fails loudly if the local listener answers.

**Breaking change:** the README's current recipe proxies to 8766 (`README.md:285-304`). It will get 403 until it points at 8767.

## 3. Sessions and cookies

The reference has no sessions (each touch approves one action), so this part is new.
- **Cookie:** `__Host-luxe`, 32 random bytes, `Secure; HttpOnly; SameSite=Strict; Path=/`, no Max-Age. The server stores only its SHA-256.
- **Fixation:** a new token at every login; an unknown token is never adopted.
- **Server record (memory only):** credential id, kind, created, expires, open websockets. A restart logs everyone out. Deleting the record is the revocation, so no separate list is needed.
- **12 hours** by wall clock or monotonic clock, whichever ends first, because the monotonic clock can stop while a Mac sleeps.
- **"Ends when the browser closes" is only partly true.** Browsers that restore tabs also restore session cookies. So the server also ends a session after 2 h with no open websocket (decision B).
- **Closing live sockets:** a 5 s check ends sessions that expired or whose credential is gone. It closes the websocket with code 4401, then ends the child.
- **Hung children:** `stop()` waits forever for the child (`TS/app_service.py:187-196`). Our subclass starts it in its own process group, waits 5 s, then kills the group.
- **Strict cookies and links:** the first click from another site arrives without the cookie. The login page asks `/auth/state` and moves on if a session exists.
- **Limits:** outstanding challenges and failures are bounded per forwarded address, with a global cap. That address is used for limits and logs only, never for access. There is no lockout, or a stranger could lock the owner out.
- **Children:** at most 6 in total and 3 per login.
- **Audit:** `<luxe_home>/webui/audit.jsonl` records logins, refusals, enrollments and revocations; never chat text.

## 4. Enrollment and credentials

**Verifier:** port `REF/src/webauthn.py`. It uses only the standard library and supports **ES256 (P-256) with attestation "none"** (lines 231-249).
- Works with YubiKeys and with Apple and Android passkeys.
- Excludes RS256-only authenticators (many Windows Hello setups), EdDSA-only keys, and any authenticator that returns self-attestation anyway. All are refused with a message.
- `cryptography` is in `uv.lock:481` only through `mcp` → `pyjwt[crypto]` (1252, 2321). It is not needed and I do not propose declaring it.
- **Two additions:** return the flags byte, and check user verification (UV) and backup-eligible (BE). Today only touch is checked (209).

**Every enrollment needs a window opened on the host.** `luxe webui keys add` prints a one-time code and waits. It closes the window on success, timeout (10 min), Ctrl-C or 5 wrong codes. The reference's operator writes an expiry file by hand and removes it afterwards (`REF/server.py:373-384`). Here one window enrolls one key.

| Case | Command | Ceremony |
|---|---|---|
| First key | `keys add --label L` | Code, then touch the new key |
| Another key | the same | Code, touch an enrolled **hardware** key, then the new key |
| Phone or laptop passkey | `keys add --device --label L` | Code, hardware key touch, then create with UV required |
| Only key lost | `keys add --recover --label L` | Code only, with a loud notice; host access is the authority |

- The hardware touch yields a single-use grant (2 min) bound to that window, label and kind.
- **Why the window is also needed for later keys:** a tampered browser could otherwise turn a "login" touch into enrolling its own phone.
- The hardware key must work in the browser doing the enrollment: NFC or USB-C on the phone, or a laptop that creates the phone passkey by QR code.
- **What can be verified:** without attestation, "hardware" is self-reported. Refuse BE=1 and the transports `internal` and `hybrid`. Asking for "cross-platform" alone is not enough, because a phone by QR code also counts. The real control is the owner's presence.
- Device passkeys can log in (UV required) but never authorize enrollment or step-up.
- **Login has two buttons**, "security key" (touch only) and "this device", so a key with a PIN is not asked for it.

**File:** `<luxe_home>/webui/credentials.json`, folder 0700, file 0600. Each entry holds id, x, y, counter, label, kind, rp_id, enrolled_at and clone_warning_at.
- **Writes:** unique temp file, fsync (`F_FULLFSYNC` on macOS), `os.replace`, folder fsync (after `REF/server.py:131-145`).
- **Lock:** a `flock` covers each read-change-write. The server saves counters while the CLI revokes; without it, a counter save could bring back a revoked key.
- A damaged file, or one others can write, stops the start (as at 227-229).
- **Counter did not rise:** refuse, log, mark the key in `keys list`. Do not revoke automatically, or someone with a copy could lock the owner out. Passkeys that always report 0 get no clone detection.
- The counter is saved **before** the session is issued; if the save fails, login fails.

**CLI:** `luxe webui keys add|list|revoke <id>`, `luxe webui logout-all`, `luxe webui check`. `webui` is a plain command with free trailing arguments (`webui.py:90`). Set `allow_interspersed_args=False` and dispatch on the first word, so `luxe webui -- --ephemeral` still works.

## 5. Guest posture

**File reach today with no project**
- The root is the server's working directory. The child gets no `--repo` unless one is given (`webui.py:53-54`), and `.` resolves to that folder (`launch.py:493-495`).
- `read_file` and `list_dir` cannot leave the root, symlinks included (`src/luxe/tools/fs.py:304-309`).
- `read_file` has **no dotfile rule** (557-600). Started from the home folder, it can read `.luxe/secrets.env` and `.ssh/`. Redaction (`agents.sdd:553`) is for known secrets, not a substitute for confinement.
- Without ripgrep, the fallback `grep` opens symlinked files and can follow one out of the root (939-950).

**Mechanism:** a new `--guest` flag in the shared option list (`launch.py:144`), set by the server in the child's command line. No in-session command can change it. It is refused with `luxe code`, `--write`, `--bash`, `--dev`, `--mcp`, `--resume`, `--ref` and `--repo`. It forces `--ephemeral`, `--keep-loaded`, and an empty private folder as root.

| Layer | Where |
|---|---|
| Flag conflicts, forced options | beside `_check_mcp_only`, `launch.py:471` and 560 |
| **Command allowlist**; new commands are refused by default | `commands.py:218`, before the handler runs |
| **Tool allowlist**, the real barrier: native tools `[]`, extras filtered last | `turn.py:252` and just before `guard.wrap` at 445 |
| `write_on` and `dev_bash` forced off | `turn.py:231-241` |
| `/plan` never offers "execute" and cannot set write | `supervisor.py:441` and 458 |
| No site notes, MCP names, tunnel hint or "run /write" hint in the prompt | `session.py:555-565`, 609-626 |

**Commands**

| Command | Guest | Why |
|---|---|---|
| `/help` (filtered), `/tools`, `/retry`, `/clear`, `/quit`, `/full`, `/verbose`, `/reasoning`, `/terse`, `/compact`, `/sys`, `/theme` | Allowed | This session only |
| `/project` | Allowed, by **name** from a list | See below |
| `/research` | Only if the operator enabled web | Budgeted |
| `/write`, `/bash`, `/goal`, `/plan`, `/init`, `/note`, `/memory` | Refused | Write or run things |
| `/web`, `/mcp` | Refused | Web is fixed at startup; MCP reaches other systems |
| `/attach`, `/export`, `/copy` | Refused | Any-path read; any-path write; `/copy` uses the **host's** clipboard (`cmd_transcript.py:165`) |
| `/resume`, `/ephemeral` | Refused | `/resume` lists every session on the host (`resume.py:21-30`); `/ephemeral off` starts recording |
| `/model`, `/backend`, `/pull`, `/unload`, `/drafter`, `/use`, `/repair`, `/ctx`, `/steps`, `/maxtokens`, `/loopguard`, `/frontier` | Refused | Shared RAM, spending, other users |
| `/status`, `/usage`, `/doctor`, `/net`, `/planeproxy`, `/claude`, `/outage`, `/debug`, `/diff` | Refused | Facts about the host |
| `/index`, `/gitaudit`, `/gitchange`, `/compare` | Refused | Heavy; take paths or URLs |

Aliases follow their handler, as `commands.py:218` already does. `--dev` is a flag, not a command, and is refused. Textual's command palette is switched off.

**Tools**

| Tool | Guest |
|---|---|
| `update_ledger` | Allowed; kept in memory when ephemeral (`chat.sdd:1305`) |
| `ref_list`, `ref_read`, `ref_grep` | Allowed once a project is open |
| `web_fetch`, `web_search`, `web_answer` | Only with `--guest-web`; private addresses are refused (`web/fetch.py:285-290`). Strip `LUXE_WEB_ALLOW_PRIVATE` from the child |
| `web_page`, `web_capture`, `web_download` | Refused: browser actions, external program, saves files |
| `net_probe`, `planeproxy_diag`, `claude_code_diag` (`turn.py:300-322`) | Refused: LAN probing and host facts |
| Native file, git, analysis, shell, media and MCP tools | Refused |

**Projects.** A `web_projects:` map (name → folder) in the private site file. Opening one attaches it through the existing read-only `--ref` mechanism, **not** as a real project.
- `refs.py` already refuses dotfiles and symlink escapes (61-67).
- It takes no repo lock, so several people and the owner can use one folder. A real project locks (`launch.py:644-664`).
- The cost is no index search, and no PDFs or photos.
- Files such as `secrets.txt` without a leading dot stay readable, so the owner must choose the folders carefully.

**Records.** Ephemeral means no transcripts, and with `/resume` refused one guest cannot see another's chat. A phone that sleeps loses its chat in about 20 s (`README.md:306-307`). The child's stderr goes to the server's output (`TS/app_service.py:275-278`), and the model server may keep its own logs.

## 6. Step-up (later slice, interface only)

1. **Child to server:** the child sends a meta packet `{"type":"luxe_step_up","power":"write","project":NAME}`. textual-serve only warns on unknown types (`TS/app_service.py:333-336`); our `on_meta` override handles it.
2. **Server to page:** textual-serve's script ignores unknown messages, so the page opens its own event stream, `/auth/events/<tab>`. The tab id goes in the websocket **path** (`/ws/<tab>`), because the script appends `?width=` to the URL.
3. **Page:** our template shows a dialog above the terminal naming the power and project. A button click calls `navigator.credentials.get()`, then posts to `/auth/step-up`.
4. **Server to child:** `send_meta({"type":"luxe_grant","power","project","ttl_s":900})`. A browser cannot forge this: its input is always wrapped as data packets (`TS/server.py:295-298`, `TS/app_service.py:130`).
5. Receiving it needs a small `WebDriver` subclass. `launch.py:45` compares the driver name exactly and must learn the new one.

**Unlocks:** `/write` on one listed project for 15 minutes, as a real project with its lock.

**Main risks**
- A tampered guest browser can present a step-up as a login. Offer step-up only on devices the owner controls.
- `/bash` is the whole host account. Do not offer it until sessions run under a separate OS account.

## 7. The reverse proxy, and the public URL

**The proxy must:**
1. Terminate TLS with a certificate browsers trust, and redirect plain HTTP.
2. Forward to `http://127.0.0.1:<gated-port>`, **never** the local port.
3. Pass the original Host, Origin and Cookie unchanged.
4. Support HTTP/1.1 websocket upgrade on `/ws`.
5. Keep idle connections over 60 s (the server pings every 15 s, `TS/server.py:321`), without buffering or caching.
6. Set, not append, `X-Forwarded-For` and `X-Forwarded-Proto: https`.
7. Serve at the root of the host name, with no path prefix.

**Startup checks (exit 2):** `--public-url` must be `https`, with a dotted DNS name rather than an IP address, and no path, query or login part. Today `http` is accepted (`webui.py:45`). The relying-party id is exactly that host name and the origin adds any port. There is no separate option to get wrong.

Changing the host name makes old keys unusable; startup says how many are enrolled for another name. With no usable key the server still starts, and the login page says to run `keys add`.

**The page:** serve a local template; `templates_path` accepts an absolute path (`TS/server.py:103-105`).
- Use the bundled Roboto Mono (`TS/static/fonts/`) instead of Google Fonts (`TS/templates/app_index.html:8`), and move inline scripts to a file.
- **CSP:** `default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self' wss://<host>; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`. The inline-style exception is for the terminal page only, because xterm injects styles.
- **Also:** `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`, `Cross-Origin-Opener-Policy: same-origin`, a `Permissions-Policy` limiting WebAuthn to self, and `no-store` on pages and `/auth`. HSTS belongs to the proxy.

## 8. Where the code goes

**New, under `src/luxe/webui/`:** `webauthn.py` (ported), `store.py` (credentials, window, audit), `sessions.py`, `gate.py` (middleware and `/auth`), `serve.py` (two listeners; `Server` and `AppService` subclasses; plain logging), `templates/`, `static/`, `webui.sdd`. Also `src/luxe/chat/posture.py` and `tests/softkey.py`.

| Reference | Port? |
|---|---|
| `src/webauthn.py` | Whole file, plus the flags additions |
| `tests/softkey.py` | Whole file; **line 15 holds a private host name**, replace it with `example.com` values |
| `REF/server.py`: `write_all`, `save_json`, `append_jsonl`, `where`, `iso`, `LABEL` | Yes; `save_json` needs unique temp names |
| `do_challenge`, `_spend`, `_assertion`, `do_enrol`, `window`, `write_allowed`, `_post` checks | Approach only; rewrite without device and router parts |
| `Names`, `Config`, `standing`, `candidates`, `state`, `do_request`, `do_approve`, `do_revoke`, `_call_router`, `inbox`, `_visitor`, `router.py` | No |
| `static/app.js`: `h`, `call`, `key`, `toBytes`, `toText`, `withIds`, and the create/get calls | Yes, with a new header name; the rest no |

**Do not touch:** the loopback bind, `_guard_origin`, `ephemeral.py`, `agents/loop.py`, `tools/fs.py`, `maintain.py`. Prompt text goes in `agents/prompts.py` (chat.sdd Must-not). Only `_chat_cfg` may merge the site file (luxe.sdd), so `web_projects` travels through the config as `guidance` does (`controller.py:548`). Amend `chat.sdd:208-214`.

**Pin `textual-serve` to `>=1.1,<1.2`** (now `>=1.1`, locked at 1.1.3): we override private methods.

`tests/test_repo_hygiene.py` checks addresses, home paths, tailnet names and mail addresses, **not ordinary host names**. Someone must search the ported files by hand before the first commit.

## 9. Slices, in dependency order

| # | Slice and interface | Proof | Model |
|---|---|---|---|
| 1 | **Guest posture:** `posture.py`, `--guest`, edits to `launch`, `commands`, `turn`, `supervisor`, `session`, `prompts` | Every handler is classified or the test fails; calling each refused tool by name gives no effect; `/plan` cannot enable write; no files left; without the flag, tools and prompts are unchanged | **Strongest** |
| 2 | **Guest projects:** `web_projects:` and `/project NAME` | Unknown names, paths, dotfiles and symlink escapes refused; two sessions share a folder | Mid |
| 3 | **Verifier and soft key:** `verify_registration`, `verify_assertion` | Ported tests plus UV and BE; known answers from `openssl`; CI fails, not skips, if `openssl` is missing | Mid, strong review |
| 4 | **Store:** `load`, `add`, `revoke`, `bump_counter`, `open_window`, `consume_window` | Kill at each write step leaves old or new file; two processes, counter save versus revoke; damaged file and bad permissions refuse | **Strongest** |
| 5 | **Sessions:** `issue`, `lookup`, `revoke`, `expire_due` with injected clocks | Expiry by either clock, idle end, unknown token not adopted | Mid |
| 6 | **Listeners and gate** | Real server: every route without a session; header and Origin matrix on both ports; revocation closes an open socket; a child that ignores quit is killed; no cookie in logs | **Strongest** |
| 7 | **Login and enrollment endpoints and pages** | Full soft-key ceremonies; replay, wrong action, wrong kind, expired window, wrong code; device without UV refused; CSP test finds no outside host | **Strongest** server; mid page |
| 8 | **CLI and docs:** thin `webui.py`, `keys`, `logout-all`, `check`, README, chat.sdd | Existing webui tests pass except the no-login wording and the fake-server fixture; `-- --ephemeral` still works | Mid |
| 9 | **Owner's check:** real YubiKey, a phone, his proxy | By hand; the soft key does not prove browser behavior | Owner |
| 10 | Step-up | Later | **Strongest** |

Slices 1, 3, 4 and 5 can run in parallel. The gated port must not ship before slice 1.

## 10. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Proxy pointed at the local port | Header rules, `luxe webui check`, `--no-local` |
| New command or tool leaks to guests | Allowlists and the classification test |
| Prompt injection from web pages or files | No write, shell or private addresses; with web on, folder text could still leak out in a URL |
| Tool bug in a process with the owner's rights | Small tool set; later a separate OS account |
| Stolen cookie | HttpOnly, CSP, 12 h limit, idle end, `logout-all` |
| One touch misused | Action-bound challenges; window for enrollment |
| Hand-written signature check | Public data only; strict parsing; checked against `openssl` |
| textual-serve update breaks overrides | Version pin; tests on the real server |
| Guests slow each other or the owner | Session cap, fixed model, no unload |
| Lost credential file | Recovery is `keys add --recover`; nothing else is lost |

## 11. Open decisions for the owner

- **A. Keep the open local port on the always-on service?** Recommend yes, unless the host has untrusted local users or forward-only SSH accounts.
- **B. End a session after 2 h with no open page?** Recommend yes, because session cookies can survive a browser restart.
- **C. Web tools for guests?** Recommend off at first, then `--guest-web` if people miss it.
- **D. Ephemeral guest chats, lost when a phone sleeps?** Recommend yes for privacy; reconnecting to a live session can be a later slice.
- **E. Guest folders as read-only references, without index, PDFs or photos?** Recommend yes.
- **F. Require the host window for every enrollment, not only the first?** Recommend yes; the touch alone can be misdirected.
- **G. Step-up for `/bash`?** Recommend no until guests run under a separate OS account.
- **H. Proxying to port 8766 stops working.** Recommend accepting it, with the new port in the error message.
