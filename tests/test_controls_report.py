import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "controls_report", Path(__file__).parents[1] / "scripts" / "controls_report.py")
cr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cr)


def test_boost_held_empty_and_slide_timing():
    # 100 s of play. Boost held 0-20 s, tank empty from 10 s. A slide every 10 s, brake 100 ms later.
    ticks = [(i / 30, {"bHasCar": True, "bOnGround": True, "Speed": 60, "Boost": 50 if i < 300 else 0,
                       "bBoosting": i < 300}) for i in range(3000)]
    inputs = []
    for k in range(0, 1000):
        t = k / 10
        b = (cr.R1 if t < 20 else 0) | (cr.L1 if k % 100 in (50, 51) else 0)
        inputs.append((t, 255, 128, 128, 128, 200 if k % 100 in (51, 52) else 0, 255, b))
    n = cr.match_numbers(inputs, ticks, [(0, "RoundStarted"), (100, "MatchEnded")])
    assert round(n["boost held, share of play %"]) == 20
    assert 49 <= n["boost held while empty %"] <= 51
    assert round(n["brake after slide press, ms"]) == 100
    assert round(n["slides with a brake %"]) == 100 and round(n["slide length s"], 1) == 0.2
