"""Acceptance suite runner — drives `luxe maintain` for each fixture.

Per-fixture state lives in `acceptance/<id>/state.json` with the lifecycle
PENDING → RUNNING → DONE | ERROR | SKIPPED. DONE/SKIPPED fixtures are
skipped on restart; RUNNING/ERROR/PENDING fixtures re-run from scratch
(luxe is mono-only as of v1.0; there are no mid-pipeline checkpoints to
resume from — each fixture is one short single-mode run).

Usage:
  python -m benchmarks.maintain_suite.run --all
  python -m benchmarks.maintain_suite.run --id fix-1 --id fix-2
  python -m benchmarks.maintain_suite.run --all --retry-errors
  python -m benchmarks.maintain_suite.run --force fix-1
  python -m benchmarks.maintain_suite.run --all --dry-run
  python -m benchmarks.maintain_suite.run --variants <yaml> --all

Outputs under --output (default ./acceptance/):
  <id>/state.json     — current fixture status (+ head_sha_used, the commit graded)
  <id>/result.json    — FixtureResult once status==DONE
  <id>/diff.patch     — base_sha_used..head_sha_used, the change graded
  <id>/diagnostics.json — wall, tokens, validator status, etc.
  <id>/stdout.log     — captured luxe stdout
  <id>/stderr.log     — captured luxe stderr
  summary.json        — last-run aggregate
  history.jsonl       — append-only attempt log
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

import yaml

from benchmarks.maintain_suite.fixtures import load_fixtures, origin_problem
from benchmarks.maintain_suite.grade import (
    Fixture,
    FixtureResult,
    grade_fixture,
    summarize,
)


# --- per-fixture status ledger --------------------------------------------

class FixtureStatus(str, Enum):
    PENDING = "pending"     # never attempted, or --force
    RUNNING = "running"     # mid-flight (crashed, killed); resume-eligible
    DONE = "done"           # completed (passed or failed grading)
    ERROR = "error"         # runtime error before grading
    SKIPPED = "skipped"     # required_env missing


@dataclass
class FixtureState:
    fixture_id: str
    status: FixtureStatus = FixtureStatus.PENDING
    luxe_run_id: str = ""
    last_attempt_ts: float = 0.0
    attempts: int = 0
    last_error: str = ""
    repo_path_used: str = ""
    base_sha_used: str = ""
    # The workspace HEAD this attempt was GRADED at (grade_fixture diffs
    # base_sha_used..HEAD). Bench branch names are reused once pruned, so the
    # branch in pr_state.json can later name another run's commit;
    # regrade_local checks out this sha instead. "" = recorded before
    # 2026-10-22, or the attempt never reached grading.
    head_sha_used: str = ""
    # Configuration fingerprint (2026-10-30, harvest candidate 3): what
    # produced this attempt, so a resumed bench never credits a DONE cell
    # produced under a different config. `config_fp_fields` holds per-field
    # short hashes (env values are HASHED, never stored). "" = recorded
    # before fingerprints existed.
    config_fp: str = ""
    config_fp_fields: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "FixtureState":
        return cls(
            fixture_id=str(d.get("fixture_id", "")),
            status=FixtureStatus(d.get("status", "pending")),
            luxe_run_id=str(d.get("luxe_run_id", "")),
            last_attempt_ts=float(d.get("last_attempt_ts", 0.0)),
            attempts=int(d.get("attempts", 0)),
            last_error=str(d.get("last_error", "")),
            repo_path_used=str(d.get("repo_path_used", "")),
            base_sha_used=str(d.get("base_sha_used", "")),
            head_sha_used=str(d.get("head_sha_used", "")),
            config_fp=str(d.get("config_fp", "")),
            config_fp_fields=dict(d.get("config_fp_fields") or {}),
        )


def _fixture_dir(output: Path, fixture_id: str, variant_id: str = "") -> Path:
    """Per-fixture artefact dir. When variant_id is set, namespaces under it
    so multi-mode comparison runs don't collide on state/result/diag files.
    """
    d = output / variant_id / fixture_id if variant_id else output / fixture_id
    d.mkdir(parents=True, exist_ok=True)
    return d


# --- multi-variant: mode × model overlay generator ------------------------

@dataclass
class Variant:
    """One model test cell. variant_id is the directory namespace.

    Mono-only as of v1.0: every variant runs `luxe maintain` in single
    mode against `configs/single_64gb.yaml` with the model swapped in
    via overlay. The variant_id keeps the legacy `mono__<label>` prefix
    so existing acceptance/<run>/ output dirs remain readable.

    Optional fields support the prompt-shaping bake-off (see
    `~/.claude/plans/jiggly-baking-kahan.md`):
      - system_prompt_id / task_prompt_id select PromptVariants from
        `src/luxe/agents/prompts.py`
      - temperature / repeat_penalty override the role's sampling params
      - max_steps overrides the monolith step budget (harness ablation)
    Cells that vary any of these get a distinct `variant_id` namespace
    so the resumable runner doesn't collide cached results.
    """
    model_label: str     # short human-readable label, e.g. "qwen3.6-35b-a3b-6bit"
    model_id: str        # oMLX model ID, e.g. "Qwen3.6-35B-A3B-6bit"
    system_prompt_id: str = "baseline"
    task_prompt_id: str = "baseline"
    task_overlay_id: str = ""
    temperature: float | None = None
    repeat_penalty: float | None = None
    # Harness-fairness ablation (2026-10-16): raise/lower the monolith step
    # budget per cell. None = the config's own max_steps (byte-identical).
    max_steps: int | None = None

    @property
    def variant_id(self) -> str:
        parts = [f"mono__{self.model_label}"]
        # Suffix only the non-default knobs so baseline cells keep their
        # legacy directory names.
        if self.system_prompt_id != "baseline":
            parts.append(f"sys-{self.system_prompt_id}")
        if self.task_prompt_id != "baseline":
            parts.append(f"task-{self.task_prompt_id}")
        if self.task_overlay_id:
            parts.append(f"overlay-{self.task_overlay_id}")
        if self.temperature is not None:
            parts.append(f"t{self.temperature:g}")
        if self.repeat_penalty is not None:
            # 1.05 → "rp105"; keeps filenames sortable + filesystem-safe
            parts.append(f"rp{int(round(self.repeat_penalty * 100))}")
        if self.max_steps is not None:
            parts.append(f"ms{self.max_steps}")
        return "__".join(parts)


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _sha(data: bytes, n: int = 12) -> str:
    return hashlib.sha256(data).hexdigest()[:n]


# Recording-only switches: they change what a run WRITES to its run dir, never
# what it does, so a cell made with or without them is the same experiment.
# Excluded from the fingerprint (resume must not refuse over them).
_RECORDING_ONLY_ENV = frozenset({"LUXE_SAVE_MESSAGES"})

# LUXE_SAVE_MESSAGES=1 is exported to every `luxe maintain` child unless
# `--no-save-messages` (main() clears this). setdefault, so an explicit
# LUXE_SAVE_MESSAGES in the caller's environment still wins.
_SAVE_MESSAGES = True


def config_fingerprint(variant: "Variant | None",
                       environ: dict | None = None) -> tuple[str, dict[str, str]]:
    """(fingerprint, fields) for what a fixture run is about to be produced
    under: the base config, the variant cell, luxe's code (HEAD, plus a dirty
    marker for uncommitted src/configs/benchmarks edits), and every LUXE_*
    switch. Env values are hashed, never recorded: some may be secrets."""
    env = os.environ if environ is None else environ
    root = _project_root()
    fields: dict[str, str] = {
        "config": _sha((root / "configs" / "single_64gb.yaml").read_bytes()),
        "variant": (_sha(json.dumps(asdict(variant), sort_keys=True).encode())
                    if variant is not None else "none"),
        "code": _code_identity(root),
    }
    for name in sorted(k for k in env if k.startswith("LUXE_")
                       and k not in _RECORDING_ONLY_ENV):
        fields[f"env:{name}"] = _sha(str(env[name]).encode(), 8)
    return _sha(json.dumps(fields, sort_keys=True).encode(), 16), fields


def _code_identity(root: Path) -> str:
    def git(*a: str) -> str:
        try:
            return subprocess.run(["git", "-C", str(root), *a], capture_output=True,
                                  text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    head = git("rev-parse", "--short=12", "HEAD") or "unknown"
    dirty = git("status", "--porcelain", "--", "src", "configs", "benchmarks")
    return head + ("+dirty" if dirty else "")


def fingerprint_diff(old: dict, new: dict) -> list[str]:
    """Field names whose value differs (a field present on one side only counts)."""
    return sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))


def stale_done_cells(output: Path, plan: list, *,
                     environ: dict | None = None) -> tuple[list[str], int]:
    """(stale, legacy) over the plan's DONE cells. Stale = recorded under a
    different fingerprint, with the changed fields named. Legacy = DONE with
    no fingerprint (predates 2026-10-30): reused, but counted so it is said."""
    stale: list[str] = []
    legacy = 0
    cache: dict[str, tuple[str, dict]] = {}
    for variant, f in plan:
        vid = variant.variant_id if variant else ""
        p = (output / vid / f.id if vid else output / f.id) / "state.json"
        if not p.is_file():
            continue
        st = load_state(output, f.id, variant_id=vid)
        if st.status != FixtureStatus.DONE:
            continue
        if not st.config_fp:
            legacy += 1
            continue
        if vid not in cache:
            cache[vid] = config_fingerprint(variant, environ)
        fp, fields = cache[vid]
        if st.config_fp != fp:
            changed = fingerprint_diff(st.config_fp_fields, fields)
            stale.append(f"{vid + '/' if vid else ''}{f.id}: {', '.join(changed) or 'fingerprint'}")
    return stale, legacy


def make_overlay(variant: Variant, overlay_dir: Path) -> Path:
    """Write an overlay YAML pinning the candidate model into single_64gb.

    The overlay is written to a tempdir; its filename stem becomes the
    config_name visible in luxe maintain logs. When a Variant carries
    prompt/sampling overrides, they land in the `roles.monolith` block
    so RoleConfig picks them up at load time.
    """
    overlay_dir.mkdir(parents=True, exist_ok=True)
    out_path = overlay_dir / f"{variant.variant_id}.yaml"

    base_path = _project_root() / "configs" / "single_64gb.yaml"
    cfg = yaml.safe_load(base_path.read_text())
    cfg.setdefault("models", {})["monolith"] = variant.model_id
    # Cap context for tiny models. <2B can't usefully drive a 32k-token
    # agentic loop; clamping the per-step ctx avoids attention-cliff failures.
    cfg.setdefault("roles", {}).setdefault("monolith", {})
    cfg["roles"]["monolith"]["num_ctx"] = min(
        int(cfg["roles"]["monolith"].get("num_ctx", 8192)), 32768,
    )
    # Prompt + sampling overlays — only written when the variant differs
    # from the default so unchanged cells are byte-equivalent to legacy.
    if variant.system_prompt_id != "baseline":
        cfg["roles"]["monolith"]["system_prompt_id"] = variant.system_prompt_id
    if variant.task_prompt_id != "baseline":
        cfg["roles"]["monolith"]["task_prompt_id"] = variant.task_prompt_id
    if variant.task_overlay_id:
        cfg["roles"]["monolith"]["task_overlay_id"] = variant.task_overlay_id
    if variant.temperature is not None:
        cfg["roles"]["monolith"]["temperature"] = variant.temperature
    if variant.repeat_penalty is not None:
        cfg["roles"]["monolith"]["repeat_penalty"] = variant.repeat_penalty
    if variant.max_steps is not None:
        cfg["roles"]["monolith"]["max_steps"] = variant.max_steps

    out_path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    return out_path


def load_state(output: Path, fixture_id: str, variant_id: str = "") -> FixtureState:
    p = _fixture_dir(output, fixture_id, variant_id) / "state.json"
    if not p.is_file():
        return FixtureState(fixture_id=fixture_id)
    try:
        return FixtureState.from_dict(json.loads(p.read_text()))
    except (json.JSONDecodeError, OSError):
        return FixtureState(fixture_id=fixture_id)


def save_state(output: Path, state: FixtureState, variant_id: str = "") -> None:
    p = _fixture_dir(output, state.fixture_id, variant_id) / "state.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state.to_dict(), indent=2))
    tmp.replace(p)


def append_history(output: Path, record: dict) -> None:
    p = output / "history.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": time.time(), **record}
    with p.open("a") as f:
        f.write(json.dumps(record) + "\n")


# --- luxe run-dir inspection ----------------------------------------------

def _luxe_run_dir(run_id: str) -> Path:
    return Path.home() / ".luxe" / "runs" / run_id


def _luxe_run_exists(run_id: str) -> bool:
    # bool(run_id), not run_id: `"" and ...` returns "" — truthy-equivalent for
    # every current caller, but the declared -> bool was a lie and an
    # `is False` comparison would have silently missed it.
    return bool(run_id) and (_luxe_run_dir(run_id) / "run.json").is_file()


def _luxe_completed_stages(run_id: str) -> list[str]:
    sd = _luxe_run_dir(run_id) / "stages"
    if not sd.is_dir():
        return []
    return sorted(p.stem for p in sd.glob("*.json"))


def _luxe_pipeline_complete(run_id: str) -> bool:
    """True if all four expected pipeline stages have checkpoints."""
    stages = set(_luxe_completed_stages(run_id))
    # We don't know how many workers existed without reading the architect
    # checkpoint, but synthesizer is the last stage — its presence means
    # the pipeline reached the end.
    return "synthesizer" in stages


def _luxe_pr_complete(run_id: str) -> bool:
    p = _luxe_run_dir(run_id) / "pr_state.json"
    if not p.is_file():
        return True  # no PR state means the task didn't open a PR (read-only)
    try:
        d = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return False
    if not d.get("steps"):
        return False
    return all(s.get("done") for s in d["steps"])


def _read_run_artefacts(run_id: str) -> dict[str, Any]:
    """Pull pr_state, citation lint, validator, stage timings, tokens from run dir."""
    rd = _luxe_run_dir(run_id)
    out: dict[str, Any] = {
        "pr_url": "",
        "pr_opened": False,
        "is_draft": False,
        "test_passed": None,
        "citations_unresolved": 0,
        "citations_total": 0,
        "validator_status": "",
        "validator_verified": 0,
        "validator_removed": 0,
        "stages_completed": [],
        "stages_resumed": [],
        "tokens_total": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "wall_s_total": 0.0,
        "events_kinds": {},
        "backend_failures": [],   # most recent backend errors surfaced from events
        # Microloop-only telemetry, aggregated across all worker subtasks.
        # All zero for swarm/single runs (microstep fields default to 0).
        "microstep_count_total": 0,
        "microstep_rejects_total": 0,
        "blackboard_bytes_total": 0,
        "no_diff_warning": False,
        "push_error": "",
        "no_mutations_reported": False,
    }
    pr_state = rd / "pr_state.json"
    if pr_state.is_file():
        try:
            data = json.loads(pr_state.read_text())
            out["pr_url"] = data.get("pr_url", "") or ""
            out["pr_opened"] = bool(out["pr_url"])
            out["is_draft"] = bool(data.get("is_draft"))
            out["test_passed"] = data.get("test_passed")
            # A failed PUSH is the environment (missing / read-only origin),
            # not the model: the branch never reached the cache regrade reads.
            for step in data.get("steps") or []:
                if step.get("name") == "push" and step.get("status") == "failed":
                    out["push_error"] = str(step.get("detail") or "push failed")
                if (step.get("name") == "commit" and step.get("status") == "failed"
                        and "no_mutations" in str(step.get("detail") or "")):
                    out["no_mutations_reported"] = True
        except json.JSONDecodeError:
            pass

    out["stages_completed"] = _luxe_completed_stages(run_id)

    events = rd / "events.jsonl"
    if events.is_file():
        kind_counts: dict[str, int] = {}
        for line in events.read_text().splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = ev.get("kind", "")
            kind_counts[kind] = kind_counts.get(kind, 0) + 1
            if kind == "citation_lint_blocked":
                out["citations_unresolved"] = int(ev.get("unresolved", 0))
            elif kind == "citation_lint_passed":
                out["citations_total"] = int(ev.get("count", 0))
            elif kind == "validator_done":
                out["validator_status"] = ev.get("status", "") or ""
                out["validator_verified"] = int(ev.get("verified_count", 0))
                out["validator_removed"] = int(ev.get("removed_count", 0))
            elif kind == "validator_resumed":
                out["stages_resumed"].append("validator")
                out["validator_status"] = ev.get("status", "") or ""
                out["validator_verified"] = int(ev.get("verified_count", 0))
            elif kind in ("architect_resumed", "synthesizer_resumed"):
                out["stages_resumed"].append(kind.replace("_resumed", ""))
            elif kind == "worker_resumed":
                out["stages_resumed"].append(f"worker_{ev.get('index', '?')}")
            elif kind == "finish":
                out["wall_s_total"] = float(ev.get("total_wall_s", 0.0))
            elif kind == "architect_done":
                out["tokens_total"] += int(ev.get("tokens", 0))
            elif kind == "worker_end":
                # tokens not in this event; we'll include them via stages
                pass
            elif kind == "synthesizer_done":
                out["tokens_total"] += int(ev.get("tokens", 0))
            elif kind == "single_mode_done":
                # Single-mode telemetry — emitted by cli.py after run_single.
                out["wall_s_total"] = float(ev.get("wall_s", 0.0))
                pt = int(ev.get("prompt_tokens", 0))
                ct = int(ev.get("completion_tokens", 0))
                out["prompt_tokens"] += pt
                out["completion_tokens"] += ct
                out["tokens_total"] += pt + ct
                out["single_mode"] = {
                    "tool_calls_total": int(ev.get("tool_calls_total", 0)),
                    "schema_rejects": int(ev.get("schema_rejects", 0)),
                    "aborted": bool(ev.get("aborted", False)),
                    "abort_reason": ev.get("abort_reason", "") or "",
                    "final_text_chars": int(ev.get("final_text_chars", 0)),
                    "escalated": bool(ev.get("escalated", False)),
                    "peak_context_pressure": float(ev.get("peak_context_pressure", 0.0)),
                }
        out["events_kinds"] = kind_counts

    # Per-stage tokens come from the stage checkpoints.
    for stage in out["stages_completed"]:
        try:
            sd = json.loads((rd / "stages" / f"{stage}.json").read_text())
        except (json.JSONDecodeError, OSError):
            continue
        out["prompt_tokens"] += int(sd.get("prompt_tokens", 0))
        out["completion_tokens"] += int(sd.get("completion_tokens", 0))
        out["tokens_total"] += int(sd.get("prompt_tokens", 0))
        out["tokens_total"] += int(sd.get("completion_tokens", 0))
        if stage.startswith("worker_") and isinstance(sd.get("metrics"), dict):
            m = sd["metrics"]
            out["prompt_tokens"] += int(m.get("prompt_tokens", 0))
            out["completion_tokens"] += int(m.get("completion_tokens", 0))
            out["tokens_total"] += int(m.get("prompt_tokens", 0))
            out["tokens_total"] += int(m.get("completion_tokens", 0))
            # Microloop-specific aggregates (zero for swarm-mode workers).
            out["microstep_count_total"] += int(m.get("microstep_count", 0))
            out["microstep_rejects_total"] += int(m.get("microstep_rejects", 0))
            out["blackboard_bytes_total"] += int(m.get("blackboard_bytes", 0))

    # Silent-diff signal: an event emitted by orchestrator when a write-mode
    # task type ran with no mutation tool calls anywhere in workers.
    out["no_diff_warning"] = out["events_kinds"].get("pipeline_no_diff_warning", 0) > 0

    return out


# --- SpecDD Lever 2 synthetic .sdd injection ------------------------------

def _inject_forbids_create_sdd(repo: Path, patterns: list[str]) -> None:
    """Drop a synthetic `<repo_basename>.sdd` at the cloned-repo root.

    Mirrors `benchmarks/swebench/adapter.write_swebench_sdd`. The basename
    matches the directory name so `find_all_sdd` picks it up via the
    standard `<dir>/<dir>.sdd` chain. Append the path to
    `.git/info/exclude` (per-repo, not tracked) so `git add -A` skips it
    during the PR cycle's commit step — keeps the contract out of the
    fixture's diff while still enforcing the operation-aware policy at
    write-time.

    Surfaced by the m5max_moe bake-off post-loop-boundary-fix
    (2026-05-10): GLM-4.5-Air-4bit, given full agentic loop runway,
    produced a vacuous orphan `tests/keyboard-shortcut.test.js` on
    neon-rain-implement-reset-shortcut that passed against the base SHA
    and triggered the vacuous_test gate at score time. The model's
    implementation diff was correct; the gating failure was scaffold
    creation. `Forbids creating` at the tool layer redirects the model
    away from creating new test scaffolding and toward editing existing
    repo files — the same architectural shift v1.6 shipped for the
    SWE-bench adapter.
    """
    if not patterns:
        return
    sdd_path = repo / f"{repo.name}.sdd"
    body = "# maintain-suite-fixture\n\n## Forbids creating\n"
    body += "\n".join(f"- {p}" for p in patterns) + "\n"
    sdd_path.write_text(body, encoding="utf-8")
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text() if exclude.is_file() else ""
    entry = f"{repo.name}.sdd"
    if entry not in existing.splitlines():
        with exclude.open("a") as fh:
            fh.write(f"\n# luxe synth .sdd (forbids_create injection)\n{entry}\n")


# --- branch retention -----------------------------------------------------
#
# Every run commits the agent's work to a new branch and nothing ever removed
# it, in BOTH the workspace clone and the fixture-cache origin it was pushed
# to. `luxe.pr.plan_branch_name` walks `<prefix>/<task>/<slug>`, `-2` … `-99`
# and then raises, so a fixture died permanently at ~99 runs on the same goal.
#
# That is worse than an outage: A/B arms run sequentially, so the arm running
# SECOND absorbs the exhaustion and its fixtures score 0 with a PRError the
# scoreboard renders as an ordinary failure. On 2026-08-10 that manufactured a
# clean-looking 116-vs-108 "regression" that was pure arm ordering
# (acceptance/pwir_rerun_2026_08_10/BRANCH-LEAK.md).
#
# Deleting the branch right after grading is NOT an option: scripts/
# regrade_local.py checks out the pushed branch to re-grade, so the recent ones
# have to survive. Hence a retention window — keep the newest N per goal slug,
# drop the rest, and say what was dropped (maintain_suite.sdd forbids silent
# truncation).
_BRANCH_RETENTION = int(os.environ.get("LUXE_BENCH_BRANCH_RETENTION", "25"))


def _prune_old_branches(repo: Path, prefix: str, keep: int,
                        log_fn=None) -> list[str]:
    """Drop all but the `keep` newest `<prefix>/*` branches, per goal slug.

    Grouped by slug because the allocator's 99-name budget is per slug, not per
    repo: 400 branches spread over 20 slugs is fine, 99 on one is fatal.
    Sorted by committerdate so "newest" means most recently produced.
    Never touches the checked-out branch (git refuses) or any other prefix.
    """
    # keep<=0 is a no-op, not a wipe: a misconfigured retention must not be
    # the thing that deletes every branch.
    if keep <= 0 or not Path(repo).is_dir():
        # A missing cwd makes subprocess raise FileNotFoundError before git
        # even starts, and housekeeping must never take down a bench run.
        return []
    r = subprocess.run(
        # Trailing slash, NOT `refs/heads/<prefix>/*` — the glob does not
        # descend and silently matches nothing, which would turn this into a
        # permanent no-op that still looks like it ran.
        ["git", "for-each-ref", "--sort=-committerdate",
         "--format=%(refname:short)", f"refs/heads/{prefix}/"],
        cwd=repo, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return []
    by_slug: dict[str, list[str]] = {}
    for name in (x for x in r.stdout.splitlines() if x.strip()):
        # strip a trailing -<n> so `foo` and `foo-7` share a bucket
        slug = re.sub(r"-\d+$", "", name)
        by_slug.setdefault(slug, []).append(name)   # already newest-first

    doomed = [n for names in by_slug.values() for n in names[keep:]]
    if not doomed:
        return []
    deleted: list[str] = []
    for i in range(0, len(doomed), 200):            # bounded argv
        chunk = doomed[i:i + 200]
        d = subprocess.run(["git", "branch", "-D", *chunk], cwd=repo,
                           capture_output=True, text=True, check=False)
        if d.returncode == 0:
            deleted.extend(chunk)
    if deleted and log_fn:
        log_fn(f"  pruned {len(deleted)} old {prefix}/* branch(es) in "
               f"{repo.name} (keeping newest {keep} per slug)")
    return deleted


def _prune_for_fixture(fixture: Fixture, clone: Path, log_fn=print) -> None:
    """Prune the clone AND the origin it pushes to. Best-effort: a prune
    failure must never fail a bench run."""
    try:
        from luxe.pr import load_pr_config
        prefix = load_pr_config().branch_prefix
    except Exception:
        prefix = "luxe"
    origin = Path(fixture.repo_url).expanduser() if fixture.repo_url else None
    for repo in (clone, origin):
        if repo is None or not repo.is_dir():
            continue
        try:
            _prune_old_branches(repo, prefix, _BRANCH_RETENTION, log_fn)
        except Exception:
            pass


# --- repo resolution ------------------------------------------------------

def _resolve_repo(fixture: Fixture, work_dir: Path) -> tuple[Path | None, str]:
    """Returns (path, error_message). path is None on failure."""
    if fixture.repo_path:
        p = Path(fixture.repo_path).expanduser().resolve()
        if not p.is_dir():
            return None, f"repo_path not a directory: {p}"
        if fixture.base_sha:
            r = subprocess.run(["git", "checkout", "-q", fixture.base_sha], cwd=p,
                               capture_output=True, text=True, check=False)
            if r.returncode != 0:
                return None, f"git checkout {fixture.base_sha} failed: {r.stderr.strip()}"
        _inject_forbids_create_sdd(p, fixture.forbids_create)
        return p, ""
    if fixture.repo_url:
        target = work_dir / f"{fixture.id}-clone"
        if target.exists():
            # Reuse existing clone; reset to base_sha and scrub working tree.
            # `git checkout` alone leaves modified/untracked files from the
            # prior variant on the same fixture, which makes `luxe maintain`
            # refuse to start (uncommitted-changes guard). 2026-05-09: surfaced
            # by the M5 Max multi-variant bake-off — variants 2-4 all rc=2'd.
            #
            # DETACH first, never `reset --hard` on whatever is checked out:
            # the previous run leaves HEAD on its own `luxe/...` branch, and
            # resetting that rewinds the branch to base_sha — destroying the
            # very commit regrade_local.py and hand-verification read (every
            # neon-rain clone branch -20..-29 sat at base ef953cc8).
            if fixture.base_sha:
                for cmd in (["git", "checkout", "-q", "-f", "--detach",
                             fixture.base_sha],
                            ["git", "clean", "-fdxq"]):
                    r = subprocess.run(cmd, cwd=target,
                                       capture_output=True, text=True, check=False)
                    if r.returncode != 0:
                        return None, f"{' '.join(cmd)} failed: {r.stderr.strip()}"
            _prune_for_fixture(fixture, target)
            _inject_forbids_create_sdd(target, fixture.forbids_create)
            return target, ""
        r = subprocess.run(["git", "clone", "--quiet", fixture.repo_url, str(target)],
                           capture_output=True, text=True, check=False)
        if r.returncode != 0:
            return None, f"git clone failed: {r.stderr.strip()[:200]}"
        if fixture.base_sha:
            r2 = subprocess.run(["git", "checkout", "-q", fixture.base_sha], cwd=target,
                                capture_output=True, text=True, check=False)
            if r2.returncode != 0:
                return None, f"git checkout {fixture.base_sha} failed: {r2.stderr.strip()}"
        _prune_for_fixture(fixture, target)
        _inject_forbids_create_sdd(target, fixture.forbids_create)
        return target, ""
    return None, "fixture has neither repo_path nor repo_url"


def _head_sha(repo: Path) -> str:
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                       capture_output=True, text=True, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def _write_diff_patch(repo: Path, base_sha: str, head_sha: str,
                      dest: Path) -> None:
    """Save `git diff --binary base_sha head_sha` to `dest` — the graded
    change, kept beside result.json so a regrade survives the commit being
    pruned from the fixture cache. Best-effort: a breadcrumb, not grading,
    so a git failure here leaves no file and never touches the verdict."""
    if not (base_sha and head_sha):
        return
    try:
        r = subprocess.run(["git", "diff", "--binary", base_sha, head_sha],
                           cwd=repo, capture_output=True, check=False,
                           timeout=120)
    except (OSError, subprocess.SubprocessError):
        return
    if r.returncode == 0:
        dest.write_bytes(r.stdout)


# --- subprocess helpers ----------------------------------------------------

def _ensure_luxe_importable() -> None:
    """Fail fast if `luxe` isn't importable from the active Python environment.

    The runner spawns `<sys.executable> -m luxe.cli` per fixture; if luxe isn't
    installed in the same env, every fixture errors with ModuleNotFoundError
    and 0 wall time. Surface this once, up front, with venv guidance.
    """
    try:
        import luxe  # noqa: F401
    except ImportError as e:
        repo_root = Path(__file__).parent.parent.parent
        candidate = repo_root / ".venv" / "bin" / "python"
        msg = [
            f"luxe is not importable from this Python ({sys.executable}).",
            f"  ImportError: {e}",
            "",
            "Activate the project venv first:",
            f"  source {repo_root}/.venv/bin/activate",
            "  python -m benchmarks.maintain_suite.run ...",
            "",
            "Or invoke the venv's python directly:",
            f"  {candidate} -m benchmarks.maintain_suite.run ...",
        ]
        sys.stderr.write("\n".join(msg) + "\n")
        sys.exit(2)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGTERM the child's process group, then SIGKILL whatever of the group
    is left after a 10s grace — unconditionally, because the leader exiting
    on SIGTERM says nothing about grandchildren that ignored it."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _run_capture(cmd: list[str], log_dir: Path,
                 env: dict | None = None,
                 timeout_s: float | None = None) -> tuple[int, str, str]:
    """Run cmd; tee stdout/stderr to log files; return (rc, stdout, stderr).

    `timeout_s` (when set) kills the subprocess if it exceeds the budget and
    returns rc=124 (matches GNU `timeout` convention) plus a synthetic stderr
    so the caller can surface the timeout cleanly. Without this, a single
    runaway luxe invocation freezes the whole suite.

    The child runs in its OWN process group and a timeout kills the whole
    group (SIGTERM, then SIGKILL) — the scripts/_archive/opencode_harness.py shape.
    `subprocess.run(timeout=)` kills only the direct child: luxe's own
    children (a bash tool call, a test run) survived the timeout and kept
    running into the next fixture, against the clone that fixture reuses.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env, start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        # The group is gone, so the pipes hit EOF: collect what was written.
        try:
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        stderr = ((stderr or "")
                  + f"\n\n[--per-fixture-timeout] killed after {timeout_s:.0f}s\n").lstrip()
        (log_dir / "stdout.log").write_text(stdout or "")
        (log_dir / "stderr.log").write_text(stderr)
        return 124, stdout or "", stderr
    except BaseException:
        # Its own session means ctrl+c no longer reaches the child through
        # the terminal — take the group down with us instead of orphaning it.
        _kill_group(proc)
        raise
    (log_dir / "stdout.log").write_text(stdout or "")
    (log_dir / "stderr.log").write_text(stderr or "")
    return proc.returncode, stdout or "", stderr or ""


def _fmt_tok(n: int) -> str:
    """Compact token count: 412956 → '413k', 1234567 → '1.2M', <10000 → raw."""
    if n < 10_000:
        return str(n)
    if n < 1_000_000:
        return f"{n / 1_000:.0f}k"
    return f"{n / 1_000_000:.1f}M"


def _stderr_excerpt(text: str, max_chars: int = 400) -> str:
    """Last few lines of stderr — used in state.last_error so the user sees
    *what* broke without grepping through log files."""
    text = (text or "").strip()
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return "...(truncated) " + text[-max_chars:]


def _diagnose_silent_failure(diag, log_dir: Path) -> list[str]:
    """When luxe ran but produced no work, scan logs for the actual cause and
    return a list of human-readable diagnostic lines for the verdict block."""
    notes: list[str] = []
    if diag.tokens_total == 0 and diag.wall_s < 5.0:
        notes.append(
            f"luxe ran for {diag.wall_s:.1f}s with 0 tokens — model calls "
            "never landed; likely a backend-config issue upstream of luxe"
        )
    # Scan stderr for known failure signatures.
    se = (log_dir / "stderr.log")
    if se.is_file():
        text = se.read_text(errors="replace")
        for pat, msg in [
            ("4xx-401", "oMLX is rejecting auth — set OMLX_API_KEY env var "
                        "and re-run"),
            ("4xx-403", "oMLX returned 403 forbidden — check API key permissions"),
            ("ConnectError", "couldn't reach oMLX — is `brew services start omlx` running?"),
            ("model is loading", "oMLX was still loading models — give it a minute "
                                  "and re-run"),
            ("out of memory", "oMLX hit OOM — model roster may be too large for RAM"),
            ("ModuleNotFoundError", "Python import error — check the .venv setup"),
        ]:
            if pat in text:
                notes.append(msg)
    return notes


def _is_silent_failure(diag, result=None) -> bool:
    """Heuristic: luxe terminated 'cleanly' but did no real work.

    Three positive signals that luxe ACTUALLY did work — any one rules out
    a silent-failure verdict:
      - tokens > 0 (some model call succeeded)
      - wall > 5s (luxe was busy, even if telemetry is incomplete)
      - diff produced or PR opened (the surest signal — luxe edited code)

    Without `result`, falls back to tokens+wall only (prior behaviour).
    """
    if result is not None and (result.diff_produced or result.pr_opened):
        return False
    return diag.tokens_total == 0 and diag.wall_s < 5.0


def _diagnose_no_tool_calls(diag, result, log_dir: Path) -> list[str]:
    """When luxe ran (tokens > 0 OR wall > 5s) but produced no diff in a
    write task, the model probably produced text-only output without tool
    calls. Surface this as actionable info for tuning prompts/configs."""
    notes: list[str] = []
    if result.diff_produced or result.pr_opened:
        return notes
    sm = diag.single_mode or {}
    if sm and sm.get("tool_calls_total", 0) == 0 and sm.get("final_text_chars", 0) > 0:
        notes.append(
            f"single mode: model emitted {sm['final_text_chars']} chars of "
            "final text but called ZERO tools — model accepted the task "
            "in prose without invoking edit_file/write_file. "
            "Prompt may need stronger 'you MUST call edit_file' framing."
        )
    elif sm and sm.get("aborted"):
        notes.append(f"single mode aborted: {sm.get('abort_reason', '?')}")
    elif diag.events_kinds.get("worker_end", 0) > 0 and not result.diff_produced:
        # Swarm with workers that ran but produced no diff
        notes.append(
            "swarm workers ran but no edits committed — workers may be "
            "blocked on backend/tool errors. Check ~/.luxe/runs/<run_id>/"
            "events.jsonl for `worker_end` status entries"
        )
    return notes


def _diagnose_step_limit(diag) -> list[str]:
    """luxe labelled the run incomplete: it stopped at the step limit with a
    change on disk (luxe/steplimit.py). Not a gate and no score change — a
    complete change can also run out of steps — but a printed PASS here was
    a broken diff in tuning_2026_10, so read it before crediting."""
    if diag.events_kinds.get("step_limit_incomplete", 0) > 0:
        return ["stopped at the step limit with a change on disk — luxe "
                "labelled it incomplete; hand-verify before crediting a PASS"]
    return []


def _diagnose_abort_report(diag) -> list[str]:
    """The model wrote no report; luxe wrote one from the run's records
    (luxe/abortreport.py). No score change."""
    if getattr(diag, "report_fallback", False):
        return ["model wrote no report — the report is luxe-generated "
                "(abort_report_written)"]
    return []


def _extract_run_id(text: str) -> str:
    m = re.search(r"run_id=([0-9a-f]{8,})", text)
    return m.group(1) if m else ""


def _luxe_maintain(
    repo: Path, fixture: Fixture, log_dir: Path,
    *,
    config: Path | None = None,
    timeout_s: float | None = None,
) -> tuple[int, str, str]:
    """Spawn `luxe maintain`. Returns (rc, run_id, stderr_excerpt).

    `config` overrides the default config (used by multi-variant runs to
    pin per-candidate model overlays).

    SpecDD Lever 1 (v1.4-prep): when the fixture has `requirements:`
    authored, write the spec to a temp file inside log_dir and pass
    `--spec-yaml <path>` to luxe maintain. luxe's reprompt block uses
    the spec validator gate when LUXE_REPROMPT_ON_DOC=1; otherwise
    behavior is unchanged from v1.3.2.
    """
    cmd = [
        sys.executable, "-m", "luxe.cli", "maintain",
        str(repo), fixture.goal,
        "--task", fixture.task_type,
        "--yes",
        # Keep models warm across fixtures. Without this, every fixture
        # pays cold-load tax (3-5s) on its first model touch.
        "--keep-loaded",
    ]
    if config:
        cmd.extend(["--config", str(config)])
    # SpecDD spec passthrough — only when the fixture has requirements.
    # The temp file lives in log_dir for traceability; rewritten each
    # invocation. spec.py's spec_to_yaml_dict round-trips the YAML.
    if fixture.requirements:
        from luxe.spec import spec_to_yaml_dict
        spec = fixture.to_spec()
        spec_path = log_dir / f"{fixture.id}.spec.yaml"
        spec_path.write_text(yaml.safe_dump(spec_to_yaml_dict(spec)))
        cmd.extend(["--spec-yaml", str(spec_path)])
    # Override commit.gpgsign per-invocation — same pattern as the SWE-bench
    # adapter (benchmarks/swebench/adapter.py:247-249). Without this, a global
    # commit.gpgsign=true + missing signing key (e.g. M5 inheriting M1's
    # signingkey path) blocks `git commit` after the agent writes files, and
    # the fixture is misreported as "no diff produced". Surfaced 2026-05-09 by
    # the M5 Max bake-off: 41/80 fixtures had successful file writes invisibly
    # killed at the commit step.
    env = os.environ.copy()
    env.setdefault("GIT_CONFIG_COUNT", "1")
    env.setdefault("GIT_CONFIG_KEY_0", "commit.gpgsign")
    env.setdefault("GIT_CONFIG_VALUE_0", "false")
    # Enable the mid-loop write-pressure injection by default for the
    # maintain_suite. The Mode B fix targets the read-loop failure mode
    # that surfaced on nothing-ever-happens-document-config (qwen3-coder
    # emitting 30 reads with 0 writes); turning it on cleared the last
    # bailing fixture and pushed the m5max_moe bake-off to 30/30. Honour
    # an explicit override from the caller (setdefault, not assignment)
    # so ablations can still run with LUXE_WRITE_PRESSURE=0.
    env.setdefault("LUXE_WRITE_PRESSURE", "1")
    # Recording-only (agents.sdd "Saved messages"): the run's conversation
    # lands in <run_dir>/messages*.jsonl.gz for failure diagnosis.
    if _SAVE_MESSAGES:
        env.setdefault("LUXE_SAVE_MESSAGES", "1")
    rc, out, err = _run_capture(cmd, log_dir, env=env, timeout_s=timeout_s)
    excerpt = _stderr_excerpt(err) if rc != 0 else ""
    return rc, _extract_run_id(out + err), excerpt


# --- diagnostics ----------------------------------------------------------

@dataclass
class Diagnostics:
    """Per-fixture diagnostic record — distilled from luxe run artefacts."""
    fixture_id: str
    run_id: str = ""
    wall_s: float = 0.0
    tokens_total: int = 0
    # Split of tokens_total. prompt_tokens = sum of input tokens billed across
    # all chat turns; completion_tokens = generated. Both come from the oMLX
    # `usage` block via the single_mode_done event. gen_tps is wall-bounded
    # (completion_tokens / wall_s) — it counts inter-turn overhead and tool
    # execution against the model, so it understates raw decode speed. For
    # accurate prefill/decode TPS see backend streaming work (stage 2).
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # Peak context_pressure (0.0-1.0 fraction of role_cfg.num_ctx) observed
    # across all steps of the mono run. Sourced from AgentResult via the
    # single_mode_done event. Populated 2026-05-26+; older artefacts default
    # to 0.0 (predate the measurement, not bad data).
    peak_context_pressure: float = 0.0
    stages_completed: list[str] = field(default_factory=list)
    stages_resumed: list[str] = field(default_factory=list)
    validator_status: str = ""
    validator_verified: int = 0
    validator_removed: int = 0
    citations_unresolved: int = 0
    citations_total: int = 0
    pr_url: str = ""
    pr_opened: bool = False
    is_draft: bool = False
    test_passed: bool | None = None
    events_kinds: dict[str, int] = field(default_factory=dict)
    single_mode: dict | None = None  # populated when single_mode_done event present
    # Microloop aggregates — zero for swarm/single runs.
    microstep_count: int = 0
    microstep_rejects: int = 0
    blackboard_bytes: int = 0
    no_diff_warning: bool = False
    # Bailout categorization — when a fixture FAILed, why? Useful signal
    # for distinguishing "model refused" from "model exhausted retries"
    # from "model emitted prose without ever calling tools".
    bailout_type: str = ""    # "" = no bailout (success/normal fail);
                              # "refusal" | "prose_only" | "no_engagement" |
                              # "stuck_after_done" | "stuck_no_output" |
                              # "schema_confusion" | "max_steps" |
                              # "context_overflow" | "no_diff_writes" |
                              # "aborted". Records written before
                              # 2026-10-21 used "context_overflow" for
                              # max-steps deaths; their bailout_reason
                              # ("max steps reached (N)") tells them apart.
    bailout_reason: str = ""  # human-readable evidence
    # True when luxe wrote the run's report itself because the model's final
    # text was empty (LUXE_ABORT_REPORT, luxe/abortreport.py; the
    # `abort_report_written` event). single_mode.final_text_chars still
    # measures the MODEL's text. Additive (2026-11-19); older records False.
    report_fallback: bool = False
    # True when this record was replayed from disk for a SKIP_DONE fixture
    # (never persisted as True — only set on the in-memory copy).
    cached: bool = False


# The server's "the prompt did not fit" answer, lowercased. Mirrors
# luxe.chat.session._WINDOW_SHAPED_ABORT (not imported: the bench path stays
# off the chat package). oMLX says "Prompt too long: N tokens exceeds max
# context window of M tokens" in a 400 that the loop records as
# "Backend error: ...".
_CONTEXT_OVERFLOW_SIGNS = (
    "context length",
    "context window",
    "context_length_exceeded",
    "maximum context",
    "prompt too long",
    "too many tokens",
)


_REFUSAL_PATTERNS = [
    re.compile(r"\bI\s+(?:cannot|can't|won't|will\s+not|am\s+unable\s+to)\b", re.IGNORECASE),
    re.compile(r"\bI'm\s+(?:unable|not\s+able)\s+to\b", re.IGNORECASE),
    re.compile(r"\b(?:cannot|can not)\s+(?:help|assist|provide|do)\b", re.IGNORECASE),
    re.compile(r"\bsorry,?\s+(?:I|but)\s+(?:cannot|can't|won't|am\s+unable)\b", re.IGNORECASE),
    re.compile(r"\bnot\s+possible\s+(?:to|for\s+me)\b", re.IGNORECASE),
]


def _classify_bailout(state: FixtureState, artefacts: dict) -> tuple[str, str]:
    """Categorize WHY a fixture went sideways. Returns (type, reason).

    Inspects the single_mode_done event (when present) and the run's
    synthesizer.md for refusal language. Empty type means "no bailout"
    (i.e., the run produced normal output — pass or fail by other means).
    """
    sm = artefacts.get("single_mode")
    if not sm:
        # Swarm/micro/phased path — no single_mode event. Best signal is
        # whether any worker invoked a mutation tool (no_diff_warning).
        if artefacts.get("no_diff_warning"):
            return "no_diff_writes", "write-mode task ran with no mutation tool calls"
        return "", ""

    aborted = bool(sm.get("aborted"))
    abort_reason = (sm.get("abort_reason") or "").lower()
    tool_calls = int(sm.get("tool_calls_total", 0))
    schema_rejects = int(sm.get("schema_rejects", 0))
    final_chars = int(sm.get("final_text_chars", 0))

    if aborted:
        # Did the run produce a PR? If yes, the model finished real work and
        # only got stuck on follow-up cleanup tool calls — different from a
        # truly broken run that produced nothing actionable.
        produced_output = bool(artefacts.get("pr_opened") or artefacts.get("pr_url"))
        if "stuck" in abort_reason and "loop" in abort_reason:
            if produced_output:
                return ("stuck_after_done",
                        f"work shipped (PR opened) but agent then "
                        f"tripped stuck-loop on cleanup; {abort_reason[:120]}")
            return ("stuck_no_output",
                    f"stuck-loop with no PR produced; {abort_reason[:120]}")
        if "max steps" in abort_reason:
            return "max_steps", abort_reason[:160]
        if (abort_reason.startswith("backend error")
                and any(sign in abort_reason for sign in _CONTEXT_OVERFLOW_SIGNS)):
            return "context_overflow", abort_reason[:160]
        if "schema" in abort_reason or schema_rejects > 3:
            return "schema_confusion", f"schema_rejects={schema_rejects}; {abort_reason[:120]}"
        return "aborted", abort_reason[:160] or "unspecified abort"

    if tool_calls == 0:
        # Read the synthesizer/single-mode report to check for refusal
        # language before classifying as plain prose-only.
        try:
            run_id = state.luxe_run_id
            if run_id:
                report_path = _luxe_run_dir(run_id) / "synthesizer.md"
                if report_path.is_file():
                    text = report_path.read_text(errors="replace")[:4000]
                    for pat in _REFUSAL_PATTERNS:
                        m = pat.search(text)
                        if m:
                            return ("refusal",
                                    f"refusal phrase {m.group(0)!r} in report; "
                                    f"final_text_chars={final_chars}")
        except OSError:
            pass
        if final_chars < 100:
            return "no_engagement", f"final_text_chars={final_chars}, 0 tool calls"
        return ("prose_only",
                f"final_text_chars={final_chars}, 0 tool calls — emitted prose "
                "without invoking edit_file/write_file")

    return "", ""


def build_diagnostics(state: FixtureState, artefacts: dict) -> Diagnostics:
    bailout_type, bailout_reason = _classify_bailout(state, artefacts)
    return Diagnostics(
        fixture_id=state.fixture_id,
        run_id=state.luxe_run_id,
        wall_s=float(artefacts.get("wall_s_total", 0.0)),
        tokens_total=int(artefacts.get("tokens_total", 0)),
        prompt_tokens=int(artefacts.get("prompt_tokens", 0)),
        completion_tokens=int(artefacts.get("completion_tokens", 0)),
        stages_completed=list(artefacts.get("stages_completed", [])),
        stages_resumed=list(artefacts.get("stages_resumed", [])),
        validator_status=str(artefacts.get("validator_status", "")),
        validator_verified=int(artefacts.get("validator_verified", 0)),
        validator_removed=int(artefacts.get("validator_removed", 0)),
        citations_unresolved=int(artefacts.get("citations_unresolved", 0)),
        citations_total=int(artefacts.get("citations_total", 0)),
        pr_url=str(artefacts.get("pr_url", "")),
        pr_opened=bool(artefacts.get("pr_opened", False)),
        is_draft=bool(artefacts.get("is_draft", False)),
        test_passed=artefacts.get("test_passed"),
        events_kinds=dict(artefacts.get("events_kinds", {})),
        single_mode=artefacts.get("single_mode"),
        peak_context_pressure=float(
            (artefacts.get("single_mode") or {}).get("peak_context_pressure", 0.0)
        ),
        microstep_count=int(artefacts.get("microstep_count_total", 0)),
        microstep_rejects=int(artefacts.get("microstep_rejects_total", 0)),
        blackboard_bytes=int(artefacts.get("blackboard_bytes_total", 0)),
        no_diff_warning=bool(artefacts.get("no_diff_warning", False)),
        bailout_type=bailout_type,
        bailout_reason=bailout_reason,
        report_fallback=bool(
            artefacts.get("events_kinds", {}).get("abort_report_written", 0)),
    )


# --- aggregate summary ----------------------------------------------------

def aggregate_diagnostics(diags: list[Diagnostics],
                          results: list[FixtureResult]) -> dict:
    """Produce config-tuning hints from observed run telemetry."""
    if not diags:
        return {}

    avg_wall = sum(d.wall_s for d in diags) / len(diags)
    avg_tokens = sum(d.tokens_total for d in diags) / len(diags)
    n_validator_ambiguous = sum(1 for d in diags if d.validator_status == "ambiguous")
    n_test_failed = sum(1 for d in diags if d.test_passed is False)
    n_citations_blocked = sum(1 for d in diags if d.citations_unresolved > 0)
    n_drafts = sum(1 for d in diags if d.is_draft)

    return {
        "fixtures_diagnosed": len(diags),
        "avg_wall_s": round(avg_wall, 1),
        "avg_tokens": int(avg_tokens),
        "validator_ambiguous_count": n_validator_ambiguous,
        "test_failed_count": n_test_failed,
        "citations_blocked_count": n_citations_blocked,
        "draft_pr_count": n_drafts,
        "tuning_hints": _tuning_hints(diags, results),
    }


def _tuning_hints(diags: list[Diagnostics],
                  results: list[FixtureResult]) -> list[str]:
    hints: list[str] = []
    if not diags:
        return hints
    n = len(diags)
    n_amb = sum(1 for d in diags if d.validator_status == "ambiguous")
    if n_amb / n > 0.3:
        hints.append(
            f"validator_status=ambiguous in {n_amb}/{n} fixtures: consider a "
            "stronger validator model or tighter worker prompts to reduce "
            "fabricated citations"
        )
    n_blocked = sum(1 for d in diags if d.citations_unresolved > 0)
    if n_blocked / n > 0.2:
        hints.append(
            f"citation_lint_blocked in {n_blocked}/{n} fixtures: synthesizer "
            "may need stronger 'preserve path:line + snippet' guidance"
        )
    long_runs = [d for d in diags if d.wall_s > 1800]  # > 30 min
    if long_runs:
        hints.append(
            f"{len(long_runs)} fixture(s) ran >30 min: consider raising "
            "worker max_steps cautiously OR reducing scope/decomposition"
        )
    test_failures = [d for d in diags if d.test_passed is False]
    if test_failures:
        hints.append(
            f"{len(test_failures)} fixture(s) had failing tests at PR-open: "
            "draft PRs were opened with test output in the body"
        )
    n_resumed = sum(1 for d in diags if d.stages_resumed)
    if n_resumed:
        hints.append(
            f"{n_resumed} fixture(s) resumed from stage cache — checkpoint "
            "system is exercising itself in production"
        )
    return hints


# --- decision: skip / fresh / resume --------------------------------------

class Decision(str, Enum):
    SKIP_DONE = "skip_done"
    SKIP_REQUIRED_ENV = "skip_required_env"
    SKIP_DRY_RUN = "skip_dry_run"
    RUN_FRESH = "run_fresh"


def decide(
    fixture: Fixture, state: FixtureState, *,
    force: bool, retry_errors: bool, retry_skipped: bool,
) -> tuple[Decision, str]:
    if force:
        return Decision.RUN_FRESH, "--force"
    if state.status == FixtureStatus.DONE:
        return Decision.SKIP_DONE, "already done; pass --force to re-run"
    if state.status == FixtureStatus.SKIPPED and not retry_skipped:
        return Decision.SKIP_DONE, f"previously skipped: {state.last_error or 'env'}"
    if state.status == FixtureStatus.ERROR and not retry_errors:
        return Decision.SKIP_DONE, "previous error; pass --retry-errors to retry"
    missing = [v for v in fixture.required_env if not os.environ.get(v)]
    if missing:
        return Decision.SKIP_REQUIRED_ENV, f"missing env: {', '.join(missing)}"
    return Decision.RUN_FRESH, "new run"


# --- per-fixture orchestration --------------------------------------------

def _load_cached_diag(output: Path, fixture_id: str, variant_id: str = "") -> Diagnostics | None:
    p = _fixture_dir(output, fixture_id, variant_id) / "diagnostics.json"
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return Diagnostics(**{k: v for k, v in d.items()
                          if k in Diagnostics.__dataclass_fields__})


def _load_cached_result(output: Path, fixture_id: str, variant_id: str = ""):
    p = _fixture_dir(output, fixture_id, variant_id) / "result.json"
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return FixtureResult(**{k: v for k, v in d.items()
                            if k in FixtureResult.__dataclass_fields__})


def _heal_stale_silent_failure(state: FixtureState, output: Path,
                                variant_id: str = "") -> bool:
    """If a fixture's cached diagnostics show a silent failure (wall<5s +
    tokens=0) AND it didn't actually do real work (no diff, no PR),
    reclassify state to ERROR AND clear luxe_run_id so the next decide()
    picks RUN_FRESH instead of skipping. Also heals the inverse case:
    a previously-ERROR-marked run that DID produce a diff/PR (false-
    positive single-mode silent-failure) gets reclassified back to DONE.
    Idempotent.

    Why clear luxe_run_id when truly silent: luxe still writes stage
    checkpoints to ~/.luxe/runs/<id>/stages/ during a silent-failed run,
    but those stages reflect 0-token blocked runs. `luxe resume` would
    happily load them as complete and exit in 0 seconds without re-trying.
    """
    if state.status not in (FixtureStatus.DONE, FixtureStatus.ERROR):
        return False
    diag = _load_cached_diag(output, state.fixture_id, variant_id)
    if diag is None:
        return False
    cached_result = _load_cached_result(output, state.fixture_id, variant_id)
    truly_silent = (diag.tokens_total == 0 and diag.wall_s < 5.0
                    and (cached_result is None
                         or (not cached_result.diff_produced
                             and not cached_result.pr_opened)))

    # Inverse heal: ERROR-flagged but actually a real pass (single-mode
    # telemetry was missing in the prior runner version). Fix the state.
    if (state.status == FixtureStatus.ERROR and cached_result is not None
            and not cached_result.error
            and (cached_result.diff_produced or cached_result.pr_opened)
            and cached_result.passed):
        state.status = FixtureStatus.DONE
        state.last_error = ""
        save_state(output, state, variant_id)
        return True

    if not truly_silent:
        return False
    if not state.luxe_run_id and state.status == FixtureStatus.ERROR:
        # Already cleared and ERROR — nothing more to heal.
        return False
    old_id = state.luxe_run_id
    prev_status = state.status.value
    state.status = FixtureStatus.ERROR
    state.luxe_run_id = ""
    state.last_error = (
        f"silent failure (cached diag: wall={diag.wall_s:.1f}s, tokens=0, "
        f"no diff, no PR); cleared luxe_run_id (was {old_id or '(none)'}) "
        f"so retry runs fresh (was status={prev_status})"
    )
    save_state(output, state, variant_id)
    return True


def _cached_outcome(fixture: Fixture, state: FixtureState, fdir: Path,
                    reason: str) -> tuple[FixtureResult, Diagnostics]:
    """What a SKIP_DONE fixture reports: derived from its STATE, never from
    whatever result.json happens to be on disk.

    DONE → the stored result (missing/corrupt → ERROR, not SKIP: a DONE
    fixture with no grade is a harness fault). ERROR → an error result
    carrying the last error. SKIPPED → a skip. The returned Diagnostics is
    flagged `cached` so the driver prints it as a replay, not live data.
    """
    diag = _load_cached_diag_from(fdir, fixture.id)
    diag.cached = True
    if state.status == FixtureStatus.DONE:
        rp = fdir / "result.json"
        try:
            d = json.loads(rp.read_text())
            fr = FixtureResult(**{k: v for k, v in d.items()
                                   if k in FixtureResult.__dataclass_fields__})
        except (json.JSONDecodeError, OSError, TypeError) as e:
            fr = FixtureResult(fixture_id=fixture.id,
                               error=f"state is done but result.json is unreadable "
                                     f"({type(e).__name__}); --force to re-run")
        return fr, diag
    if state.status == FixtureStatus.ERROR:
        return (FixtureResult(fixture_id=fixture.id,
                              error=state.last_error or "previous error"),
                diag)
    return (FixtureResult(fixture_id=fixture.id, skipped=True,
                          skipped_reason=reason),
            diag)


def _load_cached_diag_from(fdir: Path, fixture_id: str) -> Diagnostics:
    dp = fdir / "diagnostics.json"
    if dp.is_file():
        try:
            dd = json.loads(dp.read_text())
            return Diagnostics(**{k: v for k, v in dd.items()
                                  if k in Diagnostics.__dataclass_fields__})
        except (json.JSONDecodeError, OSError, TypeError):
            pass
    return Diagnostics(fixture_id=fixture_id)


def run_fixture(
    fixture: Fixture,
    output: Path,
    work_dir: Path,
    *,
    force: bool = False,
    retry_errors: bool = False,
    retry_skipped: bool = False,
    dry_run: bool = False,
    log: Callable = print,
    variant: Variant | None = None,
    overlay_dir: Path | None = None,
    per_fixture_timeout_s: float | None = None,
) -> tuple[FixtureResult, Diagnostics]:
    """Execute one fixture with full recovery semantics. Persists state.

    When `variant` is set, the fixture runs under that (mode, model) cell:
    state/result/diags namespace under output/<variant_id>/, and the CLI
    is invoked with the right --mode and per-variant overlay configs.
    """
    variant_id = variant.variant_id if variant else ""
    fdir = _fixture_dir(output, fixture.id, variant_id)
    state = load_state(output, fixture.id, variant_id=variant_id)
    state.fixture_id = fixture.id

    # Self-heal: if the prior run silent-failed but was saved as DONE
    # (pre-fix builds did this), reclassify to ERROR so retry semantics work.
    if _heal_stale_silent_failure(state, output, variant_id):
        log(f"  ↻ reclassified prior DONE → ERROR (silent failure detected "
            "in cached diagnostics)")

    decision, reason = decide(
        fixture, state,
        force=force, retry_errors=retry_errors, retry_skipped=retry_skipped,
    )
    log(f"  → decision: {decision.value}  ({reason})")
    if dry_run and decision == Decision.RUN_FRESH:
        return (FixtureResult(fixture_id=fixture.id, skipped=True,
                              skipped_reason="dry_run"),
                Diagnostics(fixture_id=fixture.id))
    if decision == Decision.SKIP_REQUIRED_ENV:
        state.status = FixtureStatus.SKIPPED
        state.last_error = reason
        save_state(output, state, variant_id)
        append_history(output, {
            "fixture": fixture.id, "decision": decision.value, "reason": reason,
        })
        return (FixtureResult(fixture_id=fixture.id, skipped=True,
                              skipped_reason=reason),
                Diagnostics(fixture_id=fixture.id))
    if decision == Decision.SKIP_DONE:
        return _cached_outcome(fixture, state, fdir, reason)

    # RUN_FRESH
    if force:
        state.luxe_run_id = ""  # discard cached run
    # The previous attempt's grade must not outlive this one. Without this a
    # re-run that ERRORs left the old result.json on disk, and the next
    # invocation's cached path reported the stale PASS for a fixture whose
    # state said error.
    for stale in ("result.json", "diagnostics.json", "diff.patch"):
        (fdir / stale).unlink(missing_ok=True)

    repo, err = _resolve_repo(fixture, work_dir)
    if repo is None:
        state.status = FixtureStatus.ERROR
        state.last_error = err
        state.attempts += 1
        state.last_attempt_ts = time.time()
        save_state(output, state, variant_id)
        append_history(output, {"fixture": fixture.id, "error": err})
        return (FixtureResult(fixture_id=fixture.id, error=err),
                Diagnostics(fixture_id=fixture.id))

    state.repo_path_used = str(repo)
    state.base_sha_used = fixture.base_sha or _head_sha(repo)
    state.head_sha_used = ""
    state.config_fp, state.config_fp_fields = config_fingerprint(variant)
    state.attempts += 1
    state.last_attempt_ts = time.time()
    state.status = FixtureStatus.RUNNING
    save_state(output, state, variant_id)

    # Resolve per-variant config overlay (when running against a specific model).
    overlay_path: Path | None = None
    if variant is not None:
        if overlay_dir is None:
            overlay_dir = output / "_overlays"
        overlay_path = make_overlay(variant, overlay_dir)

    if variant is not None:
        log(f"  → invoking `luxe maintain` ({variant.model_label})")
    else:
        log(f"  → invoking `luxe maintain` (default config)")
    rc, run_id, err_excerpt = _luxe_maintain(
        repo, fixture, fdir,
        config=overlay_path,
        timeout_s=per_fixture_timeout_s,
    )
    if rc == 124:
        # Killed by --per-fixture-timeout; mark ERROR so --retry-errors
        # picks it up cleanly on the next pass.
        state.status = FixtureStatus.ERROR
        state.last_error = (
            f"per-fixture timeout after {per_fixture_timeout_s:.0f}s; "
            "luxe killed mid-run"
        )
        state.luxe_run_id = ""
        save_state(output, state, variant_id)
        append_history(output, {
            "fixture": fixture.id, "rc": rc,
            "error": state.last_error, "variant": variant_id,
        })
        log(f"  ! per-fixture timeout — fixture marked ERROR")
        return (FixtureResult(fixture_id=fixture.id,
                              error=state.last_error),
                Diagnostics(fixture_id=fixture.id))
    if not run_id:
        state.status = FixtureStatus.ERROR
        state.last_error = (
            f"no run_id captured (rc={rc}); stderr: {err_excerpt}"
            if err_excerpt else f"no run_id captured (rc={rc})"
        )
        save_state(output, state, variant_id)
        append_history(output, {
            "fixture": fixture.id, "rc": rc, "error": state.last_error,
        })
        log(f"  ! {state.last_error[:200]}")
        return (FixtureResult(fixture_id=fixture.id, error=state.last_error),
                Diagnostics(fixture_id=fixture.id))
    state.luxe_run_id = run_id
    state.head_sha_used = _head_sha(repo)
    save_state(output, state, variant_id)
    _write_diff_patch(repo, state.base_sha_used, state.head_sha_used,
                      fdir / "diff.patch")

    artefacts = _read_run_artefacts(run_id)
    fr = grade_fixture(
        fixture, repo,
        pr_url=artefacts["pr_url"],
        pr_opened=artefacts["pr_opened"],
        citations_unresolved=artefacts["citations_unresolved"],
        citations_total=artefacts["citations_total"],
        base_sha=state.base_sha_used,
    )
    diag = build_diagnostics(state, artefacts)

    # Persist artefacts even on silent failure — the result.json + diag are
    # useful breadcrumbs.
    (fdir / "result.json").write_text(json.dumps(fr.to_dict(), indent=2))
    (fdir / "diagnostics.json").write_text(json.dumps(asdict(diag), indent=2,
                                                      default=str))

    # State classification: a "silent failure" means luxe terminated
    # cleanly but never reached the model AND did no real work (no diff,
    # no PR, no tokens, no time). Mark ERROR (not DONE) AND clear the
    # luxe_run_id so the next --retry-errors run starts fresh. The diff/PR
    # check is critical: a successful single-mode run shows tokens=0/wall=0
    # in the runner because single mode emits no per-stage events — but if
    # it produced a diff or a PR, that's a successful run, not silent.
    from luxe.agents.outcomes import is_server_failure
    if artefacts.get("push_error"):
        # Environment, not a verdict: the grade is kept in result.json for
        # inspection but the fixture is ERRORED so it is neither a pass nor a
        # fail on the scoreboard (maintain_suite.sdd).
        fr.error = f"environment: {artefacts['push_error'][:300]}"
        (fdir / "result.json").write_text(json.dumps(fr.to_dict(), indent=2))
        state.status = FixtureStatus.ERROR
        state.last_error = fr.error
    elif artefacts.get("no_mutations_reported") and fr.diff_produced:
        # luxe said it produced nothing and shipped nothing, yet base_sha..HEAD
        # in the workspace differs: work was committed outside luxe's view
        # (e.g. the agent's own `git commit` before luxe learned to ship it).
        # Grading that diff credits a deliverable nobody received, so it is
        # neither a pass nor a fail (2026-09 review, deps-audit).
        fr.error = ("harness: luxe reported no mutations but the workspace "
                    "differs from base_sha; the graded diff was never shipped")
        (fdir / "result.json").write_text(json.dumps(fr.to_dict(), indent=2))
        state.status = FixtureStatus.ERROR
        state.last_error = fr.error
    elif is_server_failure((artefacts.get("single_mode") or {}).get("abort_reason")):
        # The model server died mid-run: whatever is on disk is a cut-off run,
        # neither a pass nor a fail (2026-12 audit; 8 past fixtures were
        # scored, one of them 4/5). A fresh run is needed, not a resume.
        fr.error = ("infrastructure: "
                    + artefacts["single_mode"]["abort_reason"][:300])
        (fdir / "result.json").write_text(json.dumps(fr.to_dict(), indent=2))
        state.status = FixtureStatus.ERROR
        state.luxe_run_id = ""
        state.last_error = fr.error
    elif _is_silent_failure(diag, fr):
        notes = _diagnose_silent_failure(diag, fdir)
        state.status = FixtureStatus.ERROR
        state.luxe_run_id = ""
        state.last_error = (
            "silent failure (luxe never reached the model): "
            + (notes[0] if notes else f"wall={diag.wall_s:.1f}s, tokens=0")
        )
    else:
        state.status = FixtureStatus.DONE
        state.last_error = ""

    save_state(output, state, variant_id)
    append_history(output, {
        "fixture": fixture.id, "decision": decision.value,
        "rc": rc, "score": fr.score, "passed": fr.passed,
        "run_id": run_id, "wall_s": diag.wall_s,
        "status": state.status.value,
        "variant": variant_id,
    })
    return fr, diag


# --- top-level driver -----------------------------------------------------

def _load_fixtures(path: Path) -> list[Fixture]:
    # The shared loader: host-remaps the fixture-cache paths fixtures.yaml
    # pins under another user's home (benchmarks/maintain_suite/fixtures.py).
    return load_fixtures(path)


def _verdict(r: FixtureResult) -> str:
    if r.error: return "ERROR"
    if r.skipped: return "SKIP"
    if r.passed: return "PASS"
    return "FAIL"


def _describe_outcome(fixture: Fixture) -> str:
    """One-line summary of how the fixture is graded."""
    eo = fixture.expected_outcome
    kind = eo.get("kind", "?")
    if kind == "tests_pass":
        return f"diff non-empty AND `{eo.get('command', '?')}` returns rc=0"
    if kind == "regex_present":
        return f"changed files contain regex `{eo.get('pattern', '?')}`"
    if kind == "regex_absent":
        return f"changed files do NOT contain regex `{eo.get('pattern', '?')}`"
    if kind == "manual_review":
        return f"manual_review: {eo.get('criteria', '')[:70]}"
    return f"unknown outcome kind: {kind}"


_VARIANT_KEYS = frozenset({
    "model_label", "model_id", "mode", "system_prompt_id", "task_prompt_id",
    "task_overlay_id", "temperature", "repeat_penalty", "max_steps",
})


def _load_variants(path: Path) -> list[Variant]:
    """Load a variant matrix from YAML.

    Required schema:
        variants:
          - {model_label: <short>, model_id: <oMLX-id>}

    Optional per-cell overrides (prompt-shaping bake-off):
        system_prompt_id: baseline | cot | sot | hads_persona | combined
        task_prompt_id:   baseline | cot | sot | hads_persona | combined
        temperature:      float
        repeat_penalty:   float
        max_steps:        int   (harness ablation; suffixes variant_id `ms<N>`)

    Legacy entries with `mode: mono|single` are accepted (mode is ignored;
    luxe is mono-only as of v1.0). Entries with mode in {swarm, micro,
    phased} are rejected with an error pointing at the deletion.
    """
    raw = yaml.safe_load(path.read_text()) or {}
    out: list[Variant] = []
    for v in raw.get("variants") or []:
        # A dropped typo ran a second control arm under the treatment's name.
        if unknown := sorted(set(v) - _VARIANT_KEYS):
            raise ValueError(
                f"{path.name}: unknown key(s) {', '.join(map(str, unknown))} in "
                f"variant {v.get('model_label', '?')!r}; "
                f"known: {', '.join(sorted(_VARIANT_KEYS))}")
        mode = str(v.get("mode", "mono")).lower()
        if mode in ("swarm", "micro", "phased"):
            raise ValueError(
                f"variants.yaml: mode={mode!r} is no longer supported "
                "(swarm/micro/phased deleted in v1.0; luxe is mono-only). "
                "Drop the `mode` key or set it to `mono`."
            )
        out.append(Variant(
            model_label=str(v["model_label"]),
            model_id=str(v["model_id"]),
            system_prompt_id=str(v.get("system_prompt_id", "baseline")),
            task_prompt_id=str(v.get("task_prompt_id", "baseline")),
            task_overlay_id=str(v.get("task_overlay_id", "") or ""),
            temperature=(float(v["temperature"])
                          if v.get("temperature") is not None else None),
            repeat_penalty=(float(v["repeat_penalty"])
                             if v.get("repeat_penalty") is not None else None),
            max_steps=(int(v["max_steps"])
                       if v.get("max_steps") is not None else None),
        ))
    return out


def _clear_server_cache() -> None:
    """Clear oMLX's prompt-cache tiers (hot RAM + SSD) via the admin API.

    The `LUXE_BENCH_COLD_CACHE=1` hook — a port of micro-mind's
    erase-between-reps determinism fix (its lessons.md 2026-08-06): at
    temp=0 a cached vs cold prefix takes a different compute path, and the
    numerical drift can flip near-tie argmax, so accumulated server cache
    state is a hidden variable across fixtures and reps. Clearing before
    every fixture makes each run start from identical server state.

    Default OFF: the stock bench keeps oMLX's warm-cache behavior (85.4%
    measured hit rate) and its request stream stays byte-identical; flip
    the env only when chasing variance. Raises ModelStoreError on failure —
    the caller decides loudness (preflight aborts the bench; the per-fixture
    call surfaces as a fixture error).
    """
    from luxe.config import load_config
    from luxe.modelstore import OmlxAdmin

    cfg = load_config()
    with OmlxAdmin(base_url=cfg.omlx_base_url) as admin:
        admin.clear_caches()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="luxe acceptance suite")
    parser.add_argument("--fixtures", default=None,
                        help="Path to fixtures.yaml (default: alongside this file)")
    parser.add_argument("--output", default="./acceptance",
                        help="Where to write per-fixture state + results")
    parser.add_argument("--id", action="append", default=[],
                        help="Run only this fixture id (repeatable)")
    parser.add_argument("--all", action="store_true",
                        help="Run every fixture in the file")
    parser.add_argument("--force", action="store_true",
                        help="Force-run selected fixtures even if previously DONE; "
                             "discards cached luxe_run_id")
    parser.add_argument("--retry-errors", action="store_true",
                        help="Re-run fixtures whose last status was ERROR")
    parser.add_argument("--retry-skipped", action="store_true",
                        help="Re-run fixtures whose last status was SKIPPED "
                             "(e.g. after setting required env vars)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print decisions without invoking luxe")
    parser.add_argument("--work-dir", default=None,
                        help="Persistent clone dir. Default: ~/.luxe/bench-workspace "
                             "(pinned to keep the random-tempdir variance source out "
                             "of the model's prompts; see the 2026-05-02 lessons.md "
                             "entry on temp=0 variance). Pass an explicit path to "
                             "override; pass --ephemeral-work-dir to restore the "
                             "old fresh-tempdir behaviour.")
    parser.add_argument("--ephemeral-work-dir", action="store_true",
                        help="Use a fresh tempfile.mkdtemp for this run, cleaned up "
                             "at exit. The old default behaviour — restored for "
                             "callers that explicitly want process isolation. "
                             "Trades reproducibility for cleanliness.")
    parser.add_argument("--variants", default=None,
                        help="Path to a variants.yaml that defines (mode × model) "
                             "test cells. When set, each fixture runs once per "
                             "variant under output/<variant_id>/<fixture_id>/. "
                             "Default: single-variant mode=auto, no overlay.")
    parser.add_argument("--per-fixture-timeout", type=float, default=None,
                        help="Wall-clock cap (seconds) per fixture. If exceeded, "
                             "luxe is killed and the fixture is marked ERROR with "
                             "luxe_run_id cleared so --retry-errors restarts it "
                             "fresh. Recommended for long-running runs (e.g. "
                             "--per-fixture-timeout 1200 = 20 min).")
    parser.add_argument("--no-save-messages", action="store_true",
                        help="Don't export LUXE_SAVE_MESSAGES=1 to luxe "
                             "(default: each run saves its conversation to "
                             "<run_dir>/messages.jsonl.gz). Recording-only; "
                             "not part of the config fingerprint.")
    return parser


def _select_fixtures(args: argparse.Namespace,
                     fixtures_path: Path) -> list[Fixture] | None:
    """Apply --id / --all. None = nothing to run (the reason is printed;
    main exits 2)."""
    fixtures = _load_fixtures(fixtures_path)
    if args.id:
        wanted = set(args.id)
        fixtures = [f for f in fixtures if f.id in wanted]
        unknown = wanted - {f.id for f in fixtures}
        if unknown:
            print(f"unknown fixture id(s): {sorted(unknown)}")
            return None
    elif not args.all:
        print("No fixtures selected. Pass --all or --id <id>.")
        print(f"Available fixtures in {fixtures_path}:")
        for f in fixtures:
            print(f"  {f.id}\t{f.task_type}\t{f.goal[:60]}")
        return None
    if not fixtures:
        print("No matching fixtures.")
        return None
    return fixtures


def _origin_preflight_blocks(fixtures: list[Fixture], dry_run: bool) -> bool:
    """Origin preflight: every run pushes its branch to the fixture's origin
    (and regrade_local.py grades that pushed branch). A missing or read-only
    origin is an environment fault — refuse to start rather than spend hours
    producing runs whose push fails. --dry-run reports and carries on."""
    problems = sorted({origin_problem(f) for f in fixtures} - {""})
    if not problems:
        return False
    print("origin preflight failed:")
    for msg in problems:
        print(f"  - {msg}")
    return not dry_run


def _resolve_work_dir(args: argparse.Namespace) -> tuple[Path, bool]:
    """(work_dir, remove-it-at-exit).

    Pinned default (clones are reused; deterministic across runs) vs explicit
    path vs --ephemeral-work-dir (fresh tempdir, cleaned at exit). The pinned
    default is load-bearing for temp=0 reproducibility — random tempdir paths
    leak into bash/git tool output, which contaminates the model's prompt and
    produces different output even at greedy decoding. See the 2026-05-02
    lessons.md entry + project_workdir_variance_leak.md in the project memory.
    """
    if args.ephemeral_work_dir:
        return Path(tempfile.mkdtemp(prefix="luxe-acceptance-")), True
    if args.work_dir:
        work_dir = Path(args.work_dir).expanduser().resolve()
    else:
        work_dir = (Path.home() / ".luxe" / "bench-workspace").resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    return work_dir, False


def _print_header(fixtures_path: Path, fixtures: list[Fixture], output: Path,
                  work_dir: Path, variants: list[Variant]) -> None:
    print("\n━━━ luxe acceptance suite")
    print(f"fixtures: {fixtures_path}  ({len(fixtures)} selected)")
    print(f"output:   {output}")
    print(f"work_dir: {work_dir}")
    if variants:
        print(f"variants: {len(variants)} cells × {len(fixtures)} fixtures = "
              f"{len(variants) * len(fixtures)} runs")
        for v in variants:
            print(f"  - {v.variant_id}  ({v.model_id})")


def _cold_cache_preflight() -> bool:
    """Cold-cache mode preflight: fail the whole bench NOW if the clear
    endpoint is broken — a run where some fixtures cleared and some didn't
    is mixed-state, worse than either mode."""
    if os.environ.get("LUXE_BENCH_COLD_CACHE") != "1":
        return False
    _clear_server_cache()
    print("cold-cache: ON — oMLX hot+SSD prompt cache cleared before "
          "every fixture (LUXE_BENCH_COLD_CACHE=1)")
    return True


@dataclass
class _BenchRun:
    """What every fixture run in one bench invocation shares, plus the
    running tallies main() reports from."""
    args: argparse.Namespace
    output: Path
    work_dir: Path
    overlay_dir: Path | None
    cold_cache: bool
    total_runs: int
    results: list[FixtureResult] = field(default_factory=list)
    diags: list[Diagnostics] = field(default_factory=list)
    # Per-variant aggregation buckets so we can emit a comparison table
    # at the end without re-reading from disk.
    by_variant: dict[str, list[tuple[FixtureResult, Diagnostics]]] = field(
        default_factory=dict)
    completed_walls: list[float] = field(default_factory=list)  # rolling ETA window


def _eta_suffix(completed_walls: list[float], total_runs: int,
                run_idx: int) -> str:
    """ETA from the running average of completed fresh runs (cached ones
    don't burn wall, so they'd skew the estimate low)."""
    if not completed_walls:
        return ""
    avg_s = sum(completed_walls) / len(completed_walls)
    remaining = total_runs - run_idx + 1
    eta_min = (avg_s * remaining) / 60
    return f"  ETA ~{eta_min:.0f}min"


def _invoke_fixture(bench: _BenchRun, variant: Variant | None,
                    f: Fixture) -> tuple[FixtureResult, Diagnostics]:
    """run_fixture, with any non-interrupt exception recorded as an ERRORED
    fixture so the bench carries on."""
    args = bench.args
    try:
        if bench.cold_cache:
            _clear_server_cache()
        return run_fixture(
            f, bench.output, bench.work_dir,
            force=args.force,
            retry_errors=args.retry_errors,
            retry_skipped=args.retry_skipped,
            dry_run=args.dry_run,
            variant=variant,
            overlay_dir=bench.overlay_dir,
            per_fixture_timeout_s=args.per_fixture_timeout,
        )
    except KeyboardInterrupt:
        print("  [interrupted by user; state preserved]")
        raise
    except Exception as e:
        print(f"  [unexpected error: {type(e).__name__}: {e}]")
        return (FixtureResult(fixture_id=f.id, error=f"{type(e).__name__}: {e}"),
                Diagnostics(fixture_id=f.id))


def _print_verdict_line(r: FixtureResult, d: Diagnostics, end_ts: str,
                        run_elapsed: float) -> None:
    # Format elapsed as M:SS for legibility on long runs.
    mm, ss = divmod(int(run_elapsed), 60)
    elapsed_str = f"{mm}:{ss:02d}"
    # tokens shown as in/out/total. gen_tps~ is wall-bounded
    # (completion / wall_s) — includes tool-execution and inter-turn
    # overhead, so it understates raw MLX decode speed. Tilde flags
    # the approximation. Real prefill/decode TPS arrives with the
    # streaming-backend refactor (stage 2).
    tps_g = (d.completion_tokens / d.wall_s) if d.wall_s > 0 else 0.0
    tok_field = (f"tokens={_fmt_tok(d.prompt_tokens)}/"
                 f"{_fmt_tok(d.completion_tokens)}/"
                 f"{_fmt_tok(d.tokens_total)}")
    print(f"  {_verdict(r):5s}  [{end_ts} +{elapsed_str}]  "
          f"score={r.score}/{r.max_score}  "
          f"wall={d.wall_s:.0f}s  {tok_field}  "
          f"gen_tps~{tps_g:.0f}  "
          f"diff={r.diff_files}f  "
          f"validator={d.validator_status or '-'}  "
          f"cite={d.citations_unresolved}/{d.citations_total}"
          + ("  [cached]" if d.cached else ""))


def _print_run_notes(r: FixtureResult, d: Diagnostics, fdir: Path) -> None:
    """A fresh run's criteria breakdown and diagnostics, under its verdict."""
    # Per-criterion breakdown so the verdict reasoning is visible.
    for c in r.criteria_breakdown:
        mark = "✓" if c["earned"] == c["weight"] else (
            "·" if c["earned"] == 0 and c["weight"] == 0 else "✗"
        )
        print(f"        {mark} {c['criterion']}  "
              f"({c['earned']}/{c['weight']})  {c['detail'][:90]}")
    if d.stages_resumed:
        print(f"        resumed: {','.join(d.stages_resumed)}")
    # Silent-failure diagnostics for this run only.
    if _is_silent_failure(d, r) and not r.skipped and not r.error:
        for note in _diagnose_silent_failure(d, fdir):
            print(f"        ⚠ {note}")
    # Did-work-but-no-diff diagnostics: model emitted text without
    # tool calls, or workers ran but didn't commit edits.
    for note in _diagnose_no_tool_calls(d, r, fdir):
        print(f"        ⓘ {note}")
    for note in _diagnose_step_limit(d):
        print(f"        ⚠ {note}")
    for note in _diagnose_abort_report(d):
        print(f"        ⓘ {note}")


def _bench_one(bench: _BenchRun, run_idx: int, variant: Variant | None,
               f: Fixture) -> None:
    """One plan entry: progress line, run, verdict, notes; records the
    outcome on `bench`."""
    tag = f"[{variant.variant_id}] " if variant else ""
    run_start = time.monotonic()
    start_ts = time.strftime("%H:%M:%S", time.localtime())
    eta_str = _eta_suffix(bench.completed_walls, bench.total_runs, run_idx)
    print(f"\n━━━ run {run_idx}/{bench.total_runs}  [{start_ts}]"
          f"{eta_str}  {tag}{f.id}  [{f.task_type}]  {f.goal[:80]}")
    print(f"      grading: {_describe_outcome(f)}")
    r, d = _invoke_fixture(bench, variant, f)
    run_elapsed = time.monotonic() - run_start
    end_ts = time.strftime("%H:%M:%S", time.localtime())
    bench.results.append(r)
    bench.diags.append(d)
    if variant is not None:
        bench.by_variant.setdefault(variant.variant_id, []).append((r, d))
    # Differentiate cached-skip from a fresh run so warnings/diagnostics
    # below aren't read as live information when they're stale.
    cached_skip = d.cached
    # Cached skips finish in <1s and shouldn't poison the ETA.
    if not cached_skip and not r.skipped:
        bench.completed_walls.append(run_elapsed)
    _print_verdict_line(r, d, end_ts, run_elapsed)
    if cached_skip:
        # Cached display: just the score, don't pretend the cached
        # warnings/criteria are from this invocation.
        print("        (cached from prior run; --force to re-run)")
        return
    fdir = (bench.output / variant.variant_id / f.id) if variant \
        else (bench.output / f.id)
    _print_run_notes(r, d, fdir)


def _print_upstream_alert(attempted: list[tuple[FixtureResult, Diagnostics]],
                          n_silent: int, output: Path) -> None:
    print(f"  ⚠ {n_silent}/{len(attempted)} attempted fixtures had "
          "near-zero wall time and zero tokens — luxe never reached "
          "the model. Likely upstream config issue.")
    # Aggregate diagnostic notes from the silent failures.
    seen: set[str] = set()
    for r, d in attempted:
        if not _is_silent_failure(d, r):
            continue
        fdir = output / r.fixture_id
        for note in _diagnose_silent_failure(d, fdir):
            if note not in seen:
                seen.add(note)
                print(f"    → {note}")
    print()


def _print_release_gate(summary: dict) -> None:
    if summary.get("v1_release_gate_per_variant"):
        cleared_cells = [vid for vid, ok
                         in summary["v1_release_gate_per_variant"].items()
                         if ok]
        verdict = "YES" if cleared_cells else "NO"
        detail = (f" (cleared by: {', '.join(cleared_cells)})"
                  if cleared_cells
                  else " (per-cell ≥8/10 — no cell cleared)")
        print(f"  v1 release : {verdict}{detail}")
    else:
        print(f"  v1 release : {'YES' if summary['v1_release_gate'] else 'NO'} "
              f"(needs ≥8 of ≥10 passing)")


def _report_summary(bench: _BenchRun) -> dict:
    """Write summary.json and print the Summary block; returns the summary."""
    results, diags = bench.results, bench.diags
    # Multi-variant runs gate per cell, not in aggregate. Pass the
    # per-variant breakdown to summarize so the v1_release_gate flag
    # reflects "any cell ≥8/10", not "total passes ≥8 across all cells."
    per_variant_results: dict[str, list[FixtureResult]] = {}
    for vid, pairs in bench.by_variant.items():
        per_variant_results[vid] = [r for r, _ in pairs]
    summary = summarize(
        results,
        per_variant=per_variant_results if per_variant_results else None,
    )
    summary["diagnostics"] = aggregate_diagnostics(diags, results)

    # Global silent-failure alert: when most fixtures had wall<5s+tokens=0
    # the issue is upstream of luxe (auth, network, oMLX) — surface it
    # ABOVE the per-fixture grades so it's the first thing the user sees.
    attempted = [(r, d) for r, d in zip(results, diags)
                 if not r.skipped and not r.error]
    n_silent = sum(1 for r, d in attempted if _is_silent_failure(d, r))
    upstream_issue = attempted and n_silent >= max(1, len(attempted) // 2)

    (bench.output / "summary.json").write_text(json.dumps(summary, indent=2))

    print("\n━━━ Summary")
    if upstream_issue:
        _print_upstream_alert(attempted, n_silent, bench.output)
    print(f"  fixtures   : {summary['fixtures']}")
    print(f"  passed     : {summary['passed']}")
    print(f"  failed     : {summary['failed']}")
    print(f"  errored    : {summary['errored']}")
    print(f"  skipped    : {summary['skipped']}")
    print(f"  score      : {summary['score']}/{summary['max_score']}")
    _print_release_gate(summary)
    d_agg = summary.get("diagnostics", {})
    if d_agg.get("tuning_hints"):
        print("\n  Tuning hints:")
        for h in d_agg["tuning_hints"]:
            print(f"    - {h}")
    return summary


def _variant_stats(pairs: list[tuple[FixtureResult, Diagnostics]]) -> dict:
    """One variant's comparison numbers, unrounded (the table and
    comparison.json round them differently)."""
    ok = [(r, d) for r, d in pairs if not r.error]
    attempted_v = [(r, d) for r, d in ok if not r.skipped]
    avg_wall = (sum(d.wall_s for _, d in attempted_v) / len(attempted_v)
                if attempted_v else 0.0)
    avg_tok = (sum(d.tokens_total for _, d in attempted_v) / len(attempted_v)
               if attempted_v else 0.0)
    avg_in = (sum(d.prompt_tokens for _, d in attempted_v) / len(attempted_v)
              if attempted_v else 0.0)
    avg_out = (sum(d.completion_tokens for _, d in attempted_v) / len(attempted_v)
               if attempted_v else 0.0)
    # Wall-bounded gen TPS — see per-fixture print for caveats.
    total_out = sum(d.completion_tokens for _, d in attempted_v)
    total_wall = sum(d.wall_s for _, d in attempted_v)
    # Bailout breakdown per variant — counts each bailout type
    # so the table at-a-glance shows whether failures are
    # refusals, prose-only, stuck-loops, etc.
    bailout_counts: dict[str, int] = {}
    for _, d in attempted_v:
        if d.bailout_type:
            bailout_counts[d.bailout_type] = (
                bailout_counts.get(d.bailout_type, 0) + 1)
    return {
        "passed": sum(1 for r, _ in ok if r.passed),
        "failed": sum(1 for r, _ in ok if not r.passed and not r.skipped),
        "errored": sum(1 for r, _ in pairs if r.error),
        "avg_wall": avg_wall, "avg_tok": avg_tok,
        "avg_in": avg_in, "avg_out": avg_out,
        "avg_gen_tps": (total_out / total_wall) if total_wall > 0 else 0.0,
        # Microloop-specific signals — non-zero only on micro runs.
        "total_rej": sum(d.microstep_rejects for _, d in attempted_v),
        "bailouts": bailout_counts,
    }


def _report_comparison(bench: _BenchRun, n_fixtures: int) -> None:
    """Per-variant comparison table + comparison.json (--variants only)."""
    print("\n━━━ Mode × Model comparison")
    header = (f"  {'variant':32s}  {'pass':>4}  {'fail':>4}  {'err':>3}  "
              f"{'avg_wall':>8}  {'avg_in':>7}  {'avg_out':>7}  "
              f"{'gen_tps~':>8}  "
              f"{'bailouts':<28}")
    print(header)
    print(f"  {'-' * (len(header) - 2)}")
    cmp_rows: dict[str, dict] = {}
    for vid, pairs in bench.by_variant.items():
        s = _variant_stats(pairs)
        bailout_summary = (", ".join(f"{t}×{n}" for t, n in
                                      sorted(s["bailouts"].items()))
                           or "—")
        print(f"  {vid:32s}  {s['passed']:>4}  {s['failed']:>4}  "
              f"{s['errored']:>3}  "
              f"{s['avg_wall']:>7.1f}s  {_fmt_tok(int(s['avg_in'])):>7}  "
              f"{_fmt_tok(int(s['avg_out'])):>7}  "
              f"{s['avg_gen_tps']:>8.1f}  "
              f"{bailout_summary:<28}")
        cmp_rows[vid] = {
            "passed": s["passed"], "failed": s["failed"],
            "errored": s["errored"],
            "avg_wall_s": round(s["avg_wall"], 1),
            "avg_tokens": int(s["avg_tok"]),
            "avg_prompt_tokens": int(s["avg_in"]),
            "avg_completion_tokens": int(s["avg_out"]),
            # Wall-bounded: completion / wall_s (includes tool exec
            # and inter-turn overhead). Underestimates raw decode TPS.
            "gen_tps_wall": round(s["avg_gen_tps"], 2),
            "microstep_rejects_total": s["total_rej"],
            "bailouts": s["bailouts"],
            "fixtures": len(pairs),
        }
    (bench.output / "comparison.json").write_text(json.dumps({
        "variants": cmp_rows, "fixtures": n_fixtures,
    }, indent=2))
    print(f"\n  Per-fixture mode breakdown saved: {bench.output}/comparison.json")


def _bench_end_unload() -> None:
    """End-of-bench unload — releases models the per-fixture --keep-loaded
    leaves resident. Without this the user's RAM stays occupied after the
    bench completes. Best-effort: failures here don't block the exit code or
    the work-dir cleanup."""
    try:
        from luxe.backend import Backend as _UnloadBackend
        _ub = _UnloadBackend(model="(bench-end-unload)")
        unload_results = _ub.unload_all_loaded()
        if unload_results:
            n_ok = sum(1 for v in unload_results.values() if v)
            print(f"\n[bench end] unloaded {n_ok}/{len(unload_results)} "
                  f"model(s) from oMLX")
    except Exception as e:
        print(f"\n[bench end] model unload skipped: {e}")


def _report_ledger(output: Path, plan: list) -> None:
    """Print the run-ledger audit (ledger.py). Report-only: it never changes
    the exit code, and an audit bug is printed, not raised, so it can't cost
    a finished bench its summary."""
    from benchmarks.maintain_suite.ledger import check_ledger, render
    expected = [(v.variant_id if v else "", f.id) for v, f in plan]
    try:
        print(render(check_ledger(output, expected)))
    except Exception as e:  # noqa: BLE001 — the audit must not fail the bench
        print(f"  ledger     : audit failed ({type(e).__name__}: {e})")


def _fingerprint_preflight(output: Path, plan: list, args) -> bool:
    """Refuse to resume over DONE cells produced under another configuration.
    Crediting them would mix arms; re-running them would delete their
    evidence. So stop, name them and the changed fields, and let the operator
    choose: --force re-runs, a new --output keeps both."""
    stale, legacy = stale_done_cells(output, plan)
    if legacy:
        print(f"  note: {legacy} done cell(s) predate config fingerprints "
              f"and are reused unchecked")
    if not stale or args.force:
        return True
    print(f"\n✗ {len(stale)} done cell(s) in {output} were produced under a "
          f"different configuration:")
    for line in stale[:20]:
        print(f"    {line}")
    if len(stale) > 20:
        print(f"    … {len(stale) - 20} more")
    print("  Re-run them with --force, or use a new --output to keep both.")
    return False


def main() -> int:
    _ensure_luxe_importable()
    args = _build_parser().parse_args()
    global _SAVE_MESSAGES
    _SAVE_MESSAGES = not args.no_save_messages

    fixtures_path = Path(args.fixtures) if args.fixtures else \
        Path(__file__).parent / "fixtures.yaml"
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)

    fixtures = _select_fixtures(args, fixtures_path)
    if fixtures is None or _origin_preflight_blocks(fixtures, args.dry_run):
        return 2
    work_dir, cleanup_work_dir = _resolve_work_dir(args)

    # Variant matrix — when set, each fixture runs once per (mode, model) cell.
    variants: list[Variant] = []
    if args.variants:
        variants = _load_variants(Path(args.variants))
        if not variants:
            print(f"variants file {args.variants} loaded zero variants — nothing to do.")
            return 2

    _print_header(fixtures_path, fixtures, output, work_dir, variants)
    # Iteration plan: flat list of (variant|None, fixture) pairs, variant-
    # major. Single-variant mode preserves the legacy output layout (no
    # variant subdir).
    plan: list[tuple[Variant | None, Fixture]] = (
        [(v, f) for v in variants for f in fixtures] if variants
        else [(None, f) for f in fixtures])
    if not _fingerprint_preflight(output, plan, args):
        return 2
    bench = _BenchRun(
        args=args, output=output, work_dir=work_dir,
        overlay_dir=output / "_overlays" if variants else None,
        cold_cache=_cold_cache_preflight(), total_runs=len(plan))
    try:
        for run_idx, (variant, f) in enumerate(plan, start=1):
            _bench_one(bench, run_idx, variant, f)
        summary = _report_summary(bench)
        _report_ledger(output, plan)
        if bench.by_variant:
            _report_comparison(bench, len(fixtures))
        return 0 if summary["v1_release_gate"] else 1
    finally:
        _bench_end_unload()
        if cleanup_work_dir:
            import shutil
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
