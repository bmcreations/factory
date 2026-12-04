# factory

A Claude Code plugin with one skill: run multi-stage work through a main session, an orchestrator
and workers, with human gates, verify before review before PR, a two-strike rule and one final report.

Install for every project:

    claude plugin marketplace add <path-or-repo>
    claude plugin install factory@factory --scope user

Install for one repo: use `--scope project`.

A project extends it with `docs/pipeline.md` (template: `skills/factory/references/stages-template.md`).
