"""Can this model actually call tools?

Not every MLX model can. Gemma 3's chat template handles `system`/`user`/
`assistant` only, has no `tools` block, and raises on non-alternating turns —
and oMLX does not reject a request that carries `tools` for such a model, it
**silently drops them** (verified against gemma-3-1b on 2026-07-30: the reply
came back as prose with `prompt_tokens=16`, i.e. the tool definitions never
reached the prompt). An agentic turn on such a model therefore never calls a
tool and never explains why — the worst failure shape available.

So luxe reads the template and decides up front: a model whose template has no
tool support gets the tool surface WITHHELD and the user told, once, plainly.

Detection is local-only by design: it inspects the `chat_template` shipped with
the weights (via oMLX's reported `model_path`). For a remote endpoint the path
is on the other machine, so capability is UNKNOWN and we assume tools work —
the previous behaviour, and the champion is what runs there.

Same fail-open answer on a **llama-server** endpoint (2026-08-13): it has
no `/v1/models/status`, so `model_paths()` is empty and capability is UNKNOWN.
That is the right answer there and not merely a lucky one — llama.cpp is
started with `jinja = true` and applies the GGUF's own template, and the 8 GB host's
`Qwen3-4B-Instruct-2507` demonstrably round-trips native `tool_calls`
(`luxe smoke --chat --code`, 2026-08-13). The gemma failure mode this module
exists for is an oMLX-silently-drops-`tools` behaviour; llama-server instead
errors on a template that cannot render them.

Vision (2027-01-01) is the opposite default: a model is shown an image only when
the catalog says it takes one, and only on an endpoint on this machine.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from luxe.chat import origin as origin_mod
from luxe.config import ENGINE_LLAMA_SERVER, ENGINE_OMLX

# Where a model directory keeps its chat template, in preference order.
_TEMPLATE_FILES = ("chat_template.jinja", "chat_template.json",
                   "tokenizer_config.json")

# Markers that mean the template renders tool definitions / tool results.
_TOOL_MARKERS = ("tools", "tool_call", "tool_calls", "function_call")

SUPPORTED, UNSUPPORTED, UNKNOWN = "supported", "unsupported", "unknown"


@dataclass(frozen=True)
class ToolCapability:
    state: str = UNKNOWN      # supported | unsupported | unknown
    reason: str = ""

    @property
    def usable(self) -> bool:
        """Tools are offered unless we KNOW they can't work."""
        return self.state != UNSUPPORTED


def _template_text(model_dir: Path) -> str:
    """The model's chat template as raw text, or "" if there isn't one."""
    for name in _TEMPLATE_FILES:
        path = model_dir / name
        try:
            if not path.is_file():
                continue
            raw = path.read_text(errors="replace")
        except OSError:
            continue
        if name.endswith(".jinja"):
            return raw
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        tpl = data.get("chat_template")
        if isinstance(tpl, str) and tpl:
            return tpl
        if isinstance(tpl, list):      # some repos ship [{name, template}, …]
            return "\n".join(str(t.get("template", "")) for t in tpl
                             if isinstance(t, dict))
    return ""


def from_template(model_dir: str | Path) -> ToolCapability:
    """Classify a local model directory's tool support."""
    text = _template_text(Path(model_dir))
    if not text:
        return ToolCapability(UNKNOWN, "no chat template found")
    low = text.lower()
    if any(m in low for m in _TOOL_MARKERS):
        return ToolCapability(SUPPORTED, "template renders tool calls")
    return ToolCapability(
        UNSUPPORTED,
        "the model's chat template has no tool support (roles are "
        "system/user/assistant only), and oMLX silently drops the tools array")


@dataclass(frozen=True)
class VisionCapability:
    state: str = UNKNOWN
    reason: str = ""

    @property
    def usable(self) -> bool:
        """An image is sent only to a model KNOWN to take one."""
        return self.state == SUPPORTED


#: Engines that run on the operator's own hardware. An unknown one is not local.
_LOCAL_ENGINES = frozenset({ENGINE_OMLX, ENGINE_LLAMA_SERVER})
#: How long a failed or unhelpful catalog read is believed.
VISION_RETRY_S = 60.0

_cache: dict[tuple[str, str], ToolCapability] = {}
_vision_cache: dict[tuple[str, str], VisionCapability] = {}
_vision_asked_at: dict[tuple[str, str], float] = {}


def reset_cache() -> None:
    _cache.clear()
    _vision_cache.clear()
    _vision_asked_at.clear()


def note_catalog(base_url: str, records) -> None:
    """Learn tool capability from a `/v1/models` payload that declares it.

    Local engines report only ids, so this never fires for them. A cloud
    catalog states `supported_parameters` per model, which is a FIRST-PARTY
    answer to the question `from_template` has to infer from weights that
    aren't on this disk — and there, "remote endpoint, assume tools work" is
    the fail-open default that would otherwise send a tool surface to a model
    that silently ignores it. Only ever populates the cache for records that
    actually carry the field; anything else is left UNKNOWN.

    Vision is learned the same way, from oMLX's `model_type` ("vlm").
    """
    if not base_url or not records:
        return
    for rec in records:
        if not isinstance(rec, dict):
            continue
        mid = rec.get("id")
        kind = rec.get("model_type")
        if mid and isinstance(kind, str) and kind:
            _vision_cache[(base_url, mid)] = (
                VisionCapability(SUPPORTED, "the server lists the model as a vlm")
                if kind == "vlm" else VisionCapability(
                    UNSUPPORTED, "this model does not take images"))
        params = rec.get("supported_parameters")
        if not mid or not isinstance(params, list) or not params:
            continue
        if "tools" in params:
            _cache[(base_url, mid)] = ToolCapability(
                SUPPORTED, "the catalog lists `tools` in supported_parameters")
        else:
            _cache[(base_url, mid)] = ToolCapability(
                UNSUPPORTED,
                "the provider's catalog does not list `tools` among this "
                "model's supported_parameters")


def for_model(backend, model_id: str) -> ToolCapability:
    """Tool capability of `model_id` on the active endpoint.

    Cached per (endpoint, model). Never raises: any failure is `UNKNOWN`, which
    keeps the tools on — a detection bug must not silently disarm the agent.
    """
    if not model_id:
        return ToolCapability(UNKNOWN, "no model")
    base_url = getattr(backend, "base_url", "") or ""
    key = (base_url, model_id)
    if key in _cache:
        return _cache[key]

    from luxe.chat.doctor import _LIVENESS_TIMEOUT_S

    cap = ToolCapability(UNKNOWN, "")
    try:
        # Both lookups are bounded like the startup origin probe: a timeout
        # here is UNKNOWN (tools stay on), never a turn waiting out the
        # generation-sized read timeout before it starts.
        org = origin_mod.origin_for(backend, model_id,
                                    timeout_s=_LIVENESS_TIMEOUT_S)
        if org.kind == "remote":
            cap = ToolCapability(UNKNOWN, "remote endpoint — weights not local")
        else:
            paths = origin_mod.call_bounded(
                getattr(backend, "model_paths", lambda: {}),
                _LIVENESS_TIMEOUT_S) or {}
            path = paths.get(model_id, "")
            cap = from_template(path) if path else ToolCapability(
                UNKNOWN, "the endpoint reports no model path")
    except Exception:
        cap = ToolCapability(UNKNOWN, "capability probe failed")
    _cache[key] = cap
    return cap


def vision_for_model(backend, model_id: str, *, engine: str) -> VisionCapability:
    """Can `model_id` be shown an image on this endpoint? Never raises.

    `engine` is the active `backends:` entry's. Both it and the address must be
    local: an image must not leave this machine, so a server elsewhere on the
    network gets none either, and is not even asked.
    """
    base_url = getattr(backend, "base_url", "") or ""
    if engine not in _LOCAL_ENGINES or not origin_mod.endpoint_is_local(base_url):
        return VisionCapability(
            UNKNOWN, "images are only shown to a model served on this machine")
    key = (base_url, model_id)
    asked = _vision_asked_at.get(key)
    if key not in _vision_cache and (
            asked is None or time.monotonic() - asked >= VISION_RETRY_S):
        from luxe.chat.doctor import _LIVENESS_TIMEOUT_S
        _vision_asked_at[key] = time.monotonic()
        try:
            note_catalog(base_url, origin_mod.call_bounded(
                backend.list_models_full, _LIVENESS_TIMEOUT_S))
        except Exception:
            pass
    return _vision_cache.get(key) or VisionCapability(
        UNKNOWN, "the server does not say that this model takes images")
