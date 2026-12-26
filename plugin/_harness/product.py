"""
Product-lite (RFC v6 §3.1 define phase, §3.7 advisor), stdlib only: the code checks around the two product phases
the run engine runs for a brief (`khoros run --mode product|e2e <brief.md>`).

- define: a read-only worker turns the brief and the project's own documents into a DRAFT batch. validate_batch
  holds it to the board's rules before anything is written: new task ids prefixed with the brief's id, a kind,
  acceptance criteria and a relative scope for every task, dependencies inside the batch or on the board and no
  cycle, a `need:` link that names a known need, at most `product.max_tasks` tasks. Nothing it writes is PENDING:
  only the owner's `khoros spec accept` readies the batch, and each task keeps where its criteria came from.
- advise (opt-in, `product.advisor: on`): at most MAX_ADVICE findings per feature task with enough criteria, each
  with a kind, a confidence and a quote. parse_advice keeps a finding only when its quote is on the line it cites
  (a forged or misremembered source is dropped and counted) and its kind is not switched off by the kill rule
  (killed_kinds: after KILL_AFTER decided findings of a kind, at most KILL_MAX_ACCEPTED accepted). The advisor
  informs; it never blocks.
- Artefacts at configurable paths (`product.needs`, `product.decisions`, `product.personas`), read from the base
  commit, never written: ids() reads Project A's heading format (`## D-1: Assistant scope`, `## N-3: ...`). A task
  that cites a recorded decision is flagged (reopens): the owner sees it before accepting.
"""

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

ADVICE_KINDS = ("missing_need", "ambiguous_criterion", "conflicts_decision", "untested_assumption",
                "scope_vs_budget")
CONFIDENCE = ("high", "medium", "low")
MAX_ADVICE = 3  # findings per advised task (RFC §3.7)
KILL_AFTER, KILL_MAX_ACCEPTED = 15, 3  # a kind is switched off after 15 decided findings with 3 or fewer accepted
MIN_QUOTE = 8  # characters: a quote shorter than this proves nothing about its source
# the P4 decision rule (RFC v6 §5), shown with the judgments recorded so far
DECISION_RULE = {"briefs": 3, "by": "2027-03-19",
                 "rule": "after the next 3 feature briefs the owner says whether define and advice helped "
                         "(`khoros spec judge <brief> helped|not \"...\"`); the kill rule applies per finding kind"}
# ids are ASCII only (re.ASCII: \d would take a fullwidth digit, and `N-１` would be a need of its own)
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+([A-Za-z][A-Za-z0-9]{0,5}-\d{1,4})\b\s*[:.)\-]?\s*(.*)$", re.ASCII)
DOC_ID = re.compile(r"\b([A-Z][A-Z0-9]{0,5}-\d{1,4})\b", re.ASCII)
NEED_ID = re.compile(r"[A-Za-z][A-Za-z0-9]{0,5}-\d{1,4}", re.ASCII)
# what a terminal or an editor acts on instead of showing: C0 and C1 controls, and the invisible and bidirectional
# format characters (a criterion with ESC[1A ESC[2K would print as another one). Refused in worker output, escaped
# at print time (printable).
UNSAFE = "\x00-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff"
CONTROL = re.compile(f"[{UNSAFE}]")
PRINT_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f" + UNSAFE[len("\x00-\x1f"):] + "]")  # newline, tab kept
# the kinds a define phase may write: work with fail->pass evidence, tests and docs. Others (a refactor is T0 and
# needs no failing test; a spike never lands) only when the brief allows them in a line `Kinds: refactor, spike`
DEFINE_KINDS = ("feature", "bugfix", "qa", "spec")
BRIEF_KINDS = re.compile(r"^\s*(?:khoros[- ])?kinds\s*:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
LIMITS = {"title": 200, "criterion": 1000, "criteria": 15, "scope": 30, "hypothesis": 500, "need_text": 500}


def printable(text: Any) -> str:
    """Text for a terminal: every control or format character but newline and tab, escaped (\\x1b, \\u202e)."""
    return PRINT_UNSAFE.sub(lambda m: m.group().encode("unicode_escape").decode("ascii"), str(text))


def control_in(value: Any) -> str:
    """The first control or format character anywhere in a worker's value (strings in lists and dicts too), shown
    escaped; "" when there is none."""
    if isinstance(value, str):
        m = CONTROL.search(value)
        return m.group().encode("unicode_escape").decode("ascii") if m else ""
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    for k in (list(value) if isinstance(value, dict) else []):
        if control_in(k):
            return control_in(k)
    return next((c for c in (control_in(v) for v in items) if c), "")


def define_kinds(brief: str, kinds: Tuple[str, ...]) -> Tuple[str, ...]:
    """The kinds a define phase may write for this brief: DEFINE_KINDS, plus those the brief allows in a line
    `Kinds: refactor, spike` (among the board's kinds)."""
    extra = [k.strip().lower() for m in BRIEF_KINDS.findall(brief or "") for k in m.split(",")]
    return tuple(k for k in kinds if k in DEFINE_KINDS or k in extra)


# paths no real scope names: an entry whose matcher accepts one of them matches (nearly) everything
SCOPE_SAMPLES = ("khoros-probe", ".khoros-probe/w.yml", "khoros-probe/b/c.kt", "khoros-probe.py")


def norm_scope(entry: str) -> str:
    """A scope entry as the matcher sees it: repeated `/` collapsed, `.` segments and a leading `/` dropped
    (`.//**` and `././/**` are `**`). A `..` segment stays, for _scope_problem to refuse."""
    parts = [p for p in entry.strip().replace("\\", "/").split("/") if p not in ("", ".")]
    return "/".join(parts) + ("/" if entry.strip().endswith("/") and parts else "")


def broad_scope(entry: str) -> bool:
    """A scope entry that matches everything, or every file of a kind anywhere (`**`, `*`, `.`, `*.kt`), however
    it is spelled: normalised first, and refused too when its matcher accepts any of a sample of paths at the
    repository's root and below (SCOPE_SAMPLES)."""
    from risk import matcher

    e = norm_scope(entry)
    if e in ("", "/") or e[0] in "*?[":
        return True
    match = matcher([e])
    return any(match(p) for p in SCOPE_SAMPLES)


def ids(text: Optional[str]) -> Dict[str, str]:
    """{id: heading text} of a decisions or needs document: headings like `## D-1: Assistant scope`. The first
    heading of an id wins (`## D-7 amendment` names D-7 again)."""
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        m = HEADING.match(line)
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2).strip()[:200]
    return out


def _norm(s: str) -> str:
    return " ".join(str(s).split())


def quote_ok(line_text: Optional[str], quote: str) -> bool:
    """Is the quote on the cited line, word for word (whitespace aside)? A quote of under MIN_QUOTE characters
    proves nothing."""
    q = _norm(quote).strip("\"'“”‘’ ")
    return line_text is not None and len(q) >= MIN_QUOTE and q in _norm(line_text)


def advice_counts(tasks: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """{kind: {decided, accepted, open}} over every finding on the board."""
    out = {k: {"decided": 0, "accepted": 0, "open": 0} for k in ADVICE_KINDS}
    for t in tasks:
        for a in t["payload"].get("advice") or []:
            c = out.setdefault(a.get("kind") or "?", {"decided": 0, "accepted": 0, "open": 0})
            if a.get("status") in ("accepted", "dismissed"):
                c["decided"] += 1
                c["accepted"] += a["status"] == "accepted"
            else:
                c["open"] += 1
    return out


def killed_kinds(tasks: List[Dict[str, Any]]) -> List[str]:
    """The kill rule (RFC §3.7): a kind with KILL_AFTER or more decided findings of which KILL_MAX_ACCEPTED or fewer
    were accepted is switched off, for good (its findings are not asked for, and dropped when given)."""
    return sorted(k for k, c in advice_counts(tasks).items()
                  if c["decided"] >= KILL_AFTER and c["accepted"] <= KILL_MAX_ACCEPTED)


def reopens(task: Dict[str, Any], decisions: Dict[str, str]) -> List[str]:
    """The recorded decisions a task cites (its `decisions` list, or a D-n id in its title, criteria or
    hypothesis) that exist in the decisions document: the owner is shown them before accepting the task."""
    cited = [str(d).strip() for d in task.get("decisions") or []]
    text = " ".join([str(task.get("title") or ""), str(task.get("hypothesis") or ""),
                     *[str(c) for c in task.get("criteria") or task.get("acceptance_criteria") or []]])
    cited += DOC_ID.findall(text)
    return sorted({d for d in cited if d in decisions}, key=lambda d: (len(d), d))


def _strs(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        return None
    return [x.strip() for x in value if x.strip()]


def _scope_problem(entry: str) -> str:
    if entry.startswith("/") or entry.startswith("~") or ".." in entry.replace("\\", "/").split("/"):
        return f"scope {entry!r} is not a relative path inside the repository"
    if broad_scope(entry):
        return f"scope {entry!r} matches everything (or a kind of file anywhere): name the paths the task changes"
    return ""


def validate_batch(raw: Any, brief: str, board: Dict[str, Dict[str, Any]], known_needs: Dict[str, str],
                   decisions: Dict[str, str], max_tasks: int, kinds: Tuple[str, ...]
                   ) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]], List[str], str]:
    """The define phase's result -> (needs, tasks, notes, problem). board: {task id: task} as it is now;
    known_needs: the needs document's and accepted briefs' needs; kinds: the kinds a DRAFT may have. A problem
    refuses the whole batch (the board never holds half of one); notes are warnings the owner sees (a feature
    without a need, a decision id that is not in the decisions document)."""
    if not isinstance(raw, dict):
        return [], [], [], "the result is not a JSON object"
    raw_needs = raw.get("needs") if raw.get("needs") is not None else []
    raw_tasks = raw.get("tasks")
    if not isinstance(raw_needs, list) or not isinstance(raw_tasks, list):
        return [], [], [], 'the result needs a "tasks" list (and "needs", a list, possibly empty)'
    notes: List[str] = []
    needs: List[Dict[str, str]] = []
    for i, n in enumerate(raw_needs, 1):
        if not isinstance(n, dict):
            return [], [], [], f"need {i} is not an object"
        if control_in(n):
            return [], [], [], f"need {i} has a control or format character ({control_in(n)})"
        nid, text = str(n.get("id") or "").strip(), _norm(n.get("text") or "")
        if not NEED_ID.fullmatch(nid):
            return [], [], [], f"need {i}: id {nid!r} is not like N-1"
        if nid in known_needs or any(x["id"] == nid for x in needs):
            return [], [], [], f"need {nid} exists already: link to it, or give the new need a new id"
        if not text:
            return [], [], [], f"need {nid} has no text"
        needs.append({"id": nid, "text": text[:LIMITS["need_text"]], "quote": _norm(n.get("quote") or "")[:500]})
    if not raw_tasks:
        return [], [], [], "the batch has no tasks"
    if len(raw_tasks) > max_tasks:
        return [], [], [], f"the batch has {len(raw_tasks)} tasks, more than product.max_tasks ({max_tasks})"
    from board import valid_id

    all_needs = {**known_needs, **{n["id"]: n["text"] for n in needs}}
    tasks: List[Dict[str, Any]] = []
    for i, t in enumerate(raw_tasks, 1):
        if not isinstance(t, dict):
            return [], [], [], f"task {i} is not an object"
        if control_in(t):
            return [], [], [], f"task {i} has a control or format character ({control_in(t)})"
        tid = str(t.get("id") or "").strip()
        where = f"task {tid or i}"
        if not tid.startswith(brief + "-") or not valid_id(tid):
            return [], [], [], f"{where}: the id must start with {brief}- (letters, digits, '.', '_', '-'; at most 64)"
        if tid in board or any(x["id"] == tid for x in tasks):
            return [], [], [], f"{where}: the id exists already"
        title = _norm(t.get("title") or "")
        if not title:
            return [], [], [], f"{where} has no title"
        kind = str(t.get("kind") or "").strip()
        if kind not in kinds:
            return [], [], [], f"{where}: kind {kind or '(none)'} is not one of {', '.join(kinds)} (a brief allows " \
                               f"more with a line `Kinds: refactor, spike`)"
        criteria, scope = _strs(t.get("criteria")), _strs(t.get("scope"))
        deps = _strs(t.get("depends_on") if t.get("depends_on") is not None else [])
        if not criteria:
            return [], [], [], f"{where} has no acceptance criteria (a list of strings)"
        if not scope:
            return [], [], [], f"{where} has no scope (a list of paths or globs)"
        if deps is None:
            return [], [], [], f"{where}: depends_on is not a list of task ids"
        if len(criteria) > LIMITS["criteria"] or len(scope) > LIMITS["scope"]:
            return [], [], [], f"{where}: at most {LIMITS['criteria']} criteria and {LIMITS['scope']} scope entries"
        for entry in scope:
            problem = _scope_problem(entry)
            if problem:
                return [], [], [], f"{where}: {problem}"
        need = str(t.get("need") or "").strip()
        if need and need not in all_needs:
            return [], [], [], f"{where}: need {need} is neither in the needs document, an accepted brief nor " \
                               f"this batch's needs"
        if kind == "feature" and not need:
            notes.append(f"{tid}: a feature without a need: link")
        cited = _strs(t.get("decisions") if t.get("decisions") is not None else [])
        if cited is None or not all(DOC_ID.fullmatch(d) for d in cited):
            return [], [], [], f"{where}: decisions must be a list of decision ids like D-1"
        unknown = [d for d in cited if d not in decisions]
        if unknown:
            notes.append(f"{tid}: decision id(s) not in the decisions document, ignored: {', '.join(unknown[:5])}")
        from prototype import KINDS as PROTOTYPES

        asked = str(t.get("prototype") or "").strip().lower()
        if asked not in ("", "none", *PROTOTYPES):
            return [], [], [], f"{where}: prototype {asked!r} is not one of {', '.join(PROTOTYPES)}"
        task = {"id": tid, "title": title[:LIMITS["title"]], "kind": kind, "prototype": asked if asked != "none" else "",
                "criteria": [_norm(c)[:LIMITS["criterion"]] for c in criteria], "scope": [norm_scope(e) for e in scope], "depends_on": deps,
                "need": need, "hypothesis": _norm(t.get("hypothesis") or "")[:LIMITS["hypothesis"]],
                "decisions": [d for d in cited if d in decisions]}
        task["reopens"] = reopens(task, decisions)
        tasks.append(task)
    batch = {t["id"] for t in tasks}
    for t in tasks:
        for d in t["depends_on"]:
            if d == t["id"]:
                return [], [], [], f"task {t['id']} depends on itself"
            if d not in batch and d not in board:
                return [], [], [], f"task {t['id']} depends on {d}, which is neither in the batch nor on the board"
            if d in board and board[d]["status"] == "DROPPED":
                return [], [], [], f"task {t['id']} depends on {d}, which is DROPPED"
    cycle = _cycle({t["id"]: [d for d in t["depends_on"] if d in batch] for t in tasks})
    if cycle:
        return [], [], [], f"the batch has a dependency cycle: {' -> '.join(cycle)}"
    return needs, tasks, notes, ""


def _cycle(graph: Dict[str, List[str]]) -> List[str]:
    """A dependency cycle in graph ({node: deps}) as a path, or []."""
    state: Dict[str, int] = {}

    def visit(node: str, path: List[str]) -> List[str]:
        state[node] = 1
        for d in graph.get(node, []):
            if state.get(d) == 1:
                return [*path[path.index(d):], d] if d in path else [node, d]
            if not state.get(d):
                found = visit(d, [*path, d])
                if found:
                    return found
        state[node] = 2
        return []

    for n in sorted(graph):
        if not state.get(n):
            found = visit(n, [n])
            if found:
                return found
    return []


def layers(tasks: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """A batch as dependency layers: layer 0 depends on nothing in the batch, layer n on layers below it (the
    dashboard's graph, as a list)."""
    by_id = {t["id"]: t for t in tasks}
    depth: Dict[str, int] = {}

    def d(tid: str, seen: frozenset) -> int:
        if tid in depth:
            return depth[tid]
        inner = [x for x in by_id[tid]["depends_on"] if x in by_id and x not in seen]
        depth[tid] = 1 + max((d(x, seen | {tid}) for x in inner), default=-1)
        return depth[tid]

    for tid in by_id:
        d(tid, frozenset())
    out: List[List[Dict[str, Any]]] = [[] for _ in range(max(depth.values(), default=-1) + 1)]
    for tid in by_id:
        out[depth[tid]].append(by_id[tid])
    return out


def parse_advice(raw: Any, advised: List[str], line_of: Callable[[str, int], Optional[str]], killed: List[str]
                 ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int], str]:
    """The advise phase's result -> ({task id: findings}, {why dropped: count}, problem). A finding is kept only
    for an advised task, with a live kind, a claim, and a quote that is on the line it cites (line_of(source, line)
    -> the line's text at the base commit, or None); at most MAX_ADVICE per task, in the order given."""
    if not isinstance(raw, dict) or not isinstance(raw.get("advice"), list):
        return {}, {}, 'no "advice" list (an empty list is a valid result)'
    out: Dict[str, List[Dict[str, Any]]] = {}
    dropped: Dict[str, int] = {}

    def drop(why: str) -> None:
        dropped[why] = dropped.get(why, 0) + 1

    for f in raw["advice"]:
        if not isinstance(f, dict):
            drop("not an object")
            continue
        tid, kind = str(f.get("task") or "").strip(), str(f.get("kind") or "").strip()
        if control_in(f):
            drop("control or format character")
            continue
        claim = _norm(f.get("claim") or "")
        confidence = str(f.get("confidence") or "").strip().lower()
        source, quote = str(f.get("source") or "").strip(), str(f.get("quote") or "")
        try:
            line = int(f.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        if tid not in advised:
            drop("not an advised task")
        elif kind not in ADVICE_KINDS:
            drop("unknown kind")
        elif kind in killed:
            drop("killed kind")
        elif not claim:
            drop("no claim")
        elif not quote_ok(line_of(source, line) if line > 0 else None, quote):
            drop("quote not on the cited line")
        elif len(out.get(tid, [])) >= MAX_ADVICE:
            drop(f"over {MAX_ADVICE} for a task")
        else:
            out.setdefault(tid, []).append({
                "kind": kind, "confidence": confidence if confidence in CONFIDENCE else "low", "claim": claim[:1000],
                "source": source[:300], "line": line, "quote": _norm(quote)[:500]})
    return out, dropped, ""


def stats(tasks: List[Dict[str, Any]], file_needs: Dict[str, str]) -> Dict[str, Any]:
    """What the P4 decision reads: the linked share of feature tasks, needs without tasks, advice acceptance per
    kind and the kill rule, the owner's judgments of briefs, and the cumulative changed lines per need."""
    from risk import LARGE, SMALL, task_group

    live = [t for t in tasks if t["task_type"] != "brief" and t["status"] != "DROPPED"]
    features = [t for t in live if t["task_type"] == "feature"]
    linked = [t for t in features if t["payload"].get("need")]
    briefs = [t for t in tasks if t["task_type"] == "brief"]
    needs = dict(file_needs)
    for b in briefs:
        if b["status"] == "LANDED":
            needs.update({n["id"]: n["text"] for n in (b["payload"].get("spec") or {}).get("needs") or []})
    used = {t["payload"].get("need") for t in live}
    counts = advice_counts(tasks)
    killed = killed_kinds(tasks)
    groups: Dict[str, Dict[str, Any]] = {}
    for t in live:
        g = task_group(t)
        if g and t["status"] == "LANDED":
            x = groups.setdefault(g, {"tasks": [], "changed_lines": 0})
            x["tasks"].append(t["id"])
            x["changed_lines"] += int(t["payload"].get("changed_lines") or 0)
    for x in groups.values():
        n = x["changed_lines"]
        x["floor"] = "T2" if n > LARGE else ("T1" if n >= SMALL else "T0")
    judged = [{"brief": b["id"], **b["payload"]["judgment"]} for b in briefs if b["payload"].get("judgment")]
    return {
        "features": len(features), "linked": len(linked),
        "linked_share": round(len(linked) / len(features), 3) if features else None,
        "needs": len(needs), "needs_without_tasks": sorted(n for n in needs if n not in used),
        "advice": {k: {**c, "rate": round(c["accepted"] / c["decided"], 3) if c["decided"] else None,
                       "killed": k in killed} for k, c in counts.items()},
        "briefs": len(briefs), "judgments": judged, "decision_rule": DECISION_RULE,
        "cumulative": dict(sorted(groups.items())),
    }


def format_stats(s: Dict[str, Any]) -> str:
    adv = ", ".join(f"{k} {c['accepted']}/{c['decided']}" + (" KILLED" if c["killed"] else "")
                    + (f" ({c['open']} open)" if c["open"] else "")
                    for k, c in s["advice"].items() if c["decided"] or c["open"])
    lines = [f"Product (RFC v6 P4): {s['briefs']} brief(s); feature tasks linked to a need "
             f"{s['linked']}/{s['features']}; needs without tasks: {', '.join(s['needs_without_tasks'][:10]) or '-'}",
             f"  advice accepted/decided per kind: {adv or '-'} (a kind is killed after {KILL_AFTER} decided with "
             f"<= {KILL_MAX_ACCEPTED} accepted)",
             f"  judgments: {len(s['judgments'])} of {DECISION_RULE['briefs']} briefs (decision by "
             f"{DECISION_RULE['by']}): " + ("; ".join(f"{j['brief']} {j['verdict']}" for j in s["judgments"]) or "-")]
    big = [f"{g} {x['changed_lines']} lines ({x['floor']} floor)" for g, x in s["cumulative"].items()
           if x["floor"] != "T0"]
    if big:
        lines.append("  cumulative tier per need: " + "; ".join(big[:8]))
    return "\n".join(lines)
