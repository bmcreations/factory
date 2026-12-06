---
name: factory
description: Use when a task has several stages or needs more than one worker (spec, implement, verify, review, open PR), when asked to run work through a pipeline or orchestrator, or when a project has a docs/pipeline.md stage table to follow.
---

# Factory

Three layers keep the thread the user talks to quiet while the work runs.

| Layer | Does | Does not |
|---|---|---|
| Main session | Handles simple asks itself. For a multi-stage task, briefs one orchestrator, then relays decisions, blockers and the final report. | Watch workers or relay routine updates. |
| Orchestrator | One long turn per task. Picks the first stage, writes the spec, dispatches workers, runs the checks, sends one final report. | Write app code. |
| Workers | One narrow brief each. Implement, review, research. | Start workers of their own. |

## Start

1. Read the project's stage table: `docs/pipeline.md` (see `references/stages-template.md`). If there is none, use the default stages below.
2. A task that needs one stage and one worker runs inline; skip the orchestrator.
3. Otherwise start one orchestrator. Its brief holds: the task, the acceptance checks, the main thread ID, the stage table, and "you may start workers".
   - T3 Code: `delegate_task`; workers are children of the orchestrator.
   - Plain Claude Code: the `Agent` tool.

## Default stages

start → spec → implement → verify → review → open PR → land → finalize spec.
A project's `docs/pipeline.md` replaces or extends this list. A stage runs only when its trigger fires; a skipped stage names its skip rule.

## Rules

- **Spec first.** Write the frozen spec before dispatch, and inline it in every worker brief with the file pointers research already found. A worker should not search again.
- **Four lines open the spec.** `GOAL` (the outcome), `DONE MEANS` (the observable result that ends the task), `NEVER` (what no worker may do here) and `OWNER` (who approves and merges). Write them before anything else; every review is judged against them.
- **Slices when the work splits.** When the spec has three or more pieces that can be built independently, split the implementation into slices: slice 0 writes the shared interfaces with stub bodies, then each slice gets its own worktree, the paths it owns, its model and its check. Slices merge into one feature branch. Below three pieces, one worker is cheaper.
- **Briefs name the check.** Each implementation brief gives the acceptance check: entry point, setup, action, expected result, what would fail.
- **Verify before review before PR.** Run the checks on the branch, then review, then open the PR. A failed check keeps its stage open; rerun after the fix.
- **Tickets, when the project has a board.** If the roster or `docs/pipeline.md` names a task board (for example Vercel Board through the `board` skill), state lives there instead of in briefs alone. The main session opens a root issue when the user starts a thread, puts its ID in the orchestrator's brief, and relays the user's answers. The orchestrator manages every task under the root: it queues its setup and one task per stage or slice with `needs` for the order, puts the task ID in each brief, and blocks a task on anything waiting on the user, so one query lists every open ask. Workers claim their task, log progress in its thread, and complete or fail it.
- **Review gate.** A review passes when the tests pass with the last 20 lines of the run pasted in (plus a trace review such as `agent-strace review`, when the worker's task has one), the build is clean, a UI change was exercised on a running app, the diff stays inside the owned paths, and nothing breaks `NEVER`. The reviewer comes from a different model family than the implementer. A failed gate goes back to the same worker with the exact fixes; a finding that changes scope goes to the user with two or three options.
- **Human gates.** Wake the main session only for: spec approval, a real money or irreversible action, a risky-diff finding, and the final report. The project lists its own gates.
- **Two strikes.** A worker that fails the same task twice gets no third try. It hands back what it tried and what failed. The orchestrator re-scopes once (narrower brief, missing pointer, split, or next tier up). If the re-scoped task fails twice, stop and wake the main session.
- **Stage lines.** Each agent reports `stage: <from> → <to>`, with the skip rule in brackets when a stage is skipped. The orchestrator copies them into its final report.
- **Cheapest worker that can do it.** Pick the model per task from the device's roster, if it has one (see `references/roster-template.md`).

## Final report

One report, in this order: Goal, Done (with the check that shows it works), Next, Needs you, Found.

## Extending

A project adds `docs/pipeline.md` with its stage table, triggers, gates and skip rules, and opens with "Extends the `factory` skill". The file must make sense to someone who does not have this plugin installed.
