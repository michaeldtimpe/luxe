"""Steps with >= 4000 uncached tokens: what they read, and for the unexplained ones, why.

A step reads the results of the previous step's tool calls. It is "explained"
when their bytes/4 is at least half of its uncached tokens (an estimate), and
attributed to the tool with the most bytes in that step.

A second split is exact arithmetic on the server's counts:
uncached = (previous prompt - cached) + (prompt - previous prompt)
         = old content read again     + net new content.
For step 0 the previous prompt is the last step of the previous turn.
"""
import collections

from common import args, load, uncached, rank, header, dump

BIG = 4000
KINDS = ("compaction_", "edit_after_compact", "read_after_compact", "grep_after_compact", "turn_carry",
         "failed_output_shown")

a = args(__doc__)
runs = load(a)
header(a, runs)
total = sum(s["prefill_s"] for r in runs for s in r["steps"])


def events_at(r, step):
    got = []
    for e in r["events"]:
        k = e["kind"]
        if not k.startswith(KINDS):
            continue
        at = 0 if k.startswith("turn_carry") else e.get("step")
        if at == step:
            if k == "compaction_phase_reached":
                k += "(p%d,%d>%d,dropped=%d)" % (e["phase_reached"], e["tokens_before"], e["tokens_after"],
                                                 e["tool_results_dropped"])
            got.append(k)
    return sorted(collections.Counter(got).items())


def fmt(ev):
    return " ".join(k if n == 1 else "%s x%d" % (k, n) for k, n in ev) or "-"


tool_bytes, tool_calls = collections.Counter(), collections.Counter()
for r in runs:
    for cs in r["calls"].values():
        for c in cs:
            tool_bytes[c["name"]] += c["bytes_out"]
            tool_calls[c["name"]] += 1

big = []
rereads_all = []       # every step N >= 1: old content read again
for r in runs:
    for n, s in enumerate(r["steps"]):
        prev = r["steps"][n - 1] if n else (r["prev_run"]["steps"][-1] if r["prev_run"] else None)
        compacted = any(e["kind"] == "compaction_phase_reached" and e["step"] == n for e in r["events"])
        if n and not compacted:
            rereads_all.append(max(prev["prompt_tokens"] - s["cached_tokens"], 0))
        if uncached(s) < BIG:
            continue
        calls = r["calls"].get(n - 1, []) if n else []
        by_tool = collections.Counter()
        for c in calls:
            by_tool[c["name"]] += c["bytes_out"]
        nbytes = sum(by_tool.values())
        top = by_tool.most_common(1)[0][0] if by_tool else None
        b = {"run": "%s t%02d %s" % (r["cell"], r["turn"], r["id"]), "step": n, "uncached": uncached(s),
             "prompt": s["prompt_tokens"], "cached": s["cached_tokens"], "prefill_s": s["prefill_s"],
             "prev_prompt": prev["prompt_tokens"] if prev else None,
             "prev_completion": prev["completion_tokens"] if prev else None,
             "prev_bytes": nbytes, "prev_top": top, "explained": nbytes / 4 >= 0.5 * uncached(s),
             "compaction_n": compacted,
             "carry": any(e["kind"] == "turn_carry" for e in r["events"]),
             "carry_rejected": any(e["kind"] == "turn_carry_rejected" for e in r["events"]),
             "ev_prev": fmt(events_at(r, n - 1)) if n else "-", "ev": fmt(events_at(r, n))}
        if prev:
            b["reread"] = prev["prompt_tokens"] - s["cached_tokens"]
            b["new"] = s["prompt_tokens"] - prev["prompt_tokens"]
        big.append(b)

out = {"total_prefill_s": total, "tool_bytes": dict(tool_bytes), "tool_calls": dict(tool_calls)}
secs = lambda g: sum(b["prefill_s"] for b in g)


def line(name, g):
    print("%-58s %5d %8.0f %6.1f%%" % (name, len(g), secs(g), 100 * secs(g) / total))
    return {"class": name, "steps": len(g), "prefill_s": secs(g), "share": secs(g) / total}


print("\nbytes_out and calls per tool, all steps")
for t, v in tool_bytes.most_common():
    print("%-16s %6d calls %11d bytes  mean %6.0f" % (t, tool_calls[t], v, v / tool_calls[t]))

gb = sorted(c["bytes_out"] for r in runs for cs in r["calls"].values() for c in cs if c["name"] == "grep")
if gb:
    g = {"calls": len(gb), "median": rank(gb, .5), "p90": rank(gb, .9), "p99": rank(gb, .99), "max": gb[-1]}
    for cut in (8192, 16384, 32000):
        over = [x for x in gb if x >= cut]
        g["ge_%d" % cut] = {"calls": len(over), "byte_share": sum(over) / sum(gb),
                            "bytes_above": sum(x - cut for x in over)}
    out["grep_sizes"] = g
    print("\ngrep result sizes: calls %(calls)d median %(median)d p90 %(p90)d p99 %(p99)d max %(max)d" % g)
    for cut in (8192, 16384, 32000):
        o = g["ge_%d" % cut]
        print("  >= %5d bytes: %d calls, %.1f%% of grep bytes, %d bytes above the cut" % (
            cut, o["calls"], 100 * o["byte_share"], o["bytes_above"]))

print("\nbig steps (uncached >= %d), by the previous step's tool results" % BIG)
print("%-58s %5s %8s %7s" % ("class", "steps", "prefill", "share"))
table = [line("all big steps", big)]
ex = collections.defaultdict(list)
for b in big:
    if b["explained"]:
        ex[b["prev_top"]].append(b)
for t, g in sorted(ex.items(), key=lambda kv: -secs(kv[1])):
    table.append(line("explained: %s" % t, g))
un = [b for b in big if not b["explained"]]
table.append(line("not explained", un))
un_top = collections.defaultdict(list)
for b in un:
    un_top[b["prev_top"] or ("none (step 0)" if b["step"] == 0 else "none")].append(b)
for t, g in sorted(un_top.items(), key=lambda kv: -secs(kv[1])):
    table.append(line("not explained, previous top tool: %s" % t, g))
out["classes"] = table

print("\nold content read again at ordinary steps (N>=1, no compaction record at N): n=%d median=%d p90=%d p99=%d"
      % (len(rereads_all), rank(rereads_all, .5), rank(rereads_all, .9), rank(rereads_all, .99)))


def cause(b):
    half = 0.5 * b["uncached"]
    if b["prev_prompt"] is None:
        return "first turn of a session: nothing cached before it"
    if b["compaction_n"] and b["reread"] >= half:
        return "compaction at this step rewrote old content"
    if b["step"] == 0:
        if b["carry"]:
            return "turn start, carried: " + ("old content read again" if b["reread"] >= half else "new content")
        return "turn start, no turn_carry record: history not carried"
    if b["reread"] >= half:
        return "old content read again, no compaction record (unknown)"
    if b["compaction_n"]:
        return "compaction at this step, mostly new content"
    if b["prev_bytes"] / 4 >= half:
        return "previous step's tool results"
    if b["prev_completion"] >= half:
        return "previous step's own output (reasoning and call arguments)"
    if b["prev_completion"] + b["prev_bytes"] / 4 >= half:
        return "own output plus tool results together"
    return "new content larger than both estimates (unknown)"


for b in big:
    b["cause"] = cause(b)
for label, group in (("not explained", un), ("all big steps", big)):
    print("\ncause, %s" % label)
    c = collections.defaultdict(list)
    for b in group:
        c[b["cause"]].append(b)
    out["causes_" + label.replace(" ", "_")] = [line(k, g) for k, g in sorted(c.items(), key=lambda kv: -secs(kv[1]))]
    # The split is exact only where history was not rewritten: compaction also REMOVES old tokens.
    w = [b for b in group if "reread" in b and not b["compaction_n"]]
    tu = sum(b["uncached"] for b in w)
    old = sum(b["reread"] for b in w)
    print("token split over %d steps with a previous prompt and no compaction record: uncached %d = read again %d "
          "(%.1f%%) + net new %d" % (len(w), tu, old, 100 * old / tu if tu else 0, tu - old))
    out["split_" + label.replace(" ", "_")] = {"steps": len(w), "uncached": tu, "read_again": old}

print("\nevery step with a compaction record, whatever its size")
comp = []
for r in runs:
    for e in r["events"]:
        if e["kind"] == "compaction_phase_reached":
            n = e["step"]
            if n < len(r["steps"]):
                comp.append((r["steps"][n], e))
cs = sum(s["prefill_s"] for s, _ in comp)
print("records %d, prefill %.0f s (%.1f%% of all), median uncached %d, median prompt %d, median cached %d" % (
    len(comp), cs, 100 * cs / total, rank([uncached(s) for s, _ in comp], .5),
    rank([s["prompt_tokens"] for s, _ in comp], .5), rank([s["cached_tokens"] for s, _ in comp], .5)))
print("phase reached: %s; uncached >= %d: %d; uncached < 500: %d" % (
    sorted(collections.Counter(e["phase_reached"] for _, e in comp).items()), BIG,
    sum(uncached(s) >= BIG for s, _ in comp), sum(uncached(s) < 500 for s, _ in comp)))
print("by window: records, prefill s, share of that window's prefill")
for w in ("w128", "w256", "w512"):
    g = [r for r in runs if "/%s-" % w in r["cell"]]
    t = sum(s["prefill_s"] for r in g for s in r["steps"])
    c = [r["steps"][e["step"]]["prefill_s"] for r in g for e in r["events"]
         if e["kind"] == "compaction_phase_reached" and e["step"] < len(r["steps"])]
    print("  %s: %d records, %.0f s, %.1f%%" % (w, len(c), sum(c), 100 * sum(c) / t if t else 0))
out["compaction_steps"] = {"records": len(comp), "prefill_s": cs, "share": cs / total,
                           "runs_with_one": sum(any(e["kind"] == "compaction_phase_reached" for e in r["events"])
                                                for r in runs)}
print("runs with at least one record: %d of %d" % (out["compaction_steps"]["runs_with_one"], len(runs)))

print("\nexplained steps where half or more of the uncached tokens were old content: %d of %d (%.0f s)" % (
    sum(b["explained"] and b.get("reread", 0) >= .5 * b["uncached"] for b in big),
    sum(b["explained"] for b in big),
    secs([b for b in big if b["explained"] and b.get("reread", 0) >= .5 * b["uncached"]])))

print("\nevery not-explained step (ev = events at that step)")
print("%-44s %4s %7s %7s %7s %7s %7s %6s %6s | %s | %s | %s" % (
    "run", "step", "prompt", "cached", "prevpr", "again", "new", "prevct", "prevB", "ev N-1", "ev N", "cause"))
for b in un:
    print("%-44s %4d %7d %7d %7s %7s %7s %6s %6d | %s | %s | %s" % (
        b["run"], b["step"], b["prompt"], b["cached"], b["prev_prompt"], b.get("reread"), b.get("new"),
        b["prev_completion"] if b["step"] else "-", b["prev_bytes"], b["ev_prev"], b["ev"], b["cause"]))
out["big_steps"] = big
dump(a, out)
