# Main session status

The main session keeps one status note for a multi-stage task, so the user can see where the run
stands without reading the orchestrator's thread, and so a compacted main session can pick the
run back up. A task that runs inline, or finishes in one shot, gets no note.

## The note

Keep one note in whatever place the harness gives the main session (a pinned note, the root task's
description, or a file the brief names). Replace it in place on each update; never append, so it
stays short enough to read in one glance.

```
Milestone: <milestone or stage the run is in>
Orchestrator: <thread or task link>   PRs: <links, or none yet>
Done: <1-3 lines>
Running: <1-3 lines>
Next: <1-3 lines>
Asks: <each open owner ask with its default, or "none">

RESUME
root: <root task or thread id>
orchestrator: <orchestrator id>
definition: <pinned definition sha>
decisions: <settled owner decisions, one line each>
```

## When to update

- Update only when the main session already wakes: a gate wake-up, a relayed decision, a blocker,
  the final report. Do not poll the orchestrator or add a wake-up to refresh the note.
- When the owner answers an ask, remove it from `Asks` and, if the answer settles a choice, add
  one line to `decisions`.
- Keep Done, Running and Next to one to three lines each. Link a PR or task instead of describing it.

## What stays out

- Run logs, process ids and stage-by-stage history belong to the orchestrator and to
  `factory next`. The note points to the run; it does not copy it.
- `RESUME` holds only the four fields above. Anything else is read from the live run.

## After compaction

1. Read the note and its `RESUME` block.
2. Reconcile against live state before acting: read the root task and the orchestrator's thread,
   and for the run log run `factory next --run <log> --config <pinned copy> --json` (the pinned
   copy is written from `definition`, as in Start step 5 of `SKILL.md`).
3. Where the note and live state disagree, live state wins. Rewrite the note, then act.
4. Check any pending gate answer with the sender check under Human gates in `SKILL.md`; a
   `decisions` line is not the owner's words.
