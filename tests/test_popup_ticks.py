"""Timer redraws wait while a click is in progress. No display."""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

POPUPS = Path(__file__).resolve().parents[1] / "src/popups"
sys.path.insert(0, str(POPUPS))
import common  # noqa: E402  (imports Gtk, but makes no widgets)


class TickTest(unittest.TestCase):
    def panel(self):
        p = types.SimpleNamespace(pressed_at=None, HOLD_SECONDS=common.Panel.HOLD_SECONDS, redraws=0)
        p.refresh = lambda: setattr(p, "redraws", p.redraws + 1)
        return p

    def test_redraws_when_nothing_is_pressed(self):
        p = self.panel()
        self.assertTrue(common.Panel.tick(p))
        self.assertEqual(p.redraws, 1)

    def test_skips_a_redraw_while_a_press_is_held(self):
        p = self.panel()
        with patch.object(common.time, "monotonic", return_value=100.0):
            p.pressed_at = 99.5
            self.assertTrue(common.Panel.tick(p))
        self.assertEqual(p.redraws, 0)

    def test_a_press_with_no_release_stops_redraws_only_briefly(self):
        p = self.panel()
        with patch.object(common.time, "monotonic", return_value=100.0):
            p.pressed_at = 100.0 - common.Panel.HOLD_SECONDS
            common.Panel.tick(p)
        self.assertEqual(p.redraws, 1)

    def test_press_and_release_set_and_clear_the_hold(self):
        p = self.panel()
        event = lambda kind: types.SimpleNamespace(get_event_type=lambda: kind)  # noqa: E731
        self.assertFalse(common.Panel.noted_press(p, None, event(common.Gdk.EventType.BUTTON_PRESS)))
        self.assertIsNotNone(p.pressed_at)
        common.Panel.noted_press(p, None, event(common.Gdk.EventType.MOTION_NOTIFY))
        self.assertIsNotNone(p.pressed_at)
        common.Panel.noted_press(p, None, event(common.Gdk.EventType.BUTTON_RELEASE))
        self.assertIsNone(p.pressed_at)


if __name__ == "__main__":
    unittest.main()
