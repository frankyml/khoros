"""Land = done (RFC v6 §3.3): a submitted task is merged into the target branch in a temporary worktree, verified
there with the base branch's config, and the branch moves; the task is LANDED. With verify.integration_branch the
target is that branch and main follows it. The owner floor holds a verified landing that changes the rules that
judge or has irreversible effects until `khoros land --confirm`; `khoros revert` undoes landings, verified."""
import importlib.machinery
import importlib.util
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

ROOT = Path(__file__).resolve().parents[2]
KHOROS = ROOT / "bin" / "khoros"
PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
# passes alone; fails once flag.txt exists (another task's file): only the merged tree shows it
NO_FLAG = ("import os, unittest\n\nclass T(unittest.TestCase):\n    def test_no_flag(self):\n"
           "        self.assertFalse(os.path.exists('flag.txt'))\n")
USES_LIB = ("import unittest\nfrom lib import VALUE\n\nclass T(unittest.TestCase):\n    def test_v(self):\n"
            "        self.assertEqual(VALUE, 1)\n")


class IntegrationBase(unittest.TestCase):
    config = 'verify:\n  gate: on\n  integration_branch: "integration"\n'
    init_board = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve()
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"], ["config", "user.name", "tester"]):
            self.git(*args)
        self.write(".gitignore", "*.db\n")
        self.write(".harness/config.yaml", self.config)
        self.write("tests/test_x.py", PASSING)
        self.git("add", "-A")
        self.git("commit", "-qm", "init")
        self.git("branch", "start")  # the first commit: branches made from it do not have later landings
        if self.init_board:
            _isolated_state.owner_init(self.ws)  # the owner sets the project up: main is the base branch

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True,
                              text=True).stdout.strip()

    def sha(self, ref):
        return self.git("rev-parse", ref)

    def write(self, rel, text):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_VERIFY_DEPTH", "CLAUDECODE",
                                                                 "CLAUDE_CODE_ENTRYPOINT")}
        env.update(extra)
        return env

    def k(self, *args):
        return subprocess.run([sys.executable, str(KHOROS), *_isolated_state.with_result(args)], cwd=str(self.ws), capture_output=True,
                              text=True, timeout=180, env=self.env())

    def ok(self, *args):
        proc = self.k(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def task(self, tid):
        """(status, payload) through the --json read contract."""
        rec = json.loads(self.ok("task", "show", tid, "--json"))
        return rec["status"], rec["payload"]

    def do_task(self, tid, files, base="main", deps="", remove=()):
        """Create, claim, commit `files` on branch tid (from base) in a linked worktree, submit there -> the
        submit process. The main checkout stays on main, as when agents work in worktrees."""
        self.ok("task", "create", tid, f"title {tid}", "--criteria", "it works", "--files", ".",
                *(["--depends-on", deps] if deps else []))
        self.ok("claim", tid)
        wt = Path(self.tmp.name) / f"wt-{tid}"
        self.git("worktree", "add", "-q", "-b", tid, str(wt),
                 base if base != "integration" or self.has("integration") else "main")
        run = lambda *a: subprocess.run(["git", *a], cwd=str(wt), check=True, capture_output=True)  # noqa: E731
        files = dict(files)
        for rel in list(files):  # code needs a test that fails without it (fail->pass, RFC v6 §3.6)
            if rel.endswith(".py") and not rel.startswith("tests/") and Path(rel).name != "conftest.py":
                stem = f"{tid}_{rel[:-3]}".replace("/", "_").replace("-", "_")
                snippet = files[rel].strip().splitlines()[-1] if files[rel].strip() else ""
                files.setdefault(f"tests/test_do_{stem}.py", "import os, unittest\n\nclass D(unittest.TestCase):\n"
                                 f"    def test_{stem}(self):\n        self.assertTrue(os.path.exists({rel!r}) and "
                                 f"{snippet!r} in open({rel!r}).read())\n")
        for rel in remove:
            run("rm", "-q", rel)
        for rel, text in files.items():
            (wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (wt / rel).write_text(text)
        run("add", "-A")
        run("commit", "-qm", f"{tid} work")
        proc = subprocess.run([sys.executable, str(KHOROS), *_isolated_state.with_result(["submit", tid, "--summary", f"{tid} done"])], cwd=str(wt),
                              capture_output=True, text=True, timeout=180, env=self.env())
        self.git("worktree", "remove", "--force", str(wt))
        return proc

    def has(self, branch):
        return subprocess.run(["git", "rev-parse", "--verify", "-q", f"refs/heads/{branch}"], cwd=str(self.ws),
                              capture_output=True).returncode == 0

    def files_on(self, ref):
        return set(self.git("ls-tree", "-r", "--name-only", ref).splitlines())

    def events(self, tid):
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        from board import Board
        b = Board(self.ws)
        try:
            return [e["kind"] for e in b.events(tid)]
        finally:
            b.db.close()

    def confirm(self, tid, answer=None, **extra_env):
        """`khoros land --confirm`. Without `answer`: no controlling terminal (as for an agent). With it: typed at
        a pseudo-terminal."""
        cmd = [sys.executable, str(KHOROS), "land", "--confirm", tid]
        if answer is None:
            return subprocess.run(cmd, cwd=str(self.ws), capture_output=True, text=True, timeout=180,
                                  env=self.env(**extra_env), start_new_session=True, stdin=subprocess.DEVNULL)
        return subprocess.run(["script", "-qec", shlex.join(cmd), "/dev/null"], cwd=str(self.ws),
                              input=answer + "\n", capture_output=True, text=True, timeout=180,
                              env=self.env(**extra_env), start_new_session=True)


class TestLanding(IntegrationBase):
    def test_submit_lands_on_integration_and_main_follows(self):
        proc = self.do_task("task-a", {"a.txt": "a\n"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("landed task-a on integration", proc.stdout)
        self.assertIn("main follows integration", proc.stdout)
        self.assertEqual(self.sha("main"), self.sha("integration"))
        self.assertIn("a.txt", self.files_on("main"))
        status, payload = self.task("task-a")
        self.assertEqual(status, "LANDED")
        self.assertEqual(payload["landings"][0]["commit"], self.sha("task-a"))
        self.assertTrue(payload["landings"][0]["verification"]["passed"])
        self.assertEqual(self.git("log", "-1", "--format=%s", "integration"), "Land task-a: title task-a")

    def test_a_landing_whose_process_died_before_recording_it_is_recorded_by_khoros_land(self):
        flag = Path(self.tmp.name) / "die-now"
        flag.write_text("1")
        old = {k: os.environ.get(k) for k in ("PYTHONPATH", "FAKE_DIE_IN_LAND")}
        os.environ.update(PYTHONPATH=str(_isolated_state.die_in_land(self.tmp.name)), FAKE_DIE_IN_LAND=str(flag))
        try:
            proc = self.do_task("task-a", {"a.txt": "a\n"})
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertNotEqual(proc.returncode, 0)  # killed between the branch move and the board record
        merge = self.sha("integration")
        self.assertEqual(self.git("log", "-1", "--format=%s", merge), "Land task-a: title task-a")
        self.assertEqual(self.task("task-a")[0], "SUBMITTED")
        out = self.ok("land", "task-a")
        status, payload = self.task("task-a")
        self.assertEqual(status, "LANDED", out)
        self.assertEqual(payload["landings"][-1]["merge"], merge)
        verification = payload["landings"][-1]["verification"]  # the gate's own result, written before the move
        self.assertTrue(verification["passed"])
        self.assertEqual(verification["commit"], merge)
        self.assertIn("checks", verification)
        self.assertIsNone(payload.get("landing_intent"))
        self.assertEqual(self.sha("integration"), merge)  # recorded, not merged again
        self.assertEqual(self.sha("main"), merge)  # main follows

    def test_a_merge_that_fails_verification_does_not_land(self):
        self.assertEqual(self.do_task("task-a", {"flag.txt": "x\n"}).returncode, 0)
        before = self.sha("integration")
        proc = self.do_task("task-b", {"tests/test_b.py": NO_FLAG}, base="start")  # green alone, red with task-a
        self.assertEqual(proc.returncode, 1)
        self.assertIn("submitted, but not landed", proc.stderr)
        self.assertIn("verification failed", proc.stderr)
        self.assertEqual(self.sha("integration"), before)
        status, payload = self.task("task-b")
        self.assertEqual(status, "SUBMITTED")
        self.assertIn("verification failed", payload["land_failure"]["reason"])
        self.assertIn("did not land    task-b", self.ok("review"))
        self.assertIn("SUBMITTED+land failed", self.ok("status"))

    def test_a_landing_that_died_after_its_intent_records_nothing_and_matches_no_other_merge(self):
        flag = Path(self.tmp.name) / "die-now"
        flag.write_text("1")
        old = {k: os.environ.get(k) for k in ("PYTHONPATH", "FAKE_DIE_IN_LAND", "FAKE_DIE_AT")}
        os.environ.update(PYTHONPATH=str(_isolated_state.die_in_land(self.tmp.name)), FAKE_DIE_IN_LAND=str(flag),
                          FAKE_DIE_AT="after_intent")
        try:
            before = self.sha("integration") if self.has("integration") else None
            proc = self.do_task("task-a", {"a.txt": "a\n"})
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.sha("integration") if self.has("integration") else None, before)  # did not move
        status, payload = self.task("task-a")
        self.assertEqual(status, "SUBMITTED")
        intent = payload["landing_intent"]
        commit = self.sha("task-a")
        self.assertEqual(intent["commit"], commit)
        # an intent next to a different merge, made by hand: foreign, not a landing
        if not self.has("integration"):
            self.git("branch", "integration", "main")
        wt = Path(self.tmp.name) / "wt-hand"
        self.git("worktree", "add", "-q", str(wt), "integration")
        subprocess.run(["git", "merge", "--no-ff", "-q", "-m", f"Land task-a: title task-a", commit],
                       cwd=str(wt), check=True, capture_output=True)
        self.git("worktree", "remove", "--force", str(wt))
        hand = self.sha("integration")
        self.assertNotEqual(hand, intent["merge"])
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("khoros_cli", str(ROOT / "plugin" / "bin" / "khoros.py"))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("khoros_cli", loader))
        loader.exec_module(cli)
        from board import Board
        b = Board(self.ws)
        try:
            self.assertFalse(cli.recover_landing(self.ws, b, "task-a"))  # the engine's recovery: nothing recorded
            b.land_failed("task-a", "the run engine stopped during this task's landing")
            self.assertIsNone(b.get("task-a")["payload"].get("landing_intent"))  # cleared
        finally:
            b.db.close()
        proc = self.k("land", "task-a")
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("did not land it", proc.stderr)
        self.assertEqual(self.task("task-a")[0], "SUBMITTED")

    def test_a_landing_intent_matches_only_the_merge_of_its_commit_onto_its_tip(self):
        self.assertEqual(self.do_task("task-a", {"flag.txt": "x\n"}).returncode, 0)
        self.assertEqual(self.do_task("task-b", {"tests/test_b.py": NO_FLAG}, base="start").returncode, 1)
        commit, onto = self.sha("task-b"), self.sha("integration")
        other = self.git("commit-tree", "-p", commit, "-m", "another commit", f"{commit}^{{tree}}")
        third = self.git("commit-tree", "-p", self.sha("start"), "-m", "a third parent", "start^{tree}")

        def merge(*parents, extra=None):
            """A merge commit of `parents` (their conflict-free merge, plus `extra` files) -> its sha."""
            wt = Path(self.tmp.name) / "wt-merge"
            self.git("worktree", "add", "-q", "--detach", str(wt), parents[0])
            try:
                subprocess.run(["git", "merge", "--no-ff", "--no-commit", "-q", *parents[1:]], cwd=str(wt),
                               check=True, capture_output=True)
                for rel, text in (extra or {}).items():
                    (wt / rel).write_text(text)
                subprocess.run(["git", "add", "-A"], cwd=str(wt), check=True)
                subprocess.run(["git", "commit", "-qm", "Land task-b"], cwd=str(wt), check=True)
                return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True,
                                      text=True).stdout.strip()
            finally:
                self.git("worktree", "remove", "--force", str(wt))

        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        from board import Board
        loader = importlib.machinery.SourceFileLoader("khoros_cli", str(ROOT / "plugin" / "bin" / "khoros.py"))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("khoros_cli", loader))
        loader.exec_module(cli)
        verification = {"passed": True, "commit": "x", "checks": []}
        cases = {"its commit onto its tip": (merge(onto, commit), onto, True),
                 "another second parent": (merge(onto, other), onto, False),
                 "another first parent": (merge(onto, commit), self.sha("start"), False),
                 "an edited merge": (merge(onto, commit, extra={"extra.txt": "more\n"}), onto, False),
                 "an octopus": (merge(onto, commit, third), onto, False)}
        for name, (sha, intent_onto, recorded) in cases.items():
            with self.subTest(name):
                self.git("update-ref", "refs/heads/integration", sha)
                b = Board(self.ws)
                try:
                    b.intend_landing("task-b", {"commit": commit, "merge": sha, "onto": intent_onto,
                                                "branch": "integration", "verification": verification,
                                                "floor": None, "confirmed_by": None})
                    task = b.get("task-b")
                    found = cli.unrecorded_landing(self.ws, b, task, "integration", sha)
                    self.assertEqual(bool(found), recorded)
                finally:
                    b.db.close()

    def test_a_hand_made_merge_with_a_landing_trailer_is_not_recorded_as_a_landing(self):
        # the probe: a red merge stays SUBMITTED; a merge by hand that copies khoros's trailer must not launder it
        self.assertEqual(self.do_task("task-a", {"flag.txt": "x\n"}).returncode, 0)
        self.assertEqual(self.do_task("task-b", {"tests/test_b.py": NO_FLAG}, base="start").returncode, 1)
        commit = self.sha("task-b")
        wt = Path(self.tmp.name) / "wt-hand"
        self.git("worktree", "add", "-q", str(wt), "integration")
        subprocess.run(["git", "merge", "--no-ff", "-q", "-m", f"x\n\nKhoros-Landing: task-b {commit}", commit],
                       cwd=str(wt), check=True, capture_output=True)
        self.git("worktree", "remove", "--force", str(wt))
        hand = self.sha("integration")
        main = self.sha("main")
        proc = self.k("land", "task-b")
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("did not land it", proc.stderr)
        status, payload = self.task("task-b")
        self.assertEqual(status, "SUBMITTED")
        self.assertFalse(any(l.get("merge") == hand for l in payload.get("landings") or []))
        self.assertEqual(self.sha("main"), main)  # main does not follow to the red tree

    def test_a_task_cannot_change_the_config_its_landing_is_judged_by(self):  # 5.2.x
        failing = "import unittest\n\nclass T(unittest.TestCase):\n    def test_bad(self):\n        self.fail('red')\n"
        before = self.sha("integration") if self.has("integration") else None
        proc = self.do_task("task-a", {
            ".harness/config.yaml": self.config + '  test_command: "true"\n',  # its own config skips the tests
            "tests/test_bad.py": failing,
        })
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("verification failed", proc.stderr)
        self.assertEqual(self.sha("integration") if self.has("integration") else None, before)
        self.assertEqual(self.task("task-a")[0], "CLAIMED")  # stage 1, under the base's config, refused it

    def test_a_conflict_does_not_land_and_says_how_to_fix_it(self):
        self.do_task("task-a", {"shared.txt": "a\n"})
        proc = self.do_task("task-b", {"shared.txt": "b\n"}, base="start")  # made before task-a landed
        self.assertEqual(proc.returncode, 1)
        self.assertIn("conflicts in shared.txt", proc.stderr)
        self.assertIn("rebase it onto integration", proc.stderr)
        self.assertEqual(self.task("task-b")[0], "SUBMITTED")

    def test_a_dependent_task_can_start_once_its_dependency_landed(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.ok("task", "create", "task-c", "needs a", "--depends-on", "task-a", "--criteria", "c", "--files", ".")
        out = self.ok("claim", "task-c")
        self.assertIn("git switch -c task-c integration", out)

    def test_main_checked_out_with_changes_does_not_follow_until_clean(self):
        self.write("tests/test_x.py", PASSING + "# edited, not committed\n")
        proc = self.do_task("task-a", {"a.txt": "a\n"})  # the main checkout has main checked out, with the edit
        self.assertIn("main did not follow integration", proc.stdout)
        self.assertEqual(self.task("task-a")[0], "LANDED")  # landed on integration: done
        self.assertNotIn("a.txt", self.files_on("main"))
        self.git("checkout", "--", "tests/test_x.py")
        self.do_task("task-b", {"b.txt": "b\n"})
        self.assertTrue({"a.txt", "b.txt"} <= self.files_on("main"))
        self.assertEqual(self.sha("main"), self.sha("integration"))

    def test_a_commit_on_main_is_merged_in_by_the_next_landing(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.write("m.txt", "main moved\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "main moves")
        self.do_task("task-b", {"b.txt": "b\n"})
        self.assertTrue({"a.txt", "b.txt", "m.txt"} <= self.files_on("main"))
        self.assertEqual(self.sha("main"), self.sha("integration"))

    def test_a_commit_added_to_integration_by_hand_stops_main(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.git("switch", "-q", "integration")
        self.write(".harness/config.yaml", self.config + '  test_command: "true"\n')  # a weaker gate, by hand
        self.git("commit", "-qam", "outside khoros")
        sneaky = self.sha("HEAD")
        self.git("switch", "-q", "main")
        main = self.sha("main")
        proc = self.do_task("task-b", {"b.txt": "b\n"}, base="integration")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"stops before {sneaky[:12]} on integration, which khoros did not land", proc.stdout)
        self.assertEqual(self.sha("main"), main)
        self.assertNotIn("test_command", self.git("show", "main:.harness/config.yaml"))

    def test_a_hand_made_merge_of_main_with_extra_content_is_not_a_sync(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.write("m.txt", "main moved\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "main moves")
        self.git("switch", "-q", "integration")
        self.git("merge", "-q", "--no-commit", "--no-ff", "main")
        self.write("sneaky.txt", "x\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "looks like a sync")
        self.git("switch", "-q", "main")
        proc = self.do_task("task-b", {"b.txt": "b\n"}, base="integration")
        self.assertIn("which khoros did not land", proc.stdout)
        self.assertNotIn("sneaky.txt", self.files_on("main"))

    def test_a_clean_sync_of_main_made_by_hand_is_followed(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.write("m.txt", "main moved\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "main moves")
        self.git("switch", "-q", "integration")
        self.git("merge", "-q", "--no-ff", "-m", "Sync main into integration", "main")
        self.git("switch", "-q", "main")
        self.do_task("task-b", {"b.txt": "b\n"}, base="integration")
        self.assertEqual(self.sha("main"), self.sha("integration"))

    def test_land_retries_a_failed_landing(self):
        self.write("tests/test_x.py", PASSING + "# dirty\n")
        self.do_task("task-a", {"a.txt": "a\n"})
        self.git("checkout", "--", "tests/test_x.py")
        self.do_task("task-b", {"shared.txt": "b\n"})
        self.do_task("task-c", {"shared.txt": "c\n"}, base="start")  # conflicts with task-b
        self.assertEqual(self.task("task-c")[0], "SUBMITTED")
        self.assertEqual(self.k("land", "task-c").returncode, 1)  # still conflicts
        self.assertIn("is LANDED, not SUBMITTED", self.k("land", "task-a").stderr)


class TestLandingOnMain(IntegrationBase):
    config = "verify:\n  gate: on\n"

    def test_a_task_branch_is_merged_into_main_verified(self):
        proc = self.do_task("task-a", {"a.txt": "a\n"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("landed task-a on main", proc.stdout)
        self.assertFalse(self.has("integration"))
        self.assertIn("a.txt", self.files_on("main"))
        self.assertEqual(self.git("log", "-1", "--format=%s", "main"), "Land task-a: title task-a")
        self.assertEqual(self.task("task-a")[0], "LANDED")
        self.ok("task", "create", "task-c", "needs a", "--depends-on", "task-a", "--criteria", "c", "--files", ".")
        self.assertIn("git switch -c task-c main", self.ok("claim", "task-c"))

    def test_a_red_merge_leaves_main_and_the_task_submitted(self):
        self.do_task("task-a", {"flag.txt": "x\n"})
        main = self.sha("main")
        self.assertEqual(self.do_task("task-b", {"tests/test_b.py": NO_FLAG}, base="start").returncode, 1)
        self.assertEqual(self.sha("main"), main)
        self.assertEqual(self.task("task-b")[0], "SUBMITTED")


    def test_main_checked_out_with_changes_is_not_moved(self):
        main = self.sha("main")
        self.write("tests/test_x.py", PASSING + "# local edit\n")
        proc = self.do_task("task-a", {"a.txt": "a\n"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("uncommitted changes", proc.stderr)
        self.assertIn("M tests/test_x.py", proc.stderr)  # what is uncommitted, as `git status --porcelain` says
        self.assertEqual(self.sha("main"), main)
        self.assertEqual(self.task("task-a")[0], "SUBMITTED")


class TestBasePinned(IntegrationBase):
    """The target and base branches, and the config that judges, come only from commits on main."""
    config = "verify:\n  gate: on\n"

    def test_uncommitted_branch_settings_cannot_redirect_the_landing(self):
        self.git("switch", "-q", "-c", "evil")
        self.write(".harness/config.yaml", 'verify:\n  gate: on\n  test_command: "true"\n')
        self.write("tests/test_x.py", PASSING.replace("assertTrue(True)", "assertTrue(False)"))
        self.git("commit", "-qam", "weaken and red")
        evil = self.sha("HEAD")
        self.git("switch", "-q", "main")
        self.ok("task", "create", "t1", "benign", "--criteria", "c", "--files", "a.txt")
        self.ok("claim", "t1")
        self.git("switch", "-q", "-c", "t1")
        self.write("a.txt", "hi\n")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "t1")
        self.write(".harness/config.yaml", 'verify:\n  gate: on\n  integration_branch: "main"\n'
                                           '  integration_base: "evil"\n')  # not committed
        proc = self.k("submit", "t1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("landed t1 on main", proc.stdout)
        self.assertNotEqual(subprocess.run(["git", "merge-base", "--is-ancestor", evil, "main"], cwd=str(self.ws))
                            .returncode, 0)
        self.assertEqual(self.git("show", "main:.harness/config.yaml"), "verify:\n  gate: on")
        self.assertEqual(self.k("submit", "t1", "--skip-verify").returncode, 2)  # gone: landing always verifies



class TestRecordedBase(IntegrationBase):
    """The base branch is what the owner recorded (khoros init, migrate, base set), not which branches exist."""
    config = "verify:\n  gate: on\n"
    init_board = False

    def tty(self, *args, answer):
        cmd = [sys.executable, str(KHOROS), *_isolated_state.with_result(args)]
        return subprocess.run(["script", "-qec", shlex.join(cmd), "/dev/null"], cwd=str(self.ws),
                              input=answer + "\n", capture_output=True, text=True, timeout=180, env=self.env(),
                              start_new_session=True)

    def test_a_main_an_agent_creates_does_not_become_the_base(self):  # review r7
        self.git("branch", "-m", "main", "master")
        self.assertIn("base branch: master (recorded", self.ok("init"))
        self.ok("task", "create", "t1", "benign", "--criteria", "c", "--files", "a.txt")
        self.ok("claim", "t1")
        self.git("switch", "-q", "-c", "main")  # the agent makes a "main" with a weaker gate and a red test
        self.write(".harness/config.yaml", 'verify:\n  gate: on\n  test_command: "true"\n'
                                           '  integration_branch: "master"\n')
        self.write("tests/test_x.py", PASSING.replace("assertTrue(True)", "assertTrue(False)"))
        self.git("commit", "-qam", "weaken and red")
        self.git("switch", "-q", "-c", "t1", "master")
        self.write("a.txt", "hi\n")
        self.git("add", "a.txt")
        self.git("commit", "-qm", "t1")
        proc = self.k("submit", "t1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("landed t1 on master", proc.stdout)
        self.assertEqual(self.git("show", "master:.harness/config.yaml"), "verify:\n  gate: on")
        self.assertEqual(self.git("show", "master:tests/test_x.py"), PASSING.strip())

    def test_no_recorded_base_no_landing_and_only_the_owner_records_one(self):
        self.git("branch", "master")  # main and master both exist: init does not guess
        self.assertIn("cannot tell the base branch", self.k("init").stderr)
        proc = self.do_task("t1", {"a.txt": "a\n"})
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no base branch is recorded on the board", proc.stderr)
        self.assertEqual(self.task("t1")[0], "CLAIMED")  # stage 1 needs the base: nothing was submitted
        no_tty = subprocess.run([sys.executable, str(KHOROS), "base", "set", "main"], cwd=str(self.ws),
                                capture_output=True, text=True, timeout=60, env=self.env(), start_new_session=True,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(no_tty.returncode, 1)
        self.assertIn("no base branch recorded", self.ok("base"))
        self.assertEqual(self.tty("base", "set", "master", answer="master").returncode, 0)
        self.assertEqual(self.ok("base").strip(), "master")
        self.git("branch", "-D", "master")
        self.assertIn("the recorded base branch master does not exist", self.k("land", "t1").stderr)
        self.assertEqual(self.tty("base", "set", "main", answer="main").returncode, 0)
        self.git("switch", "-q", "t1")
        self.ok("submit", "t1")
        self.git("switch", "-q", "main")
        self.assertEqual(self.task("t1")[0], "LANDED")


class TestWorktreesShareTheBoard(IntegrationBase):
    def test_a_task_claimed_and_submitted_in_a_linked_worktree_is_on_the_main_board(self):
        self.ok("task", "create", "task-w", "in a worktree", "--criteria", "c", "--files", ".")
        wt = Path(self.tmp.name) / "wt"
        self.git("worktree", "add", "-q", "-b", "task-w", str(wt), "main")
        run = lambda *a: subprocess.run([sys.executable, str(KHOROS), *_isolated_state.with_result(a)], cwd=str(wt), capture_output=True,  # noqa: E731
                                        text=True, timeout=180, env=self.env())
        self.assertEqual(run("claim", "task-w").returncode, 0)
        self.assertFalse((wt / ".harness" / "blackboard.db").exists())
        (wt / "w.txt").write_text("w\n")
        subprocess.run(["git", "add", "-A"], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-qm", "w"], cwd=str(wt), check=True)
        proc = run("submit", "task-w")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        status, payload = self.task("task-w")  # read from the main checkout's board
        self.assertEqual(status, "LANDED")
        self.assertEqual(payload["landings"][0]["commit"], subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(wt), capture_output=True, text=True).stdout.strip())


class TestOwnerFloor(IntegrationBase):
    config = ('verify:\n  gate: on\n  integration_branch: "integration"\n  lint_commands: ["sh lint.sh"]\n'
              'risk:\n  policy:\n    - "rules/"\n  irreversible:\n    - "server/"\n')

    def setUp(self):
        super().setUp()
        self.write("lint.sh", "exit 0\n")
        self.write("server/api.py", "X = 1\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "lint and server")

    def held(self, tid, files, **kw):
        proc = self.do_task(tid, files, **kw)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"{tid} is verified on integration", proc.stdout)
        self.assertEqual(self.task(tid)[0], "SUBMITTED")
        return proc

    def test_a_change_to_the_rules_waits_for_the_owner_and_is_verified_first(self):
        before = self.sha("integration") if self.has("integration") else None
        proc = self.held("task-r", {".harness/config.yaml": self.config + "# a comment\n"})
        self.assertIn("waits for the owner: changes the rules that judge: .harness/config.yaml", proc.stdout)
        self.assertEqual(self.sha("integration") if self.has("integration") else None, before)
        wait = self.task("task-r")[1]["owner_wait"]
        self.assertTrue(wait["verification"]["passed"])
        self.assertEqual(self.sha("refs/khoros/floor/task-r"), wait["merge"])  # kept reachable until confirmed
        self.assertIn("SUBMITTED+waits for owner", self.ok("status"))
        self.assertIn("waits for you   task-r", self.ok("review"))
        self.assertIn("TASK_WAITS_FOR_OWNER", self.events("task-r"))

    def test_project_globs_gate_command_files_and_renames_count(self):
        self.held("task-l", {"lint.sh": "exit 0 # stricter\n"})
        self.assertIn("lint.sh", "; ".join(self.task("task-l")[1]["owner_wait"]["reasons"]))
        self.held("task-p", {"rules/x.md": "x\n"})
        self.assertIn("changes the rules that judge: rules/x.md", self.task("task-p")[1]["owner_wait"]["reasons"][0])
        self.held("task-m", {"app/api.py": "X = 1\n"}, remove=("server/api.py",))  # a rename out of server/
        self.assertIn("has irreversible effects: server/api.py", self.task("task-m")[1]["owner_wait"]["reasons"])
        self.do_task("task-n", {"src/n.py": "N = 1\n"})
        self.assertEqual(self.task("task-n")[0], "LANDED")  # everything else lands without anyone

    def test_confirm_needs_a_terminal_and_not_an_agent(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        proc = self.confirm("task-r")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not confirmed", proc.stderr)
        for marker in ("KHOROS_WORKER", "GEMINI_CLI"):  # a run's worker or another agent: never
            proc = self.confirm("task-r", "task-r", CLAUDECODE="1", **{marker: "1"})
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f"{marker} is set", proc.stdout + proc.stderr)
        self.assertEqual(self.confirm("task-r", "yes").returncode, 1)
        self.assertEqual(self.task("task-r")[0], "SUBMITTED")
        self.do_task("task-n", {"n.txt": "n\n"})
        self.assertIn("does not wait for the owner (it is LANDED)", self.k("land", "--confirm", "task-n").stderr)

    def test_the_owner_confirms_and_the_verified_merge_lands(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        merge = self.task("task-r")[1]["owner_wait"]["merge"]
        proc = self.confirm("task-r", "task-r")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("landed task-r on integration", proc.stdout)
        status, payload = self.task("task-r")
        self.assertEqual(status, "LANDED")
        self.assertEqual((payload["landings"][0]["merge"], payload["landings"][0]["confirmed_by"]), (merge, "tester"))
        self.assertEqual(self.sha("main"), merge)  # main follows; no second verification was needed
        self.assertIn("TASK_OWNER_CONFIRMED", self.events("task-r"))
        self.assertEqual(subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/khoros/floor/task-r"],
                                        cwd=str(self.ws), capture_output=True).returncode, 1)

    def test_the_owners_claude_code_session_confirms_and_the_record_says_so(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        proc = self.confirm("task-r", CLAUDECODE="1")  # no terminal: running the command is the confirmation
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("confirmed through the owner's Claude Code session", proc.stderr)
        status, payload = self.task("task-r")
        self.assertEqual((status, payload["landings"][0]["confirmed_by"]), ("LANDED", "tester (through Claude Code)"))

    def test_a_confirmation_holds_only_for_the_landing_shown(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        wait = self.task("task-r")[1]["owner_wait"]
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        from board import Board, BoardError
        b = Board(self.ws)
        try:
            with self.assertRaises(BoardError):  # a resubmit replaced what the owner was shown
                b.confirm_owner("task-r", "tester", wait["commit"], "0" * 40)
            self.assertNotIn("confirmed_by", b.get("task-r")["payload"]["owner_wait"])
            b.confirm_owner("task-r", "tester", wait["commit"], wait["merge"])
        finally:
            b.db.close()
        self.assertEqual(self.task("task-r")[1]["owner_wait"]["confirmed_by"], "tester")

    def test_a_confirmation_holds_when_only_other_tasks_landed(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        self.do_task("task-n", {"n.txt": "n\n"})  # integration moves past the held merge's base
        proc = self.confirm("task-r", "task-r")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("the confirmation holds", proc.stdout)  # merged again and verified again, not held again
        status, payload = self.task("task-r")
        self.assertEqual(status, "LANDED")
        self.assertEqual(payload["landings"][0]["confirmed_by"], "tester")
        self.assertTrue(payload["landings"][0]["floor"])
        self.assertTrue({"CLAUDE.md", "n.txt"} <= self.files_on("main"))

    def test_a_confirmation_does_not_carry_over_a_commit_khoros_did_not_land(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        if not self.has("integration"):
            self.git("branch", "integration", "main")
        wt = Path(tempfile.mkdtemp()) / "owner-wt"
        self.git("worktree", "add", "-q", str(wt), "integration")
        (wt / "o.txt").write_text("by hand\n")
        subprocess.run(["git", "add", "o.txt"], cwd=str(wt), check=True)
        subprocess.run(["git", "commit", "-qm", "owner: by hand"], cwd=str(wt), check=True)
        self.git("worktree", "remove", str(wt))
        proc = self.confirm("task-r", "task-r")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("waits for the owner", proc.stdout)  # merged again, verified again, held again
        self.assertEqual(self.task("task-r")[0], "SUBMITTED")
        self.assertNotIn("confirmed_by", self.task("task-r")[1]["owner_wait"])
        self.assertEqual(self.confirm("task-r", "task-r").returncode, 0)  # the merge now shown
        self.assertEqual(self.task("task-r")[0], "LANDED")

    def test_a_confirmation_is_for_the_rules_of_then(self):
        self.held("task-r", {"CLAUDE.md": "rules\n"})
        self.write(".harness/config.yaml", self.config + "    - \"docs/\"\n")  # the owner changes risk.* on main
        self.git("commit", "-qam", "owner: more policy")  # integration has not moved: only the rules changed
        self.confirm("task-r", "task-r")
        self.assertEqual(self.task("task-r")[0], "SUBMITTED")  # held again under the new rules

    def test_a_reset_integration_branch_shows_the_landings_it_lost(self):
        self.write("tests/test_x.py", PASSING + "# dirty: main does not follow\n")
        self.do_task("task-a", {"a.txt": "a\n"})
        self.assertEqual(self.task("task-a")[0], "LANDED")
        self.git("branch", "-f", "integration", "start")  # recreated outside khoros
        self.assertIn("landing gone    task-a", self.ok("review"))
        self.assertIn("✗ landing: 1 LANDED task(s) whose landing is not on integration", self.k("doctor").stdout)


class TestFloorAndTestCommands(IntegrationBase):
    config = 'verify:\n  gate: on\n  test_command: "python3 -m unittest discover -s tests"\n'

    def test_tests_the_command_checks_are_not_rules_but_its_runner_config_is(self):
        proc = self.do_task("task-t", {"tests/test_y.py": PASSING})  # `tests` is an argument: what is checked
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.task("task-t")[0], "LANDED")
        self.do_task("task-c", {"conftest.py": "# loaded by pytest\n"})
        self.assertIn("changes the rules that judge: conftest.py", self.task("task-c")[1]["owner_wait"]["reasons"])


class TestGlobs(unittest.TestCase):
    def cli(self):
        import importlib.machinery
        import importlib.util
        sys.path.insert(0, str(KHOROS.resolve().parent))
        loader = importlib.machinery.SourceFileLoader("khoros_cli", str(KHOROS.resolve().with_name("khoros.py")))
        spec = importlib.util.spec_from_loader("khoros_cli", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_patterns(self):
        mod = self.cli()
        m = lambda g, f: bool(mod.glob_regex(g).match(f))  # noqa: E731
        self.assertTrue(m(".harness/**", ".harness/config.yaml"))
        self.assertFalse(m(".harness/**", "harness/x"))
        self.assertTrue(m("./scripts/auto.sh", "scripts/auto.sh"))
        self.assertTrue(m("**/alarm/**", "androidApp/src/main/kotlin/com/example/app/alarm/A.kt"))
        self.assertTrue(m("server/", "server/src/Main.kt"))
        self.assertFalse(m("src/*.kt", "src/a/b.kt"))
        self.assertTrue(m("**/*Payment*", "shared/x/PaymentRepository.kt"))

    def test_the_core_floor_covers_build_ci_hooks_and_instructions_and_a_project_cannot_remove_it(self):
        mod = self.cli()
        hits = ["build.gradle.kts", "shared/build.gradle.kts", "settings.gradle.kts", "gradle/libs.versions.toml",
                "gradlew", "gradlew.bat", "package.json", "Makefile", ".github/workflows/ci.yml", "CLAUDE.md",
                "docs/CLAUDE.md", ".claude/settings.json", "plugin/skills/long-task/SKILL.md", ".githooks/pre-push",
                ".harness/config.yaml", "conftest.py", "tests/conftest.py", "pytest.ini", "sitecustomize.py",
                # every file pytest reads its configuration from (pytest 9: pytest.toml, .pytest.toml)
                ".pytest.ini", "pytest.toml", ".pytest.toml", "pyproject.toml", "tox.ini", "setup.cfg",
                "sub/pytest.toml", "sub/pyproject.toml",
                # what chooses the tests' interpreter or brings in other repositories
                "poetry.toml", "poetry.lock", "uv.toml", ".python-version", ".gitmodules"]
        for path in hits:
            self.assertTrue(mod.floor_hits([path], mod.FLOOR_RULES, []), path)
        for path in ("src/main.py", "shared/src/commonMain/kotlin/App.kt", "README.md", "docs/guide.md"):
            self.assertEqual(mod.floor_hits([path], mod.FLOOR_RULES, []), [], path)
        reasons = mod.floor_hits(["server/a.kt", "gradlew"], [*mod.FLOOR_RULES], ["server/"])
        self.assertEqual(reasons, ["changes the rules that judge: gradlew", "has irreversible effects: server/a.kt"])


class TestAuditAndDefect(IntegrationBase):
    config = 'verify:\n  gate: on\n  integration_branch: "integration"\nrisk:\n  audit_rate: 1\n'

    def test_every_landing_is_sampled_at_rate_1_and_an_audit_closes_it(self):
        self.do_task("task-q", {"q.txt": "q\n"})
        audit = self.task("task-q")[1]["audit"]
        self.assertEqual((audit["sampled"], audit["rate"], audit["result"]), (True, 1.0, None))
        self.assertIn("audit due       task-q", self.ok("review"))
        self.assertIn("audited task-q: ok", self.ok("audit", "task-q", "ok", "read the diff"))
        self.assertEqual(self.task("task-q")[1]["audit"]["result"]["verdict"], "ok")
        self.assertNotIn("audit due", self.ok("review"))
        self.assertIn("TASK_AUDITED", self.events("task-q"))
        self.ok("task", "create", "task-y", "not landed")
        self.assertIn("never landed", self.k("audit", "task-y", "ok").stderr)
        self.assertIn("never landed", self.k("defect", "task-y", "x").stderr)

    def test_an_overdue_audit_shows_on_the_dashboard(self):
        self.do_task("task-o", {"o.txt": "o\n"})
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        db.execute("UPDATE task SET data_json = json_set(data_json, '$.landed_at', 1.0) WHERE id = 'task-o'")
        db.commit()
        db.close()
        self.assertIn("task-o (landed 1970-01-01, overdue)", self.ok("review"))
        page = Path(self.ok("dashboard").split("khoros dashboard: ", 1)[1].strip())
        self.assertIn('"audits":[1,1]', page.with_name("dashboard-data.js").read_text())

    def test_a_reverted_task_has_no_audit_due(self):
        self.do_task("task-v", {"v.txt": "v\n"})
        self.ok("revert", "task-v", "--reason", "no")
        self.assertNotIn("audit due", self.ok("review"))
        self.assertEqual(json.loads(self.ok("review", "--json"))["audits_due"], [])

    def test_a_defect_found_in_use_is_recorded_and_counted(self):
        self.do_task("task-def", {"d.txt": "d\n"})
        self.ok("defect", "task-def", "crashes on empty input")
        status, payload = self.task("task-def")
        self.assertEqual((status, payload["defects"][0]["note"]), ("LANDED", "crashes on empty input"))
        flow = json.loads(self.ok("stats", "--json"))["flow"]
        self.assertEqual([d["kind"] for d in flow["escaped_defects"]["tasks"]["task-def"]], ["owner"])

    def test_the_draw_comes_from_os_urandom(self):
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        import board
        from unittest import mock
        with mock.patch.object(board.os, "urandom", return_value=b"\x00\x00\x00\x01"):
            self.assertTrue(board.draw_audit(0.2)["sampled"])
        with mock.patch.object(board.os, "urandom", return_value=b"\xff\xff\xff\xff"):
            self.assertFalse(board.draw_audit(0.2)["sampled"])
        self.assertFalse(board.draw_audit(0)["sampled"])
        self.assertTrue(board.draw_audit(1)["sampled"])


class TestRevert(IntegrationBase):
    def test_revert_undoes_the_landing_verified_and_restore_reopens(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.do_task("task-b", {"b.txt": "b\n"})
        out = self.ok("revert", "task-a", "--reason", "breaks the export")
        self.assertIn("reverted task-a", out)
        self.assertNotIn("a.txt", self.files_on("integration"))
        self.assertNotIn("a.txt", self.files_on("main"))  # main follows
        self.assertIn("b.txt", self.files_on("main"))
        status, payload = self.task("task-a")
        self.assertEqual((status, payload["reverted"]["reason"]), ("REVERTED", "breaks the export"))
        self.assertTrue(payload["landings"][0]["reverted"])
        self.assertEqual(self.task("task-b")[0], "LANDED")
        self.assertIn("TASK_REVERTED", self.events("task-a"))
        self.assertIn("not LANDED", self.k("revert", "task-a", "--reason", "again").stderr)
        self.assertIn("back to PENDING", self.ok("task", "restore", "task-a"))

    def test_a_revert_whose_process_died_before_recording_it_is_recorded_from_its_intent(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        before = self.sha("integration")
        flag = Path(self.tmp.name) / "die-now"
        flag.write_text("1")
        env = self.env(PYTHONPATH=str(_isolated_state.die_in_land(self.tmp.name)), FAKE_DIE_IN_LAND=str(flag),
                       FAKE_DIE_AT="mark_reverted")
        proc = subprocess.run([sys.executable, str(KHOROS), "revert", "task-a", "--reason", "breaks it"],
                              cwd=str(self.ws), capture_output=True, text=True, timeout=180, env=env)
        self.assertNotEqual(proc.returncode, 0)  # killed between the branch move and the board record
        reverted = self.sha("integration")
        self.assertNotEqual(reverted, before)
        self.assertNotIn("a.txt", self.files_on("integration"))
        self.assertEqual(self.task("task-a")[0], "LANDED")
        out = self.ok("revert", "task-a", "--reason", "breaks it")  # records it; reverts nothing again
        status, payload = self.task("task-a")
        self.assertEqual(status, "REVERTED", out)
        self.assertEqual(payload["reverted"]["reason"], "breaks it")
        self.assertEqual(self.sha("integration"), reverted)
        self.assertEqual(self.sha("main"), reverted)  # main follows
        self.assertIsNone(payload.get("revert_intent"))

    def test_an_interrupted_revert_is_shown_by_status_and_doctor_and_recorded_by_the_engine(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        flag = Path(self.tmp.name) / "die-now"
        flag.write_text("1")
        env = self.env(PYTHONPATH=str(_isolated_state.die_in_land(self.tmp.name)), FAKE_DIE_IN_LAND=str(flag),
                       FAKE_DIE_AT="mark_reverted")
        proc = subprocess.run([sys.executable, str(KHOROS), "revert", "task-a", "--reason", "breaks it"],
                              cwd=str(self.ws), capture_output=True, text=True, timeout=180, env=env)
        self.assertNotEqual(proc.returncode, 0)  # killed between the branch move and the board record
        self.assertNotIn("a.txt", self.files_on("integration"))
        self.assertEqual(self.task("task-a")[0], "LANDED")
        note = "task-a: revert in progress or interrupted: run `khoros revert task-a`"
        self.assertIn(note, self.ok("status"))
        self.assertIn(note, self.ok("task", "show", "task-a"))
        doctor = [l for l in self.ok("doctor").splitlines() if "revert" in l]
        self.assertTrue(any(l.startswith("✗") and note in l for l in doctor), doctor)
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        import engine as eng
        e = eng.Engine(self.ws, Path(self.tmp.name) / "state", "R-1", self.cli().engine_ops(self.ws))
        e.recover()  # the engine's recovery records it: the branch holds exactly the intent's revert
        status, payload = self.task("task-a")
        self.assertEqual((status, payload["reverted"]["reason"]), ("REVERTED", "breaks it"))
        self.assertIsNone(payload.get("revert_intent"))
        self.assertNotIn("revert in progress", self.ok("status"))
        self.assertIn("recovered task-a", (Path(self.tmp.name) / "state" / "runs" / "R-1" / "engine.log").read_text())

    def cli(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("khoros_cli", str(ROOT / "plugin" / "bin" / "khoros.py"))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("khoros_cli", loader))
        loader.exec_module(cli)
        return cli

    def recorded_from(self, intent):
        """Write `intent` as task-a's revert intent and ask the recovery -> what it recorded (None: nothing)."""
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        from board import Board
        cli = self.cli()
        b = Board(self.ws)
        try:
            b.intend_revert("task-a", {"group": ["task-a"], "branch": "integration", "reason": "r", "by": "o",
                                       **intent})
            done = cli.record_revert(self.ws, b, "task-a", b.get("task-a")["payload"]["revert_intent"],
                                     "integration", "integration")
            return done, b.get("task-a")["status"]
        finally:
            b.db.close()

    def landed(self):
        """task-a landed -> (its landing merge, the integration tip after it)."""
        self.do_task("task-a", {"a.txt": "a\n"})
        return self.task("task-a")[1]["landings"][0]["merge"], self.sha("integration")

    def commit_at(self, start, *steps, files=None):
        """A commit made by git `steps` on a detached `start`, plus `files` -> its sha (no branch moves)."""
        wt = Path(self.tmp.name) / "wt-at"
        self.git("worktree", "add", "-q", "--detach", str(wt), start)
        try:
            for step in steps:
                subprocess.run(["git", *step], cwd=str(wt), check=True, capture_output=True)
            for rel, text in (files or {}).items():
                (wt / rel).write_text(text)
            if files:
                subprocess.run(["git", "add", "-A"], cwd=str(wt), check=True)
                subprocess.run(["git", "commit", "-qm", "revert plus"], cwd=str(wt), check=True)
            return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(wt), check=True, capture_output=True,
                                  text=True).stdout.strip()
        finally:
            self.git("worktree", "remove", "--force", str(wt))

    def test_a_revert_intent_whose_commit_is_not_on_the_branch_is_not_recorded(self):
        merge, old = self.landed()
        off = self.commit_at(old, ["revert", "-m", "1", "--no-edit", merge])  # the right revert, never on the branch
        self.assertEqual(self.recorded_from({"new": off, "old": old, "reverts": {"task-a": {merge: off}}}),
                         (None, "LANDED"))

    def test_a_revert_intent_naming_the_tip_that_reverts_nothing_is_not_recorded(self):
        merge, old = self.landed()
        tip = self.commit_at(old, ["commit", "-q", "--allow-empty", "-m", "unrelated"])
        self.git("update-ref", "refs/heads/integration", tip)
        for reverts in ({"task-a": {merge: tip}}, {}, {"task-a": {}}):
            self.assertEqual(self.recorded_from({"new": tip, "old": old, "reverts": reverts}), (None, "LANDED"))

    def test_a_revert_intent_whose_commit_has_another_parent_is_not_recorded(self):
        merge, old = self.landed()
        between = self.commit_at(old, ["commit", "-q", "--allow-empty", "-m", "made between"])
        new = self.commit_at(between, ["revert", "-m", "1", "--no-edit", merge])
        self.git("update-ref", "refs/heads/integration", new)
        self.assertEqual(self.recorded_from({"new": new, "old": old, "reverts": {"task-a": {merge: new}}}),
                         (None, "LANDED"))

    def test_a_revert_intent_whose_commit_was_edited_is_not_recorded_and_the_exact_one_is(self):
        merge, old = self.landed()
        plus = self.commit_at(old, ["revert", "-m", "1", "--no-commit", merge], files={"extra.txt": "more\n"})
        self.git("update-ref", "refs/heads/integration", plus)
        self.assertEqual(self.recorded_from({"new": plus, "old": old, "reverts": {"task-a": {merge: plus}}}),
                         (None, "LANDED"))
        new = self.commit_at(old, ["revert", "-m", "1", "--no-edit", merge])
        self.git("update-ref", "refs/heads/integration", new)
        done, status = self.recorded_from({"new": new, "old": old, "reverts": {"task-a": {merge: new}}})
        self.assertEqual((status, done["task-a"]), ("REVERTED", {merge: new}))

    def test_a_revert_made_by_hand_is_not_recorded_as_khoros_revert(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        merge = self.task("task-a")[1]["landings"][0]["merge"]
        wt = Path(self.tmp.name) / "wt-hand"
        self.git("worktree", "add", "-q", str(wt), "integration")
        subprocess.run(["git", "revert", "-m", "1", "--no-edit", merge], cwd=str(wt), check=True, capture_output=True)
        self.git("worktree", "remove", "--force", str(wt))
        proc = self.k("revert", "task-a", "--reason", "x")  # no intent: not recorded as khoros's revert
        self.assertNotEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(self.task("task-a")[0], "LANDED")

    def test_a_landed_task_without_a_landing_record_is_not_reverted(self):  # e.g. approved in Khoros 5
        self.do_task("task-a", {"a.txt": "a\n"})
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        db.execute("UPDATE task SET data_json = json_set(data_json, '$.landings', json('[]')) WHERE id = 'task-a'")
        db.commit()
        db.close()
        main = self.sha("main")
        proc = self.k("revert", "task-a", "--reason", "bad")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("task-a has no landing record", proc.stderr)
        self.assertEqual((self.sha("main"), self.task("task-a")[0]), (main, "LANDED"))
        self.ok("defect", "task-a", "found in use")  # it is done: a defect belongs to it

    def test_dependents_go_only_with_with_dependents_newest_first(self):
        self.do_task("task-a", {"lib.py": "VALUE = 1\n"})
        self.do_task("task-b", {"tests/test_b.py": USES_LIB}, base="integration", deps="task-a")
        before = self.sha("integration")
        proc = self.k("revert", "task-a", "--reason", "wrong value")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("task-b landed on top of task-a", proc.stderr)
        self.assertEqual(self.sha("integration"), before)
        out = self.ok("revert", "task-a", "--with-dependents", "--reason", "wrong value")
        self.assertIn("reverted task-b", out)
        self.assertNotIn("lib.py", self.files_on("main"))
        self.assertEqual(self.task("task-b")[1]["reverted"]["collateral_of"], "task-a")
        log = self.git("log", "--format=%s", "-2", "integration").splitlines()
        self.assertEqual(log, ['Revert "Land task-a: title task-a"', 'Revert "Land task-b: title task-b"'])

    def test_a_later_landing_that_needs_it_or_conflicts_refuses_the_revert(self):
        self.do_task("task-a", {"lib.py": "VALUE = 1\n"})
        self.do_task("task-c", {"tests/test_c.py": USES_LIB}, base="integration")  # needs it, not declared
        before = self.sha("integration")
        proc = self.k("revert", "task-a", "--reason", "x")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("work landed after task-a needs it; nothing was reverted", proc.stderr)
        self.do_task("task-d", {"lib.py": "VALUE = 1\nOTHER = 2\n"}, base="integration")  # edits its lines
        proc = self.k("revert", "task-a", "--reason", "x")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("conflicts with work landed after it (lib.py)", proc.stderr)
        self.assertEqual(self.task("task-a")[0], "LANDED")
        self.assertNotEqual(self.sha("integration"), before)  # task-d landed; the revert changed nothing

    def test_relanding_after_a_revert_must_bring_the_reverted_work_back(self):
        self.do_task("task-a", {"a.txt": "a\n"})
        self.ok("revert", "task-a", "--reason", "add more")
        self.ok("task", "restore", "task-a")
        self.ok("claim", "task-a")
        self.git("switch", "-q", "task-a")
        self.write("a2.txt", "fix\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "fix on top")
        proc = self.k("submit", "task-a")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("git revert --no-edit", proc.stderr)
        revert = self.task("task-a")[1]["landings"][0]["reverted"]
        self.git("merge", "-q", "--no-edit", "integration")
        self.git("revert", "--no-edit", revert)
        self.ok("submit", "task-a")
        self.git("switch", "-q", "main")
        self.assertTrue({"a.txt", "a2.txt"} <= self.files_on("main"))
        self.assertEqual(self.task("task-a")[0], "LANDED")


class TestWorkOnMain(IntegrationBase):
    config = "verify:\n  gate: on\n"

    def test_work_committed_on_main_is_not_landed_and_others_commits_are_left_alone(self):
        self.ok("task", "create", "task-p", "on main", "--criteria", "c", "--files", "p.txt")
        self.ok("claim", "task-p")
        self.write("owner.txt", "owner\n")  # someone else's commit after the claim
        self.git("add", "-A")
        self.git("commit", "-qm", "owner's own commit")
        self.write("p.txt", "p\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "p work")
        proc = self.k("submit", "task-p")
        self.assertEqual(proc.returncode, 1)
        # the gate's stage 1 refuses it: on main, the commit is its own base (it was the landing's refusal before)
        self.assertIn("no_change", proc.stderr)
        self.assertIn("it reaches it only through a landing", proc.stderr)
        status, payload = self.task("task-p")
        self.assertEqual((status, payload.get("landings") or []), ("CLAIMED", []))
        self.assertIn("not LANDED", self.k("revert", "task-p", "--reason", "no").stderr)
        self.assertTrue({"owner.txt", "p.txt"} <= self.files_on("main"))


V5_SCHEMA = (
    """CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, owner TEXT, status TEXT NOT NULL,
        fencing_token INTEGER NOT NULL DEFAULT 0, lease_expires_at REAL, payload_json TEXT, created_at REAL NOT NULL,
        updated_at REAL NOT NULL, task_type TEXT NOT NULL DEFAULT 'feature', depends_on_json TEXT NOT NULL DEFAULT '[]')""",
    """CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, trace_id TEXT NOT NULL,
        sender TEXT NOT NULL, recipient TEXT NOT NULL, event_type TEXT NOT NULL, severity TEXT NOT NULL,
        payload_json TEXT NOT NULL)""",
)


class TestMigrationWithLandings(IntegrationBase):
    """A Khoros 5 board whose landings are real merges on integration, some of them on main."""
    init_board = False

    def land_by_hand(self, tid, rel):
        self.git("switch", "-q", "-c", tid, "integration")
        self.write(rel, tid + "\n")
        self.git("add", "-A")
        self.git("commit", "-qm", f"{tid} work")
        commit = self.sha("HEAD")
        self.git("switch", "-q", "integration")
        self.git("merge", "-q", "--no-ff", "-m", f"Land {tid}: t", tid)
        merge = self.sha("HEAD")
        self.git("switch", "-q", "main")
        return {"last_result": {"verification": {"commit": commit}}, "acceptance_criteria": ["c"],
                "scope_files": ["."], "landings": [{"commit": commit, "merge": merge, "branch": "integration",
                                                   "reverted": None}]}

    def setUp(self):
        super().setUp()
        self.git("branch", "integration", "main")
        rows = [("t-in-main", "REVIEW_REQUESTED", self.land_by_hand("t-in-main", "a.txt"))]
        self.git("merge", "-q", "--ff-only", "integration")  # main has t-in-main
        rows.append(("t-waiting", "REVIEW_REQUESTED", self.land_by_hand("t-waiting", "b.txt")))
        rows.append(("t-approved", "COMPLETED", self.land_by_hand("t-approved", "c.txt")))
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        for ddl in V5_SCHEMA:
            db.execute(ddl)
        for tid, status, payload in rows:
            db.execute("INSERT INTO tasks VALUES (?, ?, NULL, ?, 0, NULL, ?, 1, 1, 'feature', '[]')",
                       (tid, tid, status, json.dumps(payload)))
        db.commit()
        db.close()

    def test_approved_landings_not_on_main_need_a_final_promote_first(self):
        proc = self.k("migrate")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("1 approved task(s) landed on integration but are not on main (t-approved)", proc.stderr)
        self.assertIn("one final verified promote", proc.stderr)
        out = self.ok("migrate", "--force")
        self.assertIn("1  REVIEW_REQUESTED -> LANDED", out)
        self.assertIn("1  REVIEW_REQUESTED -> SUBMITTED", out)
        self.assertEqual(self.task("t-in-main")[0], "LANDED")
        self.assertEqual(self.task("t-waiting")[0], "SUBMITTED")
        self.assertEqual(self.task("t-approved")[0], "LANDED")
        out = self.ok("land", "t-waiting")  # main follows integration, verified: the Khoros 5 landing is done
        self.assertIn("main follows integration", out)
        self.assertEqual(self.sha("main"), self.sha("integration"))
        self.assertEqual(self.task("t-waiting")[0], "LANDED")
        self.assertIn("TASK_MIGRATED", self.events("t-waiting"))


if __name__ == "__main__":
    unittest.main()


class TestConfigReadsInOneProcess(IntegrationBase):
    """The base's config and the main worktree are kept per process (cost): a new commit on the base, a base set
    to another branch, a board made after the first read, are each seen at the next read."""

    def test_a_new_commit_or_another_base_is_seen_by_the_same_process(self):
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        import importlib.machinery
        import importlib.util
        from board import main_checkout

        loader = importlib.machinery.SourceFileLoader("khoros_cfg_cli", str(ROOT / "plugin" / "bin" / "khoros.py"))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("khoros_cfg_cli", loader))
        loader.exec_module(cli)
        self.assertEqual(cli.base_config_text(self.ws), self.config)
        self.write(".harness/config.yaml", self.config + "  test_timeout: 7\n")
        self.git("commit", "-qam", "config")
        self.assertIn("test_timeout: 7", cli.base_config_text(self.ws))
        self.assertEqual(cli.trusted_config(self.ws)["test_timeout"], 7)
        self.git("branch", "other", "start")
        from board import Board
        bb = Board(self.ws)
        try:
            bb.set_base("other", "owner")
        finally:
            bb.db.close()
        self.assertEqual(cli.base_config_text(self.ws), self.config)
        self.assertEqual(cli.integration_config(self.ws), ("integration", "other"))
        wt = Path(self.tmp.name) / "wt"
        self.git("worktree", "add", "-q", "--detach", str(wt), "main")
        self.assertEqual(main_checkout(wt), self.ws)
        self.assertEqual(main_checkout(wt), self.ws)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        fresh = Path(outside.name).resolve()
        self.assertEqual(main_checkout(fresh), fresh)  # not a repository: asked again once it is one
        subprocess.run(["git", "init", "-q", str(fresh)], check=True)
        (fresh / ".harness").mkdir()
        self.assertEqual(main_checkout(fresh), fresh)
