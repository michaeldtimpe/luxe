"""The two postures of a chat served to a browser, as data: `luxe chat --guest`
(somebody other than the operator) and `--web-owner` (the operator, on one of
their own devices).

Both guest lists are ALLOWLISTS: a command or tool that is not in them is refused, so
one added later stays refused until someone decides. The REFUSED_* sets change
nothing at run time. They record that the decision was made, and
tests/test_guest_posture.py fails for a name in neither list.

`--web-owner` is the ordinary session minus what writes or runs on the host, so
it has a DENYLIST; tests/test_web_owner_posture.py fails for a command that is
in neither WEB_OWNER_REFUSED nor WEB_OWNER_COMMANDS.

Enforced in commands.dispatch (commands), turn.prepare_turn (tools),
session.ChatSession (the switches) and launch (the flags). Chat-only: the
maintain and benchmark path never imports this module.
"""

from __future__ import annotations

import re
from dataclasses import replace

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
    "/idle": _HOST,
    "/voice": "speech in a browser session is not built yet",
    "/budget": _LIMITS,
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

#: All a guest reads about a failure. The detail (paths, endpoints, exception
#: text) goes to the session's debug.log and the operator's transcript.
GUEST_SERVER_FAILURE = ("the model server needs the operator's attention; your "
                        "message was not answered, so send it again later")
GUEST_CRASH = "something went wrong on the host; try again"
GUEST_ABORT = "this answer was stopped before it was finished; try asking another way"

_REF = re.compile(r"[A-Za-z0-9_-]{1,64}")


# -- `--web-owner` ------------------------------------------------------------

_RUNS = "turns on, or needs, tools that write or run"
_SHARED = "acts on the model server every session shares"
_HOST_FILE = "writes a file on the host"

#: A command, or a command and its first argument -> why a browser session of
#: the operator cannot run it.
WEB_OWNER_REFUSED: dict[str, str] = {
    "/write": _RUNS, "/bash": _RUNS, "/goal": _RUNS,
    "/mcp all": "runs gated tools of other systems without asking",
    "/undo": "puts files on the host back", "/redo": "puts files on the host back",
    "/compare": "unloads the models other sessions are using",
    "/repair": "restarts the model server under every session",
    "/unload": _SHARED + ": it unloads every model, whoever is using it",
    "/drafter on": _SHARED + ": it changes a setting of every client",
    "/drafter off": _SHARED + ": it changes a setting of every client",
    "/pull": "downloads or removes models on the host",
    "/init": _HOST_FILE, "/note": _HOST_FILE,
    "/export": _HOST_FILE + ", with or without a path",
    "/memory edit": "starts an editor on the host",
    "/copy": "fills the clipboard of the host, not of the browser",
}

#: Every other command, decided: as in any session. Changes nothing at run time.
WEB_OWNER_COMMANDS: frozenset[str] = frozenset({
    "/idle",    # show-only in a browser session (cmd_idle.py)
    "/voice", "/budget",
    "/help", "/model", "/backend", "/drafter", "/status", "/usage", "/tools",
    "/theme", "/retry", "/project", "/index", "/doctor", "/outage", "/diff",
    "/full", "/use", "/ctx", "/steps", "/maxtokens", "/max-tokens", "/loopguard",
    "/frontier", "/web", "/mcp", "/ephemeral", "/verbose", "/reasoning",
    "/debug", "/terse", "/compact", "/plan", "/research", "/attach", "/sys",
    "/memory", "/gitaudit", "/git-audit", "/gaudit", "/gitchange",
    "/git-change", "/gchange", "/gitsummary", "/gsum", "/gitreview", "/grev",
    "/gitrefactor", "/gref", "/gitplan", "/gplan", "/resume", "/clear", "/net",
    "/planeproxy", "/pp", "/claude", "/cc", "/claude-code", "/quit", "/exit",
    "/q",
})

#: `/help` rows (arguments, text) that would name something refused above.
WEB_OWNER_HELP: dict[str, tuple[str, str]] = {
    "/drafter": ("", "show the model's drafter (faster writing, more RAM; oMLX)"),
    "/retry": ("", "re-run your last message"),
    "/web": ("", "toggle the web tools (search, page reading, browser page)"),
    "/mcp": ("[off|ask|forget [tool]]", "show or set the MCP mode; tools that "
             "change something are not in a browser session"),
    "/plan": ("<objective>", "draft a plan, then save or discard it"),
    "/memory": ("list|add|promote|forget", "manage project memory"),
}

WEB_OWNER_TOOLS_OFF = frozenset({"write_file", "edit_file", "bash", "web_download"})

#: `mcp_mode` is the operator's, except that it is never "all".
WEB_OWNER_SWITCHES: dict[str, object] = {
    "write_enabled": False, "unrestricted_bash": False,
}


def web_owner_refusal(name: str, args: list[str]) -> str | None:
    """The line that refuses `name args` in a `--web-owner` session, or None."""
    for what in (name, f"{name} {args[0].lower()}" if args else name):
        if what in WEB_OWNER_REFUSED:
            return (f"{what} is not available in a browser session until "
                    "step-up exists.")
    return None


def drop_gated_mcp(surface):
    """An MCP surface without its gated tools: not even a stub that names the
    switch, so a call to one is an unknown tool. None stays None."""
    if surface is None:
        return None
    gated = {d.name for d in surface.gated_defs}
    return replace(surface, gated_defs=[], fns={
        name: fn for name, fn in surface.fns.items() if name not in gated})


def filter_web_owner_tools(defs: list, fns: dict) -> tuple[list, dict]:
    return ([d for d in defs if d.name not in WEB_OWNER_TOOLS_OFF],
            {n: fn for n, fn in fns.items() if n not in WEB_OWNER_TOOLS_OFF})


# -- both ---------------------------------------------------------------------

def forced_value(name: str, value: object, *, guest: bool, web_owner: bool) -> object:
    """What the session attribute `name` becomes when `value` is assigned. A
    posture, once on, stays on; with both, the guest's rules hold."""
    if guest:
        return True if name == "guest" else FORCED_SWITCHES.get(name, value)
    if web_owner:
        if name == "mcp_mode" and value == "all":
            return "ask"
        return True if name == "web_owner" else WEB_OWNER_SWITCHES.get(name, value)
    return value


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
