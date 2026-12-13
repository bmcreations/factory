# Scorecard

`bin/factory scorecard` keeps a log of finished tasks and finished runs, and derives streaks from
the task records. A project uses
it to move work to a new kind of worker one step at a time: promote after a run of clean tasks,
demote after a run that needed fixes. The tool owns the mechanism. The thresholds belong to the
project, in a policy file passed with `--policy`; the plugin ships none.

## State

The state dir is `$FACTORY_STATE_DIR`, else `~/.claude/state/factory/`; `--state-dir` overrides both.

| File | Holds |
|---|---|
| `ramp-log.yml` | Append-only list of events, each with a `seq` counted from 1: `step` (init, promote, demote), `record` (one finished task or run), `amend` (a correction to a record), `postmerge` (a run's change merged, was backed out, or an earlier such event was voided), `improvement` and `improvement-mark` (written by `garden propose` and `garden mark`). |
| `ramp-step.yml` | `{step, since_seq}`: the current step, and the log position where it began. |
| `ramp.lock` | `flock` target. Every write holds it. |

Counters are never stored. They are recomputed from the records after `since_seq`, with
amendments applied, so an amendment changes the streak without rewriting history. A step change
moves `since_seq`, which resets the counters. A log whose `seq` values are not 1..N is refused as
edited by hand.

Each event is checked against `schema/ramp-log.v1.schema.json` before it is appended; an event
that does not fit is refused and nothing is written. Reading never checks, so a log from an earlier
version still loads. The one exception is a float where the schema wants an integer, such as
`loops: {verify: 1.0}` left by a hand edit: `scorecard status` and `garden` read a whole float as
its integer and print `factory: warning: seq N: <field> is 1.0, not an integer; read as 1` on
stderr. Output and exit codes are unchanged. A write with a float in an integer field is refused.

## Commands

```sh
factory scorecard [--policy FILE] [--state-dir DIR] init [--step N] [--model M --role R [--require-bench]]
factory scorecard ... record --task ID [--config PATH] [--status completed|failed|aborted]
    [--findings N] [--worst none|nit|minor|major|blocker] [--overridden] [--stamp-file PATH ...]
    [--note TEXT]
    # task record
    --first-run pass|fail --fix-rounds N [--role ROLE] [--model M]
    # run record
    --stages A,B,C [--skipped A,B] | --stage-lines FILE
    [--spec-changed] [--gate ID=approved|rejected|overridden ...] [--loop STAGE=N ...]
    [--strike STAGE=N ...] [--wake STAGE=N ...] [--role-model ROLE=MODEL ...]
    [--review-finding PASS:CATEGORY:SEVERITY:COUNT ...] [--merged [--merge-ref TEXT]]
factory scorecard ... postmerge (SEQ | --task ID) --outcome merged|rolled-back|reverted --by NAME
    [--cause defect|deliberate] [--reason TEXT] [--ref TEXT] [--at TIME]
factory scorecard ... postmerge (SEQ | --task ID) --void EVENT_SEQ --by NAME --reason TEXT
factory scorecard ... amend SEQ --set FIELD=VALUE [--set ...] --reason TEXT
factory scorecard ... status [--model M --role R | --all] [--json]
factory scorecard ... promote [--approved-by NAME] [--model M --role R]
factory scorecard ... demote  [--approved-by NAME] [--model M --role R]
```

- `record` starts the log at the policy's `start_step` (default `min_step`, else 0) when none exists, refuses a task id that is already recorded
  (amend it instead), and refuses `--findings 0` with a worst severity, or the reverse. Task and
  run records share one id namespace: a run record takes the run's id (the board root id, or the
  ask and a date), and a retried run gets a new id with the earlier seq in `--note`.
- `record` prints the config it hashed, `factory.yml: <path> <first 12 hex>`, then
  `stamp: <name> <first 12 hex>` per `--stamp-file`, then `recorded seq N`.
- Without `--policy`, `status` shows counters only and `promote`/`demote` exit 2.
- `promote` and `demote` exit 1 when the record does not allow the move, or when the policy
  requires a human and `--approved-by` is missing.
- After each `record`, a demotion is applied when the policy sets `demote.needs_human: false`.

## Two shapes of record

A record with `stages` is a run record; one without is a task record.

| | Task record | Run record |
|---|---|---|
| Is | one worker's finished task | one ask taken through the pipeline |
| Written with | `--first-run`, `--fix-rounds` | `--stages` or `--stage-lines` |
| Ramp counters | counted | never counted |

The orchestrator writes a run record for every run it finishes, completed, failed or aborted,
before it sends its final report, with `--config` set to the pinned `factory.yml`.

Run-record flags without `--stages` or `--stage-lines` exit 2. So do `--first-run`,
`--fix-rounds`, `--role` and `--model` on a run record, and `--stage-lines` together with
`--stages` or `--skipped`.

`--config` is a `factory.yml` or a directory holding one; without it the tool looks in the current
directory. A run record needs one that loads and validates, or it exits 2. A task record never
fails because of it: with a valid config it is stamped, with none it is written unstamped, and a
file that was found but did not load or validate is named in a stderr warning. Only an explicit
`--config` that cannot be read exits 2.

### Fields

Beside the five keys every record has (`first_run_pass`, `findings`, `worst`, `fix_rounds`,
`overridden`). "Tool" means the caller cannot set it.

| Field | Record | Source | Meaning |
|---|---|---|---|
| `status` | both | `--status`, default `completed` | Absent reads as `completed`. `failed`: the work could not be finished. `aborted`: a person or the orchestrator stopped it. |
| `project` | both | tool | The config's `project`. The state dir is shared by every project on the machine. |
| `factory_sha256` | both | tool | SHA-256 of the config file's bytes. |
| `factory_version` | both | tool | `version` in the plugin's `plugin.json`; omitted when it cannot be read. |
| `stamps` | both | `--stamp-file PATH`, repeatable | SHA-256 of each file's bytes, keyed by its basename; never its contents or its directory. Written only when a flag is given. Two files with one basename, or a file that cannot be read, exit 2 and write nothing. Not amendable, like the other stamps. |
| `role`, `model` | task | `--role`, `--model` | The role the task filled and the model it ran on. |
| `models` | run | `--role-model ROLE=MODEL` | The model each role ran on. A role the listed stages use with no model is named in a stderr warning. |
| `stages` | run | `--stages` | Stages that started, in order; unique and non-empty. |
| `stage_reached` | run | tool | The last entry of `stages`. |
| `skipped` | run | `--skipped` | Stages a skip rule removed; disjoint from `stages`. |
| `gates` | run | `--gate ID=OUTCOME`, repeatable, in the order asked | Outcomes `approved`, `rejected`, `overridden` (a person cleared the gate against its approver's answer). |
| `loops` | run | `--loop STAGE=N` | Times that stage's result failed and work went back. |
| `strikes` | run | `--strike STAGE=N` | Two-strike hand-backs at that stage. |
| `wake_ups` | run | `--wake STAGE=N` | Wake-ups of the main session at that stage, not counting gate asks or the final report. |
| `spec_changed` | run | `--spec-changed` | The spec was edited after implementation started. Always written. |
| `review_findings` | run | `--review-finding PASS:CATEGORY:SEVERITY:COUNT`, repeatable | Review findings by category: one entry per category and severity in each review pass, in the order given. Written only when a flag is given. |

On a run record `fix_rounds` is the sum of `loops`, and `first_run_pass` is true when `loops` is
empty and `status` is `completed`. Stage, gate and role ids must exist in the config (`human` is
not a role a model fills), and keys of `loops`, `strikes` and `wake_ups` must be in `stages`;
otherwise `record` exits 2.

The default stamp is still `factory.yml` alone. An edit to a file it does not cover, such as the
roster or the skill text, changes results without changing `factory_sha256`. To record those, the
orchestrator can pass `--stamp-file ~/.claude/roster.md --stamp-file <plugin>/skills/factory/SKILL.md`;
`garden verify` then lists `stamp <name> differs` when the two windows saw different files.

`review_findings` is a flat list of `{pass, category, severity, count}`; `pass` numbers the review
passes of the run from 1, so two passes stay apart. `category` is a free-form slug of lowercase
letters, digits, `-` and `_` (`correctness`, `test-coverage`, `simplification`). `severity` is `nit`,
`minor`, `major` or `blocker`, the same words `--worst` takes without `none`. `count` is a whole
number of 1 or more. A pass, category and severity given twice, or a flag that does not split into
four parts, exits 2. When `--findings` or `--worst` is omitted, `findings` is derived as the sum of
counts across `review_findings` and `worst` as the highest severity present
(`blocker > major > minor > nit > none`); explicit `--findings` and `--worst` still take precedence,
and `fix_rounds` still comes from `--loop`. `garden` reads it for its
`review_category_recurs` rows (see [`garden.md`](garden.md)).

### Stage lines

`--stage-lines FILE` reads the stages and the skipped stages from the `stage:` lines the
orchestrator copies into its final report, or from what `factory plan` prints:

```text
stage: start → spec → implement
stage: implement → verify (review skipped: copy_flag_or_config_only)
- `stage: verify -> open PR [review skipped: docs only]`
stage: open PR (land skipped: draft)
```

Stage ids or names both work, `→` or `->`, the skip note in `(...)` or `[...]` with `; ` between
skips, with or without a leading `- ` and backticks. Other lines are ignored. A stage seen twice is
listed once, where it first ran; loops are not inferred from repeats, so pass `--loop` for them.
A name that is not a stage, a note that names no `<stage> skipped: <reason>`, text after the
note, or a file with no `stage:` line exits 2.

## After the run: merges and backouts

A run record is written when the run ends, often before its change merges, and a change that
passed every stage can still be backed out a week later. `postmerge` events record what happened
to the change afterwards, against the run record's `seq`.

- `record --merged` writes the run record and a `merged` event (`by: factory`) in one write, when
  the change merged before the run ended. `--merge-ref` adds a `ref`. It exits 2 with a `--status`
  other than `completed`, on a task record, and `--merge-ref` without `--merged` exits 2.
- Otherwise whoever learns of the merge or the backout runs `postmerge`. `SEQ` is the run record's
  `seq`; `--task ID` takes the newest run record with that task id.

| Field | Meaning |
|---|---|
| `target` | The `seq` of a completed run record. |
| `outcome` | `merged`; `rolled-back` (the change is still in the history and was taken out of service); `reverted` (the change was undone in the history); `void`. |
| `cause` | Required on a backout, refused on `merged`. `defect`: the change was wrong. `deliberate`: backed out for another reason, such as a planned rollback, a decision to pull the feature, or a revert that unblocks unrelated work. |
| `reason` | One line of at most 200 characters. Required on a backout and on a void, refused on `merged`. |
| `at` | When it happened, for an outcome recorded late; `ts` stands in when it is absent. A date (`2026-05-20`, `20260520`, or a week date such as `2026-W21-3`), alone or followed by one ASCII character that is not a digit (`T` or a space) and a time: `HH`, `HH:MM`, `HH:MM:SS`, `HHMM` or `HHMMSS`. A fraction, after a point or a comma, follows the seconds only. A zone follows a time only: `Z`, or `+` or `-` and an offset in one of the same five shapes. A time with no zone, or a bare date, is read as UTC. `postmerge --at` checks the whole of what was typed against these shapes before it reads any of it, so anything else exits 2 and nothing is written: digits past the sixth of a compact time or offset (`T1000000000008`, `-05000050`), colons in one part of a time and not the other (`T10:1112`), a fraction on the hour or the minute (`T10.5`), offset minutes above 59 (`+00:99`), or a zone on a bare date (`2026-05-20Z`). A `+` or `-` straight after the date is the one character, not a sign: `2026-05-20+05:00` is 05:00 UTC. Python 3.10 reads fewer of these and exits 2 on the rest: the date is `YYYY-MM-DD`, the time and the offset take colons, the offset is `HH:MM` or `HH:MM:SS`, and the fraction is three or six digits after a point. A time in the future, or one that has no UTC date-time (`0001-01-01T00:00:00+01:00`), exits 2. A fraction of a second is kept to the microsecond, and a `postmerge` event's `ts` keeps one too, so two events in one second order as they happened. A fraction of more than six digits (`10:00:00.0000008`, or the same after a comma) exits 2 and nothing is written, since the time would be stored cut to six: round it to the microsecond. A fraction on the UTC offset (`+00:00:00.5`) exits 2 at any length: give the offset in whole seconds, or the time in UTC. |
| `ref` | Free text of at most 200 characters: a commit, a pull request number, a deploy id. |
| `voids` | The `seq` of the `postmerge` event a `void` cancels. A `void` takes no `cause`, `at` or `ref`. |

A run's state comes from its events that no `void` cancels:

| State | When |
|---|---|
| unknown | no event |
| merged | a `merged` event and no backout |
| backed out, defect | at least one backout with `cause: defect` |
| backed out, deliberate | backouts, none of them `defect` |

A run rolled back and then reverted is one backed-out run. Its merge time is the `merged` event's
time; with backouts and no `merged` event, it is the time of the earliest backout. The order the
events were reported in does not change it.

`postmerge` exits 1 and writes nothing when the target is not a completed run record (failed,
aborted, a task record or no record), when `--void` names an event that is not a `postmerge` event
of that target or is already voided, on a second `merged`, on a `merged` dated after the run's
earliest backout, and on a backout dated before the `merged` event. A `merged` reported after a
backout without `--at` takes its `ts`, so it is refused with a line that says to pass `--at`. To
fix an event recorded with the wrong time, void it and record it again.

Once the log holds a `postmerge` event, `status` prints one more line, and the same counts as a
`postmerge` object under `--json`; `status --all` puts them in the global block. With none, the
output is what 0.4.12 printed. `merged` counts every run in a merged or backed-out state.

```text
postmerge: 14 merged of 19 completed runs; backed out 2 (defect 1, deliberate 1)
```

The ramp reads no `postmerge` event: streaks, eligibility, `promote`, `demote` and the candidate
ramps are what they would be without them. `garden` reads them for its `run` `backout_rate` row
(see [`garden.md`](garden.md)).

## What the ramp counts

The counters read task records only. A run record is never counted, and neither is a record whose
`status` is `aborted`. A clean record must also have `status` `completed`, so a `failed` task
breaks the clean streak; whether it counts as bad still depends only on its fix rounds. A record
from v0.4.0 has neither `stages` nor `status`, so it is counted as it was then. `records` in
`status` output is the number of counted records.

v0.4.0 reading a log that holds run records would count them, so do not point an older checkout at
a state dir once run records are in it.

## Amend

`amend` takes `first_run_pass`, `findings`, `worst`, `fix_rounds`, `overridden`, `note`, `status`,
`role` and `model`. On a run record it also takes `stages`, `skipped`, `spec_changed`,
`gates.<id>` (comma-separated outcomes), `loops.<stage>`, `strikes.<stage>`, `wake_ups.<stage>`
(0 removes the key), `models.<role>` and `review_findings` (comma-separated `PASS:CATEGORY:SEVERITY:COUNT`
entries that replace the whole list; an empty value clears it; leaves `findings` and `worst`
unchanged unless they are also amended).

- `project`, `factory_sha256`, `factory_version` and `stage_reached` are not amendable;
  `stage_reached` follows `stages`.
- On a run record `fix_rounds`, `first_run_pass`, `role` and `model` are refused. Amending `loops`
  or `status` recomputes `fix_rounds` and `first_run_pass` in the same amend.
- Each changed map or list is stored whole, so a later amend builds on the earlier one.
- `stages` cannot be added to a task record. Stage keys are checked against the record's own
  `stages`; `amend` takes no `--config`.

## Candidate `(model, role)` ramps

Pass `--model M --role R` to `init`, `status`, `promote` or `demote` to track an independent ramp
for one candidate model in one role without disturbing the global ramp (`ramp-step.yml`):

- Candidate `step` events carry `model` and `role` in `ramp-log.yml`; their streaks count only
  non-aborted task records matching that `(model, role)` after the candidate's last step event.
- Pass `--require-bench` to `init` (or set `require_bench: true` in the ramp policy) to require a
  passing `bench` verdict for `(model, role)` in `ramp-log.yml` before the candidate can enter a
  live ramp (see [`bench.md`](bench.md)).
- `status --all` prints the global ramp alongside every initialized candidate ramp.
- When `demote.needs_human: false`, `record` and `amend` also auto-demote an initialized candidate
  ramp whose `(model, role)` hits the bad streak.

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
