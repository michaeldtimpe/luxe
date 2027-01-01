"""The `/research` turn's hard budget on web calls (chat.sdd "/research")."""

from __future__ import annotations

import threading

from luxe.agents import prompts as prompts_mod

_KINDS = {"web_search": "search", "web_answer": "search",
          "web_fetch": "page", "web_page": "page", "web_capture": "page"}
_PAGE_LOADS = ("open", "click", "back")


def budget_web_fns(fns: dict, *, max_searches: int, max_pages: int) -> dict:
    """`fns` with this turn's web calls counted. Past a cap the call is not run
    and returns the budget error. `web_page` counts when it can load a page
    (open, click, back); reading, typing and scrolling the page it has are free."""
    limits = {"search": max_searches, "page": max_pages}
    used = {"search": 0, "page": 0}
    lock = threading.Lock()

    def _wrap(name, fn, kind):
        def _counted(args: dict):
            if name != "web_page" or str((args or {}).get("action")).strip() in _PAGE_LOADS:
                with lock:
                    if used[kind] >= limits[kind]:
                        return "", prompts_mod.research_budget_spent(kind, limits[kind])
                    used[kind] += 1
            return fn(args)
        return _counted

    return {name: _wrap(name, fn, _KINDS[name]) if name in _KINDS else fn
            for name, fn in fns.items()}
