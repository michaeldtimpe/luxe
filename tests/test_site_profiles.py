"""Profiles in the public config, machines in the private site file.

`configs/chat.yaml` declares `profiles:` (what a class of machine runs);
`~/.luxe/site.yaml` says which machine has which profile and adds private
backends. Only the chat loader (`luxe.cli._common._chat_cfg`) reads the site
file; benchmark/maintain never do.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from luxe import cli
from luxe import config as config_mod
from luxe.config import HostManifest, PipelineConfig, load_config

REPO = Path(__file__).resolve().parents[1]

CONFIG = """\
omlx_base_url: "http://127.0.0.1:8000"
backends:
  local: {base_url: "http://127.0.0.1:8000", default: true}
profiles:
  big: {main: Big-M, fallback: Big-F}
  mid: {main: Mid-M, fallback: Mid-F, code_main: Mid-C}
models: {monolith: Champ}
roles:
  monolith: {model_key: monolith}
"""

LEGACY = CONFIG.replace("profiles:\n  big:", "hosts:\n  smallhost:").replace(
    "  mid: {main: Mid-M, fallback: Mid-F, code_main: Mid-C}\n", "")

SITE = """\
hosts:
  bighost: big
  midhost: mid
backends:
  remote1:
    base_url: "http://bighost:8000"
    api_key_env: OMLX_API_KEY_REMOTE1
    timeout_s: 2400
    stall_timeout_s: 2400
"""


@pytest.fixture
def site_path():
    p = Path.home() / ".luxe" / "site.yaml"      # conftest gives a tmp HOME
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


@pytest.fixture
def chat_config(tmp_path, monkeypatch):
    """`$LUXE_CONFIG` at a small config; returns a writer to swap its text."""
    p = tmp_path / "chat.yaml"
    p.write_text(CONFIG)
    monkeypatch.setenv("LUXE_CONFIG", str(p))
    return p


@pytest.fixture
def on_host(monkeypatch):
    def _set(name: str) -> None:
        monkeypatch.setattr(config_mod, "short_hostname", lambda: name)
    _set("bighost")
    return _set


def _cfg():
    return cli._chat_cfg()


def _run(*args):
    return CliRunner().invoke(cli.main, list(args))


# --- resolution ---------------------------------------------------------------


class TestResolution:
    def test_a_mapped_host_gets_its_profile(self, chat_config, site_path, on_host):
        site_path.write_text(SITE)
        cfg = _cfg()
        assert cfg.host_manifest().main == "Big-M"
        assert cfg.host_manifest("MidHost.local").main == "Mid-M"
        assert cfg.model_for_slot("chat") == "Big-M"

    def test_no_site_file_is_no_entry(self, chat_config, on_host):
        cfg = _cfg()
        assert cfg.host_manifest() is None
        assert cfg.model_for_slot("chat") == "Champ"

    def test_an_explicit_config_gets_the_site_file_too(
            self, tmp_path, site_path, on_host):
        p = tmp_path / "other.yaml"
        p.write_text(CONFIG)
        site_path.write_text(SITE)
        assert cli._chat_cfg(str(p)).host_manifest().main == "Big-M"

    def test_an_unknown_profile_is_a_loud_error(self, chat_config, site_path, on_host):
        site_path.write_text("hosts: {bighost: huge}\n")
        res = _run("ready")
        assert res.exit_code == 2, res.output
        out = " ".join(res.output.split())
        assert "site.yaml" in out and "huge" in out and "big, mid" in out
        assert "Traceback" not in out

    def test_a_config_without_profiles_ignores_the_mapping(
            self, chat_config, site_path, on_host):
        """chat_bare.yaml and the dense configs declare no profiles: the
        mapping has nothing to name there, and they must keep starting."""
        chat_config.write_text(re.sub(r"profiles:\n(  \w+: \{main.*\n)+", "", CONFIG))
        site_path.write_text(SITE)
        cfg = _cfg()
        assert cfg.profiles == {} and cfg.host_manifest() is None
        assert "remote1" in cfg.backend_entries()

    def test_legacy_hosts_still_resolve(self, chat_config, on_host):
        chat_config.write_text(LEGACY)
        on_host("smallhost")
        cfg = _cfg()
        assert cfg.host_manifest().main == "Big-M"
        assert cfg.host_manifest("other") is None

    def test_the_site_mapping_outranks_a_legacy_entry(
            self, chat_config, site_path, on_host):
        chat_config.write_text(CONFIG + "hosts: {bighost: {main: Old}}\n")
        assert _cfg().host_manifest().main == "Old"
        site_path.write_text(SITE)
        assert _cfg().host_manifest().main == "Big-M"

    def test_code_posture_covers_profiles(self, chat_config, site_path, on_host):
        on_host("midhost")
        site_path.write_text(SITE)
        cfg = _cfg()
        cfg.apply_code_posture()
        m = cfg.host_manifest()
        assert (m.main, m.fallback) == ("Mid-C", "Mid-M")
        assert cfg.host_manifest("bighost").main == "Big-M"

    def test_public_yaml_cannot_carry_the_mapping(self, chat_config, on_host):
        chat_config.write_text(CONFIG + "site_hosts: {bighost: big}\n"
                               "_site_hosts: {bighost: big}\n")
        assert _cfg().host_manifest() is None


# --- backends -------------------------------------------------------------------


class TestSiteBackends:
    def test_added_to_the_public_ones(self, chat_config, site_path):
        site_path.write_text(SITE)
        cfg = _cfg()
        assert list(cfg.backend_entries()) == ["local", "remote1"]
        entry = cfg.backend_entry("remote1")
        assert entry.api_key_env == "OMLX_API_KEY_REMOTE1"
        assert (entry.timeout_s, entry.stall_timeout_s) == (2400, 2400)
        assert entry.is_shared()
        assert cfg.default_backend_name() == "local"

    def test_the_site_entry_wins_a_clash_and_says_so(
            self, chat_config, site_path, caplog):
        site_path.write_text(
            'backends: {local: {base_url: "http://127.0.0.1:9999"}}\n')
        with caplog.at_level(logging.DEBUG, logger="luxe"):
            cfg = _cfg()
        assert cfg.backend_entry("local").base_url == "http://127.0.0.1:9999"
        assert cfg.default_backend_name() == "local"
        assert any("local" in r.getMessage() and "site" in r.getMessage()
                   for r in caplog.records)

    def test_a_site_default_takes_over(self, chat_config, site_path):
        site_path.write_text(SITE + "    default: true\n")
        assert _cfg().default_backend_name() == "remote1"

    def test_a_synthesized_local_entry_survives(self, chat_config, site_path):
        """No public `backends:` = one entry from omlx_base_url; adding a site
        backend must not make that one disappear."""
        chat_config.write_text(re.sub(r"backends:\n  local:.*\n", "", CONFIG))
        site_path.write_text(SITE)
        assert list(_cfg().backend_entries()) == ["local", "remote1"]


# --- a malformed file -------------------------------------------------------------


@pytest.mark.parametrize("text, says", [
    ("hosts: [unclosed\n", "YAML"),
    ("- a\n- b\n", "mapping"),
    ("hosts: big\n", "hosts"),
    ("hosts: {bighost: [big]}\n", "bighost"),
    ("host: {bighost: big}\n", "'host'"),
    ("hosts: {bighost: big, BigHost.local: mid}\n", "bighost"),
    ("backends: {remote1: {timeout_s: 5}}\n", "base_url"),
    ('backends: {remote1: {base_url: "bighost:8000"}}\n', "http"),
    ('backends: {remote1: {base_url: "http://bighost:8000", timeout_s: soon}}\n',
     "timeout_s"),
])
def test_a_malformed_site_file_is_named_with_the_problem(
        chat_config, site_path, on_host, text, says):
    site_path.write_text(text)
    for command in (["ready"], ["pull", "Some-Model", "--remove"]):
        res = _run(*command)
        out = " ".join(res.output.split())
        assert res.exit_code == 2, out
        assert "site.yaml" in out and says in out
        assert isinstance(res.exception, SystemExit)      # not a traceback


@pytest.mark.parametrize("field", ["api_key", "api_key_env"])
def test_a_key_value_in_the_site_file_is_refused_and_not_echoed(
        chat_config, site_path, on_host, field):
    site_path.write_text(
        f'backends: {{r: {{base_url: "http://bighost:8000", {field}: sk-made-up-1}}}}\n')
    res = _run("ready")
    assert res.exit_code == 2 and field in res.output
    assert "sk-made-up-1" not in res.output


def test_an_empty_site_file_is_fine(chat_config, site_path):
    site_path.write_text("# nothing yet\n")
    assert list(_cfg().backend_entries()) == ["local"]


# --- unmapped is loud -----------------------------------------------------------


def _manifest_line(cfg, tmp_path, monkeypatch):
    from luxe.chat import doctor

    monkeypatch.setattr(doctor, "_fetch_catalog", lambda b: [])
    monkeypatch.setattr(doctor, "_update_check", lambda doc: None)
    monkeypatch.setattr(doctor, "_memory_check", lambda *a: None)   # no server here
    monkeypatch.setattr(doctor, "_idle_check", lambda *a: None)
    doc = cli.build_ready_doctor(cfg, str(tmp_path))
    return ([c for c in doc.checks if c.name == "host manifest"],
            [c for c in doc.checks if "hosts:" in c.detail and "deprecated" in c.detail])


class TestUnmapped:
    def test_ready_fails_with_the_command_to_run(
            self, chat_config, on_host, tmp_path, monkeypatch):
        (line,), _ = _manifest_line(_cfg(), tmp_path, monkeypatch)
        assert line.state == "fail" and "bighost" in line.detail
        assert "`luxe site profile big`" in line.fix
        assert "`luxe site profile mid`" in line.fix

    def test_a_remote_backend_names_the_file_to_edit(
            self, chat_config, site_path, on_host, tmp_path, monkeypatch):
        """`luxe site profile` sets THIS host's profile, so it is not the fix
        for another one."""
        site_path.write_text(SITE.replace("  bighost: big\n", ""))
        on_host("midhost")
        cfg = _cfg()
        cli._select_backend(cfg, "remote1")
        (line,), _ = _manifest_line(cfg, tmp_path, monkeypatch)
        assert line.state == "fail" and "bighost" in line.detail
        assert "site.yaml" in line.fix and "luxe site profile" not in line.fix

    def test_mapped_is_ok(self, chat_config, site_path, on_host, tmp_path, monkeypatch):
        site_path.write_text(SITE)
        (line,), deprecated = _manifest_line(_cfg(), tmp_path, monkeypatch)
        assert line.state == "ok" and "Big-M" in line.detail
        assert deprecated == []

    def test_legacy_gets_one_deprecation_line_never_a_fail(
            self, chat_config, on_host, tmp_path, monkeypatch):
        chat_config.write_text(LEGACY)
        on_host("smallhost")
        (line,), deprecated = _manifest_line(_cfg(), tmp_path, monkeypatch)
        assert line.state == "ok"
        assert len(deprecated) == 1 and deprecated[0].state in ("ok", "warn")

    def test_session_start_says_so_once(self, chat_config, site_path, on_host, caplog):
        from luxe.chat import controller

        def start():
            ctl = controller.ChatController.build(
                _cfg(), "", frozenset(), on_status=lambda m: None)
            caplog.clear()
            with caplog.at_level(logging.DEBUG, logger="luxe"):
                ctl.start()
            try:
                return (controller.profile_notice_markup(ctl.slots),
                        [r.getMessage() for r in caplog.records
                         if "no profile" in r.getMessage()])
            finally:
                from luxe.chat import debuglog
                debuglog.uninstall(ctl.dbglog)

        notice, logged = start()
        assert "bighost" in notice and "luxe site profile big" in notice
        assert "Champ" in notice                      # what it runs instead
        assert len(logged) == 1
        site_path.write_text(SITE)
        assert start() == ("", [])

    def test_both_front_ends_print_the_notice(self):
        for name in ("repl.py", "tui.py"):
            text = (REPO / "src" / "luxe" / "chat" / name).read_text()
            assert text.count("profile_notice_markup(") == 1, name


class TestRemoteEndpoint:
    def test_drill_model_comes_through_the_mapping(
            self, chat_config, site_path, on_host):
        from luxe.chat import smoke

        on_host("midhost")
        site_path.write_text(SITE)
        _, model = smoke._resolve_drill_backend(_cfg(), "remote1", None)
        assert model == "Big-M"

    def test_smoke_fails_loudly_when_the_remote_host_is_unmapped(
            self, chat_config, site_path, on_host):
        from luxe.chat import smoke

        on_host("midhost")
        site_path.write_text(SITE.replace("  bighost: big\n", ""))
        report = smoke.run_smoke(_cfg(), backend_name="remote1")
        assert report.failed and len(report.steps) == 1
        assert "bighost" in report.steps[0].detail
        assert "site.yaml" in report.steps[0].detail


# --- the benchmark path never reads it --------------------------------------------


class TestBenchmarkPath:
    def test_the_plain_loader_ignores_a_site_file(self, site_path, monkeypatch):
        """A site file that raises if anything opens it."""
        configs = sorted((REPO / "configs").glob("*.yaml"))
        configs = [c for c in configs if c.name not in ("mcp.yaml", "pr.yaml")]
        before = {c: load_config(c).model_dump() for c in configs}
        site_path.write_text("hosts: [unclosed\n")
        real_open = Path.read_text

        def guarded(self, *a, **k):
            assert self.name != "site.yaml", "the benchmark loader read the site file"
            return real_open(self, *a, **k)

        monkeypatch.setattr(Path, "read_text", guarded)
        assert load_config().model_dump() == before[REPO / "configs" / "single_64gb.yaml"]
        for c, want in before.items():
            assert load_config(c).model_dump() == want

    def test_only_the_chat_loader_and_the_site_command_read_it(self):
        readers = set()
        for root, _dirs, files in os.walk(REPO / "src" / "luxe"):
            for name in files:
                if not name.endswith(".py") or name == "sitefile.py":
                    continue
                p = Path(root) / name
                if re.search(r"(from|import) luxe\.sitefile|from luxe import .*sitefile",
                             p.read_text()):
                    readers.add(str(p.relative_to(REPO / "src" / "luxe")))
        assert readers == {"cli/_common.py", "cli/site.py"}

    def test_maintain_does_not_import_the_site_module(self):
        import subprocess
        import sys

        code = ("import sys, luxe.maintain, luxe.config, luxe.agents.single; "
                "sys.exit('luxe.sitefile' in sys.modules)")
        env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
        assert subprocess.run([sys.executable, "-c", code], env=env,
                              timeout=60).returncode == 0


# --- `luxe site` --------------------------------------------------------------------


class TestSiteCommand:
    def test_show(self, chat_config, site_path, on_host, monkeypatch):
        monkeypatch.setenv("OMLX_API_KEY_REMOTE1", "made-up-value")
        site_path.write_text(SITE)
        res = _run("site")
        assert res.exit_code == 0, res.output
        for want in (str(site_path), "bighost", "big", "remote1",
                     "http://bighost:8000", "OMLX_API_KEY_REMOTE1"):
            assert want in res.output, want
        assert "made-up-value" not in res.output

    def test_show_without_a_file(self, chat_config, site_path, on_host):
        res = _run("site")
        assert res.exit_code == 0
        assert str(site_path) in res.output and "luxe site profile" in res.output
        assert not site_path.exists()

    def test_profile_creates_the_file(self, chat_config, site_path, on_host):
        res = _run("site", "profile", "big")
        assert res.exit_code == 0, res.output
        assert yaml.safe_load(site_path.read_text()) == {"hosts": {"bighost": "big"}}
        assert _cfg().host_manifest().main == "Big-M"

    def test_profile_preserves_everything_else(self, chat_config, site_path, on_host):
        site_path.write_text(SITE)
        assert _run("site", "profile", "mid").exit_code == 0
        want = yaml.safe_load(SITE)
        want["hosts"]["bighost"] = "mid"
        assert yaml.safe_load(site_path.read_text()) == want

    def test_profile_replaces_a_differently_spelled_key(
            self, chat_config, site_path, on_host):
        site_path.write_text("hosts: {BigHost.local: mid}\n")
        assert _run("site", "profile", "big").exit_code == 0
        assert yaml.safe_load(site_path.read_text()) == {"hosts": {"bighost": "big"}}

    def test_an_unknown_profile_is_refused(self, chat_config, site_path, on_host):
        res = _run("site", "profile", "huge")
        assert res.exit_code == 2
        assert "big, mid" in res.output and not site_path.exists()

    def test_a_bad_mapping_can_be_repaired(self, chat_config, site_path, on_host):
        site_path.write_text("hosts: {bighost: huge}\n")
        assert "huge" in _run("site").output
        assert _run("site", "profile", "big").exit_code == 0
        assert _cfg().host_manifest().main == "Big-M"

    def test_a_malformed_file_is_never_overwritten(self, chat_config, site_path, on_host):
        site_path.write_text("hosts: [unclosed\n")
        for args in (["profile", "big"], ["backend", "r", "--url", "http://h:1"], []):
            res = _run("site", *args)
            assert res.exit_code == 2 and "site.yaml" in " ".join(res.output.split())
        assert site_path.read_text() == "hosts: [unclosed\n"

    def test_backend_adds_then_replaces(self, chat_config, site_path, on_host):
        res = _run("site", "backend", "remote1", "--url", "http://bighost:8000",
                   "--api-key-env", "OMLX_API_KEY_REMOTE1",
                   "--timeout-s", "2400", "--stall-timeout-s", "2400")
        assert res.exit_code == 0, res.output
        assert yaml.safe_load(site_path.read_text()) == {
            "backends": yaml.safe_load(SITE)["backends"]}
        assert _run("site", "profile", "big").exit_code == 0
        assert _run("site", "backend", "remote1", "--url",
                    "http://midhost:8000").exit_code == 0
        doc = yaml.safe_load(site_path.read_text())
        assert doc == {"hosts": {"bighost": "big"},
                       "backends": {"remote1": {"base_url": "http://midhost:8000"}}}

    @pytest.mark.parametrize("args", [
        ["--url", "bighost:8000"],
        ["--url", "http://bighost:8000", "--api-key-env", "sk-made-up-1"],
        ["--url", "http://bighost:8000", "--timeout-s", "0"],
    ])
    def test_a_bad_backend_is_refused(self, chat_config, site_path, on_host, args):
        res = _run("site", "backend", "remote1", *args)
        assert res.exit_code == 2 and not site_path.exists()
        assert "sk-made-up-1" not in res.output

    def test_the_write_is_atomic(self, chat_config, site_path, on_host, monkeypatch):
        site_path.write_text(SITE)

        def boom(src, dst):
            raise OSError("disk went away")

        monkeypatch.setattr("luxe.sitefile.os.replace", boom)
        res = _run("site", "profile", "mid")
        # the console wraps at its width, and the path length differs per machine
        assert res.exit_code == 2 and "disk went away" in " ".join(res.output.split())
        assert site_path.read_text() == SITE
        assert [p.name for p in site_path.parent.iterdir()
                if "site" in p.name] == ["site.yaml"]

    def test_a_symlinked_file_stays_a_symlink(
            self, chat_config, site_path, on_host, tmp_path):
        real = tmp_path / "dotfiles-site.yaml"
        real.write_text(SITE)
        site_path.symlink_to(real)
        assert _run("site", "profile", "mid").exit_code == 0
        assert site_path.is_symlink()
        assert yaml.safe_load(real.read_text())["hosts"]["bighost"] == "mid"


# --- the shipped config -----------------------------------------------------------


def test_the_shipped_config_names_roles_not_machines():
    raw = yaml.safe_load((REPO / "configs" / "chat.yaml").read_text())
    assert set(raw["profiles"]) == {"big", "mid"} and "hosts" not in raw
    assert set(raw["backends"]) == {"local", "openrouter"}


def test_a_profile_is_a_host_manifest():
    cfg = PipelineConfig(profiles={"big": HostManifest(main="A")})
    assert cfg.host_manifest("anything") is None
