# Guard hook

The plugin ships a `PreToolUse` hook that enforces what a project's `factory.yml` says about its
repos. It reads the file under the same three names the tool looks for, in the session's project
folder only; a project with none of them pays a shell file test and starts no Python. It is a
backstop against an agent's slip, not a security boundary.

| Rule | Declared by | Denies |
|---|---|---|
| `never-edit` | `never: edit` on a repo | `Edit`, `Write` and `NotebookEdit` under the repo's path |
| `never-read` | `never: read` on a repo | those, plus `Read`, `Grep`, `Glob`, and a `Bash` command that names a path inside the repo |
| `checkout` | `kind: orchestrator` on a repo | an edit tool writing a file git tracks or would track in the repo's main checkout, or anything under its git directory |

The repo that owns a path is the declared repo whose resolved `path` is its longest prefix, or, when
the path reaches a repo's folder under another spelling (a case variant on a case-insensitive volume,
the `/System/Volumes/Data` firmlink), the repo whose folder has the same device and inode as one of
the path's existing parent folders. The
`checkout` rule passes linked worktrees, nested repos the config does not declare, ignored paths,
and the entries of the repo's optional `guard.allow` list (repo-relative; a trailing `/` means the
folder and never matches a file of that name). A denial is one JSON object on stdout whose reason starts `factory guard [<rule>]` and says
how to lift it; an allow is no output. Every error (bad input, no parser yet, a config that fails
`validate`, git missing, failing or slow) lets the call through.

The hook parses no YAML on a tool call. It compiles the rules with `factory guard --json` once per
config content, project folder and plugin version, and caches the result under the plugin's data
folder. A config that fails `validate` stays off until it changes; a missing dependency, a crash of
`bin/factory` or a git that fails while compiling is not cached, so the guard turns on once it is
fixed. Compiling
needs Python 3.10+ with PyYAML and jsonschema: the hook uses its own `python3` when it has both,
and otherwise a `SessionStart` hook builds a venv there in the background from `requirements.txt`.
When the guard is off, the session starts with one message saying why. When git fails in the project
folder (a `safe.directory` refusal, say), the message says the rules recompile on every tool call and
quotes git's first line.

**Escape hatch.** Start the session with `FACTORY_GUARD_ALLOW` set to a comma-separated list of
`checkout`, `never-edit`, `never-read`, or `all`; each rule named is skipped for that session. A
Bash command cannot set it, because the hook does not run inside that command. A project that had
its own variable keeps it through `guard.allow_env`: when the variable it names is `1`, that repo's
`checkout` rule is skipped.

```yaml
repos:
  - {id: hub, path: ., kind: orchestrator, base_branch: main, guard: {allow: [notes/, local.json], allow_env: HUB_ALLOW_EDITS}}
```

Limits:

- A Bash command can edit anything: `sed -i`, a redirect or `git apply` passes both edit rules.
  The Bash read check splits the command on whitespace and shell punctuation and misses at least a
  path built from a variable, a glob or a command substitution; `cd` into the repo followed by a
  relative path; a recursive command run on a parent folder (`grep -r`, `find .`, `tar`, `rg`); a
  script or interpreter that opens the file itself; a path with spaces; and an argument that is the
  repo's folder itself (`ls vault`, `grep -r x vault`, `cp -r vault /tmp`), since only a path below
  it counts, so that `cd vault` passes.
- Not checked: `Grep` or `Glob` rooted above a `never: read` repo, file tools from MCP servers, a
  linked worktree of a `never` repo outside its declared path, and any folder `factory.yml` omits.
- A session started in a nested clone finds no config and runs unguarded. One in a worktree reads
  that worktree's `factory.yml`, so a branch that edits `repos` changes its guard.
- The guard is off until a parser exists (about 3 s into the first session after an install) and
  whenever the config fails `validate`.
- A hard link to a file in a `never` repo is a different path and passes. On a case-insensitive
  volume `guard.allow` entries still compare case-sensitively, so `NOTES/a.md` is denied when only
  `notes/` is listed.
- A main checkout that is itself a linked worktree (of a bare repo, say) passes the `checkout` rule.
- Only Claude Code runs the hook, so a project's own permission rules are still needed beside it,
  and projects that allow any main session provider (Codex, Antigravity/Gemini, T3 Code) should pair
  it with `AGENTS.md` and `.agents/rules/` so every provider enters the factory on turn 1.
- The hook arrives with the installed plugin, not with the tool version a project's CI pins. A
  config that uses `guard` fails `validate` on 0.4.7 and earlier, so it gains the key in the same
  change that moves its CI to 0.4.8.
