"""Filesystems, how full they are, and the usual things that fill them."""

import os
import sys
import time

from common import button, clear, hbox, human, label, launch, row, vbox
from gauge import Gauge, severity

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import disk_measure  # noqa: E402
from disk_measure import HOME  # noqa: E402

MEASURE = os.path.realpath(disk_measure.__file__)
# Suspects with a safe cleanup: (clean-disk step, what its broom removes).
# Root steps run in a terminal for sudo: no polkit agent runs under dwl.
STEPS = {
    "Docker": ("docker", "Remove Docker build cache and dangling images"),
    "Podman": ("podman", "Remove Podman dangling images"),
    "~/.npm": ("npm", "Clear the npm cache"),
    "~/.cache": ("cache", "Remove files in ~/.cache unused for 30 days"),
    "Cargo and rustup": ("cargo", "Remove cargo's downloaded crates and git checkouts"),
    "Trash": ("trash", "Empty the trash"),
    "Pacman package cache": ("pacman", "Remove old pacman packages, keeping the newest (sudo, in a terminal)"),
    "System journal": ("journal", "Shrink the system journal to 200M (sudo, in a terminal)"),
    "Core dumps": ("coredumps", "Remove all core dumps (sudo, in a terminal)"),
}
ROOT_STEPS = ("pacman", "journal", "coredumps")
BROOM = "\U000f00e2"
# Logical pixels the body reserves: fits a long name beside a reclaimable
# note and its broom, so the card rarely grows after it opens.
MIN_WIDTH = 440
# A broom stays armed this long after its first click, as common.confirm does.
ARM_SECONDS = 3
# How long a row says "cleaning…" on its own after a broom starts a run,
# until the run writes that state to the file.
LAUNCH_SECONDS = 3


def ago(seconds):
    """How long ago, in words, for the section header."""
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60:.0f} min ago"
    return f"{seconds // 3600:.0f} h ago"


class Disk(Gauge):
    icon, title = "\uf1c0", "Disk"
    SKIP = ("loop", "ram", "zram", "dm-", "sr")

    INVESTIGATE = ("From the user, via the stanley disk popup: {state}"
                   "Find out what fills the disk and suggest what to clean up. {suspects}"
                   "Measure with targeted du runs (`du -xhd1 PATH | sort -h`), not a full "
                   "scan of the home folder: it is large and slow. Check Docker, snapshots, "
                   "package and build caches, build output (target/, node_modules, .venv) and stale worktrees under "
                   "~/src and ~/work, large files in ~/Downloads, and Docker's reclaimable "
                   "images, volumes and build cache. Snapper snapshots and /var need root: "
                   "give me the commands to run with sudo instead of running them. For each "
                   "suggestion give the path, size, what made it, and whether it is safe to "
                   "delete. Delete nothing; end with a ranked list and the exact commands.")

    def __init__(self, app):
        super().__init__(app)
        self.prev = None
        # From disk_measure's file, read again on each refresh:
        # {name: (bytes or None, note, tooltip)} and {name: "measuring" or "cleaning"}.
        self.suspects, self.pending, self.measured = {}, {}, 0
        # {name: monotonic time}: when an armed broom disarms, and when a
        # broom started its run. They live here, not in the buttons:
        # refresh draws new buttons every refresh_ms.
        self.armed, self.launched = {}, {}
        self.scanned = False
        # The card keeps its width while rows fill in and the I/O rates
        # change: the sub line is cut short instead of widening it, and
        # the body reserves room for typical rows from the first draw.
        self.sub.set_ellipsize(3)  # Pango.EllipsizeMode.END
        self.sub.set_width_chars(1)
        self.sub.set_max_width_chars(1)
        self.body.set_size_request(MIN_WIDTH, -1)

    def build_foot(self):
        self.foot_button("Disks…", ["gnome-disks"])
        self.spacer()
        investigate = button("Investigate", self.investigate)
        investigate.set_tooltip_text("Start an agent that finds what fills the disk and suggests what to delete")
        self.foot.append(investigate)

    def scan(self):
        """Start a measuring run. It runs detached, so it finishes and saves
        its results even when the popup closes first; it quits at once when
        a run is already on."""
        self.scanned = True
        launch([sys.executable, MEASURE])

    def load(self):
        data = disk_measure.load()
        self.suspects = {n: tuple(v) for n, v in data["suspects"].items()}
        self.pending = {n: v[0] for n, v in data["pending"].items()}
        self.measured = data["time"]
        now = time.monotonic()
        for name, started in list(self.launched.items()):
            if name in self.pending or now - started > LAUNCH_SECONDS:
                del self.launched[name]
            else:
                self.pending[name] = "cleaning"

    def summary(self):
        """The measured suspects as one sentence for the agent's prompt."""
        parts = []
        for name, (size, note, _tip) in self.ranked():
            text = ", ".join(x for x in (self.size_text(size, note), note) if x)
            parts.append(f"{name}: {text}" if text else name)
        return f"The popup measured: {'; '.join(parts)}. " if parts else ""

    @staticmethod
    def size_text(size, note):
        """The size to show beside the note, unless the note already says it."""
        return human(size) if size is not None and human(size) not in note else ""

    def ranked(self):
        """Suspects largest first; those without a size last; empty ones dropped."""
        items = [(n, v) for n, v in self.suspects.items() if v[0] or v[1]]
        return sorted(items, key=lambda kv: (kv[1][0] is None, -(kv[1][0] or 0), kv[0]))

    def clean(self, name):
        """Run the suspect's clean-disk step, then size it again: detached,
        or in a terminal when it needs sudo."""
        step = STEPS[name][0]
        if step in ROOT_STEPS:
            launch(["dwm-sensible-terminal", "-e", sys.executable, MEASURE, "--clean", step, name])
            self.app.quit()
            return
        launch([sys.executable, MEASURE, "--clean", step, name])
        self.launched[name] = time.monotonic()
        self.pending[name] = "cleaning"
        self.refresh(load=False)

    def broom(self, name):
        armed = self.armed.get(name, 0) > time.monotonic()
        # "?" is short: the row must not widen.
        b = button(BROOM + "?" if armed else BROOM, lambda: self.sweep(name), "btn small icon")
        if armed:
            b.add_css_class("armed")
        b.set_tooltip_text(STEPS[name][1])
        return b

    def sweep(self, name):
        """The first click arms the broom; a second one within ARM_SECONDS cleans."""
        if self.armed.pop(name, 0) > time.monotonic():
            self.clean(name)
            return
        self.armed[name] = time.monotonic() + ARM_SECONDS
        self.refresh(load=False)

    def investigate(self):
        fss = self.filesystems()
        state = f"{fss[0][0]} has {human(fss[0][3])} free of {human(fss[0][1])}. " if fss else ""
        prompt = self.INVESTIGATE.format(state=state, suspects=self.summary())
        # As the /tmp and Agents popups do: the tab opens in the main Sprinkles window.
        launch(["env", "-u", "KITTY_LISTEN_ON", "-u", "KITTY_WINDOW_ID",
                "dwight", "project", "open", HOME, "--new",
                "--agent", "claude", "--prompt", prompt])
        self.app.quit()

    @staticmethod
    def filesystems():
        """One (mount, size, used, free) per block device, at its shortest
        mount point: btrfs mounts one filesystem many times as subvolumes."""
        seen = {}
        for line in open("/proc/self/mounts"):
            dev, mount = line.split()[:2]
            if not dev.startswith("/dev/") or dev.startswith(("/dev/loop", "/dev/zram")):
                continue
            mount = mount.replace("\\040", " ")
            if dev in seen and len(seen[dev]) <= len(mount):
                continue
            seen[dev] = mount
        out = []
        for mount in sorted(seen.values(), key=lambda m: (m != "/", m)):
            try:
                st = os.statvfs(mount)
            except OSError:
                continue
            size = st.f_blocks * st.f_frsize
            if size:
                out.append((mount, size, (st.f_blocks - st.f_bfree) * st.f_frsize, st.f_bavail * st.f_frsize))
        return out

    def io(self):
        """Bytes read and written per second across whole disks."""
        sectors, now = [0, 0], time.monotonic()
        for line in open("/proc/diskstats"):
            f = line.split()
            name = f[2]
            if name.startswith(self.SKIP) or not os.path.exists(f"/sys/block/{name}"):
                continue
            sectors[0] += int(f[5])
            sectors[1] += int(f[9])
        prev, self.prev = self.prev, (sectors, now)
        if not prev:
            return None
        dt = now - prev[1]
        return [(s - p) * 512 / dt for s, p in zip(sectors, prev[0])]

    def refresh(self, load=True):
        if not self.scanned:
            self.scan()
        if load:
            self.load()
        rates = self.io()
        clear(self.body)
        fss = self.filesystems()
        if not fss:
            self.body.append(label("No filesystems found", "sub"))
            return
        mount, size, used, free = fss[0]
        self.sub.set_text(f"{mount} · " + (f"read {human(rates[0])}/s · write {human(rates[1])}/s"
                                          if rates is not None else "measuring I/O…"))
        self.headline(used / size, human(free), f"free of {human(size)} on {mount}")
        if len(fss) > 1:
            self.body.append(label("OTHER FILESYSTEMS", "sect"))
            box = vbox(8)
            for mount, size, used, free in fss[1:]:
                box.append(hbox(label(mount, ellipsize=True, expand=True),
                                label(f"{human(free)} free of {human(size)}", "meta"), spacing=8))
                box.append(self.bar(used / size, severity(used / size)))
            self.body.append(box)

        when = "updating…" if self.pending else ago(time.time() - self.measured) if self.measured else ""
        self.body.append(label("USUAL SUSPECTS" + (f" · {when}" if when else ""), "sect"))
        box = vbox(2)
        for name, (size, note, tip) in self.ranked():
            if self.pending.get(name) == "cleaning":
                continue
            meta = " · ".join(x for x in (note, self.size_text(size, note)) if x)
            right = hbox(label(meta, "meta"), self.broom(name), spacing=8) if size and name in STEPS and note != disk_measure.NOTHING else meta
            line = row(None, name, right)
            line.set_tooltip_text(tip)
            box.append(line)
        # A suspect being cleaned, or measured for the first time, has no number to show yet.
        for name in sorted(n for n, state in self.pending.items() if state == "cleaning" or n not in self.suspects):
            box.append(row(None, name, "cleaning…" if self.pending[name] == "cleaning" else "measuring…"))
        self.body.append(box)
