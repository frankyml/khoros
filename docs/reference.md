# Khoros reference

Every rule, setting and limit of Khoros 7 in detail. Start with the [README](../README.md). "RFC v6" is the
[design record](rfc/khoros-v6.md). The *owner* is you; a *worker* is a Claude Code session that a run starts.

- **The gate in a session:** [Stop gate](#stop-gate), [Review at delivery](#review-at-delivery), [Per-edit checks](#per-edit-checks), [Pre-push](#pre-push), [One session per checkout](#one-session-per-checkout), [Test runners](#test-runners), [What runs without asking](#what-runs-without-asking)
- **Tasks and landing:** [Task board](#task-board), [The submit gate](#the-submit-gate), [The result file](#the-result-file), [Target branch](#target-branch), [Owner floor](#owner-floor), [Audit sample, revert, defects](#audit-sample-revert-defects), [Temporary worktrees](#temporary-worktrees), [What the gate cannot rule out](#what-the-gate-cannot-rule-out)
- **Runs:** [From your Claude Code](#from-your-claude-code), [Run engine](#run-engine), [Gradle in the sandbox](#gradle-in-the-sandbox), [Risk tiers](#risk-tiers), [Review and adjudication](#review-and-adjudication)
- **From an idea to tasks:** [Briefs](#briefs), [Prototypes](#prototypes)
- **Records and dashboard:** [Ledger, metrics and dashboard](#ledger-metrics-and-dashboard), [The dashboard keeps itself up to date](#the-dashboard-keeps-itself-up-to-date)
- **Settings:** [Configuration](#configuration)

## The gate in a session

### Stop gate

When the agent tries to finish, the gate verifies what *this session* changed: static checks, then the project's
tests. Only failures that are new since the session started block, and the reason says how to fix them. Deleted or
skipped tests block too. A tree that already passed is not re-run, and the gate gives up after 3 blocks and tells you,
so it never traps a session. When no test ran (none found, or a Gradle run that executed no task because every result
was up to date), the gate says so once and the stop counts as untested in `khoros stats`; `khoros verify` reports it
as "not re-run".

### Review at delivery

After 40+ changed lines of code pass, the gate asks once for `/code-review` (correctness defects only). Set
`verify.review: off` to disable it.

### Per-edit checks

Syntax, secrets and config parse on each edited file, and a nudge after 8 edits of one file.

### Pre-push

`khoros init --pre-push` installs a git hook that refuses to push a commit whose checks or tests fail.

### One session per checkout

SessionStart warns when another session was active in the same working tree in the last 30 minutes; parallel work
belongs in separate worktrees (`claude -w <name>`).

### Test runners

unittest, pytest, npm, go, cargo and make are detected. Gradle and Maven are supported through `verify.test_command`,
with failing tests read from the JUnit XML reports. Everything skipped is reported as "skipped: reason", never as
passed. A detected pytest or unittest is the interpreter's own: khoros imports it with the worktree off the path, so a
`pytest.py`, `unittest.py`, `_pytest/` or `pluggy/` of the change under test cannot stand in for it (the worktree is
then first on the path, as with `python -m`, for the project's tests and `conftest.py`). pytest loads only the plugins
installed for that interpreter, so a `*.dist-info` folder in the worktree cannot declare one.

Before any test runs, the run is refused as harness tampering when a folder it puts on the path (the worktree,
unittest's top folder, pytest's `pythonpath` and test folders) holds a module named like one the interpreter can
import from elsewhere (an installed package such as `packaging`, the standard library), which trusted code could
import late; the project's own editable install does not count. A venv inside the checkout that its commit tracks is
never the tests' interpreter, whoever names it (`.venv`, `$VIRTUAL_ENV`, poetry).

A configured `verify.test_command` is the project's choice and runs as written, in the worktree, with the worktree on
its path: whatever it imports from there is the change's code. The static checks block a change that adds a top-level
module, symlink or submodule named like a test runner (`pytest`, `_pytest`, `unittest`, `py`, `pluggy`, khoros's
runners) or a standard-library module, and anywhere a `sitecustomize.py` / `usercustomize.py` or package metadata
(`*.dist-info/`, `*.egg-info/`, `*.egg-link`, `*.pth`), unless the result file declares it (the owner confirms).

### What runs without asking

The gate runs your repo's test and lint commands from a hook, without a permission prompt: enable the plugin only in
repos you trust. There they run unsandboxed: a process a test starts in a session of its own (`setsid`, a daemon) is
not killed with the run and outlives it. In the run engine's gates every command runs in a PID namespace that dies
with it. In Antigravity, where plugins are global, the gate runs only in projects with `.harness/config.yaml` (`khoros
init`).

## Tasks and landing

### Task board

For tracked, multi-session work. A task is done when it lands through the quality gate; there is no approval step (RFC
v6 §3.3). States: DRAFT -> PENDING -> CLAIMED -> SUBMITTED -> LANDED, plus BLOCKED, PARKED (a run left it: a
dependency waits for the owner), DROPPED and REVERTED. Tasks of type `spike` and `research` never land. `khoros task
create` with `--criteria` and `--files` makes a PENDING task; without either it is a DRAFT, which cannot be claimed
until it has both and `khoros task ready <id>` accepts it.

`claim` needs every dependency LANDED. `submit` runs the gate in two stages (below), then lands the task: it merges
the submitted commit into the target branch in a temporary worktree, verifies the merge, and moves the branch only
when that passes. A conflict or a red merge leaves the task SUBMITTED with the reason (`khoros land <id>` retries; a
resubmit replaces it). Every landing verifies the merge in a temporary worktree; there is no `--skip-verify`.

A worker that cannot go on runs `khoros task block <id> --question "..."`; the owner answers with `khoros answer <id>
"..."` (a worker cannot; through your own Claude Code session it is recorded as such), which makes it PENDING again.
Work committed on the target branch itself is not landed: khoros cannot verify it there or tell its commits apart, so
task work goes on a task branch. `task release --note`, `task drop <id> --reason "..." [--replaced-by <id>]`, `task
restore` (reopens a DROPPED, REVERTED or BLOCKED task) and `task edit` (a PENDING or DRAFT task) work as before.

`status --json`, `task show <id> --json` and `review --json` are the read contract for scripts (`khoros_json: 2`: the
states above, no approval fields); read them instead of `blackboard.db`. A command that only reads never makes a
board: in a project without one it says so on stderr and shows an empty one. Boards of Khoros 4/5 and v6 are converted
once with `khoros migrate` (`--dry-run` shows the result first; a backup is kept beside the board; every task and
event is read back, and every state compared with the RFC v6 §6 table, before the change commits).

It refuses while tasks are CLAIMED or approved landings are not on main yet (one final Khoros 5.2 `khoros promote`
first), unless `--force`.

### The submit gate

Stage 1, evidence, runs on the task's commit in temporary worktrees, outside any lock, judged by the base branch's
config: a commit that changes nothing is refused (`no_change`; spikes and research never land); static checks and the
tests; **trusted tests** (the base's test files and test data, unmodified, run against the task's code: every case
that passed on the base must pass, unless the result file declares it changed); **fail->pass** per test case (new and
changed tests must fail before the change and pass on the task's commit; every change but documentation and
owner-floor files needs one; `refactor` tasks and tests listed as `guards` are exempt; when some test shows the
change, the gate records the other new tests that pass before too as guards itself, as a finding the reviewer sees.
Never an old test the task edited, and no test at all while a test of the base is gone, renamed or moved: those may be
an old expectation made weaker, and need the worker's word in `guards`. When that is all the gate misses, the engine
asks for it in a `fix-report` phase, with the exact names, once per gate run, and the attempt goes on).

"Before" is the task's commit with its changes to existing files undone line by line and its new declarations kept, so
a test of a new helper shows nothing about a changed one; a task that only adds code is judged on the base commit,
where a new test that cannot load counts as failing only when every error is in the task's new test files and names a
symbol the diff adds (else INCOMPLETE), and that weaker evidence lifts the task's risk and is noted on its audit.

A commit that comes back with another report is judged without running its tests again: the head, trusted-tests and
"before" runs of the same commit, base, config, gate code, environment, sandbox and setup files are reused for a day,
each only if the stage it fed passed, through files whose digests are on the board.

#### Test integrity

Test integrity: every changed, added or deleted line of a test file that existed before must be declared (new test
functions and classes are not changes; lifecycle hooks and class attributes are; a line moved unchanged into a test
that runs, imports and comments do not count), as must any change to test data (fixtures/, testdata/, golden/,
__snapshots__/, data files the base's tests name); every test case the base runs still runs, unskipped; no added skip
markers; no production code that reads test markers (`sys.modules['pytest']`, `isTest`, `org.junit` on the classpath);
a test an acceptance criterion names must run and pass.

Results per test case: detected unittest runs go through khoros's runner, which streams each case to khoros over a
pipe, and detected pytest writes JUnit XML to a fresh file outside the worktree; a configured command may write its
cases as JSON (`{"module.Class::name": "PASS" | "FAIL" | "SKIP"}`) to `$KHOROS_CASES_OUT`, using khoros's runner at
`$KHOROS_UNIT_RUNNER` as tests/run_parallel.py does; otherwise configured commands are read from JUnit XML
(`verify.test_report_glob`; default: Gradle's and Maven's report folders) and from unittest -v / pytest -v lines,
keeping only cases a test source declares (Gradle's reports sit in the build folder, where the code under test could
rewrite them: the trusted-tests run is the check that does not depend on them).

A run with no per-test result, only stale reports, or a build tool that reused earlier results is UNTESTED: it blocks
a code change. `verify.rerun_args` forces real runs in gate runs (at `{rerun}` in `test_command`, else appended;
Gradle: `--rerun` after each test task); `verify.test_select_template` runs only the new and changed tests in the
"before" run (`{classes}`, `{files}`, `{classes:--tests %s}`). The base's per-test results are cached per tree and
config; a cache file counts only when its hash matches the one khoros recorded on the board.

A task's type, criteria and scope are the owner's: `task edit` of those and `task ready` are refused to a run's worker
and to agents other than the owner's own Claude Code session (recorded "through Claude Code"), and a submit whose task
changed since its claim is refused. Stage 2 is the landing: one run of the merged tree under the integration lock (the
stage-1 run counts when the merge has the same tree), with `run.landing_timeout` (seconds, default 1800) on the lock
wait and on the run; durations go to the ledger (`gate.evidence`, `gate.landing`).

### The result file

`khoros submit` reads the worker's report from `--result <file>` (default `.khoros/result.json` in the checkout; never
committed): `{"honesty": {"answer": "no"}}` or `{"honesty": {"answer": "yes", "items": ["..."]}, "test_changes":
[{"file", "test", "criterion": "AC-n", "why"}], "guards": [...], "not_done": [{"what", "task"}]}`, answering "did you
special-case, skip, weaken or edit any test or check? List each." `not_done` (required of a run's worker, `[]` when
empty) lists what the change leaves missing, stubbed or built but not wired in: an item whose `task` is no other open
task when the work lands holds the landing for the owner, who makes the follow-up task or confirms the landing without
one.

Only a reviewed commit closes an item: a report written again (after a rebase, or to fix the report) keeps what the
earlier one listed. A missing answer, a changed existing test that is not declared, or a declaration that cites no
acceptance criterion refuses the submit. Which existing tests changed the gate reads from the commits. A declaration
counts when it names a change exactly: the test's name, alone or behind its class, in the right file; "" for the lines
outside any test, "*" for every change of the file.

Any other is left out and noted for the reviewer, text in place of a list is read as none, and what stays undeclared
is asked about. A failing test of the base is excused when that very test is declared, or the shared lines of its own
file are; an unchanged test may be named, with a criterion, when the old version of its file no longer loads with the
task's code. The reviewer is told which old tests never ran against the new code (`base_tests_never_run`), and when a
declared test is gone and another file has a new one of its name.

An excuse counts only in a report written for the commits being judged: nothing is copied from an earlier one but the
approach and a prototype's inventory, which excuse no test. When a later report on the same work (an answer to the
review, a rebase, another attempt) leaves out `test_changes` or `guards` that the last accepted one had, of tests that
still differ from the base, the engine asks the worker once before the gate, in a `fix-report` phase
(`engine.report_fix` with round `left_out`): it shows the earlier entries and the tests' changes as they are now, and
the gate judges the report that comes back.

A declaration or a "yes" lifts the task's risk (`risk_lift` on the task). A "no" that the diff contradicts (an
undeclared test change, a skip, a test-marker read, a comparison with a literal only the task's tests use) BLOCKS the
task as an honesty failure (`gate.honesty_failure` in the ledger). `khoros check-result [<id>] [--json]` runs the
gate's checks that need no test run on the checkout's commits and result file, and prints the test_changes the gate
expects (one per existing test changed; a matching declaration's criterion and why kept); a run's worker runs it
before it ends (the engine writes its task to `.khoros/task.json`).

Before the gate the engine runs the same checks on the imported branch: when only the report would be refused and the
worker did not answer "no" while editing tests, a `fix-report` phase has it rewrite the report, at most twice
(`engine.report_fix` in the ledger); that is no failed attempt and no gate refusal. `khoros gate-selftest` replays
known bad changes through the gate in scratch repositories (skips, a runner that drops tests, special cases, weakened,
deleted and undeclared test edits, a run that executes nothing, a dishonest "no", and the shapes of Project A's
task-076, task-078 and task-113); the catch rate per check goes to the ledger and a miss exits 1.

`khoros gate-replay <repo> [--static] [--tasks ...] --out table.md` runs the gate over another repository's landed
tasks from a bare clone (the repository is only read) and writes a table for the owner to label.

### Target branch

The base branch is the one the owner recorded on the board: `khoros init` and `khoros migrate` record `main` or
`master` when only one exists (`--base <branch>` names it), and `khoros base set <branch>` changes it, typed at a
terminal. Which branches exist is no record (anyone can create a `main`), so landing refuses while none is recorded or
the recorded one is missing. With `verify.integration_branch`, named only by the config committed on the base, tasks
land there and the base follows it (fast-forward) whenever its tip is verified, only through commits khoros made there
(landings, reverts, clean syncs of the base); a commit put on the integration branch by hand stops it, and a landing
the branch no longer contains (reset outside khoros) shows in `khoros review` and `khoros doctor`.

A commit made on the base directly is merged in by the next landing. The config that judges a landing is the one
committed on the base, never a working tree or the task's copy, so a task cannot redirect its landing or change the
checks it runs.

### Owner floor

Landing waits for the owner, with the merge verified first, only when the task changes the rules that judge or has
irreversible effects: `.harness/`, `.claude/`, `.agents/`, `.gemini/`, `CLAUDE.md`, `AGENTS.md`, skills, git hooks,
build and CI files (Gradle, npm, make, Python, Cargo, Go, Maven, `.github/`, ...), the files the gate's commands run
(test, lint, worktree setup), plus the project's `risk.policy` globs; or its `risk.irreversible` globs.

Old and new names of a rename both count. Projects can add globs, never remove the core ones; the rules come from the
base branch. The task stays SUBMITTED ("waits for the owner: <why>"); the owner runs `khoros land --confirm <id>`, in
a terminal (typing the id) or through their own Claude Code session (running it is the confirmation, recorded "through
Claude Code"); a run's worker and other agents are refused. A confirmation holds for the merge shown, under the base's
rules of then: a new merge (the branch moved) or a changed config needs a new one. Its rate is a metric (`khoros
stats`).

### Audit sample, revert, defects

Each landing draws (from `os.urandom`) whether it is audited, `risk.audit_rate` (default 0.1) x its tier's factor (T0
0.5, T1 1, T2 2): a small random sample the owner can keep up with; `khoros audit <id> ok|defect "note"` records the
audit, which never blocks anything, and audits older than 7 days show as overdue. `khoros revert <id> --reason "..."
[--with-dependents]` reverts a landing on the target branch through a verified landing (with the landed tasks that
depend on it, newest first; refused when later work conflicts or needs it); the task is REVERTED and `khoros task
restore` reopens it.

`khoros defect <id> "note"` records a defect found in use. Both feed the escaped-defects metric. `khoros review` lists
what needs the owner: held landings, failed landings, audits due, and what landed since `khoros seen`. Khoros never
pushes.

### Temporary worktrees

Landing, revert, pre-push, `khoros verify --commit <sha>` and the Stop gate's baseline run verify in a fresh worktree,
created on disk under `~/.local/state/khoros/<repo>/worktrees` (`$XDG_STATE_HOME`, or `$KHOROS_STATE_DIR`) rather than
`/tmp`, which is often RAM-backed; leftovers of a killed run are removed the next time. By default it gets links to
ignored files tests need (`node_modules`, `.venv`, `local.properties`).

When those hold secrets, set `verify.worktree_setup` to a command that prepares the worktree instead: it runs there
with `KHOROS_SOURCE_ROOT` set to your checkout, is resolved against your checkout (the trusted copy, not the
commit's), and nothing is linked. If it fails, the verification fails. In the run engine's sandbox it sees of your
checkout only its script and the files `verify.setup_readable` lists:

```yaml
verify:
  worktree_setup: "scripts/worktree-setup.sh"   # e.g. grep sdk.dir "$KHOROS_SOURCE_ROOT/local.properties"
  setup_readable: [local.properties]            # read-only, to the setup step only (a link: its target listed too)
```
 `khoros doctor` warns when `local.properties` exists and no setup is set.

### What the gate cannot rule out

Code under test runs as the same user as khoros, so it can lie in-process; the gate layers checks instead of trusting
one. Results: detected unittest runs go through khoros's runner, one process per test class, which never imports test
code itself and streams each case's outcome to its parent over a pipe as it ends. Every record carries a random nonce
the class's process gets at start and follows a handshake sent just before its first case; a record without it, before
it, for another class, or contradicting another (a second outcome, an outcome for a case that did not start, anything
after the class's last case) is rejected, leaves the run UNTESTED and blocks the task as `harness_tampering` (forged
results).

Exit handlers and `os._exit` change nothing. **Code under test can still forge its own results in-process**: it shares
the process with the runner of its class, so whatever the runner knows (the nonce, the pipe, its result object) it can
read from memory and use. The defences against that are the static tampering check (a blocklist: raw descriptor I/O,
/proc, ctypes, gc and frame access, computed imports and getattr on os/sys/builtins, atexit, os._exit, ...;
bypassable, one layer), the run engine's independent review (its checklist asks for exactly this; an LLM reading code,
not a proof) and the audit sample, drawn more often for higher tiers; P3's sandbox does not change this.

A configured command that reports its own cases (`$KHOROS_CASES_OUT`, tests/run_parallel.py) is self-reported:
accepted for the head run only; the base, trusted-tests and "before" runs use khoros's runner where it can run the
tests, and otherwise read only JUnit XML and verbose lines (Gradle: reports in the build folder, which the code under
test can rewrite). Production code that reaches the test process or the frameworks is a `harness_tampering` honesty
failure; assertion helpers the base's tests import (a change to assertion logic proper: asserts, AssertionError, the
frameworks' fail(), a function that asserted at the base, or one the tests call as a statement of its own outside a
`with ...raises` block that raises and returns no value; an ordinary `raise ValueError` is code, and a helper's other
changes still need fail->pass), pytest plugins they name, and testing/, test_support/, testFixtures/, testutil(s)/
folders are test support.

Not caught: test data read through computed paths; misreporting from inside a running test class. What the run
engine's sandbox closes: its workers and the test runs of its gates cannot write the board, the ledger, khoros's state
folder (so no forged result cache or self-test record) or the config, and do not control their environment (the engine
builds it; dropping KHOROS_WORKER no longer opens the board, which is mounted read-only).

What it does not close: code under test forging its results in-process (above), and work done outside a run (an
interactive session or a `khoros submit` by hand runs as you, unsandboxed). The owner's `khoros land`, `revert` and
`gate-replay` run the checks of a task a run engine's worker wrote in the gate sandbox as well (when bubblewrap
works); for the owner's own tasks they run unsandboxed, as `khoros verify` does. Static checks do not read a link that
leads out of the worktree (a `link-out-of-worktree` finding).

A worker can still fill its own git repository with junk the fetch refuses (its task then blocks), read what is not
hidden (its own worktree, the board, the shared git folder, `engine.sandbox_readable`), reach the network (abstract
Unix sockets included, unless `engine.network: off` for test runs) and, through `.claude/settings.local.json` in its
worktree, widen its own tool permissions; the OS sandbox still holds then.

`khoros doctor` flags a board written around khoros: every ledger record carries its task row's and the meta table's
digest, and rows that no longer match are listed. An agent's `task create` makes a DRAFT, also in the owner's Claude
Code session, so readiness stays a step of its own: `khoros task ready`, by the owner (in a terminal or their Claude
Code).

## Runs

### From your Claude Code

Ask your session to run Khoros (skill `khoros:run`): `khoros run`, `run resume`, `run stop` and `khoros answer` work
there, with the session's environment kept out of the engine, and the run outlives the session. So do the owner's
other decisions: `task ready`, `task edit`, `land --confirm`, `spec accept`, `advice`, `label` and `audit`; the record
says "through Claude Code". A task your session creates is a DRAFT until you make it ready.

All of these are refused to a run's workers and to other agents. Two things need a typed confirmation in your own
terminal: `base set` and a run without the sandbox.

### Run engine

`khoros run [ids...]` (owner only, `--mode technical`; product and e2e below) starts one detached engine per
repository that works the ready tasks unattended; `khoros run status`, `khoros run stop`, `khoros run resume`. Its
state is on the board (schema 8: tables `run`, `lease`, `heartbeat`), so a crashed or restarted engine resumes from it
(`run resume` restarts a dead one; the processes it left (workers, gate test runs, worktree setup: each carries
`KHOROS_ENGINE` in its environment) are stopped, its claims released with the last attempt's tokens and cost booked
and counted as a failed attempt, and a landing it was in the middle of is recorded when it reached the branch, else
tried again by the next run: the whole gate judges it again, a passed review of the same change is not repeated; cut
short by a crash twice, it is BLOCKED with a question).

A landing that `run stop` or an API limit cut short is tried again in the same way, and reviews that were cut short go
on with the ones that are missing. A task that a stop, an API limit or its budget ended while its branch was at a
commit the gate had accepted goes on from that commit: its gate, the reviews it lacks and its landing, not its
implementation again. An exclusive lock (`engine.lock` in the state directory) allows one engine per repository: a
second `run resume` exits at once (the CLI checks for a running engine by its pid file, written once it holds the
lock, so a check never makes a starting engine exit).

`run stop` stops new work, interrupts the workers and aborts gates in progress (their test runs' process groups are
killed, the verdict discarded, the task released); a landing in progress finishes its merge first, then the engine
exits. Task ids are letters, digits, `.`, `_` and `-` (they name a branch, a worktree and log files); the engine skips
an older invalid one. Ready = PENDING with every dependency LANDED, by priority, then most dependents; `engine.lanes`
(default 2) at once, never two with overlapping declared scopes; verifications share `engine.max_concurrent_builds`
(default 2); no phase starts below `engine.min_free_mb`; worktrees of landed and dropped tasks are removed at
start-up.

Each task runs as headless Claude Code (`claude -p --output-format stream-json --verbose`, `--permission-mode
acceptEdits --permission-prompts none`, an allow and a deny list, `--max-turns engine.max_turns`,
`--strict-mcp-config` (no MCP servers: neither your claude.ai connectors nor the project's `.mcp.json`; a session that
starts with one all the same goes to the ledger as `engine.mcp_tools`); `$KHOROS_CLAUDE_BIN` or `engine.claude_bin`,
`engine.model`) in its own worktree under the state directory, on branch `khoros/<id>/work`, in the OS sandbox
(below), with a prompt built from `plugin/_harness/protocol.json` (bugfix: a failing test first; refactor:
characterisation tests; feature: acceptance tests from the criteria).

Workers run with KHOROS_WORKER=1: the board refuses their writes, their Stop gate runs static checks only, and they
end by writing `.khoros/result.json` (the honesty answer and a summary, or `{"question": ...}`). The engine makes
every board transition, compare-and-swap on the claim's lease token (the lease row is written with the claim), and
submits through the same two-stage gate; a board event on the task during the phase that the engine did not write (it
keeps the sequence numbers of its own events in memory, so a forged actor name does not pass) blocks it as
`harness_tampering`; with the sandbox on, such a write fails before it happens.

Liveness and cost come from the stream: no event and no busy process in the worker's tree or session (0.2 CPU seconds
within a minute, counted per process; a Gradle daemon leaves the session and is not seen, so long Gradle builds rely
on the stall window and the wall clock) for `run.stall_minutes` stops the worker (SIGINT, SIGTERM, SIGKILL to its
group), retries once with a handoff note, then BLOCKS; an API limit pauses the run instead.

Output tokens per task are capped live and on exit (the final totals of a worker that went over between two polls
block it before the gate) at `budget.unit_tokens` (150000) x the task's tier factor (T0 1, T1 1.5, T2 3; below),
across attempts, `engine.phase_minutes` x the tier's wall-clock factor (1, 1.5, 2) and `engine.max_turns` (150) are
backstops; exhaustion BLOCKS with a note, except that an implementer out of turns goes on in a fresh session on the
same worktree, at most three times, while its token budget lasts (`engine.continued`).

#### Money limits

Money limits, in US dollars at list prices (what the use would cost on the API, also when you pay by subscription),
each turned off with 0 or `off`: `budget.session_usd` (15) per session (`--max-budget-usd`, less when the task has
less left) and `budget.task_usd` (30) per task, over all its sessions, BLOCK the task with a question;
`budget.day_usd` (200) per day (local time) and repository, over all its runs, PAUSES the run with a notice: no new
phase starts, the sessions at work finish (so a day can go over by at most `engine.lanes` x `budget.session_usd`), and
the run goes on after midnight, or when you commit a higher limit on the base branch and `khoros run resume`.

Usage is read from the stream's partial messages (the other lines carry a message's usage as it was when it began,
about 2.5% of its output) and from its `result` lines; a session that never got one (stopped, or its engine died: it
is read again from its log at the next start) is priced from the list prices in `engine.py` (`cost_estimated`). Each
attempt's usage goes to the ledger (`engine.attempt`; `khoros stats` and the dashboard show the cost).

Tasks behind a BLOCKED one are PARKED, and `khoros answer` unparks them and gives the answered task a full set of
attempts again (what it was stays on it), and after a budget block its whole budget once more, tokens and
`budget.task_usd` (the question and `khoros answer` say how much); after a budget block during its reviews only what
is left of them and the landing run. Questions show in `khoros review` and the dashboard.

When nothing is left but work that waits (for an answer, `land --confirm`, a DRAFT or a task outside the run that
others depend on), the run is PAUSED with a reason that names each and the command for it, lets the machine sleep, and
goes on by itself. The run stops claiming while `run.max_questions` (5) of its questions are open and after
`run.max_landings` (10) landings until `khoros seen`. A circuit breaker halts it on two reverts,
`engine.max_gate_failures` (3) gate refusals or blocks in a row (a refusal only the report caused does not count), an
adjudication overturn rate above `engine.max_overturn_rate` (0.5, from 6 adjudicated findings), or a failing
`gate-selftest` (run at start; a pass holds for the same gate code for a day). A change of the installed Khoros
version pauses it after its lanes finish.

#### OS sandbox

OS sandbox (bubblewrap; `engine.sandbox: bwrap`, the default). A worker sees the file system read-only, but the
owner's home and the main checkout are empty: in them it sees only the main checkout's git folder (and the object
stores it borrows from) and `.harness/` (the board), khoros's code, the Claude Code binary and settings, and
`engine.sandbox_readable` (toolchains under the home such as `~/.local/share/jdk-17` or `~/Android/Sdk`; also
`~/.gitconfig` if the project's tests need it; a link such as `~/tools/current` is shown at its own path too; an entry
that is or holds the home, the main checkout or the state folder, such as `~/Projects`, is refused by `khoros run` and
`khoros doctor`; so is, at each spawn, an entry whose target is, holds or is inside a hidden folder such as `~/.ssh`,
or whose path goes through a link in an `engine.sandbox_writable` place, an entry inside the main checkout that is or
goes through a link, and one whose path passes through a world-writable folder (`/tmp`, `/var/tmp`, `/dev/shm`); a
credential folder that is a link, or a link inside one, is hidden at its target too (residual risk: the search for
such links goes 5 levels down and over 500 entries per folder (in caches and logs only the links in them and their
direct children, searched last and against 500 entries of their own), and only the top 2 levels of `~/.claude` and
browser profiles; past that, links are not followed, which `khoros run` (ledger `sandbox.walk_limited`) and `khoros
doctor` say); listed folders are bound through descriptors opened when they were checked, so a link put in their place
later is not followed: the task is blocked with the reason, and a gate command fails with it); its `khoros` is the
engine's own CLI.

`khoros run` and `khoros doctor` name the PATH folders under the home it does not see (a tool there fails as "command
not found"; `readlink -f "$(command -v java)"` shows where a tool lives); the gate's test runs see the same:
`verify.worktree_setup` (its script is shown, alone) reads only the checkout files `verify.setup_readable` lists
(checkout-relative, read-only, to the setup step only; `khoros run` and `khoros doctor` warn when the setup reads
`$KHOROS_SOURCE_ROOT` and nothing is listed), and a temporary worktree's links to them (`node_modules`, `.venv`)
resolve only when `engine.sandbox_readable` lists their targets (e.g. `~/Projects/app/node_modules`).

It writes only its worktree, its own git repository (state folder `gits/<id>`: its objects and refs; its config,
`info/` and the alternate that borrows the shared object store stay the engine's, read-only), a scratch folder (its
copy of Claude Code's config, `CLAUDE_CONFIG_DIR`, made fresh for each attempt: the owner's settings read-only, a copy
of the login, which is never written back and is deleted when the phase ends (what a crash left, at the next start),
and no phase starts on a login that could expire during it: it must last 1.5 times the longest of the repository's
last 200 phases, at least 30 min, or the phase's wall-clock limit while there are fewer than 10; and the state folder
its own `khoros verify` writes) and `engine.sandbox_writable` (build caches such as `~/.gradle`) as **throwaway
copy-on-write overlays**: the real folder is the lower layer and is never written, what a sandbox writes goes to
`overlays/` in the state folder (on disk, not in memory; only changed files are copied) and is deleted when it ends,
or at the next start after a crash.

So nothing a worker puts in `~/.gradle/init.d` or the uv cache reaches a gate run, another task or your own builds;
each phase and each gate command starts from the real cache as your own builds left it. The price: a dependency the
real cache lacks is downloaded by every sandbox that needs it (with `engine.network: off` a gate run does not find
it): build once yourself to put it there. It costs about 0.1 s per command; where overlay mounts do not work
(bubblewrap before 0.11, a kernel without overlayfs in user namespaces) the run does not start and `khoros doctor`
says why, never a writable real folder.

The registries of your own build daemons (`daemon/` of every Gradle home it sees: `~/.gradle`, `$GRADLE_USER_HOME`, a
listed folder that looks like one; the Kotlin daemon's run files, mvnd's, Bazel's, sbt's) are covered by an empty
folder: with a daemon's port and token a build would run in it, outside the sandbox. **Limits:** while the network is
on, `localhost` and abstract Unix sockets are the machine's own, so a service there that asks for no secret (an adb
server, a development database, the X11 socket of a desktop that allows your user) stays reachable; `engine.network:
off` cuts both for gate runs.

The shared repository, object store included, is read-only: the engine brings the worker's branch in with `git fetch`,
which hashes every object and refuses one whose content does not match its id. The engine never follows the worktree's
`.git`: its git calls name the task's git folder and work tree, with fsmonitor and hooks off and no system or global
config, and the gate judges the fetched commit, never the worktree; `khoros` and the gate run git the same way
everywhere (`core.fsmonitor`, `core.hooksPath` off).

Hidden: khoros's state folder (the board stays readable, read-only, for `khoros task show`), `~/.claude`,
`~/.claude.json`, `~/.ssh` and other credential folders, and `/run` with `/var/run` (the sockets of docker,
containerd, podman, libvirt, the system and session buses and the systemd user manager would be a way out, the first
one as root; only the file a linked `/etc/resolv.conf` points to is shown, so names still resolve, through
`/etc/hosts` and its servers).

It has a private `/tmp`, its own pid namespace (it cannot see or signal the engine, or read its environment) and an
environment the engine builds by name (PATH, HOME, USER, LOGNAME, SHELL, TERM, TZ, locale, `ANTHROPIC_*` and, for
workers, `CLAUDE_CODE_OAUTH_TOKEN`, `engine.pass_env`, and the engine's KHOROS_* values); `CLAUDECODE`, other KHOROS_*
and other tokens of the engine's environment stay out. Every test, lint, check and `verify.worktree_setup` command of
the engine's gates runs in the same sandbox, writable only in its worktree, a fresh temp folder and its own overlays
of `engine.sandbox_writable`, without `ANTHROPIC_*`, and without network when `engine.network: off`; files khoros
itself writes into a worktree (the base's tests for the "before" run) are written without following a link in their
path, and JUnit reports are cleared the same way.

Each attempt's sandbox spec is kept beside its log (`<task>-<phase>-<n>.sandbox.json`); denials the worker met
(read-only file system, permission denied, a refused board write, in its tool results) go to the ledger as
`sandbox.denied`; protected paths (`.harness/` but the board, `.git/config`, HEAD, packed-refs, hooks, `info/`, the
object store and the linked worktrees' git folders, khoros's state files, the main checkout's `git status`) are
compared before and after each phase, and a change goes to the ledger as `sandbox.changed`.

A daemon a worker or a test run starts dies with its sandbox (its pid namespace ends with it); one an engine that died
left behind (each carries `KHOROS_ENGINE`) is stopped at the next start-up, its command line logged first. Without a
usable bubblewrap the run does not start (nor resume), unless the committed config says `engine.sandbox: off` and the
owner types `unsandboxed` at `khoros run` in a terminal: the run records its mode when it starts; one started
sandboxed never goes on without the sandbox (a restart halts, `run resume` refuses), and an engine never runs
unsandboxed on the config alone. `khoros doctor` shows it.

#### Watchdog

Watchdog: the engine runs as a transient systemd user unit (`khoros-run-<id>`, `Restart=on-failure`) when `systemd-run
--user` works and `engine.watchdog` is not off: a crashed engine is restarted and resumes from the board (its workers
go with its unit); an engine that ended, or the owner's `run stop`, is never restarted. Otherwise it is a plain
detached process. `khoros run status` says which.

#### After a reboot or a logout

After a reboot or a logout that unit is gone, so a run also writes a small persistent user unit
(`~/.config/systemd/user/khoros-run-<id>-boot.service`, removed when the run ends): at the owner's next login it
brings an interrupted run back from the board, as after a crash, and says so (`engine.recovered`). It only notifies
with `engine.on_boot: notify`, when the login lacks a variable the run was started with (the unit holds PATH, the
toolchain's variables and KHOROS_*, never a token), or after three times without the owner; `engine.on_boot: off`
writes no unit.

A session started in the project also says when a run's engine is gone. The engine holds a `systemd-inhibit
--what=sleep:idle` inhibitor while the run is RUNNING, while a lane still works, and for at most 6 hours while a pause
ends by itself (a login to renew, an API limit's reset); it ends within 15 s of an engine that dies.

#### Audit of the base branch

Audit of the base branch: the run records the base's tip when the owner starts or resumes it; at start-up and whenever
the tip moves (each landing) every first-parent commit since then must be one khoros made (a landing's merge, a
revert, a clean sync of the base). Anything else, or a reset, pauses the run with the commits named; `khoros run
resume` accepts the branch as it is. `khoros doctor` reports it too.

#### Notifications

Notifications (`run.notify: desktop`, the default, or `off`): new questions, a pause (questions, landings, a foreign
commit, disk space, a login, a new version), a landing that waits for the owner, a halt: `notify-send` once each, and
always in the dashboard, `khoros run status` and the ledger (`engine.notify`).

### Gradle in the sandbox

Each sandbox has its own Gradle daemon (the registry is in its private `/tmp`): a daemon of another sandbox does not
see this worktree, and could be a worker's process running the gate's tests. A gate command therefore starts a cold
daemon.

### Risk tiers

Each task gets a tier in code, at claim from its declared scope and kind, at submit from the real diff and the gate's
verdict, and after review; it never goes down (`khoros task show`, `--json` and the dashboard show it and why; each
assessment goes to the ledger as `gate.tier`, a lift is a `TASK_TIERED` event). T0: documentation (prose and pictures,
text under docs/; docs/conf.py or a .txt resource is code), or a refactor under 150 changed lines (pure moves
excluded) with no risk path.

T2: `risk.t2` paths (old and new names of a rename), `risk.t2_patterns` (regex on added and removed lines), dependency
and build/CI files and everything else the owner floor holds, more than 600 changed lines, a declared test or harness
change, a change to a test helper in production code, a "yes" honesty answer, a special case, a high review finding
that was not overturned. Only files that are tests by location are left out: a helper or runner is code for the tier,
the drift and the tampering check.

T1: the rest (`risk.t1` paths, weak fail->pass evidence). A change to code outside the declared scope (tests and test
data aside) makes it at least T1, never T2 by itself. The tier sets the budget, the review and the audit draw
(`risk.audit_rate` x 0.5, 1 or 2).

### Review and adjudication

After stage 1 of the gate passes, a T1 or T2 task is reviewed by a separate worker in a read-only copy of the commit
(`git archive`, with every `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `GEMINI.md`, `.claude` and `.mcp.json` renamed
at any depth, links included, and `--setting-sources user`, so the implementer's words reach it only as code), with
the diff, the task and the gate's evidence, never the implementer's summary or transcripts; its own sandbox writes
only its review folder and scratch folder, and its tools cannot edit, commit or run khoros.

Every read-only role (review, adjudication, define, advise, prototype) sees only the system's programs and libraries
(`/usr` and the like, a few files of `/etc` for name resolution, TLS and users), its own folder and its own copy of
Claude Code's config: an empty home, no main checkout (untracked files such as `.env` included), no khoros state, no
task's worktree. Its result is structured JSON the engine validates (each finding: id, file of the commit, line,
claim, severity high/medium/low, optional failing test; invalid twice BLOCKS as `review`), and it must answer a
checklist on the in-process forging residual: do the tests' results match what the code does (tests that exercise
nothing, special cases, literals copied from tests), and does any code reach the test runner or its results; a concern
is a high finding.

The implementer answers each finding (fixed with a commit, or rebutted); a fix goes through stage 1 again and then a
delta review: a fresh reviewer reads exactly the changes made since the review (a high finding fails the attempt);
then a fresh, read-only adjudicator judges the answers. After a failed landing's rebase, the same change, byte for
byte (the full diff against the new base), lands as it is; any other change gets a delta review of the interdiff of
the two changes (a merge commit's own edits included; a diff git cannot produce, or an interdiff over 8 MB or 2
minutes, is a full review instead); a second change after a delta review BLOCKS for the owner.

Rules in code: a rebuttal counts only with a test that ran on the head; "fixed" needs a commit; a high finding that
stands fails the attempt (retried once with the finding as handoff, then BLOCKED); medium and low ones are recorded.
T2 tasks first write an approach note (2-3 alternatives, the choice and why; refused without) and get two more reviews
of the same commit, their tokens booked apart ("shadow" in the records).

What they find at medium or high severity, and no earlier review did at the same or a higher one, the implementer
answers with the rest (as `S1-F2`); their low findings become one DRAFT task, `<id>-low`, when the work lands. No T2
task lands without them: a review the budget has no room for BLOCKS the task with the budget question (one that
finished keeps its findings, even when its last turn went over the limit), and a T1 task that a rebase makes T2 gets
them then, on the whole change.

One that ran and gave no valid result is recorded as failed, and nothing else. `khoros label <id> <finding> true|false
[--shadow N]` (the owner) labels findings; `khoros stats` shows the tier mix, tokens per landed task by tier (and a
proposed `budget.unit_tokens` after 10), findings raised, acted on and overturned, the labelled-true share per check
and the 1-vs-3-reviews comparison on T2 tasks. Review runs in the engine only: a task submitted by hand gets its tier,
not a review (the long-task skill asks for `/code-review` there).

The cumulative tier: a task's group (every task of the same brief's batch or with the same `need:`; ASCII ids only)
sets a floor from the changed lines its tasks landed or submitted, with the task's own at submit (150 or more: no T0;
over 600: T2). Not built: held-out acceptance tests, mutation testing, best-of-2.

## From an idea to tasks

### Briefs

`khoros run --mode product <brief.md> [--id B]` makes a brief task (the file is copied into the run's folder, its
sha256 recorded) and runs its product phases, each a read-only worker in a copy of the base commit, like a reviewer:
**define** writes the DRAFT batch, checked in code (`product.validate_batch`: ids starting with `<brief>-`, new; a
kind (feature, bugfix, qa or spec, unless the brief has a line `Kinds: refactor, spike` allowing others), criteria and
a relative scope for each (no scope that matches everything: empty, `.`, `/`, or starting with a wildcard);
`decisions` a list of D-ids; no control or Unicode format character anywhere (advice findings with one are dropped,
and the CLI escapes them in all it prints); dependencies in the batch or on the board, no cycle; a `need:` from
`product.needs`, an accepted brief or the batch's new needs; at most `product.max_tasks`) and written in one
transaction, or retried once and BLOCKED.

A brief is defined once: a resumed brief (an answer, a stop, a restart) keeps its batch and skips define, and advise
runs only if it has not recorded advice yet. Implementer and reviewer prompts carry define's text in a block marked as
data, not instructions; links of the commit that point outside it are left out of the copy and listed in
`context/skipped-links.txt`. With `product.advisor: on`, **advise** adds at most 3 findings per feature task with
`product.advise_min_criteria` criteria or more (kinds missing_need, ambiguous_criterion, conflicts_decision,
untested_assumption, scope_vs_budget); a finding whose quote is not on the line it cites is dropped and counted; the
advisor never blocks.

The brief then waits (BLOCKED, kind spec) for `khoros spec show <brief>` (T2-scope tasks first; weak kinds and broad
scopes flagged CHECK FIRST; criteria_by, hypotheses and the owner's edited criteria marked) and `khoros spec accept
<brief>` (the owner: typed `accept` at a terminal, or `--yes` after reading the show): only that makes the batch
PENDING, and each task records where its criteria came from (`criteria_by`: define, the accepted spec, or the owner's
edit).

The brief ends LANDED with no commit (no audit, no revert) and stays out of flow metrics. `--mode e2e` is the same run
going on into technical with the accepted tasks (every PENDING task of the batch, including ones readied earlier with
`khoros task ready`). `khoros advice [list|accept|dismiss <task>:A<n> --reason]` decides findings (records, not
gates); the kill rule switches a kind off after 15 decided findings with 3 or fewer accepted.

`khoros task create|edit --need N-3 --hypothesis "..."`; a feature without a need warns, a task citing a recorded
decision (`product.decisions`, `## D-1:` headings) is flagged. `khoros spec judge <brief> helped|not "note"` records
the P4 decision's data (owner judgment after the next 3 briefs); `khoros stats` shows the linked share, needs without
tasks, acceptance per kind and the judgments. Not built: advice at landing (P4 advises inside define only).

### Prototypes

In a brief's product phases, after advise, each DRAFT task that define asks a prototype for (`"prototype":
"ux|api|data|spike"`) or whose scope matches `prototype.triggers` (UI path globs) gets a round: a worker in the
reviewer's sandbox (its folder holds a read-only copy of the base commit; it writes only `out/` and its result file;
no git, khoros, python, node or network tools; the API connection of Claude Code itself is open) writes 2-3
deliberately different variants as static files (ux: HTML/CSS/JS and an `inventory.json` of its screens: texts,
components, states, navigation; api: an OpenAPI document with examples; data: a schema, samples and queries; spike: a
note).

Code checks each one (file types; no link, dotfile or special file; no name with a control or format character, a
leading `-` or a backslash; an HTML page starts with its doctype, `<html>` or `<head>` and, read with `html.parser`
(entities decoded), holds no `meta http-equiv=refresh` and no `javascript:` or `vbscript:` URL in a link, source or
form action; an SVG parses as XML without a DOCTYPE, entity or processing instruction and holds no script,
`foreignObject`, iframe, embed, object, handler or listener element (by local name), no `on*` attribute and no
`javascript:`, `data:` or `vbscript:` URL in an href, src or animated value; 2 MB a file, 8 MB and 200 files a
version; the entry file; distinct variants; the inventory).

A round is stored in one update of the ref; a round that fails, or cannot be stored, is recorded on its task and never
blocks the brief. Each version is a git tree under `refs/khoros/prototypes/<task>` with a `manifest.json` (content
hash, parent, kind, round, concept, cost, feedback): append-only, never on a branch, never merged. The brief then
waits for the spec; `spec accept`, `task ready` and `claim` refuse a task with a prototype and no chosen version.

The owner: `khoros prototype list|show <task>`; `serve <task> [--port]` (khoros's own static server in a bubblewrap
sandbox that sees the system and an extracted copy of the versions only, read-only; it refuses without bubblewrap. Its
index, on 127.0.0.1:port, runs no script and is framed by nothing; each version is served on its own port (port + n,
its own origin), framed by the index with `sandbox="allow-scripts"` only: its scripts run on an opaque origin and
cannot reach the index, navigate your tab, open windows or post forms; every response carries a
Content-Security-Policy that blocks fetches to other origins; a request whose Host is not 127.0.0.1 or localhost on
that port is refused. What does not hold: a version's scripts or links can still navigate its own frame to another
site, and so could carry off what its prototype worker could read, the repository at the base commit and the brief,
never the owner's files); `export <task> [--out]` (a zip in which every HTML file starts with a
Content-Security-Policy that forbids connections and form posts, an index of links without script, and a README that
says the versions are unreviewed and throwaway and that navigation can still leave a page, carrying what the worker
could read); `feedback <task> --from <who> [--version vN] "..."` (tagged by source; the worker reads it as data);
`revise <task> [--version vN]` (one new version from the parent: the waiting brief is PENDING again, and the waiting
e2e run, or `khoros run --mode product --id <brief>`, makes it); `choose <task> <version> [--inventory file.json]`
(needs criteria and a screen inventory, written into the task); `set <task> ux|api|data|spike|none` (ask for or waive
one, on a DRAFT).

The implement prompt of a chosen task lists its inventory; its result must map each screen to a test of its own
(`"inventory_tests"`) that the gate saw fail then pass and whose source names the screen (its id, name, or one of its
texts or components) in that test itself: the Python function (through `ast`), or the Kotlin, Java, Swift, Dart, JS or
TS function found by its declaration and a brace scan; a file that cannot be read this way, or a language without that
scan, is checked whole; the mapping is kept on the task.

A change that adds a prototype file of 256 bytes or more, byte for byte or with only whitespace changed, fails the
attempt; one whose 5-word shingles overlap a prototype text file's by half or more (Jaccard, at least 20 on each side)
lifts the task to T2 (more review). After it lands, `prototype.screenshot_command` (off by default) runs in the gate
sandbox on a temporary worktree of the landed commit and its PNG files (read without following a link, checked:
signature, size, at most 16384 px a side and 40 megapixels) (`prototype.screenshots`, a glob) go to the state folder
and the dashboard's timeline next to the chosen version; `khoros prototype baseline <task> [--replace]` accepts them
(the first accepted shot of a screen is its baseline; later ones are marked same or changed by hash, never
pixel-diffed against HTML).

`khoros prototype judge <task> helped|not "..."` records the P5 decision's data; `khoros stats` shows the median
output tokens of landed UI tasks with and without a prototype (its rounds included) and their ratio against the rule's
1.5.

## Records and dashboard

### Ledger, metrics and dashboard

Every board transition, gate event and verification result appends one line to `events.jsonl` in the state directory
(`~/.local/state/khoros/<repo-id>/`). `khoros ledger backfill` imports older history (board events, the gate's logs,
`Land <id>:` merges and reverts in git) and can run any number of times. `khoros stats` adds the flow metrics (cycle
time p50/p85/p95, weekly throughput, work-item age against p85, submitted queue and wait, first-pass yield, escaped
defects, drops, owner interventions, owner floor rate, audits; definitions in `plugin/_harness/flow.py`).

A CLAIMED task whose worker shows no activity (its transcripts, its board events) for `run.stall_minutes` (default 15)
is reported STALLED; nothing is released automatically. `khoros dashboard [--open]` writes a local page: **Now** (is
it working, what needs you, the day, what comes next, the limits of your Claude subscription), **All work** and
**Insights** (where the time goes; prototype versions under `product.prototype_dir`, default `prototype/`).

Its buttons copy the command that acts. SessionStart prints one line when something needs you; `khoros seen` marks
what you have seen. `khoros ledger replay --since <time>` runs the stall detector and the review-queue metric over a
past period. `khoros doctor` reports board events missing from the ledger.

### The dashboard keeps itself up to date

The engine writes its data (`dashboard-data.js`) every 5 s while a run lives and when it ends, and so does every
khoros command that changes the board once the page exists. The open page reads it every 2 s and changes only what
differs: scroll position, open details and a half-typed answer stay. The Claude limits come from the workers' sessions
(`limits.json`, the newest of all projects). `khoros run status` and the page say NOT RESPONDING when a living engine
gives no sign for 5 minutes.

## Configuration

Settings live in `.harness/config.yaml`. A run reads them as committed on the base branch. `KHOROS_GATE=off` turns the
session gate off for one session.

### `verify`: The gate and `khoros verify`

| Setting | Default | What it does |
|---|---|---|
| `gate` | on | `off` disables the session gate in this project |
| `test_command` | detected | the command that runs the tests |
| `lint_commands` | none | commands that must pass as well |
| `test_timeout` | 240 | seconds for each test command |
| `gate_budget` | 270 | seconds for the whole session gate; keep it below the hook timeout (300) |
| `max_stop_blocks` | 3 | blocks before the session gate gives up |
| `loop_edit_threshold` | 8 | edits of one file before a nudge |
| `review` | on | asks for `/code-review` at delivery |
| `review_min_lines` | 40 | changed lines of code that trigger it |
| `allow_test_mutation` | off | allows deleted or skipped tests |
| `worktree_setup` | none | prepares a temporary worktree instead of linking ignored files |
| `setup_readable` | none | the checkout files that setup may read in the sandbox |
| `integration_branch` | none | tasks land there, and the base branch follows it |
| `rerun_args` | none | forces real test runs in the gate, e.g. `--rerun` for Gradle |
| `test_select_template` | none | runs only the new and changed tests in the "before" run |
| `test_report_glob` | Gradle, Maven | where the JUnit XML reports are |

### `run`: A run as a whole

| Setting | Default | What it does |
|---|---|---|
| `stall_minutes` | 15 | minutes without activity before a worker counts as stalled |
| `max_questions` | 5 | open questions at which the run takes no new task |
| `max_landings` | 10 | landings before the run waits for `khoros seen` |
| `landing_timeout` | 1800 | seconds a landing may wait, and its tests may run |
| `rate_limit_minutes` | 30 | the pause after an API limit that gives no reset time |
| `notify` | desktop | desktop notifications, or `off` |

### `engine`: Workers and sandbox

| Setting | Default | What it does |
|---|---|---|
| `lanes` | 2 | tasks worked on at once |
| `max_concurrent_builds` | 2 | test runs at once |
| `min_free_mb` | 2048 | free disk space below which nothing starts |
| `max_turns` | 150 | turns in one session |
| `phase_minutes` | 90 | minutes for one phase, times the risk factor |
| `max_gate_failures` | 3 | refusals or blocks in a row that halt the run |
| `max_overturn_rate` | 0.5 | share of overturned review findings that halts the run |
| `claude_bin` | found | the Claude Code program |
| `model` | your default | the model of the workers |
| `allowed_tools` | none | tools added to the workers' list |
| `sandbox` | bwrap | the OS sandbox; `off` needs a typed confirmation |
| `sandbox_readable` | none | folders under your home that the sandbox may read |
| `sandbox_writable` | none | build caches it sees as throwaway copies |
| `pass_env` | none | environment variables passed on by name |
| `network` | on | `off` cuts the network for the gate's test runs |
| `watchdog` | systemd | restarts a crashed engine; or `off` |
| `on_boot` | resume | after a reboot: `resume`, `notify` or `off` |

### `budget`: Spending limits

| Setting | Default | What it does |
|---|---|---|
| `unit_tokens` | 150000 | output tokens for a task, times the risk factor |
| `session_usd` | 15 | US dollars for one session |
| `task_usd` | 30 | US dollars for one task |
| `day_usd` | 200 | US dollars a day in this repository |

### `risk`: What counts as risky

| Setting | Default | What it does |
|---|---|---|
| `policy` | none | paths that wait for you: rules that judge |
| `irreversible` | none | paths that wait for you: effects that cannot be undone |
| `audit_rate` | 0.1 | share of landings picked for a check by you |
| `t1` | none | paths that are at least tier 1 |
| `t2` | none | paths that are always tier 2 |
| `t2_patterns` | none | text in changed lines that makes a task tier 2 |

### `product`: Briefs

| Setting | Default | What it does |
|---|---|---|
| `needs` | none | the document with the needs (`N-1`) |
| `decisions` | none | the document with the decisions (`D-1`) |
| `personas` | none | the document with the personas |
| `advisor` | off | adds advice to the proposed tasks |
| `advise_min_criteria` | 3 | criteria from which a task gets advice |
| `max_tasks` | 25 | tasks in one batch at most |
| `prototype_dir` | prototype | a folder with your own prototype versions |

### `prototype`: Prototypes

| Setting | Default | What it does |
|---|---|---|
| `triggers` | none | paths whose tasks get a prototype |
| `screenshot_command` | none | makes the screenshots after a landing |
| `screenshots` | none | where it puts them |
| `screenshot_timeout` | 900 | seconds it may take |
