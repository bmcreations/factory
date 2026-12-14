# Bench

`bin/factory bench` runs the project-agnostic mechanics of an offline historical-replay bake-off
comparing an incumbent model against a candidate model for a role before live integration.

Consuming projects own their golden task manifests, probes, rubrics and pass/fail thresholds.
`factory` owns manifest validation, isolated checkout preparation (`git archive` at `parent_sha`),
leak and scope auditing, deterministic probe execution, blinded cross-lab judge packaging and
unblinding, and append-only verdict logging.

## Manifest

Schema: `schema/bench-manifest.v1.schema.json`.

```yaml
version: 1
project: example
suite: golden-v1
defaults:
  limits:
    timeout_seconds: 300
    probe_timeout_seconds: 120
    max_diff_bytes: 65536
    max_files_changed: 10
  rubric:
    - id: correctness
      description: Satisfies the task prompt without regressions.
      weight: 2
    - id: minimal
      description: Diff stays focused and avoids unrelated churn.
      weight: 1
tasks:
  - id: fix-parser-edge
    repo: app
    parent_sha: 0123456789abcdef0123456789abcdef01234567
    target_sha: fedcba9876543210fedcba9876543210fedcba98   # optional; used only for leak auditing
    role: implementer.first
    prompt: Fix the edge case in src/parser.py.
    probe_cmd: ["python3", "-m", "unittest", "tests/test_parser.py"]
    allowed_paths: ["src/**", "tests/**"]
    forbidden_patterns: []
```

`prompt_file` (relative to the manifest directory) may be used instead of or alongside `prompt`.
`target_sha` is never written into the isolated checkout; `validate`, `prepare` and `audit` flag
any occurrence of it (or its 7-character prefix) as contamination.

## Commands

```sh
factory bench validate MANIFEST [--root DIR] [--strict] [--json]
factory bench prepare MANIFEST --task ID --out DIR [--root DIR] [--repo ID=PATH ...] [--json]
factory bench audit DIR [--manifest MANIFEST --task ID] [--out-diff FILE] [--json]
factory bench probe MANIFEST --task ID --workdir DIR [--timeout N] [--repeat N] [--out FILE] [--json]
factory bench package MANIFEST --task ID --arm NAME=DIR --arm NAME=DIR [...] --out DIR
    [--probe-file NAME=PATH ...] [--seed N] [--variants DIR --model MODEL [--variant ID]] [--json]
factory bench score --package DIR --verdict FILE [--out FILE] [--json]
factory bench record [--state-dir DIR] --project PROJECT --suite SUITE
    --candidate MODEL --incumbent MODEL --role ROLE
    --verdict pass|fail|inconclusive --wins N --losses N --ties N [--tasks N]
    [--probe-pass-candidate N --probe-pass-incumbent N]
    [--judge-model MODEL] [--manifest FILE | --manifest-sha256 HEX]
    [--package-sha256 HEX] [--note TEXT] [--json]
factory bench status [--state-dir DIR] [--project PROJECT] [--candidate MODEL] [--role ROLE] [--json]
factory bench variant propose --variants DIR --id ID --subject skill|config|brief
    --target PATH --file FILE --hypothesis TEXT [--root DIR] [--json]
factory bench variant record [--state-dir DIR] --variants DIR --variant ID --project PROJECT
    --package DIR [--package DIR ...] --verdict pass|fail|inconclusive [--note TEXT] [--json]
factory bench variant compose --variants DIR --id ID --parent ID --parent ID [...]
    [--state-dir DIR] --project PROJECT --suite SUITE --model MODEL [--hypothesis TEXT] [--json]
factory bench variant status [--state-dir DIR] [--variants DIR] [--project PROJECT] [--variant ID] [--json]
```

## Workflow

1. **Validate the suite.** `factory bench validate MANIFEST --root <workspace> --strict` checks
   the manifest schema, verifies that each task's repo and `parent_sha` exist, and rejects
   `target_sha` or `forbidden_patterns` leaked into prompts.
2. **Prepare isolated checkouts.** Run `factory bench prepare MANIFEST --task ID --root <workspace> --out <dir>`
   once per arm (incumbent and candidate). Each checkout is extracted with `git archive` at
   `parent_sha` and initialized as a fresh single-commit git repo (`bench-base`) with zero remotes
   and zero upstream history.
3. **Run the models** in their respective isolated checkouts using your harness or roster runner.
4. **Audit and probe.** Run `factory bench audit <dir> --manifest MANIFEST --task ID` to check
   git isolation, diff limits, `allowed_paths` scope and contamination. Run
   `factory bench probe MANIFEST --task ID --workdir <dir> --out probe.json` to execute the
   deterministic verification command.
5. **Package for a blinded cross-lab judge.** Run `factory bench package` with `--arm` for each
   checkout and `--probe-file` for each probe JSON. It randomly permutes the arms into `arm_a`,
   `arm_b`, ..., scrubs arm names and workdir paths, writes `judge-packet.md` and
   `judge-packet.json`, and keeps the mapping in `blinding-key.json` (`0600`).
6. **Unblind and score.** Pass the judge's JSON verdict to `factory bench score --package <dir> --verdict verdict.json`.
   It verifies `judge-packet.json` against `package_sha256`, unblinds the winner and weighted
   rubric totals, and warns if `judge_model` shares a lab with an arm.
7. **Record the verdict.** After aggregating suite results against the project's thresholds, run
   `factory bench record` to append a `kind: bench` event to `ramp-log.yml`.
8. **Enter a live ramp.** Once a candidate has a `pass` bench verdict, initialize its per-model
   ramp with `factory scorecard --policy POLICY init --model <candidate> --role <role> --step 1 --require-bench`
   (see [`scorecard.md`](scorecard.md)), and compare live runs post-integration with
   `factory garden models` (see [`garden.md`](garden.md)).

## Variants

A variant is one edit to an instruction file (a `SKILL.md`, a `factory.yml` or a role brief),
replayed against the unedited file on the same golden tasks with the same model. No command writes
the instruction file in place: a person applies a variant that passed.

**Propose.** `factory bench variant propose --variants DIR --id ID --subject skill|config|brief
--target PATH --file FILE --hypothesis TEXT` reads `--target` (relative to `--root`, default the
current directory) once as the baseline and copies it and `--file` to `DIR/<id>/baseline/` and
`DIR/<id>/files/`. `DIR/<id>/variant.json` (`schema/bench-variant.v1.schema.json`) records each
entry's `target`, `sha256` and `baseline_sha256`. `DIR` must resolve outside every git work tree,
so variant text cannot be committed by accident. Ids match `^[a-z0-9][a-z0-9-]{0,39}$` and are not
`baseline` or `control`.

**Replay**, once per task, with three arms: `baseline`, `control` (a second run on the baseline
file) and the variant.

1. `factory bench prepare` gives each arm its own checkout. The arm's instruction file stays under
   `--variants DIR`, outside the checkout, so it never shows in the diff.
2. The harness runs the same model in each checkout with that arm's file in force.
3. `factory bench audit` runs unchanged.
4. `factory bench probe --repeat 3 --out FILE` writes one probe file per arm. `passed` is true only
   when every run passed; `flaky` is true when the runs disagree.
5. `factory bench package MANIFEST --task ID --arm baseline=DIR --arm <id>=DIR --probe-file
   baseline=FILE --probe-file <id>=FILE --variants DIR --model MODEL --out PKG` builds the variant
   pair. Build the control pair the same way with `--arm control=DIR --variant <id>`. The packet
   carries the manifest's task prompt for both arms, never an arm's brief. Masking is the first of
   two steps and does not decide what the judge may see: the check on the finished packet,
   described below, does. In both arms' diffs, changed-file names and probe output `package`
   masks, in this order:

   | Value | Token | Masked |
   |---|---|---|
   | a path to the variant's stored `files/` or `baseline/` copy | `<instructions>` | always behind the `--variants` path; a relative `<id>/files/...` where a path starts |
   | a line that is in one copy of a target and not the other, with or without its list marker, or any sentence of it | `<instruction-line>` | by length, see the next table |
   | the absolute `--variants` path and each arm's absolute workdir, as given and as resolved | `<variants>`, `<workdir>` | whatever stands before it (`-IDIR`, `--dir=DIR`, `file://DIR`); a directory one segment deep (`/app`) only where a path starts, so `a/app/main.py` in a diff header stays |
   | the variant id and the arm names, in any case | `<arm>` | as whole words: not next to a letter, digit, underscore or hyphen (`--<id>` and `<id>-old` stay) |

   A period or other sentence punctuation after a path ends it (`DIR.` is masked; `DIR.bak`,
   `DIR-old` and `DIR_old` are other paths).

   Output often glues a value to text that is not part of it. So a value also starts directly
   after a wrapper, and wrappers stack in any order: each starts where a value could, or directly
   after another wrapper. The wrappers:

   - an escaped newline, return, tab or control character, as a `repr` or a JSON log prints one
     (`x\nNo UI.`);
   - a colour code, raw or escaped (`\x1b[32m`); a value also ends before one;
   - a comment opener written without a space: the two to four slashes of a line comment
     (`//No UI.`, `///pass`), or `<!--`, `<%--` or `{-`, where the value also ends before the
     closer (`<!--pass-->`);
   - a flag that starts a token, with or without its letter (`-DIR`, `-IDIR`);
   - underscore emphasis or `~~` at a word edge (`_text_`, `__text__`, `~~text~~`; `snake_text`
     stays).

   So `///_No UI._`, `//__No UI.__`, `x\n-__No UI.__` and `\x1b[32m//_No UI._` are masked as
   `// _No UI._` is.

   What stands before the slashes tells a comment from a path. They open a comment at the start
   of a line, after an escaped newline or a colour code, or after whitespace, a diff marker or
   code punctuation (`call();//pass`). After a letter, digit, `:`, `.`, `~`, a backslash or a
   fifth slash they are part of a path or a URL, so `a//pass`, `https://pass`, `.//pass`,
   `case 1://pass` and `http://_No UI._` stay. So does a value that a `.` or `~` joins to the
   slashes (`//.pass`).

   A `--` comment written without a space is read as a flag before a name: `--pass` and `--<id>`
   stay, while `-- pass` and `--No UI.` are masked. Before a path or another wrapper it is a
   comment (`--DIR`, `--_<id>_`). A short bare word takes no flag and no emphasis on one side
   only, so `x -pass`, `_pass` and `pass_` stay, while `//_pass_` is masked.

   The packet shows the manifest's project, suite, task id, role, prompt and rubric unmasked, and
   a probe file's `returncode` and `duration_seconds` as written. So `package` refuses (exit 2):
   a variant id that is a word of the task prompt or rubric; a manifest field that names the
   `--variants` directory or an arm's workdir; a probe file whose `returncode` or
   `duration_seconds` is not a number; and a `--probe-file` written for another project, suite or
   task.

   **The check on the finished packet.** Before it writes anything, `package` reads the stored
   `files/` and `baseline/` copies again and looks for each private line (one that is in exactly
   one copy of a target and holds a letter or a digit) in the packet as it would be written. The
   check shares no rule with the masker. It is a plain, case-sensitive search with runs of
   whitespace read as one space, and it takes no account of what stands next to the text, so
   `\_No UI.\_`, `//\_No UI.\_` and `xNo UIy` all show the line `No UI.`. It searches
   every string in the packet (the prompt, the rubric, each arm's diff, changed-file names and
   probe output) and then the JSON and the Markdown text themselves.

   A packet shows a private line when it holds any of these:

   | Text | From the line `- Never push. Ask before any merge!` |
   |---|---|
   | the line as stored | `- Never push. Ask before any merge!` |
   | the line without its leading list, heading or quote markers | `Never push. Ask before any merge!` |
   | that text without the marks at its ends, however many there are: emphasis and code marks (`*`, `_`, `~`, `=`, a backtick), the backslash that escapes one, quotes (`"`, `'`, `“ ”`, `‘ ’`, `„ ‚`, `« »`, `‹ ›`) and brackets (`( )`, `[ ]`, `{ }`, `< >`); HTML tags (`<b>`, `</b>`, `<br/>`); and, when two or more words are left, the target of a link that ends it (`](docs/x.md)`, `][ref]`) | a line `**Never push.**` gives `Never push.`, and so do `(**“Never push.”**)`, `<b>Never push.</b>` and `[Never push.](docs/x.md)` |
   | each sentence of it, without the marks at its ends. A sentence ends at `.`, `!` or `?` when a space or the end of the text follows, directly or after closing markup | `Never push.`, `Ask before any merge!`. A line `**Never push.** No UI.` gives `Never push.` and `No UI.`, as do `<b>Never push.</b> No UI.`, `[Never push.](docs/x.md) No UI.` and `Never push.[1] No UI.`; `Say "Ready." No UI.` gives `Say "Ready.` and `No UI.` |
   | each of these that has two or more words, without its closing `.`, `!`, `?`, `;`, `:` or `,` | `Never push`, `Ask before any merge` |

   The rows apply again to what they give, so marks inside marks and sentences inside marks come
   apart too. A period inside a name, a version or a path ends no sentence: `Use v1.2 of
   calc.py now.` is one sentence.

   Closing markup is any number of these pieces, in any order and nested:

   | Piece | Examples |
   |---|---|
   | a mark or punctuation character, or a superscript digit | `**`, `”`, `)`, `¹` |
   | an HTML tag, or a whole element | `</b>`, `<br/>`, `<sup>1</sup>` |
   | the target of a link, whole: round or square brackets straight after a `]` | `](docs/x.md)`, `](docs/x.md "Title")`, `](docs/a\)b.md "Use ) here")`, `][ref]` |
   | a note in square brackets: numbers, a footnote or citation keys | `[1]`, `[1, 2]`, `[1-3]`, `[^1]`, `[^note]`, `[@key]` |
   | an attribute list in braces that starts with `#`, `.` or `:` | `{.rule}`, `{#id}` |

   So `**[<b>Never push.</b>](docs/x.md)**<sup>1</sup> No UI.` gives `Never push.` and `No UI.`.
   What a piece holds is no text of the line: `docs/x.md`, `1` and `ref` show nothing. A link of
   one word keeps its target, so the line `[Guide](docs/guide.md)` is not shown by `Guide`.

   The target of an inline link is read once, from the whole line, the way Markdown reads it: a
   destination, then after a space an optional title.

   | Part | Read as | Examples |
   |---|---|---|
   | destination | bare, with no space and its round brackets in pairs, or in angle brackets, where spaces and round brackets are plain | `docs/a(b).md`, `<docs/a b.md>`, `<docs/a)b.md>` |
   | title | in double quotes, single quotes or round brackets | `"Use ) here"`, `'First. Next.'`, `(First. Next.)` |
   | backslash | takes the next punctuation character out of the pairing; two of them are one backslash | `docs/a\)b.md`, `"Say \"hi\""`, and the `)` of `docs/a\\)` closes the target |

   The target ends at its own `)`, and nothing in it starts or ends a sentence. The line
   `[Never push.](docs/a\)b.md) No UI.` gives `Never push.` and `No UI.`, and so does
   `[Never push.](docs/x.md "Use ) here") No UI.`. The line
   `[Never push.](docs/x.md "First. Next.") No UI.` gives the same two and no `Next.`, so an arm
   that prints `Next.` gets its packet. An image (`![…](…)`) and a link straight after a word
   are read the same way.

   Brackets after a `]` that are no such target pair by nesting alone, and what they hold is
   read as text: a title with no quotes (`[Never push.](docs/x.md First. Next.) No UI.` gives
   `Next.` too), a quote that nothing closes, a `[` that a backslash escapes.

   An opening tag is markup when its name is closed in the same file, on that line or another,
   or is one HTML lets stand unclosed (`<br>`, `<hr>`, `<img>`, `<wbr>`, `<li>`, `<p>`, `<dt>`,
   `<dd>`, `<tr>`, `<td>`, `<th>`). Any other opening tag is text, so the placeholders in
   `Save it as <task>.<arm> now.` end no sentence and stay in the text.

   Other brackets after a period close nothing: a call or a cast (`v.(string)`), a glob
   (`src/*.[ch]`, `*.{js,ts}`), a slice or a word (`x.[0:2]`, `[sic]`). A piece that holds a
   letter or a digit closes a sentence only when a letter or a digit stands before the
   punctuation in the same word and no backslash escapes the punctuation, so `jq '.[0]'` and the
   pattern `v[0-9]+\.[0-9]+` end none.

   A text of one word counts only as written: the line `Stop.` is shown by `Stop.` and not by
   `Stop now`. That holds for a one-word sentence anywhere in a line. `Go on. Stop.` is shown by
   `Stop.` and by `Go on. Stop`, and not by `Stop now`: the last row takes the closing period
   off the whole line, and the word left at its end is no text of its own. Where a text holds an
   arm name or the variant id, the name in any letter case and `<arm>` both count, so a line
   whose name alone was masked is still found.

   The masker splits a line into sentences more narrowly than this check: it ends a sentence
   only where a space follows the punctuation directly. For the line `**Never push.** No UI.`
   it takes no sentence `No UI.`, so an arm that prints `No UI.` has that text left in place,
   and the check refuses the packet.

   When the packet shows one, `package` exits 1 and writes no file and no output directory. The
   message names where each line is stored and which field shows it, never the text:

   ```
   bench package: [instruction-visible] 1 instruction line of variant <id> can be read in the packet; nothing written
     docs/brief.md line 2 (files): arm <id> probe stdout
   ```

   The location is `judge-packet.json` or `judge-packet.md` when no field shows the line and only
   that file's own layout does. It is exit 1 and not 2 because it is a finding about what an arm
   produced, like `[judge-same-lab]`; the refusals above are about arguments and files the
   operator supplied.

   The search has no boundary rule, so it refuses packets a person would call clean. A private
   line of one short word (`ok`, `pass`, `terse`) is shown by any longer word that contains it
   (`book`, the packet's own `passed` key), and a private line that repeats the task prompt, the
   rubric or the packet layout refuses every packet for that variant. A one-word list item does
   the same: `- test` in a `factory.yml` counts as `test`, which nearly every probe prints. Then
   reword the line the message names and propose the variant again, or have the arm stop printing
   it; where the line is a config value that cannot be reworded, that variant gets no packet. Each tool
   already receives the instruction file; the packet is the one place it must not be read.

   Code that looks like closing markup is read as markup. A number in square brackets straight
   after a period reads as a note, and a bracket after a `]` as the target of a link: the line
   `Read x.[0] then stop.` counts `then stop.` as a sentence of its own, and a line that ends
   in `rows["a"]["b"]["c"]` also counts without `["c"]`. A call on an index whose arguments
   read as a destination and a title (`fns[i](x "First. Next.")`) has them left out like a
   link's. Titles outside an inline link are text: the reference definition
   `[ref]: docs/x.md "First. Next."` is shown by `Next.`.

   What the check does not find: an instruction in another letter case, reworded, quoted in part,
   broken across lines of a diff, with markup inside it (`No **UI**.`), encoded another way
   (`%20`, a zero-width character), or partly replaced by a token for another line or a path. It
   also sees no end of a sentence where no space follows the closing markup
   (`**Never push.**No UI.`, `Never push.<br>No UI.`), where the sentence ends in `…` and not in
   `.`, `!` or `?`, or where what follows the punctuation is none of the pieces above: a round
   bracket that is no link target (`Never push.(1) No UI.`), a destination with a bracket that
   nothing closes (`[Never push.](docs/a(b.md) No UI.`), a square bracket around a word
   (`Never push.[sic] No UI.`), or an opening tag that its file never closes
   (`Never push.<note> No UI.`). Such a line counts whole and without its closing punctuation,
   and `No UI.` alone does not show it. A note that stands before the punctuation stays in the
   sentence: `Never push[1]. No UI.` gives `Never push[1].` and not `Never push.`. It
   checks the two packet files only. `blinding-key.json` and the summary on stdout hold the
   variant id by design, and the variant id and the `--variants` path have no check of their own
   beyond the masks above.

   The rest of this step describes the masker. Where it says a text stays, the masker leaves it
   as written; if that text is a private line, the check above then refuses the packet.

   How much of an instruction line is masked depends on its length, since a short one is more
   likely to match unrelated code:

   | Line or sentence | Masked |
   |---|---|
   | 8 or more characters | wherever it appears between word boundaries |
   | shorter, two or more words, or one word with its closing `.`, `!` or `?` (`No UI.`, `No UI`, `Stop.`). A word is any run without a space that holds a letter or a digit, so it may carry punctuation of its own (`No I/O.`, `No C++`) | wherever it is not part of an identifier or a path (`No UI.md` and `docs/No UI/` stay) |
   | shorter, one word of 3 or more characters, bare (`pass`) or with punctuation of its own (`C++`, `I/O`) | as in the next row, and wherever it stands as a whole word that is not part of an identifier, a path or a hyphenated name (`status: pass` is masked; `compass`, `pass.py`, `--pass` and `pass-through` stay). A `-` that starts a line is a diff marker, so `-pass now` on a removed line is masked |
   | shorter, a code line or a word of 1 or 2 characters (`a + b`, `ok`) | only as a whole line, behind diff, comment or list markers; as all that a block comment holds (`x = 1; /* ok */`); as a whole quoted string, with or without escaped whitespace inside the quotes (`'ok\n'`, `\"ok\"`); or as a whole emphasised or coloured string (`**ok**`, `_ok_`). Quotes, emphasis and colour nest, and a comment opener may stand before them (`**_ok_**`, `//_ok_`). `return a + b`, `ok then` and `call(); //ok` stay |

   A whole line holds only markers besides the text: punctuation, spaces and colour codes, so
   comment openers stack (`<!--//ok-->`). A `.`, `/`, `\`, `~` or `<` directly before the text, or
   a `/` or `\` directly after it, makes it part of a path or a tag: `.ok`, `ok/` and `<ok>` stay,
   while `ok.` is masked. A whole line also starts after an escaped newline and ends before one
   (`first\nok\nlast`). A block comment counts as a line of its own only from its opener to its
   closer, so the glob in `ls build/* ok` opens none.

   A short sentence of one word is matched with its closing punctuation only: a line `Stop.` masks
   `Stop.` and leaves `Stop now` in the packet. Instruction lines are matched case-sensitively at
   every length.

   A code line is a short line that holds a symbol standing alone (`a + b`, `x = 1`) and does not
   close with `.`, `!` or `?`; with that close it is a sentence, and `A & B.` is masked with its
   closing punctuation only. Three other short forms stay in the last row: a line
   of two or more words with fewer than two letters (`x = 1.`), a single word of 1 or 2
   characters (`C#`), and a bare word that only `:`, `;` or `,` follows (`Note:`). Echoed inside
   a longer line, these are not masked, so the check on the finished packet refuses it.

   The mask matches text, so it does not see a directory written another way: relative to the
   home directory (`~/...`), percent-encoded, with escaped slashes (`\/`), in another letter case,
   or through a symlink other than the one given. Keep `--variants` and the workdirs under a path
   the arms' tools print in one form. It also masks the directory inside a longer path that
   happens to contain it (`/mnt/copy/DIR` becomes `/mnt/copy<variants>`).
6. `factory bench score --package PKG --verdict FILE` writes `PKG/score.json`, with the hash of
   `blinding-key.json` it read. It exits 1 with `[judge-same-lab]` when the judge and `--model`
   share a lab, and sets `judge_lab_checked: false` when either lab is unknown.

The mask removes names and verbatim lines, not behaviour: a variant that tells the model to add a
file or use a phrase shows in that arm's diff.

**Brief recipe.** For `subject: brief`, the harness builds each arm's prompt as the arm's brief
file (the baseline's or the variant's `files/<target>`) followed by the manifest's task prompt. The
judge packet still shows only the task prompt.

**Record.** `factory bench variant record --variant ID --project PROJECT --package PKG ...
--verdict V` reads every scored package and appends one `kind: bench-variant` event. A task with a
flaky arm in any of its packages is left out of both rows and counted in `excluded`. It prints the
variant's and the control's win-loss-tie rows against the baseline, counted from the judge's
blinded label, and sets no line between them: with a judge that picks a side at random, the
control row shows how far identical files drift. A `score.json` whose key hash, task, variant,
model or winner disagrees with the package's `blinding-key.json` is a tampered package (exit 2).
It refuses, writing nothing, on `[variant-changed]` (a variant key whose entries differ from
`variant.json`, or a control key whose baseline hashes differ), `[variant-mixed]`, `[no-score]`,
`[duplicate-task]` and `[judge-same-lab]`, which it checks again from the score's judge model and
the key's model; `--verdict pass` also needs one counted variant pair (`[no-comparison]`), one
counted control pair (`[no-control]`) and, on every counted pair, both `judge_lab_checked: true`
in `score.json` and a known lab for the judge and the model when checked again
(`[judge-unchecked]`). A flaky task's packages are not counted, so they are not checked.

**Compose.** `factory bench variant compose --id ID --parent A --parent B ... --project PROJECT
--suite SUITE --model MODEL` merges variants whose latest `bench-variant` event for that project,
suite and model is a `pass` with counted pairs, whose stored files are unchanged, which change
different targets (`[compose-overlap]`) and which were proven on the same manifest
(`[compose-mixed]`). The composition is `unprobed`: replay it like any other variant before a
person applies it.

**Status.** `factory bench variant status --variants DIR` lists each variant with its latest
verdict, or `unprobed`, and marks a row `stale` when its stored files changed since the event: a
changed `variant.json` entry, or stored bytes that no longer match the hashes in it.

A `bench-variant` event never counts as a `bench` verdict: `bench status`, `scorecard status`
`latest_bench` and `scorecard init --require-bench` read `kind: bench` only.

## Exit codes

0 clean / pass, 1 findings / probe fail, flaky or timeout / `[judge-same-lab]` / `[instruction-visible]` / a refused `variant record` or `compose`, 2 usage, IO, parse, schema or tampered-package error, 3 unsupported manifest, `variant.json` or blinding-key `version`.
