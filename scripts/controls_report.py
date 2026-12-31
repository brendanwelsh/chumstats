"""What his hands do in good games and bad ones. Runs on the PC, read only.

Joins controls.db (controller_log.py) with the car data in chumstats.db. For each
match since logging began: boost, powerslide, brake and jump habits; then the games
split by result and by score per minute.

    python scripts/controls_report.py [--me STEAM_ID] [--limit 60] [--json out.json]

Binds measured 12/30/2026 from live data: R1 boost, L1 powerslide. L2 brake and
cross jump are the game's defaults.
"""
import argparse
import json
import os
import sqlite3
import statistics as st
import sys
from bisect import bisect_left, bisect_right
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "chumstats"))
from controller_log import BUTTONS, unpack_chunk  # noqa: E402

R1, L1, CROSS = BUTTONS["r1"], BUTTONS["l1"], BUTTONS["cross"]
BRAKE = 40          # L2 travel of 255 that counts as braking
STOPS = {"GoalScored", "MatchEnded", "GoalReplayStart", "CountdownBegin", "MatchDestroyed"}


def low_priority():
    if os.name == "nt":
        import ctypes
        k = ctypes.WinDLL("kernel32")
        k.GetCurrentProcess.restype = ctypes.c_void_p
        k.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        k.SetPriorityClass(k.GetCurrentProcess(), 0x40)
        k.SetPriorityClass(k.GetCurrentProcess(), 0x00100000)


def presses(inputs, held):
    """[(down, up)] for a test on one input row."""
    out, start = [], None
    for r in inputs:
        h = held(r)
        if h and start is None:
            start = r[0]
        elif not h and start is not None:
            out.append((start, r[0]))
            start = None
    return out


def live_spans(events):
    spans, start = [], None
    for t, ev in events:
        if ev == "RoundStarted":
            start = t
        elif ev in STOPS and start is not None:
            spans.append((start, t))
            start = None
    return spans


def match_numbers(inputs, ticks, events):
    """inputs: rows from unpack_chunk; ticks: (t, player dict); events: (t, name)."""
    spans = live_spans(events)
    inside = lambda t: any(a <= t <= b for a, b in spans)  # noqa: E731
    ticks = [(t, p) for t, p in ticks if inside(t) and p.get("bHasCar")]
    if len(ticks) < 1500 or not inputs:
        return None
    ts, it = [t for t, _ in ticks], [r[0] for r in inputs]
    minutes = len(ticks) / 30 / 60
    at_tick = lambda t: ticks[max(0, bisect_right(ts, t) - 1)][1]  # noqa: E731

    held = empty = fast = 0
    for t, p in ticks:
        i = bisect_right(it, t) - 1
        if i >= 0 and inputs[i][7] & R1:
            held += 1
            empty += not p.get("Boost") and not p.get("bBoosting")
            fast += bool(p.get("bSupersonic"))
    down = lambda ps: [p for p in ps if inside(p[0])]  # noqa: E731
    boost = down(presses(inputs, lambda r: r[7] & R1))
    slide = down(presses(inputs, lambda r: r[7] & L1))
    brake = down(presses(inputs, lambda r: r[5] >= BRAKE))
    jump = down(presses(inputs, lambda r: r[7] & CROSS))
    ground = [s for s in slide if at_tick(s[0]).get("bOnGround")]
    bt = [b[0] for b in brake]
    gaps, with_boost, steer = [], 0, []
    for a, b in ground:
        i = bisect_left(bt, a - 0.6)
        near = [x - a for x in bt[i:i + 4] if abs(x - a) <= 0.6]
        if near:
            gaps.append(min(near, key=abs))
        r = inputs[max(0, bisect_right(it, a + 0.03) - 1)]
        with_boost += bool(r[7] & R1)
        steer.append(abs(r[1] - 128) / 128)
    n = {
        "boost held, share of play %": 100 * held / len(ticks),
        "boost held while empty %": 100 * empty / max(1, held),
        "boost held at top speed %": 100 * fast / max(1, held),
        "boost presses per min": len(boost) / minutes,
        "slides per min": len(ground) / minutes,
        "brakes per min": len(brake) / minutes,
        "jumps per min": len(jump) / minutes,
    }
    if len(ground) >= 5:
        n |= {
            "slide length s": st.median(b - a for a, b in ground),
            "slide speed at press": st.mean(at_tick(a).get("Speed", 0) for a, _ in ground),
            "steering at slide %": 100 * st.mean(steer),
            "slides with boost held %": 100 * with_boost / len(ground),
            "slides with a brake %": 100 * len(gaps) / len(ground),
        }
    if len(gaps) >= 3:
        n["brake after slide press, ms"] = 1000 * st.median(gaps)
    if len(brake) >= 5:
        n["brake length s"] = st.median(b - a for a, b in brake)
    return n


def table(title, good, bad):
    print(f"\n{title}: {len(good)} vs {len(bad)}")
    for k in good[0]["n"] if good else ():
        x = [m["n"][k] for m in good if k in m["n"]]
        y = [m["n"][k] for m in bad if k in m["n"]]
        if len(x) < 3 or len(y) < 3:
            continue
        se = (st.variance(x) / len(x) + st.variance(y) / len(y)) ** 0.5 or 1
        print(f"  {k:32}{st.mean(x):8.1f}{st.mean(y):8.1f}  z {(st.mean(x) - st.mean(y)) / se:+.1f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--me", default="76561197985273611")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--json")
    a = ap.parse_args()
    low_priority()
    base = Path(os.environ.get("LOCALAPPDATA", ".")) / "chumstats"
    ro = lambda p: sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)  # noqa: E731
    pad, db = ro(base / "controls.db"), ro(base / "chumstats.db")
    first = pad.execute("SELECT min(t0) FROM chunks").fetchone()[0]
    if first is None:
        print("no controller data yet")
        return
    games = db.execute(
        "SELECT m.id, m.started_at, m.ended_at, m.winner_team_num = s.team_num, s.score, s.goals, s.touches"
        " FROM matches m JOIN match_player_stats s ON s.match_id = m.id"
        " WHERE s.primary_id LIKE ? AND m.is_online = 1 AND m.started_at >= ?"
        " ORDER BY m.started_at DESC LIMIT ?", (f"%|{a.me}|%", first - 60, a.limit)).fetchall()
    done = []
    for mid, t0, t1, won, score, goals, touches in games:
        inputs = [r for c0, d in pad.execute(
            "SELECT t0, data FROM chunks WHERE t1 >= ? AND t0 <= ? ORDER BY t0", (t0 - 30, t1 + 30))
            for r in unpack_chunk(c0, d)]
        ticks, events = [], []
        for ev, t, p in db.execute(
                "SELECT event, received_at, payload FROM raw_events WHERE match_id = ? ORDER BY id", (mid,)):
            if ev != "UpdateState":
                events.append((t, ev))
                continue
            d = json.loads(p)
            if (d.get("Game") or {}).get("bReplay"):
                continue
            me = next((x for x in d.get("Players") or [] if a.me in x.get("PrimaryId", "")), None)
            if me:
                ticks.append((t, me))
        n = match_numbers(inputs, ticks, events)
        if n:
            done.append({"id": mid, "won": bool(won), "rate": score / max(1, len(ticks) / 1800), "n": n})
    print(len(done), "games with controller data")
    if a.json:
        Path(a.json).write_text(json.dumps(done))
    if len(done) == 1:
        for k, v in done[0]["n"].items():
            print(f"  {k:32}{v:8.1f}")
    if len(done) >= 6:
        table("won vs lost", [m for m in done if m["won"]], [m for m in done if not m["won"]])
        mid = st.median(m["rate"] for m in done)
        table("higher score per min vs lower", [m for m in done if m["rate"] > mid],
              [m for m in done if m["rate"] <= mid])


if __name__ == "__main__":
    main()
