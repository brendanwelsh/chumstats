import json

import pytest

from chumstats.habits import match_habits
from chumstats import habits_page

ME, MATE = "Steam|1|0", "Steam|2|0"


def _game(brake_after=0.1):
    """100 s. Boost held 0-20 s, tank out from 10 s. A slide every 10 s with a brake after it."""
    def ticks():
        return [(i / 30, {"bHasCar": True, "bOnGround": True, "Speed": 60 if i % 300 < 170 else 45,
                          "bPowersliding": 150 <= i % 300 < 156,
                          **({"Boost": 100 - i // 3, "bBoosting": True} if i < 300 else {})})
                for i in range(3000)]
    inputs = []
    for k in range(1000):
        t = k / 10
        inputs.append((t, 128, 128, 128, 128, 200 if k % 100 == 50 + round(brake_after * 10) else 0, 255,
                       (0x200 if t < 20 else 0) | (0x100 if k % 100 in (50, 51) else 0)))
    return match_habits([(0, "RoundStarted"), (100, "MatchEnded")], {ME: ticks(), MATE: ticks()}, inputs, ME)


def test_numbers():
    h = _game()
    assert round(h["car"]["empty"]) == 90 and h["mate"]["empty"] == h["car"]["empty"]
    assert 5.5 < h["car"]["slides"] < 6.5
    assert 49 <= h["pad"]["held_empty"] <= 51
    assert h["pad"]["slides"]["after"][0] == 10 and h["pad"]["slides"]["none"][0] == 0
    n, before, later = h["pad"]["slides"]["after"]
    assert before / n == 60 and later / n == 45
    assert _game(-0.2)["pad"]["slides"]["before"][0] == 10


def test_replays_and_no_controller():
    ticks = [(i / 30, {"bHasCar": True, "bOnGround": True, "Speed": 50, "Boost": 10}) for i in range(4000)]
    h = match_habits([(0, "RoundStarted"), (60, "GoalScored"), (70, "RoundStarted")], {ME: ticks}, [], ME)
    assert h["pad"] is None and h["mate"] is None and 2.0 < h["car"]["minutes"] < 2.1


def _rows(n):
    h = _game()
    out = []
    for i in range(n):
        g = json.loads(json.dumps(h))
        g["pad"]["rates"]["brake"] = 20 + (i % 2) * 10 + i * 0.01  # better games brake more
        out.append(dict(match_id=f"M{i}", data=json.dumps(g), started_at=1.7e9 + i, arena="", team0_score=2,
                        team1_score=1, team_num=0, score=100 + (i % 2) * 300, won=i % 2))
    return out


def test_page_compares_only_with_enough_games():
    few, many = habits_page.body(_rows(3)), habits_page.body(_rows(20))
    assert "You have 3." in few and "Better" not in few.split("What you press")[1].split("<table>")[1][:60]
    assert "Brake presses: more in your better games." in many
    assert "No games yet" in habits_page.body([])


@pytest.fixture
def client(tmp_path, monkeypatch):
    tc = pytest.importorskip("fastapi.testclient")
    from chumstats import server
    from chumstats.store import Store
    monkeypatch.setenv("CHUMSTATS_ADMIN_PASSWORD", "pw")
    monkeypatch.setenv("RL_PLAYER_PRIMARY_ID", ME)
    store = Store(str(tmp_path / "t.db"))
    keys = {p: store.create_user(p, p)["api_key"] for p in (ME, MATE)}
    return tc.TestClient(server.make_app(server.Broadcaster(), store=store)), keys, store


def test_private(client):
    c, keys, store = client
    send = {"match_id": "A" * 32, "habits": _game()}
    assert c.get("/controls").status_code == 404
    assert "/controls" not in c.get("/history").text and "/controls" not in c.get("/admin").text
    assert c.post("/api/v1/habits", json=send).status_code == 404
    assert c.post("/api/v1/habits", json=send, headers={"X-Chumstats-Key": keys[MATE]}).status_code == 404
    mine = {"X-Chumstats-Key": keys[ME]}
    assert c.post("/api/v1/habits", json={"match_id": 1}, headers=mine).status_code == 400
    # Before the match itself has arrived: refused, so the PC sends it again.
    assert c.post("/api/v1/habits", json=send, headers=mine).status_code == 409
    from chumstats.session import MatchSummary, PlayerLine
    store.save_match(MatchSummary("A" * 32, 1.0, 2.0, "x", 1, 0, "a", "b", 0,
                                  players=[PlayerLine(name="me", primary_id=ME, team_num=0)]))
    assert c.post("/api/v1/habits", json=send, headers=mine).status_code == 200
    from chumstats.server import _ADMIN_COOKIE, _admin_token
    c.cookies.set(_ADMIN_COOKIE, _admin_token("pw"))
    r = c.get("/controls")
    assert r.status_code == 200 and r.headers["x-robots-tag"] == "noindex"
    assert "/controls" in c.get("/admin").text
