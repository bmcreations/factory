"""telemetry subcommand: a digest of one frozen atel scope, read through atel's CLI.

Only shapes leave this module: fixed labels, counts, exit codes, seconds and atel ids. No command
text, argument, path, input or output is printed or stored. atel is started only with the read
commands `scope show`, `sessions` and `actions`, with an argument list and no shell, and only after
the project's paths have been checked against the repos `factory.yml` protects. Every failure on
atel's side is one `telemetry: not available (<reason>)` line and exit 0; the reasons are fixed
strings, never atel's output or an exception's text.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from .common import FactoryError, OK, load_config, resolve_config
from .next_cmd import (check_pin, next_config, next_load, open_run_log, parse_run_log, replay_run,
                       ts_problem)
from .render import _count
from .scorecard import parse_time
from .validate import check_config

ATEL_TIMEOUT = 30  # seconds per atel call; tests patch it
SESSIONS_PAGE = 1000
ACTIONS_PAGE = 1000
PREVIEW_LIMIT = 160  # atel cuts a preview at this many characters, with no marker
ROW_LIMIT = 20
ID_LIMIT = 3
GAP_LIMIT = 5
GIT_TIMEOUT = 10
GIT_ENV_DROP = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
SCOPE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# --------------------------------------------------------------------------
# the label table: every label this module can print comes from here
# --------------------------------------------------------------------------

SHAPE_TABLE_VERSION = 1

# Tools whose preview is a shell command. Any other tool is labelled from TOOL_LABELS or `other`.
SHELL_TOOLS = frozenset({"Bash", "bash", "shell", "shell_command", "exec_command", "run_shell_command",
                         "local_shell", "run_terminal_cmd", "terminal"})
TOOL_LABELS = {
    "Read": "tool:read_file", "read_file": "tool:read_file", "view": "tool:read_file",
    "Write": "tool:write_file", "write_file": "tool:write_file", "create_file": "tool:write_file",
    "Edit": "tool:edit_file", "MultiEdit": "tool:edit_file", "edit_file": "tool:edit_file",
    "str_replace": "tool:edit_file", "replace": "tool:edit_file", "apply_patch": "tool:apply_patch",
    "NotebookEdit": "tool:edit_notebook", "Grep": "tool:search", "grep_search": "tool:search",
    "search_file_content": "tool:search", "Glob": "tool:find_files", "glob": "tool:find_files",
    "file_search": "tool:find_files", "LS": "tool:list_dir", "list_dir": "tool:list_dir",
    "list_directory": "tool:list_dir", "WebFetch": "tool:web_fetch", "web_fetch": "tool:web_fetch",
    "WebSearch": "tool:web_search", "web_search": "tool:web_search", "google_web_search": "tool:web_search",
    "Task": "tool:agent", "Agent": "tool:agent", "spawn_agent": "tool:agent",
    "TodoWrite": "tool:todo", "update_plan": "tool:todo", "write_todos": "tool:todo",
}

OTHER = "other"
SCRIPT_LABELS = {".sh": "script:.sh", ".py": "script:.py"}
INTERPRETERS = ("python", "python3", "node", "ruby", "perl", "sh", "bash", "zsh", "deno", "bun")
INLINE_FLAGS = ("-c", "-e", "--eval", "-")
# A program read with its literal next word: `git push`. An unlisted next word gives the program alone.
SUBCOMMANDS = {
    "git": ("add", "bisect", "blame", "branch", "checkout", "cherry-pick", "clean", "clone", "commit", "config",
            "diff", "fetch", "grep", "init", "log", "ls-files", "merge", "mv", "pull", "push", "rebase", "remote",
            "reset", "restore", "rev-parse", "revert", "rm", "show", "stash", "status", "switch", "tag",
            "worktree"),
    "gh": ("api", "auth", "issue", "label", "pr", "release", "repo", "run", "search", "workflow"),
    "npm": ("ci", "exec", "install", "publish", "run", "test"),
    "pnpm": ("exec", "install", "run", "test"),
    "yarn": ("add", "install", "run", "test"),
    "cargo": ("build", "check", "clippy", "fmt", "run", "test"),
    "go": ("build", "generate", "mod", "run", "test", "vet"),
    "docker": ("build", "compose", "exec", "ps", "pull", "push", "run"),
    "kubectl": ("apply", "delete", "describe", "get", "logs"),
    "pip": ("install", "uninstall"),
    "pip3": ("install", "uninstall"),
    "uv": ("pip", "run", "sync"),
    "deno": ("run", "test"),
    "bun": ("install", "run", "test", "x"),
}
# Programs read by name alone.
PROGRAMS = ("awk", "cat", "cd", "chmod", "cp", "curl", "diff", "du", "echo", "find", "gradle", "grep", "head",
            "jq", "ls", "make", "mkdir", "mv", "npx", "pwd", "pytest", "rg", "rm", "sed", "sort", "swift", "tail",
            "tar", "test", "touch", "tree", "uniq", "wc", "wget", "which", "xcodebuild", "yq")
# Programs that run another command after options this parser cannot tell apart from it.
WRAPPERS = ("builtin", "command", "doas", "env", "eval", "exec", "nice", "nohup", "parallel", "source", "sudo",
            "time", "timeout", "watch", "xargs", ".")
# Words that start compound syntax this parser does not read: the whole action is unparsed.
KEYWORDS = ("!", "[[", "case", "do", "done", "elif", "else", "esac", "fi", "for", "function", "if", "in", "select",
            "then", "until", "while")

PROGRAM_LABELS = {p: p for p in PROGRAMS + INTERPRETERS + tuple(SUBCOMMANDS)}
SUBCOMMAND_LABELS = {p: {s: f"{p} {s}" for s in subs} for p, subs in SUBCOMMANDS.items()}
INLINE_LABELS = {p: {f: f"{p} {f}" for f in INLINE_FLAGS} for p in INTERPRETERS}
MODULE_LABELS = {"python": "python -m", "python3": "python3 -m"}
INLINE_SHAPES = frozenset(label for flags in INLINE_LABELS.values() for label in flags.values())
LABELS = frozenset(
    {OTHER, *SCRIPT_LABELS.values(), *TOOL_LABELS.values(), *PROGRAM_LABELS.values(), *INLINE_SHAPES,
     *MODULE_LABELS.values(), *(label for subs in SUBCOMMAND_LABELS.values() for label in subs.values())})

ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A preview that says it was cut: `[truncated]`, `(truncated …)`, `<truncated>`, an ellipsis character, or a
# trailing `...`. A `...` inside a word, as in `git diff main...HEAD`, is not a marker.
TRUNCATED_RE = re.compile(r"[\[(<]\s*truncated\b|…|\.\.\.\s*$", re.IGNORECASE)
STATES = frozenset({"proposed", "denied", "started", "result_observed"})
REJECTED = set("&<>()`$#{}!")  # unquoted: background, redirection, subshell, substitution, comment, braces


class Unparsed(Exception):
    """A preview the restricted grammar does not read."""


class NotAvailable(Exception):
    """atel cannot be read safely; the message is one of the fixed reasons in this module."""


# --------------------------------------------------------------------------
# the restricted shell grammar
# --------------------------------------------------------------------------


def split_commands(text: str) -> list[list[tuple[str, str]]]:
    """The simple commands of a one-line shell command, each a list of (raw, value) words. Only
    unquoted, unescaped `&&`, `||`, `;` and `|` separate commands. Raises Unparsed on anything
    else this grammar does not read: control characters, an unmatched quote, a substitution,
    a redirection, a comment, a brace, a background `&`, or an empty command."""
    if not text.strip() or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise Unparsed
    commands: list[list[tuple[str, str]]] = []
    words: list[tuple[str, str]] = []
    raw: list[str] = []
    val: list[str] = []
    in_word = False

    def end_word():
        nonlocal in_word
        if in_word:
            words.append(("".join(raw), "".join(val)))
            raw.clear()
            val.clear()
            in_word = False

    def end_command():
        end_word()
        if not words:
            raise Unparsed
        commands.append(list(words))
        words.clear()

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in " \t":
            end_word()
            i += 1
        elif text.startswith(("&&", "||"), i):
            end_command()
            i += 2
        elif c in ";|":
            end_command()
            i += 1
        elif c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise Unparsed
            raw.append(text[i:j + 1])
            val.append(text[i + 1:j])
            in_word = True
            i = j + 1
        elif c == '"':
            j = i + 1
            part: list[str] = []
            while True:
                if j >= n:
                    raise Unparsed
                d = text[j]
                if d == '"':
                    break
                if d in "$`":
                    raise Unparsed
                if d == "\\" and j + 1 < n and text[j + 1] in '$`"\\':
                    part.append(text[j + 1])
                    j += 2
                    continue
                part.append(d)
                j += 1
            raw.append(text[i:j + 1])
            val.append("".join(part))
            in_word = True
            i = j + 1
        elif c == "\\":
            if i + 1 >= n:
                raise Unparsed
            raw.append(text[i:i + 2])
            val.append(text[i + 1])
            in_word = True
            i += 2
        elif c in REJECTED and (c != "#" or not in_word):
            raise Unparsed
        else:
            raw.append(c)
            val.append(c)
            in_word = True
            i += 1
    end_command()
    return commands


def literal(word: tuple[str, str]) -> bool:
    """The word was written with no quote or escape."""
    return word[0] == word[1]


def command_shape(words: list[tuple[str, str]]) -> str:
    """The label of one simple command, from the table only: a token is looked up, never copied."""
    i = 0
    while i < len(words) and ASSIGNMENT_RE.match(words[i][0]):
        i += 1
    if i == len(words):
        return OTHER
    head = words[i]
    if head[1] in KEYWORDS:
        raise Unparsed
    if not literal(head):
        return OTHER
    name = head[1]
    base = name.rsplit("/", 1)[-1]
    for ext, label in SCRIPT_LABELS.items():
        if base.endswith(ext) and len(base) > len(ext):
            return label
    if base in WRAPPERS:
        return OTHER
    nxt = words[i + 1] if i + 1 < len(words) else None
    word = nxt[1] if nxt is not None and literal(nxt) else None
    if base in INTERPRETERS and word is not None:
        if word in INLINE_LABELS[base]:
            return INLINE_LABELS[base][word]
        if word == "-m" and base in MODULE_LABELS:
            return MODULE_LABELS[base]
        for ext, label in SCRIPT_LABELS.items():
            if word.rsplit("/", 1)[-1].endswith(ext) and not word.startswith("-"):
                return label
    if base in SUBCOMMAND_LABELS and word is not None and word in SUBCOMMAND_LABELS[base]:
        return SUBCOMMAND_LABELS[base][word]
    return PROGRAM_LABELS.get(base, OTHER)


def action_shapes(tool: str, preview: str) -> list[str]:
    """The distinct labels of one action, in order of first appearance. Raises Unparsed for a
    preview that reaches atel's cut, carries a truncation marker, or does not parse; no text from
    it is kept."""
    if len(preview) >= PREVIEW_LIMIT or TRUNCATED_RE.search(preview):
        raise Unparsed
    if tool not in SHELL_TOOLS:
        return [TOOL_LABELS.get(tool, OTHER)]
    shapes = list(dict.fromkeys(command_shape(words) for words in split_commands(preview)))
    assert all(s in LABELS for s in shapes)
    return shapes


# --------------------------------------------------------------------------
# protected paths
# --------------------------------------------------------------------------


def inside(target: str, folder: str) -> bool:
    return target == folder or target.startswith(folder.rstrip(os.sep) + os.sep)


def git_dirs(folder: str):
    """(git dir, common dir) for folder; "fail" when git says it is in no tree; None when git did
    not answer."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    try:
        proc = subprocess.run(["git", "-C", folder, "rev-parse", "--path-format=absolute", "--git-dir",
                               "--git-common-dir"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              env=env, timeout=GIT_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    lines = proc.stdout.splitlines()
    if proc.returncode != 0 or len(lines) != 2:
        return "fail"
    return tuple(os.path.realpath(x) for x in lines)


def in_git_tree(folder: str) -> bool:
    while True:
        if os.path.lexists(os.path.join(folder, ".git")):
            return True
        up = os.path.dirname(folder)
        if up == folder:
            return False
        folder = up


def config_roots(config: Path) -> list[str]:
    """The roots the guard hook resolves repo paths against: R, the folder the config was found
    from, and R', the main checkout when R is a linked worktree. R is the folder the config is
    read from on disk, with every link resolved before a `..` is applied; the folder the path
    names when its `..` are collapsed first is a root as well, so a path that reads differently
    each way protects both."""
    path = os.path.join(os.getcwd(), os.fspath(config))
    roots: list[str] = []
    for parent in (os.path.realpath(os.path.dirname(path)), os.path.dirname(os.path.normpath(path))):
        if os.path.basename(path) == "factory.yml" and os.path.basename(parent) in ("docs", "factory"):
            parent = os.path.dirname(parent)
        root = os.path.realpath(parent)
        if root in roots:
            continue
        roots.append(root)
        answer = git_dirs(root)
        if answer in (None, "fail"):
            if in_git_tree(root):  # git should have answered: R' may be missing
                raise NotAvailable("git did not say where the config's checkout is")
        elif answer[0] != answer[1] and os.path.dirname(answer[1]) not in roots:
            roots.append(os.path.dirname(answer[1]))
    return roots


def protected_repos(data: dict, config: Path) -> list[dict]:
    """Per repo with `never: read` or `kind: secret`: its folders against each root, resolved on
    disk (links before `..`, as the guard hook does) and as written with `..` collapsed; and the
    folder names of both, for the preview filter."""
    repos = [r for r in data.get("repos") or [] if r.get("never") == "read" or r.get("kind") == "secret"]
    if not repos:
        return []
    roots = config_roots(config)
    out = []
    for r in repos:
        folders: list[str] = []
        for root in roots:
            joined = os.path.join(root, os.path.expanduser(r["path"]))
            for d in (os.path.realpath(joined), os.path.normpath(joined)):
                if d not in folders:
                    folders.append(d)
        names = [os.path.basename(os.path.normpath(r["path"]))] + [os.path.basename(d) for d in folders]
        out.append({"folders": folders,
                    "names": [n for n in dict.fromkeys(names) if n not in ("", ".", "..")]})
    return out


def path_protected(path: str, protected: list[dict]) -> bool:
    return any(inside(path, d) for r in protected for d in r["folders"])


def preview_protected(preview: str, protected: list[dict]) -> bool:
    """The preview names a protected folder: its absolute path, or its name as a path component.
    A name shared with another folder drops more than it must, which is the safe direction."""
    for r in protected:
        if any(d in preview for d in r["folders"]):
            return True
        for name in r["names"]:
            if re.search(r"(?<![A-Za-z0-9._-])" + re.escape(name) + r"(?![A-Za-z0-9._-])", preview):
                return True
    return False


def check_project(project: str, scope: str | None, protected: list[dict]) -> tuple[str, str]:
    """The project's real path and its database path, after checking that neither they nor .atel
    or the scope manifest lie in a protected folder or leave the project through a link."""
    try:
        real = os.path.realpath(project)
        if path_protected(real, protected) or path_protected(os.path.abspath(project), protected):
            raise NotAvailable("the project is inside a protected repo")
        rels = [".atel", os.path.join(".atel", "events.sqlite"), os.path.join(".atel", "scopes")]
        if scope is not None:
            rels.append(os.path.join(".atel", "scopes", scope + ".json"))
        for rel in rels:
            p = os.path.realpath(os.path.join(real, rel))
            if not inside(p, real) or path_protected(p, protected):
                raise NotAvailable("an .atel path is protected or leaves the project")
    except OSError:
        raise NotAvailable("cannot check the project's paths") from None
    return real, os.path.join(real, ".atel", "events.sqlite")


# --------------------------------------------------------------------------
# atel
# --------------------------------------------------------------------------


def run_atel(atel: str, project: str, args: list[str]):
    """The parsed JSON of one read command. NotAvailable on a start failure, a timeout, a
    non-zero exit or output that is not JSON. atel's own output never reaches a message."""
    env = {k: v for k, v in os.environ.items() if k != "ATEL_PROJECT"}
    argv = [atel, "--json", "--project", project, *args]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, start_new_session=True)
    except (OSError, ValueError):
        raise NotAvailable("atel could not be started") from None
    try:
        out, _err = proc.communicate(timeout=ATEL_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise NotAvailable(f"atel {args[0]} timed out") from None
    if proc.returncode == 4 and args[:2] == ["scope", "show"]:
        raise NotAvailable("scope not found")
    if proc.returncode != 0:
        raise NotAvailable(f"atel {args[0]} exited {proc.returncode}")
    try:
        return json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise NotAvailable(f"atel {args[0]} output is not JSON") from None


BAD_OUTPUT = "atel output is not the JSON this version reads"


def is_int(v) -> bool:
    return type(v) is int


def parse_instant(text) -> int | None:
    """Nanoseconds since the epoch for an RFC 3339 time with up to nine fraction digits."""
    if not isinstance(text, str):
        return None
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|z|[+-]\d\d:\d\d)", text)
    if not m:
        return None
    t = parse_time(m.group(1) + ("+00:00" if m.group(3) in "Zz" else m.group(3)))
    if t is None:
        return None
    return calendar.timegm(t.utctimetuple()) * 10**9 + int((m.group(2) or "0").ljust(9, "0"))


def scope_show(atel: str, project: str, name: str) -> tuple[list[str], int]:
    got = run_atel(atel, project, ["scope", "show", name])
    if not isinstance(got, dict) or not isinstance(got.get("session_ids"), list) \
            or not all(isinstance(s, str) and s for s in got["session_ids"]):
        raise NotAvailable(BAD_OUTPUT)
    if not got["session_ids"]:
        raise NotAvailable("the scope has no sessions")
    through = got.get("through_sequence")
    if not is_int(through) or through < 1:
        raise NotAvailable("the scope's through_sequence is not a positive integer")
    return list(dict.fromkeys(got["session_ids"])), through


def list_sessions(atel: str, project: str) -> list[dict]:
    """Every session, paged with --before, each checked for the fields used here."""
    out: list[dict] = []
    seen: set[str] = set()
    before = None
    while True:
        args = ["sessions", "--limit", str(SESSIONS_PAGE)] + (["--before", before] if before else [])
        page = run_atel(atel, project, args)
        if not isinstance(page, list) or len(page) > SESSIONS_PAGE:
            raise NotAvailable(BAD_OUTPUT)
        for s in page:
            if not isinstance(s, dict) or not isinstance(s.get("id"), str) or not s["id"] or s["id"] in seen \
                    or not isinstance(s.get("harness"), str) or parse_instant(s.get("started_at")) is None \
                    or ("ended_at" in s and parse_instant(s["ended_at"]) is None) \
                    or not isinstance(s.get("working_directory", ""), str):
                raise NotAvailable(BAD_OUTPUT)
            seen.add(s["id"])
            out.append(s)
        if len(page) < SESSIONS_PAGE:
            return out
        before = page[-1]["id"]


def list_actions(atel: str, project: str, session: str, through: int) -> list[dict]:
    """A session's actions up to `through`, paged with --after, each checked for the fields used."""
    out: list[dict] = []
    after = 0
    while True:
        args = ["actions", "--session", session, "--through", str(through), "--limit", str(ACTIONS_PAGE)]
        if after:
            args += ["--after", str(after)]
        page = run_atel(atel, project, args)
        if not isinstance(page, list) or len(page) > ACTIONS_PAGE:
            raise NotAvailable(BAD_OUTPUT)
        for a in page:
            first = a.get("first_observed") if isinstance(a, dict) else None
            if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not a["id"] \
                    or not is_int(a.get("sequence")) or not after < a["sequence"] <= through \
                    or a.get("session_id") != session or not isinstance(a.get("tool_name"), str) \
                    or not isinstance(a.get("preview", ""), str) or a.get("state") not in STATES \
                    or not isinstance(a.get("agent_id", ""), str) \
                    or ("exit_code" in a and a["exit_code"] is not None and not is_int(a["exit_code"])) \
                    or ("tool_error" in a and a["tool_error"] is not None and type(a["tool_error"]) is not bool) \
                    or not isinstance(first, dict) or parse_instant(first.get("received_at")) is None \
                    or (first.get("source_timestamp") is not None
                        and parse_instant(first["source_timestamp"]) is None):
                raise NotAvailable(BAD_OUTPUT)
            after = a["sequence"]
            out.append(a)
        if len(page) < ACTIONS_PAGE:
            return out


# --------------------------------------------------------------------------
# the run window and the stages at an instant
# --------------------------------------------------------------------------


def load_run(arg: str, config: Path, data: dict) -> dict:
    path = Path(arg)
    with open_run_log(path, write=False) as fh:
        raw = fh.read()
    events = parse_run_log(path, raw)
    _cfg, digest = next_config(str(config))
    check_pin(config, digest, events[0])
    trace: list[dict] = []
    run = replay_run(path, events, data, trace)
    problem = ts_problem(path, events)
    if problem:
        raise FactoryError(problem.replace("; timing left out", "; the run's window cannot be read"))
    instants = [parse_time(ev["ts"]) for ev in events]
    times = [calendar.timegm(t.utctimetuple()) for t in instants]
    first, last = instants[0], instants[-1]
    return {"times": times, "trace": trace, "run": run, "start": events[0]["ts"], "end": events[-1]["ts"],
            "start_ns": times[0] * 10**9 + first.microsecond * 1000,
            "end_ns": times[-1] * 10**9 + last.microsecond * 1000}


def step_stages(step: dict, run) -> list[str]:
    """The stages a step names, sorted: running ones, else waiting ones, else ready ones, else idle."""
    kind = step["action"]
    running, waiting, ready = [], [], []
    if kind == "run":
        (running if step["state"] == "running" else ready).append(step["stage"])
    elif kind == "loop":
        ready.append(step["to"])
    elif kind == "rescope":
        ready.append(step["stage"])
    elif kind == "wait":
        waiting.append(step["stage"])
    elif kind == "units":
        running = [run.unit_stage(u) for u in step["running"]]
        ready = [run.unit_stage(u) for u in step["ready"]]
        waiting = [run.gates[g]["stage"] for g in step["gates"]]
    for names in (running, waiting, ready):
        if names:
            return sorted(set(names))
    return ["idle"]


def stages_at(window: dict, ns: int) -> list[str]:
    """The stages at an instant: the last event at or before its second, over half-open intervals."""
    sec = ns // 10**9
    i = max(k for k, t in enumerate(window["times"]) if t <= sec)
    return step_stages(window["trace"][i]["next"], window["run"])


def in_window(window: dict, ns: int) -> bool:
    """From the run's first `ts` to its last, both included."""
    return window["start_ns"] <= ns <= window["end_ns"]


# --------------------------------------------------------------------------
# the digest
# --------------------------------------------------------------------------


def outcome(a: dict) -> str:
    if a["state"] == "denied":
        return "denied"
    code = a.get("exit_code")
    if (is_int(code) and code != 0) or a.get("tool_error") is True:
        return "failed"
    if code == 0:
        return "ok"
    return "unknown"


def ids(actions: list[dict]) -> list[str]:
    return [a["id"] for a in sorted(actions, key=lambda a: (a["sequence"], a["id"]))[:ID_LIMIT]]


def digest(scope: str, through: int, sessions: list[dict], dropped: int, actions: list[dict], protected: list[dict],
           window: dict | None, min_repeats: int, gap_seconds: int) -> dict:
    counts = {"read": len(actions), "protected": 0, "outside_window": 0, "unparsed": 0, "digested": 0,
              "other_only": 0}
    kept: list[dict] = []
    for a in actions:
        preview = a.get("preview") or ""
        if preview_protected(preview, protected):
            counts["protected"] += 1
            continue
        first = a["first_observed"]
        source = parse_instant(first.get("source_timestamp"))
        at = source if source is not None else parse_instant(first["received_at"])
        if window is not None and not in_window(window, at):
            counts["outside_window"] += 1
            continue
        try:
            shapes = action_shapes(a["tool_name"], preview)
        except Unparsed:
            counts["unparsed"] += 1
            continue
        kept.append({"id": a["id"], "sequence": a["sequence"], "session": a["session_id"],
                     "agent": a.get("agent_id") or "", "preview": preview, "outcome": outcome(a),
                     "exit_code": a.get("exit_code"), "at": at, "source": source is not None, "shapes": shapes})
    counts["digested"] = len(kept)
    counts["other_only"] = sum(1 for k in kept if k["shapes"] == [OTHER])
    outcomes = {o: sum(1 for k in kept if k["outcome"] == o) for o in ("ok", "failed", "denied", "unknown")}
    harness: dict[str, int] = {}
    for s in sessions:
        harness[s["harness"]] = harness.get(s["harness"], 0) + 1

    by_shape: dict[str, list[dict]] = {}
    for k in kept:
        for s in k["shapes"]:
            if s != OTHER:
                by_shape.setdefault(s, []).append(k)

    failing = []
    for shape, acts in by_shape.items():
        failed = [k for k in acts if k["outcome"] == "failed"]
        if failed:
            codes = sorted({k["exit_code"] for k in failed if is_int(k["exit_code"]) and k["exit_code"] != 0})
            failing.append({"shape": shape, "failed": len(failed), "total": len(acts), "exit_codes": codes,
                            "ids": ids(failed)})
    failing.sort(key=lambda r: (-r["failed"], r["shape"]))

    # retries: per session, agent and shape, in ascending sequence
    retry_rows: dict[str, dict] = {}
    chains: dict[tuple, dict] = {}
    for k in sorted(kept, key=lambda k: (k["session"], k["agent"], k["sequence"], k["id"])):
        for shape in k["shapes"]:
            if shape == OTHER:
                continue
            st = chains.setdefault((k["session"], k["agent"], shape), {"failed": None, "run": 0})
            if st["failed"] is not None:
                row = retry_rows.setdefault(shape, {"shape": shape, "retries": 0, "same": 0, "changed": 0,
                                                    "longest": 0, "acts": []})
                row["retries"] += 1
                row["same" if k["preview"] == st["failed"] else "changed"] += 1
                row["acts"].append(k)
                st["run"] += 1
                row["longest"] = max(row["longest"], st["run"])
            else:
                st["run"] = 0
            if k["outcome"] == "failed":
                st["failed"] = k["preview"]
            elif k["outcome"] == "ok":
                st["failed"] = None
    retries = [{"shape": r["shape"], "retries": r["retries"], "same": r["same"], "changed": r["changed"],
                "longest": r["longest"], "ids": ids(r["acts"])} for r in retry_rows.values()]
    retries.sort(key=lambda r: (-r["retries"], r["shape"]))

    adhoc = [{"shape": shape, "runs": len(acts), "sessions": len({k["session"] for k in acts}), "ids": ids(acts)}
             for shape, acts in by_shape.items() if shape in INLINE_SHAPES]
    adhoc.sort(key=lambda r: (-r["runs"], r["shape"]))

    gaps = []
    per_session: dict[str, list[dict]] = {}
    for k in kept:
        per_session.setdefault(k["session"], []).append(k)
    for session, acts in per_session.items():
        acts.sort(key=lambda k: (k["at"], k["sequence"], k["id"]))
        for a, b in zip(acts, acts[1:]):
            if b["at"] - a["at"] >= gap_seconds * 10**9:
                gap = {"seconds": (b["at"] - a["at"]) // 10**9, "session": session, "after": a["shapes"][0],
                       "before": b["shapes"][0], "ids": ids([a, b]),
                       "_key": (a["at"] - b["at"], a["at"], session, a["sequence"], b["sequence"])}
                if window is not None:
                    gap["stages"] = stages_at(window, a["at"])
                gaps.append(gap)
    gaps.sort(key=lambda g: g["_key"])  # by the exact length, longest first; whole seconds are for display
    gap_total = sum(g["seconds"] for g in gaps)
    for g in gaps:
        del g["_key"]

    candidates = []
    for r in adhoc:
        if r["runs"] >= min_repeats:
            candidates.append({"rule": "adhoc-repeat", "shape": r["shape"],
                               "detail": f"{_count(r['runs'], 'run')} in {_count(r['sessions'], 'session')}",
                               "ids": r["ids"]})
    for shape, acts in by_shape.items():
        failed = [k for k in acts if k["outcome"] == "failed"]
        if len(failed) >= min_repeats and not any(k["outcome"] == "ok" for k in acts):
            candidates.append({"rule": "always-fails", "shape": shape, "detail": f"failed {len(failed)}",
                               "ids": ids(failed)})
    for r in retries:
        if r["longest"] >= 2:
            candidates.append({"rule": "retry-chain", "shape": r["shape"], "detail": f"longest {r['longest']}",
                               "ids": r["ids"]})
    candidates.sort(key=lambda c: (c["rule"], c["shape"]))

    out = {"scope": scope, "through_sequence": through, "shape_table": SHAPE_TABLE_VERSION,
           "min_repeats": min_repeats, "gap_seconds": gap_seconds}
    if window is not None:
        out["run_window"] = {"start": window["start"], "end": window["end"]}
    out |= {"sessions": {"count": len(sessions), "by_harness": dict(sorted(harness.items())), "dropped": dropped},
            "actions": counts, "outcomes": outcomes, "times_from_source": sum(1 for k in kept if k["source"]),
            "no_data": not kept, "failing": failing, "retries": retries, "adhoc": adhoc,
            "gaps": {"count": len(gaps), "total_s": gap_total, "longest": gaps[:GAP_LIMIT]},
            "candidates": candidates}
    return out


# --------------------------------------------------------------------------
# text
# --------------------------------------------------------------------------


def with_ids(line: str, row: dict) -> str:
    return f"{line}  [{' '.join(row['ids'])}]" if row["ids"] else line.rstrip()


def cut(rows: list, lines: list[str]) -> list[str]:
    if len(rows) > ROW_LIMIT:
        lines = lines[:ROW_LIMIT] + [f"… {len(rows) - ROW_LIMIT} more"]
    return lines


def table(title: str, rows: list[dict], cols: list[tuple[str, str]], first: int, last: tuple[str, str] | None = None):
    """A section: the first column left-aligned to `first`, number columns right-aligned to the
    wider of header and value, and an optional left-aligned last column; ids trail each row."""
    widths = [max([len(h)] + [len(str(r[k])) for r in rows]) for h, k in cols]
    head = title.ljust(first) + "".join(f"  {h.rjust(w)}" for (h, _k), w in zip(cols, widths))
    if last:
        lw = max([len(last[0])] + [len(r["_last"]) for r in rows])
        head += f"  {last[0]}"
    body = []
    for r in rows:
        line = r["shape"].ljust(first) + "".join(f"  {str(r[k]).rjust(w)}" for (_h, k), w in zip(cols, widths))
        if last:
            line += f"  {r['_last'].ljust(lw)}"
        body.append(with_ids(line, r))
    return [head.rstrip()] + cut(rows, body)


def digest_text(d: dict) -> list[str]:
    head = f"telemetry: scope {d['scope']} through {d['through_sequence']}"
    if "run_window" in d:
        head += f", run {d['run_window']['start']} to {d['run_window']['end']}"
    s, a, o = d["sessions"], d["actions"], d["outcomes"]
    cov = f"coverage: {_count(s['count'], 'session')} ({', '.join(f'{h} {n}' for h, n in s['by_harness'].items())})"
    if s["dropped"]:
        cov += f", {s['dropped']} dropped"
    cov += (f"; {_count(a['read'], 'action')}, {a['protected']} protected, {a['outside_window']} outside window")
    if a["unparsed"]:
        cov += f", {a['unparsed']} unparsed"
    cov += f", {a['digested']} digested"
    if a["other_only"]:
        cov += f" ({a['other_only']} other)"
    lines = [head, cov, f"outcomes: ok {o['ok']}, failed {o['failed']}, denied {o['denied']}, unknown "
                        f"{o['unknown']}; times from source {d['times_from_source']} of {a['digested']}"]
    if d["no_data"]:
        return lines + ["", "no data"]
    first = max([17] + [len(r["shape"]) for sec in ("failing", "retries", "adhoc") for r in d[sec]])
    lines.append("")
    if d["failing"]:
        rows = [r | {"_last": ",".join(map(str, r["exit_codes"])) or "-"} for r in d["failing"]]
        lines += table("failing commands", rows, [("failed", "failed"), ("total", "total")], first,
                       ("exit codes", "_last"))
    else:
        lines.append("failing commands: none")
    lines.append("")
    if d["retries"]:
        lines += table("retries", d["retries"], [("retries", "retries"), ("same", "same"), ("changed", "changed"),
                                                 ("longest", "longest")], first)
    else:
        lines.append("retries: none")
    lines.append("")
    if d["adhoc"]:
        lines += table("ad hoc scripts", d["adhoc"], [("runs", "runs"), ("sessions", "sessions")], first)
    else:
        lines.append("ad hoc scripts: none")
    lines.append("")
    g = d["gaps"]
    lines.append(f"gaps (>= {d['gap_seconds']} s): {g['count']}, {g['total_s']} s total")
    rows = g["longest"]
    if rows:
        dw = max(len(f"{r['seconds']} s") for r in rows)
        sw = max(len(r["session"]) for r in rows)
        stw = max(len(",".join(r.get("stages", []))) for r in rows)
        aw = max(len(r["after"]) for r in rows)
        bw = max(len(r["before"]) for r in rows)
        for r in rows:
            line = f"  {(str(r['seconds']) + ' s').rjust(dw)}  {r['session'].ljust(sw)}"
            if "stages" in r:
                line += f"  during {','.join(r['stages']).ljust(stw)}"
            line += f"  after {r['after'].ljust(aw)}  before {r['before'].ljust(bw)}"
            lines.append(with_ids(line, r))
    lines.append("")
    c = d["candidates"]
    if c:
        rw = max(len(r["rule"]) for r in c)
        shw = max(len(r["shape"]) for r in c)
        dtw = max(len(r["detail"]) for r in c)
        lines.append("candidates")
        lines += cut(c, [with_ids(f"{r['rule'].ljust(rw)}  {r['shape'].ljust(shw)}  {r['detail'].ljust(dtw)}", r)
                         for r in c])
    else:
        lines.append("candidates: none")
    return lines


def overlap_text(d: dict) -> list[str]:
    lines = [f"telemetry: run {d['run_window']['start']} to {d['run_window']['end']}"]
    s = d["sessions"]
    head = f"sessions overlapping the run: {len(s)}"
    if d["dropped"]:
        head += f", {d['dropped']} dropped"
    lines.append(head)
    if s:
        iw = max(len(r["id"]) for r in s)
        hw = max(len(r["harness"]) for r in s)
        sw = max(len(r["started_at"]) for r in s)
        for r in s:
            lines.append(f"  {r['id'].ljust(iw)}  {r['harness'].ljust(hw)}  {r['started_at'].ljust(sw)}  "
                         f"{r['ended_at'] or 'open'}")
        lines.append(" ".join(shlex.quote(w) for w in d["scope_create"]))
    return lines


# --------------------------------------------------------------------------
# the command
# --------------------------------------------------------------------------


def telemetry_config(arg: str | None, with_run: bool) -> tuple[Path, dict]:
    path = resolve_config(arg)
    if with_run:
        return path, next_load(path)
    data = load_config(path)  # exit 2 on parse, 3 on version
    report = check_config(data, None)
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: error: {e}\n")
        raise FactoryError(f"{path} does not validate; factory telemetry needs one that does (`factory validate {path}`)")
    return path, data


def session_dropped(s: dict | None, protected: list[dict]) -> bool:
    wd = s.get("working_directory") if s else None
    if not isinstance(wd, str) or not wd or not os.path.isabs(wd):
        return True
    try:
        return path_protected(os.path.realpath(wd), protected) or path_protected(os.path.normpath(wd), protected)
    except (OSError, ValueError):
        return True


def emit(args, payload: dict, lines: list[str]) -> int:
    if args.json:
        sys.stdout.write(json.dumps({"telemetry": payload}) + "\n")
    else:
        sys.stdout.write("".join(line + "\n" for line in lines))
    return OK


def cmd_telemetry(args) -> int:
    if args.scope is None and args.run is None:
        raise FactoryError("telemetry needs --scope NAME, --run FILE, or both")
    if args.scope is None and (args.min_repeats is not None or args.gap_seconds is not None):
        raise FactoryError("--min-repeats and --gap-seconds shape a digest; they need --scope")
    min_repeats = 3 if args.min_repeats is None else args.min_repeats
    gap_seconds = 300 if args.gap_seconds is None else args.gap_seconds
    if min_repeats < 1 or gap_seconds < 1:
        raise FactoryError("--min-repeats and --gap-seconds take a whole number of 1 or more")
    if args.scope is not None and not SCOPE_NAME_RE.match(args.scope):
        raise FactoryError(f"--scope {args.scope!r}: a scope name is letters, digits, '.', '_' and '-'")
    project = args.project if args.project is not None else "."
    if not os.path.isdir(project):
        raise FactoryError(f"--project {project}: no such directory")
    config, data = telemetry_config(args.config, args.run is not None)
    try:
        protected = protected_repos(data, config)
        window = None
        if args.run is not None:
            # the file open() reads (links resolved before `..`), and the path as written
            if path_protected(os.path.realpath(args.run), protected) \
                    or path_protected(os.path.abspath(args.run), protected):
                raise NotAvailable("the run log is inside a repo telemetry leaves out")
            window = load_run(args.run, config, data)
        real, database = check_project(project, args.scope, protected)
        atel = shutil.which("atel")
        if atel is None:
            raise NotAvailable("no atel on PATH")
        if not os.path.isfile(database):
            raise NotAvailable("no .atel/events.sqlite in the project")
        if args.scope is None:
            return overlap(args, atel, real, project, window, protected)
        session_ids, through = scope_show(atel, real, args.scope)
        listed = {s["id"]: s for s in list_sessions(atel, real)}
        sessions = [listed[i] for i in session_ids if not session_dropped(listed.get(i), protected)]
        actions = []
        for s in sorted(sessions, key=lambda s: s["id"]):
            actions += list_actions(atel, real, s["id"], through)
    except NotAvailable as exc:
        line = f"telemetry: not available ({exc})"
        return emit(args, {"available": False, "reason": str(exc)}, [line])
    d = digest(args.scope, through, sessions, len(session_ids) - len(sessions), actions, protected, window,
               min_repeats, gap_seconds)
    return emit(args, {"available": True} | d, digest_text(d))


def overlap(args, atel: str, real: str, project: str, window: dict, protected: list[dict]) -> int:
    """--run alone: the sessions whose span overlaps the run, and the line that would freeze them."""
    start, end = window["start_ns"], window["end_ns"]
    rows, dropped = [], 0
    for s in sorted(list_sessions(atel, real), key=lambda s: (parse_instant(s["started_at"]), s["id"])):
        began, ended = parse_instant(s["started_at"]), parse_instant(s.get("ended_at"))
        if began > end or (ended is not None and ended < start):
            continue
        if session_dropped(s, protected):
            dropped += 1
            continue
        rows.append({"id": s["id"], "harness": s["harness"], "started_at": s["started_at"],
                     "ended_at": s.get("ended_at")})
    create = ["atel", "--project", project, "scope", "create"]
    for r in rows:
        create += ["--session", r["id"]]
    create.append("NAME")
    d = {"run_window": {"start": window["start"], "end": window["end"]}, "sessions": rows, "dropped": dropped,
         "scope_create": create if rows else None}
    return emit(args, {"available": True} | d, overlap_text(d))
