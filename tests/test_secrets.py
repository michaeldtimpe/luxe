"""Tests for luxe.secrets — API-key resolution that doesn't depend on shell
hygiene (env → ~/.luxe/secrets.env → keychain). The 2026-07-30 remote 401."""

from __future__ import annotations

import pytest

import luxe.secrets as secrets


def _no_keychain(monkeypatch):
    monkeypatch.setattr(secrets, "_from_keychain", lambda name: "")


def test_env_wins(monkeypatch, tmp_path):
    _no_keychain(monkeypatch)
    f = tmp_path / "secrets.env"
    f.write_text("OMLX_API_KEY=from-file\n")
    monkeypatch.setattr(secrets, "SECRETS_PATH", f)
    monkeypatch.setenv("OMLX_API_KEY", "from-env")
    assert secrets.resolve_api_key() == "from-env"


def test_file_fallback_parses_plain_export_and_quoted(monkeypatch, tmp_path):
    """secrets.env has NO export lines in the wild — a bare `source` leaves
    the env empty, which is exactly why luxe reads the file itself. All the
    common line shapes must parse."""
    _no_keychain(monkeypatch)
    f = tmp_path / "secrets.env"
    f.write_text(
        "# oMLX keys\n"
        "\n"
        "OMLX_API_KEY=omlx-plain\n"
        "export OMLX_API_KEY_REMOTE1=\"omlx-remote1-quoted\"\n"
        "OTHER='single'\n"
    )
    monkeypatch.setattr(secrets, "SECRETS_PATH", f)
    monkeypatch.delenv("OMLX_API_KEY", raising=False)
    monkeypatch.delenv("OMLX_API_KEY_REMOTE1", raising=False)
    assert secrets.resolve_api_key("OMLX_API_KEY") == "omlx-plain"
    assert secrets.resolve_api_key("OMLX_API_KEY_REMOTE1") == "omlx-remote1-quoted"
    assert secrets.resolve_api_key("OTHER") == "single"


def test_missing_file_and_key_degrade_to_empty(monkeypatch, tmp_path):
    _no_keychain(monkeypatch)
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    monkeypatch.delenv("NOPE_KEY", raising=False)
    assert secrets.resolve_api_key("NOPE_KEY") == ""


def test_keychain_is_last_resort(monkeypatch, tmp_path):
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    monkeypatch.delenv("OMLX_API_KEY", raising=False)
    monkeypatch.setattr(secrets, "_from_keychain",
                        lambda name: "kc-" + name)
    assert secrets.resolve_api_key() == "kc-OMLX_API_KEY"


def test_slot_manager_resolves_entry_key_via_secrets(monkeypatch, tmp_path):
    """SlotManager._build_backend must reach keys a shell never exported."""
    from luxe.chat import slots as slots_mod
    from luxe.config import BackendEntry, PipelineConfig, RoleConfig

    f = tmp_path / "secrets.env"
    f.write_text("OMLX_API_KEY_REMOTE1=tailnet-key\n")
    monkeypatch.setattr(secrets, "SECRETS_PATH", f)
    monkeypatch.delenv("OMLX_API_KEY_REMOTE1", raising=False)
    _no_keychain(monkeypatch)

    seen = {}

    class _B:
        def __init__(self, base_url="", model="", timeout_s=0.0, api_key=""):
            seen["api_key"] = api_key
            self.base_url, self.model = base_url, model

    monkeypatch.setattr(slots_mod, "Backend", _B)
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        backends={"remote1": BackendEntry(base_url="http://bighost:8000",
                                     api_key_env="OMLX_API_KEY_REMOTE1",
                                     default=True)},
    )
    slots_mod.SlotManager(cfg)
    assert seen["api_key"] == "tailnet-key"


@pytest.mark.host_probes  # the real _from_keychain (subprocess faked)
def test_keychain_is_asked_once_per_process_per_name(monkeypatch, tmp_path):
    """Every chat-side Backend construction resolves its key; a miss in env
    + secrets.env spawned `security` EVERY time (≤3s each). Cache per name —
    misses included (a keyless host paid it on every call)."""
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    monkeypatch.delenv("CACHE_PROBE_KEY", raising=False)
    monkeypatch.setattr(secrets, "_KEYCHAIN_CACHE", {})
    calls = []

    class _R:
        returncode, stdout = 44, ""

    def _run(argv, **kw):
        calls.append(argv)
        return _R()
    monkeypatch.setattr(secrets.subprocess, "run", _run)
    for _ in range(3):
        assert secrets.resolve_api_key("CACHE_PROBE_KEY") == ""
    assert len(calls) == 1
    # env still wins, live (not cached behind the keychain answer)
    monkeypatch.setenv("CACHE_PROBE_KEY", "late")
    assert secrets.resolve_api_key("CACHE_PROBE_KEY") == "late"


@pytest.mark.host_probes  # the real _from_keychain (subprocess faked)
def test_a_locked_keychain_is_not_cached(monkeypatch, tmp_path):
    """Only exit 44 ("item not found") is a definitive miss. A locked
    keychain (e.g. exit 36) is transient — the next call must ask again,
    and a key found then is returned (and cached)."""
    monkeypatch.setattr(secrets, "SECRETS_PATH", tmp_path / "absent.env")
    monkeypatch.delenv("LOCKED_PROBE_KEY", raising=False)
    monkeypatch.setattr(secrets, "_KEYCHAIN_CACHE", {})
    answers = [(36, ""), (0, "unlocked-key\n")]
    calls = []

    def _run(argv, **kw):
        calls.append(argv)
        rc, out = answers.pop(0)
        return type("R", (), {"returncode": rc, "stdout": out})()
    monkeypatch.setattr(secrets.subprocess, "run", _run)
    assert secrets.resolve_api_key("LOCKED_PROBE_KEY") == ""
    assert secrets.resolve_api_key("LOCKED_PROBE_KEY") == "unlocked-key"
    assert secrets.resolve_api_key("LOCKED_PROBE_KEY") == "unlocked-key"
    assert len(calls) == 2
