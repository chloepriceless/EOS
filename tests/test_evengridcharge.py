"""Even grid charging at nearly equal prices: the step after the OHMRAKEL42 search.

The kernel takes the charge efficiency as independent of the power. With quarter-hour prices
that differ by tenths of a cent, full power in the cheapest quarter hour is always a little
cheaper than even charging, so the plan jumps between full power and none.
``even_grid_charge`` spreads the same energy evenly over slots whose import prices lie within
a band, and takes the result only if the simulation shows that nothing else changes.

The tests on a ``PlanningProblem`` come first: every check of the step has a test that fails
without it. The tests of the planning from the configuration follow.
"""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, Sequence
from unittest.mock import AsyncMock, Mock

import numpy as np
import pandas as pd
import pytest
from test_ohmrakel42ems import (  # noqa: F401  (registers the fixture)
    configure,
    ems_world,
)
from test_requestfixtures import (  # noqa: F401  (registers the fixture)
    fake_measurement_fixture,
    resolve_task,
)

from akkudoktoreos.config.config import ConfigEOS
from akkudoktoreos.core.ems import EnergyManagement
from akkudoktoreos.core.emsettings import EnergyManagementMode
from akkudoktoreos.devices.models.appliance import ApplianceParams
from akkudoktoreos.devices.models.inverter import InverterParams
from akkudoktoreos.devices.models.storage import StorageParams
from akkudoktoreos.optimization import planner as planner_module
from akkudoktoreos.optimization.kernel import Plan, PlanningProblem, simulate
from akkudoktoreos.optimization.kernel.problem import GridConnection
from akkudoktoreos.optimization.kernel.simulate import SimulationResult
from akkudoktoreos.optimization.objective import (
    FullChargeTarget,
    Objective,
    ObjectiveSettings,
)
from akkudoktoreos.optimization.planner import run_planning
from akkudoktoreos.optimization.request import PlanningRequest, RuntimeForecasts
from akkudoktoreos.optimization.request import grid as grid_module
from akkudoktoreos.optimization.request.grid import published_slots
from akkudoktoreos.optimization.reserve import ReserveTargets, reserve_targets
from akkudoktoreos.optimization.search import check_plan
from akkudoktoreos.optimization.search import checks as checks_module
from akkudoktoreos.optimization.search import evencharge as evencharge_module
from akkudoktoreos.optimization.search.evencharge import (
    MAX_SIMULATIONS,
    EvenCharge,
    even_grid_charge,
    reserve_marks,
)
from akkudoktoreos.utils.datetimeutil import to_datetime

DIR_TESTDATA = Path(__file__).parent / "testdata"

# Band of half a cent per kWh [EUR/Wh].
HALF_CENT = 0.5 / 100_000.0
TENTHS = tuple(step / 10.0 for step in range(11))


def site(
    prices_ct: Sequence[float],
    load_wh: Sequence[float],
    pv_wh: Sequence[float],
    soc_pct: float,
    *,
    fraction: float = 1.0,
    import_limit_w: Optional[float] = None,
    floor_pct: Optional[Sequence[float]] = None,
) -> PlanningProblem:
    """Return a house with a 77 kWh battery that charges with up to 24 kW in steps of 2.4 kW."""
    return PlanningProblem(
        slot_duration_h=0.25,
        pv_wh=np.asarray(pv_wh, dtype=float),
        load_wh=np.asarray(load_wh, dtype=float),
        import_price_per_wh=np.asarray(prices_ct, dtype=float) / 100_000.0,
        feed_in_tariff_per_wh=np.full(len(prices_ct), 0.07 / 1000.0),
        batteries=(
            StorageParams(
                capacity_wh=77_000.0,
                initial_soc_pct=soc_pct,
                min_soc_pct=5.0,
                charging_efficiency=0.95,
                discharging_efficiency=0.95,
                max_charge_power_w=24_000.0,
                max_discharge_power_w=24_000.0,
                charge_rates=TENTHS,
                discharge_floor_pct=None if floor_pct is None else tuple(floor_pct),
            ),
        ),
        inverters=(InverterParams(max_power_w=30_000.0, max_ac_charge_power_w=24_000.0),),
        grid=GridConnection(import_limit_w=import_limit_w),
        first_slot_fraction=fraction,
    )


def small(
    prices_ct: Sequence[float],
    load_wh: float | Sequence[float],
    rated_w: float,
    capacity_wh: float,
    soc_pct: float,
    *,
    fraction: float = 1.0,
    pv_wh: Optional[Sequence[float]] = None,
    import_limit_w: Optional[float] = None,
    charge_rates: tuple[float, ...] = TENTHS,
    slot_duration_h: float = 0.25,
) -> PlanningProblem:
    """Return a house with a lossless battery of the given size and charge levels in tenths."""
    slots = len(prices_ct)
    load = np.full(slots, load_wh) if isinstance(load_wh, (int, float)) else np.asarray(load_wh)
    return PlanningProblem(
        slot_duration_h=slot_duration_h,
        pv_wh=np.zeros(slots) if pv_wh is None else np.asarray(pv_wh, dtype=float),
        load_wh=np.asarray(load, dtype=float),
        import_price_per_wh=np.asarray(prices_ct, dtype=float) / 100_000.0,
        feed_in_tariff_per_wh=np.full(slots, 0.07 / 1000.0),
        batteries=(
            StorageParams(
                capacity_wh=capacity_wh,
                initial_soc_pct=soc_pct,
                min_soc_pct=5.0,
                charging_efficiency=1.0,
                discharging_efficiency=1.0,
                max_charge_power_w=rated_w,
                max_discharge_power_w=rated_w,
                charge_rates=charge_rates,
            ),
        ),
        inverters=(InverterParams(max_power_w=30_000.0, max_ac_charge_power_w=rated_w),),
        grid=GridConnection(import_limit_w=import_limit_w),
        first_slot_fraction=fraction,
    )


def with_battery(problem: PlanningProblem, **changes: Any) -> PlanningProblem:
    """Return the problem with changed parameters of its battery."""
    return replace(problem, batteries=(replace(problem.batteries[0], **changes),))


# A battery that stores 95 % at full power and 94.92 % at half power and below: 1 kWh in two
# quarter hours with half the power stores 0.8 Wh less than in one with full power.
BETTER_AT_FULL_POWER: dict[str, Any] = {
    "charging_efficiency": 0.95,
    "charging_efficiency_curve": ((0.0, 0.9492), (0.5, 0.9492), (1.0, 0.95)),
}


def plan_of(
    problem: PlanningProblem, charge_w: Sequence[float], discharging: Sequence[int] = ()
) -> Plan:
    """Return a plan that charges with the given power per slot [W] and holds everywhere else.

    The battery may discharge only in the slots of ``discharging``.
    """
    plan = Plan.idle(problem)
    rated = problem.batteries[0].max_charge_power_w
    plan.battery_grid_charge[0] = np.asarray(charge_w, dtype=float) / rated
    plan.battery_discharge_limit[0] = 0.0
    plan.battery_discharge_limit[0, list(discharging)] = 1.0
    return plan


def reserve(required_pct: Sequence[float]) -> ObjectiveSettings:
    """Return objective settings with a reserve required at every slot boundary [%].

    ``required_pct`` has one value per boundary, from the start of slot 0 to the end of the
    last slot; 0 requires nothing.
    """
    targets = ReserveTargets(
        floor_percent=tuple(required_pct[1:]),
        required_percent=tuple(required_pct),
        relaxed_slots=0,
    )
    return ObjectiveSettings(reserve_targets=(targets,))


class Run:
    """A simulated and evaluated plan."""

    def __init__(self, problem: PlanningProblem, objective: Objective, plan: Plan) -> None:
        self.problem = problem
        self.plan = plan
        self.sim: SimulationResult = simulate(problem, plan)
        self.value = objective.evaluate(plan, self.sim)

    def soc_wh(self, boundary: int) -> float:
        """Return the state of charge at a slot boundary (0 ... slots) [Wh]."""
        if boundary < self.problem.slots:
            return float(self.sim.soc_wh[0, boundary])
        return float(self.sim.final_soc_wh[0])

    def charged_wh(self, slot: int) -> float:
        """Return the energy drawn from the grid for charging in a slot [Wh]."""
        return float(self.sim.battery_grid_charge_ac_wh[0, slot])

    def charge_power_w(self, slot: int) -> float:
        """Return the power drawn from the grid for charging in a slot [W]."""
        hours = self.problem.slot_duration_h * (
            self.problem.first_slot_fraction if slot == 0 else 1.0
        )
        return self.charged_wh(slot) / hours

    def net_import_w(self, slot: int) -> float:
        """Return the rounded net power at the grid connection in a slot [W]."""
        hours = self.problem.slot_duration_h * (
            self.problem.first_slot_fraction if slot == 0 else 1.0
        )
        net = self.sim.grid_import_wh[slot] - self.sim.grid_export_wh[slot]
        return float(np.floor(net / hours + 0.5))

    def import_cost_eur(self) -> float:
        """Return the cost of the grid import at the import prices [EUR]."""
        return float(np.sum(self.sim.grid_import_wh * self.problem.import_price_per_wh))


def charge_kw(plan: Plan) -> list[float]:
    """Return the planned grid charge power per slot [kW] of the 24 kW battery."""
    return [round(level * 24.0, 1) for level in plan.battery_grid_charge[0]]


def levels(plan: Plan) -> list[float]:
    """Return the planned grid charge level per slot."""
    return [round(float(level), 10) for level in plan.battery_grid_charge[0]]


def even(
    problem: PlanningProblem,
    plan: Plan,
    settings: Optional[ObjectiveSettings] = None,
    *,
    band: float = HALF_CENT,
    **options: Any,
) -> tuple[Optional[Plan], Run, Run, EvenCharge]:
    """Run the step.

    Returns:
        The new plan (None if the plan stays), the run of the plan before, the run of the plan
        the step leaves (the one before if the plan stays) and the outcome of the step.
    """
    objective = Objective(problem, settings)
    out = even_grid_charge(problem, objective, plan, price_band_per_wh=band, **options)
    before = Run(problem, objective, plan)
    after = before if out.plan is None else Run(problem, objective, out.plan)
    return out.plan, before, after, out


def morning() -> tuple[PlanningProblem, Plan, ObjectiveSettings]:
    """Return the winter morning of the test data: problem, plan of the search and objective.

    The day starts at 04:00. A reserve of 40 % applies from 06:00 (slot 8) to 22:15 (slot 72).
    """
    with (DIR_TESTDATA / "evengridcharge_morning.json").open("r") as handle:
        data = json.load(handle)
    slots = len(data["price_ct_per_kwh"])
    targets = reserve_targets(
        40.0, [8 <= slot <= 72 for slot in range(slots)], data["initial_soc_pct"]
    )
    problem = site(
        data["price_ct_per_kwh"],
        data["load_wh"],
        data["pv_wh"],
        data["initial_soc_pct"],
        fraction=data["first_slot_fraction"],
        import_limit_w=28_000.0,
        floor_pct=targets.floor_percent,
    )
    plan = plan_of(problem, data["grid_charge_w"], data["discharging_slots"])
    return problem, plan, ObjectiveSettings(reserve_targets=(targets,))


class TestMorning:
    """The winter morning: full power in single quarter hours becomes one even block."""

    def test_full_power_slots_become_an_even_block(self) -> None:
        problem, plan, settings = morning()
        assert charge_kw(plan)[:8] == [24.0, 0.0, 4.8, 0.0, 21.6, 0.0, 0.0, 2.4]
        new, before, after, out = even(problem, plan, settings)
        assert new is not None
        # 04:00 to 05:30 cost 33.11 ... 33.55 ct: one block with one power. 05:45 costs
        # 33.64 ct, 0.53 ct more than 04:00: it is a block of its own and keeps its 2.4 kW.
        assert charge_kw(new)[:8] == [7.2] * 7 + [2.4]
        assert charge_kw(new)[8:] == [0.0] * 68
        # The reserve from 06:00 on sees at least the same state of charge, and the plan rests
        # at its reserve in the same slots as before.
        assert after.soc_wh(8) >= before.soc_wh(8) - 1.0
        objective = Objective(problem, settings)
        marks_before = reserve_marks(problem, objective, before.sim)
        assert marks_before.any()
        assert np.array_equal(reserve_marks(problem, objective, after.sim), marks_before)
        assert after.value.reserve_penalty_eur <= before.value.reserve_penalty_eur + 1e-9
        # 1.8 ct more for the whole day, far below 0.5 ct for each of the 13 kWh charged.
        extra_eur = after.import_cost_eur() - before.import_cost_eur()
        assert extra_eur == pytest.approx(0.018, abs=0.001)
        charged_kwh = sum(before.charged_wh(slot) for slot in range(8)) / 1000.0
        assert charged_kwh == pytest.approx(13.2, abs=0.05)
        assert after.value.total_eur <= before.value.total_eur + 0.005 * charged_kwh
        assert out.objective is not None
        assert out.objective.total_eur == pytest.approx(after.value.total_eur, abs=1e-9)
        assert check_plan(problem, new) == []
        # Nothing but grid charging changes.
        assert np.array_equal(new.battery_pv_charge, plan.battery_pv_charge)
        assert np.array_equal(new.battery_export, plan.battery_export)
        assert np.array_equal(new.battery_discharge_limit, plan.battery_discharge_limit)
        # The step is cheap: a few dozen simulations of the 76 slots.
        assert 0 < out.simulations <= 100

    def test_the_plan_of_the_search_is_not_modified(self) -> None:
        problem, plan, settings = morning()
        untouched = plan.copy()
        new, _, _, _ = even(problem, plan, settings)
        assert new is not None and new is not plan
        assert np.array_equal(plan.battery_grid_charge, untouched.battery_grid_charge)
        assert np.array_equal(plan.battery_pv_charge, untouched.battery_pv_charge)


class TestSwitchedOff:
    """Where the step does nothing at all."""

    @pytest.mark.parametrize("band", [0.0, -HALF_CENT, float("nan"), float("inf")])
    def test_without_a_positive_band_the_plan_stays(self, band: float) -> None:
        problem, plan, settings = morning()
        new, _, _, out = even(problem, plan, settings, band=band)
        assert new is None and out.objective is None and out.simulations == 0

    def test_a_plan_without_grid_charging_stays(self) -> None:
        problem, _, settings = morning()
        idle = Plan.idle(problem)
        new, _, _, _ = even(problem, idle, settings)
        assert new is None

    @pytest.mark.parametrize(
        ("slot_duration_h", "changed"), [(0.25, True), (0.5, True), (1.0, False)]
    )
    def test_hourly_slots_stay(self, slot_duration_h: float, changed: bool) -> None:
        """Only on a grid of 15 or 30 minutes; hourly prices are averages."""
        problem = small(
            [30.0, 30.1, 30.2, 40.0], 0.0, 8000.0, 20_000.0, 20.0, slot_duration_h=slot_duration_h
        )
        new, _, _, out = even(problem, plan_of(problem, [8000.0, 0.0, 0.0, 0.0]))
        assert (new is not None) == changed
        if not changed:
            assert out.simulations == 0

    def test_two_batteries_stay(self) -> None:
        """The checks see one battery; a second one could take over its load."""
        one = small([30.0, 30.1, 30.2, 40.0], 0.0, 8000.0, 20_000.0, 20.0)
        plan_one = plan_of(one, [8000.0, 0.0, 0.0, 0.0])
        assert even(one, plan_one)[0] is not None
        two = replace(
            one,
            batteries=one.batteries * 2,
            inverters=(one.inverters[0], replace(one.inverters[0], battery_index=1)),
        )
        plan_two = Plan.idle(two)
        plan_two.battery_grid_charge[0] = plan_one.battery_grid_charge[0]
        plan_two.battery_discharge_limit[:] = 0.0
        new, _, _, out = even(two, plan_two)
        assert new is None and out.simulations == 0

    def test_the_step_stops_at_its_simulations(self) -> None:
        """Beyond the budget of simulations the plan stays."""
        hundredths = tuple(step / 100.0 for step in range(101))
        problem = small([30.0] * 96, 0.0, 4000.0, 200_000.0, 10.0, charge_rates=hundredths)
        plan = plan_of(problem, [4000.0 if slot % 2 == 0 else 0.0 for slot in range(96)])
        new, _, _, out = even(problem, plan)
        assert new is None and out.simulations == MAX_SIMULATIONS == 1000

    def test_a_smaller_budget_leaves_the_morning_as_it_is(self) -> None:
        problem, plan, settings = morning()
        new, _, _, out = even(problem, plan, settings, max_simulations=10)
        assert new is None and out.objective is None and out.simulations == 10
        new, _, _, out = even(problem, plan, settings, max_simulations=30)
        assert new is not None and out.simulations <= 30

    @pytest.mark.parametrize(("budget", "changed"), [(17, False), (18, True)])
    def test_the_final_check_of_the_plan_counts_as_a_simulation(
        self, monkeypatch: pytest.MonkeyPatch, budget: int, changed: bool
    ) -> None:
        """The morning needs 17 simulations and one more for the check of the result."""
        simulated = 0

        def counting(module: Any) -> None:
            original = module.simulate

            def count(*args: Any, **kwargs: Any) -> SimulationResult:
                nonlocal simulated
                simulated += 1
                return original(*args, **kwargs)

            monkeypatch.setattr(module, "simulate", count)

        counting(evencharge_module)
        counting(checks_module)
        problem, plan, settings = morning()
        objective = Objective(problem, settings)
        out = even_grid_charge(
            problem, objective, plan, price_band_per_wh=HALF_CENT, max_simulations=budget
        )
        assert (out.plan is not None) == changed
        assert out.simulations == simulated <= budget


class TestBlocks:
    """Which slots form a block."""

    def test_prices_beyond_the_band_stay(self) -> None:
        prices = [30.0, 31.0, 30.2, 31.2, 30.4, 40.0, 40.0, 40.0]
        problem = small(prices, 300.0, 24_000.0, 77_000.0, 20.0)
        plan = plan_of(problem, [24_000.0, 0.0, 24_000.0, 0.0, 24_000.0, 0.0, 0.0, 0.0])
        assert even(problem, plan)[0] is None
        # 1.5 ct take in the five slots from 30.0 to 31.2 ct, never the ones at 40 ct.
        wide, _, _, _ = even(problem, plan, band=1.5 / 100_000.0)
        assert wide is not None
        assert levels(wide) == [0.6, 0.6, 0.6, 0.6, 0.6, 0.0, 0.0, 0.0]

    def test_a_difference_equal_to_the_band_is_inside(self) -> None:
        """30.0 and 30.5 ct are 0.5 ct apart, whatever the rounding of the difference."""
        problem = small([30.0, 30.5, 40.0], 100.0, 8000.0, 20_000.0, 20.0)
        new, _, _, _ = even(problem, plan_of(problem, [8000.0, 0.0, 0.0]))
        assert new is not None and levels(new) == [0.5, 0.5, 0.0]

    def test_a_fixed_price_spreads_over_the_held_night(self) -> None:
        """Equal prices: the held slots before the block join it; the day stays as it is."""
        pv = [0.0] * 10 + [3000.0, 3000.0]
        problem = site([32.0] * 12, [300.0] * 12, pv, 20.0)
        plan = plan_of(problem, [0.0] * 3 + [24_000.0] * 2 + [0.0] * 7, discharging=(6, 7, 8, 9))
        new, before, after, _ = even(problem, plan)
        assert new is not None
        assert charge_kw(new) == [9.6, 9.6, 7.2, 7.2, 7.2, 7.2] + [0.0] * 6
        assert after.soc_wh(6) >= before.soc_wh(6) - 1.0
        assert np.allclose(
            after.sim.battery_pv_charge_wh, before.sim.battery_pv_charge_wh, atol=1.0
        )
        assert np.array_equal(new.battery_discharge_limit, plan.battery_discharge_limit)

    def test_slots_with_pv_charging_stay_outside(self) -> None:
        """A slot in which the battery charges from PV never joins a block."""
        pv = [0.0, 0.0, 0.0, 0.0, 2000.0, 2000.0, 0.0, 0.0]
        problem = small([30.0] * 8, 300.0, 8000.0, 20_000.0, 20.0, pv_wh=pv)
        new, before, after, _ = even(problem, plan_of(problem, [8000.0] + [0.0] * 7))
        assert before.sim.battery_pv_charge_wh[0, 4] > 0.0
        assert new is not None
        assert levels(new) == [0.3, 0.3, 0.2, 0.2, 0.0, 0.0, 0.0, 0.0]
        assert np.array_equal(after.sim.battery_pv_charge_wh, before.sim.battery_pv_charge_wh)

    def test_a_slot_with_pv_charging_gets_no_grid_charging(self) -> None:
        """The same where every other check would pass: energy is nearly free.

        In slot 0 the battery charges 400 Wh from PV. Grid charging on top of it would change
        nothing else, and at 1 ct/kWh a little more energy stays within the band.
        """
        problem = small([1.0] * 4, 0.0, 8000.0, 20_000.0, 20.0, pv_wh=[400.0, 0.0, 0.0, 0.0])
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 8000.0, 0.0, 0.0]))
        assert before.sim.battery_pv_charge_wh[0, 0] == pytest.approx(400.0)
        assert new is not None and levels(new) == [0.0, 0.4, 0.3, 0.3]
        assert after.charged_wh(0) == 0.0

    def test_a_held_full_charge_keeps_its_power(self) -> None:
        """The slots in which a due full charge is held stay at the highest level."""
        problem = small([30.0] * 6, 0.0, 4000.0, 10_000.0, 60.0)
        held = replace(problem.batteries[0], full_charge_hold_slots=2)
        problem = replace(problem, batteries=(held,))
        plan = plan_of(problem, [4000.0, 4000.0, 0.0, 0.0, 0.0, 0.0])
        assert check_plan(problem, plan) == []
        new, _, after, _ = even(problem, plan)
        assert levels(after.plan)[:2] == [1.0, 1.0]
        assert check_plan(problem, after.plan) == []

    def test_leading_held_slots_are_left_out(self) -> None:
        """Two level steps do not fill three slots without a gap; the last two take them."""
        problem = small([30.1, 30.2, 30.0], 100.0, 4000.0, 10_000.0, 5.0)
        new, _, _, _ = even(problem, plan_of(problem, [0.0, 0.0, 800.0]))
        assert new is not None and levels(new) == [0.0, 0.1, 0.1]

    def test_a_long_run_of_equal_prices_takes_the_slots_the_energy_fills(self) -> None:
        """One quarter hour at full power in 24 equal ones: ten slots take a tenth each.

        A window with more slots than level steps cannot be filled without a gap, so it is
        not tried and does not use up the windows of the block.
        """
        problem = small([30.0] * 24, 0.0, 4000.0, 20_000.0, 20.0)
        new, before, after, out = even(problem, plan_of(problem, [4000.0] + [0.0] * 23))
        assert new is not None and levels(new) == [0.1] * 10 + [0.0] * 14
        assert after.soc_wh(24) == pytest.approx(before.soc_wh(24), abs=1.0)

    def test_a_charging_slot_inside_a_long_run_is_spread_from_there(self) -> None:
        """One full quarter hour in the middle of 48 nearly equal ones: ten slots from it on."""
        prices = [30.0] * 48
        prices[15] = 29.9
        problem = small(prices, 0.0, 4000.0, 20_000.0, 20.0)
        charge_w = [0.0] * 48
        charge_w[15] = 4000.0
        new, before, after, _ = even(problem, plan_of(problem, charge_w))
        assert new is not None
        assert levels(new) == [0.0] * 15 + [0.1] * 10 + [0.0] * 23
        assert after.soc_wh(48) == pytest.approx(before.soc_wh(48), abs=1.0)

    def test_the_slots_a_window_fills_count_by_energy(self) -> None:
        """Levels from 10 % in steps of 2.5 %: full power still fills ten slots, not 37."""
        fine = (0.0,) + tuple(0.1 + step * 0.025 for step in range(37))
        problem = small([30.0] * 24, 0.0, 4000.0, 20_000.0, 20.0, charge_rates=fine)
        new, _, _, _ = even(problem, plan_of(problem, [4000.0] + [0.0] * 23))
        assert new is not None
        assert levels(new) == pytest.approx([0.1] * 10 + [0.0] * 14)

    def test_a_window_with_a_slot_that_charges_from_pv_is_not_spread(self) -> None:
        """A block before may have changed which slots charge from PV: every window is checked."""
        problem = small([30.0, 30.0], 0.0, 4000.0, 10_000.0, 20.0, pv_wh=[0.0, 300.0])
        objective = Objective(problem, None)
        work = evencharge_module._EvenCharging(
            problem,
            objective,
            battery=0,
            price_band_per_wh=HALF_CENT,
            until_slot=2,
            min_grid_import_w=0.0,
            max_simulations=MAX_SIMULATIONS,
        )
        state = work.state(plan_of(problem, [4000.0, 0.0]))
        assert state.sim.battery_pv_charge_wh[0, 1] > 100.0
        assert work.try_window(state, 0, 1) is None

    def test_equal_candidates_are_simulated_once(self) -> None:
        """Nine slots take 500 W at most: most level steps change nothing there.

        The evening after the block uses the energy, so charging late costs nothing more.
        """
        steps_of_50_w = tuple(step / 100.0 for step in range(101))
        load_wh = [0.0] * 6 + [1125.0] * 9 + [1000.0] * 8
        problem = small(
            [30.0] * 15 + [50.0] * 8,
            load_wh,
            5000.0,
            40_000.0,
            20.0,
            import_limit_w=5000.0,
            charge_rates=steps_of_50_w,
        )
        charge_w = [5000.0] * 5 + [3000.0] + [0.0] * 17
        plan = plan_of(problem, charge_w, discharging=range(15, 23))
        new, before, after, out = even(problem, plan)
        assert new is not None and out.simulations < MAX_SIMULATIONS
        assert max(levels(new)) < 1.0
        assert after.soc_wh(15) == pytest.approx(before.soc_wh(15), abs=1.0)

    def test_the_slots_a_window_fills_count_the_energy_really_charged(self) -> None:
        """The inverter lets 800 W through: a full level charges 200 Wh, two slots at 400 W."""
        problem = small([30.0] * 48, 0.0, 4000.0, 20_000.0, 20.0)
        limited = replace(problem.inverters[0], max_ac_charge_power_w=800.0)
        problem = replace(problem, inverters=(limited,))
        charge_w = [0.0] * 48
        charge_w[20] = 4000.0
        new, before, after, _ = even(problem, plan_of(problem, charge_w))
        assert before.charged_wh(20) == pytest.approx(200.0)
        assert new is not None
        assert levels(new) == [0.0] * 20 + [0.1, 0.1] + [0.0] * 26

    def test_a_block_that_stays_does_not_keep_the_slots_after_it(self) -> None:
        """The first charging slot is at the lowest level already; the second takes the slot between."""
        problem = small([30.8, 30.4, 30.0, 50.0], 0.0, 4000.0, 10_000.0, 20.0)
        new, _, _, _ = even(problem, plan_of(problem, [400.0, 0.0, 4000.0, 0.0]))
        assert new is not None and levels(new) == [0.1, 0.5, 0.5, 0.0]

    def test_the_level_below_the_import_limit_follows_the_efficiency_curve(self) -> None:
        """2095 W are left below the limit; at that load the inverter needs 2101 W for 2 kW.

        The constant efficiency of 96 % would take 2 kW for fitting (2083 W).
        """
        problem = small([30.0, 30.0], [0.0, 726.25], 4000.0, 10_000.0, 20.0, import_limit_w=5000.0)
        curved = replace(
            problem.inverters[0],
            ac_to_dc_efficiency=0.96,
            ac_to_dc_efficiency_curve=((0.0, 0.95), (0.1, 0.953), (1.0, 0.97)),
            max_ac_charge_power_w=5000.0,
        )
        problem = replace(problem, inverters=(curved,))
        new, before, after, _ = even(problem, plan_of(problem, [4000.0, 0.0]))
        assert float(np.max(before.sim.import_excess_wh)) <= 1e-6
        assert new is not None and levels(new) == [0.6, 0.4]
        assert float(np.max(after.sim.import_excess_wh)) <= 1e-6

    def test_a_slot_without_room_between_charging_slots_costs_no_simulations(self) -> None:
        """Below the import limit the middle slot of the second block can take no level.

        Such a block cannot charge without a gap: it is left before any simulation, and the
        spread of the first block stays.
        """
        steps_of_10_w = tuple(step / 400.0 for step in range(401))
        problem = small(
            [30.0, 30.0, 50.0, 30.0, 30.0, 30.0],
            [0.0, 0.0, 0.0, 0.0, 1000.0, 0.0],
            4000.0,
            20_000.0,
            20.0,
            import_limit_w=4000.0,
            charge_rates=steps_of_10_w,
        )
        plan = plan_of(problem, [2000.0, 0.0, 0.0, 4000.0, 0.0, 4000.0])
        new, _, _, out = even(problem, plan)
        assert new is not None and levels(new) == [0.25, 0.25, 0.0, 1.0, 0.0, 1.0]
        assert out.simulations < 300

    def test_slots_after_the_published_prices_stay_outside(self) -> None:
        """Where the prices are extrapolated, nothing is smoothed."""
        problem = small([30.0] * 4, 0.0, 4000.0, 10_000.0, 20.0)
        plan = plan_of(problem, [4000.0, 0.0, 0.0, 0.0])
        for until_slot in (None, 4, 99):
            everywhere, _, _, _ = even(problem, plan, until_slot=until_slot)
            assert everywhere is not None and levels(everywhere) == [0.3, 0.3, 0.2, 0.2]
        published, _, _, _ = even(problem, plan, until_slot=2)
        assert published is not None and levels(published) == [0.5, 0.5, 0.0, 0.0]
        assert even(problem, plan, until_slot=1)[0] is None
        assert even(problem, plan, until_slot=0)[0] is None
        # A charging slot after the published prices keeps its power, too.
        late = plan_of(problem, [0.0, 0.0, 4000.0, 0.0])
        assert even(problem, late, until_slot=2)[0] is None

    def test_a_new_charging_slot_switches_pv_charging_on(self) -> None:
        """Held slots with PV charging off join a block where there is no PV at all.

        Grid charging needs PV charging on (``check_plan``).
        """
        problem = small([30.0] * 4, 0.0, 4000.0, 10_000.0, 20.0, pv_wh=[0.0, 0.0, 0.0, 500.0])
        plan = plan_of(problem, [4000.0, 0.0, 0.0, 0.0])
        plan.battery_pv_charge[0, 1:] = 0.0
        new, _, _, _ = even(problem, plan)
        assert new is not None and levels(new) == [0.4, 0.3, 0.3, 0.0]
        assert new.battery_pv_charge[0].tolist() == [1.0, 1.0, 1.0, 0.0]
        assert check_plan(problem, new) == []

    def test_the_charging_slots_alone_when_the_larger_block_fails(self) -> None:
        """Spread over the whole night, the reserve from slot 3 on would be reached later."""
        problem = small([30.0] * 24, 100.0, 8000.0, 20_000.0, 20.0)
        plan = plan_of(problem, [8000.0, 0.0, 8000.0] + [0.0] * 21)
        new, before, after, _ = even(problem, plan, reserve([0.0] * 3 + [40.0] * 22))
        assert new is not None
        assert levels(new) == [0.7, 0.7, 0.6] + [0.0] * 21
        assert after.value.reserve_penalty_eur <= before.value.reserve_penalty_eur + 1e-9


class TestChargingSlots:
    """A charging slot keeps charging, without gaps, and really charges."""

    def test_a_charging_slot_keeps_charging(self) -> None:
        """A slot that charged does not become a mere hold, where the house could discharge it."""
        problem = small([30.0] * 3, [0.0, 0.0, 500.0], 4000.0, 20_000.0, 20.0)
        new, _, after, _ = even(problem, plan_of(problem, [0.0, 0.0, 800.0]))
        assert after.plan.battery_grid_charge[0, 2] > 0.0

    def test_a_charging_slot_at_the_import_limit_keeps_charging(self) -> None:
        """Also at the start of a block where the import limit leaves no level."""
        problem = small(
            [30.0] * 3, [900.25, 0.0, 0.0], 4000.0, 10_000.0, 20.0, import_limit_w=4000.0
        )
        new, _, after, _ = even(problem, plan_of(problem, [400.0, 4000.0, 0.0]))
        assert after.plan.battery_grid_charge[0, 0] > 0.0

    def test_no_gap_after_the_first_charging_slot(self) -> None:
        """Between two charging slots none stays at 0."""
        problem = small([30.1, 30.2, 30.0], 100.0, 4000.0, 10_000.0, 5.0)
        new, _, after, _ = even(problem, plan_of(problem, [0.0, 0.0, 800.0]))
        planned = after.plan.battery_grid_charge[0]
        first = int(np.flatnonzero(planned > 0.0)[0])
        assert np.all(planned[first:] > 0.0)

    def test_no_gap_where_the_import_limit_leaves_no_level(self) -> None:
        """Next to a high load no level fits: the block does not charge around that slot."""
        load = [400.0, 400.0, 2900.0] + [400.0] * 5
        problem = site([30.0] * 7 + [38.0], load, [0.0] * 8, 20.0, import_limit_w=12_000.0)
        new, _, after, _ = even(problem, plan_of(problem, [9600.0, 9600.0] + [0.0] * 6))
        planned = after.plan.battery_grid_charge[0, :7]
        charging = np.flatnonzero(planned > 0.0)
        assert np.all(planned[charging[0] : charging[-1] + 1] > 0.0)

    def test_a_new_charging_slot_really_charges(self) -> None:
        """Close to full a level may charge nothing: such a slot must not be told to charge."""
        problem = small([30.0] * 8, 100.0, 4000.0, 10_000.0, 98.0)
        new, _, after, _ = even(problem, plan_of(problem, [1200.0] + [0.0] * 7))
        assert new is not None and levels(new) == [0.1, 0.1] + [0.0] * 6
        for slot in np.flatnonzero(new.battery_grid_charge[0] > 0.0):
            assert after.charged_wh(int(slot)) > 1.0

    @pytest.mark.parametrize("load_wh", [20.0, 25.05])
    def test_charging_stays_above_the_minimum_import(self, load_wh: float) -> None:
        """With a dead band of 300 W the charging is not spread thinner than the band.

        25.05 Wh per slot are 100.2 W: the net import counts in whole watts.
        """
        problem = small([30.0] * 10, load_wh, 2000.0, 10_000.0, 20.0)
        plan = plan_of(problem, [2000.0] + [0.0] * 9)
        thin, _, _, _ = even(problem, plan)
        assert thin is not None and levels(thin) == [0.1] * 10
        new, _, after, _ = even(problem, plan, min_grid_import_w=300.0)
        assert new is not None and levels(new) == [0.2] * 5 + [0.0] * 5
        for slot in range(5):
            assert after.net_import_w(slot) > 300.0


class TestStateOfCharge:
    """The state of charge after the block and the reserve."""

    def test_the_state_of_charge_after_the_block_does_not_fall(self) -> None:
        """A later slot that charges less because of the levels must not lower the end."""
        problem = small([30.0, 30.0, 31.0], 0.0, 24_000.0, 10_000.0, 80.0, fraction=0.375)
        new, before, after, _ = even(problem, plan_of(problem, [7200.0, 0.0, 4800.0]))
        for boundary in (2, 3):
            assert after.soc_wh(boundary) >= before.soc_wh(boundary) - 1.0

    def test_the_losses_of_two_blocks_do_not_add_up(self) -> None:
        """Each block alone ends 0.8 Wh lower; both together would end 1.6 Wh lower."""
        problem = small([30.0, 30.0, 35.0, 35.0], 0.0, 4000.0, 10_000.0, 20.0)
        problem = with_battery(problem, **BETTER_AT_FULL_POWER)
        new, before, after, _ = even(problem, plan_of(problem, [4000.0, 0.0, 4000.0, 0.0]))
        assert new is not None and levels(new) == [0.5, 0.5, 1.0, 0.0]
        for boundary in range(2, 5):
            assert after.soc_wh(boundary) >= before.soc_wh(boundary) - 1.0

    def test_the_flows_after_two_blocks_do_not_drift(self) -> None:
        """Each block stores 0.8 Wh more and leaves 0.8 Wh less room for the PV after them."""
        better_at_half_power = {
            "charging_efficiency": 0.95,
            "charging_efficiency_curve": ((0.0, 0.9508), (0.5, 0.9508), (1.0, 0.95)),
        }
        problem = small(
            [30.0, 30.0, 35.0, 35.0, 40.0],
            0.0,
            4000.0,
            4000.0,
            40.0,
            pv_wh=[0.0, 0.0, 0.0, 0.0, 800.0],
        )
        problem = with_battery(problem, **better_at_half_power)
        new, before, after, _ = even(problem, plan_of(problem, [4000.0, 0.0, 4000.0, 0.0, 0.0]))
        assert before.sim.battery_pv_charge_wh[0, 4] > 100.0
        assert after.sim.battery_pv_charge_wh[0, 4] >= before.sim.battery_pv_charge_wh[0, 4] - 1.0
        assert after.sim.grid_export_wh[4] <= before.sim.grid_export_wh[4] + 1.0

    def test_the_plan_stays_at_its_reserve(self) -> None:
        """Where the plan arrives exactly at the reserve, it does not arrive above it.

        An executor holds the battery only while it rests at the reserve.
        """
        problem = small([30.0, 30.0, 30.0, 40.0], 0.0, 8000.0, 10_000.0, 30.2, fraction=0.99)
        settings = reserve([0.0, 0.0, 0.0, 50.0, 50.0])
        new, before, after, _ = even(problem, plan_of(problem, [8000.0, 0.0, 0.0, 0.0]), settings)
        reached_wh = 0.5005 * 10_000.0
        assert before.soc_wh(3) <= reached_wh
        assert after.soc_wh(3) <= reached_wh

    def test_the_reserve_is_missed_at_no_boundary_by_more(self) -> None:
        """The sum of the shortfalls may stay the same while one boundary gets worse."""
        problem = small([30.0] * 4, 0.0, 4000.0, 10_000.0, 20.0)
        required = [0.0, 25.0, 25.0, 40.0, 40.0]
        plan = plan_of(problem, [0.0, 4000.0, 4000.0, 0.0])
        new, before, after, _ = even(problem, plan, reserve(required))
        assert new is not None and levels(new) == [0.7, 0.7, 0.6, 0.0]
        for boundary in range(1, 5):
            short_before = max(required[boundary] * 100.0 - before.soc_wh(boundary), 0.0)
            short_after = max(required[boundary] * 100.0 - after.soc_wh(boundary), 0.0)
            assert short_after <= short_before + 1e-4

    def test_import_limit_and_reserve_are_kept(self) -> None:
        """A slot with a high load takes only what fits below the import limit."""
        prices = [30.0, 30.1, 30.2, 30.1, 30.3, 30.2, 30.0, 38.0]
        load = [400.0, 400.0, 2000.0, 400.0, 400.0, 400.0, 400.0, 400.0]
        limit_w = 12_000.0
        problem = site(prices, load, [0.0] * 8, 20.0, import_limit_w=limit_w)
        # In slot 2 the house takes 8 kW: below 12 kW only 2.4 kW of charging fit.
        plan = plan_of(problem, [9600.0, 9600.0] + [0.0] * 6)
        settings = reserve([0.0] * 4 + [26.0] * 5)
        new, before, after, _ = even(problem, plan, settings)
        assert new is not None
        assert charge_kw(new) == [7.2, 4.8, 2.4, 4.8, 0.0, 0.0, 0.0, 0.0]
        assert np.all(after.sim.grid_import_wh <= limit_w * 0.25 + 1e-6)
        assert np.all(after.sim.import_excess_wh <= before.sim.import_excess_wh + 1e-6)
        assert after.soc_wh(4) >= before.soc_wh(4) - 1.0
        assert after.value.reserve_penalty_eur <= before.value.reserve_penalty_eur + 1e-9
        assert check_plan(problem, new) == []

    def test_the_import_limit_counts_the_losses_of_the_inverter(self) -> None:
        """A level that fits at the battery may not fit at the grid connection.

        Below 12 kW the first slot has 620 Wh of room next to the house. The lowest level
        charges 600 Wh but draws 632 Wh through an inverter with 95 %: the slot stays out.
        """
        load = [2380.0] + [400.0] * 7
        limit_w = 12_000.0
        problem = site([30.0] * 7 + [38.0], load, [0.0] * 8, 20.0, import_limit_w=limit_w)
        lossy = replace(problem.inverters[0], ac_to_dc_efficiency=0.95)
        problem = replace(problem, inverters=(lossy,))
        plan = plan_of(problem, [0.0, 9600.0, 9600.0] + [0.0] * 5)
        new, before, after, _ = even(problem, plan)
        assert new is not None
        assert charge_kw(new) == [0.0, 4.8, 4.8, 2.4, 2.4, 2.4, 2.4, 0.0]
        assert np.all(after.sim.grid_import_wh <= limit_w * 0.25 + 1e-6)


class TestReserveMarks:
    """The slots in which a plan rests at its reserve."""

    def problem(self) -> PlanningProblem:
        return small([30.0] * 5, 0.0, 4000.0, 10_000.0, 30.0)

    def test_marks_follow_the_reserve_that_is_reached(self) -> None:
        problem = self.problem()
        objective = Objective(problem, reserve([0.0, 0.0, 0.0, 40.0, 40.0, 0.0]))
        # 30 % at the start, 40 % after slot 1: the battery rests at the reserve from then on.
        plan = plan_of(problem, [0.0, 4000.0, 0.0, 0.0, 0.0])
        marks = reserve_marks(problem, objective, simulate(problem, plan))
        assert marks.tolist() == [[False, True, True, True, False]]
        # 50 % after slot 1 are well above the reserve: no slot rests at it.
        above = plan_of(problem, [4000.0, 4000.0, 0.0, 0.0, 0.0])
        marks = reserve_marks(problem, objective, simulate(problem, above))
        assert marks.tolist() == [[False] * 5]

    def test_no_marks_without_a_reserve(self) -> None:
        problem = self.problem()
        plan = plan_of(problem, [0.0, 4000.0, 0.0, 0.0, 0.0])
        marks = reserve_marks(problem, Objective(problem), simulate(problem, plan))
        assert marks.shape == (1, 5) and not marks.any()


class TestOutsideTheBlock:
    """Outside the block the same flows and rules, inside only grid charging."""

    def test_inside_the_block_only_grid_charging_changes(self) -> None:
        """Spread charging would leave room for PV that the full battery fed in before."""
        problem = small([30.0] * 4, 0.0, 4000.0, 10_000.0, 80.0, pv_wh=[0.0, 0.0, 500.0, 0.0])
        new, before, after, _ = even(problem, plan_of(problem, [4000.0, 4000.0, 0.0, 0.0]))
        assert before.sim.grid_export_wh[2] == pytest.approx(500.0)
        assert np.allclose(
            after.sim.battery_pv_charge_wh, before.sim.battery_pv_charge_wh, atol=1.0
        )
        assert np.allclose(after.sim.grid_export_wh, before.sim.grid_export_wh, atol=1.0)

    @pytest.mark.parametrize("later_price_ct", [31.0, 0.0])
    def test_no_slot_after_the_block_charges_more(self, later_price_ct: float) -> None:
        """A block that charges 1 Wh less must not make a later slot charge 100 Wh more.

        Close to full the later slot falls back to a lower level; with a little more room it
        takes the higher one. Neither at a higher price nor for free: the plan outside the
        block stays as it was.
        """
        prices = [30.0, 30.0, later_price_ct]
        problem = small(prices, 0.0, 4000.0, 10_000.0, 90.005, fraction=0.998)
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 3200.0, 800.0]))
        assert before.charged_wh(2) == pytest.approx(100.0)
        assert after.charged_wh(2) <= before.charged_wh(2) + 1.0

    @pytest.mark.parametrize(
        ("pv_wh", "load_wh", "soc_pct", "charge_w", "fraction"),
        [
            (None, 100.0, 86.5, [7200.0, 0.0, 2400.0], 0.375),
            # PV keeps the state of charge the same although the slot stops charging.
            ([0.0, 0.0, 700.0], [0.0, 0.0, 100.0], 90.2, [0.0, 1200.0, 400.0], 0.7),
        ],
    )
    def test_a_slot_that_charged_after_the_block_keeps_charging(
        self,
        pv_wh: Optional[list[float]],
        load_wh: Any,
        soc_pct: float,
        charge_w: list[float],
        fraction: float,
    ) -> None:
        rated_w = 24_000.0 if pv_wh is None else 4000.0
        prices = [30.0, 30.0, 31.0] if pv_wh is None else [0.0] * 3
        problem = small(prices, load_wh, rated_w, 10_000.0, soc_pct, fraction=fraction, pv_wh=pv_wh)
        new, before, after, _ = even(problem, plan_of(problem, charge_w), min_grid_import_w=300.0)
        assert before.charged_wh(2) > 1.0
        assert after.charged_wh(2) > 1.0

    def test_pv_charging_after_the_block_does_not_shrink(self) -> None:
        """A block that stores 40 Wh more would leave 40 Wh less room for PV after it."""
        problem = small(
            [0.0, 0.0, 30.0],
            0.0,
            4000.0,
            2000.0,
            50.0,
            fraction=0.7,
            pv_wh=[0.0, 0.0, 800.0],
        )
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 1200.0, 0.0]))
        assert before.sim.battery_pv_charge_wh[0, 2] == pytest.approx(700.0)
        assert after.sim.battery_pv_charge_wh[0, 2] >= before.sim.battery_pv_charge_wh[0, 2] - 1.0
        assert after.sim.grid_export_wh[2] <= before.sim.grid_export_wh[2] + 1.0

    def test_the_minimum_import_also_counts_after_the_block(self) -> None:
        """A later charging slot must not fall below the dead band of the executor."""
        problem = small(
            [30.0, 30.0, 20.0], [30.0, 30.0, 20.0], 2000.0, 10_000.0, 98.5, fraction=0.25
        )
        plan = plan_of(problem, [800.0, 0.0, 400.0])
        new, before, after, _ = even(problem, plan, min_grid_import_w=300.0)
        assert before.net_import_w(2) > 300.0
        assert after.net_import_w(2) > 300.0

    def test_a_later_discharge_is_not_lost(self) -> None:
        """0.8 Wh less at the end of the block must not stop the discharge after it.

        The battery discharges from 31 % on. The search ends the block at 30.504 %, even
        charging at 30.496 %: the house would take 1 kWh more from the grid, for little money.
        """
        problem = small([30.0, 30.0, 0.1], [0.0, 0.0, 1300.0], 4000.0, 10_000.0, 21.004)
        from_31_pct = tuple(0.0 if pct <= 30 else 4000.0 for pct in range(101))
        problem = with_battery(
            problem, **BETTER_AT_FULL_POWER, discharge_power_limit_w_by_soc=from_31_pct
        )
        plan = plan_of(problem, [4000.0, 0.0, 0.0], discharging=(2,))
        new, before, after, _ = even(problem, plan)
        assert before.sim.battery_discharge_ac_wh[0, 2] == pytest.approx(1000.0)
        assert after.sim.battery_discharge_ac_wh[0, 2] >= 999.0
        assert after.sim.grid_import_wh[2] <= before.sim.grid_import_wh[2] + 1.0

    def test_pv_surplus_left_while_feeding_in_stays(self) -> None:
        """Whether PV surplus is left for charging while the house feeds in stays the same."""
        problem = small(
            [30.0, 30.0, 30.0, 40.0],
            0.0,
            4000.0,
            10_000.0,
            96.25,
            fraction=0.99,
            pv_wh=[0.0, 0.0, 0.0, 400.0],
        )
        new, before, after, _ = even(
            problem, plan_of(problem, [0.0, 1200.0, 0.0, 0.0]), min_grid_import_w=300.0
        )

        def surplus_left(run: Run) -> bool:
            return 1600.0 + run.net_import_w(3) > 300.0

        assert surplus_left(after) == surplus_left(before)

    def test_pv_surplus_counts_after_the_load_of_the_appliances(self) -> None:
        """A running appliance takes 400 W of the 2 kW of PV: 1600 W are surplus, as above."""
        problem = replace(
            small(
                [30.0, 30.0, 30.0, 40.0],
                0.0,
                4000.0,
                10_000.0,
                96.25,
                fraction=0.99,
                pv_wh=[0.0, 0.0, 0.0, 500.0],
            ),
            appliances=(
                ApplianceParams(run_energy_wh=(100.0,), pinned_load_wh=(0.0, 0.0, 0.0, 100.0)),
            ),
            appliance_cycles=(0,),
        )
        plain = small(
            [30.0, 30.0, 30.0, 40.0],
            0.0,
            4000.0,
            10_000.0,
            96.25,
            fraction=0.99,
            pv_wh=[0.0, 0.0, 0.0, 400.0],
        )
        for dead_band_w in (100.0, 200.0, 300.0):
            with_appliance, _, _, _ = even(
                problem, plan_of(problem, [0.0, 1200.0, 0.0, 0.0]), min_grid_import_w=dead_band_w
            )
            without, _, _, _ = even(
                plain, plan_of(plain, [0.0, 1200.0, 0.0, 0.0]), min_grid_import_w=dead_band_w
            )
            assert (with_appliance is None) == (without is None)
            if without is not None and with_appliance is not None:
                assert levels(with_appliance) == levels(without)


class TestCost:
    """The plan gets worse by at most the band per charged kWh."""

    def test_the_objective_grows_by_at_most_the_band(self) -> None:
        """In the last slot grid charging cannot pay off: its break-even penalty counts."""
        problem = small([30.0] * 3, 100.0, 4000.0, 10_000.0, 5.0)
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 4000.0, 0.0]))
        assert new is not None and levels(new) == [0.5, 0.5, 0.0]
        allowed_eur = 0.005 * before.charged_wh(1) / 1000.0
        assert after.value.total_eur <= before.value.total_eur + allowed_eur

    def test_the_import_cost_grows_by_at_most_the_band(self) -> None:
        """A reserve at the end credits 40 Wh more in the objective; they still cost money."""
        problem = small([30.0, 30.0], 0.0, 4000.0, 10_000.0, 20.0, fraction=0.7)
        settings = reserve([0.0, 0.0, 100.0])
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 1200.0]), settings)
        allowed_eur = 0.005 * before.charged_wh(1) / 1000.0
        assert after.import_cost_eur() <= before.import_cost_eur() + allowed_eur + 1e-9

    def test_the_cost_counts_only_charging_that_is_executed(self) -> None:
        """Below the dead band 50 Wh are not charged: 250 + 250 Wh cost more than 450 Wh."""
        problem = small([30.0, 30.0], 0.0, 2000.0, 10_000.0, 20.0)
        plan = plan_of(problem, [200.0, 1800.0])
        assert even(problem, plan)[0] is not None
        assert even(problem, plan, min_grid_import_w=300.0)[0] is None

    def test_no_penalty_grows(self) -> None:
        """A full charge that is due after slot 2 is not reached later, however cheap the miss."""
        problem = small([30.0] * 4, 0.0, 4000.0, 10_000.0, 80.0)
        settings = ObjectiveSettings(
            full_charge_targets=(FullChargeTarget(target_soc_pct=100.0, deadline_slot=3),),
            full_charge_miss_eur_per_pct=0.0001,
        )
        plan = plan_of(problem, [4000.0, 0.0, 4000.0, 0.0])
        new, before, after, _ = even(problem, plan, settings)
        assert new is not None and levels(new) == [0.7, 0.7, 0.6, 0.0]
        assert after.value.full_charge_penalty_eur <= before.value.full_charge_penalty_eur + 1e-9

    @pytest.mark.parametrize("miss_eur_per_pct", [0.0, 1e-9, 10.0])
    def test_a_full_charge_is_held_as_before_whatever_it_costs_to_miss(
        self, miss_eur_per_pct: float
    ) -> None:
        """Full after slot 1 and held for two slots: spread over four it is full at the end."""
        problem = small([0.0] * 4, 0.0, 4000.0, 10_000.0, 80.0)
        settings = ObjectiveSettings(
            full_charge_targets=(
                FullChargeTarget(target_soc_pct=100.0, deadline_slot=4, hold_slots=2),
            ),
            full_charge_miss_eur_per_pct=miss_eur_per_pct,
        )
        plan = plan_of(problem, [4000.0, 4000.0, 0.0, 0.0])
        new, before, after, _ = even(problem, plan, settings)
        assert before.soc_wh(2) == pytest.approx(10_000.0)
        for boundary in (2, 3, 4):
            assert after.soc_wh(boundary) >= 10_000.0 - 1.0

    def test_a_full_charge_that_is_reached_stays_reached(self) -> None:
        """Full after one quarter hour at full power; spread over two it would miss 0.8 Wh.

        The detection of a full charge has no allowance of 1 Wh.
        """
        problem = small([30.0, 30.0], 0.0, 4000.0, 10_000.0, 90.5)
        problem = with_battery(problem, **BETTER_AT_FULL_POWER)
        settings = ObjectiveSettings(
            full_charge_targets=(
                FullChargeTarget(target_soc_pct=100.0, deadline_slot=2, hold_slots=0),
            ),
            full_charge_miss_eur_per_pct=0.0,
        )
        new, before, after, _ = even(problem, plan_of(problem, [4000.0, 0.0]), settings)
        assert before.soc_wh(2) == pytest.approx(10_000.0, abs=1e-6)
        assert after.soc_wh(2) == pytest.approx(10_000.0, abs=1e-6)

    def test_half_a_level_more_counts_at_the_grid_connection(self) -> None:
        """Half a level of 100 W is 50 Wh in the battery and 55.6 Wh through a 90 % inverter.

        Free energy, so that the bound of the cost does not decide.
        """
        problem = small([0.0, 0.0], 0.0, 4000.0, 10_000.0, 20.0, fraction=0.75)
        lossy = replace(problem.inverters[0], ac_to_dc_efficiency=0.9)
        problem = replace(problem, inverters=(lossy,))
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 1200.0]))
        assert new is not None and levels(new) == [0.2, 0.2]
        more_wh = sum(after.charged_wh(slot) - before.charged_wh(slot) for slot in range(2))
        assert more_wh == pytest.approx(50.0 / 0.9)

    def test_the_objective_bound_allows_for_rounding(self) -> None:
        """Half of 1 kWh for 0.5 ct/kWh more is within the band, not 1e-16 EUR beyond it."""
        problem = small([30.0, 30.5], 100.0, 4000.0, 10_000.0, 20.0)
        new, before, after, _ = even(problem, plan_of(problem, [4000.0, 0.0]))
        assert new is not None and levels(new) == [0.5, 0.5]
        allowed_eur = 0.005 * before.charged_wh(0) / 1000.0
        assert after.value.total_eur == pytest.approx(before.value.total_eur + allowed_eur)

    def test_a_short_first_slot_does_not_charge_much_more(self) -> None:
        """Free energy: the objective does not see what a full level in a full slot adds."""
        problem = small([0.0] * 4, 100.0, 24_000.0, 77_000.0, 20.0, fraction=0.05)
        new, before, after, _ = even(problem, plan_of(problem, [24_000.0, 0.0, 0.0, 0.0]))
        half_level_wh = 0.5 * 0.1 * 24_000.0 * 0.25
        charged_before = sum(before.charged_wh(slot) for slot in range(4))
        charged_after = sum(after.charged_wh(slot) for slot in range(4))
        assert charged_after <= charged_before + half_level_wh + 1.0


class TestCloseToFull:
    """Close to full the kernel falls back to lower levels: more power can charge less."""

    def test_a_spread_is_still_found(self) -> None:
        # 1000 Wh are free, 4 kW, the first slot is a quarter long.
        problem = small([30.0] * 3, 0.0, 4000.0, 10_000.0, 90.0, fraction=0.25)
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 4000.0, 0.0]))
        assert new is not None and levels(new) == [0.8, 0.8, 0.0]
        assert after.soc_wh(2) >= before.soc_wh(2) - 1.0

    def test_the_smallest_spread_that_fits_is_taken(self) -> None:
        problem = small([30.1, 30.0, 40.0], 0.0, 4000.0, 10_000.0, 93.0, fraction=0.2)
        new, _, _, _ = even(problem, plan_of(problem, [0.0, 2800.0, 0.0]))
        assert new is not None and levels(new) == [0.5, 0.6, 0.0]

    def test_a_long_block_is_spread(self) -> None:
        problem = small([30.0] * 25, 0.0, 4000.0, 20_000.0, 51.5, fraction=0.25)
        charge_w = [1600.0] + [4000.0] * 9 + [0.0] * 14 + [2400.0]
        new, _, _, _ = even(problem, plan_of(problem, charge_w))
        assert new is not None and levels(new) == [0.4] * 25

    def test_the_peak_counts_the_power_really_charged(self) -> None:
        """A lower level that charges with the same power makes nothing more even."""
        problem = small([30.0] * 2, 0.0, 4000.0, 10_000.0, 98.0, fraction=0.125)
        new, before, after, _ = even(problem, plan_of(problem, [0.0, 4000.0]))
        peak_before = max(before.charge_power_w(slot) for slot in range(2))
        peak_after = max(after.charge_power_w(slot) for slot in range(2))
        assert new is None or peak_after < peak_before


# ---------------------------------------------------------------------------
# Planning from the configuration
# ---------------------------------------------------------------------------

DEVICES: dict[str, Any] = {
    "batteries": {
        "storage": {
            "min_soc_percentage": 10,
            "charge_rates": [0.0, 0.25, 0.5, 0.75, 1.0],
            "profile_adjustment": {"nominal_capacity_wh": 10000, "max_charge_power_w": 5000},
            # 40 % from 05:30 on: about 3 kWh have to be charged before.
            "reserve_soc_percentage": 40,
            "reserve_soc_time_windows": {
                "windows": [{"start_time": "05:30", "duration": "16 hours"}]
            },
        }
    },
    "inverters": {
        "inverter": {"battery_id": "storage", "profile_adjustment": {"nominal_power_w": 10000}}
    },
}
# A fixed winter day without a daylight saving change.
NIGHT = "2026-11-20T00:00:00+01:00"
# The quarter hours from 03:00 to 05:00 (slots 12 ... 19) differ by tenths of a cent [ct/kWh].
CHEAP_QUARTER_HOURS_CT = [30.0, 30.1, 30.05, 30.2, 30.15, 30.02, 30.12, 30.08]
CHEAP = slice(12, 20)
BAND_EUR_PER_KWH = 0.005


def night_forecasts(per_hour: int) -> dict[str, list[float]]:
    """Return two days from midnight: 31 ct/kWh, a little less from 03:00 to 05:00, no PV."""
    slots = 48 * per_hour
    prices_ct = [31.0] * slots
    for day in range(2):
        for quarter, price_ct in enumerate(CHEAP_QUARTER_HOURS_CT):
            # Hourly slots carry the average of their quarter hours.
            slot = (day * 96 + 12 + quarter) * per_hour // 4
            prices_ct[slot] = price_ct if per_hour == 4 else 30.1
    return {
        "pv_forecast_wh": [0.0] * slots,
        "total_load": [200.0 / per_hour] * slots,
        "electricity_price_per_wh": [price_ct / 100_000.0 for price_ct in prices_ct],
        "feed_in_tariff_per_wh": [0.00007] * slots,
    }


async def night_task(
    config_eos: ConfigEOS,
    band_eur_per_kwh: Optional[float],
    *,
    interval: int = 900,
    forecasts: Optional[dict[str, Any]] = None,
) -> Any:
    """Resolve the planning task of the winter night with the price band of the configuration."""
    if band_eur_per_kwh is not None:
        config_eos.merge_settings_from_dict(
            {
                "optimization": {
                    "search": {"even_grid_charge_price_band_eur_per_kwh": band_eur_per_kwh}
                }
            }
        )
    return await resolve_task(
        config_eos,
        DEVICES,
        {"storage": 10.0},
        interval=interval,
        horizon=24,
        forecasts=night_forecasts(3600 // interval) if forecasts is None else forecasts,
        start=NIGHT,
    )


class TestSetting:
    """The price band of the configuration reaches the planning task."""

    @pytest.mark.asyncio
    async def test_the_step_is_off_by_default(
        self, config_eos: ConfigEOS, fake_measurement: Any
    ) -> None:
        assert config_eos.optimization.search.even_grid_charge_price_band_eur_per_kwh == 0.0
        task = await night_task(config_eos, None)
        assert task.even_grid_charge_price_band_per_wh == 0.0

    @pytest.mark.asyncio
    async def test_the_band_per_kwh_becomes_a_band_per_wh(
        self, config_eos: ConfigEOS, fake_measurement: Any
    ) -> None:
        task = await night_task(config_eos, BAND_EUR_PER_KWH)
        assert task.even_grid_charge_price_band_per_wh == pytest.approx(5e-6)
        # Prices given with the request are all taken as published.
        assert task.forecasts.published_price_slots is None


class TestPlanning:
    """The step in a planning run."""

    @pytest.mark.asyncio
    async def test_without_a_band_the_step_does_not_run(
        self, config_eos: ConfigEOS, fake_measurement: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Band 0 leaves the plan of the search bit for bit: the step is not even called."""
        step = Mock(side_effect=RuntimeError("must not run"))
        monkeypatch.setattr(planner_module, "even_grid_charge", step)
        outcome = run_planning(await night_task(config_eos, 0.0))
        step.assert_not_called()
        assert outcome.search_plan is None
        assert outcome.warm_start_plan is outcome.plan
        assert "even_grid_charge" not in outcome.solution.statistics
        # The search charges with full power in single quarter hours.
        charge = outcome.plan.battery_grid_charge[0]
        assert charge[CHEAP].max() == 1.0 and charge[CHEAP].min() == 0.0

    @pytest.mark.asyncio
    async def test_with_a_band_the_charging_is_spread(
        self, config_eos: ConfigEOS, fake_measurement: Any
    ) -> None:
        plain = run_planning(await night_task(config_eos, 0.0))
        task = await night_task(config_eos, BAND_EUR_PER_KWH)
        outcome = run_planning(task)
        charge = outcome.plan.battery_grid_charge[0]
        assert plain.plan.battery_grid_charge[0, CHEAP].tolist() == [1, 0, 0.75, 0, 0, 0.75, 0, 0]
        # Seven quarter hours in a row with a quarter or half of the power; with the eighth
        # the plan would cost more than the band allows.
        assert charge[CHEAP].tolist() == [0.5, 0.25, 0.5, 0.25, 0.25, 0.5, 0.25, 0.0]
        assert charge[:12].sum() == 0.0 and charge[20:].sum() == 0.0
        # The reserve is there at 05:30 as before.
        assert outcome.result.soc_pct[0, 22] >= 40.0 - 1e-6
        # Everything but the grid charging is the plan of the search, bit for bit, and the
        # next run starts from the plan of the search.
        assert outcome.search_plan is not None
        assert outcome.warm_start_plan is outcome.search_plan
        for name in (
            "battery_grid_charge",
            "battery_discharge_limit",
            "battery_pv_charge",
            "battery_export",
        ):
            assert np.array_equal(getattr(outcome.search_plan, name), getattr(plain.plan, name))
        for name in ("battery_discharge_limit", "battery_pv_charge", "battery_export"):
            assert np.array_equal(getattr(outcome.plan, name), getattr(plain.plan, name))
        # The solution reports the plan that is executed and what the step did.
        figures = outcome.solution.statistics["even_grid_charge"]
        assert figures["changed_slots"] == 7
        assert 0 < figures["simulations"] <= MAX_SIMULATIONS
        objective = Objective(task.problem, task.objective)
        evaluated = objective.evaluate(outcome.plan, simulate(task.problem, outcome.plan))
        assert outcome.breakdown.total_eur == pytest.approx(evaluated.total_eur, abs=1e-9)
        charged_kwh = float(plain.result.battery_grid_charge_ac_wh[0, CHEAP].sum()) / 1000.0
        allowed_eur = BAND_EUR_PER_KWH * charged_kwh
        assert outcome.breakdown.total_eur <= plain.breakdown.total_eur + allowed_eur

    @pytest.mark.asyncio
    async def test_hourly_slots_are_planned_as_without_the_band(
        self, config_eos: ConfigEOS, fake_measurement: Any
    ) -> None:
        plain = run_planning(await night_task(config_eos, 0.0, interval=3600))
        outcome = run_planning(await night_task(config_eos, BAND_EUR_PER_KWH, interval=3600))
        assert plain.plan.battery_grid_charge[0].sum() > 0.0
        assert np.array_equal(outcome.plan.battery_grid_charge, plain.plan.battery_grid_charge)
        assert outcome.search_plan is None
        assert outcome.solution.statistics["even_grid_charge"] == {
            "changed_slots": 0,
            "simulations": 0,
        }

    @pytest.mark.asyncio
    async def test_slots_after_the_published_prices_keep_their_plan(
        self, config_eos: ConfigEOS, fake_measurement: Any
    ) -> None:
        """The planner hands the end of the published prices to the step."""
        plain = run_planning(await night_task(config_eos, 0.0))
        task = await night_task(config_eos, BAND_EUR_PER_KWH)
        task = replace(task, forecasts=replace(task.forecasts, published_price_slots=12))
        outcome = run_planning(task)
        assert np.array_equal(outcome.plan.battery_grid_charge, plain.plan.battery_grid_charge)
        assert outcome.search_plan is None

    @pytest.mark.asyncio
    async def test_a_failing_step_keeps_the_plan_of_the_search(
        self,
        config_eos: ConfigEOS,
        fake_measurement: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An error in the step never fails the run."""
        plain = run_planning(await night_task(config_eos, 0.0))
        task = await night_task(config_eos, BAND_EUR_PER_KWH)
        monkeypatch.setattr(
            planner_module, "even_grid_charge", Mock(side_effect=RuntimeError("injected"))
        )
        with caplog.at_level("WARNING"):
            outcome = run_planning(task)
        assert np.array_equal(outcome.plan.battery_grid_charge, plain.plan.battery_grid_charge)
        assert np.array_equal(outcome.plan.battery_pv_charge, plain.plan.battery_pv_charge)
        assert outcome.search_plan is None
        assert outcome.breakdown.total_eur == pytest.approx(plain.breakdown.total_eur, abs=1e-12)
        assert outcome.solution.statistics["even_grid_charge"] == {
            "changed_slots": 0,
            "simulations": 0,
            "failed": True,
        }
        assert "Even grid charging failed" in caplog.text
        assert "injected" in caplog.text


class TestWarmStart:
    """The step does not change what later runs find."""

    @pytest.mark.asyncio
    async def test_the_next_run_starts_from_the_plan_of_the_search(
        self,
        ems_world: EnergyManagement,  # noqa: F811
        config_eos: ConfigEOS,
    ) -> None:
        config_eos.merge_settings_from_dict(
            {
                "optimization": {
                    "search": {"even_grid_charge_price_band_eur_per_kwh": BAND_EUR_PER_KWH}
                }
            }
        )
        configure(config_eos, DEVICES, interval=900)
        await ems_world.run(
            start_datetime=to_datetime(NIGHT, in_timezone="Europe/Berlin"),
            mode=EnergyManagementMode.OPTIMIZATION,
            ohmrakel42_request=PlanningRequest(
                soc={"storage": 10.0}, forecasts=RuntimeForecasts(**night_forecasts(4))
            ),
        )
        outcome = ems_world.planning_outcome()
        assert outcome is not None and outcome.search_plan is not None
        assert not np.array_equal(
            outcome.plan.battery_grid_charge, outcome.search_plan.battery_grid_charge
        )
        warm_start = EnergyManagement._ohmrakel42_warm_start
        assert warm_start is not None and warm_start.plan is outcome.search_plan


class TestPublishedPrices:
    """Where the published prices end."""

    @pytest.mark.asyncio
    async def test_slots_up_to_the_last_published_interval_count(
        self, config_eos: ConfigEOS, fake_measurement: Any
    ) -> None:
        grid = (await night_task(config_eos, None)).grid
        assert published_slots(grid, None) is None
        # The interval that starts at 00:00 is the last one: slot 0 alone.
        assert published_slots(grid, grid.slot_start(0)) == 1
        assert published_slots(grid, grid.slot_start(47)) == 48
        # An hourly price from 23:00 on ends the day; the count stays on the safe side.
        assert published_slots(grid, to_datetime("2026-11-20T23:00:00+01:00")) == 93
        # Prices that ended before the run, and prices beyond the horizon.
        assert published_slots(grid, grid.slot_start(-8)) == 0
        assert published_slots(grid, grid.slot_start(400)) == 401

    def predictions(self, monkeypatch: pytest.MonkeyPatch, last_published: Any) -> None:
        """Let the request read the prices of the night from a provider."""
        series = night_forecasts(4)
        by_key = {"elecprice_marketprice_wh": series["electricity_price_per_wh"]}

        async def read(_prediction: Any, *, key: str, **kwargs: Any) -> Any:
            return np.asarray(by_key[key])

        price_provider = SimpleNamespace(record_keys=["elecprice_marketprice_wh"])
        if last_published != "not extended":
            price_provider.highest_orig_datetime = last_published
        providers = [
            SimpleNamespace(record_keys=["pvforecast_ac_power"], highest_orig_datetime=None),
            price_provider,
        ]
        prediction = Mock(update_data=AsyncMock(), enabled_providers=providers)
        monkeypatch.setattr(PlanningRequest, "prediction", prediction)
        monkeypatch.setattr(grid_module, "bounded_forecast_array", read)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("band_eur_per_kwh", "last_published", "expected"),
        [
            (BAND_EUR_PER_KWH, to_datetime("2026-11-20T03:45:00+01:00"), 16),
            # A provider that extends its prices and does not know yet where its source ends.
            (BAND_EUR_PER_KWH, None, 0),
            # A provider that does not extend its prices: every slot counts.
            (BAND_EUR_PER_KWH, "not extended", None),
            # Without the step nobody asks.
            (0.0, to_datetime("2026-11-20T03:45:00+01:00"), None),
        ],
    )
    async def test_the_request_asks_the_price_provider(
        self,
        config_eos: ConfigEOS,
        fake_measurement: Any,
        monkeypatch: pytest.MonkeyPatch,
        band_eur_per_kwh: float,
        last_published: Any,
        expected: Optional[int],
    ) -> None:
        self.predictions(monkeypatch, last_published)
        forecasts = {**night_forecasts(4), "electricity_price_per_wh": None}
        task = await night_task(config_eos, band_eur_per_kwh, forecasts=forecasts)
        assert task.forecasts.published_price_slots == expected

    @pytest.mark.asyncio
    async def test_prices_of_the_request_all_count_as_published(
        self, config_eos: ConfigEOS, fake_measurement: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The provider is not asked about prices it did not deliver."""
        self.predictions(monkeypatch, to_datetime("2026-11-20T03:45:00+01:00"))
        task = await night_task(config_eos, BAND_EUR_PER_KWH)
        assert task.forecasts.published_price_slots is None

    @pytest.mark.asyncio
    async def test_an_unreadable_end_of_the_prices_does_not_stop_the_run(
        self,
        config_eos: ConfigEOS,
        fake_measurement: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """No slot counts as published then: the plan of the search stays."""
        forecasts = {**night_forecasts(4), "electricity_price_per_wh": None}
        self.predictions(monkeypatch, to_datetime("2026-11-21T23:45:00+01:00"))
        plain = run_planning(await night_task(config_eos, 0.0, forecasts=forecasts))
        self.predictions(monkeypatch, "no date at all")
        with caplog.at_level("WARNING"):
            task = await night_task(config_eos, BAND_EUR_PER_KWH, forecasts=forecasts)
        assert task.forecasts.published_price_slots == 0
        assert "end of the published import prices cannot be read" in caplog.text
        outcome = run_planning(task)
        assert np.array_equal(outcome.plan.battery_grid_charge, plain.plan.battery_grid_charge)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("missing", "expected"), [(None, 16), ("00:30", 2), ("00:00", 0)])
    async def test_a_hole_in_the_source_prices_ends_the_published_slots(
        self,
        config_eos: ConfigEOS,
        fake_measurement: Any,
        monkeypatch: pytest.MonkeyPatch,
        missing: Optional[str],
        expected: int,
    ) -> None:
        """The provider fills a missing quarter hour; it is not a price of its source."""
        forecasts = {**night_forecasts(4), "electricity_price_per_wh": None}
        self.predictions(monkeypatch, to_datetime("2026-11-20T03:45:00+01:00"))
        stamps = pd.date_range(
            "2026-11-19T22:00:00+01:00", "2026-11-20T03:45:00+01:00", freq="15min"
        )
        if missing is not None:
            stamps = stamps[stamps != pd.Timestamp(f"2026-11-20T{missing}:00+01:00")]
        source = pd.Series(0.0003, index=stamps)
        price_provider = PlanningRequest.prediction.enabled_providers[1]
        price_provider.key_to_raw_series = AsyncMock(return_value=source)
        task = await night_task(config_eos, BAND_EUR_PER_KWH, forecasts=forecasts)
        assert task.forecasts.published_price_slots == expected

    @pytest.mark.asyncio
    async def test_a_failed_update_of_the_predictions_counts_no_slot_as_published(
        self, config_eos: ConfigEOS, fake_measurement: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The plan then uses the prices held, whose end the provider may no longer describe."""
        forecasts = {**night_forecasts(4), "electricity_price_per_wh": None}
        self.predictions(monkeypatch, to_datetime("2026-11-21T23:45:00+01:00"))
        task = await night_task(config_eos, BAND_EUR_PER_KWH, forecasts=forecasts)
        assert task.forecasts.published_price_slots is not None
        assert task.forecasts.published_price_slots > 0
        PlanningRequest.prediction.update_data.side_effect = RuntimeError("provider down")
        task = await night_task(config_eos, BAND_EUR_PER_KWH, forecasts=forecasts)
        assert task.forecasts.published_price_slots == 0

    @pytest.mark.asyncio
    async def test_only_the_published_night_is_spread(
        self, config_eos: ConfigEOS, fake_measurement: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Prices from the provider up to 03:45: the charging from 04:00 on keeps its plan."""
        self.predictions(monkeypatch, to_datetime("2026-11-20T03:45:00+01:00"))
        forecasts = {**night_forecasts(4), "electricity_price_per_wh": None}
        plain = run_planning(await night_task(config_eos, 0.0, forecasts=forecasts))
        outcome = run_planning(await night_task(config_eos, BAND_EUR_PER_KWH, forecasts=forecasts))
        before = plain.plan.battery_grid_charge[0]
        after = outcome.plan.battery_grid_charge[0]
        assert np.array_equal(after[16:], before[16:])
        assert not np.array_equal(after[12:16], before[12:16])
