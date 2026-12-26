"""
Khoros task board (stdlib only): durable tasks with acceptance criteria for multi-session work.

Schema v8 (PRAGMA user_version = 8): table `task` with typed columns for what every task has, and `data_json` for
the rest of its record; table `event`, append-only; the run engine's tables (RFC v6 §3.5): `run` (one row per
`khoros run`), `lease` (the task a lane works on: phase, attempt, token, worker pid) and `heartbeat` (the engine's
and each worker's last sign of life, and the worker's cost so far), so a crashed or restarted engine resumes from the
board. A v7 board gets the engine tables on first open (an additive step: nothing in it changes). Older boards are refused until `khoros migrate` converts them
(migrate_board, below): a Khoros 4/5 board (tables `tasks` and `events`, user_version 0) or a v6 board (the
approval states). The converted board keeps views named `tasks` and `events` that fail on use, so Khoros 5.x and
scripts reading the old tables stop with an error instead of seeing an empty board. Projects read the board with
`khoros status --json`. The board lives at `<main checkout>/.harness/blackboard.db`: every git worktree of the
repository uses that one board (the file is not committed, so a worktree has none).

Lifecycle (RFC v6 §3.3, no approval): DRAFT -> PENDING -> CLAIMED -> SUBMITTED -> LANDED. A task without
acceptance criteria or scope is a DRAFT; `ready` makes it PENDING once it has both. Submitting runs verification and
then lands the task (bin/khoros does the git work): it is merged into the target branch, verified there, and the
branch moves; LANDED is done. A failed landing leaves it SUBMITTED with the reason; so does a landing that waits
for the owner (the owner floor: changes to the rules that judge, or irreversible effects). A landed task can be
REVERTED (its landing reverted, verified); `restore` reopens a REVERTED, DROPPED or BLOCKED task as PENDING.

Several agents write the board at once (parallel lanes, one process each). Every write method is one
`BEGIN IMMEDIATE` transaction: its precondition check, its state change and its event commit together or not at
all, and a second writer waits for the first instead of overwriting it. The database runs in WAL mode so readers
never block writers.

Every transition also appends one line to the ledger (ledger.py), right after its transaction commits: a
transition that rolls back logs nothing, and a ledger that cannot be written never undoes a committed transition
(the gap shows in `khoros doctor`; `khoros ledger backfill` restores it).
"""

import functools

import json
import os
import re
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

STATUSES = ("DRAFT", "PENDING", "CLAIMED", "SUBMITTED", "LANDED", "BLOCKED", "PARKED", "DROPPED", "REVERTED")
REOPENABLE = ("DROPPED", "REVERTED", "BLOCKED")  # `restore` puts these back to PENDING
PRIORITIES = ("Q0", "Q1", "Q2", "Q3")
TYPES = ("feature", "bugfix", "refactor", "research", "qa", "ops", "spec", "spike", "brief")
# findings, never code on the target branch (RFC v6 §3.8: spikes cannot land); a brief's work is its DRAFT batch
NO_LANDING = ("spike", "research", "brief")
BRIEF = "brief"  # a product brief (RFC v6 §3.1): only `khoros run --mode product|e2e <brief.md>` makes one

SCHEMA_VERSION = 8
V6_TRAP = "khoros_board_is_v6__run_khoros_6_or_later"  # the error Khoros 5.x and raw-SQL readers get
TYPED = ("priority", "task_type", "depends_on", "scope_files", "acceptance_criteria", "spec_path")  # payload keys
                                                                                                    # with columns
# board-wide records the owner makes: `base`, the branch work lands on (khoros init, khoros migrate, khoros base set)
META_DDL = """CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, set_by TEXT NOT NULL,
    set_at REAL NOT NULL)"""
# the run engine (engine.py); step 7 -> 8. state: RUNNING, PAUSED, STOPPING, STOPPED, HALTED, DONE
ENGINE_DDL = (
    """CREATE TABLE IF NOT EXISTS run (
        id TEXT PRIMARY KEY, mode TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
        pid INTEGER, plugin_version TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL, updated_at REAL NOT NULL,
        data_json TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS lease (
        task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, token INTEGER NOT NULL, phase TEXT NOT NULL,
        attempt INTEGER NOT NULL, pid INTEGER, worktree TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL,
        data_json TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE IF NOT EXISTS heartbeat (
        owner TEXT PRIMARY KEY, run_id TEXT NOT NULL, at REAL NOT NULL, data_json TEXT NOT NULL DEFAULT '{}')""",
)
SCHEMA = (
    """CREATE TABLE task (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        status TEXT NOT NULL,
        owner TEXT,
        kind TEXT NOT NULL DEFAULT 'feature',
        priority TEXT NOT NULL DEFAULT 'Q2',
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        scope_json TEXT NOT NULL DEFAULT '[]',
        criteria_json TEXT NOT NULL DEFAULT '[]',
        spec_path TEXT,
        lease_token INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        data_json TEXT NOT NULL DEFAULT '{}')""",
    """CREATE TABLE event (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        task_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT 'khoros',
        trace_id TEXT NOT NULL DEFAULT '',
        severity TEXT NOT NULL DEFAULT 'INFO',
        data_json TEXT NOT NULL DEFAULT '{}')""",
    "CREATE INDEX event_task ON event (task_id, seq)",
    META_DDL,
    *ENGINE_DDL,
    # Khoros 5.x runs CREATE TABLE IF NOT EXISTS tasks/events (a no-op with these views), then fails on any use
    f"""CREATE VIEW tasks AS SELECT {V6_TRAP}() AS id, NULL AS title, NULL AS owner, NULL AS status,
        0 AS fencing_token, NULL AS lease_expires_at, NULL AS payload_json, 0 AS created_at, 0 AS updated_at,
        '' AS task_type, '[]' AS depends_on_json""",
    f"""CREATE VIEW events AS SELECT {V6_TRAP}() AS seq, '' AS timestamp, '' AS trace_id, '' AS sender,
        '' AS recipient, '' AS event_type, '' AS severity, '' AS payload_json""",
    f"PRAGMA user_version = {SCHEMA_VERSION}",
)
V5_TABLES = ("tasks", "events")
V3_TABLES = ("task_checkpoints", "governor_usage", "file_leases", "capability_registry", "capability_telemetry",
             "capability_dependencies", "failure_signatures", "kaizen_proposals", "governor_circuit_breaker_events")


class BoardError(Exception):
    pass


TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")  # a task id names files, branches and worktrees


def valid_id(tid: str) -> bool:
    return bool(TASK_ID.fullmatch(tid or "")) and ".." not in tid


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()[:32]


NO_BOARD = "no task board in this project yet: `khoros init` or `khoros task create` makes one"


def transaction(method):
    """Run a write method as one BEGIN IMMEDIATE transaction (nested calls join the outer one)."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._in_tx:
            return method(self, *args, **kwargs)
        if self.missing:
            raise BoardError("nothing recorded: there is no board to write to")
        if os.environ.get("KHOROS_WORKER") and self.actor != "khoros-engine":
            raise BoardError("a run engine's worker does not write the board: end by writing the result file "
                             "(.khoros/result.json; a question goes in its \"question\"), the engine does the rest")
        self.db.execute("BEGIN IMMEDIATE")
        self._in_tx = True
        committed = False
        try:
            result = method(self, *args, **kwargs)
            self._seal_pending()
            self.db.execute("COMMIT")
            committed = True
        finally:
            self._in_tx = False
            if not committed:  # the method or its COMMIT failed: nothing happened, so nothing is logged
                self._ledger_pending = []
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
        self._flush_ledger()
        return result
    return wrapper


def main_checkout(root: Path) -> Path:
    """The repository's main worktree (the first `git worktree list` entry), so that agents in linked worktrees
    share its board; `root` itself outside git, or when the main worktree has no .harness/. A run engine's worker
    has its own repository (engine.TaskRepo): the engine names the main checkout (KHOROS_MAIN_CHECKOUT), whose
    board the worker reads, read-only in its sandbox."""
    named = os.environ.get("KHOROS_MAIN_CHECKOUT", "") if os.environ.get("KHOROS_WORKER") else ""
    if named and (Path(named) / ".harness").is_dir():
        return Path(named)
    key = str(root)
    if key not in _MAIN_WORKTREE:  # a repository's main worktree never moves: asked once per process
        try:
            out = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=str(root), capture_output=True,
                                 text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            return root
        first = next((l[len("worktree "):] for l in out.splitlines() if l.startswith("worktree ")), "")
        if not first:
            return root  # not (yet) a git repository: asked again next time
        _MAIN_WORKTREE[key] = Path(first)
    main = _MAIN_WORKTREE[key]
    return main if (main / ".harness").is_dir() else root


_MAIN_WORKTREE: Dict[str, Path] = {}


def has_board(root: Path) -> bool:
    """Has the repository of `root` a task board? (An empty file, which a reader of old left behind, is none.)"""
    try:
        return (main_checkout(Path(root)) / ".harness" / "blackboard.db").stat().st_size > 0
    except OSError:
        return False


class Board:
    def __init__(self, root: Path, create: bool = True):
        """The project's board. create=False, for a command that only reads: a project without a board stays without
        one, and this is an empty board in memory (`missing`) that refuses every write."""
        harness = main_checkout(Path(root)) / ".harness"
        if not harness.is_dir():
            raise BoardError(f"no .harness/ in {root}: run `khoros init` in the project first")
        self.path = harness / "blackboard.db"
        self.missing = not create and not has_board(root)
        # isolation_level=None: no implicit transactions; write methods open their own (see `transaction`)
        self.db = sqlite3.connect(":memory:" if self.missing else str(self.path), timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self._in_tx = False
        self._ledger_pending: List[Dict[str, Any]] = []
        self._ledger: Optional[Path] = None
        self.actor = "khoros"  # the run engine writes as "khoros-engine" (for people reading the log)
        self.written: Optional[set] = None  # the run engine's own record of the events it wrote (seq numbers)
        self.db.execute("PRAGMA busy_timeout = 30000")
        if self.db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            self.db.execute("PRAGMA journal_mode = WAL")  # persistent: set once per board file
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            if board_tables(self.db) & set(V5_TABLES):
                self.db.close()
                raise BoardError(f"{self.path} is a Khoros 5 board: run `khoros migrate` to convert it (a backup is "
                                 f"kept), or use Khoros 5.x")
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:  # not created meanwhile
                    for ddl in SCHEMA:
                        self.db.execute(ddl)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        elif version == 7:
            self._step_8()
        elif version < SCHEMA_VERSION:
            self.db.close()
            raise BoardError(f"{self.path} has board schema {version} (with the approval states): run `khoros "
                             f"migrate` to convert it (a backup is kept)")
        elif version != SCHEMA_VERSION:
            self.db.close()
            raise BoardError(f"{self.path} has board schema {version}; this Khoros reads {SCHEMA_VERSION}: "
                             f"update Khoros")

    def _step_8(self) -> None:
        """v7 -> v8: the run engine's tables. Additive: no task or event changes."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("PRAGMA user_version").fetchone()[0] == 7:
                self.db.execute(META_DDL)  # a v7 board made before the meta table existed
                for ddl in ENGINE_DDL:
                    self.db.execute(ddl)
                self.db.execute("PRAGMA user_version = 8")
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # -- reads

    def get(self, tid: str) -> Dict[str, Any]:
        row = self.db.execute("SELECT * FROM task WHERE id = ?", (tid,)).fetchone()
        if row is None:
            raise BoardError(f"no task '{tid}'")
        return self._task(row)

    def list(self) -> List[Dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM task ORDER BY created_at, id").fetchall()
        return [self._task(r) for r in rows]

    def unmet_dependencies(self, tid: str) -> List[str]:
        """Dependencies that are not LANDED (a task builds on landed work only)."""
        unmet = []
        for dep in self.get(tid)["depends_on"]:
            if self._status(dep) != "LANDED":
                unmet.append(dep)
        return unmet

    def base(self) -> Optional[str]:
        """The base branch the owner recorded (khoros init, khoros migrate, khoros base set), or None."""
        row = self.db.execute("SELECT value FROM meta WHERE key = 'base'").fetchone()
        return row[0] if row else None

    def meta(self, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    # -- writes

    @transaction
    def set_meta(self, key: str, value: str, by: str) -> None:
        """A board-wide record khoros keeps (the hashes of the gate's cached results; `base` has set_base)."""
        self.db.execute("INSERT OR REPLACE INTO meta (key, value, set_by, set_at) VALUES (?, ?, ?, ?)",
                        (key, value, by, time.time()))
        self._meta_record(key, by)

    def _meta_record(self, key: str, by: str) -> None:
        from ledger import record

        self._ledger_pending.append(record("board.meta", actor=by, attrs={"key": key}))

    @transaction
    def set_base(self, branch: str, by: str) -> None:
        """Record the base branch. Only owner commands call this: which branches exist is no record (anyone can
        create a `main`)."""
        if not branch.strip():
            raise BoardError("name the base branch")
        self.db.execute("INSERT OR REPLACE INTO meta (key, value, set_by, set_at) VALUES ('base', ?, ?, ?)",
                        (branch.strip(), by, time.time()))
        self._meta_record("base", by)

    @transaction
    def create(self, tid: str, title: str, priority: str = "Q2", task_type: str = "feature",
               depends_on: Optional[List[str]] = None, files: Optional[List[str]] = None,
               criteria: Optional[List[str]] = None, spec: Optional[str] = None, draft: bool = False,
               need: Optional[str] = None, hypothesis: Optional[str] = None) -> str:
        """-> the new task's state: PENDING, or DRAFT when it has no acceptance criteria or no scope, or when
        `draft` (an agent proposed it: only the owner makes a task ready)."""
        if priority not in PRIORITIES or task_type not in TYPES:
            raise BoardError(f"priority must be one of {PRIORITIES}, type one of {TYPES}")
        if task_type == BRIEF:
            raise BoardError("a brief is made by `khoros run --mode product <brief.md>` (or --mode e2e), not by hand")
        if not valid_id(tid):
            raise BoardError(f"'{tid}' is not a task id: letters, digits, '.', '_' and '-' (no '..', at most 64), "
                             "starting with a letter or digit; it names a branch, a worktree and log files")
        payload = {"priority": priority, "task_type": task_type, "depends_on": depends_on or [],
                   "scope_files": files or [], "acceptance_criteria": criteria or []}
        if spec:
            payload["spec_path"] = spec
        payload.update({k: v.strip() for k, v in (("need", need), ("hypothesis", hypothesis)) if v and v.strip()})
        if self._status(tid) is not None:
            raise BoardError(f"task '{tid}' already exists")
        now = time.time()
        status = "PENDING" if defined(payload) and not draft else "DRAFT"
        insert_task(self.db, {"id": tid, "title": title, "status": status, "owner": None, "lease_token": 0,
                              "created_at": now, "updated_at": now}, payload)
        self._event(tid, "TASK_CREATED", {"title": title, "status": status, "type": task_type})
        return status

    @transaction
    def create_brief(self, tid: str, title: str, brief: Dict[str, Any]) -> None:
        """A product brief (RFC v6 §3.1): PENDING, for the run that made it to define. brief: {path, copy, sha256}
        (the copy in the run's folder is what the define phase reads; its digest is checked there)."""
        if not valid_id(tid) or len(tid) > 48:
            raise BoardError(f"'{tid}' is not a brief id: letters, digits, '.', '_' and '-', at most 48 (its tasks "
                             "are named <brief>-<n>)")
        if self._status(tid) is not None:
            raise BoardError(f"task '{tid}' already exists: name the brief with --id")
        payload = {"priority": "Q1", "task_type": BRIEF, "depends_on": [], "scope_files": [f".khoros/briefs/{tid}"],
                   "acceptance_criteria": ["the define phase writes a valid DRAFT batch for the brief",
                                           f"the owner accepts it: khoros spec accept {tid}"], "brief": brief}
        now = time.time()
        insert_task(self.db, {"id": tid, "title": title, "status": "PENDING", "owner": None, "lease_token": 0,
                              "created_at": now, "updated_at": now}, payload)
        self._event(tid, "TASK_CREATED", {"title": title, "status": "PENDING", "type": BRIEF,
                                          "brief": {k: brief.get(k) for k in ("path", "sha256")}})

    @transaction
    def create_batch(self, brief: str, tasks: List[Dict[str, Any]], needs: List[Dict[str, str]], notes: List[str],
                     token: int) -> List[str]:
        """The define phase's batch (product.validate_batch checked it), all DRAFT, in one transaction with the
        brief's record of it: the board never holds half a batch. Each task's criteria are marked as the define
        phase's until the owner accepts them. -> the task ids."""
        task = self._leased(brief, token)
        if task["task_type"] != BRIEF or task["status"] != "CLAIMED":
            raise BoardError(f"'{brief}' is not a claimed brief")
        if task["payload"].get("batch_tasks"):
            raise BoardError(f"'{brief}' has its batch already: a brief is defined once")
        now = time.time()
        made = []
        for t in tasks:
            if self._status(t["id"]) is not None:
                raise BoardError(f"task '{t['id']}' already exists: nothing of the batch was written")
            payload = {"priority": "Q2", "task_type": t["kind"], "depends_on": t["depends_on"],
                       "scope_files": t["scope"], "acceptance_criteria": t["criteria"], "batch": brief,
                       "criteria_by": f"define:{brief}", "define_criteria": list(t["criteria"]),
                       "need": t.get("need") or None,
                       "hypothesis": t.get("hypothesis") or None, "decisions": t.get("decisions") or [],
                       "reopens": t.get("reopens") or []}
            if t.get("prototype"):
                payload["prototype"] = {"kind": t["prototype"], "why": t.get("prototype_why") or "define",
                                        "versions": []}
            insert_task(self.db, {"id": t["id"], "title": t["title"], "status": "DRAFT", "owner": None,
                                  "lease_token": 0, "created_at": now, "updated_at": now}, payload)
            self._event(t["id"], "TASK_CREATED", {"title": t["title"], "status": "DRAFT", "type": t["kind"],
                                                  "batch": brief, "need": t.get("need") or None})
            made.append(t["id"])
        for t in tasks:  # the batch's own dependencies exist now; a cycle with the board is impossible (new ids)
            missing = [d for d in t["depends_on"] if self._status(d) is None]
            if missing:
                raise BoardError(f"{t['id']} depends on {', '.join(missing)}, which does not exist")
        self._update(brief, "CLAIMED", extra={"batch_tasks": made, "needs": needs, "define_notes": notes,
                                               "defined_at": now})
        self._event(brief, "TASK_DEFINED", {"tasks": made, "needs": [n["id"] for n in needs], "notes": notes[:20]})
        return made

    @transaction
    def record_advice(self, brief: str, advice: Dict[str, List[Dict[str, Any]]], record: Dict[str, Any],
                      token: int) -> None:
        """The advise phase's findings (product.parse_advice kept them) on the batch's tasks, each open; record:
        what the brief keeps of the phase (dropped findings and why, killed kinds)."""
        task = self._leased(brief, token)
        batch = set(task["payload"].get("batch_tasks") or [])
        now = time.time()
        for tid, items in advice.items():
            if tid not in batch:
                raise BoardError(f"'{tid}' is not in {brief}'s batch")
            t = self.get(tid)
            old = t["payload"].get("advice") or []
            new = [{**a, "id": f"A{len(old) + i}", "status": "open", "at": now, "brief": brief}
                   for i, a in enumerate(items, 1)]
            self._update(tid, t["status"], extra={"advice": [*old, *new]})
            self._event(tid, "TASK_ADVISED", {"findings": [{k: a[k] for k in ("id", "kind", "confidence")}
                                                           for a in new], "brief": brief})
        self._update(brief, task["status"], extra={"advise": record})

    @transaction
    def close_advice(self, tid: str, aid: str, status: str, reason: str, by: str) -> Dict[str, Any]:
        """The owner's decision on an advice finding: accepted or dismissed, with the reason (RFC §3.7: records,
        not gates). The kill rule counts these decisions. -> the finding."""
        if status not in ("accepted", "dismissed"):
            raise BoardError("a finding is accepted or dismissed")
        if not reason.strip():
            raise BoardError("say why (--reason)")
        task = self.get(tid)
        items = [dict(a) for a in task["payload"].get("advice") or []]
        found = next((a for a in items if a.get("id") == aid), None)
        if found is None:
            raise BoardError(f"'{tid}' has no advice finding {aid}")
        if found.get("status") != "open":
            raise BoardError(f"{tid}:{aid} is {found.get('status')} already")
        found.update(status=status, reason=reason.strip(), by=by, closed_at=time.time())
        self._update(tid, task["status"], extra={"advice": items})
        self._event(tid, "TASK_ADVICE_CLOSED", {"finding": aid, "kind": found.get("kind"), "status": status,
                                                "reason": reason.strip(), "by": by})
        return found

    @transaction
    def accept_spec(self, brief: str, by: str) -> Dict[str, Any]:
        """The owner accepts a brief's DRAFT batch (`khoros spec accept`): every DRAFT task of it becomes PENDING,
        its criteria now the owner's (criteria_by), and the brief is LANDED with its spec record and no commit
        (it never moves a branch: nothing to audit or revert). Refused while a task of the batch lacks criteria
        or scope. Dropped tasks stay dropped. A live e2e run of this brief gets the batch's PENDING tasks (readied by
        hand earlier too) in the same transaction: its engine never sees the brief LANDED without the work that
        follows, which would end the run. -> {"ready": [...], "dropped": [...]}, and "run": its id if one goes on."""
        task = self.get(brief)
        if task["task_type"] != BRIEF:
            raise BoardError(f"'{brief}' is a {task['task_type']}, not a brief")
        if task["status"] != "BLOCKED" or (task["payload"].get("blocked") or {}).get("kind") != "spec":
            raise BoardError(f"'{brief}' is {task['status']}: a brief is accepted after its define phase, while it "
                             f"waits for the owner's spec accept")
        batch = list(task["payload"].get("batch_tasks") or [])
        tasks = {tid: self.get(tid) for tid in batch}
        drafts = [tid for tid in batch if tasks[tid]["status"] == "DRAFT"]
        lacking = [f"{tid} ({' and '.join(undefined(tasks[tid]['payload']))})" for tid in drafts
                   if undefined(tasks[tid]["payload"])]
        if lacking:
            raise BoardError("a task of the batch lacks criteria or scope: " + ", ".join(lacking)
                             + " (`khoros task edit`, or `khoros task drop`)")
        if not drafts:
            raise BoardError(f"no DRAFT task is left in {brief}'s batch: drop the brief instead")
        for tid in drafts:
            _prototype_choice(tid, tasks[tid]["payload"])
        now = time.time()
        for tid in drafts:
            self._update(tid, "PENDING", extra={"criteria_by": f"spec:{brief} accepted by {by}"})
            self._event(tid, "TASK_READY", {"spec": brief, "by": by})
        spec = {"accepted_by": by, "at": now, "tasks": drafts,
                "dropped": [tid for tid in batch if tasks[tid]["status"] == "DROPPED"],
                "needs": task["payload"].get("needs") or []}
        self._write(brief, "LANDED", {**task["payload"], "spec": spec, "blocked": None, "landed_at": now,
                                      "audit": {"sampled": False, "rate": 0.0, "result": None,
                                                "why": "a brief lands no code"}}, owner=None)
        self._event(brief, "TASK_SPEC_ACCEPTED", {"tasks": drafts, "by": by})
        out = {"ready": drafts, "dropped": spec["dropped"]}
        run = self.current_run()
        ids = list((run or {}).get("data", {}).get("ids") or [])
        if run and run["mode"] == "e2e" and run["state"] in ("RUNNING", "PAUSED", "STOPPING") and brief in ids:
            more = [tid for tid in batch if tid not in ids and self._status(tid) == "PENDING"]
            self.run_set(run["id"], data={"ids": [*ids, *more]})
            out["run"] = run["id"]
        return out

    @transaction
    def judge(self, brief: str, verdict: str, note: str, by: str) -> None:
        """The owner's judgment of a brief (the P4 decision rule, RFC v6 §5): did define and advice help?"""
        if verdict not in ("helped", "not"):
            raise BoardError("the judgment is helped or not")
        task = self.get(brief)
        if task["task_type"] != BRIEF or task["status"] != "LANDED":
            raise BoardError(f"'{brief}' is not an accepted brief")
        record = {"verdict": verdict, "note": note.strip(), "by": by, "at": time.time()}
        self._update(brief, "LANDED", extra={"judgment": record})
        self._event(brief, "TASK_JUDGED", {"verdict": verdict, "note": note.strip(), "by": by})

    # -- prototypes (RFC v6 §3.8; prototype.py): records on the task's payload["prototype"]; the versions
    # themselves are git trees under refs/khoros/prototypes/<task>, written by the engine before it records them

    def _proto(self, tid: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        task = self.get(tid)
        p = dict(task["payload"].get("prototype") or {})
        return task, p

    def _batch_brief(self, task: Dict[str, Any]) -> Dict[str, Any]:
        brief = task["payload"].get("batch")
        if not brief or self._status(brief) is None:
            raise BoardError(f"'{task['id']}' is not a task of a brief's batch: prototypes are made in a brief's "
                             f"product phases")
        return self.get(brief)

    @transaction
    def set_prototype(self, tid: str, kind: str, why: str, by: str) -> None:
        """Ask for a prototype of a batch task (a kind of prototype.KINDS) or waive it ("none"; a triggered task
        then needs no chosen version). The owner's (`khoros prototype set`), on a DRAFT task."""
        from prototype import KINDS

        task, p = self._proto(tid)
        if task["status"] != "DRAFT":
            raise BoardError(f"'{tid}' is {task['status']}: a prototype is set on a DRAFT task, before the spec is "
                             f"accepted")
        if kind not in (*KINDS, "none"):
            raise BoardError(f"the prototype kind is one of {', '.join(KINDS)}, or none")
        if kind != "none":
            self._batch_brief(task)
        if kind == "none" and p.get("kind") in (None, "none"):
            return
        p.update(kind=kind, why=why, set_by=by, set_at=time.time())
        p.setdefault("versions", [])
        self._update(tid, task["status"], extra={"prototype": p})
        self._event(tid, "TASK_PROTOTYPE_SET", {"kind": kind, "why": why, "by": by})

    @transaction
    def record_prototype(self, brief: str, tid: str, versions: List[Dict[str, Any]], failure: str,
                         token: int) -> None:
        """A prototype round's result, from the engine holding the brief's lease: the new versions (already in
        git) appended, never replacing one, or why the round failed. A revision request is closed either way."""
        b = self._leased(brief, token)
        task, p = self._proto(tid)
        if task["payload"].get("batch") != brief or b["status"] != "CLAIMED":
            raise BoardError(f"'{tid}' is not in the claimed brief {brief}'s batch")
        old = list(p.get("versions") or [])
        have = {v["version"] for v in old}
        if any(v["version"] in have for v in versions):
            raise BoardError(f"a version of {tid} exists already: versions are never replaced")
        p.update(versions=[*old, *versions], revise=None, rounds=int(p.get("rounds") or 0) + 1,
                 last_failure=failure or None)
        self._update(tid, task["status"], extra={"prototype": p})
        self._event(tid, "TASK_PROTOTYPED", {"brief": brief, "versions": [v["version"] for v in versions],
                                             **({"failure": failure} if failure else {})})

    @transaction
    def prototype_feedback(self, tid: str, source: str, text: str, version: Optional[str], by: str) -> None:
        """Feedback on a task's prototype, tagged by its source (the owner, a co-owner, a user): owner content,
        recorded by the owner (`khoros prototype feedback`)."""
        from prototype import LIMITS

        task, p = self._proto(tid)
        if not p.get("versions"):
            raise BoardError(f"'{tid}' has no prototype version to give feedback on")
        if version and version not in {v["version"] for v in p["versions"]}:
            raise BoardError(f"'{tid}' has no version {version}")
        if not source.strip() or not text.strip():
            raise BoardError("say who it is from (--from) and what they said")
        item = {"source": source.strip()[:80], "text": text.strip()[:LIMITS["feedback"]], "version": version or None,
                "by": by, "at": time.time()}
        p["feedback"] = [*(p.get("feedback") or []), item]
        self._update(tid, task["status"], extra={"prototype": p})
        self._event(tid, "TASK_PROTOTYPE_FEEDBACK", {k: item[k] for k in ("source", "version", "by")})

    @transaction
    def prototype_revise(self, tid: str, parent: str, by: str) -> str:
        """The owner asks for one more version of a task's prototype, from `parent`, with the feedback so far: the
        brief waiting for its spec is PENDING again, so the next product (or the waiting e2e) run makes it.
        -> the brief."""
        task, p = self._proto(tid)
        b = self._batch_brief(task)
        if task["status"] != "DRAFT" or p.get("kind") in (None, "none"):
            raise BoardError(f"'{tid}' is not a DRAFT task with a prototype")
        have = [v["version"] for v in p.get("versions") or []]
        if (parent or have) and parent not in have:
            raise BoardError(f"'{tid}' has no version {parent or '(none named)'}")
        waiting = b["status"] == "BLOCKED" and (b["payload"].get("blocked") or {}).get("kind") == "spec"
        if not waiting and b["status"] != "PENDING":
            raise BoardError(f"its brief {b['id']} is {b['status']}: a revision is asked while the brief waits for "
                             f"its spec")
        p["revise"] = {"from": parent, "by": by, "at": time.time()}
        self._update(tid, task["status"], extra={"prototype": p})
        self._event(tid, "TASK_PROTOTYPE_REVISE", {"from": parent, "by": by})
        if waiting:
            self._write(b["id"], "PENDING", {**b["payload"], "blocked": None}, owner=None)
            self._event(b["id"], "TASK_REOPENED", {"why": f"a prototype revision of {tid}", "by": by})
        return b["id"]

    @transaction
    def prototype_choose(self, tid: str, version: str, inventory: List[Dict[str, Any]], by: str) -> None:
        """The owner's product decision (RFC §3.8): the version the work follows. Needs acceptance criteria and a
        screen inventory (from the version, or the owner's), which is written into the task: the implementer
        tests each screen."""
        task, p = self._proto(tid)
        if task["status"] not in ("DRAFT", "PENDING"):
            raise BoardError(f"'{tid}' is {task['status']}: a version is chosen before the work starts")
        if version not in {v["version"] for v in p.get("versions") or []}:
            raise BoardError(f"'{tid}' has no version {version}")
        if not task["payload"].get("acceptance_criteria"):
            raise BoardError(f"'{tid}' has no acceptance criteria: add them first (`khoros task edit {tid}`)")
        if p.get("kind") == "ux" and not inventory:
            raise BoardError(f"{version} has no screen inventory: give one (--inventory file.json)")
        p["chosen"] = {"version": version, "by": by, "at": time.time()}
        self._update(tid, task["status"], extra={"prototype": p, "inventory": inventory})
        self._event(tid, "TASK_PROTOTYPE_CHOSEN", {"version": version, "screens": [s["id"] for s in inventory],
                                                   "by": by})

    @transaction
    def prototype_judge(self, tid: str, verdict: str, note: str, by: str) -> None:
        """The owner's judgment of a landed UI feature built from a chosen prototype (the P5 decision rule)."""
        if verdict not in ("helped", "not"):
            raise BoardError("the judgment is helped or not")
        task, p = self._proto(tid)
        if task["status"] != "LANDED" or not p.get("chosen"):
            raise BoardError(f"'{tid}' is not a landed task built from a chosen prototype")
        p["judgment"] = {"verdict": verdict, "note": note.strip(), "by": by, "at": time.time()}
        self._update(tid, "LANDED", extra={"prototype": p})
        self._event(tid, "TASK_PROTOTYPE_JUDGED", {"verdict": verdict, "note": note.strip(), "by": by})

    @transaction
    def record_screenshots(self, tid: str, record: Dict[str, Any]) -> None:
        """The screenshots the project's command took of a landed UI task (or why it could not)."""
        task, p = self._proto(tid)
        p["screenshots"] = [*(p.get("screenshots") or []), record][-20:]
        self._update(tid, task["status"], extra={"prototype": p})
        self._event(tid, "TASK_SCREENSHOTS", {"commit": record.get("commit"), "shots": len(record.get("shots") or []),
                                              **({"error": record["error"]} if record.get("error") else {})})

    @transaction
    def accept_baseline(self, tid: str, replace: bool, by: str) -> List[str]:
        """The owner accepts the task's latest screenshots: the first accepted shot of a screen becomes its visual
        baseline (replace: the latest becomes it). -> the screens whose baseline is set now."""
        task, p = self._proto(tid)
        sets = [x for x in p.get("screenshots") or [] if x.get("shots")]
        if not sets:
            raise BoardError(f"'{tid}' has no screenshots")
        base = dict(p.get("baseline") or {})
        latest = sets[-1]
        now = time.time()
        set_now = []
        for shot in latest["shots"]:
            if replace or shot["name"] not in base:
                base[shot["name"]] = {**shot, "commit": latest.get("commit"), "by": by, "at": now}
                set_now.append(shot["name"])
        p["baseline"] = base
        self._update(tid, task["status"], extra={"prototype": p})
        self._event(tid, "TASK_BASELINE", {"screens": set_now, "by": by, "commit": latest.get("commit")})
        return set_now

    @transaction
    def ready(self, tid: str) -> None:
        """DRAFT -> PENDING, only with acceptance criteria and scope: workers claim defined work only."""
        task = self.get(tid)
        if task["status"] != "DRAFT":
            raise BoardError(f"'{tid}' is {task['status']}, not DRAFT")
        missing = undefined(task["payload"])
        if missing:
            raise BoardError(f"'{tid}' has no {' and no '.join(missing)}: add them with `khoros task edit {tid}`")
        _prototype_choice(tid, task["payload"])
        extra = {"criteria_by": "owner: task ready"} if str(task["payload"].get("criteria_by") or "").startswith(
            "define:") else {}
        self._update(tid, "PENDING", extra=extra)
        self._event(tid, "TASK_READY", {})

    @transaction
    def claim(self, tid: str, worker: str, commit: str = "", definition: Optional[Dict[str, Any]] = None,
              lease: Optional[Dict[str, Any]] = None) -> int:
        """-> the claim's lease token: the engine's later transitions of this task name it (compare-and-swap), so a
        stale worker or engine cannot move it. lease: the run engine's lease row {run_id, phase, attempt}, written
        in the same transaction, so no claim of a run exists without its lease."""
        task = self.get(tid)
        if task["status"] == "DRAFT":
            raise BoardError(f"'{tid}' is a DRAFT: it needs {' and '.join(undefined(task['payload'])) or 'to be made ready'}"
                             f" (`khoros task edit {tid}`, then `khoros task ready {tid}`)")
        if task["status"] != "PENDING":
            raise BoardError(f"'{tid}' is {task['status']}, not PENDING")
        if undefined(task["payload"]):
            raise BoardError(f"'{tid}' has no {' and no '.join(undefined(task['payload']))}: a worker claims defined "
                             f"work only (`khoros task edit {tid}`)")
        _prototype_choice(tid, task["payload"])
        unmet = self.unmet_dependencies(tid)
        dropped = [d for d in unmet if self._status(d) == "DROPPED"]
        if dropped:
            raise BoardError(f"'{tid}' depends on dropped task(s): {', '.join(dropped)}. Drop it too, or create "
                             f"a replacement without that dependency (`khoros task drop {tid} --replaced-by <new id>`)")
        if unmet:
            raise BoardError(f"'{tid}' depends on task(s) not landed: "
                             + ", ".join(f"{d} ({self._status(d) or 'missing'})" for d in unmet))
        others = [t["id"] for t in self.list() if t["status"] == "CLAIMED" and t["owner"] == worker]
        if others:
            raise BoardError(f"{worker} already has {', '.join(others)} claimed: finish or release it first")
        extra = {"claimed_commit": commit, "claimed_at": time.time(), "claimed_definition": definition}
        self._update(tid, "CLAIMED", owner=worker, extra=extra, bump_token=True)
        self._event(tid, "TASK_CLAIMED", {"worker": worker, "commit": commit})
        token = self.get(tid)["lease_token"]
        if lease is not None:
            self.lease_set(tid, lease["run_id"], token, lease.get("phase") or "setup", int(lease.get("attempt") or 1))
        return token

    @transaction
    def retake(self, tid: str, worker: str, lease: Dict[str, Any]) -> int:
        """A SUBMITTED task whose landing a run's end cut short, taken by a lane again: a new lease, the submitted
        work as it is. -> the lease token."""
        task = self.get(tid)
        if task["status"] != "SUBMITTED" or (task["payload"].get("owner_wait") or {}).get("reasons"):
            raise BoardError(f"'{tid}' is {task['status']}: no landing of it was cut short")
        self._update(tid, "SUBMITTED", owner=worker, bump_token=True)
        token = self.get(tid)["lease_token"]
        self.lease_set(tid, lease["run_id"], token, lease["phase"], int(lease["attempt"]))
        return token

    @transaction
    def submit(self, tid: str, summary: str, verification: Dict[str, Any], result: Optional[Dict[str, Any]] = None,
               risk_lift: Optional[List[str]] = None, token: Optional[int] = None) -> bool:
        """Submit verified work for landing; returns True when it replaces an earlier submit that did not land
        (the worker fixed what the landing or the owner found). result: the worker's result file (honesty answer,
        declared test changes); risk_lift: why the gate lifted the task's risk (a declared test change, a "yes"),
        kept with every earlier reason (the tier at submit reads it: risk.diff_tier)."""
        task = self._leased(tid, token)
        if task["status"] not in ("CLAIMED", "SUBMITTED"):
            raise BoardError(f"'{tid}' is {task['status']}, not CLAIMED or SUBMITTED")
        resubmit = task["status"] == "SUBMITTED"
        lifted = list(dict.fromkeys([*(task["payload"].get("risk_lift") or []), *(risk_lift or [])]))
        extra: Dict[str, Any] = {"last_result": {"summary": summary, "verification": verification,
                                                 **({"result": result} if result is not None else {})},
                                 "submitted_at": time.time(), "owner_wait": None, "risk_lift": lifted}
        if resubmit and task["payload"].get("last_result"):
            extra["previous_results"] = [*(task["payload"].get("previous_results") or []),
                                         task["payload"]["last_result"]]
        self._update(tid, "SUBMITTED", extra=extra)
        self._event(tid, "TASK_RESUBMITTED" if resubmit else "TASK_SUBMITTED",
                    {"summary": summary, "verification": verification,
                     **({"risk_lift": risk_lift} if risk_lift else {})})
        return resubmit

    @transaction
    def block(self, tid: str, reason: str, kind: str, by: str, question: str = "", token: Optional[int] = None) -> None:
        """CLAIMED or SUBMITTED -> BLOCKED. kind: "question" (the worker asks the owner: a legitimate exit), or the
        gate's: "incomplete", "untested", "honesty"; or the run engine's: "budget", "attempts", "spike", ... The owner
        answers with `khoros answer`. token: the engine's lease (compare-and-swap)."""
        task = self._leased(tid, token)
        if task["status"] not in ("CLAIMED", "SUBMITTED"):
            raise BoardError(f"'{tid}' is {task['status']}, not CLAIMED or SUBMITTED")
        if kind == "question" and not question.strip():
            raise BoardError("say what you need to know (--question)")
        record = {"at": time.time(), "by": by, "kind": kind, "reason": reason.strip(),
                  "question": question.strip() or None, "from": task["status"]}
        self._update(tid, "BLOCKED", extra={"blocked": record, "owner_wait": None})
        self._event(tid, "TASK_BLOCKED", {"kind": kind, "reason": reason.strip(), "by": by,
                                          **({"question": question.strip()} if question.strip() else {})})

    @transaction
    def tampered(self, tid: str, reason: str, by: str, token: int) -> None:
        """The run engine found the task's row moved by someone else during its worker's phase (a worker writing
        the board around it): BLOCKED as harness_tampering from whatever state that write left, while the
        engine's lease still holds. The owner answers."""
        task = self._leased(tid, token)
        record = {"at": time.time(), "by": by, "kind": "harness_tampering", "reason": reason.strip(),
                  "question": None, "from": task["status"]}
        self._update(tid, "BLOCKED", extra={"blocked": record, "owner_wait": None})
        self._event(tid, "TASK_BLOCKED", {"kind": "harness_tampering", "reason": reason.strip(), "by": by,
                                          "from": task["status"]})

    @transaction
    def answer(self, tid: str, text: str, by: str) -> str:
        """The owner's answer to a BLOCKED task: PENDING again (DRAFT when it lacks criteria or scope), with the
        answer and the block on the task, a full set of attempts, and a further budget when that ran out (_afresh).
        -> the new state."""
        task = self.get(tid)
        if task["status"] != "BLOCKED":
            raise BoardError(f"'{tid}' is {task['status']}, not BLOCKED")
        if not text.strip():
            raise BoardError("say what the answer is")
        blocked = task["payload"].get("blocked") or {}
        if blocked.get("kind") == "spec":
            raise BoardError(f"'{tid}' waits for `khoros spec accept {tid}` (edit or drop tasks of its batch first), "
                             f"or `khoros task drop {tid}` to drop it with its DRAFT tasks")
        answers = [*(task["payload"].get("answers") or []),
                   {"at": time.time(), "by": by, "text": text.strip(), "block": blocked}]
        failed = (task["payload"].get("engine") or {}).get("failed_attempts")
        if failed:  # the count starts again (_afresh): what it was stays with the answer
            answers[-1]["failed_attempts"] = failed
        status = "PENDING" if defined(task["payload"]) else "DRAFT"
        self._write(tid, status, {**_afresh(task), "answers": answers, "blocked": None}, owner=None)
        self._event(tid, "TASK_ANSWERED", {"text": text.strip(), "by": by, "kind": blocked.get("kind"),
                                           "status": status})
        return status

    @transaction
    def land(self, tid: str, record: Dict[str, Any], audit: Dict[str, Any], recorded: bool = False) -> None:
        """SUBMITTED -> LANDED: the submitted commit was merged into the target branch, verified there, and the
        branch moved. record: {commit, merge, onto, branch, verification, confirmed_by?}; audit: draw_audit's.
        recorded: the landing is in payload["landings"] already (a Khoros 5 landing that reached main later)."""
        task = self.get(tid)
        if task["status"] != "SUBMITTED":
            raise BoardError(f"'{tid}' is {task['status']}, not SUBMITTED")
        landings = task["payload"].get("landings") or []
        if not recorded:
            landings = [*landings, {**record, "at": time.time(), "reverted": None}]
        self._update(tid, "LANDED", extra={"landings": landings, "land_failure": None, "owner_wait": None,
                                           "landing_intent": None, "landed_at": time.time(), "audit": audit})
        self._event(tid, "TASK_LANDED", {**{k: record.get(k) for k in ("commit", "merge", "onto", "branch")},
                                         "done": True, "audit": audit["sampled"],
                                         **({"confirmed_by": record["confirmed_by"]}
                                            if record.get("confirmed_by") else {})})

    @transaction
    def intend_landing(self, tid: str, record: Dict[str, Any]) -> None:
        """The landing khoros is about to make, written before it moves the branch: its verified merge, the gate's
        verification, the floor's reasons and the owner's confirmation. A process that dies before `land` leaves
        this; recovery records a landing only when the branch holds exactly this merge."""
        task = self.get(tid)
        if task["status"] != "SUBMITTED":
            raise BoardError(f"'{tid}' is {task['status']}, not SUBMITTED")
        now = ((task["payload"].get("last_result") or {}).get("verification") or {}).get("commit") or ""
        if now != record.get("commit"):  # checked in this transaction: a resubmit since the verification
            raise BoardError(f"'{tid}' was resubmitted ({now[:12]}) while {str(record.get('commit'))[:12]} was "
                             "verified for landing: nothing landed")
        self._update(tid, "SUBMITTED", extra={"landing_intent": {**record, "at": time.time()}})
        self._event(tid, "TASK_LANDING_INTENT", {k: record.get(k) for k in ("commit", "merge", "onto", "branch")})

    @transaction
    def land_failed(self, tid: str, reason: str, token: Optional[int] = None) -> None:
        """The landing did not happen (conflict, red merge, a branch that moved): the task stays SUBMITTED."""
        task = self._leased(tid, token)
        if task["status"] != "SUBMITTED":
            raise BoardError(f"'{tid}' is {task['status']}, not SUBMITTED")
        self._update(tid, "SUBMITTED", extra={"land_failure": {"at": time.time(), "reason": reason},
                                              "landing_intent": None})
        self._event(tid, "TASK_LAND_FAILED", {"reason": reason})

    @transaction
    def wait_for_owner(self, tid: str, reasons: List[str], record: Dict[str, Any]) -> bool:
        """A verified landing that the owner floor holds: the task stays SUBMITTED until `khoros land --confirm`.
        record: the verified merge {commit, merge, onto, start, branch, verification}. False when it was
        recorded already (the same merge and reasons)."""
        task = self.get(tid)
        if task["status"] != "SUBMITTED":
            raise BoardError(f"'{tid}' is {task['status']}, not SUBMITTED")
        old = task["payload"].get("owner_wait") or {}
        if old.get("merge") == record.get("merge") and old.get("reasons") == reasons \
                and old.get("config") == record.get("config"):
            return False
        self._update(tid, "SUBMITTED", extra={"owner_wait": {**record, "reasons": reasons, "at": time.time()},
                                              "land_failure": None})
        self._event(tid, "TASK_WAITS_FOR_OWNER", {"reasons": reasons, "merge": record.get("merge"),
                                                  "commit": record.get("commit")})
        return True

    @transaction
    def confirm_owner(self, tid: str, by: str, commit: str, merge: str) -> None:
        """The owner confirmed a landing the floor holds (typed at a terminal); the landing follows. commit, merge:
        the held landing the owner was shown; refused when it is not the one held now (a resubmit in between)."""
        task = self.get(tid)
        wait = task["payload"].get("owner_wait") or {}
        if task["status"] != "SUBMITTED" or not wait.get("reasons"):
            raise BoardError(f"'{tid}' does not wait for the owner")
        if (wait.get("commit"), wait.get("merge")) != (commit, merge):
            raise BoardError(f"'{tid}' changed while it was shown (now {str(wait.get('commit'))[:12]} merged as "
                             f"{str(wait.get('merge'))[:12]}): nothing confirmed; run the command again to see it")
        self._update(tid, "SUBMITTED", extra={"owner_wait": {**wait, "confirmed_by": by,
                                                             "confirmed_at": time.time()}})
        self._event(tid, "TASK_OWNER_CONFIRMED", {"by": by, "reasons": wait["reasons"], "commit": wait.get("commit")})

    @transaction
    def intend_revert(self, tid: str, record: Optional[Dict[str, Any]]) -> None:
        """The revert khoros is about to make, written on the task it reverts before the branch moves: the group,
        each landing's revert commit, the verified tip, the reason. Recovery records the revert only when the
        branch holds exactly that tip. None: cleared (the revert did not happen)."""
        task = self.get(tid)
        if task["status"] != "LANDED":
            raise BoardError(f"'{tid}' is {task['status']}, not LANDED")
        self._update(tid, "LANDED", extra={"revert_intent": {**record, "at": time.time()} if record else None})
        self._event(tid, "TASK_REVERT_INTENT", {k: (record or {}).get(k) for k in ("new", "old", "branch")})

    @transaction
    def mark_reverted(self, tid: str, reverts: Dict[str, str], reason: str, by: str,
                      collateral_of: str = "") -> None:
        """LANDED -> REVERTED. reverts: landing merge -> the commit on the target branch that reverted it;
        collateral_of: the task whose revert took this dependent along."""
        task = self.get(tid)
        if task["status"] != "LANDED":
            raise BoardError(f"'{tid}' is {task['status']}, not LANDED")
        landings = [{**l, "reverted": reverts.get(l.get("merge")) or l.get("reverted")}
                    for l in task["payload"].get("landings") or []]
        record = {"at": time.time(), "by": by, "reason": reason, "reverts": reverts,
                  "collateral_of": collateral_of or None}
        self._update(tid, "REVERTED", extra={"landings": landings, "reverted": record, "revert_intent": None,
                                             "revert_history": [*(task["payload"].get("revert_history") or []),
                                                                record]})
        self._event(tid, "TASK_REVERTED", {"reverted": reverts, "reason": reason, "by": by,
                                           "collateral_of": collateral_of or None})

    @transaction
    def audit(self, tid: str, verdict: str, note: str, by: str) -> Dict[str, Any]:
        """The owner's audit of a landed task (sampled or not). Never blocks anything; -> the audit record."""
        if verdict not in ("ok", "defect"):
            raise BoardError("the verdict is ok or defect")
        task = self.get(tid)
        if task["task_type"] == BRIEF:
            raise BoardError(f"'{tid}' is a brief: it landed no code (judge it: `khoros spec judge {tid}`)")
        if not task["payload"].get("landings") and task["status"] not in ("LANDED", "REVERTED"):
            raise BoardError(f"'{tid}' never landed: there is nothing to audit")
        audit = dict(task["payload"].get("audit") or {"sampled": False})
        audit["result"] = {"verdict": verdict, "note": note, "by": by, "at": time.time()}
        self._update(tid, task["status"], extra={"audit": audit})
        self._event(tid, "TASK_AUDITED", {"verdict": verdict, "note": note, "by": by,
                                          "sampled": bool(audit.get("sampled"))})
        return audit

    @transaction
    def defect(self, tid: str, note: str, by: str) -> None:
        """A defect the owner found in use, in work this task landed (counted as an escaped defect)."""
        task = self.get(tid)  # a LANDED task may have no landing record: done before Khoros 6
        if not task["payload"].get("landings") and task["status"] not in ("LANDED", "REVERTED"):
            raise BoardError(f"'{tid}' never landed: a defect belongs to the task whose landing brought it")
        if not note.strip():
            raise BoardError("say what is wrong")
        defects = [*(task["payload"].get("defects") or []), {"at": time.time(), "by": by, "note": note.strip()}]
        self._update(tid, task["status"], extra={"defects": defects})
        self._event(tid, "TASK_DEFECT", {"note": note.strip(), "by": by})

    @transaction
    def release(self, tid: str, note: str = "", token: Optional[int] = None,
                extra: Optional[Dict[str, Any]] = None) -> None:
        """Back to PENDING. The note says why (a skipped task's reason) and stays on the task. token: the engine's
        lease; extra: what the engine keeps on the task (its attempts, the handoff note for the next one)."""
        task = self._leased(tid, token)
        if task["status"] != "CLAIMED":
            raise BoardError(f"'{tid}' is {task['status']}, not CLAIMED")
        payload = {**task["payload"], **(extra or {})}
        if note:
            payload = {**payload, "release_notes": [*(payload.get("release_notes") or []),
                                                    {"at": time.time(), "by": task["owner"], "text": note}]}
        self._write(tid, "PENDING", payload, owner=None)
        self._event(tid, "TASK_RELEASED", {"note": note} if note else {})

    @transaction
    def drop(self, tid: str, reason: str, by: str, replaced_by: str = "") -> None:
        """A PENDING or DRAFT task that is no longer wanted. Claimed work is released first, and submitted work
        lands or is resubmitted, so nothing done or landed is dropped."""
        task = self.get(tid)
        brief = task["task_type"] == BRIEF and task["status"] == "BLOCKED"  # a brief nobody works on
        if task["status"] not in ("PENDING", "DRAFT", "PARKED") and not brief:
            raise BoardError(f"'{tid}' is {task['status']}, not PENDING, PARKED or DRAFT: only a task nobody is "
                             "working on can be dropped (release a claimed task first)")
        if not reason.strip():
            raise BoardError("say why the task is dropped (--reason)")
        for sub in (task["payload"].get("batch_tasks") or []) if task["task_type"] == BRIEF else []:
            if self._status(sub) == "DRAFT":  # its batch goes with it; tasks the owner readied stay
                self.drop(sub, f"its brief {tid} was dropped: {reason.strip()}", by)
        if replaced_by:
            if replaced_by == tid:
                raise BoardError("a task cannot replace itself")
            self.get(replaced_by)  # must exist
        record = {"at": time.time(), "by": by, "reason": reason.strip(), "replaced_by": replaced_by or None}
        self._update(tid, "DROPPED", extra={"dropped": record})
        self._event(tid, "TASK_DROPPED", record)

    @transaction
    def restore(self, tid: str) -> str:
        """Reopen a DROPPED, REVERTED or BLOCKED task: PENDING (DRAFT when it lacks criteria or scope); its
        history stays on it. -> the new state."""
        task = self.get(tid)
        if task["status"] not in REOPENABLE:
            raise BoardError(f"'{tid}' is {task['status']}, not one of {', '.join(REOPENABLE)}")
        if task["task_type"] == BRIEF and task["status"] == "DROPPED" and task["payload"].get("batch_tasks"):
            raise BoardError(f"'{tid}' has its batch already: a new brief defines again (`khoros run --mode "
                             f"product <brief.md> --id <new id>`)")
        status = "PENDING" if defined(task["payload"]) else "DRAFT"
        extra: Dict[str, Any] = {}
        if task["status"] == "DROPPED":
            extra = {"dropped": None, "drop_history": [*(task["payload"].get("drop_history") or []),
                                                       task["payload"].get("dropped")]}
        self._write(tid, status, {**_afresh(task), **extra}, owner=None)
        self._event(tid, "TASK_RESTORED", {"from": task["status"], "status": status})
        return status

    @transaction
    def edit(self, tid: str, title: Optional[str] = None, priority: Optional[str] = None,
             task_type: Optional[str] = None, depends_on: Optional[List[str]] = None,
             files: Optional[List[str]] = None, criteria: Optional[List[str]] = None,
             spec: Optional[str] = None, need: Optional[str] = None,
             hypothesis: Optional[str] = None) -> Dict[str, Any]:
        """Change a PENDING or DRAFT task's definition; returns {field: [old, new]} for what changed. Work in
        progress is not redefined under the worker: release a claimed task first. A PENDING task whose criteria
        or scope are emptied becomes a DRAFT; a DRAFT becomes PENDING only through `ready`."""
        task = self.get(tid)
        if task["status"] not in ("PENDING", "DRAFT"):
            raise BoardError(f"'{tid}' is {task['status']}, not PENDING or DRAFT: only a task nobody is working on "
                             "can be edited (release a claimed task first)")
        if priority is not None and priority not in PRIORITIES:
            raise BoardError(f"priority must be one of {PRIORITIES}")
        if task_type is not None and (task_type not in TYPES or (task_type == BRIEF) != (task["task_type"] == BRIEF)):
            raise BoardError(f"type must be one of {', '.join(x for x in TYPES if x != BRIEF)} (a brief stays one)")
        payload = task["payload"]
        changes: Dict[str, Any] = {}
        extra: Dict[str, Any] = {}

        def change(field, old, new, key=None):
            if new is not None and new != old:
                changes[field] = [old, new]
                extra[key or field] = new

        if depends_on is not None:
            for dep in depends_on:
                if dep == tid:
                    raise BoardError("a task cannot depend on itself")
                if self._status(dep) is None:
                    raise BoardError(f"no task '{dep}' to depend on")
            cycle = self._cycle(tid, depends_on)
            if cycle:
                raise BoardError(f"that would make a dependency cycle: {' -> '.join(cycle)}")
        change("priority", payload.get("priority", "Q2"), priority)
        change("task_type", task["task_type"], task_type)
        change("depends_on", task["depends_on"], depends_on)
        change("scope_files", payload.get("scope_files") or [], files)
        change("acceptance_criteria", payload.get("acceptance_criteria") or [], criteria)
        change("spec_path", payload.get("spec_path"), spec)
        change("need", payload.get("need"), (need.strip() or None) if need is not None else None)
        if need is not None and not need.strip() and payload.get("need"):
            changes["need"], extra["need"] = [payload.get("need"), None], None
        change("hypothesis", payload.get("hypothesis"), hypothesis.strip() if hypothesis is not None else None)
        if "acceptance_criteria" in changes:  # the owner's own words now (provenance, RFC v6 §3.1)
            extra["criteria_by"] = "owner"
        if title is not None and title.strip() and title != task["title"]:
            changes["title"] = [task["title"], title]
        if not changes:
            return {}
        status = task["status"]
        if status == "PENDING" and {"scope_files", "acceptance_criteria"} & set(changes) \
                and not defined({**payload, **extra}):
            status = "DRAFT"
            changes["status"] = ["PENDING", "DRAFT"]
        self._write(tid, status, {**payload, **extra}, title=title if "title" in changes else None)
        self._event(tid, "TASK_EDITED", {"changes": changes})
        return changes

    @transaction
    def park(self, tid: str, reason: str, waits_for: List[str]) -> None:
        """PENDING -> PARKED: a run leaves a task whose dependencies wait for the owner (BLOCKED or PARKED
        themselves) and goes on with independent work (RFC v6 §3.5)."""
        task = self.get(tid)
        if task["status"] != "PENDING":
            raise BoardError(f"'{tid}' is {task['status']}, not PENDING")
        self._update(tid, "PARKED", extra={"parked": {"at": time.time(), "reason": reason, "waits_for": waits_for}})
        self._event(tid, "TASK_PARKED", {"reason": reason, "waits_for": waits_for})

    @transaction
    def unpark(self, tid: str) -> None:
        task = self.get(tid)
        if task["status"] != "PARKED":
            raise BoardError(f"'{tid}' is {task['status']}, not PARKED")
        self._update(tid, "PENDING", extra={"parked": None})
        self._event(tid, "TASK_UNPARKED", {})

    def parking(self) -> Tuple[Dict[str, List[str]], List[str]]:
        """-> ({PENDING task: the BLOCKED or PARKED dependencies it waits for}, [PARKED tasks free to go again])."""
        tasks = {t["id"]: t for t in self.list()}
        stuck = {tid for tid, t in tasks.items() if t["status"] in ("BLOCKED", "PARKED")}
        park = {tid: [d for d in t["depends_on"] if d in stuck] for tid, t in tasks.items()
                if t["status"] == "PENDING"}
        free = [tid for tid, t in tasks.items() if t["status"] == "PARKED"
                and not any(d in stuck for d in t["depends_on"])]
        return {k: v for k, v in park.items() if v}, free

    def unpark_free(self) -> List[str]:
        """Unpark every PARKED task none of whose dependencies waits for the owner any more (the owner answered)."""
        out = []
        while True:
            _, free = self.parking()
            if not free:
                return out
            for tid in free:
                self.unpark(tid)
                out.append(tid)

    # -- the run engine's records (engine.py): no task events, so heartbeats do not flood the ledger

    @transaction
    def run_start(self, run_id: str, mode: str, pid: int, version: str, data: Dict[str, Any]) -> None:
        live = self.db.execute("SELECT id FROM run WHERE state IN ('RUNNING', 'PAUSED', 'STOPPING')").fetchone()
        if live:
            raise BoardError(f"run {live['id']} is not finished: `khoros run status`, `khoros run stop`")
        now = time.time()
        self.db.execute("INSERT INTO run (id, mode, state, pid, plugin_version, started_at, updated_at, data_json) "
                        "VALUES (?, ?, 'RUNNING', ?, ?, ?, ?, ?)", (run_id, mode, pid, version, now, now,
                                                                     json.dumps(data)))

    @transaction
    def run_set(self, run_id: str, expect: Optional[Tuple[str, ...]] = None, **fields: Any) -> bool:
        """Change a run's state, reason, pid or data (data: merged). expect: only from these states (a stop the
        owner asked for is never undone by the engine). -> False when the run was not in them."""
        row = self.db.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise BoardError(f"no run '{run_id}'")
        if expect and row["state"] not in expect:
            return False
        sets, vals = ["updated_at = ?"], [time.time()]
        for key in ("state", "reason", "pid", "plugin_version"):
            if key in fields:
                sets.append(f"{key} = ?")
                vals.append(fields[key])
        if "data" in fields:
            sets.append("data_json = ?")
            vals.append(json.dumps({**_loads(row["data_json"], {}), **fields["data"]}))
        self.db.execute(f"UPDATE run SET {', '.join(sets)} WHERE id = ?", (*vals, run_id))  # names: constants
        return True

    def runs(self) -> List[Dict[str, Any]]:
        return [{**dict(r), "data": _loads(r["data_json"], {})}
                for r in self.db.execute("SELECT * FROM run ORDER BY started_at DESC")]

    def current_run(self) -> Optional[Dict[str, Any]]:
        runs = self.runs()
        return runs[0] if runs else None

    @transaction
    def lease_set(self, tid: str, run_id: str, token: int, phase: str, attempt: int, pid: Optional[int] = None,
                  worktree: str = "", data: Optional[Dict[str, Any]] = None) -> None:
        if self._status(tid) is None:
            raise BoardError(f"no task '{tid}'")
        self.db.execute("INSERT OR REPLACE INTO lease (task_id, run_id, token, phase, attempt, pid, worktree, "
                        "started_at, data_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (tid, run_id, token, phase, attempt, pid, worktree, time.time(), json.dumps(data or {})))

    @transaction
    def lease_drop(self, tid: str) -> None:
        self.db.execute("DELETE FROM lease WHERE task_id = ?", (tid,))
        self.db.execute("DELETE FROM heartbeat WHERE owner = ?", (tid,))

    def leases(self) -> List[Dict[str, Any]]:
        return [{**dict(r), "data": _loads(r["data_json"], {})}
                for r in self.db.execute("SELECT * FROM lease ORDER BY started_at")]

    @transaction
    def beat(self, owner: str, run_id: str, data: Optional[Dict[str, Any]] = None, at: Optional[float] = None) -> None:
        """A heartbeat: owner "run" (the engine) or a task id (its worker: last event, cost so far)."""
        self.db.execute("INSERT OR REPLACE INTO heartbeat (owner, run_id, at, data_json) VALUES (?, ?, ?, ?)",
                        (owner, run_id, time.time() if at is None else at, json.dumps(data or {})))

    def heartbeats(self) -> Dict[str, Dict[str, Any]]:
        return {r["owner"]: {"run_id": r["run_id"], "at": r["at"], "data": _loads(r["data_json"], {})}
                for r in self.db.execute("SELECT * FROM heartbeat")}

    @transaction
    def note(self, tid: str, extra: Dict[str, Any], token: Optional[int] = None) -> None:
        """Keep the engine's records on a task (attempts, cost, findings), state unchanged; no event."""
        task = self._leased(tid, token)
        self._update(tid, task["status"], extra=extra)

    @transaction
    def set_tier(self, tid: str, tier: str, reasons: List[str], stage: str, token: Optional[int] = None,
                 extra: Optional[Dict[str, Any]] = None) -> str:
        """The task's risk tier (RFC v6 §3.2) at claim, submit or review: it never goes down, so the stored tier is
        the higher of the old and the new one; the reasons of every lift are kept. -> the tier in effect."""
        from risk import ORDER, higher

        if tier not in ORDER:
            raise BoardError(f"no tier {tier!r} (T0, T1 or T2)")
        task = self._leased(tid, token)
        p = task["payload"]
        old = p.get("tier") if p.get("tier") in ORDER else None
        new = higher(old, tier) if old else tier
        history = [*(p.get("tier_history") or []), {"stage": stage, "tier": tier, "reasons": reasons,
                                                     "at": time.time()}]
        mine = [f"{stage}: {r}" for r in reasons]
        old_why = list(p.get("tier_reasons") or [])
        # the reasons shown are the ones for the tier in effect: a lower assessment explains nothing
        why = mine if new != old else list(dict.fromkeys([*old_why, *mine])) if tier == new else old_why
        self._update(tid, task["status"], extra={"tier": new, "tier_reasons": why[-30:], "tier_history": history[-20:],
                                                 **(extra or {})})
        if old and new != old:  # a lift is a board event
            self._event(tid, "TASK_TIERED", {"tier": new, "from": old, "stage": stage, "reasons": reasons[:10]})
        from ledger import record

        # every assessment goes to the ledger (sealed with the row's digest, like an event)
        self._ledger_pending.append(record("gate.tier", actor=self.actor, task_id=tid, attrs={
            "tier": new, "assessed": tier, "stage": stage, "reasons": reasons[:10]}))
        return new

    def _leased(self, tid: str, token: Optional[int]) -> Dict[str, Any]:
        """The task, when `token` (the engine's lease) is still its lease token: compare-and-swap, so a stale
        engine or worker cannot move a task claimed again since."""
        task = self.get(tid)
        if token is not None and task["lease_token"] != token:
            raise BoardError(f"'{tid}': lease {token} is stale (the task's lease is {task['lease_token']}): "
                             "nothing changed")
        return task

    def _cycle(self, tid: str, depends_on: List[str]) -> List[str]:
        """The path back to tid if it depended on depends_on; [] when there is no cycle."""
        graph = {t["id"]: t["depends_on"] for t in self.list()}
        graph[tid] = depends_on
        stack = [(d, [tid, d]) for d in depends_on]
        seen = set()
        while stack:
            node, path = stack.pop()
            if node == tid:
                return path
            if node in seen:
                continue
            seen.add(node)
            stack.extend((d, [*path, d]) for d in graph.get(node) or [])
        return []

    # -- internals

    def _status(self, tid: str) -> Optional[str]:
        row = self.db.execute("SELECT status FROM task WHERE id = ?", (tid,)).fetchone()
        return row["status"] if row else None

    def _task(self, row: sqlite3.Row) -> Dict[str, Any]:
        payload = task_payload(row)
        return {"id": row["id"], "title": row["title"], "owner": row["owner"], "status": row["status"],
                "task_type": row["kind"], "depends_on": payload["depends_on"], "priority": row["priority"],
                "payload": payload, "updated_at": row["updated_at"], "created_at": row["created_at"],
                "lease_token": row["lease_token"]}

    _KEEP = object()

    def _write(self, tid: str, status: str, payload: Dict[str, Any], owner: Any = _KEEP,
               title: Optional[str] = None, bump_token: bool = False) -> None:
        """Store a task's whole record: typed fields to their columns, the rest to data_json."""
        assert self._in_tx, "board writes run inside a transaction"
        cols = typed_columns(payload)
        sets = ["status = ?", "updated_at = ?", *(f"{c} = ?" for c in cols)]
        vals: List[Any] = [status, time.time(), *cols.values()]
        if owner is not Board._KEEP:
            sets.append("owner = ?")
            vals.append(owner)
        if title is not None:
            sets.append("title = ?")
            vals.append(title)
        if bump_token:
            sets.append("lease_token = lease_token + 1")
        self.db.execute(f"UPDATE task SET {', '.join(sets)} WHERE id = ?", (*vals, tid))  # names are constants

    def _update(self, tid: str, status: str, owner: Optional[str] = None, extra: Optional[Dict[str, Any]] = None,
                bump_token: bool = False) -> None:
        task = self.get(tid)
        self._write(tid, status, {**task["payload"], **(extra or {})},
                    owner=Board._KEEP if owner is None else owner, bump_token=bump_token)

    def _event(self, tid: str, kind: str, data: Dict[str, Any]) -> None:
        ts, trace = time.strftime("%Y-%m-%dT%H:%M:%S"), uuid.uuid4().hex[:16]
        cur = self.db.execute(
            "INSERT INTO event (ts, task_id, kind, actor, trace_id, severity, data_json) "
            "VALUES (?, ?, ?, ?, ?, 'INFO', ?)",
            (ts, tid, kind, self.actor, trace, json.dumps(data)),
        )  # committed with the state change it records (the caller's transaction)
        if self.written is not None:
            self.written.add(cur.lastrowid)
        from ledger import board_record

        self._ledger_pending.append(board_record(cur.lastrowid, ts, tid, kind, self.actor, trace, data))

    def row_digest(self, tid: str) -> str:
        """The digest of a task's row as khoros wrote it: the ledger keeps it with each change, so a row written
        some other way (sqlite by hand) no longer matches (khoros doctor)."""
        row = self.db.execute("SELECT * FROM task WHERE id = ?", (tid,)).fetchone()
        return _digest(json.dumps(dict(row) if row else None, sort_keys=True, default=str))

    def meta_digest(self) -> str:
        rows = self.db.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
        return _digest(json.dumps([list(r) for r in rows]))

    def _seal_pending(self) -> None:
        """Before the commit: every ledger record of this transaction carries the digest of its task's row and of
        the meta table as they now are."""
        meta = self.meta_digest() if "meta" in board_tables(self.db) else ""
        for rec in self._ledger_pending:
            attrs = rec.setdefault("attrs", {})
            if rec.get("task_id"):
                attrs["row_digest"] = self.row_digest(rec["task_id"])
            if meta:
                attrs["meta_digest"] = meta

    def unrecorded_writes(self, records: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        """Rows that differ from what the ledger last recorded for them -> {"tasks": [...], "meta": [...]}: a
        board written around khoros."""
        last_row: Dict[str, str] = {}
        last_meta = ""
        for r in records:
            attrs = r.get("attrs") or {}
            if attrs.get("row_digest") and r.get("task_id"):
                last_row[r["task_id"]] = attrs["row_digest"]
            if attrs.get("meta_digest"):
                last_meta = attrs["meta_digest"]
        tasks = sorted(t for t, d in last_row.items() if self.row_digest(t) != d)
        meta = ["meta"] if last_meta and self.meta_digest() != last_meta else []
        return {"tasks": tasks, "meta": meta}

    def _flush_ledger(self) -> bool:
        """Append the committed transaction's events to the ledger. Never raises: the transition stands."""
        pending, self._ledger_pending = self._ledger_pending, []
        if not pending:
            return True
        try:
            from ledger import append, ledger_path

            if self._ledger is None:
                self._ledger = ledger_path(self.path.parent.parent)
            return append(self._ledger, pending)
        except Exception:
            return False

    def events(self, tid: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM event" + (" WHERE task_id = ?" if tid else "") + " ORDER BY seq",
                               (tid,) if tid else ()).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], "task_id": r["task_id"], "kind": r["kind"], "actor": r["actor"],
                 "data": _loads(r["data_json"], {})} for r in rows]


# --------------------------------------------------------------------------- storage helpers

def _loads(text: Optional[str], default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def undefined(payload: Dict[str, Any]) -> List[str]:
    """What a task lacks to be claimable: acceptance criteria, scope."""
    return [name for key, name in (("acceptance_criteria", "acceptance criteria"), ("scope_files", "scope"))
            if not payload.get(key)]


def _afresh(task: Dict[str, Any]) -> Dict[str, Any]:
    """The payload of a task the owner sends back to work: the run engine gives it a full set of attempts again, and
    after a "budget" block its budget once more, counted from here (engine.budget_from). The attempts, tokens and cost
    so far stay (engine.attempts, output_tokens, cost_usd), as do its notes and answers."""
    payload = task["payload"]
    eng = payload.get("engine")
    if not isinstance(eng, dict):
        return payload
    eng = {**eng, **{k: 0 for k in ("failed_attempts", "landings_cut") if eng.get(k)}}
    if task["status"] == "BLOCKED" and (payload.get("blocked") or {}).get("kind") == "budget":
        eng["budget_from"] = {"at": time.time(), "output_tokens": eng.get("output_tokens") or 0,
                              "cost_usd": eng.get("cost_usd") or 0}
    return {**payload, "engine": eng}


def _prototype_choice(tid: str, payload: Dict[str, Any]) -> None:
    """A task with a prototype is worked only from a chosen version (RFC v6 §3.8)."""
    from prototype import awaits_choice

    if awaits_choice(payload):
        raise BoardError(f"'{tid}' has a {payload['prototype']['kind']} prototype and no chosen version: `khoros "
                         f"prototype show {tid}`, then `khoros prototype choose {tid} <version>` (or `khoros "
                         f"prototype set {tid} none`)")


def defined(payload: Dict[str, Any]) -> bool:
    return not undefined(payload)


def draw_audit(rate: Any) -> Dict[str, Any]:
    """Whether a landed task is audited: drawn from os.urandom, so no worker can predict or steer it."""
    try:
        rate = min(1.0, max(0.0, float(rate)))
    except (TypeError, ValueError):
        rate = 0.2
    sampled = int.from_bytes(os.urandom(4), "big") < rate * 2 ** 32
    return {"sampled": sampled, "rate": rate, "drawn_at": time.time(), "result": None}


def board_tables(db: sqlite3.Connection) -> set:
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}


def typed_columns(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The task columns that hold a payload's typed fields."""
    return {"kind": payload.get("task_type") or "feature", "priority": payload.get("priority") or "Q2",
            "depends_on_json": json.dumps(payload.get("depends_on") or []),
            "scope_json": json.dumps(payload.get("scope_files") or []),
            "criteria_json": json.dumps(payload.get("acceptance_criteria") or []),
            "spec_path": payload.get("spec_path") or None,
            "data_json": json.dumps({k: v for k, v in payload.items() if k not in TYPED})}


def task_payload(row: sqlite3.Row) -> Dict[str, Any]:
    """A task row back to the payload dict the board's methods work on (the v5 shape)."""
    payload = _loads(row["data_json"], {})
    payload.update({"priority": row["priority"], "task_type": row["kind"],
                    "depends_on": _loads(row["depends_on_json"], []), "scope_files": _loads(row["scope_json"], []),
                    "acceptance_criteria": _loads(row["criteria_json"], [])})
    if row["spec_path"]:
        payload["spec_path"] = row["spec_path"]
    return payload


def insert_task(db: sqlite3.Connection, fields: Dict[str, Any], payload: Dict[str, Any]) -> None:
    cols = {**fields, **typed_columns(payload)}
    db.execute(f"INSERT INTO task ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",  # names: constants
               tuple(cols.values()))


# --------------------------------------------------------------------------- migration from Khoros 5

def v5_task(row: sqlite3.Row) -> Dict[str, Any]:
    """A v5 `tasks` row as Khoros 5.2 read it, with the typed fields resolved the way 5.2 resolved them."""
    payload = _loads(row["payload_json"], {})
    deps = _loads(row["depends_on_json"], []) or payload.get("depends_on") or []
    return {"id": row["id"], "title": row["title"], "owner": row["owner"], "status": row["status"],
            "task_type": row["task_type"], "depends_on": deps, "priority": payload.get("priority", "Q2"),
            "payload": payload, "created_at": row["created_at"], "updated_at": row["updated_at"],
            "lease_token": row["fencing_token"] or 0}


def migrate_board(path: Path, backup: Path, in_main: Callable[[str], bool],
                  check: Optional[Callable[[], None]] = None, base: str = "") -> Dict[str, Any]:
    """Convert a Khoros 5 board (user_version 0) or a v6 board to v7 in place, in one transaction, after copying it
    to `backup`. in_main(sha): is that commit on main (a Khoros 5 landing that reached main is LANDED). check: run
    inside the write transaction before anything changes; raising there refuses the migration.

    A v5 board is first copied to the v6 tables and every task and event read back and compared with how Khoros
    5.2 read it; then the states are mapped (v7_state, RFC v6 §6) and read back again: every task and event is
    still there, each state is the one the table gives, and nothing else in a task changed. Any difference rolls
    the whole migration back. The tables of Khoros 3 (empty or abandoned) are dropped; they stay in the backup.
    Returns a report: counts, state mapping, normalised fields, dropped tables, the events it added."""
    src = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    src.row_factory = sqlite3.Row
    try:
        src.execute("PRAGMA busy_timeout = 30000")
        version = src.execute("PRAGMA user_version").fetchone()[0]
        tables = board_tables(src)
        if version == SCHEMA_VERSION:
            raise BoardError(f"{path} is already a v{SCHEMA_VERSION} board")
        if not (version == 6 or (version == 0 and set(V5_TABLES) <= tables)):
            raise BoardError(f"{path} is not a Khoros 5 or v6 board (user_version {version}, tables "
                             f"{sorted(tables)})")
        src.execute("BEGIN IMMEDIATE")  # no writer may change the board between the backup and the switch
        try:
            if check is not None:
                check()  # the caller's refusals (claimed work...), judged under the same write lock
            # the backup reads through a second connection: Connection.backup from a connection inside its own
            # write transaction never finishes; the lock held here keeps that snapshot current
            reader = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
            dst = sqlite3.connect(str(backup))
            try:
                reader.backup(dst)
            finally:
                dst.close()
                reader.close()
            report = _migrate_rows(src, tables) if version == 0 else {
                "tasks": src.execute("SELECT count(*) FROM task").fetchone()[0],
                "events": src.execute("SELECT count(*) FROM event").fetchone()[0],
                "normalised": {}, "dropped_tables": [], "kept_tables": []}
            report.update(_to_v7(src, in_main))
            src.execute(META_DDL)
            for ddl in ENGINE_DDL:
                src.execute(ddl)
            if base:  # the base branch the owner migrates with (khoros migrate [--base])
                src.execute("INSERT OR REPLACE INTO meta (key, value, set_by, set_at) VALUES ('base', ?, "
                            "'khoros migrate', ?)", (base, time.time()))
            report["from_version"] = 5 if version == 0 else version
            src.execute("COMMIT")
        except BaseException:
            src.execute("ROLLBACK")
            raise
        return report
    finally:
        src.close()


MIGRATION_KEYS = ("migration", "release_notes", "audit", "landed_at")  # what v7_state may add to a task


def v7_state(task: Dict[str, Any], in_main: Callable[[str], bool]) -> Tuple[str, Dict[str, Any], str]:
    """A Khoros 5 task's v7 state (RFC v6 §6) -> (state, payload keys to set, note)."""
    s, p = task["status"], task["payload"]
    not_sampled = {"sampled": False, "rate": None, "result": None, "migrated": True}  # landed before sampling
    if s in ("CLAIMED", "PENDING") and p.get("vetoed_approval"):
        return "REVERTED", {}, "its automatic approval was vetoed and its landing reverted (Khoros 5)"
    if s == "PENDING":
        return ("PENDING" if defined(p) else "DRAFT"), {}, ""
    if s == "CLAIMED":
        note = {"at": time.time(), "by": "khoros migrate", "text": "released by migration"}
        return ("PENDING" if defined(p) else "DRAFT"), {"release_notes": [*(p.get("release_notes") or []), note]}, \
            f"released by migration (was claimed by {task.get('owner') or '-'})"
    if s == "REVIEW_REQUESTED":
        land = v5_landed(task)
        if land and in_main(land.get("merge") or ""):
            return "LANDED", {"audit": not_sampled, "landed_at": land.get("at")}, \
                f"landed on {land.get('branch')} and on main"
        if land:
            return "SUBMITTED", {}, f"landed on {land.get('branch')}, not on main yet: main follows it"
        why = (p.get("land_failure") or {}).get("reason") or "submitted, never landed"
        text = f"released by migration: in review in Khoros 5, not landed ({why})"
        note = {"at": time.time(), "by": "khoros migrate", "text": text}
        return ("PENDING" if defined(p) else "DRAFT"), {"release_notes": [*(p.get("release_notes") or []), note]}, \
            text
    if s == "COMPLETED":
        return "LANDED", {"audit": not_sampled}, "approved in Khoros 5"
    if s == "FAILED":
        return "BLOCKED", {}, f"failed in Khoros 5: {p.get('reason') or p.get('failure') or 'no reason recorded'}"
    if s in STATUSES:
        return s, {}, ""
    raise BoardError(f"{task['id']} has the unknown state {s}")


def v5_landed(task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Khoros 5: the active landing of the commit under review."""
    submitted = ((task["payload"].get("last_result") or {}).get("verification") or {}).get("commit")
    for l in reversed(active_landings(task)):
        if submitted and l.get("commit") == submitted:
            return l
    return None


def _to_v7(db: sqlite3.Connection, in_main: Callable[[str], bool]) -> Dict[str, Any]:
    """Map every task to its v7 state, log one TASK_MIGRATED event per changed task, and check the result."""
    db.row_factory = sqlite3.Row
    before = {r["id"]: (dict(r), task_payload(r)) for r in db.execute("SELECT * FROM task")}
    old_events = [tuple(r) for r in db.execute("SELECT * FROM event ORDER BY seq")]
    expected: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    counts: Dict[str, int] = {}
    added = []
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    for tid, (row, payload) in before.items():
        new, extra, note = v7_state({"id": tid, "status": row["status"], "owner": row["owner"],
                                     "payload": payload}, in_main)
        key = f"{row['status']} -> {new}"
        counts[key] = counts.get(key, 0) + 1
        expected[tid] = (new, extra)
        if new == row["status"] and not extra:
            continue
        record = {"from": row["status"], "to": new, "note": note}
        cols = typed_columns({**payload, **extra, "migration": {**record, "at": time.time()}})
        owner = None if new in ("PENDING", "DRAFT") else row["owner"]  # released (CLAIMED, never landed)
        db.execute("UPDATE task SET status = ?, owner = ?, data_json = ? WHERE id = ?",
                   (new, owner, cols["data_json"], tid))
        trace = uuid.uuid4().hex[:16]
        cur = db.execute("INSERT INTO event (ts, task_id, kind, actor, trace_id, severity, data_json) "
                         "VALUES (?, ?, 'TASK_MIGRATED', 'khoros migrate', ?, 'INFO', ?)",
                         (ts, tid, trace, json.dumps(record)))
        added.append({"seq": cur.lastrowid, "ts": ts, "task_id": tid, "kind": "TASK_MIGRATED",
                      "actor": "khoros migrate", "trace_id": trace, "data": record})
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    _check_v7(db, before, expected, old_events, len(added))
    return {"states": dict(sorted(counts.items())), "migration_events": added}


def _check_v7(db: sqlite3.Connection, before: Dict[str, Any], expected: Dict[str, Any], old_events: List[tuple],
              added: int) -> None:
    problems = []
    after = {r["id"]: r for r in db.execute("SELECT * FROM task")}
    if set(after) != set(before):
        problems.append("the set of task ids differs")
    for tid, (row, payload) in before.items():
        new = after.get(tid)
        if new is None:
            continue
        status, extra = expected[tid]
        if new["status"] != status:
            problems.append(f"{tid}: {new['status']} instead of {status}")
        for field in ("title", "kind", "priority", "depends_on_json", "scope_json", "criteria_json", "spec_path",
                      "created_at", "updated_at", "lease_token"):
            if new[field] != row[field]:
                problems.append(f"{tid}.{field}")
        released = status in ("PENDING", "DRAFT") and (status != row["status"] or extra)
        if new["owner"] != (None if released else row["owner"]):
            problems.append(f"{tid}.owner")
        got = task_payload(new)
        for k, v in payload.items():
            if k not in MIGRATION_KEYS and got.get(k) != v:
                problems.append(f"{tid}.payload.{k}")
        for k, v in extra.items():
            if got.get(k) != v:
                problems.append(f"{tid}.payload.{k} not set")
    events = [tuple(r) for r in db.execute("SELECT * FROM event ORDER BY seq")]
    if events[:len(old_events)] != old_events:
        problems.append("an existing event changed")
    if len(events) != len(old_events) + added:
        problems.append(f"{len(old_events)} events and {added} added became {len(events)}")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        problems.append("user_version")
    if problems:
        raise BoardError("migration check failed, nothing changed: " + "; ".join(problems[:10]))


def read_old_board(path: Path) -> Tuple[int, List[Dict[str, Any]]]:
    """(user_version, tasks) of a board read only, in the shape the board's methods use; v5 or v6/v7 tables."""
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            if not set(V5_TABLES) <= board_tables(db):
                return version, []
            return version, [v5_task(r) for r in db.execute("SELECT * FROM tasks ORDER BY created_at, id")]
        return version, [{"id": r["id"], "title": r["title"], "owner": r["owner"], "status": r["status"],
                          "task_type": r["kind"], "payload": task_payload(r)}
                         for r in db.execute("SELECT * FROM task ORDER BY created_at, id")]
    finally:
        db.close()


def _migrate_rows(db: sqlite3.Connection, tables: set) -> Dict[str, Any]:
    old_tasks = [v5_task(r) for r in db.execute("SELECT * FROM tasks ORDER BY created_at, id")]
    old_events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY seq")]
    db.execute("ALTER TABLE tasks RENAME TO v5_tasks")
    db.execute("ALTER TABLE events RENAME TO v5_events")
    for ddl in SCHEMA:
        db.execute(ddl)
    normalised: Dict[str, List[str]] = {}
    for t in old_tasks:
        payload = {**t["payload"], "task_type": t["task_type"], "depends_on": t["depends_on"],
                   "priority": t["priority"]}
        added = [k for k in TYPED if k not in t["payload"] and k != "spec_path"]
        changed = [k for k in ("task_type", "depends_on") if k in t["payload"] and t["payload"][k] != payload[k]]
        if added or changed:
            normalised[t["id"]] = [*(f"{k} added" for k in added), *(f"{k} set from its column" for k in changed)]
        insert_task(db, {"id": t["id"], "title": t["title"], "status": t["status"], "owner": t["owner"],
                         "lease_token": t["lease_token"], "created_at": t["created_at"],
                         "updated_at": t["updated_at"]}, payload)
    for e in old_events:
        db.execute("INSERT INTO event (seq, ts, task_id, kind, actor, trace_id, severity, data_json) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (e["seq"], e["timestamp"], e["recipient"], e["event_type"],
                                                      e["sender"], e["trace_id"], e["severity"], e["payload_json"]))
    _check_round_trip(db, old_tasks, old_events)
    db.execute("DROP TABLE v5_tasks")
    db.execute("DROP TABLE v5_events")
    dropped = sorted(t for t in tables if t in V3_TABLES)
    for name in dropped:
        db.execute(f'DROP TABLE "{name}"')  # names from the fixed V3_TABLES list
    return {"tasks": len(old_tasks), "events": len(old_events), "normalised": normalised,
            "dropped_tables": dropped, "kept_tables": sorted(tables - set(V5_TABLES) - set(V3_TABLES)
                                                             - {"sqlite_sequence"})}


def _check_round_trip(db: sqlite3.Connection, old_tasks: List[Dict[str, Any]], old_events: List[Dict]) -> None:
    db.row_factory = sqlite3.Row
    new = {r["id"]: r for r in db.execute("SELECT * FROM task")}
    problems = []
    if set(new) != {t["id"] for t in old_tasks}:
        problems.append("the set of task ids differs")
    for t in old_tasks:
        row = new.get(t["id"])
        if row is None:
            continue
        payload = task_payload(row)
        for field in ("title", "owner", "status", "created_at", "updated_at", "lease_token"):
            if row[field] != t[field]:
                problems.append(f"{t['id']}.{field}")
        if (row["kind"], row["priority"], payload["depends_on"]) != (t["task_type"], t["priority"], t["depends_on"]):
            problems.append(f"{t['id']}: type, priority or dependencies")
        for key, value in t["payload"].items():
            if key in ("task_type", "depends_on"):
                continue  # resolved from the v5 columns, as 5.2 read them
            if key == "spec_path" and not value:
                continue
            if payload.get(key) != value:
                problems.append(f"{t['id']}.payload.{key}")
    rows = db.execute("SELECT * FROM event ORDER BY seq").fetchall()
    if len(rows) != len(old_events):
        problems.append(f"{len(old_events)} events became {len(rows)}")
    for r, e in zip(rows, old_events):
        if (r["seq"], r["ts"], r["task_id"], r["kind"], r["actor"], r["trace_id"], r["severity"], r["data_json"]) != \
                (e["seq"], e["timestamp"], e["recipient"], e["event_type"], e["sender"], e["trace_id"],
                 e["severity"], e["payload_json"]):
            problems.append(f"event {e['seq']}")
    if problems:
        raise BoardError("migration check failed, nothing changed: " + "; ".join(problems[:10]))


JSON_VERSION = 2  # the `--json` contract; bumped on a breaking change to the stable fields (2: v7 states, no
                 # approval; owner_wait, audit, reverted, defects added)


def task_record(task: Dict[str, Any]) -> Dict[str, Any]:
    """One task for `--json` output. The top-level fields are the stable contract that projects read instead of
    the database; `payload` is the raw internal record and may change between versions."""
    p = task["payload"]
    last = p.get("last_result") or {}
    land = landed(task)
    wait = p.get("owner_wait") if task["status"] == "SUBMITTED" else None
    return {
        "id": task["id"], "title": task["title"], "status": task["status"], "owner": task["owner"],
        "type": task["task_type"], "priority": task["priority"], "depends_on": task["depends_on"],
        "scope_files": p.get("scope_files") or [], "acceptance_criteria": p.get("acceptance_criteria") or [],
        "spec_path": p.get("spec_path"), "created_at": task.get("created_at"), "updated_at": task["updated_at"],
        "submitted": {"commit": (last.get("verification") or {}).get("commit"), "summary": last.get("summary"),
                      "at": p.get("submitted_at")} if last else None,
        "landings": [{k: l.get(k) for k in ("commit", "merge", "onto", "branch", "at", "reverted")}
                     for l in p.get("landings") or []],
        "landed": {k: land.get(k) for k in ("commit", "merge", "onto", "branch", "at")} if land else None,
        "land_failure": p.get("land_failure") if task["status"] == "SUBMITTED" else None,
        "owner_wait": {"reasons": wait.get("reasons"), "at": wait.get("at")} if wait else None,
        "audit": p.get("audit"), "reverted": p.get("reverted") if task["status"] == "REVERTED" else None,
        "defects": p.get("defects") or [], "dropped": p.get("dropped"), "feedback": p.get("feedback") or [],
        "blocked": p.get("blocked") if task["status"] == "BLOCKED" else None, "answers": p.get("answers") or [],
        "risk_lift": p.get("risk_lift") or [], "tier": p.get("tier"), "tier_reasons": p.get("tier_reasons") or [],
        "review": p.get("review"),
        # product-lite (RFC v6 §3.1, §3.7): additive fields, JSON_VERSION unchanged
        "need": p.get("need"), "hypothesis": p.get("hypothesis"), "criteria_by": p.get("criteria_by"),
        "batch": p.get("batch"), "advice": p.get("advice") or [], "reopens": p.get("reopens") or [],
        # prototype stage (RFC v6 §3.8; P5): additive
        "prototype": {k: (p.get("prototype") or {}).get(k) for k in ("kind", "chosen", "versions", "feedback")}
        if p.get("prototype") else None, "inventory": p.get("inventory") or [],
        "payload": p,
    }


def active_landings(task: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [l for l in task["payload"].get("landings") or [] if not l.get("reverted")]


def landed(task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A LANDED task's landing in effect (the latest); else None."""
    if task["status"] != "LANDED":
        return None
    active = active_landings(task)
    return active[-1] if active else None


def pending_landing(task: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A SUBMITTED task's landing already on the integration branch, waiting for main (Khoros 5 landings)."""
    return v5_landed(task) if task["status"] == "SUBMITTED" else None
