# Turn profile

- inputs: home /nonexistent, root ~/luxe-bench-tmp/longsession/results
- event files read: 223; runs measured: 223; date range: 2026-12-29 to 2026-12-30
- no usage records (left out): 0
- skipped: unreadable files 0, unreadable directories 0, undecodable lines 0, truncated last lines 0
- smoke drills and replay harness (ccab-, smoke-, test-, capdrill- run ids): 0 loops left out
- a run here is one `run_agent` loop. One run_id is usually one loop; 0 event files held more than one, split by phase or step restart. Idle time between loops is not counted.
- wall = first to last record of the loop, plus the first model request (its record is written after it). Records without a phase (PR steps, run totals) are outside it.
- wall MISSES the first request (no timing recorded for it) in 0 of 223 runs; their wall is a lower bound.
- model: from the loop's step_usage records, else run.json; 223 of 223 runs have none recorded. Loops whose steps name different models (grouped under the most frequent): 0.
- median and p90 are nearest-rank.

## phase `chat` x model not recorded (n=223)

| metric | median | p90 | total | runs with it |
|---|---:|---:|---:|---:|
| steps | 22 | 41 | 5,091 | 223/223 |
| tool calls | 27 | 56 | 6,492 | 223/223 |
| tool calls per step | 1.24 | 1.58 |  | 223/223 |
| wall s | 160.3 | 305.5 | 39581.6 | 223/223 |
| model s (prefill + decode) | 138.9 | 249.1 | 33148.8 | 223/223 |
| prefill s | 57.2 | 110.1 | 13895.3 | 223/223 |
| decode s | 78.3 | 145.8 | 19253.6 | 223/223 |
| gap s (wall - model) | 10.1 | 68.4 | 6432.7 | 223/223 |
| tool s | not recorded | | | 0/223 |
| other s (gap - tool) | not recorded | | | 0/223 |
| request overhead s | not recorded | | | 0/223 |
| first-step prompt tokens | 63,529 | 160,735 |  | 223/223 |
| last-step prompt tokens | 73,539 | 171,200 |  | 223/223 |
| prompt tokens (summed over steps) | 1,537,038 | 4,606,982 | 455,403,346 | 223/223 |
| cached tokens | 1,486,934 | 4,562,043 | 446,917,151 | 223/223 |
| cached share | 98.0% | 99.4% |  | 223/223 |
| completion tokens | 5,929 | 10,518 | 1,383,338 | 223/223 |
| reasoning chars | 9,128 | 20,555 | 2,321,492 | 223/223 |
| reasoning chars per step | 468 | 851 |  | 223/223 |
| decode tokens/s | 71.9 | 82.4 |  | 223/223 |
| prefill tokens/s (uncached) | 614.1 | 745.1 |  | 223/223 |

Share of wall (each over the runs that record it, so the shares need not add to 100%): prefill 35.1% (223 runs); decode 48.6% (223 runs); tools not recorded; other not recorded; undivided gap 16.3% (223 runs).

Tool time recorded for 0/223 runs, request time for 0/223; for the rest it is only part of the gap.

Top tools by count: read_file 2258, edit_file 1940, bash 1085, grep 813, update_ledger 190, write_file 67, list_dir 43, lint 42, glob 24, bm25_search 21.
Top tools by time (timed calls only): not recorded.
Other event kinds: action_density_sample 4868, edit_after_compact 578, read_after_compact 457, compaction_phase_at_resolve 223, turn_carry 190, compaction_phase_at_first_write 186, grep_after_compact 170, compaction_phase_reached 101, failed_output_shown 21, post_write_idle_exit 1.

