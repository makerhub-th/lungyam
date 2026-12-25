"""Alert rules, without a camera or Telegram:  python3 -m unittest discover tests"""
import os, sys, tempfile, unittest
from unittest import mock
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "guard"))
os.environ["STATE_DIR"] = tempfile.mkdtemp()
import guard


def ev(i, t, zones=(), end=None):
    return {"id": i, "camera": "cam1", "start_time": t, "end_time": end, "zones": list(zones)}


class Rules(unittest.TestCase):
    def setUp(self):
        self.sent, self.online = [], True
        self.st = guard.new_state()
        for p in (mock.patch.object(guard, "tell", self.tell), mock.patch.object(guard, "log"),
                  mock.patch.object(guard, "picture", lambda *a: b"jpg"), mock.patch.object(guard, "ZONES", set())):
            p.start()
            self.addCleanup(p.stop)

    def tell(self, text, photo=None):
        if not self.online:
            return None
        self.sent.append(text)
        return {"message_id": len(self.sent)}

    def test_one_alert_per_event(self):
        for now in (1001, 1006, 9999):
            guard.people(self.st, [ev("a", 1000)], now)
        self.assertEqual(len(self.sent), 1)

    def test_cooldown_counts_quiet_events(self):
        guard.people(self.st, [ev("a", 1000)], 1000)
        guard.people(self.st, [ev("b", 1100), ev("c", 1200)], 1200)
        self.assertEqual(len(self.sent), 1)
        guard.people(self.st, [ev("d", 1400)], 1400)
        self.assertIn("อีก 2 ครั้ง", self.sent[1])

    def test_no_internet_is_retried(self):
        self.online = False
        guard.people(self.st, [ev("a", 1000)], 1000)
        self.online = True
        guard.people(self.st, [ev("a", 1000)], 1060)
        self.assertEqual(len(self.sent), 1)

    def test_zone_decides(self):
        with mock.patch.object(guard, "ZONES", {"gate"}):
            guard.people(self.st, [ev("street", 1000, end=1005)], 1005)
            guard.people(self.st, [ev("walker", 1000, ["road"])], 1005)
            self.assertEqual(self.sent, [])
            guard.people(self.st, [ev("walker", 1000, ["road", "gate"])], 1010)   # walked in later
            self.assertEqual(len(self.sent), 1)

    def test_down_reminder_and_back(self):
        h = lambda ok, now: guard.health(self.st, "cam1", ok, now, "BAD", "GOOD")
        h(False, 1e6); h(False, 1e6 + 599)
        self.assertEqual(self.sent, [])
        h(False, 1e6 + 600); h(False, 1e6 + 5000)
        self.assertEqual(len(self.sent), 1)
        h(False, 1e6 + 600 + 86400)
        self.assertEqual(len(self.sent), 2)
        h(True, 1e6 + 90000); h(True, 1e6 + 90005)
        self.assertEqual(self.sent[2:], ["GOOD"])

    def test_wrong_zone_name_is_reported(self):
        cfg = {"cameras": {"cam1": {"zones": {"gate": {}}, "detect": {"enabled": True}}}}
        with mock.patch.object(guard, "ZONES", {"gaet"}):
            self.assertIn("gaet", guard.config_warnings(cfg)[0])
        with mock.patch.object(guard, "ZONES", {"gate"}):
            self.assertEqual(guard.config_warnings(cfg), [])


if __name__ == "__main__":
    unittest.main()
