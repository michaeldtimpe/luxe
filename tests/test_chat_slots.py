"""Tests for the chat SlotManager — default champion → zero swaps; distinct
slot models swap exactly once and don't thrash on consecutive same-slot turns."""

from __future__ import annotations

import pytest

from luxe.chat import slots as slots_mod
from luxe.chat.serverstate import ModelState, ServerState
from luxe.config import ChatSlots, PipelineConfig, RoleConfig, SlotConfig


class FakeBackend:
    def __init__(self, base_url="", model="", timeout_s=600.0, api_key=""):
        self.base_url = base_url
        self.model = model
        self.timeout_s = timeout_s
        self.api_key = api_key
        self.unload_calls: list = []
        self.thermal_calls: list = []

    def unload_all_loaded(self, *, except_for=None):
        self.unload_calls.append(except_for)
        return {}

    def thermal_guard(self, target_model, settle_s=2.0, max_wait_s=30.0):
        self.thermal_calls.append(target_model)
        return True


def _quiet_server(sm, *loaded):
    """A server holding `loaded`, all long idle; returns what gets unloaded."""
    resident, unloaded = list(loaded), []

    def unload_model(model_id):
        resident.remove(model_id)
        unloaded.append(model_id)
        return True

    sm.backend.unload_model = unload_model
    sm.read_server = lambda: ServerState(
        models=tuple(ModelState(id=m, loaded=m in resident, last_access=0.0)
                     for m in loaded),
        active_requests=0, waiting_requests=0, server_time=1000.0)
    return unloaded


@pytest.fixture(autouse=True)
def fake_backend(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", FakeBackend)


def _champion_cfg() -> PipelineConfig:
    return PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
    )


def _fanout_cfg() -> PipelineConfig:
    return PipelineConfig(
        models={"monolith": "Champ", "coder": "Coder"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        slots=ChatSlots(code=SlotConfig(model_key="coder")),
    )


def test_default_champion_never_swaps():
    sm = slots_mod.SlotManager(_champion_cfg())
    for slot in ("chat", "plan", "code", "chat", "code"):
        b = sm.backend_for(slot)
        assert b.model == "Champ"
    assert sm.stats.count == 0
    assert sm.resident == "Champ"


def test_distinct_code_model_swaps_once():
    sm = slots_mod.SlotManager(_fanout_cfg())
    unloaded = _quiet_server(sm, "Champ", "Stray")
    assert sm.resident == "Champ"  # chat-slot model resident at start
    sm.backend_for("chat")
    assert sm.stats.count == 0  # no swap for the resident model

    sm.backend_for("code")  # → Coder, one swap
    assert sm.stats.count == 1
    assert sm.resident == "Coder"
    assert sm.backend.thermal_calls == ["Coder"]
    # First use evicts everything quiet except Champ, then the swap evicts
    # Champ (2026-07-30 policy); each through `release_model`.
    assert unloaded == ["Stray", "Champ"]
    assert sm.backend.unload_calls == []


def test_consecutive_code_turns_do_not_rethrash():
    sm = slots_mod.SlotManager(_fanout_cfg())
    sm.backend_for("code")
    sm.backend_for("code")
    sm.backend_for("code")
    assert sm.stats.count == 1  # only the first triggered a swap


def test_switching_back_to_chat_swaps_again():
    sm = slots_mod.SlotManager(_fanout_cfg())
    sm.backend_for("code")   # swap 1 → Coder
    sm.backend_for("chat")   # swap 2 → Champ
    assert sm.stats.count == 2
    assert sm.resident == "Champ"


def test_override_repoints_slot():
    sm = slots_mod.SlotManager(_champion_cfg())
    sm.cfg.models["other"] = "Other-Model"
    sm.set_override("plan", "Other-Model")
    assert sm.model_for("plan") == "Other-Model"
    sm.backend_for("plan")
    assert sm.stats.count == 1
    assert sm.resident == "Other-Model"


def test_unknown_slot_raises():
    sm = slots_mod.SlotManager(_champion_cfg())
    with pytest.raises(KeyError):
        sm.model_for("planner")


# --- auto-degrade (host-manifest fallback) ----------------------------------


class ManifestBackend(FakeBackend):
    """FakeBackend with a catalog + health, for the degrade paths."""

    served: list[str] = ["Main-M", "Fb-M"]
    healthy = True
    guard_ok = True

    def list_models(self):
        return list(self.served)

    def health(self):
        return self.healthy

    def thermal_guard(self, target_model, settle_s=2.0, max_wait_s=30.0):
        self.thermal_calls.append(target_model)
        return self.guard_ok


def _manifest_cfg(monkeypatch) -> PipelineConfig:
    import luxe.config as config_mod

    from luxe.config import HostManifest

    monkeypatch.setattr(config_mod, "short_hostname", lambda: "here")
    return PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        hosts={"here": HostManifest(main="Main-M", fallback="Fb-M")},
    )


def test_manifest_main_drives_slots_and_no_degrade_when_served(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    sm = slots_mod.SlotManager(_manifest_cfg(monkeypatch))
    assert sm.resident == "Main-M"
    b = sm.backend_for("chat")
    assert b.model == "Main-M"
    assert sm.degraded_from is None


def test_catalog_miss_degrades_loudly(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Fb-M"]          # main vanished from the catalog
    notices: list[str] = []
    sm = slots_mod.SlotManager(_manifest_cfg(monkeypatch),
                               on_status=notices.append)
    b = sm.backend_for("chat")
    assert b.model == "Fb-M"
    assert sm.degraded_from == "Main-M" and sm.degraded_to == "Fb-M"
    assert any("DEGRADED" in n for n in notices)
    # Every slot now reroutes; a manual override would still win.
    assert sm.model_for("plan") == "Fb-M"
    sm.set_override("plan", "Main-M")
    assert sm.model_for("plan") == "Main-M"


def test_failed_swap_guard_degrades_to_fallback(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    ManifestBackend.guard_ok = False           # weights never come up
    try:
        notices: list[str] = []
        sm = slots_mod.SlotManager(_manifest_cfg(monkeypatch),
                                   on_status=notices.append)
        sm._resident = ""                      # force a swap on next turn
        sm.backend_for("chat")
        assert sm.degraded_to == "Fb-M"
        assert any("DEGRADED" in n for n in notices)
    finally:
        ManifestBackend.guard_ok = True


def test_turn_failure_on_healthy_endpoint_degrades(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    sm = slots_mod.SlotManager(_manifest_cfg(monkeypatch))
    sm.backend.model = "Main-M"
    notice = sm.note_turn_failure()
    assert notice and "Fb-M" in notice
    assert sm.degraded_to == "Fb-M"
    # Second failure doesn't re-fire (already degraded).
    assert sm.note_turn_failure() is None


def test_first_use_evicts_other_residents(monkeypatch):
    """Single-residency policy (2026-07-30): even when the target is already
    'resident' (the no-swap short-circuit), the first backend_for() evicts
    everything else that is quiet, so idle models do not accumulate."""
    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    sm = slots_mod.SlotManager(_manifest_cfg(monkeypatch))
    unloaded = _quiet_server(sm, "Main-M", "Fb-M")
    assert sm.resident == "Main-M"           # optimistic, no swap coming
    sm.backend_for("chat")
    assert unloaded == ["Fb-M"]
    sm.read_server = None                    # the second turn does not ask
    sm.backend_for("chat")
    assert unloaded == ["Fb-M"]


def test_ctx_ceiling_clamps_per_model(monkeypatch):
    """The manifest's ctx_max keys on the model the slot CURRENTLY resolves
    to — main on the role's ceiling, fallback lower, and a degrade applies the
    fallback's cap automatically. An entry may also be higher than the role's."""
    import luxe.config as config_mod

    from luxe.config import HostManifest, RoleConfig

    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    monkeypatch.setattr(config_mod, "short_hostname", lambda: "here")
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith", num_ctx=32768,
                                      num_ctx_max=262144)},
        hosts={"here": HostManifest(main="Main-M", fallback="Fb-M",
                                    ctx_max={"Fb-M": 32768,
                                             "Big-M": 1048576})},
    )
    sm = slots_mod.SlotManager(cfg)
    assert sm.ctx_ceiling("chat") == 262144      # main: role ceiling only

    sm._degrade("test")                          # now resolving to Fb-M
    assert sm.ctx_ceiling("chat") == 32768       # fallback's cap applies

    sm.set_override("chat", "Big-M")             # manual pick, higher cap
    assert sm.ctx_ceiling("chat") == 1048576


def test_big_opens_at_256k_and_offers_1m_in_128k_steps(monkeypatch):
    """The shipped `big` profile (2026-12-30): Glimmer starts at 256K and every
    128K step up to 1M is selectable; its fallback keeps the role's 256K."""
    from pathlib import Path

    import luxe.config as config_mod
    from luxe.chat.session import CTX_TIERS, ctx_step_fits

    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Muse-Glimmer-1.5-30B-6bit", "Qwen3.6-35B-A3B-6bit"]
    monkeypatch.setattr(config_mod, "short_hostname", lambda: "bighost")
    cfg = config_mod.load_config(Path(__file__).parent.parent / "configs/chat.yaml")
    cfg.apply_site({"bighost": "big"}, {})
    sm = slots_mod.SlotManager(cfg)
    assert sm.default_num_ctx("chat") == 256 * 1024
    ceiling = sm.ctx_ceiling("chat")
    assert ceiling == 1024 * 1024
    usable = [n for n in CTX_TIERS.values() if ctx_step_fits(n, ceiling)]
    assert usable[2:] == [k * 128 * 1024 for k in range(1, 9)]
    sm._degrade("test")
    assert sm.ctx_ceiling("chat") == 256 * 1024
    assert sm.default_num_ctx("chat") == 32768


def test_role_for_applies_per_model_max_steps(monkeypatch):
    """The manifest's max_steps keys on the model the slot CURRENTLY resolves
    to, so a degrade drops back to the role's own limit."""
    import luxe.config as config_mod

    from luxe.config import HostManifest, RoleConfig

    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    monkeypatch.setattr(config_mod, "short_hostname", lambda: "here")
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith", max_steps=30)},
        hosts={"here": HostManifest(main="Main-M", fallback="Fb-M",
                                    max_steps={"Main-M": 40})},
    )
    sm = slots_mod.SlotManager(cfg)
    assert sm.role_for("chat").max_steps == 40
    assert cfg.role("monolith").max_steps == 30   # shared role untouched

    sm._degrade("test")
    assert sm.role_for("chat").max_steps == 30


def test_role_for_applies_per_model_window_and_loop_switches(monkeypatch):
    """num_ctx, reasoning_roundtrip and failed_output follow the model, and a
    degraded session loses them again."""
    import luxe.config as config_mod

    from luxe.config import HostManifest, RoleConfig

    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    monkeypatch.setattr(config_mod, "short_hostname", lambda: "here")
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith", num_ctx=32768,
                                      num_ctx_max=262144)},
        hosts={"here": HostManifest(
            main="Main-M", fallback="Fb-M", num_ctx={"Main-M": 131072},
            reasoning_roundtrip=["Main-M"], failed_output=["Main-M"])},
    )
    sm = slots_mod.SlotManager(cfg)
    role = sm.role_for("chat")
    assert (role.num_ctx, role.reasoning_roundtrip, role.failed_output) == (
        131072, True, True)
    assert sm.default_num_ctx("chat") == 131072

    sm._degrade("test")
    role = sm.role_for("chat")
    assert (role.num_ctx, role.reasoning_roundtrip, role.failed_output) == (
        32768, False, False)
    assert cfg.role("monolith").num_ctx == 32768   # shared role untouched


def test_turn_failure_on_dead_endpoint_does_not_degrade(monkeypatch):
    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    ManifestBackend.served = ["Main-M", "Fb-M"]
    ManifestBackend.healthy = False
    try:
        sm = slots_mod.SlotManager(_manifest_cfg(monkeypatch))
        sm.backend.model = "Main-M"
        assert sm.note_turn_failure() is None   # endpoint problem, not model
        assert sm.degraded_from is None
    finally:
        ManifestBackend.healthy = True


def test_same_model_fallback_is_told_loudly_once(monkeypatch):
    """The 8 GB host's manifest declares its main as its own fallback ("same model,
    told loudly", an out-of-repo config). `_degrade` used to return early
    on fallback == main, so a failing main was never announced at all."""
    import luxe.config as config_mod
    from luxe.config import HostManifest

    monkeypatch.setattr(slots_mod, "Backend", ManifestBackend)
    monkeypatch.setattr(config_mod, "short_hostname", lambda: "smallhost")
    ManifestBackend.served = ["Q4B"]
    cfg = PipelineConfig(
        models={"monolith": "Champ"},
        roles={"monolith": RoleConfig(model_key="monolith")},
        hosts={"smallhost": HostManifest(main="Q4B", fallback="Q4B")},
    )
    notices: list[str] = []
    sm = slots_mod.SlotManager(cfg, on_status=notices.append)
    sm.backend.model = "Q4B"

    notice = sm.note_turn_failure()
    assert notice and "no other model" in notice
    assert any("Q4B unavailable" in n and "same model" in n for n in notices)
    assert sm.degraded_from is None            # nothing to reroute to
    assert sm.model_for("chat") == "Q4B"
    # Single-fire, like every degrade notice.
    assert sm.note_turn_failure() is None
    assert len([n for n in notices if "same model" in n]) == 1


class TestEnginePredicates:
    """`SlotManager.is_omlx/is_cloud/is_billable/engine_label` are the ONE
    guarded way to ask the active entry a question — doctor, cost and the
    commands used to wrap `active_entry().is_…()` in their own try/except."""

    def test_an_openrouter_entry_reads_as_cloud_and_billable(self):
        from luxe.config import BackendEntry

        cfg = _champion_cfg()
        cfg.backends = {"local": BackendEntry(base_url="http://127.0.0.1:8000"),
                        "or": BackendEntry(base_url="https://openrouter.ai/api",
                                           engine="openrouter")}
        sm = slots_mod.SlotManager(cfg)
        sm.backend_name = "or"
        assert (sm.is_cloud(), sm.is_billable(), sm.is_omlx()) == \
            (True, True, False)

    def test_an_unreadable_entry_degrades_to_local_omlx(self, monkeypatch):
        sm = slots_mod.SlotManager(_champion_cfg())

        def _boom(_self, _name):
            raise RuntimeError("config luxe cannot read")

        monkeypatch.setattr(PipelineConfig, "backend_entry", _boom)
        assert sm.active_entry() is None
        assert (sm.is_cloud(), sm.is_billable(), sm.is_omlx(),
                sm.engine_label()) == (False, False, True, "oMLX")

    def test_a_raising_predicate_is_the_safe_default(self, monkeypatch):
        class _Entry:
            def is_billable(self):
                raise RuntimeError("nope")

            is_openrouter = is_omlx = engine_label = is_billable

        sm = slots_mod.SlotManager(_champion_cfg())
        monkeypatch.setattr(sm, "active_entry", lambda: _Entry())
        assert (sm.is_cloud(), sm.is_billable(), sm.is_omlx(),
                sm.engine_label()) == (False, False, True, "oMLX")
