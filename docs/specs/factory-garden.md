# Spec: `factory garden`

GOAL: Run records in the scorecard log show where a project's `factory.yml` costs more than it
earns, and show afterwards whether an edit made to fix that worked.

DONE MEANS: `scorecard record` writes stamped run records, failed and aborted runs included;
`factory garden` prints findings keyed to `factory.yml` ids with the count beside each;
`garden propose`, `garden mark` and `garden verify` register an edit, track it and judge it against
the hypothesis written down before it was applied. The acceptance commands below pass, and
`scorecard status --json` on a v0.4.0 log prints what it printed before.

NEVER: `scorecard` and `garden` never write to `factory.yml` or to any file outside the state dir.
No verdict, revert or drop is applied by the tool: each is printed as a proposal for a person. No
policy file ships with the plugin and the tool has no built-in threshold. A record written by
v0.4.0 is counted by the ramp exactly as v0.4.0 counted it. No second store: everything goes in
`ramp-log.yml`.

OWNER: Brandon McAnsh approves this spec and merges each PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| Append-only `ramp-log.yml`, `seq` 1..N, `flock` on `ramp.lock` | `class Ramp`, `bin/factory:1291` | reused as is; two new event kinds |
| `ramp-step.yml` `{step, since_seq}` | `Ramp.step`, `derive` at `:1419` | unchanged |
| `amend` events merged on read | `effective_records`, `:1379` | more amendable fields; same shallow merge |
| Counters recomputed from records after `since_seq` | `derive` | one filter added (see Ramp counters) |
| Policy file with a JSON schema, none shipped | `load_policy`, `:1356`; `schema/ramp-policy.v1.schema.json` | a second policy file of the same kind |
| `gates_of`, `resolve_role`, `stage_map`, `load_valid` | `:206`, `:857`, `:579`, `:566` | garden reads ids through them |

Out of scope: writing reflections for the reflect plugin, and merging logs across machines.

## Owned paths

- `bin/factory` (stays one file)
- `schema/ramp-log.v1.schema.json` (new), `schema/garden-policy.v1.schema.json` (new)
- `tests/test_scorecard.py`, `tests/test_garden.py` (new), `tests/test_garden_verify.py` (new),
  `tests/test_review_fixes.py` (the subcommand tuple at `:182` only)
- `tests/fixtures/garden-policy.yml` (new)
- `tests/fixtures/ramp-v040/` (new): `ramp-log.yml`, `ramp-step.yml` and `status.json`. Generate
  all three with the unmodified v0.4.0 tool, as the first commit of PR 1 and before any change to
  `bin/factory`: a `step` event, six or more records that include a fix round, a `major` finding
  and an override, one `amend`, then `status --json --policy tests/fixtures/ramp-policy.yml`
  saved as `status.json`.
- `skills/factory/references/scorecard.md`, `skills/factory/references/garden.md` (new),
  `skills/factory/SKILL.md` (the "Ramp log" bullet at `:47` only)
- `README.md`, `.claude-plugin/plugin.json` (`version` only)

Not touched: `schema/factory.v1.schema.json`, `schema/factory.v2.schema.json`,
`factory.default.yml`, `schema/ramp-policy.v1.schema.json`.

## Build order

Three PRs, in this order. Each leaves the tool working.

1. **Records.** Stamps, `status`, run records, the event schema, the ramp filter, amend.
   This ships first because `garden` reads only records written after it: nothing recorded
   earlier carries stage data or a `factory.yml` hash.
2. **Findings.** `factory garden` and the garden policy schema.
3. **Improvements.** `garden propose`, `garden mark`, `garden verify`.

Slices: none. All three pieces edit `bin/factory` and each depends on the one before, so they are
not independent and the three-piece slice rule does not apply. One implementer, three PRs.

## 1. Records

### Two shapes of `kind: record`

A record is a **run record** when it has `stages`, and a **task record** when it does not.

| | Task record | Run record |
|---|---|---|
| Is | one worker's finished task, as in v0.4.0 | one ask taken through the pipeline |
| Written with | `--first-run`, `--fix-rounds` | `--stages` |
| Ramp counters | counted | skipped |
| `garden` | skipped | read |

The populations are disjoint on purpose. A policy with `demote.needs_human: false` demotes on
`record` (`report_and_apply`, `:1550`), so a run record that counted toward the ramp could demote a
worker for a fix round on some other stage.

### CLI

```sh
factory scorecard [--policy FILE] [--state-dir DIR] record --task ID
    [--config PATH] [--status completed|failed|aborted]
    [--findings N --worst none|nit|minor|major|blocker] [--overridden] [--note TEXT]
    # task record
    --first-run pass|fail --fix-rounds N [--role ROLE] [--model M]
    # run record
    --stages A,B,C [--skipped A,B] [--spec-changed]
    [--gate ID=approved|rejected|overridden ...] [--loop STAGE=N ...]
    [--strike STAGE=N ...] [--wake STAGE=N ...] [--role-model ROLE=MODEL ...]
```

- `--first-run` and `--fix-rounds` stop being `required=True` in argparse. Without `--stages`
  both are required; with `--stages` both are refused, as are `--role` and `--model`. Every
  run-record flag is refused without `--stages`. All of these exit 2.
- `--config` is a `factory.yml` or a directory holding one. Without it the tool looks in the
  current directory (`discover_config`). An orchestrator following SKILL.md step 5 passes the
  pinned copy here, so the hash is of the definition the run used. `record` prints the file it
  hashed: `factory.yml: <path> <first 12 hex>`.
- A run record needs a config that loads and validates (`load_valid`); without one it exits 2.
- A task record never fails because of `factory.yml`, since v0.4.0 `record` did not open it.
  With a valid config in reach it is stamped. With none, or with one that does not load or
  validate, it is written without `project` and `factory_sha256`, and a file that was found but
  rejected is named in a stderr warning. Only an explicit `--config` that cannot be read exits 2.
- `project` is required at the top level of both the v1 and the v2 schema, so a config that
  validates always has one.
- The duplicate-task refusal (`bin/factory:1497`) stays as it is: one id namespace per log,
  across both shapes and every project. A run record takes the run's id (the board root id, or
  the ask and a date); each worker's task record keeps its own task id. A retried run is recorded
  under a new id, with the earlier seq in `--note`.

### Fields

New fields, all optional when reading. "Tool" means the caller cannot set it.

| Field | Type | Source | Meaning |
|---|---|---|---|
| `status` | `completed` \| `failed` \| `aborted` | `--status`, default `completed` | Absent reads as `completed`. `failed`: the work could not be finished. `aborted`: a person or the orchestrator stopped it. |
| `project` | string | tool, from the config's `project` | The state dir is shared by every project on the machine. |
| `factory_sha256` | 64 lowercase hex | tool | SHA-256 of the config file's bytes. |
| `factory_version` | string | tool | `version` in `.claude-plugin/plugin.json` under `ROOT`. Omitted when that file cannot be read. No second constant. |
| `role` | role id | `--role` | Task record: the role `--model` filled. |
| `models` | map role id → string | `--role-model` | Run record: the model each role ran on. |
| `stages` | list of stage ids, unique, non-empty | `--stages` | Stages that started, in order. |
| `stage_reached` | stage id | tool | The last entry of `stages`. |
| `skipped` | list of stage ids, unique | `--skipped` | Stages a skip rule removed. Disjoint from `stages`. |
| `gates` | map gate id → list of `approved` \| `rejected` \| `overridden` | `--gate`, repeatable, in the order asked | `overridden`: a person cleared the gate against its approver's answer. |
| `loops` | map stage id → integer ≥ 1 | `--loop` | Times that stage's result failed and work went back (its `on_fail`, or a redo of the stage itself). |
| `strikes` | map stage id → integer ≥ 1 | `--strike` | Two-strike hand-backs at that stage. |
| `wake_ups` | map stage id → integer ≥ 1 | `--wake` | Wake-ups of the main session at that stage, not counting gate asks or the final report. |
| `spec_changed` | boolean | `--spec-changed` | The spec was edited after implementation started. Always written on a run record. |

The roster is a per-device markdown table with no fixed shape, so the tool cannot read a model
from it. The caller passes the model; a missing one reads as `unknown`, which `verify` lists as a
confounder and never treats as a match.

A run record still carries the five v0.4.0 keys, so every reader keeps working. Two are derived,
so no fact has two sources:

- `fix_rounds` = the sum of `loops`.
- `first_run_pass` = `loops` is empty and `status` is `completed`.
- `findings`, `worst` and `overridden` come from their flags. `overridden` means a person overrode
  the run's result; a gate override is recorded in `gates` only.

Checks on a run record, each exit 2: every stage, gate and role id exists in the config (roles:
built-in or `roles_extra`, never `human`); keys of `loops`, `strikes` and `wake_ups` are in
`stages`; `skipped` and `stages` share no id. Roles that the listed stages resolve to
(`resolve_role`) and that have no `--role-model` are named in one stderr warning; the record is
still written.

### Event schema

`schema/ramp-log.v1.schema.json` describes one log event: a `oneOf` over `kind` (`step`, `record`,
`amend`, `improvement`, `improvement-mark`). `Ramp.append` validates the event before writing and
raises `FactoryError` when it does not fit. Reading never validates, so a log from any earlier
version still loads. Every field above is optional in the schema; the five v0.4.0 record keys
stay required.

### Amend

`AMENDABLE` gains `status`, `role`, `model`, and on a run record `stages`, `skipped`,
`spec_changed`, `gates.<id>` (comma-separated outcomes), `loops.<stage>`, `strikes.<stage>`,
`wake_ups.<stage>` (0 removes the key) and `models.<role>`.

- `project`, `factory_sha256` and `factory_version` are not amendable.
- `fix_rounds` and `first_run_pass` are not amendable on a run record. Amending `loops` or
  `status` recomputes both and stores them in the same `set`.
- The amend event stores each changed map or list whole (`"set": {"loops": {"verify": 2},
  "fix_rounds": 2, "first_run_pass": false}`), so the shallow merge in `effective_records` stays
  correct.
- `stages` cannot be added to a task record or removed from a run record.
- Stage keys are checked against the record's own `stages`. `amend` takes no `--config`.

### Ramp counters

`derive` counts task records only: drop a record that has `stages`, and drop a record whose
`status` is `aborted`. `is_clean` also requires `status` to be `completed` (absent counts as
`completed`); `is_bad` is unchanged. `records` in `status` output is the number of counted records.

A v0.4.0 record has neither `stages` nor `status`, so it is counted and judged exactly as before.
`improvement` and `improvement-mark` events are not `record` or `amend`, so `effective_records`
never sees them. They do take `seq` numbers, which is harmless: `since_seq` is compared against
record seqs only.

One limit: v0.4.0 reading a log that holds run records would count them. Do not point an older
checkout at a state dir once run records are in it.

## 2. `factory garden`

```sh
factory garden [--policy FILE] [--state-dir DIR] [--config PATH] [--json]
```

Read-only. It takes no lock that creates the state dir: with no log it prints `no records` and
exits 0, and the directory is still absent afterwards. It needs a config that validates (exit 2
without one), because every row is keyed to an id in that file.

It reads run records whose `project` equals the config's `project`, with amendments applied.
Task records and other projects' records are counted in the header line and otherwise ignored. A
record with no `project` is a task record, so it is never in a row.

### Metrics

`n` is the number of eligible records, `k` the number that match. A map key that is absent on a
run record counts as 0.

| Metric | Eligible | k or value |
|---|---|---|
| `stage/<s>:fail_rate` | `s` in `stages` | `loops[s]` ≥ 1, or `status` is `failed` and `stage_reached` is `s` |
| `stage/<s>:stop_rate` | `s` in `stages` | `status` is not `completed` and `stage_reached` is `s` |
| `stage/<s>:strike_rate` | `s` in `stages` | `strikes[s]` ≥ 1 |
| `stage/<s>:wake_ups` | `s` in `stages` | mean of `wake_ups[s]` |
| `gate/<g>:reject_rate` | `g` in `gates` | `rejected` in `gates[g]` |
| `gate/<g>:override_rate` | `g` in `gates` | `overridden` in `gates[g]` |
| `role/<r>:fix_rounds` | a stage in `stages` resolves to `r` | mean of the sum of `loops[t]` over stages `t` whose target resolves to `r`; the target of `t` is its `on_fail`, else `t` |
| `skip/<s>:skip_rate` | `s` in `stages` or `skipped` | `s` in `skipped` |
| `run:fix_rounds` | every run record | mean of `fix_rounds` |
| `run:wake_ups` | every run record | mean of the sum of `wake_ups` |
| `run:override_rate` | every run record | `overridden`, or `overridden` in any gate's list |
| `run:stop_rate` | every run record | `status` is not `completed` |
| `run:spec_changed_rate` | every run record | `spec_changed` |

`skip/<s>` exists for each stage with a `when` skip rule. The v2 schema gives skip rules no id, so
two `when` rules on one stage share the key. Stage-to-role and `on_fail` come from the config
passed to `garden`, not from the one each record was made with.

### Findings

One row per id and finding kind. Each row uses the most recent `findings.window` eligible records.

| Finding | Fires when |
|---|---|
| `stage/<s>:fail_rate` | n ≥ `min_runs` and value ≥ `stage_fail_rate` |
| `stage/<s>:stop_rate` | n ≥ `min_runs` and value ≥ `stage_stop_rate` |
| `stage/<s>:strike_rate` | n ≥ `min_runs` and value ≥ `stage_strike_rate` |
| `stage/<s>:wake_ups` | n ≥ `min_runs` and value ≥ `stage_wake_ups` |
| `role/<r>:fix_rounds` | n ≥ `min_runs` and value ≥ `role_fix_rounds` |
| `gate/<g>:never_rejects` | n ≥ `gate_never_rejects_min_asks` and reject k = 0 |
| `skip/<s>:never_fires` | n ≥ `skip_never_fires_min_runs` and skip k = 0 |

Row state is one of `finding`, `ok`, `not enough data (n < MIN)`, or `improvement #ID open`.

An improvement entry on a stage changes the rows for that stage, its gates and its skip rule. The
most recent entry on the stage decides:

- proposed or applied: the rows read `improvement #ID open` and never fire.
- kept: only records after its effective seq are used.
- reverted: only records after the `reverted` mark's seq are used.
- withdrawn: no change.

### Output

```
garden: example  38 records (20 run, 18 task; 0 other projects)  factory.yml 3f2a9c01d4e7
key                  kind           k/n     value  threshold  state
stage/verify         fail_rate      9/20    0.45   >= 0.40    finding
stage/review         fail_rate      3/17    0.18   >= 0.40    ok
stage/finalize-spec  fail_rate      1/6     -      >= 0.40    not enough data (n < 8)
gate/spec-approval   never_rejects  0/10    -      15 asks    not enough data (n < 15)
stage/implement      wake_ups       6/20    0.30   >= 0.50    improvement #12 open
...
findings: 1   not enough data: 6   open improvements: 1
ids in records but not in factory.yml: stage/design (4)
```

For a mean, `k` is the summed count. `--json` prints `{"project", "records": {"run", "task",
"other"}, "factory_sha256", "rows": [{"key", "kind", "k", "n", "value", "threshold", "state"}],
"open": [ID], "unknown_ids": {...}}`.

Without `--policy` every row prints `k/n` and the value with state `no policy`, plus the line
`no --policy: counts only, no thresholds applied`, as `scorecard status` does.

Exit codes: 0 no finding, 1 at least one row in state `finding`, 2 usage, I/O, no config or a bad
policy, 3 an unsupported policy `version`.

## 3. Improvements

```sh
factory garden [--policy FILE] [--state-dir DIR] [--config PATH] propose
    --stage ID --finding KEY:KIND --edit-file PATH
    --metric KEY:NAME --direction up|down --target NUMBER --min-runs N
    --by NAME [--note TEXT]
factory garden [...] mark ID applied|kept|reverted|withdrawn --by NAME [--note TEXT]
factory garden [...] [--json] verify ID
```

`ID` is the `seq` of the `improvement` event. `propose`, `mark kept`, `mark reverted` and `verify`
need `--policy` and exit 2 without it. `propose` and `mark` hold the lock; `verify` writes nothing.
`--policy`, `--state-dir`, `--config` and `--json` belong to `garden` and go before the subcommand.

### Events

```json
{"seq": 31, "ts": "...", "kind": "improvement", "project": "example", "stage": "verify",
 "finding": "stage/verify:fail_rate", "edit": "<the file's text>",
 "hypothesis": {"metric": "stage/verify:fail_rate", "direction": "down", "target": 0.2, "min_runs": 10},
 "base_sha256": "<hash of the config at propose time>", "factory_version": "0.4.3", "by": "name"}
{"seq": 34, "ts": "...", "kind": "improvement-mark", "target": 31, "state": "applied",
 "applied_sha256": "<hash of the config now>", "by": "name"}
{"seq": 59, "ts": "...", "kind": "improvement-mark", "target": 31, "state": "reverted", "by": "name",
 "verdict": {"verdict": "not confirmed", "baseline": {"k": 9, "n": 20}, "after": {"k": 2, "n": 11}}}
```

- An entry's state is the `state` of its last mark, or `proposed` with none. Allowed moves:
  proposed → applied or withdrawn; applied → kept or reverted. Any other move exits 1.
- An entry is open while proposed or applied.
- The **effective seq** is the seq of the entry's `applied` mark. It cannot be written into the
  entry itself: the entry is registered before the edit lands, and the log is append-only.
- `mark ID applied` hashes the config and exits 1 when the hash still equals the entry's
  `base_sha256`: the edit is not in the file `--config` points at.
- `mark kept` and `mark reverted` store the verdict `verify` would print at that moment.
- `--stage` is the stage whose definition the edit changes. It is required for every entry,
  including one whose metric is keyed to a gate, a role or the run, and it is the key for the
  one-open-entry rule.
- `--edit-file` is a regular file of at most 16 KB holding the proposed `factory.yml` change as a
  diff or as text. The tool stores it and does not check that it applies.

### `propose`

Refusals, exit 1: an open entry exists for the same `project` and `stage`; `--min-runs` is below
`verify.min_runs_floor`; the baseline as of now already meets `--target`. Exit 2: an id that is not
in the config, a metric name that is not in the Metrics table, a `--target` outside 0..1 for a
rate or below 0 for a mean.

On success it prints the entry, the baseline as of now (`k/n`, value), a warning when that `n` is
below `verify.min_baseline_runs`, the edit text, and:

```
nothing was changed. To apply: make the edit above in factory.yml, then run
  factory garden mark 31 applied --by NAME
```

### `verify`

Let `a` be the effective seq, `m` the hypothesis metric, and `R` the project's run records that are
eligible for `m`, with amendments applied.

| Window | Records |
|---|---|
| Baseline | the last `verify.baseline_max` records of `R` with seq < `a` and seq > `c` |
| After | the records of `R` with seq > `a`, up to the entry's `kept` or `reverted` mark if it has one, leaving out any whose `factory_sha256` equals the entry's `base_sha256` |

`c` is the same cut the findings use: for the most recent earlier entry on the same project and
stage, the effective seq if it was kept or the `reverted` mark's seq if it was reverted, and 0 when
there is none. A baseline therefore never mixes runs from before and after an earlier edit to the
stage. `propose` computes its baseline with the same rule, taking `a` as the next seq.

A record left out for carrying the old hash is a run that was pinned to the old definition and
recorded after the edit landed. The count of these is printed. A record that lacks stage data is
not a run record and is in neither window, so a baseline cannot reach back past the first PR.

Guard metrics are `run:fix_rounds`, `run:wake_ups` and `run:override_rate`, less `m` itself. They
are computed over the same two record sets as `m`, so each window has one `n`. Lower is better for
all three.

`B` and `A` are the baseline and after values of `m`. "Margin" is `verify.margin.rate` for a rate
and `verify.margin.mean` for a mean. The verdict is the first rule that matches:

1. **inconclusive**: the entry has no `applied` mark, or after `n` < the hypothesis `min_runs`, or
   baseline `n` < `verify.min_baseline_runs`. The line names which.
2. **regressed**: `m` moved against the direction by more than the margin (`down`: A − B > margin;
   `up`: B − A > margin).
3. **confirmed**: A meets the target (`down`: A ≤ target; `up`: A ≥ target), A is better than B
   (`down`: A < B; `up`: A > B), and no guard is worse by more than its margin (A − B > margin).
4. **not confirmed**: anything else. The line says `target missed`, or `target met; <guard> got
   worse`.

No significance test is run. `min_runs` and the margins are the only guards against noise, which is
why both counts are printed beside every value.

Confounders are listed and never change the verdict:

- model: per role, the models in each window with counts, when the two windows differ or a record
  has none (`unknown`).
- `factory.yml`: baseline records whose hash is not `base_sha256`; more than one hash in the after
  window.
- factory version: more than one across both windows.
- ramp: a `step` event between the first baseline record and the last after record.
- other entries: an `applied` or `reverted` mark of another entry of this project in that span.

```
improvement #31  example  stage verify  applied at seq 34  by name
hypothesis: stage/verify:fail_rate down to <= 0.20, min_runs 10
baseline: seq 3..33    9/20  0.45
after:    seq 35..58   2/11  0.18   (2 records after seq 34 ran the old factory.yml: left out)
other metrics:
  run:fix_rounds      22/20  1.10  ->  9/11  0.82   ok
  run:wake_ups         6/20  0.30  -> 10/11  0.91   worse by 0.61 (margin 0.25)
  run:override_rate    1/20  0.05  ->  0/11  0.00   ok
confounders:
  model: implementer.first  baseline <model-a> x20 | after <model-a> x8, <model-b> x3
  factory.yml: 2 hashes in the after window
verdict: not confirmed (target met; run:wake_ups got worse)
proposal: drop the rule. Revert the edit registered in #31, then run
  factory garden mark 31 reverted --by NAME
nothing was changed.
```

- `regressed` prints `proposal: revert the edit registered in #ID`, the stored edit text, and the
  `mark ... reverted` line.
- `not confirmed` prints the drop proposal shown above.
- `confirmed` prints the `mark ... kept` line.
- `inconclusive` prints what is missing, for example `3/10 runs` or `not marked applied; 4 records
  since #31 carry a different factory.yml hash`.

`--json` prints `{"id", "state", "hypothesis", "baseline": {"k", "n", "value", "seq": [lo, hi]},
"after": {...}, "left_out", "guards": [...], "confounders": [...], "verdict", "reason", "proposal"}`.

Exit codes: 0 `confirmed` or `inconclusive`; 1 `not confirmed` or `regressed`, where a proposal is
printed; 2 usage, I/O, an ID that is not an improvement, no policy; 3 an unsupported policy version.

## Garden policy

`schema/garden-policy.v1.schema.json`, loaded like the ramp policy (`load_policy`): `version: 1`,
`additionalProperties: false`, `x-` keys allowed, every key below required. The tool has no
default for any of them.

```yaml
version: 1
findings:
  window: 30                        # most recent eligible records a row reads
  min_runs: 8                       # below this a row prints "not enough data"
  stage_fail_rate: 0.40
  stage_stop_rate: 0.25
  stage_strike_rate: 0.20
  stage_wake_ups: 0.5               # mean per run that includes the stage
  role_fix_rounds: 1.0              # mean per run that includes the role
  gate_never_rejects_min_asks: 15
  skip_never_fires_min_runs: 15
review_category:                    # added after approval, see Changes after approval
  min_runs_with: 5                  # a category in this many runs with a review stage is a finding
  min_runs: 10                      # below this many such runs a review row prints "not enough data"
verify:
  min_runs_floor: 10                # a proposal's min_runs cannot be lower
  min_baseline_runs: 8
  baseline_max: 20
  margin: {rate: 0.10, mean: 0.25}
```

### Starter values, and what each produces

These numbers go in `garden.md` as an example and in the owner's own policy file. They are not
tool defaults.

**On the real log today every one of them produces zero.** `~/.claude/state/factory/ramp-log.yml`
on this machine holds one `step` event and no records (read 2026-12-07), and no record written
before the first PR can count.

The 5, 20 and 60 columns are not measured. They assume the default `factory.yml` (8 stages, 1
gate, 1 `when` skip rule, 4 roles: 38 rows) and this mix: `start`, `implement`, `verify`, `open-pr`
and `land` in every run, `review` in 85%, `spec` and its gate in 50%, `finalize-spec` in 30%.
Firing chances are binomial tails for a stated true rate.

| Key | Starter | 5 runs | 20 runs | 60 runs |
|---|---|---|---|---|
| `findings.min_runs` | 8 | **0 of the 36 rows it governs can fire** | 32 of 36 can fire (the four `finalize-spec` rows have n = 6); the gate row and the skip row use their own minimums | 36 of 36 |
| `findings.window` | 30 | no effect | no effect | rows for always-run stages read the last 30 of 60 |
| `stage_fail_rate` | 0.40 | 0 | at n = 20 fires at 8 failures: a stage truly at 25% fires in 10% of logs, one at 50% in 87% | at n = 30 (12 failures): 5% and 90% |
| `stage_stop_rate` | 0.25 | 0 | 5 stops of 20: a stage truly at 10% fires in 4% of logs, at 30% in 76% | 8 of 30: 1% and 72% |
| `stage_strike_rate` | 0.20 | 0 | 4 of 20: truly 5% fires in 2%, truly 20% in 59% | 6 of 30: 0.3% and 57% |
| `stage_wake_ups` | 0.5 | 0 | fires at 10 wake-ups over 20 runs; no rate to estimate from | 15 over 30 |
| `role_fix_rounds` | 1.0 | 0 | fires at 20 fix rounds over 20 runs; no rate to estimate from | 30 over 30 |
| `gate_never_rejects_min_asks` | 15 | 0 | **0: the gate has about 10 asks** | 1 row can fire, on about 30 asks; a gate that truly rejects 10% of asks shows none in 30 asks 4% of the time (21% at the minimum of 15) |
| `skip_never_fires_min_runs` | 15 | 0 | 1 row can fire; a rule that truly applies to 15% of runs shows none in 20 runs 4% of the time | 1 row |
| `verify.min_runs_floor` | 10 | 0 verdicts | at most 1 verdict, and only on a stage in every run | up to 5 in sequence on an always-run stage, 2 on a stage in half the runs |
| `verify.min_baseline_runs` | 8 | 0 verdicts | with the floor, the first verdict needs 18 eligible records | as above |
| `verify.baseline_max` | 20 | no effect | no effect | baseline reads the last 20 before the edit |
| `verify.margin.rate` | 0.10 | n/a | at n = 10 one run is 0.10, so a single extra failure does not read as regressed and two do | at n = 20, three |
| `verify.margin.mean` | 0.25 | n/a | at n = 10, 3 extra fix rounds or wake-ups in total | at n = 20, 6 |

Near-zero results to judge before approving:

- **Everything at 5 runs.** With `min_runs: 8` the tool says "not enough data" on every row until
  the eighth run record that includes a stage.
- **`gate_never_rejects_min_asks: 15` on a 20-run log.** A gate asked in half the runs needs 30
  runs. Lowering it to 10 lets the row fire at 20 runs, and then a gate that rejects one ask in ten
  is reported as never rejecting in 35% of logs.
- **`min_runs_floor: 10`.** For a hypothesis of 0.40 down to 0.20 with nothing truly changed, 10
  after-runs confirm by chance 17% of the time; a floor of 5 would do so 34% of the time and 20
  about 5%. A real drop to 0.15 confirms about 82% of the time at 10. The cost is the wait: a stage
  in half the runs needs 20 more runs for one verdict.
- **`min_runs: 8` fires early.** At n = 8 a stage truly at 25% trips the 0.40 fail-rate row in 11%
  of logs, and a stage that truly stops 10% of the time trips the 0.25 stop-rate row in 19%. The
  same two figures at n = 20 are 10% and 4%. A report made right at the minimum will carry rows
  that later runs take back.

## Acceptance

```sh
python3 -m unittest tests.test_scorecard
python3 -m unittest tests.test_garden
python3 -m unittest tests.test_garden_verify
python3 -m unittest tests.test_review_fixes tests.test_skill_text
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
```

PR 1 runs the first, fourth, fifth and sixth; PR 2 adds the second; PR 3 the third. The repo has
no root `factory.yml`, so `validate` runs on the default file, as CI does.

## Tests

Write each test before the code it covers. Tests build logs by running `record` through
`tests/helpers.py:run` with `--state-dir` in a temp dir and `--config` set to `helpers.DEFAULT`.
AGENTS.md asks for a test per exit code a new command can return.

`tests/test_scorecard.py` (PR 1):

1. A copy of `tests/fixtures/ramp-v040/` used as the state dir gives a `status --json` equal to
   its `status.json`, and every event in its log fits `ramp-log.v1.schema.json`.
1a. A task record in a directory whose `factory.yml` does not validate is written, unstamped,
    with a stderr warning naming the file; an explicit `--config` that cannot be read exits 2.
1b. A run record and a task record cannot share a task id.
2. A task record gets `status: completed`, `project`, `factory_sha256`, `factory_version`; the
   hash equals `hashlib.sha256` of the config bytes; the version equals `plugin.json`'s.
3. A task record with no config in reach is written without `project` and `factory_sha256`.
4. `--config` pointing at a second file changes the hash; stdout names the file hashed.
5. A run record stores `stages`, `stage_reached` (last stage), `gates` as ordered lists, `loops`,
   `strikes`, `wake_ups`, `skipped`, `spec_changed`, `models`.
6. A run record derives `fix_rounds` (sum of loops) and `first_run_pass`.
7. Exit 2: `--stages` with `--first-run`, `--fix-rounds`, `--role` or `--model`; a run flag without
   `--stages`; neither `--stages` nor `--first-run`; an unknown stage, gate or role id; a `--loop`
   key not in `--stages`; a stage in both `--stages` and `--skipped`; `--stages` with no valid
   config; a malformed `ID=VALUE`.
8. A missing `--role-model` warns on stderr, names the role, and still records.
9. `--status failed` and `--status aborted` record on both shapes.
10. Run records leave `clean_streak`, `bad_streak` and `records` unchanged, and never trigger the
    automatic demotion.
11. A `failed` task record breaks the clean streak; an `aborted` one changes no counter.
12. Amend: `loops.verify=2` rewrites `fix_rounds` and `first_run_pass`; `wake_ups.x=0` removes the
    key; `status`, `gates.<id>`, `models.<role>` apply; a stamp, `fix_rounds` on a run record,
    `stages` on a task record and a stage key outside `stages` are refused.
13. Every event the tool writes in this file's tests fits the schema; the schema is a valid
    draft 2020-12 schema.

`tests/test_garden.py` (PR 2):

14. No state dir: prints `no records`, exits 0, creates nothing.
15. No policy: counts only, the `no --policy` line, exit 0.
16. Each of the eight finding kinds fires at its threshold and not one record below it.
17. A row under its minimum reads `not enough data (n < MIN)` and is not a finding.
18. `k/n` is on every row; `--json` carries the same rows.
19. Task records and another project's records are counted in the header and in no row.
20. `findings.window` drops older records.
21. `role/<r>:fix_rounds` follows `on_fail` and `inherit` (a loop at `review` lands on
    `implementer.first` in the default file).
22. An id in the records that the config lacks is listed in the last line.
23. Exit 1 with a finding, 0 without, 2 with no config, 2 on a policy missing a key (the message
    names the path), 3 on policy `version: 2`.
24. `garden-policy.v1.schema.json` is a valid schema, and `tests/fixtures/garden-policy.yml` fits it.

`tests/test_garden_verify.py` (PR 3):

25. `propose` appends an `improvement` event with `base_sha256` and prints the baseline, the edit
    and the "nothing was changed" lines; the config file's bytes are the same before and after.
26. `scorecard status --json` is identical before and after `propose` and `mark`.
27. Exit 1: a second open entry on the same stage; `--min-runs` under the floor; a baseline that
    already meets the target. A second entry is accepted once the first is kept, reverted or
    withdrawn, and on the same stage of another project.
28. Exit 2: unknown stage, unknown metric, target out of range, `--edit-file` missing or over
    16 KB, no `--policy`.
29. `mark`: each allowed move; each disallowed move exits 1; an ID that is not an improvement
    exits 2; `applied` with an unchanged config hash exits 1; `kept` and `reverted` store the
    verdict.
29a. A second entry on a stage whose first entry was kept takes its baseline only from records
     after the first entry's effective seq; after a reverted one, only from records after the
     `reverted` mark.
30. `verify` verdicts, one test each: inconclusive (not applied), inconclusive (after n under
    `min_runs`), inconclusive (baseline under the minimum), confirmed, regressed, not confirmed
    (target missed), not confirmed (target met and a guard worse). Both counts are printed.
31. Exit 0 for confirmed and inconclusive, 1 for regressed and not confirmed.
32. A record after the `applied` mark that carries `base_sha256` is left out and counted.
33. The baseline is the last `baseline_max` eligible records before the effective seq; records
    between `propose` and `applied` are in it.
34. Confounders: a second model for a role, a missing model (`unknown`), a second hash in the
    after window, a second factory version, a `step` event in the span, another entry's `applied`
    mark in the span. Each is listed, and the verdict is the same with and without it.
35. `regressed` prints the revert proposal with the stored edit; `not confirmed` prints the drop
    proposal; neither writes to the log.
36. An amendment to a record in a window changes the verdict.
37. `garden` rows for a stage: `improvement #ID open` while open; only later records after kept
    and after reverted.

`tests/test_review_fixes.py`: add `garden` to the tuple at `:182`. The test at `:185`
requires every `--flag` on a docstring usage line to appear in `factory <cmd> --help`, so the new
docstring line lists parent-parser flags only:
`factory garden [--policy PATH] [--state-dir DIR] [--config PATH] [--json] [propose|mark|verify]`.

## Docs

- `README.md`: the usage block gains the `garden` line; the tool table gains a `garden` row and
  the `scorecard` row says it records tasks and runs; the Layout lines for `schema/` and
  `bin/factory` name the new files and command; Status carries the new version.
- `skills/factory/references/scorecard.md`: the State table lists five event kinds; the `record`
  syntax and the fields table above; the two record shapes; what the ramp counts; the new
  amendable fields.
- `skills/factory/references/garden.md` (new): commands, metrics, verdict rules, the policy shape
  with the starter values marked as an example, as `scorecard.md` does for the ramp policy.
- `skills/factory/SKILL.md`, the "Ramp log" bullet only: beside the task records it writes today,
  the orchestrator writes one run record per run when it sends its final report, under the run's
  own id and with `--config` set to the pinned copy, and `garden` reads them.
  `tests/test_skill_text.py:10` checks bracketed key citations against the v2 schema, so the bullet
  keeps no `[...]` citation, and it names no number.
- Module docstring in `bin/factory`: the `garden` usage line above.

## File pointers

| What | Where |
|---|---|
| `Ramp` (log, step file, lock, `append`) | `bin/factory:1291` |
| `load_policy`; copy its shape for the garden policy | `bin/factory:1356` |
| `effective_records`, `is_clean`, `is_bad`, `derive` | `bin/factory:1379`, `:1390`, `:1399`, `:1419` |
| `cmd_scorecard` (`record` at `:1486`, `amend` at `:1502`), `report_and_apply` | `bin/factory:1467`, `:1550` |
| `AMENDABLE`, `SEVERITIES`, `POLICY_SCHEMA` | `bin/factory:1281` |
| scorecard argparse block; `main` dispatch | `bin/factory:1627`, `:1654` |
| `discover_config`, `resolve_config`, `load_valid` | `bin/factory:108`, `:119`, `:566` |
| `gates_of` (v1 and v2), `stage_map`, `resolve_role`, `load_roles` | `bin/factory:206`, `:579`, `:857`, `:130` |
| `plan` reads skip rules (the `when` form) | `bin/factory:936` |
| `ROOT`, `SCHEMA_DIR`; exit codes `OK, FINDINGS, USAGE, VERSION` | `bin/factory:38`, `:36` |
| Version source | `.claude-plugin/plugin.json` |
| Test base class `Card` (`sc`, `rec`, `status`, `log`) | `tests/test_scorecard.py:13` |
| `run`, `DEFAULT`, `FIXTURES` | `tests/helpers.py` |
| Ramp policy fixture | `tests/fixtures/ramp-policy.yml` |
| Docstring tests | `tests/test_review_fixes.py:180` |
| CI | `.github/workflows/check.yml` |

## Open decisions

Each has a default the implementer follows unless the owner says otherwise.

1. **Does a run record count toward the ramp?** Default: no, the populations are disjoint. The
   other choice is to count it unless a flag excludes it, which risks an automatic demotion from a
   run that had nothing to do with the ramped worker.
2. **Failed and aborted task records in the ramp.** Default: `failed` is never clean and is bad
   only by the existing `fix_rounds` rule; `aborted` is skipped. The other choice is to skip both.
3. **The effective seq is set by `garden mark ID applied`, not at `propose`.** The brief put it in
   the entry. It cannot be known there, because the entry is registered before the edit lands.
   The other choice is to use the entry's own seq and rely on the hash to leave out runs on the
   old definition, which miscounts when another `factory.yml` edit lands in between.
4. **No built-in thresholds.** Default: every policy key is required and `garden` without
   `--policy` prints counts only, as the ramp does. The other choice is to build the starter values
   in as defaults for omitted keys.
5. **Starter values.** Default: the table above. The two to look at are
   `gate_never_rejects_min_asks` (15 or 10) and `verify.min_runs_floor` (10 or 8).
6. **A missing model.** Default: warn and record. The other choice is to refuse a run record that
   names no model for a role its stages use.
7. **Version.** Default: 0.4.1, 0.4.2 and 0.4.3, one per PR, so `factory_version` changes when
   recording changes. README, AGENTS.md and `V1_NOTE` (`bin/factory:523`) promise that version 1
   files stop reading at v0.5.0, so 0.5.0 is not free to use here.
8. **Skip rules have no id.** Default: key them by stage. The other choice adds `id` to `skipRule`
   in the v2 schema, which by AGENTS.md also means the default file, `validate` and the README in
   the same change.

## Open questions, not solved here

- **Records from more than one machine.** The state dir is per machine and `seq` is 1..N per
  file, so two logs cannot be merged and a baseline on one machine does not see runs made on
  another. `project`, `factory_sha256` and `ts` are on each record, which is what a later merge
  would need.
- **Edits outside `factory.yml`.** A roster change or a skill-text change alters results without
  changing the hash. `verify` shows a model change as a confounder; it cannot register either as
  an improvement.

## Additions after approval

- **`review_findings` on a run record** (optional). A flat list of `{pass, category, severity,
  count}` so the review findings of each pass can be grouped by category. `pass` numbers the review
  passes of the run from 1, which keeps two passes apart without a nested list. `category` is a
  free-form slug (`[a-z0-9][a-z0-9_-]*`); `severity` is `nit`, `minor`, `major` or `blocker`, the
  `worst` vocabulary without `none`; `count` is an integer of 1 or more. `record` takes
  `--review-finding PASS:CATEGORY:SEVERITY:COUNT`, repeatable, and refuses it without `--stages`.
  `amend --set review_findings=...` replaces the whole list. The field is not part of
  `fix_rounds`, `first_run_pass` or the ramp counters; `garden` reads it for `review_category_recurs`
  (see Changes after approval).
  Records without it stay valid.

## Changes after approval

- **Hand-edited floats.** A whole float in an integer field (`1.0`) is read as the integer, with a
  warning on stderr naming the seq and the field, in `garden` and in `scorecard status`. Exit codes
  and `--json` do not change, and `record` and `amend` still refuse a float.
- **Window below a minimum.** When a row minimum is above `findings.window`, `garden` warns once
  per minimum, naming the row kinds it holds back and both numbers.
- **Unnamed models.** `verify` lists `model unknown for role X` when no record in either window
  names a model for the role. The verdict is unchanged.
- **`record --stamp-file PATH`** (repeatable). Stores each file's basename and sha256 in an
  optional `stamps` field, which is not amendable. Two files with one basename, or a file that
  cannot be read, exit 2 and write nothing. `verify` lists `stamp <name> differs` as a confounder.
  This covers the roster and skill-text case under Edits outside `factory.yml` when the
  orchestrator passes those files; the default stamp is still `factory.yml` only.
- **`review_category_recurs`.** A `garden` row per review category in `review_findings`. `n` counts
  the most recent `findings.window` runs with a `reviewer.*` stage, `k` the runs among them naming
  the category; the thresholds are the required policy keys `review_category.min_runs_with`
  and `review_category.min_runs`, with no default.
