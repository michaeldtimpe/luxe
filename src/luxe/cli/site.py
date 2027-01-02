"""`luxe site`: show and edit the private site file (`luxe/sitefile.py`) —
this host's profile, the private backends and the guidance lines.

Reads the chat config with the plain `load_config`, not `_chat_cfg`: a mapping
to a profile that does not exist stops `_chat_cfg`, and this is the command
that repairs it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import click
from rich.markup import escape

from luxe import config as config_mod
from luxe import sitefile
from luxe.cli import _common
from luxe.cli._common import console, main


def _die(message: str) -> None:
    console.print(f"[red]✗ {escape(message)}[/]")
    sys.exit(2)


def _read() -> sitefile.Site:
    try:
        return sitefile.read_site()
    except sitefile.SiteConfigError as e:
        _die(str(e))
        raise AssertionError("unreachable") from e


def _write(site: sitefile.Site) -> None:
    try:
        p = sitefile.write_site(site.raw)
    except OSError as e:
        _die(f"could not write {sitefile.site_path()}: {e}")
        return
    console.print(f"[green]✓[/] wrote {escape(str(p))}", soft_wrap=True)
    if site.has_comments:
        console.print("[yellow]· comments in the old file were not kept[/]")


def _section(site: sitefile.Site, name: str) -> dict:
    """The raw section to edit (`hosts:` with nothing under it reads as None)."""
    if not site.raw.get(name):
        site.raw[name] = {}
    return site.raw[name]


@main.group("site", invoke_without_command=True)
@click.pass_context
def site_group(ctx):
    """Show this host's profile and the private backends.

    `configs/chat.yaml` says what each class of machine runs (`profiles:`);
    the site file says which class this machine is."""
    if ctx.invoked_subcommand is not None:
        return
    site = _read()
    host = config_mod.short_hostname()
    profiles = config_mod.load_config(_common._default_chat_config()).profiles
    known = ", ".join(profiles) or "none in this config"

    def row(label: str, text: str) -> None:
        console.print(f"{label:<10}{escape(text)}", soft_wrap=True)

    row("site file", str(sitefile.site_path())
        + ("" if site.exists else "  (does not exist yet)"))
    row("host", host or "(unknown)")
    profile = site.hosts.get(host)
    if profile in profiles:
        row("profile", f"{profile}  (main {profiles[profile].main})")
    elif profile:
        row("profile", f"{profile}  (not defined; known: {known})")
    else:
        row("profile", f"none  (known: {known})")
    if profile not in profiles and profiles:
        console.print("[yellow]· set it with `luxe site profile <name>`[/]")
    if not site.backends:
        row("backends", "none")
    for name, entry in site.backends.items():
        row("backend", f"{name}  {entry.base_url}"
            + (f"  key from ${entry.api_key_env}" if entry.api_key_env else ""))
    if site.download_dir:
        row("downloads", site.download_dir)
    # The program name only: the rest of the command line is private.
    row("capture", Path(site.capture.command[0]).name if site.capture else "none")
    # Presence only: the commands, voices and service name are not shown.
    v = site.voice
    row("voice", f"free{' + paid' if v.paid else ''}  (keeps: {v.keeps})"
        if v else "none")
    n = len(site.guidance)
    row("guidance", f"{n} line{'' if n == 1 else 's'}" if n else "none")
    minutes = site.webui.idle_unload_minutes if site.webui else None
    font = site.webui.font_file if site.webui else None
    row("web UI", ("idle unload not set" if minutes is None else
        "idle unload off" if minutes == "off" else f"idle unload {minutes} min")
        # The file's name only, like the capture program.
        + (f", font {Path(font).name}" if font else ""))


@site_group.command("profile")
@click.argument("name")
def site_profile_cmd(name: str):
    """Give THIS host the profile NAME in the site file."""
    profiles = config_mod.load_config(_common._default_chat_config()).profiles
    if not profiles:
        _die("the chat config in use defines no profiles: "
             f"({_common._default_chat_config()})")
    if name not in profiles:
        _die(f"unknown profile {name!r}. Known: {', '.join(profiles)}.")
    host = config_mod.short_hostname()
    if not host:
        _die("this machine has no readable hostname")
    site = _read()
    hosts = _section(site, "hosts")
    # Drop other spellings of this host ("BigHost.local"), or the file would
    # name it twice.
    for key in [k for k in hosts
                if k != host and sitefile.short_host(str(k)) == host]:
        del hosts[key]
    hosts[host] = name
    _write(site)
    console.print(f"[dim]· {escape(host)} → {escape(name)} "
                  f"(main {escape(profiles[name].main)})[/]")


@site_group.command("backend")
@click.argument("name")
@click.option("--url", required=True, help="Base URL, e.g. http://somehost:8000")
@click.option("--api-key-env", default=None,
              help="NAME of the environment variable holding the key (never the key).")
@click.option("--timeout-s", type=float, default=None, help="Read timeout.")
@click.option("--stall-timeout-s", type=float, default=None,
              help="Give up after this long without progress.")
def site_backend_cmd(name: str, url: str, api_key_env: str | None,
                     timeout_s: float | None, stall_timeout_s: float | None):
    """Add the private backend NAME, or replace it as a whole."""
    given = {"base_url": url, "api_key_env": api_key_env,
             "timeout_s": timeout_s, "stall_timeout_s": stall_timeout_s}
    entry = {k: int(v) if isinstance(v, float) and v.is_integer() else v
             for k, v in given.items() if v is not None}
    site = _read()
    try:
        sitefile.parse_backend(name, entry, sitefile.site_path())
    except sitefile.SiteConfigError as e:
        _die(str(e))
    _section(site, "backends")[name] = entry
    _write(site)
