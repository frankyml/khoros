"""verify.worktree_setup and `khoros verify --commit`: what khoros's temporary worktrees get.

Project A's local.properties holds production credentials; its worktrees may get only sdk.dir."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

ROOT = Path(__file__).resolve().parents[2]
KHOROS = ROOT / "bin" / "khoros"

# The project's own test checks what the worktree received, so a green verify proves the setup ran.
CHECK_ONLY_SDK = """import os, unittest

class T(unittest.TestCase):
    def test_only_sdk_dir(self):
        self.assertFalse(os.path.islink("local.properties"), "linked, not prepared")
        text = open("local.properties").read()
        self.assertIn("sdk.dir=", text)
        self.assertNotIn("SECRET", text)
"""
CHECK_LINKED = """import os, unittest

class T(unittest.TestCase):
    def test_linked(self):
        self.assertTrue(os.path.islink("local.properties"))
"""
SETUP = """#!/bin/sh
set -eu
echo "$PWD|$KHOROS_SOURCE_ROOT" >> "{log}"
grep '^sdk.dir=' "$KHOROS_SOURCE_ROOT/local.properties" > local.properties
"""


class WorktreeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve() / "ws"
        self.ws.mkdir()
        self.log = Path(self.tmp.name).resolve() / "setup.log"
        for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "tester"]):
            self.git(*args)
        self.write(".gitignore", "local.properties\n")
        self.write("local.properties", "sdk.dir=/opt/android\nAPP_SYNC_AUTH_TOKEN=SECRET\n")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True, text=True).stdout

    def write(self, rel, text, mode=None):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        if mode:
            p.chmod(mode)

    def config(self, setup=None):
        lines = "verify:\n  gate: on\n" + (f'  worktree_setup: "{setup}"\n' if setup else "")
        self.write(".harness/config.yaml", lines)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD").strip()

    def khoros(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
        return subprocess.run([sys.executable, str(KHOROS), *args], cwd=str(self.ws), capture_output=True,
                              text=True, timeout=180, env=env)


class TestWorktreeSetup(WorktreeBase):
    def test_setup_prepares_the_worktree_and_nothing_is_linked(self):
        self.config("scripts/setup.sh")
        self.write("scripts/setup.sh", SETUP.format(log=self.log), 0o755)
        self.write("tests/test_wt.py", CHECK_ONLY_SDK)
        sha = self.commit("green")
        proc = self.khoros("verify", "--commit", sha)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        cwd, source = self.log.read_text().strip().split("|")
        self.assertNotEqual(Path(cwd).resolve(), self.ws)  # ran in the temporary worktree
        self.assertEqual(Path(source).resolve(), self.ws)  # KHOROS_SOURCE_ROOT is the source checkout

    def test_without_setup_the_old_links_are_kept(self):
        self.config()
        self.write("tests/test_wt.py", CHECK_LINKED)
        proc = self.khoros("verify", "--commit", self.commit("linked"))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_failing_setup_fails_the_verification_and_says_why(self):
        self.config("scripts/setup.sh")
        self.write("scripts/setup.sh", "#!/bin/sh\necho 'no sdk.dir here' >&2\nexit 3\n", 0o755)
        self.write("tests/test_wt.py", CHECK_ONLY_SDK)
        proc = self.khoros("verify", "--commit", self.commit("bad setup"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("WORKTREE_SETUP_FAILED", proc.stdout)
        self.assertIn("exited 3: no sdk.dir here", proc.stdout)

    def test_the_source_checkouts_setup_runs_not_the_commits(self):
        self.config("scripts/setup.sh")
        self.write("scripts/setup.sh", "#!/bin/sh\nexit 1\n", 0o755)  # the copy in the commit under test
        self.write("tests/test_wt.py", CHECK_ONLY_SDK)
        old = self.commit("old, broken setup")
        self.write("scripts/setup.sh", SETUP.format(log=self.log), 0o755)  # the trusted copy
        self.commit("fixed setup")
        proc = self.khoros("verify", "--commit", old)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestVerifyCommit(WorktreeBase):
    def test_verifies_the_named_commit_not_the_checkout(self):
        self.config()
        self.write("tests/test_x.py", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n")
        green = self.commit("green")
        self.write("tests/test_x.py", "import unittest\nclass T(unittest.TestCase):\n"
                                      "    def test_ok(self): self.fail('red')\n")
        red = self.commit("red")
        self.assertEqual(self.khoros("verify", "--commit", green).returncode, 0)
        self.assertEqual(self.khoros("verify", "--commit", red).returncode, 1)
        self.assertIn("no commit", self.khoros("verify", "--commit", "nope").stderr)


class TestDoctorWarns(WorktreeBase):
    def line(self):
        out = self.khoros("doctor").stdout
        return next(l for l in out.splitlines() if "worktree setup" in l)

    def test_local_properties_without_setup_is_flagged(self):
        self.config()
        self.assertTrue(self.line().startswith("✗"))
        self.assertIn("link the full file", self.line())

    def test_with_setup_it_is_reported(self):
        self.config("scripts/setup.sh")
        self.assertEqual(self.line(), "✓ worktree setup: verify.worktree_setup: scripts/setup.sh")


if __name__ == "__main__":
    unittest.main()


class TestTempWorktree(WorktreeBase):
    """The one builder for khoros's temporary worktrees: on disk under the state dir, removed afterwards."""

    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        import verifier
        self.verifier = verifier
        self.write("a.txt", "a\n")
        self.sha = self.commit("one")

    def test_lives_under_the_state_dir_and_is_removed(self):
        with self.verifier.temp_worktree(self.ws, self.sha, "verify") as wt:
            self.assertTrue((wt / "a.txt").exists())
            state = self.verifier.state_dir(self.ws)
            self.assertEqual(wt.parent, state / "worktrees")
            self.assertTrue(str(state).startswith(os.environ["KHOROS_STATE_DIR"]))
        self.assertFalse(wt.exists())
        self.assertNotIn(str(wt), self.git("worktree", "list"))

    def test_a_dead_processs_leftover_is_removed_on_next_use(self):
        parent = self.verifier.state_dir(self.ws) / "worktrees"
        parent.mkdir(parents=True, exist_ok=True)
        dead = subprocess.Popen(["true"])
        dead.wait()
        stale = parent / f"land-{dead.pid}-abc"
        self.git("worktree", "add", "--detach", str(stale), self.sha)
        live = parent / f"land-{os.getpid()}-keep"
        live.mkdir()
        with self.verifier.temp_worktree(self.ws, self.sha):
            pass
        self.assertFalse(stale.exists())
        self.assertNotIn(str(stale), self.git("worktree", "list"))
        self.assertTrue(live.exists(), "a live process's worktree must be left alone")

    def test_a_bad_commit_raises_and_leaves_nothing(self):
        with self.assertRaises(self.verifier.WorktreeError):
            with self.verifier.temp_worktree(self.ws, "0" * 40):
                pass
        self.assertEqual(list((self.verifier.state_dir(self.ws) / "worktrees").iterdir()), [])
