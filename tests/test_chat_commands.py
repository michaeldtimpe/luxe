"""Tests for chat slash-command dispatch."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from rich.console import Console

from luxe.chat import commands as cmd
from luxe.chat import slots as slots_mod
from luxe.chat.session import ChatSession
from luxe.config import PipelineConfig, RoleConfig
from luxe.memory import project as project_mem
from tests._git import git as _git


class FakeBackend:
    def __init__(self, base_url="", model="", timeout_s=600.0, api_key="",
                 body_extras=None, key_fallback=True, send_num_ctx=True):
        self.base_url = base_url
        self.model = model
        self.timeout_s = timeout_s
        self.api_key = api_key
        # Forwarded from BackendEntry.backend_kwargs() on a billable entry
        # (2026-08-17); the double has to accept them to be constructible.
        self.body_extras = dict(body_extras or {})
        self.key_fallback = key_fallback
        self.send_num_ctx = send_num_ctx

    def unload_all_loaded(self, *, except_for=None):
        return {}

    def thermal_guard(self, target_model, **kw):
        return True

    def health(self):
        return True

    def list_models(self):
        return []


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", FakeBackend)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))


@pytest.fixture
def ctx(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=False, width=100)
    session = ChatSession(repo_path=str(repo))
    sm = slots_mod.SlotManager(cfg)
    c = cmd.CommandContext(console=console, session=session, slots=sm)
    c._out = out  # type: ignore[attr-defined]
    c._repo = str(repo)  # type: ignore[attr-defined]
    return c


def _text(ctx) -> str:
    return ctx._out.getvalue()


def test_is_command():
    assert cmd.is_command("/help")
    assert not cmd.is_command("hello")


def test_is_command_pasted_path_is_a_message(tmp_path):
    """A leading-/ token that isn't a known command and looks like a path must
    go to the model, not error as an unknown command (2026-07-31: pasting
    `/Users/me/Downloads` was unsendable)."""
    # second slash → path-looking, regardless of existence
    assert not cmd.is_command("~/Downloads")
    assert not cmd.is_command("/etc/hosts is where?")
    # exists on disk (single-segment) → also a message
    assert not cmd.is_command(str(tmp_path))
    # unknown AND path-free → still a command (typos get the error, not the model)
    assert cmd.is_command("/writ")
    assert cmd.is_command("/frobnicate now")
    # known commands stay commands even with path-y args
    assert cmd.is_command("/attach /Users/me/notes.txt")
    assert cmd.is_command("/export /tmp/out.md")


class TestStrayLeadingCharacter:
    """2026-08-24: a user pasted `` `/ctx 128K `` (leading backtick, copied
    from docs) mid-failure; `startswith("/")` sent it to the model as prose
    and the turn re-ran at the old window. A stray backtick — leading,
    trailing, or both — must not eat a command, but a REAL fenced code block
    (3+ backticks) must never be swallowed as one."""

    @pytest.mark.parametrize("line", [
        "`/ctx 128K",
        "`/ctx 128K`",
        " /quit",
    ])
    def test_wrapped_or_stray_prefixed_commands_are_recognized(self, line):
        assert cmd.is_command(line)

    def test_a_real_fence_is_not_swallowed_as_a_command(self):
        assert not cmd.is_command("```\n/not/a/command\n```")
        assert not cmd.is_command("```/usr/bin\nsome code\n```")

    def test_a_plain_backtick_message_that_is_not_a_command_is_untouched(self):
        assert not cmd.is_command("`hello world`")
        assert not cmd.is_command("`just some inline code`")

    def test_degreased_commands_actually_dispatch(self, ctx):
        """`is_command` saying yes is only half the fix — `dispatch` has to
        parse the same normalized line, or the backtick survives into the
        command name and it errors as unknown instead of running."""
        res = cmd.dispatch("`/write`", ctx)
        assert res.handled
        assert "Unknown command" not in _text(ctx)
        assert ctx.session.write_enabled is True

    def test_leading_and_trailing_backtick_ctx_command_dispatches(self, tmp_path,
                                                                    monkeypatch):
        c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=131072)
        cmd.dispatch("`/ctx 128K`", c)
        assert c.session.num_ctx_override == 131072


def test_copy_puts_last_answer_on_clipboard(ctx, monkeypatch):
    from luxe.chat.session import ChatTurn

    ctx.session.add_turn(ChatTurn(user="q", assistant="the copied answer",
                                  slot="chat", model="m"))
    calls = {}
    monkeypatch.setattr(cmd, "_HANDLERS", None)  # rebuild registry (test isolation)
    import shutil as _shutil
    import subprocess as _sub
    monkeypatch.setattr(_shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(argv, input=b"", check=False, timeout=0):
        calls["argv"] = argv
        calls["input"] = input
        return None

    monkeypatch.setattr(_sub, "run", fake_run)
    res = cmd.dispatch("/copy", ctx)
    assert res.handled
    assert calls["input"] == b"the copied answer"
    assert "copied last answer" in _text(ctx)


def test_copy_with_no_answer_yet(ctx):
    res = cmd.dispatch("/copy", ctx)
    assert res.handled
    assert "No answer to copy" in _text(ctx)


def test_net_renders_report_and_verdict(ctx, monkeypatch):
    from luxe import netdiag

    canned = netdiag.NetReport(
        ladder=netdiag.LadderReport(
            host="example.com",
            probes=[netdiag.Probe("dns", "example.com", True, 12.0,
                                  detail="1.2.3.4"),
                    netdiag.Probe("tls", "example.com:443", False, 5000.0,
                                  error="handshake timed out after 5s")],
            verdict=netdiag.V_TLS_BLOCKED,
            advice="plain HTTP may work"),
        endpoints=[netdiag.Probe("endpoint", "remote1 (http://bighost:8000)", False,
                                 4000.0, error="ConnectError: refused")])
    seen = {}

    def fake_full_report(cfg, host=netdiag.ANCHOR_HOST):
        seen["cfg"] = cfg
        seen["host"] = host
        return canned

    monkeypatch.setattr(netdiag, "full_report", fake_full_report)
    res = cmd.dispatch("/net myhost.example", ctx)
    assert res.handled
    out = _text(ctx)
    assert seen["host"] == "myhost.example"
    assert seen["cfg"] is ctx.slots.cfg
    assert "verdict: tls-blocked" in out
    assert "handshake timed out" in out
    assert "remote1" in out


def test_planeproxy_renders_report_and_verdict(ctx, monkeypatch):
    from luxe import planeproxy

    canned = planeproxy.PlaneproxyReport(
        installed=True, bin_path="/fake/planeproxy",
        status=planeproxy.ProbeResult(
            "status", True,
            {"pid": 1, "tunnel": {"state": "up", "endpoint": "gw:443",
                                  "reconnects": 0},
             "isolation": {"enabled": True, "allow": ["anthropic.com"],
                           "refused": 7}},
            10.0),
        doctor=planeproxy.ProbeResult(
            "doctor", True,
            {"checks": [{"name": "captive portal", "status": "FAIL",
                         "detail": "HTTP 302 → http://portal/login"}],
             "already_up": True},
            500.0),
        verdict=planeproxy.PP_CAPTIVE_PORTAL,
        advice="sign in at http://captive.apple.com first")
    seen = {}

    def fake_full_report(check="both"):
        seen["check"] = check
        return canned

    monkeypatch.setattr(planeproxy, "full_report", fake_full_report)
    res = cmd.dispatch("/planeproxy doctor", ctx)
    assert res.handled
    out = _text(ctx)
    assert seen["check"] == "doctor"
    assert "verdict: captive-portal" in out
    assert "HTTP 302" in out
    assert "sign in at http://captive.apple.com" in out


def test_help(ctx):
    res = cmd.dispatch("/help", ctx)
    assert res.handled and not res.exit
    assert "/model" in _text(ctx)


def test_quit_exits(ctx):
    assert cmd.dispatch("/quit", ctx).exit
    assert cmd.dispatch("/exit", ctx).exit


def test_unknown_command(ctx):
    cmd.dispatch("/frobnicate", ctx)
    assert "Unknown command" in _text(ctx)


def test_write_toggles(ctx):
    assert ctx.session.write_enabled is False
    cmd.dispatch("/write", ctx)
    assert ctx.session.write_enabled is True
    cmd.dispatch("/write", ctx)
    assert ctx.session.write_enabled is False


def test_use_pins_slot(ctx):
    cmd.dispatch("/use code", ctx)
    assert ctx.session.pinned_slot == "code"
    cmd.dispatch("/use bogus", ctx)
    assert "Usage" in _text(ctx)


def test_model_list_and_override(ctx):
    cmd.dispatch("/model", ctx)
    assert "chat" in _text(ctx)
    ctx.slots.cfg.models["coder"] = "Coder-Model"
    cmd.dispatch("/model code Coder-Model", ctx)
    assert ctx.slots.model_for("code") == "Coder-Model"


def test_model_numbered_picker(ctx, monkeypatch):
    monkeypatch.setattr(ctx.slots, "available_models", lambda: ["M-a", "M-b", "M-c"])
    cmd.dispatch("/model", ctx)
    out = _text(ctx)
    assert "available models" in out and "M-a" in out
    cmd.dispatch("/model chat 2", ctx)            # pick the 2nd available model
    assert ctx.slots.model_for("chat") == "M-b"


def test_model_all_pins_every_slot(ctx):
    """`/model all <id>` — one command pins chat+plan+code, because freeform
    turns are keyword-routed to a slot and pinning only `chat` still lets a
    code-flavored message land on the champion."""
    cmd.dispatch("/model all Big-Model", ctx)
    assert {ctx.slots.model_for(s) for s in ("chat", "plan", "code")} == {"Big-Model"}
    assert "chat·plan·code" in _text(ctx)


def test_model_all_numbered_and_bare(ctx, monkeypatch):
    monkeypatch.setattr(ctx.slots, "available_models", lambda: ["M-a", "M-b"])
    cmd.dispatch("/model all 2", ctx)
    assert {ctx.slots.model_for(s) for s in ("chat", "plan", "code")} == {"M-b"}
    cmd.dispatch("/model all", ctx)               # bare: shows all three slots
    out = _text(ctx)
    assert out.count("M-b") >= 3


def test_model_picker_out_of_range(ctx, monkeypatch):
    monkeypatch.setattr(ctx.slots, "available_models", lambda: ["M-a"])
    cmd.dispatch("/model chat 9", ctx)
    assert "1" in _text(ctx) and ctx.slots.model_for("chat") != "M-a"


def test_model_omlx_unreachable_hint(ctx, monkeypatch):
    monkeypatch.setattr(ctx.slots, "available_models", lambda: [])
    cmd.dispatch("/model", ctx)
    assert "oMLX unreachable" in _text(ctx)


def test_clear_resets_turns(ctx):
    from luxe.chat.session import ChatTurn
    ctx.session.add_turn(ChatTurn(user="hi", assistant="yo"))
    cmd.dispatch("/clear", ctx)
    assert ctx.session.turns == []


def test_memory_add_list_promote_forget(ctx):
    repo = ctx.session.repo_path
    cmd.dispatch("/memory add this repo uses uv", ctx)
    mem = project_mem.load_memory(repo)
    assert len(mem.facts) == 1
    fid = mem.facts[0].id
    assert mem.facts[0].confidence == "manual"  # user-added → injected

    cmd.dispatch("/memory list", ctx)
    assert fid in _text(ctx)

    cmd.dispatch(f"/memory forget {fid}", ctx)
    assert project_mem.load_memory(repo).facts == []


def _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max):
    monkeypatch.setattr(slots_mod, "Backend", FakeBackend)
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(
            model_key="monolith", num_ctx=32768, num_ctx_max=num_ctx_max)},
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=False, width=120)
    c = cmd.CommandContext(console=console, session=ChatSession(),
                           slots=slots_mod.SlotManager(cfg))
    c._out = out  # type: ignore[attr-defined]
    return c


def test_ctx_show_lists_tiers_and_current(ctx):
    cmd.dispatch("/ctx", ctx)
    out = _text(ctx)
    assert "context window" in out
    assert "32K" in out and "1M" in out and "small" not in out


def test_ctx_set_within_ceiling_no_clamp(tmp_path, monkeypatch):
    c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=131072)
    cmd.dispatch("/ctx 64K", c)
    assert c.session.num_ctx_override == 65536
    assert "clamped" not in c._out.getvalue()


def test_ctx_set_above_ceiling_warns_and_clamps(tmp_path, monkeypatch):
    c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=8192)
    cmd.dispatch("/ctx 128K", c)
    # Stored unclamped; the per-turn apply (repl) clamps to the ceiling.
    assert c.session.num_ctx_override == 131072
    out = c._out.getvalue()
    assert "clamped to 8192" in out


def test_ctx_unknown_tier(ctx):
    cmd.dispatch("/ctx humongous", ctx)
    assert "Unknown size" in _text(ctx)


def test_bash_mode_toggles(ctx):
    assert ctx.session.unrestricted_bash is False
    cmd.dispatch("/bash", ctx)
    assert ctx.session.unrestricted_bash is True
    assert "UNRESTRICTED" in _text(ctx)
    cmd.dispatch("/bash", ctx)
    assert ctx.session.unrestricted_bash is False
    assert "allowlisted" in _text(ctx)


def test_bash_mode_warns_when_read_only(ctx):
    # bash is only exposed in write mode; enabling unrestricted while read-only
    # should hint the user to /write.
    assert ctx.session.write_enabled is False
    cmd.dispatch("/bash", ctx)
    assert "/write" in _text(ctx)


def test_mcp_mode_sets_shows_and_rejects(ctx):
    assert ctx.session.mcp_mode == "off"
    cmd.dispatch("/mcp ALL", ctx)
    assert ctx.session.mcp_mode == "all"
    assert "/write" in _text(ctx)               # bash still off, and says so
    assert ctx.session.write_enabled is False
    for bad in ("/mcp", "/mcp on", "/mcp ask please"):
        cmd.dispatch(bad, ctx)
        assert ctx.session.mcp_mode == "all"
    assert "Usage: /mcp" in _text(ctx)
    cmd.dispatch("/mcp ask", ctx)
    assert ctx.session.mcp_mode == "ask"
    cmd.dispatch("/mcp off", ctx)
    assert ctx.session.mcp_mode == "off"


def test_mcp_lists_and_forgets_tools_allowed_for_the_session(ctx):
    a, b = "mcp__ops__restart_thing", "mcp__ops__stop_thing"
    allowed = ctx.session.mcp_allowed

    def after(line):
        allowed.update((a, b))
        cmd.dispatch(line, ctx)
        return allowed

    ctx.session.mcp_mode = "ask"
    assert after("/mcp") == {a, b}
    assert a in _text(ctx) and b in _text(ctx)
    assert after("/mcp all") == {a, b}
    assert after(f"/mcp forget {a}") == {b}
    assert ctx.session.mcp_mode == "all"        # forget leaves the mode alone
    assert after("/mcp forget mcp__ops__nope") == {a, b}
    assert "not allowed" in _text(ctx)
    assert after(f"/mcp forget {a} {b}") == {a, b}
    assert "Usage: /mcp" in _text(ctx)
    for line in ("/mcp forget", "/mcp ask", "/mcp off"):
        assert after(line) == set()


def test_compare_hook_invoked(ctx):
    seen = []
    ctx.on_compare = lambda task: seen.append(task)
    cmd.dispatch("/compare fix the bug", ctx)
    assert seen == ["fix the bug"]


def test_compare_review_hook_invoked(ctx):
    seen = []
    ctx.on_compare_review = lambda cid: seen.append(cid)
    cmd.dispatch("/compare review abc123", ctx)
    assert seen == ["abc123"]


def test_resume_hook_invoked(ctx):
    seen = []
    ctx.on_resume = lambda sid: seen.append(sid)
    cmd.dispatch("/resume xyz", ctx)
    assert seen == ["xyz"]


@pytest.mark.parametrize("alias,kind", [
    ("/gitaudit", "gitaudit"),
    ("/git-audit", "gitaudit"),
    ("/gaudit", "gitaudit"),
    ("/gitchange", "gitchange"),
    ("/git-change", "gitchange"),
    ("/gchange", "gitchange"),
    # deprecated back-compat aliases → the two merged commands
    ("/gitsummary", "gitaudit"),
    ("/gitreview", "gitaudit"),
    ("/grev", "gitaudit"),
    ("/gitrefactor", "gitaudit"),
    ("/gitplan", "gitchange"),
    ("/gplan", "gitchange"),
])
def test_git_analysis_aliases_dispatch(ctx, alias, kind):
    seen = []
    ctx.on_git_analysis = lambda k, deep=None: seen.append((k, deep))
    res = cmd.dispatch(alias, ctx)
    assert res.handled and not res.exit
    assert seen == [(kind, None)]   # no arg → auto (deep=None)


@pytest.mark.parametrize("arg,expected", [
    ("deep", True), ("shallow", False), ("no-deep", False), ("", None),
])
def test_git_analysis_deep_arg(ctx, arg, expected):
    seen = []
    ctx.on_git_analysis = lambda k, deep=None: seen.append((k, deep))
    cmd.dispatch(f"/gitaudit {arg}".strip(), ctx)
    assert seen == [("gitaudit", expected)]


def test_compact_toggles_session_flag(ctx):
    assert ctx.session.compact is False
    res = cmd.dispatch("/compact", ctx)
    assert res.handled and ctx.session.compact is True
    assert "compact" in _text(ctx).lower()
    cmd.dispatch("/compact", ctx)
    assert ctx.session.compact is False


def test_compact_listed_in_help(ctx):
    cmd.dispatch("/help", ctx)
    assert "/compact" in _text(ctx)


def test_git_analysis_no_repo_points_at_cli(ctx):
    ctx.session.repo_path = ""
    seen = []
    ctx.on_git_analysis = lambda k, deep=None: seen.append(k)
    cmd.dispatch("/gitaudit", ctx)
    assert seen == []  # hook NOT called when no repo is bound
    out = _text(ctx)
    assert "luxe gitaudit" in out


# --- /model provenance markers ----------------------------------------------


def test_model_list_flags_where_each_model_lives(ctx, tmp_path, monkeypatch):
    """`/model` must say which models are on this disk and which come over the
    network — the distinction was invisible before 2026-07-29."""
    from luxe.chat import origin as origin_mod

    origin_mod.reset_cache()
    mount = tmp_path / "Volumes" / "nas"
    monkeypatch.setattr(origin_mod, "network_mounts",
                        lambda **k: [(str(mount), "smbfs", "//nas2/models")])
    monkeypatch.setattr(ctx.slots.backend, "model_paths",
                        lambda: {"Champ": str(tmp_path / "local" / "Champ"),
                                 "Faraway": str(mount / "Faraway")},
                        raising=False)
    monkeypatch.setattr(ctx.slots, "available_models",
                        lambda: ["Champ", "Faraway"])

    cmd.dispatch("/model", ctx)
    out = _text(ctx)

    # Local is unmarked (2026-07-30: "if I see it, it is local"); only a wire
    # crossing gets a glyph, and the legend appears only when one is shown.
    assert "⌂" not in out
    assert "☁ network" in out        # streams over SMB
    assert "unmarked = local disk" in out
    origin_mod.reset_cache()


# --- /pull ------------------------------------------------------------------


class _FakeAdmin:
    """Stands in for OmlxAdmin: records calls, never touches the network."""

    started: list = []

    def __init__(self, *a, **k):
        self.base_url = k.get("base_url", "")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def tasks(self):
        return []

    def search(self, query, **k):
        from luxe.modelstore import HFModel
        return [HFModel(repo_id=f"mlx-community/{query}-4bit", downloads=7,
                        size_bytes=1024)]

    def model_info(self, repo_id):
        return {"size": 2048}

    def start_download(self, repo_id, hf_token=""):
        from luxe.modelstore import DownloadTask
        type(self).started.append(repo_id)
        return DownloadTask(task_id="t1", repo_id=repo_id, status="pending",
                            total_size=2048)

    def wait_for(self, task_id, **k):
        from luxe.modelstore import DownloadTask
        return DownloadTask(task_id=task_id, repo_id="org/Champ",
                            status="completed", progress=100,
                            total_size=2048, downloaded_size=2048)


@pytest.fixture
def _no_network_pull(monkeypatch):
    from luxe import modelstore as ms

    _FakeAdmin.started = []
    monkeypatch.setattr(ms, "OmlxAdmin", _FakeAdmin)
    monkeypatch.setattr(ms, "network_mounts", lambda: [])
    return _FakeAdmin


def test_pull_bare_lists_local_models(ctx, _no_network_pull, monkeypatch):
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "local_model_names", lambda *a, **k: ["Champ"])
    cmd.dispatch("/pull", ctx)
    out = _text(ctx)
    assert "Local models" in out and "Champ" in out


def test_pull_search_lists_hf_hits(ctx, _no_network_pull):
    cmd.dispatch("/pull --search Qwen", ctx)
    assert "mlx-community/Qwen-4bit" in _text(ctx)


# These fetch from a TRUSTED org: since 2026-10 an HF pull from a publisher
# off `trusted_publishers` is refused at plan level (tests/test_template_pins.py).
def test_pull_previews_before_transferring(ctx, _no_network_pull, monkeypatch):
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "local_model_names", lambda *a, **k: [])
    cmd.dispatch("/pull mlx-community/Champ", ctx)
    out = _text(ctx)
    assert "HuggingFace" in out
    assert "--yes" in out                       # consent step is explicit
    assert _FakeAdmin.started == []             # nothing transferred yet


def test_pull_yes_starts_the_download(ctx, _no_network_pull, monkeypatch):
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "model_state", lambda *a, **k: "missing")
    cmd.dispatch("/pull mlx-community/Champ --yes", ctx)
    assert _FakeAdmin.started == ["mlx-community/Champ"]
    assert "downloaded" in _text(ctx)


def test_pull_refuses_a_model_already_in_the_store(ctx, _no_network_pull, monkeypatch):
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "model_state", lambda *a, **k: "ok")
    cmd.dispatch("/pull mlx-community/Champ --yes", ctx)
    assert "--force" in _text(ctx)
    assert _FakeAdmin.started == []


def test_pull_replaces_a_dangling_entry_without_force(ctx, _no_network_pull,
                                                      monkeypatch):
    """A LISTED-but-dangling entry (the HF-cache-wipe signature) is exactly
    what `/pull` is run to repair; "already in the store — add --force" made
    the fix `/doctor` prints a no-op (2026-09-26 kit review #3)."""
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "local_model_names", lambda *a, **k: ["Champ"])
    monkeypatch.setattr(ms, "model_state", lambda *a, **k: "dangling")
    cmd.dispatch("/pull mlx-community/Champ --yes", ctx)
    assert _FakeAdmin.started == ["mlx-community/Champ"]


def test_pull_reports_when_there_is_no_source(ctx, _no_network_pull):
    cmd.dispatch("/pull JustAName --yes", ctx)
    assert "Nowhere to pull" in _text(ctx)


def test_pull_from_a_local_dir_imports_it(ctx, _no_network_pull, tmp_path, monkeypatch):
    from luxe import modelstore as ms

    src = tmp_path / "nas" / "Champ"
    src.mkdir(parents=True)
    (src / "config.json").write_text("{}")
    (src / "model.safetensors").write_bytes(b"\0" * 256)
    store = tmp_path / "store"
    monkeypatch.setattr(ms, "DEFAULT_MODELS_DIR", store)
    monkeypatch.setattr(ms, "local_model_names", lambda *a, **k: [])

    cmd.dispatch(f"/pull Champ --from {src} --yes", ctx)

    assert (store / "Champ" / "config.json").exists()
    assert "✓" in _text(ctx)


def _engine_ctx(tmp_path, engine: str):
    """A CommandContext whose ACTIVE backend entry runs `engine`."""
    from luxe.config import BackendEntry

    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        backends={"only": BackendEntry(base_url="http://127.0.0.1:8080",
                                       engine=engine, default=True)},
    )
    out = io.StringIO()
    c = cmd.CommandContext(console=Console(file=out, force_terminal=False, width=200),
                           session=ChatSession(repo_path=str(tmp_path)),
                           slots=slots_mod.SlotManager(cfg))
    c._out = out  # type: ignore[attr-defined]
    assert c.slots.active_entry().engine == engine
    return c


@pytest.mark.parametrize("engine", ["llama-server", "openrouter"])
@pytest.mark.parametrize("line", ["/pull org/Champ --yes", "/pull --search Qwen",
                                  "/pull org/Champ"])
def test_pull_refuses_off_omlx_like_luxe_pull(tmp_path, monkeypatch, engine, line):
    """Regression (2026-10 review): `luxe pull` refuses a non-oMLX engine, but
    `/pull` drove `OmlxAdmin` at that entry's URL with that entry's key (an
    OpenRouter key posted to an oMLX admin login). Same refusal, same words."""
    from luxe import modelstore as ms

    def _no_admin(*a, **k):
        raise AssertionError("OmlxAdmin must not be built off oMLX")

    monkeypatch.setattr(ms, "OmlxAdmin", _no_admin)
    monkeypatch.setattr(ms, "network_mounts",
                        lambda: pytest.fail("no mount scan off oMLX"))
    c = _engine_ctx(tmp_path, engine)
    cmd.dispatch(line, c)
    out = _text(c)
    assert f"cannot fetch weights on a {engine} endpoint" in out
    if engine == "openrouter":
        assert "bills per token" in out and "llama-server preset" not in out
    else:
        assert "llama-server preset" in " ".join(out.split())


def test_bare_pull_off_omlx_lists_the_local_store_without_the_admin_api(
        tmp_path, monkeypatch):
    """Bare `/pull` is the chat `luxe pull --list`: a local-store read that
    stays available everywhere — but without asking an admin API that isn't
    there for a download queue."""
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "OmlxAdmin", lambda *a, **k: pytest.fail("no admin"))
    monkeypatch.setattr(ms, "local_model_names", lambda *a, **k: ["Champ"])
    c = _engine_ctx(tmp_path, "llama-server")
    cmd.dispatch("/pull", c)
    out = _text(c)
    assert "Local models" in out and "Champ" in out
    assert "cannot fetch" not in out


def test_pull_checks_the_store_before_the_mount_scan(ctx, _no_network_pull,
                                                     monkeypatch):
    """`luxe pull` reads store state BEFORE the ≤20s mount scan; `/pull` scanned
    first and only then said "already in the local store"."""
    from luxe import modelstore as ms

    monkeypatch.setattr(ms, "model_state", lambda *a, **k: "ok")
    monkeypatch.setattr(ms, "resolve_pull_sources",
                        lambda *a, **k: pytest.fail("scanned before the store check"))
    cmd.dispatch("/pull org/Champ --yes", ctx)
    assert "already in the local store" in _text(ctx)
    assert _FakeAdmin.started == []


def test_pull_surfaces_admin_errors(ctx, monkeypatch):
    from luxe import modelstore as ms

    class Broken(_FakeAdmin):
        def search(self, query, **k):
            raise ms.ModelStoreError("oMLX admin unreachable at http://x")

    monkeypatch.setattr(ms, "OmlxAdmin", Broken)
    cmd.dispatch("/pull --search Qwen", ctx)
    assert "unreachable" in _text(ctx)


# --- /theme /tools /status /unload /retry ------------------------------------


def test_theme_lists_palettes_and_marks_active(ctx):
    from luxe.chat import theme as theme_mod

    theme_mod.set_palette("auto")
    cmd.dispatch("/theme", ctx)
    out = _text(ctx)
    for name in theme_mod.list_palettes():
        assert name in out
    assert "active" in out


def test_theme_switches_the_palette(ctx):
    from luxe.chat import theme as theme_mod

    try:
        cmd.dispatch("/theme cool", ctx)
        assert theme_mod.active_palette() == "cool"
        cmd.dispatch("/theme auto", ctx)
        assert theme_mod.active_palette() == "auto"
    finally:
        theme_mod.set_palette(None)


def test_theme_rejects_unknown_palette(ctx):
    from luxe.chat import theme as theme_mod

    cmd.dispatch("/theme neon", ctx)
    assert "Unknown palette" in _text(ctx)
    assert theme_mod.active_palette() == "auto"


def test_tools_separates_active_from_read_only_gated(ctx):
    ctx.slots.cfg.roles["monolith"].tools = ["read_file", "grep", "write_file",
                                             "edit_file", "bash"]
    cmd.dispatch("/tools", ctx)
    out = _text(ctx)
    assert "read_file" in out and "grep" in out
    assert "Gated by read-only mode" in out
    assert "/write" in out


def test_tools_shows_everything_in_write_mode(ctx):
    ctx.slots.cfg.roles["monolith"].tools = ["read_file", "write_file", "bash"]
    ctx.session.write_enabled = True
    cmd.dispatch("/tools", ctx)
    out = _text(ctx)
    assert "Gated by read-only mode" not in out
    assert "allowlisted" in out          # bash mode is spelled out


def test_status_reports_the_session(ctx):
    cmd.dispatch("/status", ctx)
    out = _text(ctx)
    for key in ("repo", "backend", "model", "weights", "mode", "turns"):
        assert key in out


def test_unload_frees_ram_and_forgets_residency(ctx, monkeypatch):
    from luxe.chat.serverstate import ModelState, ServerState

    unloaded: list = []
    monkeypatch.setattr(ctx.slots, "read_server", lambda: ServerState(
        models=(ModelState(id="Champ", loaded=True, last_access=500.0),),
        active_requests=0, waiting_requests=0, server_time=1000.0))
    monkeypatch.setattr(ctx.slots.backend, "unload_model",
                        lambda m: (unloaded.append(m), True)[1], raising=False)
    ctx.slots._resident = "Champ"

    cmd.dispatch("/unload", ctx)

    assert unloaded == ["Champ"]
    assert ctx.slots.resident == ""          # next turn reloads
    assert "unloaded Champ" in _text(ctx)


def test_unload_with_nothing_loaded(ctx, monkeypatch):
    from luxe.chat.serverstate import ModelState, ServerState

    monkeypatch.setattr(ctx.slots, "read_server", lambda: ServerState(
        models=(ModelState(id="Champ", loaded=False),)))
    cmd.dispatch("/unload", ctx)
    assert "nothing loaded" in _text(ctx)


class _DrafterAdmin:
    def __init__(self, state, reply=None):
        self.state, self.reply, self.calls = state, reply or {}, []

    def __call__(self, **kw):
        self.kw = kw
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def drafter_state(self, m):
        return self.state

    def set_drafter(self, m, on):
        self.calls.append((m, on))
        return self.reply


@pytest.mark.parametrize("arg,on,calls,says", [
    ("", True, [], "drafter on"),
    ("off", True, [False], "drafter off"),
    ("on", False, [True], "drafter on"),
    ("off", False, [], "drafter off"),       # already off: no reload
])
def test_drafter_shows_and_switches(ctx, monkeypatch, arg, on, calls, says):
    from luxe import modelstore as ms
    fake = _DrafterAdmin(("/d/assistant", on))
    monkeypatch.setattr(ms, "OmlxAdmin", fake)
    ctx.slots._resident = "Champ"
    cmd.dispatch(f"/drafter {arg}".strip(), ctx)
    out = _text(ctx)
    assert [c[1] for c in fake.calls] == calls and says in out
    assert ("every session" in out) == bool(calls)
    assert ctx.slots.resident == ("" if calls else "Champ")


def test_drafter_without_one_and_bad_argument(ctx, monkeypatch):
    from luxe import modelstore as ms
    fake = _DrafterAdmin(None)
    monkeypatch.setattr(ms, "OmlxAdmin", fake)
    cmd.dispatch("/drafter on", ctx)
    assert "no drafter" in _text(ctx) and not fake.calls
    cmd.dispatch("/drafter maybe", ctx)
    assert "Usage: /drafter" in _text(ctx)


def test_drafter_refuses_a_backend_that_is_not_omlx(ctx, monkeypatch):
    from luxe import modelstore as ms
    monkeypatch.setattr(ctx.slots, "is_omlx", lambda: False, raising=False)
    monkeypatch.setattr(ms, "OmlxAdmin", lambda **k: pytest.fail("no admin call"))
    cmd.dispatch("/drafter off", ctx)
    assert "not oMLX" in _text(ctx)


def test_admin_drafter_requests(monkeypatch):
    """Off sends only the switch (the path must survive), and ids are quoted."""
    import httpx
    from luxe import modelstore as ms
    seen = []

    def handle(req):
        seen.append((req.method, req.url.raw_path.decode(), req.content.decode()))
        if req.method == "GET":
            return httpx.Response(200, json={"models": [
                {"id": "org/G", "settings": {"dflash_enabled": True, "dflash_draft_model": "/d"}},
                {"id": "Q", "settings": {}}]})
        return httpx.Response(200, json={"reload_deferred": True})

    a = ms.OmlxAdmin(base_url="http://127.0.0.1:1", api_key="k")
    a._client = httpx.Client(base_url="http://127.0.0.1:1", transport=httpx.MockTransport(handle))
    a._logged_in = True
    assert a.drafter_state("org/G") == ("/d", True)
    assert a.drafter_state("Q") is None and a.drafter_state("gone") is None
    assert a.set_drafter("org/G", False)["reload_deferred"]
    method, path, body = seen[-1]
    assert (method, path) == ("PUT", "/admin/api/models/org%2FG/settings")
    assert __import__("json").loads(body) == {"dflash_enabled": False}


def test_retry_resubmits_the_last_user_message(ctx):
    from luxe.chat.session import ChatTurn

    ctx.session.add_turn(ChatTurn(user="fix the parser", assistant="done"))
    res = cmd.dispatch("/retry", ctx)
    assert res.submit == "fix the parser"
    assert "retrying" in _text(ctx)


def test_retry_with_no_history(ctx):
    res = cmd.dispatch("/retry", ctx)
    assert res.submit == ""
    assert "Nothing to retry" in _text(ctx)


# --- /doctor /diff /export ---------------------------------------------------


def _init_repo(path):
    _git(path, "init", "-q", ".")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "a.py").write_text("one\ntwo\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")


def test_doctor_prints_a_verdict_line(ctx, monkeypatch):
    from luxe.chat import origin as origin_mod

    monkeypatch.setattr(origin_mod, "network_mounts", lambda **k: [])
    cmd.dispatch("/doctor", ctx)
    out = _text(ctx)
    assert "Doctor" in out
    assert "oMLX endpoint" in out and "mode" in out
    # a verdict is always printed, whichever way it went
    assert ("all clear" in out or "caveats" in out or "broken" in out)


def test_diff_reports_no_changes_on_a_clean_tree(ctx):
    _init_repo(Path(ctx._repo))
    cmd.dispatch("/diff", ctx)
    assert "no changes" in _text(ctx)


def test_diff_lists_counts_and_untracked(ctx):
    repo = Path(ctx._repo)
    _init_repo(repo)
    (repo / "a.py").write_text("one\ntwo\nthree\n")
    (repo / "new.py").write_text("x\n")

    cmd.dispatch("/diff", ctx)
    out = _text(ctx)

    assert "a.py" in out and "+1" in out
    assert "new.py" in out and "untracked" in out
    assert "--full" in out                    # hint to see the patch


def test_diff_full_prints_the_patch(ctx):
    repo = Path(ctx._repo)
    _init_repo(repo)
    (repo / "a.py").write_text("one\nCHANGED\n")

    cmd.dispatch("/diff --full", ctx)
    out = _text(ctx)

    assert "+CHANGED" in out and "-two" in out


def test_diff_scopes_to_session_files_when_the_ledger_has_them(ctx, monkeypatch):
    from luxe.state import ledger as ledger_mod

    repo = Path(ctx._repo)
    _init_repo(repo)
    (repo / "a.py").write_text("one\nedited\n")
    (repo / "untouched.py").write_text("noise\n")
    ctx.session.session_id = "sess1"
    monkeypatch.setattr(ledger_mod, "load",
                        lambda sid: ledger_mod.Ledger(files=["a.py"]))

    cmd.dispatch("/diff", ctx)
    out = _text(ctx)

    assert "this session" in out and "a.py" in out
    assert "untouched.py" not in out


def test_diff_without_a_repo(ctx):
    ctx.session.repo_path = ""
    cmd.dispatch("/diff", ctx)
    assert "No repo" in _text(ctx)


def test_export_writes_markdown(ctx):
    from luxe.chat.session import ChatTurn
    from luxe.memory import session as session_store

    meta = session_store.new_session(repo_path=ctx._repo)
    ctx.session.session_id = meta.session_id
    session_store.append_turn(meta.session_id, "user", text="hello there",
                              slot="chat")
    session_store.append_turn(meta.session_id, "assistant", text="hi", steps=1)
    ctx.session.add_turn(ChatTurn(user="hello there", assistant="hi"))

    cmd.dispatch("/export", ctx)
    out = _text(ctx)

    assert "exported" in out
    written = session_store.session_dir(meta.session_id) / "transcript.md"
    assert "hello there" in written.read_text()


def test_export_to_an_explicit_path(ctx, tmp_path):
    from luxe.memory import session as session_store

    meta = session_store.new_session(repo_path=ctx._repo)
    ctx.session.session_id = meta.session_id
    session_store.append_turn(meta.session_id, "user", text="q", slot="chat")
    dest = tmp_path / "sub" / "chat.md"

    cmd.dispatch(f"/export {dest}", ctx)

    assert dest.is_file()
    assert "chat.md" in _text(ctx)      # (console wraps the full path at width)


def test_export_before_a_session_exists(ctx):
    ctx.session.session_id = ""
    cmd.dispatch("/export", ctx)
    assert "Nothing to export" in _text(ctx)


def test_export_reports_an_unwritable_destination(ctx, tmp_path):
    from luxe.memory import session as session_store

    meta = session_store.new_session(repo_path=ctx._repo)
    ctx.session.session_id = meta.session_id
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir")

    cmd.dispatch(f"/export {blocker / 'out.md'}", ctx)

    assert "cannot write export" in _text(ctx)


# --- /project and /index ------------------------------------------------------


def test_project_with_no_args_shows_what_is_attached(ctx):
    ctx.session.project_kind = "none"
    cmd.dispatch("/project", ctx)
    out = _text(ctx)
    assert "no project" in out
    assert "bm25_search" in out and "find_symbol" in out
    assert "/index" in out                      # the escape hatch is offered


def test_project_shows_a_git_session_as_attached(ctx):
    ctx.session.project_kind = "git"
    cmd.dispatch("/project", ctx)
    assert "git repo" in _text(ctx)


def test_project_switch_calls_the_hook_and_repoints_the_session(ctx, tmp_path):
    target = tmp_path / "proj"
    target.mkdir()
    calls: list = []

    def _hook(path):
        calls.append(path)
        return {"root": str(target), "kind": "git", "label": "git repo",
                "files": 42, "symbols": 100, "truncated": "", "used_git": True}

    ctx.on_project = _hook
    cmd.dispatch(f"/project {target}", ctx)

    assert calls == [str(target)]
    assert ctx.session.repo_path == str(target)
    assert ctx.session.project_kind == "git"
    out = _text(ctx)
    assert "42 files" in out and "git-tracked" in out


def test_project_switch_to_a_non_project_says_so(ctx, tmp_path):
    plain = tmp_path / "notes"
    plain.mkdir()
    ctx.on_project = lambda p: {"root": str(plain), "kind": "none",
                                "label": "no project", "files": 0,
                                "symbols": 0, "truncated": "", "used_git": False}

    cmd.dispatch(f"/project {plain}", ctx)

    assert "isn't a project" in _text(ctx)
    assert ctx.session.project_kind == "none"


def test_project_rejects_a_missing_directory(ctx):
    called: list = []
    ctx.on_project = lambda p: called.append(p)
    cmd.dispatch("/project /definitely/not/here", ctx)
    assert "not a directory" in _text(ctx)
    assert called == []


def test_project_reports_a_held_lock_and_stays_put(ctx, tmp_path):
    from luxe.locks import LockHeld

    target = tmp_path / "busy"
    target.mkdir()
    ctx.session.repo_path = "/original"

    from luxe.locks import LockInfo

    def _hook(path):
        raise LockHeld(LockInfo(pid=999, run_id="chat-123", started_at=0.0,
                                repo_path="/busy"), Path("/tmp/x.lock"))

    ctx.on_project = _hook
    cmd.dispatch(f"/project {target}", ctx)

    assert "another luxe run is active" in _text(ctx)
    assert ctx.session.repo_path == "/original"      # unchanged


def test_project_without_a_hook_is_explained(ctx, tmp_path):
    d = tmp_path / "x"
    d.mkdir()
    ctx.on_project = None
    cmd.dispatch(f"/project {d}", ctx)
    assert "can't switch projects" in _text(ctx)


def test_index_builds_here_by_default(ctx):
    calls: list = []

    def _hook(path):
        calls.append(path)
        return {"root": "/here", "kind": "dir", "label": "project (pyproject.toml)",
                "files": 7, "symbols": 12, "truncated": "", "used_git": False}

    ctx.on_project = _hook
    cmd.dispatch("/index", ctx)

    assert calls == [None]                       # None = "resolve where I am"
    assert "7 files" in _text(ctx)


def test_index_reports_truncation(ctx):
    ctx.on_project = lambda p: {"root": "/here", "kind": "dir", "label": "project",
                                "files": 8000, "symbols": 1, "used_git": False,
                                "truncated": "8000-file cap"}
    cmd.dispatch("/index", ctx)
    assert "truncated" in _text(ctx) and "8000-file cap" in _text(ctx)


# --- /clear resets the status line -------------------------------------------


def test_clear_resets_the_turn_status(ctx):
    """Reported 2026-07-30: `ctx N%` and `cache` survived /clear, so a cleared
    session looked full. They describe the conversation that just went away."""
    from luxe.chat.status import StatusState

    st = StatusState(model="Champ", slot="code", num_ctx=32768, has_turn=True,
                     ctx_pressure=0.61, prompt_tokens=20_000, steps=7,
                     wall_s=12.0, tok_per_s=40.0, session_prompt_tokens=9000,
                     session_completion_tokens=800)
    ctx.status = st
    ctx.session.turns.append(__import__("luxe.chat.session", fromlist=["ChatTurn"])
                             .ChatTurn(user="q", assistant="a"))

    cmd.dispatch("/clear", ctx)

    assert ctx.session.turns == []
    assert st.ctx_pressure == 0.0 and st.prompt_tokens == 0
    assert st.steps == 0 and st.has_turn is False
    # The footer's `session tok:` totals describe it too (both front-ends).
    assert st.session_prompt_tokens == st.session_completion_tokens == 0
    # Settings survive — they aren't history.
    assert st.num_ctx == 32768 and st.model == "Champ"


def test_clear_without_a_status_is_fine(ctx):
    ctx.status = None
    cmd.dispatch("/clear", ctx)
    assert "cleared" in _text(ctx)


def test_clear_drops_pending_attachments(ctx):
    ctx.session.attachments.append({"path": "a.py", "content": "x"})
    cmd.dispatch("/clear", ctx)
    assert ctx.session.attachments == []


# --- /theme preview -----------------------------------------------------------


def test_theme_preview_renders_every_palette_and_restores(ctx):
    from luxe.chat import theme as theme_mod

    theme_mod.set_palette("auto")
    try:
        cmd.dispatch("/theme preview", ctx)
        out = _text(ctx)
        for name in theme_mod.list_palettes():
            assert name in out
        assert "read_file" in out            # the sample tool line
        assert "+added" in out               # the sample diff line
        assert theme_mod.active_palette() == "auto"   # preview changes nothing
    finally:
        theme_mod.set_palette(None)
        theme_mod.reset_cache()


def test_theme_switch_shows_a_sample_of_the_new_palette(ctx):
    from luxe.chat import theme as theme_mod

    try:
        cmd.dispatch("/theme mono", ctx)
        out = _text(ctx)
        assert "palette → " in out
        assert "read_file" in out            # immediate visual confirmation
        assert theme_mod.active_palette() == "mono"
    finally:
        theme_mod.set_palette(None)
        theme_mod.reset_cache()


class TestFullCommand:
    """`/full` re-renders the LAST answer with no display cap — the default
    render truncates at 50 lines and `/verbose full` only affects future
    turns, so the hidden tail needs a retroactive expander."""

    def test_full_reshows_last_answer(self, ctx):
        from luxe.chat.session import ChatTurn
        long_answer = "\n".join(f"line {i}" for i in range(120))
        ctx.session.add_turn(ChatTurn(user="q1", assistant="short"))
        ctx.session.add_turn(ChatTurn(user="q2", assistant=long_answer))
        assert cmd.dispatch("/full", ctx).handled
        text = _text(ctx)
        assert "line 0" in text and "line 119" in text
        assert "truncat" not in text.lower()

    def test_full_skips_empty_assistant_turns(self, ctx):
        from luxe.chat.session import ChatTurn
        ctx.session.add_turn(ChatTurn(user="q", assistant="the real answer"))
        ctx.session.add_turn(ChatTurn(user="interrupted", assistant=""))
        assert cmd.dispatch("/full", ctx).handled
        assert "the real answer" in _text(ctx)

    def test_full_with_no_turns(self, ctx):
        assert cmd.dispatch("/full", ctx).handled
        assert "No answer to expand" in _text(ctx)


class TestCommandSurfaceParity:
    """The drift killer. `_build_handlers()` and `_HELP_ROWS` are two
    independent lists; nothing but this test stops a shipped command from
    being invisible in `/help`, or a help row from naming a command that
    doesn't exist."""

    def test_every_handler_is_documented_or_declared_hidden(self):
        handlers = set(cmd._build_handlers())
        documented = {row[0].split()[0] for row in cmd._HELP_ROWS}
        undocumented = sorted(handlers - documented - cmd._HIDDEN_COMMANDS)
        assert undocumented == [], (
            f"commands missing from /help: {undocumented} — add a _HELP_ROWS "
            "row, or declare it in _HIDDEN_COMMANDS if hiding is the intent")

    def test_every_help_row_names_a_real_command(self):
        handlers = set(cmd._build_handlers())
        for name, _args, _desc in cmd._HELP_ROWS:
            assert name.split()[0] in handlers, f"/help lists {name}, which has no handler"

    def test_hidden_allowlist_has_no_stale_entries(self):
        handlers = set(cmd._build_handlers())
        stale = sorted(cmd._HIDDEN_COMMANDS - handlers)
        assert stale == [], f"_HIDDEN_COMMANDS names dead commands: {stale}"


class TestUnknownCommandSuggestion:
    def test_typo_suggests_the_nearest_command(self, ctx):
        cmd.dispatch("/wrte", ctx)
        out = _text(ctx)
        assert "Unknown command /wrte" in out and "/write" in out

    def test_nonsense_still_falls_back_to_help(self, ctx):
        cmd.dispatch("/zzzzqqqq", ctx)
        out = _text(ctx)
        assert "Unknown command" in out and "/help" in out
        assert "Did you mean" not in out


class TestOutageInSession:
    def test_outage_prints_the_card(self, ctx):
        assert cmd.dispatch("/outage", ctx).handled
        out = _text(ctx)
        assert "luxe ready" in out and "OUTAGE" in out


class TestGateHints:
    """Every user-visible refusal names its unlock (chat-only surfaces)."""

    def test_tools_says_mcp_attaches_at_startup_when_none_are_attached(self, ctx):
        assert cmd.dispatch("/tools", ctx).handled
        out = _text(ctx)
        assert "MCP" in out and "--mcp" in out and "STARTUP" in out.upper()

    def test_explicit_model_id_not_in_the_catalog_is_explained(self, ctx, monkeypatch):
        monkeypatch.setattr(type(ctx.slots.backend), "list_models",
                            lambda self: ["Champ", "Other"])
        cmd.dispatch("/model chat NotServed", ctx)
        out = _text(ctx)
        assert "isn't in this endpoint's catalog" in out and "/pull" in out

    def test_hidden_but_served_model_says_hidden_not_unknown(self, ctx, monkeypatch):
        monkeypatch.setattr(type(ctx.slots.backend), "list_models",
                            lambda self: ["Champ", "SecretModel"])
        ctx.slots.cfg.visible_models = ["Champ"]
        cmd.dispatch("/model chat SecretModel", ctx)
        out = _text(ctx)
        assert "visible_models" in out and "using it anyway" in out

    def test_attach_over_total_cap_names_the_way_out(self, ctx, tmp_path):
        big = tmp_path / "big.txt"
        big.write_text("x" * (cmd.ATTACH_MAX_FILE_BYTES))
        # Fill the turn budget, then overflow it.
        for _ in range(cmd.ATTACH_MAX_TOTAL_BYTES // cmd.ATTACH_MAX_FILE_BYTES + 1):
            cmd.dispatch(f"/attach {big}", ctx)
        out = _text(ctx)
        assert "cap reached" in out and "one-shot" in out

    def test_attach_binary_refusal_names_the_alternative(self, ctx, tmp_path):
        blob = tmp_path / "b.bin"
        blob.write_bytes(b"\x00\x01\x02" * 100)
        cmd.dispatch(f"/attach {blob}", ctx)
        out = _text(ctx)
        assert "looks binary" in out and "read_file" in out


class TestSpendCapIsEnforcedBeforeDispatch:
    """The hard cap has to bite BEFORE the request, in the shared turn path.

    Refusing mid-turn would waste money already spent, and refusing in
    `prepare_turn` would persist a user record and open a run for a turn that
    never happened. So `ChatController.run_turn` checks first and returns without touching
    `prepare_turn` at all — which is exactly what these assert.
    """

    def _cfg(self):
        from luxe.config import BackendEntry
        return PipelineConfig(
            models={"monolith": "org/cloud"},
            roles={"monolith": RoleConfig(model_key="monolith")},
            backends={"openrouter": BackendEntry(
                base_url="https://openrouter.ai/api", engine="openrouter",
                budget_usd=0.10, default=True)},
        )

    def _run(self, cfg, session, monkeypatch):
        from luxe.chat import controller as controller_mod
        from luxe.chat import repl as repl_mod

        out = io.StringIO()
        console = Console(file=out, force_terminal=False, width=120)
        slots = slots_mod.SlotManager(cfg)
        called: list = []
        monkeypatch.setattr(
            controller_mod, "prepare_turn",
            lambda *a, **k: called.append(1) or (_ for _ in ()).throw(
                AssertionError("prepare_turn ran past the cap")))
        ctl = controller_mod.ChatController(cfg, session=session, slots=slots,
                                            infer=lambda m: "review")
        outcome = ctl.run_turn("hello", repl_mod.LineSink(ctl, console))
        return outcome, out.getvalue(), called

    def test_a_session_at_the_cap_is_refused_and_never_dispatches(
            self, monkeypatch):
        cfg = self._cfg()
        session = ChatSession(session_cost_usd=0.10)
        outcome, text, called = self._run(cfg, session, monkeypatch)
        assert called == []
        assert outcome.crashed is True
        assert "spend cap reached" in text
        assert "/usage budget" in text

    def test_a_session_under_the_cap_proceeds_to_dispatch(self, monkeypatch):
        """The control — without it this suite would pass on a broken check
        that refused everything."""
        cfg = self._cfg()
        session = ChatSession(session_cost_usd=0.05)
        with pytest.raises(AssertionError, match="past the cap"):
            self._run(cfg, session, monkeypatch)

    def test_raising_the_cap_unblocks_the_next_turn(self, monkeypatch):
        cfg = self._cfg()
        session = ChatSession(session_cost_usd=0.10)
        session.budget_override_usd = 1.0
        with pytest.raises(AssertionError, match="past the cap"):
            self._run(cfg, session, monkeypatch)

    def test_a_local_backend_is_never_capped(self, monkeypatch):
        cfg = PipelineConfig(
            models={"monolith": "Champ"},
            roles={"monolith": RoleConfig(model_key="monolith")},
        )
        session = ChatSession(session_cost_usd=999.0)
        with pytest.raises(AssertionError, match="past the cap"):
            self._run(cfg, session, monkeypatch)


def test_usage_is_registered_and_listed_in_help(ctx):
    """The `/help` audit invariant: a command absent from the table is
    invisible, and the suite asserts handlers ≡ help rows ∪ hidden."""
    cmd.dispatch("/help", ctx)
    assert "/usage" in _text(ctx)


class TestCtxAbsoluteSizes:
    """`/ctx` takes a raw token count on ANY backend (2026-08-17).

    Ladder sizes win over the decimal parser; the pre-2026-12-19 names still
    resolve for old wrapper scripts.
    """

    def test_a_plain_token_count_is_accepted(self, tmp_path, monkeypatch):
        c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=131072)
        cmd.dispatch("/ctx 65536", c)
        assert c.session.num_ctx_override == 65536
        assert "clamped" not in c._out.getvalue()

    def test_k_and_m_suffixes_are_decimal_and_case_insensitive(self):
        from luxe.chat.session import parse_ctx_size
        assert parse_ctx_size("500k") == 500_000
        assert parse_ctx_size("1M") == 1_000_000
        assert parse_ctx_size(" 32768 ") == 32768
        assert parse_ctx_size("1.5k") == 1500

    def test_non_sizes_are_rejected(self):
        from luxe.chat.session import parse_ctx_size
        for junk in ("", "  ", "humongous", "-5", "0", "1g", "k", "12kk"):
            assert parse_ctx_size(junk) is None, junk

    def test_an_old_name_still_resolves(self, tmp_path, monkeypatch):
        c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=131072)
        cmd.dispatch("/ctx large", c)
        assert c.session.num_ctx_override == 65536

    def test_an_absolute_size_over_the_ceiling_still_clamps(
            self, tmp_path, monkeypatch):
        c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=8192)
        cmd.dispatch("/ctx 1m", c)
        assert c.session.num_ctx_override == 1_048_576
        assert "clamped to 8192" in c._out.getvalue()

    def test_ladder_sizes_are_binary_and_fit_decimal_ceilings(self):
        from luxe.chat.session import CTX_TIERS, ctx_step_fits, resolve_ctx
        for name, n in CTX_TIERS.items():
            assert resolve_ctx(name) == resolve_ctx(name.lower()) == n
        assert resolve_ctx("500k") == 500_000 and resolve_ctx("big") is None
        assert ctx_step_fits(CTX_TIERS["1M"], 1_000_000)
        assert not ctx_step_fits(CTX_TIERS["256K"], 200_000)

    def test_the_picker_sets_or_keeps(self, tmp_path, monkeypatch):
        c = _ctx_with_ceiling(tmp_path, monkeypatch, num_ctx_max=131072)
        seen = []
        c.pick_ctx = lambda *a: (seen.append(a), "64K")[1]
        cmd.dispatch("/ctx", c)
        assert seen == [(32768, 131072)]
        assert c.session.num_ctx_override == 65536
        c.pick_ctx = lambda *a: ""
        cmd.dispatch("/ctx", c)
        assert c.session.num_ctx_override == 65536

    def test_the_unknown_size_message_names_both_forms(self, ctx):
        cmd.dispatch("/ctx humongous", ctx)
        out = _text(ctx)
        assert "Unknown size" in out
        assert "500k" in out or "65536" in out

    def test_a_local_help_line_still_talks_about_ram(self, ctx):
        cmd.dispatch("/ctx", ctx)
        assert "KV-cache" in _text(ctx)
