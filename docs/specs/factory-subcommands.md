# Spec: `factory preflight` and `factory derive`

## GOAL

Two things an orchestrator does by reading are done by `bin/factory` instead. Before a review
runs, the tool says whether the spec opens with its four header sections and whether each review
check has the input it is decided from. Once a diff exists, the tool reads the changed-file list
and raises the facts that the diff proves.

## DONE MEANS

- `factory preflight SPEC --header-only` exits 0 on `docs/specs/factory-garden.md` and on this
  file, and exits 1 on each failing form listed under Tests.
- `factory preflight SPEC` prints one line per check of the gate's stage and exits 1 when an
  input a check needs is not there.
- `factory derive` prints `--fact` lines that `factory plan` and `factory preflight` accept
  unchanged, and a glob hit raises a fact the caller passed as false.
- `factory validate --root DIR` warns on a version 2 file about a path glob that matches no file,
  and fails with `--strict`.
- Every command in Acceptance passes. For a `factory.yml` that uses none of the new keys,
  `validate` without `--root`, `plan`, `render`, `check-doc` and `migrate` print what 0.4.4
  printed, byte for byte. `validate --root` changes for one kind of existing file: a version 2
  file whose `hotspots[].paths` globs match no file gains `[glob-dead]` warnings.

## NEVER

- No key is added to `schema/factory.v1.schema.json`, and a version 1 file validates, plans,
  renders and migrates as it did in 0.4.4.
- Neither subcommand writes a file. Neither reads the network, a CI service or a board.
- `preflight` never decides whether a check passed. It reports whether the input exists.
- `derive` never prints a `false` that the caller did not pass in, and never turns a `true` into
  a `false`.
- The tool hard-codes no fact name. `grep -n 'touches_hotspot\|ui_change\|on_both_platforms'
  bin/factory` prints nothing at `c42fb3c`, and it prints nothing after both PRs.
- No policy or threshold key ships with a default. This spec adds none (see "Numbers").
- The only child processes are `git diff` and `git ls-files`, both read-only, and only in 0.4.6.
  `bin/factory` starts none today (its imports at `:17-27` have no `subprocess`).
- No git command runs in a repo marked `kind: secret` or `never: read`.
- Private project content stays out of this repo: fixtures and examples use `alpha` and `beta`.

## OWNER

Brandon McAnsh approves this spec and merges each PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| `checks[]` with `id`, `stage`, `text`, `when`, `params` | `schema/factory.v2.schema.json:199-218` | one optional property, `decided_by` |
| The review gate is the checks whose `stage` is `review` | `block_lines`, `bin/factory:650` | `preflight` selects checks the same way, by `--stage` |
| `--fact NAME=true\|false`, checked against `facts` | `parse_facts`, `bin/factory:875`; flag at `:2826` | reused by both subcommands, unchanged |
| A check or gate applies when its `when` matches | `matches`, `bin/factory:591` | reused |
| Commands that need a valid config refuse an invalid one with exit 1 | `load_valid`, `bin/factory:570` | reused |
| `hotspots[].paths`, platform id mapped to globs | `schema/factory.v2.schema.json:225-234` | read by `derive` and by the dead-glob check; shape unchanged |
| Platform-keyed maps checked against `platforms.order` | `[platform]`, `bin/factory:499-508` | covers `platforms.paths` too |
| `validate --root` checks that hotspot vector files exist | `[vector-missing]`, `bin/factory:435-438` | the dead-glob check sits beside it |
| Warnings fail only with `--strict` | `validate_file`, `bin/factory:558-560` | reused; no new code path |
| Checks that version 1 files never get | `v2_checks`, `bin/factory:461` | every new check goes here |
| Fact declared as a string or as `{description, default}` | `schema/factory.v2.schema.json:275-294`; `declared_facts`, `bin/factory:868` | the object form gains `derive` |

Nothing in the tool matches a path against a glob today: `hotspots[].paths` is validated for
shape and platform keys only. The glob matcher in section 3 is new.

## Build order

Two PRs, stacked on GitHub #7 (`feat/factory-garden-gaps`, version 0.4.4, head `c42fb3c`). The
request for this spec numbers them PR 5 and PR 6. GitHub already has a #5 and a #6 in this
stack, so this spec names them by version.

1. **0.4.5, branch `feat/factory-preflight`, base `feat/factory-garden-gaps`.** `decided_by` on a
   check, and `factory preflight` with the spec header lint.
2. **0.4.6, branch `feat/factory-derive`, base `feat/factory-preflight`.** The glob matcher, the
   two schema homes for globs, `factory derive`, and the `validate` checks.

Slices: none. Both PRs edit `bin/factory`, and `derive` prints facts that `preflight` consumes,
so the pieces are not independent. One implementer, two PRs.

## Owned paths

**0.4.5**

- `bin/factory`: the usage line in the module docstring (`:4-10`), the `preflight` parser in
  `build_parser` (`:2787`), `cmd_preflight` and the header lint, the dispatch in `main`.
- `schema/factory.v2.schema.json`: `$defs/check.properties.decided_by` only.
- `skills/factory/references/factory.default.yml`: one `decided_by` line on each of the five
  checks (`:118-135`).
- `skills/factory/references/preflight.md` (new), `skills/factory/SKILL.md` (the "Four lines open
  the spec" and "Review gate" bullets only).
- `tests/test_preflight.py` (new), `tests/fixtures/specs/` (new), `tests/fixtures/v044/` (new).
- `tests/test_migrate.py` (the line filter at `:46` only), `tests/test_review_fixes.py` (the
  subcommand tuple at `:182` only).
- `README.md`, `.claude-plugin/plugin.json` (`version` only).

**0.4.6**

- `bin/factory`: the usage line, the `derive` parser, `cmd_derive`, the glob matcher, the
  changed-file readers, the new blocks in `v2_checks`, the `--root` help text at `:2793`.
- `schema/factory.v2.schema.json`: `$defs/globs` (new), `platforms.properties.paths`, and `derive`
  on the object form of a fact.
- `skills/factory/references/derive.md` (new), `skills/factory/SKILL.md` (one sentence in the
  "Verify before review before PR" bullet).
- `tests/test_derive.py` (new), `tests/fixtures/v2/derive.yml` (new).
- `tests/test_review_fixes.py` (the subcommand tuple only).
- `README.md`, `.claude-plugin/plugin.json` (`version` only).

Not touched by either PR: `schema/factory.v1.schema.json`, `tests/fixtures/v1/`,
`tests/fixtures/multi.yml`, `tests/fixtures/ramp-v040/`, the scorecard and garden code and their
schemas. 0.4.6 does not touch `factory.default.yml` (open decision 14).

## 1. `decided_by` on a check (0.4.5)

`$defs/check` gains one optional property:

```json
"decided_by": { "enum": ["evidence", "diff", "reviewer"] }
```

| Value | The check is decided from | Input `preflight` requires |
|---|---|---|
| `evidence` | a file the worker attaches: a test or build log, CI conclusions saved to a file, a screenshot | `--input CHECK=PATH`, a regular file larger than 0 bytes |
| `diff` | the list of changed files | `--files FILE`, a regular file |
| `reviewer` | a reviewer reading the diff against the spec | the spec, with a header that passes the lint |
| absent | not declared | nothing; reported as `undeclared` |

Each value names one kind of input, so declaring how a check is decided also declares what the
gate needs before it runs. There is no separate `inputs` key.

The field is a schema property and not an `x-` key because `x-` keys are the ones the tool
promises to ignore (`tests/test_v2.py:173`, `test_x_keys_reach_no_output`); a subcommand that read
`x-decided-by` would break that promise. `x-` keys on a check stay allowed and ignored.

Nothing but `preflight` reads the field. `render` prints a check's `text` only (`:650`),
`build_plan` (`:910`) never reads `checks`, and `validate` adds no semantic check for it, so a
file gains no output by adding it and loses none by leaving it out.

The shipped default declares it on all five checks:

| Check | `decided_by` |
|---|---|
| `tests-pass` | `evidence` |
| `build-clean` | `evidence` |
| `ui-exercised` | `evidence` |
| `owned-paths` | `diff` |
| `never-and-done` | `reviewer` |

`tests/test_migrate.py:43-47` asserts that the default equals the migrated version 1 default once
`on_fail: implement` lines are removed. Its filter also removes lines whose stripped text starts
with `decided_by: `. The version 1 default cannot carry the key and is not edited.

## 2. `factory preflight` (0.4.5)

```
factory preflight SPEC [--header-only] [--config PATH] [--stage ID] [--fact NAME=true|false ...]
                       [--input CHECK=PATH ...] [--files FILE] [--strict] [--json]
```

`SPEC` is one markdown file. `--config` is found as `plan` finds it. `--stage` defaults to
`review`, the id `render` hard-codes for the `review-gate` block (`:650`). `--fact` is parsed by
`parse_facts`, so an undeclared fact exits 2 as it does in `plan`.

### Spec header lint

The four labels are `GOAL`, `DONE MEANS`, `NEVER` and `OWNER`, in that order, in capitals.
A label is written in one of three forms, and a file may mix them:

| Form | Example | Section content |
|---|---|---|
| heading | `## GOAL` (any level; a trailing colon is allowed) | the lines below it |
| label line | `GOAL: one sentence` | the rest of the line and the lines below it |
| column | `GOAL        one sentence` (two or more spaces, or a tab) | the same |

The scan, top to bottom:

1. YAML front matter (`---` on line 1 to the next `---`) is skipped.
2. A line inside a fenced code block is never a label or a heading.
3. Before `GOAL`, only blank lines and at most one level-1 heading (the title) may appear.
4. Each later label must be the next label found. A section's content runs to the next label.
   `OWNER`'s content runs to the next heading or the end of the file.
5. Until `OWNER` is found, a heading that is not the expected label is a finding. So is one of the
   four labels out of turn, a repeat included.
6. A section with no non-blank character is a finding.

The scan stops at the first line that breaks rules 3 to 5 and reports that line. A file that ends
early reports each label it did not find. Findings, each tagged `[spec-header]`:

```
SPEC: error: [spec-header] line 3: expected GOAL, found "This spec covers"
SPEC: error: [spec-header] line 9: expected DONE MEANS, found heading "Background"
SPEC: error: [spec-header] line 9: expected DONE MEANS, found NEVER
SPEC: error: [spec-header] line 5: found heading "Goal"; write GOAL
SPEC: error: [spec-header] NEVER is empty
SPEC: error: [spec-header] OWNER is missing
```

Not accepted: another case (`Goal`), a bold label (`**GOAL:**`), a label inside a longer heading
(`## Goal and scope`), a label followed by one space and no colon.

`docs/specs/factory-garden.md` passes in label-line form after its title, and this file passes in
heading form. Both are acceptance commands.

With `--header-only` the command runs the lint and stops. It reads no config, and any of
`--config`, `--stage`, `--fact`, `--input`, `--files` or `--strict` beside it exits 2.

### Gate inputs

Without `--header-only`, after the lint:

1. Load the config with `load_valid`.
2. Take the checks whose `stage` equals `--stage`, in file order. An unknown stage id exits 2.
3. A check whose `when` does not match the facts is `not-applicable` and needs nothing.
4. Each remaining check gets a status from its `decided_by`:

| `decided_by` | `ok` when | otherwise |
|---|---|---|
| `evidence` | `--input ID=PATH` was given and `PATH` is a regular file larger than 0 bytes | `missing`, `[input-missing]` |
| `diff` | `--files FILE` was given and `FILE` is a regular file | `missing`, `[input-missing]` |
| `reviewer` | the header lint passed | `missing`, `[input-missing]` |
| absent | never | `undeclared`, a `[undeclared]` warning |

`--input` naming a check id that is not in the file exits 2, as does an `--input` without `=`.
An input for a check that is not applicable, or not decided by `evidence`, is ignored.
`--files` is a path, not `-`: the command checks that the list exists and does not read it.

### Output and exit codes

Stdout carries one line for the spec and one per check. Findings and warnings go to stderr in the
shape `validate` uses (`:551-560`).

```
docs/specs/thing.md: header ok
check tests-pass: evidence ok (out/tests.txt)
check build-clean: evidence missing
check ui-exercised: not applicable (when ui_change=true)
check owned-paths: diff ok (out/files.txt)
check never-and-done: reviewer ok (spec header)
```

```
factory.yml: error: [input-missing] check build-clean is decided by evidence; pass --input build-clean=PATH
factory.yml: 1 finding(s)
```

When nothing is missing the last stdout line is
`preflight: ok (5 checks at review, 0 warning(s))`.

`--json` prints one object on stdout and no finding lines on stderr:

```json
{
  "ok": false,
  "spec": {"path": "docs/specs/thing.md", "ok": true,
           "forms": {"GOAL": "heading", "DONE MEANS": "heading", "NEVER": "label", "OWNER": "label"},
           "findings": []},
  "stage": "review",
  "checks": [
    {"id": "tests-pass", "decided_by": "evidence", "status": "ok", "input": "out/tests.txt"},
    {"id": "build-clean", "decided_by": "evidence", "status": "missing", "input": null},
    {"id": "ui-exercised", "decided_by": "evidence", "status": "not-applicable", "input": null}
  ],
  "warnings": []
}
```

`status` is one of `ok`, `missing`, `undeclared`, `not-applicable`. With `--header-only` the
object holds `ok` and `spec` only.

| Exit | When |
|---|---|
| 0 | the header passes and no applicable check is `missing`; `undeclared` checks only warn |
| 1 | a `[spec-header]` or `[input-missing]` finding; the config does not validate; a warning with `--strict` |
| 2 | `SPEC` or the config cannot be read; unknown `--stage`; bad `--input` or `--fact`; `--header-only` beside a gate flag |
| 3 | the config has an unsupported `version` |

A version 1 config is read. Its checks cannot carry `decided_by`, so each applicable one is
`undeclared`.

`preflight` is not part of `validate` or `plan`. `validate` reads `factory.yml` and nothing about
one task, and `plan` runs before the spec exists.

## 3. Path globs (0.4.6)

### Dialect

Named here "factory path globs". A glob and a path are POSIX strings relative to the root, the
directory that `validate --root` names. A match covers the whole path and is case-sensitive on
every OS, because git paths are.

| Pattern | Matches |
|---|---|
| `*` | any run of characters within one segment, the empty run and a leading dot included |
| `?` | one character other than `/` |
| `[abc]`, `[a-z]`, `[!abc]` | one character other than `/` |
| `**` as a whole segment | zero or more whole segments |
| `**` inside a segment (`a/**.kt`) | the same as `*` |
| a trailing `/` (`alpha-app/src/ui/`) | the same as `alpha-app/src/ui/**` |
| a leading `./` | dropped, from the glob and from the path |
| a leading `/`, or a `..` segment | nothing |
| `{a,b}`, a leading `!`, `\` | no meaning; the characters are literal |

No glob is a syntax error. One that can match nothing is reported as dead under `validate --root`
(section 5), which keeps `validate` without `--root` unchanged for a file that already has
`hotspots[].paths`.

The matcher is written by hand in `bin/factory`. The standard library does
not cover it on Python 3.10, the lower end of the CI matrix (`.github/workflows/check.yml`). Run
on 3.10: `fnmatch.fnmatchcase("a/b/c.kt", "a/*.kt")` is `True`, so `*` crosses `/`;
`PurePosixPath("a/x/y/c.kt").match("a/**/c.kt")` is `False`; `PurePosixPath("x/a/b.kt")
.match("a/*.kt")` is `True`, so `match` is anchored on the right only; `PurePath.full_match` and
`glob.translate` do not exist.

Vectors, used as a table-driven test:

| Glob | Path | Match |
|---|---|---|
| `alpha-app/src/parser/**` | `alpha-app/src/parser/lex.kt` | yes |
| `alpha-app/src/parser/**` | `alpha-app/src/parser/a/b/lex.kt` | yes |
| `alpha-app/src/parser/**` | `alpha-app/src/parser` | no |
| `alpha-app/src/parser/` | `alpha-app/src/parser/lex.kt` | yes |
| `alpha-app/src/*.kt` | `alpha-app/src/a.kt` | yes |
| `alpha-app/src/*.kt` | `alpha-app/src/ui/a.kt` | no |
| `alpha-app/**/*.kt` | `alpha-app/a.kt` | yes |
| `**/Parser.swift` | `Parser.swift` | yes |
| `**/Parser.swift` | `beta-app/Sources/Parser.swift` | yes |
| `src/*.kt` | `alpha-app/src/a.kt` | no |
| `./alpha-app/*.md` | `alpha-app/README.md` | yes |
| `alpha-app/README.md` | `alpha-app/readme.md` | no (case) |
| `alpha-app/*` | `alpha-app/.env` | yes |
| `alpha-app/**.kt` | `alpha-app/src/a.kt` | no |
| `/alpha-app/**` | `alpha-app/a.kt` | no |
| `alpha-app/../beta-app/**` | `beta-app/a.kt` | no |
| `alpha-app/{a,b}.kt` | `alpha-app/a.kt` | no |

### Schema homes

Three facts are derived, and each needs something different from the schema.

**A fact binds itself to a rule.** The object form of a fact (`schema/factory.v2.schema.json:282-291`)
gains `derive`, with exactly one of two keys:

```json
"derive": {
  "type": "object",
  "properties": {
    "from": { "enum": ["hotspots", "platforms"] },
    "paths": { "$ref": "#/$defs/globs" }
  },
  "patternProperties": { "^x-": {} },
  "additionalProperties": false
}
```

`$defs/globs` is `{"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1}`,
the item shape `hotspots[].paths` already uses.

| Rule | True when |
|---|---|
| `derive: {paths: [...]}` | a changed file matches one of the globs |
| `derive: {from: hotspots}` | a changed file matches a glob under any `hotspots[].paths` |
| `derive: {from: platforms}` | changed files match `platforms.paths` globs of more than one platform |

**`platforms` says which paths belong to a platform.** `platforms` (`:260-274`) gains `paths`, a
map of platform id to globs with the shape of `hotspots[].paths`, `x-` keys allowed.

```yaml
platforms:
  order: [alpha, beta]
  paths:
    alpha: ["alpha-app/**"]
    beta: ["beta-app/**"]

facts:
  touches_hotspot:
    description: The diff touches a hotspot path.
    derive: {from: hotspots}
  ui_change:
    description: The diff changes something a user sees.
    derive: {paths: ["alpha-app/src/ui/**", "beta-app/Sources/Screens/**"]}
  on_both_platforms:
    description: The diff changes code on more than one platform.
    derive: {from: platforms}
```

Why these homes and not the others:

- **On the fact, not a top-level `derive` map.** A top-level map would be keyed by fact name, the
  one kind of map where the schema refuses `x-` keys (`:5`), and it would need its own check that
  each key is a declared fact. On the fact, the rule cannot name an undeclared fact.
- **Not by fact name in the tool.** The tool names no fact today, and the shipped default
  declares only `ui_change` of the three (`factory.default.yml:16-20`).
- **`platforms.paths`, not `repos[].platform`.** A repo row has one `platform`
  (`:30-43`), so a single repo that holds two platforms could not say which paths are which, and
  a README edit in an app repo would count as platform code.
- **A flat list for `derive.paths`, not a platform-keyed map.** The default config has no
  `platforms` key, and a fact is one boolean, so the platform adds nothing to the result.

Globs are anchored at the root, the way `tests/fixtures/multi.yml:99` already writes them
(`alpha-app/src/parser/**` for the repo whose `path` is `alpha-app`).

## 4. `factory derive` (0.4.6)

```
factory derive (--base REF | --repo ID=REF ... | --files FILE) [--root DIR] [--config PATH]
               [--fact NAME=true|false ...] [--json]
```

Exactly one input mode is required. `--root` defaults to the current directory and is used by the
two git modes only.

### Changed files

| Mode | Changed files |
|---|---|
| `--base REF` | `git -C ROOT diff --relative --name-only -z --no-renames REF...HEAD` |
| `--repo ID=REF`, repeatable | the same command in `ROOT/<repos[ID].path>`, each path prefixed with that `path` |
| `--files FILE`, or `-` for stdin | one root-relative path per line; split on NUL instead when the input holds a NUL byte |

- `REF...HEAD` compares the merge base with `HEAD`: what the branch changed, committed. Changes
  in the working tree are not read.
- `--no-renames` lists a rename as its old path and its new path, so a file moved out of a hotspot
  still counts. With rename detection on, `--name-only` prints the new path only.
- A deleted file is listed and counts.
- `-z` avoids git's quoting of unusual paths.
- `--repo` is how two app repos enter one call, which `on_both_platforms` needs. `ID` is the text
  before the first `=`. An id not in `repos`, or a repo with `kind: secret` or `never: read`,
  exits 2. A repo whose `path` is `.` gets no prefix.
- For `--files`, a caller in an app repo adds the prefix itself:
  `git diff --name-only --no-renames -z --line-prefix=alpha-app/ main...HEAD`.
- In both git modes, a path under the `path` of a repo with `kind: secret` or `never: read` is
  dropped from the list.
- An absolute path or a `..` segment in `--files` exits 2 and names the line.
- A git command that fails exits 2 with git's message. An empty list is valid.

### Composition

`plan` keeps the last value of a repeated `--fact` (`parse_facts`, `:883`), so passing the
caller's facts and the derived ones side by side would let argument order decide. `derive` takes
the caller's facts itself and prints one merged set. The caller passes `plan` that set and
nothing else.

| The caller passed | The rule | Printed | `source` |
|---|---|---|---|
| `NAME=true` | any, or no rule | `--fact NAME=true` | `explicit` |
| `NAME=false` | no hit, or no rule | `--fact NAME=false` | `explicit` |
| `NAME=false` | hit | `--fact NAME=true` | `raised` |
| nothing | hit | `--fact NAME=true` | `derived` |
| nothing | no hit | no line | `none` |
| nothing | no rule | no line | (not listed) |

The owner's two statements, made exact:

- *A glob hit can only raise a fact to true.* `derive` writes `true` or writes nothing. On no hit
  it prints no `false`, because `plan` would then lower a fact declared with `default: true`
  (`declared_facts`, `:868-872`).
- *Never lower an explicit `--fact`.* Lowering is `true` to `false`. An explicit `true` always
  comes out `true`. An explicit `false` is not protected from being raised: on a hit it comes out
  `true`, marked `raised`, with the file and the glob that did it.

A caller who disagrees with a raise edits the glob. There is no flag that makes `false` stick
(open decision 7).

### Output

Stdout, one line per fact in the order `facts` declares them:

```
--fact touches_hotspot=true
--fact ui_change=true
--fact from_written_spec=false
```

so the lines word-split into arguments in a POSIX shell. Capture them first: inside
`factory plan --ask ID $(factory derive ...)` a failed `derive` leaves the substitution empty and
`plan` runs with no facts.

```sh
facts=$(factory derive --files changed.txt --fact ui_change=false) || exit
factory plan --ask ID $facts
```

Stderr says why each fact has its value, and stdout stays clean for the capture:

```
derive: touches_hotspot=true: alpha-app/src/parser/lex.kt matches hotspots[0].paths.alpha[0] (alpha-app/src/parser/**)
derive: ui_change=true: raised from --fact ui_change=false: alpha-app/src/ui/Home.kt matches facts.ui_change.derive.paths[0] (alpha-app/src/ui/**)
derive: on_both_platforms: no match in 2 changed file(s)
```

`--json` prints one object on stdout and no `derive:` lines:

```json
{
  "files": 2,
  "args": ["--fact", "touches_hotspot=true", "--fact", "ui_change=true", "--fact", "from_written_spec=false"],
  "raised": ["ui_change"],
  "facts": {
    "touches_hotspot": {"value": true, "source": "derived", "explicit": null,
      "hits": [{"where": "hotspots[0].paths.alpha[0]", "glob": "alpha-app/src/parser/**",
                "file": "alpha-app/src/parser/lex.kt", "files": 1}]},
    "ui_change": {"value": true, "source": "raised", "explicit": false, "hits": ["..."]},
    "from_written_spec": {"value": false, "source": "explicit", "explicit": false, "hits": []},
    "on_both_platforms": {"value": null, "source": "none", "explicit": null, "hits": []}
  }
}
```

A hit is one entry per glob that matched: `file` is the first matching path in sorted order and
`files` is how many matched. For `from: platforms` the entries are the `platforms.paths` globs
that matched.

| Exit | When |
|---|---|
| 0 | the facts were printed, whether or not one was raised |
| 1 | the config does not validate (`load_valid`) |
| 2 | no input mode or more than one; bad `--fact`; unknown or unreadable `--repo`; git failed; `--files` unreadable or holding a path outside the root |
| 3 | the config has an unsupported `version` |

A version 1 config is read. It cannot hold a rule, so `derive` passes the explicit facts through.

### When it runs

`plan` first runs before any code is written, with facts the orchestrator decided by reading the
task. `derive` runs once the implement stage has a diff and before verify, with those same facts
as `--fact`. If `raised` is not empty, the orchestrator runs `plan` again with the printed set
and adds the stages and gates that the new plan has and the first one lacked. `--files` is the
input for a caller that already holds the list, not only for tests.

## 5. `validate` additions (0.4.6)

All three run on version 2 files only, from `v2_checks`.

| Tag | Severity | Needs `--root` | Fires when |
|---|---|---|---|
| `[derive]` | error | no | a `derive` holds both `from` and `paths`, or neither |
| `[derive]` | warning | no | `from: hotspots` and no hotspot has `paths`; `from: platforms` and `platforms.paths` names fewer than two platforms. Text: `can never be true` |
| `[platform]` | error | no | a `platforms.paths` key is not in `platforms.order` (the existing check, one more map) |
| `[glob-dead]` | warning | yes | a glob matches no file under the root |

`[glob-dead]` covers `hotspots[i].paths.<platform>[j]`, `platforms.paths.<platform>[j]` and
`facts.<name>.derive.paths[j]`:

```
factory.yml: warning: hotspots[0].paths.alpha[0]: [glob-dead] alpha-app/src/parser/** matches no file under .
```

It is a warning through `report.warn`, so without `--strict` the command exits 0 and with
`--strict` it exits 1 by the existing lines at `:558-560`. `[vector-missing]` beside it stays an
error.

The files a glob is tried against:

1. For each distinct `repos[].path`, except repos with `kind: secret` or `never: read`, take the
   directory `ROOT/<path>`.
2. If that directory is in a git work tree, its files are the output of
   `git -C <dir> ls-files -z`: tracked files only. Otherwise they are every regular file under
   it, not descending into `.git`. A temp directory in a test is the second case.
3. Each file is prefixed with the repo's `path`. The set is the union.

A repo whose directory is not under the root is absent, which is normal for a CI job that checks
out the orchestrator alone. A glob that matches nothing and whose leading segments equal the
`path` of an absent or excluded repo is not reported. One note per such repo goes to stderr in
the shape of the version 1 note (`:549`), and it changes neither the count nor the exit code:

```
factory.yml: note: repo beta-app (beta-app) is not under .; 2 glob(s) not checked
```

The note is printed only when a glob was left unchecked, so a file with no globs gets no new
line.

## Numbers

Neither PR adds a policy or threshold key. Two numbers are fixed in the code:

| Number | Where | What it yields |
|---|---|---|
| 0 bytes | an `evidence` input must be larger | a definition of "exists", not a tunable |
| more than one platform | `derive: {from: platforms}` | `tests/fixtures/multi.yml` declares two platforms, as does the consuming project (see References), so "more than one" and "all" pick the same diffs |

What the two PRs find on day one:

- **This repo.** The default's five checks all carry `decided_by` after 0.4.5. `docs/specs/` holds
  one spec before this one, and it passes the lint. The default has `hotspots: []` and no
  `platforms`, so `derive` has no rule to run there.
- **The fixtures.** `tests/fixtures/multi.yml` has two hotspots, one with `paths` (two globs).
- **A project that upgrades without editing its `factory.yml`.** Every applicable check prints
  `undeclared`. `derive` raises nothing and `[glob-dead]` reports nothing until the file has
  globs and a `derive` rule. The first non-zero result from 0.4.6 needs globs written in that
  project, which is work outside this repo. References has the counts for the project this was
  written for.

## What this does not do

- Decide a check. `preflight` does not read a log, a CI conclusion or a diff; it checks that the
  file is there.
- Fetch CI results or call `gh`. The caller saves them to a file and passes `--input`.
- Check the diff against owned paths or `slices.seams`.
- Change `plan`: it takes facts from `--fact` only, and still keeps the last of a repeated one.
- Change `render`: the `review-gate` block does not show `decided_by`.
- Lint a spec beyond its four header sections, or lint more than one spec per call.
- Derive a fact from file content. Only paths are read.
- Make `false` stick against a glob hit.
- Read uncommitted changes.
- Support brace expansion, negated globs or case-insensitive matching.
- Add globs to the shipped default.

## Upgrade and compatibility

- **Additive in version 2.** `checks[].decided_by`, `platforms.paths` and `facts.<name>.derive`
  are optional. A file without them validates as before.
- **Version 1.** Its schema is not edited and still refuses unknown keys
  (`additionalProperties: false` on its `check` and on the object form of a fact). Every new check
  is in `v2_checks`. `validate tests/fixtures/multi.yml --root tests/fixtures` still exits 0
  (`tests/test_validate.py:192`), although that file has globs with no files behind them.
- **`migrate`.** Unchanged. A version 1 file cannot hold the new keys, and `_v2_in_memory`
  (`:1096-1113`) copies `checks`, `facts`, `platforms` and `hotspots` through as they are.
- **`x-` keys.** Still allowed on every object that allowed them and still ignored. `derive` and
  `platforms.paths` skip `x-` keys the way `[platform]` does (`:499-508`).
- **Output for existing files.** Without the new keys, `validate` (without `--root`), `plan`,
  `render`, `check-doc`, `migrate`, `scorecard` and `garden` print what 0.4.4 printed.
- **The one change for an existing file.** In 0.4.6, `validate --root` on a version 2 file that
  already has `hotspots[].paths` can print `[glob-dead]` warnings or the note, and
  `--root --strict` can newly exit 1. That is the check working. This repo's CI runs `validate`
  without `--root`.
- **Older tools.** A 0.4.4 tool refuses a file that uses a new key, as it refuses any unknown
  key. A project pins the tool version before adding one.
- **The default file.** It gains five `decided_by` lines in 0.4.5. A project that copied the
  default earlier is not affected until it adds the lines itself.

## Acceptance

0.4.5:

```sh
python3 -m unittest tests.test_preflight.SpecHeader
python3 -m unittest tests.test_preflight.Gate
python3 -m unittest tests.test_preflight.DecidedBy
python3 -m unittest tests.test_preflight.Unchanged
python3 -m unittest tests.test_migrate tests.test_v2 tests.test_review_fixes tests.test_skill_text
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-garden.md --header-only
bin/factory preflight docs/specs/factory-subcommands.md --header-only
```

0.4.6:

```sh
python3 -m unittest tests.test_derive.Globs
python3 -m unittest tests.test_derive.Derive
python3 -m unittest tests.test_derive.ChangedFiles
python3 -m unittest tests.test_derive.ValidateGlobs
python3 -m unittest tests.test_derive.Unchanged
python3 -m unittest tests.test_validate tests.test_v2 tests.test_plan tests.test_review_fixes
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory validate skills/factory/references/factory.default.yml --root . --strict
```

Baseline: at `c42fb3c`, `python3 -m unittest discover -s tests` and `python3 -m unittest` each
print `Ran 353 tests` and `OK`. Both PRs keep those 353 passing; `tests/test_migrate.py` changes
by its filter line only.

## Tests

Write each test before the code it covers. Tests run the tool through `tests/helpers.py:run` and
build configs the way `tests/test_v2.py:17-34` does, by mutating the default in a temp dir.
AGENTS.md asks for a test per exit code a new command can return.

`tests/fixtures/specs/` holds one small file per header form. `tests/fixtures/v044/` holds
`default.yml`, a copy of `factory.default.yml` at `c42fb3c`, with `validate.txt` and `plan.txt`.
Generate the two text files with the unmodified 0.4.4 tool, run from inside that directory with
relative paths, as the first commit of the 0.4.5 PR and before any change to `bin/factory`:
`validate default.yml --strict`, and `plan --config default.yml --ask plan-or-spec`.

`tests/test_preflight.py`, class `SpecHeader` (0.4.5):

1. `test_label_lines_pass`: `GOAL: ...` lines after a title exit 0; `docs/specs/factory-garden.md`
   exits 0.
2. `test_headings_pass`: `## GOAL` to `## OWNER` exit 0; `docs/specs/factory-subcommands.md`
   exits 0.
3. `test_column_form_passes`: `GOAL        text` with no colon exits 0.
4. `test_mixed_forms_pass`: two headings and two label lines exit 0, and `--json` reports each
   form.
5. `test_front_matter_and_title_may_precede_goal`: YAML front matter and one H1 exit 0.
6. `test_text_before_goal_fails`: a paragraph before `GOAL` exits 1 with `expected GOAL`.
7. `test_missing_label_fails`: a file with no `NEVER` exits 1 and names `NEVER`.
8. `test_file_that_ends_early_names_each_missing_label`: `GOAL` alone reports the other three.
9. `test_wrong_order_fails`: `NEVER` before `DONE MEANS` exits 1 with
   `expected DONE MEANS, found NEVER`.
10. `test_other_heading_inside_the_header_fails`: `## Background` after `## GOAL` exits 1.
11. `test_lowercase_label_fails`: `## Goal` exits 1 and the message says `write GOAL`.
12. `test_bold_label_fails`: `**GOAL:** text` exits 1.
13. `test_empty_section_fails`: `## NEVER` directly above `## OWNER` exits 1 with
    `NEVER is empty`; `OWNER:` at the end of the file exits 1.
14. `test_labels_in_a_code_fence_do_not_count`: four labels inside a fence exit 1.
15. `test_header_only_reads_no_config`: `--header-only` exits 0 in a directory with no
    `factory.yml`.
16. `test_header_only_refuses_gate_flags`: `--header-only --stage review` exits 2.
17. `test_unreadable_spec_exits_2`.

Class `Gate` (0.4.5):

18. `test_every_input_present`: the default with all three kinds of input exits 0, and with
    `--strict` exits 0.
19. `test_missing_evidence_input`: no `--input tests-pass=...` exits 1 with `[input-missing]` and
    the check id; stdout has `check tests-pass: evidence missing`.
20. `test_evidence_file_absent_or_empty`: a path that does not exist exits 1, and so does a
    0-byte file.
21. `test_diff_check_needs_files`: no `--files` exits 1 naming `owned-paths`; a path that does not
    exist exits 1.
22. `test_reviewer_check_needs_the_header`: a spec that fails the lint makes `never-and-done`
    `missing` and exits 1.
23. `test_when_false_needs_no_input`: `ui-exercised` is `not applicable` without a fact and needs
    `--input` with `--fact ui_change=true`.
24. `test_stage_selects_the_checks`: a check moved to `verify` leaves the `review` run and joins
    `--stage verify`; an unknown stage exits 2.
25. `test_unknown_input_id_exits_2`, and an `--input` without `=` exits 2.
26. `test_undeclared_fact_exits_2`.
27. `test_invalid_config_exits_1`, `test_unsupported_version_exits_3`.
28. `test_json_shape`: the keys and the four `status` values above; stderr holds no finding
    lines.

Class `DecidedBy` (0.4.5):

29. `test_field_present_validates`: each of the three values passes `validate --strict`.
30. `test_unknown_value_is_a_schema_error`: `decided_by: ci` exits 1.
31. `test_field_absent_warns_in_preflight_only`: the default with every `decided_by` removed
    passes `validate --strict` with no warning; `preflight` exits 0 with one `[undeclared]`
    warning per applicable check and exits 1 with `--strict`.
32. `test_v1_refuses_the_field`: a version 1 file with `decided_by` on a check exits 1 from
    `validate`.
33. `test_v1_config_is_all_undeclared`: `preflight --config` on `tests/fixtures/v1/default.yml`
    reports every applicable check `undeclared`, the `when`-guarded one `not applicable`, and
    exits 0.
34. `test_x_key_on_a_check_is_ignored`: `x-decided-by: reviewer` validates and leaves the check
    `undeclared`.
35. `test_the_default_declares_every_check`: no check in the shipped default lacks the field.

Class `Unchanged` (0.4.5):

36. `test_v044_default_validates_as_it_did`: `validate default.yml --strict` in
    `tests/fixtures/v044/` prints `validate.txt` byte for byte, with an empty stderr.
37. `test_v044_default_plans_as_it_did`: `plan` there prints `plan.txt` byte for byte.
38. `test_field_changes_no_plan_or_render`: `plan` on the 0.4.4 default and on the new default
    print the same bytes, and `render --write` of a doc holding the `review-gate` markers writes
    the same bytes from each.
39. `test_v1_default_is_unchanged`: `validate tests/fixtures/v1/default.yml --strict` prints
    `ok (8 stages, 0 warning(s))` and only the version 1 note on stderr; `migrate` on it and on
    `tests/fixtures/v1/gates-shapes.yml` prints what the existing tests expect.
40. `test_ramp_v040_status_is_unchanged`: `scorecard status --json` on a copy of
    `tests/fixtures/ramp-v040/` still equals its `status.json`.

`tests/test_migrate.py`: `test_the_shipped_default_is_the_v1_default_migrated_plus_on_fail` passes
with the widened filter. `tests/test_review_fixes.py`: `preflight` joins the subcommand tuple, and
the docstring-flags test at `:185-193` then checks every flag on the new usage line.

`tests/test_derive.py`, class `Globs` (0.4.6):

41. `test_vectors`: every row of the vector table in section 3, as subtests.
42. `test_translation_is_whole_path`: a glob matches neither a longer path that ends with it nor
    one that starts with it.

Class `Derive` (0.4.6), on `tests/fixtures/v2/derive.yml` with `--files`:

43. `test_hit_raises_an_absent_fact`: a parser path prints `--fact touches_hotspot=true`, source
    `derived`.
44. `test_no_hit_prints_no_line`: a README path prints no line for the three facts; `--json` has
    `value: null`, `source: none`.
45. `test_no_hit_never_prints_false`: with `default: true` on a derived fact and no hit, stdout
    has no line for it.
46. `test_explicit_true_stays_true_without_a_hit`: source `explicit`.
47. `test_explicit_false_stays_false_without_a_hit`: `--fact ui_change=false` comes out
    `--fact ui_change=false`.
48. `test_explicit_false_is_raised_by_a_hit`: comes out `--fact ui_change=true`; stderr has
    `raised from --fact ui_change=false` with the file and the glob; `--json` lists it in `raised`.
49. `test_fact_without_a_rule_passes_through`: `--fact from_written_spec=false` is printed as
    given; with no `--fact` there is no line.
50. `test_platforms_rule_needs_two_platforms`: files under `alpha-app/` alone do not raise
    `on_both_platforms`; one under each does.
51. `test_hotspot_rule_reads_every_platform_and_skips_x_keys`.
52. `test_output_feeds_plan`: the printed arguments, passed to `plan` as they are, add the stage
    that a trigger on the raised fact adds; `plan` with the caller's `false` alone lacks it.
53. `test_output_feeds_preflight`: the same arguments make a `when`-guarded check applicable.
54. `test_lines_follow_facts_order`, `test_json_shape`.
55. `test_no_rules_at_all`: the shipped default prints only the explicit facts and exits 0.
56. `test_v1_config_passes_explicit_facts_through`: `tests/fixtures/multi.yml` exits 0 and derives
    nothing, although it has hotspot paths.
57. `test_undeclared_fact_exits_2`, `test_invalid_config_exits_1`,
    `test_unsupported_version_exits_3`, `test_input_mode_is_required_and_single`.

Class `ChangedFiles` (0.4.6), in temp git repos made by the test:

58. `test_files_from_stdin_and_nul_separated`.
59. `test_files_refuses_paths_outside_the_root`: `/abs` and `../x` exit 2 and name the line.
60. `test_empty_list_is_valid`: exits 0 and raises nothing.
61. `test_base_reads_committed_changes_since_the_merge_base`: a commit on the branch is listed, a
    later commit on the base is not, an uncommitted edit is not.
62. `test_rename_counts_at_both_paths`: a file moved out of a hotspot directory still raises.
63. `test_deleted_file_counts`.
64. `test_repo_prefixes_with_the_repo_path`: two repos passed with `--repo` raise
    `on_both_platforms`; one does not.
65. `test_unknown_or_unreadable_repo_exits_2`: an id not in `repos`, `kind: secret`, `never: read`.
66. `test_bad_ref_exits_2`, `test_root_outside_a_repo_exits_2`.

Class `ValidateGlobs` (0.4.6):

67. `test_derive_needs_exactly_one_of_from_and_paths`: both, and neither, exit 1 with `[derive]`.
68. `test_rule_that_can_never_be_true_warns`: `from: hotspots` with no hotspot paths, and
    `from: platforms` with one platform in `platforms.paths`, warn and fail `--strict`.
69. `test_platforms_paths_key_must_be_declared`: `[platform]` error; an `x-` key is skipped.
70. `test_dead_glob_warns_under_root`: a glob with no file exits 0 with one `[glob-dead]` warning
    naming the field and the glob.
71. `test_dead_glob_fails_strict`: the same run with `--strict` exits 1.
72. `test_live_glob_is_silent`: creating one matching file removes the warning.
73. `test_no_root_no_glob_check`: without `--root` there is no `[glob-dead]`.
74. `test_each_glob_home_is_checked`: `hotspots[].paths`, `platforms.paths`, `derive.paths`.
75. `test_tracked_files_only_in_a_git_root`: an untracked file does not keep a glob alive; the
    same file in a directory outside any repo does.
76. `test_absent_repo_is_a_note`: with `beta-app/` missing, its globs give one note, no warning,
    exit 0 with `--strict`.
77. `test_secret_and_never_read_repos_are_not_listed`.
78. `test_v1_gets_no_glob_check`: `validate tests/fixtures/multi.yml --root tests/fixtures` exits
    0 with no `[glob-dead]` and no note.

Class `Unchanged` (0.4.6):

79. `test_v044_default_validates_and_plans_as_it_did`: tests 36 and 37 again, plus
    `validate default.yml --root . --strict` with the same stdout.
80. `test_v2_fixture_is_unchanged`: `validate tests/fixtures/v2/gates-shapes.yml` prints the same
    bytes with and without `--root tests/fixtures`.
81. `test_ramp_v040_status_is_unchanged`: as test 40.

`tests/test_review_fixes.py`: `derive` joins the subcommand tuple.

## Docs

- `README.md`: the two usage lines, a row each for `preflight` and `derive` in the tool table,
  the `validate` row (dead globs under `--root`), the Layout line for `bin/factory`, and the
  `Version` line.
- `skills/factory/references/preflight.md` (0.4.5): the header forms, the three `decided_by`
  values, one worked command.
- `skills/factory/references/derive.md` (0.4.6): the glob dialect table, the three rules, the
  composition table, the `--line-prefix` recipe, when to run it.
- `skills/factory/SKILL.md`: the "Four lines open the spec" bullet names
  `factory preflight SPEC --header-only`; the "Review gate" bullet says to run `factory preflight`
  before dispatching the reviewer; the "Verify before review before PR" bullet says to run
  `factory derive` on the diff and plan again when a fact is raised. No project names.
- Module docstring in `bin/factory`: one usage line per subcommand.

## File pointers

| What | Where |
|---|---|
| Usage lines the docs test reads | `bin/factory:4-10`; `tests/test_review_fixes.py:180-193` |
| Exit code constants | `bin/factory:40` |
| `Report.warn` and `Report.error` | `bin/factory:176` |
| Hotspot checks, `[vector-missing]` | `bin/factory:423-438` |
| `v2_checks` and where it is called | `bin/factory:461`, `:457-458` |
| `[platform]` | `bin/factory:499-508` |
| Warning, error and `--strict` output | `bin/factory:546-562` |
| `load_valid`, `matches` | `bin/factory:570`, `:591` |
| The `review-gate` block | `bin/factory:650` |
| `declared_facts`, `parse_facts` | `bin/factory:868`, `:875` |
| `build_plan`, `cmd_plan` | `bin/factory:910`, `:1036` |
| `_v2_in_memory` | `bin/factory:1096-1113` |
| `build_parser`, `--root`, `--fact`, `main` | `bin/factory:2787`, `:2793`, `:2826`, `:2896` |
| `$defs/repo`, `$defs/check`, `$defs/hotspot` | `schema/factory.v2.schema.json:30-43`, `:199-218`, `:219-244` |
| `platforms`, `facts` | `schema/factory.v2.schema.json:260-274`, `:275-294` |
| The default's facts, checks, hotspots | `skills/factory/references/factory.default.yml:16-20`, `:118-135`, `:140` |
| A hotspot with root-anchored globs | `tests/fixtures/multi.yml:96-101` |
| The default-equals-migrated test | `tests/test_migrate.py:43-47` |
| Version 1 output pinned | `tests/test_v2.py:217` |
| `--root` and vectors test | `tests/test_validate.py:192` |

## Open decisions

Each has a default the implementer follows unless the owner says otherwise.

1. **The field is `decided_by` with three values.** Default: `evidence`, `diff`, `reviewer`. The
   other choice splits `evidence` into `ci` and `artifact`; no subcommand treats a CI result and a
   screenshot differently yet, and a value can be added later without breaking a file.
2. **A check without `decided_by` warns.** Default: exit 0, and exit 1 with `--strict`. The other
   choice is a finding every time, which would make `preflight` fail on every existing config
   until all its checks are labelled.
3. **`--stage` defaults to `review`.** Default: yes, the id `render` already hard-codes at `:650`.
   The other choice is to require it on every call.
4. **Labels are capitals only.** Default: `## Goal` fails. `SKILL.md:33` writes them in capitals,
   and one spelling keeps `grep -c '^GOAL'` meaningful. The other choice accepts any case.
5. **The column form passes.** Default: `GOAL        text` with two or more spaces is accepted,
   because the consuming project's spec template writes the labels that way (see References).
   The other choice requires a colon or a heading.
6. **`preflight` takes `--files` and no `--base`.** Default: no git in 0.4.5; the same file list
   feeds `preflight` and `derive`. The other choice gives `preflight` its own git call.
7. **An explicit `false` is raised by a glob hit.** Default: it comes out `true`, marked `raised`,
   exit 0. This is the owner's position: the diff is evidence the first decision did not have.
   The other reading of "never lower an explicit `--fact`" is that any explicit value sticks;
   then `derive` would print the `false`, report the conflict and exit 1.
8. **No hit prints no line.** Default: `derive` never prints a `false` of its own. The other
   choice prints `NAME=false`, which lowers a fact declared with `default: true`.
9. **`from: platforms` means more than one platform.** Default: two or more. The other choice is
   every platform in `platforms.order`; with two platforms the results are the same.
10. **`derive.paths` is a flat list.** Default: flat. The other choice is a platform-keyed map
    like `hotspots[].paths`, which a project with no `platforms` key cannot fill.
11. **A dead glob is a warning.** Default: warn, fail with `--strict`. The
    other choice is an error like `[vector-missing]`; a glob for a directory a slice has not
    created yet would then fail every run.
12. **Tracked files when git is there, every file when it is not.** Default: `git ls-files` in a
    work tree, a directory walk elsewhere. The other choice always walks, and a build output
    would keep a dead glob alive.
13. **An absent repo is a note.** Default: a note, no warning. A warning would fail `--strict` in
    a CI job that checks out one repo, and no config edit fixes that.
14. **0.4.6 leaves the shipped default alone.** Default: no `derive` and no `platforms.paths`
    there, since a glob in the default is dead in every project that copies it. AGENTS.md asks
    for a new key to be reflected in the default; the reference file and the README carry it
    instead. The other choice adds a commented-out example, which also needs the migrate test's
    filter widened.
15. **`derive` compares `REF...HEAD`.** Default: the merge base, committed changes only. The other
    choice includes the working tree, which reads edits a reviewer will not see.

## Open questions, not solved here

- Deciding a check from its input: reading CI conclusions, or comparing the diff with owned paths.
  `decided_by` records which checks could be decided that way; nothing decides them yet.
- `slices.seams` holds directory names, and whether they are root-relative is not stated. A check
  of the diff against owned paths needs that settled first.
- `plan` accepts `--fact x=true --fact x=false` and keeps the last (`:883`). A warning there
  would change `plan` output, so it is left alone.
- A record of raised facts in the scorecard log, so `garden` can count how often the first
  decision was wrong.
- A per-task override for a glob hit the owner judges wrong.

## Changes after approval

From the review of the 0.4.5 build:

- **ATX headings only.** The lint reads `#` headings. A setext heading (text underlined with `===`
  or `---`) is a text line and its underline another, so a setext title before `GOAL` is a finding.
  Setext is not implemented.
- **Front matter.** Rule 1 compares lines with trailing whitespace removed and also closes front
  matter on `...`. A UTF-8 byte order mark at the start of the file is skipped.
- **Hints.** A first H1 whose text is a label in another case (`# Goal`) gets the
  `write GOAL` finding instead of being taken as the title. A line before `GOAL` that starts with
  `GOAL` but is in none of the three forms (`GOAL` alone, an indented `  GOAL: a`) gets
  `; write "## GOAL", "GOAL: text" or "GOAL  text" at the start of the line` after the finding.
- **Output order.** Without `--json`, the spec's stdout line and findings are written before the
  config is read, so an exit 1 or 2 from the config or a flag still shows them.
- **Inputs.** `--files ''` counts as not given. A path whose check raises `OSError` (permission
  denied, a name too long) is `missing`, not a traceback.

From the review of the 0.4.6 build:

- **`--files` and git quoting.** The `--line-prefix` recipe gains `-z`. Without it git C-quotes a
  path that holds a quote, a newline or a non-ASCII byte (`alpha-app/"src/ui/\303\251.kt"`), the
  quoted text matches no glob, and `derive` exited 0 with the fact unraised. A newline-separated
  list now exits 2 on any segment that starts with `"`, naming the line. Entries are normalised
  (`a//b` and `a/./b` are `a/b`), an entry empty after that (`./`) exits 2, a leading UTF-8 byte
  order mark is skipped, and `--files -` with stdin closed exits 2.
- **The matcher.** The first build translated a glob to a regular expression, and Python's engine
  backtracks: `src/*a*a*a*a*a*a*b` against a 254-character segment, or `**/x/` four times then
  `nope` against 500 segments, ran for more than 10 seconds. A glob now matches one segment at a
  time with two pointers, going back only to the last `*`, and keeps the set of path positions a
  `**` can reach. Both cases finish in well under 2 seconds. The vectors, and 300,000 random
  glob and path pairs run against the regex version, give the same answers.
- **Git's environment.** `derive` and `validate --root` run git without the caller's `GIT_DIR`,
  `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_PREFIX`, `GIT_NAMESPACE`,
  `GIT_OBJECT_DIRECTORY` and `GIT_ALTERNATE_OBJECT_DIRECTORIES`. A hook or script that sets them
  would otherwise point every `git -C DIR` at its own repo. A git command that gives no answer in
  60 seconds exits 2. A failed `git diff` prints the first line of git's message, and a root that
  is not in a work tree says so.
- **Unread repos in a diff.** Decided: filter. `--base` and `--repo` drop a changed path under the
  `path` of a repo with `kind: secret` or `never: read`, so it is neither listed, counted nor
  matched, the same repos `validate --root` leaves out. A root repo that is itself secret or
  never read still exits 2.
- **Roots `validate` cannot read.** A `--root` that is missing or not a directory gave one note
  per repo saying it was not under the root. It now gives one note,
  `--root ROOT is not a directory; N glob(s) not checked`. A directory the walk cannot list was
  skipped without a word, so the globs inside it were reported dead. A dead glob that could match
  a file under such a directory is now counted in `note: cannot read DIR (REASON); N glob(s) not
  checked` instead. Neither note changes the count or the exit code.

## References

- The consuming project's north-star review, section "Decision, 2026-12-08: changes 1 and 2 are
  `factory` subcommands" (private orchestrator repo, PR 188, `docs/reviews/north-star-review.md`). It
  records that the schema already has the glob field, that derivation is a separate subcommand
  because `plan` takes facts from the caller, that a glob hit can only raise a fact, and that
  `checks[]` has no field saying how a check is decided.
- Read from that project's `factory.yml` on 2026-12-08: 6 checks, none with `decided_by`;
  7 hotspots, none with `paths`; no `platforms.paths` and no `derive`; two entries in
  `platforms.order`. On the day 0.4.6 lands there, `preflight` reports each applicable check
  `undeclared`, `derive` raises nothing and `[glob-dead]` reports nothing.
- From the review: none of that project's 73 existing spec files has a `GOAL` or `DONE MEANS`
  line, so the header lint is for specs written from now on. Its spec template writes the four
  labels in the column form.
- `docs/specs/factory-garden.md`, the model for this file's layout.
