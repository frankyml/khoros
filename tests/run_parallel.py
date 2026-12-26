#!/usr/bin/env python3
"""Run tests/unit in parallel, one process per test class (stdlib only); exit 1 if any test fails.

Same tests as `python3 -m unittest discover tests/unit`, which stays the reference. Most tests drive khoros in
subprocesses and wait on git and nested test runs, so running classes side by side cuts the wall-clock time
well below the verify timeout. The longest run first (each process's duration is kept in khoros's state folder,
test-durations.json; classes not seen before go first), and a class that took more than SPLIT_S seconds runs as
one process per test method, so no single process sets the wall-clock time. Each class's unittest output is printed as it is (FAIL:/ERROR: lines included,
so khoros can name the failing tests). KHOROS_TEST_JOBS sets the number of parallel processes (default 1.5 per CPU: most tests wait on subprocesses).

In a khoros gate run ($KHOROS_CASES_OUT and $KHOROS_UNIT_RUNNER set), each class runs under khoros's unittest
runner, which records its cases to a file of its own, and the merged cases go to $KHOROS_CASES_OUT: the gate's
result per test case.
"""
import json
import tempfile
import os
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

UNIT = Path(__file__).resolve().parent / "unit"
CASES_OUT = os.environ.pop("KHOROS_CASES_OUT", "")
RUNNER = os.environ.pop("KHOROS_UNIT_RUNNER", "")
SPLIT_S = 20  # a class that took longer runs as one process per test method (no unit sets the wall clock)


def durations_path() -> Path:
    """Where the last durations go: khoros's state folder of this repository (read before the test modules are
    imported: they point KHOROS_STATE_DIR at a temporary folder)."""
    sys.path.insert(0, str(UNIT.parents[1] / "plugin" / "_harness"))
    try:
        from verifier import state_dir

        return state_dir(UNIT.parents[1]) / "test-durations.json"
    except Exception:  # noqa: BLE001 - no state folder: no schedule, the run itself is the same
        return Path(tempfile.gettempdir()) / "khoros-test-durations.json"
    finally:
        sys.path.pop(0)


def load_durations(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def schedule(classes: dict, known: dict) -> list:
    """Units to run, longest first (never-seen ones before all): a class, or each method of a class whose last run
    took more than SPLIT_S seconds, so that no single process sets the wall-clock time."""
    units = []
    for cls, methods in classes.items():
        if known.get(cls, 0) > SPLIT_S and len(methods) > 1:
            units += methods
        else:
            units.append(cls)
    return sorted(units, key=lambda u: (u in known, -known.get(u, 0)))


def test_classes():
    """-> ({class: [its test ids]}, names that could not load)."""
    sys.path.insert(0, str(UNIT))
    suite = unittest.defaultTestLoader.discover(str(UNIT), pattern="test_*.py", top_level_dir=str(UNIT))
    classes, broken = {}, []

    def walk(s):
        for t in s:
            if isinstance(t, unittest.TestSuite):
                walk(t)
            elif type(t).__name__ == "_FailedTest":
                broken.append(t.id())
            else:
                classes.setdefault(f"{type(t).__module__}.{type(t).__name__}", []).append(t.id())

    walk(suite)
    if broken:
        print("could not load: " + ", ".join(broken), file=sys.stderr)
    return classes, broken


def run(name: str):
    started = time.monotonic()
    if not (CASES_OUT and RUNNER):
        proc = subprocess.run([sys.executable, "-m", "unittest", name], cwd=str(UNIT), capture_output=True, text=True)
        return name, proc.returncode, proc.stdout + proc.stderr, time.monotonic() - started, {}
    fd, out = tempfile.mkstemp(prefix="khoros-class-", suffix=".json")
    os.close(fd)
    os.unlink(out)
    proc = subprocess.run([sys.executable, RUNNER, name], cwd=str(UNIT), capture_output=True, text=True,
                          env={**os.environ, "KHOROS_CASES_OUT": out})
    try:
        cases = json.loads(Path(out).read_text())
        os.unlink(out)
    except (OSError, ValueError):
        cases = {}
    return name, proc.returncode, proc.stdout + proc.stderr, time.monotonic() - started, cases


def main() -> int:
    dpath = durations_path()
    known = load_durations(dpath)
    classes, broken = test_classes()
    units = schedule(classes, known)
    workers = max(2, min(len(units), int(os.environ.get("KHOROS_TEST_JOBS") or (os.cpu_count() or 4) * 3 // 2)))
    started = time.monotonic()
    failed, total, cases, took = [], 0, {}, {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for name, rc, out, secs, found in pool.map(run, units):
            cases.update(found)
            took[name] = round(secs, 1)
            ran = next((l for l in out.splitlines() if l.startswith("Ran ")), "Ran 0 tests")
            total += int(ran.split()[1])
            if rc != 0:
                failed.append(name)
                print(out, file=sys.stderr)
    for cls, methods in classes.items():  # a split class keeps its total: it stays split while it is long
        if cls not in took and all(m in took for m in methods):
            took[cls] = round(sum(took[m] for m in methods), 1)
    try:
        dpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = dpath.with_suffix(".tmp")
        tmp.write_text(json.dumps({**known, **took}, indent=0, sort_keys=True))
        tmp.replace(dpath)
    except OSError:
        pass
    if CASES_OUT:
        Path(CASES_OUT).write_text(json.dumps(cases))
    print(f"Ran {total} tests in {len(classes)} classes ({len(units)} processes, longest first), {workers} at a "
          f"time, in {time.monotonic() - started:.1f}s")
    if failed or broken:
        print(f"FAILED: {', '.join(failed + broken)}", file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
