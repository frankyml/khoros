"""bin/khoros-launcher: `khoros` on PATH runs the installed plugin, never a working copy."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "bin" / "khoros-launcher"


def fake_plugin(dirpath: Path, label: str) -> Path:
    """A plugin dir whose bin/khoros prints which copy ran and its arguments."""
    (dirpath / "bin").mkdir(parents=True)
    (dirpath / "bin" / "khoros").write_text(
        f"import os, sys\nprint('{label}', os.environ.get('KHOROS_LAUNCHED_FROM'), *sys.argv[1:])\n")
    return dirpath


class TestLauncher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_launcher(self, *args, **env):
        e = {k: v for k, v in os.environ.items() if k not in ("KHOROS_HOME", "KHOROS_LAUNCHED_FROM")}
        e.update(HOME=str(self.home), **env)
        return subprocess.run([sys.executable, str(LAUNCHER), *args], capture_output=True, text=True, env=e,
                              timeout=30)

    def install(self, *versions):
        entries = []
        for v in versions:
            path = fake_plugin(self.home / "cache" / v, f"plugin-{v}")
            entries.append({"scope": "local", "installPath": str(path), "version": v})
        d = self.home / ".claude" / "plugins"
        d.mkdir(parents=True)
        (d / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
            "khoros@khoros-local": entries, "other@x": [{"installPath": "/nowhere", "version": "9.9.9"}]}}))

    def test_runs_the_newest_installed_version_with_the_arguments(self):
        self.install("5.0.9", "5.0.10", "5.0.8")
        out = self.run_launcher("submit", "task-1", "--result", "r.json").stdout.split()
        self.assertEqual(out, ["plugin-5.0.10", "Claude", "Code", "plugin", "5.0.10",
                               "submit", "task-1", "--result", "r.json"])

    def test_falls_back_to_the_antigravity_install(self):
        fake_plugin(self.home / ".gemini" / "config" / "plugins" / "khoros", "agy")
        self.assertTrue(self.run_launcher("status").stdout.startswith("agy Antigravity plugin status"))

    def test_khoros_home_runs_a_chosen_copy(self):
        self.install("5.0.9")
        dev = fake_plugin(self.home / "dev", "dev")
        self.assertTrue(self.run_launcher("verify", KHOROS_HOME=str(dev)).stdout.startswith("dev KHOROS_HOME verify"))

    def test_nothing_installed_is_an_error_not_a_working_copy(self):
        proc = self.run_launcher("status")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("no installed Khoros plugin found", proc.stderr)


class TestDoctorReportsTheCli(unittest.TestCase):
    """khoros doctor says whether `khoros` on PATH is the launcher or a working copy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name) / "ws"
        self.ws.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.ws, check=True)
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def doctor(self):
        env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        return subprocess.run([sys.executable, str(ROOT / "bin" / "khoros"), "doctor"], cwd=self.ws, env=env,
                              capture_output=True, text=True, timeout=60).stdout

    def test_a_working_copy_symlink_is_flagged(self):
        os.symlink(ROOT / "bin" / "khoros", self.bin / "khoros")
        line = next(l for l in self.doctor().splitlines() if "khoros CLI" in l)
        self.assertTrue(line.startswith("✗"), line)
        self.assertIn("working copy", line)

    def test_the_launcher_is_accepted(self):
        shutil.copy(LAUNCHER, self.bin / "khoros")
        line = next(l for l in self.doctor().splitlines() if "khoros CLI" in l)
        self.assertTrue(line.startswith("✓"), line)
        self.assertIn("is the launcher", line)


if __name__ == "__main__":
    unittest.main()
