# Spec: `factory bench variant`

## GOAL

`factory bench` compares two models on the same tasks. This adds the other comparison: two versions
of one instruction file (a `SKILL.md`, a `factory.yml` or a role brief) on the same golden tasks,
with one model declared for every arm. It reuses the isolated checkout, the probes and the blinded
packet, requires a judge from a different lab than that model, and gives an edit three safe steps:
`propose` stores it outside the tracked tree, a replay probes it against the baseline, and `compose`
combines edits that each won, as a new variant that has to win again.

## DONE MEANS

- `factory bench variant propose` stores a variant of one target file under `--variants DIR` with
  its hypothesis and the sha256 of the baseline it was written against. The target file's bytes are
  unchanged afterwards.
- `factory bench probe --repeat N` runs the probe `N` times and marks the result `flaky` when the
  runs disagree.
- `factory bench package --variants DIR --model <model>` builds a pair packet (`baseline` against a
  variant, or `baseline` against `control`), stamps the model and the file hashes in the blinding
  key, and puts neither the variant id nor any variant text in the packet. It requires a probe
  file for each arm and carries the file's `runs` and `flaky` into the packet.
- `factory bench score` on such a package exits 1 and writes no score when the judge's lab is the
  declared model's lab.
- `factory bench variant record` reads scored packages, counts wins, losses and ties itself, counts
  the control pairs separately, drops flaky tasks, and appends one `bench-variant` event. It refuses
  `--verdict pass` unless, with the flaky tasks dropped, it counted at least one pair for the
  variant named by `--variant`, with the hashes stored for it, and at least one control pair.
- `factory bench variant compose` builds a combined variant only from variants that each hold a
  `pass` for the same project, suite and model, and that change different files. The result has no
  verdict until it is replayed.
- `scorecard promote --require-bench` gives the same answer before and after a `bench-variant`
  event is appended: a variant verdict is never model evidence.
- `references/bench.md` and `docs/cli.md` describe the commands, and each new exit path has a test.

## NEVER

- No command here writes a `SKILL.md`, a `factory.yml` or a brief in place. A person applies a
  variant by pull request.
- No model call. The tool does not run an arm, and it cannot check which model ran one: the model
  is a declared stamp.
- No `bench` event from a variant replay, and no variant counted by `--require-bench` or the ramp.
- No verdict threshold in the tool. The project still decides what counts as a win; the tool counts
  and refuses the cases named here.
- No variant text, variant id or `--variants` path in a judge packet.
- No company, repository, platform or model name in a fixture or example: `alpha`, `beta`,
  `<model>` and invented stages only.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| Isolated checkout at `parent_sha`, leak and scope audit | `cmd_bench_prepare`, `_bench_audit_checkout` | unchanged, one checkout per arm |
| Probe, run once | `cmd_bench_probe` | `--repeat N` and a `flaky` field |
| `--probe-file`, optional; six fields copied into the packet | `cmd_bench_package` | required for both arms in variant mode, with `runs` and `flaky` copied too |
| Blinded packet; the arm name scrubbed from diff and probe output | `cmd_bench_package`, `_scrub_text` | the variant id and the variants path scrubbed the same way |
| Cross-lab warning, from the arm name read as a model name | `cmd_bench_score`, `_model_lab` | on a variant package, a refusal against the declared model |
| `bench record` with counts typed by hand | `cmd_bench_record` | `variant record` counts from the scored packages |
| `bench` events as promotion evidence | `latest_bench`, `--require-bench` | untouched; the new kind is invisible to them |
| An edit stored with a hypothesis, then judged on later runs | `garden propose`, `garden verify` | the same idea before the edit is applied, on replayed tasks instead of live runs |

`cmd_bench_score` warns when `_model_lab` of the judge equals `_model_lab` of an arm's name. That
works when arms are named after models. Two arms that are the same model under different
instructions are named `baseline` and a variant id, both read as lab `other`, so the warning cannot
fire and a judge from the model's own lab goes unnoticed. `bench record` takes `--candidate` and
`--incumbent` as models and feeds `--require-bench`, so recording a variant there would turn an
instruction comparison into promotion evidence for a model.

## Build order and version

One change, in this order: the variant store and `propose`, `probe --repeat`, the variant mode of
`package` and `score`, the `bench-variant` event and `variant record`, `compose`, `status`, docs.
It ships as one patch release with the version bump `AGENTS.md` describes. It adds an event kind to
`schema/ramp-log.v1.schema.json`, as the postmerge proposal opened with this one does; whichever
lands second rebases that file.

## Owned paths

- `lib/factory/bench.py`, and the `bench` argument parser in `lib/factory/cli.py`
- `schema/bench-variant.v1.schema.json` (new, for `variant.json`)
- `schema/ramp-log.v1.schema.json`: the `benchVariant` definition
- `tests/test_bench.py`
- `skills/factory/references/bench.md`, `docs/cli.md`
- `.claude-plugin/plugin.json` and the README Status line

## Variants

```
factory bench variant propose --variants DIR --id ID --subject skill|config|brief
                              --target PATH --file FILE --hypothesis TEXT
```

- `--target` is the file the edit is for, as a path relative to its repository root. `propose`
  reads it once, as the baseline, and never opens it for writing.
- `--file` is the edited text. It is copied to `DIR/<id>/files/`, and the baseline beside it.
- `DIR/<id>/variant.json` holds `{version: 1, id, subject, entries: [{target, sha256,
  baseline_sha256}], hypothesis, parents: [], created}`. An id matches
  `^[a-z0-9][a-z0-9-]{0,39}$` and is not `baseline` or `control`.
- Exit 2: an id that exists, a `--file` identical to the baseline, a missing file, a `--target`
  that is absolute or leaves its root, or a hypothesis over 500 characters.
- `DIR` is not created inside a git work tree: `propose` exits 2 when `DIR` resolves inside one, so
  variant text cannot be committed by accident.

`subject` says what kind of file the target is and changes one thing: for `brief`, the recipe in
`references/bench.md` tells the harness to wrap the manifest's task prompt in the arm's brief. The
tool treats all three the same way.

## Replay

The steps are the existing ones, run once per arm. The arms of a task are `baseline`, `control` (a
second run on the baseline file) and one arm per variant.

1. `bench prepare` gives each arm its own checkout. The arm's instruction file stays under
   `--variants DIR`, outside the checkout, so it never appears in the diff.
2. The harness runs the same model in each checkout with that arm's file in force.
3. `bench audit` runs unchanged.
4. `bench probe --repeat N --out FILE` runs `probe_cmd` `N` times (default 1; the recipe uses 3)
   and writes one probe file per arm. The file gains `runs` and `flaky`. `flaky` is true when the
   runs disagree, and `passed` is true only when every run passed. So a probe that passes every
   run is `passed` and not `flaky`, one that fails every run is neither, and one whose runs
   disagree is `flaky` and not `passed`.
5. `bench package MANIFEST --task ID --arm baseline=DIR --arm <id>=DIR --probe-file baseline=FILE
   --probe-file <id>=FILE --variants DIR --model <model> --out DIR` builds a pair packet. Variant
   mode takes exactly two arms, one of them `baseline`, and a probe file for each. Today
   `--probe-file` is optional, an arm without one gets `probe: null`, and an arm with one keeps
   six fields that do not include `flaky`, so `record` would have nothing to exclude a task on.
   In variant mode a missing probe file exits 2, as does one with no `runs` or `flaky` (a file
   written before this change), and each arm's `probe` object in the packet gains `runs` and
   `flaky` from its file. The blinding key gains `variant: {id, model, entries,
   baseline_sha256}`. The packet carries the manifest's task prompt, the same for both arms, and
   never an arm's brief. `_scrub_text` also removes the variant id and the resolved `--variants`
   path.
6. `bench score --package DIR --verdict FILE` on a variant package writes `score.json` into the
   package directory. When `_model_lab` of the judge equals `_model_lab` of the declared model and
   is not `other`, it exits 1 with `[judge-same-lab]` and writes nothing. When either is `other`,
   it warns and sets `judge_lab_checked: false` in the score.

What the packet cannot hide: a variant that tells the model to do something visible (add a file,
use a phrase) shows in that arm's diff. The scrub removes names, not behaviour.

## Record

```
factory bench variant record [--state-dir DIR] --variants DIR --variant ID --project PROJECT
                             --package DIR [--package DIR ...]
                             --verdict pass|fail|inconclusive [--note TEXT]
```

`record` reads each package's key, packet and `score.json` and refuses, with exit 1 and nothing
written, when:

- a package's key names a variant other than `--variant` or `control`, or two packages disagree on
  the model, the manifest hash, or a file hash (`[variant-mixed]`);
- the entries in a variant package's key differ from those in `DIR/<id>/variant.json`, or a file
  under `--variants DIR` no longer has the sha256 recorded there (`[variant-changed]`);
- a package has no `score.json`, or a task appears twice for the same pair;
- `--verdict pass` and, after the exclusions below, no pair of `baseline` against the variant named
  by `--variant` is counted (`[no-comparison]`);
- `--verdict pass` and, after the exclusions below, no control pair is counted (`[no-control]`);
- `--verdict pass` and a counted score has `judge_lab_checked: false` (`[judge-unchecked]`).

Without `[no-comparison]`, one scored control package would meet every condition for a `pass`, and
`compose` would then take a variant that was never compared with the baseline.

A task is excluded when the packet `probe` of any of its arms is `flaky`, in either of its
packages, and the exclusion drops both its variant pair and its control pair. From the rest it
counts, per task, the variant pair (`wins`: the variant won; `losses`: the baseline won; `ties`)
and the control pair (`control_wins`: the `control` arm won; `control_losses`; `control_ties`), and
the probe passes of each arm. `tasks` is the number of variant pairs counted and `control_tasks`
the number of control pairs counted, both after the exclusions, so a `pass` event has at least 1
in each. It prints the counts and appends:

```
{seq, ts, kind: "bench-variant", project, suite, subject, variant, parents, model, verdict,
 tasks, excluded, wins, losses, ties, control_tasks, control_wins, control_losses, control_ties,
 probe_pass_variant, probe_pass_baseline, judge_models, manifest_sha256, entries,
 package_sha256s, factory_version, note?}
```

A control pair compares the baseline with itself, so every decisive control result is noise. The
tool prints the variant's margin beside the control's and leaves the verdict to the person.

`factory bench variant status [--state-dir DIR] [--variants DIR] [--project P] [--variant ID]`
lists each variant with its latest verdict, or `unprobed`.

## Compose

```
factory bench variant compose --variants DIR --id ID --parent A --parent B [--parent ...]
                              [--state-dir DIR] --project PROJECT --suite SUITE --model <model>
```

`compose` writes a new variant whose `entries` are the union of its parents' and whose `parents`
lists them. It exits 1, writing nothing, when:

- a parent's latest `bench-variant` event for that project, suite and model is not `pass`, has
  `tasks` or `control_tasks` of 0, or its recorded hashes differ from the stored files
  (`[compose-unproven]`);
- two parents have an entry for the same target (`[compose-overlap]`). Two edits of one file are
  merged by a person and proposed as a new variant;
- the parents' `pass` events name different manifest hashes (`[compose-mixed]`): they were proven
  on different task sets.

The composition is `unprobed`. Two edits that each helped can cancel or conflict, so it is replayed
against the baseline like any other variant before a person applies it.

## Output and exit codes

| Exit | `propose`, `compose` | `package`, `score` | `variant record` |
|---|---|---|---|
| 0 | written | written | appended |
| 1 | `compose` refused: unproven, overlap, mixed | `[judge-same-lab]` | refused: mixed, changed, no comparison, no control, unchecked judge |
| 2 | usage; an id that exists; `DIR` inside a work tree; unreadable file | usage; variant mode without `baseline`, with more than two arms, without a probe file for each arm, or with a probe file that has no `runs` or `flaky` | usage; a package that cannot be read |
| 3 | an unsupported `variant.json` version | the same | the same |

## Numbers

- Cost of one variant on a suite of 20 tasks, with a control on every task and `--repeat 3`: 60
  model runs (three arms a task), 180 probe runs, and 40 judge packets. Without the control it is
  40 runs and 20 packets, and `--verdict pass` is refused.
- Reading the control: with 20 control pairs, a judge that picks a side at random on 6 of them
  produces 6 decisive results for two identical instruction files. A variant that wins 11 and loses
  9 is inside that; one that wins 16 and loses 2 is not. The tool prints both rows and sets no line
  between them.
- A `pass` needs at least 1 counted variant pair and 1 counted control pair. On that suite a replay
  with no flaky probe counts 20 and 20. Each task with a flaky arm takes 1 from both, and a suite
  where every task has one counts 0 and 0, so `pass` is refused. The minimum of 1 keeps out the
  empty comparison and nothing more: whether 1 pair or 20 is enough is still the person's call.
- A composition of two variants costs the same again: 60 runs and 40 packets on that suite.
- The shipped tool has no default suite and no default threshold, so none of these counts comes
  from a default: they follow from the suite size the project chooses.
- Caps: 40 characters an id, 500 a hypothesis, 16 parents, 256 KiB a variant file.

## Upgrade and compatibility

- `bench-variant` is a new kind in the ramp log. `bench_events`, `latest_bench` and the garden's
  selectors filter on `kind`, so they skip it. Whether every 0.4.12 read path does was not checked
  command by command; the upgrade note says to move every reader of a shared log to the new version
  before recording a variant.
- A package built without `--variants` is unchanged, and `score` on it warns as it does today.
  `--probe-file` stays optional there, and its packet takes no `runs` or `flaky`.
- `probe` without `--repeat` writes what it writes today plus `runs: 1` and `flaky: false`.
- No key is added to `factory.yml` or to the bench manifest.

## Tests

- `propose`: each exit 2 case; the target's bytes and modification time unchanged; `DIR` inside a
  work tree refused.
- `probe --repeat`: a probe that alternates is `flaky` and not `passed`; one that passes every run
  is `passed` and not `flaky`; one that fails every run is neither.
- `package`: the packet contains no variant id, no `--variants` path, and for a `brief` variant no
  line that exists only in the variant file; three arms in variant mode exit 2; variant mode with
  a probe file for one arm only, and with a probe file that has no `flaky`, each exit 2; the
  packet's `probe` carries the file's `runs` and `flaky`.
- `score`: same lab exits 1 with no `score.json`; a lab of `other` warns and sets
  `judge_lab_checked: false`.
- `record`: each refusal; a flaky task is excluded and counted in `excluded`, with the flag read
  from a packet that `package` built from a `--repeat 3` probe file; the counts for a fixture of
  four tasks with controls. `--verdict pass` is refused for a control package alone, for a set
  whose only variant pair is on a flaky task, for a package whose key names another variant, and
  for one whose key entries differ from `variant.json`.
- `compose`: unproven, overlapping and mixed parents each exit 1; a parent whose `pass` event has
  `tasks: 0` is unproven; the result is `unprobed`.
- `scorecard promote --require-bench` refuses before and after a `bench-variant` pass is appended.

## Docs

`references/bench.md` gains "Variants" after the workflow, with the six replay steps and the recipe
for a `brief`. `docs/cli.md` lists `bench variant propose|record|compose|status`, `probe --repeat`,
`package --variants --model` with the `--probe-file` it then requires, and the new findings.

## Acceptance

```sh
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-bench-variants.md --header-only
claude plugin validate .
```

## Open decisions

1. What propose, probe and compose mean. Default, as written: propose stores an edit with its
   hypothesis outside the tracked tree; probe is the replay against the baseline; compose combines
   passed variants of different files into one that is replayed again. The other reading makes
   them three subcommands of a new top-level command separate from `bench`.
2. A judge from the model's lab. Default: `score` refuses. The other choice keeps today's warning
   and lets `record` take the result, which makes cross-lab a habit instead of a rule.
3. The control. Default: a `pass` needs at least one scored control pair, and the recipe runs one
   per task. The other choice requires a control pair for every counted task, which doubles the
   judge packets for every variant.
4. Where the verdict lives. Default: a `bench-variant` event in the ramp log, beside `bench`. The
   other choice is a file under `--variants DIR`, which keeps the ramp log to model evidence and
   loses the lock and the schema check on append.
5. `DIR` inside a work tree. Default: refused. The other choice allows a path that git ignores.

## Open questions, not solved here

- A link to `garden propose`. A variant that passed could become the edit of an improvement, with
  its event `seq` as evidence. Nothing here writes one.
- Probe isolation. `probe_cmd` runs as the invoking user, with whatever network the machine has.
  The replay is offline only as far as the project's harness makes it so.
- A diff that reveals its arm, as described under Replay.
- More than one variant per packet. Pairs keep the control comparable and cost a packet per
  variant per task.

## Changes after approval

None yet.
