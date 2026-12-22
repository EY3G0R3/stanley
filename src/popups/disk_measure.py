#!/usr/bin/env python3
"""Measure the disk popup's usual suspects and keep the results in a file.

    disk_measure.py                    measure every suspect; quits if a run is on
    disk_measure.py NAME...            measure these suspects again
    disk_measure.py --clean STEP NAME  run clean-disk STEP, then measure NAME

The popup starts this detached each time it opens and draws whatever the file
holds, so a run goes on after the popup closes and the next open shows its
results at once. No GTK here: it runs without a display.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time

HOME = os.path.expanduser("~")
CACHE = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "stanley-disk.json")
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "scripts")
ALLOW_SCRIPT = os.path.join(SCRIPTS, "allow-snapshot-sizes").replace(HOME, "~", 1)
CLEAN_SCRIPT = os.path.join(SCRIPTS, "clean-disk")

# The note of a suspect whose broom would free nothing; the popup drops its broom.
NOTHING = "nothing to clean"
PACMAN = "Pacman package cache"
# Folders that tend to grow, sized with du. A full du of the home folder takes
# tens of seconds; these take seconds.
FOLDERS = (
    (PACMAN, ("/var/cache/pacman/pkg",), "paccache -rk1 (needs sudo)"),
    ("~/.cache", (HOME + "/.cache",), "Per-app caches; yay keeps AUR builds in ~/.cache/yay"),
    ("Cargo and rustup", (HOME + "/.cargo", HOME + "/.rustup"),
     "cargo cache --autoclean; rustup toolchain list, then remove old ones"),
    ("~/.npm", (HOME + "/.npm",), "npm cache clean --force"),
    ("Trash", (HOME + "/.local/share/Trash",), "Empty the trash"),
    ("System journal", ("/var/log/journal",), "journalctl --vacuum-size=200M (needs sudo)"),
    ("Core dumps", ("/var/lib/systemd/coredump",), "coredumpctl list shows what crashed"),
)
ENGINES = (
    ("Docker", "docker", "docker system prune; add --volumes to drop unused volumes too"),
    ("Podman", "podman", "podman system prune"),
)
SNAPPER_TIP = "snapper list; snapper delete NUMBER (needs sudo)"
SNAPPER_DENIED = ("snapper does not let you read its snapshots. To show them and their size here, "
                  f"run once: sudo {ALLOW_SCRIPT}\n"
                  "It sets ALLOW_USERS in /etc/snapper/configs/root and turns on btrfs quotas.")
SNAPPER_NO_SIZE = f"\nSize needs btrfs quotas: sudo {ALLOW_SCRIPT}"
# snapper asks snapperd over D-Bus. snapperd stalls for minutes when asked for
# used-space, so sizes come from the btrfs quota files in sysfs instead.
SNAPPER_TIMEOUT = 10
SNAPPER_STUCK = (f"snapper list did not answer in {SNAPPER_TIMEOUT} s; snapperd may be stuck. "
                 "Restart it: sudo systemctl restart snapperd")
SNAPSHOTS = "/.snapshots"
# docker and podman ask a daemon too; one that hangs must not keep a run going.
ENGINE_TIMEOUT = 60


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


def parse_paccache(out):
    """Bytes a `paccache -d` dry run would free: 0 when it finds nothing,
    None when its output is not understood."""
    if "no candidate packages" in out:
        return 0
    m = re.search(r"disk space saved: ([\d.]+) ([KMGT]?)i?B", out)
    if not m:
        return None
    return int(float(m.group(1)) * 1024 ** ("", "K", "M", "G", "T").index(m.group(2)))


def parse_snapper(out):
    """Snapshot numbers from `snapper --jsonout list`. Snapshot 0 is the live
    filesystem."""
    data = json.loads(out)
    return [s["number"] for config in data.values() for s in config if s.get("number")]


def human(n):
    """As common.human, which needs GTK."""
    for unit, size in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= size:
            v = n / size
            return f"{v:.0f} {unit}" if v >= 100 else f"{v:.1f} {unit}"
    return f"{n:.0f} B"


def run(argv, timeout=None):
    """(ok, output) of a command, stderr merged in; never raises."""
    try:
        p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode == 0, p.stdout
    except subprocess.TimeoutExpired:
        return None, ""
    except OSError as err:
        return False, str(err)


def which(cmd):
    return any(os.access(os.path.join(d, cmd), os.X_OK) for d in os.environ.get("PATH", "").split(":") if d)


# ------------------------------------------------------------- measuring

def measure_engine(name, cmd, tip):
    ok, out = run([cmd, "system", "df", "--format", "{{json .}}"], ENGINE_TIMEOUT)
    if not ok:
        return None, "unavailable" if ok is False else "timed out", out.strip().splitlines()[-1][:120] if out.strip() else tip
    size, free = parse_engine(out)
    return size, reclaimable(free, size) if free else NOTHING if size else "", tip


def reclaimable(free, size):
    """'247 of 390 GiB reclaimable': short, so the row keeps room for its name."""
    (f, fu), (s, su) = human(free).split(" "), human(size).split(" ")
    return f"{f} of {s} {su} reclaimable" if fu == su else f"{human(free)} of {human(size)} reclaimable"


def btrfs_sysfs(mount="/"):
    """/sys/fs/btrfs/UUID for the filesystem at mount, or None."""
    with open("/proc/self/mountinfo") as f:
        lines = f.read().splitlines()
    for line in lines:
        left, _, right = line.partition(" - ")
        if left.split()[4] == mount and right.split()[0] == "btrfs":
            dev = os.path.basename(os.path.realpath(right.split()[1]))
            for fs in os.listdir("/sys/fs/btrfs"):
                if os.path.exists(f"/sys/fs/btrfs/{fs}/devices/{dev}"):
                    return f"/sys/fs/btrfs/{fs}"
    return None


def snapshot_bytes(number, sysfs):
    """Bytes only this snapshot holds, the quota group's exclusive count, as
    snapper's used-space reports it; None without quotas."""
    ok, out = run(["btrfs", "inspect-internal", "rootid", f"{SNAPSHOTS}/{number}/snapshot"], 10)
    if not ok or not out.strip().isdigit():
        return None
    try:
        with open(f"{sysfs}/qgroups/0_{out.strip()}/exclusive") as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def measure_snapshots():
    ok, out = run(["snapper", "--jsonout", "-c", "root", "list", "--columns", "number"], SNAPPER_TIMEOUT)
    if ok is None:
        return None, "timed out", SNAPPER_STUCK
    try:
        numbers = parse_snapper(out) if ok else None
    except (ValueError, AttributeError, TypeError, KeyError):
        numbers = None
    if numbers is None:
        return None, "no access", SNAPPER_DENIED
    if not numbers:
        return 0, "", SNAPPER_TIP
    sysfs = btrfs_sysfs()
    sizes = [snapshot_bytes(n, sysfs) for n in numbers] if sysfs else [None]
    known = [s for s in sizes if s is not None]
    count = f"{len(numbers)} snapshot{'s' if len(numbers) != 1 else ''}"
    if not known:
        return None, count + ", size unknown", SNAPPER_TIP + SNAPPER_NO_SIZE
    return sum(known), count, SNAPPER_TIP


def measure_folders(names):
    """{name: result} for the named folders, with one du."""
    chosen = [(n, [p for p in ps if os.path.isdir(p)], tip) for n, ps, tip in FOLDERS if n in names]
    paths = [p for _n, ps, _t in chosen for p in ps]
    sizes = parse_du(run(["du", "-sxb", "--"] + paths)[1]) if paths else {}
    out = {n: (sum(sizes.get(p, 0) for p in ps), "", tip) for n, ps, tip in chosen}
    if out.get(PACMAN, (0,))[0]:
        size, _note, tip = out[PACMAN]
        free = pacman_reclaimable()
        if free is not None:
            out[PACMAN] = (size, reclaimable(free, size) if free else NOTHING, tip)
    return out


def pacman_reclaimable():
    """Bytes clean-disk's pacman step would free, from the same paccache
    calls as dry runs, which need no sudo. paccache keeps the newest copy of
    each installed package, often most of the cache. None if unknown."""
    if not which("paccache"):
        return None
    total = 0
    for flags in ("-dk1", "-duk0"):
        ok, out = run(["paccache", flags], 60)
        free = parse_paccache(out) if ok else None
        if free is None:
            return None
        total += free
    return total


def suspects():
    """The suspects this machine has, in measuring order."""
    names = [n for n, cmd, _t in ENGINES if which(cmd)]
    names += ["Snapshots"] if which("snapper") else []
    return names + [n for n, ps, _t in FOLDERS if any(os.path.isdir(p) for p in ps)]


def jobs(names):
    """One function per measurement that names need, each returning
    {name: (bytes or None, note, tooltip)}. Folders share one du."""
    out = [lambda n=n, c=c, t=t: {n: measure_engine(n, c, t)} for n, c, t in ENGINES if n in names]
    if "Snapshots" in names:
        out.append(lambda: {"Snapshots": measure_snapshots()})
    folders = [n for n, _ps, _t in FOLDERS if n in names]
    if folders:
        out.append(lambda: measure_folders(folders))
    return out


# ------------------------------------------------------------- the file

def load(path=CACHE):
    """The cache: {"time", "suspects": {name: [bytes, note, tip]},
    "pending": {name: [state, pid]}}. Pending entries of a dead process are dropped."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data.setdefault("time", 0)
    data.setdefault("suspects", {})
    data["pending"] = {n: v for n, v in data.get("pending", {}).items() if os.path.exists(f"/proc/{v[1]}")}
    return data


def update(results=(), pending=None, path=CACHE):
    """Merge results into the cache and set or clear pending states, under a
    lock, then swap the file in whole so a reader never sees half of it."""
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = load(path)
        for name, value in dict(results).items():
            data["suspects"][name] = list(value)
            data["pending"].pop(name, None)
            data["time"] = time.time()
        for name, state in (pending or {}).items():
            data["pending"][name] = [state, os.getpid()]
        tmp = f"{path}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)


def measure(names, path=CACHE, state="measuring"):
    """Measure names in parallel; each result lands in the file as it comes.
    Until then each name is pending in state."""
    update(pending={n: state for n in names}, path=path)
    threads = [threading.Thread(target=lambda f=f: update(f(), path=path)) for f in jobs(names)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # A suspect with nothing to measure now, such as a removed folder, stops showing.
    update({n: (0, "", "") for n in names if n in load(path)["pending"]}, path=path)


def main(args):
    if args[:1] == ["--clean"]:
        step, name = args[1:3]
        update(pending={name: "cleaning"})
        # Not captured: in a terminal, sudo asks for the password here.
        subprocess.run([CLEAN_SCRIPT, step])
        # Still "cleaning": the old size must not come back with its broom.
        measure([name], state="cleaning")
        return
    if args:
        measure(args)
        return
    # One full run at a time: the popup starts one on every open.
    run_lock = open(CACHE + ".run", "w")
    try:
        fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    measure(list(suspects()))


if __name__ == "__main__":
    main(sys.argv[1:])
