#!/usr/bin/env python3
"""`khoros stats`: gate events, transcript interventions and your edits between sessions, end to end."""

import json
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
GATE = ROOT / "bin" / "khoros-gate"
KHOROS = ROOT / "bin" / "khoros"
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))

from stats import transcript_metrics  # noqa: E402

PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
FAILING = PASSING.replace("test_ok", "test_bad").replace("assertTrue(True)", "assertTrue(False)")
BIG = "".join(f"def f{i}(x):\n    return x + {i}\n\n" for i in range(20))


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def user(text, **kw):
    return {"type": "user", "timestamp": iso(time.time()), "message": {"role": "user", "content": text}, **kw}


def tool_result(text):
    return {"type": "user", "timestamp": iso(time.time()),
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": text}]}}


def skill(name, ts=None):
    return {"type": "assistant", "timestamp": iso(ts or time.time()),
            "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Skill", "input": {"skill": name}}]}}


class StatsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve() / "repo"
        self.ws.mkdir()
        for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            self.git(*args)
        self.write("README.md", "# t\n")
        self.commit("init")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True, text=True).stdout

    def write(self, rel, text):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)

    def transcript(self, name, entries):
        path = Path(self.tmp.name) / f"{name}.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return str(path)

    def gate(self, sub, session="s1", **payload):
        env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_GATE", "KHOROS_VERIFY_DEPTH")}
        env["KHOROS_PREFETCH"] = "off"
        proc = subprocess.run([sys.executable, str(GATE), sub], cwd=str(self.ws), capture_output=True, text=True,
                              timeout=120, env=env,
                              input=json.dumps({"session_id": session, "cwd": str(self.ws), **payload}))
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    def stats(self):
        proc = subprocess.run([sys.executable, str(KHOROS), "stats", "--json"], cwd=str(self.ws),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)


class TestTranscript(StatsBase):
    def test_counts_your_part_and_ignores_machine_entries(self):
        path = self.transcript("t", [
            user("fix the login bug"),
            user("<command-name>/model</command-name>"),
            user("caveat", isMeta=True),
            user("subagent prompt", isSidechain=True),
            tool_result("ok"),
            tool_result("The user doesn't want to proceed with this tool use."),
            user("[Request interrupted by user]"),
            user("no, keep the old API"),
            skill("code-review"),
            user("<task-notification>done</task-notification>"),
        ])
        m = transcript_metrics(path)
        self.assertEqual((m["prompts"], m["follow_ups"], m["interrupts"], m["denials"], len(m["reviews"])),
                         (2, 1, 1, 1, 1))

    def test_antigravity_transcript(self):
        steps = [
            {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-28T10:00:00Z"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:01:00Z",
             "tool_calls": [{"name": "invoke_subagent", "args": {"Subagents": "[{\"Prompt\": \"evaluate as a persona\"}]"}}]},
            {"step_index": 2, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-28T10:02:00Z"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-28T10:03:00Z",
             "tool_calls": [{"name": "invoke_subagent", "args": {"Subagents": "[{\"Prompt\": \"review git diff abc\"}]"}}]},
        ]
        m = transcript_metrics(self.transcript("agy", steps))
        self.assertEqual((m["prompts"], m["follow_ups"], m["interrupts"], len(m["reviews"])), (2, 1, None, 1))

    def test_questions_you_answered_count(self):
        ask = {"type": "assistant", "timestamp": iso(time.time()), "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "AskUserQuestion", "input": {"questions": [{"question": "a"}, {"question": "b"}]}}]}}
        m = transcript_metrics(self.transcript("q", [user("do the task"), ask, tool_result("User answered: a")]))
        self.assertEqual((m["questions"], m["follow_ups"]), (2, 0))

    def test_missing_transcript_is_none(self):
        self.assertIsNone(transcript_metrics(str(Path(self.tmp.name) / "gone.jsonl")))


class TestStats(StatsBase):
    def test_no_events_explains_itself(self):
        proc = subprocess.run([sys.executable, str(KHOROS), "stats"], cwd=str(self.ws), capture_output=True,
                              text=True, timeout=60)
        self.assertIn("no gate events yet", proc.stdout)

    def test_block_fixed_by_the_agent_and_follow_ups(self):
        path = self.transcript("s1", [user("add a feature"), user("also handle empty input")])
        self.gate("session-start", transcript_path=path)
        self.write("tests/test_x.py", FAILING)
        self.assertEqual(self.gate("stop").get("decision"), "block")
        self.write("tests/test_x.py", PASSING)
        self.gate("stop")
        t = self.stats()["totals"]
        self.assertEqual((t["blocks"], t["resolved"], t["give_ups"], t["follow_ups"]), (1, 1, 0, 1))

    def test_review_request_and_whether_it_ran(self):
        path = self.transcript("s1", [user("build it")])
        self.gate("session-start", transcript_path=path)
        self.write("big.py", BIG)
        self.assertIn("/code-review", self.gate("stop").get("reason", ""))
        t = self.stats()["totals"]
        self.assertEqual((t["review_requests"], t["reviews_run"]), (1, 0))
        Path(path).write_text(Path(path).read_text() + json.dumps(skill("code-review", time.time() + 5)) + "\n")
        self.assertEqual(self.stats()["totals"]["reviews_run"], 1)

    def test_one_review_answers_two_requests_but_counts_once(self):
        path = self.transcript("s1", [user("build it")])
        self.gate("session-start", transcript_path=path)
        self.write("big.py", BIG)
        self.gate("stop")
        self.write("big2.py", BIG)
        self.gate("stop")
        Path(path).write_text(Path(path).read_text() + json.dumps(skill("code-review", time.time() + 5)) + "\n")
        t = self.stats()["totals"]
        self.assertEqual((t["review_requests"], t["reviews_run"]), (2, 1))

    def test_give_up_is_counted(self):
        self.write(".harness/config.yaml", "verify:\n  max_stop_blocks: 1\n")
        self.commit("cfg")
        self.gate("session-start")
        self.write("tests/test_x.py", FAILING)
        self.gate("stop")
        self.write("a.py", "x = 1\n")
        self.gate("stop")
        t = self.stats()["totals"]
        self.assertEqual((t["blocks"], t["give_ups"], t["resolved"]), (1, 1, 0))

    def test_your_edits_between_sessions(self):
        self.gate("session-start", session="s1")
        self.write("app.py", "x = 1\n")
        self.gate("stop", session="s1")
        time.sleep(0.01)
        self.write("app.py", "x = 1\n" + "".join(f"y{i} = {i}\n" for i in range(10)))  # you, between sessions
        self.commit("my edits")
        self.gate("session-start", session="s2")
        rows = self.stats()["sessions"]
        self.assertEqual(rows[0]["edits_after"], 10)
        self.assertEqual(self.stats()["totals"]["gaps_with_your_edits"], 1)

    def test_a_branch_switch_is_not_counted_as_your_edits(self):
        self.gate("session-start", session="s1")
        self.write("app.py", "x = 1\n")
        self.commit("work")
        self.gate("stop", session="s1")
        self.git("checkout", "-q", "--orphan", "other")
        self.git("rm", "-rqf", ".")
        self.write("other.py", "".join(f"z{i} = {i}\n" for i in range(30)))
        self.commit("unrelated")
        self.gate("session-start", session="s2")
        self.assertIsNone(self.stats()["sessions"][0]["edits_after"])


if __name__ == "__main__":
    unittest.main()
