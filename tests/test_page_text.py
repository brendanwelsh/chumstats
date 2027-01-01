"""Nothing cut off on the pages (1/1/2027)."""
from chumstats import server


def _events(ts):
    return {"events": [{"t": t, "kind": "shot", "event": "Shot", "label": "Shot on goal", "team": 0, "player": "me"}
                       for t in ts]}


def test_timeline_without_a_clock_numbers_the_plays():
    html = server._match_events_html(_events([0.01, 0.15, 0.3, 0.6]))
    assert "#1<" in html and "#4<" in html and "0:00" not in html
    html = server._match_events_html(_events([5, 65, 130.5]))
    assert "1:05" in html and "#1<" not in html


def test_long_names_break_between_words_and_stay_escaped():
    assert server._soft_breaks("@ChumtheWaters") == "@Chumthe<wbr>Waters"
    assert server._soft_breaks("Cawl_meh_Daddy") == "Cawl_<wbr>meh_<wbr>Daddy"
    assert server._soft_breaks("&lt;b&gt;") == "&lt;b&gt;"


def test_home_counts_the_same_games_as_the_players_page(tmp_path):
    from chumstats.store import Store
    st = Store(str(tmp_path / "a.db"))
    me = "Steam|1|0"
    for i in range(23):
        others = [{"primary_id": "Unknown|0|0", "name": "Rex", "team_num": 1, "is_bot": True}] if i < 2 else []
        st.upsert_uploaded_match(
            {"match_id": f"{i:032d}", "started_at": 1000.0 * i + 1, "ended_at": 1000.0 * i + 300, "arena": "Stadium_P",
             "team0_score": 1, "team1_score": 0, "team0_name": "Blue", "team1_name": "Orange", "winner_team_num": 0,
             "my_row": {"primary_id": me, "name": "me", "team_num": 0}, "other_rows": others, "raw_events": []},
            owner_primary_id=me)
    assert [(p["name"], p["n"]) for p in server._featured_players(st)] == [("me", 21)]
