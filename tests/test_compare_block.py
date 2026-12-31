"""The match blocks in the Discord post: full names, one row per player."""
import re
from types import SimpleNamespace as NS

from chumstats.bot import _match_compare_block, _team_section, _touch_block

LONG = "Detective John Kimball"


def _p(name, team, touches):
    return NS(name=name, primary_id=name, team_num=team, touches=touches, shots=1, saves=1,
              demos=0, score=100, goals=1, assists=0, is_bot=False)


def _summary(posts):
    me = _p("@ChumtheWaters", 0, 30)
    s = NS(players=[me, _p("vexxloll", 0, 30), _p("NiceMarmoset5199", 1, 25), _p(LONG, 1, 15)],
           crossbar_by_player=posts, crossbar_by_team={0: 1, 1: 2},
           team_name=lambda t: "HONOR DUEL ME PU C" if t == 0 else "Orange", team_score=lambda t: 3)
    return s, me


def _plain(t):
    return re.sub(r"\x1b\[[\d;]*m", "", t)


def test_touches_one_full_name_per_row_with_posts():
    s, me = _summary({"NiceMarmoset5199": 2, "@ChumtheWaters": 1})
    rows = _plain(_touch_block(s, me)).splitlines()[1:-1]
    assert [" ".join(r.split()) for r in rows] == [
        "PLAYER TOUCH POSTS", "▸@ChumtheWaters 30% 1", "vexxloll 30% -",
        "NiceMarmoset5199 25% 2", f"{LONG} 15% -"]
    assert len({len(r) for r in rows}) == 1


def test_no_posts_no_column():
    s, me = _summary({})
    assert "POSTS" not in _plain(_touch_block(s, me))


def test_scoreboard_keeps_full_names_and_club():
    s, me = _summary({})
    t = _plain("\n".join(_team_section(s, 0, True, me, set()) + _team_section(s, 1, False, me, set())))
    assert "HONOR DUEL ME PU C" in t and LONG in t and "NiceMarmoset5199" in t
    assert "Posts by" not in _plain(_match_compare_block(s, me))
