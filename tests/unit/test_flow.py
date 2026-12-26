#!/usr/bin/env python3
"""Flow metrics, stall detection, replay, the dashboard and the owner's SessionStart line (plugin/_harness/flow.py,
dashboard.py), on hand-built ledgers whose numbers are counted by hand in each test."""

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
KHOROS = ROOT / "bin" / "khoros"
GATE = ROOT / "bin" / "khoros-gate"
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))

import flow  # noqa: E402
import ledger  # noqa: E402
from board import Board  # noqa: E402
from verifier import SECTION_DEFAULTS, parse_section, state_dir  # noqa: E402

H = 3600.0
T0 = 1_780_000_000.0  # a fixed moment in the past (2026-05); every event below is an offset from it in hours


def rec(kind, tid, hours, actor="khoros", **attrs):
    r = ledger.record(kind, ts=T0 + hours * H, actor=actor, task_id=tid, attrs=attrs)
    r["t"] = T0 + hours * H
    return r


def history():
    """a: claim 0, submit 2, land 2.5, approve 10       -> cycle 2.5 h, review 8 h, first pass
    b: claim 1, release 1.5, claim 3, submit 4, reject 5, submit 6, land 6.5 -> cycle 3.5 h (from the 2nd claim),
       review 1 h + (now - 6), not first pass
    c: claim 2, no further activity                     -> work in progress
    d: created, dropped at 3
    e: claim 0, submit 1, approve 20 (no landing)        -> cycle 20 h (done = approval)"""
    return [
        rec("task.created", "a", -1), rec("task.created", "b", -1), rec("task.created", "c", -1),
        rec("task.created", "d", -1), rec("task.created", "e", -1),
        rec("task.claimed", "a", 0), rec("task.claimed", "e", 0), rec("task.submitted", "e", 1),
        rec("task.claimed", "b", 1), rec("task.released", "b", 1.5),
        rec("task.submitted", "a", 2), rec("task.claimed", "c", 2), rec("task.landed", "a", 2.5, merge="m1"),
        rec("task.claimed", "b", 3), rec("task.dropped", "d", 3, actor="owner"),
        rec("task.submitted", "b", 4), rec("task.rejected", "b", 5), rec("task.resubmitted", "b", 6),
        rec("task.landed", "b", 6.5, merge="m2"), rec("task.approved", "a", 10, actor="owner"),
        rec("task.approved", "e", 20, actor="khoros auto-approve"),
    ]


class MetricsTest(unittest.TestCase):
    def test_timelines_counted_by_hand(self):
        tl = flow.timelines(history(), as_of=T0 + 30 * H)
        a, b, c, e = tl["a"], tl["b"], tl["c"], tl["e"]
        self.assertEqual((a["cycle"], a["review_wait"], a["first_pass"]), (2.5 * H, 8 * H, True))
        self.assertEqual((b["cycle"], b["first_pass"], b["status"]), (3.5 * H, False, "SUBMITTED"))  # Khoros 5
        self.assertEqual(b["review_wait"], 1 * H + 24 * H)  # 4..5, then 6..30 (still waiting for approval)
        self.assertEqual((c["status"], c["wip"], c["age"]), ("CLAIMED", True, 28 * H))
        self.assertEqual((e["cycle"], e["review_wait"]), (20 * H, 19 * H))
        self.assertEqual(tl["d"]["status"], "DROPPED")
        self.assertEqual(len(a["interventions"]), 1)  # approved by a person
        self.assertEqual(e["interventions"], [])  # approved automatically

    def test_compute_percentiles_throughput_queue_and_pairs(self):
        m = flow.compute(history(), as_of=T0 + 30 * H)
        self.assertEqual(m["done"], 3)
        self.assertEqual(m["cycle_time_h"], {"p50": 3.5, "p85": 20.0, "p95": 20.0})  # nearest rank of 2.5,3.5,20
        self.assertEqual(sum(m["throughput_weekly"].values()), 3)
        self.assertEqual(m["first_pass_yield"], {"first_pass": 2, "done": 3, "rate": 0.667})
        self.assertEqual(m["drops"], {"count": 1, "tasks": ["d"]})
        self.assertEqual(m["review_queue"]["size"], 1)
        self.assertEqual(m["review_queue"]["peak"]["size"], 3)  # e, a and b from 4 h (see the next test)
        self.assertEqual([w["id"] for w in m["wip"]], ["c"])
        self.assertTrue(m["wip"][0]["over_p85"])  # 28 h > p85 of 20 h
        self.assertEqual(m["owner_interventions"]["count"], 3)  # a's approval, b's rejection, d's drop

    def test_queue_peak_counts_by_hand(self):
        # queue: e from 1; a from 2 (2 tasks); b from 4 (3 tasks); a leaves at 10; e at 20
        peak = flow.review_queue(history(), T0 - 2 * H, T0 + 30 * H)
        self.assertEqual((peak["size"], peak["tasks"]), (3, ["a", "b", "e"]))
        self.assertEqual(peak["at"], T0 + 4 * H)

    def test_same_second_events_keep_their_order(self):
        recs = [rec("task.created", "x", 0), rec("task.claimed", "x", 1), rec("task.released", "x", 1)]
        self.assertEqual(flow.timelines(recs, T0 + 2 * H)["x"]["status"], "PENDING")

    def test_a_git_merge_counts_only_when_the_board_never_saw_the_landing(self):
        recs = [rec("task.claimed", "x", 0), rec("git.landed", "x", 1, merge="m"), rec("task.landed", "x", 1.2)]
        self.assertEqual(flow.timelines(recs)["x"]["cycle"], 1.2 * H)
        self.assertEqual(flow.timelines(recs[:2])["x"]["cycle"], 1 * H)

    def test_percentile_is_nearest_rank(self):
        self.assertEqual(flow.percentile(list(range(1, 21)), 85), 17)
        self.assertIsNone(flow.percentile([], 50))

    def test_config_sections(self):
        text = "verify:\n  gate: on\nrun:\n  stall_minutes: 40\nproduct:\n  prototype_dir: design/p\n"
        self.assertEqual(parse_section(text, "run", SECTION_DEFAULTS["run"]), {"stall_minutes": 40, "landing_timeout": 1800,
                                                                             "max_questions": 5, "max_landings": 10,
                                                                             "rate_limit_minutes": 30, "notify": "desktop"})
        self.assertEqual(parse_section("", "run", SECTION_DEFAULTS["run"]), {"stall_minutes": 15,
                                                                               "landing_timeout": 1800, "max_questions": 5,
                                                                           "max_landings": 10, "rate_limit_minutes": 30, "notify": "desktop"})
        self.assertEqual(parse_section(text, "product", SECTION_DEFAULTS["product"]),
                         {"prototype_dir": "design/p", "needs": "", "decisions": "", "personas": "", "advisor": "off",
                          "advise_min_criteria": 3, "max_tasks": 25})


def transcript(path: Path, prompt: str, times, cwd="/repo", branch="main"):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "cwd": cwd, "gitBranch": branch, "timestamp": ledger.iso(times[0]),
              "message": {"role": "user", "content": prompt}}]
    lines += [{"type": "assistant", "cwd": cwd, "gitBranch": branch, "timestamp": ledger.iso(t),
               "message": {"content": [{"type": "text", "text": "working"}]}} for t in times[1:]]
    path.write_text("\n".join(json.dumps(l) for l in lines) + "\n")


class StallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def records(self):
        return [rec("task.created", "task-7", -1), rec("task.created", "task-8", -1),
                rec("task.claimed", "task-7", 0), rec("task.claimed", "task-8", 0)]

    def test_a_worker_idle_past_the_threshold_is_stalled_and_an_active_one_is_not(self):
        # task-7's subagent works until 0.25 h and stops; task-8's keeps writing every 5 min
        transcript(self.dir / "s1" / "subagents" / "agent-1.jsonl", "Implement task-7 (worktree wt-task-7)",
                   [T0 + 60, T0 + 0.25 * H])
        transcript(self.dir / "s1" / "subagents" / "agent-2.jsonl", "Implement task-8",
                   [T0 + 60 + i * 300 for i in range(30)])
        tx = flow.Transcripts([self.dir], ["task-7", "task-8"], full=True)
        recs = self.records()
        tl = flow.timelines(recs, T0 + 0.4 * H)
        self.assertEqual(flow.stalls(tl, recs, tx, T0 + 0.4 * H, 15), [])  # 9 min idle
        at = T0 + 1 * H
        stalled = flow.stalls(flow.timelines(recs, at), recs, tx, at, 15)
        self.assertEqual([s["id"] for s in stalled], ["task-7"])
        self.assertEqual((stalled[0]["idle_min"], stalled[0]["source"]), (45, "transcripts"))

    def test_entries_on_the_task_branch_and_a_worktree_session_count_as_activity(self):
        transcript(self.dir / "main.jsonl", "orchestrate task-7 and task-8", [T0 + 60, T0 + 0.9 * H],
                   branch="task-7")  # the main session, on task-7's branch
        transcript(self.dir / "wt" / "s.jsonl", "go", [T0 + 60, T0 + 0.95 * H], cwd="/x/worktrees/task-8")
        tx = flow.Transcripts([self.dir], ["task-7", "task-8"], full=True)
        recs = self.records()
        at = T0 + 1 * H
        self.assertEqual(flow.stalls(flow.timelines(recs, at), recs, tx, at, 15), [])
        self.assertEqual(tx.files, {"task-8": [str(self.dir / "wt" / "s.jsonl")]})  # main is no worker

    def test_a_prompt_naming_two_tasks_equally_is_not_attributed(self):
        transcript(self.dir / "s" / "subagents" / "a.jsonl", "task-7 and task-8", [T0, T0 + 1])
        self.assertEqual(flow.Transcripts([self.dir], ["task-7", "task-8"], full=True).files, {})

    def test_without_transcripts_the_board_is_the_only_activity(self):
        recs = self.records()
        at = T0 + 0.5 * H
        stalled = flow.stalls(flow.timelines(recs, at), recs, None, at, 15)
        self.assertEqual({s["id"] for s in stalled}, {"task-7", "task-8"})
        self.assertTrue(stalled[0]["source"].startswith("board only"))

    def test_live_mode_uses_the_files_modification_time(self):
        now = time.time()
        recs = [rec("task.claimed", "task-7", 0)]
        recs[0]["t"] = now - 2 * H
        p = self.dir / "s" / "subagents" / "a.jsonl"
        transcript(p, "Implement task-7", [now - 2 * H, now - 1.5 * H])
        os.utime(p, (now - 60, now - 60))  # still being written (a long tool call writes no entry)
        stalled, _ = flow.live_stalls(self.dir, recs, 15, dirs=[self.dir])
        self.assertEqual(stalled, [])
        os.utime(p, (now - H, now - H))
        stalled, _ = flow.live_stalls(self.dir, recs, 15, dirs=[self.dir])
        self.assertEqual([(s["id"], s["idle_min"]) for s in stalled], [("task-7", 60)])

    def test_replay_reports_the_episode_and_the_queue_peak(self):
        transcript(self.dir / "s" / "subagents" / "a.jsonl", "Implement task-7",
                   [T0 + 60 + i * 300 for i in range(7)])  # active every 5 min until 31 min, then silent
        transcript(self.dir / "s" / "subagents" / "b.jsonl", "Implement task-8",
                   [T0 + 60 + i * 300 for i in range(40)])
        recs = self.records() + [rec("task.submitted", "task-8", 3), rec("task.claimed", "task-7", 6),
                                 rec("task.submitted", "task-7", 6.2)]
        tx = flow.Transcripts([self.dir], ["task-7", "task-8"], full=True)
        out = flow.replay(recs, T0, T0 + 8 * H, 5, 15, tx)
        self.assertEqual([(s["id"], s["first_alert"], s["max_idle_h"]) for s in out["stalls"]],
                         [("task-7", flow._local(T0 + 50 * 60), 5.4)])  # first check 15 min after 31 min;
        # last alert at 5 h 55 min (idle 5 h 24 min), cleared by the claim event at 6 h
        self.assertEqual(out["review_queue_peak"]["size"], 2)
        self.assertEqual(out["longest_review_wait"]["id"], "task-8")


class OwnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve() / "proj"
        self.ws.mkdir()
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            subprocess.run(["git", *args], cwd=str(self.ws), check=True)
        (self.ws / ".harness").mkdir()
        (self.ws / ".harness" / "config.yaml").write_text("verify:\n  gate: on\n  review: off\nrun:\n"
                                                          "  stall_minutes: 15\n")
        (self.ws / "prototype" / "v2").mkdir(parents=True)
        (self.ws / "prototype" / "index.html").write_text("<html>v1</html>")
        (self.ws / "prototype" / "v2" / "flow.html").write_text("<html>v2</html>")
        subprocess.run(["git", "add", "-A"], cwd=str(self.ws), check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=str(self.ws), check=True)
        # an empty transcript home, so the live checks do not read this machine's real transcripts
        self.env = {**{k: v for k, v in os.environ.items() if k != "KHOROS_VERIFY_DEPTH"},
                    "CLAUDE_CONFIG_DIR": str(Path(self.tmp.name) / "claude")}

    def tearDown(self):
        self.tmp.cleanup()

    def k(self, *args):
        return subprocess.run([sys.executable, str(KHOROS), *args], cwd=str(self.ws), capture_output=True,
                              text=True, env=self.env, timeout=120)

    def session_start(self, sid):
        out = subprocess.run([sys.executable, str(GATE), "session-start"], cwd=str(self.ws), env=self.env,
                             input=json.dumps({"cwd": str(self.ws), "session_id": sid, "source": "startup"}),
                             capture_output=True, text=True, timeout=60).stdout
        return json.loads(out).get("systemMessage", "") if out.strip() else ""

    def board(self):
        bb = Board(self.ws)
        defined = {"files": ["src/"], "criteria": ["it works"]}
        bb.create("t-1", "stuck work", **defined)
        bb.create("t-2", "held work", **defined)
        bb.create("t-3", "after t-2", depends_on=["t-2"], **defined)
        bb.create("t-4", "failed landing", **defined)
        bb.claim("t-1", "w1")
        bb.claim("t-2", "w2")
        bb.claim("t-4", "w4")
        bb.submit("t-2", "done", {"passed": True, "commit": "abc", "checks": ["unit-tests"], "tests_reused": True})
        bb.wait_for_owner("t-2", ["changes the rules that judge: CLAUDE.md"], {"commit": "abc", "merge": "m2"})
        bb.submit("t-4", "done", {"passed": True, "commit": "def"})
        bb.land_failed("t-4", "conflicts in a.py")
        # t-1 was claimed an hour ago: rewrite its claim time in the ledger
        path = ledger.ledger_path(self.ws)
        lines = [json.loads(l) for l in path.read_text().splitlines()]
        for l in lines:
            if l["task_id"] == "t-1" and l["kind"] in ("task.claimed", "task.created"):
                l["ts"] = ledger.iso(time.time() - H)
        path.write_text("".join(json.dumps(l) + "\n" for l in lines))
        return bb

    def test_session_start_line_then_seen(self):
        self.assertEqual(self.session_start("s0"), "")  # nothing on the board yet
        self.board()
        line = self.session_start("s1").splitlines()[0]  # the next line warns about the session s0
        self.assertTrue(line.startswith("khoros: 1 stalled (t-1 idle 60 min)"), line)
        self.assertIn("1 landing(s) wait for you (t-2: `khoros land --confirm <id>`)", line)
        self.assertIn("since you last looked: 1 failed landing(s)", line)
        self.assertIn("khoros seen", self.k("seen").stdout)
        line = self.session_start("s2").splitlines()[0]
        self.assertIn("1 stalled", line)
        self.assertIn("wait for you", line)  # open until the owner acts, whatever was seen
        self.assertNotIn("failed landing", line)

    def test_stats_reports_the_flow(self):
        self.board()
        data = json.loads(self.k("stats", "--json").stdout)
        f = data["flow"]
        self.assertEqual([s["id"] for s in f["stalled"]], ["t-1"])
        self.assertEqual(f["review_queue"]["size"], 2)
        self.assertEqual(f["ledger_missing"], 0)
        text = self.k("stats").stdout
        self.assertIn("Flow (from the ledger", text)
        self.assertIn("t-1", text)

    def test_dashboard_command_writes_the_page_and_its_data(self):
        self.board()
        bindir = Path(self.tmp.name) / "bin"
        bindir.mkdir()
        opened = Path(self.tmp.name) / "opened"
        (bindir / "xdg-open").write_text(f"#!/bin/sh\necho \"$1\" > {opened}\n")
        (bindir / "xdg-open").chmod(0o755)
        self.env["PATH"] = f"{bindir}:{self.env['PATH']}"
        out = self.k("dashboard", "--open")
        self.assertEqual(out.returncode, 0, out.stderr)
        path = state_dir(self.ws) / "dashboard.html"
        self.assertIn(str(path), out.stdout)
        data_path = path.with_name("dashboard-data.js")
        text = data_path.read_text()
        data = json.loads(text.split("\n", 1)[1].split(",", 2)[2].rstrip().removesuffix(");"))
        needs = {n["key"]: n for n in data["needs"]}
        self.assertEqual(needs["stall-t-1"]["cmd"], 'khoros task release t-1 --note "no activity"')
        self.assertEqual(needs["t-2"]["cmd"], "khoros land --confirm t-2")
        self.assertIn("conflicts in a.py", next(n["p"] for n in needs.values() if n["h"] == "It couldn’t be merged"))
        self.assertIn((self.ws / "prototype" / "v2" / "flow.html").as_uri(), data["extra"])
        self.assertEqual((data["name"], data["run"]), (self.ws.name, None))
        # a command that changes the board writes the data again, and the page when it is not the current one
        path.write_text("old")
        data_path.write_text("old")
        self.assertEqual(self.k("seen").returncode, 0)
        self.assertEqual(data_path.read_text().splitlines()[0], text.splitlines()[0])
        self.assertIn("khorosData", path.read_text())
        for _ in range(50):
            if opened.exists():
                break
            time.sleep(0.1)
        self.assertEqual(opened.read_text().strip(), str(path))

    def test_ledger_replay_command(self):
        self.board()
        out = self.k("ledger", "replay", "--since", time.strftime("%Y-%m-%dT%H:%M", time.localtime(time.time() - 2 * H)),
                     "--step", "10", "--transcripts", str(Path(self.tmp.name) / "none"))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("STALLED t-1", out.stdout)
        self.assertIn("review queue peak: 2 task(s)", out.stdout)


class DefectTest(unittest.TestCase):
    """Escaped defects from git: a revert or a later fix commit touching a task's lines, within 14 days."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            self.git(*args)
        (self.ws / "app.py").write_text("".join(f"line{i} = {i}\n" for i in range(10)))
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, date=None):
        env = {**os.environ}
        if date:
            env.update(GIT_AUTHOR_DATE=f"@{int(date)} +0000", GIT_COMMITTER_DATE=f"@{int(date)} +0000")
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True, text=True,
                              env=env).stdout.strip()

    def land(self, tid, line, text, at):
        self.git("checkout", "-qb", tid, "main")
        body = (self.ws / "app.py").read_text().splitlines()
        body[line] = text
        (self.ws / "app.py").write_text("\n".join(body) + "\n")
        self.git("commit", "-qam", f"feat: {tid}", date=at)
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", f"Land {tid}: x", tid, date=at)
        return self.git("rev-parse", "HEAD")

    def fix(self, line, text, at, subject="fix: broken"):
        body = (self.ws / "app.py").read_text().splitlines()
        body[line] = text
        (self.ws / "app.py").write_text("\n".join(body) + "\n")
        self.git("commit", "-qam", subject, date=at)
        return self.git("rev-parse", "HEAD")

    def test_fix_and_revert_counted_within_the_window(self):
        m1 = self.land("t-1", 2, "line2 = 'new'", T0)
        m2 = self.land("t-2", 5, "line5 = 'new'", T0 + H)
        late = self.land("t-3", 8, "line8 = 'new'", T0 + 2 * H)
        f1 = self.fix(2, "line2 = 'fixed'", T0 + 3 * H)  # touches t-1's line: escaped defect
        self.fix(8, "line8 = 'tidy'", T0 + 3.5 * H, subject="refactor: tidy")  # touches t-3's line: not a fix
        self.fix(8, "line8 = 'fixed'", T0 + 20 * 86400)  # touches t-3's line after 14 days: not counted
        self.git("revert", "--no-edit", "-m", "1", m2, date=T0 + 4 * H)
        recs = [rec("task.claimed", "t-1", 0), rec("task.landed", "t-1", 0.01, merge=m1),
                rec("task.claimed", "t-2", 0.5), rec("task.landed", "t-2", 1.01, merge=m2),
                rec("task.claimed", "t-3", 1.5), rec("task.landed", "t-3", 2.01, merge=late)]
        bb_ids = {"t-1", "t-2", "t-3"}
        recs += [{**r, "t": ledger.epoch(r["ts"])} for r in ledger.git_records(self.ws, ["main"], bb_ids)]
        d = flow.escaped_defects(self.ws, flow.timelines(recs, T0 + 30 * 86400), recs, ["main"],
                                 T0 + 30 * 86400, None)
        self.assertEqual({k: [(x["kind"], x["sha"]) for x in v] for k, v in d["tasks"].items()},
                         {"t-1": [("fix", f1)], "t-2": [("revert", d["tasks"]["t-2"][0]["sha"])]})
        self.assertEqual(d["count"], 2)

    def test_a_fix_by_a_task_planned_earlier_is_not_counted(self):
        m1 = self.land("t-1", 2, "line2 = 'new'", T0)
        self.git("checkout", "-qb", "t-0", "main")
        self.fix(2, "line2 = 'fixed by t-0'", T0 + H)
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "Land t-0: x", "t-0", date=T0 + H)
        m0 = self.git("rev-parse", "HEAD")
        recs = [rec("task.created", "t-0", -5), rec("task.created", "t-1", -1), rec("task.claimed", "t-1", 0),
                rec("task.landed", "t-1", 0.01, merge=m1), rec("task.claimed", "t-0", 0.5),
                rec("task.landed", "t-0", 1.01, merge=m0)]
        d = flow.escaped_defects(self.ws, flow.timelines(recs, T0 + 2 * H), recs, ["main"], T0 + 2 * H, None)
        self.assertEqual(d["count"], 0)


class DashboardNowTest(unittest.TestCase):
    """What the dashboard reads of a lane: its step, and its worker's last words (test_dashboard.py has the rest)."""

    def test_a_lanes_focus_is_the_tail_of_its_session(self):
        import dashboard
        with tempfile.TemporaryDirectory() as d:
            runs = Path(d) / "runs" / "R1"
            runs.mkdir(parents=True)
            lines = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "old words"}]}},
                     {"type": "assistant", "message": {"content": [
                         {"type": "text", "text": "Running the <b>suite</b>\nnow"},
                         {"type": "tool_use", "name": "Bash", "input": {"command": "./gradlew  test"}}]}},
                     {"type": "user", "message": {"content": "result"}}, "not json"]
            (runs / "t-1-implement-2.jsonl").write_text(
                "\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines))
            lane = {"task": "t-1", "phase": "implement", "attempt": 2, "output_tokens": 10, "budget": 100,
                    "idle_s": 3, "since": time.time() - 60}
            self.assertEqual(dashboard.lane_focus(Path(d), "R1", lane),
                             {"says": "Running the <b>suite</b> now", "doing": "Bash: ./gradlew test"})
            self.assertEqual(dashboard.lane_focus(Path(d), "R2", lane), {"says": "", "doing": ""})

    def test_a_lanes_step_follows_the_engine_after_its_worker(self):
        import dashboard
        lane = {"phase": "implement", "since": 1000.0}
        rec = lambda kind, at, **attrs: {"kind": kind, "ts": time.strftime("%Y-%m-%dT%H:%M:%S.000Z",  # noqa: E731
                                                                          time.gmtime(at)), "attrs": attrs}
        self.assertEqual(dashboard.lane_step(lane, [rec("task.claimed", 1000)]), 0)
        self.assertEqual(dashboard.lane_step(lane, [rec("task.submitted", 1100)]), 1)
        self.assertEqual(dashboard.lane_step(lane, [rec("task.submitted", 900)]), 0)  # before this lane began
        self.assertEqual(dashboard.lane_step(lane, [rec("gate.landing", 1200)]), 3)
        self.assertEqual(dashboard.lane_step({"phase": "review-shadow-1", "since": 0}, []), 2)

    def test_a_records_time_keeps_its_fraction(self):
        import dashboard
        self.assertEqual(dashboard._ts({"ts": "1970-01-01T00:01:00.500Z"}), 60.5)
        self.assertEqual(dashboard._ts({"ts": "1970-01-01T00:01:00Z"}), 60.0)


if __name__ == "__main__":
    unittest.main()


class ReviewFindingsTest(unittest.TestCase):
    """Regressions from the P1 review: done must be a landing still in effect, owner reverts are no defects,
    interventions follow the window, same-second board events keep the board's order."""

    def test_a_landing_undone_by_rejection_is_not_done(self):
        recs = [rec("task.created", "t", -1), rec("task.claimed", "t", 0), rec("task.submitted", "t", 1),
                rec("task.landed", "t", 1.5, merge="m"), rec("task.unlanded", "t", 2, reverted={"m": "r"}),
                rec("task.rejected", "t", 2)]
        x = flow.timelines(recs, T0 + 3 * H)["t"]
        self.assertEqual((x["status"], x["done"], x["cycle"], x["first_pass"], x["wip"]),
                         ("CLAIMED", None, None, False, True))
        m = flow.compute(recs, as_of=T0 + 3 * H)
        self.assertEqual((m["done"], m["throughput_weekly"], m["first_pass_yield"]["done"]), (0, {}, 0))
        recs += [rec("task.released", "t", 3), rec("task.dropped", "t", 3.5)]
        self.assertEqual(flow.compute(recs, as_of=T0 + 4 * H)["done"], 0)
        recs2 = recs[:6] + [rec("task.submitted", "t", 4), rec("task.landed", "t", 5, merge="m2")]
        x = flow.timelines(recs2, T0 + 6 * H)["t"]
        self.assertEqual((x["done"], x["cycle"], x["first_pass"]), (T0 + 5 * H, 5 * H, False))  # the rework

    def test_interventions_count_only_inside_the_window(self):
        recs = [rec("task.claimed", "t", 0), rec("task.rejected", "t", 1), rec("task.edited", "u", 1),
                rec("task.submitted", "t", 100), rec("task.approved", "t", 101, actor="owner")]
        m = flow.compute(recs, as_of=T0 + 102 * H, days=1)
        self.assertEqual(m["owner_interventions"]["count"], 1)  # the approval; the rejection was 100 h ago

    def test_same_second_board_events_follow_the_board_sequence(self):
        claim = rec("task.claimed", "t", 0)
        claim["attrs"]["board_seq"] = 1
        submit = rec("task.submitted", "t", 0)
        submit["attrs"]["board_seq"] = 2
        x = flow.timelines([submit, claim], T0 + H)["t"]  # a backfilled claim written after a live submit
        self.assertEqual((x["status"], x["review_wait"]), ("SUBMITTED", H))
        self.assertEqual(flow.review_queue([submit, claim], T0 - H, T0 + H)["size"], 1)

    def test_a_main_session_is_attributed_by_its_prompt_and_its_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            now = time.time()
            recs = [rec("task.created", "task-7", 0), rec("task.claimed", "task-7", 0),
                    rec("task.claimed", "task-9", 0)]
            for r in recs:
                r["t"] = now - H
            transcript(d / "sess.jsonl", "Claim task-7 and implement it",
                       [now - 3500, *(now - 60 * i for i in range(50, 0, -1))], branch="feature/login")
            other = d / "orch.jsonl"  # a main session that claims task-9 with a command, mid-way
            transcript(other, "Plan the sprint", [now - 3500, now - 3000])
            with open(other, "a") as f:
                for i in range(30, 0, -1):
                    f.write(json.dumps({"type": "assistant", "timestamp": ledger.iso(now - 60 * i), "message": {
                        "content": [{"type": "tool_use", "name": "Bash",
                                     "input": {"command": "khoros claim task-9" if i == 30 else "make test"}}]}})
                            + "\n")
            stalled, _ = flow.live_stalls(d, recs, 15, dirs=[d])
            self.assertEqual(stalled, [])
            tx = flow.Transcripts([d], ["task-7", "task-9"], full=True)
            self.assertEqual(flow.stalls(flow.timelines(recs, now), recs, tx, now, 15), [])


class OwnerRevertTest(DefectTest):
    def test_an_owner_rejection_revert_is_not_an_escaped_defect(self):
        m1 = self.land("t-1", 2, "line2 = 'new'", T0)
        self.git("revert", "--no-edit", "-m", "1", m1, date=T0 + H)
        rv = self.git("rev-parse", "HEAD")
        recs = [rec("task.claimed", "t-1", -1), rec("task.submitted", "t-1", -0.5),
                rec("task.landed", "t-1", 0.01, merge=m1), rec("task.unlanded", "t-1", 1, reverted={m1: rv}),
                rec("task.rejected", "t-1", 1)]
        recs += [{**r, "t": ledger.epoch(r["ts"])} for r in ledger.git_records(self.ws, ["main"], {"t-1"})]
        d = flow.escaped_defects(self.ws, flow.timelines(recs, T0 + 2 * H), recs, ["main"], T0 + 2 * H, None)
        self.assertEqual(d["count"], 0)
        # landed again later: the old owner revert is still not a defect of the new landing
        self.git("checkout", "-q", "t-1")
        self.git("merge", "-q", "--no-edit", "main", date=T0 + 2 * H)
        self.git("revert", "--no-edit", rv, date=T0 + 2 * H)
        self.git("checkout", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "Land t-1: again", "t-1", date=T0 + 3 * H)
        m2 = self.git("rev-parse", "HEAD")
        recs += [rec("task.submitted", "t-1", 2.5), rec("task.landed", "t-1", 3.01, merge=m2)]
        d = flow.escaped_defects(self.ws, flow.timelines(recs, T0 + 4 * H), recs, ["main"], T0 + 4 * H, None)
        self.assertEqual(d["count"], 0)


class V7FlowTest(unittest.TestCase):
    """v7 events: landing is done, the owner floor, audits, `khoros revert`, `khoros defect`, migration."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def defects(self, recs, as_of):
        return flow.escaped_defects(self.root, flow.timelines(recs, as_of), recs, [], as_of, None)

    def test_a_landing_is_done_and_leaves_the_queue(self):
        recs = [rec("task.created", "t", -1, status="PENDING"), rec("task.claimed", "t", 0),
                rec("task.submitted", "t", 1), rec("task.landed", "t", 1.25, merge="m", done=True, audit=False)]
        x = flow.timelines(recs, T0 + 2 * H)["t"]
        self.assertEqual((x["status"], x["done"], x["review_wait"], x["wip"]), ("LANDED", T0 + 1.25 * H, 0.25 * H, False))
        m = flow.compute(recs, as_of=T0 + 2 * H)
        self.assertEqual((m["review_queue"]["size"], m["review_queue"]["peak"]["size"], m["done"]), (0, 1, 1))
        draft = [rec("task.created", "d", 0, status="DRAFT")]
        self.assertEqual(flow.timelines(draft)["d"]["status"], "DRAFT")
        self.assertEqual(flow.timelines(draft + [rec("task.ready", "d", 1)])["d"]["status"], "PENDING")

    def test_the_owner_floor_and_audits_need_the_owner_until_acted_on(self):
        recs = [rec("task.claimed", "h", 0), rec("task.submitted", "h", 1),
                rec("task.waits_for_owner", "h", 1.1, reasons=["changes the rules that judge: CLAUDE.md"]),
                rec("task.claimed", "a", 0), rec("task.submitted", "a", 1),
                rec("task.landed", "a", 1.2, merge="ma", done=True, audit=True)]
        tl = flow.timelines(recs, T0 + 2 * H)
        new = flow.needs_owner(tl, recs, seen=T0 + 10 * H, as_of=T0 + 2 * H)  # seen after all of it
        self.assertEqual((new["owner"], new["audits"], new["audits_overdue"]), (["h"], ["a"], []))
        self.assertIn("1 landing(s) wait for you (h", flow.owner_line([], new))
        self.assertIn("1 audit(s) due", flow.owner_line([], new))
        late = flow.needs_owner(tl, recs, seen=None, as_of=T0 + 9 * 24 * H)
        self.assertEqual(late["audits_overdue"], ["a"])
        recs += [rec("task.owner_confirmed", "h", 3, by="owner"),
                 rec("task.landed", "h", 3.1, merge="mh", done=True, audit=False, confirmed_by="owner"),
                 rec("task.audited", "a", 4, verdict="ok", note="fine")]
        tl = flow.timelines(recs, T0 + 5 * H)
        new = flow.needs_owner(tl, recs, seen=T0 + 10 * H, as_of=T0 + 5 * H)
        self.assertEqual((new["owner"], new["audits"]), ([], []))
        m = flow.compute(recs, as_of=T0 + 5 * H)
        self.assertEqual(m["owner_floor"], {"held": 1, "done": 2, "rate": 0.5})
        self.assertEqual((m["audits"]["audited"], m["audits"]["defects"], m["audits"]["due"]), (1, 0, []))
        self.assertEqual(m["owner_interventions"]["count"], 1)  # the confirmation; audits are not interventions

    def test_khoros_revert_is_an_escaped_defect_and_its_collateral_is_not(self):
        recs = [rec("task.claimed", "a", 0), rec("task.landed", "a", 1, merge="ma", done=True),
                rec("task.claimed", "b", 1), rec("task.landed", "b", 2, merge="mb", done=True),
                rec("task.reverted", "b", 3, reverted={"mb": "rb"}, reason="broke it"),
                rec("task.reverted", "a", 3, reverted={"ma": "ra"}, reason="broke it", collateral_of="b"),
                rec("git.reverted", None, 3, sha="ra", reverts="ma"), rec("git.reverted", None, 3, sha="rb", reverts="mb")]
        tl = flow.timelines(recs, T0 + 4 * H)
        self.assertEqual((tl["a"]["status"], tl["a"]["done"], tl["b"]["status"]), ("REVERTED", None, "REVERTED"))
        d = self.defects(recs, T0 + 4 * H)
        self.assertEqual({k: [(x["kind"], x["sha"]) for x in v] for k, v in d["tasks"].items()},
                         {"b": [("revert", "rb")]})
        self.assertEqual(flow.compute(recs, as_of=T0 + 4 * H)["done"], 0)  # done = a landing still in effect

    def test_a_reverted_landing_has_no_audit_due(self):
        recs = [rec("task.claimed", "t", 0), rec("task.landed", "t", 1, merge="m", done=True, audit=True),
                rec("task.reverted", "t", 2, reverted={"m": "r"}, reason="no")]
        tl = flow.timelines(recs, T0 + 3 * H)
        self.assertEqual(flow.needs_owner(tl, recs, seen=None, as_of=T0 + 3 * H)["audits"], [])
        self.assertEqual(flow.compute(recs, as_of=T0 + 3 * H)["audits"]["due"], [])

    def test_defects_the_owner_records_count_at_any_time(self):
        recs = [rec("task.claimed", "t", 0), rec("task.landed", "t", 1, merge="m", done=True, audit=True),
                rec("task.audited", "t", 2, verdict="defect", note="wrong rounding"),
                rec("task.defect", "t", 24 * 30, note="crashes in use")]  # a month later: still counted
        d = self.defects(recs, T0 + 24 * 31 * H)
        self.assertEqual([x["kind"] for x in d["tasks"]["t"]], ["audit", "owner"])
        self.assertEqual(flow.compute(recs, as_of=T0 + 24 * 31 * H)["audits"]["defects"], 1)

    def test_migrated_states_replay_like_the_board(self):
        recs = [rec("task.claimed", "t", 0), rec("task.submitted", "t", 1), rec("task.landed", "t", 1.5, merge="m"),
                rec("task.migrated", "t", 5, **{"from": "REVIEW_REQUESTED", "to": "LANDED"}),
                rec("task.claimed", "c", 0), rec("task.migrated", "c", 5, **{"from": "CLAIMED", "to": "PENDING"})]
        tl = flow.timelines(recs, T0 + 6 * H)
        self.assertEqual((tl["t"]["status"], tl["t"]["done"]), ("LANDED", T0 + 1.5 * H))
        self.assertEqual((tl["c"]["status"], tl["c"]["wip"]), ("PENDING", False))
