# Pipeline

Extends the `factory` skill. Copy this file to `docs/pipeline.md` and edit.

A project that wants these tables checked by a tool keeps them in a `factory.yml` instead: copy
[`factory.default.yml`](factory.default.yml), run `bin/factory validate`, and mark the tables with
`<!-- factory:stages -->` blocks so `bin/factory render --check` can keep them in step.

## Stages

| Stage | Does | Owner |
|---|---|---|
| start | Classify the ask, pick the first stage | orchestrator |
| spec | One frozen text the workers build from | orchestrator |
| implement | The change, in the repo that owns it | worker |
| verify | Acceptance checks, with observed result captured | implementing worker |
| review | Review the diff for correctness | reviewer worker |
| open PR | Open once every triggered stage has passed | implementing worker |
| land | Drive CI and comments to merge | implementing worker |

## Triggers and skip rules

| Trigger | Next stage |
|---|---|
| Any change to behavior | verify |
| Any other diff | review, unless a skip rule applies |
| All triggered stages pass | open PR, then land |

## Final report

The orchestrator records every run it finishes, including failed and aborted ones, before it sends
the final report: `bin/factory scorecard record --task <run id> --config <pinned factory.yml>
--stage-lines <file with the stage lines> [--status failed|aborted]`, plus the gates, loops,
strikes, wake-ups and models the run had. The report puts the `recorded seq` line under Done.

## Human gates

- Spec approval
- (add: payments, releases, risky diffs)
