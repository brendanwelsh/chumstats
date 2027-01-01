"""The private Controls page (/controls): what he presses, and what differs in his better games."""
from __future__ import annotations

import html
import json
import statistics as st
from datetime import datetime

from .links import match_path

NEED = 10       # games with buttons before better and worse are compared
CLEAR = 2.5     # how many standard errors apart counts as a real difference
SLIDES_NEED = 30

BUTTONS = [("boost", "Boost", "R1"), ("slide", "Powerslide", "L1"), ("brake", "Brake", "L2"),
           ("jump", "Jump", "Cross"), ("square", "Square", ""), ("circle", "Circle", ""),
           ("triangle", "Triangle", ""), ("r3", "Right stick click", ""), ("l3", "Left stick click", "")]
TIMING = [("before", "Brake, then slide"), ("together", "Both at once"),
          ("after", "Slide, then brake"), ("none", "Slide only")]
CAR = [("empty", "Tank empty", "%", 0), ("fast", "Boost spent at top speed", "%", 0),
       ("used", "Boost used a minute", "", 0), ("speed", "Average speed", " km/h", 0),
       ("slides", "Powerslides a minute", "", 1), ("braking", "Hard braking", "%", 1)]
PAD = [("held_empty", "Boost held, not boosting", "%", 0), ("boost_len", "Boost press length", " s", 2),
       ("slide_len", "Powerslide length", " s", 2), ("brake_len", "Brake length", " s", 2),
       ("full_steer", "Full steering lock", "%", 0), ("flip_gap", "Gap between jumps", " s", 2)]
# (when it is higher in better games, when it is lower)
WHY = {
    "empty": ("you spent boost to get to the ball first", "you had boost left when a play came"),
    "fast": ("more long runs across the pitch", "you let go once at top speed, so the tank lasted"),
    "used": ("you were in more plays", "you drove more on momentum and flips"),
    "speed": ("you reached the ball sooner", "you waited in position instead of chasing"),
    "slides": ("you turned back to the ball faster", "you were lined up already and turned less"),
    "braking": ("you waited for the ball instead of overrunning it", "you read the play early and kept speed"),
    "held_empty": ("you kept driving hard on an empty tank", "you let go when the tank was out"),
    "boost_len": ("long, committed runs", "short taps to adjust, less waste"),
    "slide_len": ("wider turns held to the end", "short taps, so you kept speed"),
    "brake_len": ("you slowed fully before turning", "small touches of brake, not full stops"),
    "full_steer": ("harder turns to stay near the ball", "smoother lines"),
    "flip_gap": ("slower second jumps, more aerials", "quicker flips, so more speed for free"),
    "boost": ("more short bursts", "fewer, better chosen boosts"),
    "slide": ("you turned back to the ball faster", "you were lined up already and turned less"),
    "brake": ("you waited for the ball instead of overrunning it", "you kept your speed"),
    "jump": ("more flips and challenges", "you stayed on your wheels and in control"),
}

CSS = """<style>
.ctl{max-width:860px;margin:0 auto}.ctl h2{margin:34px 0 10px}
.ctl .live{color:var(--text-dim);margin:4px 0 0}
.ctl ul.work{list-style:none;max-width:none;margin:0;padding:0}.ctl ul.work li{max-width:none;padding:12px 0;border-top:1px solid var(--border);line-height:1.5}
.ctl ul.work b{display:block}
.ctl table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
.ctl th,.ctl td{padding:11px 0 11px 12px;border-top:1px solid var(--border);text-align:right;vertical-align:top;font-weight:400}
.ctl thead th{border-top:0;color:var(--text-dim);font-size:13px;white-space:nowrap}
.ctl tr>:first-child{text-align:left;padding-left:0}
.ctl small{display:block;color:var(--text-dim);font-size:13px}
.ctl th,.ctl td{border-bottom:0;background:none;text-transform:none;letter-spacing:0}
.ctl tbody th{font-size:15px;color:var(--text)}.ctl td{font-size:15px;white-space:nowrap}
.ctl .hit td,.ctl .hit th{font-weight:600}.ctl .hit small{font-weight:400}
.ctl .seg{display:inline-flex;border:1px solid var(--border-strong);border-radius:6px;overflow:hidden;margin:14px 0 0}
.ctl .seg a{display:block;height:44px;padding:0 16px;font-size:14px;line-height:44px;color:var(--text-dim);text-decoration:none}
.ctl .seg a.on{background:var(--accent-soft);color:var(--text)}
.ctl tbody a,.ctl tbody a:visited{color:var(--accent);text-decoration:none}
.ctl table+.live{margin-top:12px}
</style>"""


def _num(v, unit, digits) -> str:
    return "–" if v is None else f"{v:.{digits}f}{unit}"


def _mean(rows, get):
    x = [v for r in rows if (v := get(r)) is not None]
    return st.mean(x) if x else None


def compare(good, bad, get) -> tuple[float | None, float | None, bool]:
    """(mean in better games, mean in worse, is the gap clear)"""
    x = [v for r in good if (v := get(r)) is not None]
    y = [v for r in bad if (v := get(r)) is not None]
    if len(x) < 4 or len(y) < 4:
        return (st.mean(x) if x else None, st.mean(y) if y else None, False)
    se = (st.variance(x) / len(x) + st.variance(y) / len(y)) ** 0.5
    gap = st.mean(x) - st.mean(y)
    return st.mean(x), st.mean(y), bool(se) and abs(gap) / se >= CLEAR


def split(rows, by: str):
    if by == "result":
        return [r for r in rows if r["won"]], [r for r in rows if not r["won"]]
    if len(rows) < 2:
        return rows, []
    mid = st.median(r["rate"] for r in rows)
    return [r for r in rows if r["rate"] > mid], [r for r in rows if r["rate"] <= mid]


def load(rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        h = json.loads(r["data"])
        out.append({**r, "car": h["car"], "mate": h.get("mate"), "pad": h.get("pad"),
                    "won": bool(r["won"]), "rate": r["score"] / max(1.0, h["car"]["minutes"])})
    return out


def slide_table(pads) -> dict[str, tuple[int, float, float]]:
    """{timing: (slides, entry speed, share of speed kept one second later %)}"""
    out = {}
    for k, _ in TIMING:
        n = sum(p["pad"]["slides"][k][0] for p in pads)
        a = sum(p["pad"]["slides"][k][1] for p in pads)
        b = sum(p["pad"]["slides"][k][2] for p in pads)
        if n and a:
            out[k] = (n, a / n, 100 * b / a)
    return out


def work_on(games, pads, by: str) -> list[tuple[str, str]]:
    out = []
    duo = [g for g in games if g["mate"]]
    if len(duo) >= NEED:
        me, them = _mean(duo, lambda g: g["car"]["empty"]), _mean(duo, lambda g: g["mate"]["empty"])
        f, tf = _mean(duo, lambda g: g["car"]["fast"]), _mean(duo, lambda g: g["mate"]["fast"])
        if me > them * 1.25:
            tip = "Let go of R1 at top speed." if f > tf * 1.25 else "Pick up small pads on the way back."
            out.append((tip, f"Your tank is empty {me:.0f}% of the time, your teammates' {them:.0f}%. "
                             f"{f:.0f}% of your boost goes at top speed, where it adds nothing."))
    s = slide_table(pads)
    timed = {k: v for k, v in s.items() if k != "none" and v[0] >= SLIDES_NEED}
    if len(timed) >= 2:
        best, worst = max(timed, key=lambda k: timed[k][2]), min(timed, key=lambda k: timed[k][2])
        if timed[best][2] - timed[worst][2] >= 5:
            name = dict(TIMING)
            out.append((f"{name[best]} keeps the most speed.",
                        f"One second later you still have {timed[best][2]:.0f}% of your speed. "
                        f"{name[worst]}: {timed[worst][2]:.0f}%."))
    for label, key, x, y in differences(games, pads, by)[:2]:
        word = "more" if x > y else "less"
        out.append((f"{label}: {word} in your better games.", f"I think {WHY[key][0 if x > y else 1]}."))
    return out


def differences(games, pads, by: str):
    """Clear gaps between better and worse games: (label, why key, better, worse)."""
    found = []
    if len(games) >= NEED:
        g, b = split(games, by)
        for key, label, *_ in CAR:
            x, y, ok = compare(g, b, lambda r, k=key: r["car"][k])
            if ok:
                found.append((label, key, x, y))
    if len(pads) >= NEED:
        g, b = split(pads, by)
        for key, label, *_ in PAD:
            x, y, ok = compare(g, b, lambda r, k=key: r["pad"].get(k))
            if ok:
                found.append((label, key, x, y))
        for key, label, _ in BUTTONS:
            x, y, ok = compare(g, b, lambda r, k=key: r["pad"]["rates"].get(k))
            if ok and key in WHY and key != "slide":
                found.append((label + " presses", key, x, y))
    return sorted(found, key=lambda d: -abs(d[2] - d[3]) / max(1e-6, abs(d[3])))


def _row(cells, small="", hit=False) -> str:
    first = html.escape(cells[0]) + (f"<small>{html.escape(small)}</small>" if small else "")
    return (f'<tr{" class=hit" if hit else ""}><th scope="row">{first}</th>'
            + "".join(f"<td>{c}</td>" for c in cells[1:]) + "</tr>")


def _table(heads, rows) -> str:
    return ("<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in heads)
            + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def body(rows: list[dict], by: str = "score") -> str:
    games = load(rows)
    if not games:
        return CSS + '<div class="ctl"><h1>Controls</h1><p class="live">No games yet.</p></div>'
    pads = [g for g in games if g["pad"]]
    heads = ["", "Won", "Lost"] if by == "result" else ["", "Better", "Worse"]
    seg = ('<div class="seg" role="group" aria-label="Compare by">'
           + "".join(f'<a href="/controls?by={k}"{" class=on aria-current=true" if by == k else ""}>{t}</a>'
                     for k, t in (("score", "By score"), ("result", "By result"))) + "</div>")
    out = [CSS, '<div class="ctl"><h1>Controls</h1>',
           f'<p class="live">{len(games)} games, {len(pads)} with buttons</p>', seg]

    tips = work_on(games, pads, by)
    if tips:
        out.append("<h2>Work on</h2><ul class=work>"
                   + "".join(f"<li><b>{html.escape(a)}</b>{html.escape(b)}</li>" for a, b in tips) + "</ul>")

    out.append("<h2>What you press</h2>")
    used = [b for b in BUTTONS if any(r["pad"]["rates"].get(b[0]) for r in pads)]
    if not pads:
        out.append('<p class="live">Fills in after your next game.</p>')
    elif len(pads) < NEED:
        out.append(_table(["", "A minute"], [
            _row([t, _num(_mean(pads, lambda r, k=k: r["pad"]["rates"].get(k)), "", 1)], b)
            for k, t, b in used]))
        out.append(f'<p class="live">Better and worse games split at {NEED}. You have {len(pads)}.</p>')
    else:
        g, b = split(pads, by)
        lines = []
        for k, t, bind in used:
            x, y, ok = compare(g, b, lambda r, k=k: r["pad"]["rates"].get(k))
            lines.append(_row([t, _num(x, "", 1), _num(y, "", 1)], bind, ok))
        for k, t, unit, d in PAD:
            x, y, ok = compare(g, b, lambda r, k=k: r["pad"].get(k))
            lines.append(_row([t, _num(x, unit, d), _num(y, unit, d)], "", ok))
        out.append(_table(heads, lines))

    s = slide_table(pads)
    if s:
        out.append("<h2>Brake and slide</h2>" + _table(["", "Slides", "Speed kept"], [
            _row([t, str(s[k][0]), f"{s[k][2]:.0f}%"], f"at {s[k][1]:.0f} km/h") for k, t in TIMING if k in s]))

    duo = [g for g in games if g["mate"]]
    if duo:
        out.append("<h2>You and your teammates</h2>" + _table(["", "You", "Them"], [
            _row([t, _num(_mean(duo, lambda r, k=k: r["car"][k]), u, d),
                  _num(_mean(duo, lambda r, k=k: r["mate"][k]), u, d)]) for k, t, u, d in CAR]))

    if len(games) >= NEED:
        g, b = split(games, by)
        lines, any_clear = [], False
        for k, t, u, d in CAR:
            x, y, ok = compare(g, b, lambda r, k=k: r["car"][k])
            any_clear |= ok
            lines.append(_row([t, _num(x, u, max(d, 1)), _num(y, u, max(d, 1))], "", ok))
        out.append(f"<h2>{'Wins and losses' if by == 'result' else 'Better and worse games'}</h2>")
        if not any_clear:
            out.append('<p class="live">No clear difference in how you drive.</p>')
        out.append(_table(heads, lines))

    lines = []
    for r in games[:10]:
        t = datetime.fromtimestamp(r["started_at"]).astimezone()
        mine, theirs = r["team0_score"], r["team1_score"]
        if r["team_num"] == 1:
            mine, theirs = theirs, mine
        when = f'<a href="{match_path(r["match_id"])}">{"Won" if r["won"] else "Lost"} {mine}-{theirs}</a>'
        lines.append(f'<tr><th scope="row">{when}<small><time datetime="{t.isoformat()}">'
                     f'{t.strftime("%b %-d")}</time></small></th><td>{r["car"]["empty"]:.0f}%</td>'
                     f'<td>{r["car"]["fast"]:.0f}%</td><td>{r["car"]["slides"]:.1f}</td></tr>')
    out.append("<h2>Last games</h2>" + _table(["", "Empty", "Top speed", "Slides"], lines) + "</div>")
    return "".join(out)
