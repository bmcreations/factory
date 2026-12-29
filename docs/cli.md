# The `factory` tool

`bin/factory` is a Python CLI (backed by `lib/factory/`) that checks and uses a `factory.yml`. It needs Python 3.10+, PyYAML and jsonschema. The skill does not need it.

```sh
python3 -m pip install --require-hashes -r requirements.txt   # PyYAML and jsonschema, pinned
bin/factory validate [PATH] [--root DIR] [--strict]
bin/factory render [DOC] --write | --check [--config FILE]
bin/factory check-doc [DOC] [--unmarked] [--config FILE]
bin/factory plan --ask ID [--fact NAME=true|false ...] [--platforms a,b] [--board-file OUT.json]
                 [--constraints FILE] [--touch PATH ...]
bin/factory migrate [PATH] [--write | --check]
bin/factory scorecard [--policy FILE] [--state-dir DIR] init|record|amend|postmerge|status|promote|demote
bin/factory garden [--policy FILE] [--state-dir DIR] [--config PATH] [--model M [--role R]] [--json | --html PATH] [propose|mark|verify|models]
bin/factory inspect garden [ARGS ...]
bin/factory garden --timing [--json] [--run-logs DIR [--link TASK,TASK...]... [--phase LABEL=RULE]... [--event-time FIELD] [--pre-start]]
bin/factory bench validate|prepare|audit|probe|package|score|record|status ...
bin/factory bench variant propose|record|compose|status ...
bin/factory preflight SPEC [--header-only] [--config PATH] [--stage ID] [--fact NAME=true|false ...]
                           [--input CHECK=PATH ...] [--files FILE] [--strict] [--json]
bin/factory derive (--base REF | --repo ID=REF ... | --files FILE) [--root DIR] [--config PATH]
                   [--fact NAME=true|false ...] [--json]
bin/factory next --run FILE [--config PATH] [--json [--since SEQ]] [--unit ID]
bin/factory next --run FILE [--config PATH] --graph [--at SEQ] [--path PATH ...]
bin/factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms a,b]
bin/factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
                 | --gate ID=OUTCOME | --rescope STAGE | --fact NAME=true|false ...
                 | --external TOPIC [--key KEY] [--status S] [--data JSON]
                 | --units [FILE] [--from-plan FILE]
                 | --units --expand UNIT --add GLOB ... --reason TEXT)
                 [--unit ID [--verdict WORD --reason TEXT --evidence REF [--scope PATH ...]]]
bin/factory next --run FILE [--config PATH] scorecard-args [--aborted]
bin/factory guard [--config PATH] [--json]
bin/factory constraints add --id ID --text TEXT --paths GLOB ... --by NAME
                 (--from-run SEQ | --from-review CATEGORY --policy FILE) [--state-dir DIR]
bin/factory constraints renew ID --by NAME (--from-run SEQ | --from-review CATEGORY --policy FILE) [--state-dir DIR]
bin/factory constraints retire ID --by NAME --reason TEXT
bin/factory constraints list [ID ...] [--all] [--json]
bin/factory constraints match --paths P ... [--json]
bin/factory constraints check [--root DIR]
                 # every constraints command also takes [--constraints FILE] [--config PATH]
bin/factory doctor [--manifest PATH] [--root DIR] [--platform NAME] [--json]
bin/factory sync-tools --target claude|codex|cursor|antigravity|t3 [--manifest PATH] [--root DIR] [--scope project|user] [--platform NAME] [--write]
bin/factory trace --run FILE [--config PATH] [--telemetry FILE] [--links FILE] [--html PATH] [--json]
```
```

| Command | Does |
|---|---|
| `validate` | Schema check, then semantic checks: ids, stage references, acyclic `needs`, roles, facts, skip rules, hotspot vector files. On version 2 also: `on_fail` runs earlier, checks and stages agree, platform keys are declared, a skip rule that never applies warns, `repos[].guard` sits on a `kind: orchestrator` repo (`[guard-kind]`), each `guard.allow` entry is repo-relative (`[guard-allow]`), and `guard.allow_env` does not name `FACTORY_GUARD_ALLOW` (`[guard-allow-env]`); a generic shell variable there (`PATH`, `HOME`, `SHLVL`...) warns. `validate` and `guard` also reject two repos whose paths are the same existing folder, resolved against the folder that holds `factory.yml`, `docs/factory.yml` or `factory/factory.yml` (`[guard-same-folder]`). On version 2 also, each fact's `derive` rule names one source that can fire, with `--root` a path glob that matches no file of the repos under the root warns `[glob-dead]`, `stages[].uses` rejects blank entries and warns on duplicates (`[stage-uses]`), and a `limits.constraints` block with no stage marked `constraints: true` warns (`[constraints-unused]`). |
| `render` | Rewrites the blocks between `<!-- factory:ID -->` markers in a doc (`gates` and `loops` among them), or prints a diff of what differs. Without DOC it uses `render.doc`, resolved against the current directory. |
| `check-doc` | Compares a hand-written doc (`--unmarked`) or a marked doc against the file. Without DOC it uses `render.doc`, resolved against the current directory. |
| `plan` | Prints the stage lines, `loop:` lines, gates, stage plugins (`uses:`, when any planned stage declares `uses`) and per-platform tasks an ask would take, and can write a board task file (each task includes `uses` when its stage declares it). See [`plugins.md`](../skills/factory/references/plugins.md). For each stage marked `constraints: true` it reads `constraints.jsonl` beside `factory.yml` (or `--constraints FILE`) and prints a `constraints:` line per stage or per-platform task, with the ids that match `--touch` (every active one without it), at most `limits.constraints.per_brief`; a `constraints-more:` line names each id the cap left out, and `constraints-file:` names the file and the first 12 hex digits of its sha256. Board entries get `constraints` (`id`, `text`, `paths`) and `constraints_more`. With no file the output is unchanged. |
| `migrate` | Converts a version 1 file to version 2 and prints it; `--write` replaces the file, `--check` exits 1 while it is still version 1 or does not validate. Refuses, and leaves the file alone, when the input does not validate, when the result would not validate or would hold different content, and on a layout it does not edit (a flow-style gates list or gate, a gate whose dash sits on its own line or whose first two keys are both dropped, a key from a merge key); the message names the layout. |
| `scorecard` | Keeps an append-only log of finished tasks, finished runs and benchmark verdicts, and derives ramp streaks from task records (global ramp, or per-candidate `--model M --role R` ramps optionally gated by `--require-bench` / `require_bench: true`). Each event is checked against `../schema/ramp-log.v1.schema.json` before it is written. The orchestrator records every run it finishes, failed and aborted ones included, before its final report. `record --stamp-file PATH` adds the sha256 of another file, such as the roster, beside the `factory.yml` hash. `record --merged [--merge-ref TEXT]` also records that a completed run's change merged before the run ended; `postmerge` records a later merge, a rollback or revert with its cause, or voids an earlier such event. Neither moves the ramp. Thresholds come from a `--policy` file. See [`scorecard.md`](../skills/factory/references/scorecard.md). |
| `constraints` | Keeps `constraints.jsonl` beside `factory.yml` (`--constraints FILE` names another), an append-only file of one-line lessons, each with the path globs it applies to (`../schema/constraints.v1.schema.json`). `add` and `renew` need evidence from the ramp log: a completed run record of the config's project (`--from-run`), or a review category the garden reports as a finding under `--policy` (`--from-review`); otherwise they exit 1 and write nothing. `retire` ends one. `list` prints the active ones (`--all` adds the retired), `match` the ones whose globs can overlap the given paths or globs, longest literal prefix first. `check` reports `[constraint-broad]` (a glob with no literal prefix), `[constraint-stale]` (older than `limits.constraints.max_age_days`) and, with `--root`, `[constraint-dead]`. See [`constraints.md`](../skills/factory/references/constraints.md). |
| `garden` | Reads the run records for the project in `factory.yml` (optionally filtered with `--model M [--role R]`) and prints, per stage, role, gate and skip rule, each metric as k/n, and per review category the runs it came up in. With `--policy` it marks rows over a threshold as findings and rows under the minimum count as not enough data; without it, counts only. `--html PATH` (or `-` for stdout) writes a self-contained HTML Run Matrix and interactive Run Replay report. The `run` `backout_rate` row reads the `postmerge` events: the share of settled runs backed out for a defect, with the runs not yet settled on a `pending` line under it. `models` slices and compares live-run metrics across models (with an incumbent-vs-candidate delta when two `--model` flags are given). `propose` registers an edit to `factory.yml` with the metric it should move, `mark` records it applied, kept, reverted or withdrawn, and `verify` compares the runs before and after it and prints a verdict and a proposal. Only `propose` and `mark` write, and only to the ramp log; nothing edits `factory.yml`. See [`garden.md`](../skills/factory/references/garden.md). |
| `preflight` | Run before the reviewer is dispatched. Lints the spec header (`GOAL`, `DONE MEANS`, `NEVER`, `OWNER`, in order, each with content) and, for each check of the stage (`review` by default) whose `when` holds, confirms the input its `decided_by` names exists: a non-empty `--input` file for `evidence`, the `--files` list for `diff`, a passing header for `reviewer`. A check without `decided_by` is reported `undeclared` and warns. It never decides whether a check passed. `--header-only` runs only the lint and reads no `factory.yml`. See [`preflight.md`](../skills/factory/references/preflight.md). |
| `derive` | Run once the diff exists, before verify. Reads the changed files (`git diff REF...HEAD` for `--base` or per `--repo`, or a `--files` list) and matches them against each fact's `derive` rule: its own globs, the hotspot globs, or the globs of more than one platform under `platforms.paths`. Prints one `--fact` line per fact that has a value, for `plan` and `preflight`. A hit only raises a fact to true, an explicit `false` that a hit raises is marked `raised`, and stderr says which file and glob did it. See [`derive.md`](../skills/factory/references/derive.md). |
| `next` | Replays a run log (JSONL, `../schema/run-log.v2.schema.json`; a run started before 0.4.15 replays under `run-log.v1.schema.json`) against the `factory.yml` it started with and prints the one next step: `run`, `loop`, `rescope`, `wait`, `stop` or `done`. `--json --since SEQ` replays once and prints `{tip, entries}` for every `seq > SEQ`. `start` pins the file's SHA-256 and a changed file is refused; `record` appends one stage result, gate answer, rescope, fact or `--external` signal only when the transition rules allow it, and counts strikes per `on_fail` target. `record --units FILE` (or `--units --from-plan FILE`, from a `plan --board-file` file) splits stages into units with their own `needs` and `scope`; then `record --stage S --unit ID` records one unit's result, a failed one with `--verdict`, `--reason`, `--evidence` and optional `--scope`, which routes the failure to the units it names. `record --units --expand UNIT --add GLOB ... --reason TEXT` adds globs to a running unit's `scope` without restarting the run, and changes nothing but routing. `next --unit ID` prints that unit's step (`hold` when its needs have not passed), and `next` prints a `units` line. `next --graph` prints one JSON object: `tip`, `at`, `units_on` and, per unit, its `stage`, `needs` (with the order rules applied), `declared_needs`, `scope`, `status` and `scope_history` (the seq and globs of its declaration and each expansion). `--at SEQ` replays only seq 1 to SEQ. Each `--path` adds which declared units own that path by `scope`, plus `unowned`, `overlaps` and `unscoped` (units with no `scope`, which own no path here). Python callers get the same from `factory.replay_file`, `RunState.units_query`, `scope_at` and `owners`; `owners(paths, seq, cutoffs)` judges each path by the scopes as they stood at `seq`, or for a unit named in `cutoffs` at its own seq, so a later expansion does not reach back. `scorecard-args` prints the flags `scorecard record` takes for the run. Only `start` and `record` write, and only to the run log. See [`next.md`](../skills/factory/references/next.md). |
| `guard` | Validates the file as `validate` does, then prints `guard: N rules from <file>` and one line per rule the [guard hook](guard.md) enforces: `never-edit` and `never-read` per repo that declares `never`, `checkout` per `kind: orchestrator` repo. `--json` prints the object the hook caches. It runs no git; the only paths it resolves are the repo folders for `[guard-same-folder]`. Exits 1 when the file does not validate. |
| `doctor` | Reads a portable, secret-free MCP & skill manifest (`factory/mcps.{yml,json}` against `../schema/mcps.v1.schema.json`) and reports skill symlink status, `factory` skill presence, T3 Antigravity config links (`rules`, `skills.json`), stdio binary availability, and MCP registration across Claude Code, Codex CLI, Cursor, and Antigravity. Exits 1 when any `required: true` MCP, declared skill symlink, or T3 Antigravity link is missing, 2 on IO/schema/secret errors, 3 on unsupported `version`. |
| `sync-tools` | Non-destructively merges declared MCPs from `factory/mcps.{yml,json}` (filtered by `platforms`) into project-local (default) or `--scope user` configs for `claude`, `codex` (TOML-aware), `cursor`, `antigravity` (`.agents/mcp_config.json` or `~/.gemini/config/mcp_config.json`, plus symlinking `~/.gemini/config/{rules,skills.json}` into T3 Antigravity userdata `config/` when `--scope user`), or prints `t3_mcp_server_update` JSON payloads for `t3`. Dry-run by default; pass `--write` to modify files. |
| `trace` | Reads a run log (JSONL, `../schema/run-log.v2.schema.json` or v1), optionally replays it against the pinned `factory.yml` (`--config`, auto-discovered if a matching `factory.yml` sits beside `--run`), and builds a multi-lane timeline across Owner, Automations, Orchestrator, and per-unit/worker lanes with handoff edges, idle-gap compression, and optional `--telemetry` / `--links` attachments. Prints a text summary by default, JSON with `--json`, or writes a self-contained interactive HTML Run Debugger with `--html PATH` (`-` for stdout). Exits 0 clean, 2 on usage/IO/parse/pin errors, 3 on unsupported `log_version`. |
| `bench` | Manifest-driven historical replay bake-offs for pre-integration model evaluation (`../schema/bench-manifest.v1.schema.json`). `validate` checks the manifest, repos and prompt leaks; `prepare` materializes a clean `git archive` checkout at `parent_sha`; `audit` checks isolation, scope, limits and contamination; `probe` runs deterministic verification commands; `package` and `score` build and unblind cross-lab judge packets; `record` and `status` log and inspect benchmark verdicts in `ramp-log.yml`. `probe --repeat N` runs the probe N times and adds `runs` and `flaky` (`passed` only when every run passed). `package --variants DIR --model M` builds a variant pair packet: exactly two arms, one named `baseline`, a `--probe-file` with `runs` and `flaky` for each, and `--variant ID` when the other arm is `control`; it masks stored instruction paths and lines, refuses a probe file of another task and a variant id that is a word of the task prompt or rubric, and exits 1 with `[instruction-visible]`, writing nothing, when the finished packet still shows a line that is in only one stored copy of an instruction file. `score` on that packet exits 1 with `[judge-same-lab]` when the judge and the model share a lab, and sets `judge_lab_checked: false` when either lab is unknown. `variant propose|record|compose|status` (`../schema/bench-variant.v1.schema.json`) store an instruction-file edit outside the work tree, append a `bench-variant` event (refusals: `[variant-changed]`, `[variant-mixed]`, `[no-score]`, `[duplicate-task]`, `[judge-same-lab]`, and for `--verdict pass` `[no-comparison]`, `[no-control]`, `[judge-unchecked]`), combine passed variants of different files (`[compose-unproven]`, `[compose-overlap]`, `[compose-mixed]`) and list them. A `bench-variant` event never counts toward `--require-bench`. See [`bench.md`](../skills/factory/references/bench.md#variants). |

Exit codes: 0 clean, 1 findings, 2 usage, I/O or parse error, 3 unsupported `version`. `garden`, and
`scorecard record` for a run, exit 2 when their `factory.yml` does not load or validate, an
unsupported `version` included; for them 3 means an unsupported policy `version`.
`next` exits 1 on a `wait` for a human, a `stop` and a refused event, and `next --graph` exits 1 when a `--path` is unowned or owned by more than one unit; 2 when its `factory.yml` does
not validate or is not the file the run started with; 3 for a version 1 file or a run log whose
`log_version` is not 1 or 2. `next --graph` with `start`, `record`, `scorecard-args`, `--json`, `--since` or `--unit`, `--at` or `--path` without `--graph`, and an `--at` outside the log exit 2. `start` writes `log_version: 2`; a run on `log_version: 1` refuses `--units` and
`--unit` with exit 1.
`constraints add`, `renew` and `retire` exit 1 when the evidence does not hold or the id is not active, and 2 on a duplicate id, a glob that cannot match a path, or a line that fails the schema; `list` and `match` exit 0 on an empty result and `list` exits 2 on an unknown id; `plan` exits 2 when the constraints file fails its schema. A line whose `v` is not 1 exits 3.

## Garden inspection

`factory inspect garden ARGS...` parses `factory garden ARGS...` with the parser `garden` uses and
runs nothing: no config is resolved and no file or lock is opened. A wrapper that must approve
`garden propose` or `garden mark ID applied` before it runs can read the command the way Core will,
so a word such as `applied` given to `--note` is not taken for the state.

```sh
$ bin/factory inspect garden mark 7 kept --note applied --by alice | jq -c '[.command, .values.state, .values.note]'
[["garden","mark"],"kept","applied"]
```

`values` holds every option of `garden` and of the chosen subcommand under its argparse name, with
the types `garden` stores (`target` a number, `min_runs` and `id` integers); `command` ends in null
when no subcommand is given. An option added to `garden` shows up in `values` with no change to
`inspect`. A help flag gives `{"command": null, "help": true, "values": null}`
and prints no help. A line `garden` would reject exits 2 with the same usage line and
`factory: MESSAGE`, and so does any word after `inspect` other than `garden`.

## Timing attribution

`garden --timing` adds each run's `run_wall_s`, so two runs that worked at the same time count
their shared minutes twice. Run records keep no start or end time, so garden cannot see the
overlap from the records alone. It can read it from the run logs, and only does so when you ask:

```
bin/factory garden --timing --run-logs DIR --link run-a,run-b \
    --phase build=implement --phase batches=external:batch.open..external:batch.close --event-time at
```

`--run-logs DIR` holds one log per task, as `DIR/<task>/run.jsonl` or `DIR/<task>.jsonl`. The task
id must be one path segment; garden never searches. A task with both files is left out as
`two-logs`.

`--link` names runs that belong together, one group per flag. A run belongs to at most one group,
and runs are never grouped without the flag. Each group's wall is the union of its logs' spans,
from the first `ts` to the last. `attributed_wall_s` is the separate total less the overlap of each
group.

A linked run is used only when its log stands for its record. Otherwise it is listed with a reason:

| Reason | Meaning |
|---|---|
| `no-record` | no measured run record for the task in the report |
| `no-log`, `two-logs` | no log, or both layouts, under `--run-logs` |
| `bad-log`, `bad-ts` | the log does not parse, or a `ts` does not parse or goes backwards |
| `project-mismatch`, `pin-mismatch` | the log's start event names another project or `factory_sha256` than the record |
| `wall-mismatch` | first to last `ts` differs from the record's `run_wall_s` |

A left-out run keeps its recorded wall in the separate total, and nothing is removed for it. Each
group reports its `coverage` (`complete`, `partial` or `none`), `excluded_wall_s` for the left-out
runs it has records for, and `missing_records` for the ones it does not.

`--phase` splits the measured time by label, per group and per unlinked run:

- `LABEL=STAGE[,STAGE...]` takes the intervals `next scorecard-args` counts toward those stages'
  `stage_duration_s`, from the same replay. The log must have been started under the `factory.yml`
  garden reads (`config-mismatch` otherwise) and must replay (`replay-refused`). Such a run is left
  out of the phases only; its wall still groups.
- `LABEL=external:A..external:B` takes the time from an `external` event on topic `A` to the next
  one on topic `B` with the same `key`. Pairs of different keys never match. A pair still open at
  the end is counted in `open` and adds nothing. These labels need no replay.

When two labels claim the same second, the label given first gets it and the other reports it as
`shared_s`. The labels and `unlabelled_s` add up to `base_s`, the union of the spans.

`--event-time FIELD` times external pairs by a payload field instead of the line's `ts`, for
signals recorded after the fact. A pair whose field is missing, does not parse, or ends before it
starts is counted in `untimed`. Time outside the log's span is counted in `outside_s` and not in
the label.

### Time before `start`

`run_wall_s` runs from the log's `start` line to its last line, so the time between a request
arriving and `next start` is in no record. A line's `ts` is when it was written, and nothing can be
written before `start`. What a log can hold is an `external` line written after `start` that
carries the earlier time in its payload:

```
bin/factory next record --external request.received --status info --data '{"at":"2026-01-01T09:50:00Z"}'
bin/factory garden --timing --run-logs DIR --pre-start
```

`--pre-start` reads four topics, and only the `at` field of their payload (ISO 8601, UTC when it
names no zone):

| Topic | Stamps |
|---|---|
| `request.received` | when the request arrived. The earliest one at or before `start` is the origin |
| `orchestrator.dispatched` | when the orchestrator was started. The earliest one between the origin and `start` counts |
| `run.blocked`, `run.unblocked` | a wait on the owner, paired by `key` like a `--phase` external pair |

For each run whose log stands for its record (the reasons table above), garden reports:

| Field | Seconds |
|---|---|
| `pre_start_s` | from the origin to the `start` line |
| `owner_wait_s` | of that stretch covered by a blocked to unblocked pair. Waits that overlap count once, and a wait not answered by `start` ends there |
| `intake_s` | from the origin to the dispatch, or to `start` without one, less the waiting in it |
| `spawn_s` | from the dispatch to `start`, less the waiting in it |

The three parts add up to `pre_start_s`. A part with no stamp is left out, not reported as zero:
`spawn_s` needs a dispatch stamp and `owner_wait_s` a timed wait that reaches into the stretch. A
wait that ends at the origin or begins at `start` only touches the stretch and does not count.
The totals leave out a part that no stamped run has.

A stamp is used only when its `at` parses. The line's own `ts` is never used in its place, since
that would date the request after `start`. A `request.received` or dispatch stamp dated after
`start` is ignored. A wait anywhere in the log with an end that has no usable `at`, or that ends
before it begins, is counted in `untimed` and adds no seconds. A run with no usable
`request.received` stamp is listed under `unstamped` and adds nothing, so the totals cover the
`stamped` runs only and a run that was never stamped does not read as zero minutes.

`run_wall_s` and every other recorded field stay as they are. `pre_start_s` is reported beside the
wall and never added to it, and `next scorecard-args` prints the same line with or without stamps,
so runs recorded before and after stamping began still compare. Each run counts its own stretch;
`--link` does not merge them. `--phase LABEL=external:A..external:B --event-time at` on the same
topics reports this time only as `outside_s`, because it lies outside the log's span.

Without these flags the text and JSON are unchanged. With them, the text gains an `attribution:`
section, a `before start:` section for `--pre-start`, and the JSON a `timing.attribution` object.
Bad flags exit 2; everything else exits 0.

## Upgrading to 0.4.16

`bench variant record` appends a new event kind, `bench-variant`, to `ramp-log.yml`. Move every
reader of a shared log to 0.4.16 before recording a variant. The bench, scorecard and garden
readers filter on `kind` and skip the new kind, but not every 0.4.15 read path was checked command
by command.

## Upgrading to 0.4.15

`start` writes `log_version: 2`. A run started on 0.4.14 or earlier keeps `log_version: 1`, replays as before, and refuses `--units` and `--unit` with exit 1. 0.4.14 given a `log_version: 2` log exits 3, so finish a run on the version that started it and move every checkout that reads the log before starting runs on 0.4.15.

## Upgrading to 0.4.14

Nothing to do for a project that keeps no `constraints.jsonl`: `plan`, `validate`, `render` and `next` behave as in 0.4.13. To use constraints, add `constraints: true` to the stages whose briefs should carry them and a `limits.constraints` block:

```yaml
limits:
  constraints: {per_brief: 10, max_age_days: 180}
```

`limits` rejects unknown keys, so a `factory.yml` that sets the block fails `validate` on 0.4.13; move every checkout that plans from the file first. The version 1 schema takes neither key.

## Upgrading to 0.4.13

Add a `postmerge` block to every garden policy (see [`garden.md`](../skills/factory/references/garden.md#policy)):

```yaml
postmerge:
  min_merged: 8
  min_age_days: 7
  backout_rate: 0.10
```

Without it, every `garden` command given that policy exits 2 with a line that names `postmerge`. Before anyone records the first `postmerge` event in a shared ramp log, move every checkout that reads the log to 0.4.13: an older version loads the log, but not every 0.4.12 command was checked for how it treats an event kind it does not know.

## Upgrading a garden policy to 0.4.4

Add `review_category` with `min_runs_with` and `min_runs` (see [`garden.md`](../skills/factory/references/garden.md#policy)). Without it, every `garden` command given that policy exits 2; with it, 0.4.3 refuses the policy.
