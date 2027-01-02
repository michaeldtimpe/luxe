"""Tests for the mono-mode prompt registry.

These tests guard the editing norm declared in `prompts.py`:
all mono prompt edits must go through the registry, NOT through scattered
literals in `single.py` or anywhere else. The duplication regression test
catches the most likely violation — someone copy-pasting the baseline
system prompt into `single.py` while editing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from luxe.agents.prompts import PROMPT_REGISTRY, PromptVariant, get


_BASELINE_OPENING = "You are a code maintenance specialist working on a single repository."


def test_baseline_entry_exists_and_has_expected_opening():
    """Sanity check that the baseline cell of the bake-off is what we
    think it is."""
    bv = get("baseline")
    assert isinstance(bv, PromptVariant)
    assert bv.system.startswith(_BASELINE_OPENING)
    assert bv.task_prefix.startswith("Begin by reading")


def test_all_documented_variants_are_registered():
    """Every variant cited in jiggly-baking-kahan.md §1 must be present.
    A typo in a variant id silently falls back to baseline if `get()`
    weren't strict — make sure it's strict and named consistently."""
    expected = {"baseline", "cot", "sot", "hads_persona", "combined"}
    assert expected <= set(PROMPT_REGISTRY)


def test_chat_conversational_variant_is_registered_and_non_maintenance():
    """The interactive chat slot's persona must exist and must NOT carry the
    maintenance framing that made a bare greeting explore the repo."""
    assert "chat_conversational" in PROMPT_REGISTRY
    v = get("chat_conversational")
    assert "CONVERSATION" in v.system
    # It must not open like the code-maintenance specialist baseline.
    assert "code maintenance specialist" not in v.system
    # No "final report" contract — that framing produced repo audits on "hello".
    assert "final report" not in v.task_prefix.lower()


def test_get_raises_keyerror_with_available_list_on_miss():
    with pytest.raises(KeyError) as excinfo:
        get("does_not_exist")
    msg = str(excinfo.value)
    assert "does_not_exist" in msg
    assert "available" in msg
    # Available list should include at least baseline so authors can recover.
    assert "baseline" in msg


def test_cot_task_prefix_uses_markdown_not_xml():
    """CoT v2 uses a `## Plan` markdown header instead of `<plan>` XML tags.
    Smoke probe (2026-04-30) showed Qwen3 collided XML tags with its native
    tool-call format and emitted `</parameter></function></tool_call>` in
    place of `</plan>`, dropping tool_calls_total to zero. Regression guard:
    no XML plan tags in the directive."""
    cot = get("cot")
    assert "## Plan" in cot.task_prefix
    # The XML form must NOT come back — it's the failure mode we fixed.
    assert "<plan>" not in cot.task_prefix
    assert "</plan>" not in cot.task_prefix


def test_cot_task_prefix_marks_plan_as_scaffolding():
    """The plan-as-deliverable trap was the second CoT v1 failure: the
    model treated the plan AS the response and stopped. v2 explicitly
    frames the plan as scaffolding and adds a prose cap."""
    cot = get("cot")
    pf = cot.task_prefix
    assert "scaffolding" in pf or "NOT the deliverable" in pf
    # Anti-deliberation guard.
    assert "200 words" in pf or "tool call" in pf


def test_sot_system_includes_skeleton_first():
    sot = get("sot")
    assert "Skeleton first" in sot.system
    assert "signature" in sot.system.lower()


def test_hads_persona_uses_xml_tags():
    """HADS variant restructures the same content with role/spec/context/
    contract tags. Failure to find them means the content was inlined."""
    hads = get("hads_persona")
    for tag in ("<role>", "</role>", "<spec>", "</spec>",
                "<context>", "</context>", "<contract>", "</contract>"):
        assert tag in hads.system, f"HADS system missing {tag!r}"


def test_combined_composes_hads_sot_cot():
    """combined = HADS persona + SoT skeleton-first appendix + CoT plan
    directive (v2 markdown form). If any drops out, the variant becomes
    indistinguishable from a smaller cell and the bake-off result is
    uninterpretable."""
    combined = get("combined")
    # HADS structure
    assert "<spec>" in combined.system
    # SoT skeleton-first appendix
    assert "Skeleton first" in combined.system
    # CoT v2 plan directive — markdown header, NOT XML
    assert "## Plan" in combined.task_prefix
    assert "<plan>" not in combined.task_prefix


def test_hads_spec_orders_actions_before_prose():
    """HADS v2 reorders the <spec> as strict FIRST/THEN/ONLY-AFTER steps
    so the model can't deliberate before its first tool call. Smoke probe
    (2026-04-30) showed v1 spent 471s churning self-talk without ever
    calling a tool; this test guards the FIRST/THEN structure."""
    hads = get("hads_persona")
    spec = hads.system
    assert "FIRST" in spec
    assert "THEN" in spec
    assert "ONLY AFTER" in spec
    # The key anti-deliberation line.
    assert "BEFORE producing" in spec or "before producing" in spec.lower()


def test_no_baseline_system_duplication_outside_registry():
    """Regression guard: nobody else should hold a copy of the baseline
    system prompt opening line. Catches the failure mode where a future
    editor copy-pastes the prompt into single.py instead of editing the
    registry."""
    src = Path(__file__).resolve().parent.parent / "src" / "luxe"
    duplicates: list[Path] = []
    for path in src.rglob("*.py"):
        if path.name == "prompts.py":
            continue
        try:
            text = path.read_text()
        except OSError:
            continue
        if _BASELINE_OPENING in text:
            duplicates.append(path)
    assert not duplicates, (
        f"baseline system prompt duplicated outside prompts.py in: "
        f"{[str(p.relative_to(src)) for p in duplicates]}. "
        "Edit prompts.py instead — the bake-off's baseline cell reads "
        "from the registry, not from these files."
    )


def test_all_variants_are_frozen():
    """PromptVariant is frozen; mutating an entry would silently corrupt
    cross-fixture cells if the same variant were shared. Confirm
    immutability."""
    bv = get("baseline")
    with pytest.raises(Exception):
        bv.system = "different"  # type: ignore[misc]


def test_variant_systems_are_non_empty():
    """No variant should ship an empty system prompt — that would silently
    blank the model's instructions."""
    for vid, v in PROMPT_REGISTRY.items():
        assert v.system.strip(), f"variant {vid!r} has empty system prompt"
        assert v.task_prefix.strip(), f"variant {vid!r} has empty task_prefix"


# --- Mode C citation-grounding directive REVERTED 2026-05-17 --
#
# The directive "Prefer exact line citations grounded in observed tool output.
# If you need to cite a line you haven't read, perform another `read_file` /
# `grep` call before citing. Only omit line numbers as a last resort — never
# invent them." was shipped to both _BASELINE_SYSTEM and _HADS_SYSTEM, then
# reverted same-day after a 3-rep A/B on nothing-doc-config showed catastrophic
# non-Pareto regression: rep_1 emitted 0 citations (model read "last resort"
# as "OK to skip"), rep_2 + rep_3 aborted with "Stuck in loop" (model looped
# on read_file/grep trying to ground every citation).
#
# These tests are regression guards: the phrases must STAY OUT of the prompts
# unless a follow-up plan introduces a different wording that has been
# explicitly re-validated against the loop-abort + citation-avoidance failure
# modes catalogued in project_doc_config_three_modes.md and
# feedback_citation_grounding_caused_loop_and_avoidance.md.

_REVERTED_DIRECTIVE_PHRASES = (
    "grounded in observed tool output",
    "haven't read",
    "Only omit line numbers as a last resort",
)


def test_baseline_system_does_not_carry_reverted_directive():
    """Regression guard: the 2026-05-17 directive caused loop-aborts and
    citation-avoidance on the A/B. It MUST NOT silently re-land without
    a fresh validation cycle that addresses the failure modes."""
    sys = get("baseline").system
    for phrase in _REVERTED_DIRECTIVE_PHRASES:
        assert phrase not in sys, (
            f"baseline system carries reverted directive phrase {phrase!r}; "
            f"see feedback_citation_grounding_caused_loop_and_avoidance.md "
            f"before re-adding"
        )


def test_hads_system_does_not_carry_reverted_directive():
    """Same regression guard for HADS — the directive landed in both
    _BASELINE_SYSTEM and _HADS_SYSTEM <contract> blocks; both were
    reverted."""
    sys = get("hads_persona").system
    for phrase in _REVERTED_DIRECTIVE_PHRASES:
        assert phrase not in sys, (
            f"hads_persona system carries reverted directive phrase {phrase!r}"
        )


# --- task-type overlays (Branch B) --

def test_get_overlay_returns_none_for_empty_string():
    """Empty string is the no-overlay sentinel that RoleConfig defaults
    to; must not raise."""
    from luxe.agents.prompts import get_overlay
    assert get_overlay("") is None


def test_get_overlay_raises_for_unknown_id():
    """A typo'd overlay id used to return None and silently run baseline
    prompts under the cell's label, contaminating the bake-off. It now
    raises like PromptVariants do (2026-09 review)."""
    from luxe.agents.prompts import get_overlay
    with pytest.raises(KeyError, match="does_not_exist"):
        get_overlay("does_not_exist")


def test_implement_via_cot_overlay_is_registered():
    """The Branch B sweep variant references implement_via_cot — must
    exist in TASK_OVERLAYS or the bench cell can't load."""
    from luxe.agents.prompts import TASK_OVERLAYS, get_overlay
    assert "implement_via_cot" in TASK_OVERLAYS
    overlay = get_overlay("implement_via_cot")
    assert overlay is not None
    assert overlay.by_task["implement"] == "cot"
    assert overlay.by_task["bugfix"] == "cot"


def test_document_strict_variant_is_registered():
    """Phase v1.1 B1: document_strict variant must exist for the
    document_strict_only overlay to resolve. Has baseline system
    (no persona change) + a stricter task_prefix demanding tool calls
    and component completeness."""
    from luxe.agents.prompts import PROMPT_REGISTRY, get
    assert "document_strict" in PROMPT_REGISTRY
    v = get("document_strict")
    # Baseline-system parity — overlay should not change the agent's persona,
    # only its task-completion expectations.
    assert v.system == PROMPT_REGISTRY["baseline"].system
    # Task prefix must contain the "MUST call edit_file/write_file" directive
    # (the load-bearing piece — this targets the lpe-typing under-engagement
    # pattern where the model adds 1 line of imports and stops).
    assert "edit_file" in v.task_prefix
    assert "write_file" in v.task_prefix
    # Task prefix must mention component-completeness — the second piece of
    # the gating intent (don't just satisfy ONE half of a multi-deliverable goal).
    assert "EVERY component" in v.task_prefix or "every component" in v.task_prefix


def test_document_strict_only_overlay_is_registered():
    """The doc-task overlay variant references document_strict_only —
    must exist in TASK_OVERLAYS. Maps document → document_strict only;
    other task types fall through to role-level defaults (no leakage of
    the strict directive into implement/manage/review tasks)."""
    from luxe.agents.prompts import TASK_OVERLAYS, get_overlay
    assert "document_strict_only" in TASK_OVERLAYS
    overlay = get_overlay("document_strict_only")
    assert overlay is not None
    assert overlay.by_task == {"document": "document_strict"}
    # Crucially: implement, bugfix, manage, review are NOT in by_task —
    # the overlay must miss for them and fall through to role default.
    assert "implement" not in overlay.by_task
    assert "manage" not in overlay.by_task


def test_document_strict_only_overlay_fires_only_on_document_tasks():
    """Resolve sanity check: with document_strict_only active, document
    routes to document_strict; every other task type routes to the
    role-level defaults. Defends against accidental leakage of the
    strict directive (which would regress Phase 1's finding that
    structural prompts hurt non-doc tasks)."""
    from luxe.agents.prompts import resolve_prompt_ids
    # Document → overlay fires.
    sys_id, task_id = resolve_prompt_ids(
        "document",
        system_prompt_id="baseline",
        task_prompt_id="baseline",
        task_overlay_id="document_strict_only",
    )
    assert sys_id == "document_strict"
    assert task_id == "document_strict"
    # Implement, bugfix, manage, review → fall through to role default.
    for task_type in ("implement", "bugfix", "manage", "review"):
        sys_id, task_id = resolve_prompt_ids(
            task_type,
            system_prompt_id="baseline",
            task_prompt_id="baseline",
            task_overlay_id="document_strict_only",
        )
        assert sys_id == "baseline", f"{task_type} leaked to overlay"
        assert task_id == "baseline", f"{task_type} leaked to overlay"


def test_manage_strict_variant_is_registered():
    """Phase v1.1 B2: manage_strict variant must exist for the
    manage_strict_only overlay to resolve. Targets the nothing-ever-
    happens-manage-deps-audit stuck-loop pattern (model reads
    requirements.txt repeatedly, hits the 2-repeat loop detector,
    no diff produced). Has baseline system + a stricter task_prefix
    naming the two failure modes (re-reading + reading-without-writing)."""
    from luxe.agents.prompts import PROMPT_REGISTRY, get
    assert "manage_strict" in PROMPT_REGISTRY
    v = get("manage_strict")
    # Baseline-system parity — overlay shouldn't change agent persona.
    assert v.system == PROMPT_REGISTRY["baseline"].system
    # Task prefix must call out the two failure modes by name.
    assert "loop detector" in v.task_prefix or "loop" in v.task_prefix.lower()
    assert "edit_file" in v.task_prefix
    assert "write_file" in v.task_prefix
    # Approach guidance — enumerate one-at-a-time.
    assert "ONE AT A TIME" in v.task_prefix


def test_manage_strict_only_overlay_is_registered():
    """The manage-task overlay variant references manage_strict_only —
    must exist in TASK_OVERLAYS. Maps manage → manage_strict only;
    other task types fall through to role-level defaults (no leakage
    into doc/implement/etc.)."""
    from luxe.agents.prompts import TASK_OVERLAYS, get_overlay
    assert "manage_strict_only" in TASK_OVERLAYS
    overlay = get_overlay("manage_strict_only")
    assert overlay is not None
    assert overlay.by_task == {"manage": "manage_strict"}
    # Crucially: implement, document, bugfix, review NOT in by_task —
    # the strict directive must not leak to other task types.
    assert "implement" not in overlay.by_task
    assert "document" not in overlay.by_task


def test_manage_strict_only_overlay_fires_only_on_manage_tasks():
    """Resolve sanity check: with manage_strict_only active, manage
    routes to manage_strict; every other task type routes to role-
    level defaults."""
    from luxe.agents.prompts import resolve_prompt_ids
    # Manage → overlay fires.
    sys_id, task_id = resolve_prompt_ids(
        "manage",
        system_prompt_id="baseline",
        task_prompt_id="baseline",
        task_overlay_id="manage_strict_only",
    )
    assert sys_id == "manage_strict"
    assert task_id == "manage_strict"
    # Implement, bugfix, document, review → fall through to role default.
    for task_type in ("implement", "bugfix", "document", "review"):
        sys_id, task_id = resolve_prompt_ids(
            task_type,
            system_prompt_id="baseline",
            task_prompt_id="baseline",
            task_overlay_id="manage_strict_only",
        )
        assert sys_id == "baseline", f"{task_type} leaked to overlay"
        assert task_id == "baseline", f"{task_type} leaked to overlay"


def test_swebench_strict_only_overlay_is_registered():
    """The swebench-task overlay variant references swebench_strict_only —
    must exist in TASK_OVERLAYS. Maps bugfix → swebench_bugfix only;
    other task types fall through. Activated via configs/single_64gb_
    swebench.yaml; the default config is unaffected."""
    from luxe.agents.prompts import PROMPT_REGISTRY, TASK_OVERLAYS, get_overlay
    assert "swebench_strict_only" in TASK_OVERLAYS
    overlay = get_overlay("swebench_strict_only")
    assert overlay is not None
    assert overlay.by_task == {"bugfix": "swebench_bugfix"}
    # Variant must be registered or resolve_prompt_ids will return an id
    # that get_prompt() then KeyErrors on.
    assert "swebench_bugfix" in PROMPT_REGISTRY
    # Crucially: implement, document, manage, review NOT in by_task —
    # the SWE-bench directive must not leak to other task types or it
    # contaminates the maintain_suite if someone accidentally points it
    # at this config.
    for other in ("implement", "document", "manage", "review", "summarize"):
        assert other not in overlay.by_task


def test_swebench_strict_only_overlay_fires_only_on_bugfix_tasks():
    """Resolve sanity check: with swebench_strict_only active, bugfix
    routes to swebench_bugfix; every other task type routes to role-
    level defaults."""
    from luxe.agents.prompts import resolve_prompt_ids
    sys_id, task_id = resolve_prompt_ids(
        "bugfix",
        system_prompt_id="baseline",
        task_prompt_id="baseline",
        task_overlay_id="swebench_strict_only",
    )
    assert sys_id == "swebench_bugfix"
    assert task_id == "swebench_bugfix"
    for task_type in ("implement", "document", "manage", "review", "summarize"):
        sys_id, task_id = resolve_prompt_ids(
            task_type,
            system_prompt_id="baseline",
            task_prompt_id="baseline",
            task_overlay_id="swebench_strict_only",
        )
        assert sys_id == "baseline", f"{task_type} leaked to overlay"
        assert task_id == "baseline", f"{task_type} leaked to overlay"


def test_respond_terminal_prompt_entries_are_removed():
    """The forge-hybrid Phase 3 (B2) respond variant + overlay were removed
    with the LUXE_RESPOND_TERMINAL mechanism (2026-09; refuted at 0/14
    adoption, agents.sdd "Removed mechanisms"). Nothing may route to a
    prompt that tells the model to call a tool that no longer exists."""
    from luxe.agents.prompts import PROMPT_REGISTRY, TASK_OVERLAYS
    assert "swebench_bugfix_respond" not in PROMPT_REGISTRY
    assert "swebench_strict_respond_only" not in TASK_OVERLAYS
    for pid, v in PROMPT_REGISTRY.items():
        assert "respond(message=" not in v.task_prefix, pid
        assert "respond(message=" not in v.system, pid


def test_swebench_bugfix_variant_contains_anti_reproducer_directives():
    """Surface-level guard against accidental edits that drop the key
    directives. The smoke run we're defending against was specifically
    'model creates reproducer scripts'; the prompt MUST forbid new
    files and MUST require single-tool-per-response (parallel-cliff
    defense). Doesn't lock exact wording, just key tokens."""
    from luxe.agents.prompts import get
    variant = get("swebench_bugfix")
    prefix = variant.task_prefix
    # Anti-new-files (anti-reproducer):
    assert "Do NOT create any new files" in prefix
    # Parallel-call-cliff defense:
    assert "ONE tool per response" in prefix
    # Test-edit guard:
    assert "Do NOT modify or add\ntests" in prefix or "Do NOT modify or add tests" in prefix
    # Tool-call hint biases toward search:
    assert "grep or find_symbol" in prefix


def test_swebench_strict_counterexample_only_overlay_is_registered():
    """The counterexample-heuristic A/B variant: bugfix → swebench_
    bugfix_counterexample. Used by configs/single_64gb_swebench_
    counterexample.yaml; default swebench config remains on the base
    variant."""
    from luxe.agents.prompts import PROMPT_REGISTRY, TASK_OVERLAYS, get_overlay
    assert "swebench_strict_counterexample_only" in TASK_OVERLAYS
    overlay = get_overlay("swebench_strict_counterexample_only")
    assert overlay is not None
    assert overlay.by_task == {"bugfix": "swebench_bugfix_counterexample"}
    assert "swebench_bugfix_counterexample" in PROMPT_REGISTRY
    for other in ("implement", "document", "manage", "review", "summarize"):
        assert other not in overlay.by_task


def test_swebench_bugfix_counterexample_extends_base_with_falsification_clause():
    """The +heuristic variant must contain everything the base variant
    does (anti-reproducer, single-tool, linear protocol) plus the
    falsification clause. Catches the silent-no-op case where the base
    prompt's structure changes and the .replace() call no-ops."""
    from luxe.agents.prompts import get
    base = get("swebench_bugfix").task_prefix
    var = get("swebench_bugfix_counterexample").task_prefix
    # Variant strictly extends base — every base directive still present:
    assert "Do NOT create any new files" in var
    assert "ONE tool per response" in var
    assert "Linear protocol (single pass):" in var
    assert "grep or find_symbol" in var
    # Falsification clause itself:
    assert "yields the expected result" in var
    assert "construct the more complex" in var.lower() or "Construct the more complex" in var
    # Variant is strictly longer:
    assert len(var) > len(base)


def test_swebench_exec_overlay_routes_bugfix_only():
    """Image-exec arm (2026-11-20): bugfix -> swebench_bugfix_exec, nothing
    else. Used only by configs/single_64gb_swebench_exec.yaml with
    `run.py --image-exec`."""
    from luxe.agents.prompts import PROMPT_REGISTRY, TASK_OVERLAYS, get_overlay
    assert "swebench_exec_only" in TASK_OVERLAYS
    assert get_overlay("swebench_exec_only").by_task == {"bugfix": "swebench_bugfix_exec"}
    assert "swebench_bugfix_exec" in PROMPT_REGISTRY


def test_swebench_bugfix_exec_invites_verification_not_static_analysis():
    """The exec variant lifts exactly the two constraints image exec makes
    obsolete (no new files; static analysis over running reproducers) and
    keeps the rest (source-only patch, no test edits, one tool per response)."""
    from luxe.agents.prompts import get
    var = get("swebench_bugfix_exec").task_prefix
    assert "Do NOT create any new files" not in var
    assert "rather than executing reproducers" not in var
    assert "scratch" in var and "removed automatically" in var
    assert "do not try to delete them" in var
    assert "re-run" in var
    assert "Do not edit existing tests" in var
    assert "ONE tool per response" in var
    assert "grep or find_symbol" in var


def test_resolve_prompt_ids_no_overlay_returns_role_defaults():
    """When no overlay is set, role-level system_prompt_id /
    task_prompt_id win regardless of task_type."""
    from luxe.agents.prompts import resolve_prompt_ids
    sys_id, task_id = resolve_prompt_ids(
        "implement",
        system_prompt_id="baseline",
        task_prompt_id="baseline",
        task_overlay_id="",
    )
    assert sys_id == "baseline"
    assert task_id == "baseline"


def test_resolve_prompt_ids_overlay_hits_for_matching_task_type():
    """implement_via_cot maps `implement` → cot. With that overlay
    active, an implement task picks up cot for both system and task."""
    from luxe.agents.prompts import resolve_prompt_ids
    sys_id, task_id = resolve_prompt_ids(
        "implement",
        system_prompt_id="baseline",
        task_prompt_id="baseline",
        task_overlay_id="implement_via_cot",
    )
    assert sys_id == "cot"
    assert task_id == "cot"


def test_resolve_prompt_ids_overlay_misses_falls_back_to_role():
    """implement_via_cot has no `document` entry — a document task with
    that overlay active must fall through to role-level defaults."""
    from luxe.agents.prompts import resolve_prompt_ids
    sys_id, task_id = resolve_prompt_ids(
        "document",
        system_prompt_id="baseline",
        task_prompt_id="baseline",
        task_overlay_id="implement_via_cot",
    )
    assert sys_id == "baseline"
    assert task_id == "baseline"


def test_resolve_prompt_ids_unknown_overlay_raises():
    """Typo'd overlay id is an error, not a silent fall-through to the role
    defaults (which ran a different arm than the variant label said)."""
    from luxe.agents.prompts import resolve_prompt_ids
    with pytest.raises(KeyError):
        resolve_prompt_ids(
            "implement",
            system_prompt_id="sot",
            task_prompt_id="baseline",
            task_overlay_id="typo_does_not_exist",
        )


def test_task_overlay_is_frozen():
    """TaskOverlay must be immutable so a runtime mutation can't change
    behaviour mid-sweep."""
    from luxe.agents.prompts import TaskOverlay
    overlay = TaskOverlay(by_task={"implement": "cot"})
    with pytest.raises(Exception):
        overlay.by_task = {"implement": "sot"}  # type: ignore[misc]


# --- reflect / verifier prompt surface (agents.sdd: new verifier wording needs
# a test here, even though it lives in reflect.py, not PROMPT_REGISTRY) --------

def test_reflect_multi_turn_prompt_is_benchmark_generic():
    """Anti-overfitting (agents.sdd Must-not): the multi_turn verifier must NOT
    encode benchmark semantics — never phrase the gap as 'a tool call was warranted'.
    It asks about the user's REQUEST being carried out."""
    from luxe.agents.reflect import assemble_multi_turn
    p = assemble_multi_turn("get the average", "Assistant said:\n- 91.67").lower()
    assert "tool call" not in p and "tool_call" not in p
    assert "carried out" in p


def test_reflect_swebench_prompt_targets_issue_resolution():
    from luxe.agents.reflect import assemble_swebench
    p = assemble_swebench("Bug: X crashes", "--- a/x.py\n+++ b/x.py").lower()
    assert "resolve" in p and "issue" in p


def test_reflect_system_prompt_is_critique_only():
    """The verifier must be told NOT to re-solve and to report ONLY functional
    problems (defends against second-pass solving + pedantic style nits)."""
    from luxe.agents.reflect import _VERIFIER_SYSTEM
    s = _VERIFIER_SYSTEM.lower()
    assert "do not rewrite" in s or "do not re-solve" in s or "not rewrite or re-solve" in s
    assert "functional" in s
    # explicitly excludes style/idiom from what counts as a problem
    assert "style" in s


def test_text_fallback_refused_message_says_what_happened_and_both_ways_on():
    """LUXE_TEXT_FALLBACK=strict. It must not hold anything a recovery could
    take for a call, and it must leave answering without one open."""
    from luxe.agents.prompts import TEXT_FALLBACK_REFUSED_MESSAGE as msg
    s = msg.lower()
    assert "was not run" in s
    assert "only that call" in s
    assert "without a call" in s
    assert "{" not in msg and "<" not in msg


def test_gitkit_hints_exist_and_are_directives():
    """The two gitkit directives live here (single source of truth) and read as
    markdown directives, never XML/registry variants. The old four (summary/review/
    refactor/plan) are gone — collapsed into gitaudit + gitchange."""
    from luxe.agents import prompts
    assert prompts.GIT_AUDIT_HINT.strip() and prompts.GIT_CHANGE_HINT.strip()
    s = prompts.GIT_AUDIT_HINT.lower()
    assert "do not write" in s          # read-only
    assert "final message" in s         # report-only discipline (WS1)
    for old in ("GIT_SUMMARY_HINT", "GIT_REVIEW_HINT", "GIT_REFACTOR_HINT",
                "GIT_PLAN_HINT", "GIT_REVIEW_CHUNK_HINT", "GIT_REFACTOR_SYNTH_HINT"):
        assert not hasattr(prompts, old), f"stale prompt {old}"


def test_git_audit_hint_combines_orientation_bugs_and_structure():
    """gitaudit = orientation + bugs/security + structural advice in ONE report."""
    from luxe.agents.prompts import GIT_AUDIT_HINT
    s = GIT_AUDIT_HINT.lower()
    assert "# repository audit" in s
    assert "**findings:" in s
    # bug/security remit (grounded, confirm-or-dismiss)
    assert "severity" in s and "line number" in s
    assert "drop it" in s and "lint" in s
    # structural remit folded in
    assert "structural improvements" in s
    # orientation/summary folded in
    assert "## repository summary & risk" in s and "use-risk" in s
    # points at the executable sibling
    assert "gitchange" in s


def test_git_audit_deep_hints_carry_both_sections_and_summary():
    from luxe.agents import prompts
    for hint in (prompts.GIT_AUDIT_CHUNK_HINT, prompts.GIT_AUDIT_SYNTH_HINT):
        s = hint.lower()
        assert "bugs & security" in s and "structural improvements" in s
        assert "# repository audit" in s
    assert "## Repository summary & risk" in prompts.GIT_AUDIT_SYNTH_HINT


def test_prior_findings_clause_only_on_gitchange():
    from luxe.agents import prompts
    for hint in (prompts.GIT_CHANGE_HINT, prompts.GIT_CHANGE_SYNTH_HINT):
        assert "<prior_findings>" in hint
    # the audit (read-only analysis) must NOT carry the change-plan-only clause
    assert "<prior_findings>" not in prompts.GIT_AUDIT_HINT


def test_git_audit_diff_hints_scope_tags_and_caveat():
    """Diff-audit hints (gitaudit --base/--pr): change-scoped, markdown contract
    (never JSON-only — the gitkit ramble finding), honest tag vocabulary
    (`likely-introduced` vs `pre-existing (touched code)`, never bare
    'introduced'), fixed heuristic caveat, no orientation section."""
    from luxe.agents import prompts
    for hint in (prompts.GIT_AUDIT_DIFF_HINT, prompts.GIT_AUDIT_DIFF_CHUNK_HINT,
                 prompts.GIT_AUDIT_DIFF_SYNTH_HINT):
        s = hint.lower()
        assert "# diff audit" in s
        assert "likely-introduced" in s
        assert "pre-existing (touched code)" in s
        assert "hunk overlap, not proof" in s
        assert "final message" in s                    # report-only discipline
        assert "fenced ```json" not in s               # markdown, never JSON-only
    s = prompts.GIT_AUDIT_DIFF_HINT.lower()
    assert "<change_diff>" in s
    assert "do not audit the whole repository" in s
    assert "orientation" in s and "repository summary" in s.replace("-", " ")
    # no whole-repo summary section in the diff shape
    assert "## repository summary & risk" not in s


def test_git_change_hints_emit_v1_schema_and_markdown_chunks():
    """gitchange single/synth emit the gitplan/v1 JSON; the CHUNK hint is markdown
    (the JSON-only ramble fix), recovered to JSON by the extract pass."""
    from luxe.agents import prompts
    assert "gitplan/v1" in prompts.GIT_CHANGE_HINT       # schema string preserved
    assert "gitplan/v1" in prompts.GIT_CHANGE_SYNTH_HINT
    c = prompts.GIT_CHANGE_CHUNK_HINT.lower()
    assert "# change plan" in c and "not json" in c      # markdown, not JSON
    assert "gitplan/v1" in prompts.GIT_CHANGE_EXTRACT_HINT


def test_git_brief_hint_is_orientation_only():
    """`luxe init`'s brief is injected into EVERY future turn as project
    memory, so it must stay orientation — an audit there would spend the
    memory budget on the thing that goes stale fastest (gitaudit owns
    analysis)."""
    from luxe.agents.prompts import GIT_BRIEF_HINT
    s = GIT_BRIEF_HINT.lower()
    assert "project brief" in s
    assert "do not write" in s                  # read-only pass
    assert "no findings" in s and "no risk audit" in s
    # the six sections the writer packages deterministically around
    for section in ("what this is", "stack", "layout", "running it",
                    "invariants", "where things stand"):
        assert section in s, section
    assert "50 lines" in s or "2,000 characters" in s   # bounded by construction
    assert "never invent" in s                   # grounding discipline


def test_git_workflow_hint_carries_the_git_discipline():
    """Chat-only <session_mode> hint (write mode + git project — the one
    state where the model can actually run git). The champion's defaults —
    command chains, merge pulls, unrequested pushes — are each wrong here,
    so the discipline rides the prompt, not the model's habits."""
    from luxe.agents.prompts import GIT_WORKFLOW_HINT
    s = GIT_WORKFLOW_HINT.lower()
    assert "one git command" in s                       # restricted shell: no chains
    assert "rebas" in s and "never" in s and "merge commit" in s
    assert "do not push" in s and "explicitly asked" in s
    assert "git status" in s and "git_diff" in s        # inspect before mutate
    assert "gh" in s and "merge" in s                   # gh: read fine, mutate on ask


class TestChatSelfIdentity:
    """The conversational persona names the MODEL, with luxe as the harness.

    2026-08-17 user decision. The old opening made every model claim to be the
    tool — wrong exactly where it matters most: a fallback session opened
    during an outage, where "which model am I actually talking to?" is the
    first question. The benchmark persona is untouched.
    """

    def test_a_known_model_is_named_and_luxe_is_the_harness(self):
        from luxe.agents.prompts import chat_system_for
        sys = chat_system_for("moonshotai/kimi-k3")
        assert sys.startswith("You are moonshotai/kimi-k3, an AI assistant")
        assert "through luxe" in sys
        assert not sys.startswith("You are luxe")

    def test_a_blank_model_degrades_to_the_previous_wording(self):
        """A session that cannot name its model must not invent one."""
        from luxe.agents.prompts import chat_system_for
        assert chat_system_for("").startswith("You are luxe, an AI assistant")
        assert chat_system_for("   ") == chat_system_for("")
        assert chat_system_for(None) == chat_system_for("")

    def test_the_degraded_form_is_the_registry_entry_byte_for_byte(self):
        from luxe.agents.prompts import chat_system_for
        assert chat_system_for("") == get("chat_conversational").system

    def test_only_the_identity_line_differs(self):
        """Everything below the opening is one shared body — a drift there
        would give two chat sessions different behavioural rules."""
        from luxe.agents.prompts import chat_system_for
        named = chat_system_for("some/model")
        plain = chat_system_for("")
        tail = "This is a CONVERSATION, not a batch job."
        assert named[named.index(tail):] == plain[plain.index(tail):]

    def test_the_persona_id_is_model_bound_and_resolves(self):
        from luxe.agents.prompts import chat_persona_id
        pid = chat_persona_id("org/some-model")
        assert pid != "chat_conversational"
        v = get(pid)
        assert "You are org/some-model" in v.system
        assert v.task_prefix == get("chat_conversational").task_prefix

    def test_a_blank_id_returns_the_plain_registry_id(self):
        from luxe.agents.prompts import chat_persona_id
        assert chat_persona_id("") == "chat_conversational"
        assert chat_persona_id(None) == "chat_conversational"

    def test_model_bound_ids_never_enter_the_registry(self):
        """PROMPT_REGISTRY is the bake-off's enumerable surface and is
        snapshotted (tests/golden/prompt_registry.json). One entry per model
        anybody ever chatted with would make that snapshot depend on session
        history."""
        from luxe.agents.prompts import chat_persona_id
        before = set(PROMPT_REGISTRY)
        get(chat_persona_id("org/brand-new-model"))
        assert set(PROMPT_REGISTRY) == before

    def test_the_benchmark_persona_is_untouched(self):
        v = get("baseline")
        assert v.system.startswith("You are a code maintenance specialist")
        assert "luxe" not in v.system


class TestContextPackPrompts:
    """LUXE_CONTEXT_PACK wording (runcontext.py fills it in; agents.sdd keeps
    prompt text in prompts.py)."""

    def test_pack_header_carries_the_caveat(self):
        from luxe.agents import prompts as P
        assert "read a file before relying on it" in P.CONTEXT_PACK_HEADER

    def test_dropped_menu_wording_is_gone(self):
        from luxe.agents import prompts as P
        assert not any(n.startswith("VALIDATION_MENU") for n in dir(P))

    def test_pack_is_not_a_registry_variant(self):
        texts = [v.system + v.task_prefix for v in PROMPT_REGISTRY.values()]
        assert not any("Context gathered" in t for t in texts)


def test_guest_prompt_offers_nothing_and_names_no_command():
    import re

    from luxe.agents import prompts as P
    before = set(PROMPT_REGISTRY)
    v = get(P.guest_persona_id("org/some-model"))
    assert v.system.startswith("You are org/some-model")
    assert "chat only" in v.system and "no access to files" in v.system
    for text in (v.system, v.task_prefix, P.GUEST_CHAT_HINT):
        assert not re.search(r"(?<!\w)/[a-z]{2,}", text)
    assert "nothing typed here can turn any of it on" in P.GUEST_CHAT_HINT
    assert set(PROMPT_REGISTRY) == before       # rendered, never registered


def test_web_owner_prompt_says_write_is_off_and_cannot_be_turned_on():
    import re

    from luxe.agents import prompts as P
    before = set(PROMPT_REGISTRY)
    v = get(P.web_owner_persona_id("org/some-model"))
    plain = get(P.chat_persona_id("org/some-model"))
    assert v.system.startswith("You are org/some-model")
    assert v.task_prefix == plain.task_prefix
    assert v.system.splitlines()[:-2] == plain.system.splitlines()[:-2]
    guide = P.session_guide(web_off=True, bash_allowlisted=False, can_write=False)
    assert "/web" in guide
    for text in (v.system, P.WEB_OWNER_CHAT_HINT, guide):
        assert not re.search(r"/(write|bash|goal)\b", text)
    assert "nothing typed here can turn them on" in P.WEB_OWNER_CHAT_HINT
    assert "not applied" in P.WEB_OWNER_CHAT_HINT
    assert set(PROMPT_REGISTRY) == before       # rendered, never registered
