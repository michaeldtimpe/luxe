"""`voice:` of the private site file: the operator's own speak program.

Nothing here runs a program; "speaker" is a placeholder name.
"""

from __future__ import annotations

import dataclasses
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from luxe import sitefile
from luxe.config import PipelineConfig, load_config

SECRETISH = "private-speaker-xyz"

GOOD = {
    "cwd": "~/tools/speaker",
    "keeps": "metadata",
    "timeout_s": 120,
    "free": {
        "command": ["speaker", "--voice", "{voice}"],
        "file_command": ["speaker", "--voice", "{voice}", "--out", "{out}"],
        "voices": {"female": "voice-a", "male": "voice-b"},
    },
    "paid": {
        "service": "Example Speech",
        "command": ["speaker", "--cloud", "--voice", "{voice}",
                    "--tag", "{session}"],
        "check_command": ["speaker", "--check-key"],
        "voices": {"female": "voice-c", "male": "voice-d"},
        "usd_per_1k_chars": 0.04,
        "max_usd_per_session": 0.50,
    },
}


@pytest.fixture()
def site(tmp_path):
    def read(text):
        p = tmp_path / "site.yaml"
        p.write_text(text)
        return sitefile.read_site(p)
    return read


def _text(**changes) -> str:
    """GOOD with `section__key=value` changes; the value `DROP` removes."""
    data = yaml.safe_load(yaml.safe_dump(GOOD))
    for dotted, value in changes.items():
        *parents, key = dotted.split("__")
        node = data
        for parent in parents:
            node = node[parent]
        if value == "DROP":
            del node[key]
        else:
            node[key] = value
    return yaml.safe_dump({"voice": data})


def test_the_good_example_reaches_the_config(site):
    cfg = PipelineConfig()
    sitefile.merge(cfg, site(_text()))
    v = cfg.voice
    assert v.cwd == "~/tools/speaker" and v.keeps == "metadata"
    assert v.timeout_s == 120
    assert v.free.command == ("speaker", "--voice", "{voice}")
    assert v.free.voices == {"female": "voice-a", "male": "voice-b"}
    assert v.paid.service == "Example Speech"
    assert v.paid.check_command == ("speaker", "--check-key")
    assert v.paid.usd_per_1k_chars == 0.04
    assert v.paid.max_usd_per_session == 0.5
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.keeps = "none"


def test_defaults_and_optional_parts(site):
    v = site("voice:\n  free:\n    command: [speaker, '{voice}']\n"
             "    voices: {male: voice-b}\n").voice
    assert v.keeps == "content" and v.timeout_s == 180 and v.cwd == ""
    assert v.paid is None and v.free.file_command == ()


def test_paid_needs_no_cap_of_its_own(site):
    v = site(_text(paid__max_usd_per_session="DROP")).voice
    assert v.paid.max_usd_per_session is None
    assert v.paid.usd_per_1k_chars == 0.04


def test_without_a_section_the_config_has_no_voice(site):
    cfg = PipelineConfig()
    sitefile.merge(cfg, site("voice:\n"))
    assert cfg.voice is None


def test_argv_replaces_whole_elements_only(site):
    v = site(_text()).voice
    assert v.free.argv("female") == ["speaker", "--voice", "voice-a"]
    assert v.free.argv("male", out="/tmp/a b/{voice}.wav") == [
        "speaker", "--voice", "voice-b", "--out", "/tmp/a b/{voice}.wav"]
    assert v.paid.argv("male", session="s-1") == [
        "speaker", "--cloud", "--voice", "voice-d", "--tag", "s-1"]
    # the template is not consumed
    assert v.free.command[-1] == "{voice}"


@pytest.mark.parametrize("engine, kwargs", [
    ("free", {"gender": "robot"}),
    ("paid", {"gender": "female"}),                      # no session id
    ("paid", {"gender": "female", "session": "--x"}),
    ("paid", {"gender": "female", "session": "s", "out": "/tmp/a"}),
    ("free", {"gender": "female", "out": "-rf"}),
])
def test_argv_refuses_what_it_cannot_build(site, engine, kwargs):
    with pytest.raises(ValueError):
        getattr(site(_text()).voice, engine).argv(**kwargs)


_P = SECRETISH
_BAD = [
    ("voice: " + _P + "\n", "mapping"),
    (_text(speed=2), "speed"),
    (_text(free="DROP"), "free"),
    (_text(free=[_P]), "free"),
    (_text(free__extra=1), "extra"),
    (_text(free__service="x"), "service"),
    (_text(paid__file_command=[_P, "{voice}", "{out}"]), "file_command"),
    (_text(paid=_P), "paid"),
    (_text(paid__extra=1), "extra"),
    (_text(free__voices__robot="r"), "robot"),
    (_text(free__command="DROP"), "command"),
    (_text(free__command=_P), "non-empty list"),
    (_text(free__command=[]), "non-empty list"),
    (_text(free__command=[_P, 3, "{voice}"]), "non-empty list"),
    (_text(free__command=[_P, "a\0b", "{voice}"]), "non-empty list"),
    (_text(free__command=["{voice}", _P]), "program"),
    (_text(free__command=["", "{voice}"]), "program"),
    (_text(free__command=[_P]), "{voice}"),
    (_text(free__command=[_P, "{voice}", "{voice}"]), "{voice}"),
    (_text(free__command=[_P, "--v={voice}"]), "placeholder"),
    (_text(free__command=[_P, "{voice}", "{model}"]), "placeholder"),
    (_text(free__command=[_P, "{voice}", "{out}"]), "{out}"),
    (_text(paid__command=[_P, "{voice}", "{session}", "{session}"]), "{session}"),
    (_text(paid__command=[_P, "{voice}", "{out}"]), "{out}"),
    (_text(paid__check_command=[_P, "{voice}"]), "check_command"),
    (_text(paid__check_command="DROP"), "check_command"),
    (_text(free__file_command=[_P, "{voice}"]), "{out}"),
    (_text(free__file_command=[_P, "{voice}", "{out}", "{out}"]), "{out}"),
    (_text(free__file_command=[_P, "{out}"]), "{voice}"),
    (_text(free__voices="DROP"), "voices"),
    (_text(free__voices={}), "voices"),
    (_text(free__voices={"female": "-x"}), "voices.female"),
    (_text(free__voices={"female": "a b"}), "voices.female"),
    (_text(free__voices={"female": "a/b"}), "voices.female"),
    (_text(free__voices={"female": "a\n"}), "voices.female"),
    (_text(free__voices={"female": 3}), "voices.female"),
    (_text(keeps="all"), "keeps"),
    (_text(timeout_s=0), "timeout_s"),
    (_text(timeout_s=10**9), "timeout_s"),
    (_text(timeout_s=float("nan")), "timeout_s"),
    (_text(timeout_s="5"), "timeout_s"),
    (_text(timeout_s=True), "timeout_s"),
    (_text(cwd="tools/" + _P), "cwd"),
    (_text(cwd=[_P]), "cwd"),
    (_text(paid__service="DROP"), "service"),
    (_text(paid__service="a\nb"), "service"),
    (_text(paid__usd_per_1k_chars="DROP"), "usd_per_1k_chars"),
    (_text(paid__usd_per_1k_chars=0), "usd_per_1k_chars"),
    (_text(paid__max_usd_per_session=0), "max_usd_per_session"),
    (_text(paid__max_usd_per_session=float("inf")), "max_usd_per_session"),
]


@pytest.mark.parametrize("text, says", _BAD,
                         ids=[f"{i}-{says}" for i, (_, says) in enumerate(_BAD)])
def test_a_bad_section_is_named_and_the_command_is_not_quoted(site, text, says):
    with pytest.raises(sitefile.SiteConfigError) as e:
        site(text)
    message = str(e.value)
    assert "site.yaml" in message and "voice" in message and says in message
    for private in (SECRETISH, "--cloud", "--check-key", "tools/"):
        assert private not in message


# --- private only --------------------------------------------------------------

def test_a_public_config_cannot_set_voice(tmp_path):
    """Ignored, not refused: what a `capture:` key there gets."""
    cfg = PipelineConfig.model_validate({"voice": GOOD, "_voice": GOOD})
    assert cfg.voice is None and cfg.capture is None
    p = tmp_path / "chat.yaml"
    p.write_text(yaml.safe_dump({"voice": GOOD}))
    assert load_config(p).voice is None


def test_luxe_site_shows_presence_but_no_command():
    from click.testing import CliRunner

    from luxe.cli import main
    p = sitefile.site_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    res = CliRunner().invoke(main, ["site"])
    assert res.exit_code == 0 and "voice     none" in res.output
    p.write_text(_text())
    res = CliRunner().invoke(main, ["site"])
    assert res.exit_code == 0, res.output
    assert "voice     free + paid  (keeps: metadata)" in res.output
    for private in ("speaker", "--cloud", "--check-key", "voice-a",
                    "Example Speech"):
        assert private not in res.output
    p.write_text(_text(paid="DROP"))
    res = CliRunner().invoke(main, ["site"])
    assert "voice     free  (keeps: metadata)" in res.output


def test_the_maintain_path_never_imports_voice():
    src = Path(__file__).resolve().parents[1] / "src"
    code = (f"import sys; sys.path.insert(0, {str(src)!r}); import luxe.maintain; "
            "print([m for m in sys.modules if m.startswith('luxe.voice')])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, check=True, timeout=60)
    assert out.stdout.strip() == "[]"
