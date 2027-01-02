# Design: undo of agent edits, and worktree sessions in luxe

Status: design of 2027-01-01. The owner accepted all seven decisions of section 7 as recommended on 2027-01-01 and asked for undo first: slices 1 to 4 are being built; the worktree slices (5 to 10) are not started.

I ran no git experiments because the task is read-only. Git behaviours marked † are from knowledge, and the builder's first test must prove them on the fleet's git (2.98.0 here). Paths are relative to the repo root.

**Surprises that shaped the design**
- **Late refusal:** the lock is taken after indexing (`src/luxe/chat/launch.py:310-311`), so a refused session has already paid for a full index.
- **Model eviction:** on an endpoint that isn't shared, quitting unloads every loaded model (`src/luxe/chat/slots.py:750-768`). A parallel session loses its model.
- **Resume ignores the old directory:** `--resume` makes a new session id and copies the turns in (`controller.py:556`, `resume.py:73-117`). It never reads the old session's `repo_path`.
- **The import trap is live here:** luxe's `.venv` holds `_editable_impl_luxe.pth`, pointing at the main checkout's `src`. Chat bash puts that venv first on PATH (`src/luxe/tools/shell.py:638-655`), so `pytest` in a luxe worktree tests the parent code.
- **`gitcmd` decodes as text** with `errors="replace"` (`src/luxe/gitcmd.py:55`). Restoring files through it would corrupt binaries.
- **Lost notes:** `splice_block` is an unlocked read-modify-write with a fixed temp name (`src/luxe/memory/project.py:279-284`). Two sessions sharing one `memory.md` can lose a note.

## 1. Undo

**Mechanism: a hybrid, stored in a private shadow git repo in the session folder, not a hidden ref in the user's repo.**

| Option | Verdict |
|---|---|
| Write-tool snapshots only | Exact and works anywhere, but misses bash |
| Hidden ref in the user's repo | Covers bash, but `push --mirror` and `log --all` expose it, an untracked `.env` lands in their object store, and their filters run. Git projects only |
| **Shadow repo plus write-tool pre-images** | Same coverage, never writes to the user's `.git`, also works in `dir` projects, and is deleted with the session |

**How it captures**
- **`write_file` / `edit_file`:** save the raw bytes before and after. This works for ignored, oversized and nested-repo files, and with no project.
- **`bash` (git and `dir` projects):** scan the tree before and after each call. Bracketing the call rather than the turn keeps your own edits, made while the model is thinking, out of the record.
- **Cost:** turns that only read, or only use the write tools, never scan.
- **Exact bytes†:** the shadow's `info/attributes` is `* -text -filter -ident -working-tree-encoding`. Global and system git config are off, and the user's exclude rules are copied in. No hook or filter runs.
- **Disk†:** `objects/info/alternates` points at the user's objects, so committed content isn't copied.
- **Scan:** `ls-files -z` lists candidates, sizes are checked, then `update-index -z --stdin` and `write-tree`. Never `add -A`, which has no size limit.
- **Bounds:** 10 MB per file, 200 MB and 50,000 files per scan, 10 s. Over a bound, the step is marked "bash not covered" and the user is told at once.

**Layout:** `~/.luxe/sessions/<id>/undo/`
- `<root-hash>.git/`: the shadow repo, one per project root, so `/project` switches stay separate.
- `journal.jsonl`: append-only and fsynced. The reader skips a truncated last line, and the writer starts a new line if the file doesn't end in one.
- Record kinds:
  - `step_open`: written **before** the call, with run id, turn label, tool and pre-state.
  - `step_close`: post-state, uncovered files, and HEAD, branch and index fingerprint before and after.
  - `undo_begin` / `undo_end`, and `parent` for a resumed session.

**Commands**
- `/undo`: take back the newest turn that changed files.
- `/undo list`: numbered from 1 = newest, with files, +/-, and whether bash ran.
- `/undo <n>`: take back rows 1 to n.
- `/redo`: put back the last undo, until the next turn that changes files.
- `--skip` / `--force`: how to handle conflicts.
- Each `/goal` round is one row. No `/rewind`.

**Restore algorithm**
1. If an `undo_begin` has no `undo_end`, finish that one first and say so.
2. Select steps not yet undone for the current root. For each path, take the first pre-state and the last post-state. If one step's post differs from the next step's pre, someone else edited it: conflict.
3. Preflight, writing nothing:
   - Every needed object exists.
   - Every path resolves inside the root with no `.git` component and no symlinked parent leading out.
   - Each file is *still as the agent left it* (restore), *already restored* (skip), or *something else* (conflict).
   - A step with no close counts as a conflict.
4. Any conflict refuses the **whole** undo and lists the files. `--skip` leaves those files. `--force` saves their current content first, so `/redo` can return it.
5. Write `undo_begin` with the full plan.
6. Restore each file via a temp file in the same directory, fsync, mode, `os.replace`. Symlinks go the same way.
7. Delete files the turn created last. The exceptions, deleted first, are file/directory swaps and names differing only in case (on macOS, deleting `foo` would remove a restored `Foo`).
8. Re-check every path, then write `undo_end`. On failure: "restored 4 of 7; these 3 failed: …; run `/undo` again". Step 3 makes the re-run safe.
9. Set `session.carry = None`, queue a one-shot note for the next turn, and mark the stored turn. Otherwise the model believes its edits still exist.

**What the user is told**

| When | Message |
|---|---|
| Bash ran | "Ran N commands. Changes outside `<root>`, to ignored files, over the network or by processes still running are not undone" |
| Large files changed or deleted | Named, with size |
| Nested repo or submodule changed by bash | Named as not covered |
| Agent committed | Files are restored, the commit stays; prints `git reset <old>` |
| Agent switched branch | Refused without `--force`; prints `git switch <old>` |
| Staging changed | "Staging is not restored" |
| MCP tools ran | "Their effects are not covered" |
| No project | "Only write_file/edit_file changes are covered" |

Untracked files that bash deleted **are** restored if they were not ignored and were under the bounds.

**Ephemeral:** pre-images stay in memory, write tools only; bash is not covered and the startup line says so. This follows `ledger._MEMORY`. `/ephemeral on` purges the undo folder with the session directory (`src/luxe/ephemeral.py:85-89`) and must say the history is gone. Add `undo/` to the suppressed list at `chat.sdd:1171`.

**Resume:** the new session writes a `parent` record and can undo the old session's turns while that folder exists. `gc_sessions` already deletes the whole folder.

## 2. Worktrees

**Location and names**
- Path: `~/.luxe/worktrees/<repo-hash>/<repo>-<name>`. Outside the project, so upward lookups such as `node_modules` fail loudly instead of finding the parent's.
- Branch: `luxe/<name>`; default name is `MMDD-HHMM-xxx`.
- Base: local `HEAD` of the checkout you ran from, never `origin/…`.
- Metadata (base commit, origin checkout) goes in `luxe.json` inside git's own admin directory for that worktree, so it disappears with it. `git worktree list` stays the source of truth.

**Create**
- Refuse with a reason for: no git, no commits yet, invalid name, existing branch, or a branch literally named `luxe`.
- Use `git worktree add --no-track -b`, scrubbed environment, 120 s timeout. The user's post-checkout hook runs, because `luxe.sdd` bans skipping hooks.
- Print how many uncommitted files in the main checkout are **not** in the worktree, and warn about submodules.

**Exit**, after session notes, holding the worktree's lock:
- **Unchanged** means `HEAD` equals the base, status is clean, and no ignored files exist beyond a fixed disposable set (`.venv`, `node_modules`, `__pycache__`, tool caches). Remove without `--force`, then delete the branch with `update-ref -d <ref> <base>`, which fails if it moved.
- **Anything else, or missing metadata:** keep it, and print quoted commands:
  - Look: `git -C <wt> status` and `git -C <wt> diff <base>`.
  - Merge: if files are uncommitted, the `add` and `commit` lines first, because a merge alone would miss them. Then `git -C <main> merge luxe/<name>`.
  - Discard: `luxe worktrees rm <name> --discard`.

**Lock conflict:** take the lock before indexing. On a terminal, offer `[w] new worktree  [q] quit`, default quit. Otherwise print the exact `--worktree` command and exit 3 as today.

**Resume:** add worktree fields to `SessionMeta`, and read them before project resolution.

| State | Action |
|---|---|
| Worktree exists | Use it |
| Only the branch exists | Re-create the worktree from it |
| Both gone | New worktree from current `HEAD`; say earlier file changes are not in it |

Never fall back silently to the main checkout.

**Commands**
- `/worktree`: path, branch, base, commits ahead, uncommitted count, import check, merge commands.
- `luxe worktrees [--all]`: list.
- `luxe worktrees rm <name> [--discard]`: refuses a live session, and refuses changes without `--discard`.
- `luxe worktrees clean`: removes only unchanged or fully merged ones.
- Never run `git worktree prune`. It would also drop the user's own worktrees on unmounted disks.

**Editable-install check**
1. Look in the venv chat bash uses, `$VIRTUAL_ENV`, and `<main>/.venv` or `venv`. List `site-packages` one level deep.
2. Flag `.pth` lines, `direct_url.json` with `editable: true`, `__editable__*` finder files and `PYTHONPATH` entries that point into the main checkout.
3. Map each hit to the worktree (`<main>/src` becomes `<wt>/src`) and set `PYTHONPATH` for this session's bash only.
4. **Prove it:** run that interpreter's `find_spec(<package>)` from a neutral directory and check the path is in the worktree.
5. If not, show a red warning at startup and in `/worktree`, tell the model its test results would grade the parent code, and suggest `uv sync` in the worktree.

Not detected: compiled extensions, `npm link`, Poetry or conda environments elsewhere. Say "not checked", never "ok".

**Shared with the main checkout**

| Item | Worktree session |
|---|---|
| `memory.md`, `facts.jsonl` | The origin checkout's, read and write; otherwise notes would dirty or die with the worktree |
| Search index | Its own (in memory, per session) |
| Repo lock | Its own, which is what allows parallel sessions |
| gitkit reports | Its own; a report mirror counts as a change, so the worktree is kept |
| Commits, branches, stash, git config | Shared by git |

**Other modes:** under `--ephemeral`, worktrees are allowed because they hold the agent's work, not a record. `luxe.json` carries no session id, and the startup line names it as a survivor. A `dir` project or no project refuses `--worktree` with a reason.

A worktree is not a sandbox. Write tools can't leave it (`src/luxe/tools/fs.py:308-309`), but bash can still `cd` to the main checkout.

## 3. How they interact
- **The recommendation doesn't change.** Inside a worktree, undo is not "just git": turns aren't commits, and `git restore` would drop every turn at once.
- Undo is cleaner there, since you aren't editing the same files. Discarding the worktree is the "undo everything" option.
- Undoing everything makes the worktree unchanged, so exit removes it and `/redo` is gone. The exit message says so.
- Shadow repos are keyed by root, so main and worktree histories never mix.

## 4. Where the code goes

| New file | Purpose |
|---|---|
| `src/luxe/chat/undostore.py` | Shadow repo, memory store, journal, restore |
| `src/luxe/chat/cmd_undo.py` | `/undo`, `/redo` |
| `src/luxe/worktrees.py` | Create, inspect, remove, `origin_root()`. Neutral, because memory imports it |
| `src/luxe/chat/importcheck.py` | Editable-install check |
| `src/luxe/cli/worktrees.py` | `luxe worktrees` |

**Changes to existing code**
- `chat/turn.py:343-344`: wrap the write and bash functions, before `approver.wrap` at `:435`, so refused calls are never captured.
- `chat/launch.py`: options (`:129`), lock order (`:310`), refusal (`:442-450`), teardown (`:519`).
- `memory/project.py:51,55`: resolve through `origin_root()`. One place covers every caller, and it is only a path-prefix check for other repos. Put `splice_block` (`:239`) under a short lock.
- `gitcmd.py`: add a bytes runner with `input=` and extra environment; existing functions unchanged.
- `tools/shell.py:658`: optional `extra_env=` on `make_bash_fn`.
- `chat/commands.py` handlers **and** `_HELP_ROWS` (`tests/test_chat_commands.py:1284` enforces both); `memory/session.py:35` fields; `config.py:461` key `code_worktree: false`; the `.sdd` files.

**Must not be touched:** `tools/fs.py` write functions (`:1043-1166`), `agents/loop.py`, `run_single`, `maintain.py`, `gitkit/apply.py`, tool descriptions (golden-pinned). Undo restores are luxe's action on a user command, not a model tool, so gitapply stays the sole agent-write path.

## 5. Slices, in order

| # | Slice | Files | Tests that prove it | Model |
|---|---|---|---|---|
| 1 | Bytes git runner | `gitcmd.py` | Binary round trip; secrets absent from env; old calls unchanged | Mid |
| 2 | Store and journal: `open_step`, `close_step`, `turns`, `plan`, `apply` | `undostore.py` | User's `.git` byte-identical after a scan; CRLF, binary, LFS-pointer, symlink, exec-bit, case-only rename; kill between every restore step then re-run; truncated journal; missing object | **Strongest** |
| 3 | Capture in the turn | `turn.py`, `controller.py` | Real bash delete restored; refused call captures nothing; backend error mid-turn still undoable; golden request unchanged | **Strongest** |
| 4 | Commands, model note, ephemeral, resume parent | `cmd_undo.py`, `commands.py`, `resume.py`, `cmd_toggles.py` | Each message in the table; nothing on disk when ephemeral; carry cleared | Mid |
| 5 | Worktree core | `worktrees.py` | Each refusal; unchanged vs ignored-file vs committed; moved branch not deleted; crash before `luxe.json` keeps it | **Strongest** |
| 6 | Shared memory and its lock | `memory/project.py` | Two processes splice, both notes survive; non-worktree paths identical | Mid |
| 7 | Launch, lock flow, resume, exit | `launch.py`, `memory/session.py`, `config.py` | Two live sessions on one repo; non-terminal exits 3 before indexing; three resume states; `/project` away then exit | **Strongest** |
| 8 | Import check | `importcheck.py`, `shell.py` | Real editable install: a test fails on worktree code **without** the fix and passes with it | Mid, strong review |
| 9 | `luxe worktrees`, `/worktree` | `cli/worktrees.py`, `commands.py` | Live session refused; `clean` keeps changed ones | Mid |
| 10 | Exit unload respects other sessions | `slots.py`, `locks.py` | Second live session keeps its model | Mid |

Slices 1-4 ship alone. Slice 10 must land with or before 7.

## 6. Risks and Mitigations

| Risk | Mitigation |
|---|---|
| Undo overwrites your own edits | Per-call brackets, three-state check, whole undo refused on conflict |
| You edit a file *while* bash runs | Can't be told apart; the list marks such files "during bash" |
| Slow scans on big repos | Only around bash; bounds; slice 2 records timings on luxe and one large repo |
| Git prunes an object the shadow borrows | Checked in preflight; refuses, naming the files |
| Untracked secrets copied into `~/.luxe` | Ignored files are never scanned; `0700` folder; deleted with the session |
| Exit deletes wanted work | Never `--force`; any doubt keeps the worktree |
| Tests grade the parent code | Import probe, not just detection |
| Worktrees pile up | Startup prints a count with the cleanup command |
| Parallel sessions compete for memory and GPU | Slice 10; say so when a second session starts |

## 7. Decisions for the owner

1. **Shadow repo instead of a hidden ref?** Yes: nothing of luxe's enters your repo.
2. **Include `/redo`?** Yes: the data is already stored, and an undo can be a mistake too.
3. **Undo under `--ephemeral`: memory only, or off?** Memory only, without bash coverage.
4. **Carry uncommitted changes into a new worktree?** Not in v1; print the count.
5. **Should luxe commit or merge for you on exit?** No; print the commands.
6. **Allow `--worktree` on `luxe chat` too?** Yes, since the option list is shared; the config default applies to `luxe code` only.
7. **When to make worktrees the default for `luxe code`?** After the import check has held up on your real projects.
