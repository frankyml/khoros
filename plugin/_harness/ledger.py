"""
Khoros ledger (stdlib only): one append-only log of what happened in a repository, for metrics, replays and the
dashboard (RFC v6 §3.9).

`<state dir>/events.jsonl`, one JSON object per line:
  {"v": 1, "id": "<ulid>", "ts": "2026-12-06T10:00:00.123Z", "kind": "task.landed", "actor": "khoros",
   "run_id": null, "task_id": "task-061", "attrs": {...}}

Each line is written with one O_APPEND write, so parallel writers cannot interleave inside a line. Writers:
the board (every transition, right after its transaction commits), the Stop gate (its own events), `khoros verify`
and landing (verification results). A failed write never undoes the board transition: the caller gets False and
a warning on stderr, and `missing_board_events` finds the gap (doctor shows it; backfill repairs it).

Ids are ULIDs. Lines imported from a source with its own identity (a board event, a gate event, a commit) get a
deterministic id derived from that identity, so a live line and its backfilled copy are the same line and
`backfill` can run any number of times without adding duplicates.
"""

import calendar
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

VERSION = 1
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
MAX_STR = 500  # long strings (task summaries) are cut: the board keeps the full text

# board event names -> ledger kinds; v3 used TASK_SUBMITTED_FOR_REVIEW for a submit
BOARD_KINDS = {"TASK_SUBMITTED_FOR_REVIEW": "task.submitted"}


def ledger_path(root: Path) -> Path:
    from verifier import state_dir

    return state_dir(root) / "events.jsonl"


# --------------------------------------------------------------------------- ids and times

def ulid(ms: Optional[int] = None, key: Optional[str] = None) -> str:
    """48-bit millisecond time + 80 bits: random, or derived from `key` (a deterministic id)."""
    ms = int(time.time() * 1000) if ms is None else int(ms)
    tail = hashlib.sha256(key.encode()).digest()[:10] if key is not None else secrets.token_bytes(10)
    n = ((ms & ((1 << 48) - 1)) << 80) | int.from_bytes(tail, "big")
    return "".join(CROCKFORD[(n >> (5 * i)) & 31] for i in range(25, -1, -1))


def iso(ts: float) -> str:
    """Epoch seconds -> the ledger's UTC time with milliseconds."""
    ms = int(round(ts * 1000))
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"


def epoch(text: str) -> Optional[float]:
    """An ISO time -> epoch seconds. With an offset or Z it is exact; without one (the board writes local time)
    it is read as this machine's local time."""
    if not text:
        return None
    text = text.strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.timestamp()  # a naive datetime is local time


def board_ts(text: str) -> float:
    return epoch(text) or 0.0


def _text_ms(text: str) -> int:
    try:
        return calendar.timegm(time.strptime((text or "")[:19], "%Y-%m-%dT%H:%M:%S")) * 1000
    except ValueError:
        return 0


# --------------------------------------------------------------------------- write

def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > MAX_STR:
        return value[:MAX_STR] + "…"
    if isinstance(value, dict):
        return {k: _clip(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clip(v) for v in value]
    return value


def record(kind: str, ts: Optional[float] = None, actor: str = "khoros", task_id: Optional[str] = None,
           attrs: Optional[Dict[str, Any]] = None, run_id: Optional[str] = None, key: Optional[str] = None,
           id_ms: Optional[int] = None) -> Dict[str, Any]:
    """key: the source's identity, for a deterministic id; id_ms: the id's time part (default: ts)."""
    ts = time.time() if ts is None else ts
    return {"v": VERSION, "id": ulid(int(ts * 1000) if id_ms is None else id_ms, key), "ts": iso(ts), "kind": kind, "actor": actor,
            "run_id": run_id, "task_id": task_id, "attrs": _clip(attrs or {})}


def append(path: Path, records: Iterable[Dict[str, Any]]) -> bool:
    """Append records, one O_APPEND write per line. False (and a warning on stderr) when it fails."""
    records = list(records)
    if not records:
        return True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            for rec in records:
                data = (json.dumps(rec, separators=(",", ":"), default=str) + "\n").encode("utf-8")
                if os.write(fd, data) != len(data):
                    raise OSError("short write")
        finally:
            os.close(fd)
        return True
    except (OSError, TypeError, ValueError) as e:
        try:
            print(f"khoros: could not write the ledger {path} ({e}); the board is unchanged by this. "
                  "`khoros doctor` counts the missing lines, `khoros ledger backfill` restores them.", file=sys.stderr)
        except Exception:
            pass
        return False


def emit(root: Path, kind: str, **kw) -> bool:
    """Append one record to root's ledger; never raises."""
    try:
        return append(ledger_path(root), [record(kind, **kw)])
    except Exception:
        return False


# --------------------------------------------------------------------------- read

def read(path: Path) -> List[Dict[str, Any]]:
    """All well-formed lines, each id once (a torn last line, from a crash mid-write, is skipped), in time order;
    board events of the same second in the board's order."""
    out, seen = [], set()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("id") and rec.get("kind") and rec["id"] not in seen:
                    seen.add(rec["id"])
                    rec["t"] = epoch(rec.get("ts", "")) or 0.0
                    out.append(rec)
    except OSError:
        pass
    out.sort(key=order)
    return out


def order(rec: Dict[str, Any]):
    """Sort key: time, then the board's sequence (board times have one-second resolution); stable otherwise."""
    seq = (rec.get("attrs") or {}).get("board_seq")
    return (rec["t"], seq if isinstance(seq, int) else 0)


# --------------------------------------------------------------------------- sources

def board_kind(name: str) -> str:
    return BOARD_KINDS.get(name) or "task." + (name[5:] if name.startswith("TASK_") else name).lower()


def board_record(seq: int, ts: str, task_id: str, kind: str, actor: str, trace_id: str, data: Dict[str, Any],
                 task_ids: Optional[set] = None) -> Dict[str, Any]:
    """A board `event` row as a ledger record. Khoros 3 wrote the task id in trace_id and a role in task_id."""
    if task_ids is not None and task_id not in task_ids and trace_id in task_ids:
        task_id = trace_id
    who = data.get("by") or actor or "khoros"
    attrs = {k: v for k, v in data.items() if k != "by"}
    attrs["board_seq"] = seq
    # the id's time is the board's text read as UTC, so it does not depend on this machine's time zone
    return record(board_kind(kind), ts=board_ts(ts), actor=str(who), task_id=task_id, attrs=attrs,
                  key=f"board:{seq}:{trace_id}", id_ms=_text_ms(ts))


def gate_record(ev: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A line of the gate's own log (<git-dir>/khoros/events.jsonl) as a ledger record."""
    if not isinstance(ev.get("ts"), (int, float)) or not ev.get("event"):
        return None
    attrs = {k: v for k, v in ev.items() if k not in ("ts", "event")}
    return record(f"gate.{ev['event']}", ts=float(ev["ts"]), actor="gate", attrs=attrs,
                  key=f"gate:{ev.get('session')}:{ev['event']}:{ev['ts']!r}")


def _git(root: Path, *args, timeout=120) -> Optional[str]:
    try:
        p = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, errors="replace",
                           timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


LAND_SUBJECT = re.compile(r"^Land (\S+?):")
REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})")


def git_records(root: Path, branches: List[str], task_ids: set) -> List[Dict[str, Any]]:
    """Landings (`Land <id>:` merges by khoros land) and reverts on the given branches."""
    out: Dict[str, Dict[str, Any]] = {}
    for branch in branches:
        if _git(root, "rev-parse", "--verify", "-q", branch) is None:
            continue
        log = _git(root, "log", "--first-parent", "--format=%x1e%H%x1f%P%x1f%ct%x1f%s%x1f%b", branch) or ""
        for entry in log.split("\x1e"):
            parts = entry.strip("\n").split("\x1f")
            if len(parts) < 5:
                continue
            sha, parents, ct, subject, body = parts[0], parts[1].split(), parts[2], parts[3], parts[4]
            if sha in out:
                continue
            land = LAND_SUBJECT.match(subject)
            reverted = REVERTS.search(body)
            if land and land.group(1) in task_ids and len(parents) > 1:
                out[sha] = record("git.landed", ts=float(ct), actor="git", task_id=land.group(1),
                                  attrs={"merge": sha, "commit": parents[1], "onto": parents[0], "branch": branch},
                                  key=f"git:{sha}")
            elif reverted or subject.startswith('Revert "'):
                tid = next((t for t in re.findall(r"[\w.-]+", subject) if t in task_ids), None)
                out[sha] = record("git.reverted", ts=float(ct), actor="git", task_id=tid,
                                  attrs={"sha": sha, "reverts": reverted.group(1) if reverted else None,
                                         "subject": subject, "branch": branch}, key=f"git:{sha}")
    return list(out.values())


def gate_logs(root: Path) -> List[Path]:
    """The gate's logs: <git-dir>/khoros/events.jsonl of the main checkout and of every linked worktree."""
    common = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common or not common.strip():
        return []
    base = Path(common.strip())
    logs = [base / "khoros" / "events.jsonl", *sorted((base / "worktrees").glob("*/khoros/events.jsonl"))]
    return [p for p in logs if p.is_file()]


def board_records(bb) -> List[Dict[str, Any]]:
    """Every board event, plus a task.created for tasks whose creation the board did not log (Khoros 3)."""
    tasks = bb.list()
    ids = {t["id"] for t in tasks}
    out, created = [], set()
    for r in bb.db.execute("SELECT * FROM event ORDER BY seq"):
        try:
            data = json.loads(r["data_json"] or "{}")
        except ValueError:
            data = {}
        rec = board_record(r["seq"], r["ts"], r["task_id"], r["kind"], r["actor"], r["trace_id"],
                           data if isinstance(data, dict) else {}, ids)
        out.append(rec)
        if rec["kind"] == "task.created":
            created.add(rec["task_id"])
    for t in tasks:
        if t["id"] not in created:
            out.append(record("task.created", ts=float(t["created_at"]), task_id=t["id"],
                              attrs={"title": t["title"], "inferred": True},
                              key=f"board-task:{t['id']}:{t['created_at']!r}"))
    return out


def backfill(root: Path, bb, branches: List[str]) -> Dict[str, int]:
    """Import the board's events, the gate's logs and git landings/reverts; lines already in the ledger (same
    id) are skipped, so running it again adds nothing. Returns counts of added lines per source."""
    path = ledger_path(root)
    have = {r["id"] for r in read(path)}
    sources: Dict[str, List[Dict[str, Any]]] = {"board": board_records(bb), "gate": [], "git": []}
    for log in gate_logs(root):
        try:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                rec = gate_record(json.loads(line))
            except ValueError:
                continue
            if rec:
                sources["gate"].append(rec)
    sources["git"] = git_records(root, branches, {t["id"] for t in bb.list()})
    added: Dict[str, int] = {}
    new: List[Dict[str, Any]] = []
    for name, recs in sources.items():
        fresh = []
        for rec in recs:
            if rec["id"] not in have:
                have.add(rec["id"])
                fresh.append(rec)
        added[name] = len(fresh)
        new.extend(fresh)
    new.sort(key=lambda r: r["ts"])
    if new:  # a transition may have appended its own line since `have` was read: never write an id twice
        now = {r["id"] for r in read(path)}
        new = [r for r in new if r["id"] not in now]
    if new and not append(path, new):
        raise OSError(f"could not write {path}")
    added["total"] = len(new)
    return added


def missing_board_events(root: Path, bb) -> int:
    """Board events that have no line in the ledger (a failed write, or history from before the ledger)."""
    have = {r["id"] for r in read(ledger_path(root))}
    ids = {t["id"] for t in bb.list()}
    missing = 0
    for r in bb.db.execute("SELECT seq, ts, task_id, kind, actor, trace_id FROM event"):
        if board_record(r["seq"], r["ts"], r["task_id"], r["kind"], r["actor"], r["trace_id"], {}, ids)["id"] \
                not in have:
            missing += 1
    return missing
