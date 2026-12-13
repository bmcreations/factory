# Spec: `factory next --unit`

## GOAL

A run that fans out over platforms or slices records each piece on its own. The orchestrator
declares the pieces as units, each with the units it waits for; `factory next --unit ID` answers
for one of them; and a failed unit comes back as five fields (unit, verdict, reason, evidence,
scope) that send back only the work the failure reaches. A unit that passed and is not downstream
of that work stays passed.

## DONE MEANS

- `factory next record --units FILE` appends one `units` event that declares units as
  `{id, stage, needs, scope}`. A file with a duplicate id, an id equal to a stage id, a stage that
  is not in the plan, a need that names no unit, a need on a later stage, a cycle, or a unit that
  needs no unit of the stage its failure goes back to exits 2 and writes nothing.
- `factory next record --stage S --unit U --result started|passed|failed` moves one unit. With
  `--unit`, a failed result requires `--verdict`, `--reason` and `--evidence`, and takes
  `--scope PATH ...`.
- `factory next --unit U` prints that unit's action. For a unit that was sent back, the text line
  carries the failing unit, the verdict and the evidence reference, and `--json` carries all five
  fields under `failure`.
- A failed unit sends back its target units and every unit that needs one of them, and nothing
  else. A test declares three units in one stage, fails the stage after it on a path only one of
  them owns, and shows the other two still passed.
- Attempts and rescopes count per target unit. With the default file's `two_strikes`
  (`attempts: 2`, `rescopes: 1`) each unit gets four failed results before `stop`.
- `factory next` without `--unit`, on a run that has a `units` event, prints one `units` line.
  On a run with no `units` event it prints what 0.4.12 prints: the existing replay fixtures pass
  unchanged.
- `scorecard-args` folds unit counts into stage keys, so `scorecard record` accepts its output
  without a new flag.
- `start` writes `log_version: 2`. A `log_version: 1` log still replays, and refuses `--units` and
  `--unit`.
- `references/next.md`, `SKILL.md` and `docs/cli.md` describe the commands, and each new exit path
  has a test.

## NEVER

- No scheduler. `next` answers; it starts no worker, creates no worktree and merges no branch.
- No evidence contents in the log. `--evidence` is a reference of at most 256 characters, and the
  tool never opens it.
- No unit that is outside the sent-back set loses `passed` or `running`.
- No unit id as a `--loop`, `--strike` or `--wake` key: `scorecard record` exits 2 on a key that
  is not a stage.
- No new key in `factory.yml`. Units belong to one run and live in its log, so the pinned config
  and its hash do not move.
- No new MCP event name in this change, and `mcp/events.py` stays on the standard library and
  never writes the log.
- No company, repository, platform or model name in a fixture or example: `alpha`, `beta` and
  invented stages only.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| Stage state, target, `fails`, `rescopes` | `RunState` in `lib/factory/next_cmd.py` | the same rules, keyed by unit |
| Sent back: every planned stage from `T` to `S` | `RunState.send_back` | the set comes from the unit graph instead of the stage range |
| A `per_platform` stage recorded as one result | open decision 5 of `docs/specs/factory-next.md` | superseded: one result per unit |
| Task keys `<stage>-<platform>` and their `needs` | `build_plan`, `plan --board-file` | reused as unit ids and edges |
| `external` events and `factory.barrier.ready` | `docs/specs/factory-events.md` | unchanged; a barrier wakes a waiter, a unit is run state |
| `--loop S=N`, `--strike T=N` | `RunState.scorecard_args` | unit counts folded into the same keys |
| Slices, each with owned paths | `SKILL.md`, "Slices when the work splits" | each slice is declared as a unit, its owned paths as `scope` |

Today a stage has one result. `docs/specs/factory-next.md` chose that on purpose ("a
`per_platform` stage is recorded passed when every platform's task passed, failed when any
failed"), and the cost shows when one of several pieces fails: `send_back` un-passes every stage
from the target to the failing stage, so the pieces that were green run again. The parallel pieces
themselves are visible only as `external` events, which by design change no stage or strike state.

## Build order and version

One change, in this order: the version 2 log schema, unit state in `RunState`, the `record` forms,
`next --unit` and the run-level `units` line, the `scorecard-args` fold, docs. It ships as one
patch release with the version bump `AGENTS.md` describes. The three other proposals opened with
this one do not touch `next_cmd.py` or the run-log schema, so the order among them is free.

## Owned paths

- `schema/run-log.v2.schema.json` (new)
- `lib/factory/next_cmd.py`, and the `next` parser in `lib/factory/cli.py`
- `tests/` for the new cases, and the existing replay fixtures untouched
- `skills/factory/references/next.md`, `skills/factory/SKILL.md`, `docs/cli.md`
- `docs/specs/factory-next.md`: one line under "Changes after approval" that points here from open
  decision 5
- `.claude-plugin/plugin.json` and the README Status line

## Units

A unit is one piece of one stage's work:

```json
[
  {"id": "implement-s0", "stage": "implement", "needs": [], "scope": ["src/shared/**"]},
  {"id": "implement-s1", "stage": "implement", "needs": ["implement-s0"], "scope": ["src/alpha/**"]},
  {"id": "implement-s2", "stage": "implement", "needs": ["implement-s0"], "scope": ["src/beta/**"]}
]
```

- `id` matches `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`, the pattern `external` keys already use. It
  is unique in the run and is not a stage id.
- `stage` is a stage in the run's plan.
- `needs` lists units of the same stage or of an earlier stage in the plan.
- `scope` lists globs in the dialect of `references/derive.md` ("Path globs"): the paths the unit
  owns. It is used for one thing, routing a failure. A unit with no `scope` owns every path.

A stage with no declared units has one unit whose id is the stage id. Its lines print without
`unit=`, which is how a run with no `units` event prints what it prints today.

Two rules keep the stage order when a declaration says nothing else. A declared unit that names no
unit of an earlier stage needs every unit of the nearest earlier stage in the plan. An undeclared
stage's unit needs the same.

A third rule keeps a failure routable. Take a unit of stage `S` whose target stage `T` is another
stage (`S`'s `on_fail` stage when it is in the plan, the rule under "A failed unit"). At least one
unit of `T` has to be among its needs, directly or through other units, once the two rules above
have filled the needs in. A `verify` unit declared with `needs: ["spec"]`, where `verify` has
`on_fail: implement`, names a unit of an earlier stage, so it gets no edge to `implement` from the
first rule and has no `implement` unit behind it. Its failure would have no unit to go back to and
would count no strike, so the file is refused.

Every check runs on the graph as it would stand after the event: the units declared so far, the
file's units, and the one unit of each stage still undeclared. A file that declares `implement`'s
units after an earlier file named the unit `implement` as a need is therefore refused, for a need
that names no unit.

A `fact` event can move `T` by changing the plan. `record --fact` is refused, with exit 1 and
nothing written, when the new plan would leave a declared unit without a unit of its target stage
among its needs. A fact is refused today only when it would move the target of a stage that has
already failed; this is a second case of the same refusal.

`record --units FILE` is accepted while the run is open, once per stage, and before any unit of a
stage it names has a result. `record --units --from-plan FILE` reads a `plan --board-file` file
instead and declares one unit per entry of every stage that has more than one entry, with the
entry's key as the id and its `needs` as the edges.

A file holds at most 64 units; a unit, at most 16 needs and 16 globs.

## State and actions

Per unit: `passed`, `running`, and for a target unit `fails`, `rescopes` and the last failure
routed to it. A unit is ready when every unit it needs has passed and no gate holds its stage.

Gates stay on stages:

- A `before` gate holds every unit of its stage.
- An `after` gate is asked when every unit of its stage has passed. Until it clears, it holds every
  unit that needs a unit of that stage. A stage with an `after` gate is therefore a barrier: no
  unit behind it starts while one of the stage's units is still open.
- An `on-finding` gate can be raised while any unit of its stage runs.
- `record --gate G=rejected` on a `before` gate stops the run, as today, and sends nothing back:
  no unit of the gate's stage has started, so there is no work to return. From then on `next` and
  every `next --unit U` print `stop gate=<id> stage=<id> reason=gate-rejected`. A unit that has
  used up its strikes is the one exception: its own `stop` line comes first, for `--unit U` and at
  run level, in the order below. Every later `record` is refused, the result of a unit that is
  still running included. `--unit` with a `before` gate is refused with exit 1 and nothing written.
- `record --gate G=rejected` on an `after` or `on-finding` gate sends the work back the way a
  failed result of every unit of the gate's stage would with no `--scope`: to the units of the
  stage's `on_fail` target that they need, and every unit behind those. That is what a rejection
  does to the stages from the target to the gate's stage today. With `--unit U` it sends back as
  a failure of `U` would. Neither changes `fails`.

`factory next --unit U` prints the first action that applies, in the order of the existing six,
with one new action, `hold`, for a unit whose needs have not passed:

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

`factory next` without `--unit`, on a run with a `units` event, prints a `stop` line when a
`before` gate was rejected. It is the `stop` line of a unit that has used up its strikes when
there is one, the first in declaration order, and `stop ... gate-rejected` otherwise: the order
`next` has today. With no rejected `before` gate it prints `done` when every unit has passed and
every gate is clear, and otherwise:

```text
next: units ready=<unit,...> running=<unit,...> held=<n> gates=<gate,...> stopped=<unit,...>
```

An empty list prints `-`. `gates` lists the gates waiting for an answer. When nothing is ready or
running, no gate waits and a unit has stopped, the run is at `stop` and the line is that unit's
`stop` line.

`--json` prints the same fields as one object. On `loop`, `rescope` and `stop` it adds the last
failure routed to the unit:

```json
{"action": "loop", "from": "verify", "to": "implement-s2", "attempt": 2, "attempts": 2,
 "routed": "scope",
 "failure": {"unit": "verify", "verdict": "tests-failed", "reason": "report totals differ",
             "evidence": "out/verify.log", "scope": ["src/beta/report.py"]}}
```

## A failed unit

```sh
factory next --run FILE record --stage verify --unit verify --result failed \
    --verdict tests-failed --reason "report totals differ" \
    --evidence out/verify.log --scope src/beta/report.py
```

- `--verdict` is one word matching `^[a-z][a-z0-9-]{0,39}$`. The tool gives it no meaning; it is
  what the worker or reviewer concluded, such as `tests-failed`, `changes-requested` or
  `scope-exceeded`.
- `--reason` is one line of at most 500 characters.
- `--evidence` is a path or `sha256:<64 hex>`, at most 256 characters.
- `--scope` is up to 50 relative paths the failure names. It is optional.

Routing, for a failed unit `U` of stage `S` whose target stage is `T` (the existing rule: `S`'s
`on_fail` stage when it is in the plan, else `S`):

1. When `T` is `S`, the target unit is `U`.
2. Otherwise the candidates are the units of `T` that `U` needs, directly or through other units.
   The third rule under "Units" leaves at least one.
3. With `--scope`, the target units are the candidates whose `scope` matches at least one of the
   paths (`routed=scope`). With no `--scope`, or when no candidate matches, every candidate is a
   target (`routed=all`).
4. `fails` of each target unit goes up by one, and the failure is stored on it.
5. Sent back: each target unit, and every unit that needs one of them directly or through other
   units, becomes not passed and not running. A stage with a unit in that set loses `cleared` on
   its gates. Every other unit keeps its state, running ones included.

A unit in the set that was running is no longer running, because its result would describe work
that is about to change; a later result for it is refused until it starts again.

`record --rescope T --unit X` is accepted when `X`'s action is `rescope`, and does to `X` what
`--rescope T` does to a stage today.

## Worked trace

The default file, the three units above, `verify` and `review` undeclared. `verify` and `review`
have `on_fail: implement`.

```text
record --units units.json                      recorded seq 5
next                 next: units ready=implement-s0 running=- held=4 gates=- stopped=-
(s0, s1 and s2 start and pass, then verify starts)
record --stage verify --unit verify --result failed --verdict tests-failed ...
                     recorded seq 13
next --unit implement-s2
                     next: loop from=verify to=implement-s2 attempt=2 of=2 verdict=tests-failed evidence=out/verify.log routed=scope
next --unit implement-s1
                     next: done unit=implement-s1
next --unit verify   next: hold stage=verify unit=verify needs=implement-s2
```

`implement-s0` and `implement-s1` stay passed. Under 0.4.12 the same failure sends the whole
`implement` stage back.

## Scorecard

`scorecard-args` keeps its flags. For a stage with declared units, `--loop S=N` is the largest
count of failed results among its units, and `--strike T=N` the largest strike count among the
target's units. `--stages`, `--skipped`, `--gate` and `--status` do not change.

## Output and exit codes

| Exit | `next`, `next --unit` | `record` |
|---|---|---|
| 0 | `run`, `loop`, `rescope`, `hold`, `done`, `units` with nothing stopped and no human gate waiting, `wait` on a role's gate | written |
| 1 | `stop`; `wait` on a human gate; `units` with a stopped unit or a human gate in `gates` | refused: the unit is not in the state the event needs; the run is `log_version: 1`; `--unit` with a `before` gate; a fact that would leave a unit no unit of its target stage; any event after a rejected `before` gate |
| 2 | usage; an unknown unit; a log that does not replay | usage; a units file that fails one of the checks above |
| 3 | a `log_version` other than 1 or 2 | the same |

Refusals keep the existing form, `refused: <event>: <reason>; next: <the current action>`, with
the unit's action when the event named a unit.

## Numbers

- Failed results before `stop`, per unit, with the default file's `two_strikes`
  (`attempts: 2`, `rescopes: 1`): 2 × (1 + 1) = 4. A stage of three units can therefore take 12
  failed results before every unit has stopped, where the stage takes 4 today. The limit is still
  two strikes on the same task; there are now three tasks.
- `--from-plan` on the default file declares 0 units. The default file has no `platforms` block, so
  its plan has one entry per stage. Units on the default file come only from a hand-written file.
- The fold: three units that each fail once record `--loop implement=1`. The sum would record 3,
  and a run's `fix_rounds` is the sum of its `loops`, so with `role_fix_rounds: 1.0`, the value in
  the example policy in `references/garden.md`, the sum would raise the role's mean by 3 for one
  round of fixes.
- Caps: 64 units a file, 16 needs and 16 globs a unit, 50 paths a failure, 500 characters a reason,
  256 an evidence reference.

## Upgrade and compatibility

- `schema/run-log.v2.schema.json` is the version 1 schema plus the `units` event, the optional
  `unit`, `verdict`, `reason`, `evidence` and `scope` keys on `stage`, and the optional `unit` key
  on `rescope` and `gate`. Version 1 is not edited.
- `start` writes `log_version: 2`. A run started on an earlier version keeps `log_version: 1`,
  replays under the version 1 schema, and refuses `--units` and `--unit` with exit 1.
- 0.4.12 given a version 2 log exits 3, by its existing rule for a `log_version` other than 1. A
  run should finish on the version that started it.
- `next --json --since SEQ` gives each entry the run-level action, so a watcher of a run with units
  sees the `units` object where it saw `run` or `loop`.

## Tests

- Declaration: each of the seven refused files exits 2 with the log unchanged; `--from-plan` on a
  two-platform fixture declares one unit per platform task; on the default file, none.
- Unreachable target: a `verify` unit that needs only a `spec` unit, with `on_fail: implement`, is
  one of the seven; the same unit with an `implement` unit among its needs is accepted, and its
  failure then raises that unit's `fails`. A second file that replaces a unit an earlier file
  needs exits 2. A fact that would leave a declared unit no unit of its target stage is refused
  with exit 1 and the log unchanged.
- Routing: a scope that matches one candidate, a scope that matches none, no scope, and a unit that
  is its own target.
- Sent back: green siblings keep `passed`; a running unit downstream stops running; a running unit
  elsewhere keeps running; gates of a stage in the set lose `cleared`.
- Strikes: the fourth failed result of one unit gives `stop` for that unit while its siblings
  still answer `run`.
- Gates: an `after` gate holds units behind its stage until every unit of the stage has passed and
  the gate is cleared. A rejected `before` gate gives `stop ... gate-rejected` at run level and for
  each unit, leaves every unit's `passed` as it was, and refuses `--unit` and every later
  `record`; a unit out of strikes still prints its own `stop`, and the run-level line is then that
  unit's. A rejected `after` gate sends back the units of the `on_fail` target and every unit
  behind them, and changes no `fails`.
- Run level: the `units` line and its exit code for each of ready, running, stopped and human gate.
- Compatibility: every existing fixture replays to the same lines; a version 1 log refuses
  `--units`; a `log_version: 3` log exits 3.
- `scorecard-args` output for a run with units is accepted by `scorecard record`.

## Docs

`references/next.md` gains "Units" after the transition rules, with the trace above.
`SKILL.md` gets two recipe lines in "Slices when the work splits": declare the slices with
`record --units` before the first one starts, and record each slice's result with `--unit`.
`docs/cli.md` lists the new flags and the version 2 log.

## Acceptance

```sh
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-next-units.md --header-only
claude plugin validate .
```

## Open decisions

1. Log version. Default: every new run is `log_version: 2`, so an older tool exits 3 with its
   existing message. The other choice keeps `log_version: 1` and adds the keys as optional, and an
   older tool then exits 2 on a schema error it cannot explain.
2. Scorecard fold. Default: the largest count among a stage's units. The other choice is the sum,
   which counts worker attempts instead of rounds and moves `fix_rounds` as shown in Numbers.
3. A failure whose `--scope` matches no candidate. Default: every candidate is a target, printed
   as `routed=all`. The other choice refuses the event, which stops a worker from recording a
   failure in a path nobody owns.
4. `after` gates. Default: the stage is a barrier for every unit behind it. The other choice asks
   the gate once per unit, which needs a gate answer keyed by unit in the log and in `--gate`.
5. Run-level exit code. Default: exit 1 as soon as a unit has stopped or a human gate waits, while
   other units still run. The other choice exits 1 only when nothing can advance.

## Open questions, not solved here

- Events per unit. `factory.action.ready` follows the run-level action. Whether a waiter should be
  able to subscribe to one unit belongs to a change to `docs/specs/factory-events.md`.
- Splitting a unit again after a rescope. A rescoped unit keeps its id, needs and scope; only its
  brief changes.
- Per-unit rows in the scorecard and in `garden`. The fold loses which unit failed.
- Worktrees and merges. Which checkout a unit runs in, and how unit branches merge, stay with the
  orchestrator and the slices rule.

## Changes after approval

None yet.
