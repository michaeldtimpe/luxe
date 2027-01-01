"""`LUXE_TEXT_FALLBACK=strict`: recover a text call only from a reply that IS it.

Two places turn reply text into a tool call when the server returned none:
`backend.recover_tool_calls_from_text` and the loop's `_parse_text_tool_calls`.
Both take the first call they find ANYWHERE, so an answer that only quotes a
call (from a page, a file, the user) runs it. Strict keeps both parsers and
adds one condition in front of them, here, so the sites cannot drift apart:

    the parser, given `sole_unit(reply_body(text))`, must return a call with
    nothing left outside it (`outside_chars == 0`).

Because the site's own parser still does the recovering, strict can only ever
recover less than legacy.

Neutral root-tier module: `backend` and `agents/` both import it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from luxe.textfmt import strip_leaked_reasoning

_TAG_OPEN, _TAG_CLOSE = "<tool_call>", "</tool_call>"
# One Markdown fence around everything. The language word matches what
# `backend._describe_recovery` takes for a fence.
_FENCE_RE = re.compile(r"```\w{0,20}(?!\w)(.*)```", re.DOTALL)


def strict_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Exactly `strict` enables it; anything else is legacy. Read at call
    time, never cached (as `backend.payload_suspect_enabled`)."""
    return (os.environ if env is None else env).get(
        "LUXE_TEXT_FALLBACK") == "strict"


def reply_body(text: str) -> str:
    """`text` without a leading inline reasoning block.

    Only a block the reply OPENS with `<think>` counts. `strip_leaked_reasoning`
    also accepts a bare `</think>` and drops everything before it, which is
    right for display; here it would let any prose ending in `</think>` turn
    the quoted call behind it into "the whole reply"."""
    if text.lstrip().startswith("<think>"):
        return strip_leaked_reasoning(text)
    return text


def sole_unit(body: str) -> str:
    """`body` without the wrappers a call-only reply may have: whitespace, one
    code fence, and a `<tool_call>` whose closer is missing (models stop at
    it). A complete tag pair stays, the parsers know it. Whatever else is in
    there stays too, and the parser then reports it as outside the call."""
    unit = body.strip()
    fence = _FENCE_RE.fullmatch(unit)
    if fence:
        unit = fence[1].strip()
    if unit.startswith(_TAG_OPEN) and not unit.endswith(_TAG_CLOSE):
        unit = unit[len(_TAG_OPEN):].strip()
    return unit
