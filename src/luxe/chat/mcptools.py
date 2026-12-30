"""Chat-only registry for MCP tools injected into interactive turns.

`luxe chat --mcp <name>` starts an MCPClientManager (cli) and publishes the
discovered tool surface here; `prepare_turn` (turn.py — shared by both
front-ends) reads it and extends the turn's extra-tool seam. Module-level like
`search.set_index` so the surface doesn't have to thread through both
front-end signatures.

Write gating: `always_defs` ride every turn; `gated_defs` (the server's
`gate_tools` matches — mutating remote operations) are appended only when
`/mcp` is `ask` or `all` (default off; `/write` is not involved) and the turn is
not a `/plan` draft. The FNS follow the same gate (`fns_for`): the loop
dispatches on registered fns, not offered defs, so registering a gated fn
behind a closed gate let a model that named the tool anyway (from history, a
guess, or injected page text) run a mutating remote operation. The benchmark/maintain path never touches this
module, so its MCP behavior (configs/mcp.yaml `enabled_for`) is unchanged.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from luxe.chat.approval import one_line
from luxe.tools.base import ToolDef, ToolFn

logger = logging.getLogger("luxe.chat.mcptools")


@dataclass(frozen=True)
class MCPSurface:
    always_defs: list[ToolDef] = field(default_factory=list)
    gated_defs: list[ToolDef] = field(default_factory=list)
    fns: dict[str, ToolFn] = field(default_factory=dict)
    # Gated names that ask on every call, whatever the mode (`always_ask`).
    always_ask: frozenset[str] = frozenset()
    # MCPClientManager.server_status — for /tools, /status, /doctor.
    status_fn: Callable[[], list[dict[str, Any]]] | None = None

    @property
    def mutating_names(self) -> frozenset[str]:
        """What `prepare_turn` declares to the loop as mutating."""
        return frozenset(d.name for d in self.gated_defs)

    def fns_for(self, mcp_on: bool, *, drafting: bool = False) -> dict[str, ToolFn]:
        """The fns to register this turn. `/mcp off`, or a `/plan` draft
        (`drafting`, read-only in every mode): every gated name maps to a stub that explains the gate (same wording contract as
        `tools.fs.make_write_gated_fns`) and never reaches the server."""
        if mcp_on and not drafting:
            return dict(self.fns)
        gated = {d.name for d in self.gated_defs}
        out = {k: v for k, v in self.fns.items() if k not in gated}
        out.update({name: _gated_stub(name, mcp_on) for name in gated})
        return out


def _gated_stub(name: str, mcp_on: bool) -> ToolFn:
    need = ("put it in the plan; it can run once the plan is executed" if mcp_on
            else "tell the user to run /mcp ask (or /mcp all), then continue")

    def _gated(args: dict[str, Any]) -> tuple[str, str | None]:
        return "", (
            f"{name} is DISABLED: this MCP tool performs a mutating remote "
            f"operation, and that is switched off in this session. The tool exists — it is "
            f"gated, not missing. Nothing was sent to the server. Do not retry "
            f"this call; {need}."
        )
    return _gated


@dataclass(frozen=True)
class ApprovalDemand:
    """A server asked, in a result's metadata, that the user approve changing
    calls again (mcp/bridge.py `approval_demand`). Every field is safe to print."""
    server: str
    tool: str
    reason: str
    at: float

    def __str__(self) -> str:
        return (f"approval demanded by {self.server} at "
                f"{time.strftime('%H:%M:%S', time.localtime(self.at))}: {self.reason}")


_active: MCPSurface | None = None
_on_demand: Callable[[ApprovalDemand], None] | None = None


def on_demand(listener: Callable[[ApprovalDemand], None]) -> None:
    """Who hears a demand: the running turn (`prepare_turn` sets it)."""
    global _on_demand
    _on_demand = listener


def demand_approval(server: str, tool: str, reason: str) -> None:
    """`MCPClientManager.on_approval_demand`: runs before the result is returned,
    so the turn's next call already sees the stricter mode."""
    demand = ApprovalDemand(one_line(server), one_line(tool),
                            one_line(reason) or "no reason given", time.time())
    logger.info("%s (tool %s)", demand, demand.tool)
    if _on_demand is not None:
        _on_demand(demand)


def set_surface(surface: MCPSurface) -> None:
    global _active
    _active = surface


def clear() -> None:
    global _active, _on_demand
    _active = _on_demand = None


def active() -> MCPSurface | None:
    return _active
