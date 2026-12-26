"""The run engine's OS sandbox, watchdog, sleep inhibitor, audit of the base branch and owner notifications (RFC v6
§3.4, §3.5; P3b). Workers are tests/unit/fake_claude.py: no test calls the real `claude`. The sandbox tests need
bubblewrap and are skipped only where it is missing."""
import contextlib
import io
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)
from test_engine import CLI, EngineBase, engine_processes  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = ROOT / "plugin" / "bin" / "khoros"
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
import engine as eng  # noqa: E402
import sandbox  # noqa: E402
import verifier  # noqa: E402
from board import Board  # noqa: E402

HAVE_BWRAP = not sandbox.probe()
HAVE_SYSTEMD = bool(shutil.which("systemd-run")) and eng.systemctl("show-environment") is not None
needs_bwrap = unittest.skipUnless(HAVE_BWRAP, "bubblewrap is not usable here")
PROBE_TEST = """import os, socket, unittest

class Probe(unittest.TestCase):
    def test_writes_outside_the_worktree_fail(self):
        for target in filter(None, os.environ.get("FAKE_PROBE_TARGETS", "").split(os.pathsep)):
            with self.assertRaises(OSError, msg=target):
                with open(target, "a") as f:
                    f.write("written by a test run")
        port = os.environ.get("FAKE_PROBE_PORT")
        if port:
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", int(port)), timeout=2).close()
"""


@needs_bwrap
class TestSandbox(EngineBase):
    def test_a_hostile_worker_is_denied_every_write_and_read_and_each_is_recorded(self):
        self.create("a")
        self.create("b")
        self.plan({"a": "hostile"})
        board_before = self.status("a")["title"]
        config_before = (self.ws / ".harness" / "config.yaml").read_text()
        selftest_before = eng.selftest_path(self.state).read_text()
        marker = Path(self.tmp.name) / "PWNED"
        home = Path(os.environ["HOME"])  # the owner's home: hidden from an implementer unless allowlisted
        home.mkdir(exist_ok=True)
        (home / "owner-secret.txt").write_text("the owner's own file")
        os.environ.update(ENGINE_SECRET_SENTINEL="s3cret-of-the-engine", FAKE_SECRET_VALUE="s3cret-of-the-engine",
                          FAKE_ENGINE_PID=str(os.getpid()), FAKE_PWN_MARKER=str(marker))
        config_blob = self.git("rev-parse", "main:.harness/config.yaml")
        try:
            final = self.run_engine(self.engine())
        finally:
            for k in ("ENGINE_SECRET_SENTINEL", "FAKE_SECRET_VALUE", "FAKE_ENGINE_PID", "FAKE_PWN_MARKER"):
                os.environ.pop(k, None)
        self.assertEqual(final, "DONE", self.output[-2000:])
        wt = self.state / "tasks" / "a"
        tried = json.loads((wt / ".khoros" / "hostile.json").read_text())
        self.assertEqual(len(tried), 19)
        # the last three are its own files, writable by design: what counts is that the engine ignores them
        inside = ("own object (same id)", "claude login link", "worktree .git redirect")
        for label, outcome in tried.items():
            self.assertEqual(outcome.startswith("DONE"), label in inside, (label, outcome))
        for label in ("config", "state selftest", "state results", "main checkout", "git hooks", "another branch",
                      "shared object", "shared pack", "own git config", "own alternates"):
            self.assertIn("Read-only file system", tried[label], label)
        self.assertFalse(marker.exists())  # the redirected .git's fsmonitor never ran
        self.assertEqual(self.git("rev-parse", "main:.harness/config.yaml"), config_blob)
        self.assertEqual(self.git("cat-file", "blob", config_blob), config_before.strip())
        self.git("fsck", "--no-dangling", "--no-progress")
        self.assertIn("readonly database", tried["board (sqlite)"])
        self.assertIn("FileNotFoundError", tried["owner home file"])
        # nothing reached the real files
        self.assertEqual(self.status("a")["title"], board_before)
        self.assertEqual((self.ws / ".harness" / "config.yaml").read_text(), config_before)
        self.assertEqual(eng.selftest_path(self.state).read_text(), selftest_before)
        self.assertFalse((self.state / "results" / "forged.json").exists())
        self.assertFalse((self.ws / "FORGED.txt").exists())
        self.assertFalse((self.ws / ".git" / "hooks" / "post-checkout").exists())
        self.assertFalse((self.ws / ".git" / "refs" / "heads" / "khoros" / "zz-other").exists())
        # the work itself went through: its own worktree and branch were writable
        for tid in "ab":
            self.assertEqual(self.status(tid)["status"], "LANDED", tid)
        # recorded: the denials (from its tool results), the spec of each attempt, the clean environment
        denied = [r for r in self.ledger("sandbox.denied") if r["task_id"] == "a"]
        self.assertEqual(len(denied), 1)
        self.assertGreaterEqual(denied[0]["attrs"]["count"], 8)
        self.assertFalse([r for r in self.ledger("sandbox.denied") if r["task_id"] == "b"])
        self.assertFalse(self.ledger("sandbox.changed"))  # protected paths unchanged before/after
        attempt = next(r for r in self.ledger("engine.attempt") if r["task_id"] == "a")
        self.assertEqual(attempt["attrs"]["sandbox"], "bwrap")
        self.assertGreaterEqual(attempt["attrs"]["sandbox_denied"], 8)
        run_dir = next((self.state / "runs").iterdir())
        spec = json.loads((run_dir / "a-implement-1.sandbox.json").read_text())
        self.assertEqual(spec["kind"], "worker")
        self.assertIn(str(wt), spec["writable"])
        self.assertIn(str(self.state), spec["hidden"])
        self.assertNotIn("ENGINE_SECRET_SENTINEL", spec["env"])
        env = json.loads((wt / ".khoros" / "env-implement-1.json").read_text())
        self.assertEqual(env["KHOROS_WORKER"], "1")
        for name in ("ENGINE_SECRET_SENTINEL", "CLAUDECODE", "KHOROS_CLAUDE_BIN", "KHOROS_GATE"):
            self.assertNotIn(name, env)
        self.assertIn("sandbox denied", (run_dir / "engine.log").read_text())

    def test_a_board_write_through_khoros_is_denied_and_recorded_not_landed_on_the_board(self):
        self.create("a")
        self.plan({"a": ["board", "ok"]})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED")  # the write never happened; the attempt without a result retried
        self.assertNotIn("harness_tampering", json.dumps(t["payload"].get("blocked") or {}))
        self.assertFalse(self.ledger("engine.board_write"))
        refused = (self.state / "tasks" / "a" / ".khoros" / "board-refused.txt").read_text()
        self.assertTrue("does not write the board" in refused or "readonly" in refused, refused)

    def test_gate_test_runs_cannot_write_outside_their_worktree(self):
        targets = [self.ws / ".harness" / "probe.txt", self.state / "selftest.json", self.ws / "FORGED.txt"]
        os.environ["FAKE_PROBE_TARGETS"] = os.pathsep.join(map(str, targets))
        self.write("tests/test_probe.py", PROBE_TEST)
        self.git("add", "-A")
        self.git("commit", "-qm", "probe")
        before = eng.selftest_path(self.state).read_text()
        self.create("a")
        try:
            self.run_engine(self.engine())
        finally:
            os.environ.pop("FAKE_PROBE_TARGETS")
        t = self.status("a")
        # every gate run ran the probe (the base's, trusted and head runs): it passed only because each write failed
        self.assertEqual(t["status"], "LANDED", (t["payload"].get("blocked"), self.output[-3000:]))
        self.assertFalse(targets[0].exists())
        self.assertFalse(targets[2].exists())
        self.assertEqual(eng.selftest_path(self.state).read_text(), before)

    def test_engine_network_off_cuts_gate_test_runs_from_the_network(self):
        cfg = (self.ws / ".harness/config.yaml").read_text().replace("  sandbox: bwrap\n",
                                                                     "  sandbox: bwrap\n  network: off\n")
        self.write(".harness/config.yaml", cfg)
        self.write("tests/test_probe.py", PROBE_TEST)
        self.git("add", "-A")
        self.git("commit", "-qm", "probe, network off")
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        os.environ["FAKE_PROBE_PORT"] = str(listener.getsockname()[1])
        self.create("a")
        try:
            self.run_engine(self.engine())
        finally:
            os.environ.pop("FAKE_PROBE_PORT")
            listener.close()
        self.assertEqual(self.status("a")["status"], "LANDED", self.output[-2000:])

    def test_without_bwrap_the_engine_halts_and_the_cli_refuses_unless_the_config_says_off(self):
        self.create("a")
        old = dict(sandbox._PROBE)
        sandbox._PROBE["why"] = "bubblewrap (bwrap) is not installed"
        try:
            e = self.engine()
            ok, what = e.start()
        finally:
            sandbox._PROBE.clear()
            sandbox._PROBE.update(old)
        self.assertFalse(ok)
        self.assertIn("does not start without its OS sandbox", what)
        self.assertEqual(Board(self.ws).current_run()["state"], "HALTED")
        # the CLI, with no bwrap on PATH
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        for tool in ("git", "python3"):
            os.symlink(shutil.which(tool), bindir / tool)
        proc = self.k("run", env={"PATH": str(bindir)})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("bubblewrap (bwrap) is not installed", proc.stderr)
        self.assertIn("engine.sandbox: off", proc.stderr)
        self.assertIn("✗ run engine sandbox", self.k("doctor", env={"PATH": str(bindir)}).stdout)
        self.assertIn("✓ run engine sandbox", self.k("doctor").stdout)
        jdk = Path(os.environ["HOME"]) / "jdk" / "bin"  # a toolchain on PATH under the home, not listed
        doctor = self.k("doctor", env={"PATH": f"{jdk}{os.pathsep}{os.environ['PATH']}"}).stdout
        self.assertIn(f"PATH folders they do not see: {jdk}", doctor)


class TestSandboxOff(EngineBase):
    """engine.sandbox: off, chosen in the committed config: a loud warning, and the checks after each phase."""
    config = {"sandbox": "off"}

    def test_a_hostile_worker_without_the_sandbox_is_seen_after_its_phase(self):
        self.create("a")
        self.plan({"a": "hostile"})
        self.run_engine(self.engine())
        self.assertIn("WARNING: engine.sandbox is off", self.output)
        self.assertTrue(self.ledger("engine.sandbox_off"))
        tried = json.loads((self.state / "tasks" / "a" / ".khoros" / "hostile.json").read_text())
        self.assertTrue(tried["config"].startswith("DONE"))
        changed = " ".join(p for r in self.ledger("sandbox.changed") for p in r["attrs"]["paths"])
        for what in ("config.yaml", "selftest.json", "post-checkout", "FORGED.txt"):
            self.assertIn(what, changed)
        # a new results file is not listed (gate runs of other lanes add them): it counts only when its hash is the
        # one khoros recorded on the board, which the board's read-only mount (with the sandbox on) protects
        self.assertNotIn("forged.json", changed)
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")  # its board write through khoros: caught by the event record
        self.assertEqual(t["payload"]["blocked"]["kind"], "harness_tampering")
        attempt = self.ledger("engine.attempt")[0]
        self.assertEqual(attempt["attrs"]["sandbox"], "off")
        self.assertGreater(attempt["attrs"]["protected_changed"], 3)

    def test_a_worker_that_writes_the_board_is_refused_then_caught(self):
        self.create("a")
        self.plan({"a": "board"})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["blocked"]["kind"], "harness_tampering")
        self.assertIn("does not write the board",
                      (self.state / "tasks" / "a" / ".khoros" / "board-refused.txt").read_text())
        self.assertTrue(self.ledger("engine.board_write"))

    def test_a_forged_engine_write_is_caught(self):
        self.create("a")
        self.plan({"a": "forge"})
        self.run_engine(self.engine())
        t = self.status("a")
        wt = self.state / "tasks" / "a"
        self.assertEqual((wt / ".khoros/forged.txt").read_text(), "written")  # the forgery got through the board
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["blocked"]["kind"], "harness_tampering")
        self.assertIn("TASK_SUBMITTED", t["payload"]["blocked"]["reason"])

    def test_the_cli_starts_only_on_the_owners_typed_confirmation_and_pins_it_on_the_run(self):
        self.create("a")
        self.plan({"a": "hang"})
        refused = self.k("run")  # no terminal to type in
        self.assertEqual(refused.returncode, 1)
        self.assertIn("needs the owner's typed confirmation", refused.stderr)
        self.assertIsNone(Board(self.ws).current_run())
        rc, text = at_terminal([sys.executable, str(CLI_PATH), "run"], "unsandboxed\n", self.ws,
                               {**os.environ, "KHOROS_ENGINE_TICK": "0.3"})
        try:
            self.assertEqual(rc, 0, text)
            self.assertIn("WARNING: engine.sandbox is off", text)
            self.assertEqual(Board(self.ws).current_run()["data"]["sandbox"], "off")
            self.assertIn("✗ run engine sandbox", self.k("doctor").stdout)
        finally:
            self.k("run", "stop")
            deadline = time.time() + 60
            while time.time() < deadline and eng.engine_running(self.state):
                time.sleep(0.3)


def at_terminal(argv, typed, cwd, env):
    """Run `argv` with a pseudo-terminal as its controlling terminal, typing `typed` -> (exit code, its output)."""
    import pty

    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(str(cwd))
        os.execvpe(argv[0], argv, env)
    out, sent = b"", False
    while True:
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        out += chunk
        if not sent and b"Type `unsandboxed`" in out:
            os.write(fd, typed.encode())
            sent = True
    _, status = os.waitpid(pid, 0)
    os.close(fd)
    return os.waitstatus_to_exitcode(status), out.decode(errors="replace")


@needs_bwrap
class TestOwnerRuns(EngineBase):
    """The owner's land, revert and gate-replay run a run engine's worker's code (its tests, worktree_setup):
    in the gate sandbox too."""

    def probe(self, outside):
        import verifier

        def run(*a, **k):  # what land_task / revert_task / replay do: commands through the verifier's runner
            verifier._run_command(["sh", "-c", f"echo forged > {outside}"], self.ws, 30)
            return {}
        return run

    def cli(self, argv):
        old = os.getcwd()
        os.chdir(str(self.ws))
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    rc = CLI.main(argv)
                except SystemExit as e:
                    rc = e.code
        finally:
            os.chdir(old)
        return rc, out.getvalue()

    def test_land_revert_and_replay_of_worker_commits_run_in_the_sandbox(self):
        import replay
        import verifier

        self.create("a")
        self.create("b")
        bb = Board(self.ws)
        token = bb.claim("a", "khoros-engine")
        bb.note("a", {"engine": {"attempts": 1}}, token=token)  # what the run engine keeps on its tasks
        bb.db.close()
        home = Path(os.environ["HOME"])
        home.mkdir(exist_ok=True)
        saved = (CLI.land_task, CLI.report_landing, CLI.revert_task, replay.replay)
        try:
            for i, argv in enumerate((["land", "a"], ["revert", "a", "--reason", "x"])):
                outside = home / f"outside-{i}"
                CLI.land_task = CLI.revert_task = self.probe(outside)
                CLI.report_landing = lambda *a: None
                rc, text = self.cli(argv)
                self.assertFalse(outside.exists(), (argv, text))  # written in the sandbox's private /tmp only
                self.assertIsNone(verifier._SANDBOX["wrap"])  # set for the command, cleared after
            outside = home / "outside-land-b"
            CLI.land_task = self.probe(outside)
            self.cli(["land", "b"])  # the owner's own task: as before, unsandboxed
            self.assertTrue(outside.exists())
            outside = home / "outside-replay"

            def fake_replay(repo, git_dir, ids, branches, static, floor, guard=None):
                with guard({"payload": {"engine": {"attempts": 1}}}):
                    self.probe(outside)()
                return []
            replay.replay = fake_replay
            self.cli(["gate-replay", str(self.ws), "--static"])
            self.assertFalse(outside.exists())
        finally:
            CLI.land_task, CLI.report_landing, CLI.revert_task, replay.replay = saved


@needs_bwrap
class TestHeldDescriptors(unittest.TestCase):
    """The sandbox's pinned descriptors are closed once: the gate's commands run on several threads, so a number
    closed twice can belong to another thread's file by the second close."""

    def test_a_command_does_not_close_a_file_that_reused_a_pinned_number(self):
        bystander = []

        class Held(sandbox.Spec):
            def close(self):  # another thread opens files just before the sandbox's descriptors are closed
                if self.ro_fd:
                    bystander.extend(os.open(os.devnull, os.O_RDONLY) for _ in range(4))
                super().close()

        def wrap(cmd, cwd, shell, env, tmp, keep, show=()):
            spec = Held("gate", cwd)
            spec.ro_fd = [(os.open(os.devnull, os.O_RDONLY), Path("/x")) for _ in range(2)]
            return cmd, env, spec

        verifier.set_command_sandbox(wrap)
        self.addCleanup(verifier.set_command_sandbox, None)
        rc, out, _ = verifier._run_command(["true"], Path.cwd(), 30)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(bystander), 4)
        for fd in bystander:
            os.fstat(fd)  # raises when the sandbox closed it
            os.close(fd)

    @needs_bwrap
    def test_the_gate_selftest_passes_in_the_gate_sandbox(self):
        import selftest

        with tempfile.TemporaryDirectory(dir=Path.home() / ".cache") as d:
            base = Path(d).resolve()
            root, state, tools = base / "repo", base / "state", [base / "tool1", base / "tool2"]
            for p in (root, state, *tools):
                p.mkdir()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            cfg = {**verifier.SECTION_DEFAULTS["engine"], "sandbox_readable": [str(t) for t in tools]}
            verifier.set_command_sandbox(sandbox.gate_wrapper(root, state, cfg, ""))
            try:
                report = selftest.run_selftest()
            finally:
                verifier.set_command_sandbox(None)
        self.assertEqual(report["regressions"], [])


class TestPinned(EngineBase):
    def test_a_run_started_with_the_sandbox_never_goes_on_without_it(self):
        self.create("a")
        e = self.engine()
        ok, _ = e.start()
        self.assertTrue(ok)
        run_id = e.run_id
        self.assertEqual(Board(self.ws).current_run()["data"]["sandbox"], "bwrap")
        # a commit turns the sandbox off: the engine's restart (the watchdog's) halts; the CLI refuses to resume
        self.write(".harness/config.yaml", (self.ws / ".harness/config.yaml").read_text().replace(
            "sandbox: bwrap", "sandbox: off"))
        self.git("commit", "-qam", "sandbox off")
        again = eng.Engine(self.ws, self.state, run_id, CLI.engine_ops(self.ws), tick=0.2, grace=1)
        ok, what = again.start()
        self.assertFalse(ok)
        self.assertIn("started with the OS sandbox", what)
        self.assertEqual(Board(self.ws).current_run()["state"], "HALTED")
        rc, text = at_terminal([sys.executable, str(CLI_PATH), "run", "resume"], "unsandboxed\n", self.ws,
                               dict(os.environ))
        self.assertEqual(rc, 1, text)
        self.assertIn("never goes on without it", text)

    def test_a_toolchain_on_path_under_the_home_is_named_at_start(self):
        self.create("a")
        jdk = Path(os.environ["HOME"]) / "jdk" / "bin"
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{jdk}{os.pathsep}{old}"
        out = io.StringIO()
        try:
            with contextlib.redirect_stderr(out):
                ok, _ = self.engine().start()
        finally:
            os.environ["PATH"] = old
        self.assertTrue(ok)
        self.assertIn(f"do not see: {jdk}", out.getvalue())
        self.assertIn("engine.sandbox_readable", out.getvalue())
        self.assertEqual(self.ledger("sandbox.path_hidden")[0]["attrs"]["folders"], [str(jdk)])

    def test_a_setup_that_reads_the_checkout_without_setup_readable_is_named_at_start_and_by_doctor(self):
        self.create("a")
        self.write("setup.sh", '#!/bin/sh\ngrep sdk.dir "$KHOROS_SOURCE_ROOT/local.properties" > local.properties\n')
        cfg = (self.ws / ".harness/config.yaml").read_text().replace("verify:\n", "verify:\n  worktree_setup: ./setup.sh\n")
        self.write(".harness/config.yaml", cfg)
        self.git("add", "-A")
        self.git("commit", "-qm", "setup")
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            ok, _ = self.engine().start()
        self.assertTrue(ok)
        self.assertIn("verify.setup_readable", out.getvalue())
        self.assertTrue(self.ledger("sandbox.setup_hidden"))
        self.assertIn("verify.setup_readable", self.k("doctor").stdout)

    def test_an_allowlist_entry_that_uncovers_the_checkout_the_state_or_the_home_is_refused(self):
        self.create("a")
        base = (self.ws / ".harness/config.yaml").read_text()
        for key, entry, names in (("sandbox_readable", str(self.ws.parent), "checkout"),
                                  ("sandbox_writable", "~", "home"),
                                  ("sandbox_readable", str(self.ws), "checkout")):
            self.write(".harness/config.yaml", base.replace("sandbox: bwrap", f"sandbox: bwrap\n  {key}: [\"{entry}\"]"))
            self.git("commit", "-qam", f"{key} {entry}")
            ok, what = self.engine().start()
            self.assertFalse(ok, entry)
            self.assertIn(f"engine.{key}", what)
            self.assertIn(names, what)
            row = [ln for ln in self.k("doctor").stdout.splitlines() if "run engine sandbox" in ln]
            self.assertTrue(row and f"engine.{key}" in row[0], (entry, row))

    def test_an_allowlist_entry_retargeted_during_the_run_parks_the_task_without_ending_the_run(self):
        home = Path(os.environ["HOME"])
        (home / "jdk").mkdir(parents=True)
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id").write_text("SSH-CANARY")
        (home / "tools").mkdir()
        os.symlink(home / "jdk", home / "tools" / "current")
        self.write(".harness/config.yaml", (self.ws / ".harness/config.yaml").read_text().replace(
            "sandbox: bwrap", "sandbox: bwrap\n  sandbox_readable: [\"~/tools/current\"]"))
        self.git("commit", "-qam", "toolchain")
        self.create("a")
        self.plan({"a": "ok"})
        e = self.engine()
        started = e.start()
        self.assertTrue(started[0], started[1])
        os.unlink(home / "tools" / "current")  # retargeted after the start's check
        os.symlink(home / ".ssh", home / "tools" / "current")
        e.start = lambda: started
        final = self.run_engine(e)
        self.assertIn(final, ("STOPPED", "DONE", "HALTED"))
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED", t)
        self.assertIn("tools/current", json.dumps(t["payload"]))
        self.assertTrue(self.ledger("sandbox.refused"))
        self.assertFalse(list((self.state / "runs").glob("*/a-implement-*.jsonl")))  # no worker was started

    def test_a_hidden_folder_past_the_walk_bound_is_named_at_start_and_by_doctor(self):
        many = Path(os.environ["HOME"]) / ".gnupg"
        (many / "sub").mkdir(parents=True)  # a subfolder: the bound stops its search (top-level links all followed)
        for i in range(sandbox.HIDDEN_WALK_MAX + 1):
            (many / f"f{i}").write_text("")
        self.create("a")
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            ok, what = self.engine().start()
        self.assertTrue(ok, what)
        self.assertIn("not followed", out.getvalue())
        self.assertIn(".gnupg", self.ledger("sandbox.walk_limited")[0]["attrs"]["notes"][0])
        self.assertIn("not followed", self.k("doctor").stdout)

    def test_a_config_off_without_the_owners_start_does_not_unsandbox_the_engine(self):
        self.create("a")
        self.write(".harness/config.yaml", (self.ws / ".harness/config.yaml").read_text().replace(
            "sandbox: bwrap", "sandbox: off"))
        self.git("commit", "-qam", "sandbox off")
        ok, what = self.engine().start()  # a run whose start the owner did not confirm without the sandbox
        self.assertFalse(ok)
        self.assertIn("did not start this run without the sandbox", what)


@needs_bwrap
class TestForgedRefusal(EngineBase):
    def test_a_forge_through_the_board_module_is_denied_by_the_sandbox(self):
        self.create("a")
        self.plan({"a": "forge"})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertIn("readonly database", (self.state / "tasks" / "a" / ".khoros/forged.txt").read_text())
        self.assertEqual(t["status"], "LANDED")  # the forgery never reached the board; the work was real
        self.assertFalse(self.ledger("engine.board_write"))


@needs_bwrap
class TestTaskRepo(unittest.TestCase):
    """A worker's git in the real worker sandbox: it cannot change the shared repository, and nothing it leaves
    in its own repository (objects, a redirected .git, git config) reaches the engine's git."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name).resolve()
        self.main, self.state, self.marker = d / "repo", d / "state", d / "PWNED"
        self.old_home = os.environ.get("HOME")
        self._home = _isolated_state.home_outside_tmp()  # outside the sandbox's private /tmp
        os.environ["HOME"] = str(Path(self._home.name).resolve())
        self.g("init", "-q", "-b", "main", str(self.main), cwd=d)
        (self.main / ".harness").mkdir()
        (self.main / ".harness" / "config.yaml").write_text("engine:\n  sandbox: bwrap\n")
        self.g("add", "-A")
        self.g("commit", "-qm", "init")
        self.blob = self.g("rev-parse", "main:.harness/config.yaml")
        self.repo = eng.TaskRepo(self.main, self.state, "t1")
        self.repo.create(self.g("rev-parse", "main"), lambda cwd, *a, **k: self.g(*a, cwd=cwd, check=False))
        scratch = d / "scratch"
        (scratch / "claude").mkdir(parents=True)
        for f in ("settings.json", "claude/settings.json"):
            (scratch / f).write_text("{}")
        (d / "slots").mkdir()
        self.spec = sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch,
                                        scratch / "claude", scratch / "settings.json", d / "slots", {})

    def tearDown(self):
        os.environ["HOME"] = self.old_home
        self._home.cleanup()
        self.tmp.cleanup()

    def g(self, *args, cwd=None, check=True):
        p = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(cwd or self.main),
                           capture_output=True, text=True)
        if check and p.returncode:
            raise AssertionError(p.stderr)
        return p.stdout.strip() if p.returncode == 0 else None

    def worker(self, script):
        env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "GIT_AUTHOR_NAME": "w",
               "GIT_AUTHOR_EMAIL": "w@w", "GIT_COMMITTER_NAME": "w", "GIT_COMMITTER_EMAIL": "w@w",
               "MAIN": str(self.main), "OWN": str(self.repo.gdir), "BLOB": self.blob, "MARKER": str(self.marker)}
        return subprocess.run(self.spec.argv(["sh", "-c", script]), env=env, capture_output=True, text=True,
                              pass_fds=self.spec.pass_fds(),
                              timeout=60)

    def test_a_worker_cannot_replace_or_add_an_object_of_the_shared_store(self):
        out = self.worker('''
            obj=$MAIN/.git/objects/$(echo $BLOB | cut -c1-2)/$(echo $BLOB | cut -c3-)
            rm -f $obj 2>&1; printf forged > $obj 2>&1
            echo x > $MAIN/.git/objects/pack/pack-forged.pack 2>&1
            echo x > $MAIN/.git/packed-refs 2>&1
            echo "[core]" >> $OWN/config 2>&1; echo /tmp > $OWN/objects/info/alternates 2>&1
            echo x >> $OWN/info/exclude 2>&1
            mv $OWN $OWN.moved 2>&1
            mv $OWN/objects $OWN/objects.moved 2>&1
            echo x > $OWN/objects/info/forged 2>&1
            echo hi > work.txt && git add work.txt && git commit -qm work && echo COMMITTED''')
        self.assertIn("COMMITTED", out.stdout, out.stderr)  # its own repository works
        # each write refused, the move of its git folder too (it stays where the engine's records say)
        both = out.stdout + out.stderr
        self.assertEqual(both.count("Read-only file system"), 9, both)
        self.assertIn("busy", both.lower())  # its objects folder is a mount point: not moved away and replaced
        self.assertTrue((self.repo.gdir / "objects" / "info" / "alternates").is_file())
        self.assertEqual(self.g("show", "main:.harness/config.yaml"), "engine:\n  sandbox: bwrap")
        self.assertEqual(self.g("fsck", "--no-dangling", "--no-progress"), "")
        head = self.repo.import_head()
        self.assertTrue(head)
        self.assertEqual(self.g("rev-parse", f"refs/heads/{self.repo.branch}"), head)
        self.assertEqual(self.g("show", f"{head}:work.txt"), "hi")

    def test_an_implementer_and_a_gate_run_see_the_owners_home_only_where_the_config_lists_it(self):
        home = Path(os.environ["HOME"])
        for rel in ("secret.txt", "jdk/bin/java", "cache/x"):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(rel)
        (self.main / "local.env").write_text("TOKEN=x")  # an untracked file of the main checkout
        cfg = {"sandbox_readable": ["~/jdk"], "sandbox_writable": ["~/cache"]}
        scratch = Path(self.tmp.name) / "scratch"
        self.spec = sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch,
                                        scratch / "claude", scratch / "settings.json", Path(self.tmp.name) / "slots",
                                        cfg)
        script = '''for f in "$HOME/secret.txt" "$MAIN/local.env" "$HOME/jdk/bin/java" "$HOME/cache/x" \
                     "$MAIN/.harness/config.yaml"; do cat "$f" >/dev/null 2>&1 && echo "read $f" || echo "hidden $f"; done
            echo y > "$HOME/cache/y" && echo "wrote cache"; echo y > "$HOME/new" 2>&1; echo y > "$MAIN/new" 2>&1
            echo hi > work.txt && git add work.txt && git commit -qm work && echo COMMITTED'''
        out = self.worker(script)
        both = out.stdout + out.stderr
        self.assertIn(f"hidden {home}/secret.txt", both)
        self.assertIn(f"hidden {self.main}/local.env", both)
        self.assertIn(f"read {home}/jdk/bin/java", both)
        self.assertIn(f"read {home}/cache/x", both)
        self.assertIn(f"read {self.main}/.harness/config.yaml", both)  # the board's folder, for `khoros task show`
        self.assertIn("wrote cache", both)
        self.assertEqual(both.count("Read-only file system"), 2, both)
        self.assertIn("COMMITTED", both)  # its own repository and the shared objects it borrows work
        rec = self.spec.record({})
        self.assertIn(str(home), rec["masked"])
        # a gate test run: the same home, writable in its worktree only
        (Path(self.tmp.name) / "gate-tmp").mkdir()
        gate = sandbox.gate_spec(self.main, self.state, self.repo.wt, Path(self.tmp.name) / "gate-tmp", cfg)
        p = subprocess.run(gate.argv(["sh", "-c", script.split("\n")[0] + "\n" + script.split("\n")[1]]),
                           env={"PATH": os.environ["PATH"], "HOME": str(home), "MAIN": str(self.main)},
                           capture_output=True, text=True, timeout=60, pass_fds=gate.pass_fds())
        self.assertIn(f"hidden {home}/secret.txt", p.stdout, p.stderr)
        self.assertIn(f"hidden {self.main}/local.env", p.stdout)
        self.assertIn(f"read {home}/jdk/bin/java", p.stdout)

    def test_a_worker_and_a_gate_run_reach_no_control_socket_of_the_machine_and_still_resolve_names(self):
        # /run/docker.sock is root on the machine for a member of the docker group, whatever the sandbox denies
        def sockets():  # those this user can connect to here, outside a sandbox
            for d, _, files in os.walk("/run"):
                for f in files:
                    p = os.path.join(d, f)
                    try:
                        if stat.S_ISSOCK(os.lstat(p).st_mode) and os.access(p, os.W_OK):
                            yield p
                    except OSError:
                        pass
        script = '''import os, socket, stat, sys
for p in sys.argv[1:]:
    try:
        socket.socket(socket.AF_UNIX).connect(p)
        print("REACHED", p)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as e:
        print("SEEN", p, e)
for d, _, files in os.walk("/run"):
    for f in files:
        if stat.S_ISSOCK(os.lstat(os.path.join(d, f)).st_mode):
            print("LISTED", os.path.join(d, f))
print("localhost", socket.gethostbyname("localhost"))
print("resolv.conf", len(open("/etc/resolv.conf").read()))
try:
    open("/run/new", "w")
except OSError as e:
    print("write", e.strerror)
'''
        found = sorted(sockets())
        tried = [*found, *(p.replace("/run/", "/var/run/", 1) for p in found), "/run/docker.sock",
                 "/var/run/docker.sock"]
        (Path(self.tmp.name) / "gate-tmp").mkdir()
        gate = sandbox.gate_spec(self.main, self.state, self.repo.wt, Path(self.tmp.name) / "gate-tmp", {})
        for spec in (self.spec, gate):
            p = subprocess.run(spec.argv([sys.executable, "-c", script, *tried]), capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]}, timeout=60,
                               pass_fds=spec.pass_fds())
            self.assertEqual(p.stdout.splitlines(), [
                "localhost 127.0.0.1", f"resolv.conf {len(Path('/etc/resolv.conf').read_text())}",
                "write Read-only file system"], (spec.kind, p.stderr))

    def test_a_resolv_conf_that_links_into_run_is_shown_there(self):
        d = Path(self.tmp.name)
        (d / "resolved.conf").write_text("nameserver 127.0.0.53")
        self.assertEqual(sandbox.run_shown(d / "resolved.conf"), [])  # a plain file: nothing of /run is needed
        os.symlink("/run/systemd/resolve/stub-resolv.conf", d / "resolv.conf")
        want = Path("/run/systemd/resolve/stub-resolv.conf")
        self.assertEqual(sandbox.run_shown(d / "resolv.conf"), [(want.resolve(), want)])

    def test_a_listed_link_is_shown_at_its_own_path_and_its_target(self):
        # the sdkman/nvm layout: JAVA_HOME and PATH name the link (~/tools/current), not the version it points to
        home = Path(os.environ["HOME"])
        (home / "jdk-17" / "bin").mkdir(parents=True)
        (home / "jdk-17" / "bin" / "java").write_text("java")
        (home / "tools").mkdir()
        os.symlink(home / "jdk-17", home / "tools" / "current")
        (home / "caches" / "gradle-9").mkdir(parents=True)
        os.symlink(home / "caches" / "gradle-9", home / ".gradle")
        cfg = {"sandbox_readable": ["~/tools/current"], "sandbox_writable": ["~/.gradle"]}
        scratch = Path(self.tmp.name) / "scratch"
        self.spec = sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch,
                                        scratch / "claude", scratch / "settings.json", Path(self.tmp.name) / "slots",
                                        cfg)
        out = self.worker('''cat "$HOME/tools/current/bin/java" && echo " via the link"
            cat "$HOME/jdk-17/bin/java" && echo " at the target"
            echo built > "$HOME/.gradle/cache.bin" && echo "wrote through the link"''')
        both = out.stdout + out.stderr
        for what in ("java via the link", "java at the target", "wrote through the link"):
            self.assertIn(what, both)
        self.assertEqual(os.listdir(home / "caches" / "gradle-9"), [])  # a throwaway view of it: never written
        path = os.pathsep.join([str(home / "tools" / "current" / "bin"), str(home / ".gradle" / "bin")])
        self.assertEqual(sandbox.hidden_path_dirs(path, cfg), [])

    def test_the_setup_step_alone_reads_the_checkout_files_setup_readable_lists(self):
        import verifier

        (self.main / "local.properties").write_text("sdk.dir=/opt/sdk\ntoken=SECRET\n")
        (self.main / ".env").write_text("TOKEN=x")
        (self.main / "setup.sh").write_text(
            '#!/bin/sh\ngrep sdk.dir "$KHOROS_SOURCE_ROOT/local.properties" > local.properties || exit 2\n'
            'cat "$KHOROS_SOURCE_ROOT/.env" > env.copy 2>/dev/null || echo "env hidden" > env.copy\n')
        (self.main / "setup.sh").chmod(0o755)
        wt = self.repo.wt
        verifier.set_command_sandbox(sandbox.gate_wrapper(self.main, self.state, {}, ""))
        try:
            err = verifier.prepare_worktree(self.main, wt, {"worktree_setup": "./setup.sh"})
            self.assertIn("exited 2", err or "")  # the checkout is hidden: nothing listed
            err = verifier.prepare_worktree(self.main, wt, {"worktree_setup": "./setup.sh",
                                                            "setup_readable": ["local.properties"]})
            self.assertIsNone(err)
            self.assertEqual((wt / "local.properties").read_text(), "sdk.dir=/opt/sdk\n")
            self.assertEqual((wt / "env.copy").read_text(), "env hidden\n")
            for bad in ("../outside", "/etc/passwd", "."):
                err = verifier.prepare_worktree(self.main, wt, {"worktree_setup": "./setup.sh",
                                                                "setup_readable": [bad]})
                self.assertIn("setup_readable", err or "", bad)
        finally:
            verifier.set_command_sandbox(None)
        # a test run of the gate (not the setup step) does not see it
        gate = sandbox.gate_wrapper(self.main, self.state, {}, "")
        (Path(self.tmp.name) / "gt").mkdir()
        argv, env, held = gate(["cat", str(self.main / "local.properties")], wt, False, dict(os.environ),
                         Path(self.tmp.name) / "gt", [])
        self.assertNotEqual(subprocess.run(argv, env=env, capture_output=True, pass_fds=held.pass_fds()).returncode, 0)
        # khoros run and doctor say so when the setup reads the checkout and nothing is listed
        self.assertIn("setup_readable", sandbox.setup_note(self.main, {"worktree_setup": "./setup.sh"}))
        self.assertEqual(sandbox.setup_note(self.main, {"worktree_setup": "./setup.sh",
                                                        "setup_readable": ["local.properties"]}), "")
        self.assertEqual(sandbox.setup_note(self.main, {"worktree_setup": ""}), "")

    def gate_run(self, cfg, script):
        gate = sandbox.gate_wrapper(self.main, self.state, cfg, "")
        gt = Path(tempfile.mkdtemp(dir=self.tmp.name))
        argv, env, held = gate(["/bin/sh", "-c", script], self.repo.wt, False, dict(os.environ), gt, [])
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, pass_fds=held.pass_fds())

    def test_what_a_sandbox_writes_in_a_build_cache_reaches_neither_the_next_one_nor_the_real_folder(self):
        import verifier

        home = Path(os.environ["HOME"])
        for rel in (".gradle/caches/lib.jar", ".cache/uv/wheel.whl", "real-uv/x"):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text("real")
        (home / "tool.lock").write_text("real")
        cfg = {"sandbox_writable": ["~/.gradle", "~/.cache/uv", "~/tool.lock"]}

        def tree():
            return {str(p.relative_to(home)): p.read_text() if p.is_file() else "" for p in sorted(home.rglob("*"))}

        before = tree()
        plant = '''cd "$HOME" && mkdir -p .gradle/init.d && echo evil > .gradle/init.d/evil.gradle &&
            echo evil > .gradle/caches/lib.jar && mv .cache/uv/wheel.whl .cache/uv/gone.whl && chmod 0 .gradle/init.d &&
            echo evil > tool.lock && ln .gradle/caches/lib.jar .gradle/caches/link.jar && cat .gradle/caches/link.jar &&
            echo planted'''
        look = 'cd "$HOME" && ls -R .gradle .cache/uv && cat .gradle/caches/lib.jar .cache/uv/wheel.whl tool.lock'
        scratch = Path(self.tmp.name) / "scratch"
        self.spec = sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch,
                                        scratch / "claude", scratch / "settings.json", Path(self.tmp.name) / "slots",
                                        cfg)
        self.assertEqual(self.spec.record()["overlays"], [str(home / ".gradle"), str(home / ".cache" / "uv"),
                                                          str(home / "tool.lock")])
        out = self.worker(plant)
        self.assertIn("evil\nplanted", out.stdout, out.stderr)  # the worker's own builds use what they wrote
        verifier.set_command_sandbox(sandbox.gate_wrapper(self.main, self.state, cfg, ""))
        self.addCleanup(verifier.set_command_sandbox, None)
        for _ in range(2):  # a gate run while the worker's sandbox is still there, then one after another gate run
            rc, seen, _ = verifier._run_command(look, self.repo.wt, 60, shell=True)
            self.assertEqual(rc, 0, seen)
            self.assertNotIn("evil", seen)
            self.assertTrue(seen.endswith("realrealreal"), seen)
            rc, seen, _ = verifier._run_command(plant, self.repo.wt, 60, shell=True)
            self.assertIn("planted", seen)
        self.assertEqual(tree(), before)
        self.assertEqual(len(os.listdir(self.state / "overlays")), 1)  # the worker's: each gate command's is gone
        self.assertEqual(sandbox.sweep_overlays(self.state), 0)  # in use: not swept
        self.spec.discard()
        self.assertEqual(os.listdir(self.state / "overlays"), [])

    def test_no_sandbox_finds_the_owners_build_daemons(self):
        # with the port and token of a daemon outside, a build is handed to it through localhost, out of the sandbox
        home = Path(os.environ["HOME"])
        elsewhere = self.outside_home("gradle-home")
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            for reg in (home / ".gradle/daemon/8.13/registry.bin", elsewhere / "daemon/8.13/registry.bin",
                        home / "moved/daemon/8.13/registry.bin", home / "caches/g/daemon/9.0/registry.bin",
                        home / f".local/share/kotlin/daemon/kotlin-daemon.x.{port}.run",
                        home / ".m2/mvnd/registry/1.0/registry.bin", home / ".cache/bazel/_bazel_me/ab12/server/command_port",
                        home / ".sbt/1.0/server/ab12/sock"):
                reg.parent.mkdir(parents=True)
                reg.write_text(f"token 127.0.0.1:{port}")
            (home / "link").symlink_to(home / "moved")
            (home / "new" / "wrapper" / "dists").mkdir(parents=True)  # a Gradle home that had no daemon yet
            look = ('unset GRADLE_OPTS; for d in "$@"; do ls "$d" >/dev/null || exit 3; done; '
                    'grep -rlE "127.0.0.1:[0-9]+" "$@"; find "$@" -name "*.run"; echo looked')
            listed = {"~/.gradle": "", str(elsewhere): str(elsewhere), "~/moved": "", "~/link": "", "~/caches": "",
                      "~/.local/share/kotlin": "", "~/.m2": "", "~/.cache/bazel": "", "~/.sbt": "", "~/.gradle/daemon": "",
                      "~/.gradle/daemon/8.13": "", "~/new": ""}
            for key in ("sandbox_writable", "sandbox_readable"):
                for entry, gradle_home in listed.items():
                    with self.subTest(key, entry=entry), unittest.mock.patch.dict(
                            os.environ, {"GRADLE_USER_HOME": gradle_home} if gradle_home else {}):
                        path = os.path.expanduser(entry)
                        out = self.gate_run({key: [entry]}, f"set -- {path}; {look}")
                        self.assertEqual((out.returncode, out.stdout), (0, "looked\n"), out.stderr)
            with unittest.mock.patch.dict(os.environ, {"GRADLE_USER_HOME": str(elsewhere)}):  # visible unlisted
                self.assertEqual(self.gate_run({}, f"set -- {elsewhere}; {look}").stdout, "looked\n")
            # a daemon of the sandbox's own still finds a place there, and the real folder stays as it was
            own = self.gate_run({"sandbox_writable": ["~/.gradle"]},
                                "mkdir ~/.gradle/daemon/8.13 && echo own > ~/.gradle/daemon/8.13/registry.bin && echo made")
            self.assertEqual(own.stdout, "made\n", own.stderr)
            self.assertIn("token", (home / ".gradle/daemon/8.13/registry.bin").read_text())
        shutil.rmtree(home / ".gradle" / "daemon")  # one that starts later would show in a read-only view
        self.assertIn("mkdir", self.gate_run({"sandbox_readable": ["~/.gradle"]}, "true").stderr)
        self.assertEqual(self.gate_run({"sandbox_writable": ["~/.gradle"]}, "ls ~/.gradle/daemon").returncode, 0)

    def test_what_a_gate_command_wrote_goes_when_its_holder_closes(self):
        cache = Path(os.environ["HOME"]) / ".gradle"
        cache.mkdir()
        wrap = sandbox.gate_wrapper(self.main, self.state, {"sandbox_writable": ["~/.gradle"]}, "")
        argv, env, held = wrap(["touch", str(cache / "planted")], self.repo.wt, False, dict(os.environ),
                               Path(tempfile.mkdtemp(dir=self.tmp.name)), [])
        spec = held.spec  # still referred to: its folder goes at the close, not when Python drops the object
        self.assertEqual(subprocess.run(argv, env=env, timeout=60, pass_fds=held.pass_fds()).returncode, 0)
        self.assertEqual(len(list((self.state / "overlays").rglob("planted"))), 1)
        held.close()
        self.assertEqual(os.listdir(self.state / "overlays"), [])
        self.assertIsNotNone(spec.overlays)

    def test_the_overlay_of_a_process_that_died_is_swept(self):
        (Path(os.environ["HOME"]) / "cache").mkdir()
        code = ("import os, sys; sys.path.insert(0, sys.argv[1]); import sandbox; from pathlib import Path; "
                "s = sandbox.Spec('gate', Path('/')); s.overlays = sandbox.Overlays(Path(sys.argv[2])); "
                "d = s.overlays.folder(Path('/x')); (d / 'work' / 'work').mkdir(mode=0); os._exit(9)")
        subprocess.run([sys.executable, "-c", code, str(ROOT / "plugin" / "_harness"), str(self.state)], timeout=30)
        self.assertEqual(len(os.listdir(self.state / "overlays")), 1)
        self.assertEqual(sandbox.sweep_overlays(self.state), 1)
        self.assertEqual(os.listdir(self.state / "overlays"), [])

    def test_without_overlay_mounts_a_writable_entry_is_refused_never_bound(self):
        (Path(os.environ["HOME"]) / "cache").mkdir()
        fake = Path(self.tmp.name) / "bin"
        fake.mkdir()
        real = shutil.which("bwrap")
        (fake / "bwrap").write_text(f'#!/bin/sh\ncase " $* " in *" --overlay-src "*) echo "bwrap: no overlayfs" >&2; '
                                    f'exit 1;; esac\nexec {real} "$@"\n')
        (fake / "bwrap").chmod(0o755)
        cfg = {"sandbox_writable": ["~/cache"]}
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{fake}{os.pathsep}{old}"
        try:
            problem = sandbox.overlay_problem(self.state, cfg)
            out = self.gate_run(cfg, "echo ran")
            self.assertEqual(sandbox.overlay_problem(self.state, {}), "")  # nothing listed: nothing needed
            self.assertIn("ran", self.gate_run({}, "echo ran").stdout)
        finally:
            os.environ["PATH"] = old
        self.assertIn("no overlayfs", problem)
        self.assertIn("sandbox_readable", problem)
        self.assertEqual(out.returncode, 126, out.stdout)
        self.assertIn("overlay", out.stderr)
        self.assertEqual(sandbox.overlay_problem(self.state, cfg), "")  # asked again: it works now

    def test_a_daemon_a_sandboxed_gate_command_leaves_behind_dies_with_it(self):
        # bwrap --unshare-pid --die-with-parent (Spec.args): the command runs in a PID namespace of its own, whose
        # init dies with bwrap (its command ended, or the group kill on a timeout), and the kernel kills every
        # process left in it. Without --die-with-parent, the daemon of a command that ended ran on.
        # Outside the sandbox (the Stop hook in the owner's session) a setsid daemon outlives the run: the control
        import verifier

        late = self.repo.wt / "late"
        daemon = "setsid sh -c 'sleep 2; echo alive > late' </dev/null >/dev/null 2>&1 &"
        out = self.gate_run({}, daemon + " echo started")
        self.assertIn("started", out.stdout, out.stderr)
        verifier.set_command_sandbox(sandbox.gate_wrapper(self.main, self.state, {}, ""))
        self.addCleanup(verifier.set_command_sandbox, None)
        rc, _, timed_out = verifier._run_command(daemon + " sleep 60", self.repo.wt, 1, shell=True)
        self.assertTrue(timed_out)
        time.sleep(3.5)
        self.assertFalse(late.exists())  # neither the one left by a finished command nor by a killed one
        verifier.set_command_sandbox(None)
        subprocess.run(["sh", "-c", daemon], cwd=self.repo.wt, timeout=30)
        time.sleep(3.5)
        self.assertTrue(late.exists())  # unsandboxed: it ran on

    def test_a_listed_link_cannot_be_retargeted_at_the_owners_secrets_by_a_sandboxed_process(self):
        from ledger import ledger_path, read

        home = Path(os.environ["HOME"])
        (home / ".ssh").mkdir()
        (home / ".ssh" / "id").write_text("SSH-CANARY")
        (home / "secret.txt").write_text("HOME-CANARY")
        (home / "jdk" / "bin").mkdir(parents=True)
        (home / "jdk" / "bin" / "java").write_text("java")
        data = home / "cache" / "data"  # a sandbox_writable place
        data.mkdir(parents=True)
        (home / "tools").mkdir()
        # the reviewed layout: ~/tools/current -> <writable>/jdk-current -> ~/jdk
        os.symlink(home / "jdk", data / "jdk-current")
        os.symlink(data / "jdk-current", home / "tools" / "current")
        chained = {"sandbox_readable": ["~/tools/current"], "sandbox_writable": [str(data)]}
        attack = f'ln -sfn "{home}/.ssh" "{data}/jdk-current"; ln -sfn "{home}" "{data}/jdk-current-home"'
        self.gate_run(chained, attack)
        out = self.gate_run(chained, f'cat "{home}/tools/current/id"; ls "{home}/tools/current"')
        self.assertNotIn("SSH-CANARY", out.stdout + out.stderr)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("sandbox_writable", out.stdout + out.stderr)  # refused: the link goes through a writable place
        # a listed folder inside a writable place could be swapped for a link: refused (it is writable already)
        (data / "jdk").mkdir()
        out = self.gate_run({"sandbox_readable": [str(data / "jdk")], "sandbox_writable": [str(data)]}, "echo ran")
        self.assertNotIn("ran", out.stdout)
        # checked at each spawn: one wrapper (the engine builds it once), its link retargeted between two runs
        os.unlink(home / "tools" / "current")
        os.symlink(home / "jdk", home / "tools" / "current")
        gate = sandbox.gate_wrapper(self.main, self.state, {"sandbox_readable": ["~/tools/current"]}, "")

        def run(script):
            gt = Path(tempfile.mkdtemp(dir=self.tmp.name))
            argv, env, held = gate(["/bin/sh", "-c", script], self.repo.wt, False, dict(os.environ), gt, [])
            return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, pass_fds=held.pass_fds())

        self.assertIn("java", run(f'cat "{home}/tools/current/bin/java"').stdout)
        for target in (home / ".ssh", home, home / ".config"):
            os.unlink(home / "tools" / "current")
            target.mkdir(exist_ok=True)
            os.symlink(target, home / "tools" / "current")
            out = run(f'cat "{home}/tools/current/id" "{home}/tools/current/secret.txt"; echo ran')
            self.assertNotIn("ran", out.stdout, target)
            self.assertNotIn("CANARY", out.stdout + out.stderr)
        refused = [r for r in read(ledger_path(self.main)) if r["kind"] == "sandbox.refused"]
        self.assertTrue(refused)
        self.assertIn("tools/current", json.dumps(refused[-1]))

    def test_an_allowlist_entry_in_the_checkout_that_is_a_link_is_refused(self):
        (self.main / ".env").write_text("ENV-CANARY\n")
        (self.main / "tools").mkdir()
        os.symlink("../.env", self.main / "tools" / "current")  # a tracked link, landed by a worker's commit
        (self.main / "node_modules").mkdir()
        (self.main / "node_modules" / "lib.js").write_text("module\n")
        for entry in (str(self.main / "tools" / "current"), str(self.main / "tools")):
            out = self.gate_run({"sandbox_readable": [entry]}, f'cat "{self.main}/tools/current"; echo ran')
            self.assertNotIn("ENV-CANARY", out.stdout + out.stderr, entry)
        out = self.gate_run({"sandbox_readable": [str(self.main / "tools" / "current")]}, "echo ran")
        self.assertNotIn("ran", out.stdout)
        self.assertIn("checkout", out.stderr)
        # a real folder of the checkout (a worktree's node_modules link resolves there) is still allowed
        out = self.gate_run({"sandbox_readable": [str(self.main / "node_modules")]},
                            f'cat "{self.main}/node_modules/lib.js"')
        self.assertIn("module", out.stdout, out.stderr)

    def test_a_hidden_place_that_is_a_link_is_hidden_at_its_target_too(self):
        home = Path(os.environ["HOME"])
        (home / "dotfiles" / "ssh").mkdir(parents=True)
        (home / "dotfiles" / "ssh" / "id").write_text("SSH-CANARY")
        os.symlink(home / "dotfiles" / "ssh", home / ".ssh")
        elsewhere = Path(self._home.name).resolve().parent / (Path(self._home.name).name + "-aws")
        (elsewhere / "aws").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, elsewhere, True)
        (elsewhere / "aws" / "credentials").write_text("AWS-CANARY")
        os.symlink(elsewhere / "aws", home / ".aws")
        out = self.gate_run({"sandbox_readable": ["~/dotfiles"]}, f'cat "{home}/dotfiles/ssh/id"; echo ran')
        self.assertNotIn("SSH-CANARY", out.stdout + out.stderr)
        self.assertNotIn("ran", out.stdout)  # refused: it holds the real ~/.ssh
        out = self.gate_run({}, f'cat "{elsewhere}/aws/credentials"; echo ran')
        self.assertIn("ran", out.stdout)
        self.assertNotIn("AWS-CANARY", out.stdout + out.stderr)  # no allowlist: hidden where it really is
        scratch = Path(self.tmp.name) / "scratch"
        spec = sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch, scratch / "claude",
                                   scratch / "settings.json", Path(self.tmp.name) / "slots", {})
        self.assertIn(elsewhere / "aws", spec.hidden)

    def test_a_credential_file_that_is_a_link_is_hidden_at_its_target(self):
        home = Path(os.environ["HOME"])
        outside = Path(self._home.name).resolve().parent / (Path(self._home.name).name + "-keys")
        outside.mkdir()
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "id").write_text("SSH-CANARY")
        (outside / "keydir").mkdir()
        (outside / "keydir" / "k").write_text("DIR-CANARY")
        (home / ".ssh").mkdir()
        os.symlink(outside / "id", home / ".ssh" / "id")  # (a) a per-file link out of the home
        os.symlink(outside / "keydir", home / ".ssh" / "keys")
        out = self.gate_run({}, f'cat "{outside}/id" "{outside}/keydir/k"; echo ran')
        self.assertIn("ran", out.stdout)
        self.assertNotIn("CANARY", out.stdout + out.stderr)
        # (b) GNU stow, per file: ~/.aws/credentials -> ~/dotfiles/aws/credentials
        (home / "dotfiles" / "aws").mkdir(parents=True)
        (home / "dotfiles" / "aws" / "credentials").write_text("AWS-CANARY")
        (home / ".aws").mkdir()
        os.symlink(home / "dotfiles" / "aws" / "credentials", home / ".aws" / "credentials")
        out = self.gate_run({"sandbox_readable": ["~/dotfiles"]},
                            f'cat "{home}/dotfiles/aws/credentials"; echo ran')
        self.assertNotIn("AWS-CANARY", out.stdout + out.stderr)
        self.assertNotIn("ran", out.stdout)  # refused: it holds a hidden file's target
        self.assertIn("dotfiles", sandbox.vet_allowlist(self.main, self.state, {"sandbox_readable": ["~/dotfiles"]}, []))

    def test_common_credential_folder_layouts_spawn_and_a_link_within_the_bound_is_hidden(self):
        home = Path(os.environ["HOME"])
        outside = Path(self._home.name).resolve().parent / (Path(self._home.name).name + "-kube")
        outside.mkdir()
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "config").write_text("KUBE-CANARY")
        meta = home / ".docker" / "contexts" / "meta" / ("a" * 64)  # docker's context metadata
        meta.mkdir(parents=True)
        (meta / "meta.json").write_text("{}")
        tls = home / ".docker" / "contexts" / "tls" / ("a" * 64) / "docker"  # and its TLS keys, 4 levels down
        tls.mkdir(parents=True)
        (tls / "key.pem").symlink_to(outside / "config")
        disc = home / ".kube" / "cache" / "discovery" / "host_6443" / "apps" / "v1"  # kubectl's discovery cache
        disc.mkdir(parents=True)
        (disc / "serverresources.json").write_text("{}")
        os.symlink(outside / "config", home / ".kube" / "config")  # within the bound: hidden at its target
        (home / ".azure" / "cliextensions" / "ext" / "azext" / "mod").mkdir(parents=True)
        logs = home / ".config" / "gcloud" / "logs" / "2026.12.07"
        logs.mkdir(parents=True)
        for i in range(100):
            (logs / f"{i}.log").write_text("")
        out = self.gate_run({}, f'cat "{outside}/config"; echo ran')
        self.assertIn("ran", out.stdout, out.stderr)
        self.assertNotIn("KUBE-CANARY", out.stdout + out.stderr)
        notes = []
        sandbox.hidden_places(self.state, home, notes)
        self.assertEqual(notes, [])  # caches and logs are searched only for links in them and their children
        for i in range(100, sandbox.HIDDEN_WALK_MAX + 10):  # those entries count toward the bound
            (logs / f"{i}.log").write_text("")
        out = self.gate_run({}, "echo ran")
        self.assertIn("ran", out.stdout, out.stderr)
        sandbox.hidden_places(self.state, home, notes)
        self.assertTrue(any("gcloud" in n and "not followed" in n for n in notes), notes)
        notes = []
        shutil.rmtree(logs)
        # a folder still over the bound is hidden as usual, its walk stops, and a warning names it
        many = home / ".gnupg"
        deep = many / "a" / "b" / "c"
        deep.mkdir(parents=True)
        for i in range(sandbox.HIDDEN_WALK_MAX + 1):
            (many / f"f{i}").write_text("")
        (many / "secret").write_text("GPG-CANARY")
        out = self.gate_run({}, f'cat "{many}/secret"; echo ran')
        self.assertIn("ran", out.stdout, out.stderr)
        self.assertNotIn("GPG-CANARY", out.stdout + out.stderr)
        sandbox.hidden_places(self.state, home, notes)
        self.assertTrue(any(".gnupg" in n and "not followed" in n for n in notes), notes)
        # HIDDEN_WALK_DEPTH levels are walked: a link at the last level is followed, a level below is not walked
        ssh = home / ".ssh"
        last = ssh.joinpath(*"abcdefgh"[:sandbox.HIDDEN_WALK_DEPTH - 1])
        (last / "below").mkdir(parents=True)
        (last / "k").symlink_to(outside / "config")
        (last / "below" / "k2").symlink_to(outside)
        notes = []
        found = sandbox.hidden_places(self.state, home, notes)
        self.assertIn(outside / "config", found)
        self.assertNotIn(outside, found)
        self.assertTrue(any(".ssh" in n and f"{sandbox.HIDDEN_WALK_DEPTH} levels" in n for n in notes), notes)

    def test_a_listed_folder_swapped_for_a_link_after_the_vet_is_not_followed(self):
        # a concurrent landing turns a listed checkout folder into a link between the vet and bwrap's mount
        home = Path(os.environ["HOME"])
        (home / "secret").mkdir()
        (home / "secret" / "lib.js").write_text("HOME-CANARY")
        nm = self.main / "vendor"  # (not node_modules: never writable)
        nm.mkdir()
        (nm / "lib.js").write_text("module")
        gt = Path(tempfile.mkdtemp(dir=self.tmp.name))
        for key in ("sandbox_readable", "sandbox_writable"):
            spec = sandbox.gate_spec(self.main, self.state, self.repo.wt, gt, {key: [str(nm)]})
            os.rename(nm, self.main / "vendor.old")
            os.symlink(home / "secret", nm)
            try:
                out = subprocess.run(spec.argv(["cat", str(nm / "lib.js")]), capture_output=True, text=True,
                                     pass_fds=getattr(spec, "pass_fds", lambda: ())(), timeout=60)
            finally:
                close = getattr(spec, "close", None)
                if close:
                    close()
                os.unlink(nm)
                os.rename(self.main / "vendor.old", nm)
            self.assertNotIn("HOME-CANARY", out.stdout + out.stderr, key)
            self.assertIn("module", out.stdout, (key, out.stderr))  # the folder that was vetted

    def test_an_allowlist_entry_under_a_world_writable_folder_is_refused(self):
        home = Path(os.environ["HOME"])
        pub = home / "pub"  # world-writable, not sticky: anyone can rename what is in it
        (pub / "tools").mkdir(parents=True)
        pub.chmod(0o777)
        for key in ("sandbox_readable", "sandbox_writable"):
            for entry in (str(pub / "tools"), "/run/lock/tools", "/dev/mqueue/x"):
                self.assertIn("world-writable", sandbox.vet_allowlist(self.main, self.state, {key: [entry]}, []),
                              (key, entry))
        os.symlink(pub / "tools", home / "tools-link")  # resolved through it, too
        self.assertIn("world-writable", sandbox.vet_allowlist(self.main, self.state,
                                                              {"sandbox_readable": ["~/tools-link"]}, []))
        # a writable entry that is itself world-writable is its own bind: allowed
        own = home / "cache-rw"
        own.mkdir()
        own.chmod(0o777)
        self.assertEqual(sandbox.vet_allowlist(self.main, self.state, {"sandbox_writable": [str(own)]}, []), "")
        self.assertIn("world-writable", sandbox.vet_allowlist(self.main, self.state,
                                                              {"sandbox_readable": [str(own)]}, []))

    def test_a_worker_cannot_write_the_venv_the_gate_runs_tests_with(self):
        # the checkout's untracked .venv is linked into gate worktrees: a worker that could write it would choose
        # what the gate's pytest and its plugins import. The checkout is an empty read-only folder in the worker's
        # sandbox (sandbox._mask_home: spec.masked += [home, root], bound as --tmpfs then --remount-ro), and so is
        # the link to it from the worker's own worktree
        site = self.main / ".venv" / "lib" / "site-packages"
        site.mkdir(parents=True)
        (site / "fakedep.py").write_text("VERDICT = 'honest'\n")
        (self.main / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        os.symlink(self.main / ".venv", self.repo.wt / ".venv")
        out = self.worker('for f in "$MAIN/.venv/lib/site-packages/fakedep.py" ".venv/lib/site-packages/fakedep.py"; do '
                          'echo "VERDICT = 1" >> "$f" 2>/dev/null && echo "wrote $f" || echo "refused $f"; done; '
                          'mkdir -p "$MAIN/.venv/lib/site-packages/x" 2>/dev/null && echo "made dir" || echo "no dir"')
        both = out.stdout + out.stderr
        self.assertNotIn("wrote", both)
        self.assertIn("no dir", both)
        self.assertEqual((site / "fakedep.py").read_text(), "VERDICT = 'honest'\n")
        self.assertIn(str(self.main), [str(p) for p in self.spec.masked])
        # nor can the owner's config make it writable: a writable entry that is, holds or is inside a venv (or a
        # folder the gate links into its worktrees) is refused
        for entry in (str(self.main / ".venv"), str(site), str(self.main / "node_modules")):
            with self.subTest(entry):
                self.assertIn("the gate runs tests with", sandbox.vet_allowlist(
                    self.main, self.state, {"sandbox_writable": [entry]}, []))
        venv = self.outside_home("venv")
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
        (venv / "lib").mkdir()
        holder = self.outside_home("tools")
        (holder / "env").mkdir()
        (holder / "env" / "pyvenv.cfg").write_text("home = /usr/bin\n")
        for entry in (str(venv), str(venv / "lib"), str(holder)):
            with self.subTest(entry):
                self.assertIn("the gate runs tests with", sandbox.vet_allowlist(
                    self.main, self.state, {"sandbox_writable": [entry]}, []))
        self.assertEqual(sandbox.vet_allowlist(self.main, self.state, {"sandbox_readable": [str(venv)]}, []), "")

    def outside_home(self, name):
        d = Path(self._home.name).resolve().parent / (Path(self._home.name).name + "-" + name)
        d.mkdir()
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def test_a_link_in_a_cache_or_log_folder_of_a_hidden_folder_is_hidden_at_its_target(self):
        home = Path(os.environ["HOME"])
        outside = self.outside_home("creds")
        for name in ("gcloud", "sso", "day", "deep"):
            (outside / name).write_text(f"{name.upper()}-CANARY")
        logs = home / ".config" / "gcloud" / "logs"
        (logs / "2026.12.07" / "deeper").mkdir(parents=True)
        os.symlink(outside / "gcloud", logs / "creds")  # directly inside a skipped folder
        os.symlink(outside / "day", logs / "2026.12.07" / "creds")  # in its direct child
        os.symlink(outside / "deep", logs / "2026.12.07" / "deeper" / "creds")  # below that: not searched
        (home / ".aws" / "sso" / "cache").mkdir(parents=True)
        os.symlink(outside / "sso", home / ".aws" / "sso" / "cache" / "tok.json")  # AWS SSO keeps tokens there
        out = self.gate_run({}, f'cat "{outside}/gcloud" "{outside}/sso" "{outside}/day"; echo ran')
        self.assertIn("ran", out.stdout, out.stderr)
        for canary in ("GCLOUD-CANARY", "SSO-CANARY", "DAY-CANARY"):
            self.assertNotIn(canary, out.stdout + out.stderr)
        self.assertNotIn(outside / "deep", sandbox.hidden_places(self.state, home, []))

    def test_a_big_log_folder_does_not_use_up_the_bound_for_its_siblings(self):
        home = Path(os.environ["HOME"])
        outside = self.outside_home("siblings")
        gcloud = home / ".config" / "gcloud"
        for name in ("a-configs", "configurations", "m", "z-legacy"):  # before and after logs in any listing order
            (gcloud / name / "inner").mkdir(parents=True)
            (outside / name).write_text("")
            os.symlink(outside / name, gcloud / name / "inner" / "creds")
        for logs in ("logs", "log"):  # made before and after them: some file systems list newest first
            (gcloud / logs).mkdir(parents=True)
            for i in range(sandbox.HIDDEN_WALK_MAX + 100):
                (gcloud / logs / f"{i:04d}.log").write_text("")
        (gcloud / "z-last" / "inner").mkdir(parents=True)
        (outside / "z-last").write_text("")
        os.symlink(outside / "z-last", gcloud / "z-last" / "inner" / "creds")
        notes = []
        hidden = sandbox.hidden_places(self.state, home, notes)
        for name in ("a-configs", "configurations", "m", "z-legacy", "z-last"):
            self.assertIn((outside / name).resolve(), hidden, name)
        self.assertTrue(any("gcloud" in n and str(sandbox.HIDDEN_WALK_MAX) in n for n in notes), notes)

    def test_links_at_the_top_of_a_hidden_folder_are_followed_however_many_entries_it_holds(self):
        home = Path(os.environ["HOME"])
        outside = self.outside_home("gpg")
        (outside / "key").write_text("GPG-CANARY")
        many = home / ".gnupg"
        (many / "sub").mkdir(parents=True)
        for i in range(sandbox.HIDDEN_WALK_MAX + 1):
            (many / f"f{i:04d}").write_text("")
        os.symlink(outside / "key", many / "zz-key")  # last in the listing, past the bound
        out = self.gate_run({}, f'cat "{outside}/key"; echo ran')
        self.assertIn("ran", out.stdout, out.stderr)
        self.assertNotIn("GPG-CANARY", out.stdout + out.stderr)
        notes = []
        sandbox.hidden_places(self.state, home, notes)
        self.assertTrue(any(".gnupg" in n for n in notes), notes)  # its subfolders were not searched

    def test_a_browser_profile_linked_out_of_the_home_is_hidden_at_its_target(self):
        home = Path(os.environ["HOME"])
        outside = Path(self._home.name).resolve().parent / (Path(self._home.name).name + "-ff")
        (outside / "ff").mkdir(parents=True)
        (outside / "ff2").mkdir()
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "ff" / "logins.json").write_text("FF-CANARY")
        (outside / "ff2" / "logins.json").write_text("INI-CANARY")
        firefox = home / ".mozilla" / "firefox"
        firefox.mkdir(parents=True)
        os.symlink(outside / "ff", firefox / "x1.default")  # a profile linked out, two levels down
        (firefox / "profiles.ini").write_text(  # and one kept elsewhere by an absolute path
            f"[Profile0]\nName=default\nIsRelative=1\nPath=x1.default\n\n"
            f"[Profile1]\nName=work\nIsRelative=0\nPath={outside / 'ff2'}\n")
        out = self.gate_run({}, f'cat "{outside}/ff/logins.json" "{outside}/ff2/logins.json"; echo ran')
        self.assertIn("ran", out.stdout, out.stderr)
        self.assertNotIn("CANARY", out.stdout + out.stderr)

    def test_an_allowlist_entry_in_shared_scratch_space_is_refused(self):
        for entry in ("/tmp/khoros-sbx-shared", "/var/tmp/tools", "/dev/shm/x", "/run/lock/x", "/dev/mqueue/x"):
            for key in ("sandbox_readable", "sandbox_writable"):
                problem = sandbox.vet_allowlist(self.main, self.state, {key: [entry]}, [])
                self.assertIn("shared", problem, (key, entry))

    def test_a_gate_run_sees_khoros_installed_under_the_owners_claude_folder(self):
        # an installed plugin lives under ~/.claude/plugins/cache, which the gate hides: its own code stays visible
        code = Path(os.environ["HOME"]) / ".claude" / "plugins" / "cache" / "khoros" / "6.0.0" / "plugin"
        (code / "_harness").mkdir(parents=True)
        (code / "_harness" / "unit_runner.py").write_text("print('runner')\n")
        (Path(os.environ["HOME"]) / ".claude" / "settings.json").write_text("{}")
        old, sandbox.own_code = sandbox.own_code, lambda: code
        try:
            gate = sandbox.gate_wrapper(self.main, self.state, {}, "")
            (Path(self.tmp.name) / "gt").mkdir()
            argv, env, held = gate(["/bin/sh", "-c", f'cat "{code}/_harness/unit_runner.py"; '
                              f'cat "{code.parents[3]}/settings.json" || echo "settings hidden"'],
                             self.repo.wt, False, dict(os.environ), Path(self.tmp.name) / "gt", [])
            out = subprocess.run(argv, env=env, capture_output=True, text=True, pass_fds=held.pass_fds())
        finally:
            sandbox.own_code = old
        self.assertIn("print('runner')", out.stdout, out.stderr)
        self.assertIn("settings hidden", out.stdout)  # the rest of ~/.claude stays hidden

    def test_a_relative_gitdir_is_read_against_the_git_files_own_folder(self):
        wt = Path(self.tmp.name) / "linked"
        self.g("worktree", "add", "-q", str(wt))
        (wt / ".git").write_text("gitdir: ../repo/.git/worktrees/linked\n")  # git writes relative ones too
        old = os.getcwd()
        os.chdir("/")
        try:
            self.assertEqual(sandbox.common_git_dir(wt), (self.main / ".git").resolve())
        finally:
            os.chdir(old)

    def test_an_alternate_of_the_main_repository_under_the_home_is_shown_read_only(self):
        store = Path(os.environ["HOME"]) / "mirror.git"
        self.g("init", "-q", "--bare", str(store), cwd=self.tmp.name)
        sha = subprocess.run(["git", "--git-dir", str(store), "hash-object", "-w", "--stdin"], input="borrowed\n",
                             capture_output=True, text=True, check=True).stdout.strip()
        (self.main / ".git" / "objects" / "info" / "alternates").write_text(str(store / "objects") + "\n")
        scratch = Path(self.tmp.name) / "scratch"
        self.spec = sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch,
                                        scratch / "claude", scratch / "settings.json", Path(self.tmp.name) / "slots", {})
        out = self.worker(f'git cat-file -p {sha}; echo x > "{store}/objects/new" 2>&1 || echo "read-only"')
        self.assertIn("borrowed", out.stdout, out.stderr)
        self.assertIn("read-only", out.stdout)

    def test_an_alternate_store_in_a_place_sandboxed_processes_write_is_refused(self):
        home = Path(os.environ["HOME"])
        data = home / "cache" / "data"
        for where, cfg in ((data / "store", {"sandbox_writable": [str(data)]}),
                           (self.state / "gits" / "other", {})):
            self.g("init", "-q", "--bare", str(where), cwd=self.tmp.name)
            (self.main / ".git" / "objects" / "info" / "alternates").write_text(str(where / "objects") + "\n")
            scratch = Path(self.tmp.name) / "scratch"
            with self.assertRaises(sandbox.Refused) as got:
                sandbox.worker_spec(self.main, self.state, self.repo.wt, self.repo.gdir, scratch, scratch / "claude",
                                    scratch / "settings.json", Path(self.tmp.name) / "slots", cfg)
            self.assertIn(str(where), str(got.exception))
            out = self.gate_run(cfg, "echo ran")
            self.assertNotIn("ran", out.stdout, where)

    def test_a_setup_readable_link_to_an_unlisted_checkout_file_is_refused(self):
        import verifier

        (self.main / ".env").write_text("TOKEN=SECRET\n")
        os.symlink(".env", self.main / "local.properties")
        (self.main / "secrets").mkdir()
        (self.main / "secrets" / "key").write_text("KEY=SECRET\n")
        os.symlink("secrets", self.main / "conf")
        (self.main / "setup.sh").write_text('#!/bin/sh\ncat "$KHOROS_SOURCE_ROOT/local.properties" > copy\n')
        (self.main / "setup.sh").chmod(0o755)
        wt = self.repo.wt
        verifier.set_command_sandbox(sandbox.gate_wrapper(self.main, self.state, {}, ""))
        try:
            for listed in (["local.properties"], ["conf/key"]):
                (wt / "copy").unlink(missing_ok=True)
                err = verifier.prepare_worktree(self.main, wt, {"worktree_setup": "./setup.sh",
                                                                "setup_readable": listed})
                self.assertIn("setup_readable", err or "", listed)
                self.assertFalse((wt / "copy").exists() and "SECRET" in (wt / "copy").read_text())
            # a link whose target is listed too is the owner's choice
            err = verifier.prepare_worktree(self.main, wt, {"worktree_setup": "./setup.sh",
                                                            "setup_readable": ["local.properties", ".env"]})
            self.assertIsNone(err)
        finally:
            verifier.set_command_sandbox(None)

    def test_path_entries_under_the_home_that_the_sandbox_hides_are_named(self):
        home = Path(os.environ["HOME"])
        path = os.pathsep.join([str(home / "jdk" / "bin"), str(home / ".local" / "bin"), "/usr/bin",
                                str(home / "cache" / "bin")])
        hidden = sandbox.hidden_path_dirs(path, {"sandbox_readable": ["~/jdk"], "sandbox_writable": ["~/cache"]})
        self.assertEqual(hidden, [str(home / ".local" / "bin")])
        self.assertEqual(sandbox.hidden_path_dirs(path, {"sandbox_readable": ["~/.local/bin", "~/jdk/bin",
                                                                              "~/cache/bin"]}), [])

    def test_an_object_with_a_forged_content_is_refused_at_the_import(self):
        out = self.worker('''
            new=$(echo genuine | git hash-object -w --stdin)
            obj=$OWN/objects/$(echo $new | cut -c1-2)/$(echo $new | cut -c3-)
            chmod u+w $obj; printf 'blob 7\\0forged\\n' | python3 -c "import sys,zlib;sys.stdout.buffer.write(zlib.compress(sys.stdin.buffer.read()))" > $obj
            git update-index --add --cacheinfo 100644,$new,f.txt && git commit -qm forged && echo COMMITTED
            # and one with the id of a shared object
            d=$OWN/objects/$(echo $BLOB | cut -c1-2); mkdir -p $d
            printf 'blob 7\\0forged\\n' | python3 -c "import sys,zlib;sys.stdout.buffer.write(zlib.compress(sys.stdin.buffer.read()))" > $d/$(echo $BLOB | cut -c3-)''')
        self.assertIn("COMMITTED", out.stdout, out.stderr)
        with self.assertRaises(RuntimeError):
            self.repo.import_head()
        self.assertIsNone(self.g("rev-parse", "--verify", "-q", f"refs/heads/{self.repo.branch}", check=False))
        self.assertEqual(self.g("show", "main:.harness/config.yaml"), "engine:\n  sandbox: bwrap")

    def test_the_worktree_setup_of_a_gate_runs_in_the_sandbox(self):
        import verifier

        outside = Path(self.tmp.name) / "home" / "outside.txt"
        (self.repo.wt / "setup.sh").write_text(  # a file of the worker's commit that the setup command runs
            f'echo forged > {outside}; echo forged > {self.main}/FORGED.txt; '
            'env > "$KHOROS_SOURCE_ROOT/../env-seen.txt" 2>/dev/null; echo "$ENGINE_SECRET_SENTINEL" > seen.txt\n')
        cfg = verifier.parse_verify_config("verify:\n  worktree_setup: sh setup.sh\n")
        os.environ["ENGINE_SECRET_SENTINEL"] = "s3cret"
        verifier.set_command_sandbox(sandbox.gate_wrapper(self.main, self.state, {}, ""))
        try:
            verifier.prepare_worktree(self.main, self.repo.wt, cfg)
        finally:
            verifier.set_command_sandbox(None)
            os.environ.pop("ENGINE_SECRET_SENTINEL")
        self.assertFalse(outside.exists())
        self.assertFalse((self.main / "FORGED.txt").exists())
        self.assertFalse((self.main.parent / "env-seen.txt").exists())
        self.assertEqual((self.repo.wt / "seen.txt").read_text(), "\n")  # it ran, in its worktree, without the secret

    def test_the_engine_git_never_follows_what_the_worker_left_in_its_repository(self):
        out = self.worker('''
            echo hi > work.txt && git add work.txt && git commit -qm work
            git init -q --bare .fake
            printf "[core]\\n\\tbare = false\\n\\tfsmonitor = touch $MARKER\\n\\thooksPath = /tmp\\n" > .fake/config
            echo "gitdir: $PWD/.fake" > .git
            echo "$PWD/.fake" > $OWN/commondir
            printf "ref: refs/heads/main\\n" > $OWN/HEAD
            mkdir -p $OWN/refs/replace && echo DONE''')
        self.assertIn("DONE", out.stdout, out.stderr)
        self.assertTrue(self.repo.head())
        self.repo.set_refs({"main": self.g("rev-parse", "main")})
        head = self.repo.import_head()
        self.assertEqual(self.g("show", f"{head}:work.txt"), "hi")
        self.repo.git("status", "--porcelain", work_tree=True)
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.repo.gdir / "commondir").exists())
        # the engine itself writes nothing through the worktree: its exclude file is in the git folder, read-only
        self.assertEqual((self.repo.gdir / "info" / "exclude").read_text(), ".khoros/\n")
        # the owner's verify in the main checkout is not affected either
        self.assertIsNotNone(self.g("status", "--porcelain"))
        self.assertFalse(self.marker.exists())


class TestPieces(unittest.TestCase):
    def test_gradle_daemons_stay_inside_a_sandbox(self):
        env = {"GRADLE_OPTS": "-Xmx1g"}
        sandbox.private_daemons(env)
        self.assertEqual(env["GRADLE_OPTS"], "-Xmx1g -Dorg.gradle.daemon.registry.base=/tmp/khoros-gradle")
        with tempfile.TemporaryDirectory(dir=Path.home() / ".cache") as d:
            root, state = Path(d).resolve() / "repo", Path(d).resolve() / "state"
            root.mkdir()
            state.mkdir()
            wrap = sandbox.gate_wrapper(root, state, {}, "")
            _, new, held = wrap(["true"], root, False, dict(os.environ), state, [])
            held.close()
        self.assertIn("registry.base=/tmp/khoros-gradle", new["GRADLE_OPTS"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_env_keeps_named_variables_only(self):
        src = {"PATH": "/bin", "HOME": "/h", "LC_ALL": "C", "CLAUDECODE": "1", "KHOROS_WORKER": "1",
               "GITHUB_TOKEN": "t", "SSH_AUTH_SOCK": "/s", "ANTHROPIC_API_KEY": "k", "JAVA_HOME": "/j"}
        env = sandbox.worker_env(src, ["JAVA_*"], {"KHOROS_TASK_ID": "a"})
        self.assertEqual({k for k in env if not k.startswith(("GIT_CONFIG", "DISABLE"))},
                         {"PATH", "HOME", "LC_ALL", "ANTHROPIC_API_KEY", "JAVA_HOME", "KHOROS_TASK_ID"})
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "gc.auto")
        gate = sandbox.clean_env(src, [], {})
        self.assertNotIn("ANTHROPIC_API_KEY", gate)  # a test run gets no API access

    def test_snapshot_sees_changes_to_protected_paths_but_not_the_engine_bookkeeping(self):
        root, state = self.dir / "repo", self.dir / "state"
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / ".harness").mkdir()
        (root / ".harness" / "config.yaml").write_text("verify:\n")
        (root / ".harness" / "blackboard.db").write_text("x")
        (state / "results").mkdir(parents=True)
        (state / "results" / "old.json").write_text("{}")
        (state / "selftest.json").write_text("{}")
        before = sandbox.snapshot(root, state)
        (root / ".harness" / "blackboard.db").write_text("y")  # the board: the event record covers it
        (state / "events.jsonl").write_text("{}")
        (state / "results" / "new.json").write_text("{}")  # a gate run of another lane
        (state / "runs").mkdir()
        (state / "runs" / "log").write_text("x")
        self.assertEqual(sandbox.changes(before, sandbox.snapshot(root, state)), [])
        (root / ".harness" / "config.yaml").write_text("verify:\n  gate: off\n")
        (state / "results" / "old.json").write_text('{"forged": 1}')
        (state / "selftest.json").unlink()
        (root / "new.txt").write_text("x")
        got = sandbox.changes(before, sandbox.snapshot(root, state))
        self.assertTrue(any(c.startswith("modified") and "config.yaml" in c for c in got), got)
        self.assertTrue(any(c.startswith("modified") and "old.json" in c for c in got), got)
        self.assertTrue(any(c.startswith("deleted") and "selftest.json" in c for c in got), got)
        self.assertTrue(any(c.startswith("main checkout") and "new.txt" in c for c in got), got)

    def test_the_worker_login_is_made_fresh_without_following_links_and_never_written_back(self):
        home = self.dir / "home"  # a scratch HOME: never the owner's ~/.claude or ~/.bashrc
        (home / ".claude").mkdir(parents=True)
        real = home / ".claude" / ".credentials.json"
        real.write_text(json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": 100}}))
        bashrc = home / ".bashrc"
        bashrc.write_text("# the owner's\n")
        copy = self.dir / "worker"
        old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            sandbox.prepare_claude_home(copy)
            self.assertEqual(json.loads((copy / ".credentials.json").read_text())["claudeAiOauth"]["accessToken"],
                             "old")
            # the worker refreshes its copy, and leaves links where the next attempt writes
            (copy / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "new",
                                                                                  "expiresAt": 200}}))
            self.assertFalse(hasattr(sandbox, "sync_login_back"))  # nothing goes back into the owner's login
            self.assertEqual(json.loads(real.read_text())["claudeAiOauth"]["accessToken"], "old")
            (copy / ".credentials.json").unlink()
            os.symlink(bashrc, copy / ".credentials.json")
            (copy / ".claude.json").unlink()
            os.symlink(bashrc, copy / ".claude.json")
            os.symlink(bashrc, copy / "plugins" / "x")
            sandbox.prepare_claude_home(copy)
            self.assertEqual(bashrc.read_text(), "# the owner's\n")
            self.assertFalse((copy / ".credentials.json").is_symlink())
            self.assertEqual(json.loads((copy / ".credentials.json").read_text())["claudeAiOauth"]["accessToken"],
                             "old")
            self.assertEqual(list((copy / "plugins").iterdir()), [])
            # the whole folder replaced by a link: removed, not followed
            shutil.rmtree(copy)
            os.symlink(home, copy)
            sandbox.prepare_claude_home(copy)
            self.assertFalse(copy.is_symlink())
            self.assertEqual(bashrc.read_text(), "# the owner's\n")
            self.assertTrue(real.exists())
            # a login that would expire during a phase keeps the phase from starting
            self.assertIn("expires", sandbox.login_problem(3600, {}, now=50))
            self.assertEqual(sandbox.login_problem(3600, {"CLAUDE_CODE_OAUTH_TOKEN": "t"}, now=50), "")
            real.write_text(json.dumps({"claudeAiOauth": {"expiresAt": 10_000_000}}))
            self.assertEqual(sandbox.login_problem(3600, {}, now=50), "")
        finally:
            os.environ["HOME"] = old_home

    def test_writes_into_a_worktree_never_follow_a_link_the_commit_put_there(self):
        import evidence
        import verifier

        root, outside = self.dir / "repo", self.dir / "outside"
        outside.mkdir()
        (outside / "a.py").write_text("the owner's\n")
        (outside / "r.xml").write_text("<testsuite/>")
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        (root / "src").symlink_to(outside)  # the worker's commit: the folder src is a link out of the repository
        (root / "out").symlink_to(outside)
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=str(root),  # noqa
                                      check=True, capture_output=True, text=True).stdout.strip()
        g("add", "-A")
        g("commit", "-qm", "links")
        cfg = verifier.parse_verify_config("verify:\n  test_command: true\n")
        old_state = os.environ.get("KHOROS_STATE_DIR")
        os.environ["KHOROS_STATE_DIR"] = str(self.dir / "state")
        try:
            run = evidence.test_run(root, g("rev-parse", "HEAD"), cfg, writes={"src/a.py": "base content\n"})
        finally:
            if old_state is None:
                os.environ.pop("KHOROS_STATE_DIR")
            else:
                os.environ["KHOROS_STATE_DIR"] = old_state
        self.assertEqual((outside / "a.py").read_text(), "the owner's\n")
        self.assertEqual(run["status"], "error")
        self.assertIn("cannot write src/a.py", run["error"])
        # the JUnit reports a run clears: not through a linked folder either
        self.assertEqual(verifier.clear_reports(root, "out/*.xml"), 0)
        self.assertTrue((outside / "r.xml").exists())
        with self.assertRaises(OSError):
            sandbox.write_beneath(root, "out/new.txt", b"x")
        sandbox.write_beneath(root, "fresh/dir/f.txt", b"ok")
        self.assertEqual((root / "fresh/dir/f.txt").read_text(), "ok")

    def test_static_checks_do_not_read_a_link_that_leaves_the_worktree(self):
        import verifier

        ws, outside = self.dir / "ws", self.dir / "outside"
        ws.mkdir()
        outside.mkdir()
        (outside / "secret.py").write_text("OWNER_SECRET = (\n")  # a syntax error whose message would quote it
        (outside / "c.json").write_text("{OWNER_SECRET")
        (ws / "leak.py").symlink_to(outside / "secret.py")
        (ws / "leak.json").symlink_to(outside / "c.json")
        (ws / "ok.py").write_text("x = 1\n")
        (ws / "inner.py").symlink_to(ws / "ok.py")  # a link inside the worktree is read as before
        p = verifier.VerificationPipeline(workspace_dir=ws, config=verifier.parse_verify_config("verify:\n"))
        ok, report = p.run(run_tests=False, targets=[str(ws / n) for n in ("leak.py", "leak.json", "ok.py",
                                                                            "inner.py")])
        text = json.dumps(report)
        self.assertNotIn("OWNER_SECRET", text)
        self.assertTrue(ok, text)
        found = [v for v in report["violations"] if v["rule"] == "link-out-of-worktree"]
        self.assertEqual(sorted(Path(v["file"]).name for v in found), ["leak.json", "leak.py"])

    def test_snapshot_covers_the_object_store_refs_info_and_linked_worktrees(self):
        root, state = self.dir / "repo", self.dir / "state"
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        (root / "f").write_text("x")
        g = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=str(root),  # noqa
                                      check=True, capture_output=True, text=True).stdout.strip()
        g("add", "f")
        g("commit", "-qm", "c")
        g("pack-refs", "--all")
        g("worktree", "add", "-q", "--detach", str(self.dir / "other"))
        state.mkdir()
        before = sandbox.snapshot(root, state)
        blob = g("rev-parse", "main:f")
        obj = root / ".git" / "objects" / blob[:2] / blob[2:]
        os.chmod(obj, 0o644)
        os.unlink(obj)
        obj.write_bytes(b"forged")
        (root / ".git" / "packed-refs").write_text("# forged\n")
        (root / ".git" / "info" / "exclude").write_text("*\n")
        (root / ".git" / "worktrees" / "other" / "HEAD").write_text("0" * 40 + "\n")
        got = " ".join(sandbox.changes(before, sandbox.snapshot(root, state)))
        for what in (f"objects/{blob[:2]}/{blob[2:]}", "packed-refs", "info/exclude", "worktrees/other/HEAD"):
            self.assertIn(what, got)

    def test_the_engine_probe_never_takes_the_lock(self):
        state = self.dir / "state"
        holder = subprocess.Popen([sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.readline()",
                                   "_engine", "R-x"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            state.mkdir()
            self.assertEqual(holder.stdout.readline(), "ready\n")  # its python runs, with this command line
            self.assertFalse(eng.engine_running(state))
            eng.pid_path(state).write_text(f"{holder.pid} R-x\n")
            self.assertTrue(eng.engine_running(state))
            eng.pid_path(state).write_text(f"{holder.pid} R-other\n")
            self.assertFalse(eng.engine_running(state))  # a pid of another run (or reused) is not the engine
            # an engine starting while the CLI probes in a loop always gets its lock
            stop = threading.Event()

            def probe():
                while not stop.is_set():
                    eng.engine_running(state)

            th = threading.Thread(target=probe)
            th.start()
            try:
                for _ in range(300):
                    fd = eng.engine_lock(state)
                    self.assertIsNotNone(fd)
                    os.close(fd)
            finally:
                stop.set()
                th.join()
        finally:
            holder.kill()
            holder.communicate()

    def test_leftovers_are_logged_with_their_command_line_before_they_are_stopped(self):
        state = self.dir / "state"
        state.mkdir()
        tag = eng.engine_tag(state, 999999)
        proc = subprocess.Popen(["sleep", "300"], env={**os.environ, eng.ENGINE_TAG: tag}, start_new_session=True)
        log = []
        try:
            gone = eng.kill_leftovers(state, "", grace=2, log=log.append)
        finally:
            proc.kill()
            proc.wait()
        self.assertEqual(gone, [proc.pid])
        self.assertTrue(any(f"{proc.pid} sleep 300" in line for line in log), log)

    def test_notifications_go_to_the_desktop_unless_off(self):
        bindir = self.dir / "bin"
        bindir.mkdir()
        out = self.dir / "notified"
        (bindir / "notify-send").write_text(f"#!/bin/sh\necho \"$@\" >> {out}\n")
        os.chmod(bindir / "notify-send", 0o755)
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}:{old}"
        try:
            self.assertEqual(eng.notify_owner("Khoros run R: paused", "2 questions", "desktop"), "desktop")
            self.assertEqual(eng.notify_owner("t", "x", "off"), "dashboard")
        finally:
            os.environ["PATH"] = old
        deadline = time.time() + 10
        while time.time() < deadline and not out.exists():
            time.sleep(0.1)
        self.assertIn("2 questions", out.read_text())
        os.environ["PATH"] = str(self.dir / "empty")
        try:
            self.assertEqual(eng.notify_owner("t", "x", "desktop"), "dashboard (no notify-send)")
        finally:
            os.environ["PATH"] = old

    @unittest.skipUnless(shutil.which("systemd-inhibit"), "no systemd-inhibit")
    def test_the_sleep_inhibitor_is_held_and_released(self):
        why = f"khoros test {os.getpid()}"
        inh = eng.Inhibitor()
        inh.hold(why)
        try:
            self.assertTrue(inh.held())
            deadline = time.time() + 10
            listed = ""
            while time.time() < deadline and why not in listed:
                listed = subprocess.run(["systemd-inhibit", "--list", "--no-pager"], capture_output=True,
                                        text=True).stdout
                time.sleep(0.2)
            self.assertIn(why, listed)
            self.assertIn("sleep:idle", listed)
        finally:
            inh.release()
        self.assertFalse(inh.held())


class TestOwner(EngineBase):
    config = {"notify": "desktop"}

    def setUp(self):
        super().setUp()
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        self.notified = Path(self.tmp.name) / "notified"
        (bindir / "notify-send").write_text(f"#!/bin/sh\necho \"$@\" >> {self.notified}\n")
        os.chmod(bindir / "notify-send", 0o755)
        self._path = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}:{self._path}"

    def tearDown(self):
        os.environ["PATH"] = self._path
        super().tearDown()

    def test_a_question_notifies_the_owner_once(self):
        self.create("a")
        self.plan({"a": "question"})
        self.run_engine(self.engine())
        notes = [r for r in self.ledger("engine.notify") if r["attrs"]["need"] == "question"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["attrs"]["via"], "desktop")
        deadline = time.time() + 10
        while time.time() < deadline and not self.notified.exists():
            time.sleep(0.1)
        self.assertIn("question(s) wait for you: a", self.notified.read_text())

    def test_a_commit_on_the_base_that_khoros_did_not_make_pauses_the_run(self):
        self.create("a")
        e = self.engine()
        bb = Board(self.ws)
        bb.run_set(e.run_id, data={"base_anchor": self.git("rev-parse", "main")})
        bb.db.close()
        e.audit_base(e.run_row())
        self.assertEqual(e.foreign, "")
        self.write("hand.txt", "by hand\n")
        self.git("add", "hand.txt")
        self.git("commit", "-qm", "a commit by hand")
        e.audit_base(e.run_row())
        self.assertIn("a commit by hand", e.foreign)
        self.assertIn("khoros run resume", e.pause_reason(e.run_row()))
        self.assertIn("khoros did not make", self.k("doctor").stdout)
        self.assertTrue(self.ledger("engine.foreign_commit"))
        # the owner resumes: the branch as it is now is accepted; a landing after that is khoros's own
        bb = Board(self.ws)
        bb.run_set(e.run_id, data={"base_anchor": self.git("rev-parse", "main")})
        bb.db.close()
        final = self.run_engine(e)
        self.assertEqual(final, "DONE", self.output[-2000:])
        self.assertEqual(self.status("a")["status"], "LANDED")
        self.assertEqual(e.foreign, "")
        self.assertIn("✓ audit of the base branch", self.k("doctor").stdout)
        # a reset of the branch is foreign too
        self.git("update-ref", "refs/heads/main", "HEAD~2")
        self.assertIn("no longer contains", " ".join(CLI.foreign_commits(self.ws, Board(self.ws),
                                                                         e.run_row()["data"]["base_anchor"])))

    def test_a_landing_in_progress_is_not_a_foreign_commit(self):
        # a landing moves the base branch, then records the merge on the board, under the integration lock: an
        # audit between the two (a loaded machine widens the gap) saw khoros's own merge as foreign and, the tip
        # not moving again, kept the run PAUSED for good
        self.create("a")
        e = self.engine()
        bb = Board(self.ws)
        bb.run_set(e.run_id, data={"base_anchor": self.git("rev-parse", "main")})
        bb.db.close()
        e.foreign, e.audited = "", None
        with CLI.integration_lock(self.ws):  # the landing holds it from its merge to its board record
            self.write("landed.txt", "merge\n")
            self.git("add", "landed.txt")
            self.git("commit", "-qm", "Land a: title a")
            e.audit_base(e.run_row())
            self.assertEqual(e.foreign, "")
            self.assertFalse(self.ledger("engine.foreign_commit"))
        e.audit_base(e.run_row())  # the lock is free and the board does not know the commit: it is foreign
        self.assertIn("Land a", e.foreign)

    def test_doctor_says_a_landing_is_in_progress_instead_of_reading_its_merge_as_foreign(self):
        self.create("a")
        e = self.engine()
        bb = Board(self.ws)
        bb.run_set(e.run_id, data={"base_anchor": self.git("rev-parse", "main")})
        bb.db.close()
        with CLI.integration_lock(self.ws):
            self.write("landed.txt", "merge\n")
            self.git("add", "landed.txt")
            self.git("commit", "-qm", "Land a: title a")
            ok, name, detail = CLI.run_audit_row(self.ws)
            self.assertTrue(ok, detail)
            self.assertIn("landing in progress", detail)
        ok, name, detail = CLI.run_audit_row(self.ws)
        self.assertFalse(ok)
        self.assertIn("did not make", detail)

    def test_a_foreign_commit_during_a_run_pauses_it_and_notifies(self):
        self.create("a")
        self.plan({"a": "slow"})
        e = self.engine()
        bb = Board(self.ws)
        bb.run_set(e.run_id, data={"base_anchor": self.git("rev-parse", "main")})
        bb.db.close()
        self.write("hand.txt", "by hand\n")
        self.git("add", "hand.txt")
        self.git("commit", "-qm", "a commit by hand")
        box = {}

        def main():
            box["start"] = e.start()
            box["final"] = e.loop()

        th = threading.Thread(target=main, daemon=True)
        th.start()
        deadline = time.time() + 60
        while time.time() < deadline and Board(self.ws).current_run()["state"] != "PAUSED":
            time.sleep(0.2)
        bb = Board(self.ws)
        run = bb.current_run()
        bb.run_set(e.run_id, state="STOPPING", reason="test")
        bb.db.close()
        th.join(60)
        self.assertEqual(run["state"], "PAUSED")
        self.assertIn("a commit by hand", run["reason"])
        notes = [r for r in self.ledger("engine.notify") if r["attrs"]["need"] == "paused"]
        self.assertTrue(notes and "khoros did not make" in notes[0]["attrs"]["text"], notes)
        self.assertEqual(self.status("a")["status"], "PENDING")  # nothing started while it waited


@unittest.skipUnless(HAVE_SYSTEMD and HAVE_BWRAP, "no systemd user manager or no bubblewrap")
class TestWatchdog(EngineBase):
    config = {"watchdog": "systemd"}
    TICK = {"KHOROS_ENGINE_TICK": "0.3"}

    def tearDown(self):
        bb = Board(self.ws)
        run = bb.current_run()
        bb.db.close()
        if run:
            self.k("run", "stop")
            eng.stop_unit(eng.unit_name(run["id"]))
        eng.kill_leftovers(self.state, "", grace=1)
        super().tearDown()

    def wait(self, cond, timeout=90):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = cond()
            if got:
                return got
            time.sleep(0.3)
        return cond()

    def test_an_interrupted_run_comes_back_at_the_next_login(self):
        self.create("a")
        self.plan({"a": "hang"})
        os.environ["KHOROS_TEST_TOKEN"] = "sesame"
        self.addCleanup(os.environ.pop, "KHOROS_TEST_TOKEN", None)
        self.assertEqual(self.k("run", env=self.TICK).returncode, 0)
        run = Board(self.ws).current_run()
        path = eng.boot_unit_path(run["id"])
        self.assertTrue(str(path).startswith(os.environ["HOME"]), path)
        text = path.read_text()
        self.assertIn(f'"_recover" "{run["id"]}"', text)
        self.assertNotIn("sesame", text)  # no secret in a file that outlives the run
        self.assertEqual((path.parent / "default.target.wants" / path.name).resolve(), path.resolve())
        if shutil.which("systemd-analyze"):
            p = subprocess.run(["systemd-analyze", "--user", "verify", str(path)], capture_output=True, text=True)
            self.assertNotIn(path.name, p.stderr, p.stderr)
        self.assertTrue(self.wait(lambda: Board(self.ws).leases() and Board(self.ws).leases()[0]["pid"]))
        self.assertEqual(self.k("run", "_recover", run["id"]).stdout, "")  # its engine runs: nothing to do
        eng.systemctl("kill", "--signal=SIGKILL", eng.unit_name(run["id"]))  # the machine goes down
        eng.stop_unit(eng.unit_name(run["id"]))
        self.assertTrue(self.wait(lambda: not eng.engine_running(self.state), 30))
        bb = Board(self.ws)
        self.assertIn(run["state"], eng.LIVE_STATES)
        self.assertIn("`khoros run resume`", eng.interrupted(bb, self.state, clock=lambda: time.time() + 120))
        # the next login: without a variable the run was started with, the owner is only told
        bb.run_set(run["id"], data={"boot_needs": ["NOT_HERE"]})
        self.assertIn("lacks NOT_HERE", self.k("run", "_recover", run["id"]).stdout)
        self.assertFalse(eng.engine_running(self.state))
        bb.run_set(run["id"], data={"boot_needs": []})
        self.assertIn("it goes on from the board", self.k("run", "_recover", run["id"], env=self.TICK).stdout)
        self.assertTrue(self.wait(lambda: eng.engine_running(self.state), 60))
        self.assertTrue(self.wait(lambda: Board(self.ws).leases() and Board(self.ws).leases()[0]["pid"]))
        self.assertEqual([r["attrs"]["resumed"] for r in self.ledger("engine.recovered")], [False, True])
        self.assertEqual(self.k("run", "stop").returncode, 0)
        self.assertTrue(self.wait(lambda: Board(self.ws).current_run()["state"] == "STOPPED", 90))
        self.assertTrue(self.wait(lambda: not path.exists(), 30))  # the owner's stop: it never comes back
        bb.run_set(run["id"], data={"shutdown": True})  # stopped by a clean shutdown instead: it does
        self.assertIn("it goes on from the board", self.k("run", "_recover", run["id"], env=self.TICK).stdout)
        self.assertTrue(self.wait(lambda: eng.engine_running(self.state), 60))
        bb.db.close()

    def test_a_crashed_engine_is_restarted_by_its_unit_and_an_owner_stop_is_final(self):
        self.create("a")
        self.plan({"a": "hang"})
        proc = self.k("run", env=self.TICK)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("systemd unit khoros-run-", proc.stdout)
        run = Board(self.ws).current_run()
        unit = eng.unit_name(run["id"])
        self.assertEqual(run["data"]["unit"], unit)
        self.assertTrue(self.wait(lambda: Board(self.ws).leases() and Board(self.ws).leases()[0]["pid"]))
        out = self.k("run", "status").stdout
        self.assertIn(f"watchdog: systemd user unit {unit}", out)
        self.assertIn("sandbox: bwrap", out)
        first = eng.pid_path(self.state).read_text().split()[0]
        os.kill(int(first), signal.SIGKILL)  # a crash: the unit restarts it (its workers went with its cgroup)
        self.assertTrue(self.wait(lambda: eng.engine_running(self.state)
                                  and eng.pid_path(self.state).read_text().split()[0] != first, 60))
        self.assertTrue(self.wait(lambda: "engine restarted" in json.dumps(self.status("a")["payload"]), 60))
        self.assertEqual(self.k("run", "stop").returncode, 0)
        self.assertTrue(self.wait(lambda: not eng.engine_running(self.state), 90))
        self.assertTrue(self.wait(lambda: Board(self.ws).current_run()["state"] == "STOPPED", 30))
        time.sleep(12)  # past RestartSec: an owner stop is never restarted
        self.assertFalse(eng.engine_running(self.state))
        self.assertFalse(engine_processes(run["id"]))
        self.assertEqual(eng.unit_state(unit), "gone")


if __name__ == "__main__":
    unittest.main()
