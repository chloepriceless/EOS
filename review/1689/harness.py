"""Closed-loop harness for PR 1689 review: hourly replanning, plan followed exactly."""

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import numpy as np
from test_requestfixtures import resolve_task

from akkudoktoreos.optimization.planner import carry_planning_floors, run_planning, warm_start_of
from akkudoktoreos.utils.datetimeutil import to_datetime

BERLIN = "Europe/Berlin"
BATTERY: dict[str, Any] = {
    "min_soc_percentage": 10,
    "charge_rates": [0.0, 0.25, 0.5, 0.75, 1.0],
    "profile_adjustment": {"nominal_capacity_wh": 29400, "max_charge_power_w": 6000},
}
INVERTER: dict[str, Any] = {"battery_id": "storage", "profile_adjustment": {"nominal_power_w": 10000}}


def floor_cfg(start: str, hours: int, pct: float = 50.0, mode: str = "planning_floor") -> dict:
    cfg = {
        "reserve_soc_percentage": pct,
        "reserve_soc_time_windows": {"windows": [{"start_time": start, "duration": f"{hours} hours"}]},
    }
    if mode:
        cfg["reserve_mode"] = mode
    return cfg


@dataclass
class Run:
    t: str
    soc: float
    floor: Optional[float]
    full: Optional[float]
    grid_charge_wh: float
    import_wh: float
    price_ct: float
    discharge_limit: float
    allowed: Optional[float]
    expected_next: float
    seconds: float


@dataclass
class Loop:
    runs: list[Run] = field(default_factory=list)

    def summary(self, window_hours: set[int]) -> dict[str, Any]:
        soc_in = [r.soc for r in self.runs if int(r.t[11:13]) in window_hours]
        charges = [(r.t, round(r.grid_charge_wh), r.price_ct) for r in self.runs if r.grid_charge_wh > 1]
        kwh = sum(r.grid_charge_wh for r in self.runs) / 1000
        eur = sum(r.grid_charge_wh / 1000 * r.price_ct / 100 for r in self.runs)
        return {
            "min_soc_window": round(min(soc_in), 2) if soc_in else None,
            "floors": [None if r.floor is None else round(r.floor, 1) for r in self.runs],
            "grid_charge_kwh": round(kwh, 2),
            "grid_charge_eur": round(eur, 3),
            "charges": charges,
            "max_charge_price_ct": max((c[2] for c in charges), default=None),
        }

    def table(self) -> str:
        lines = ["time              soc   floor  gridWh  impWh  ct    dlim  allow"]
        for r in self.runs:
            lines.append(
                f"{r.t[:16]} {r.soc:5.1f} {'' if r.floor is None else f'{r.floor:5.1f}':>6} "
                f"{r.grid_charge_wh:6.0f} {r.import_wh:6.0f} {r.price_ct:5.1f} {r.discharge_limit:4.2f} "
                f"{'' if r.allowed is None else r.allowed}"
            )
        return "\n".join(lines)


async def make_task(
    config_eos: Any,
    start: Any,
    soc: float | dict[str, float],
    *,
    battery: dict | None = None,
    devices: dict | None = None,
    value: Any = "auto",
    price: Callable[[Any], float],
    load_w: Callable[[Any], float] = lambda t: 1000.0,
    pv_w: Callable[[Any], float] = lambda t: 0.0,
    horizon: int = 24,
    interval: int = 3600,
) -> Any:
    midnight = start.start_of("day")
    n = 72 * 3600 // interval
    f = interval / 3600
    stamps = [midnight.add(seconds=i * interval) for i in range(n)]
    forecasts = {
        "pv_forecast_wh": [pv_w(s.in_timezone(BERLIN)) * f for s in stamps],
        "total_load": [load_w(s.in_timezone(BERLIN)) * f for s in stamps],
        "electricity_price_per_wh": [price(s.in_timezone(BERLIN)) for s in stamps],
        "feed_in_tariff_per_wh": [0.00007] * n,
    }
    extra = {
        "prediction": {"hours": 72},
        "optimization": {
            "algorithm": "OHMRAKEL42",
            "genetic": {
                "horizon_hours": horizon,
                "tail_horizon_hours": 0,
                "terminal_value_mode": "FIXED",
                "interval_sec": interval,
            },
            "penalties": {"battery_reserve_value": value},
        },
    }
    if devices is None:
        devices = {"batteries": {"storage": {**BATTERY, **(battery or {})}}, "inverters": {"inverter": INVERTER}}
    socs = soc if isinstance(soc, dict) else {"storage": soc}
    return await resolve_task(
        config_eos, devices, socs, interval=interval, horizon=horizon, forecasts=forecasts, start=start.isoformat(), extra=extra
    )


async def closed_loop(
    config_eos: Any,
    *,
    day: str,
    start_hour: int,
    hours: int,
    soc0: float,
    battery: dict,
    price: Callable[[Any], float],
    value: Any = "auto",
    load_w: Callable[[Any], float] = lambda t: 1000.0,
    pv_w: Callable[[Any], float] = lambda t: 0.0,
    disturb: Optional[Callable[[int, float], float]] = None,
    restart_at: set[int] = frozenset(),
    horizon: int = 24,
    battery_index: int = 0,
    interval: int = 3600,
) -> Loop:
    """disturb(run_index, expected_next_soc) -> measured next soc."""
    t0 = to_datetime(f"{day}T00:00:00", in_timezone=BERLIN).add(hours=start_hour)
    soc = soc0
    previous = None
    loop = Loop()
    for k in range(hours):
        start = t0.add(seconds=k * interval)
        task = await make_task(
            config_eos, start, soc, battery=battery, value=value, price=price, load_w=load_w, pv_w=pv_w,
            horizon=horizon, interval=interval,
        )
        if k in restart_at:
            previous = None
        tic = time.perf_counter()
        outcome = run_planning(task, previous)
        sec = time.perf_counter() - tic
        floors = outcome.task.objective.planning_floors
        fl = floors[battery_index] if floors else None
        cur = full = None
        if fl is not None and fl.running_period >= 0:
            cur = fl.period_floor(fl.running_period)
            fl0 = task.objective.planning_floors[battery_index]
            full = fl0.period_floor(fl0.running_period)
        res = outcome.result
        cap = task.problem.batteries[battery_index].capacity_wh
        expected = float(res.soc_wh[battery_index, 1] / cap * 100)
        frame = outcome.optimization_solution.solution.to_dataframe()
        col = "storage_discharge_allowed"
        allowed = float(frame[col].iloc[0]) if col in frame.columns else None
        loop.runs.append(
            Run(
                t=start.in_timezone(BERLIN).isoformat(),
                soc=soc,
                floor=cur,
                full=full,
                grid_charge_wh=float(res.battery_grid_charge_ac_wh[battery_index, 0]),
                import_wh=float(res.grid_import_wh[0]),
                price_ct=float(res.import_price_per_wh[0] * 100000),
                discharge_limit=float(outcome.plan.battery_discharge_limit[battery_index, 0]),
                allowed=allowed,
                expected_next=expected,
                seconds=sec,
            )
        )
        previous = warm_start_of(outcome.task, outcome.plan)
        soc = expected if disturb is None else disturb(k, expected)
        soc = min(max(soc, 0.0), 100.0)
    return loop


def dump(path: str, data: Any) -> None:
    with open(path, "w") as f:
        json.dump(data, f, indent=1, default=str)
