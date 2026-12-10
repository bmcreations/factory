# Spec: the factory guard hook

## GOAL

The plugin ships a Claude Code `PreToolUse` hook that enforces what a project's `factory.yml`
already says about its repos: no edits in a `never: edit` repo, no reads or edits in a
`never: read` repo, and no edits to tracked files in the main checkout of a `kind: orchestrator`
repo. A project with no `factory.yml` gets no hook work, and every error lets the tool call through.

## DONE MEANS

- On the example project under Tests, each row of the table under "Deny output" produces the
  decision shown, and a denied call prints exactly one JSON object and exits 0.
- In a project with none of the three config names, the hook starts no Python process. With one,
  a `Read` decision on a cache hit imports none of `yaml`, `jsonschema`, `subprocess`.
- Bad stdin, a missing parser, a config that fails `validate`, a git failure and a timeout all end
  in exit 0 with no decision.
- `factory guard` prints the rules a config yields, with one test per exit code.
- Every command in Acceptance passes, and the other commands print what 0.4.7 printed, except
  the not-found message and eight help strings, which name three config paths (decision 2).

## NEVER

- The hook never exits 2, never sets `onFailure: "block"`, and never asks (`permissionDecision`
  is `deny` or absent). It writes only under its cache directory, and never edits the project.
- No real project's name, repo, platform or environment variable in `hooks/`, `bin/factory`, the
  schema, skill text, fixtures or this spec. Fixtures use `alpha`, `app`, `old-copy` and `vault`.
- `bin/factory` still imports no `subprocess`. Every git call lives in `hooks/guard.py`.
- No key is added to `schema/factory.v1.schema.json`. The tool still reads no `x-` key.
- No doc calls a rule a security boundary. The hook is a backstop, and the README lists its limits.
- The hook never reads or prints the contents of a path it guards.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where (at `4296cfb`) | This spec |
|---|---|---|
| `repos[].never: edit\|read` and `repos[].kind`, declared and validated | `schema/factory.v2.schema.json` (repo object); `semantic_checks`, `bin/factory:256` | enforced for the first time; nothing reads them today |
| Config discovery by name | `CONFIG_NAMES`, `bin/factory:49`; `discover_config`, `:117` | gains `factory/factory.yml`; the hook looks for the same three names |
| Load, version check, validation | `load_config`, `:158`; `check_config`, `:535` | reused by the new `factory guard` command |
| SHA-256 of the config's bytes | `record_config`, `:1966` | the same hash keys the hook's compiled rules |
| A checkout guard a project writes for itself: one hook script with a hard-coded allow list and env var | outside this repo, in the project's own `.claude/` | generalized: the `checkout` rule does the same job with the repo, the allow list and the env name read from `factory.yml` |

## Build order, version and owned paths

One PR, branch `feat/factory-guard`, base `main` at `4296cfb` (0.4.7). No slices. Version
**0.4.8**; if `feat/factory-derive` lands first, whichever lands second takes the next number. Not
0.5.0, which `AGENTS.md` keeps for dropping version 1. Order: schema key and `validate` checks,
`factory guard`, `hooks/guard.py` with tests, `hooks/hooks.json`, docs.

`AGENTS.md` keeps `bin/factory` one file. The hook is a second file on purpose: it runs on every
matched tool call, so it must start without `bin/factory` (3,751 lines) or its two dependencies.

- New: `hooks/hooks.json`, `hooks/guard.sh`, `hooks/guard.py`, `tests/test_guard.py`,
  `tests/bench_guard.py`, `tests/fixtures/guard/`.
- `bin/factory`: `CONFIG_NAMES` and the eight help strings that list it, the `guard` parser and
  `cmd_guard`, two checks in `v2_checks`, the docstring usage line.
- `schema/factory.v2.schema.json`, `skills/factory/references/factory.default.yml`, `README.md`,
  `AGENTS.md`, `skills/factory/SKILL.md`, `.claude-plugin/plugin.json` (version).

## Wiring

`hooks/hooks.json` is loaded from the plugin root without a `plugin.json` entry. Three hooks:

| Event | Matcher | Command | Timeout |
|---|---|---|---|
| `PreToolUse` | `Read\|Edit\|Write\|NotebookEdit\|Grep\|Glob\|Bash` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh"` | 10 s |
| `SessionStart` | `startup\|resume` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh" --prepare` | 10 s |
| `SessionStart`, with `async: true` | `startup\|resume` | `sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh" --build` | 120 s |

`guard.sh` exits 0 unless one of the three config names is a file under the project dir and
`python3` is on `PATH`; then it runs `exec python3 "$CLAUDE_PLUGIN_ROOT/hooks/guard.py" "$@"`.
`guard.py` uses only the standard library and no syntax newer than Python 3.9, because `python3`
on `PATH` may be the system one. Its body runs inside one `try`; any exception exits 0 silently.

## Finding the config and resolving paths

| Step | Rule |
|---|---|
| Config | The first of `factory.yml`, `docs/factory.yml`, `factory/factory.yml` that is a file under `$CLAUDE_PROJECT_DIR` (the hook's working directory when unset). No walk up to parent folders |
| Config root R | The directory the search started in, not the file's own directory, so a repo `path` means the same thing under all three names |
| Roots | `path` values resolve against R and, when R is a linked git worktree, also against R′, the main checkout of R's repo (the parent of `git rev-parse --git-common-dir`). A worktree holds the repo's tracked files but not the sibling clones beside the main checkout, so without R′ a `never` rule would guard a folder that is not there and miss the real one |
| Target | The tool's path with `~` expanded, joined to the call's `cwd` when relative, then `os.path.realpath`. R, R′ and each `root/path` get the same treatment |
| Owner | The declared repo whose resolved directory is the longest prefix of the target, on a path-separator boundary, over both roots. A nested repo wins over the outer one, and `old-copy-2/` is not inside `old-copy/` |

## Rules

| Tool | Path checked | `never-edit` | `never-read` | `checkout` |
|---|---|---|---|---|
| `Edit`, `Write` (`file_path`), `NotebookEdit` (`notebook_path`) | the field | deny | deny | may deny |
| `Read` | `file_path` | allow | deny | allow |
| `Grep`, `Glob` | `path` (the call's `cwd` when absent); for `Glob` also the part of `pattern` before its first wildcard | allow | deny | allow |
| `Bash` | pieces of `command` (below) | not checked | deny on a mention | not checked |

**`never-edit` and `never-read`** apply when the owner repo declares `never: edit` or
`never: read`. They are prefix tests on resolved paths, run first, with no git call. `never: read`
includes the edit block.

**`checkout`** applies when the owner repo has `kind: orchestrator` and the tool is an edit tool.
The first matching step decides:

| # | Test | Decision |
|---|---|---|
| 1 | The target's repo-relative path is on the repo's allow list | allow |
| 2 | `git -C <nearest existing folder> rev-parse --path-format=absolute --git-dir --git-common-dir --show-toplevel` fails | allow |
| 3 | Its common dir is not the orchestrator repo's (an undeclared repo nested in the checkout) | allow |
| 4 | Its git dir differs from its common dir (a linked worktree, wherever it sits) | allow |
| 5 | `git check-ignore -q -- <path>` in the checkout: exit 0 allows, exit 1 **denies**, anything else allows | |

So "tracked" means a path git tracks or would track: a new file that no ignore rule covers is
denied (decision 3). Git runs with `GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE` and
`GIT_INDEX_FILE` removed from its environment and a 2 s timeout per call.

**Bash, best effort.** The command is split on whitespace and on the characters
``' " ` ; | & < > ( ) $ = : , { }``. Each piece is resolved like any target against the call's
`cwd`, and the `cwd` itself is added. If any of them is inside a `never: read` repo the call is
denied, whether it reads or writes, since the hook cannot tell. Nothing parses the shell language,
so the check misses at least: a path built from a variable, a glob or a command substitution; `cd`
into the repo followed by a relative path; a recursive command run on a parent folder (`grep -r`,
`find .`, `tar`, `rg`); a script or interpreter that opens the file itself; a path with spaces.

## Getting a parser without paying for it on every call

The hot path never parses YAML. It reads compiled rules from a JSON cache and asks `bin/factory`
only when the cache has no entry.

| Piece | Behaviour |
|---|---|
| Cache | `${CLAUDE_PLUGIN_DATA}/guard/` (`${XDG_CACHE_HOME:-~/.cache}/factory-guard/` when unset). One file per key; the key is the SHA-256 of a format number, R and the config's bytes. It holds each repo's `id`, resolved directories, `kind`, `never`, `allow`, `allow_env`, and the orchestrator repo's common dir. Written to a temp file and renamed. Nothing prunes it |
| Miss | The hook runs `<interpreter> bin/factory guard --config <file> --json` with a 5 s timeout, adds R′ and the common dir with two git calls, writes the entry, then decides |
| Interpreter | First `${CLAUDE_PLUGIN_DATA}/venv/bin/python`, when the marker beside it holds the SHA-256 of the plugin's `requirements.txt`. Otherwise the hook's own interpreter, when it is 3.10 or later and `importlib.util.find_spec` finds `yaml` and `jsonschema`. Otherwise none |
| `--build` (at `SessionStart`, async) | When neither interpreter qualifies, builds that venv: `python3 -m venv` in a temp folder, `pip install --require-hashes -r requirements.txt` (8 pinned packages), the marker, one rename, under a lock file. It is an async hook because a hook that runs in the background cannot hold up the session, and its output is ignored. This is a network install the user did not type (decision 8) |
| Guard off | With no interpreter, or a config that fails `validate`, calls pass. `--prepare` builds nothing; it prints one `systemMessage` line per session start naming the cause: no Python 3.10+, build running, build failed, or the config's first error. A failed config is cached by key so later calls do not recompile |

## `factory guard`

`factory guard [--config PATH] [--json]` loads and validates the config as `validate` does, then
prints `guard: N rules from <file>` and one line per rule, such as `never-edit  old-copy
old-copy`. With `--json` it prints the object the hook caches: `format`, and per repo `id`, `path`,
`kind`, `never`, `allow`, `allow_env`. It resolves no paths, runs no git, and reads both versions.

| Code | Means |
|---|---|
| 0 | rules printed (possibly `guard: 0 rules`) |
| 1 | the config has validation errors; they are printed as `validate` prints them, and no rules |
| 2 | usage, a missing or unreadable file, YAML that does not parse |
| 3 | a `version` this tool does not support |

## Schema: the allow list

One optional key on the version 2 repo object, shown in the example config this spec uses
throughout (`tests/fixtures/guard/alpha.yml`, one repo per rule and one under none):

```yaml
repos:
  - {id: alpha, path: ., kind: orchestrator, guard: {allow: [notes/, local.json], allow_env: ALPHA_ALLOW_EDITS}}
  - {id: app, path: app, kind: app, base_branch: main}
  - {id: old-copy, path: old-copy, kind: stale, never: edit}
  - {id: vault, path: vault, kind: secret, never: read}
```

`guard` accepts only `allow` and `allow_env` (`^[A-Z][A-Z0-9_]*$`, optional). An `allow` entry is
a repo-relative path; a trailing `/` means the folder and everything below it. `validate` adds two
errors: `[guard-kind]` for `guard` on a repo whose kind is not `orchestrator`, and `[guard-allow]`
for an entry that is absolute, empty or contains `..`.

It is not an `x-` key, because the schema promises the tool reads none and a misspelt one would
switch the list off without a word. It is not a version 3, because a bump would send every project
through `migrate` for one optional key. The cost: the repo object has `additionalProperties:
false`, so a file that uses `guard` fails `validate` on 0.4.7 and earlier.

**Escape hatch.** `FACTORY_GUARD_ALLOW`, read from the environment the session was started with,
is a comma-separated list of `checkout`, `never-edit`, `never-read`, or `all`; a named rule is
skipped for the session. A Bash command cannot set it, because the hook does not run inside that
command's environment. A project keeps an older name through `guard.allow_env`: when the variable
it names is `1`, that repo's `checkout` rule is skipped, and the plugin carries no project's name.

## Deny output

A deny is this object on stdout with exit 0. An allow is no output with exit 0.

```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "factory guard [checkout]: README.md is a file git tracks or would track in the main checkout of alpha (/work/alpha). Change it in a linked worktree and land it by PR; do not make this write another way. To lift the rule, the user starts the session with FACTORY_GUARD_ALLOW=checkout or ALPHA_ALLOW_EDITS=1."}}
```

The other two read `factory guard [never-edit]: <path> is in repo <id>, which <config> marks
never: edit. To lift the rule, the user starts the session with FACTORY_GUARD_ALLOW=never-edit.`,
and the same with `never-read`. Worked cases, for a session in the main checkout `/work/alpha`:

| Call | Decision |
|---|---|
| `Write` `README.md` (tracked) | deny `checkout` |
| `Write` `new.txt` (untracked, not ignored) | deny `checkout` |
| `Write` `build/out.txt` (ignored), `notes/a.md`, `local.json` (allow list) | allow |
| `Write` in `/work/alpha-wt/` (linked worktree), in `app/` (declared, no rule), or in `nested/` (undeclared, its own `.git`) | allow |
| `Edit` `old-copy/a.txt`; `Read` `old-copy/a.txt` | deny `never-edit`; allow |
| `Read` `vault/key`; `Grep` with `path: vault`; `Bash` `cat vault/key` | deny `never-read` |
| `Bash` `cd vault && cat key`; `Bash` `grep -r token .` | allow (stated misses) |
| `Write` `README.md` with `FACTORY_GUARD_ALLOW=checkout`, or with `ALPHA_ALLOW_EDITS=1` | allow |

## Numbers

Defaults that set a count or a threshold, and what each yields on `factory.default.yml` and on
the example config under Schema. The example project tracks 3 files (`.gitignore`, `README.md`,
`factory.yml`), ignores `build/`, and has one linked worktree, `alpha-wt`:

| Default | `factory.default.yml` (1 repo) | Example config (4 repos) |
|---|---|---|
| 3 config names in the project dir | found under any of the 3 | the same. With today's 2 names, a project that keeps the file at `factory/factory.yml` yields 0 files and the hook does nothing |
| `never: edit` repos | 0 | 1 (`old-copy`): the 3 edit tools are denied under `old-copy/`; reads pass |
| `never: read` repos | 0 | 1 (`vault`): all 7 matched tools are denied under `vault/` |
| `kind: orchestrator` repos | 0 | 1 (`alpha`): edits are denied to its 3 tracked files and to any new unignored file in the main checkout; `alpha-wt` stays editable |
| Repos under no rule | 1 (`app`) | 1 (`app`) |
| Allow list entries | none | 2 (`notes/`, `local.json`); neither is ignored, so only the list frees them |
| Cache entries, about 1 KB each | 1 | 1 per root that runs a session: 2 |
| Timeouts: hook 10 s, compile 5 s, git 2 s per call, venv build 120 s | no git call | 2 git calls per `checkout` decision, 2 more on a cache miss. One venv build took 3.25 s and 17 MB with a warm pip cache |
| The config must pass `validate` or the guard is off (decision 9) | passes `--strict` | passes |

On the default file every rule count is 0: the hook loads the rules, finds none and allows every
call. A project gets a guard only by declaring a `never` or a `kind: orchestrator` repo.

Latency targets, p95 over 40 runs on one Mac (Apple M5 Pro; `python3` is 3.15.2):

| Case | Target | Measured parts (p50 / p95 ms) |
|---|---|---|
| No config in the project | no Python process | `sh` file test 6.8 / 9.9 |
| Warm decision, no git (`Read`, `never` rules, edits outside the checkout) | 40 ms | Python start plus JSON, hash and `realpath` 22.3 / 28.7 (27.7 / 30.4 on the system 3.9) |
| Warm decision with git (edit inside the orchestrator main checkout) | 75 ms | the above with `subprocess` 33.2 / 39.6; `rev-parse` 7.5 / 9.0; `check-ignore` 8.7 / 9.7 |
| Cache miss (once per config content and root) | 300 ms | `bin/factory validate` on a 16 KB, 14-stage config 121.1 / 133.8 |

`tests/bench_guard.py` measures the four as the wall time of the hook as a subprocess,
prints p50 and p95, and exits 1 over a target. It is run by hand, since CI runner timing would
make a unittest flaky. The suite's deterministic stand-in: under `-X importtime`, a `Read`
decision on a cache hit lists none of `yaml`, `jsonschema`, `subprocess`.

## Limits, as the README states them

- A Bash command can edit anything: `sed -i`, a redirect or `git apply` passes both edit rules.
  The Bash read check has the misses listed under Rules.
- Not checked: `Grep` or `Glob` rooted above a `never: read` repo, file tools from MCP servers, a
  linked worktree of a `never` repo outside its declared path, and any folder `factory.yml` omits.
- A session started in a nested clone finds no config and runs unguarded (decision 1). One in a
  worktree reads that worktree's `factory.yml`, so a branch that edits `repos` changes its guard.
- The guard is off until a parser exists (about 3 s into the first session after an install) and
  whenever the config fails `validate`.
- Only Claude Code runs it, and a project's own permission rules are still needed beside it.

## Upgrade and compatibility

- The hook arrives with the installed plugin, not with the tool version a project's CI pins. A
  project checks the installed plugin is 0.4.8 or later, and sees a denial whose reason starts
  `factory guard`, before it removes a guard of its own. Both can run side by side meanwhile.
- A config gains `guard` in the same change that moves its CI to 0.4.8, since 0.4.7 rejects the key.
- A project that declares no `never` or orchestrator repo sees no change in behaviour.

## Tests

`tests/test_guard.py` builds the example project per test: a temp git repo with the fixture as
`factory.yml`, the folders `app/`, `old-copy/`, `vault/` and `nested/`, and a linked worktree. It
pipes a payload to `guard.py` under `sys.executable`, with `CLAUDE_PLUGIN_DATA` in a temp folder.

| Group | Cases |
|---|---|
| `checkout` rule | tracked file; new trackable file; relative path; `notebook_path`; ignored path; allow-listed folders; nested repo; linked worktree (and a session in the worktree still denies a main-checkout edit); worktree inside the checkout; path outside; sibling folder with a shared prefix; escape variable; bad stdin |
| `never` rules | each row of the Rules table; `never: read` blocks `Write`; a `Glob` whose `pattern` starts inside the repo is denied and one that starts with a wildcard above it is not; a nested declared repo wins over the outer one; a rule reached through R′ from a worktree session |
| Bash | the three denials and two stated misses in the worked table; a quoted path and `--file=vault/key`; a command whose `cwd` is inside the repo |
| Escape | each rule name, `all`, an unknown name (ignored), `allow_env` set to `1` and to `0` |
| Fail open | no config; a config at each of the three names; no interpreter (guard off, no output); an invalid config (negative entry written once); git missing from `PATH`; a cache directory that is not writable |
| Cache | a second call starts no child process; an edited config recompiles; two roots with the same bytes get two entries |
| `factory guard` | exit 0 with rules; exit 0 with `0 rules` on `factory.default.yml`; exit 1, 2 and 3; `--json` equals what the hook cached; `[guard-kind]` and `[guard-allow]` |
| Shape | `hooks/hooks.json` parses and names files that exist; the hook's config names equal `CONFIG_NAMES`; `ast.parse(source, feature_version=(3, 9))` accepts `guard.py`; the import check above |

Unchanged: `python3 -m unittest` at `4296cfb` prints `Ran 460 tests` and `OK` (about 288 s).

## Docs

- `README.md`: a `factory guard` row in the tool table, a "Guard hook" section (rules, escape
  hatch, the Limits above), and `Version 0.4.8.`
- `skills/factory/SKILL.md`: Start step 1 lists the three config locations, and one sentence says
  a guard denial is answered by working in a worktree or asking the user.
- `factory.default.yml`: `guard` as a commented example. `AGENTS.md`: `hooks/guard.py` stays
  standard-library only and Python 3.9 compatible, and `guard --json` gains any key it reads.

## Acceptance

```sh
python3 -m unittest tests.test_guard
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory guard --config tests/fixtures/guard/alpha.yml
bin/factory preflight docs/specs/factory-guard.md --header-only
claude plugin validate .
python3 tests/bench_guard.py
```

One manual check, reported with the PR: with `claude --plugin-dir .` in a throwaway orchestrator
checkout, a `Write` to a tracked file is denied in the main session and from a subagent.
This spec takes four things from the hooks reference without a live check: `NotebookEdit` sends
`notebook_path`; `CLAUDE_PLUGIN_DATA` is set in a plugin hook's environment; a `systemMessage`
from a `SessionStart` hook reaches the user; `PreToolUse` fires for a subagent's tool calls. The
implementer confirms each in that session, by dumping one hook payload per tool and the hook's
environment, before wiring, and reports any that fails instead of working around it.

## Open decisions

The owner approved the defaults of 1 to 10 and settled 11 (see "Changes after approval").

| # | Decision | Default | The other choice |
|---|---|---|---|
| 1 | Where the hook looks for the config | the project dir only | walk up parent folders: guards a session started in a nested clone, but starts Python (about 23 ms) on every matched call in every project on the machine |
| 2 | `factory/factory.yml` joins `CONFIG_NAMES` for every command | yes, one list | the hook alone knows the third name |
| 3 | A new file git would track is denied in the main checkout | yes | deny only paths already in the index, at one more git call |
| 4 | `Grep` and `Glob` count as reads | yes | check `Read` and Bash only |
| 5 | Any Bash mention of a `never: read` path denies; Bash is not checked for the edit rules | yes | add a list of write commands, which would still miss |
| 6 | `repos[].guard` is an additive version 2 key | yes | an `x-` key, or version 3 (see Schema) |
| 7 | `FACTORY_GUARD_ALLOW` takes rule names, and `allow_env` keeps a project's old name | both | drop `allow_env`; the project renames its variable |
| 8 | The venv is built at session start without asking | yes, hash-pinned | print the command and stay off until the user runs it; or read the `repos` block with a small standard-library reader, which needs no venv but is a second YAML parser to keep right |
| 9 | A config that fails `validate` turns the guard off | yes, with the message | enforce whatever `repos` parses |
| 10 | A project that had its own checkout hook deletes it once the plugin's guard is seen working | yes | keep it as a fallback for sessions without the plugin, with two guards to maintain |

## Changes after approval

From the owner's review (2026-12-10): project-specific numbers and migration moved out of this
spec. The defaults of decisions 1–10 stand as written.
Decision 11 asked whether this spec should name the first adopting project. Settled: it names
none, and each project's migration lives in its own repo.

### From the review of the implementation (rounds 1 and 2)

Where the code now differs from the text above:

- Cache key: sha256 of the format, the plugin version, R and the config bytes. The interpreter
  path stays out, so the 3.9 hook reads the entries the venv wrote.
- `common` may be null in an entry; the hook then asks git at decision time.
- Cached errors: exit 1 with a validate error line, exit 3, and exit 2 for a YAML parse error. Not
  cached: a missing dependency, an unreadable file, any other exit 2, a crash (exit 1 with a
  traceback), a timeout, and a compile where rev-parse fails although a `.git` exists at or above R.
  An entry with missing keys is a miss.
- Owner lookup: after the longest prefix, the hook walks the target's existing parents and matches
  them to repo folders by (st_dev, st_ino), so case variants, the `/System/Volumes/Data` firmlink
  and a symlink swapped in after caching resolve to the declared repo.
- The `checkout` rule also denies anything under an orchestrator repo's git directory, matched the
  same way: "factory guard [checkout]: <path> is inside the git directory of <repo> (<dir>). Change
  the repo through git commands, not by editing its git directory. To lift the rule, the user starts
  the session with <lift>."
- `guard.sh` no longer execs Python and always exits 0.
- A `guard.allow` entry ending in `/` matches only paths below that folder.
- `validate` adds `[guard-allow-env]` (allow_env names `FACTORY_GUARD_ALLOW`), a warning when
  allow_env is a generic shell variable (SHLVL, PATH, HOME, PWD, USER, SHELL, TERM, LANG), and
  `[guard-same-folder]` for two repos whose paths are one existing folder.
- `--prepare` says a build is running only while one holds the lock, names `venv.failed` when the
  last build failed, and, when git fails in R, says the rules recompile on every call with git's
  first stderr line. The build removes stale `venv.tmp-*` and `venv.old-*` folders.
- Limits add hard links, case-sensitive `guard.allow` entries on a case-insensitive volume, and a
  main checkout that is itself a linked worktree (of a bare repo). A `never: read` repo's folder
  named alone in a Bash command (`ls vault`) passes, as Limits records.
- New test groups: aliases (case, firmlink, symlinks, `~`), cache recovery (git failing at compile,
  missing dependency, crash, malformed entry, plugin version), and the venv build.
