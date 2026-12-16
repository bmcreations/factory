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
bin/factory bench validate|prepare|audit|probe|package|score|record|status ...
bin/factory bench variant propose|record|compose|status ...
bin/factory preflight SPEC [--header-only] [--config PATH] [--stage ID] [--fact NAME=true|false ...]
                           [--input CHECK=PATH ...] [--files FILE] [--strict] [--json]
bin/factory derive (--base REF | --repo ID=REF ... | --files FILE) [--root DIR] [--config PATH]
                   [--fact NAME=true|false ...] [--json]
bin/factory next --run FILE [--config PATH] [--json [--since SEQ]] [--unit ID]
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
| `next` | Replays a run log (JSONL, `../schema/run-log.v2.schema.json`; a run started before 0.4.15 replays under `run-log.v1.schema.json`) against the `factory.yml` it started with and prints the one next step: `run`, `loop`, `rescope`, `wait`, `stop` or `done`. `--json --since SEQ` replays once and prints `{tip, entries}` for every `seq > SEQ`. `start` pins the file's SHA-256 and a changed file is refused; `record` appends one stage result, gate answer, rescope, fact or `--external` signal only when the transition rules allow it, and counts strikes per `on_fail` target. `record --units FILE` (or `--units --from-plan FILE`, from a `plan --board-file` file) splits stages into units with their own `needs` and `scope`; then `record --stage S --unit ID` records one unit's result, a failed one with `--verdict`, `--reason`, `--evidence` and optional `--scope`, which routes the failure to the units it names. `record --units --expand UNIT --add GLOB ... --reason TEXT` adds globs to a running unit's `scope` without restarting the run, and changes nothing but routing. `next --unit ID` prints that unit's step (`hold` when its needs have not passed), and `next` prints a `units` line; `scorecard-args` prints the flags `scorecard record` takes for the run. Only `start` and `record` write, and only to the run log. See [`next.md`](../skills/factory/references/next.md). |
| `guard` | Validates the file as `validate` does, then prints `guard: N rules from <file>` and one line per rule the [guard hook](guard.md) enforces: `never-edit` and `never-read` per repo that declares `never`, `checkout` per `kind: orchestrator` repo. `--json` prints the object the hook caches. It runs no git; the only paths it resolves are the repo folders for `[guard-same-folder]`. Exits 1 when the file does not validate. |
| `doctor` | Reads a portable, secret-free MCP & skill manifest (`factory/mcps.{yml,json}` against `../schema/mcps.v1.schema.json`) and reports skill symlink status, `factory` skill presence, T3 Antigravity config links (`rules`, `skills.json`), stdio binary availability, and MCP registration across Claude Code, Codex CLI, Cursor, and Antigravity. Exits 1 when any `required: true` MCP, declared skill symlink, or T3 Antigravity link is missing, 2 on IO/schema/secret errors, 3 on unsupported `version`. |
| `sync-tools` | Non-destructively merges declared MCPs from `factory/mcps.{yml,json}` (filtered by `platforms`) into project-local (default) or `--scope user` configs for `claude`, `codex` (TOML-aware), `cursor`, `antigravity` (`.agents/mcp_config.json` or `~/.gemini/config/mcp_config.json`, plus symlinking `~/.gemini/config/{rules,skills.json}` into T3 Antigravity userdata `config/` when `--scope user`), or prints `t3_mcp_server_update` JSON payloads for `t3`. Dry-run by default; pass `--write` to modify files. |
| `bench` | Manifest-driven historical replay bake-offs for pre-integration model evaluation (`../schema/bench-manifest.v1.schema.json`). `validate` checks the manifest, repos and prompt leaks; `prepare` materializes a clean `git archive` checkout at `parent_sha`; `audit` checks isolation, scope, limits and contamination; `probe` runs deterministic verification commands; `package` and `score` build and unblind cross-lab judge packets; `record` and `status` log and inspect benchmark verdicts in `ramp-log.yml`. `probe --repeat N` runs the probe N times and adds `runs` and `flaky` (`passed` only when every run passed). `package --variants DIR --model M` builds a variant pair packet: exactly two arms, one named `baseline`, a `--probe-file` with `runs` and `flaky` for each, and `--variant ID` when the other arm is `control`; it masks stored instruction paths and lines, refuses a probe file of another task and a variant id that is a word of the task prompt or rubric, and exits 1 with `[instruction-visible]`, writing nothing, when the finished packet still shows a line that is in only one stored copy of an instruction file. `score` on that packet exits 1 with `[judge-same-lab]` when the judge and the model share a lab, and sets `judge_lab_checked: false` when either lab is unknown. `variant propose|record|compose|status` (`../schema/bench-variant.v1.schema.json`) store an instruction-file edit outside the work tree, append a `bench-variant` event (refusals: `[variant-changed]`, `[variant-mixed]`, `[no-score]`, `[duplicate-task]`, `[judge-same-lab]`, and for `--verdict pass` `[no-comparison]`, `[no-control]`, `[judge-unchecked]`), combine passed variants of different files (`[compose-unproven]`, `[compose-overlap]`, `[compose-mixed]`) and list them. A `bench-variant` event never counts toward `--require-bench`. See [`bench.md`](../skills/factory/references/bench.md#variants). |

Exit codes: 0 clean, 1 findings, 2 usage, I/O or parse error, 3 unsupported `version`. `garden`, and
`scorecard record` for a run, exit 2 when their `factory.yml` does not load or validate, an
unsupported `version` included; for them 3 means an unsupported policy `version`.
`next` exits 1 on a `wait` for a human, a `stop` and a refused event; 2 when its `factory.yml` does
not validate or is not the file the run started with; 3 for a version 1 file or a run log whose
`log_version` is not 1 or 2. `start` writes `log_version: 2`; a run on `log_version: 1` refuses `--units` and
`--unit` with exit 1.
`constraints add`, `renew` and `retire` exit 1 when the evidence does not hold or the id is not active, and 2 on a duplicate id, a glob that cannot match a path, or a line that fails the schema; `list` and `match` exit 0 on an empty result and `list` exits 2 on an unknown id; `plan` exits 2 when the constraints file fails its schema. A line whose `v` is not 1 exits 3.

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
