import os
"""C extra: deviation before the window start (night charge undershoot) lowers the new occurrence."""
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from harness import closed_loop, floor_cfg, dump

OUT = os.environ.get("RESERVE_OUT", os.path.join(os.path.dirname(__file__), "out"))
DAY = "2026-11-20"


def price1(t):
    h = t.hour
    return 0.0001 if h < 5 else 0.00013 if 11 <= h < 15 else 0.0003


@pytest.mark.asyncio
@pytest.mark.parametrize("dist", [False, True])
async def test_i_prewindow(config_eos, fake_measurement, dist):
    # start 05:00 the day before is not needed: start at 02:00 at 20 %; at the 04:00 run the
    # battery takes 3 kWh less than planned (BMS limit), measured at 05:00.
    d = (lambda k, e: e - 3000 / 29400 * 100 if k == 2 else e) if dist else None
    loop = await closed_loop(config_eos, day=DAY, start_hour=2, hours=22, soc0=20.0,
                             battery=floor_cfg("05:00", 19), price=price1, disturb=d)
    s = loop.summary(set(range(5, 24)))
    print(f"\nI dist={dist}", {k: v for k, v in s.items() if k != 'floors'}); print(loop.table())
    dump(f"{OUT}/i_prewindow_{dist}.json", {"summary": s, "table": loop.table()})
