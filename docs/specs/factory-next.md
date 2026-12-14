# Spec: `factory next`

## GOAL

The orchestrator stops working out its next step from prose. It records each stage result and
gate answer in a run log through `bin/factory`, and `factory next` reads that log plus the pinned
`factory.yml` and prints the one next action: run a stage, loop back over `on_fail`, re-scope,
wait at a gate, stop, or done. A try that `limits.two_strikes` forbids is refused when it is
recorded.

## DONE MEANS

- On `skills/factory/references/factory.default.yml`, the trace under "Worked trace" prints the
  lines shown, with the exit codes shown.
- `factory next record` refuses, with exit 1 and the log unchanged, a `started` for any stage
  other than the one `factory next` names, including a further try after `stop`.
- A `--config` whose bytes differ from the file the run started with exits 2 on every `next`
  call and writes nothing.
- The line `factory next scorecard-args` prints is accepted unchanged by `factory scorecard
  record`, and the record holds the loops, strikes and gate outcomes the log implies.
- Every command in Acceptance passes, and `plan`, `validate`, `render`, `check-doc`, `migrate`,
  `preflight`, `scorecard` and `garden` print what 0.4.5 printed, byte for byte.

## NEVER

- `factory next` and `scorecard-args` write nothing. `start` and `record` write only the `--run`
  file, by appending one line. A refused or failed call leaves it byte-identical.
- No network, board, git or child process. `bin/factory` imports no `subprocess` at `46f768e`.
- The tool never checks who answered a gate. `record --gate` takes the caller's word; the sender
  check stays in `SKILL.md` (Human gates).
- No limit of its own. Attempts and rescopes come from `limits.two_strikes` in the config, and no
  flag raises them or skips a check (`--force` does not exist).
- No stage, gate or fact id in the code, beyond `start`, which `build_plan` already treats
  specially (`bin/factory:936`, `:956`).
- No key is added to `schema/factory.v1.schema.json` or `schema/factory.v2.schema.json`.
- Fixtures use invented stages and the names `alpha` and `beta`. The skill text names no project,
  platform or model and repeats no number that `factory.yml` owns.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where (at `46f768e`) | This spec |
|---|---|---|
| The static route for an ask: included stages, skips, order | `build_plan`, `bin/factory:911` | reused; its return gains `kept` and `skipped`, and `plan` prints the same bytes |
| `--fact NAME=true\|false`, `--platforms`, checked against the config | `parse_facts`, `:876`; `cmd_plan`, `:1037` | reused by `next start` and `next record --fact` |
| A gate applies when its `when` matches; every gate with its stage, `at` and `approver` | `matches`, `:592`; `gates_of`, `:211` | reused |
| `on_fail` names a stage that runs earlier | `v2_checks`, `:467-478` | relied on: a loop always goes backwards |
| The fix-loop bound printed per `on_fail` edge | `loop_lines`, `:618` | `next` enforces that bound, counted per target: edges into one stage share it. The printed line is unchanged |
| SHA-256 of the config's bytes, stored as `factory_sha256` | `record_config`, `:1961` | the same hash pins a run log |
| Append one JSON event under `flock`, then `fsync` | `Ramp.append`, `:1665` | the run log is appended the same way |
| Run-record flags `--stages`, `--skipped`, `--gate`, `--loop`, `--strike` | `run_fields`, `:2002` | `scorecard-args` prints them; `scorecard` itself is unchanged |
| A rule that forbids a move exits 1 | `scorecard promote`/`demote` | a refused `record` exits 1 |

Nothing in the tool reads a run before it is over: `plan` is static, and `scorecard record` takes
counts the orchestrator kept by hand. The run log and the transition rules below are new.

## Build order and version

One PR, branch `feat/factory-next`, base `main` at `46f768e` (0.4.5). No slices: every piece
edits `bin/factory`. Two assumptions:

- Version **0.4.7**: `origin/feat/factory-derive` (0.4.6 at `8ed57c1`) merges first; whichever
  lands second takes the next number. Not 0.5.0, which `AGENTS.md` keeps for dropping version 1.
- The sender-check paragraph under Human gates in `SKILL.md` is in place before the `SKILL.md`
  edits below.

## Owned paths

- `bin/factory`: the usage lines in the module docstring, the `next` parser in `build_parser`
  (`:3034`), `cmd_next` and its helpers, the dispatch in `main` (`:3159`), and two added keys in
  `build_plan`'s return (`:1034`).
- `skills/factory/references/next.md` (new); `skills/factory/SKILL.md` (the four edits under Docs).
- `schema/run-log.v1.schema.json`, `tests/test_next.py`, `tests/fixtures/next/alpha.yml` (new).
- `README.md`; `.claude-plugin/plugin.json` (version).

## Commands

```text
factory next --run FILE [--config PATH] [--json]
factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms A,B]
factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
    | --gate ID=raised|approved|rejected|overridden | --rescope STAGE | --fact NAME=true|false ...)
factory next --run FILE [--config PATH] scorecard-args [--aborted]
```

`--run` and `--config` come before the subcommand, as `--policy` does for `scorecard`. `--config`
is the pinned copy from Start step 5 of `SKILL.md`. `record` takes one event form per call.

## The run log

A UTF-8 file of JSON objects, one per line. Every event has `seq` (1..N in order), `ts` (UTC,
seconds) and `event`. Each is checked against `schema/run-log.v1.schema.json` before it is
appended and again when the log is read.

| `event` | Other keys | Written by |
|---|---|---|
| `start` | `log_version: 1`, `project`, `ask`, `facts` (the `--fact` pairs given), `platforms`, `factory_sha256`, `factory_version` | `start`, always line 1 |
| `stage` | `stage`, `result` | `record --stage ID --result R` |
| `gate` | `gate`, `outcome` | `record --gate ID=OUTCOME` |
| `rescope` | `stage` | `record --rescope STAGE` |
| `fact` | `facts` | `record --fact ...` |

**The pin.** `start` stores the SHA-256 of the config's bytes, and every later call compares the
file it was given. A difference exits 2 with `factory: <config> is not the file this run started
with (<12 hex> then, <12 hex> now); pass the pinned copy` and nothing on stdout: `SKILL.md` has a
run read its pinned copy to the end. A different `factory_version` only warns.

**`start` twice.** On a log with the same ask, facts, platforms and hash, `start` prints `already
started` and exits 0 without writing, so a re-entry is safe. With different inputs it exits 2.

**Reading** replays every event through the transition rules below. A line that is not a JSON
object, a `seq` out of order, a first event that is not `start`, an id the config lacks, or an
event `record` would have refused exits 2 as `<file>:<line>: <reason>`.

## Transition rules

State is recomputed on every call and never stored.

- **Plan.** `kept` and `skipped` from `build_plan` for the logged ask and platforms, with the
  facts of line 1 overlaid by each `fact` event in order. `kept` is one linear order; `start`,
  when the config has that stage, counts as passed at line 1.
- **Per stage.** `passed`, `running`, and `sent back from` (set when a later stage returns work to
  it). A stage's **target** is its `on_fail` stage when that stage is in `kept`, else itself.
- **Per target.** `fails` (failed results of every stage with that target since its last rescope)
  and `rescopes` used. Strikes count against the target, not the failing stage; the owner chose
  this at approval. On the default file `verify` and `review` return to `implement` and `implement`
  has no `on_fail`, so the three share one count, as in "fails the same task" (`SKILL.md`, Two
  strikes).
- **Per gate.** `cleared`, and for an `on-finding` gate `raised`.

With `m` = `limits.two_strikes.attempts`, `r` = `limits.two_strikes.rescopes`, and `X` the first
stage in `kept` that has not passed, `factory next` prints the first action that applies:

| # | Condition | Action |
|---|---|---|
| 1 | a target has `fails = m` and `rescopes = r` | `stop`, reason `strikes-exhausted` |
| 2 | a `before` gate was rejected | `stop`, reason `gate-rejected` |
| 3 | a target has `fails = m` and `rescopes < r` | `rescope`, with `r - rescopes` left |
| 4 | a raised `on-finding` gate has no answer; else a passed stage before `X` has an uncleared `after` gate; else `X` has an uncleared `before` gate (gates whose `when` holds, in `gates_of` order) | `wait` |
| 5 | `X` is running, or ready | `run`, `state=running` or `state=ready`; `loop` instead when `X` was sent back from a later stage and has not started since |
| 6 | no `X` | `done` |

`attempt` is `fails + 1` of the named stage's target (on a `loop` line, of `to`). On a `rescope` or
`stop` line `stage` is the target and `from` is the stage whose failed result reached `m`.

What `record` accepts, and what each event does:

| Event | Accepted when | Effect |
|---|---|---|
| `--stage S --result started` | the action is `run S` with `state=ready`, or `loop` to `S` | `S` is running |
| `--stage S --result passed` | `S` is running and no gate is waiting | `S` has passed |
| `--stage S --result failed` | `S` is running and no gate is waiting | `fails` of `S`'s target `+= 1`; work is sent back (below) |
| `--rescope T` | the action is `rescope T` (`T` is a target) | `T.rescopes += 1`, `T.fails = 0` |
| `--gate G=raised` | `G` is `on-finding`, its `when` holds, its stage is running | `G` waits |
| `--gate G=approved`, `G=overridden` | the action is `wait G` | `G` is cleared |
| `--gate G=rejected` | the action is `wait G` | `before`: rule 2. `after`, `on-finding`: work is sent back, and `fails` does not change |
| `--fact ...` | no stage is running and the action is not `stop` or `done` | the plan is recomputed |

**Sent back.** From stage `S` with target `T`, every `kept` stage from `T` to `S` becomes not
passed and not running, and its gates lose `cleared`, so a gate is asked again when its stage runs
again. When `T` is not `S`, `T` is marked sent back from `S`.

Anything else is refused: `record` prints `refused: <event>: <reason>; next: <the current
action>`, appends nothing and exits 1. After `stop` and after `done` no event is accepted.

A stage that a skip rule removed, or that no trigger included, is not in `kept`: it is never `X`
and a `started` for it is refused. A stage that passed and then left the plan through a `fact`
event stays in the log and the rules ignore it.

## Output and exit codes

`factory next` prints one line. `--json` prints the same fields as one object, `action` first;
numbers are integers, and `of` is keyed `attempts` on `run` and `loop`, `rescopes` on `rescope`.

```text
next: run stage=<id> attempt=<n> of=<m> state=ready|running
next: loop from=<id> to=<id> attempt=<n> of=<m>
next: rescope stage=<id> from=<id> left=<k> of=<r>
next: wait gate=<id> stage=<id> at=before|after|on-finding approver=human|<role>
next: stop stage=<id> from=<id> reason=strikes-exhausted
next: stop gate=<id> stage=<id> reason=gate-rejected
next: done
```

`start` prints `started seq 1  factory.yml <12 hex>`; `record` prints `recorded seq <n>`.

| Code | `factory next` | `start`, `record` | `scorecard-args` |
|---|---|---|---|
| 0 | `run`, `loop`, `rescope`, `done`, and `wait` on a gate whose approver is a role | written, or `already started` | the line was printed |
| 1 | the orchestrator may not go on alone: `wait` on a `human` gate, `stop` | the event is refused | the run is open and `--aborted` was not passed; or no stage ever started |
| 2 | usage; a log or config that cannot be read; a config that does not validate; a changed config; a log that does not replay | the same; an unknown stage, gate, ask or fact; `start` over a different run | the same; `--aborted` on a finished run |
| 3 | `version` the tool does not support, a version 1 config, or a `log_version` other than 1 | the same | the same |

A config that does not validate exits 2, as for a run record (`record_config`), not 1 as in
`plan`: exit 1 here always comes with an action or a refusal on stdout. A version 1 file has no
`on_fail`, so its loops cannot be followed; the exit 3 message names `factory migrate`.

## Worked trace

On the default file (`attempts: 2`, `rescopes: 1`); `N` is `factory next --run R --config C`.

```text
$ N start --ask change --fact behavior_change=true     → started seq 1  factory.yml <12 hex>
$ N                                                    → next: run stage=implement attempt=1 of=2 state=ready
  implement started, passed; verify started, failed
$ N                                                    → next: loop from=verify to=implement attempt=2 of=2
  implement started, passed; verify started, passed; review started, failed
$ N                                                    → next: rescope stage=implement from=review left=1 of=1
$ N record --rescope implement; N                      → next: loop from=review to=implement attempt=1 of=2
  implement started, passed; verify started, failed; then the same again
$ N                             → next: stop stage=implement from=verify reason=strikes-exhausted   (exit 1)
$ N record --stage implement --result started          → refused: ...   (exit 1, log unchanged)
$ N scorecard-args
  → --status failed --stages start,implement,verify,review --loop verify=2 --loop review=1 --strike implement=2
  with --ask plan-or-spec, once spec has passed:
$ N                 → next: wait gate=spec-approval stage=spec at=after approver=human   (exit 1)
```

## Feeding the scorecard

`scorecard-args` prints one line of flags for `factory scorecard record`, in the order of this
table, a repeated flag in config order. Every token is a config id, a fixed word or a whole number,
so the line needs no quoting.

| Flag | From the log |
|---|---|
| `--status` | `completed` at `done`; `failed` at `stop`; `aborted` for an open run, only with `--aborted` |
| `--stages` | `start` when the config has it, then each stage with a `started` event, in the order of its first one |
| `--skipped` | the plan's `skipped` stages that never started; omitted when there are none |
| `--gate G=o1,o2` | one flag per gate, its `approved`, `rejected` and `overridden` outcomes in log order; `raised` is not an outcome |
| `--loop S=N` | keyed by the failing stage: failed results of `S`, less the one that ended the run in `stop`; omitted at 0 |
| `--strike T=N` | keyed by the target: times `T.fails` reached `m`; omitted at 0 |

`loops` stay keyed by the failing stage because `garden` reads them so: `stage/<s>:fail_rate` tests
`loops[s]`, and a role's `fix_rounds` maps each key through that stage's `on_fail` itself
(`metric_point`, `bin/factory:2318`). `strikes` move to the target, whose count it is:
`stage/<s>:strike_rate` then names the stage whose task was handed back. `scorecard record` accepts
both, since a target has always started.

The log does not hold `--task`, `--config`, `--role-model`, `--review-finding`, `--wake`,
`--spec-changed`, `--findings`, `--worst`, `--overridden`, `--stamp-file` or `--note`; the caller
still passes those. `--stage-lines` cannot be combined with the printed `--stages`. `stage_reached`
is not fixed here: `scorecard record` sets it to the last entry of `--stages`, the last stage to
start for the first time, which is not always the stage a run stopped at (`review` in the trace
above, which stopped on a `verify` failure). A stopping stage with no earlier failure of its own
then has no `loops` entry either, and `garden` counts no failure of it for that run.

## Numbers

This spec adds no threshold; the two it enforces are the project's. The default `{attempts: 2,
rescopes: 1}` allows `2 × (1 + 1) = 4` failed results per target, and the fourth prints `stop`. On
the default file `implement`, `verify` and `review` share those four, and every other stage has its
own. With `rescopes: 0`, failure number `attempts` prints `stop`.

## Upgrade and compatibility

Additive: no existing command's output and neither factory schema changes; `build_plan`'s two new
keys are not printed. A project that never runs `factory next start` sees no difference, and
hand-counted `scorecard record` flags still work. Only this command refuses a version 1 config.

## Tests

`tests/test_next.py` drives the CLI through `tests/helpers.run`, with logs in temp dirs.
`tests/fixtures/next/alpha.yml` is a version 2 file with two `on_fail` edges into one stage, a
stage that can fail with no `on_fail`, a `before`, an `after` and an `on-finding` gate (one with a
role approver), a skip rule and a trigger.

**Exit 0**
- `start`, then `run` for the ask's first stage; `start` again with the same inputs writes nothing.
- A clean run to `done`, each line as specified; `--json` carries the same fields.
- Fail, then `loop` over `on_fail` with `attempt=2`; the target's `started` turns it into `run`.
  A failed stage with no `on_fail` prints `run` for itself.
- Attempts exhausted by one failure each of two stages with one target: `rescope` names the target,
  `from` the second stage, `left=1 of=1`; after `--rescope`, `attempt=1` again. A failure of a
  stage with another target leaves that count alone.
- A stage skipped by a fact is never named. A `fact` event between stages adds a triggered stage.
- A gate approved, and one overridden, both clear. A role-approver gate prints `wait`, exit 0.
- An `after` gate rejected sends the stage back with `fails` unchanged and is asked again. An
  `on-finding` gate raised, then approved, returns to `run` with `state=running`.
- `scorecard-args` output, appended to `scorecard record --task t1 --config ...` in a temp state
  dir, exits 0; `ramp-log.yml` holds the expected `loops` (by failing stage), `strikes` (by target)
  and `gates`.
- A different `factory_version` in line 1 warns on stderr and prints the same line.

**Exit 1**
- A `human` gate pending: `wait`. Rescopes exhausted across two stages with one target: `stop`
  names the target. A `before` gate rejected: `stop`, `gate-rejected`. `scorecard-args` on an open
  run without `--aborted`.
- `record` refused, log byte-identical: `started` after `stop`, for a skipped stage, and out of
  order; `passed` for a stage not running; `--rescope` when not offered; a gate answer when none
  waits; `raised` on a `before` gate; a `fact` while a stage runs; any event after `done`.

**Exit 2**
- The config changed mid-run (one byte), for `next`, `record` and `scorecard-args`: the message
  holds both hashes and the log is unchanged.
- A malformed log line (not JSON, a `seq` gap, a first event that is not `start`, an unknown
  `event`), an unknown stage in an event, and an event that does not replay (`passed` with no
  `started`): each named as `<file>:<line>`.
- `record` with an unknown stage, gate or fact, with two event forms, or with none; `start` with
  an unknown ask or platform, or over a log with a different ask.
- No `--run`, a missing log, a config that does not load or does not validate.

**Exit 3.** `tests/fixtures/bad-version.yml`, `tests/fixtures/v1/default.yml`, and a log whose
line 1 has `log_version: 2`.

**Unchanged.** `plan` output for the default file and `tests/fixtures/multi.yml` is byte-identical
to `46f768e`. Baseline there: `python3 -m unittest` prints `Ran 408 tests` and `OK`.

## Docs

- `skills/factory/references/next.md` (new): the commands, the event table, both transition tables,
  the trace, and a place for the log (`<state dir>/runs/<run id>.jsonl`).
- `skills/factory/SKILL.md`, four edits, all generic:
  1. Start, after step 5: start the run log with `factory next start`, passing the pinned copy,
     the ask, and the task's facts and platforms.
  2. Two strikes: "Do not count by hand. Record each stage result with `factory next record`, then
     do what `factory next` prints. A refused record means the step is not allowed."
  3. Human gates, after the sender check: "Record a gate answer with `factory next record --gate
     <id>=<outcome>` only after that check passes; the tool takes the caller's word."
  4. Final report: `factory next scorecard-args` prints the status, stages, skips, gate outcomes,
     loops and strikes for `scorecard record`. What `tests/test_skill_text.py:38-48` pins stays.
- `README.md`: the usage lines, a `next` row in the tool table, the `Version` line. Module
  docstring in `bin/factory`: one usage line per form (`tests/test_review_fixes.py:180`).

## Acceptance

```sh
python3 -m unittest tests.test_next
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-next.md --header-only
claude plugin validate .
```

## Open decisions

Decision 1 was settled at approval (see "Changes after approval"); 2 to 11 keep their numbers. Each
has a default the implementer follows unless the owner says otherwise.

2. **`wait` on a human gate and `stop` exit 1, as does a refused `record`.** Default: yes, so a
   script can branch on the code. The other choice exits 0 for every printed action.
3. **A changed config is refused, exit 2.** Default: refuse. The other choice warns and goes on,
   which lets a branch edit to `factory.yml` change the limits mid-run.
4. **The scorecard feed is a printed flag line.** Default: `scorecard-args`, in scope, `scorecard`
   untouched. The other choice, `scorecard record --run-log FILE`, saves the shell splice but edits
   `run_fields`.
5. **Stages only, no platforms or slices.** Default: a `per_platform` stage is recorded passed
   when every platform's task passed, failed when any failed. The other choice adds `--platform`
   to `record` and counts attempts per platform; the scorecard has no per-platform key for them.
6. **A rejected gate is not a strike.** Default: a `before` rejection stops the run; an `after` or
   `on-finding` rejection sends the work back with attempts unchanged, any number of times. The
   other choice counts each rejection as a failed result.
7. **A stage that runs again asks its gates again.** Default: yes, since the approved work has
   changed; it costs one more wake-up per loop through a gated stage. The other choice keeps a
   clearance for the whole run.
8. **`stop` is final for the log.** Default: another try needs a new run log, as a retried run
   takes a new scorecard id. The other choice adds `record --grant-rescope STAGE`, which, like a
   gate answer, carries no proof of who granted it.
9. **Version 1 configs are refused, exit 3.** Default: refuse and name `factory migrate`. The other
   choice reads them with every failure retrying its own stage.
10. **`--run FILE` is required.** Default: the caller names the file; `next.md` recommends a
    path. The other choice adds `--run-id ID`, resolved under the scorecard's state dir.
11. **Wake-ups stay hand-counted.** Default: no `wake` event, so `--wake` is the one count the
    orchestrator still keeps. The other choice adds `record --wake STAGE`, which changes no state.

## Changes after approval

From the owner's review of this spec (2026-12-09):

- **Strikes count against the `on_fail` target** (was open decision 1, whose default counted per
  failing stage). Changed with it: the per-target state and rules 1 and 3; `rescope` and `stop`
  lines name the target as `stage` and gain `from`; `record --rescope` takes the target; the worked
  trace; `--strike` is keyed by the target while `--loop` stays by failing stage; Numbers; the
  tests and the fixture.
- The defaults of decisions 2 to 11 stand as written.

From the review of the implementation (round 1); none changes the default file's behaviour:

- A `loop` line's `attempt` counts the failures of `to`'s target, the same count the `run` line uses.
  This only differs from per-edge counting when `on_fail` edges chain.
- Rules 1 and 3 read only targets still in the plan.
- `record --fact` is refused (exit 1, log unchanged) when it would give a stage that already has a
  failed result a different `on_fail` target, so a fact can't split a strike count.

Later: open decision 5 is superseded by [`factory-next-units.md`](factory-next-units.md), which records one result per unit
(0.4.15).
