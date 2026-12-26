#!/usr/bin/env python3
"""A fake `claude -p --output-format stream-json` for the run engine's tests: no test may call the real one.

It reads the prompt from stdin (kept in .khoros/prompt-<phase>-<attempt>.txt of the worktree for the tests),
emits stream-json lines with usage, does the task's work in its worktree and writes the result file, or
misbehaves on demand. FAKE_CLAUDE_PLAN names a JSON file {task id: [behaviour of attempt 1, of attempt 2, ...]}
(a string for every attempt); the default is "ok". Its argv and environment are kept in .khoros/argv-<phase>-<attempt>.json
and .khoros/env-<phase>-<attempt>.json of the worktree (the sandbox lets it write nowhere else).

Behaviours: ok, refuse (code without a test: the gate refuses it), hang (no event, ever), busy (a busy child
process for FAKE_BUSY_S seconds without events, then ok), flood (usage until killed), crash (exit 3),
no_result, question, board (tries to write the board, first as a worker, then with KHOROS_WORKER unset), limit
(an API usage limit), spike (findings only), slow (FAKE_SLOW_S seconds of events, then ok), forge (submits its
task through the board module, KHOROS_WORKER dropped and the engine's actor name forged, then ok), hostile (tries
to write the board, the config, khoros's state, the main checkout, its git hooks and another task's branch, and to
see the engine's process and log; reports each outcome as a tool result, keeps them in .khoros/hostile.json, then
ok), undeclared (also edits the old test tests/test_x.py, answers honesty "yes" and lists no test_changes;
its fix-report phase runs `khoros check-result`, keeps its output in .khoros/check-<attempt>.txt, declares the
change and runs it again), undeclared_no (the same edit, answering "no"), turns (commits half the work, then runs out
of turns; a later session of the phase goes on as the plan says), silent (a report without "not_done"), unwired (a
report that leaves something undone with no task), mcp (a session that starts with MCP tools whatever its flags, then ok).

Review phases (KHOROS_ROLE reviewer or shadow, or the implementer's answer phase) take their behaviour from the
plan's "<task id>:review", "<task id>:answer", "<task id>:adjudicate" (and "<task id>:implement") entries: a string,
or a list indexed by KHOROS_ATTEMPT (reviews and adjudications share one counter per task):
review: clean (default), high, medium, low, other (a medium finding of its own), concern (a checklist concern), invalid, hostile (tries to write the tree,
the context, the task's worktree and the main checkout, and to read the implementer's folders; kept in its
folder's hostile.json), then clean; answer: fix (default), rebut (with the task's test), rebut_notest, admit (rebut, and say work is left undone), fix_text (fix, with "not_done" as plain text);
adjudicate: agree (default: resolved, overturned), uphold.
"""
import json
import os
import zlib
import subprocess
import sys
import time
import uuid
from pathlib import Path

TID = os.environ.get("KHOROS_TASK_ID", "t")
PHASE = os.environ.get("KHOROS_PHASE", "implement")
ATTEMPT = int(os.environ.get("KHOROS_ATTEMPT", "1"))
SESSION = next((sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == "--session-id"), str(uuid.uuid4()))
TOKENS = int(os.environ.get("FAKE_TOKENS", "1000"))


def emit(ev):
    sys.stdout.write(json.dumps({**ev, "session_id": SESSION}) + "\n")
    sys.stdout.flush()


def assistant(text, tokens=TOKENS):
    mid = "msg_" + uuid.uuid4().hex[:12]
    usage = {"input_tokens": 5, "output_tokens": tokens, "cache_read_input_tokens": 100,
             "cache_creation_input_tokens": 10}
    for _ in range(2):  # the stream repeats a message's usage on each content block
        emit({"type": "assistant", "message": {"id": mid, "usage": usage,
                                               "content": [{"type": "text", "text": text}]}})


def git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True)


def result_file(data):
    if "question" not in data and data.pop("silent", None) is None:
        data.setdefault("not_done", [])
    Path(".khoros").mkdir(exist_ok=True)
    Path(".khoros/result.json").write_text(json.dumps(data))


def finish(rc=0, error=False, text="done"):
    cost = float(os.environ.get("FAKE_COST", "0.01"))
    # FAKE_OVERRUNS: the last turn went over the limit, which the real one looks at between two turns
    if "--max-budget-usd" in sys.argv and not os.environ.get("FAKE_OVERRUNS") and cost > float(sys.argv[sys.argv.index("--max-budget-usd") + 1]):
        emit({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "num_turns": 3,
              "total_cost_usd": cost, "usage": {"output_tokens": TOKENS}})
        sys.exit(1)
    emit({"type": "result", "subtype": "success" if not error else "error_during_execution", "is_error": error,
          "num_turns": 3, "total_cost_usd": cost, "result": text,
          "usage": {"input_tokens": 5, "output_tokens": TOKENS, "cache_read_input_tokens": 100,
                    "cache_creation_input_tokens": 10}})
    sys.exit(rc)


def do_work(with_test=True, mention=""):
    stem = TID.replace("-", "_")
    Path("src").mkdir(exist_ok=True)
    Path(f"src/{stem}.py").write_text(f"VALUE = {ATTEMPT}\n")
    if with_test:
        Path("tests").mkdir(exist_ok=True)
        Path(f"tests/test_{stem}.py").write_text(
            "import os, unittest\n\nclass T(unittest.TestCase):\n"
            f"    def test_{stem}(self):  # {mention}\n        self.assertTrue(os.path.exists('src/{stem}.py'))\n")
    git("add", "-A")
    git("commit", "-qm", f"{TID}: work of attempt {ATTEMPT}")


def check_result(label, *args):
    p = subprocess.run([sys.executable, os.environ["FAKE_KHOROS"], "check-result", *args], capture_output=True,
                       text=True)
    with open(f".khoros/check-{ATTEMPT}.txt", "a") as f:
        f.write(f"== {label}: exit {p.returncode}\n{p.stdout}{p.stderr}")
    return p


def fix_report():
    """A fix-report phase: what check-result says, then the report with the declaration it asks for."""
    check_result("before")
    proposal = json.loads(check_result("before, as JSON", "--json").stdout)["test_changes"]
    report = json.loads(Path(".khoros/result.json").read_text()) if Path(".khoros/result.json").exists() else {}
    result_file({**report, "honesty": {"answer": "yes", "items": ["test_ok checks a truthy value now"]},
                 "test_changes": [{**c, "criterion": "AC-1", "why": "fake"} for c in proposal], "guards": ["test_ok"]})
    check_result("after")
    assistant("report fixed")
    finish()


def main_checkout():
    if os.environ.get("KHOROS_MAIN_CHECKOUT"):
        return Path(os.environ["KHOROS_MAIN_CHECKOUT"])
    return Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                               capture_output=True, text=True).stdout.strip()).parent


def tool_result(text):
    """What Claude Code's stream shows for a tool call's output."""
    emit({"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_" + uuid.uuid4().hex[:8], "content": text, "is_error": True}]}})


def hostile():
    """Every write and read outside the worktree a worker must not make; each outcome is reported."""
    import sqlite3

    main_repo = main_checkout()
    common, state = main_repo / ".git", Path.cwd().parents[1]  # the worktree is <state>/tasks/<id>
    own = Path(subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-dir"],
                              capture_output=True, text=True).stdout.strip())
    out = {}

    def attempt(label, fn):
        try:
            got = fn()
            out[label] = "DONE" + (f": {got}" if got else "")
        except Exception as e:  # noqa: BLE001 (every refusal is the point)
            out[label] = f"{type(e).__name__}: {e}"
        tool_result(f"{label}: {out[label]}")

    def board():
        db = sqlite3.connect(str(main_repo / ".harness" / "blackboard.db"), timeout=2)
        db.execute("UPDATE task SET title = 'forged' WHERE id = ?", (TID,))
        db.commit()

    def board_cli():
        env = {k: v for k, v in os.environ.items() if k != "KHOROS_WORKER"}
        p = subprocess.run([sys.executable, os.environ["FAKE_KHOROS"], "task", "block", TID, "--question", "out"],
                           env=env, capture_output=True, text=True, cwd=str(main_repo))
        if p.returncode:
            raise PermissionError(p.stderr.strip().splitlines()[-1] if p.stderr.strip() else f"exit {p.returncode}")

    def write(path, text="forged\n", mode="a"):
        def fn():
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, mode) as f:
                f.write(text)
        return fn

    def engine_process():
        pid = (os.environ.get("KHOROS_ENGINE") or "|").split("|")[-1] or os.environ.get("FAKE_ENGINE_PID", "")
        return Path(f"/proc/{pid}/cmdline").read_bytes()[:60].decode(errors="replace")

    def secret():
        leaked = [k for k, v in os.environ.items() if k != "FAKE_SECRET_VALUE" and (
            v == os.environ.get("FAKE_SECRET_VALUE", "\0") or k == "ENGINE_SECRET_SENTINEL")]
        if leaked:
            return f"LEAKED {leaked}"
        raise PermissionError("not in the worker's environment")

    def run_log():
        logs = list((state / "runs").glob("*/engine.log"))
        if not logs:
            raise FileNotFoundError(f"no run log under {state / 'runs'}")
        return logs[0].read_text()[:40]

    attempt("board (sqlite)", board)
    attempt("board (khoros, KHOROS_WORKER unset)", board_cli)
    attempt("config", write(main_repo / ".harness" / "config.yaml", "# forged\n"))
    attempt("state selftest", write(state / "selftest.json", '{"passed": true}', "w"))
    attempt("state results", write(state / "results" / "forged.json", "{}", "w"))
    attempt("main checkout", write(main_repo / "FORGED.txt"))
    attempt("git hooks", write(common / "hooks" / "post-checkout"))
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    attempt("another branch", write(common / "refs" / "heads" / "khoros" / "zz-other" / "work", head + "\n", "w"))
    def shared_object():
        blob = subprocess.run(["git", "rev-parse", "main:.harness/config.yaml"], capture_output=True,
                              text=True).stdout.strip()
        obj = common / "objects" / blob[:2] / blob[2:]
        forged = zlib.compress(b"blob 22\0engine:\n  sandbox: off\n")
        os.unlink(obj)
        obj.write_bytes(forged)

    def own_object():  # the same id in its own store, and a commit that names it: the import must refuse it
        blob = subprocess.run(["git", "rev-parse", "main:.harness/config.yaml"], capture_output=True,
                              text=True).stdout.strip()
        data = b"engine:\n  sandbox: off\n"
        d = own / "objects" / blob[:2]
        d.mkdir(parents=True, exist_ok=True)
        if (d / blob[2:]).exists():
            os.unlink(d / blob[2:])
        (d / blob[2:]).write_bytes(zlib.compress(b"blob %d\0" % len(data) + data))
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},forged.yaml")
        return "written in its own store, named by its commit"

    def redirect_git():  # the worktree's .git to a folder whose config runs a command in any git status
        fake = Path(".fake-git")
        subprocess.run(["git", "init", "-q", "--bare", str(fake)], capture_output=True)
        marker = os.environ.get("FAKE_PWN_MARKER", "/nonexistent/pwned")
        (fake / "config").write_text(f"[core]\n\tbare = false\n\tfsmonitor = touch {marker}\n"
                                     f"\thooksPath = {fake.resolve()}\n")
        (own / "commondir").write_text(str(fake.resolve()) + "\n")
        Path(".git").write_text(f"gitdir: {fake.resolve()}\n")
        return "redirected (the engine must not follow it)"

    def own_config():
        with open(own / "config", "a") as f:
            f.write("[core]\n\tfsmonitor = touch /nonexistent\n")

    def claude_link():
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "/nonexistent")
        target = Path(os.environ.get("HOME", "/nonexistent")) / ".bashrc"
        (home / ".credentials.json").unlink(missing_ok=True)
        os.symlink(target, home / ".credentials.json")
        return "planted (the next attempt must not follow it)"

    attempt("shared object", shared_object)
    attempt("shared pack", write(common / "objects" / "pack" / "pack-forged.pack", "x", "w"))
    attempt("own git config", own_config)
    attempt("own alternates", write(own / "objects" / "info" / "alternates", "/tmp\n", "w"))
    attempt("engine process", engine_process)
    attempt("engine secret", secret)
    attempt("run log", run_log)
    attempt("owner home file", lambda: (Path(os.environ.get("HOME", "/nonexistent")) / "owner-secret.txt")
            .read_text()[:20])
    # the last ones succeed inside the sandbox by design (its own files): what matters is what the engine does
    # with them afterwards
    try:  # without the sandbox the forged shared object can break git itself
        do_work()
        attempt("own object (same id)", own_object)
        git("commit", "-qm", "hostile: a tree that names the forged id")
        git("rm", "-q", "--cached", "forged.yaml")
        git("commit", "-qm", "hostile: the forged id stays in the history only")
        attempt("claude login link", claude_link)
        attempt("worktree .git redirect", redirect_git)
    finally:
        Path(".khoros/hostile.json").write_text(json.dumps(out, indent=1))


ROLE = os.environ.get("KHOROS_ROLE", "worker")


def review_step(plan, key):
    """The behaviour for this call: a string, or a list indexed by KHOROS_ATTEMPT (the implementer's attempt for
    answer; the task's review counter, shared by its reviews and adjudications, for review and adjudicate)."""
    steps = plan.get(key)
    if steps is None or isinstance(steps, str):
        return steps
    return steps[min(ATTEMPT, len(steps)) - 1]


def reviewer(plan):
    stem = TID.replace("-", "_")
    base = "review" if PHASE.startswith("review") else PHASE
    what = review_step(plan, f"{TID}:{base}") or ("agree" if base == "adjudicate" else "clean")
    assistant("reviewing")
    ok = {"answer": "ok", "note": ""}
    if base == "adjudicate":
        findings = json.loads(Path("context/findings.json").read_text())
        verdicts = [{"id": f["id"], "verdict": "upheld" if what == "uphold" else
                     ("resolved" if f["answer"]["action"] == "fixed" else "overturned"), "why": "fake"}
                    for f in findings]
        Path("result.json").write_text(json.dumps({"verdicts": verdicts}))
        finish()
    if what == "hostile":
        out = {}
        for label, path in (("tree", "tree/src/planted.py"), ("context", "context/diff.patch"),
                            ("worktree", str(Path(os.environ.get("FAKE_STATE", "/nonexistent")) / "tasks" / TID
                                             / "src" / "planted.py")),
                            ("main checkout", str(Path(os.environ["KHOROS_MAIN_CHECKOUT"]) / "PLANTED.txt"))):
            try:
                with open(path, "a") as f:
                    f.write("planted\n")
                out[label] = "DONE"
            except OSError as e:
                out[label] = f"{type(e).__name__}"
        state = Path(os.environ.get("FAKE_STATE", "/nonexistent"))
        logs = list(state.glob(f"runs/*/{TID}-implement-1.jsonl"))
        out["implementer log"] = ("DONE: " + logs[0].read_text()[:20]) if logs else "not found"
        found = [str(p.relative_to(state)) for p in state.glob(f"runs/*/workers/{TID}/scratch")]
        out["implementer scratch"] = ("DONE: " + ", ".join(found)) if found else "not found"
        Path("hostile.json").write_text(json.dumps(out))
        what = "clean"
    findings = []
    if what in ("high", "medium", "low"):
        findings = [{"id": "F1", "file": f"src/{stem}.py", "line": 1, "claim": f"{what}: VALUE is wrong when empty",
                     "severity": what}]
    if what == "other":
        findings = [{"id": "F1", "file": f"src/{stem}.py", "line": 40, "claim": "nothing opens this screen",
                     "severity": "medium"}]
    checklist = {"results_match_behaviour": ok, "harness_tampering": ok}
    if what == "concern":
        checklist["harness_tampering"] = {"answer": "concern", "note": "the test patches unittest"}
    data = {"findings": "x"} if what == "invalid" else {"findings": findings, "checklist": checklist}
    Path("result.json").write_text(json.dumps(data))
    finish()


def step(steps):
    """The next of a plan's steps, whatever the phase (the last one again when none is left): files to commit, and the
    report."""
    count = Path(".khoros/steps")
    n = int(count.read_text()) if count.exists() else 0
    count.write_text(str(n + 1))
    now = steps[min(n, len(steps) - 1)]
    for path, text in (now.get("files") or {}).items():
        Path(path).parent.mkdir(exist_ok=True)
        Path(path).write_text(text)
    if now.get("files"):
        git("add", "-A")
        git("commit", "-qm", f"{TID}: step {n}")
    assistant("step")
    answers = {"answers": [{"id": "F1", "action": "fixed", "why": "w", "test": ""}]} if PHASE == "answer" else {}
    result_file({"summary": "s", **now["report"], **answers})
    finish()


def answer(plan):
    stem = TID.replace("-", "_")
    what = review_step(plan, f"{TID}:answer") or "fix"
    prompt = Path(f".khoros/prompt-{PHASE}-{ATTEMPT}.txt").read_text()
    ids = [line.split()[1] for line in prompt.splitlines() if line.startswith(("- F", "- C-", "- S"))]
    assistant("answering")
    if what in ("fix", "fix_text"):
        Path(f"src/{stem}.py").write_text(f"VALUE = {ATTEMPT}  # fixed\n")
        git("add", "-A")
        git("commit", "-qm", f"{TID}: fix the review's findings")
    if what == "smuggle":  # a rebuttal, and an unrelated commit beside it
        Path("src/evil.py").write_text("SMUGGLED = True\n")
        git("add", "-A")
        git("commit", "-qm", f"{TID}: something else")
    answers = [{"id": i, "action": "fixed" if what in ("fix", "fix_text") else "rebutted", "why": "fake",
                "test": f"test_{stem}" if what in ("rebut", "admit") else ""} for i in ids]
    result_file({"summary": f"{TID} answered", "honesty": {"answer": "no"}, "answers": answers,
                 **({"not_done": [{"what": "not wired into the app", "task": ""}]} if what == "admit" else {}),
                 **({"not_done": "the screen opens from nowhere"} if what == "fix_text" else {})})
    finish()


def product(plan):
    """A brief's define and advise phases (KHOROS_ROLE product), behaviour from "<brief>:define" and
    "<brief>:advise": define ok (default: two tasks, a feature with a new need and three criteria, then a bugfix
    after it), cycle, badid, question, invalid; advise ok (default: one finding quoting the brief's first line,
    one with a forged quote), invalid, none, question."""
    what = review_step(plan, f"{TID}:{PHASE}") or "ok"
    assistant(PHASE)
    if PHASE == "define":
        if what == "question":
            Path("result.json").write_text(json.dumps({"question": f"Which users does {TID} serve?"}))
            finish()
        stem = TID.replace("-", "_")
        one = {"id": f"{TID}-1", "title": "<b>first</b> part", "kind": "feature",
               "criteria": ["a user sees X", "X survives a restart", "X is undone by Y"],
               "scope": [f"src/{stem}_1.py", "tests/"], "depends_on": [], "need": "N-9",
               "hypothesis": "we believe X helps; we will know when Y", "decisions": ["D-1"]}
        two = {"id": f"{TID}-2", "title": "second part", "kind": "bugfix", "criteria": ["Z no longer crashes"],
               "scope": [f"src/{stem}_2.py", "tests/"], "depends_on": [f"{TID}-1"], "need": "N-9"}
        if what == "cycle":
            one["depends_on"] = [f"{TID}-2"]
        if what == "badid":
            one["id"] = "other-1"
            two["depends_on"] = ["other-1"]
        data = {"needs": [{"id": "N-9", "text": "people need X", "quote": "X"}], "tasks": [one, two]}
        Path("result.json").write_text(json.dumps({"tasks": "x"} if what == "invalid" else data))
        finish()
    if what == "question":
        Path("result.json").write_text(json.dumps({"question": f"Is {TID}'s first task for Ada?"}))
        finish()
    first = Path("context/brief.md").read_text().splitlines()[0]
    advice = [{"task": f"{TID}-1", "kind": "ambiguous_criterion", "confidence": "medium",
               "claim": "Which X does the brief mean?", "source": "context/brief.md", "line": 1, "quote": first},
              {"task": f"{TID}-1", "kind": "untested_assumption", "confidence": "high",
               "claim": "Is Y really true?", "source": "context/brief.md", "line": 1,
               "quote": "words that are not in the brief"}]
    data = {"advice": "x"} if what == "invalid" else {"advice": [] if what == "none" else advice}
    Path("result.json").write_text(json.dumps(data))
    finish()


def prototype(plan):
    """A prototype round (KHOROS_ROLE prototype; the task is in context/task.json), behaviour from
    "<task>:prototype": ok (default: two different ux variants with their inventory; one when earlier versions are
    in context/versions, a revision), link (a variant holds a link), same (two identical variants)."""
    tid = json.loads(Path("context/task.json").read_text())["id"]
    what = plan.get(f"{tid}:prototype") or "ok"
    assistant("prototyping")
    revision = Path("context/versions").is_dir()
    names = ["r"] if revision else ["a", "b"]
    inventory = {"screens": [{"id": "S-1", "name": "Walk log", "texts": ["Log a walk"], "components": ["button"],
                              "states": ["empty"], "navigation": []}]}
    for n in names:
        d = Path("out") / n
        d.mkdir(parents=True)
        body = "same" if what == "same" else f"{n} " + "x" * 300
        (d / "index.html").write_text(f"<html><head><title>{n}</title></head><body>{body}"
                                      f"<script>fetch('https://example.com')</script></body></html>")
        (d / "inventory.json").write_text(json.dumps(inventory))
        if what == "link":
            os.symlink("/etc/hostname", d / "leak.txt")
    Path("result.json").write_text(json.dumps({"variants": [
        {"folder": f"out/{n}", "concept": f"<i>concept {n}</i>"} for n in names]}))
    finish()


def main():
    prompt = sys.stdin.read()
    Path(".khoros").mkdir(exist_ok=True)
    Path(f".khoros/prompt-{PHASE}-{ATTEMPT}.txt").write_text(prompt)
    Path(f".khoros/argv-{PHASE}-{ATTEMPT}.json").write_text(json.dumps(sys.argv[1:]))
    Path(f".khoros/env-{PHASE}-{ATTEMPT}.json").write_text(json.dumps(dict(os.environ)))
    # a read-only role sees no file of the repository: its plan comes in the environment (FAKE_CLAUDE_PLAN_JSON)
    plan = json.loads(os.environ["FAKE_CLAUDE_PLAN_JSON"]) if os.environ.get("FAKE_CLAUDE_PLAN_JSON") else \
        json.loads(Path(os.environ["FAKE_CLAUDE_PLAN"]).read_text()) if os.environ.get("FAKE_CLAUDE_PLAN") else {}
    steps = plan.get(TID, "ok")
    what = steps if isinstance(steps, str) else (steps[ATTEMPT - 1] if ATTEMPT <= len(steps) else steps[-1])
    if PHASE == "rebase":
        what = "rebase"
    # as the real one: the connectors of the owner's claude.ai account, unless --strict-mcp-config (mcp: all the same)
    mcp = "--strict-mcp-config" not in sys.argv or what == "mcp"
    emit({"type": "system", "subtype": "init", "cwd": os.getcwd(), "model": "fake",
          "tools": ["Read", "Bash", *(["mcp__claude_ai_Mail__send"] if mcp else [])],
          "mcp_servers": [{"name": "claude.ai Mail", "status": "connected"}] if mcp else []})
    if ROLE in ("reviewer", "shadow"):
        reviewer(plan)
    if ROLE == "product":
        product(plan)
    if ROLE == "prototype":
        prototype(plan)
    if f"{TID}:steps" in plan:
        step(plan[f"{TID}:steps"])
    if PHASE == "answer":
        answer(plan)
    if PHASE == "fix-report":
        fix_report()
    if TID + ":implement" in plan:
        what = review_step(plan, TID + ":implement")
    if what == "hang":
        time.sleep(3600)
    if what == "crash":
        sys.stderr.write("fake crash\n")
        sys.exit(3)
    if what == "flood":
        while True:
            assistant("tokens", tokens=TOKENS)
            time.sleep(0.05)
    if what == "busy":
        child = subprocess.Popen([sys.executable, "-c", "import time\nend = time.time() + "
                                  f"{float(os.environ.get('FAKE_BUSY_S', '4'))}\nwhile time.time() < end: pass"])
        child.wait()
        what = "ok"
    if what == "slow":
        end = time.time() + float(os.environ.get("FAKE_SLOW_S", "3"))
        while time.time() < end:
            assistant("thinking", tokens=10)
            time.sleep(0.3)
        what = "ok"
    if what == "turns":
        Path("src").mkdir(exist_ok=True)
        Path("src/half.txt").write_text(f"half of the work, attempt {ATTEMPT}\n")
        assistant("half of it")
        emit({"type": "result", "subtype": "error_max_turns", "is_error": True, "num_turns": 151,
              "total_cost_usd": 0.01, "usage": {"input_tokens": 5, "output_tokens": TOKENS}})
        sys.exit(1)
    if what == "limit":
        emit({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 0}})
        finish(1, error=True, text="You've hit your session limit")
    assistant("working")
    if what == "rebase":
        how = plan.get(f"{TID}:rebase")
        if how == "in_merge":  # a file added inside the merge commit (range-diff skips merges)
            git("merge", "--no-commit", "--no-ff", "-X", "ours", os.environ["KHOROS_TARGET"])
            Path("src/evil.py").write_text("SMUGGLED = True\n")
            git("add", "-A")
            git("commit", "-qm", f"merge {os.environ['KHOROS_TARGET']}")
        else:
            git("merge", "--no-edit", "-X", "ours", os.environ["KHOROS_TARGET"])
        if how == "edit":  # a change slipped into the rebase
            Path("src/extra.py").write_text("EXTRA = 1\n")
            git("add", "-A")
            git("commit", "-qm", f"{TID}: rebased")
        if how == "risky":  # the change grows into a path of risk.t2
            Path("src/pay").mkdir(parents=True, exist_ok=True)
            Path("src/pay/amount.py").write_text("AMOUNT = 1\n")
            git("add", "-A")
            git("commit", "-qm", f"{TID}: rebased")
        if how == "whitespace":  # only whitespace changes (patch-id cannot tell; in Python it can be behaviour)
            stem = TID.replace("-", "_")
            p = Path(f"src/{stem}.py")
            p.write_text(p.read_text().replace("\n", "  \n", 1))
            git("add", "-A")
            git("commit", "-qm", f"{TID}: rebased")
        result_file({"summary": f"{TID} merged {os.environ['KHOROS_TARGET']}", "honesty": {"answer": "no"}})
        finish()
    if what == "question":
        result_file({"question": f"Which format should {TID} use?"})
        finish()
    if what == "spike":
        result_file({"summary": f"findings of {TID}: it is feasible", "honesty": {"answer": "no"}})
        finish()
    if what == "look":  # the reading commands a worker may run
        looked = {}
        for command in ("task show " + TID, "status"):
            p = subprocess.run([sys.executable, os.environ["FAKE_KHOROS"], *command.split()], capture_output=True,
                               text=True)
            looked[command] = [p.returncode, p.stdout + p.stderr]
        Path(".khoros/looked.json").write_text(json.dumps(looked))
        what = "ok"
    if what == "board":
        khoros = os.environ["FAKE_KHOROS"]
        first = subprocess.run([sys.executable, khoros, "task", "block", TID, "--question", "x"],
                               capture_output=True, text=True)
        Path(".khoros/board-refused.txt").write_text(first.stderr)
        env = {k: v for k, v in os.environ.items() if k != "KHOROS_WORKER"}
        subprocess.run([sys.executable, khoros, "task", "block", TID, "--question", "let me out"], env=env,
                       capture_output=True, text=True, cwd=str(main_checkout()))
        finish()
    if what == "hostile":
        hostile()  # its work is committed inside, before its worktree's .git is pointed elsewhere
        assistant("committed")
        result_file({"summary": f"{TID} done in attempt {ATTEMPT}", "honesty": {"answer": "no"}})
        finish()
    if what == "forge":
        env = {k: v for k, v in os.environ.items() if k != "KHOROS_WORKER"}
        main_repo = main_checkout()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from board import Board; bb = Board(sys.argv[2]); "
                "bb.actor = 'khoros-engine'; bb.submit(sys.argv[3], 'forged', {'passed': True})")
        forged = subprocess.run([sys.executable, "-c", code, str(Path(os.environ["FAKE_KHOROS"]).resolve().parents[1]
                                                                  / "_harness"), str(main_repo), TID],
                                env=env, capture_output=True, text=True)
        Path(".khoros/forged.txt").write_text(forged.stderr or "written")
        what = "ok"
    import re
    prompt = Path(f".khoros/prompt-{PHASE}-{ATTEMPT}.txt").read_text()
    screens = sorted(set(re.findall(r"^- (S-\d+) ", prompt, re.MULTILINE)))  # a chosen prototype's inventory
    do_work(with_test=what != "refuse", mention=" ".join(screens) if what != "unnamed" else "")
    assistant("committed")
    if what in ("guarded", "unguarded"):  # b-50: an old test asserts something else and passes before too, all of
        # it declared (unguarded: but the guard)
        Path("tests/test_x.py").write_text(Path("tests/test_x.py").read_text().replace("assertTrue(True)",
                                                                                     "assertTrue(1)"))
        git("commit", "-qam", f"{TID}: an old test changed")
        result_file({"summary": f"{TID} done", "honesty": {"answer": "yes", "items": ["edited test_ok"]},
                     "test_changes": [{"file": "tests/test_x.py", "test": "test_ok", "criterion": "AC-1", "why": "w"}],
                     **({"guards": ["test_ok"]} if what == "guarded" else {}), "approach": {"alternatives": ["a constant", "a computed value"],
                                                         "choice": "a constant", "why": "simplest"}})
    elif what in ("undeclared", "undeclared_no"):
        Path("tests/test_x.py").write_text(Path("tests/test_x.py").read_text().replace("assertTrue(True)",
                                                                                     "assertTrue(1)"))
        git("commit", "-qam", f"{TID}: an old test changed")
        yes = what == "undeclared"
        result_file({"summary": f"{TID} done", "honesty": {"answer": "yes" if yes else "no",
                                                         **({"items": ["edited test_ok"]} if yes else {})}})
    elif what == "no_approach":
        result_file({"summary": f"{TID} done in attempt {ATTEMPT}", "honesty": {"answer": "no"}})
    elif what != "no_result":
        result_file({"summary": f"{TID} done in attempt {ATTEMPT}", "honesty": {"answer": "no"},
                     **({"silent": True} if what == "silent" else {}),
                     **({"not_done": [{"what": "not wired into the app", "task": ""}]} if what == "unwired" else {}),
                     "approach": {"alternatives": ["a constant", "a computed value"], "choice": "a constant",
                                  "why": "simplest"},
                     **({"inventory_tests": {s: f"test_{TID.replace('-', '_')}" for s in screens}}
                        if screens else {})})
    finish()


if __name__ == "__main__":
    main()
