"""SWE-bench Docker harness wrapper.

PRELIMINARY (2026-05-03). Thin shell around the official `swebench`
package's `run_evaluation`. Requires Docker Desktop (decision point #1 in
the plan); does not run automatically until invoked.

Workflow:
1. Take a `predictions.json` produced by run.py (preds-only mode).
2. Resolve the corresponding instances from the SWE-bench Verified
   dataset.
3. Spawn `swebench.harness.run_evaluation.run_instances(...)` which:
   - Pulls per-instance Docker env images from `swebench` Docker Hub
   - Applies the agent's patch on top of base_commit
   - Runs FAIL_TO_PASS / PASS_TO_PASS test arrays
   - Emits `<run_id>.<model_name>.json` with per-instance `resolved`
4. Aggregate results, write a luxe-format `harness_summary.json`.

Runtimes: Docker Desktop (the 64 GB host), or colima on the 128 GB host (2026-09-28: `colima start`,
a vz VM with Rosetta, `DOCKER_HOST=unix://$HOME/.colima/default/docker.sock`,
swebench 4.1.0 in the isolated `~/.venvs/swebench-grading`). An arm64-native
daemon needs `prepull_amd64_images`, which `run_harness` always runs.

Apple Silicon caveat: SWE-bench env images are amd64, so they run under
Rosetta. Adds ~30% overhead and rare flakes on numpy/scipy native-
extension instances. If >5% of n=75 are harness-flaky, switch to a
remote Linux box (run preds-only locally, ship predictions.json over).
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class HarnessResult:
    instance_id: str
    resolved: bool = False
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


def load_predictions(path: Path) -> dict[str, dict[str, Any]]:
    """Load predictions.json (list-of-rows) and convert to swebench's
    expected `{instance_id: row}` shape.
    """
    rows = json.loads(Path(path).read_text())
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        out[row["instance_id"]] = row
    return out


def run_harness(
    predictions_path: Path,
    *,
    output_dir: Path,
    dataset_name: str = "princeton-nlp/SWE-bench_Verified",
    split: str = "test",
    run_id: str | None = None,
    max_workers: int = 2,
    timeout_per_instance_s: int = 1800,
    cache_level: str = "env",
) -> dict[str, HarnessResult]:
    """Run the SWE-bench harness on a predictions.json. Returns
    `{instance_id: HarnessResult}`.

    `cache_level` one of: "none" / "base" / "env" / "instance" — controls
    how aggressively to cache Docker layers. Default "env" balances disk
    use and rebuild speed.
    """
    from swebench.harness.run_evaluation import get_dataset_from_preds, run_instances

    predictions = load_predictions(predictions_path)
    if not run_id:
        run_id = f"luxe_{int(time.time())}"

    instance_ids = list(predictions.keys())
    instances = get_dataset_from_preds(
        dataset_name=dataset_name,
        split=split,
        instance_ids=instance_ids,
        predictions=predictions,
        run_id=run_id,
        rewrite_reports=False,
        exclude_completed=False,
    )

    output_dir.mkdir(parents=True, exist_ok=True)

    prepull_amd64_images(instances, predictions)

    run_instances(
        predictions=predictions,
        instances=instances,
        cache_level=cache_level,
        clean=False,
        force_rebuild=False,
        max_workers=max_workers,
        run_id=run_id,
        timeout=timeout_per_instance_s,
    )

    # The harness writes per-instance reports under the cwd by default;
    # collect them into our output_dir for downstream aggregation.
    return collect_results(run_id, output_dir, predictions=predictions)


def prepull_amd64_images(
    instances: list[dict[str, Any]],
    predictions: dict[str, dict[str, Any]],
    *,
    namespace: str = "swebench",
) -> list[str]:
    """Pull each graded instance's env image as linux/amd64 before the harness
    asks for it.

    The published `sweb.eval.x86_64.*` images carry only an amd64 manifest.
    swebench's `build_container` pulls with no platform, so a daemon whose
    native platform is arm64 (colima on the 128 GB host, 2026-09-28) answers "no matching
    manifest for linux/arm64/v8" and every instance ERRORs in under a second.
    Docker Desktop happened to fall back to amd64, which is why the 64 GB host never saw
    it. build_container uses a local image when one exists, so pulling here
    with the platform pinned is enough. Returns the image keys pulled.
    Instances with an empty patch are skipped, since the harness never runs them.
    """
    import docker
    from swebench.harness.test_spec.test_spec import make_test_spec

    client = docker.from_env()
    pulled: list[str] = []
    for inst in instances:
        pred = predictions.get(inst["instance_id"], {})
        if not (pred.get("model_patch") or "").strip():
            continue
        key = make_test_spec(inst, namespace=namespace).instance_image_key
        try:
            client.images.get(key)
            continue
        except docker.errors.ImageNotFound:
            pass
        repo, _, tag = key.partition(":")
        client.images.pull(repo, tag=tag or "latest", platform="linux/amd64")
        pulled.append(key)
    return pulled


def collect_results(
    run_id: str,
    output_dir: Path,
    predictions: dict[str, dict[str, Any]] | None = None,
) -> dict[str, HarnessResult]:
    """Walk the harness's output and build {instance_id: HarnessResult}.

    With `predictions`, the result covers EVERY predicted instance: the
    harness skips empty patches entirely (no log dir, no report), so a
    denominator built from the log dirs dropped them and inflated the
    resolution rate. A predicted instance with no harness record is
    unresolved — `empty_patch` in `raw` when the patch was empty,
    `error="not_evaluated"` when a real patch never produced a report.

    swebench >= 4.x writes per-instance reports at
    `logs/run_evaluation/<run_id>/<model_name>/<instance_id>/report.json`
    (each `{"<instance_id>": {"resolved": ..., ...}}`).

    Older versions wrote a top-level `<run_id>.<model_name>.json` with
    `resolved_ids`/`completed_ids` arrays. Both layouts are tolerated.
    """
    out: dict[str, HarnessResult] = {}

    # Modern (per-instance) layout — swebench >= 4.x
    run_root = Path.cwd() / "logs" / "run_evaluation" / run_id
    if run_root.is_dir():
        for model_dir in run_root.iterdir():
            if not model_dir.is_dir():
                continue
            for inst_dir in model_dir.iterdir():
                report = inst_dir / "report.json"
                if not report.is_file():
                    out[inst_dir.name] = HarnessResult(
                        instance_id=inst_dir.name, resolved=False,
                        error="no_report",
                    )
                    continue
                try:
                    data = json.loads(report.read_text())
                except (OSError, json.JSONDecodeError):
                    out[inst_dir.name] = HarnessResult(
                        instance_id=inst_dir.name, resolved=False,
                        error="report_unreadable",
                    )
                    continue
                inner = data.get(inst_dir.name, {})
                out[inst_dir.name] = HarnessResult(
                    instance_id=inst_dir.name,
                    resolved=bool(inner.get("resolved", False)),
                    raw=inner,
                )

    # Legacy (top-level summary) layout
    summary_files = list(Path.cwd().glob(f"{run_id}.*.json")) + list(
        output_dir.glob(f"{run_id}.*.json")
    )
    for path in summary_files:
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, json.JSONDecodeError):
            continue
        resolved = set(data.get("resolved_ids", []))
        for iid in data.get("completed_ids", resolved):
            if iid not in out:
                out[iid] = HarnessResult(instance_id=iid, resolved=iid in resolved)
        for iid in data.get("error_ids", []):
            if iid not in out:
                out[iid] = HarnessResult(
                    instance_id=iid, resolved=False, error="harness_error",
                )

    for iid, row in (predictions or {}).items():
        if iid in out:
            continue
        if not str(row.get("model_patch") or "").strip():
            out[iid] = HarnessResult(instance_id=iid, resolved=False,
                                     raw={"empty_patch": True})
        else:
            out[iid] = HarnessResult(instance_id=iid, resolved=False,
                                     error="not_evaluated")
    return out


def write_harness_summary(
    results: dict[str, HarnessResult],
    output_path: Path,
) -> None:
    """Emit harness_summary.json — luxe-format aggregated view."""
    n = len(results)
    n_resolved = sum(1 for r in results.values() if r.resolved)
    n_errors = sum(1 for r in results.values() if r.error)
    payload = {
        "n": n,
        "n_resolved": n_resolved,
        "n_errors": n_errors,
        "resolution_rate": (n_resolved / n) if n else 0.0,
        "instances": {
            iid: {"resolved": r.resolved, "error": r.error}
            for iid, r in sorted(results.items())
        },
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, indent=2))
