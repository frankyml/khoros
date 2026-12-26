#!/usr/bin/env python3
"""Task board (plugin/_harness/board.py) through the CLI: lifecycle (DRAFT -> PENDING -> CLAIMED -> SUBMITTED ->
LANDED), dependencies, verification on submit and at landing, and migration of Khoros 5 and v6 boards to v7."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugin" / "_harness"))
import board as board_module  # noqa: E402
from board import Board, BoardError  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
KHOROS = ROOT / "bin" / "khoros"
PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAILING = PASSING.replace("assertTrue(True)", "assertTrue(False)")

V5_SCHEMA = (  # Khoros 5.2's board, verbatim
    """CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, owner TEXT, status TEXT NOT NULL,
        fencing_token INTEGER NOT NULL DEFAULT 0, lease_expires_at REAL, payload_json TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        task_type TEXT NOT NULL DEFAULT 'feature', depends_on_json TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, trace_id TEXT NOT NULL,
        sender TEXT NOT NULL, recipient TEXT NOT NULL, event_type TEXT NOT NULL, severity TEXT NOT NULL,
        payload_json TEXT NOT NULL)""",
)


class BoardBase(unittest.TestCase):
    init_board = True
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve()
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "tester"]):
            subprocess.run(["git", *args], cwd=str(self.ws), check=True)
        (self.ws / ".harness").mkdir()
        (self.ws / ".harness" / "config.yaml").write_text("verify:\n  gate: on\n")
        self.write("tests/test_x.py", PASSING)
        self.write(".gitignore", "*.db\n")  # the board is not committed
        subprocess.run(["git", "add", "-A"], cwd=str(self.ws), check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(self.ws), check=True)
        if self.init_board:
            _isolated_state.owner_init(self.ws)  # the owner sets the project up: main is the base branch

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def k(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
        return subprocess.run([sys.executable, str(KHOROS), *_isolated_state.with_result(args)], cwd=str(self.ws), capture_output=True,
                              text=True, timeout=120, env=env)

    def ok(self, *args):
        proc = self.k(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def task(self, tid):
        """(status, payload) through the --json read contract."""
        rec = json.loads(self.ok("task", "show", tid, "--json"))
        return rec["status"], rec["payload"]

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True,
                              text=True).stdout.strip()

    def create(self, tid, *extra):
        """A defined task (criteria and scope), so it is PENDING."""
        return self.ok("task", "create", tid, f"title {tid}", "--criteria", "it works", "--files", "src/", *extra)

    def work(self, rel=None, text="x = 1\n"):
        """Commit a change on a task branch in the checkout (the work a claimed task does); from main, it starts
        a new branch."""
        if self.git("branch", "--show-current") == "main":
            self.git("switch", "-q", "-c", f"work-{len(self.git('branch', '--list', 'work-*').split())}")
        rel = rel or f"src/f{len(list((self.ws / 'src').glob('*'))) if (self.ws / 'src').is_dir() else 0}.py"
        self.write(rel, text)
        if rel.endswith(".py") and not rel.startswith("tests/"):  # code needs fail->pass evidence (RFC v6 §3.6)
            stem = rel[:-3].replace("/", "_")
            self.write(f"tests/test_work_{stem}.py", "import os, unittest\n\nclass W(unittest.TestCase):\n"
                       f"    def test_{stem}(self):\n        self.assertTrue(os.path.exists({rel!r}))\n")
        self.git("add", "-A")
        self.git("commit", "-qm", f"work on {rel}")

    def conflicting_submit(self, tid, summary):
        """Submit work whose landing conflicts with a commit made on main meanwhile: SUBMITTED, not landed."""
        self.work()
        self.write("NOTES.md", "the task's notes\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "notes")
        branch = self.git("branch", "--show-current")
        self.git("switch", "-q", "main")
        self.write("NOTES.md", "the owner's notes\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "the owner's notes")
        self.git("switch", "-q", branch)
        proc = self.k("submit", tid, "--summary", summary)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("not landed", proc.stderr)
        return proc

    def resolve(self):
        """Merge main into the task branch, keeping the task's side."""
        self.git("merge", "-q", "-X", "ours", "--no-edit", "main")

    def events(self, tid):
        """[(kind, data)] of a task, oldest first."""
        b = Board(self.ws)
        try:
            return [(e["kind"], e["data"]) for e in b.events(tid)]
        finally:
            b.db.close()


class TestLifecycle(BoardBase):
    def test_create_claim_submit_lands_and_is_done(self):
        self.ok("task", "create", "t1", "Add a thing", "--priority", "Q1", "--type", "bugfix",
                "--files", "app.py,tests/", "--criteria", "it works;it is tested")
        self.assertEqual(self.task("t1")[0], "PENDING")
        out = self.ok("claim", "t1")
        self.assertIn("[ ] it works", out)
        self.assertIn("risk tier T1 from its scope", out)
        self.work("app.py")
        out = self.ok("submit", "t1", "--summary", "done")
        self.assertIn("landed t1 on main", out)
        self.assertIn("tier T1: claim: default", out)
        status, payload = self.task("t1")
        self.assertEqual(status, "LANDED")
        self.assertTrue(payload["last_result"]["verification"]["passed"])
        self.assertEqual(payload["landings"][0]["branch"], "main")
        self.assertNotEqual(payload["landings"][0]["merge"], payload["landings"][0]["commit"])  # a merge
        self.assertIn(payload["audit"]["sampled"], (True, False))
        self.assertEqual(payload["audit"]["rate"], 0.1)  # risk.audit_rate x 1: tier T1
        self.assertEqual((payload["tier"], payload["audit"]["tier"]), ("T1", "T1"))
        self.assertIn("LANDED: 1", self.ok("status"))
        kinds = [k for k, _ in self.events("t1")]
        # the landing writes down what it is about to land before it moves the branch (TASK_LANDING_INTENT)
        self.assertEqual(kinds, ["TASK_CREATED", "TASK_CLAIMED", "TASK_SUBMITTED", "TASK_LANDING_INTENT",
                                 "TASK_LANDED"])
        self.assertTrue(self.events("t1")[-1][1]["done"])

    def test_submit_refuses_a_red_tree(self):
        self.create("t1")
        self.ok("claim", "t1")
        self.work("tests/test_x.py", FAILING)
        proc = self.k("submit", "t1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("verification failed", proc.stderr)
        self.assertEqual(self.task("t1")[0], "CLAIMED")
        self.work("tests/test_x.py", PASSING)
        proc = self.k("submit", "t1")  # the fix undid the only change: nothing to land
        self.assertEqual(proc.returncode, 1)
        self.assertIn("its commits cancel out", proc.stderr)
        self.work()
        self.ok("submit", "t1")
        self.assertEqual(self.task("t1")[0], "LANDED")

    def test_dependencies_must_land_and_one_claim_at_a_time(self):
        self.create("a")
        self.create("b", "--depends-on", "a")
        self.create("c")
        proc = self.k("claim", "b")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not landed: a (PENDING)", proc.stderr)
        self.ok("claim", "a")
        self.assertIn("already has a claimed", self.k("claim", "c").stderr)
        self.work()
        self.ok("submit", "a")
        self.ok("claim", "b")  # a is LANDED now

    def test_a_task_without_criteria_or_scope_is_a_draft_until_ready(self):
        self.assertIn("as a DRAFT", self.ok("task", "create", "t1", "x"))
        self.assertEqual(self.task("t1")[0], "DRAFT")
        self.assertIn("is a DRAFT: it needs acceptance criteria and scope", self.k("claim", "t1").stderr)
        self.assertIn("has no acceptance criteria and no scope", self.k("task", "ready", "t1").stderr)
        out = self.ok("task", "edit", "t1", "--criteria", "c", "--files", "src/")
        self.assertIn("`khoros task ready t1` makes it PENDING", out)
        self.assertEqual(self.task("t1")[0], "DRAFT")  # edit never accepts a draft; ready does
        self.ok("task", "ready", "t1")
        self.assertEqual(self.task("t1")[0], "PENDING")
        self.assertIn("not DRAFT", self.k("task", "ready", "t1").stderr)
        self.assertIn("status: 'PENDING' -> 'DRAFT'", self.ok("task", "edit", "t1", "--criteria", ""))
        self.assertEqual(self.task("t1")[0], "DRAFT")
        self.assertEqual([k for k, _ in self.events("t1")],
                         ["TASK_CREATED", "TASK_EDITED", "TASK_READY", "TASK_EDITED"])

    def test_a_pending_task_without_criteria_cannot_be_claimed(self):  # e.g. kept PENDING by an old board
        self.create("t1")
        b = Board(self.ws)
        try:
            b.db.execute("UPDATE task SET criteria_json = '[]' WHERE id = 't1'")
        finally:
            b.db.close()
        self.assertIn("a worker claims defined work only", self.k("claim", "t1").stderr)

    def test_a_landing_intent_for_a_commit_resubmitted_since_is_refused(self):
        # the landing verified c1; a resubmit (c2) lands on the board before the landing writes its intent
        b = Board(self.ws)
        try:
            b.create("t9", "title t9", criteria=["works"], files=["src/"])
            b.ready("t9") if b.get("t9")["status"] == "DRAFT" else None
            b.claim("t9", "w")
            b.submit("t9", "first", {"passed": True, "commit": "c1" * 20})
            b.submit("t9", "second", {"passed": True, "commit": "c2" * 20})
            with self.assertRaises(board_module.BoardError) as got:
                b.intend_landing("t9", {"commit": "c1" * 20, "merge": "m" * 40, "onto": "o" * 40, "branch": "main",
                                        "verification": {"passed": True}})
            self.assertIn("resubmitted", str(got.exception))
            self.assertIsNone(b.get("t9")["payload"].get("landing_intent"))
            b.intend_landing("t9", {"commit": "c2" * 20, "merge": "m" * 40, "onto": "o" * 40, "branch": "main",
                                    "verification": {"passed": True}})
            self.assertEqual(b.get("t9")["payload"]["landing_intent"]["commit"], "c2" * 20)
        finally:
            b.db.close()

    def test_a_failed_landing_stays_submitted_and_a_resubmit_lands(self):
        self.create("t1")
        self.ok("claim", "t1")
        proc = self.k("submit", "t1", "--summary", "nothing")  # nothing committed since the claim
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no_change", proc.stderr)  # the gate refuses it: the task is not changed
        self.assertEqual(self.task("t1")[0], "CLAIMED")
        proc = self.conflicting_submit("t1", "first")
        self.assertIn("submitted, but not landed", proc.stderr)
        status, payload = self.task("t1")
        self.assertEqual(status, "SUBMITTED")
        self.assertIn("conflict", payload["land_failure"]["reason"])
        self.assertIn("not landed", self.ok("task", "show", "t1"))
        self.resolve()
        out = self.ok("submit", "t1", "--summary", "second")
        self.assertIn("resubmitted t1", out)
        status, payload = self.task("t1")
        self.assertEqual(status, "LANDED")
        self.assertEqual([r["summary"] for r in payload["previous_results"]], ["first"])
        self.assertIsNone(payload["land_failure"])
        kinds = [e for e, _ in self.events("t1")]
        self.assertEqual(kinds, ["TASK_CREATED", "TASK_CLAIMED", "TASK_SUBMITTED", "TASK_LAND_FAILED",
                                 "TASK_RESUBMITTED", "TASK_LANDING_INTENT", "TASK_LANDED"])

    def test_submit_refuses_pending_and_landed(self):
        self.create("t1")
        self.assertIn("not CLAIMED or SUBMITTED", self.k("submit", "t1").stderr)
        self.ok("claim", "t1")
        self.work()
        self.ok("submit", "t1")
        self.assertIn("is LANDED", self.k("submit", "t1").stderr)

    def test_submit_has_no_skip_verify(self):  # landing always verifies
        self.create("t1")
        self.ok("claim", "t1")
        self.work()
        self.assertEqual(self.k("submit", "t1", "--skip-verify").returncode, 2)
        self.assertEqual(self.task("t1")[0], "CLAIMED")

    def test_a_red_submitted_commit_is_refused_from_any_checkout(self):
        self.create("t1")
        self.ok("claim", "t1")
        self.work("tests/test_x.py", FAILING)  # red, and the checkout's own config does not run the tests
        self.write(".harness/config.yaml", "verify:\n  gate: on\n  test_command: \"true\"\n")  # not committed
        proc = self.k("submit", "t1")
        self.assertEqual(proc.returncode, 1)
        # stage 1 judges the commit, in a temporary worktree, by main's config: refused before it is submitted
        self.assertIn("verification failed on the task's commit", proc.stderr)
        self.assertEqual(self.task("t1")[0], "CLAIMED")
        self.assertEqual(self.git("show", "main:tests/test_x.py"), PASSING.strip())
        self.git("switch", "-q", "main")  # from another checkout: nothing was submitted, nothing can land
        self.git("checkout", "-q", ".harness/config.yaml")
        self.assertEqual(self.k("land", "t1").returncode, 1)
        self.assertEqual(self.task("t1")[0], "CLAIMED")

    def test_a_red_commit_on_main_judged_by_a_weakened_checkout_config_is_not_landed(self):
        self.create("t1")
        self.ok("claim", "t1")
        self.write("tests/test_x.py", FAILING)
        self.git("commit", "-qam", "t1: red test")  # on main, in the main checkout
        self.write(".harness/config.yaml", "verify:\n  gate: on\n  test_command: \"true\"\n")  # not committed
        proc = self.k("submit", "t1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("verification failed on the task's commit", proc.stderr)  # judged by main's committed config
        self.assertEqual(self.task("t1")[0], "CLAIMED")

    def test_from_a_checkout_without_it_the_submitted_commit_is_verified(self):
        self.create("t1")
        self.ok("claim", "t1")
        wt = Path(self.tmp.name + "-t1")
        self.git("worktree", "add", "-q", "-b", "t1", str(wt), "main")
        (wt / "src").mkdir()
        (wt / "src" / "a.py").write_text("a = 1\n")
        (wt / "tests" / "test_a.py").write_text("import os, unittest\n\nclass A(unittest.TestCase):\n"
                                                "    def test_a(self):\n        self.assertTrue(os.path.exists('src/a.py'))\n")
        subprocess.run(["git", "add", "-A"], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-qm", "t1"], cwd=str(wt), check=True)
        self.write("tests/test_y.py", FAILING)  # the main checkout is red (an untracked file), the task is green
        env = {k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"}
        proc = subprocess.run([sys.executable, str(KHOROS), *_isolated_state.with_result(["submit", "t1"])], cwd=str(wt), capture_output=True,
                              text=True, timeout=120, env=env)
        self.git("worktree", "remove", "--force", str(wt))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status, payload = self.task("t1")
        self.assertEqual(status, "LANDED")
        self.assertEqual(payload["landings"][0]["verification"]["commit"], payload["landings"][0]["merge"])
        self.assertEqual(self.git("rev-parse", "main"), payload["landings"][0]["merge"])

    def test_resubmit_still_refuses_a_red_tree(self):
        self.create("t1")
        self.ok("claim", "t1")
        self.conflicting_submit("t1", "first")  # its landing failed
        self.assertEqual(self.task("t1")[0], "SUBMITTED")
        self.resolve()
        self.work("tests/test_x.py", FAILING)
        proc = self.k("submit", "t1", "--summary", "second")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("verification failed", proc.stderr)
        status, payload = self.task("t1")
        self.assertEqual(status, "SUBMITTED")
        self.assertEqual(payload["last_result"]["summary"], "first")

    def test_release_keeps_the_reason(self):
        self.create("t1")
        self.ok("claim", "t1")
        self.assertIn("(scope misses the DB file)", self.ok("task", "release", "t1", "--note", "scope misses the DB file"))
        status, payload = self.task("t1")
        self.assertEqual(status, "PENDING")
        self.assertEqual(payload["release_notes"][0]["text"], "scope misses the DB file")
        self.assertEqual(self.events("t1")[-1], ("TASK_RELEASED", {"note": "scope misses the DB file"}))
        self.assertIn("scope misses the DB file", self.ok("task", "show", "t1"))
        self.ok("claim", "t1")  # still claimable after a release with a note

    def test_scope_drift_is_shown(self):
        self.ok("task", "create", "t1", "x", "--files", "app.py", "--criteria", "c")
        self.ok("claim", "t1")
        self.write("other.py", "x = 1\n")
        self.git("add", "-A")
        self.assertIn("changed outside the declared scope: other.py", self.ok("task", "show", "t1"))

    def test_approval_commands_are_gone(self):
        for args in (["approve", "t1"], ["reject", "t1", "--feedback", "x"], ["promote"]):
            self.assertEqual(self.k(*args).returncode, 2, args)  # argparse: no such command


class TestDrop(BoardBase):
    def test_a_pending_task_is_dropped_with_its_reason_and_hidden(self):
        self.create("old")
        self.create("new")
        out = self.ok("task", "drop", "old", "--reason", "re-scoped", "--replaced-by", "new")
        self.assertIn("dropped old, replaced by new", out)
        status, payload = self.task("old")
        self.assertEqual(status, "DROPPED")
        self.assertEqual((payload["dropped"]["reason"], payload["dropped"]["replaced_by"]), ("re-scoped", "new"))
        self.assertEqual(self.events("old")[-1][0], "TASK_DROPPED")
        board = self.ok("status")
        self.assertIn("DROPPED: 1", board)
        self.assertNotIn("title old", board)
        self.assertIn("dropped by tester: re-scoped (replaced by new)", self.ok("task", "show", "old"))
        self.assertEqual(self.k("claim", "old").returncode, 1)

    def test_only_a_pending_or_draft_task_with_a_reason_and_a_real_replacement(self):
        self.create("t1")
        self.assertEqual(self.k("task", "drop", "t1").returncode, 2)  # --reason is required
        self.assertIn("say why", self.k("task", "drop", "t1", "--reason", " ").stderr)
        self.assertIn("no task 'nope'", self.k("task", "drop", "t1", "--reason", "r", "--replaced-by", "nope").stderr)
        self.assertIn("cannot replace itself", self.k("task", "drop", "t1", "--reason", "r", "--replaced-by", "t1").stderr)
        self.ok("claim", "t1")
        self.assertIn("release a claimed task first", self.k("task", "drop", "t1", "--reason", "r").stderr)
        self.work()
        self.ok("submit", "t1")
        self.assertIn("is LANDED", self.k("task", "drop", "t1", "--reason", "r").stderr)
        self.ok("task", "create", "d1", "a draft")
        self.ok("task", "drop", "d1", "--reason", "not needed")

    def test_dependents_stay_blocked_and_say_why(self):
        self.create("a")
        self.create("b", "--depends-on", "a")
        self.assertIn("still depending on it: b", self.ok("task", "drop", "a", "--reason", "not needed"))
        proc = self.k("claim", "b")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("depends on dropped task(s): a", proc.stderr)
        self.ok("task", "drop", "b", "--reason", "its dependency was dropped")  # a blocked task can be dropped

    def test_restore_undoes_a_drop(self):
        self.create("t1")
        self.ok("task", "drop", "t1", "--reason", "by mistake")
        self.assertIn("restored t1: back to PENDING", self.ok("task", "restore", "t1"))
        status, payload = self.task("t1")
        self.assertEqual(status, "PENDING")
        self.assertIsNone(payload["dropped"])
        self.assertEqual(payload["drop_history"][0]["reason"], "by mistake")
        self.assertIn("not one of DROPPED, REVERTED, BLOCKED", self.k("task", "restore", "t1").stderr)
        self.ok("claim", "t1")


class TestCompatibilityAndSafety(BoardBase):
    init_board = False  # the boards here are built by hand
    def v5_board(self, claimed=False, more=()):
        """A board as Khoros 5.2 wrote it, with a Khoros 3 leftover table. more: (id, status, payload) rows."""
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        for ddl in V5_SCHEMA:
            db.execute(ddl)
        db.execute("CREATE TABLE governor_usage (id INTEGER)")
        db.execute("INSERT INTO governor_usage VALUES (1)")
        payload = {"priority": "Q0", "task_type": "ops", "depends_on": [], "scope_files": ["a.py"],
                   "acceptance_criteria": ["criterion"], "spec_path": "SPEC.md",
                   "landings": [{"commit": "abc", "onto": "def", "reverted": "fed"}]}
        db.execute("INSERT INTO tasks VALUES ('task-046', 'Old task', ?, ?, 3, NULL, ?, 1, 2, 'ops', '[]')",
                   ("w1" if claimed else None, "CLAIMED" if claimed else "PENDING", json.dumps(payload)))
        db.execute("INSERT INTO tasks VALUES ('task-012', 'v3 task', NULL, 'COMPLETED', 0, NULL, ?, 1, 1, "
                   "'bugfix', '[\"task-046\"]')", (json.dumps({"priority": "Q1"}),))
        for tid, status, p in more:
            db.execute("INSERT INTO tasks VALUES (?, ?, NULL, ?, 0, NULL, ?, 3, 3, 'feature', '[]')",
                       (tid, f"title {tid}", status, json.dumps(p)))
        db.execute("INSERT INTO events (timestamp, trace_id, sender, recipient, event_type, severity, payload_json) "
                   "VALUES ('2026-12-01T10:00:00', 'tr1', 'khoros', 'task-046', 'TASK_CREATED', 'INFO', '{}')")
        db.commit()
        db.close()

    def test_a_khoros_5_board_is_refused_until_migrated(self):
        self.v5_board()
        proc = self.k("status")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("khoros migrate", proc.stderr)

    def test_migrate_keeps_every_task_and_event_and_a_backup(self):
        self.v5_board()
        out = self.ok("migrate")
        self.assertIn("migrated 2 task(s) and 1 event(s) from the v5 to the v8 schema", out)
        self.assertIn("1  COMPLETED -> LANDED", out)
        self.assertIn("1  PENDING -> PENDING", out)
        self.assertIn("dropped unused Khoros 3 tables: governor_usage", out)
        backups = list((self.ws / ".harness").glob("blackboard.v5-*.db"))
        self.assertEqual(len(backups), 1)
        old = sqlite3.connect(str(backups[0]))
        self.assertEqual(old.execute("SELECT COUNT(*) FROM governor_usage").fetchone()[0], 1)
        old.close()
        rec = json.loads(self.ok("task", "show", "task-046", "--json"))
        self.assertEqual((rec["title"], rec["type"], rec["priority"], rec["spec_path"], rec["scope_files"]),
                         ("Old task", "ops", "Q0", "SPEC.md", ["a.py"]))
        self.assertEqual(rec["landings"][0]["onto"], "def")
        v3 = json.loads(self.ok("task", "show", "task-012", "--json"))
        self.assertEqual((v3["type"], v3["depends_on"], v3["status"]), ("bugfix", ["task-046"], "LANDED"))
        self.assertEqual(v3["payload"]["migration"]["note"], "approved in Khoros 5")
        self.assertEqual(self.events("task-046"), [("TASK_CREATED", {})])
        self.assertEqual([k for k, _ in self.events("task-012")], ["TASK_MIGRATED"])
        self.ok("claim", "task-046")  # the board works afterwards
        self.assertIn("a v8 board already", self.ok("migrate"))

    def test_migration_refusals_are_judged_inside_its_write_transaction(self):
        self.v5_board()
        path = self.ws / ".harness" / "blackboard.db"
        seen = []

        def check():
            other = sqlite3.connect(str(path), timeout=0)
            try:
                other.execute("UPDATE tasks SET status = 'CLAIMED' WHERE id = 'task-046'")  # a claim in between
                other.commit()
                seen.append("written")
            except sqlite3.OperationalError as e:
                seen.append(str(e))
            finally:
                other.close()
            raise board_module.BoardError("refused")

        with self.assertRaises(board_module.BoardError):
            board_module.migrate_board(path, self.ws / "backup.db", lambda sha: False, check)
        self.assertEqual(seen, ["database is locked"])
        db = sqlite3.connect(str(path))
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)  # nothing changed
        db.close()

    def test_every_khoros_5_state_maps_as_the_rfc_table_says(self):
        sub = {"last_result": {"verification": {"commit": "c1"}}}
        self.v5_board(more=[
            ("p-bare", "PENDING", {}),  # no criteria, no scope: DRAFT
            ("c-1", "CLAIMED", {"acceptance_criteria": ["c"], "scope_files": ["s"]}),
            ("rr-landed", "REVIEW_REQUESTED", {**sub, "landings": [{"commit": "c1", "merge": "m1", "reverted": None}]}),
            ("rr-failed", "REVIEW_REQUESTED", {**sub, "land_failure": {"reason": "conflicts in a.py"},
                                                "acceptance_criteria": ["c"], "scope_files": ["s"]}),
            ("vetoed", "CLAIMED", {"vetoed_approval": {"by": "khoros auto-approve"}}),
            ("failed", "FAILED", {"reason": "gave up"}),
            ("gone", "DROPPED", {"dropped": {"reason": "r"}}),
        ])
        out = self.ok("migrate", "--force")  # c-1 is claimed
        for line in ("1  PENDING -> DRAFT", "1  CLAIMED -> PENDING", "1  CLAIMED -> REVERTED", "1  FAILED -> BLOCKED", "1  DROPPED -> DROPPED"):
            self.assertIn(line, out)
        self.assertIn("1  REVIEW_REQUESTED -> SUBMITTED", out)  # m1 is not on main (no such commit): not LANDED
        self.assertIn("1  REVIEW_REQUESTED -> PENDING", out)  # never landed: released, the failure as a note (§6)
        state = lambda t: json.loads(self.ok("task", "show", t, "--json"))  # noqa: E731
        c1 = state("c-1")
        self.assertEqual((c1["status"], c1["owner"]), ("PENDING", None))
        self.assertEqual(c1["payload"]["release_notes"][-1]["text"], "released by migration")
        rr = state("rr-failed")
        self.assertEqual((rr["status"], rr["owner"]), ("PENDING", None))
        self.assertIn("conflicts in a.py", rr["payload"]["migration"]["note"])
        self.assertIn("conflicts in a.py", rr["payload"]["release_notes"][-1]["text"])
        self.assertIn("not on main yet", state("rr-landed")["payload"]["migration"]["note"])
        self.assertIn("gave up", state("failed")["payload"]["migration"]["note"])
        self.assertEqual(state("vetoed")["status"], "REVERTED")
        self.ok("task", "restore", "failed")  # BLOCKED reopens like REVERTED and DROPPED: a DRAFT without criteria
        self.assertEqual(state("failed")["status"], "DRAFT")

    def test_a_v6_board_is_migrated_to_v7(self):
        b = Board(self.ws)  # make a v7 board, then turn it back into the v6 shape with a Khoros 5 state
        b.db.close()
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        now = 1.0
        db.execute("INSERT INTO task (id, title, status, created_at, updated_at, data_json) VALUES "
                   "('t-1', 'x', 'COMPLETED', ?, ?, '{}')", (now, now))
        db.execute("INSERT INTO event (ts, task_id, kind, data_json) VALUES ('2026-12-01T10:00:00', 't-1', "
                   "'TASK_APPROVED', '{}')")
        db.execute("PRAGMA user_version = 6")
        db.commit()
        db.close()
        self.assertIn("schema 6", self.k("status").stderr)
        self.assertIn("v6 schema: run `khoros migrate`", self.k("doctor").stdout)
        out = self.ok("migrate")
        self.assertIn("from the v6 to the v8 schema", out)
        self.assertEqual(len(list((self.ws / ".harness").glob("blackboard.v6-*.db"))), 1)
        self.assertEqual(self.task("t-1")[0], "LANDED")
        self.assertEqual([k for k, _ in self.events("t-1")], ["TASK_APPROVED", "TASK_MIGRATED"])
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))  # with the run engine's tables (v8)
        self.assertTrue({"run", "lease", "heartbeat"} <= {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")})
        db.close()

    def test_khoros_5_and_raw_sql_fail_on_a_migrated_board(self):
        self.v5_board()
        self.ok("migrate")
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        for ddl in V5_SCHEMA:
            db.execute(ddl)  # what Khoros 5.2 runs first: a no-op now, not an empty new board
        for sql in ("SELECT * FROM tasks ORDER BY created_at, id", "SELECT status FROM tasks WHERE id = 'task-046'",
                    "INSERT INTO events (timestamp, trace_id, sender, recipient, event_type, severity, payload_json) "
                    "VALUES ('t', 't', 's', 'r', 'e', 'INFO', '{}')"):
            with self.assertRaisesRegex(sqlite3.OperationalError, board_module.V6_TRAP):
                db.execute(sql)
        db.close()

    def test_dry_run_and_claimed_tasks_leave_the_board_as_it_was(self):
        self.v5_board(claimed=True)
        before = (self.ws / ".harness" / "blackboard.db").read_bytes()
        out = self.ok("migrate", "--dry-run")
        self.assertIn("would migrate 2 task(s)", out)
        self.assertIn("without --force it would refuse: 1 task(s) CLAIMED", out)
        proc = self.k("migrate")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("1 task(s) CLAIMED (task-046)", proc.stderr)
        self.assertEqual((self.ws / ".harness" / "blackboard.db").read_bytes(), before)
        self.assertEqual(list((self.ws / ".harness").glob("blackboard.v5-*.db")), [])
        self.assertIn("migrated", self.ok("migrate", "--force"))
        rec = json.loads(self.ok("task", "show", "task-046", "--json"))
        self.assertEqual((rec["status"], rec["owner"]), ("PENDING", None))

    def test_a_mismatch_found_by_the_check_rolls_everything_back(self):
        self.v5_board()
        path = self.ws / ".harness" / "blackboard.db"
        original = board_module.task_payload
        board_module.task_payload = lambda row: {**original(row), "landings": []}  # a lossy conversion
        try:
            with self.assertRaisesRegex(board_module.BoardError, "migration check failed.*task-046.payload.landings"):
                board_module.migrate_board(path, self.ws / "backup.db", lambda sha: False)
        finally:
            board_module.task_payload = original
        db = sqlite3.connect(str(path))
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM governor_usage").fetchone()[0], 1)
        db.close()

    def test_a_state_mapped_wrong_is_caught_by_the_read_back(self):
        self.v5_board()
        path = self.ws / ".harness" / "blackboard.db"
        original_check = board_module._check_v7  # the table says PENDING; what was written is LANDED
        board_module._check_v7 = lambda db, before, expected, *a: original_check(
            db, before, {**expected, "task-012": ("PENDING", {})}, *a)
        try:
            with self.assertRaisesRegex(board_module.BoardError, "task-012: LANDED instead of PENDING"):
                board_module.migrate_board(path, self.ws / "backup.db", lambda sha: False)
        finally:
            board_module._check_v7 = original_check
        db = sqlite3.connect(str(path))
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
        db.close()

    def test_refuses_outside_a_project(self):
        (self.ws / ".harness" / "config.yaml").unlink()
        (self.ws / ".harness").rmdir()
        proc = self.k("status")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("khoros init", proc.stderr)
        self.assertFalse((ROOT / ".harness" / "blackboard.db").exists())  # never the Khoros checkout's own


class TestReadingMakesNoBoard(BoardBase):
    """`khoros status` in a checkout without a board left an empty .harness/blackboard.db there (2026-12-19), and what
    reads "is there a board?" answered yes from then on."""
    init_board = False
    READS = (("status",), ("status", "--json"), ("task", "list"), ("task", "list", "--json"), ("task", "status"),
             ("review",), ("review", "--json"), ("run", "status"), ("run", "status", "--json"), ("run", "stop"),
             ("base",), ("advice", "list"), ("prototype", "list"), ("stats",), ("doctor",),
             ("ledger", "replay", "--since", "2026-12-01"))

    def listing(self):
        return sorted(p.name for p in (self.ws / ".harness").iterdir())

    def test_a_reading_command_says_there_is_none_and_leaves_the_project_as_it_was(self):
        for args in self.READS:
            proc = self.k(*args)
            self.assertEqual(proc.returncode, 0, (args, proc.stdout, proc.stderr))
            self.assertEqual(self.listing(), ["config.yaml"], args)
            if args[0] not in ("stats", "doctor"):  # (these say it in their own words, or need no board)
                self.assertIn("no task board", proc.stderr, args)
            if "--json" in args:
                json.loads(proc.stdout)  # the contract holds: an empty board
        self.assertEqual(json.loads(self.ok("status", "--json"))["tasks"], [])

    def test_a_command_on_a_task_that_cannot_exist_fails_and_makes_no_board(self):
        for args in (("task", "show", "t1"), ("claim", "t1"), ("land", "t1"), ("answer", "t1", "yes"),
                     ("task", "edit", "t1", "--title", "x"), ("task", "drop", "t1", "--reason", "x"),
                     ("base", "set", "main")):  # (not confirmed at a terminal)
            proc = self.k(*args)
            self.assertEqual(proc.returncode, 1, (args, proc.stdout, proc.stderr))
            self.assertNotIn("Traceback", proc.stderr, args)
            self.assertEqual(proc.stderr.count("no task board"), 1, (args, proc.stderr))
            self.assertEqual(self.listing(), ["config.yaml"], args)

    def test_an_empty_file_is_no_board_either(self):
        (self.ws / ".harness" / "blackboard.db").write_bytes(b"")
        self.assertIn("no task board", self.k("status").stderr)
        self.assertEqual((self.ws / ".harness" / "blackboard.db").read_bytes(), b"")

    def test_a_board_that_stands_for_none_refuses_a_write(self):
        bb = Board(self.ws, create=False)
        self.assertEqual((bb.missing, bb.list()), (True, []))
        with self.assertRaisesRegex(BoardError, "no board to write to"):
            bb.create("t1", "x", criteria=["c"], files=["src/"])
        bb.db.close()
        self.assertEqual(self.listing(), ["config.yaml"])

    def test_a_writing_command_still_makes_it(self):
        self.create("t1")
        self.assertIn("blackboard.db", self.listing())
        self.assertNotIn("no task board", self.k("status").stderr)
        self.assertEqual(self.task("t1")[0], "PENDING")


class TestEditAndJson(BoardBase):
    """`khoros task edit` and the `--json` read contract (projects read it instead of the database)."""

    def test_edit_changes_a_pending_task_and_records_what_changed(self):
        self.create("t1")
        self.create("t2")
        out = self.ok("task", "edit", "t2", "--title", "second, renamed", "--depends-on", "t1", "--criteria",
                      "c", "--priority", "Q1")
        self.assertIn("title: 'title t2' -> 'second, renamed'", out)
        rec = json.loads(self.ok("task", "show", "t2", "--json"))
        self.assertEqual((rec["title"], rec["depends_on"], rec["acceptance_criteria"], rec["priority"]),
                         ("second, renamed", ["t1"], ["c"], "Q1"))
        self.assertIn("nothing changed", self.ok("task", "edit", "t2", "--priority", "Q1"))
        kinds = [k for k, _ in self.events("t2")]
        self.assertEqual(kinds.count("TASK_EDITED"), 1)

    def test_edit_refuses_claimed_tasks_unknown_dependencies_and_cycles(self):
        self.create("t1")
        self.create("t2", "--depends-on", "t1")
        self.assertIn("dependency cycle: t1 -> t2 -> t1", self.k("task", "edit", "t1", "--depends-on", "t2").stderr)
        self.assertIn("no task 'nope'", self.k("task", "edit", "t1", "--depends-on", "nope").stderr)
        self.ok("claim", "t1")
        proc = self.k("task", "edit", "t1", "--title", "x")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not PENDING or DRAFT", proc.stderr)

    def test_json_contract_lists_every_task_with_stable_fields(self):
        self.ok("task", "create", "t1", "first", "--files", "src/a.py", "--type", "bugfix", "--criteria", "c")
        self.ok("claim", "t1")
        self.work("src/a.py")
        self.ok("submit", "t1", "--summary", "fixed it")
        self.ok("task", "create", "t2", "second")
        self.ok("task", "drop", "t2", "--reason", "not needed")
        data = json.loads(self.ok("status", "--json"))
        self.assertEqual(data["khoros_json"], 2)
        by_id = {t["id"]: t for t in data["tasks"]}
        self.assertEqual(set(by_id), {"t1", "t2"})  # dropped tasks are listed too
        t1 = by_id["t1"]
        self.assertEqual((t1["status"], t1["type"], t1["scope_files"]), ("LANDED", "bugfix", ["src/a.py"]))
        self.assertEqual(t1["submitted"]["summary"], "fixed it")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(t1["submitted"]["commit"], head)
        self.assertEqual((t1["landed"]["commit"], t1["landed"]["branch"]), (head, "main"))
        self.assertEqual((t1["owner_wait"], t1["land_failure"], t1["reverted"], t1["defects"]), (None, None, None, []))
        self.assertIn("sampled", t1["audit"])
        self.assertNotIn("approval", t1)
        self.assertEqual(by_id["t2"]["dropped"]["reason"], "not needed")
        self.assertEqual(json.loads(self.ok("task", "list", "--json")), data)


class TestDoctorBoardRow(BoardBase):
    init_board = False
    def test_doctor_says_when_the_board_needs_migrating(self):
        TestCompatibilityAndSafety.v5_board(self)
        self.assertIn("task board: Khoros 5 schema: run `khoros migrate`", self.k("doctor").stdout)
        self.ok("migrate")
        self.assertIn("✓ task board: schema v8", self.k("doctor").stdout)

    def test_doctor_names_approval_settings_that_do_nothing_now(self):
        (self.ws / ".harness" / "config.yaml").write_text(
            'verify:\n  approve_command: "scripts/a.sh"\n  auto_approve: on\n  auto_approve_max_lines: 400\n')
        out = self.k("doctor").stdout
        self.assertIn("✗ approval settings: approve_command, auto_approve, auto_approve_max_lines", out)


if __name__ == "__main__":
    unittest.main()
