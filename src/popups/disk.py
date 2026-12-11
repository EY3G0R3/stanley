"""Filesystems, how full they are, and the usual things that fill them."""

import json
import os
import re
import shutil
import time

from common import button, clear, confirm, hbox, human, label, launch, row, run_async, vbox
from gauge import Gauge, severity

HOME = os.path.expanduser("~")

# Folders that tend to grow, sized with one du when the popup opens. A full
# du of the home folder takes tens of seconds; these take about one.
FOLDERS = (
    ("Pacman package cache", ("/var/cache/pacman/pkg",), "paccache -rk1 (needs sudo)"),
    ("~/.cache", (HOME + "/.cache",), "Per-app caches; yay keeps AUR builds in ~/.cache/yay"),
    ("Cargo and rustup", (HOME + "/.cargo", HOME + "/.rustup"),
     "cargo cache --autoclean; rustup toolchain list, then remove old ones"),
    ("~/.npm", (HOME + "/.npm",), "npm cache clean --force"),
    ("Trash", (HOME + "/.local/share/Trash",), "Empty the trash"),
    ("System journal", ("/var/log/journal",), "journalctl --vacuum-size=200M (needs sudo)"),
    ("Core dumps", ("/var/lib/systemd/coredump",), "coredumpctl list; rm the old ones (needs sudo)"),
)
ENGINES = (
    ("Docker", "docker", "docker system prune; add --volumes to drop unused volumes too"),
    ("Podman", "podman", "podman system prune"),
)
SNAPPER_TIP = "snapper list; snapper delete NUMBER (needs sudo)"
# scripts/ in this checkout; popups run from it through symlinks.
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "scripts")
ALLOW_SCRIPT = os.path.join(SCRIPTS, "allow-snapshot-sizes").replace(HOME, "~", 1)
CLEAN_SCRIPT = os.path.join(SCRIPTS, "clean-disk")
# Suspects with a safe cleanup: (clean-disk step, what its broom removes).
# pacman and journal need sudo, so they run in a terminal: no polkit agent
# runs under dwl.
STEPS = {
    "Docker": ("docker", "Remove Docker build cache and dangling images"),
    "Podman": ("podman", "Remove Podman dangling images"),
    "~/.npm": ("npm", "Clear the npm cache"),
    "Cargo and rustup": ("cargo", "Remove cargo's downloaded crates and git checkouts"),
    "Trash": ("trash", "Empty the trash"),
    "Pacman package cache": ("pacman", "Remove old pacman packages, keeping the newest (sudo, in a terminal)"),
    "System journal": ("journal", "Shrink the system journal to 200M (sudo, in a terminal)"),
}
ROOT_STEPS = ("pacman", "journal")
BROOM = "\U000f00e2"
# Logical pixels the body reserves: fits a long name beside a reclaimable
# note and its broom, so the card rarely grows after it opens.
MIN_WIDTH = 440
SNAPPER_DENIED = ("snapper does not let you read its snapshots. To show them and their size here, "
                  f"run once: sudo {ALLOW_SCRIPT}\n"
                  "It sets ALLOW_USERS in /etc/snapper/configs/root and turns on btrfs quotas.")
SNAPPER_NO_SIZE = f"\nSize needs btrfs quotas: sudo {ALLOW_SCRIPT}"
# snapper asks snapperd over D-Bus; a stuck snapperd would leave the row measuring forever.
SNAPPER_TIMEOUT = 10
SNAPPER_STUCK = (f"snapper list did not answer in {SNAPPER_TIMEOUT} s; snapperd may be stuck. "
                 "Restart it: sudo systemctl restart snapperd")


def parse_size(text):
    """Bytes from a size as docker and podman print it, such as 9.656GB or 0B.
    Their units are powers of 1000."""
    m = re.match(r"\s*([\d.]+)\s*([kKMGTP]?)B", text or "")
    if not m:
        return 0
    return int(float(m.group(1)) * 1000 ** ("", "k", "m", "g", "t", "p").index(m.group(2).lower()))


def parse_engine(out):
    """(size, reclaimable) bytes from `system df --format '{{json .}}'`."""
    size = free = 0
    for line in out.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        size += parse_size(entry.get("Size"))
        free += parse_size(entry.get("Reclaimable"))
    return size, free


def parse_du(out):
    """{path: bytes} from du -sb. du also prints errors, which are skipped."""
    sizes = {}
    for line in out.splitlines():
        size, _, path = line.partition("\t")
        if size.isdigit() and path:
            sizes[path] = int(size)
    return sizes


def parse_snapper(out):
    """(snapshots, bytes or None) from `snapper --jsonout list -a`. Snapshot 0
    is the live filesystem. Used space shows only with btrfs quotas on."""
    data = json.loads(out)
    snaps = [s for config in data.values() for s in config if s.get("number")]
    used = [s["used-space"] for s in snaps if isinstance(s.get("used-space"), int)]
    return len(snaps), (sum(used) if used else None)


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
        # {name: (bytes or None, note, tooltip)}; a name absent is still measuring.
        self.suspects = {}
        self.pending = set()
        self.cleaning = set()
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
        """Size the usual suspects once per open; rows fill in as they finish."""
        self.scanned = True
        for name, cmd, tip in ENGINES:
            if shutil.which(cmd):
                self.pending.add(name)
                self.measure_engine(name, cmd, tip)
        if shutil.which("snapper"):
            self.pending.add("Snapshots")
            run_async(["timeout", str(SNAPPER_TIMEOUT), "snapper", "--jsonout", "list", "-a"], self.snapper_loaded)
        paths = [p for _n, ps, _t in FOLDERS for p in ps if os.path.isdir(p)]
        if paths:
            self.pending.update(n for n, ps, _t in FOLDERS if any(p in paths for p in ps))
            run_async(["du", "-sxb", "--"] + paths, self.du_loaded)

    def measure_engine(self, name, cmd, tip):
        run_async([cmd, "system", "df", "--format", "{{json .}}"],
                  lambda ok, out: self.engine_loaded(name, tip, ok, out))

    def remeasure(self, name):
        """Size one suspect again, as after its broom ran."""
        self.cleaning.discard(name)
        for n, cmd, tip in ENGINES:
            if n == name:
                self.measure_engine(name, cmd, tip)
                return
        paths = [p for n, ps, _t in FOLDERS if n == name for p in ps if os.path.isdir(p)]
        if paths:
            run_async(["du", "-sxb", "--"] + paths, self.du_loaded)
        else:
            self.du_loaded(True, "")

    def engine_loaded(self, name, tip, ok, out):
        self.pending.discard(name)
        if not ok:
            self.suspects[name] = (None, "unavailable", out.strip().splitlines()[-1][:120] if out.strip() else tip)
            return
        size, free = parse_engine(out)
        self.suspects[name] = (size, f"{human(free)} reclaimable of {human(size)}" if free else "", tip)

    def snapper_loaded(self, ok, out):
        self.pending.discard("Snapshots")
        if not ok and not out.strip():
            # timeout killed snapper before it printed anything.
            self.suspects["Snapshots"] = (None, "timed out", SNAPPER_STUCK)
            return
        try:
            count, used = parse_snapper(out) if ok else (None, None)
        except (ValueError, AttributeError, TypeError):
            count, used = None, None
        if count is None:
            self.suspects["Snapshots"] = (None, "no access", SNAPPER_DENIED)
        elif count:
            note = f"{count} snapshot{'s' if count != 1 else ''}" + ("" if used is not None else ", size unknown")
            self.suspects["Snapshots"] = (used, note, SNAPPER_TIP + ("" if used is not None else SNAPPER_NO_SIZE))

    def du_loaded(self, _ok, out):
        sizes = parse_du(out)
        for name, paths, tip in FOLDERS:
            if name in self.pending:
                self.pending.discard(name)
                self.suspects[name] = (sum(sizes.get(p, 0) for p in paths), "", tip)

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
        """Run the suspect's clean-disk step: in the background, then size it
        again; or, when it needs sudo, in a terminal."""
        step = STEPS[name][0]
        if step in ROOT_STEPS:
            launch(["dwm-sensible-terminal", "-e", CLEAN_SCRIPT, step])
            self.app.quit()
            return
        self.suspects.pop(name, None)
        self.pending.add(name)
        self.cleaning.add(name)
        run_async([CLEAN_SCRIPT, step], lambda _ok, _out: self.remeasure(name))
        self.refresh()

    def broom(self, name):
        b = button(BROOM, lambda: None, "btn small")
        b.set_tooltip_text(STEPS[name][1])
        confirm(b, lambda: self.clean(name), BROOM + "?")  # short: the row must not widen
        return b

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

    def refresh(self):
        if not self.scanned:
            self.scan()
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

        self.body.append(label("USUAL SUSPECTS", "sect"))
        box = vbox(2)
        for name, (size, note, tip) in self.ranked():
            meta = " · ".join(x for x in (note, self.size_text(size, note)) if x)
            right = hbox(label(meta, "meta"), self.broom(name), spacing=8) if size and name in STEPS else meta
            line = row(None, name, right)
            line.set_tooltip_text(tip)
            box.append(line)
        for name in sorted(self.pending):
            box.append(row(None, name, "cleaning…" if name in self.cleaning else "measuring…"))
        self.body.append(box)
