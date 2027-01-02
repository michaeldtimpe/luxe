# Turn profile

- inputs: home /nonexistent, root ~/luxe-bench-tmp/longsession/results-fold
- event files read: 36; runs measured: 36; date range: 2026-12-30 to 2026-12-30
- no usage records (left out): 0
- skipped: unreadable files 0, unreadable directories 0, undecodable lines 0, truncated last lines 0
- smoke drills and replay harness (ccab-, smoke-, test-, capdrill- run ids): 0 loops left out
- a run here is one `run_agent` loop. One run_id is usually one loop; 0 event files held more than one, split by phase or step restart. Idle time between loops is not counted.
- wall = first to last record of the loop, plus the first model request (its record is written after it). Records without a phase (PR steps, run totals) are outside it.
- wall MISSES the first request (no timing recorded for it) in 0 of 36 runs; their wall is a lower bound.
- model: from the loop's step_usage records, else run.json; 36 of 36 runs have none recorded. Loops whose steps name different models (grouped under the most frequent): 0.
- median and p90 are nearest-rank.

## phase `chat` x model not recorded (n=36)

| metric | median | p90 | total | runs with it |
|---|---:|---:|---:|---:|
| steps | 25 | 54 | 1,017 | 36/36 |
| tool calls | 35 | 75 | 1,317 | 36/36 |
| tool calls per step | 1.25 | 1.69 |  | 36/36 |
| wall s | 138.8 | 260.8 | 5405.6 | 36/36 |
| model s (prefill + decode) | 128.9 | 224.1 | 4730.3 | 36/36 |
| prefill s | 55.3 | 97.2 | 1929.8 | 36/36 |
| decode s | 77.5 | 123.7 | 2800.5 | 36/36 |
| gap s (wall - model) | 9.9 | 51.7 | 675.2 | 36/36 |
| tool s | not recorded | | | 0/36 |
| other s (gap - tool) | not recorded | | | 0/36 |
| request overhead s | not recorded | | | 0/36 |
| first-step prompt tokens | 42,301 | 61,713 |  | 36/36 |
| last-step prompt tokens | 49,261 | 66,524 |  | 36/36 |
| prompt tokens (summed over steps) | 966,648 | 3,014,674 | 51,730,135 | 36/36 |
| cached tokens | 957,271 | 2,937,823 | 50,447,523 | 36/36 |
| cached share | 97.5% | 98.7% |  | 36/36 |
| completion tokens | 5,902 | 11,129 | 224,577 | 36/36 |
| reasoning chars | 8,030 | 14,661 | 308,769 | 36/36 |
| reasoning chars per step | 300 | 581 |  | 36/36 |
| decode tokens/s | 79.6 | 88.2 |  | 36/36 |
| prefill tokens/s (uncached) | 656.5 | 748.8 |  | 36/36 |

Share of wall (each over the runs that record it, so the shares need not add to 100%): prefill 35.7% (36 runs); decode 51.8% (36 runs); tools not recorded; other not recorded; undivided gap 12.5% (36 runs).

Tool time recorded for 0/36 runs, request time for 0/36; for the rest it is only part of the gap.

Top tools by count: read_file 483, edit_file 407, bash 193, grep 179, update_ledger 30, write_file 13, glob 5, list_dir 4, bm25_search 3.
Top tools by time (timed calls only): not recorded.
Other event kinds: action_density_sample 981, edit_after_compact 280, read_after_compact 193, grep_after_compact 64, compaction_phase_reached 47, compaction_phase_at_resolve 36, compaction_phase_at_first_write 30, turn_carry 30, failed_output_shown 3.

