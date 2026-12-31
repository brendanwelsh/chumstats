"""Bugs found in the 12/31/2026 pass."""
import asyncio
import json
import time

from chumstats.session import MatchSummary, PlayerLine, SessionTracker
from chumstats.store import Store
from chumstats.sync import MatchSyncer

ME = "Steam|1|0"


def _upload(mid="A" * 32, s0=0, s1=1, win=1, ended=False, version=4, ticks=1000, boost=5.0):
    row = {"primary_id": ME, "name": "me", "team_num": 0, "goals": s0, "score": 100,
           "ticks_total": ticks, "boost_used": boost}
    raw = [{"event": "MatchCreated", "payload": "{}"}]
    if ended:
        raw.append({"event": "MatchEnded", "payload": json.dumps({"WinnerTeamNum": win})})
    return {"match_id": mid, "started_at": 1000.0, "ended_at": 1300.0, "arena": "Stadium_P",
            "team0_score": s0, "team1_score": s1, "team0_name": "Blue", "team1_name": "Orange",
            "winner_team_num": win, "my_row": row, "other_rows": [], "raw_events": raw,
            "parser_version": version}


def _stored(st):
    with st._conn() as c:
        return [tuple(r) for r in c.execute(
            "SELECT m.team0_score, m.team1_score, m.winner_team_num, s.boost_used"
            " FROM matches m JOIN match_player_stats s ON s.match_id = m.id")]


def test_rejoined_match_replaces_the_inferred_loss(tmp_path):
    """11/03/2026 5:40 PM: left at 0-1, rejoined, won 6-2; the site kept 0-1."""
    st = Store(tmp_path / "t.db")
    st.upsert_uploaded_match(_upload(), ME)
    r = st.upsert_uploaded_match(_upload(s0=6, s1=2, win=0, ended=True), ME)
    assert r["replaced_partial"] and _stored(st) == [(6, 2, 0, 5.0)]


def test_a_real_result_is_never_replaced(tmp_path):
    import pytest
    from chumstats.store import UploadConflict
    st = Store(tmp_path / "t.db")
    st.upsert_uploaded_match(_upload(ended=True), ME)
    with pytest.raises(UploadConflict):
        st.upsert_uploaded_match(_upload(s0=6, s1=2, win=0, ended=True), ME)
    assert _stored(st)[0][:3] == (0, 1, 1)


def test_resync_from_old_numbers_keeps_the_repair(tmp_path):
    st = Store(tmp_path / "t.db")
    st.upsert_uploaded_match(_upload(version=4, boost=900.0), ME)
    st.upsert_uploaded_match(_upload(version=3, boost=5.0), ME)
    assert _stored(st)[0][3] == 900.0
    # A short sample is still replaced by the player's own full row.
    st.upsert_uploaded_match(_upload(version=3, boost=7.0, ticks=9000), ME)
    assert _stored(st)[0][3] == 7.0


def _summary(mid, s0, s1, started=None):
    started = started or time.time() - 600
    return MatchSummary(match_id=mid, started_at=started, ended_at=started + 300, arena="A",
                        team0_score=s0, team1_score=s1, team0_name="B", team1_name="O",
                        winner_team_num=0 if s0 > s1 else 1, is_online=True,
                        players=[PlayerLine(name="me", primary_id=ME, team_num=0, goals=s0)])


def test_session_counts_a_rejoined_match_once():
    t = SessionTracker(self_primary_id=ME)
    t.add(_summary("X", 3, 0))
    t.add(_summary("Y", 0, 1))
    t.add(_summary("Y", 6, 2))
    assert (t.totals.wins, t.totals.losses, t.totals.goals, t.totals.current_streak) == (2, 0, 9, 2)


def test_failed_upload_is_sent_later(tmp_path):
    from chumstats.cli import _reconstruct_summary
    st = Store(tmp_path / "t.db")
    st.save_match(_summary("M1", 2, 1))
    st.save_match(_summary("OLD", 2, 1, started=time.time() - 9 * 86400))
    sent = []

    async def go(status):
        sy = MatchSyncer("http://x", "k", ME, store=st, rebuild=_reconstruct_summary)
        sy._do_post = lambda body: sent.append(json.loads(body)["match_id"]) or {"status_code": status}
        task = asyncio.create_task(sy.run())
        await asyncio.sleep(0.3)
        await sy.queue.join()
        task.cancel()

    asyncio.run(go(401))
    asyncio.run(go(200))
    asyncio.run(go(200))
    assert sent == ["M1", "M1"]


def test_no_contest_is_left_out_of_the_last_ten(tmp_path):
    from chumstats.bot import _last_n_stats
    st = Store(tmp_path / "t.db")
    st.save_match(_summary("W", 2, 1))
    s = _summary("N", 0, 0)
    s.winner_team_num = -1
    st.save_match(s)
    assert (_last_n_stats(st, ME)["count"], _last_n_stats(st, ME)["losses"]) == (1, 0)


def _ev(name, t, **data):
    from chumstats.models import EVENT_MODEL
    parsed = None
    if name in EVENT_MODEL:
        try:
            parsed = EVENT_MODEL[name].model_validate(data)
        except Exception:
            parsed = None
    return name, data, parsed, t


def _tick(guid, s0, s1, clock, boost=None, speed=50.0):
    p = {"Name": "me", "PrimaryId": ME, "TeamNum": 0, "Goals": s0, "bHasCar": True}
    if speed is not None:
        p["Speed"] = speed
    if boost is not None:
        p["Boost"] = boost
    return {"MatchGuid": guid, "Players": [p, {"Name": "o", "PrimaryId": "Steam|2|0", "TeamNum": 1,
                                               "Goals": s1}],
            "Game": {"Teams": [{"Name": "B", "TeamNum": 0, "Score": s0}, {"Name": "O", "TeamNum": 1, "Score": s1}],
                     "TimeSeconds": clock, "Arena": "A"}}


def test_recovery_takes_a_match_joined_late(tmp_path):
    st, g, now = Store(tmp_path / "t.db"), "C" * 32, time.time()
    rows = [(now - 9 * 86400, None, "PlayerLeft", "{}")] * 50
    rows += [(now - 100, g, "UpdateState", json.dumps(_tick(g, 3, 1, 60, boost=20))),
             (now - 40, g, "MatchEnded", json.dumps({"MatchGuid": g, "WinnerTeamNum": 0}))]
    st.save_raw_events_bulk(rows)
    assert st.backfill_from_raw_events(since_ts=now - 86400) == 1
    with st._conn() as c:
        r = c.execute("SELECT id, winner_team_num, started_at FROM matches").fetchone()
    assert (r[0], r[1]) == (g, 0) and abs(r[2] - (now - 100)) < 1


def test_leaving_ahead_on_an_empty_tank_is_no_win():
    from chumstats.session import run_aggregation
    g = "D" * 32
    evs = [_ev("UpdateState", i / 30, **_tick(g, 1, 0, 60)) for i in range(40)]
    assert run_aggregation([*evs, _ev("MatchDestroyed", 2.0, MatchGuid=g)], force=True) == []


def test_match_stopped_early_keeps_the_clock():
    from chumstats.session import run_aggregation
    g = "E" * 32
    evs = [_ev("UpdateState", 0.0, **_tick(g, 0, 3, 151, boost=20)),
           _ev("ClockUpdatedSeconds", 0.1, MatchGuid=g, TimeSeconds=299),
           _ev("ClockUpdatedSeconds", 0.2, MatchGuid=g, TimeSeconds=151),
           _ev("ClockUpdatedSeconds", 0.3, MatchGuid=g, TimeSeconds=0),
           _ev("MatchDestroyed", 2.0, MatchGuid=g)]
    s = run_aggregation(evs, force=True)[0]
    assert (s.regulation_seconds, s.clock_left) == (300, 151)


def test_quick_rematch_is_its_own_match(tmp_path):
    st = Store(tmp_path / "t.db")
    a, b = _upload("A" * 32), _upload("B" * 32)
    a.update(started_at=1000.0, ended_at=1060.0)
    b.update(started_at=1100.0, ended_at=1160.0)
    st.upsert_uploaded_match(a, ME)
    assert "merged_into" not in st.upsert_uploaded_match(b, ME)
    assert len(_stored(st)) == 2
    twin = _upload("F" * 32)
    twin.update(started_at=1002.0, ended_at=1061.0)
    assert st.upsert_uploaded_match(twin, ME)["merged_into"] == "A" * 32


def test_bad_times_and_events_are_refused():
    import pytest
    from pydantic import ValidationError
    from chumstats.server import MatchSummaryUpload
    row = {"primary_id": ME, "name": "me", "team_num": 0}
    ok = {**_upload(), "my_row": row}
    MatchSummaryUpload(**ok)
    for bad in ({"started_at": 1.8e12}, {"ended_at": float("nan")},
                *({"raw_events": [{"event": "BallHit", "payload": p}]} for p in ("[]", "nope", '"x"'))):
        with pytest.raises(ValidationError):
            MatchSummaryUpload(**{**ok, **bad})


def test_filters_cut_every_block_the_same_way(tmp_path):
    from chumstats.analytics import _lifetime_row, filtered_store
    from chumstats.server import _lifetime_derived
    st = Store(tmp_path / "t.db")
    now = time.time()
    for mid, days, pl in (("A1", 0.01, 11), ("A2", 3, 11), ("A3", 40, 11), ("A4", 0.02, 13)):
        s = _summary(mid, 2, 1, started=now - days * 86400)
        s.playlist_id = pl
        s.players.append(PlayerLine(name="you", primary_id="Steam|2|0", team_num=1, goals=1))
        st.save_match(s)

    def n(**kw):
        cut = filtered_store(st, ME, "me", **kw)
        with cut._conn() as c:
            m = _lifetime_row(c, ME, None)["matches"]
        assert _lifetime_derived(cut, "me")["goal_participation_den"] == 2 * m
        return m
    assert (n(), n(mode_filter=2), n(mode_filter=3), n(mode_filter=1)) == (4, 3, 1, 0)
    assert (n(window_days=7), n(window_days=7, mode_filter=2), n(last_n=1), n(last_n=10**30)) == (3, 2, 1, 4)


def test_pad_unplugged_is_not_a_held_button():
    from chumstats.habits import presses
    rows = [(0.0, 1), (1.0, 0), (2.0, 1), (60.0, 0), (61.0, 1), (62.0, 0)]
    assert presses(rows, lambda r: r[1]) == [(0.0, 1.0), (61.0, 62.0)]


def test_name_split_across_packets():
    import codecs
    d = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
    b = "Zoë".encode()
    assert d(b[:3]) + d(b[3:]) == "Zoë"


def test_field_average_is_not_only_his_matches(tmp_path):
    from fastapi.testclient import TestClient
    from chumstats.server import Broadcaster, make_app
    st = Store(tmp_path / "t.db")
    for i in range(5):
        st.save_match(_summary(f"M{i}", 2, 1, started=time.time() - 9000 + 600 * i))
        s = _summary(f"X{i}", 6, 1, started=time.time() - 90000 + 600 * i)
        s.players = [PlayerLine(name="z", primary_id="Steam|9|0", team_num=0, goals=6)]
        st.save_match(s)
    c = TestClient(make_app(Broadcaster(), store=st, self_primary_id=ME, self_name="me"))
    assert "field average 4.00" in c.get("/player/me").text


def test_narrowed_store_takes_any_match_id(tmp_path):
    st = Store(tmp_path / "t.db")
    odd = "it's \"odd\" é"
    for mid in (odd, "B"):
        st.save_match(_summary(mid, 2, 1))
    with st.narrowed([odd])._conn() as c:
        assert [r[0] for r in c.execute("SELECT id FROM matches")] == [odd]
        assert c.execute("SELECT COUNT(*) FROM match_player_stats").fetchone()[0] == 1
    with st.narrowed([])._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 0
