# Where the time goes in long `luxe code` sessions (profile, 2027-01-01)

## Question

Has luxe ever had a pure token or speed optimization pass, and where does the time go?

## What existed before

Targeted speed work existed: turn carry, cache-friendly compaction (`acceptance/cache_ab_2026_10/`), bounds on
startup indexing (`LUXE_INDEX_MAX_*`) and the drafter. A profile-first pass and a prompt or tool-schema diet:
none found by search (`acceptance/`, `RESUME.md`, `lessons.md`, `docs/`, the `.sdd` files). This record is the
first profile. It changes no code and promotes nothing.

## Method and data

- Model and host: `Muse-Glimmer-1.5-30B-6bit` on oMLX, the 128 GB host, drafter on, reasoning sent back. The model
  is known from the session config and the host's run log, not from the records.
- Sessions: the long-session job (`long_session_2026_12`, whose plan and kit are local files, not in git).
  A session is one scripted conversation through real `luxe code`, 12 dependent turns with hidden checks per turn.
  Two session types, shown here as **refactor** (debugging and refactoring a frozen luxe copy) and **feature**
  (building a feature in a second project). Windows 128K, 256K and 512K, 3 reps: 18 finished sessions.
- A **run** is one `events.jsonl`, which is one turn. A **step** is one `step_usage` record (one model request).
- Analyzed set, unless a line says otherwise: **223 runs, 5,091 steps**. These are the 216 runs of the 18 finished
  sessions plus 7 turns of one interrupted cell (`w512-rep2.partial`), which `turn_profile.py` also counts.
  Without them: 216 runs, 4,949 steps (`raw/*-finished.txt`).
- `results-fold/` (36 runs, a later variant) is left out of every analysis below. Its `turn_profile` output is kept
  in `raw/turn_profile-longsession-results-fold.{md,json}`.
- `scripts/` (stdlib only, read-only): `common.py`, `prefill_fit.py`, `big_steps.py`, `decode_split.py`. Each takes
  `--root <bench-root>/longsession/results`, `--session all|refactor|feature`, `--no-partial`, `--json`.
- `raw/`: `<script>-{all,refactor,feature,finished}.txt`, `*-all.json`, the four `turn_profile` outputs and
  `request_cost.txt`. In the copied `turn_profile` files the home directory was rewritten to `~/` and the session
  folder names to `feature/` and `refactor/`. No number was changed.

### The step-count discrepancy (223 runs and 5,091 steps against 2,771 steps)

`results/` holds two session folders, one per session type, and the folder of the refactor type is named `luxe`.
A glob over that folder alone reads 115 runs and 2,771 steps: the 9 refactor sessions plus the 7 partial turns.
The feature folder holds the other 108 runs and 2,320 steps. Together: 223 and 5,091
(`raw/prefill_fit-refactor.txt`, `-feature.txt`, `-all.txt`). No run folders are nested, every run holds one loop,
and `results-fold/` is a separate root that neither count includes.

## Results

### 1. Wall split

From `raw/turn_profile-longsession-results.md` (223 runs):

| part | seconds | share of wall |
|---|---:|---:|
| prefill | 13,895 | 35.1% |
| decode | 19,254 | 48.6% |
| gap (wall minus model, not divisible) | 6,433 | 16.3% |
| wall | 39,582 | 100% |

### 2. Prefill fit

`prefill_s = a + b * uncached/1000 + c * prompt/1000` (`raw/prefill_fit-*.txt`):

| set | steps | a | b | c | R2 | prefill s | uncached term | prompt-size term | constant |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| all | 5,091 | -0.21 | 1.286 | 0.0089 | 0.983 | 13,895 | 10,911 | 4,052 | -1,067 |
| refactor | 2,771 | -0.11 | 1.265 | 0.0077 | 0.989 | 6,273 | 4,726 | 1,840 | -293 |
| feature | 2,320 | -0.34 | 1.301 | 0.0103 | 0.979 | 7,623 | 6,181 | 2,234 | -793 |

By uncached tokens, all (`raw/prefill_fit-all.txt`):

| uncached tokens | steps | median prefill s | p90 prefill s | median prompt tokens |
|---|---:|---:|---:|---:|
| 0-200 | 1,269 | 0.62 | 0.95 | 67,240 |
| 200-500 | 1,825 | 0.85 | 1.26 | 82,534 |
| 500-1000 | 763 | 1.39 | 1.96 | 70,830 |
| 1000-2000 | 461 | 2.29 | 3.30 | 64,523 |
| 2000-4000 | 304 | 4.00 | 5.59 | 65,008 |
| 4000-8000 | 236 | 8.08 | 11.26 | 62,851 |
| 8000-16000 | 141 | 15.34 | 21.64 | 66,409 |
| 16000+ | 92 | 33.43 | 57.11 | 62,887 |

Steps with fewer than 500 uncached tokens, by prompt size (same file):

| prompt tokens | steps | median prefill s | p90 prefill s |
|---|---:|---:|---:|
| 0-40K | 343 | 0.52 | 0.78 |
| 40-80K | 1,247 | 0.65 | 0.89 |
| 80-120K | 724 | 0.82 | 1.07 |
| 120-160K | 400 | 0.94 | 1.22 |
| 160-220K | 249 | 1.14 | 1.51 |
| 220K+ | 131 | 1.35 | 1.74 |

Step 0 of each run carries 1.5% of prefill. The slowest 5% of steps (255) carry 44.4% of it, with median uncached
13,281 tokens at a median prompt of 73,610 (same file).

At ordinary steps (no compaction record) the server reads again a median of 2 tokens of the previous prompt
(p99 2), so the previous prompt is reused almost entirely and the model's own previous output is prefilled again
as new text (`raw/big_steps-all.txt`).

### 3. Big steps and their causes

469 steps have 4,000 or more uncached tokens: 7,864 s, 56.6% of all prefill. A step is "explained" when the bytes
of the previous step's tool results, divided by 4, are at least half its uncached tokens. This is an estimate.

| class | all: steps | prefill s | share | refactor: steps | prefill s | share |
|---|---:|---:|---:|---:|---:|---:|
| explained, mostly `read_file` | 264 | 4,093 | 29.5% | 65 | 518 | 8.3% |
| explained, mostly `grep` | 124 | 1,467 | 10.6% | 100 | 1,156 | 18.4% |
| not explained | 81 | 2,305 | 16.6% | 36 | 1,186 | 18.9% |

(`raw/big_steps-all.txt`, `raw/big_steps-refactor.txt`.) The mix differs by session type: `grep` leads in refactor,
`read_file` leads over all 18 sessions.

Tool result bytes over all steps (`raw/big_steps-all.txt`): `read_file` 2,258 calls, 14,280,056 bytes; `grep` 813
calls, 4,605,411; `bash` 1,085 calls, 1,088,890. In refactor (`raw/big_steps-refactor.txt`): `grep` 519 calls,
3,648,572; `read_file` 1,281 calls, 3,635,752; `bash` 542 calls, 665,088.

`grep` results are few and large: median 1,269 bytes, p90 22,770. 160 of 813 calls return 8 KiB or more and hold
78.9% of `grep` bytes; 32 calls return 32,000 bytes or more (`raw/big_steps-all.txt`).

**The not-explained steps.** The per-step table (run, step, prompt, cached, previous prompt, events at N-1 and N)
is at the end of `raw/big_steps-all.txt`.

| cause | steps | prefill s | share of all prefill |
|---|---:|---:|---:|
| compaction record at this step, old content prefilled again | 78 | 2,179 | 15.7% |
| old content prefilled again, no compaction record: **unknown** | 1 | 117 | 0.8% |
| previous output and tool results only together reach half | 1 | 6 | 0.0% |
| first turn of a session, nothing cached yet | 1 | 4 | 0.0% |

- The unknown one is `refactor/w512-rep1`, turn 11, step 8: `cached_tokens` 0 on a 93,072-token prompt, after steps
  with over 90,000 cached, no compaction record, previous tools two small `edit_file` results. The records do not
  say why the server dropped its cache.
- **Compaction over all steps**, big or not: 101 records, all phase 1, in 66 of 223 runs. Those steps carry
  2,833 s, 20.4% of all prefill (7.2% of wall), with median uncached 17,856 tokens at a median prompt of 57,446 and
  median cached 34,816 (`raw/big_steps-all.txt`).
- By window (share of that window's prefill): 128K 78 records, 32.8%; 256K 18 records, 19.0%; 512K 5 records, 9.4%
  (same file). 256K is the host's current `luxe code` default for this model (`configs/chat.yaml`).
- The byte rule also misfiles 13 compaction steps (525 s, all in feature) as "explained": half or more of their
  uncached tokens were old content. Use the compaction line above for the size of compaction.
- `edit_after_compact`, `read_after_compact` and `grep_after_compact` mark every call after the first compaction of
  a run. They are not causes and were not used as one. No `turn_carry_rejected` record caused a big step.

### 4. Decode

From `raw/decode_split-all.txt`:

- Completion tokens per step: median 166, p90 543, total 1,383,338. The largest 10% of steps carry 46.1% of decode
  seconds.
- Reasoning characters per step: median 30, p90 1,211; 1,581 steps have none. Estimated share of completion tokens
  **42%** (characters / 4, an estimate: in 83 steps it exceeds the step's whole completion count). Refactor 36.5%
  (`raw/decode_split-refactor.txt`).
- Decode speed: 71.8 tokens/s overall (total tokens over total seconds), 85.7 for the median step.

| step class | steps | decode s | share | median completion | p90 | reasoning (estimate) | tokens/s |
|---|---:|---:|---:|---:|---:|---:|---:|
| ends in a tool call (all) | 4,869 | 18,715 | 97.2% | 172 | 553 | 42% | 72.2 |
| of which reads and searches only | 2,001 | 9,453 | 49.1% | 178 | 653 | 62% | 63.3 |
| of which writes or edits | 1,783 | 6,800 | 35.3% | 232 | 584 | 19% | 86.8 |
| of which `bash`, no write | 1,085 | 2,462 | 12.8% | 93 | 265 | 48% | 66.2 |
| final answer (last step, no tool call) | 222 | 539 | 2.8% | 55 | 406 | 50% | 58.4 |

One further run ends on a step with a tool call (223 last steps, 542 s; same file).

## Fixed request cost

`scripts/request_cost.py` of this repo, run on the current branch (`raw/request_cost.txt`). Characters, with
tokens estimated as characters / 4. The sessions ran an older commit with their own tool list, so this is today's
cost, not theirs.

| mode | system prompt | first user message | tool schemas | total characters | estimated tokens |
|---|---:|---:|---:|---:|---:|
| bench (16 tools) | 972 | 285 | 5,699 | 6,956 | 1,739 |
| chat (19) | 954 | 2,528 | 8,529 | 12,011 | 3,002 |
| code (22) | 954 | 1,975 | 10,029 | 12,958 | 3,239 |
| chat+web (23) | 954 | 2,355 | 12,711 | 16,020 | 4,005 |

Against a median prompt of 69,868 tokens (`raw/prefill_fit-all.txt`) the `code` figure is about 5%. It is cached
after its first read: at the fit's 0.0089 s per 1K prompt tokens, 3,239 tokens cost about 0.03 s a step, about
1% of prefill over 5,091 steps (estimate). On this host the fixed cost is small. A session's first turn does prefill
it once (smallest step-0 prompt 4,016 tokens).

## What this says

- Decode is the larger half: 48.6% of wall, against 35.1% prefill. 97% of decode seconds are in steps that call a
  tool, not in final answers.
- Prefill follows uncached tokens. A small share of steps carries most of it.
- Compaction is the cause of nearly all big steps that tool results do not explain, and costs a fifth of prefill
  (a third at 128K).
- `read_file` is the largest single source of big steps over all sessions; `grep` is the largest in refactor and is
  the one with a fixed cap.
- Reasoning is an estimated 42% of completion tokens. At equal token speed that is about 8,000 decode seconds
  (estimate).
- The levers that follow are in `PLAN.md`. None is promoted.

## Failures and limits

- **Telemetry:** the records predate `wall_s`, `request_s` and `model`. Tool time cannot be separated from the
  16.3% gap, request overhead is unknown, and the model is known only from the session config.
- **Coverage:** one host, one model, one engine, one kind of work (two scripted session types). Nothing here applies
  to the 64 GB host or to another model without its own records.
- **Estimates:** explained / not explained uses bytes / 4; reasoning share uses characters / 4. Both are estimates.
  The compaction and cached-token figures are the server's counts.
- **Attribution:** a compaction step's prefill also contains that step's new tool results. The 20.4% is the prefill
  of those steps, not the excess that compaction adds.
- **Unknown cause:** 1 step (117 s), a full cache loss.
- **Mixed cells:** the 7 partial turns are included to match `turn_profile.py`; `raw/*-finished.txt` leaves them out.
- **Not done:** `results-fold/` was not analyzed; no model run; no message content was analyzed.
