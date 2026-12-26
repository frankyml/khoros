"""
Khoros flow metrics and stall detection (stdlib only), computed from the ledger (ledger.py) as of any moment, so
the same code answers "now" (`khoros stats`, the dashboard, SessionStart) and "then" (`khoros ledger replay`).

Definitions (RFC v6 §3.9), stated here because the numbers are only as good as them:
- A task's work starts at its claim; a release puts it back in the queue, so the next claim starts it again.
- It is done at its first landing (v6: LANDED; Khoros 5 history: its first landing on the integration branch, or
  its approval when it never landed).
- Cycle time = done - start. Percentiles are nearest-rank over the done tasks in the window.
- Review wait = the time the task spent SUBMITTED (submit to landing; Khoros 5: to approval or rejection; every
  spell counted). The review queue = SUBMITTED tasks not landed.
- First-pass yield = done tasks with no rejection, no resubmit and no failed landing, over all done tasks.
- Escaped defect = for a task whose landing is in effect, or that `khoros revert` reverted: a defect the owner
  recorded (`khoros defect`, an audit with the verdict defect), at any time; a revert of the task's commits
  (by hand or `khoros revert`); or a commit whose subject starts with fix/bugfix/hotfix that changes lines the
  task wrote (git blame at its parent); reverts and fixes within 14 days after the task was done and not part of
  the task itself. A fix that belongs to another task created before this one was done is not counted: it was
  planned against older code and only met this task's lines on the way. Not defects: the revert khoros made when
  a Khoros 5 reviewer rejected a landed task (task.unlanded: review working), and a dependent reverted only
  because `khoros revert --with-dependents` took it along.
- A rejection, a revert, or khoros reverting a landing, undoes "done": a later landing is its done time (the
  rework also costs it first-pass yield).
- Owner interventions = approvals by a person (Khoros 5), rejections, owner confirmations of held landings,
  reverts, drops, restores, ready and edits of a task.
- Audits: each landing draws whether it is audited (risk.audit_rate); an audit is due until `khoros audit`, and
  overdue 7 days after the landing.
- A CLAIMED task is STALLED when its worker shows no activity for `run.stall_minutes` (default 15). Activity: the
  task's own ledger events, and the Claude Code transcripts that belong to it: a subagent or session whose working
  directory or first prompts name the task, any entry recorded on the task's branch, and a session's entries after
  it ran `khoros claim <task>`. Now (SessionStart, stats, dashboard) reads each file's head, its last 64 KB and
  its modification time; a replay reads every entry.
"""

import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ledger import order  # time, then the board's sequence

DAY = 86400.0
DEFECT_WINDOW = 14 * DAY
FIX_SUBJECT = re.compile(r"^(fix|bugfix|hotfix)\b|^revert\b", re.IGNORECASE)
OPEN = ("CLAIMED", "SUBMITTED")
INTERVENTIONS = ("task.approved", "task.rejected", "task.dropped", "task.restored", "task.edited", "task.ready",
                 "task.owner_confirmed", "task.reverted")
AUDIT_OVERDUE = 7 * 86400.0
AUTO_APPROVER = "khoros auto-approve"
TS_RE = re.compile(r'"timestamp"\s*:\s*"([^"]+)"')
BRANCH_RE = re.compile(r'"gitBranch"\s*:\s*"([^"]*)"')
CLAIM_RE = re.compile(r"khoros\s+(?:task\s+)?claim\s+([A-Za-z0-9_.-]+)")


def percentile(values: List[float], p: float) -> Optional[float]:
    """Nearest rank: the smallest value with at least p% of the values at or below it."""
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(p / 100.0 * len(s)) - 1)]


def hours(seconds: Optional[float]) -> Optional[float]:
    return None if seconds is None else round(seconds / 3600.0, 2)


# --------------------------------------------------------------------------- task timelines

def timelines(records: Iterable[Dict[str, Any]], as_of: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """Each task's state as of `as_of` (default: everything), replayed from its ledger records."""
    out: Dict[str, Dict[str, Any]] = {}
    records = list(records)
    # the board's landing is the record; a git merge counts only for a task the board never saw land (its
    # commit time precedes the verification that decided the landing)
    board_landed = {r.get("task_id") for r in records if r["kind"] == "task.landed"}
    for r in sorted(records, key=order):
        if as_of is not None and r["t"] > as_of:
            break
        tid, kind, t = r.get("task_id"), r["kind"], r["t"]
        if not tid or not (kind.startswith("task.") or kind in ("git.landed", "git.reverted")):
            continue
        if kind == "git.landed" and tid in board_landed:
            continue
        x = out.setdefault(tid, {
            "id": tid, "status": "PENDING", "created": t, "start": None, "first_claim": None, "claims": 0,
            "done": None, "cycle": None, "landed": None, "approved": None, "review_since": None,
            "review_spells": [], "rejected": 0, "resubmits": 0, "land_failed": 0, "released": 0, "reverted": [],
            "dropped": None, "interventions": [], "owner_reverts": set(), "last_event": t, "events": 0,
            "last_verification": None,
            "land_failure": None, "claimed_commit": None, "approved_commit": None, "landings": [],
            "last_done": None, "khoros_reverts": [], "collateral_reverts": set(), "owner_defects": [],
            "owner_wait": None, "audit_due": None, "held": False, "audit": None, "kind": None})
        x["last_event"], x["events"] = t, x["events"] + 1
        attrs = r.get("attrs") or {}
        if kind in INTERVENTIONS and not (kind == "task.approved" and r.get("actor") == AUTO_APPROVER) \
                and not (kind == "task.reverted" and attrs.get("collateral_of")):
            x["interventions"].append(t)
        if kind == "task.created":
            x["created"] = min(x["created"], t)
            x["kind"] = attrs.get("type") or x["kind"]  # a brief is no work item (RFC v6 §3.1): kept out of flow
            x["status"] = attrs.get("status") or x["status"]  # v7: DRAFT or PENDING
        elif kind == "task.claimed":
            if x["status"] == "PENDING" or x["start"] is None:
                x["start"] = t
            x["first_claim"] = x["first_claim"] or t
            x["claims"] += 1
            x["status"] = "CLAIMED"
            x["claimed_commit"] = attrs.get("commit") or x["claimed_commit"]
        elif kind == "task.released":
            x["status"], x["start"] = "PENDING", None
            x["released"] += 1
        elif kind in ("task.submitted", "task.resubmitted"):
            if kind == "task.resubmitted":
                x["resubmits"] += 1
            if x["status"] != "SUBMITTED":
                x["review_since"] = t
            x["status"] = "SUBMITTED"
            x["owner_wait"] = None
            if attrs.get("verification"):
                x["last_verification"] = attrs["verification"]
        elif kind == "task.rejected":  # back to work: an earlier landing or approval no longer counts as done
            _close_review(x, t)
            x["status"] = "CLAIMED"
            x["rejected"] += 1
            _undone(x)
        elif kind == "task.approved":
            _close_review(x, t)
            x["status"] = "LANDED"
            x["approved"] = x["approved"] or t
            x["approved_commit"] = attrs.get("verified_commit") or x["approved_commit"]
            _done(x, t)
        elif kind in ("task.landed", "git.landed"):
            x["landed"] = x["landed"] or t
            if attrs.get("merge") and attrs["merge"] not in [l.get("merge") for l in x["landings"]]:
                x["landings"].append({k: attrs.get(k) for k in ("commit", "merge", "onto", "branch")})
            x["land_failure"] = x["owner_wait"] = None
            if attrs.get("done"):  # v6: landing is done; a Khoros 5 landing waited for approval
                _close_review(x, t)
                x["status"] = "LANDED"
            if attrs.get("audit"):
                x["audit_due"], x["audit"] = t, "due"
            _done(x, t)
        elif kind == "task.waits_for_owner":
            x["owner_wait"] = {"at": t, "reasons": attrs.get("reasons") or []}
            x["held"] = True
        elif kind == "task.audited":
            x["audit_due"] = None
            x["audit"] = attrs.get("verdict")
            if attrs.get("verdict") == "defect":
                x["owner_defects"].append(("audit", r.get("id") or "", t))
        elif kind == "task.defect":
            x["owner_defects"].append(("owner", r.get("id") or "", t))
        elif kind == "task.reverted":  # `khoros revert`: the landing is undone, the task REVERTED
            _close_review(x, t)
            shas = sorted(v for v in (attrs.get("reverted") or {}).values() if v)
            if attrs.get("collateral_of"):
                x["collateral_reverts"].update(shas)
            else:
                x["khoros_reverts"] += [(sha, t) for sha in shas]
            x["status"] = "REVERTED"
            x["audit_due"] = None  # nothing of it is left to audit
            _undone(x)
        elif kind == "task.migrated":  # `khoros migrate` mapped a Khoros 5 state to v7
            x["status"] = attrs.get("to") or x["status"]
            if x["status"] == "LANDED":
                _close_review(x, t)
                _done(x, t)
            elif x["status"] in ("PENDING", "DRAFT"):
                x["start"] = None
            elif x["status"] == "REVERTED":
                _undone(x)
        elif kind == "task.land_failed":
            x["land_failed"] += 1
            x["land_failure"] = {"at": t, "reason": attrs.get("reason")}
        elif kind == "task.unlanded":  # khoros reverted the landing before approval (the owner's rejection)
            x["owner_reverts"].update(v for v in (attrs.get("reverted") or {}).values() if v)
            _undone(x)
        elif kind == "git.reverted":
            x["reverted"].append(t)
        elif kind == "task.dropped":
            x["status"], x["dropped"] = "DROPPED", t
        elif kind == "task.restored":
            x["status"], x["dropped"] = attrs.get("status") or "PENDING", None
        elif kind == "task.ready":
            x["status"] = "PENDING"
        elif kind in ("task.blocked", "task.parked"):  # waits for the owner: not work in progress, not stalled
            x["status"], x["start"] = ("BLOCKED" if kind == "task.blocked" else "PARKED"), None
        elif kind == "task.answered":
            x["status"] = attrs.get("status") or "PENDING"
        elif kind == "task.unparked":
            x["status"] = "PENDING"
        elif kind == "task.spec_accepted":  # a brief: its batch is accepted, nothing lands
            x["status"] = "LANDED"
    end = time.time() if as_of is None else as_of
    for x in out.values():
        open_spell = end - x["review_since"] if x["status"] == "SUBMITTED" and x["review_since"] else 0.0
        x["review_wait"] = sum(b - a for a, b in x["review_spells"]) + open_spell
        x["waiting"] = open_spell
        x["first_pass"] = x["done"] is not None and not (x["rejected"] or x["resubmits"] or x["land_failed"])
        x["wip"] = x["status"] == "CLAIMED" or (x["status"] == "SUBMITTED" and x["done"] is None)
        x["age"] = end - (x["start"] or x["first_claim"] or x["created"]) if x["wip"] else None
    return out


def _close_review(x: Dict[str, Any], t: float) -> None:
    if x["status"] == "SUBMITTED" and x["review_since"] is not None:
        x["review_spells"].append((x["review_since"], t))
    x["review_since"] = None


def _undone(x: Dict[str, Any]) -> None:
    x["done"] = x["cycle"] = x["landed"] = None
    x["approved"] = None


def _done(x: Dict[str, Any], t: float) -> None:
    if x["done"] is None:
        x["done"] = x["last_done"] = t
        start = x["start"] or x["first_claim"]
        x["cycle"] = t - start if start is not None else None


# --------------------------------------------------------------------------- metrics

def review_queue(records: List[Dict[str, Any]], since: float, until: float) -> Dict[str, Any]:
    """The review queue (SUBMITTED, not landed) over [since, until]: its size after every event, and the peak.
    A Khoros 5 landing on the integration branch stayed in review until approval."""
    state: Dict[str, str] = {}
    peak = {"size": 0, "at": None, "tasks": []}
    for r in sorted(records, key=order):
        if r["t"] > until:
            break
        tid, kind = r.get("task_id"), r["kind"]
        if not tid:
            continue
        before = state.get(tid)
        attrs = r.get("attrs") or {}
        if kind in ("task.submitted", "task.resubmitted"):
            state[tid] = "SUBMITTED"
        elif kind in ("task.rejected", "task.claimed"):
            state[tid] = "CLAIMED"
        elif kind == "task.approved" or (kind == "task.landed" and attrs.get("done")):
            state[tid] = "LANDED"
        elif kind in ("task.reverted", "task.migrated"):
            state[tid] = attrs.get("to") or "REVERTED"
        elif kind in ("task.released", "task.restored", "task.created"):
            state[tid] = state.get(tid, "PENDING") if kind == "task.created" else "PENDING"
        elif kind == "task.dropped":
            state[tid] = "DROPPED"
        if r["t"] >= since and before != state.get(tid):
            queue = sorted(k for k, v in state.items() if v == "SUBMITTED")
            if len(queue) > peak["size"]:
                peak = {"size": len(queue), "at": r["t"], "tasks": queue}
    return peak


def compute(records: List[Dict[str, Any]], as_of: Optional[float] = None, days: Optional[int] = None,
            root: Optional[Path] = None, branches: Optional[List[str]] = None,
            cache_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Every flow metric as of `as_of` over the last `days` (None: all history). With root and branches,
    escaped defects are read from git (blame results cached in cache_dir)."""
    now = time.time() if as_of is None else as_of
    since = now - days * DAY if days else 0.0
    # briefs are no work items: their define phase is not cycle time, throughput, WIP or a drop
    tl = {k: x for k, x in timelines(records, now).items() if x["kind"] != "brief"}
    done = [x for x in tl.values() if x["done"] is not None and x["done"] >= since]
    cycles = [x["cycle"] for x in done if x["cycle"] is not None]
    p = {k: percentile(cycles, q) for k, q in (("p50", 50), ("p85", 85), ("p95", 95))}
    weeks: Dict[str, int] = {}
    for x in done:
        week = time.strftime("%G-W%V", time.localtime(x["done"]))
        weeks[week] = weeks.get(week, 0) + 1
    wip = sorted((x for x in tl.values() if x["wip"]), key=lambda x: -(x["age"] or 0))
    queue = sorted((x for x in tl.values() if x["status"] == "SUBMITTED"), key=lambda x: -x["waiting"])
    drops = [x for x in tl.values() if x["dropped"] is not None and x["dropped"] >= since]
    defects = escaped_defects(root, tl, records, branches or [], now, cache_dir) if root else None
    fpy_n = sum(1 for x in done if x["first_pass"])
    interventions = sum(1 for x in tl.values() for t in x["interventions"] if t >= since)
    touched = [x for x in tl.values() if x["last_event"] >= since and x["claims"]]
    held = sum(1 for x in done if x["held"])
    audited = [x for x in done if x["audit"] in ("ok", "defect")]
    return {
        "as_of": now, "days": days,
        "cycle_time_h": {k: hours(v) for k, v in p.items()}, "done": len(done),
        "throughput_weekly": dict(sorted(weeks.items())),
        "wip": [{"id": x["id"], "status": x["status"], "age_h": hours(x["age"]),
                 "over_p85": p["p85"] is not None and (x["age"] or 0) > p["p85"]} for x in wip],
        "review_queue": {"size": len(queue), "longest_wait_h": hours(queue[0]["waiting"]) if queue else None,
                         "tasks": [{"id": x["id"], "waiting_h": hours(x["waiting"])} for x in queue],
                         "peak": _peak(review_queue(records, since, now))},
        "first_pass_yield": {"first_pass": fpy_n, "done": len(done),
                             "rate": round(fpy_n / len(done), 3) if done else None},
        "escaped_defects": defects,
        "drops": {"count": len(drops), "tasks": sorted(x["id"] for x in drops)},
        "owner_floor": {"held": held, "done": len(done), "rate": round(held / len(done), 3) if done else None},
        "audits": {"due": sorted(x["id"] for x in tl.values() if x["audit_due"] is not None),
                   "overdue": sorted(x["id"] for x in tl.values()
                                     if x["audit_due"] is not None and now - x["audit_due"] > AUDIT_OVERDUE),
                   "audited": len(audited), "defects": sum(1 for x in audited if x["audit"] == "defect")},
        "owner_interventions": {"count": interventions, "tasks": len(touched),
                                "per_task": round(interventions / len(touched), 2) if touched else None},
        "cost": cost(records, done, since, now),
        "quality": quality(records, done),
        "tasks": {x["id"]: _task_row(x) for x in tl.values()},
    }


RECALIBRATE_AFTER = 10  # landed tasks with a worker cost before the ledger proposes a new budget.unit_tokens


def quality(records: List[Dict[str, Any]], done: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Tiers and review (RFC v6 §3.2, §3.6, §5 P2b), over the done tasks: the tier mix and the T0 share (drift),
    output tokens per landed task by tier and, after RECALIBRATE_AFTER of them, a proposed budget.unit_tokens
    (median of tokens / the tier's units; only the owner changes the value); review findings raised, acted on
    (resolved or upheld), adjudicated and overturned (the overturn rate is a gate-health metric); the owner's
    labels per check (blocking review, shadow reviews), with the share labelled true (a shadow check is adopted
    at >= 70%); and per T2 task with labels, true findings of the one blocking review against the union of all
    three (the 1 vs 3 comparison, findings at the same file within 3 lines counted once)."""
    from risk import TIERS, higher

    ids = {x["id"] for x in done}
    tier: Dict[str, str] = {}
    for r in records:
        if r.get("task_id") in ids and r["kind"] in ("gate.tier", "task.tiered"):
            t = (r.get("attrs") or {}).get("tier")
            if t in TIERS:
                tier[r["task_id"]] = higher(tier.get(r["task_id"], t), t)
    mix = {k: sum(1 for v in tier.values() if v == k) for k in TIERS}
    spent: Dict[str, int] = {}
    for r in records:
        a = r.get("attrs") or {}
        if r["kind"] == "engine.attempt" and r.get("task_id") in ids and a.get("role") != "shadow":
            spent[r["task_id"]] = spent.get(r["task_id"], 0) + int(a.get("output_tokens") or 0)
    by_tier = {k: [spent[t] for t, v in tier.items() if v == k and t in spent] for k in TIERS}
    per_unit = sorted(spent[t] / TIERS[v][0] for t, v in tier.items() if t in spent)
    findings = [r for r in records if r["kind"] == "review.finding" and r.get("task_id") in ids]
    verdicts = {(r["task_id"], (r.get("attrs") or {}).get("finding")): r.get("attrs") or {}
                for r in records if r["kind"] == "review.verdict" and r.get("task_id") in ids}
    labels: Dict[Tuple[str, int, str], bool] = {}
    for r in records:
        a = r.get("attrs") or {}
        if r["kind"] == "review.label":
            labels[(r.get("task_id") or "", int(a.get("shadow") or 0), str(a.get("finding")))] = bool(a.get("label"))
    blocking = [f for f in findings if not (f.get("attrs") or {}).get("shadow")]
    extra = [v for v in verdicts.values() if re.match(r"S\d+-", str(v.get("finding")))]  # answered, from the T2 reviews
    judged = [v for v in verdicts.values() if v.get("by") == "adjudicator"]
    overturned = sum(1 for v in judged if v.get("verdict") == "overturned")

    def share(keys):
        got = [labels[k] for k in keys if k in labels]
        return {"labelled": len(got), "true": sum(got), "share": round(sum(got) / len(got), 3) if got else None}

    def key(f):
        a = f.get("attrs") or {}
        return (f["task_id"], int(a.get("review") or 0) if a.get("shadow") else 0, str(a.get("id")))

    shadow = [f for f in findings if (f.get("attrs") or {}).get("shadow")]
    paired = {"tasks": 0, "true_single": 0, "true_union": 0}
    for tid in sorted({f["task_id"] for f in shadow}):
        mine = [f for f in findings if f["task_id"] == tid and key(f) in labels]
        if not mine:
            continue
        paired["tasks"] += 1
        true = [f for f in mine if labels[key(f)]]
        paired["true_single"] += sum(1 for f in true if key(f)[1] == 0)
        places: List[Tuple[str, int]] = []
        for f in sorted(true, key=lambda f: key(f)[1]):
            a = f.get("attrs") or {}
            where = (str(a.get("file")), int(a.get("line") or 0))
            if not any(w[0] == where[0] and abs(w[1] - where[1]) <= 3 for w in places):
                places.append(where)
        paired["true_union"] += len(places)
    return {
        "tiers": {"mix": mix, "t0_share": round(mix["T0"] / len(tier), 3) if tier else None,
                  "tokens_per_landed": {k: (round(sum(v) / len(v)) if v else None) for k, v in by_tier.items()},
                  "proposed_unit_tokens": round(percentile(per_unit, 50)) if len(per_unit) >= RECALIBRATE_AFTER
                  else None, "landed_with_cost": len(per_unit)},
        "review": {"raised": len(blocking) + len(extra), "high": sum(
                       1 for a in [*((f.get("attrs") or {}) for f in blocking), *extra] if a.get("severity") == "high"),
                   "acted_on": sum(1 for v in verdicts.values() if v.get("verdict") in ("resolved", "upheld")),
                   "adjudicated": len(judged), "overturned": overturned,
                   "overturn_rate": round(overturned / len(judged), 3) if judged else None,
                   "labels": {"review": share([key(f) for f in blocking]), "shadow": share([key(f) for f in shadow])},
                   "paired": paired},
    }


def cost(records: List[Dict[str, Any]], done: List[Dict[str, Any]], since: float, now: float) -> Dict[str, Any]:
    """What the run engine's workers cost (`engine.attempt` lines: usage from their stream): output tokens and
    dollars in the window, and per landed task (every attempt of the tasks done in the window, whenever made)."""
    from ledger import epoch

    attempts = [r for r in records if r.get("kind") == "engine.attempt"]
    window = [r for r in attempts if since <= (epoch(r.get("ts") or "") or 0) <= now]
    per_task: Dict[str, int] = {}
    for r in attempts:
        per_task[r.get("task_id") or ""] = per_task.get(r.get("task_id") or "", 0) + \
            int((r.get("attrs") or {}).get("output_tokens") or 0)
    landed = [per_task[x["id"]] for x in done if x["id"] in per_task]
    usd = [float((r.get("attrs") or {}).get("cost_usd") or 0) for r in window]
    return {"attempts": len(window),
            "output_tokens": sum(int((r.get("attrs") or {}).get("output_tokens") or 0) for r in window),
            "cost_usd": round(sum(usd), 4),
            "output_tokens_per_landed_task": round(sum(landed) / len(landed)) if landed else None,
            "landed_with_cost": len(landed),
            "budget_blocks": sum(1 for r in records if r.get("kind") == "task.blocked"
                                 and (r.get("attrs") or {}).get("kind") == "budget"
                                 and since <= (epoch(r.get("ts") or "") or 0) <= now)}


def _peak(peak: Dict[str, Any]) -> Dict[str, Any]:
    return {**peak, "at": _local(peak["at"]) if peak["at"] else None}


def _local(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t))


def _task_row(x: Dict[str, Any]) -> Dict[str, Any]:
    return {"status": x["status"], "start": _local(x["start"]) if x["start"] else None,
            "done": _local(x["done"]) if x["done"] else None, "cycle_h": hours(x["cycle"]),
            "review_wait_h": hours(x["review_wait"]), "first_pass": x["first_pass"],
            "rejected": x["rejected"], "resubmits": x["resubmits"], "land_failed": x["land_failed"],
            "interventions": len(x["interventions"])}


# --------------------------------------------------------------------------- escaped defects (git)

def _git(root: Path, *args, timeout=60) -> Optional[str]:
    try:
        p = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, errors="replace",
                           timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def task_commits(root: Path, x: Dict[str, Any]) -> set:
    """The non-merge commits a task brought: its landings' merges, else claim commit .. approved commit."""
    shas: set = set()
    for l in x["landings"]:
        if l.get("merge") and l.get("merge") != l.get("commit"):  # a merge; else landed in place (onto..commit)
            shas.update((_git(root, "rev-list", "--no-merges", f"{l['merge']}^1..{l['merge']}^2") or "").split())
        elif l.get("commit") and l.get("onto"):
            shas.update((_git(root, "rev-list", "--no-merges", f"{l['onto']}..{l['commit']}") or "").split())
    if not shas and x["approved_commit"] and x["claimed_commit"]:
        shas.update((_git(root, "rev-list", "--no-merges",
                          f"{x['claimed_commit']}..{x['approved_commit']}") or "").split())
    return shas


def _blamed(root: Path, sha: str) -> List[str]:
    """Commits that wrote the lines `sha` changed or removed (git blame at its parent)."""
    diff = _git(root, "diff", "-U0", "--no-renames", f"{sha}^", sha) or ""
    hunks: Dict[str, List[Tuple[int, int]]] = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("@@") and path:
            m = re.match(r"@@ -(\d+)(?:,(\d+))?", line)
            if m and int(m.group(2) if m.group(2) is not None else 1) > 0:
                start, n = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                hunks.setdefault(path, []).append((start, start + n - 1))
    found: set = set()
    for path, ranges in hunks.items():
        args = [a for lo, hi in ranges[:50] for a in ("-L", f"{lo},{hi}")]
        out = _git(root, "blame", "--porcelain", *args, f"{sha}^", "--", path) or ""
        found.update(m.group(1) for m in re.finditer(r"^([0-9a-f]{40}) \d+ \d+", out, re.MULTILINE))
    return sorted(found)


def escaped_defects(root: Path, tl: Dict[str, Dict[str, Any]], records: List[Dict[str, Any]],
                    branches: List[str], as_of: float, cache_dir: Optional[Path]) -> Dict[str, Any]:
    # done tasks, and tasks `khoros revert` reverted (the revert is the escaped defect); `done` is the landing
    landed = {tid: {**x, "done": x["done"] if x["done"] is not None else x["last_done"]} for tid, x in tl.items()
              if x["done"] is not None or (x["status"] == "REVERTED" and x["khoros_reverts"] and x["last_done"])}
    commits = {tid: task_commits(root, x) for tid, x in landed.items()}
    owner = {sha: tid for tid, shas in commits.items() for sha in shas}
    # reverts khoros made when a reviewer rejected a landed task: review caught it, nothing escaped; and the
    # dependents `khoros revert --with-dependents` took along
    review_reverts = {sha for x in tl.values() for sha in (*x["owner_reverts"], *x["collateral_reverts"])}
    found: Dict[str, List[Dict[str, Any]]] = {}

    def add(tid, kind, sha, t, windowed=True):
        x = landed.get(tid)
        if sha in review_reverts or not x:
            return
        inside = x["done"] <= t <= min(as_of, x["done"] + DEFECT_WINDOW) if windowed else t <= as_of
        if inside and sha not in commits[tid]:
            found.setdefault(tid, [])
            if sha not in [d["sha"] for d in found[tid]]:
                found[tid].append({"kind": kind, "sha": sha, "at": _local(t)})

    for tid, x in landed.items():  # what the owner recorded, and `khoros revert`
        for kind, rid, t in x["owner_defects"]:
            add(tid, kind, rid, t, windowed=False)
        for sha, t in x["khoros_reverts"]:
            add(tid, "revert", sha, t)

    for r in records:  # reverts: of a landing merge or of one of the task's commits
        if r["kind"] != "git.reverted" or r["t"] > as_of:
            continue
        target = (r.get("attrs") or {}).get("reverts") or ""
        for tid, x in landed.items():
            if target and (any(s.startswith(target) for s in commits[tid])
                           or any((l.get("merge") or "").startswith(target) for l in x["landings"])):
                add(tid, "revert", r["attrs"].get("sha"), r["t"])
    cache_path = cache_dir / "blame-cache.json" if cache_dir else None
    cache: Dict[str, List[str]] = {}
    if cache_path:
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cache = {}
    first = min((x["done"] for x in landed.values()), default=None)
    seen: set = set()
    for branch in branches:
        if first is None:
            break
        log = _git(root, "log", "--no-merges", f"--since={int(first)}", f"--until={int(as_of)}",
                   "--format=%H%x1f%ct%x1f%s", branch) or ""
        for line in log.splitlines():
            sha, ct, subject = (line.split("\x1f") + ["", ""])[:3]
            if sha in seen or not FIX_SUBJECT.search(subject):
                continue
            seen.add(sha)
            if sha not in cache:
                cache[sha] = _blamed(root, sha)
            fixer = owner.get(sha)
            for blamed in cache[sha]:
                tid = owner.get(blamed)
                # a fix made by a task planned before this one was done was aimed at older code: not counted
                if tid and not (fixer and fixer != tid and tl[fixer]["created"] < landed[tid]["done"]):
                    add(tid, "fix", sha, float(ct))
    if cache_path:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(json.dumps(cache), encoding="utf-8")
        except OSError:
            pass
    return {"count": sum(len(v) for v in found.values()), "tasks": found, "landed": len(landed)}


# --------------------------------------------------------------------------- transcripts and stalls

def transcript_dirs(root: Path) -> List[Path]:
    """Claude Code's project folders for this repository and its worktrees (one per working directory)."""
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(root).resolve()))
    try:
        return sorted(p for p in base.glob(slug + "*") if p.is_dir() and (p.name == slug or
                                                                           p.name.startswith(slug + "-")))
    except OSError:
        return []


def _branch_task(branch: str, ids: set) -> Optional[str]:
    if branch in ids:
        return branch
    tail = branch.rsplit("/", 1)[-1]
    return tail if tail in ids else None


class Transcripts:
    """Activity per task from transcript files. full=True reads every entry's time (for replays as of any
    moment); full=False reads only each file's head (to attribute it) and its tail and mtime (for now)."""

    def __init__(self, dirs: List[Path], task_ids: Iterable[str], full: bool = False,
                 modified_since: float = 0.0):
        self.ids = set(task_ids)
        # an id inside a path or branch name counts too (wt-task-7, task-7-review), but not inside a longer id
        self.pattern = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(re.escape(i) for i in
                                  sorted(self.ids, key=len, reverse=True)) + r")(?![A-Za-z0-9])") if self.ids else None
        self.times: Dict[str, List[float]] = {}  # task -> sorted activity times
        self.files: Dict[str, List[str]] = {}  # task -> transcript files attributed to it
        for d in dirs:
            try:
                paths = [p for p in Path(d).rglob("*.jsonl")]
            except OSError:
                continue
            for p in paths:
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                if mtime < modified_since:
                    continue
                self._read(p, mtime, full)
        for v in self.times.values():
            v.sort()

    def _add(self, tid: str, t: float) -> None:
        self.times.setdefault(tid, []).append(t)

    def _read(self, path: Path, mtime: float, full: bool) -> None:
        box: List[Optional[str]] = [None]  # the task the file belongs to, from its head
        prompts: List[str] = []
        entries: List[Tuple[float, str, Optional[str]]] = []
        claim: List[Optional[str]] = [None]  # the task this session last ran `khoros claim` for
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f):
                    if i <= 200:
                        self._head(line, prompts, box)
                    if full:
                        self._entry(line, entries, claim)
                    elif i > 200 or box[0] or len(prompts) >= 2:
                        break
                if not full:  # now: the tail is enough (bounded cost at SessionStart)
                    f.seek(max(0, path.stat().st_size - 65536))
                    for line in f.read().splitlines()[1:]:
                        self._entry(line, entries, claim)
        except OSError:
            return
        # a subagent or a session started for one task: the task its first prompts name most often
        owner = box[0] or (self._prompt_task(prompts) if prompts else None)
        if owner:
            self.files.setdefault(owner, []).append(str(path))
            for t, _, _ in entries:
                self._add(owner, t)
            if not full:
                self._add(owner, mtime)
        for t, branch, claimed in entries:
            # entries on a task's branch, or after the session claimed the task, belong to that task too
            for tid in {_branch_task(branch, self.ids) if branch else None, claimed} - {None, owner}:
                self._add(tid, t)

    def _entry(self, line: str, entries: list, claim: list) -> None:
        """A transcript line's time, git branch and the task the session claimed last, without parsing JSON."""
        from ledger import epoch

        c = CLAIM_RE.search(line)
        if c and c.group(1) in self.ids:
            claim[0] = c.group(1)
        m = TS_RE.search(line)
        if m:
            t = epoch(m.group(1))
            if t:
                b = BRANCH_RE.search(line)
                entries.append((t, b.group(1) if b else "", claim[0]))

    def _head(self, line: str, prompts: List[str], box: list) -> None:
        """From the first entries: a working directory named after a task, and the first prompts."""
        if box[0] or len(prompts) >= 2:
            return
        try:
            e = json.loads(line)
        except ValueError:
            return
        cwd = e.get("cwd") or ""
        if cwd and self.ids:
            name = Path(cwd).name
            for tid in self.ids:
                if name == tid or name.endswith("-" + tid) or name.endswith("_" + tid):
                    box[0] = tid
                    return
        if e.get("type") == "user" and not e.get("isMeta"):
            c = (e.get("message") or {}).get("content")
            text = c if isinstance(c, str) else " ".join(
                str(x.get("text") or "") for x in c or [] if isinstance(x, dict) and x.get("type") == "text")
            if text.strip():
                prompts.append(text)

    def _prompt_task(self, prompts: List[str]) -> Optional[str]:
        """The task a subagent was started for: the task named most often in its first two prompts."""
        if not self.pattern:
            return None
        counts: Dict[str, int] = {}
        for m in self.pattern.finditer(" ".join(prompts[:2])):
            counts[m.group(1)] = counts.get(m.group(1), 0) + 1
        if not counts:
            return None
        ranked = sorted(counts.items(), key=lambda kv: -kv[1])
        return ranked[0][0] if len(ranked) == 1 or ranked[0][1] > ranked[1][1] else None

    def last(self, tid: str, as_of: float) -> Optional[float]:
        import bisect

        times = self.times.get(tid) or []
        i = bisect.bisect_right(times, as_of)
        return times[i - 1] if i else None


def stalls(tl: Dict[str, Dict[str, Any]], records: List[Dict[str, Any]], transcripts: Optional[Transcripts],
           as_of: float, minutes: float) -> List[Dict[str, Any]]:
    """CLAIMED tasks whose worker showed no activity for `minutes` before `as_of`, longest idle first."""
    out = []
    for x in tl.values():
        if x["status"] != "CLAIMED":
            continue
        last_board = x["last_event"]
        last_tx = transcripts.last(x["id"], as_of) if transcripts else None
        last = max(t for t in (last_board, last_tx) if t is not None)
        idle = as_of - last
        if idle >= minutes * 60:
            out.append({"id": x["id"], "idle_min": int(idle // 60), "since": _local(last),
                        "source": "transcripts" if transcripts and transcripts.files.get(x["id"]) or last_tx
                        else "board only (no transcript found for this task)"})
    return sorted(out, key=lambda s: -s["idle_min"])


def live_stalls(root: Path, records: List[Dict[str, Any]], minutes: float,
                dirs: Optional[List[Path]] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Stalls now: only transcripts modified since the oldest open claim are read, head and tail only."""
    now = time.time()
    tl = timelines(records, now)
    claimed = [x for x in tl.values() if x["status"] == "CLAIMED"]
    if not claimed:
        return [], tl
    since = min(x["start"] or x["first_claim"] or x["created"] for x in claimed)
    tx = Transcripts(transcript_dirs(root) if dirs is None else dirs, [x["id"] for x in claimed],
                     full=False, modified_since=since)
    return stalls(tl, records, tx, now, minutes), tl


# --------------------------------------------------------------------------- replay

def replay(records: List[Dict[str, Any]], start: float, end: float, step_min: float, minutes: float,
           transcripts: Optional[Transcripts]) -> Dict[str, Any]:
    """Run the stall detector every `step_min` minutes over [start, end] (end no later than now); report each
    alert's first and last sighting, the review queue's peak and the longest single wait in review."""
    end = min(end, time.time())
    alerts: Dict[str, Dict[str, Any]] = {}
    episodes: List[Dict[str, Any]] = []
    t = start
    while t <= end:
        tl = timelines(records, t)
        current = {s["id"]: s for s in stalls(tl, records, transcripts, t, minutes)}
        for tid, s in current.items():
            if tid not in alerts:
                alerts[tid] = {"id": tid, "first_alert": _local(t), "idle_since": s["since"], "source": s["source"]}
            alerts[tid]["last_alert"] = _local(t)
            alerts[tid]["max_idle_h"] = round(s["idle_min"] / 60.0, 1)
        for tid in [k for k in alerts if k not in current]:
            episodes.append(alerts.pop(tid))
        t += step_min * 60
    episodes.extend(alerts.values())
    spells = [(b - a, x["id"], a, b) for x in timelines(records, end).values()
              for a, b in [*x["review_spells"], *([(x["review_since"], end)] if x["status"] == "SUBMITTED"
                                                  else [])] if b >= start]
    longest = max(spells, default=None)
    return {"from": _local(start), "to": _local(end), "step_min": step_min, "stall_minutes": minutes,
            "stalls": sorted(episodes, key=lambda e: e["first_alert"]),
            "review_queue_peak": _peak(review_queue(records, start, end)),
            "longest_review_wait": {"id": longest[1], "hours": hours(longest[0]), "from": _local(longest[2]),
                                    "to": _local(longest[3])} if longest else {"id": None}}


# --------------------------------------------------------------------------- owner view

def seen_path(state: Path) -> Path:
    return state / "seen.json"


def last_seen(state: Path) -> Optional[float]:
    try:
        return float(json.loads(seen_path(state).read_text(encoding="utf-8"))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def mark_seen(state: Path, at: Optional[float] = None) -> float:
    at = time.time() if at is None else at
    state.mkdir(parents=True, exist_ok=True)
    seen_path(state).write_text(json.dumps({"at": at}), encoding="utf-8")
    return at


def needs_owner(tl: Dict[str, Dict[str, Any]], records: List[Dict[str, Any]], seen: Optional[float],
                as_of: Optional[float] = None) -> Dict[str, List[str]]:
    """What needs the owner: landings the owner floor holds and audits due (while they are open), and since the
    owner last looked (`khoros seen`): failed landings, drops, and what landed."""
    since = seen or 0.0
    now = time.time() if as_of is None else as_of
    out: Dict[str, List[str]] = {"owner": [], "audits": [], "audits_overdue": [], "land_failed": [], "dropped": [],
                                 "landed": []}
    for x in tl.values():
        if x["status"] == "SUBMITTED" and x["owner_wait"]:
            out["owner"].append(x["id"])
        if x["audit_due"] is not None:
            out["audits"].append(x["id"])
            if now - x["audit_due"] > AUDIT_OVERDUE:
                out["audits_overdue"].append(x["id"])
        if x["land_failure"] and x["land_failure"]["at"] > since and x["status"] == "SUBMITTED":
            out["land_failed"].append(x["id"])
        if x["dropped"] and x["dropped"] > since:
            out["dropped"].append(x["id"])
        if x["landed"] and x["landed"] > since and x["status"] == "LANDED":
            out["landed"].append(x["id"])
    return {k: sorted(v) for k, v in out.items()}


def owner_line(stalled: List[Dict[str, Any]], new: Dict[str, List[str]]) -> str:
    """One short line for SessionStart, or "" when nothing needs the owner."""
    parts = []
    if stalled:
        names = ", ".join(f"{s['id']} idle {_dur(s['idle_min'])}" for s in stalled[:3])
        parts.append(f"{len(stalled)} stalled ({names}{', …' if len(stalled) > 3 else ''})")
    if new.get("owner"):
        parts.append(f"{len(new['owner'])} landing(s) wait for you ({', '.join(new['owner'][:3])}: "
                     f"`khoros land --confirm <id>`)")
    if new.get("audits"):
        overdue = len(new.get("audits_overdue") or [])
        parts.append(f"{len(new['audits'])} audit(s) due" + (f", {overdue} overdue" if overdue else ""))
    news = [f"{len(new[k])} {label}" for k, label in (("land_failed", "failed landing(s)"), ("dropped", "dropped"))
            if new.get(k)]
    if news:
        parts.append("since you last looked: " + ", ".join(news))
    if not parts:
        return ""
    return f"khoros: {'; '.join(parts)}. See `khoros review` or `khoros dashboard --open`, then `khoros seen`."


def _dur(minutes: int) -> str:
    return f"{minutes} min" if minutes < 120 else f"{minutes / 60:.1f} h"


def format_flow(m: Dict[str, Any], stalled: List[Dict[str, Any]], missing: int = 0) -> str:
    c, q, f, d = m["cycle_time_h"], m["review_queue"], m["first_pass_yield"], m["escaped_defects"]
    span = f"last {m['days']} days" if m["days"] else "all history"
    out = ["", f"Flow (from the ledger, {span})"]
    if missing:
        out.append(f"  ! {missing} board event(s) are not in the ledger yet: run `khoros ledger backfill`")
    fmt = lambda v: "-" if v is None else f"{v:.1f} h"  # noqa: E731
    out += [
        f"  cycle time          p50 {fmt(c['p50'])}, p85 {fmt(c['p85'])}, p95 {fmt(c['p95'])}   ({m['done']} done)",
        "  throughput/week     " + (", ".join(f"{k} {v}" for k, v in list(m["throughput_weekly"].items())[-6:])
                                   or "-"),
        f"  work in progress    {len(m['wip'])}, {sum(1 for w in m['wip'] if w['over_p85'])} older than p85"
        + "".join(f"\n    {w['id']:<12} {w['status']:<17} {fmt(w['age_h'])}{'  > p85' if w['over_p85'] else ''}"
                  for w in m["wip"][:8]),
        f"  stalled             {len(stalled)}" + "".join(
            f"\n    {s['id']:<12} no activity for {_dur(s['idle_min'])} (since {s['since']}; {s['source']})"
            for s in stalled),
        f"  submitted, waiting  {q['size']}, longest wait {fmt(q['longest_wait_h'])}; peak {q['peak']['size']}"
        + (f" at {q['peak']['at']}" if q["peak"]["at"] else ""),
        f"  first-pass yield    {f['first_pass']}/{f['done']}" + (f" ({f['rate']:.0%})" if f["rate"] is not None
                                                                   else ""),
        "  escaped defects     " + ("not computed" if d is None else
                                    f"{d['count']} in {len(d['tasks'])} of {d['landed']} done tasks"
                                    + "".join(f"\n    {tid:<12} " + ", ".join(f"{x['kind']} {x['sha'][:10]}"
                                                                                for x in v)
                                              for tid, v in sorted(d["tasks"].items()))),
        f"  drops               {m['drops']['count']}",
        f"  owner floor         {m['owner_floor']['held']}/{m['owner_floor']['done']} landings held for the owner",
        f"  audits              {m['audits']['audited']} done ({m['audits']['defects']} defect), "
        f"{len(m['audits']['due'])} due, {len(m['audits']['overdue'])} overdue",
        "  worker cost         " + (f"{m['cost']['attempts']} attempts, {m['cost']['output_tokens']} output tokens, "
                                    f"${m['cost']['cost_usd']:.2f}; per landed task "
                                    f"{m['cost']['output_tokens_per_landed_task'] or '-'} output tokens; "
                                    f"{m['cost']['budget_blocks']} budget blocks"
                                    if m.get("cost", {}).get("attempts") else "- (no run engine attempts)"),
        quality_line(m.get("quality") or {}),
        f"  owner interventions {m['owner_interventions']['count']}"
        + (f" ({m['owner_interventions']['per_task']} per worked task)"
           if m["owner_interventions"]["per_task"] is not None else ""),
    ]
    return "\n".join(out)


def quality_line(q: Dict[str, Any]) -> str:
    t, r = q.get("tiers") or {}, q.get("review") or {}
    if not t:
        return "  tiers, review       -"
    lab = r.get("labels") or {}
    fmt = lambda d: f"{d['true']}/{d['labelled']} true" if d.get("labelled") else "none labelled"  # noqa: E731
    return (f"  tiers               T0 {t['mix']['T0']}, T1 {t['mix']['T1']}, T2 {t['mix']['T2']}; output tokens per "
            f"landed task by tier {t['tokens_per_landed']}"
            + (f"; proposed budget.unit_tokens {t['proposed_unit_tokens']} (median; the owner decides)"
               if t.get("proposed_unit_tokens") else "")
            + f"\n  review              {r['raised']} findings ({r['high']} high), {r['acted_on']} acted on, "
            f"{r['overturned']}/{r['adjudicated']} overturned by adjudication; labels: review "
            f"{fmt(lab['review'])}, shadow {fmt(lab['shadow'])}; 1 vs 3 reviews on {r['paired']['tasks']} T2 "
            f"task(s): {r['paired']['true_single']} vs {r['paired']['true_union']} true findings")


def session_line(root: Path) -> str:
    """SessionStart's line for the owner: a run whose engine is gone, stalled tasks, and what waits since `khoros
    seen`; "" when none."""
    from ledger import ledger_path, read
    from verifier import load_section, state_dir

    records = read(ledger_path(root))
    if not records:
        return ""
    stalled, tl = live_stalls(root, records, load_section(root, "run")["stall_minutes"])
    line = owner_line(stalled, needs_owner(tl, records, last_seen(state_dir(root))))
    return " ".join(x for x in (dead_run_line(root), line) if x)


def dead_run_line(root: Path) -> str:
    """engine.interrupted for the repository's board, "" when it has none or the board cannot be read."""
    from board import Board, has_board
    from verifier import state_dir

    if not has_board(root):
        return ""
    try:
        from engine import interrupted

        bb = Board(root)
        try:
            return interrupted(bb, state_dir(root))
        finally:
            bb.db.close()
    except Exception:  # noqa: BLE001 - a line for the owner, never a reason for the hook to fail
        return ""
