import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa
from harness import make_task, floor_cfg, BERLIN
from akkudoktoreos.optimization.planner import run_planning, warm_start_of
from akkudoktoreos.utils.datetimeutil import to_datetime

def issue(t): return 0.000165 if t.hour < 5 else 0.000265

@pytest.mark.asyncio
async def test_dbg(config_eos, fake_measurement):
    t0 = to_datetime("2026-11-20T06:00:00", in_timezone=BERLIN)
    soc, prev = 70.0, None
    for k in range(6):
        start = t0.add(seconds=900 * k)
        task = await make_task(config_eos, start, soc, battery=floor_cfg("05:00", 19), price=issue,
                               load_w=lambda t: 625.0, interval=900)
        if prev is not None:
            m = prev.reserve["storage"]
            mom = task.grid.observation.timestamp()
            print(f"\nrun {k}: obs {task.grid.observation} start {task.grid.start} measured {soc:.2f} expected {m.expected_percent(mom)} allowed {m.expected_percent(mom, use_permission=True)} pending {m.pending_percent} times0 {m.times[:3]} socs {m.soc_percent[:3]}")
        out = run_planning(task, prev)
        f = out.task.objective.planning_floors[0]
        print(f"  floor {f.period_floor(f.running_period):.2f} pending {f.pending_percent:.2f}")
        prev = warm_start_of(out.task, out.plan)
        cap = task.problem.batteries[0].capacity_wh
        soc = float(out.result.soc_wh[0, 1] / cap * 100) - 0.6
