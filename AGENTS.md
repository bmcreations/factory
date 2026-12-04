# AGENTS.md

This repo is a Claude Code plugin. Its product is `skills/factory/SKILL.md` and the templates next
to it. There is no code, build or test suite.

## Rules for changes

- `SKILL.md` frontmatter `description` says only when to use the skill ("Use when..."). Never put
  the workflow in it, or an agent follows the summary and skips the body.
- Keep the skill generic. No company, repo, platform or model names; those belong in a project's
  `docs/pipeline.md` or a device's roster. The templates use `<model>` placeholders.
- Keep `SKILL.md` short enough to read in one pass. Move reference material to `references/`.
- A rule that tells agents what to do goes in as a recipe (what the output is, in order), not as
  a list of prohibitions.
- Version bumps: edit `version` in `.claude-plugin/plugin.json` only.

## Check before committing

```sh
claude plugin validate .
```

It should report no errors. Warnings about a missing icon are known.

## Install from a checkout

```sh
claude plugin marketplace add <path-to-this-checkout>
claude plugin install factory@factory --scope project
```

## If you are an agent using the skill

Read `skills/factory/SKILL.md`. The project's own `docs/pipeline.md`, if any, supplies the stage
table and gates; where the two disagree on stages, the project file wins.
