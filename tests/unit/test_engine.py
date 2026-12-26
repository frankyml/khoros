"""The run engine (RFC v6 §3.5): scheduling, workers, liveness, budgets, parking, circuit breaker, run control.
Workers are tests/unit/fake_claude.py: no test calls the real `claude`."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import signal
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
import engine as eng  # noqa: E402
from board import Board, BoardError  # noqa: E402

KHOROS = ROOT / "bin" / "khoros"
FAKE = Path(__file__).resolve().parent / "fake_claude.py"
PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
CONFIG = """verify:
  gate: on
run:
  stall_minutes: {stall}
  max_questions: {questions}
  max_landings: {landings}
  notify: {notify}
engine:
  lanes: {lanes}
  min_free_mb: 1
  max_gate_failures: {gate_failures}
  sandbox: {sandbox}
  watchdog: {watchdog}
  pass_env: [FAKE_*]
budget:
  unit_tokens: {unit}
"""


def load_cli():
    loader = importlib.machinery.SourceFileLoader("khoros_cli", str(KHOROS.resolve().with_name("khoros.py")))
    spec = importlib.util.spec_from_loader("khoros_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


CLI = load_cli()


class EngineBase(unittest.TestCase):
    config = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._home = _isolated_state.home_outside_tmp()  # the owner's home, outside the sandboxes' private /tmp
        self.addCleanup(self._home.cleanup)
        self.ws = Path(self.tmp.name).resolve() / "repo"
        self.ws.mkdir()
        self.state_root = Path(self.tmp.name) / "state"
        # the plan sits in the repository's git folder: a sandboxed worker sees the main checkout, read-only
        self.env = {"KHOROS_STATE_DIR": str(self.state_root), "KHOROS_CLAUDE_BIN": str(FAKE),
                    "FAKE_KHOROS": str(KHOROS), "FAKE_CLAUDE_PLAN": str(self.ws / ".git" / "fake-plan.json"),
                    "HOME": str(Path(self._home.name).resolve() / "home")}
        self._old = {k: os.environ.get(k) for k in (*self.env, "KHOROS_VERIFY_DEPTH", "FAKE_CLAUDE_PLAN_JSON")}
        os.environ.update(self.env)
        # the engine runs the gate in this process: inside `khoros verify` of this repository, the depth marker would
        # make the scratch repository's own test runs look nested
        os.environ.pop("KHOROS_VERIFY_DEPTH", None)
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "tester"]):
            subprocess.run(["git", *args], cwd=str(self.ws), check=True)
        self.plan({})
        cfg = {"stall": 15, "questions": 5, "landings": 10, "lanes": 2, "gate_failures": 3, "unit": 150000,
               "sandbox": "bwrap", "watchdog": "off", "notify": "off", **self.config}
        self.write(".harness/config.yaml", CONFIG.format(**cfg))
        self.write("tests/test_x.py", PASSING)
        self.write(".gitignore", "*.db\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        _isolated_state.owner_init(self.ws)  # the owner sets the project up (`khoros init`)
        self.state = CLI.state_dir(self.ws) if hasattr(CLI, "state_dir") else None
        from verifier import state_dir
        self.state = state_dir(self.ws)
        eng.record_selftest(self.state, True, [])  # the gate-selftest passed for this code (tested on its own)

    def tearDown(self):
        # a detached engine of this test may still be finishing (its last log lines, its pid file) after the run
        # reached the state the test waited for: let it end before its folders go
        deadline = time.time() + 30
        while engine_processes() and time.time() < deadline:
            time.sleep(0.2)
        for pid in engine_processes():
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def write(self, rel, text):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True,
                              text=True).stdout.strip()

    def k(self, *args, env=None):
        e = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
        e.update(env or {})
        return subprocess.run([sys.executable, str(KHOROS), *args], cwd=str(self.ws), capture_output=True,
                              text=True, timeout=300, env=e)

    def plan(self, plan):
        Path(self.env["FAKE_CLAUDE_PLAN"]).write_text(json.dumps(plan))
        os.environ["FAKE_CLAUDE_PLAN_JSON"] = json.dumps(plan)  # read-only roles see no file of the repository

    def create(self, tid, deps="", files=None, kind="feature", priority="Q2"):
        bb = Board(self.ws)
        try:
            bb.create(tid, f"title {tid}", priority=priority, task_type=kind,
                      depends_on=[d for d in deps.split(",") if d], files=files or [f"src/{tid.replace('-', '_')}.py",
                                                                              "tests/"],
                      criteria=[f"{tid} works"])
        finally:
            bb.db.close()

    def engine(self, ids=(), clock=time.time, run_id=None, mode="technical"):
        run_id = run_id or eng.new_run_id()
        bb = Board(self.ws)
        # engine.sandbox: off goes with the owner's confirmation at `khoros run`, which pins it on the run
        pin = {"sandbox": "off"} if self.config.get("sandbox") == "off" else {}
        bb.run_start(run_id, mode, os.getpid(), eng.installed_version(CLI.this_version()),
                     {"ids": list(ids), **pin})
        bb.db.close()
        e = eng.Engine(self.ws, self.state, run_id, CLI.engine_ops(self.ws), clock=clock, tick=0.2, grace=1)
        return e

    def run_engine(self, e, timeout=240, on_idle=None):
        """Run the engine's loop until it ends by itself (DONE, HALTED, PAUSED for a new version), or until it says
        that it waits (PAUSED, with a reason): then stop it as `khoros run stop` does (on_idle: called once instead,
        the first time, as the owner acting while the run waits). A run that has nothing to do and neither ends nor
        says why is a failure. -> the final state."""
        out = io.StringIO()
        box = {}
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            def main():  # the engine's board connection belongs to the thread that runs it
                box["start"] = e.start()
                if box["start"][0]:
                    box["final"] = e.loop()

            th = threading.Thread(target=main, daemon=True)
            th.start()
            deadline = time.time() + timeout
            idle_since = None
            while th.is_alive() and time.time() < deadline:
                time.sleep(0.3)
                bb = Board(self.ws)
                try:
                    # idle: no lane thread of the engine alive (a lane spans its claim, phases, gate and release),
                    # no lease and nothing ready, for a moment
                    row = e.run_row(bb)
                    tasks, ids = bb.list(), e.scope_ids(row)
                    busy = any(t.is_alive() for t in list(e.lanes.values())) or bool(bb.leases()) or \
                        bool(eng.ready_tasks(tasks, ids or None, row["mode"]))  # a PENDING brief is ready in its run's mode
                    if busy or box.get("silent"):
                        idle_since = None
                        continue
                    idle_since = idle_since or time.time()
                    says = row["state"] == "PAUSED" and row["reason"]
                    if time.time() - idle_since > 1.2 and says and on_idle is not None and not box.get("acted"):
                        box["acted"], idle_since = True, None
                        on_idle()
                    elif time.time() - idle_since > (1.2 if says else 15):  # (a loaded machine needs a moment to end)
                        box["silent"] = "" if says else f"{row['state']}: " + ", ".join(
                            f"{t['id']} {t['status']}" for t in tasks)
                        box["waited"] = says
                        bb.run_set(e.run_id, expect=eng.LIVE_STATES, state="STOPPING", reason="test: idle")
                finally:
                    bb.db.close()
            th.join(60)
        self.output, self.waited = out.getvalue(), box.get("waited") or ""
        self.assertFalse(th.is_alive(), "the engine did not end")
        self.assertTrue(box["start"][0], box["start"][1])
        self.assertFalse(box.get("silent"), "the run had nothing to do, and neither ended nor said what it waits for")
        return box.get("final")

    def status(self, tid):
        bb = Board(self.ws)
        try:
            return bb.get(tid)
        finally:
            bb.db.close()

    def ledger(self, kind):
        from ledger import ledger_path, read
        return [r for r in read(ledger_path(self.ws)) if r["kind"] == kind]

    def events(self, tid):
        bb = Board(self.ws)
        try:
            return [(e["kind"], e["actor"], e["data"]) for e in bb.events(tid)]
        finally:
            bb.db.close()


class TestScheduling(unittest.TestCase):
    def t(self, tid, status="PENDING", deps=(), prio="Q2", created=0):
        return {"id": tid, "status": status, "depends_on": list(deps), "priority": prio, "created_at": created,
                "payload": {}}

    def test_ready_order_is_priority_then_most_dependents(self):
        tasks = [self.t("a", created=1), self.t("b", created=2), self.t("c", prio="Q1", created=3),
                 self.t("d", deps=["b"]), self.t("e", deps=["d"]), self.t("f", status="BLOCKED"),
                 self.t("g", deps=["x"]), self.t("x", status="LANDED"), self.t("h", status="PARKED")]
        self.assertEqual([t["id"] for t in eng.ready_tasks(tasks)], ["c", "b", "g", "a"])
        self.assertEqual([t["id"] for t in eng.ready_tasks(tasks, ["a", "d"])], ["a"])

    def test_scope_overlap(self):
        self.assertTrue(eng.scopes_overlap(["src/"], ["src/a.py"]))
        self.assertTrue(eng.scopes_overlap(["src/*.py"], ["src/a.py"]))
        self.assertTrue(eng.scopes_overlap(["src/a"], ["src/a/b.py"]))
        self.assertTrue(eng.scopes_overlap([], ["x"]))  # an empty scope says nothing
        self.assertFalse(eng.scopes_overlap(["src/a.py"], ["src/ab.py"]))
        self.assertFalse(eng.scopes_overlap(["src/a/"], ["docs/"]))
        self.assertFalse(eng.scopes_overlap(["app/**/*.kt"], ["server/x.kt"]))

    def test_a_dot_scope_is_the_whole_repo_and_a_dotdot_scope_is_refused(self):
        for whole in (".", "./", ".//", "././"):
            with self.subTest(whole):
                self.assertTrue(eng.scopes_overlap([whole], ["src/a.py"]))
                self.assertTrue(eng.scopes_overlap(["docs/x.md"], [whole]))
        for outside in ("..", "../x", "src/../../etc", "src\\..\\..", "C:/x", "c:\\x", "C:x", "\\\\host\\share"):
            with self.subTest(outside):
                self.assertTrue(eng.scopes_overlap([outside], ["src/a.py"]))  # never run beside anything
                self.assertIn("not a relative path inside the repository", eng.scope_refusal(["src/", outside]))
        self.assertEqual(eng.scope_refusal(["src/", ".github/x.yml", "."]), "")
        self.assertFalse(eng.scopes_overlap(["./src/a.py"], ["src/b.py"]))

    def test_stream_meter_counts_each_message_once_and_sees_limits(self):
        m = eng.StreamMeter(time.time)
        for line in [{"type": "assistant", "message": {"id": "m1", "usage": {"output_tokens": 10}}},
                     {"type": "assistant", "message": {"id": "m1", "usage": {"output_tokens": 10}}},
                     {"type": "assistant", "message": {"id": "m2", "usage": {"output_tokens": 5}}},
                     {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1}}]:
            m.feed(json.dumps(line))
        self.assertEqual(m.usage()["output_tokens"], 15)
        self.assertIsNone(m.limited)
        m.feed("not json")
        self.assertEqual(m.lines, 5)
        m.feed(json.dumps({"type": "result", "usage": {"output_tokens": 40}, "total_cost_usd": 0.5, "num_turns": 2}))
        self.assertEqual((m.usage()["output_tokens"], m.usage()["cost_usd"]), (40, 0.5))
        m.feed(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 99}}))
        self.assertEqual(m.limited, 99.0)

    def test_stream_meter_counts_what_a_real_stream_carries(self):
        """The Project C runs of 2026-12: 5.6 million output tokens, 138 thousand on the live meter. An assistant line
        has its message's usage as it was at the start; message_delta has the real one; several results add up."""
        usage = {"input_tokens": 2, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 100,
                 "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0}}

        def message(mid, final, parent=None):
            start = {**usage, "output_tokens": 4}
            ev = lambda e: {"type": "stream_event", "parent_tool_use_id": parent, "event": e}  # noqa: E731
            return [ev({"type": "message_start", "message": {"id": mid, "model": "claude-opus-5-6", "usage": start}}),
                    ev({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "x"}}),
                    {"type": "assistant", "parent_tool_use_id": parent,
                     "message": {"id": mid, "model": "claude-opus-5-6", "usage": start}},
                    ev({"type": "message_delta", "usage": {**usage, "output_tokens": final // 2}}),
                    ev({"type": "message_delta", "usage": {**usage, "output_tokens": final}})]

        m = eng.StreamMeter(time.time)
        a, b = message("m1", 3000), message("m2", 1000, parent="toolu_1")  # a subagent's, streamed at the same time
        lines = [a[0], b[0], *a[1:], *b[1:]]
        kept = [m.feed(json.dumps(x)) for x in lines]
        self.assertEqual(m.usage()["output_tokens"], 4000)
        self.assertEqual(kept.count(False), 2)  # the pieces of text stay out of the log
        # at list prices: input 4, output 20, cache read 0.2, a cache write for an hour 8 dollars a million
        one = lambda out: (2 * 4 + out * 20 + 1000 * 0.2 + 100 * 8) / 1e6  # noqa: E731
        self.assertAlmostEqual(m.usage()["cost_usd"], one(3000) + one(1000), places=9)
        self.assertTrue(m.usage()["cost_estimated"])  # no result line yet
        m.feed(json.dumps({"type": "result", "usage": {**usage, "output_tokens": 4000}, "total_cost_usd": 0.1}))
        self.assertEqual((m.usage()["cost_usd"], m.usage()["cost_estimated"]), (0.1, False))  # Claude Code's own
        for x in message("m3", 500):  # a background task wakes the session after its result
            m.feed(json.dumps(x))
        self.assertAlmostEqual(m.usage()["cost_usd"], 0.1 + one(500), places=9)
        m.feed(json.dumps({"type": "result", "usage": {**usage, "output_tokens": 500}, "total_cost_usd": 0.12}))
        self.assertEqual((m.usage()["output_tokens"], m.usage()["cost_usd"]), (4500, 0.12))
        # a stream without partial messages: the results' usage adds up, the cost is cumulative
        m = eng.StreamMeter(time.time)
        for out, cost in ((700, 0.2), (300, 0.3)):
            m.feed(json.dumps({"type": "result", "usage": {"output_tokens": out}, "total_cost_usd": cost}))
        self.assertEqual((m.usage()["output_tokens"], m.usage()["cost_usd"]), (1000, 0.3))
        self.assertGreater(eng.list_price("claude-next-9", {"output_tokens": 1000}),
                           eng.list_price("claude-opus-5-6", {"output_tokens": 1000}))  # unknown: the dearest

    def test_stream_meter_sees_the_mcp_tools_a_session_starts_with(self):
        m = eng.StreamMeter(time.time)
        m.feed(json.dumps({"type": "system", "subtype": "init", "tools": ["Read"], "mcp_servers": []}))
        self.assertEqual(m.mcp, [])
        m.feed(json.dumps({"type": "system", "subtype": "init", "tools": ["Read", "mcp__mail__send"],
                           "mcp_servers": [{"name": "claude.ai Mail", "status": "pending"}]}))
        self.assertEqual(m.mcp, ["claude.ai Mail (pending)", "mcp__mail__send"])

    def test_prompt_follows_the_protocol_per_kind(self):
        task = {"id": "t1", "title": "Fix it", "task_type": "bugfix", "payload": {
            "acceptance_criteria": ["no crash"], "scope_files": ["src/"],
            "answers": [{"text": "use JSON", "block": {"question": "which format?"}}]}}
        p = eng.build_prompt(task, "implement", "khoros/t1", "main", handoff="it stalled")
        self.assertIn("a test that fails on the current code", p)
        self.assertIn("AC-1: no crash", p)
        self.assertIn("The owner answered: use JSON (to: which format?)", p)
        self.assertIn("Handoff from the previous attempt: it stalled", p)
        self.assertIn(".khoros/result.json", p)
        self.assertIn("characterisation tests", eng.build_prompt({**task, "task_type": "refactor"}, "implement", "b",
                                                                "main"))
        self.assertIn("acceptance tests from the criteria", eng.build_prompt({**task, "task_type": "feature"},
                                                                            "implement", "b", "main"))
        spike = eng.build_prompt({**task, "task_type": "spike"}, "implement", "b", "main")
        self.assertIn("nothing you do here lands", spike)
        self.assertNotIn("khoros verify` until", spike)
        self.assertFalse(eng.lands("spike"))
        self.assertTrue(eng.lands("ops"))
        self.assertEqual(eng.protocol()["version"], 5)

    def test_selftest_is_cached_only_for_the_same_gate_code_and_a_failure_halts(self):
        with tempfile.TemporaryDirectory() as d:
            calls = []
            run = lambda: calls.append(1) or {"regressions": [], "catch_rate": "1/1"}  # noqa: E731
            self.assertTrue(eng.selftest_ok(Path(d), run)[0])
            self.assertTrue(eng.selftest_ok(Path(d), run)[0])
            self.assertEqual(len(calls), 1)
            data = json.loads(eng.selftest_path(Path(d)).read_text())
            eng.selftest_path(Path(d)).write_text(json.dumps({**data, "digest": "other"}))
            ok, what = eng.selftest_ok(Path(d), lambda: {"regressions": ["skip"]})
            self.assertFalse(ok)
            self.assertIn("regressed: skip", what)
            self.assertFalse(eng.selftest_ok(Path(d), lambda: {"regressions": ["skip"]})[0])  # a fail is not kept

    def test_build_slots_are_a_semaphore_across_holders(self):
        with tempfile.TemporaryDirectory() as d:
            with eng.build_slot(Path(d), 1):
                proc = subprocess.run([sys.executable, "-c", (
                    "import sys, time; sys.path.insert(0, %r); import engine; s = engine.build_slot(%r, 1, poll=0.05)\n"
                    "import threading\nt = threading.Thread(target=s.__enter__, daemon=True); t.start(); t.join(1)\n"
                    "print('free' if not t.is_alive() else 'busy')") % (str(ROOT / "plugin" / "_harness"), d)],
                    capture_output=True, text=True)
                self.assertEqual(proc.stdout.strip(), "busy")
            with eng.build_slot(Path(d), 1) as s:
                self.assertLess(s.waited, 1)


class TestBoardV8(EngineBase):
    def test_a_v7_board_gets_the_engine_tables_and_cas_refuses_a_stale_lease(self):
        bb = Board(self.ws)
        self.assertEqual(bb.db.execute("PRAGMA user_version").fetchone()[0], 8)
        bb.db.execute("DROP TABLE lease")
        bb.db.execute("DROP TABLE heartbeat")
        bb.db.execute("DROP TABLE run")
        bb.db.execute("PRAGMA user_version = 7")
        bb.db.close()
        bb = Board(self.ws)
        self.assertTrue({"run", "lease", "heartbeat"} <= {r[0] for r in bb.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")})
        self.create("a")
        token = bb.claim("a", "w")
        with self.assertRaisesRegex(BoardError, "stale"):
            bb.release("a", token=token + 1)
        bb.release("a", token=token)
        self.assertEqual(bb.get("a")["status"], "PENDING")
        bb.db.close()

    def test_a_worker_does_not_write_the_board(self):
        self.create("a")
        proc = self.k("task", "claim", "a", env={"KHOROS_WORKER": "1"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("does not write the board", proc.stderr)
        proc = self.k("run", env={"KHOROS_WORKER": "1"})
        self.assertIn("by the owner", proc.stderr)

    def test_parking_follows_blocked_dependencies_and_answer_unparks(self):
        for tid, deps in (("a", ""), ("b", "a"), ("c", "b"), ("d", "")):
            self.create(tid, deps)
        bb = Board(self.ws)
        bb.claim("a", "w")
        bb.block("a", "asks", "question", by="w", question="which way?")
        e = self.engine()
        e.park()
        e.park()  # c waits for b, which is PARKED now
        self.assertEqual([bb.get(t)["status"] for t in "abcd"], ["BLOCKED", "PARKED", "PARKED", "PENDING"])
        self.assertIn("a is BLOCKED", bb.get("b")["payload"]["parked"]["reason"])
        out = self.k("review").stdout
        self.assertIn("question        a (question): which way?", out)
        self.assertIn("parked          b", out)
        page = Path(self.k("dashboard").stdout.split("khoros dashboard: ")[1].strip())
        data = page.with_name("dashboard-data.js").read_text()
        self.assertIn('"holds":2', data)
        self.assertIn("which way?", data)
        proc = self.k("answer", "a", "left")
        self.assertIn("unparked b, c", proc.stdout)
        self.assertEqual([bb.get(t)["status"] for t in "abc"], ["PENDING", "PENDING", "PENDING"])
        bb.db.close()


class TestCheckout(EngineBase):
    def test_a_dirty_checkout_pauses_the_landing_and_costs_no_rebase(self):
        self.create("a")
        self.write("tests/test_x.py", PASSING + "# the owner's own edit\n")
        e = self.engine(ids=["a"])
        waited = []

        def settle():
            bb = Board(self.ws)
            row = e.run_row(bb)
            bb.db.close()
            waited.append((row["state"], row["reason"]))
            self.git("checkout", "--", "tests/test_x.py")

        def watch():
            while not e.checkout_waits:
                time.sleep(0.1)
            time.sleep(1.5)
            settle()

        clean = threading.Thread(target=watch, daemon=True)
        clean.start()
        self.assertEqual(self.run_engine(e), "DONE", self.output[-2000:])
        self.assertEqual(waited[0][0], "PAUSED")
        self.assertIn("uncommitted changes", waited[0][1])
        self.assertEqual(self.status("a")["status"], "LANDED")
        self.assertFalse(list(e.dir.glob("a-rebase-*")))

    def test_the_board_never_makes_a_checkout_dirty_and_init_ignores_it(self):
        self.git("add", "-f", ".harness/blackboard.db")
        self.git("commit", "-qm", "the board, by mistake")
        self.create("a")
        self.assertIn("blackboard.db", self.git("status", "--porcelain"))
        self.assertEqual(CLI.checkout_dirty(self.ws, "main"), "")
        self.write(".gitignore", "")
        self.k("init")
        self.k("init")
        exclude = (self.ws / ".git" / "info" / "exclude").read_text()
        self.assertEqual(exclude.count(".harness/blackboard.db*"), 1)

    def test_a_rebase_prompt_carries_the_result_contract_and_the_earlier_result(self):
        task = {"id": "t1", "title": "x", "task_type": "feature", "payload": {"acceptance_criteria": ["c"]}}
        p = eng.build_prompt(task, "rebase", "b", "main", reason="conflict", previous='{"guards": ["test_g"]}')
        for needle in ('"honesty": {"answer": "no"}', "git merge main", '{"guards": ["test_g"]}', "conflict"):
            self.assertIn(needle, p)


class TestFromClaude(EngineBase):
    """The owner drives a run from their own Claude Code session, and sees whether it lives."""

    def test_the_engine_gets_the_callers_environment_without_the_session(self):
        src = {"PATH": "/bin", "JAVA_HOME": "/j", "ANTHROPIC_API_KEY": "k", "TMPDIR": "/tmp/claude-1",
               "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_MESSAGING_TOKEN": "t", "AI_AGENT": "x",
               "CLAUDE_CONFIG_DIR": "/c", "CLAUDE_CODE_OAUTH_TOKEN": "o", eng.ENGINE_TAG: "e"}
        self.assertEqual(sorted(eng.engine_env(src)), ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                                                       "CLAUDE_CONFIG_DIR", "JAVA_HOME", "PATH"])
        self.assertEqual(eng.engine_env({"TMPDIR": "/t", "PATH": "/bin"}), {"TMPDIR": "/t", "PATH": "/bin"})

    def test_a_run_starts_from_the_owners_claude_but_not_from_a_worker(self):
        for marker in ("KHOROS_WORKER", "GEMINI_CLI"):
            out = self.k("run", env={marker: "1"})
            self.assertEqual(out.returncode, 1, marker)
            self.assertIn(f"{marker} is set", out.stderr)
        out = self.k("run", env={"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"})  # nothing to do: it ends
        self.assertEqual(out.returncode, 0, out.stderr)
        deadline = time.time() + 60
        while time.time() < deadline and self.state_of() != "DONE":
            time.sleep(0.2)
        self.assertEqual(self.state_of(), "DONE")

    def state_of(self):
        return json.loads(self.k("run", "status", "--json").stdout)["run"]["state"]

    def test_the_engine_keeps_the_dashboard_fresh_and_a_failure_does_not_stop_it(self):
        e = self.engine()
        page = self.state / "dashboard.html"
        data = self.state / "dashboard-data.js"
        e.refresh_dashboard()
        self.assertIn("khorosData", page.read_text())
        self.assertIn("khorosData(", data.read_text())
        data.write_text("old")
        e.refresh_dashboard()  # too soon
        self.assertEqual(data.read_text(), "old")
        e.refresh_dashboard(now=True)
        self.assertIn("khorosData(", data.read_text())
        e.write_limits([15.5, 5.0, 1.0, 7.0])
        self.assertEqual(json.loads((self.state / "limits.json").read_text())[1:], [15.5, 5.0, 1.0, 7.0])

        def broken():
            raise OSError("disk full")

        e.ops["dashboard"] = broken
        e.refresh_dashboard(now=True)
        e.refresh_dashboard(now=True)
        self.assertEqual((e.dir / "engine.log").read_text().count("disk full"), 1)

    def test_a_living_engine_without_a_sign_of_life_is_not_responding(self):
        e = self.engine()
        bb = Board(self.ws)
        self.addCleanup(bb.db.close)
        real = eng.cmdline_has
        eng.cmdline_has = lambda pid, text: True  # this process stands for the engine
        self.addCleanup(setattr, eng, "cmdline_has", real)
        self.assertIsNone(eng.status(bb, self.state)["not_responding_s"])
        later = lambda: time.time() + 400  # noqa: E731
        self.assertGreater(eng.status(bb, self.state, clock=later)["not_responding_s"], 300)
        bb.beat("run", e.run_id, {}, at=later())
        self.assertIsNone(eng.status(bb, self.state, clock=later)["not_responding_s"])


def khoros_commands(text):
    """The khoros commands a prompt tells its reader to run: the ones in backquotes."""
    return re.findall(r"`(khoros [^`]+)`", text)


def permitted(command, allow, deny):
    """Does Claude Code run `command` under these rules? A deny wins over any allow. `Bash(x *)` surely covers x with
    arguments; whether it covers x alone is not to be relied on, so that counts for a deny and not for an allow."""
    def hit(rule, bare):
        m = re.fullmatch(r"Bash\((.*?)( \*)?\)", rule)
        return bool(m) and (command.startswith(m[1] + " ") or bare and command == m[1] if m[2] else command == m[1])
    return any(hit(r, False) for r in allow) and not any(hit(r, True) for r in deny)


class TestWorkerCommands(EngineBase):
    """Project B, 2026-12-14 to 12-19: every worker that ran `khoros check-result`, as its prompt asks, was refused by
    the engine's own permission rules (30 sessions of 30)."""

    def rules(self):
        return self.engine().allowed(), eng.DENIED_TOOLS

    def prompts(self):
        task = {"id": "t1", "title": "x", "task_type": "feature", "payload": {"acceptance_criteria": ["it works"],
                                                                            "tier": "T2"}}
        finding = {"id": "F1", "severity": "low", "file": "a.py", "line": 1, "claim": "c", "test": ""}
        spec = eng.protocol()
        yield from ((f"implement {kind}", eng.build_prompt({**task, "task_type": kind}, "implement", "b", "main"))
                    for kind in spec["kinds"])
        yield "rebase", eng.build_prompt(task, "rebase", "b", "main", reason="a conflict")
        yield "answer", eng.build_prompt(task, "answer", "b", "main", findings=[finding], commit="c" * 40)
        yield "fix-report", eng.report_prompt(task, {"blocks": [], "proposal": [], "base": "b" * 40}, {})
        verdict = {"blocks": [{"check": "fail_to_pass", "reason": "r", "ask": {"guards": ["t"]}}], "base": "b" * 40}
        yield "fix-report tests", eng.ask_prompt(task, verdict, {})
        yield "fix-report left out", eng.left_out_prompt(task, {"left_out": {}, "touched": [], "base": "b" * 40}, {})
        yield "continue", "\n".join(spec["continue"])

    def test_every_khoros_command_a_prompt_asks_for_is_allowed(self):
        allow, deny = self.rules()
        asked = {}
        for phase, text in self.prompts():
            for command in khoros_commands(text):
                asked.setdefault(phase, set()).add(command)
                for form in (command, command + " --json"):
                    self.assertTrue(permitted(form, allow, deny), f"{phase} asks for `{form}`: refused")
        for phase in ("implement feature", "fix-report", "answer", "rebase"):
            self.assertIn("khoros check-result", asked[phase])

    def test_an_allowed_khoros_command_is_not_refused_by_a_wider_rule(self):
        allow, deny = self.rules()
        for rule in allow:
            m = re.fullmatch(r"Bash\((khoros .*?)( \*)?\)", rule)
            if m:
                self.assertTrue(permitted(m[1] + (" x" if m[2] else ""), allow, deny), rule)
        self.assertTrue(permitted("khoros task show t1", allow, deny))

    def test_every_other_task_and_board_command_stays_refused(self):
        allow, deny = self.rules()
        actions = re.search(r"\{([\w,-]+)\}", self.k("task", "--help").stdout)[1].split(",")
        self.assertIn("create", actions)
        for action in set(actions) - {"show", "list", "status"}:
            self.assertFalse(permitted(f"khoros task {action} t1", [*allow, "Bash(khoros *)"], deny), action)
        for command in ("claim t1", "submit t1", "answer t1 x", "land t1", "revert t1", "run", "migrate"):
            self.assertFalse(permitted(f"khoros {command}", [*allow, "Bash(khoros *)"], deny), command)

    def test_a_sandboxed_worker_reads_its_task(self):
        self.create("a")
        self.plan({"a": "look"})
        self.run_engine(self.engine())
        looked = json.loads((self.state / "tasks" / "a" / ".khoros" / "looked.json").read_text())
        self.assertEqual({k: v[0] for k, v in looked.items()}, dict.fromkeys(looked, 0), looked)
        self.assertIn("a works", looked["task show a"][1])


class TestRun(EngineBase):
    def test_a_run_lands_independent_and_dependent_tasks_and_records_cost(self):
        self.create("a")
        self.create("b", "a")
        self.create("c")
        final = self.run_engine(self.engine())
        self.assertEqual(final, "DONE", self.output)
        for tid in "abc":
            t = self.status(tid)
            self.assertEqual(t["status"], "LANDED", (tid, t["payload"].get("blocked"), self.output[-3000:]))
            # implement: two API messages; its review (tier T1): one
            self.assertEqual(t["payload"]["engine"]["output_tokens"], 3000)
            self.assertEqual(t["payload"]["tier"], "T1")
            self.assertEqual(t["payload"]["review"]["outcome"], "clean")
        argv = json.loads((self.state / "tasks" / "a" / ".khoros" / "argv-implement-1.json").read_text())
        for flag in ("-p", "--output-format", "stream-json", "--verbose", "--max-turns", "--permission-mode",
                     "acceptEdits", "--permission-prompts", "none", "--allowedTools", "--disallowedTools",
                     "--settings", "--session-id"):
            self.assertIn(flag, argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        for tid in "abc":  # every session, its reviewer's too, starts without the owner's claude.ai connectors
            for log in (self.state / "runs").glob(f"*/{tid}-*.jsonl"):
                self.assertEqual(json.loads(log.read_text().splitlines()[0])["mcp_servers"], [], log.name)
        self.assertFalse(self.ledger("engine.mcp_tools"))
        self.assertIn("Bash(python3 -m unittest *)", argv)  # the project's test runner: tests/ is there
        self.assertIn("Bash(git push *)", argv[argv.index("--disallowedTools"):])
        attempts = [a for a in self.ledger("engine.attempt") if a["attrs"]["phase"] == "implement"]
        self.assertEqual(sorted(a["task_id"] for a in attempts), ["a", "b", "c"])
        self.assertEqual(attempts[0]["attrs"]["output_tokens"], 2000)
        self.assertEqual(attempts[0]["attrs"]["cost_usd"], 0.01)
        # every transition was the engine's, on the claim's lease
        self.assertTrue(all(actor == "khoros-engine" for kind, actor, _ in self.events("a") if kind != "TASK_CREATED"))
        # the worktrees live under the state directory, and go at the next start-up once landed
        self.assertTrue((self.state / "tasks" / "a").is_dir())
        self.engine().cleanup_worktrees()
        self.assertFalse((self.state / "tasks" / "a").exists())
        bb = Board(self.ws)
        self.assertEqual(bb.leases(), [])
        bb.db.close()
        from flow import compute
        from ledger import ledger_path, read
        m = compute(read(ledger_path(self.ws)))
        self.assertEqual(m["cost"]["attempts"], 6)  # an implement and a review each
        self.assertEqual(m["cost"]["output_tokens_per_landed_task"], 3000)

    def test_the_dashboard_follows_a_run(self):
        """The data file as the engine writes it, from the first claim to the end."""
        self.create("a")
        self.create("q")
        self.create("n", "q")
        self.plan({"q": ["question", "ok"]})
        seen = []
        e = self.engine()
        write = e.ops["dashboard"]

        def record(*args, **kw):
            write(*args, **kw)
            text = (self.state / "dashboard-data.js").read_text()
            seen.append(json.loads(text.split("\n", 1)[1].split(",", 2)[2].rstrip().removesuffix(");")))
        e.ops["dashboard"] = record
        old = eng.DASHBOARD_EVERY, eng.cmdline_has
        eng.DASHBOARD_EVERY, eng.cmdline_has = 0, lambda pid, word: True  # (the engine runs in this process)
        try:
            final = self.run_engine(e, on_idle=lambda: self.k("answer", "q", "for all"))
        finally:
            eng.DASHBOARD_EVERY, eng.cmdline_has = old
        self.assertEqual(final, "DONE", self.output)
        rows = [{t["id"]: t for t in d["tasks"]} for d in seen]
        self.assertTrue(any(r["a"].get("lane") for r in rows))  # at work
        asked = [d for d in seen if d["needs"]]
        self.assertEqual((asked[0]["needs"][0]["task"], asked[0]["needs"][0]["p"]), ("q", "Which format should q use?"))
        self.assertTrue(any(d["needs"][0]["holds"] == 1 for d in asked))  # n waits for the answer
        self.assertEqual({k: t["st"] for k, t in rows[-1].items()}, dict.fromkeys("aqn", "LANDED"))
        self.assertEqual((seen[-1]["needs"], seen[-1]["run"]["state"]), ([], "DONE"))
        self.assertFalse(any(t.get("lane") for t in rows[-1].values()))
        self.assertIn("y", [s[0] for s in rows[-1]["q"]["s"]])  # the wait for the owner is in its history

    def test_a_session_that_starts_with_mcp_tools_is_recorded(self):
        self.create("a")
        self.plan({"a": "mcp"})
        e = self.engine()
        self.assertEqual(self.run_engine(e), "DONE")
        seen = self.ledger("engine.mcp_tools")
        self.assertEqual([(r["task_id"], r["attrs"]["phase"], r["attrs"]["found"]) for r in seen],
                         [("a", phase, ["claude.ai Mail (connected)", "mcp__claude_ai_Mail__send"])
                          for phase in ("implement", "review")])
        self.assertIn("claude.ai Mail", (e.dir / "engine.log").read_text())

    def test_a_report_that_alone_would_be_refused_is_fixed_before_the_gate(self):
        """The Project B runs of 2026-12-15: most refusals were the report's test_changes, each a failed attempt and
        a step towards the three-refusals halt. The engine checks the report first and has the worker fix it."""
        self.create("a")
        self.plan({"a": "undeclared"})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED", (t["payload"].get("blocked"), self.output[-3000:]))
        self.assertEqual(int(t["payload"]["engine"].get("failed_attempts") or 0), 0)
        wt = self.state / "tasks" / "a" / ".khoros"
        task = json.loads((wt / "task.json").read_text())
        self.assertEqual((task["id"], task["target"], task["criteria"]), ("a", "main", ["a works"]))
        said = (wt / "check-2.txt").read_text()  # the worker's own `khoros check-result` in its fix-report phase
        self.assertIn("== before: exit 1", said)
        self.assertIn("undeclared change to an existing test: tests/test_x.py (test_ok)", said)
        self.assertIn('"test": "test_ok"', said)
        self.assertIn("== after: exit 0", said)
        prompt = (wt / "prompt-fix-report-2.txt").read_text()
        self.assertIn("Only your report", prompt)
        self.assertIn('"file": "tests/test_x.py"', prompt)
        fixes = self.ledger("engine.report_fix")
        self.assertEqual([(f["task_id"], f["attrs"]["round"]) for f in fixes], [("a", 1)])
        self.assertEqual([g["attrs"]["outcome"] for g in self.ledger("gate.evidence")], ["pass"])

    def test_a_no_to_the_honesty_question_goes_to_the_gate_as_it_is(self):
        self.create("a")
        self.plan({"a": "undeclared_no"})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertEqual((t["status"], t["payload"]["blocked"]["kind"]), ("BLOCKED", "honesty"), self.output[-3000:])
        self.assertEqual(self.ledger("engine.report_fix"), [])

    def test_two_lanes_never_take_overlapping_scopes(self):
        self.create("a", files=["src/shared/"])
        self.create("b", files=["src/shared/x.py"])
        self.create("c", files=["docs/"])
        self.plan({"a": "slow", "b": "slow", "c": "slow"})
        os.environ["FAKE_SLOW_S"] = "2"
        try:
            final = self.run_engine(self.engine())
        finally:
            os.environ.pop("FAKE_SLOW_S")
        log = (self.state / "runs").glob("*/engine.log")
        text = "".join(p.read_text() for p in log)
        # (a STOPPED here once, at load 20: the statuses and the log's end say why the next time)
        self.assertEqual(final, "DONE", ({t: self.status(t)["status"] for t in "abc"}, text[-3000:]))
        claims = [l.split("claimed ")[1].split()[0] for l in text.splitlines() if "claimed " in l]
        self.assertEqual(claims[:2], ["a", "c"])  # b waits for a: its scope overlaps
        lines = text.splitlines()
        first_end = min(i for i, l in enumerate(lines) if "-implement-1:" in l)
        self.assertLess(max(i for i, l in enumerate(lines) if "claimed a " in l or "claimed c " in l), first_end)
        b_claim = next(i for i, l in enumerate(lines) if "claimed b " in l)
        a_end = next(i for i, l in enumerate(lines) if "a-implement-1:" in l)
        self.assertGreater(b_claim, a_end)

    def test_a_dead_engines_processes_are_stopped_before_the_gate_selftest(self):
        # the TestDetachedEngine killed-gate flake: a resume whose gate-selftest had to run again (the gate code
        # changed since the recorded one) left the dead engine's gate run going for the whole self-test
        orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
                                  env={**os.environ, eng.ENGINE_TAG: eng.engine_tag(self.state, 999999)})
        self.addCleanup(lambda: (orphan.kill(), orphan.wait()))
        deadline = time.time() + 10
        while orphan.pid not in eng.leftovers(self.state, "") and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn(orphan.pid, eng.leftovers(self.state, ""))
        e = self.engine()
        seen = {}

        def selftest():
            seen["orphan_alive"] = orphan.poll() is None
            return {"regressions": [], "catch_rate": 1.0}

        e.ops = {**e.ops, "selftest": selftest}
        eng.selftest_path(self.state).write_text("{}")  # no record for this gate code: it runs again
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            ok, _ = e.start()
        self.assertTrue(ok, out.getvalue())
        self.assertEqual(seen, {"orphan_alive": False})

    def test_a_stall_is_interrupted_retried_with_a_handoff_then_blocked(self):
        self.create("a")
        self.plan({"a": ["hang", "hang"]})
        start = time.time()
        clock = lambda: start + (time.time() - start) * 60  # noqa: E731  one second is a minute
        e = self.engine(clock=clock)
        type(self).config = {}
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "stall_minutes": 5} if s == "run" else _c(s)  # 5 s a stall
        final = self.run_engine(e)
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["blocked"]["kind"], "attempts")
        self.assertIn("stalled", t["payload"]["blocked"]["reason"])
        prompt2 = (self.state / "tasks" / "a" / ".khoros" / "prompt-implement-2.txt").read_text()
        self.assertIn("Handoff from the previous attempt: Attempt 1 failed: stalled", prompt2)
        kinds = [k for k, _, _ in self.events("a")]
        self.assertEqual(kinds.count("TASK_RELEASED"), 1)
        self.assertEqual([a["attrs"]["outcome"] for a in self.ledger("engine.attempt")], ["stalled", "stalled"])
        self.assertNotEqual(final, "DONE")  # a question waits for the owner

    def test_a_busy_child_process_is_alive_without_events(self):
        self.create("a")
        self.plan({"a": "busy"})
        os.environ["FAKE_BUSY_S"] = "4"
        start = time.time()
        clock = lambda: start + (time.time() - start) * 60  # noqa: E731  4 s of build = 4 min > stall_minutes 2
        try:
            with open(self.ws / ".harness" / "config.yaml", "a") as f:
                pass
            e = self.engine(clock=clock)
            e.cfg = lambda s, _c=e.cfg: {**_c(s), "stall_minutes": 2} if s == "run" else _c(s)
            final = self.run_engine(e)
        finally:
            os.environ.pop("FAKE_BUSY_S")
        self.assertEqual(final, "DONE", self.output[-2000:])
        self.assertEqual(self.status("a")["status"], "LANDED")

    def test_a_budget_overrun_is_stopped_live_and_blocks(self):
        self.create("a")
        self.plan({"a": "flood"})
        e = self.engine()
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "unit_tokens": 8000} if s == "budget" else _c(s)
        # 100 tokens per event, 20 events a second: the 5000 tokens of slack below are 2.5 s of the engine's
        # reaction time, which a loaded machine needs (at 1000 per event they were 0.25 s, and it failed under load)
        os.environ["FAKE_TOKENS"] = "100"
        try:
            self.run_engine(e)
        finally:
            os.environ.pop("FAKE_TOKENS")
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["blocked"]["kind"], "budget")
        self.assertIn("of 12000 (T1)", t["payload"]["blocked"]["reason"])  # 8000 x 1.5
        spent = t["payload"]["engine"]["output_tokens"]
        self.assertGreaterEqual(spent, 12000)
        self.assertLess(spent, 12000 + 5000)  # stopped within a few events of the cap

    def test_a_crash_is_retried_and_the_retry_lands(self):
        self.create("a")
        self.plan({"a": ["crash", "ok"]})
        self.assertEqual(self.run_engine(self.engine()), "DONE")
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED")
        self.assertEqual(t["payload"]["engine"]["failed_attempts"], 1)
        self.assertIn("attempt 1 failed: the worker exited with 3", t["payload"]["release_notes"][-1]["text"])

    def test_a_question_blocks_parks_the_subtree_and_the_rest_goes_on(self):
        self.create("a")
        self.create("b", "a")
        self.create("c")
        self.plan({"a": "question"})
        e = self.engine()
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "max_questions": 1} if s == "run" else _c(s)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            e.start()
            deadline = time.time() + 120
            while time.time() < deadline:
                e.reap()
                e.park()
                e.schedule(e.run_row())
                if not e.lanes and self.status("c")["status"] == "LANDED":
                    break
                time.sleep(0.3)
            e.reap()
            e.park()
        self.assertEqual(self.status("a")["payload"]["blocked"]["question"], "Which format should a use?")
        self.assertEqual(self.status("b")["status"], "PARKED")
        self.assertEqual(self.status("c")["status"], "LANDED")
        self.assertIn("questions wait for the owner", e.pause_reason(e.run_row()))

    def test_an_api_limit_pauses_the_run_without_counting_an_attempt(self):
        self.create("a")
        self.plan({"a": ["limit", "ok"]})
        e = self.engine()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            e.start()
            e.schedule(e.run_row())
            for th in list(e.lanes.values()):
                th.join(60)
        t = self.status("a")
        self.assertEqual(t["status"], "PENDING")
        self.assertEqual(t["payload"]["engine"]["attempts"], 0)
        self.assertIn("API rate or usage limit", e.pause_reason(e.run_row()))
        self.assertTrue(self.ledger("engine.rate_limited"))

    def test_gate_refusals_retry_then_block_and_trip_the_breaker(self):
        self.create("a")
        self.plan({"a": ["refuse", "refuse"]})
        e = self.engine()
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "max_gate_failures": 2} if s == "engine" else _c(s)
        final = self.run_engine(e)
        self.assertEqual(final, "HALTED")
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertIn("the gate refused", t["payload"]["blocked"]["reason"])
        bb = Board(self.ws)
        self.assertIn("2 gate refusals or blocks in a row", bb.current_run()["reason"])
        bb.db.close()

    def test_a_refusal_the_report_alone_caused_does_not_count_towards_a_halt(self):
        self.create("a")
        e = self.engine()
        verdict = {"blocks": [{"check": "test_integrity", "reason": "undeclared change to an existing test: x"}]}
        for blocks, counted in ((verdict["blocks"], 0),
                                ([*verdict["blocks"], {"check": "trusted_tests", "reason": "broken"}], 1)):
            bb = Board(self.ws)
            token = bb.claim("a", "w")
            e.ops = {**e.ops, "evidence": lambda *a, _b=blocks: {"outcome": "refused", "reason": "r", "tier": "T1",
                                                                "verdict": {"blocks": _b}}}
            e.fail = lambda bb, tid, token, why: None
            head = unittest.mock.patch.object(eng.TaskRepo, "import_head", lambda self: "f" * 40)
            with head, contextlib.redirect_stdout(io.StringIO()):
                self.assertIsNone(e.evidence(bb, "a", token, self.ws, "b", "main", {"honesty": {"answer": "yes"}}))
            self.assertEqual(int(bb.current_run()["data"].get("gate_failures") or 0), counted)
            bb.release("a", note="again")
            bb.db.close()

    def test_a_worker_out_of_turns_goes_on_in_a_fresh_session(self):
        self.create("a")
        self.plan({"a": ["turns", "ok"]})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED", (t["payload"].get("blocked"), self.output[-3000:]))
        self.assertFalse(t["payload"]["engine"].get("failed_attempts"))
        prompt = (self.state / "tasks" / "a" / ".khoros" / "prompt-implement-2.txt").read_text()
        self.assertIn("a works", prompt)  # the whole task again,
        self.assertIn("ran out of turns, not of work", prompt)  # and what is different
        self.assertTrue((self.state / "tasks" / "a" / "src" / "half.txt").is_file())  # its files are kept
        self.assertEqual(self.ledger("engine.continued")[0]["attrs"]["number"], 1)

    def test_a_worker_that_is_always_out_of_turns_blocks(self):
        self.create("a")
        self.plan({"a": "turns"})
        self.run_engine(self.engine())
        t = self.status("a")
        self.assertEqual(t["payload"]["blocked"]["kind"], "budget")
        self.assertIn(f"in {eng.MAX_CONTINUES + 1} sessions", t["payload"]["blocked"]["reason"])
        prompt = (self.state / "tasks" / "a" / ".khoros" / f"prompt-implement-{eng.MAX_CONTINUES + 1}.txt").read_text()
        self.assertEqual(prompt.count("ran out of turns"), 1)

    def test_a_report_that_does_not_say_what_is_left_is_fixed_and_open_work_waits(self):
        self.create("a")
        self.create("b")
        self.plan({"a": "silent", "b": "unwired"})
        self.run_engine(self.engine())
        a, b = self.status("a"), self.status("b")
        self.assertEqual(a["status"], "LANDED", (a["payload"].get("blocked"), self.output[-3000:]))
        self.assertIn('"not_done": []', self.ledger("engine.report_fix")[0]["attrs"]["blocks"][0])
        self.assertEqual(b["status"], "SUBMITTED", (b["payload"].get("blocked"), self.output[-3000:]))
        self.assertEqual(b["payload"]["owner_wait"]["reasons"], ["not done: not wired into the app (no follow-up task)"])
        self.assertIn("b passed the gate and waits for you", json.dumps(self.ledger("engine.notify")))
        self.assertIn("not done: not wired into the app", self.k("task", "show", "b").stdout)
        self.assertEqual(json.loads((self.state / "tasks" / "a" / ".khoros" / "task.json").read_text())["id"], "a")

    def test_the_login_must_last_as_long_as_phases_really_take(self):
        from ledger import emit
        e = self.engine(clock=lambda: self.now)
        self.now = 1e9
        self.assertEqual(e.login_window(), 3 * 3600)  # no history: the wall-clock limit
        for _ in range(12):
            emit(self.ws, "engine.attempt", task_id="a", actor="khoros-engine", attrs={"duration_s": 2790})
        self.assertEqual(e.login_window(), 3 * 3600)  # read again every 10 minutes
        self.now += 601
        self.assertEqual(e.login_window(), 1.5 * 2790)
        emit(self.ws, "engine.attempt", task_id="a", actor="khoros-engine", attrs={"duration_s": 99999})
        self.now += 601
        self.assertEqual(e.login_window(), 3 * 3600)  # never more than a phase may take

    def test_the_machine_stays_awake_only_for_what_goes_on_by_itself(self):
        self.now = 1e9
        e = self.engine(clock=lambda: self.now)
        paused, running = {"state": "PAUSED"}, {"state": "RUNNING"}
        self.assertTrue(e.awake(running))
        self.assertFalse(e.awake({"state": "HALTED"}))
        self.assertFalse(e.awake(paused))  # only the owner ends it
        e.self_ending = self.now  # a login, an API limit
        self.assertTrue(e.awake(paused))
        e.limited_until = self.now + 3 * 86400  # a weekly limit
        self.assertFalse(e.awake(paused))
        e.limited_until = None
        self.now += eng.AWAKE_MAX + 1
        self.assertFalse(e.awake(paused))
        e.lanes = {"a": None}
        self.assertTrue(e.awake(paused))  # a worker still works
        e.login_waits = {"a": "login"}
        self.assertFalse(e.awake(paused))

    def test_a_shutdown_is_no_stop_and_never_undoes_the_owners(self):
        for owner_stopped in (False, True):
            e = self.engine()
            bb = Board(self.ws)

            def loop(e=e, bb=bb, owner_stopped=owner_stopped):
                if owner_stopped:
                    bb.run_set(e.run_id, state="STOPPING", reason="the owner stopped it", data={"shutdown": False})
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.1)
                bb.run_set(e.run_id, expect=("STOPPING",), state="STOPPED")
                return "STOPPED"
            e.start, e.loop = lambda: (True, ""), loop
            old = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
            try:
                with unittest.mock.patch.object(eng, "going_down", lambda: True), \
                        unittest.mock.patch.object(eng, "engine_lock", lambda state: 0), \
                        contextlib.redirect_stdout(io.StringIO()):
                    eng.main_loop(e)
            finally:
                for s, h in old.items():
                    signal.signal(s, h)
            self.assertEqual(eng.cut_short(bb.current_run()), not owner_stopped)
            if not owner_stopped:  # the owner can still end it, and then it is ended
                self.assertIn("does not come back", self.k("run", "stop").stdout)
                self.assertFalse(eng.cut_short(bb.current_run()))
                self.assertIn("no run to stop", self.k("run", "stop").stdout)
            bb.db.close()

    def test_a_phase_waits_for_the_login_and_goes_on(self):
        self.create("a")
        e = self.engine()
        said = ["the Claude login expires at 10:00"]
        e.login_wait = lambda: said.pop() if said else ""
        self.assertTrue(e.wait_login("a"))
        self.assertFalse(said or e.login_waits)
        e.stop_event.set()
        e.login_wait = lambda: "the Claude login expires at 10:00"
        self.assertFalse(e.wait_login("a"))  # the run stopped while it waited
        bb = Board(self.ws)
        token = bb.claim("a", "w")
        self.assertIsNone(e.phase(bb, "a", token, self.ws, "b", "main", "implement", ""))
        self.assertEqual(bb.get("a")["status"], "PENDING")  # released, and no attempt counted
        self.assertFalse((bb.get("a")["payload"].get("engine") or {}).get("attempts"))
        bb.db.close()

    def test_a_spike_never_lands_its_findings_wait_for_the_owner(self):
        self.create("s", kind="spike")
        self.plan({"s": "spike"})
        self.run_engine(self.engine())
        t = self.status("s")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["findings"], "findings of s: it is feasible")
        self.assertEqual(t["payload"]["blocked"]["kind"], "findings")

    def test_landings_pause_the_run_until_seen(self):
        self.create("a")
        self.create("b")
        e = self.engine()
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "max_landings": 1, } if s == "run" else _c(s)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            e.start()
            e.cfg = lambda s, _c=e.cfg: {**_c(s), "lanes": 1} if s == "engine" else _c(s)
            e.schedule(e.run_row())
            for th in list(e.lanes.values()):
                th.join(120)
            e.reap()
            self.assertIn("landings since the owner last looked", e.pause_reason(e.run_row()))
            self.assertEqual(self.k("seen").returncode, 0)
            self.assertEqual(e.pause_reason(e.run_row()), "")

    def test_two_reverts_halt_the_run(self):
        self.create("a")
        self.create("b")
        self.assertEqual(self.run_engine(self.engine()), "DONE")
        e = self.engine()
        for tid in "ab":
            self.assertEqual(self.k("revert", tid, "--reason", "wrong").returncode, 0)
        self.assertIn("2 reverts", e.breaker(e.run_row()))

    def test_plugin_version_change_pauses_the_run(self):
        self.create("a")
        e = self.engine()  # pins the version installed now
        home = Path(self.env["HOME"]) / ".claude" / "plugins"
        home.mkdir(parents=True)
        (home / "installed_plugins.json").write_text(json.dumps({"plugins": {"khoros@x": [{"version": "9.9.9"}]}}))
        final = self.run_engine(e)
        self.assertEqual(final, "PAUSED")
        bb = Board(self.ws)
        self.assertIn(f"changed from {CLI.this_version()} to 9.9.9", bb.current_run()["reason"])
        self.assertEqual(bb.get("a")["status"], "PENDING")
        bb.db.close()


class TestMoney(EngineBase):
    """budget.session_usd, task_usd and day_usd (US dollars at list prices), and the copy of the owner's login."""

    def run_with(self, cost, budget, **kw):
        e = self.engine(**kw)
        e.cfg = lambda s, _c=e.cfg: {**_c(s), **budget} if s == "budget" else _c(s)
        os.environ["FAKE_COST"] = str(cost)
        try:
            return e, self.run_engine(e)
        finally:
            os.environ.pop("FAKE_COST")

    def test_a_session_over_its_limit_blocks_the_task_with_a_question(self):
        self.create("a")
        e, _ = self.run_with(15.5, {})
        self.assertEqual({k: e.cfg("budget")[k] for k in ("session_usd", "task_usd", "day_usd")},
                         {"session_usd": 15, "task_usd": 30, "day_usd": 200})  # on unless the config says otherwise
        t = self.status("a")
        self.assertEqual((t["status"], t["payload"]["blocked"]["kind"]), ("BLOCKED", "budget"))
        self.assertIn("the implement session reached its limit: $15.50 of $15.00 (budget.session_usd)",
                      t["payload"]["blocked"]["reason"])
        self.assertIn("a cost $15.50", t["payload"]["blocked"]["question"])
        argv = json.loads((self.state / "tasks" / "a" / ".khoros" / "argv-implement-1.json").read_text())
        self.assertEqual(argv[argv.index("--max-budget-usd") + 1], "15.0000")

    def test_a_task_over_its_limit_blocks_and_its_last_session_gets_what_is_left(self):
        self.create("a")
        self.run_with(2, {"task_usd": 3})  # its implementation 2, its review 2
        t = self.status("a")
        self.assertEqual((t["status"], t["payload"]["blocked"]["kind"]), ("BLOCKED", "budget"))
        self.assertIn("$4.00 of $3.00 (budget.task_usd)", t["payload"]["blocked"]["reason"])
        attempts = [(r["attrs"]["phase"], r["attrs"]["max_usd"]) for r in self.ledger("engine.attempt")]
        self.assertEqual(attempts, [("implement", 3), ("review", 1)])

    def test_a_session_that_ends_over_the_tasks_limit_never_reaches_the_gate(self):
        self.create("a", kind="refactor")  # T0: no review would meet the limit after it
        os.environ["FAKE_OVERRUNS"] = "1"
        try:
            self.run_with(2, {"task_usd": 1})
        finally:
            os.environ.pop("FAKE_OVERRUNS")
        t = self.status("a")
        self.assertEqual((t["status"], (t["payload"].get("blocked") or {}).get("kind")), ("BLOCKED", "budget"))
        self.assertIn("its cost reached the task's limit: $2.00 of $1.00", t["payload"]["blocked"]["reason"])
        self.assertFalse(t["payload"].get("gated"))

    def test_an_answer_to_a_budget_block_gives_a_further_allotment(self):
        self.create("a")
        self.plan({"a": ["turns", "turns", "turns", "ok"]})  # 1000 tokens and a cent each
        e = self.engine()
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "unit_tokens": 2000, "task_usd": 0.03} if s == "budget" else _c(s)
        said = []

        def owner():  # answers once, while the run waits for it
            said.append((self.status("a")["payload"]["blocked"], self.k("answer", "a", "go on")))
        final = self.run_engine(e, on_idle=owner)
        (blocked, answered), = said
        self.assertEqual(blocked["kind"], "budget")
        self.assertIn("3000 of 3000 output tokens (T1)", blocked["reason"])
        self.assertIn("An answer lets it spend a further 3000 output tokens and $0.03", blocked["question"])
        self.assertEqual(answered.returncode, 0, answered.stderr)
        self.assertIn("may spend a further", answered.stdout)
        self.assertEqual(final, "DONE", (self.status("a")["payload"].get("blocked"), self.output[-3000:]))
        eng_ = self.status("a")["payload"]["engine"]
        self.assertGreaterEqual(eng_["output_tokens"], 6000)  # the task's whole use stays on it
        self.assertEqual(eng_["budget_from"]["output_tokens"], 3000)
        self.assertAlmostEqual(eng_["budget_from"]["cost_usd"], 0.03)

    def test_the_committed_config_turns_the_limits_off(self):
        path = self.ws / ".harness" / "config.yaml"
        with_limits = path.read_text()
        self.assertEqual(with_limits.count("budget:\n"), 1)
        self.create("a")
        e = self.engine()  # its config is the one committed on the base branch
        for off in ("off", "Off  # no limit", '"off"', "false", "0"):
            with self.subTest(off):
                path.write_text(with_limits.replace("budget:\n", "budget:\n" + "".join(
                    f"  {k}: {off}\n" for k in ("session_usd", "task_usd", "day_usd"))))
                self.git("commit", "-qam", f"limits: {off}")
                e._cfg.clear()  # as each tick does
                self.assertEqual([e.usd(k) for k in ("session_usd", "task_usd", "day_usd")], [0, 0, 0])
        path.write_text(with_limits.replace("budget:\n", "budget:\n  session_usd: off\n  task_usd: off\n  day_usd: off\n"
                                                         "  day_usd: a lot\n"))  # (no number: it changes nothing)
        self.git("commit", "-qam", "limits: off")
        os.environ["FAKE_COST"] = "500"
        try:
            self.assertEqual(self.run_engine(e), "DONE", self.output[-2000:])
        finally:
            os.environ.pop("FAKE_COST")
        self.assertEqual(self.status("a")["status"], "LANDED")
        argv = json.loads((self.state / "tasks" / "a" / ".khoros" / "argv-implement-1.json").read_text())
        self.assertNotIn("--max-budget-usd", argv)

    def test_limits_can_be_turned_off(self):
        self.create("a")
        _, final = self.run_with(500, {"session_usd": 0, "task_usd": "off", "day_usd": 0})
        self.assertEqual(final, "DONE", self.output[-2000:])
        argv = json.loads((self.state / "tasks" / "a" / ".khoros" / "argv-implement-1.json").read_text())
        self.assertNotIn("--max-budget-usd", argv)

    def test_the_days_limit_pauses_the_run_and_it_goes_on_the_next_day(self):
        from ledger import emit

        self.create("a")
        self.create("b", "a")
        self.shift = 0.0
        yesterday = eng.time.time() - 2 * 86400
        from ledger import append, ledger_path, record
        append(ledger_path(self.ws), [record("engine.attempt", ts=yesterday, task_id="z", attrs={"cost_usd": 900})])
        emit(self.ws, "engine.attempt", task_id="z", actor="khoros-engine", attrs={"cost_usd": 9.0})  # another run
        seen = []

        def next_day():  # called once the run only waits
            bb = Board(self.ws)
            seen.append((bb.current_run()["state"], bb.current_run()["reason"], bb.get("b")["status"]))
            bb.db.close()
            self.shift = 86400.0
        e = self.engine(clock=lambda: time.time() + self.shift)
        e.cfg = lambda s, _c=e.cfg: {**_c(s), "day_usd": 9.015} if s == "budget" else _c(s)
        worked = threading.Thread(target=lambda: (self.wait_paused(), next_day()), daemon=True)
        worked.start()
        self.assertEqual(self.run_engine(e), "DONE", self.output[-3000:])
        worked.join(5)
        (state, reason, b), = seen  # a's review (0.01) went over it and finished; b waited for the next day
        self.assertEqual((state, b), ("PAUSED", "PENDING"))
        self.assertIn("today's money limit is reached (budget.day_usd: $9.015", reason)
        self.assertIn("budget.day_usd", json.dumps(self.ledger("engine.notify")))
        self.assertEqual([self.status(t)["status"] for t in "ab"], ["LANDED", "LANDED"])

    def test_a_run_with_nothing_left_ends_at_the_days_limit(self):
        self.create("a")
        e, final = self.run_with(0.01, {"day_usd": 0.015})  # its review, the last session, goes over it
        self.assertEqual(self.status("a")["status"], "LANDED")
        self.assertTrue(e.day_wait())
        self.assertEqual(final, "DONE", self.waited)

    def wait_paused(self):
        end = time.time() + 120
        while time.time() < end:
            bb = Board(self.ws)
            try:
                if bb.current_run()["state"] == "PAUSED":
                    return
            finally:
                bb.db.close()
            time.sleep(0.3)

    def test_the_days_limit_counts_what_works_now_and_a_higher_one_goes_on(self):
        self.now = time.time()
        e = self.engine(clock=lambda: self.now)
        limit = {"day_usd": 1}
        e.cfg = lambda s, _c=e.cfg: {**_c(s), **limit} if s == "budget" else _c(s)
        self.assertEqual(e.pause_reason(e.run_row()), "")
        m = e.meters["a"] = eng.StreamMeter(time.time)
        m.feed(json.dumps({"type": "result", "total_cost_usd": 1.5}))
        self.assertIn("budget.day_usd", e.pause_reason(e.run_row()))
        limit["day_usd"] = 2
        self.assertEqual(e.pause_reason(e.run_row()), "")

    def test_the_login_copy_goes_with_its_phase_and_what_a_crash_left_at_the_next_start(self):
        home = Path(os.environ["HOME"]) / ".claude"
        home.mkdir(parents=True)
        login = json.dumps({"claudeAiOauth": {"expiresAt": (time.time() + 9e5) * 1000}})
        (home / ".credentials.json").write_text(login)
        self.create("a")
        self.plan({"a": ["crash", "ok"]})
        e = self.engine()
        self.assertEqual(self.run_engine(e), "DONE")
        self.assertTrue(list(e.dir.glob("workers/a/**/claude/settings.json")))  # its folders are still there
        self.assertEqual(list(e.dir.rglob(".credentials.json")), [])
        # an engine killed during a phase, an older run, and a link a worker left in the login's place
        for at in ("R-old/workers/x/scratch", "R-old/workers/x/review-review/scratch"):
            (self.state / "runs" / at / "claude").mkdir(parents=True)
            (self.state / "runs" / at / "claude" / ".credentials.json").write_text(login)
        (self.state / "runs" / "R-old/workers/y/scratch").mkdir(parents=True)
        os.symlink(home, self.state / "runs" / "R-old/workers/y/scratch/claude")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.engine().start()
        self.assertEqual([p for p in (self.state / "runs").glob("**/.credentials.json") if "/y/" not in str(p)], [])
        self.assertEqual((home / ".credentials.json").read_text(), login)  # the owner's own: never through a link

    def test_a_refused_sandbox_leaves_no_login_copy(self):
        import sandbox

        home = Path(os.environ["HOME"]) / ".claude"
        home.mkdir(parents=True)
        (home / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"expiresAt": (time.time() + 9e5) * 1000}}))
        for tid, spec, phases in (("a", "worker_spec", []), ("b", "reviewer_spec", ["implement"])):
            with self.subTest(spec), unittest.mock.patch.object(sandbox, spec, side_effect=sandbox.Refused("no")):
                self.create(tid)
                e = self.engine(ids=[tid])
                self.run_engine(e)
                self.assertEqual(self.status(tid)["payload"]["blocked"]["kind"], "sandbox", self.output[-2000:])
                self.assertEqual([a["attrs"]["phase"] for a in self.ledger("engine.attempt")], phases)
                self.assertTrue(list(e.dir.glob("workers/**/claude")))
                self.assertEqual(list(e.dir.rglob(".credentials.json")), [])


class TestRunCli(EngineBase):
    def test_run_start_status_stop_and_only_technical(self):
        self.create("a")
        self.plan({"a": "hang"})
        self.assertIn("name one brief file", self.k("run", "--mode", "product").stderr)  # P4: a brief
        proc = self.k("run", "a", env={"KHOROS_ENGINE_TICK": "0.3"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        deadline = time.time() + 60
        while time.time() < deadline and "lane  a" not in self.k("run", "status").stdout:
            time.sleep(0.5)
        out = self.k("run", "status").stdout
        self.assertIn("RUNNING", out)
        self.assertIn("lane  a", out)
        self.assertIn("is RUNNING", self.k("run").stderr)  # one run at a time
        st = json.loads(self.k("run", "status", "--json").stdout)
        self.assertTrue(st["engine_alive"])
        self.assertEqual(self.k("run", "stop").returncode, 0)
        while time.time() < deadline and json.loads(self.k("run", "status", "--json").stdout)["engine_alive"]:
            time.sleep(0.5)
        st = json.loads(self.k("run", "status", "--json").stdout)
        self.assertEqual(st["run"]["state"], "STOPPED")
        self.assertEqual(self.status("a")["status"], "PENDING")
        self.assertEqual(self.status("a")["payload"]["engine"]["attempts"], 0)  # not the worker's failure
        self.assertFalse(eng.pid_path(self.state).exists())

    def test_a_killed_engine_is_resumed_from_the_board_and_its_orphan_worker_stopped(self):
        self.create("a")
        self.plan({"a": ["hang", "ok"]})
        self.assertEqual(self.k("run", env={"KHOROS_ENGINE_TICK": "0.3"}).returncode, 0)
        deadline = time.time() + 60
        lease = None
        while time.time() < deadline and lease is None:  # the lease exists from the claim; its pid from the start
            bb = Board(self.ws)
            lease = next((l for l in bb.leases() if l["pid"]), None)
            run = bb.current_run()
            bb.db.close()
            time.sleep(0.3)
        self.assertIsNotNone(lease)
        sandboxed = "bwrap" in eng.describe(lease["pid"])
        os.kill(run["pid"], 9)  # the engine dies
        while time.time() < deadline and eng.pid_alive(run["pid"]):
            time.sleep(0.2)
        if sandboxed:  # bwrap --die-with-parent: the worker's sandbox dies with the engine, nothing is orphaned
            gone_by = time.time() + 15
            while time.time() < gone_by and eng.pid_alive(lease["pid"]):
                time.sleep(0.2)
            self.assertFalse(eng.pid_alive(lease["pid"]), eng.describe(lease["pid"]))
        else:  # its own session: it runs on, and the resume stops it
            self.assertTrue(eng.pid_alive(lease["pid"]))
        self.assertIn("not running", self.k("run", "status").stdout)
        self.assertIn("restarts from the board", self.k("run", "resume", env={"KHOROS_ENGINE_TICK": "0.3"}).stdout)
        deadline = time.time() + 180
        while time.time() < deadline and self.status("a")["status"] != "LANDED":
            time.sleep(0.5)
        self.assertFalse(eng.pid_alive(lease["pid"]))
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED")
        self.assertIn("engine restarted", t["payload"]["release_notes"][0]["text"])

    def test_a_dead_engine_is_resumed_from_the_board(self):
        self.create("a")
        bb = Board(self.ws)
        bb.run_start("R-dead", "technical", 999999, "1.0", {"ids": []})
        bb.db.close()
        self.assertIn("not running", self.k("run", "status").stdout)
        self.assertIn("engine not running", self.k("review").stdout)
        proc = self.k("run", "resume", env={"KHOROS_ENGINE_TICK": "0.3"})
        self.assertIn("restarts from the board", proc.stdout)
        deadline = time.time() + 180
        while time.time() < deadline and self.status("a")["status"] != "LANDED":
            time.sleep(1)
        self.assertEqual(self.status("a")["status"], "LANDED")
        while time.time() < deadline and json.loads(self.k("run", "status", "--json").stdout)["run"]["state"] != "DONE":
            time.sleep(0.5)
        run = json.loads(self.k("run", "status", "--json").stdout)["run"]
        log = "".join(p.read_text()[-3000:] for p in (self.state / "runs").glob("*/engine.log"))
        self.assertEqual(run["state"], "DONE", (run.get("reason"), log))

    def test_a_failing_selftest_refuses_the_run(self):
        e = self.engine()
        e.ops = {**e.ops, "selftest": lambda: {"regressions": ["skip_marker"]}}
        eng.selftest_path(self.state).unlink()
        ok, what = e.start()
        self.assertFalse(ok)
        bb = Board(self.ws)
        self.assertEqual(bb.current_run()["state"], "HALTED")
        self.assertIn("gate-selftest regressed", bb.current_run()["reason"])
        bb.db.close()


def engine_processes(run_id=None):
    """pids of `khoros run _engine <run_id>` processes of this test (its KHOROS_STATE_DIR): test classes run side
    by side, and two of them may use the same run id."""
    mine = f"KHOROS_STATE_DIR={os.environ.get('KHOROS_STATE_DIR', '')}".encode()
    out = []
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                argv = Path(f"/proc/{d}/cmdline").read_bytes().split(b"\0")
                env = Path(f"/proc/{d}/environ").read_bytes().split(b"\0")
            except OSError:
                continue
            if b"_engine" in argv and (run_id is None or run_id.encode() in argv) and mine in env:
                out.append(int(d))
    return out


class TestDetachedEngine(EngineBase):
    """The detached engine as a process: killed or stopped at its worst moments, started twice."""
    TICK = {"KHOROS_ENGINE_TICK": "0.3"}

    def tearDown(self):
        bb = Board(self.ws)
        run = bb.current_run()
        bb.db.close()
        if run and eng.engine_running(self.state):
            self.k("run", "stop")
            self.wait(lambda: not eng.engine_running(self.state), 120)
        eng.kill_leftovers(self.state, "", grace=1)
        super().tearDown()

    def wait(self, cond, timeout=120, step=0.3):
        deadline = time.time() + timeout
        while time.time() < deadline:
            got = cond()
            if got:
                return got
            time.sleep(step)
        return cond()

    def board(self, fn):
        bb = Board(self.ws)
        try:
            return fn(bb)
        finally:
            bb.db.close()

    def commit(self, rel, text, mode=None):
        self.write(rel, text)
        if mode:
            os.chmod(self.ws / rel, mode)
        self.git("add", "-A")
        self.git("commit", "-qm", f"test: {rel}")

    def engine_log(self):
        return "".join(p.read_text()[-3000:] for p in (self.state / "runs").glob("*/engine.log"))

    def kill_engine(self):
        pid = self.board(lambda bb: bb.current_run()["pid"])
        os.kill(pid, 9)
        self.assertTrue(self.wait(lambda: not eng.pid_alive(pid), 20))
        self.assertTrue(self.wait(lambda: not eng.engine_running(self.state), 20))

    def gate_tests(self):
        """The gate's test processes the engine started (tagged with its state dir)."""
        out = []
        for pid in eng.leftovers(self.state, ""):
            try:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
                if (b"unittest" in cmd or b"unit_runner" in cmd) and b"fake_claude" not in cmd:  # not the worker
                    out.append(pid)
            except OSError:
                pass
        return out

    def slow_tests(self):
        self.commit("tests/test_x.py", "import os, time, unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n"
                    "        time.sleep(float(os.environ.get('FAKE_SLOW_TEST', '0')))\n")

    def test_an_engine_killed_between_claim_and_worker_start_leaves_no_orphan_claim(self):
        # the setup runs in the gate's sandbox: its marker where the sandbox shows it (the main checkout's git
        # folder, read-only), named by a variable engine.pass_env passes (FAKE_*)
        marker = self.ws / ".git" / "slow-setup"
        marker.write_text("1")
        self.commit("setup.sh", "#!/bin/sh\n[ -f \"$FAKE_SETUP_MARKER\" ] && sleep 60\nexit 0\n", 0o755)
        cfg = (self.ws / ".harness/config.yaml").read_text().replace("verify:\n", "verify:\n  worktree_setup: ./setup.sh\n")
        self.commit(".harness/config.yaml", cfg)
        self.create("a")
        env = {**self.TICK, "FAKE_SETUP_MARKER": str(marker)}
        self.assertEqual(self.k("run", env=env).returncode, 0)
        lease = self.wait(lambda: self.board(lambda bb: bb.get("a")["status"] == "CLAIMED" and bb.leases()), 60)
        self.assertTrue(lease, "the claim's lease is written with the claim")
        self.assertIsNone(lease[0]["pid"])  # the worktree is being set up: no worker yet
        self.assertTrue(self.wait(lambda: eng.leftovers(self.state, ""), 20))  # the slow setup runs
        self.kill_engine()
        marker.unlink()
        self.assertIn("restarts from the board", self.k("run", "resume", env=env).stdout)
        self.wait(lambda: self.status("a")["status"] == "LANDED", 180)
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED", (t["payload"].get("blocked"), self.engine_log()))
        self.assertFalse(t["payload"]["engine"].get("failed_attempts"))  # its worker never started
        self.assertIn("had not started", t["payload"]["release_notes"][0]["text"])
        self.assertFalse(self.wait(lambda: not eng.leftovers(self.state, ""), 20) is False)

    def test_an_engine_killed_between_moving_the_branch_and_recording_the_landing_records_it_on_resume(self):
        inject = _isolated_state.die_in_land(self.tmp.name)
        flag = Path(self.tmp.name) / "die-now"
        flag.write_text("1")
        env = {**self.TICK, "PYTHONPATH": str(inject), "FAKE_DIE_IN_LAND": str(flag)}
        self.create("a")
        before = self.git("rev-parse", "main")
        self.assertEqual(self.k("run", env=env).returncode, 0)
        self.assertTrue(self.wait(lambda: not flag.exists() and not eng.engine_running(self.state), 180),
                        self.engine_log())
        merge = self.git("rev-parse", "main")
        self.assertNotEqual(merge, before)  # the branch moved; the board does not know yet
        self.assertEqual(self.status("a")["status"], "SUBMITTED")
        self.assertIn("restarts from the board", self.k("run", "resume", env=env).stdout)
        self.wait(lambda: self.status("a")["status"] == "LANDED", 120)
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED", (t["payload"].get("land_failure"), self.engine_log()))
        self.assertEqual(t["payload"]["landings"][-1]["merge"], merge)
        verification = t["payload"]["landings"][-1]["verification"]  # the gate's own, written before the move
        self.assertTrue(verification["passed"])
        self.assertEqual(verification["commit"], merge)
        self.assertIn("checks", verification)
        self.assertIsNone(t["payload"].get("landing_intent"))
        self.assertEqual(self.git("rev-parse", "main"), merge)  # landed once
        state = self.wait(lambda: (self.board(lambda bb: bb.current_run()["state"]) == "DONE") or None, 60)
        self.assertTrue(state, (self.board(lambda bb: bb.current_run()["reason"]), self.engine_log()))

    def test_an_engine_killed_during_the_gate_has_its_test_run_stopped_on_resume(self):
        self.slow_tests()
        self.create("a")
        self.assertEqual(self.k("run", env={**self.TICK, "FAKE_SLOW_TEST": "120"}).returncode, 0)
        first = self.wait(self.gate_tests, 120)
        time.sleep(2)  # the slow test's processes: a fast class's child may end on its own meanwhile
        tests = [p for p in self.gate_tests() if p in first]
        self.assertTrue(tests, "the gate's test run started")
        names = {p: eng.describe(p) for p in tests}
        self.kill_engine()
        if any("bwrap" in n for n in names.values()):  # bwrap --die-with-parent: the sandbox dies with the engine
            gone = self.wait(lambda: not any(eng.pid_alive(p) for p in tests) or None, 15)
            self.assertTrue(gone, [names[p] for p in tests if eng.pid_alive(p)])
        else:
            self.assertTrue(all(eng.pid_alive(p) for p in tests),  # orphaned: their own session
                            [names[p] for p in tests if not eng.pid_alive(p)])
        resumed = time.time()
        self.k("run", "resume", env={**self.TICK, "FAKE_SLOW_TEST": "0"})
        gone = self.wait(lambda: not any(eng.pid_alive(p) for p in tests), 30)
        logs = "\n".join(p.read_text()[-3000:] for p in (self.state / "runs").glob("*/engine.log"))
        self.assertTrue(gone, f"the orphaned gate run, {time.time() - resumed:.0f} s after the resume: "
                              f"{[eng.describe(p) for p in tests if eng.pid_alive(p)]}\n{logs}")
        self.wait(lambda: self.status("a")["status"] == "LANDED", 180)
        t = self.status("a")
        self.assertEqual(t["status"], "LANDED")
        self.assertEqual(t["payload"]["engine"]["failed_attempts"], 1)  # the attempt the engine died in counts

    def test_stop_during_the_gate_aborts_it_cleanly_then_exits(self):
        self.slow_tests()
        self.create("a")
        self.assertEqual(self.k("run", env={**self.TICK, "FAKE_SLOW_TEST": "120"}).returncode, 0)
        tests = self.wait(self.gate_tests, 120)
        self.assertTrue(tests, "the gate's test run started")
        t0 = time.time()
        out = self.k("run", "stop").stdout
        self.assertIn("gates in progress are stopped", out)
        self.assertTrue(self.wait(lambda: not eng.engine_running(self.state), 60))
        self.assertLess(time.time() - t0, 60)  # not after the 120 s test run
        self.assertFalse(any(eng.pid_alive(p) for p in tests))
        t = self.status("a")
        self.assertEqual(t["status"], "PENDING")
        self.assertIn("during its gate", t["payload"]["release_notes"][-1]["text"])
        self.assertFalse(t["payload"]["engine"].get("failed_attempts"))  # not the worker's failure
        self.assertNotIn("a: ", self.git("log", "--format=%s", "main"))
        self.assertEqual(self.board(lambda bb: bb.current_run()["state"]), "STOPPED")
        self.assertEqual(self.board(lambda bb: bb.leases()), [])
        self.assertEqual(eng.leftovers(self.state, ""), [])

    def test_a_worker_that_exits_over_its_budget_is_blocked_not_landed(self):
        cfg = (self.ws / ".harness/config.yaml").read_text().replace("unit_tokens: 150000", "unit_tokens: 1000")
        self.commit(".harness/config.yaml", cfg)
        self.create("a")
        self.assertEqual(self.k("run", env={**self.TICK, "FAKE_TOKENS": "100000"}).returncode, 0)
        self.wait(lambda: self.status("a")["status"] in ("BLOCKED", "LANDED"), 120)
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["blocked"]["kind"], "budget")
        self.assertGreaterEqual(t["payload"]["engine"]["output_tokens"], 100000)
        self.assertNotIn("a: ", self.git("log", "--format=%s", "main"))  # nothing landed

    def test_two_concurrent_resumes_start_one_engine(self):
        self.create("a")
        self.create("b")
        self.plan({"a": "hang", "b": "hang"})
        self.board(lambda bb: bb.run_start("R-dead", "technical", 999999, eng.installed_version(CLI.this_version()),
                                           {"ids": []}))
        e = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
        e.update(self.TICK)
        procs = [subprocess.Popen([sys.executable, str(KHOROS), "run", "resume"], cwd=str(self.ws), env=e,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(2)]
        for p in procs:
            p.wait(60)
        self.wait(lambda: self.board(lambda bb: bb.leases()), 60)
        # the second engine exits as soon as it finds the lock taken; under load its start-up alone can take
        # seconds, so wait for its message (not a fixed sleep), then for it to be gone
        out = eng.run_dir(self.state, "R-dead") / "engine.out"
        self.wait(lambda: out.exists() and "another engine runs" in out.read_text(), 60)
        self.wait(lambda: len(engine_processes("R-dead")) <= 1, 30)
        self.assertEqual(len(engine_processes("R-dead")), 1)
        # their scopes overlap (tests/): one engine runs one of them; two engines would each have claimed one
        self.assertEqual(len(self.board(lambda bb: bb.leases())), 1)

    def test_resume_is_refused_while_the_engine_stops(self):
        self.board(lambda bb: bb.run_start("R-1", "technical", os.getpid(), "1.0", {"ids": []}))
        self.board(lambda bb: bb.run_set("R-1", state="STOPPING"))
        lock = eng.engine_lock(self.state)  # an engine that still finishes its lanes (its lock and its pid file)
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "_engine", "R-1"])
        eng.pid_path(self.state).write_text(f"{holder.pid} R-1\n")
        try:
            proc = self.k("run", "resume")
            self.assertEqual(proc.returncode, 1)
            self.assertIn("still stopping", proc.stderr)
            self.assertIn("is STOPPING", self.k("run").stderr)
        finally:
            os.close(lock)
            holder.kill()
            holder.wait()
            eng.pid_path(self.state).unlink()
        self.assertEqual(self.board(lambda bb: bb.current_run()["state"]), "STOPPING")


class TestRecovery(EngineBase):
    def claim(self, e, tid, lease=True):
        bb = e.bb
        token = bb.claim(tid, f"engine:{e.run_id}:{tid}",
                         lease={"run_id": e.run_id, "phase": "setup", "attempt": 1} if lease else None)
        return bb, token

    def test_recover_books_the_heartbeat_tokens_and_counts_the_attempt(self):
        self.create("a")
        e = self.engine()
        for n in (1, 2):
            bb, token = self.claim(e, "a")
            bb.lease_set("a", e.run_id, token, "implement", n, pid=999999, data={"session": f"s{n}"})
            bb.beat("a", e.run_id, {"output_tokens": 700})
            e.recover()
            t = self.status("a")
            self.assertEqual(t["payload"]["engine"]["output_tokens"], 700 * n)
            self.assertEqual(t["payload"]["engine"]["failed_attempts"], n)
        self.assertEqual(t["status"], "BLOCKED")  # a worker that keeps killing the engine gets two attempts
        self.assertEqual(t["payload"]["blocked"]["kind"], "attempts")
        self.assertEqual(Board(self.ws).leases(), [])

    def test_recover_books_the_real_usage_from_the_log_once(self):
        """An engine that died: the session's log has what each message really used; the heartbeat was behind."""
        self.create("a")
        e = self.engine()
        ev = lambda x: json.dumps({"type": "stream_event", "event": x}) + "\n"  # noqa: E731
        (e.dir / "a-implement-1.jsonl").write_text(
            ev({"type": "message_start", "message": {"id": "m1", "model": "claude-opus-5-6",
                                                     "usage": {"input_tokens": 1000, "output_tokens": 1}}})
            + ev({"type": "message_delta", "usage": {"output_tokens": 50000}}) + '{"type": "assis')  # cut short
        bb, token = self.claim(e, "a")
        lease = dict(pid=999999, data={"session": "s1", "role": "worker", "tier": "T1", "budget": 225000})
        bb.lease_set("a", e.run_id, token, "implement", 1, **lease)
        bb.beat("a", e.run_id, {"output_tokens": 700, "cost_usd": 0.01})
        e.recover()
        self.assertEqual(self.status("a")["payload"]["engine"]["output_tokens"], 50000)
        self.assertAlmostEqual(self.status("a")["payload"]["engine"]["cost_usd"], 1.004)
        (line,) = self.ledger("engine.attempt")  # the day's limit and the stats see it
        self.assertEqual((line["attrs"]["outcome"], line["attrs"]["output_tokens"]), ("engine died", 50000))
        self.assertAlmostEqual(e.day_spent(), 1.004)
        # an engine that died after the session was booked (in the gate): not a second time
        bb, token = self.claim(e, "a")
        bb.lease_set("a", e.run_id, token, "implement", 1, **lease)
        e.recover()
        self.assertEqual(self.status("a")["payload"]["engine"]["output_tokens"], 50000)
        self.assertEqual(len(self.ledger("engine.attempt")), 1)

    def test_an_answer_gives_a_fresh_set_of_attempts_and_keeps_the_history(self):
        self.create("a")
        e = self.engine()
        bb, token = self.claim(e, "a")
        bb.note("a", {"engine": {"run": e.run_id}}, token=token)  # as a claim of the run does
        bb.release("a", note="", token=token)
        for again in (False, True):
            for n in (1, 2):  # one failure is retried, the second one blocks: the first time and after each answer
                bb, token = self.claim(e, "a")
                e.fail(bb, "a", token, f"broken {n}.")
                self.assertEqual(self.status("a")["status"], "PENDING" if n == 1 else "BLOCKED", (again, n))
            self.assertEqual(self.status("a")["payload"]["blocked"]["kind"], "attempts")
            e.ask(e.run_row())
            if again:
                bb.restore("a")  # reopening it is the owner's decision too
            else:
                bb.answer("a", "try it with JSON", "tester")
            e.ask(e.run_row())
            self.assertEqual(self.status("a")["payload"]["engine"]["failed_attempts"], 0)
        p = self.status("a")["payload"]
        self.assertEqual([(a["text"], a["failed_attempts"]) for a in p["answers"]], [("try it with JSON", 2)])
        self.assertIn("2 attempts failed", p["answers"][0]["block"]["reason"])
        self.assertEqual(sum("failed" in n["text"] for n in p["release_notes"]), 2)
        self.assertEqual(len([r for r in self.ledger("engine.notify") if r["attrs"]["need"] == "question"]), 2)

    def test_recover_releases_a_claim_without_a_lease(self):
        self.create("a")
        e = self.engine()
        self.claim(e, "a", lease=False)  # an engine of before this fix died between the claim and the lease
        e.recover()
        self.assertEqual(self.status("a")["status"], "PENDING")

    def test_recover_marks_an_unfinished_landing_and_review_lists_it(self):
        self.create("a")
        e = self.engine()
        bb, token = self.claim(e, "a")
        bb.submit("a", "done", {"passed": True}, token=token)
        e.recover()
        t = self.status("a")
        self.assertEqual(t["status"], "SUBMITTED")
        self.assertIn("during this task's landing", t["payload"]["land_failure"]["reason"])
        self.assertIn("a", self.k("review").stdout)

    def test_a_failed_rebase_of_a_submitted_task_blocks_it(self):
        self.create("a")
        e = self.engine()
        bb, token = self.claim(e, "a")
        bb.submit("a", "done", {"passed": True}, token=token)
        e.fail(bb, "a", token, "the worker exited with 3 in rebase.")
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertEqual(t["payload"]["blocked"]["kind"], "land")
        self.assertIn("rebase", t["payload"]["land_failure"]["reason"] if t["payload"].get("land_failure")
                      else t["payload"]["blocked"]["reason"])
        bb2, token2 = None, None
        self.create("b")
        bb2, token2 = self.claim(e, "b")
        bb2.submit("b", "done", {"passed": True}, token=token2)
        e.stopped(bb2, "b", token2, "the run stopped")
        self.assertEqual(self.status("b")["status"], "SUBMITTED")
        self.assertEqual(self.status("b")["payload"]["land_failure"]["reason"], "the run stopped")

    def test_task_ids_that_name_paths_are_refused_and_legacy_ones_skipped(self):
        bb = Board(self.ws)
        for bad in ("a/b", "..", "x..y", "a b", "a;rm", "$(x)", "-a", ""):
            with self.assertRaises(BoardError, msg=bad):
                bb.create(bad, "t", files=["src/x.py"], criteria=["c"])
        bb.create("ok-1.2_x", "t", files=["src/x.py"], criteria=["c"])
        self.assertNotEqual(self.k("task", "create", "a/b", "t", "--files", "x", "--criteria", "c").returncode, 0)
        bb.create("legacy", "t", files=["src/legacy.py"], criteria=["c"])
        bb.db.execute("UPDATE task SET id = 'old/one' WHERE id = 'legacy'")
        bb.db.execute("UPDATE task SET status = 'DROPPED' WHERE id = 'ok-1.2_x'")
        bb.db.commit()
        bb.db.close()
        e = self.engine()
        self.assertEqual(e.schedule(e.run_row()), [])
        self.assertIn("skipped 'old/one'", (e.dir / "engine.log").read_text())


class TestNothingCanGoOn(EngineBase):
    """A run ends, or pauses and says what it waits for; a landing that was cut short is tried again."""

    def set(self, sql, *args):
        bb = Board(self.ws)
        bb.db.execute(sql, args)
        bb.db.commit()
        bb.db.close()

    def cut(self, e):
        """The engine's landing stops the run once the task is submitted: the first one only."""
        land, calls = e.ops["land"], []

        def once(bb, tid, verdict, summary, token):
            calls.append(tid)
            if len(calls) > 1:
                return land(bb, tid, verdict, summary, token)
            bb.submit(tid, summary, CLI.submission_record(verdict), result=verdict.get("result"),
                      risk_lift=verdict["risk_lift"], token=token)
            bb.run_set(e.run_id, state="STOPPING", reason="the owner stopped it")
            e.stop_event.wait(20)
            return {"outcome": "land_failed", "reason": "stopped"}
        e.ops = {**e.ops, "land": once}
        return e

    def test_a_task_behind_a_draft_pauses_the_run_which_goes_on_when_the_owner_readies_it(self):
        self.create("d")
        self.set("UPDATE task SET status = 'DRAFT' WHERE id = 'd'")
        self.create("b", "d")
        self.create("c")
        said = []

        def owner():
            said.append((self.run_state(), self.status("c")["status"], self.k("task", "ready", "d")))
        final = self.run_engine(self.engine(), on_idle=owner)
        (run, c, ready), = said
        self.assertEqual((run["state"], c), ("PAUSED", "LANDED"))  # the independent work went on first
        self.assertIn("b needs d, which is a DRAFT", run["reason"])
        self.assertIn("khoros task ready d", run["reason"])
        self.assertEqual(ready.returncode, 0, ready.stderr)
        self.assertEqual(final, "DONE", self.output[-3000:])
        self.assertEqual([self.status(t)["status"] for t in "bcd"], ["LANDED"] * 3)
        self.assertEqual(len([n for n in self.ledger("engine.notify") if n["attrs"]["need"] == "paused"]), 1)

    def run_state(self):
        bb = Board(self.ws)
        try:
            return bb.current_run()
        finally:
            bb.db.close()

    def test_what_a_run_waits_for_is_named(self):
        for tid, deps in (("a", ""), ("b", "a"), ("c", "b")):
            self.create(tid, deps)
        for status, ids, said in (
                ("REVERTED", (), "b needs a, which was reverted"),
                ("SUBMITTED", (), "b needs a, which is SUBMITTED and did not land (`khoros land a`)"),
                ("PENDING", ("b", "c"), "b needs a, which is PENDING and not one of this run's tasks"),
                ("CLAIMED", ("b", "c"), "b needs a, which is CLAIMED"),
                ("BLOCKED", ("b", "c"), "b needs a, which is BLOCKED"),
                ("CLAIMED", (), "a is CLAIMED by someone"),
                ("DROPPED", (), "c needs b, which depends on a dropped task")):
            with self.subTest(status, ids=ids):
                self.set("UPDATE task SET status = ?, owner = 'someone' WHERE id = 'a'", status)
                self.set("UPDATE task SET status = 'PENDING' WHERE id <> 'a'")
                self.set("DELETE FROM run")
                self.assertEqual(self.run_engine(self.engine(ids=ids)), "STOPPED")
                self.assertIn(said, self.waited)

    def test_a_task_the_run_cannot_claim_is_named(self):
        self.create("a")
        self.set("UPDATE task SET criteria_json = '[]'")
        e = self.engine()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            for _ in range(3):
                self.assertEqual(e.schedule(e.run_row()), [])
        why, told = e.stuck()
        self.assertIn("a cannot be claimed", why)
        self.assertEqual((e.dir / "engine.log").read_text().count("cannot claim a"), 1)  # not once a tick

    def test_a_question_pauses_the_run_and_notifies_once(self):
        self.create("a")
        self.create("b", "a")
        self.plan({"a": "question"})
        self.assertEqual(self.run_engine(self.engine()), "STOPPED")
        self.assertIn("a waits for your answer", self.waited)
        self.assertEqual([n["attrs"]["need"] for n in self.ledger("engine.notify")], ["question"])

    def test_a_landing_cut_short_by_a_stop_is_tried_again_by_the_next_run(self):
        self.create("a")
        self.create("b", "a")
        self.assertEqual(self.run_engine(self.cut(self.engine())), "STOPPED", self.output[-3000:])
        self.assertEqual((self.status("a")["status"], self.status("b")["status"]), ("SUBMITTED", "PENDING"))
        self.assertEqual(self.run_engine(self.engine()), "DONE", self.output[-3000:])
        self.assertEqual((self.status("a")["status"], self.status("b")["status"]), ("LANDED", "LANDED"))
        phases = [a["attrs"]["phase"] for a in self.ledger("engine.attempt") if a["task_id"] == "a"]
        self.assertEqual(phases, ["implement", "review"])  # the change it reviewed: neither is paid again
        self.assertEqual(len([g for g in self.ledger("gate.evidence") if g["task_id"] == "a"]), 2)  # judged again

    def dies_in_its_landing(self, tid="a"):
        """As an engine that died there leaves it: SUBMITTED, no failure recorded, its lease in place."""
        bb = Board(self.ws)
        token = bb.get(tid)["lease_token"]
        bb.note(tid, {"land_failure": None})
        bb.lease_set(tid, "R-dead", token, "review", 1)
        bb.db.close()

    def test_a_landing_cut_short_by_a_crash_is_tried_again_and_not_for_ever(self):
        self.create("a")
        self.run_engine(self.cut(self.engine()))
        self.dies_in_its_landing()
        self.assertEqual(self.run_engine(self.engine()), "DONE", self.output[-3000:])
        self.assertEqual(self.status("a")["status"], "LANDED")
        self.create("b")
        self.run_engine(self.cut(self.engine()))
        for n in (1, 2):
            self.dies_in_its_landing("b")
            self.engine_recovers()
            self.assertEqual(self.status("b")["status"], "SUBMITTED" if n == 1 else "BLOCKED")
        blocked = self.status("b")["payload"]["blocked"]
        self.assertEqual(blocked["kind"], "land")
        self.assertIn("2 times", blocked["reason"])
        self.assertIn("khoros answer b", blocked["question"])
        self.assertEqual(self.status("b")["payload"]["engine"]["landings_cut"], 2)
        self.assertEqual(self.k("answer", "b", "try again").returncode, 0)
        self.assertEqual(self.status("b")["payload"]["engine"]["landings_cut"], 0)
        self.set("DELETE FROM run")
        self.run_engine(self.cut(self.engine()))  # one more crash is the first again, not the third
        self.dies_in_its_landing("b")
        self.engine_recovers()
        self.assertEqual(self.status("b")["status"], "SUBMITTED")

    def engine_recovers(self):
        self.set("DELETE FROM run")
        e = self.engine()
        with contextlib.redirect_stdout(io.StringIO()):
            e.recover()
        return e

    def test_a_landing_that_may_have_reached_the_branch_is_not_written_off_while_another_holds_the_lock(self):
        self.create("a")
        self.run_engine(self.cut(self.engine()))
        self.dies_in_its_landing()
        bb = Board(self.ws)
        bb.note("a", {"landing_intent": {"commit": "c", "merge": "m"}})
        bb.db.close()
        with unittest.mock.patch.object(CLI, "recover_landing", lambda *a: None):  # the lock did not come free
            self.engine_recovers()
        p = self.status("a")["payload"]
        self.assertEqual((p["landing_intent"]["merge"], p["land_failure"]), ("m", None))
        lock = CLI.integration_lock
        with lock(self.ws), unittest.mock.patch.object(CLI, "integration_lock", lambda root, timeout: lock(root, 0)):
            bb = Board(self.ws)
            self.assertIsNone(CLI.recover_landing(self.ws, bb, "a"))
            bb.db.close()

    def test_a_review_that_was_cut_short_is_not_taken_for_a_passed_one(self):
        self.create("a")
        e = self.engine()
        e.review = lambda *a: "the full review"
        bb = Board(self.ws)
        self.addCleanup(bb.db.close)
        for outcome in ("answering", "skipped", "failed"):  # answering: its findings are open
            bb.note("a", {"review": {"final": "f", "base": "b", "outcome": outcome}})
            self.assertEqual(e.recheck(bb, "a", 1, None, "", "", {"head": "h", "verdict": {"base": "b"}}, {}),
                             "the full review")

    def test_a_lane_that_fails_after_the_submit_blocks_the_task(self):
        self.create("a")
        self.run_engine(self.cut(self.engine()))
        e = self.engine()
        e.worktree = lambda tid, start: (_ for _ in ()).throw(RuntimeError("no space for a worktree"))
        self.assertEqual(self.run_engine(e), "STOPPED")
        t = self.status("a")
        self.assertEqual(t["status"], "BLOCKED")
        self.assertIn("no space for a worktree", t["payload"]["blocked"]["reason"])


class TestLiveness(unittest.TestCase):
    def test_each_child_counts_on_its_own_and_a_reparented_one_in_the_session(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        marker = Path(tmp.name) / "second"
        burn = "import time\nend = time.process_time() + float(__import__('sys').argv[1])\n" \
               "while time.process_time() < end: pass\n"
        (Path(tmp.name) / "burn.py").write_text(burn)
        (Path(tmp.name) / "spawn.py").write_text(  # exits at once: the burner is reparented out of the tree
            "import subprocess, sys\nsubprocess.Popen([sys.executable, sys.argv[1], '0.6'])\n")
        leader = (f"import subprocess, sys, time\nt = {tmp.name!r}\n"
                  "subprocess.run([sys.executable, t + '/burn.py', '1.0'])\n"
                  f"time.sleep(2.5)\nopen({str(marker)!r}, 'w').write('1')\n"
                  "subprocess.run([sys.executable, t + '/spawn.py', t + '/burn.py'])\ntime.sleep(3)\n")
        proc = subprocess.Popen([sys.executable, "-c", leader], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        live = eng.Liveness(proc.pid, window=1.0, min_cpu=0.2)
        seen = []
        end = time.time() + 12
        while time.time() < end and proc.poll() is None:
            seen.append((marker.exists(), live.poll()[1]))
            time.sleep(0.1)
        before = [b for m, b in seen if not m]
        after = [b for m, b in seen if m]
        self.assertTrue(any(before), "the first child is busy")
        self.assertFalse(all(before), "idle between the children")
        self.assertTrue(any(after), "the second, smaller and reparented child is busy too")


if __name__ == "__main__":
    unittest.main()
