#!/usr/bin/env python3
"""Mine `~/.luxe/` for tool-call failure classes. Read-only, stdlib only.

Evidence before code (the C1 half of the 2026-08-04 operability cycle): before
hardening anything in `agents/loop.py` or `tools/base.py`, count what actually
goes wrong on this host. A class earns a fix only at **≥5 occurrences across
≥2 distinct sessions** inside the window.

Sources, joined on `run_id = f"{session_id}-{turn_idx}"`:

  ~/.luxe/runs/<run_id>/events.jsonl       per-step `tool_call` + `single_mode_done`
  ~/.luxe/sessions/<id>/transcript.jsonl   per-turn assistant/error records
  ~/.luxe/sessions/<id>/debug.log          plain-text session log

Usage:
    python scripts/toolcall_taxonomy.py [--days 45] [--out <REPORT.md>]
                                        [--luxe-root ~/.luxe] [--quiet]

Buckets it cannot measure with today's records are reported as UNMEASURABLE
with the reason, never guessed at — an invented denominator is worse than a
missing one.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# The tool surface, used to classify a dispatched name as executable or not.
# Hand-maintained lists go stale silently and produce a WRONG denominator (a
# first draft of this script counted the real `cve_lookup`/`git_show`/
# `deps_audit` as hallucinations), so prefer the live registry when luxe is
# importable and fall back to this snapshot only when it isn't.
_FALLBACK_TOOLS = {
    # agents/single.py `_build_full_tool_surface`, all task types (2026-08-04)
    "bash", "bm25_search", "cve_lookup", "deps_audit", "edit_file",
    "find_symbol", "git_diff", "git_log", "git_show", "glob", "grep",
    "lint", "lint_js", "lint_rust", "list_dir", "read_file", "security_scan",
    "typecheck", "typecheck_ts", "vet_go", "write_file",
    "respond",                       # LUXE_RESPOND_TERMINAL=1 only
    # chat-only extra-tool seam (chat/repl.py `prepare_turn`)
    "update_ledger", "net_probe", "planeproxy_diag",
    "web_fetch", "web_search", "web_answer",
}
MCP_PREFIX = "mcp__"

#: Run-id prefixes belonging to BENCH APPARATUS, not agent behaviour: the
#: chunk-conclude A/B replay harness dispatches synthetic names (`foo`) by
#: construction, and the smoke drills are scripted. Counting them would put
#: harness noise above the evidence bar. Overridable with --include-apparatus.
APPARATUS_PREFIXES = ("ccab-", "smoke-", "test-", "capdrill-")


def known_tools() -> tuple[set[str], str]:
    """(names, provenance). Live registry when importable, snapshot otherwise."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
        from luxe.agents.single import _build_full_tool_surface
        langs = frozenset({"python", "javascript", "typescript", "go", "rust"})
        names: set[str] = set()
        for tt in ("manage", "implement", "review", "document", "bugfix",
                   "summarize", None):
            names |= set(_build_full_tool_surface(langs, None, tt)[1])
        names |= {"respond", "update_ledger", "net_probe", "planeproxy_diag",
                  "web_fetch", "web_search", "web_answer"}
        return names, "live registry (_build_full_tool_surface)"
    except Exception:
        return set(_FALLBACK_TOOLS), "static snapshot (luxe not importable)"

#: A class needs this much evidence before it justifies code.
BAR_OCCURRENCES = 5
BAR_SESSIONS = 2

_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>")
_RETRY_RE = re.compile(
    r"(transient-\w+|5xx-transient-\S+|5xx-terminal-\S+|5xx-empty-\w+|"
    r"4xx-\d+|unknown-error-\w+|exhausted-attempts|unexpected-\d+|"
    # 2026-09-26 classes (backend.py): terminal answered-failure shapes and
    # the no-longer-retried progress stall.
    r"200-error-body|200-malformed-body|stream-error-chunk|progress-stall|"
    # Waiting for a pending model unload (`Backend.unload_wait_s`).
    r"unload-pending|unload-wait-expired)")


@dataclass
class Bucket:
    """One failure class: how often, in how many distinct sessions, examples."""
    name: str
    what: str                       # what it means / why it would matter
    measurable: bool = True
    why_unmeasurable: str = ""
    count: int = 0
    sessions: set = field(default_factory=set)
    examples: list = field(default_factory=list)
    by_key: collections.Counter = field(default_factory=collections.Counter)

    def hit(self, session: str, example: str, key: str = "") -> None:  # noqa: D102
        self.count += 1
        self.sessions.add(session)
        if key:
            self.by_key[key] += 1
        if len(self.examples) < 8:
            self.examples.append(example)

    @property
    def clears_bar(self) -> bool:
        return (self.measurable
                and self.count >= BAR_OCCURRENCES
                and len(self.sessions) >= BAR_SESSIONS)

    @property
    def verdict(self) -> str:
        if not self.measurable:
            return "UNMEASURABLE"
        if self.count == 0:
            return "no occurrences"
        if self.clears_bar:
            return "CLEARS BAR"
        return (f"below bar ({self.count} occ / {len(self.sessions)} sess; "
                f"need {BAR_OCCURRENCES}/{BAR_SESSIONS})")


def _session_of(run_id: str) -> str:
    """`<session_id>-<turn_idx>` → session id; non-chat run ids pass through."""
    if "-" in run_id and run_id.rsplit("-", 1)[1].isdigit():
        return run_id.rsplit("-", 1)[0]
    return run_id


def _iter_jsonl(path: Path):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def _walk_dirs(root: Path):
    """One level of children — never `rglob` a user root (luxe.sdd)."""
    try:
        with os.scandir(root) as it:
            for entry in it:
                if entry.is_dir():
                    yield Path(entry.path)
    except OSError:
        return


def _new_buckets() -> dict[str, Bucket]:
    """Every class `collect` reports on, in report-detail order."""
    return {
        "schema_reject": Bucket(
            "schema_reject",
            "validate_args refused the arguments; the model got 'Schema error: …' "
            "back and had to self-correct"),
        "unknown_tool_name": Bucket(
            "unknown_tool_name",
            "a dispatched name outside the known tool surface → 'Unknown tool: X'"),
        "duplicate_storm": Bucket(
            "duplicate_storm",
            "a run where ≥3 tool calls were exact-argument repeats (dedup fired)"),
        "textfallback_drop": Bucket(
            "textfallback_drop",
            "assistant prose containing a literal <tool_call> block with no tool "
            "call recorded that turn — the candidate was parsed and DROPPED, and "
            "the model got no feedback at all"),
        "textfallback_recovered": Bucket(
            "textfallback_recovered",
            "a reply with no native call whose text held one, recovered as a "
            "call by `Backend.chat` (`backend`) or by the loop's fallback "
            "(`loop`). Not a failure by itself: `whole reply` is the fallback "
            "doing its job, `in other text` may be a quotation that was run"),
        "textfallback_refused": Bucket(
            "textfallback_refused",
            "LUXE_TEXT_FALLBACK=strict withheld a call because the reply held "
            "other text too. Not a failure by itself: for a quotation it is "
            "the intended result, for a model that wraps its calls in prose "
            "it is a lost call (a nudge follows only when configured)"),
        "empty_response": Bucket(
            "empty_response",
            "a completed (non-interrupted) turn whose assistant text was empty"),
        "aborted_run": Bucket(
            "aborted_run",
            "the loop aborted (step budget, watchdog, backend); abort_reason kept"),
        "turn_error": Bucket(
            "turn_error",
            "kind='error' transcript record — the turn raised and was reported"),
        "backend_retry": Bucket(
            "backend_retry",
            "backend.chat retry decisions (transient-*, 5xx-*, 4xx-*)"),
    }


@dataclass
class _Scan:
    """One `collect` pass: buckets, stats, and the two run-side indexes the
    session scan consults (which runs had tool events / direct drops)."""
    buckets: dict
    stats: collections.Counter
    tools: set
    cutoff: float
    tool_calls_by_run: collections.Counter = field(
        default_factory=collections.Counter)
    direct_drop_runs: set = field(default_factory=set)


@dataclass
class _RunState:
    """Per-run accumulators, fresh for every run directory — so a direct
    event only ever suppresses a proxy from its OWN run."""
    run_id: str
    session: str
    dups: int = 0
    in_window: bool = False
    direct_schema: int = 0
    direct_unknown: set = field(default_factory=set)
    heur_unknown: list = field(default_factory=list)


# --- runs/<run_id>/events.jsonl ---------------------------------------------
# As of 2026-08-04 the loop emits DIRECT events for three classes that
# previously needed proxies: `tool_reject` (reason=schema|unknown_tool)
# and `textfallback_drop`. Direct events are preferred; the legacy
# proxies still run for older records but are suppressed wherever a
# direct event already covered the same call, so mixed corpora never
# double-count.

def _on_tool_call(scan: _Scan, run: _RunState, rec: dict) -> None:
    scan.stats["tool_calls"] += 1
    scan.tool_calls_by_run[run.run_id] += 1
    name = (rec.get("name") or "").strip()
    if rec.get("duplicate"):
        run.dups += 1
    if name and name not in scan.tools \
            and not name.startswith(MCP_PREFIX):
        run.heur_unknown.append(
            (rec.get("step"), name,
             f"{run.run_id} step {rec.get('step')}: {name!r}"))


def _on_tool_reject(scan: _Scan, run: _RunState, rec: dict) -> None:
    b = scan.buckets
    reason = rec.get("reason") or ""
    name = (rec.get("name") or "").strip() or "(unnamed)"
    if reason == "schema":
        run.direct_schema += 1
        b["schema_reject"].hit(
            run.session,
            f"{run.run_id} step {rec.get('step')}: {name!r}: "
            f"{(rec.get('message') or '')[:60]} (direct)",
            key=name)
    elif reason == "unknown_tool":
        run.direct_unknown.add((rec.get("step"), name))
        b["unknown_tool_name"].hit(
            run.session,
            f"{run.run_id} step {rec.get('step')}: {name!r} (direct)",
            key=name)


def _on_textfallback_drop(scan: _Scan, run: _RunState, rec: dict) -> None:
    scan.direct_drop_runs.add(run.run_id)
    for nm in (rec.get("names") or ["(unnamed)"]):
        scan.buckets["textfallback_drop"].hit(
            run.session,
            f"{run.run_id} step {rec.get('step')}: {str(nm)!r} (direct)",
            key=str(nm))


def _on_textfallback_refused(scan: _Scan, run: _RunState, rec: dict) -> None:
    # The refused block stays in the assistant's prose: without this the
    # legacy `<tool_call>`-in-prose proxy would count it again, as a drop.
    scan.direct_drop_runs.add(run.run_id)
    side = rec.get("where") or "(unknown side)"
    form = rec.get("form") or "(unknown form)"
    scan.buckets["textfallback_refused"].hit(
        run.session,
        f"{run.run_id} step {rec.get('step')}: "
        f"{side} {rec.get('name') or '(unnamed)'!r} {form}, "
        f"{rec.get('outside_chars')} of {rec.get('reply_chars')} chars "
        "outside the call",
        key=f"{side}: {form}")


def _on_textfallback_recovered(scan: _Scan, run: _RunState, rec: dict) -> None:
    side = rec.get("where") or "(unknown side)"
    form = rec.get("form") or "(unknown form)"
    outside = rec.get("outside_chars")
    where = ("(unknown size)" if outside is None
             else "in other text" if outside else "whole reply")
    scan.buckets["textfallback_recovered"].hit(
        run.session,
        f"{run.run_id} step {rec.get('step')}: "
        f"{side} {rec.get('name') or '(unnamed)'!r} {form}, {outside} of "
        f"{rec.get('reply_chars')} chars outside the call",
        key=f"{side}: {form}, {where}")


def _on_run_done(scan: _Scan, run: _RunState, rec: dict) -> None:
    b = scan.buckets
    scan.stats["runs_completed"] += 1
    # Direct per-call `tool_reject` events already counted their
    # share of this run's total; only the remainder (legacy runs
    # or pre-2026-08-04 records) lands via the old per-run proxy.
    rejects = max(
        0, int(rec.get("schema_rejects") or 0) - run.direct_schema)
    for _ in range(rejects):
        b["schema_reject"].hit(run.session, f"{run.run_id}: {rejects} reject(s)")
    if rec.get("aborted"):
        reason = rec.get("abort_reason") or "(unreported)"
        b["aborted_run"].hit(run.session, f"{run.run_id}: {reason}",
                             key=str(reason))


def _on_run_record(scan: _Scan, run: _RunState, rec: dict) -> None:
    """Route one in-window events.jsonl record by kind."""
    kind = rec.get("kind")
    if kind == "tool_call":
        _on_tool_call(scan, run, rec)
    elif kind == "tool_reject":
        _on_tool_reject(scan, run, rec)
    elif kind == "textfallback_drop":
        _on_textfallback_drop(scan, run, rec)
    elif kind == "textfallback_recovered":
        _on_textfallback_recovered(scan, run, rec)
    elif kind == "textfallback_refused":
        _on_textfallback_refused(scan, run, rec)
    elif kind == "single_mode_done":
        _on_run_done(scan, run, rec)


def _finish_run(scan: _Scan, run: _RunState) -> None:
    """After the run's last record: the name-proxy remainder, then the
    per-run totals (only for runs with at least one in-window record)."""
    b, stats = scan.buckets, scan.stats
    for step_, name_, example in run.heur_unknown:
        if (step_, name_) not in run.direct_unknown:
            b["unknown_tool_name"].hit(run.session, example, key=name_)
    if run.in_window:
        stats["runs_in_window"] += 1
        if run.dups >= 3:
            b["duplicate_storm"].hit(run.session,
                                     f"{run.run_id}: {run.dups} duplicates",
                                     key=str(run.dups))
        stats["duplicate_calls"] += run.dups


def _scan_run(scan: _Scan, run_dir: Path, include_apparatus: bool) -> None:
    events = run_dir / "events.jsonl"
    if not events.is_file():
        return
    run_id = run_dir.name
    if not include_apparatus and run_id.startswith(APPARATUS_PREFIXES):
        scan.stats["runs_skipped_apparatus"] += 1
        return
    run = _RunState(run_id, _session_of(run_id))
    for rec in _iter_jsonl(events):
        ts = float(rec.get("ts") or 0.0)
        if ts < scan.cutoff:
            continue
        run.in_window = True
        _on_run_record(scan, run, rec)
    _finish_run(scan, run)


# --- sessions/<id>/{transcript.jsonl,debug.log} -----------------------------

def _on_assistant(scan: _Scan, session: str, turn: int, rec: dict) -> None:
    b = scan.buckets
    scan.stats["assistant_turns"] += 1
    text = rec.get("text") or ""
    run_id = rec.get("run_id") or f"{session}-{max(turn, 0)}"
    if not rec.get("interrupted") and not text.strip():
        b["empty_response"].hit(
            session,
            f"{run_id}: steps={rec.get('steps')} "
            f"tools={rec.get('tool_calls')}")
    if _TOOL_CALL_TAG_RE.search(text) \
            and not scan.tool_calls_by_run.get(run_id) \
            and run_id not in scan.direct_drop_runs:
        b["textfallback_drop"].hit(
            session, f"{run_id}: <tool_call> in prose, 0 tool events")


def _on_error(scan: _Scan, session: str, rec: dict) -> None:
    scan.stats["error_records"] += 1
    text = (rec.get("text") or "").strip()
    scan.buckets["turn_error"].hit(session, f"{session}: {text[:120]}",
                                   key=text.split(":")[0][:40] or "(bare)")


def _scan_transcript(scan: _Scan, sess_dir: Path) -> None:
    session = sess_dir.name
    # Every `user` record advances the turn — in the window or not — so a
    # run_id-less assistant record maps to the same `<session>-<turn>` run.
    turn = -1
    for rec in _iter_jsonl(sess_dir / "transcript.jsonl"):
        ts = float(rec.get("ts") or 0.0)
        kind = rec.get("kind")
        if kind == "user":
            turn += 1
        if ts < scan.cutoff:
            continue
        if kind == "assistant":
            _on_assistant(scan, session, turn, rec)
        elif kind == "error":
            _on_error(scan, session, rec)


def _scan_debug_log(scan: _Scan, sess_dir: Path) -> None:
    """Retry decisions. The log is plain text with no per-line ts, so it is
    NOT windowed — the whole file counts."""
    log = sess_dir / "debug.log"
    if not log.is_file():
        return
    try:
        body = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        body = ""
    scan.stats["debug_log_lines"] += body.count("\n")
    for m in _RETRY_RE.finditer(body):
        scan.buckets["backend_retry"].hit(
            sess_dir.name, f"{sess_dir.name}: {m.group(1)}", key=m.group(1))


def _mark_unmeasurable(b: dict, stats: collections.Counter) -> None:
    """Buckets today's records genuinely cannot answer."""
    if stats["debug_log_lines"] == 0 or b["backend_retry"].count == 0:
        b["backend_retry"].measurable = False
        b["backend_retry"].why_unmeasurable = (
            "no retry decision lines found in any debug.log in the window. "
            "Sessions BEFORE 2026-08-04 never logged stream-path retries "
            "(the stream branch skipped the non-stream path's "
            "logger.warning); sessions after do, so a zero here on a "
            "post-2026-08-04 corpus is a genuinely quiet window, while a "
            "zero on an older corpus is a records gap.")


def collect(luxe_root: Path, cutoff: float, *,
            include_apparatus: bool = False) -> tuple[dict, dict]:
    """Scan runs + sessions once. Returns (buckets, stats).

    Runs first: the session scan's text-fallback proxy needs to know which
    runs recorded tool events or a direct drop.
    """
    tools, tools_from = known_tools()
    scan = _Scan(_new_buckets(), collections.Counter(), tools, cutoff)
    scan.stats["_tools_known"] = len(tools)
    meta = {"tools_from": tools_from,
            "apparatus": "included" if include_apparatus
                         else ", ".join(APPARATUS_PREFIXES)}
    for run_dir in _walk_dirs(luxe_root / "runs"):
        _scan_run(scan, run_dir, include_apparatus)
    for sess_dir in _walk_dirs(luxe_root / "sessions"):
        _scan_transcript(scan, sess_dir)
        _scan_debug_log(scan, sess_dir)
    _mark_unmeasurable(scan.buckets, scan.stats)
    scan.stats["_meta"] = meta  # type: ignore[assignment]
    return scan.buckets, scan.stats


_UNMEASURABLE_NOTES = {
    "unknown_tool_name": (
        "Records from 2026-08-04 on carry a direct `tool_reject` event "
        "(reason=unknown_tool) with the result string — marked `(direct)` in "
        "the examples. Older records are approximated by the DISPATCHED NAME "
        "(a name outside KNOWN_TOOLS); calls covered by a direct event are "
        "excluded from the proxy so nothing double-counts."),
    "schema_reject": (
        "Records from 2026-08-04 on carry a direct per-call `tool_reject` "
        "event (reason=schema) with tool name + message — marked `(direct)`. "
        "Older records only have `single_mode_done.schema_rejects`, a per-run "
        "TOTAL with no per-tool breakdown; the proxy counts only the "
        "remainder not covered by direct events."),
    "textfallback_drop": (
        "Records from 2026-08-04 on carry a direct `textfallback_drop` event "
        "with the dropped name(s) — marked `(direct)`. Older records fall "
        "back to the proxy (a literal `<tool_call>` surviving into the "
        "assistant's prose with no tool event that run), suppressed for runs "
        "that already produced a direct event."),
    "textfallback_recovered": (
        "Direct event only, recorded from 2026-12-31 on; older records have no "
        "proxy. `backend` is the recovery inside `Backend.chat`, which runs "
        "first; `loop` is the loop's fallback, which sees only what that one "
        "declined. A call the SERVER's parser makes out of quoted text "
        "arrives as a native call and is not counted here."),
    "textfallback_refused": (
        "Direct event only, and only from runs with LUXE_TEXT_FALLBACK=strict. "
        "One per refused reply. Such a run is excluded from the "
        "`<tool_call>`-in-prose proxy of `textfallback_drop`, so the same "
        "block is not counted twice."),
}


def _display(key: str, limit: int = 70) -> str:
    """Markdown-safe, bounded rendering of a mined key.

    Load-bearing: one mined tool name was `list_dir` followed by HUNDREDS of
    newlines (a degenerate repetition loop), which rendered as a page of blank
    lines and silently broke the table. Keys are model output — never trust
    them to be one line.
    """
    shown = repr(key)[1:-1]
    return shown if len(shown) <= limit else shown[:limit] + "…"


def render(buckets: dict, stats: collections.Counter, *, days: int,
           luxe_root: Path) -> str:
    now = time.strftime("%Y-%m-%d %H:%M")
    meta = stats.get("_meta") or {"tools_from": "?", "apparatus": "?"}
    order = ["schema_reject", "unknown_tool_name", "textfallback_drop",
             "textfallback_recovered", "textfallback_refused",
             "duplicate_storm", "empty_response",
             "aborted_run", "turn_error", "backend_retry"]
    lines = [
        "# Tool-call taxonomy — evidence before code",
        "",
        f"Generated {now} by `scripts/toolcall_taxonomy.py --days {days}` "
        f"over `{luxe_root}`.",
        "",
        "**Evidence bar:** a class justifies code only at "
        f"**≥{BAR_OCCURRENCES} occurrences across ≥{BAR_SESSIONS} distinct "
        "sessions** inside the window. Below the bar is a successful "
        "outcome — it means the fix would be speculative.",
        "",
        "## Corpus",
        "",
        "| | |",
        "|---|---|",
        f"| window | last {days} days |",
        f"| runs with events in window | {stats['runs_in_window']} |",
        f"| completed runs (`single_mode_done`) | {stats['runs_completed']} |",
        f"| tool calls | {stats['tool_calls']} |",
        f"| of those, exact-argument duplicates | {stats['duplicate_calls']} |",
        f"| assistant turns | {stats['assistant_turns']} |",
        f"| `error` transcript records | {stats['error_records']} |",
        f"| debug.log lines | {stats['debug_log_lines']} |",
        f"| apparatus runs skipped | {stats['runs_skipped_apparatus']} "
        f"(`{meta['apparatus']}`) |",
        f"| known tool names | {stats['_tools_known']} — {meta['tools_from']} |",
        "",
        "## Ranked: worth fixing?",
        "",
        "| class | occurrences | sessions | verdict |",
        "|---|---:|---:|---|",
    ]
    for key in order:
        bk = buckets[key]
        lines.append(f"| `{bk.name}` | {bk.count} | {len(bk.sessions)} | "
                     f"{bk.verdict} |")

    lines += ["", "## Detail", ""]
    for key in order:
        bk = buckets[key]
        lines += [f"### `{bk.name}` — {bk.verdict}", "", bk.what, ""]
        note = _UNMEASURABLE_NOTES.get(key)
        if note:
            lines += [f"> **Measurement:** {note}", ""]
        if not bk.measurable:
            lines += [f"> **UNMEASURABLE:** {bk.why_unmeasurable}", ""]
            continue
        lines.append(f"- occurrences: **{bk.count}** across "
                     f"**{len(bk.sessions)}** session(s)")
        if bk.by_key:
            top = ", ".join(f"`{_display(k)}` ×{v}"
                            for k, v in bk.by_key.most_common(6))
            lines.append(f"- top values: {top}")
        if bk.examples:
            lines.append("- examples:")
            lines += [f"  - `{_display(e, 160)}`" for e in bk.examples]
        lines.append("")

    cleared = [buckets[k].name for k in order if buckets[k].clears_bar]
    lines += [
        "## Conclusion",
        "",
        (f"Classes clearing the bar: **{', '.join(cleared)}**."
         if cleared else
         "**No class clears the evidence bar.** Per the cycle contract that "
         "is a successful outcome, not a gap: shipping a hardening fix for a "
         "failure mode this corpus does not exhibit would be speculative "
         "code on the benchmark path. The measurement gaps below are the "
         "actionable finding instead."),
        "",
        "### Record coverage (measurement gaps closed 2026-08-04)",
        "",
        "- `tool_reject` events (`{name, reason, message}`) now land in "
        "events.jsonl for schema rejects and unknown-tool dispatches; "
        "examples marked `(direct)` came from them. Records BEFORE "
        "2026-08-04 are still approximated by the legacy proxies.",
        "- `_parse_text_tool_calls` drops now emit a `textfallback_drop` "
        "event (and a debug.log warning) with the dropped names.",
        "- Backend retry decisions on the stream path (chat) now log the "
        "same `decision=` line as the non-stream path, so they reach "
        "debug.log wherever a session log handler is installed.",
        "",
    ]
    return "\n".join(lines) + "\n"


def render_context(buckets: dict, stats: collections.Counter, *,
                   days: int) -> str:
    """A wider window, appended as CONTEXT ONLY.

    A quiet six weeks is not evidence that a class does not exist, and a busy
    year is not evidence that it still does. Both facts belong in the report;
    only the contract window may clear the bar.
    """
    order = ["schema_reject", "unknown_tool_name", "textfallback_drop",
             "textfallback_recovered", "textfallback_refused",
             "duplicate_storm", "empty_response",
             "aborted_run", "turn_error"]
    lines = [
        f"## Context: the last {days} days (NOT counted against the bar)",
        "",
        "The contract window above is the only one that may justify code. "
        "This wider scan exists so a quiet window is not misread as evidence "
        "of absence — and so a class that has been *fixed* can be told apart "
        "from one that never fired.",
        "",
        f"Corpus: {stats['runs_in_window']} runs, {stats['tool_calls']} tool "
        f"calls, {stats['assistant_turns']} assistant turns "
        f"({stats['runs_skipped_apparatus']} apparatus runs skipped).",
        "",
        "| class | occurrences | sessions | top values |",
        "|---|---:|---:|---|",
    ]
    for key in order:
        bk = buckets[key]
        top = ", ".join(f"`{_display(k, 40)}` ×{v}"
                        for k, v in bk.by_key.most_common(4)) or "—"
        lines.append(f"| `{bk.name}` | {bk.count} | {len(bk.sessions)} | {top} |")
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=45)
    ap.add_argument("--luxe-root", default=str(Path.home() / ".luxe"))
    ap.add_argument("--out", default="")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--context-days", type=int, default=0,
                    help="Also scan this much wider a window and append it as "
                         "CONTEXT ONLY (never counted against the bar) — the "
                         "45-day window can be quiet without the classes "
                         "being absent.")
    ap.add_argument("--include-apparatus", action="store_true",
                    help="Count bench-apparatus runs (ccab-/smoke-/test-/"
                         "capdrill-) too. Off by default: they dispatch "
                         "synthetic tool names by construction.")
    args = ap.parse_args(argv)

    root = Path(args.luxe_root).expanduser()
    if not root.is_dir():
        print(f"no luxe state at {root}", file=sys.stderr)
        return 1
    cutoff = time.time() - args.days * 86400
    buckets, stats = collect(root, cutoff,
                             include_apparatus=args.include_apparatus)
    report = render(buckets, stats, days=args.days, luxe_root=root)
    if args.context_days and args.context_days > args.days:
        wide, wstats = collect(root, time.time() - args.context_days * 86400,
                               include_apparatus=args.include_apparatus)
        report += render_context(wide, wstats, days=args.context_days)

    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report, encoding="utf-8")
        if not args.quiet:
            print(f"wrote {out}")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
