import sqlite3
import time

import pytest

from chumstats.cli import _housekeeping
from chumstats.store import Store


def _db(tmp_path):
    path = tmp_path / "t.db"
    store = Store(path)
    old, new = time.time() - 30 * 86400, time.time() - 60
    with sqlite3.connect(path) as c:
        need = [r[1] for r in c.execute("PRAGMA table_info(matches)")
                if r[3] and r[4] is None and r[1] not in ("id", "started_at", "ended_at")]
        for mid, at in (("A", old), ("B", new)):
            c.execute(f"INSERT INTO matches (id, started_at, ended_at, {', '.join(need)})"
                      f" VALUES (?, ?, ?, {', '.join('0' for _ in need)})", (mid, at, at + 300))
        rows = [("UpdateState", "{}", old, "A")] * 6001 + [("BallHit", "{}", old, "A")]
        rows += [("UpdateState", "{}", new, "B")] * 3
        rows += [("UpdateState", "{}", old, None), ("UpdateState", "{}", new, None)]
        c.executemany("INSERT INTO raw_events (event, payload, received_at, match_id)"
                      " VALUES (?,?,?,?)", rows)
    return store, path


def _left(path):
    with sqlite3.connect(path) as c:
        return dict(c.execute("SELECT coalesce(match_id,'-')||event, count(*)"
                              " FROM raw_events GROUP BY 1").fetchall())


def test_prune_only_drops_old_ticks(tmp_path):
    store, path = _db(tmp_path)
    assert store.prune_raw_events(vacuum=False)["deleted"] == 6002
    assert _left(path) == {"ABallHit": 1, "BUpdateState": 3, "-UpdateState": 1}


def test_stop_leaves_everything(tmp_path):
    store, path = _db(tmp_path)
    before = _left(path)
    with pytest.raises(InterruptedError):
        store.prune_raw_events(vacuum=False, stop=lambda: True)
    assert _left(path) == before


def test_waits_for_the_game_to_close(tmp_path):
    store, path = _db(tmp_path)
    seen = []

    def game_open():
        seen.append(len(_left(path)))
        return len(seen) < 4

    _housekeeping(store, 14, True, game_open=game_open, wait=0)
    assert seen[:4] == [4, 4, 4, 4]
    assert _left(path) == {"ABallHit": 1, "BUpdateState": 3, "-UpdateState": 1}
