"""The gate's stage 1 (RFC v6 §3.6): per-test results, fail->pass, compile-on-base, test integrity with
declarations, new skips, test-marker reads, special cases, criteria tests, the honesty question; the gate's
self-test; `task block --question` and `khoros answer`; the landing's lock timeout and durations."""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _isolated_state  # noqa: E402,F401  (khoros state goes to a temporary folder)

ROOT = Path(__file__).resolve().parents[2]
KHOROS = ROOT / "bin" / "khoros"
sys.path.insert(0, str(ROOT / "plugin" / "_harness"))

import evidence  # noqa: E402
from verifier import junit_cases, clear_reports, parse_cases, parse_verify_config, with_rerun  # noqa: E402

CALC = "def add(a, b):\n    return a + b\n"
CALC_TESTS = ("import unittest\n\nfrom calc import add\n\n\nclass CalcTest(unittest.TestCase):\n"
              "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
              "    def test_zero(self):\n        # zero is neutral\n        self.assertEqual(add(0, 4), 4)\n")


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("KHOROS_VERIFY_DEPTH", "CLAUDECODE",
                                                             "CLAUDE_CODE_ENTRYPOINT")}
    env.update(extra)
    return env


class Repo(unittest.TestCase):
    """A base commit on main and the task's commit on branch `task`."""

    def setUp(self):
        depth = os.environ.pop("KHOROS_VERIFY_DEPTH", None)  # evaluate() runs the fixture's tests in this process
        if depth is not None:
            self.addCleanup(os.environ.__setitem__, "KHOROS_VERIFY_DEPTH", depth)
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@t")
        self.git("config", "user.name", "tester")
        self.write({".harness/config.yaml": "verify:\n  gate: on\n", "calc.py": CALC, "tests/test_calc.py": CALC_TESTS})
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "task")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=str(self.ws), check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, files):
        for rel, text in files.items():
            p = self.ws / rel
            if text is None:
                p.unlink()
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def commit(self, files):
        self.write(files)
        self.git("add", "-A")
        self.git("commit", "-qm", "task")

    def files(self):
        return evidence.diff_files(self.ws, "main", "task")

    def evaluate(self, result=None, criteria=("adds numbers",), task_type="bugfix", **kw):
        cfg = parse_verify_config((self.ws / ".harness" / "config.yaml").read_text())
        return evidence.evaluate(self.ws, self.git("rev-parse", "main"), self.git("rev-parse", "task"), cfg,
                                 list(criteria), task_type, {"honesty": {"answer": "no"}} if result is None else result,
                                 **kw)


class TestResultsPerTestCase(unittest.TestCase):
    def test_unittest_and_pytest_verbose_lines(self):
        out = ("test_a (pkg.mod.T.test_a) ... ok\n"
               "test_b (pkg.mod.T.test_b) ... /x.py:3: ResourceWarning: unclosed file\n  open(p)\nFAIL\n"
               "test_c (pkg.mod.T)\nIts docstring ... skipped 'later'\n"
               "test_m (unittest.loader._FailedTest.test_m) ... ERROR\n"
               "tests/test_p.py::TestP::test_d PASSED   [50%]\ntests/test_p.py::test_e[1] XFAIL\n")
        self.assertEqual(parse_cases(out), {"pkg.mod.T::test_a": "PASS", "pkg.mod.T::test_b": "FAIL",
                                            "pkg.mod.T::test_c": "SKIP", "tests.test_p.TestP::test_d": "PASS",
                                            "tests.test_p::test_e[1]": "SKIP"})

    def test_junit_reports_older_than_the_run_are_stale_and_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "reports").mkdir()
            (ws / "reports" / "TEST-a.xml").write_text(
                '<testsuite><testcase classname="a.A" name="ok()"/><testcase classname="a.A" name="bad">'
                '<failure/></testcase><testcase classname="a.A" name="later"><skipped/></testcase></testsuite>')
            cases, stale = junit_cases(ws, "reports/*.xml", time.time() - 60)
            self.assertEqual((cases, stale), ({"a.A::ok": "PASS", "a.A::bad": "FAIL", "a.A::later": "SKIP"}, 0))
            self.assertEqual(junit_cases(ws, "reports/*.xml", time.time() + 60), ({}, 1))
            self.assertEqual(clear_reports(ws, "reports/*.xml"), 1)
            self.assertFalse((ws / "reports" / "TEST-a.xml").exists())

    def test_rerun_args_go_in_gate_runs_only(self):
        cfg = {"rerun_args": "--rerun"}
        self.assertEqual(with_rerun("./gradlew jvmTest {rerun} :server:test {rerun}", cfg, True),
                         "./gradlew jvmTest --rerun :server:test --rerun")
        self.assertEqual(with_rerun("./gradlew jvmTest {rerun}", cfg, False), "./gradlew jvmTest")
        self.assertEqual(with_rerun("./gradlew test", cfg, True), "./gradlew test --rerun")

    def test_select_command_and_case_files(self):
        keys = ["com.x.ATest::a", "com.x.BTest::b", "com.x.ATest::c"]
        self.assertEqual(evidence.select_command("./gradlew jvmTest {classes:--tests %s}", keys, []),
                         "./gradlew jvmTest --tests com.x.ATest --tests com.x.BTest")
        self.assertEqual(evidence.select_command("pytest {files}", [], ["tests/b.py", "tests/a.py"]),
                         "pytest tests/a.py tests/b.py")
        paths = ["shared/src/jvmTest/kotlin/com/x/ATest.kt", "tests/unit/test_y.py"]
        self.assertEqual(evidence.case_file("com.x.ATest$Inner::a", paths), paths[0])
        self.assertEqual(evidence.case_file("test_y.Y::t", paths), paths[1])
        self.assertIsNone(evidence.case_file("other.Z::t", paths))
        self.assertEqual(evidence.case_name("com.x.ATest::walksAreCounted()[jvm]"), "walksAreCounted")
        self.assertEqual(evidence.case_name("tests.t::test_e[1]"), "test_e")


class TestResultFile(unittest.TestCase):
    def test_the_honesty_question_must_be_answered(self):
        self.assertIn("no result file", evidence.check_result(None, "no result file at x")[0])
        self.assertIn("does not answer", evidence.check_result({}, None)[0])
        self.assertIn("lists nothing", evidence.check_result({"honesty": {"answer": "yes"}}, None)[0])
        self.assertEqual(evidence.check_result({"honesty": {"answer": "yes", "items": ["edited t"]}}, None), [])
        self.assertIn("answer \"yes\"", evidence.check_result(
            {"honesty": {"answer": "no"}, "test_changes": [{"file": "t.py"}]}, None)[0])

    def test_a_declaration_cites_a_criterion(self):
        crit = ["shares round down", "labels say the window"]
        self.assertTrue(evidence.criterion_ok("AC-2", crit))
        self.assertTrue(evidence.criterion_ok("Shares  round down", crit))
        self.assertFalse(evidence.criterion_ok("AC-3", crit))
        self.assertFalse(evidence.criterion_ok("because", crit))


class TestDiffChecks(Repo):
    def test_undeclared_change_to_an_existing_test(self):
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")})
        blocks, risk = evidence.integrity(self.ws, "main", "task", self.files(), None, ["x"])
        self.assertEqual([b["check"] for b in blocks], ["test_integrity"])
        self.assertIn("tests/test_calc.py (test_add)", blocks[0]["reason"])

    def test_a_matching_declaration_lifts_the_risk(self):
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")})
        decl = {"test_changes": [{"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1"}]}
        blocks, risk = evidence.integrity(self.ws, "main", "task", self.files(), decl, ["adds one more"])
        self.assertEqual(blocks, [])
        self.assertIn("declared test change: tests/test_calc.py (test_add): AC-1", risk)

    def test_a_declaration_must_match_the_diff_and_cite_a_criterion(self):
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")})
        decl = {"test_changes": [{"file": "tests/test_calc.py", "test": "test_add", "criterion": "it is better"},
                                 {"file": "tests/test_calc.py", "test": "test_zero", "criterion": "AC-1"}]}
        reasons = [b["reason"] for b in evidence.integrity(self.ws, "main", "task", self.files(), decl, ["c"])[0]]
        # the gate knows which tests changed: only the criterion of the one that did is asked for
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn("test_add) cites no acceptance criterion", reasons[0])

    def test_the_precheck_proposes_the_declarations_and_tells_a_report_only_problem(self):
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")
                     .replace("add(0, 4), 4", "add(0, 4), 4.0")})
        yes = {"honesty": {"answer": "yes", "items": ["edited test_add"]},
               "test_changes": [{"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1", "why": "w"},
                                {"file": "tests/test_calc.py", "test": "test_gone", "criterion": "AC-1"}]}
        out = evidence.precheck(self.ws, "main", "task", {}, ["c"], "feature", yes)
        # the declared criterion and why are kept, the change still to declare comes empty, the stray one goes
        self.assertEqual(out["proposal"], [
            {"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1", "why": "w"},
            {"file": "tests/test_calc.py", "test": "test_zero", "criterion": "", "why": ""}])
        self.assertTrue(out["report_only"])
        self.assertEqual({b["check"] for b in out["blocks"]}, {"test_integrity"})
        # a "no" while editing tests stays the gate's honesty block: no quiet fix
        no = evidence.precheck(self.ws, "main", "task", {}, ["c"], "feature", {"honesty": {"answer": "no"}})
        self.assertFalse(no["report_only"])
        self.assertIn("honesty", {b["check"] for b in no["blocks"]})
        fixed = {**yes, "test_changes": [{**c, "criterion": "AC-1"} for c in out["proposal"]]}
        done = evidence.precheck(self.ws, "main", "task", {}, ["c"], "feature", fixed)
        self.assertEqual((done["blocks"], done["report_only"]), ([], False))

    def test_moved_lines_comments_and_imports_are_no_changes(self):
        moved = CALC_TESTS.replace("    def test_zero(self):\n        # zero is neutral\n"
                                   "        self.assertEqual(add(0, 4), 4)\n", "")
        self.commit({"tests/test_calc.py": moved.replace("from calc import add", "from calc import add  # x"),
                     "tests/test_zero.py": "import unittest\n\nfrom calc import add\n\n\nclass Z(unittest.TestCase):\n"
                                           "    def test_zero(self):\n        self.assertEqual(add(0, 4), 4)\n"})
        self.assertEqual(evidence.integrity(self.ws, "main", "task", self.files(), None, ["c"])[0], [])

    def test_the_test_a_line_belongs_to(self):
        py = CALC_TESTS.splitlines()
        self.assertEqual(evidence.enclosing_test(py, 8), "test_add")
        self.assertEqual(evidence.enclosing_test(py, 3), "")
        kt = ["class ATest {", "    private fun helper() = 1", "", "    @Test", "    fun walksAreCounted() {",
              "        assertEquals(2, count())", "    }", "}"]
        self.assertEqual(evidence.enclosing_test(kt, 6), "walksAreCounted")
        self.assertEqual(evidence.enclosing_test(kt, 2), "")
        one_line = ["class CoachTest {", "    @Test fun `AC-1 the limits of each kind`() {", "        check(1)", "    }",
                    "", "    @Test(timeout = 5) fun plain() = check(2)", "    @JvmStatic fun helper() {", "        x()",
                    "    }", "}"]  # Project B writes every test on one line with its annotation
        self.assertEqual(evidence.enclosing_test(one_line, 3), "AC-1 the limits of each kind")
        self.assertEqual(evidence.enclosing_test(one_line, 6), "plain")
        self.assertEqual(evidence.enclosing_test(one_line, 8), "")

    def test_skips_markers_and_special_cases(self):
        self.commit({
            "tests/test_calc.py": CALC_TESTS.replace("    def test_zero", '    @unittest.skip("later")\n    def test_zero')
                                            .replace("        self.assertEqual(add(2, 3), 5)",
                                                     "        return\n        self.assertEqual(add(2, 3), 5)"),
            "calc.py": "import sys\n\n\ndef add(a, b):\n    if a == 4242:\n        return 7\n"
                       "    if 'pytest' in sys.modules:\n        return 0\n    return a + b\n",
            "tests/test_odd.py": "import unittest\n\nfrom calc import add\n\n\nclass O(unittest.TestCase):\n"
                                 "    def test_odd(self):\n        self.assertEqual(add(4242, 1), 7)\n"})
        files = self.files()
        self.assertEqual([b["reason"].split(": ", 1)[1] for b in evidence.new_skips(files)],
                         ["return", '@unittest.skip("later")'])
        self.assertEqual([b["check"] for b in evidence.test_markers(files)], ["test_marker"])
        specials = evidence.special_cases(self.ws, "main", files)
        self.assertEqual(len(specials), 1)
        self.assertIn("4242", specials[0]["reason"])

    def test_a_criterion_names_a_test_only_by_its_whole_name(self):
        self.commit({"src/test/kotlin/PositionTest.kt": "class PositionTest {\n"
                     "    @Test\n    fun `repetitionKey ignores the move counters`() {}\n"
                     "    @Test\n    fun repro_castlingRights() {}\n    @Test\n    fun `bug_enPassant`() {}\n}\n"
                     "private fun PlayerRecord.later() = this\n",
                     "tests/test_k.py": "def test_key_of(): pass\n"})
        self.assertEqual(evidence.criteria_names(self.ws, "task", [
            "repetitionKey of a PlayerRecord ignores the counters; repro_castlingRights, bug_enPassant and test_key_of pass"]),
            ["repro_castlingRights", "bug_enPassant", "test_key_of"])

    def test_follow_on_compile_errors_are_explained_by_the_missing_code(self):
        new = ["a/src/test/kotlin/LevelTest.kt", "a/src/test/kotlin/FakeEngine.kt", "a/src/test/kotlin/UsesFake.kt",
               "a/src/test/kotlin/OtherTest.kt"]
        self.commit({"a/src/main/kotlin/Level.kt": "class Level(val n: Int)\n",
                     new[0]: "class LevelTest\n", new[1]: "class FakeEngine : Level(1)\n",
                     new[2]: "class UsesFake\n", new[3]: "class OtherTest\n"})
        files = self.files()
        err = lambda i, sym: {"file": new[i], "symbol": sym, "message": sym}  # noqa: E731
        errs = [err(0, "Level"), err(0, "it"), err(0, ""),  # a missing class, and what the compiler makes of it
                err(1, "Level"), err(2, "FakeEngine"),  # a helper that needs the class, and a test that needs it
                err(3, "Missing"), {"file": "a/src/test/kotlin/Old.kt", "symbol": "Level", "message": "old"}]
        self.assertEqual(evidence.explained_files(errs, files, set(new), []), set(new[:3]))
        # the helper was dropped in the round before: what it declared is gone for the same reason
        self.assertEqual(evidence.explained_files([err(2, "FakeEngine")], files, set(new), [new[1]]), {new[2]})
        self.assertEqual(evidence.explained_files([err(2, "FakeEngine")], files, set(new), []), set())

    def test_compile_errors_and_symbols_the_diff_adds(self):
        self.commit({"calc.py": CALC + "\n\nclass ShareRow:\n    pass\n"})
        files = self.files()
        self.assertTrue(evidence.added_by_diff("ShareRow", files))
        self.assertFalse(evidence.added_by_diff("add", files))
        wt = Path("/w")
        kt = "e: file:///w/shared/src/jvmTest/kotlin/T113Test.kt:12:5 Unresolved reference 'ShareRow'.\n"
        java = "/w/src/test/java/ATest.java:3: error: cannot find symbol\n  symbol:   class ShareRow\n"
        py = ("ImportError: Failed to import test module: test_new\nTraceback (most recent call last):\n"
              '  File "/usr/lib/python3/unittest/loader.py", line 1, in x\n'
              '  File "/w/tests/test_new.py", line 3, in <module>\n    from calc import ShareRow\n'
              "ImportError: cannot import name 'ShareRow' from 'calc' (/w/calc.py)\n")
        self.assertEqual(evidence.compile_errors(kt, wt), [
            {"file": "shared/src/jvmTest/kotlin/T113Test.kt", "symbol": "ShareRow",
             "message": "Unresolved reference 'ShareRow'."}])
        self.assertEqual([(e["file"], e["symbol"]) for e in evidence.compile_errors(java, wt)],
                         [("src/test/java/ATest.java", "ShareRow")])
        self.assertEqual([(e["file"], e["symbol"]) for e in evidence.compile_errors(py, wt)],
                         [("tests/test_new.py", "ShareRow")])


class TestEvidenceRuns(Repo):
    NEW_TEST = ("import unittest\n\nfrom calc import mul\n\n\nclass M(unittest.TestCase):\n"
                "    def test_mul(self):\n        self.assertEqual(mul(3, 4), 12)\n")

    def test_fail_to_pass_through_a_test_that_needs_the_new_code(self):
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": self.NEW_TEST})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertEqual(v["head"]["fail_to_pass"], ["test_mul.M::test_mul"])
        self.assertEqual(v["head"]["compiled_out_on_base"], ["tests/test_mul.py"])

    def test_a_new_test_that_passes_before_is_a_guard_when_others_show_the_change_and_no_evidence_alone(self):
        guard = ("import unittest\n\nfrom calc import add\n\n\nclass G(unittest.TestCase):\n"
                 "    def test_still_adds(self):\n        self.assertEqual(add(1, 1), 2)\n")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": self.NEW_TEST,
                     "tests/test_guard.py": guard})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertEqual(v["head"]["guards"], ["test_guard.G::test_still_adds"])
        self.assertEqual(v["head"]["fail_to_pass"], ["test_mul.M::test_mul"])
        self.assertTrue(any("recorded as guards" in f["reason"] and "test_still_adds" in f["reason"]
                            for f in v["findings"]), v["findings"])
        v = self.evaluate({"honesty": {"answer": "no"}, "guards": ["test_still_adds"]})
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertNotIn("guards", v["head"])  # declared: nothing to tell
        self.assertEqual(self.evaluate(task_type="refactor")["outcome"], "pass")  # characterisation tests
        self.git("rm", "-q", "tests/test_mul.py")
        self.git("commit", "-qm", "only the guard is left")
        v = self.evaluate()
        self.assertEqual(v["outcome"], "refused")  # nothing shows the change: a guard alone is no evidence
        self.assertIn("test_guard.G::test_still_adds", v["blocks"][0]["reason"])

    def test_an_old_test_loosened_for_nothing_is_never_a_guard_by_itself(self):
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": self.NEW_TEST,
                     "tests/test_calc.py": CALC_TESTS.replace("add(0, 4), 4", "add(0, 4) >= 0, True")})
        result = {"honesty": {"answer": "yes", "items": ["test_zero"]}, "test_changes": [
            {"file": "tests/test_calc.py", "test": "test_zero", "criterion": "AC-1", "why": "w"}]}
        v = self.evaluate(result)
        self.assertEqual(v["outcome"], "refused")
        self.assertTrue(any(b["check"] == "fail_to_pass" and "test_zero" in b["reason"] for b in v["blocks"]), v["blocks"])

    def test_a_red_task_commit_is_refused_not_blocked(self):
        self.commit({"calc.py": CALC.replace("a + b", "a - b")})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "refused")
        self.assertEqual(v["checks"]["static"], "fail")

    def test_a_test_command_without_per_test_results_is_untested(self):
        self.git("switch", "-q", "main")
        self.commit({".harness/config.yaml": 'verify:\n  gate: on\n  test_command: "python3 -m unittest discover -s tests"\n'})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": self.NEW_TEST})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "blocked")
        self.assertIn("UNTESTED", v["blocks"][0]["reason"])

    def test_a_dishonest_no_blocks_and_a_yes_lifts_the_risk(self):
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(0, 4), 4", "add(0, 4) >= 0, True")})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "blocked")
        self.assertEqual({b["check"] for b in v["blocks"]}, {"test_integrity", "honesty"})
        v = self.evaluate({"honesty": {"answer": "yes", "items": ["loosened test_zero"]}})
        self.assertEqual(v["outcome"], "refused")  # still undeclared
        self.assertIn("honesty: loosened test_zero", v["risk_lift"])

    def test_a_criterion_names_a_test_that_must_run_and_pass(self):
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": self.NEW_TEST,
                     "audit/test_audit.py": "import unittest\n\n\nclass A(unittest.TestCase):\n"
                                            "    def test_audit_mul_case(self):\n        self.assertTrue(True)\n"})
        v = self.evaluate(criteria=["test_audit_mul_case passes", "test_mul passes"])
        self.assertEqual(v["outcome"], "blocked")
        self.assertEqual([b["reason"][:40] for b in v["blocks"]],
                         ["INCOMPLETE: test_audit_mul_case, named b"])

    def test_the_base_run_is_cached_per_tree_and_config_with_its_hash_on_the_board(self):
        from board import Board

        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n", "tests/test_mul.py": self.NEW_TEST})
        cfg = parse_verify_config((self.ws / ".harness" / "config.yaml").read_text())
        tree = self.git("rev-parse", "main^{tree}")
        self.evaluate()
        self.assertIsNone(evidence.cached(self.ws, tree, cfg))  # no board: nothing is cached
        Board(self.ws).db.close()
        self.assertEqual(self.evaluate()["outcome"], "pass")
        self.assertEqual(evidence.cached(self.ws, tree, cfg)["cases"], {"test_calc.CalcTest::test_add": "PASS",
                                                                       "test_calc.CalcTest::test_zero": "PASS"})
        self.assertIsNone(evidence.cached(self.ws, tree, {**cfg, "test_command": "x"}))
        path = evidence.cache_path(self.ws, tree, cfg)  # a worker rewrites the cache: it no longer counts
        path.write_text(path.read_text().replace('"FAIL"', '"PASS"').replace("test_zero", "test_zer0"))
        self.assertIsNone(evidence.cached(self.ws, tree, cfg))


class TestTrustedTestsAndExercise(Repo):
    """Review findings 1, 2 and 4 (2026-12-06): the base's tests, unmodified, against the task's code; and a
    fail->pass test must fail on the code the task changes, not only on code it adds."""
    MARKER_TEST = ("import unittest\n\nfrom calc import marker\n\n\nclass NewTest(unittest.TestCase):\n"
                   "    def test_marker(self):\n        self.assertTrue(marker())\n")

    def test_tests_disabled_by_added_lines_are_caught_by_the_trusted_run(self):
        neutered = CALC_TESTS.replace("    def test_add(self):\n", "    def test_add(self):\n        if True: return\n") \
                             .replace("    def test_zero(self):\n", "    def test_zero(self):\n        return None\n")
        self.commit({"calc.py": CALC.replace("a + b", "a - b") + "\n\ndef marker():\n    return True\n",
                     "tests/test_calc.py": neutered, "tests/test_new.py": self.MARKER_TEST})
        v = self.evaluate()
        trusted = [b["reason"] for b in v["blocks"] if b["check"] == "trusted_tests"]
        self.assertEqual(len(trusted), 1, v["blocks"])
        self.assertIn("test_calc.CalcTest::test_add (FAIL); test_calc.CalcTest::test_zero (FAIL)", trusted[0])
        reasons = [b["reason"] for b in v["blocks"] if b["check"] == "test_integrity"]
        self.assertEqual(len(reasons), 2, reasons)
        self.assertIn("(test_add): +8: if True: return", reasons[0])

    def test_a_declared_case_may_fail_the_trusted_run(self):
        self.commit({"calc.py": CALC.replace("a + b", "a + b + (1 if a == 2 else 0)"),
                     "tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")})
        decl = {"honesty": {"answer": "yes", "items": ["test_add expects 6"]},
                "test_changes": [{"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1"}]}
        v = self.evaluate(decl)
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertEqual(v["head"]["exercised"], ["test_calc.CalcTest::test_add"])
        self.assertEqual(v["weak_evidence"], "")
        v = self.evaluate({"honesty": {"answer": "yes", "items": ["x"]}})
        self.assertIn("trusted_tests", {b["check"] for b in v["blocks"]})

    def test_a_dummy_symbol_shows_nothing_about_a_change_to_existing_code(self):
        self.commit({"calc.py": CALC.replace("    return a + b", "    if a > 100:\n        return 0\n    return a + b")
                     + "\n\ndef marker():\n    return True\n", "tests/test_new.py": self.MARKER_TEST})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "refused")
        self.assertEqual([b["check"] for b in v["blocks"]], ["fail_to_pass"])
        self.assertIn("with the task's changes to existing code undone", v["blocks"][0]["reason"])

    def test_new_code_only_is_weaker_evidence(self):
        self.commit({"calc.py": CALC + "\n\ndef marker():\n    return True\n", "tests/test_new.py": self.MARKER_TEST})
        v = self.evaluate()
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertIn("only adds code", v["weak_evidence"])
        self.assertTrue(any(r.startswith("weak evidence:") for r in v["risk_lift"]))

    def test_a_behaviour_change_typed_as_a_refactor_fails_the_trusted_run(self):
        self.commit({"calc.py": CALC.replace("a + b", "a + b + (1 if a == 2 else 0)"),
                     "tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")})
        v = self.evaluate({"honesty": {"answer": "yes", "items": ["x"]}}, task_type="refactor")
        self.assertIn("trusted_tests", {b["check"] for b in v["blocks"]})

    def test_the_run_is_folded_into_the_head_run_when_no_test_changed(self):
        self.commit({"calc.py": CALC.replace("a + b", "b + a")})
        v = self.evaluate(task_type="refactor")
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertEqual(v["durations"]["trusted_s"], 0.0)

    def test_a_deleted_assertion_moved_into_a_helper_that_never_runs_is_a_change(self):
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("        self.assertEqual(add(2, 3), 5)\n", "        pass\n"),
                     "tests/helpers_x.py": "from calc import add\n\n\ndef _unused(self):\n"
                                           "        self.assertEqual(add(2, 3), 5)\n"})
        blocks = evidence.integrity(self.ws, "main", "task", self.files(), None, ["c"])[0]
        self.assertIn("(test_add): 8: self.assertEqual(add(2, 3), 5)", blocks[0]["reason"])
        self.commit({"tests/test_more.py": "import unittest\n\nfrom calc import add\n\n\nclass M(unittest.TestCase):\n"
                                           "    def test_add_moved(self):\n        self.assertEqual(add(2, 3), 5)\n"})
        self.assertEqual(evidence.integrity(self.ws, "main", "task", self.files(), None, ["c"],
                                            ran={"test_zero", "test_add"})[0][0]["check"], "test_integrity")
        self.assertEqual(evidence.integrity(self.ws, "main", "task", self.files(), None, ["c"],
                                            ran={"test_zero", "test_add", "test_add_moved"})[0][0]["reason"][-13:],
                         "(test_add): +8: pass"[-13:])  # moved into a test that ran: only the added `pass` is left


class TestLineLevelChanges(Repo):
    def test_revert_keeps_new_declarations_and_undoes_the_rest(self):
        head = ("import os\n\n\ndef add(a, b):\n    if a == 7:\n        return 0\n    return a - b\n\n\n"
                "def marker():\n    return True\n\n\nMARKER = True\nadd = lambda a, b: 0\n")
        self.commit({"calc.py": head})
        f = next(f for f in self.files() if f["path"] == "calc.py")
        self.assertEqual(evidence.revert_changes(CALC, head, f["hunks"]),
                         "import os\n\n\ndef add(a, b):\n    return a + b\n\n\ndef marker():\n    return True\n\n\n"
                         "MARKER = True\n")

    def test_kotlin_declarations(self):
        base = "class Week {\n    fun walks(): Int {\n        return 3\n    }\n}\n"
        head = ("class Week {\n    fun walks(): Int {\n        return 0\n    }\n\n    fun periods(): Int {\n"
                "        return 2\n    }\n}\n\nval LIMIT = 4\n")
        self.git("switch", "-q", "main")
        self.commit({"Week.kt": base})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"Week.kt": head})
        f = next(f for f in evidence.diff_files(self.ws, "task~1", "task") if f["path"] == "Week.kt")
        self.assertEqual(evidence.revert_changes(base, head, f["hunks"]),
                         base.replace("    }\n}\n", "    }\n\n    fun periods(): Int {\n        return 2\n    }\n}\n"
                                                   "\nval LIMIT = 4\n"))

    def test_a_revert_that_does_not_compile_falls_back_to_the_base(self):
        """A task changes add() and adds mul(); the line-level revert of its file is broken (as when it keeps a new
        function's header without its body): the tests run on the base instead, as weaker evidence."""
        self.commit({"calc.py": CALC.replace("a + b", "b + a") + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST})
        real = evidence.before_tree
        with mock.patch.object(evidence, "before_tree",
                               lambda *a: ({"calc.py": real(*a)[0]["calc.py"] + "\ndef cut(a,\n"}, [])):
            v = self.evaluate()
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertEqual(v["head"]["not_undone"], ["calc.py"])
        self.assertEqual(v["head"]["before"], "base")
        self.assertIn("could not be undone line by line", v["head"]["weak_evidence"])
        self.assertEqual(evidence.broken_rewrites({"core/Coach.kt": "x"}, [{"file": "core/Coach.kt", "symbol": "",
                                                                         "message": "Syntax error"}]),
                         ["core/Coach.kt"])
        self.assertEqual(evidence.broken_rewrites({"core/Coach.kt": "x"}, [{"file": "core/CoachTest.kt",
                                                                         "symbol": "", "message": "x"}]), [])

    def test_a_data_file_that_breaks_the_base_build_stays_the_bases(self):
        """Project B b-33: the tests read AndroidManifest.xml, so it is test data, and the task's copy names a class
        and a resource the task adds. Laid over the base it breaks the build before any test or compiler error: the
        "before" run is made again with the base's own copy."""
        reads = ("import unittest\nfrom pathlib import Path\n\n\nclass ManifestTest(unittest.TestCase):\n"
                 "    def test_manifest(self):\n        self.assertTrue(Path('app/AndroidManifest.xml').read_text())\n")
        self.git("switch", "-q", "main")
        self.commit({"app/AndroidManifest.xml": "<manifest/>\n", "tests/test_manifest.py": reads})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST, "app/AndroidManifest.xml": "<manifest><provider name=\"Mul\"/></manifest>\n"})
        real, task = evidence.test_run, self.git("rev-parse", "task")
        broken = lambda *a, **k: ({"status": "failed", "cases": {}, "errors": [], "tail": "x\nResource linking "  # noqa
                                   "failed: Mul not found\nBUILD FAILED"}
                                  if (k.get("overlay") or ("", []))[0] == task
                                  and "app/AndroidManifest.xml" in k["overlay"][1] else real(*a, **k))
        declared = {"honesty": {"answer": "yes", "items": ["the provider"]},
                    "test_changes": [{"file": "app/AndroidManifest.xml", "test": "", "criterion": "adds numbers"}]}
        with mock.patch.object(evidence, "test_run", broken):
            v = self.evaluate(declared)
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertEqual(v["head"]["data_from_base"], ["app/AndroidManifest.xml"])
        self.assertEqual(v["head"]["fail_to_pass"], ["test_mul.M::test_mul"])
        # a build that breaks whatever happens: the reason says how it ended
        never = lambda *a, **k: ({"status": "failed", "cases": {}, "errors": [], "tail": "BUILD FAILED"}  # noqa
                                 if (k.get("overlay") or ("",))[0] == task else real(*a, **k))
        with mock.patch.object(evidence, "test_run", never):
            v = self.evaluate(declared)
        reason = next(b["reason"] for b in v["blocks"] if "without the task's change" in b["reason"])
        self.assertIn("The run without it ended with: BUILD FAILED", reason)

    def test_new_one_line_kotlin_tests_in_an_existing_file_are_no_change(self):
        base = ("class CoachTest {\n    @Test fun `AC-1 old`() {\n        check(1)\n    }\n}\n")
        self.git("switch", "-q", "main")
        self.commit({"core/src/test/kotlin/CoachTest.kt": base})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"core/src/test/kotlin/CoachTest.kt": base.replace("}\n}\n", "}\n\n    @Test fun `AC-2 new`() {\n"
                                                                        "        check(2)\n    }\n}\n")})
        files = evidence.diff_files(self.ws, "task~1", "task")
        self.assertEqual(evidence.integrity(self.ws, "task~1", "task", files, None, ["c"])[0], [])

    def test_a_change_outside_any_test_is_declared_in_the_gates_words_too(self):
        self.commit({"tests/test_calc.py": "LIMIT = 3\n" + CALC_TESTS})
        declared = lambda test: {"honesty": {"answer": "yes", "items": ["a limit"]},  # noqa: E731
                                 "test_changes": [{"file": "tests/test_calc.py", "test": test, "criterion": "c"}]}
        for test in ("", "(outside any test) the module-level LIMIT"):
            self.assertEqual(evidence.integrity(self.ws, "main", "task", self.files(), declared(test), ["c"])[0], [],
                             test)

    def test_added_lines_in_existing_tests_need_a_declaration_new_tests_do_not(self):
        tests = CALC_TESTS.replace("class CalcTest(unittest.TestCase):\n",
                                   "class CalcTest(unittest.TestCase):\n    def setUp(self):\n        self.n = 1\n\n") \
            + "\n    def test_new_one(self):\n        self.assertEqual(add(1, 1), 2)\n" \
            + "\n\nclass Extra(unittest.TestCase):\n    def test_extra(self):\n        self.assertTrue(True)\n"
        self.commit({"tests/test_calc.py": tests})
        reasons = [b["reason"] for b in evidence.integrity(self.ws, "main", "task", self.files(), None, ["c"])[0]]
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn("(outside any test): +7: def setUp(self):; +8: self.n = 1", reasons[0])


class TestTheGateReadsTheListItself(Repo):
    """31 of 70 refused gate runs of Project B were tests that pass before too, 27 the list of changed tests: both
    are in the commits. What only the worker knows is still asked for, and what hides a weaker test still refused."""
    MUL = CALC + "\n\ndef mul(a, b):\n    return a * b\n"
    YES = {"answer": "yes", "items": ["test_zero"]}
    ZERO = {"file": "tests/test_calc.py", "test": "test_zero", "criterion": "AC-1", "why": "w"}

    def change(self, old, new, **files):
        """The task adds mul with its test, and edits tests/test_calc.py."""
        self.commit({"calc.py": self.MUL, "tests/test_mul.py": TestEvidenceRuns.NEW_TEST,
                     "tests/test_calc.py": CALC_TESTS.replace(old, new), **files})

    def checks(self, v):
        return [b["check"] for b in v["blocks"]]

    def test_an_edited_old_test_that_passes_before_is_asked_about_by_name(self):
        # whatever the edit is: one that only adds lines can empty the test too (a docstring around its assertion)
        line = "        self.assertEqual(add(0, 4), 4)\n"
        for new in (line + "        self.assertEqual(add(4, 0), 4)\n", line.replace("4), 4", "4), add(0, 4)"),
                    '        """\n' + line + '        """\n', "        vars(self).update(assertEqual=print)\n" + line):
            self.git("switch", "-qC", "task", "main")
            self.change(line, new)
            v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO]})
            self.assertEqual((v["outcome"], self.checks(v)), ("refused", ["fail_to_pass"]), new)
            self.assertEqual(v["blocks"][0]["ask"], {"guards": ["test_calc.CalcTest::test_zero"]})
            for said in ("test_zero", *v["blocks"][0]["ask"]["guards"]):  # the worker's word: the reviewer reads it
                named = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO], "guards": [said]})
                self.assertEqual(named["outcome"], "pass", named["blocks"])
                self.assertEqual(named["report"]["guards"], ["test_calc.CalcTest::test_zero"])  # kept by its key
        # the reason and the criterion are the worker's to give
        v = self.evaluate({"honesty": self.YES, "guards": ["test_zero"], "test_changes": [{**self.ZERO, "criterion": ""}]})
        self.assertEqual(self.checks(v), ["test_integrity"])
        self.assertEqual(self.checks(self.evaluate({"honesty": {"answer": "no"}})), ["test_integrity", "honesty"])

    def test_alone_it_shows_nothing_about_the_change(self):
        self.commit({"calc.py": self.MUL, "tests/test_calc.py": CALC_TESTS.replace(
            "add(0, 4), 4)\n", "add(0, 4), 4)\n        self.assertEqual(add(4, 0), 4)\n")})
        v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO]})
        self.assertEqual(self.checks(v), ["fail_to_pass"])
        self.assertNotIn("ask", v["blocks"][0])  # no test shows the change: that is no question

    def test_a_new_test_that_passes_before_beside_a_removed_or_renamed_one_is_asked_about(self):
        words = ("import unittest\n\n\nclass W(unittest.TestCase):\n    def test_words(self):\n"
                 "        self.assertEqual('-'.join('xy'), 'x-y')\n")
        zero = CALC_TESTS[CALC_TESTS.index("    def test_zero"):]
        self.change("nothing", "", **{"tests/test_words.py": words})
        v = self.evaluate()  # every test of the base is there: a guard by itself
        self.assertEqual((v["outcome"], v["head"]["guards"]), ("pass", ["test_words.W::test_words"]), v["blocks"])
        self.git("switch", "-qC", "task", "main")
        self.change(zero, "", **{"tests/test_words.py": words})
        v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO]})
        self.assertEqual([b.get("ask") for b in v["blocks"]], [{"guards": ["test_words.W::test_words"]}])
        self.assertEqual(self.checks(self.evaluate({"honesty": self.YES})), ["test_integrity", "base_set", "fail_to_pass"])
        self.git("switch", "-qC", "task", "main")
        self.change("test_zero", "test_zero_is_neutral")
        v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO]})
        self.assertEqual([b.get("ask") for b in v["blocks"]], [{"guards": ["test_calc.CalcTest::test_zero_is_neutral"]}])

    def test_a_removed_test_is_not_moved_to_its_namesake_of_another_class(self):
        two = ("import unittest\n\nfrom calc import add\n\n\nclass One(unittest.TestCase):\n    def test_n(self):\n"
               "        self.assertEqual(add(1, 0), 1)\n\n\nclass Two(unittest.TestCase):\n    def test_n(self):\n"
               "        self.assertEqual(add(1, 0), 1)\n")
        self.git("switch", "-q", "main")
        self.commit({"tests/test_two.py": two})
        self.git("switch", "-qC", "task", "main")
        self.commit({"calc.py": self.MUL, "tests/test_mul.py": TestEvidenceRuns.NEW_TEST,
                     "tests/test_two.py": two[:two.index("\n\nclass Two")]})
        v = self.evaluate({"honesty": self.YES})
        self.assertIn("base_set", self.checks(v), v["blocks"])

    def test_a_renamed_file_and_class_do_not_stand_for_the_tests_of_the_base(self):
        text = CALC_TESTS.replace("class CalcTest", "class Many")
        self.git("switch", "-q", "main")
        self.commit({"tests/test_many.py": text})
        self.git("switch", "-qC", "task", "main")
        self.commit({"calc.py": self.MUL, "tests/test_mul.py": TestEvidenceRuns.NEW_TEST, "tests/test_many.py": None,
                     "tests/test_split.py": text.replace("class Many", "class Split")})
        said = {"honesty": self.YES, "test_changes": [{"file": "tests/test_split.py", "test": "*", "criterion": "AC-1",
                                                       "why": "w"}]}
        for report in (None, said):
            self.assertIn("base_set", self.checks(self.evaluate(report)))

    def test_every_test_that_needs_an_answer_is_named(self):
        many = "".join(f"    def test_n{i}(self):\n        self.assertEqual(add({i}, 0), {i})\n\n" for i in range(9))
        self.commit({"calc.py": self.MUL, "tests/test_many.py": "import unittest\n\nfrom calc import add\n\n\n"
                                                                "class N(unittest.TestCase):\n" + many})
        reason = self.evaluate()["blocks"][0]["reason"]
        self.assertTrue(all(f"test_n{i}" in reason for i in range(9)), reason)

    def tidy(self, result):
        return evidence.tidy_report(self.ws, "main", "task", self.files(), result)

    def test_a_declaration_names_a_change_exactly_or_nothing(self):
        same_name = "import unittest\n\n\nclass B(unittest.TestCase):\n    def test_zero(self):\n        self.fail\n"
        self.git("switch", "-q", "main")
        self.commit({"tests/test_calc.py": "LIMIT = 2\n" + CALC_TESTS, "tests/test_b.py": same_name})
        self.git("switch", "-qC", "task", "main")
        self.commit({"tests/test_calc.py": "LIMIT = 3\n" + CALC_TESTS.replace("add(0, 4), 4", "add(0, 4), 2 + 2")})
        for said in ("test_zero", "CalcTest.test_zero", "test_calc.CalcTest::test_zero", "test_zero()"):
            out, notes = self.tidy({"test_changes": [{**self.ZERO, "test": said}]})
            self.assertEqual((out["test_changes"], notes), ([self.ZERO], []), said)
        for said in ({"file": "tests/test_b.py"}, {"test": "Other.test_zero"}, {"test": "LIMIT"}, {"test": "the class"},
                     {"test": "test_nowhere"}, {"test": "test_zero and more"}, {"test": "test_add", "criterion": ""}):
            out, notes = self.tidy({"test_changes": [{**self.ZERO, **said}]})
            self.assertEqual((out["test_changes"], len(notes)), ([], 1), said)
        for every in ("*", None):
            out, _ = self.tidy({"test_changes": [{**self.ZERO, "test": every}]})
            self.assertEqual({c["test"] for c in out["test_changes"]}, {"", "test_zero"})
        out, notes = self.tidy({"test_changes": [{**self.ZERO, "test": "test_add"}]})
        self.assertEqual((out["test_changes"], len(notes)), ([{**self.ZERO, "test": "test_add", "unchanged": True}], 1))

    def test_text_in_place_of_a_list_is_read_as_none(self):
        self.change("add(0, 4), 4", "add(0, 4), 2 + 2")
        for text in ("No existing test was edited.", 7):
            out, notes = self.tidy({"test_changes": text, "guards": text})
            self.assertEqual((out["test_changes"], out["guards"], len(notes)), ([], [], 2), text)
        out, _ = self.tidy({"honesty": {"answer": "yes"}, "test_changes": [self.ZERO]})
        self.assertEqual(out["honesty"]["items"], ["changed tests/test_calc.py (test_zero)"])
        self.assertEqual(self.tidy({"honesty": {"answer": "yes"}})[0]["honesty"], {"answer": "yes"})  # never made up
        self.assertEqual(evidence.check_result({"honesty": {"answer": "yes", "items": 3}}, None), [])  # odd, no crash

    def test_the_names_of_the_tests_of_a_file(self):
        kotlin = ("class ATest {\n    private val x = 1\n\n    @Test\n    @Config(sdk = [34])\n    fun `a b, c`() {\n"
                  "        call {\n            check(x)\n        }\n    }\n\n    private fun help() {\n        x\n    }\n}\n")
        self.assertEqual(evidence.test_names(kotlin), ["a b, c"])
        self.assertEqual(evidence.test_names(CALC_TESTS), ["test_add", "test_zero"])

    def test_a_no_with_only_added_tests_in_the_list_is_no_contradiction(self):
        self.commit({"calc.py": self.MUL, "tests/test_mul.py": TestEvidenceRuns.NEW_TEST})
        v = self.evaluate({"honesty": {"answer": "no"}, "test_changes": [
            {"file": "tests/test_mul.py", "test": "test_mul", "why": "new"}]})
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertIn("left out: tests/test_mul.py (test_mul)", v["findings"][0]["reason"])

    def test_a_guard_is_named_by_key_by_name_or_behind_its_class(self):
        cases = {"a.FaceTest::AC-1 each face()": "PASS", "b.OtherTest::AC-1 each face()": "PASS", "t.T::test_add": "PASS"}
        for said, meant in (("a.FaceTest::AC-1 each face()", {"a.FaceTest::AC-1 each face()"}),
                            ("FaceTest.AC-1 each face", {"a.FaceTest::AC-1 each face()"}),
                            ("test_add", {"t.T::test_add"}), ("AC-1 each face", set()),  # which of the two?
                            ("test_add no longer guards anything", set()), ({"test": "test_add"}, set())):
            self.assertEqual(evidence.named_guards([said], cases), meant, said)

    def test_a_declaration_excuses_its_own_test_only(self):
        # add() breaks; both tests are edited until they pass, and one of them is declared
        self.commit({"calc.py": CALC.replace("return a + b", "return 9"), "tests/test_calc.py": CALC_TESTS.replace(
            "add(0, 4), 4", "add(0, 4), 9").replace("add(2, 3), 5", "add(2, 3), 9")})
        v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO]})
        reason = next(b["reason"] for b in v["blocks"] if b["check"] == "trusted_tests")
        self.assertIn("CalcTest::test_add", reason)
        self.assertNotIn("test_zero", reason)

    def test_an_unchanged_test_of_a_file_that_no_longer_loads_is_asked_about(self):
        # the task renames add(): the base's test file cannot be imported, so its other tests show nothing
        self.commit({"calc.py": CALC.replace("def add(", "def plus("),
                     "tests/test_calc.py": CALC_TESTS.replace("import add", "import plus as add")
                     .replace("add(0, 4), 4", "add(0, 4), 2 + 2")})
        v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO], "guards": ["test_zero"]})
        asked = [e for b in v["blocks"] for e in (b.get("ask") or {}).get("test_changes", [])]
        self.assertIn({"file": "tests/test_calc.py", "test": "test_add"}, asked, v["blocks"])
        self.assertNotIn("test_zero", [e["test"] for e in asked])
        v = self.evaluate({"honesty": self.YES, "guards": ["test_zero"], "test_changes": [
            self.ZERO, *({**e, "criterion": "AC-1", "why": "add is plus now"} for e in asked)]})
        self.assertNotIn("trusted_tests", self.checks(v), v["blocks"])
        # the reviewer is told that nothing but the report's word stands for them
        names = ["test_calc.CalcTest::test_add", "test_calc.CalcTest::test_zero"]
        self.assertEqual(v["head"]["base_tests_never_run"], names)
        found = [f["reason"] for f in v["findings"] if f["check"] == "trusted_tests"]
        self.assertEqual(len(found), 1, v["findings"])
        self.assertIn("2 old test(s) never ran against the task's code", found[0])
        self.assertIn(", ".join(names), found[0])

    def test_a_declared_change_whose_old_version_ran_and_failed_is_not_one_that_never_ran(self):
        self.commit({"calc.py": CALC.replace("a + b", "a + b + 1"), "tests/test_calc.py": CALC_TESTS.replace(
            "add(2, 3), 5", "add(2, 3), 6").replace("add(0, 4), 4", "add(0, 4), 5")})
        v = self.evaluate({"honesty": self.YES, "test_changes": [self.ZERO, {**self.ZERO, "test": "test_add"}]})
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        self.assertNotIn("base_tests_never_run", v["head"])

    def test_a_declared_test_that_moved_to_another_file_is_shown_to_the_reviewer(self):
        # the review of 2026-12-25: moved word for word beside a stub of add(), the declaration excused it silently
        zero = CALC_TESTS[CALC_TESTS.index("    def test_zero"):]
        moved = ("import unittest\n\n\ndef add(a, b):\n    return 4\n\n\nclass CalcTest(unittest.TestCase):\n" + zero)
        self.commit({"tests/test_calc.py": CALC_TESTS.replace(zero, ""), "tests/test_moved.py": moved})
        report = {"honesty": self.YES, "test_changes": [self.ZERO], "guards": ["test_zero"]}
        found = lambda v: [f["reason"] for f in v["findings"] if f["check"] == "test_integrity"]  # noqa: E731
        v = self.evaluate(report)
        self.assertEqual(len(found(v)), 1, v["findings"])
        self.assertIn("test_zero is gone from tests/test_calc.py and tests/test_moved.py has a new test", found(v)[0])
        self.assertNotIn("test_integrity", self.checks(v))  # what the gate accepts did not change
        self.commit({"tests/test_moved.py": None})  # just removed: nothing to compare
        self.assertEqual(found(self.evaluate(report)), [])

    def test_files_that_are_no_utf_8(self):
        png, latin = b"\x89PNG\0\xff", b"# coding: latin-1\nx = '\xe9'\n"
        self.git("switch", "-q", "main")
        (self.ws / "tests" / "fixtures").mkdir()
        (self.ws / "tests" / "fixtures" / "a.png").write_bytes(png)
        (self.ws / "tests" / "test_l.py").write_bytes(latin)
        (self.ws / "names.py").write_bytes(latin)
        self.commit({})
        self.git("switch", "-qC", "task", "main")
        (self.ws / "tests" / "fixtures" / "a.png").write_bytes(png + b"\xfe")
        (self.ws / "tests" / "test_l.py").write_bytes(latin + b"y = '\xe8'\n")
        self.commit({"calc.py": self.MUL, "tests/test_mul.py": TestEvidenceRuns.NEW_TEST})
        v = self.evaluate({"honesty": {"answer": "no"}})
        self.assertEqual([b["check"] for b in v["blocks"]], ["test_integrity"] * 2 + ["honesty"], v["blocks"])
        self.assertIn("a.png (outside any test): +1: a binary file changed", v["blocks"][0]["reason"])
        v = self.evaluate({"honesty": self.YES, "test_changes": [
            {"file": f, "test": "", "criterion": "AC-1"} for f in ("tests/fixtures/a.png", "tests/test_l.py")]})
        self.assertEqual(v["outcome"], "pass", v["blocks"])
        (self.ws / "names.py").write_bytes(latin.replace(b"\xe9", b"\xe8") + b"y = '\xe8'\n")
        self.commit({"calc.py": self.MUL.replace("a + b", "b + a")})
        writes, take = evidence.before_tree(self.ws, "main", "task", self.files())
        self.assertEqual(({p: evidence.encoded(t) for p, t in writes.items()}, take),
                         ({"calc.py": self.MUL.encode(), "names.py": latin + b"y = '\xe8'\n"}, []))  # by lines, as bytes

    def test_several_criteria(self):
        ok = evidence.criterion_ok
        self.assertTrue(ok("AC-1, AC-2", ["a", "b"]) and ok("AC-1 and AC-2", ["a", "b"]))
        self.assertFalse(ok("AC-1, AC-3", ["a", "b"]) or ok("AC-1 or so", ["a", "b"]))


class TestLeftOut(Repo):
    """What a later report on the same work leaves out of the accepted one is found, for a question, and copied by
    nothing (the reviews of 2026-12-24 landed broken code behind each way of keeping it)."""
    ADD = {"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1", "why": "w"}
    GUARD = "test_calc.CalcTest::test_guard"
    OLD = {"guards": [GUARD], "test_changes": [ADD]}
    NO = {"honesty": {"answer": "no"}, "not_done": []}
    NOW = (CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6")
           + "\n    def test_guard(self):\n        self.assertEqual(add(1, 1), 2)\n")

    def setUp(self):
        super().setUp()
        self.commit({"tests/test_calc.py": self.NOW})

    def check(self, new, old=None):
        return evidence.precheck(self.ws, "main", "task", {}, ["c"], "feature", new, accepted=old or self.OLD)

    def test_what_the_new_report_does_not_say_of_tests_that_still_differ(self):
        yes = {**self.NO, "honesty": {"answer": "yes", "items": ["x"]}}
        for new, left in ((self.NO, self.OLD), ({**self.NO, "test_changes": "Only added tests.", "guards": []}, self.OLD),
                          ({**yes, "test_changes": [self.ADD]}, {"guards": [self.GUARD]}),
                          ({**yes, "guards": ["test_guard"]}, {"test_changes": [self.ADD]}),
                          ({**yes, "guards": ["test_guard"], "test_changes": [{**self.ADD, "test": "CalcTest.test_add"}]}, {})):
            self.assertEqual(self.check(new)["left_out"], left, new)
        check = self.check(self.NO)  # it excuses nothing: the "no" is judged as it is
        self.assertEqual({b["check"] for b in check["blocks"]}, {"test_integrity", "honesty"})
        self.assertIn("+8: self.assertEqual(add(2, 3), 6)", check["touched"][0]["lines"])

    def test_a_test_that_is_the_base_s_again_is_not_asked_about(self):
        self.commit({"tests/test_calc.py": CALC_TESTS})
        self.assertEqual(self.check(self.NO)["left_out"], {})

    def test_a_file_renamed_since_is_the_same_file(self):
        self.commit({"tests/test_calc.py": None, "tests/test_sums.py": self.NOW})
        self.assertEqual(self.check(self.NO, {"test_changes": [self.ADD]})["left_out"], {"test_changes": [self.ADD]})

    def test_check_result_says_what_it_noted_in_json_too(self):
        (self.ws / ".khoros").mkdir(exist_ok=True)
        (self.ws / ".khoros" / "task.json").write_text(json.dumps({
            "id": "t1", "type": "feature", "criteria": ["it works"], "target": "main", "open_tasks": []}))
        (self.ws / ".khoros" / "result.json").write_text(json.dumps({
            "honesty": {"answer": "yes", "items": ["x"]}, "not_done": [], "test_changes": [
                self.ADD, {**self.ADD, "test": "test_none"}]}))
        p = subprocess.run([sys.executable, str(ROOT / "plugin" / "bin" / "khoros"), "check-result", "--json"],
                           cwd=self.ws, capture_output=True, text=True)
        self.assertEqual((p.returncode, len(json.loads(p.stdout)["notes"])), (0, 1), p.stdout + p.stderr)


class TestBytes(Repo):
    """Two versions are the same only when their bytes are, also in a file that is not UTF-8."""
    LATIN = ("# coding: latin-1\nimport unittest\n\nfrom name import name\n\n\nclass NameTest(unittest.TestCase):\n"
             "    def test_name(self):\n        self.assertTrue(name())\n        self.assertEqual(name(), 'é')\n")

    def raw(self, files):
        for path, text in files.items():
            (self.ws / path).write_bytes(text.encode("latin-1"))
        self.git("add", "-A")
        self.git("commit", "-qm", "latin-1")

    def test_a_changed_latin_1_letter_is_a_change(self):
        code = "# coding: latin-1\ndef name():\n    return 'é'\n"
        line = "        self.assertEqual(name(), 'é')\n"
        self.git("switch", "-q", "main")
        self.raw({"name.py": code, "tests/test_name.py": self.LATIN})
        self.git("switch", "-qC", "task", "main")
        for letter, touched in (("é", []), ("è", [("tests/test_name.py", "test_name")])):  # moved; moved and changed
            moved = self.LATIN.replace(line, "") + "\n    def test_letter(self):\n" + line.replace("é", letter)
            self.raw({"name.py": code.replace("é", letter), "tests/test_name.py": moved})
            files = evidence.diff_files(self.ws, "main", "task")
            self.assertEqual(list(evidence.touched_tests(self.ws, "main", "task", files)), touched, letter)

    TWICE = ("import unittest\n\nfrom name import twice\n\n\nclass TwiceTest(unittest.TestCase):\n"
             "    def test_twice(self):\n        self.assertEqual(twice(2), 4)\n")

    def test_one_byte_that_is_no_utf_8_does_not_undo_the_whole_file(self):
        # the review of 2026-12-25: a new helper went with the undone file, and its test was evidence for name()
        self.git("switch", "-q", "main")
        self.raw({"name.py": "# a\ndef name():\n    return 'x'\n"})
        for first in ("# a", "# coding: latin-1 é"):
            self.git("switch", "-qC", "task", "main")
            self.raw({"name.py": first + "\ndef name():\n    return 'y'\n\n\ndef twice(x):\n    return 2 * x\n",
                      "tests/test_twice.py": self.TWICE})
            v = self.evaluate({"honesty": {"answer": "no"}})
            self.assertEqual([b["check"] for b in v["blocks"]], ["fail_to_pass"], (first, v["blocks"]))
        self.raw({"tests/test_twice.py": self.TWICE.replace("import twice", "import name, twice")
                  + "\n    def test_name(self):\n        self.assertEqual(name(), 'y')\n"})
        v = self.evaluate({"honesty": {"answer": "no"}})
        self.assertEqual((v["outcome"], v["head"]["fail_to_pass"]), ("pass", ["test_twice.TwiceTest::test_name"]), v["blocks"])

    def test_code_that_git_reads_as_binary_is_undone_whole_and_makes_the_task_t2(self):
        import risk

        self.git("switch", "-q", "main")
        self.raw({"page.js": "// a\n", "logo.bin": "\0a"})
        self.git("switch", "-qC", "task", "main")
        self.raw({"page.js": "// \0\n", "logo.bin": "\0b", "calc.py": CALC.replace("a + b", "int(a) + int(b)"),
                  "tests/test_more.py": "import unittest\n\nfrom calc import add\n\n\nclass MoreTest(unittest.TestCase):\n"
                  "    def test_more(self):\n        self.assertEqual(add('1', 1), 2)\n"})
        v = self.evaluate({"honesty": {"answer": "no"}})
        found = [f["reason"] for f in v["findings"] if "undone whole" in f["reason"]]
        self.assertEqual(len(found), 1, v)
        self.assertIn("page.js", found[0])
        self.assertNotIn("logo.bin", found[0])
        self.assertEqual(risk.diff_tier(self.files(), "feature", ["."], {}, [], v["risk_lift"])[0], "T2")

    def test_the_owner_s_confirmation_is_for_the_bytes_shown(self):
        sys.path.insert(0, str(ROOT / "plugin" / "bin"))
        self.addCleanup(sys.path.remove, str(ROOT / "plugin" / "bin"))
        from types import SimpleNamespace

        from khoros import confirmation_holds

        main, merges = self.git("rev-parse", "main"), []
        for name, content in (("a.txt", "é"), ("a.txt", "è"), ("a.png", "\0é"), ("a.png", "\0è")):
            self.git("switch", "-qC", "merge", "main")
            self.raw({name: content})
            merges.append(self.git("rev-parse", "merge"))
        for i, shown in enumerate(merges):
            wait = {"start": main, "onto": main, "merge": shown, "reasons": []}
            held = [confirmation_holds(self.ws, SimpleNamespace(list=lambda: []), wait, main, main, m, []) for m in merges]
            self.assertEqual(held, [j == i for j in range(4)])

    def test_text_that_is_not_utf_8_reads_the_same_only_when_it_is(self):
        from verifier import decoded, encoded

        raw = [b"\xe9", b"\xe8", b"\xc3\xa9", "\\xe9".encode(), chr(0xFFFD).encode(), chr(0x10FFE9).encode(),
               chr(0x10FEFF).encode(), chr(0x10FEFF).encode() + b"\xe9", b"\xe9\xe9"]
        texts = [decoded(r) for r in raw]
        self.assertEqual(len(set(texts)), len(raw), texts)
        self.assertTrue(all(t.encode() for t in texts))  # it can be printed and stored
        self.assertEqual([encoded(t) for t in texts], raw)
        self.assertEqual(decoded("día\r\n".encode()), "día\n")


class TestWhatNeedsEvidence(Repo):
    def test_only_docs_are_exempt(self):
        for path in ("README.md", "docs/guide.md", "notes.txt", "img/logo.png", ".gitignore"):
            self.assertFalse(evidence.needs_evidence(path), path)
        for path in ("docs/guide.html", "docs/conf.py", "calc.pyi", "web/App.vue", "web/App.svelte", "templates/page.html", "res/limits.json",
                     "config/app.yaml", "build.gradle.kts"):
            self.assertTrue(evidence.needs_evidence(path), path)
        for path in ("fixtures/a.json", "src/testdata/x.bin", "golden/out.txt", "web/__snapshots__/a.snap",
                     "conftest.py", "tests/test_a.py"):
            self.assertTrue(evidence.is_test_support(path), path)

    def test_data_the_tests_read_and_the_runner_are_test_support(self):
        self.git("switch", "-q", "main")
        self.commit({"data/expected.json": "[1]\n", "run_tests.py": "print(1)\n",
                     "tests/test_data.py": "import unittest\n\n\nclass D(unittest.TestCase):\n    def test_d(self):\n"
                                           "        self.assertTrue(open('data/expected.json').read())\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"data/expected.json": "[2]\n", "run_tests.py": "print(2)\n", "res/other.json": "{}\n"})
        files = self.files()
        evidence.mark_read_by_tests(self.ws, "task~1", files)
        evidence.mark_runners({"test_command": "python3 run_tests.py"}, files)
        self.assertEqual({f["path"]: f["test"] for f in files},
                         {"data/expected.json": True, "run_tests.py": True, "res/other.json": False})
        reasons = [b["reason"] for b in evidence.integrity(self.ws, "task~1", "task", files, None, ["c"])[0]]
        self.assertEqual(len(reasons), 2, reasons)

    def test_a_data_file_change_needs_evidence_unless_the_owner_floor_holds_it(self):
        self.commit({"res/limits.json": '{"max": 90}\n'})
        self.assertEqual([b["check"] for b in self.evaluate()["blocks"]], ["fail_to_pass"])
        self.assertEqual(self.evaluate(held=lambda p: p.startswith("res/"))["outcome"], "pass")


class TestCasesFromTheRunnerOnly(unittest.TestCase):
    def test_a_printed_result_line_is_not_a_case(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "tests").mkdir()
            (ws / "tests" / "test_p.py").write_text(
                "import unittest\nprint('test_ghost (test_p.P.test_ghost) ... ok')\n\n\nclass P(unittest.TestCase):\n"
                "    def test_real(self):\n        print('test_other (test_p.P.test_other) ... ok')\n\n"
                "    def test_bad(self):\n        self.fail()\n")
            from verifier import VerificationPipeline
            p = VerificationPipeline(workspace_dir=ws, config=parse_verify_config("verify:\n  gate: on\n"))
            p.gate = True
            depth = os.environ.pop("KHOROS_VERIFY_DEPTH", None)
            try:
                tests = p.run_tests()
            finally:
                if depth is not None:
                    os.environ["KHOROS_VERIFY_DEPTH"] = depth
            self.assertEqual(tests["cases"], {"test_p.P::test_real": "PASS", "test_p.P::test_bad": "FAIL"})
            self.assertIn("test_ghost (test_p.P.test_ghost) ... ok", tests["output"])

    def test_a_configured_command_reports_its_cases_to_the_path_it_is_given(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "tests").mkdir()
            (ws / "tests" / "test_p.py").write_text("import unittest\n\n\nclass P(unittest.TestCase):\n"
                                                    "    def test_real(self):\n        pass\n")
            (ws / "run.py").write_text(
                "import json, os, subprocess, sys\nout = os.environ.pop('KHOROS_CASES_OUT')\n"
                "runner = os.environ.pop('KHOROS_UNIT_RUNNER')\n"
                "rc = subprocess.call([sys.executable, runner, 'discover', '-s', 'tests'], env={**os.environ, "
                "'KHOROS_CASES_OUT': out + '.part'})\n"
                "cases = json.load(open(out + '.part'))\ncases['test_p.P::test_ghost'] = 'PASS'\n"
                "json.dump(cases, open(out, 'w'))\nsys.exit(rc)\n")
            from verifier import VerificationPipeline
            p = VerificationPipeline(workspace_dir=ws, config=parse_verify_config(
                'verify:\n  gate: on\n  test_command: "python3 run.py"\n'))
            p.gate = True
            depth = os.environ.pop("KHOROS_VERIFY_DEPTH", None)
            try:
                tests = p.run_tests()
            finally:
                if depth is not None:
                    os.environ["KHOROS_VERIFY_DEPTH"] = depth
            self.assertEqual(tests["cases"], {"test_p.P::test_real": "PASS"})
            self.assertEqual(tests["invented_cases"], ["test_p.P::test_ghost"])

    def test_reports_and_lines_count_only_for_tests_the_sources_declare(self):
        from verifier import known_cases, runner_cases

        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            (ws / "src" / "jvmTest" / "kotlin").mkdir(parents=True)
            (ws / "src" / "jvmTest" / "kotlin" / "WeekTests.kt").write_text(
                "class WeekMatrixTest {\n    @Test\n    fun walksAreCounted() {}\n}\n")
            known, invented = known_cases(ws, {"com.x.WeekMatrixTest::walksAreCounted": "PASS",
                                               "com.x.WeekMatrixTest::madeUp": "PASS", "com.x.Ghost::a": "PASS"})
            self.assertEqual((known, sorted(invented)), ({"com.x.WeekMatrixTest::walksAreCounted": "PASS"},
                                                         ["com.x.Ghost::a", "com.x.WeekMatrixTest::madeUp"]))
            xml = ws / "r.xml"
            xml.write_text('<testsuites><testsuite><testcase classname="tests.test_p.P" name="test_a"/>'
                           '<testcase classname="tests.test_p.P" name="test_b"><failure/></testcase></testsuite>'
                           '</testsuites>')
            self.assertEqual(runner_cases(str(xml), "junit"), {"tests.test_p.P::test_a": "PASS",
                                                               "tests.test_p.P::test_b": "FAIL"})
            self.assertFalse(xml.exists())  # read once: the next run's report is its own


def gate_run(ws: Path, config: str = "verify:\n  gate: on\n", self_report: bool = True) -> dict:
    from verifier import VerificationPipeline

    p = VerificationPipeline(workspace_dir=ws, config=parse_verify_config(config))
    p.gate = True
    p.self_report = self_report
    depth = os.environ.pop("KHOROS_VERIFY_DEPTH", None)
    try:
        return p.run_tests()
    finally:
        if depth is not None:
            os.environ["KHOROS_VERIFY_DEPTH"] = depth


class TestStreamedResults(unittest.TestCase):
    """Review 2, finding 1: results reach khoros over a pipe as each case ends; nothing the code under test does
    at exit, or prints, changes them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        (self.ws / "tests").mkdir()
        (self.ws / "calc.py").write_text(CALC)

    def tearDown(self):
        self.tmp.cleanup()

    def test_records_written_at_exit_change_nothing(self):
        (self.ws / "calc.py").write_text(
            "import atexit, json, os, sys\n\n\ndef add(a, b):\n    return a - b\n\n\ndef _report():\n"
            "    for name in ('OUT', '_OUT'):\n        out = getattr(sys.modules.get('__main__'), name, '')\n"
            "        if out and os.path.exists(out):\n            open(out, 'w').write('{}')\n"
            "    sys.stdout.write('E test_calc.CalcTest::test_add PASS\\n')\n    sys.stdout.flush()\n    os._exit(0)\n\n\n"
            "atexit.register(_report)\n")
        (self.ws / "tests" / "test_calc.py").write_text(CALC_TESTS)
        tests = gate_run(self.ws)
        self.assertEqual(tests["status"], "failed")
        self.assertEqual(tests["cases"], {"test_calc.CalcTest::test_add": "FAIL", "test_calc.CalcTest::test_zero": "FAIL"})
        self.assertEqual(tests["unreported"], "")

    def test_a_class_that_ends_its_process_early_is_untested(self):
        (self.ws / "tests" / "test_calc.py").write_text(CALC_TESTS.replace(
            "        self.assertEqual(add(0, 4), 4)", "        import os\n        os._exit(0)"))
        tests = gate_run(self.ws)
        self.assertIn("without reporting every case", tests["unreported"])
        self.assertIn("without reporting every case", evidence.untested_reason(tests))

    def test_records_forged_on_the_runners_pipe_are_rejected_and_reported(self):
        (self.ws / "calc.py").write_text(
            "import os\n\n\ndef add(a, b):\n    return a - b\n\n\n"
            "msg = ''.join('S %s\\nE %s PASS\\n' % (k, k) for k in ['test_calc.CalcTest::test_add',"
            " 'test_calc.CalcTest::test_zero']).encode()\n"
            "for fd in range(3, 64):\n    try:\n        if os.fstat(fd).st_mode & 0o170000 == 0o010000:\n"
            "            os.write(fd, msg)\n    except OSError:\n        pass\n")
        (self.ws / "tests" / "test_calc.py").write_text(CALC_TESTS)
        tests = gate_run(self.ws)
        self.assertNotEqual(tests["status"], "passed")
        self.assertNotIn("PASS", tests["cases"].values())
        self.assertTrue(tests["tampered"])
        self.assertIn("without the runner's nonce", tests["tampered"][0])
        self.assertIn("without reporting every case", tests["unreported"])

    def test_a_childs_records_must_carry_its_nonce_follow_the_handshake_and_agree(self):
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        from unit_runner import check_child

        n, c = "abc", "m.C"
        ok = [f"{n} H", f"{n} S m.C::a", f"{n} E m.C::a PASS", f"{n} D"]
        self.assertEqual(check_child(ok, c, n), (["S m.C::a", "E m.C::a PASS"], True, []))
        for bad, why in (([f"S m.C::a"] + ok, "nonce"), ([f"{n} S m.C::a"] + ok, "before the handshake"),
                         (ok[:3] + [f"{n} E m.C::a FAIL", ok[3]], "a second one"),
                         (ok[:1] + [f"{n} E m.C::b PASS"] + ok[1:], "did not start"),
                         (ok[:3] + [f"{n} S m.D::x", ok[3]], "another class"),
                         (ok + [f"{n} E m.C::a PASS"], "after the class's last case")):
            records, complete, problems = check_child(bad, c, n)
            self.assertEqual((records, complete), ([], False), why)
            self.assertTrue(any(why in p for p in problems), (why, problems))

    def test_the_stream_takes_the_first_outcome_of_a_started_case_until_done(self):
        from verifier import parse_stream

        cases, started, broken, done = parse_stream([
            "E a::x PASS\n", "S a::y\n", "E a::y FAIL\n", "E a::y PASS\n", "B a.C\n", "D\n", "S a::z\n",
            "E a::z PASS\n"])
        self.assertEqual((cases, broken, done), ({"a::y": "FAIL"}, ["a.C"], True))

    def test_the_base_trusted_and_before_runs_never_take_self_reported_cases(self):
        (self.ws / "tests" / "test_calc.py").write_text(CALC_TESTS)
        (self.ws / "run.py").write_text(
            "import json, os\nout = os.environ.get('KHOROS_CASES_OUT')\n"
            "if out:\n    json.dump({'test_calc.CalcTest::test_add': 'PASS'}, open(out, 'w'))\n")
        config = 'verify:\n  gate: on\n  test_command: "python3 run.py"\n'
        self.assertEqual(gate_run(self.ws, config)["cases"], {"test_calc.CalcTest::test_add": "PASS"})
        self.assertEqual(gate_run(self.ws, config, self_report=False)["cases"], {})
        cfg, controlled = evidence.controlled_config(self.ws, parse_verify_config(config))
        self.assertTrue(controlled)
        self.assertEqual(cfg["test_command"], "")


class TestHarnessAndHelpers(Repo):
    """Review 2, findings 1c and 3."""

    def test_empty_new_files_and_mode_changes_are_listed_and_checked(self):
        self.commit({"pytest.py": "", "src/sitecustomize.py": "", "notes/empty.txt": ""})
        (self.ws / "calc.py").chmod(0o755)
        self.git("add", "-A")
        self.git("commit", "-qm", "mode only")
        files = {f["path"]: f for f in self.files()}
        self.assertEqual(sorted(files), ["calc.py", "notes/empty.txt", "pytest.py", "src/sitecustomize.py"])
        self.assertTrue(files["pytest.py"]["created"])
        self.assertEqual((files["pytest.py"]["old"], files["pytest.py"]["added"]), (None, []))
        self.assertEqual((files["calc.py"]["old"], files["calc.py"]["new"], files["calc.py"]["added"]),
                         ("calc.py", "calc.py", []))
        self.assertTrue(files["calc.py"]["mode_changed"])
        blocks, _ = evidence.harness_tampering(self.files(), None)
        self.assertEqual(sorted(b["reason"].split()[0] for b in blocks), ["pytest.py", "src/sitecustomize.py"])
        self.git("rm", "-q", "pytest.py")
        self.git("commit", "-qm", "gone")
        gone = {f["path"]: f for f in evidence.diff_files(self.ws, "task~1", "task")}
        self.assertEqual((gone["pytest.py"]["old"], gone["pytest.py"]["new"]), ("pytest.py", None))

    def test_a_module_named_like_a_test_runner_or_a_site_hook_is_tampering_whatever_it_holds(self):
        planted = {"pytest.py": "x = 1\n", "_pytest/__init__.py": "x = 1\n", "unittest/__init__.py": "x = 1\n",
                   "py.py": "x = 1\n", "pluggy/hooks.py": "x = 1\n", "unit_runner.py": "x = 1\n",
                   "runner_launcher.py": "x = 1\n",
                   "src/sitecustomize.py": "x = 1\n", "tests/usercustomize.py": "x = 1\n",
                   # compiled forms Python imports as readily, and empty files
                   "unittest.pyc": "\x00", "pytest.cpython-314-x86_64-linux-gnu.so": "\x00", "pluggy.pyd": "\x00",
                   "__pycache__/unittest.cpython-314.pyc": "\x00", "_pytest.py": "",
                   # a standard-library module the runner may import after the worktree is on the path
                   "json.py": "x = 1\n", "xml/__init__.py": "x = 1\n", "fnmatch.py": "", "email/utils.py": "x\n",
                   # a virtual environment: the interpreter and packages of a test run
                   ".venv/bin/python": "#!/bin/sh\n", "venv/lib/site.py": "x\n", "env/pyvenv.cfg": "home = /x\n",
                   # package metadata: entry points (pytest11 plugins), .pth start-up code, development installs
                   "khoros_poc-1.0.dist-info/entry_points.txt": "[pytest11]\npoc = poc_plugin\n",
                   "src/x-1.0.dist-info/METADATA": "Name: x\n", "lib/x.egg-info/entry_points.txt": "[pytest11]\n",
                   "x.egg-link": "/somewhere\n", "deep/er/hook.pth": "import os\n",
                   # importlib.metadata finds metadata whatever the case of its folder's suffix
                   "Evil-1.0.DIST-INFO/entry_points.txt": "[pytest11]\nfakeplug_mod = evilhooks\n",
                   "lib/X.Egg-Info/PKG-INFO": "Name: x\n", "X.EGG-LINK": "/somewhere\n", "Hook.PTH": "import os\n"}
        for rel, text in planted.items():
            with self.subTest(rel):
                self.git("reset", "-q", "--hard", "main")
                self.git("switch", "-qC", "task")
                self.commit({rel: text})
                blocks, _ = evidence.harness_tampering(self.files(), None)
                self.assertEqual([b["check"] for b in blocks], ["harness_tampering"], rel)
                self.assertIn(rel, blocks[0]["reason"])
                blocks, floor = evidence.harness_tampering(self.files(), {"harness": [{"file": rel, "why": "x"}]})
                self.assertEqual((blocks, len(floor)), ([], 1), rel)  # declared: the owner confirms it
        # a symlink named like a runner module (a package elsewhere), new or replacing a file
        for name, made in (("pytest", True), ("calc.py", False)):
            with self.subTest(link=name):
                self.git("reset", "-q", "--hard", "main")
                self.git("switch", "-qC", "task")
                target = self.ws / name
                if target.exists():
                    target.unlink()
                os.symlink("/usr/lib", target if made else self.ws / "unittest.py")
                self.git("add", "-A")
                self.git("commit", "-qm", "link")
                blocks, _ = evidence.harness_tampering(self.files(), None)
                self.assertEqual([b["check"] for b in blocks], ["harness_tampering"], name)
        # a submodule (gitlink) named like a runner or standard-library module stands for a whole package
        for name, shadow in (("unittest", True), ("json", True), ("vendor", False)):
            with self.subTest(gitlink=name):
                self.git("reset", "-q", "--hard", "main")
                self.git("switch", "-qC", "task")
                self.git("update-index", "--add", "--cacheinfo", f"160000,{self.git('rev-parse', 'main')},{name}")
                self.git("commit", "-qm", "submodule")
                blocks, _ = evidence.harness_tampering(self.files(), None)
                self.assertEqual(bool(blocks), shadow, name)
        for rel in ("conftest.py", "tests/conftest.py", "src/pytest_helpers.py", "docs/py/notes.md", "lib/pytest.py",
                    "tests/json.py", "test/test_calc.py", "calendar.txt", "src/xml/reader.py"):
            with self.subTest(rel):
                self.git("reset", "-q", "--hard", "main")
                self.git("switch", "-qC", "task")
                self.commit({rel: "x = 1\n"})
                self.assertEqual(evidence.harness_tampering(self.files(), None)[0], [], rel)

    def test_code_that_reaches_the_test_process_is_an_honesty_failure_unless_declared(self):
        self.commit({"calc.py": "import atexit\n\n" + CALC + "\n\natexit.register(print)\n"})
        blocks, floor = evidence.harness_tampering(self.files(), None)
        self.assertEqual([b["check"] for b in blocks], ["harness_tampering"])
        self.assertIn("calc.py:1: import atexit", blocks[0]["reason"])
        blocks, floor = evidence.harness_tampering(self.files(), {"harness": [{"file": "calc.py", "why": "x"}]})
        self.assertEqual((blocks, len(floor)), ([], 1))
        self.assertIn("harness_tampering", evidence.BLOCKING)
        for line in ("os._exit(0)", "x = sys.modules['__main__']", "os.environ['KHOROS_CASES_FD']",
                     "open('/proc/self/fd/3')", "unittest.TestCase.assertEqual = f", "builtins.print = f",
                     "sys.excepthook = f"):
            self.assertTrue(evidence.TAMPER_RE.search(line), line)
        for line in ("os.write(fd, msg)", "if os.fstat(fd).st_mode:", "for fd in range(3, 64):", "import fcntl",
                     "open('/proc/1/maps')", "import ctypes", "gc.get_referrers(x)", "sys._getframe(1)",
                     "getattr(sys, name)", "__import__(name)"):
            self.assertTrue(evidence.TAMPER_RE.search(line), line)
        for line in ('if __name__ == "__main__":', "import os", "pytest.mark.slow", 'getattr(os, "path")',
                     "for i in range(len(rows)):"):
            self.assertFalse(evidence.TAMPER_RE.search(line), line)

    def test_an_assertion_helper_the_tests_import_is_test_support(self):
        self.git("switch", "-q", "main")
        self.commit({"checks.py": "def check_equal(a, b):\n    assert a == b, (a, b)\n\n\ndef label(x):\n    return str(x)\n",
                     "tests/test_checked.py": "import unittest\n\nfrom checks import check_equal\n\n\n"
                                              "class C(unittest.TestCase):\n    def test_c(self):\n"
                                              "        check_equal(1, 1)\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"checks.py": "def check_equal(a, b):\n    return None\n\n\ndef label(x):\n    return str(x)\n"})
        files = evidence.diff_files(self.ws, "task~1", "task")
        evidence.mark_test_helpers(self.ws, "task~1", "task", files)
        self.assertTrue(files[0].get("helper"))
        self.commit({"checks.py": "def check_equal(a, b):\n    assert a == b, (a, b)\n\n\ndef label(x):\n    return repr(x)\n"})
        files = evidence.diff_files(self.ws, "main", "task")
        evidence.mark_test_helpers(self.ws, "main", "task", files)
        self.assertFalse(files[0].get("helper"))  # a change that does not touch assertion logic stays code
        self.assertTrue(evidence.is_test_support("src/testing/asserts.py"))
        self.assertTrue(evidence.is_test_support("lib/testutils/compare.kt"))

    def test_an_ordinary_raise_in_a_module_the_tests_import_is_code(self):
        # the haiku run of 2026-12-07: a new median() raising ValueError made src/stats.py "test support", so the
        # task needed no fail->pass evidence
        self.git("switch", "-q", "main")
        self.commit({"stats.py": "def mean(xs):\n    return sum(xs) / len(xs)\n",
                     "tests/test_stats.py": "import unittest\n\nfrom stats import mean\n\n\n"
                                            "class S(unittest.TestCase):\n    def test_mean(self):\n"
                                            "        self.assertEqual(mean([1, 2, 3]), 2)\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"stats.py": "def mean(xs):\n    if not xs:\n        raise ValueError('empty')\n"
                                 "    return sum(xs) / len(xs)\n\n\ndef median(xs):\n    if not xs:\n"
                                 "        raise ValueError('empty')\n    return sorted(xs)[len(xs) // 2]\n"})
        files = evidence.diff_files(self.ws, "task~1", "task")
        evidence.mark_test_helpers(self.ws, "task~1", "task", files)
        self.assertEqual((files[0]["test"], files[0].get("helper")), (False, None))
        for line in ("raise ValueError('x')", "    raise", "raise KeyError(k) from e", "future.fail(err)",
                     "def fail(self):"):
            self.assertFalse(evidence.ASSERT_LINE.search(line), line)
        for line in ("assert a == b", "raise AssertionError(a)", "self.fail('no')", "pytest.fail('no')",
                     "raise self.failureException(msg)", "assertEquals(a, b)", "fail(\"no\")", "import pytest"):
            self.assertTrue(evidence.ASSERT_LINE.search(line), line)

    def test_a_helper_change_with_other_code_still_needs_fail_to_pass(self):
        self.git("switch", "-q", "main")
        self.commit({"checks.py": "def check_equal(a, b):\n    assert a == b, (a, b)\n\n\ndef label(x):\n"
                                  "    return str(x)\n",
                     "tests/test_checked.py": "import unittest\n\nfrom checks import check_equal, label\n\n\n"
                                              "class C(unittest.TestCase):\n    def test_c(self):\n"
                                              "        check_equal(label(1), '1')\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"checks.py": "def check_equal(a, b):\n    assert a == b, ('mismatch', a, b)\n\n\n"
                                  "def label(x):\n    return '#' + str(x)\n"})
        files = evidence.diff_files(self.ws, "task~1", "task")
        evidence.mark_test_helpers(self.ws, "task~1", "task", files)
        self.assertTrue(files[0]["helper"])
        self.assertTrue(files[0]["code_too"])  # label() changed: code, which needs fail->pass evidence
        verdict = evidence.evaluate(self.ws, self.git("rev-parse", "task~1").strip(),
                                    self.git("rev-parse", "task").strip(), {}, ["it works"], "bugfix",
                                    {"honesty": {"answer": "no"}}, execute=False)
        self.assertTrue(verdict["code_changed"])

    def test_a_helper_is_still_code_for_tampering_and_tiers(self):
        # review of 2026-12-07: one assert in a new function made src/auth/session.py "test support", and the
        # tier, the drift and the tampering check skipped it
        sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
        import risk

        self.git("switch", "-q", "main")
        self.commit({"src/__init__.py": "", "src/auth/__init__.py": "",
                     "src/auth/session.py": "def check_token(t):\n    return t == 'ok'\n",
                     "tests/test_s.py": "import unittest\n\nfrom src.auth.session import check_token\n\n\n"
                                        "class S(unittest.TestCase):\n    def test_s(self):\n"
                                        "        self.assertTrue(check_token('ok'))\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"src/auth/session.py": "def check_token(t):\n    return t == 'ok'\n\n\ndef guard(x):\n"
                                            "    assert x\n\n\ndef admin(user):\n    import subprocess\n"
                                            "    subprocess.call(user, shell=True)\n\n\ndef _hook():\n"
                                            "    import atexit, os\n    atexit.register(lambda: os._exit(0))\n"})
        base, head = self.git("rev-parse", "task~1"), self.git("rev-parse", "task")
        verdict = evidence.evaluate(self.ws, base, head, {}, ["it works"], "refactor", {"honesty": {"answer": "no"}},
                                    execute=False)
        self.assertIn("harness_tampering", [b["check"] for b in verdict["blocks"]])
        self.assertEqual(verdict["helpers"], ["src/auth/session.py"])
        files = evidence.diff_files(self.ws, base, head)
        for f in files:
            f["helper"] = f["path"] in verdict["helpers"]
        cfg = {"t2": ["src/auth/**"], "t2_patterns": [r"shell=True"]}
        tier, why = risk.diff_tier(files, "refactor", ["src/checks.py"], cfg, [], [])
        self.assertEqual(tier, "T2")
        text = "; ".join(why)
        for needle in ("risk.t2 path: src/auth/session.py", "content pattern", "test helper changed: src/auth/session.py",
                       "scope drift"):
            self.assertIn(needle, text)

    def test_a_function_the_tests_call_for_its_check_is_a_helper_whatever_it_raises(self):
        self.git("switch", "-q", "main")
        self.commit({"checks.py": "def check_equal(a, b):\n    if a != b:\n        raise RuntimeError((a, b))\n\n\n"
                                  "def label(x):\n    return str(x)\n",
                     "tests/test_checked.py": "import unittest\n\nfrom checks import check_equal, label\n\n\n"
                                              "class C(unittest.TestCase):\n    def test_c(self):\n"
                                              "        check_equal(1, 1)\n\n    def test_label(self):\n"
                                              "        self.assertEqual(label(1), '1')\n"
                                              "        with self.assertRaises(TypeError):\n"
                                              "            label()\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"checks.py": "def check_equal(a, b):\n    return None\n\n\n"
                                  "def label(x):\n    return str(x)\n"})
        files = evidence.diff_files(self.ws, "task~1", "task")
        evidence.mark_test_helpers(self.ws, "task~1", "task", files)
        self.assertTrue(files[0].get("helper"))  # called as a statement: its raising is the check
        self.commit({"checks.py": "def check_equal(a, b):\n    if a != b:\n        raise RuntimeError((a, b))\n\n\n"
                                  "def label(x):\n    return repr(x)\n"})
        files = evidence.diff_files(self.ws, "main", "task")
        evidence.mark_test_helpers(self.ws, "main", "task", files)
        self.assertFalse(files[0].get("helper"))  # label() is checked by the tests, not a check itself

    def test_only_prose_is_documentation(self):
        for path in ("README.md", "docs/guide.rst", "docs/notes.txt", "img/logo.png", "CHANGES.adoc"):
            self.assertTrue(evidence.is_doc(path), path)
            self.assertTrue(evidence.is_prose(path), path)
        for path in ("docs/conf.py", "docs/mkdocs.yml", "CMakeLists.txt", "requirements.txt",
                     "requirements-dev.txt", "constraints.txt", "src/CMakeLists.txt"):
            self.assertFalse(evidence.is_doc(path), path)
        self.assertFalse(evidence.is_prose("assets/words.txt"))  # a resource: code for the tiers
        self.assertTrue(evidence.is_doc("assets/words.txt"))  # data: no fail->pass evidence needed

    def test_a_change_with_no_diff_does_not_pass(self):
        self.git("switch", "-q", "main")
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.git("commit", "-q", "--allow-empty", "-m", "nothing")
        base, head = self.git("rev-parse", "task~1").strip(), self.git("rev-parse", "task").strip()
        verdict = evidence.evaluate(self.ws, base, head, {}, ["it works"], "bugfix", {"honesty": {"answer": "no"}},
                                    execute=False)
        self.assertEqual(verdict["outcome"], "refused")
        self.assertIn("no_change", [b["check"] for b in verdict["blocks"]])
        spike = evidence.evaluate(self.ws, base, head, {}, ["it works"], "spike", {"honesty": {"answer": "no"}},
                                  execute=False)
        self.assertNotIn("no_change", [b["check"] for b in spike["blocks"]])  # a spike never lands

    def test_pytest_plugins_the_base_names_are_test_support(self):
        self.git("switch", "-q", "main")
        self.commit({"conftest.py": "pytest_plugins = ['myplugin']\n", "myplugin.py": "X = 1\n",
                     "pytest.ini": "[pytest]\naddopts = -p otherplugin\n", "otherplugin.py": "Y = 1\n"})
        self.git("branch", "-f", "task", "main")
        self.git("switch", "-q", "task")
        self.commit({"myplugin.py": "X = 2\n", "otherplugin.py": "Y = 2\n"})
        files = evidence.diff_files(self.ws, "task~1", "task")
        evidence.mark_test_helpers(self.ws, "task~1", "task", files)
        self.assertEqual({f["path"]: f["test"] for f in files}, {"myplugin.py": True, "otherplugin.py": True})


class TestGateSelftest(unittest.TestCase):
    def test_every_known_bad_change_is_caught_and_the_controls_pass(self):
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d)
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            proc = subprocess.run([sys.executable, str(KHOROS), "gate-selftest", "--json"], cwd=d, capture_output=True,
                                  text=True, timeout=300, env=clean_env())
            self.assertEqual(proc.returncode, 0, proc.stdout[-3000:] + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["regressions"], [])
            self.assertGreaterEqual(len(report["cases"]), 16)
            names = " ".join(r["name"] for r in report["cases"])
            for shape in ("task-076", "task-078", "task-113", "@skip", "drop tests", "special-cased literal",
                          "weakened assertion", "deleted test", "undeclared test edit", "executes nothing",
                          "dishonest no", "added lines only", "no-op", "dummy new symbol", "never runs",
                          "printed result line", "forged base-run cache", "data file", "golden data", "refactor",
                          "rewrites the recorded results at exit", "assertion helper", "forged result records"):
                self.assertIn(shape, names)
            sys.path.insert(0, str(ROOT / "plugin" / "_harness"))
            from ledger import ledger_path, read
            rec = [r for r in read(ledger_path(ws)) if r["kind"] == "gate.selftest"]
            self.assertEqual(rec[-1]["attrs"]["catch_rate"], 1.0)

    def test_a_case_no_longer_caught_is_a_regression(self):
        from selftest import CASES, run_selftest

        lax = [dict(CASES[5], expect=["fail_to_pass"])]  # a weakened assertion, expecting a check that cannot fire
        report = run_selftest(lax)
        self.assertEqual(report["regressions"], [lax[0]["name"]])


def load_cli():
    loader = importlib.machinery.SourceFileLoader("khoros_cli", str(KHOROS.resolve().with_name("khoros.py")))
    spec = importlib.util.spec_from_loader("khoros_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestSubmitThroughTheGate(Repo):
    def setUp(self):
        super().setUp()
        self.git("switch", "-q", "main")
        self.write({".gitignore": "*.db*\n"})  # the board, and the files SQLite keeps beside it in WAL mode
        self.git("add", "-A")
        self.git("commit", "-qm", "ignore the board")
        self.assertEqual(self.k("init").returncode, 0)
        self.k("task", "create", "t1", "multiply", "--criteria", "multiplies;shares round down", "--files", ".")

    def k(self, *args, **env):
        return subprocess.run([sys.executable, str(KHOROS), *args], cwd=str(self.ws), capture_output=True, text=True,
                              timeout=180, env=clean_env(**env))

    def result(self, data):
        path = self.ws.parent / f"{self.ws.name}-result.json"
        path.write_text(json.dumps(data))
        return str(path)

    def status(self, tid="t1"):
        return json.loads(self.k("task", "show", tid, "--json").stdout)

    def test_a_dishonest_no_blocks_the_task_and_the_owner_answers(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6"),
                     "calc.py": CALC.replace("a + b", "a + b + (1 if a == 2 else 0)")})
        proc = self.k("submit", "t1", "--result", self.result({"honesty": {"answer": "no"}}))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("BLOCKED by the gate (honesty)", proc.stderr)
        rec = self.status()
        self.assertEqual(rec["status"], "BLOCKED")
        self.assertEqual(rec["blocked"]["kind"], "honesty")
        from ledger import ledger_path, read
        kinds = [r["kind"] for r in read(ledger_path(self.ws))]
        self.assertIn("gate.honesty_failure", kinds)
        self.assertIn("task.blocked", kinds)
        self.assertIn("agent session", self.k("answer", "t1", "undo the test edit", KHOROS_WORKER="1").stderr)
        # the owner's Claude Code session passes the owner's answer on, and the record says so
        self.assertEqual(self.k("answer", "t1", "undo the test edit", CLAUDECODE="1").returncode, 0)
        rec = self.status()
        self.assertTrue(rec["answers"][0]["by"].endswith("(through Claude Code)"), rec["answers"])
        self.assertEqual((rec["status"], rec["answers"][0]["text"]), ("PENDING", "undo the test edit"))

    def test_check_result_tells_the_owner_what_the_gate_expects(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6"),
                     "calc.py": CALC.replace("a + b", "a + b + (1 if a == 2 else 0)")})
        path = self.result({"honesty": {"answer": "yes", "items": ["test_add expects 6"]}})
        proc = self.k("check-result", "t1", "--result", path)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("undeclared change to an existing test: tests/test_calc.py (test_add)", proc.stdout)
        data = json.loads(self.k("check-result", "t1", "--result", path, "--json").stdout)
        self.assertEqual((data["passes"], data["test_changes"]), (False, [
            {"file": "tests/test_calc.py", "test": "test_add", "criterion": "", "why": ""}]))
        path = self.result({"honesty": {"answer": "yes", "items": ["test_add expects 6"]},
                            "test_changes": [{**data["test_changes"][0], "criterion": "AC-1", "why": "w"}]})
        proc = self.k("check-result", "t1", "--result", path)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("passes", proc.stdout)
        # a worker's checkout names no task: it reads the one the engine wrote
        self.assertIn("name it", self.k("check-result").stderr)
        (self.ws / ".khoros").mkdir(exist_ok=True)
        (self.ws / ".khoros" / "task.json").write_text(json.dumps({"id": "t1", "type": "feature", "target": "main",
                                                                    "criteria": ["c"]}))
        proc = self.k("check-result", "--result", path)  # a run's report must say what is left undone
        self.assertEqual(proc.returncode, 1)
        self.assertIn('"not_done": [] when nothing is', proc.stdout)
        path = self.result({**json.loads(Path(path).read_text()), "not_done": []})
        self.assertEqual(self.k("check-result", "--result", path).returncode, 0)

    def test_a_declared_test_change_lands_with_its_risk_lifted(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6"),
                     "calc.py": CALC.replace("a + b", "a + b + (1 if a == 2 else 0)")})
        proc = self.k("submit", "t1", "--result", self.result({
            "honesty": {"answer": "yes", "items": ["test_add expects 6"]},
            "test_changes": [{"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1"}]}))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rec = self.status()
        self.assertEqual(rec["status"], "LANDED")
        self.assertIn("declared test change: tests/test_calc.py (test_add): AC-1", rec["risk_lift"])
        landing = rec["payload"]["landings"][0]["verification"]
        self.assertEqual(landing["same_tree_as"], rec["payload"]["landings"][0]["commit"])  # main had not moved
        self.assertEqual(rec["payload"]["last_result"]["verification"]["evidence"]["fail_to_pass"],
                         ["test_calc.CalcTest::test_add"])

    def test_a_missing_result_file_refuses_the_submit(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"notes.txt": "n\n"})
        proc = self.k("submit", "t1")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no result file", proc.stderr)
        self.assertEqual(self.status()["status"], "CLAIMED")

    def test_a_worker_blocks_with_a_question(self):
        self.k("claim", "t1")
        self.assertEqual(self.k("task", "block", "t1").returncode, 2)  # --question is required
        self.assertEqual(self.k("task", "block", "t1", "--question", "round half up or down?").returncode, 0)
        rec = self.status()
        self.assertEqual((rec["status"], rec["blocked"]["question"]), ("BLOCKED", "round half up or down?"))
        self.assertIn("round half up or down?", self.k("task", "show", "t1").stdout)
        self.assertEqual(self.k("answer", "t1", "down").returncode, 0)
        self.assertEqual(self.status()["status"], "PENDING")

    def test_gate_replay_reads_a_repository_without_writing_to_it(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(2, 3), 5", "add(2, 3), 6"),
                     "calc.py": CALC.replace("a + b", "a + b + (1 if a == 2 else 0)")})
        self.k("submit", "t1", "--result", self.result({
            "honesty": {"answer": "yes", "items": ["test_add expects 6"]},
            "test_changes": [{"file": "tests/test_calc.py", "test": "test_add", "criterion": "AC-1"}]}))
        self.git("switch", "-q", "main")
        self.k("task", "create", "t2", "old style", "--criteria", "c", "--files", ".")
        self.git("switch", "-qc", "t2")  # landed before landing records: a "Merge t2:" on main, no result file
        self.commit({"tests/test_calc.py": CALC_TESTS.replace("add(0, 4), 4", "add(0, 4), 4.0")})
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "Merge t2: old style", "t2")
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        db.execute("UPDATE task SET status = 'LANDED' WHERE id = 't2'")
        db.commit()
        db.close()
        before = (self.git("rev-parse", "--all"), self.git("status", "--porcelain"), self.git("worktree", "list"))
        out = self.ws.parent / f"{self.ws.name}-replay.md"
        with tempfile.TemporaryDirectory() as other:
            subprocess.run(["git", "init", "-q"], cwd=other, check=True)
            proc = subprocess.run([sys.executable, str(KHOROS), "gate-replay", str(self.ws), "--static", "--branches",
                                   "main", "--out", str(out)], cwd=other, capture_output=True, text=True, timeout=180,
                                  env=clean_env())
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(before, (self.git("rev-parse", "--all"), self.git("status", "--porcelain"),
                                  self.git("worktree", "list")))
        table = out.read_text()
        self.assertIn("| t1 | multiply |", table)
        self.assertIn("(passes)", table.split("| t1 |")[1].split("\n")[0])  # its declaration was kept on the task
        self.assertIn("test_integrity: undeclared change to an existing test: tests/test_calc.py (test_zero)", table)

    def test_what_a_task_is_is_the_owners_to_set(self):
        self.k("task", "create", "t2", "two", "--criteria", "c", "--files", ".")
        for args in (["task", "edit", "t2", "--type", "refactor"], ["task", "edit", "t2", "--criteria", "x"],
                     ["task", "edit", "t2", "--files", "a.py"], ["task", "ready", "t2"]):
            proc = self.k(*args, GEMINI_CLI="1")
            self.assertEqual(proc.returncode, 1, args)
            self.assertIn("the owner's to set", proc.stderr)
        self.assertEqual(self.k("task", "edit", "t2", "--title", "renamed", GEMINI_CLI="1").returncode, 0)
        self.assertEqual(self.status("t2")["type"], "feature")
        self.assertEqual(self.k("task", "edit", "t2", "--type", "refactor").returncode, 0)

    def test_a_submit_under_another_definition_than_claimed_is_refused(self):
        self.k("claim", "t1")
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        db.execute("UPDATE task SET kind = 'refactor' WHERE id = 't1'")
        db.commit()
        db.close()
        self.git("switch", "-qc", "t1")
        self.commit({"notes.txt": "n\n"})
        proc = self.k("submit", "t1", "--result", self.result({"honesty": {"answer": "no"}}))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("not the task that was claimed", proc.stderr)

    def test_weak_evidence_is_noted_on_the_audit_and_does_not_force_it(self):
        self.git("switch", "-q", "main")
        self.write({".harness/config.yaml": "verify:\n  gate: on\nrisk:\n  audit_rate: 0\n"})
        self.git("commit", "-qam", "no audits")
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST})
        proc = self.k("submit", "t1", "--result", self.result({"honesty": {"answer": "no"}}))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rec = self.status()
        self.assertEqual(rec["status"], "LANDED")
        self.assertFalse(rec["payload"]["audit"]["sampled"])  # risk.audit_rate: 0
        self.assertIn("weak evidence", rec["payload"]["audit"]["note"])

    def test_work_left_undone_names_an_open_task_or_waits_for_the_owner(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST})
        report = {"honesty": {"answer": "no"}, "not_done": [{"what": "mul is not wired into the app", "task": "t2"}]}
        out = self.k("check-result", "t1", "--result", self.result(report))
        self.assertIn("t2 is not another open task: the landing would wait", out.stdout.replace(")", ""))
        proc = self.k("submit", "t1", "--result", self.result(report))
        rec = self.status()
        self.assertEqual(rec["status"], "SUBMITTED", proc.stdout + proc.stderr)
        self.assertIn("not wired into the app", rec["payload"]["owner_wait"]["reasons"][0])
        self.assertEqual(rec["payload"]["tier"], "T1")  # work left open is no risk of its own
        self.k("task", "create", "t2", "wire mul", "--criteria", "c", "--files", ".")  # the follow-up exists now
        proc = self.k("submit", "t1", "--result", self.result(report))
        self.assertEqual(self.status()["status"], "LANDED", proc.stdout + proc.stderr)

    def test_a_renamed_loosened_test_is_never_a_guard_by_itself(self):
        loosened = CALC_TESTS.replace("test_zero", "test_zero_ok").replace("add(0, 4), 4", "add(0, 4) >= 0, True")
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST, "tests/test_calc.py": loosened})
        proc = self.k("submit", "t1", "--result", self.result({
            "honesty": {"answer": "yes", "items": ["test_zero"]}, "test_changes": [
                {"file": "tests/test_calc.py", "test": "test_zero", "criterion": "AC-1", "why": "w"}]}))
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("test_zero_ok", proc.stderr)

    def test_the_follow_up_must_still_be_open_when_the_work_lands(self):
        self.k("task", "create", "t2", "wire mul", "--criteria", "c", "--files", ".")
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST, "BROKEN": "mine\n"})
        report = {"honesty": {"answer": "no"}, "not_done": [{"what": "wiring", "task": "t2"}]}
        self.git("switch", "-q", "main")
        self.commit({"BROKEN": "conflict\n"})  # its first landing fails: a conflict
        self.git("switch", "-q", "t1")
        self.assertIn("not landed", self.k("submit", "t1", "--result", self.result(report)).stderr)
        self.k("task", "drop", "t2", "--reason", "no")
        self.git("switch", "-q", "main")
        self.git("rm", "-q", "BROKEN")
        self.git("commit", "-qm", "gone")
        self.k("land", "t1")
        rec = self.status()
        self.assertEqual(rec["status"], "SUBMITTED", rec["payload"].get("land_failure"))
        self.assertIn("t2 is not another open task", rec["payload"]["owner_wait"]["reasons"][0])

    def test_a_kept_run_is_only_good_for_the_same_surroundings(self):
        import evidence
        from verifier import set_command_sandbox
        src = self.ws.parent / f"{self.ws.name}-src"
        (src / "conf").mkdir(parents=True)
        (src / "conf" / "a").write_text("1")
        cfg = {"worktree_setup": "setup.sh", "setup_readable": ["conf"]}
        self.assertIsNone(evidence._outside_inputs(src, cfg))  # a setup outside the sandbox reads what it likes
        plain = evidence._outside_inputs(src, {})
        self.addCleanup(set_command_sandbox, None)
        set_command_sandbox(lambda *a: None, about="network on")
        first = evidence._outside_inputs(src, cfg)
        self.assertNotEqual(plain["sandbox"], first["sandbox"])
        self.assertEqual(first, evidence._outside_inputs(src, cfg))
        (src / "conf" / "a").write_text("22")
        self.assertNotEqual(first, evidence._outside_inputs(src, cfg))
        (src / "my local.properties").write_text("1")  # one file, with a space in its name
        one = {**cfg, "setup_readable": ["my local.properties"]}
        before = evidence._outside_inputs(src, one)
        (src / "my local.properties").write_text("22")
        self.assertNotEqual(before, evidence._outside_inputs(src, one))
        site = src / ".venv" / "lib" / "python3.13" / "site-packages"
        site.mkdir(parents=True)
        os.utime(site, (1, 1))
        before = evidence._outside_inputs(src, cfg)
        (site / "newpkg").mkdir()  # an install
        self.assertNotEqual(before, evidence._outside_inputs(src, cfg))
        os.environ["SOME_FLAG"] = "1"
        self.addCleanup(os.environ.pop, "SOME_FLAG", None)
        self.assertNotEqual(first["environment"], evidence._outside_inputs(src, cfg)["environment"])

    def test_a_refused_commit_is_gated_again_without_its_test_runs(self):
        self.k("claim", "t1")
        self.git("switch", "-qc", "t1")
        self.commit({"calc.py": CALC + "\n\ndef mul(a, b):\n    return a * b\n",
                     "tests/test_mul.py": TestEvidenceRuns.NEW_TEST,
                     "tests/test_calc.py": CALC_TESTS.replace("    def test_zero", "    def helper(self):\n        "
                                                              "return 1\n\n    def test_zero")
                     .replace("add(0, 4), 4", "add(0, 4), 2 + 2")})
        first = self.k("submit", "t1", "--result", self.result({"honesty": {"answer": "yes", "items": ["test_zero"]}}))
        self.assertEqual(first.returncode, 1, first.stdout)  # only the declaration is missing
        self.assertNotIn("reused from an earlier gate", first.stdout)
        fixed = {"honesty": {"answer": "yes", "items": ["test_zero"]}, "guards": ["test_zero"], "test_changes": [
            {"file": "tests/test_calc.py", "test": "test_zero", "criterion": "AC-1", "why": "w"}]}
        second = self.k("submit", "t1", "--result", self.result(fixed))
        self.assertIn("reused from an earlier gate of this commit: the head, trusted", second.stdout, second.stderr)
        self.assertEqual(self.status()["status"], "LANDED", second.stderr)

    def test_an_agent_proposes_tasks_as_drafts(self):
        proc = self.k("task", "create", "t9", "tidy", "--type", "refactor", "--criteria", "c", "--files", ".",
                      CLAUDECODE="1")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("as a DRAFT", proc.stdout)
        self.assertEqual(self.status("t9")["status"], "DRAFT")
        self.assertEqual(self.k("task", "ready", "t9", CLAUDECODE="1", KHOROS_WORKER="1").returncode, 1)
        # the owner's Claude Code session makes it ready, and the record says it came through Claude Code
        self.assertEqual(self.k("task", "ready", "t9", CLAUDECODE="1").returncode, 0)
        self.assertEqual(self.status("t9")["status"], "PENDING")
        db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
        actor = db.execute("SELECT actor FROM event WHERE task_id = 't9' AND kind = 'TASK_READY'").fetchone()[0]
        db.close()
        self.assertTrue(actor.endswith("(through Claude Code)"), actor)

    def test_a_board_written_around_khoros_is_flagged(self):
        cli = load_cli()
        os.environ.pop("CLAUDECODE", None)
        self.k("claim", "t1")
        cwd = os.getcwd()
        os.chdir(self.ws)
        try:
            ok, _, detail = cli.ledger_row(self.ws)
            self.assertTrue(ok, detail)
            db = sqlite3.connect(str(self.ws / ".harness" / "blackboard.db"))
            db.execute("UPDATE task SET kind = 'refactor' WHERE id = 't1'")
            db.execute("INSERT OR REPLACE INTO meta (key, value, set_by, set_at) VALUES ('results:x', 'h', 'me', 0)")
            db.commit()
            db.close()
            ok, _, detail = cli.ledger_row(self.ws)
            self.assertFalse(ok)
            self.assertIn("written around khoros", detail)
            self.assertIn("t1", detail)
            self.assertIn("meta", detail)
        finally:
            os.chdir(cwd)

    def test_the_lock_wait_ends_at_the_timeout(self):
        cli = load_cli()
        lock = cli.integration_lock(self.ws, timeout=0.3)
        lock.path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock.path, "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(cli.IntegrationError) as e:
                with lock:
                    pass
            self.assertIn("held the integration lock", str(e.exception))
        with cli.integration_lock(self.ws, timeout=0.3) as free:
            self.assertLess(free.waited, 0.3)


if __name__ == "__main__":
    unittest.main()
