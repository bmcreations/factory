# Preflight

`bin/factory preflight SPEC` runs before a review is dispatched. It answers two questions: does the
spec open with its four header sections, and does each check of the gate have the input it is
decided from. It reports whether an input exists. It never decides whether a check passed, and it
writes no file.

```sh
bin/factory preflight SPEC [--header-only] [--config PATH] [--stage ID] [--fact NAME=true|false ...]
                           [--input CHECK=PATH ...] [--files FILE] [--strict] [--json]
```

## The spec header

`GOAL`, `DONE MEANS`, `NEVER` and `OWNER` open the spec, in that order, in capitals, each with
some content. A label is written in one of three forms, and one spec may mix them:

| Form | Example | Section content |
|---|---|---|
| heading | `## GOAL` (any level; a trailing colon is allowed) | the lines below it |
| label line | `GOAL: one sentence` | the rest of the line and the lines below it |
| column | `GOAL        one sentence` (two or more spaces, or a tab) | the same |

Before `GOAL`, only blank lines, YAML front matter and one level-1 title may appear. Front matter
opens with `---` on line 1 and closes with the next `---` or `...`; a UTF-8 byte order mark before
it is skipped. Until `OWNER`, any other heading, or a label out of turn, is a finding. A section's
content runs to the next label; `OWNER`'s runs to the next heading. A line inside a fenced code
block is content, never a label. `## Goal`, `**GOAL:**`, `## Goal and scope` and `GOAL text` (one
space, no colon) are not labels.

Only ATX headings (`#` to `######` at the start of a line) are headings. A setext heading, text
underlined with `===` or `---`, is read as a text line and its underline as another, so
`GOAL` over `====` is a finding and a setext title before `GOAL` is text before `GOAL`.

Each finding is tagged `[spec-header]`. A finding that stops the scan names its line; `X is empty`
and `X is missing` name the label instead:

```
spec.md: error: [spec-header] line 3: expected GOAL, found "This spec covers"
spec.md: error: [spec-header] line 1: expected GOAL, found "  GOAL: a"; write "## GOAL", "GOAL: text" or "GOAL  text" at the start of the line
spec.md: error: [spec-header] line 1: found heading "Goal"; write GOAL
spec.md: error: [spec-header] line 9: expected DONE MEANS, found NEVER
spec.md: error: [spec-header] NEVER is empty
```

`--header-only` runs this lint alone and reads no `factory.yml`.

## What a check is decided from

Each check in `factory.yml` may say what it is decided from with `decided_by`. That also says what
the gate needs before the reviewer starts:

| `decided_by` | The check is decided from | `preflight` needs |
|---|---|---|
| `evidence` | a file the worker attaches: a test or build log, CI results saved to a file, a screenshot | `--input CHECK=PATH`, a file larger than 0 bytes |
| `diff` | the list of changed files | `--files FILE`, a file that exists (it is not read); `--files ''` counts as not given |
| `reviewer` | a reviewer reading the diff against the spec | a spec whose header passes the lint |
| absent | not declared | nothing; reported `undeclared`, a warning |

A check whose `when` does not match the facts is `not applicable` and needs nothing. Checks are
taken from the stage named by `--stage`, `review` by default. Version 1 files cannot carry the
field, so each of their applicable checks is `undeclared`.

## A worked run

The default `factory.yml` declares `decided_by` on all five review checks. With the test and build
logs saved and the changed-file list written:

```sh
bin/factory preflight docs/specs/export.md \
  --input tests-pass=out/tests.txt --input build-clean=out/build.txt --files out/files.txt
```

```
docs/specs/export.md: header ok
check tests-pass: evidence ok (out/tests.txt)
check build-clean: evidence ok (out/build.txt)
check ui-exercised: not applicable (when ui_change=true)
check owned-paths: diff ok (out/files.txt)
check never-and-done: reviewer ok (spec header)
preflight: ok (5 checks at review, 0 warning(s))
```

A missing input prints `missing` on its line and an `[input-missing]` finding on stderr that says
what to pass. The spec's lines are written before the config is read, so a config or flag error
after them does not hide the header findings.

`--json` prints one object with `ok`, `spec`, `stage`, `checks` and `warnings` instead, and
nothing on stderr. `ok` is true exactly when the exit is 0, so `--strict` with only warnings gives
`"ok": false`. Each check row has `id`, `decided_by`, `status` (`ok`, `missing`, `undeclared` or
`not-applicable`) and `input`: the path given for `evidence` and `diff`, and for `reviewer` the
spec's path, even when the header fails and the row is `missing`.

Exit codes: 0 when the header passes and no applicable check is missing (`undeclared` only
warns); 1 on a `[spec-header]` or `[input-missing]` finding, a config that does not validate, or a
warning with `--strict`; 2 when the spec or config cannot be read, on an unknown `--stage`, a bad
`--input` or `--fact`, or a gate flag beside `--header-only`; 3 on an unsupported `version`.
