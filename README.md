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

## Install

For every project on this machine:

```sh
claude plugin marketplace add bmcreations/factory
claude plugin install factory@factory --scope user
```

For one repository only, run the second command inside it with `--scope project`. That writes
`enabledPlugins` to the repo's `.claude/settings.json`, so teammates are prompted to install it too.

Check it loaded: start a session and ask which skills it has; `factory:factory` should be listed.
It has no build step and no runtime dependencies.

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

The skill holds the generic rules. A project supplies its own stages, triggers, gates and skip
rules in `docs/pipeline.md`. Copy
[`skills/factory/references/stages-template.md`](skills/factory/references/stages-template.md)
and edit it. Keep the file readable on its own, so it still works for someone without the plugin.

Model choice is per device, so the plugin ships only a shape for it:
[`roster-template.md`](skills/factory/references/roster-template.md).

## Layout

```
.claude-plugin/plugin.json        plugin manifest
.claude-plugin/marketplace.json   makes this repo installable as a marketplace
skills/factory/SKILL.md           the skill
skills/factory/references/        templates a project copies
```

## Status

Version 0.1.0. A small role-play check (Sonnet, no tools, no user-level instructions, 5 runs
per arm, 3 scenarios, with and without the skill text) found the skill changes behaviour: under
"skip the ceremony" pressure the main session started one orchestrator and kept review in 5 of 5
runs against 0 of 5 without the skill, and after two failed attempts it re-scoped without a third
same-brief retry in 4 of 5 runs against 1 of 5. This is a scripted prompt check, not a run against
real workers. Expect changes. Issues and pull requests are welcome.

## License

Apache-2.0. See [LICENSE](LICENSE).
