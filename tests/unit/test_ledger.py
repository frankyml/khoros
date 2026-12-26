#!/usr/bin/env python3
"""The ledger (plugin/_harness/ledger.py): every board transition, gate event and verification appends one line;
a failed write never undoes a transition and shows in doctor; backfill imports history and is idempotent."""

import json
import sqlite3
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

ROOT = Path(__file__).resolve().parents[2]
KHOROS = ROOT / "bin" / "khoros"
GATE = ROOT / "bin" / "khoros-gate"
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))

import ledger  # noqa: E402
import board  # noqa: E402
from board import Board  # noqa: E402

PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FIELDS = {"v", "id", "ts", "kind", "actor", "run_id", "task_id", "attrs"}


class Repo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve() / "proj"
        self.ws.mkdir()
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            self.git(*args)
        (self.ws / ".harness").mkdir()
        (self.ws / ".harness" / "config.yaml").write_text("verify:\n  gate: on\n  review: off\n")
        (self.ws / "tests").mkdir()
        (self.ws / "tests" / "test_x.py").write_text(PASSING)
        (self.ws / ".gitignore").write_text("*.db\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.path = ledger.ledger_path(self.ws)

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True,
                              text=True).stdout.strip()

    def k(self, *args, env=None):
        e = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
        e.update(env or {})
        return subprocess.run([sys.executable, str(KHOROS), *_isolated_state.with_result(args)], cwd=str(self.ws), capture_output=True,
                              text=True, env=e, timeout=300)

    def lines(self):
        return [json.loads(l) for l in self.path.read_text().splitlines()] if self.path.exists() else []


class BoardLedgerTest(Repo):
    def test_every_transition_appends_one_line_in_the_rfc_shape(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        bb.claim("t-1", "w1", commit="abc")
        bb.submit("t-1", "done", {"passed": True, "commit": "abc"})
        bb.land("t-1", {"commit": "abc", "merge": "m", "branch": "main", "confirmed_by": "owner"},
                board.draw_audit(0))
        bb.audit("t-1", "ok", "read it", "owner")
        lines = self.lines()
        self.assertEqual([l["kind"] for l in lines], ["task.created", "task.claimed", "task.submitted",
                                                      "task.landed", "task.audited"])
        for l in lines:
            self.assertEqual(set(l), FIELDS)
            self.assertEqual((l["v"], l["task_id"]), (1, "t-1"))
            self.assertRegex(l["id"], r"^[0-9A-HJKMNP-TV-Z]{26}$")
            self.assertRegex(l["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(lines[4]["actor"], "owner")
        self.assertEqual((lines[3]["attrs"]["done"], lines[3]["attrs"]["audit"]), (True, False))
        self.assertEqual(len({l["id"] for l in lines}), 5)

    def test_a_rolled_back_transition_logs_nothing(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        with self.assertRaises(Exception):
            bb.submit("t-1", "not claimed", {})
        self.assertEqual(len(self.lines()), 1)

    def test_a_failed_ledger_write_keeps_the_transition_and_shows_in_doctor_until_backfill(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        self.path.unlink()
        self.path.mkdir()  # the ledger cannot be opened for writing
        bb.claim("t-1", "w1")
        self.assertEqual(Board(self.ws).get("t-1")["status"], "CLAIMED")
        self.path.rmdir()
        self.assertEqual(ledger.missing_board_events(self.ws, bb), 2)
        doctor = self.k("doctor").stdout
        self.assertIn("✗ ledger", doctor)
        self.assertIn("2 board event(s) missing", doctor)
        self.assertIn("added 2 line(s)", self.k("ledger", "backfill").stdout)
        self.assertEqual(ledger.missing_board_events(self.ws, bb), 0)
        self.assertIn("✓ ledger", self.k("doctor").stdout)
        self.assertEqual([l["kind"] for l in self.lines()], ["task.created", "task.claimed"])

    def test_live_lines_and_backfilled_lines_share_ids(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        bb.claim("t-1", "w1")
        live = {l["id"] for l in self.lines()}
        backfilled = {r["id"] for r in ledger.board_records(bb)}
        self.assertEqual(live, backfilled)

    def test_parallel_appends_never_interleave(self):
        procs = [subprocess.Popen([sys.executable, "-c", (
            "import sys; sys.path.insert(0, sys.argv[1]); import ledger; from pathlib import Path\n"
            "for i in range(200): ledger.append(Path(sys.argv[2]), [ledger.record('x.y', attrs={'pad': 'z' * 3000,"
            " 'i': i})])"), str(ROOT / "plugin" / "_harness"), str(self.path)]) for _ in range(4)]
        for p in procs:
            p.wait(timeout=60)
        lines = self.lines()  # json.loads fails on a torn or interleaved line
        self.assertEqual(len(lines), 800)


class BackfillTest(Repo):
    def test_backfill_imports_board_gate_and_git_and_is_idempotent(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        bb.db.execute("INSERT INTO task (id, title, status, created_at, updated_at) VALUES "
                      "('t-0', 'from khoros 3', 'PENDING', 1.0, 1.0)")  # a task whose creation was never logged
        self.path.unlink()
        gate = self.ws / ".git" / "khoros"
        gate.mkdir(parents=True)
        (gate / "events.jsonl").write_text("\n".join(json.dumps(e) for e in [
            {"ts": time.time() - 50, "session": "s1", "event": "session_start", "tree": "x"},
            {"ts": time.time() - 40, "session": "s1", "event": "block", "rules": ["LINT_FAILURE"]},
            {"broken": True}]) + "\nnot json\n")
        self.git("checkout", "-qb", "t-1")
        (self.ws / "a.py").write_text("x = 1\n")
        self.git("add", "a.py")
        self.git("commit", "-qm", "work")
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "Land t-1: first", "t-1")
        land = self.git("rev-parse", "HEAD")
        self.git("revert", "--no-edit", "-m", "1", land)
        out = self.k("ledger", "backfill").stdout
        self.assertIn("added 6 line(s)", out)
        self.assertIn("board 2, gate 2, git 2", out)
        self.assertEqual(sorted(l["kind"] for l in self.lines()), [
            "gate.block", "gate.session_start", "git.landed", "git.reverted", "task.created", "task.created"])
        by_kind = {}
        for l in self.lines():
            by_kind.setdefault(l["kind"], []).append(l)
        self.assertEqual(by_kind["git.landed"][0]["task_id"], "t-1")
        self.assertEqual(by_kind["git.reverted"][0]["attrs"]["reverts"], land)
        self.assertTrue(any(l["attrs"].get("inferred") for l in by_kind["task.created"]))
        self.assertEqual(by_kind["gate.block"][0]["actor"], "gate")
        self.assertIn("added 0 line(s)", self.k("ledger", "backfill").stdout)
        self.assertEqual(len(self.lines()), 6)

    def test_khoros_3_events_are_attributed_to_the_task_in_trace_id(self):
        rec = ledger.board_record(5, "2026-10-16T17:23:58.221142+00:00", "orchestrator", "TASK_SUBMITTED_FOR_REVIEW",
                                  "worker", "task-012", {"status": "x"}, {"task-012"})
        self.assertEqual((rec["task_id"], rec["kind"]), ("task-012", "task.submitted"))
        self.assertEqual(rec["ts"], "2026-10-16T17:23:58.221Z")

    def test_board_ids_do_not_depend_on_the_time_zone(self):
        a = ledger.board_record(3, "2026-12-05T10:00:00", "t", "TASK_CLAIMED", "khoros", "abc", {})
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Tokyo"
            time.tzset()
            b = ledger.board_record(3, "2026-12-05T10:00:00", "t", "TASK_CLAIMED", "khoros", "abc", {})
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()
        self.assertEqual(a["id"], b["id"])
        self.assertNotEqual(a["ts"], b["ts"])


class WritersTest(Repo):
    def test_gate_events_reach_the_ledger_once(self):
        payload = json.dumps({"cwd": str(self.ws), "session_id": "sess-1", "source": "startup"})
        subprocess.run([sys.executable, str(GATE), "session-start"], input=payload, cwd=str(self.ws),
                       capture_output=True, text=True, timeout=60, check=True)
        gate_lines = [l for l in self.lines() if l["kind"] == "gate.session_start"]
        self.assertEqual(len(gate_lines), 1)
        self.assertEqual(gate_lines[0]["attrs"]["session"], "sess-1")
        self.k("ledger", "backfill")
        self.assertEqual(len([l for l in self.lines() if l["kind"] == "gate.session_start"]), 1)

    def test_verify_appends_its_result(self):
        self.assertEqual(self.k("verify", "--fast").returncode, 0)
        res = [l for l in self.lines() if l["kind"] == "verify.result"]
        self.assertEqual(len(res), 1)
        self.assertEqual((res[0]["attrs"]["scope"], res[0]["attrs"]["passed"], res[0]["attrs"]["fast"]),
                         ("verify", True, True))

    def test_submit_verification_is_logged_with_the_task(self):
        self.k("init")
        self.k("task", "create", "t-1", "first", "--criteria", "c", "--files", "src/")
        self.k("claim", "t-1", "--worker", "w")
        self.git("switch", "-q", "-c", "t-1")  # task work goes on a task branch
        (self.ws / "src").mkdir()
        (self.ws / "src" / "a.py").write_text("A = 1\n")
        (self.ws / "tests").mkdir(exist_ok=True)
        (self.ws / "tests" / "test_a.py").write_text("import os, unittest\n\nclass A(unittest.TestCase):\n"
                                                     "    def test_a(self):\n"
                                                     "        self.assertTrue(os.path.exists('src/a.py'))\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "work")
        proc = self.k("submit", "t-1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        ev = [l for l in self.lines() if l["kind"] == "gate.evidence"]  # stage 1: the task's commit
        self.assertEqual([(e["task_id"], e["attrs"]["outcome"]) for e in ev], [("t-1", "pass")])
        self.assertEqual(ev[0]["attrs"]["checks"]["fail_to_pass"], "pass")
        land = [l for l in self.lines() if l["kind"] == "gate.landing"]  # stage 2: the merge, with its durations
        self.assertEqual([(e["task_id"], e["attrs"]["outcome"]) for e in land], [("t-1", "landed")])
        self.assertIn("lock_wait_s", land[0]["attrs"])
        self.assertIn("verify_s", land[0]["attrs"])


if __name__ == "__main__":
    unittest.main()


class ReviewFindingsLedgerTest(Repo):
    def test_read_drops_duplicate_ids(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        line = self.path.read_text()
        self.path.write_text(line + line)  # a live line and a backfilled copy with the same id
        self.assertEqual(len(ledger.read(self.path)), 1)

    def test_backfill_skips_ids_written_while_it_ran(self):
        bb = Board(self.ws)
        bb.create("t-1", "first", files=["src/"], criteria=["c"])
        self.path.unlink()
        real_read = ledger.read
        calls = []

        def racing_read(path):
            calls.append(1)
            if len(calls) == 1:
                out = real_read(path)
                bb.claim("t-1", "w")  # a transition commits (and appends live) while backfill builds its lines
                return out
            return real_read(path)

        ledger.read = racing_read
        try:
            ledger.backfill(self.ws, bb, [])
        finally:
            ledger.read = real_read
        ids = [l["id"] for l in self.lines()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 2)

    def test_a_failed_commit_logs_nothing_later(self):
        bb = Board(self.ws)

        class FailingCommit:
            def __init__(self, db):
                self.db, self.fail = db, True

            def execute(self, sql, *a):
                if sql == "COMMIT" and self.fail:
                    self.fail = False
                    raise sqlite3.OperationalError("database is locked")
                return self.db.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(self.db, name)

        bb.db = FailingCommit(bb.db)
        with self.assertRaises(sqlite3.OperationalError):
            bb.create("t-1", "never committed")
        bb.create("t-2", "committed")
        self.assertEqual([(l["kind"], l["task_id"]) for l in self.lines()], [("task.created", "t-2")])
        self.assertEqual([t["id"] for t in Board(self.ws).list()], ["t-2"])
