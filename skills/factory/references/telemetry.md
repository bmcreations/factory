# Telemetry

`bin/factory telemetry` reads a frozen atel scope and prints a digest of the tool actions in it:
which command shapes failed, which were retried, which inline scripts were run again and again,
and where a session sat idle. It is optional. A machine without atel loses nothing else, and the
digest never changes another command's output or exit code. It is never a stage, a check or a
gate: after `scorecard record`, the orchestrator may put the digest under the final report's
Found.

atel records what an agent's tools did. Its recordings are not redacted: a preview holds the
first 160 characters of a tool's input, and that can include secrets and file contents. Treat a
project's `.atel` folder as sensitive.

## Before you run it

Use a dedicated atel project whose capture excluded every protected repo (`never: read` or
`kind: secret` in `factory.yml`) for the whole time it recorded. A project with a mixed or
unknown capture history is not eligible. `telemetry` drops what it can recognize as protected,
but that is a second check: it cannot make an unsafe recording safe, and it cannot see a secret
that names no protected folder.

## Commands

```sh
factory telemetry --scope NAME [--run FILE] [--project DIR] [--config PATH] \
    [--min-repeats N] [--gap-seconds N] [--json]
factory telemetry --run FILE [--project DIR] [--config PATH] [--json]
```

- `--project` is the folder that holds `.atel`, by default the current one, with no search
  upward. It is always passed to atel, so `ATEL_PROJECT` has no effect.
- `--config` is the `factory.yml` whose protected repos are left out. It must load and validate.
- `--scope` names a scope made with `atel scope create`. A scope is a set of sessions and an
  upper sequence number; `telemetry` reads each session's actions up to that number.
- `--run` is the run log. With `--scope`, only actions inside the run's window (first `ts` to
  last `ts`, both included, to the fraction of a second the log gives) are digested, and each
  gap is labelled with the stages running at its start. Alone,
  it lists the sessions whose span overlaps the run and prints the `atel scope create` line that
  would freeze them. `telemetry` never runs that line; creating a scope is the operator's step.
  A session ingested after the run can carry its ingest time as `started_at` and is missed; add
  it to the scope by id.
- `--min-repeats` (default 3) is how many runs or failures make a candidate. `--gap-seconds`
  (default 300) is the shortest gap reported. Both need `--scope`.

Exit 0 for a digest, a session list or `telemetry: not available (<reason>)`. Exit 2 for bad
flags, an unreadable run log or `factory.yml`, and exit 3 for an unsupported `factory.yml`
version. It never exits 1: a candidate is not a finding.

## What it reads, and what it refuses

It runs `atel --json --project DIR` with `scope show`, `sessions` and `actions` only, as an
argument list with no shell and a 30-second limit per call. It never runs a command that writes
or captures.

Every path is resolved as the file system reads it, with each link followed before a `..` is
applied, and is also checked as written with its `..` collapsed. This holds for the config's own
folder, each protected repo's `path`, the `--run` log, the project and a session's working
directory, so `hop/../vault` where `hop` is a link is protected where it really lies.

Before atel starts, it resolves the project, `.atel`, the database and the scope manifest. If any
of them lies inside a protected repo, leaves the project through a link, or cannot be checked,
the answer is "not available" and atel is never started. The same holds when `atel` is not on
`PATH`, the project has no `.atel/events.sqlite`, the scope is missing or empty, or atel exits
non-zero, times out or prints output this version does not read: among others an action `state`
other than `proposed`, `denied`, `started` and `result_observed`, or a `source_timestamp` that is
present (not null) but not a time. Neither falls back to another value. atel's own messages are
not passed on. A `--run` log inside a protected repo, reached directly or through a link, gets
the same answer before it is opened.

A session whose working directory is missing or inside a protected repo is dropped before any of
its actions are requested. An action whose preview names a protected repo, by its absolute path
or by its folder name as a path component (the name as written and the name of the folder it
resolves to), is dropped before anything else is done with it. A folder name shared with an
unprotected folder drops more than it must.

## What a digest holds

Every action is reduced to a shape from a fixed table, and only the shape leaves the process. No
preview, argument, path, output or generation time is printed or stored.

- A shell tool's preview is parsed with a restricted grammar: quotes, backslash escapes, and
  `&&`, `||`, `;` and `|` between simple commands. Anything else (a substitution, redirection,
  comment, brace, background `&`, unmatched quote, keyword or line break) leaves the whole action
  unparsed. So does a preview that reaches the 160-character cut, or one of any tool that says
  it was cut: `[truncated`, `(truncated`, `<truncated` in any case, an ellipsis character `…`,
  or a trailing `...` (a `...` inside a word, as in `git diff main...HEAD`, is read). An
  unparsed action is counted in coverage and is never a failure, a retry or an id in a row.
- Leading `NAME=value` assignments are skipped. The shape is the command's program, with its
  subcommand when the table lists it (`git push`, `gh pr`), its inline form for an interpreter
  (`python3 -c`, `node -e`), or `script:.sh` and `script:.py` for a script path. An unlisted
  subcommand gives the program alone. A wrapper such as `sudo` or `env`, an unknown program, and
  a quoted command word give `other`.
- Another tool gets a fixed label such as `tool:read_file`, or `other`.
- `other` is counted in coverage only, so it never forms a row or a retry.

An action is `failed` when its exit code is non-zero or `tool_error` is true, `ok` when its exit
code is 0, `denied` when atel recorded it denied, and `unknown` otherwise. Unknown is never
counted as ok, and denied and unknown are never evidence of failure.

The sections, each sorted by its first count and then by shape and cut at 20 rows:

1. Coverage: the scope and its sequence bound; sessions by harness and how many were dropped;
   actions read, dropped as protected, outside the run's window, unparsed and digested; outcomes;
   how many times came from the event's own timestamp rather than atel's receive time.
2. Failing commands: per shape with a failure, the failures, the total and the exit codes.
3. Retries: within one session and agent, an action that follows a failure of the same shape with
   no ok between them. Per shape, how many retries repeated the failed preview exactly, how many
   changed it, and the longest run.
4. Ad hoc scripts: per inline-interpreter shape, runs and sessions.
5. Gaps: within a session, adjacent actions at least `--gap-seconds` apart; the count, the total
   and the five longest, with the shape on each side. Gaps are ranked by their exact length and
   then printed in whole seconds, so a 300.9 s gap comes before a 300.1 s one.
6. Candidates: `adhoc-repeat` for an inline script run at least `--min-repeats` times,
   `retry-chain` for a longest retry run of 2 or more, and `always-fails` for a shape with at
   least `--min-repeats` failures and no ok. They are printed for a person to act on; `telemetry`
   writes no file.

Each row ends with up to three atel action ids, lowest sequence first, for `atel action ID`. A
scope with nothing digested prints `no data`, which is not a clean result. `--json` prints the
same digest as one object under `telemetry`, with `available` true, or false and a `reason`.

## Limits

- A digest covers only the sessions someone arranged to capture. atel captures a few harnesses
  natively; any other has to be fed through `atel ingest`.
- atel's receive time is the ingest time for a session ingested after the fact, so its gaps and
  window checks are only as good as the events' own timestamps.
- The thresholds are not measured on real scopes yet. They are flags, not config keys, so they can
  be tuned without a schema change.
