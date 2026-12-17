import os
"""Task C: new scenarios."""
import math
from typing import Any
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from harness import closed_loop, floor_cfg, dump, make_task, BATTERY, INVERTER, BERLIN
from akkudoktoreos.optimization.planner import run_planning, warm_start_of
from akkudoktoreos.utils.datetimeutil import to_datetime

OUT = os.environ.get("RESERVE_OUT", os.path.join(os.path.dirname(__file__), "out"))
DAY = "2026-11-20"
CAP = 29400.0
W = set(range(5, 24))


def issue(t):  # issue example: 16.5 ct 00-05, 26.5 ct otherwise
    return 0.000165 if t.hour < 5 else 0.000265


def price1(t):
    h = t.hour
    return 0.0001 if h < 5 else 0.00013 if 11 <= h < 15 else 0.0003


def real(t):
    h = t.hour
    return 0.000208 if (2 <= h < 6 or 12 <= h < 16) else 0.000418


LOAD625 = lambda t: 625.0


def rep(name, loop, window=W):
    s = loop.summary(window)
    print(f"\n{name}", {k: v for k, v in s.items() if k != "floors"}); print(loop.table())
    dump(f"{OUT}/{name}.json", {"summary": s, "table": loop.table()})
    return s


def hour_of(loop, k):
    return int(loop.runs[k].t[11:13])


@pytest.mark.asyncio
@pytest.mark.parametrize("tariff", ["issue", "case1"])
async def test_baseline_no_reserve(config_eos, fake_measurement, tariff):
    price, load = (issue, LOAD625) if tariff == "issue" else (price1, lambda t: 1000.0)
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0, battery={},
                             price=price, load_w=load)
    rep(f"baseline_{tariff}", loop)


@pytest.mark.asyncio
async def test_baseline_real(config_eos, fake_measurement):
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=50.0, battery={}, price=real)
    rep("baseline_real", loop, set(range(6, 24)))


def dryer(k_hour):
    def d(k, exp):
        return exp - 3000 / CAP * 100 if k == k_hour else exp
    return d


@pytest.mark.asyncio
@pytest.mark.parametrize("tariff", ["issue", "case1"])
async def test_a_unplanned(config_eos, fake_measurement, tariff):
    price, load = (issue, LOAD625) if tariff == "issue" else (price1, lambda t: 1000.0)
    # run k=15 is 15:00; the measurement at 16:00 is 3 kWh lower.
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=36, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=price, load_w=load, disturb=dryer(15))
    rep(f"a_unplanned_{tariff}", loop)
    r = loop.runs
    print("after 16h: grid charge at >=26.5:", [(x.t, x.grid_charge_wh) for x in r[16:24] if x.grid_charge_wh > 1],
          "holds:", [(x.t, x.discharge_limit) for x in r[16:24] if x.discharge_limit == 0],
          "next-day min soc:", min(x.soc for x in r[29:36]))


@pytest.mark.asyncio
@pytest.mark.parametrize("dist", [False, True])
@pytest.mark.parametrize("value", ["auto", 0.30])
async def test_b_restart(config_eos, fake_measurement, dist, value):
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625, value=value,
                             disturb=dryer(15) if dist else None, restart_at={16})
    rep(f"b_restart_dist{int(dist)}_{value}", loop)


@pytest.mark.asyncio
async def test_c_above(config_eos, fake_measurement):
    def d(k, exp):
        if k == 15:
            return exp - 3000 / CAP * 100
        if k == 18:
            return exp + 3.0
        return exp
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625, disturb=d)
    rep("c_above", loop)
    # also pure above: +3 every 3rd run
    def d2(k, exp):
        return exp + 3.0 if k % 3 == 0 and 6 <= k <= 20 else exp
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625, disturb=d2)
    rep("c_above_only", loop)


@pytest.mark.asyncio
@pytest.mark.parametrize("day", ["2027-03-28", "2027-10-31"])
async def test_d_dst(config_eos, fake_measurement, day):
    loop = await closed_loop(config_eos, day=day, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625)
    rep(f"d_dst_{day}", loop)


@pytest.mark.asyncio
@pytest.mark.parametrize("horizon", [12, 6])
async def test_e_short_horizon(config_eos, fake_measurement, horizon):
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625, horizon=horizon,
                             disturb=dryer(15))
    rep(f"e_horizon{horizon}", loop)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,d", [
    ("alt1", lambda k, e: e + (1.0 if k % 2 else -1.0)),
    ("trunc", lambda k, e: float(math.floor(e))),
    ("bias-0.5", lambda k, e: e - 0.5),
    ("round", lambda k, e: float(round(e))),
])
async def test_g_noise(config_eos, fake_measurement, name, d):
    loop = await closed_loop(config_eos, day=DAY, start_hour=0, hours=30, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625, disturb=d)
    rep(f"g_noise_{name}", loop)
    print("floors:", [None if r.floor is None else round(r.floor, 2) for r in loop.runs])


@pytest.mark.asyncio
@pytest.mark.parametrize("name,d", [
    ("trunc", lambda k, e: float(math.floor(e))),
    ("alt1", lambda k, e: e + (1.0 if k % 2 else -1.0)),
])
async def test_g_noise_15min(config_eos, fake_measurement, name, d):
    loop = await closed_loop(config_eos, day=DAY, start_hour=4, hours=4 * 21, soc0=30.0,
                             battery=floor_cfg("05:00", 19), price=issue, load_w=LOAD625, disturb=d,
                             interval=900)
    rep(f"g_noise15_{name}", loop)
    print("floors:", [None if r.floor is None else round(r.floor, 2) for r in loop.runs])
