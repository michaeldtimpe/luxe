"""The private site file: which machine has which profile, plus private backends.

`configs/chat.yaml` is public and describes roles (`profiles:`). Host names,
private URLs and the env-var NAMES of their keys live in
`<luxe_home>/site.yaml` instead:

    hosts:               # short hostname -> profile name
      somehost: big
    backends:            # same schema as the public `backends:` entries
      somename:
        base_url: "http://somehost:8000"
        api_key_env: SOME_ENV_NAME
    download_dir: ~/Saved             # where web_download saves (optional)
    capture:                          # page-capture program for web_capture
      command: ["pagegrab", "{url}", "--headless"]   # argv, {url} exactly once
      text_file: page.md              # default; in the directory it prints
      timeout_s: 180                  # default
    voice:                            # your own speak program (text on stdin)
      cwd: ~/tools/speaker            # optional
      keeps: metadata                 # none|metadata|content (default)
      timeout_s: 180                  # default
      free:
        command: ["speaker", "--voice", "{voice}"]
        file_command: ["speaker", "--voice", "{voice}", "--out", "{out}"]
        voices: {female: voice-a, male: voice-b}
      paid:                           # optional
        service: "Example Speech"
        command: ["speaker", "--cloud", "--voice", "{voice}", "--tag", "{session}"]
        check_command: ["speaker", "--check-key"]
        voices: {female: voice-c, male: voice-d}
        usd_per_1k_chars: 0.04
        max_usd_per_session: 0.50     # optional
    guidance:            # your own notes, shown to the chat model
      - "Work on remote1: quit and run start-remote1 first"

The file is optional. `load_chat_config` lays it over whichever chat config is
loaded. Its only caller is `cli/_common._chat_cfg`; the benchmark/maintain path
uses `config.load_config`, which knows nothing of this module.

A file that exists and cannot be used raises `SiteConfigError` with a message
naming the file and the problem: skipping it would run the wrong model or the
wrong endpoint without a word. Messages never quote a value that could be a
pasted key.
"""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from luxe.config import (VOICE_NAME, BackendEntry, CaptureConfig,
                         PipelineConfig, VoiceEngine, VoiceSite, WebuiConfig,
                         load_config, short_host)
from luxe.paths import luxe_home

logger = logging.getLogger(__name__)

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_TOP_KEYS = ("hosts", "backends", "download_dir", "capture", "voice",
             "guidance", "webui")
_GUIDANCE_MAX_LINES = 12
_GUIDANCE_MAX_CHARS = 300
_VOICE_KEYS = ("cwd", "keeps", "timeout_s", "free", "paid")
_FREE_KEYS = ("command", "file_command", "voices")
_PAID_KEYS = ("service", "command", "check_command", "voices",
              "usd_per_1k_chars", "max_usd_per_session")
_KEEPS = ("none", "metadata", "content")
_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_VOICE_MAX_TIMEOUT_S = 3600
_SERVICE_MAX_CHARS = 80


class SiteConfigError(ValueError):
    """The site file is unusable; the message names the file and the problem."""


@dataclass
class Site:
    """The parsed file. `raw` keeps the mapping as written, for rewriting."""

    hosts: dict[str, str] = field(default_factory=dict)
    backends: dict[str, BackendEntry] = field(default_factory=dict)
    download_dir: str = ""
    capture: CaptureConfig | None = None
    voice: VoiceSite | None = None
    guidance: list[str] = field(default_factory=list)
    webui: WebuiConfig | None = None
    raw: dict = field(default_factory=dict)
    exists: bool = False
    has_comments: bool = False


def site_path() -> Path:
    return luxe_home() / "site.yaml"


def _bad(p: Path, problem: str) -> SiteConfigError:
    return SiteConfigError(f"site file {p}: {problem}")


def _section(p: Path, raw: dict, name: str) -> dict:
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _bad(p, f"{name}: must be a mapping")
    return value


def _guidance(p: Path, value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _bad(p, "guidance: must be a list of lines")
    if len(value) > _GUIDANCE_MAX_LINES:
        raise _bad(p, f"guidance: has {len(value)} entries; at most "
                      f"{_GUIDANCE_MAX_LINES}")
    lines: list[str] = []
    for i, item in enumerate(value, 1):
        where = f"guidance entry {i}"
        if not isinstance(item, str) or not item.strip():
            raise _bad(p, f"{where} must be a line of text")
        line = item.strip()
        if len(line.splitlines()) > 1:
            raise _bad(p, f"{where} must be a single line")
        if len(line) > _GUIDANCE_MAX_CHARS:
            raise _bad(p, f"{where} is longer than {_GUIDANCE_MAX_CHARS} "
                          "characters")
        lines.append(line)
    return lines


def parse_backend(name: str, value, p: Path) -> BackendEntry:
    """One `backends:` entry, checked harder than the public ones: pydantic
    drops unknown keys silently, and here a typo is a private endpoint that
    quietly loses its timeout."""
    where = f"backends.{name}"
    if not isinstance(value, dict):
        raise _bad(p, f"{where} must be a mapping with a base_url")
    unknown = [str(k) for k in value if k not in BackendEntry.model_fields]
    if unknown:
        raise _bad(p, f"{where} has unknown key(s): {', '.join(unknown)}"
                      + (" (api_key_env names the variable that holds the key; "
                         "key values never go in this file)"
                         if "api_key" in unknown else ""))
    try:
        entry = BackendEntry.model_validate(value)
    except ValidationError as e:
        # `input` is left out on purpose: it is the value as typed.
        problems = "; ".join(
            f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
            for err in e.errors(include_input=False))
        raise _bad(p, f"{where}: {problems}") from None
    try:
        url = urlsplit(entry.base_url)
        ok = url.scheme in ("http", "https") and bool(url.hostname)
        has_login = "@" in url.netloc
        _ = url.port                    # raises ValueError when not a number
    except ValueError:
        ok = has_login = False
    if has_login:
        raise _bad(p, f"{where}.base_url must not carry a login")
    if not ok:
        raise _bad(p, f"{where}.base_url must be http://host[:port] or https://…")
    if entry.api_key_env and not _ENV_NAME.match(entry.api_key_env):
        raise _bad(p, f"{where}.api_key_env must be the NAME of an environment "
                      "variable, not a key (value not shown)")
    for key in ("timeout_s", "stall_timeout_s", "decode_stall_timeout_s"):
        seconds = getattr(entry, key)
        if seconds is not None and not seconds > 0:
            raise _bad(p, f"{where}.{key} must be greater than 0")
    return entry


def parse_capture(value, p: Path) -> CaptureConfig:
    """The `capture:` section. Messages never quote the command: it is the
    operator's private tooling."""
    if not isinstance(value, dict):
        raise _bad(p, "capture: must be a mapping with a command")
    unknown = [str(k) for k in value if k not in CaptureConfig.model_fields]
    if unknown:
        raise _bad(p, f"capture: has unknown key(s): {', '.join(unknown)}")
    command = value.get("command")
    if (not isinstance(command, list) or not command
            or not all(isinstance(arg, str) for arg in command)):
        raise _bad(p, "capture.command must be a non-empty list of strings")
    if command.count("{url}") != 1 or sum("{url}" in arg for arg in command) != 1:
        raise _bad(p, "capture.command must contain {url} exactly once, as an "
                      "element of its own")
    if command[0] in ("", "{url}"):
        raise _bad(p, "capture.command must start with the program to run")
    try:
        entry = CaptureConfig.model_validate(value)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
            for err in e.errors(include_input=False))
        raise _bad(p, f"capture: {problems}") from None
    name = PurePosixPath(entry.text_file)
    if not name.parts or name.is_absolute() or ".." in name.parts:
        raise _bad(p, "capture.text_file must be a file name inside the "
                      "directory the command prints")
    if not entry.timeout_s > 0:
        raise _bad(p, "capture.timeout_s must be greater than 0")
    return entry


def _voice_mapping(value, where: str, keys: tuple[str, ...], p: Path) -> dict:
    if not isinstance(value, dict):
        raise _bad(p, f"{where} must be a mapping")
    unknown = [str(k) for k in value if k not in keys]
    if unknown:
        raise _bad(p, f"{where} has unknown key(s): {', '.join(unknown)}")
    return value


def _voice_command(value, where: str, p: Path, *, once: tuple[str, ...] = (),
                   optional: tuple[str, ...] = ()) -> tuple[str, ...]:
    """An argv template: each of `once` exactly once and each of `optional` at
    most once, as whole elements, and no other `{...}`. Messages never quote
    it."""
    if (not isinstance(value, list) or not value
            or not all(isinstance(a, str) and "\0" not in a for a in value)):
        raise _bad(p, f"{where} must be a non-empty list of strings")
    if not value[0] or _PLACEHOLDER.search(value[0]):
        raise _bad(p, f"{where} must start with the program to run")
    allowed = once + optional
    for element in value:
        if element not in allowed and _PLACEHOLDER.search(element):
            named = [n for n in ("{voice}", "{session}", "{out}")
                     if n in element and n not in allowed]
            raise _bad(p, f"{where} must not use {named[0]}" if named else
                          f"{where} has a placeholder it cannot fill; a "
                          "placeholder is a whole element of its own")
    for name in once:
        if value.count(name) != 1:
            raise _bad(p, f"{where} must contain {name} exactly once, as an "
                          "element of its own")
    for name in optional:
        if value.count(name) > 1:
            raise _bad(p, f"{where} must contain {name} at most once")
    return tuple(value)


def _voices(value, where: str, p: Path) -> MappingProxyType:
    found = _voice_mapping(value, where, ("female", "male"), p)
    if not found:
        raise _bad(p, f"{where} must name a female or a male voice")
    for gender, name in found.items():
        if not isinstance(name, str) or not VOICE_NAME.match(name):
            raise _bad(p, f"{where}.{gender} must be a plain name (letters, "
                          "digits, _ - .; no leading dash)")
    return MappingProxyType(dict(found))


def _positive(value, where: str, p: Path, most: float = math.inf) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not (0 < value <= most) or value == math.inf):
        limit = "" if most == math.inf else f" and at most {most:g}"
        raise _bad(p, f"{where} must be a number above 0{limit}")
    return float(value)


def parse_voice(value, p: Path) -> VoiceSite:
    """The `voice:` section. As with `capture:`, messages never quote a
    command or a path."""
    voice = _voice_mapping(value, "voice:", _VOICE_KEYS, p)
    free = _voice_mapping(voice.get("free"), "voice.free", _FREE_KEYS, p)
    file_command = free.get("file_command")
    engine = VoiceEngine(
        command=_voice_command(free.get("command"), "voice.free.command", p,
                               once=("{voice}",), optional=("{session}",)),
        file_command=() if file_command is None else _voice_command(
            file_command, "voice.free.file_command", p,
            once=("{voice}", "{out}"), optional=("{session}",)),
        voices=_voices(free.get("voices"), "voice.free.voices", p))
    paid = None
    if voice.get("paid") is not None:
        raw = _voice_mapping(voice["paid"], "voice.paid", _PAID_KEYS, p)
        service = raw.get("service")
        if (not isinstance(service, str) or not service.strip()
                or not service.isprintable()
                or len(service) > _SERVICE_MAX_CHARS):
            raise _bad(p, "voice.paid.service must be a short name to show")
        cap = raw.get("max_usd_per_session")
        paid = VoiceEngine(
            service=service.strip(),
            command=_voice_command(
                raw.get("command"), "voice.paid.command", p,
                once=("{voice}",), optional=("{session}",)),
            check_command=_voice_command(
                raw.get("check_command"), "voice.paid.check_command", p),
            voices=_voices(raw.get("voices"), "voice.paid.voices", p),
            usd_per_1k_chars=_positive(raw.get("usd_per_1k_chars"),
                                       "voice.paid.usd_per_1k_chars", p),
            max_usd_per_session=None if cap is None else _positive(
                cap, "voice.paid.max_usd_per_session", p))
    cwd = voice.get("cwd")
    if cwd is not None and (not isinstance(cwd, str)
                            or not cwd.startswith(("/", "~"))):
        raise _bad(p, "voice.cwd must be an absolute path or start with ~")
    keeps = voice.get("keeps", "content")
    if keeps not in _KEEPS:
        raise _bad(p, f"voice.keeps must be one of: {', '.join(_KEEPS)}")
    return VoiceSite(
        free=engine, paid=paid, cwd=cwd or "", keeps=keeps,
        timeout_s=_positive(voice.get("timeout_s", 180), "voice.timeout_s", p,
                            _VOICE_MAX_TIMEOUT_S))
def parse_webui(value, p: Path) -> WebuiConfig:
    """The `webui:` section."""
    if not isinstance(value, dict):
        raise _bad(p, "webui: must be a mapping")
    unknown = [str(k) for k in value if k not in WebuiConfig.model_fields]
    if unknown:
        raise _bad(p, f"webui: has unknown key(s): {', '.join(unknown)}")
    minutes = value.get("idle_unload_minutes")
    if minutes is False:
        minutes = "off"          # YAML reads a bare `off` as false
    if not (minutes is None or minutes == "off"
            or (type(minutes) is int and 1 <= minutes <= 1440)):
        raise _bad(p, "webui.idle_unload_minutes must be a whole number of "
                      "minutes, 1 to 1440, or off")
    font = value.get("font_file")
    if font is not None and (not isinstance(font, str) or not font.startswith(("/", "~"))):
        raise _bad(p, "webui.font_file must be an absolute path or start with ~")
    return WebuiConfig(idle_unload_minutes=minutes, font_file=font)


def _download_dir(value, p: Path) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or not value.startswith(("/", "~")):
        raise _bad(p, "download_dir must be an absolute path or start with ~")
    return value


def read_site(path: Path | None = None) -> Site:
    """Parse the site file. No file = an empty Site; anything unusable raises
    SiteConfigError."""
    p = path or site_path()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        if p.is_symlink():
            raise _bad(p, "is a symlink to a file that does not exist") from None
        return Site()
    except (OSError, UnicodeDecodeError) as e:
        raise _bad(p, f"cannot be read ({type(e).__name__})") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        at = f" at line {mark.line + 1}" if mark else ""
        raise _bad(p, f"is not valid YAML{at}") from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise _bad(p, f"must be a mapping with any of: {', '.join(_TOP_KEYS)}")
    unknown = [repr(str(k)) for k in raw if k not in _TOP_KEYS]
    if unknown:
        raise _bad(p, f"unknown key(s) {', '.join(unknown)} "
                      f"(known: {', '.join(_TOP_KEYS)})")

    hosts: dict[str, str] = {}
    for key, profile in _section(p, raw, "hosts").items():
        host = short_host(str(key))
        if not host:
            raise _bad(p, "hosts: has an empty host name")
        if host in hosts:
            raise _bad(p, f"hosts: names {host} more than once")
        if not isinstance(profile, str) or not profile:
            raise _bad(p, f"hosts.{host} must be a profile name")
        hosts[host] = profile
    backends = {str(name): parse_backend(str(name), value, p)
                for name, value in _section(p, raw, "backends").items()}
    capture = raw.get("capture")
    voice = raw.get("voice")
    webui = raw.get("webui")
    return Site(hosts=hosts, backends=backends, raw=raw, exists=True,
                download_dir=_download_dir(raw.get("download_dir"), p),
                capture=None if capture is None else parse_capture(capture, p),
                voice=None if voice is None else parse_voice(voice, p),
                guidance=_guidance(p, raw.get("guidance")),
                webui=None if webui is None else parse_webui(webui, p),
                has_comments=any(line.lstrip().startswith("#") or " #" in line
                                 for line in text.splitlines()))


def merge(cfg: PipelineConfig, site: Site, path: Path | None = None) -> None:
    """Lay `site` over `cfg` in place."""
    try:
        cfg.apply_site(site.hosts, site.backends,
                       download_dir=site.download_dir, capture=site.capture,
                       voice=site.voice, webui=site.webui)
    except ValueError as e:
        raise _bad(path or site_path(),
                   f"{e}. Fix the entry, or run `luxe site profile <name>` on "
                   "that host") from None
    cfg._site_guidance = list(site.guidance)
    for note in cfg._site_notes:
        logger.debug("%s", note)


def load_chat_config(path: str | Path) -> PipelineConfig:
    """`load_config(path)` with the site file merged in (chat-only)."""
    cfg = load_config(path)
    merge(cfg, read_site())
    return cfg


def write_site(raw: dict, path: Path | None = None) -> Path:
    """Replace the site file atomically (temp file beside it + `os.replace`).
    A symlinked file is rewritten where it points, and keeps its mode; a new
    one is private (0600, mkstemp's default)."""
    p = (path or site_path()).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".site.", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(raw, f, sort_keys=False, allow_unicode=True)
        if p.exists():
            os.chmod(tmp, p.stat().st_mode & 0o777)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p
