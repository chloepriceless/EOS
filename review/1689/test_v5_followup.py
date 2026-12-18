"""Follow-up probes on bbbb9df7: a cheap band inside one long window, restart below the floor, consumption taken
from charge above the floor, one small case where the search misses the best plan, and the tie of the
discharge permission. Uses the helpers of tests/test_ohmrakel42reservefloor.py of the PR."""
import itertools
import math

import numpy as np
import pytest
import test_ohmrakel42reservefloor as T
from test_ohmrakel42reservefloor import fake_measurement_fixture  # noqa: F401

from akkudoktoreos.devices.models.inverter import InverterParams
from akkudoktoreos.devices.models.storage import StorageParams
from akkudoktoreos.optimization.kernel import Plan, PlanningProblem, simulate
from akkudoktoreos.optimization.objective import Objective, ObjectiveSettings, TerminalValueSettings
from akkudoktoreos.optimization.planner import warm_start_of
from akkudoktoreos.optimization.reserve import PlanningFloor, ReserveMemory, carry_floor
from akkudoktoreos.optimization.search import DeviceSearch, SearchSettings
from akkudoktoreos.optimization.search.actions import reserve_discharge_allowed

ETA = math.sqrt(0.9)
BAT = {
    "min_soc_percentage": 10,
    "charge_rates": [0.0, 0.25, 0.5, 0.75, 1.0],
    "profile_adjustment": {"nominal_capacity_wh": 29400, "max_charge_power_w": 6000,
                           "charge_efficiency": ETA, "discharge_efficiency": ETA},
    "reserve_mode": "planning_floor",
    "reserve_soc_percentage": 50,
}
ONE = [{"start_time": "06:00", "duration": "18 hours"}]
TWO = [{"start_time": "06:00", "duration": "5 hours"}, {"start_time": "15:00", "duration": "9 hours"}]


def three(h: int) -> float:
    """10 ct 00-05 h, 13 ct 11-15 h, else 30 ct [EUR/Wh]."""
    h %= 24
    return (10.0 if h < 5 else 13.0 if 11 <= h < 15 else 30.0) / 100_000.0


@pytest.mark.asyncio
@pytest.mark.parametrize("name,windows", [("one window 06-24", ONE), ("two windows 06-11, 15-24", TWO)])
@pytest.mark.parametrize("load", [0.0, 500.0])
@pytest.mark.parametrize("restart", [False, True])
async def test_cheap_band_inside_the_window(config_eos, fake_measurement, name, windows, load, restart):
    """12 points of unplanned consumption before 10:00 (or a restart at 38 %), a 13 ct band at 11-15 h."""
    bat = {**BAT, "reserve_soc_time_windows": {"windows": windows}}
    previous, measured = None, 38.0
    if not restart:
        _, at9 = await T._plan(config_eos, 50.0, hour=9, battery=bat, price=three, load_w=load)
        measured = T._soc(at9)[1] - 12.0
        previous = warm_start_of(at9.task, at9.plan, at9.discharge_allowed)
    _, out = await T._plan(config_eos, measured, previous, hour=10, battery=bat, price=three, load_w=load)
    soc = T._soc(out)
    floor = out.task.objective.planning_floors[0]
    print(f"\nBAND {name:24} load {load:5.0f} W {'restart' if restart else 'dryer  '}: measured {measured:.1f} "
          f"floors {[round(floor.period_floor(p), 1) for p in range(floor.count)]} value {floor.value_eur_per_kwh:.4f} "
          f"grid 11-15h {out.plan.battery_grid_charge[0, 1:5].tolist()} soc 15h {soc[5]:.1f} min 15-24h {min(soc[5:15]):.1f}")


def test_consumption_from_charge_above_the_floor():
    """The last plan keeps 80 %, the floor is 50 %: a reading of 60 % has not touched the reserve."""
    memory = ReserveMemory((0.0, 3600.0, 7200.0), (80.0, 80.0, 80.0), {T.KEY: 50.0})
    for measured in (60.0, 45.0):
        print(f"\nABOVE plan 80 %, floor 50 %, measured {measured}: floor, sum, unlimited =",
              carry_floor(memory, T.KEY, 3600.0, measured, 50.0, 10.0))


def problem(prices_ct, start):
    slots = len(prices_ct)
    unit = StorageParams(capacity_wh=29_400.0, initial_soc_pct=start, min_soc_pct=10.0, max_charge_power_w=6000.0,
                         max_discharge_power_w=6000.0, charge_rates=(0.0, 0.25, 0.5, 0.75, 1.0))
    return PlanningProblem(slot_duration_h=1.0, pv_wh=np.zeros(slots), load_wh=np.full(slots, 1000.0),
                           import_price_per_wh=np.array(prices_ct) / 100_000.0,
                           feed_in_tariff_per_wh=np.full(slots, 0.07 / 1000.0),
                           batteries=(unit,), inverters=(InverterParams(10_000.0, 0),))


def soft(value, first, floors):
    return PlanningFloor(tuple(first + i for i in range(len(floors))), (0,) * len(floors), tuple(floors),
                         value_eur_per_kwh=value)


def test_search_against_all_plans():
    """30/10/30/30/12/40 ct, start 45 %, floor 50 % at the boundaries 1-5, value 0.25 EUR/kWh."""
    options = [(0.0, 0.0), (0.0, 1.0), (0.25, 0.0), (0.5, 0.0), (0.75, 0.0), (1.0, 0.0)]
    p = problem([30.0, 10.0, 30.0, 30.0, 12.0, 40.0], 45.0)
    objective = Objective(p, ObjectiveSettings(planning_floors=(soft(0.25, 1, [50.0] * 5),)))
    best, best_plan = math.inf, None
    for code in itertools.product(range(6), repeat=6):
        plan = Plan.idle(p)
        for slot, option in enumerate(code):
            plan.battery_grid_charge[0, slot], plan.battery_discharge_limit[0, slot] = options[option]
        total = objective.evaluate(plan, simulate(p, plan)).total_eur
        if total < best - 1e-9:
            best, best_plan = total, plan

    def line(tag, plan):
        result = simulate(p, plan)
        value = objective.evaluate(plan, result)
        print(f"   {tag:22} total {value.total_eur:.4f} reserve {value.reserve_penalty_eur:.4f} "
              f"grid {plan.battery_grid_charge[0].tolist()} discharge {plan.battery_discharge_limit[0].tolist()} "
              f"soc {result.soc_pct[0].round(1).tolist()}")

    print("\nSEARCH")
    line("best of 6^6 plans", best_plan)
    line("search", DeviceSearch(p, objective).solve().plan)
    line("search from the best", DeviceSearch(p, objective).solve(best_plan).plan)


def test_discharge_permission_on_a_tie():
    """Flat 33 ct with a terminal value of 33 ct/kWh: holding and discharging cost the same without the reserve."""
    for start in (50.0, 80.0):
        p = problem([33.0] * 6, start)
        settings = ObjectiveSettings(planning_floors=(soft(0.4, 0, [50.0] * 7),),
                                     terminal_value=TerminalValueSettings(mode="FIXED", fixed_price_per_wh=0.33 / 1000.0))
        objective = Objective(p, settings)
        plan = Plan.idle(p)
        plan.battery_discharge_limit[0, :] = 0.0
        flags = reserve_discharge_allowed(p, objective, plan, SearchSettings())
        print(f"\nTIE start {start}: discharge_allowed {flags[0].astype(int).tolist()}")
