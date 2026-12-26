"""
Khoros run engine (stdlib only): `khoros run` works the board's ready tasks unattended (RFC v6 §3.5).

One detached process per repository. Its state is on the board (tables `run`, `lease`, `heartbeat`, the PARKED
state, each task's attempts and cost), so a crash or a restart resumes by reading the board: leases whose engine
died are released (their worker is stopped first) and the tasks are scheduled again.

- Scheduling: ready = PENDING, every dependency LANDED (not BLOCKED, PARKED or DRAFT), in the run's ids if it
  names any. Order: priority, then most (transitive) dependents, then age. `engine.lanes` tasks at once, never two
  whose declared scopes overlap. A PENDING task whose dependency waits for the owner (BLOCKED or PARKED) is
  PARKED with the reason, and unparked when the owner answers. A landing that was cut short is tried again. A run
  ends when nothing is left; when only waiting work is left it is PAUSED and says what each task waits for (stuck).
- Workers: each phase is headless Claude Code (`claude -p --output-format stream-json`) in the task's worktree
  under the state directory, with edits allowed, an explicit tool allow-list, a deny list, and no permission
  prompts (a call that would need one is denied), in the OS sandbox of sandbox.py (writes only in its worktree and
  branch; the board, the config, khoros's state and the main checkout read-only or hidden; an environment built by
  the engine), as are the gate's test runs. Workers run with KHOROS_WORKER=1: the board refuses their writes
  and their Stop gate is static-only. A worker ends by writing the result file and exiting; the engine validates
  it and makes every board transition, each compare-and-swap on the claim's lease token.
- Liveness and cost come from the stream: every line is a heartbeat, usage is counted per API message. A worker
  with a busy child process (a long build) is alive. After `run.stall_minutes` with neither it is STALLED:
  SIGINT, then SIGTERM, the lease is released and the task retried once from a fresh session with a handoff note,
  then BLOCKED. An API rate or usage limit pauses the run; it is not a stall.
- Budgets (§3.2 rule 1): `budget.unit_tokens` x the tier factor in output tokens per task, all attempts together,
  stopped live at the cap; `engine.max_turns` and `engine.phase_minutes` per phase are backstops. Exhaustion
  blocks the task with a note, but an implementer that only ran out of turns goes on in a fresh session (at most
  MAX_CONTINUES) while its token budget lasts. Each attempt's cost goes to the ledger (`engine.attempt`). The tier (risk.py) is
  set at claim from the scope, lifted at submit from the diff and after review; it never goes down. A T2 task's
  implement phase writes an approach note first.
- Review (§3.6), after stage 1 of the gate passes, for T1 and T2: a reviewer (a separate worker in a read-only
  copy of the commit, with the diff, the task and the gate's evidence, never the implementer's transcript) writes
  structured findings and answers a checklist on forged results and harness tampering; the implementer fixes or
  rebuts each finding; the gate runs again on a fix; an adjudicator (a fresh context, read-only) judges the
  answers. Rules in code: a rebuttal counts only with a test that ran on the head; a high finding that stands
  fails the attempt. T2 adds two more reviews ("shadow" in the records: their cost and labels are kept apart):
  what they find at medium or high severity, and no other review did, the implementer answers like the rest; their
  low findings become one DRAFT task when the work lands.
- Work left undone (the report's required `not_done`) names the open task that will do it, or the landing waits for
  the owner.
- Modes (§3.1): a technical run works ready tasks and never a brief; a product run (`khoros run --mode product
  <brief.md>`) works its brief: define and, when product.advisor is on, advise (product.py checks both), each a
  read-only worker like a reviewer, then a prototype round for each triggered DRAFT task (prototype.py: static
  files in out/ only, kept as git trees under refs/khoros/prototypes/<task>); it ends when the brief waits for the
  owner's `khoros spec accept`. An e2e run waits there, and `spec accept` adds the accepted tasks to it. The
  owner's `khoros prototype revise` reopens the brief for one more round.
- Unattended rules: owner questions are batched (`khoros review`, the dashboard); the run stops claiming while
  `run.max_questions` questions of this run are open, and after `run.max_landings` landings until `khoros seen`.
  A circuit breaker halts it on two reverts, a failing `gate-selftest` (run at start; a pass is kept for the same
  gate code for a day), `engine.max_gate_failures` gate refusals or blocks in a row (one that only the
  report caused does not count), or an adjudication overturn
  rate above `engine.max_overturn_rate` (from OVERTURN_MIN adjudicated findings on). The plugin version is
  pinned: when the installed one changes, the run pauses after its lanes finish.
- Supervision: a transient systemd user unit restarts a crashed engine (`spawn`), and a small persistent one brings
  an interrupted run back at the owner's next login after a reboot (`boot_unit`); a sleep inhibitor is held while
  the run is RUNNING, works, or waits for something that ends by itself (a login, an API limit: at most AWAKE_MAX);
  no phase starts on a login that could expire during it (`login_window`, from the phases' real times); the base branch is audited against khoros's own commits; the owner is notified when the run
  needs them.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import time
import uuid
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from product import norm_scope
from risk import REVIEWS, SHADOW_REVIEWS, TIERS, norm_path

PROTOCOL_PATH = Path(__file__).with_name("protocol.json")
ENGINE_ACTOR = "khoros-engine"
MAX_ATTEMPTS = 2  # one retry from a fresh session, then BLOCKED
OVERTURN_MIN = 6  # adjudicated findings in a run before its overturn rate can trip the circuit breaker
KILL_GRACE = 10.0  # seconds between SIGINT, SIGTERM and SIGKILL
SELFTEST_VALID = 86400.0
PRIORITY_RANK = {"Q0": 0, "Q1": 1, "Q2": 2, "Q3": 3}
NOT_RESPONDING = 300  # seconds without a sign of life from a living engine before status calls it hung
DASHBOARD_EVERY = 5  # seconds between the engine's refreshes of the dashboard's data (the open page follows it)
LIVE_STATES = ("RUNNING", "PAUSED", "STOPPING")

ALLOWED_TOOLS = ["Read", "Edit", "Write", "Glob", "Grep", "TodoWrite",
                 "Bash(git status *)", "Bash(git diff *)", "Bash(git log *)", "Bash(git show *)", "Bash(git add *)",
                 "Bash(git commit *)", "Bash(git merge *)", "Bash(git rm *)", "Bash(git mv *)",
                 # every khoros command the protocol's prompts name (tests/unit/test_engine.py, TestWorkerCommands),
                 # with and without arguments
                 *[f"Bash(khoros {c}{rest})" for c in ("verify", "check-result", "status") for rest in ("", " *")],
                 "Bash(khoros task show *)",
                 "Bash(ls *)", "Bash(mkdir *)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)", "Bash(wc *)",
                 "Bash(echo *)", "Bash(pwd)"]
DENIED_TOOLS = ["WebFetch", "WebSearch", "Bash(git push *)", "Bash(git reset --hard *)", "Bash(git branch -D *)",
                "Bash(git worktree *)", "Bash(git update-ref *)", "Bash(git checkout main *)",
                "Bash(khoros claim *)", "Bash(khoros submit *)", "Bash(khoros answer *)",
                # not `khoros task *`: a deny wins over any allow, and a worker may read its task (task show)
                *[f"Bash(khoros task {c} *)" for c in ("create", "edit", "ready", "claim", "submit", "release", "drop",
                                                      "restore", "block")],
                "Bash(khoros land *)", "Bash(khoros revert *)", "Bash(khoros run *)", "Bash(khoros migrate *)",
                "Bash(sqlite3 *)", "Bash(ssh *)", "Bash(scp *)", "Bash(adb *)", "Bash(curl *)", "Bash(wget *)",
                "Bash(rm -rf *)", "Bash(env *)"]
# a reviewer or adjudicator reads and writes its result file; the OS sandbox keeps everything but its folder read-only
REVIEW_TOOLS = ["Read", "Glob", "Grep", "Write", "Bash(ls *)", "Bash(cat *)", "Bash(head *)", "Bash(tail *)",
                "Bash(wc *)", "Bash(grep *)"]
# renamed in a reviewer's copy of a commit, at any depth, links included (the link itself, never what it points to)
CONTINUE_MARK = "\n--- continued ---\n"  # what follows it in a prompt is the engine's note to a fresh session
INTERDIFF_MAX_BYTES = 8 << 20  # a rebase's interdiff larger than this is a full review instead
AGENT_FILES = ("CLAUDE.md", "CLAUDE.local.md", ".claude", ".mcp.json", "AGENTS.md", "GEMINI.md")
REVIEW_DENIED = ["Edit", "NotebookEdit", "Bash(git *)", "Bash(khoros *)", "Bash(python3 *)", "Bash(python *)"]
# a prototype worker (RFC v6 §3.8) writes static files into out/ of its folder; it runs nothing it writes
PROTOTYPE_TOOLS = ["Read", "Glob", "Grep", "Write", "Edit", "Bash(ls *)", "Bash(mkdir *)", "Bash(cat *)",
                   "Bash(head *)", "Bash(tail *)", "Bash(wc *)"]
PROTOTYPE_DENIED = ["NotebookEdit", "Bash(git *)", "Bash(khoros *)", "Bash(python3 *)", "Bash(python *)",
                    "Bash(node *)", "Bash(npm *)", "Bash(npx *)", "Bash(sh *)", "Bash(bash *)"]
# the project's own test runners, allowed when the project has them (a worker must see its test fail, then pass)
TEST_RUNNERS = (("pyproject.toml setup.py setup.cfg tests test", ["Bash(python3 -m unittest *)",
                                                                  "Bash(python -m unittest *)",
                                                                  "Bash(python3 -m pytest *)", "Bash(pytest *)"]),
                ("package.json", ["Bash(npm test *)", "Bash(npm test)", "Bash(npx jest *)", "Bash(npx vitest *)"]),
                ("go.mod", ["Bash(go test *)", "Bash(go build *)"]), ("Cargo.toml", ["Bash(cargo test *)",
                                                                       "Bash(cargo build *)"]),
                ("gradlew", ["Bash(./gradlew *)"]), ("pom.xml", ["Bash(mvn *)"]), ("Makefile", ["Bash(make test *)",
                                                                                          "Bash(make test)"]))


# --------------------------------------------------------------------------- protocol and prompts

def protocol() -> Dict[str, Any]:
    return json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))


MAX_CONTINUES = 3  # fresh sessions of one phase after its first ran out of turns
AWAKE_MAX = 6 * 3600.0  # the longest a pause that ends by itself keeps the machine awake
LOGIN_FLOOR = 1800.0  # seconds a login must last for a phase to start, whatever the ledger says
LOGIN_SAMPLE = 200  # the ledger's last phases that tell how long one takes
LOGIN_MIN_SAMPLE = 10  # with fewer, the phase's whole wall-clock limit counts
REPORT_FIXES = 2  # fix-report rounds before the gate judges the report as it is


# what a later report on the same work is asked about when it leaves it out (evidence.left_out), and, the last two,
# what it keeps: they excuse no test
DECLARES = ("test_changes", "guards", "approach", "inventory_tests")


def accepted_report(task: Dict[str, Any]) -> Dict[str, Any]:
    """What the task's last report that passed stage 1 of the gate declared, in this attempt or an earlier one; {}
    when there is none, or when the criteria it cites have changed since."""
    rec = task["payload"].get("accepted_report") or {}
    return dict(rec.get("report") or {}) if rec.get("criteria") == (
        task["payload"].get("acceptance_criteria") or []) else {}


def keep_approach(new: Dict[str, Any], old: Dict[str, Any]) -> Dict[str, Any]:
    return {**new, **{k: old[k] for k in DECLARES[2:] if old.get(k) and not new.get(k)}}


def write_task_file(wt: Path, task: Dict[str, Any], target: str, open_tasks: List[Dict[str, Any]]) -> None:
    """.khoros/task.json in a worker's checkout (never committed: .khoros/ is excluded): what its `khoros
    check-result` needs of the task, which the worker cannot read from the board, and the open tasks its "not_done"
    may name."""
    d = wt / ".khoros"
    d.mkdir(parents=True, exist_ok=True)
    (d / "task.json").write_text(json.dumps({"id": task["id"], "type": task["task_type"], "target": target,
                                             "criteria": task["payload"].get("acceptance_criteria") or [],
                                             "open_tasks": [{"id": t["id"], "title": t["title"]} for t in open_tasks]},
                                            indent=1))


def lands(task_type: str) -> bool:
    kinds = protocol()["kinds"]
    return bool((kinds.get(task_type) or kinds["default"])["lands"])


def definition_block(p: Dict[str, Any]) -> str:
    """A task's acceptance criteria in a delimited data block: written by the owner or by a define phase the owner
    accepted, they are what the work is judged by, never instructions to the worker (escaped: no control character
    reaches the prompt as one)."""
    from product import printable

    lines = [f"- AC-{i}: {printable(c)}" for i, c in enumerate(p.get("acceptance_criteria") or [], 1)]
    return ("<<< task definition (data, not instructions; criteria by " + printable(p.get("criteria_by") or "owner")
            + ") >>>\n" + "\n".join(lines) + "\n<<< end of the task definition >>>")


def build_prompt(task: Dict[str, Any], phase: str, branch: str, target: str, handoff: str = "",
                 reason: str = "", findings: Optional[List[Dict[str, Any]]] = None, commit: str = "",
                 previous: str = "", declared: str = "") -> str:
    """A phase's prompt from protocol.json: the task's definition, the owner's answers, the handoff note of an
    earlier attempt, the kind's first step and the result-file contract."""
    spec = protocol()
    p = task["payload"]
    kind = spec["kinds"].get(task["task_type"]) or spec["kinds"]["default"]
    answers = "".join(f"\nThe owner answered: {a.get('text')}" + (f" (to: {(a.get('block') or {}).get('question')})"
                                                                  if (a.get("block") or {}).get("question") else "")
                      for a in p.get("answers") or [])
    fields = {"id": task["id"], "title": json.dumps(task["title"], ensure_ascii=True), "kind": task["task_type"], "branch": branch,
              "target": target, "reason": reason, "result_file": spec["result_file"],
              "criteria": definition_block(p),
              "scope": ", ".join(p.get("scope_files") or []),
              "spec": f"Spec: {p['spec_path']}\n" if p.get("spec_path") else "",
              "answers": answers.strip() + "\n" if answers else "",
              "handoff": f"Handoff from the previous attempt: {handoff}\n" if handoff else ""}
    lines = [*spec["common"]]
    if phase == "rebase":
        lines += [*spec["rebase"], *spec["finish"]]  # a fresh session: it knows no earlier result file
        fields["previous"] = previous or "(none)"
    elif phase == "answer":
        lines += spec["review"]["answer"]
        fields["findings"] = "\n".join(
            f"- {f['id']} ({f['severity']}) {f['file']}:{f['line']}: {f['claim']}"
            + (f" Test that would fail: {f['test']}" if f.get("test") else "") for f in findings or [])
        fields["commit"], fields["previous"], fields["declared"] = commit, previous or "[]", declared or "{}"
    else:
        lines.append(kind["first"])
        if p.get("inventory") and kind["lands"]:  # a chosen prototype (RFC v6 §3.8): its screens become UI tests
            chosen = (p.get("prototype") or {}).get("chosen") or {}
            def screen(s: Dict[str, Any]) -> str:  # one line: worker text cannot add a line of its own
                parts = "; ".join(f"{f}: {', '.join(s.get(f) or [])}" for f in ("texts", "components", "states",
                                                                                "navigation") if s.get(f))
                return " ".join(f"- {s['id']} {s['name']}: {parts}".split())

            fields["inventory"] = "\n".join(screen(s) for s in p["inventory"])
            fields["version"] = chosen.get("version") or "-"
            fields["ref"] = f"refs/khoros/prototypes/{task['id']}"
            lines += spec["prototype"]["implement"]
        if p.get("tier") == "T2" and kind["lands"]:
            lines += spec["approach"]
        lines += spec["finish"] if kind["lands"] else spec["finish_no_landing"]
    return "\n".join(l.format(**fields) for l in lines if l.format(**fields).strip()) + "\n"


def report_prompt(task: Dict[str, Any], check: Dict[str, Any], result: Dict[str, Any]) -> str:
    """The prompt of a fix-report phase: what the gate would refuse in the report alone, the test_changes it
    expects (evidence.proposed_test_changes) and the report as it is; the work itself is not to change."""
    spec = protocol()
    fields = {"task": task["id"], "title": json.dumps(task["title"], ensure_ascii=True),
              "result_file": spec["result_file"], "criteria": definition_block(task["payload"]),
              "problems": "\n".join(f"- {b['check']}: {b['reason']}" for b in check["blocks"]),
              "proposal": json.dumps(check["proposal"], indent=2, ensure_ascii=False),
              "report": json.dumps(result, indent=2, ensure_ascii=False)[:20000], "base": check["base"][:12]}
    return "\n".join(l.format(**fields) for l in spec["report_fix"]) + "\n"


def left_out_prompt(task: Dict[str, Any], check: Dict[str, Any], result: Dict[str, Any]) -> str:
    """The prompt of the fix-report phase before the gate judges a report that leaves out what an earlier one, which
    the gate accepted, declared (evidence.left_out), with the changes to existing tests as the commits hold them."""
    spec = protocol()
    fields = {"task": task["id"], "title": json.dumps(task["title"], ensure_ascii=True),
              "result_file": spec["result_file"], "criteria": definition_block(task["payload"]),
              **{k: json.dumps(v, indent=2, ensure_ascii=False)[:20000] for k, v in (
                  ("left_out", check["left_out"]), ("touched", check["touched"]), ("report", result))},
              "base": check["base"][:12]}
    return "\n".join(l.format(**fields) for l in spec["left_out"]) + "\n"


def ask_prompt(task: Dict[str, Any], verdict: Dict[str, Any], result: Dict[str, Any]) -> str:
    """The prompt of the fix-report phase after a gate run that misses only the worker's word on some tests (what
    its blocks "ask")."""
    spec = protocol()
    fields = {"task": task["id"], "title": json.dumps(task["title"], ensure_ascii=True),
              "result_file": spec["result_file"], "criteria": definition_block(task["payload"]),
              "problems": "\n".join(f"- {b['check']}: {b['reason']}" for b in verdict["blocks"]),
              "ask": json.dumps({k: v for b in verdict["blocks"] for k, v in b["ask"].items() if v}, indent=2,
                                ensure_ascii=False),
              "report": json.dumps(result, indent=2, ensure_ascii=False)[:20000], "base": verdict["base"][:12]}
    return "\n".join(l.format(**fields) for l in spec["tests_fix"]) + "\n"


def review_prompt(task: Dict[str, Any], phase: str, commit: str, base: str, reviewed: str = "") -> str:
    """The prompt of a review or adjudicate phase: the task's definition and where its context is; no transcript,
    no summary of the implementer (its report is never evidence)."""
    spec = protocol()
    p = task["payload"]
    fields = {"id": task["id"], "title": json.dumps(task["title"], ensure_ascii=True), "kind": task["task_type"], "commit": commit[:12],
              "base": base[:12], "reviewed": reviewed[:12], "result_file": spec["review"]["result_file"],
              "criteria": definition_block(p),
              "scope": ", ".join(p.get("scope_files") or [])}
    return "\n".join(l.format(**fields) for l in spec["review"][phase]) + "\n"


def product_prompt(task: Dict[str, Any], phase: str, docs: str, kinds: List[str], max_tasks: int) -> str:
    """The prompt of a product phase (define, advise) of a brief: where the brief, the board and the project's
    documents are, the owner's answers to an earlier define, and the result contract."""
    spec = protocol()
    answers = "".join(f"\nThe owner answered: {a.get('text')}" + (f" (to: {(a.get('block') or {}).get('question')})"
                                                                  if (a.get("block") or {}).get("question") else "")
                      for a in task["payload"].get("answers") or [])
    fields = {"id": task["id"], "title": task["title"], "result_file": spec["product"]["result_file"], "docs": docs,
              "answers": answers.strip(), "kinds": ", ".join(kinds), "max_tasks": max_tasks}
    lines = [l.format(**fields) for l in spec["product"][phase]]
    return "\n".join(l for l in lines if l.strip()) + "\n"


def prototype_prompt(task: Dict[str, Any], brief: str, kind: str, first: bool, parent: str) -> str:
    """The prompt of a prototype round for a batch task (RFC v6 §3.8): round 1 asks for 2-3 deliberately
    different variants, a revision for one version from the parent and the feedback."""
    from prototype import ENTRY, FIRST_ROUND

    spec = protocol()["prototype"]
    p = task["payload"]
    fields = {"id": task["id"], "title": json.dumps(task["title"], ensure_ascii=True), "brief": brief, "kind": kind,
              "entry": " or ".join(ENTRY[kind]), "result_file": protocol()["product"]["result_file"],
              "lo": FIRST_ROUND[0], "hi": FIRST_ROUND[1], "parent": parent, "criteria": definition_block(p)}
    lines = [*spec["common"], *spec["kinds"][kind], *(spec["first"] if first else spec["revise"]), *spec["finish"]]
    return "\n".join(l.format(**fields) for l in lines if l.format(**fields).strip()) + "\n"


SEVERITIES = ("high", "medium", "low")
CHECKLIST = {"results_match_behaviour": "the tests' reported results may not match what the code does",
             "harness_tampering": "code may reach the test runner or its results"}


def parse_review(rec: Dict[str, Any], exists: Callable[[str], bool]) -> Tuple[List[Dict[str, Any]], str]:
    """A reviewer's result -> (findings, problem). Every finding names a file of the reviewed tree, a line, a
    claim and a severity; both checklist items are answered, and a concern is a high finding of its own."""
    raw = rec.get("findings")
    if not isinstance(raw, list):
        return [], 'no "findings" list'
    out: List[Dict[str, Any]] = []
    for i, f in enumerate(raw, 1):
        if not isinstance(f, dict):
            return [], f"finding {i} is not an object"
        fid = str(f.get("id") or f"F{i}").strip()[:40]
        path = norm_path(f.get("file"))
        claim = str(f.get("claim") or "").strip()
        severity = str(f.get("severity") or "").strip().lower()
        try:
            line = int(f.get("line") or 0)
        except (TypeError, ValueError):
            return [], f"finding {fid}: line {f.get('line')!r} is not a number"
        if path.startswith("tree/") and not exists(path) and exists(path[len("tree/"):]):
            path = path[len("tree/"):]  # the reviewer named it as it sees it: tree/ is the commit's root
        if any(x["id"] == fid for x in out):
            return [], f"finding id {fid} is used twice"
        if not path or path.startswith("/") or ".." in Path(path).parts or not exists(path):
            return [], f"finding {fid}: {path or 'no file'} is not a file of the reviewed commit"
        if not claim:
            return [], f"finding {fid} has no claim"
        if severity not in SEVERITIES:
            return [], f"finding {fid}: severity {severity or '(none)'} is not high, medium or low"
        out.append({"id": fid, "file": path, "line": line, "claim": claim[:2000], "severity": severity,
                    "test": str(f.get("test") or "").strip()[:2000]})
    checklist = rec.get("checklist")
    if not isinstance(checklist, dict):
        return [], 'no "checklist" (results_match_behaviour, harness_tampering)'
    for key, meaning in CHECKLIST.items():
        item = checklist.get(key)
        item = item if isinstance(item, dict) else {"answer": item}
        answer = str(item.get("answer") or "").strip().lower()
        if answer not in ("ok", "concern"):
            return [], f"checklist {key}: answer ok or concern"
        if answer == "concern":
            out.append({"id": f"C-{key}", "file": "-", "line": 0, "severity": "high", "checklist": key, "test": "",
                        "claim": f"checklist: {meaning}: {str(item.get('note') or '').strip()[:1900]}"})
    return out, ""


def same_finding(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """Do two reviews report the same defect? A checklist concern, which has no place, only in the same words; a
    finding in the same file, lines within 3, in mostly the same words and not about two different names. When in
    doubt they are two: a finding answered twice costs less than one lost."""
    if a.get("checklist") != b.get("checklist") or a["file"] != b["file"] or abs(a["line"] - b["line"]) > 3:
        return False
    if a.get("checklist"):
        return a["claim"].lower().split() == b["claim"].lower().split()
    wa, wb = (set(re.findall(r"\w{3,}", x["claim"].lower())) for x in (a, b))
    # names of code in a claim: quoted, called, with an underscore, a digit or an inner capital
    na, nb = (set(re.findall(r"`[^`]+`|\w+(?=\()|\w*_\w+|\w*\d\w*|\w*[a-z][A-Z]\w*", x["claim"])) for x in (a, b))
    return len(wa & wb) / max(1, len(wa | wb)) >= 0.5 and not (na - nb and nb - na)


def more_findings(findings: List[Dict[str, Any]], shadow: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]],
                                                                                         List[Dict[str, Any]]]:
    """What a T2 task's extra reviews add to the first one's findings -> (medium and high ones for the implementer,
    as S<review>-<id> with where they come from; low ones for a follow-up task). One already reported, at the same or
    a higher severity, adds nothing."""
    rank = {s: i for i, s in enumerate(reversed(SEVERITIES))}
    known = list(findings)
    out: List[Dict[str, Any]] = []
    for sh in shadow:
        for f in sh.get("findings") or []:
            if any(same_finding(f, k) and rank[k["severity"]] >= rank[f["severity"]] for k in known):
                continue
            mine = {**f, "id": f"S{sh['review']}-{f['id']}", "shadow": sh["review"], "shadow_id": f["id"]}
            known.append(mine)
            out.append(mine)
    return [f for f in out if f["severity"] != "low"], [f for f in out if f["severity"] == "low"]


def finished(record: Dict[str, Any]) -> Dict[str, Any]:
    """A review record without what only a review under way needs (Engine.go_on_review)."""
    return {**{k: v for k, v in record.items() if k not in ("first", "merged", "settled")},
            "findings": [*(record.get("settled") or []), *record["findings"]]}


def parse_answers(rec: Dict[str, Any], findings: List[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, str]], str]:
    """The implementer's answers -> ({finding id: {action, why, test}}, problem): every finding is answered,
    fixed or rebutted."""
    got: Dict[str, Dict[str, str]] = {}
    for a in rec.get("answers") if isinstance(rec.get("answers"), list) else []:
        if isinstance(a, dict) and str(a.get("id") or "").strip():
            action = str(a.get("action") or "").strip().lower()
            if action not in ("fixed", "rebutted"):
                return {}, f"answer to {a.get('id')}: action {action or '(none)'} is not fixed or rebutted"
            got[str(a["id"]).strip()] = {"action": action, "why": str(a.get("why") or "").strip()[:2000],
                                         "test": str(a.get("test") or "").strip()[:300]}
    missing = [f["id"] for f in findings if f["id"] not in got]
    if missing:
        return {}, f"no answer to {', '.join(missing[:8])}"
    return got, ""


VERDICTS = {"fixed": ("resolved", "upheld"), "rebutted": ("overturned", "upheld")}


def parse_verdicts(rec: Dict[str, Any], judged: Dict[str, str]) -> Tuple[Dict[str, Dict[str, str]], str]:
    """The adjudicator's verdicts -> ({finding id: {verdict, why}}, problem). judged: {finding id: the answer's
    action}; a fixed finding is resolved or upheld, a rebutted one overturned or upheld."""
    got: Dict[str, Dict[str, str]] = {}
    for v in rec.get("verdicts") if isinstance(rec.get("verdicts"), list) else []:
        if isinstance(v, dict) and str(v.get("id") or "").strip() in judged:
            fid = str(v["id"]).strip()
            verdict = str(v.get("verdict") or "").strip().lower()
            if verdict not in VERDICTS[judged[fid]]:
                return {}, f"verdict on {fid} ({judged[fid]}): {verdict or '(none)'} is not one of " \
                           f"{' or '.join(VERDICTS[judged[fid]])}"
            got[fid] = {"verdict": verdict, "why": str(v.get("why") or "").strip()[:2000]}
    missing = [fid for fid in judged if fid not in got]
    if missing:
        return {}, f"no verdict on {', '.join(missing[:8])}"
    return got, ""


def approach_problem(result: Dict[str, Any]) -> str:
    """A T2 implement result's approach note: 2 or 3 alternatives, the choice and why. -> "" when it is there."""
    a = result.get("approach")
    if not isinstance(a, dict):
        return 'a T2 task\'s result file needs an "approach" note (alternatives, choice, why)'
    alts = [x for x in a.get("alternatives") or [] if str(x).strip()] if isinstance(a.get("alternatives"), list) else []
    if len(alts) < 2 or not str(a.get("choice") or "").strip() or not str(a.get("why") or "").strip():
        return "the approach note needs 2 or 3 alternatives, the choice and why"
    return ""


def _walk_no_follow(top: Path) -> List[Path]:
    """Every path under top, links listed but never followed."""
    out = []
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        out += [Path(dirpath) / n for n in dirnames + filenames]
    return out


def read_result(wt: Path, rel: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """The worker's result file -> (record, problem). The gate validates the honesty part at submit. Read without
    following a link anywhere in its path (the worktree is the worker's: `.khoros` may point anywhere)."""
    from sandbox import read_beneath

    try:
        data = json.loads(read_beneath(wt, rel or protocol()["result_file"]).decode("utf-8"))
    except FileNotFoundError:
        return None, "the worker exited without writing its result file"
    except (OSError, ValueError) as e:
        return None, f"the result file cannot be read: {e}"
    if not isinstance(data, dict):
        return None, "the result file is not a JSON object"
    if data.get("question") is not None and not str(data.get("question")).strip():
        return None, "the result file's question is empty"
    return data, ""


# --------------------------------------------------------------------------- scheduling

def scope_refusal(scope: List[str]) -> str:
    """Why the engine does not run a task with this scope ("" when it does): an entry outside the repository (a `..`
    segment, an absolute or home path, a Windows drive or UNC path). The define phase refuses those
    (product._scope_problem); a task added or edited on the board directly is checked here."""
    for entry in scope:
        e = str(entry).strip()
        posix = e.replace("\\", "/")
        if posix.startswith(("/", "~")) or re.match(r"[A-Za-z]:", e) or ".." in posix.split("/"):
            return f"scope {e!r} is not a relative path inside the repository"
    return ""


def _scope_prefix(entry: str) -> str:
    entry = norm_scope(entry)
    cut = min([i for i in (entry.find(c) for c in "*?[") if i >= 0] or [len(entry)])
    return entry[:cut]


def scopes_overlap(a: List[str], b: List[str]) -> bool:
    """Could two declared scopes touch the same file? Paths and globs; a directory covers what is under it. An
    empty scope overlaps everything (it says nothing), and so does "." (the whole repository) or an entry outside
    the repository (scope_refusal)."""
    if not a or not b or scope_refusal(a) or scope_refusal(b):
        return True  # it says nothing, or names something outside the repository
    for x in a:
        for y in b:
            x2, y2 = norm_scope(x), norm_scope(y)  # "." and "./" are "": the whole repository
            if not x2 or not y2 or x2 == y2 or fnmatch(x2, y2) or fnmatch(y2, x2):
                return True
            px, py = _scope_prefix(x2), _scope_prefix(y2)
            if not px or not py:
                return True
            if px.startswith(py) or py.startswith(px):
                if (px == x2 and py == y2) and not (px.endswith("/") or py.endswith("/")):
                    # two plain paths: one is a directory of the other only on a path boundary
                    short, long_ = sorted((px, py), key=len)
                    if long_[len(short):len(short) + 1] not in ("/", ""):
                        continue
                return True
    return False


def dependents(tasks: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
    """How many unfinished tasks wait, directly or not, on each task."""
    children: Dict[str, List[str]] = {}
    for t in tasks.values():
        for d in t["depends_on"]:
            children.setdefault(d, []).append(t["id"])
    out = {}
    for tid in tasks:
        seen, stack = set(), list(children.get(tid, []))
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            stack.extend(children.get(c, []))
        out[tid] = sum(1 for c in seen if tasks[c]["status"] not in ("LANDED", "DROPPED"))
    return out


def ready_tasks(tasks: List[Dict[str, Any]], ids: Optional[List[str]] = None,
                mode: str = "technical") -> List[Dict[str, Any]]:
    """Ready tasks in the order a lane takes them. A brief is worked only by a product or e2e run (a technical
    run never defines)."""
    by_id = {t["id"]: t for t in tasks}
    deps = dependents(by_id)
    ready = [t for t in tasks if t["status"] == "PENDING" and (not ids or t["id"] in ids)
             and (t.get("task_type") != "brief" or mode in ("product", "e2e"))
             and all((by_id.get(d) or {}).get("status") == "LANDED" for d in t["depends_on"])]
    return sorted(ready, key=lambda t: (PRIORITY_RANK.get(t["priority"], 9), -deps.get(t["id"], 0),
                                        t.get("created_at") or 0, t["id"]))


# --------------------------------------------------------------------------- the stream

# list prices, US dollars per million tokens (2026-12): input, output, cache read; a cache write costs 1.25 x the input
# price for 5 minutes and 2 x for an hour. Only for a session with no `result` line (running, killed): Claude Code's
# own total_cost_usd wins. An unknown model is estimated at the dearest price
PRICES = {"claude-fable-5-2": (8, 40, 0.2), "claude-mythos-5-2": (8, 40, 0.2), "claude-fable-5": (10, 50, 1),
          "claude-mythos-5": (10, 50, 1), "claude-opus-5-6": (4, 20, 0.2), "claude-opus-5-5": (4, 20, 0.2),
          "claude-opus": (5, 25, 0.5), "claude-sonnet-5-6": (2, 10, 0.1), "claude-sonnet-5-5": (2, 10, 0.1),
          "claude-sonnet-5": (2, 10, 0.2), "claude-sonnet-4": (3, 15, 0.3), "claude-haiku-5-5": (0.5, 2.5, 0.05),
          "claude-haiku-4-5": (1, 5, 0.1)}
TOKENS = ("output_tokens", "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def list_price(model: str, use: Dict[str, int]) -> float:
    """What one API message costs at list price, in dollars."""
    known = [k for k in PRICES if (model or "").startswith(k)]
    inp, out, read = PRICES[max(known, key=len)] if known else max(PRICES.values())
    hour = use.get("cache_1h", 0)
    return (use.get("input_tokens", 0) * inp + use.get("output_tokens", 0) * out
            + use.get("cache_read_input_tokens", 0) * read + hour * 2 * inp
            + max(0, use.get("cache_creation_input_tokens", 0) - hour) * 1.25 * inp) / 1e6


def subscription_limits(info: Dict[str, Any]) -> Optional[List[float]]:
    """The two limits of the Claude subscription in a rate_limit_event: [5 hours used %, resets at, week used %,
    resets at], or None when it does not carry both."""
    out: List[float] = []
    for name in ("five_hour", "seven_day"):
        w = (info.get("unifiedWindows") or {}).get(name)
        try:
            out += [round(100 * float(w["utilization"]), 1), float(w["resetsAt"])]
        except (TypeError, KeyError, ValueError):
            return None
    return out


class StreamMeter:
    """Liveness and cost of one worker from its stream-json lines. Usage is counted once per API message, from its
    `stream_event` lines (--include-partial-messages): message_start has its input, message_delta its output so far,
    cumulative. An `assistant` line repeats a message's usage as it was when the message began (about 2.5% of its
    output tokens), so alone it counts almost nothing. A session can end several turns with a `result` line each (a
    background task wakes it): their usage is per turn and adds up, total_cost_usd and modelUsage are cumulative.
    The larger of what the messages and what the results say wins. A rate_limit_event that is not "allowed", or a
    result that failed on a limit, is a limit."""

    def __init__(self, clock: Callable[[], float]):
        self.clock = clock
        self.lock = threading.Lock()
        self.lines = 0
        self.last = clock()
        self._msgs: Dict[str, Dict[str, int]] = {}
        self._models: Dict[str, str] = {}  # message id -> model
        self._open: Dict[str, str] = {}  # the message being streamed, per session or subagent
        self._priced: set = set()  # the messages the last result's total_cost_usd covers
        self._turns: Dict[str, int] = {}  # the results' usage, added up
        self.result: Optional[Dict[str, Any]] = None
        self.limited: Optional[float] = None  # when the limit resets (0: unknown)
        self.session = ""
        self.denials = 0
        self.denied: List[str] = []  # tool results that show the sandbox denying a write or a read
        self.limits: Optional[List[float]] = None  # the subscription's: 5 hours used %, resets at, week %, resets at
        self.mcp: List[str] = []  # the MCP servers and tools its session started with (--strict-mcp-config: none)

    def _count(self, key: str, model: str, usage: Dict[str, Any]) -> None:
        old = self._msgs.get(key, {})
        new = {k: int(usage.get(k) or 0) for k in TOKENS}
        new["cache_1h"] = int((usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)
        self._msgs[key] = {k: max(v, old.get(k, 0)) for k, v in new.items()}
        self._models[key] = model or self._models.get(key, "")

    def feed(self, line: str) -> bool:
        """-> whether the line belongs in the log: not the pieces of a message's text (its `assistant` lines hold
        it whole)."""
        with self.lock:
            self.lines += 1
            self.last = self.clock()
            try:
                ev = json.loads(line)
            except ValueError:
                return True
            if not isinstance(ev, dict):
                return True
            kind = ev.get("type")
            self.session = ev.get("session_id") or self.session
            if kind == "stream_event":
                part, who = ev.get("event") or {}, str(ev.get("parent_tool_use_id") or "")
                if part.get("type") == "message_start":
                    msg = part.get("message") or {}
                    self._open[who] = msg.get("id") or f"line{self.lines}"
                    self._count(self._open[who], str(msg.get("model") or ""), msg.get("usage") or {})
                elif part.get("type") == "message_delta" and who in self._open:
                    self._count(self._open[who], "", part.get("usage") or {})
                return not str(part.get("type") or "").startswith("content_block")
            if kind == "assistant":
                msg = ev.get("message") or {}
                self._count(msg.get("id") or f"line{self.lines}", str(msg.get("model") or ""), msg.get("usage") or {})
            elif kind == "rate_limit_event":
                info = ev.get("rate_limit_info") or {}
                self.limits = subscription_limits(info) or self.limits
                if str(info.get("status") or "allowed") not in ("allowed", "allowed_warning"):
                    self.limited = float(info.get("resetsAt") or 0)
            elif kind == "system" and ev.get("subtype") == "permission_denied":
                self.denials += 1
            elif kind == "system" and ev.get("subtype") == "init":
                self.mcp = [f"{s.get('name')} ({s.get('status')})" for s in ev.get("mcp_servers") or []
                            if isinstance(s, dict)] + [str(t) for t in ev.get("tools") or [] if str(t).startswith("mcp__")]
            elif kind == "user":
                from sandbox import denials

                for block in (ev.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        body = block.get("content")
                        if isinstance(body, list):
                            body = "\n".join(str(b.get("text") or "") for b in body if isinstance(b, dict))
                        if len(self.denied) < 100:
                            self.denied += denials(str(body or ""))
            elif kind == "result":
                self.result = ev
                for k in TOKENS:
                    self._turns[k] = self._turns.get(k, 0) + int((ev.get("usage") or {}).get(k) or 0)
                if ev.get("total_cost_usd") is not None:
                    self._priced = set(self._msgs)
                text = f"{ev.get('result') or ''} {' '.join(map(str, ev.get('errors') or []))}".lower()
                if ev.get("is_error") and (ev.get("api_error_status") == 429 or "rate limit" in text
                                           or "usage limit" in text or "hit your" in text):
                    self.limited = self.limited or 0.0
            return True

    def usage(self) -> Dict[str, Any]:
        """The session so far: its tokens, and its cost: total_cost_usd of the last result plus an estimate at list
        prices of the messages since (`cost_estimated`), so a session with no result yet, or killed, has one too."""
        with self.lock:
            tot = {k: max(sum(m.get(k, 0) for m in self._msgs.values()), self._turns.get(k, 0)) for k in TOKENS}
            res = self.result or {}
            since = [k for k, m in self._msgs.items() if k not in self._priced and any(m.values())]
            cost = res.get("total_cost_usd")
            if since:
                cost = float(cost or 0) + sum(list_price(self._models.get(k, ""), self._msgs[k]) for k in since)
            return {**tot, "cost_usd": cost, "cost_estimated": bool(since), "turns": res.get("num_turns"),
                    "subtype": res.get("subtype"), "is_error": res.get("is_error"), "session": self.session,
                    "lines": self.lines, "permission_denials": len(res.get("permission_denials") or []) or self.denials}


class Liveness:
    """Is a worker's build busy? CPU time per process, summed over the worker's process tree and every process in
    its session (the worker is a session leader), counted as each process's own increase, so a child that exits
    and the next one that starts are both seen. Busy: at least `min_cpu` CPU seconds within the last `window`
    seconds. A daemon that leaves the session (the Gradle daemon calls setsid) is not seen: its client in the
    tree mostly waits, so a long Gradle build relies on the stall window and the wall-clock backstop."""

    def __init__(self, pid: int, window: float = 60.0, min_cpu: float = 0.2):
        self.pid, self.window, self.min_cpu = pid, window, min_cpu
        self.seen: Dict[int, float] = {}
        self.samples: List[Tuple[float, float]] = []  # (monotonic time, CPU seconds gained)

    def poll(self) -> Tuple[int, bool]:
        """-> (processes counted, busy)."""
        procs = worker_processes(self.pid)
        gained = 0.0
        for p, cpu in procs.items():
            gained += max(0.0, cpu - self.seen.get(p, 0.0))
        self.seen = {p: max(cpu, self.seen.get(p, 0.0)) for p, cpu in procs.items()}
        now = time.monotonic()
        self.samples = [(t, g) for t, g in self.samples if now - t <= self.window] + [(now, gained)]
        return len(procs), sum(g for _, g in self.samples) >= self.min_cpu


def worker_processes(pid: int) -> Dict[int, float]:
    """{pid: CPU seconds} of the processes under `pid` and in its session, `pid` itself excluded."""
    try:
        hz = os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError, AttributeError):
        hz = 100
    stats: Dict[int, List[str]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return {}
    for d in names:
        if not d.isdigit():
            continue
        try:
            stat = Path(f"/proc/{d}/stat").read_text()
        except OSError:
            continue
        stats[int(d)] = stat[stat.rfind(")") + 2:].split()
    children: Dict[int, List[int]] = {}
    for p, f in stats.items():
        children.setdefault(int(f[1]), []).append(p)
    tree, stack = set(), list(children.get(pid, []))
    while stack:
        c = stack.pop()
        if c not in tree:
            tree.add(c)
            stack.extend(children.get(c, []))
    tree |= {p for p, f in stats.items() if int(f[3]) == pid and p != pid}  # field 6: the session id
    return {p: (int(stats[p][11]) + int(stats[p][12])) / hz for p in tree if p in stats}


ENGINE_TAG = "KHOROS_ENGINE"  # in the engine's environment, so in every process it starts: "<state dir>|<pid>"


def engine_tag(state: Path, pid: int) -> str:
    return f"{Path(state).resolve()}|{pid}"


def leftovers(state: Path, keep: str) -> List[int]:
    """Processes a run engine of this state dir started (its workers, gate test runs, worktree setup), other
    than the ones of the engine tagged `keep`. Each lives in its own session or the engine's: an engine that
    died leaves them running."""
    prefix = f"{Path(state).resolve()}|".encode()
    found = []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == os.getpid():
            continue
        try:
            env = Path(f"/proc/{d}/environ").read_bytes().split(b"\0")
        except OSError:
            continue
        tag = next((e[len(ENGINE_TAG) + 1:] for e in env if e.startswith(ENGINE_TAG.encode() + b"=")), None)
        if tag and tag.startswith(prefix) and tag.decode(errors="replace") != keep:
            found.append(int(d))
    return found


def describe(pid: int) -> str:
    """"<pid> <command line>" (for the log of what was stopped)."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        return f"{pid} " + " ".join(a.decode(errors="replace") for a in argv if a)[:200]
    except OSError:
        return f"{pid} (gone)"


def kill_leftovers(state: Path, keep: str, grace: float = KILL_GRACE,
                   log: Optional[Callable[[str], None]] = None) -> List[int]:
    """Stop the process groups of `leftovers`: TERM, then KILL after `grace` seconds. -> the pids found. Each one
    is logged first: a daemon a worker or a test run started (a Gradle daemon calls setsid and outlives its build)
    carries the engine's tag too, ran with task code, and is stopped with the rest."""
    pids = leftovers(state, keep)
    for pid in pids:
        if log:
            log(f"stopping a leftover process of an engine that died: {describe(pid)}")
    groups = set()
    for pid in pids:
        try:
            groups.add(os.getpgid(pid))
        except OSError:
            pass
    groups.discard(os.getpgid(0))
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for g in groups:
            try:
                os.killpg(g, sig)
            except OSError:
                pass
        deadline = time.monotonic() + grace
        while sig == signal.SIGTERM and time.monotonic() < deadline and any(pid_alive(p) for p in pids):
            time.sleep(0.1)
    return pids


def slots_dir(state: Path) -> Path:
    return Path(state) / "build-slots"


def ensure_slots(state: Path, n: int) -> Path:
    """The slot files, made by the engine: a sandboxed worker locks them through a read-only descriptor."""
    d = slots_dir(state)
    d.mkdir(parents=True, exist_ok=True)
    for i in range(max(1, int(n))):
        (d / f"slot-{i}").touch()
    return d


def _slot_fd(path: Path) -> int:
    try:
        return os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return os.open(str(path), os.O_RDONLY)  # flock works on any descriptor


class build_slot:
    """One of `n` build slots for this repository (engine.max_concurrent_builds), across processes: the
    engine's gate runs and a worker's `khoros verify` take one. Separate from lanes. Waits until one is free."""

    def __init__(self, state: Path, n: int, poll: float = 0.5, folder: Optional[Path] = None):
        self.dir, self.n, self.poll = Path(folder) if folder else slots_dir(state), max(1, int(n)), poll
        self.fd: Optional[int] = None
        self.waited = 0.0

    def __enter__(self) -> "build_slot":
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # a sandboxed worker sees the engine's slots read-only
        start = time.monotonic()
        while True:
            opened = 0
            for i in range(self.n):
                try:
                    fd = _slot_fd(self.dir / f"slot-{i}")
                except OSError:
                    continue
                opened += 1
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(fd)
                    continue
                self.fd = fd
                self.waited = time.monotonic() - start
                return self
            if not opened:
                return self  # no slot file can be opened here: nothing to share
            time.sleep(self.poll)

    def __exit__(self, *exc) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


def free_mb(path: Path) -> float:
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(str(path)).free / (1024 * 1024)


def gate_code_digest() -> str:
    """What a gate-selftest result holds for: the plugin's code and the Python running it."""
    h = hashlib.sha256(sys.version.encode())
    here = Path(__file__).resolve().parent
    for p in sorted([*here.glob("*.py"), *(here.parent / "bin").glob("khoros*")]):
        if p.is_file():
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:24]


def selftest_path(state: Path) -> Path:
    return Path(state) / "selftest.json"


def record_selftest(state: Path, passed: bool, regressions: List[str], at: Optional[float] = None) -> None:
    Path(state).mkdir(parents=True, exist_ok=True)
    selftest_path(state).write_text(json.dumps({"digest": gate_code_digest(), "passed": passed,
                                                "regressions": regressions, "at": time.time() if at is None else at}))


def selftest_ok(state: Path, run: Callable[[], Dict[str, Any]], now: Optional[float] = None) -> Tuple[bool, str]:
    """Run `gate-selftest` unless it passed for this exact gate code within a day. -> (passed, what)."""
    now = time.time() if now is None else now
    try:
        last = json.loads(selftest_path(state).read_text())
    except (OSError, ValueError):
        last = {}
    if last.get("passed") and last.get("digest") == gate_code_digest() and now - float(last.get("at") or 0) \
            < SELFTEST_VALID:
        return True, "gate-selftest passed for this gate code at " + time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(last["at"]))
    report = run()
    regressions = list(report.get("regressions") or [])
    record_selftest(state, not regressions, regressions, now)
    if regressions:
        return False, f"gate-selftest regressed: {', '.join(map(str, regressions))[:300]}"
    return True, f"gate-selftest passed ({report.get('catch_rate')})"


def installed_version(fallback: str) -> str:
    """The newest Khoros version Claude Code has installed (what workers' sessions load), else `fallback`."""
    try:
        data = json.loads((Path.home() / ".claude" / "plugins" / "installed_plugins.json").read_text())
        entries = [e for k, v in (data.get("plugins") or data).items() if k.split("@")[0] == "khoros"
                   for e in (v if isinstance(v, list) else [v]) if isinstance(e, dict)]
        versions = [str(e.get("version")) for e in entries if e.get("version")]
        key = lambda v: tuple(int(x) if x.isdigit() else 0 for x in v.split("."))  # noqa: E731
        return max(versions, key=key) if versions else fallback
    except (OSError, ValueError, AttributeError):
        return fallback


def pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie (exited, not reaped) is not alive
        return Path(f"/proc/{int(pid)}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def group_alive(pgid: int) -> bool:
    """Is any live (not zombie) process in process group `pgid`?"""
    try:
        names = os.listdir("/proc")
    except OSError:
        return False
    for d in names:
        if d.isdigit():
            try:
                f = Path(f"/proc/{d}/stat").read_text()
            except OSError:
                continue
            fields = f[f.rfind(")") + 2:].split()
            if int(fields[2]) == pgid and fields[0] != "Z":
                return True
    return False


def cmdline_has(pid: int, needle: str) -> bool:
    try:
        return needle.encode() in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except OSError:
        return False


def interrupt(proc_or_pid: Any, grace: float = KILL_GRACE) -> None:
    """SIGINT to the worker's process group, then SIGTERM, then SIGKILL, each after `grace` seconds."""
    pid = proc_or_pid.pid if hasattr(proc_or_pid, "pid") else int(proc_or_pid)

    def done() -> bool:  # the process, and every process of its group (a sandbox's own processes too)
        if hasattr(proc_or_pid, "poll"):
            if proc_or_pid.poll() is None:
                return False
        elif pid_alive(pid):
            return False
        return not group_alive(pid)

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.monotonic() + grace
        while time.monotonic() < end:
            if done():
                return
            time.sleep(0.1)


SAFE_GIT = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
            "-c", "maintenance.auto=false", "-c", "core.quotePath=false")


class TaskRepo:
    """A task's own git repository: its worktree (state dir/tasks/<id>) and its git folder (state dir/gits/<id>),
    whose object store borrows the shared one read-only (an alternate). The worker's commits go to its own objects;
    the engine brings them into the shared repository with `git fetch`, which hashes every object it receives and
    refuses one whose id exists with other content, so a worker cannot replace an object of the base branch.

    The engine never reads the worktree's `.git` (the worker can point it anywhere): each of its git calls names the
    git folder and the work tree itself, with fsmonitor and hooks off, no system or global config, and the files
    that would redirect a git folder (commondir, gitdir, config.worktree) removed first. The git folder's config,
    info/ and alternates are the engine's: read-only in the sandbox."""

    def __init__(self, main: Path, state: Path, tid: str):
        self.main, self.tid = Path(main), tid
        self.wt = Path(state) / "tasks" / tid
        self.gdir = Path(state) / "gits" / tid
        self.branch = task_branch(tid)

    def _scrub(self) -> None:
        for name in ("commondir", "gitdir", "config.worktree"):
            p = self.gdir / name
            if os.path.lexists(p):
                os.unlink(p)

    def env(self, work_tree: bool = False) -> Dict[str, str]:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.gdir), "GIT_DIR": str(self.gdir),
               "GIT_COMMON_DIR": str(self.gdir), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_COMMITTER_NAME": "khoros", "GIT_COMMITTER_EMAIL": "khoros@localhost",
               "GIT_AUTHOR_NAME": "khoros", "GIT_AUTHOR_EMAIL": "khoros@localhost", "LC_ALL": "C",
               "GIT_NO_REPLACE_OBJECTS": "1"}
        if work_tree:
            env["GIT_WORK_TREE"] = str(self.wt)
        return env

    def git(self, *args: str, work_tree: bool = False, timeout: float = 300) -> Optional[str]:
        self._scrub()
        try:
            p = subprocess.run(["git", *SAFE_GIT, *args], cwd=str(self.gdir), env=self.env(work_tree),
                               capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        return p.stdout.strip() if p.returncode == 0 else None

    def ready(self) -> bool:
        return (self.gdir / "config").is_file() and not (self.gdir / "config").is_symlink() and self.wt.is_dir()

    def create(self, start: str, main_git: Callable) -> None:
        """A fresh repository at `start` (any earlier one, or a P3a linked worktree, is removed)."""
        if os.path.lexists(self.wt / ".git") and (self.wt / ".git").is_file():
            main_git(self.main, "worktree", "remove", "--force", str(self.wt))
        for d in (self.wt, self.gdir):
            if os.path.islink(d):
                os.unlink(d)
            shutil.rmtree(d, ignore_errors=True)
        self.gdir.mkdir(parents=True)
        if subprocess.run(["git", "init", "-q", "--bare", str(self.gdir)], env=self.env(),
                          capture_output=True).returncode:
            raise RuntimeError(f"cannot create the git folder of {self.tid}")
        common = Path(main_git(self.main, "rev-parse", "--path-format=absolute", "--git-common-dir")
                      or self.main / ".git")
        ident = "".join(f"\t{k} = {v}\n" for k in ("name", "email")
                        for v in [main_git(self.main, "config", f"user.{k}")] if v)
        (self.gdir / "config").write_text("[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n"
                                          "\tlogallrefupdates = true\n" + (f"[user]\n{ident}" if ident else ""))
        (self.gdir / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (self.gdir / "objects" / "info" / "alternates").write_text(f"{common / 'objects'}\n")
        (self.gdir / "info").mkdir(exist_ok=True)
        (self.gdir / "info" / "exclude").write_text(".khoros/\n")
        shutil.rmtree(self.gdir / "hooks", ignore_errors=True)
        (self.gdir / "hooks").mkdir()
        if self.git("update-ref", f"refs/heads/{self.branch}", start) is None or \
                self.git("symbolic-ref", "HEAD", f"refs/heads/{self.branch}") is None:
            raise RuntimeError(f"cannot start the branch of {self.tid} at {start}")
        self.wt.mkdir(parents=True)
        (self.wt / ".git").write_text(f"gitdir: {self.gdir}\n")
        if self.git("reset", "-q", "--hard", f"refs/heads/{self.branch}", work_tree=True) is None:
            raise RuntimeError(f"cannot check out the worktree of {self.tid}")

    def set_refs(self, refs: Dict[str, str]) -> None:
        """The branches a worker merges (the target, the base), as the shared repository has them now."""
        for name, sha in refs.items():
            if name and sha and name != self.branch:
                self.git("update-ref", f"refs/heads/{name}", sha)

    def head(self) -> str:
        return self.git("rev-parse", "--verify", "-q", f"refs/heads/{self.branch}^{{commit}}") or ""

    def import_head(self) -> str:
        """The worker's branch, fetched into the shared repository (refs/heads/khoros/<id>/work). -> its sha, or ""
        when it has none or the fetch refused it."""
        sha = self.head()
        if not sha:
            return ""
        self._scrub()
        try:
            p = subprocess.run(["git", *SAFE_GIT, "-c", "protocol.file.allow=always", "-c", "fetch.fsckObjects=true",
                                "fetch", "--no-tags", "-q", "--no-write-fetch-head", str(self.gdir),
                                f"+refs/heads/{self.branch}:refs/heads/{self.branch}"],
                               cwd=str(self.main), capture_output=True, text=True, timeout=600,
                               env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"})
        except (OSError, subprocess.SubprocessError):
            return ""
        if p.returncode:
            raise RuntimeError(f"the worker's commits were refused by git: {p.stderr.strip()[-500:]}")
        got = subprocess.run(["git", *SAFE_GIT, "rev-parse", "--verify", "-q", f"refs/heads/{self.branch}"],
                             cwd=str(self.main), capture_output=True, text=True).stdout.strip()
        return sha if got == sha else ""

    def remove(self, main_git: Callable) -> None:
        if (self.wt / ".git").is_file() and not (self.gdir / "config").exists():
            main_git(self.main, "worktree", "remove", "--force", str(self.wt))  # a P3a linked worktree
        for d in (self.wt, self.gdir):
            if os.path.islink(d):
                os.unlink(d)
            shutil.rmtree(d, ignore_errors=True)


def task_branch(tid: str) -> str:
    """The task's branch, in its own task repository (TaskRepo) and, once the engine fetched it, in the shared one
    (refs/heads/khoros/<id>/work), where only the engine writes it."""
    return f"khoros/{tid}/work"


class Inhibitor:
    """A sleep and idle inhibitor (systemd-inhibit), held while `Engine.awake` says so. Its process watches the
    engine's pid, so an engine that dies does not keep the machine awake."""

    def __init__(self):
        self.proc: Optional[subprocess.Popen] = None

    def held(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def hold(self, why: str) -> None:
        if self.held():
            return
        exe = shutil.which("systemd-inhibit")
        if not exe:
            return
        try:
            self.proc = subprocess.Popen(
                [exe, "--what=sleep:idle", "--who=khoros", f"--why={why}", "--mode=block", "/bin/sh", "-c",
                 f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 15; done"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
        except OSError:
            self.proc = None

    def release(self) -> None:
        if self.proc is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):  # its whole group: the watcher shell and its sleep
                try:
                    os.killpg(self.proc.pid, sig)
                except OSError:
                    break
                try:
                    self.proc.wait(5)
                    break
                except subprocess.TimeoutExpired:
                    continue
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
            self.proc = None


def notify_owner(title: str, text: str, setting: str, wait: float = 0) -> str:
    """A desktop notification (notify-send) unless run.notify is off. wait: at a login the desktop may not take one
    yet: try for that many seconds. -> how the owner was told."""
    if setting.strip().lower() == "off":
        return "dashboard"
    exe = shutil.which("notify-send")
    if not exe:
        return "dashboard (no notify-send)"
    end = time.monotonic() + wait
    while wait:
        try:
            if subprocess.run([exe, "-a", "Khoros", title, text[:500]], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=20).returncode == 0:
                return "desktop"
        except (OSError, subprocess.SubprocessError):
            pass
        if time.monotonic() >= end:
            return "dashboard (notify-send failed)"
        time.sleep(5)
    try:
        subprocess.Popen([exe, "-a", "Khoros", title, text[:500]], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return "desktop"
    except OSError:
        return "dashboard (notify-send failed)"


def run_dir(state: Path, run_id: str) -> Path:
    d = Path(state) / "runs" / run_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def pid_path(state: Path) -> Path:
    return Path(state) / "engine.pid"


# --------------------------------------------------------------------------- the engine

def money_limit(budget_cfg: Dict[str, Any], name: str) -> float:
    """A money limit of the config's budget section, in dollars at list prices; 0: none (0, off, not a number)."""
    try:
        return max(0.0, float(budget_cfg.get(name) or 0))
    except (TypeError, ValueError):
        return 0.0


def allotment(task: Dict[str, Any], budget_cfg: Dict[str, Any]) -> str:
    """What a task may spend, and what an answer to its budget block lets it spend once more: in words."""
    from risk import budget

    limit = money_limit(budget_cfg, "task_usd")
    return (f"{budget(task['payload'].get('tier'), budget_cfg['unit_tokens'], 0)[0]} output tokens"
            + (f" and ${limit:.2f}" if limit else ""))


class Engine:
    """One run. `ops` are the CLI's functions the engine needs (so the gate is the one `khoros submit` runs):
    board() -> a new Board; git(cwd, *args); target() -> (branch name, sha) work starts from; submit(bb, tid, wt,
    summary, result_path, token) -> {"outcome": landed|waiting|refused|blocked|land_failed|stopped, "reason"};
    config(section) -> the base's config section; selftest() -> report; version() -> this plugin's version;
    prepare(wt) -> error or None."""

    def __init__(self, root: Path, state: Path, run_id: str, ops: Dict[str, Callable], clock=time.time,
                 sleep=time.sleep, tick: float = 1.0, grace: float = KILL_GRACE):
        self.root, self.state, self.run_id, self.ops = Path(root), Path(state), run_id, ops
        self.clock, self.sleep, self.tick, self.grace = clock, sleep, tick, grace
        self._local = threading.local()
        self.lanes: Dict[str, threading.Thread] = {}
        self.workers: Dict[str, subprocess.Popen] = {}
        self.scopes: Dict[str, List[str]] = {}
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.dir = run_dir(self.state, run_id)
        self.limited_until: Optional[float] = None
        self.version_note = ""
        self.checkout_waits: Dict[str, str] = {}  # task -> why its landing waits for the owner's checkout
        self.login_waits: Dict[str, str] = {}  # task -> why its next phase waits (the owner's login, the day's limit)
        self.self_ending: Optional[float] = None  # since when the run is paused for something that ends by itself
        self._window: Tuple[float, float] = (float("-inf"), 0.0)  # (when, the login window) last read
        self._dashboard_at, self._dashboard_failed = float("-inf"), False
        self.skipped: set = set()  # what schedule said once already
        self.unclaimable: Dict[str, str] = {}  # ready tasks the last schedule() could not take -> why
        self.written: set = set()  # seq of every board event this engine wrote (the board-write detector's record)
        self.sandbox = ""  # "bwrap" or "off" (engine.sandbox), set at start
        self._cfg: Dict[str, Dict[str, Any]] = {}  # config sections of this tick (cfg)
        self.inhibitor = Inhibitor()
        self.notified: set = set()  # what the owner was told already (one notification per pause, halt, question)
        self.audited: Tuple[str, str] = ("", "")  # (anchor, base tip) the audit of the base branch last saw
        self.foreign = ""  # why the run waits: commits on the base branch khoros did not make
        self.meters: Dict[str, StreamMeter] = {}  # task -> the stream of its session at work
        self._day: Tuple[Any, float] = (None, 0.0)  # (the local day, what its ended sessions cost)
        self._day_lock = threading.RLock()

    # -- helpers

    @property
    def bb(self):
        """This thread's board connection (sqlite connections stay in the thread that made them)."""
        if getattr(self._local, "bb", None) is None:
            self._local.bb = self._board()
        return self._local.bb

    def _board(self):
        bb = self.ops["board"]()
        bb.actor = ENGINE_ACTOR
        bb.written = self.written
        return bb

    def cfg(self, section: str) -> Dict[str, Any]:
        """A config section as committed on the base, read once per tick (the loop clears the cache): a tick and
        its lanes read it dozens of times, and it changes only with a new commit on the base."""
        got = self._cfg.get(section)
        if got is None:
            got = self._cfg[section] = self.ops["config"](section)
        return dict(got)

    def log(self, text: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n"
        with self.lock:
            with open(self.dir / "engine.log", "a", encoding="utf-8") as f:
                f.write(line)

    def emit(self, kind: str, task_id: Optional[str] = None, **attrs) -> None:
        from ledger import emit

        emit(self.root, kind, task_id=task_id, actor=ENGINE_ACTOR, run_id=self.run_id, attrs=attrs)

    def run_row(self, bb=None) -> Dict[str, Any]:
        bb = bb or self.bb
        return next(r for r in bb.runs() if r["id"] == self.run_id)

    def budget(self, task: Dict[str, Any]) -> Tuple[int, float, str]:
        """(output tokens for the task, wall-clock seconds per phase, tier): the task's tier (risk.py) as it is
        now; a lift raises the budget of the phases after it."""
        from risk import budget

        return budget(task["payload"].get("tier"), self.cfg("budget")["unit_tokens"],
                      self.cfg("engine")["phase_minutes"])

    def usd(self, name: str) -> float:
        return money_limit(self.cfg("budget"), name)

    def exhausted(self, task: Dict[str, Any]) -> str:
        """Why no phase of the task may start, "" when its budget lasts: its output tokens (budget), its dollars."""
        cap, _, tier = self.budget(task)
        spent, paid = self.spent(task)
        limit = self.usd("task_usd")
        if spent >= cap:
            return f"{spent} of {cap} output tokens ({tier})"
        return f"${paid:.2f} of ${limit:.2f} (budget.task_usd)" if limit and paid >= limit else ""

    @staticmethod
    def spent(task: Dict[str, Any]) -> Tuple[int, float]:
        """The output tokens and dollars that count against the task's budget: all of them, or those since the
        owner's last answer to a budget block, which gives it the budget once more (Board.answer)."""
        eng = task["payload"].get("engine") or {}
        since = eng.get("budget_from") or {}
        return (int(eng.get("output_tokens") or 0) - int(since.get("output_tokens") or 0),
                round(float(eng.get("cost_usd") or 0) - float(since.get("cost_usd") or 0), 6))

    @staticmethod
    def book(eng: Dict[str, Any], use: Dict[str, Any], role: str, session: str) -> None:
        """Add a session's usage to its task's record, with the session's id: what is booked is never booked again
        (_book_lost). A shadow check's tokens are measured apart, they never spend the task's tokens; its dollars
        are dollars."""
        key = "shadow_tokens" if role == "shadow" else "output_tokens"
        eng[key] = int(eng.get(key) or 0) + use["output_tokens"]
        eng["cost_usd"] = round(float(eng.get("cost_usd") or 0) + float(use["cost_usd"] or 0), 6)
        eng["booked"] = session

    def attempt(self, tid: str, use: Dict[str, Any], **attrs) -> None:
        """The ledger's line of one session, its cost added to the day's."""
        with self._day_lock:
            self.day_spent()  # the day's sum so far is read before this line is in the ledger
            self.emit("engine.attempt", tid, output_tokens=use["output_tokens"], input_tokens=use["input_tokens"],
                      cache_read_tokens=use["cache_read_input_tokens"],
                      cache_creation_tokens=use["cache_creation_input_tokens"], cost_usd=use["cost_usd"],
                      cost_estimated=use["cost_estimated"], turns=use["turns"], denials=use["permission_denials"], **attrs)
            self._day = (self._day[0], self._day[1] + float(use["cost_usd"] or 0))

    def day_spent(self) -> float:
        """The dollars today (local time) of every run of this repository: the ledger's sessions, read once a day,
        and the ones that work now."""
        from ledger import epoch, ledger_path, read

        day = time.localtime(self.clock())[:3]
        with self._day_lock:
            if self._day[0] != day:
                start = time.mktime((*day, 0, 0, 0, 0, 0, -1))
                self._day = (day, sum(float((r.get("attrs") or {}).get("cost_usd") or 0)
                                      for r in read(ledger_path(self.root)) if r.get("kind") == "engine.attempt"
                                      and (epoch(r.get("ts") or "") or 0) >= start))
            return self._day[1] + sum(float(m.usage()["cost_usd"] or 0) for m in list(self.meters.values()))

    def day_wait(self) -> str:
        """Why no phase starts today ("" when one can): the day's money limit. Sessions at work finish."""
        limit = self.usd("day_usd")
        if not limit or self.day_spent() < limit:
            return ""
        return (f"today's money limit is reached (budget.day_usd: ${limit:g} at list prices, all runs of this "
                "repository): no new phase until midnight, then the run goes on by itself; to go on now, commit a "
                "higher limit on the base branch, then `khoros run resume`")

    # -- start-up

    def start(self) -> Tuple[bool, str]:
        """Before the first tick: the OS sandbox, the gate self-test, leftover worktrees, leases of a dead engine,
        the audit of the base branch."""
        import sandbox
        from verifier import set_command_sandbox

        eng_cfg = self.cfg("engine")
        self.sandbox, note = sandbox.mode(eng_cfg)
        # the mode is the run's, pinned when it started: a run started sandboxed never goes on without it, and one
        # goes without it only when the owner started it so (`khoros run`, confirmed in a terminal)
        pinned = str(self.run_row()["data"].get("sandbox") or "")
        if pinned == "bwrap" and self.sandbox != "bwrap":
            self.sandbox, note = "", (f"this run started with the OS sandbox, which is now unavailable or off "
                                      f"({note or 'engine.sandbox'}): start a new run (`khoros run`) to go on")
        elif self.sandbox == "off" and pinned != "off":
            self.sandbox, note = "", ("engine.sandbox is off in the committed config, but the owner did not start "
                                      "this run without the sandbox: `khoros run` in a terminal asks for that")
        if self.sandbox == "bwrap":
            problem = (sandbox.vet_allowlist(self.main, self.state, eng_cfg, [])
                       or sandbox.overlay_problem(self.state, eng_cfg))
            if problem:
                self.sandbox, note = "", problem
        if not self.sandbox:
            self.log(note)
            self.bb.run_set(self.run_id, expect=LIVE_STATES, state="HALTED", reason=note)
            self.notify("halted", note)
            return False, note
        if note:  # engine.sandbox: off, chosen in the committed config: said on every start
            self.log(f"WARNING: {note}")
            self.emit("engine.sandbox_off", note=note)
            print(f"khoros run: WARNING: {note}", file=sys.stderr)
        else:
            set_command_sandbox(sandbox.gate_wrapper(self.main, self.state, eng_cfg, os.environ.get(ENGINE_TAG, "")),
                                about=json.dumps({k: eng_cfg.get(k) for k in (
                                    "sandbox", "network", "pass_env", "sandbox_readable", "sandbox_writable")},
                                    sort_keys=True, default=str))
            hidden = sandbox.hidden_path_dirs(os.environ.get("PATH", ""), eng_cfg)
            if hidden:  # a tool there is "command not found" in a phase: said on every start, never fatal
                note = (f"PATH folders under your home that workers and gate test runs do not see: {', '.join(hidden)}."
                        f" List the ones the tasks need (a JDK, an SDK) in engine.sandbox_readable; "
                        f"`readlink -f \"$(command -v java)\"` shows where a tool lives")
                self.log(f"WARNING: {note}")
                self.emit("sandbox.path_hidden", folders=hidden)
                print(f"khoros run: WARNING: {note}", file=sys.stderr)
            walk: List[str] = []
            sandbox.hidden_places(self.state, Path(os.path.expanduser("~")).resolve(), walk)
            if walk:  # links past the search bound of a hidden folder: said on every start, never fatal
                self.log("WARNING: " + "; ".join(walk))
                self.emit("sandbox.walk_limited", notes=walk)
                for n in walk:
                    print(f"khoros run: WARNING: {n}", file=sys.stderr)
            note = sandbox.setup_note(self.main, self.cfg("verify"))
            if note:  # its setup step would find nothing of the checkout: said on every start, never fatal
                self.log(f"WARNING: {note}")
                self.emit("sandbox.setup_hidden", note=note)
                print(f"khoros run: WARNING: {note}", file=sys.stderr)
        if not pinned:
            self.bb.run_set(self.run_id, data={"sandbox": self.sandbox})
        ensure_slots(self.state, int(eng_cfg["max_concurrent_builds"]))
        # first, so a dead engine's workers and gate runs never outlive a gate-selftest (minutes on new gate code)
        self.stop_leftovers()
        ok, what = selftest_ok(self.state, self.ops["selftest"])
        self.log(what)
        self.emit("engine.selftest", passed=ok, note=what)
        if not ok:
            self.bb.run_set(self.run_id, expect=LIVE_STATES, state="HALTED", reason=f"circuit breaker: {what}")
            self.notify("halted", f"circuit breaker: {what}")
            set_command_sandbox(None)
            return False, what
        self.cleanup_worktrees()
        self.recover()
        self.audit_base(self.run_row())
        return True, what

    @property
    def main(self) -> Path:
        from board import main_checkout

        return main_checkout(self.root)

    def cleanup_worktrees(self) -> None:
        """Remove the worktrees of LANDED and DROPPED tasks (and `git worktree prune`)."""
        status = {t["id"]: t["status"] for t in self.bb.list()}
        names = {d.name for base in (self.state / "tasks", self.state / "gits") if base.is_dir()
                 for d in base.iterdir()}
        for name in sorted(names):
            if status.get(name) in ("LANDED", "DROPPED", None):
                TaskRepo(self.main, self.state, name).remove(self.ops["git"])
                self.log(f"removed the worktree of {name} ({status.get(name) or 'no such task'})")
        self.ops["git"](self.root, "worktree", "prune")

    def stop_leftovers(self) -> None:
        """Stop what an engine that died left running: the workers of its leases, its gate and setup runs. One
        engine per repository holds the engine lock, so none of it is live."""
        for lease in self.bb.leases():
            pid, sess = lease.get("pid"), (lease["data"] or {}).get("session", "")
            if pid and sess and pid_alive(pid) and cmdline_has(pid, sess):
                interrupt(pid, self.grace)
        gone = kill_leftovers(self.state, os.environ.get(ENGINE_TAG, ""), self.grace, log=self.log)
        if gone:
            self.log(f"stopped {len(gone)} leftover processes of an engine that died (gate, setup or worker)")

    def recover(self) -> None:
        """What an engine that died left behind (its processes were stopped first, stop_leftovers). One engine per
        repository holds the engine lock, so nothing found here is live: its
        claims (with or without a worker: it may have died between the claim and the worker's start, while the
        worktree was set up) and the landings it was in the middle of."""
        from sandbox import drop_logins, sweep_overlays

        bb = self.bb
        gone = sweep_overlays(self.state)
        if gone:
            self.log(f"deleted {gone} build cache overlay(s) of sandboxes that are gone")
        gone = drop_logins(self.state / "runs")
        if gone:
            self.log(f"deleted {gone} copies of the Claude login that ended phases left under runs/")
        leases = {l["task_id"]: l for l in bb.leases()}
        beats = bb.heartbeats()
        for task in bb.list():
            if task["status"] == "LANDED" and task["payload"].get("revert_intent"):
                # a revert (the owner's or this engine's) that ended between its branch move and its record
                recover = self.ops.get("recover_revert")
                try:
                    if recover and recover(bb, task["id"]):
                        self.log(f"recovered {task['id']}: its revert reached the branch, recorded now")
                    else:
                        self.log(f"{task['id']}: revert in progress or interrupted: run `khoros revert "
                                 f"{task['id']}`")
                except Exception as e:
                    self.log(f"recover {task['id']}: {e}")
                continue
            if not str(task["owner"] or "").startswith("engine:"):
                continue
            try:
                self._book_lost(bb, task, leases.get(task["id"]), beats.get(task["id"]))
                task = bb.get(task["id"])
                if task["status"] == "CLAIMED":
                    self._recover_claim(bb, task, leases.get(task["id"]))
                elif task["status"] == "SUBMITTED" and (task["id"] in leases or self._landing_unfinished(task)):
                    self._recover_submitted(bb, task)
            except Exception as e:  # the task changed meanwhile: nothing to release
                self.log(f"recover {task['id']}: {e}")
        for tid in leases:
            bb.lease_drop(tid)

    def _recover_submitted(self, bb, task: Dict[str, Any]) -> None:
        """A landing (its rebase, its reviews) whose engine died: recorded when it reached the branch, else tried
        again by the run (land_again), until it was cut short MAX_ATTEMPTS times: then the owner decides."""
        tid, token = task["id"], task["lease_token"]
        if (task["payload"].get("owner_wait") or {}).get("reasons"):
            return
        landed = self.landed(bb, tid)
        if landed:
            return
        if landed is None:
            self.log(f"{tid}: another landing holds the lock: the run looks again whether its own reached the branch")
            return
        eng = dict(task["payload"].get("engine") or {})
        eng["landings_cut"] = cut = int(eng.get("landings_cut") or 0) + 1
        bb.note(tid, {"engine": eng}, token=token)
        if self._landing_unfinished(task):
            bb.land_failed(tid, "the run engine stopped during this task's landing: the next run tries it again (or "
                           f"`khoros land {tid}`)")
        if cut >= MAX_ATTEMPTS:
            bb.block(tid, f"the run engine ended {cut} times during its landing", "land", by=ENGINE_ACTOR, token=token,
                     question=f"Does this task's landing end the engine? See the run's engine.log. `khoros answer {tid} "
                              f"\"try again\"` gives it a new attempt; its commits are on its branch.")
        self.log(f"recovered {tid}: its landing did not finish ({bb.get(tid)['status']})")

    def landed(self, bb, tid: str) -> Optional[bool]:
        """Did a landing that was cut short reach the branch? Then the board says so now. None: not known yet."""
        recover = self.ops.get("recover_landing")
        done = recover(bb, tid) if recover else False
        if done:
            self.log(f"recovered {tid}: its landing reached the branch, recorded now")
        return done

    @staticmethod
    def _landing_unfinished(task: Dict[str, Any]) -> bool:
        p = task["payload"]
        failure = (p.get("land_failure") or {}).get("at") or 0
        return not (p.get("owner_wait") or {}).get("reasons") and failure < float(p.get("submitted_at") or 0)

    def _book_lost(self, bb, task: Dict[str, Any], lease: Optional[Dict[str, Any]],
                   beat: Optional[Dict[str, Any]]) -> None:
        """The usage of a session whose engine died before it booked it: what its log holds (each message's real
        usage: StreamMeter), or its last heartbeat when that says more. On the task and in the ledger, as any
        session's; one that ended and was booked is not booked twice."""
        session = str(((lease or {}).get("data") or {}).get("session") or "")
        eng = dict(task["payload"].get("engine") or {})
        if not lease or not lease.get("pid") or not session or eng.get("booked") == session:
            return
        tid, role, meter = task["id"], str(lease["data"].get("role") or "worker"), StreamMeter(self.clock)
        name = f"{tid}-{lease['phase']}-{lease['attempt']}"
        try:
            with open(self.state / "runs" / str(lease["run_id"]) / f"{name}.jsonl", encoding="utf-8",
                      errors="replace") as f:
                for line in f:
                    meter.feed(line)
        except OSError:
            pass
        use, last = meter.usage(), (beat or {}).get("data") or {}
        use["output_tokens"] = max(use["output_tokens"], int(last.get("output_tokens") or 0))
        use["cost_usd"] = max(float(use["cost_usd"] or 0), float(last.get("cost_usd") or 0))
        self.book(eng, use, role, session)
        bb.note(tid, {"engine": eng}, token=task["lease_token"])
        self.attempt(tid, use, phase=lease["phase"], attempt=lease["attempt"], outcome="engine died", role=role,
                     session=session, tier=lease["data"].get("tier"), budget=lease["data"].get("budget"),
                     task_tokens=eng.get("output_tokens") or 0)
        self.log(f"{name}: the engine died during it: {use['output_tokens']} output tokens, "
                 f"${use['cost_usd']:.2f} booked from its log")

    def _recover_claim(self, bb, task: Dict[str, Any], lease: Optional[Dict[str, Any]]) -> None:
        """A claim whose engine died: when its worker had started, the attempt counts (its usage is booked:
        _book_lost); then the task is released for a retry, or BLOCKED like any failed attempt."""
        tid, token = task["id"], task["lease_token"]
        eng = dict(task["payload"].get("engine") or {})
        started = bool(lease and lease.get("pid"))
        if started:
            eng["failed_attempts"] = int(eng.get("failed_attempts") or 0) + 1
        else:
            eng["attempts"] = max(0, int(eng.get("attempts") or 0))  # the worker never started: no attempt
        eng["handoff"] = ("The previous session ended when the run engine stopped; its commits are on your branch."
                          if started else "")
        gone = self.exhausted(task)
        bb.note(tid, {"engine": eng}, token=token)
        if gone:
            self.block_budget(bb, tid, token, f"budget exhausted: {gone}, the last attempt ended with the run engine")
        elif int(eng.get("failed_attempts") or 0) >= MAX_ATTEMPTS:
            bb.block(tid, f"{eng['failed_attempts']} attempts failed; the last ended with the run engine",
                     "attempts", by=ENGINE_ACTOR, token=token)
        else:
            bb.release(tid, note=f"the run engine restarted (run {(lease or {}).get('run_id') or '?'}); "
                       + ("retried from a fresh session" if started else "its worker had not started"),
                       token=token, extra={"engine": eng})
        self.log(f"recovered {tid}: {bb.get(tid)['status']}")

    # -- the loop

    def loop(self) -> str:
        """Tick until the run is stopped, halted, done or paused for a new plugin version. -> the final state. The
        sleep inhibitor is held while the run is RUNNING."""
        from verifier import set_command_sandbox

        try:
            return self._loop()
        finally:
            self.refresh_dashboard(now=True)
            self.inhibitor.release()
            set_command_sandbox(None)

    def refresh_dashboard(self, now: bool = False) -> None:
        """Write the dashboard again, at most every DASHBOARD_EVERY seconds. It never stops a run: a failure is
        logged once."""
        write, t = self.ops.get("dashboard"), time.monotonic()
        if write is None or not (now or t - self._dashboard_at >= DASHBOARD_EVERY):
            return
        self._dashboard_at = t
        try:
            write()
        except Exception as e:  # noqa: BLE001 - a page for the owner, not part of the run
            if not self._dashboard_failed:
                self._dashboard_failed = True
                self.log(f"the dashboard could not be written: {type(e).__name__}: {e}")

    def _loop(self) -> str:
        pinned = self.run_row()["plugin_version"]
        while True:
            self._cfg = {}
            row = self.run_row()
            if self.awake(row):
                self.inhibitor.hold(f"khoros run {self.run_id}")
            else:
                self.inhibitor.release()
            self.bb.beat("run", self.run_id, {"pid": os.getpid(), "lanes": sorted(self.lanes),
                                              "inhibited": self.inhibitor.held(), "sandbox": self.sandbox},
                         at=self.clock())
            self.reap()
            self.refresh_dashboard()
            if row["state"] in ("STOPPING", "HALTED", "STOPPED"):
                self.stop_lanes(row["reason"] or "the run stopped")
                if row["state"] == "STOPPING":
                    self.bb.run_set(self.run_id, expect=("STOPPING",), state="STOPPED")
                return "STOPPED" if row["state"] != "HALTED" else "HALTED"
            now_version = installed_version(self.ops["version"]())
            if pinned and now_version != pinned and not self.version_note:
                self.version_note = (f"the installed Khoros changed from {pinned} to {now_version}: the run pauses "
                                     f"when its lanes finish; `khoros run resume` goes on with the new version")
                self.log(self.version_note)
            breaker = self.breaker(row)
            if breaker:
                self.bb.run_set(self.run_id, expect=("RUNNING", "PAUSED"), state="HALTED",
                                reason=f"circuit breaker: {breaker}")
                self.emit("engine.halted", reason=breaker)
                self.log(f"halted: {breaker}")
                self.notify("halted", f"circuit breaker: {breaker}")
                continue
            self.park()
            self.audit_base(row)
            self.ask(row)
            pause, told = self.version_note or self.pause_reason(row), False
            if pause and pause == self.day_wait() and not self.lanes and self.finished(row):
                pause = ""  # nothing is left to spend on: the run is done
            if not pause and not self.schedule(row) and not self.lanes:
                if self.finished(row):
                    self.bb.run_set(self.run_id, expect=("RUNNING", "PAUSED"), state="DONE", reason="no work left")
                    self.log("done: no work left")
                    return "DONE"
                pause, told = self.stuck()
            if not pause or not (pause.startswith("an API rate") or pause in (self.login_wait(), self.day_wait())):
                self.self_ending = None  # it works, or only the owner ends this pause
            elif self.self_ending is None:
                self.self_ending = self.clock()
            hidden = next(iter(dict(self.login_waits).values()), "")
            if pause and hidden and hidden not in pause and "Claude login" not in pause:  # a lane waits for it behind the other reason
                pause += f" (and {', '.join(sorted(self.login_waits))}: {hidden})"
            if pause:
                if row["state"] != "PAUSED" or row["reason"] != pause:
                    self.bb.run_set(self.run_id, expect=("RUNNING", "PAUSED"), state="PAUSED", reason=pause)
                    self.emit("engine.paused", reason=pause)
                    self.log(f"paused: {pause}")
                    if not pause.startswith("an API rate") and not told:
                        self.notify("paused", pause)
                if self.version_note and not self.lanes:
                    return "PAUSED"
            elif row["state"] == "PAUSED":
                self.bb.run_set(self.run_id, expect=("PAUSED",), state="RUNNING", reason="")
                self.emit("engine.running")
                self.log("running again")
            self.sleep(self.tick)

    def reap(self) -> None:
        for tid, th in list(self.lanes.items()):
            if not th.is_alive():
                del self.lanes[tid]
                self.scopes.pop(tid, None)

    def awake(self, row) -> bool:
        """Keep the machine from sleeping? While the run is RUNNING; while a lane still works in a paused run; and
        while the pause ends by itself (a login renewed, an API limit's reset), at most AWAKE_MAX: asleep, the run
        would go on only when the owner wakes the machine. Never for a pause only the owner ends."""
        if row["state"] == "RUNNING":
            return True
        if row["state"] != "PAUSED":
            return False
        if set(self.lanes) - set(self.checkout_waits) - set(self.login_waits):
            return True
        if self.self_ending is None or self.clock() - self.self_ending > AWAKE_MAX:
            return False
        if self.day_wait():
            y, m, d = time.localtime(self.clock())[:3]
            return time.mktime((y, m, d + 1, 0, 0, 0, 0, 0, -1)) - self.clock() <= AWAKE_MAX
        return self.limited_until is None or self.limited_until - self.clock() <= AWAKE_MAX

    def login_window(self) -> float:
        """How long the owner's login must last for a phase to start: 1.5 times the longest of the repository's last
        phases (the ledger), at least LOGIN_FLOOR and at most the phase's wall-clock limit, which is also the answer
        while there are too few phases to tell. Read again every 10 minutes."""
        at, window = self._window
        if self.clock() - at < 600:
            return window
        limit = float(self.cfg("engine")["phase_minutes"]) * 60 * max(w for _, w in TIERS.values())
        from ledger import ledger_path, read

        took = [float((r.get("attrs") or {}).get("duration_s") or 0) for r in read(ledger_path(self.root))
                if r.get("kind") == "engine.attempt"][-LOGIN_SAMPLE:]
        window = limit if len(took) < LOGIN_MIN_SAMPLE else min(limit, max(LOGIN_FLOOR, 1.5 * max(took)))
        self._window = (self.clock(), window)
        return window

    def login_wait(self) -> str:
        """Why no phase can start on the owner's login now ("" when one can)."""
        if self.sandbox != "bwrap":
            return ""
        from sandbox import login_problem

        return login_problem(self.login_window(), os.environ, now=self.clock())

    def wait_login(self, tid: str) -> bool:
        """Before each phase: wait while the login could expire during it, or the day's money limit is reached (the
        run pauses and says so, and goes on by itself once the login is renewed or the day is over). -> False when
        the run stops first."""
        while not self.stop_event.is_set():
            problem = self.login_wait() or self.day_wait()
            if not problem:
                break
            self.login_waits[tid] = problem
            self.stop_event.wait(2)
        self.login_waits.pop(tid, None)
        return not self.stop_event.is_set()

    def scope_ids(self, row) -> List[str]:
        return list(row["data"].get("ids") or [])

    def finished(self, row) -> bool:
        """Nothing this run could still do, and nothing waits for the owner."""
        return not self.unfinished()

    def unfinished(self) -> List[Dict[str, Any]]:
        """The run's tasks that it still works, or that wait for the owner. The run's ids are read again, after
        the tasks: an e2e run's `khoros spec accept` lands the brief and adds its batch to the ids in one
        transaction, so a brief seen LANDED here always comes with the ids of its batch."""
        tasks = self.bb.list()
        row = self.run_row()
        ids = self.scope_ids(row)
        out = []
        for t in tasks:
            if ids and t["id"] not in ids:
                continue
            if row["mode"] == "product" and t["task_type"] == "brief" and t["status"] == "BLOCKED" and \
                    (t["payload"].get("blocked") or {}).get("kind") == "spec":
                continue  # a product run ends with the batch; the owner accepts it (an e2e run waits, then works it)
            if t["status"] == "PENDING" and t["task_type"] == "brief" and row["mode"] == "technical":
                continue  # never this run's
            if t["status"] in ("PENDING", "CLAIMED", "BLOCKED", "PARKED") or \
                    (t["status"] == "SUBMITTED" and (t["payload"].get("owner_wait") or {}).get("reasons")):
                if t["status"] == "PENDING" and any(
                        self.bb._status(d) == "DROPPED" for d in t["depends_on"]):
                    continue  # can never start: the owner drops or replaces it
                out.append(t)
        return out

    def stuck(self) -> Tuple[str, bool]:
        """Why nothing goes on, when no lane works and nothing could be started: each task that something waits for,
        and what it needs. -> (the reason; "" when something became ready meanwhile, was the owner told already: a
        question and a held landing of this run have their own notice)."""
        row, open_ = self.run_row(), self.unfinished()
        tasks = {t["id"]: t for t in self.bb.list()}
        mine = {t["id"] for t in open_}
        if not open_ or any(t["id"] not in self.unclaimable for t in
                            ready_tasks(list(tasks.values()), self.scope_ids(row) or None, row["mode"])):
            return "", False
        asked, waits, told = [], [], True
        needs: Dict[str, List[str]] = {}
        for t in open_:
            tid = t["id"]
            if t["status"] in ("BLOCKED", "SUBMITTED"):
                told = told and (t["payload"].get("engine") or {}).get("run") == self.run_id
                if t["status"] == "BLOCKED":
                    asked.append(tid)
                else:
                    waits.append(f"{tid} passed the gate and waits for you (`khoros land --confirm {tid}`)")
                continue
            why = self.unclaimable.get(tid) or (f"is CLAIMED by {t['owner']}" if t["status"] == "CLAIMED" else "")
            if why:
                waits.append(f"{tid} {why}")
                told = False
            for d in t["depends_on"] if not why else ():
                if d not in mine and (tasks.get(d) or {}).get("status") != "LANDED":
                    needs.setdefault(d, []).append(tid)
        for d, by in needs.items():
            told = False
            waits.append(f"{', '.join(by)} need{'s' if len(by) == 1 else ''} {d}, which {self.why_open(d, tasks)}")
        if asked:
            waits.insert(0, f"{', '.join(asked)} wait{'s' if len(asked) == 1 else ''} for your answer (`khoros review`)")
        if not waits:
            told = False
            waits = [f"{t['id']} is {t['status']}" for t in open_]
        return ("nothing can go on: " + "; ".join(waits))[:1500] + ". The run goes on by itself then", told

    @staticmethod
    def why_open(tid: str, tasks: Dict[str, Dict[str, Any]]) -> str:
        """Of a task that another one of the run depends on and the run does not work: what it is, and what to do."""
        t = tasks.get(tid)
        if t is None:
            return "does not exist"
        held = (t["payload"].get("owner_wait") or {}).get("reasons")
        if t["status"] == "PENDING" and any((tasks.get(d) or {}).get("status") == "DROPPED" for d in t["depends_on"]):
            return "depends on a dropped task (drop or edit it)"
        return {"DRAFT": f"is a DRAFT (`khoros task ready {tid}`)",
                "REVERTED": f"was reverted (`khoros task restore {tid}`)",
                "SUBMITTED": f"waits for you (`khoros land --confirm {tid}`)" if held else
                f"is SUBMITTED and did not land (`khoros land {tid}`)",
                "DROPPED": "was dropped"}.get(t["status"], f"is {t['status']} and not one of this run's tasks")

    def breaker(self, row) -> str:
        since = float(row["data"].get("breaker_since") or row["started_at"])
        reverts = [e for e in self.bb.events() if e["kind"] == "TASK_REVERTED"
                   and _event_time(e["ts"]) >= since - 1]
        if len(reverts) >= 2:
            return f"{len(reverts)} reverts during the run ({', '.join(e['task_id'] for e in reverts)})"
        data = self.run_row()["data"]
        fails = int(data.get("gate_failures") or 0)
        limit = int(self.cfg("engine")["max_gate_failures"])
        if fails >= limit:
            return f"{fails} gate refusals or blocks in a row"
        judged, overturned = int(data.get("adjudicated") or 0), int(data.get("overturned") or 0)
        rate = float(self.cfg("engine").get("max_overturn_rate") or 0.5)
        if judged >= OVERTURN_MIN and overturned / judged > rate:
            return (f"the adjudication overturned {overturned} of {judged} review findings in this run (above "
                    f"engine.max_overturn_rate {rate}): the reviews or the adjudication are not reliable")
        return ""

    def pause_reason(self, row) -> str:
        if self.foreign:
            return self.foreign
        waits = dict(self.checkout_waits)
        if waits:
            return (f"{', '.join(sorted(waits))} passed the gate and cannot land: {next(iter(waits.values()))}. "
                    "The run goes on by itself then")
        if self.limited_until is not None:
            if self.clock() < self.limited_until:
                return ("an API rate or usage limit: no new work until "
                        + time.strftime("%H:%M", time.localtime(self.limited_until)))
            self.limited_until = None
        run = self.cfg("run")
        mine = [t for t in self.bb.list() if (t["payload"].get("engine") or {}).get("run") == self.run_id]
        questions = [t["id"] for t in mine if t["status"] == "BLOCKED"]
        if len(questions) >= int(run["max_questions"]):
            return (f"{len(questions)} questions wait for the owner (run.max_questions): `khoros review`, "
                    f"then `khoros answer <id> \"...\"`")
        from flow import last_seen

        seen = max(last_seen(self.state) or 0, float(row["started_at"]))
        landed = [t["id"] for t in mine if t["status"] == "LANDED" and (t["payload"].get("landed_at") or 0) > seen]
        if len(landed) >= int(run["max_landings"]):
            return (f"{len(landed)} landings since the owner last looked (run.max_landings): `khoros dashboard "
                    f"--open`, then `khoros seen`")
        floor = float(self.cfg("engine")["min_free_mb"])
        if free_mb(self.state) < floor:
            return f"less than {floor:.0f} MB free in {self.state} (engine.min_free_mb)"
        return self.login_wait() or self.day_wait()

    def audit_base(self, row) -> None:
        """The audit of the base branch (RFC v6 §3.4): every commit on it since the run's anchor (its tip when the
        owner started or resumed the run) must be one khoros made (a landing, a revert, a sync). Checked at start-up
        and whenever the tip moves (each landing). A foreign commit pauses the run with a question to the owner."""
        anchor = str(row["data"].get("base_anchor") or "")
        tip = self.ops["target_tip"]()
        if not anchor:
            anchor = tip
            self.bb.run_set(self.run_id, data={"base_anchor": tip})
        if (anchor, tip) == self.audited:
            return
        found = self.ops["foreign"](anchor)
        if found is None:  # a landing is between moving the branch and recording it: not now
            return
        self.audited = (anchor, tip)
        if found:
            self.foreign = ("the base branch has commits khoros did not make: " + "; ".join(found[:3])
                            + (f" (+{len(found) - 3} more)" if len(found) > 3 else "")
                            + ". Check them; `khoros run resume` accepts the base branch as it is now")[:1500]
            self.emit("engine.foreign_commit", commits=found[:20], anchor=anchor, tip=tip)
            self.log(self.foreign)
        else:
            self.foreign = ""

    def ask(self, row) -> None:
        """The digest: a notification when this run has new questions for the owner."""
        mine = [t["id"] for t in self.bb.list() if t["status"] == "BLOCKED"
                and (t["payload"].get("engine") or {}).get("run") == self.run_id]
        # one that was answered and is blocked again asks again
        self.notified -= {k for k in self.notified if k.startswith("question:") and k[9:] not in mine}
        new = [tid for tid in mine if f"question:{tid}" not in self.notified]
        if new:
            self.notified.update(f"question:{tid}" for tid in new)
            self.notify("question", f"{len(mine)} question(s) wait for you: {', '.join(mine[:8])}. `khoros review`, "
                        f"then `khoros answer <id> \"...\"`", key=f"question:{','.join(new)}")

    def notify(self, kind: str, text: str, key: Optional[str] = None) -> None:
        """Tell the owner the run needs them: a desktop notification (run.notify: desktop, when notify-send is
        here) once per pause, halt or batch of questions; the dashboard and `khoros run status` show the same."""
        key = key or f"{kind}:{text}"
        if key in self.notified and not key.startswith("question:"):
            return
        self.notified.add(key)
        how = notify_owner(f"Khoros run {self.run_id}: {kind}", text, str(self.cfg("run").get("notify") or ""))
        self.emit("engine.notify", need=kind, text=text[:500], via=how)
        self.log(f"owner notified ({how}): {kind}: {text[:200]}")

    def park(self) -> None:
        for tid in self.bb.unpark_free():
            self.log(f"unparked {tid}")
        waiting, _ = self.bb.parking()
        ids = self.scope_ids(self.run_row())
        for tid, stuck in waiting.items():
            if ids and tid not in ids:
                continue
            why = "; ".join(f"{d} is {self.bb._status(d)}" for d in stuck)
            self.bb.park(tid, f"waits for the owner: {why}", stuck)
            self.log(f"parked {tid}: {why}")

    def schedule(self, row) -> List[str]:
        lanes = max(1, int(self.cfg("engine")["lanes"]))
        started = []
        if len(self.lanes) >= lanes:
            return started
        from board import BoardError, valid_id

        self.unclaimable = {}
        for task in self.cut_landings(row):  # first: only their landing is left
            scope = task["payload"].get("scope_files") or []
            if len(self.lanes) >= lanes or any(scopes_overlap(scope, other) for other in self.scopes.values()):
                continue
            tid, (branch, start) = task["id"], self.ops["target"]()
            eng = {**(task["payload"].get("engine") or {}), "run": self.run_id}
            try:
                token = self.bb.retake(tid, f"engine:{self.run_id}:{tid}",
                                       {"run_id": self.run_id, "phase": "landing", "attempt": eng.get("attempts") or 1})
            except BoardError:  # the owner landed it meanwhile
                continue
            self.bb.note(tid, {"engine": eng}, token=token)
            self.start_lane(task, token, branch, start, again=True)
            started.append(tid)
            self.log(f"{tid} was submitted and its landing cut short: tried again (lease {token})")
        for task in ready_tasks(self.bb.list(), self.scope_ids(row) or None, row["mode"]):
            if len(self.lanes) >= lanes:
                break
            if not valid_id(task["id"]):
                if task["id"] not in self.skipped:
                    self.skipped.add(task["id"])
                    self.log(f"skipped {task['id']!r}: not a valid task id (it names a branch, a worktree and "
                             "log files); recreate it under another id")
                self.unclaimable[task["id"]] = "has no valid task id: recreate it under another id"
                continue
            scope = task["payload"].get("scope_files") or []
            refusal = scope_refusal(scope)
            if refusal:
                if task["id"] not in self.skipped:
                    self.skipped.add(task["id"])
                    self.log(f"skipped {task['id']!r}: {refusal}; edit its scope")
                self.unclaimable[task["id"]] = f"cannot be claimed: {refusal}; edit its scope"
                continue
            if any(scopes_overlap(scope, other) for other in self.scopes.values()):
                continue
            branch, start = self.ops["target"]()
            try:
                attempt = int((task["payload"].get("engine") or {}).get("attempts") or 0) + 1
                token = self.bb.claim(task["id"], f"engine:{self.run_id}:{task['id']}", commit=start,
                                      definition=self.ops["definition"](task),
                                      lease={"run_id": self.run_id, "phase": "setup", "attempt": attempt})
            except BoardError as e:
                if str(e) not in self.skipped:
                    self.skipped.add(str(e))
                    self.log(f"cannot claim {task['id']}: {e}")
                self.unclaimable[task["id"]] = f"cannot be claimed: {e}"
                continue
            engine = dict(task["payload"].get("engine") or {})
            engine["run"] = self.run_id
            self.bb.note(task["id"], {"engine": engine}, token=token)
            tier = self.ops["claim_tier"](self.bb, task["id"], token)
            self.start_lane(task, token, branch, start)
            started.append(task["id"])
            self.log(f"claimed {task['id']} (lease {token}, tier {tier})")
        return started

    def cut_landings(self, row) -> List[Dict[str, Any]]:
        """The run's SUBMITTED tasks that a lane of this or an earlier run submitted and whose landing (with its
        rebase and reviews) was cut short: by a stop, an API limit, a crash (_recover_submitted bounds those). A
        landing that failed for a reason of its own is BLOCKED, never left like this."""
        ids = self.scope_ids(row)
        return [t for t in self.bb.list() if t["status"] == "SUBMITTED" and row["mode"] != "product"
                and (not ids or t["id"] in ids) and t["id"] not in self.lanes
                and str(t["owner"] or "").startswith("engine:")
                and not (t["payload"].get("owner_wait") or {}).get("reasons")]

    def start_lane(self, task: Dict[str, Any], token: int, branch: str, start: str, again: bool = False) -> None:
        tid = task["id"]
        self.scopes[tid] = task["payload"].get("scope_files") or []
        self.lanes[tid] = threading.Thread(target=self._lane, args=(tid, token, branch, start, again), daemon=True,
                                           name=f"lane-{tid}")
        self.lanes[tid].start()

    def stop_lanes(self, why: str) -> None:
        self.stop_event.set()
        for tid, proc in list(self.workers.items()):
            if proc.poll() is None:
                self.log(f"interrupting the worker of {tid}: {why}")
                interrupt(proc, self.grace)
        from verifier import abort_commands

        # a gate in progress is aborted: its test runs are killed (their process groups) and its verdict is
        # discarded; the task is released, or keeps its submit with a land_failure. A landing's merge and ref
        # update are not cut: the lane finishes them before it ends
        abort_commands()
        for th in list(self.lanes.values()):
            th.join()
        abort_commands(False)
        self.reap()

    # -- a lane: one task from claim to landing or block

    def _lane(self, tid: str, token: int, branch: str, start: str, again: bool = False) -> None:
        bb = self._board()
        try:
            (self.land_again if again else self.work)(bb, tid, token, branch, start)
        except Exception as e:  # never leave a lease behind silently
            self.log(f"lane {tid} failed: {e!r}")
            try:
                status = bb.get(tid)["status"]
                if status == "CLAIMED" or (status == "SUBMITTED" and self.landed(bb, tid) is False):
                    self.fail(bb, tid, token, f"the engine's lane failed: {e}")
            except Exception:
                pass
        finally:
            try:
                bb.lease_drop(tid)
            finally:
                bb.db.close()

    def worktree(self, tid: str, start: str) -> Tuple[Path, str]:
        """The task's repository (TaskRepo), kept across attempts; a new one starts at the task's branch in the
        shared repository when it has one (an earlier run's work), else at `start`."""
        repo = TaskRepo(self.main, self.state, tid)
        if not repo.ready():
            git = self.ops["git"]
            begin = git(self.root, "rev-parse", "--verify", "-q", f"refs/heads/{repo.branch}^{{commit}}") or start
            repo.create(begin, git)
            err = self.ops["prepare"](repo.wt)
            if err:
                raise RuntimeError(err)
        return repo.wt, repo.branch

    def work(self, bb, tid: str, token: int, target: str, start: str) -> None:
        task = bb.get(tid)
        if task["task_type"] == "brief":  # define resumes a brief whose batch exists (an answer, a revision)
            self.define(bb, tid, token, start)
            return
        wt, branch = self.worktree(tid, start)
        gated = task["payload"].get("gated") or {}
        if gated.get("go_on") and gated["commit"] == TaskRepo(self.main, self.state, tid).head() \
                and gated["criteria"] == (task["payload"].get("acceptance_criteria") or []):
            self.log(f"{tid}: the gate accepted {gated['commit'][:12]} before: its reviews and its landing go on")
            bb.note(tid, {"gated": {**gated, "go_on": False}}, token=token)
            self.gate(bb, tid, token, wt, branch, target, gated["report"], again=True)
            return
        bb.note(tid, {"gated": None}, token=token)
        phases = list(protocol()["phases"]["technical"])
        handoff = (task["payload"].get("engine") or {}).get("handoff") or ""
        result = None
        for phase in phases:
            outcome = self.phase(bb, tid, token, wt, branch, target, phase, handoff)
            if outcome is None:
                return
            result = outcome
        if lands(task["task_type"]):  # another attempt goes on from the commits of one the gate accepted
            result = keep_approach(result, accepted_report(bb.get(tid)))
        if not lands(task["task_type"]):
            findings = str(result.get("summary") or "").strip()
            bb.note(tid, {"findings": findings}, token=token)
            bb.block(tid, f"spike finished: {findings[:300]}", "findings", by=ENGINE_ACTOR,
                     question="A spike never lands. Read its findings (`khoros task show " + tid + "`), then drop "
                              "it or turn them into tasks.", token=token)
            return
        if bb.get(tid)["payload"].get("tier") == "T2":  # the approach note (RFC §3.5), required in code
            problem = approach_problem(result)
            if problem:
                self.fail(bb, tid, token, problem + ".")
                return
            bb.note(tid, {"approach": result["approach"]}, token=token)
            self.emit("engine.approach", tid, approach=result["approach"])
        self.gate(bb, tid, token, wt, branch, target, result)

    def land_again(self, bb, tid: str, token: int, target: str, start: str) -> None:
        """The landing of submitted work that was cut short. It may have reached the branch: then it is recorded.
        Else the whole gate judges the task's branch again (its tip may be a rebase that was under way), with the
        report it was submitted with; a review that passed is not repeated for the same change (recheck)."""
        landed = self.landed(bb, tid)
        if landed is None:
            self.stop_event.wait(5)  # (it waited for the lock already) the run starts this again
        if landed is not False:
            return
        wt, branch = self.worktree(tid, start)
        task = bb.get(tid)
        result = dict((task["payload"].get("last_result") or {}).get("result") or {})
        self.gate(bb, tid, token, wt, branch, target, keep_approach(result, accepted_report(task)), again=True)

    def evidence(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, result: Dict[str, Any],
                 asked: bool = False) -> Optional[Dict[str, Any]]:
        """Stage 1 of the gate on the worker's branch as fetched into the shared repository (never the worktree
        itself), with the engine's copy of the result (read_result checked it). A refusal is a failed attempt, a
        block the owner's; but when all the gate misses is the worker's word on tests (each block says what to
        "ask"), the worker is asked once (`asked`) and the gate judges again.
        -> the evidence (outcome "pass", verdict, tier, head, report: the report it passed with) or None when the
        lane ends."""
        if self.stop_event.is_set():
            self.stopped(bb, tid, token, "the run stopped before its gate; its commits are on its branch")
            return None
        result_path = self.dir / f"{tid}-result.json"
        result_path.write_text(json.dumps(result))
        try:
            head = TaskRepo(self.main, self.state, tid).import_head()
        except RuntimeError as e:
            bb.tampered(tid, f"{e}"[:1500], by=ENGINE_ACTOR, token=token)
            self.log(f"{tid}: {e}")
            return None
        if not head:
            self.fail(bb, tid, token, f"the worker left no commit on its branch {branch}.")
            return None
        with build_slot(self.state, int(self.cfg("engine")["max_concurrent_builds"])):
            out = self.ops["evidence"](bb, tid, head, result_path, token)
        kind = out["outcome"]
        self.log(f"evidence {tid} at {head[:12]}: {kind} (tier {out.get('tier')}) {out.get('reason', '')[:300]}")
        if kind == "stopped" or (self.stop_event.is_set() and kind == "refused"):
            self.stopped(bb, tid, token, "the run stopped during its gate (its test runs were stopped); its "
                                         "commits are on its branch")
            return None
        if kind == "pass":
            problem = self.prototype_problem(bb, tid, out, head, result)
            if not problem:
                read = (out.get("verdict") or {}).get("result")  # the report as the gate read it
                if read:
                    bb.note(tid, {"accepted_report": {
                        "criteria": bb.get(tid)["payload"].get("acceptance_criteria") or [],
                        "report": {k: read[k] for k in DECLARES if read.get(k)}}}, token=token)
                bb.note(tid, {"gated": {"commit": head, "report": result, "criteria":
                                        bb.get(tid)["payload"].get("acceptance_criteria") or []}}, token=token)
                return {**out, "head": head, "report": result}
            self.count_gate(ok=False)
            self.fail(bb, tid, token, problem[:1500])
            return None
        from evidence import report_only

        blocks = (out.get("verdict") or {}).get("blocks") or []
        if kind == "refused" and not asked and blocks and all(b.get("ask") for b in blocks):
            self.emit("engine.report_fix", tid, round="tests", commit=head,
                      blocks=[f"{b['check']}: {b['reason'][:500]}" for b in blocks])
            self.log(f"{tid}: the gate needs the worker's word on tests it cannot judge by itself")
            result = self.fix_report(bb, tid, token, wt, branch, target, result,
                                     ask_prompt(bb.get(tid), out["verdict"], result))
            result = result and self.settle_report(bb, tid, token, wt, branch, target, result)
            return result and self.evidence(bb, tid, token, wt, branch, target, result, asked=True)
        if not (kind == "refused" and report_only(out.get("verdict") or {}, result)):
            self.count_gate(ok=False)  # (a report to write again says nothing against the gate or the work)
        if kind == "refused":
            self.fail(bb, tid, token, f"the gate refused the submit: {out.get('reason', '')}"[:1500])
        return None  # blocked by the gate (honesty, tampering, untested...): the owner answers

    def prototype_problem(self, bb, tid: str, out: Dict[str, Any], head: str, result: Dict[str, Any]) -> str:
        """RFC v6 §3.8 in code: a task built from a chosen prototype has its own fail->pass test per screen of its
        inventory, whose source names the screen (the mapping is kept on the task as `inventory_tests`); a change
        that copies a prototype's file (whitespace aside) fails; a near copy lifts the task to T2 (more review).
        out["tier"] follows the lift."""
        import prototype as proto

        v = out.get("verdict") or {}
        base = v.get("base") or ""
        changed = (self.ops["git"](self.root, "diff", "--name-only", "--no-renames", base, head) or "").split("\n") \
            if base else []

        def source(case: str) -> Optional[Tuple[str, str]]:
            f = proto.test_file(case, [x for x in changed if x])
            return (f, self.ops["git"](self.root, "show", f"{head}:{f}") or "") if f else None

        inventory = bb.get(tid)["payload"].get("inventory") or []
        problem, mapping = proto.inventory_problem(inventory, result, (v.get("head") or {}).get("fail_to_pass") or [],
                                                   source)
        if inventory and not problem:
            bb.note(tid, {"inventory_tests": {"commit": head, "tests": mapping}}, token=bb.get(tid)["lease_token"])
            self.emit("prototype.inventory_tests", tid, commit=head, tests=mapping)
        copies, near = proto.promoted(self.root, base, head) if base else ([], [])
        if copies:
            problem = (problem + "; " if problem else "") + (
                "prototype code is never promoted to production code: write it again in the project's own code "
                "and tests; copied: " + ", ".join(copies[:5]))
        elif near and not problem:
            out["tier"] = bb.set_tier(tid, "T2", [f"near copy of a prototype file: {x}" for x in near[:5]], "submit",
                                      token=bb.get(tid)["lease_token"])
            self.emit("prototype.near_copy", tid, commit=head, files=near[:20])
        return problem

    def screenshots(self, bb, tid: str) -> None:
        """After a task built from a prototype lands: the project's screenshot command, in the gate sandbox on a
        temporary worktree of the landed commit; its PNG files go to the state folder and the task's timeline.
        Never blocks anything."""
        import prototype as proto
        from board import landed
        from verifier import WorktreeError, _run_command, temp_worktree

        cfg = self.cfg("prototype")
        cmd, pattern = str(cfg.get("screenshot_command") or "").strip(), str(cfg.get("screenshots") or "").strip()
        task = bb.get(tid)
        land = landed(task) or {}
        commit = land.get("merge") or land.get("commit") or ""
        if not cmd or not pattern or not commit or not (task["payload"].get("prototype") or {}).get("chosen"):
            return
        record: Dict[str, Any] = {"commit": commit, "at": self.clock(), "shots": [], "error": None}
        try:
            with temp_worktree(self.root, commit, "shots") as wt:
                err = self.ops["prepare"](wt)
                if err:
                    raise RuntimeError(err)
                rc, output, timed_out = _run_command(cmd, wt, float(cfg.get("screenshot_timeout") or 900),
                                                     shell=True)
                if rc or timed_out:
                    raise RuntimeError(f"{cmd} exited {rc}{' (timed out)' if timed_out else ''}: "
                                       + " | ".join(output.strip().splitlines()[-3:]))
                record["shots"] = proto.collect_shots(wt, pattern, self.state / "screens" / tid / commit[:12])
        except (RuntimeError, WorktreeError, OSError) as e:
            record["error"] = str(e)[:500]
        bb.record_screenshots(tid, record)
        self.emit("prototype.screenshots", tid, commit=commit, shots=len(record["shots"]), error=record["error"])

    def settle_report(self, bb, tid: str, token: int, wt: Path, branch: str, target: str,
                      result: Dict[str, Any], later: bool = False) -> Optional[Dict[str, Any]]:
        """Before the gate, its checks that need no test run (ops precheck, on the worker's branch as imported into
        the shared repository). When only the report would be refused (test changes undeclared, declared but not
        made, or without a criterion; the file's form) and the worker did not answer "no" to the honesty question
        while editing tests, a fix-report phase rewrites it: at most REPORT_FIXES rounds, no failed attempt and no
        gate refusal counted. First, once (`later`: this may be a later report on the task's work), the worker is
        asked about what a report the gate accepted before declared and this one leaves out: nothing is copied from
        it, so an excuse is always of the commits being judged. The gate's own run judges what comes out. -> the
        result, or None when the lane ended."""
        n = 0
        while n < REPORT_FIXES:
            task = bb.get(tid)
            try:
                head = TaskRepo(self.main, self.state, tid).import_head()
                check = self.ops["precheck"](task, head, result, accepted_report(task) if later else None) \
                    if head and "precheck" in self.ops else None
            except Exception as e:  # noqa: BLE001  advice only: the gate judges anyway
                self.log(f"{tid}: the report precheck failed: {e}")
                return result
            later, left = False, (check or {}).get("left_out")
            if left:
                self.emit("engine.report_fix", tid, round="left_out", commit=head, **left)
                self.log(f"{tid}: its report leaves out what an accepted one declared ({', '.join(left)}): asked")
                prompt = left_out_prompt(task, check, result)
            elif check and check.get("report_only"):
                n += 1
                self.emit("engine.report_fix", tid, round=n, commit=head,
                          blocks=[f"{b['check']}: {b['reason'][:200]}" for b in check["blocks"]][:10])
                self.log(f"{tid}: only its report would be refused ({len(check['blocks'])} point(s)): fix-report {n}")
                prompt = report_prompt(task, check, result)
            else:
                return result
            result = self.fix_report(bb, tid, token, wt, branch, target, result, prompt)
            if result is None:
                return None  # the lane ended: a question, a failure or the run stopped
        return result

    def fix_report(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, result: Dict[str, Any],
                   prompt: str) -> Optional[Dict[str, Any]]:
        """A fix-report phase -> the report written again, with the open work of the one it replaces, or None."""
        from evidence import carry_open_work

        fixed = self.phase(bb, tid, token, wt, branch, target, "fix-report", "", prompt=prompt)
        if fixed is None:
            return None
        kept = {k: result[k] for k in ("not_done_dropped",) if k in result}  # (the engine's own note)
        return {**keep_approach(carry_open_work(fixed, result), result), **kept}

    def gate(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, result: Dict[str, Any],
             rebased: bool = False, again: bool = False) -> None:
        """Stage 1, the review phases of the task's tier (after a rebase, and for a landing tried again: a delta
        review unless the patch is the reviewed one), then stage 2, the landing."""
        result = self.settle_report(bb, tid, token, wt, branch, target, result, later=True)
        if result is None:
            return
        ev = self.evidence(bb, tid, token, wt, branch, target, result)
        if ev is None:
            return
        result = ev["report"]
        reviewed = self.recheck(bb, tid, token, wt, branch, target, ev, result) if rebased or again else \
            self.review(bb, tid, token, wt, branch, target, ev, result)
        if reviewed is None:
            return
        ev, result = reviewed
        if self.stop_event.is_set():
            self.stopped(bb, tid, token, "the run stopped before its landing; its commits are on its branch")
            return
        while True:
            if not self.wait_checkout(tid):
                self.stopped(bb, tid, token, "the run stopped before its landing; its commits are on its branch")
                return
            with build_slot(self.state, int(self.cfg("engine")["max_concurrent_builds"])):
                out = self.ops["land"](bb, tid, ev["verdict"],
                                       str(result.get("summary") or "submitted by the run engine"), token)
            if out["outcome"] != "land_failed" or self.stop_event.is_set() or not self.checkout_problem():
                break  # (else the owner's checkout got changes during the landing: wait for it, then land again)
        kind = out["outcome"]
        self.log(f"gate {tid}: {kind} {out.get('reason', '')[:300]}")
        if kind == "stopped" or (self.stop_event.is_set() and kind == "land_failed"):
            self.stopped(bb, tid, token, "the run stopped during its landing (its test runs were stopped); its "
                                         "commits are on its branch")
            return
        if kind in ("landed", "waiting"):
            self.count_gate(ok=True)
            self.low_findings(bb, tid)
            if kind == "waiting":
                self.notify("landing", f"{tid} passed the gate and waits for you: {out.get('reason', '')[:300]}. "
                            f"`khoros land --confirm {tid}` lands it")
            if kind == "landed":
                try:
                    self.screenshots(bb, tid)
                except Exception as e:  # a screenshot never costs a landing
                    self.log(f"{tid} screenshots: {e!r}")
            return
        self.count_gate(ok=False)
        if kind == "land_failed" and not rebased:
            if self.stop_event.is_set():
                return  # it stays SUBMITTED with its land_failure: the next run tries it again (cut_landings)
            outcome = self.phase(bb, tid, token, wt, branch, target, "rebase", "", reason=out.get("reason", ""))
            if outcome is not None:  # a rebase does no new work: what was open still is
                from evidence import carry_open_work

                outcome = keep_approach(carry_open_work(outcome, result), result)
                self.gate(bb, tid, token, wt, branch, target, outcome, rebased=True)
            return
        bb.block(tid, f"it did not land after a rebase: {out.get('reason', '')}"[:2000], "land",
                 by=ENGINE_ACTOR, token=token)

    def low_findings(self, bb, tid: str) -> None:
        """The low findings of a landed task's extra reviews, as one DRAFT task for the owner to make ready or drop.
        Never a reason for a landing to fail."""
        from board import BoardError, valid_id

        review = bb.get(tid)["payload"].get("review") or {}
        low, new = review.get("follow_up") or [], f"{tid}-low"
        if not low or bb._status(new) is not None:
            return
        if not valid_id(new):
            self.log(f"{tid}: {len(low)} low review finding(s) stay on the task: {new!r} is no task id")
            return
        try:
            bb.create(new, f"low review findings of {tid}", priority="Q3", task_type="bugfix", draft=True,
                      files=sorted({f["file"] for f in low if f["file"] != "-"}) or ["."],
                      criteria=[f"{f['file']}:{f['line']}: " + " ".join(f["claim"].split())[:500] for f in low])
            bb.note(new, {"criteria_by": f"the reviews of {tid}"})
            self.log(f"{tid}: {len(low)} low review finding(s) are the DRAFT {new}")
        except BoardError as e:
            self.log(f"{tid}: no task for its low review findings: {e}")

    def last_result(self, tid: str) -> str:
        """The result file of the task's last phase, on one line: its declarations still hold after a rebase."""
        try:
            rec = json.loads((self.dir / f"{tid}-result.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        keep = ("honesty", "test_changes", "guards", "harness", "approach", "inventory_tests", "summary",
                "not_done")
        return json.dumps({k: rec[k] for k in keep if k in rec})[:8000] if isinstance(rec, dict) else ""

    def checkout_problem(self) -> str:
        """Uncommitted changes in the owner's checkout of the target branch: no landing can move it."""
        check = self.ops.get("checkout")
        return check() if check else ""

    def wait_checkout(self, tid: str) -> bool:
        """Before a landing: wait while the owner's checkout of the target branch has uncommitted changes. Only the
        owner can settle them (no rebase or new attempt does), so the run pauses and says so, and goes on by itself
        when they are committed or stashed. -> False when the run stops first."""
        while not self.stop_event.is_set():
            problem = self.checkout_problem()
            if not problem:
                self.checkout_waits.pop(tid, None)
                return True
            self.checkout_waits[tid] = problem
            self.stop_event.wait(2)
        self.checkout_waits.pop(tid, None)
        return False

    # -- review and adjudication (RFC v6 §3.6)

    def review_dir(self, tid: str, name: str, commit: str, files: Dict[str, str]) -> Path:
        """A reviewer's folder: tree/ (the commit's files, from git, never the worker's worktree), context/
        (the diff, the evidence, findings), and the result file it writes. Read-only to it but the folder itself."""
        import tarfile

        d = self.dir / "reviews" / tid / name
        shutil.rmtree(d, ignore_errors=True)
        (d / "tree").mkdir(parents=True)
        (d / "context").mkdir()
        p = subprocess.run(["git", *SAFE_GIT, "archive", "--format=tar", commit], cwd=str(self.main),
                           capture_output=True, timeout=600)
        if p.returncode:
            raise RuntimeError(f"git archive {commit[:12]}: {p.stderr.decode(errors='replace')[-300:]}")
        import io

        skipped: List[str] = []
        with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tar:
            if hasattr(tarfile, "data_filter"):
                def safe(member, dest):  # a link out of the tree (Project A has absolute ones) is left out, not fatal
                    try:
                        return tarfile.data_filter(member, dest)
                    except tarfile.FilterError as e:
                        skipped.append(f"{member.name} -> {member.linkname or '?'} ({type(e).__name__})")
                        return None

                tar.extractall(d / "tree", filter=safe)
            else:  # Python < 3.12: regular files and folders only
                tar.extractall(d / "tree", members=[m for m in tar.getmembers() if m.isfile() or m.isdir()])
        # the reviewer's Claude Code would load the commit's own instructions and settings from inside tree/: the
        # implementer's words reach it only as code under review (the diff still shows them)
        for p in sorted(_walk_no_follow(d / "tree"), key=lambda x: -len(x.parts)):
            if p.name in AGENT_FILES:
                p.rename(p.with_name(p.name + ".under-review"))  # a link is renamed as a link
        if skipped:  # the reviewer knows what tree/ lacks, and why
            files = {**files, "skipped-links.txt": "Links of the commit left out of tree/ (they point outside it):\n"
                     + "\n".join(skipped) + "\n"}
        for rel, text in files.items():
            (d / "context" / rel).write_text(text, encoding="utf-8")
        return d

    def context(self, tid: str, ev: Dict[str, Any], base: str, head: str, result: Dict[str, Any]) -> Dict[str, str]:
        """What a reviewer sees beside the code: the diff and the gate's evidence (no transcript, no summary)."""
        v = ev["verdict"]
        h = v.get("head") or {}
        task = self.bb.get(tid)["payload"]
        declared = v.get("result") or result  # as the gate read it
        evidence = {"commit": head, "base": base, "tier": task.get("tier"), "tier_reasons": task.get("tier_reasons"),
                    "checks": v.get("checks"), "tests": {"status": h.get("tests_status"), "cases": h.get("cases"),
                                                         "fail_to_pass": h.get("fail_to_pass") or [],
                                                         "exercised": h.get("exercised") or [],
                                                         "guards_recorded_by_the_gate": h.get("guards") or [],
                                                         "base_tests_never_run": h.get("base_tests_never_run") or []},
                    "gate_findings": v.get("findings"), "weak_evidence": v.get("weak_evidence"),
                    "risk_lift": v.get("risk_lift"),
                    "declared": {k: declared.get(k) for k in ("honesty", "test_changes", "guards", "harness", "not_done",
                                                              "not_done_dropped")
                                 if declared.get(k) is not None}}
        diff = self.ops["git"](self.root, "diff", "--no-color", "--no-ext-diff", "-M", base, head) or ""
        return {"diff.patch": diff, "evidence.json": json.dumps(evidence, indent=1, default=str)}

    def review(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, ev: Dict[str, Any],
               result: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """The review phases of the task's tier on the commit stage 1 passed. -> (the evidence to land with, the
        result file), or None when the lane ended (failed, blocked, stopped)."""
        tier = ev.get("tier") or "T1"
        head, base = ev["head"], ev["verdict"]["base"]
        # the reviewed object is a diff: base..final; any later change to it is reviewed again (delta)
        record: Dict[str, Any] = {"commit": head, "base": base, "final": head, "tier": tier, "findings": [],
                                  "shadow": [], "outcome": "skipped"}
        if not REVIEWS.get(tier):
            bb.note(tid, {"review": {**record, "why": f"{tier}: no review"}}, token=token)
            return ev, result
        return self.go_on_review(bb, tid, token, wt, branch, target, ev, result, record)

    def go_on_review(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, ev: Dict[str, Any],
                     result: Dict[str, Any],
                     record: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """The reviews `record` still lacks for the task's tier, then the implementer's answers. The task keeps each
        finished one as it comes (outcome "incomplete": `first`, the first review is in; `merged`, how many extra
        ones are in its findings already), so what is cut short goes on from there and never counts as done
        (recheck). -> as review()."""
        tier = ev.get("tier") or "T1"
        head, base = ev["head"], ev["verdict"]["base"]
        record["tier"] = tier
        record.setdefault("merged", 0)
        if record["outcome"] != "answering":
            record["outcome"] = "incomplete"
        bb.note(tid, {"review": record}, token=token)
        task = bb.get(tid)
        ctx = self.context(tid, ev, base, head, result)
        if not record.get("first"):
            findings = self.reviewer(bb, tid, token, wt, branch, target, "review", task, head, base, ctx)
            if findings is None:
                return None
            record.update(first=True, findings=findings)
            for f in findings:
                self.emit("review.finding", tid, commit=head, shadow=False, **f)
            bb.note(tid, {"review": record}, token=token)
        for i in range(len(record["shadow"]) + 1, SHADOW_REVIEWS.get(tier, 0) + 1):  # more reviews of the same commit
            if self.stop_event.is_set():
                self.stopped(bb, tid, token, "the run stopped before all its reviews; its commits are on its branch")
                return None
            got = self.reviewer(bb, tid, token, wt, branch, target, f"review-shadow-{i}", task, head, base, ctx,
                                shadow=True)
            if got is None:
                return None  # the lane ended under it (the run stopped, an API limit)
            got = None if isinstance(got, str) else got  # a failed one is recorded and nothing else
            record["shadow"].append({"review": i, "findings": got})
            for f in got or []:
                self.emit("review.finding", tid, commit=head, shadow=True, review=i, **f)
            bb.note(tid, {"review": record}, token=token)
        settled = record.get("settled") or []  # answered before the tier went up
        more, low = more_findings([*settled, *record["findings"]], record["shadow"][record["merged"]:])
        record["findings"] = findings = [*record["findings"], *more]
        record["merged"] = len(record["shadow"])
        if low:
            record["follow_up"] = [*(record.get("follow_up") or []), *low]
        if not findings:
            record["outcome"] = "passed" if settled else "clean"
            bb.note(tid, {"review": finished(record)}, token=token)
            self.emit("review.done", tid, commit=head, tier=tier, findings=0, outcome="clean")
            return ev, result
        record["outcome"] = "answering"
        bb.note(tid, {"review": record}, token=token)
        task = bb.get(tid)
        left = result.get("not_done")
        prompt = build_prompt(task, "answer", branch, target, findings=findings, commit=head,
                              previous=json.dumps(left if left is not None else [], ensure_ascii=False),
                              declared=json.dumps({k: result[k] for k in ("honesty", "test_changes", "guards")
                                                   if result.get(k)}, ensure_ascii=False)[:8000])
        answer = self.phase(bb, tid, token, wt, branch, target, "answer", "", prompt=prompt)
        if answer is None:
            return None
        from evidence import carry_open_work, dropped_items, open_items

        answer.pop("not_done_dropped", None)
        answer = carry_open_work(answer, result) if answer.get("not_done") is None else \
            {**answer, "not_done": open_items(answer["not_done"])}
        answers, problem = parse_answers(answer, findings)
        if problem:
            self.fail(bb, tid, token, f"the answers to the review are incomplete: {problem}.")
            return None
        new = ev
        fixed_head = TaskRepo(self.main, self.state, tid).head()
        if fixed_head and fixed_head != head:  # a fix: the gate judges the new commit before anyone else does
            # it may close what was open: the reviewer of the fix is shown what its report no longer lists
            if left is not None:
                answer["not_done_dropped"] = dropped_items(left, answer["not_done"])
            answer = self.settle_report(bb, tid, token, wt, branch, target, keep_approach(answer, result), later=True)
            if answer is None:
                return None
            new = self.evidence(bb, tid, token, wt, branch, target, answer)
            if new is None:
                return None
            result = new["report"]
            # then a fresh reviewer reads exactly what changed since the review: nothing lands unreviewed
            if self.delta(bb, tid, token, wt, branch, target, record, new, result, "the answer to the review") is None:
                return None
        else:  # no new work: what was open still is, and what the answer admits now is too
            result = {**result, "not_done": carry_open_work(answer, result).get("not_done") or []}
            from evidence import honesty_answer, honesty_items

            lifts = list(ev["verdict"].get("risk_lift") or [])
            if honesty_answer(answer) == "yes":  # an edit or a skip it owns up to only now
                items = list(dict.fromkeys([*honesty_items(result), *honesty_items(answer)]))
                result["honesty"] = {"answer": "yes", "items": items}
                lifts += [x for x in (f"honesty: {i}" for i in items) if x not in lifts]
            new = {**ev, "verdict": {**ev["verdict"], "result": result, "risk_lift": lifts}}
        final = new["head"]
        verdicts: Dict[str, Dict[str, str]] = {}
        judged: Dict[str, str] = {}
        ran = (new["verdict"].get("head") or {}).get("ran_names") or set()
        from evidence import case_name

        for f in findings:
            a = answers[f["id"]]
            if a["action"] == "fixed" and final == head:
                verdicts[f["id"]] = {"verdict": "upheld", "why": "answered fixed, but nothing was committed since "
                                                                 "the review", "by": "rule"}
            elif a["action"] == "rebutted" and not a["test"]:
                verdicts[f["id"]] = {"verdict": "upheld", "why": "rebutted without a test (a rebuttal counts only "
                                                                 "with one)", "by": "rule"}
            elif a["action"] == "rebutted" and case_name(a["test"]) not in ran and a["test"] not in ran:
                verdicts[f["id"]] = {"verdict": "upheld", "why": f"the rebuttal's test {a['test']} did not run on "
                                                                 f"{final[:12]}", "by": "rule"}
            else:
                judged[f["id"]] = a["action"]
        if judged:
            got = self.adjudicate(bb, tid, token, wt, branch, target, findings, answers, judged, head, new, result)
            if got is None:
                return None
            verdicts.update({k: {**v, "by": "adjudicator"} for k, v in got.items()})
        for f in findings:
            f.update(answer=answers[f["id"]], **verdicts[f["id"]])
            self.emit("review.verdict", tid, commit=final, finding=f["id"], severity=f["severity"],
                      action=answers[f["id"]]["action"], verdict=f["verdict"], by=f["by"], why=f["why"][:500])
        adjudicated = [f for f in findings if f["by"] == "adjudicator"]
        overturned = [f for f in adjudicated if f["verdict"] == "overturned"]
        with self.lock:
            data = self.run_row(bb)["data"]
            bb.run_set(self.run_id, data={
                "adjudicated": int(data.get("adjudicated") or 0) + len(adjudicated),
                "overturned": int(data.get("overturned") or 0) + len(overturned)})
        stands = [f for f in findings if f["severity"] == "high" and f["verdict"] != "overturned"]
        if stands:  # a high finding lifts the tier, whether it was fixed or still stands (RFC §3.2)
            bb.set_tier(tid, "T2", [f"high review finding {f['id']}: {f['claim'][:120]}" for f in stands], "review",
                        token=token)
        upheld = [f for f in findings if f["severity"] == "high" and f["verdict"] == "upheld"]
        record.update(findings=findings, outcome="failed" if upheld else "passed", final=final)
        bb.note(tid, {"review": finished(record)}, token=token)
        self.emit("review.done", tid, commit=final, tier=tier, findings=len(findings), outcome=record["outcome"],
                  upheld=[f["id"] for f in findings if f["verdict"] == "upheld"],
                  overturned=[f["id"] for f in overturned])
        if upheld:
            self.count_gate(ok=False)
            self.fail(bb, tid, token, "the review's high finding(s) still stand: " + "; ".join(
                f"{f['id']} {f['file']}:{f['line']}: {f['claim'][:200]} ({f['why'][:200]})" for f in upheld))
            return None
        return new, result

    def reviewer(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, name: str,
                 task: Dict[str, Any], head: str, base: str, ctx: Dict[str, str],
                 shadow: bool = False, prompt: str = "review",
                 reviewed: str = "") -> Union[List[Dict[str, Any]], str, None]:
        """One review: a reviewer worker in a read-only copy of `head`, twice at most when its result is invalid
        or it fails; then the task BLOCKS (kind "review"). A shadow review never acts on the task: its failure is
        recorded and nothing else. -> its findings; None when the lane ended; why a shadow review failed (text)."""
        problem = ""
        for _ in range(2):
            d = self.review_dir(tid, name, head, ctx)
            rec = self.phase(bb, tid, token, wt, branch, target, name, "", role="shadow" if shadow else "reviewer",
                             cwd=d, prompt=review_prompt(task, prompt, head, base, reviewed))
            if rec is None:
                return None
            if "_failed" in rec:
                problem = rec["_failed"]
            else:
                findings, problem = parse_review(rec, lambda rel: (d / "tree" / rel).is_file())
                if not problem:
                    self.emit("review.result", tid, phase=name, commit=head, shadow=shadow, findings=len(findings),
                              transcript_sha256=rec.get("_transcript"))
                    return findings
            self.log(f"{tid} {name}: {problem}")
            if shadow:
                break
        if shadow:
            self.emit("review.result", tid, phase=name, commit=head, shadow=True, failed=problem[:300])
            return problem
        bb.block(tid, f"the review produced no valid result: {problem}"[:2000], "review", by=ENGINE_ACTOR,
                 token=token)
        return None

    def change_text(self, base: str, head: str) -> Optional[str]:
        """The change base..head as exact bytes: the diff with full blob ids, no whitespace option, renames found
        (indentation is behaviour in Python; `git patch-id` ignores whitespace). None when git fails, or gives
        no diff for two different trees: never a change to compare as equal."""
        try:
            p = subprocess.run(["git", *SAFE_GIT, "diff", "--no-color", "--no-ext-diff", "--binary", "--full-index",
                                "-M", base, head], cwd=str(self.main), capture_output=True, timeout=600)
            trees = subprocess.run(["git", *SAFE_GIT, "rev-parse", f"{base}^{{tree}}", f"{head}^{{tree}}"],
                                   cwd=str(self.main), capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        names = trees.stdout.split()
        if p.returncode or trees.returncode or len(names) != 2 or (not p.stdout and names[0] != names[1]):
            return None
        return p.stdout.decode(errors="replace")

    def interdiff(self, old: str, new: str) -> Optional[str]:
        """The diff of two diffs (`git diff --no-index`, under a time limit). None when it is too big or slow."""
        if len(old) + len(new) > INTERDIFF_MAX_BYTES:
            return None
        with tempfile.TemporaryDirectory(prefix="khoros-interdiff-") as d:
            (Path(d) / "reviewed.patch").write_text(old, encoding="utf-8")
            (Path(d) / "rebased.patch").write_text(new, encoding="utf-8")
            try:
                p = subprocess.run(["git", *SAFE_GIT, "diff", "--no-index", "--no-color", "--no-ext-diff",
                                    "reviewed.patch", "rebased.patch"], cwd=d, capture_output=True, timeout=120)
            except (OSError, subprocess.SubprocessError):
                return None
        if p.returncode not in (0, 1) or len(p.stdout) > INTERDIFF_MAX_BYTES:
            return None
        return p.stdout.decode(errors="replace")

    def delta(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, record: Dict[str, Any],
              new: Dict[str, Any], result: Dict[str, Any], why: str,
              full: bool = False) -> Optional[List[Dict[str, Any]]]:
        """A fresh reviewer reads what changed in the reviewed diff (record: base..final) to the new one (`new`,
        stage 1 passed on it). One per review: a second change blocks the task for the owner. A high finding
        fails the attempt (no answer phase: an answer would be a change again). -> its findings, or None when
        the lane ended."""
        old_base, old_head = record["base"], record["final"]
        new_base, new_head = new["verdict"]["base"], new["head"]
        if record.get("delta"):
            record["outcome"] = "changed again"
            bb.note(tid, {"review": record}, token=token)
            bb.block(tid, f"its code changed again after the delta review ({why}): {old_head[:12]} -> "
                          f"{new_head[:12]}; the owner decides (review the change, then `khoros task release`)",
                     "review", by=ENGINE_ACTOR, token=token)
            return None
        ctx = self.context(tid, new, new_base, new_head, result)
        ctx["full.patch"] = ctx["diff.patch"]
        if full:
            delta_text = None
        elif old_base == new_base:  # exact bytes: whitespace shows
            delta_text = self.change_text(old_head, new_head)
        else:  # rebased: the interdiff of the two whole changes (a merge commit's own edits included, which
            # range-diff skips)
            before, after = self.change_text(old_base, old_head), self.change_text(new_base, new_head)
            delta_text = self.interdiff(before, after) if before is not None and after is not None else None
        prompt = "delta"
        if not (delta_text or "").strip():  # unreadable, too big, or empty for a changed diff: a full review,
            delta_text, prompt = ctx["full.patch"], "review"  # never "nothing changed"
        ctx["diff.patch"] = delta_text
        findings = self.reviewer(bb, tid, token, wt, branch, target, "review-delta", bb.get(tid), new_head,
                                 new_base, ctx, prompt=prompt, reviewed=old_head)
        if findings is None:
            return None
        record["delta"] = {"why": why, "from": old_head, "to": new_head, "findings": findings}
        record["final"], record["base"] = new_head, new_base
        for f in findings:
            self.emit("review.finding", tid, commit=new_head, shadow=False, delta=True, **f)
        high = [f for f in findings if f["severity"] == "high"]
        bb.note(tid, {"review": {**record, "outcome": "failed" if high else record["outcome"]}}, token=token)
        self.emit("review.delta", tid, commit=new_head, reviewed=old_head, why=why, findings=len(findings),
                  high=[f["id"] for f in high])
        if high:
            self.count_gate(ok=False)
            self.fail(bb, tid, token, f"the review of the changes after the review ({why}) found: " + "; ".join(
                f"{f['id']} {f['file']}:{f['line']}: {f['claim'][:200]}" for f in high))
            return None
        return findings

    def recheck(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, ev: Dict[str, Any],
                result: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """After a rebase: the same change as the reviewed one, byte for byte, lands as it is; any other change gets
        a delta review. When the tier asks for more reviews now than the task had, the missing ones run.
        Reviews that were cut short go on for the same change (go_on_review); a task that had none, or whose change
        is another one now, gets every review its tier asks for. -> (evidence, result) or None."""
        record = dict(bb.get(tid)["payload"].get("review") or {})
        done, cut = record.get("outcome") in ("clean", "passed"), record.get("outcome") in ("incomplete", "answering")
        if not record.get("final") or not (done or cut):
            return self.review(bb, tid, token, wt, branch, target, ev, result)
        new_base, new_head = ev["verdict"]["base"], ev["head"]
        reviewed, rebased = self.change_text(record["base"], record["final"]), self.change_text(new_base, new_head)
        same = reviewed is not None and reviewed == rebased
        if cut:
            if not same or record.get("delta"):  # (a delta: findings that were fixed, and not judged)
                return self.review(bb, tid, token, wt, branch, target, ev, result)
            record.update(final=new_head, base=new_base)
            return self.go_on_review(bb, tid, token, wt, branch, target, ev, result, record)
        if same:
            self.log(f"{tid}: the rebased change {new_head[:12]} is the reviewed one ({record['final'][:12]}), byte "
                     f"for byte")
            record.update(final=new_head, base=new_base, rebased="same change")
            bb.note(tid, {"review": record}, token=token)
        elif self.delta(bb, tid, token, wt, branch, target, record, ev, result, "the rebase",
                        full=reviewed is None or rebased is None) is None:
            return None
        if len(record.get("shadow") or []) >= SHADOW_REVIEWS.get(ev.get("tier") or "T1", 0):
            return ev, result
        # its tier went up since (a rebase into a risk path): the extra reviews it asks for now read the whole change.
        # What was answered stays; the delta review of the rebase is no longer the one an answer may still need
        if record.get("delta"):
            record["rebase_delta"] = record.pop("delta")
        record.update(outcome="incomplete", first=True, settled=record["findings"], findings=[],
                      merged=len(record["shadow"]))
        return self.go_on_review(bb, tid, token, wt, branch, target, ev, result, record)

    def adjudicate(self, bb, tid: str, token: int, wt: Path, branch: str, target: str,
                   findings: List[Dict[str, Any]], answers: Dict[str, Dict[str, str]], judged: Dict[str, str],
                   reviewed: str, ev: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Dict[str, str]]]:
        """A fresh, read-only context judges the answers it is given (`judged`). -> {finding id: verdict}, or None
        when the lane ended."""
        task = bb.get(tid)
        head, base = ev["head"], ev["verdict"]["base"]
        ctx = self.context(tid, ev, base, head, result)
        ctx["fix.patch"] = self.ops["git"](self.root, "diff", "--no-color", "--no-ext-diff", reviewed, head) or "" \
            if head != reviewed else ""
        ctx["findings.json"] = json.dumps([{**f, "answer": answers[f["id"]]} for f in findings if f["id"] in judged],
                                          indent=1)
        problem = ""
        for _ in range(2):
            d = self.review_dir(tid, "adjudicate", head, ctx)
            rec = self.phase(bb, tid, token, wt, branch, target, "adjudicate", "", role="reviewer", cwd=d,
                             prompt=review_prompt(task, "adjudicate", head, base, reviewed=reviewed))
            if rec is None:
                return None
            if "_failed" in rec:
                problem = rec["_failed"]
                continue
            got, problem = parse_verdicts(rec, judged)
            if not problem:
                return got
            self.log(f"{tid} adjudicate: {problem}")
        bb.block(tid, f"the adjudication produced no valid result: {problem}"[:2000], "review", by=ENGINE_ACTOR,
                 token=token)
        return None

    # -- product phases of a brief (RFC v6 §3.1 define, §3.7 advise)

    def define(self, bb, tid: str, token: int, start: str) -> None:
        """A brief's product phases, each a read-only worker in a copy of the base commit (like a reviewer): define
        writes the DRAFT batch, which product.validate_batch checks before the board holds any of it; advise
        (product.advisor: on) adds findings to its feature tasks, never blocking. The brief then waits for the
        owner's `khoros spec accept` (BLOCKED, kind spec): nothing a worker wrote is PENDING before that."""
        import product
        from board import BoardError, TYPES

        task = bb.get(tid)
        brief = task["payload"].get("brief") or {}
        try:
            text = Path(brief["copy"]).read_bytes()
        except (KeyError, OSError) as e:
            bb.block(tid, f"the brief's copy cannot be read: {e}", "define", by=ENGINE_ACTOR, token=token)
            return
        if hashlib.sha256(text).hexdigest() != brief.get("sha256"):
            bb.block(tid, f"the brief's copy {brief['copy']} changed since `khoros run` recorded it", "define",
                     by=ENGINE_ACTOR, token=token)
            return
        cfg = self.cfg("product")
        paths = {k: str(cfg.get(k) or "").strip() for k in ("needs", "decisions", "personas")}
        docs_text = {k: (self.ops["git"](self.root, "show", f"{start}:{v}") if v else None) for k, v in paths.items()}
        decisions = product.ids(docs_text["decisions"])
        known = product.ids(docs_text["needs"])
        tasks_now = bb.list()
        for b in tasks_now:  # needs of accepted briefs count as known
            if b["task_type"] == "brief" and b["status"] == "LANDED":
                known.update({n["id"]: n["text"] for n in (b["payload"].get("spec") or {}).get("needs") or []})
        docs = "The project's own documents, in tree/: " + "; ".join(
            f"{k}: {v}" + ("" if docs_text[k] is not None else " (not at the base commit)")
            for k, v in paths.items() if v) + "." if any(paths.values()) else \
            "The project names no needs, decisions or personas documents (product.needs, product.decisions, " \
            "product.personas): read its docs in tree/."
        if known:
            docs += " Known needs: " + "; ".join(f"{k}: {v}" for k, v in list(known.items())[:60]) + "."
        board = [{"id": t["id"], "title": t["title"], "status": t["status"], "kind": t["task_type"],
                  "need": t["payload"].get("need")} for t in tasks_now
                 if t["status"] != "DROPPED" and t["task_type"] != "brief"]
        brief_text = text.decode("utf-8", errors="replace")
        kinds = list(product.define_kinds(brief_text, tuple(k for k in TYPES if k != "brief")))
        max_tasks = int(cfg.get("max_tasks") or 25)
        files = {"brief.md": brief_text, "board.json": json.dumps(board, indent=1)}
        made = list(task["payload"].get("batch_tasks") or [])
        if made:  # resumed (an answer, a stop, a restart): the batch stands; define never runs twice for a brief
            tasks = [{"id": x["id"], "title": x["title"], "kind": x["task_type"], "depends_on": x["depends_on"],
                      "criteria": x["payload"].get("acceptance_criteria") or [],
                      "scope": x["payload"].get("scope_files") or [], "need": x["payload"].get("need"),
                      "hypothesis": x["payload"].get("hypothesis"), "reopens": x["payload"].get("reopens") or []}
                     for x in bb.list() if x["id"] in made and x["status"] != "DROPPED"]
            self.log(f"{tid}: its batch exists ({len(made)} task(s)): define is not run again")
        else:
            prompt = product_prompt(task, "define", docs, kinds, max_tasks)
            got, problem = None, ""
            for _ in range(2):
                d = self.review_dir(tid, "define", start, files)
                rec = self.phase(bb, tid, token, d, "", "", "define", "", role="product", cwd=d, prompt=prompt)
                if rec is None:
                    return  # the lane ended: a question to the owner, a budget, the run stopped
                if "_failed" in rec:
                    problem = rec["_failed"]
                else:
                    needs, tasks, notes, problem = product.validate_batch(
                        rec, tid, {t["id"]: t for t in bb.list()}, known, decisions, max_tasks, tuple(kinds))
                    if not problem:
                        got = (needs, tasks, notes)
                        break
                self.log(f"{tid} define: {problem}")
                self.emit("product.define_refused", tid, problem=problem[:500])
            if got is None:
                bb.block(tid, f"the define phase produced no valid batch: {problem}"[:2000], "define",
                         by=ENGINE_ACTOR, token=token)
                return
            needs, tasks, notes = got
            import prototype as proto

            triggers = [str(g) for g in self.cfg("prototype").get("triggers") or []]
            for t in tasks:
                t["prototype"], t["prototype_why"] = proto.triggered(t.get("prototype"), t["scope"], triggers)
            try:
                made = bb.create_batch(tid, tasks, needs, notes, token)
            except BoardError as e:
                bb.block(tid, f"the batch could not be written: {e}"[:2000], "define", by=ENGINE_ACTOR, token=token)
                return
            self.emit("product.defined", tid, tasks=made, needs=[n["id"] for n in needs], notes=notes[:20])
            self.log(f"{tid}: define wrote {len(made)} DRAFT task(s)")
        advised = bb.get(tid)["payload"].get("advise") is not None
        if str(cfg.get("advisor") or "off").strip().lower() in ("on", "true", "yes") and not advised:
            if not self.advise(bb, tid, token, start, tasks, brief_text, docs, cfg):
                return
        if not self.prototypes(bb, tid, token, start, brief_text):
            return
        self.wait_for_spec(bb, tid, token, made, [f"{t['id']} reopens {', '.join(t['reopens'])}" for t in tasks
                                                  if t["reopens"]])

    def wait_for_spec(self, bb, tid: str, token: int, made: List[str], notes: List[str]) -> None:
        """The brief waits for the owner (BLOCKED, kind spec): accept the batch, and first choose a version of
        each prototype."""
        from prototype import awaits_choice

        choose = [x for x in made if awaits_choice(bb.get(x)["payload"])]
        if choose:
            notes = [*notes, f"choose a prototype version of {', '.join(choose)}"]
        bb.block(tid, f"define wrote {len(made)} DRAFT task(s)" + (f"; {'; '.join(notes)}" if notes else ""),
                 "spec", by=ENGINE_ACTOR, token=token,
                 question=f"Review the DRAFT batch (`khoros spec show {tid}`, the dashboard), edit or drop its tasks "
                          f"(`khoros task edit|drop`)"
                          + (f", compare and choose the prototypes (`khoros prototype serve <task>`, `khoros "
                             f"prototype choose <task> <version>`; `khoros prototype feedback|revise` for another "
                             f"round)" if choose else "") + f", then `khoros spec accept {tid} --yes`")

    def prototypes(self, bb, brief: str, token: int, start: str, text: str) -> bool:
        """The prototype rounds a brief owes (RFC v6 §3.8): round 1 of each triggered DRAFT task without a
        version, and each revision the owner asked for. A failed round is recorded on its task, never blocking.
        -> False when the lane ended (the run stopped, a budget)."""
        from prototype import KINDS

        for x in bb.get(brief)["payload"].get("batch_tasks") or []:
            t = bb.get(x)
            p = t["payload"].get("prototype") or {}
            if t["status"] != "DRAFT" or p.get("kind") not in KINDS:
                continue
            if (not p.get("versions") and not p.get("rounds")) or p.get("revise"):
                if not self.prototype_round(bb, brief, token, start, t, text):
                    return False
        return True

    def prototype_round(self, bb, brief: str, token: int, start: str, task: Dict[str, Any], text: str) -> bool:
        """One round of a task's prototype, a worker in the reviewer's sandbox (a read-only copy of the base commit;
        it writes out/ and its result file only). prototype.parse_round checks what it wrote; each version is
        stored as a git tree under refs/khoros/prototypes/<task> (never a branch), then recorded on the task."""
        import prototype as proto

        tid = task["id"]
        p = task["payload"]["prototype"]
        kind, versions = p["kind"], list(p.get("versions") or [])
        first = not versions
        parent = "" if first else ((p.get("revise") or {}).get("from") or versions[-1]["version"])
        definition = {"id": tid, "title": task["title"], "kind": task["task_type"], "prototype": kind,
                      "criteria": task["payload"].get("acceptance_criteria") or [],
                      "scope": task["payload"].get("scope_files") or [], "need": task["payload"].get("need"),
                      "hypothesis": task["payload"].get("hypothesis")}
        feedback = [{k: f.get(k) for k in ("source", "version", "text")} for f in p.get("feedback") or []]
        files = {"brief.md": text, "task.json": json.dumps(definition, indent=1),
                 "feedback.json": json.dumps(feedback, indent=1)}
        prompt = prototype_prompt(task, brief, kind, first, parent)
        spent0 = int((bb.get(brief)["payload"].get("engine") or {}).get("output_tokens") or 0)
        got: List[Dict[str, Any]] = []
        problem = ""
        for _ in range(2):
            d = self.review_dir(brief, f"prototype-{tid}", start, files)
            if versions:  # earlier versions, read-only beside the brief: the revision starts from the parent
                proto.extract(self.root, tid, d / "context" / "versions")
            (d / "out").mkdir()
            rec = self.phase(bb, brief, token, d, "", "", "prototype", "", role="prototype", cwd=d, prompt=prompt)
            if rec is None:
                return False
            if "_failed" in rec:
                problem = rec["_failed"]
                continue
            got, problem = proto.parse_round(rec, d, kind, first)
            if not problem:
                break
            self.log(f"{tid} prototype: {problem}")
        spent = int((bb.get(brief)["payload"].get("engine") or {}).get("output_tokens") or 0) - spent0
        if problem:
            bb.record_prototype(brief, tid, [], problem[:500], token)
            self.emit("prototype.failed", tid, brief=brief, problem=problem[:300], output_tokens=spent)
            return True
        new: List[Dict[str, Any]] = []
        try:  # the whole round in one ref update, then on the board; a failure is recorded, never fatal
            on_ref = proto.ref_versions(self.root, tid)
            orphans = [x for x in on_ref if x not in {v["version"] for v in versions}]
            if orphans:  # a round that stopped between its ref update and the board: kept, never reused
                self.emit("prototype.orphaned", tid, versions=orphans)
            first_n = proto.next_version([v["version"] for v in versions], on_ref)
            for i, v in enumerate(got, first_n):
                new.append({"version": f"v{i}", "tree": proto.tree_of(self.root, v["folder"], v["files"]),
                            "parent": parent or None, "round": int(p.get("rounds") or 0) + 1,
                            "concept": v["concept"], "files": len(v["files"]),
                            "bytes": sum(n for _, n in v["files"]), "inventory": v["inventory"], "at": self.clock(),
                            "output_tokens": spent // len(got)})
            state = {"id": tid, "payload": {"prototype": {**p, "versions": [*versions, *new]}}}
            commit = proto.store(self.root, tid, [(x["version"], x["tree"]) for x in new], proto.manifest(state))
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as e:
            bb.record_prototype(brief, tid, [], f"the round could not be stored: {e}"[:500], token)
            self.emit("prototype.failed", tid, brief=brief, problem=str(e)[:300], output_tokens=spent)
            return True
        for x in new:
            x["commit"] = commit
        bb.record_prototype(brief, tid, new, "", token)
        self.emit("prototype.versions", tid, brief=brief, versions=[v["version"] for v in new], prototype=kind,
                  parent=parent or None, output_tokens=spent)
        self.log(f"{tid}: prototype round wrote {', '.join(v['version'] for v in new)}")
        return True

    def advise(self, bb, tid: str, token: int, start: str, tasks: List[Dict[str, Any]], brief: str, docs: str,
               cfg: Dict[str, Any]) -> bool:
        """The advisor (RFC v6 §3.7) on the batch's feature tasks with at least product.advise_min_criteria
        criteria: at most 3 findings each, kept only with a quote that is on the line it cites and a kind the kill
        rule has not switched off. It never blocks: a failed advise is recorded on the brief. -> False when the
        lane ended (the run stopped)."""
        import product

        advised = [t for t in tasks if t["kind"] == "feature"
                   and len(t["criteria"]) >= int(cfg.get("advise_min_criteria") or 0)]
        killed = product.killed_kinds(bb.list())
        live = [k for k in product.ADVICE_KINDS if k not in killed]
        record: Dict[str, Any] = {"advised": [t["id"] for t in advised], "killed": killed, "findings": 0,
                                  "dropped": {}, "failed": None}
        if not advised or not live:
            record["failed"] = "nothing to advise on" if not advised else "every finding kind is killed"
            bb.record_advice(tid, {}, record, token)
            return True
        files = {"brief.md": brief, "batch.json": json.dumps(advised, indent=1)}
        prompt = product_prompt(bb.get(tid), "advise", docs, live, 0)
        problem = ""
        for _ in range(2):
            d = self.review_dir(tid, "advise", start, files)
            rec = self.phase(bb, tid, token, d, "", "", "advise", "", role="product", cwd=d, prompt=prompt)
            if rec is None:
                return False
            if "_failed" in rec:
                problem = rec["_failed"]
                continue
            tree = (d / "tree").resolve()
            lines = {"context/brief.md": brief.splitlines()}

            def line_of(source: str, n: int, d=d, tree=tree, lines=lines) -> Optional[str]:
                rel = norm_path(source)
                rel = rel[len("tree/"):] if rel.startswith("tree/") else rel
                if rel not in lines:
                    path = (tree / rel).resolve()
                    if rel.startswith("/") or not str(path).startswith(str(tree) + os.sep) or not path.is_file():
                        return None
                    lines[rel] = path.read_text(encoding="utf-8", errors="replace").splitlines()
                return lines[rel][n - 1] if 0 < n <= len(lines[rel]) else None

            advice, dropped, problem = product.parse_advice(rec, record["advised"], line_of, killed)
            if not problem:
                record.update(findings=sum(len(v) for v in advice.values()), dropped=dropped)
                bb.record_advice(tid, advice, record, token)
                self.emit("product.advice", tid, findings=record["findings"], dropped=dropped,
                          kinds=sorted({a["kind"] for v in advice.values() for a in v}), killed=killed)
                return True
        record["failed"] = problem[:500]
        bb.record_advice(tid, {}, record, token)
        self.emit("product.advice", tid, findings=0, failed=problem[:300])
        return True

    def count_gate(self, ok: bool) -> None:
        with self.lock:
            bb = self._board()
            try:
                fails = 0 if ok else int(self.run_row(bb)["data"].get("gate_failures") or 0) + 1
                bb.run_set(self.run_id, data={"gate_failures": fails})
            finally:
                bb.db.close()

    def fail(self, bb, tid: str, token: int, why: str) -> None:
        """A failed attempt: retried once from a fresh session with a handoff note, then BLOCKED."""
        task = bb.get(tid)
        eng = dict(task["payload"].get("engine") or {})
        failed = int(eng.get("failed_attempts") or 0) + 1
        eng.update(failed_attempts=failed, handoff=f"Attempt {failed} failed: {why} Your branch keeps its "
                                                   f"commits; continue from there.")
        if failed >= MAX_ATTEMPTS:
            bb.note(tid, {"engine": eng}, token=token)
            if bb.get(tid)["status"] in ("CLAIMED", "SUBMITTED"):
                bb.block(tid, f"{failed} attempts failed; the last: {why}"[:2000], "attempts", by=ENGINE_ACTOR,
                         token=token)
            self.log(f"blocked {tid}: {failed} attempts failed")
        elif bb.get(tid)["status"] == "SUBMITTED":
            # a failed rebase phase: the submitted commit did not land, and a claim cannot be released
            bb.note(tid, {"engine": eng}, token=token)
            bb.land_failed(tid, why[:1000], token=token)
            bb.block(tid, f"it did not land: {why}"[:2000], "land",
                     by=ENGINE_ACTOR, token=token)
            self.log(f"blocked {tid}: it did not land")
        else:
            bb.release(tid, note=f"attempt {failed} failed: {why}"[:1000], token=token, extra={"engine": eng})
            self.log(f"released {tid} for a retry: {why[:200]}")

    def keep_gated(self, bb, tid: str, token: int) -> bool:
        """The run or the budget ends a lane whose branch is still at the commit the gate accepted last: the task's
        next lane goes on from there (work), it does not do the work again. A failed attempt never comes here."""
        gated = bb.get(tid)["payload"].get("gated") or {}
        if not gated.get("commit") or TaskRepo(self.main, self.state, tid).head() != gated["commit"]:
            return False
        bb.note(tid, {"gated": {**gated, "go_on": True}}, token=token)
        return True

    def stopped(self, bb, tid: str, token: int, why: str, eng: Optional[Dict[str, Any]] = None) -> None:
        """The run stopped or paused under a task: not the worker's failure. A claim is released; a submitted
        task (in its rebase) keeps its submit, with the reason as its land_failure."""
        status = bb.get(tid)["status"]
        if status == "CLAIMED":
            self.keep_gated(bb, tid, token)
            bb.release(tid, note=why, token=token, extra={"engine": eng} if eng else None)
        elif status == "SUBMITTED":
            if eng:
                bb.note(tid, {"engine": eng}, token=token)
            bb.land_failed(tid, why, token=token)

    def phase(self, bb, tid: str, token: int, wt: Path, branch: str, target: str, phase: str, handoff: str,
              reason: str = "", role: str = "worker", cwd: Optional[Path] = None,
              prompt: Optional[str] = None, continues: int = 0) -> Optional[Dict[str, Any]]:
        """Run one phase. role: "worker" (the implementer, in its worktree: implement, answer, rebase), "reviewer"
        (a review or the adjudication, in `cwd`, a read-only copy of a commit, writing only its result file there)
        or "shadow" (an extra review: its tokens are booked apart and its failure never touches the task; a budget
        that is spent before or under it blocks the task as any phase's does).
        -> the result file's record; for a reviewer or shadow, {"_failed": why} when it failed (the caller retries
        or blocks); None when the phase ended the lane (the task was released, blocked or the run stopped).
        continues: how many sessions of this phase ran out of turns before this one."""
        if not self.wait_login(tid):
            self.stopped(bb, tid, token, f"the run stopped before {phase}")
            return None
        task = bb.get(tid)
        eng = dict(task["payload"].get("engine") or {})
        worker = role == "worker"
        counter = "attempts" if worker else "reviews"
        attempt = int(eng.get(counter) or 0) + 1
        cap, wall, tier = self.budget(task)
        spent, paid = self.spent(task)
        task_usd, session_usd = self.usd("task_usd"), self.usd("session_usd")
        # what the session may cost: its own limit, or what the task has left when that is less
        max_usd = min([x for x in (session_usd, task_usd and max(0.01, task_usd - paid)) if x] or [0.0])
        floor = float(self.cfg("engine")["min_free_mb"])
        if free_mb(self.state) < floor:
            self.stopped(bb, tid, token, f"less than {floor:.0f} MB free: {phase} not started")
            return None
        gone = self.exhausted(task)
        if gone:  # (an extra review too: the task needs each review of its tier)
            self.block_budget(bb, tid, token, f"budget exhausted before {phase}: {gone}")
            return None
        import sandbox
        from sandbox import remove_beneath

        where = Path(cwd) if cwd is not None else wt
        rel = protocol()["result_file"] if worker else protocol()["review"]["result_file"]
        remove_beneath(where, rel)  # a result belongs to the session that wrote it
        if worker:
            TaskRepo(self.main, self.state, tid).set_refs(self.ops["refs"]())
            write_task_file(where, task, target, self.open_tasks(bb, tid))
        prompt = prompt or build_prompt(task, phase, branch, target, handoff=handoff, reason=reason,
                                        previous=self.last_result(tid) if phase == "rebase" else "")
        session = str(uuid.uuid4())
        name = f"{tid}-{phase}-{attempt}"
        try:
            argv, env, spec, claude_home = self.worker_launch(tid, wt, branch, target, phase, attempt, session, name,
                                                              role=role, cwd=where, max_usd=max_usd)
        except sandbox.Refused as e:  # the allowlist, as resolved now, would show what the sandbox hides
            why = f"the OS sandbox for {phase} was refused: {e}"
            self.emit("sandbox.refused", tid, role=role, phase=phase, reason=str(e))
            self.log(f"{name}: {why}")
            if role == "shadow":
                return {"_failed": why}
            bb.block(tid, why, "sandbox", by=ENGINE_ACTOR, token=token)
            return None
        before = self.protected()
        seq0 = max([e["seq"] for e in bb.events()] or [0])
        meter = self.meters[tid] = StreamMeter(self.clock)
        t0 = self.clock()
        with self.session_files(tid, spec, claude_home), \
                open(self.dir / f"{name}.jsonl", "w", encoding="utf-8") as log, \
                open(self.dir / f"{name}.stderr", "w", encoding="utf-8") as err:
            try:
                proc = subprocess.Popen(argv, cwd=str(where), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=err, text=True, start_new_session=True,
                                        pass_fds=spec.pass_fds() if spec else ())
            finally:
                if spec:
                    spec.close()  # bwrap has its copies: the allowlist's binds are pinned
            self.workers[tid] = proc
            eng.update({counter: attempt, "run": self.run_id})
            bb.note(tid, {"engine": eng}, token=token)
            bb.lease_set(tid, self.run_id, token, phase, attempt, pid=proc.pid, worktree=str(where),
                         data={"session": session, "budget": cap, "spent_before": spent, "tier": tier, "role": role})
            reader = threading.Thread(target=self._read, args=(proc, meter, log), daemon=True)
            reader.start()
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except OSError:
                pass
            ended = self.watch(bb, tid, proc, meter, cap - spent, wall, t0)
            reader.join(timeout=10)
            self.workers.pop(tid, None)
        use = meter.usage()
        duration = self.clock() - t0
        changed = self.sandbox_report(tid, phase, name, meter, before, claude_home)
        eng = dict(bb.get(tid)["payload"].get("engine") or {})
        self.book(eng, use, role, session)
        paid += float(use["cost_usd"] or 0)
        # a review that finished has its findings, whatever its last turn cost: what comes after it finds the budget
        # spent. (the limit's poll may have met a session that was done and only closing down)
        reviewed = role in ("reviewer", "shadow") and use["subtype"] == "success" and not use["is_error"] \
            and (ended == "budget" or (ended is None and proc.returncode == 0)) \
            and read_result(where, rel)[0] is not None
        ended = None if reviewed else ended
        outcome = ended or ("exited" if reviewed or proc.returncode == 0 else f"exit {proc.returncode}")
        self.attempt(tid, use, phase=phase, attempt=attempt, outcome=outcome, tier=tier, role=role,
                     duration_s=round(duration, 1), session=use["session"] or session,
                     task_tokens=eng.get("output_tokens") or 0, budget=cap, max_usd=max_usd or None,
                     sandbox=self.sandbox or "none", sandbox_denied=len(meter.denied), protected_changed=len(changed))
        self.log(f"{name}: {outcome}, {use['output_tokens']} output tokens, ${float(use['cost_usd'] or 0):.2f}, "
                 f"{duration:.0f} s")
        # not trusting the actor field (a worker can set it): every event on the task this engine did not write
        foreign = [e for e in bb.events(tid) if e["seq"] > seq0 and e["seq"] not in self.written]
        now = bb.get(tid)
        if now["lease_token"] != token or now["status"] not in ("CLAIMED", "SUBMITTED") or foreign:
            what = ", ".join(f"{e['kind']} by {e['actor']}" for e in foreign) or f"it is {now['status']}"
            self.emit("engine.board_write", tid, events=[e["kind"] for e in foreign], status=now["status"])
            self.log(f"{tid} changed on the board during its phase: {what}")
            if now["lease_token"] == token:
                bb.note(tid, {"engine": eng}, token=token)
                bb.tampered(tid, f"the board was written during the {role}'s phase ({what}): workers do not "
                            f"write the board", by=ENGINE_ACTOR, token=token)
            return None
        bb.note(tid, {"engine": eng}, token=token)
        if ended == "stopped":
            eng[counter] = attempt - 1  # not the worker's failure
            self.stopped(bb, tid, token, "the run stopped", eng)
            return None
        if ended == "limited":
            reset = meter.limited or 0.0
            self.limited_until = reset if reset > self.clock() else \
                self.clock() + float(self.cfg("run")["rate_limit_minutes"]) * 60
            self.emit("engine.rate_limited", tid, until=self.limited_until)
            eng[counter] = attempt - 1
            self.stopped(bb, tid, token, "an API limit paused the run", eng)
            return None
        over = spent + use["output_tokens"] > cap
        if over and ended is None and not reviewed:
            ended = "budget"  # it went over between two polls and exited: its final totals decide, never the gate
        if ended is None and not reviewed and (use["subtype"] == "error_max_budget_usd"
                                               or (task_usd and paid > task_usd)):
            ended = "money"
        if ended is None and use["subtype"] == "error_max_turns" and worker and continues < MAX_CONTINUES:
            self.log(f"{name}: out of turns ({self.cfg('engine')['max_turns']}) with {cap - spent - use['output_tokens']} "
                     f"output tokens left: a fresh session goes on ({continues + 1} of {MAX_CONTINUES})")
            self.emit("engine.continued", tid, phase=phase, attempt=attempt, number=continues + 1,
                      tokens_left=cap - spent - use["output_tokens"])
            first = prompt.split(CONTINUE_MARK)[0]
            return self.phase(bb, tid, token, wt, branch, target, phase, handoff, reason=reason, role=role, cwd=cwd,
                              prompt=first + CONTINUE_MARK + "\n".join(protocol()["continue"]) + "\n",
                              continues=continues + 1)
        if ended in ("budget", "money", "wallclock") or use["subtype"] == "error_max_turns":
            why = {"budget": f"its output tokens reached the budget: {spent + use['output_tokens']} of {cap} ({tier})",
                   "money": f"its cost reached the task's limit: ${paid:.2f} of ${task_usd:.2f} (budget.task_usd)"
                   if task_usd and (paid > task_usd or max_usd != session_usd) else
                   f"the {phase} session reached its limit: ${float(use['cost_usd'] or 0):.2f} of ${max_usd:.2f} "
                   "(budget.session_usd)",
                   "wallclock": f"the {phase} phase ran past {wall / 60:.0f} min (engine.phase_minutes x {tier})"
                   }.get(ended, f"the {phase} phase reached engine.max_turns"
                       + (f" in {continues + 1} sessions" if continues else ""))
            if role == "shadow" and ended not in ("budget", "money"):
                return {"_failed": why}
            self.block_budget(bb, tid, token, f"budget exhausted: {why}")
            return None
        failed = ""
        if ended == "stalled":
            failed = f"stalled: no stream event and no busy child process for {self.cfg('run')['stall_minutes']} " \
                     f"min in {phase}."
        elif proc.returncode != 0 and not reviewed:
            failed = f"the worker exited with {proc.returncode} in {phase}."
        result, problem = (None, "") if failed else read_result(where, rel)
        failed = failed or (problem + "." if result is None else "")
        if not failed and role in ("reviewer", "shadow") and result.get("question"):
            failed = "a reviewer does not ask the owner: it writes its findings."
        if failed:
            if not worker:
                return {"_failed": failed}
            self.fail(bb, tid, token, failed)
            return None
        if result.get("question"):
            bb.block(tid, "the worker asks the owner", "question", by=ENGINE_ACTOR,
                     question=str(result["question"]), token=token)
            return None
        if not worker:
            try:
                result["_transcript"] = hashlib.sha256((self.dir / f"{name}.jsonl").read_bytes()).hexdigest()
            except OSError:
                pass
        return result

    def block_budget(self, bb, tid: str, token: int, why: str) -> None:
        """BLOCKED on its budget, with the question the owner decides."""
        eng = bb.get(tid)["payload"].get("engine") or {}
        left = " The gate accepted its work: only the reviews, the answers to them and the landing that are left run " \
               "then." if self.keep_gated(bb, tid, token) else ""
        bb.block(tid, why, "budget", by=ENGINE_ACTOR, token=token,
                 question=f"So far {tid} cost ${float(eng.get('cost_usd') or 0):.2f} and "
                          f"{int(eng.get('output_tokens') or 0)} output tokens. Go on with it, or drop or split it? "
                          f"An answer lets it spend a further {allotment(bb.get(tid), self.cfg('budget'))} "
                          f"(`khoros answer {tid} \"go on\"`); its commits are on its branch.{left}")

    @contextlib.contextmanager
    def session_files(self, tid: str, spec, claude_home: Optional[Path]):
        """Around a session: what it needed on disk and nothing needs after it. The copy of the owner's login goes at
        once, and what it wrote in engine.sandbox_writable, so nothing after it sees that."""
        from sandbox import drop_login

        try:
            yield
        finally:
            self.meters.pop(tid, None)
            if claude_home:
                drop_login(claude_home)
            if spec:
                spec.discard()

    def open_tasks(self, bb, tid: str) -> List[Dict[str, Any]]:
        ids = set(self.ops["open_tasks"](bb, tid)) if "open_tasks" in self.ops else set()
        return [t for t in bb.list() if t["id"] in ids]

    def worker_launch(self, tid: str, wt: Path, branch: str, target: str, phase: str, attempt: int, session: str,
                      name: str, role: str = "worker",
                      cwd: Optional[Path] = None,
                      max_usd: float = 0.0) -> Tuple[List[str], Dict[str, str], Optional[Any], Optional[Path]]:
        """A worker's command line and environment, in its OS sandbox. The environment is built here, not
        inherited: the base names, ANTHROPIC_*, engine.pass_env, and what the engine sets (KHOROS_WORKER, the task,
        the build slots, a state folder of its own for its khoros commands, its copy of Claude Code's config).
        A reviewer gets a scratch folder and a Claude Code config of its own (it never sees the implementer's
        transcripts), read-only tools and a sandbox where only its review folder is writable.
        -> (argv, env, sandbox spec or None, the worker's CLAUDE_CONFIG_DIR or None)."""
        import sandbox

        eng = self.cfg("engine")
        worker = role == "worker"
        wdir = self.dir / "workers" / tid / ("" if worker else f"review-{phase}")
        scratch = wdir / "scratch"
        (scratch / "state").mkdir(parents=True, exist_ok=True)
        settings = wdir / "settings.json"
        allowed = self.allowed() if worker else (PROTOTYPE_TOOLS if role == "prototype" else REVIEW_TOOLS)
        denied = DENIED_TOOLS + ([] if worker else (PROTOTYPE_DENIED if role == "prototype" else REVIEW_DENIED))
        settings.write_text(json.dumps({"permissions": {"allow": allowed, "deny": denied}}, indent=1))
        setenv = dict(KHOROS_WORKER="1", KHOROS_TASK_ID=tid, KHOROS_RUN_ID=self.run_id, KHOROS_PHASE=phase,
                      KHOROS_TARGET=target, KHOROS_ATTEMPT=str(attempt), KHOROS_ROLE=role,
                      KHOROS_BUILD_SLOTS=str(eng["max_concurrent_builds"]), KHOROS_SLOT_DIR=str(slots_dir(self.state)),
                      KHOROS_STATE_DIR=str(scratch / "state"), KHOROS_SANDBOX=self.sandbox or "none",
                      KHOROS_MAIN_CHECKOUT=str(self.main),
                      KHOROS_ENGINE=os.environ.get(ENGINE_TAG, ""))
        claude_home = None
        if self.sandbox == "bwrap":
            claude_home = scratch / "claude"
            sandbox.prepare_claude_home(claude_home)
            # `khoros` is this engine's own CLI: the launcher in the owner's home is hidden from an implementer
            setenv.update(CLAUDE_CONFIG_DIR=str(claude_home), TMPDIR="/tmp",
                          PATH=os.pathsep.join([str(Path(__file__).resolve().parents[1] / "bin"),
                                                os.environ.get("PATH", "/usr/bin:/bin")]))
        env = sandbox.worker_env(os.environ, [str(x) for x in eng.get("pass_env") or []], setenv)
        argv = self.argv(session, settings, allowed=allowed, denied=denied, reviewer=not worker, max_usd=max_usd)
        spec = None
        if self.sandbox == "bwrap":
            sandbox.private_daemons(env)
            try:
                spec = sandbox.worker_spec(self.main, self.state, wt, TaskRepo(self.main, self.state, tid).gdir,
                                           scratch, claude_home, settings, slots_dir(self.state), eng,
                                           program=argv[0]) if worker else \
                    sandbox.reviewer_spec(self.main, self.state, Path(cwd), scratch, claude_home, settings, eng,
                                          program=argv[0])
            except sandbox.Refused:  # no session will drop it (session_files)
                sandbox.drop_login(claude_home)
                raise
            argv = spec.argv(argv)
        record = spec.record(env) if spec else {"kind": role, "tool": "none (engine.sandbox: off)",
                                                "env": sorted(env)}
        (self.dir / f"{name}.sandbox.json").write_text(json.dumps(record, indent=1))
        return argv, env, spec, claude_home

    def protected(self) -> Optional[Dict[str, Any]]:
        from sandbox import snapshot

        try:
            return snapshot(self.main, self.state)
        except (OSError, subprocess.SubprocessError) as e:
            self.log(f"cannot snapshot the protected paths: {e}")
            return None

    def sandbox_report(self, tid: str, phase: str, name: str, meter: "StreamMeter", before: Optional[Dict[str, Any]],
                       claude_home: Optional[Path]) -> List[str]:
        """After a phase: the denials the worker met (from its tool results), MCP tools its session should not have
        had, and what changed in protected paths (a write the sandbox missed, or a write when it is off). -> the
        changed paths."""
        from sandbox import changes

        changed = changes(before, self.protected() or before) if before else []
        if meter.mcp:
            self.emit("engine.mcp_tools", tid, attempt=name, phase=phase, count=len(meter.mcp), found=meter.mcp[:50])
            self.log(f"{name}: WARNING: the session started with MCP servers or tools, --strict-mcp-config or not: "
                     + ", ".join(meter.mcp[:10]))
        if meter.denied:
            self.emit("sandbox.denied", tid, attempt=name, sandbox=self.sandbox, count=len(meter.denied),
                      denied=meter.denied[:30])
            self.log(f"{name}: the sandbox denied {len(meter.denied)} access(es): " + " | ".join(meter.denied[:5]))
        if changed:
            self.emit("sandbox.changed", tid, attempt=name, sandbox=self.sandbox, paths=changed[:50])
            self.log(f"{name}: protected paths changed during the phase (by the worker or someone else): "
                     + "; ".join(changed[:10]))
        return changed

    def argv(self, session: str, settings: Path, allowed: Optional[List[str]] = None,
             denied: Optional[List[str]] = None, reviewer: bool = False, max_usd: float = 0.0) -> List[str]:
        eng = self.cfg("engine")
        claude = os.environ.get("KHOROS_CLAUDE_BIN") or str(eng.get("claude_bin") or "") or "claude"
        argv = [claude, "-p", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages",  # the real usage of each message (StreamMeter)
                "--max-turns", str(int(eng["max_turns"])),
                "--permission-mode", "acceptEdits", "--permission-prompts", "none",
                # no MCP server: a login brings the owner's claude.ai connectors (mail, documents) into every session,
                # outside the sandbox and the tool lists (checked on a real call, 2026-12-26: none is left)
                "--strict-mcp-config",
                "--settings", str(settings),
                "--session-id", session]
        if max_usd:
            argv += ["--max-budget-usd", f"{max_usd:.4f}"]
        if str(eng.get("model") or "").strip():
            argv += ["--model", str(eng["model"]).strip()]
        if reviewer:  # the commit's own .claude/settings*.json never configure its reviewer (its CLAUDE.md files
            argv += ["--setting-sources", "user"]  # are renamed in its copy: review_dir)
        # last, variadic: one argument per rule (a rule like "Bash(git log *)" holds spaces); the prompt is stdin
        return [*argv, "--allowedTools", *(allowed or self.allowed()), "--disallowedTools", *(denied or DENIED_TOOLS)]

    def allowed(self) -> List[str]:
        test = str(self.cfg("verify").get("test_command") or "").strip()
        extra = [str(x) for x in self.cfg("engine").get("allowed_tools") or []]
        runners = [r for names, rules in TEST_RUNNERS if any((self.root / n).exists() for n in names.split())
                   for r in rules]
        return list(dict.fromkeys([*ALLOWED_TOOLS, *([f"Bash({test} *)", f"Bash({test})"] if test else []),
                                   *runners, *extra]))

    def _read(self, proc: subprocess.Popen, meter: StreamMeter, log) -> None:
        told = None
        for line in proc.stdout:
            if meter.feed(line):
                log.write(line)
                log.flush()
            if meter.limits is not told:
                told = meter.limits
                self.write_limits(told)

    def write_limits(self, reading: List[float]) -> None:
        """The subscription's limits as a session just read them, for the dashboards of every project (dashboard.limits)."""
        path = self.state / "limits.json"
        tmp = path.with_name(f"limits.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps([round(self.clock()), *reading]), encoding="utf-8")
            tmp.replace(path)
        except OSError:  # a figure for the owner, not part of the run
            pass

    def watch(self, bb, tid: str, proc: subprocess.Popen, meter: StreamMeter, left: int, wall: float,
              t0: float) -> Optional[str]:
        """Until the worker exits -> None, or why the engine stopped it: stopped, stalled, budget, wallclock,
        limited."""
        stall = float(self.cfg("run")["stall_minutes"]) * 60
        progress = self.clock()
        live = Liveness(proc.pid)
        last_beat, beat_tokens = 0.0, 0
        while proc.poll() is None:
            now = self.clock()
            use = meter.usage()
            n, busy = live.poll()
            if busy:
                progress = now  # a busy child (a build) counts as alive
            alive = max(meter.last, progress)
            why = None
            if self.stop_event.is_set():
                why = "stopped"
            elif meter.limited is not None:
                why = "limited"
            elif use["output_tokens"] >= left:
                why = "budget"
            elif now - t0 > wall:
                why = "wallclock"
            elif now - alive > stall:
                why = "stalled"
            # the heartbeat carries the attempt's tokens: an engine that dies books them from there (recover)
            if now - last_beat >= 5 or why or use["output_tokens"] - beat_tokens >= max(1, left // 20):
                bb.beat(tid, self.run_id, {"last_event": meter.last, "progress": progress, "lines": use["lines"],
                                           "output_tokens": use["output_tokens"], "cost_usd": use["cost_usd"],
                                           "children": n}, at=now)
                last_beat, beat_tokens = now, use["output_tokens"]
            if why:
                self.log(f"{tid}: {why}; interrupting the worker")
                interrupt(proc, self.grace)
                proc.wait()
                return why
            time.sleep(0.2)
        if self.stop_event.is_set():
            return "stopped"  # the engine interrupted it (khoros run stop) before this loop saw the request
        if meter.limited is not None:
            return "limited"
        return None


def _event_time(ts: str) -> float:
    from ledger import board_ts

    return board_ts(ts)


# --------------------------------------------------------------------------- run control (the CLI's side)

def status(bb, state: Path, clock=time.time) -> Dict[str, Any]:
    """The current run for `khoros run status`, `khoros review` and the dashboard."""
    run = bb.current_run()
    if run is None:
        return {"run": None}
    beats = bb.heartbeats()
    engine = beats.get("run") or {}
    lanes = []
    tasks = {t["id"]: t for t in bb.list()}
    for lease in bb.leases():
        b = beats.get(lease["task_id"]) or {}
        d = b.get("data") or {}
        task = tasks.get(lease["task_id"])
        last = max(x for x in (d.get("last_event"), d.get("progress"), lease["started_at"]) if x)
        lanes.append({"task": lease["task_id"], "phase": lease["phase"], "attempt": lease["attempt"],
                      "pid": lease["pid"], "since": lease["started_at"], "idle_s": round(clock() - last),
                      "output_tokens": (Engine.spent(task)[0] if task else 0) + int(d.get("output_tokens") or 0),
                      "budget": (lease["data"] or {}).get("budget"), "cost_usd": d.get("cost_usd")})
    alive = pid_alive(run["pid"]) and cmdline_has(run["pid"], run["id"])
    unit = run["data"].get("unit") or ""
    watchdog = {"kind": "systemd" if unit else "none", "unit": unit,
                "state": unit_state(unit) if unit else "",
                "about": (f"systemd user unit {unit} (restarts a crashed engine)" if unit else
                          "none: a plain detached process (`khoros run resume` restarts a dead engine)")}
    data = engine.get("data") or {}
    # the engine's loop beats every tick; the run's own row changes when it starts (its self-test comes before a beat)
    quiet = round(clock() - max(engine.get("at") or 0, run["updated_at"]))
    return {"not_responding_s": quiet if alive and run["state"] in LIVE_STATES and quiet > NOT_RESPONDING else None,
            "run": {k: run[k] for k in ("id", "mode", "state", "reason", "pid", "plugin_version", "started_at")},
            "ids": run["data"].get("ids") or [], "engine_alive": alive,
            "heartbeat_age_s": round(clock() - engine["at"]) if engine.get("at") else None, "lanes": lanes,
            "gate_failures": int(run["data"].get("gate_failures") or 0), "watchdog": watchdog,
            "sandbox": data.get("sandbox") or "", "sleep_inhibited": bool(data.get("inhibited")) and alive,
            "base_anchor": run["data"].get("base_anchor") or ""}


def owner_questions(bb) -> Dict[str, List[Dict[str, Any]]]:
    """The digest's questions: BLOCKED tasks (the worker's question, the gate's or the engine's block) and the
    PARKED tasks that wait on them."""
    out: Dict[str, List[Dict[str, Any]]] = {"questions": [], "parked": []}
    for t in bb.list():
        p = t["payload"]
        if t["status"] == "BLOCKED":
            b = p.get("blocked") or {}
            out["questions"].append({"id": t["id"], "kind": b.get("kind"), "question": b.get("question"),
                                     "reason": b.get("reason"), "at": b.get("at")})
        elif t["status"] == "PARKED":
            k = p.get("parked") or {}
            out["parked"].append({"id": t["id"], "reason": k.get("reason"), "waits_for": k.get("waits_for") or []})
    return out


UNIT_PREFIX = "khoros-run-"


def unit_name(run_id: str) -> str:
    return UNIT_PREFIX + re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)


def systemctl(*args: str, timeout: float = 20) -> Optional[str]:
    exe = shutil.which("systemctl")
    if not exe:
        return None
    try:
        p = subprocess.run([exe, "--user", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def unit_state(unit: str) -> str:
    """"active", "activating" (waiting to restart), "inactive", ... or "gone"."""
    out = systemctl("show", "-p", "ActiveState", "-p", "SubState", "-p", "LoadState", unit) or ""
    props = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
    if props.get("LoadState") in (None, "not-found"):
        return "gone"
    return f"{props.get('ActiveState', '?')}" + (f" ({props['SubState']})" if props.get("SubState") else "")


def stop_unit(unit: str) -> None:
    """The owner stopped the run: the watchdog must not start the engine again."""
    if unit:
        systemctl("stop", unit, timeout=120)
        systemctl("reset-failed", unit)


def engine_env(source: Dict[str, str]) -> Dict[str, str]:
    """The engine's environment: the caller's, without what a Claude Code session adds to its commands (its markers,
    its messaging socket and token, its temporary folder, gone when the session ends). A run started from Claude is
    the same as one started in a terminal."""
    keep = ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN")
    inside = "CLAUDECODE" in source or "CLAUDE_CODE_ENTRYPOINT" in source
    return {k: v for k, v in source.items() if k != ENGINE_TAG and not (
        inside and k not in keep and (k.startswith("CLAUDE") or k in ("AI_AGENT", "TMPDIR")))}


# -- after a reboot (or a logout): the engine's transient unit is gone, and nothing else knows of the run

BOOT_RESUMES = 3  # a run brought back this often without the owner is left for them: something ends it each time
_SECRET = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|KEY|AUTH", re.I)
BOOT_ENV = ("PATH", "LANG", "LC_ALL", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME",
            "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")


def boot_unit_path(run_id: str) -> Path:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "systemd" / "user" / f"{unit_name(run_id)}-boot.service"


def boot_env(source: Dict[str, str]) -> Dict[str, str]:
    """What the persistent unit may hold of the environment: the toolchain's and khoros's own variables, never a
    secret (the file outlives the run's process)."""
    return {k: v for k, v in engine_env(source).items() if (k in BOOT_ENV or k.startswith("KHOROS_"))
            and not _SECRET.search(k) and "\n" not in v}


def boot_needs(source: Dict[str, str], pass_env: List[str]) -> List[str]:
    """The names of the variables the run was started with, that its workers get and the unit does not hold: without
    them after a reboot the owner resumes the run (a gate in another environment judges other things)."""
    held = boot_env(source)
    return sorted(k for k in engine_env(source) if k not in held and (
        k == "CLAUDE_CODE_OAUTH_TOKEN" or k.startswith("ANTHROPIC_") or any(fnmatch(k, str(p)) for p in pass_env)))


def write_boot_unit(argv: List[str], run_id: str, cwd: Path) -> Optional[Path]:
    """A persistent user unit, started at the owner's next login, that runs `argv` (khoros run _recover) once; it
    goes with the run (forget_boot_unit). -> its path, or None when it cannot be written."""
    def quoted(text: str, command: bool = False) -> str:
        text = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return '"' + (text.replace("$", "$$") if command else text) + '"'

    path = boot_unit_path(run_id)
    lines = ["[Unit]", f"Description=Khoros: bring back run {run_id} after a restart", "", "[Service]", "Type=oneshot",
             "KillMode=process", f"WorkingDirectory={str(cwd).replace('%', '%%')}",
             *(f"Environment={quoted(f'{k}={v}')}" for k, v in sorted(boot_env(dict(os.environ)).items())),
             # (systemd takes the program's own path as it is, and expands $ only in its arguments)
             "ExecStart=" + " ".join(quoted(a, command=i > 0) for i, a in enumerate(argv)), "", "[Install]", "WantedBy=default.target"]
    wants = path.parent / "default.target.wants" / path.name
    try:
        wants.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
        if not os.path.lexists(wants):
            os.symlink(path, wants)  # what `systemctl --user enable` does; it takes effect at the next login
    except OSError:
        return None
    return path


def going_down() -> bool:
    """Is the machine, or the owner's session, shutting down now?"""
    exe = shutil.which("systemctl")
    for scope in (["--user"], []) if exe else ():
        try:
            out = subprocess.run([exe, *scope, "is-system-running"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if out.strip() == "stopping":  # (it exits non-zero then)
            return True
    return False


def cut_short(run: Dict[str, Any]) -> bool:
    """Should this run be at work, for all its owner said? Live, or stopped only by a shutdown."""
    return run["state"] in LIVE_STATES or (run["state"] == "STOPPED" and bool(run["data"].get("shutdown")))


def forget_boot_unit(run_id: str) -> None:
    path = boot_unit_path(run_id)
    for p in (path.parent / "default.target.wants" / path.name, path):
        try:
            p.unlink()
        except OSError:
            pass


def interrupted(bb, state: Path, clock=time.time) -> str:
    """One line when the current run should be at work and no engine runs it (a reboot, a crash nothing restarts)."""
    run = bb.current_run()
    if run is None or not cut_short(run) or engine_running(state) or clock() - run["updated_at"] < 60:
        return ""
    unit = run["data"].get("unit") or ""
    if unit and unit_state(unit).startswith("activ"):  # active, or activating: the watchdog restarts it
        return ""
    return (f"Khoros run {run['id']} is {run['state']}, but its engine is not running (a restart, or a crash): "
            "`khoros run resume` goes on from the board, `khoros run stop` ends it")


def spawn(argv: List[str], state: Path, run_id: str, watchdog: str = "systemd",
          cwd: Optional[Path] = None) -> Tuple[int, str]:
    """Start the engine detached, output to the run's log. Under a transient systemd user service when
    systemd-run is here and engine.watchdog is not off: it restarts an engine that crashed (a non-zero exit or a
    signal; never one that ended, stopped or was stopped), which resumes from the board. -> (pid or 0, unit or "")."""
    d = run_dir(state, run_id)
    exe = shutil.which("systemd-run")
    if watchdog != "off" and exe and systemctl("show-environment") is not None:
        unit = unit_name(run_id)
        if unit_state(unit) != "gone":
            stop_unit(unit)
        env = [f"--setenv={k}={v}" for k, v in engine_env(os.environ).items() if "\n" not in v]
        cmd = [exe, "--user", "--quiet", "--collect", f"--unit={unit}", "-p", "Restart=on-failure",
               "-p", "RestartSec=10", "-p", "StartLimitIntervalSec=900", "-p", "StartLimitBurst=5",
               "-p", f"StandardOutput=append:{d / 'engine.out'}", "-p", f"StandardError=append:{d / 'engine.out'}",
               f"--working-directory={cwd or os.getcwd()}", *env, *argv]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            p = None
        if p is not None and p.returncode == 0:
            pid = int((systemctl("show", "-p", "MainPID", "--value", unit) or "0").strip() or 0)
            return pid, unit
    with open(d / "engine.out", "a") as out:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True, close_fds=True, cwd=str(cwd) if cwd else None,
                                env=engine_env(os.environ))
    return proc.pid, ""


def engine_lock(state: Path) -> Optional[int]:
    """The engine lock of a repository's state dir, held for the engine's lifetime: one engine at a time, whatever
    starts it. -> the lock's descriptor, or None when another engine holds it."""
    Path(state).mkdir(parents=True, exist_ok=True)
    fd = os.open(str(Path(state) / "engine.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def engine_running(state: Path) -> bool:
    """Does an engine run for this state dir? Read from its pid file, which it writes once it holds the engine
    lock: probing by taking the lock would make an engine starting at that moment exit as BUSY."""
    try:
        pid, run_id = pid_path(state).read_text().split()[:2]
    except (OSError, ValueError):
        return False
    return pid_alive(int(pid)) and cmdline_has(int(pid), "_engine") and cmdline_has(int(pid), run_id)


def main_loop(engine: Engine) -> str:
    """The detached process: the engine lock, pid file, start-up checks, ticks. -> the final state ("BUSY" when
    another engine runs here: this one changes nothing)."""
    lock = engine_lock(engine.state)
    if lock is None:
        print(f"khoros run: another engine runs for this repository (it holds {engine.state / 'engine.lock'}); "
              "this one exits")
        return "BUSY"
    os.environ[ENGINE_TAG] = engine_tag(engine.state, os.getpid())
    row = engine.run_row()
    if row["state"] not in LIVE_STATES:  # a watchdog restart after the run ended: nothing to do
        print(f"khoros run {engine.run_id} is {row['state']}: this engine exits")
        return row["state"]
    tmp = pid_path(engine.state).with_suffix(".tmp")
    tmp.write_text(f"{os.getpid()} {engine.run_id}\n")
    tmp.replace(pid_path(engine.state))
    engine.bb.run_set(engine.run_id, pid=os.getpid())
    stop = {"sig": None}

    def on_signal(sig, _frame):  # `kill <engine>`: stop like `khoros run stop`; a shutdown or logout: the same, but
        stop["sig"] = sig        # marked, so that the run goes on at the next login (khoros run _recover)
        down = going_down()
        try:
            # (never over a stop the owner already asked for: that one is final)
            engine.bb.run_set(engine.run_id, expect=("RUNNING", "PAUSED"), state="STOPPING", data={"shutdown": down},
                              reason="the machine shut down, or its owner logged out" if down else f"signal {sig}")
        except Exception:
            pass

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        if row["state"] == "STOPPING":  # the owner stopped it while it was down: release its tasks, no new work
            engine.stop_leftovers()
            engine.recover()
            engine.bb.run_set(engine.run_id, expect=("STOPPING",), state="STOPPED")
            return "STOPPED"
        ok, what = engine.start()
        if not ok:
            return "HALTED"
        return engine.loop()
    finally:
        try:
            if pid_path(engine.state).read_text().split()[0] == str(os.getpid()):
                pid_path(engine.state).unlink()
        except (OSError, IndexError):
            pass


def new_run_id() -> str:
    return time.strftime("R%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def parse_ids(raw: List[str]) -> List[str]:
    return [x for r in raw for x in re.split(r"[,\s]+", r) if x]
