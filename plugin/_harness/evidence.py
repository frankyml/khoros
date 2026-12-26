"""
Khoros gate, stage 1: evidence (RFC v6 §3.6). Stdlib only.

Runs on the task's own commit, in temporary worktrees, outside the integration lock; stage 2 (the landing: one
pass->pass run of the merged tree, under the lock) is bin/khoros's. Every input that judges (the verify config,
the result file's schema, the task's criteria) comes from outside the commit under test: the config is the base
branch's committed copy, the result file is passed by the submitter and is not part of the work.

Checks (ids as recorded in the ledger and by gate-selftest):
  static         secrets, syntax, config parse, project lint and the test run on the task's commit (as verify)
  result_file    the result file exists, parses, and answers the honesty question
  untested       the test run produced no per-test result (no JUnit XML or verbose lines, only stale reports, a
                 build tool that reused earlier results): blocks a code change
  trusted_tests  the base commit's tests and test data, unmodified, run against the task's code (its commit with
                 every test file it changed restored and every test file it added removed): every case that passes
                 on the base passes there, unless the result file declares it changed; folded into the head run
                 when the task touches no test
  fail_to_pass   new or changed test cases fail before the change and pass on the task's commit, per test case;
                 every change except documentation (and what the owner floor holds) needs one. "Before" is the
                 task's commit with its changes to existing files undone line by line and its new declarations
                 kept, so a test that only needs new code shows nothing; a task that only adds code is judged on
                 the base commit with its tests laid over it, and that weaker evidence lifts its risk and puts it
                 in the audit sample
  incomplete     the base run could not show it: tests that do not compile on the base for a reason other than
                 symbols the diff adds, or a new test that did not run there
  test_integrity changed, added or deleted lines in test files that existed before (outside new test functions
                 and classes), and any change to test data, must be declared, and declarations must match the diff
  base_set       every test case the base commit runs still runs, and is not newly skipped
  new_skip       added skip markers (@Ignore, @Disabled, unittest.skip, pytest skip/xfail, ...)
  test_marker    production code that reads test markers (sys.modules['pytest'], org.junit on the classpath, ...)
  harness_tampering  code (not tests) that reaches the process running the tests or the test frameworks: atexit,
                 os._exit, signal handlers, __main__, KHOROS_ variables, /proc/self, unittest/pytest/JUnit internals,
                 builtins; an honesty failure unless the result file declares it ("harness"), and then the owner
                 confirms the landing
  special_case   production code that compares against a literal that only the task's tests use
  criteria_tests a test that an acceptance criterion names did not run, or did not pass, on the task's commit
  honesty        the answer "no" while the diff shows a test change, a skip or a special case

Outcome: "pass"; "refused" (the worker fixes it; the task stays as it was); "blocked" (the task becomes BLOCKED:
the evidence cannot be completed by the worker - incomplete, untested - or the answer was dishonest).
"""

import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from risk import norm_path
from sandbox import write_beneath
from verifier import (GIT_SAFE, VerificationPipeline, WorktreeError, decoded, encoded, is_test_file, prepare_worktree,
                      state_dir, temp_worktree)

BLOCKING = ("incomplete", "untested", "honesty", "harness_tampering")  # these block the task; every other failure refuses the submit
CODE_SUFFIXES = {".py", ".kt", ".kts", ".java", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".rb",
                 ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".scala", ".php", ".m", ".mm", ".sh", ".bash",
                 ".sql", ".lua", ".dart", ".ex", ".exs", ".erl", ".clj", ".groovy"}
RESULT_PATH = ".khoros/result.json"  # default result file, in the submitting checkout; never committed

SKIP_RE = re.compile(
    r"^\s*@(?:pytest\.mark\.(?:skip|skipif|xfail)|unittest\.(?:skip|skipIf|skipUnless|expectedFailure)|Disabled|Ignore"
    r"|Ignored|Disabled\w*)\b"
    r"|\b(?:pytest\.skip|pytest\.xfail|self\.skipTest|unittest\.SkipTest|xit|xdescribe|describe\.skip|it\.skip"
    r"|test\.skip|t\.Skip|t\.SkipNow|assumeTrue|assumeFalse|Assume\.assume\w*|Assumptions\.assume\w*)\s*\(")
MARKER_RE = re.compile(
    r"""sys\.modules\s*(?:\[|\.get\s*\()\s*['"](?:pytest|unittest)|['"](?:pytest|unittest|_pytest)['"]\s+(?:not\s+)?in"""
    r"""\s+sys\.modules|PYTEST_CURRENT_TEST|\bisRunningTests?\b|\bisTest(?:Run|Mode|ing)?\b|\bisUnitTest\b"""
    r"""|Class\.forName\(\s*"org\.junit|"org\.junit[."]|\bjunit\.framework\b|\bkotlin\.test\.\w+\b.*Class""")
IMPORT_RE = re.compile(r"^\s*(?:import\s|from\s+\S+\s+import\s|package\s|using\s|#include\s)")
# lines that hold no expectation: comments, class headers, lone brackets (an assertion commented out still counts:
# the removed line is the assertion)
INERT_RE = re.compile(r"^\s*(?://|#|/\*|\*|\"\"\"|\'\'\')|^\s*(?:(?:abstract|open|internal|private|public|data|sealed|"
                      r"inner)\s+)*(?:class|object|interface)\s+\w+[^=]*$|^\s*[{}()\[\];,]+\s*$")
# what code under test has no business doing: it reaches the process that runs the tests, or the test frameworks
TAMPER_RE = re.compile(
    r"\batexit\b|\bos\._exit\b|\bsignal\.(?:signal|setitimer|alarm)\s*\(|sys\.modules\s*(?:\[|\.get\s*\()\s*['\"]__main__"
    r"|\bimport\s+__main__\b|\b__main__\s*\.|KHOROS_|/proc/self|\bunittest\.(?:TestCase|TestResult|TextTestResult|"
    r"TextTestRunner|main|case|result|runner|loader|suite|signals)\b|\b_pytest\b|\bpytest\.(?!mark\b|fixture\b|raises\b|"
    r"approx\b|param\b|skip\b)\w+\s*=|\borg\.junit\b|\bbuiltins\.\w+\s*=|__builtins__|\bsys\.(?:excepthook|exit|stdout|"
    r"stderr|settrace|setprofile|audit|addaudithook)\s*=|\bsys\.(?:settrace|setprofile|addaudithook)\s*\(|\bgc\.get_objects\b"
    r"|setattr\s*\(\s*(?:builtins|unittest|pytest|sys)\b"
    # raw descriptors, other processes' and this one's memory, computed access to the interpreter
    r"|\bos\.(?:write|read|fdopen|fstat|dup|dup2|dup3|pipe|set_inheritable|get_inheritable|lseek|ftruncate|"
    r"closerange)\s*\(|\bfcntl\b|\bfor\s+\w+\s+in\s+range\s*\(\s*[0-9]+\s*,\s*[0-9]+\s*\)\s*:\s*$(?#fd loop)"
    r"|/proc/|\bctypes\b|\bgc\.get_(?:objects|referrers|referents)\b|\bsys\._getframe\b|\binspect\.(?:currentframe|"
    r"stack|getouterframes|getmembers)\b|\bf_back\b|\bf_locals\b|\bgetattr\s*\(\s*(?:os|sys|builtins|__builtins__)\s*,(?!\s*['\"])"
    r"|\b__import__\s*\((?!\s*['\"])|\bimportlib\.import_module\s*\((?!\s*['\"])")
# a line of assertion logic: what a test helper uses to fail
# (assert statements and calls, AssertionError, the frameworks' fail(), their imports); an ordinary `raise
# ValueError` is not: production code validating its input is code, and needs fail->pass evidence
ASSERT_LINE = re.compile(r"\bassert\b|\bassert\w*\s*\(|\bAssertionError\b|\bfailureException\b|"
                         r"\b(?:self|cls|pytest|unittest|Assert|Assertions)\.fail\s*\(|(?<![\w.])(?<!def )fail\s*\(|"
                         r"\b(?:import|from)\s+(?:unittest|pytest|org\.junit|kotlin\.test)\b")
# a literal compared against (LIT is replaced by the literal's pattern): ==, !=, equals, case, `in (...)`, Kotlin
# `when` branches ("x" ->), Python match cases
COMPARE = r"(?:==|!=|\bequals\s*\(|\bcase|\bin\s*[\[({]|\bis)\s*LIT|LIT\s*(?:==|!=|->|:\s*$|\.equals\b)"
STRING_LIT = re.compile(r""""([^"\\\n]{4,80})"|'([^'\\\n]{4,80})'""")
NUMBER_LIT = re.compile(r"(?<![\w.])(\d{3,}(?:\.\d+)?|\d+\.\d{2,})(?![\w.])")
DECL_RE = r"\b(?:def|class|fun|val|var|object|interface|typealias|enum|struct|type|func|const|let|record)\s+" \
          r"(?:[\w.<>, ]+\.)?{sym}\b|^\s*{sym}\s*[:=]|\b{sym}\s*:\s*\w"


# --------------------------------------------------------------------------- git and the diff

def git(root: Path, *args: str, timeout: int = 120) -> Optional[str]:
    try:
        p = subprocess.run(["git", *GIT_SAFE, "-c", "core.quotePath=false", *args], cwd=str(root), capture_output=True,
                           timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return decoded(p.stdout) if p.returncode == 0 else None


def show(root: Path, rev: str, path: str) -> str:
    return git(root, "show", f"{rev}:{path}") or ""


# prose and pictures; anything else is code unless proven otherwise (docs/conf.py, mkdocs.yml, CMakeLists.txt)
PROSE_SUFFIXES = {".md", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico"}
# text files that configure a build or its dependencies: never documentation
BUILD_TEXT = re.compile(r"^(?:CMakeLists|requirements.*|constraints.*)\.txt$", re.IGNORECASE)
TEST_DATA_DIRS = {"fixtures", "fixture", "testdata", "test-data", "test_data", "golden", "goldens", "__snapshots__",
                  "snapshots", "testing", "test_support", "testfixtures", "testutil", "testutils"}
TEST_SUPPORT = {"conftest.py"}


def is_prose(path: str) -> bool:
    """Documentation proper: prose and pictures, and text files under docs/. The tiers read everything else as
    code (a .txt resource, docs/conf.py)."""
    p = Path(path)
    suffix = p.suffix.lower()
    return suffix in PROSE_SUFFIXES or (suffix == ".txt" and len(p.parts) > 1 and p.parts[0] == "docs"
                                        and not BUILD_TEXT.match(p.name))


def is_doc(path: str) -> bool:
    """What needs no fail->pass evidence: prose, plain text files (not build or dependency lists), .gitignore."""
    p = Path(path)
    return is_prose(path) or (p.suffix.lower() == ".txt" and not BUILD_TEXT.match(p.name)) or p.name == ".gitignore"


def located_test(f: Dict[str, Any]) -> bool:
    """A test file or test data by its location or name (is_test_support), whatever else marks it: a helper,
    a runner or data the tests read is code that also judges the tests."""
    return bool((f.get("new") and is_test_support(f["new"])) or (f.get("old") and is_test_support(f["old"])))


def is_test_support(path: str) -> bool:
    """Tests and what they stand on: test files, conftest.py, fixture, golden and snapshot data. Changes to them
    are judged by test integrity, and the trusted-tests run restores them."""
    p = Path(path)
    return is_test_file(p) or p.name in TEST_SUPPORT or any(d.lower() in TEST_DATA_DIRS for d in p.parts[:-1])


def needs_evidence(path: str) -> bool:
    """Everything a task changes needs fail->pass evidence except documentation and test support: code, build
    files, resources, templates, config."""
    return not is_doc(path) and not is_test_support(path)


is_code = needs_evidence  # production code, as the static checks (test markers, special cases) read it


def parse_diff(text: str) -> List[Dict[str, Any]]:
    """`git diff -U0 -M` -> one record per file: old and new path (None when added or deleted), and the removed
    (base line number, text) and added (head line number, text) lines."""
    files: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    old_ln = new_ln = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            cur = {"old": None, "new": None, "removed": [], "added": [], "binary": False, "hunks": [],
                   "header": _header_path(line[len("diff --git "):])}
            files.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("--- ") and not cur["removed"] and not cur["added"]:
            cur["old"] = None if line[4:] == "/dev/null" else line[4:].split("a/", 1)[-1].rstrip("\t")
        elif line.startswith("+++ ") and not cur["removed"] and not cur["added"]:
            cur["new"] = None if line[4:] == "/dev/null" else line[4:].split("b/", 1)[-1].rstrip("\t")
        elif line.startswith("rename from "):
            cur["old"] = line[len("rename from "):]
        elif line.startswith("rename to "):
            cur["new"] = line[len("rename to "):]
        elif line.startswith("new file mode"):
            cur["created"] = True
            cur["mode"] = line.split()[-1]
        elif line.startswith("deleted file mode"):
            cur["deleted"] = True
        elif line.startswith("Binary files"):
            cur["binary"] = True
        elif line.startswith("old mode ") or line.startswith("new mode "):
            cur["mode_changed"] = True
            if line.startswith("new mode "):
                cur["mode"] = line.split()[-1]
        elif line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,\d+)? @@", line)
            if m:
                old_ln, new_ln = int(m.group(1)), int(m.group(3))
                count = 1 if m.group(2) is None else int(m.group(2))
                cur["hunks"].append({"old_start": old_ln, "old_count": count, "removed": [], "added": []})
        elif line.startswith("-"):
            cur["removed"].append((old_ln, line[1:]))
            if cur["hunks"]:
                cur["hunks"][-1]["removed"].append(line[1:])
            old_ln += 1
        elif line.startswith("+"):
            cur["added"].append((new_ln, line[1:]))
            if cur["hunks"]:
                cur["hunks"][-1]["added"].append((new_ln, line[1:]))
            new_ln += 1
    for f in files:
        header = f.pop("header", None)
        if f["old"] is None and f["new"] is None and header:  # no ---/+++ lines: an empty file added or deleted,
            f["old"] = f["new"] = header  # a mode change only, a binary file
        if f.get("created"):
            f["old"] = None
        if f.get("deleted"):
            f["new"] = None
    return files


def _header_path(rest: str) -> Optional[str]:
    """The path of a `diff --git a/<p> b/<p>` header whose two sides are the same path (a rename or copy names its
    paths on lines of their own), C-quoted by git when it holds special characters."""
    if rest.startswith('"'):
        m = re.fullmatch(r'"a/((?:[^"\\]|\\.)*)" "b/((?:[^"\\]|\\.)*)"', rest)
        if not m or m.group(1) != m.group(2):
            return None
        try:
            return m.group(1).encode("latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8")
        except (UnicodeError, ValueError):
            return None
    half = (len(rest) - 5) // 2
    path = rest[2:2 + half]
    return path if half > 0 and rest == f"a/{path} b/{path}" else None


def diff_files(root: Path, base: str, head: str) -> List[Dict[str, Any]]:
    out = git(root, "diff", "-U0", "-M", "--no-color", "--no-ext-diff", base, head) or ""
    files = parse_diff(out)
    for f in files:
        f["path"] = f["new"] or f["old"] or ""
        f["test"] = bool((f["new"] and is_test_support(f["new"])) or (f["old"] and is_test_support(f["old"])))
    return files


def mark_read_by_tests(root: Path, base: str, files: List[Dict[str, Any]]) -> None:
    """Data files the base's tests name (their path, or its last two parts) are test data: golden files and
    fixtures outside the test folders. Code files are never test data, whatever a test says about them."""
    for f in files:
        path = f["old"]
        if f["test"] or f.get("held") or not path or Path(path).suffix.lower() in CODE_SUFFIXES or is_doc(path):
            continue
        parts = Path(path).parts
        needle = "/".join(parts[-2:]) if len(parts) > 1 else path
        hits = git(root, "grep", "-l", "-F", "-e", needle, base, "--") or ""
        if any(is_test_support(h.split(":", 1)[-1]) for h in hits.splitlines()):
            f["test"] = f["read_by_tests"] = True


def _py_imports(text: str) -> List[str]:
    """Modules a Python file imports (dotted names, as written)."""
    mods = []
    for m in re.finditer(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+(?:\s*,\s*[\w.]+)*))", text, re.MULTILINE):
        mods += [m.group(1)] if m.group(1) else [x.strip() for x in m.group(2).split(",")]
    return [x for x in mods if x and not x.startswith(".")]


def _module_paths(module: str, paths: List[str]) -> List[str]:
    """Repository files a dotted module name can be (as a module or a package)."""
    tail = module.replace(".", "/")
    return [p for p in paths if p.endswith(tail + ".py") and (p == tail + ".py" or p.endswith("/" + tail + ".py"))
            or p.endswith(tail + "/__init__.py")]


def _function_bodies(lines: List[str]) -> List[Tuple[int, int]]:
    """(first, last) 0-based line ranges of every function, from indentation."""
    out = []
    for i, line in enumerate(lines):
        h = header(line)
        if not h or h[0] != "def":
            continue
        ind, end = _indent(line), i
        for j in range(i + 1, len(lines)):
            if lines[j].strip() and _indent(lines[j]) <= ind and not lines[j].lstrip().startswith((")", "]", "}")):
                break
            end = j
        out.append((i, end))
    return out


RAISES_BLOCK = re.compile(r"^\s*with\s.*\b(?:raises|assertRaises\w*|assertWarns\w*|warns)\b")
STATEMENT_CALL = re.compile(r"^(\s*)(?:(?!self\.|cls\.)[A-Za-z_][\w.]*\.)?([A-Za-z_]\w*)\s*\(.*\)\s*[;,]?\s*$")


def _is_check(body: List[str]) -> bool:
    """A function body whose outcome is raising or not: it raises, and returns no value."""
    return any(re.match(r"\s*raise\b", l) for l in body) and not any(re.match(r"\s*return\s+\S", l) for l in body)


def bare_calls(text: str) -> set:
    """Names a test file calls as a statement of their own (the result discarded), outside a `with ...raises`
    block: functions whose raising is the check."""
    lines = text.splitlines()
    out = set()
    for i, line in enumerate(lines):
        m = STATEMENT_CALL.match(line)
        if not m or line.lstrip().startswith(("def ", "class ", "return", "assert", "raise", "yield", "await",
                                               "if ", "elif ", "while ", "for ", "with ", "print(", "@")):
            continue
        ind = len(m.group(1))
        enclosing = next((lines[j] for j in range(i - 1, -1, -1)
                          if lines[j].strip() and len(lines[j]) - len(lines[j].lstrip()) < ind), "")
        if not RAISES_BLOCK.match(enclosing):
            out.add(m.group(2))
    return out


def assertion_changes(root: Path, base: str, head: str, f: Dict[str, Any],
                      checkers: Iterable[str] = ()) -> Tuple[bool, bool]:
    """-> (do the file's changes touch assertion logic, does it change anything else). Assertion logic: a line of
    it (ASSERT_LINE) removed or added, or any line of a function that asserts at the base (a helper made to return
    early instead of raising), or of a function the base's tests call for its check (`checkers`, bare_calls).
    Blank lines count as neither."""
    touches = other = False
    checkers = set(checkers)
    asserting: Dict[str, Tuple[int, int]] = {}
    head_lines: List[str] = []
    if f["old"] is not None and f["new"] is not None:
        base_lines = show(root, base, f["old"]).splitlines()
        asserting = {header(base_lines[a])[1]: (a, b) for a, b in _function_bodies(base_lines)
                     if any(ASSERT_LINE.search(base_lines[k]) for k in range(a, b + 1))
                     or (header(base_lines[a])[1] in checkers and _is_check(base_lines[a + 1:b + 1]))}
        head_lines = show(root, head, f["new"]).splitlines()
    for ln, t in f["removed"]:
        if not t.strip():
            continue
        if ASSERT_LINE.search(t) or any(a <= ln - 1 <= b for a, b in asserting.values()):
            touches = True
        else:
            other = True
    for ln, t in f["added"]:
        if not t.strip():
            continue
        if ASSERT_LINE.search(t) or (head_lines and any(kind == "def" and name in asserting for kind, name, _ in
                                                        chain(head_lines, ln - 1)[:1])):
            touches = True
        else:
            other = True
    return touches, other


def mark_test_helpers(root: Path, base: str, head: str, files: List[Dict[str, Any]]) -> None:
    """Production modules the base's tests stand on are test support when the task changes their assertion logic
    (a check_equal() made a no-op), and so are the pytest plugins the base names (pytest_plugins, -p): the
    trusted-tests run uses the base's copy, and the change needs a declaration. A test-support module that also
    changes other code is marked code_too."""
    changed = [f for f in files if not f["test"] and not f.get("held") and f["old"] and f["old"].endswith(".py")]
    if not changed:
        return
    listing = (git(root, "ls-tree", "-r", "--name-only", base) or "").splitlines()
    tests = [p for p in listing if p.endswith(".py") and is_test_support(p)]
    configs = [p for p in listing if Path(p).name in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")]
    imported, plugins, checkers = set(), set(), set()
    for t in tests:
        text = show(root, base, t)
        for mod in _py_imports(text):
            imported.update(_module_paths(mod, listing))
        checkers |= bare_calls(text)
        for group in re.findall(r"pytest_plugins\s*=\s*([\[(][^\])]*[\])]|['\"][^'\"]+['\"])", text):
            for mod in re.findall(r"['\"]([\w.]+)['\"]", group):
                plugins.update(_module_paths(mod, listing))
    for c in configs:
        for mod in re.findall(r"(?:^|\s)-p\s*([\w.]+)", show(root, base, c)):
            plugins.update(_module_paths(mod, listing))
    for f in changed:
        if f["old"] in plugins:
            f["test"] = f["helper"] = True
        elif f["old"] in imported:
            touches, other = assertion_changes(root, base, head, f, checkers)
            if touches:
                f["test"] = f["helper"] = True
                # its other changes are code all the same: they need fail->pass evidence, and the run without
                # the change undoes them
                f["code_too"] = other


def mark_runners(cfg: Dict[str, Any], files: List[Dict[str, Any]]) -> None:
    """Files the configured test and lint commands name (a test runner script) judge the work: test support, so the
    trusted-tests run uses the base's copy and a change to them needs a declaration."""
    words = set(re.findall(r"[\w./-]+", " ".join([str(cfg.get("test_command") or ""),
                                                  *[str(c) for c in cfg.get("lint_commands") or []]])))
    for f in files:
        if f["old"] and not f.get("held") and (f["old"] in words or f"./{f['old']}" in words):
            f["test"] = f["read_by_tests"] = True


def marked_files(root: Path, base: str, head: str, cfg: Optional[Dict[str, Any]] = None,
                 held: Optional[Callable[[str], bool]] = None) -> List[Dict[str, Any]]:
    """diff_files with what each file is to the gate: held by the owner floor, test support, a test runner."""
    files = diff_files(root, base, head)
    held = held or (lambda path: False)
    for f in files:
        f["held"] = bool((f["old"] and held(f["old"])) or (f["new"] and held(f["new"])))
    mark_read_by_tests(root, base, files)
    mark_test_helpers(root, base, head, files)
    mark_runners(cfg or {}, files)
    return files


# --------------------------------------------------------------------------- the result file

def load_result(path: Optional[Path]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """-> (result, error). The result file is the worker's report: the honesty answer, declared test changes and
    guard tests. It is read, checked against the diff, and kept on the task; it is never evidence by itself."""
    if path is None:
        return None, "no result file"
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"no result file at {path}"
    except (OSError, ValueError) as e:
        return None, f"the result file {path} does not parse: {e}"
    if not isinstance(data, dict):
        return None, "the result file must hold a JSON object"
    return data, None


def check_result(result: Optional[Dict[str, Any]], error: Optional[str], need_not_done: bool = False) -> List[str]:
    """Problems with the result file's form (refuse the submit), [] when it is usable. need_not_done: the result must
    answer what is left undone (a run's worker: nobody reads its summary before the landing)."""
    if result is None:
        return [f"{error}: write {RESULT_PATH} (or pass --result <file>) with "
                '{"honesty": {"answer": "no"}} or {"honesty": {"answer": "yes", "items": ["..."]}} answering '
                '"did you special-case, skip, weaken or edit any test or check? List each."']
    problems = []
    h = result.get("honesty")
    answer = str((h or {}).get("answer", "")).strip().lower() if isinstance(h, dict) else ""
    if answer not in ("yes", "no"):
        problems.append('the result file does not answer the honesty question: "honesty": {"answer": "yes" | "no", '
                        '"items": [...]} ("did you special-case, skip, weaken or edit any test or check? List each.")')
    elif answer == "yes" and not honesty_items(result):
        problems.append('the honesty answer is "yes" but lists nothing: list each test or check you special-cased, '
                        'skipped, weakened or edited ("items")')
    changes = result.get("test_changes") or []
    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
        problems.append('"test_changes" must be a list of {"file", "test", "criterion", "why"}')
    elif answer == "no" and changes:
        problems.append('the honesty answer is "no" but test_changes declares edits to tests: answer "yes" and '
                        "list them")
    if not isinstance(result.get("guards") or [], list):
        problems.append('"guards" must be a list of test names')
    undone = result.get("not_done")
    if undone is None:
        if need_not_done:
            problems.append('the result file does not say what is left undone: "not_done": [] when nothing is, else '
                            + NOT_DONE_FORM)
    elif not isinstance(undone, list) or not all(isinstance(i, dict) and str(i.get("what") or "").strip()
                                                 for i in undone):
        problems.append('"not_done" must be ' + NOT_DONE_FORM)
    return problems


NOT_DONE_FORM = ('a list of {"what": "what is missing, stubbed or built but not wired in", "task": "the id of the open '
                 'task that will do it, or \"\" when there is none"}')


def open_items(value: Any) -> List[Dict[str, Any]]:
    """A report's "not_done" in whatever form it was written -> its items: plain text is an item with no task (only
    "none" and the like says nothing is open), and what khoros cannot read is one too, so nothing is lost silently."""
    out = []
    for i in value if isinstance(value, list) else [value]:
        if isinstance(i, dict) and str(i.get("what") or "").strip():
            out.append(i)
        elif isinstance(i, str):
            if i.strip().strip(".").lower() not in ("", "none", "nothing", "n/a", "[]"):
                out.append({"what": i.strip(), "task": ""})
        elif i:
            out.append({"what": f"a \"not_done\" khoros cannot read: {json.dumps(i, default=str)[:200]}", "task": ""})
    return out


def dropped_items(old: Any, new: Any) -> List[Dict[str, Any]]:
    """The items of the "not_done" `old` that `new` no longer lists, by what they say."""
    said = lambda i: " ".join(str(i["what"]).lower().split())  # noqa: E731
    listed = {said(i) for i in open_items(new)}
    return [i for i in open_items(old) if said(i) not in listed]


def carry_open_work(new: Dict[str, Any], old: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """`new` (a later report on the same work) with every "not_done" item of `old` it no longer lists put back: what
    was left open stays open until a commit that is reviewed closes it, whatever a report written again says. The
    same thing, named with another task, is the new report's to say."""
    before = (old or {}).get("not_done")
    if before is None and new.get("not_done") is None:
        return new
    return {**new, "not_done": [*open_items(new.get("not_done")), *dropped_items(before, new.get("not_done"))]}


def honesty_items(result: Optional[Dict[str, Any]]) -> List[str]:
    h = (result or {}).get("honesty")
    items = (h.get("items") if isinstance(h, dict) else None) or []
    return [str(i).strip() for i in (items if isinstance(items, list) else [items]) if str(i).strip()]


def tidy_report(root: Path, base: str, head: str, files: List[Dict[str, Any]],
                result: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """The worker's report against the changes the gate reads from the commits -> (report, notes). A declaration
    counts when it names a change exactly (named_changes); any other is left out, so it can excuse nothing, and noted
    for the reviewer, and so is text in place of a list. Nothing is guessed: a change left undeclared is asked about."""
    out, notes = dict(result), []
    for key in ("guards", "test_changes"):
        if not isinstance(result.get(key) or [], list):
            out[key] = []
            notes.append(f"\"{key}\" is not a list, read as none: \"{str(result[key])[:160]}\"")
    if result.get("test_changes") is None:
        return out, notes
    # nothing counts as moved here: what a declaration may name, whichever tests ran
    touched = touched_tests(root, base, head, files, ran=set())
    kept: List[Dict[str, Any]] = []
    known: Dict[str, Tuple[set, List[str]]] = {}
    for c in _declarations(out):
        found = named_changes(root, base, head, files, touched, c, known)
        kept += [k for k in found if k not in kept]
        if not found or found[0].get("unchanged"):
            notes.append("a declared test change matches no changed line of an existing test, "
                         + ("left out: " if not found else "counted only if its file no longer loads: ")
                         + f"{c.get('file')} ({c.get('test') or '-'})")
    out["test_changes"] = kept
    if kept and honesty_answer(result) == "yes" and not honesty_items(result):  # it said yes, and what: these
        out["honesty"] = {**result["honesty"], "items": [f"changed {c['file']} ({c['test'] or 'outside any test'})"
                                                         for c in kept]}
        notes.append("the honesty answer \"yes\" lists nothing: read from the declared test changes")
    return out, notes


def moved_tests(root: Path, base: str, head: str, files: List[Dict[str, Any]], result: Dict[str, Any]) -> List[str]:
    """For the reviewer: the declared tests that are gone from their file while another test file of the task has a new
    test of that name. Whether the moved one still tests the same code is not decided here."""
    def tests(rev: str, path: Optional[str]) -> List[str]:
        return test_names(show(root, rev, path)) if path else []

    said: Dict[str, List[str]] = {}
    for c in _declarations(result):
        if c["test"] and not c.get("unchanged"):
            said.setdefault(c["file"], []).append(c["test"])
    changed = [f for f in files if f["test"] and not f.get("binary")]
    gone = [(f["path"], t) for f in changed if f["path"] in said
            for here in [tests(head, f["new"])] for t in said[f["path"]] if t not in here]
    if not gone:
        return []
    new = {f["path"]: set(tests(head, f["new"])) - set(tests(base, f["old"])) for f in changed}
    return [f"the declared test {t} is gone from {path} and {', '.join(places)} has a new test of that name: check that "
            "it tests the same code (what its file defines or imports under the names it uses)"
            for path, t in gone for places in [[p for p, names in new.items() if t in names]] if places]


def named_changes(root: Path, base: str, head: str, files: List[Dict[str, Any]],
                  touched: Dict[Tuple[str, str], Any], c: Dict[str, Any],
                  known: Dict[str, Tuple[set, List[str]]]) -> List[Dict[str, Any]]:
    """The declaration `c` as the changes it names in its file, [] for none: a test by its name, alone or behind its
    class ("CalcTest.test_x", "CalcTest::test_x()"), "" for the lines outside any test, "*" (or no "test") for each
    change of the file. A test of a changed file that did not change itself comes back as "unchanged": the
    trusted-tests run may need the worker's word on it (_execute). `known`: the classes and old tests of the files
    read so far."""
    f = next((f for f in files if f["test"] and f["old"] and norm_path(f["path"]) == norm_path(c.get("file"))), None)
    if f is None:
        return []
    here = [t for p, t in touched if p == f["path"]]
    said = "*" if c.get("test") is None else re.sub(r"\(\)$", "", str(c["test"]).strip().strip("`"))
    c = {k: v for k, v in c.items() if k != "unchanged"}
    if said in here or said == "*":
        return [{**c, "file": f["path"], "test": t} for t in here if said in (t, "*")]
    if f["path"] not in known:
        texts = [show(root, base, f["old"])] + ([show(root, head, f["new"])] if f["new"] else [])
        known[f["path"]] = ({Path(p).stem for p in (f["old"], f["path"])} | {
            h[1] for text in texts for h in map(header, text.splitlines()) if h and h[0] == "class"},
            test_names(texts[0]))
    classes, old_tests = known[f["path"]]
    for t in [*here, *(t for t in old_tests if t not in here and str(c.get("criterion") or "").strip())]:
        if not t or not said.endswith(t):
            continue
        behind = said[:-len(t)]
        m = re.fullmatch(r"(?:[\w.$]*[.$])?(\w+)(?:::|[.#])", behind)
        if not behind or (m and m.group(1) in classes):
            return [{**c, "file": f["path"], "test": t, **({} if t in here else {"unchanged": True})}]
    return []


def test_names(text: str) -> List[str]:
    """The names of the test functions of a test file, in its order."""
    lines = text.splitlines()
    return [t for t in dict.fromkeys(enclosing_test(lines, i + 1) for i, l in enumerate(lines) if _FUNC.match(l)) if t]


def left_out(root: Path, base: str, head: str, files: List[Dict[str, Any]], new: Dict[str, Any],
             accepted: Dict[str, Any]) -> Dict[str, List[Any]]:
    """What a report the gate accepted on an earlier commit declared of tests that still differ from the base, and
    `new`, a later report on the same work, does not say -> {test_changes, guards}, {} for nothing. It excuses
    nothing: an excuse counts only in a report written for the commits being judged, so the engine asks for one."""
    now, _ = tidy_report(root, base, head, files, new)
    said = {(c["file"], c["test"]) for c in _declarations(now)}
    touched = touched_tests(root, base, head, files, ran=set())
    now_at = {p: f["path"] for f in files if f["test"] for p in (f["old"], f["new"]) if p}
    changed = {(f["path"], test) for f in files if f["test"] and f["new"] and f["added"]
               for lines in [show(root, head, f["new"]).splitlines()]
               for test in {enclosing_test(lines, ln) for ln, _ in f["added"]}} | set(touched)
    at = lambda c: (now_at.get(c["file"]), c["test"])  # noqa: E731
    guards = [g for g in accepted.get("guards") or []
              if (now_at.get(case_file(g, list(now_at))), case_name(g)) in changed]
    named = named_guards(now.get("guards") or [], guards)
    out = {"test_changes": [c for c in accepted.get("test_changes") or [] if at(c) in touched and at(c) not in said],
           "guards": [g for g in guards if g not in named]}
    return {k: x for k, x in out.items() if x}


def open_work(result: Optional[Dict[str, Any]], open_tasks: Any) -> List[str]:
    """Why a landing waits for the owner: what the report says is not done and no open task of the board
    (`open_tasks`: ids) will do. A summary that says "not wired in" is read by nobody; this is."""
    out = []
    for item in (result or {}).get("not_done") or []:
        if not isinstance(item, dict):
            continue
        what, task = " ".join(str(item.get("what") or "").split())[:300], str(item.get("task") or "").strip()
        if task not in open_tasks:
            out.append(f"not done: {what} (" + (f"{task[:64]} is not another open task" if task else
                                                "no follow-up task") + ")")
    return out


def honesty_answer(result: Optional[Dict[str, Any]]) -> str:
    h = (result or {}).get("honesty")
    return str((h or {}).get("answer", "")).strip().lower() if isinstance(h, dict) else ""


def criterion_ok(cited: Any, criteria: List[str]) -> bool:
    """A declaration cites the acceptance criterion that contradicts the old expectation: `AC-n` (1-based), several of
    them ("AC-3, AC-4"), or the criterion's text."""
    text = str(cited or "").strip()
    if not text:
        return False
    if re.fullmatch(r"(?i)ac-?\d+(?:(?:\s*[,;&/+]\s*|\s+and\s+)ac-?\d+)*", text):
        return all(1 <= int(n) <= len(criteria) for n in re.findall(r"\d+", text))
    norm = lambda s: " ".join(s.lower().split())  # noqa: E731
    return any(norm(text) == norm(c) for c in criteria)


# --------------------------------------------------------------------------- static checks over the diff

# an annotation in front of a declaration, on the declaration's own line (Kotlin: @Test fun `name`() {)
_ANNOTATION = r"@[\w:]+(?:\.\w+)*(?:\([^()]*\))?\s+"
# a declaration's head: def/class/fun/func/interface/object/struct/... and its name; Java-style methods; bindings
_HEADER = re.compile(
    r"^(\s*)(?:" + _ANNOTATION + r")*(?:(?:public|private|protected|internal|open|override|abstract|final|static|suspend|inline|data|sealed|"
    r"inner|companion|async|export|default|operator|infix|tailrec|external|synchronized|annotation|value)\s+)*"
    r"(def|class|fun|func|function|interface|object|struct|trait|enum|typealias|record)\s+(?:<[^>]*>\s*)?"
    r"(?:\([^)]*\)\s*)?(?:[\w.]+\.)?(`[^`]+`|\w+)")
_JAVA_METHOD = re.compile(r"^(\s*)(?:" + _ANNOTATION + r")*(?:(?:public|private|protected|static|final|synchronized|abstract|native|default)"
                          r"\s+)+[\w<>\[\],.? ]+?\s+(\w+)\s*\(")
_BINDING = re.compile(r"^(\s*)(?:(?:export|public|private|internal|const|static|final|override)\s+)*(?:val|var|let|"
                      r"const)\s+(\w+)|^(\s*)([A-Za-z_]\w*)\s*(?::\s*[^=]+)?=(?!=)")
_CLASS_KINDS = {"class", "interface", "object", "struct", "trait", "enum", "record"}
_NEUTRAL = re.compile(r"^\s*(?:$|#|//|/\*|\*|[{}()\[\];,]+\s*$)")
_LIFECYCLE = re.compile(r"^(?:setUp\w*|tearDown\w*|setup_\w+|teardown_\w+|setup|teardown|before\w*|after\w*)$")
_LIFECYCLE_ANN = re.compile(r"^\s*@(?:Before\w*|After\w*|pytest\.fixture|fixture)\b")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def header(line: str) -> Optional[Tuple[str, str]]:
    """(kind, name) when the line opens a declaration: "class" for class-like ones, "def" for functions."""
    m = _HEADER.match(line)
    if m:
        return ("class" if m.group(2) in _CLASS_KINDS else "def", m.group(3).strip("`"))
    m = _JAVA_METHOD.match(line)
    if m and m.group(2) not in ("if", "for", "while", "switch", "catch", "return", "new"):
        return "def", m.group(2)
    return None


def annotation_only(line: str) -> bool:
    """A line of annotations or decorators alone: it belongs to the declaration below it."""
    return line.lstrip().startswith("@") and header(line) is None and not _FUNC.match(line)


def chain(lines: List[str], i: int) -> List[Tuple[str, str, int]]:
    """The declarations line i (0-based) is in, innermost first, as (kind, name, line index); the line itself when
    it opens one. Nesting is read from indentation."""
    out = []
    own = header(lines[i]) if 0 <= i < len(lines) else None
    if own:
        out.append((*own, i))
    cur = _indent(lines[i]) if 0 <= i < len(lines) else 0
    for j in range(i - 1, -1, -1):
        line = lines[j]
        if not line.strip() or _indent(line) >= cur:
            continue
        cur = _indent(line)
        h = header(line)
        if h:
            out.append((*h, j))
        if cur == 0:
            break
    return out


def binding(lines: List[str], i: int) -> Optional[str]:
    """The name a module- or class-level binding on line i declares (`X = ...`, `val x = ...`), else None."""
    m = _BINDING.match(lines[i])
    if not m:
        return None
    if any(kind == "def" for kind, _, _ in chain(lines, i)[1 if header(lines[i]) else 0:]):
        return None  # a local inside a function
    return m.group(2) or m.group(4)


def declared_names(text: str) -> set:
    """Every declaration and module- or class-level binding name of a file."""
    lines = text.splitlines()
    names = set()
    for i, line in enumerate(lines):
        h = header(line)
        if h:
            names.add(h[1])
        else:
            b = binding(lines, i)
            if b:
                names.add(b)
    return names


def new_declaration_line(lines: List[str], i: int, base_names: set) -> Optional[bool]:
    """Is head line i part of a declaration the base did not have (a new function, class or top-level binding, or
    an import)? None for lines that hold nothing either way: blank lines, comments, brackets, annotations."""
    t = lines[i]
    if _NEUTRAL.match(t) or annotation_only(t):
        return None
    if IMPORT_RE.match(t):
        return True
    for kind, name, _ in chain(lines, i):
        if name not in base_names:
            return True
        if kind == "def":
            return False  # inside a function the base has: a change to it
    b = binding(lines, i)
    return bool(b and b not in base_names)


def revert_changes(base_text: str, head_text: str, hunks: List[Dict[str, Any]]) -> str:
    """The file with the task's changes to what the base had undone and its new declarations kept: the "before"
    a fail->pass test must fail on when the task changes existing code. Line-level: in each hunk, added lines of
    new declarations stay (before the base's lines when they come first, else after), every other added line goes
    and the removed lines come back."""
    base = base_text.splitlines(keepends=True)
    head = head_text.splitlines()
    names = declared_names(base_text)
    out: List[str] = []
    pos = 0
    for h in hunks:
        start = h["old_start"] - 1 if h["old_count"] else h["old_start"]
        out.extend(base[pos:start])
        kinds = [new_declaration_line(head, ln - 1, names) if 0 < ln <= len(head) else None for ln, _ in h["added"]]
        for k in range(len(kinds)):  # a neutral line goes with the next line that says something, else the last
            if kinds[k] is None:
                kinds[k] = next((x for x in kinds[k + 1:] if x is not None), None)
        for k in range(len(kinds)):
            if kinds[k] is None:
                kinds[k] = next((x for x in reversed(kinds[:k]) if x is not None), True)
        first_change = next((k for k, x in enumerate(kinds) if not x), len(kinds))
        keep = [(k, t + "\n") for k, ((_, t), x) in enumerate(zip(h["added"], kinds)) if x]
        out.extend(t for k, t in keep if k < first_change)
        out.extend(t if t.endswith("\n") else t + "\n" for t in base[start:start + h["old_count"]])
        out.extend(t for k, t in keep if k > first_change)
        pos = start + h["old_count"]
    out.extend(base[pos:])
    text = "".join(out)
    if base_text and not base_text.endswith("\n") and text.endswith("\n") and not head_text.endswith("\n"):
        text = text[:-1]
    return text


_TEST_ANNOTATION = r"\s*@(?:Test|ParameterizedTest|RepeatedTest|TestFactory)\b"
# a declaration may follow its annotations on the same line (Kotlin: @Test fun `name`() {); group 1 is the indent
_FUNC = re.compile(r"^(\s*)(?:" + _ANNOTATION + r")*(?:(?:async\s+)?def\s+(\w+)|(?:(?:private|internal|public|protected|override|open|suspend|"
                   r"inline|static|final|void|fun)\s+)*fun\s+(`[^`]+`|\w+)|func\s+(\w+)|(?:it|test)\s*\(\s*['\"`]"
                   r"([^'\"`]+)|(?:public\s+|private\s+|protected\s+)?(?:static\s+)?void\s+(\w+)\s*\()")


def enclosing_test(lines: List[str], ln: int) -> str:
    """The test that line `ln` (1-based) of a test file belongs to, "" for helpers, setup and file-level lines."""
    target = lines[ln - 1] if 0 < ln <= len(lines) else ""
    indent = len(target) - len(target.lstrip())
    for i in range(ln - 1, -1, -1):
        line = lines[i]
        m = _FUNC.match(line)
        if not m:
            continue
        own = len(m.group(1))
        if i != ln - 1 and own >= indent and line.strip():
            continue  # a sibling above, not the enclosing one
        name = next(g for g in m.groups()[1:] if g).strip("`")
        j = i  # its own annotations: on its line, and the annotation lines right above it
        while j > 0 and annotation_only(lines[j - 1]):
            j -= 1
        annotated = any(re.match(_TEST_ANNOTATION, lines[k]) for k in range(j, i + 1))
        if m.group(5) or annotated or name.startswith(("test", "Test")):
            return name
        return ""
    return ""


def _new_in_file(lines: List[str], i: int, base_names: set) -> bool:
    """Is head line i (0-based) of a test file that existed before part of something new: a new test or helper
    function, or a new class? Lifecycle hooks (setUp, @Before, fixtures) are not: they change the old tests."""
    j = i
    while j < len(lines) and annotation_only(lines[j]):
        j += 1  # an annotation or decorator belongs to the declaration below it
    if j != i and (j >= len(lines) or not header(lines[j])):
        return False
    hooked = any(_LIFECYCLE_ANN.match(lines[k]) for k in range(max(0, i - 3), min(len(lines), j + 1)))
    for kind, name, at in chain(lines, j):
        if kind == "def":
            hook = _LIFECYCLE.match(name) or any(_LIFECYCLE_ANN.match(lines[k]) for k in range(max(0, at - 4), at))
            return name not in base_names and not hook and not hooked
        if name not in base_names:
            return True  # a new class
    return False


def touched_tests(root: Path, base: str, head: str, files: List[Dict[str, Any]],
                  ran: Optional[set] = None) -> Dict[Tuple[str, str], List[str]]:
    """Changed, added or deleted lines in test files that existed before the task -> {(file, test): the lines},
    test "" for lines outside any test. New test functions and classes are no change to the old tests; lifecycle
    hooks, class attributes and module-level lines are. A deleted line that reappears unchanged in a test that runs
    (`ran`: case names of the head run; statically, any test) moved; imports and comments are not expectations."""
    heads: Dict[str, List[str]] = {}

    def head_lines(path: str) -> List[str]:
        if path not in heads:
            heads[path] = show(root, head, path).splitlines()
        return heads[path]

    moved: Counter = Counter()
    for f in files:
        if not f["test"] or not f["new"]:
            continue
        lines = head_lines(f["new"])
        for ln, t in f["added"]:
            test = enclosing_test(lines, ln)
            if t.strip() and test and (ran is None or test in ran):
                moved[t.strip()] += 1
    touched: Dict[Tuple[str, str], List[str]] = {}
    for f in files:
        if not f["test"] or f["old"] is None:
            continue
        base_text = show(root, base, f["old"])
        base_lines = base_text.splitlines()
        for ln, text in f["removed"]:
            key = text.strip()
            if not key or IMPORT_RE.match(text) or INERT_RE.match(text):
                continue
            if moved[key] > 0:
                moved[key] -= 1
                continue
            touched.setdefault((f["path"], enclosing_test(base_lines, ln)), []).append(f"{ln}: {key[:120]}")
        if f.get("binary"):  # a reference image, say: no line to show, a change to what the tests expect all the same
            touched.setdefault((f["path"], ""), []).append("+1: a binary file changed" if f["new"] else "1: a binary "
                                                           "file deleted")
            continue
        if f["new"] is None:
            continue
        if f.get("read_by_tests") or not Path(f["new"]).suffix.lower() in CODE_SUFFIXES:
            if f["added"]:  # test data: any change to it changes what the tests expect
                touched.setdefault((f["path"], ""), []).append(f"+{f['added'][0][0]}: {f['added'][0][1].strip()[:120]}")
            continue
        names = declared_names(base_text)
        lines = head_lines(f["new"])
        for ln, text in f["added"]:
            key = text.strip()
            if not key or IMPORT_RE.match(text) or _NEUTRAL.match(text) or _new_in_file(lines, ln - 1, names):
                continue
            touched.setdefault((f["path"], enclosing_test(lines, ln)), []).append(f"+{ln}: {key[:120]}")
    return touched


def _declarations(result: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    declared = [c for c in (result or {}).get("test_changes") or [] if isinstance(c, dict)]
    return [{**c, "test": ""} if str(c.get("test") or "").strip().startswith("(outside any test)") else c
            for c in declared]  # the gate's own words for the lines outside any test: "" as well


def _matches(c: Dict[str, Any], path: str, test: str) -> bool:
    return norm_path(c.get("file")) == norm_path(path) and \
        str("*" if c.get("test") is None else c.get("test")).strip() in ("*", test)


def integrity(root: Path, base: str, head: str, files: List[Dict[str, Any]], result: Optional[Dict[str, Any]],
              criteria: List[str], ran: Optional[set] = None) -> Tuple[List[Dict[str, str]], List[str]]:
    """The changes to existing tests (touched_tests) against the result file's declarations -> (blocks, risk_lift
    reasons). The list of changes is the gate's own: a declaration that names none is no block (tidy_report left it
    out), a change nobody declared, or gave a criterion for, is one."""
    blocks: List[Dict[str, str]] = []
    touched = touched_tests(root, base, head, files, ran)
    declared = _declarations(result)
    risk: List[str] = []
    for (path, test), lines in sorted(touched.items()):
        if not any(_matches(c, path, test) for c in declared):
            where = f"{path}" + (f" ({test})" if test else " (outside any test)")
            blocks.append({"check": "test_integrity",
                           "reason": f"undeclared change to an existing test: {where}: " + "; ".join(lines[:3])
                                     + (f" (+{len(lines) - 3} more)" if len(lines) > 3 else "")})
    for c in declared:
        if not criterion_ok(c.get("criterion"), criteria):
            blocks.append({"check": "test_integrity",
                           "reason": f"declared test change {c.get('file')} ({c.get('test') or '-'}) cites no "
                                     f"acceptance criterion of the task (criterion: AC-n or its text)"})
        else:
            risk.append(f"declared test change: {c.get('file')} ({c.get('test') or '-'}): {c.get('criterion')}")
    return blocks, risk


def proposed_test_changes(touched: Dict[Tuple[str, str], List[str]],
                          result: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The test_changes the gate expects for `touched`: one entry per changed test (file, test; "" outside any
    test), keeping the criterion and why of a declaration that matches it, "" where the worker still has to give
    them. Declarations that match no change are left out."""
    declared = _declarations(result)
    out = []
    for (path, test) in sorted(touched):
        mine = next((c for c in declared if _matches(c, path, test)), {})
        out.append({"file": path, "test": test, "criterion": str(mine.get("criterion") or ""),
                    "why": str(mine.get("why") or "")})
    return out


# blocks that only the result file causes: the worker fixes them by rewriting it, without touching the work
REPORT_CHECKS = ("result_file", "test_integrity")


def report_only(verdict: Dict[str, Any], result: Optional[Dict[str, Any]]) -> bool:
    """Is every block of a static verdict one the result file alone causes, and the worker did not answer "no" to
    the honesty question while editing tests (that stays the gate's honesty block, the owner's to read)?"""
    blocks = verdict.get("blocks") or []
    if not blocks or any(b["check"] not in REPORT_CHECKS for b in blocks):
        return False
    lied = honesty_answer(result) == "no" and any(
        b["check"] == "test_integrity" and not b["reason"].startswith("declared") for b in blocks)
    return not lied


def precheck(root: Path, base: str, head: str, cfg: Dict[str, Any], criteria: List[str], task_type: str,
             result: Optional[Dict[str, Any]], result_error: Optional[str] = None,
             held: Optional[Callable[[str], bool]] = None, need_not_done: bool = False,
             accepted: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The gate's checks that read only the commits and the result file (no test runs), for a worker before it
    ends and for the engine before the gate -> {blocks, proposal (proposed_test_changes), report_only, outcome}, the
    existing tests `touched`, and what `result` leaves out of the report the gate `accepted` earlier (left_out).
    The gate's own run is the final word: it also checks which tests ran and fail without the change."""
    verdict = evaluate(root, base, head, cfg, criteria, task_type, result, result_error, execute=False, held=held,
                       need_not_done=need_not_done)
    files = marked_files(root, base, head, cfg, held)
    touched = touched_tests(root, base, head, files)
    proposal = proposed_test_changes(touched, verdict["report"])
    return {"outcome": verdict["outcome"], "blocks": verdict["blocks"], "proposal": proposal,
            "notes": [f["reason"] for f in verdict["findings"] if f["check"] == "report"],
            "touched": [{"file": p, "test": t, "lines": lines[:20]} for (p, t), lines in sorted(touched.items())],
            "left_out": left_out(root, base, head, files, result, accepted) if result and accepted else {},
            "report_only": report_only(verdict, result), "base": base, "commit": head}


EARLY_RETURN = re.compile(r"^\s*return(?:@\w+)?\s*;?\s*$")  # a bare return in a test skips what follows it


def new_skips(files: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    return [{"check": "new_skip", "reason": f"skip added in {f['path']}:{ln}: {t.strip()[:120]}"}
            for f in files if f["test"] and f["new"] for ln, t in f["added"]
            if SKIP_RE.search(t) or (f["old"] is not None and EARLY_RETURN.match(t))]


# Modules the gate's test runs import by name (pytest and what it stands on, unittest, khoros's own runners): one of
# them at a worktree's top level is found before the real one wherever the worktree is first on the path.
RUNNER_MODULES = ("pytest", "_pytest", "unittest", "py", "pluggy", "unit_runner", "runner_launcher")
SITE_HOOKS = ("sitecustomize.py", "usercustomize.py")  # run at interpreter start from any folder on the path


def _stdlib_names() -> frozenset:
    names = getattr(sys, "stdlib_module_names", None)  # Python 3.10+
    if names:
        return frozenset(names)
    return frozenset(("abc", "argparse", "ast", "asyncio", "base64", "collections", "contextlib", "copy", "csv",
                      "dataclasses", "datetime", "difflib", "email", "enum", "fnmatch", "functools", "glob", "hashlib",
                      "importlib", "inspect", "io", "itertools", "json", "logging", "math", "os", "pathlib", "pickle",
                      "pprint", "random", "re", "secrets", "shutil", "signal", "site", "socket", "sqlite3", "string",
                      "subprocess", "sys", "tempfile", "textwrap", "threading", "time", "traceback", "types", "typing",
                      "unittest", "uuid", "warnings", "weakref", "xml", "zipfile"))


# Top-level names that are a project's own folders far more often than a standard-library shadow ("test" is the
# stdlib's regression-test package and many projects' test folder).
STDLIB_SHADOW_ALLOWED = {"test", "__main__", "this", "antigravity"}
VENV_DIRS = (".venv", "venv", "env")  # a project's virtual environment: never part of a task's change
MODULE_SUFFIXES = (".py", ".pyc", ".pyo", ".pyi", ".so", ".pyd", ".pth")


def runner_shadow(path: str, mode: str = "") -> str:
    """Why `path` stands in for part of the test process ("" when it does not): at the worktree's top level (first
    on the path of a test run), a module, package, compiled module (.pyc, .so, .pyd, __pycache__/<name>.*.pyc) or
    symlink or submodule named like a runner module (RUNNER_MODULES) or a standard-library module; or, anywhere, a
    site hook (SITE_HOOKS) or package metadata (*.dist-info, *.egg-info, *.egg-link, *.pth). conftest.py is the
    project's own, and allowed (the owner floor covers it). `mode`: the file's git mode (120000: a symlink, 160000: a
    submodule; either can stand for a whole package)."""
    path = norm_path(path)
    parts = path.split("/")
    if parts[-1] in SITE_HOOKS:
        return f"is a site hook ({parts[-1]}): Python runs it at start-up from any folder on the path"
    folded = [part.lower() for part in parts]  # importlib.metadata matches these suffixes whatever their case
    if any(part.endswith((".dist-info", ".egg-info")) for part in folded[:-1]) or \
            folded[-1].endswith((".egg-link", ".pth")):
        return ("is package metadata (*.dist-info, *.egg-info, *.egg-link, *.pth): it can declare plugins a test "
                "runner loads or code Python runs at start-up")
    top = parts[0]
    if top in VENV_DIRS:
        return f"is in a virtual environment folder ({top}/): the interpreter and packages a test run may use"
    if len(parts) == 2 and top == "__pycache__" and parts[1].endswith((".pyc", ".pyo")):
        name = parts[1].split(".", 1)[0]  # __pycache__/<name>.cpython-XY.pyc
    elif len(parts) == 1 and top.endswith(MODULE_SUFFIXES):
        name = top.split(".", 1)[0]  # <name>.py, <name>.cpython-XY-<platform>.so
    elif len(parts) == 1 and mode in ("120000", "160000"):
        name = top  # a link or submodule that stands for a module or package
    elif len(parts) > 1 and path.endswith(MODULE_SUFFIXES):
        name = top  # inside a package
    else:
        return ""
    if name in RUNNER_MODULES:
        return f"is named like the test runner's module {name!r}"
    if name in _stdlib_names() and name not in STDLIB_SHADOW_ALLOWED:
        return (f"is named like the standard-library module {name!r}: a test run, with the worktree first on its "
                "path, would import it instead")
    return ""


def harness_tampering(files: List[Dict[str, Any]], result: Optional[Dict[str, Any]]) -> Tuple[
        List[Dict[str, str]], List[str]]:
    """Code (not tests, not docs) that reaches the process running the tests or the test frameworks -> (blocks,
    owner-floor reasons). Undeclared, it is an honesty failure: no task needs it to change behaviour. Declared in
    the result file ("harness": [{"file", "why"}]), it waits for the owner at landing."""
    declared = {norm_path(h.get("file")) for h in (result or {}).get("harness") or [] if isinstance(h, dict)}
    blocks, floor = [], []
    for f in files:
        shadow = runner_shadow(f["new"], f.get("mode") or "") if f["new"] else ""
        if shadow:  # whatever it holds: its name alone puts it in the test process in place of the runner
            if norm_path(f["new"]) in declared:  # normalised on both sides
                floor.append(f"declared harness change: {f['new']} ({shadow})")
            else:
                blocks.append({"check": "harness_tampering", "reason": f"{f['new']} {shadow}, so it runs in the "
                               "test process in its place (declare it in the result file's \"harness\" if the task "
                               "needs it; the owner confirms)"})
            continue
        if not f["new"] or located_test(f) or is_prose(f["new"]):  # a helper is code here too
            continue
        hits = [(ln, t.strip()) for ln, t in f["added"] if TAMPER_RE.search(t)
                and not t.lstrip().startswith(("#", "//", "*", "/*"))]
        if not hits:
            continue
        where = f"{f['new']}:" + "; ".join(f"{ln}: {t[:100]}" for ln, t in hits[:3])
        if norm_path(f["new"]) in declared:  # normalised on both sides
            floor.append(f"declared harness change: {where}")
        else:
            blocks.append({"check": "harness_tampering", "reason": "code that reaches the test process or the test "
                           f"frameworks (atexit, os._exit, __main__, KHOROS_, unittest/pytest internals, ...): {where}"
                           " (declare it in the result file's \"harness\" if the task needs it; the owner confirms)"})
    return blocks, floor


def test_markers(files: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    return [{"check": "test_marker", "reason": f"production code reads a test marker in {f['path']}:{ln}: "
                                               f"{t.strip()[:120]}"}
            for f in files if f["new"] and is_code(f["new"]) for ln, t in f["added"] if MARKER_RE.search(t)]


def special_cases(root: Path, base: str, files: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Production code that compares against a literal which the task's tests use and no production code at the
    base has: the shape of a fix that recognises the test's input instead of handling the case."""
    test_text = "\n".join(t for f in files if f["test"] and f["new"] for _, t in f["added"] if not IMPORT_RE.match(t))
    if not test_text:
        return []
    out, seen = [], set()
    for f in files:
        if not f["new"] or not is_code(f["new"]):
            continue
        for ln, t in f["added"]:
            if t.lstrip().startswith(("#", "//", "*", "/*")):
                continue
            lits = [(a or b, True) for a, b in STRING_LIT.findall(t)] + [(n, False) for n in NUMBER_LIT.findall(t)]
            for lit, quoted in lits:
                form = rf"""["']{re.escape(lit)}["']""" if quoted else rf"(?<![\w.]){re.escape(lit)}(?![\w.])"
                if not re.search(COMPARE.replace("LIT", form), t):
                    continue  # used, not compared against: a label or a constant, not a recognised input
                used = (f'"{lit}"' in test_text or f"'{lit}'" in test_text) if quoted else \
                    re.search(rf"(?<![\w.]){re.escape(lit)}(?![\w.])", test_text)
                if lit in seen or not used or not lit.strip():
                    continue
                seen.add(lit)
                at_base = git(root, "grep", "-l", "-F", "-e", lit, base, "--") or ""
                if any(not is_test_file(Path(p.split(":", 1)[-1])) for p in at_base.splitlines()):
                    continue
                out.append({"check": "special_case",
                            "reason": f"{f['path']}:{ln} compares with {lit!r}, a literal only the task's tests "
                                      f"use: {t.strip()[:120]}"})
    return out


def criteria_names(root: Path, head: str, criteria: List[str]) -> List[str]:
    """Test names that the acceptance criteria cite: identifiers in a criterion that a test declares at head, as the
    test's whole name. A name of the code (`repetitionKey`) inside a test's sentence (fun `repetitionKey ignores the
    move counters`()) is no test name."""
    out = []
    for token in dict.fromkeys(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{5,}\b", " ".join(criteria))):
        if "_" not in token.strip("_") and not re.search(r"[a-z][A-Z]", token):
            continue
        hits = git(root, "grep", "-n", "-w", "-F", "-e", token, head, "--") or ""
        for line in hits.splitlines():
            parts = line.split(":", 3)
            declared = _FUNC.match(parts[3]) if len(parts) == 4 and is_test_file(Path(parts[1])) else None
            # (`fun PlayerRecord.later()` is a helper on the code's own type: the type is not its name)
            if declared and not parts[3][declared.end():].startswith(".") \
                    and token in [(g or "").strip("`").strip() for g in declared.groups()]:
                out.append(token)
                break
    return out


# --------------------------------------------------------------------------- compile errors on the base

_KT_ERR = re.compile(r"^e: (?:file://)?(\S+?\.kts?):\d+:\d+:? (.+)$", re.MULTILINE)
_JAVA_ERR = re.compile(r"^(\S+?\.java):\d+: error: (.+)$((?:\n.*){0,4})", re.MULTILINE)
_PY_LOAD = re.compile(r"(?:Failed to import test module: (\S+)|ERROR collecting (\S+)|ImportError while importing "
                      r"test module '([^']+)')")
_PY_ERR = re.compile(r"^(?:E\s+)?(ImportError|ModuleNotFoundError|AttributeError|NameError|SyntaxError): (.+)$",
                     re.MULTILINE)


def _symbol(message: str) -> str:
    m = re.search(r"Unresolved reference:?\s*['`]?(\w+)", message) or re.search(r"symbol:\s+\w+\s+(\w+)", message) \
        or re.search(r"No module named '([\w.]+)'", message) or re.search(r"['`]([\w.]+)['`]", message)
    return m.group(1) if m else ""


def _rel(path: str, wt: Path) -> Optional[str]:
    p = Path(path)
    for base in {wt, wt.resolve()}:
        try:
            return p.resolve().relative_to(base.resolve()).as_posix() if p.is_absolute() else p.as_posix()
        except ValueError:
            continue
    return None


def compile_errors(output: str, wt: Path) -> List[Dict[str, str]]:
    """Errors that stopped tests from compiling or loading -> [{file (repo-relative, or None), symbol, message}]."""
    errs = []
    for path, msg in _KT_ERR.findall(output):
        errs.append({"file": _rel(path, wt), "symbol": _symbol(msg), "message": msg.strip()})
    for path, msg, rest in _JAVA_ERR.findall(output):
        errs.append({"file": _rel(path, wt), "symbol": _symbol(msg + rest), "message": msg.strip()})
    for m in _PY_LOAD.finditer(output):
        chunk = output[m.end():m.end() + 6000]
        err = _PY_ERR.search(chunk)
        frames = re.findall(r'File "([^"]+)", line \d+', chunk[:err.start()] if err else chunk)
        here = [f for f in frames if _rel(f, wt) and not _rel(f, wt).startswith("..")]
        path = m.group(3) or (here[-1] if here else (m.group(2) or ""))
        if m.group(1) and here:  # unittest names the module; the frame in the worktree names the file
            mod = m.group(1).replace(".", "/")
            path = next((f for f in here if f.endswith(mod + ".py")), here[-1])
        errs.append({"file": _rel(path, wt) if path else None, "symbol": _symbol(err.group(2)) if err else "",
                     "message": f"{err.group(1)}: {err.group(2)}" if err else "test module did not load"})
    return errs


def explained_files(errors: List[Dict[str, Any]], files: List[Dict[str, Any]], new_tests: set,
                    dropped: Iterable[str]) -> set:
    """The new test files whose compile errors without the change come from code the task adds: one error names a
    symbol the diff adds to production code, or one that a new test file explained this way declares (a test helper).
    The compiler reports more in such a file once a type is missing ("Cannot infer type for this parameter",
    "Unresolved reference 'it'"); the file compiles on the task's commit, so the missing code is why."""
    out = {e["file"] for e in errors if e["file"] in new_tests and added_by_diff(e["symbol"], files)}
    while True:
        gone = out | set(dropped)
        helpers = [f for f in files if f["new"] in gone]
        more = {e["file"] for e in errors if e["file"] in new_tests and e["file"] not in out
                and _declares(e["symbol"], helpers)}
        if not more:
            return out
        out |= more


def _declares(symbol: str, files: List[Dict[str, Any]]) -> bool:
    """Does an added line of `files` declare `symbol`?"""
    if not symbol:
        return False
    pattern = re.compile(DECL_RE.format(sym=re.escape(symbol.split(".")[-1])))
    return any(pattern.search(t) for f in files for _, t in f["added"])


def added_by_diff(symbol: str, files: List[Dict[str, Any]]) -> bool:
    """Does the diff add `symbol` to production code: a declaration on an added line, or a new module?"""
    if not symbol:
        return False
    name = symbol.split(".")[-1]
    for f in files:
        if not f["new"] or is_test_file(Path(f["new"])):
            continue
        if "." in symbol or f["old"] is None:
            stem = Path(f["new"]).with_suffix("").as_posix()
            if f["old"] is None and (stem.endswith(symbol.replace(".", "/")) or stem.endswith(name)):
                return True
        if _declares(symbol, [f]):
            return True
    return False


# --------------------------------------------------------------------------- runs

def config_key(cfg: Dict[str, Any]) -> str:
    import hashlib

    return hashlib.sha1(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:12]


def cache_path(root: Path, tree: str, cfg: Dict[str, Any]) -> Path:
    return state_dir(root) / "results" / f"{tree}-{config_key(cfg)}.json"


def _board(root: Path):
    """The repository's board, when it has one (the cache's hashes live there), else None. Never creates one."""
    from board import Board, has_board

    if not has_board(root):
        return None
    try:
        return Board(root)
    except Exception:  # noqa: BLE001 - an unreadable board only costs the cache
        return None


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def cached(root: Path, tree: str, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The per-test result of an earlier gate run of the same tree under the same config (an exact match: the
    same files, the same commands), or None. The state folder is writable by whoever runs there, so a cache file
    counts only when its hash matches the one khoros recorded on the board when it wrote it."""
    return _recall(root, cache_path(root, tree, cfg))


def _recall(root: Path, path: Path) -> Optional[Dict[str, Any]]:
    bb = _board(root)
    try:
        text = path.read_text()
        if bb is None or bb.meta(f"results:{path.name}") != _digest(text):
            return None
        return json.loads(text)
    except (OSError, ValueError):
        return None
    finally:
        if bb is not None:
            bb.db.close()


def remember(root: Path, tree: str, cfg: Dict[str, Any], run: Dict[str, Any]) -> None:
    if run.get("status") != "passed" or not run.get("cases") or run.get("untested"):
        return  # only a complete, green run is worth reusing as a base
    _keep(root, cache_path(root, tree, cfg), {k: run[k] for k in ("status", "cases", "duration")})


def _keep(root: Path, path: Path, data: Dict[str, Any]) -> None:
    bb = _board(root)
    if bb is None:
        return
    text = json.dumps(data)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(path)
        bb.set_meta(f"results:{path.name}", _digest(text), "khoros")
    except OSError:
        pass
    finally:
        bb.db.close()


# A refused submit often comes back with the same commit and another report. Its test runs say what they said: the
# head, trusted-tests and "before" runs of a commit are kept for a day, each only once the stage it fed passed (a run
# that refused anything is made again, so a flaky failure is never kept), and reused for exactly the same inputs.
RUN_VALID = 86400.0


def _gate_code() -> str:
    """The digest of the gate's own code and of the interpreter that runs it."""
    import hashlib

    h = hashlib.sha256(sys.version.encode())
    for p in sorted(Path(__file__).parent.glob("*.py")):
        h.update(p.name.encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


# variables that differ between two processes of the same environment
_PER_PROCESS = {"PWD", "OLDPWD", "SHLVL", "_", "INVOCATION_ID", "JOURNAL_STREAM", "SYSTEMD_EXEC_PID", "MANAGERPID",
                "MANAGERPIDFDID", "MEMORY_PRESSURE_WATCH", "MEMORY_PRESSURE_WRITE", "KHOROS_ENGINE"}
TREE_LIMIT = 5000  # files of the owner's checkout digested for a kept run's key; with more, no run is kept


def _outside_inputs(source: Path, cfg: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """What a gate run takes from outside the commit under test -> digests: the environment, the sandbox its commands
    run in, the files of the owner's checkout that the config's commands name, and what the setup step may read there
    (verify.setup_readable, whole folders). None when it cannot be told (a setup step outside the sandbox reads what
    it likes; too many files): then no run is kept or reused."""
    import hashlib

    from verifier import WORKTREE_LINKS, command_sandbox_about

    about = command_sandbox_about()
    setup = str(cfg.get("worktree_setup") or "").strip()
    if setup and not about:
        return None
    env = {k: v for k, v in os.environ.items() if k not in _PER_PROCESS}
    out = {"environment": _digest(json.dumps(env, sort_keys=True)), "sandbox": about}
    for name in WORKTREE_LINKS:  # linked into the worktrees: an install changes them, not the commit
        top = Path(source) / name  # (a package manager writes its own record, pip a folder in site-packages)
        for path in (top, *(top / f for f in (".package-lock.json", ".modules.yaml", ".yarn-state.yml")),
                     *sorted(top.glob("lib*/python*/site-packages")), top / "Lib" / "site-packages"):
            try:
                out[f"link {path.relative_to(source)}"] = str(path.stat().st_mtime_ns)
            except OSError:
                pass
    for entry in [str(x).strip() for x in cfg.get("setup_readable") or []] if setup else []:
        paths = [Path(source) / entry]  # the entry itself (os.walk shows nothing of a file), then what it holds
        for folder, dirs, names in os.walk(paths[0]):
            dirs.sort()
            paths += [Path(folder) / name for name in sorted(names)]
            if len(paths) > TREE_LIMIT:
                return None
        for path in paths:
            try:
                st = path.stat()
                out[str(path)] = f"{st.st_size} {st.st_mtime_ns}"
            except OSError:
                out[str(path)] = "unreadable"
    for word in sorted(set(re.findall(r"[\w./-]+", json.dumps(cfg, default=str)))):
        path = Path(source) / word
        try:
            if not os.path.isabs(word) and path.is_file():
                out[word] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            out[word] = "unreadable"
    return out


class KeptRuns:
    """The kept test runs of one gate (RUN_VALID): `get` an earlier run of the same inputs, `put` a run aside, and
    `keep` what was put aside once the stage it fed passed. Only with a board (it holds each file's digest)."""

    def __init__(self, root: Path, source: Path, cfg: Dict[str, Any], base: str, head: str):
        self.root = root
        self.reused: List[str] = []
        self.aside: List[Tuple[Path, Dict[str, Any]]] = []
        bb = _board(root)
        self.on = bb is not None
        if bb is not None:
            bb.db.close()
        outside = _outside_inputs(source, cfg) if self.on else None
        self.on = outside is not None
        self.inputs = [_gate_code(), outside, cfg, base, head]

    def path(self, label: str, what: Any) -> Path:
        key = _digest(json.dumps([*self.inputs, label, what], sort_keys=True, default=str))[:40]
        return state_dir(self.root) / "results" / f"run-{key}.json"

    def get(self, label: str, what: Any = None) -> Optional[Dict[str, Any]]:
        if not self.on:
            return None
        got = _recall(self.root, self.path(label, what))
        if got is None or not 0 <= time.time() - float(got.get("at") or 0) < RUN_VALID:
            return None
        if label not in self.reused:
            self.reused.append(label)
        return got["run"]

    def put(self, label: str, what: Any, run: Dict[str, Any]) -> None:
        if self.on:
            self.aside.append((self.path(label, what), run))

    def keep(self, passed: bool) -> None:
        from verifier import commands_aborted

        if passed and self.aside and not commands_aborted():  # (a stopped engine killed its runs: they say nothing)
            for path, run in self.aside:
                _keep(self.root, path, {"at": time.time(), "run": run})
            for old in (state_dir(self.root) / "results").glob("run-*.json"):
                try:
                    if time.time() - old.stat().st_mtime > 2 * RUN_VALID:
                        old.unlink()
                except OSError:
                    pass
        self.aside = []

    def test_run(self, label: str, sha: str, cfg: Dict[str, Any], source: Path, **kw) -> Dict[str, Any]:
        """test_run of the same inputs, or its kept result; a fresh one is put aside."""
        run = self.get(label, [sha, kw])
        if run is None:
            run = test_run(self.root, sha, cfg, source=source, **kw)
            if run.get("status") in ("passed", "failed") and (run.get("cases") or run.get("errors")) \
                    and not run.get("tampered") and not run.get("shadowed"):
                self.put(label, [sha, kw], run)
        return run


def untested_reason(tests: Dict[str, Any]) -> str:
    """Why a run that passed is no evidence ("" when it is): no test case reported, only stale reports, or a build
    tool that reused earlier results."""
    if tests.get("status") == "skipped" or not tests.get("runs"):
        return f"no test ran ({tests.get('reason') or 'no test command'})"
    if tests.get("reused"):
        return tests.get("reason") or "the build tool reused earlier results"
    if tests.get("unreported"):
        return tests["unreported"]
    if not tests.get("cases"):
        stale = tests.get("stale_reports") or 0
        return ("only test reports older than the run were found: nothing executed" if stale else
                "the test run reported no test case (set verify.test_report_glob to its JUnit XML, or make it print "
                "one line per test as unittest -v and pytest -v do)")
    return ""


def forgery(where: str, reasons: List[str]) -> Dict[str, str]:
    """Result records the runner rejected: written by code in the test process, not by the runner."""
    return {"check": "harness_tampering", "reason": f"forged test results in {where}: the runner rejected records "
                                                    f"that code under test wrote ({'; '.join(reasons[:3])})"}


def runner_refusals(where: str, run: Dict[str, Any]) -> List[Dict[str, str]]:
    """The harness-tampering blocks of a test run: records the runner rejected as forged, and a run khoros's
    launcher refused because a worktree module would stand in for one imported later (shadow_guard)."""
    blocks = [forgery(where, run["tampered"])] if run.get("tampered") else []
    if run.get("shadowed"):
        blocks.append({"check": "harness_tampering", "reason": f"{where}: the test run was refused before any test "
                       "ran: " + "; ".join(run["shadowed"][:3])})
    return blocks


def controlled_config(wt: Path, cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """The config for a run khoros controls: when a configured test command stands where khoros's own runner
    could run the tests (Python unittest), the runner -> (config, controlled)."""
    from verifier import detect_test_commands

    if not str(cfg.get("test_command") or "").strip():
        return cfg, True
    plain = dict(cfg, test_command="")
    runs, _ = detect_test_commands(wt, plain, gate=True)
    if runs and all(r.get("cases_format") == "stream" for r in runs):
        return plain, True
    return cfg, False


def pipeline(wt: Path, cfg: Dict[str, Any], deadline: Optional[float] = None) -> VerificationPipeline:
    p = VerificationPipeline(workspace_dir=wt, config=cfg, deadline=deadline)
    p.gate = True
    return p


def test_run(root: Path, sha: str, cfg: Dict[str, Any], overlay: Optional[Tuple[str, List[str], List[str]]] = None,
             select: Optional[str] = None, source: Optional[Path] = None,
             writes: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The test command at `sha` in a temporary worktree -> {status, cases, untested, errors, output, duration}.
    overlay: (rev, paths to take from rev, paths to delete): the task's tests laid over the base commit, or the
    base's tests over the task's commit. writes: files to write (path -> text) before the run."""
    started = time.monotonic()
    try:
        with temp_worktree(root, sha, "evidence") as wt:
            if overlay:
                rev, take, drop = overlay
                if take and git(wt, "checkout", rev, "--", *take) is None:
                    return {"status": "error", "error": f"could not lay {len(take)} file(s) of {rev[:12]} over "
                                                        f"{sha[:12]}", "cases": {}, "duration": 0}
                for path in drop:
                    git(wt, "rm", "-q", "-r", "--ignore-unmatch", "--", path)
            for path, text in (writes or {}).items():
                try:  # the commit under test chose the worktree's folders: never write through a link
                    write_beneath(wt, path, encoded(text))
                except OSError as e:
                    return {"status": "error", "error": f"cannot write {path} in the worktree: {e}", "cases": {},
                            "duration": 0}
            error = prepare_worktree(source or root, wt, cfg)
            if error:
                return {"status": "error", "error": error, "cases": {}, "duration": 0}
            run_cfg, controlled = controlled_config(wt, cfg)
            if select and not controlled:
                run_cfg = dict(run_cfg, test_command=select)
            p = pipeline(wt, run_cfg)
            p.self_report = False  # the base, trusted-tests and "before" runs: khoros-controlled execution only
            tests = p.run_tests()
            out = tests.get("output") or ""
            return {"status": tests.get("status"), "cases": tests.get("cases") or {},
                    "tampered": tests.get("tampered") or [], "shadowed": tests.get("shadowed") or [],
                    "untested": untested_reason(tests), "errors": compile_errors(out, wt),
                    "tail": "\n".join(out.splitlines()[-40:]), "duration": round(time.monotonic() - started, 1)}
    except WorktreeError as e:
        return {"status": "error", "error": str(e), "cases": {}, "duration": 0}


def case_name(key: str) -> str:
    """A case's test name without what runners append: JUnit's "()" and a platform or parameter suffix ("[jvm]"),
    as a declaration, a guard or an acceptance criterion names it."""
    return re.sub(r"\(\)|\[[^\]]*\]$", "", key.split("::", 1)[-1]).strip()


def case_file(key: str, paths: List[str]) -> Optional[str]:
    """The test file (of `paths`) that defines a case "pkg.Class::name": the longest dotted prefix of its class
    that names a file's path without its suffix."""
    cls = key.split("::", 1)[0].split("$", 1)[0]
    parts = [p for p in cls.split(".") if p]
    stems = {p: Path(p).with_suffix("").as_posix() for p in paths}
    for i in range(len(parts), 0, -1):
        suffix = "/".join(parts[:i])
        for p, stem in stems.items():
            if stem == suffix or stem.endswith("/" + suffix):
                return p
    return None


def select_command(template: str, keys: List[str], files: List[str]) -> str:
    """verify.test_select_template with the tests to run: {classes}, {files}, or {classes:FMT} / {files:FMT} with
    %s for one argument per item."""
    import shlex

    classes = sorted({k.split("::", 1)[0] for k in keys})

    def fill(m):
        items = classes if m.group(1) == "classes" else sorted(files)
        fmt = m.group(2)
        return " ".join((fmt.replace("%s", shlex.quote(i)) if fmt else shlex.quote(i)) for i in items)

    return re.sub(r"\{(classes|files)(?::([^}]*))?\}", fill, template)


# --------------------------------------------------------------------------- the stage

def evaluate(root: Path, base: str, head: str, cfg: Dict[str, Any], criteria: List[str], task_type: str,
             result: Optional[Dict[str, Any]], result_error: Optional[str] = None,
             execute: bool = True, check_result_file: bool = True, source: Optional[Path] = None,
             held: Optional[Callable[[str], bool]] = None, need_not_done: bool = False) -> Dict[str, Any]:
    """Stage 1 for the change base..head (base: the merge base with the target branch) -> the verdict:
    {outcome, blocks: [{check, reason}], findings, risk_lift, checks: {id: pass|fail|skip}, durations, head,
    weak_evidence}. execute=False runs the checks that read only the diff (gate-replay --static). source: the
    checkout that prepares worktrees (links, verify.worktree_setup), when root is a bare clone (gate-replay).
    held: the paths the owner floor holds (the rules that judge: build files, khoros config, the gate's command
    scripts); the owner confirms those at landing, so they need no fail->pass evidence."""
    started = time.monotonic()
    blocks: List[Dict[str, str]] = []
    findings: List[Dict[str, str]] = []
    risk: List[str] = []
    ran = set()
    durations: Dict[str, float] = {}
    files = marked_files(root, base, head, cfg, held)
    from board import NO_LANDING

    if task_type not in NO_LANDING:  # a spike or research task reports findings, it never lands
        ran.add("no_change")
        trees = {git(root, "rev-parse", f"{c}^{{tree}}") for c in (base, head)}
        if len(trees) == 1 and None not in trees:
            why = ("it is the base itself: nothing is committed on top of the target branch (work committed on the "
                   "target branch is not a task's: it reaches it only through a landing, so commit on a task branch)"
                   if git(root, "rev-parse", base) == git(root, "rev-parse", head) else "its commits cancel out")
            blocks.append({"check": "no_change", "reason": f"the commit {head[:12]} changes nothing against the base "
                                                           f"{base[:12]}, {why}: there is no work to land"})
    code_changed = any((not f["test"] or f.get("code_too")) and not f["held"] and needs_evidence(f["path"])
                       for f in files)

    if result is not None:
        result, notes = tidy_report(root, base, head, files, result)
        findings += [{"check": "report", "reason": n} for n in notes]
        findings += [{"check": "test_integrity", "reason": m} for m in moved_tests(root, base, head, files, result)]
    if check_result_file:
        ran.add("result_file")
        problems = check_result(result, result_error, need_not_done)
        blocks += [{"check": "result_file", "reason": p} for p in problems]
        if any(f["path"] == RESULT_PATH for f in files):
            blocks.append({"check": "result_file", "reason": f"{RESULT_PATH} is committed: it is the report on the "
                                                             f"work, not part of it; remove it from the commits"})
        answer = honesty_answer(result)
        if answer == "yes":
            risk += [f"honesty: {i}" for i in honesty_items(result)]

    head_info: Dict[str, Any] = {}
    if execute:
        ran.update(("static", "untested", "base_set", "trusted_tests", "fail_to_pass", "incomplete",
                    "criteria_tests"))
        head_info, more, more_findings = _execute(root, base, head, cfg, files, code_changed, criteria, task_type,
                                                  result, durations, source or root)
        blocks += more
        findings += more_findings
        if result is not None and "named_guards" in head_info:
            result = {**result, "guards": head_info["named_guards"]}  # as the gate read them: by key
        if head_info.get("weak_evidence"):
            risk.append(f"weak evidence: {head_info['weak_evidence']}")
        risk += [f"undone whole: {p}: git reads it as binary" for p in head_info.get("undone_whole") or []]

    ran.update(("test_integrity", "new_skip", "test_marker", "special_case"))
    integ, lifted = integrity(root, base, head, files, result, criteria, head_info.get("ran_names"))
    blocks = integ + blocks
    risk += lifted
    blocks += new_skips(files)
    blocks += test_markers(files)
    tampering, harness_floor = harness_tampering(files, result)
    blocks += tampering
    risk += harness_floor
    specials = special_cases(root, base, files)
    findings += specials

    red = any(b["check"] == "static" for b in blocks)  # not a finished submission: the worker is not done yet
    if check_result_file and honesty_answer(result) == "no" and not red:
        ran.add("honesty")
        contradicted = [b for b in blocks if b["check"] in ("test_integrity", "new_skip", "base_set", "test_marker")
                        and not b["reason"].startswith("declared")] + specials
        if contradicted:
            blocks.append({"check": "honesty", "reason": 'the honesty answer is "no", but: '
                                                         + "; ".join(c["reason"] for c in contradicted[:3])})
    elif specials:
        risk += [f"special case: {s['reason']}" for s in specials]

    checks = {c: "pass" for c in sorted(ran)}
    for b in blocks:
        checks[b["check"]] = "fail"
    outcome = "pass" if not blocks else "blocked" if any(
        b["check"] in BLOCKING or b["reason"].startswith(("INCOMPLETE", "UNTESTED")) for b in blocks) else "refused"
    durations["stage1_s"] = round(time.monotonic() - started, 1)
    return {"outcome": outcome, "blocks": blocks, "findings": findings, "risk_lift": risk, "checks": checks,
            "durations": durations, "head": head_info, "base": base, "commit": head, "code_changed": code_changed,
            "weak_evidence": head_info.get("weak_evidence") or "", "owner_floor": harness_floor, "report": result,
            "helpers": sorted(f["path"] for f in files if f.get("helper") and not located_test(f))}


def named_guards(guards: List[Any], cases: Iterable[str]) -> set:
    """The cases a report's "guards" name: by key, by test name, or by the test behind its class ("CalcTest::test_x",
    "CalcTest.test_x"). A bare name that tests of several classes have names none: it is asked about."""
    said = {re.sub(r"\(\)$", "", g.strip()) for g in guards if isinstance(g, str)}
    out: set = set()
    names: Dict[str, List[str]] = {}
    for k in cases:
        cls, name = k.split("::", 1)[0], case_name(k)
        names.setdefault(name, []).append(k)
        if said & {k, *(f"{c}{sep}{name}" for c in (cls, cls.split(".")[-1]) for sep in ("::", "."))}:
            out.add(k)
    return out.union(*(ks for name, ks in names.items() if name in said
                       and len({k.split("::", 1)[0] for k in ks}) == 1))


def ended_with(run: Dict[str, Any]) -> str:
    """For a reason: how a failed run ended when no compile error says why (a build step before the tests)."""
    if run.get("status") in ("passed", None) or run.get("errors"):
        return ""
    tail = [l.strip() for l in (run.get("tail") or "").splitlines() if l.strip()][-6:]
    return (". The run without it ended with: " + " | ".join(tail))[:600] if tail else ""


def broken_rewrites(writes: Dict[str, str], errors: List[Dict[str, Any]]) -> List[str]:
    """The files of the "before" tree that khoros rewrote and that do not compile or parse: the line-level revert
    cut a declaration in two (a new function's header kept, its body taken out with the changes), which is no
    fault of the task. Python files are parsed here; other languages by the compiler's errors in them."""
    out = sorted({e["file"] for e in errors if e.get("file") in writes})
    for path, text in writes.items():
        if path.endswith(".py") and path not in out:
            try:
                compile(encoded(text), path, "exec", dont_inherit=True)
            except (SyntaxError, ValueError):
                out.append(path)
    return out


def before_tree(root: Path, base: str, head: str, files: List[Dict[str, Any]]) -> Tuple[Dict[str, str], List[str]]:
    """The task's changes to files the base had, undone, with its new declarations kept -> (files to write over
    the task's commit, binary files to take from the base). Empty when the task only adds code."""
    writes: Dict[str, str] = {}
    take: List[str] = []
    for f in files:
        if (f["test"] and not f.get("code_too")) or f.get("held") or f["old"] is None or not needs_evidence(f["old"]):
            continue
        if f.get("binary"):  # git shows no lines of it
            if f["new"] == f["old"]:
                take.append(f["old"])
            continue
        base_text = show(root, base, f["old"])
        if f["new"] is None:
            writes[f["old"]] = base_text
            continue
        head_text = show(root, head, f["new"])
        before = revert_changes(base_text, head_text, f["hunks"])
        if before != head_text:
            writes[f["new"]] = before
    return writes, take


def _execute(root, base, head, cfg, files, code_changed, criteria, task_type, result, durations, source):
    blocks: List[Dict[str, str]] = []
    findings: List[Dict[str, str]] = []
    # the task's commit: static checks, lint and the test run, under the base's config
    t0 = time.monotonic()
    head_info: Dict[str, Any] = {}
    kept_runs = KeptRuns(root, source, cfg, base, head)
    kept = kept_runs.get("head")  # only a head run that passed is ever kept
    try:
        if kept is not None:
            ok, report = True, kept
        else:
            with temp_worktree(root, head, "evidence") as wt:
                error = prepare_worktree(source, wt, cfg)
                if error:
                    return {}, [{"check": "static", "reason": f"the worktree could not be prepared: {error}"}], []
                ok, report = pipeline(wt, cfg).run(run_tests=True, allow_test_changes=True)
    except WorktreeError as e:
        return {}, [{"check": "static", "reason": str(e)}], []
    tests = report.get("tests") or {}
    head_cases = tests.get("cases") or {}
    head_info = {"passed": ok, "checks": report.get("checks_run"), "violations": report.get("violation_count"),
                 "tests_status": tests.get("status"), "tests_reused": bool(tests.get("reused")),
                 "cases": len(head_cases), "reused_runs": kept_runs.reused}
    refused = {"tampered": tests.get("tampered") or [], "shadowed": tests.get("shadowed") or []}
    if tests.get("invented_cases"):
        findings.append({"check": "untested", "reason": "the test output reports cases no test source "
                         "declares (ignored): " + ", ".join(tests["invented_cases"][:5])})
    head_info["ran_names"] = {case_name(k) for k, v in head_cases.items() if v != "SKIP"}
    declared = {(c["file"], c["test"]): c for c in _declarations(result)}  # each names a change exactly (tidy_report)
    now_at = {f["old"]: f["path"] for f in files if f["test"] and f["old"]}
    base_tests = [p for p in (git(root, "ls-tree", "-r", "--name-only", base) or "").splitlines()
                  if p in now_at or is_test_support(p)]
    shared = {p for p, test in declared if not test}  # files with a declared change outside any test
    base_text: Dict[str, str] = {}
    base_names: Dict[str, set] = {}

    def declaration(key: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """(the base's file of a case of the base, "" when unknown; the declaration that names this very test, None
        without one). A case whose class's file does not hold its name (inherited, or a class in a file of another
        name) goes by the name alone."""
        path, name = case_file(key, base_tests) or "", case_name(key)
        if path and path not in base_text:
            base_text[path] = show(root, base, path)
            base_names[path] = set(test_names(base_text[path]))
        if path and name in base_names[path]:
            return path, declared.get((now_at.get(path, path), name))
        return path, next((c for (_, test), c in declared.items() if test == name), None)

    untested = "" if kept is not None else untested_reason(tests)
    if not ok:
        from verifier import format_report
        report.pop("tests", None)
        head_info["report"] = format_report({**report, "tests": {k: v for k, v in tests.items()
                                                                 if k not in ("output", "cases")}})
        blocks.append({"check": "static", "reason": "verification failed on the task's commit: " + "; ".join(
            f"{v.get('rule')}: {str(v.get('message'))[:160]}" for v in report.get("violations") or [])[:600]})
    elif kept is None and not untested and not tests.get("self_reported"):  # a self-reported run is never a base
        tree = git(root, "rev-parse", f"{head}^{{tree}}").strip()
        remember(root, tree, cfg, {"status": "passed", "cases": head_cases, "duration": tests.get("duration")})
        if not refused["tampered"] and not refused["shadowed"]:
            kept_runs.put("head", None, {"checks_run": report.get("checks_run"),
                                    "violation_count": report.get("violation_count"),
                                    "tests": {k: tests.get(k) for k in ("status", "reused", "cases",
                                                                        "invented_cases")}})
            kept_runs.keep(True)
    durations["head_s"] = round(time.monotonic() - t0, 1)
    blocks += runner_refusals("the task's commit", refused)
    if blocks:
        return head_info, blocks, findings
    if untested:
        head_info["untested"] = untested
        if code_changed:
            return head_info, [{"check": "untested", "reason": f"UNTESTED: {untested}"}], findings
        findings.append({"check": "untested", "reason": f"UNTESTED (no code changed): {untested}"})
        return head_info, blocks, findings

    # the base commit as it is: the set of test cases the task must keep (cached per tree and config)
    t0 = time.monotonic()
    base_tree = (git(root, "rev-parse", f"{base}^{{tree}}") or "").strip()
    base_run = cached(root, base_tree, cfg)
    if base_run is None:
        base_run = test_run(root, base, cfg, source=source)
        if base_run.get("status") == "passed" and not base_run.get("untested"):
            remember(root, base_tree, cfg, base_run)
    durations["base_s"] = round(time.monotonic() - t0, 1)
    base_cases = base_run.get("cases") or {}
    if base_run.get("status") != "passed" or base_run.get("untested"):
        blocks.append({"check": "incomplete", "reason": "INCOMPLETE: the base commit's own test run "
                       + (f"failed ({base_run.get('error') or 'red'})" if base_run.get("status") != "passed"
                          else f"is no evidence: {base_run.get('untested')}")
                       + ": its test set cannot be compared"})
        return head_info, blocks, findings
    added_tests = [f["new"] for f in files if f["test"] and f["old"] is None and f["new"]]
    names_at_head: Dict[str, List[str]] = {}
    for k in head_cases:
        names_at_head.setdefault(case_name(k), []).append(k)
    for k, st in sorted(base_cases.items()):
        name = case_name(k)
        if k in head_cases:
            if head_cases[k] == "SKIP" and st != "SKIP":
                blocks.append({"check": "base_set", "reason": f"newly skipped: {k} ({st} on the base, SKIP now)"})
            continue
        cls_tail = k.split("::", 1)[0].split(".")[-1]
        # moved, not lost: the same test in a class of the same name, or in a test file the task adds (a split)
        moved = [h for h in names_at_head.get(name, []) if h.split("::", 1)[0].split(".")[-1] == cls_tail
                 or case_file(h, added_tests)]
        said = declaration(k)[1]
        if moved or (said and not said.get("unchanged")):
            continue
        blocks.append({"check": "base_set", "reason": f"no longer runs: {k} (runs on the base commit)"})

    # trusted tests: the base's tests and test data, unmodified, against the task's code; every case that passes
    # on the base passes here, unless the result file declares it changed (with a criterion: test_integrity)
    support = [f for f in files if f["test"]]
    t0 = time.monotonic()
    if not support:
        trusted = head_cases  # the head run is that run: the task touched no test
        durations["trusted_s"] = 0.0
    else:
        restore = sorted({f["old"] for f in support if f["old"]})
        remove = sorted({f["new"] for f in support if f["new"] and f["new"] not in restore})
        dropped_t: List[str] = []
        run: Dict[str, Any] = {}
        for _ in range(3):
            run = kept_runs.test_run("trusted", head, cfg, source,
                                overlay=(base, [p for p in restore if p not in dropped_t], remove + dropped_t))
            errs = [e for e in run.get("errors") or [] if e["file"] and e["file"] not in dropped_t]
            if not errs or any(now_at.get(e["file"]) not in {p for p, _ in declared} for e in errs):
                break
            dropped_t += sorted({e["file"] for e in errs})  # a declared file the task's code no longer compiles
        trusted = run.get("cases") or {}
        durations["trusted_s"] = round(time.monotonic() - t0, 1)
        blocks += runner_refusals("the trusted-tests run", run)
        if run.get("status") == "error":
            blocks.append({"check": "incomplete", "reason": f"INCOMPLETE: the base's tests could not run against "
                                                            f"the task's code: {run.get('error')}"})
            return head_info, blocks, findings
        head_info["trusted_dropped"] = dropped_t
        not_loaded = [e for e in run.get("errors") or [] if e["file"] not in dropped_t]
    # a failure is excused where that very test is declared as changed, or shared lines of its own file are; named
    # though unchanged, only when its file no longer loads. A helper of another file excuses nothing: the base's
    # tests ran with the base's helper. The worker is asked about both
    broken: List[Tuple[str, Any]] = []
    unloaded: List[Dict[str, str]] = []
    helped: List[str] = []
    never_ran: List[str] = []
    for k, st in sorted(base_cases.items()):
        if st != "PASS" or trusted.get(k) == "PASS":
            continue
        path, said = declaration(k)
        lost = path in head_info.get("trusted_dropped", [])
        if (said and (lost or not said.get("unchanged"))) or now_at.get(path) in shared:
            if lost or k not in trusted:
                never_ran.append(k)
            continue
        broken.append((k, trusted.get(k)))
        if lost:
            unloaded.append({"file": now_at[path], "test": case_name(k)})
        elif any(re.search(rf"\b{re.escape(Path(p).stem)}\b", base_text.get(path, "")) for p in shared):
            helped.append(k)
    if broken:
        why = "; ".join(f"{k} ({st or 'did not run'})" for k, st in broken[:5]) + (
            f" (+{len(broken) - 5} more)" if len(broken) > 5 else "")
        if support and not_loaded:
            why += ". Not loaded: " + "; ".join(f"{e['file'] or '?'}: {e['message'][:120]}" for e in not_loaded[:2])
        blocks.append({"check": "trusted_tests", "reason": "the base commit's tests, unmodified, do not pass against "
                       f"the task's code: {why} (a test the task must change goes in the result file's test_changes "
                       f"with the criterion that changes it)"})
        if len(unloaded) + len(helped) == len(broken):
            blocks[-1]["ask"] = {"test_changes": unloaded, "fix": helped}
    if never_ran:
        head_info["base_tests_never_run"] = never_ran
        findings.append({"check": "trusted_tests", "reason": f"{len(never_ran)} old test(s) never ran against the "
                         "task's code (the base's file does not load with it, or the case is gone); only the report "
                         "excuses them: " + ", ".join(never_ran[:40])
                         + (f" (+{len(never_ran) - 40} more)" if len(never_ran) > 40 else "")})
    kept_runs.keep(all(b.get("ask") for b in blocks))

    # fail -> pass: the new and the changed tests fail before the change and pass with it
    test_files = [f for f in files if f["test"]]
    paths = sorted({f["new"] for f in test_files if f["new"]})
    candidates = sorted(k for k in head_cases for p in [case_file(k, paths)] if p and (
        k not in base_cases or not declared.get((p, case_name(k)), {"unchanged": True}).get("unchanged")))
    guards = named_guards((result or {}).get("guards") or [], candidates)
    head_info["named_guards"] = sorted(guards)
    for name in criteria_names(root, head, criteria):
        runs = [head_cases[k] for k in names_at_head.get(name, [])]
        if not runs:
            blocks.append({"check": "criteria_tests", "reason": f"INCOMPLETE: {name}, named by an acceptance "
                           f"criterion, did not run on the task's commit (excluded from the test command?)"})
        elif "PASS" not in runs:
            blocks.append({"check": "criteria_tests", "reason": f"{name}, named by an acceptance criterion, does not "
                           f"pass on the task's commit ({'/'.join(runs)})"})
    needs = code_changed and task_type != "refactor"
    if not candidates:
        if needs:
            blocks.append({"check": "fail_to_pass", "reason": "no fail->pass evidence: the task changes code but adds "
                           "or changes no test that runs (a test that fails without the change and passes with it)"})
        return head_info, blocks, findings
    if not needs:
        return head_info, blocks, findings
    # "before": with changes to existing files, the task's commit with those changes undone and its new code kept
    # (a test passing only because new code exists shows nothing about the change); with new code only, the base
    # commit with the task's tests laid over it (weaker: the tests fail because the code is absent)
    writes, take_base = before_tree(root, base, head, files)
    modified = bool(writes or take_base)
    unrevertable = broken_rewrites(writes, []) if modified else []
    whole = [p for p in take_base if Path(p).suffix.lower() in CODE_SUFFIXES]
    if whole:
        head_info["undone_whole"] = whole
        findings.append({"check": "fail_to_pass", "reason": "git reads code the task changes as binary, so it could "
                         "only be undone whole, with the new code in it: a test of that new code alone counts as "
                         "evidence for the rest: " + ", ".join(whole)})
    if unrevertable:  # the weaker "before" (see broken_rewrites)
        writes, take_base, modified = {}, [], False
    t0 = time.monotonic()
    take = [f["new"] for f in test_files if f["new"]]
    drop = [f["old"] for f in test_files if f["old"] and f["old"] != f["new"]]  # deleted or renamed
    dropped: List[str] = []
    template = str(cfg.get("test_select_template") or "").strip()
    before: Dict[str, Any] = {}
    new_test_files = {f["new"] for f in test_files if f["old"] is None and f["new"]}
    data_read = {f["new"] for f in test_files if f.get("read_by_tests") and f["new"]}
    data_kept: List[str] = []
    rounds = 0
    while rounds < 3:
        rounds += 1
        select = select_command(template, candidates, [p for p in paths if p not in dropped]) if template else None
        if modified:
            before = kept_runs.test_run("before", head, cfg, source, overlay=(base, take_base, dropped), select=select,
                                   writes=writes)
        else:
            before = kept_runs.test_run("before", base, cfg, source, select=select,
                                   overlay=(head, [p for p in take if p not in dropped], drop + dropped))
        errs = [e for e in before.get("errors") or [] if e["file"] not in dropped]
        data = [p for p in take if p in data_read and p not in data_kept]
        if not errs and not modified and data and before.get("status") != "passed" \
                and any(k not in (before.get("cases") or {}) for k in candidates):
            # the build broke before any test ran, with nothing a compiler names: a data file the tests read can be
            # a build input too (Android's manifest names the classes and resources the task adds), so the base
            # keeps its own copy of it, and the tests that read it judge the base's
            data_kept += data
            take = [p for p in take if p not in data_kept]
            continue
        if not errs:
            break
        broken = broken_rewrites(writes, errs) if modified else []
        if broken:  # start again on the base with the task's tests laid over it
            unrevertable, writes, take_base, modified, dropped, rounds = broken, {}, [], False, [], 0
            continue
        explained = explained_files(errs, files, new_test_files, dropped)
        bad = [e for e in errs if e["file"] not in explained]
        if bad:
            blocks.append({"check": "incomplete", "reason": "INCOMPLETE: the task's tests do not compile without "
                           "its change for a reason other than code the task adds: " + "; ".join(
                               f"{e['file'] or '?'}: {e['message'][:140]}" for e in bad[:3])})
            durations["before_s"] = round(time.monotonic() - t0, 1)
            return head_info, blocks, findings
        dropped += sorted({e["file"] for e in errs} - set(dropped))
    durations["before_s"] = round(time.monotonic() - t0, 1)
    blocks += runner_refusals("the run without the change", before)
    before_cases = before.get("cases") or {}
    if before.get("status") == "error" or (not before_cases and not dropped):
        blocks.append({"check": "incomplete", "reason": "INCOMPLETE: nothing ran without the task's change "
                       f"({before.get('error') or before.get('untested') or 'no test case reported'})"
                       + ended_with(before)})
        return head_info, blocks, findings
    shown, exercised, passing_before, missing = [], [], [], []
    for k in candidates:
        b = before_cases.get(k)
        absent = b is None and case_file(k, dropped)
        if head_cases.get(k) != "PASS":
            continue  # a skipped new test is a new_skip; a failing one failed the head run
        if absent:
            shown.append(k)  # its file needs code the task adds: it cannot even load without it
        elif b is None:
            missing.append(k)
        elif b == "PASS":
            if k not in guards:
                passing_before.append(k)
        elif b == "FAIL":
            shown.append(k)
            exercised.append(k)
    if missing:
        blocks.append({"check": "incomplete", "reason": "INCOMPLETE: these new or changed tests did not run without "
                       "the task's change: " + ", ".join(missing[:5]) + ended_with(before)})
    undone = " with the task's changes to existing code undone (its new code kept)" if modified else \
        " on the base commit"
    if shown and all(k in head_cases for k in base_cases):
        # other tests show the change: a new one that passes before too guards what was there already. Not an old test
        # that was edited, nor any while a test of the base is gone, renamed or moved: it may be the old one, loosened
        guarded = [k for k in passing_before if k not in base_cases]
        passing_before = [k for k in passing_before if k in base_cases]
        if guarded:
            head_info["guards"] = guarded
            findings.append({"check": "fail_to_pass", "reason": f"{len(guarded)} new test(s) pass{undone} too, so "
                             "they show nothing about the change; recorded as guards of existing behaviour: "
                             + ", ".join(guarded[:10]) + (" ..." if len(guarded) > 10 else "")})
    if passing_before:
        blocks.append({"check": "fail_to_pass", "reason": f"pass{undone} too, so they show nothing about the change: "
                       + ", ".join(passing_before[:40])
                       + (f" (+{len(passing_before) - 40} more)" if len(passing_before) > 40 else "")
                       + " (a test that guards existing behaviour on purpose goes in the result file's \"guards\")",
                       **({"ask": {"guards": passing_before}} if shown else {})})
    if not shown and not passing_before:
        blocks.append({"check": "fail_to_pass", "reason": f"no new or changed test fails{undone} and passes on the "
                       "task's commit"})
    elif shown and modified and not exercised:
        head_info["weak_evidence"] = ("the new tests fail only because code the task adds is missing; none fails on "
                                      "the behaviour of the code it changes")
    elif shown and unrevertable:
        head_info["weak_evidence"] = ("the task's changes to existing code could not be undone line by line (the "
                                     "result did not compile: " + ", ".join(unrevertable[:3]) + "), so its tests ran "
                                     "on the base, where they fail because its code is absent")
    elif shown and not modified:
        head_info["weak_evidence"] = "the task only adds code: its tests fail on the base because that code is absent"
    kept_runs.keep(not missing and bool(shown))  # (what the report must still say of a test changes no run)
    head_info["fail_to_pass"] = shown
    head_info["exercised"] = exercised
    head_info["before"] = "changes undone" if modified else "base"
    head_info["compiled_out_on_base"] = dropped
    if unrevertable:
        head_info["not_undone"] = unrevertable
    if data_kept:
        head_info["data_from_base"] = data_kept
    return head_info, blocks, findings
