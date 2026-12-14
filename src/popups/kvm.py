"""Choose which machine gets the shared display."""

import math
import os
import re

from common import C, Gtk, Panel, hbox, label, launch, rgb, rounded, run_async, vbox

# Each input's DDC value lives in the ~/bin script that switches to it.
MACHINES = (("Fractal", "HDMI", "hdmi", "desktop"),
            ("Silence", "USB-C", "usbc", "laptop"))
SWITCH = os.path.expanduser("~/bin/switch-display-to-")
SLEEP = os.path.expanduser("~/bin/switch-display-and-sleep")
# Inputs with nothing plugged in, one name per line; DDC cannot tell.
UNPLUGGED = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                         "stanley", "kvm-unplugged")
ICON_WIDTH, ICON_HEIGHT = 36, 32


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


def draw_machine(_area, cr, width, height, kind):
    cr.translate((width - ICON_WIDTH) / 2, (height - ICON_HEIGHT) / 2)
    cr.set_line_width(1.5)
    cr.set_line_cap(1)
    cr.set_line_join(1)
    rgb(cr, C["fg"])

    if kind == "desktop":
        rounded(cr, 9, 2, 18, 28, 3)
        cr.move_to(13, 8)
        cr.line_to(23, 8)
        cr.stroke()
        rgb(cr, C["cyan"])
        cr.arc(18, 24, 1.5, 0, math.tau)
        cr.fill()
    else:
        rounded(cr, 5, 5, 26, 18, 2)
        rgb(cr, C["cyan"], 0.24)
        cr.fill_preserve()
        rgb(cr, C["fg"])
        cr.stroke()
        cr.move_to(5, 23)
        cr.line_to(2, 28)
        cr.line_to(34, 28)
        cr.line_to(31, 23)
        cr.stroke()


class Kvm(Panel):
    icon, title = "\U000f1483", "KVM"

    def refresh(self):
        self.sub.set_text("Choose a machine")
        self.unplugged = unplugged()
        self.tiles = {}
        self.section()
        self.section(suspend=True)
        # About a second over DDC, so the tiles show first and the mark follows.
        run_async(["ddcutil", "getvcp", "60", "--terse"], self.mark_current)

    def section(self, suspend=False):
        if suspend:
            self.body.append(hbox(label("󰤄"),
                                  label("SWITCH AND SUSPEND THIS MACHINE", "sect"),
                                  spacing=6))
        else:
            self.body.append(label("SWITCH", "sect"))

        grid = Gtk.Grid(column_spacing=8, column_homogeneous=True)
        for i, (name, port, arg, kind) in enumerate(MACHINES):
            icon = Gtk.DrawingArea(content_width=ICON_WIDTH, content_height=ICON_HEIGHT)
            icon.set_draw_func(draw_machine, kind)
            inner = vbox(2)
            inner.append(icon)
            inner.append(label(name, "title", xalign=0.5))
            inner.append(label(port, "sub", xalign=0.5))
            b = Gtk.Button(child=inner)
            b.add_css_class("tile")
            b.set_sensitive(arg not in self.unplugged)
            cmd = [SLEEP, arg] if suspend else [SWITCH + arg]
            b.connect("clicked", lambda *_, cmd=cmd: (self.app.quit(), launch(cmd)))
            grid.attach(b, i, 0, 1, 1)
            if not suspend:
                self.tiles[arg] = b
        self.body.append(grid)

    def mark_current(self, ok, out):
        """Highlight the machine on the current input, under SWITCH only."""
        m = re.search(r"VCP 60 SNC x([0-9a-fA-F]+)", out) if ok else None
        if not m:
            return
        now = int(m.group(1), 16)
        for name, _, arg, _ in MACHINES:
            if ddc_value(arg) == now:
                self.tiles[arg].add_css_class("cur")
                self.sub.set_text(f"Display on {name}")
                break
