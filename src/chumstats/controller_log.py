"""Read-only log of a wired or Bluetooth DualSense while Rocket League runs (Windows).

A separate small process: it opens the pad for shared reading, the way OBS or a
browser does. It never writes to the pad and never touches the game. Each change
is stored with the wall clock, so it lines up with the car data the recorder
already keeps (UpdateState rows in chumstats.db).

    pythonw -m chumstats.controller_log            # run until stopped
    python  -m chumstats.controller_log --probe    # read for 3 s, print, store nothing

Storage: controls.db, table chunks(t0, t1, n, data). `data` is zlib over RECORD
structs: ms since t0, LX, LY, RX, RY, L2, R2, buttons.
"""
from __future__ import annotations

import ctypes
import os
import sqlite3
import struct
import sys
import threading
import time
import zlib
from pathlib import Path

RECORD = struct.Struct("<H6BI")
CHUNK_SECONDS = 10.0
STICK_STEP = 3  # ignore stick noise smaller than this (of 255)
GAME = "rocketleague.exe"
PADS = ("vid_054c&pid_0ce6", "vid_054c&pid_0df2",            # USB: DualSense, Edge
        "vid&0002054c_pid&0ce6", "vid&0002054c_pid&0df2")    # Bluetooth

# Button bits: byte 1 is the d-pad (low 4) and face buttons, byte 2 shoulders etc.
BUTTONS = {"square": 0x10, "cross": 0x20, "circle": 0x40, "triangle": 0x80,
           "l1": 0x100, "r1": 0x200, "l2": 0x400, "r2": 0x800,
           "create": 0x1000, "options": 0x2000, "l3": 0x4000, "r3": 0x8000}


def parse_report(buf: bytes) -> tuple[int, int, int, int, int, int, int] | None:
    """(lx, ly, rx, ry, l2, r2, buttons) from one DualSense input report."""
    if len(buf) < 10:
        return None
    if buf[0] == 0x01 and len(buf) < 70:      # USB
        b = buf[1:]
        return (b[0], b[1], b[2], b[3], b[4], b[5], b[7] | b[8] << 8 | (b[9] & 7) << 16)
    if buf[0] == 0x31 and len(buf) >= 12:     # Bluetooth, full report
        b = buf[2:]
        return (b[0], b[1], b[2], b[3], b[4], b[5], b[7] | b[8] << 8 | (b[9] & 7) << 16)
    if buf[0] == 0x01:                        # Bluetooth, short report
        b = buf[1:]
        return (b[0], b[1], b[2], b[3], b[7], b[8], b[4] | b[5] << 8 | (b[6] & 3) << 16)
    return None


def changed(old, new) -> bool:
    if old is None or old[6] != new[6]:
        return True
    return any(abs(a - b) >= STICK_STEP or (a != b and b in (0, 255))
               for a, b in zip(old[:6], new[:6]))


def unpack_chunk(t0: float, data: bytes):
    """Yield (time, lx, ly, rx, ry, l2, r2, buttons) from a stored chunk."""
    for r in RECORD.iter_unpack(zlib.decompress(data)):
        yield (t0 + r[0] / 1000.0, *r[1:])


class Log:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(path, timeout=10)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("CREATE TABLE IF NOT EXISTS chunks (t0 REAL PRIMARY KEY, t1 REAL, n INTEGER, data BLOB)")
        self.con.commit()
        self.t0 = None
        self.rows: list[bytes] = []
        self.last = None

    def add(self, t: float, state) -> None:
        if self.t0 is not None and not 0 <= t - self.t0 < CHUNK_SECONDS:
            self.flush(t)
        if self.t0 is None:
            self.t0, self.last = t, None  # each chunk starts with a full state
        if changed(self.last, state):
            self.last = state
            self.rows.append(RECORD.pack(int((t - self.t0) * 1000), *state))

    def flush(self, t: float) -> None:
        if self.rows:
            self.con.execute("INSERT OR REPLACE INTO chunks VALUES (?,?,?,?)",
                             (self.t0, max(t, self.t0), len(self.rows),
                              zlib.compress(b"".join(self.rows), 6)))
            self.con.commit()
        self.t0, self.rows = None, []


# ---- Windows only from here ----
if sys.platform == "win32":
    from ctypes import wintypes as w

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    setup = ctypes.WinDLL("setupapi", use_last_error=True)
    hid = ctypes.WinDLL("hid")

    class GUID(ctypes.Structure):
        _fields_ = [("a", w.DWORD), ("b", w.WORD), ("c", w.WORD), ("d", ctypes.c_ubyte * 8)]

    class IFACE(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("guid", GUID), ("flags", w.DWORD), ("res", ctypes.c_void_p)]

    class PROC(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", ctypes.c_void_p),
                    ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD), ("pri", w.LONG),
                    ("flags", w.DWORD), ("exe", w.WCHAR * 260)]

    setup.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setup.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), w.LPCWSTR, w.HWND, w.DWORD]
    setup.SetupDiEnumDeviceInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID),
                                                  w.DWORD, ctypes.POINTER(IFACE)]
    setup.SetupDiGetDeviceInterfaceDetailW.argtypes = [ctypes.c_void_p, ctypes.POINTER(IFACE), ctypes.c_void_p,
                                                       w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    setup.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p]
    k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    k32.Process32FirstW.argtypes = k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROC)]
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, w.BOOL, w.LPCWSTR]
    BAD = ctypes.c_void_p(-1).value

    def now() -> float:
        ft = w.FILETIME()
        k32.GetSystemTimePreciseAsFileTime(ctypes.byref(ft))
        return ((ft.dwHighDateTime << 32 | ft.dwLowDateTime) - 116444736000000000) / 1e7

    def game_running() -> bool:
        snap = k32.CreateToolhelp32Snapshot(2, 0)
        if snap == BAD:
            return False
        try:
            p = PROC()
            p.dwSize = ctypes.sizeof(PROC)
            ok = k32.Process32FirstW(snap, ctypes.byref(p))
            while ok:
                if p.exe.lower() == GAME:
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(p))
        finally:
            k32.CloseHandle(snap)
        return False

    def pad_path() -> str | None:
        g = GUID()
        hid.HidD_GetHidGuid(ctypes.byref(g))
        devs = setup.SetupDiGetClassDevsW(ctypes.byref(g), None, None, 0x12)
        if devs == BAD:
            return None
        try:
            i = 0
            while True:
                f = IFACE()
                f.cbSize = ctypes.sizeof(IFACE)
                if not setup.SetupDiEnumDeviceInterfaces(devs, None, ctypes.byref(g), i, ctypes.byref(f)):
                    return None
                i += 1
                need = w.DWORD()
                setup.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(f), None, 0, ctypes.byref(need), None)
                buf = ctypes.create_string_buffer(need.value)
                ctypes.cast(buf, ctypes.POINTER(w.DWORD))[0] = 8  # sizeof detail struct, 64-bit
                if setup.SetupDiGetDeviceInterfaceDetailW(devs, ctypes.byref(f), buf, need, None, None):
                    path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                    if any(p in path.lower() for p in PADS):
                        return path
        finally:
            setup.SetupDiDestroyDeviceInfoList(devs)

    def reports(path: str, keep_going):
        """Yield (time, state) until the pad goes away or keep_going() is False."""
        h = k32.CreateFileW(path, 0x80000000, 3, None, 3, 0, None)  # read only, shared
        if h == BAD:
            return
        try:
            buf, n = ctypes.create_string_buffer(128), w.DWORD()
            while keep_going():
                if not k32.ReadFile(h, buf, 78, ctypes.byref(n), None):
                    return
                state = parse_report(buf.raw[:n.value])
                if state:
                    yield now(), state
        finally:
            k32.CloseHandle(h)

    def main() -> int:
        if "--probe" in sys.argv:
            path, end, n, seen = pad_path(), time.time() + 3, 0, None
            print("game running:", game_running(), "| pad:", bool(path))
            for _, seen in reports(path, lambda: time.time() < end) if path else ():
                n += 1
            print("reports in 3 s:", n, "| last:", seen)
            return 0 if n else 1
        k32.CreateMutexW(None, False, "chumstats-controller-log")
        if ctypes.get_last_error() == 183:  # already running
            return 0
        base = Path(os.environ["LOCALAPPDATA"]) / "chumstats"
        log = Log(base / "controls.db")
        playing = {"on": game_running()}

        def watch() -> None:
            """Notice the game opening and closing; every 3 minutes of play, and
            once after it closes, send finished matches to the private page."""
            import subprocess
            job, due = None, time.time() + 60
            while True:
                time.sleep(10)
                was, playing["on"] = playing["on"], game_running()
                if was and not playing["on"]:
                    due = time.time() + 30
                elif playing["on"] and due is None:
                    due = time.time() + 180
                if due and time.time() >= due and (job is None or job.poll() is not None):
                    due = None
                    try:
                        job = subprocess.Popen(
                            [sys.executable, "-m", "chumstats.habits_sync"],
                            cwd=str(Path(__file__).resolve().parents[2]),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=0x08000000 | 0x40)
                    except OSError:
                        pass

        threading.Thread(target=watch, daemon=True).start()
        while True:
            path = pad_path() if playing["on"] else None
            if path:
                t = None
                for t, state in reports(path, lambda: playing["on"]):
                    log.add(t, state)
                if t is not None:
                    log.flush(t)
            time.sleep(3)

    if __name__ == "__main__":
        sys.exit(main())
