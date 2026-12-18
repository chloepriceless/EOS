"""Auto value and the inverter: is the reserve refilled from the grid at a price that cannot pay with the
inverter losses? Battery 0.95/0.95, inverter 0.95/0.95 or 1.0/1.0, 28 ct for two hours, then 31.5 ct."""
import numpy as np
import pytest
import test_ohmrakel42reservefloor as T
from test_ohmrakel42reservefloor import fake_measurement_fixture  # noqa: F401

from akkudoktoreos.devices.models.inverter import InverterParams
from akkudoktoreos.devices.models.storage import StorageParams
from akkudoktoreos.optimization.kernel import PlanningProblem, simulate
from akkudoktoreos.optimization.objective import Objective, ObjectiveSettings
from akkudoktoreos.optimization.reserve import PlanningFloor, auto_reserve_value
from akkudoktoreos.optimization.search import DeviceSearch


@pytest.mark.parametrize("inverter", [1.0, 0.95])
def test_refill_with_inverter_losses(inverter):
    slots = 8
    prices = np.array([28.0, 28.0] + [31.5] * 6) / 100_000.0
    unit = StorageParams(capacity_wh=29_400.0, initial_soc_pct=30.0, min_soc_pct=10.0, max_charge_power_w=6000.0,
                         max_discharge_power_w=6000.0, charge_rates=(0.0, 0.25, 0.5, 0.75, 1.0),
                         charging_efficiency=0.95, discharging_efficiency=0.95)
    p = PlanningProblem(slot_duration_h=1.0, pv_wh=np.zeros(slots), load_wh=np.zeros(slots),
                        import_price_per_wh=prices, feed_in_tariff_per_wh=np.full(slots, 0.07 / 1000.0),
                        batteries=(unit,),
                        inverters=(InverterParams(10_000.0, 0, dc_to_ac_efficiency=inverter, ac_to_dc_efficiency=inverter),))
    # The value as the request computes it: battery efficiencies only.
    value = auto_reserve_value(prices, p.feed_in_tariff_per_wh, 0.95 * 0.95, 0.95)
    floor = PlanningFloor(tuple(range(2, slots + 1)), (0,) * (slots - 1), (50.0,) * (slots - 1), value_eur_per_kwh=value)
    objective = Objective(p, ObjectiveSettings(planning_floors=(floor,)))
    found = DeviceSearch(p, objective).solve()
    result = simulate(p, found.plan)
    stored_wh = float((result.soc_wh[0].max() - result.soc_wh[0][0]))
    import_wh = float(np.sum(result.grid_import_wh)) if hasattr(result, "grid_import_wh") else float("nan")
    cost = float(np.sum(np.asarray(result.grid_import_wh) * prices)) if hasattr(result, "grid_import_wh") else float("nan")
    round_trip = 0.95 * 0.95 * inverter * inverter
    print(f"\nINVERTER {inverter}: value {value*100:.2f} ct/kWh, round trip incl. inverter {round_trip:.4f}, "
          f"break-even use price {28.0 / round_trip:.2f} ct (highest price 31.5 ct), grid {found.plan.battery_grid_charge[0].tolist()} "
          f"stored {stored_wh/1000:.2f} kWh import {import_wh/1000:.2f} kWh cost {cost:.3f} EUR soc {result.soc_pct[0].round(1).tolist()}")


@pytest.mark.asyncio
async def test_request_efficiencies(config_eos, fake_measurement):
    task = await T._task(config_eos, 30.0, battery=T.FLOOR)
    unit, inv = task.problem.batteries[0], task.problem.inverters[0]
    print(f"\nREQUEST battery {unit.charging_efficiency:.4f}/{unit.discharging_efficiency:.4f} inverter dc_ac {inv.dc_to_ac_efficiency} ac_dc {inv.ac_to_dc_efficiency} "
          f"curves {inv.dc_to_ac_efficiency_curve is not None}/{inv.ac_to_dc_efficiency_curve is not None}")
