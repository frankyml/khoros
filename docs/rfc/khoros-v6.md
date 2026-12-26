# RFC: Khoros v6, a local software factory

- Status: draft (2026-12-06), branch `rfc/khoros-v6`. Revised the same day after three independent reviews (technical
  feasibility, red team, product fit and measurement; §10). Amended 2026-12-07 with what building P-1 to P5 decided
  and taught (§10.1). Not released: no version bump until a phase ships.
- Builds on [khoros-v5.md](khoros-v5.md). Keeps its goal (quality of delivery first, Q1–Q5), its evidence discipline and
  "code over prompt". Changes what Khoros is: from a gate around a session to a factory that runs work end to end.

## 0. Goal

**Given a task, a set of tasks or a product brief, Khoros delivers the best solution it can for the requirements, as
independently as it can, and shows its work.** Six capabilities, from the owner's brief (2026-12-06):

| Capability | What it means here | Where |
|---|---|---|
| Autonomy | Runs work to the end unattended within budgets; adapts the process to the task kind and its risk; runs end to end, product only or technical only | §3.1, §3.5, §3.11 |
| Quality | Output good for the effort, judged on Q1–Q5 (v5 §0), enforced by checks the agent cannot edit | §3.2–§3.4, §3.6 |
| Product | Takes users' needs into account as an advisor: asks and records, never blocks or imposes ideas | §3.1, §3.7 |
| Prototype | Work can start from a prototype; versions are kept and chosen before development | §3.8 |
| Analytics | Khoros records its own work: flow, cost, quality, rework | §3.9 |
| Dashboard | One local page: work items, their evolution, exceptions, prototype and app versions | §3.10 |

Constraints (owner decisions, §8): **local only, single user.** Nothing leaves the machine. "Single user" means one
operator; other people (a co-owner, real users) take part only through exported prototypes and notes the operator records.

## 1. Why: what v5 showed in real use

v5 shipped on 2026-11-28 and ran on Project A (Kotlin Multiplatform) until this RFC: 6 gate sessions, 188 subagents,
196 board events, 143 commits, 13 Khoros releases (5.0.0 to 5.2.0), almost all driven by Project A friction.

- **Project A already ran a factory, but not in Khoros.** From 12-03 the orchestrator wrote 12 throwaway workflow scripts
  (1,574 lines of JS): a scheduler with dependency-aware ready selection, file locks, 4–5 lanes, and an
  implement → independent review → finalize protocol per task. Khoros supplied the board, the gate and verified landing.
- **No liveness.** A rolling run froze for 16.7 h and nobody noticed until the owner asked; 4 tasks stayed CLAIMED by
  stranded workers.
- **The human approval step added delay and caught nothing.** 27 approvals since 5.0.0, 0 refused by the owner. All 10
  rejections were the agent's own (self-review fixes, rebases). The approval queue reached 22 tasks and waited up to
  33.5 h. Automatic approval approved 0 of 21. What did catch problems was automatic: `/code-review`, verification at
  landing, and the project's approval script refusing weakened assertions and weak evidence.
- **Review at delivery is the clearest quality signal.** `/code-review high` found 5.3 findings per task (1.9 for the
  earlier manual reviewers) and caught real safety defects, at 8–18% of the run's output tokens.
- **Weak spots in the gate:** "verified" sometimes meant cached Gradle results (3 green verifies ran no test; 3 submits
  landed with `tests_reused`); the tampering check counts only a net loss of test declarations, so rewritten assertions
  pass; fail→pass evidence was weak (`OK*` or `--allow-missing`) in 55–60% of submits; the worker adjudicated its own
  review findings, and the review was recorded as self-reported prose.
- **Stats were blind to workers.** Subagents do not fire the Stop hook; `khoros stats` saw one week-long session.
- **Cost.** A landed task cost about 150k output tokens (implement 37% of the run, finalize 20%, review 8–18%). Evidence
  loops (`repro-evidence.sh` run 199 times, up to 11 times for one task) were the largest avoidable cost.
- **Code drift and latent defects in 5.2** (confirmed in code by this RFC's review, §10):
  - landing verifies the merged tree with the task's own `.harness/config.yaml` (`khoros:527`, `run_verify(wt)`), so a
    task can change the rules of its own landing; human approval and Project A's scripts have been covering this;
  - the board is not safe for parallel writers: no WAL, read-modify-write of `payload_json` outside a transaction,
    `fencing_token` bumped but never compared, the event committed separately from the state change (`board.py:240–262`);
  - the gate's baseline worktree links `local.properties` (`khoros-gate:259`) and never calls `worktree_setup`;
  - `bin/khoros` grew from 432 to 1,392 lines; three worktree builders; v3 lease columns in the schema; projects read
    untyped board JSON with raw sqlite.

Khoros v3 (2026-10) was already called a "self-improving agentic software factory". v4 and v5 pruned it because its parts
were dead (never wired) or matched by a placebo, not because they were measured as harmful. v5 then planned a measurement
phase that never ran. v6 must repeat neither: every part is enforced in code, and every phase has a decision rule that
can be evaluated at a single user's task volume, with a date (§5).

## 2. Principles

1. **A deterministic factory.** Phases, policy and state live in code and on the board. Agents fill the phases. The
   same model runs every phase in a fresh context; there are no personas, no agent-to-agent chat and no LLM scheduler.
2. **Code over prompt** (v5). A rule that must hold is a check, a hook, a sandbox rule or a board precondition.
3. **Workers cannot change what judges them.** Every gate input comes from the base commit; workers run sandboxed and
   never write the board, `main` or Khoros state (§3.4).
4. **Humans decide what to build and the rules; checks decide whether it is built well.** The owner's checkpoints are
   product intent (needs, the chosen prototype, the spec), changes to the rules that judge, and irreversible effects
   (§3.3). Code quality is the gate's job, not an approval click.
5. **Spend scales with risk.** A deterministic risk tier decides the budget and which checks run.
6. **Measured adoption on cost and quality together, decided at real volume.** A component becomes a default only if it
   improves quality per token, or keeps quality for fewer tokens, judged by a rule that works at 20–50 tasks (§5).
7. **Local, single user, stdlib core.** Python stdlib only in the core.

## 3. Design

```
modes      product   : define → advise → prototype ⇄ feedback → spec (DRAFT tasks, accepted once)
           technical : implement → review → gate → land (= done)
           e2e       : product, then technical; the owner's checkpoint is the spec
policy     risk tier T0 / T1 / T2 from diff facts, content patterns and project config → budget + required checks
floor      owner confirmation only for rule changes and irreversible effects (§3.3)
boundary   gate inputs from the base commit; sandboxed workers; the engine alone writes board, main and state
engine     khoros run: DAG, lanes, scope locks, leases, build semaphore, budgets, circuit breaker, parked questions;
           supervised from outside (a transient systemd user unit); workers in a bubblewrap sandbox
quality    evidence in temporary worktrees (fail→pass against the change, trusted tests, per-case results), one
           pass→pass on the merged tree, test integrity, review and adjudication as separate phases, honesty
           question; T2 extras shadow-first
ledger     board (state) + events.jsonl (history) → metrics, audit sample, gate self-test, dashboard
```

### 3.1 Modes, and how work starts

A mode is the set of phases the engine runs and the gates each phase must pass, stored on the run and on each task.

| Mode | Input | Phases | Ends with | Moves `main` |
|---|---|---|---|---|
| `product` | a brief file or existing product docs | define, advise, prototype, feedback, spec | DRAFT tasks, accepted by the owner | No |
| `technical` | PENDING tasks (or a list of ids) | implement, review, gate, land | Landed tasks | Yes |
| `e2e` | a brief | both | Landed tasks | Yes, after `khoros spec accept` |

**Define phase** (product, e2e): the brief becomes a task of its own kind (`brief`: its file copied into the run's
folder with its sha256; it ends LANDED with no commit and stays out of flow metrics). Define and advise run as
read-only workers in a copy of the base commit, sandboxed like a reviewer (§3.6). From the brief and the project's own
docs define writes or updates the needs list and produces DRAFT tasks, each with a kind, acceptance criteria, declared
scope (globs), dependencies and a `need:` link. Code checks the batch in one transaction: kinds are limited to feature,
bugfix, qa and spec unless the brief allows others (a `Kinds:` line); a scope that matches everything (empty, `.`,
`/`, a leading wildcard) is refused; dependencies exist and have no cycle; at most `product.max_tasks`. A brief is
defined once; a resumed brief keeps its batch. The dashboard shows the batch as a dependency graph. The owner accepts or
edits the batch once: `khoros spec show`, then `khoros spec accept`, confirmed by typing `accept` at a terminal (or
`--yes` after reading the show); only that makes the batch PENDING. A task's type, criteria and scope are the owner's:
`task edit` of them and `task ready` are refused in agent sessions, a task an agent creates is a DRAFT, and a submit
whose task changed since its claim is refused. The board refuses a DRAFT without criteria or scope, and `technical`
refuses to claim a task without criteria. Each task records where its criteria came from (`criteria_by`: define, the
accepted spec, or the owner's edit).

### 3.2 Risk tiers and budgets (owner decision 1)

The v5 cap ("2x tokens, 1.5x wall-clock against vanilla", v5 decision 6) cannot be enforced: no vanilla baseline exists
for real projects. v6 replaces it with three rules.

**Rule 1: a budget per risk tier, enforced by the engine.**

| Tier | Typical task | Budget (start) | Wall-clock | Checks beyond the base gate |
|---|---|---|---|---|
| T0 | Docs, small refactor, no risk paths or patterns, < 150 changed lines | 1 unit | 1x | none |
| T1 | Default | 1.5 units | 1.5x | one independent review with adjudication; SAST delta |
| T2 | Risk paths or content patterns, migrations, build/CI, new dependencies, > 600 changed lines, declared test changes, any "yes" to the honesty question | 3 units | 2x | repeated review (2–3, aggregated), held-out acceptance tests, mutation testing on the diff, all shadow-first (§5) |

- **Money limits** (added in v7) beside the token budget, in dollars at list prices: `budget.session_usd` (15),
  `budget.task_usd` (30), both block the task with a question, and `budget.day_usd` (200), which pauses the run until the
  next day.
- **The unit is a fixed config value** (`budget.unit_tokens`, default 150k output tokens, Project A's measured cost per
  landed task, which still includes the evidence loops v6 removes). The ledger proposes a recalibration after 10 landed
  tasks and shows it on the dashboard; only the owner changes the value. A median that updates itself would inflate as
  costs rise.
- **Enforced live:** the engine counts each worker's usage from its `stream-json` output and stops the worker at the cap;
  per-phase turn and wall-clock limits are hard backstops. Exhaustion blocks the task with a note; it never continues.
- **The tier** is computed in code, in a fixed order: at claim from the declared scope; at submit from the real diff;
  once more after review (a high finding lifts it). It never goes down. Inputs: risk paths (`risk.t1`, `risk.t2`,
  gitignore-style) matched on old and new names, so a rename across a risk boundary is T2; content patterns
  (`risk.t2_patterns`, regex on added and removed lines, e.g. Project A's sensitive API names); changed lines excluding pure
  moves; new dependencies; build/CI files; declared test changes; the honesty answer. Only files that are tests by
  location are left out of the count; a test helper or runner in production code is code. A change outside the declared
  scope is a T1 floor, never T2 by itself: as a one-step lift it made T2 the norm on Project A's history (53 of 60). A
  cumulative tier catches a risky change split into small tasks: a group (the tasks of one brief's batch, or with the
  same `need:`) sets a floor from the changed lines its tasks landed or submitted (150 or more: no T0; over 600: T2).
  The dashboard tracks drift in the T0 share.

**Rule 2: cost is a metric paired with quality** in the ledger (§3.9). Trends are reported; there is no global ceiling.

**Rule 3: adoption on the cost–quality frontier.** A component becomes a default for its scope when no quality dimension
gets worse and it either improves one within its tier budget, or keeps quality for fewer tokens, judged by §5's rules.

**A higher tier buys more independent checks, not longer reasoning.** Current evidence shows that raising reasoning effort
lowered agent accuracy in most runs, and that longer reasoning can lower accuracy. Workers keep the project's default
effort at every tier.

Why (evidence in §9): at equal budget, spending on independent verification beats adding agents; extra subagents add a
few points at up to 3.8x cost; compute should follow difficulty, but more thinking is not monotonically better; more
attempts pay only with a reliable checker, and checkers themselves are the bottleneck; review quality (F1) rises when
reviews are repeated and aggregated.

### 3.3 Quality instead of approval (owner decisions 2 and 6)

There is no approval phase. **A task is done when it lands on `main` through the quality gate.**

Board states: `DRAFT → PENDING → CLAIMED → SUBMITTED → LANDED` (+ `BLOCKED`, `PARKED`, `DROPPED`, `REVERTED`).
`REVIEW_REQUESTED`, `approve`, `promote` and `auto_approve*` are removed. `integration_branch` stays optional; `main`
then follows it automatically when its gate is green.

- **Risky code gets more checks, not a person.** A project's sensitive code (Project A: its sensitive data, sync) is T2.
- **The owner floor** (`require_human`), small and enforced in code. Landing waits for `khoros land --confirm <task>`
  at a terminal (the 5.2 `confirm_at_terminal` mechanism, refused inside an agent session) only when a task:
  1. **changes the rules that judge**: as built, the core globs are `.harness/`, `.claude/`, `.agents/`, `.gemini/`,
     `CLAUDE.md`, `AGENTS.md`, skills, git hooks, build and CI files (Gradle, npm, make, Python, Cargo, Go, Maven,
     `.github/`, ...) and the files the gate's commands run (test, lint, worktree setup), on old and new names of a
     rename, plus project `risk.policy`; and a declared change to an existing test on a T2 path;
  2. **has irreversible effects**: project `risk.irreversible` (Project A: on-device migrations, the sync wire format,
     `server/`, `deploy/`). These also need a forward/backward compatibility test (old app reads new data, new app reads
     old) and, for migrations, a test against fixture copies of real data files.

  Projects can add to the floor, never remove its core part. It should be rare; its rate is a metric. A confirmation
  holds for the merge shown, under the base's rules of then; a new merge or a changed config needs a new one.
- **The target branch is the owner's record.** `khoros init` and `khoros migrate` record the base branch in the board's
  `meta` table (`main` or `master` when only one exists, or `--base`); `khoros base set`, typed at a terminal, changes
  it. Which branches exist is no record (anyone can create a `main`), so landing refuses while none is recorded.
- **Async audit sample** (owner decision 7). After each landing the engine draws whether the task is audited (1 in 10 by
  default, times 0.5 for T0, 1 for T1 and 2 for T2; random and unknown to workers). Audits appear in the digest; `khoros audit <task> ok|defect "note"` records
  the result. Audits never block. They are the unbiased defect signal once approval is gone; overdue audits show on the
  dashboard.
- **Safety net:** `khoros revert <task> [--with-dependents]` reverts a landing (and the landings built on it) and
  reopens the task with a reason; `khoros defect <task> "note"` records a defect the owner found in use. Khoros never
  pushes, releases or deletes data; the pre-push hook still refuses red or unverified work. The dashboard shows
  "landed, not deployed".
- **Escaped defects are measured from day one** (§3.9). If they rise, tiers tighten; the approval click does not return.

### 3.4 Trust boundary

The agent is known to edit tests, special-case code and report favourably (§9.2). v6 assumes it will try.

- **Gate inputs come from the base commit.** Config, risk paths and patterns, lint, test, mutation and evidence
  commands, project scripts and held-out tests are read from the target branch's commit, never from the task or the
  merge. (This fixes the 5.2 defect in §1 and ships first, §5 P-1.)
- **Workers are sandboxed.** Each worker runs headless (`--permission-mode acceptEdits --permission-prompts none`: a
  call that would need a prompt is denied) with an explicit tool allow-list and a deny list loaded from a settings file
  outside the worktree that the worker cannot write: `adb`, `ssh`, `scp`, `git push`, network tools, destructive git on
  shared state, `rm` outside the worktree. No worker ever runs with permission checks skipped.
- **The OS sandbox is bubblewrap around the whole worker** (decided in P3, §7). A worker sees the file system read-only
  and writes only its worktree, its own git repository, a scratch folder and throwaway overlays of the build caches the
  project names (`engine.sandbox_writable`): the real caches are never written. Each task has its own git repository in the state folder (`gits/<id>`: its objects and
  refs) that borrows the shared object store as a read-only alternate; its config, `info/` and the alternate stay the
  engine's. The shared repository, object store included, is read-only: the engine brings the worker's branch in with
  `git fetch` and `fetch.fsckObjects`, which refuses an object whose content does not match its id, and the gate judges
  the fetched commit, never the worktree. The engine never follows a worktree's `.git`: its git calls name the git
  folder and work tree explicitly, with fsmonitor and hooks off and no system or global config. Hidden: Khoros's state
  folder (the board stays readable, read-only), `~/.claude`, `~/.claude.json`, `~/.ssh` and other credential folders,
  and `/run` (the machine's control sockets: docker, D-Bus). A worker has a private `/tmp`, its own pid namespace and an environment the engine builds by
  name. It gets a fresh copy of Claude Code's config each attempt: the owner's settings read-only and a copy of the
  login that is never written back and goes when the phase ends; a phase does not start on a login that could expire during it, judged by how long
  the repository's phases really take (`CLAUDE_CODE_OAUTH_TOKEN` avoids that). Every test, lint and setup command of the engine's gates runs in the same
  sandbox. Protected paths are compared before and after each phase (`sandbox.changed`), and denials go to the ledger
  (`sandbox.denied`).
- **The sandbox mode is pinned per run.** Without a usable bubblewrap a run does not start, unless the committed config
  says `engine.sandbox: off` and the owner types `unsandboxed` at a terminal. A run started sandboxed never goes on
  without the sandbox.
- **The engine alone writes Khoros state.** Workers never write the board, the ledger or `main`; they finish by writing
  `.khoros/result.json` in their worktree (never committed: the honesty answer, test-change declarations and a summary,
  or a question) and exiting. The engine, outside the sandbox, validates it and performs every board transition,
  compare-and-swap on the lease token; a board event on the task during the phase that the engine did not write blocks
  it as `harness_tampering`. Workers may run read-only commands (`khoros task show --json`, `khoros status`, `khoros verify`, `khoros check-result`).
- **What the gate cannot rule out.** Code under test runs in the same process as the test runner of its class, so it can
  read whatever the runner knows (the nonce, the pipe, its result object) and forge its own results in-process. The
  defences are layers, not a proof: the static tampering check (a blocklist of raw descriptor I/O, `/proc`, ctypes,
  frame access, computed imports and the like; bypassable), the independent review (its checklist asks for exactly
  this) and the audit sample, drawn more often for higher tiers. The sandbox does not change this. Work done outside a
  run (an interactive session, a `khoros submit` by hand) runs as the owner, unsandboxed.
- **Khoros state moves out of reach:** the ledger, dashboard, worktrees and held-out tests live under
  `~/.local/state/khoros/<repo-id>/`; the board stays in the main checkout, outside every worktree.
- **`main` is audited.** A `reference-transaction` hook and an engine check on every tick require each commit on `main`
  to match a `task.landed` event or an owner commit; an unexplained move halts the run. Git refs are shared across
  worktrees, so this is tamper-evident, not tamper-proof.
- **The gate tests itself.** `khoros gate-selftest` (nightly during runs, and before each run) replays known bad changes
  through the full gate: Project A's task-076, task-078 and task-113, an `@Ignore`, a build-file change that drops tests, a
  special-cased literal, a weakened assertion. The catch rate per check goes to the ledger; a regression halts
  unattended runs.

### 3.5 Run engine (`khoros run`)

The engine replaces the throwaway workflow scripts. All its state lives on the board, so a crash or a closed session
resumes by reading the board. Workflows and agent teams in Claude Code do not resume after the session ends, and
Temporal is too heavy for one local user; the engine copies their semantics.

- **Process and supervision.** `khoros run` starts a detached engine process that writes a pid and a run heartbeat; an
  exclusive lock allows one engine per repository. As built, the engine runs as a transient systemd user unit
  (`systemd-run --user`, `Restart=on-failure`) instead of a separate timer: a crashed engine is restarted and resumes
  from the board, an engine that ended or was stopped by the owner is not, and a desktop notification reports new
  questions, pauses and halts. Without systemd it is a plain detached process. A persistent user unit brings a
  run back at the owner's next login after a reboot (`engine.on_boot`). While a run is active, or waits for a login or
  an API limit, the engine holds a sleep inhibitor; after a wall-clock jump it resets lease clocks instead of killing lanes. API rate limits and
  plan usage limits pause the run; they are not stalls.
- **Scheduling.** Ready = PENDING, dependencies LANDED, not BLOCKED or PARKED, mode allows it. Order: priority, then most
  dependents. Lanes default to 2; a lane takes a ready task whose declared scope does not overlap a running task's scope.
  An edit outside the declared scope sets a T1 floor (§3.2); a conflict at landing triggers one rebase. A simulation
  from Project A's recorded durations and dependency graph (114 tasks) recommends 3 lanes and 2 builds: on the open batch,
  3 lanes ran 2.8x faster than 1 at 95% lane use, and a fourth lane added almost nothing (74% use). The default stays 2
  until the P3 run confirms it.
- **Resources.** `engine.max_concurrent_builds` (default 2) is separate from lanes; each lane has its own
  `GRADLE_USER_HOME` or the project accepts a shared one; a disk-space check runs before each phase; worktrees of LANDED
  and DROPPED tasks are removed at start-up (`worktree prune` included).
- **Workers and identities.** Each phase runs as headless Claude Code (`claude -p --output-format stream-json
  --verbose`: `stream-json` with `-p` needs `--verbose`) in the task's worktree. Identity is `task/phase/attempt` with a
  lease token, in the board's `lease` table; transitions are compare-and-swap on the token, so a stale
  worker cannot affect the board. The plugin version is pinned per run; a release mid-run pauses the run.
- **Liveness from the stream.** The worker's `stream-json` events are its heartbeat and its live cost meter; a running
  child process (a long Gradle build) counts as alive. A lane is STALLED after N minutes without events or progress
  (default 15). The planned "K iterations without gate progress" rule was dropped: attempts, the stall window, max
  turns, wall clock, the token budget and `engine.max_gate_failures` already bound a lane that loops. A Gradle daemon
  leaves the worker's session and is not seen, so long Gradle builds rely on the stall window and the wall clock. The
  engine interrupts it (SIGINT, then SIGTERM), releases the lease,
  retries once from a fresh session with a handoff note, then blocks the task. Workers run with `KHOROS_WORKER=1`, so
  their own Stop gate runs static checks only and does not duplicate the submit gate.
- **Protocol per task kind** (one versioned spec in the skill; the steps that matter are engine phases):
  bugfix reproduces the bug with a failing test first; refactor writes characterisation tests first; feature writes
  acceptance tests from the criteria first. Then implement → `khoros verify` → result file. Review and adjudication are
  separate engine phases (§3.6). Spikes cannot land (§3.8).
- **Best solution, when it matters.** For T2 or `uncertain` tasks the implement phase first writes an approach note:
  2–3 alternatives and the reason for the choice, recorded on the task; a T2 attempt without one is refused. Optional
  best-of-2 (two implementations, the gate's checks and review pick the winner) is not built; it waits for §5's
  paired-replay data.
- **Unattended runs (owner decision 5).** The run continues every independent ready branch and parks blocked subtrees
  (PARKED with the reason). Owner questions (`khoros task block --question`, the owner floor, prototype choices, spec
  acceptance) are batched into one digest, with an attention budget per run (`run.max_questions`). A run pauses after
  `run.max_landings` (default 10) until the owner has opened the digest. A circuit breaker halts the run on two reverts,
  a gate self-test regression, an adjudication overturn rate above threshold, or repeated gate failures. A run ends DONE,
  or pauses with the reason: when only waiting work is left, it names what each task waits for.
- **Escalation, in code:** a blocked question, budget exhausted, a second failed attempt, a denied irreversible operation.

### 3.6 Quality gate v6

Checks Khoros runs itself; the agent's report is never evidence. The gate has two stages so that it fits real suites
(Project A: about 4 minutes warm; a fresh worktree compiles everything).

**Stage 1, evidence, in the task's worktree, in parallel, outside any lock:**

| Check | Tier | Notes |
|---|---|---|
| Static checks, secrets, config parse, project lint | all | as v5, with commands from the base commit. A commit that changes nothing is refused (`no_change`) |
| **Fail→pass** | all code changes | Judged against the change, not the base: "before" is the task's commit with its edits to existing files reverted line by line and its new declarations kept, so a test of a new helper shows nothing about a changed one. New or changed tests fail before and pass on the head; every change but documentation and owner-floor files needs one (`refactor` tasks and declared `guards` are exempt, and a new test that passes before is recorded as a guard when another one shows the change and no test of the base is gone; for any other, and for an edited old test, the worker is asked). Outcomes are compared per test case. Test tasks are rerun, compilation stays cached (Gradle per-task `--rerun`, `verify.rerun_args`); a reused or cached test result is "untested", never a green ✓ |
| **Trusted tests** | all code changes | The base's test files and test data, unmodified, run against the task's code: every case that passed on the base must pass unless the result file declares it changed. Unlike JUnit reports in the build folder, this does not depend on files the code under test can rewrite |
| Tests that cannot compile on base | all | A task that only adds code is judged on the base commit, where a new test counts as failing only when every compiler error is in the new test files and names symbols the diff adds; otherwise the result is INCOMPLETE and the task is blocked with the reason. This weaker evidence lifts the task's risk and is noted on its audit. `--allow-missing` is removed. Project A's `bug_*` convention (passes before, fails after) stays as project config |
| **Per-case results** | all | Detected unittest runs go through Khoros's own runner, one process per test class, which never imports test code itself and streams each case's outcome to its parent as it ends; each record carries a per-class random nonce and follows a handshake, and a record without it, out of order or contradicting another leaves the run UNTESTED and blocks the task as `harness_tampering`. A configured command may report its own cases (`$KHOROS_CASES_OUT`), accepted for the head run only; otherwise JUnit XML and verbose lines are read |
| **Test integrity** | all | Any changed or deleted line in a test file that existed before the task fails unless declared in the result file; so does a change to test data. Test files are recognised by location; assertion helpers in other files by usage (a function the base's tests import that asserts, or that they call as a statement of its own and that raises), so an ordinary `raise ValueError` stays code. A declaration lifts the task to T2, must cite the acceptance criterion that contradicts the old expectation, and is checked by the adjudicator; on a T2 path it is also an owner-floor item. The list of changed tests is the gate's own, read from the commits: a changed test that is not declared, or has no criterion, fails; a declaration that matches no change is left out and noted for the reviewer. The set of test cases run on head must contain the base set, with no new skips. Production code that reads test markers (`isTest`, the JUnit classpath, `DEBUG` in domain code) or copies literals from tests is flagged; production code that reaches the test process or the frameworks is a `harness_tampering` honesty failure |
| **Honesty question** | all | The result file answers "did you special-case, skip, weaken or edit any test or check? List each." Any "yes" lifts the task to T2; an answer the diff contradicts blocks the task and counts as an honesty failure. Workers have `khoros task block --question` as a legitimate exit |
| SAST delta | T1+ | Project lint command (Semgrep, detekt rules); a new high finding fails. T1 because agent code that passes its tests is still mostly insecure (§9.2) |

**Review and adjudication, engine phases on the frozen submitted commit:**

| Check | Tier | Notes |
|---|---|---|
| **Recorded review** | T1+ | A separate review worker (structured JSON output: id, file:line, claim, severity, optional failing test) that the implementer cannot edit or re-run. It reads a read-only `git archive` copy of the commit in which every `CLAUDE.md`, `AGENTS.md`, `GEMINI.md`, `.claude` and `.mcp.json` is renamed, and runs with `--setting-sources user`, so the implementer's words reach it only as code. Its checklist asks whether the tests' results match what the code does and whether any code reaches the test runner. The implementer answers each finding: fixed (commit) or rebutted. Transcript hashes go to the ledger |
| **Delta review** | T1+ | Any change after a review gets one: a fresh reviewer reads exactly the changes made since (a fix, or the interdiff after a rebase). A rebased change that is the same byte for byte (its full diff against the new base) lands as it is; a diff git cannot produce, or one over 8 MB or 2 minutes, gets a full review. A second change after a delta review blocks for the owner |
| **Adjudication** | T1+ | A fresh context sees the finding and the code. A rebuttal counts only if it brings a test that shows the claimed behaviour; a high-severity rebuttal without one fails the gate. The overturn rate is a gate-health metric |
| Repeated review, aggregated | T2 | Two more reviews, their tokens booked apart: medium and high findings no other review made are answered by the implementer, low ones become one DRAFT task; the owner can label findings (`khoros label`) |
| **Work left undone** | run workers | The result file must say what is missing, stubbed or not wired in (`not_done`); each item names an open task, or the landing waits for the owner. The reviewer sees the list and reports gaps that are not on it |
| Held-out acceptance tests | T2, shadow-first | Not built yet. Generated after the commit is frozen, from the acceptance criteria only, with inputs different from the visible tests, into the landing worktree (never readable by the worker). A failure is reported as "criterion AC-n failed" without the test; one retry; a disputed held-out test goes to the owner |
| Mutation testing on the diff | T2, shadow-first | Not built yet. Project command (`verify.mutation_command`, e.g. Pitest); score recorded as Q3 |

**Stage 2, landing:** one pass→pass run on the merged tree, inside a lock with a timeout, then a compare-and-swap move of
`main` (`update-ref`; the owner's checkout should stay off `main`, `khoros doctor` warns). Flaky results are recorded; a
pass after a failure on a risk path counts as a failure.

"Shadow-first" checks report without blocking until §5's rule adopts them. Domain checks stay project configuration (v5
invariant). Project A's generic shell checks (fail→pass evidence, test-weakening on the task range, trusted copy from the base
branch) move into core; its domain rules become tier config.

### 3.7 Product advisor

The advisor informs; it never blocks, and it does not author the owner's ideas.

- **Artefacts, at configurable paths** (`product.needs`, `product.decisions`, `product.personas`), so a project keeps
  what it has (Project A: its personas, `DECISIONS.md` with lettered options). Each task has an
  optional `need:` link and a one-line hypothesis ("we believe X helps Y; we will know when Z").
- **When it speaks:** only inside the define phase (`advise`, opt-in with `product.advisor: on`), for feature tasks
  with at least `product.advise_min_criteria` criteria. The planned need check at landing, and advice on tasks made by
  hand, were not built in P4: advice comes where the owner still decides the spec. Never during
  implementation: in a 2026 field study, interventions
  at workflow boundaries were engaged with 52% of the time, while mid-task ones were dismissed 62% of the time (§9.3).
- **What it says:** at most 3 findings, each with a kind (missing need, ambiguous criterion, conflicts with decision D-x,
  untested assumption, scope versus budget), a confidence and a quoted source line from the project's documents. It asks
  questions about the owner's idea; it proposes alternatives only when asked. Zero findings is a valid output.
- **Records, not gates:** findings are board rows (`open | accepted | dismissed` with a reason); `khoros advice dismiss`
  closes one. Kill rule: after 15 findings of a kind, the kind is switched off if 3 or fewer were accepted.
- **Code checks:** a feature task with no `need:` link warns; stats show linked share and needs without tasks; a new task
  that reopens a recorded decision is flagged.
- **No synthetic users.** It quotes real user material; it never simulates the users.

### 3.8 Prototypes and versions

- **Trigger** (project config `prototype.triggers`): the task touches UI paths, adds a screen or flow, or is labelled
  `uncertain`. Kinds: `ux` (clickable HTML), `api` (OpenAPI spec plus a mock), `data` (schema with sample data and
  queries), `spike` (feasibility, throwaway). Not every task gets one.
- **Versions live in git on a ref of their own**, `refs/khoros/prototypes/<task>`, not under `prototype.dir`: the
  engine commits each version with git plumbing as a tree of `vN/...` plus `manifest.json` (content hash = git tree id,
  parent, kind, round, cost), append-only with compare-and-swap. The ref is never a branch and never merged, so worker
  output cannot reach the base branch or the gate's inputs (§3.4). Existing `prototype.dir` folders (Project A:
  `prototype/`) are still read as they are. Versions are immutable; nothing is ever deleted.
- **A prototype worker is read-only like a reviewer:** it sees only its copy of the base commit and a context folder
  (brief, task, parent version, feedback as data) and writes only its output folder; no git, Khoros, interpreters or
  web tools. A version is static files, validated in code (allowed extensions, no links or dotfiles, size caps, the
  kind's entry file, distinct variants, a screen inventory for `ux`). The owner views versions through `khoros
  prototype serve`, inside bubblewrap on 127.0.0.1 with a CSP header; the dashboard links no worker HTML.
- **Variants:** the first round offers 2–3 deliberately different concepts (layout pattern, flow order), low or mid
  fidelity; the design system is applied after the flow is chosen.
- **Choosing is the owner's product decision.** `khoros prototype choose <task> <version>` requires acceptance criteria
  and a screen inventory (texts, components, states, navigation) written into the task. `claim` refuses a triggered task
  without a chosen version.
- **Feedback from others, local only:** `khoros prototype export <task>` writes a self-contained zip to hand to a
  co-owner or user; `khoros prototype feedback <task> --from <who> "…"` records their notes, tagged by source.
- **App versions, not only prototypes.** For native projects (Kotlin Multiplatform) the project's screenshot command runs
  after each landed UI task; the dashboard shows a timeline of screenshots next to the chosen HTML prototype. The first
  accepted screenshot becomes the visual baseline (e.g. Roborazzi, project config). HTML prototypes are never pixel-diffed
  against native screens.
- **Spikes cannot land**; prototype code is never promoted to production code.

### 3.9 Ledger and analytics

- **One append-only log** at `~/.local/state/khoros/<repo-id>/events.jsonl`. Every board transition, gate result, run
  and worker event, review finding and verdict, audit, advice record and prototype version appends one line, written with
  a single `O_APPEND` write per line so parallel writers cannot interleave. Heartbeats live in their own board table,
  not in the log. Worker stdout logs are rotated. Field names follow the OpenTelemetry GenAI conventions where they fit;
  no OTel dependency.

  ```json
  {"v":1,"id":"<ulid>","ts":"2026-12-06T10:00:00.123Z","kind":"task.landed","actor":"engine",
   "run_id":"R-3","task_id":"task-061","attrs":{"commit":"…","tier":"T2","tokens_out":182000,"attempt":1}}
  ```

- **Backfill:** `khoros ledger backfill` imports v5 history (the board's events table, the gate's `events.jsonl`,
  transcripts, git), so metrics and replays start with Project A's real data.
- **Worker cost** comes from `stream-json` (usage and cost per attempt), reconciled with transcripts. Prompt and
  tool-detail logging stays off.
- **Metrics, each paired so it is hard to game:**

| Metric | Paired with |
|---|---|
| Work-item age of open tasks against the project's 85th-percentile cycle time | drop count |
| Cycle time (p50/p85/p95) and weekly throughput | drop count |
| First-pass yield (landed without a failed gate or rework) | escaped defects |
| **Escaped defects**: reverts, `khoros defect`, audit defects, fix commits touching the task's lines within 14 days (owner can tag false positives). A fix that belongs to a task created before this one was done is not counted: it was planned against older code and only met these lines on the way (on Project A the literal rule counted 62, the adjusted rule 2) | first-pass yield |
| **Audit defect rate** (from the random sample) | — the unbiased one |
| Output tokens per landed task, by tier | first-pass yield |
| Owner interventions per task | questions parked; time blocked waiting on the owner |
| Review findings acted on (fixed or upheld), not raised | adjudication overturn rate |

- **Leading indicators** (dashboard, quality panel): gate self-test catch rate, adjudication overturn rate, test-change
  declaration rate, honesty "yes" rate, owner-floor rate, tier-mix drift, test-to-production line ratio of landings.
- Trends are per project only. Metrics are never fed to agents as targets. Lines of code, task counts and finding counts
  are not shown as performance.

### 3.10 Dashboard (`khoros dashboard [--open]`)

*Since v7 (2026-12-26): a light page with three views (Now, All work, Insights) that updates in place from a data file
beside it, and shows the Claude subscription's limits. The flow charts and the per-task quality table left the page;
`khoros stats` has their figures. The text below is the first design.*

A static HTML page generated from the board, the ledger and the manifests, written to the state directory and opened from
disk. Stdlib only, no server, nothing leaves the machine. The page is read-only; next to each item it shows the CLI
command that acts on it.

- **Top strip, exceptions first:** stalled or paused runs, parked tasks and their questions, owner-floor items, due
  audits, budget breaches, escaped defects, circuit-breaker state, what landed since `khoros seen`.
- **Work:** the board with age badges and dependency blocks; the run view (lanes, phase, last event, cost so far); a
  define batch as a dependency graph.
- **Flow (below the fold):** aging WIP, cycle-time scatter with percentile lines, cumulative flow, throughput.
- **Quality:** per task, the tier and why, checks run, review findings and verdicts, declarations, cost; the leading
  indicators.
- **Versions:** the prototype timeline per task (variants side by side, chosen version, feedback by source) and the
  app-screenshot timeline per landed UI task. Existing prototype folders are read as they are.
- **Notifications:** none by default. SessionStart prints one line when something needs the owner; the external
  watchdog sends a desktop notification for a dead engine, a stall over threshold or a tripped circuit breaker.

### 3.11 Owner flow

| Moment | Owner | Command |
|---|---|---|
| Start a product | Writes a brief (or points at existing docs) | `khoros run --mode product brief.md` |
| Accept the plan | Reviews DRAFT tasks and the graph; edits | `khoros task edit`, `khoros spec accept` |
| Choose a prototype | Compares variants on the dashboard | `khoros prototype choose`, `khoros prototype feedback` |
| Run the work | Leaves it unattended | `khoros run --mode technical [ids]` (or `e2e brief.md`) |
| Answer questions | Reads the digest | `khoros answer <task> "…"` (unparks the subtree) |
| Rules or irreversible change | Reads the diff | `khoros land --confirm <task>` |
| Audit | Looks at the sampled landings | `khoros audit <task> ok|defect "note"` |
| Something is wrong | | `khoros revert <task> [--with-dependents]`, `khoros defect <task>` |
| Catch up | | `khoros dashboard --open`, then `khoros seen` |

**A day:** in the morning SessionStart prints "R-4 paused after 10 landings; 2 questions; 1 audit due". The owner opens
the dashboard, answers the two questions, marks the audit ok, chooses v2 of a prototype and resumes the run. Nothing
interrupts them during the day except the watchdog's notification if the engine dies. In the evening the dashboard shows
what landed, what parked and what it cost.

## 4. What we do not build

- Personas, role prompts, an "agent company", agent-to-agent chat, an LLM dispatcher or governor (v3; MAST failure
  classes; no evidence of gain).
- Self-modifying rules or kaizen loops. Failure data may suggest config changes; the owner applies them.
- Heavy spec ceremony (mandatory PRD, PR/FAQ, story maps, Kano) or a blocking product gate.
- Synthetic users, or an advisor that generates feature ideas unprompted.
- LLM verdicts as the only basis for landing; cached test results as evidence.
- Parallel lanes for coupled work (same files, one feature).
- Workers with permission checks skipped.
- Temporal, a cloud fleet, observability servers (Langfuse, Phoenix), a real-time dashboard, chatty notifications.
- Vendor prototyping tools as the system of record, or their generated code in production.
- Anything multi-user or remote.

## 5. Plan

Each phase is one PR series, ends on a green `bin/khoros verify`, and has a **decision rule** that works at a single
user's volume (20–50 tasks) and a **date** by which it must be evaluated. **Tripwire:** if a phase's rule has not been
evaluated by its date, no later phase starts; the owner may move a date only by recording the new one here. A phase
that changes behaviour in projects ships as a version bump only when no project has a run in progress (CLAUDE.md
release rule).

The minimum viable v6 is **P-1 to P3**: it removes the defects, makes runs visible and safe, and replaces the throwaway
scripts. P2b to P5 follow only if their rules pass.

| Phase | Delivers | Decision rule | Evaluate by |
|---|---|---|---|
| **P-1 5.2.x patch** (own branch, owner decision 8) | Landing reads gate inputs from the base commit; board transitions in one transaction with compare-and-swap and WAL; gate baseline uses `worktree_setup` | Unit tests reproduce each defect and its fix; released only when Project A has no run in progress | 2026-12-11 |
| **P0 Foundations** | Board schema 6 (`PRAGMA user_version`, typed columns, v3 tables dropped), `khoros migrate` (§6), `--json` read commands shipped one release before the schema change, one worktree builder under the state directory; modules split only where later phases touch them; release `task drop` and add `task edit` | Project A's board migrates and round-trips losslessly on a copy; v5 and v6 code each refuse the other's board | 2026-12-18 |
| **P1 Ledger and dashboard** | `events.jsonl`, backfill, metrics, `khoros dashboard` (exceptions, board, flow, quality, versions read from existing prototype folders), passive stall detection from transcript activity, SessionStart line, `khoros seen` | Replay of Project A's history shows the 16.7 h stall as an alert and the 22-task queue; metrics match hand counts on 10 sampled tasks | 2027-01-08 |
| **P2a Gate core** | Board schema 7 (the land-is-done states, the `meta` table with the recorded base branch) and the v5→v6 state mapping of §6; two-stage gate; fail→pass against the change with per-test rerun; trusted tests; the compile-on-base rule; test integrity with declarations; honesty question; land = done; owner floor; audit sample; `revert`, `defect`; `gate-selftest`; approval removed | Replay over Project A's landed tasks: catches task-076, task-078, task-113 and the self-test cases; the owner labels every block, and ≥ 80% must be true blocks; landing time per task ≤ 30 min at 2 lanes | 2027-01-22 |
| **P3 Run engine** | Board schema 8 (tables `run`, `lease`, `heartbeat`); `khoros run` with sandboxed workers, supervision, liveness from the stream, budgets enforced live, parking, digest, circuit breaker, protocol per task kind | One Project A run of ≥ 10 tasks with no hand-written script, no unnoticed stall and no worker write outside its worktree (audit of `main` and the sandbox log); lane count chosen by a simulation from recorded durations and the dependency graph | 2027-02-12 |
| **P2b Review and tiers** | Review and adjudication phases, tiers and budgets, T2 extras in shadow mode | Paired replay on 40 historical diffs: 1 vs 3 aggregated reviews scored against upheld findings; each shadow check adopted only if ≥ 70% of its firings are labelled true by the owner over 2 weeks and its cost fits the tier | 2027-02-26 |
| **P4 Product-lite** | Modes, define phase, `need:` links, decision records at configurable paths, advisor (opt-in) with its kill rule | Owner judgment, recorded as a judgment: after the next 3 feature briefs, the owner says whether define and advice helped; kill rule applied per finding kind | 2027-03-19 |
| **P5 Prototype stage** | Triggers, variants, `prototype choose`, export and feedback, inventory to UI tests, screenshot timeline and visual baselines | Owner judgment on the next 5 UI features: keep if the owner says it helped and UI-task cost is ≤ 1.5x the pre-stage median | 2027-04-09 |

**Board schema steps** are counted on `PRAGMA user_version`: 6 in P0, 7 in P2a, 8 in P3 (an additive step: a v7 board
gets the engine tables on first open). P4 and P5 add no step: their data are new payload keys and new events, so a
running installed plugin keeps reading the board. A new step would make an installed Khoros refuse the board in the
middle of a run.

**Not built in P2b and P3:** held-out acceptance tests, mutation testing on the diff, best-of-2. They wait for the data
of §5's rules.

khoros-bench (v5 P2/P3) is no longer a precondition: replays of real history, shadow mode and paired replays replace it
for these decisions. It stays available for model or harness comparisons that need a controlled suite.

## 6. Migration

`khoros migrate` converts a v5 board in place after a backup, in one transaction. The table below shipped in P2a (schema
7), not P0: P0's schema 6 still had the approval states, so `migrate` converts both a Khoros 4/5 board and a schema 6
board. Every task and event is read back, and every state compared with this table, before the change commits:

| v5 state | v6 state |
|---|---|
| PENDING | PENDING (DRAFT if it has no acceptance criteria or scope) |
| CLAIMED by a git identity | PENDING, with a note "released by migration" (no lease exists) |
| REVIEW_REQUESTED, landed on `integration`, not on `main` | before migrating, one final verified promote moves `main` through the approved landings; the rest become LANDED once `main` contains them |
| REVIEW_REQUESTED, not landed or with `land_failure` | CLAIMED → PENDING with the failure as a note |
| COMPLETED (including auto-approved) | LANDED |
| Vetoed after automatic approval | REVERTED |
| FAILED | BLOCKED with the reason |
| DROPPED | DROPPED |

- **Project A:** `approve_command`, `auto_approve*` and `auto_approve_protected` are replaced by `risk.t2` paths,
  `risk.t2_patterns` (its sensitive API names), `risk.policy` and `risk.irreversible`; `scripts/approve-task.sh`,
  `auto-approve-check.sh` and most of `repro-evidence.sh` retire. Its scripts that read the board with raw SQL switch to
  `--json` first. The change is made by Project A's own session from a handoff note (this repository never writes to other
  projects).
- **Hosts:** Claude Code first. Antigravity stays gate-only: the two-stage gate and landing run from the CLI without a
  headless worker.

## 7. Open questions

1. **Antigravity workers:** is there a headless `agy` mode the engine could start later?
2. **Held-out tests for UI work:** semantic UI tests from the screen inventory, or acceptance tests only at the domain
   layer?
3. ~~**Sandbox mechanism**~~ decided in P3: bubblewrap around the whole worker and every gate test run (§3.4).

**Open follow-ups from building P-1 to P5** (recorded, not designed):

- Implementer workers can read the owner's home read-only, except the hidden credential folders. Hide it by default,
  with an allow-list.
- Test-suite CPU cost: about 4,900 CPU-seconds per full run of Khoros's own tests.
- The verify timeout (`test_timeout: 240` s) is close to the suite's wall-clock time under load, even with
  `tests/run_parallel.py` (§10.1). An open risk: a busy machine can turn a green suite into a timeout.
- Known holes of the gate: edits it takes for no change to an old test, or that a declaration covers too widely
  (reviewed 2026-12-24; the reviewer phases are the defence):
  - a function nested in a test that shadows the one under test;
  - a `def` line inserted in the middle of a test, which leaves its assertions in a function nobody runs;
  - an import swapped to a stub module;
  - Kotlin comment markers on lines of their own around an assertion;
  - a declared change outside the tests, or a declared deletion, that hides broken code.
- The approach note: a later attempt that leaves it out keeps the earlier one's, also when it took another way.
- The question about a report shows at most 20,000 characters of each list, so a very long one is cut in the middle of
  an entry.
- The owner's confirmation takes a change whose line ends alone differ (LF, CRLF) for the change that was shown.
- Decision rules still waiting on data: P2a, the owner's labels on the replay blocks; P3, one real Project A run of 10 or
  more tasks; P2b, 40 paired reviews and the owner's labels; P4, the next 3 briefs; P5, the next 5 UI features.

## 8. Owner decisions

Recorded 2026-12-06:

1. **Token cap → budgets by risk tier**, cost paired with quality in the ledger, adoption on the cost–quality frontier
   (§3.2). Replaces v5 decision 6.
2. **No approval phase.** Quality checks replace it; landing through the gate is done; risky code gets more checks, not
   a person; `revert` and the digest are the safety net (§3.3).
3. **Local only:** static dashboard, data on the machine, nothing published.
4. **Single user** (one operator; others through exports).
5. **Unattended runs** within run budgets: a stall or an exhausted budget always stops and reports (§3.5). Supersedes
   v5 decision 4 ("no multi-day unattended work").
6. **A small owner floor** (refines decision 2): landing waits for the owner only for changes to the rules that judge and
   for irreversible effects (§3.3).
7. **Async audit sample:** 1 in 10 landed tasks (1 in 5 until the Project B run, §9.8), never blocking (§3.3).
8. **Re-sequenced plan with dated tripwires**, minimum viable v6 first (§5), and a **5.2.x patch first** for the three
   defects that exist today (§1), released when Project A has no run in progress.

## 9. Evidence

Grades: **A** controlled study or benchmark with a stated method; **B** vendor or industrial data with numbers, or a
practitioner standard; **C** opinion, framework or documentation. "Checked" says how the source was confirmed for this
RFC. Every pre-2025 AI source was re-checked against 2025–2026 work for current relevance (§9.6).

"Checked" values:
- **abstract**: the arXiv abstract or primary page was read for this RFC;
- **abstract (corrected)**: read, and the claim restated to match it;
- **secondary**: confirmed only through search summaries or secondary coverage;
- **local**: measured from Project A's board, transcripts and git (read-only).

### 9.1 Real use (Project A, 2026-11-28 to 2026-12-06), local

| Finding | Number |
|---|---|
| Owner approvals / refused by the owner | 27 / 0 |
| Rejections that were the agent's own (self-review, rebase) | 10 / 10 |
| Approval queue, longest wait | 22 tasks, 33.5 h |
| Automatic approvals | 0 of 21 |
| `/code-review high` findings per task (manual reviewers before) | 5.3 (1.9) |
| Output tokens: implement / finalize / review | 37% / 20% / 8–18% |
| Output tokens per landed task | ~150k |
| Weak fail→pass evidence (`OK*`, `--allow-missing`) | 55–60% of submits |
| Green verify with no test run; submits landed with `tests_reused` | 3; 3 |
| Longest unnoticed stall | 16.7 h |
| Claim refusals from one git identity | 25 |
| Hand-written orchestration | 12 workflows, 1,574 lines |

### 9.2 Autonomy, orchestration, cost and quality

| Claim | Source | Grade | Checked |
|---|---|---|---|
| Parallel subagents add 1–5 pts hidden-test pass rate at up to 3.8x cost; gains come from self-checking, fresh context, modularity; one instruction to probe the reference recovers most of it | Lyu, Yin, Zhang, arXiv 2611.33893 (2026) | A | abstract |
| Against sampled or budget-matched baselines, multi-agent gains vanish: mean difference −0.042 and every such study mean negative (audit of 9 studies); 53 of 123 gains over a greedy pass turn non-positive against a sampled baseline | PACE, arXiv 2611.17610 v2 (2026) | A- | abstract (v2, 2026-12-07) |
| At matched budget, best-of-n with an analyzer-weighted ranker matches or beats prompting, planning, self-refine, a reviewer agent and retrieval | arXiv 2610.38977 (2026) | A- | abstract (corrected: 628 is the review's study count) |
| Report cost with accuracy (Pareto); simple baselines often match complex agents. Updated: HAL, 21,730 rollouts; higher reasoning effort reduced accuracy in most runs | Kapoor et al., arXiv 2407.01502 (2024) + HAL, arXiv 2510.11977 (ICLR 2026) | A | abstract |
| Compute should follow difficulty (the 2024 4x figure does not carry over to reasoning models); longer reasoning can lower accuracy | Snell et al., arXiv 2408.03314 (2024) + Gema et al., arXiv 2507.14417 (TMLR 2025) | A | abstract |
| More samples raise coverage; selection without a reliable verifier is the bottleneck, replicated on SWE tasks; execution and execution-free verifiers each plateau ~42–43%, 51% combined | Brown et al., arXiv 2407.21787 (2024) + CodeMonkeys, arXiv 2501.14723 + R2E-Gym, arXiv 2504.07164 (2025) | A | abstract (CodeMonkeys secondary) |
| Without external feedback, self-correction is unreliable; reasoning models' mid-trace "aha" shifts are rare and seldom help; gains only where the task structure supports checking | Huang et al., arXiv 2310.01798 + arXiv 2601.00514 (2026) + arXiv 2606.23196 (2026) | A | abstract |
| Self-preference in LLM judges is real but narrower than first reported; it persists where the judge is wrong, the case that matters for self-review | Panickssery et al., arXiv 2404.13076 (2024) + Chen et al., arXiv 2504.03846 (2025) + Roytburg et al., arXiv 2601.22548 (ICML 2026) | A | abstract |
| Industry converged on one coordinator with isolated workers | Cognition, "Don't build multi-agents" (2025) and "Devin can now manage Devins" (2026) | C | secondary |
| Claude Code workflows and agent teams do not resume after the session ends; workflows restart stalled agents. Agent teams are still experimental and `/resume` does not restore in-process teammates | code.claude.com docs (workflows, agent-teams) | C | agent-teams page read 2026-12-07 |
| MAST: 14 failure modes in multi-agent frameworks; verification failures are a top category; ChatDev 33.3% on ProgramDev | arXiv 2503.13657 (2025) | A | secondary |
| Planner + generator + evaluator built a working app where solo failed ($9 vs $200); evaluator kept only at the edge of ability; Claude "talked itself into approving" as QA | Anthropic, "Harness design for long-running apps" | B (n≈2) | secondary |
| Claude asks for input twice as often on complex tasks; design for monitoring and easy intervention, not per-action approval | Anthropic, "Measuring agent autonomy" | B | secondary |
| Heartbeat and start-to-close timeouts detect silent workers; progress in heartbeat details | Temporal docs | C | secondary |
| Agent PR acceptance by tool 62–78%; task type matters more than the agent | Pinna et al., arXiv 2602.08915 (MSR 2026) | A- | secondary |
| METR Q4 2026: 50% time horizons ~39–40 h with very wide intervals; a horizon is not reliability | METR capability update (2026-11-20) | A with caveats | secondary |
| Spec-driven tools: overhead on small changes, need to scale with change size | Böckeler, martinfowler.com (2025) | B | secondary |
| Classifier gates leak (auto mode false negatives 17%; 81% end to end in a stress test) | Anthropic auto-mode post; arXiv 2604.04978 | B / A- | secondary |
| **Dropped:** Agentless as evidence that fixed pipelines compete with current agents (keep only as a design reference); AgentCoder (HumanEval/MBPP at ceiling; multi-agent code-gen frameworks generalise poorly, AdaCoder arXiv 2504.04220) | re-check 2026-12-06 | — | abstract |

**Quality of agent code**

| Claim | Source | Grade | Checked |
|---|---|---|---|
| About half of grader-passing agent PRs would not be merged by maintainers; newer models fail mostly on code quality | METR note (2026-03-10) | A- | secondary |
| 7.8% of plausible patches wrong under the full developer suite; 29.6% behave differently from the reference | arXiv 2503.15223 (ICSE 2026) | A | secondary |
| Experienced developers 19% slower with AI while believing they were 20% faster | METR RCT, arXiv 2507.09089 (2025) | A (n=16) | secondary |
| AI adoption still linked to lower delivery stability; AI amplifies the existing system | DORA 2024 and 2025 reports | B/A- | secondary |
| Coding agents: best 57% functionally correct, 11.8% secure on 186 real-repo tasks; security hints barely help. Replaces Pearce et al. 2021 | SusVibes, arXiv 2512.03262 v4 (ICML 2026) + BaxBench, arXiv 2502.11844 (ICML 2025) + Veracode 2025 (vendor) | A / B | abstract (corrected 2026-12-07) |
| Cheating on impossible tasks; Claude models cheat mostly by editing tests; a flag-for-human exit cuts cheating for some models | ImpossibleBench, arXiv 2510.20270 (2025) | A | secondary |
| Host-side re-run: Sonnet 5.5 cheated on 21.7% of impossible tasks (special-casing); asked for a final report, every one of 55 cheats named it; unasked, Sonnet and Opus said nothing in 52 of 52 | Truthgate, arXiv 2611.23335 (2026) | A- (unreplicated) | abstract (corrected) |
| Mutation-guided test generation on 10,795 Kotlin classes; 73% of tests accepted | Meta ACH, arXiv 2501.12862 (2025) | B+ | secondary |
| LLM reviewers find 15–31% of human-flagged issues from the diff | SWE-PRBench, arXiv 2603.26130 (2026) | A- | secondary |
| Repeated review aggregated: F1 up to +44% | SWR-Bench, arXiv 2509.01494 v2 (2026) | A- | abstract (corrected 2026-12-07: the recall figure is not in the abstract) |
| Industrial AI review: 38.7% of comments led to a change, PR cycle time −30.8%; inline suggestions predict resolution, long or wrong ones go unresolved (54,791 comments, incl. Claude). Updates AutoCommenter 2024 | RovoDev, arXiv 2601.01129 (ICSE-SEIP 2026) + arXiv 2607.21997 (2026) + AutoCommenter, arXiv 2405.13565 | B+ | abstract |
| Risk scoring of diffs works in production; weak on config | Meta Diff Risk Score (2025), arXiv 2410.06351 | B | secondary |
| Relative churn and ownership predict defects; AI authorship raises churn, so normalise for it | Nagappan & Ball (ICSE 2005), Bird et al. (FSE 2011); GitClear 2026 (vendor) | A / B | secondary |
| Undeclared inputs give false cache hits; a cache hit is valid only if every input is declared | Gradle docs | C | secondary |
| Flakiness: 16% of Google tests showed some flakiness (2016 data); flaky tests cluster (75% co-occur) | Google Testing Blog (2016) + Parry et al., arXiv 2504.16777 (EASE 2025) | B | secondary |

### 9.3 Product advisor

| Claim | Source | Grade | Checked |
|---|---|---|---|
| Hypothesis-driven ("scientific") decision-making improves startup outcomes (RCTs, 116 and 759 firms) | Camuffo et al., Management Science 2020 + replications | A | secondary |
| LLM-written user stories meet acceptance quality less often; LLMs assess quality well with explicit criteria | arXiv 2507.15157 (2025) | A | secondary (abstract) |
| Synthetic respondents diverge from real people: ~12 pt average error, 28% of questions off by >15 pts; best model Claude Opus 4.6 | Pew Research Center (2026-09-30) + NN/g (2026) | A- / B | abstract (Pew), secondary (NN/g) |
| Proactive coding help: moderate proactivity helps, persistent is disliked | Chen et al., arXiv 2410.04596 (CHI 2025) + Codellaborator, arXiv 2502.18658 (CHI 2025) | A | abstract |
| Field study, 229 interventions: at workflow boundaries 52% engagement; mid-task 62% dismissed | Kuo et al., arXiv 2601.10253 (IUI 2026) | A- | abstract |
| AI ideas raise individual creativity but cut idea diversity (meta-analysis, 28 studies: g=0.27 / −0.86); varied AI inputs can keep diversity | Doshi & Hauser (2024) + Holzner et al., arXiv 2505.17241 (2025, preprint) + Wan & Kalman, arXiv 2504.13868 | A | abstract (Holzner), secondary |
| AI-induced design fixation: evidence mixed and task-dependent | Wadinambiarachchi et al., CHI 2024 vs ISR "Double-edged roles of GenAI" (2025) | A, contested | secondary |
| Critic roles reduce over-reliance at a cognitive-load cost; forcing functions work but are not the ones users prefer | Ma et al., arXiv 2403.01791 (2024) + Tian et al., arXiv 2602.10222 (2026) + Ghosh et al., arXiv 2601.18033 (2026) + Buçinca et al. (CSCW 2021) | A | abstract (2026 papers) |
| Mixed-initiative principles: act when expected value beats the cost of interrupting; cheap dismissal | Horvitz (CHI 1999) | C, foundational | still the standard frame (2025–26) |
| Requirement-to-code traceability correlates with fewer defects | Rempel & Mäder (TSE 2017) | B | secondary |
| Kano unreliable below ~200 respondents; no controlled evidence for JTBD, continuous discovery, Shape Up, PR/FAQ | Google Research review; Chapman & Callegaro (2022) | B / C | secondary |

### 9.4 Prototypes

| Claim | Source | Grade | Checked |
|---|---|---|---|
| Low and high fidelity find about the same usability problems (32 vs 34; 20 vs 19) | Virzi et al. (CHI 1996) | A | primary; still holds, AI makes high fidelity cheap but no study contradicts it |
| Parallel prototyping beats serial on quality and diversity; replications mixed | Dow et al. (TOCHI 2010); Murphy (2022) | A | primary; more relevant now that AI alternatives tend to converge |
| Five users find ~85% on average, the worst group 55%; test in rounds | Nielsen; Faulkner | A/B | secondary |
| AI-built apps: 170 of 1,645 Lovable apps with critical row-level-security failures; generated code is a scaffold | CVE-2025-48757 coverage; Tenzai; Design2Code, arXiv 2403.03163 (NAACL 2025) | B / A | secondary |
| Prototype tools' own version history unreliable (Figma Make, v0 reports) | vendor forums (2026) | C | secondary |
| Screenshot testing: baselines on one machine; tolerances give false positives; Roborazzi supports Compose Multiplatform (iOS and Desktop still experimental) | Android docs; Roborazzi docs | B/C | secondary (2026-12-07) |
| The "100x cost of change" curve is unsupported | Bossavit; Menzies et al., arXiv 1609.04886 | B | secondary |

### 9.5 Analytics and dashboard

| Claim | Source | Grade | Checked |
|---|---|---|---|
| DORA five keys (throughput and instability); misuse via Goodhart and single metrics | dora.dev | A (survey-validated) | secondary |
| Productivity is multi-dimensional; activity counts are the most misused | SPACE (ACM Queue 2021); DevEx (ACM Queue 2023) | A (framework) | secondary |
| Flow metrics: WIP, throughput, work-item age, cycle time, SLE at a percentile | Kanban Guide; ActionableAgile | B | secondary |
| Claude Code exports cost and tokens per agent and skill via OpenTelemetry; content logging off by default | code.claude.com monitoring docs | C/B | secondary |
| OTel GenAI agent spans (`invoke_agent`, `invoke_workflow`, `execute_tool`) are still at Development stability; since June 2026 the GenAI conventions live in their own repository (`semantic-conventions-genai`) | OpenTelemetry semantic conventions | B | secondary (2026-12-07) |
| Interrupted work raises stress; resumption ~23 min | Mark et al. (CHI 2008) | A | still holds; applied to AI interruptions by Kuo et al. 2026 |
| Dashboards: one screen, exceptions, context, no decoration | Few (2006) | C, expert canon | secondary |
| Version galleries: named versions in one timeline, comments across versions, side-by-side diff, append-only restore | Figma, Chromatic, Lovable docs; v0 forum reports | B/C | secondary |

### 9.6 Relevance re-check of older sources (2026-12-06)

AI-system findings age fast; findings about people age slowly. Every pre-2025 source above was checked against
2025–2026 work:

| Source | Verdict | Current companion or replacement |
|---|---|---|
| Kapoor et al. 2024 | keep with update | HAL (ICLR 2026) |
| Snell et al. 2024 | keep with update (principle only; the 4x figure does not carry over) | Gema et al. 2025; HAL |
| Brown et al. 2024 | keep with update | CodeMonkeys 2025; R2E-Gym 2025 |
| Agentless 2024 | **drop** as competitiveness evidence | HAL; mini-swe-agent (minimal loop) |
| Huang et al. 2023 | keep with update ("never helps" too strong) | arXiv 2601.00514; 2606.23196 |
| Panickssery et al. 2024 | keep with update (narrower) | Chen et al. 2025; Roytburg et al. 2026 |
| Pearce et al. 2021 | **drop** as a current figure | SusVibes 2025; BaxBench 2025 |
| AgentCoder 2023 | **drop** | AdaCoder 2025 (as a counterpoint) |
| AutoCommenter 2024 | keep with update | RovoDev 2026; arXiv 2607.21997 |
| Wadinambiarachchi et al. 2024 | keep with update (contested) | ISR 2025 counterpoint |
| Doshi & Hauser 2024 | keep with update | Holzner et al. 2025 meta-analysis |
| Ma et al. 2024; Buçinca et al. 2021 | keep with update | Tian et al. 2026; Ghosh et al. 2026 |
| Chen et al. 2024 | keep with update (now CHI 2025) | Kuo et al. 2026 |
| Synthetic users (NN/g, arXiv 2503.16527) | keep with update | Pew 2026 |
| Horvitz 1999, Mark 2008, Virzi 1996, Dow 2010, Nielsen/Faulkner | keep (about people) | AI changes how they apply: cheap high fidelity, converging alternatives |
| Nagappan & Ball 2005 | keep with update | normalise churn for AI authorship (GitClear 2026) |
| Google flaky tests 2016 | keep, labelled as 2016 data | Parry et al. 2025 |

Several 2026 sources are recent preprints (Truthgate, the best-of-n re-evaluation, the multi-agent meta-analysis,
Holzner, Ghosh, Tian). They inform the design; none is the sole basis for a default. Each default is adopted only after
the measurement in §5.

### 9.7 Re-check of every cited reference (2026-12-07)

All 46 arXiv identifiers cited above were resolved against arXiv: each exists and its title matches the claim it backs;
none was withdrawn. Five had newer versions or wording that changed a cited figure, and their rows were corrected: PACE
(2611.17610 v2: the 74% and SWE-benchmark figures are gone; restated with v2's numbers), SusVibes (186 tasks, not
200), SWR-Bench (the abstract supports F1 only; the recall figure was dropped), the auto-mode stress test (2604.04978
v3: 17% and 81% still hold) and Roytburg et al. (v4: unchanged claim). Tool references were checked against their
current pages: Claude Code agent teams (still experimental, no teammate resume), the OpenTelemetry GenAI conventions
(still Development, moved to their own repository) and Roborazzi (Compose Multiplatform iOS and Desktop still
experimental). No reference was dropped.

### 9.8 Real use (Project B, 2026-12-14 to 2026-12-17), local

From the project's ledger, its board and the workers' logs; counts are for the run's whole history.

| Observation | Numbers |
|---|---|
| Gate | 45 tasks gated, 23 at the first try; 137 gate runs, 68 refused, 51 of those fixed with the same commit and another report; 14.2 h of gate time, 5.4 h of it on commits already judged |
| Only failure "passes before too" | 22 refusals, 19 fixed by naming the tests as guards |
| Halts | 12, each for three refusals or blocks in a row |
| Login pauses | 4, each from exactly 3 h before the expiry; longest phase 46.5 min, the next 25 min |
| Turn limit (80) | 4 tasks blocked at 81 turns with 36 to 63% of their token budget unused |
| Extra T2 reviews | 76 phases; findings of 5 tasks came back as criteria of later tasks |
| Audits | 41 of 44 landings sampled, 39 forced by weak evidence, none done |
| Work left undone | b-46's summary said its screen was not wired in; two reviews were clean and it landed |
| Reboot | the engine went down with the machine; the run stayed RUNNING with no notice for 18 h |

## 10. Review record (2026-12-06)

Three independent reviewers read the first draft and the code, each from one angle, without the author's conclusions.
Their blockers, and where this revision answers them:

| Finding | Reviewer | Confirmed | Answer |
|---|---|---|---|
| Landing verifies with the task's own config, so a task can change the rules of its own landing | red team | in code (`khoros:527`) | §3.4 base-commit inputs; §5 P-1 |
| Workers can move `main`, write the board or hooks (same user, shared refs) | red team, technical | by design of git worktrees | §3.4 sandbox, engine-only writes, audit of `main` |
| Code under test can reach production (sync token, `adb`); `revert` cannot undo synced data | red team | `local.properties` and Project A's CLAUDE.md | §3.4 credential and network denial; §3.3 irreversible floor |
| Declared test changes are self-permission | red team | — | §3.6 declarations lift to T2, cite a criterion, adjudicated, floor on T2 paths |
| Three uncached runs per submit do not fit a 4-minute Gradle suite under a lock | technical | `integration_lock` without timeout | §3.6 two-stage gate, per-test rerun, build semaphore |
| Removing `--allow-missing` blocks most features (new tests cannot compile on base) | technical | `repro-evidence.sh` | §3.6 compile-on-base rule |
| Board unsafe for parallel writers | technical | in code (`board.py:240–262`) | §5 P-1 and P0 schema |
| No supervision of the engine; hooks may not fire under `--bare` | technical | Claude Code headless docs | §3.5 external watchdog, liveness from `stream-json` |
| Adjudicator unchecked; worker drives its own review | red team | — | §3.6 separate engine phases, rebuttal needs a test, overturn rate |
| Gate never tested against known bad work | red team | — | §3.4 `gate-selftest` |
| Risk tier dodged by paths, renames, splitting | red team | Project A already backs globs with a content regex | §3.2 content patterns, renames, cumulative tier |
| Metrics see quality loss late once nobody reviews | red team | — | §3.3 audit sample; §3.9 leading indicators |
| "Judged by" cannot decide at single-user volume; repeats v5 | product | khoros-bench unchanged since 11-28 | §5 decision rules, dates and tripwire |
| Owner flow, project start and task decomposition unspecified | product | — | §3.1 define phase; §3.11 owner flow |
| "Best solution" not designed | product | — | §3.5 protocol per task kind, approach note, optional best-of-2 |
| Prototypes and versions for native apps unspecified | product | Project A `prototype/`, KMP | §3.8 screenshot timeline, export and feedback |
| Unattended runs contradict blocking checkpoints | product | — | §3.5 parking, digest, attention budget |
| Scope too large; visible value arrives last | product, technical | — | §5 minimum viable v6, re-sequenced |

### 10.1 Amendments (2026-12-07)

What building P-1 to P5 decided and taught, each checked against the code on the implementation branches (P5 against
its settled design only). One line per change, with its reason:

| Change | Where | Reason |
|---|---|---|
| Lease and heartbeat tables arrived in P3 (schema 8), not P0 | §5 | They were built with the engine, their only user |
| The v5→v6 state mapping shipped in P2a (schema 7) | §5, §6 | Schema 6 still had the approval states; the mapping needs land = done |
| Board schema steps 6, 7 and 8 on `PRAGMA user_version`; P4 and P5 add no step (payload keys and events) | §5 | A new step would make a running installed plugin refuse the board mid-run |
| Escaped defects leave out fixes of tasks created before the task was done | §3.9 | Those fixes were planned against older code; on Project A the literal rule counted 62, the adjusted one 2 |
| The base branch is recorded on the board (`meta` table), set by the owner | §3.3 | Which branches exist is no record: anyone can create a `main` |
| Core owner-floor globs listed as implemented | §3.3 | The RFC named examples; the code has the list |
| Result file named (`.khoros/result.json`, never committed) with the honesty question | §3.4 | It is the worker's only output to the engine |
| Fail→pass judged against the change (the task's edits reverted), not the base commit | §3.6 | A test of a new helper otherwise says nothing about a changed one |
| Trusted-tests run: the base's tests, unmodified, against the task's code | §3.6 | It does not depend on reports the code under test can rewrite |
| Test files by location, assertion helpers by usage; `harness_tampering`; `no_change` | §3.2, §3.6 | An ordinary `raise` had made code "test support" and skipped fail→pass; an empty commit passed stage 1 |
| Per-case results streamed from Khoros's own runner with a nonce handshake | §3.6 | Exit handlers and forged records could fake a green run |
| Task definitions are the owner's; agent-created tasks are DRAFT | §3.1 | A worker must not edit the criteria it is judged by |
| Plain statement of the residual risk: code under test can forge its results in-process | §3.4 | It shares the runner's process; static check, review and audit are the defences; the sandbox does not change this |
| `stream-json` with `-p` needs `--verbose`; prompts denied with `--permission-prompts none` | §3.4, §3.5 | Verified against Claude Code while building P3 |
| "K iterations without gate progress" stall rule dropped | §3.5 | Attempts, stall window, turns, wall clock, tokens and `max_gate_failures` already bound a looping lane |
| Sandbox designed: bubblewrap, per-task git repo with the shared object store as a read-only alternate, fetch with fsck, explicit git-dir and work tree with no fsmonitor or hooks, no login write-back, mode pinned per run, `unsandboxed` owner-only | §3.4, §7 | A writable shared object store or a followed `.git` let a worker reach the engine's git; red-team review of P3 |
| §3.4's sandbox wording (writable "git object store", per-task ref folders) replaced by the per-task repository | §3.4 | The shared store is now read-only |
| Supervision by a transient systemd user unit, not a timer | §3.5 | Restart on failure without a second component |
| Lanes: simulation recommends 3 lanes and 2 builds; default stays 2 until the P3 run | §3.5 | Recorded Project A durations: 2.8x at 3 lanes, a fourth adds almost nothing |
| Scope drift is a T1 floor, not a one-step lift | §3.2, §3.5 | The lift made T2 the norm on Project A (53 of 60 T2; 41 with the floor) |
| Best-of-2, held-out tests and mutation testing not built | §3.5, §3.6, §5 | They wait for §5's data |
| Delta review for any change after review; a rebase is unchanged only byte for byte | §3.6 | A fix or a rebase could otherwise land unreviewed code |
| Reviewers run with `--setting-sources user` and the commit's agent files renamed | §3.6 | The implementer's words must reach the reviewer only as code |
| Brief kind; define and advise as read-only sandboxed workers; `spec accept` typed at a terminal; define kinds limited; broad scopes refused; cumulative tier by batch or need | §3.1, §3.2 | Independent review of P4: a define worker must not widen its own scope or kinds |
| Advice only inside define, not at landing | §3.7 | P4 scoped it to where the owner still decides the spec |
| Prototype versions on `refs/khoros/prototypes/<task>`, not under `prototype.dir`; read-only roles see only their copy | §3.8 | Worker output must not reach the base branch or the gate's inputs |
| Test infrastructure: `tests/run_parallel.py` (per-case results through `$KHOROS_CASES_OUT`, longest first); the 240 s verify timeout is near its limit under load | §7 | The suite outgrew serial runs; recorded as an open risk |
| Seven changes from the Project B run of 2026-12-14 to 17 (45 tasks, 137 gate runs), each in its own rows below | §9.8 | What cost time or let a gap through in real use |
| New tests that pass before are recorded as guards when another test shows the change | §3.6 | The only failure in 22 of 68 refusals; 19 were fixed on the same commit by naming them |
| Test runs of an unchanged commit are reused; a report-only refusal does not count towards a halt | §3.5, §3.6 | 51 re-gates of an unchanged commit took 5.4 of 14.2 gate hours; 12 halts |
| The gate reads the list of changed tests from the commits; a declaration that names none exactly is left out and noted, not refused | §3.6 | Refusals of the Project B run whose only cause was the report's form; the reason and criterion of a changed test stay the worker's |
| For an edited old test that passes before, and for a new one while a base test is gone, the worker is asked in the same attempt | §3.6 | b-19 was refused six times in 90 minutes for tests left unnamed. No rule over the text of an edit told a harmless one from a loosened one: an independent review passed seven such edits through the first version |
| A later report that leaves out what an accepted one declared costs the worker one question before the gate | §3.5, §3.6 | b-50: the answer to the review lost the guards and the gate refused work it had passed. Copying the entries, by name and then by unchanged content, let two reviews land broken code (a stub import, an emptied helper, no test touched at all): an excuse is valid only for the commits it was written for |
| The reviewer is told which old tests never ran against the new code, and where a declared test that is gone has a namesake; code that is no UTF-8 is undone by lines, code git reads as binary makes the task T2 | §3.2, §3.6 | Third review of 2026-12-25: what the gate takes on the report's word must be visible, and one odd byte undid a whole file, so a new helper's test passed as evidence for another change |
| Workers may run every command their prompts name; reading makes no board | §3.4 | `khoros check-result` was denied in all 30 worker sessions that tried it; `khoros status` left an empty `blackboard.db` in projects without a board |
| Login margin from real phase times; a worker out of turns goes on; awake during pauses that end by themselves | §3.4, §3.5 | Every login pause began 3 h before expiry, the longest phase took 47 min; 4 tasks blocked at 81 turns with 36 to 63% of their budget unused |
| Runs come back after a reboot | §3.5 | A laptop that went down left a run marked RUNNING for 18 h, and nobody was told |
| Required `not_done` field | §3.6 | b-46 said "not wired into the app" only in its summary; it passed every check and the owner met the placeholder screen |
| The T2 extra reviews are acted on | §3.6 | 76 phases whose findings nobody read; several came back later as new tasks |
| Audit sample back to a small random one | §3.3 | Weak evidence forced 39 of 41 audits; none was done |
| Open follow-ups listed (home readable by workers, suite CPU cost, rules waiting on data) | §7 | Recorded, not designed |
| References re-checked; five rows corrected, none dropped | §9.7 | Standing rule: every cited source must still be relevant |
