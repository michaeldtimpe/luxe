"""MCP-in-chat regression tests (chat.sdd § MCP tools in chat).

Covers: streamable_http config parsing (headers/api_key_env/gate_tools/
only_tools), the fnmatch gate/allow predicates, manager-level write-gate
resolution for namespaced defs, the chat/mcptools registry, and the rule that
a bad transport marks the server DOWN instead of raising (an unreachable
relay must not stop a chat session from starting).
"""

from __future__ import annotations

import asyncio
import textwrap
from contextlib import AsyncExitStack

import pytest

from luxe.chat import mcptools
from luxe.mcp.client import (
    MCPClientConfig,
    MCPClientManager,
    MCPServerConfig,
    _ServerRuntime,
    load_mcp_config,
)
from luxe.tools.base import ToolDef


def _write_cfg(tmp_path, body: str):
    p = tmp_path / "mcp.yaml"
    p.write_text(textwrap.dedent(body))
    return p


def test_load_streamable_http_fields(tmp_path):
    p = _write_cfg(tmp_path, """
        client:
          servers:
            - name: alpha
              transport: streamable_http
              url: "https://alpha.example/mcp"
              api_key_env: RELAY_TOKEN_ALPHA
              headers:
                X-Custom: "v"
              gate_tools: ["run", "restart_*", "firewall_set_rules"]
              only_tools: ["system_info", "disk_*"]
              timeout_s: 60
              max_calls_per_session: 40
    """)
    cfg = load_mcp_config(p)
    assert len(cfg.servers) == 1
    s = cfg.servers[0]
    assert s.transport == "streamable_http"
    assert s.url == "https://alpha.example/mcp"
    assert s.api_key_env == "RELAY_TOKEN_ALPHA"
    assert s.headers == {"X-Custom": "v"}
    assert s.gate_tools == ["run", "restart_*", "firewall_set_rules"]
    assert s.only_tools == ["system_info", "disk_*"]
    assert s.timeout_s == 60.0
    assert s.max_calls_per_session == 40


def test_load_defaults_keep_old_shape(tmp_path):
    p = _write_cfg(tmp_path, """
        client:
          servers:
            - name: git
              transport: stdio
              command: uvx
              args: ["mcp-server-git"]
    """)
    s = load_mcp_config(p).servers[0]
    assert s.headers == {} and s.api_key_env == ""
    assert s.gate_tools == [] and s.only_tools == []


def test_tool_gated_fnmatch():
    s = MCPServerConfig(name="x", gate_tools=["run", "restart_*", "reboot_*"])
    assert s.tool_gated("run")
    assert s.tool_gated("restart_container")
    assert s.tool_gated("reboot_router")
    assert not s.tool_gated("system_info")
    assert not s.tool_gated("firewall_status")


def test_tool_allowed_empty_means_all():
    s = MCPServerConfig(name="x")
    assert s.tool_allowed("anything")
    s2 = MCPServerConfig(name="y", only_tools=["disk_*", "system_info"])
    assert s2.tool_allowed("disk_usage")
    assert s2.tool_allowed("system_info")
    assert not s2.tool_allowed("run")


def test_manager_is_write_gated_resolves_namespaced_names():
    cfg = MCPClientConfig(servers=[
        MCPServerConfig(name="alpha", gate_tools=["run", "restart_*"]),
        MCPServerConfig(name="router1", gate_tools=["reboot_router"]),
    ])
    mgr = MCPClientManager(cfg)
    for s in cfg.servers:
        mgr._servers[s.name] = _ServerRuntime(cfg=s)
    assert mgr.is_write_gated("mcp__alpha__run")
    assert mgr.is_write_gated("mcp__alpha__restart_container")
    assert not mgr.is_write_gated("mcp__alpha__system_info")
    assert mgr.is_write_gated("mcp__router1__reboot_router")
    assert not mgr.is_write_gated("mcp__router1__run")  # not gated on router1
    assert not mgr.is_write_gated("mcp__unknown__run")  # unknown server
    assert not mgr.is_write_gated("read_file")          # not namespaced


def test_bad_transport_marks_down_not_raise():
    cfg = MCPClientConfig(servers=[
        MCPServerConfig(name="weird", transport="carrier_pigeon"),
    ])
    mgr = MCPClientManager(cfg).start()
    try:
        status = mgr.server_status()
        assert len(status) == 1 and status[0]["down"]
        defs, fns = mgr.discover_tools()
        assert defs == [] and fns == {}
    finally:
        mgr.close()


def test_http_requires_url_marks_down_not_raise():
    cfg = MCPClientConfig(servers=[
        MCPServerConfig(name="nourl", transport="streamable_http"),
    ])
    mgr = MCPClientManager(cfg).start()
    try:
        status = mgr.server_status()
        assert status[0]["down"]
        assert "url" in status[0]["down_reason"]
    finally:
        mgr.close()


@pytest.mark.parametrize("timeout_s, read_timeout", [
    (30.0, 300.0),    # the default keeps the SDK's own read timeout
    (270.0, 300.0),
    (540.0, 570.0),
    (780.0, 810.0),
])
def test_http_read_timeout_outlasts_the_server_timeout(
        monkeypatch, timeout_s, read_timeout):
    """The SDK's 300s SSE read timeout capped a larger per-server timeout_s."""
    from mcp.client import streamable_http

    seen: dict = {}

    class _Stop(Exception):
        pass

    def _fake_client(url, **kwargs):
        seen.update(kwargs)
        raise _Stop

    monkeypatch.setattr(streamable_http, "streamablehttp_client", _fake_client)
    server = MCPServerConfig(name="example-server", transport="streamable_http",
                             url="https://example-server.example/mcp",
                             timeout_s=timeout_s)
    mgr = MCPClientManager(MCPClientConfig(servers=[server]))

    async def _connect():
        async with AsyncExitStack() as stack:
            await mgr._async_connect_one(
                server, _ServerRuntime(cfg=server), stack)

    with pytest.raises(_Stop):
        asyncio.run(_connect())
    assert seen.get("sse_read_timeout", 300.0) == read_timeout
    assert "timeout" not in seen  # connect timeout stays the SDK's


def test_mcptools_registry_roundtrip():
    assert mcptools.active() is None
    d1 = ToolDef(name="mcp__alpha__system_info", description="d", parameters={"type": "object"})
    d2 = ToolDef(name="mcp__alpha__run", description="d", parameters={"type": "object"})
    surf = mcptools.MCPSurface(always_defs=[d1], gated_defs=[d2],
                               fns={d1.name: lambda a: ("", None),
                                    d2.name: lambda a: ("", None)})
    mcptools.set_surface(surf)
    try:
        got = mcptools.active()
        assert got is surf
        assert [d.name for d in got.always_defs] == [d1.name]
        assert [d.name for d in got.gated_defs] == [d2.name]
    finally:
        mcptools.clear()
    assert mcptools.active() is None


def test_gated_mcp_fns_are_stubbed_while_the_mcp_gate_is_closed():
    """The loop dispatches on registered FNS, not offered DEFS — so a gated
    tool's real fn must not be registered under `/mcp off`, or a model that
    names it anyway runs a mutating remote operation."""
    calls = []
    d1 = ToolDef(name="mcp__alpha__system_info", description="d", parameters={"type": "object"})
    d2 = ToolDef(name="mcp__alpha__firewall_disable", description="d", parameters={"type": "object"})
    surf = mcptools.MCPSurface(
        always_defs=[d1], gated_defs=[d2],
        fns={d1.name: lambda a: (calls.append(d1.name) or "ok", None),
             d2.name: lambda a: (calls.append(d2.name) or "ok", None)})

    for mcp_on, drafting in ((False, False), (False, True), (True, True)):
        err = surf.fns_for(mcp_on, drafting=drafting)[d2.name]({})[1]
        assert ("/mcp ask" in err) is (not mcp_on) and "/write" not in err
    ro = surf.fns_for(False)
    assert set(ro) == {d1.name, d2.name}
    out, err = ro[d2.name]({})
    assert out == "" and "gated" in err
    assert calls == []                      # never reached the server
    ro[d1.name]({})
    assert calls == [d1.name]               # inspection tools still work

    rw = surf.fns_for(True)
    rw[d2.name]({})
    assert calls == [d1.name, d2.name]


def test_prepare_turn_registers_gated_mcp_fns_only_through_the_gate():
    """End-to-end through the seam both front-ends share."""
    import inspect
    from luxe.chat import repl
    src = inspect.getsource(repl.prepare_turn)
    assert "mcp_surface.fns_for(mcp_on, drafting=plan_mode)" in src
    assert "update(mcp_surface.fns)" not in src


def test_stdio_command_and_args_expand_home(tmp_path):
    """One relays.yaml is shared across hosts whose $HOME differs, so a stdio
    entry must be able to say `~/Downloads/luxe/.venv/bin/luxe-pdf-mcp`."""
    import os
    from luxe.mcp.client import load_mcp_config

    cfg_path = tmp_path / "servers.yaml"
    cfg_path.write_text(
        "client:\n"
        "  servers:\n"
        "    - name: pdf\n"
        "      transport: stdio\n"
        "      command: ~/Downloads/luxe/.venv/bin/luxe-pdf-mcp\n"
        "      args: ['-m', '~/src/thing']\n"
    )
    server = load_mcp_config(cfg_path).servers[0]
    home = os.path.expanduser("~")
    assert server.command == f"{home}/Downloads/luxe/.venv/bin/luxe-pdf-mcp"
    assert "~" not in server.command
    # only a leading ~ expands; plain words and flags are untouched
    assert server.args == ["-m", f"{home}/src/thing"]


def test_bare_command_is_unchanged(tmp_path):
    from luxe.mcp.client import load_mcp_config

    cfg_path = tmp_path / "servers.yaml"
    cfg_path.write_text(
        "client:\n"
        "  servers:\n"
        "    - name: git\n"
        "      transport: stdio\n"
        "      command: uvx\n"
        "      args: ['mcp-server-git', '--repository', '.']\n"
    )
    server = load_mcp_config(cfg_path).servers[0]
    assert server.command == "uvx"
    assert server.args == ["mcp-server-git", "--repository", "."]


def test_gate_tools_reach_the_loop_as_mutating_tools(tmp_path, monkeypatch):
    """Config file -> startup -> prepare_turn -> run_single -> run_agent. The
    server without `gate_tools` contributes nothing, whatever its tool names."""
    from types import SimpleNamespace

    import pytest

    from luxe.agents import single
    from luxe.chat import launch
    from luxe.chat import slots as slots_mod
    from luxe.chat.session import ChatSession
    from luxe.chat.turn import prepare_turn
    from luxe.config import PipelineConfig, RoleConfig

    def start(self):
        for s in self.cfg.servers:
            self._servers[s.name] = _ServerRuntime(cfg=s, session=object(), tools=[
                SimpleNamespace(name=n, description=n, inputSchema={"type": "object"})
                for n in ("status", "import_item")])
        return self

    class _Backend:
        def __init__(self, base_url="", model="", timeout_s=1.0, api_key=""):
            self.base_url, self.model = base_url, model

        def unload_all_loaded(self, *, except_for=None):
            return {}

        def thermal_guard(self, *a, **k):
            return True

    got: dict = {}

    def capture(backend, role_cfg, **kw):
        got.update(kw)
        raise RuntimeError("captured")

    monkeypatch.setattr(MCPClientManager, "start", start)
    monkeypatch.setattr(slots_mod, "Backend", _Backend)
    monkeypatch.setattr(single, "run_agent", capture)
    p = _write_cfg(tmp_path, """
        client:
          servers:
            - name: sim
              command: x
              gate_tools: ["import_item"]
            - name: plain
              command: x
    """)
    cfg = PipelineConfig(models={"monolith": "M"}, roles={
        "monolith": RoleConfig(model_key="monolith", tools=["read_file"])})

    def mutating(names):
        launch._start_mcp(names, str(p), read_only=False)
        s = ChatSession(repo_path=str(tmp_path))
        s.write_enabled, s.mcp_mode = True, "all"
        prep = prepare_turn("hello", s, slots_mod.SlotManager(cfg), cfg,
                            frozenset(), lambda m: "review")
        with pytest.raises(RuntimeError, match="captured"):
            prep.call(lambda *a, **k: None)
        return got["mutating_tools"], set(got["tool_fns"])

    try:
        names, fns = mutating(("sim", "plain"))
        assert names == {"mcp__sim__import_item"}
        assert {"mcp__sim__import_item", "mcp__plain__import_item"} <= fns
        assert mutating(("plain",))[0] == frozenset()
    finally:
        mcptools.clear()
