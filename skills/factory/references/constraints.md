# Constraints

A constraint carries a lesson from one run to the next run that touches the same files. It is one
line of text a worker can follow, the path globs it applies to, and the evidence behind it. `bin/factory
plan` attaches the matching ones to the briefs of marked stages. Nothing enforces a constraint: it is
text in a brief, and the review judges the diff as before.

## The file

`constraints.jsonl` sits beside `factory.yml` and is tracked, so a constraint is reviewed, merged and
reverted with the paths it describes. `--constraints FILE` names another path. Each line is one event,
checked against `schema/constraints.v1.schema.json` when it is appended and whenever the file is read:

```
{"v": 1, "kind": "constraint", "id": "beta-report-dates", "ts": "2026-03-02T10:00:00+00:00", "by": "reviewer-a",
 "text": "Format dates with the shared helper in src/beta/dates.py; do not call strftime.",
 "paths": ["src/beta/**"], "source": {"type": "run", "seq": 41}}
{"v": 1, "kind": "renew", "id": "beta-report-dates", "ts": "2026-08-20T09:00:00+00:00", "by": "reviewer-a",
 "source": {"type": "review", "category": "date-format", "runs_with": 6, "runs": 17}}
{"v": 1, "kind": "retire", "id": "beta-report-dates", "ts": "2026-11-01T12:00:00+00:00", "by": "reviewer-b",
 "reason": "helper removed"}
```

Each event sits on one line in the file; the example wraps them for reading. Lines end at `\n`, and
no field may hold a character that ends a line (`\n`, `\r`, U+2028, U+2029, U+0085 and the other
characters Python's `str.splitlines()` splits on), and every field is valid UTF-8, so argument bytes
that do not decode are refused too. `add`, `renew` and `retire` refuse such a field and write nothing,
and the reader exits 2 on one.

- `id`: lowercase letters, digits and `-`, at most 40 characters, starting with a letter or digit, and
  unique among `constraint` events. A retired id is not reused.
- `text`: one line of at most 300 characters.
- `paths`: 1 to 8 globs in the dialect of [`derive.md`](derive.md). A glob is relative, with no
  leading `/` and no `..`.
- `reason` (on `retire`): one line of at most 200 characters.

A constraint is active from its event until a `retire`. Its age counts from its latest `constraint` or
`renew` event. No line is rewritten: `renew` and `retire` append. When two branches both append, git
reports a conflict at the end of the file; keep both lines.

## Evidence

The text and the paths always come from a person; the tool checks only that each glob can match a
path. `add` and `renew` also need one of:

- `--from-run SEQ`: a run record in the ramp log whose `status` is `completed` and whose `project` is
  the config's. A failed or aborted run, a record with no status, or a task record exits 1.
- `--from-review CATEGORY --policy FILE`: the garden's `review/<CATEGORY>` row is a finding under that
  policy now (see [`garden.md`](garden.md)). Its two counts go into `source`. Without `--policy` this
  exits 2; the tool ships no policy.

The evidence rule is a low bar on purpose. What keeps the list short is the person writing each line
and the cap on each brief.

## Commands

```
factory constraints add --id ID --text TEXT --paths GLOB [GLOB ...] --by NAME
                        (--from-run SEQ | --from-review CATEGORY --policy FILE) [--state-dir DIR]
factory constraints renew ID --by NAME (--from-run SEQ | --from-review CATEGORY --policy FILE)
factory constraints retire ID --by NAME --reason TEXT
factory constraints list [ID ...] [--all] [--json]
factory constraints match --paths P [P ...] [--json]
factory constraints check [--root DIR]
```

Every command also takes `--constraints FILE` and `--config PATH`. `list` prints `id (paths) text`
for each active constraint, the retired ones too with `--all`, or the ids named. `match` prints the
active constraints whose globs can overlap the inputs, in the order `plan` uses.

| Exit | `add`, `renew`, `retire` | `list`, `match` | `check` | `plan` |
|---|---|---|---|---|
| 0 | appended | printed, an empty result included | no finding | as before |
| 1 | refused: the evidence does not hold, or the id is not active | | findings | |
| 2 | usage, a duplicate id, a glob that cannot match a path, a line that fails the schema | the same; `list` with an unknown id | the same | a constraints file that fails its schema |
| 3 | a `v` other than 1 | the same | the same | the same |

A file named with `--constraints` must exist, except for `add`, which creates it. The default file may
be absent; it reads as empty.

## Matching and order

An input with no wildcard is a path, and matches a glob when the glob matches it. Two globs overlap
when one literal prefix (the leading segments with no wildcard) is a segment-wise prefix of the other:
`src/beta/**` and `src/beta/reports/*.py` overlap, `src/alpha/**` and `src/beta/**` do not. The test
errs toward showing: `src/beta/**/*.py` and `src/beta/**/*.md` overlap, though no file matches both.
A constraint shown where it does not apply costs one line of a brief; one withheld costs the failure
it was written after.

Matches are ordered by the longest literal prefix among the constraint's globs, then newest first by
age, so the most specific constraint comes first whatever the inputs.

## In `plan`

A stage marked `constraints: true` gets one list when the plan keeps it, or one per platform for a
per-platform stage when platforms are given. For each list:

1. The candidates are the active constraints that match `--touch`, or all of them without `--touch`.
2. A per-platform task whose platform has `platforms.paths` keeps the candidates that overlap them.
3. The candidates are ordered as above and cut at `limits.constraints.per_brief`.

With `per_brief: 2` and four active constraints, three of which overlap the `beta` paths:

```
constraints: spec beta-report-dates, shared-ids
constraints-more: spec alpha-cache-keys, beta-tz-names
constraints: implement-alpha shared-ids, alpha-cache-keys
constraints: implement-beta beta-report-dates, shared-ids
constraints-more: implement-beta beta-tz-names
constraints-file: constraints.jsonl 3f9c2a71d0be
```

`constraints-more` names every id the cap left out. A stage with a board entry also gets
`"constraints": [{"id", "text", "paths"}]` on it, and `"constraints_more"` with the same ids as the
`constraints-more` line. A stage with `plan_task: false` has no board entry, so its brief takes the
text from `factory constraints list ID ...`. The `constraints-file` line gives the file and the first
12 hex digits of its sha256. With no file, `plan` prints and writes what it did before.

`next start` pins `factory.yml` and not the constraints file: a constraint merged during a run reaches
the next `plan`, not the tasks already queued.

## `check`

`factory constraints check` exits 1 with one finding per problem:

- `[constraint-broad]`: a glob with no literal prefix, such as `**/*.py`, which overlaps every input.
- `[constraint-stale]`: an active constraint older than `limits.constraints.max_age_days`. `plan` still
  attaches it; `renew` or `retire` clears the finding.
- `[constraint-dead]`: with `--root`, a glob that matches no file under it.
