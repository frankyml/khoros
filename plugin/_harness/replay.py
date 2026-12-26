"""
Khoros gate replay (stdlib only): the v6 gate over a repository's landed tasks, for the P2a decision rule (RFC v6
§5: the owner labels every block; >= 80% must be true blocks; landing time per task <= 30 min at 2 lanes).

The repository is never written: its board is opened read-only, and its history is cloned (bare, no hard links)
into khoros's state folder, where the temporary worktrees go. Each landed task's change is base..head: base is the
merge base of the commit its landing went onto and the landed commit (Khoros 5 and 6 landing records), or, for
tasks landed before those records, the merge or commit that names the task on the first-parent history of the
branches given. Tasks submitted through Khoros 6 are judged with the result file kept on them; older ones have none
(no honesty answer, no declarations), so `result_file` and `honesty` are not judged for them, and every change to an
existing test shows as undeclared, for the owner to label.

--static runs the checks that read only the diff (test integrity, new skips, test-marker reads, special-cased
literals) plus the owner floor; without it, each task's evidence is also executed (its tests on the base and on
the task's commit, with the base commit's config) and the landing's merge is verified once more, timed: that is
the full replay, which needs a quiet machine.
"""

import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

LANDED_STATES = ("LANDED", "COMPLETED", "REVIEW_REQUESTED", "SUBMITTED")


def _git(cwd: Path, *args: str, timeout: int = 600) -> Optional[str]:
    try:
        p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.strip() if p.returncode == 0 else None


def read_board(repo: Path) -> List[Dict[str, Any]]:
    """Every task of the repository's board, read-only: v7 (`task`) or Khoros 4/5 (`tasks`) schema."""
    import json

    from board import task_payload

    path = repo / ".harness" / "blackboard.db"
    if not path.exists():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
        out = []
        if "task" in tables:
            for r in db.execute("SELECT * FROM task ORDER BY created_at, id"):
                out.append({"id": r["id"], "title": r["title"], "status": r["status"], "payload": task_payload(r)})
        elif "tasks" in tables:
            for r in db.execute("SELECT * FROM tasks ORDER BY created_at, id"):
                p = json.loads(r["payload_json"] or "{}")
                p.setdefault("task_type", r["task_type"] if "task_type" in r.keys() else "feature")
                out.append({"id": r["id"], "title": r["title"], "status": r["status"], "payload": p})
        return out
    finally:
        db.close()


def clone(repo: Path, dest: Path) -> Path:
    """A bare clone of repo at dest (fetched again when it exists): the replay's worktrees go there."""
    if (dest / "HEAD").exists():
        _git(dest, "fetch", "-q", "--prune", str(repo.resolve()), "+refs/heads/*:refs/heads/*")
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if _git(dest.parent, "clone", "-q", "--bare", "--no-hardlinks", str(repo.resolve()), str(dest)) is None:
            raise RuntimeError(f"could not clone {repo}")
    return dest


def ranges(git_dir: Path, tasks: List[Dict[str, Any]], branches: List[str]) -> Dict[str, Dict[str, str]]:
    """task id -> {base, head, merge, source} for each landed task."""
    out: Dict[str, Dict[str, str]] = {}
    for t in tasks:
        if t["status"] not in LANDED_STATES:
            continue
        active = [l for l in t["payload"].get("landings") or [] if not l.get("reverted") and l.get("onto")
                  and l.get("commit")]
        if active:
            l = active[-1]
            base = _git(git_dir, "merge-base", l["onto"], l["commit"])
            if base:
                out[t["id"]] = {"base": base, "head": l["commit"], "merge": l.get("merge") or "", "source": "landing"}
    ids = {t["id"] for t in tasks if t["status"] in LANDED_STATES}
    for branch in branches:
        log = _git(git_dir, "log", "--first-parent", "--format=%H %P%x09%s", branch) or ""
        for line in log.splitlines():
            shas, _, subject = line.partition("\t")
            parts = shas.split()
            m = re.match(r"(?:Land|Merge(?: branch)?) '?([\w.-]+?)'?(?::|\s|$)", subject)
            tid = m.group(1) if m else None
            if tid in ids and tid not in out and len(parts) == 3:
                base = _git(git_dir, "merge-base", parts[1], parts[2])
                out[tid] = {"base": base or parts[1], "head": parts[2], "merge": parts[0], "source": f"git {branch}"}
                continue
            m = re.search(r"\((task-\d+)\)\s*$", subject)
            if m and m.group(1) in ids and m.group(1) not in out and len(parts) == 2:
                out[m.group(1)] = {"base": parts[1], "head": parts[0], "merge": "", "source": f"git {branch}"}
    return out


def replay(repo: Path, git_dir: Path, task_ids: Optional[List[str]], branches: List[str], static: bool,
           floor: Callable[[List[str], str], List[str]], progress: Callable[[str], None] = print,
           guard: Optional[Callable[[Dict], Any]] = None) -> List[Dict]:
    """The gate over each landed task -> rows {id, title, source, base, head, outcome, blocks, findings, floor,
    durations}. guard(task): a context its runs go in (the gate sandbox for a run engine's worker's commits)."""
    import contextlib

    from evidence import diff_files, show
    from verifier import parse_verify_config

    tasks = read_board(repo)
    found = ranges(git_dir, tasks, branches)
    rows = []
    for t in tasks:
        if t["id"] not in found or (task_ids and t["id"] not in task_ids):
            continue
        r = found[t["id"]]
        text = show(git_dir, r["base"], ".harness/config.yaml")
        cfg = parse_verify_config(text)
        progress(f"  {t['id']}: {r['base'][:10]}..{r['head'][:10]} ({r['source']})")
        with (guard(t) if guard else contextlib.nullcontext()):
            verdict, durations = _replay_one(t, r, git_dir, repo, cfg, text, static, floor)
        paths = sorted({p for f in diff_files(git_dir, r["base"], r["head"]) for p in (f["old"], f["new"]) if p})
        rows.append({"id": t["id"], "title": t["title"], "status": t["status"], "source": r["source"],
                     "base": r["base"], "head": r["head"], "outcome": verdict["outcome"], "blocks": verdict["blocks"],
                     "findings": verdict["findings"], "floor": floor(paths, text), "durations": durations})
    return rows


def _replay_one(t: Dict, r: Dict, git_dir: Path, repo: Path, cfg: Dict, text: str, static: bool,
                floor: Callable) -> Any:
    """One task's stage-1 gate and, when it landed with a merge and tests run, its landing check."""
    from evidence import evaluate, pipeline
    from verifier import WorktreeError, prepare_worktree, temp_worktree

    started = time.monotonic()
    result = (t["payload"].get("last_result") or {}).get("result")  # Khoros 6 tasks keep their result file
    verdict = evaluate(git_dir, r["base"], r["head"], cfg, t["payload"].get("acceptance_criteria") or [],
                       t["payload"].get("task_type") or "feature", result, execute=not static,
                       check_result_file=result is not None, source=repo,
                       held=lambda path: bool(floor([path], text)))
    durations = dict(verdict["durations"])
    if not static and r["merge"]:
        t0 = time.monotonic()
        try:
            with temp_worktree(git_dir, r["merge"], "replay") as wt:
                ok = prepare_worktree(repo, wt, cfg) is None and pipeline(wt, cfg).run(run_tests=True)[0]
            durations["landing_s"] = round(time.monotonic() - t0, 1)
            durations["landing_passed"] = ok
        except WorktreeError:
            pass
    durations["total_s"] = round(time.monotonic() - started, 1)
    return verdict, durations


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def markdown(rows: List[Dict], repo: Path, static: bool) -> str:
    blocked = [r for r in rows if r["blocks"]]
    lines = [f"# Gate replay over {repo.name}: {len(rows)} landed tasks, {len(blocked)} with blocks",
             "",
             f"Mode: {'static (diff-based checks and the owner floor; no test executed)' if static else 'full'}. "
             "Historical tasks have no result file: `result_file` and `honesty` are not judged, and every change to "
             "an existing test shows as undeclared. Label each block: **T** (a true block: the gate should stop "
             "this, or ask for a declaration) or **F** (a false block).",
             "",
             "| Task | Title | Range | Block (check: reason) | Label T/F | Findings | Owner floor |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        rng = f"{r['base'][:8]}..{r['head'][:8]}"
        floor = _cell("; ".join(r["floor"])) or "-"
        findings = _cell("; ".join(f"{f['check']}: {f['reason']}" for f in r["findings"])[:300]) or "-"
        if not r["blocks"]:
            lines.append(f"| {r['id']} | {_cell(r['title'][:60])} | {rng} | (passes) | | {findings} | {floor} |")
        for i, b in enumerate(r["blocks"]):
            first = i == 0
            lines.append(f"| {r['id'] if first else ''} | {_cell(r['title'][:60]) if first else ''} | "
                         f"{rng if first else ''} | {b['check']}: {_cell(b['reason'][:400])} | | "
                         f"{findings if first else ''} | {floor if first else ''} |")
    if not static:
        times = [r["durations"].get("total_s", 0) for r in rows]
        if times:
            lines += ["", f"Gate time per task: median {sorted(times)[len(times) // 2]:.0f}s, max {max(times):.0f}s"]
    return "\n".join(lines) + "\n"
