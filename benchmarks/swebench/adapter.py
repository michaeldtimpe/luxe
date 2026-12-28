"""SWE-bench Verified instance → luxe maintain CLI invocation + diff extraction.

PRELIMINARY (2026-05-03). Does NOT include the Docker harness step —
that's `harness.py` (deferred until decision point #1 in the plan
confirms Docker availability). This module produces `predictions.json`
in the SWE-bench harness format, which the harness step then consumes.

Workflow per instance:
1. Ensure a local clone exists at `<work_dir>/<instance_id>/repo`.
2. Reset to `base_commit` (hard) — start from the canonical pre-fix state.
3. Invoke `python -m luxe.cli maintain <repo> <goal> --task bugfix --yes
   --keep-loaded --no-pr` — the agent makes changes and stops at "diff
   produced" (no PR push). The `--no-pr` flag short-circuits the PR step
   for SWE-bench mode (deferred small-CLI-edit; until then we tolerate
   the gh-create failure as in offline mode).
4. Capture `git diff <base_commit> HEAD` as the model_patch.
5. Append a row to predictions.json: `{"instance_id": ..., "model_patch": ...,
   "model_name_or_path": ...}`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from luxe.scratch import SCRATCH_GLOBS, is_scratch, is_scratch_at  # noqa: F401

from .fixtures import SweBenchInstance


@dataclass
class SweBenchInvocationResult:
    instance_id: str
    model_patch: str = ""
    wall_s: float = 0.0
    rc: int = 0
    stdout_log: str = ""
    stderr_log: str = ""
    error: str = ""
    # The `luxe maintain` run id (parsed from its stdout banner), so a
    # diagnosis can open ~/.luxe/runs/<id>/ directly. "" when not found.
    luxe_run_id: str = ""
    # --image-exec only: scratch files removed before diff extraction.
    scratch_stripped: tuple[str, ...] = ()
    # --review-of only: whether the reviewer left a different patch.
    review_changed: bool | None = None
    # --compare-of only: the patch the model picked (1 or 2; None = no pick) and
    # where that was read: "report" (its CHOICE line) or "tree" (no such line,
    # but exactly that patch left applied).
    choice: int | None = None
    choice_from: str = ""
    # What restore_stash did, "" when the run left no stash.
    stash_left: str = ""


def extract_luxe_run_id(stdout: str) -> str:
    """The run id `luxe maintain` prints as `run_id=<hex>` (same pattern
    maintain_suite parses). "" when absent (setup failure, crash)."""
    m = re.search(r"run_id=([0-9a-f]{8,})", stdout or "")
    return m.group(1) if m else ""


def infra_failure(run_id: str, rc: int) -> str:
    """Why this run says nothing about the model, "" when it does.

    Two cases (2026-12-27 audit): the model server failed, which the loop turns
    into an ordinary end of run; and luxe exited before the agent finished
    (rc 1 to 3: a crash, preflight, a held lock). Both left an empty patch
    that was graded as the model's, or, in a review pass, a writer's patch that
    looked approved."""
    from luxe import run_state
    from luxe.agents.outcomes import is_server_failure
    done = False
    try:
        lines = ((run_state.run_dir(run_id) / "events.jsonl").read_text().splitlines()
                 if run_id else [])
    except OSError:
        lines = []
    for ln in lines:
        if '"single_mode_done"' not in ln:
            continue
        try:
            why = str(json.loads(ln).get("abort_reason") or "")
        except ValueError:
            continue
        done = True
        if is_server_failure(why):
            return f"backend_failed: {why[:300]}"
    if rc in (1, 2, 3) and not done:
        return f"luxe_failed: exit {rc} before the agent finished"
    return ""


def _run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
         timeout_s: float | None = None) -> tuple[int, str, str]:
    """Subprocess wrapper. Returns (rc, stdout, stderr)."""
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, check=False,
            env=env, timeout=timeout_s,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired as e:
        out = (e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes)
               else (e.stdout or ""))
        err = (e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes)
               else (e.stderr or ""))
        err = (err + f"\n[timeout] killed after {timeout_s:.0f}s\n").lstrip()
        return 124, out, err


_CLONE_TIMEOUT_S = 900.0
_FETCH_TIMEOUT_S = 600.0


def ensure_repo(instance: SweBenchInstance, work_dir: Path) -> Path:
    """Ensure the repo for this instance is cloned and reset to base_commit.

    Layout:
        <work_dir>/<instance_id>/repo/  (the clone)
        <work_dir>/<instance_id>/log/   (subprocess logs)

    Returns the repo path.
    """
    inst_dir = work_dir / instance.instance_id
    repo_dir = inst_dir / "repo"
    inst_dir.mkdir(parents=True, exist_ok=True)
    # Network git gets a wall bound: an unbounded clone/fetch on a stalled
    # connection held the whole bench forever (the per-instance timeout only
    # covers the agent run, which starts after this).
    if not (repo_dir / ".git").is_dir():
        rc, out, err = _run(["git", "clone", "--quiet", instance.repo_url, str(repo_dir)],
                            timeout_s=_CLONE_TIMEOUT_S)
        if rc != 0:
            raise RuntimeError(f"clone failed for {instance.instance_id}: {err.strip()}")
    # Hard reset to base_commit
    rc, out, err = _run(["git", "fetch", "origin", instance.base_commit], cwd=repo_dir,
                        timeout_s=_FETCH_TIMEOUT_S)
    rc, out, err = _run(["git", "reset", "--hard", instance.base_commit], cwd=repo_dir)
    if rc != 0:
        raise RuntimeError(f"reset failed for {instance.instance_id}: {err.strip()}")
    # -ff: a single -f skips a directory that is itself a git repository, and
    # models do run `git init` in scratch directories.
    rc, _, _ = _run(["git", "clean", "-ffdx"], cwd=repo_dir)
    seal_repo(repo_dir, instance.base_commit)
    return repo_dir


_GIT_FILES = frozenset({"HEAD", "config", "index", "packed-refs", "description",
                        "shallow"})


def seal_repo(repo: Path, base: str) -> None:
    """Leave nothing in the clone that is newer than `base`.

    A plain clone carries the upstream fix (branches, tags, reflog, loose
    objects) and every earlier model's `luxe/*` attempt; a model that runs
    `git log --all` + `git show` reads the answer (found 2026-12-22: one model
    did so on over half its tasks). Raises unless every commit object left is an
    ancestor of `base`.
    """
    def git(*args: str, check: bool = True) -> str:
        rc, out, err = _run(["git", *args], cwd=repo, timeout_s=1800)
        if rc != 0 and check:
            raise RuntimeError(f"seal: git {args[0]} failed: {err.strip()[:300]}")
        return out

    def leaked() -> int:
        objs = git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
        have = {ln.split()[0] for ln in objs.splitlines() if ln.endswith(" commit")}
        return len(have - set(git("rev-list", base).split()))

    head = git("symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False).strip()
    branch = head.removeprefix("refs/remotes/origin/") or "main"
    git("checkout", "-q", "--detach", base)
    keep = set(git("tag", "--merged", base).split())
    drop = [r for r in git("for-each-ref", "--format=%(refname)").split()
            if r.removeprefix("refs/tags/") not in keep or not r.startswith("refs/tags/")]
    for r in drop:
        git("update-ref", "--no-deref", "-d", r)
    git("symbolic-ref", "-d", "refs/remotes/origin/HEAD", check=False)
    git("checkout", "-q", "-B", branch, base)
    git("update-ref", f"refs/remotes/origin/{branch}", base)
    git("symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}")
    git("remote", "set-url", "origin", "https://sealed.invalid/upstream/repo.git", check=False)
    # Every other top-level file goes: COMMIT_EDITMSG held the previous run's
    # report on this very task, and 15 of 450 runs read it (2026-12-27).
    for f in (repo / ".git").iterdir():
        if f.is_file() and f.name not in _GIT_FILES:
            f.unlink()
    shutil.rmtree(repo / ".git" / "logs", ignore_errors=True)
    git("reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
    git("prune", "--expire=now")
    if leaked():
        git("gc", "--quiet", "--prune=now")
        if n := leaked():
            raise RuntimeError(f"seal: {n} commits newer than {base[:12]} still in the clone")


# SpecDD Lever 2: synthetic `.sdd` overlay for SWE-bench fixtures.
#
# v1.6 (2026-05-06): split into two policy classes after v1.5's
# broad-glob approach hit an architectural ceiling.
#
# `Forbids` fires on every write (create or edit). `Forbids creating`
# fires only when the write would create a new file at that path —
# i.e., the model cannot invent new validation scaffolding, but may
# freely edit any pre-existing repo file even if its name happens to
# match a creation-banned pattern.
#
# Why the split: v1.5 broad globs (`**/*_verify.py`, `**/test_*.py`)
# could not safely deploy as edit-or-create bans because they would
# block legitimate edits to existing repo files. Under create-only
# semantics they become principled — *the model may not invent new
# tests; it may freely edit existing ones*. The Phase A static audit
# (full SWE-bench Verified, n=500, 2026-05-06) confirmed zero gold
# patches create a `test_*.py` file, so `**/test_*.py` ships as a
# stable adapter-wide create-ban.
#
# History:
#   - n=75 baseline (2026-05-04): observed 4 instances create
#     test_fix.py / xarray/test_fix.py / sympy/test_det_fix.py + 1
#     repo_root/test_encoded_file.py.
#   - v1.5 paired-mechanism rerun (2026-05-06,
#     post_specdd_v15_pressure_n75/rep_1): 8 new escapes under
#     WRITE_PRESSURE actuation (verify_fix / tmp_* / test_*_verify /
#     test_*_time / verify_* shapes).
#   - v2 rerun with broad-glob tightening (2026-05-06,
#     post_specdd_v15_pressure_v2_n75): cratered 8 → 2 but two novel
#     escapes (test_bool_contour.py, test_fix_check.py) showed that
#     `test_<topic>.py` is indistinguishable from a legitimate test
#     file — no safe broad glob exists. v1.6's create-only semantics
#     resolve the paradox.
SWEBENCH_SDD_BODY = """\
# swebench-fixture

Synthetic contract dropped at fixture-prep time. Tool-side enforcement
backs the anti-reproducer prompt rule that the prose layer cannot
strictly hold.

## Notes
- `Forbids` (create-or-edit): only `repo_root/**` — synthetic prompt
  context that should never appear as a real repo path under any
  operation.
- `Forbids creating` (create-only): all scaffolding-name patterns. The
  model may not *invent* new files matching these globs, but may
  freely *edit* a real repo file by the same name if one exists. The
  invariant: "you may not invent new validation scaffolding."
- Patterns derive from three layers: n=75 baseline leakage,
  v1.5-pressure-rerun escapes, and v2-rerun novel shapes. See the
  module docstring above for the empirical history.

## Forbids
- repo_root/**

## Forbids creating
- test_fix.py
- **/test_fix.py
- test_*_fix.py
- **/test_*_fix.py
- repro.py
- **/repro.py
- reproduce.py
- **/reproduce.py
- reproducer.py
- **/reproducer.py
- src/test_*.py
- test_encoded_*.py
- **/test_encoded_*.py
- verify_fix.py
- **/verify_fix.py
- verify_*.py
- **/verify_*.py
- *_verify.py
- **/*_verify.py
- tmp_test.py
- tmp_install.py
- **/tmp_*.py
- **/test_*_verify.py
- **/test_*_time.py
- test_*.py
- **/test_*.py
- test_fix_*.py
- **/test_fix_*.py
"""


# Image-exec arm (2026-11-20, `run.py --image-exec`): scratch reproducers are
# ALLOWED (the model can now run them in the instance image), so the
# create-only scaffolding globs are dropped; `repo_root/**` stays. Scratch
# files are removed by `strip_scratch` before `extract_diff` instead.
SWEBENCH_SDD_BODY_EXEC = SWEBENCH_SDD_BODY[:SWEBENCH_SDD_BODY.index("## Forbids creating")]
assert "## Forbids\n- repo_root/**" in SWEBENCH_SDD_BODY_EXEC

# What `strip_scratch` removes: see `luxe.scratch` (shared with the loop's
# post-write idle exit). Tracked files the model edited are never touched.


def instance_image(instance_id: str) -> str:
    """The local SWE-bench eval image for an instance (the same key the
    grading harness builds/pulls: `__` becomes `_1776_`, lower-cased)."""
    key = instance_id.replace("__", "_1776_").lower()
    return f"swebench/sweb.eval.x86_64.{key}:latest"


def docker_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("DOCKER_HOST", f"unix://{Path.home()}/.colima/default/docker.sock")
    return env


def missing_images(instance_ids: list[str]) -> list[str]:
    """Instance ids whose eval image is not present locally (preflight)."""
    missing = []
    for iid in instance_ids:
        r = subprocess.run(["docker", "image", "inspect", instance_image(iid)],
                           capture_output=True, env=docker_env(), timeout=60)
        if r.returncode != 0:
            missing.append(iid)
    return missing


def _added_since(repo: Path, base_commit: str) -> list[str]:
    rc, out, _ = _run(["git", "diff", "--name-status", "--no-renames", base_commit],
                      cwd=repo)
    added = [ln.split("\t", 1)[1] for ln in out.splitlines()
             if ln.startswith("A\t")] if rc == 0 else []
    rc, out, _ = _run(["git", "ls-files", "--others", "--exclude-standard"], cwd=repo)
    if rc == 0:
        added += [p for p in out.splitlines() if p]
    return sorted(set(added))


def strip_scratch(repo: Path, base_commit: str) -> list[str]:
    """Delete scratch files the run added (see SCRATCH_GLOBS) from the working
    tree so `extract_diff` (working tree vs base) does not carry them. Returns
    the removed paths, which the caller records per instance."""
    removed = []
    added = _added_since(repo, base_commit)
    # A nested git repository the run created (the model ran `git init` in a
    # scratch dir) is never part of a fix: untracked it lists as `dir/`,
    # committed it is a gitlink (mode 160000). Remove the directory and any
    # index entry so extract_diff carries no `Subproject commit` line
    # (sphinx-8120 x3, 2026-11-21).
    for p in added:
        d = repo / p.rstrip("/")
        if d.is_dir() and (d / ".git").exists():
            _run(["git", "rm", "-r", "-q", "--cached", "--ignore-unmatch", p.rstrip("/")],
                 cwd=repo)
            shutil.rmtree(d)
            removed.append(p.rstrip("/") + "/")
    for p in added:
        f = repo / p
        if f.is_file() and is_scratch_at(p, repo, base_commit):
            f.unlink()
            removed.append(p)
    for p in removed:   # drop directories the strip left empty
        d = (repo / p).parent
        while d != repo and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            d = d.parent
    return removed


def write_swebench_sdd(repo: Path, *, image_exec: bool = False) -> Path:
    """Drop a synthetic `<repo_basename>.sdd` at the cloned-repo root.

    The basename matches the directory name so `find_all_sdd` picks it
    up. Written outside any tracked path; `remove_swebench_sdd` cleans
    it before `extract_diff` so the synthetic contract does not leak
    into the predictions.json patch. `image_exec` drops the create-only
    scaffolding globs (scratch reproducers are allowed and stripped later).
    """
    sdd = repo / f"{repo.name}.sdd"
    sdd.write_text(SWEBENCH_SDD_BODY_EXEC if image_exec else SWEBENCH_SDD_BODY,
                   encoding="utf-8")
    return sdd


def remove_swebench_sdd(repo: Path) -> None:
    """Remove the synthetic `.sdd` before diff extraction.

    Idempotent: missing file is a no-op.
    """
    sdd = repo / f"{repo.name}.sdd"
    if sdd.is_file():
        sdd.unlink()


def restore_stash(repo: Path, base_commit: str) -> str:
    """Bring back a change the run left in `git stash`: "" no stash,
    "restored", "ignored" (tracked files already differ from base, so the run
    went on without it) or "conflict".

    The clone starts without a stash, so an entry is the run's own. A run that
    stashed its fix to test the original code and then hit the step limit
    submitted an empty patch (matplotlib-14623, 2026-12)."""
    rc, out, _ = _run(["git", "stash", "list"], cwd=repo)
    if rc != 0 or not out.strip():
        return ""
    if _run(["git", "diff", "--quiet", base_commit], cwd=repo)[0] != 0:
        return "ignored"
    if _run(["git", "stash", "apply"], cwd=repo)[0] == 0:
        return "restored"
    _run(["git", "reset", "-q", "--hard"], cwd=repo)
    return "conflict"


def extract_diff(repo: Path, base_commit: str) -> str:
    """`git diff <base_commit> HEAD` — the model patch."""
    rc, out, err = _run(["git", "add", "-N", "."], cwd=repo)
    rc, out, err = _run(["git", "diff", base_commit, "--no-color"], cwd=repo)
    if rc != 0:
        return ""
    return out


def apply_patch(repo: Path, patch: str) -> None:
    """Put a writer's patch in the working tree, uncommitted, and prove it is
    the same change. Raises RuntimeError: a review of a patch that is not
    there would be graded as the reviewer's own work."""
    if not patch.strip():
        return
    p = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=repo,
                       input=patch, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"writer patch does not apply: {p.stderr.strip()[:300]}")
    rc, _, _ = _run(["git", "add", "-N", "."], cwd=repo)
    _, now, _ = _run(["git", "diff", "HEAD", "--no-color"], cwd=repo)
    # Back to plain untracked files: `git stash` refuses intent-to-add entries.
    _run(["git", "reset", "-q"], cwd=repo)
    if rc != 0 or not same_patch(now, patch):
        raise RuntimeError("writer patch applied differently from what was stored")


def same_patch(a: str, b: str) -> bool:
    """Equal changes, ignoring blob ids (their length varies with the repo)."""
    def norm(s: str) -> list[str]:
        return [ln for ln in s.strip().split("\n") if not ln.startswith("index ")]
    return norm(a) == norm(b)


def write_candidates(repo: Path, patches: tuple[str, str]) -> None:
    """Put both patches at the repo root, ignored by git, each checked to apply
    on its own. The tree stays at base."""
    from luxe.agents.prompts import COMPARE_FILES
    ex = repo / ".git" / "info" / "exclude"
    ex.parent.mkdir(parents=True, exist_ok=True)
    ex.write_text("".join(f"/{n}\n" for n in COMPARE_FILES), encoding="utf-8")
    for name, patch in zip(COMPARE_FILES, patches):
        if not patch.strip():
            raise RuntimeError(f"{name}: empty patch, nothing to compare")
        (repo / name).write_bytes(patch.encode("utf-8", "surrogateescape"))
        rc, _, err = _run(["git", "apply", "--check", name], cwd=repo)
        if rc != 0:
            raise RuntimeError(f"{name} does not apply: {err.strip()[:300]}")


_CHOICE = re.compile(r"^[\s*_`>#-]*CHOICE:[\s*_`]*([12])[\s*_`.]*$", re.M | re.I)


def read_choice(report: str, diff: str, patches: tuple[str, str]) -> tuple[int | None, str]:
    """(pick, source). The report's last CHOICE line wins; without one, a tree
    left holding exactly one of the patches counts."""
    if found := _CHOICE.findall(report):
        return int(found[-1]), "report"
    same = [n for n, p in enumerate(patches, 1) if same_patch(diff, p)]
    return (same[0], "tree") if len(same) == 1 else (None, "")


def final_report(run_id: str) -> str:
    """The run's final text; "" when there is none."""
    from luxe.run_state import run_dir
    f = run_dir(run_id) / "synthesizer.md" if run_id else None
    return f.read_text(encoding="utf-8", errors="replace") if f and f.is_file() else ""


def invoke_luxe_maintain(
    instance: SweBenchInstance,
    repo: Path,
    log_dir: Path,
    *,
    config: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout_s: float | None = 1800.0,
    review_patch: str | None = None,
    compare_patches: tuple[str, str] | None = None,
) -> tuple[int, str, str]:
    """Spawn `luxe maintain` for one SWE-bench instance.

    Returns (rc, stdout, stderr). The agent does its work; the diff is
    later extracted via extract_diff().
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    goal = instance.goal_prompt(max_chars=3000)
    if review_patch is not None:
        from luxe.agents.prompts import review_goal
        goal = review_goal(goal, review_patch)
    if compare_patches is not None:
        from luxe.agents.prompts import compare_goal
        goal = compare_goal(goal, compare_patches)
    cmd = [
        sys.executable, "-m", "luxe.cli", "maintain",
        str(repo), goal,
        "--task", "bugfix",
        "--yes",
        "--keep-loaded",
        # Synthetic SpecDD .sdd file may be present in the working tree
        # (Lever 2 fixture-prep injection). It is removed before
        # extract_diff so it does not contaminate predictions.json.
        "--allow-dirty",
    ]
    if config:
        cmd.extend(["--config", str(config)])
    env = os.environ.copy()
    # SWE-bench commits are throwaway scaffolding for diff extraction —
    # luxe maintain's pr.py runs `git commit` to seal the agent's edits
    # so extract_diff can pull a clean patch. Honoring the user's global
    # commit.gpgsign + SSH-key signing config blocks the commit when the
    # key requires an interactive passphrase (observed on n=75 attempt
    # 2026-05-05 — every instance failed with `Load key ... incorrect
    # passphrase`). Override unconditionally for bench runs; nothing is
    # ever pushed.
    env.setdefault("GIT_CONFIG_COUNT", "1")
    env.setdefault("GIT_CONFIG_KEY_0", "commit.gpgsign")
    env.setdefault("GIT_CONFIG_VALUE_0", "false")
    if extra_env:
        env.update(extra_env)
    rc, out, err = _run(cmd, env=env, timeout_s=timeout_s)
    (log_dir / "stdout.log").write_text(out)
    (log_dir / "stderr.log").write_text(err)
    return rc, out, err


def run_instance(
    instance: SweBenchInstance,
    work_dir: Path,
    *,
    config: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout_s: float | None = 1800.0,
    inject_sdd: bool = True,
    write_pressure: bool = True,
    early_bail: bool = True,
    action_density_gate: bool = True,
    convergence_gate: bool = True,
    tiered_compact: bool = False,
    tiered_compact_threshold: float | None = None,
    tiered_compact_phase_thresholds: str | None = None,
    save_messages: bool = True,
    image_exec: bool = False,
    review_patch: str | None = None,
    compare_patches: tuple[str, str] | None = None,
) -> SweBenchInvocationResult:
    """End-to-end per-instance run: ensure repo → inject .sdd → invoke luxe → strip .sdd → extract diff.

    `inject_sdd` (default True) drops a synthetic `<repo_basename>.sdd`
    with anti-reproducer Forbids globs at the cloned-repo root before
    the agent runs, and removes it before diff extraction. Set False to
    reproduce the pre-Lever-2 baseline behaviour.

    `write_pressure` (default True) is the paired actuation for the .sdd
    constraint: when True AND inject_sdd is True, sets
    `LUXE_WRITE_PRESSURE=1` in the subprocess env so the mid-loop
    Mode B intervention from v1.4.1 fires when the model reads-many-but-
    writes-zero. The two ship together because constrained execution
    requires enforced actuation; n=75 measured `empty_patch +4` when
    constraint shipped without actuation.

    `early_bail` (default True, v1.9) sets `LUXE_EARLY_BAIL=1` so the
    early-bail intervention fires at step ≥4 with reads ≥4 and zero
    writes. Paired with the soft-anchor message variant below.
    Previously (v1.7 / v1.8) this env was set on the command line; the
    adapter now wires it explicitly so the SWE-bench intervention stack
    is reproducible without external env preconditions.

    `action_density_gate` (default True, v1.9) sets
    `LUXE_ACTION_DENSITY_GATE=1` so the staged-escalation density gate
    fires at step ≥6 with low tool count + high token output, in
    standalone or post_bail_rescue mode. Thresholds derived from
    scripts/mine_action_density.py.

    `convergence_gate` (default True, v1.10) sets
    `LUXE_CONVERGENCE_GATE=1` so the conditional-stacking convergence
    score gates early_bail (suppress on diffuse-recon) and
    action_density_gate (suppress on high convergence), and swaps the
    soft_anchor message for commit_imperative when the model has
    converged on a target. Pure stacking of text-level interventions
    is non-Pareto per v1.9 Phase D evidence; the v1.10 score restores
    Pareto-correctness by making fires context-aware. See
    luxe.agents.convergence for the score primitives.

    `review_patch` (default None, 2026-12-27) makes this a review pass: the
    writer's patch is applied before the agent starts and quoted in its goal.
    "" is a writer that produced nothing.

    `compare_patches` (default None, 2026-12-28) makes this a compare pass: both
    patches are files at the repo root, the tree stays at base, and the result
    carries the pick (`choice`) instead of a patch of the model's own.
    """
    inst_dir = work_dir / instance.instance_id
    log_dir = inst_dir / "log"
    t0 = time.monotonic()
    try:
        repo = ensure_repo(instance, work_dir)
        if review_patch is not None:
            apply_patch(repo, review_patch)
        if compare_patches is not None:
            write_candidates(repo, compare_patches)
    except RuntimeError as e:
        return SweBenchInvocationResult(
            instance_id=instance.instance_id,
            wall_s=time.monotonic() - t0,
            error=f"setup_failed: {e}",
        )
    if inject_sdd:
        write_swebench_sdd(repo, image_exec=image_exec)
        if write_pressure:
            extra_env = {**(extra_env or {}), "LUXE_WRITE_PRESSURE": "1"}
    # v1.9: switch the early_bail message to the soft-anchor variant for
    # SWE-bench. v1.8's no_abstain text closed the v17 wrong→empty class
    # but introduced confidence-collapse: 2 strong→empty regressions
    # (sphinx-10435, sympy-13031). soft-anchor preserves no-abstain's
    # commitment pressure but adds a selection heuristic ("choose the
    # highest-probability bug location — even if uncertain") so the
    # planner can act under uncertainty rather than stall. maintain_suite
    # still uses the default (where abstain is sometimes legitimate).
    extra_env = {**(extra_env or {}), "LUXE_EARLY_BAIL_MODE": "soft_anchor"}
    # No network git from inside the run (see seal_repo): the fix is one fetch away.
    extra_env = {**extra_env, "GIT_ALLOW_PROTOCOL": "none"}
    if early_bail:
        extra_env = {**(extra_env or {}), "LUXE_EARLY_BAIL": "1"}
    if action_density_gate:
        extra_env = {**(extra_env or {}), "LUXE_ACTION_DENSITY_GATE": "1"}
    if convergence_gate:
        extra_env = {**(extra_env or {}), "LUXE_CONVERGENCE_GATE": "1"}
    # forge-hybrid Phase 2 (A): TieredCompact has been DEFAULT-ON in the loop
    # since 2026-05-28 (luxe.agents.flags), so LUXE_TIERED_COMPACT=1 here is
    # a no-op kept for CLI back-compat; disable it with LUXE_TIERED_COMPACT=0
    # in the caller's environment. The flag still gates forwarding the two
    # threshold overrides below.
    if tiered_compact:
        extra_env = {**(extra_env or {}), "LUXE_TIERED_COMPACT": "1"}
        if tiered_compact_threshold is not None:
            extra_env = {
                **(extra_env or {}),
                "LUXE_TIERED_COMPACT_THRESHOLD": str(tiered_compact_threshold),
            }
        if tiered_compact_phase_thresholds is not None:
            extra_env = {
                **(extra_env or {}),
                "LUXE_TIERED_COMPACT_PHASE_THRESHOLDS": tiered_compact_phase_thresholds,
            }
    # Recording-only (agents.sdd "Saved messages"): the run's conversation
    # lands in <run_dir>/messages*.jsonl.gz. An explicit LUXE_SAVE_MESSAGES
    # in the caller's environment wins.
    if save_messages and "LUXE_SAVE_MESSAGES" not in os.environ:
        extra_env = {**(extra_env or {}), "LUXE_SAVE_MESSAGES": "1"}
    # --image-exec (2026-11-20; tools.sdd "SWE-bench image exec"): the ONLY
    # place LUXE_SWEBENCH_EXEC/BASE are set. python/pytest/pip run in the
    # instance's eval image; scratch files are stripped before extract_diff.
    if image_exec:
        extra_env = {**(extra_env or {}),
                     "LUXE_SWEBENCH_EXEC": instance_image(instance.instance_id),
                     "LUXE_SWEBENCH_BASE": instance.base_commit,
                     "DOCKER_HOST": docker_env()["DOCKER_HOST"]}
    stripped: list[str] = []
    stash_left = ""
    try:
        rc, out, err = invoke_luxe_maintain(
            instance, repo, log_dir,
            config=config, extra_env=extra_env, timeout_s=timeout_s,
            **({} if review_patch is None else {"review_patch": review_patch}),
            **({} if compare_patches is None else {"compare_patches": compare_patches}),
        )
    finally:
        if inject_sdd:
            remove_swebench_sdd(repo)
        stash_left = restore_stash(repo, instance.base_commit)
        if image_exec:
            stripped = strip_scratch(repo, instance.base_commit)
    diff = extract_diff(repo, instance.base_commit)
    if why := infra_failure(extract_luxe_run_id(out), rc):
        return SweBenchInvocationResult(
            instance_id=instance.instance_id, model_patch=diff,
            wall_s=time.monotonic() - t0, rc=rc, error=why,
            luxe_run_id=extract_luxe_run_id(out),
        )
    choice, choice_from = None, ""
    if compare_patches is not None:
        choice, choice_from = read_choice(
            final_report(extract_luxe_run_id(out)), diff, compare_patches)
        diff = compare_patches[choice - 1] if choice else ""
    return SweBenchInvocationResult(
        instance_id=instance.instance_id,
        model_patch=diff,
        wall_s=time.monotonic() - t0,
        rc=rc,
        stdout_log=str(log_dir / "stdout.log"),
        stderr_log=str(log_dir / "stderr.log"),
        luxe_run_id=extract_luxe_run_id(out),
        scratch_stripped=tuple(stripped),
        stash_left=stash_left,
        review_changed=(None if review_patch is None
                        else not same_patch(diff, review_patch)),
        choice=choice, choice_from=choice_from,
    )


def write_predictions(
    results: list[SweBenchInvocationResult],
    output_path: Path,
    *,
    model_name: str = "luxe-qwen3.6-35b-a3b-6bit",
) -> None:
    """Emit `predictions.json` in SWE-bench harness format.

    Each result becomes one row: {"instance_id", "model_patch",
    "model_name_or_path"}. Empty patches are still written so the harness
    can grade them as failures.
    """
    import json
    rows = [
        {
            "instance_id": r.instance_id,
            "model_patch": r.model_patch,
            "model_name_or_path": model_name,
        }
        for r in results
    ]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(rows, indent=2))
