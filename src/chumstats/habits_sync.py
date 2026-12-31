"""Work out habits for finished matches on the gaming PC and send them to the site.

    python -m chumstats.habits_sync [--limit 6] [--pause 1.0]

Idle CPU and disk priority, one match at a time. controller_log.py starts it.
habits-sent.json remembers what was sent, so each match is done once.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from . import tray_config
from .controller_log import unpack_chunk
from .habits import VERSION, boost_fix, match_habits


def _idle() -> None:
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32")
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        k.SetPriorityClass(k.GetCurrentProcess(), 0x40)
        k.SetPriorityClass(k.GetCurrentProcess(), 0x00100000)


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)


def read_match(db, pad, mid: str, t0: float, t1: float, me: str) -> dict | None:
    events, ticks, team, playlist = [], {}, None, None
    for ev, t, p in db.execute(
            "SELECT event, received_at, payload FROM raw_events WHERE match_id = ? ORDER BY id", (mid,)):
        if ev != "UpdateState":
            events.append((t, ev))
            continue
        d = json.loads(p)
        if (d.get("Game") or {}).get("bReplay"):
            continue
        playlist = (d.get("Game") or {}).get("PlaylistId", playlist)
        players = d.get("Players") or []
        if team is None:
            team = next((x.get("TeamNum") for x in players if x.get("PrimaryId") == me), None)
        for x in players:
            if x.get("TeamNum") == team and x.get("PrimaryId") != "Unknown|0|0":
                ticks.setdefault(x["PrimaryId"], []).append((t, x))
    inputs = []
    if pad is not None:
        inputs = [r for c0, d in pad.execute(
            "SELECT t0, data FROM chunks WHERE t1 >= ? AND t0 <= ? ORDER BY t0", (t0 - 30, t1 + 30))
            for r in unpack_chunk(c0, d)]
    h = match_habits(events, ticks, inputs, me)
    if h:
        fixes = {pid: f for pid, t in ticks.items() if (f := boost_fix(t))}
        h["fix"] = {"players": fixes, "playlist_id": playlist}
    return h


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=6)
    ap.add_argument("--pause", type=float, default=1.0)
    a = ap.parse_args()
    _idle()
    cfg = tray_config.load()
    me, base = cfg.rl_player_primary_id, tray_config.db_path().parent
    if not (cfg.api_key and cfg.remote_url and me):
        print("not set up for uploads")
        return 1
    seen_file = base / "habits-sent.json"
    try:
        seen = json.loads(seen_file.read_text())
    except (OSError, ValueError):
        seen = {}
    if seen.get("v") != VERSION:
        seen = {"v": VERSION, "ids": []}
    done = set(seen["ids"])
    db = _ro(tray_config.db_path())
    pad = _ro(base / "controls.db") if (base / "controls.db").exists() else None
    todo = [r for r in db.execute(
        "SELECT id, started_at, ended_at FROM matches WHERE is_online = 1 AND ended_at < ?"
        " ORDER BY started_at DESC", (time.time() - 20,)) if r[0] not in done][:a.limit]
    sent = 0
    for mid, t0, t1 in todo:
        h = read_match(db, pad, mid, t0, t1, me)
        if h:
            req = Request(cfg.remote_url.rstrip("/") + "/api/v1/habits",
                          data=json.dumps({"match_id": mid, "habits": h}).encode(),
                          headers={"Content-Type": "application/json", "X-Chumstats-Key": cfg.api_key})
            try:
                with urlopen(req, timeout=15) as r:
                    r.read()
                sent += 1
            except HTTPError as e:
                if e.code != 409:
                    raise
                # The site does not have this match yet. Try again next time,
                # unless it is old enough that it never will.
                if t1 > time.time() - 3 * 86400:
                    continue
        done.add(mid)
        seen["ids"] = sorted(done)
        tmp = seen_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(seen))
        tmp.replace(seen_file)
        time.sleep(a.pause)
    print(f"looked at {len(todo)}, sent {sent}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
