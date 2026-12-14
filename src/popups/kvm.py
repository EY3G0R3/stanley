"""The monitor's inputs: hand the screen to another machine, and maybe sleep."""

import math
import os
import re

from gi.repository import Gtk

from common import C, Panel, label, launch, rgb, rounded, run_async, vbox

# Each input's DDC value lives in the ~/bin script that switches to it.
INPUTS = (("HDMI", "hdmi"), ("USB-C", "usbc"), ("DisplayPort", "displayport"))
SWITCH = os.path.expanduser("~/bin/switch-display-to-")
SLEEP = os.path.expanduser("~/bin/switch-display-and-sleep")
# Inputs with nothing plugged in, one name per line; DDC cannot tell.
UNPLUGGED = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                         "stanley", "kvm-unplugged")
DIAGRAM_WIDTH, DIAGRAM_HEIGHT = 100, 40


def unplugged():
    try:
        with open(UNPLUGGED) as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def ddc_value(arg):
    """The input's 0x60 value, read from its switch script's spec, as an int."""
    try:
        with open(SWITCH + arg) as f:
            m = re.search(r"\|0x([0-9a-fA-F]+)\|", f.read())
    except OSError:
        return None
    return int(m.group(1), 16) if m else None


def local_is_laptop():
    # The suspend script sleeps the local host, whichever input the monitor shows.
    try:
        with open("/sys/class/dmi/id/chassis_type") as f:
            # SMBIOS portable, laptop, notebook, subnotebook, and 2-in-1 types.
            return f.read().strip() in {"8", "9", "10", "14", "30", "31", "32"}
    except OSError:
        return False


def draw_devices(_area, cr, width, height, devices):
    selected, sleeping = devices
    desktop_sleeps = sleeping == "desktop"
    laptop_sleeps = sleeping == "laptop"
    cr.translate((width - DIAGRAM_WIDTH) / 2, (height - DIAGRAM_HEIGHT) / 2)
    cr.set_line_width(1.5)
    cr.set_line_cap(1)
    cr.set_line_join(1)

    # The cable crosses only the gap on the selected input's side.
    monitor_sleeps = selected == sleeping
    rgb(cr, C["muted"] if monitor_sleeps else C["cyan"])
    x1, x2 = (67, 79) if selected == "laptop" else (21, 33)
    cr.move_to(x1, 25)
    cr.line_to(x2, 25)
    cr.stroke()

    rgb(cr, C["line"] if monitor_sleeps else C["cyan"], 0.24)
    rounded(cr, 33, 12, 34, 21, 2)
    cr.fill_preserve()
    rgb(cr, C["muted"] if monitor_sleeps else C["cyan"])
    cr.stroke()
    cr.move_to(50, 33)
    cr.line_to(50, 38)
    cr.move_to(44, 38)
    cr.line_to(56, 38)
    cr.stroke()

    rgb(cr, C["muted"] if desktop_sleeps else C["fg"])
    rounded(cr, 5, 15, 16, 22, 2)
    cr.move_to(9, 20)
    cr.line_to(17, 20)
    cr.stroke()
    if not desktop_sleeps:
        rgb(cr, C["cyan"])
        cr.arc(13, 31, 1.5, 0, math.tau)
        cr.fill()

    rgb(cr, C["cyan"], 0.24 if not laptop_sleeps else 0)
    rounded(cr, 79, 19, 16, 14, 2)
    cr.fill_preserve()
    rgb(cr, C["muted"] if laptop_sleeps else C["fg"])
    cr.stroke()
    cr.move_to(79, 33)
    cr.line_to(76, 37)
    cr.line_to(98, 37)
    cr.line_to(95, 33)
    cr.stroke()

    if sleeping:
        rgb(cr, C["accent"])
        x = 83 if laptop_sleeps else 9
        cr.move_to(x, 3)
        cr.rel_line_to(7, 0)
        cr.rel_line_to(-7, 7)
        cr.rel_line_to(7, 0)
        cr.stroke()


class Kvm(Panel):
    icon, title = "\U000f1483", "KVM"

    def refresh(self):
        self.sub.set_text("Send the monitor to another input")
        self.unplugged = unplugged()
        self.tiles = {}
        self.section("SWITCH")
        local = "laptop" if local_is_laptop() else "desktop"
        self.section("SUSPEND AND SWITCH", sleeping=local)
        # About a second over DDC, so the tiles show first and the mark follows.
        run_async(["ddcutil", "getvcp", "60", "--terse"], self.mark_current)

    def section(self, title, sleeping=None):
        self.body.append(label(title, "sect"))
        grid = Gtk.Grid(column_spacing=8, column_homogeneous=True)
        for i, (name, arg) in enumerate(INPUTS):
            diagram = Gtk.DrawingArea(content_width=DIAGRAM_WIDTH, content_height=DIAGRAM_HEIGHT)
            selected = "laptop" if arg == "usbc" else "desktop"
            diagram.set_draw_func(draw_devices, (selected, sleeping))
            inner = vbox(4)
            inner.append(diagram)
            inner.append(label(name, "name", xalign=0.5))
            b = Gtk.Button(child=inner)
            b.add_css_class("tile")
            b.set_sensitive(arg not in self.unplugged)
            cmd = [SLEEP, arg] if sleeping else [SWITCH + arg]
            b.connect("clicked", lambda *_, cmd=cmd: (self.app.quit(), launch(cmd)))
            grid.attach(b, i, 0, 1, 1)
            if not sleeping:
                self.tiles[arg] = b
        self.body.append(grid)

    def mark_current(self, ok, out):
        """Highlight the input the monitor shows now, under SWITCH only."""
        m = re.search(r"VCP 60 SNC x([0-9a-fA-F]+)", out) if ok else None
        if not m:
            return
        now = int(m.group(1), 16)
        for name, arg in INPUTS:
            if ddc_value(arg) == now:
                self.tiles[arg].add_css_class("cur")
                self.sub.set_text(f"On {name} now")
