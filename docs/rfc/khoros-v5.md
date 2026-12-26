# RFC: Khoros v5, quality-first

- Status: proposed (2026-11-28), revised the same day to put quality of delivery first (owner decision 5)
- Builds on [khoros-v4.md](khoros-v4.md); keeps its evidence discipline, changes what counts as a win.

## 0. Goal

**Deliver high-quality software. Cost and speed matter, but as constraints and tie-breakers, not goals.**

Quality has five parts, in this priority order (owner decision 7):

| # | Dimension | Measured by |
|---|---|---|
| Q1 | **Correct**: it does what was asked | Hidden acceptance tests; **false-done rate** (the agent says done, hidden tests fail) |
| Q2 | **Maintainable**: the next change is easy | New static-analysis findings and complexity in the diff (detekt, Android Lint); **blind pairwise review** by the owner |
| Q3 | **Well tested**: the tests the agent wrote catch bugs | Mutation score of those tests (Pitest for JVM, mutmut for Python) |
| Q4 | **Secure** | New CodeQL / Semgrep findings, secrets |
| Q5 | **Low rework**: little human rescue needed | Owner interventions and corrections per task; lines the owner changed before committing; follow-up fixes within 2 weeks |

Cost (tokens, $) and wall-clock time are **capped**, not minimised: a component may cost more if it buys
quality, up to the caps in section 5.

## 1. Why this revision

The first v5 draft judged components by "does it raise solve rate or lower cost". On that basis role teams,
planning and review looked useless. Checking the sources showed why that rule was too narrow:

- **The evidence measures correctness on small tasks, not quality.** SWE-bench, Terminal-Bench and the
  Khoros benchmark grade one issue at a time by tests passing. Two of the studies cited against teams are
  not about software at all (multi-hop QA, ALFWorld). None measures maintainability, test quality,
  security, performance or human rework.
- **Nothing measures human intervention.** Benchmarks run with no human by design.
- **Whole-app work is untested.** The one data point on it (Anthropic's planner + generator + evaluator)
  produced a working app where a solo agent failed, at about 20x cost. That is anecdotal, not a refutation.

So: what is **dead** (never wired, no caller) still goes. What is **unmeasured on quality** (review, a
delivery process, teams) is not dropped. It becomes a candidate, measured with the quality scorecard
before it is adopted.

### 1.1 What still holds from the first draft

- **The gate never ran where you work.** The Claude Code plugin is not installed. Antigravity loads the v3
  lease guard, which always allows the stop. Project A, Project D and Project C have no gate state, only stale
  vendored `.harness/*.py` copies. Deploying the gate is still the first quality win available.
- **Audit:** the live core is ~2.8k LOC inside ~10k LOC of unwired v3 code. Unwired code adds no quality,
  and it misleads.
- **Research (verified, section 6):** feedback from running the code beats self-correction; agents tamper
  with tests; context files are cheap but not a lever; at **equal budget** a single agent matches a
  multi-agent graph on correctness. Teams may still win on Q2–Q5, which nobody has measured.

## 2. What changes

| Topic | First draft | Quality-first |
|---|---|---|
| Decision rule | Keep if it lowers false-done or cost | Keep if it improves a quality dimension and worsens none, within the cost and time caps |
| Gate scope | Correctness: syntax, secrets, tests, tampering | Also **quality deltas**: only *new* lint/static findings in the changed code, and changed code with no test change (a warning) |
| Gate time budget | 270 s, cost-driven | Sized to the project's real suite (Gradle may need more); speed is secondary |
| Gate gives up (3 blocks, timeout) | Allow the stop | Still allow (never trap a session), but record the tree as **unverified**. An opt-in **pre-push hook** refuses to push red or unverified work: quality is enforced where it ships |
| Review | `/code-review` only on request | Candidate: automatic review **at delivery** (end of a feature, non-trivial diff), defects only; findings fixed or rebutted |
| Planning / task tracking | Dropped | **Kept**: a slim task board (create, claim, submit, approve, reject) that reads the v4 `blackboard.db` unchanged; submit and approve require a green full verify. It is the delivery workflow for tracked work (owner decision 9) |
| Agent teams | Removed in principle | Candidate **team mode** for large, splittable work: planner, parallel implementers in worktrees (each gated), reviewer |
| Benchmark | Bug fixes, correctness and cost | Bug fixes **and multi-feature tasks** from your apps, scored on Q1–Q5 |
| Real-use data | Gate blocks | `khoros stats`: interventions, rework, gate outcomes, from Claude Code transcripts, git and `.git/khoros` |

Unchanged: dead v3 code goes (kernel, kaizen, capsules, governor, dispatcher, the 666-line blackboard, roles and personas prompts,
Antigravity v3 hooks, Kotlin samples, wiki 01–08). The design-token linter goes too: mostly false positives,
and noise is a quality cost because it trains everyone to ignore the gate. detekt and Android Lint, run as a
delta, replace it.

## 3. Plan

Each phase is one PR, ends on a green `bin/khoros verify`, and is judged with the quality scorecard once
it exists (P2).

### P0: Make the gate trustworthy (done: `be56394`, `00f4cb6`)

Baseline timeout counts as unknown, and the baseline is prefetched in the background. Pass cache. Resume
keeps the baseline. Typed config. Tampering by test count, including Kotlin `@Test`. Untested changes and
config edits are reported. JUnit XML ids for Gradle/Maven. 16 new tests, 191 passing.

### P1: Deploy and prune

1. **Deploy in Claude Code first:** install the plugin from this checkout and enable it in Project A. Measure
   the real `./gradlew` suite time and size `test_timeout`/`gate_budget` from it (Stop hook timeout up to
   600 s). Run a week of real work.
2. **Pre-push hook (opt-in):** `khoros verify` on the commits being pushed; refuses red or unverified trees.
3. **Prune:** tag `v4-final`, keep an `archive/v3` branch, delete the dead code above. `plugin/` is the
   single source; `bin/` holds symlinks; projects keep only `.harness/config.yaml`. Remove vendored copies
   from Project A, Project D and Project C (one commit per repo, with your approval).
4. **CLI:** `khoros verify | doctor | trust | init | stats` (see P2 for `stats`), bundled in the plugin.
5. Move `bench/` to `khoros-bench`; README of one screen; CLAUDE.md corrected.

### P2: Build the quality instrument

You cannot improve quality you do not measure. This phase builds the measuring tools before any new
component is added.

1. **`khoros stats`** (done on the branch: the gate keeps an append-only `.git/khoros/events.jsonl`, and the
   CLI reads it with the session transcripts and git). Real use, automatic: per session, your messages after the first prompt, permission
   prompts, gate blocks and whether each was right, give-ups, lines you changed after the agent finished,
   and follow-up fixes within 2 weeks (`git log`).
   **Bench ported to v5** (khoros-bench `f0f34ae`): arms `vanilla`, `placebo`, `khoros` (gate only), `khoros-review`,
   `khoros-nogate`; gate counts come from each workspace's gate log; v5 adds about 55 always-loaded tokens.
2. **Quality scorecard** (`khoros-bench/score`): runs on one diff and reports Q1–Q4. Inputs: hidden tests,
   detekt/Lint delta, complexity delta, mutation score of new tests, Semgrep delta. Plus a **blind pairwise
   review** helper: two diffs for the same task, arms hidden, you pick the better one and say why.
3. **Personal suite:** 15–30 tasks from Project A, Project D and Project C, about half bug fixes and half
   **multi-feature** tasks (a feature spanning modules), with hidden acceptance tests written from the real
   commits. Choose tasks where vanilla is not at ceiling.
4. **Baseline run:** vanilla and current Khoros (gate only) on the suite, 2–3 repetitions, scored on Q1–Q5,
   cost and time. This sets the caps' reference point.

### P3: Quality candidates, measured

Each candidate is built as opt-in, then run as an arm on the suite:

| Arm | What it adds |
|---|---|
| A. Gate + quality deltas | New lint/static findings in changed code block; changed code without test changes warns |
| B. Solo with process | A + delivery workflow skill + automatic review at delivery |
| C. Team | A + planner, parallel implementers in worktrees (each gated), reviewer |

Comparing B with C answers your question directly: do extra agents add quality beyond the same process run
by one agent? Against vanilla and the gate-only baseline from P2, it also shows what each layer buys.

**Adoption rule.** A component becomes the default for its scope (all work, features only, or large
splittable work) when:

1. no quality dimension gets worse (its CI does not exclude a loss),
2. at least one improves: a CI that excludes zero, or a blind-review preference of at least 65% with a CI
   above 50%,
3. cost and wall-clock stay within the caps.

Neutral on quality → opt-in, or removed if it adds complexity. Small suites only show large effects, so
results that do not reach the rule are reported as inconclusive, not as "no effect", and can be re-run with
more tasks.

### P4: One plugin, two hosts (done on the branch, moved ahead of P2's remaining items)

The edit tools and payloads were confirmed from 124 local Antigravity transcripts and the `agy` 1.5.2 docs.

| | Claude Code | Antigravity |
|---|---|---|
| manifest, hooks | `.claude-plugin/plugin.json`, `hooks/hooks.json` | `.antigravity-plugin/plugin.json`, root `hooks.json` |
| block a stop | `{"decision": "block"}` | `{"decision": "continue"}`; only when `terminationReason` is `NO_TOOL_CALL` (never after a cancel, error or limit) |
| session, repo | `session_id`, `cwd` | `conversationId`, `workspacePaths[0]` (hooks run from the plugin dir) |
| edit tools (path argument) | `Edit`, `Write`, `NotebookEdit` | `replace_file_content`, `write_to_file`, `multi_replace_file_content` (`TargetFile`); `edit_file`, `write_file` (`Path`) |
| feedback after an edit, notes when a stop is allowed | stderr (exit 2), `systemMessage` | no channel: queued, then injected by a **PreInvocation** hook before the next model call |
| review at delivery | `/code-review` | a fresh subagent given only the request and the diff |
| native stop cap | 8, reset by tool calls | none: Khoros's cap and stall check are the only guards |
| who opts in | the plugin is enabled per project | the plugin is global, so the gate runs only where `.harness/config.yaml` exists |

One `bin/khoros-gate` serves both; `--host antigravity` selects the adapter (about 90 lines). `khoros stats` reads both
transcript formats; Antigravity's does not record interrupts or denials. `khoros doctor` reports both
installs and flags the old `personal-development-harness` Antigravity plugin, which still runs the v3 lease
guard.

Deployment, at the Project A trial:

- `agy plugin uninstall personal-development-harness`, then `agy plugin install <checkout>/plugin`.
- In Claude Code, install with `--scope local` in Project A.

## 4. Order and size

| Phase | Effort | Depends on | Delivers |
|---|---|---|---|
| P0 | done | – | A gate you can trust |
| P1 deploy + prune | 1–2 sessions | P0 | The gate on real work; a codebase with only live code |
| P2 quality instrument | 3–4 sessions plus run cost | P1 | Q1–Q5 measured for vanilla and current Khoros |
| P3 candidates | 2–3 sessions per arm plus run cost | P2 | Evidence for review, workflow and teams; adopted defaults |
| P4 dual host | done on the branch | P1 | The same gate in Antigravity |

P2 is the biggest phase. It is also the one that answers the questions this RFC cannot settle from
literature.

## 5. Owner decisions

Recorded 2026-11-28:

1. **Bench → separate repo.**
2. **Antigravity → unify** (P4).
3. **Design tokens → remove**; detekt / Android Lint deltas instead.
4. **No multi-day unattended work.** (The task board is not dropped after all: see decision 9.)
5. **Quality of delivery first; cost and speed secondary** (this revision).

6. **Caps:** a component that wins on quality may cost up to **2x tokens** and **1.5x wall-clock** against
   vanilla.
7. **Priority:** Q1 correct > Q2 maintainable > Q3 well tested > Q4 secure > Q5 low rework.
8. **Review on now:** review at delivery is on during P1/P2 real use, defects only; `khoros stats` records how
   often its findings were real, and P3 still measures it.
9. **Task board kept** (2026-11-28, after finding that Project A's audit runs on it: 34 tasks done, 75 pending).
   v5 ships a slim board compatible with the v4 database; the first trial of v5 is in Project A, after task-046.

## 6. Sources verified (2026-11-28)

All 18 research sources were opened at the primary source; every arXiv ID resolves to the paper described.
The Claude Code claims were checked against code.claude.com and CLI 2.1.332.

**Research claims, restated:**

- ETH context files: no significant success change (−0.5 to −2 pts); cost +20–23%; developer-written +2.4
  pts, not significant. Venue probably an ICLR 2026 workshop, unconfirmed.
- SWE-agent: 10.7 pp is the whole interface against a shell; lint-on-edit alone is about 3 pp.
- Scaffold effect (arXiv 2607.22585): a preliminary workshop paper (2 models, 3 harnesses, 50 tasks).
- ImpossibleBench: stronger models cheat more as a trend; newer Claude models cheat less than Sonnet 3.7.
- Anthropic multi-agent research system: +90.2% over a single agent on Anthropic's internal research eval, at
  about 15x the tokens of a chat. Anthropic says it fits parallel work, not shared-context domains.
  Confirmed by Anthropic's own post; the coding wording was not confirmed.
- Equal-budget single vs multi-agent studies (arXiv 2604.02460 on multi-hop QA, 2609.04217 on ALFWorld),
  Agentless (arXiv 2407.01489) and WybeCoder (arXiv 2603.29088) are known from abstracts and summaries
  only. None of them measures code quality beyond tests passing.

**Claude Code claims:**

- `MultiEdit` is not a Claude Code tool; it was removed from the matcher.
- The native Stop cap (8 in a row, reset by any tool call) is confirmed. Khoros keeps its own cap and does not
  exit early on `stop_hook_active`.
- The default hook timeout is 600 s. SessionStart `source` can also be `fork`, which starts with a fresh baseline.
- Resume keeps the `session_id`, checked live, so the P0 resume fix holds.
- `khoros-reviewer` lists Bash, so Claude Code does not enforce it as read-only.
