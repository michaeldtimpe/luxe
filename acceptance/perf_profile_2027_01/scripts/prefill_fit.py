"""Prefill seconds against uncached and total prompt tokens, per model step."""
from common import args, load, uncached, rank, header, dump

a = args(__doc__)
runs = load(a)
header(a, runs)
S = [s for r in runs for s in r["steps"]]
total = sum(s["prefill_s"] for s in S)
out = {"runs": len(runs), "steps": len(S), "prefill_s": total}


def bins(title, rows, key, edges, names, p90=False):
    print("\n" + title)
    print("%-12s %6s %14s %10s %14s" % ("bin", "n", "median prefill", "p90", "median prompt" if not p90 else ""))
    res = []
    for lo, hi, name in zip(edges, edges[1:], names):
        g = [s for s in rows if lo <= key(s) < hi]
        row = {"bin": name, "n": len(g), "median_prefill_s": rank([s["prefill_s"] for s in g], .5),
               "p90_prefill_s": rank([s["prefill_s"] for s in g], .9),
               "median_prompt": rank([s["prompt_tokens"] for s in g], .5)}
        res.append(row)
        print("%-12s %6d %14s %10s %14s" % (name, len(g), row["median_prefill_s"], row["p90_prefill_s"],
                                            "" if p90 else row["median_prompt"]))
    return res


INF = float("inf")
out["by_uncached"] = bins("(a) by uncached tokens", S, uncached,
                          [0, 200, 500, 1000, 2000, 4000, 8000, 16000, INF],
                          ["0-200", "200-500", "500-1000", "1000-2000", "2000-4000", "4000-8000",
                           "8000-16000", "16000+"])
out["by_prompt_small"] = bins("(b) steps with uncached < 500, by prompt tokens",
                              [s for s in S if uncached(s) < 500], lambda s: s["prompt_tokens"],
                              [0, 40000, 80000, 120000, 160000, 220000, INF],
                              ["0-40K", "40-80K", "80-120K", "120-160K", "160-220K", "220K+"], p90=True)


def solve(m, v):
    n = len(v)
    m = [row[:] + [x] for row, x in zip(m, v)]
    for c in range(n):
        p = max(range(c, n), key=lambda i: abs(m[i][c]))
        m[c], m[p] = m[p], m[c]
        for i in range(n):
            if i != c:
                f = m[i][c] / m[c][c]
                m[i] = [x - f * y for x, y in zip(m[i], m[c])]
    return [m[i][n] / m[i][i] for i in range(n)]


X = [(1.0, uncached(s) / 1000.0, s["prompt_tokens"] / 1000.0) for s in S]
y = [s["prefill_s"] for s in S]
coef = solve([[sum(x[i] * x[j] for x in X) for j in range(3)] for i in range(3)],
             [sum(x[i] * v for x, v in zip(X, y)) for i in range(3)])
mean = total / len(y)
res = sum((v - sum(c * x for c, x in zip(coef, row))) ** 2 for row, v in zip(X, y))
r2 = 1 - res / sum((v - mean) ** 2 for v in y)
terms = [coef[i] * sum(x[i] for x in X) for i in range(3)]
print("\n(c) prefill_s = a + b*uncached/1000 + c*prompt/1000")
print("a=%.4f b=%.4f c=%.5f R2=%.4f" % (coef[0], coef[1], coef[2], r2))
print("total prefill %.0f s = constant %.0f + uncached term %.0f + prompt-size term %.0f"
      % (total, terms[0], terms[1], terms[2]))
out["fit"] = {"a": coef[0], "b": coef[1], "c": coef[2], "r2": r2, "constant_s": terms[0],
              "uncached_term_s": terms[1], "prompt_term_s": terms[2]}

zero = sum(r["steps"][0]["prefill_s"] for r in runs)
k = int(round(0.05 * len(S)))
slow = sorted(S, key=lambda s: -s["prefill_s"])[:k]
slow_s = sum(s["prefill_s"] for s in slow)
out["step0"] = {"s": zero, "share": zero / total}
out["slowest5"] = {"n": k, "s": slow_s, "share": slow_s / total,
                   "median_uncached": rank([uncached(s) for s in slow], .5),
                   "median_prompt": rank([s["prompt_tokens"] for s in slow], .5)}
print("\n(d) step 0 of each run: %.0f s, %.1f%% of prefill" % (zero, 100 * zero / total))
print("slowest 5%% (%d steps): %.0f s, %.1f%% of prefill; median uncached %d, median prompt %d"
      % (k, slow_s, 100 * slow_s / total, out["slowest5"]["median_uncached"], out["slowest5"]["median_prompt"]))
print("steps with uncached < 500: %d; all-step prompt median %d" % (
    sum(uncached(s) < 500 for s in S), rank([s["prompt_tokens"] for s in S], .5)))
print("smallest step-0 prompt: %d; steps with prompt >= 60000: %d of %d" % (
    min(r["steps"][0]["prompt_tokens"] for r in runs), sum(s["prompt_tokens"] >= 60000 for s in S), len(S)))
dump(a, out)
