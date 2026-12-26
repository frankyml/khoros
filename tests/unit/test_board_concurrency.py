"""Board writes from parallel processes: no lost updates, an event commits with its state change, WAL mode.

5.2.0 read the task, then wrote the whole payload back in a separate step: a writer that committed in between was
silently overwritten."""
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))

from board import Board, BoardError  # noqa: E402


class TestBoardConcurrency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / ".harness").mkdir()
        self.board = Board(self.root)
        self.board.create("t1", "a task", files=["src/"], criteria=["it works"])

    def tearDown(self):
        self.board.db.close()
        self.tmp.cleanup()

    def raw(self):
        return sqlite3.connect(str(self.board.path), timeout=30, isolation_level=None)

    def test_a_writer_waits_for_another_and_keeps_its_change(self):
        other = self.raw()
        other.execute("BEGIN IMMEDIATE")
        other.execute("""UPDATE task SET data_json = json_set(data_json, '$.from_other', 1) WHERE id = 't1'""")
        errors = []

        def second_writer():
            try:
                b = Board(self.root)
                b.edit("t1", priority="Q1")  # a read-modify-write of the whole record
                b.db.close()
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        t = threading.Thread(target=second_writer)
        t.start()
        time.sleep(0.5)  # the second writer is now waiting on the lock (or, before the fix, holds a stale read)
        other.execute("COMMIT")
        other.close()
        t.join(30)
        self.assertEqual(errors, [])
        payload = self.board.get("t1")["payload"]
        self.assertEqual(payload.get("from_other"), 1, "the first writer's change was overwritten")
        self.assertEqual(payload["priority"], "Q1")

    def test_a_refused_transition_changes_nothing(self):
        before = self.board.db.execute("SELECT COUNT(*) FROM event").fetchone()[0]
        with self.assertRaises(BoardError):
            self.board.submit("t1", "not claimed", {})
        self.assertEqual(self.board.get("t1")["status"], "PENDING")
        self.assertEqual(self.board.db.execute("SELECT COUNT(*) FROM event").fetchone()[0], before)

    def test_the_event_commits_with_the_state_change(self):
        self.board.claim("t1", "w1")
        other = self.raw()  # another process sees both or neither
        row = other.execute("SELECT status FROM task WHERE id = 't1'").fetchone()
        events = [r[0] for r in other.execute("SELECT kind FROM event WHERE task_id = 't1'")]
        other.close()
        self.assertEqual(row[0], "CLAIMED")
        self.assertIn("TASK_CLAIMED", events)

    def test_a_failure_inside_a_write_rolls_it_back(self):
        self.board.claim("t1", "w1")
        original = self.board._event

        def broken(*args, **kwargs):
            raise RuntimeError("disk full")

        self.board._event = broken
        try:
            with self.assertRaises(RuntimeError):
                self.board.submit("t1", "done", {"commit": "abc"})
        finally:
            self.board._event = original
        self.assertEqual(self.board.get("t1")["status"], "CLAIMED", "state changed without its event")
        self.board.submit("t1", "done", {"commit": "abc"})  # the connection is usable afterwards
        self.assertEqual(self.board.get("t1")["status"], "SUBMITTED")

    def test_two_workers_cannot_both_claim(self):
        results = []

        def claim(worker):
            b = Board(self.root)
            try:
                b.claim("t1", worker)
                results.append(worker)
            except BoardError:
                results.append(None)
            finally:
                b.db.close()

        threads = [threading.Thread(target=claim, args=(f"w{i}",)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(len([r for r in results if r]), 1, results)

    def test_the_board_runs_in_wal_mode(self):
        conn = self.raw()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        self.assertEqual(mode.lower(), "wal")


if __name__ == "__main__":
    unittest.main()
