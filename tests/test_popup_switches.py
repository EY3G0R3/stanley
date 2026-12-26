"""Timer redraws keep a switch the user just moved until its command ends,
and the reason a Bluetooth device did not connect.
No display and no live commands."""
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

POPUPS = Path(__file__).resolve().parents[1] / "src/popups"


class Switch:
    def __init__(self, active=False, **_):
        self.active, self.sets = active, []

    def connect(self, _signal, handler):
        self.handler = handler
        return 1

    def set_active(self, on):
        self.active = on
        self.sets.append(on)

    def handler_block(self, _id):
        class Blocked:
            def __enter__(self):
                pass

            def __exit__(self, *_):
                pass
        return Blocked()

    def __getattr__(self, name):
        if name.startswith(("set_", "handler_")):
            return lambda *_: None
        raise AttributeError(name)


class Widget:
    def __init__(self, *children, **_):
        self.children = [c for c in children if not isinstance(c, str)]

    def append(self, child):
        self.children.append(child)

    def __getattr__(self, name):
        if name.startswith("set_"):
            return lambda *_: None
        raise AttributeError(name)


class Panel:
    def __init__(self, app):
        self.app, self.sub, self.body, self.extra = app, Widget(), Widget(), Widget()


def load(name, answers):
    """Import a popup with fake GTK and commands. answers maps the start of
    a command line to its output; run_async calls wait in `calls`."""
    calls = []
    widget = lambda *a, **k: Widget(*a)  # noqa: E731
    fake = types.SimpleNamespace(
        Panel=Panel, clear=lambda b: b.children.clear(), hbox=widget, vbox=widget, label=widget,
        pill=widget, row=widget, button=widget, first_available=lambda *a: a[0], nm_fields=lambda l: l.split(":"),
        run=lambda argv: next((out for start, out in answers.items() if " ".join(argv).startswith(start)), ""),
        run_async=lambda argv, done: calls.append((argv, done)))
    gtk = types.SimpleNamespace(Switch=Switch, Align=types.SimpleNamespace(CENTER=0),
                                PasswordEntry=widget, Box=widget)
    glib = types.SimpleNamespace(timeout_add=lambda _ms, fn: fn())
    repo = types.SimpleNamespace(Gtk=gtk, GLib=glib)
    spec = importlib.util.spec_from_file_location(name + "_popup", POPUPS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, common=fake, **{"gi.repository": repo}):
        spec.loader.exec_module(mod)
    return mod, calls


class SwitchTest(unittest.TestCase):
    def test_messages_switch_keeps_the_new_state_until_systemctl_ends(self):
        mod, calls = load("messages", {"systemctl --user": "inactive"})
        p = mod.Messages(None)
        p.STATE = "/nonexistent"  # not the user's checker file
        p.refresh()
        p.switch.active = True  # the user turns it on
        p.set_on(p.switch, True)
        p.refresh()  # a timer redraw while systemctl runs
        self.assertTrue(p.switch.active)
        calls[-1][1](True, "")  # systemctl failed to start it
        self.assertFalse(p.switch.active)

    def test_bluetooth_switch_keeps_the_new_state_until_bluetoothctl_ends(self):
        mod, calls = load("bluetooth", {"bluetoothctl show": "Controller x\nPowered: no"})
        p = mod.Bluetooth(None)
        p.refresh()
        p.switch.active = True
        p.set_power(p.switch, True)
        p.refresh()
        self.assertTrue(p.switch.active)
        calls[-1][1](True, "")
        self.assertFalse(p.switch.active)

    def test_bluetooth_shows_why_a_connect_failed_until_the_next_try(self):
        answers = {"bluetoothctl show": "Controller x\nPowered: yes",
                   "bluetoothctl devices": "Device AA:BB Headphones", "bluetoothctl info": "Connected: no"}
        mod, calls = load("bluetooth", answers)
        shown = []
        mod.label = lambda text, *_: shown.append(text) or Widget()
        p = mod.Bluetooth(None)

        def notes():
            shown.clear()
            p.refresh()
            return [t for t in shown if "forgot" in t or "Could not" in t]

        p.toggle("AA:BB", False)
        calls[-1][1](False, "Failed to connect: org.bluez.Error.Failed br-connection-key-missing\n")
        self.assertIn("pair it again", notes()[0])
        self.assertEqual(len(notes()), 1)  # a timer redraw keeps it
        p.toggle("AA:BB", False)
        self.assertEqual(notes(), [])
        calls[-1][1](False, "Failed to connect: org.bluez.Error.Failed br-connection-page-timeout\n")
        self.assertEqual(notes(), ["Could not connect: br-connection-page-timeout"])
        answers["bluetoothctl info"] = "Connected: yes"  # it connected by itself
        self.assertEqual(notes(), [])

    def test_network_radio_switch_keeps_the_new_state_until_nmcli_ends(self):
        answers = {"nmcli -t -f DEVICE,TYPE": "wlan0:wifi:disconnected:", "nmcli radio": "enabled"}
        mod, calls = load("network", answers)
        p = mod.Network(None)

        def radio(widgets=None):
            for w in p.body.children if widgets is None else widgets:
                found = w if isinstance(w, Switch) else radio(getattr(w, "children", []))
                if found:
                    return found
        p.refresh()
        self.assertTrue(radio().active)
        p.set_radio(False)
        p.refresh()  # nmcli has not finished: the radio still reads enabled
        self.assertFalse(radio().active)
        calls[-1][1](True, "")
        self.assertTrue(radio().active)


if __name__ == "__main__":
    unittest.main()
