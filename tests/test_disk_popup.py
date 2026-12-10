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
        self.text, self.callback, self.children = text, callback, []

    def __getattr__(self, name):
        if name.startswith("set_"):
            return lambda *_: None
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
    row=lambda _icon, name, right=None, **_: box(Widget(name), Widget(right)))
fake_gauge = types.SimpleNamespace(Gauge=type("Gauge", (Panel,), {}), severity=lambda f: "c")
spec = importlib.util.spec_from_file_location(
    "disk_popup", Path(__file__).resolve().parents[1] / "src/popups/disk.py")
disk = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, common=fake_common, gauge=fake_gauge):
    spec.loader.exec_module(disk)

DOCKER = "\n".join(json.dumps(e) for e in (
    {"Type": "Images", "Size": "16.73GB", "Reclaimable": "9.656GB (57%)"},
    {"Type": "Containers", "Size": "0B", "Reclaimable": "0B"},
    {"Type": "Build Cache", "Size": "1.5kB", "Reclaimable": "500B"}))
SNAPPER = json.dumps({"root": [{"number": 0}, {"number": 1, "used-space": 100},
                               {"number": 2, "used-space": 50}]})


class ParserTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(disk.parse_size("9.656GB (57%)"), 9_656_000_000)
        self.assertEqual(disk.parse_size("1.5kB"), 1500)
        self.assertEqual(disk.parse_size("0B"), 0)
        self.assertEqual(disk.parse_size(None), 0)

    def test_engine(self):
        self.assertEqual(disk.parse_engine("WARNING: noise\n" + DOCKER),
                         (16_730_001_500, 9_656_000_500))

    def test_du_skips_errors(self):
        self.assertEqual(disk.parse_du("du: cannot read '/x': Permission denied\n12\t/a\n"), {"/a": 12})

    def test_snapper(self):
        self.assertEqual(disk.parse_snapper(SNAPPER), (2, 150))
        self.assertEqual(disk.parse_snapper(json.dumps({"root": [{"number": 0}, {"number": 3}]})), (1, None))


class PopupTests(unittest.TestCase):
    def open(self, results):
        """Run the scan with each command answered from results by program name."""
        view = disk.Disk(types.SimpleNamespace(quit=lambda: None))
        cache, pkg = disk.HOME + "/.cache", "/var/cache/pacman/pkg"
        # A command run under `timeout N` is answered by the program it wraps.
        prog = lambda cmd: cmd[2] if cmd[0] == "timeout" else cmd[0]
        with patch.object(disk, "run_async", side_effect=lambda cmd, cb: cb(*results[prog(cmd)](cmd))), \
                patch.object(disk.shutil, "which", side_effect=lambda c: c in results), \
                patch.object(disk.os.path, "isdir", side_effect=lambda p: p in (cache, pkg)):
            view.scan()
        return view

    def test_rows_and_prompt(self):
        cache, pkg = disk.HOME + "/.cache", "/var/cache/pacman/pkg"
        view = self.open({"docker": lambda _: (True, DOCKER), "snapper": lambda _: (False, "No permissions."),
                          "du": lambda cmd: (True, f"300\t{cache}\n0\t{pkg}\n")})
        self.assertFalse(view.pending)
        names = [n for n, _ in view.ranked()]
        # Largest first, the empty pacman cache dropped, the unsized row last.
        self.assertEqual(names, ["Docker", "~/.cache", "Snapshots"])
        self.assertEqual(view.suspects["Snapshots"][1], "no access")
        # The tooltip names the setup script, and the script exists.
        self.assertIn("sudo " + disk.ALLOW_SCRIPT, view.suspects["Snapshots"][2])
        self.assertTrue(os.access(os.path.expanduser(disk.ALLOW_SCRIPT), os.X_OK))
        self.assertIn("Docker: 9656000500B reclaimable of 16730001500B;", view.summary())
        self.assertEqual(view.size_text(16730001500, view.suspects["Docker"][1]), "")
        launched = []
        with patch.object(disk, "launch", side_effect=launched.append), \
                patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]):
            view.investigate()
        prompt = launched[0][-1]
        self.assertIn("/ has 100B free of 1000B", prompt)
        self.assertIn("~/.cache: 300B", prompt)
        self.assertIn("Delete nothing", prompt)

    def test_each_pending_suspect_gets_its_own_row(self):
        view = self.open({"snapper": lambda _: (True, SNAPPER), "du": lambda _: (True, "")})
        view.pending = {"Snapshots", "Core dumps"}
        with patch.object(disk.Disk, "filesystems", return_value=[("/", 1000, 900, 100)]), \
                patch.object(disk.Disk, "io", return_value=None), \
                patch.object(disk.Disk, "headline", create=True), patch.object(disk.Disk, "bar", create=True):
            view.refresh()
        rows = [[w.text for w in r.children] for r in view.body.children[-1].children if isinstance(r, Widget)]
        self.assertEqual(rows[-2:], [["Core dumps", "measuring…"], ["Snapshots", "measuring…"]])

    def test_snapper_runs_under_a_time_limit(self):
        argvs = []
        view = self.open({"snapper": lambda cmd: (argvs.append(cmd), (False, ""))[1], "du": lambda _: (True, "")})
        self.assertEqual(argvs, [["timeout", "10", "snapper", "--jsonout", "list", "-a"]])
        self.assertEqual(view.suspects["Snapshots"][:2], (None, "timed out"))
        self.assertIn("systemctl restart snapperd", view.suspects["Snapshots"][2])

    def test_engine_failure_reads_unavailable(self):
        view = self.open({"docker": lambda _: (False, "permission denied while trying to connect"),
                          "du": lambda _: (True, "")})
        self.assertEqual(view.suspects["Docker"][:2], (None, "unavailable"))

    def test_foot_buttons(self):
        quit_calls = []
        view = disk.Disk(types.SimpleNamespace(quit=lambda: quit_calls.append(1)))
        view.build_foot()
        self.assertEqual([w.text for w in view.foot.children], ["Disks…", "\U000f00e2 Clean", "Investigate"])
        launched = []
        with patch.object(disk, "launch", side_effect=launched.append):
            view.foot.children[1].callback()
        self.assertEqual(launched, [["dwm-sensible-terminal", "-e", disk.CLEAN_SCRIPT]])
        self.assertEqual(quit_calls, [1])
        self.assertTrue(os.access(disk.CLEAN_SCRIPT, os.X_OK))


class CleanScriptTests(unittest.TestCase):
    def test_runs_each_step_with_stub_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, home, log = Path(tmp, "bin"), Path(tmp, "home"), Path(tmp, "log")
            bin_dir.mkdir()
            for tool in ("docker", "podman", "npm", "gio", "paccache", "journalctl", "sudo", "df"):
                stub = bin_dir / tool
                body = 'shift; "$@"' if tool == "sudo" else f'echo "{tool} $*" >> "$LOG"'
                if tool == "df":
                    body = "echo Avail; echo 1G"
                stub.write_text(f"#!/bin/sh\n{body}\n")
                stub.chmod(0o755)
            (bin_dir / "sudo").write_text('#!/bin/sh\n[ "$1" = -v ] && exit 0\n"$@"\n')
            for d in ("registry/cache/x", "registry/src/x", "git/checkouts/x", "bin"):
                (home / ".cargo" / d).mkdir(parents=True)
            env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(home), "LOG": str(log)}
            subprocess.run([disk.CLEAN_SCRIPT], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, check=True, timeout=30)
            self.assertEqual(log.read_text().splitlines(), [
                "docker builder prune -f", "docker image prune -f", "podman image prune -f",
                "npm cache clean --force", "gio trash --empty", "paccache -rk1", "paccache -ruk0",
                "journalctl --vacuum-size=200M"])
            self.assertEqual(sorted(p.name for p in (home / ".cargo").rglob("*")),
                             ["bin", "git", "registry"])


if __name__ == "__main__":
    unittest.main()
