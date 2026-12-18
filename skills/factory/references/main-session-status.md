# Main session status

The main session keeps one status note for a multi-stage task, so the user can see where the run
stands without reading the orchestrator's thread, and so a compacted main session can pick the
run back up. A task that runs inline, or finishes in one shot, gets no note.

## The note

Keep one note in whatever place the harness gives the main session (a pinned note, the root task's
description, or a file the brief names). Create it when the main session briefs the orchestrator,
even if no wake-up is expected before the final report. Replace it in place on each update; never
append, so it stays short enough to read in one glance.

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
definition: <pinned definition sha, or "pending">
decisions: <settled owner decisions, one line each>
```

`definition` is `pending` until the orchestrator has pinned the run. The root's `definition` label
is the authority, not the note: on the next wake-up or recovery, read it from the root and replace
`pending` with that sha. Never pin from the main session's own checkout.

## When to update

- Update only when the main session already wakes: a gate wake-up, a relayed decision, a blocker,
  the final report. Do not poll the orchestrator or add a wake-up to refresh the note.
- Before removing an ask, adding a `decisions` line, or acting on an answer, run the sender check
  under Human gates in `SKILL.md`. If it fails or errors, leave the ask pending and the gate
  open, record nothing, and say so.
- Once an answer passes the check, remove its ask and, if the answer settles a choice, add one
  line to `decisions`.
- Keep Done, Running and Next to one to three lines each. Link a PR or task instead of describing it.

## What stays out

- Run logs, run ids, process ids and stage-by-stage history belong to the orchestrator and to
  `factory next`. The note points to the run; it does not copy it.
- `RESUME` holds only the four fields above. Anything else is read from the live run.

## After compaction

Do the steps in this order. The sender check comes first: do not act, rewrite the note or call `factory next` until step 3 has passed.

1. Read the note and its `RESUME` block.
2. Reconcile against live state: read the root task and the orchestrator's thread, and read the
   pinned `definition` from the root label (see above). Where the note and live state disagree,
   live state wins.
3. Run the Human gates sender check from `SKILL.md` on each new answer to a pending ask: one the
   thread shows the owner giving that the note has not yet recorded. Decisions already verified
   and recorded are not rechecked; the check reads only the newest reply. An answer that fails or
   errors is not recorded: its ask and gate stay pending and the main session asks again. A
   `decisions` line is not the owner's words.
4. For the run log, resolve the exact log path and run id from the linked orchestrator. If the log
   or run id cannot be matched to this root and this definition with certainty, stop here: do not
   call `factory next`, and report that. Otherwise write the pinned copy from the root's
   `definition` (as in Start step 5 of `SKILL.md`) and run
   `factory next --run <log> --config <pinned copy> --json`. The root id and the run id are
   different identifiers: do not pass one where the other is expected.
5. Rewrite the note from live state, remove only the asks whose answers passed step 3, then act.
