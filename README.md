# factory

A Claude Code plugin with one skill, `factory`. It tells an agent how to run multi-stage work
(spec, implement, verify, review, open PR, land) through three layers instead of one long thread.

| Layer | Does |
|---|---|
| Main session | The thread you talk to. Handles simple asks itself; for a multi-stage task it briefs one orchestrator, then relays decisions, blockers and the final report. |
| Orchestrator | One long turn per task. Picks the first stage, writes the spec, dispatches workers, runs the checks, sends one report. Writes no code. |
| Workers | One narrow brief each, with the spec inlined. They implement, review or research, and start no workers of their own. |

![The factory: ask, conduct, build, cross-check, ship](docs/factory.png)

The skill also carries the rules that keep this honest: a spec that opens with GOAL, DONE MEANS,
NEVER and OWNER; slices with owned paths when the work splits three or more ways; verify before
review before PR; a review gate run by a model from another family; human gates; a two-strike rule
for failing workers; `stage: a → b` lines in every report; and a fixed final-report shape. The full text is in [`skills/factory/SKILL.md`](skills/factory/SKILL.md).

## North star

Push every decision we can into code that checks it: types, static analysis, tests (including
differential and contract tests), runtime checks and CI gates. `factory validate`, the JSON schemas
and `render --check` are the existing examples.

What stays as agent judgment (the skill's rules, the worker briefs, review) needs an eval showing
that it helps. `factory garden verify` is not that eval: it compares run records before and after
an edit to `factory.yml`, so it is an observational check and cannot show the edit caused the
change. Evals for judgment rules are scoped separately.

## Install

For every project on this machine:

```sh
claude plugin marketplace add bmcreations/factory
claude plugin install factory@factory --scope user
```

For one repository only, run the second command inside it with `--scope project`. That writes
`enabledPlugins` to the repo's `.claude/settings.json`, so teammates are prompted to install it too.

Check it loaded: start a session and ask which skills it has; `factory:factory` should be listed.
The skill itself needs nothing else. The optional `bin/factory` tool needs Python 3.10+ and two packages; see [The `factory` tool](#the-factory-tool).

## Use it

The skill loads when a task has several stages or needs more than one worker, or when the project
has a `docs/pipeline.md`. To make "start an orchestrator" the default for every thread, add a line
to your `CLAUDE.md`, for example: *For a multi-stage task, follow the `factory` skill.* A skill only
loads when its description matches, so the plugin alone does not change a session that never
mentions stages or workers.

It names two ways to start the orchestrator:

- T3 Code: `delegate_task`, with workers as children of the orchestrator.
- Plain Claude Code: the `Agent` tool.

## Extend it for a project

The skill holds the generic rules. A project supplies its own stages, asks, triggers, skip rules,
gates, review checks, roles and limits in a `factory.yml` at the repo root (or in `docs/` or `factory/`). Copy
[`skills/factory/references/factory.default.yml`](skills/factory/references/factory.default.yml)
and edit it; [`schema/factory.v2.schema.json`](schema/factory.v2.schema.json) describes every key.

Version 2 of the file declares each gate under the stage it guards (`stages[].gates`), lets a stage
name where failed work returns (`on_fail`, bounded by `limits.two_strikes`), makes a stage's `name`
default to its id, and accepts `x-` keys on every object except `facts` and a `when` map, whose keys
are fact names. A version 1 file still reads, with a note, until v0.5.0; `bin/factory migrate`
converts it and keeps its comments, except a trailing comment on a line it drops. CRLF line endings
come out as LF.

A project that prefers prose can keep a `docs/pipeline.md` instead, copied from
[`stages-template.md`](skills/factory/references/stages-template.md). Keep it readable on its
own, so it still works for someone without the plugin.

Model choice is per device, so the plugin ships only a shape for it:
[`roster-template.md`](skills/factory/references/roster-template.md).

## The `factory` tool

`bin/factory` is one Python file. It checks and uses a `factory.yml`:

```sh
python3 -m pip install --require-hashes -r requirements.txt   # PyYAML and jsonschema, pinned
bin/factory validate [PATH] [--root DIR] [--strict]
bin/factory render [DOC] --write | --check [--config FILE]
bin/factory check-doc [DOC] [--unmarked] [--config FILE]
bin/factory plan --ask ID [--fact NAME=true|false ...] [--platforms a,b] [--board-file OUT.json]
bin/factory migrate [PATH] [--write | --check]
bin/factory scorecard [--policy FILE] [--state-dir DIR] init|record|amend|status|promote|demote
bin/factory garden [--policy FILE] [--state-dir DIR] [--config PATH] [--json] [propose|mark|verify]
bin/factory preflight SPEC [--header-only] [--config PATH] [--stage ID] [--fact NAME=true|false ...]
                           [--input CHECK=PATH ...] [--files FILE] [--strict] [--json]
bin/factory derive (--base REF | --repo ID=REF ... | --files FILE) [--root DIR] [--config PATH]
                   [--fact NAME=true|false ...] [--json]
bin/factory next --run FILE [--config PATH] [--json]
bin/factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms a,b]
bin/factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed
                 | --gate ID=OUTCOME | --rescope STAGE | --fact NAME=true|false ...)
bin/factory next --run FILE [--config PATH] scorecard-args [--aborted]
bin/factory guard [--config PATH] [--json]
```

| Command | Does |
|---|---|
| `validate` | Schema check, then semantic checks: ids, stage references, acyclic `needs`, roles, facts, skip rules, hotspot vector files. On version 2 also: `on_fail` runs earlier, checks and stages agree, platform keys are declared, a skip rule that never applies warns, `repos[].guard` sits on a `kind: orchestrator` repo (`[guard-kind]`), each `guard.allow` entry is repo-relative (`[guard-allow]`), and `guard.allow_env` does not name `FACTORY_GUARD_ALLOW` (`[guard-allow-env]`); a generic shell variable there (`PATH`, `HOME`, `SHLVL`...) warns. `validate` and `guard` also reject two repos whose paths are the same existing folder, resolved against the folder that holds `factory.yml`, `docs/factory.yml` or `factory/factory.yml` (`[guard-same-folder]`). On version 2 also, each fact's `derive` rule names one source that can fire, and with `--root` a path glob that matches no file of the repos under the root warns `[glob-dead]`. |
| `render` | Rewrites the blocks between `<!-- factory:ID -->` markers in a doc (`gates` and `loops` among them), or prints a diff of what differs. Without DOC it uses `render.doc`, resolved against the current directory. |
| `check-doc` | Compares a hand-written doc (`--unmarked`) or a marked doc against the file. Without DOC it uses `render.doc`, resolved against the current directory. |
| `plan` | Prints the stage lines, `loop:` lines, gates and per-platform tasks an ask would take, and can write a board task file. |
| `migrate` | Converts a version 1 file to version 2 and prints it; `--write` replaces the file, `--check` exits 1 while it is still version 1 or does not validate. Refuses, and leaves the file alone, when the input does not validate, when the result would not validate or would hold different content, and on a layout it does not edit (a flow-style gates list or gate, a gate whose dash sits on its own line or whose first two keys are both dropped, a key from a merge key); the message names the layout. |
| `scorecard` | Keeps an append-only log of finished tasks and finished runs, and derives ramp streaks from the task records. Each event is checked against `schema/ramp-log.v1.schema.json` before it is written. The orchestrator records every run it finishes, failed and aborted ones included, before its final report. `record --stamp-file PATH` adds the sha256 of another file, such as the roster, beside the `factory.yml` hash. Thresholds come from a `--policy` file. See [`scorecard.md`](skills/factory/references/scorecard.md). |
| `garden` | Reads the run records for the project in `factory.yml` and prints, per stage, role, gate and skip rule, each metric as k/n, and per review category the runs it came up in. With `--policy` it marks rows over a threshold as findings and rows under the minimum count as not enough data; without it, counts only. `propose` registers an edit to `factory.yml` with the metric it should move, `mark` records it applied, kept, reverted or withdrawn, and `verify` compares the runs before and after it and prints a verdict and a proposal. Only `propose` and `mark` write, and only to the ramp log; nothing edits `factory.yml`. See [`garden.md`](skills/factory/references/garden.md). |
| `preflight` | Run before the reviewer is dispatched. Lints the spec header (`GOAL`, `DONE MEANS`, `NEVER`, `OWNER`, in order, each with content) and, for each check of the stage (`review` by default) whose `when` holds, confirms the input its `decided_by` names exists: a non-empty `--input` file for `evidence`, the `--files` list for `diff`, a passing header for `reviewer`. A check without `decided_by` is reported `undeclared` and warns. It never decides whether a check passed. `--header-only` runs only the lint and reads no `factory.yml`. See [`preflight.md`](skills/factory/references/preflight.md). |
| `derive` | Run once the diff exists, before verify. Reads the changed files (`git diff REF...HEAD` for `--base` or per `--repo`, or a `--files` list) and matches them against each fact's `derive` rule: its own globs, the hotspot globs, or the globs of more than one platform under `platforms.paths`. Prints one `--fact` line per fact that has a value, for `plan` and `preflight`. A hit only raises a fact to true, an explicit `false` that a hit raises is marked `raised`, and stderr says which file and glob did it. See [`derive.md`](skills/factory/references/derive.md). |
| `next` | Replays a run log (JSONL, `schema/run-log.v1.schema.json`) against the `factory.yml` it started with and prints the one next step: `run`, `loop`, `rescope`, `wait`, `stop` or `done`. `start` pins the file's SHA-256 and a changed file is refused; `record` appends one stage result, gate answer, rescope or fact only when the transition rules allow it, and counts strikes per `on_fail` target; `scorecard-args` prints the flags `scorecard record` takes for the run. Only `start` and `record` write, and only to the run log. See [`next.md`](skills/factory/references/next.md). |
| `guard` | Validates the file as `validate` does, then prints `guard: N rules from <file>` and one line per rule the [guard hook](#guard-hook) enforces: `never-edit` and `never-read` per repo that declares `never`, `checkout` per `kind: orchestrator` repo. `--json` prints the object the hook caches. It runs no git; the only paths it resolves are the repo folders for `[guard-same-folder]`. Exits 1 when the file does not validate. |

Exit codes: 0 clean, 1 findings, 2 usage, I/O or parse error, 3 unsupported `version`. `garden`, and
`scorecard record` for a run, exit 2 when their `factory.yml` does not load or validate, an
unsupported `version` included; for them 3 means an unsupported policy `version`.
`next` exits 1 on a `wait` for a human, a `stop` and a refused event; 2 when its `factory.yml` does
not validate or is not the file the run started with; 3 for a version 1 file or a run log whose
`log_version` it does not read.

## Guard hook

The plugin ships a `PreToolUse` hook that enforces what a project's `factory.yml` says about its
repos. It reads the file under the same three names the tool looks for, in the session's project
folder only; a project with none of them pays a shell file test and starts no Python. It is a
backstop against an agent's slip, not a security boundary.

| Rule | Declared by | Denies |
|---|---|---|
| `never-edit` | `never: edit` on a repo | `Edit`, `Write` and `NotebookEdit` under the repo's path |
| `never-read` | `never: read` on a repo | those, plus `Read`, `Grep`, `Glob`, and a `Bash` command that names a path inside the repo |
| `checkout` | `kind: orchestrator` on a repo | an edit tool writing a file git tracks or would track in the repo's main checkout, or anything under its git directory |

The repo that owns a path is the declared repo whose resolved `path` is its longest prefix, or, when
the path reaches a repo's folder under another spelling (a case variant on a case-insensitive volume,
the `/System/Volumes/Data` firmlink), the repo whose folder has the same device and inode as one of
the path's existing parent folders. The
`checkout` rule passes linked worktrees, nested repos the config does not declare, ignored paths,
and the entries of the repo's optional `guard.allow` list (repo-relative; a trailing `/` means the
folder and never matches a file of that name). A denial is one JSON object on stdout whose reason starts `factory guard [<rule>]` and says
how to lift it; an allow is no output. Every error (bad input, no parser yet, a config that fails
`validate`, git missing, failing or slow) lets the call through.

The hook parses no YAML on a tool call. It compiles the rules with `factory guard --json` once per
config content, project folder and plugin version, and caches the result under the plugin's data
folder. A config that fails `validate` stays off until it changes; a missing dependency, a crash of
`bin/factory` or a git that fails while compiling is not cached, so the guard turns on once it is
fixed. Compiling
needs Python 3.10+ with PyYAML and jsonschema: the hook uses its own `python3` when it has both,
and otherwise a `SessionStart` hook builds a venv there in the background from `requirements.txt`.
When the guard is off, the session starts with one message saying why. When git fails in the project
folder (a `safe.directory` refusal, say), the message says the rules recompile on every tool call and
quotes git's first line.

**Escape hatch.** Start the session with `FACTORY_GUARD_ALLOW` set to a comma-separated list of
`checkout`, `never-edit`, `never-read`, or `all`; each rule named is skipped for that session. A
Bash command cannot set it, because the hook does not run inside that command. A project that had
its own variable keeps it through `guard.allow_env`: when the variable it names is `1`, that repo's
`checkout` rule is skipped.

```yaml
repos:
  - {id: hub, path: ., kind: orchestrator, base_branch: main, guard: {allow: [notes/, local.json], allow_env: HUB_ALLOW_EDITS}}
```

Limits:

- A Bash command can edit anything: `sed -i`, a redirect or `git apply` passes both edit rules.
  The Bash read check splits the command on whitespace and shell punctuation and misses at least a
  path built from a variable, a glob or a command substitution; `cd` into the repo followed by a
  relative path; a recursive command run on a parent folder (`grep -r`, `find .`, `tar`, `rg`); a
  script or interpreter that opens the file itself; a path with spaces; and an argument that is the
  repo's folder itself (`ls vault`, `grep -r x vault`, `cp -r vault /tmp`), since only a path below
  it counts, so that `cd vault` passes.
- Not checked: `Grep` or `Glob` rooted above a `never: read` repo, file tools from MCP servers, a
  linked worktree of a `never` repo outside its declared path, and any folder `factory.yml` omits.
- A session started in a nested clone finds no config and runs unguarded. One in a worktree reads
  that worktree's `factory.yml`, so a branch that edits `repos` changes its guard.
- The guard is off until a parser exists (about 3 s into the first session after an install) and
  whenever the config fails `validate`.
- A hard link to a file in a `never` repo is a different path and passes. On a case-insensitive
  volume `guard.allow` entries still compare case-sensitively, so `NOTES/a.md` is denied when only
  `notes/` is listed.
- A main checkout that is itself a linked worktree (of a bare repo, say) passes the `checkout` rule.
- Only Claude Code runs it, and a project's own permission rules are still needed beside it.
- The hook arrives with the installed plugin, not with the tool version a project's CI pins. A
  config that uses `guard` fails `validate` on 0.4.7 and earlier, so it gains the key in the same
  change that moves its CI to 0.4.8.

## Layout

```
.claude-plugin/plugin.json        plugin manifest
.claude-plugin/marketplace.json   makes this repo installable as a marketplace
skills/factory/SKILL.md           the skill
skills/factory/references/        default factory.yml, templates, scorecard, garden, preflight, next and derive notes
schema/                           factory.yml, roles, ramp-policy, ramp-log, garden-policy and run-log schemas
bin/factory                       the validate, render, check-doc, plan, migrate, scorecard, garden, preflight, derive, next and guard tool
hooks/                            the guard hook: hooks.json, guard.sh, guard.py (standard library only)
tests/                            unittest suite with generic fixtures
requirements.txt                  hashed pins for PyYAML and jsonschema
.github/workflows/check.yml       CI: unit tests and a validate run
```

## Status

Version 0.4.9. A small role-play check, run on 0.1.0 (Sonnet, no tools, no user-level instructions, 5 runs
per arm, 3 scenarios, with and without the skill text) found the skill changes behaviour: under
"skip the ceremony" pressure the main session started one orchestrator and kept review in 5 of 5
runs against 0 of 5 without the skill, and after two failed attempts it re-scoped without a third
same-brief retry in 4 of 5 runs against 1 of 5. This is a scripted prompt check, not a run against
real workers. Expect changes. Issues and pull requests are welcome.

Upgrading a garden policy to 0.4.4: add `review_category` with `min_runs_with` and `min_runs`
(see [`garden.md`](skills/factory/references/garden.md#policy)). Without it, every `garden` command
given that policy exits 2; with it, 0.4.3 refuses the policy.

## License

Apache-2.0. See [LICENSE](LICENSE).
