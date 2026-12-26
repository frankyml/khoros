"""
Khoros's unittest runner for gate runs (stdlib only).

  unit_runner.py --jobs N discover -s DIR [-t TOP] [-p PAT]   the gate's run: one child process per test class
  unit_runner.py --child --top TOP module.Class                one class (a child of the above)
  unit_runner.py [unittest arguments]                           one process (tests/run_parallel.py per class)

Results per test case go to khoros as they happen, over a pipe khoros opened before anything else ran
($KHOROS_CASES_FD, removed from the environment at once): "S <id>" when a case starts, "E <id> <PASS|FAIL|SKIP>"
when its outcome is known, "D" after the last case. The parallel parent never imports test code: it finds the test
classes by reading the sources (ast), runs each class in a child with a pipe of its own and a random nonce
($KHOROS_CASES_NONCE: every child record is "<nonce> H|S|E|D ...", the handshake H just before the first case), and
passes on only what is consistent (one start, then one outcome, per case of that class, nothing after "D"); a child that ended without "D" is reported as "B <class>" (broken: its cases are not all known), and a
child whose pipe carried anything else (no nonce, before the handshake, another class's case, a second outcome) as
"T <class> <why>": forged records, which khoros treats as an honesty failure. Code under
test runs in the children, never next to khoros's pipe, and what it does after its child's last case (atexit
handlers, os._exit) cannot change what was recorded. Code under test can still forge the records of its own
class (it shares the process, so it can read the nonce from memory): the static harness-tampering check, review
and the audit sample are the other layers; P3's sandbox does not change that.

unittest (and what it parses arguments with) is imported from the standard library before the worktree goes on the
path, so a unittest.py or unittest/ of the change under test cannot stand in for it. A module imported later, on
demand, is covered by shadow_guard: every process here (the parallel parent and each child) refuses to run (exit 86,
"khoros: harness tampering: ...") when the current folder or unittest's top folder (tests/ with `discover -s tests`)
holds a module named like one the interpreter could import from elsewhere (the standard library, an installed
package). Residual risk: a folder test code puts on the path itself, once it runs.

With $KHOROS_CASES_OUT instead (tests/run_parallel.py), the cases of the run are written there as JSON at the end:
that is self-reported, and the gate accepts it for the head run only.
"""

import ast
import fnmatch
import json
import os
import secrets
import subprocess
import sys
import threading
import time

if sys.argv[1:2] != ["--jobs"]:  # a process that runs tests: unittest from the standard library, imported before
    import argparse  # noqa: F401  (unittest.main parses its arguments with it)
    import unittest  # noqa: F401  (the worktree goes on the path below: its own unittest.py must not stand in)

import shadow_guard  # noqa: E402  (from this file's folder, first on the path: the worktree is not on it yet)


def _run_dirs(argv, cwd):
    """The folders this run puts on sys.path: the current folder, and unittest's top folder."""
    if argv[:1] == ["--child"]:
        return [cwd, os.path.abspath(argv[argv.index("--top") + 1])]
    args = argv[2:] if argv[:1] == ["--jobs"] else argv
    return [cwd, *shadow_guard.unittest_dirs(args, cwd)]


_HERE = os.path.dirname(os.path.abspath(__file__))
# a worktree module that would stand in for one imported later (from the standard library, or installed): refused
shadow_guard.check([p for p in sys.path[1:] if p and os.path.abspath(p) not in (os.getcwd(), _HERE)],
                   _run_dirs(sys.argv[1:], os.getcwd()), os.getcwd())

_FD = os.environ.pop("KHOROS_CASES_FD", "")
_NONCE = os.environ.pop("KHOROS_CASES_NONCE", "")  # a child's: every record it writes carries it
_OUT = os.environ.pop("KHOROS_CASES_OUT", "")
if sys.argv[1:2] != ["--jobs"] and sys.path and \
        os.path.abspath(sys.path[0]) == os.path.dirname(os.path.abspath(__file__)):
    sys.path[0] = os.getcwd()  # as `python -m unittest`: the project, not khoros's folder, comes first
# The parallel parent (--jobs) never puts the worktree on its path: it imports more later (concurrent.futures, ...)
# and holds every child's records.


def _stream(fd_text):
    """A line writer on the inherited descriptor, or None."""
    if not fd_text:
        return None
    try:
        return os.fdopen(int(fd_text), "w", buffering=1, encoding="utf-8")
    except (OSError, ValueError):
        return None


def _key(test):
    tid = test.id()
    if tid.startswith("unittest.loader.") or "." not in tid:
        return None  # a module that did not load: its traceback is in the output
    cls, name = tid.rsplit(".", 1)
    return f"{cls}::{name.split(' ', 1)[0]}"


def _recording(stream, cases, nonce=""):
    import unittest  # here, not at the top: the parallel parent never needs it (a third of its start-up)

    tag = f"{nonce} " if nonce else ""
    said_hello = []

    class Recording(unittest.TextTestResult):
        """TextTestResult that reports each case as it starts and ends."""

        def startTest(self, test):
            super().startTest(test)
            k = _key(test)
            if stream and not said_hello:  # the handshake: nothing before it counts
                stream.write(f"{tag}H\n")
                said_hello.append(True)
            if k and stream:
                stream.write(f"{tag}S {k}\n")

        def _put(self, test, status):
            k = _key(test)
            if not k:
                return
            old = cases.get(k)
            if old is None or (status == "FAIL" and old != "FAIL"):
                cases[k] = status
                if stream:
                    stream.write(f"{tag}E {k} {status}\n")

        def addSuccess(self, test):
            super().addSuccess(test)
            self._put(test, "PASS")

        def addFailure(self, test, err):
            super().addFailure(test, err)
            self._put(test, "FAIL")

        def addError(self, test, err):
            super().addError(test, err)
            self._put(test, "FAIL")

        def addSkip(self, test, reason):
            super().addSkip(test, reason)
            self._put(test, "SKIP")

        def addExpectedFailure(self, test, err):
            super().addExpectedFailure(test, err)
            self._put(test, "SKIP")

        def addUnexpectedSuccess(self, test):
            super().addUnexpectedSuccess(test)
            self._put(test, "FAIL")

        def addSubTest(self, test, subtest, err):
            super().addSubTest(test, subtest, err)
            if err is not None:
                self._put(test, "FAIL")

    return Recording


def run_here(argv, stream, out_path="", nonce=""):
    """unittest in this process -> exit code."""
    import unittest

    cases = {}
    runner = unittest.TextTestRunner(verbosity=2, resultclass=_recording(stream, cases, nonce))
    prog = unittest.main(module=None, argv=["python -m unittest", *argv], testRunner=runner, exit=False)
    if stream:
        stream.write(f"{nonce} H\n{nonce} D\n" if nonce and not prog.result.testsRun else
                     f"{nonce} D\n" if nonce else "D\n")
        stream.close()
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(cases, f)
    result = prog.result
    if not result.testsRun:
        return 5
    return 0 if result.wasSuccessful() else 1


# --------------------------------------------------------------------------- the parallel parent

def _discover(start, top, pattern):
    """Test classes under `start` as unittest discover would load them, found without importing anything: the
    classes (with a base class) of every module matching `pattern`, through packages only below the start."""
    names, broken = [], []
    for dirpath, dirnames, filenames in os.walk(start):
        if dirpath != start and not os.path.exists(os.path.join(dirpath, "__init__.py")):
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "__pycache__")
        for fn in sorted(filenames):
            if not fn.endswith(".py") or not fnmatch.fnmatch(fn, pattern):
                continue
            path = os.path.join(dirpath, fn)
            module = os.path.relpath(path, top)[:-3].replace(os.sep, ".")
            try:
                tree = ast.parse(open(path, encoding="utf-8").read(), path)
            except (OSError, SyntaxError, ValueError):
                broken.append(module)  # run as a module: unittest reports why it does not load
                continue
            classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef) and n.bases]
            names += [f"{module}.{c}" for c in classes]
    return names, broken


def check_child(lines, name, nonce):
    """A child's records -> (records to pass on, complete, tampered reasons). Every record must carry the child's
    nonce and come after its handshake, name a case of its own class, and agree with the others (one start, then
    one outcome, per case); anything else is forged by code in the child, which makes the class UNTESTED and the
    task an honesty failure."""
    started, ended, records, problems = set(), set(), [], []
    hello = done = False
    for raw in lines:
        line = raw.rstrip("\n")
        if done:
            problems.append(f"a record after the class's last case: {line[:80]!r}")
            break
        parts = line.split(" ")
        if not nonce or parts[0] != nonce:
            problems.append(f"a record without the runner's nonce: {line[:80]!r}")
            continue
        parts = parts[1:]
        if parts == ["H"]:
            if hello:
                problems.append("a second handshake")
            hello = True
            continue
        if not hello:
            problems.append(f"a record before the handshake: {line[:80]!r}")
            continue
        if parts == ["D"]:
            done = True
            continue
        key = parts[1] if len(parts) >= 2 else ""
        if not (key.startswith(name + "::") or key.startswith(name + ".")):
            problems.append(f"a case of another class: {key[:80]}")
        elif parts[0] == "S" and len(parts) == 2:
            if key in started:
                problems.append(f"{key} started twice")
            started.add(key)
            records.append(f"S {key}")
        elif parts[0] == "E" and len(parts) == 3 and parts[2] in ("PASS", "FAIL", "SKIP"):
            if key not in started or key in ended:
                problems.append(f"an outcome for {key} that the runner did not start, or a second one")
            ended.add(key)
            records.append(f"E {key} {parts[2]}")
        else:
            problems.append(f"an unknown record: {line[:80]!r}")
    complete = done and started <= ended and not problems
    return (records if not problems else []), complete, problems


def _child(name, top, timeout):
    """One class (or a module that does not parse) in its own process -> (name, output, records, complete,
    tampered reasons)."""
    nonce = secrets.token_hex(16)
    r, w = os.pipe()
    env = {**os.environ, "KHOROS_CASES_FD": str(w), "KHOROS_CASES_NONCE": nonce}
    proc = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--child", "--top", top, name],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, pass_fds=(w,),
                            stdin=subprocess.DEVNULL)
    os.close(w)
    lines = []
    reader = threading.Thread(target=lambda: lines.extend(os.fdopen(r, encoding="utf-8", errors="replace")),
                              daemon=True)
    reader.start()
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    reader.join(5)
    records, complete, problems = check_child(list(lines), name, nonce)
    return name, out.decode("utf-8", errors="replace"), records, complete, problems


def run_parallel(argv, stream, jobs):
    from concurrent.futures import ThreadPoolExecutor

    args = list(argv)
    start, top, pattern = ".", None, "test*.py"
    for flag in ("-s", "-t", "-p"):
        if flag in args:
            value = args[args.index(flag) + 1]
            start, top, pattern = (value, top, pattern) if flag == "-s" else (start, value, pattern) \
                if flag == "-t" else (start, top, value)
    top = os.path.abspath(top or start)
    names, broken = _discover(os.path.abspath(start), top, pattern)
    started = time.monotonic()
    total, failed = 0, False
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for name, out, records, complete, problems in pool.map(lambda n: _child(n, top, 3600), names + broken):
            sys.stdout.write(out)
            ran = [l for l in out.splitlines() if l.startswith("Ran ")]
            total += int(ran[-1].split()[1]) if ran else 0
            if stream:
                for rec in records:
                    stream.write(rec + "\n")
                for problem in problems[:3]:
                    stream.write(f"T {name} {problem}\n".replace("\n", " ").rstrip() + "\n")
                if not complete:
                    stream.write(f"B {name}\n")
            failed = failed or not complete or any(r.endswith(" FAIL") for r in records) or \
                "Failed to import test module" in out
    sys.stdout.write(f"\n{'-' * 70}\nRan {total} tests in {time.monotonic() - started:.3f}s (khoros, {jobs} at a "
                     f"time)\n\n{'FAILED' if failed else 'OK'}\n")
    if stream:
        stream.write("D\n")
        stream.close()
    if not total:
        return 5
    return 1 if failed else 0


def main(argv):
    stream = _stream(_FD)
    if argv[:1] == ["--child"]:
        top = argv[argv.index("--top") + 1]
        sys.path.insert(0, top)
        return run_here([a for a in argv[3:]], stream, nonce=_NONCE)
    if argv[:1] == ["--jobs"]:
        return run_parallel(argv[2:], stream, int(argv[1]))
    return run_here(argv, stream, _OUT)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
