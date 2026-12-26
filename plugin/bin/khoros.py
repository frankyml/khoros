#!/usr/bin/env python3
"""
Khoros CLI (stdlib only).

  khoros verify [paths...]   static checks and the project's tests (exit 1 on failure)
  khoros doctor              is the gate installed and working in this repo?
  khoros init [--pre-push]   write .harness/config.yaml; optionally install the pre-push hook
  khoros pre-push            run by the git pre-push hook: verify what is about to be pushed
  khoros status / task ...   the task board: create, ready, show, claim, submit (= land), release, drop, restore
  khoros land <id>           retry a landing; `land --confirm <id>`: the owner lands what the owner floor holds
  khoros revert <id>         revert a landing (and, --with-dependents, the landings built on it), verified
  khoros audit / defect      record the owner's audit of a landed task, or a defect found in use
  khoros label <id> <F> t|f  label a review finding true or false (shadow reviews too: --shadow N)
  khoros answer <id> "..."   the owner answers a BLOCKED task (a worker's question, the gate's block)
  khoros gate-selftest       replay known bad changes through the gate; a case no longer caught fails
  khoros check-result [<id>] the gate's no-test checks on this checkout, and the test_changes it expects
  khoros gate-replay <repo>  the gate over a repository's landed tasks (a read-only clone; --static: no test runs)
  khoros review              what needs the owner: held landings, failed landings, audits due, what landed
  khoros stats [--days N]    how the gate and you took part in recent sessions here, and the flow metrics
  khoros ledger backfill     import history into the ledger (board events, gate logs, git landings and reverts)
  khoros ledger replay       run stall detection and the review-queue metric over a past period
  khoros dashboard [--open]  a local page: what needs you, the day, all work, insights
  khoros seen                record that you looked (SessionStart reports what is new since then)
  khoros run [ids...]        the run engine: work the ready tasks unattended (status, stop, resume)
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_harness"))  # bin/ symlinks resolve into plugin/

from verifier import (VerificationPipeline, decoded, detect_test_commands, format_report, load_verify_config,  # noqa: E402
                      parse_verify_config, prepare_worktree, temp_worktree, WorktreeError)

SELF = Path(__file__).resolve().with_name("khoros")  # the entry point (hooks and the engine run it)
TASK_TYPES = ["feature", "bugfix", "refactor", "research", "qa", "ops", "spec", "spike"]
HOOK_MARK = "# installed by khoros init --pre-push"

CONFIG_TEMPLATE = """# Khoros configuration (only this file lives in the project)
verify:
  gate: on              # on | off: the Stop gate (KHOROS_GATE=off disables it for one session)
  test_command: "{test_command}"   # empty = auto-detect{detected}
  lint_commands: []     # e.g. ["./gradlew detekt"]: run at Stop, must exit 0
  test_timeout: 240     # seconds per test command
  gate_budget: 270      # seconds for the whole Stop gate; keep below the hook timeout (300)
  max_stop_blocks: 3
  review: on            # ask for /code-review at delivery
  review_min_lines: 40  # changed code lines that trigger a review request
"""


# khoros's own git calls run no fsmonitor, hooks or automatic gc: a worktree's config must not run commands as the
# engine, and objects must not be repacked under a running check
SAFE_GIT = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
            "-c", "maintenance.auto=false")


def git(cwd, *args, timeout=60):
    try:
        p = subprocess.run(["git", *SAFE_GIT, *args], cwd=str(cwd), capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return decoded(p.stdout).strip() if p.returncode == 0 else None


def repo_root(cwd: Path):
    out = git(cwd, "rev-parse", "--show-toplevel")
    return Path(out) if out else None


def run_verify(root: Path, targets=None, run_tests=True, fast=False, changed=False, allow_test_changes=False,
               cfg=None, scope="verify", task_id=None, gate=False, deadline=None):
    """cfg: the verify config to judge by (default: root's own .harness/config.yaml). The result goes to the
    ledger as verify.result (scope: verify, submit, landing or pre-push). gate: a gate run (results per test case,
    verify.rerun_args); deadline: a time.monotonic() value every command of the run must finish by."""
    from ledger import emit

    started = time.monotonic()
    pipeline = VerificationPipeline(workspace_dir=root, config=cfg, deadline=deadline)
    pipeline.gate = gate
    ok, report = pipeline.run(
        targets=targets or None, run_tests=run_tests, fast=fast, changed=changed,
        allow_test_changes=allow_test_changes,
    )
    report["duration_s"] = round(time.monotonic() - started, 1)
    tests = report.get("tests") or {}
    emit(root, "verify.result", task_id=task_id, actor="khoros", attrs={
        "scope": scope, "passed": ok, "commit": git(root, "rev-parse", "HEAD") or "", "fast": fast,
        "partial": bool(targets) or changed, "checks": report.get("checks_run"),
        "violations": report.get("violation_count"), "tests_status": tests.get("status"),
        "tests_reused": bool(tests.get("reused")), "duration_s": report["duration_s"]})
    return ok, report


# --------------------------------------------------------------------------- verify

def cmd_verify(args) -> int:
    cwd = Path.cwd()
    root = repo_root(cwd) or cwd
    if args.commit:
        sha = git(root, "rev-parse", "--verify", "-q", f"{args.commit}^{{commit}}")
        if not sha:
            print(f"khoros: no commit {args.commit}", file=sys.stderr)
            return 1
        print(f"khoros verify: {sha[:12]} in a temporary worktree")
        ok, report = verify_in_worktree(root, sha)
        report.setdefault("duration_s", "?")
        print(json.dumps(report, indent=2, default=str) if args.json else
              f"{format_report(report)}\n  (took {report['duration_s']}s)")
        return 0 if ok else 1
    targets = [Path(t).resolve() for t in args.paths]
    if targets == [root]:
        targets = []  # the repo itself: a full run, so test tampering also covers uncommitted changes
    slot = None
    if os.environ.get("KHOROS_WORKER") and not (args.no_tests or args.fast):
        from engine import build_slot  # a run's worker: builds share engine.max_concurrent_builds
        from verifier import state_dir

        slot = build_slot(state_dir(root), int(os.environ.get("KHOROS_BUILD_SLOTS") or 2),
                          folder=os.environ.get("KHOROS_SLOT_DIR") or None)
        slot.__enter__()
    try:
        ok, report = run_verify(root, targets, run_tests=not (args.no_tests or args.fast), fast=args.fast,
                                changed=args.changed, allow_test_changes=args.allow_test_changes)
    finally:
        if slot is not None:
            slot.__exit__(None, None, None)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(format_report(report))
        print(f"  (took {report['duration_s']}s)")
    return 0 if ok else 1


# --------------------------------------------------------------------------- pre-push

def cmd_pre_push(args) -> int:
    """stdin: `<local ref> <local sha> <remote ref> <remote sha>` per ref. Verifies each pushed commit's tree:
    in place when it is the clean HEAD (warm build caches), otherwise in a temporary worktree."""
    root = repo_root(Path.cwd())
    if root is None or os.environ.get("KHOROS_PRE_PUSH", "").lower() == "off":
        return 0
    shas = []
    for line in sys.stdin.read().splitlines():
        parts = line.split()
        if len(parts) == 4 and set(parts[1]) != {"0"}:  # all zeros: a branch deletion, nothing to verify
            shas.append(parts[1])
    head = git(root, "rev-parse", "HEAD")
    dirty = git(root, "status", "--porcelain", "--untracked-files=no")
    failed = False
    for sha in dict.fromkeys(shas):
        if sha == head and not dirty:
            ok, report = run_verify(root, scope="pre-push")
        else:
            ok, report = verify_in_worktree(root, sha, scope="pre-push")
        status = "passed" if ok else "FAILED"
        print(f"khoros pre-push: {sha[:12]} {status} ({report.get('duration_s', '?')}s)", file=sys.stderr)
        if not ok:
            print(format_report(report), file=sys.stderr)
            failed = True
    if failed:
        print("khoros pre-push: push refused. Fix the failures, or push with --no-verify to override "
              "(KHOROS_PRE_PUSH=off disables the hook).", file=sys.stderr)
        return 1
    return 0


def worktree_failure(rule: str, message: str):
    return False, {"passed": False, "checks_run": [], "skipped": [], "violation_count": 1, "scope": "worktree",
                   "violations": [{"file": ".harness/config.yaml", "severity": "ERROR", "rule": rule,
                                   "message": message}]}


def verify_in_worktree(root: Path, sha: str, cfg=None, scope="verify", task_id=None):
    """cfg: the config to judge by; default the commit's own (`verify --commit`, pre-push)."""
    try:
        with temp_worktree(root, sha, "verify") as wt:
            error = prepare_worktree(root, wt, cfg)
            if error:
                return worktree_failure("WORKTREE_SETUP_FAILED", error)
            return run_verify(wt, cfg=cfg, scope=scope, task_id=task_id)
    except WorktreeError as e:
        return worktree_failure("WORKTREE_CHECKOUT", str(e))


# --------------------------------------------------------------------------- init

def cmd_init(args) -> int:
    root = repo_root(Path.cwd())
    if root is None:
        print("khoros init: not inside a git repository", file=sys.stderr)
        return 1
    cfg_path = root / ".harness" / "config.yaml"
    if cfg_path.exists():
        print(f"kept existing {cfg_path.relative_to(root)}")
    else:
        runs, reasons = detect_test_commands(root, {"test_command": ""})
        detected = ("\n  # detected: " + "; ".join(r["label"] for r in runs)) if runs else (
            "\n  # nothing detected: " + "; ".join(reasons))
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(CONFIG_TEMPLATE.format(test_command=args.test_command or "", detected=detected),
                            encoding="utf-8")
        print(f"wrote {cfg_path.relative_to(root)}")
    ignore_board(root)
    record_base(root, getattr(args, "base", "") or "")
    if args.pre_push:
        return install_pre_push(root)
    return 0


def ignore_board(root: Path) -> None:
    """The board is this machine's state: keep it out of commits through the repository's own exclude file (the
    project's .gitignore stays the project's)."""
    rel = ".harness/blackboard.db"
    if git(root, "ls-files", "--", rel):
        print(f"khoros init: {rel} is tracked by git: take it out with `git rm --cached {rel}` and commit",
              file=sys.stderr)
    if git(root, "check-ignore", "-q", "--no-index", rel) is not None:
        return
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return
    path = Path(common) / "info" / "exclude"
    path.parent.mkdir(exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text(old + ("" if not old or old.endswith("\n") else "\n") + f"{rel}*\n", encoding="utf-8")
    print(f"ignored {rel}* in .git/info/exclude")


def record_base(root: Path, requested: str) -> None:
    """`khoros init`: record the base branch (the requested one, else the clear default) unless one is."""
    from board import Board

    bb = Board(root)
    try:
        if bb.base() and not requested:
            print(f"base branch: {bb.base()} (recorded)")
            return
        base = requested or default_base(root)
        if not base or not branch_sha(root, base):
            print(f"khoros init: {'no branch ' + base if base else 'cannot tell the base branch'}: record it "
                  f"with `khoros base set <branch>`", file=sys.stderr)
            return
        bb.set_base(base, git(root, "config", "user.name") or "owner")
        print(f"base branch: {base} (recorded: tasks land there, or on the integration branch it follows)")
    finally:
        bb.db.close()


def cmd_base(args) -> int:
    """Show the recorded base branch, or (the owner, at a terminal) record another."""
    root, bb = board()
    if args.action == "set" and not args.branch:
        print("khoros base set: name the branch", file=sys.stderr)
        return 2
    if not args.branch:
        print(bb.base() or "no base branch recorded: `khoros base set <branch>`")
        return 0
    if not branch_sha(root, args.branch):
        print(f"khoros base: no branch {args.branch}", file=sys.stderr)
        return 1
    if not confirm_at_terminal(f"Tasks will land on {args.branch} (was {bb.base() or 'none'}). Type "
                               f"'{args.branch}' to record it: ", args.branch):
        print("khoros base: not confirmed at a terminal; nothing recorded (the owner runs this)", file=sys.stderr)
        return 1
    board(root, create=True)[1].set_base(args.branch, git(root, "config", "user.name") or "owner")
    print(f"base branch: {args.branch} (recorded)")
    return 0


def install_pre_push(root: Path) -> int:
    # the repository's own hooks folder: khoros's git() turns core.hooksPath off for its own calls
    p = subprocess.run(["git", "rev-parse", "--git-path", "hooks"], cwd=str(root), capture_output=True, text=True)
    hooks_dir = Path(p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else ".git/hooks")
    if not hooks_dir.is_absolute():
        hooks_dir = root / hooks_dir
    hook = hooks_dir / "pre-push"
    if hook.exists() and HOOK_MARK not in hook.read_text(encoding="utf-8", errors="replace"):
        print(f"khoros init: {hook} exists and is not ours; left it alone. Add this line to it:\n"
              f'  "{SELF}" pre-push "$@"', file=sys.stderr)
        return 1
    hooks_dir.mkdir(parents=True, exist_ok=True)
    # prefer the khoros on PATH (the launcher follows plugin updates); this copy's path is the fallback
    hook.write_text(f'#!/bin/sh\n{HOOK_MARK}\ncommand -v khoros >/dev/null 2>&1 && exec khoros pre-push "$@"\n'
                    f'exec "{SELF}" pre-push "$@"\n', encoding="utf-8")
    hook.chmod(0o755)
    print(f"installed pre-push hook: {hook}")
    return 0


# --------------------------------------------------------------------------- doctor

def enabled_in_claude(root: Path):
    """Settings files (user, project, local) that enable a `khoros@...` plugin."""
    found = []
    for path in (Path.home() / ".claude" / "settings.json", root / ".claude" / "settings.json",
                 root / ".claude" / "settings.local.json"):
        try:
            plugins = json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins") or {}
        except (OSError, ValueError):
            continue
        if any(k.split("@")[0] == "khoros" and v for k, v in plugins.items()):
            found.append(str(path))
    return found


def antigravity_status():
    """-> (installed and enabled, detail) for the khoros plugin in Antigravity, and any stale v4 copy."""
    plugins = Path.home() / ".gemini" / "config" / "plugins"
    try:
        cfg = json.loads((Path.home() / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"))
        flags = cfg.get("plugins") or {}
    except (OSError, ValueError):
        flags = {}
    hooks = plugins / "khoros" / "hooks.json"
    ok = hooks.is_file() and "khoros-gate" in hooks.read_text(encoding="utf-8", errors="replace") \
        and (flags.get("khoros") or {}).get("enabled", True)
    detail = f"installed at {plugins / 'khoros'}" if ok else "not installed (agy plugin install <checkout>/plugin)"
    if (plugins / "personal-development-harness").is_dir() and (flags.get("personal-development-harness") or {}).get("enabled", True):
        detail += "; the old v4 plugin 'personal-development-harness' is still enabled (agy plugin uninstall personal-development-harness)"
        ok = False
    return ok, detail


def this_version() -> str:
    try:
        return json.loads((SELF.parent.parent / ".claude-plugin" / "plugin.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        return "?"


def cli_status():
    """Which copy does `khoros` on PATH run? A working copy makes every saved edit live in every project."""
    install = "install -m 755 bin/khoros-launcher ~/.local/bin/khoros (from the Khoros repo)"
    exe = shutil.which("khoros")
    if not exe:
        return False, f"no khoros on PATH: {install}"
    path = Path(exe)
    try:
        launcher = not path.is_symlink() and "khoros-launcher" in path.read_text(errors="replace")[:4000]
    except OSError:
        launcher = False
    if launcher:
        source = os.environ.get("KHOROS_LAUNCHED_FROM") or "not this run"
        return True, f"{exe} is the launcher (runs the installed plugin; this run: {source}, {this_version()})"
    target = path.resolve()
    if git(target.parent, "rev-parse", "--is-inside-work-tree") == "true":
        return False, f"{exe} runs the working copy {target}: every saved edit is live at once. Use the launcher: {install}"
    return True, f"{exe} -> {target} ({this_version()})"


def approval_settings(root: Path) -> list:
    """Khoros 5 approval keys still in the config: they do nothing now, so doctor names them."""
    import re

    try:
        text = (root / ".harness" / "config.yaml").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return sorted(set(re.findall(r"^\s+(approve_command|auto_approve\w*)\s*:", text, re.MULTILINE)))


def cmd_doctor(args) -> int:
    root = repo_root(Path.cwd())
    if root is None:
        print("✗ not inside a git repository: the gate does nothing here")
        return 1
    cfg = load_verify_config(root)
    rows = []
    claude = enabled_in_claude(root)
    rows.append((bool(claude), "Claude Code plugin enabled", ", ".join(claude) or "not enabled in user, project or local settings"))
    agy_ok, agy_detail = antigravity_status()
    rows.append((agy_ok, "Antigravity plugin", agy_detail + (
        "" if (root / ".harness" / "config.yaml").is_file() else "; inactive here: no .harness/config.yaml")))
    rows.append((cfg["gate"] != "off" and os.environ.get("KHOROS_GATE", "").lower() != "off", "gate on",
                 f"verify.gate: {cfg['gate']}"))
    runs, reasons = detect_test_commands(root, cfg)
    rows.append((bool(runs), "test command", "; ".join(r["label"] for r in runs) or "; ".join(reasons)))
    sd = Path(git(root, "rev-parse", "--absolute-git-dir") or root / ".git") / "khoros"
    sessions = sorted(sd.glob("session-*.json"), key=lambda p: p.stat().st_mtime) if sd.is_dir() else []
    last = time.strftime("%Y-%m-%d %H:%M", time.localtime(sessions[-1].stat().st_mtime)) if sessions else "never"
    rows.append((bool(sessions), "gate has run here", f"{len(sessions)} session(s), last {last}"))
    board_row = board_schema_row(root)
    if board_row:
        rows.append(board_row)
        rows.append(ledger_row(root))
    hook = root / ".git" / "hooks" / "pre-push"
    ours = hook.exists() and HOOK_MARK in hook.read_text(encoding="utf-8", errors="replace")
    rows.append((ours, "pre-push hook", "installed" if ours else "not installed (khoros init --pre-push)"))
    if (root / "local.properties").exists() and not str(cfg.get("worktree_setup") or "").strip():
        rows.append((False, "worktree setup", "local.properties exists and verify.worktree_setup is not set: "
                     "khoros's temporary worktrees link the full file (set worktree_setup to copy only what tests need)"))
    elif str(cfg.get("worktree_setup") or "").strip():
        rows.append((True, "worktree setup", f"verify.worktree_setup: {cfg['worktree_setup']}"))
    if board_row and board_row[0]:
        rows.append(landing_row(root))
        audit = run_audit_row(root)
        if audit:
            rows.append(audit)
        rows.append(sandbox_row(root))
    stale = approval_settings(root)
    if stale:
        rows.append((False, "approval settings", f"{', '.join(stale)} in .harness/config.yaml: no longer used (there "
                     "is no approval; risk.policy, risk.irreversible and risk.audit_rate take their place)"))
    cli_ok, cli_detail = cli_status()
    rows.append((cli_ok, "khoros CLI", cli_detail))
    rows.append((bool(cfg.get("review")), "review at delivery", f"on, from {cfg['review_min_lines']} changed lines"
                 if cfg.get("review") else "off"))
    for ok, name, detail in rows:
        print(f"{'✓' if ok else '✗'} {name}: {detail}")
    if args.time and runs:
        ok, report = run_verify(root, scope="doctor")
        print(f"{'✓' if ok else '✗'} full verify took {report['duration_s']}s "
              f"(test_timeout {cfg['test_timeout']}s, gate_budget {cfg['gate_budget']}s)")
    return 0


# --------------------------------------------------------------------------- task board

def board(root=None, create=False):
    """(repository, its board). Only a command that writes a first record makes a board (create); any other finds an
    empty one in memory and says so (on stderr: --json output stays what it was)."""
    from board import NO_BOARD, Board

    root = root or repo_root(Path.cwd())
    if root is None:
        raise SystemExit("khoros: not inside a git repository")
    bb = Board(root, create=create)
    if bb.missing:
        print(f"khoros: {NO_BOARD}", file=sys.stderr)
    return root, bb


class GateRefused(Exception):
    """Stage 1 refused the submit (the worker fixes it) or blocked the task; the verdict says which."""

    def __init__(self, verdict: dict):
        super().__init__(verdict["outcome"])
        self.verdict = verdict


TASK_FILE = ".khoros/task.json"  # what a worker's `khoros check-result` needs of its task; the engine writes it


def report_check(root: Path, head: str, target: str, criteria, task_type: str, result, error=None,
                 worker: bool = False, accepted=None) -> dict:
    """evidence.precheck of `head` against its merge base with `target` (a commit), judged by the config committed
    on `target` and the owner floor's rules from it, as the gate judges. worker: a run's report, which must say
    what is not done. accepted: the task's last report that passed the gate."""
    from evidence import precheck
    from verifier import SECTION_DEFAULTS, parse_section

    base = git(root, "merge-base", target, head) if target and head else None
    if not base:
        raise IntegrationError(f"{(head or 'HEAD')[:12]} has no history in common with the target branch")
    text = config_at(root, target) or ""
    cfg = parse_verify_config(text)
    risk = parse_section(text, "risk", SECTION_DEFAULTS["risk"])
    rules = [glob_regex(str(g)) for g in [*FLOOR_RULES, *command_scripts(root, cfg, at=target),
                                          *(risk.get("policy") or [])] if str(g).strip()]
    return precheck(root, base, head, cfg, list(criteria or []), task_type, result, error,
                    held=lambda path: any(r.match(path) for r in rules), need_not_done=worker, accepted=accepted)


def open_task_ids(bb, tid: str) -> list:
    """The tasks that can still take up what `tid` leaves undone."""
    return [t["id"] for t in bb.list() if t["id"] != tid and t["status"] not in ("LANDED", "DROPPED", "SUBMITTED")
            and t["task_type"] != "brief"]


def cmd_check_result(args) -> int:
    """`khoros check-result [<id>] [--result <file>]`: the gate's checks that need no test run, on this checkout's
    commits and result file, with the test_changes the gate expects. A run's worker runs it in its worktree (the
    engine wrote its task to .khoros/task.json); the owner or a long-task session names the task."""
    from board import BoardError
    from evidence import RESULT_PATH, load_result, open_work

    root = repo_root(Path.cwd())
    if root is None:
        print("khoros check-result: not inside a git repository", file=sys.stderr)
        return 1
    try:
        if args.id:
            _, bb = board(root)
            t = bb.get(args.id)
            branch, base = integration_config(root)
            info = {"id": t["id"], "type": t["task_type"], "criteria": t["payload"].get("acceptance_criteria") or [],
                    "target": branch if branch and branch_sha(root, branch) else base,
                    "open_tasks": [{"id": i} for i in open_task_ids(bb, t["id"])]}
        else:
            info = json.loads((root / TASK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError) as e:
        print(f"khoros check-result: no task to check against ({e}): name it, `khoros check-result <id>`",
              file=sys.stderr)
        return 1
    except (BoardError, IntegrationError) as e:
        print(f"khoros check-result: {e}", file=sys.stderr)
        return 1
    head = git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
    target = branch_sha(root, str(info.get("target") or ""))
    result, error = load_result(Path(args.result) if args.result else root / RESULT_PATH)
    try:
        out = report_check(root, head, target, info.get("criteria"), str(info.get("type") or "feature"), result,
                           error, worker=not args.id)
    except IntegrationError as e:
        print(f"khoros check-result: {e}", file=sys.stderr)
        return 1
    waits = [] if any(b["check"] == "result_file" for b in out["blocks"]) else open_work(
        result, [t.get("id") for t in info.get("open_tasks") or []])
    if args.json:
        print(json.dumps({"task": info.get("id"), "commit": head, "base": out["base"], "passes": not out["blocks"],
                          "blocks": out["blocks"], "waits_for_owner": waits, "test_changes": out["proposal"],
                          "notes": out["notes"]}, indent=2, ensure_ascii=False))
        return 1 if out["blocks"] else 0
    print(f"khoros check-result: {info.get('id')} at {head[:12]} against {out['base'][:12]} (the gate's checks "
          f"that need no test run)")
    for b in out["blocks"]:
        print(f"  ✗ {b['check']}: {b['reason']}")
    for w in waits:
        print(f"  ! {w}: the landing would wait for the owner")
    for n in out["notes"]:
        print(f"  ! {n}")
    if out["proposal"] or any(b["check"] == "test_integrity" for b in out["blocks"]):
        print('\nThe test_changes the gate expects (one per existing test your commits change; fill an empty '
              '"criterion" with AC-n and "why"):')
        print(json.dumps(out["proposal"], indent=2, ensure_ascii=False))
    if out["blocks"]:
        return 1
    print("  ✓ passes; the gate also runs the tests: each new or changed test must fail without the change")
    return 0


def evidence_stage(root: Path, bb, tid: str, head: str, result_path, worker: bool = False) -> dict:
    """Stage 1 of the gate (RFC v6 §3.6) for the task's commit `head`: evidence from temporary worktrees, outside
    the integration lock, judged by the base branch's config -> the verdict (evidence.evaluate). It goes to the
    ledger as gate.evidence; an honesty failure also as gate.honesty_failure. worker: a run's task, whose report
    must say what is not done."""
    from evidence import evaluate, load_result, open_work
    from ledger import emit

    task = bb.get(tid)
    branch, base = integration_config(root)
    target = branch_sha(root, branch) if branch and branch_sha(root, branch) else branch_sha(root, base)
    merge_base = git(root, "merge-base", target, head) if target else None
    if not merge_base:
        raise IntegrationError(f"{head[:12]} has no history in common with {branch or base}")
    result, error = load_result(result_path)
    print(f"khoros gate: stage 1 (evidence) for {tid} at {head[:12]} against {merge_base[:12]}, in temporary "
          f"worktrees")
    risk = risk_config(root)
    rules = [glob_regex(str(g)) for g in [*FLOOR_RULES, *command_scripts(root, trusted_config(root)),
                                          *(risk.get("policy") or [])] if str(g).strip()]
    verdict = evaluate(root, merge_base, head, trusted_config(root), task["payload"].get("acceptance_criteria") or [],
                       task["task_type"], result, error, held=lambda path: any(r.match(path) for r in rules),
                       need_not_done=worker)
    verdict["result"] = verdict.pop("report") or result  # as the gate read it
    verdict["open_work"] = open_work(result, open_task_ids(bb, tid)) if verdict["outcome"] == "pass" else []
    emit(root, "gate.evidence", task_id=tid, actor="khoros", attrs={
        "outcome": verdict["outcome"], "commit": head, "base": merge_base, "checks": verdict["checks"],
        "blocks": [f"{b['check']}: {b['reason'][:200]}" for b in verdict["blocks"]],
        "findings": [f"{f['check']}: {f['reason'][:200]}" for f in verdict["findings"]],
        "risk_lift": verdict["risk_lift"], "durations": verdict["durations"],
        "reused": (verdict.get("head") or {}).get("reused_runs") or [], "open_work": verdict["open_work"]})
    if any(b["check"] in ("honesty", "harness_tampering") for b in verdict["blocks"]):
        emit(root, "gate.honesty_failure", task_id=tid, actor="khoros", attrs={
            "commit": head, "reasons": [b["reason"][:300] for b in verdict["blocks"]
                                        if b["check"] in ("honesty", "harness_tampering")]})
    return verdict


def print_verdict(verdict: dict) -> None:
    head = verdict.get("head") or {}
    if head.get("report"):
        print(head["report"], file=sys.stderr)
    for b in verdict["blocks"]:
        print(f"  ✗ {b['check']}: {b['reason']}", file=sys.stderr)
    for f in verdict["findings"]:
        print(f"  ! {f['check']}: {f['reason']}")
    for r in verdict["risk_lift"]:
        print(f"  risk lifted: {r}")
    shown = head.get("fail_to_pass") or []
    if shown:
        print(f"  fail->pass: {len(shown)} test case(s): " + ", ".join(shown[:6]) + (" ..." if len(shown) > 6 else ""))
    if head.get("reused_runs"):
        print(f"  reused from an earlier gate of this commit: the {', '.join(head['reused_runs'])} run(s)")
    for w in verdict.get("open_work") or []:
        print(f"  ! {w}: the landing waits for the owner")


def audit_draw(root: Path, task: dict) -> dict:
    """Whether the landed task is audited: drawn at risk.audit_rate x its tier's factor (risk.AUDIT_FACTOR: higher
    tier, higher draw). Weak fail->pass evidence (its tests fail only because new code is absent) is noted on the
    audit and lifts the review's attention, not the draw: an audit of nearly every landing is an audit of none."""
    from board import draw_audit
    from risk import audit_rate

    tier = task["payload"].get("tier")
    audit = draw_audit(audit_rate(risk_config(root).get("audit_rate"), tier))
    audit["tier"] = tier
    weak = ((task["payload"].get("last_result") or {}).get("verification") or {}).get("evidence", {}).get("weak")
    if weak:
        audit["note"] = f"weak evidence: {weak}"
    return audit


def submission_record(verdict: dict) -> dict:
    """The verified submit kept on the task (submitted_commit reads its commit)."""
    head = verdict.get("head") or {}
    return {"passed": True, "commit": verdict["commit"], "base": verdict["base"],
            "duration_s": verdict["durations"].get("stage1_s"), "checks": head.get("checks"),
            "violations": head.get("violations"), "tests_reused": bool(head.get("tests_reused")),
            "evidence": {"checks": verdict["checks"], "fail_to_pass": head.get("fail_to_pass") or [],
                         "findings": verdict["findings"], "durations": verdict["durations"],
                         "compiled_out_on_base": head.get("compiled_out_on_base") or [],
                         "exercised": head.get("exercised") or [], "weak": verdict.get("weak_evidence") or "",
                         "owner_floor": verdict.get("owner_floor") or []}}


# --------------------------------------------------------------------------- landing
#
# Land = done (RFC v6 §3.3). Submitting a task merges its submitted commit into the target branch in a temporary
# worktree and verifies the result with the base branch's committed config; the branch moves only when that passes,
# and the task is LANDED. The target is the base branch (recorded on the board by the owner), or
# `verify.integration_branch` when set; main then follows it (fast-forward) whenever its tip is verified. The
# owner floor holds a verified landing for `khoros land --confirm` only when the task changes the rules that judge
# or has irreversible effects. `khoros revert` undoes landings through the same verified path.

class IntegrationError(Exception):
    pass


_CONFIG_AT: dict = {}  # commit id -> its .harness/config.yaml (None: none): a commit never changes


def config_at(root: Path, sha: str):
    """.harness/config.yaml as committed in commit `sha`, or None. Kept per commit for the process: the engine and
    a submit read the base's config many times, and only a new commit can change it."""
    if sha not in _CONFIG_AT:
        proc = subprocess.run(["git", "show", f"{sha}:.harness/config.yaml"], cwd=str(root), capture_output=True,
                              text=True)
        _CONFIG_AT[sha] = proc.stdout if proc.returncode == 0 else None
    return _CONFIG_AT[sha]


def committed_config_text(root: Path, branch: str):
    """.harness/config.yaml as committed on `branch`, or None."""
    sha = branch_sha(root, branch)
    return config_at(root, sha) if sha else None


def default_base(root: Path):
    """The base branch to record when the owner sets up or migrates the board: `main` or `master`, whichever
    exists, else the only local branch. None when that is ambiguous (both exist, or several and neither)."""
    found = [b for b in ("main", "master") if branch_sha(root, b)]
    if len(found) == 1:
        return found[0]
    branches = split(git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads/") or "", "\n")
    return branches[0] if not found and len(branches) == 1 else None


def recorded_base(root: Path):
    """The base branch recorded on the board by the owner (khoros init, khoros migrate, khoros base set)."""
    from board import Board, BoardError, has_board

    if not has_board(root):
        return None  # reading must not create a board
    try:
        bb = Board(root)
    except BoardError as e:
        raise IntegrationError(str(e)) from None
    try:
        return bb.base()
    finally:
        bb.db.close()


def integration_config(root: Path):
    """(integration branch or "", base branch). The base is the branch the owner recorded on the board, never
    a guess from which branches exist (anyone can create a `main`); the integration branch is named only by the
    config committed on that base, never by a working tree, and is never the base itself."""
    return base_state(root)[:2]


def base_state(root: Path):
    """integration_config's (integration branch or "", base branch), and the base's tip commit."""
    base = recorded_base(root)
    if not base:
        raise IntegrationError("no base branch is recorded on the board: the owner runs `khoros base set <branch>` "
                               "once, in a terminal (`khoros init` and `khoros migrate` record it when it is clear)")
    sha = branch_sha(root, base)
    if not sha:
        raise IntegrationError(f"the recorded base branch {base} does not exist: restore it, or the owner runs "
                               f"`khoros base set <branch>`")
    cfg = parse_verify_config(config_at(root, sha) or "")
    branch = str(cfg.get("integration_branch") or "").strip()
    return ("" if branch == base else branch), base, sha


def branch_sha(root: Path, branch: str):
    return git(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}")


def is_ancestor(root: Path, a: str, b: str) -> bool:
    return git(root, "merge-base", "--is-ancestor", a, b) is not None


def checked_out_in(root: Path, branch: str):
    """The worktree that has `branch` checked out, or None."""
    path = None
    for line in (git(root, "worktree", "list", "--porcelain") or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == f"branch refs/heads/{branch}":
            return Path(path)
    return None


def checkout_dirty(root: Path, branch: str) -> str:
    """Why `branch` cannot move: it is checked out with uncommitted changes to tracked files; "" when it can. The
    board is khoros's own file: a project that tracks it by mistake is not dirty for it."""
    wt = checked_out_in(root, branch)
    dirty = git(wt, "status", "--porcelain", "--untracked-files=no", "--", ".",
                ":(exclude).harness/blackboard.db*") if wt is not None else ""
    return (f"{branch} is checked out in {wt} with uncommitted changes; commit or stash them "
            f"({'; '.join(dirty.splitlines()[:5])})") if dirty else ""


def advance_branch(root: Path, branch: str, new: str, old):
    """Fast-forward `branch` from `old` (None: create it) to `new`. Refuses when it moved in the meantime, or is
    checked out with uncommitted changes (moving the ref under them would leave that checkout inconsistent)."""
    wt = checked_out_in(root, branch)
    if wt is not None:
        if git(wt, "rev-parse", "HEAD") != old:
            raise IntegrationError(f"{branch} moved while khoros was working; run the command again")
        dirty = checkout_dirty(root, branch)
        if dirty:
            raise IntegrationError(dirty)
        if git(wt, "merge", "--ff-only", "-q", new) is None:
            raise IntegrationError(f"could not fast-forward {branch} in {wt}")
        return
    if git(root, "update-ref", f"refs/heads/{branch}", new, old or "0" * 40) is None:
        raise IntegrationError(f"{branch} moved while khoros was working; run the command again")


class integration_lock:
    """One landing or revert at a time per repository (all worktrees share the lock). Waiting for it ends after
    run.landing_timeout seconds (the base branch's config): a landing that hangs cannot stall every lane."""

    def __init__(self, root: Path, timeout=None):
        common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir") or str(root / ".git")
        self.path = Path(common) / "khoros" / "integration.lock"
        self.timeout = landing_timeout(root) if timeout is None else timeout
        self.waited = 0.0

    def __enter__(self):
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "w")
        started = time.monotonic()
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() - started >= self.timeout:
                    self.fh.close()
                    raise IntegrationError(f"another landing held the integration lock for over {self.timeout:.0f}s "
                                           f"(run.landing_timeout); nothing landed, retry with `khoros land`")
                time.sleep(0.2)
        self.waited = round(time.monotonic() - started, 1)
        return self

    def __exit__(self, *exc):
        self.fh.close()


class scratch_worktree(temp_worktree):
    """A temporary worktree for landing and revert; a failed checkout is an IntegrationError."""

    def __init__(self, root: Path, sha: str):
        super().__init__(root, sha, "land")

    def __enter__(self) -> Path:
        try:
            return super().__enter__()
        except WorktreeError as e:
            raise IntegrationError(str(e)) from None


def merge_in(wt: Path, rev: str, message: str) -> str:
    """`git merge --no-ff rev` in wt -> the merge commit; on a conflict, abort and raise naming the files."""
    try:
        proc = subprocess.run(["git", *SAFE_GIT, "merge", "--no-ff", "-q", "-m", message, rev], cwd=str(wt),
                              capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        git(wt, "merge", "--abort")
        raise IntegrationError(f"merging {rev[:12]} took over 10 minutes") from None
    if proc.returncode != 0:
        files = split(git(wt, "diff", "--name-only", "--diff-filter=U") or "", "\n")
        git(wt, "merge", "--abort")
        raise IntegrationError("conflicts in " + (", ".join(files[:8]) or (proc.stderr or proc.stdout).strip()[-300:]))
    return git(wt, "rev-parse", "HEAD")


def landing_timeout(root: Path) -> float:
    """run.landing_timeout from the base branch's config (seconds; at least 60)."""
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root)
    except IntegrationError:
        text = None
    value = parse_section(text or "", "run", SECTION_DEFAULTS["run"]).get("landing_timeout")
    return float(max(60, value if isinstance(value, (int, float)) else 1800))


def verify_here(root: Path, wt: Path, what: str, task_id=None, deadline=None) -> dict:
    """Full verification of the worktree (a gate run: verify.rerun_args, results per test case) -> a record; raises
    IntegrationError when it fails, or when its tests were not run (a build tool reused earlier results). Judged by
    the base branch's committed config (trusted_config), not by the copy in the tree under test. deadline: a
    time.monotonic() value (run.landing_timeout from now, by default)."""
    from evidence import remember

    cfg = trusted_config(root)
    error = prepare_worktree(root, wt, cfg)
    if error:
        raise IntegrationError(error)
    deadline = deadline if deadline is not None else time.monotonic() + landing_timeout(root)
    ok, report = run_verify(wt, cfg=cfg, scope="landing", task_id=task_id, gate=True, deadline=deadline)
    tests = report.get("tests") or {}
    if not ok:
        tests.pop("output", None)
        print(format_report(report), file=sys.stderr)
        late = " (run.landing_timeout reached)" if time.monotonic() >= deadline else ""
        raise IntegrationError(f"verification failed on {what}{late}")
    if tests.get("reused"):
        raise IntegrationError(f"UNTESTED: the tests of {what} were not run ({tests.get('reason')}); set "
                               f"verify.rerun_args so that gate runs execute them")
    tree = git(wt, "rev-parse", "HEAD^{tree}")
    if tree and tests.get("cases"):
        remember(root, tree, cfg, {"status": "passed", "cases": tests["cases"], "duration": tests.get("duration")})
    return {"passed": True, "commit": git(wt, "rev-parse", "HEAD"), "duration_s": report.get("duration_s"),
            "checks": report.get("checks_run"), "violations": report.get("violation_count"),
            "tests_status": (report.get("tests") or {}).get("status"),
            "tests_reused": bool((report.get("tests") or {}).get("reused"))}


def glob_regex(pattern: str):
    """gitignore-style globs (risk.glob_regex: the tiers match paths the same way)."""
    from risk import glob_regex as compile_glob

    return compile_glob(pattern)


def base_config_text(root: Path):
    """.harness/config.yaml as committed on the base branch, or None when the base has none committed."""
    return config_at(root, base_state(root)[2])


def base_config_id(root: Path) -> str:
    """The blob id of the base branch's committed config ("" when none): a confirmation names the rules of then."""
    return git(root, "rev-parse", "-q", "--verify", f"refs/heads/{integration_config(root)[1]}:.harness/config.yaml") \
        or ""


def trusted_config(root: Path):
    """The verify config that judges a landing: as committed on the base branch, never the copy in the task or the
    merge under test, never a working tree: the defaults when the base branch has none committed."""
    return parse_verify_config(base_config_text(root) or "")


def risk_config(root: Path):
    """The `risk:` section (owner floor globs, audit rate) from the same trusted source as trusted_config."""
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    return parse_section(base_config_text(root) or "", "risk", SECTION_DEFAULTS["risk"])


# The owner floor's core (RFC v6 §3.3): the files that make the rules a landing is judged by. Projects add globs
# (risk.policy, risk.irreversible); they cannot remove these.
FLOOR_RULES = (
    ".harness/**", ".claude/**", ".agents/**", ".gemini/**",  # khoros config, agent hooks and settings
    "CLAUDE.md", "AGENTS.md", "GEMINI.md", "**/skills/**",  # agent instructions and skills
    ".githooks/**", ".husky/**", "lefthook.yml", ".pre-commit-config.yaml",  # git hooks
    "conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",  # pytest's config (and the
    "sitecustomize.py", "usercustomize.py",  # sections in pyproject.toml, setup.cfg, tox.ini below); site hooks
    "*.gradle", "*.gradle.kts", "gradle/**", "gradlew*", "gradle.properties",  # Gradle (settings.gradle* too)
    "package.json", "Makefile", "GNUmakefile", "*.mk", "justfile",  # npm, make, just
    "CMakeLists.txt", "*.cmake",  # CMake
    "pyproject.toml", "setup.py", "setup.cfg", "tox.ini", "noxfile.py",  # Python
    "poetry.toml", "poetry.lock", "uv.toml", ".python-version",  # what picks the tests' interpreter (find_project_python)
    ".gitmodules",  # other repositories checked out into this one
    "Cargo.toml", "go.mod", "pom.xml",  # Rust, Go, Maven
    ".github/**", ".gitlab-ci.yml", ".gitlab/**", ".circleci/**", "Jenkinsfile", ".buildkite/**",  # CI
)
BUILD_FILES = {"make": ("Makefile", "GNUmakefile", "makefile", "*.mk"), "just": ("justfile", ".justfile"),
               "npm": ("package.json",), "gradle": ("*.gradle", "*.gradle.kts"), "./gradlew": ("*.gradle", "*.gradle.kts")}


def command_scripts(root: Path, cfg, at: str = "") -> list:
    """Repository paths the gate's commands run or read (test, lint and worktree setup commands): every relative
    argument that is a file on the base branch (a script or config; a directory argument such as `tests/` is what
    the command checks, not a rule), and the build files of make/just/npm/gradle. at: the commit to look in instead
    of the base branch."""
    base = at or f"refs/heads/{integration_config(root)[1]}"
    paths = []
    commands = [cfg.get("test_command"), *(cfg.get("lint_commands") or []), cfg.get("worktree_setup")]
    for command in commands:
        try:
            argv = shlex.split(str(command or ""))
        except ValueError:
            continue
        if argv:
            paths += BUILD_FILES.get(Path(argv[0]).name if argv[0] != "./gradlew" else argv[0], ())
        for a in argv:
            rel = a[2:] if a.startswith("./") else a
            if not rel or rel.startswith("-") or os.path.isabs(rel):
                continue
            if git(root, "cat-file", "-t", f"{base}:{rel}") == "blob":
                paths.append("/" + rel)  # anchored: this exact file
    return paths


def changed_paths(root: Path, a: str, b: str) -> list:
    """Paths changed between two commits; a rename or copy gives both its old and its new name."""
    out = git(root, "diff", "--name-status", "-M", "-z", a, b) or ""
    parts, paths, i = out.split("\0"), [], 0
    while i < len(parts):
        status = parts[i]
        if not status:
            i += 1
            continue
        n = 2 if status[0] in "RC" else 1
        paths += [p for p in parts[i + 1:i + 1 + n] if p]
        i += 1 + n
    return sorted(set(paths))


def floor_hits(paths, rules, irreversible) -> list:
    """The owner floor's reasons for these paths ([] = no owner needed)."""
    reasons = []
    for label, globs in (("changes the rules that judge", rules), ("has irreversible effects", irreversible)):
        regexes = [glob_regex(str(g)) for g in globs if str(g).strip()]
        hits = sorted(p for p in paths if any(r.match(p) for r in regexes))
        if hits:
            reasons.append(f"{label}: {', '.join(hits[:5])}" + (f" (+{len(hits) - 5} more)" if len(hits) > 5 else ""))
    return reasons


def floor_reasons(root: Path, a: str, b: str) -> list:
    """Why the landing a..b waits for the owner; the rules come from the base branch's committed config."""
    risk = risk_config(root)
    rules = [*FLOOR_RULES, *command_scripts(root, trusted_config(root)), *(risk.get("policy") or [])]
    return floor_hits(changed_paths(root, a, b), rules, risk.get("irreversible") or [])


def floor_globs(root: Path) -> list:
    """The owner floor's "rules that judge" globs (core and project), from the base branch."""
    return [*FLOOR_RULES, *command_scripts(root, trusted_config(root)), *(risk_config(root).get("policy") or [])]


def tier_at_claim(root: Path, bb, tid: str, token=None) -> str:
    """The task's risk tier from its declared scope and kind, set when it is claimed (RFC v6 §3.2). -> the tier."""
    from risk import claim_tier

    from verifier import SECTION_DEFAULTS

    task = bb.get(tid)
    try:
        risk, floor = risk_config(root), floor_globs(root)
    except IntegrationError:  # no base branch recorded yet: the core floor only (the submit judges the diff)
        risk, floor = SECTION_DEFAULTS["risk"], list(FLOOR_RULES)
    tier, why = claim_tier(task["task_type"], task["payload"].get("scope_files") or [], risk, floor)
    tier, why = with_cumulative(bb, task, tier, why)
    return bb.set_tier(tid, tier, why, "claim", token=token)


def with_cumulative(bb, task: dict, tier: str, why: list, own_lines: int = 0):
    """The tier lifted to its group's cumulative floor (risk.cumulative_tier: the same need, else the same brief's
    batch). -> (tier, reasons)."""
    from risk import ORDER, cumulative_tier, higher

    floor, because = cumulative_tier(bb.list(), task, own_lines)
    if ORDER.index(floor) > ORDER.index(tier):
        return higher(tier, floor), [*why, *because]
    return tier, why


def tier_at_submit(root: Path, bb, tid: str, verdict: dict, token=None) -> str:
    """The tier from the real diff and the gate's verdict (it never goes down). -> the tier in effect."""
    from evidence import diff_files
    from risk import diff_tier

    task = bb.get(tid)
    files = diff_files(root, verdict["base"], verdict["commit"])
    helpers = set(verdict.get("helpers") or [])  # production modules the gate found the tests stand on
    for f in files:
        f["helper"] = f["path"] in helpers
    floor = floor_reasons(root, verdict["base"], verdict["commit"]) + list(verdict.get("owner_floor") or [])
    tier, why = diff_tier(files, task["task_type"], task["payload"].get("scope_files") or [], risk_config(root),
                          floor, verdict.get("risk_lift") or [])
    from evidence import located_test
    from risk import changed_lines

    lines = changed_lines([f for f in files if not located_test(f)])  # what the group's cumulative tier counts
    tier, why = with_cumulative(bb, task, tier, why, lines)
    return bb.set_tier(tid, tier, why, "submit", token=token, extra={"changed_lines": lines})


LANDING_TRAILER = "Khoros-Landing"  # names a landing in its merge message; recovery trusts only Board.intend_landing


def unrecorded_landing(root: Path, bb, task: dict, target: str, tip: str) -> dict:
    """The landing of `task` that khoros made and did not record: its process ended between moving the branch and
    the board record (killed, the machine down). Only the landing it wrote down before moving the branch
    (Board.intend_landing: the verified merge, the gate's verification, the floor's reasons, the owner's
    confirmation) counts, when `target`'s first-parent history up to `tip` holds exactly that merge; a merge
    made any other way, its message copied or not, stays foreign. -> that record, or {}."""
    intent = task["payload"].get("landing_intent") or {}
    commit = submitted_commit(task)
    merge = str(intent.get("merge") or "")
    if not merge or intent.get("commit") != commit or intent.get("branch") != target \
            or not ((intent.get("verification") or {}).get("passed")):
        return {}
    if merge not in split(git(root, "rev-list", "--first-parent", "-n", "500", tip) or "", "\n"):
        return {}
    if not exact_merge(root, merge, str(intent.get("onto") or ""), commit):
        return {}
    known = {l.get("merge") for t in bb.list() for l in t["payload"].get("landings") or []}
    return {} if merge in known else intent


def exact_merge(root: Path, merge: str, onto: str, commit: str) -> bool:
    """Is `merge` exactly `git merge --no-ff commit` made on `onto`: its parents `onto` then `commit`, nothing else,
    and its tree their conflict-free merge (nothing added by hand)?"""
    onto_sha = git(root, "rev-parse", "-q", "--verify", f"{onto}^{{commit}}") if onto else None
    if not onto_sha or commit_parents(root, merge) != [onto_sha, commit]:
        return False
    tree = git(root, "merge-tree", "--write-tree", onto_sha, commit)
    return bool(tree) and tree.splitlines()[0] == git(root, "rev-parse", f"{merge}^{{tree}}")


def record_landing(root: Path, bb, tid: str, intent: dict, target: str, branch: str) -> dict:
    """Record the landing unrecorded_landing found (under the integration lock), from what was written down
    before the branch moved."""
    print(f"khoros land: {tid} was merged into {target} ({intent['merge'][:12]}) by a landing that ended before it "
          f"recorded it: recorded now")
    record = {k: intent.get(k) for k in ("commit", "merge", "onto", "branch", "verification", "floor",
                                         "confirmed_by")}
    bb.land(tid, record, audit_draw(root, bb.get(tid)))
    git(root, "update-ref", "-d", floor_ref(tid))
    if branch:
        record["main"] = follow_main(root, bb, verified=record["merge"])
    return record


def recover_landing(root: Path, bb, tid: str):
    """For the engine's recovery: record `tid`'s landing if it reached the branch unrecorded. -> recorded? None: not
    known, the integration lock did not come free (what the landing wrote down must stay for the next look)."""
    branch, base = integration_config(root)
    target = branch or base
    try:
        with integration_lock(root, timeout=60):
            task = bb.get(tid)
            tip = branch_sha(root, target)
            intent = unrecorded_landing(root, bb, task, target, tip) if task["status"] == "SUBMITTED" and tip else {}
            if intent:
                record_landing(root, bb, tid, intent, target, branch)
            return bool(intent)
    except IntegrationError:
        return None


def recover_revert(root: Path, bb, tid: str) -> bool:
    """For the engine's recovery: record `tid`'s revert if exactly the revert it wrote down reached the branch
    (its process ended before the board record). -> recorded?"""
    branch, base = integration_config(root)
    target = branch or base
    try:
        with integration_lock(root, timeout=60):
            task = bb.get(tid)
            intent = task["payload"].get("revert_intent") or {}
            if task["status"] != "LANDED" or not intent:
                return False
            return record_revert(root, bb, tid, intent, target, branch) is not None
    except IntegrationError:
        return False


def intend_landing(bb, tid: str, record: dict) -> None:
    """Board.intend_landing; refused (a resubmit since the verification): the landing fails, nothing moved."""
    from board import BoardError

    try:
        bb.intend_landing(tid, record)
    except BoardError as e:
        raise IntegrationError(str(e)) from None


def submitted_commit(task: dict) -> str:
    return ((task["payload"].get("last_result") or {}).get("verification") or {}).get("commit") or ""


def floor_ref(tid: str) -> str:
    """Keeps a held landing's verified merge reachable until the owner confirms it."""
    return f"refs/khoros/floor/{tid}"


def land_task(root: Path, bb, tid: str, stage1=None) -> dict:
    """Stage 2 of the gate: merge the task's submitted commit into the target branch (with the base merged in first
    when the integration branch lacks it), verify the result, and move the branch only when it passes; the task is
    then LANDED. A landing the owner floor holds stays SUBMITTED: -> {"waiting": reasons, ...}. Otherwise -> the
    landing record. stage1: this submit's evidence verdict; when the merge's tree is the tree stage 1 verified
    moments ago under the same config (the target had not moved), that run is the pass->pass run. Durations go to
    the ledger (gate.landing)."""
    from ledger import emit

    started = time.monotonic()
    timings: dict = {}
    try:
        result = _land_task(root, bb, tid, stage1, timings)
    except IntegrationError as e:
        emit(root, "gate.landing", task_id=tid, actor="khoros", attrs={
            "outcome": "failed", "reason": str(e)[:300], "total_s": round(time.monotonic() - started, 1), **timings})
        raise
    emit(root, "gate.landing", task_id=tid, actor="khoros", attrs={
        "outcome": "waiting" if result.get("waiting") else "landed", "merge": result.get("merge"),
        "total_s": round(time.monotonic() - started, 1), **timings})
    return result


def confirmation_holds(root: Path, bb, wait: dict, old: str, onto: str, merge: str, reasons: list) -> bool:
    """The owner confirmed this task's commit when the target was at wait["start"]; since then, did only other
    tasks land, and does the task bring the same change on top of them? Then the confirmation holds for the new,
    verified merge. A commit khoros did not land on the target, other floor reasons, or a change that reads
    otherwise (beyond line numbers and blob ids) need the owner again."""
    was_onto, was_merge = wait.get("onto"), wait.get("merge")
    start = wait.get("start") or was_onto  # (no start: the integration branch did not exist; it grew from onto)
    if not (start and was_onto and was_merge and old) or reasons != wait.get("reasons") \
            or not is_ancestor(root, start, old):
        return False
    landed = {l.get("merge") for t in bb.list() for l in t["payload"].get("landings") or [] if not l.get("reverted")}
    since = split(git(root, "rev-list", "--first-parent", f"{start}..{old}") or "", "\n")
    if any(sha not in landed for sha in since):
        return False

    def change(a: str, b: str):
        text = git(root, "diff", "--no-color", "--no-ext-diff", "--binary", "-U3", a, b)
        if text is None:
            return None
        return [re.sub(r"^@@ [^@]* @@", "@@", l) for l in text.splitlines() if not l.startswith("index ")]

    before = change(was_onto, was_merge)
    return before is not None and before == change(onto, merge)


def _land_task(root: Path, bb, tid: str, stage1, timings: dict) -> dict:
    from board import active_landings, pending_landing

    branch, base = integration_config(root)
    target = branch or base
    lock = integration_lock(root)
    with lock:
        timings["lock_wait_s"] = lock.waited
        deadline = time.monotonic() + landing_timeout(root)
        task = bb.get(tid)
        if task["status"] != "SUBMITTED":
            raise IntegrationError(f"{tid} is {task['status']}, not SUBMITTED: submit it first")
        from board import NO_LANDING
        if task["task_type"] in NO_LANDING:
            raise IntegrationError(f"{tid} is a {task['task_type']}: it never lands (RFC v6 §3.8)")
        if branch and pending_landing(task):  # a Khoros 5 landing: it is LANDED when main follows the branch
            return {"pending": follow_main(root, bb), "branch": branch}
        commit = submitted_commit(task)
        if not commit or git(root, "cat-file", "-e", f"{commit}^{{commit}}") is None:
            raise IntegrationError(f"{tid} has no submitted commit to land: resubmit it")
        base_sha = branch_sha(root, base)
        if not base_sha:
            raise IntegrationError(f"no base branch {base}")
        old = branch_sha(root, target)
        start = old or base_sha
        for l in task["payload"].get("landings") or []:
            rev = l.get("reverted")
            if rev and is_ancestor(root, rev, start) and is_ancestor(root, l["commit"], commit) \
                    and not is_ancestor(root, rev, commit):
                # merging now would bring only the commits after the reverted ones: the rest stays reverted
                raise IntegrationError(
                    f"{tid}'s earlier landing was reverted on {target} ({rev[:12]}), and its commits are in "
                    f"{commit[:12]}: on the task branch run `git merge {target} && git revert --no-edit "
                    f"{rev[:12]}` to bring the work back, commit the fixes, and resubmit")
        wait = task["payload"].get("owner_wait") or {}
        config = base_config_id(root)
        # a confirmation holds for the merge the owner was shown, judged by the base config of then: nothing else
        confirmed = wait.get("confirmed_by") if (wait.get("commit"), wait.get("config")) == (commit, config) \
            else None
        claimed = task["payload"].get("claimed_commit") or ""
        if claimed and git(root, "cat-file", "-e", f"{claimed}^{{commit}}") is not None \
                and is_ancestor(root, commit, claimed):
            raise IntegrationError(f"{tid} has no commit since its claim: nothing to land")
        if is_ancestor(root, commit, start):
            found = unrecorded_landing(root, bb, task, target, start)
            if found:  # khoros merged and moved the branch, then its process ended before the board record
                return record_landing(root, bb, tid, found, target, branch)
            if any(l.get("commit") == commit for l in active_landings(task)):
                raise IntegrationError(f"{commit[:12]} is landed on {target} already: nothing new to land")
            # on the target without a landing: khoros neither verified it there nor can it tell the task's commits
            # from others made beside them, so it is not landed (nor later reverted) as this task's work
            raise IntegrationError(f"{commit[:12]} is on {target} already, but khoros did not land it: work reaches "
                                   f"{target} only through a landing. Commit task work on a task branch "
                                   f"(`git switch -c {tid} {target}`) and submit from there; what is on {target} "
                                   f"by hand is the owner's to keep or take off")
        if confirmed and wait.get("start") == old and git(root, "cat-file", "-e", f"{wait.get('merge')}^{{commit}}") \
                is not None:
            # the owner confirmed the merge verified when the floor held it, and the branch has not moved since
            merge, onto, verification, reasons = wait["merge"], wait["onto"], wait["verification"], wait["reasons"]
            intend_landing(bb, tid, {"commit": commit, "merge": merge, "onto": onto, "branch": target,
                                     "verification": verification, "floor": reasons or None,
                                     "confirmed_by": confirmed})
            advance_branch(root, target, merge, old)
        else:
            held, confirmed = confirmed, None  # a new merge: what the owner confirmed is not what lands now
            with scratch_worktree(root, start) as wt:
                if branch and not is_ancestor(root, base_sha, start):
                    merge_in(wt, base_sha, f"Sync {base} into {branch}")
                onto = git(wt, "rev-parse", "HEAD")
                try:
                    merge = merge_in(wt, commit, f"Land {tid}: {task['title']}\n\n{LANDING_TRAILER}: {tid} {commit}")
                except IntegrationError as e:
                    raise IntegrationError(f"{tid} does not merge into {target} ({e}): rebase it onto {target} and "
                                           f"resubmit") from None
                t0 = time.monotonic()
                head_tree = git(root, "rev-parse", f"{commit}^{{tree}}")
                if stage1 and stage1.get("commit") == commit and stage1.get("outcome") == "pass" \
                        and (stage1.get("head") or {}).get("passed") and git(wt, "rev-parse", "HEAD^{tree}") == head_tree:
                    print(f"khoros land: {tid} merged into {target} ({merge[:12]}) is the tree stage 1 verified")
                    verification = {"passed": True, "commit": merge, "same_tree_as": commit,
                                    "duration_s": (stage1.get("durations") or {}).get("head_s"),
                                    "checks": (stage1.get("head") or {}).get("checks"),
                                    "tests_status": (stage1.get("head") or {}).get("tests_status"),
                                    "tests_reused": False}
                else:
                    print(f"khoros land: verifying {tid} merged into {target} ({merge[:12]}) in a temporary worktree")
                    verification = verify_here(root, wt, f"{tid} merged into {target}", task_id=tid,
                                               deadline=deadline)
                timings["verify_s"] = round(time.monotonic() - t0, 1)
                now = bb.get(tid)  # resubmitted or changed while the verification ran?
                if now["status"] != "SUBMITTED" or submitted_commit(now) != commit:
                    raise IntegrationError(f"{tid} changed while its landing was verified ({now['status']}); "
                                           f"nothing landed")
                from evidence import open_work

                stage1_record = ((now["payload"].get("last_result") or {}).get("verification") or {}).get("evidence", {})
                reasons = [*floor_reasons(root, onto, merge),
                           *(stage1_record.get("owner_floor") or []),  # a declared harness change (stage 1)
                           # work left undone that no open task will do, as the board is now
                           *open_work((now["payload"].get("last_result") or {}).get("result"), open_task_ids(bb, tid))]
                if reasons and held and confirmation_holds(root, bb, wait, old, onto, merge, reasons):
                    confirmed = held
                    print(f"khoros land: {tid}: only other landings reached {target} since {held} confirmed it, and "
                          f"its change is the one confirmed: the confirmation holds")
                elif reasons:
                    git(root, "update-ref", floor_ref(tid), merge)
                    bb.wait_for_owner(tid, reasons, {"commit": commit, "merge": merge, "onto": onto, "start": old,
                                                     "branch": target, "verification": verification,
                                                     "config": config})
                    return {"waiting": reasons, "merge": merge, "branch": target}
                intend_landing(bb, tid, {"commit": commit, "merge": merge, "onto": onto, "branch": target,
                                         "verification": verification, "floor": reasons or None,
                                         "confirmed_by": confirmed})
                advance_branch(root, target, merge, old)
        record = {"commit": commit, "merge": merge, "onto": onto, "branch": target, "verification": verification,
                  "floor": reasons or None, "confirmed_by": confirmed or None}
        bb.land(tid, record, audit_draw(root, bb.get(tid)))
        git(root, "update-ref", "-d", floor_ref(tid))
        if branch:
            record["main"] = follow_main(root, bb, verified=merge)
        return record


def khoros_sync(root: Path, sha: str, base_sha: str) -> bool:
    """Is `sha` a merge of the base into the integration branch with nothing added by hand: its second parent is
    in the base, and its tree is exactly the conflict-free merge of its parents?"""
    parents = (git(root, "rev-list", "--parents", "-n1", sha) or "").split()[1:]
    if len(parents) != 2 or not is_ancestor(root, parents[1], base_sha):
        return False
    tree = git(root, "merge-tree", "--write-tree", *parents)
    return bool(tree) and tree.splitlines()[0] == git(root, "rev-parse", f"{sha}^{{tree}}")


def follow_main(root: Path, bb, verified=None) -> str:
    """Fast-forward the base branch to the integration branch's tip, verified (`verified`: a commit verified
    already, the landing just made). It stops before a Khoros 5 landing that the owner floor holds. Tasks whose
    Khoros 5 landing reaches the base this way are LANDED. The caller holds integration_lock. -> what happened."""
    from board import pending_landing

    branch, base = integration_config(root)
    tip, base_sha = branch_sha(root, branch), branch_sha(root, base)
    if not branch or not tip or not base_sha:
        return ""
    if not is_ancestor(root, base_sha, tip):
        return f"{base} has commits {branch} lacks: the next landing merges them, then {base} follows"
    commits = split(git(root, "rev-list", "--first-parent", "--reverse", f"{base_sha}..{tip}") or "", "\n")
    waiting, known = {}, set()
    for t in bb.list():
        l = pending_landing(t)
        if l:
            waiting[l.get("merge")] = t
        for l in t["payload"].get("landings") or []:  # every landing khoros made, and the revert of each
            known.update(x for x in (l.get("merge"), l.get("reverted")) if x)
    stop, held, foreign = len(commits), None, None
    for i, sha in enumerate(commits):
        if sha not in known and not khoros_sync(root, sha, base_sha):
            stop, foreign = i, sha  # put there outside khoros: main never follows through it
            break
    for i, sha in enumerate(commits[:stop]):
        t = waiting.get(sha)
        if t is None:
            continue
        reasons = floor_reasons(root, f"{sha}^1", sha)
        wait = t["payload"].get("owner_wait") or {}
        if reasons and not (wait.get("confirmed_by") and (wait.get("merge"), wait.get("config"))
                            == (sha, base_config_id(root))):
            bb.wait_for_owner(t["id"], reasons, {"commit": submitted_commit(t), "merge": sha, "onto": f"{sha}^1",
                                                 "start": None, "branch": branch, "config": base_config_id(root)})
            stop, held = i, t["id"]
            break
    note = f"; it stops before {held}, which waits for the owner (khoros land --confirm {held})" if held else ""
    if foreign:
        note = (f"; it stops before {foreign[:12]} on {branch}, which khoros did not land (a landing, a revert or a "
                f"sync of {base}): take it off {branch}, or land it as a task")
    if stop == 0:
        return f"{base} stays at {base_sha[:12]}" + note
    target = commits[stop - 1]
    try:
        if target != verified:
            print(f"khoros: verifying {branch} at {target[:12]} before {base} follows it")
            with scratch_worktree(root, target) as wt:
                verify_here(root, wt, f"{branch} at {target[:12]}")
        advance_branch(root, base, target, base_sha)
    except IntegrationError as e:
        return f"{base} did not follow {branch}: {e}"
    for t in bb.list():
        l = pending_landing(t)
        if l and is_ancestor(root, l.get("merge") or "", target):
            wait = t["payload"].get("owner_wait") or {}
            bb.land(t["id"], {**l, "confirmed_by": wait.get("confirmed_by")}, audit_draw(root, t), recorded=True)
    return f"{base} follows {branch} at {target[:12]}" + note


def dependents_of(tasks: dict, tid: str) -> list:
    """LANDED tasks that depend on tid, directly or through other landed tasks."""
    out, stack = [], [tid]
    while stack:
        cur = stack.pop()
        for t in tasks.values():
            if cur in t["depends_on"] and t["status"] == "LANDED" and t["id"] not in out and t["id"] != tid:
                out.append(t["id"])
                stack.append(t["id"])
    return out


def revert_task(root: Path, bb, tid: str, with_dependents: bool, reason: str, by: str) -> dict:
    """Revert a LANDED task's landings on the target branch (and, with_dependents, those of the landed tasks that
    depend on it), newest first, verified like a landing; they become REVERTED. -> {task id: {merge: revert}}."""
    from board import active_landings

    branch, base = integration_config(root)
    target = branch or base
    with integration_lock(root):
        tasks = {t["id"]: t for t in bb.list()}
        if tid not in tasks:
            raise IntegrationError(f"no task '{tid}'")
        if tasks[tid]["status"] != "LANDED":
            raise IntegrationError(f"{tid} is {tasks[tid]['status']}, not LANDED")
        if tasks[tid]["task_type"] == "brief":
            raise IntegrationError(f"{tid} is a brief: it landed no code; revert the tasks of its batch")
        intent = tasks[tid]["payload"].get("revert_intent") or {}
        if intent:
            done = record_revert(root, bb, tid, intent, target, branch)
            if done is not None:  # khoros moved the branch, then its process ended before the board record
                return done
            bb.intend_revert(tid, None)  # it never reached the branch: revert again below
        dependents = dependents_of(tasks, tid)
        if dependents and not with_dependents:
            raise IntegrationError(f"{', '.join(dependents)} landed on top of {tid} (they depend on it): "
                                   f"--with-dependents reverts them too")
        group = [tid, *dependents]
        unrecorded = [t for t in group if not active_landings(tasks[t])]
        if unrecorded:
            raise IntegrationError(f"{', '.join(unrecorded)} has no landing record (done before Khoros 6, or "
                                   f"landed outside khoros): khoros cannot tell which commits are its work, so "
                                   f"nothing was reverted. Revert those commits on a task branch and land it")
        old = branch_sha(root, target)
        order = {sha: i for i, sha in enumerate(split(git(root, "rev-list", "--first-parent", old or "") or "", "\n"))}
        landings = [(t, l) for t in group for l in active_landings(tasks[t])]
        missing = [t for t, l in landings if l.get("merge") not in order]
        if missing:
            raise IntegrationError(f"the landing of {', '.join(dict.fromkeys(missing))} is not on {target}")
        landings.sort(key=lambda tl: order[tl[1]["merge"]])  # rev-list order: newest first
        reverts: dict = {t: {} for t in group}
        with scratch_worktree(root, old) as wt:
            for t, l in landings:
                argv = ["git", "revert", "-m", "1", "--no-edit", l["merge"]]
                try:
                    proc = subprocess.run(argv, cwd=str(wt), capture_output=True, text=True, timeout=600)
                except subprocess.TimeoutExpired:
                    git(wt, "revert", "--abort")
                    raise IntegrationError(f"reverting {l['merge'][:12]} took over 10 minutes") from None
                if proc.returncode != 0:
                    files = split(git(wt, "diff", "--name-only", "--diff-filter=U") or "", "\n")
                    git(wt, "revert", "--abort")
                    raise IntegrationError(f"reverting {t}'s landing {l['merge'][:12]} conflicts with work landed "
                                           f"after it ({', '.join(files[:5]) or 'see git'}); nothing was reverted")
                reverts[t][l["merge"]] = git(wt, "rev-parse", "HEAD")
            print(f"khoros revert: verifying {target} without {', '.join(group)} in a temporary worktree")
            try:
                verify_here(root, wt, f"{target} without {', '.join(group)}")
            except IntegrationError as e:
                raise IntegrationError(f"{e}: work landed after {tid} needs it; nothing was reverted") from None
            new = git(wt, "rev-parse", "HEAD")
            bb.intend_revert(tid, {"group": group, "reverts": reverts, "new": new, "old": old, "branch": target,
                                   "reason": reason, "by": by})
            try:
                advance_branch(root, target, new, old)
            except IntegrationError:
                bb.intend_revert(tid, None)
                raise
        for t in [*group[1:], tid]:  # its own record last: it clears the intent
            bb.mark_reverted(t, reverts[t], reason, by, collateral_of="" if t == tid else tid)
        if branch:
            reverts["main"] = follow_main(root, bb, verified=new)  # type: ignore[assignment]
        return reverts


def commit_parents(root: Path, sha: str) -> list:
    return (git(root, "rev-list", "--parents", "-n1", f"{sha}^{{commit}}") or "").split()[1:]


def exact_reverts(root: Path, intent: dict) -> bool:
    """Is the intent's `new` exactly the reverts it names, made on its `old`: from `new` back, one commit per
    recorded revert, each with a single parent, each being one of the recorded reverts, its tree exactly what
    `git revert -m 1 <landing merge>` gives on its parent, the last one's parent `old`? A commit made any other way
    (by hand, edited, on another tip) is not khoros's revert."""
    pairs = [(merge, sha) for t in (intent.get("reverts") or {}).values() for merge, sha in (t or {}).items()]
    by_sha = {str(sha): str(merge) for merge, sha in pairs if merge and sha}
    if not pairs or len(by_sha) != len(pairs):
        return False
    cur, seen = str(intent.get("new") or ""), set()
    for _ in pairs:
        parents = commit_parents(root, cur)
        merge = by_sha.get(cur)
        if len(parents) != 1 or not merge or cur in seen:
            return False
        merge_parents = commit_parents(root, merge)
        if len(merge_parents) != 2:
            return False
        # a revert of a merge against its first parent: the three-way merge of the parent and the merge's first
        # parent, over the merge
        want = git(root, "merge-tree", "--write-tree", "--merge-base", merge, parents[0], merge_parents[0])
        if not want or want.splitlines()[0] != git(root, "rev-parse", f"{cur}^{{tree}}"):
            return False
        seen.add(cur)
        cur = parents[0]
    return bool(cur) and cur == str(intent.get("old") or "")


def record_revert(root: Path, bb, tid: str, intent: dict, target: str, branch: str):
    """The revert written down before its branch move (Board.intend_revert), recorded when `target`'s first-parent
    history holds exactly its verified tip: a process that died between the move and the record. -> the reverts,
    or None when the branch does not hold it (a revert made any other way stays foreign)."""
    tip = branch_sha(root, target)
    new = str(intent.get("new") or "")
    if not new or intent.get("branch") != target or not tip or \
            new not in split(git(root, "rev-list", "--first-parent", "-n", "500", tip) or "", "\n") or \
            not exact_reverts(root, intent):
        return None
    reverts = dict(intent.get("reverts") or {})
    group = list(intent.get("group") or [tid])
    print(f"khoros revert: {', '.join(group)} was reverted on {target} ({new[:12]}) by a revert that ended before "
          f"it recorded it: recorded now")
    for t in [*group[1:], tid]:
        if bb.get(t)["status"] == "LANDED":
            bb.mark_reverted(t, reverts.get(t) or {}, intent.get("reason") or "", intent.get("by") or "",
                             collateral_of="" if t == tid else tid)
    if branch:
        reverts["main"] = follow_main(root, bb, verified=new)
    return reverts


AGENT_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "ANTIGRAVITY_AGENT", "GEMINI_CLI", "KHOROS_WORKER")


def run_marker() -> str:
    """The marker that refuses the owner's commands, or "". The owner acts through their own Claude Code session
    as through a terminal (its permission prompts are the owner's, and the record says "through Claude Code"):
    run, resume, answer, task definitions and readiness, `land --confirm`, `spec accept`, advice, labels, audits and
    prototypes. A run's worker and the other agents may not. What sets the safety envelope (the base branch at
    `khoros init`, a run without the sandbox) stays a typed confirmation in a terminal."""
    return next((m for m in ("KHOROS_WORKER", "ANTIGRAVITY_AGENT", "GEMINI_CLI") if os.environ.get(m)), "")


def refuse_agent(what: str) -> bool:
    """Print why and return True when an agent other than the owner's Claude Code session runs an owner command."""
    marker = run_marker()
    if marker:
        print(f"khoros: {marker} is set: this runs inside an agent session. {what}", file=sys.stderr)
    return bool(marker)


def owner_name(root: Path) -> str:
    """Who acts, for the record: the owner, and that it came through a Claude Code session when it did."""
    return (git(root, "config", "user.name") or "owner") + (" (through Claude Code)" if agent_marker() else "")


def confirm_at_terminal(prompt: str, expected: str, claude_code: bool = False) -> bool:
    """A typed confirmation on the controlling terminal, refused inside an agent's environment. A guard against
    an agent landing an owner-floor change by mistake, not against one set on faking a person: it can unset
    variables and open a pseudo-terminal, which the event log would then be the only record of. claude_code: the
    owner's Claude Code session confirms by running the command itself (its permission prompt is the owner's)."""
    if claude_code and not run_marker() and agent_marker():
        print("khoros: confirmed through the owner's Claude Code session", file=sys.stderr)
        return True
    marker = run_marker() or agent_marker()
    if marker:
        print(f"khoros: {marker} is set: this runs inside an agent session. Run it in your own terminal.",
              file=sys.stderr)
        return False
    try:
        with open("/dev/tty", "w") as out, open("/dev/tty") as tty:
            out.write(prompt)
            out.flush()
            return tty.readline().strip() == expected
    except OSError:
        return False


def report_landing(tid: str, result: dict) -> None:
    if result.get("waiting"):
        print(f"{tid} is verified on {result['branch']} ({result['merge'][:12]}) and waits for the owner: "
              f"{'; '.join(result['waiting'])}. The owner lands it with `khoros land --confirm {tid}` (in a terminal or their Claude Code).")
        return
    if "pending" in result:
        print(f"{tid} is on {result['branch']} already (a Khoros 5 landing); {result['pending'] or 'nothing moved'}")
        return
    print(f"landed {tid} on {result['branch']} at {result['merge'][:12]} (verified there): done; tasks that depend "
          f"on it can start" + (f". {result['main']}" if result.get("main") else ""))


def owner_sandbox(root: Path, tasks):
    """The gate sandbox for the owner's land, revert and gate-replay runs when a run engine's worker wrote one of
    `tasks` (and bubblewrap works): their tests, checks and worktree_setup run the worker's code."""
    import sandbox
    from board import main_checkout
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        text = ""
    return sandbox.owner_run(main_checkout(root), state_dir(root), parse_section(text, "engine",
                                                                                   SECTION_DEFAULTS["engine"]),
                             any(sandbox.made_by_engine(t) for t in tasks))


def cmd_land(args) -> int:
    from board import BoardError

    root, bb = board()
    try:
        task = bb.get(args.id)
        if args.confirm:
            wait = task["payload"].get("owner_wait") or {}
            if task["status"] != "SUBMITTED" or not wait.get("reasons") or wait.get("commit") != submitted_commit(task):
                raise BoardError(f"{args.id} does not wait for the owner (it is {task['status']}); `khoros land "
                                 f"{args.id}` retries a landing")
            print(f"{args.id}: {task['title']}\n  waits for the owner: {'; '.join(wait['reasons'])}")
            if wait.get("onto") and wait.get("merge"):
                print((git(root, "diff", "--stat", wait["onto"], wait["merge"]) or "").rstrip())
            if not confirm_at_terminal(f"Type '{args.id}' to land it: ", args.id, claude_code=True):
                print("khoros: not confirmed; nothing landed (the owner runs this)", file=sys.stderr)
                return 1
            # compare-and-swap: the confirmation holds for the commit and merge shown above, nothing else
            bb.confirm_owner(args.id, owner_name(root), wait.get("commit"),
                             wait.get("merge"))
        with owner_sandbox(root, [task]) as mode:
            if mode:
                print(f"khoros land: {args.id} was written by a run engine's worker: its checks run in the OS "
                      f"sandbox")
            result = land_task(root, bb, args.id)
    except (IntegrationError, BoardError) as e:
        if isinstance(e, IntegrationError):
            try:
                bb.land_failed(args.id, str(e))
            except BoardError:
                pass
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    report_landing(args.id, result)
    return 0


def cmd_revert(args) -> int:
    from board import BoardError

    root, bb = board()
    try:
        # the check after a revert runs the tests of every landed task: sandboxed when a worker wrote any
        with owner_sandbox(root, bb.list()):
            reverts = revert_task(root, bb, args.id, args.with_dependents, args.reason,
                                  owner_name(root))
    except (IntegrationError, BoardError) as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    main = reverts.pop("main", "")
    for tid, r in reverts.items():
        print(f"reverted {tid}: " + ", ".join(f"{m[:12]} by {v[:12]}" for m, v in r.items()))
    print(f"they are REVERTED; `khoros task restore <id>` reopens one as PENDING" + (f". {main}" if main else ""))
    return 0


def task_definition(task: dict) -> dict:
    """What the gate judges a task by, as claimed: a submit under another definition is refused."""
    p = task["payload"]
    return {"type": task["task_type"], "criteria": list(p.get("acceptance_criteria") or []),
            "scope": list(p.get("scope_files") or [])}


def agent_marker() -> str:
    """The agent-session marker set in this environment, or ""."""
    return next((m for m in AGENT_MARKERS if os.environ.get(m)), "")


def print_brief(t: dict) -> None:
    p = t["payload"]
    b = p.get("brief") or {}
    print(f"  brief {b.get('path') or '-'} (sha256 {str(b.get('sha256') or '')[:12]}), batch: "
          f"{', '.join(p.get('batch_tasks') or []) or '-'}")
    for n in p.get("needs") or []:
        print(f"  new need {n['id']}: {n['text']}")
    for note in p.get("define_notes") or []:
        print(f"  note: {note}")
    adv = p.get("advise")
    if adv:
        print(f"  advice: {adv.get('findings', 0)} finding(s) on {len(adv.get('advised') or [])} task(s)"
              + (f"; dropped {adv['dropped']}" if adv.get("dropped") else "")
              + (f"; killed kinds {', '.join(adv['killed'])}" if adv.get("killed") else "")
              + (f"; {adv['failed']}" if adv.get("failed") else ""))
    if p.get("spec"):
        print(f"  accepted by {p['spec'].get('accepted_by')}: {', '.join(p['spec'].get('tasks') or [])}")
    if p.get("judgment"):
        j = p["judgment"]
        print(f"  judged {j['verdict']} by {j.get('by')}: {j.get('note')}")


def spec_rows(root: Path, bb, brief: str) -> list:
    """A brief's batch for the owner, T2-scope tasks first (their criteria judge risky work): [(tier, why,
    task)], in dependency layers within each tier."""
    from product import layers
    from risk import claim_tier
    from verifier import SECTION_DEFAULTS

    t = bb.get(brief)
    if t["task_type"] != "brief":
        raise IntegrationError(f"{brief} is a {t['task_type']}, not a brief")
    try:
        risk, floor = risk_config(root), floor_globs(root)
    except IntegrationError:
        risk, floor = SECTION_DEFAULTS["risk"], list(FLOOR_RULES)
    batch = [bb.get(x) for x in t["payload"].get("batch_tasks") or []]
    order = {x["id"]: (i, j) for i, layer in enumerate(layers(batch)) for j, x in enumerate(layer)}
    rows = []
    for x in batch:
        tier, why = claim_tier(x["task_type"], x["payload"].get("scope_files") or [], risk, floor)
        rows.append((tier, why, x))
    return sorted(rows, key=lambda r: (-"T0T1T2".index(r[0]), order[r[2]["id"]]))


def print_spec(brief: dict, rows: list) -> None:
    """A brief's batch for the owner: weak kinds and scopes first, then each task (T2-scope first) with its need,
    hypothesis, where its criteria came from and which criterion is define's or the owner's."""
    from product import DEFINE_KINDS, broad_scope

    print(f"{brief['id']}: {brief['title']} ({brief['status']})")
    weak = [f"{x['id']}: kind {x['task_type']}" for _, _, x in rows if x["task_type"] not in DEFINE_KINDS] + \
        [f"{x['id']}: scope {e}" for _, _, x in rows for e in x["payload"].get("scope_files") or [] if broad_scope(e)]
    if weak:
        print("  CHECK FIRST (a kind without fail->pass evidence, or a scope that matches everything): "
              + "; ".join(weak))
    for tier, why, x in rows:
        p = x["payload"]
        print(f"  {tier} {x['id']:<14} {x['status']:<8} {x['task_type']:<8} {x['title'][:70]}"
              + (f"  deps {', '.join(x['depends_on'])}" if x["depends_on"] else ""))
        print(f"     need {p.get('need') or '-'}; criteria by {p.get('criteria_by') or 'owner'}; scope "
              f"{', '.join(p.get('scope_files') or [])}" + (f"; tier: {'; '.join(why)}" if tier == "T2" else ""))
        if p.get("hypothesis"):
            print(f"     hypothesis: {p['hypothesis']}")
        written = set(p.get("define_criteria") or [])
        for c in p.get("acceptance_criteria") or []:
            print(f"     [ ] {c}" + ("" if c in written or not written else "   (the owner's)"))
        if p.get("reopens"):
            print(f"     cites recorded decision(s) {', '.join(p['reopens'])}: does it reopen one?")
        pt = p.get("prototype") or {}
        if pt.get("kind") not in (None, "none"):
            print(f"     prototype {pt['kind']}: {len(pt.get('versions') or [])} version(s), chosen "
                  f"{(pt.get('chosen') or {}).get('version') or 'none yet'} (`khoros prototype show {x['id']}`)")
        for a in p.get("advice") or []:
            if a.get("status") == "open":
                print(f"     advice {x['id']}:{a['id']} {a['kind']} ({a['confidence']}): {a['claim'][:160]}")


def cmd_spec(args) -> int:
    """`khoros spec show|accept|judge <brief>`: the owner reads a brief's DRAFT batch, accepts it (its tasks become
    PENDING; an e2e run goes on with them), and later judges whether define and advice helped (the P4 decision)."""
    from board import BoardError

    if args.action in ("accept", "judge") and refuse_agent("Accepting a spec or judging it is the owner's."):
        return 1
    root, bb = board()
    by = owner_name(root)
    try:
        if args.action == "judge":
            if args.verdict not in ("helped", "not"):
                print("khoros spec judge <brief> helped|not \"note\"", file=sys.stderr)
                return 1
            bb.judge(args.brief, args.verdict, args.note or "", by)
            from product import DECISION_RULE
            n = sum(1 for t in bb.list() if t["task_type"] == "brief" and t["payload"].get("judgment"))
            print(f"judged {args.brief}: {args.verdict} ({n} of {DECISION_RULE['briefs']} briefs judged; decision by "
                  f"{DECISION_RULE['by']})")
            return 0
        rows = spec_rows(root, bb, args.brief)
        brief = bb.get(args.brief)
        print_spec(brief, rows)
        if args.action == "show":
            print_brief(brief)
            if brief["status"] == "BLOCKED":
                print(f"edit or drop tasks (`khoros task edit|drop`), then `khoros spec accept {args.brief} --yes`")
            return 0
        if not args.yes and not confirm_at_terminal(f"Accept the {sum(1 for r in rows if r[2]['status'] == 'DRAFT')} "
                                                    f"DRAFT task(s) above as written? Type `accept`: ", "accept",
                                                    claude_code=True):
            print("khoros spec: not accepted (confirm in a terminal, or pass --yes after reading `khoros spec show`)",
                  file=sys.stderr)
            return 1
        out = bb.accept_spec(args.brief, by)
        print(f"accepted: {len(out['ready'])} task(s) PENDING" + (f"; dropped: {', '.join(out['dropped'])}"
                                                                   if out["dropped"] else ""))
        if out.get("run"):
            print(f"run {out['run']} (e2e) goes on with them: `khoros run status`")
        else:
            print("work them with `khoros run` (mode technical)")
    except (BoardError, IntegrationError) as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    return 0


def cmd_advice(args) -> int:
    """`khoros advice [list]`, `khoros advice accept|dismiss <task>:A<n> --reason "..."`: the advisor's findings
    are records, not gates (RFC v6 §3.7); the owner's decisions feed the kill rule per finding kind."""
    from board import BoardError
    from product import KILL_AFTER, KILL_MAX_ACCEPTED, advice_counts, killed_kinds

    if args.action in ("accept", "dismiss") and refuse_agent("Advice is accepted or dismissed by the owner."):
        return 1
    root, bb = board()
    if args.action == "list":
        tasks = bb.list()
        n = 0
        for t in tasks:
            for a in t["payload"].get("advice") or []:
                if a.get("status") == "open" or args.all:
                    n += 1
                    print(f"{t['id']}:{a['id']} [{a['status']}] {a['kind']} ({a['confidence']}): {a['claim'][:200]}\n"
                          f"    {a['source']}:{a['line']}: \"{a['quote'][:160]}\"")
        counts = advice_counts(tasks)
        killed = killed_kinds(tasks)
        print(f"{n} finding(s)" + (" open" if not args.all else "") + "; accepted/decided per kind: " + ", ".join(
            f"{k} {c['accepted']}/{c['decided']}" + (" KILLED" if k in killed else "") for k, c in counts.items())
            + f" (killed after {KILL_AFTER} decided with <= {KILL_MAX_ACCEPTED} accepted)")
        if n and not args.all:
            print('khoros advice accept|dismiss <task>:<finding> --reason "..."')
        return 0
    tid, _, aid = (args.finding or "").partition(":")
    if not tid or not aid:
        print("name the finding as <task>:<finding>, e.g. B1-2:A1", file=sys.stderr)
        return 1
    reason = args.reason or ("accepted by the owner" if args.action == "accept" else "")
    try:
        f = bb.close_advice(tid, aid, "accepted" if args.action == "accept" else "dismissed", reason,
                            owner_name(root))
    except BoardError as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    print(f"{tid}:{aid} ({f['kind']}) {f['status']}" + (f"; the kind {f['kind']} is now killed"
                                                         if f["kind"] in killed_kinds(bb.list()) else ""))
    return 0


def prototype_triggers(root: Path) -> list:
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        text = ""
    return [str(g) for g in parse_section(text, "prototype", SECTION_DEFAULTS["prototype"])["triggers"]]


def print_prototype(t: dict) -> None:
    p = t["payload"].get("prototype") or {}
    chosen = (p.get("chosen") or {}).get("version")
    print(f"{t['id']} ({t['status']}): {t['title']}")
    print(f"  prototype {p.get('kind')} ({p.get('why') or '-'}); {len(p.get('versions') or [])} version(s), "
          f"chosen: {chosen or '-'}" + (f"; revision asked from {p['revise']['from']}" if p.get("revise") else "")
          + (f"; last round failed: {p['last_failure']}" if p.get("last_failure") else ""))
    for v in p.get("versions") or []:
        print(f"  {v['version']}{' (chosen)' if v['version'] == chosen else ''}: round {v.get('round')}, parent "
              f"{v.get('parent') or '-'}, {v.get('files')} file(s), tree {str(v.get('tree'))[:12]}, "
              f"{v.get('output_tokens') or 0} output tokens")
        print(f"      worker's concept: {v.get('concept')!r}")
        if v.get("inventory"):
            print("      screens: " + "; ".join(f"{s['id']} {s['name']!r}" for s in v["inventory"])[:400])
    for f in p.get("feedback") or []:
        print(f"  feedback from {f['source']}" + (f" on {f['version']}" if f.get("version") else "") + f": {f['text']}")
    for s in t["payload"].get("inventory") or []:
        print(f"  inventory {s['id']} {s['name']}")
    if p.get("judgment"):
        print(f"  judged {p['judgment']['verdict']} by {p['judgment'].get('by')}: {p['judgment'].get('note')}")


def cmd_prototype(args) -> int:
    """`khoros prototype list|show|set|choose|feedback|revise|serve|export|judge|baseline` (RFC v6 §3.8): the
    owner's commands on a task's prototype versions. Deciding (set, choose, feedback, revise, judge, baseline) is
    the owner's, in a terminal; serve and export only show the versions, through khoros (prototype.py)."""
    import prototype as proto
    from board import BoardError
    from verifier import state_dir

    if args.action in ("set", "choose", "feedback", "revise", "judge", "baseline") and refuse_agent(
            "Prototypes are set, chosen, revised, judged and given feedback by the owner."):
        return 1
    root, bb = board()
    by = owner_name(root)
    words = list(args.words)
    try:
        if args.action == "list":
            rows = [t for t in bb.list() if (t["payload"].get("prototype") or {}).get("kind") not in (None, "none")]
            for t in rows:
                p = t["payload"]["prototype"]
                print(f"{t['id']:<14} {t['status']:<8} {p['kind']:<6} {len(p.get('versions') or [])} version(s), "
                      f"chosen {(p.get('chosen') or {}).get('version') or '-'}, "
                      f"{len(p.get('feedback') or [])} feedback  {t['title'][:60]}")
            if not rows:
                print("no task has a prototype")
            print(proto.format_stats(proto.stats(bb.list(), prototype_triggers(root))))
            return 0
        if not words:
            print(f"khoros prototype {args.action} <task> ...", file=sys.stderr)
            return 1
        tid = words[0]
        t = bb.get(tid)
        if args.action == "show":
            print_prototype(t)
            print(f"compare: khoros prototype serve {tid}; then khoros prototype choose {tid} <version>, or "
                  f"khoros prototype feedback {tid} --from <who> \"...\" and khoros prototype revise {tid}")
            return 0
        if args.action == "set":
            if len(words) != 2:
                print(f"khoros prototype set <task> {'|'.join(proto.KINDS)}|none", file=sys.stderr)
                return 1
            bb.set_prototype(tid, words[1], f"set by {by}", by)
            print(f"{tid}: prototype {words[1]}" + ("" if words[1] == "none" else
                                                   f"; the next round of its brief makes it (`khoros prototype "
                                                   f"revise {tid}` reopens a brief waiting for its spec)"))
            return 0
        if args.action == "feedback":
            text = " ".join(words[1:]).strip()
            bb.prototype_feedback(tid, args.source or "owner", text, args.version or None, by)
            print(f"{tid}: feedback from {args.source or 'owner'} recorded; `khoros prototype revise {tid}` asks "
                  "for a version with it")
            return 0
        if args.action == "revise":
            versions = (t["payload"].get("prototype") or {}).get("versions") or []
            parent = args.version or ((t["payload"]["prototype"].get("chosen") or {}).get("version") if versions
                                      else "") or (versions[-1]["version"] if versions else "")
            brief = bb.prototype_revise(tid, parent, by)
            run = bb.current_run()
            import engine as eng
            live = run and run["state"] in eng.LIVE_STATES and brief in (run["data"].get("ids") or [])
            print(f"{tid}: a new version from {parent or 'scratch'} is asked; brief {brief} is PENDING again: "
                  + (f"run {run['id']} makes it" if live else
                     f"`khoros run --mode product --id {brief}` makes it (no brief file: the brief goes on)"))
            return 0
        if args.action == "choose":
            if len(words) != 2:
                print("khoros prototype choose <task> <version> [--inventory file.json]", file=sys.stderr)
                return 1
            version = words[1]
            rec = next((v for v in (t["payload"].get("prototype") or {}).get("versions") or []
                        if v["version"] == version), None)
            inventory = (rec or {}).get("inventory") or []
            if args.inventory:
                inventory, problem = proto.parse_inventory(json.loads(Path(args.inventory).read_text("utf-8")))
                if problem:
                    print(f"khoros: {args.inventory}: {problem}", file=sys.stderr)
                    return 1
            bb.prototype_choose(tid, version, inventory, by)
            print(f"{tid}: {version} chosen; {len(inventory)} screen(s) in its inventory, each to be shown by a "
                  "test of the work")
            return 0
        if args.action == "judge":
            if len(words) < 2 or words[1] not in ("helped", "not"):
                print("khoros prototype judge <task> helped|not \"note\"", file=sys.stderr)
                return 1
            bb.prototype_judge(tid, words[1], " ".join(words[2:]), by)
            s = proto.stats(bb.list(), prototype_triggers(root))
            print(f"judged {tid}: {words[1]} ({len(s['judgments'])} of {proto.DECISION_RULE['features']} UI "
                  f"features judged; decision by {proto.DECISION_RULE['by']})")
            return 0
        if args.action == "baseline":
            got = bb.accept_baseline(tid, args.replace, by)
            print(f"{tid}: baseline set for {len(got)} screen(s)" + (f": {', '.join(got)}" if got else
                                                                     " (each has one: --replace to renew)"))
            return 0
        state = state_dir(root)
        if args.action == "export":
            out = Path(args.out).expanduser() if args.out else state / "prototypes" / f"{tid}-prototype.zip"
            out.parent.mkdir(parents=True, exist_ok=True)
            proto.export_zip(root, t, out, state / "prototypes" / tid / "export")
            print(f"{out}: the versions of {tid} as static files, each HTML page without network access, with a "
                  "README; hand it over, then record what they say with `khoros prototype feedback`")
            return 0
        # serve
        import sandbox
        why = sandbox.probe()
        if why:
            print(f"khoros prototype serve: {why}: worker-written pages are served only from inside the sandbox. "
                  f"`khoros prototype export {tid}` writes them as a zip instead", file=sys.stderr)
            return 1
        view = state / "prototypes" / tid / "view"
        versions = proto.extract(root, tid, view)
        proto.write_view(view, t, versions, args.port)
        argv = proto.serve_spec(state, view, args.port, versions)
        print(f"serving {len(versions)} version(s) of {tid} at http://127.0.0.1:{args.port}/ (khoros's static "
              f"server in bubblewrap, seeing only the system and {view}, read-only; each version on its own port "
              f"from {args.port + 1}, framed sandboxed: it runs its scripts but cannot reach your tab, other sites "
              f"by fetch, or forms; it can still navigate its own frame to another site, and so could carry off what its "
              f"worker could read: the repository at the base commit and the brief, never your files). Ctrl-C ends it.",
              flush=True)
        try:
            return subprocess.run(argv).returncode
        except KeyboardInterrupt:
            return 0
    except (BoardError, IntegrationError, RuntimeError, OSError, ValueError) as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1


def cmd_answer(args) -> int:
    """The owner answers a BLOCKED task (a worker's question, or the gate's block): it is PENDING again, with the
    answer on it. The owner's Claude Code session may pass the owner's answer on (recorded as such); a run's
    worker does not answer its own question."""
    from board import BoardError

    marker = run_marker()
    if marker:
        print(f"khoros: {marker} is set: this runs inside an agent session. The owner answers.",
              file=sys.stderr)
        return 1
    root, bb = board()
    try:
        blocked = bb.get(args.id)["payload"].get("blocked") or {}
        status = bb.answer(args.id, args.text, owner_name(root))
        free = bb.unpark_free()
    except BoardError as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    print(f"answered {args.id}: it is {status} again, with your answer on it"
          + (f"; unparked {', '.join(free)}" if free else ""))
    if blocked.get("kind") == "budget":
        import engine as eng
        from verifier import SECTION_DEFAULTS, parse_section

        try:
            text = base_config_text(root) or ""
        except IntegrationError:
            text = ""
        print(f"it may spend a further "
              f"{eng.allotment(bb.get(args.id), parse_section(text, 'budget', SECTION_DEFAULTS['budget']))}")
    return 0


def cmd_gate_selftest(args) -> int:
    """Known bad changes through the stage-1 gate in scratch repositories (selftest.CASES); the catch rate per
    check goes to this repository's ledger (gate.selftest). Exit 1 when a case is no longer caught."""
    from ledger import emit
    from selftest import format_selftest, run_selftest

    report = run_selftest()
    root = repo_root(Path.cwd())
    if root is not None:
        emit(root, "gate.selftest", actor="khoros", attrs={
            "catch_rate": report["catch_rate"], "per_check": report["per_check"],
            "regressions": report["regressions"], "cases": {r["name"]: r["caught"] for r in report["cases"]}})
    print(json.dumps(report, indent=2) if args.json else format_selftest(report))
    return 1 if report["regressions"] else 0


def cmd_gate_replay(args) -> int:
    """The gate over another repository's landed tasks, from a bare clone in the state folder (the repository is
    only read) -> a markdown table for the owner to label. See replay.py."""
    from ledger import emit
    from replay import clone, markdown, replay
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    repo = Path(args.repo).resolve()
    if not (repo / ".git").exists():
        print(f"khoros: {repo} is not a git checkout", file=sys.stderr)
        return 1
    here = repo_root(Path.cwd()) or Path.cwd()
    git_dir = clone(repo, state_dir(here) / "replay" / f"{repo.name}.git")

    def floor(paths, config_text):
        risk = parse_section(config_text, "risk", SECTION_DEFAULTS["risk"])
        return floor_hits(paths, [*FLOOR_RULES, *(risk.get("policy") or [])], risk.get("irreversible") or [])

    branches = split(args.branches, ",")
    print(f"khoros gate-replay: {repo} ({'static' if args.static else 'full: tests run'}), clone at {git_dir}")
    import sandbox

    def guard(task):  # a run engine's worker's commits: their tests run in the gate sandbox
        return sandbox.owner_run(repo, state_dir(here), SECTION_DEFAULTS["engine"], sandbox.made_by_engine(task))

    rows = replay(repo, git_dir, split(args.tasks, ",") or None, branches, args.static, floor, guard=guard)
    text = markdown(rows, repo, args.static)
    if args.out:
        Path(args.out).write_text(text)
        print(f"khoros gate-replay: {len(rows)} tasks, {sum(1 for r in rows if r['blocks'])} with blocks -> {args.out}")
    else:
        print(text)
    emit(here, "gate.replay", actor="khoros", attrs={
        "repo": str(repo), "static": args.static, "tasks": len(rows),
        "blocked": [r["id"] for r in rows if r["blocks"]],
        "durations": {r["id"]: r["durations"] for r in rows}})
    return 0


def cmd_audit(args) -> int:
    from board import BoardError

    if refuse_agent("The owner audits landed work."):
        return 1
    root, bb = board()
    try:
        audit = bb.audit(args.id, args.verdict, args.note, owner_name(root))
    except BoardError as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    print(f"audited {args.id}: {args.verdict}" + ("" if audit.get("sampled") else " (it was not in the sample)")
          + ("; counted as an escaped defect" if args.verdict == "defect" else ""))
    return 0


def cmd_label(args) -> int:
    """The owner labels a review finding true or false: the data of RFC v6 §5's P2b rule (1 vs 3 aggregated
    reviews scored against upheld findings; a shadow check is adopted only if >= 70% of its firings are true).
    Goes to the ledger (review.label); refused inside a run worker or another agent session."""
    if refuse_agent("The owner labels findings."):
        return 1
    root, bb = board()
    from board import BoardError
    from ledger import emit

    try:
        review = bb.get(args.id)["payload"].get("review") or {}
    except BoardError as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    pool = review.get("findings") or [] if args.shadow is None else next(
        (sh.get("findings") or [] for sh in review.get("shadow") or [] if sh.get("review") == args.shadow), [])
    finding = next((f for f in pool if f.get("id") == args.finding), None)
    if finding is None:
        print(f"khoros: {args.id} has no {'shadow review ' + str(args.shadow) + ' ' if args.shadow else ''}finding "
              f"{args.finding} (`khoros task show {args.id}` lists them)", file=sys.stderr)
        return 1
    # a finding of an extra review the implementer answered (S<n>-<id>): the label is that review's
    emit(root, "review.label", task_id=args.id, actor=owner_name(root), attrs={
        "finding": finding.get("shadow_id") or args.finding, "shadow": finding.get("shadow") or args.shadow, "label": args.label == "true", "note": args.note,
        "severity": finding.get("severity"), "verdict": finding.get("verdict"), "commit": review.get("commit")})
    print(f"labelled {args.id} {args.finding}" + (f" (shadow review {args.shadow})" if args.shadow else "")
          + f": {args.label}")
    return 0


def cmd_defect(args) -> int:
    from board import BoardError

    root, bb = board()
    try:
        bb.defect(args.id, args.note, owner_name(root))
    except BoardError as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    print(f"recorded a defect in {args.id}'s work (an escaped defect); `khoros revert {args.id}` undoes its landing")
    return 0


AUDIT_OVERDUE_DAYS = 7


def owner_items(bb, seen=None, now=None) -> dict:
    """What needs the owner on the board: landings the floor holds, failed landings, audits due (sampled, not
    audited; overdue after 7 days), and what landed since `khoros seen`."""
    now = time.time() if now is None else now
    out = {"waits_for_owner": [], "land_failed": [], "audits_due": [], "landed_since_seen": []}
    for t in bb.list():
        p = t["payload"]
        if t["status"] == "SUBMITTED":
            wait = p.get("owner_wait") or {}
            if wait.get("reasons") and wait.get("commit") == submitted_commit(t):
                out["waits_for_owner"].append({"id": t["id"], "reasons": wait["reasons"],
                                               "confirmed": bool(wait.get("confirmed_by"))})
            elif (p.get("land_failure") or {}).get("reason"):
                out["land_failed"].append({"id": t["id"], "reason": p["land_failure"]["reason"]})
        audit = p.get("audit") or {}
        if t["status"] == "LANDED" and audit.get("sampled") and not audit.get("result"):  # a REVERTED one: nothing
            at = p.get("landed_at") or audit.get("drawn_at") or now
            out["audits_due"].append({"id": t["id"], "landed": at,
                                      "overdue": now - at > AUDIT_OVERDUE_DAYS * 86400})
        if t["status"] == "LANDED" and (p.get("landed_at") or 0) > (seen or 0):
            out["landed_since_seen"].append(t["id"])
    return out


def cmd_review(args) -> int:
    """What needs the owner: held landings, failed landings, audits due, and what landed since `khoros seen`."""
    from flow import last_seen
    from verifier import state_dir

    import engine as eng

    root, bb = board()
    items = owner_items(bb, last_seen(state_dir(root)))
    items["landing_lost"] = [{"id": t, "merge": m, "branch": b} for t, m, b in lost_landings(root, bb)]
    items.update(eng.owner_questions(bb))  # the digest: every question at once, and what waits on them
    st = eng.status(bb, state_dir(root))
    run = st["run"]
    items["run"] = [{**run, "engine_alive": st["engine_alive"]}] if run and run["state"] in ("PAUSED", "HALTED") \
        or (run and run["state"] in eng.LIVE_STATES and not st["engine_alive"]) else []
    if getattr(args, "json", False):
        from board import JSON_VERSION
        print(json.dumps({"khoros_json": JSON_VERSION, **items}, indent=2, default=str))
        return 0
    if not any(items.values()):
        print("nothing needs you")
        return 0
    for r in items["run"]:
        print(f"run {r['id']:<11} {r['state']}{': ' + r['reason'] if r['reason'] else ''}"
              + ("" if r["engine_alive"] or r["state"] == "HALTED" else " (engine not running)")
              + "   khoros run resume")
    for x in items["questions"]:
        print(f"question        {x['id']} ({x['kind']}): {(x['question'] or x['reason'] or '')[:160]}   "
              f"khoros answer {x['id']} \"...\"")
    for x in items["parked"]:
        print(f"parked          {x['id']}: {(x['reason'] or '')[:160]}")
    for w in items["waits_for_owner"]:
        print(f"waits for you   {w['id']}: {'; '.join(w['reasons'])[:160]}   khoros land --confirm {w['id']}")
    for x in items["landing_lost"]:
        print(f"landing gone    {x['id']}: {x['merge'][:12]} is no longer on {x['branch']} (reset outside khoros); "
              f"tasks built on it are not on main")
    for f in items["land_failed"]:
        print(f"did not land    {f['id']}: {f['reason'][:160]}")
    for a in items["audits_due"]:
        when = time.strftime("%Y-%m-%d", time.localtime(a["landed"]))
        print(f"audit due       {a['id']} (landed {when}{', overdue' if a['overdue'] else ''})   "
              f"khoros audit {a['id']} ok|defect \"note\"")
    if items["landed_since_seen"]:
        print(f"landed since you last looked: {', '.join(items['landed_since_seen'])}   (then: khoros seen)")
    return 0


def split(raw, sep):
    return [x.strip() for x in (raw or "").split(sep) if x.strip()]


def cmd_task(args) -> int:
    from board import BoardError

    action = args.action
    try:
        root, bb = board(create=action == "create")
        if action in ("list", "status"):
            if getattr(args, "json", False):
                from board import JSON_VERSION, task_record
                print(json.dumps({"khoros_json": JSON_VERSION, "tasks": [task_record(t) for t in bb.list()]},
                                 indent=2, default=str))
                return 0
            return print_board(bb)
        if action in ("edit", "ready"):
            what = [n for n in ("type", "criteria", "files", "depends_on", "need", "hypothesis")
                    if getattr(args, n, None) is not None]
            if (action == "ready" or what) and refuse_agent(
                    "What a task is (its type, criteria, scope, need and readiness) is the owner's to set."):
                return 1
            if action == "ready" or what:
                bb.actor = owner_name(root)
        if action == "edit":
            opt = lambda v, sep: None if v is None else split(v, sep)  # noqa: E731
            changes = bb.edit(args.id, title=args.title, priority=args.priority, task_type=args.type,
                              depends_on=opt(args.depends_on, ","), files=opt(args.files, ","),
                              criteria=opt(args.criteria, ";"), spec=args.spec, need=args.need,
                              hypothesis=args.hypothesis)
            product_notes(root, bb.get(args.id))
            if not changes:
                print(f"{args.id}: nothing changed")
            for field, (old, new) in changes.items():
                print(f"{args.id}: {field}: {old!r} -> {new!r}")
            if bb.get(args.id)["status"] == "DRAFT":
                from board import undefined
                missing = undefined(bb.get(args.id)["payload"])
                print(f"{args.id} is a DRAFT: " + (f"it needs {' and '.join(missing)}" if missing
                                                   else f"`khoros task ready {args.id}` makes it PENDING"))
            return 0
        if action == "create":
            agent = next((m for m in AGENT_MARKERS if os.environ.get(m)), "")
            status = bb.create(args.id, args.title, priority=args.priority, task_type=args.type,
                               depends_on=split(args.depends_on, ","), files=split(args.files, ","),
                               criteria=split(args.criteria, ";"), spec=args.spec, draft=bool(agent),
                               need=args.need or None, hypothesis=args.hypothesis or None)
            product_notes(root, bb.get(args.id))
            if agent:
                print(f"created {args.id} as a DRAFT ({agent} is set: an agent proposes tasks; the owner makes them "
                      f"ready with `khoros task ready {args.id}`)")
                return 0
            print(f"created {args.id}" + ("" if status == "PENDING" else
                                          " as a DRAFT: give it --criteria and --files (khoros task edit), then "
                                          f"`khoros task ready {args.id}`"))
        elif action == "ready":
            bb.ready(args.id)
            print(f"{args.id} is PENDING: it can be claimed")
        elif action == "show":
            if getattr(args, "json", False):
                from board import JSON_VERSION, task_record
                print(json.dumps({"khoros_json": JSON_VERSION, **task_record(bb.get(args.id))}, indent=2,
                                 default=str))
            else:
                print_task(root, bb.get(args.id))
        elif action == "claim":
            worker = args.worker or git(root, "config", "user.name") or "@lead"
            bb.claim(args.id, worker, commit=git(root, "rev-parse", "HEAD") or "",
                     definition=task_definition(bb.get(args.id)))
            tier = tier_at_claim(root, bb, args.id)
            print(f"claimed {args.id} for {worker} (risk tier {tier} from its scope; the diff can lift it)")
            try:
                branch, base = integration_config(root)
                start = branch if branch and branch_sha(root, branch) else base
                print(f"  work on a branch from {start}, where landed work is: git switch -c {args.id} {start}")
            except IntegrationError as e:
                print(f"  note: it cannot land yet: {e}")
            print_task(root, bb.get(args.id))
        elif action == "submit":
            from evidence import RESULT_PATH

            here = repo_root(Path.cwd()) or root
            result_path = Path(args.result).resolve() if args.result else here / RESULT_PATH
            out = submit_work(root, bb, args.id, here, args.summary, result_path)
            if out["outcome"] not in ("landed", "waiting"):
                return 1
        elif action == "block":
            bb.block(args.id, args.question, "question", by=bb.get(args.id)["owner"] or git(root, "config", "user.name")
                     or "-", question=args.question)
            print(f"{args.id} is BLOCKED with your question; the owner answers with `khoros answer {args.id} \"...\"`"
                  f", and it is PENDING again")
        elif action == "release":
            bb.release(args.id, note=args.note)
            print(f"released {args.id}: back to PENDING" + (f" ({args.note})" if args.note else ""))
        elif action == "drop":
            bb.drop(args.id, args.reason, by=git(root, "config", "user.name") or "-", replaced_by=args.replaced_by)
            print(f"dropped {args.id}" + (f", replaced by {args.replaced_by}" if args.replaced_by else ""))
            waiting = [t["id"] for t in bb.list() if args.id in t["depends_on"]
                       and t["status"] in ("DRAFT", "PENDING", "CLAIMED")]
            if waiting:
                print(f"  still depending on it: {', '.join(waiting)} (drop them or create replacements)")
        elif action == "restore":
            print(f"restored {args.id}: back to {bb.restore(args.id)}")
            free = bb.unpark_free()
            if free:
                print(f"  unparked {', '.join(free)}")
    except (BoardError, IntegrationError) as e:
        print(f"khoros: {e}", file=sys.stderr)
        return 1
    return 0


def product_docs(root: Path) -> tuple:
    """The needs and decisions documents (product.needs, product.decisions) as committed on the base branch ->
    ({need id: text}, {decision id: text}); empty when not configured or not committed."""
    from product import ids
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
        base = integration_config(root)[1]
    except IntegrationError:
        return {}, {}
    cfg = parse_section(text, "product", SECTION_DEFAULTS["product"])
    show = lambda rel: git(root, "show", f"refs/heads/{base}:{rel}") if str(rel or "").strip() else None  # noqa
    return ids(show(cfg.get("needs"))), ids(show(cfg.get("decisions")))


def product_notes(root: Path, task: dict) -> None:
    """The advisor's code checks on a task the owner or an agent makes or edits (RFC v6 §3.7): a feature without a
    need: link warns, an unknown need warns, and a task that cites a recorded decision is flagged."""
    from product import reopens

    p = task["payload"]
    needs, decisions = product_docs(root)
    if task["task_type"] == "feature" and not p.get("need"):
        print(f"  note: {task['id']} is a feature without a need: link (`khoros task edit {task['id']} --need N-1`)")
    elif p.get("need") and needs and p["need"] not in needs:
        print(f"  note: need {p['need']} is not in the needs document (product.needs)")
    cited = reopens({"title": task["title"], "criteria": p.get("acceptance_criteria"),
                     "hypothesis": p.get("hypothesis")}, decisions)
    if cited:
        print(f"  flag: {task['id']} cites recorded decision(s) {', '.join(cited)} (product.decisions): does it reopen "
              "one? That is the owner's call")


def submit_work(root: Path, bb, tid: str, here, summary: str, result_path: Path, token=None, head=None) -> dict:
    """Submit the commit checked out in `here` through the two-stage gate, then land it: the owner's `khoros
    submit`. The run engine calls the two halves itself (evidence_for, then its review phases, then
    land_submitted). -> {"outcome": landed | waiting | refused | blocked | land_failed | stopped, "reason"}. A
    definition that changed since the claim raises BoardError."""
    if head is None:  # the owner's submit: the commit checked out here
        head = git(here, "rev-parse", "HEAD")
    if here is not None and git(here, "status", "--porcelain", "--untracked-files=no"):
        print(f"khoros: note: uncommitted changes are not part of the submit; the gate judges {head[:12]}")
    out = evidence_for(root, bb, tid, head, result_path, token)
    if out["outcome"] != "pass":
        return out
    return land_submitted(root, bb, tid, out["verdict"], summary, token)


def evidence_for(root: Path, bb, tid: str, head: str, result_path: Path, token=None) -> dict:
    """Stage 1 of the gate on `head`, and the task's tier at submit (RFC v6 §3.2: from the real diff and the
    verdict; it never goes down). A blocked verdict blocks the task. token: the engine's lease (compare-and-swap
    on every board write). -> {"outcome": pass | refused | blocked | stopped, "reason", "verdict", "tier"}."""
    from board import NO_LANDING, BoardError

    task = bb.get(tid)
    if task["status"] not in ("CLAIMED", "SUBMITTED"):
        raise BoardError(f"'{tid}' is {task['status']}, not CLAIMED or SUBMITTED")
    if token is not None and task["lease_token"] != token:
        raise BoardError(f"'{tid}': lease {token} is stale: nothing submitted")
    if task["task_type"] in NO_LANDING:
        raise BoardError(f"'{tid}' is a {task['task_type']}: it never lands (its findings go on the task)")
    claimed = task["payload"].get("claimed_definition")
    if claimed and claimed != task_definition(task):
        raise BoardError(f"'{tid}' is not the task that was claimed (type, criteria or scope changed "
                         f"since: {claimed} -> {task_definition(task)}): release it and claim it again")
    verdict = evidence_stage(root, bb, tid, head, result_path, worker=token is not None)
    from verifier import commands_aborted

    if commands_aborted():  # the run engine stops: its test runs were killed, so this verdict means nothing
        return {"outcome": "stopped", "reason": "the run engine stopped during the evidence stage"}
    print_verdict(verdict)
    tier = tier_at_submit(root, bb, tid, verdict, token)
    print(f"  tier {tier}: " + "; ".join((bb.get(tid)["payload"].get("tier_reasons") or [])[:4]))
    if verdict["outcome"] == "blocked":
        kinds = [b["check"] for b in verdict["blocks"] if b["check"] in ("honesty", "harness_tampering",
                                                                          "incomplete", "untested",
                                                                          "criteria_tests")]
        reason = "; ".join(f"{b['check']}: {b['reason']}" for b in verdict["blocks"])
        bb.block(tid, reason[:2000], kinds[0] if kinds else "gate", by="khoros", token=token)
        print(f"khoros: {tid} is BLOCKED by the gate ({', '.join(dict.fromkeys(kinds))}): the owner "
              f"answers with `khoros answer {tid} \"...\"`", file=sys.stderr)
        return {"outcome": "blocked", "reason": reason, "verdict": verdict, "tier": tier}
    if verdict["outcome"] == "refused":
        print("khoros: the gate refused the submit; fix what it lists and submit again (the task was not "
              "changed)", file=sys.stderr)
        return {"outcome": "refused", "reason": "; ".join(f"{b['check']}: {b['reason']}"
                                                          for b in verdict["blocks"])[:2000],
                "verdict": verdict, "tier": tier}
    return {"outcome": "pass", "reason": "", "verdict": verdict, "tier": tier}


def land_submitted(root: Path, bb, tid: str, verdict: dict, summary: str, token=None) -> dict:
    """The task is SUBMITTED with stage 1's verdict, then stage 2 lands it. -> {"outcome": landed | waiting |
    land_failed, "reason"}."""
    from board import BoardError

    again = bb.submit(tid, summary, submission_record(verdict), result=verdict.get("result"),
                      risk_lift=verdict["risk_lift"], token=token)
    print(f"{'resubmitted' if again else 'submitted'} {tid}; landing it")
    try:
        result = land_task(root, bb, tid, stage1=verdict)
    except (IntegrationError, BoardError) as e:
        try:
            bb.land_failed(tid, str(e), token=token)
        except BoardError:
            pass
        print(f"khoros: submitted, but not landed: {e}. Fix it and submit again (or `khoros land "
              f"{tid}` to retry as it is).", file=sys.stderr)
        return {"outcome": "land_failed", "reason": str(e)}
    report_landing(tid, result)
    return {"outcome": "waiting" if result.get("waiting") else "landed", "reason": "; ".join(result.get("waiting") or [])}


def print_board(bb) -> int:
    tasks = bb.list()
    if not tasks:
        print("no tasks")
        return 0
    counts = {}
    for t in tasks:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    print("  ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    width = min(60, max(len(t["title"]) for t in tasks))
    for t in tasks:
        if t["status"] in ("LANDED", "DROPPED") and not getattr(bb, "show_all", False):
            continue
        deps = ",".join(t["depends_on"]) or "-"
        p = t["payload"]
        status = t["status"]
        if status == "SUBMITTED":
            status += "+waits for owner" if (p.get("owner_wait") or {}).get("reasons") else \
                "+land failed" if p.get("land_failure") else ""
        print(f"{t['id']:<10} {status:<26} {t['priority']:<3} {t['task_type']:<9} "
              f"{t['title'][:width]:<{width}}  deps: {deps}  owner: {t['owner'] or '-'}")
    for t in tasks:  # LANDED rows are not listed: a revert that did not finish must still show
        if t["status"] == "LANDED" and t["payload"].get("revert_intent"):
            print(revert_pending_note(t["id"]))
    return 0


def revert_pending_note(tid: str) -> str:
    """A LANDED task with a revert intent: its revert ran and did not record its end (still running, or its
    process ended between the branch move and the board record: its code may be gone from the branch)."""
    return f"{tid}: revert in progress or interrupted: run `khoros revert {tid}`"


def print_task(root: Path, t: dict) -> None:
    from board import undefined

    p = t["payload"]
    print(f"{t['id']}: {t['title']}")
    print(f"  status {t['status']}, {t['priority']} {t['task_type']}, owner {t['owner'] or '-'}, "
          f"deps {', '.join(t['depends_on']) or '-'}")
    if t["status"] == "LANDED" and p.get("revert_intent"):
        print("  " + revert_pending_note(t["id"]))
    if t["status"] == "DRAFT":
        missing = undefined(p)
        print("  draft: " + (f"needs {' and '.join(missing)}" if missing else f"`khoros task ready {t['id']}`"))
    if p.get("spec_path"):
        print(f"  spec: {p['spec_path']}")
    if p.get("need") or p.get("hypothesis"):
        print(f"  need: {p.get('need') or '-'}" + (f"; hypothesis: {p['hypothesis']}" if p.get("hypothesis") else ""))
    if p.get("batch") or p.get("criteria_by"):
        print(f"  batch of brief {p.get('batch') or '-'}; criteria by {p.get('criteria_by') or 'owner'}")
    if p.get("reopens"):
        print(f"  cites recorded decision(s) {', '.join(p['reopens'])}: does it reopen one? (the owner decides)")
    for a in p.get("advice") or []:
        print(f"  advice {t['id']}:{a['id']} [{a['status']}] {a['kind']} ({a['confidence']}): {a['claim'][:200]}"
              f"\n    source {a['source']}:{a['line']}: \"{a['quote'][:160]}\""
              + (f"\n    {a['status']} by {a.get('by')}: {a.get('reason')}" if a.get("reason") else ""))
    if t["task_type"] == "brief":
        print_brief(t)
    criteria = p.get("acceptance_criteria") or []
    if criteria:
        print("  acceptance criteria:")
        for c in criteria:
            print(f"    [ ] {c}")
    files = p.get("scope_files") or []
    if files:
        print(f"  scope: {', '.join(files)}")
        base = p.get("claimed_commit")
        if base and t["status"] == "CLAIMED":
            changed = split(git(root, "diff", "--name-only", base) or "", "\n")
            outside = [f for f in changed if not f.startswith(".harness/")  # Khoros's own state
                       and not any(f == s or f.startswith(s.rstrip("/") + "/") for s in files)]
            if outside:
                print(f"  changed outside the declared scope: {', '.join(outside[:8])}")
    for fb in p.get("feedback") or []:
        print(f"  review feedback (Khoros 5): {fb.get('text')}")
    for rn in p.get("release_notes") or []:
        print(f"  released by {rn.get('by') or '-'}: {rn.get('text')}")
    if t["status"] == "DROPPED" and p.get("dropped"):
        d = p["dropped"]
        print(f"  dropped by {d.get('by') or '-'}: {d.get('reason')}" +
              (f" (replaced by {d['replaced_by']})" if d.get("replaced_by") else ""))
    for l in p.get("landings") or []:
        state = f"reverted by {l['reverted'][:12]}" if l.get("reverted") else "landed"
        print(f"  {state}: {l.get('commit', '')[:12]} merged into {l.get('branch')} at {l.get('merge', '')[:12]}")
    if t["status"] == "SUBMITTED":
        wait = p.get("owner_wait") or {}
        if wait.get("reasons"):
            print(f"  waits for the owner: {'; '.join(wait['reasons'])}" +
                  (f" (confirmed by {wait['confirmed_by']})" if wait.get("confirmed_by") else
                   f"; the owner runs `khoros land --confirm {t['id']}`"))
        elif (p.get("land_failure") or {}).get("reason"):
            print(f"  not landed: {p['land_failure']['reason']}")
    if t["status"] == "REVERTED" and p.get("reverted"):
        r = p["reverted"]
        print(f"  reverted by {r.get('by') or '-'}: {r.get('reason')}" +
              (f" (along with {r['collateral_of']})" if r.get("collateral_of") else "") +
              f"; `khoros task restore {t['id']}` reopens it")
    audit = p.get("audit") or {}
    if audit.get("sampled") or audit.get("result"):
        res = audit.get("result")
        print(f"  audit: {res['verdict'] + ' (' + res['note'] + ')' if res else 'due'}")
    for d in p.get("defects") or []:
        print(f"  defect found in use: {d.get('note')}")
    if t["status"] == "BLOCKED" and p.get("blocked"):
        b = p["blocked"]
        print(f"  blocked ({b.get('kind')}) by {b.get('by') or '-'}: {b.get('question') or b.get('reason')}; the owner "
              f"answers with `khoros answer {t['id']} \"...\"`")
    for a in p.get("answers") or []:
        print(f"  answered by {a.get('by') or '-'}: {a.get('text')}")
    for r in p.get("risk_lift") or []:
        print(f"  risk lifted: {r}")
    for i in ((p.get("last_result") or {}).get("result") or {}).get("not_done") or []:
        if isinstance(i, dict):
            print(f"  not done: {i.get('what')}" + (f" (follow-up: {i['task']})" if i.get("task") else ""))
    if p.get("tier"):
        print(f"  risk tier {p['tier']}: " + "; ".join((p.get("tier_reasons") or [])[:5]))
    if (p.get("approach") or {}).get("choice"):
        print(f"  approach: {p['approach']['choice']} ({p['approach'].get('why')})")
    review = p.get("review") or {}
    if review.get("outcome"):
        print(f"  review: {review['outcome']} on {str(review.get('commit') or '')[:12]}")
        for f in review.get("findings") or []:
            print(f"    {f['id']} {f['severity']} {f['file']}:{f['line']}: {f['claim'][:160]}"
                  + (f" -> {(f.get('answer') or {}).get('action')}, {f['verdict']} ({f.get('by')})"
                     if f.get("verdict") else ""))
        for sh in review.get("shadow") or []:
            got = sh.get("findings")
            print(f"    shadow review {sh['review']}: " + ("failed" if got is None else f"{len(got)} finding(s)")
                  + "".join(f"\n      {f['id']} {f['severity']} {f['file']}:{f['line']}: {f['claim'][:140]}"
                            for f in got or []))
        if review.get("follow_up"):
            print(f"    {len(review['follow_up'])} low finding(s) of the extra reviews: the DRAFT {t['id']}-low once it lands")
        if review.get("findings") or any(sh.get("findings") for sh in review.get("shadow") or []):
            print(f"    label each finding true or false: `khoros label {t['id']} <finding> true|false [--shadow N]`")
    if p.get("migration"):
        m = p["migration"]
        print(f"  migrated from {m.get('from')}: {m.get('note')}")
    if p.get("previous_results"):
        print(f"  submitted {len(p['previous_results']) + 1} time(s)")


def ledger_row(root: Path):
    """The ledger: its size, and board events it lacks (a failed write, or history not yet backfilled)."""
    try:
        records, _, bb, missing = flow_inputs(root)
    except Exception as e:  # doctor reports, it does not crash
        return False, "ledger", f"cannot be read ({e})"
    from ledger import ledger_path

    detail = f"{len(records)} line(s) in {ledger_path(root)}"
    if bb is None:
        return True, "ledger", detail
    around = bb.unrecorded_writes(records)
    if around["tasks"] or around["meta"]:
        return False, "ledger", (f"{detail}; the board was written around khoros (rows differ from what the ledger "
                                 f"recorded): " + ", ".join(around["tasks"][:8] + around["meta"]))
    if missing:
        return False, "ledger", f"{detail}; {missing} board event(s) missing: run `khoros ledger backfill`"
    return True, "ledger", detail + "; every board event is in it"


def lost_landings(root: Path, bb) -> list:
    """LANDED tasks whose recorded landing is in neither the branch it landed on nor the base (that branch was
    reset or recreated outside khoros): [(task id, merge, branch)]. Their dependents build on work that is gone."""
    from board import landed

    try:
        base = integration_config(root)[1]
    except IntegrationError:
        return []
    base_sha, out = branch_sha(root, base), []
    for t in bb.list():
        l = landed(t)
        if not l or not l.get("merge"):
            continue
        tip = branch_sha(root, l.get("branch") or base)
        if not any(x and is_ancestor(root, l["merge"], x) for x in (tip, base_sha)):
            out.append((t["id"], l["merge"], l.get("branch") or base))
    return out


def landing_row(root: Path):
    """doctor's line about where tasks land: the recorded base, and landings that are no longer there."""
    from board import Board, BoardError

    try:
        branch, base = integration_config(root)
        bb = Board(root)
    except (IntegrationError, BoardError) as e:
        return False, "landing", str(e)
    try:
        lost = lost_landings(root, bb)
        pending = [t["id"] for t in bb.list() if t["status"] == "LANDED" and t["payload"].get("revert_intent")]
    finally:
        bb.db.close()
    if pending:
        return False, "landing", "; ".join(revert_pending_note(t) for t in pending)
    if lost:
        return False, "landing", (f"{len(lost)} LANDED task(s) whose landing is not on {lost[0][2]} any more "
                                  f"({', '.join(t for t, _, _ in lost[:6])}): it was reset outside khoros; restore "
                                  f"it, or revert those tasks")
    return True, "landing", f"on {branch + ' (main follows it)' if branch else base}; base {base} (recorded)"


def foreign_commits(root: Path, bb, anchor: str) -> list:
    """The audit of the base branch (RFC v6 §3.4): commits on it after `anchor` (its tip when the owner started or
    resumed the run) that khoros did not make: neither a landing's merge, nor a revert, nor a clean sync of the base.
    -> ["<sha> <subject>", ...]; one line when the anchor itself is gone (the branch was reset or rewritten)."""
    branch, base = integration_config(root)
    tip = branch_sha(root, base)
    if not tip or not anchor or tip == anchor:
        return []
    if git(root, "cat-file", "-e", f"{anchor}^{{commit}}") is None or not is_ancestor(root, anchor, tip):
        return [f"{base} no longer contains {anchor[:12]}, where the run started (reset or rewritten)"]
    known = set()
    for t in bb.list():
        for l in t["payload"].get("landings") or []:
            known.update(x for x in (l.get("merge"), l.get("reverted")) if x)
    out = []
    for sha in split(git(root, "rev-list", "--first-parent", "--reverse", f"{anchor}..{tip}") or "", "\n"):
        if sha in known or (branch and khoros_sync(root, sha, tip)):
            continue
        out.append(f"{sha[:12]} {git(root, 'log', '-1', '--format=%an: %s', sha) or ''}"[:200])
    return out


def sandbox_row(root: Path):
    """doctor's line about the run engine's OS sandbox (engine.sandbox as committed on the base)."""
    import sandbox
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        text = ""
    cfg = parse_section(text, "engine", SECTION_DEFAULTS["engine"])
    mode, note = sandbox.mode(cfg)
    if mode == "bwrap":
        problem = (sandbox.vet_allowlist(root, state_dir(root), cfg, [])
                   or sandbox.overlay_problem(state_dir(root), cfg))
        if problem:
            return False, "run engine sandbox", problem
        hidden = sandbox.hidden_path_dirs(os.environ.get("PATH", ""), cfg)
        walk: list = []
        sandbox.hidden_places(state_dir(root), Path(os.path.expanduser("~")).resolve(), walk)
        setup = "; ".join([*walk, sandbox.setup_note(root, parse_verify_config(text))]).strip("; ")
        return True, "run engine sandbox", (
            "bubblewrap: workers and gate test runs write only their worktrees and see your home only where "
            "engine.sandbox_readable lists it" + (f"; PATH folders they do not see: {', '.join(hidden)}" if hidden else "")
            + (f"; {setup}" if setup else ""))
    return False, "run engine sandbox", note


def run_audit_row(root: Path):
    """doctor's line about the audit of the base branch since the current run's anchor, or None without a run."""
    from board import Board, BoardError

    try:
        bb = Board(root)
    except BoardError:
        return None
    try:
        run = bb.current_run()
        if run is None or not run["data"].get("base_anchor"):
            return None
        try:
            lock = integration_lock(root, timeout=0).__enter__()
        except IntegrationError:  # a landing moved the branch and records its merge now: read it afterwards
            return True, "audit of the base branch", "landing in progress: run doctor again in a moment"
        try:
            found = foreign_commits(root, bb, run["data"]["base_anchor"])
        except IntegrationError as e:
            return False, "audit of the base branch", str(e)
        finally:
            lock.__exit__(None, None, None)
    finally:
        bb.db.close()
    if found:
        return False, "audit of the base branch", (f"{len(found)} commit(s) since run {run['id']} started that khoros "
                                                   f"did not make: {'; '.join(found[:3])}. `khoros run resume` "
                                                   f"accepts the branch as it is")
    return True, "audit of the base branch", f"every commit since run {run['id']} started was made by khoros"


def board_schema_row(root: Path):
    """doctor's line about the task board's schema, or None when there is no board."""
    import sqlite3

    from board import SCHEMA_VERSION, has_board, main_checkout

    path = main_checkout(root) / ".harness" / "blackboard.db"
    if not has_board(root):
        return None
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
        finally:
            db.close()
    except sqlite3.Error as e:
        return False, "task board", f"cannot read {path}: {e}"
    if version == SCHEMA_VERSION:
        return True, "task board", f"schema v{version}"
    if version == 7:
        return True, "task board", "schema v7 (the run engine's tables are added on first use: schema v8)"
    if version < SCHEMA_VERSION:
        return False, "task board", (f"{'Khoros 5' if version == 0 else f'v{version}'} schema: run `khoros migrate` "
                                     f"(`--dry-run` first shows what it does)")
    return False, "task board", f"schema v{version}, newer than this Khoros (v{SCHEMA_VERSION}): update Khoros"


def migration_blockers(root: Path, tasks: list, in_main) -> dict:
    """What `khoros migrate` refuses without --force: claimed tasks (a Khoros 5 worker still running could not
    reach the board), and approved landings not on main yet (RFC v6 §6: one final verified promote first)."""
    from board import active_landings

    return {"claimed": [t["id"] for t in tasks if t["status"] == "CLAIMED"],
            "unpromoted": [t["id"] for t in tasks if t["status"] == "COMPLETED"
                           and any(not in_main(l.get("merge") or "") for l in active_landings(t))]}


def cmd_migrate(args) -> int:
    """Convert .harness/blackboard.db (Khoros 5, or v6) to the v7 schema, keeping a backup beside it."""
    import sqlite3

    from board import SCHEMA_VERSION, BoardError, main_checkout, migrate_board, read_old_board
    from ledger import append, board_record, ledger_path

    root = repo_root(Path.cwd())
    if root is None:
        print("khoros migrate: not inside a git repository", file=sys.stderr)
        return 1
    path = main_checkout(root) / ".harness" / "blackboard.db"
    if not path.exists():
        print(f"khoros migrate: no board at {path}; nothing to do")
        return 0
    base = args.base or default_base(root)  # the owner's migration records the base branch on the board
    if not base or not branch_sha(root, base):
        print(f"khoros migrate: {'no branch ' + base if base else 'cannot tell the base branch (main and master both exist, or neither)'}: "
              f"name it with `khoros migrate --base <branch>`", file=sys.stderr)
        return 1
    branch = str(parse_verify_config(committed_config_text(root, base) or "").get("integration_branch") or "").strip()
    branch = "" if branch == base else branch
    base_sha = branch_sha(root, base)

    def in_main(sha: str) -> bool:
        return bool(base_sha and sha) and is_ancestor(root, sha, base_sha)

    def refusals(tasks) -> list:
        blockers = migration_blockers(root, tasks, in_main)
        messages = []
        if blockers["claimed"]:
            messages.append(f"{len(blockers['claimed'])} task(s) CLAIMED ({', '.join(blockers['claimed'][:6])}): a "
                            f"Khoros 5 worker still running could not reach the board afterwards. Release them, or "
                            f"stop those workers and run with --force (they become PENDING, \"released by "
                            f"migration\").")
        if blockers["unpromoted"]:
            messages.append(f"{len(blockers['unpromoted'])} approved task(s) landed on {branch or 'the integration branch'}"
                            f" but are not on {base} ({', '.join(blockers['unpromoted'][:6])}): move {base} "
                            f"through them first with one final verified promote, using the Khoros 5.2 you run now "
                            f"(`khoros promote` in your terminal), then migrate. With --force they become LANDED and "
                            f"{base} follows {branch} at the next landing.")
        return messages

    def check() -> None:  # inside the migration's write transaction: nobody claims in between
        messages = refusals(read_old_board(path)[1])
        if messages and not args.force:
            raise BoardError("\nkhoros migrate: ".join(messages))

    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        version, tasks = read_old_board(path)
        if version == 7:  # an additive step the board makes itself on open
            from board import Board
            Board(root).db.close()
            version = SCHEMA_VERSION
        if version == SCHEMA_VERSION:
            print(f"khoros migrate: {path} is a v{SCHEMA_VERSION} board already; nothing to do")
            return 0
        messages = refusals(tasks)
        if args.dry_run:
            work = Path(tempfile.mkdtemp(prefix="khoros-migrate-"))
            try:
                copy = work / "blackboard.db"
                src, dst = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True), sqlite3.connect(str(copy))
                src.backup(dst)
                src.close()
                dst.close()
                report = migrate_board(copy, work / "backup.db", in_main)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        else:
            backup = path.with_name(f"blackboard.v{5 if version == 0 else version}-{stamp}.db")
            report = migrate_board(path, backup, in_main, check, base=base)
            ids = {t["id"] for t in tasks}
            append(ledger_path(root), [board_record(e["seq"], e["ts"], e["task_id"], e["kind"], e["actor"],
                                                    e["trace_id"], e["data"], ids)
                                       for e in report["migration_events"]])
    except (BoardError, sqlite3.Error) as e:
        print(f"khoros migrate: {e}", file=sys.stderr)
        return 1
    print(f"{'would migrate' if args.dry_run else 'migrated'} {report['tasks']} task(s) and {report['events']} "
          f"event(s) from the v{report['from_version']} to the v{SCHEMA_VERSION} schema; every task and event was "
          f"read back and matched, and every state was mapped as RFC v6 §6 says")
    for change, n in report["states"].items():
        print(f"  {n:>4}  {change}")
    if args.dry_run:
        for m in messages:
            print(f"  without --force it would refuse: {m}")
    if report["normalised"]:
        print(f"  {len(report['normalised'])} older task(s) got their missing fields filled from the v5 columns, "
              f"e.g. {next(iter(report['normalised']))}: {', '.join(next(iter(report['normalised'].values())))}")
    if report["dropped_tables"]:
        print(f"  dropped unused Khoros 3 tables: {', '.join(report['dropped_tables'])}")
    if report["kept_tables"]:
        print(f"  kept tables khoros does not know: {', '.join(report['kept_tables'])}")
    if not args.dry_run:
        print(f"  backup: {backup}  (to go back: stop khoros, copy it over {path.name}, use the Khoros it came from)")
        print(f"  base branch: {base} (recorded: tasks land {'on ' + branch + ', which ' + base + ' follows' if branch else 'there'})")
        print("  Khoros 5.x and scripts reading the tables directly now fail on this board; read it with "
              "`khoros status --json` (khoros_json 2: v7 states, no approval)")
    return 0


def flow_branches(root: Path) -> list:
    """The branches whose history counts as landed work: the integration branch and its base."""
    try:
        branch, base = integration_config(root)
    except IntegrationError:
        return ["main"]
    return [b for b in (branch, base) if b]


def flow_inputs(root: Path):
    """-> (ledger records, state dir, board or None, board events missing from the ledger)."""
    from board import Board, BoardError, has_board
    from ledger import ledger_path, missing_board_events, read
    from verifier import state_dir

    try:  # only an existing board: reading must not create one
        bb = Board(root) if has_board(root) else None
    except BoardError:
        bb = None
    return read(ledger_path(root)), state_dir(root), bb, (missing_board_events(root, bb) if bb else 0)


def cmd_stats(args) -> int:
    from flow import compute as flow_compute, format_flow, live_stalls
    from stats import compute, format_stats
    from verifier import load_section

    root = repo_root(Path.cwd())
    if root is None:
        print("khoros stats: not inside a git repository", file=sys.stderr)
        return 1
    sd = Path(git(root, "rev-parse", "--absolute-git-dir") or root / ".git") / "khoros"
    data = compute(root, sd, days=args.days)
    records, state, bb, missing = flow_inputs(root)
    data["flow"] = flow_compute(records, days=args.days, root=root, branches=flow_branches(root), cache_dir=state)
    if bb is not None:  # product-lite (RFC v6 P4): what its decision reads
        from product import stats as product_stats
        data["product"] = product_stats(bb.list(), product_docs(root)[0])
        from prototype import stats as prototype_stats
        data["prototype"] = prototype_stats(bb.list(), prototype_triggers(root))
    stalled, _ = live_stalls(root, records, load_section(root, "run")["stall_minutes"])
    data["flow"]["stalled"], data["flow"]["ledger_missing"] = stalled, missing
    if args.json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(format_stats(data, root.name))
        print(format_flow(data["flow"], stalled, missing))
        if data.get("product") and (data["product"]["briefs"] or data["product"]["features"]):
            from product import format_stats as product_format
            print(product_format(data["product"]))
        if data.get("prototype") and (data["prototype"]["prototyped"] or data["prototype"]["ui_landed"]):
            from prototype import format_stats as prototype_format
            print(prototype_format(data["prototype"]))
    return 0


def cmd_ledger(args) -> int:
    from ledger import backfill, ledger_path, read

    root, bb = board()
    if args.ledger_action == "backfill":
        added = backfill(root, bb, flow_branches(root))
        print(f"khoros ledger: added {added['total']} line(s) to {ledger_path(root)} (board {added['board']}, "
              f"gate {added['gate']}, git {added['git']}); lines already there are skipped")
        return 0
    from flow import Transcripts, replay, transcript_dirs
    from ledger import epoch
    from verifier import load_section

    records = read(ledger_path(root))
    start, end = epoch(args.since), epoch(args.until) if args.until else time.time()
    if start is None or end is None:
        print("khoros ledger replay: --since/--until take an ISO time, e.g. 2026-12-05T12:00", file=sys.stderr)
        return 1
    dirs = [Path(d) for d in args.transcripts] if args.transcripts else transcript_dirs(root)
    tx = Transcripts(dirs, {r["task_id"] for r in records if r.get("task_id")}, full=True)
    minutes = args.stall_minutes or load_section(root, "run")["stall_minutes"]
    out = replay(records, start, end, args.step, minutes, tx)
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0
    print(f"khoros ledger replay: {out['from']} to {out['to']}, every {args.step:g} min, stall after {minutes:g} min "
          f"({sum(len(v) for v in tx.files.values())} transcript file(s) attributed to tasks)")
    for s in out["stalls"]:
        print(f"  STALLED {s['id']:<12} alert {s['first_alert']} .. {s['last_alert']}, idle since {s['idle_since']}"
              f" (up to {s['max_idle_h']} h; {s['source']})")
    if not out["stalls"]:
        print("  no stalls")
    peak = out["review_queue_peak"]
    print(f"  review queue peak: {peak['size']} task(s) at {peak['at']}")
    lw = out["longest_review_wait"]
    if lw["id"]:
        print(f"  longest single wait in review: {lw['id']}, {lw['hours']} h ({lw['from']} to {lw['to']})")
    return 0


def refresh_dashboard(root: Path) -> Path:
    from dashboard import write_dashboard

    records, state, bb, missing = flow_inputs(root)
    try:
        return write_dashboard(root, records, state, bb, missing)
    finally:
        if bb is not None:
            bb.db.close()


# commands that can change what the dashboard shows: it is written again after them, once it exists
DASHBOARD_AFTER = ("task", "land", "revert", "audit", "defect", "label", "answer", "seen", "base", "run", "spec",
                   "advice", "prototype", "migrate")


def keep_dashboard_fresh(command: str) -> None:
    """After a command that may change the board: write the dashboard again when the owner uses it (it exists).
    Never a worker's command, and never a reason for the command to fail."""
    if command not in DASHBOARD_AFTER or os.environ.get("KHOROS_WORKER"):
        return
    try:
        from verifier import state_dir

        root = repo_root(Path.cwd())
        if root is not None:
            from board import main_checkout

            root = main_checkout(root)
            if (state_dir(root) / "dashboard.html").is_file():
                refresh_dashboard(root)
    except Exception:  # noqa: BLE001 - the command did its work
        pass


def cmd_dashboard(args) -> int:
    root = repo_root(Path.cwd())
    if root is None:
        print("khoros dashboard: not inside a git repository", file=sys.stderr)
        return 1
    path = refresh_dashboard(root)
    print(f"khoros dashboard: {path}")
    if args.open:
        opener = shutil.which("xdg-open") or shutil.which("open")
        if opener:
            subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            print("khoros dashboard: no xdg-open or open here; open the file in a browser", file=sys.stderr)
    return 0


def engine_ops(root: Path) -> dict:
    """What the run engine needs from the CLI: the gate is the one `khoros submit` runs."""
    from board import Board
    from verifier import parse_section, SECTION_DEFAULTS

    def config(section):
        text = base_config_text(root) or ""
        if section == "verify":
            return parse_verify_config(text)
        return parse_section(text, section, SECTION_DEFAULTS[section])

    def target():
        branch, base = integration_config(root)
        name = branch if branch and branch_sha(root, branch) else base
        return name, branch_sha(root, name)

    def foreign(anchor):
        """None while a landing or revert holds the integration lock: it moved the branch and has not recorded
        its merge on the board yet (the audit then runs again the next tick)."""
        try:
            lock = integration_lock(root, timeout=0).__enter__()
        except IntegrationError:
            return None
        bb = Board(root)
        try:
            return foreign_commits(root, bb, anchor)
        finally:
            bb.db.close()
            lock.__exit__(None, None, None)

    def selftest():
        from selftest import run_selftest

        report = run_selftest()
        from ledger import emit
        emit(root, "gate.selftest", actor="khoros", attrs={
            "catch_rate": report["catch_rate"], "per_check": report["per_check"],
            "regressions": report["regressions"], "cases": {r["name"]: r["caught"] for r in report["cases"]}})
        return report

    def dashboard():
        refresh_dashboard(root)

    def checkout():
        return checkout_dirty(root, target()[0])

    return {"dashboard": dashboard, "checkout": checkout, "board": lambda: Board(root), "git": git, "target": target, "config": config, "selftest": selftest,
            "foreign": foreign, "target_tip": lambda: branch_sha(root, integration_config(root)[1]) or "",
            "version": this_version, "definition": task_definition, "open_tasks": open_task_ids,
            "prepare": lambda wt: prepare_worktree(root, wt, trusted_config(root)),
            "refs": lambda: {n: branch_sha(root, n) for n in integration_config(root) if n},
            "evidence": lambda bb, tid, head, result_path, token: evidence_for(root, bb, tid, head, result_path,
                                                                               token),
            "land": lambda bb, tid, verdict, summary, token: land_submitted(root, bb, tid, verdict, summary, token),
            "recover_landing": lambda bb, tid: recover_landing(root, bb, tid),
            "recover_revert": lambda bb, tid: recover_revert(root, bb, tid),
            "claim_tier": lambda bb, tid, token: tier_at_claim(root, bb, tid, token),
            "precheck": lambda task, head, result, accepted=None: report_check(
                root, head, target()[1] or "", task["payload"].get("acceptance_criteria") or [],
                task["task_type"], result, worker=True, accepted=accepted)}


def sandbox_check(root: Path):
    """The run engine's sandbox mode from the base's committed config -> (mode, note); mode "" refuses the run."""
    import sandbox
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        text = ""
    cfg = parse_section(text, "engine", SECTION_DEFAULTS["engine"])
    mode, note = sandbox.mode(cfg)
    problem = sandbox.overlay_problem(state_dir(root), cfg) if mode == "bwrap" else ""
    return ("", problem) if problem else (mode, note)


def base_tip(root: Path) -> str:
    try:
        return branch_sha(root, integration_config(root)[1]) or ""
    except IntegrationError:
        return ""


def start_engine(root: Path, state: Path, run_id: str, bb):
    """Spawn the detached engine (under a systemd watchdog unless engine.watchdog is off) -> (pid, unit)."""
    import engine as eng
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        text = ""
    watchdog = str(parse_section(text, "engine", SECTION_DEFAULTS["engine"])["watchdog"])
    pid, unit = eng.spawn([sys.executable, str(SELF), "run", "_engine", run_id], state, run_id, watchdog=watchdog,
                          cwd=root)
    data = {"unit": unit}
    cfg = parse_section(text, "engine", SECTION_DEFAULTS["engine"])
    if unit and str(cfg["on_boot"]).strip().lower() != "off":
        eng.write_boot_unit([sys.executable, str(SELF), "run", "_recover", run_id], run_id, root)
        data["boot_needs"] = eng.boot_needs(dict(os.environ), [str(x) for x in cfg.get("pass_env") or []])
    bb.run_set(run_id, **({"pid": pid} if pid else {}), data=data)
    return pid, unit


def recover_run(root: Path, state: Path, run_id: str, bb) -> int:
    """`khoros run _recover <run>`, from the run's boot unit at the owner's login: a run whose engine went down with
    the machine goes on from the board, as after a crash (the base branch is audited against its old anchor, not
    accepted as it is), and the owner is told. It only tells them when engine.on_boot says so, the environment lacks
    what the run was started with, or it was brought back BOOT_RESUMES times already."""
    import engine as eng
    from ledger import emit
    from verifier import SECTION_DEFAULTS, parse_section

    run = bb.current_run()
    if run is None or run["id"] != run_id or not eng.cut_short(run):
        eng.forget_boot_unit(run_id)
        return 0
    if eng.engine_running(state):
        return 0
    if run["state"] == "STOPPING" and not run["data"].get("shutdown"):  # the owner's stop, cut short: finish it
        start_engine(root, state, run_id, bb)
        return 0
    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        text = ""
    on_boot = str(parse_section(text, "engine", SECTION_DEFAULTS["engine"])["on_boot"]).strip().lower()
    tries = int(run["data"].get("boot_resumes") or 0)
    missing = [k for k in run["data"].get("boot_needs") or [] if not os.environ.get(k)]
    why = ("engine.on_boot is " + on_boot if on_boot != "resume" else
           f"this login's environment lacks {', '.join(missing)}" if missing else
           f"it was brought back {tries} times already" if tries >= eng.BOOT_RESUMES else "")
    if not why and not bb.run_set(run_id, expect=(run["state"],), data={"boot_resumes": tries + 1, "shutdown": False},
                                  **({"state": "RUNNING", "reason": ""} if run["data"].get("shutdown") else {})):
        return 0  # the owner stopped or resumed it meanwhile
    if why:
        said = f"the machine restarted under it and it waits: {why}. `khoros run resume` goes on from the board"
    else:
        start_engine(root, state, run_id, bb)
        said = "the machine restarted under it; it goes on from the board. `khoros run status`"
    how = eng.notify_owner(f"Khoros run {run_id}", said, str(parse_section(text, "run", SECTION_DEFAULTS["run"])
                                                             .get("notify") or ""), wait=90)
    emit(root, "engine.recovered", actor="khoros", attrs={"run": run_id, "resumed": not why, "why": why, "via": how})
    print(f"khoros run {run_id}: {said}")
    return 0


def cmd_run(args) -> int:
    """`khoros run [--mode technical] [ids...]`: start the detached run engine; `run status|stop|resume`."""
    import engine as eng
    from board import BoardError
    from verifier import state_dir

    root = repo_root(Path.cwd())
    if root is None:
        print("khoros run: not inside a git repository", file=sys.stderr)
        return 1
    state = state_dir(root)
    words = list(args.ids)
    action = words[0] if words and words[0] in ("status", "stop", "resume", "_engine", "_recover") else "start"
    root, bb = board(root, create=action == "start" and not run_marker())
    if action == "_engine":  # the detached process itself
        run_id = words[1]
        e = eng.Engine(root, state, run_id, engine_ops(root), tick=float(os.environ.get("KHOROS_ENGINE_TICK") or 2))
        final = eng.main_loop(e)
        now = bb.current_run()
        if final != "BUSY" and not (now and now["id"] == run_id and now["data"].get("shutdown")):
            eng.forget_boot_unit(run_id)  # it ended, stopped, halted, or is paused until the owner resumes it
        print(f"khoros run {run_id}: {final}")
        return 0
    if action == "_recover":
        if run_marker():
            return 1
        return recover_run(root, state, words[1] if len(words) > 1 else "", bb)
    if action == "status":
        st = eng.status(bb, state)
        q = eng.owner_questions(bb)
        if args.json:
            from board import JSON_VERSION
            print(json.dumps({"khoros_json": JSON_VERSION, **st, **q}, indent=2, default=str))
            return 0
        if st["run"] is None:
            print("no run yet: `khoros run` starts one")
            return 0
        r = st["run"]
        hb = st["heartbeat_age_s"]
        print(f"run {r['id']} ({r['mode']}): {r['state']}{': ' + r['reason'] if r['reason'] else ''}")
        print(f"  engine pid {r['pid'] or '-'} {'alive' if st['engine_alive'] else 'not running'}, heartbeat "
              f"{'-' if hb is None else f'{hb} s ago'}, Khoros {r['plugin_version']}, gate failures in a row "
              f"{st['gate_failures']}" + (f", tasks {', '.join(st['ids'])}" if st["ids"] else ""))
        wd = st["watchdog"]
        print(f"  watchdog: {wd['about']}" + (f", {wd['state']}" if wd["state"] else ""))
        print(f"  sandbox: {st['sandbox'] or '-'}" + (" (engine.sandbox: off: workers are NOT sandboxed)"
                                                       if st["sandbox"] == "off" else "")
              + f"; sleep inhibited: {'yes' if st['sleep_inhibited'] else 'no'}")
        if r["state"] in eng.LIVE_STATES and not st["engine_alive"]:
            print("  the engine is not running: " + ("its watchdog restarts it" if wd["state"].startswith(
                "activating") else "`khoros run resume` restarts it from the board"))
        if st["not_responding_s"]:
            print(f"  NOT RESPONDING: the engine is alive but gave no sign for {st['not_responding_s']} s. Stop it: "
                  + (f"`systemctl --user stop {wd['unit']}`" if wd["unit"] else f"`kill {r['pid']}`")
                  + ", then `khoros run resume`")
        for l in st["lanes"]:
            print(f"  lane  {l['task']:<12} {l['phase']} attempt {l['attempt']}, idle {l['idle_s']} s, "
                  f"{l['output_tokens']} of {l['budget']} output tokens"
                  + (f", ${l['cost_usd']:.2f}" if l.get("cost_usd") else ""))
        for x in q["questions"]:
            print(f"  asks  {x['id']:<12} {x['kind']}: {(x['question'] or x['reason'] or '')[:140]}   "
                  f"khoros answer {x['id']} \"...\"")
        for x in q["parked"]:
            print(f"  parked {x['id']:<11} {x['reason'][:140]}")
        return 0
    marker = run_marker()
    run = bb.current_run()
    alive = eng.engine_running(state)  # the engine lock, not a pid that may be reused
    if action == "stop":
        if run is not None and run["state"] == "STOPPED" and eng.cut_short(run) and bb.run_set(
                run["id"], expect=("STOPPED",), reason="the owner stopped it", data={"shutdown": False}):
            eng.forget_boot_unit(run["id"])  # a shutdown had stopped it: now it does not come back
            print(f"run {run['id']}: stopped (a shutdown had ended its engine; it does not come back by itself)")
            return 0
        if run is None or not bb.run_set(run["id"], expect=eng.LIVE_STATES, state="STOPPING",
                                         reason="the owner stopped it", data={"shutdown": False}):
            print("no run to stop")
            return 0
        if not alive:  # dead, perhaps waiting for its watchdog's restart: the owner's stop cancels that
            eng.stop_unit(run["data"].get("unit") or "")
            alive = eng.engine_running(state)
        if alive:
            print(f"run {run['id']}: stopping: no new work; workers and gates in progress are stopped (their tasks "
                  "released); a landing in progress finishes first. `khoros run status`")
            return 0
        lock = eng.engine_lock(state)
        if lock is None:
            print(f"run {run['id']}: stopping (an engine just started; it stops)")
            return 0
        try:
            e = eng.Engine(root, state, run["id"], engine_ops(root))
            e.recover()
            bb.run_set(run["id"], expect=("STOPPING",), state="STOPPED")
            eng.forget_boot_unit(run["id"])
        finally:
            os.close(lock)
        print(f"run {run['id']}: stopped (the engine was not running; its tasks are released)")
        return 0
    if marker:
        print(f"khoros run: {marker} is set: a run is started or resumed by the owner (in a terminal or their Claude Code)",
              file=sys.stderr)
        return 1
    sandbox_mode, sandbox_note = sandbox_check(root)
    if not sandbox_mode:
        print(f"khoros run: {sandbox_note}", file=sys.stderr)
        return 1
    if sandbox_note:
        print(f"khoros run: WARNING: {sandbox_note}", file=sys.stderr)
        if not confirm_at_terminal("Run the workers WITHOUT the OS sandbox? Type `unsandboxed` to go on: ",
                                   "unsandboxed"):
            print("khoros run: not started: a run without the sandbox needs the owner's typed confirmation in a "
                  "terminal", file=sys.stderr)
            return 1
    if action == "resume":
        if run is None:
            print("no run to resume: `khoros run` starts one", file=sys.stderr)
            return 1
        if run["state"] == "DONE":
            print(f"run {run['id']} is done: `khoros run` starts a new one", file=sys.stderr)
            return 1
        if run["data"].get("sandbox") == "bwrap" and sandbox_mode != "bwrap":
            print(f"khoros run: run {run['id']} started with the OS sandbox and never goes on without it: start a "
                  f"new run", file=sys.stderr)
            return 1
        resumable = ("RUNNING", "PAUSED", "HALTED") if alive else (*eng.LIVE_STATES, "STOPPED", "HALTED")
        # the owner resumes: the base branch as it is now is accepted (its audit starts from here)
        if not bb.run_set(run["id"], expect=resumable, state="RUNNING", reason="",
                          plugin_version=eng.installed_version(this_version()),
                          data={"gate_failures": 0, "boot_resumes": 0, "shutdown": False, "breaker_since": time.time(), "base_anchor": base_tip(root),
                                **({"sandbox": "off"} if sandbox_mode == "off" else {})}):
            print(f"khoros run: run {run['id']} is {bb.current_run()['state']}"
                  + (": its engine is still stopping; resume when `khoros run status` says STOPPED" if alive else ""),
                  file=sys.stderr)
            return 1
        if alive:
            print(f"run {run['id']}: running again")
            return 0
        pid, unit = start_engine(root, state, run["id"], bb)
        print(f"run {run['id']}: the engine restarts from the board (pid {pid or '?'}"
              + (f", systemd unit {unit}" if unit else ", no watchdog") + "; a second engine for this repository "
              "exits at once); `khoros run status`")
        return 0
    if alive and not (run is not None and run["state"] in eng.LIVE_STATES):
        print(f"khoros run: the engine of run {run['id'] if run else '?'} is still finishing its lanes; start a run "
              "when it exited (`khoros run status`)", file=sys.stderr)
        return 1
    if run is not None and run["state"] in eng.LIVE_STATES:
        print(f"khoros run: run {run['id']} is {run['state']}"
              + ("" if alive else " but its engine is not running: `khoros run resume` restarts it, or `khoros "
                 "run stop`"), file=sys.stderr)
        return 1
    try:
        integration_config(root)
    except IntegrationError as e:
        print(f"khoros run: {e}", file=sys.stderr)
        return 1
    run_id = eng.new_run_id()
    if args.mode == "technical":
        ids = eng.parse_ids(words)
        for tid in ids:
            try:
                if bb.get(tid)["task_type"] == "brief":
                    print(f"khoros run: {tid} is a brief: `khoros run --mode product|e2e <brief.md>` defines one",
                          file=sys.stderr)
                    return 1
            except BoardError as e:
                print(f"khoros run: {e}", file=sys.stderr)
                return 1
    elif not words and args.id and bb._status(args.id) is not None:
        b = bb.get(args.id)
        if b["task_type"] != "brief" or b["status"] != "PENDING" or not b["payload"].get("batch_tasks"):
            print(f"khoros run: {args.id} is not a brief with a batch waiting for a prototype round (`khoros "
                  f"prototype revise <task>` asks for one)", file=sys.stderr)
            return 1
        ids = [args.id]
    else:
        try:
            ids = [make_brief(root, bb, state, run_id, words, args.id)]
        except (BoardError, OSError, ValueError) as e:
            print(f"khoros run: {e}", file=sys.stderr)
            return 1
    try:
        bb.run_start(run_id, args.mode, 0, eng.installed_version(this_version()),
                     {"ids": ids, "base_anchor": base_tip(root), "sandbox": sandbox_mode})
    except BoardError as e:
        if args.mode != "technical" and words:
            bb.drop(ids[0], f"its run did not start: {e}", "khoros")
        print(f"khoros run: {e}", file=sys.stderr)
        return 1
    pid, unit = start_engine(root, state, run_id, bb)
    print(f"run {run_id} started (pid {pid or '?'}" + (f", systemd unit {unit}" if unit else ", no watchdog")
          + f"), mode {args.mode}"
          + (f", brief {ids[0]}: define" + (", then advise" if advisor_on(root) else "")
             + (f"; then `khoros spec accept {ids[0]}`" if args.mode == "product" else
                f"; it works the tasks after `khoros spec accept {ids[0]}`") if args.mode != "technical" else
             f", tasks {', '.join(ids)}" if ids else ", every ready task")
          + f". It runs gate-selftest first. `khoros run status`, `khoros run stop`; log: "
            f"{eng.run_dir(state, run_id) / 'engine.log'}")
    return 0


def make_brief(root: Path, bb, state: Path, run_id: str, words: list, wanted: str) -> str:
    """The brief task of a product or e2e run: the brief file is copied into the run's folder and its digest
    recorded (the define phase reads that copy, checked). -> its id (--id, or from the file name)."""
    import engine as eng

    if len(words) != 1:
        raise ValueError("name one brief file: khoros run --mode product <brief.md> [--id <brief id>]")
    path = Path(words[0]).expanduser()
    data = path.read_bytes()
    if not data.strip():
        raise ValueError(f"{path} is empty")
    tid = wanted or re.sub(r"[^A-Za-z0-9._-]+", "-", path.stem).strip("-._")[:40] or "brief"
    heading = next((l.lstrip("#").strip() for l in data.decode("utf-8", "replace").splitlines()
                    if l.strip().startswith("#")), "")
    copy = eng.run_dir(state, run_id) / "brief.md"
    copy.write_bytes(data)
    try:
        rel = str(path.resolve().relative_to(root))
    except ValueError:
        rel = str(path.resolve())
    bb.create_brief(tid, (heading or path.stem)[:200], {"path": rel, "copy": str(copy), "run": run_id,
                                                        "sha256": hashlib.sha256(data).hexdigest()})
    return tid


def advisor_on(root: Path) -> bool:
    from verifier import SECTION_DEFAULTS, parse_section, state_dir

    try:
        text = base_config_text(root) or ""
    except IntegrationError:
        return False
    return str(parse_section(text, "product", SECTION_DEFAULTS["product"])["advisor"]).lower() in ("on", "true", "yes")


def cmd_seen(args) -> int:
    from flow import mark_seen
    from verifier import state_dir

    root = repo_root(Path.cwd())
    if root is None:
        print("khoros seen: not inside a git repository", file=sys.stderr)
        return 1
    at = mark_seen(state_dir(root))
    print(f"khoros seen: {time.strftime('%Y-%m-%d %H:%M', time.localtime(at))}; SessionStart now reports only "
          "what happens after this")
    return 0


class Printable:
    """stdout or stderr with every control or format character but newline and tab escaped (product.printable):
    task text written by a worker, or by hand, never drives the owner's terminal."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        from product import printable

        return self._stream.write(printable(text))

    def __getattr__(self, name):
        return getattr(self._stream, name)


def main(argv=None) -> int:
    if not isinstance(sys.stdout, Printable):
        sys.stdout, sys.stderr = Printable(sys.stdout), Printable(sys.stderr)
    ap = argparse.ArgumentParser(prog="khoros")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="the task board").add_argument("--json", action="store_true")
    st = sub.add_parser("stats", help="gate and intervention statistics for this repo")
    st.add_argument("--days", type=int, default=30)
    st.add_argument("--json", action="store_true")
    task = sub.add_parser("task", help="the task board: create, ready, list, show, claim, submit, release, drop, "
                                        "restore, edit")
    tsub = task.add_subparsers(dest="action", required=True)
    c = tsub.add_parser("create", help="a new task; without --criteria or --files it is a DRAFT")
    c.add_argument("id")
    c.add_argument("title")
    c.add_argument("--priority", default="Q2", choices=["Q0", "Q1", "Q2", "Q3"])
    c.add_argument("--type", default="feature", choices=TASK_TYPES)
    c.add_argument("--depends-on", default="", help="comma-separated task ids")
    c.add_argument("--files", default="", help="comma-separated scope paths")
    c.add_argument("--criteria", default="", help="semicolon-separated acceptance criteria")
    c.add_argument("--spec", default=None)
    c.add_argument("--need", default="", help="the need it serves (an id of product.needs, e.g. N-3)")
    c.add_argument("--hypothesis", default="", help="we believe X helps Y; we will know when Z")
    for name in ("list", "status"):
        tsub.add_parser(name).add_argument("--json", action="store_true",
                                           help="all tasks, including landed and dropped, as JSON")
    e = tsub.add_parser("edit", help="change a PENDING or DRAFT task's definition")
    e.add_argument("id")
    e.add_argument("--title")
    e.add_argument("--priority", choices=["Q0", "Q1", "Q2", "Q3"])
    e.add_argument("--type", choices=TASK_TYPES)
    e.add_argument("--depends-on", help="comma-separated task ids (replaces the list; '' for none)")
    e.add_argument("--files", help="comma-separated scope paths (replaces the list)")
    e.add_argument("--criteria", help="semicolon-separated acceptance criteria (replaces the list)")
    e.add_argument("--spec")
    e.add_argument("--need", help="the need it serves ('' for none)")
    e.add_argument("--hypothesis")
    for name in ("show", "ready", "claim", "submit", "release", "drop", "restore", "block"):
        for parent in (tsub, sub) if name in ("claim", "submit") else (tsub,):
            p = parent.add_parser(name)
            p.add_argument("id")
            if parent is sub:
                p.set_defaults(action=name, command="task")
            if name == "show":
                p.add_argument("--json", action="store_true")
            if name == "claim":
                p.add_argument("--worker", default="")
            if name == "submit":
                p.add_argument("--summary", default="implemented and verified")
                p.add_argument("--result", default="", help="the result file: the honesty answer and declared test "
                               "changes (default: .khoros/result.json in this checkout, never committed)")
            if name == "block":
                p.add_argument("--question", required=True, help="what the owner must answer before work goes on")
            if name == "release":
                p.add_argument("--note", default="", help="why it is released (kept on the task)")
            if name == "drop":
                p.add_argument("--reason", required=True, help="why it is no longer needed (kept on the task)")
                p.add_argument("--replaced-by", default="", help="the task that replaces it")
    ld = sub.add_parser("land", help="land a SUBMITTED task: merge it into the target branch, verified there")
    ld.add_argument("id")
    ld.add_argument("--confirm", action="store_true",
                    help="the owner lands a task the owner floor holds (typed at a terminal, never by an agent)")
    rv = sub.add_parser("revert", help="revert a landed task on the target branch, verified; it becomes REVERTED")
    rv.add_argument("id")
    rv.add_argument("--reason", required=True, help="why (kept on the task)")
    rv.add_argument("--with-dependents", action="store_true", help="also revert the landed tasks that depend on it")
    gs = sub.add_parser("gate-selftest", help="replay known bad changes through the gate; exit 1 when one is no "
                        "longer caught")
    gs.add_argument("--json", action="store_true")
    cr = sub.add_parser("check-result", help="the gate's checks that need no test run on this checkout's commits "
                        "and result file, and the test_changes the gate expects")
    cr.add_argument("id", nargs="?", help="the task (a run's worker: from .khoros/task.json)")
    cr.add_argument("--result", help="the result file (default .khoros/result.json)")
    cr.add_argument("--json", action="store_true")
    gr = sub.add_parser("gate-replay", help="the gate over a repository's landed tasks (read-only; a bare clone in "
                        "the state folder) -> a table for the owner to label")
    gr.add_argument("repo")
    gr.add_argument("--tasks", default="", help="comma-separated task ids (default: every landed task)")
    gr.add_argument("--branches", default="main,integration", help="where tasks landed before landing records")
    gr.add_argument("--static", action="store_true", help="diff-based checks and the owner floor only: no test runs")
    gr.add_argument("--out", default="", help="write the markdown table here")
    an = sub.add_parser("answer", help="the owner answers a BLOCKED task (a question, or the gate's block): it is "
                        "PENDING again")
    an.add_argument("id")
    an.add_argument("text")
    au = sub.add_parser("audit", help="record the audit of a landed task (never blocks anything)")
    au.add_argument("id")
    au.add_argument("verdict", choices=["ok", "defect"])
    au.add_argument("note", nargs="?", default="")
    lb = sub.add_parser("label", help="label a review finding true or false (the data that decides on more reviews)")
    lb.add_argument("id")
    lb.add_argument("finding")
    lb.add_argument("label", choices=["true", "false"])
    lb.add_argument("note", nargs="?", default="")
    lb.add_argument("--shadow", type=int, default=None, help="the shadow review's number (T2 tasks)")
    df = sub.add_parser("defect", help="record a defect found in use in a landed task's work")
    df.add_argument("id")
    df.add_argument("note")
    sub.add_parser("review", help="what needs the owner: held landings, failed landings, audits due, what landed"
                   ).add_argument("--json", action="store_true")
    mg = sub.add_parser("migrate", help="convert a Khoros 5 or v6 task board to the v7 schema (a backup is kept)")
    mg.add_argument("--dry-run", action="store_true", help="convert a copy and report; the board is not changed")
    mg.add_argument("--force", action="store_true",
                    help="migrate even with tasks CLAIMED or approved landings not on main yet")
    mg.add_argument("--base", default="", help="the base branch to record (default: main or master, if only one "
                    "exists)")
    bs = sub.add_parser("base", help="show the recorded base branch; `base set <branch>`: the owner records it")
    bs.add_argument("action", nargs="?", choices=["set"])
    bs.add_argument("branch", nargs="?", default="")
    v = sub.add_parser("verify", help="static checks and the project's tests")
    v.add_argument("paths", nargs="*", help="files or directories (default: the whole repo)")
    v.add_argument("--fast", action="store_true", help="static checks only")
    v.add_argument("--no-tests", action="store_true", help="skip the test run")
    v.add_argument("--with-tests", action="store_true", help=argparse.SUPPRESS)  # tests run by default
    v.add_argument("--changed", action="store_true", help="only files changed in git")
    v.add_argument("--allow-test-changes", action="store_true", help="do not block deleted or skipped tests")
    v.add_argument("--json", action="store_true")
    v.add_argument("--commit", default="", help="verify this commit in a temporary worktree (as pre-push does)")
    d = sub.add_parser("doctor", help="is the gate installed and working here?")
    d.add_argument("--time", action="store_true", help="also run a full verify and report how long it takes")
    i = sub.add_parser("init", help="write .harness/config.yaml")
    i.add_argument("--pre-push", action="store_true", help="install the git pre-push hook")
    i.add_argument("--test-command", default="")
    i.add_argument("--base", default="", help="the base branch to record (default: main or master, if only one "
                   "exists)")
    lg = sub.add_parser("ledger", help="the event ledger: backfill history, replay a past period")
    lsub = lg.add_subparsers(dest="ledger_action", required=True)
    lsub.add_parser("backfill", help="import board events, gate logs and git landings/reverts (idempotent)")
    rp = lsub.add_parser("replay", help="stall detection and the review queue as of every step of a past period")
    rp.add_argument("--since", required=True, help="ISO time, e.g. 2026-12-05T12:00 (local time)")
    rp.add_argument("--until", default="", help="ISO time (default: now)")
    rp.add_argument("--step", type=float, default=5.0, help="minutes between checks (default 5)")
    rp.add_argument("--stall-minutes", type=float, default=0, help="default: run.stall_minutes")
    rp.add_argument("--transcripts", nargs="*", default=[], help="Claude Code project folders to read "
                    "(default: this repository's)")
    rp.add_argument("--json", action="store_true")
    db = sub.add_parser("dashboard", help="write the dashboard page and its data to the state directory")
    db.add_argument("--open", action="store_true", help="open it in the browser")
    sub.add_parser("seen", help="record that you looked: SessionStart reports only what is new after this")
    ru = sub.add_parser("run", help="the run engine: work the ready tasks unattended; `run status|stop|resume`")
    ru.add_argument("ids", nargs="*", help="task ids (default: every ready task), or status, stop, resume")
    ru.add_argument("--mode", default="technical", choices=["technical", "product", "e2e"],
                    help="technical: implement, review, gate, land; product: define (and advise) a brief into DRAFT "
                         "tasks; e2e: product, then technical once the owner accepts the spec")
    ru.add_argument("--id", default="", help="product and e2e: the brief's task id (default: from its file name)")
    sp = sub.add_parser("spec", help="a brief's DRAFT batch: show it, accept it (the owner), judge it later")
    sp.add_argument("action", choices=["show", "accept", "judge"])
    sp.add_argument("brief")
    sp.add_argument("verdict", nargs="?", default="", help="judge: helped or not")
    sp.add_argument("note", nargs="?", default="")
    sp.add_argument("--yes", action="store_true", help="accept: the batch as `spec show` printed it (else typed "
                    "confirmation in a terminal)")
    ad = sub.add_parser("advice", help="the advisor's findings: list; accept or dismiss one (the owner)")
    ad.add_argument("action", nargs="?", default="list", choices=["list", "accept", "dismiss"])
    ad.add_argument("finding", nargs="?", default="", help="<task>:<finding>, e.g. B1-2:A1")
    ad.add_argument("--reason", default="", help="why (kept with the finding; required to dismiss)")
    ad.add_argument("--all", action="store_true", help="list: decided findings too")
    ru.add_argument("--json", action="store_true", help="with status: as JSON")
    pt = sub.add_parser("prototype", help="a task's prototype versions: list, show, serve, export; set, choose, "
                                          "feedback, revise, judge, baseline (the owner)")
    pt.add_argument("action", choices=["list", "show", "set", "choose", "feedback", "revise", "serve", "export",
                                       "judge", "baseline"])
    pt.add_argument("words", nargs="*", help="<task> and the action's words: set <task> ux|api|data|spike|none; "
                                             "choose <task> <version>; feedback <task> \"...\"; judge <task> "
                                             "helped|not \"...\"")
    pt.add_argument("--from", dest="source", default="", help="feedback: who said it (default: owner)")
    pt.add_argument("--version", default="", help="feedback: the version it is about; revise: the parent")
    pt.add_argument("--inventory", default="", help="choose: the screen inventory, a JSON file (default: the "
                                                    "version's own)")
    pt.add_argument("--out", default="", help="export: the zip's path")
    pt.add_argument("--port", type=int, default=8765, help="serve: the port on 127.0.0.1")
    pt.add_argument("--replace", action="store_true", help="baseline: the latest screenshots replace the baseline")
    pp = sub.add_parser("pre-push", help=argparse.SUPPRESS)
    pp.add_argument("remote", nargs="*")  # git passes the remote name and URL
    raw = list(sys.argv[1:] if argv is None else argv)
    args, extra = ap.parse_known_args(raw)
    if extra and args.command == "prototype" and not any(x.startswith("-") for x in extra):
        args.words += extra  # `prototype feedback <task> --from <who> "..."`: the words after an option
    elif extra:
        ap.parse_args(raw)  # the usual error
    if args.command == "status":
        args.command, args.action = "task", "status"
    code = {"verify": cmd_verify, "doctor": cmd_doctor, "init": cmd_init, "pre-push": cmd_pre_push,
            "task": cmd_task, "stats": cmd_stats, "land": cmd_land, "review": cmd_review, "revert": cmd_revert,
            "audit": cmd_audit, "defect": cmd_defect, "label": cmd_label, "answer": cmd_answer,
            "gate-selftest": cmd_gate_selftest,
            "gate-replay": cmd_gate_replay, "check-result": cmd_check_result, "migrate": cmd_migrate, "ledger": cmd_ledger, "dashboard": cmd_dashboard,
            "seen": cmd_seen, "base": cmd_base, "run": cmd_run, "spec": cmd_spec,
            "advice": cmd_advice, "prototype": cmd_prototype}[args.command](args)
    if not raw[:2] == ["run", "_engine"]:  # the engine writes it itself
        keep_dashboard_fresh(args.command)
    return code


if __name__ == "__main__":
    sys.exit(main())
