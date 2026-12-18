# Next

`bin/factory next` keeps a run's state in a log and prints the one step the transition rules allow.
The orchestrator records each stage result, gate answer and rescope with `record`, then does what
`factory next` prints, so attempts and strikes are counted by the tool, not by hand. State is
rebuilt from the log on every call and never stored anywhere else. Only `start` and `record`
write, and only to the log, one line per call.

```sh
factory next --run FILE [--config PATH] [--json [--since SEQ]]
factory next --run FILE [--config PATH] --unit ID [--json]
factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms A,B]
factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
    | --gate ID=raised|approved|rejected|overridden | --rescope STAGE | --fact NAME=true|false ...
    | --units FILE | --units --from-plan FILE | --units --expand UNIT --add GLOB ... --reason TEXT
    | --external TOPIC [--key KEY] [--status ok|passed|failed|info] [--data JSON])
factory next --run FILE [--config PATH] scorecard-args [--aborted]
```

`--run` and `--config` come before the subcommand. `--config` is the pinned copy from Start step 5
of `SKILL.md`. `record` takes one event form per call. Keep the log at
`<state dir>/runs/<run id>.jsonl`, beside the scorecard's log; `start` does not create the
directory.

## The run log

One JSON object per line, each checked against the schema of the run's `log_version` before it is
appended and again when the log is read: `schema/run-log.v2.schema.json` for a run `start` writes
now, `schema/run-log.v1.schema.json` for a run started before 0.4.15, which replays as it did. Every event has `seq` (1..N in order), `ts` (UTC, seconds)
and `event`.

| `event` | Other keys | Written by |
|---|---|---|
| `start` | `log_version: 2`, `project`, `ask`, `facts` (the `--fact` pairs given), `platforms`, `factory_sha256`, `factory_version` | `start`, always line 1 |
| `stage` | `stage`, `result`; with units `unit`, and on a failure `verdict`, `reason`, `evidence`, `scope` | `record --stage ID [--unit ID] --result R` |
| `gate` | `gate`, `outcome`, `unit` (optional) | `record --gate ID=OUTCOME [--unit ID]` |
| `rescope` | `stage`, `unit` (optional) | `record --rescope STAGE [--unit ID]` |
| `units` | `units`: `{id, stage, needs, scope}` each; or `expand`: `{unit, add, reason}` | `record --units FILE`, `record --units --expand UNIT ...` (see Units) |
| `fact` | `facts` | `record --fact ...` |
| `external` | `topic`, `key` (optional), `status`, `payload` | `record --external TOPIC [--key KEY] [--status S] [--data JSON]` |

**The pin.** `start` stores the SHA-256 of the config's bytes, and every later call compares the
file it is given. A difference exits 2 with `factory: <config> is not the file this run started
with (<12 hex> then, <12 hex> now); pass the pinned copy`. A different `factory_version` only warns.

**`start` twice.** With the same ask, facts, platforms and hash, `start` prints `already started`
and writes nothing, so a re-entry is safe. With different inputs it exits 2.

**Reading** replays every event through the rules below. A line that is not a JSON object, a `seq`
out of order, a first event that is not `start`, an id the config lacks, or an event `record` would
have refused exits 2 as `<file>:<line>: <reason>`.

## Transition rules

- **Plan.** The stages `factory plan` would print for the logged ask and platforms, with the facts
  of line 1 overlaid by each `fact` event in order. `start`, when the config has that stage, counts
  as passed at line 1.
- **Target.** A stage's target is its `on_fail` stage when that stage is in the plan, else itself.
  Strikes count against the target: stages that return to one stage share its count, as in "fails
  the same task".
- **Per target.** `fails` (failed results of every stage with that target since its last rescope)
  and `rescopes` used.
- **Per gate.** `cleared`, and for an `on-finding` gate `raised`.

With `m` = `limits.two_strikes.attempts`, `r` = `limits.two_strikes.rescopes`, and `X` the first
stage in the plan that has not passed, `factory next` prints the first action that applies:

| # | Condition | Action |
|---|---|---|
| 1 | a target in the plan has `fails = m` and `rescopes = r` | `stop`, reason `strikes-exhausted` |
| 2 | a `before` gate was rejected | `stop`, reason `gate-rejected` |
| 3 | a target in the plan has `fails = m` and `rescopes < r` | `rescope`, with `r - rescopes` left |
| 4 | a raised `on-finding` gate has no answer; else a passed stage before `X` has an uncleared `after` gate; else `X` has an uncleared `before` gate (only gates whose `when` holds) | `wait` |
| 5 | `X` is running, or ready | `run`, `state=running` or `state=ready`; `loop` instead when `X` was sent back from a later stage and has not started since |
| 6 | no `X` | `done` |

`attempt` is `fails + 1` of the named stage's target (on a `loop` line, of `to`). On a `rescope` or
`stop` line `stage` is the target and `from` is the stage whose failed result reached `m`. With no
`X`, every passed stage counts as before it, so an uncleared `after` gate on the last stage still
prints `wait`.

What `record` accepts, and what each event does:

| Event | Accepted when | Effect |
|---|---|---|
| `--stage S --result started` | the action is `run S` with `state=ready`, or `loop` to `S` | `S` is running |
| `--stage S --result passed` | `S` is running and no gate is waiting | `S` has passed |
| `--stage S --result failed` | `S` is running and no gate is waiting | `fails` of `S`'s target `+= 1`; work is sent back |
| `--rescope T` | the action is `rescope T` | `T.rescopes += 1`, `T.fails = 0` |
| `--gate G=raised` | `G` is `on-finding`, its `when` holds, its stage is running | `G` waits |
| `--gate G=approved`, `G=overridden` | the action is `wait G` | `G` is cleared |
| `--gate G=rejected` | the action is `wait G` | `before`: rule 2. `after`, `on-finding`: work is sent back, and `fails` does not change |
| `--fact ...` | no stage is running, the action is not `stop` or `done`, and no stage with a failed result would get another target | the plan is recomputed |
| `--external TOPIC ...` | the run is open (not `stop` or `done`) | recorded on the run's timeline; stage, gate and strike state do not change |

**Sent back.** From stage `S` with target `T`, every planned stage from `T` to `S` becomes not
passed and not running, and its gates lose `cleared`, so a gate is asked again when its stage runs
again. When `T` is not `S`, `T` is marked sent back from `S`.

Anything else is refused: `record` prints `refused: <event>: <reason>; next: <the current
action>`, appends nothing and exits 1. After `stop` and after `done` no event is accepted; another
try needs a new log. A stage a skip rule removed, or that no trigger included, is never `X`, and a
`started` for it is refused.

A gate answer is recorded on the caller's word. Run the sender check in `SKILL.md` (Human gates)
before recording one as the user's.

## Units

When one stage's work splits into pieces (slices, or one task per platform), declare the pieces as
units so each records its own result and a failure goes back only to the piece it names. A run with
no `units` event works as above.

```json
[
  {"id": "implement-s0", "stage": "implement", "needs": [], "scope": ["src/shared/**"]},
  {"id": "implement-s1", "stage": "implement", "needs": ["implement-s0"], "scope": ["src/alpha/**"]},
  {"id": "implement-s2", "stage": "implement", "needs": ["implement-s0"], "scope": ["src/beta/**"]}
]
```

- `id` matches `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`, is unique in the run and is not a stage id.
- `stage` is a stage in the run's plan; `needs` are units of the same or an earlier stage.
- `scope` lists the paths the unit owns, as globs in the dialect of `derive.md` ("Path globs"). It
  only routes failures. A unit with no `scope` owns every path.
- A stage with no declared units is one unit whose id is the stage id.
- A declared unit that names no unit of an earlier stage, and every undeclared stage's unit, needs
  every unit of the nearest earlier stage in the plan.
- A unit whose stage has another target stage (its `on_fail` stage in the plan) must have a unit of
  that target among its needs, directly or through other units, so its failure has somewhere to go.

`record --units FILE` declares them: once per stage, while the run is open and before any unit of
the stage has a result. `record --units --from-plan FILE` reads a `factory plan --board-file` file
and declares one unit per entry of every step with more than one entry, keyed and linked as the
plan has them; when no step has more than one, it says so and writes nothing. A file holds at most
64 units, a unit at most 16 needs and 16 globs. A duplicate id, a stage id as a unit id, a stage
outside the plan, a need that names no unit or a later stage's unit, a cycle, a unit with no unit of
its target behind it, or a glob that matches no path exits 2 and writes nothing. Every check runs on
the graph as it stands after the file, so a second file cannot replace a unit an earlier one needs.

**Declare before the first start.** For a stage meant to run as units, record every start with its
unit id (`--stage implement --unit implement-s0 --result started`), never bare. Before the units are
declared that start is refused and writes nothing (exit 1, the run declares no units; exit 2, an
unknown unit, once another stage has units), so a missed `record --units` costs one retry, not a new
run. A bare `--stage S` start gets no such check, and neither does `--unit S` with the stage id
once another stage has units: each starts the stage's one implicit unit, after which the stage can
no longer be declared.

**Widening a running unit.** When a running unit's work turns out to need paths outside its `scope`,
add them instead of starting a new run:

```sh
factory next --run FILE record --units --expand implement-s2 \
    --add "src/gamma/**" --reason "the fix needs the shared gamma module"
```

The log gains one `units` line with `expand: {unit, add, reason}`, and from that line on the unit's
`scope` is its declared globs plus the added ones. Nothing else changes: its attempts, strikes,
needs, gates and timing, every other unit, and every result already recorded, including a failure
already routed. The only effect is on later routing: a failure that names a gained path goes to this
unit (`routed=scope`) where it would have gone to every candidate, so fewer units rework it. The
`reason` on the line is what a reviewer checks that against.

It is refused with exit 1, writing nothing, on a run with no units, on a `log_version: 1` run, and
for a unit that is not running: ready, held, waiting on a gate or a rescope, stopped, or passed (a
passed result stands for the scope it had). It exits 2, writing nothing, for an unknown unit; an
undeclared stage's unit or a unit with no `scope`, which already own every path; a glob already in
the scope, given twice, that matches no path, or whose first segment has a wildcard (`**`,
`**/*.py`, `*.md`), since such a glob reaches across the repository; more than 16 globs in all; and a `--reason` that is not one line of at most 500 characters. A factory
without `--expand` exits 2 on a log that holds an expand line, so update every reader first.

**Results.** Once units are declared, every `--stage S` event names one with `--unit ID` (an
undeclared stage's unit is the stage id). A failed result says why:

```sh
factory next --run FILE record --stage verify --unit verify --result failed \
    --verdict tests-failed --reason "report totals differ" \
    --evidence out/verify.log --scope src/beta/report.py
```

`--verdict` is one word (`^[a-z][a-z0-9-]{0,39}$`) the tool gives no meaning; `--reason` one line of
at most 500 characters; `--evidence` a path or `sha256:<64 hex>` of at most 256 characters, which the
tool never opens; `--scope` up to 50 relative paths the failure names, optional. A failed `--unit`
result needs the first three, and a log line that lacks one does not replay.

**Routing.** For a failed unit `U` of stage `S` with target stage `T`: when `T` is `S` the target is
`U`; otherwise the candidates are the units of `T` behind `U`. With `--scope`, the targets are the
candidates whose `scope` matches one of the paths (`routed=scope`); with no `--scope`, or no match,
every candidate (`routed=all`). Each target's `fails` goes up by one and keeps the failure. Each
target and every unit behind it becomes not passed and not running, and their stages' gates lose
`cleared`. A raised gate keeps waiting while a unit of its stage outside the set still runs. Every other unit
keeps its state, running ones included. A sent-back unit that was
running has its later result refused until it starts again. Strikes count per unit, so
`record --rescope T --unit X` is accepted when `X`'s action is `rescope`.

**Gates** stay on stages. A `before` gate holds its stage's units. An `after` gate is asked once
every unit of its stage has passed, and until it clears it holds every unit behind that stage. A
raised `on-finding` gate holds its stage's units that have not passed. Rejecting a `before` gate
stops the run; `--unit` with any answer to one is refused with exit 1. Rejecting an `after` or `on-finding` gate sends back
what a failure of every unit of the stage with no `--scope` would, or with `--unit U` what a failure
of `U` would, and changes no `fails`.

**Facts** are refused while any unit runs, and when the new plan would leave a declared unit with a
need that names no unit or with no unit of its target behind it.

`factory next --unit U` prints the first action that applies to `U`:

```text
next: stop stage=<id> unit=<id> from=<unit> reason=strikes-exhausted
next: stop gate=<id> stage=<id> reason=gate-rejected
next: rescope stage=<id> unit=<id> from=<unit> left=<k> of=<r>
next: wait gate=<id> stage=<id> unit=<id> at=before|after|on-finding approver=human|<role>
next: hold stage=<id> unit=<id> needs=<unit,...>
next: run stage=<id> unit=<id> attempt=<n> of=<m> state=ready|running
next: loop from=<unit> to=<unit> attempt=<n> of=<m> verdict=<word> evidence=<ref> routed=scope|all
next: done unit=<id>
```

`factory next` without `--unit` prints a `stop` line after a rejected `before` gate (the first unit
out of strikes, else the gate's), `done` when every unit has passed and no gate waits, the first
stopped unit's `stop` line when nothing is ready or running and no gate waits, and otherwise:

```text
next: units ready=<unit,...> running=<unit,...> held=<n> gates=<gate,...> stopped=<unit,...>
```

An empty list prints `-`; `held` counts the units neither ready, running nor passed. It exits 1
when `stopped` is not empty or a human gate is in `gates`. `--json` prints the same fields, and on
`loop`, `rescope` and `stop` adds `failure`: `unit`, `verdict`, `reason`, `evidence`, `scope`.

A watcher sees the `units` summary on `factory.run.event`, which carries the run-level action
after each logged event. `factory.action.ready` does not fire for a `units` summary, so a waiter
that needs one unit's step reads `next --unit ID` itself. Subscribing to a single unit belongs to
a change to `docs/specs/factory-events.md`.

A trace on the default file, ask `plan-or-spec` with `behavior_change=true`, after `spec` passed and
`spec-approval` cleared, with the three units above (`verify` is undeclared and has
`on_fail: implement`):

```text
record --units units.json                      recorded seq 5
next                 next: units ready=implement-s0 running=- held=6 gates=- stopped=-
(s0, s1 and s2 start and pass, then verify starts)
record --stage verify --unit verify --result failed --verdict tests-failed ... --scope src/beta/report.py
                     recorded seq 13
next --unit implement-s2
                     next: loop from=verify to=implement-s2 attempt=2 of=2 verdict=tests-failed evidence=out/verify.log routed=scope
next --unit implement-s1
                     next: done unit=implement-s1
next --unit verify   next: hold stage=verify unit=verify needs=implement-s2
```

Exit codes add: 1 for a `units` line with a stopped unit or human gate, a refused unit event, and
`--units` or `--unit` on a `log_version: 1` run; 2 for a units file or an `--expand` that fails a
check, an unknown unit, and `next --unit` on a run with no units.

## Output and exit codes

`factory next` prints one line. `--json` prints the same fields as one object, `action` first; `of`
is keyed `attempts` on `run` and `loop`, `rescopes` on `rescope`. With `--json --since SEQ`,
`factory next` replays the log in one pass and prints `{"tip": N, "entries": [{"seq", "event",
"next"}, ...]}` for every `seq > SEQ`. Unlike plain `factory next` (which exits 1 on a human wait
or `stop`), `--json --since SEQ` always exits 0 on a valid replay (used by `mcp/events.py` for
cursor catch-up). External event `topic` and `key` match `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`
and `--data` is capped at 64 KiB.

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
| 1 | `wait` on a `human` gate, `stop` | the event is refused | the run is open and `--aborted` was not passed; or no stage ever started |
| 2 | usage; a log or config that cannot be read; a config that does not validate; a changed config; a log that does not replay | the same; an unknown stage, gate, ask, fact or platform; `start` over a different run | the same; `--aborted` on a finished run |
| 3 | a `version` the tool does not support, a version 1 config, or a `log_version` other than 1 or 2 | the same | the same |

A version 1 file has no `on_fail`, so its loops cannot be followed; the exit 3 message names
`factory migrate`.

## Feeding the scorecard

`scorecard-args` prints one line of flags for `factory scorecard record`, in this order, a repeated
flag in config order. Every token is a config id, a fixed word or a whole number, so the line needs
no quoting.

| Flag | From the log |
|---|---|
| `--status` | `completed` at `done`; `failed` at `stop`; `aborted` for an open run, only with `--aborted` |
| `--stages` | `start` when the config has it, then each stage with a `started` event, in the order of its first one |
| `--skipped` | the plan's skipped stages that never started; omitted when there are none |
| `--gate G=o1,o2` | one flag per gate, its `approved`, `rejected` and `overridden` outcomes in log order |
| `--loop S=N` | keyed by the failing stage: failed results of `S`, less the one that ended the run in `stop`; omitted at 0 |
| `--strike T=N` | keyed by the target: times `T.fails` reached `m`; omitted at 0 |

On a run with units, a stage's `--loop` is the largest count of failed results among its units, and
`--strike` the largest strike count among the target's units; the unit that ended the run gives one
less. Keys stay stage ids.

### Timing flags

After those flags come seven timing flags, derived only from the log's `ts` values. The clock is
never read, so an `--aborted` run gives the same numbers on every call. In order: `--wall N`,
`--stage-duration S=N`, `--stage-retry S=N`, `--stage-queue S=N`, `--gate-wait G=N`,
`--human-wait S=N`, `--role-wait S=N`. Within one flag, keys come in the order each first received
time. Values are whole seconds.

`--wall` is the last event's time less the first's. Each interval between two events goes to one
bucket, chosen by the step `next` gives after the earlier event:

| Step after the earlier event | The interval counts toward |
|---|---|
| `run`, `state: running` | `--stage-duration`, and `--stage-retry` when the attempt is a retry |
| `run`, `state: ready` | `--stage-queue` for that stage |
| `loop` | `--stage-queue` for its `to` stage |
| `rescope` | `--stage-queue` for its stage |
| `wait` | `--gate-wait` for the gate, and `--human-wait` for its stage when the approver is `human`, otherwise `--role-wait` |
| `units` | see below |
| `stop`, `done` | nothing |

An attempt is a retry when its `started` event is not the first for that stage (and unit). The
step's `attempt` field is not used.

In a run with units, each interval goes once to every stage with a running id (a retry if any of
those ids is on a retry), to queue for every stage with a ready id and none running, and to every
open gate. Open gates are grouped by stage; a stage gets the interval as human wait if any of its
open gates needs a human, otherwise as role wait. A stage's duration is the union of its units'
attempts, not their sum, so per-stage totals can exceed `--wall`.

`--stage-duration` has a key for every stage with a `started` event, `0` included. The other flags
leave out a key whose value is 0. Without units, duration, queue and gate wait sum to `--wall`.
`scorecard record` takes `--wall` once. It checks every key, then stores the other maps without
their zero keys and leaves off a map left empty, so a hand-written `--stage-queue S=0` adds no
row to `garden --timing`.

When a `ts` does not parse, or is earlier than the line before it, no timing flag is printed. One
warning goes to stderr, for example
`factory: warning: run.jsonl:9: ts is earlier than line 8; timing left out`, and the exit code is
what it would have been.

What the numbers do not say:

- `ts` is when the event was written. An orchestrator that records `started` late moves seconds
  from the stage to its queue.
- Queue means nothing was running and no gate was open. It does not say who was being waited for;
  time a person spends outside a gate lands in queue.
- An aborted run stops at its last event. A gate left unanswered, or a stage left running, is
  counted only up to there.
- Times are whole seconds, so one interval can be off by under a second. The buckets still sum
  exactly, because they split the same differences.
- `--wall` starts at the `start` line, so the time between a request arriving and `next start` is
  in no flag. To report it, record `external` lines on the topics `request.received`,
  `orchestrator.dispatched`, `run.blocked` and `run.unblocked` (the last two with one `--key` per
  question) with the real time in the payload, `--data '{"at":"<ISO 8601>"}'`, and read them with
  `garden --timing --run-logs DIR --pre-start`. The record does not change.

The caller still passes `--task`, `--config`, `--role-model`, `--review-finding`, `--wake`,
`--spec-changed`, `--findings`, `--worst`, `--overridden`, `--stamp-file` and `--note`, and does not
add `--stage-lines`:

```sh
bin/factory scorecard record --task <run id> --config <pinned copy> \
  $(bin/factory next --run <log> --config <pinned copy> scorecard-args) --role-model ...
```

## A worked trace

On `references/factory.default.yml` (`attempts: 2`, `rescopes: 1`); `N` is
`factory next --run R --config C`.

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

`verify` and `review` both return to `implement`, so their four failures share one count: two
before the rescope, two after.
