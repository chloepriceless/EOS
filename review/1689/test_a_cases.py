import os
"""Task A: closed-loop cases 1, 2 and the real tariff."""
from typing import Any
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from harness import closed_loop, floor_cfg, dump

OUT = os.environ.get("RESERVE_OUT", os.path.join(os.path.dirname(__file__), "out"))
DAY = "2026-11-20"


def price1(t):
    h = t.hour
    return 0.0001 if h < 5 else 0.00013 if 11 <= h < 15 else 0.0003


def real(t):
    h = t.hour
    return 0.000208 if (2 <= h < 6 or 12 <= h < 16) else 0.000418


def flat(t):
    return 0.0001


@pytest.mark.asyncio
@pytest.mark.parametrize("h0", [0, 5])
async def test_case1(config_eos: Any, fake_measurement: Any, h0) -> None:
    loop = await closed_loop(config_eos, day=DAY, start_hour=h0, hours=30, soc0=60.0,
                             battery=floor_cfg("05:00", 19), price=price1)
    s = loop.summary(set(range(5, 24)))
    print(f"\nCASE1 h0={h0}", s); print(loop.table())
    dump(f"{OUT}/case1_h{h0}.json", {"summary": s, "table": loop.table()})


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["auto", 0.2])
async def test_case2_flat(config_eos: Any, fake_measurement: Any, value) -> None:
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=flat, value=value)
    s = loop.summary(set(range(5, 24)))
    print(f"\nCASE2 {value}", s); print(loop.table())
    dump(f"{OUT}/case2_{value}.json", {"summary": s, "table": loop.table()})


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["auto", 0.30, 0.45])
async def test_real_tariff(config_eos: Any, fake_measurement: Any, value) -> None:
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=50.0,
                             battery=floor_cfg("06:00", 18), price=real, value=value)
    s = loop.summary(set(range(6, 24)))
    print(f"\nREAL {value}", s); print(loop.table())
    dump(f"{OUT}/real_{value}.json", {"summary": s, "table": loop.table()})
