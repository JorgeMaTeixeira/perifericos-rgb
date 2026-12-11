import time
import unittest

from battery_logic import BatteryAlerts, is_reading_fresh, saver_should_be_active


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


if __name__ == "__main__":
    unittest.main()
