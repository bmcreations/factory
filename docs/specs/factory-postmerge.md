# Spec: `factory scorecard postmerge`

## GOAL

The scorecard knows what happened to a run's change after it merged. A run record is written when
the run ends, so a rollback or a revert a week later is recorded nowhere today, and a run that
passed every stage and was then backed out reads as a clean run. `scorecard postmerge` appends
that later fact to the ramp log, and `garden` turns it into a rate beside fix rounds and overrides:
of the runs that merged, how many were backed out for a defect.

## DONE MEANS

- `factory scorecard postmerge` appends one `postmerge` event that names a run record and an
  outcome: `merged`, `rolled-back` or `reverted`. A backout carries a cause, `defect` or
  `deliberate`, and a reason.
- `factory scorecard record --merged` writes the run record and its `merged` event in one locked
  write, so a run that lands is marked merged without a second command.
- The target must be a run record whose status, with amendments applied, is `completed`; any other
  target exits 1 and nothing is written.
- `scorecard postmerge --void EVENT_SEQ` cancels a mistaken event by appending another; no event is
  ever rewritten.
- A run's merge time comes from its events and not from the order they were reported in: a
  `merged` event reported after a backout, with an earlier `--at`, sets it.
- Once the log holds a `postmerge` event, `scorecard status` prints the counts: merged, backed out
  for a defect, backed out deliberately.
- `garden` gains a `run` `backout_rate` row, read under a new `postmerge` block of the garden
  policy; `garden models` gains a `backout_rate` column; `propose --metric` takes
  `run:backout_rate`.
- The ramp is unchanged: no `postmerge` event moves a streak, a step, or an auto-demote.
- A log with no `postmerge` event gives the same `scorecard status` output as 0.4.12, and the same
  `garden` table plus one `not enough data` row.
- Each new exit path has a test.

## NEVER

- No reading of git, a forge, a deploy system or the network. A person or the orchestrator reports
  the outcome; the tool records it.
- No rewriting of a run record. What the run was when it ended stays as written.
- No counting of a deliberate backout as a defect.
- No rate printed over runs that are not known to have merged.
- No reuse of the word `reverted` for the garden metric: it already names a state of an
  improvement (`garden mark ID reverted`).
- No company, repository, platform or model name in a fixture or example.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| The run record, written before the final report | `scorecard record`, `SKILL.md` | gains `--merged`; nothing else in it changes |
| `amend`: a correction to a record's own fields | `references/scorecard.md` "Amend" | not used: see below |
| Append-only ramp log, one schema definition per event kind | `schema/ramp-log.v1.schema.json`, `check_event` | one new kind, `postmerge` |
| `run` metrics `fix_rounds`, `override_rate`, `stop_rate`, `wake_ups` | `references/garden.md` "Metrics" | one more, `backout_rate` |
| `garden models` columns | `references/garden.md` | one more column |
| Garden policy, every key required | `schema/garden-policy.v1.schema.json` | one new required block |
| Improvement states `applied`, `kept`, `reverted`, `withdrawn` | `garden mark` | untouched; the new metric takes another name |

Why not `amend`: an amendment says the record was wrong when it was written, and the ramp recounts
its streak from the amended fields. A backout is a later fact about a record that was right. The
run did pass its first run, did take that many fix rounds, and did complete. Folding the backout
into those fields would also move the ramp, which this spec leaves alone.

Why the existing `run` metrics do not cover it: `fix_rounds`, `override_rate` and `stop_rate` all
describe the run up to its record. A run can read 0, 0 and completed and still be backed out the
next day, and that is the case this metric exists to count.

## Build order and version

One change, in this order: the event kind and its schema, `postmerge` and `record --merged`,
`status`, the policy block, the garden row, the `models` column, docs. It ships as one patch
release with the version bump `AGENTS.md` describes. It shares `schema/ramp-log.v1.schema.json`
with the bench-variant proposal opened with this one, which also adds an event kind there;
whichever lands second rebases that file. It does not touch `next_cmd.py`, `plan.py` or the
`factory.yml` schema.

## Owned paths

- `lib/factory/scorecard.py`, `lib/factory/garden.py`, and the `scorecard` parser in
  `lib/factory/cli.py`
- `schema/ramp-log.v1.schema.json` (the `postmerge` definition),
  `schema/garden-policy.v1.schema.json`
- `tests/test_scorecard.py`, `tests/test_garden.py`
- `skills/factory/references/scorecard.md`, `skills/factory/references/garden.md`,
  `skills/factory/SKILL.md` (one recipe line), `docs/cli.md`
- `.claude-plugin/plugin.json` and the README Status line

## The event

```
{seq, ts, kind: "postmerge", target, outcome, by, at?, ref?, cause?, reason?, voids?}
```

- `target` is the `seq` of a run record.
- `outcome` is `merged`, `rolled-back` (the change is still in the history and was taken out of
  service), `reverted` (the change was undone in the history), or `void`.
- `cause` and `reason` are required on a backout and refused on `merged`. `cause` is `defect` (the
  change was wrong) or `deliberate` (it was backed out for another reason: a planned rollback, a
  decision to pull the feature, a revert that unblocks unrelated work). `reason` is one line of at
  most 200 characters.
- `at` is when it happened, for an outcome recorded late; without it `ts` is used.
- `ref` is free text of at most 200 characters: a commit, a pull request number, a deploy id.
- `voids` is the `seq` of the `postmerge` event a `void` cancels.

A run's postmerge state is derived from its events that no `void` cancels:

| State | When |
|---|---|
| unknown | no event |
| merged | a `merged` event and no backout |
| backed out, defect | at least one backout with `cause: defect` |
| backed out, deliberate | backouts, none of them `defect` |

A run's merge time is derived from the same events, and not from the order they were reported in.
An event's time is its `at`, or its `ts` when it has none.

- With a `merged` event, the merge time is that event's time.
- With backouts and no `merged` event, the run counts as merged at the time of its earliest
  backout.

So a `merged` event reported after a backout, with an `--at` before it, replaces the time the
backout implied, and the run has the same state, merge time and `garden` row whichever of the two
was reported first. Voiding the `merged` event returns the run to the time of its earliest backout.

A backout cannot be dated before its merge. `postmerge` refuses, with exit 1 and nothing written, a
`merged` event whose time is after the run's earliest backout, and a backout whose time is before
the run's `merged` event. A `merged` reported after a backout without `--at` takes its `ts`, which
is after the backout, so it is refused with a line that says to pass `--at`. A `merged` event
that carries the wrong time is voided and reported again with `--at`.

A run rolled back and then reverted is one backed-out run.

## Commands

```
factory scorecard [--state-dir DIR] postmerge (SEQ | --task ID)
                  --outcome merged|rolled-back|reverted --by NAME
                  [--cause defect|deliberate] [--reason TEXT] [--ref TEXT] [--at TIME]
factory scorecard [--state-dir DIR] postmerge (SEQ | --task ID)
                  --void EVENT_SEQ --by NAME --reason TEXT
factory scorecard ... record --task ID ... [--merged [--merge-ref TEXT]]
```

- `--task ID` names the newest run record with that task id.
- `record --merged` is refused, exit 2, with a `--status` other than `completed` and on a task
  record.
- `SKILL.md` gains the recipe: pass `--merged` when the run's change merged before the run ended;
  when it merges later, or is backed out, whoever learns of it runs `scorecard postmerge`.

Once the log holds a `postmerge` event, `scorecard status` prints one more line, and the same
counts as an object under `--json`. With none, its output is what 0.4.12 prints.

```
postmerge: 14 merged of 19 completed runs; backed out 2 (defect 1, deliberate 1)
```

## In `garden`

The row is `run` `backout_rate`. Over the project's run records, with amendments applied:

1. Take the runs whose state is merged or backed out and whose merge time, as "The event" defines
   it, is at least `postmerge.min_age_days` old at the time of the call. These are the settled
   runs.
2. The row reads the most recent `findings.window` settled runs. `n` is their count and `k` is how
   many of them are backed out for a defect.
3. Under `postmerge.min_merged` settled runs the row reads `not enough data`. Otherwise it is a
   finding when `k / n` is at or above `postmerge.backout_rate`, as every rate row is.

A run younger than the minimum age is left out even when it has already been backed out. Counting
the young backouts while leaving out the young runs that have not been backed out yet would push
the rate up. They are printed beside the row instead:

```
run   backout_rate   1/9   0.11   >= 0.10   finding
      pending: 4 merged under 7 days, 1 of them backed out; 5 completed runs not marked merged
```

This is the first `run` metric with a row; the others are used only by `propose --metric` and the
verify guards. It gets one because no stage or role row can carry it: the change passed every
stage. `propose --finding run:backout_rate` is accepted with any `--stage` in `stages`, since the
person decides which stage's instructions to change, and `--metric run:backout_rate` is accepted
with direction `down`.

`garden models` adds `backout_rate` over the settled runs each model took part in, and prints `-`
under the minimum. As with the columns beside it, it says the model took part in the run, not that
its role caused the backout.

`garden verify` does not add `run:backout_rate` to its guards. A verify window is the runs since an
improvement was applied, and under the example policy its floor is 10 runs, most of them younger
than the minimum age, so the guard would read `not enough data` on nearly every verify.

The policy block, with the example values that go in `references/garden.md`:

```yaml
postmerge:
  min_merged: 8        # settled runs before the row leaves "not enough data"
  min_age_days: 7      # a merged run counts once it has had this long to be backed out
  backout_rate: 0.10
```

## Output and exit codes

| Exit | `scorecard postmerge` | `scorecard record --merged` | `garden` |
|---|---|---|---|
| 0 | appended | both events appended | as today, plus the row |
| 1 | refused: the target is not a completed run record; `--void` names an event that is not a `postmerge` event of that target, or one already voided; a second `merged` for a run; a `merged` dated after the run's earliest backout; a backout dated before the run's `merged` event | as today | as today; the new row can be a finding |
| 2 | usage; a backout without `--cause` or `--reason`; `merged` with either; `--at` that does not parse or is in the future; `--task` that names no run record | `--merged` with another status or on a task record | a policy with no `postmerge` block |
| 3 | as today | as today | as today |

## Numbers

Under the example policy (`min_merged: 8`, `min_age_days: 7`, `backout_rate: 0.10`,
`findings.window: 30`):

- With 8 to 10 settled runs, one defect backout is a finding: 1 of 8 is 0.125 and 1 of 10 is 0.10.
  With 11 to 20 it takes two, and with 21 to 30 it takes three: 2 of 30 is 0.067 and 3 of 30 is
  0.10. So at small counts the example threshold fires on a single backout. A project that wants
  it quieter early raises `min_merged`; at 11 a single backout never fires alone.
- The row needs 8 merged runs each at least 7 days old, so it reads `not enough data` for at least
  the first 7 days after a project starts marking runs merged, however many runs it does.
- A project that never passes `--merged` and never runs `postmerge` has 0 settled runs: the row
  stays at `not enough data`, and the `pending` line says how many completed runs are not marked
  merged. The rate is only as good as that marking.
- Every existing ramp log has 0 `postmerge` events, so on upgrade every project starts at
  `not enough data`.
- Caps: 200 characters a `reason`, 200 a `ref`.

## Upgrade and compatibility

- The garden policy gains a required block. A policy written for 0.4.12 exits 2 with a line that
  names `postmerge`, as a 0.4.3 policy did when `review_category` became required in 0.4.4. The
  upgrade note carries the three example lines to paste in.
- `schema/ramp-log.v1.schema.json` gains one definition. Nothing in a run record changes, and
  records written before this release are read as state unknown.
- A reader does not check the log against the schema, so an older version loads a log that holds
  `postmerge` events. Whether every 0.4.12 command then ignores the kind it does not know was not
  checked command by command; the upgrade note says to move every reader of a shared log to the new
  version before recording the first event.
- `scorecard promote`, `demote`, the streaks and the candidate ramps read no `postmerge` event.

## Tests

- `postmerge`: each outcome appends; a failed, aborted, task and missing target are each refused; a
  record amended to `failed` after its `merged` event leaves the settled runs; a backout without a
  cause; `merged` with a cause; a second `merged`; `--task` picks the newest run record.
- `--void`: the voided event stops counting; a void of a void, of another run's event and of a
  record are each refused.
- `record --merged`: both events land in one write; refused with `--status failed` and on a task
  record.
- State: a backout with no `merged` event counts as merged; rolled back then reverted is one run;
  defect plus deliberate is a defect.
- Merge time: a `merged --at` dated before a backout gives the same merge time, the same settled
  runs and the same row whether it is reported before the backout or after it; a `merged` reported
  after a backout without `--at`, and a backout dated before the `merged` event, are each refused;
  voiding the `merged` event returns the run to the time of its earliest backout.
- `garden`: the row at 7, 8, 10, 11 and 30 settled runs against the numbers above; a young backout
  is in `pending` and not in the rate; a deliberate backout is in `n` and not in `k`; a policy with
  no block exits 2; `models` prints `-` under the minimum. The age tests fix the time of the call.
- Ramp: a log with and without `postmerge` events gives the same `scorecard status` step, streaks
  and eligibility.

## Docs

`references/scorecard.md` gains the event, the two commands and the status line.
`references/garden.md` gains the metric row, the policy block and the upgrade note. `SKILL.md`
gains the recipe line. `docs/cli.md` lists the command and the flag.

## Acceptance

```sh
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-postmerge.md --header-only
claude plugin validate .
```

## Open decisions

1. The policy block. Default: required, with an upgrade note, matching the rule that every policy
   key is required and the tool has no default. The other choice makes it optional and prints no
   row without it, which spares every existing policy an edit and lets the rate go unread.
2. Young backouts. Default: left out of the rate until the run is `min_age_days` old, and printed
   as pending. The other choice counts a backout the day it is recorded, which shows a bad week 7
   days sooner and overstates the rate while the runs around it are still young.
3. Deliberate backouts. Default: recorded, printed, and not in `k`. The other choice counts every
   backout, which needs no judgment about the cause and charges the pipeline for product decisions.
4. The ramp. Default: untouched. The other choice lets a defect backout break a clean streak or
   demote a candidate; it would need a rule for which role's ramp a backout belongs to, and the run
   record does not say which role's work was wrong.
5. A verify guard. Default: `run:backout_rate` is not a guard, for the reason under "In `garden`".
   The other choice adds it and accepts `not enough data` on most verifies.

## Open questions, not solved here

- Marking a run merged when it merges after the run ended. `--merged` covers a run that lands
  inside the run; the rest depends on someone running `postmerge`. Having `factory next` print the
  flag would need a way to say which stage means merged.
- Attributing a backout to a stage or role. A `--stage` on the event would let a `stage/<s>` row
  carry it; the run record gives no basis for choosing one.
- Time to backout, as a second number beside the rate.
- The `--html` report. It is built from the same rows as the table; whether a `run` row needs a
  place of its own there was not checked.

## Changes after approval

None yet.
