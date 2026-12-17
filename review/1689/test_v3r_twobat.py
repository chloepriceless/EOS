import dataclasses, pytest
import numpy as np
from test_requestfixtures import fake_measurement_fixture  # noqa
from harness import make_task, BERLIN, BATTERY
from akkudoktoreos.optimization.planner import run_planning
from akkudoktoreos.optimization.kernel import Plan, simulate
from akkudoktoreos.utils.datetimeutil import to_datetime

DAY = "2026-11-20"
def issue(t): return 0.000165 if t.hour < 5 else 0.000265
FL = {"reserve_mode": "planning_floor", "reserve_soc_percentage": 50,
      "reserve_soc_time_windows": {"windows": [{"start_time": "16:00", "duration": "6 hours"}]}}

@pytest.mark.asyncio
@pytest.mark.parametrize("switchable", [False, True])
async def test_two(config_eos, fake_measurement, switchable):
    devices = {
        "batteries": {"a": {**BATTERY, **({"pv_charge_switchable": True} if switchable else {})}, "b": {**BATTERY, **FL}},
        "inverters": {"ia": {"battery_id": "a", "profile_adjustment": {"nominal_power_w": 10000}},
                      "ib": {"battery_id": "b", "profile_adjustment": {"nominal_power_w": 10000}}},
    }
    start = to_datetime(f"{DAY}T06:00:00", in_timezone=BERLIN)
    pv = lambda t: 4000.0 if 9 <= t.hour < 15 else 0.0
    task = await make_task(config_eos, start, {"a": 10.0, "b": 10.0}, devices=devices, price=issue,
                           load_w=lambda t: 625.0, pv_w=pv)
    print("\nswitchable", switchable, "ids", task.battery_ids)
    fl = task.objective.planning_floors
    idx = [i for i, f in enumerate(fl) if f is not None][0]
    f = fl[idx]
    print("floor battery", idx, "groups", f.groups, "caps", sorted(set(round(c, 1) for c in f.caps)), "eff", sorted(set(round(c,1) for c in f.effective_percents)))
    pr = task.problem
    cap = pr.batteries[idx].capacity_wh
    # a plan where the other battery takes no PV: what can the floored battery reach?
    plan = Plan.idle(pr); plan.battery_discharge_limit[:, :] = 0.0
    plan.battery_pv_charge[1 - idx, :] = 0.0
    r = simulate(pr, plan)
    print("reachable by floored battery if the other takes no PV, at 16h:", round(r.soc_pct[idx][10], 1), "end", round(r.soc_pct[idx][-1], 1))
    out = run_planning(task, None)
    soc = out.result.soc_pct[idx]
    print("planned soc of floored battery 16-22:", [round(x, 1) for x in soc[10:17]])
    print("planned soc of other battery 9-16:", [round(x, 1) for x in out.result.soc_pct[1-idx][3:11]])
    print("grid charge kWh", out.result.battery_grid_charge_ac_wh.sum(axis=1) / 1000)
