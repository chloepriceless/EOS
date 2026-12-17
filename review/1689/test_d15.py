import time
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401
from harness import floor_cfg, make_task, BERLIN
from akkudoktoreos.optimization.planner import run_planning
from akkudoktoreos.utils.datetimeutil import to_datetime


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["window", "planning_floor"])
async def test_d15(config_eos, fake_measurement, mode):
    bat = floor_cfg("05:00", 19, mode=None if mode == "window" else "planning_floor")
    t = to_datetime("2026-11-20T00:00:00", in_timezone=BERLIN)
    task = await make_task(config_eos, t, 30.0, battery=bat, price=lambda x: 0.000165 if x.hour < 5 else 0.000265,
                           load_w=lambda x: 625.0, interval=900, horizon=48)
    run_planning(task, None)
    walls = []
    for _ in range(2):
        tic = time.perf_counter(); run_planning(task, None); walls.append(time.perf_counter() - tic)
    print(f"\nD15 {mode}: slots={task.problem.slots} wall={[round(w, 2) for w in walls]} s")
