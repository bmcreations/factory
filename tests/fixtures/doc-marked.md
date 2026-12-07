# Pipeline

Tables between `factory:` markers are rendered from factory.yml.

## Stages

<!-- factory:stages -->
| Stage | Does | Owner |
|---|---|---|
| start | Classify the ask | orchestrator |
| research | Answer a question read-only | explorer |
| spec | One frozen text both platforms build from | spec worker |
| implement | Platform work in the platform repo | platform worker |
| verify | Run the acceptance checks | implementing worker |
| parity | Did it land on both | parity reviewer |
| hotspot-check | Red-team pass when the diff touches a hotspot | red-team reviewer |
| review | Review the diff against the spec | routine reviewer |
| open PR | Open the PR | implementing worker |
| land | Drive CI to merge | implementing worker |
| finalize spec | Reconcile the spec with what landed | task owner |
<!-- /factory:stages -->

## Transitions

<!-- factory:asks -->
| Ask | Goes to |
|---|---|
| A question about how something works | research |
| A plan or spec | spec |
| One repo's bug or screen | implement |
| Did X land on both? | parity |
<!-- /factory:asks -->

<!-- factory:triggers -->
| Trigger | Next stage |
|---|---|
| Any change to behavior | verify on every affected platform |
| Any change that exists on both platforms | parity |
| Diff touches a hotspot | hotspot-check, then review |
| Any other diff | review, unless a skip rule applies |
| All triggered stages pass | open PR, then land |
| A task that started from a written spec lands | finalize spec |
<!-- /factory:triggers -->

**Hotspots** are shared logic: Parser and printer, and the
Codec.

## Skip rules

<!-- factory:skip -->
- **review** may be skipped when the whole diff is copy, a flag flip, or config, and no hotspot
  is touched.
- **hotspot-check** is never skipped on a hotspot diff.
- **research** is optional and never gates anything.
<!-- /factory:skip -->

## Review gate

<!-- factory:review-gate -->
- The tests pass.
- The build is clean.
<!-- /factory:review-gate -->

## Human checkpoints

- spec approval
- hotspot findings
