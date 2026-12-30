"""The us-vs-them block in the Discord post: post hits read like Touch %."""
import re
from types import SimpleNamespace as NS

from chumstats.bot import _match_compare_block


def _p(name, team, touches):
    return NS(name=name, primary_id=name, team_num=team, touches=touches, shots=1, saves=1, demos=0, score=1, is_bot=False)


def _text(by_player, by_team):
    me = _p("@ChumtheWaters", 0, 30)
    s = NS(players=[me, _p("vexxlol", 0, 30), _p("NiceMarmoset", 1, 20), _p("Senpaiyoti", 1, 20)],
           crossbar_by_player=by_player, crossbar_by_team=by_team)
    return re.sub(r"\x1b\[[\d;]*m", "", _match_compare_block(s, me))


def test_post_hits_match_touch_share_layout():
    t = _text({"NiceMarmoset": 2, "@ChumtheWaters": 1}, {0: 1, 1: 2})
    assert "Hit the post\nus   ▸@ChumthW 1\nthem NiceMarm 2" in t.replace("▸@Chumthe", "▸@ChumthW")
    assert "Posts by" not in t and "×" not in t


def test_no_post_hits_no_section():
    assert "Hit the post" not in _text({}, {})
