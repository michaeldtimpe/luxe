"""The guest posture as data (`luxe chat --guest`): what a chat served to
somebody other than the operator may use.

Both lists are ALLOWLISTS: a command or tool that is not in them is refused, so
one added later stays refused until someone decides. The REFUSED_* sets change
nothing at run time. They record that the decision was made, and
tests/test_guest_posture.py fails for a name in neither list.

Enforced in commands.dispatch (commands), turn.prepare_turn (tools),
session.ChatSession (the switches) and launch (the flags). Chat-only: the
maintain and benchmark path never imports this module.
"""

from __future__ import annotations

import re

#: Every spelling a guest may type -> why it is safe to offer.
GUEST_COMMANDS: dict[str, str] = {
    "/help": "text only, filtered to this table",
    "/tools": "names the tools of this session; luxe's own guest version",
    "/retry": "sends the guest's own last message again",
    "/clear": "drops the guest's own conversation from the prompt",
    "/quit": "ends this session",
    "/exit": "alias of /quit",
    "/q": "alias of /quit",
    "/full": "shows the last answer uncut",
    "/verbose": "display only",
    "/reasoning": "how hard the model thinks, for this session's requests",
    "/terse": "answer style of this session",
    "/compact": "display only",
    "/sys": "the guest's own standing instructions for this session",
    "/theme": "colours of this session; the guest version saves nothing",
}

_MODEL = "changes which models or endpoint the host runs"
_FILES = "reads or writes files on the host"
_SWITCH = "turns on tools a guest never has"
_HOST = "reports on the host or the operator's other programs"
_RECORDS = "reads recorded sessions, or writes them out"
_LIMITS = "raises what one guest can use of the host"
_GIT = "runs git or an agent over a repository"

REFUSED_COMMANDS: dict[str, str] = {
    "/undo": _FILES, "/redo": _FILES,
    "/model": _MODEL, "/backend": _MODEL, "/pull": _MODEL, "/unload": _MODEL,
    "/drafter": _MODEL, "/use": _MODEL, "/compare": _MODEL, "/repair": _MODEL,
    "/project": _FILES, "/index": _FILES, "/init": _FILES, "/note": _FILES,
    "/memory": _FILES, "/attach": _FILES, "/diff": _FILES, "/plan": _FILES,
    "/goal": _SWITCH, "/write": _SWITCH, "/bash": _SWITCH, "/web": _SWITCH,
    "/mcp": _SWITCH, "/research": _SWITCH,
    "/status": _HOST, "/usage": _HOST, "/doctor": _HOST, "/outage": _HOST,
    "/net": _HOST, "/planeproxy": _HOST, "/pp": _HOST, "/claude": _HOST,
    "/cc": _HOST, "/claude-code": _HOST, "/debug": _HOST,
    "/resume": _RECORDS, "/export": _RECORDS,
    "/copy": "writes to the host's clipboard",
    "/ephemeral": "a guest session is always recorded",
    "/ctx": _LIMITS, "/steps": _LIMITS, "/maxtokens": _LIMITS,
    "/max-tokens": _LIMITS, "/loopguard": _LIMITS, "/frontier": _LIMITS,
    "/gitaudit": _GIT, "/git-audit": _GIT, "/gaudit": _GIT,
    "/gitchange": _GIT, "/git-change": _GIT, "/gchange": _GIT,
    "/gitsummary": _GIT, "/gsum": _GIT, "/gitreview": _GIT, "/grev": _GIT,
    "/gitrefactor": _GIT, "/gref": _GIT, "/gitplan": _GIT, "/gplan": _GIT,
}

#: Help text where the ordinary one names something a guest cannot use.
GUEST_HELP: dict[str, str] = {
    "/tools": "list the tools the model has in this session",
    "/retry": "re-run your last message",
}

#: The only tools a guest's model is offered, or can call by name.
GUEST_TOOLS: dict[str, str] = {
    "update_ledger": "the model's own notes, one file in this session's folder",
    "ref_list": "folders the operator attached read-only; none without --ref",
    "ref_read": "as ref_list",
    "ref_grep": "as ref_list",
}

#: Tools of an ordinary session that a guest never has. `mcp__*` names come
#: from configuration, so they are refused by prefix.
REFUSED_TOOL_PREFIXES: tuple[str, ...] = ("mcp__",)
REFUSED_TOOLS: frozenset[str] = frozenset({
    # files, search, git, analysis and shell (luxe.tools)
    "read_file", "list_dir", "glob", "grep", "write_file", "edit_file",
    "bm25_search", "find_symbol", "git_diff", "git_log", "git_show", "bash",
    "lint", "lint_js", "lint_rust", "typecheck", "typecheck_ts", "vet_go",
    "security_scan", "deps_audit", "cve_lookup",
    # documents and images on the host (luxe.media)
    "read_pdf", "view_image", "view_pdf_page", "ocr_image", "ocr_pdf_page",
    "image_info",
    # the network (luxe.web)
    "web_fetch", "web_search", "web_answer", "web_page", "web_capture",
    "web_download",
    # reports about the host and the operator's other programs
    "net_probe", "planeproxy_diag", "claude_code_diag",
})

#: The switches of a session, and the one value each has for a guest.
FORCED_SWITCHES: dict[str, object] = {
    "write_enabled": False, "unrestricted_bash": False, "web_enabled": False,
    "mcp_mode": "off",
}

#: Environment switches that widen what a tool can reach. Removed from a guest
#: process at startup, so that not even a tool that should not exist sees them.
IGNORED_ENV: tuple[str, ...] = ("LUXE_WEB_ALLOW_PRIVATE",)

RECORDED_NOTICE = ("This chat is recorded on the host: the operator can read "
                   "your messages and the answers.")

_REF = re.compile(r"[A-Za-z0-9_-]{1,64}")


def command_allowed(name: str) -> bool:
    return name in GUEST_COMMANDS


def refusal(name: str) -> str:
    return f"{name} is not available in a guest session."


def valid_ref(text: str) -> bool:
    return _REF.fullmatch(text) is not None


def filter_tools(defs: list, fns: dict) -> tuple[list, dict]:
    """(defs, fns) with everything outside GUEST_TOOLS removed. A name left
    without a function is an unknown tool to the agent loop."""
    return ([d for d in defs if d.name in GUEST_TOOLS],
            {n: fn for n, fn in fns.items() if n in GUEST_TOOLS})
