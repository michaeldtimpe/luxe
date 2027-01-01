"""This repository is public: nothing in it may name the owner's private infrastructure.

On 2026-12-31 a sweep found a NAS path with an account name, two LAN addresses, a home path with a
login name (63 times, most of them in one acceptance artifact) and a personal mail address in prose.
None of it was needed: a report reads the same with "the backup NAS" or "/Users/USER".

The rule this test keeps: an address, a home path, a tailnet name or a mail address in a tracked text
file has to be one of the made-up ones below. Use those, or add another made-up one here. Host
nicknames are not checked here (older reports have them); the config's are in test_site_profiles.py.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Made-up names the tests and docs may use.
HOME_NAMES = {"USER", "x", "real", "me", "somebody-else", "someone-else", "runner", "Shared"}
LAN = {"192.168.1.10", "192.168.1.20", "192.168.0.0", "100.64.0.0", "100.64.0.5"}
MAIL_DOMAINS = {"example.com", "e.com", "github.com", "anthropic.com", "users.noreply.github.com"}

RULES = {
    "a home path with a login name": (
        re.compile(r"/Users/([A-Za-z0-9_.-]+)"), lambda m: m[1] not in HOME_NAMES),
    "a private or tailnet address": (
        # 10.x is left out: four-part version numbers look the same.
        re.compile(r"(?<![\d.])((?:192\.168|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3})(?![\d.])"),
        lambda m: m[1] not in LAN),
    "a tailnet name": (
        re.compile(r"(?i)\b([a-z0-9-]+(?:\.[a-z0-9-]+)*)\.ts\.net\b"),
        lambda m: "example" not in m[1].lower() and not m[1].lower().endswith(".tailnet")),
    "a mail address": (
        re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"),
        lambda m: m[1].lower() not in MAIL_DOMAINS and not m[1].lower().endswith((".local", ".lan", ".internal"))
        and re.fullmatch(r"[a-z0-9.-]+\.(com|net|org|io|dev|me|us)", m[1].lower()) is not None),
    "a home folder on a NAS": (re.compile(r"/volume\d+/homes/\S+"), lambda m: True),
}
SKIP = {"uv.lock"}


def tracked_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("not a git checkout")
    return [ROOT / name for name in out.stdout.decode().split("\0") if name and name not in SKIP]


def findings(text: str) -> list[tuple[str, str]]:
    return [(what, m[0]) for what, (pattern, bad) in RULES.items() for m in pattern.finditer(text) if bad(m)]


def test_no_private_infrastructure_in_tracked_files():
    found = []
    for path in tracked_files():
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue                                   # binary, or deleted in the working tree
        for what, hit in findings(text):
            found.append(f"{path.relative_to(ROOT)}: {what}: {hit}")
    assert not found, "use a made-up value (see this test's lists):\n" + "\n".join(sorted(set(found))[:40])


@pytest.mark.parametrize("text", [
    "see /Users/" + "jdoe/Downloads/luxe", "reachable at 192.168." + "100.85:8000", "ssh host.tailab12cd.ts" + ".net",
    "mail j.doe@" + "gmail.com", "nas:/volume1/" + "homes/admin/backups", "tailnet peer 100.101." + "5.9",
])
def test_the_rules_catch_the_kinds_that_were_found(text):
    assert findings(text)


@pytest.mark.parametrize("text", [
    "/Users/USER/Downloads", "http://bighost.example.ts.net:8000", "http://bighost.tailnet.ts.net:8000", "192.168.1.10",
    "the tailnet range 100.64.0.0/10", "t@example.com", "git@github.com:owner/repo.git", "version 10.2.31.4 of it",
    "user@host.local", "nas1:/volume1/media",
])
def test_the_made_up_values_pass(text):
    assert not findings(text)
