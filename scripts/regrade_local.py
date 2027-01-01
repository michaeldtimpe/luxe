#!/usr/bin/env python
"""Re-grade an acceptance run against the *current* grader without re-running luxe.

The agent loop is what's slow (60-120 min per 10-fixture sweep); the grader
itself takes seconds. Every fixture's pushed branch lives in the local cache
at the path `Fixture.repo_url` points to, so we can:

    1. Read each fixture's <output>/<variant>/<fixture>/state.json for run_id
       and head_sha_used (the commit the bench graded; recorded since
       2026-10-22).
    2. Clone the cache repo into a private mkdtemp dir (local clone — sub-second).
    3. Check out head_sha_used. If the cache no longer has that commit,
       rebuild it from the run's diff.patch on base_sha; if neither exists
       the run is UNREGRADABLE (excluded from the totals).
    4. Runs recorded before head_sha_used existed fall back to
       ~/.luxe/runs/<run_id>/pr_state.json's branch_name and
       origin/<branch_name>, flagged ATTRIBUTION UNVERIFIED: bench branch
       names are reused once pruned, so that branch may hold a later run's
       commit. A recorded branch missing from the cache is UNREGRADABLE,
       never graded at base_sha.
    5. Call grade_fixture() directly with that worktree.
    6. Write result_regraded.json next to the original.

Sister of scripts/_archive/regrade_phase2.py (which fetches PR state from GitHub via
gh). This one works with the offline-cache fixture setup introduced
2026-05-01: every fixture's repo_url is a local path, every push lands in
that local repo's branch list.

Usage:
  python scripts/regrade_local.py --output acceptance/v1_temp0_probe_b
  python scripts/regrade_local.py --output acceptance/v1_temp0_probe_b --id <fixture>
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from benchmarks.maintain_suite.grade import (  # noqa: E402
    Fixture,
    fixture_passed,
    grade_fixture,
)
from benchmarks.maintain_suite.fixtures import (  # noqa: E402
    load_fixtures as _load_fixtures,
)
from luxe.citations import lint_report  # noqa: E402


def _run(cmd: list[str], cwd: Path | None = None) -> tuple[int, str]:
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True, check=False)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def load_fixtures() -> dict[str, Fixture]:
    """{fixture_id: Fixture} via the shared, host-remapping loader — the
    literal fixtures.yaml path is another host's home on this one."""
    return {f.id: f for f in _load_fixtures()}


def _pushed_branch_for(run_id: str) -> str:
    """Look up the branch the agent loop pushed for a given luxe_run_id.
    Empty string means no branch was pushed (e.g. stuck-loop run)."""
    p = Path.home() / ".luxe" / "runs" / run_id / "pr_state.json"
    if not p.is_file():
        return ""
    try:
        d = json.loads(p.read_text())
    except json.JSONDecodeError:
        return ""
    return str(d.get("branch_name", ""))


class Unregradable(RuntimeError):
    """The run's graded state cannot be reconstructed from the cache."""


def _prepare_worktree(fixture: Fixture, branch: str, dest: Path,
                      had_diff: bool, head_sha: str = "",
                      patch: Path | None = None,
                      base_sha: str = "") -> str:
    """Local-clone the fixture's repo to `dest` and check out the state the
    bench graded. Returns how that state was attributed:

      "sha"               the run's recorded head_sha_used
      "patch"             head_sha_used is gone from the cache; rebuilt from
                          the run's diff.patch on base_sha
      "unverified-branch" no recorded sha (pre-2026-10-22 run):
                          origin/<branch>, which a later run may have reused
      "base"              no branch and no diff — base_sha is the graded state

    Raises Unregradable instead of quietly grading base_sha (or a reused
    branch) when the state to grade is gone: a recorded sha with neither the
    commit nor a diff.patch, a branch recorded in pr_state.json but absent
    from the cache (push failed, or pruned), or no branch at all for a run
    whose original grade saw a diff. Grading base_sha there scored "the
    model changed nothing" — a fabricated FAIL counted into the totals.
    """
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    rc, out = _run(["git", "clone", "--quiet", "--local", fixture.repo_url, str(dest)])
    if rc != 0:
        raise Unregradable(f"clone of {fixture.repo_url} failed: {out.strip()[:200]}")
    if head_sha:
        rc, _ = _run(["git", "checkout", "-q", "--detach", head_sha], cwd=dest)
        if rc == 0:
            return "sha"
        if patch is None or not patch.is_file():
            raise Unregradable(f"recorded head {head_sha[:12]} not in "
                               f"{fixture.repo_url} and no diff.patch")
        _apply_patch(dest, base_sha or fixture.base_sha, patch)
        return "patch"
    if not branch:
        if had_diff:
            raise Unregradable("no pushed branch recorded, but the original "
                               "grade saw a diff — nothing to regrade")
        if fixture.base_sha:
            rc, out = _run(["git", "checkout", "-q", fixture.base_sha], cwd=dest)
            if rc != 0:
                raise Unregradable(f"checkout {fixture.base_sha} failed: {out.strip()[:200]}")
        return "base"
    rc, out = _run(["git", "checkout", "-q", f"origin/{branch}"], cwd=dest)
    if rc != 0:
        raise Unregradable(f"branch {branch} not in {fixture.repo_url} "
                           "(push failed or pruned)")
    return "unverified-branch"


def _apply_patch(dest: Path, base_sha: str, patch: Path) -> None:
    """Rebuild the graded commit: base_sha + the run's diff.patch, committed
    (grade_fixture diffs base_sha..HEAD, so the change must be a commit)."""
    if not base_sha:
        raise Unregradable("diff.patch present but no base_sha to apply it to")
    rc, out = _run(["git", "checkout", "-q", "--detach", base_sha], cwd=dest)
    if rc != 0:
        raise Unregradable(f"checkout {base_sha} failed: {out.strip()[:200]}")
    if patch.stat().st_size == 0:
        return  # the graded change was empty: base_sha IS the graded state
    rc, out = _run(["git", "apply", "--index", "--binary", str(patch)], cwd=dest)
    if rc != 0:
        raise Unregradable(f"diff.patch does not apply on {base_sha[:12]}: "
                           f"{out.strip()[:200]}")
    rc, out = _run(["git", "-c", "user.name=regrade_local",
                    "-c", "user.email=regrade_local@localhost",
                    "-c", "commit.gpgsign=false",
                    "commit", "-q", "--no-verify", "-m", "regrade: diff.patch"],
                   cwd=dest)
    if rc != 0:
        raise Unregradable(f"commit of diff.patch failed: {out.strip()[:200]}")


def regrade_one(result_path: Path, fixtures: dict[str, Fixture]) -> dict:
    """Re-grade one fixture against the current grader. Writes
    result_regraded.json next to result_path. Returns a row summary."""
    raw = json.loads(result_path.read_text())
    fixture_id = raw.get("fixture_id", "")
    if fixture_id not in fixtures:
        return {"fixture_id": fixture_id, "skipped": "not in fixtures.yaml"}

    fixture = fixtures[fixture_id]
    state_path = result_path.with_name("state.json")
    state = {}
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text())
        except json.JSONDecodeError:
            pass
    run_id = str(state.get("luxe_run_id", ""))
    branch = _pushed_branch_for(run_id) if run_id else ""
    head_sha = str(state.get("head_sha_used", ""))
    base_sha = str(state.get("base_sha_used", ""))

    # A private temp dir per call — a fixed /tmp/regrade-<id> collided
    # between concurrent regrades and was never cleaned up.
    tmp = Path(tempfile.mkdtemp(prefix=f"regrade-{fixture_id}-"))
    try:
        return _regrade_in(tmp / "repo", raw, fixture, run_id, branch,
                           result_path, head_sha=head_sha, base_sha=base_sha)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _regrade_in(worktree: Path, raw: dict, fixture: Fixture, run_id: str,
                branch: str, result_path: Path, *, head_sha: str = "",
                base_sha: str = "") -> dict:
    fixture_id = fixture.id
    # Carry over agent-loop outputs we don't recompute: pr_url, pr_opened.
    # The grader's responsibility is the *grading* logic; the agent-loop's
    # responsibility was the diff and PR cycle, treated as ground truth.
    pr_url = str(raw.get("pr_url", ""))
    pr_opened = bool(raw.get("pr_opened", False))
    try:
        attribution = _prepare_worktree(
            fixture, branch, worktree,
            had_diff=bool(raw.get("diff_produced")), head_sha=head_sha,
            patch=result_path.with_name("diff.patch"), base_sha=base_sha)
    except Unregradable as e:
        return {"fixture_id": fixture_id, "unregradable": str(e),
                "branch": branch, "head_sha": head_sha}
    if attribution == "unverified-branch":
        print(f"  ! {fixture_id}: no recorded head sha — graded origin/{branch}; "
              "ATTRIBUTION UNVERIFIED (bench branch names are reused)",
              file=sys.stderr, flush=True)

    # Re-run the citation linter against the original synthesizer.md if we
    # can find it. Falls back to stored counts if the run dir is gone or
    # the synthesizer was never written. Re-running here is what makes
    # sidecar regrade actually validate citation-linter changes — without
    # this, edits to src/luxe/citations.py can't be tested without a fresh
    # bench run.
    cit_unres = int(raw.get("citations_unresolved", 0))
    cit_total = int(raw.get("citations_total", 0))
    synth_path = Path.home() / ".luxe" / "runs" / run_id / "synthesizer.md"
    if synth_path.is_file():
        try:
            report_text = synth_path.read_text()
            lint = lint_report(report_text, worktree, base_sha=fixture.base_sha)
            cit_unres = len(lint.unresolved)
            cit_total = len(lint.citations)
        except (OSError, RuntimeError):
            pass  # fall back to stored counts

    new_result = grade_fixture(
        fixture, worktree,
        pr_url=pr_url,
        pr_opened=pr_opened,
        citations_unresolved=cit_unres,
        citations_total=cit_total,
        base_sha=fixture.base_sha,
    )

    out_path = result_path.with_name("result_regraded.json")
    out_path.write_text(json.dumps(asdict(new_result), indent=2))

    return {
        "fixture_id": fixture_id,
        "v1_passed": fixture_passed(raw.get("score", 0),
                                    skipped=raw.get("skipped", False),
                                    error=raw.get("error", "")),
        "v1_score": int(raw.get("score", 0)),
        "v2_passed": new_result.passed,
        "v2_score": new_result.score,
        "v1_outcome_passed": raw.get("expected_outcome_passed"),
        "v2_outcome_passed": new_result.expected_outcome_passed,
        "v1_outcome_detail": str(raw.get("expected_outcome_detail", ""))[:120],
        "v2_outcome_detail": new_result.expected_outcome_detail[:120],
        "v1_diff_add": int(raw.get("diff_additions", 0)),
        "v1_diff_del": int(raw.get("diff_deletions", 0)),
        "v2_diff_add": new_result.diff_additions,
        "v2_diff_del": new_result.diff_deletions,
        "v1_gates": [g.get("name", g.get("gate", "")) for g in raw.get("gates_triggered", [])],
        "v2_gates": [g.get("name", g.get("gate", "")) for g in new_result.gates_triggered],
        "branch": branch,
        "head_sha": head_sha,
        "attribution": attribution,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--output", type=Path, required=True,
                    help="acceptance/<run> dir to re-grade")
    ap.add_argument("--id", action="append", default=[],
                    help="Restrict to specific fixture_id(s) (repeatable)")
    args = ap.parse_args()

    if not args.output.is_dir():
        print(f"[error] {args.output} not a directory", file=sys.stderr)
        return 2

    fixtures = load_fixtures()
    rows: list[dict] = []
    for result_path in sorted(args.output.rglob("result.json")):
        fixture_id = result_path.parent.name
        if args.id and fixture_id not in args.id:
            continue
        print(f"  re-grading {fixture_id} ...", flush=True)
        rows.append(regrade_one(result_path, fixtures))

    if not rows:
        print("[warn] no fixtures re-graded", file=sys.stderr)
        return 1

    # Comparison table.
    print(f"\n━━━ Re-grade comparison (v1 = stored result.json, v2 = current grader)")
    header = (f"  {'fixture':45s}  {'v1':>5}  {'v2':>5}  "
              f"{'add Δ':>10}  {'del Δ':>10}  {'gates Δ':<35}")
    print(header)
    print(f"  {'-' * (len(header) - 2)}")
    for r in rows:
        if r.get("skipped"):
            print(f"  {r['fixture_id']:45s}  SKIP   {r['skipped']}")
            continue
        if r.get("unregradable"):
            print(f"  {r['fixture_id']:45s}  UNREGRADABLE  {r['unregradable']}")
            continue
        v1 = f"{r['v1_score']}{'P' if r['v1_passed'] else 'F'}"
        v2 = f"{r['v2_score']}{'P' if r['v2_passed'] else 'F'}"
        add_d = f"{r['v1_diff_add']}→{r['v2_diff_add']}"
        del_d = f"{r['v1_diff_del']}→{r['v2_diff_del']}"
        gates_v1 = ",".join(r["v1_gates"]) or "—"
        gates_v2 = ",".join(r["v2_gates"]) or "—"
        gates_d = f"{gates_v1} → {gates_v2}"
        flag = ("  [ATTRIBUTION UNVERIFIED]"
                if r.get("attribution") == "unverified-branch" else "")
        print(f"  {r['fixture_id']:45s}  {v1:>5}  {v2:>5}  "
              f"{add_d:>10}  {del_d:>10}  {gates_d:<35}{flag}")

    real_rows = [r for r in rows
                 if not r.get("skipped") and not r.get("unregradable")]
    v1p = sum(1 for r in real_rows if r["v1_passed"])
    v2p = sum(1 for r in real_rows if r["v2_passed"])
    print(f"\n  totals: v1 PASS = {v1p}/{len(real_rows)}, v2 PASS = {v2p}/{len(real_rows)}")
    n_unreg = sum(1 for r in rows if r.get("unregradable"))
    if n_unreg:
        print(f"  excluded: {n_unreg} UNREGRADABLE (graded state not in the cache)")
    n_unver = sum(1 for r in real_rows if r.get("attribution") == "unverified-branch")
    if n_unver:
        print(f"  WARNING: {n_unver}/{len(real_rows)} ATTRIBUTION UNVERIFIED — graded "
              "origin/<branch> for runs that predate head_sha_used; a reused "
              "branch name may hold another run's commit. Hand-verify via the "
              "reflog before trusting these rows.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
