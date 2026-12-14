"""Stops and safety limits hold although commands, readings and EOS plans overlap."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.eos_energiezentrale.energy.control.devices import DeviceSite
from custom_components.eos_energiezentrale.energy.control.fleet import create_controller
from custom_components.eos_energiezentrale.energy.control.late_charging import BUFFER_S, MARGIN, latest_start
from custom_components.eos_energiezentrale.energy.control.settings import daily_settings
from custom_components.eos_energiezentrale.energy.model.domain import estimate_soc
from custom_components.eos_energiezentrale.energy.plugins.fronius import Fronius
from custom_components.eos_energiezentrale.energy.sdk import BatteryReading
from custom_components.eos_energiezentrale.energy.sdk.contracts import BatteryCommand, PowerSupplyReading
from custom_components.eos_energiezentrale.energy.sdk.device_io import DeviceConfirmationError
from helpers.common import DEFAULTS, NOW, instruction, temporary_project_directory
from helpers.controller import LocalHA, case, definitions, plan_charging, reading, tick  # noqa: F401 (fixture)
from helpers.deye_modbus import deye

SOCKET = {'switch': 'switch.first_enabled', 'power': 'sensor.first_power', 'current': 16, 'phases': '1'}


def fleet(tmp_path, rows=None, **options):
    values = {**DEFAULTS, 'vehicles': json.dumps(rows or definitions()), 'heat_entity': '', 'phase_wait_s': 10, **options}
    ha = LocalHA(values)
    app = create_controller(ha, values, tmp_path)
    app.config.eos = Mock()
    app.config.eos.plan.return_value = {'generated_at': NOW.isoformat(), 'instructions': [instruction(NOW, 'NON_EXPORT')] + [
        {**instruction(NOW, 'NON_EXPORT'), 'resource_id': row['resource']} for row in definitions()]}
    app.config.eos.solution.return_value = {}
    if 'devices' not in options:
        app.battery_driver.apply = Mock()
        app.battery_driver.release = Mock()
    return app, ha


def switches(ha):
    return [ha.rows[f'switch.{name}_enabled']['state'] for name in ('first', 'second')]


class TestFleetShutdown:
    def test_switching_off_right_after_the_start_stops_every_wallbox(self, tmp_path):
        app, ha = fleet(tmp_path)
        for key, _, _ in app.controllers:
            app.change_vehicle_settings(key, {'fast': True, 'phase_auto': False})
        app.set_armed(True)
        app.tick(NOW, 0)
        assert switches(ha) == ['on', 'on']
        app.set_armed(False)
        assert switches(ha) == ['off', 'off'] and not app.owned

    def test_a_start_not_reported_yet_is_stopped_too(self, tmp_path):
        app, ha = fleet(tmp_path)
        app.change_vehicle_settings('first', {'fast': True, 'phase_auto': False})
        app.set_armed(True)
        app.tick(NOW, 0)
        # Home Assistant still shows the state from before the command.
        ha.rows['switch.first_enabled']['state'] = 'off'
        ha.writes.clear()
        with patch('custom_components.eos_energiezentrale.energy.sdk.device_io.sleep'), \
                patch('custom_components.eos_energiezentrale.energy.sdk.device_io.monotonic', side_effect=range(0, 100, 3)):
            with pytest.raises(DeviceConfirmationError):
                app.set_armed(False)
        assert ('switch.first_enabled', False) in ha.writes
        # The old "off" confirms nothing: the wallbox stays owned and its stop is repeated.
        assert app.owned and 'release' in app.errors
        report = datetime.now(timezone.utc) + timedelta(seconds=10)
        ha.rows['switch.first_enabled']['last_reported'] = report.isoformat()
        app.tick(NOW + timedelta(seconds=5), 5)
        assert not app.owned and 'release' not in app.errors

    def test_a_switched_socket_is_reserved_with_its_fixed_power(self, tmp_path):
        rows = definitions()
        rows[0].update(wallbox_type='switched_socket', wallbox_parameters=SOCKET)
        app, ha = fleet(tmp_path, rows)
        app.change_vehicle_settings('first', {'fast': True, 'phase_auto': False})
        app.set_armed(True)
        app.tick(NOW, 0)
        assert switches(ha)[0] == 'on' and app.targets['first'] == 16 * 230 and app.armed
        app.set_armed(False)
        assert switches(ha)[0] == 'off' and app.targets['first'] == 0


class TestWithoutStorage:
    """A site without storage has no storage power; that is no missing measurement."""

    def test_vehicles_are_charged(self, tmp_path):
        app, ha = fleet(tmp_path, devices='[]')
        app.change_vehicle_settings('first', {'fast': True, 'phase_auto': False})
        app.set_armed(True)
        app.tick(NOW, 0)
        assert switches(ha)[0] == 'on' and not app.restore_pending
        assert 'eos' not in app.errors
        # EOS gets no measurement of a storage that does not exist.
        assert 'battery1' not in str(app.eos_measurement_samples(BatteryReading(None, 0, 0), reading()))

    def test_a_plan_for_appliances_alone_is_accepted(self, case):
        case.battery.driver.site_summary = {'battery_count': 0}
        case.config.options['wallbox_type'] = 'none'
        plan = {'generated_at': NOW.isoformat(), 'instructions': [{**instruction(NOW, 'RUN'), 'resource_id': 'dishwasher_1'}]}
        case.app.apply_eos_plan(plan, NOW)
        assert case.app.plan == plan and 'eos' not in case.app.errors
        assert case.app.snapshot(NOW)['plan_generated_at'] == NOW.isoformat()
        # A plan from the future would keep every later one out.
        case.app.apply_eos_plan({**plan, 'generated_at': (NOW + timedelta(hours=2)).isoformat()}, NOW)
        assert case.app.plan == plan and 'eos' in case.app.errors


def test_a_backup_report_without_any_numbers_stops_the_wallbox(case):
    charging = plan_charging(case)
    case.box.pause.reset_mock()
    case.battery.read.return_value = BatteryReading(50, 0, 0, power_supply=PowerSupplyReading('grid', NOW + timedelta(seconds=145)))
    tick(case, 145, charging)
    assert not case.app.backup_paused
    case.battery.read.return_value = BatteryReading(
        None, None, None, power_supply=PowerSupplyReading('backup', NOW + timedelta(seconds=150)))
    tick(case, 150, charging)
    assert case.app.backup_paused
    case.box.pause.assert_called()


class TestHeldWallboxReading:
    """The wallbox stops answering right after a start; the last reading still says "off"."""

    def start(self, case, **states):
        case.config.daily = daily_settings({'fast': True, 'target_soc': 70}, 20)
        case.app.set_armed(True)
        tick(case, 0, reading())
        case.box.charge.assert_called()
        case.box.pause.reset_mock()
        now = NOW + timedelta(seconds=5)
        case.ha.states.return_value = case.states(when=now, **states)
        case.box.read.side_effect = TimeoutError()
        case.app.tick(now, 5)

    def test_an_overload_stops_it(self, case):
        self.start(case, grid=19000)
        assert case.box.pause.call_args.args[0].enabled
        assert case.app.car_pause_reason == 'grid_limit_during_wallbox_hold'

    def test_a_reached_target_stops_it(self, case):
        self.start(case, soc=.71)
        case.box.pause.assert_called()

    def test_otherwise_it_keeps_charging(self, case):
        self.start(case)
        case.box.pause.assert_not_called()

    def test_storage_support_ends_at_its_lowest_charge_level(self, case):
        self.start(case)
        case.app.pv_support.active = case.app.pv_support.session = True
        case.battery.read.return_value = BatteryReading(10, 0, 0)
        case.box.pause.side_effect = TimeoutError()
        case.app.tick(NOW + timedelta(seconds=10), 10)
        assert not case.app.pv_support.active and case.app.car_pause_reason == 'battery_support_floor'
        # A stop that failed is repeated although the support has ended.
        case.box.pause.side_effect = None
        case.app.tick(NOW + timedelta(seconds=15), 15)
        assert case.box.pause.call_count == 2 and 'wallbox_stop' not in case.app.errors


def test_charging_by_plan_ends_with_the_outage_allowance_of_eos(case):
    charging = plan_charging(case)
    case.box.pause.reset_mock()
    case.eos.plan.side_effect = TimeoutError()
    for seconds in range(150, 450, 15):
        tick(case, seconds, charging)
    case.box.pause.assert_not_called()
    for seconds in range(450, 500, 15):
        tick(case, seconds, charging)
    case.box.pause.assert_called()
    assert case.app.plan_hold_since is None


def test_deye_support_never_discharges_into_the_grid():
    with deye() as (driver, server, _):
        server.registers[590] = 0
        server.registers[625] = -500 & 65535
        server.registers[690] = 65535
        driver.apply(BatteryCommand('limits', discharge_w=4000, min_soc=20, max_soc=90, required_discharge_w=880), {})
        assert server.registers[1109] == 0


class TestStorageGroup:
    def group(self):
        rows = {}
        ha = Mock()
        ha.state.side_effect = lambda entity: rows[entity]
        ha.set.side_effect = lambda entity, value: rows[entity].update(state=str(value))
        devices = []
        for name in ('a', 'b'):
            ids = {key: f"{'select' if key == 'mode' else 'sensor' if key in ('soc', 'charge_power', 'discharge_power') else 'number'}.{name}_{key}"
                   for key in Fronius.defaults if key != 'grid_discharge'}
            for key, entity in ids.items():
                unit = {'soc': '%', 'mode': None}.get(key, 'W')
                rows[entity] = {'state': 'Auto' if key == 'mode' else '50' if key == 'soc' else '0',
                                'attributes': {'unit_of_measurement': unit, 'max': 5000, 'step': 10},
                                'last_updated': NOW.isoformat(), 'last_reported': NOW.isoformat()}
            devices.append({'id': name, 'name': name, 'kind': 'battery', 'plugin': 'fronius', 'parameters': ids,
                            'capacity_wh': 10000, 'charge_w': 3000, 'discharge_w': 3000})
        return DeviceSite(ha, devices), ha, rows

    def apply(self, site, rows, command):
        with patch('custom_components.eos_energiezentrale.energy.control.devices.datetime') as clock:
            clock.now.return_value = NOW
            site.apply(replace(command, min_soc=10, max_soc=90), {key: dict(row) for key, row in rows.items()})

    def modes(self, ha, rows):
        return [rows[f'select.{name}_mode']['state'] for name in ('a', 'b')]

    def test_unchanged_charging_does_not_switch_the_mode_back_and_forth(self):
        site, ha, rows = self.group()
        for watts in (4000, 4000, 3000):
            self.apply(site, rows, BatteryCommand('grid_charge', watts))
            assert self.modes(ha, rows) == [Fronius.modes['grid_charge']] * 2
        mode_writes = [call.args for call in ha.set.call_args_list if call.args[0].startswith('select.')]
        # One neutral step before the new direction, then the mode itself.
        assert len(mode_writes) == 4
        assert [rows[f'number.{name}_grid_charge']['state'] for name in ('a', 'b')] == ['1500.0', '1500.0']

    def test_a_restarted_group_reaches_the_mode_it_already_had(self):
        site, ha, rows = self.group()
        for name in ('a', 'b'):
            rows[f'select.{name}_mode']['state'] = Fronius.modes['grid_charge']
        self.apply(site, rows, BatteryCommand('grid_charge', 4000))
        assert self.modes(ha, rows) == [Fronius.modes['grid_charge']] * 2


def test_the_latest_start_counts_real_hours_when_the_clocks_change():
    departure = datetime(2026, 3, 29, 4, tzinfo=ZoneInfo('Europe/Berlin'))
    start = latest_start(50, 70, 36800, 1, 3680, departure)
    assert departure.timestamp() - start.timestamp() == pytest.approx(2 * 3600 * MARGIN + BUFFER_S)


def test_an_unknown_vehicle_capacity_keeps_the_last_charge_level():
    assert estimate_soc(50, None, False, True, 3600, 3600, 5, 0, .9) == 50
