# Next

`bin/factory next` keeps a run's state in a log and prints the one step the transition rules allow.
The orchestrator records each stage result, gate answer and rescope with `record`, then does what
`factory next` prints, so attempts and strikes are counted by the tool, not by hand. State is
rebuilt from the log on every call and never stored anywhere else. Only `start` and `record`
write, and only to the log, one line per call.

```sh
factory next --run FILE [--config PATH] [--json [--since SEQ]]
factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms A,B]
factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
    | --gate ID=raised|approved|rejected|overridden | --rescope STAGE | --fact NAME=true|false ...
    | --external TOPIC [--key KEY] [--status ok|passed|failed|info] [--data JSON])
factory next --run FILE [--config PATH] scorecard-args [--aborted]
```

`--run` and `--config` come before the subcommand. `--config` is the pinned copy from Start step 5
of `SKILL.md`. `record` takes one event form per call. Keep the log at
`<state dir>/runs/<run id>.jsonl`, beside the scorecard's log; `start` does not create the
directory.

## The run log

One JSON object per line, each checked against `schema/run-log.v1.schema.json` before it is
appended and again when the log is read. Every event has `seq` (1..N in order), `ts` (UTC, seconds)
and `event`.

| `event` | Other keys | Written by |
|---|---|---|
| `start` | `log_version: 1`, `project`, `ask`, `facts` (the `--fact` pairs given), `platforms`, `factory_sha256`, `factory_version` | `start`, always line 1 |
| `stage` | `stage`, `result` | `record --stage ID --result R` |
| `gate` | `gate`, `outcome` | `record --gate ID=OUTCOME` |
| `rescope` | `stage` | `record --rescope STAGE` |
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
| 3 | a `version` the tool does not support, a version 1 config, or a `log_version` other than 1 | the same | the same |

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
