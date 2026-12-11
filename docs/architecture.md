# Architecture

## North star

Push every decision we can into code that checks it: types, static analysis, tests (including
differential and contract tests), runtime checks and CI gates. `factory validate`, the JSON schemas
and `render --check` are the existing examples.

What stays as agent judgment (the skill's rules, the worker briefs, review) needs an eval showing
that it helps. `factory garden verify` is not that eval: it compares run records before and after
an edit to `factory.yml`, so it is an observational check and cannot show the edit caused the
change. Evals for judgment rules are scoped separately.

## Layout

```
.claude-plugin/plugin.json        plugin manifest
.claude-plugin/marketplace.json   makes this repo installable as a marketplace
.mcp.json                         auto-registers the factory-events MCP server
skills/factory/SKILL.md           the skill
skills/factory/references/        default factory.yml, templates, scorecard, garden, preflight, next, derive and plugins notes
docs/examples/                    runnable example configs (e.g. Spec Kit stage plugin)
schema/                           factory.yml, roles, ramp-policy, ramp-log, garden-policy, run-log and events schemas
bin/factory                       the validate, render, check-doc, plan, migrate, scorecard, garden, preflight, derive, next and guard tool
hooks/                            the guard hook: hooks.json, guard.sh, guard.py (standard library only)
mcp/                              zero-poll MCP Events server: events.sh, events.py (standard library only)
tests/                            unittest suite with generic fixtures
requirements.txt                  hashed pins for PyYAML and jsonschema
.github/workflows/check.yml       CI: unit tests and a validate run
```
