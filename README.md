# Khoros (Χορός)

Khoros is a small software factory for your own projects, built on top of
[Claude Code](https://code.claude.com). You describe the tasks. Khoros runs Claude Code sessions that write, test and
review them on your computer, and merges only the work that passes its checks. It asks you when a decision is yours.

![The Khoros dashboard: two tasks in progress, one question for the owner, the day so far and the Claude limits](docs/dashboard.png)

*The dashboard, with made-up tasks.*

## What it does

- **A quality gate in every Claude Code session.** When Claude finishes, Khoros checks what the session changed and
  runs the project's tests. Claude cannot stop on code it broke or tests it weakened. After three blocks it lets go and
  tells you.
- **Unattended runs.** `khoros run` works through the ready tasks, two at a time by default. It can be stopped and
  resumed, and it goes on after a crash or a reboot.
- **A dashboard.** What is in progress, what needs you, how the day went, and how much of your Claude limits is used.
  It is a local page and updates by itself.

## How a task gets done

1. **Write.** A worker implements the task in its own copy of the repository, inside a sandbox.
2. **Test.** The gate runs the tests. New tests must fail without the change and pass with it, and edits to existing
   tests must be declared.
3. **Review.** Another worker, which never sees the first one's explanations, reviews the change. Risky tasks get
   three reviews. Documentation and small, safe refactors get none.
4. **Merge.** Khoros merges the work in a temporary folder, runs the tests again and only then moves your branch. It
   never pushes.

A task waits for you when it has a question, reaches its spending limit, keeps failing, or changes something that
always needs your OK, such as build files, CI or Khoros's own settings.

## What you need

- Linux with [bubblewrap](https://github.com/containers/bubblewrap) 0.11 or later, for the sandbox of the runs
- Claude Code, signed in
- Python 3 (used with 3.14; nothing else to install) and git
- A project with tests

## Install

```bash
git clone https://github.com/frankyml/khoros.git ~/khoros
install -Dm 755 ~/khoros/bin/khoros-launcher ~/.local/bin/khoros

cd ~/your-project
claude plugin install khoros --marketplace ~/khoros --scope local
khoros init      # writes .harness/config.yaml: check the test command in it, then commit the file
khoros doctor    # says what is missing
```

`~/.local/bin` must be on your `PATH`. Restart Claude Code in the project to load the plugin. The gate runs your project's own commands without asking, so
use Khoros only in projects you trust. For Antigravity and updates, see [plugin/README.md](plugin/README.md).

## Your first run

```bash
khoros task create search-1 "Search products by name" \
  --criteria "a word finds every product whose name has it; an empty search shows all products" \
  --files "src/search,tests"

khoros run               # starts in the background
khoros dashboard --open  # follow it here
```

You can also ask Claude Code in the project to create the tasks and start the run. Tasks it creates are drafts until you
approve them. To start from an idea instead, write it in a file: `khoros run --mode product idea.md` proposes the
tasks, and nothing is built until you accept them.

| Command | What it does |
|---|---|
| `khoros status` | shows the tasks |
| `khoros review` | lists what needs you |
| `khoros answer <task> "..."` | answers a task's question |
| `khoros land --confirm <task>` | approves a merge that waits for you |
| `khoros run stop`, `khoros run resume` | stops the run, or goes on with it |
| `khoros revert <task> --reason "..."` | takes a merged task back out |
| `khoros stats` | shows how the work is going: time, cost, refusals, reviews |
| `khoros verify` | runs the checks and tests by hand |

## Costs and limits

Runs use your Claude subscription or API credit. Khoros counts the use at API list prices and stops at a limit:

| Setting | Default | When it is reached |
|---|---|---|
| `budget.session_usd` | $15 | the task stops and asks you |
| `budget.task_usd` | $30 | the task stops and asks you |
| `budget.day_usd` | $200 | the run pauses until midnight |

Change them in `.harness/config.yaml`, or turn one off with `off`. Sessions already at work finish first, so a day
can go somewhat over.

## What it does not protect you from

- **Passing tests are not proof.** Khoros is as good as your tests and the criteria you write. A reviewer can miss a bug.
- **Workers can use the network** and read what you list for the sandbox. They do not see the rest of your home folder,
  your passwords or Docker, and their changes to build caches are thrown away.
- **Code under test could fake its own results.** The gate looks for known tricks and the reviewer is asked to, but
  neither is a guarantee.
- **The sandbox covers runs only.** In your own Claude Code sessions, tests run as you.

## Results so far

On an Android app in December 2026, 45 tasks went through the gate and 23 passed at the first try. The gate refused 68
of 137 submissions. Most of those refusals were about the worker's report and not its code, and v7 handles many of them
without a new attempt. In an earlier benchmark of six hard tasks, Khoros v4 solved as many as plain Claude Code at 0.97
times the cost. v7 has not been measured against plain Claude Code.

## More

- [Reference](docs/reference.md): every rule, setting and limit in detail
- [Design of v6 and v7](docs/rfc/khoros-v6.md), and the earlier [v5](docs/rfc/khoros-v5.md) and [v4](docs/rfc/khoros-v4.md)
- To work on Khoros itself, use `bin/khoros` in this folder and run the tests with `python3 tests/run_parallel.py`

Licensed under [Apache 2.0](LICENSE).
