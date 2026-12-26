# Khoros

Khoros is a small local software factory on top of Claude Code: a quality gate, a task board and a run engine. The design
record is `docs/rfc/khoros-v6.md`; every rule and setting is in `docs/reference.md`.
## Verification
- The Stop hook (`plugin/bin/khoros-gate stop`) verifies what this session changed: static checks and the
  project's tests. It blocks the stop on new failures and asks for `/code-review` after large changes.
- Run `bin/khoros verify` before finishing; `--fast` runs static checks only.
- When a check fails, fix the root cause. Do not skip, weaken or bypass it.
- Tests: `python3 tests/run_parallel.py` (the same tests as `python3 -m unittest discover tests/unit`, in parallel).

## Layout
- `plugin/` is the only copy of the code: `bin/khoros`, `bin/khoros-gate`, `_harness/verifier.py`,
  `_harness/board.py` (task board), `_harness/engine.py` (runs), `_harness/sandbox.py`, `_harness/dashboard.py`, `hooks/`, `skills/long-task/`, `skills/run/`.
  `bin/` at the repo root holds symlinks into it, plus `khoros-launcher`. `.harness/` holds only `config.yaml`.
- Release: committing a version bump (both manifests) is the release. Claude Code reads this repo's
  `plugin/` folder and copies the committed version at the next session start or reload in any project, with
  or without `claude plugin update khoros@khoros-local`; Antigravity needs `agy plugin install <repo>/plugin`.
  So commit a bump only when the projects using Khoros have no approval or task run in progress, and keep
  unreleased work on a branch or without a bump. `khoros` on PATH is the launcher, which runs the installed
  plugin. Here, use `bin/khoros`.

## Invariants
- Code over prompt: what must hold is enforced by a check or hook, not by prose.
- Never claim done without a passing `bin/khoros verify`.
- Domain checks are project configuration (`verify.lint_commands`), never core code.
