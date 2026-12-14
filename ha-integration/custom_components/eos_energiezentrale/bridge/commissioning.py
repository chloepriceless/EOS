"""EOS commissioning from the panel: load, preview and apply the EOS configuration.

Only while control is off; applying it resets every EOS-derived state, so no plan of the
previous configuration is used afterwards.
"""
from datetime import datetime, timezone

from ..energy.control.controller import Controller
from ..energy.control.devices import DeviceSite
from ..energy.control.settings import save
from ..energy.eos.measurements import MeasurementSync
from ..energy.eos.setup import EOSSetup, rejected
from ..energy.vehicles.limits import current_steps, optional_charger, vehicle_phases, wallbox_current

ALLOWED_FIELDS = {'load': {'operation'}, 'preview': {'operation', 'draft'},
                  'apply': {'operation', 'token', 'confirm'}}


class Commissioning:
    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.setup = EOSSetup(coordinator.app.config.eos)

    def storage(self):
        """Capacity and power limits of the configured storage, or None without one.

        The device list replaces the single legacy battery option; an unknown capacity stays
        None and is entered in the wizard.
        """
        app = self.coordinator.app
        options = app.config.options
        limits = {key: options['battery_' + key] for key in ('charge_w', 'discharge_w')}
        site = getattr(app.config.battery, 'driver', app.config.battery)
        if not isinstance(site, DeviceSite):
            capacity = app.battery_group_capacity()
            present = options.get('battery_type') != 'none' or capacity is not None and capacity > 0
            return {'capacity_wh': capacity, **limits} if present else None
        if not site.batteries:
            return None
        # The control sends at most the common limit and at most what the devices allow.
        # EOS knows no 0 W for a direction that is switched off; 1 W plans nothing either.
        return {'capacity_wh': site.site_summary['capacity_wh'],
                **{key: max(1, min(limit, sum(row[key] for row, _ in site.batteries))) for key, limit in limits.items()}}

    def hardware(self):
        """Batteries and the wallboxes' own vehicles as EOS device rows."""
        app = self.coordinator.app
        options = app.config.options
        rows = []
        storage = self.storage()
        if storage is not None:
            rows.append({'kind': 'batteries', 'resource': options['battery_resource'], 'name': 'battery',
                         **storage,
                         'min_soc': app.config.daily['battery_min_soc'],
                         'max_soc': app.config.daily['battery_max_soc']})
        for vehicle in self.coordinator.vehicle_controllers():
            # The wallbox's own vehicle, not a vehicle that is currently assigned to it.
            values = {**vehicle.config.options, **getattr(vehicle, 'home_car', {})}
            if values.get('wallbox_type') != 'none' and values.get('vehicle_resource'):
                row = {'kind': 'electric_vehicles', 'resource': values['vehicle_resource'],
                       'name': values.get('vehicle_name', values['vehicle_resource']),
                       'capacity_wh': values['capacity_wh'],
                       'charge_w': values.get('max_current_a', 16) * values.get('max_phases', 3) * 230}
                driver = getattr(vehicle.config, 'wallbox', None)
                if getattr(getattr(driver, 'features', None), 'fixed_current', False) is True:
                    # Only off or the charger's own power: EOS must not plan partial power.
                    phases = 1 if values.get('max_phases', 3) == 1 else driver.phase_count
                    row.update(charge_w=driver.amps * phases * 230, charge_rates=[0., 1.])
                elif not optional_charger(driver):
                    # Nothing sends this charger's limits to EOS later: the wizard releases the steps.
                    highest = wallbox_current(values)
                    row.update(charge_w=highest * vehicle_phases(values) * 230, initial_charge_rates=current_steps(highest))
                rows.append(row)
        return rows

    def reset(self):
        """Persist a plan barrier before a possibly successful external configuration write."""
        coordinator = self.coordinator
        now = datetime.now(timezone.utc)
        save(coordinator.app.config.directory / 'eos_setup.json', {'at': now.isoformat()})
        for app in {coordinator.app, *coordinator.vehicle_controllers()}:
            app.config.eos_configured_at = now
            app.plan = None
            app.resource_plans.clear()
            app.forecast = []
            app.eos_prices.clear()
            app.eos_measurements = MeasurementSync()
            app.battery_limits_confirmed = None
            app.vehicle_profile_confirmed = None
            app.goal_at = None
            app.goal_sync_revision += 1
        coordinator.eos_sync.reset_polling()

    async def async_run(self, values):
        coordinator = self.coordinator
        app = coordinator.app
        async with coordinator.work_lock:
            if coordinator.closing or not isinstance(app, Controller):
                rejected('setup_unsupported')
            operation = values.get('operation')
            if not isinstance(operation, str) or operation not in ALLOWED_FIELDS or values.keys() != ALLOWED_FIELDS[operation]:
                rejected('unknown_fields')
            location = {'latitude': coordinator.hass.config.latitude, 'longitude': coordinator.hass.config.longitude,
                        'timezone': app.config.options['timezone']}

            def run():
                with app.lock:
                    hardware = self.hardware()
                    if app.armed or app.owned:
                        rejected('setup_control_active')
                    if operation == 'load':
                        return self.setup.load(hardware, location)
                    if operation == 'preview':
                        return self.setup.preview(values['draft'], hardware)
                    if values['confirm'] is not True:
                        rejected('invalid_type')
                    return self.setup.apply(values['token'], hardware, self.reset)

            try:
                return await coordinator.hass.async_add_executor_job(run)
            finally:
                if operation == 'apply':
                    await coordinator.publish_snapshot()
