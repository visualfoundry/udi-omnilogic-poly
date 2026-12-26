"""Replays freeze-protection runs against the pump node. No hardware, no PG3.

    python3 -m unittest discover -s tests
"""
import logging
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeNode:
    def __init__(self, polyglot, primary, address, name):
        self.drv, self.reported = {}, []

    def setDriver(self, driver, value):
        self.drv[driver] = value

    def reportCmd(self, cmd):
        self.reported.append(cmd)


sys.modules["udi_interface"] = types.SimpleNamespace(
    Node=FakeNode, LOGGER=logging.getLogger("test"))
from nodes import pump as pump_mod  # noqa: E402

FREEZE, MANUAL = 15, 11


class FreezeTest(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        patcher = mock.patch.object(pump_mod.time, "monotonic", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.omni = mock.Mock()
        self.p = pump_mod.Pump(None, None, "pump2", "Pump", self.omni, 1, 2)
        self.poll(0, 0, 0)

    def poll(self, state, why, speed, backyard=1, after=30):
        self.now += after
        self.p.apply_telemetry({
            0: {"state": backyard},
            2: {"filterState": state, "whyFilterIsOn": why, "filterSpeed": speed}})

    def freeze_start(self):
        self.poll(1, FREEZE, 50)
        self.assertEqual(self.p.reported, ["DON"])
        self.p.cmd_on({})              # the EISY mirrors the DON straight back
        self.poll(1, FREEZE, 50, after=600)
        self.omni.reset_mock()
        self.p.reported.clear()

    def test_schedule_during_freeze_run_is_resumed(self):
        self.freeze_start()
        self.p.cmd_set_speed({"value": 80})   # 8:01 AM schedule
        self.poll(1, FREEZE, 80, after=3000)
        self.omni.reset_mock()
        self.poll(3, 0, 0)                    # air warmed up: winding down
        self.omni.set_equipment.assert_not_called()
        self.poll(0, 0, 0)
        self.omni.set_equipment.assert_called_once_with(1, 2, True)
        self.poll(2, MANUAL, 100)
        self.omni.set_filter_speed.assert_not_called()
        self.poll(1, MANUAL, 100)
        self.omni.set_filter_speed.assert_called_once_with(1, 2, 80)
        self.poll(1, MANUAL, 80)
        self.assertEqual(self.p.reported, [])  # the EISY never saw an off
        self.assertEqual(self.p.drv, {"ST": 80, "GV0": 1})
        self.p.cmd_off({})                     # 11:45 AM schedule
        self.poll(0, 0, 0)
        self.assertEqual(self.p.drv, {"ST": 0, "GV0": 0})
        self.assertEqual(self.omni.set_equipment.call_count, 2)

    def test_freeze_run_nobody_wanted_just_stops(self):
        self.freeze_start()
        self.poll(0, 0, 0)
        self.assertEqual(self.p.reported, ["DOF"])
        self.omni.set_equipment.assert_not_called()

    def test_yesterdays_speed_does_not_carry_over(self):
        self.p.cmd_on({})
        self.p.cmd_set_speed({"value": 50})
        self.poll(1, MANUAL, 50, after=600)
        self.p.cmd_off({})
        self.poll(0, 0, 0, after=600)
        self.freeze_start()
        self.poll(0, 0, 0)
        self.assertEqual(self.p.reported, ["DOF"])
        self.omni.set_equipment.assert_not_called()

    def test_stop_at_the_panel_is_respected(self):
        self.p.cmd_on({})
        self.p.cmd_set_speed({"value": 80})
        self.poll(1, MANUAL, 80, after=600)
        self.omni.reset_mock()
        self.poll(0, 0, 0)
        self.assertEqual(self.p.reported, ["DOF"])
        self.omni.set_equipment.assert_not_called()

    def test_service_mode_is_never_overridden(self):
        self.freeze_start()
        self.p.cmd_set_speed({"value": 80})
        self.poll(1, FREEZE, 80, after=600)
        self.omni.reset_mock()
        self.poll(0, 0, 0, backyard=2)
        self.omni.set_equipment.assert_not_called()
        self.assertEqual(self.p.reported, ["DOF"])

    def test_off_during_restart_cancels_it(self):
        self.freeze_start()
        self.p.cmd_set_speed({"value": 80})
        self.poll(1, FREEZE, 80, after=600)
        self.poll(3, 0, 0)
        self.p.cmd_off({})
        self.omni.reset_mock()
        self.poll(0, 0, 0)
        self.poll(0, 0, 0, after=200)
        self.omni.set_equipment.assert_not_called()

    def test_failed_restart_is_reported_off(self):
        self.freeze_start()
        self.p.cmd_set_speed({"value": 80})
        self.poll(1, FREEZE, 80, after=600)
        for _ in range(20):
            self.poll(0, 0, 0)
        self.assertEqual(self.p.reported, ["DOF"])
        self.assertEqual(self.p.drv, {"ST": 0, "GV0": 0})

    def test_lost_on_command_is_retried(self):
        self.freeze_start()
        self.p.cmd_set_speed({"value": 80})
        self.poll(1, FREEZE, 80, after=600)
        self.omni.set_equipment.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):   # the controller logs this
            self.poll(0, 0, 0)
        self.omni.set_equipment.side_effect = None
        self.poll(0, 0, 0)
        self.assertEqual(self.omni.set_equipment.call_count, 2)


if __name__ == "__main__":
    unittest.main()
