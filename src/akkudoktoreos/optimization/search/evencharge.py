"""Even grid charging at nearly equal import prices: a step after the search.

The kernel takes the charge efficiency as independent of the power. Where the import prices of
neighbouring slots differ by tenths of a cent, full power in the cheapest slot is therefore
always a little cheaper than even charging: the plan jumps between full power and none, and the
full-power slots move with every new forecast.

``even_grid_charge`` runs over the finished plan. It looks for runs of held slots (no
discharging, no export, no PV charging) in which the battery charges from the grid and the
import prices of all slots lie within a band. There it spreads the same energy evenly: all slots
on the same allowed charge level, the cheapest ones one level higher, until the state of charge
at the end of the block is reached again. Below a grid import limit a slot takes at most the
level that still fits.

A block is only taken if the simulation shows that

- inside the block nothing changes except grid charging (the import grows exactly by the grid
  charging; export, discharging and PV charging stay),
- no slot that charged before stops charging, and after the first charging slot of the block
  none stays at 0,
- every charging slot really charges, and its net import is above what the execution acts on,
- from the end of the block on the state of charge is nowhere lower than before and than in
  the plan of the search (the tolerance does not add up over several blocks),
- outside the block no slot charges more from the grid, imports more, or charges less from PV
  or discharges less, export and curtailment do not grow, and the net power at the grid
  connection stays on the same side of the band,
- no slot exceeds the grid import limit by more than before, no penalty of the objective
  grows, a due full charge is reached and held as before whatever a miss costs, and the
  reserve is missed at no slot boundary by more than before,
- the slots in which the plan rests at its reserve stay the same, and
- the objective and the cost of the import both get worse by at most the band times the
  energy charged in the block.

Otherwise the block is tried smaller (see ``windows``) and finally left as it is. Discharging, export, PV
charging, vehicles, appliances and heat are never changed. The step works on a grid of at most
30 minutes (hourly slots average the prices it looks at) and with exactly one battery (the
checks see the battery that is smoothed; with several, smoothing one could shift the load of
the others). It runs at most ``MAX_SIMULATIONS`` simulations, the final check of the plan
included; beyond that the plan stays.
"""

from dataclasses import dataclass
from typing import Optional

import numpy as np
from loguru import logger

from akkudoktoreos.optimization.kernel.problem import Plan, PlanningProblem
from akkudoktoreos.optimization.kernel.simulate import SimulationResult, simulate
from akkudoktoreos.optimization.objective import (
    Objective,
    ObjectiveBreakdown,
    held_full_charge_soc,
)
from akkudoktoreos.optimization.search.actions import (
    ac_charge_possible,
    held_slots,
    planned_levels,
    slot_scale,
)
from akkudoktoreos.optimization.search.checks import check_plan
from akkudoktoreos.optimization.search.settings import SearchSettings, SearchSpace

# Longest slot the step works on [h]: longer slots carry averaged prices.
MAX_SLOT_DURATION_H = 0.5
# Most simulations of one run; beyond that the plan stays as it is.
MAX_SIMULATIONS = 1000
# Most window sizes tried per block (the charging slots alone are always tried).
MAX_WINDOWS_PER_BLOCK = 12
# The state of charge may end this far below the one before [Wh].
SOC_TOLERANCE_WH = 1.0
# Rounding when the energy flows of a slot are compared [Wh].
FLOW_TOLERANCE_WH = 1.0
# Rounding when a price difference is compared with the band [EUR/Wh]: 30.5 - 30.0 ct is 0.5 ct.
PRICE_TOLERANCE_PER_WH = 1e-12
# Rounding when penalties are compared [EUR].
PENALTY_TOLERANCE_EUR = 1e-6
# Rounding when a cost is compared with what the band allows [EUR].
COST_TOLERANCE_EUR = 1e-9
# A battery this close above its reserve counts as resting at it [percent points].
RESERVE_REACHED_PCT = 0.05
# Rounding when the miss of a due full charge is compared [percent points].
FULL_CHARGE_PCT = 1e-9
# Rounding when control levels are compared.
LEVEL_TOLERANCE = 1e-9


@dataclass(frozen=True, eq=False)
class EvenCharge:
    """Outcome of the step.

    Attributes:
        plan: The plan with even grid charging; None if the plan stays as it is.
        objective: The objective of ``plan``; None without it.
        simulations: Number of simulations the step ran.
    """

    plan: Optional[Plan]
    objective: Optional[ObjectiveBreakdown]
    simulations: int


class _BudgetExhausted(Exception):
    """The step reached its number of simulations."""


@dataclass(frozen=True, eq=False)
class _State:
    """A simulated and evaluated plan."""

    plan: Plan
    sim: SimulationResult
    value: ObjectiveBreakdown


@dataclass(frozen=True)
class _Block:
    """A grid charging block: its charging slots and how far it may grow (all inclusive)."""

    first: int
    last: int
    start: int
    end: int


def boundary_soc_wh(result: SimulationResult, battery: int) -> np.ndarray:
    """Return the state of charge of a battery at every slot boundary (0 ... slots) [Wh]."""
    return np.append(result.soc_wh[battery], result.final_soc_wh[battery])


def reserve_marks(
    problem: PlanningProblem, objective: Objective, result: SimulationResult
) -> np.ndarray:
    """Return per battery and slot whether the plan rests at the reserve of the battery.

    A slot is marked when the reserve required at its end is reached or missed, and also the
    slots before it in which the battery already rests at that state of charge. An executor
    holds the battery there. This is the place to add further marks of the same kind, e.g. of
    a reserve that is only priced.

    Args:
        problem: The planning task.
        objective: The objective with the reserve of the batteries.
        result: Simulation of the plan from slot 0.

    Returns:
        Boolean array of shape ``(batteries, slots)``.
    """
    batteries = len(problem.batteries)
    slots = problem.slots
    marks = np.zeros((batteries, slots), dtype=bool)
    if not objective.has_reserve:
        return marks
    for battery, unit in enumerate(problem.batteries):
        reached_wh = RESERVE_REACHED_PCT / 100.0 * unit.capacity_wh
        required_wh = objective.reserve_wh(battery)
        end_wh = boundary_soc_wh(result, battery)[1:]
        for slot in range(slots - 1, -1, -1):
            required = required_wh[slot + 1]
            reached = required > 0.0 and end_wh[slot] <= required + reached_wh
            resting = (
                slot + 1 < slots
                and marks[battery, slot + 1]
                and abs(end_wh[slot] - end_wh[slot + 1]) <= reached_wh
            )
            marks[battery, slot] = reached or resting
    return marks


class _EvenCharging:
    """The step for one battery of a problem."""

    def __init__(
        self,
        problem: PlanningProblem,
        objective: Objective,
        battery: int,
        price_band_per_wh: float,
        until_slot: int,
        min_grid_import_w: float,
        max_simulations: int,
    ) -> None:
        self.problem = problem
        self.objective = objective
        self.battery = battery
        self.band = price_band_per_wh
        self.until = until_slot
        self.min_grid_import_w = min_grid_import_w
        self.max_simulations = max_simulations
        self.simulations = 0
        self.prices = problem.import_price_per_wh
        # Simulated hours per slot.
        self.hours = problem.slot_duration_h * slot_scale(problem)
        # Charge levels a plan may have, 0 first.
        self.levels = np.asarray((0.0,) + planned_levels(problem, problem.batteries[battery]))
        self.inverter = next(
            (inverter for inverter in problem.inverters if inverter.battery_index == battery), None
        )
        # What reaches the battery of the energy its inverter draws for charging. With an
        # efficiency curve this is an estimate; the simulation of a plan decides.
        self.ac_to_dc = (
            1.0 if self.inverter is None else max(self.inverter.ac_to_dc_efficiency, 1e-9)
        )
        # State of charge of the plan of the search at every slot boundary [Wh]: what the
        # blocks are measured against, so that their tolerances do not add up.
        self.search_soc_wh: Optional[np.ndarray] = None
        # Simulation of the plan of the search and the slots of the blocks spread so far: the
        # flows of all other slots are measured against it for the same reason.
        self.search_sim: Optional[SimulationResult] = None
        self.spread_slots = np.zeros(problem.slots, dtype=bool)

    def simulate(self, plan: Plan) -> SimulationResult:
        """Simulate a plan and count it.

        Raises:
            _BudgetExhausted: If the step has used its simulations.
        """
        if self.simulations >= self.max_simulations:
            raise _BudgetExhausted
        self.simulations += 1
        return simulate(self.problem, plan)

    def state(self, plan: Plan) -> _State:
        """Simulate and evaluate a plan."""
        sim = self.simulate(plan)
        return _State(plan, sim, self.objective.evaluate(plan, sim))

    def price_range(self, first: int, last: int) -> float:
        """Return the price difference over the slots ``first ... last`` [EUR/Wh]."""
        prices = self.prices[first : last + 1]
        return float(prices.max() - prices.min()) - PRICE_TOLERANCE_PER_WH

    def eligible(self, state: _State) -> np.ndarray:
        """Return the slots that may belong to a block.

        Held (no discharging, no export) and without PV charging, before the end of the
        published prices and after a held full charge. PV charging is on, or off where there is
        no PV (with grid charging it has to be on, see ``check_plan``).
        """
        problem, battery = self.problem, self.battery
        plan = state.plan
        slots = np.arange(problem.slots)
        pv_charge = plan.battery_pv_charge[battery]
        return np.asarray(
            (slots >= held_slots(problem, battery))
            & (slots < self.until)
            & np.isfinite(self.prices)
            & (plan.battery_export[battery] == 0.0)
            & (plan.battery_discharge_limit[battery] == 0.0)
            & (
                (np.abs(pv_charge - 1.0) <= LEVEL_TOLERANCE)
                | ((pv_charge == 0.0) & (problem.pv_wh <= 0.0))
            )
            & (state.sim.battery_pv_charge_wh[battery] <= 1e-6)
        )

    def cores(self, state: _State) -> list[tuple[int, int, list[tuple[int, int]]]]:
        """Return the runs of eligible slots with the charging slots joined inside them.

        Returns:
            Per run its first and last slot and its cores, in slot order: charging slots
            joined while their prices stay within the band, each as first and last slot.
        """
        eligible = self.eligible(state)
        level = state.plan.battery_grid_charge[self.battery]
        slots = self.problem.slots
        found: list[tuple[int, int, list[tuple[int, int]]]] = []
        slot = 0
        while slot < slots:
            if not eligible[slot]:
                slot += 1
                continue
            run_start = slot
            while slot < slots and eligible[slot]:
                slot += 1
            run_end = slot - 1
            cores: list[tuple[int, int]] = []
            for charging in range(run_start, run_end + 1):
                if level[charging] <= 0.0:
                    continue
                if cores and self.price_range(cores[-1][0], charging) <= self.band:
                    cores[-1] = (cores[-1][0], charging)
                else:
                    cores.append((charging, charging))
            if cores:
                found.append((run_start, run_end, cores))
        return found

    def grown(self, first: int, last: int, left_limit: int, right_limit: int) -> _Block:
        """Return the block of a core, grown within its limits while the prices stay in the band."""
        start, end = first, last
        growing = True
        while growing:
            growing = False
            if start > left_limit and self.price_range(start - 1, end) <= self.band:
                start -= 1
                growing = True
            if end < right_limit and self.price_range(start, end + 1) <= self.band:
                end += 1
                growing = True
        return _Block(first, last, start, end)

    def soc_wh(self, sim: SimulationResult) -> np.ndarray:
        """Return the state of charge of the battery at every slot boundary (0 ... slots) [Wh]."""
        return boundary_soc_wh(sim, self.battery)

    def soc_floor_wh(self, sim: SimulationResult) -> np.ndarray:
        """Return per slot boundary the state of charge a new block must not fall below [Wh].

        The higher one of ``sim`` and the plan of the search, less the tolerance: measured
        against the plan before the block alone, every block would get the tolerance anew.
        """
        floor_wh = self.soc_wh(sim)
        if self.search_soc_wh is not None:
            floor_wh = np.maximum(floor_wh, self.search_soc_wh)
        return np.asarray(floor_wh - SOC_TOLERANCE_WH)

    def full_charge_miss_pct(self, sim: SimulationResult) -> float:
        """Return by how much a simulated plan misses the due full charge of the battery [%].

        The state of charge counts as in the objective: the highest one before the deadline,
        held for the hold slots. 0 without a due full charge.
        """
        target = self.objective.full_charge_target(self.battery)
        if target is None:
            return 0.0
        target_pct, deadline_slot = target
        slots = self.problem.slots
        final_pct = np.nan
        if deadline_slot >= slots:
            capacity_wh = self.problem.batteries[self.battery].capacity_wh
            final_wh = float(sim.final_soc_wh[self.battery])
            final_pct = final_wh / capacity_wh * 100.0 if capacity_wh > 0.0 else 0.0
        reached_pct = held_full_charge_soc(
            np.empty(0),
            np.ascontiguousarray(sim.soc_pct[self.battery], dtype=float),
            min(max(deadline_slot, 0) + 1, slots),
            final_pct,
            self.objective.full_charge_window(self.battery),
        )
        return max(target_pct - float(reached_pct), 0.0)

    def net_import_w(self, sim: SimulationResult) -> np.ndarray:
        """Return the net power at the grid connection per slot in whole watts, import positive."""
        return np.asarray(np.floor((sim.grid_import_wh - sim.grid_export_wh) / self.hours + 0.5))

    def level_caps(self, state: _State, window: np.ndarray) -> np.ndarray:
        """Return per slot of the window the highest level that fits below the import limit.

        A level counts with what it draws at the grid connection through the inverter.
        """
        levels = self.levels
        caps = np.full(len(window), len(levels) - 1)
        limit_w = self.problem.grid.import_limit_w
        if limit_w is None:
            return caps
        sim = state.sim
        rated_w = self.problem.batteries[self.battery].max_charge_power_w
        other_wh = sim.grid_import_wh[window] - sim.battery_grid_charge_ac_wh[self.battery, window]
        room_wh = limit_w * self.hours[window] - other_wh
        for index, slot in enumerate(window):
            # What the room at the grid connection charges, converted as the simulation does:
            # with an efficiency curve at the load the room is of the inverter.
            ac_to_dc = self.ac_to_dc
            if self.inverter is not None and self.inverter.ac_to_dc_efficiency_curve:
                points, efficiencies = zip(*self.inverter.ac_to_dc_efficiency_curve)
                rated_wh = self.inverter.max_power_w * self.hours[slot]
                load = room_wh[index] / rated_wh if rated_wh > 0.0 else 1.0
                ac_to_dc = max(float(np.interp(load, points, efficiencies)), 1e-9)
            charged_wh = levels * rated_w * self.hours[slot]
            fitting = np.flatnonzero(charged_wh <= room_wh[index] * ac_to_dc + 1e-6)
            caps[index] = fitting[-1] if fitting.size else 0
        return caps

    def fillable_slots(self, state: _State, start: int, end: int) -> int:
        """Return how many slots the energy charged in ``start ... end`` fills at the lowest level.

        The energy is the one the simulation charges (an inverter or a nearly full battery may
        take less than the level asks for). One slot more is allowed for: the spread may
        charge up to half a level more.
        """
        charged_wh = float(state.sim.battery_grid_charge_ac_wh[self.battery, start : end + 1].sum())
        rated_w = self.problem.batteries[self.battery].max_charge_power_w
        lowest_wh = float(self.levels[1]) * rated_w * self.problem.slot_duration_h
        return int(charged_wh * self.ac_to_dc / lowest_wh + 1e-9) + 1 if lowest_wh > 0.0 else 1

    def windows(self, state: _State, block: _Block) -> list[tuple[int, int]]:
        """Return the windows to try for a block, the most promising first.

        A spread leaves no slot at 0 after its first charging slot, so a window with more
        slots than the charged energy fills works only where the slots left over are the first
        ones. The order is therefore:

        - the largest window, then shorter at its end down to the charging slots, then shorter
          at its start, each only if the energy fills it;
        - windows the energy fills that start at the first or end at the last charging slot
          (a charging slot in the middle of a long run of nearly equal prices);
        - the windows of the first group that the energy does not fill;
        - the charging slots alone, which are always tried.

        All but the last are limited to ``MAX_WINDOWS_PER_BLOCK`` together.
        """
        grown = [(block.start, end) for end in range(block.end, block.last - 1, -1)]
        grown += [(start, block.end) for start in range(block.start + 1, block.first + 1)]
        filled = [w for w in grown if w[1] - w[0] + 1 <= self.fillable_slots(state, *w)]
        around: list[tuple[int, int]] = []
        core = block.last - block.first + 1
        fillable = self.fillable_slots(state, block.first, block.last)
        for size in range(min(fillable, block.end - block.start + 1), core, -1):
            for window in (
                (block.first, block.first + size - 1),
                (block.last - size + 1, block.last),
            ):
                if block.start <= window[0] and window[1] <= block.end:
                    around.append(window)
        ordered = list(dict.fromkeys(filled + around + grown))[:MAX_WINDOWS_PER_BLOCK]
        if (block.first, block.last) not in ordered:
            ordered.append((block.first, block.last))
        return ordered

    def spread_plan(
        self, state: _State, window: np.ndarray, caps: np.ndarray, rank: np.ndarray, steps: int
    ) -> Plan:
        """Return the plan with ``steps`` level steps spread over the window, cheapest first."""
        battery, levels = self.battery, self.levels
        base, raised = divmod(steps, len(window))
        plan = state.plan.copy()
        charging = False
        for index, slot in enumerate(window):
            level = min(base + 1 if rank[index] < raised else base, caps[index])
            # A slot that charged keeps charging, and after the first charging slot none
            # stays at 0: a hold between two charging slots is a gap in the charging.
            if state.plan.battery_grid_charge[battery, slot] > 0.0 or charging:
                level = min(max(level, 1), max(caps[index], level))
            charging = charging or level > 0
            plan.battery_grid_charge[battery, slot] = levels[level]
            if levels[level] > 0.0:
                # Grid charging needs PV charging on; eligible slots have no PV to charge from.
                plan.battery_pv_charge[battery, slot] = 1.0
        return plan

    def try_window(self, state: _State, start: int, end: int) -> Optional[_State]:
        """Return the state with even charging in ``start ... end``, None if a check fails."""
        problem, battery, levels = self.problem, self.battery, self.levels
        window = np.arange(start, end + 1)
        size = len(window)
        old_levels = state.plan.battery_grid_charge[battery, window]
        old_max = float(old_levels.max())
        if size < 2 or old_max <= 0.0 or old_max - float(old_levels.min()) <= LEVEL_TOLERANCE:
            return None
        # A block spread before may have changed where the battery charges from PV.
        if not np.all(self.eligible(state)[window]):
            return None
        caps = self.level_caps(state, window)
        # From the first slot that charged on every slot has to charge: where the import limit
        # leaves no level for one of them, no spread of this window is without a gap.
        if np.any(caps[int(np.flatnonzero(old_levels > 0.0)[0]) :] == 0):
            return None
        # The cheapest slots take the higher level first.
        order = np.lexsort((np.arange(size), self.prices[window]))
        rank = np.empty(size, dtype=np.int64)
        rank[order] = np.arange(size)
        target_wh = float(self.soc_floor_wh(state.sim)[end + 1])
        # The smallest spread that reaches the state of charge at the end of the block again
        # and whose highest level is below the old one (otherwise nothing gets more even).
        # Close to full this is not monotonic (the kernel falls back to lower levels, so more
        # power can charge less): one after the other, bounded by the simulations of the step.
        old_top = int(np.flatnonzero(levels <= old_max + LEVEL_TOLERANCE)[-1])
        plan: Optional[Plan] = None
        sim: Optional[SimulationResult] = None
        tried: Optional[np.ndarray] = None
        for steps in range(size * max(old_top - 1, 0) + 1):
            candidate = self.spread_plan(state, window, caps, rank, steps)
            # Where the import limit or the lowest level holds a slot, a step more changes
            # nothing: the same plan is not simulated again.
            spread = candidate.battery_grid_charge[battery, window]
            if tried is not None and np.array_equal(spread, tried):
                continue
            tried = spread.copy()
            simulated = self.simulate(candidate)
            if self.soc_wh(simulated)[end + 1] >= target_wh:
                plan, sim = candidate, simulated
                break
        if plan is None or sim is None:
            return None
        new_levels = plan.battery_grid_charge[battery, window]
        if float(new_levels.max()) >= old_max - LEVEL_TOLERANCE:
            return None
        # No gap after the first charging slot and no former charging slot at 0, also at the
        # start of the block and where the import limit leaves no level.
        charging = np.flatnonzero(new_levels > 0.0)
        if charging.size and np.any(new_levels[charging[0] :] <= 0.0):
            return None
        if np.any((old_levels > 0.0) & (new_levels <= 0.0)):
            return None
        new = _State(plan, sim, self.objective.evaluate(plan, sim))
        outside = np.ones(problem.slots, dtype=bool)
        outside[window] = False
        if not self.flows_kept(state, new, window, outside):
            return None
        if not self.bounds_kept(state, new, window, outside):
            return None
        # Last, the marks: the same slots rest at the reserve. Inside the block a mark does not
        # count where the plan charges now.
        charges_now = ~outside & (plan.battery_grid_charge[battery] > 0.0)
        old_marks = reserve_marks(problem, self.objective, state.sim)
        new_marks = reserve_marks(problem, self.objective, new.sim)
        if np.any((old_marks != new_marks) & ~charges_now[None, :]):
            return None
        return new

    def flows_kept(self, old: _State, new: _State, window: np.ndarray, outside: np.ndarray) -> bool:
        """Return whether the grid charging is more even and executable and the rest stays.

        ``outside`` marks the slots that do not belong to the window.
        """
        problem, battery = self.problem, self.battery
        unit = problem.batteries[battery]
        before, after = old.sim, new.sim
        hours = self.hours
        old_charged = before.battery_grid_charge_ac_wh[battery]
        new_charged = after.battery_grid_charge_ac_wh[battery]
        new_level = new.plan.battery_grid_charge[battery]

        # The peak counts by the power really charged: close to full a lower level charges more.
        old_peak_w = float((old_charged[window] / hours[window]).max())
        new_peak_w = float((new_charged[window] / hours[window]).max())
        if new_peak_w >= old_peak_w - 1.0:
            return False
        # More energy than before only by half a level at most (e.g. when a short first slot
        # cannot take the energy and one level in a full slot exceeds it).
        # Both at the grid connection: a level is power at the battery.
        step = float(np.diff(self.levels).min())
        half_level_wh = (
            0.5 * step * unit.max_charge_power_w * problem.slot_duration_h / self.ac_to_dc
        )
        more_wh = float(new_charged[window].sum() - old_charged[window].sum())
        if more_wh > half_level_wh + FLOW_TOLERANCE_WH:
            return False
        # Inside the block every charging slot really charges and can be executed: below the
        # minimum net import an executor that follows the grid connection does not charge.
        new_net_w = self.net_import_w(after)
        charges = new_level[window] > 0.0
        executed = (new_charged[window] > FLOW_TOLERANCE_WH) & (
            new_net_w[window] > self.min_grid_import_w
        )
        if np.any(charges & ~executed):
            return False
        # Outside the block no slot charges more from the grid than before, and a slot that
        # charged keeps charging (also if PV keeps its state of charge the same).
        if np.any(new_charged[outside] > old_charged[outside] + FLOW_TOLERANCE_WH):
            return False
        charged_before = old_charged > FLOW_TOLERANCE_WH
        if np.any(outside & charged_before & (new_charged <= FLOW_TOLERANCE_WH)):
            return False
        # From the end of the block on the state of charge is nowhere lower than before and
        # than in the plan of the search (this also catches later slots that charge less).
        after_block = slice(int(window[-1]) + 1, None)
        if np.any(self.soc_wh(after)[after_block] < self.soc_floor_wh(before)[after_block]):
            return False
        # Outside the block the plan is the same; the net power at the grid connection must
        # not change what an executor does there.
        if np.any(self.grid_rules(after)[outside] != self.grid_rules(before)[outside]):
            return False
        return True

    def grid_rules(self, sim: SimulationResult) -> np.ndarray:
        """Return per slot what an executor that follows the grid connection does.

        Columns: import above the band (charging or holding), import at all, feed-in below the
        band, the battery feeds in as well, and PV surplus is left for charging while feeding
        in. The band is the minimum net import of the step. The PV surplus is what the load of
        the site leaves, appliances, vehicles and heat included, without grid charging.
        """
        dead_band_w = self.min_grid_import_w
        net_w = self.net_import_w(sim)
        site_load_wh = sim.load_wh - sim.battery_grid_charge_ac_wh.sum(axis=0)
        surplus_w = np.maximum((self.problem.pv_wh - site_load_wh) / self.hours, 0.0)
        importing = net_w > dead_band_w
        exporting = net_w < -dead_band_w
        battery_exports = exporting & (-net_w - surplus_w > 0.0)
        surplus_left = exporting & ~battery_exports & (surplus_w + net_w > dead_band_w)
        return np.column_stack((importing, net_w > 0.0, exporting, battery_exports, surplus_left))

    def executed_import_cost(self, state: _State) -> float:
        """Return the cost of the import with the grid charging that is executed [EUR].

        Grid charging of a slot whose net import is not above the minimum is not executed.
        """
        sim = state.sim
        charged = sim.battery_grid_charge_ac_wh[self.battery]
        dropped = (state.plan.battery_grid_charge[self.battery] > 0.0) & (
            self.net_import_w(sim) <= self.min_grid_import_w
        )
        executed_wh = sim.grid_import_wh - np.where(dropped, charged, 0.0)
        return float(np.sum(executed_wh * self.prices))

    def bounds_kept(
        self, old: _State, new: _State, window: np.ndarray, outside: np.ndarray
    ) -> bool:
        """Return whether only grid charging changes in the block and the plan stays in bounds.

        ``outside`` marks the slots that do not belong to the window.
        """
        problem, battery = self.problem, self.battery
        before, after = old.sim, new.sim
        tolerance = FLOW_TOLERANCE_WH

        def close(left: np.ndarray, right: np.ndarray) -> bool:
            return bool(np.all(np.abs(left - right) <= tolerance))

        # Inside the block: the import grows exactly by the grid charging, nothing else moves.
        charged = (
            after.battery_grid_charge_ac_wh[battery, window]
            - before.battery_grid_charge_ac_wh[battery, window]
        )
        only_grid_charge = (
            close(after.grid_import_wh[window] - before.grid_import_wh[window], charged)
            and close(after.grid_export_wh[window], before.grid_export_wh[window])
            and close(
                after.battery_discharge_ac_wh[:, window], before.battery_discharge_ac_wh[:, window]
            )
            and close(after.battery_pv_charge_wh[:, window], before.battery_pv_charge_wh[:, window])
        )
        if not only_grid_charge:
            return False
        # Outside the block: no less PV charging or discharging, no more import, export or
        # curtailment. A state of charge that is a little lower must not stop a discharge.
        if (
            np.any(after.grid_import_wh[outside] > before.grid_import_wh[outside] + tolerance)
            or np.any(
                after.battery_discharge_ac_wh[:, outside]
                < before.battery_discharge_ac_wh[:, outside] - tolerance
            )
            or np.any(after.grid_export_wh[outside] > before.grid_export_wh[outside] + tolerance)
            or np.any(
                after.export_curtailed_wh[outside] > before.export_curtailed_wh[outside] + tolerance
            )
            or np.any(
                after.battery_pv_charge_wh[:, outside]
                < before.battery_pv_charge_wh[:, outside] - tolerance
            )
        ):
            return False
        # The same against the plan of the search, in the slots no block has spread: there the
        # allowance of one block must not add up with those of the blocks before it.
        search = self.search_sim
        untouched = outside & ~self.spread_slots
        if search is not None and (
            np.any(after.grid_import_wh[untouched] > search.grid_import_wh[untouched] + tolerance)
            or np.any(
                after.battery_discharge_ac_wh[:, untouched]
                < search.battery_discharge_ac_wh[:, untouched] - tolerance
            )
            or np.any(
                after.grid_export_wh[untouched] > search.grid_export_wh[untouched] + tolerance
            )
            or np.any(
                after.export_curtailed_wh[untouched]
                > search.export_curtailed_wh[untouched] + tolerance
            )
            or np.any(
                after.battery_pv_charge_wh[:, untouched]
                < search.battery_pv_charge_wh[:, untouched] - tolerance
            )
        ):
            return False
        if np.any(after.import_excess_wh > before.import_excess_wh + 1e-6):
            return False
        # No penalty grows. The cost of the import and the value of stored energy may move
        # within the band, see below; so may the break-even penalty of grid charging, which
        # is a price on the charged energy that follows the import price of its slot.
        for name in (
            "reserve_penalty_eur",
            "import_limit_penalty_eur",
            "vehicle_target_penalty_eur",
            "full_charge_penalty_eur",
            "comfort_penalty_eur",
            "protection_penalty_eur",
        ):
            if getattr(new.value, name) > getattr(old.value, name) + PENALTY_TOLERANCE_EUR:
                return False
        # A due full charge is reached and held as before, whatever a miss costs. Without the
        # allowance of the state of charge: a full charge counts as done at its target, not
        # 1 Wh below it.
        if self.full_charge_miss_pct(after) > self.full_charge_miss_pct(before) + FULL_CHARGE_PCT:
            return False
        # The reserve is missed at no slot boundary by more than before (the penalty alone is
        # a sum over the boundaries).
        if self.objective.has_reserve:
            for index, unit in enumerate(problem.batteries):
                required_wh = self.objective.reserve_wh(index)[1:]
                old_end = boundary_soc_wh(before, index)[1:]
                new_end = boundary_soc_wh(after, index)[1:]
                old_short = np.maximum(required_wh - old_end, 0.0)
                new_short = np.maximum(required_wh - new_end, 0.0)
                worse = new_short > old_short + 1e-8 * unit.capacity_wh
                if np.any((required_wh > 0.0) & worse):
                    return False
        # The objective and the cost of the import (a higher final state of charge offsets
        # extra cost in the objective) get worse by at most the band per charged Wh.
        allowed_eur = self.band * float(before.battery_grid_charge_ac_wh[battery, window].sum())
        extra_eur = new.value.total_eur - old.value.total_eur
        if not np.isfinite(extra_eur) or extra_eur > allowed_eur + COST_TOLERANCE_EUR:
            return False
        extra_cost_eur = self.executed_import_cost(new) - self.executed_import_cost(old)
        return extra_cost_eur <= allowed_eur + COST_TOLERANCE_EUR

    def run(self, plan: Plan) -> Optional[_State]:
        """Return the state with even charging in every block that passes, None if none does."""
        problem, battery = self.problem, self.battery
        if not ac_charge_possible(problem, battery) or len(self.levels) < 2:
            return None
        best = self.state(plan.copy())
        self.search_soc_wh = self.soc_wh(best.sim)
        self.search_sim = best.sim
        changed = False
        for run_start, run_end, cores in self.cores(best):
            # A block may grow up to the slots the block before it uses and to the charging
            # slots after it. A block that stays as it is uses its charging slots only.
            left_limit = run_start
            for index, (first, last) in enumerate(cores):
                right_limit = cores[index + 1][0] - 1 if index + 1 < len(cores) else run_end
                block = self.grown(first, last, left_limit, right_limit)
                left_limit = last + 1
                for start, end in self.windows(best, block):
                    new = self.try_window(best, start, end)
                    if new is not None:
                        best = new
                        changed = True
                        self.spread_slots[start : end + 1] = True
                        left_limit = end + 1
                        break
        return best if changed else None


def even_grid_charge(
    problem: PlanningProblem,
    objective: Objective,
    plan: Plan,
    space: Optional[SearchSpace] = None,
    settings: Optional[SearchSettings] = None,
    *,
    price_band_per_wh: float,
    until_slot: Optional[int] = None,
    min_grid_import_w: float = 0.0,
    max_simulations: int = MAX_SIMULATIONS,
) -> EvenCharge:
    """Spread the grid charging of a plan evenly over slots with nearly equal import prices.

    The plan stays as it is if the band is not positive, the slots are longer than
    ``MAX_SLOT_DURATION_H``, the problem does not have exactly one battery, no block passes
    the checks (see the module), or the step would need more than ``max_simulations``.

    Args:
        problem: The planning task.
        objective: Its objective.
        plan: The plan of the search; it is not modified.
        space: Start slots the appliances may use, for the final check of the plan.
        settings: Control levels of the search, for the final check of the plan.
        price_band_per_wh: Largest difference of the import prices inside a block and largest
            extra cost per Wh charged in it [EUR/Wh]; 0 switches the step off.
        until_slot: Only slots before this one belong to blocks, e.g. the end of the published
            prices; None for the whole horizon.
        min_grid_import_w: Every slot that charges from the grid after the step imports more
            than this [W]. An executor that follows the net power at the grid connection does
            not charge below its dead band; 0 for an executor that sets the charge level.
        max_simulations: Most simulations the step may run.

    Returns:
        The plan with even grid charging and its objective, or no plan if it stays as it is.
    """
    unchanged = EvenCharge(None, None, 0)
    if not (np.isfinite(price_band_per_wh) and price_band_per_wh > 0.0):
        return unchanged
    if problem.slot_duration_h > MAX_SLOT_DURATION_H + 1e-9 or len(problem.batteries) != 1:
        return unchanged
    until = problem.slots if until_slot is None else min(max(until_slot, 0), problem.slots)
    work = _EvenCharging(
        problem,
        objective,
        battery=0,
        price_band_per_wh=price_band_per_wh,
        until_slot=until,
        min_grid_import_w=min_grid_import_w,
        max_simulations=max_simulations,
    )
    try:
        best = work.run(plan)
    except _BudgetExhausted:
        logger.info(
            "Even grid charging needs more than {} simulations; the plan stays as it is.",
            max_simulations,
        )
        return EvenCharge(None, None, work.simulations)
    if best is None:
        return EvenCharge(None, None, work.simulations)
    # The check of the result simulates the plan once more: it counts like the others.
    if work.simulations >= max_simulations:
        logger.info(
            "Even grid charging needs more than {} simulations; the plan stays as it is.",
            max_simulations,
        )
        return EvenCharge(None, None, work.simulations)
    work.simulations += 1
    if check_plan(problem, best.plan, space, settings):
        return EvenCharge(None, None, work.simulations)
    return EvenCharge(best.plan, best.value, work.simulations)
