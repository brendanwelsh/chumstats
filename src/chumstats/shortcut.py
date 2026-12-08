"""Windows Start menu entry for the tray app, so it can be found with Search.

Closing the tray used to leave no way back short of digging out
chumstats-tray.pyw. On every tray start we (re)write a per-user Start menu
shortcut named "ChumStats" with the brand icon; Windows Search indexes the
Start menu, so Win key + "chum stats" finds it. No admin rights needed.

The shortcut runs the same command as the login autostart entry. Launching it
while the tray is already running opens the web UI instead of a second copy
(see tray.main).
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from . import autostart

log = logging.getLogger("chumstats.tray")

SHORTCUT_NAME = "ChumStats"
_LOGO = Path(__file__).resolve().parent / "overlay" / "brand" / "chum-logo.png"


def _start_menu_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def _icon_path() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "chumstats" / "chumstats.ico"


def _ensure_icon() -> Path | None:
    ico = _icon_path()
    if not _LOGO.exists():
        return ico if ico.exists() else None
    if ico.exists() and ico.stat().st_mtime >= _LOGO.stat().st_mtime:
        return ico
    try:
        from PIL import Image
        ico.parent.mkdir(parents=True, exist_ok=True)
        Image.open(_LOGO).convert("RGBA").save(
            ico, format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        return ico
    except Exception:
        log.exception("could not build chumstats.ico")
        return None


def _split_command(cmd: str) -> tuple[str, str]:
    """'"exe" "arg"' -> ('exe', '"arg"')."""
    cmd = cmd.strip()
    if cmd.startswith('"'):
        end = cmd.index('"', 1)
        return cmd[1:end], cmd[end + 1:].strip()
    exe, _, rest = cmd.partition(" ")
    return exe, rest.strip()


def ensure_start_menu_shortcut() -> bool:
    """Create or refresh Start Menu\\Programs\\ChumStats.lnk. Returns True on success."""
    if os.name != "nt":
        return False
    target, args = _split_command(autostart._command())
    ico = _ensure_icon()
    lnk = _start_menu_dir() / f"{SHORTCUT_NAME}.lnk"
    workdir = str(Path(args.strip('"')).parent) if args else str(Path(target).parent)

    def q(s: str) -> str:  # PowerShell single-quoted literal
        return "'" + s.replace("'", "''") + "'"

    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut(" + q(str(lnk)) + ");"
        "$s.TargetPath=" + q(target) + ";"
        "$s.Arguments=" + q(args) + ";"
        "$s.WorkingDirectory=" + q(workdir) + ";"
        "$s.Description='ChumStats - Rocket League match tracker';"
        + ("$s.IconLocation=" + q(f"{ico},0") + ";" if ico else "")
        + "$s.Save()"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            check=True, capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        log.info("start menu shortcut ok: %s", lnk)
        return True
    except Exception:
        log.exception("could not write start menu shortcut")
        return False
