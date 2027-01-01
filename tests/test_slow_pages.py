"""One slow page must not hold up the whole site (1/1/2027)."""
import inspect
import json

from chumstats import server
from chumstats.store import Store


def _match(st, i):
    st.upsert_uploaded_match(
        {"match_id": f"{i:032d}", "started_at": 1000.0 * i + 1, "ended_at": 1000.0 * i + 300, "arena": "Stadium_P",
         "team0_score": 1, "team1_score": 0, "team0_name": "Blue", "team1_name": "Orange", "winner_team_num": 0,
         "my_row": {"primary_id": "Steam|1|0", "name": "me", "team_num": 0}, "other_rows": [], "raw_events": []},
        owner_primary_id="Steam|1|0")


def test_index_is_kept_until_something_is_written(tmp_path):
    st = Store(str(tmp_path / "a.db"))
    _match(st, 1)
    first = server._playback_index(st)
    assert server._playback_index(st) is first and len(first) == 1
    _match(st, 2)
    assert len(server._playback_index(st)) == 2
    with st._conn(scoped=False) as c:
        c.execute("INSERT INTO raw_events (match_id, event, received_at, payload) VALUES (?, 'BallHit', 1, ?)",
                  (f"{2:032d}", json.dumps({})))
    assert server._playback_index(st)[f"{2:032d}"][3] is not None


def test_heavy_pages_run_beside_the_event_loop(tmp_path):
    app = server.make_app(server.Broadcaster(), store=Store(str(tmp_path / "a.db")), live_enabled=False)
    heavy = {"/player/{name:path}", "/compare", "/clan", "/history", "/players"}
    seen = {r.path: inspect.iscoroutinefunction(r.endpoint) for r in app.routes if getattr(r, "path", "") in heavy}
    assert seen == {p: False for p in heavy}
