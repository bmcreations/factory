# Spec: `factory constraints`

## GOAL

A lesson from one run reaches the next run that touches the same files. A person records a
constraint as one line of text plus the path globs it applies to, backed by a completed run or by a
review category the garden already reports as recurring. The constraints are kept in one tracked
file, and `factory plan` attaches the ones that match to the tasks whose briefs should carry them:
the spec, and the pieces the work is split into.

## DONE MEANS

- `factory constraints add` appends one constraint, `{id, text, paths, source}`, to
  `constraints.jsonl` beside `factory.yml`. It exits 1 and writes nothing unless the source is a
  run record with `status: completed`, or a review category that is a finding under the given
  garden policy.
- `factory constraints retire ID` and `renew ID` append an event; no line of the file is ever
  rewritten.
- `factory constraints match --paths P ...` prints the active constraints whose globs can overlap
  the given paths or globs.
- `factory plan` reads the file and, for each stage marked `constraints: true`, prints the matching
  constraints in the plan text, at most `limits.constraints.per_brief` of them, and attaches them to
  the stage's `--board-file` entries when it has any. When the cap cuts a list, the plan text names
  each id left out on a `constraints-more` line.
- A marked stage with `plan_task: false`, such as `spec` in the default file, has no board entry.
  It gets the same plan lines, the `constraints-more` line included, and `factory constraints list
  ID ...` prints the text for the brief.
- With no constraints file, `plan` prints what 0.4.12 prints and writes the same board file.
- `factory constraints check` reports a glob that matches no file, a glob so broad it matches every
  brief, and a constraint older than `limits.constraints.max_age_days`.
- The default file marks `spec` and `implement`, and carries `limits.constraints`; `validate`,
  `docs/cli.md` and `SKILL.md` reflect the keys in the same change.
- Each new exit path has a test.

## NEVER

- No constraint without evidence, and none the tool wrote on its own: a person supplies the text
  and the paths.
- No path inferred from review findings. `review_findings` entries hold a pass, a category, a
  severity and a count, and no path.
- No constraint enforced. A constraint is text in a brief; nothing blocks a diff on it.
- No silent drop. A constraint left out by the cap is listed by id.
- No key added to the run log or the ramp log.
- No company, repository, platform or model name in a fixture or example: `alpha`, `beta` and
  invented stages only.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| A stage's `uses` copied onto its board entry and into its brief | `build_plan`, `SKILL.md` "Stage plugins" | `constraints` reaches a brief the same way |
| Path globs and their matcher | `lib/factory/globs.py`, `references/derive.md` | the same dialect, plus an overlap test between two globs |
| Dead-glob check under `--root` | `glob_dead_checks` | reused for constraint globs |
| `platforms.paths`: the globs that belong to each platform | `schema/factory.v2.schema.json` | narrows a per-platform task's constraints |
| `review/<c>` `review_category_recurs` | `references/garden.md` | the evidence for a review-sourced constraint |
| Run records with `status` | `schema/ramp-log.v1.schema.json` | the evidence for a run-sourced constraint |
| An edit to stage instructions, stored with a hypothesis | `garden propose` | not this: an improvement changes how a stage works everywhere; a constraint is a fact about some paths |
| Slices with owned paths | `SKILL.md` "Slices when the work splits" | each slice's owned paths are matched with `constraints match` |

Today the garden can say that a review category keeps coming back, and a run's final report can say
what went wrong, and neither reaches the next brief unless someone rewrites the stage instructions
by hand. `plan` has no path input and runs before any diff exists, so nothing in it can tell which
past lesson applies to the work in front of it.

## Build order and version

One change, in this order: the file schema and its reader, `add`, `retire`, `renew` and `list`, the
glob overlap test and `match`, the stage key and the limits block, the `plan` attachment, `check`,
docs. It ships as one patch release with the version bump `AGENTS.md` describes. It touches
`plan.py` and the `factory.yml` schema, which none of the three proposals opened with it do, and
neither log schema, so it can land in any order with them.

## Owned paths

- `lib/factory/constraints.py` (new), and its parser in `lib/factory/cli.py`
- `lib/factory/plan.py`, `lib/factory/globs.py`, `lib/factory/validate.py`
- `schema/constraints.v1.schema.json` (new), `schema/factory.v2.schema.json`
- `skills/factory/references/factory.default.yml`
- `tests/test_constraints.py` (new), `tests/test_plan.py`, `tests/test_validate.py`
- `skills/factory/references/constraints.md` (new), `skills/factory/SKILL.md`, `docs/cli.md`
- `.claude-plugin/plugin.json` and the README Status line

## The file

`constraints.jsonl` sits beside `factory.yml` and is tracked. `--constraints FILE` names another
path. Each line is one event, checked against `schema/constraints.v1.schema.json` when it is
appended and when the file is read:

```
{"v": 1, "kind": "constraint", "id": "beta-report-dates", "ts": "...", "by": "...",
 "text": "Format dates with the shared helper in src/beta/dates.py; do not call strftime.",
 "paths": ["src/beta/**"], "source": {"type": "run", "seq": 41}}
{"v": 1, "kind": "renew", "id": "beta-report-dates", "ts": "...", "by": "...",
 "source": {"type": "review", "category": "date-format", "runs_with": 6, "runs": 17}}
{"v": 1, "kind": "retire", "id": "beta-report-dates", "ts": "...", "by": "...",
 "reason": "helper removed"}
```

- `id` matches `^[a-z0-9][a-z0-9-]{0,39}$` and is unique among `constraint` events.
- `text` is one line of at most 300 characters, written as an instruction a worker can follow.
- `paths` holds 1 to 8 globs in the dialect of `references/derive.md`.
- A constraint is active from its event until a `retire`. Its age counts from its latest
  `constraint` or `renew` event.

Why a tracked file and not events in the ramp log: a constraint is a statement about paths in the
repository, so it should be reviewed, merged and reverted with them, and be the same for everyone
who plans from that checkout. The cost: `add` changes a tracked file, so a constraint takes effect
when its change merges; two branches that both append conflict at the end of the file (keep both
lines); and the evidence it cites by `seq` lives in a state directory a reviewer may not have.

## Commands

```
factory constraints add --id ID --text TEXT --paths GLOB [GLOB ...] --by NAME
                        (--from-run SEQ | --from-review CATEGORY --policy FILE)
                        [--constraints FILE] [--config PATH] [--state-dir DIR]
factory constraints renew ID --by NAME (--from-run SEQ | --from-review CATEGORY --policy FILE)
factory constraints retire ID --by NAME --reason TEXT
factory constraints list [ID ...] [--all] [--json]
factory constraints match --paths P [P ...] [--json]
factory constraints check [--root DIR]
```

Evidence, checked by `add` and `renew` against the ramp log:

- `--from-run SEQ`: `SEQ` is a run record whose `status` is `completed` and whose `project` is the
  config's. A record with another status, or with none, is refused.
- `--from-review CATEGORY --policy FILE`: the garden's `review/<CATEGORY>` row is a finding under
  that policy at the time of the call. The row's two counts are stored in `source`.

The paths always come from the person. The tool checks only that each glob compiles.

## Matching

`match` and `plan` compare a constraint's globs with a list of inputs, each a path or a glob.

- An input with no wildcard is a path: it matches when `glob_match` says so.
- For two globs, take each one's literal prefix: its leading segments that hold no wildcard. They
  overlap when one prefix is a segment-wise prefix of the other. `src/beta/**` and
  `src/beta/reports/*.py` overlap; `src/alpha/**` and `src/beta/**` do not.

The glob test errs toward showing: `src/beta/**/*.py` and `src/beta/**/*.md` overlap by this rule
though no file matches both. A constraint shown where it does not apply costs one line of a brief;
one withheld where it applies costs the failure it was written after.

## In `plan`

```
factory plan --ask ID [--fact ...] [--platforms A,B] [--constraints FILE] [--touch PATH ...]
```

A stage takes a new optional key, `constraints: true`. Each marked stage that the plan keeps gets
one list, or one per platform when it is a per-platform stage and platforms were given. For each
list:

1. Candidates are the active constraints that match `--touch`, or every active constraint when
   `--touch` is not given.
2. A per-platform task whose platform has `platforms.paths` keeps the candidates that overlap those
   globs.
3. The candidates are ordered by longest literal prefix, then newest, and cut at
   `limits.constraints.per_brief`.

The plan text gains one `constraints` line per list that is not empty, and a line that identifies
the file. A list the cap cut gets a second line, `constraints-more`, under the same stage or task
key, with the id of every candidate left out, in the same order. A count of them would not do:
the plan text is the only place a stage without a board entry can show which ones they are. With
`per_brief: 2` and four active constraints, three of which overlap the `beta` paths:

```
constraints: spec beta-report-dates, shared-ids
constraints-more: spec alpha-cache-keys, beta-tz-names
constraints: implement-alpha shared-ids, alpha-cache-keys
constraints: implement-beta beta-report-dates, shared-ids
constraints-more: implement-beta beta-tz-names
constraints-file: constraints.jsonl 3f9c2a71d0be
```

`build_plan` makes no board entry for a stage with `plan_task: false`, and prints its `uses` in the
plan text all the same. Constraints follow that: the default file's `spec` stage gets its
`constraints` and `constraints-more` lines and nothing in the board file, and `factory constraints
list ID ...` prints the text and paths of the ids on either line. A stage with a plan task also
gets, on each of its board entries, `"constraints": [{"id", "text", "paths"}]` and, when the cap
cut any, `"constraints_more": ["id", ...]`, the same ids as its `constraints-more` line.

`SKILL.md` gets the recipe: include each constraint's text and paths in the brief for that stage or
task, taken from the board entry or from `constraints list`, and name the ids that the cap left
out, taken from the `constraints-more` line or from `constraints_more`.

The core has no splitter stage: the orchestrator splits work under the slices rule and gives each
slice its owned paths. Two recipe lines cover it. The spec stage is marked, so whoever draws the
slice boundaries sees the constraints first. After the split, `factory constraints match --paths
<the slice's owned paths>` gives each slice brief its own list.

`limits.constraints` is `{per_brief: 10, max_age_days: 180}` in the default file.

## `check`

`factory constraints check` exits 1 with one finding per problem:

- `[constraint-dead]`: with `--root`, a glob that matches no file.
- `[constraint-broad]`: a glob with an empty literal prefix, such as `**/*.py`, which overlaps
  every input.
- `[constraint-stale]`: an active constraint older than `limits.constraints.max_age_days`. It is
  still attached by `plan`; `renew` or `retire` clears the finding.

## Output and exit codes

| Exit | `add`, `renew`, `retire` | `list`, `match` | `check` | `plan` |
|---|---|---|---|---|
| 0 | appended | printed, including an empty result | no finding | as today |
| 1 | refused: the evidence does not hold, or the id is not active | | findings | as today |
| 2 | usage; a duplicate id; a glob that does not compile; a file that fails its schema | the same; `list` with an id that names no constraint | the same | a constraints file that fails its schema |
| 3 | a `v` other than 1 | the same | the same | the same |

## Numbers

- The default file has no `platforms` block. With no `--touch`, every active constraint is a
  candidate for `spec` (plan lines only, since it has `plan_task: false`) and for the `implement`
  task, so the cap is the only limit: 12 active constraints give 10 in the brief and 2 ids on a
  `constraints-more` line, for `spec` and for `implement` alike, and the same 2 in
  `constraints_more` on the `implement` board entry. The `constraints-more` line has no cap of its
  own: it holds one id for each candidate past the tenth. A new project has 0 constraints, and its
  plan output is unchanged.
- The cap bounds a brief at 10 × 300 = 3,000 characters of constraint text.
- A run-sourced constraint needs one completed run record. That bar is one run, on purpose low:
  what limits the list is the person who writes the line and the cap, not the evidence rule.
- A review-sourced constraint, under the example policy in `references/garden.md`
  (`review_category: {min_runs_with: 5, min_runs: 10}`, `window: 30`), cannot exist before the
  tenth run that has a review stage, and needs the category in 5 of the last 30. The 6 of 17 row
  in that page's sample output qualifies; 4 of 30 does not. The tool ships no policy, so without
  one `--from-review` exits 2.
- `max_age_days: 180` produces no stale finding in a file's first 180 days.
- Caps: 40 characters an id, 300 a text, 8 globs a constraint, 200 characters a retire reason.

## Upgrade and compatibility

- `schema/factory.v2.schema.json` gains the optional stage key `constraints` and the optional block
  `limits.constraints`. `limits` rejects unknown keys, so a `factory.yml` that sets the block fails
  `validate` on 0.4.12. The version 1 schema takes neither key.
- A project that adds no constraints file and sets neither key sees no change in `plan`,
  `validate`, `render` or `next`. `render` does not print the stage key.
- `next start` pins `factory.yml` by hash and does not pin the constraints file. A constraint
  merged during a run reaches the next `plan`, not the tasks already queued.

## Tests

- `add`: a completed run is accepted; a failed, aborted and status-less record are each refused;
  a category that is and is not a finding under a fixture policy; a duplicate id; a bad glob.
- `retire` and `renew`: an unknown or retired id exits 1; the file only grows.
- Matching: path against glob, the overlapping and disjoint glob pairs above, and the pair that
  overlaps by rule though no file matches both.
- `plan`: no file gives byte-identical output and board file on every existing fixture; `--touch`
  narrows; a per-platform task keeps only its platform's constraints on a two-platform fixture
  (`alpha`, `beta`); at the cap there is no `constraints-more` line, and one past it the id cut is
  on that line and in `constraints_more`; an unmarked stage gets none; a marked stage with
  `plan_task: false` gets a `constraints` line, a `constraints-more` line with the ids the cap cut,
  and no board entry.
- `check`: each of the three findings, and a clean file.
- `validate`: the default file passes `--strict` with the new keys.

## Docs

`references/constraints.md` (new) covers the file, the commands and the matching rule. `SKILL.md`
gains one rule, "Constraints", with the brief recipe and the two slice lines. `docs/cli.md` lists
the command, `plan --constraints` and `--touch`, the stage key and `limits.constraints`.

## Acceptance

```sh
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-constraints.md --header-only
claude plugin validate .
```

## Open decisions

1. The store. Default: a tracked `constraints.jsonl` beside `factory.yml`, with the costs listed
   under "The file". The other choice is a `constraint` event in the ramp log: it gets the log's
   lock and stays out of review, and it is local to one state directory.
2. Which briefs. Default: a stage key, `constraints: true`. The other choice lets each constraint
   name its stages, which needs no `factory.yml` key and breaks when a stage is renamed.
3. No narrowing input. Default: with no `--touch` and no `platforms.paths`, every active
   constraint is a candidate and the cap decides. The other choice attaches none without
   `--touch`, which keeps briefs short and hides the lessons from the spec stage, where the paths
   are not known yet.
4. Stale constraints. Default: still attached, and `check` exits 1. The other choice stops
   attaching them, which lets a lesson lapse without anyone deciding it should.
5. A path on review findings. Default: not added; the person supplies the glob. The other choice
   adds an optional `paths` to `review_findings` entries, which changes the ramp-log schema and
   every reviewer's output format.

## Open questions, not solved here

- Whether "accepted" should mean more than `status: completed`, for example a run that also
  merged. The postmerge proposal opened with this one would supply that fact.
- Checking a diff against the constraints that were attached to its brief.
- Constraints across repositories. Paths are relative to one root; a project with several `repos`
  would need the repository id beside each glob.
- Turning a constraint that keeps being renewed into a check under `checks`.

## Changes after approval

None yet.
