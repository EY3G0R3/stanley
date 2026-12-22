"""Disk popup fixtures: no display and no live commands."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


class Widget:
    def __init__(self, text="", callback=None):
        self.text, self.callback, self.children, self.props = text, callback, [], {}

    def __getattr__(self, name):
        if name.startswith(("set_", "add_")):
            return lambda *args: self.props.__setitem__(name, args)
        raise AttributeError(name)

    def append(self, child):
        self.children.append(child)


class Panel:
    def __init__(self, app):
        self.app = app
        self.sub, self.body, self.foot = Widget(), Widget(), Widget()

    def spacer(self):
        pass

    def foot_button(self, text, cmd):
        self.foot.append(Widget(text))


def box(*children, **_):
    b = Widget()
    b.children = list(children)
    return b


fake_common = types.SimpleNamespace(
    button=lambda text, cb, *_: Widget(text, cb), clear=lambda b: b.children.clear(),
    confirm=lambda btn, action, *_: setattr(btn, "callback", action),
    hbox=box, vbox=box, human=lambda n: f"{n}B", label=lambda text, *_, **__: Widget(text),
    launch=lambda *_: None, run_async=lambda *_: None,
    row=lambda _icon, name, right=None, **_: box(Widget(name), Widget(right) if isinstance(right, str) else right))
fake_gauge = types.SimpleNamespace(
    Gauge=type("Gauge", (Panel,), {"headline": lambda *_: None, "bar": lambda *_: Widget()}),
    severity=lambda f: "c")
POPUPS = Path(__file__).resolve().parents[1] / "src/popups"
spec = importlib.util.spec_from_file_location("disk_popup", POPUPS / "disk.py")
disk = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, common=fake_common, gauge=fake_gauge):
    spec.loader.exec_module(disk)
measure = disk.disk_measure

DOCKER = "\n".join(json.dumps(e) for e in (
    {"Type": "Images", "Size": "16.73GB", "Reclaimable": "9.656GB (57%)"},
    {"Type": "Containers", "Size": "0B", "Reclaimable": "0B"},
    {"Type": "Build Cache", "Size": "1.5kB", "Reclaimable": "500B"}))
SNAPPER = json.dumps({"root": [{"number": 0}, {"number": 1}, {"number": 2}]})


class ParserTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(measure.parse_size("9.656GB (57%)"), 9_656_000_000)
        self.assertEqual(measure.parse_size("1.5kB"), 1500)
        self.assertEqual(measure.parse_size("0B"), 0)
        self.assertEqual(measure.parse_size(None), 0)

    def test_engine(self):
        self.assertEqual(measure.parse_engine("WARNING: noise\n" + DOCKER),
                         (16_730_001_500, 9_656_000_500))

    def test_du_skips_errors(self):
        self.assertEqual(measure.parse_du("du: cannot read '/x': Permission denied\n12\t/a\n"), {"/a": 12})

    def test_snapper(self):
        self.assertEqual(measure.parse_snapper(SNAPPER), [1, 2])


class MeasureTests(unittest.TestCase):
    """disk_measure with each command answered from results by program name."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "disk.json")

    def measure(self, results, names, folders=()):
        argvs = []

        def run(argv, timeout=None):
            argvs.append(argv)
            return results[argv[0]](argv)
        with patch.object(measure, "run", side_effect=run), \
                patch.object(measure, "which", side_effect=lambda c: c in results), \
                patch.object(measure.os.path, "isdir", side_effect=lambda p: p in folders):
            measure.measure(names, self.path)
        return measure.load(self.path), argvs

    def test_results_land_in_the_file(self):
        cache, pkg = measure.HOME + "/.cache", "/var/cache/pacman/pkg"
        data, _ = self.measure({"docker": lambda _: (True, DOCKER),
                                "du": lambda _: (True, f"300\t{cache}\n0\t{pkg}\n")},
                               ["Docker", "~/.cache", "Pacman package cache"], (cache, pkg))
        self.assertEqual(data["suspects"]["~/.cache"], [300, "", measure.FOLDERS[1][2]])
        self.assertEqual(data["suspects"]["Docker"][1], "9.0 of 15.6 GiB reclaimable")
        self.assertEqual(data["pending"], {})
        self.assertGreater(data["time"], 0)

    def test_pacman_note_says_what_paccache_frees(self):
        pkg = "/var/cache/pacman/pkg"
        du = lambda _: (True, f"{6 << 30}\t{pkg}\n")
        saved = {"-dk1": "==> finished dry run: 3 candidates (disk space saved: 512.00 MiB)\n",
                 "-duk0": "==> no candidate packages found for pruning\n"}
        data, argvs = self.measure({"du": du, "paccache": lambda a: (True, saved[a[1]])},
                                   [measure.PACMAN], (pkg,))
        self.assertEqual(data["suspects"][measure.PACMAN][:2], [6 << 30, "512 MiB of 6.0 GiB reclaimable"])
        self.assertIn(["paccache", "-dk1"], argvs)
        # paccache keeps the newest packages: a full cache can have nothing to clean.
        none = lambda _: (True, "==> no candidate packages found for pruning\n")
        data, _ = self.measure({"du": du, "paccache": none}, [measure.PACMAN], (pkg,))
        self.assertEqual(data["suspects"][measure.PACMAN][1], measure.NOTHING)
        # Without paccache, or with output it cannot read, the row keeps no note.
        data, _ = self.measure({"du": du}, [measure.PACMAN], (pkg,))
        self.assertEqual(data["suspects"][measure.PACMAN][1], "")
        data, _ = self.measure({"du": du, "paccache": lambda _: (True, "odd")}, [measure.PACMAN], (pkg,))
        self.assertEqual(data["suspects"][measure.PACMAN][1], "")

    def test_parse_paccache(self):
        self.assertEqual(measure.parse_paccache("disk space saved: 5.76 GiB)"), int(5.76 * (1 << 30)))
        self.assertEqual(measure.parse_paccache("disk space saved: 10 B)"), 10)

    def test_snapshot_sizes_come_from_btrfs_quotas(self):
        sizes = {1: 100, 2: 50}
        with patch.object(measure, "btrfs_sysfs", return_value="/sys/fs/btrfs/x"), \
                patch.object(measure, "snapshot_bytes", side_effect=lambda n, _fs: sizes[n]):
            data, argvs = self.measure({"snapper": lambda _: (True, SNAPPER)}, ["Snapshots"])
        # used-space stalls snapperd, so the list asks only for numbers.
        self.assertEqual(argvs, [["snapper", "--jsonout", "-c", "root", "list", "--columns", "number"]])
        self.assertEqual(data["suspects"]["Snapshots"][:2], [150, "2 snapshots"])
        sizes = {1: None, 2: None}
        with patch.object(measure, "btrfs_sysfs", return_value="/sys/fs/btrfs/x"), \
                patch.object(measure, "snapshot_bytes", side_effect=lambda n, _fs: sizes[n]):
            data, _ = self.measure({"snapper": lambda _: (True, SNAPPER)}, ["Snapshots"])
        self.assertEqual(data["suspects"]["Snapshots"][:2], [None, "2 snapshots, size unknown"])
        self.assertIn("sudo " + measure.ALLOW_SCRIPT, data["suspects"]["Snapshots"][2])
        self.assertTrue(os.access(os.path.expanduser(measure.ALLOW_SCRIPT), os.X_OK))

    def test_snapper_failures(self):
        data, _ = self.measure({"snapper": lambda _: (None, "")}, ["Snapshots"])
        self.assertEqual(data["suspects"]["Snapshots"][:2], [None, "timed out"])
        self.assertIn("systemctl restart snapperd", data["suspects"]["Snapshots"][2])
        data, _ = self.measure({"snapper": lambda _: (False, "No permissions.")}, ["Snapshots"])
        self.assertEqual(data["suspects"]["Snapshots"][:2], [None, "no access"])

    def test_engine_failure_reads_unavailable(self):
        data, _ = self.measure({"docker": lambda _: (False, "permission denied while trying to connect")},
                               ["Docker"])
        self.assertEqual(data["suspects"]["Docker"][:2], [None, "unavailable"])

    def test_one_suspect_again_keeps_the_others(self):
        npm, cache = measure.HOME + "/.npm", measure.HOME + "/.cache"
        self.measure({"du": lambda _: (True, f"5\t{npm}\n7\t{cache}\n")}, ["~/.npm", "~/.cache"], (npm, cache))
        data, argvs = self.measure({"du": lambda _: (True, f"2\t{npm}\n")}, ["~/.npm"], (npm, cache))
        self.assertEqual(argvs, [["du", "-sxb", "--", npm]])
        self.assertEqual((data["suspects"]["~/.npm"][0], data["suspects"]["~/.cache"][0]), (2, 7))

    def test_clean_stays_cleaning_while_it_measures(self):
        with patch.object(measure, "update"), patch.object(measure.subprocess, "run"), \
                patch.object(measure, "measure") as measured:
            measure.main(["--clean", "npm", "~/.npm"])
        measured.assert_called_once_with(["~/.npm"], state="cleaning")
        with patch.object(measure, "jobs", return_value=[
                lambda: (self.assertEqual(measure.load(self.path)["pending"]["Trash"][0], "cleaning"),
                         {"Trash": (0, "", "")})[1]]):
            measure.measure(["Trash"], self.path, state="cleaning")
        self.assertEqual(measure.load(self.path)["pending"], {})

    def test_pending_of_a_dead_run_is_dropped(self):
        with open(self.path, "w") as f:
            json.dump({"time": 1, "suspects": {}, "pending": {"Trash": ["measuring", 2 ** 22 + 1],
                                                              "Docker": ["cleaning", os.getpid()]}}, f)
        self.assertEqual(measure.load(self.path)["pending"], {"Docker": ["cleaning", os.getpid()]})


class PopupTests(unittest.TestCase):
    def view(self, suspects=None, pending=None, quit=lambda: None):
        view = disk.Disk(types.SimpleNamespace(quit=quit))
        view.scanned = True
        data = {"time": disk.time.time() - 300, "suspects": suspects or {},
                "pending": {n: [s, 1] for n, s in (pending or {}).items()}}
        patcher = patch.object(disk.disk_measure, "load", side_effect=lambda: json.loads(json.dumps(data)))
        patcher.start()
        self.addCleanup(patcher.stop)
        return view

    def rows(self, view):
        """{name: right-hand widget} for each suspect row, and the section header."""
        with patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]), \
                patch.object(disk.Disk, "io", return_value=None):
            view.refresh()
        header = view.body.children[-2].text
        return {r.children[0].text: r.children[1] for r in view.body.children[-1].children
                if isinstance(r, Widget)}, header

    def brooms(self, right):
        return [w for w in right.children if w.text.startswith(disk.BROOM)]

    def sweep(self, view, name):
        """Click the row's broom, redraw as the timer does, and click it again."""
        self.brooms(self.rows(view)[0][name])[0].callback()
        self.brooms(self.rows(view)[0][name])[0].callback()

    def test_open_starts_a_detached_run(self):
        launched = []
        view = self.view()
        view.scanned = False
        with patch.object(disk, "launch", side_effect=launched.append):
            self.rows(view)
        self.assertEqual(launched, [[sys.executable, disk.MEASURE]])
        self.assertTrue(os.access(disk.MEASURE, os.X_OK))

    def test_rows_and_prompt(self):
        view = self.view({"Docker": [16730001500, "9656000500B reclaimable of 16730001500B", "t"],
                          "~/.cache": [300, "", "t"], "Pacman package cache": [0, "", "t"],
                          "Snapshots": [None, "no access", "t"]})
        rows, header = self.rows(view)
        # Largest first, the empty pacman cache dropped, the unsized row last.
        self.assertEqual(list(rows), ["Docker", "~/.cache", "Snapshots"])
        self.assertEqual(header, "USUAL SUSPECTS · 5 min ago")
        self.assertIn("Docker: 9656000500B reclaimable of 16730001500B;", view.summary())
        launched = []
        with patch.object(disk, "launch", side_effect=launched.append), \
                patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]):
            view.investigate()
        prompt = launched[0][-1]
        self.assertIn("/ has 100B free of 1000B", prompt)
        self.assertIn("~/.cache: 300B", prompt)
        self.assertIn("Delete nothing", prompt)

    def test_old_numbers_stay_while_a_run_updates_them(self):
        view = self.view({"~/.npm": [500, "", "t"]}, {"~/.npm": "measuring", "Core dumps": "measuring"})
        rows, header = self.rows(view)
        self.assertEqual(header, "USUAL SUSPECTS · updating…")
        self.assertEqual(rows["~/.npm"].children[0].text, "500B")
        self.assertEqual(rows["Core dumps"].text, "measuring…")

    def test_foot_buttons(self):
        view = disk.Disk(types.SimpleNamespace(quit=lambda: None))
        view.build_foot()
        self.assertEqual([w.text for w in view.foot.children], ["Disks…", "Investigate"])

    def test_card_keeps_its_width(self):
        view = disk.Disk(types.SimpleNamespace(quit=lambda: None))
        # The body reserves room from the first draw; the I/O line is cut short.
        self.assertEqual(view.body.props["set_size_request"], (disk.MIN_WIDTH, -1))
        self.assertEqual(view.sub.props["set_max_width_chars"], (1,))
        self.assertIn("set_ellipsize", view.sub.props)

    def test_brooms_on_cleanable_rows_only(self):
        view = self.view({"~/.npm": [500, "", ""], "~/.cache": [900, "", ""], "Core dumps": [800, "", ""],
                          "Pacman package cache": [700, "", ""], "Trash": [0, "", ""],
                          "Snapshots": [600, "", ""]})
        rows, _ = self.rows(view)
        for name in ("~/.npm", "~/.cache", "Core dumps", "Pacman package cache"):
            self.assertEqual(len(self.brooms(rows[name])), 1, name)
        self.assertEqual(rows["Snapshots"].children, [])
        self.assertNotIn("Trash", rows)  # empty rows are dropped

    def test_no_broom_when_nothing_to_clean(self):
        view = self.view({"Pacman package cache": [700, disk.disk_measure.NOTHING, ""]})
        rows, _ = self.rows(view)
        self.assertEqual(rows["Pacman package cache"].text, "nothing to clean · 700B")

    def test_user_broom_cleans_detached(self):
        launched = []
        view = self.view({"~/.npm": [500, "", "tip"]})
        with patch.object(disk, "launch", side_effect=launched.append), \
                patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]), \
                patch.object(disk.Disk, "io", return_value=None):
            self.sweep(view, "~/.npm")
        self.assertEqual(launched, [[sys.executable, disk.MEASURE, "--clean", "npm", "~/.npm"]])
        # The row says so at once, before the run writes its state to the file.
        row = [r for r in view.body.children[-1].children if isinstance(r, Widget)][0]
        self.assertEqual([w.text for w in row.children], ["~/.npm", "cleaning…"])

    def test_broom_stays_armed_across_redraws(self):
        launched = []
        view = self.view({"~/.npm": [500, "", ""]})
        broom = lambda: self.brooms(self.rows(view)[0]["~/.npm"])[0]
        with patch.object(disk, "launch", side_effect=launched.append), \
                patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]), \
                patch.object(disk.Disk, "io", return_value=None):
            broom().callback()
            # The timer redraws the rows; the new broom is still armed.
            self.assertEqual(broom().text, disk.BROOM + "?")
            self.assertIn("add_css_class", broom().props)
            self.assertEqual(launched, [])
            # Past its deadline it disarms, and a click arms it again.
            view.armed["~/.npm"] = disk.time.monotonic() - 1
            self.assertEqual(broom().text, disk.BROOM)
            broom().callback()
            self.assertEqual(launched, [])
            broom().callback()
        self.assertEqual(len(launched), 1)

    def test_row_says_cleaning_until_the_run_writes_it(self):
        view = self.view({"~/.npm": [500, "", ""]})
        with patch.object(disk, "launch"), \
                patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]), \
                patch.object(disk.Disk, "io", return_value=None):
            self.sweep(view, "~/.npm")
        # The file has no pending state yet: the redraw still says cleaning.
        rows, _ = self.rows(view)
        self.assertEqual(rows["~/.npm"].text, "cleaning…")
        view.launched["~/.npm"] -= disk.LAUNCH_SECONDS + 1
        rows, _ = self.rows(view)
        self.assertEqual(len(self.brooms(rows["~/.npm"])), 1)

    def test_root_broom_opens_a_terminal(self):
        quit_calls, launched = [], []
        view = self.view({"Core dumps": [500, "", ""]}, quit=lambda: quit_calls.append(1))
        with patch.object(disk, "launch", side_effect=launched.append):
            self.sweep(view, "Core dumps")
        self.assertEqual(launched, [["dwm-sensible-terminal", "-e", sys.executable, disk.MEASURE,
                                     "--clean", "coredumps", "Core dumps"]])
        self.assertEqual(quit_calls, [1])
        self.assertTrue(os.access(measure.CLEAN_SCRIPT, os.X_OK))


class CleanScriptTests(unittest.TestCase):
    def run_script(self, *steps):
        """The tools clean-disk ran for steps, and the cargo files left."""
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, home, log = Path(tmp, "bin"), Path(tmp, "home"), Path(tmp, "log")
            bin_dir.mkdir()
            for tool in ("docker", "podman", "npm", "gio", "paccache", "journalctl", "find"):
                stub = bin_dir / tool
                stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "$LOG"\n')
                stub.chmod(0o755)
            (bin_dir / "sudo").write_text('#!/bin/sh\n"$@"\n')
            (bin_dir / "sudo").chmod(0o755)
            for d in ("registry/cache/x", "registry/src/x", "git/checkouts/x", "bin"):
                (home / ".cargo" / d).mkdir(parents=True)
            (home / ".cache").mkdir()
            env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "LOG": str(log)}
            proc = subprocess.run([measure.CLEAN_SCRIPT, *steps], env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=30)
            ran = log.read_text().replace(str(home), "~").splitlines() if log.exists() else []
            return proc.returncode, ran, sorted(p.name for p in (home / ".cargo").rglob("*"))

    def test_runs_only_the_named_steps(self):
        code, ran, cargo = self.run_script("npm", "journal")
        self.assertEqual((code, ran), (0, ["npm cache clean --force", "journalctl --vacuum-size=200M"]))
        self.assertIn("cache", cargo)
        code, ran, cargo = self.run_script("cargo")
        self.assertEqual((code, ran, cargo), (0, [], ["bin", "git", "registry"]))

    def test_every_suspect_step_runs(self):
        steps = sorted({s for s, _ in disk.STEPS.values()})
        code, ran, _ = self.run_script(*steps)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(ran), sorted([
            "docker builder prune -f", "docker image prune -f", "podman image prune -f",
            "npm cache clean --force", "gio trash --empty", "paccache -rk1", "paccache -ruk0",
            "journalctl --vacuum-size=200M", "find ~/.cache -xdev -type f -atime +30 -delete",
            "find /var/lib/systemd/coredump -xdev -type f -name core.* -delete"]))

    def test_no_step_prints_usage(self):
        code, ran, _ = self.run_script()
        self.assertEqual((code, ran), (2, []))


if __name__ == "__main__":
    unittest.main()
