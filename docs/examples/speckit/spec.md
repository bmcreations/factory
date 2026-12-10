# Example Spec: CSV Export for Saved Reports

## GOAL

Let users export any saved report as a UTF-8 CSV file from the report view without blocking the UI.

## DONE MEANS

- Clicking "Export CSV" downloads a valid RFC 4180 CSV containing all columns and rows of the saved report.
- Unit and integration tests cover escaping, empty reports, and large row counts, and pass cleanly.
- `bin/factory preflight` passes on the saved evidence and changed-file list before review.

## NEVER

- Never write export files into the main checkout or modify unrelated report queries.
- Never bypass the `spec-approval` gate or skip cross-family review on a behavior change.

## OWNER

Product owner approves the spec (`spec-approval`) and merges the PR.

## Spec Kit Artifacts

Produced during the `spec` stage by `uses: [speckit-specify, speckit-plan, speckit-tasks]`:

- Specification body (`spec.md`, below)
- Technical plan (`plan.md`)
- Task breakdown (`tasks.md`) — parallel task groups feed `implement` slices when at least `slices.min_independent_pieces` are independent

## User Scenarios & Testing

1. **Export standard report** — User opens a saved report with 50 rows and clicks "Export CSV"; browser downloads `report-<id>.csv` with header row and properly quoted fields.
2. **Export empty report** — User exports a report with 0 rows; file contains only the header row and exits without error.

## Functional Requirements

- **FR-001**: Stream CSV rows with RFC 4180 quoting (commas, quotes, newlines).
- **FR-002**: Preserve column ordering from the saved report definition.
- **FR-003**: Surface a clear error banner if the export request fails.
