import os
"""Tasks B (3, 5), C (f, h) and D."""
import time
from typing import Any
import numpy as np
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from harness import closed_loop, floor_cfg, dump, make_task, BATTERY, INVERTER, BERLIN, Loop, Run
from akkudoktoreos.optimization.planner import run_planning, warm_start_of
from akkudoktoreos.optimization.objective import Objective
from akkudoktoreos.optimization.kernel import simulate
from akkudoktoreos.optimization.search.moves import MoveContext
from akkudoktoreos.utils.datetimeutil import to_datetime

OUT = os.environ.get("RESERVE_OUT", os.path.join(os.path.dirname(__file__), "out"))
DAY = "2026-11-20"


def issue(t):
    return 0.000165 if t.hour < 5 else 0.000265


def price1(t):
    h = t.hour
    return 0.0001 if h < 5 else 0.00013 if 11 <= h < 15 else 0.0003


def T(h, day=DAY):
    return to_datetime(f"{day}T00:00:00", in_timezone=BERLIN).add(hours=h)


@pytest.mark.asyncio
@pytest.mark.parametrize("hour", [8, 16])
@pytest.mark.parametrize("soc", [49.0, 49.95, 50.0, 50.2, 51.0])
async def test_b3_window_flag(config_eos, fake_measurement, soc, hour):
    task = await make_task(config_eos, T(hour), soc, battery=floor_cfg("05:00", 19, mode=None),
                           price=issue, load_w=lambda t: 625.0)
    out = run_planning(task, None)
    p = out.plan
    fr = out.optimization_solution.solution.to_dataframe()
    n = 24 - hour
    allowed = fr["storage_discharge_allowed"].to_numpy()[:n]
    held = (p.battery_discharge_limit[0, :n] == 0) & (p.battery_grid_charge[0, :n] == 0) & (p.battery_export[0, :n] == 0)
    dis = p.battery_discharge_limit[0, :n] > 0
    bad = [(i, float(p.battery_grid_charge[0, i])) for i in range(n) if allowed[i] != 1.0]
    print(f"\nB3 soc={soc} h={hour}: slots={n} discharging={int(dis.sum())} held={int(held.sum())} "
          f"flag0={bad}")


@pytest.mark.asyncio
async def test_b5_adjacent(config_eos, fake_measurement):
    adj = {"reserve_mode": "planning_floor", "reserve_soc_time_windows": {"windows": [
        {"start_time": "06:00", "duration": "1 hour", "value": 60},
        {"start_time": "07:00", "duration": "1 hour", "value": 20}]}}
    only = {"reserve_mode": "planning_floor", "reserve_soc_time_windows": {"windows": [
        {"start_time": "07:00", "duration": "1 hour", "value": 20}]}}
    for name, bat in (("adjacent", adj), ("only20", only)):
        task = await make_task(config_eos, T(6), 60.0, battery=bat, price=lambda t: 0.000265,
                               load_w=lambda t: 2000.0, value=0.6)
        out = run_planning(task, None)
        cap = task.problem.batteries[0].capacity_wh
        soc = [float(x) for x in out.result.soc_pct[0][:4]]
        print(f"\nB5 {name}: floor={task.objective.planning_floors[0]} soc06-09={soc} "
              f"grid_charge_slot0={out.result.battery_grid_charge_ac_wh[0,0]:.0f} dlim0={out.plan.battery_discharge_limit[0,0]} "
              f"penalty={out.solution.objective.get('reserve_penalty_eur')}")


@pytest.mark.asyncio
async def test_b5_overlap(config_eos, fake_measurement):
    ov = {"reserve_mode": "planning_floor", "reserve_soc_time_windows": {"windows": [
        {"start_time": "12:00", "duration": "1 hour", "value": 70},
        {"start_time": "06:00", "duration": "16 hours", "value": 50}]}}
    task = await make_task(config_eos, T(0), 30.0, battery=ov, price=issue, load_w=lambda t: 625.0, value=0.2)
    out = run_planning(task, None)
    fl = out.task.objective.planning_floors[0]
    soc = [*out.result.soc_pct[0].tolist(), out.result.final_soc_wh[0] / task.problem.batteries[0].capacity_wh * 100]
    from akkudoktoreos.optimization.reserve import planning_floor_shortfall
    sf = planning_floor_shortfall(fl, soc)
    cap = task.problem.batteries[0].capacity_wh
    expect = sum(sf) / 100 * cap / 1000 * 0.2
    print(f"\nB5 overlap: count={fl.count} shortfalls={sf} penalty={out.solution.objective.get('reserve_penalty_eur')} "
          f"expected={expect:.4f} min06-22={min(soc[6:23]):.1f} soc12-13={soc[12]:.1f},{soc[13]:.1f}")
    # Idle plan penalty check
    from akkudoktoreos.optimization.kernel import Plan
    obj = Objective(task.problem, out.task.objective)
    idle = Plan.idle(task.problem)
    r = simulate(task.problem, idle)
    s2 = [*r.soc_pct[0].tolist(), r.final_soc_wh[0] / cap * 100]
    sf2 = planning_floor_shortfall(fl, s2)
    print(f"B5 overlap idle: shortfalls={sf2} penalty={obj.evaluate(idle, r).reserve_penalty_eur:.4f} "
          f"expected={sum(sf2)/100*cap/1000*0.2:.4f}")


@pytest.mark.asyncio
async def test_f_two_batteries(config_eos, fake_measurement):
    devices = {
        "batteries": {
            "storage": {**BATTERY, **floor_cfg("05:00", 19)},
            "storage2": {**BATTERY, **floor_cfg("05:00", 19, mode=None)},
        },
        "inverters": {
            "inverter": INVERTER,
            "inverter2": {"battery_id": "storage2", "profile_adjustment": {"nominal_power_w": 10000}},
        },
    }
    socs = {"storage": 30.0, "storage2": 30.0}
    previous = None
    rows = []
    cap = 29400.0
    for k in range(30):
        start = T(k)
        task = await make_task(config_eos, start, socs, devices=devices, price=issue, load_w=lambda t: 1250.0)
        out = run_planning(task, previous)
        ids = list(task.battery_ids)
        fls = out.task.objective.planning_floors
        fr = out.optimization_solution.solution.to_dataframe()
        row = [start.in_timezone(BERLIN).isoformat()[:16]]
        for i, bid in enumerate(ids):
            fl = fls[i]
            cur = None if fl is None or fl.running_period < 0 else round(fl.period_floor(fl.running_period), 1)
            col = f"{bid}_discharge_allowed"
            row += [bid, round(socs[bid], 1), cur, round(float(out.result.battery_grid_charge_ac_wh[i, 0])),
                    float(out.plan.battery_discharge_limit[i, 0]),
                    float(fr[col].iloc[0]) if col in fr.columns else None,
                    task.problem.batteries[i].discharge_floor_pct]
        rows.append(row)
        previous = warm_start_of(out.task, out.plan)
        for i, bid in enumerate(ids):
            socs[bid] = float(out.result.soc_wh[i, 1] / cap * 100)
        if k == 15:  # dryer on battery 1 (planning floor)
            socs["storage"] -= 3000 / cap * 100
    print("\nF two batteries (time, id, soc, floor, gridWh, dlim, allowed, discharge_floor_pct)")
    for r in rows:
        print(r)
    m1 = min(r[2] for r in rows if 5 <= int(r[0][11:13]) <= 23)
    m2 = min(r[9] for r in rows if 5 <= int(r[0][11:13]) <= 23)
    print("min window soc storage(planning_floor)=", m1, " storage2(window)=", m2)
    dump(f"{OUT}/f_two.json", rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["case1_h5", "noon_issue"])
async def test_h_executor_reads_flag(config_eos, fake_measurement, case):
    """Executor that discharges in held slots with discharge_allowed=1 (it cannot tell planned
    from unplanned load): the battery covers the forecast load the plan wanted from the grid."""
    holder = {}

    if case == "case1_h5":
        kw = dict(day=DAY, start_hour=5, hours=26, soc0=60.0, battery=floor_cfg("05:00", 19), price=price1)
        load = 1000.0
    else:
        kw = dict(day=DAY, start_hour=6, hours=24, soc0=50.0, battery=floor_cfg("12:00", 12), price=issue,
                  value=0.60, load_w=lambda t: 625.0)
        load = 625.0

    loop_ref = {}

    import harness
    orig = harness.closed_loop

    def disturb(k, exp):
        r = loop_ref["loop"].runs[k]
        if r.discharge_limit == 0 and r.grid_charge_wh <= 1 and r.allowed == 1.0:
            return exp - load / 29400 * 100
        return exp

    # need access to the loop while running: patch Loop creation
    real_loop_cls = harness.Loop

    class L(real_loop_cls):
        def __init__(self):
            super().__init__()
            loop_ref["loop"] = self

    harness.Loop = L
    try:
        loop = await orig(config_eos, disturb=disturb, **kw)
    finally:
        harness.Loop = real_loop_cls
    window = set(range(5, 24)) if case == "case1_h5" else set(range(12, 24))
    s = loop.summary(window)
    print(f"\nH {case}", {k: v for k, v in s.items() if k != 'floors'}); print(loop.table())
    dump(f"{OUT}/h_{case}.json", {"summary": s, "table": loop.table()})


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "window", "planning_floor"])
async def test_d_timing(config_eos, fake_measurement, mode):
    bat = {} if mode == "none" else floor_cfg("05:00", 19, mode=None if mode == "window" else "planning_floor")
    task = await make_task(config_eos, T(0), 30.0, battery=bat, price=issue, load_w=lambda t: 625.0)
    run_planning(task, None)  # warm up numba
    walls = []
    for _ in range(3):
        tic = time.perf_counter(); out = run_planning(task, None); walls.append(time.perf_counter() - tic)
    obj = Objective(task.problem, task.objective)
    ctx = MoveContext(task.problem, obj, task.search)
    sim = simulate(task.problem, out.plan)
    ctx.plan_single(out.plan, sim, 0)
    tic = time.perf_counter()
    for _ in range(20):
        ctx.plan_single(out.plan, sim, 0)
    ps = (time.perf_counter() - tic) / 20
    st = out.solution.statistics if hasattr(out.solution, "statistics") else None
    print(f"\nD {mode}: run_planning wall min={min(walls)*1000:.0f} ms (runs {[round(w*1000) for w in walls]}), "
          f"plan_single={ps*1000:.1f} ms")
