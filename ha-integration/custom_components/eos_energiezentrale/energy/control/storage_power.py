"""Power of the last commands, compared with what a grid reading can already contain.

Devices and grid meter report at different times. Shortly after a command one of them may show
the new power and the other one still the old. Counting both as simultaneous would spend the
same import twice. No device or network access here.
"""
# A reading contains a new power this long after the command.
GRID_FEEDBACK_S = 10


def reflects(sample, since):
    """Whether a reading of time ``sample`` contains the effect of a command at ``since``."""
    return since is None or sample is not None and (sample - since).total_seconds() >= GRID_FEEDBACK_S


def metered_power(watts, measured_at, grid_at, *, since, before_w, reduced_at, target_w):
    """Part of a measured power that the grid reading surely contains and a command may reuse.

    After a rise at ``since`` the grid reading may still show the power before it. After a
    reduction the device may still report the former power, the grid meter no longer.
    """
    if watts is None:
        return None
    if not reflects(grid_at, since):
        watts = min(watts, before_w)
    if target_w is not None and not reflects(measured_at, reduced_at):
        watts = min(watts, target_w)
    return watts


class StoragePower:
    """Grid charging and permitted discharge of the shared storage with the values before them."""

    def __init__(self):
        # Commanded grid charging power, time of its last rise and measured power before it.
        self.charge_w, self.charge_since, self.charge_before_w = 0, None, 0
        # Time of its last confirmed reduction and of the current reading of the storage.
        self.reduced_at = self.measured_at = None
        # Permitted discharge (None: the storage decides), time of its last cut, power before it.
        self.allowed_w, self.discharge_since, self.discharge_before_w = None, None, 0
        # A rise or cut that was sent but not confirmed yet; its command may be repeated.
        self.charge_pending = self.discharge_pending = False

    @staticmethod
    def _targets(command):
        charge = command.charge_w if command is not None and command.mode == 'grid_charge' else 0
        return charge, None if command is None else command.discharge_w

    def sending(self, command, now, sample, charge, discharge):
        """Before a command: more import counts at once, as it may arrive without an answer."""
        target, allowed = self._targets(command)
        if target > self.charge_w:
            before = self.metered_charge(charge, sample) or 0
            self.charge_w, self.charge_since, self.charge_before_w = target, now, before
            self.charge_pending = True
        elif self.charge_pending:
            # Repeated: the power may have changed since the first attempt.
            self.charge_before_w = min(self.charge_before_w, charge or 0)
        if allowed is not None and (self.allowed_w is None or allowed < self.allowed_w):
            before = self.metered_discharge(discharge, sample) or 0
            self.allowed_w, self.discharge_since, self.discharge_before_w = allowed, now, before
            self.discharge_pending = True
        elif self.discharge_pending:
            self.discharge_before_w = max(self.discharge_before_w, discharge or 0)

    def confirmed(self, command, now=None):
        """After a command: less import counts only once the storage confirmed it.

        A pending change took effect by ``now``, perhaps only with a repeated command; the grid
        reading follows from then on."""
        target, allowed = self._targets(command)
        if now is not None:
            self.charge_since = now if self.charge_pending else self.charge_since
            self.discharge_since = now if self.discharge_pending else self.discharge_since
        self.charge_pending = self.discharge_pending = False
        if target < self.charge_w:
            self.charge_w, self.reduced_at = target, now
            if not target:
                self.charge_since, self.charge_before_w = None, 0
        if allowed is None or self.allowed_w is not None and allowed > self.allowed_w:
            self.allowed_w = allowed

    def metered_charge(self, charge, sample):
        """Part of the measured charging power that the grid reading surely contains."""
        return metered_power(charge, self.measured_at, sample, since=self.charge_since,
                             before_w=self.charge_before_w, reduced_at=self.reduced_at, target_w=self.charge_w)

    def metered_discharge(self, discharge, sample):
        """Discharge that lowers the grid reading, even if the storage has stopped it by now."""
        return (discharge if discharge is None or reflects(sample, self.discharge_since)
                else max(discharge, self.discharge_before_w))

    def withdrawn(self, discharge, sample):
        """Discharge in the grid reading that the last command no longer allows."""
        return 0 if self.allowed_w is None else max(0, (self.metered_discharge(discharge, sample) or 0) - self.allowed_w)
