"""The spoken version of a reply: what is read aloud for what is on screen.

Pure and model-free. The one outside call is `secrets.redact`, made before any
markup is touched (a value must still be whole to be found) and again after
(removing markup can rejoin one). If it fails, nothing is said.
"""

from __future__ import annotations

import re
import unicodedata

from luxe import secrets

_MAX_CHARS = 200_000        # what is looked at; past it, the rest is announced
_SECRET_SPAN = 4_096        # no known secret is longer than this
_LONG_CODE = 30

_CODE = "There is code on screen."
_TABLE = "There is a table on screen."
_REST = "The rest is on screen."

_REDACTION = re.compile(r"\[REDACTED:[^\]\n]{0,200}\]")
_FENCE = re.compile(r"(`{3,}(?=[^`]*$)|~{3,})")
_QUOTE = re.compile(r"(?:> ?)+")
_BULLET = re.compile(r"(?:[-*+]|\d{1,3}[.)])(?: +|$)(?:\[[ xX]\] *)?")
_HEADING = re.compile(r"#{1,6}(?: +|$)")
_REFERENCE = re.compile(r"\[[^\[\]]{1,200}\]: *\S+")
_RUN = re.compile(r"([^\w\s.`])\1{3,}")
_DOTS = re.compile(r"\.{4,}")
_INLINE_CODE = re.compile(
    r"(?<!`)(`{1,3})(?!`)([^`]{1,2000}?)(?<!`)\1(?!`)")
_LINK = re.compile(
    r"!?\[([^\[\]]{0,300})\]"
    r"(?:\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*(?: +\"[^\"]{0,200}\")?\)"
    r"|\[[^\[\]]{0,200}\])")
_URL = re.compile(r"<?\b(?:(?:https?|ftp|file)://|www\.)[^\s<>]+>?")
_TAG = re.compile(
    r"</?(?:a|b|br|code|details|div|em|i|img|kbd|p|pre|span|strong|sub|summary"
    r"|sup)\b[^<>]{0,200}>", re.IGNORECASE)
# A digit AND a letter: "1000000" and "defaced" are not commits.
_HASH = re.compile(
    r"\b(?=[a-f]*[0-9])(?=[0-9]*[a-f])[0-9a-f]{7,40}\b")
_MARKS = re.compile(
    r"~~|(?<!\s)\*+|\*+(?!\s)"
    r"|(?<![A-Za-z0-9_])_+(?=\S)|(?<=[^\s_])_+(?![A-Za-z0-9_])|`+")
_SENTENCE_END = re.compile(r"[.!?\u2026][\"'\u201d\u2019)\]]*(?= +(?![a-z ]))")
_HELD = re.compile("\ue000([0-9]+)\ue001")

_OPENERS = "([{<\"'\u201c\u2018"
_CLOSERS = ")]}>\"'\u201d\u2019.,;:!?"


def spoken(text: str, limit: int | None = None) -> str:
    """`text` as it should be said, the first sentence as its own paragraph.
    All of it, unless `limit` is given: then at most that many characters, cut
    at a sentence. Anything left out is announced. "" = say nothing. Never
    raises."""
    try:
        source, cut = _prepare(text)
        # Redacted again, once for all blocks: removing markup can rejoin a
        # value.
        said = secrets.redact("\n".join(_blocks(source)))
        said = _REDACTION.sub("a redacted value", said)
        sentences = [s for block in said.split("\n") for s in _sentences(block)]
        return _assemble(sentences, limit, cut)
    except Exception:       # a reply that cannot be read aloud is not spoken
        return ""


def _prepare(text: str) -> tuple[str, bool]:
    """The bounded, cleaned, redacted source, and whether any was left out."""
    cut = len(text) > _MAX_CHARS
    head = text[:_MAX_CHARS + _SECRET_SPAN]
    head = head.replace("\r\n", "\n").replace("\r", "\n")
    head = secrets.redact(_clean(head))
    if len(text) > len(head) and cut:
        # a secret cut in two by the slice can only be in the last span
        head = head[:max(0, min(_MAX_CHARS, len(head) - _SECRET_SPAN))]
    return _REDACTION.sub("a redacted value", head[:_MAX_CHARS]), cut


def _clean(text: str) -> str:
    """Without control, format, private-use and surrogate characters, and
    without emoji."""
    out = []
    for ch in text:
        if ch in "\n\t" or " " <= ch <= "~":
            out.append(ch)
            continue
        kind = unicodedata.category(ch)
        if kind == "Cc":
            out.append(" ")
        elif (kind[0] == "C"
              or (kind == "So" and ch not in "\u00a9\u00ae\u00b0\u2122")
              or "\ufe00" <= ch <= "\ufe0f" or ch == "\u20e3"
              or "\U0001f3fb" <= ch <= "\U0001f3ff"):
            continue
        else:
            out.append(ch)
    return "".join(out)


def _blocks(source: str):
    """The reply as spoken blocks: prose, headings, list items, and one notice
    per run of code blocks or tables."""
    held: list[str] = []        # the lines of the block being gathered
    last = ""
    fence = ""

    def flush():
        nonlocal last
        said = _inline(" ".join(held)) if held else ""
        held.clear()
        if said:
            last = said
            yield said

    def notice(what):
        nonlocal last
        if last != what:
            last = what
            yield what

    lines = []
    for raw in source.split("\n"):
        line = " ".join(raw.split())
        quote = _QUOTE.match(line)
        if quote:
            line = line[quote.end():]
        lines.append((line, raw[:1] in (" ", "\t")))

    i = 0
    while i < len(lines):
        line, indented = lines[i]
        following = lines[i + 1][0] if i + 1 < len(lines) else ""
        i += 1
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
            continue
        opening = _FENCE.match(line)
        bare = line.replace(" ", "")
        if opening:
            fence = opening[1]
            yield from flush()
            yield from notice(_CODE)
        elif ("|" in line and _is_rule(following)) or (
                line.startswith("|") and following.startswith("|")):
            yield from flush()
            yield from notice(_TABLE)
            while i < len(lines) and "|" in lines[i][0]:
                i += 1
        elif not line or (len(bare) >= 3 and bare[0] in "-*_="
                          and not bare.strip(bare[0])):
            yield from flush()          # blank line, rule, heading underline
        elif _REFERENCE.match(line):
            continue
        elif _HEADING.match(line):
            yield from flush()
            held.append(line[_HEADING.match(line).end():].rstrip("# "))
            yield from flush()
        elif _BULLET.match(line):
            yield from flush()
            held.append(line[_BULLET.match(line).end():])
        else:
            if held and not indented and i >= 2 and _BULLET.match(lines[i - 2][0]):
                yield from flush()
            held.append(line)
    yield from flush()


def _is_rule(line: str) -> bool:
    """The `---|---` line under a table's header."""
    return "|" in line and "-" in line and not line.strip("|-: ")


def _inline(text: str) -> str:
    """One block's markup replaced by what is said for it, ending in a full
    stop; "" when nothing sayable is left."""
    text = _DOTS.sub("...", _RUN.sub(r"\1\1\1", text))
    kept: list[str] = []        # short inline code: no markup rules inside

    def code(m: re.Match) -> str:
        inner = m[2].strip()
        if " " not in inner:
            said = _word(inner)
            if said != inner:
                inner = said
        if len(inner) > _LONG_CODE and (" " in inner or inner == m[2].strip()):
            return "a command"
        kept.append(inner)
        return f"\ue000{len(kept) - 1}\ue001"

    text = _INLINE_CODE.sub(code, text)
    text = _TAG.sub(" ", _LINK.sub(r"\1", text))
    text = _URL.sub(_url, text)
    text = " ".join(_word(w) for w in text.split())
    # "commit 7ed3b4c1" would otherwise be said as "commit a commit".
    text = re.sub(r"\b[Cc]ommit a commit\b", "a commit", text)
    text = _MARKS.sub("", text)
    text = _HELD.sub(lambda m: kept[int(m[1])], text)
    text = " ".join(text.split())
    if not any(ch.isalnum() for ch in text):
        return ""
    if text[-1] in ":;,":
        text = text[:-1].rstrip()
    if not text.rstrip("\"'\u201d\u2019)]").endswith((".", "!", "?", "\u2026")):
        text += "."
    return text


def _url(m: re.Match) -> str:
    found = m[0].rstrip(">")
    return "a link" + found[len(found.rstrip(_CLOSERS)):]


def _word(word: str) -> str:
    """A word that is a URL, a path or a commit hash, as it is said."""
    core = word.lstrip(_OPENERS)
    lead = word[:len(word) - len(core)]
    stripped = core.rstrip(_CLOSERS)
    tail = core[len(stripped):]
    if _URL.fullmatch(stripped):
        return f"{lead}a link{tail}"
    if "/" in stripped:
        name = re.sub(r"(?::[0-9]+(?:[-:][0-9]+)?)$", "", stripped)
        parts = [p for p in name.split("/") if p]
        if parts and (name.startswith(("/", "~/", "./", "../"))
                      or name.endswith("/")
                      or (len(parts) > 2 and not all(p.isdigit() for p in parts))
                      or (len(parts) == 2
                          and re.search(r"[^.]\.[A-Za-z][A-Za-z0-9]{0,7}\Z",
                                        parts[-1]))):
            return f"{lead}{parts[-1]}{tail}"
    return lead + _HASH.sub("a commit", stripped) + tail


def _sentences(block: str):
    start = 0
    for m in _SENTENCE_END.finditer(block):
        yield block[start:m.end()].strip()
        start = m.end()
    if block[start:].strip():
        yield block[start:].strip()


def _assemble(sentences: list[str], limit: int | None, cut: bool) -> str:
    said: list[str] = []
    length = 0
    for sentence in sentences:
        length += len(sentence) + bool(said)
        if limit is not None and length > limit:
            cut = True
            break
        said.append(sentence)
    if not said and sentences:      # only a limit gets here
        head = sentences[0][:max(0, limit)]
        head = head[:head.rfind(" ")] if " " in head else head[:-1]
        head = head.rstrip(" .,;:!?")
        if head:
            said.append(head + ".")
    if not said:
        return ""
    if cut:
        said.append(_REST)
    first, rest = said[0], " ".join(said[1:])
    return f"{first}\n\n{rest}" if rest else first
