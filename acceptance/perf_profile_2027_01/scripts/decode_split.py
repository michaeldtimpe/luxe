"""Decode side: completion tokens, reasoning, decode speed, tool steps against final answers."""
import collections

from common import args, load, rank, header, dump

a = args(__doc__)
runs = load(a)
header(a, runs)
S = []
for r in runs:
    last = len(r["steps"]) - 1
    for n, s in enumerate(r["steps"]):
        names = {c["name"] for c in r["calls"].get(n, [])}
        if not names:
            kind = "final answer (last step, no tool call)" if n == last else "no tool call, not last"
        elif names & {"write_file", "edit_file"}:
            kind = "tool step: writes or edits a file"
        elif "bash" in names:
            kind = "tool step: bash, no write"
        else:
            kind = "tool step: reads and searches only"
        S.append(dict(s, kind_=kind, last_=n == last))
out = {"runs": len(runs), "steps": len(S)}

comp = [s["completion_tokens"] for s in S]
reas = [s["reasoning_chars"] for s in S]
dec = sum(s["decode_s"] for s in S)
est = sum(reas) / 4
out.update(completion_median=rank(comp, .5), completion_p90=rank(comp, .9), completion_total=sum(comp),
           reasoning_chars_median=rank(reas, .5), reasoning_chars_p90=rank(reas, .9),
           reasoning_chars_total=sum(reas), reasoning_est_share=est / sum(comp), decode_s=dec,
           decode_tok_s=sum(comp) / dec,
           decode_tok_s_median_step=rank([s["completion_tokens"] / s["decode_s"] for s in S if s["decode_s"]], .5),
           steps_reasoning_zero=sum(not x for x in reas),
           steps_est_over_completion=sum(s["reasoning_chars"] / 4 > s["completion_tokens"] for s in S))
for k, v in out.items():
    print("%-28s %s" % (k, round(v, 3) if isinstance(v, float) else v))

order = sorted(S, key=lambda s: -s["completion_tokens"])
k = int(round(.1 * len(S)))
out["top10pct_decode_share"] = sum(s["decode_s"] for s in order[:k]) / dec
print("largest 10%% of steps by completion tokens carry %.1f%% of decode seconds" % (100 * out["top10pct_decode_share"]))


def row(name, g):
    c = sum(s["completion_tokens"] for s in g)
    d = sum(s["decode_s"] for s in g)
    r = {"class": name, "steps": len(g), "decode_s": d, "share": d / dec, "completion": c,
         "median_completion": rank([s["completion_tokens"] for s in g], .5),
         "p90_completion": rank([s["completion_tokens"] for s in g], .9),
         "reasoning_est_share": sum(s["reasoning_chars"] for s in g) / 4 / c if c else None,
         "tok_s": c / d if d else None}
    print("%-42s %5d %8.0f %6.1f%% %7s %7s %6.0f%% %6.1f" % (
        name, r["steps"], d, 100 * r["share"], r["median_completion"], r["p90_completion"],
        100 * r["reasoning_est_share"], r["tok_s"]))
    return r


print("\n%-42s %5s %8s %7s %7s %7s %7s %6s" % ("class", "steps", "decode_s", "share", "med ct", "p90 ct", "reas~", "tok/s"))
groups = collections.defaultdict(list)
for s in S:
    groups[s["kind_"]].append(s)
rows = [row("all steps ending in a tool call", [s for s in S if s["kind_"].startswith("tool step")])]
rows += [row(k, g) for k, g in sorted(groups.items())]
rows.append(row("last step of each run (any kind)", [s for s in S if s["last_"]]))
out["by_class"] = rows
dump(a, out)
