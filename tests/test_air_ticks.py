"""Live air-tick rule must match store.backfill_air_ticks (air = total - ground - wall)."""

from __future__ import annotations

from chumstats.models import UpdateState
from chumstats.session import MatchAggregator


def _tick(**flags):
    p = {"Name": "vexx", "PrimaryId": "Steam|1|0", "TeamNum": 0, "Speed": 900, "Boost": 50}
    p.update(flags)
    return UpdateState.model_validate({"Players": [p], "Game": {}})


def _run(ticks):
    agg = MatchAggregator()
    for t in ticks:
        agg._accumulate_tick(t)
    return next(iter(agg._lines.values()))


def test_air_without_has_car_matches_stored_rule():
    # Captured pattern: bHasCar never sent; ground and wall (wall also carries
    # bOnGround) present, air = flag omitted. 5 ground, 2 wall, 3 air.
    seq = ([_tick(bOnGround=True)] * 5 + [_tick(bOnWall=True, bOnGround=True)] * 2
           + [_tick()] * 3)
    line = _run(seq)
    assert (line.ticks_total, line.ticks_on_ground, line.ticks_on_wall) == (10, 5, 2)
    assert line.ticks_in_air == line.ticks_total - line.ticks_on_ground - line.ticks_on_wall == 3
    assert round(line.pct_in_air * 100) == 30


def test_air_before_first_ground_flag_counts():
    line = _run([_tick(), _tick(), _tick(bOnGround=True)])
    assert line.ticks_in_air == 2


def test_lean_payload_never_flagged_counts_no_air():
    line = _run([_tick()] * 4)
    assert line.ticks_in_air == 0


def test_has_car_still_counts_air():
    line = _run([_tick(bHasCar=True)] * 3)
    assert line.ticks_in_air == 3
