# Spec: run timing, and an optional `factory telemetry` digest

## GOAL

A run record says how long the run took and where the time went. The run log already stamps
every event with a `ts`, but nothing reads it: a record carries counts (loops, strikes, wake-ups)
and no seconds, so `garden` cannot tell a stage that is slow to compute from one that sits at a
gate or gets re-run. `factory next scorecard-args` derives the seconds from the log,
`scorecard record` stores them, and `garden --timing` reports compute, retry, queue and gate wait
by stage.

Separately, and only where a project already runs `atel`, `factory telemetry` reads one frozen
atel scope and prints a digest of what the agents did inside a run: failing commands, retries,
repeated inline scripts, long gaps, and commands that recur often enough to be worth a tool.

## DONE MEANS

Timing:

- `factory next scorecard-args` appends timing flags to the line it prints today, derived only
  from the `ts` values in the run log: `--wall`, `--stage-duration`, `--stage-retry`,
  `--stage-queue`, `--gate-wait`, `--human-wait` and `--role-wait`.
- `factory scorecard record` accepts those flags and writes `run_wall_s`, `stage_duration_s`,
  `stage_retry_s`, `stage_queue_s`, `gate_wait_s`, `human_wait_s` and `role_wait_s` on the run
  record, in whole seconds.
- Each log in **Worked examples** gives exactly the flags shown for it, in a run without units
  and in a run with two overlapping units, and the first gives the record shown.
- A log with a `ts` that does not parse, or one earlier than the event before it, gives the line
  0.4.15 prints, a warning on stderr, and the exit code it has today.
- `factory garden --timing` prints one row per stage with compute, retry, queue, human wait and
  role wait in minutes, and one row per gate with its wait. Its numbers come from the ramp log
  alone; the config gives only the row order and the policy, when given, only the window. It
  never exits 1 and needs no new policy key.
- A record written before this change reads as not measured, never as zero. `garden` without
  `--timing` prints what 0.4.15 prints.

Telemetry:

- `factory telemetry --scope NAME` prints a digest of the scope's actions. The same scope, flags
  and `factory.yml` give byte-identical output.
- With no `atel` on `PATH`, no `.atel/events.sqlite`, no such scope, or atel output it cannot
  read, it prints one `telemetry: not available` line and exits 0.
- The digest holds program names, tool names, counts, exit codes, seconds and atel ids. It holds
  no command text, argument, path, input or output.
- A session or action that touches a repo marked `never: read` or `kind: secret` is left out and
  counted.
- Nothing in `next`, `scorecard`, `garden`, `preflight` or the skill's stage loop calls it or
  waits on it.

## NEVER

- Never read the clock to compute timing. Every number comes from `ts` values already in the log,
  so the same log gives the same line on any day.
- Never let timing change the exit code of `scorecard-args`, or the part of its line that 0.4.15
  prints.
- Never amend or backfill timing. `scorecard amend` cannot set a timing field, and no command
  writes timing onto an existing record.
- Never record or read data from a repo whose `factory.yml` entry has `never: read`
  or `kind: secret`, and never use an atel project directory that lies inside one.
- Never run an atel command that writes or captures. `telemetry` calls `sessions`, `scope show`
  and `actions`, and nothing else: no `init`, `run`, `ingest`, `scope create` or `session end`.
- Never print or store an action's preview, input, output, arguments or paths.
- Never let atel being absent, old or broken stop a run or change what another command prints.
- Never write `factory.yml`, a skill, the ramp log or the run log from `telemetry`. Its
  candidates are printed for a person to act on.
- No company, repo, platform or model names in the skill, the fixtures or the stub outputs.

## OWNER

Brandon McAnsh approves this spec and merges the PRs.

## What exists and what this extends

| Existing mechanism | What it does today | What this adds |
|---|---|---|
| `ts` on every run-log event | Written by `next start` and `next record`, UTC to the second. Read by nothing. | The only input to timing. |
| `factory next --json --since 0` | Replays the log and prints the next step after every event. | Timing classifies each interval between two events by that step. No new replay rule. |
| `factory next scorecard-args` | Prints `--status`, `--stages`, `--skipped`, `--gate`, `--loop`, `--strike`. | Seven timing flags after them. |
| `scorecard record --loop/--strike/--wake STAGE=N` | Stage-keyed count maps, refused for a stage that did not run. | Stage-keyed and gate-keyed maps of seconds, with 0 allowed. Duration and retry keys follow the same rule; queue and wait keys need only be in the config. |
| `record` in `schema/ramp-log.v1.schema.json` | `additionalProperties: false`; readers do not validate. | Seven optional properties. |
| `factory garden` | Rows per stage, role, gate and run, with findings from a policy. | A separate `--timing` view with no findings. |
| The guard's repo rules | `factory guard --json` prints each repo's `path`, `kind` and `never`; the hook resolves the paths. | `telemetry` leaves out the same repos, resolved the same way. |

`telemetry` is the one new module. It duplicates nothing in the plugin: no command reads tool
calls today. It is a reader over another tool's CLI, and it adds no state of its own.

## Build order and version

Two PRs, in this order, each with the version bump `AGENTS.md` describes:

1. Timing: `scorecard-args`, `scorecard record`, the schema, `garden --timing`, their references.
2. `factory telemetry` and its reference.

The second depends on nothing in the first except, when `--run` is given, the interval
classifier. Timing ships whether or not telemetry is ever approved.

## Owned paths

Timing: `lib/factory/next_cmd.py`, `lib/factory/scorecard.py`, `lib/factory/garden.py`,
`lib/factory/cli.py`, `bin/factory` (usage text), `schema/ramp-log.v1.schema.json`,
`skills/factory/references/next.md`, `skills/factory/references/garden.md`, `tests/`.

Telemetry: `lib/factory/telemetry.py` (new), `lib/factory/cli.py`, `bin/factory` (usage text),
`skills/factory/references/telemetry.md` (new), one paragraph in `skills/factory/SKILL.md`,
`tests/` and `tests/fixtures/telemetry/` (new).

## Timing: how the seconds are derived

Take the log's events in file order, `e1 … en`, with times `t1 … tn` parsed by the scorecard's
existing `parse_time` (a `ts` with no zone is UTC). Interval `i` runs from `ti` to `ti+1` and is
`ti+1 − ti` whole seconds long. It is classified by the step `factory next` gives after
replaying `e1 … ei`, which is the `next` object `--json --since 0` prints for that `seq`.

| Step after the earlier event | The interval counts toward |
|---|---|
| `run`, `state: running` | `stage_duration_s[stage]`, and `stage_retry_s[stage]` when the attempt is a retry |
| `run`, `state: ready` | `stage_queue_s[stage]` |
| `loop` | `stage_queue_s[to]` |
| `rescope` | `stage_queue_s[stage]` |
| `wait` | `gate_wait_s[gate]`, and `human_wait_s[stage]` when `approver` is `human`, otherwise `role_wait_s[stage]` |
| `units` | see **Units** below |
| `stop`, `done` | nothing; `next record` refuses every event after them (replayed for a rejected `before` gate and for a finished run) |

An attempt is a retry when the `started` event that opened it is not the first `started` event
for that stage (and that unit, when it has one) in the log. A stage run again after a failed
check, a rescope or a rejected gate is a retry alike. The step's own `attempt` field is not used:
in the first worked example it reads `2` on the audit stage's first start, and in the
rejected-gate case below it reads `1` on the draft stage's second.

`run_wall_s` is `tn − t1`. The run ends at its last event, not when `scorecard-args` is called,
so an `--aborted` run gives the same number on every call.

### Units

In a run with units the step is `units`, with lists of ids in `ready` and `running` and gate ids
in `gates`. An id is a unit, whose stage comes from the `units` event, or a stage that has no
units. For each interval:

- every stage with an id in `running` gets the interval once in `stage_duration_s`, and once in
  `stage_retry_s` when any of its running ids is on a retry;
- every stage with an id in `ready` and none in `running` gets it in `stage_queue_s`;
- every gate in `gates` gets the interval once in `gate_wait_s`. Group open gates by stage
  using the pinned config. Credit each stage once per interval to `human_wait_s` if any of
  its gates needs a human, otherwise to `role_wait_s`. This gives human wait precedence
  when both kinds overlap and preserves each gate's full wait in the gate table;
- ids in `held` and `stopped` count nowhere.

A stage's duration is therefore the union of its units' attempts, not their sum. Two stages can
run in the same second, so the per-stage totals of a run with units can exceed `run_wall_s`.
When a retry overlaps another unit's first attempt in the same stage, the second counts as retry.

### What always holds

- `stage_retry_s[s] ≤ stage_duration_s[s]`.
- For each stage, the sum of human and role wait lies between its longest individual gate
  wait and the sum of its gate waits, inclusive, and never exceeds wall time. Both bounds
  are zero for a stage with no gates.
- No value exceeds `run_wall_s`.
- In a run without units, `stage_duration_s + stage_queue_s + gate_wait_s`, summed over their
  keys, equals `run_wall_s`: every second lands in exactly one bucket.

`scorecard record` checks the first three and refuses a line that breaks one, as it refuses a
`--loop` key for a stage that did not run. The fourth is a test on `scorecard-args`, because the
record does not say whether the run had units.

### Zero, absent, and a bad `ts`

- A record is measured when it has `run_wall_s`. The timing flags are all-or-nothing:
  `scorecard record` refuses any of the other six without `--wall`.
- `stage_duration_s` has a key for every stage with a `started` event, and `0` is a valid value
  (started and finished in the same second, or started as the last event of an aborted run).
  The entry stage is in `stages` without a `started` event, so it has no key.
  The other maps leave out a key whose value is 0, and a map with no keys is left off the record.
  In a measured record a missing key means 0.
- If any `ts` fails to parse, or is earlier than the `ts` of the line before it, `scorecard-args`
  prints no timing flag at all. It writes one line to stderr for the first such line,
  `factory: warning: <log>:<line>: ts does not parse; timing left out` or
  `factory: warning: <log>:<line>: ts is earlier than line <n>; timing left out`, and exits as it
  would have. Equal times are fine and give a 0-second interval.
- The flags take whole numbers ≥ 0, parsed with the existing `count_value(raw, what, zero=True)`.
  `--loop`, `--strike` and `--wake` keep their minimum of 1.

### What the numbers do not say

- `ts` is when the event was written. An orchestrator that records `started` late moves seconds
  from the stage to its queue. The log cannot show this.
- Queue means "nothing running and no gate open". It does not say who was being waited for.
  Human time spent outside a gate lands in queue (see **Numbers** for a run where it dominates).
- An aborted run stops at its last event. A gate left unanswered, or a stage left running,
  is counted only up to there, so both are under-reported by an unknown amount.
- Times are whole seconds, so one interval can be off by under a second. The buckets still sum
  to `run_wall_s` exactly, because they partition the same differences.

## Commands

### `factory next scorecard-args`

The timing flags follow the existing ones, in this order: `--wall`, `--stage-duration`,
`--stage-retry`, `--stage-queue`, `--gate-wait`, `--human-wait`, `--role-wait`. Within one flag,
the keys come in the order each first received an interval (for `--stage-duration`, the order of
the first `started` events). Every token stays a config id, a fixed word or a whole number, so the
line still needs no quoting.

### `factory scorecard record`

```
--wall N
--stage-duration STAGE=N   --stage-retry STAGE=N   --stage-queue STAGE=N
--gate-wait GATE=N         --human-wait STAGE=N    --role-wait STAGE=N
```

Each is repeatable except `--wall`, and a repeated key is refused. The keys are checked in three
ways, because queue and gate wait can fall on a stage that never started (in the first example cut
after seq 4, the run waits on `build` while `--stages` is `start,draft`):

| Flag | Its key must be |
|---|---|
| `--stage-duration`, `--stage-retry` | in the stages that ran, as for `--loop` |
| `--stage-queue`, `--human-wait`, `--role-wait` | a stage in `factory.yml`, as for `--stages` |
| `--gate-wait` | a gate in `factory.yml`, as for `--gate` |

None of the seven fields joins the amendable list, so
`scorecard amend --set run_wall_s=1` is refused as it is in 0.4.15. Amending `stages` leaves the
timing maps as they were written.

### `factory garden --timing`

`factory garden [--policy PATH] [--state-dir DIR] [--config PATH] --timing [--json]`. It cannot
be combined with a subcommand, `--html`, `--model` or `--role` (exit 2).

It takes the run records (those with `stages`), with amendments applied: the most recent
`findings.window` of them when a policy is given, all of them without one, as `garden` does for
its own rows. It reports on those that are measured.
A stage has a row when it has a key in any timing map of a measured record, and its `runs` is
the number of measured records where it has one. Stage rows follow the config's stage order; a
stage no longer in the config comes after them, by id. Gate rows are in id order. Nothing is resolved from the current config except that order:
which stage a gate belonged to, and whether a person or a role answered it, were fixed when the
record was written, so a gate since renamed or handed to a role still reports as it ran.

Minutes are printed to one decimal from whole seconds with integer arithmetic,
`(seconds × 10 + 30) // 60` tenths. Compute is `stage_duration_s − stage_retry_s`. `--json`
prints seconds:
`{"timing": {"runs": N, "measured": M, "wall_s": …, "stages": [{"stage", "runs", "compute_s",
"retry_s", "queue_s", "human_wait_s", "role_wait_s"}], "gates": [{"gate", "runs", "wait_s"}]}}`.

## Worked examples

Both logs were built with the existing `factory next` against `tests/fixtures/next/alpha.yml` on
`554c860`, then given the times below. The steps in the third column are what
`next --json --since 0` printed. Times are seconds after the first event.

### One run, no units

Ask `draft-first`, facts `risky=true needs_audit=true docs_only=false`.

| seq | Event | At | Step after it | Interval | Counts toward |
|---|---|---|---|---|---|
| 1 | start | 0 | run draft, ready | 60 | queue draft |
| 2 | draft started | 60 | run draft, running | 600 | duration draft |
| 3 | draft passed | 660 | wait draft-approval, human | 3600 | gate draft-approval, human wait draft |
| 4 | draft-approval approved | 4260 | run build, ready | 60 | queue build |
| 5 | build started | 4320 | run build, running | 1200 | duration build |
| 6 | build passed | 5520 | run check, ready | 10 | queue check |
| 7 | check started | 5530 | run check, running | 300 | duration check |
| 8 | check failed | 5830 | loop check → build | 10 | queue build |
| 9 | build started | 5840 | run build, running | 600 | duration build, retry build |
| 10 | build passed | 6440 | run check, ready | 10 | queue check |
| 11 | check started | 6450 | run check, running | 300 | duration check, retry check |
| 12 | check passed | 6750 | run audit, ready | 10 | queue audit |
| 13 | audit started | 6760 | run audit, running | 300 | duration audit |
| 14 | audit-findings raised | 7060 | wait audit-findings, human | 900 | gate audit-findings, human wait audit |
| 15 | audit-findings approved | 7960 | run audit, running | 300 | duration audit |
| 16 | audit passed | 8260 | wait ship-go, role | 300 | gate ship-go, role wait ship |
| 17 | ship-go approved | 8560 | run ship, ready | 10 | queue ship |
| 18 | ship started | 8570 | run ship, running | 300 | duration ship |
| 19 | ship passed | 8870 | done | | |

`scorecard-args` prints (one line, wrapped here):

```
--status completed --stages start,draft,build,check,audit,ship
--gate draft-approval=approved --gate audit-findings=approved --gate ship-go=approved --loop check=1
--wall 8870
--stage-duration draft=600 --stage-duration build=1800 --stage-duration check=600
--stage-duration audit=600 --stage-duration ship=300
--stage-retry build=600 --stage-retry check=300
--stage-queue draft=60 --stage-queue build=70 --stage-queue check=20 --stage-queue audit=10
--stage-queue ship=10
--gate-wait draft-approval=3600 --gate-wait audit-findings=900 --gate-wait ship-go=300
--human-wait draft=3600 --human-wait audit=900 --role-wait ship=300
```

The first two lines are what 0.4.15 prints for this log. Durations 3900, queue 170 and gate wait
4800 sum to 8870. The record gains:

```json
"run_wall_s": 8870,
"stage_duration_s": {"draft": 600, "build": 1800, "check": 600, "audit": 600, "ship": 300},
"stage_retry_s": {"build": 600, "check": 300},
"stage_queue_s": {"draft": 60, "build": 70, "check": 20, "audit": 10, "ship": 10},
"gate_wait_s": {"draft-approval": 3600, "audit-findings": 900, "ship-go": 300},
"human_wait_s": {"draft": 3600, "audit": 900},
"role_wait_s": {"ship": 300}
```

With that one record in the log, `factory garden --timing` prints:

```
timing: 1 of 1 runs measured, wall 147.8 min
stage  runs  compute  retry  queue  human wait  role wait
draft     1     10.0    0.0    1.0        60.0        0.0
build     1     20.0   10.0    1.2         0.0        0.0
check     1      5.0    5.0    0.3         0.0        0.0
audit     1     10.0    0.0    0.2        15.0        0.0
ship      1      5.0    0.0    0.2         0.0        5.0
total           50.0   15.0    2.8        75.0        5.0

gate            runs   wait
audit-findings     1   15.0
draft-approval     1   60.0
ship-go            1    5.0
```

The `total` row is computed from summed seconds, not from the rounded rows.

### Two units that overlap

Ask `change`, all three facts false, units `u1` and `u2` on `build`.

| seq | Event | At | Step after it | Interval | Counts toward |
|---|---|---|---|---|---|
| 1 | start | 0 | run build, ready | 30 | queue build |
| 2 | units | 30 | units, ready u1 u2 | 70 | queue build |
| 3 | u1 started | 100 | units, running u1, ready u2 | 60 | duration build |
| 4 | u2 started | 160 | units, running u1 u2 | 240 | duration build |
| 5 | u1 passed | 400 | units, running u2 | 100 | duration build |
| 6 | u2 failed | 500 | units, ready u2 | 20 | queue build |
| 7 | u2 started | 520 | units, running u2 | 180 | duration build, retry build |
| 8 | u2 passed | 700 | units, ready check | 10 | queue check |
| 9 | check started | 710 | units, running check | 300 | duration check |
| 10 | check passed | 1010 | units, gates ship-go | 300 | gate ship-go, role wait ship |
| 11 | ship-go approved | 1310 | units, ready ship | 10 | queue ship |
| 12 | ship started | 1320 | units, running ship | 300 | duration ship |
| 13 | ship passed | 1620 | done | | |

Timing flags: `--wall 1620 --stage-duration build=580 --stage-duration check=300
--stage-duration ship=300 --stage-retry build=180 --stage-queue build=120 --stage-queue check=10
--stage-queue ship=10 --gate-wait ship-go=300 --role-wait ship=300`.

`build` is 580, the union of 100–500 and 520–700, where the sum of the three attempts is 820.
Interval 3 is duration and not queue, because `build` has a running unit.

### Edge cases, one test each

| Log | Result |
|---|---|
| The first example with seq 9's `ts` set earlier than seq 8's | The 0.4.15 line, the "earlier than line 8" warning naming line 9, exit 0 |
| The first example with seq 5's `ts` set to `yesterday` | The 0.4.15 line, the "does not parse" warning naming line 5, exit 0 |
| The first example cut after seq 4, then an `external` event at 5000, `--aborted` | `--stages start,draft` as today, then `--wall 5000 --stage-duration draft=600 --stage-queue draft=60 --stage-queue build=740 --gate-wait draft-approval=3600 --human-wait draft=3600`; `scorecard record` accepts the `build` key |
| `start` at 0, `build started` at 72, `--aborted` | `--wall 72 --stage-duration build=0 --stage-queue build=72` |
| The first example cut after seq 3, `--aborted` | `--wall 660 --stage-duration draft=600 --stage-queue draft=60`, no `--gate-wait`: the open gate has no closing event |
| Two events with the same `ts` around a stage | That stage's duration is `0`, key present |
| `draft` started at 60 and passed at 660; `draft-approval` rejected at 1260; `draft` started at 1270 and passed at 1570; approved at 1870, `--aborted` | `--wall 1870 --stage-duration draft=900 --stage-retry draft=300 --stage-queue draft=70 --gate-wait draft-approval=900 --human-wait draft=900`: both waits under the one gate id, the second run of `draft` as retry |
| A `log_version: 1` log | Same rules; nothing depends on the version |

## Telemetry

### What atel provides

Read from the source of `grahamhelton/atel` at commit `33cec48`, not from a run: no atel command
was executed and no events database was opened while writing this. atel has no tag or release,
so that commit is the interface this spec is written against.

- Storage is `PROJECT/.atel/events.sqlite`; scope manifests are `PROJECT/.atel/scopes/NAME.json`.
- `atel --json scope show NAME` prints the manifest, including `session_ids` and
  `through_sequence`. A scope is a set of sessions with an upper sequence bound. It has no lower
  bound and no time window, and `scope create` is a write that never overwrites a name.
- `atel --json actions --session ID --through SEQ --after CURSOR --limit N` pages a session's
  tool actions in ascending sequence (`--after` exclusive, limit at most 10000). `actions` takes
  no `--scope`, so the caller applies the manifest's two fields itself.
- Each action has `id`, `sequence`, `session_id`, `harness`, `agent_id`, `tool_name`, `preview`,
  `state` (`proposed`, `denied`, `started`, `result_observed`), `exit_code`, `tool_error` and
  `first_observed` with `received_at` and an optional `source_timestamp`.
- `preview` is the action's input cut to 160 characters, the shell command when the input has
  one. atel's README says it "does not redact secrets", and its skill file says a preview "can
  contain secrets".
- `received_at` is set when the event is inserted. For a session ingested after the fact it is
  the ingest time, not the time the tool ran. `source_timestamp` is copied from the event's own
  `timestamp` field when that is a valid time.
- `atel --json sessions` lists `id`, `harness`, `working_directory`, `started_at` and, once the
  session has ended, `ended_at`. `started_at` is the insert time when the producer supplies none.
- atel captures three harnesses natively. Any other harness has to be fed to `atel ingest` one
  event at a time, so a digest covers only the sessions someone arranged to capture.
- Exit codes: 0, 1 runtime, 2 invalid input, 4 not found, 5 conflict.

### Command

```
factory telemetry --scope NAME [--run FILE] [--project DIR] [--config PATH]
                  [--min-repeats N] [--gap-seconds N] [--json]
factory telemetry --run FILE [--project DIR] [--config PATH] [--json]
```

`--project` is the directory that holds `.atel`; the default is the current directory, with no
search upward. It is always passed to atel as `--project`, so `ATEL_PROJECT` has no effect.

With `--scope`, it prints the digest. With `--run` as well, only actions inside the run's window
(first `ts` to last `ts`) are digested and each gap is labelled with all distinct running
stages at its start, sorted by stage id. Use half-open log intervals and the last event at a
tied time. With no running stage, use the sorted waiting stages, then ready stages, then
`idle` if neither exists. Count the gap once regardless of how many labels it has. An action's time is `source_timestamp` when present,
otherwise `received_at`; the coverage section says how many used each.

With `--run` and no `--scope`, it reads the session list only and prints the sessions whose
`started_at`–`ended_at` span overlaps the run's window, followed by the `atel scope create` line
that would freeze them. A session with no `ended_at` counts as still open. A session ingested
after the run can carry its ingest time as `started_at` and is then missed; the operator adds it
to the scope by id. It does not run the `scope create` line. Creating a scope is the operator's
step.

Order of work, which is what keeps the guardrails:

1. Load `factory.yml` and resolve the protected paths: every repo with `never: read` or
   `kind: secret`, resolved against the roots the guard hook uses (`factory-guard.md`, "Finding
   the config and resolving paths"). No `factory.yml` is exit 2.
2. Require a dedicated project whose capture environment excluded protected repos for the
   entire recording. The operator must verify that isolation before invoking either mode.
   Mixed or unknown capture history is ineligible. Resolve the project, .atel directory,
   database and scope paths before use. If any lies inside a protected path, escapes the
   project through a link, or cannot be checked, return not available without starting atel.
   Preview filtering is a second check. It cannot establish that a recording is safe.
3. If `atel` is not on `PATH`, or `PROJECT/.atel/events.sqlite` does not exist: not available.
4. With `--scope`, run `scope show`. A missing scope, an empty `session_ids` or a `through_sequence` that is not a
   positive integer: not available.
5. `sessions`, paged. In either mode, a session whose `working_directory` is missing or protected is
   dropped here, before any of its actions are requested.
6. Stop after listing eligible sessions for `--run` alone. Otherwise request `actions` for each remaining session, paged to the end with `--through`.
7. An action whose `preview` contains a protected repo's absolute path, or its directory name as
   a path component, is dropped and counted before anything else is done with it. A directory
   name shared with an unprotected folder drops more than it must, which is the safe direction.

atel is started with an argument list and no shell, with a 30-second limit per call. A non-zero
exit, a timeout, or output that is not the JSON described above is "not available" with the
reason in the line, and exit 0.

### The digest

Every action is reduced to a shape, and only the shape leaves the process.

- Only recognized shell tools enter the command parser. For other tools use a fixed tool
  label such as `tool:read_file` from a static allowlist, or `other`. Never derive a label
  from arbitrary tool input.
- Discard the entire preview before classification if it reaches the 160-character limit,
  indicates truncation, or cannot be parsed unambiguously. Count these exclusions in coverage.
  Never include discarded text in a diagnostic, retry comparison or example id list.
- Parse a restricted shell grammar without evaluation. Recognize single and double quotes and
  backslash escapes. Only unquoted, unescaped `&&`, `||`, `;` and `|` between complete simple
  commands separate commands. Reject unmatched quotes, substitutions, comments, redirections,
  here-documents, multiline input and unsupported syntax. Reject the whole action on any parse
  failure. An action counts once per distinct shape.
- Skip plain leading assignments. Read only a literal command word and a recognized literal
  subcommand or interpreter flag. For wrappers with ambiguous options, return `other`.
  Emit only fixed labels from a versioned table in the implementation. Never copy a token
  into a label. Unknown programs and extensions map to `other`.
- Include `script:.sh` and `script:.py` for paths with those extensions. For interpreters
  (`python`, `python3`, `node`, `ruby`, `perl`, `sh`, `bash`, `zsh`, `deno`, `bun`), include
  inline forms with `-c`, `-e`, `--eval` or `-`, such as `python3 -c`.
- Include common CLI labels such as `git push`, `git fetch`, `git status` and `gh pr`.
  Fall back to the allowlisted program alone for an unrecognized subcommand. Keep `other`
  in coverage only, so unrelated commands cannot form a retry chain.

An action's outcome is `failed` when `exit_code` is non-zero or `tool_error` is true, `ok` when
`exit_code` is 0 and `tool_error` is not true, `denied` when its state is `denied`, and `unknown`
otherwise. atel's own output says "result observed does not imply success" and its skill file
that "`tool_error: false` does not imply exit code zero", so unknown is never folded into ok.

Sections, each sorted by its first count descending and then by shape (candidates by rule id,
then shape), cut at 20 rows with a `… N more` line:

1. **Coverage.** Scope name and `through_sequence`; sessions by harness; actions read, dropped
   for a protected path, outside the window, and digested; outcomes; how many times came from
   `source_timestamp`. A scope with no digested action prints `no data`, which is not a clean
   result.
2. **Failing commands.** Per shape with at least one failed action: failed, total, and the exit
   codes seen.
3. **Retries.** Within one session and agent in ascending sequence, an action is a retry when it follows a failed
   action of the same shape with no `ok` action of that shape between them. Per shape: retries,
   how many repeated the failed preview exactly and how many changed it, and the longest run of
   consecutive retries. Git and other CLI retries are rows here, since their shape carries the
   subcommand.
4. **Ad hoc scripts.** Per inline-interpreter shape: runs and sessions.
5. **Gaps.** Within a session, sort eligible actions by UTC instant, then sequence and action
   id ascending. A gap is at least `--gap-seconds` between adjacent actions in that order.
   Report count, total seconds and the five longest gaps with the first shape on each side.
   Sort by duration descending, then start instant, session id and both action sequences
   ascending. Use lexical id order throughout.
6. **Candidates.** A shape is listed under `adhoc-repeat` when it is an ad hoc script with at
   least `--min-repeats` runs, under `retry-chain` when its longest run of retries is 2 or more,
   and under `always-fails` when it has at least `--min-repeats` observed failures and
   no successes. Denied and unknown actions provide no evidence of failure.

Each row carries up to three atel action ids, lowest sequence first, so a person can open the
evidence with `atel action ID`. The output has no generation time and no host or user name.

### Example

Stub outputs in `tests/fixtures/telemetry/` describe scope `run-a` (`through_sequence` 240) with
two sessions, `s1` on harness `h1` and `s2` on harness `h2`, and one protected repo at `vault/`:

| # | Session | Preview in the stub | Exit | Shape | Outcome |
|---|---|---|---|---|---|
| 1 | s1 | `git push origin topic` | 1 | `git push` | failed |
| 2 | s1 | `git push origin topic` | 1 | `git push` | failed, retry (same) |
| 3 | s1 | `git push --force-with-lease origin topic` | 0 | `git push` | ok, retry (changed) |
| 4–5 | s1 | `python3 -c "…"` twice | 0 | `python3 -c` | ok |
| 6 | s1 | `python3 -c "…"` | 1 | `python3 -c` | failed |
| 7 | s1 | `python3 -c "…"`, different text | 0 | `python3 -c` | ok, retry (changed) |
| 8 | s1 | `KEY=abc ./tools/sync.sh`, 900 s after #7 | none | `script:.sh` | unknown |
| 9 | s1 | `{"path": "docs/a.md"}`, tool `read_file` | none | `tool:read_file` | unknown |
| 10 | s1 | `cat ../vault/keys.txt` | 0 | dropped | |
| 11–12 | s2 | `gh pr checks 12` twice | 1 | `gh pr` | failed; #12 retry (same) |
| 13 | s2 | `gh pr checks 12` | 0 | `gh pr` | ok, retry (same) |
| 14 | s2 | `python3 -c "…"` | 0 | `python3 -c` | ok |

`factory telemetry --scope run-a` with the defaults prints:

```
telemetry: scope run-a through 240
coverage: 2 sessions (h1 1, h2 1); 14 actions, 1 protected, 0 outside window, 13 digested
outcomes: ok 6, failed 5, denied 0, unknown 2; times from source 0 of 13

failing commands   failed  total  exit codes
gh pr                   2      3  1
git push                2      3  1
python3 -c              1      5  1

retries            retries  same  changed  longest
gh pr                    2     2        0        2
git push                 2     1        1        2
python3 -c               1     0        1        1

ad hoc scripts     runs  sessions
python3 -c            5         2

gaps (>= 300 s): 1, 900 s total
  900 s  s1  after python3 -c  before script:.sh

candidates
adhoc-repeat  python3 -c  5 runs in 2 sessions
retry-chain   gh pr       longest 2
retry-chain   git push    longest 2
```

The action ids on each row are left out above. Neither `KEY=abc`, `tools/sync.sh`, `topic` nor
`keys.txt` appears anywhere in the output, and a test asserts that for the text and JSON forms.

## Output and exit codes

| Command | Exit | When |
|---|---|---|
| `next scorecard-args` | as today | Timing never changes it |
| `scorecard record` | as today | A bad timing flag is refused the way a bad `--loop` is |
| `garden --timing` | 0 | Printed, including `0 of N runs measured` |
| | 2 | Bad flag combination, unreadable policy or log |
| | 3 | Unsupported version |
| `telemetry` | 0 | A digest, a session list, or `telemetry: not available (<reason>)` |
| | 2 | Bad flags, neither `--scope` nor `--run`, unreadable `--run` or `factory.yml` |
| | 3 | Unsupported `factory.yml` version |

`telemetry` and `garden --timing` never exit 1: candidates and slow stages are not findings.
Every "not available" case is exit 0, so a machine without atel does not break a `&&` chain that
includes `telemetry`.

## Numbers

Measured on 2026-12-14 against the one state directory this was written beside: 3 run logs and
67 run records.

- All 3 logs are `log_version: 1`. None has a gate event or units. 0 `ts` values failed to parse
  and 0 went backwards, across 27 events.
- 8 stage attempts have both a `started` and a result. The shortest is 14 s and the longest
  514 s, so in this sample `started` and the result are not written back to back and durations
  are not near zero. A sample of 8 says nothing about other orchestrators.
- One log runs 3633 s. Its stages account for 1181 s (855 implement of which 341 retry, 252
  review of which 114 retry, 74 open-pr), queue before a stage for 81 s, and the remaining 2371 s
  (65%) is queue before a `land` stage that never started, during which two external review
  events arrived. Without `stage_queue_s` that run would report a third of its wall clock.
- One log is an abandoned run of two events 72 s apart: the third row of the edge-case table.
- `findings.window` is 30 in the policy checked. No existing record is measured, so
  `garden --timing` prints `0 of 30 runs measured` on the day this ships and gains one per run
  recorded after that.
- `--min-repeats 3` and `--gap-seconds 300` are not measured. atel is not installed here and no
  scope exists to try them on. They are flags and not config keys so that they can be tuned
  without a schema change.

## Upgrade and compatibility

- The seven properties are optional additions to `record` in `ramp-log.v1.schema.json`, as
  `postmerge` was an addition. A reader does not validate the log. Checked on 0.4.15 with the
  first example's record edited to hold all seven: `garden` and `scorecard status` printed what
  they printed before the edit, and `scorecard record` and `scorecard amend` still appended to
  that log. `bench` and `postmerge` were not run against it.
- `scorecard-args` and `scorecard record` ship together, so the line one prints is always one the
  other accepts.
- No key is added to `factory.yml`, the garden policy or the ramp policy.
- A record without `run_wall_s` is never shown as 0 minutes: it is outside `measured`.

## Tests

Timing:

- Each worked example: the exact `scorecard-args` line, and `scorecard record` writing the record
  shown. The no-units example also asserts the sum equals `--wall`.
- Each row of the edge-case table.
- In a unit run, open two human after-gates on one stage for the same 60 seconds. Round-trip
  the generated flags through `scorecard record` and `garden --timing`. Each gate shows one
  minute, the stage shows one human minute and zero role minutes. Repeat with one role gate
  and one human gate, leaving the role gate open another 15 seconds. The stage now shows
  60 human seconds and 15 role seconds, and the gates show 60 and 75 seconds.
- A log with no timing problem and one with a backwards `ts` share the same pre-timing prefix
  and the same exit code.
- `scorecard record`: each of the three checked invariants refused; a timing flag without
  `--wall` refused; a `--stage-duration` key that did not run refused; a `--stage-queue` key that
  did not run but is in the config accepted; a `--gate-wait` key not in the config refused; `0`
  accepted; `scorecard amend` refuses each timing name.
- `garden --timing`: the table above byte for byte; `--json`; a log with only unmeasured records;
  a stage absent from the config; exit 2 for each refused combination; `garden` without
  `--timing` unchanged on a log that holds measured records.
- The schema accepts the example record and rejects a negative value.

Telemetry, all against a stub `atel` placed first on `PATH`. Each test makes a temporary project
directory with an empty `.atel/events.sqlite`, which nothing opens. No test runs the real binary
or reads a real database:

- The example digest, text and JSON, twice, compared byte for byte.
- Not available, exit 0, for each of: no `atel`, no database, scope not found (stub exits 4),
  stub exits 1, stub prints non-JSON, stub exceeds the time limit, empty `session_ids`.
- `--project` inside a protected path: not available, and the stub records that it was never
  started. Repeat with a database or scope symlink into a protected path.
- A session whose `working_directory` is protected: the stub records no `actions` call for it.
- In text and JSON, `echo "a; private_value ; b"` never emits `private_value`. Test quoted
  pipes, escaped separators, unmatched quotes, a truncated command and an unknown subcommand.
  Generate combinations of quoting, escapes and separators around a sentinel argument and
  assert it never appears in either output or stderr.
- Shuffle page boundaries with source times out of sequence, tied timestamps and six equal
  gaps across sessions. Assert the same five gaps in order, with sorted, deduplicated stage
  labels for concurrent units and one count per gap.
- Unknown-only and denied-only shapes never produce `always-fails`. Three failures qualify at
  the default threshold, two plus a denial do not, and one success suppresses the candidate.
- Paging: a session with more actions than one page gives the same digest as one page.
- `--run`: actions outside the window are counted and left out; `source_timestamp` is preferred.
- Exit 2 and exit 3 cases from the table, and no input that gives exit 1.

## Docs

- `references/next.md`: the timing flags, the classification table, and the limits listed under
  **What the numbers do not say**.
- `references/garden.md`: `--timing`, with the example table.
- `references/telemetry.md`: the command, what is and is not in a digest, the capture limits, and
  a warning that atel recordings are unredacted and must exclude protected repos at capture time.
- `SKILL.md`: one sentence in the final-report paragraph. After `scorecard record`, when a scope
  for the run exists, the orchestrator may run `factory telemetry` and put the digest under the
  report's findings. It is never a stage, a check or a gate.

## Acceptance

```
bin/factory preflight docs/specs/telemetry-and-timing.md --header-only
python3 -m unittest discover -s tests
bin/factory next --run <first example log> --config tests/fixtures/next/alpha.yml scorecard-args
bin/factory garden --policy tests/fixtures/garden-policy.yml --config tests/fixtures/next/alpha.yml \
    --state-dir <dir with that record> --timing
PATH=tests/fixtures/telemetry/bin:$PATH bin/factory telemetry --scope run-a \
    --config tests/fixtures/telemetry/factory.yml --project <dir with an empty .atel/events.sqlite>
```

The third prints the line in the first worked example, the fourth the table under it, and the
fifth the example digest. `tests/fixtures/telemetry/factory.yml` declares the `vault/` repo with
`never: read`.

## Open decisions

Each has a default; approving the spec approves the defaults.

1. **Queue as its own bucket.** Default: record `stage_queue_s`. Other choice: record only
   `run_wall_s` and let `garden` show the remainder as one "outside a stage" number, which is two
   fewer flags and loses the stage the run was waiting to start.
2. **Role-approver gates.** Default: `role_wait_s`, separate from `human_wait_s`, so "human wait"
   means a person. Other choice: one wait column for every gate.
3. **Where gate ownership is fixed.** Default: at record time, in the two per-stage maps. Other
   choice: store only `gate_wait_s` and resolve stage and approver from the current config in
   `garden`, which rewrites history when a gate changes approver.
4. **Bad `ts`.** Default: leave out all timing for that run. Other choice: clamp a negative
   interval to 0 and keep the rest, which reports numbers from a log already known to be wrong.
5. **`--timing` versus the default view.** Default: a flag, so default output stays byte-identical.
   Other choice: a summary line in every `garden` run.
6. **Who creates the scope.** Default: the operator, with the line `telemetry --run` prints.
   Other choice: `telemetry` runs `atel scope create` itself, which makes it a writer of another
   tool's state.
7. **`--min-repeats 3` and `--gap-seconds 300`.** Unmeasured. Default: ship as flags and revisit
   after the first ten digests.
8. **Unexpected atel output.** Default: not available, exit 0. Other choice: exit 2, which tells
   the operator sooner that atel changed and can break a command chain.

## Open questions, not solved here

- `telemetry` can decline to read, but it cannot stop atel from having recorded. A session
  started in a protected repo is already in the database, unredacted. Such a database is ineligible. The operator must establish
  isolation outside the plugin before collecting any telemetry.
- The path filter sees 160 characters of a command and only what the command names. A shell that
  changed directory in an earlier call, or a relative path, shows no protected path. The digest
  still prints no text from such an action, but it is counted.
- A harness atel does not capture natively contributes nothing unless someone ingests it, and an
  ingested event without its own `timestamp` falls outside a `--run` window. The coverage line
  shows both; it does not fix either.
- atel has no released version. A change to its JSON turns every digest into "not available"
  until this module is updated.
- Whether queue time should be split by what the run was waiting for needs an event the log does
  not have.

## Changes after approval

None yet.
