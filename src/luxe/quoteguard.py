"""Break tool-call markup in DATA before it reaches the model.

A page or file that contains a literal `<tool_call>{...}</tool_call>` is
harmless until the model quotes it: then the server's template parser, or
luxe's own text fallback, reads the quotation as a call and it is run.
`neutralise` swaps the delimiters of such markers for look-alikes that no
parser accepts, one character for one character:

    <tool_call>   ->  U+2039 tool_call U+203A   (single angle quotes)
    [TOOL_CALLS]  ->  U+27E6 TOOL_CALLS U+27E7  (white square brackets)
    { } of a JSON payload directly after a call-opening marker
                  ->  U+2774 U+2775             (ornamental brackets)

The payload's braces go too because both text recoveries
(`loop._parse_text_tool_calls`, `backend.recover_tool_calls_from_text`) also
accept a bare object; breaking only the tags would leave the call intact.
None of these characters folds back under NFKC, HTML unescaping, whitespace
collapse or lower-casing. JSON that no marker wraps is ordinary data and is
never altered, so a quoted bare call is NOT covered.

Used by `loop._neutralise_markup` and `ChatSession._consume_attachments`,
behind `LUXE_TOOLCALL_QUOTE_GUARD`; contract in agents.sdd.
"""

from __future__ import annotations

import re

_SWAP = {"<": "\u2039", ">": "\u203a", "[": "\u27e6", "]": "\u27e7",
         "{": "\u2774", "}": "\u2775"}

# The separator inside names is `_`, or U+2581 in DeepSeek's special tokens.
# No whitespace is accepted after `<`: no parser does, and `n < tool_calls`
# is ordinary code.
_ANGLE = re.compile(r"""
    <(?P<slash>/?)(?P<lead>[|\uff5c]?)
    (?:[\w.-]{1,24}[:|\uff5c]){0,2}            # atem:  minimax:  DSML|
    (?P<name>
        (?:(?P<call>
              (?:longcat_)?tool[_\u2581]calls?
              (?:[_\u2581]section)?(?:[_\u2581]argument)?
            | (?:start_)?function_calls?
            | python_tag | START_ACTION )
         | tool[_\u2581](?:response|result|output)s?
         | (?:start_|end_)function_responses? | function_responses?
         | end_function_calls?
         | arg_(?:key|value) | END_ACTION
         | (?<=[:|\uff5c])(?:invoke|parameter)
        )
        (?P<edge>[_\u2581](?:start|begin|end))? (?![\w\u2581-])
      | (?:function|parameter)\s{0,8}(?==)     # <function=name>
      | (?:function|invoke)\s{1,8}(?=name\s{0,8}=)
    )
    (?:(?P<tail>\s{0,8}|[^<>\n]{0,200})(?P<close>>))?
""", re.IGNORECASE | re.VERBOSE)

# Case-sensitive: `[tool_calls]` is a plausible TOML table.
_BRACKET = re.compile(r"(?P<call>\[TOOL_CALLS\])|\[/?TOOL_RESULTS\]"
                      r"|\[(?:Calling tool|Tool call): ")

# What may stand between a call-opening marker and its JSON. `\\[nrt]` is a
# newline inside JSON text a relay returned still escaped.
_GAP = re.compile(r"(?:\s|\\[nrt]|[\[`]|json)*(?=\{)")
_NEXT = re.compile(r"[\s,]*(?=\{)")
_JSON_STEP = re.compile(r'\\.|["{}]', re.DOTALL)


def neutralise(text: str) -> tuple[str, int]:
    """Return `(text, markers broken)`. With no marker the SAME string object
    comes back with 0. Length-preserving, idempotent, linear in the input."""
    angles = list(_ANGLE.finditer(text))
    brackets = list(_BRACKET.finditer(text))
    if not angles and not brackets:
        return text, 0

    edits: list[int] = []
    opens: list[int] = []               # where a call's payload may begin
    for m in angles:
        edits.append(m.start())
        if m["close"]:
            edits.append(m.start("close"))
        if _opens_call(m):
            inside = (m["tail"] or "").lstrip().startswith("{")
            opens.append(m.end("name") if inside else m.end())
    for m in brackets:
        edits.append(m.start())
        if m[0].endswith("]"):
            edits.append(m.end() - 1)
        if m["call"]:
            opens.append(m.end())

    bounds = sorted(m.start() for m in (*angles, *brackets))
    bounds.append(len(text))
    i = 0
    for start in sorted(opens):
        while bounds[i] < start:
            i += 1
        edits.extend(_payload_braces(text, start, bounds[i],
                                     closed=i < len(bounds) - 1))

    chars = list(text)
    for pos in edits:
        chars[pos] = _SWAP.get(chars[pos], chars[pos])
    return "".join(chars), len(angles) + len(brackets)


def _opens_call(m: re.Match[str]) -> bool:
    """`<tool_call>` and `<|tool_call_start|>` do; `</tool_call>`,
    `<tool_call|>` and the `_end` tokens close one."""
    if not m["call"] or m["slash"]:
        return False
    if (m["edge"] or "")[1:].lower() == "end":
        return False
    return bool(m["lead"]) or not (m["tail"] or "").startswith(("|", "\uff5c"))


def _payload_braces(text: str, start: int, bound: int, *,
                    closed: bool) -> list[int]:
    """Positions of the braces of the JSON object(s) that begin at `start`,
    looking no further than `bound` (the next marker, or the end of the
    text). Broken JSON: every brace up to the next marker, or only the first
    one when no marker follows and the payload's end is unknown."""
    found: list[int] = []
    gap = _GAP.match(text, start, bound)
    while gap:
        braces: list[int] = []
        depth, quoted, end = 0, False, -1
        for m in _JSON_STEP.finditer(text, gap.end(), bound):
            ch = m[0]
            if ch == '"':
                quoted = not quoted
            elif not quoted and ch in "{}":
                braces.append(m.start())
                depth += 1 if ch == "{" else -1
                if depth == 0:
                    end = m.end()
                    break
        if end < 0:
            if not closed:
                return [*found, gap.end()]
            return found + [p for p in range(gap.end(), bound)
                            if text[p] in "{}"]
        # Braces inside strings too: a nested object may be quoted there.
        found += [p for p in range(gap.end(), end) if text[p] in "{}"]
        gap = _NEXT.match(text, end, bound)
    return found
