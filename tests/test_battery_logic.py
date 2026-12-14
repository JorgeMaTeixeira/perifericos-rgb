import os
import time
import unittest

import battery_log
from battery_logic import BatteryAlerts, is_reading_fresh, saver_should_be_active
from tests.helpers import isolate_state


class BatteryAlertsTest(unittest.TestCase):
    def test_low_battery_warns_once_per_episode(self):
        alerts = BatteryAlerts()
        events = [alerts.update(pct, False, True, 20) for pct in (30, 20, 19, 26, 18)]
        self.assertEqual(events, [None, "low", None, None, "low"])

    def test_threshold_comes_from_settings(self):
        alerts = BatteryAlerts()
        events = [alerts.update(pct, False, True, 35) for pct in (50, 34, 33, 41, 30)]
        self.assertEqual(events, [None, "low", None, None, "low"])

    def test_disabled_never_warns(self):
        alerts = BatteryAlerts()
        self.assertIsNone(alerts.update(5, False, False, 20))
        # Ao reativar, o aviso que ficou por dar ainda aparece.
        self.assertEqual(alerts.update(5, False, True, 20), "low")

    def test_full_charge_warns_once_per_charge(self):
        alerts = BatteryAlerts()
        events = [alerts.update(pct, True, True, 20) for pct in (99, 100, 100, 97, 100)]
        self.assertEqual(events, [None, "full", None, None, "full"])

    def test_charging_rearms_low_warning(self):
        alerts = BatteryAlerts()
        self.assertEqual(alerts.update(10, False), "low")
        alerts.update(12, True)
        self.assertEqual(alerts.update(11, False), "low")


class SaverTest(unittest.TestCase):
    def test_enters_at_threshold_and_leaves_five_points_above(self):
        self.assertFalse(saver_should_be_active(True, 21, 20, False))
        self.assertTrue(saver_should_be_active(True, 20, 20, False))
        self.assertTrue(saver_should_be_active(True, 24, 20, True))
        self.assertFalse(saver_should_be_active(True, 25, 20, True))

    def test_off_when_disabled_or_unknown(self):
        self.assertFalse(saver_should_be_active(False, 5, 20, True))
        self.assertFalse(saver_should_be_active(True, None, 20, True))


class FreshnessTest(unittest.TestCase):
    def test_recent_and_old_readings(self):
        now = time.time()
        self.assertTrue(is_reading_fresh(now - 3600))
        self.assertFalse(is_reading_fresh(now - 7 * 3600))
        self.assertFalse(is_reading_fresh(None))
        self.assertFalse(is_reading_fresh("ontem"))


class HistoryWriteSuppressionTest(unittest.TestCase):
    def setUp(self):
        isolate_state(self)

    def test_repeated_unchanged_battery_readings_do_not_rewrite_history(self):
        self.assertTrue(battery_log.record_battery("mouse", 80, False))
        first_mtime = os.stat(battery_log.HISTORY_PATH).st_mtime_ns
        time.sleep(0.02)
        self.assertFalse(battery_log.record_battery("mouse", 80, False))
        self.assertEqual(os.stat(battery_log.HISTORY_PATH).st_mtime_ns, first_mtime)
        # Mesmo a carregar a 100%, leituras seguidas dentro da janela não reescrevem o ficheiro
        self.assertTrue(battery_log.record_battery("mouse", 100, True))
        charged_mtime = os.stat(battery_log.HISTORY_PATH).st_mtime_ns
        time.sleep(0.02)
        self.assertFalse(battery_log.record_battery("mouse", 100, True))
        self.assertEqual(os.stat(battery_log.HISTORY_PATH).st_mtime_ns, charged_mtime)
        # Mudança de percentagem grava de imediato
        self.assertTrue(battery_log.record_battery("mouse", 99, False))
        self.assertNotEqual(os.stat(battery_log.HISTORY_PATH).st_mtime_ns, charged_mtime)


if __name__ == "__main__":
    unittest.main()
