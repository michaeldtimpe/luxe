"""Shared loader for the profile scripts. Standard library only, read-only.

--root is the long-session results folder, laid out as
<root>/<session>/<arm>-rep<N>[.partial-<t>]/luxe-home/runs/<run_id>/events.jsonl.
One events.jsonl is one turn of one session (a "run"). The session folder
"luxe" is shown as "refactor", the other one as "feature".
"""
import argparse
import collections
import glob
import json
import math
import os



def args(doc):
    p = argparse.ArgumentParser(description=doc)
    p.add_argument("--root", required=True)
    p.add_argument("--session", default="all", choices=["all", "feature", "refactor"])
    p.add_argument("--no-partial", action="store_true", help="leave out interrupted cells")
    p.add_argument("--json", help="also write the numbers here")
    return p.parse_args()


def load(a):
    runs = []
    for f in sorted(glob.glob(os.path.join(a.root, "*", "*", "luxe-home", "runs", "*", "events.jsonl"))):
        parts = os.path.relpath(f, a.root).split(os.sep)
        session, cell = "refactor" if parts[0] == "luxe" else "feature", parts[1]
        partial = ".partial-" in cell
        if (a.session != "all" and session != a.session) or (a.no_partial and partial):
            continue
        with open(f) as fh:
            ev = [json.loads(line) for line in fh if line.strip()]
        steps = [e for e in ev if e["kind"] == "step_usage"]
        if not steps:
            continue
        assert [s["step"] for s in steps] == list(range(len(steps))), f
        calls = collections.defaultdict(list)
        for e in ev:
            if e["kind"] == "tool_call":
                calls[e["step"]].append(e)
        cell_name = cell.split(".partial-")[0] + (".partial" if partial else "")
        runs.append({"cell": "%s/%s" % (session, cell_name), "id": parts[-2], "events": ev,
                     "steps": steps, "calls": calls, "t0": ev[0]["ts"]})
    # Turn order within a session: the previous turn is the previous run of the same cell.
    runs.sort(key=lambda r: (r["cell"], r["t0"]))
    prev = None
    for r in runs:
        same = prev is not None and prev["cell"] == r["cell"]
        r["turn"] = prev["turn"] + 1 if same else 1
        r["prev_run"] = prev if same else None
        prev = r
    return runs


def uncached(s):
    return s["prompt_tokens"] - s["cached_tokens"]


def rank(values, q):
    """Nearest-rank quantile, the rule turn_profile.py uses."""
    v = sorted(values)
    return v[max(math.ceil(q * len(v)) - 1, 0)] if v else None


def header(a, runs):
    n = sum(len(r["steps"]) for r in runs)
    print("set: session=%s partial=%s runs=%d steps=%d" % (
        a.session, "left out" if a.no_partial else "included", len(runs), n))


def dump(a, obj):
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(obj, fh, indent=1)
