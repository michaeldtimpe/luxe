#!/usr/bin/env python3
"""What does one request cost before the user has said anything?

Offline: no server, no network. Each surface is built by the real code path
(`chat.turn.prepare_turn` → `run_single` → `Backend.chat` for chat, the golden
request test's own capture for bench) with a stubbed HTTP transport, and the
numbers are read off the request body that would have gone on the wire.

    PYTHONPATH=src python scripts/request_cost.py [--json | --write-golden]

The only thing it writes is tests/golden/chat_request_cost.json, and only with
`--write-golden`. The session files a turn creates go to a temporary HOME that
is removed again.

The pinned configuration is CONFIGURATION below. Whatever differs by machine is
either forced to a stated value or left out; both are listed in HOST_DEPENDENT.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
GOLDEN = REPO / "tests" / "golden" / "chat_request_cost.json"

#: The user's first message. Its length is part of `first_user_message_chars`.
MESSAGE = "hello"

#: surface -> startup flags (chat/controller.StartupFlags fields).
CHAT_SURFACES: dict[str, dict] = {
    "chat": {},
    "code": {"dev_mode": True},  # write + bash (unrestricted, as /bash gives)
    "chat+web": {"start_web": True},
}

CONFIGURATION = {
    "config": "configs/chat.yaml",
    "message": MESSAGE,
    "site_file": "none",
    "project": "none",
    "model_vision": False,
    "web": "off, except in chat+web",
    "mcp": "none attached (the unattached servers in configs/mcp.yaml are "
           "still named by the session guide)",
    "surfaces": {
        "chat": "read-only",
        "code": "write on, bash on (unrestricted); no project, so not literally "
                "`luxe code`, which requires one",
        "chat+web": "read-only, /web on",
    },
}

HOST_DEPENDENT = [
    {"what": "read_pdf, ocr_image, ocr_pdf_page, image_info",
     "pinned_as": "present",
     "reason": "offered only with pypdf or pdftotext, tesseract, pdftoppm, "
               "Pillow; a machine without them sends fewer tools"},
    {"what": "view_image, view_pdf_page", "pinned_as": "absent",
     "reason": "only for a local server that reports the model takes images "
               "(view_pdf_page also needs pdftoppm)"},
    {"what": "web_search, web_answer", "pinned_as": "present",
     "reason": "each only when its own search API key resolves"},
    {"what": "web_page", "pinned_as": "present",
     "reason": "only when a headless browser can launch"},
    {"what": "web_capture (and the web_fetch hint that names it)",
     "pinned_as": "absent",
     "reason": "needs a site file naming an installed capture program"},
    {"what": "PLANEPROXY_HINT", "pinned_as": "absent",
     "reason": "only on a machine that has the tunnel tool installed "
               "(the planeproxy_diag tool itself is always sent)"},
    {"what": "site guidance, host model profile", "pinned_as": "absent",
     "reason": "come from the private site file; a profile can change the "
               "model, and so the persona's length"},
]

NOT_IN_CONFIGURATION = [
    "bm25_search and find_symbol (offered only with a project index)",
    "GIT_WORKFLOW_HINT (write mode in a git repo), project memory, .sdd "
    "contracts, history, ledger, attachments",
    "MCP and --ref tools",
]

#: Registry constants that chat can inject into a turn's <session_mode> block.
HINT_NAMES = (
    "NO_TOOLS_MODEL_HINT", "NO_PROJECT_CHAT_HINT", "READ_ONLY_CHAT_HINT",
    "GIT_WORKFLOW_HINT", "MCP_ALL_HINT", "PLANEPROXY_HINT",
)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _summarise(body: dict, hints: dict[str, int]) -> dict:
    """The numbers, read off one captured request body."""
    messages = body["messages"]
    system = sum(len(m["content"]) for m in messages if m["role"] == "system")
    user = sum(len(m["content"]) for m in messages if m["role"] == "user")
    tools = [{"name": t["function"]["name"], "chars": len(_compact(t))}
             for t in body.get("tools", [])]
    schema = sum(t["chars"] for t in tools)
    total = system + user + schema
    return {
        "system_prompt_chars": system,
        "first_user_message_chars": user,  # includes the hints below
        "hints": hints,
        "tools": tools,
        "tool_count": len(tools),
        "tool_schema_chars": schema,
        "total_chars": total,
        "estimated_tokens": total // 4,
    }


@contextlib.contextmanager
def _isolated():
    """A throwaway HOME, no LUXE_* switches, and an empty directory as repo."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        root = Path(tmp) / "empty"
        home.mkdir()
        root.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("LUXE_")}
        env["HOME"] = str(home)
        with mock.patch.dict(os.environ, env, clear=True):
            yield root


def measure_chat(surface: str) -> dict:
    """One chat turn through `prepare_turn`, up to the first HTTP request."""
    with _isolated() as root:
        import httpx

        from luxe import search, symbols
        from luxe.agents import prompts
        from luxe.agents.tasktype import infer_task_type
        from luxe.chat import mcptools, modelcaps, refs
        from luxe.chat.controller import StartupFlags, apply_startup_flags
        from luxe.chat.launch import _unattached_mcp
        from luxe.chat.session import ChatSession
        from luxe.chat.slots import SlotManager
        from luxe.chat.turn import prepare_turn
        from luxe.config import load_config
        from luxe.media import tools as media
        from luxe.tools import fs
        from luxe.web import answers, browser
        from luxe.web import search as web_search

        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method != "POST":
                return httpx.Response(200, json={"data": []})
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={
                "choices": [{"message": {"role": "assistant", "content": "done"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

        # load_config, not load_chat_config: the latter merges the site file.
        cfg = load_config(REPO / "configs" / "chat.yaml")
        slots = SlotManager(cfg)
        backend = slots.backend
        backend._client = httpx.Client(base_url=backend.base_url,
                                       transport=httpx.MockTransport(handler))
        # Residency, catalog checks and model swaps are not part of a request.
        slots.backend_for = lambda slot: backend

        session = ChatSession(repo_path="", project_hash="",
                              languages=frozenset(), project_kind="none")
        session.planeproxy_present = False
        apply_startup_flags(session, StartupFlags(
            mcp_unattached=_unattached_mcp((), None), **CHAT_SURFACES[surface]))

        browser_ok = mock.Mock(return_value=mock.Mock(ok=True))
        modelcaps.reset_cache()
        # The machine probes and process globals, and nothing of the builder.
        with mock.patch.object(media, "_which", lambda name: name), \
                mock.patch.object(media, "_importable", lambda name: True), \
                mock.patch.object(web_search, "configured", lambda: True), \
                mock.patch.object(answers, "configured", lambda: True), \
                mock.patch.object(browser, "availability", browser_ok), \
                mock.patch.object(search, "get_index", lambda: None), \
                mock.patch.object(symbols, "get_index", lambda: None), \
                mock.patch.object(mcptools, "active", lambda: None), \
                mock.patch.object(refs, "tools", lambda: ([], {})), \
                mock.patch.object(fs, "_REPO_ROOT", root), \
                mock.patch.object(fs, "_READ_BUDGET", None), \
                mock.patch.object(fs, "_LARGE_FILE_NOTES", False):
            prep = prepare_turn(MESSAGE, session, slots, cfg, frozenset(),
                                infer_task_type)
            prep.call(lambda *_: None)
        modelcaps.reset_cache()

        body = next(b for b in bodies if "tools" in b)
        sent = "".join(m["content"] for m in body["messages"]
                       if m["role"] == "user")
        hints = {name: len(getattr(prompts, name)) for name in HINT_NAMES
                 if getattr(prompts, name) in sent}
        guide = session.session_guide()
        if guide and guide in sent:
            hints["session_guide"] = len(guide)
        return _summarise(body, hints)


def measure_bench() -> dict:
    """The maintain/bench request, captured exactly as the golden test does."""
    for entry in (str(REPO), str(REPO / "src")):
        if entry not in sys.path:
            sys.path.append(entry)
    import pytest

    with _isolated() as root, pytest.MonkeyPatch.context() as mp:
        from tests.test_golden_request import _capture_request_body

        return _summarise(_capture_request_body(root, mp), {})


def golden_payload() -> dict:
    return {
        "configuration": CONFIGURATION,
        "host_dependent": HOST_DEPENDENT,
        "not_in_configuration": NOT_IN_CONFIGURATION,
        "surfaces": {name: measure_chat(name) for name in CHAT_SURFACES},
    }


def _table(name: str, r: dict) -> str:
    rows = [f"== {name}", f"{'system prompt':<40}{r['system_prompt_chars']:>8}",
            f"{'first user message':<40}{r['first_user_message_chars']:>8}"]
    rows += [f"{'  of which ' + k:<40}{v:>8}" for k, v in r["hints"].items()]
    rows.append(f"{'tool schemas (' + str(r['tool_count']) + ' tools)':<40}"
                f"{r['tool_schema_chars']:>8}")
    rows += [f"{'  ' + t['name']:<40}{t['chars']:>8}" for t in r["tools"]]
    rows.append(f"{'TOTAL chars':<40}{r['total_chars']:>8}")
    rows.append(f"{'estimated tokens (chars/4)':<40}{r['estimated_tokens']:>8}")
    return "\n".join(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="print JSON")
    mode.add_argument("--write-golden", action="store_true",
                      help=f"rewrite {GOLDEN.relative_to(REPO)}")
    args = ap.parse_args()
    sys.dont_write_bytecode = True

    if args.write_golden:
        GOLDEN.write_text(json.dumps(golden_payload(), indent=2) + "\n")
        print(f"wrote {GOLDEN.relative_to(REPO)}")
        return
    surfaces = {"bench": measure_bench(), **golden_payload()["surfaces"]}
    if args.json:
        print(json.dumps({"configuration": CONFIGURATION,
                          "host_dependent": HOST_DEPENDENT,
                          "not_in_configuration": NOT_IN_CONFIGURATION,
                          "surfaces": surfaces}, indent=2))
        return
    print("\n\n".join(_table(n, r) for n, r in surfaces.items()))
    print("\nhost-dependent:")
    for item in HOST_DEPENDENT:
        print(f"  {item['what']} (pinned {item['pinned_as']}): {item['reason']}")


if __name__ == "__main__":
    main()
