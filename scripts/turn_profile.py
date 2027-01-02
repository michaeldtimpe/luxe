#!/usr/bin/env python3
"""Profile where a turn's wall time and tokens go. Read-only, stdlib only.

    python scripts/turn_profile.py [--home DIR] [--root DIR]... [--days N]
        [--phase NAME] [--model SUBSTR] [--include-apparatus] [--out FILE]
        [--json FILE]

Reads `<home>/runs/<run_id>/events.jsonl` (plus one level of pass sub-dirs,
`<run_id>/<label>/`) and every `**/runs/*/events.jsonl` under each `--root`.
Writes nothing except `--out` / `--json`.

The unit of measurement is ONE `run_agent` loop. A run_id usually holds one,
but not always (a later pass in another phase, or a run id used again), so a
file is split by `phase`, and again where `step` stops increasing or a
`turn_carry` record opens a new loop.

A figure the records cannot support is printed as "not recorded".
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import os
import sys
import time
from pathlib import Path

# The smoke-drill / replay-harness rule is toolcall_taxonomy's; share it.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from toolcall_taxonomy import APPARATUS_PREFIXES  # noqa: E402

NOT_RECORDED = "not recorded"
NO_MODEL = "model not recorded"
NO_PHASE = "(no phase)"
_LOOP_OPENERS = ("turn_carry", "turn_carry_rejected")
_CORE_KINDS = ("step_usage", "tool_call", "tool_step_done")

# (row key, label) in report order.
METRICS = (
    ("steps", "steps"),
    ("tool_calls", "tool calls"),
    ("calls_per_step", "tool calls per step"),
    ("wall_s", "wall s"),
    ("model_s", "model s (prefill + decode)"),
    ("prefill_s", "prefill s"),
    ("decode_s", "decode s"),
    ("gap_s", "gap s (wall - model)"),
    ("tool_s", "tool s"),
    ("other_s", "other s (gap - tool)"),
    ("request_overhead_s", "request overhead s"),
    ("first_prompt_tokens", "first-step prompt tokens"),
    ("last_prompt_tokens", "last-step prompt tokens"),
    ("prompt_tokens", "prompt tokens (summed over steps)"),
    ("cached_tokens", "cached tokens"),
    ("cached_share", "cached share"),
    ("completion_tokens", "completion tokens"),
    ("reasoning_chars", "reasoning chars"),
    ("reasoning_chars_per_step", "reasoning chars per step"),
    ("decode_tok_s", "decode tokens/s"),
    ("prefill_tok_s", "prefill tokens/s (uncached)"),
)
# Ratios have no meaningful sum.
_NO_TOTAL = {"calls_per_step", "first_prompt_tokens", "last_prompt_tokens",
             "cached_share", "reasoning_chars_per_step", "decode_tok_s",
             "prefill_tok_s"}


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _total(records: list, key: str):
    """Sum of `key`, or None unless EVERY record carries it."""
    if not all(_num(r.get(key)) for r in records):
        return None
    return sum(r[key] for r in records)


def _ratio(a, b):
    return a / b if a is not None and b else None


def read_events(events: str, skipped: collections.Counter):
    """The records of one events.jsonl, or None when it cannot be read."""
    try:
        with open(events, "rb") as fh:
            lines = fh.read().split(b"\n")
    except OSError:
        skipped["unreadable files"] += 1
        return None
    out = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8"))
            if not (isinstance(rec, dict) and isinstance(rec.get("kind"), str)
                    and _num(rec.get("ts"))):
                raise ValueError("not an event record")
        except ValueError:
            # No newline after the last line: a writer caught mid-append.
            if i == len(lines) - 1:
                skipped["truncated last lines"] += 1
            else:
                skipped["undecodable lines"] += 1
            continue
        out.append(rec)
    return out


def split_loops(records: list) -> list:
    """[(phase, records, stray)] — one entry per `run_agent` loop.

    Records with no `phase` (run-level: `single_mode_done`, PR steps) belong
    to no loop when the file has phased ones: they are `stray`, counted but
    kept out of the wall clock.
    """
    phased = any(r.get("phase") for r in records)
    loops: list = []
    current: dict = {}          # phase -> loop
    stray: list = []
    for rec in records:
        phase = rec.get("phase") or None
        if phased and phase is None:
            stray.append(rec)
            continue
        loop = current.get(phase)
        kind, step = rec["kind"], rec.get("step")
        restart = loop is not None and loop["last_step"] is not None and (
            kind in _LOOP_OPENERS
            or (kind == "step_usage" and _num(step) and step <= loop["last_step"]))
        if loop is None or restart:
            loop = {"phase": phase, "records": [], "last_step": None}
            current[phase] = loop
            loops.append(loop)
        loop["records"].append(rec)
        if kind == "step_usage" and _num(step):
            loop["last_step"] = step
    out = [(lp["phase"] or NO_PHASE, lp["records"], []) for lp in loops]
    if stray:
        if out:
            out[-1] = (out[-1][0], out[-1][1], stray)
        else:
            out.append((NO_PHASE, [], stray))
    return out


def profile_loop(records: list) -> dict:
    """The numbers of one loop. The caller guarantees a `step_usage` record."""
    usage = [r for r in records if r["kind"] == "step_usage"]
    calls = [r for r in records if r["kind"] == "tool_call"]
    first, last = usage[0], usage[-1]
    row: dict = {"steps": len(usage), "tool_calls": len(calls),
                 "calls_per_step": len(calls) / len(usage)}

    # Both zero / absent means the backend reported no timing, not "instant".
    timed = all(_num(u.get("prefill_s")) and _num(u.get("decode_s"))
                and (u["prefill_s"] or u["decode_s"]) for u in usage)
    prefill = _total(usage, "prefill_s") if timed else None
    decode = _total(usage, "decode_s") if timed else None
    model = prefill + decode if timed else None
    request = _total(usage, "request_s")

    # The first record of a loop is normally written AFTER its first model
    # request returns, so timestamps alone miss that request: put it back.
    if _num(first.get("request_s")):
        lead = first["request_s"]
    elif timed:
        lead = first["prefill_s"] + first["decode_s"]
    else:
        lead = None
    stamps = [r["ts"] for r in records]
    row["ts_span_s"] = max(stamps) - min(stamps)
    # Unknown lead (no timing at all): the timestamps alone, a lower bound.
    wall = (max(stamps) - min(stamps) if lead is None
            else max(stamps) - min(min(stamps), first["ts"] - lead))

    tool = None
    if calls:
        tool = _total(calls, "wall_s")
    elif request is not None:       # a new-style record with no tool calls
        tool = 0.0
    gap = wall - model if model is not None else None
    row.update(
        wall_s=wall, wall_has_first_request=lead is not None,
        model_s=model, prefill_s=prefill, decode_s=decode,
        gap_s=gap, tool_s=tool,
        other_s=gap - tool if gap is not None and tool is not None else None,
        request_s=request,
        request_overhead_s=(request - model
                            if request is not None and model is not None
                            else None))

    prompt = _total(usage, "prompt_tokens")
    cached = _total(usage, "cached_tokens")
    completion = _total(usage, "completion_tokens")
    reasoning = _total(usage, "reasoning_chars")
    uncached = (max(prompt - cached, 0)
                if prompt is not None and cached is not None else None)
    row.update(
        first_prompt_tokens=first.get("prompt_tokens"),
        last_prompt_tokens=last.get("prompt_tokens"),
        prompt_tokens=prompt, cached_tokens=cached,
        cached_share=_ratio(cached, prompt),
        completion_tokens=completion, reasoning_chars=reasoning,
        reasoning_chars_per_step=_ratio(reasoning, len(usage)),
        decode_tok_s=_ratio(completion, decode),
        prefill_tok_s=_ratio(uncached, prefill))

    by_count: collections.Counter = collections.Counter()
    by_time: collections.Counter = collections.Counter()
    for c in calls:
        name = str(c.get("name") or "?")
        by_count[name] += 1
        if _num(c.get("wall_s")):
            by_time[name] += c["wall_s"]
    row["tools"] = dict(by_count)
    row["tool_time"] = dict(by_time)
    return row


def step_models(records: list) -> collections.Counter:
    """How many of a loop's `step_usage` records name each model."""
    return collections.Counter(
        r["model"] for r in records
        if r["kind"] == "step_usage" and isinstance(r.get("model"), str)
        and r["model"])


def recorded_model(run_dir: str, cache: dict) -> str:
    """`model` from run.json — of the run, or of the invocation a pass sits in.

    The fallback for loops whose `step_usage` records name none. A session's
    `slot_models` is not used: `/model` can change the choice it recorded.
    """
    dirs = [run_dir]
    parent = os.path.dirname(run_dir)
    if os.path.basename(os.path.dirname(parent)) == "runs":
        dirs.append(parent)
    for d in dirs:
        if d not in cache:
            try:
                with open(os.path.join(d, "run.json"), encoding="utf-8") as fh:
                    cache[d] = json.load(fh).get("model") or None
            except (OSError, ValueError, AttributeError):
                cache[d] = None
        if cache[d]:
            return str(cache[d])
    return NO_MODEL


def _subdirs(d: str, skipped: collections.Counter) -> list:
    try:
        with os.scandir(d) as it:
            return sorted(e.path for e in it if e.is_dir(follow_symlinks=False))
    except FileNotFoundError:
        return []
    except OSError:
        skipped["unreadable directories"] += 1
        return []


def find_event_files(home: str, roots: list, skipped: collections.Counter):
    found: list = []
    for run in _subdirs(os.path.join(home, "runs"), skipped):
        for d in [run, *_subdirs(run, skipped)]:
            found.append(os.path.join(d, "events.jsonl"))

    def _walk_error(_exc):
        skipped["unreadable directories"] += 1

    for root in roots:
        for d, dirs, files in os.walk(root, onerror=_walk_error):
            dirs.sort()
            parent = os.path.dirname(d)
            in_runs = "runs" in (os.path.basename(parent),
                                 os.path.basename(os.path.dirname(parent)))
            if in_runs and "events.jsonl" in files:
                found.append(os.path.join(d, "events.jsonl"))

    seen: set = set()
    for events in found:
        real = os.path.realpath(events)
        if real not in seen and os.path.lexists(events):
            seen.add(real)
            yield events


def collect(home: str, roots: list, days=None, phase=None, model=None,
            include_apparatus: bool = False) -> dict:
    skipped: collections.Counter = collections.Counter()
    rows: list = []
    no_usage: collections.Counter = collections.Counter()
    cache: dict = {}
    files = apparatus = 0
    cutoff = time.time() - days * 86400 if days is not None else None
    for events in find_event_files(home, roots, skipped):
        if cutoff is not None:
            try:
                if os.stat(events).st_mtime < cutoff:
                    continue
            except OSError:
                skipped["unreadable files"] += 1
                continue
        records = read_events(events, skipped)
        if records is None:
            continue
        files += 1
        run_dir = os.path.dirname(events)
        fallback = recorded_model(run_dir, cache)
        loops = split_loops(records)
        if not loops and phase is None and model is None:
            no_usage["empty file"] += 1
        for loop_phase, recs, stray in loops:
            if phase is not None and loop_phase != phase:
                continue
            models = step_models(recs)
            name = models.most_common(1)[0][0] if models else fallback
            if model is not None and (name == NO_MODEL or model not in name):
                continue
            if not any(r["kind"] == "step_usage" for r in recs):
                no_usage[loop_phase] += 1
                continue
            run_id = str(recs[0].get("run_id") or os.path.basename(run_dir))
            if not include_apparatus and run_id.startswith(APPARATUS_PREFIXES):
                apparatus += 1
                continue
            row = profile_loop(recs)
            row.update(
                events=events, run_id=recs[0].get("run_id"), phase=loop_phase,
                model=name, mixed_models=len(models) > 1,
                start_ts=min(r["ts"] for r in recs),
                other_kinds=dict(collections.Counter(
                    r["kind"] for r in [*recs, *stray]
                    if r["kind"] not in _CORE_KINDS)))
            rows.append(row)
    return {"rows": rows, "skipped": skipped, "no_usage": no_usage,
            "files": files, "apparatus": apparatus,
            "include_apparatus": include_apparatus}


def _percentile(values: list, q: float):
    """Nearest rank: always a value that some run really had."""
    ordered = sorted(values)
    return ordered[max(math.ceil(q * len(ordered)) - 1, 0)]


def _fmt(key: str, v) -> str:
    if v is None:
        return NOT_RECORDED
    if key == "cached_share":
        return f"{v:.1%}"
    if key.endswith("_s") and not key.endswith("tok_s"):
        return f"{v:.1f}"
    if isinstance(v, float) and key in ("calls_per_step", "decode_tok_s",
                                        "prefill_tok_s"):
        return f"{v:.2f}" if key == "calls_per_step" else f"{v:.1f}"
    return f"{v:,.0f}"


def _share(rows: list, key: str) -> str:
    have = [r for r in rows if r[key] is not None]
    wall = sum(r["wall_s"] for r in have)
    if not wall:
        return NOT_RECORDED
    return f"{sum(r[key] for r in have) / wall:.1%} ({len(have)} runs)"


def _group_block(phase: str, model: str, rows: list) -> list:
    n = len(rows)
    out = [f"## phase `{phase}` x {model} (n={n})", "",
           "| metric | median | p90 | total | runs with it |",
           "|---|---:|---:|---:|---:|"]
    for key, label in METRICS:
        values = [r[key] for r in rows if r[key] is not None]
        if not values:
            out.append(f"| {label} | {NOT_RECORDED} | | | 0/{n} |")
            continue
        total = "" if key in _NO_TOTAL else _fmt(key, sum(values))
        out.append(f"| {label} | {_fmt(key, _percentile(values, 0.5))} | "
                   f"{_fmt(key, _percentile(values, 0.9))} | {total} | "
                   f"{len(values)}/{n} |")
    tool_n = sum(r["tool_s"] is not None for r in rows)
    req_n = sum(r["request_s"] is not None for r in rows)
    out += [
        "",
        "Share of wall (each over the runs that record it, so the shares "
        "need not add to 100%): "
        f"prefill {_share(rows, 'prefill_s')}; decode {_share(rows, 'decode_s')}; "
        f"tools {_share(rows, 'tool_s')}; other {_share(rows, 'other_s')}; "
        f"undivided gap {_share(rows, 'gap_s')}.",
        "",
        f"Tool time recorded for {tool_n}/{n} runs, request time for "
        f"{req_n}/{n}; for the rest it is only part of the gap.",
        ""]
    count: collections.Counter = collections.Counter()
    spent: collections.Counter = collections.Counter()
    kinds: collections.Counter = collections.Counter()
    for r in rows:
        count.update(r["tools"])
        for name, secs in r["tool_time"].items():
            spent[name] += secs
        kinds.update(r["other_kinds"])
    out.append("Top tools by count: " + (", ".join(
        f"{k} {v}" for k, v in count.most_common(10)) or "none") + ".")
    out.append("Top tools by time (timed calls only): " + (", ".join(
        f"{k} {v:.1f}s" for k, v in spent.most_common(10))
        or NOT_RECORDED) + ".")
    out.append("Other event kinds: " + (", ".join(
        f"{k} {v}" for k, v in kinds.most_common()) or "none") + ".")
    out.append("")
    return out


def render(data: dict, inputs: str) -> str:
    rows, skipped = data["rows"], data["skipped"]
    stamps = [r["start_ts"] for r in rows]
    day = "%Y-%m-%d"
    span = (f"{time.strftime(day, time.localtime(min(stamps)))} to "
            f"{time.strftime(day, time.localtime(max(stamps)))}"
            if stamps else "none")
    per_file = collections.Counter(r["events"] for r in rows)
    several = sum(v > 1 for v in per_file.values())
    no_usage = data["no_usage"]
    counts = ", ".join(
        f"{k} {skipped[k]}" for k in
        ("unreadable files", "unreadable directories", "undecodable lines",
         "truncated last lines"))
    out = [
        "# Turn profile", "",
        f"- inputs: {inputs}",
        f"- event files read: {data['files']}; runs measured: {len(rows)}; "
        f"date range: {span}",
        f"- no usage records (left out): {sum(no_usage.values())}",
        f"- skipped: {counts}",
        "- smoke drills and replay harness ("
        + ", ".join(APPARATUS_PREFIXES) + " run ids): "
        + ("included" if data["include_apparatus"]
           else f"{data['apparatus']} loops left out"),
        "- a run here is one `run_agent` loop. One run_id is usually one loop; "
        f"{several} event files held more than one, split by phase or step "
        "restart. Idle time between loops is not counted.",
        "- wall = first to last record of the loop, plus the first model "
        "request (its record is written after it). Records without a phase "
        "(PR steps, run totals) are outside it.",
        "- wall MISSES the first request (no timing recorded for it) in "
        f"{sum(not r['wall_has_first_request'] for r in rows)} of "
        f"{len(rows)} runs; their wall is a lower bound.",
        "- model: from the loop's step_usage records, else run.json; "
        f"{sum(r['model'] == NO_MODEL for r in rows)} of {len(rows)} runs have "
        "none recorded. Loops whose steps name different models (grouped "
        f"under the most frequent): {sum(r['mixed_models'] for r in rows)}.",
        "- median and p90 are nearest-rank.",
        ""]
    groups: dict = collections.defaultdict(list)
    for r in rows:
        groups[(r["phase"], r["model"])].append(r)
    for key in sorted(groups, key=lambda k: (-len(groups[k]), k)):
        out += _group_block(*key, groups[key])
    return "\n".join(out)


def _tilde(p: str) -> str:
    """Home-relative, so a pasted report does not carry a login name."""
    home = str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home + os.sep) else p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--home", default=str(Path.home() / ".luxe"))
    ap.add_argument("--root", action="append", default=[])
    ap.add_argument("--days", type=float)
    ap.add_argument("--phase")
    ap.add_argument("--model", help="substring of the recorded model name")
    ap.add_argument("--include-apparatus", action="store_true",
                    help="measure smoke drills and replay-harness runs too")
    ap.add_argument("--out")
    ap.add_argument("--json", dest="json_out")
    args = ap.parse_args(argv)

    home = os.path.expanduser(args.home)
    roots = [os.path.expanduser(r) for r in args.root]
    missing = [r for r in roots if not os.path.isdir(r)]
    if missing or not (roots or os.path.isdir(home)):
        for d in missing or [home]:
            print(f"not a directory: {d}", file=sys.stderr)
        return 1
    data = collect(home, roots, args.days, args.phase, args.model,
                   args.include_apparatus)
    inputs = f"home {_tilde(home)}"
    inputs += "".join(f", root {_tilde(r)}" for r in roots)
    inputs += "".join(
        f", --{k} {v}" for k, v in
        (("days", args.days), ("phase", args.phase), ("model", args.model))
        if v is not None)
    inputs += ", --include-apparatus" if args.include_apparatus else ""
    report = render(data, inputs)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(report + "\n")
    else:
        print(report)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump(data["rows"], fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
