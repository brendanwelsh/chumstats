"""Chumstats tray launcher (Windows, no console window).

Two roles in one entry point:
  - Default: launch the system-tray app.
  - With first arg `--cli`: route into chumstats.cli (used by the tray's
    subprocess invocation when running as a PyInstaller bundle, where
    sys.executable is this very binary).

Double-click this file or run it with the venv's pythonw.exe:

    .venv\\Scripts\\pythonw.exe chumstats-tray.pyw

To auto-start on login, drop a shortcut to this file into ``shell:startup``
(Win+R -> ``shell:startup`` -> paste shortcut).
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running directly from a checkout without `pip install -e .`.
_HERE = Path(__file__).resolve().parent
_SRC = _HERE / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        # Strip the sentinel so argparse in chumstats.cli sees a clean argv.
        sys.argv = [sys.argv[0]] + sys.argv[2:]
        from chumstats.cli import main as cli_main
        raise SystemExit(cli_main())
    # Single instance (2026-12-11): a second launch (Start menu while the Run-key copy is up) exits.
    if sys.platform == "win32":
        import ctypes
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _k32.CreateMutexW.restype = ctypes.c_void_p
        _k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        _mutex = _k32.CreateMutexW(None, False, "Local\\ChumStatsTraySingleton")
        if ctypes.get_last_error() == 183:
            raise SystemExit(0)
    from chumstats.tray import main as tray_main
    raise SystemExit(tray_main())
