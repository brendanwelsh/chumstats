"""Three small gaps closed on 1/1/2027: bots sharing a row, join checks, reprocess dates."""
import json

import pytest

from chumstats.session import MatchSummary, PlayerLine
from chumstats.store import BOT_ID, Store

ME = "Steam|1|0"


def _bot(name, team, score, goals=0, mvp=False):
    return {"primary_id": BOT_ID, "name": name, "team_num": team, "goals": goals, "score": score,
            "is_bot": True, "is_mvp": mvp}


def _upload(others, mid="A" * 32, win=1, **kw):
    return {"match_id": mid, "started_at": 1000.0, "ended_at": 1300.0, "arena": "Stadium_P",
            "team0_score": 1, "team1_score": 3, "team0_name": "Blue", "team1_name": "Orange",
            "winner_team_num": win, "other_rows": others, "raw_events": [], "duration_seconds": 280.0,
            "my_row": {"primary_id": ME, "name": "me", "team_num": 0, "goals": 1, "score": 200}, **kw}


def _bots(st):
    with st._conn() as c:
        return {r[0]: (r[1], r[2], r[3]) for r in c.execute(
            "SELECT name, goals, is_mvp, primary_id FROM match_player_stats WHERE is_bot = 1")}


def test_two_bots_on_a_team_keep_their_own_rows(tmp_path):
    st = Store(str(tmp_path / "a.db"))
    up = _upload([_bot("Bandit", 1, 300, 2, True), _bot("Rex", 1, 250, 1, True), _bot("Tex", 0, 400, 0, True)])
    st.upsert_uploaded_match(up, owner_primary_id=ME)
    want = {"Bandit": (2, 1, "Unknown|0|Bandit"), "Rex": (1, 0, "Unknown|0|Rex"), "Tex": (0, 0, "Unknown|0|Tex")}
    assert _bots(st) == want
    st.upsert_uploaded_match(up, owner_primary_id=ME)  # sent again: nothing doubles
    assert _bots(st) == want


def test_recorder_saves_every_bot(tmp_path):
    st = Store(str(tmp_path / "a.db"))
    st.save_match(MatchSummary(
        match_id="B" * 32, started_at=1000.0, ended_at=1300.0, arena="Stadium_P", team0_score=0,
        team1_score=3, team0_name="Blue", team1_name="Orange", winner_team_num=1,
        players=[PlayerLine("me", ME, 0), PlayerLine("Bandit", BOT_ID, 1, goals=2, score=300, is_bot=True),
                 PlayerLine("Rex", BOT_ID, 1, goals=1, score=250, is_bot=True)], is_mvp={BOT_ID: True}))
    assert {n: r[:2] for n, r in _bots(st).items()} == {"Bandit": (2, 1), "Rex": (1, 0)}


def test_old_bot_rows_move_to_the_new_id_once(tmp_path):
    db = str(tmp_path / "a.db")
    st = Store(db)
    st.upsert_uploaded_match(_upload([_bot("Bandit", 1, 300)]), owner_primary_id=ME)
    with st._conn() as c:
        c.execute("UPDATE match_player_stats SET primary_id = ? WHERE is_bot = 1", (BOT_ID,))
    for _ in range(2):
        st = Store(db)
        assert _bots(st)["Bandit"][2] == "Unknown|0|Bandit"
    st.upsert_uploaded_match(_upload([_bot("Bandit", 1, 300)]), owner_primary_id=ME)
    assert len(_bots(st)) == 1


@pytest.fixture
def join(tmp_path, monkeypatch):
    tc = pytest.importorskip("fastapi.testclient")
    from chumstats import server
    monkeypatch.setenv("CHUMSTATS_JOIN_PASSWORD", "pw")
    st = Store(str(tmp_path / "a.db"))
    st.upsert_uploaded_match(_upload([{"primary_id": "Epic|abc|0", "name": "pal", "team_num": 1}]),
                             owner_primary_id=ME)
    c = tc.TestClient(server.make_app(server.Broadcaster(), store=st))
    return lambda pid, pw="pw": c.post("/api/v1/register", json={"join_password": pw, "primary_id": pid})


@pytest.mark.parametrize("pid,status", [
    ("Epic|abc|0", 403), (" Epic|abc|0 ", 403), ("Steam|2|0", 200), ("Unknown|0|Bandit", 400),
    ("Steam|2", 400), ("Steam|2|0|x", 400), ("", 400)])
def test_join_password_cannot_claim_someone_who_played(join, pid, status):
    r = join(pid)
    assert r.status_code == status and ("api_key" in r.json()) == (status == 200)


def test_join_still_needs_the_password_and_works_once(join):
    assert join("Steam|3|0", "no").status_code == 403
    assert join("Steam|3|0").status_code == 200
    assert join("Steam|3|0").status_code == 409


def _raw(mid):
    def p(n, pid, team, goals):
        return {"Name": n, "PrimaryId": pid, "TeamNum": team, "Goals": goals, "Score": 100 * goals, "Shots": goals,
                "Assists": 0, "Saves": 0, "Touches": 5, "Demos": 0, "Speed": 50, "Boost": 30, "bOnGround": True}
    tick = {"MatchGuid": mid, "Players": [p("me", ME, 0, 1), p("pal", "Epic|abc|0", 1, 3)],
            "Game": {"Arena": "Stadium_P", "TimeSeconds": 0, "Teams": [
                {"Name": "Blue", "TeamNum": 0, "Score": 1}, {"Name": "Orange", "TeamNum": 1, "Score": 3}]}}
    return [{"event": e, "payload": json.dumps(d)} for e, d in (
        ("MatchCreated", {"MatchGuid": mid}), ("UpdateState", tick), ("UpdateState", tick),
        ("MatchEnded", {"MatchGuid": mid, "WinnerTeamNum": 1}), ("MatchDestroyed", {"MatchGuid": mid}))]


def _times(st):
    with st._conn() as c:
        return [tuple(r) for r in c.execute(
            "SELECT m.started_at, m.ended_at, x.duration_seconds FROM matches m"
            " JOIN match_extras x ON x.match_id = m.id")]


def test_reprocess_keeps_the_play_date_of_uploaded_matches(tmp_path):
    st = Store(str(tmp_path / "a.db"))
    st.upsert_uploaded_match(_upload([], raw_events=_raw("A" * 32)), owner_primary_id=ME)
    assert st.reaggregate_matches()["replaced"] == 1
    assert _times(st) == [(1000.0, 1300.0, 280.0)]


def test_reprocess_uses_real_capture_times_when_it_has_them(tmp_path):
    st = Store(str(tmp_path / "a.db"))
    st.upsert_uploaded_match(_upload([], raw_events=_raw("A" * 32)), owner_primary_id=ME)
    with st._conn() as c:
        c.execute("UPDATE raw_events SET received_at = 1005 + id")
    st.reaggregate_matches()
    assert _times(st)[0][:2] == (1006.0, 1009.0)
