"""
Khoros dashboard (stdlib only): a page of the owner's machine, light, that updates in place (RFC v7 §3). Two files in
the state directory: dashboard.html, a fixed page (dashboard_page.html of this folder, the same for every project),
and dashboard-data.js, what it shows, written again by the engine every DASHBOARD_EVERY seconds and by every khoros
command that changes the board. The open page loads the data file every two seconds and changes only the elements
that differ, so scroll position, focus, open details and typed text stay. No server, no request to anywhere: its
content security policy allows files of this machine only.

The page is read-only: a button copies the command that acts, for a terminal or the owner's Claude Code session.
Views: Now (is it working, does it need the owner, the day, what comes next, the limits of the Claude subscription),
All work (every task), Insights (where the time goes). This module decides what needs the owner and says it in plain
words (needs, WORDS, pause_kind); the page formats. Every text from the board, the ledger or a worker's session is
data in JSON and is escaped by the page where it is shown; only product_section and prototype_section are HTML, and
escape theirs here.
"""

import base64
import calendar
import hashlib
import html
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

PAGE = Path(__file__).with_name("dashboard_page.html")
KEEP_DAYS = 14  # a closed task keeps its timeline in the data file this long; older ones keep their totals
LIVE = ("RUNNING", "STOPPING", "PAUSED", "HALTED")  # run states whose engine should be alive
SPEC_CMD = "khoros spec show {id}  |  khoros spec accept {id}"
ADVICE_CMD = 'khoros advice accept|dismiss {id} --reason "…"'

# a phase of the engine -> (what kind of time it is, its name): w writing, r review
PHASES = {"implement": ("w", "Writing"), "answer": ("w", "Fixing"), "rebase": ("w", "Merging"),
          "fix-report": ("w", "Report"), "review": ("r", "Review"), "review-shadow-1": ("r", "Second review"),
          "review-shadow-2": ("r", "Third review"), "review-delta": ("r", "Second look"), "adjudicate": ("r", "Verdict"),
          "define": ("w", "Planning"), "advise": ("r", "Advice"), "prototype": ("w", "Prototype")}

# why a task is BLOCKED (its kind) -> the question in plain words, and what it means ("": its own text)
WORDS = {
    "question": ("It has a question", ""),
    "incomplete": ("Its new tests don’t fit the old code. How should it go on?",
                   "The tests can’t show that they fail without this change."),
    "untested": ("It has no test for its change. How should it go on?", ""),
    "honesty": ("Its report doesn’t match its work. How should it go on?", ""),
    "attempts": ("It keeps failing. How should it go on?", ""),
    "budget": ("It used up its budget. Go on?", ""),
    "review": ("The review needs you. How should it go on?", ""),
    "land": ("It couldn’t be merged. How should it go on?", ""),
    "findings": ("The investigation is finished. What next?", ""),
    "sandbox": ("Its sandbox was refused. How should it go on?", ""),
    "define": ("The plan couldn’t be written. How should it go on?", ""),
    "spec": ("A plan is ready for you", "Read it, then accept it or say what to change."),
    "harness_tampering": ("The task was changed while it was being worked on. Is that OK?", ""),
}

# why a run is paused -> (heading, what to do, the command to copy, its button)
PAUSES = {
    "login": ("Your Claude sign-in is about to end", "Use Claude Code once and the work goes on by itself.", "", ""),
    "look": ("Several results are waiting for a look", "It pauses so that you can check the direction.",
             "khoros seen", "Copy “I looked”"),
    "main": ("The main branch changed outside Khoros", "Continue if that was you.", "khoros run resume",
             "Copy “continue”"),
    "checkout": ("Finished work can’t be merged yet", "Your own checkout is in the way. The work goes on by itself then.",
                 "", ""),
    "disk": ("The disk is almost full", "Free some space and the work goes on by itself.", "", ""),
    "stuck": ("Nothing can go on", "What is left waits for something else.", "khoros run status", "Copy “show status”"),
    "version": ("Khoros was updated", "Start the work again to go on with the new version.", "khoros run resume",
                "Copy “continue”"),
    "other": ("The work is paused", "", "khoros run resume", "Copy “continue”"),
}
QUIET = ("limit", "money", "questions")  # pauses that end by themselves, or whose questions have their own cards


def esc(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _cmd(text: str) -> str:
    return f"<code>{esc(text)}</code>"


def prototype_versions(root: Path, rel: str) -> List[Dict[str, Any]]:
    """Folders under the prototype directory that hold an HTML file (each a version), and the directory itself
    when it holds one: existing prototype folders are read as they are."""
    base = (root / rel).resolve()
    if not base.is_dir():
        return []
    out = []
    for d in [base, *sorted(p for p in base.iterdir() if p.is_dir())]:
        pages = sorted(d.glob("*.html"))
        if not pages:
            continue
        page = next((p for p in pages if p.name == "index.html"), pages[0])
        out.append({"name": rel.rstrip("/") + ("/" if d == base else f"/{d.name}/"), "page": page,
                    "modified": max(p.stat().st_mtime for p in d.iterdir() if p.is_file())})
    return out


def _ts(rec: Dict[str, Any]) -> float:
    """A ledger record's time (UTC, ISO 8601) as epoch seconds; 0 when it has none."""
    try:
        frac = re.match(r"\.\d+", rec["ts"][19:])
        return calendar.timegm(time.strptime(rec["ts"][:19], "%Y-%m-%dT%H:%M:%S")) + (float(frac.group()) if frac else 0)
    except (KeyError, ValueError, TypeError):
        return 0.0


def lane_focus(state: Path, run_id: str, lane: Dict[str, Any]) -> Dict[str, str]:
    """What a lane's worker said and did last, from the tail of its live session transcript: {"says", "doing"}.
    Worker text: the caller escapes it."""
    path = state / "runs" / run_id / f"{lane['task']}-{lane['phase']}-{lane['attempt']}.jsonl"
    out = {"says": "", "doing": ""}
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return out
    import json

    for line in reversed(lines):
        if out["says"] and out["doing"]:
            break
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") != "assistant":
            continue
        for c in reversed((d.get("message") or {}).get("content") or []):
            if c.get("type") == "text" and not out["says"] and str(c.get("text") or "").strip():
                out["says"] = " ".join(str(c["text"]).split())[:300]
            elif c.get("type") == "tool_use" and not out["doing"]:
                i = c.get("input") or {}
                arg = i.get("command") or i.get("file_path") or i.get("pattern") or i.get("description") or ""
                if i.get("file_path"):
                    arg = str(arg).rsplit("/", 1)[-1]
                out["doing"] = f"{c.get('name')}: {' '.join(str(arg).split())}"[:200]
    return out


def lane_step(lane: Dict[str, Any], recs: List[Dict[str, Any]]) -> int:
    """The lane's place in STEPS: its worker's phase, or the gate or landing the engine runs after it."""
    phase = str(lane.get("phase") or "")
    if phase.startswith(("review", "adjudicate")):
        return 2
    since = lane.get("since") or 0
    later = [r for r in recs if _ts(r) >= since - 1]
    last = later[-1]["kind"] if later else ""
    if last in ("task.landing_intent", "gate.landing"):
        return 3
    if last in ("task.submitted", "gate.evidence", "gate.tier", "task.tiered") or (
            last == "engine.attempt" and (later[-1].get("attrs") or {}).get("phase") == phase):
        return 1
    return 0


def prototype_section(tasks: List[Dict[str, Any]]) -> List[str]:
    """RFC v6 §3.10 versions: each task's prototype timeline (versions in order, the chosen one, the feedback by
    source) with the commands that act on it, and the screenshot timeline of landed UI tasks against their
    baselines. Worker and feedback text is escaped; worker pages are never linked from here, only served by
    `khoros prototype serve` (or exported)."""
    from prototype import shot_marks

    rows = [t for t in tasks if (t["payload"].get("prototype") or {}).get("versions")
            or (t["payload"].get("prototype") or {}).get("screenshots")]
    if not rows:
        return []
    out = ["<b>Prototypes</b>"]
    for t in sorted(rows, key=lambda x: -x["updated_at"])[:20]:
        p = t["payload"]["prototype"]
        chosen = (p.get("chosen") or {}).get("version")
        items = [f'<li><b>{esc(v["version"])}</b>{" (chosen)" if v["version"] == chosen else ""} '
                 f'<span class="mid">round {esc(v.get("round"))}, from {esc(v.get("parent") or "-")}:</span> '
                 f'{esc(str(v.get("concept") or "")[:200])}'
                 + "".join(f' <span class="mid">[{esc(f.get("source"))}: {esc(str(f.get("text"))[:160])}]</span>'
                           for f in p.get("feedback") or [] if f.get("version") == v["version"]) + "</li>"
                 for v in p.get("versions") or []]
        general = [f for f in p.get("feedback") or [] if not f.get("version")]
        if general:
            items.append("<li>" + "; ".join(f'{esc(f.get("source"))}: {esc(str(f.get("text"))[:160])}'
                                            for f in general) + "</li>")
        if p.get("last_failure"):
            items.append(f'<li class="mid">last round failed: {esc(p["last_failure"][:200])}</li>')
        cmd = (f"khoros prototype serve {t['id']}  |  khoros prototype choose {t['id']} <version>  |  khoros "
               f"prototype feedback {t['id']} --from <who> \"…\"  |  khoros prototype revise {t['id']}")
        out.append(f'<div><b>{esc(t["id"])}</b> <span class="mid">{esc(t["status"].lower())}, {esc(p.get("kind"))}'
                   f'</span> {esc(t["title"][:100])} {_cmd(cmd)}<ul>{"".join(items)}</ul>')
        shots = [x for x in p.get("screenshots") or [] if x.get("shots") or x.get("error")]
        base = p.get("baseline") or {}
        for x in shots[-6:]:
            if x.get("error"):
                out.append(f'<div class="mid">screenshots at {esc(str(x.get("commit"))[:10])}: '
                           f'{esc(x["error"][:200])}</div>')
                continue
            imgs = "".join(f'<figure style="display:inline-block;margin:4px"><img src="{esc(Path(s["path"]).as_uri())}"'
                           f' alt="{esc(s["name"])}" style="max-height:220px;border:1px solid var(--border)">'
                           f'<figcaption class="mid">{esc(s["name"])}: {esc(mark)}</figcaption></figure>'
                           for s, mark in shot_marks(x["shots"], base))
            out.append(f'<div class="mid">{esc(str(x.get("commit"))[:10])} next to {esc(chosen or "-")}: '
                       f'{imgs}</div>')
        if shots and not base:
            out.append(f'<div class="mid">{_cmd("khoros prototype baseline " + t["id"])}</div>')
        out.append("</div>")
    return out


def product_section(tasks: List[Dict[str, Any]], stats: Optional[Dict[str, Any]]) -> List[str]:
    """Briefs whose batch waits for the owner (and the last accepted ones) as dependency layers, the advisor's open
    findings with the commands that decide them, and the P4 numbers."""
    from product import format_stats, layers

    by_id = {t["id"]: t for t in tasks}
    briefs = [t for t in tasks if t["task_type"] == "brief"]
    findings = [(t, a) for t in tasks for a in t["payload"].get("advice") or [] if a.get("status") == "open"]
    if not briefs and not findings:
        return []
    out = ["<h2>Product</h2>"]
    if stats:
        out.append(f'<pre class="mid">{esc(format_stats(stats))}</pre>')
    shown = [b for b in briefs if b["status"] != "LANDED"] + sorted(
        (b for b in briefs if b["status"] == "LANDED"), key=lambda b: -b["updated_at"])[:2]
    for b in shown:
        p = b["payload"]
        batch = [by_id[x] for x in p.get("batch_tasks") or [] if x in by_id]
        wait = b["status"] == "BLOCKED" and (p.get("blocked") or {}).get("kind") == "spec"
        out.append(f'<div class="mid"><b>{esc(b["id"])}</b> {esc(b["title"][:120])}: {esc(b["status"].lower())}'
                   + (f' {_cmd(SPEC_CMD.format(id=b["id"]))}' if wait else "") + "</div>")
        for i, layer in enumerate(layers(batch)):
            items = []
            for t in layer:
                tp = t["payload"]
                deps = [d for d in t["depends_on"]]
                flag = f' <span class="badge old">cites {esc(", ".join(tp["reopens"]))}</span>' if tp.get("reopens") else ""
                items.append(f'<li><b>{esc(t["id"])}</b> <span class="mid">{esc(t["status"].lower())} '
                             f'{esc(t["task_type"])}, need {esc(tp.get("need") or "-")}, '
                             f'{len(tp.get("acceptance_criteria") or [])} criteria'
                             + (f', after {esc(", ".join(deps))}' if deps else "") + f'</span>{flag} '
                             f'{esc(t["title"][:100])}</li>')
            out.append(f'<div>layer {i}<ul>{"".join(items)}</ul></div>')
    if findings:
        out.append(f"<b>Advice ({len(findings)} open)</b><ul>" + "".join(
            f'<li><b>{esc(t["id"])}:{esc(a["id"])}</b> {esc(a["kind"])} ({esc(a["confidence"])}): '
            f'{esc(a["claim"][:240])} <span class="mid">{esc(a["source"])}:{esc(a["line"])} '
            f'"{esc(a["quote"][:160])}"</span> '
            f'{_cmd(ADVICE_CMD.format(id=t["id"] + ":" + str(a["id"])))}</li>' for t, a in findings[:30]) + "</ul>")
    return out


# --------------------------------------------------------------------------- what the page shows

def pause_kind(reason: str) -> str:
    """The kind of a run's pause, from the engine's reason (Engine.pause_reason, stuck, version_note)."""
    for kind, mark in (("limit", "an API rate or usage limit"), ("money", "today's money limit"),
                       ("main", "commits khoros did not make"), ("look", "landings since the owner last looked"),
                       ("questions", "questions wait for the owner"), ("checkout", "passed the gate and cannot land"),
                       ("stuck", "nothing can go on"), ("disk", "MB free in"), ("login", "Claude login"),
                       ("version", "the installed Khoros changed")):
        if mark in reason:
            return kind
    return "other"


def _cut(text: Any, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def task_need(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What a task needs from the owner, in plain words, or None. answer: the page shows a box for one."""
    p, tid = t["payload"], t["id"]
    if t["status"] == "BLOCKED":
        b = p.get("blocked") or {}
        kind = str(b.get("kind") or "")
        head, about = WORDS.get(kind, ("A check stopped it. How should it go on?", ""))
        own, detail = str(b.get("question") or ""), str(b.get("reason") or "")
        if kind == "question":
            detail = ""
        need = {"key": tid, "task": tid, "at": b.get("at") or t["updated_at"], "h": head,
                "p": _cut(about or own or detail, 900 if kind == "question" else 300)}
        if kind == "spec":
            return {**need, "cmd": f"khoros spec show {tid}", "label": "Copy “show the plan”"}
        rest = "\n".join(x for x in dict.fromkeys([own, detail]) if x and " ".join(x.split()) != need["p"])
        return {**need, "d": rest[:2000], "answer": True, **({"quick": "go on"} if kind == "budget" else {})}
    wait = p.get("owner_wait") or {}
    if t["status"] == "SUBMITTED" and wait.get("reasons"):
        reasons = [str(x) for x in wait["reasons"]]
        rules = [x.split(":", 1)[1].strip() for x in reasons if x.startswith("changes the rules that judge:")]
        left = [x.split(":", 1)[1].strip() for x in reasons if x.startswith("not done:")]
        head = ("It changed protected files. Is that OK?" if rules else "It left something out. Is that OK?" if left
                else "It is finished. Is it OK to merge?")
        return {"key": tid, "task": tid, "at": wait.get("at") or t["updated_at"], "h": head,
                "p": _cut("; ".join([*rules, *left] or reasons), 900), "d": "\n".join(reasons)[:2000],
                "cmd": f"khoros land --confirm {tid}", "label": "Approve"}
    return None


def run_need(run: Optional[Dict[str, Any]], now: float) -> Optional[Dict[str, Any]]:
    """What the run itself needs from the owner."""
    r = (run or {}).get("run")
    if not r or r["state"] not in LIVE:
        return None
    reason, alive = str(r.get("reason") or ""), run.get("engine_alive")
    need = {"key": "run", "at": run.get("state_since") or now, "d": reason[:2000]}
    if r["state"] == "HALTED":
        many = reason.startswith("circuit breaker:") and "in a row" in reason
        return {**need, "h": "The work stopped itself", "p": "Several checks failed in a row. Answer what waits below, "
                "then start again." if many else _cut(reason, 300), "d": reason[:2000] if many else "",
                "cmd": "khoros run resume", "label": "Copy “start again”"}
    if r["state"] == "PAUSED" and reason:
        kind = pause_kind(reason)
        if kind in QUIET and alive:
            return None
        if kind not in QUIET and (alive or kind == "version"):
            head, about, cmd, label = PAUSES[kind]
            return {**need, "h": head, "p": about or _cut(reason, 300), "cmd": cmd, "label": label}
    if not alive:
        return {**need, "h": "The work stopped unexpectedly", "p": "Start it again and it goes on where it was.",
                "cmd": "khoros run resume", "label": "Copy “start again”"}
    if run.get("not_responding_s"):
        return {**need, "h": "Khoros doesn’t respond", "p": "It is running, but gave no sign for "
                f"{run['not_responding_s'] // 60} min.", "cmd": "khoros run status", "label": "Copy “show status”"}
    return None


def needs(tasks: List[Dict[str, Any]], run: Optional[Dict[str, Any]], stalled: List[Dict[str, Any]],
          now: float) -> List[Dict[str, Any]]:
    """Everything that waits for the owner: the run first, then the tasks, the longest wait first."""
    out = [n for n in map(task_need, tasks) if n]
    r = (run or {}).get("run")
    working = bool(r and r["state"] in LIVE and run.get("engine_alive"))
    for t in tasks:
        fail = t["payload"].get("land_failure")
        if t["status"] == "SUBMITTED" and fail and not working and not task_need(t):
            out.append({"key": t["id"], "task": t["id"], "at": fail.get("at") or t["updated_at"],
                        "h": "It couldn’t be merged", "p": _cut(fail.get("reason"), 300),
                        "cmd": f"khoros land {t['id']}", "label": "Copy “try again”"})
    for s in stalled:
        out.append({"key": f"stall-{s['id']}", "task": s["id"], "at": now - s["idle_min"] * 60,
                    "h": "It gave no sign for a while", "p": "Nobody has worked on it since then.",
                    "cmd": f'khoros task release {s["id"]} --note "no activity"', "label": "Copy “release it”"})
    parked = {t["id"]: set((t["payload"].get("parked") or {}).get("waits_for") or []) for t in tasks
              if t["status"] == "PARKED"}
    for n in out:  # the tasks parked on it, and on those
        held: set = set()
        while more := {tid for tid, on in parked.items() if tid not in held and on & (held | {n.get("task")})}:
            held |= more
        n["holds"] = len(held)
    out.sort(key=lambda n: n["at"])
    first = run_need(run, now)
    return ([first] if first else []) + out


def history(records: List[Dict[str, Any]], tids: Any) -> Dict[str, Dict[str, Any]]:
    """Per task, from the ledger: s, its stretches of time [kind, start, end, dollars, name] (w writing, g tests,
    r review, y waiting for the owner); ev, what happened [time, type, text]; f, the reviews' findings; cl, its
    claims [start, end]."""
    out = {tid: {"s": [], "ev": [], "f": [], "cl": [], "land": None, "drop": None, "why": "", "sum": ""}
           for tid in tids}
    wait: Dict[str, float] = {}
    for e in records:
        q = out.get(e.get("task_id") or "")
        if q is None:
            continue
        a, ts, k, tid = e.get("attrs") or {}, round(_ts(e)), e.get("kind") or "", e["task_id"]
        if k == "engine.attempt":
            kind, name = PHASES.get(str(a.get("phase")), ("w", str(a.get("phase") or "Work").replace("-", " ").capitalize()))
            q["s"].append([kind, round(ts - float(a.get("duration_s") or 0)), ts, round(float(a.get("cost_usd") or 0), 2),
                           name])
        elif k == "gate.evidence":
            ok = a.get("outcome") == "pass"
            took = float((a.get("durations") or {}).get("stage1_s") or 0)
            if took >= 1:
                q["s"].append(["g", round(ts - took), ts, 0, "passed" if ok else "sent it back"])
            if not ok:
                q["ev"].append([ts, "back", _cut((a.get("blocks") or [""])[0], 240)])
        elif k == "gate.landing":
            took = float(a.get("total_s") or 0)
            if took >= 5:
                q["s"].append(["g", round(ts - took), ts, 0, "before merging"])
        elif k == "task.claimed":
            q["cl"].append([ts, None])
        elif k in ("task.released", "task.blocked", "task.landed", "task.waits_for_owner", "task.dropped"):
            if q["cl"] and q["cl"][-1][1] is None:
                q["cl"][-1][1] = ts
            if k == "task.blocked":
                wait[tid] = ts
                q["ev"].append([ts, "ask", ""])
            elif k == "task.waits_for_owner":
                wait[tid] = ts
                q["ev"].append([ts, "hold", ""])
            elif k == "task.landed":
                q["land"] = ts
                q["ev"].append([ts, "land", ""])
            elif k == "task.dropped":
                q["drop"], q["why"] = ts, _cut(a.get("reason"), 300)
            else:
                q["ev"].append([ts, "retry", _cut(a.get("note"), 240)])
        elif k in ("task.answered", "task.owner_confirmed"):
            if tid in wait:
                q["s"].append(["y", round(wait.pop(tid)), ts, 0, "Waited for you"])
            q["ev"].append([ts, "answer" if k == "task.answered" else "ok", _cut(a.get("text"), 300)])
        elif k == "task.submitted":
            q["sum"] = _cut(a.get("summary"), 600)
        elif k == "review.finding" and a.get("claim"):
            q["f"].append([ts, str(a.get("severity") or ""), _cut(a["claim"], 300),
                           str(a.get("file") or "").rsplit("/", 1)[-1]])
    for q in out.values():
        q["s"].sort(key=lambda x: x[1])
    return out


def pauses(records: List[Dict[str, Any]], since: float) -> List[List[Any]]:
    """The run's pauses [start, end or None, kind], from the engine's engine.paused and engine.running records."""
    out: List[List[Any]] = []
    for e in records:
        if e.get("kind") == "engine.paused":
            kind, ts = pause_kind(str((e.get("attrs") or {}).get("reason") or "")), round(_ts(e))
            if out and out[-1][1] is None:
                if out[-1][2] == kind:
                    continue
                out[-1][1] = ts
            out.append([ts, None, kind])
        elif e.get("kind") == "engine.running" and out and out[-1][1] is None:
            out[-1][1] = round(_ts(e))
    return [p for p in out if (p[1] or since) >= since]


def lane_now(state: Path, run_id: str, lane: Dict[str, Any], recs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A lane's present: its step (0 write, 1 test, 2 review, 3 merge), the kind and name of what runs, since when,
    and its worker's last words."""
    step = lane_step(lane, recs)
    since = float(lane.get("since") or 0)
    kind, name = PHASES.get(str(lane.get("phase")), ("w", str(lane.get("phase") or "Work").capitalize()))
    if step in (1, 3):  # the engine's own work, after the session that ended last
        kind, name = "g", "Tests" if step == 1 else "Merging"
        since = max([_ts(r) for r in recs if r.get("kind") in ("engine.attempt", "task.submitted")
                     and _ts(r) >= since - 1] or [since])
    focus = lane_focus(state, run_id, lane) if step in (0, 2) else {"says": "", "doing": ""}
    return {"k": kind, "o": name, "at": round(since), "step": step, "attempt": lane.get("attempt"), **focus}


def limits(state: Path) -> Optional[List[float]]:
    """The newest reading of the Claude subscription's limits by any project's engine (they belong to the account):
    [read at, 5 hours used %, resets at, week used %, resets at], or None."""
    best = None
    for path in state.parent.glob("*/limits.json"):
        try:
            x = [float(v) for v in json.loads(path.read_text(encoding="utf-8"))]
        except (OSError, ValueError, TypeError):
            continue
        if len(x) == 5 and (best is None or x[0] > best[0]):
            best = x
    return best


def other_projects(state: Path) -> List[Dict[str, Any]]:
    """The other projects with a dashboard on this machine: name, page, and how many things need the owner there
    (the first line of their data file; None for a page of an older Khoros)."""
    out = []
    for page in state.parent.glob("*/dashboard.html"):
        if page.parent == state:
            continue
        x: Any = {}
        try:
            with open(page.with_name("dashboard-data.js"), encoding="utf-8") as f:
                x = json.loads(f.readline().lstrip("/ "))
        except (OSError, ValueError):
            pass
        x = x if isinstance(x, dict) else {}
        out.append({"name": str(x.get("name") or re.sub(r"-[0-9a-f]{10}$", "", page.parent.name)),
                    "url": page.as_uri(), "needs": x.get("needs") if isinstance(x.get("needs"), int) else None})
    return sorted(out, key=lambda p: p["name"].lower())


def page_data(root: Path, records: List[Dict[str, Any]], state: Path, tasks: List[Dict[str, Any]],
              run: Optional[Dict[str, Any]], stalled: List[Dict[str, Any]], day_usd: float, lanes: int,
              now: float, extra: str = "", missing: int = 0) -> Dict[str, Any]:
    """Everything the page shows, but when it was written."""
    from board import undefined

    by_id = {t["id"]: t for t in tasks}
    by_task: Dict[str, List[Dict[str, Any]]] = {}
    for x in records:
        if x.get("task_id"):
            by_task.setdefault(x["task_id"], []).append(x)
    past = history(records, by_id)
    r = (run or {}).get("run")
    at_work = {l["task"]: l for l in (run or {}).get("lanes") or []} if r and run.get("engine_alive") else {}
    if r:
        since = max([_ts(x) for x in records if x.get("kind") in ("engine.paused", "engine.halted")
                     and x.get("run_id") == r["id"]] or [float(r.get("started_at") or 0)])
        run = {**run, "state_since": round(since)}
    rows = []
    last = max((c[1] or now for h in past.values() for c in h["cl"]), default=now)  # the page shows the last day of work
    for t in tasks:
        p, h, tid = t["payload"], past[t["id"]], t["id"]
        if t["task_type"] == "brief" and t["status"] == "LANDED":
            continue
        closed = t["status"] in ("LANDED", "DROPPED", "REVERTED")
        landed_at = h["land"] or (round(p["landed_at"]) if p.get("landed_at") else None)
        row = {"id": tid, "title": t["title"][:200], "st": t["status"], "deps": t["depends_on"], "tier": p.get("tier"),
               "land": landed_at if t["status"] == "LANDED" else None,
               "drop": h["drop"] if t["status"] != "REVERTED" else None, "at": round(t["updated_at"]),
               "cost": round(float((p.get("engine") or {}).get("cost_usd") or 0), 2)}
        if t["status"] == "DRAFT":
            row["defined"] = not undefined(p)
        if closed and t["updated_at"] < min(now - KEEP_DAYS * 86400, last - 36 * 3600):
            tot: Dict[str, int] = {}
            for k, a, b, *_ in h["s"]:
                tot[k] = tot.get(k, 0) + max(0, b - a)
            rows.append({**row, "tot": tot})
            continue
        lane = at_work.get(tid)
        if lane:
            row["lane"] = lane_now(state, r["id"], lane, by_task.get(tid) or [])
            row["lane"]["since"] = h["cl"][-1][0] if h["cl"] else round(lane.get("since") or now)
            h["s"].append([row["lane"]["k"], row["lane"]["at"], None, 0, row["lane"]["o"]])
        elif h["cl"] and h["cl"][-1][1] is None and t["status"] != "CLAIMED":
            h["cl"][-1][1] = round(t["updated_at"])  # a claim whose end the ledger does not say
        rows.append({**row, "ac": [_cut(x, 400) for x in p.get("acceptance_criteria") or []][:12], "s": h["s"],
                     "ev": h["ev"][-40:], "f": h["f"][-20:], "cl": h["cl"], "why": h["why"], "sum": h["sum"]})
    midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    spent = sum(float((x.get("attrs") or {}).get("cost_usd") or 0) for x in records
                if x.get("kind") == "engine.attempt" and _ts(x) >= midnight)
    reason = str((r or {}).get("reason") or "")
    until = re.search(r"no new work until (\d\d:\d\d)", reason)
    audits = [now - (t["payload"].get("landed_at") or now) > 7 * 86400 for t in tasks if t["status"] == "LANDED"
              and (t["payload"].get("audit") or {}).get("sampled") and not t["payload"]["audit"].get("result")]
    return {"name": root.name, "tasks": rows, "needs": needs(tasks, run, stalled, now),
            "run": {"state": r["state"], "alive": bool(run.get("engine_alive")), "since": run["state_since"],
                    "kind": pause_kind(reason) if r["state"] == "PAUSED" else "", "until": until.group(1) if until else "",
                    "reason": _cut(reason, 300)} if r else None,
            "pauses": [p for p in pauses(records, now - 86400) if p[1] or (r and r["state"] == "PAUSED")],
            "lanes": max(1, lanes), "day_usd": day_usd,
            "today": {"start": midnight, "usd": round(spent, 2)}, "lim": limits(state),
            "projects": other_projects(state), "audits": [len(audits), sum(audits)], "missing": missing, "extra": extra}


def data_file(data: Dict[str, Any], now: float) -> str:
    """dashboard-data.js: a first line other projects' pages read, and a call the page answers. v changes with what
    is shown, never with the time alone."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str)
    v = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
    for code in (0x3c, 0x2028, 0x2029):  # "<" and the two line ends JavaScript knows and JSON does not
        text = text.replace(chr(code), "\\" + f"u{code:04x}")
    head = json.dumps({"name": data["name"], "needs": len(data["needs"])})
    return f'// {head}\nkhorosData("{v}",{now:.0f},{text});\n'


def page_html() -> str:
    """The fixed page. Its policy: this machine's files only, and of inline scripts only its own (by its hash), so
    a text that got past the escaping could neither run nor send anything."""
    page = PAGE.read_text(encoding="utf-8")
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
    return page.replace("@@CSP@@", "default-src 'none'; style-src 'unsafe-inline'; img-src file: data:; "
                                   f"script-src 'sha256-{digest}' file:; form-action 'none'; base-uri 'none'")


def _replace(path: Path, text: str) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")  # the engine and a command may write at the same time
    tmp.write_text(text, encoding="utf-8", errors="replace")
    tmp.replace(path)


def write_dashboard(root: Path, records: List[Dict[str, Any]], state: Path, bb, missing: int = 0) -> Path:
    from engine import money_limit, status as run_status
    from flow import live_stalls
    from product import ids, stats as product_stats
    from verifier import load_section

    now = time.time()
    stalled, _ = live_stalls(root, records, load_section(root, "run")["stall_minutes"])
    tasks = bb.list() if bb is not None else []
    run = run_status(bb, state) if bb is not None else None
    cfg = load_section(root, "product")
    needs_doc = str(cfg["needs"] or "").strip()
    try:
        file_needs = ids((root / needs_doc).read_text(encoding="utf-8", errors="replace")) if needs_doc else {}
    except OSError:
        file_needs = {}
    product = product_stats(tasks, file_needs) if any(t["task_type"] == "brief" or t["payload"].get("need")
                                                      for t in tasks) else None
    extra = product_section(tasks, product) + prototype_section(tasks)
    versions = prototype_versions(root, str(cfg["prototype_dir"]))
    if versions:
        extra.append("<h2>Prototype versions</h2><ul>" + "".join(
            f'<li><a href="{esc(v["page"].as_uri())}">{esc(v["name"])}</a> <span class="mid">{esc(v["page"].name)}, '
            f'{time.strftime("%Y-%m-%d", time.localtime(v["modified"]))}</span></li>' for v in versions) + "</ul>")
    try:
        lanes = int(load_section(root, "engine")["lanes"])
    except (KeyError, TypeError, ValueError):
        lanes = 1
    data = page_data(root, records, state, tasks, run, stalled, money_limit(load_section(root, "budget"), "day_usd"),
                     lanes, now, "\n".join(extra), missing)
    state.mkdir(parents=True, exist_ok=True)
    _replace(state / "dashboard-data.js", data_file(data, now))
    path, page = state / "dashboard.html", page_html()
    if not path.is_file() or path.read_text(encoding="utf-8", errors="replace") != page:
        _replace(path, page)
    return path
