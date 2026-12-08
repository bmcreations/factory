# Derive

`bin/factory derive` reads the files a diff changed and prints the `--fact` arguments that `plan`
and `preflight` take. A fact whose `derive` rule matches a changed path comes out `true`. It
writes no file.

```sh
bin/factory derive (--base REF | --repo ID=REF ... | --files FILE) [--root DIR] [--config PATH]
                   [--fact NAME=true|false ...] [--json]
```

## When to run it

`plan` first runs before any code exists, with facts the orchestrator decided by reading the task.
Run `derive` once the implement stage has a diff and before verify, passing those same facts as
`--fact`. When `raised` is not empty, run `plan` again with the printed set, and add the stages and
gates that the new plan has and the first one lacked.

```sh
facts=$(bin/factory derive --base main --fact ui_change=false) || exit
bin/factory plan --ask change $facts
```

Capture the output first. Inside `plan ... $(factory derive ...)`, a failed `derive` leaves the
substitution empty, and `plan` then runs with no facts.

## The rules

A fact binds itself to one rule under `facts.<name>.derive`, with exactly one of `from` and `paths`:

| Rule | True when |
|---|---|
| `derive: {paths: [...]}` | a changed file matches one of the globs |
| `derive: {from: hotspots}` | a changed file matches a glob under any `hotspots[].paths` |
| `derive: {from: platforms}` | changed files match the `platforms.paths` globs of more than one platform |

```yaml
platforms:
  order: [alpha, beta]
  paths:
    alpha: ["alpha-app/**"]
    beta: ["beta-app/**"]

facts:
  ui_change:
    description: The diff changes something a user sees.
    derive: {paths: ["alpha-app/src/ui/**", "beta-app/Sources/Screens/**"]}
```

Globs are anchored at the root: `alpha-app/src/parser/**` for the repo whose `path` is
`alpha-app`. `x-` keys under `hotspots[].paths` and `platforms.paths` are skipped.

## Path globs

A glob and a path are POSIX strings relative to the root. A match covers the whole path and is
case-sensitive on every OS.

| Pattern | Matches |
|---|---|
| `*` | any run of characters within one segment, the empty run and a leading dot included |
| `?` | one character other than `/` |
| `[abc]`, `[a-z]`, `[!abc]` | one character other than `/`; only `!` negates, so `[^a]` matches `^` or `a` |
| `**` as a whole segment | zero or more whole segments |
| `**` inside a segment (`a/**.kt`) | the same as `*` |
| a trailing `/` (`alpha-app/src/ui/`) | the same as `alpha-app/src/ui/**` |
| a leading `./` | dropped, from the glob and from the path |
| a leading `/`, or a `..` segment | nothing |
| `{a,b}`, a leading `!`, `\` | no meaning; the characters are literal |

No glob is a syntax error. An unclosed `[` is a literal `[`, and a reversed range such as `[z-a]`
adds nothing to its class. Characters compare exactly, with no Unicode normalisation: an `é`
written as one code point (NFC) does not match `e` plus a combining accent (NFD). Write the glob in
the form git prints the path.

`validate --root DIR` reports a glob that matches no file of the repos under DIR as a `[glob-dead]`
warning, and prints a note instead for a repo that is missing there or is not read
(`kind: secret`, `never: read`), for a directory it cannot list, and for a DIR that is not a
directory. A repo in a git work tree lists its tracked files with `git ls-files`, symlinks
included; a repo outside one is walked, and the walk skips symlinks. A glob that matches only a
symlink is therefore live in a clone and dead in a plain copy.

A git submodule is one entry in its parent repo: `git ls-files` and `git diff` give its path
(`vendor/lib`), not the files inside it. A glob into a submodule (`vendor/lib/src/**`) is reported
dead by `validate --root` and is never hit by `derive --base`. To check and match those files, list
the submodule as its own entry under `repos` and pass it to `derive` with `--repo`.

## Changed files

| Mode | Changed files |
|---|---|
| `--base REF` | `git -C ROOT diff --relative --name-only -z --no-renames REF...HEAD` |
| `--repo ID=REF`, repeatable | the same command in `ROOT/<repos[ID].path>`, each path prefixed with that `path` |
| `--files FILE`, or `-` for stdin | root-relative paths separated by NUL when the input holds a NUL byte (`git diff -z`), otherwise one per line |

`REF...HEAD` reads what the branch committed since the merge base; the working tree is not read. A
rename counts at its old path and its new path, and a deleted file counts. `--root` defaults to the
current directory. `--repo` is how two app repos enter one call. A repo whose `path` is `.` gets no
prefix, and a repo with `kind: secret` or `never: read` is refused. In both git modes, a path
under such a repo's `path` is dropped: it is not listed, counted or matched, the way
`validate --root` does not list those repos.

A caller in an app repo that builds its own list adds the prefix with git:

```sh
git diff --name-only --no-renames -z --line-prefix=alpha-app/ main...HEAD > changed.txt
bin/factory derive --files changed.txt --fact ui_change=false
```

Keep `-z`. Without it git quotes a path that holds a quote, a newline or a non-ASCII byte
(`alpha-app/"src/ui/\303\251.kt"`), and the quoted text matches no glob. In a newline-separated
list, `derive` exits 2 on any path segment that starts with `"` and names the line. Entries are
normalised: `a//b` and `a/./b` are `a/b`, a UTF-8 byte order mark at the start is skipped, and an
entry that is empty after that (`./`) exits 2.

## What it prints

| The caller passed | The rule | Printed | `source` |
|---|---|---|---|
| `NAME=true` | any, or no rule | `--fact NAME=true` | `explicit` |
| `NAME=false` | no hit, or no rule | `--fact NAME=false` | `explicit` |
| `NAME=false` | hit | `--fact NAME=true` | `raised` |
| nothing | hit | `--fact NAME=true` | `derived` |
| nothing | no hit | no line | `none` |
| nothing | no rule | no line | (not listed) |

A hit only raises a fact. On no hit `derive` prints nothing for it, never `false`, so a fact
declared with `default: true` keeps its default. An explicit `true` stays `true`. An explicit
`false` comes out `true` on a hit, marked `raised`. A caller who disagrees edits the glob.

Stdout holds one `--fact` line per fact that has a value, in the order `facts` declares them. Stderr says why:

```
derive: touches_hotspot=true: alpha-app/src/parser/lex.kt matches hotspots[0].paths.alpha[0] (alpha-app/src/parser/**)
derive: ui_change=true: raised from --fact ui_change=false: alpha-app/src/ui/Home.kt matches facts.ui_change.derive.paths[0] (alpha-app/src/ui/**)
derive: on_both_platforms: no match in 2 changed file(s)
```

`--json` prints one object, with no `derive:` lines: `files` (how many distinct paths), `args`,
`raised`, and per fact `value`, `source`, `explicit` and `hits`. A hit is one entry per glob that
matched, with the first matching path in sorted order and how many matched. A `from: platforms`
rule lists its hits only when files on two platforms matched.

| Exit | When |
|---|---|
| 0 | the facts were printed, raised or not |
| 1 | the config does not validate |
| 2 | no input mode or more than one; a bad `--fact`; an unknown or unread `--repo`; a ref that starts with `-`; git failed; `--files` unreadable, holding a path outside the root, a git-quoted path or an empty entry |
| 3 | the config has an unsupported `version` |

A version 1 config cannot hold a rule, so `derive` passes the explicit facts through.
