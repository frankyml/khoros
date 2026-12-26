"""
Khoros stats (stdlib only): how the gate and you took part in real sessions in this repo.

Sources, all local:
- `<git-dir>/khoros/events.jsonl`, written by the gate: session starts, verified stops, blocks, give-ups,
  stall releases and review requests;
- the session's Claude Code transcript (path recorded at SessionStart): your prompts after the first,
  interrupts, denied tool calls, and whether /code-review ran;
- git: the code you changed between one session's last verified tree and the next session's start.

Heuristics, stated where they are used. Nothing leaves the machine.
"""

import calendar
import json
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

NON_CODE_SUFFIXES = (".md", ".markdown", ".txt", ".rst")
DENIAL_MARKERS = ("doesn't want to proceed", "user rejected", "permission denied by the user", "was denied")


def is_code_path(path: str) -> bool:
    return bool(path) and not path.startswith((".harness/", "docs/")) and not path.lower().endswith(NON_CODE_SUFFIXES)


def git(cwd, *args, timeout=30) -> Optional[str]:
    try:
        proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, errors="replace",
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def changed_code_lines(root: Path, base_tree: str, tree: str, added_only: bool = False):
    """-> (lines added + deleted, or added only, files) in code paths between two trees."""
    out = git(root, "diff-tree", "-r", "--numstat", "--no-renames", base_tree, tree) or ""
    lines, files = 0, 0
    for row in out.splitlines():
        parts = row.split("\t")
        if len(parts) == 3 and is_code_path(parts[2]):
            files += 1
            lines += sum(int(n) for n in parts[:1 if added_only else 2] if n.isdigit())  # "-" for binary files
    return lines, files


# --------------------------------------------------------------------------- transcripts

def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _ts(entry) -> float:
    try:
        return float(calendar.timegm(time.strptime(entry["timestamp"][:19], "%Y-%m-%dT%H:%M:%S")))  # UTC
    except (KeyError, ValueError, TypeError):
        return 0.0


def transcript_metrics(path: str) -> Optional[Dict[str, Any]]:
    """Your part in one Claude Code session. None if the transcript is gone.

    A prompt is a non-meta, main-thread user entry with text that is not a slash-command echo or a
    notification. A denial is a tool result that says the user refused it.
    """
    p = Path(path) if path else None
    if not p or not p.is_file():
        return None
    prompts, interrupts, denials, reviews, questions = 0, 0, 0, [], 0
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if lines and '"step_index"' in lines[0]:
        return antigravity_metrics(lines)
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        kind = entry.get("type")
        if kind == "assistant":
            for c in entry.get("message", {}).get("content") or []:
                if not (isinstance(c, dict) and c.get("type") == "tool_use"):
                    continue
                if c.get("name") == "Skill" and str((c.get("input") or {}).get("skill", "")).endswith("code-review"):
                    reviews.append(_ts(entry))
                elif c.get("name") == "AskUserQuestion":  # a decision you made, answered in the dialog
                    questions += len((c.get("input") or {}).get("questions") or [None])
            continue
        if kind != "user" or entry.get("isMeta") or entry.get("isSidechain"):
            continue
        content = entry.get("message", {}).get("content")
        if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            for c in content:
                body = c.get("content") if isinstance(c, dict) else ""
                body = body if isinstance(body, str) else _text(body)
                if c.get("type") == "tool_result" and any(m in body.lower() for m in DENIAL_MARKERS):
                    denials += 1
            continue
        text = _text(content).strip()
        if not text:
            continue
        if text.startswith("[Request interrupted by user"):
            interrupts += 1
        elif text.startswith("<command-name>/code-review"):
            reviews.append(_ts(entry))
        elif not text.startswith(("<command-", "<local-command", "<task-notification", "<system-reminder")):
            prompts += 1
    return {"prompts": prompts, "follow_ups": max(0, prompts - 1), "interrupts": interrupts,
            "denials": denials, "reviews": reviews, "questions": questions}


def antigravity_metrics(lines: List[str]) -> Dict[str, Any]:
    """Antigravity transcript steps. Your prompts are USER_INPUT steps from USER_EXPLICIT. A review ran when the
    model invoked a subagent whose prompt mentions a review or a diff (subagents are also used for other work).
    Interrupts and denied tool calls are not recorded in this format, so they are None."""
    prompts, reviews, questions = 0, [], 0
    for line in lines:
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if step.get("type") == "USER_INPUT" and step.get("source") == "USER_EXPLICIT":
            prompts += 1
        for call in step.get("tool_calls") or []:
            if call.get("name") == "ask_question":
                questions += 1
            if call.get("name") == "invoke_subagent":
                text = json.dumps(call.get("args") or {}).lower()
                if "review" in text or "git diff" in text:
                    reviews.append(_ts({"timestamp": step.get("created_at", "")}))
    return {"prompts": prompts, "follow_ups": max(0, prompts - 1), "interrupts": None, "denials": None,
            "reviews": reviews, "questions": questions}


# --------------------------------------------------------------------------- aggregate

def load_events(sd: Path) -> List[Dict[str, Any]]:
    events = []
    try:
        for line in (sd / "events.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    return events


def compute(root: Path, sd: Path, days: int = 30) -> Dict[str, Any]:
    since = time.time() - days * 86400
    sessions: Dict[str, Dict[str, Any]] = {}
    for ev in load_events(sd):
        if ev.get("ts", 0) < since:
            continue
        s = sessions.setdefault(ev.get("session", "?"), {"id": ev.get("session", "?"), "events": []})
        s["events"].append(ev)
    rows = []
    for s in sessions.values():
        evs = sorted(s["events"], key=lambda e: e["ts"])
        start = next((e for e in evs if e["event"] == "session_start"), None)
        verified = [e for e in evs if e["event"] == "verified"]
        blocks = [e for e in evs if e["event"] == "block"]
        resolved = sum(1 for b in blocks if any(v["ts"] > b["ts"] for v in verified))
        review_requests = [e for e in verified if e.get("review_requested")]
        tm = transcript_metrics(start.get("transcript", "")) if start else None
        reviews_run = 0
        if tm and review_requests:  # review calls made after the first request; one call can answer several
            first = review_requests[0]["ts"] - 60
            reviews_run = min(len(review_requests), sum(1 for t in tm["reviews"] if t >= first))
        rows.append({
            "session": s["id"], "started": evs[0]["ts"], "start_tree": start.get("tree") if start else None,
            "start_head": start.get("head") if start else None,
            "last_tree": verified[-1]["tree"] if verified else None,
            "last_head": verified[-1].get("head") if verified else None,
            "verified": len(verified), "untested": sum(1 for v in verified if v.get("untested")),
            "timed_out": sum(1 for v in verified if v.get("timed_out")),
            "blocks": len(blocks), "resolved": resolved,
            "give_ups": sum(1 for e in evs if e["event"] == "give_up"),
            "stall_releases": sum(1 for e in evs if e["event"] == "stall_release"),
            "review_requests": len(review_requests), "reviews_run": reviews_run,
            "transcript": tm,
        })
    rows.sort(key=lambda r: r["started"])
    # your edits between sessions: only when the next session starts on the same line of history
    for prev, nxt in zip(rows, rows[1:]):
        prev["edits_after"] = None
        if prev["last_tree"] and nxt["start_tree"] and prev["last_head"] is not None and nxt["start_head"] is not None:
            same_line = prev["last_head"] == nxt["start_head"] or (
                prev["last_head"] and git(root, "merge-base", "--is-ancestor", prev["last_head"], nxt["start_head"])
                is not None)
            if same_line:
                prev["edits_after"] = changed_code_lines(root, prev["last_tree"], nxt["start_tree"])[0]
    if rows:
        rows[-1].setdefault("edits_after", None)
    return {"days": days, "sessions": rows, "totals": totals(rows)}


def totals(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    t = {k: sum(r[k] for r in rows) for k in ("verified", "untested", "timed_out", "blocks", "resolved",
                                              "give_ups", "stall_releases", "review_requests", "reviews_run")}
    with_tm = [r["transcript"] for r in rows if r["transcript"]]
    t["sessions"] = len(rows)
    t["sessions_with_transcript"] = len(with_tm)
    for k in ("follow_ups", "questions", "interrupts", "denials"):
        t[k] = sum(m.get(k) or 0 for m in with_tm)  # None: the host does not record it
    gaps = [r["edits_after"] for r in rows if r.get("edits_after") is not None]
    t["gaps_measured"] = len(gaps)
    t["gaps_with_your_edits"] = sum(1 for g in gaps if g > 0)
    t["your_edit_lines"] = sum(gaps)
    return t


def format_stats(data: Dict[str, Any], name: str, limit: int = 10) -> str:
    t, rows = data["totals"], data["sessions"]
    if not rows:
        return (f"khoros stats: {name}, last {data['days']} days: no gate events yet. The gate writes them once "
                "the plugin is enabled here (khoros doctor).")
    per = (lambda n: f"{n / t['sessions_with_transcript']:.1f}") if t["sessions_with_transcript"] else (lambda n: "-")
    out = [
        f"khoros stats: {name}, last {data['days']} days, {t['sessions']} session(s)",
        "",
        "Gate",
        f"  verified stops      {t['verified']:>4}   untested {t['untested']}, timed out {t['timed_out']}",
        f"  blocks              {t['blocks']:>4}   fixed by the agent {t['resolved']}, given up {t['give_ups']}, "
        f"released on stall {t['stall_releases']}",
        f"  review requests     {t['review_requests']:>4}   /code-review run after the request {t['reviews_run']}",
        "",
        f"You ({t['sessions_with_transcript']} session(s) with a transcript)",
        f"  follow-up messages  {t['follow_ups']:>4}   {per(t['follow_ups'])} per session",
        f"  questions answered  {t['questions']:>4}   decisions the agent asked you for",
        f"  interrupts          {t['interrupts']:>4}   (Claude Code transcripts only)",
        f"  denied tool calls   {t['denials']:>4}   (Claude Code transcripts only)",
        f"  your code edits between sessions: {t['your_edit_lines']} lines, in {t['gaps_with_your_edits']} "
        f"of {t['gaps_measured']} measurable gaps",
        "",
        f"Latest sessions (up to {limit})",
        "  started           session   blocks fixed gave-up reviews follow-ups edits-after",
    ]
    for r in rows[-limit:]:
        tm = r["transcript"]
        out.append(
            f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(r['started']))}  {r['session'][:8]:<8}  "
            f"{r['blocks']:>6} {r['resolved']:>5} {r['give_ups']:>7} "
            f"{str(r['reviews_run']) + '/' + str(r['review_requests']):>7} "
            f"{(tm['follow_ups'] if tm else '-'):>10} {('-' if r.get('edits_after') is None else r['edits_after']):>11}"
        )
    out.append("")
    out.append("Heuristics: a block counts as fixed when a later stop in the same session verified green; your "
               "edits are measured only when the next session starts on the same line of history.")
    return "\n".join(out)
