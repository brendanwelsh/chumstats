"""Driving habits for one match: car data for every game, button data when the
controller log was running. Pure functions, standard library only.

Binds measured from live data 12/30/2026: R1 boost, L1 powerslide. L2 brake and
cross jump are the game's defaults.
"""
from __future__ import annotations

import statistics as st
from bisect import bisect_left, bisect_right

VERSION = 2
BUTTON_BITS = {"boost": 0x200, "slide": 0x100, "jump": 0x20,
               "square": 0x10, "circle": 0x40, "triangle": 0x80, "l3": 0x4000, "r3": 0x8000}
BRAKE = 40              # L2 travel (of 255) that counts as braking
GAP = 12.0              # the log writes a full state every 10 s; longer = pad off
TOGETHER = 0.05         # brake and slide within 50 ms = together
NEAR = 0.5              # a brake further than this from the slide is not part of it
STOPS = {"GoalScored", "MatchEnded", "GoalReplayStart", "CountdownBegin", "MatchDestroyed"}


def live_spans(events, last: float) -> list[tuple[float, float]]:
    spans, start = [], None
    for t, ev in events:
        if ev == "RoundStarted":
            start = t
        elif ev in STOPS and start is not None:
            spans.append((start, t))
            start = None
    if start is not None:
        spans.append((start, last))
    return spans


def presses(rows, held) -> list[tuple[float, float]]:
    out, start = [], None
    prev = None
    for r in rows:
        if start is not None and r[0] - prev > GAP:
            start = None  # the pad went away while held: length unknown
        prev = r[0]
        h = held(r)
        if h and start is None:
            start = r[0]
        elif not h and start is not None:
            out.append((start, r[0]))
            start = None
    return out


def _live(ticks, spans):
    out, k = [], 0
    for t, p in ticks:
        while k < len(spans) and t > spans[k][1]:
            k += 1
        if k == len(spans):
            break
        if t >= spans[k][0]:
            out.append((t, p))
    return out


def car_numbers(ticks) -> dict | None:
    """Boost and slide habits from (time, player) ticks of live play.
    The game leaves Boost out when the tank is empty, so missing means 0."""
    ticks = [(t, p) for t, p in ticks if p.get("bHasCar")]
    if len(ticks) < 1500:
        return None
    s = dict.fromkeys(("t", "empty", "used", "fast_used", "speed", "slides", "brake"), 0.0)
    prev = None
    for t, p in ticks:
        dt = t - prev[0] if prev else 0
        if not prev or not 0 < dt <= 0.3:
            prev = (t, p)
            continue
        q, b, v = prev[1], p.get("Boost") or 0, p.get("Speed") or 0
        pb, pv = q.get("Boost") or 0, q.get("Speed") or 0
        s["t"] += dt
        s["empty"] += dt * (b == 0)
        s["speed"] += dt * v
        if p.get("bBoosting") and pb > b:
            s["used"] += pb - b
            s["fast_used"] += (pb - b) * bool(q.get("bSupersonic"))
        ground = p.get("bOnGround") and not p.get("bOnWall")
        s["slides"] += bool(ground and p.get("bPowersliding") and not q.get("bPowersliding"))
        s["brake"] += dt * bool(ground and not p.get("bPowersliding") and (pv - v) / dt > 70)
        prev = (t, p)
    if s["t"] < 60:
        return None
    m = s["t"] / 60
    return {"minutes": m, "empty": 100 * s["empty"] / s["t"], "used": s["used"] / m,
            "fast": 100 * s["fast_used"] / max(1.0, s["used"]), "speed": s["speed"] / s["t"],
            "slides": s["slides"] / m, "braking": 100 * s["brake"] / s["t"]}


def pad_numbers(inputs, ticks, spans) -> dict | None:
    """Button habits. inputs: controller_log.unpack_chunk rows; ticks: live play."""
    ticks = [(t, p) for t, p in ticks if p.get("bHasCar")]
    if len(ticks) < 1500 or not inputs:
        return None
    ts, it = [t for t, _ in ticks], [r[0] for r in inputs]
    # The log must cover the match, not just its last minute.
    if it[0] > ts[0] + 20 or it[-1] < ts[-1] - 20:
        return None

    def inside(t):
        return any(a <= t <= b for a, b in spans)

    def car(t):
        i = bisect_right(ts, t) - 1
        return ticks[i][1] if i >= 0 and t - ts[i] < 0.2 else None

    def pad(t):
        r = inputs[max(0, bisect_right(it, t) - 1)]
        return r if abs(t - r[0]) <= GAP else None

    held = empty = fast = lock = seen = 0
    for t, p in ticks:
        r = pad(t)
        if r is None:
            continue
        seen += 1
        lock += abs(r[1] - 128) > 115
        if r[7] & BUTTON_BITS["boost"]:
            held += 1
            empty += not p.get("Boost") and not p.get("bBoosting")
            fast += bool(p.get("bSupersonic"))
    if seen < 0.8 * len(ticks):
        return None
    minutes = seen / 1800
    down = {k: [x for x in presses(inputs, lambda r, b=b: r[7] & b) if inside(x[0])]
            for k, b in BUTTON_BITS.items()}
    down["brake"] = [x for x in presses(inputs, lambda r: r[5] >= BRAKE) if inside(x[0])]
    out = {"rates": {k: len(v) / minutes for k, v in down.items()},
           "held_empty": 100 * empty / max(1, held), "held_fast": 100 * fast / max(1, held),
           "held": 100 * held / seen, "full_steer": 100 * lock / seen}
    for k in ("boost", "slide", "brake"):
        if len(down[k]) >= 5:
            out[k + "_len"] = st.median(b - a for a, b in down[k])
    flips = [b[0] - a[0] for a, b in zip(down["jump"], down["jump"][1:]) if b[0] - a[0] < 0.6]
    if len(flips) >= 5:
        out["flip_gap"] = st.median(flips)

    # Each ground slide: when the brake came, and the speed one second later.
    brakes = [b[0] for b in down["brake"]]
    kinds = {k: [0, 0.0, 0.0] for k in ("none", "before", "together", "after")}
    for a, _ in down["slide"]:
        p, q = car(a), car(a + 1.0)
        if not p or not q or not p.get("bOnGround") or p.get("bOnWall"):
            continue
        i = bisect_left(brakes, a - NEAR)
        near = [x - a for x in brakes[i:i + 5] if x - a <= NEAR]
        gap = min(near, key=abs) if near else None
        kind = ("none" if gap is None else "together" if abs(gap) <= TOGETHER
                else "before" if gap < 0 else "after")
        k = kinds[kind]
        k[0] += 1
        k[1] += p.get("Speed") or 0
        k[2] += q.get("Speed") or 0
    out["slides"] = kinds
    return out


def boost_fix(ticks) -> list[float] | None:
    """[share of ticks near empty, boost used] the way session.py counts them:
    every tick with the car outside replays, a missing Boost being an empty tank."""
    n = low = 0
    used, last = 0.0, None
    for _, p in ticks:
        if p.get("bHasCar") is None and p.get("Speed") is None:
            continue
        n += 1
        b = p.get("Boost")
        if b is None and p.get("bHasCar") and last is not None:
            b = 0
        if b is None:
            continue
        if last is not None and b < last:
            used += last - b
        last = b
        low += b <= 12
    return [low / n, used] if n and last is not None else None


def match_habits(events, ticks_by_player, inputs, me: str) -> dict | None:
    """ticks_by_player: {primary_id: [(t, player)]} for his team, replays removed."""
    mine = ticks_by_player.get(me)
    if not mine:
        return None
    spans = live_spans(events, mine[-1][0])
    live = _live(mine, spans)
    car = car_numbers(live)
    if not car:
        return None
    mates = [n for pid, t in ticks_by_player.items() if pid != me
             and (n := car_numbers(_live(t, spans)))]
    mate = {k: st.mean(n[k] for n in mates) for k in mates[0]} if mates else None
    return {"v": VERSION, "car": car, "mate": mate, "pad": pad_numbers(inputs, live, spans)}
