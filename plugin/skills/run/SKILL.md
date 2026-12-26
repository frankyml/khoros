---
name: run
description: Use when the user asks to start, resume, watch, stop or unblock a Khoros run (`khoros run`, "run the batch", "run khoros", "how is the run going"), from their own Claude Code session. Not for working a single task by hand (long-task).
---

# Drive a Khoros run for the user

`khoros run` starts a detached engine that works the board's ready tasks unattended, each in a sandboxed worker, and
lands what passes the gate. It costs tokens and moves the target branch: start or resume one only when the user asks.
It outlives this session. If KHOROS_WORKER is set you are one of its workers: none of this is yours.

1. Before starting: `khoros doctor` and `khoros status`. Report what is red. Say which tasks would run.
2. `khoros run [ids...]` starts it (no ids: every ready task); `khoros run resume` goes on after a halt, a pause or a
   stop. A resume accepts the base branch as it is now: when the halt names commits khoros did not make, show them to
   the user first.
3. Within a minute check `khoros run status`: it must show a heartbeat and lanes. NOT RESPONDING means the engine
   hangs: report it, with the command status prints.
   A run cut short by a reboot comes back at the user's next login and notifies them; when it says it waits instead,
   or a session says its engine is not running, `khoros run resume` goes on.
4. `khoros dashboard --open` shows the run; the open page keeps itself up to date.
5. Watch without polling by hand: run this in the background, and act when it ends.

       until khoros run status --json | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d["run"] or {}; sys.exit(not (r.get("state")!="RUNNING" or not d["engine_alive"] or d["not_responding_s"] or d["questions"]))'; do sleep 30; done

6. A BLOCKED task asks the user something: `khoros review` and `khoros task show <id>` give the reason. Find out why,
   tell the user what you found and recommend an answer. Run `khoros answer <id> "<their answer>"` only with what the
   user decided; it is recorded as passed on through Claude Code. When the gate itself looks wrong, say so: do not
   word an answer that gets a worker around a check.
   A landing that waits with "not done: ..." leaves work that no open task will do: show the user what it is, and offer
   to create the follow-up task (a DRAFT they make ready) before they confirm the landing.
7. `khoros run stop` stops it when the user asks.

These are the user's decisions. Run them from this session only after the user decided it in this conversation:
name the command and its target, wait for their yes, then run it (the permission prompt is theirs too; Khoros
records it as passed on through Claude Code): `khoros task ready <id>` and `task edit` of criteria or scope,
`khoros land --confirm <id>`, `khoros spec accept <brief> --yes`, `khoros audit`, `khoros label`, `khoros advice
accept|dismiss`. Never run one on your own initiative, and never to get a worker past a check. Only in the user's
own terminal: `khoros base set` and a run without the sandbox.
