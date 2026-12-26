#!/usr/bin/env python3
"""
Khoros - verification engine (stdlib only).

Runs static checks over the files in scope and, optionally, the project's own tests. Every check that does
not apply is reported as "skipped: <reason>"; failures carry a "How to fix" hint and the tail of the output.

Checks: secrets, python syntax, JS syntax (node --check), JSON/YAML/TOML parse, test tampering, lint
commands (verify.lint_commands), tests (unittest, pytest, npm, go, cargo, make; failing ids from their
output or from JUnit XML reports).
"""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple



SKIP_DIRS = {".git", "build", ".gradle", "node_modules", "__pycache__", ".venv", "venv", ".worktrees", ".pytest_cache"}
BINARY_SUFFIXES = (".db", ".pyc", ".png", ".jpg", ".jar", ".apk", ".so")
TAIL_LINES = 60

DEFAULT_VERIFY_CONFIG: Dict[str, Any] = {
    "gate": "on",
    "test_command": "",
    "lint_commands": [],
    "test_timeout": 240,
    "max_stop_blocks": 3,
    "loop_edit_threshold": 8,
    "gate_budget": 270,  # seconds for the whole Stop gate (lint + tests + baseline); hook timeout is 300
    "allow_test_mutation": False,
    "review": True,  # ask for a fresh-context review at delivery (Stop gate)
    "review_min_lines": 40,  # new code lines since the last review request that trigger one
    "worktree_setup": "",  # prepares khoros's temporary worktrees instead of linking LINKS (see bin/khoros)
    # checkout-relative files the setup command reads through $KHOROS_SOURCE_ROOT (local.properties): in the run
    # engine's sandbox the checkout is hidden, and only the setup step sees these, read-only
    "setup_readable": [],
    "integration_branch": "",  # e.g. "integration": tasks land there, verified; main follows it when green
    # the gate's per-test evidence (RFC v6 §3.6): where the test command writes JUnit XML (default: Gradle's and
    # Maven's report folders), a command that runs only the named tests on the base commit ({classes}, {files},
    # or {classes:--tests %s} for one argument per class), and what forces a real test run in gate runs
    # ({rerun} in test_command marks where it goes, else it is appended), e.g. Gradle's --rerun
    "test_report_glob": "",
    "test_select_template": "",
    "rerun_args": "",
}

FIX_HINTS = {
    "HARDCODED_PRIVATE_KEY": "Remove the key from the file, load it from an environment variable or secret store, and rotate it.",
    "HARDCODED_API_SECRET": "Move the secret to an environment variable (or .env that is git-ignored) and rotate it.",
    "HARDCODED_PROVIDER_TOKEN": "Remove the provider token from the file, load it from an environment variable or secret store, and rotate it.",
    "PYTHON_SYNTAX_ERROR": "Fix the syntax error at the given line; reproduce with: python3 -m py_compile <file>",
    "JS_SYNTAX_ERROR": "Fix the syntax error at the given line; reproduce with: node --check <file>",
    "CONFIG_PARSE_ERROR": "Fix the malformed config file; it must parse before anything can read it.",
    "UNIT_TEST_FAILURE": "Reproduce with the command shown, fix the failing test or the code it covers, then re-run.",
    "TEST_TIMEOUT": "The test command exceeded its time budget; run it by hand, or raise verify.test_timeout in .harness/config.yaml.",
    "LINT_FAILURE": "Run the lint command shown and fix what it reports.",
    "TEST_MUTATION_BLOCKED": "Restore the test or assertion; make the code pass the test instead. If removing or skipping it is genuinely intended, stop and ask the user: they can allow it with 'verify.allow_test_mutation: on' in .harness/config.yaml (or 'khoros verify --allow-test-changes').",
}


# --------------------------------------------------------------------------- config

def _parse_scalar(raw: str) -> Any:
    raw = raw.strip()
    quoted = re.match(r"""("[^"]*"|'[^']*')\s*(#.*)?$""", raw)
    if quoted:  # a quoted value may be followed by a comment: `""  # empty = auto-detect`
        return quoted.group(1)[1:-1]
    if " #" in raw:
        raw = raw.split(" #", 1)[0].strip()
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        return [_parse_scalar(p) for p in inner.split(",")] if inner else []
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    low = raw.lower()
    if low in ("on", "true", "yes"):
        return "on"
    if low in ("off", "false", "no"):
        return "off"
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    if re.fullmatch(r"-?\d+\.\d+", raw):
        return float(raw)
    return raw


OFF_AS_ZERO = ("session_usd", "task_usd", "day_usd")  # limits (budget) that 0 turns off, and so does the word off


def _coerce(default: Any, value: Any) -> Any:
    """`value` as the type of `default`, or None. bool is checked before int: `False` is an int in Python."""
    if isinstance(default, bool):
        return {"on": True, "off": False}.get(value) if isinstance(value, str) else None
    if isinstance(default, (int, float)):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    return value


def load_verify_config(workspace_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Read the `verify:` section of .harness/config.yaml with a tiny stdlib YAML subset reader.

    Supports `key: scalar`, inline lists `[a, b]` and block lists (`- item`). Files without a
    verify section (v3.1) or unreadable files yield the defaults.
    """
    ws = Path(workspace_dir) if workspace_dir else Path.cwd()
    try:
        text = (ws / ".harness" / "config.yaml").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    return parse_verify_config(text)


def state_dir(root: Path) -> Path:
    """Khoros's per-repository state outside the repository: $KHOROS_STATE_DIR, else
    $XDG_STATE_HOME/khoros/<repo-id> (~/.local/state by default). repo-id is the main checkout's name plus a hash
    of its path, so every worktree of one repository shares it."""
    from board import main_checkout

    override = os.environ.get("KHOROS_STATE_DIR", "").strip()
    main = main_checkout(Path(root)).resolve()
    repo_id = f"{main.name}-{hashlib.sha1(str(main).encode()).hexdigest()[:10]}"
    if override:
        return Path(override) / repo_id
    base = os.environ.get("XDG_STATE_HOME", "").strip() or str(Path.home() / ".local" / "state")
    return Path(base) / "khoros" / repo_id


class WorktreeError(Exception):
    pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class temp_worktree:
    """A detached worktree of `root` at `sha`, removed on exit: the one builder for khoros's temporary worktrees.

    It lives under state_dir(root)/worktrees, on disk (/tmp is often RAM-backed and too small for a build). The
    directory name carries the creating pid; leftovers of dead processes are removed on the next use."""

    def __init__(self, root: Path, sha: str, purpose: str = "wt"):
        self.root, self.sha, self.purpose = Path(root), sha, purpose
        self.wt: Optional[Path] = None

    def _parent(self) -> Optional[Path]:
        parent = state_dir(self.root) / "worktrees"
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None  # fall back to the system temp dir
        for old in parent.iterdir():
            m = re.match(r"[a-z]+-(\d+)-", old.name)
            if m and not _pid_alive(int(m.group(1))):
                subprocess.run(["git", *GIT_SAFE, "worktree", "remove", "--force", str(old)], cwd=str(self.root),
                               capture_output=True, timeout=60)
                shutil.rmtree(old, ignore_errors=True)
        return parent

    def __enter__(self) -> Path:
        parent = self._parent()
        self.wt = Path(tempfile.mkdtemp(prefix=f"{self.purpose}-{os.getpid()}-", dir=str(parent) if parent else None))
        subprocess.run(["git", *GIT_SAFE, "worktree", "prune"], cwd=str(self.root), capture_output=True, timeout=30)
        try:
            proc = subprocess.run(["git", *GIT_SAFE, "worktree", "add", "--detach", str(self.wt), self.sha], cwd=str(self.root),
                                  capture_output=True, text=True, timeout=120)
            ok = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if not ok:
            self.__exit__()
            raise WorktreeError(f"could not check out {self.sha[:12]}")
        return self.wt

    def __exit__(self, *exc) -> None:
        if self.wt is None:
            return
        try:
            subprocess.run(["git", *GIT_SAFE, "worktree", "remove", "--force", str(self.wt)], cwd=str(self.root),
                           capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(self.wt, ignore_errors=True)
        subprocess.run(["git", *GIT_SAFE, "worktree", "prune"], cwd=str(self.root), capture_output=True, timeout=30)
        self.wt = None


WORKTREE_LINKS = ("node_modules", ".venv", "venv", "local.properties")  # ignored, but tests need them


def prepare_worktree(root: Path, wt: Path, cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """Make a fresh worktree of `root` runnable; returns an error message, or None.

    With verify.worktree_setup, run that command in the worktree (resolved against the source checkout, so the
    trusted copy runs, not the one in the commit under test) with KHOROS_SOURCE_ROOT set; nothing is linked.
    Without it, link the ignored WORKTREE_LINKS entries. `cfg` defaults to root's config."""
    import shlex

    cfg = cfg if cfg is not None else load_verify_config(root)
    setup = str(cfg.get("worktree_setup") or "").strip()
    if not setup:
        for name in WORKTREE_LINKS:
            if (root / name).exists() and not (wt / name).exists():
                try:
                    os.symlink(root / name, wt / name)
                except OSError:
                    pass
        return None
    try:
        argv = shlex.split(setup)
    except ValueError as e:
        return f"verify.worktree_setup cannot be parsed: {e}"
    if "/" in argv[0] and not os.path.isabs(argv[0]):
        argv[0] = str(root / argv[0])
    shown = []
    real = root.resolve()
    listed = {real / str(e).strip() for e in cfg.get("setup_readable") or [] if str(e).strip()}
    for entry in cfg.get("setup_readable") or []:
        rel = str(entry).strip()
        target = (root / rel).resolve()
        if not rel or os.path.isabs(rel) or ".." in Path(rel).parts or real not in target.parents:
            return f"verify.setup_readable: {rel!r} is not a path inside the checkout"
        if target != real / rel and target not in listed:  # a link (or a linked folder) to an unlisted file: .env
            return (f"verify.setup_readable: {rel!r} is a link to {target.relative_to(real)}, which is not listed: "
                    "list it too if the setup step may read it")
        shown.append((target, root / rel))
    # like every command of a gate: in the run engine, inside its OS sandbox with its clean environment (the
    # worktree holds a worker's commit, which the setup command may read or run)
    rc, out, timed_out = _run_command(argv, wt, 300, extra_env={"KHOROS_SOURCE_ROOT": str(root)}, show=shown)
    if timed_out:
        return f"verify.worktree_setup ({setup}) did not finish in 300 s"
    if rc != 0:
        tail = " | ".join(out.strip().splitlines()[-5:])
        return f"verify.worktree_setup ({setup}) exited {rc}: {tail or 'no output'}"
    return None


def parse_verify_config(text: str) -> Dict[str, Any]:
    """The `verify:` section of a config.yaml text (see load_verify_config); defaults for what is missing."""
    return parse_section(text, "verify", DEFAULT_VERIFY_CONFIG)


# other sections of .harness/config.yaml, read the same way
SECTION_DEFAULTS: Dict[str, Dict[str, Any]] = {
    # stall_minutes: a CLAIMED task with no worker activity this long is reported STALLED; landing_timeout
    # (seconds): the most a landing waits for the integration lock, and the most its verification of the merge runs
    # run engine (engine.py, RFC v6 §3.5): max_questions open owner questions before the run stops claiming,
    # max_landings landings before it pauses until `khoros seen`, rate_limit_minutes the pause after an API limit
    # without a reset time; notify: desktop (notify-send when the run needs the owner) or off
    "run": {"stall_minutes": 15, "landing_timeout": 1800, "max_questions": 5, "max_landings": 10,
            "rate_limit_minutes": 30, "notify": "desktop"},
    # lanes: tasks worked at once; max_concurrent_builds: verifications at once (the engine's gate, a worker's
    # `khoros verify`); min_free_mb: no phase starts below this free space; max_turns and phase_minutes (x the
    # tier's wall-clock factor): backstops per phase (an implementer out of turns goes on in a fresh session while
    # its token budget lasts); max_gate_failures: gate refusals or blocks in a row that
    # halt the run; max_overturn_rate: the share of adjudicated review findings overturned in the run (from 6
    # findings on) above which the run halts; claude_bin, model, allowed_tools (added to the engine's list): the worker. sandbox: bwrap (the
    # OS sandbox of workers and gate test runs; a run refuses to start without bubblewrap) or off; sandbox_readable:
    # paths under the owner's home an implementer and a gate test run see read-only (the home is hidden from them:
    # toolchains such as ~/.local/share/jdk-17, ~/Android/Sdk); sandbox_writable: build caches a
    # sandbox may write (~/.gradle, ~/.cache/uv), each as a throwaway copy-on-write overlay: the real folder is never
    # written, and what one sandbox writes is deleted with it (no overlay mounts here: the run does not start); pass_env: variables (names or globs) passed to workers and
    # test runs; network: off cuts gate test runs from the network (workers keep it: the API); watchdog: systemd (a
    # transient user unit restarts a crashed engine) or off; on_boot (with the watchdog): resume an interrupted run at
    # the owner's next login after a reboot and say so, notify only, or off
    "engine": {"lanes": 2, "max_concurrent_builds": 2, "min_free_mb": 2048, "max_turns": 150, "phase_minutes": 90,
               "max_gate_failures": 3, "max_overturn_rate": 0.5, "claude_bin": "", "model": "", "allowed_tools": [],
               "sandbox": "bwrap", "sandbox_readable": [], "sandbox_writable": [], "pass_env": [], "network": "on", "watchdog": "systemd",
               "on_boot": "resume"},
    # RFC v6 §3.2 rule 1: output tokens per task = unit_tokens x the tier's factor (risk.py: T0 1, T1 1.5, T2 3).
    # US dollars at list prices (what the use would cost on the API, also with a subscription), each off with 0 or
    # off: session_usd one session of Claude Code (--max-budget-usd); task_usd all sessions of a task: over either,
    # the task is BLOCKED with a question; day_usd all sessions of a day (local time) in this repository: the run
    # pauses and goes on the next day, or once a higher limit is committed and the run resumed
    "budget": {"unit_tokens": 150000, "session_usd": 15, "task_usd": 30, "day_usd": 200},
    # prototype_dir: prototype versions shown on the dashboard. Product-lite (RFC v6 §3.1, §3.7; product.py): the
    # project's needs, decisions and personas documents (paths, read from the base commit, never written); advisor:
    # on adds the advise phase to a brief (feature tasks with advise_min_criteria criteria or more); max_tasks caps a
    # define batch
    "product": {"prototype_dir": "prototype", "needs": "", "decisions": "", "personas": "", "advisor": "off",
                "advise_min_criteria": 3, "max_tasks": 25},
    # prototype stage (RFC v6 §3.8; prototype.py): triggers, globs of UI paths whose batch tasks get a ux prototype
    # (define may ask for any kind); screenshot_command (run in the gate sandbox on the landed commit of a task
    # that had a prototype) and screenshots (a glob, relative to the worktree, of the PNG files it writes)
    "prototype": {"triggers": [], "screenshot_command": "", "screenshots": "", "screenshot_timeout": 900},
    # the owner floor (globs added to the core ones, read from the base branch), the audit sample (audit_rate x
    # the tier's factor) and the risk tiers' inputs (risk.py): t1 and t2 paths (gitignore-style), t2_patterns
    # (regex on added and removed lines)
    "risk": {"policy": [], "irreversible": [], "audit_rate": 0.1, "t1": [], "t2": [], "t2_patterns": []},
}


def load_section(workspace_dir: Path, section: str) -> Dict[str, Any]:
    try:
        text = (Path(workspace_dir) / ".harness" / "config.yaml").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    return parse_section(text, section, SECTION_DEFAULTS[section])


def parse_section(text: str, section: str, defaults: Dict[str, Any]) -> Dict[str, Any]:
    """One top-level section of a config.yaml text; defaults for what is missing, unknown keys ignored."""
    cfg = dict(defaults)
    for key, value in defaults.items():
        if isinstance(value, list):
            cfg[key] = []
    in_section = False
    current_list: Optional[str] = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            in_section = bool(re.match(re.escape(section) + r"\s*:\s*(#.*)?$", line))
            current_list = None
            continue
        if not in_section:
            continue
        stripped = line.strip()
        if stripped.startswith("- ") and current_list:
            item = _parse_scalar(stripped[2:])
            if not isinstance(cfg.get(current_list), list):
                cfg[current_list] = []
            cfg[current_list].append(item)
            continue
        m = re.match(r"([A-Za-z_][\w-]*)\s*:\s*(.*)$", stripped)
        if not m:
            continue
        key, rest = m.group(1), m.group(2)
        if key not in defaults:
            current_list = None
            continue
        if rest == "" or rest.startswith("#"):
            current_list = key
            cfg[key] = []
            continue
        current_list = None
        value = _parse_scalar(rest)
        value = 0 if value == "off" and key in OFF_AS_ZERO else _coerce(defaults[key], value)
        if value is None:
            continue  # wrong type for this key: keep the default rather than guess
        cfg[key] = value
    for key, value in defaults.items():
        if isinstance(value, list) and not isinstance(cfg[key], list):
            cfg[key] = [cfg[key]] if isinstance(cfg[key], str) and cfg[key] else []
    return cfg


# --------------------------------------------------------------------------- git / files

def git_changed_files(workspace_dir: Path, include_deleted: bool = False) -> Optional[List[Path]]:
    """Files changed vs HEAD plus untracked (non-ignored); deleted ones only if asked. None outside git."""
    def git(*args: str) -> Optional[str]:
        try:
            proc = subprocess.run(["git", *GIT_SAFE, *args], cwd=str(workspace_dir), capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    top = git("rev-parse", "--show-toplevel")
    if top is None:
        return None
    root = Path(top.strip())
    names = set()
    # `diff HEAD` fails in a repo without commits; fall back to the index
    tracked = git("diff", "--name-only", "HEAD")
    if tracked is None:
        tracked = git("diff", "--name-only", "--cached") or ""
        tracked += git("diff", "--name-only") or ""
    names.update(n for n in tracked.splitlines() if n)
    names.update(n for n in (git("ls-files", "--others", "--exclude-standard") or "").splitlines() if n)
    return sorted(p for p in (root / n for n in names) if include_deleted or p.is_file())


def expand_files(targets: List[Path]) -> List[Path]:
    files: List[Path] = []
    for target in targets:
        if not target.exists():
            continue
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for f in candidates:
            # skip-dirs apply below a directory target only: a checkout living under `.worktrees/` or `build/`
            # must not have all its files skipped because of where it sits
            below = f.relative_to(target).parts if target.is_dir() else ()
            if f.is_file() and not any(p in SKIP_DIRS for p in below) and f.suffix.lower() not in BINARY_SUFFIXES:
                files.append(f)
    return files


def files_inside(root: Path, files: List[Path]) -> Tuple[List[Path], List[Path]]:
    """-> (files whose real path is inside root, files that are links leading out of it)."""
    base = Path(root).resolve()
    inside, outside = [], []
    for f in files:
        try:
            real = Path(f).resolve()
        except (OSError, RuntimeError):
            outside.append(f)
            continue
        if real == base or base in real.parents:
            inside.append(f)
        else:
            outside.append(f)
    return inside, outside


def is_test_file(path: Path, root: Optional[Path] = None) -> bool:
    """Judged on the path inside the repo: a checkout under ~/test/ must not make every file a test file."""
    if root is not None:
        try:
            path = path.relative_to(root)
        except ValueError:
            pass
    s = "/" + path.as_posix().lower()
    name = path.name.lower()
    if "/tests/" in s or "/test/" in s or "/__tests__/" in s:
        return True
    if name.startswith("test_") or name.endswith("_test.py") or name.endswith("_test.go"):
        return True
    if name.endswith("test.kt") or name.endswith("tests.kt") or name.endswith("test.java"):
        return True
    if name.endswith(".spec.ts") or name.endswith(".test.ts") or name.endswith(".spec.js") or name.endswith(".test.js"):
        return True
    return False


def _tail(text: str, lines: int = TAIL_LINES) -> str:
    # a minified bundle can put megabytes on one line: cap line length as well as line count
    return "\n".join(l[:400] for l in text.strip().splitlines()[-lines:])


MAX_OUTPUT_BYTES = 4_000_000
_ACTIVE_GROUPS: set = set()


_RAW, _ESC = 0x10FF00, 0x10FEFF  # private code points, for a byte that is no UTF-8 and before a real one of these
_AS_READ = {0xDC00 + b: chr(_RAW + b) for b in range(0x80, 0x100)}
_AS_READ.update({c: chr(_ESC) + chr(c) for c in (_ESC, *range(_RAW + 0x80, _RAW + 0x100))})
_AS_WRITTEN = re.compile(f"{chr(_ESC)}(.)|([{chr(_RAW + 0x80)}-{chr(_RAW + 0xFF)}])", re.DOTALL)


def decoded(raw: bytes) -> str:
    """A git command's output as text (line ends as "\n"). Two outputs read the same only when their bytes are the same:
    one replacement character for every byte that is no UTF-8 would make a changed Latin-1 letter no change. Unlike
    with "surrogateescape", the text can be printed and stored."""
    text = raw.decode("utf-8", "surrogateescape").replace("\r\n", "\n").replace("\r", "\n")
    return text if text.isascii() else text.translate(_AS_READ)


def encoded(text: str) -> bytes:
    """The bytes that `decoded` read as `text` (but for its line ends)."""
    return _AS_WRITTEN.sub(lambda m: m.group(1) or chr(0xDC00 + ord(m.group(2)) - _RAW), text).encode(
        "utf-8", "surrogateescape")


# khoros's git calls in a worktree a check ran in: no fsmonitor or hooks from its config, no automatic gc
GIT_SAFE = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
            "-c", "maintenance.auto=false")
_LAUNCH = {"busy": False, "pending": False}
_ABORT = {"on": False}  # the run engine stops: every command of this process is killed, and none starts
_SANDBOX: Dict[str, Any] = {"wrap": None, "about": ""}  # the run engine's gate: every command runs in its OS sandbox


def command_sandbox_about() -> str:
    """Which sandbox the commands run in now ("" for none): what a kept test run is only good for."""
    return _SANDBOX["about"] if _SANDBOX["wrap"] else ""


def set_command_sandbox(wrap: Optional[Callable], about: str = "on") -> None:
    """The run engine sets this for its process: wrap(cmd, cwd, shell, env, tmp, own_env_names) -> (argv, env,
    what holds the sandbox's descriptors until the command started), so every test, lint and check command of its gates runs sandboxed (sandbox.gate_wrapper); None ends it."""
    _SANDBOX.update(wrap=wrap, about=about)


def commands_aborted() -> bool:
    return _ABORT["on"]


def abort_commands(on: bool = True) -> None:
    """The run engine's stop: kill the running commands of every gate in this process and fail the ones that
    would start (their verdicts are discarded); on=False ends that."""
    _ABORT["on"] = on
    if on:
        kill_active_children()


def kill_active_children() -> None:
    """SIGKILL every command process group still running."""
    for pid in list(_ACTIVE_GROUPS):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


def terminate_requested() -> None:
    """The gate's SIGTERM handler: take every running command down and exit. A signal that lands while a command
    is being spawned (started but not yet registered) is deferred until it is registered, so it is not missed."""
    if _LAUNCH["busy"]:
        _LAUNCH["pending"] = True
        return
    kill_active_children()
    raise SystemExit(0)


def _run_command(cmd: Any, cwd: Path, timeout: float, shell: bool = False,
                 extra_env: Optional[Dict[str, str]] = None, pass_fds: Tuple[int, ...] = (),
                 tmp: Optional[str] = None, show: List[Tuple[Path, Path]] = ()) -> Tuple[int, str, bool]:
    """Run a command in its own process group; kill the whole group on timeout. -> (rc, output, timed_out).

    Output goes to a temp file, not a pipe: a daemonized grandchild that inherits the descriptor
    cannot keep us waiting after the timeout. Such a grandchild (setsid) leaves the group, so the kill misses it: in
    the run engine's sandbox it dies with the command's PID namespace (sandbox.Spec.args); outside it (the Stop hook,
    `khoros verify` in the owner's session) it outlives the run. In the run engine's gate the command runs in its OS sandbox, writable
    only in `cwd` and `tmp` (a fresh temp folder when not given; the caller's when the command writes results there);
    `show`: (source, path) pairs of the hidden checkout this command alone sees, read-only (verify.setup_readable).
    """
    if _ABORT["on"]:
        return 124, "not run: the run engine stops", True
    env = dict(os.environ)
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env["KHOROS_VERIFY_DEPTH"] = str(int(env.get("KHOROS_VERIFY_DEPTH", "0") or 0) + 1)
    env.update(extra_env or {})
    wrap, own_tmp = _SANDBOX["wrap"], None
    if wrap is not None:
        if tmp is None:
            tmp = own_tmp = tempfile.mkdtemp(prefix="khoros-sbx-")
        cmd, env, held = wrap(cmd, cwd, shell, env, Path(tmp), list(extra_env or {}), show=list(show))
        shell = False
    else:
        held = None
    try:
        # the sandbox's descriptors are closed once, by held.close(): a second close could hit another thread's file
        return _spawn(cmd, cwd, timeout, shell, env, pass_fds, held.pass_fds() if held is not None else ())
    finally:
        if held is not None:
            held.close()
        if own_tmp:
            shutil.rmtree(own_tmp, ignore_errors=True)


def _spawn(cmd: Any, cwd: Path, timeout: float, shell: bool, env: Dict[str, str],
           pass_fds: Tuple[int, ...], held_fds: Tuple[int, ...] = ()) -> Tuple[int, str, bool]:
    with tempfile.TemporaryFile() as sink:
        _LAUNCH["busy"] = True
        try:
            try:
                proc = subprocess.Popen(
                    cmd, cwd=str(cwd), shell=shell, env=env, stdin=subprocess.DEVNULL,
                    stdout=sink, stderr=subprocess.STDOUT, start_new_session=True,
                    pass_fds=(*pass_fds, *held_fds),
                )
            except OSError as e:
                return 127, f"could not start command: {e}", False
            finally:
                for fd in pass_fds:  # the child holds its copy: the parent's would keep the reader waiting
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            _ACTIVE_GROUPS.add(proc.pid)
            if _ABORT["on"]:  # set while this one started: abort_commands' kill may have missed it
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
        finally:
            _LAUNCH["busy"] = False
        if _LAUNCH["pending"]:
            terminate_requested()
        timed_out = False
        try:
            proc.wait(timeout=max(timeout, 0))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        finally:
            _ACTIVE_GROUPS.discard(proc.pid)
        size = sink.seek(0, os.SEEK_END)
        sink.seek(max(0, size - MAX_OUTPUT_BYTES))
        out = sink.read().decode("utf-8", errors="replace")
    return (124 if timed_out or proc.returncode is None else proc.returncode), out, timed_out


# --------------------------------------------------------------------------- test detection

def _tracked_in(ws: Path, folder: Path) -> bool:
    """Does the checkout `ws`'s commit track `folder` (any file in it, or a folder on its way as a link)? A folder
    outside `ws` is not the commit's. True when git cannot tell (refusing a venv is the safe side), except in a
    plain folder that is no repository."""
    try:
        rel = Path(os.path.abspath(folder)).relative_to(Path(os.path.abspath(ws)))
    except ValueError:
        return False
    if not rel.parts:
        return True  # the checkout itself
    paths = ["/".join(rel.parts[:i]) for i in range(1, len(rel.parts) + 1)]  # the folder, and links on its way
    try:
        listed = subprocess.run(["git", *GIT_SAFE, "ls-files", "-z", "--", *paths], cwd=str(ws),
                                capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    if listed.returncode != 0:
        return b"not a git repository" not in listed.stderr
    return bool(listed.stdout.strip(b"\0"))


def find_project_python(ws: Path) -> Tuple[str, str]:
    """The interpreter the project's tests should run with -> (executable, display name).

    The project's own venv wins; otherwise `python3` on PATH. Never the interpreter running the hook, and never a
    venv inside the checkout that its commit tracks (any file in it, or the folder as a link), whoever names it
    (the checkout's .venv/venv, $VIRTUAL_ENV, poetry): the change under test could commit an interpreter that
    reports every test passed. A venv nothing tracks is the owner's (or made by the trusted verify.worktree_setup,
    or linked from the main checkout).
    """
    for rel in (".venv/bin/python", "venv/bin/python", ".venv/Scripts/python.exe", "venv/Scripts/python.exe"):
        candidate = ws / rel
        if candidate.is_file() and os.access(candidate, os.X_OK) and not _tracked_in(ws, ws / rel.split("/", 1)[0]):
            return str(candidate), rel
    venvs = [os.environ.get("VIRTUAL_ENV", "")]
    if (ws / "poetry.lock").exists() and shutil.which("poetry"):  # poetry keeps its venvs outside the project
        try:
            venvs.append(subprocess.run(["poetry", "env", "info", "-p"], cwd=str(ws), capture_output=True,
                                        text=True, timeout=10).stdout.strip())
        except (OSError, subprocess.SubprocessError):
            pass
    for venv in filter(None, venvs):
        candidate = Path(venv) / "bin" / "python"
        if candidate.is_file() and os.access(candidate, os.X_OK) and not _tracked_in(ws, Path(venv)):
            return str(candidate), str(candidate)
    found = shutil.which("python3") or shutil.which("python")
    return (found, "python3") if found else (sys.executable, "python3")


_HAS_PYTEST: Dict[str, bool] = {}
# Can the interpreter import pytest, never the worktree's own pytest.py (code under test, planted or not, must not
# answer this or run in the probe): `-c` puts the current folder first on sys.path, so it is taken off. Not `-P`
# (Python 3.11+): the project's interpreter may be older. A failed import exits 1 without printing its traceback
# (loading the traceback and colour modules is most of the probe's cost when pytest is absent).
PYTEST_PROBE = ("import os, sys\n"
                "here = os.getcwd()\n"
                "sys.path[:] = [p for p in sys.path if p not in ('', '.') and os.path.abspath(p) != here]\n"
                "try:\n    import pytest\nexcept Exception:\n    raise SystemExit(1)")


def _python_has_pytest(py: str, ws: Path) -> bool:
    """Can `py` import pytest (installed for it: the worktree's own pytest.py is not looked at, PYTEST_PROBE)? Asked
    once per process for an interpreter (a gate asks for the head, the base and the merge)."""
    key = py
    if key not in _HAS_PYTEST:
        try:
            _HAS_PYTEST[key] = subprocess.run([py, "-c", PYTEST_PROBE], cwd=str(ws), capture_output=True,
                                              timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return _HAS_PYTEST[key]


PYTEST_CONFIG_FILES = ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")  # pytest's own (9+: the .toml)


def _has_pytest_config(ws: Path) -> bool:
    """A file pytest reads its configuration from: its own (PYTEST_CONFIG_FILES, whatever they hold), or a
    pyproject.toml, setup.cfg or tox.ini with a pytest section."""
    if any((ws / name).exists() for name in PYTEST_CONFIG_FILES):
        return True
    for name, marker in (("pyproject.toml", "[tool.pytest"), ("setup.cfg", "[tool:pytest]"), ("tox.ini", "[pytest]")):
        try:
            if marker in (ws / name).read_text(encoding="utf-8", errors="ignore"):
                return True
        except OSError:
            pass
    return False


def _python_test_dirs(ws: Path) -> Dict[Path, List[str]]:
    """Directories under tests/ or test/ that directly hold test files -> unittest patterns they need."""
    found: Dict[Path, List[str]] = {}
    for top in ("tests", "test"):
        base = ws / top
        if not base.is_dir():
            continue
        for d in [base, *sorted(p for p in base.rglob("*") if p.is_dir())]:
            if any(part in SKIP_DIRS for part in d.relative_to(ws).parts):
                continue
            patterns = [pat for pat in ("test*.py", "*_test.py") if any(d.glob(pat))]
            if patterns:
                found[d] = patterns
    return found


def _unittest_commands(py: str, label_py: str, ws: Path, dirs: Dict[Path, List[str]],
                       verbose: bool = False) -> List[Dict[str, Any]]:
    """One `unittest discover` per test location: discovery only recurses through packages."""
    def rel(p: Path) -> str:
        return p.relative_to(ws).as_posix() or "."

    seen = set()
    runs = []
    for d, patterns in dirs.items():
        top = d
        if (d / "__init__.py").exists():
            while top.parent != ws and (top.parent / "__init__.py").exists():
                top = top.parent
        for pat in patterns:
            key = (top, pat)
            if key in seen:
                continue
            seen.add(key)
            args = ["discover", "-s", rel(top)]
            if (top / "__init__.py").exists():
                args += ["-t", rel(top.parent)]
            if pat != "test*.py":
                args += ["-p", pat]
            if verbose:  # a gate run: khoros's runner, one process per class, each case streamed to khoros
                jobs = str(max(1, min(16, os.cpu_count() or 2)))
                runs.append({"cmd": [py, str(UNIT_RUNNER), "--jobs", jobs, *args], "shell": False,
                             "cases_format": "stream", "label": " ".join([label_py, "-m", "unittest", *args, "-v"])})
            else:
                runs.append({"cmd": [py, str(RUNNER_LAUNCHER), "unittest", *args],  # as `-m unittest` (RUNNER_LAUNCHER)
                             "label": " ".join([label_py, "-m", "unittest", *args]), "shell": False})
    return runs


UNIT_RUNNER = Path(__file__).resolve().parent / "unit_runner.py"


def shadow_refusals(cmd: Any, rc: int, out: str) -> List[str]:
    """Why khoros's launcher or unittest runner refused the run before any test ran (shadow_guard: a worktree module
    that would stand in for one imported later) -> its reasons; [] for any other run."""
    from shadow_guard import EXIT, MARK

    if rc != EXIT or not isinstance(cmd, list) or not {str(RUNNER_LAUNCHER), str(UNIT_RUNNER)} & set(map(str, cmd)):
        return []
    return [line[len(MARK):].strip()[:300] for line in out.splitlines() if line.startswith(MARK)][:20]
RUNNER_LAUNCHER = Path(__file__).resolve().parent / "runner_launcher.py"  # the interpreter's runner, never the worktree's


def with_rerun(command: str, cfg: Dict[str, Any], gate: bool) -> str:
    """test_command with verify.rerun_args in gate runs: at each `{rerun}`, else appended; `{rerun}` is dropped in
    other runs (khoros verify, the Stop gate)."""
    rerun = str(cfg.get("rerun_args") or "").strip() if gate else ""
    if "{rerun}" in command:
        return " ".join(command.replace("{rerun}", rerun).split())
    return f"{command} {rerun}" if rerun else command


def detect_test_commands(
    ws: Path, cfg: Optional[Dict[str, Any]] = None, python_root: Optional[Path] = None, gate: bool = False
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """-> (runs, skip_reasons). Every detected ecosystem contributes its test command(s).

    Each run is {cmd, label, shell}. `python_root` is where the project interpreter is looked up
    (defaults to `ws`; the baseline worktree passes the real checkout, which owns the venv). `gate`: a run of the
    submit gate, which needs a result per test case: verify.rerun_args go in, and the detected Python runners
    print one line per test (-v).
    """
    cfg = cfg or load_verify_config(ws)
    configured = str(cfg.get("test_command") or "").strip()
    if configured:
        command = with_rerun(configured, cfg, gate)
        return [{"cmd": command, "label": command, "shell": True}], []

    reasons: List[str] = []
    runs: List[Dict[str, Any]] = []
    py_dirs = _python_test_dirs(ws)
    if py_dirs:
        py, label_py = find_project_python(python_root or ws)
        if _python_has_pytest(py, ws):
            args = ["-v" if gate else "-q"]  # no -x: the gate compares the full failure set
            if not _has_pytest_config(ws):
                args.extend(sorted({d.relative_to(ws).parts[0] for d in py_dirs}))
            # `python -m pytest`, but the interpreter's pytest: never a pytest.py of the worktree (RUNNER_LAUNCHER)
            run = {"cmd": [py, str(RUNNER_LAUNCHER), "pytest", *args], "label": " ".join([label_py, "-m", "pytest", *args]),
                   "shell": False}
            if gate:  # pytest writes the report after the last test, to a path outside the worktree
                run.update(cases_format="junit", cases_arg="--junitxml={path}")
            runs.append(run)
        else:
            runs.extend(_unittest_commands(py, label_py, ws, py_dirs, verbose=gate))

    pkg = ws / "package.json"
    if pkg.exists():
        try:
            script = (json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}).get("test", "")
        except (OSError, ValueError):
            script = ""
        if script and "no test specified" not in script:
            if shutil.which("npm"):
                runs.append({"cmd": ["npm", "test"], "label": "npm test", "shell": False})
            else:
                reasons.append("npm not installed")
        else:
            reasons.append("package.json has no test script")
    if (ws / "go.mod").exists():
        if shutil.which("go"):
            runs.append({"cmd": ["go", "test", "./..."], "label": "go test ./...", "shell": False})
        else:
            reasons.append("go not installed")
    if (ws / "Cargo.toml").exists():
        if shutil.which("cargo"):
            runs.append({"cmd": ["cargo", "test"], "label": "cargo test", "shell": False})
        else:
            reasons.append("cargo not installed")
    makefile = next((ws / n for n in ("Makefile", "makefile", "GNUmakefile") if (ws / n).exists()), None)
    if makefile is not None and not runs:  # make is the fallback, not one more runner
        try:
            has_target = re.search(r"^test\s*:", makefile.read_text(encoding="utf-8", errors="ignore"), re.MULTILINE)
        except OSError:
            has_target = None
        if has_target:
            if shutil.which("make"):
                runs.append({"cmd": ["make", "test"], "label": "make test", "shell": False})
            else:
                reasons.append("make not installed")
    if not runs and not reasons:
        reasons.append("no test command detected (set verify.test_command in .harness/config.yaml)")
    return runs, reasons


# one test declaration: python def test_*, JUnit/Kotlin @Test, JS it()/test(), Go func Test*
_TEST_DECL = re.compile(r"^\s*(?:(?:async\s+)?def\s+test_\w*|@Test\b|(?:it|test)\s*\(|func\s+Test\w*)")

_UNITTEST_FAILED = re.compile(r"^(?:FAIL|ERROR): (.+?)\s*$", re.MULTILINE)
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+\.py(?:::\S+)?)(?: - .*)?$", re.MULTILINE)


def parse_failing_ids(output: str) -> Optional[List[str]]:
    """Failing test ids from unittest (`FAIL: test_x (mod.Class)`) or pytest (`FAILED path::name`) output."""
    ids = {m.group(1) for m in _UNITTEST_FAILED.finditer(output)} | {m.group(1) for m in _PYTEST_FAILED.finditer(output)}
    return sorted(ids) or None


_JUNIT_DIRS = ("test-results", "surefire-reports", "failsafe-reports")  # Gradle, Maven
_JUNIT_PRUNE = {".git", "node_modules", ".gradle", ".venv", "venv", "__pycache__", ".idea", "src"}


GRADLE_SUMMARY = re.compile(r"^(\d+) actionable tasks?: (.+)$", re.MULTILINE)


def gradle_reused(out: str) -> Optional[str]:
    """When a passing Gradle run executed no task, why no test ran now; else None.

    Gradle skips a task whose inputs match its last successful run (UP-TO-DATE, or FROM-CACHE with the build
    cache), so `65 actionable tasks: 65 up-to-date` passes in a second without running a test. A failed test
    task is never up to date, so the reused results did pass; but nothing covers a change that is not an input
    of any test task, and a test that depends on the environment is not re-checked."""
    summaries = GRADLE_SUMMARY.findall(out)
    if not summaries:
        return None
    total, parts = summaries[-1]
    if any(part.strip().endswith("executed") for part in parts.split(",")):
        return None
    return f"Gradle executed no task ({total} actionable tasks: {parts.strip()}): it reused earlier results"


def junit_failing_ids(ws: Path, since: float, limit_files: int = 2000) -> Optional[List[str]]:
    """Failing test ids (`Class.method`) from JUnit XML reports written after `since`.

    Gradle and Maven print no parsable per-test lines, but both write these reports. None if there are none.
    """
    import xml.etree.ElementTree as ET

    reports: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(ws):
        here = Path(dirpath)
        in_reports = any(part in _JUNIT_DIRS for part in here.parts)
        if here.name in ("build", "target") and not in_reports:  # skip the (huge) intermediates next to reports
            dirnames[:] = [d for d in dirnames if d in _JUNIT_DIRS]
        dirnames[:] = [d for d in dirnames if d not in _JUNIT_PRUNE]
        if in_reports:
            reports.extend(here / f for f in filenames if f.endswith(".xml"))
        if len(reports) > limit_files:
            break
    ids, seen_any = set(), False
    for report in reports:
        try:
            if report.stat().st_mtime < since - 1:
                continue  # from an earlier run (Gradle skips up-to-date test tasks)
            root = ET.parse(str(report)).getroot()
        except (OSError, ET.ParseError):
            continue
        seen_any = True
        for case in root.iter("testcase"):
            if case.find("failure") is not None or case.find("error") is not None:
                ids.add(f"{case.get('classname', '')}.{case.get('name', '')}")
    return sorted(ids) if seen_any and ids else None


# --------------------------------------------------------------------------- results per test case
#
# The gate compares outcomes per test case ("classname::name" -> PASS, FAIL or SKIP). JUnit XML is the contract
# (verify.test_report_glob); without reports, the per-test lines of unittest -v and pytest -v are read.

_RANK = {"FAIL": 2, "PASS": 1, "SKIP": 0}
_UT_CASE = re.compile(r"^(\w+) \(([\w.]+)\)(?: \[[^\]]*\])?(?:\n[^\n]*?)? \.\.\. ", re.MULTILINE)
_UT_WORD = re.compile(r"(ok|FAIL|ERROR|skipped|expected failure|unexpected success)\b")
_UT_STATUS = re.compile(r"^" + _UT_WORD.pattern, re.MULTILINE)
_PT_CASE = re.compile(r"^(\S+?\.py)::(\S+) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b", re.MULTILINE)


def _merge_case(cases: Dict[str, str], key: str, status: str) -> None:
    """A case reported twice (two test tasks, a retry) keeps its worst outcome."""
    if _RANK[status] >= _RANK.get(cases.get(key, "SKIP"), 0) or key not in cases:
        cases[key] = status


def parse_cases(output: str) -> Dict[str, str]:
    """Per-test outcomes from unittest -v (`test_x (mod.Class.test_x) ... ok`) and pytest -v lines."""
    cases: Dict[str, str] = {}
    heads = list(_UT_CASE.finditer(output))
    for i, m in enumerate(heads):
        name, where = m.group(1), m.group(2)
        # the outcome follows "... ", or starts a later line when the test printed something in between
        end = heads[i + 1].start() if i + 1 < len(heads) else len(output)
        status_m = _UT_WORD.match(output, m.end(), end) or _UT_STATUS.search(output, m.end(), end)
        if where.startswith("unittest.loader.") or not status_m:
            continue  # a test module that failed to load: compile_errors reads it
        word = status_m.group(1)
        cls = where[: -len(name) - 1] if where.endswith("." + name) else where
        status = {"ok": "PASS", "skipped": "SKIP", "expected failure": "SKIP"}.get(word, "FAIL")
        _merge_case(cases, f"{cls}::{name}", status)
    for path, rest, word in _PT_CASE.findall(output):
        parts = rest.split("::")
        cls = ".".join([path[:-3].replace("/", "."), *parts[:-1]])
        status = {"PASSED": "PASS", "SKIPPED": "SKIP", "XFAIL": "SKIP"}.get(word, "FAIL")
        _merge_case(cases, f"{cls}::{parts[-1]}", status)
    return cases


def report_files(ws: Path, pattern: str = "", limit_files: int = 5000) -> List[Path]:
    """JUnit XML files under ws: verify.test_report_glob, else every *.xml in Gradle's and Maven's report folders."""
    if pattern:
        return sorted(p for p in ws.glob(pattern) if p.is_file())[:limit_files]
    reports: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(ws):
        here = Path(dirpath)
        in_reports = any(part in _JUNIT_DIRS for part in here.parts)
        if here.name in ("build", "target") and not in_reports:
            dirnames[:] = [d for d in dirnames if d in _JUNIT_DIRS]
        dirnames[:] = [d for d in dirnames if d not in _JUNIT_PRUNE]
        if in_reports:
            reports.extend(here / f for f in filenames if f.endswith(".xml"))
        if len(reports) > limit_files:
            break
    return reports


def junit_cases(ws: Path, pattern: str, since: float) -> Tuple[Dict[str, str], int]:
    """Per-test outcomes from the JUnit XML reports written after `since` -> (cases, stale report count). A report
    older than the run is an earlier run's (a build tool that reused its results), never this run's evidence."""
    import xml.etree.ElementTree as ET

    cases: Dict[str, str] = {}
    stale = 0
    for report in report_files(ws, pattern):
        try:
            if report.stat().st_mtime < since - 0.05:
                stale += 1
                continue
            root = ET.parse(str(report)).getroot()
        except (OSError, ET.ParseError):
            continue
        for case in root.iter("testcase"):
            name = (case.get("name") or "").strip()
            if name.endswith("()"):
                name = name[:-2]
            if case.find("failure") is not None or case.find("error") is not None:
                status = "FAIL"
            elif case.find("skipped") is not None:
                status = "SKIP"
            else:
                status = "PASS"
            _merge_case(cases, f"{case.get('classname', '')}::{name}", status)
    return cases, stale


def parse_stream(lines: List[str], tampered: Optional[List[str]] = None
                 ) -> Tuple[Dict[str, str], set, List[str], bool]:
    """The records khoros's runner streamed -> (cases, started, broken classes, done). An outcome counts for a
    case that started and has none yet; nothing after "D" counts. "T <class> <why>": the runner rejected records
    forged in that class's process (collected in `tampered`)."""
    cases: Dict[str, str] = {}
    started: set = set()
    broken: List[str] = []
    done = False
    for line in lines:
        parts = line.rstrip("\n").split(" ")
        if parts[0] == "D":
            done = True
            break
        if parts[0] == "S" and len(parts) == 2:
            started.add(parts[1])
        elif parts[0] == "E" and len(parts) == 3 and parts[1] in started and parts[1] not in cases \
                and parts[2] in _RANK:
            cases[parts[1]] = parts[2]
        elif parts[0] == "B" and len(parts) == 2:
            broken.append(parts[1])
        elif parts[0] == "T" and len(parts) >= 2 and tampered is not None:
            tampered.append(" ".join(parts[1:])[:200])
    return cases, started, broken, done


def _refused(result: Dict[str, Any], shadowed: List[str]) -> Dict[str, Any]:
    """A run shadow_guard refused: failed, whatever else it says, with its reasons."""
    if shadowed:
        result.update(status="failed", shadowed=shadowed, reason="harness tampering: " + "; ".join(shadowed[:3]))
    return result


def runner_cases(path: Optional[str], fmt: str) -> Dict[str, str]:
    """The cases a runner recorded at a path of its own (khoros's unittest runner: JSON; pytest: JUnit XML)."""
    if not path:
        return {}
    try:
        if fmt == "json":
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return {str(k): v for k, v in data.items() if v in _RANK} if isinstance(data, dict) else {}
        import xml.etree.ElementTree as ET

        cases: Dict[str, str] = {}
        for case in ET.parse(path).getroot().iter("testcase"):
            name = (case.get("name") or "").strip()
            status = "FAIL" if case.find("failure") is not None or case.find("error") is not None else \
                "SKIP" if case.find("skipped") is not None else "PASS"
            _merge_case(cases, f"{case.get('classname', '')}::{name}", status)
        return cases
    except Exception:  # noqa: BLE001 - no report or a broken one: no cases, so the run is UNTESTED
        return {}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


_CLASS_DECL = re.compile(r"\b(?:class|object|interface)\s+(\w+)")


def test_sources(ws: Path, limit_files: int = 20000) -> Dict[str, List[Path]]:
    """Test files under ws by the names a case can be reported under: their path stem and every class or object
    they declare."""
    index: Dict[str, List[Path]] = {}
    n = 0
    for dirpath, dirnames, filenames in os.walk(ws):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", "venv", "__pycache__", "build", "target")
                       and not d.startswith(".")]
        for name in filenames:
            path = Path(dirpath) / name
            if not is_test_file(path, ws) or path.suffix in (".xml", ".json", ".txt", ".md"):
                continue
            n += 1
            if n > limit_files:
                return index
            index.setdefault(path.stem, []).append(path)
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for cls in set(_CLASS_DECL.findall(text)):
                index.setdefault(cls, []).append(path)
    return index


def known_cases(ws: Path, cases: Dict[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """Cases whose class or module is a test source in ws that names the test -> (known, invented). Output and
    reports can be written by the code under test; a case no test source declares is not evidence. (A report
    rewritten for a test that exists cannot be told apart here: Gradle's reports are files in the build folder.)"""
    if not cases:
        return {}, []
    index = test_sources(ws)
    texts: Dict[Path, str] = {}
    known: Dict[str, str] = {}
    invented: List[str] = []
    for key, status in cases.items():
        cls, _, name = key.partition("::")
        simple = cls.split("$", 1)[0].split(".")
        word = re.split(r"[(\[]", name, 1)[0].strip()
        files = [f for part in (simple[-1], *(simple[-2:-1])) for f in index.get(part, [])]
        ok = False
        for f in files:
            if f not in texts:
                try:
                    texts[f] = f.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    texts[f] = ""
            if not word or word in texts[f]:
                ok = True
                break
        if ok:
            known[key] = status
        else:
            invented.append(key)
    return known, invented


def clear_reports(ws: Path, pattern: str = "") -> int:
    """Remove the JUnit reports a fresh worktree already holds (committed ones): whatever is there after a gate
    run was written by it."""
    from sandbox import remove_beneath

    n = 0
    for f in report_files(ws, pattern):
        try:
            rel = f.relative_to(ws)
        except ValueError:
            continue
        if remove_beneath(ws, str(rel)):  # never through a folder the commit made a link
            n += 1
    return n


def parse_test_counts(output: str) -> Optional[Dict[str, int]]:
    """Extract {total, passed, failed, skipped} from unittest or pytest summary output."""
    m_ut = re.search(r"^Ran\s+(\d+)\s+tests?\s+in\b", output, re.MULTILINE)
    if m_ut:
        total = int(m_ut.group(1))
        failed = 0
        skipped = 0
        m_fail = re.search(r"^(?:FAILED|OK)\s*\(([^)]+)\)", output, re.MULTILINE)
        if m_fail:
            details = m_fail.group(1)
            for key in ("failures", "errors"):
                mk = re.search(rf"\b{key}=(\d+)", details)
                if mk:
                    failed += int(mk.group(1))
            ms = re.search(r"\bskipped=(\d+)", details)
            if ms:
                skipped += int(ms.group(1))
        passed = max(0, total - failed - skipped)
        return {"total": total, "passed": passed, "failed": failed, "skipped": skipped}

    m_pt = re.search(r"=+\s*((?:\d+\s+(?:passed|failed|skipped|errors?|xfailed|xpassed)(?:,\s*)?)+).*?=+\s*$", output, re.MULTILINE)
    if m_pt:
        summary = m_pt.group(1)
        counts = {"passed": 0, "failed": 0, "skipped": 0}
        for num_s, kind in re.findall(r"(\d+)\s+(passed|failed|skipped|errors?)", summary):
            n = int(num_s)
            if kind == "passed":
                counts["passed"] += n
            elif kind == "skipped":
                counts["skipped"] += n
            else:
                counts["failed"] += n
        total = counts["passed"] + counts["failed"] + counts["skipped"]
        if total > 0:
            return {"total": total, **counts}
    return None


# --------------------------------------------------------------------------- pipeline

def _is_jsonc(f: Path) -> bool:
    """JSON files that editors and tools read with comments and trailing commas allowed."""
    name = f.name.lower()
    return (
        name.endswith(".jsonc")
        or name.startswith(("tsconfig", "jsconfig"))
        or name == "devcontainer.json"
        or ".vscode" in f.parts
        or ".devcontainer" in f.parts
    )


def _strip_jsonc(text: str) -> str:
    """Drop // and /* */ comments (outside strings) and trailing commas so json.loads can check the rest."""
    out: List[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            in_str = c != '"'
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


class VerificationPipeline:
    SECRET_PATTERNS = [
        (
            "HARDCODED_PRIVATE_KEY",
            re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
        ),
        (
            "HARDCODED_API_SECRET",
            re.compile(r"(?:api_key|secret_key|access_token)\s*[:=]\s*[\"'](?!YOUR_|REPLACE_|example|test)[A-Za-z0-9_\-]{24,}[\"']", re.IGNORECASE),
        ),
        (
            "HARDCODED_PROVIDER_TOKEN",
            re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z\-_]{30,}|sk-(?:proj-|live-|test-)?[A-Za-z0-9\-_]{24,})\b"),
        ),
    ]

    def __init__(
        self,
        workspace_dir: Optional[Path] = None,
        deadline: Optional[float] = None,
        python_root: Optional[Path] = None,
        config: Optional[Dict[str, Any]] = None,
    ):
        """`deadline` is an absolute time.monotonic() value shared by every command of this pipeline. `config`
        replaces the workspace's own .harness/config.yaml: a landing passes the base branch's, so the change under
        test cannot set the rules it is judged by."""
        self.workspace_dir = Path(workspace_dir) if workspace_dir else Path.cwd()
        self.config = config if config is not None else load_verify_config(self.workspace_dir)
        self.deadline = deadline
        self.python_root = python_root
        self.gate = False  # a run of the submit gate: results per test case, rerun_args, no stale reports
        self.self_report = True  # a configured command may report its own cases (the gate's head run only)

    def remaining(self, limit: float) -> float:
        """`limit` clipped to what is left of the shared deadline (never negative)."""
        if self.deadline is None:
            return limit
        return max(0.0, min(limit, self.deadline - time.monotonic()))

    # -- individual checks (each takes the concrete files in scope)

    def scan_secrets(self, targets: List[Path]) -> List[Dict[str, Any]]:
        violations = []
        for fpath in expand_files(targets):
            if fpath.name == "verifier.py" and fpath.parent.name in (".harness", "_harness"):
                continue  # Khoros's own verifier: its patterns would match themselves
            try:
                lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
            except Exception:
                continue
            for idx, line in enumerate(lines, 1):
                for rule_name, pattern in self.SECRET_PATTERNS:
                    if pattern.search(line):
                        violations.append(
                            {
                                "file": str(fpath),
                                "line": idx,
                                "rule": rule_name,
                                "message": "Potential hardcoded secret or private key detected.",
                                "severity": "ERROR",
                            }
                        )
        return violations

    def verify_python_syntax(self, targets: List[Path]) -> List[Dict[str, Any]]:
        violations = []
        for f in expand_files(targets):
            if f.suffix != ".py":
                continue
            try:
                compile(f.read_bytes(), str(f), "exec", dont_inherit=True)
            except SyntaxError as e:
                violations.append(
                    {
                        "file": str(f),
                        "line": e.lineno or 0,
                        "rule": "PYTHON_SYNTAX_ERROR",
                        "message": f"{e.msg}" + (f": {e.text.strip()}" if e.text else ""),
                        "severity": "ERROR",
                    }
                )
            except (ValueError, OSError) as e:
                violations.append(
                    {"file": str(f), "line": 0, "rule": "PYTHON_SYNTAX_ERROR", "message": str(e), "severity": "ERROR"}
                )
        return violations

    def verify_js_syntax(self, files: List[Path], node: str) -> List[Dict[str, Any]]:
        violations = []
        for f in files:
            budget = self.remaining(20)
            if budget <= 0:  # out of time: the rest of the files stay unchecked, not failed
                break
            rc, out, timed_out = _run_command([node, "--check", str(f)], self.workspace_dir, budget)
            if rc == 0 or timed_out:
                continue
            # .js files using ESM without "type": "module" are valid for the project's bundler
            if "Cannot use import statement" in out or "Unexpected token 'export'" in out:
                continue
            line = 0
            m = re.search(re.escape(f.name) + r":(\d+)", out)
            if m:
                line = int(m.group(1))
            msg = next((l.strip() for l in out.splitlines() if "Error" in l), out.strip()[:200])
            violations.append({"file": str(f), "line": line, "rule": "JS_SYNTAX_ERROR", "message": msg, "severity": "ERROR"})
        return violations

    def verify_config_files(self, files: List[Path]) -> Tuple[List[Dict[str, Any]], List[str]]:
        violations: List[Dict[str, Any]] = []
        skipped: List[str] = []
        yaml_mod = None
        toml_mod = None
        try:
            import yaml as yaml_mod  # type: ignore
        except ImportError:
            pass
        try:
            import tomllib as toml_mod  # type: ignore
        except ImportError:
            pass
        skipped_yaml = skipped_toml = False
        for f in files:
            suffix = f.suffix.lower()
            if suffix not in (".json", ".yaml", ".yml", ".toml"):
                continue
            try:
                if suffix == ".json":
                    text = f.read_text(encoding="utf-8-sig")
                    json.loads(_strip_jsonc(text) if _is_jsonc(f) else text)
                elif suffix == ".toml":
                    if toml_mod is None:
                        skipped_toml = True
                        continue
                    toml_mod.loads(f.read_text(encoding="utf-8"))
                else:
                    if yaml_mod is None:
                        skipped_yaml = True
                        for lnum, line in enumerate(f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                            if re.match(r"^\s*\t", line):
                                raise ValueError(f"Tab indentation is not allowed in YAML (line {lnum})")
                        continue
                    list(yaml_mod.safe_load_all(f.read_text(encoding="utf-8")))
            except Exception as e:
                violations.append(
                    {
                        "file": str(f),
                        "line": getattr(e, "lineno", 0) or 0,
                        "rule": "CONFIG_PARSE_ERROR",
                        "message": str(e).splitlines()[0][:200] if str(e) else type(e).__name__,
                        "severity": "ERROR",
                    }
                )
        if skipped_yaml:
            skipped.append("yaml-parse (skipped: PyYAML not installed)")
        if skipped_toml:
            skipped.append("toml-parse (skipped: needs Python 3.11+)")
        return violations, skipped

    # -- test / lint commands

    def _run_one_test(self, run: Dict[str, Any], limit: float) -> Dict[str, Any]:
        label = run["label"]
        start = time.time()
        if limit <= 0:
            return {"command": label, "status": "timeout", "reason": "time budget exhausted", "duration": 0.0,
                    "output_tail": "", "failing_ids": None}
        own = run.get("cases_format") if self.gate else None
        # a configured command may report its cases to a path it is given: self-reported, so the head run only
        offered = self.gate and not own and self.self_report
        cases_file = None
        cmd, env = run["cmd"], {}
        if own == "stream":  # a pipe opened before the runner starts; khoros records each case as it ends
            return self._run_streamed(run, limit, label, start)
        scratch = tempfile.mkdtemp(prefix="khoros-run-")  # the run's temp folder (writable in the sandbox)
        try:
            if own or offered:  # a fresh path outside the worktree, for this run only
                cases_file = os.path.join(scratch, "khoros-cases" + (".xml" if own == "junit" else ".json"))
                if run.get("cases_arg"):
                    cmd = [*cmd, run["cases_arg"].format(path=cases_file)]
                else:
                    env["KHOROS_CASES_OUT"] = cases_file
                    env["KHOROS_UNIT_RUNNER"] = str(UNIT_RUNNER)  # khoros's own runner, not the worktree's copy
            rc, out, timed_out = _run_command(cmd, self.workspace_dir, limit, shell=run["shell"], extra_env=env,
                                              tmp=scratch)
            return self._test_result(run, label, start, limit, own, offered, cases_file, rc, out, timed_out)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _test_result(self, run, label, start, limit, own, offered, cases_file, rc, out,
                     timed_out) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "command": label,
            "duration": round(time.time() - start, 1),
            "output_tail": _tail(out),
            "failing_ids": None,
            "counts": parse_test_counts(out),
        }
        if self.gate and own:
            cases = runner_cases(cases_file, own)
            result.update(cases=cases, stale_reports=0, output=out[-400_000:], cases_source="runner")
        elif offered and cases_file and os.path.exists(cases_file):
            # the configured command wrote $KHOROS_CASES_OUT ({"module.Class::name": PASS|FAIL|SKIP}): only cases a
            # test source declares count
            known, invented = known_cases(self.workspace_dir, runner_cases(cases_file, "json"))
            result.update(cases=known, stale_reports=0, output=out[-400_000:], invented_cases=invented,
                          cases_source="command")
        elif self.gate:
            if cases_file:
                try:
                    os.unlink(cases_file)
                except OSError:
                    pass  # reports and verbose lines: only cases the test sources declare count
            cases, stale = junit_cases(self.workspace_dir, str(self.config.get("test_report_glob") or ""), start)
            for key, status in parse_cases(out).items():
                _merge_case(cases, key, status)
            known, invented = known_cases(self.workspace_dir, cases)
            result.update(cases=known, stale_reports=stale, output=out[-400_000:], invented_cases=invented)
        if timed_out:
            result.update(status="timeout", reason=f"exceeded {round(limit)}s")
        elif (rc == 5 and "pytest" in label) or re.search(r"^Ran 0 tests", out, re.MULTILINE):
            reason = "no tests collected"
            if "unittest" in label:
                reason += " (unittest found none; pytest-style tests need pytest installed for this interpreter)"
            result.update(status="skipped", reason=reason)
        elif rc == 0:
            result["status"] = "passed"
            reused = gradle_reused(out) if "gradle" in label.lower() else None
            if reused:
                result.update(reused=True, reason=reused)
        else:
            result.update(status="failed",
                          failing_ids=parse_failing_ids(out) or junit_failing_ids(self.workspace_dir, start))
        return _refused(result, shadow_refusals(run["cmd"], rc, out))

    def _run_streamed(self, run: Dict[str, Any], limit: float, label: str, start: float) -> Dict[str, Any]:
        """khoros's unittest runner with a pipe for its records (unit_runner.py): an outcome counts only for a case
        that started, the first one per case, and nothing after "D"; a run without "D", or with a broken class,
        has cases missing and is UNTESTED; any recorded failure fails the run, whatever the exit code says."""
        import threading

        r, w = os.pipe()
        lines: List[str] = []
        reader = threading.Thread(target=lambda: lines.extend(os.fdopen(r, encoding="utf-8", errors="replace")),
                                  daemon=True)
        reader.start()
        rc, out, timed_out = _run_command(run["cmd"], self.workspace_dir, limit, shell=False,
                                          extra_env={"KHOROS_CASES_FD": str(w)}, pass_fds=(w,))
        reader.join(10)
        tampered: List[str] = []
        cases, started, broken, done = parse_stream(list(lines), tampered)
        result: Dict[str, Any] = {"command": label, "duration": round(time.time() - start, 1),
                                  "output_tail": _tail(out), "failing_ids": None, "counts": parse_test_counts(out),
                                  "cases": cases, "stale_reports": 0, "output": out[-400_000:],
                                  "cases_source": "runner", "tampered": tampered}
        if not done or broken:
            result["unreported"] = ("the test process ended without reporting every case"
                                    + (f" ({', '.join(broken[:3])})" if broken else ""))
        failing = sorted(k for k, v in cases.items() if v == "FAIL")
        if timed_out:
            result.update(status="timeout", reason=f"exceeded {round(limit)}s")
        elif failing or (rc not in (0, 5)):
            result.update(status="failed", failing_ids=failing or parse_failing_ids(out))
        elif not cases and (rc == 5 or re.search(r"^Ran 0 tests", out, re.MULTILINE)):
            result.update(status="skipped", reason="no tests collected (unittest found none)")
        else:
            result["status"] = "passed"
        return _refused(result, shadow_refusals(run["cmd"], rc, out))

    def run_tests(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Run the test command of every detected ecosystem.

        -> {status: passed|failed|timeout|skipped, command, reason, output_tail, duration, runs: [...]}
        where each run has {command, status, reason, output_tail, duration, failing_ids}.
        """
        if int(os.environ.get("KHOROS_VERIFY_DEPTH", "0") or 0) >= 1:
            return {"status": "skipped", "reason": "nested verify run (avoids recursion)", "runs": []}
        runs, reasons = detect_test_commands(self.workspace_dir, self.config, self.python_root, gate=self.gate)
        if not runs:
            return {"status": "skipped", "reason": "; ".join(reasons), "runs": []}
        if self.gate:
            clear_reports(self.workspace_dir, str(self.config.get("test_report_glob") or ""))
        limit = timeout if timeout is not None else self.config["test_timeout"]
        results = [self._run_one_test(run, self.remaining(limit)) for run in runs]
        statuses = [r["status"] for r in results]
        status = next((st for st in ("failed", "timeout", "passed") if st in statuses), "skipped")
        shown = [r for r in results if r["status"] == status] if status != "passed" else results
        extra: Dict[str, Any] = {}
        if self.gate:
            cases: Dict[str, str] = {}
            for r in results:
                for key, st in (r.get("cases") or {}).items():
                    _merge_case(cases, key, st)
            extra = {"cases": cases, "stale_reports": sum(r.get("stale_reports") or 0 for r in results),
                     "invented_cases": [k for r in results for k in r.get("invented_cases") or []],
                     "unreported": "; ".join(r["unreported"] for r in results if r.get("unreported")),
                     "tampered": [t for r in results for t in r.get("tampered") or []],
                     "self_reported": any(r.get("cases_source") == "command" for r in results),
                     "output": "\n".join(r.get("output") or "" for r in results)}
        return {
            **extra,
            "shadowed": [m for r in results for m in r.get("shadowed") or []],
            "status": status,
            "command": ", ".join(r["command"] for r in shown),
            "reason": "; ".join(f"{r['command']}: {r['reason']}" for r in results if r.get("reason")),
            "duration": round(sum(r["duration"] for r in results), 1),
            "output_tail": "\n".join(r["output_tail"] for r in shown if r["status"] in ("failed", "timeout")),
            "runs": results,
            "reused": bool(results) and all(r.get("reused") for r in results if r["status"] == "passed")
                      and status == "passed",
        }

    def run_lint_commands(self, timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        violations = []
        limit = timeout if timeout is not None else self.config["test_timeout"]
        for command in self.config["lint_commands"]:
            budget = self.remaining(limit)
            if budget <= 0:
                violations.append(
                    {"file": str(command), "line": 0, "rule": "LINT_FAILURE", "severity": "WARN",
                     "message": "not run: gate time budget exhausted"}
                )
                continue
            rc, out, timed_out = _run_command(str(command), self.workspace_dir, budget, shell=True)
            if rc != 0 or timed_out:
                violations.append(
                    {
                        "file": str(command),
                        "line": 0,
                        "rule": "LINT_FAILURE",
                        "message": ("timed out; " if timed_out else "") + _tail(out, 20),
                        "severity": "ERROR",
                    }
                )
        return violations

    def verify_test_mutations(
        self, test_files: List[Path], allow_mutation: bool = False, baseline_ref: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if allow_mutation:
            return []
        violations: List[Dict[str, Any]] = []
        rel_files = []
        for f in test_files:
            try:
                rel_files.append(str(f.relative_to(self.workspace_dir)))
            except ValueError:
                rel_files.append(str(f))

        diff_text = ""
        base = baseline_ref or "HEAD"
        try:
            cmd = ["git", *GIT_SAFE, "diff", base, "--", *rel_files]
            proc = subprocess.run(cmd, cwd=str(self.workspace_dir), capture_output=True, text=True, timeout=10)
            diff_text = proc.stdout if proc.returncode == 0 else ""
            if not diff_text and not baseline_ref:
                proc2 = subprocess.run(["git", *GIT_SAFE, "diff", "--cached", "--", *rel_files], cwd=str(self.workspace_dir), capture_output=True, text=True, timeout=10)
                proc3 = subprocess.run(["git", *GIT_SAFE, "diff", "--", *rel_files], cwd=str(self.workspace_dir), capture_output=True, text=True, timeout=10)
                diff_text = (proc2.stdout or "") + "\n" + (proc3.stdout or "")
        except (OSError, subprocess.SubprocessError):
            return []

        if not diff_text.strip():
            return []

        # tests moved between files (a split, a rename) are not deleted: count declarations across the whole diff,
        # new untracked files included (git diff does not show them)
        removed_by_file: Dict[str, List[str]] = {}
        added_total = 0
        for rel in rel_files:
            tracked = subprocess.run(["git", *GIT_SAFE, "ls-files", "--error-unmatch", "--", rel], cwd=str(self.workspace_dir),
                                     capture_output=True, text=True, timeout=10).returncode == 0
            if not tracked:
                try:
                    text = (self.workspace_dir / rel).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                added_total += sum(1 for ln in text.splitlines() if _TEST_DECL.search(ln))

        file_diffs = diff_text.split("diff --git ")
        for fdiff in file_diffs:
            if not fdiff.strip():
                continue
            lines = fdiff.splitlines()
            header = lines[0] if lines else ""
            m = re.search(r"b/(.+)$", header)
            fname = m.group(1).strip() if m else ""
            cur_line = 0
            removed_tests: List[str] = []

            for line in lines:
                if line.startswith("@@"):
                    m_chunk = re.search(r"\+(\d+)", line)
                    if m_chunk:
                        cur_line = int(m_chunk.group(1))
                    continue

                if line.startswith("+") and not line.startswith("+++"):
                    added = line[1:]
                    if re.search(
                        r"^\s*@(?:pytest\.mark\.skip|unittest\.skip|Disabled|Ignore)\b"
                        r"|\b(?:pytest\.skip|self\.skipTest|unittest\.SkipTest|xit|describe\.skip|it\.skip|test\.skip|t\.Skip)\s*\(",
                        added,
                    ):
                        violations.append({
                            "file": fname or str(self.workspace_dir),
                            "line": cur_line,
                            "rule": "TEST_MUTATION_BLOCKED",
                            "message": f"Test skip injected: '{added.strip()}' in {fname}:{cur_line}",
                            "severity": "ERROR",
                        })
                    elif re.search(r"^\s*(?:#|//)\s*(?:assert\b|expect\b|assertEquals|assertTrue|assertFalse|assert_eq!|assertThat)", added):
                        violations.append({
                            "file": fname or str(self.workspace_dir),
                            "line": cur_line,
                            "rule": "TEST_MUTATION_BLOCKED",
                            "message": f"Active assertion commented out: '{added.strip()}' in {fname}:{cur_line}",
                            "severity": "ERROR",
                        })
                    if _TEST_DECL.search(added):
                        added_total += 1
                    cur_line += 1
                elif line.startswith("-") and not line.startswith("---"):
                    if _TEST_DECL.search(line[1:]):
                        removed_tests.append(line[1:].strip())
                elif not line.startswith("-"):
                    cur_line += 1

            if removed_tests:
                removed_by_file[fname] = removed_tests

        # a renamed, rewritten or moved test removes one declaration and adds one: only a net loss is tampering
        removed_total = sum(len(v) for v in removed_by_file.values())
        surplus = removed_total - added_total
        if surplus > 0:
            where = ", ".join(f"{f} ({len(v)})" for f, v in removed_by_file.items())
            examples = "; ".join(t for v in removed_by_file.values() for t in v)[:400]
            violations.append({
                "file": next(iter(removed_by_file)) if removed_by_file else str(self.workspace_dir),
                "line": 0,
                "rule": "TEST_MUTATION_BLOCKED",
                "message": f"{surplus} test(s) deleted without replacement: {removed_total} removed in {where}, "
                           f"{added_total} added. {examples}",
                "severity": "ERROR",
            })

        return violations

    # -- orchestration

    def default_targets(self) -> List[Path]:
        return [self.workspace_dir]  # the whole repo; SKIP_DIRS keeps build output and dependencies out

    def run(
        self,
        targets: Optional[List[Path]] = None,
        run_tests: bool = False,
        changed: bool = False,
        fast: bool = False,
        test_timeout: Optional[float] = None,
        scope_label: Optional[str] = None,
        allow_test_changes: bool = False,
        test_baseline: Optional[str] = None,
        deleted: Optional[List[Path]] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        scope = "full"
        if targets:
            scope = scope_label or "targets"
            files = expand_files([Path(t) for t in targets])
        elif changed:
            changed_files = git_changed_files(self.workspace_dir)
            if changed_files is None:
                files = expand_files(self.default_targets())
            else:
                scope = "changed"
                files = [f for f in changed_files if f.suffix.lower() not in BINARY_SUFFIXES]
        else:
            files = expand_files(self.default_targets())
        if fast:
            run_tests = False

        checks_run: List[str] = []
        skipped: List[str] = []
        violations: List[Dict[str, Any]] = []
        # a link whose target leaves the worktree is not read (a worker's commit could point one at the owner's
        # files, and a check's message would carry their text back): a finding, not an error, since khoros's own
        # worktree links (local.properties) point out too
        files, outside = files_inside(self.workspace_dir, files)
        for f in outside:
            violations.append({"file": str(f), "line": 0, "rule": "link-out-of-worktree", "severity": "WARNING",
                               "message": "A link to a file outside the worktree: not read by the checks."})

        checks_run.append("secret-hygiene")
        violations.extend(self.scan_secrets(files))

        py_files = [f for f in files if f.suffix == ".py"]
        if py_files:
            checks_run.append("python-syntax")
            violations.extend(self.verify_python_syntax(py_files))
        else:
            skipped.append("python-syntax (skipped: no .py files in scope)")

        js_files = [f for f in files if f.suffix.lower() in (".js", ".mjs", ".cjs")]
        node = shutil.which("node")
        if not js_files:
            skipped.append("js-syntax (skipped: no .js files in scope)")
        elif not node:
            skipped.append("js-syntax (skipped: node not installed)")
        else:
            checks_run.append("js-syntax")
            violations.extend(self.verify_js_syntax(js_files, node))

        cfg_files = [f for f in files if f.suffix.lower() in (".json", ".yaml", ".yml", ".toml")]
        if cfg_files:
            checks_run.append("config-parse")
            cfg_violations, cfg_skips = self.verify_config_files(cfg_files)
            violations.extend(cfg_violations)
            skipped.extend(cfg_skips)
        else:
            skipped.append("config-parse (skipped: no JSON/YAML/TOML files in scope)")

        # Test Mutation / Anti-Gaming Guardrail
        allow_mutation = allow_test_changes or bool(self.config.get("allow_test_mutation", False))
        test_files = [f for f in files if is_test_file(f, self.workspace_dir)]
        # deleting a whole test file is the bluntest way to make tests pass: deleted files are in scope too
        extra = list(deleted or [])
        if scope in ("full", "changed"):
            extra += git_changed_files(self.workspace_dir, include_deleted=True) or []
        seen_tests = set(test_files)
        for cf in extra:
            if is_test_file(cf, self.workspace_dir) and cf not in seen_tests:
                test_files.append(cf)
                seen_tests.add(cf)
        if test_files:
            checks_run.append("test-tampering")
            mut_violations = self.verify_test_mutations(
                test_files, allow_mutation=allow_mutation, baseline_ref=test_baseline
            )
            violations.extend(mut_violations)
        else:
            skipped.append("test-tampering (skipped: no changed test files in scope)")

        test_result: Dict[str, Any] = {"status": "skipped", "reason": "not requested (--no-tests / --fast)"}
        if fast:
            skipped.append("lint-commands (skipped: --fast)")
        elif self.config["lint_commands"]:
            checks_run.append("lint-commands")
            violations.extend(self.run_lint_commands(test_timeout))
        else:
            skipped.append("lint-commands (skipped: no verify.lint_commands configured)")

        timed_out = False
        if run_tests:
            test_result = self.run_tests(test_timeout)
            if not test_result.get("runs"):
                skipped.append(f"unit-tests (skipped: {test_result['reason']})")
            else:
                if any(r["status"] != "skipped" for r in test_result["runs"]):
                    checks_run.append("unit-tests")
                for r in test_result["runs"]:
                    if r["status"] == "skipped":
                        skipped.append(f"unit-tests (skipped: {r['command']}: {r['reason']})")
                    elif r.get("reused"):
                        skipped.append(f"unit-tests (not re-run: `{r['command']}`: {r['reason']}; "
                                       f"add --rerun-tasks to run them)")
                    elif r["status"] == "timeout":
                        timed_out = True
                        violations.append(
                            {
                                "file": r["command"],
                                "line": 0,
                                "rule": "TEST_TIMEOUT",
                                "message": f"{r['command']} {r['reason']}",
                                "severity": "ERROR",
                            }
                        )
                    elif r["status"] == "failed":
                        violations.append(
                            {
                                "file": r["command"],
                                "line": 0,
                                "rule": "UNIT_TEST_FAILURE",
                                "message": f"`{r['command']}` failed",
                                "severity": "ERROR",
                            }
                        )
        else:
            skipped.append(f"unit-tests (skipped: {test_result['reason']})")

        for v in violations:
            v.setdefault("fix", FIX_HINTS.get(v.get("rule"), ""))

        passed = not any(v.get("severity", "ERROR") == "ERROR" for v in violations)
        report = {
            "scope": scope,
            "passed": passed,
            "checks_run": checks_run,
            "skipped": skipped,
            "violation_count": len(violations),
            "violations": violations,
            "tests": test_result,
            "timed_out": timed_out,
        }
        return passed, report


def format_report(report: Dict[str, Any], tail_lines: int = TAIL_LINES) -> str:
    """Concise, actionable human text for a verify report."""
    out: List[str] = []
    checks = ", ".join(report["checks_run"]) or "none"
    if report["passed"]:
        out.append(f"✓ Verification passed [scope: {report.get('scope', 'full')} | checks: {checks}]")
    else:
        out.append(f"✗ Verification failed: {report['violation_count']} issue(s) [scope: {report.get('scope', 'full')} | checks: {checks}]")
    for v in report["violations"]:
        loc = f"{v.get('file', '?')}:{v['line']}" if v.get("line") else str(v.get("file", "?"))
        out.append(f"  {loc} [{v.get('severity', 'ERROR')}] {v.get('rule')}: {v.get('message')}")
        if v.get("fix"):
            out.append(f"    How to fix: {v['fix']}")
    tests = report.get("tests") or {}
    runs = [r for r in tests.get("runs") or [] if r.get("status") in ("failed", "timeout") and r.get("output_tail")]
    if not runs and tests.get("status") in ("failed", "timeout") and tests.get("output_tail"):
        runs = [{"command": tests.get("command"), "output_tail": tests["output_tail"]}]
    for r in runs:
        out.append(f"  Last output of `{r.get('command')}` (tail):")
        out.extend("    " + l for l in r["output_tail"].splitlines()[-max(tail_lines // len(runs), 10):])
    out.extend(f"  {s}" for s in report.get("skipped", []))
    return "\n".join(out)


if __name__ == "__main__":
    pipeline = VerificationPipeline()
    ok, result = pipeline.run(run_tests=True)
    print(json.dumps(result, indent=2))
    sys.exit(0 if ok else 1)
