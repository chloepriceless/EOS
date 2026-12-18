"""Unplanned consumption taken from charge above the floor: does the floor drop although the reserve is untouched?"""
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from harness import closed_loop, floor_cfg

def three(t):
    h = t.hour
    return (10.0 if h < 5 else 13.0 if 11 <= h < 15 else 30.0) / 100000

def go(t):
    return (16.5 if t.hour < 5 else 26.5) / 100000

@pytest.mark.asyncio
@pytest.mark.parametrize("name,price", [("10/13/30", three), ("16.5/26.5", go)])
@pytest.mark.parametrize("start", [15, 9])
@pytest.mark.parametrize("draw", [0.0, 20.0])
async def test_above(config_eos, fake_measurement, name, price, start, draw):
    loop = await closed_loop(config_eos, day="2026-11-20", start_hour=start, hours=24 - start, soc0=85.0,
                             battery=floor_cfg("06:00", 18), price=price,
                             disturb=(lambda k, soc: soc - draw if k == 0 else soc))
    print(f"\nABOVE {name} start {start}h draw {draw}: soc {[round(r.soc,1) for r in loop.runs]}\n"
          f"   floors {[None if r.floor is None else round(r.floor,1) for r in loop.runs]} min {min(r.soc for r in loop.runs):.1f} end {loop.runs[-1].expected_next:.1f}")
