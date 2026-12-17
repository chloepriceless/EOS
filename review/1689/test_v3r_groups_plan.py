import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa
import numpy as np
from harness import make_task, BERLIN
from akkudoktoreos.optimization.planner import run_planning
from akkudoktoreos.utils.datetimeutil import to_datetime

DAY = "2026-11-20"
def issue(t): return 0.000165 if t.hour < 5 else 0.000265

def cfg(windows, pct=50):
    return {"reserve_mode": "planning_floor", "reserve_soc_percentage": pct,
            "reserve_soc_time_windows": {"windows": [{"start_time": s, "duration": f"{h} hours"} for s, h in windows]}}

async def plan(config_eos, windows, soc=10.0, hour=0, value="auto", pv=lambda t: 0.0, load=lambda t: 625.0, price=issue, horizon=24):
    start = to_datetime(f"{DAY}T00:00:00", in_timezone=BERLIN).add(hours=hour)
    task = await make_task(config_eos, start, soc, battery=cfg(windows), value=value, price=price, load_w=load, pv_w=pv, horizon=horizon)
    out = run_planning(task, None)
    cap = task.problem.batteries[0].capacity_wh
    soc = [*out.result.soc_pct[0].tolist(), float(out.result.final_soc_wh[0] / cap * 100)]
    fl = out.task.objective.planning_floors[0]
    return out, soc, fl

def show(name, out, soc, fl, hour=0):
    gc = out.result.battery_grid_charge_ac_wh[0]
    print(f"\n{name}: groups={fl.groups} value={fl.value_eur_per_kwh:.4f} weights={sorted(set(getattr(fl, "entry_weights", ()) or ()))}"
          f" eff={sorted(set(round(x,1) for x in fl.effective_percents))} gridcharge_kWh={gc.sum()/1000:.2f} "
          f"cost={float((gc*out.result.import_price_per_wh).sum()):.3f} total={out.objective.total_eur if hasattr(out,'objective') else ''}")
    print("  soc by hour:", " ".join(f"{(hour+i)%24}:{s:.0f}" for i, s in enumerate(soc)))

@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["auto", 0.3])
async def test_add_morning_window(config_eos, fake_measurement, value):
    for w in ([("20:00", 1)], [("08:00", 1), ("20:00", 1)], [("08:00", 13)]):
        out, soc, fl = await plan(config_eos, w, value=value)
        show(f"value {value} windows {w}", out, soc, fl)
        print("  min soc boundaries 20-21:", min(soc[20:22]), " 08-09:", min(soc[8:10]))

@pytest.mark.asyncio
async def test_tiny_pv(config_eos, fake_measurement):
    for pvw in (0.0, 630.0):
        out, soc, fl = await plan(config_eos, [("08:00", 1), ("12:00", 1)], pv=lambda t, p=pvw: p if t.hour == 10 else 0.0)
        show(f"tiny pv {pvw - 625 if pvw else 0} W surplus at 10h", out, soc, fl)
