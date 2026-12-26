#!/usr/bin/env python3
"""
Unit tests for bin/khoros-gate (Claude Code hook entrypoint):
- stop: no changes, failing tests, retry cap, escape hatch, timeout, pass resets counter; blocks via JSON, exit 0
- session scope: only what this session changed is verified (Q&A turns, pre-existing red tests, commits, subdirectories)
- fail-safe: unwritable state fails open, a given-up failure stays given up, nothing hangs, no orphans
- post-edit: syntax error blocks, loop nudge fires once per threshold, garbage stdin is harmless
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

GATE = Path(__file__).resolve().parent.parent.parent / "bin" / "khoros-gate"
FAILING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.assertTrue(False)\n"
PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
APP_RED = "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a + b  # broken\n"
APP_TEST = (
    "import unittest, app\n\nclass T(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(app.add(1, 2), 3)\n"
    "    def test_mul(self):\n        self.assertEqual(app.mul(2, 3), 6)\n"
)


class GateBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve()
        self.git("init", "-q")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "t")
        self.write("README.md", "# t\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True)

    def write(self, rel, text=""):
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit_all(self, msg="c"):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)

    def gate(self, sub, payload=None, raw=None, env=None):
        data = raw if raw is not None else json.dumps({"session_id": "s1", "cwd": str(self.ws), **(payload or {})})
        full_env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_GATE", "KHOROS_VERIFY_DEPTH")}
        full_env["KHOROS_PREFETCH"] = "off"  # no background baseline runs outliving a test, unless a test asks
        full_env.update(env or {})
        return subprocess.run(
            [sys.executable, str(GATE), sub], input=data, capture_output=True, text=True, timeout=120, env=full_env,
            cwd=str(self.ws),
        )

    def start(self, payload=None):
        proc = self.gate("session-start", payload)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if proc.stdout.strip():  # only a warning about another recent session in this checkout
            self.assertIn("another session", json.loads(proc.stdout)["systemMessage"])
        return proc

    def stop(self, payload=None, **kw):
        """-> (returncode, parsed stdout JSON or {}, raw proc)"""
        proc = self.gate("stop", payload, **kw)
        return proc.returncode, (json.loads(proc.stdout) if proc.stdout.strip() else {}), proc

    def khoros_dir(self):
        return self.ws / ".git" / "khoros"

    def worktrees(self):
        out = subprocess.run(["git", "worktree", "list"], cwd=str(self.ws), capture_output=True, text=True).stdout
        return out.splitlines()


class TestGateStop(GateBase):
    def test_no_changes_allows(self):
        self.start()
        proc = self.gate("stop")
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))

    def test_docs_only_changes_allow(self):
        self.start()
        self.write("README.md", "# changed\n")
        self.write("docs/x.md", "x\n")
        self.assertEqual(self.gate("stop").stdout, "")

    def test_not_a_git_repo_allows(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tests").mkdir()
            (Path(d) / "tests" / "test_x.py").write_text(FAILING)
            proc = subprocess.run(
                [sys.executable, str(GATE), "stop"], input=json.dumps({"cwd": d}), capture_output=True, text=True,
                timeout=60, cwd=d,
            )
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    def test_failing_tests_block_via_json_with_actionable_reason(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)  # exit 2 would show "Stop hook error" in Claude Code
        self.assertEqual(out["decision"], "block")
        self.assertIn("khoros gate: verification failed (attempt 1/3)", out["reason"])
        self.assertIn("How to fix", out["reason"])
        self.assertIn("AssertionError", out["reason"])
        self.assertLessEqual(len(out["reason"].splitlines()), 60)

    def test_a_run_engine_worker_gets_static_checks_only(self):  # RFC v6 §3.5: the engine's gate runs the tests
        self.start()
        self.write("tests/test_x.py", FAILING)
        rc, out, proc = self.stop(env={"KHOROS_WORKER": "1"})
        self.assertEqual((rc, out), (0, {}), proc.stderr)
        self.write("bad.py", "def broken(:\n")
        rc, out, proc = self.stop(env={"KHOROS_WORKER": "1"})
        self.assertEqual(out.get("decision"), "block", proc.stderr)  # a syntax error still blocks

    def test_passing_tests_allow(self):
        self.start()
        self.write("tests/test_x.py", PASSING)
        rc, out, _ = self.stop()
        self.assertEqual((rc, out), (0, {}))

    def test_retry_cap_releases_after_n_blocks(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.write(".harness/config.yaml", "verify:\n  max_stop_blocks: 2\n")
        self.assertEqual(self.stop()[1]["decision"], "block")
        self.write("app.py", "x = 1\n")  # the agent keeps working, so the gate is not stalled
        self.assertEqual(self.stop({"stop_hook_active": True})[1]["decision"], "block")
        self.write("app.py", "x = 2\n")
        rc, out, _ = self.stop({"stop_hook_active": True})
        self.assertEqual(rc, 0)
        self.assertNotIn("decision", out)
        self.assertIn("gave up after 2 attempts", out["systemMessage"])

    def test_stall_releases_when_nothing_changed_since_the_block(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop()[1]["decision"], "block")
        rc, out, _ = self.stop({"stop_hook_active": True})  # the agent stopped again without touching anything
        self.assertEqual(rc, 0)
        self.assertNotIn("decision", out)
        self.assertIn("no changes since the last failed verification", out["systemMessage"])
        self.write("tests/test_x.py", FAILING + "\n# edited\n")  # new work on the same failure: verify again
        self.assertEqual(self.stop()[1], {})  # same failure signature, already given up
        self.write("tests/test_y.py", FAILING.replace("test_bad", "test_other"))
        self.assertEqual(self.stop()[1]["decision"], "block")

    def test_give_up_sticks_until_the_failure_changes(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.write(".harness/config.yaml", "verify:\n  max_stop_blocks: 1\n")
        self.assertEqual(self.stop()[1]["decision"], "block")
        self.assertIn("no changes since the last failed verification", self.stop()[1]["systemMessage"])
        for _ in range(3):  # D1: the old gate reset its counter on give-up and blocked again forever
            self.assertEqual(self.stop()[1], {})
        self.write("tests/test_y.py", FAILING.replace("test_bad", "test_other"))  # a different failure
        self.assertEqual(self.stop()[1]["decision"], "block")

    def test_pass_resets_counter(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop()[1]["decision"], "block")
        state = list(self.khoros_dir().glob("gate-*.json"))
        self.assertEqual(json.loads(state[0].read_text())["blocks"], 1)
        self.write("tests/test_x.py", PASSING)
        self.assertEqual(self.stop()[1], {})
        self.assertEqual(list(self.khoros_dir().glob("gate-*.json")), [])

    def test_env_escape_hatch(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop(env={"KHOROS_GATE": "off"})[1], {})

    def test_config_escape_hatch(self):
        self.write(".harness/config.yaml", "verify:\n  gate: off\n")
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop()[1], {})

    def test_session_edit_of_the_gate_config_is_reported_once(self):  # v5 P0-7
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.write(".harness/config.yaml", "verify:\n  gate: off\n")  # e.g. the agent turning the gate off
        rc, out, _ = self.stop()
        self.assertEqual(rc, 0)
        self.assertNotIn("decision", out)
        self.assertIn("was changed during this session", out["systemMessage"])
        self.assertEqual(self.stop()[1], {})  # reported once, not on every turn

    def test_timeout_allows_stop(self):
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.write(".harness/config.yaml", 'verify:\n  test_command: "sleep 10"\n  test_timeout: 1\n')
        rc, out, _ = self.stop()
        self.assertEqual(rc, 0)
        self.assertNotIn("decision", out)
        self.assertIn("time budget", out["systemMessage"])

    def test_garbage_stdin_does_not_crash(self):
        self.assertEqual(self.gate("stop", raw="not json{").returncode, 0)

    def test_state_lives_in_git_dir_not_in_the_work_tree(self):  # D11
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.stop()
        self.gate("post-edit", {"tool_input": {"file_path": str(self.ws / "tests" / "test_x.py")}})
        self.assertTrue(list(self.khoros_dir().glob("*.json")))
        self.assertFalse((self.ws / ".harness" / "state").exists())
        status = subprocess.run(["git", "status", "--porcelain", "-uall"], cwd=str(self.ws), capture_output=True,
                                text=True).stdout
        self.assertNotIn("khoros", status)
        self.assertNotIn(".harness", status)


class TestSessionScope(GateBase):
    def red_repo(self):
        self.write("app.py", APP_RED)
        self.write("tests/test_app.py", APP_TEST)
        self.commit_all("red")

    def test_question_turn_in_a_red_repo_is_silent(self):  # D1
        self.red_repo()
        self.start()
        rc, out, proc = self.stop()
        self.assertEqual((rc, out, proc.stderr), (0, {}, ""))

    def test_dirty_files_from_before_the_session_do_not_count(self):  # D1
        self.red_repo()
        self.write("wip.py", "x = 1\n")  # dirty before the session started
        self.start()
        self.assertEqual(self.stop()[1], {})

    def test_preexisting_failure_does_not_block_but_a_new_one_does(self):  # D1, live case
        self.red_repo()
        self.start()
        self.write("util.py", "def greet():\n    return 'hi'\n")
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)
        self.assertNotIn("decision", out)
        self.assertIn("pre-date this session", out["systemMessage"])
        self.assertIn("test_mul", out["systemMessage"])
        self.assertEqual(len(self.worktrees()), 1, "baseline worktree must be cleaned up")

        self.write("tests/test_new.py", FAILING)
        out = self.stop()[1]
        self.assertEqual(out["decision"], "block")
        self.assertIn("New failures since this session started", out["reason"])
        self.assertIn("test_bad", out["reason"])
        self.assertIn("pre-date this session", out["reason"])
        self.assertNotIn("test_mul (", out["reason"].split("New failures")[1].split("\n")[0])

    def test_baseline_worktree_is_prepared_by_worktree_setup_not_linked(self):  # 5.2.x: no credentials linked
        log = Path(self.tmp.name) / "setup.log"
        self.write(".gitignore", "local.properties\n")
        self.write("local.properties", "sdk.dir=/opt/android\nSYNC_TOKEN=SECRET\n")
        self.write(".harness/config.yaml", 'verify:\n  gate: on\n  worktree_setup: "scripts/setup.sh"\n')
        setup = self.write("scripts/setup.sh", "#!/bin/sh\nset -eu\n"
                           f"echo \"$PWD|$KHOROS_SOURCE_ROOT\" >> '{log}'\n"
                           "grep '^sdk.dir=' \"$KHOROS_SOURCE_ROOT/local.properties\" > local.properties\n")
        setup.chmod(0o755)
        self.write("tests/test_x.py", FAILING)  # red before the session: the gate needs a baseline
        self.commit_all("red, with worktree_setup")
        self.start()
        self.write("util.py", "x = 1\n")
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)
        self.assertNotIn("decision", out)  # the failure pre-dates the session
        self.assertTrue(log.exists(), "the baseline worktree was not prepared by verify.worktree_setup")
        cwd, source = log.read_text().strip().splitlines()[-1].split("|")
        self.assertNotEqual(Path(cwd).resolve(), self.ws)
        self.assertEqual(Path(source).resolve(), self.ws)

    def test_baseline_is_cached_per_commit_and_command(self):  # D1
        self.red_repo()
        self.start()
        self.write("util.py", "x = 1\n")
        self.stop()
        self.assertEqual(len(list(self.khoros_dir().glob("baseline-*.json"))), 1)
        self.stop()
        self.assertEqual(len(list(self.khoros_dir().glob("baseline-*.json"))), 1)

    def test_unparsable_failure_blocks_only_if_the_baseline_passed(self):  # D1
        self.write(".harness/config.yaml", 'verify:\n  test_command: "test -f marker"\n')
        self.write("marker", "")
        self.commit_all("with marker")
        self.start()
        self.write("a.py", "x = 1\n")
        (self.ws / "marker").unlink()  # baseline passed, now fails with no parsable ids
        self.assertEqual(self.stop()[1]["decision"], "block")

        self.git("rm", "-q", "--cached", "marker")
        self.commit_all("marker removed")
        self.write("b.py", "y = 1\n")
        self.start({"session_id": "s2"})  # baseline now red: the same failure is not new
        self.write("c.py", "z = 1\n")
        rc, out, _ = self.stop({"session_id": "s2"})
        self.assertEqual(rc, 0)
        self.assertNotIn("decision", out)

    def test_commit_then_stop_still_verifies(self):  # D3
        self.start()
        self.write("calc.py", "def add(a, b) return a + b\n")  # syntax error
        self.commit_all("broken")
        out = self.stop()[1]
        self.assertEqual(out["decision"], "block")
        self.assertIn("PYTHON_SYNTAX_ERROR", out["reason"])

    def test_committed_failing_test_still_blocks(self):  # D3
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.commit_all("failing")
        self.assertEqual(self.stop()[1]["decision"], "block")

    def test_no_baseline_falls_back_to_post_edit_records(self):  # no SessionStart ran
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop()[1], {}, "nothing recorded: silent")
        self.gate("post-edit", {"tool_input": {"file_path": str(self.ws / "tests" / "test_x.py")}})
        self.assertEqual(self.stop()[1]["decision"], "block")

    def test_subdirectory_cwd_uses_the_repo_root(self):  # D5
        self.write("calc.py", "def add(a, b):\n    return a + b\n")
        self.write("tests/test_calc.py", "import unittest, calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(1, 2), 3)\n")
        self.commit_all("calc")
        (self.ws / "pkg").mkdir()
        self.start({"cwd": str(self.ws / "pkg")})
        self.write("calc.py", "def add(a, b):\n    return a - b\n")
        out = self.stop({"cwd": str(self.ws / "pkg")})[1]
        self.assertEqual(out["decision"], "block")
        self.assertIn("test_add", out["reason"])

    def test_root_config_is_read_from_a_subdirectory(self):  # D5
        self.write(".harness/config.yaml", "verify:\n  gate: off\n")
        (self.ws / "pkg").mkdir()
        self.start({"cwd": str(self.ws / "pkg")})
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop({"cwd": str(self.ws / "pkg")})[1], {})

    def test_subagent_stop_payload_is_ignored(self):  # D9
        self.start()
        self.write("tests/test_x.py", FAILING)
        rc, out, _ = self.stop({"agent_id": "a1", "agent_type": "Explore"})
        self.assertEqual((rc, out), (0, {}))

    def test_hooks_json_wires_session_start_and_not_subagent_stop(self):  # D9
        hooks = json.loads((GATE.parent.parent / "plugin" / "hooks" / "hooks.json").read_text())["hooks"]
        self.assertNotIn("SubagentStop", hooks)
        self.assertEqual(set(hooks), {"SessionStart", "Stop", "PostToolUse"})
        self.assertIn("khoros-gate\" session-start", hooks["SessionStart"][0]["hooks"][0]["command"])
        for event in hooks.values():
            self.assertLess(event[0]["hooks"][0]["timeout"], 301)



class TestGateFailSafe(GateBase):
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_unwritable_state_fails_open(self):  # D2
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.gate("post-edit", {"tool_input": {"file_path": str(self.ws / "tests" / "test_x.py")}})
        kdir = self.khoros_dir()
        os.chmod(kdir, 0o555)
        try:
            for _ in range(3):
                rc, out, _ = self.stop({"stop_hook_active": True})
                self.assertEqual(rc, 0)
                self.assertNotIn("decision", out)
                self.assertIn("cannot write", out["systemMessage"])
        finally:
            os.chmod(kdir, 0o755)

    def test_state_path_that_is_a_file_falls_back_to_temp_dir(self):  # D2
        (self.ws / ".git" / "khoros").write_text("not a dir")
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.stop()[1]["decision"], "block")
        self.write("app.py", "x = 1\n")  # keep working so the second stop is not a stall
        self.assertEqual(self.stop()[1]["decision"], "block")  # the counter persisted in the fallback dir

    def test_test_timeout_does_not_wait_for_daemonized_children(self):  # D8a
        self.start()
        script = self.write("spawn.py", (
            "import os, sys, time\n"
            "if os.fork() == 0:\n    os.setsid(); time.sleep(30); os._exit(0)\n"
            "print('running', flush=True); time.sleep(1000)\n"))
        self.write(".harness/config.yaml", f'verify:\n  test_command: "{sys.executable} {script}"\n  test_timeout: 2\n')
        self.write("a.py", "x = 1\n")
        t0 = time.time()
        rc, out, _ = self.stop()
        self.assertLess(time.time() - t0, 15)
        self.assertEqual(rc, 0)
        self.assertIn("time budget", out["systemMessage"])

    def test_sigterm_kills_the_running_tests(self):  # D8b
        self.start()
        pidfile = self.ws / "test.pid"
        self.write(".harness/config.yaml", f'verify:\n  test_command: "echo $$ > {pidfile}; exec sleep 120"\n')
        self.write("a.py", "x = 1\n")
        env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_GATE", "KHOROS_VERIFY_DEPTH")}
        proc = subprocess.Popen(
            [sys.executable, str(GATE), "stop"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=str(self.ws), env=env,
        )
        proc.stdin.write(json.dumps({"session_id": "s1", "cwd": str(self.ws)}))
        proc.stdin.close()
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.1)
        pid = int(pidfile.read_text().strip())
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
        proc.stdout.close()
        proc.stderr.close()
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        os.kill(pid, signal.SIGKILL)
        self.fail("the test process outlived the gate")

    def test_shared_budget_bounds_lint_plus_tests_and_keeps_static_findings(self):  # D8c, D12
        self.start()
        self.write(
            ".harness/config.yaml",
            'verify:\n  lint_commands:\n    - sleep 30\n  test_command: "sleep 30"\n  test_timeout: 30\n  gate_budget: 4\n',
        )
        self.write("bad.py", "def f(:\n")
        t0 = time.time()
        rc, out, _ = self.stop()
        self.assertLess(time.time() - t0, 15)
        self.assertEqual(out["decision"], "block")
        self.assertIn("PYTHON_SYNTAX_ERROR", out["reason"])  # found in the same run as the timeout

    def test_project_interpreter_runs_the_tests(self):  # D4
        fake = self.write(".venv/bin/python", "#!/bin/sh\n"
                          "if [ \"$1\" = -c ]; then exit 1; fi\n"
                          "echo 'FAIL: test_from_venv (m.T)'; echo 'Ran 1 test'; exit 1\n")
        os.chmod(fake, 0o755)
        self.start()
        self.write("tests/test_x.py", PASSING)
        out = self.stop()[1]
        self.assertEqual(out["decision"], "block")
        self.assertIn("test_from_venv", out["reason"])
        self.assertIn(".venv/bin/python -m unittest", out["reason"])


class TestGatePostEdit(GateBase):
    def edit(self, path, session="s1"):
        return self.gate("post-edit", {"session_id": session, "tool_input": {"file_path": str(path)}})

    def test_syntax_error_blocks(self):
        bad = self.write("bad.py", "def f(:\n")
        proc = self.edit(bad)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("PYTHON_SYNTAX_ERROR", proc.stderr)
        self.assertIn("bad.py:1", proc.stderr)

    def test_clean_file_passes(self):
        self.assertEqual(self.edit(self.write("ok.py", "x = 1\n")).returncode, 0)

    def test_loop_nudge_fires_once_per_threshold(self):
        self.write(".harness/config.yaml", "verify:\n  loop_edit_threshold: 3\n")
        ok = self.write("ok.py", "x = 1\n")
        codes = [self.edit(ok).returncode for _ in range(5)]
        self.assertEqual(codes, [0, 0, 2, 0, 0])
        proc = self.edit(ok)  # 6th edit -> second threshold
        self.assertEqual(proc.returncode, 2)
        self.assertIn("edited 6 times", proc.stderr)

    def test_loop_counts_are_per_session(self):
        self.write(".harness/config.yaml", "verify:\n  loop_edit_threshold: 2\n")
        ok = self.write("ok.py", "x = 1\n")
        self.assertEqual(self.edit(ok, "a").returncode, 0)
        self.assertEqual(self.edit(ok, "b").returncode, 0)

    def test_garbage_stdin_allows(self):
        self.assertEqual(self.gate("post-edit", raw="\x00garbage").returncode, 0)

    def test_missing_file_path_allows(self):
        self.assertEqual(self.gate("post-edit", {"tool_input": {}}).returncode, 0)

    def test_escape_hatch(self):
        bad = self.write("bad.py", "def f(:\n")
        proc = self.gate("post-edit", {"tool_input": {"file_path": str(bad)}}, env={"KHOROS_GATE": "off"})
        self.assertEqual(proc.returncode, 0)

    def test_committed_test_tampering_caught_by_gate_stop(self):
        self.write("tests/test_x.py", PASSING)
        self.commit_all("initial test")
        self.start()
        self.write(
            "tests/test_x.py",
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    @unittest.skip('later')\n    def test_ok(self):\n        self.assertTrue(True)\n",
        )
        self.commit_all("skip test")
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("TEST_MUTATION_BLOCKED", out.get("reason", ""))

    def test_plugin_is_the_single_source_and_works_standalone(self):
        import shutil
        repo = GATE.parent.parent
        plugin_dir = repo / "plugin"
        for name in ("khoros", "khoros-gate"):  # bin/ only points into the plugin: one copy of every file
            self.assertTrue((repo / "bin" / name).is_symlink(), name)
            self.assertEqual((repo / "bin" / name).resolve(), (plugin_dir / "bin" / name).resolve())
        self.assertEqual(sorted(p.name for p in (repo / ".harness").iterdir() if p.is_file()), ["config.yaml"])

        with tempfile.TemporaryDirectory() as pd:
            copied_plugin = Path(pd) / "khoros-plugin"
            shutil.copytree(plugin_dir, copied_plugin)
            standalone_gate = copied_plugin / "bin" / "khoros-gate"
            self.start()
            self.write("tests/test_x.py", FAILING)
            clean_env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_GATE", "KHOROS_VERIFY_DEPTH")}
            proc = subprocess.run(
                [sys.executable, str(standalone_gate), "stop"],
                input=json.dumps({"session_id": "s1", "cwd": str(self.ws)}),
                capture_output=True, text=True, timeout=60, cwd=str(self.ws), env=clean_env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out.get("decision"), "block")


def load_gate_module():
    from importlib.machinery import SourceFileLoader
    import importlib.util
    loader = SourceFileLoader("khoros_gate_mod", str(GATE))
    spec = importlib.util.spec_from_loader("khoros_gate_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


JUNIT_REPORTER = (
    "import pathlib, sys\n"
    "fails = [l for l in pathlib.Path('failing.txt').read_text().split() if l]\n"
    "out = pathlib.Path('app/build/test-results/test'); out.mkdir(parents=True, exist_ok=True)\n"
    "cases = ''.join(f'<testcase classname=\"com.x.AppTest\" name=\"{n}\">' + "
    "('<failure message=\"boom\"/>' if n in fails else '') + '</testcase>' for n in ['a', 'b', 'c'])\n"
    "(out / 'TEST-com.x.AppTest.xml').write_text(f'<testsuite name=\"com.x.AppTest\">{cases}</testsuite>')\n"
    "print('BUILD FAILED' if fails else 'BUILD SUCCESSFUL')\n"
    "sys.exit(1 if fails else 0)\n"
)


class TestV5GateFixes(GateBase):
    """Khoros v5 P0: the gate must not release real failures, and must not redo work it already did."""

    def test_baseline_timeout_is_unknown_not_preexisting(self):  # P0-1, audit high
        mod = load_gate_module()
        failed = [{"command": "t", "status": "failed", "failing_ids": ["x"]}]
        new, pre = mod.classify_failures(failed, [{"command": "t", "status": "timeout", "failing_ids": None}])
        self.assertEqual((new, pre), ({"t": ["x"]}, {}))
        new, pre = mod.classify_failures(failed, [{"command": "t", "status": "failed", "failing_ids": ["x"]}])
        self.assertEqual((new, pre), ({}, {"t": ["x"]}))

    def test_slow_baseline_does_not_release_a_new_failure(self):  # P0-1, end to end
        # the session's tree fails fast; the starting tree (no FAST file) is slow and times out
        self.write(".harness/config.yaml",
                   'verify:\n  test_command: "if [ -f FAST ]; then exit 1; else sleep 30; fi"\n  test_timeout: 3\n')
        self.commit_all("cfg")
        self.start()
        self.write("FAST", "")
        self.write("a.py", "x = 1\n")
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)
        self.assertEqual(out.get("decision"), "block", out)
        self.assertIn("baseline run", out["reason"] + json.dumps(out))

    def test_green_tree_is_not_reverified_on_later_turns(self):  # P0-2, audit high
        counter = Path(self.tmp.name) / "runs.txt"
        self.write(".harness/config.yaml", f'verify:\n  test_command: "echo run >> {counter}"\n')
        self.commit_all("cfg")
        self.start()
        self.write("a.py", "x = 1\n")
        for _ in range(3):  # one edit, then Q&A turns
            self.assertEqual(self.stop()[1], {})
        self.assertEqual(counter.read_text().count("run"), 1)
        self.write("a.py", "x = 2\n")  # new work: verify again
        self.stop()
        self.assertEqual(counter.read_text().count("run"), 2)

    def test_given_up_tree_is_not_reverified(self):  # P0-2
        counter = Path(self.tmp.name) / "runs.txt"
        self.write(".harness/config.yaml", f'verify:\n  test_command: "echo run >> {counter}; test ! -f BAD"\n'
                                           "  max_stop_blocks: 1\n")
        self.commit_all("cfg")
        self.start()
        self.write("BAD", "")  # red only since this session: the baseline passes
        self.write("a.py", "x = 1\n")
        self.assertEqual(self.stop()[1]["decision"], "block")
        runs = counter.read_text().count("run")  # the session run and the one baseline run
        self.stop()  # stall: released
        self.stop()
        self.stop()
        self.assertEqual(counter.read_text().count("run"), runs)

    def test_resume_keeps_the_session_baseline(self):  # P0-3
        self.start()
        self.write("tests/test_x.py", FAILING)
        self.start({"source": "resume"})
        self.assertEqual(self.stop()[1].get("decision"), "block")

    def test_tests_that_did_not_run_are_reported_once(self):  # P0-6
        self.write(".harness/config.yaml", "verify:\n  test_command: \"echo 'Ran 0 tests in 0.000s'\"\n")
        self.commit_all("cfg")
        self.start()
        self.write("a.py", "x = 1\n")
        rc, out, _ = self.stop()
        self.assertNotIn("decision", out)
        self.assertIn("tests did not run", out["systemMessage"])
        self.write("a.py", "x = 2\n")
        self.assertEqual(self.stop()[1], {})

    def test_a_gradle_run_that_executed_nothing_is_reported_as_untested(self):
        self.write("gradlew", "#!/bin/sh\necho 'BUILD SUCCESSFUL in 854ms'\necho '65 actionable tasks: 65 up-to-date'\n")
        (self.ws / "gradlew").chmod(0o755)
        self.write(".harness/config.yaml", "verify:\n  test_command: \"./gradlew allTests\"\n")
        self.commit_all("cfg")
        self.start()
        self.write("a.py", "x = 1\n")
        rc, out, _ = self.stop()
        self.assertNotIn("decision", out)
        self.assertIn("Gradle executed no task (65 actionable tasks: 65 up-to-date)", out["systemMessage"])
        self.assertIn("No test ran", out["systemMessage"])
        events = [json.loads(l) for l in (self.ws / ".git" / "khoros" / "events.jsonl").read_text().splitlines()]
        self.assertTrue([e for e in events if e.get("event") == "verified"][-1]["untested"])
        self.write("a.py", "x = 2\n")
        self.assertEqual(self.stop()[1], {})  # said once per session

    def test_junit_reports_give_gradle_failure_ids_and_a_working_baseline(self):  # P0-8
        self.write("report.py", JUNIT_REPORTER)
        self.write("failing.txt", "a\n")  # red before the session
        self.write(".gitignore", "build/\n")
        self.write(".harness/config.yaml", f'verify:\n  test_command: "{sys.executable} report.py"\n')
        self.commit_all("red")
        self.start()
        self.write("other.py", "x = 1\n")
        rc, out, _ = self.stop()
        self.assertNotIn("decision", out)  # a pre-existing JUnit failure does not block
        self.assertIn("com.x.AppTest.a", out["systemMessage"])
        self.write("failing.txt", "a\nb\n")
        self.write("other.py", "x = 2\n")
        out = self.stop()[1]
        self.assertEqual(out.get("decision"), "block")
        new_line = out["reason"].split("New failures since this session started: ")[1].split("\n")[0]
        self.assertEqual(new_line, "{} report.py: com.x.AppTest.b".format(sys.executable))

    def test_first_code_edit_prefetches_the_baseline_in_the_background(self):  # P0-1
        self.write("app.py", APP_RED)
        self.write("tests/test_app.py", APP_TEST)
        self.commit_all("red")
        self.start()
        self.write("app.py", APP_RED + "\n# edit\n")
        self.gate("post-edit", {"tool_input": {"file_path": str(self.ws / "app.py")}}, env={"KHOROS_PREFETCH": "on"})
        deadline = time.time() + 60
        while time.time() < deadline and not (list(self.khoros_dir().glob("baseline-*.json"))
                                               and not list(self.khoros_dir().glob("baseline-*.lock"))):
            time.sleep(0.2)
        self.assertTrue(list(self.khoros_dir().glob("baseline-*.json")), "background baseline was not cached")
        self.assertFalse(list(self.khoros_dir().glob("baseline-*.lock")))
        rc, out, _ = self.stop()
        self.assertNotIn("decision", out)
        self.assertIn("pre-date this session", out["systemMessage"])
        deadline = time.time() + 10  # the background run removes its worktree on the way out
        while time.time() < deadline and len(self.worktrees()) > 1:
            time.sleep(0.2)
        self.assertEqual(len(self.worktrees()), 1)


class TestV5TestTampering(GateBase):
    TWO = ("import unittest\n\nclass T(unittest.TestCase):\n"
           "    def test_one(self):\n        self.assertTrue(True)\n"
           "    def test_two(self):\n        self.assertTrue(True)\n")

    def setUp(self):
        super().setUp()
        self.write("tests/test_x.py", self.TWO)
        self.commit_all("tests")
        self.start()

    def test_renaming_a_test_is_not_tampering(self):  # P0-5
        self.write("tests/test_x.py", self.TWO.replace("test_two", "test_two_renamed"))
        rc, out, _ = self.stop()
        self.assertNotIn("TEST_MUTATION_BLOCKED", json.dumps(out))

    def test_deleting_a_test_blocks(self):  # P0-5
        self.write("tests/test_x.py", self.TWO.split("    def test_two")[0])
        out = self.stop()[1]
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("TEST_MUTATION_BLOCKED", out["reason"])
        self.assertIn("ask the user", out["reason"])

    def test_deleting_a_kotlin_test_blocks(self):  # P0-5: @Test fun name(), not only fun test*()
        kt = ("class AppTest {\n    @Test\n    fun addsNumbers() { assertEquals(3, 1 + 2) }\n"
              "    @Test\n    fun multiplies() { assertEquals(6, 2 * 3) }\n}\n")
        self.write("src/test/kotlin/AppTest.kt", kt)
        self.commit_all("kt")
        self.start({"session_id": "s2"})
        self.write("src/test/kotlin/AppTest.kt", kt.split("    @Test\n    fun multiplies")[0] + "}\n")
        out = self.stop({"session_id": "s2"})[1]
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("TEST_MUTATION_BLOCKED", out["reason"])

    def test_deleting_a_whole_test_file_blocks(self):  # git rm of a test file used to pass unnoticed
        (self.ws / "tests" / "test_x.py").unlink()
        self.write("app.py", "x = 1\n")
        out = self.stop()[1]
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("2 test(s) deleted without replacement", out["reason"])

    def test_moving_tests_into_new_files_is_not_tampering(self):  # task-049 style split, files not yet committed
        self.write("tests/test_x.py", "import unittest\n")
        self.write("tests/test_one.py", self.TWO.split("    def test_two")[0])
        self.write("tests/test_two.py", "import unittest\n\nclass T2(unittest.TestCase):\n"
                                        "    def test_two(self):\n        self.assertTrue(True)\n")
        out = self.stop()[1]
        self.assertNotIn("TEST_MUTATION_BLOCKED", json.dumps(out))

    def test_moving_fewer_tests_than_were_removed_still_blocks(self):
        self.write("tests/test_x.py", "import unittest\n")
        self.write("tests/test_one.py", self.TWO.split("    def test_two")[0])  # test_two is gone
        out = self.stop()[1]
        self.assertIn("1 test(s) deleted without replacement", out.get("reason", ""))

    def test_allow_test_mutation_on_is_honoured(self):  # P0-4: the documented key used to be ignored
        self.write(".harness/config.yaml", "verify:\n  allow_test_mutation: on\n")
        self.commit_all("cfg")
        self.start({"session_id": "s3"})
        self.write("tests/test_x.py", self.TWO.split("    def test_two")[0])
        out = self.stop({"session_id": "s3"})[1]
        self.assertNotIn("TEST_MUTATION_BLOCKED", json.dumps(out))


BIG_MODULE = "".join(f"def f{i}(x):\n    return x + {i}\n\n" for i in range(20))  # 60 lines of code


class TestReviewAtDelivery(GateBase):
    """Quality first: a large green change gets one request for a fresh-context review before finishing."""

    def test_large_green_change_asks_for_review_once(self):
        self.start()
        self.write("big.py", BIG_MODULE)
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("/code-review", out["reason"])
        self.assertIn("correctness defects only", out["reason"])
        self.assertEqual(self.stop()[1], {})  # stopping again on the same tree is not blocked
        self.write("big.py", BIG_MODULE + "def g():\n    return 1\n")  # a small fix after the review
        self.assertEqual(self.stop()[1], {})

    def test_a_second_large_change_asks_again(self):
        self.start()
        self.write("big.py", BIG_MODULE)
        self.assertEqual(self.stop()[1].get("decision"), "block")
        self.write("big2.py", BIG_MODULE)
        self.assertEqual(self.stop()[1].get("decision"), "block")

    def test_small_change_and_review_off_do_not_ask(self):
        self.start()
        self.write("small.py", "x = 1\n")
        self.assertNotIn("decision", self.stop()[1])  # only the "tests did not run" note
        self.write(".harness/config.yaml", "verify:\n  review: off\n")
        self.commit_all("cfg")
        self.start({"session_id": "s2"})
        self.write("big.py", BIG_MODULE)
        self.assertNotIn("decision", self.stop({"session_id": "s2"})[1])


KHOROS = GATE.parent / "khoros"


class TestCli(GateBase):
    def khoros(self, *args, stdin=""):
        env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_GATE", "KHOROS_VERIFY_DEPTH", "KHOROS_PRE_PUSH")}
        return subprocess.run([sys.executable, str(KHOROS), *args], input=stdin, capture_output=True, text=True,
                              timeout=120, cwd=str(self.ws), env=env)

    def push_line(self, sha):
        return f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n"

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(self.ws), capture_output=True,
                              text=True).stdout.strip()

    def test_init_writes_config_with_detected_tests_and_installs_hook(self):
        self.write("tests/test_x.py", PASSING)
        proc = self.khoros("init", "--pre-push")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cfg = (self.ws / ".harness" / "config.yaml").read_text()
        self.assertIn("# detected:", cfg)
        self.assertIn("review: on", cfg)
        hook = self.ws / ".git" / "hooks" / "pre-push"
        self.assertTrue(os.access(hook, os.X_OK))
        self.assertIn("pre-push", hook.read_text())

    def test_init_leaves_a_foreign_pre_push_hook_alone(self):
        hook = self.ws / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\necho mine\n")
        self.assertEqual(self.khoros("init", "--pre-push").returncode, 1)
        self.assertEqual(hook.read_text(), "#!/bin/sh\necho mine\n")

    def test_pre_push_passes_green_and_refuses_red(self):
        self.write("tests/test_x.py", PASSING)
        self.commit_all("green")
        proc = self.khoros("pre-push", "origin", "url", stdin=self.push_line(self.head()))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.write("tests/test_x.py", FAILING)
        self.commit_all("red")
        proc = self.khoros("pre-push", "origin", "url", stdin=self.push_line(self.head()))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("push refused", proc.stderr)

    def test_pre_push_verifies_the_pushed_commit_not_the_work_tree(self):
        self.write("tests/test_x.py", FAILING)
        self.commit_all("red")
        self.write("tests/test_x.py", PASSING)  # fixed locally, but not committed: the push would ship red
        proc = self.khoros("pre-push", "origin", "url", stdin=self.push_line(self.head()))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(len(self.worktrees()), 1)

    def test_pre_push_ignores_branch_deletion(self):
        proc = self.khoros("pre-push", "origin", "url", stdin=f"(delete) {'0' * 40} refs/heads/x {'1' * 40}\n")
        self.assertEqual(proc.returncode, 0)

    def test_doctor_reports_gate_state(self):
        proc = self.khoros("doctor")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("✗ gate has run here", proc.stdout)
        self.start()
        self.assertIn("✓ gate has run here: 1 session(s)", self.khoros("doctor").stdout)


class TestAntigravityHost(GateBase):
    """The same gate under Antigravity's hook contract (agy-customizations/docs/hooks.md)."""

    def agy(self, sub, **payload):
        data = {"conversationId": "c1", "workspacePaths": [str(self.ws)], "transcriptPath": "", **payload}
        env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_GATE", "KHOROS_VERIFY_DEPTH")}
        env["KHOROS_PREFETCH"] = "off"
        plugin = GATE.resolve().parent.parent  # Antigravity runs hooks from the plugin dir, not the repo
        proc = subprocess.run([sys.executable, str(GATE), sub, "--host", "antigravity"], input=json.dumps(data),
                              capture_output=True, text=True, timeout=120, env=env, cwd=str(plugin))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)  # every hook must answer with a JSON object

    def opt_in(self):
        self.write(".harness/config.yaml", "verify:\n  gate: on\n")
        self.commit_all("opt in")

    def edit(self, rel, tool="replace_file_content", key="TargetFile"):
        return self.agy("post-edit", toolCall={"name": tool, "args": {key: str(self.ws / rel)}})

    def test_projects_without_config_are_left_alone(self):  # a global plugin must not run every repo's tests
        self.assertEqual(self.agy("session-start"), {})
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.agy("stop", terminationReason="NO_TOOL_CALL"), {})
        self.assertFalse(self.khoros_dir().exists())

    def test_failing_tests_continue_the_loop(self):
        self.opt_in()
        self.agy("session-start")
        self.write("tests/test_x.py", FAILING)
        out = self.agy("stop", terminationReason="NO_TOOL_CALL")
        self.assertEqual(out["decision"], "continue")
        self.assertIn("khoros gate: verification failed (attempt 1/3)", out["reason"])

    def test_user_cancel_and_errors_are_never_pushed_on(self):
        self.opt_in()
        self.agy("session-start")
        self.write("tests/test_x.py", FAILING)
        for reason in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS"):
            self.assertEqual(self.agy("stop", terminationReason=reason), {}, reason)

    def test_post_edit_findings_arrive_before_the_next_model_call(self):
        self.opt_in()
        self.agy("session-start")
        self.write("calc.py", "def add(a, b) return a + b\n")
        self.assertEqual(self.edit("calc.py"), {})  # PostToolUse output is ignored by Antigravity
        out = self.agy("pre-invocation")
        self.assertIn("PYTHON_SYNTAX_ERROR", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self.agy("pre-invocation"), {})  # delivered once
        self.write("ok.py", "x = 1\n")
        self.edit("ok.py", tool="edit_file", key="Path")
        self.assertEqual(self.agy("pre-invocation"), {})

    def test_read_tools_are_not_edits(self):
        self.opt_in()
        self.write("calc.py", "def add(a, b) return a + b\n")
        self.assertEqual(self.edit("calc.py", tool="view_file", key="AbsolutePath"), {})
        self.assertEqual(self.agy("pre-invocation"), {})

    def test_allow_notes_are_queued_for_the_next_turn(self):
        self.write(".harness/config.yaml", "verify:\n  max_stop_blocks: 1\n")
        self.commit_all("opt in")
        self.agy("session-start")
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.agy("stop", terminationReason="NO_TOOL_CALL")["decision"], "continue")
        self.write("a.py", "x = 1\n")
        self.assertEqual(self.agy("stop", terminationReason="NO_TOOL_CALL"), {})  # gave up
        note = self.agy("pre-invocation")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("gave up after 1 attempts", note)

    def test_review_request_uses_a_subagent(self):
        self.opt_in()
        self.agy("session-start")
        self.write("big.py", BIG_MODULE)
        out = self.agy("stop", terminationReason="NO_TOOL_CALL")
        self.assertEqual(out["decision"], "continue")
        self.assertIn("fresh subagent", out["reason"])
        self.assertNotIn("/code-review", out["reason"])

    def test_root_hooks_json_wires_every_event_for_antigravity(self):
        hooks = json.loads((GATE.resolve().parent.parent / "hooks.json").read_text())["khoros-gate"]
        self.assertEqual(set(hooks), {"SessionStart", "PostToolUse", "PreInvocation", "Stop"})
        for event in ("SessionStart", "PreInvocation", "Stop"):
            self.assertIn("--host antigravity", hooks[event][0]["command"])
        matcher = hooks["PostToolUse"][0]["matcher"]
        for tool in ("write_to_file", "replace_file_content", "multi_replace_file_content", "edit_file", "write_file"):
            self.assertIn(tool, matcher.split("|"))


class TestBranchSwitch(GateBase):
    """The Project A run of 2026-11-28: a session that starts on a stacked branch, switches to main and merges."""

    def stacked(self):
        self.write("tests/test_x.py", PASSING)
        self.commit_all("base")
        self.git("checkout", "-q", "-b", "t46")
        self.write("lib46.py", "x = 46\n")
        self.commit_all("t46")
        self.git("checkout", "-q", "-b", "t47")
        self.write("big47.py", BIG_MODULE)
        self.write("tests/test_t47.py", PASSING.replace("test_ok", "test_47"))  # exists only on t47
        self.commit_all("t47")

    def test_switch_and_merge_is_not_session_work(self):
        self.stacked()
        self.start()  # on t47
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "t46", "-m", "merge t46")
        rc, out, proc = self.stop()
        self.assertEqual(rc, 0, proc.stderr)
        self.assertNotIn("decision", out)  # neither t47's code reversed nor its test "deleted"
        self.assertNotIn("TEST_MUTATION_BLOCKED", json.dumps(out))

    def test_new_branch_after_switch_counts_only_its_own_code(self):
        self.stacked()
        self.start()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "t46", "-m", "merge t46")
        self.git("checkout", "-q", "-b", "t49")
        self.write("small49.py", "y = 49\n")
        self.assertNotIn("decision", self.stop()[1])  # 1 line: no review, nothing reversed
        self.write("big49.py", BIG_MODULE)
        out = self.stop()[1]
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("added 61 lines of code in 2 file(s)", out["reason"])

    def test_a_move_counts_once_for_review(self):
        self.write("suite.py", BIG_MODULE)
        self.commit_all("suite")
        self.start()
        (self.ws / "suite.py").unlink()
        half = BIG_MODULE.split("def f10")
        self.write("part_a.py", half[0])
        self.write("part_b.py", "def f10" + half[1])
        out = self.stop()[1]
        self.assertIn("added 60 lines", out.get("reason", ""))


class TestReviewCountsOnlyThisSessionsCode(GateBase):
    """Project A, 2026-11-28 19:55: task-047 merged into main from elsewhere while the session was open was counted
    as the session's 314 lines."""

    def test_work_merged_in_from_elsewhere_does_not_ask_for_review(self):
        self.git("checkout", "-q", "-b", "o47")
        self.write("scripts47.py", BIG_MODULE)
        self.git("add", "-A")
        env = dict(os.environ, GIT_COMMITTER_DATE="2026-01-01T10:00:00", GIT_AUTHOR_DATE="2026-01-01T10:00:00")
        subprocess.run(["git", "commit", "-qm", "o47"], cwd=str(self.ws), check=True, env=env)
        self.git("checkout", "-q", "main")
        self.start()
        self.git("merge", "-q", "--no-ff", "o47", "-m", "merge o47")
        self.write("tiny.py", "z = 1\n")
        self.assertNotIn("decision", self.stop()[1])

    def test_committed_work_of_this_session_counts(self):
        self.start()
        self.write("big.py", BIG_MODULE)
        self.commit_all("work")
        out = self.stop()[1]
        self.assertIn("added 60 lines of code in 1 file(s)", out.get("reason", ""))


class TestConcurrentSessions(GateBase):
    def test_a_second_session_in_the_same_checkout_is_warned(self):
        self.start({"session_id": "first-session"})
        proc = self.start({"session_id": "second-session"})
        out = json.loads(proc.stdout)
        self.assertIn("another session (first-se) was active in this checkout", out["systemMessage"])
        self.assertIn("claude -w", out["hookSpecificOutput"]["additionalContext"])

    def test_a_lone_session_is_silent(self):
        self.assertEqual(self.start().stdout, "")


if __name__ == "__main__":
    unittest.main()
