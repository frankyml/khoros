# Khoros plugin (Claude Code and Antigravity)

- Claude Code: `.claude-plugin/plugin.json` and `hooks/hooks.json` (SessionStart, Stop, PostToolUse).
- Antigravity: `.antigravity-plugin/plugin.json` and the root `hooks.json` (SessionStart, PostToolUse,
  PreInvocation, Stop), calling the same gate with `--host antigravity`.
- `bin/khoros-gate`: the gate. `bin/khoros`: the CLI (`verify`, `doctor`, `init`, `pre-push`).
- `_harness/verifier.py`: the checks both of them run. `_harness/board.py`: the task board.
- `_harness/engine.py`: the run engine. `_harness/sandbox.py`: its sandbox. `_harness/dashboard.py`: the dashboard.
- `skills/long-task/`: how to work from the task board. `skills/run/`: how to drive `khoros run` for the user. Everything is stdlib Python 3; nothing is vendored into projects.

The gate runs the repo's test and lint commands from a hook, without a Claude Code permission prompt. Enable
the plugin only in repos you trust, or set `verify.gate: off` / `KHOROS_GATE=off`.

Install from a local checkout, for one repo only (run inside that repo):

    claude plugin install khoros --marketplace /path/to/khoros --scope local

In Antigravity:

    agy plugin install /path/to/khoros/plugin

For the `khoros` command, install the launcher (a copy, not a symlink). It runs the installed plugin, so an
edit in this repo reaches your projects only when you release it:

    install -m 755 /path/to/khoros/bin/khoros-launcher ~/.local/bin/khoros

`KHOROS_HOME=/path/to/plugin khoros ...` runs a development copy on purpose; `bin/khoros` in this repo runs the
working copy directly. `khoros doctor` warns when the `khoros` on PATH is a working copy.

Projects whose ignored files hold secrets (an Android `local.properties` with credentials) should set
`verify.worktree_setup` in `.harness/config.yaml`, so khoros's temporary worktrees get only what tests need:

    verify:
      worktree_setup: "scripts/worktree-setup.sh"   # runs in the worktree; KHOROS_SOURCE_ROOT = your checkout
      setup_readable: [local.properties]            # what it reads there: in the run engine's sandbox the
                                                    # setup step sees only these files of your checkout

After changing anything under `plugin/`, bump `version` in both manifests: Claude Code refreshes an installed
plugin only when its version changes, and it does so by itself once the bump is committed (at the next session
start or reload; `claude plugin update khoros@khoros-local` does it at once), and Antigravity needs the
install command again.
