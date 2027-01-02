# Speed levers from the 2027-01-01 profile: A/B plans

Status: nothing built, nothing run, nothing promoted. Gates are written before any run. Numbers are from
`REPORT.md` and `raw/`.

## The arm, for all three

- Job: the long-session kit (`long_session_2026_12/kit`, a local folder, not in git). One arm = 2 sessions
  x 3 reps x 12 turns = 72 turns, with its hidden checks.
- Window 256K, the host's current default for this model. Glimmer `Muse-Glimmer-1.5-30B-6bit`, drafter on.
- Wall time from the existing 256K cells: 12,223 s of session wall per arm (about 3.4 h, grading not included),
  so about 6.8 h for two arms. Arms interleaved, each rep runs every arm once.
- Runs on the 128 GB host and is started by the owner. No agent starts it.
- The kit needs a small change for any arm: `run_sessions.sh` knows only window and INT8 arm names.
- Control runs again beside the treatment. The December cells are not used as the control (other commit).

Noise, for reading the gates (prefill seconds, both sessions of one rep added, existing 256K cells): 1,394,
1,324, 1,384, a spread of about 5%. At 128K: 1,696, 1,549, 1,603, about 9%.

## 1. `grep` output cap

### Why

`src/luxe/tools/fs.py` (about line 821) caps `grep` at a fixed 32,768 bytes. The read limit has a window-derived
override (`set_read_budget`); the `grep` cap does not. `grep` is 813 of the calls and 4.6 MB of results; results of
8 KiB or more hold 78.9% of its bytes; steps explained mostly by `grep` are 10.6% of prefill (18.4% in refactor).

### Build first

An env flag (proposed name `LUXE_GREP_MAX_BYTES`), unset = byte-identical, cut announced by the existing
truncation footer. It does not exist today.

### Arms

`ctl` (unset, 32,768) and `g8` (8,192).

### Measured

Prefill seconds per turn (matched over the 72 turns, and per session type), steps per turn, decode seconds per
turn, wall, `grep` calls, `grep` calls that hit the cap, `read_file` calls and bytes (the model may read instead
of search), task outcome: hidden checks at each turn, end-state score and outdated decisions, each failed turn
read by hand in both arms.

### Gates

| gate | threshold |
|---|---|
| Success: prefill seconds per turn | g8 <= ctl -5%, and lower in all 3 reps |
| Regression: turns passing their hidden check | g8 >= ctl - 3 of 72 |
| Regression: outdated decisions used | g8 <= ctl + 2 |
| Regression: end-state score | g8 >= ctl - 3 |
| Regression: steps per turn | g8 <= ctl +10% |
| Regression: wall | g8 <= ctl |
| Liveness | `grep` calls capped at 8,192 in g8 > 0, and 0 in ctl |

Abort: 2 sessions of an arm ending in a server failure or a timeout (infrastructure, not model behaviour), or any
cut result without its footer.

The 5% gate sits close to the noise, and removing about half of `grep` bytes is expected to save about that much
(estimate). A miss means "not shown", not "harmful".

## 2. Compaction steps (the cause of the not-explained steps)

### What the records already answer

78 of 81 not-explained steps have a compaction record at that step. 101 records in all, all phase 1, 20.4% of
prefill (19.0% at 256K). The median such step finds only 34,816 of its 57,446 prompt tokens cached.

### Investigation first (no model run)

1. From the saved messages of runs with compaction, find the first message each rewrite changes, and how far it
   sits behind the newest step. Check it against the cache-friendly batch of 4 (`agents.sdd`).
2. Count how many tokens each rewrite removes against how many it forces to be prefilled again.
3. Say whether the cost is the position of the rewrite, how often it happens, or the pressure threshold.
4. The one full cache loss stays open unless it happens again; the records cannot explain it.

The fix is decided after that, and its arms and gates are appended here before any run. Floor for those gates,
set now: prefill seconds per turn at least 5% below control and lower in all 3 reps; turns passing at least
control - 3 of 72; outdated decisions at most control + 2; no context overflow or server failure. A change to
compaction is on the bench path too, so it also needs the repo's champion no-harm run before any default change.

## 3. Reasoning volume per step

### Why

Decode is 48.6% of wall. Reasoning is an estimated 42% of completion tokens (62% in steps that only read or
search).

### The lever

The reasoning-effort setting of this model in **oMLX on that host** (the host's run log records `xhigh`). It is a
server model setting, **not a luxe flag**. It is set and restored around each cell, as the kit does for INT8.

### Arms

`xhigh` (today) and one step lower (`high`, or the next value the server offers for this model).

### Gates

| gate | threshold |
|---|---|
| Success: completion tokens per turn | treatment <= ctl -15% |
| Success: wall | treatment <= ctl -10% |
| Regression: turns passing their hidden check | treatment >= ctl - 3 of 72 |
| Regression: outdated decisions used | treatment <= ctl + 2 |
| Regression: end-state score | treatment >= ctl - 3 |
| Regression: steps per turn | treatment <= ctl +10% |
| Liveness | the recorded setting differs between arms and is restored afterwards |

Abort: 2 sessions of an arm ending in a server failure or a timeout, or the setting not restored.

The long sessions nearly all pass today (`grade.json` per cell), so they can show harm only if it is large. A
passing arm would also need the real-repo jobs before the setting changes.

## Explicitly not proposed

Tried, refuted or left off before:

- specprefill (probe of 2026-05-02, about 5% against a 15% gate; `lessons.md`);
- concurrent requests (they kill both connections on oMLX; `lessons.md` 2026-06-10);
- INT8 prefill (job bar met with a small gain, long-session check skipped, left off by the owner's decision,
  2026-12-30);
- prompt-discipline changes (refuted; `CLAUDE.md`);
- model routing (single-champion policy, `CLAUDE.md`);
- anything listed under "Removed mechanisms" in `agents.sdd`.

A tool-schema or system-prompt diet is not proposed either: the fixed cost is small against these prompts.

No lever is promoted by this record.
