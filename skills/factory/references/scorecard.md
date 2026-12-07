# Scorecard

`bin/factory scorecard` keeps a log of finished tasks and derives streaks from it. A project uses
it to move work to a new kind of worker one step at a time: promote after a run of clean tasks,
demote after a run that needed fixes. The tool owns the mechanism. The thresholds belong to the
project, in a policy file passed with `--policy`; the plugin ships none.

## State

The state dir is `$FACTORY_STATE_DIR`, else `~/.claude/state/factory/`; `--state-dir` overrides both.

| File | Holds |
|---|---|
| `ramp-log.yml` | Append-only list of events: `step` (init, promote, demote), `record` (one finished task), `amend` (a correction to a record). Each has a `seq` counted from 1. |
| `ramp-step.yml` | `{step, since_seq}`: the current step, and the log position where it began. |
| `ramp.lock` | `flock` target. Every write holds it. |

Counters are never stored. They are recomputed from the records after `since_seq`, with
amendments applied, so an amendment changes the streak without rewriting history. A step change
moves `since_seq`, which resets the counters. A log whose `seq` values are not 1..N is refused as
edited by hand.

## Commands

```sh
factory scorecard [--policy FILE] [--state-dir DIR] init [--step N]
factory scorecard ... record --task ID --first-run pass|fail --fix-rounds N \
    [--findings N --worst none|nit|minor|major|blocker] [--overridden] [--model M] [--note TEXT]
factory scorecard ... amend SEQ --set FIELD=VALUE [--set ...] --reason TEXT
factory scorecard ... status [--json]
factory scorecard ... promote [--approved-by NAME]
factory scorecard ... demote  [--approved-by NAME]
```

- `record` starts the log at the policy's `start_step` (default `min_step`, else 0) when none exists, refuses a task id that is already recorded
  (amend it instead), and refuses `--findings 0` with a worst severity, or the reverse.
- `amend` takes `first_run_pass`, `findings`, `worst`, `fix_rounds`, `overridden` or `note`.
- Without `--policy`, `status` shows counters only and `promote`/`demote` exit 2.
- `promote` and `demote` exit 1 when the record does not allow the move, or when the policy
  requires a human and `--approved-by` is missing.
- After each `record`, a demotion is applied when the policy sets `demote.needs_human: false`.

## Policy

Schema: `schema/ramp-policy.v1.schema.json`.

```yaml
version: 1
steps: [first, second, third]   # names, in order; a step's number is its index
min_step: 0                     # the floor for demotion
# start_step: 0                 # where a fresh log starts; default min_step
promote:                        # omit to never promote
  streak: 5                     # consecutive clean records
  fix_rounds: 0                 # clean: at most this many fix rounds
  worst_at_most: nit            # clean: worst finding no worse than this
  override_breaks_streak: true  # clean: an overridden record is not clean
  first_run_pass: true          # clean: the checks passed on the first run
  needs_human: true             # promotion needs --approved-by
demote:                         # omit to never demote
  streak: 2                     # consecutive bad records
  fix_rounds_at_least: 1        # bad: at least this many fix rounds
  needs_human: false            # applies on record
```

Every key under `promote` and `demote` is required: the tool has no default for a threshold or for
who approves a move. A record is clean when it meets all four `promote` conditions. The numbers
above show the shape, not a recommendation.
