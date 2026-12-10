# Stage plugins

Any stage in `factory.yml` may declare `uses`: an ordered list of skills, commands or tools that
run during that stage. The factory stays a foundation and does not know what a plugin does; just as
`role` names an opaque role that a device's roster maps to a model, `uses` names plugins that the
project's environment and `docs/pipeline.md` (or the stage's `does` text) explain.

```yaml
stages:
  - id: verify
    does: Run the acceptance suite and save the output for preflight
    owner: implementing worker
    role: {inherit: implement}
    uses: [app-smoke-check, screenshot-capture]
    pre_pr: true
    needs: [implement]
    on_fail: implement
```

## Contract

A plugin may change **how** a stage produces its output. It never changes **what** the stage must
hand on or which gates apply:

| Stage | Output contract kept intact |
|---|---|
| `spec` | A frozen spec opening with `GOAL`, `DONE MEANS`, `NEVER` and `OWNER` (`bin/factory preflight SPEC --header-only`) |
| `implement` | A diff inside the task's or slice's owned paths |
| `verify`, `review` | The inputs declared by `checks[].decided_by` (`evidence`, `diff`, `reviewer`) and checked by `bin/factory preflight` |
| any stage with `gates` | Every human or role gate still waits and is cleared the same way |

When a stage declares `uses`:

1. Include the `uses` entries, in order, in the worker's brief for that stage (or run them in order
   when the orchestrator owns the stage).
2. Run the stage's checks, `preflight` and gates on the result as before.

## What `bin/factory` does

- **`validate` (version 2).** Rejects blank entries and warns on duplicate entries in a stage's
  `uses` list (`[stage-uses]`).
- **`plan`.** Prints a `uses:` line listing each planned stage that declares `uses`, in stage order
  (omitted when no planned stage uses plugins, and never added to `stage:` lines so
  `scorecard record --stage-lines` stays unchanged). When `--board-file` is passed, each task whose
  stage declares `uses` carries a `"uses"` array.

```text
stage: start → spec
stage: spec → implement
...
gates: spec-approval (after spec)
uses: spec (speckit-specify, speckit-plan, speckit-tasks)
tasks: implement, review, open-pr, land once
```

## Recipe: Spec Kit on `spec`

A team that uses [GitHub Spec Kit](https://github.com/github/spec-kit) for specification work can
wire it into the `spec` stage without changing the rest of the factory. A complete, runnable
example sits in [`docs/examples/speckit/`](../../../docs/examples/speckit/)
([`factory.yml`](../../../docs/examples/speckit/factory.yml) and
[`spec.md`](../../../docs/examples/speckit/spec.md)).

```sh
bin/factory validate docs/examples/speckit/factory.yml --strict
bin/factory plan --config docs/examples/speckit/factory.yml --ask plan-or-spec
bin/factory preflight docs/examples/speckit/spec.md --header-only
```

| Spec Kit step | Factory role |
|---|---|
| `/speckit-constitution` | Run once per project; its rules inform the project's `NEVER` lines and `factory.yml` |
| `/speckit-specify`, `/speckit-plan`, `/speckit-tasks` | Run inside the `spec` stage via `uses` to produce `spec.md`, `plan.md` and `tasks.md` |
| `/speckit-implement` | Omitted — the factory's `implement` stage builds from `tasks.md` with slices, worktrees and cross-family review |

1. Add `uses` and the header handoff to the `spec` stage in your project's `factory.yml`:

   ```yaml
   - id: spec
     does: >
       Run Spec Kit to write spec.md, plan.md and tasks.md, then prepend the
       GOAL, DONE MEANS, NEVER and OWNER header to spec.md and check it with
       bin/factory preflight SPEC --header-only.
     owner: orchestrator
     role: spec.writer
     uses: [speckit-specify, speckit-plan, speckit-tasks]
     next: [implement]
     plan_task: false
     gates:
       - id: spec-approval
         at: after
         text: the frozen spec is approved before implementation starts
   ```

   If the project enables extra Spec Kit commands (for example a clarification or consistency pass),
   add them to `uses` in the order they should run.

2. **Prepend the four-line header.** Spec Kit does not generate `GOAL`, `DONE MEANS`, `NEVER` and
   `OWNER`. Add those four sections at the top of `spec.md` (or a wrapper spec that links to it)
   and confirm it passes `bin/factory preflight <spec-path> --header-only` before raising the
   `spec-approval` gate.

3. **Map `tasks.md` onto slices.** When `tasks.md` identifies at least
   `slices.min_independent_pieces` parallelizable task groups, use those groups to set each slice's
   brief and owned paths for `implement`. Below that count, dispatch one implementer with `tasks.md`
   and the frozen spec inlined.

4. **Leave later stages unchanged.** `implement`, `verify`, `review`, `open-pr`, `land` and
   `finalize-spec` run as declared in `factory.yml`, with `preflight`, `derive`, cross-family review
   and `scorecard` untouched.

## Plugins on other stages

The same pattern applies to any stage:

- **`verify`**: list test, emulator or screenshot skills in `uses` that write the evidence files
  referenced by `checks[].decided_by: evidence` and passed to `bin/factory preflight --input`.
- **`review`**: list static-analysis or checklist skills in `uses` that run alongside the
  cross-family reviewer; findings still report in `<category> <severity> <count>` lines and loop
  over `on_fail` within `limits.two_strikes`.
- **`open-pr` / `land`**: list release-notes or PR-template skills in `uses`; human gates on those
  stages still stop for approval as configured.
