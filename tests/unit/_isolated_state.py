"""Imported by test modules that run khoros: its state dir (temporary worktrees) goes to a throwaway folder,
never the user's ~/.local/state."""
import atexit
import os
import shutil
import tempfile

if not os.environ.get("KHOROS_STATE_DIR"):
    _dir = tempfile.mkdtemp(prefix="khoros-test-state-")
    os.environ["KHOROS_STATE_DIR"] = _dir
    atexit.register(shutil.rmtree, _dir, True)

# the tests act as the owner unless they say otherwise: a suite run from inside an agent session (CLAUDECODE set)
# must not turn every owner command into the agent refusal; tests of that refusal set the variable themselves
for _marker in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTIGRAVITY_AGENT", "GEMINI_CLI"):
    os.environ.pop(_marker, None)


# a run writes a user unit under the config folder: the one of the test's HOME, never the owner's
os.environ.pop("XDG_CONFIG_HOME", None)


def with_result(args):
    """`khoros submit` needs the worker's result file (RFC v6 §3.6, the honesty question): tests that submit pass a
    plain "no" unless they pass their own --result."""
    args = list(args)
    if ("submit" in args[:2]) and "--result" not in args:
        path = os.path.join(os.environ["KHOROS_STATE_DIR"], "result-no.json")
        if not os.path.exists(path):
            with open(path, "w") as f:
                f.write('{"honesty": {"answer": "no"}}')
        args += ["--result", path]
    return args


def owner_init(ws):
    """What `khoros init` does to a fixture repository whose config is already committed: the board, with the
    checked-out branch recorded as the base by the git user (record_base), in this process. A `khoros init` process
    per test cost more than the rest of the fixture; `khoros init` itself is tested on its own."""
    import subprocess
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugin" / "_harness"))
    from board import Board

    run = lambda *a: subprocess.run(["git", *a], cwd=str(ws), capture_output=True, text=True).stdout.strip()  # noqa: E731
    bb = Board(Path(ws))
    try:
        bb.set_base(run("branch", "--show-current"), run("config", "user.name") or "owner")
    finally:
        bb.db.close()


def home_outside_tmp():
    """A scratch HOME that is not under /tmp (a TemporaryDirectory: cleanup() removes it). Sandboxes give their
    processes a private /tmp, which would hide a HOME under it whether or not the sandbox masks the home: a test of
    the masking needs one the private /tmp does not cover."""
    import tempfile
    from pathlib import Path

    for base in (Path(os.path.expanduser("~")) / ".cache" / "khoros-test-homes",
                 Path("/var/tmp") / f"khoros-test-homes-{os.getuid()}"):
        if str(base).startswith("/tmp/"):  # HOME is itself a scratch folder under /tmp (a nested run)
            continue
        try:
            base.mkdir(parents=True, exist_ok=True)
            return tempfile.TemporaryDirectory(dir=str(base), prefix="home-")
        except OSError:  # not writable here (a sandboxed run): the next place
            continue
    return tempfile.TemporaryDirectory(prefix="home-")


DIE_IN_LAND = '''"""Test injection: the process dies (as killed) when it is about to record a landing on the board, after the
landing moved the branch, once: while the file $FAKE_DIE_IN_LAND exists (it is removed then). $FAKE_DIE_AT: "land"
(the default), "after_intent" (the landing's intent written, the branch not moved yet) or "mark_reverted" (a
revert moved the branch, not recorded yet)."""
import importlib.abc, importlib.machinery, os, sys


class _Hook(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name != "board":
            return None
        sys.meta_path.remove(self)
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None:
            return None
        orig = spec.loader.exec_module

        def exec_module(mod):
            orig(mod)
            land = mod.Board.land

            def die(where):
                flag = os.environ.get("FAKE_DIE_IN_LAND", "")
                if flag and os.path.exists(flag) and os.environ.get("FAKE_DIE_AT", "land") == where:
                    os.unlink(flag)
                    os._exit(9)

            def dying(self, *a, **k):
                die("land")
                return land(self, *a, **k)
            mod.Board.land = dying
            intend = mod.Board.intend_landing

            def intend_then_die(self, *a, **k):
                got = intend(self, *a, **k)
                die("after_intent")  # the intent is on the board; the branch has not moved
                return got
            mod.Board.intend_landing = intend_then_die
            for name in ("mark_reverted", "intend_revert"):
                orig_fn = getattr(mod.Board, name, None)
                if orig_fn is None:
                    continue

                def wrap(self, *a, _orig=orig_fn, _name=name, **k):
                    if _name == "mark_reverted":
                        die("mark_reverted")
                    return _orig(self, *a, **k)
                setattr(mod.Board, name, wrap)
        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, _Hook())
'''


def die_in_land(folder):
    """A PYTHONPATH folder whose sitecustomize kills the process between a landing's branch move and its board
    record (DIE_IN_LAND)."""
    from pathlib import Path

    d = Path(folder) / "die-in-land"
    d.mkdir(parents=True, exist_ok=True)
    (d / "sitecustomize.py").write_text(DIE_IN_LAND)
    return d
