"""
Pump node (variable-speed filter pump).

Drivers:  ST  = speed %, GV0 = running (0/1)
Commands: DON / DOF (on/off), SETSPD (set speed %)

OmniLogic VSPs are driven by percent at the local protocol level, so speed is
modeled as a percentage (0-100) rather than raw RPM.
"""
import threading
import time

import udi_interface

LOGGER = udi_interface.LOGGER

# OmniLogic filterState values that mean the pump is on because it was asked to be.
# Everything else is off or the controller winding down after an off
# (3/4/11 waiting to turn off, 5/6/8 heater/CSAD extend and cool-down, 7 suspended):
# the pump may still spin, but reporting those as running echoes a DON back to
# IoX, and the programs mirroring the pump then turn it straight back on.
RUNNING_STATES = {1, 2, 9, 10}  # on, priming, superchlorinate, force priming

# After we command the pump, ignore telemetry that disagrees for this long so a
# poll landing mid-transition can't flip GV0 and echo the opposite command.
COMMAND_GRACE_SECONDS = 90

# Freeze protection: the OmniLogic starts the pump itself when it gets cold and
# stops it once the air warms up, even if IoX has since asked for the pump (the
# 8:00 AM schedule lands in the middle of the freeze run). When that happens we
# start it again at the speed IoX asked for, instead of reporting it off.
WHY_FREEZE_PROTECT = 15        # whyFilterIsOn
BACKYARD_ON = 1                # Backyard state; anything else is service/config mode
RESUME_PRIME_SECONDS = 60      # let it prime before setting speed, as the schedules do
RESUME_TIMEOUT_SECONDS = 420   # give up and report the pump off after this long


class Pump(udi_interface.Node):
    id = "pump"
    prefix = "pump"
    drivers = [
        {"driver": "ST", "value": 0, "uom": 51},    # speed %
        {"driver": "GV0", "value": 0, "uom": 2},     # running
    ]

    def __init__(self, polyglot, primary, address, name,
                 omni=None, pool_id=None, equipment_id=None):
        super().__init__(polyglot, primary, address, name)
        self.omni = omni
        self.pool_id = pool_id
        self.equipment_id = equipment_id
        self._ready = False
        self._running = None      # running state last reported to IoX
        self._commanded = None    # running state we last commanded
        self._grace_until = 0.0
        self._lock = threading.RLock()  # commands and polls arrive on different threads
        self._last_status = None      # (filterState, whyFilterIsOn), logged on change
        self._freeze_run = False      # freeze protection seen during the current run
        self._wanted_speed = None     # speed IoX asked for during the current run
        self._resume_since = None     # when we began restarting after a freeze run
        self._resume_on_at = None     # when the restart's "on" was sent

    def apply_telemetry(self, telem_map):
        with self._lock:
            self._apply_telemetry(telem_map)

    def _apply_telemetry(self, telem_map):
        # filterSpeed=0 when running on a schedule; lastSpeed holds the actual speed then.
        # filterSpeed>0 when a direct speed is set; lastSpeed holds the prior manual speed.
        # Use filterSpeed when non-zero, else fall back to lastSpeed.
        elem = telem_map.get(self.equipment_id)
        if elem is None:
            return
        state = int(elem.get("filterState", 0))
        why = int(elem.get("whyFilterIsOn", 0))
        running = state in RUNNING_STATES
        if (state, why) != self._last_status:
            LOGGER.info("Pump filterState=%s whyFilterIsOn=%s", state, why)
            self._last_status = (state, why)

        if self._resume_since is not None:
            if self._continue_resume(state, running, telem_map):
                return
        elif running:
            if self._running is False:
                # Started by the OmniLogic, not by us: a new run.
                self._freeze_run = False
                self._wanted_speed = None
            if why == WHY_FREEZE_PROTECT:
                self._freeze_run = True

        if (time.monotonic() < self._grace_until
                and self._commanded is not None and running != self._commanded):
            return
        if (not running and self._running and self._freeze_run
                and self._wanted_speed and self._in_service(telem_map)):
            LOGGER.info("Freeze protection stopped the pump while IoX wants it at %s%%; "
                        "restarting it", self._wanted_speed)
            self._resume_since = time.monotonic()
            self._resume_on_at = None
            if self._continue_resume(state, running, telem_map):
                return
        if running:
            fs = int(elem.get("filterSpeed", 0))
            speed = fs if fs else int(elem.get("lastSpeed", 0))
        else:
            speed = 0
        self.setDriver("ST", speed)
        self.setDriver("GV0", 1 if running else 0)
        if self._ready and running != self._running:
            self.reportCmd("DON" if running else "DOF")
        self._running = running
        self._ready = True
        if not running:
            self._end_run()

    @staticmethod
    def _in_service(telem_map):
        """False when someone has the OmniLogic in service/config mode."""
        backyard = telem_map.get(0)
        return backyard is not None and int(backyard.get("state", 0)) == BACKYARD_ON

    def _end_run(self):
        self._freeze_run = False
        self._wanted_speed = None
        self._resume_since = None
        self._resume_on_at = None

    def _continue_resume(self, state, running, telem_map):
        """Advance the restart one poll. True = still going, report nothing yet."""
        now = time.monotonic()
        if (now - self._resume_since > RESUME_TIMEOUT_SECONDS
                or not self._in_service(telem_map)):
            LOGGER.warning("Gave up restarting the pump after freeze protection")
            self._end_run()
            self._grace_until = 0.0
            return False
        if self._resume_on_at is None:
            if state == 0:  # wait until it has fully stopped
                self.omni.set_equipment(self.pool_id, self.equipment_id, True)
                self._resume_on_at = now
            return True
        if not running or now - self._resume_on_at < RESUME_PRIME_SECONDS:
            return True
        self.omni.set_filter_speed(self.pool_id, self.equipment_id, self._wanted_speed)
        LOGGER.info("Pump restarted after freeze protection at %s%%", self._wanted_speed)
        self._resume_since = None
        self._resume_on_at = None
        self._freeze_run = False
        self._set_commanded(True)
        return True

    def _set_commanded(self, running):
        self._commanded = running
        self._running = running
        self._grace_until = time.monotonic() + COMMAND_GRACE_SECONDS

    def cmd_on(self, command):
        with self._lock:
            self.omni.set_equipment(self.pool_id, self.equipment_id, True)
            self._set_commanded(True)
            self.setDriver("GV0", 1)

    def cmd_off(self, command):
        with self._lock:
            self._end_run()  # an explicit off always cancels a restart
            self.omni.set_equipment(self.pool_id, self.equipment_id, False)
            self._set_commanded(False)
            self.setDriver("GV0", 0)
            self.setDriver("ST", 0)

    def cmd_set_speed(self, command):
        speed = int(command.get("value", 0))
        speed = max(0, min(100, speed))
        with self._lock:
            if speed == 0:
                self._end_run()
            self.omni.set_filter_speed(self.pool_id, self.equipment_id, speed)
            self._set_commanded(speed > 0)
            if speed > 0:
                self._wanted_speed = speed
            self.setDriver("ST", speed)
            self.setDriver("GV0", 1 if speed > 0 else 0)

    commands = {
        "DON": cmd_on,
        "DOF": cmd_off,
        "SETSPD": cmd_set_speed,
    }
