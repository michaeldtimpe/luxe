"""SWE-bench Verified runner — preds-only mode (no harness; no Docker).

PRELIMINARY (2026-05-03). Runs the luxe agent against a frozen instance
list, captures `model_patch` per instance, writes `predictions.json` in
the harness format. The Docker harness step (which actually scores
predictions against FAIL_TO_PASS / PASS_TO_PASS) is NOT invoked here —
that's `harness.py` and runs once Docker is confirmed.

This lets you validate the agent integration end-to-end (clone, agent,
diff extraction) before paying the Docker setup cost.

Usage:
    # Smoke (3 trivial instances, ~30 min wall):
    python -m benchmarks.swebench.run --smoke 3 \\
        --output acceptance/swebench/smoke_<date>/

    # Full pre-SpecDD baseline:
    python -m benchmarks.swebench.run \\
        --subset benchmarks/swebench/subsets/v1_baseline_n75.json \\
        --output acceptance/swebench/pre_specdd_v141/rep_1/
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from .adapter import (  # noqa: E402
    SweBenchInvocationResult,
    missing_images,
    run_instance,
    write_predictions,
)
from .fixtures import SweBenchInstance, load_instances_from_json  # noqa: E402
from .stratify import read_subset  # noqa: E402


def _filter_to_subset(
    all_instances: list[SweBenchInstance],
    subset_ids: list[str],
) -> list[SweBenchInstance]:
    """Return instances whose instance_id is in subset_ids, preserving subset order.

    Raises ValueError naming any subset id absent from the dataset — it used
    to drop them silently, so an n=75 subset against a stale dump quietly
    became an n=7x run whose rate was compared to n=75 baselines.
    """
    by_id = {i.instance_id: i for i in all_instances}
    unknown = [sid for sid in subset_ids if sid not in by_id]
    if unknown:
        raise ValueError(f"{len(unknown)} subset id(s) not in the dataset: "
                         f"{unknown[:10]}")
    return [by_id[sid] for sid in subset_ids]


def _is_reusable(cached: dict) -> bool:
    """A per-instance summary the resume may reuse. Legacy summaries
    (pre-resume) carry no patch; a setup_failed one recorded an infra fault,
    not a prediction (pre-2026-09 runs cached those as empty patches)."""
    return ("model_patch" in cached
            and not str(cached.get("error", "")).startswith("setup_failed"))


def _preflight_check_venv_pollution() -> int:
    """v1.10.1 — fail fast if swebench fixture clones have leaked editable
    installs into the parent venv's site-packages. The 2026-05-14 audit
    found 4 such leaks (pytest, sympy, xarray, requests) that shadowed
    the real packages and silently invalidated "tests passing" claims.

    Returns 0 if clean, 2 if pollution detected (refuses to start bench).
    Set LUXE_SKIP_PREFLIGHT=1 to override (e.g., for a known-fresh venv).
    """
    import os
    if os.environ.get("LUXE_SKIP_PREFLIGHT") == "1":
        return 0
    # Walk every __editable__*.pth in every site-packages dir on sys.path.
    leaked: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for entry in sys.path:
        if not entry:
            continue
        ep = Path(entry)
        if not ep.is_dir() or ep in seen:
            continue
        seen.add(ep)
        for pth in ep.glob("__editable__*.pth"):
            try:
                content = pth.read_text()
            except OSError:
                continue
            if "swebench-workspace" in content:
                leaked.append((pth, content.strip()))
    if leaked:
        print("FATAL: swebench fixture editable leak detected in venv site-packages.",
              file=sys.stderr)
        print("       The bench would run against fixture-clone source trees,",
              file=sys.stderr)
        print("       silently corrupting both the test suite and the bench run.",
              file=sys.stderr)
        print("       Found:", file=sys.stderr)
        for pth, content in leaked:
            print(f"         {pth}  ->  {content[:120]}", file=sys.stderr)
        print("       Remove the leaked .pth files (plus any companion finder",
              file=sys.stderr)
        print("       modules / dist-info dirs) before running.", file=sys.stderr)
        print("       See ~/.claude/projects/-Users-user-Downloads-luxe/"
              "memory/feedback_swebench_pip_editable_pollution.md", file=sys.stderr)
        print("       Override with LUXE_SKIP_PREFLIGHT=1 only if you know the",
              file=sys.stderr)
        print("       leak is harmless for this run.", file=sys.stderr)
        return 2
    return 0


EXEC_OVERLAY = "swebench_exec_only"
REVIEW_OVERLAY = "swebench_review_only"
COMPARE_OVERLAY = "swebench_compare_only"


def load_writer_patches(path: Path, ids: list[str]) -> dict[str, str]:
    """The patches a review pass starts from: a finished run's
    predictions.json. ValueError if an instance has no row, or two: a missing
    writer result must not turn into a review of nothing."""
    rows = json.loads(Path(path).read_text())
    out: dict[str, str] = {}
    for r in rows:
        if r["instance_id"] in out:
            raise ValueError(f"{path}: two rows for {r['instance_id']}")
        out[r["instance_id"]] = r.get("model_patch") or ""
    missing = [i for i in ids if i not in out]
    if missing:
        raise ValueError(f"{path}: no row for {len(missing)} instance(s): {missing[:5]}")
    return {i: out[i] for i in ids}


def load_pairs(path: Path, ids: list[str]) -> dict[str, tuple[str, str]]:
    """The two patches a compare pass chooses between, in the order the model
    sees them: {instance_id: [patch 1, patch 2]}. ValueError on a missing or
    malformed pair, an empty patch or two equal ones."""
    from .adapter import same_patch
    rows = json.loads(Path(path).read_text())
    for i in ids:
        pair = rows.get(i)
        if not (isinstance(pair, list) and len(pair) == 2
                and all(isinstance(p, str) and p.strip() for p in pair)):
            raise ValueError(f"{path}: {i} needs two non-empty patches")
        if same_patch(*pair):
            raise ValueError(f"{path}: {i} has the same patch twice")
    return {i: (rows[i][0], rows[i][1]) for i in ids}


def patch_sha(patch: str) -> str:
    import hashlib
    return hashlib.sha256(patch.encode("utf-8", "surrogateescape")).hexdigest()


def config_overlay(path: Path) -> str:
    """The monolith's task_overlay_id; "" when unset or unreadable."""
    import yaml
    try:
        cfg = yaml.safe_load(Path(path).read_text()) or {}
        return cfg["roles"]["monolith"].get("task_overlay_id") or ""
    except (OSError, KeyError, TypeError, AttributeError, yaml.YAMLError):
        return ""


def is_exec_config(path: Path) -> bool:
    """True iff the config routes the monolith to an image-exec prompt
    overlay (writing, review or compare). Keyed on the overlay, not the file name, so step-budget copies
    (single_64gb_swebench_exec_60.yaml) pair with --image-exec too. An
    unreadable config is not an exec config (main fails on it later)."""
    return config_overlay(path) in (EXEC_OVERLAY, REVIEW_OVERLAY, COMPARE_OVERLAY)


def main() -> int:
    rc = _preflight_check_venv_pollution()
    if rc != 0:
        return rc

    p = argparse.ArgumentParser()
    p.add_argument("--dataset", type=Path,
                   default=Path("benchmarks/swebench/subsets/raw/verified.jsonl"),
                   help="Local SWE-bench Verified JSONL dump.")
    p.add_argument("--subset", type=Path, default=None,
                   help="Frozen subset JSON (instance_ids list).")
    p.add_argument("--smoke", type=int, default=None,
                   help="Run the first N instances of the dataset (debug).")
    p.add_argument("--output", required=True, type=Path,
                   help="Output dir. predictions.json + per-instance logs land here.")
    p.add_argument("--work-dir", type=Path,
                   default=Path.home() / ".luxe" / "swebench-workspace",
                   help="Repo clones live here.")
    p.add_argument("--config", type=Path,
                   default=Path("configs/single_64gb_swebench.yaml"),
                   help="Pin a luxe config. Defaults to the SWE-bench-specific "
                        "config (swebench_strict_only overlay). Pass "
                        "configs/single_64gb.yaml to opt out.")
    p.add_argument("--per-instance-timeout", type=int, default=1800,
                   help="Seconds per instance before kill.")
    p.add_argument("--model-name", default="luxe-qwen3.6-35b-a3b-6bit",
                   help="Model identifier for the predictions.json rows.")
    p.add_argument("--no-inject-sdd", action="store_true",
                   help="Disable SpecDD Lever 2 synthetic .sdd injection. "
                        "Use for pre-Lever-2 baseline reproduction.")
    p.add_argument("--no-write-pressure", action="store_true",
                   help="Disable mid-loop write-pressure when .sdd is injected. "
                        "Default-paired with inject_sdd; flag exists for ablation. "
                        "Has no effect if --no-inject-sdd is also set.")
    p.add_argument("--no-early-bail", action="store_true",
                   help="Disable LUXE_EARLY_BAIL=1 wiring (v1.9 default-on). "
                        "Use for ablation against the soft-anchor message variant.")
    p.add_argument("--no-action-density-gate", action="store_true",
                   help="Disable LUXE_ACTION_DENSITY_GATE=1 wiring (v1.9 default-on). "
                        "Use for ablation against the staged-escalation gate.")
    p.add_argument("--no-save-messages", action="store_true",
                   help="Don't export LUXE_SAVE_MESSAGES=1 to luxe (default: "
                        "each run saves its conversation to "
                        "~/.luxe/runs/<id>/messages.jsonl.gz). Recording-only.")
    p.add_argument("--no-convergence-gate", action="store_true",
                   help="Disable LUXE_CONVERGENCE_GATE=1 wiring (v1.10 default-on). "
                        "Use for ablation against conditional intervention stacking; "
                        "reverts to v1.9 binary same_file_read_twice suppression.")
    p.add_argument("--tiered-compact", action="store_true",
                   help="NO-OP for the compactor, kept for CLI back-compat: "
                        "TieredCompact (forge-hybrid Phase 2 (A) 3-phase compaction) "
                        "is default-ON since 2026-05-28, with or without this flag. "
                        "Disable it with LUXE_TIERED_COMPACT=0 in the environment. "
                        "It only gates forwarding --tiered-compact-threshold / "
                        "--tiered-compact-phase-thresholds.")
    p.add_argument("--tiered-compact-threshold", type=float, default=None,
                   help="Override the TieredCompact compact_threshold (default 0.75). "
                        "Lower values force compaction to fire at lower context pressure; "
                        "use 0.40-0.50 for stress-testing the lever. No effect without "
                        "--tiered-compact. Out-of-band values silently fall back to 0.75.")
    p.add_argument("--tiered-compact-phase-thresholds", type=str, default=None,
                   help="Per-phase trigger thresholds as comma-separated 'p1,p2,p3' "
                        "(e.g., '0.50,0.85,0.95'). When set, overrides "
                        "--tiered-compact-threshold; each phase fires at its own "
                        "trigger. Use to capture phase-1 benefits without phase-3 "
                        "destruction (forge-hybrid Phase 2 (A) n=75 4-arm sweep "
                        "finding). No effect without --tiered-compact.")
    p.add_argument("--image-exec", action="store_true",
                   help="Run the model's python/pytest/pip in each instance's "
                        "SWE-bench eval image (colima), accept a leading "
                        "`cd <dir> &&`, allow scratch reproducers and strip them "
                        "from the patch (2026-11-20, tools.sdd 'SWE-bench image "
                        "exec'). Requires an exec config (task_overlay_id: "
                        "swebench_exec_only, e.g. configs/"
                        "single_64gb_swebench_exec.yaml), and such a config "
                        "requires this flag. Preflight refuses to start if any "
                        "instance image is missing.")
    p.add_argument("--review-of", type=Path, default=None, metavar="PREDICTIONS",
                   help="Review pass (2026-12-27): start each instance from the "
                        "patch in this predictions.json, already applied, and let "
                        "the model correct it or leave it. Requires --image-exec and "
                        "a config with task_overlay_id: swebench_review_only, and "
                        "such a config requires this flag.")
    p.add_argument("--compare-of", type=Path, default=None, metavar="PAIRS",
                   help="Compare pass (2026-12-28): for each instance the model "
                        "picks one of two stored patches ({instance_id: [patch 1, "
                        "patch 2]}) and edits nothing. Requires --image-exec and a "
                        "config with task_overlay_id: swebench_compare_only, and "
                        "such a config requires this flag.")
    args = p.parse_args()

    # The exec prompt variant promises an environment only --image-exec
    # provides, and --image-exec without it leaves the anti-reproducer prompt
    # in place: refuse either half alone.
    exec_cfg = is_exec_config(args.config)
    if args.image_exec != exec_cfg:
        print("  --image-exec and an exec config (task_overlay_id: "
              "%s, e.g. configs/single_64gb_swebench_exec.yaml) go together "
              "(got image_exec=%s, config=%s)"
              % (EXEC_OVERLAY, args.image_exec, args.config), file=sys.stderr)
        return 2

    review_cfg = config_overlay(args.config) == REVIEW_OVERLAY
    if (args.review_of is not None) != review_cfg:
        print(f"  --review-of and a review config (task_overlay_id: {REVIEW_OVERLAY}) "
              f"go together (got review_of={args.review_of}, config={args.config})",
              file=sys.stderr)
        return 2

    compare_cfg = config_overlay(args.config) == COMPARE_OVERLAY
    if (args.compare_of is not None) != compare_cfg:
        print(f"  --compare-of and a compare config (task_overlay_id: {COMPARE_OVERLAY}) "
              f"go together (got compare_of={args.compare_of}, config={args.config})",
              file=sys.stderr)
        return 2

    if not args.dataset.is_file():
        print(f"  dataset not found: {args.dataset}")
        print(f"  run: python -c \"from datasets import load_dataset; "
              f"load_dataset('princeton-nlp/SWE-bench_Verified', split='test')"
              f".to_json('{args.dataset}')\"")
        return 2

    all_instances = load_instances_from_json(args.dataset)
    if args.subset:
        ids = read_subset(args.subset)
        try:
            instances = _filter_to_subset(all_instances, ids)
        except ValueError as e:
            print(f"  subset {args.subset}: {e}", file=sys.stderr)
            return 2
    elif args.smoke:
        instances = all_instances[: args.smoke]
    else:
        instances = all_instances

    if args.image_exec:
        missing = missing_images([x.instance_id for x in instances])
        if missing:
            print(f"  --image-exec: no local eval image for {len(missing)} "
                  f"instance(s): {', '.join(missing)}", file=sys.stderr)
            return 2

    writer: dict[str, str] | None = None
    if args.review_of is not None:
        try:
            writer = load_writer_patches(args.review_of,
                                         [x.instance_id for x in instances])
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"  --review-of: {e}", file=sys.stderr)
            return 2
    pairs: dict[str, tuple[str, str]] | None = None
    if args.compare_of is not None:
        try:
            pairs = load_pairs(args.compare_of, [x.instance_id for x in instances])
        except (OSError, ValueError, AttributeError) as e:
            print(f"  --compare-of: {e}", file=sys.stderr)
            return 2

    args.output.mkdir(parents=True, exist_ok=True)
    args.work_dir.mkdir(parents=True, exist_ok=True)

    print(f"running {len(instances)} instances; work_dir={args.work_dir}")
    print(f"output={args.output}")

    results = []
    setup_failed: list[str] = []
    started = time.time()

    # Count cached vs fresh up front so the startup banner is honest.
    cached_count = 0
    for instance in instances:
        sp = args.output / f"{instance.instance_id}.json"
        if sp.exists():
            try:
                cached_summary = json.loads(sp.read_text())
                if _is_reusable(cached_summary):
                    cached_count += 1
            except (json.JSONDecodeError, OSError):
                pass
    if cached_count:
        print(f"  {cached_count}/{len(instances)} already on disk, "
              f"will run {len(instances) - cached_count} fresh", flush=True)

    runtime_wall = 0.0
    runtime_done = 0

    for i, instance in enumerate(instances):
        inst_summary_path = args.output / f"{instance.instance_id}.json"

        cached = None
        if inst_summary_path.exists():
            try:
                cached = json.loads(inst_summary_path.read_text())
                if not _is_reusable(cached):
                    cached = None
            except (json.JSONDecodeError, OSError):
                cached = None

        want = patch_sha(writer[instance.instance_id]) if writer is not None else None
        if cached is not None and cached.get("review_of_sha") != want:
            print(f"  {inst_summary_path}: a result for another writer patch is "
                  f"already there; use a fresh --output", file=sys.stderr)
            return 2
        pair = pairs[instance.instance_id] if pairs is not None else None
        pair_sha = [patch_sha(x) for x in pair] if pair else None
        if cached is not None and cached.get("compare_of_sha") != pair_sha:
            print(f"  {inst_summary_path}: a result for another pair is already "
                  f"there; use a fresh --output", file=sys.stderr)
            return 2

        if cached is not None:
            result = SweBenchInvocationResult(
                instance_id=cached["instance_id"],
                model_patch=cached.get("model_patch", ""),
                wall_s=float(cached.get("wall_s", 0.0)),
                rc=int(cached.get("rc", 0)),
                error=cached.get("error", ""),
            )
            results.append(result)
            present = "✓" if result.model_patch.strip() else "✗"
            print(f"  [{i+1}/{len(instances)}] {instance.instance_id} "
                  f"(cached)  {present}", flush=True)
            continue

        t0 = time.time()
        if runtime_done > 0:
            avg_s = runtime_wall / runtime_done
            remaining_fresh = (len(instances) - i) - max(
                0, cached_count - i  # cached items still ahead
            )
            eta_min = (avg_s * max(0, remaining_fresh)) / 60
            eta_str = f" / ETA {eta_min:.0f}m (avg {avg_s:.0f}s)"
        else:
            eta_str = ""
        elapsed_min = (t0 - started) / 60
        print(f"  [{i+1}/{len(instances)}] {instance.instance_id} "
              f"(elapsed {elapsed_min:.0f}m{eta_str})", flush=True)

        result = run_instance(
            instance, args.work_dir,
            config=args.config,
            timeout_s=args.per_instance_timeout,
            inject_sdd=not args.no_inject_sdd,
            write_pressure=not args.no_write_pressure,
            early_bail=not args.no_early_bail,
            action_density_gate=not args.no_action_density_gate,
            convergence_gate=not args.no_convergence_gate,
            tiered_compact=args.tiered_compact,
            tiered_compact_threshold=args.tiered_compact_threshold,
            tiered_compact_phase_thresholds=args.tiered_compact_phase_thresholds,
            save_messages=not args.no_save_messages,
            image_exec=args.image_exec,
            **({} if writer is None
               else {"review_patch": writer[instance.instance_id]}),
            **({} if pair is None else {"compare_patches": pair}),
        )
        elapsed = time.time() - t0
        runtime_wall += elapsed
        runtime_done += 1

        if result.error.startswith(("setup_failed", "backend_failed", "luxe_failed")):
            # Infra (clone/fetch/reset, or the model server), not the model.
            # Recording it as an empty prediction cached it forever and
            # graded it unresolved. Keep a breadcrumb WITHOUT
            # `model_patch` (so the next run retries it) and leave it out of
            # predictions.json.
            setup_failed.append(result.instance_id)
            inst_summary_path.write_text(json.dumps({
                "instance_id": result.instance_id,
                "wall_s": result.wall_s,
                "error": result.error,
            }, indent=2))
            print(f"      ! {result.error[:200]} (infra; not cached, not predicted)",
                  flush=True)
            continue
        results.append(result)

        # Save per-instance summary, including the model_patch so a
        # crashed/Ctrl-C run can resume by skipping completed instances.
        # ensure_repo() does `git clean -fdx` on every iteration, so we
        # cannot re-derive the patch from the workspace after the fact.
        inst_summary_path.parent.mkdir(parents=True, exist_ok=True)
        inst_summary_path.write_text(json.dumps({
            "instance_id": result.instance_id,
            "wall_s": result.wall_s,
            "rc": result.rc,
            "patch_lines": result.model_patch.count("\n"),
            "patch_present": bool(result.model_patch.strip()),
            "error": result.error,
            "model_patch": result.model_patch,
            "luxe_run_id": result.luxe_run_id,
            "image_exec": args.image_exec,
            "scratch_stripped": list(result.scratch_stripped),
            "stash_left": result.stash_left,
            **({} if writer is None else {
                "review_of_sha": want,
                "review_changed": result.review_changed,
            }),
            **({} if pair is None else {
                "compare_of_sha": pair_sha,
                "choice": result.choice,
                "choice_from": result.choice_from,
            }),
        }, indent=2))

        wall = time.time() - t0
        present = "✓" if result.model_patch.strip() else "✗"
        print(f"      {present} patch_lines={result.model_patch.count(chr(10))} "
              f"wall={wall:.0f}s rc={result.rc}", flush=True)

    # Aggregate predictions
    preds_path = args.output / "predictions.json"
    write_predictions(results, preds_path, model_name=args.model_name)

    # Summary
    n_with_patch = sum(1 for r in results if r.model_patch.strip())
    summary = {
        "n": len(results),
        "n_with_patch": n_with_patch,
        "patch_rate": (n_with_patch / len(results)) if results else 0.0,
        "n_setup_failed": len(setup_failed),
        "setup_failed": setup_failed,
        "total_wall_s": sum(r.wall_s for r in results),
        "model_name": args.model_name,
        **({} if args.review_of is None else {"review_of": str(args.review_of)}),
        **({} if args.compare_of is None else {"compare_of": str(args.compare_of)}),
        "started_at": started,
        "finished_at": time.time(),
    }
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2))

    print()
    print(f"SWE-bench preds-only run: {n_with_patch}/{len(results)} produced a non-empty patch")
    print(f"predictions.json written to {preds_path}")
    if setup_failed:
        print(f"  {len(setup_failed)} instance(s) failed outside the model (setup, server or luxe itself) and were left "
              f"out — re-run to retry: {setup_failed[:5]}")
        return 1
    print("next: feed predictions.json to the Docker harness for FAIL_TO_PASS scoring")
    return 0


if __name__ == "__main__":
    sys.exit(main())
