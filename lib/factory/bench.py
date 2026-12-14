"""bench subcommand: manifest-driven historical replay bake-offs."""
from __future__ import annotations

import difflib
import hashlib
import bisect
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from .common import (
    FINDINGS,
    FactoryError,
    OK,
    SCHEMA_DIR,
    USAGE,
    VERSION,
    read_yaml,
    unique_map,
)
from .garden_html import _model_lab
from .globs import glob_compile
from .scorecard import (
    Ramp,
    StrictValidator,
    bench_events,
    check_event,
    default_state_dir,
    latest_bench,
    plugin_version,
    warn,
)
from .validate import _dupes, json_path

# --------------------------------------------------------------------------
# bench: manifest-driven historical replay bake-offs
# --------------------------------------------------------------------------

BENCH_MANIFEST_SCHEMA = "bench-manifest.v1.schema.json"
BENCH_VERDICTS = ("pass", "fail", "inconclusive")
BENCH_BASE_MSG = "bench-base"
DEFAULT_PROBE_TIMEOUT = 300
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VARIANT_SCHEMA = "bench-variant.v1.schema.json"
VARIANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
VARIANT_RESERVED = ("baseline", "control")
VARIANT_MASK_LINE_MIN = 8  # an instruction fragment this long is masked wherever it appears; a shorter one by context
VARIANT_SUBJECTS = ("skill", "config", "brief")
VARIANT_MIXED_SUBJECT = "mixed"  # a composition whose parents have different subjects
VARIANT_HYPOTHESIS_MAX = 500
VARIANT_PARENTS_MAX = 16
VARIANT_FILE_MAX = 256 * 1024


def load_bench_manifest(path: Path) -> tuple[dict, str]:
    """Load and validate a bench manifest against bench-manifest.v1.schema.json.
    Exits 3 on an unsupported version, 2 on IO/parse/schema error."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    digest = hashlib.sha256(raw).hexdigest()
    data = read_yaml(path)
    if not isinstance(data, dict):
        raise FactoryError(f"{path}: the top level must be a mapping")
    if data.get("version") not in (1, None):
        raise FactoryError(f"{path}: unsupported bench manifest version {data.get('version')!r}", VERSION)
    schema = json.loads((SCHEMA_DIR / BENCH_MANIFEST_SCHEMA).read_text(encoding="utf-8"))
    errs = sorted(StrictValidator(schema).iter_errors(data), key=lambda e: list(map(str, e.absolute_path)))
    if errs:
        for e in errs:
            sys.stderr.write(f"{path}: error: {json_path(e.absolute_path)}: {e.message}\n")
        raise FactoryError(f"{path} is not a valid bench manifest")
    return data, digest


def bench_task(manifest: dict, task_id: str) -> dict:
    """Return a task dict from the manifest with `defaults` merged in."""
    defaults = manifest.get("defaults") or {}
    for raw in manifest.get("tasks") or []:
        if raw.get("id") == task_id:
            task = dict(raw)
            merged_limits = {**(defaults.get("limits") or {}), **(task.get("limits") or {})}
            if merged_limits:
                task["limits"] = merged_limits
            if "rubric" not in task and "rubric" in defaults:
                task["rubric"] = list(defaults["rubric"])
            merged_forbidden = list(dict.fromkeys([
                *(defaults.get("forbidden_patterns") or []),
                *(task.get("forbidden_patterns") or []),
            ]))
            if merged_forbidden:
                task["forbidden_patterns"] = merged_forbidden
            return task
    known = ", ".join(t["id"] for t in manifest.get("tasks") or [])
    raise FactoryError(f"--task {task_id}: not in manifest ({known})")


def bench_prompt(manifest_path: Path, task: dict) -> str:
    """Resolve a task's prompt text from `prompt` and/or `prompt_file`."""
    parts: list[str] = []
    if task.get("prompt"):
        parts.append(task["prompt"])
    if task.get("prompt_file"):
        pf = Path(task["prompt_file"])
        if not pf.is_absolute():
            pf = manifest_path.parent / pf
        try:
            text = pf.read_text(encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"task {task['id']}: cannot read prompt_file {pf}: {exc.strerror}") from exc
        except UnicodeDecodeError as exc:
            raise FactoryError(f"task {task['id']}: prompt_file {pf} is not UTF-8 text") from exc
        if not text.strip():
            raise FactoryError(f"task {task['id']}: prompt_file {pf} is empty")
        parts.append(text)
    return "\n\n".join(parts)


def bench_repo_path(task: dict, root: Path | None, overrides: dict[str, str]) -> Path:
    repo = task["repo"]
    if repo in overrides:
        return Path(overrides[repo])
    return (root / repo) if root else Path(repo)


def _git_run(repo: Path, *argv: str, binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *argv],
            capture_output=True,
            text=not binary,
            check=False,
        )
    except OSError as exc:
        raise FactoryError(f"git failed in {repo}: {exc.strerror}") from exc


def _git_verify_commit(repo: Path, sha: str) -> str | None:
    if not repo.is_dir():
        return None
    proc = _git_run(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _bench_base_commit(workdir: Path) -> str | None:
    proc = _git_run(workdir, "rev-list", "--max-parents=0", "HEAD")
    if proc.returncode != 0:
        return None
    roots = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(roots) != 1:
        return None
    msg = _git_run(workdir, "log", "-1", "--format=%s", roots[0])
    if msg.returncode != 0 or msg.stdout.strip() != BENCH_BASE_MSG:
        return None
    return roots[0]


def _bench_workdir_diff(workdir: Path) -> tuple[str, list[str]]:
    """Return (unified_diff, changed_files) relative to the bench-base root commit,
    capturing committed, staged, unstaged and untracked files without mutating the repo."""
    base = _bench_base_commit(workdir)
    if not base:
        raise FactoryError(f"{workdir}: not a bench checkout (missing {BENCH_BASE_MSG!r} root commit)")
    diff_proc = _git_run(workdir, "diff", "--no-ext-diff", base)
    if diff_proc.returncode != 0:
        raise FactoryError(f"{workdir}: git diff failed: {diff_proc.stderr.strip()}")
    names_proc = _git_run(workdir, "diff", "--name-only", base)
    tracked = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
    untracked_proc = _git_run(workdir, "ls-files", "--others", "--exclude-standard")
    untracked = [line.strip() for line in untracked_proc.stdout.splitlines() if line.strip()]
    changed = list(dict.fromkeys([*tracked, *untracked]))
    parts = [diff_proc.stdout] if diff_proc.stdout else []
    for rel in untracked:
        fpath = workdir / rel
        if not fpath.is_file():
            continue
        try:
            content = fpath.read_text(encoding="utf-8")
            lines = content.splitlines(keepends=True)
            diff_lines = list(difflib.unified_diff([], lines, fromfile="/dev/null", tofile=f"b/{rel}"))
            if diff_lines:
                parts.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n" + "".join(diff_lines))
                if not parts[-1].endswith("\n"):
                    parts[-1] += "\n"
        except UnicodeDecodeError:
            parts.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\nBinary files /dev/null and b/{rel} differ\n")
    return "".join(parts), changed


def _bench_audit_checkout(workdir: Path, task: dict | None = None, prompt_text: str | None = None) -> dict:
    """Audit a bench checkout for git isolation, contamination, limits, and allowed_paths."""
    if not workdir.is_dir():
        raise FactoryError(f"{workdir}: not a directory")
    findings: list[str] = []
    # 1. Git isolation checks
    inside = _git_run(workdir, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        findings.append("[isolation-git] directory is not a git work tree")
        return {"workdir": str(workdir), "clean": False, "changed_files": [], "diff_bytes": 0, "findings": findings, "diff": ""}
    remotes = _git_run(workdir, "remote").stdout.strip()
    if remotes:
        findings.append(f"[isolation-remote] git remotes present: {', '.join(remotes.splitlines())}")
    for ref_name in ("FETCH_HEAD", "ORIG_HEAD"):
        if (workdir / ".git" / ref_name).exists():
            findings.append(f"[isolation-git-ref] .git/{ref_name} exists in isolated checkout")
    base = _bench_base_commit(workdir)
    if not base:
        findings.append(f"[isolation-history] root commit is not {BENCH_BASE_MSG!r}")
    # Check git log for leaked upstream SHAs
    if task:
        log_out = _git_run(workdir, "log", "--all", "--format=%H%n%B").stdout
        for sha_field in ("parent_sha", "target_sha"):
            sha_val = task.get(sha_field)
            if sha_val and (sha_val in log_out or sha_val[:7] in log_out):
                findings.append(f"[isolation-sha-leak] {sha_field} ({sha_val[:7]}) found in checkout git log")
    # 2. Prompt leak check (if prompt_text given)
    if task and prompt_text is not None:
        tsha = task.get("target_sha")
        if tsha and (tsha in prompt_text or tsha[:7] in prompt_text):
            findings.append(f"[contamination-prompt] target_sha ({tsha[:7]}) appears in task prompt")
        for pat in task.get("forbidden_patterns") or []:
            if pat in prompt_text:
                findings.append(f"[contamination-prompt] forbidden pattern {pat!r} appears in task prompt")
    # 3. Diff, limits, scope and contamination checks
    diff_text, changed_files = ("", [])
    if base:
        diff_text, changed_files = _bench_workdir_diff(workdir)
    diff_bytes = len(diff_text.encode("utf-8"))
    if task:
        limits = task.get("limits") or {}
        if "max_diff_bytes" in limits and diff_bytes > limits["max_diff_bytes"]:
            findings.append(f"[limit-diff-bytes] diff is {diff_bytes} bytes, limit is {limits['max_diff_bytes']}")
        if "max_files_changed" in limits and len(changed_files) > limits["max_files_changed"]:
            findings.append(f"[limit-files] {len(changed_files)} files changed, limit is {limits['max_files_changed']}")
        allowed = task.get("allowed_paths")
        if allowed:
            globs = [g for g in (glob_compile(pat) for pat in allowed) if g is not None]
            outside = [f for f in changed_files if not any(g.match(f) for g in globs)]
            if outside:
                findings.append(f"[scope-violation] changed files outside allowed_paths: {', '.join(outside)}")
        tsha = task.get("target_sha")
        if tsha and (tsha in diff_text or tsha[:7] in diff_text):
            findings.append(f"[contamination-diff] target_sha ({tsha[:7]}) appears in diff")
        for pat in task.get("forbidden_patterns") or []:
            if pat in diff_text:
                findings.append(f"[contamination-diff] forbidden pattern {pat!r} appears in diff")
    return {
        "workdir": str(workdir),
        "clean": not findings,
        "changed_files": changed_files,
        "diff_bytes": diff_bytes,
        "findings": findings,
        "diff": diff_text,
    }


def _safe_extract_tar(raw: bytes, dest: Path) -> None:
    """Extract a git archive tar stream into dest without allowing path traversal."""
    dest_resolved = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        members = tf.getmembers()
        for m in members:
            target = (dest_resolved / m.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise FactoryError(f"archive member {m.name!r} escapes {dest}")
            if m.issym() or m.islnk():
                link_target = (target.parent / m.linkname).resolve() if not os.path.isabs(m.linkname) else Path(m.linkname).resolve()
                if link_target != dest_resolved and dest_resolved not in link_target.parents:
                    raise FactoryError(f"archive link {m.name!r} -> {m.linkname!r} escapes {dest}")
        tf.extractall(path=dest_resolved, members=members)


def _scrub_text(text: str, arm_name: str, workdir: Path) -> str:
    """Remove arm name and workdir paths from diffs/probe output before blinded packaging."""
    out = text
    for raw in (str(workdir.resolve()), str(workdir)):
        if raw:
            out = out.replace(raw, "<workdir>")
    if len(arm_name) >= 3:
        out = re.sub(re.escape(arm_name), "<arm>", out, flags=re.IGNORECASE)
    return out


def _abs_forms(path: Path) -> set[str]:
    forms = {os.path.abspath(path), os.path.realpath(path)}
    if os.path.isabs(str(path)):
        forms.add(str(path))
    return {f.rstrip("/") for f in forms if len(f.rstrip("/")) > 1}


def _instruction_lines(path: Path) -> set[str]:
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return set()
    return {line.strip() for line in text.splitlines() if re.search(r"\w", line)}


def _line_fragments(line: str) -> tuple[set[str], set[str]]:
    """Two sets. As written: the line, the line without leading list, heading or quote markers, and
    each sentence of it, so an arm that quotes one sentence of a longer instruction line, or drops its
    `- `, still matches. Stripped: each sentence without its closing punctuation."""
    bare = re.sub(r"^(?:[-*+>#]+|\d+[.)])\s+", "", line).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?;:])\s+", bare)]
    return {line, bare, *sentences}, {s.rstrip(".!?;:") for s in sentences}


_BARE_WORD_RE = re.compile(r"\w+(?:['’-]\w+)*")
_LETTER_OR_DIGIT_RE = re.compile(r"[^\W_]")
_SENTENCE_END = (".", "!", "?")
VARIANT_MASK_WORD_MIN = 3  # a shorter word (`id`, `x`, `C#`) is masked only as a whole line or quoted string
# Prose that is not part of an identifier or a path: no letter, digit, underscore or slash on either
# side, no dot, hyphen or tilde joining it to one before (`x.Stop.`, `non-Stop.`), and no dot run
# leading to one after (`No UI.md`). A sentence's own closing punctuation is a boundary, and so is
# a backslash after it: a repr of the text ends in a literal `\n`.
_NOT_JOINED_BEFORE = r"(?<![\w/\\])(?<![\w/\\][.~-])"
_NOT_JOINED_AFTER = r"(?![\w/])(?!\.+[\w/])"
# A bare word as a whole token: as above, and no hyphen on either side (`--pass`, `pass-through`).
_TOKEN_BEFORE = r"(?<![\w/\\-])(?<![\w/\\][.~])"
_TOKEN_AFTER = r"(?![\w/-])(?!\.+[\w/])"
# The end of a path: no word character next, and no dot or hyphen run leading to one, so `DIR.` at
# the end of a sentence is masked and `DIR.bak`, `DIR-old` and `DIR.d/x` are other paths.
_PATH_END = r"(?!\w)(?![.-]+[\w/])"
# Output glues a masked value to text that is not part of it: an escape, a colour code, a comment
# opener, a flag, emphasis, and any of them behind another (`///_No UI._`, `x\n-__No UI.__`). A
# wrapper unit is one such piece of text. Units stand in a run directly before the value, and the
# run counts where its first unit starts at a boundary of its own; a unit without one may follow
# any text. So a value starts where its own boundary test holds, or directly after such a run.
_TOKEN_START = r"(?<![\w/\\.~-])"
# Directly after the `-` of a removed diff line, at the start of a line or after an escaped newline.
_AT_DIFF_MARKER = r"(?<=(?<![^\n])-)|(?<=\\[nr]-)"


class _Unit(NamedTuple):
    ends: re.Pattern  # the unit, matched where it ends
    clean: re.Pattern | None  # what must hold where a run starts with this unit; None: nothing
    after: tuple[str, ...] | None  # the units that may stand directly before this one in a run; None: any


def _unit(body: str, clean: str | None = None, after: tuple[str, ...] | None = None) -> _Unit:
    return _Unit(re.compile(f"(?:{body})\\Z"), None if clean is None else re.compile(clean), after)


_COLOUR_CODE = r"[\x1bbBe3]\[[\d;]{0,16}m"
_UNITS = {
    # An escaped newline, return, tab or control character, as a repr or a JSON log prints one: `x\nNo UI.`
    "escape": _unit(r"\\(?:[nrt]|x[01][0-9a-fA-F]|u00[01][0-9a-fA-F]|0[0-3][0-7])"),
    # A colour code, as the terminal gets it or as a log escapes it: ESC[32m, `\x1b[1;32m`.
    "colour": _unit(_COLOUR_CODE),
    # The opener of a block comment whose marker ends in a hyphen: `<!--terse-->`, `{-terse-}`.
    "block": _unit(r"<[!%]--|\{-"),
    # The slashes that open a line comment: `//No UI.`, `///terse`. What stands before them tells a
    # comment from a path. A comment opens at the start of a line or after whitespace, a diff marker
    # or code punctuation (`x = 1; //`, `call();//`); in a path or a URL a word character, `:`, `.`,
    # `~`, a backslash or another slash stands there (`a//b`, `http://`, `.//x`, `/////x`), and so
    # does a flag letter or emphasis (`-I//x`, `_//x`), so of the units only an escape or a colour
    # code leads up to them.
    "slashes": _unit(r"(?<!/)/{2,4}", r"(?<![\w:/\\.~])", ("escape", "colour")),
    # The two hyphens that open a line comment, also behind the `-` of a removed diff line. Directly
    # before a name they read as a flag, so only a path, or another unit, follows them: `--DIR`,
    # `--_name_`, `---_name_` at the start of a line; not `--name`.
    "dashes": _unit(rf"(?:(?<!-)|{_AT_DIFF_MARKER})--", rf"{_TOKEN_START}|{_AT_DIFF_MARKER}"),
    # One hyphen that starts a token, with or without a flag letter: a diff or list marker, or a
    # flag glued to its value (`-No UI.`, `-DIR`, `-IDIR`; not `--name`, `a-b`).
    "dash": _unit(r"(?<!-)-[A-Za-z]?", _TOKEN_START),
    # The `-` of a removed diff line.
    "diff": _unit(rf"-(?:{_AT_DIFF_MARKER})"),
    # Underscore emphasis and strikethrough that open at a word edge: `_text_`, `___text___`,
    # `~~text~~`; not `snake_text`, `~/text`.
    "underscore": _unit(r"(?<!_)_+", _TOKEN_START),
    "strike": _unit(r"(?<!~)~~", _TOKEN_START),
}
_UNIT_REACH = 32  # characters searched for one unit; the longest is a colour code of 24
_RUN_DEPTH = 8  # units in one run
# The units a run is made of. `diff` is left out: it is a `dash` that needs the start of a line.
_RUN_UNITS = tuple(name for name in _UNITS if name != "diff")
_GLUE = ("escape", "colour", "block", "slashes", "dash", "underscore", "strike")


def _run_ends(text: str, name: str, pos: int, depth: int = _RUN_DEPTH) -> bool:
    """Whether a run of wrapper units ends at `pos` with the unit `name`."""
    unit = _UNITS[name]
    m = unit.ends.search(text, max(0, pos - _UNIT_REACH), pos)
    if m is None:
        return False
    if unit.clean is None or unit.clean.match(text, m.start()) is not None:
        return True
    return depth > 1 and any(_run_ends(text, other, m.start(), depth - 1) for other in unit.after or _RUN_UNITS)


class _Opening:
    """The test for where a value starts: where `clean` holds, or directly after a run of wrapper
    units that ends with one of `units`. Used like a compiled pattern: `match(text, pos)`."""

    def __init__(self, clean: str, units: tuple[str, ...] = _GLUE):
        self.clean = re.compile(clean)
        self.units = units

    def match(self, text: str, pos: int):
        if self.clean.match(text, pos) is not None:
            return True
        return True if any(_run_ends(text, name, pos) for name in self.units) else None


# Where a value ends although an underscore or a hyphen follows: before the underscores that close
# emphasis (`text_`, `text___`; not `text_more`), and before the closer of a block comment.
_BEFORE_EMPHASIS = r"(?=_+(?!\w))"
_BEFORE_BLOCK_CLOSE = r"(?=--%?>)|(?=-\})"
_BEFORE_COLOUR = r"(?=[ \t]*(?:\x1b|\\x1[bB]|\\u001[bB]|\\033|\\e)\[[\d;]*m)"


def _edge(*alternatives: str) -> re.Pattern:
    """One zero-width test that holds where any of the alternatives does."""
    return re.compile("|".join(f"(?:{alt})" for alt in alternatives))


def _bounded(before: re.Pattern | None, after: re.Pattern | None):
    """Accept a match where `before` holds at its start and `after` at its end."""
    def ok(text: str, m: re.Match) -> bool:
        return ((before is None or before.match(text, m.start()) is not None)
                and (after is None or after.match(text, m.end()) is not None))
    return ok


def _apply_sub(text: str, sub: tuple) -> str:
    """Apply one (pattern, replacement, accept) substitution. With `accept`, the pattern finds
    candidates and `accept(text, match)` decides each one against the unchanged text; a refused
    candidate is looked for again one character on."""
    pattern, repl, accept = sub
    if accept is None:
        return pattern.sub(repl, text)
    out: list[str] = []
    done = pos = 0
    while (m := pattern.search(text, pos)) is not None:
        if m.end() > m.start() and accept(text, m):
            out += (text[done:m.start()], repl)
            done = pos = m.end()
        else:
            pos = m.start() + 1
    if not out:
        return text
    out.append(text[done:])
    return "".join(out)


def _prose_like(fragment: str) -> bool:
    """Two or more words, or one word that closes a sentence (`No UI.`, `No UI`, `Stop.`): text that
    reads as prose. A word is any run without whitespace that holds a letter or a digit, so it may
    carry punctuation of its own (`No C++.`, `No I/O`, `Use C#.`). A run with neither is a bare
    symbol, and a fragment that holds one is prose only when it has two or more runs and closes with
    `.`, `!` or `?` (`A & B.`). Without that close it is a code line (`a + b`), and so is a single
    word that does not close a sentence (`pass`, `C++`). Prose has two letters or more."""
    if len(re.findall(r"[^\W\d_]", fragment)) < 2:
        return False
    runs = fragment.split()
    closed = fragment.endswith(_SENTENCE_END)
    if all(_LETTER_OR_DIGIT_RE.search(run) for run in runs):
        return len(runs) > 1 or closed
    return len(runs) > 1 and closed


def _word_like(fragment: str) -> bool:
    """One word of VARIANT_MASK_WORD_MIN or more characters that is masked as a whole token: a bare
    word (`pass`), or a word that carries punctuation of its own, with or without closing
    punctuation after it (`C++`, `I/O`, `C++.`). A bare word that closing punctuation follows
    (`Note:`) is not: without the punctuation it is half a sentence, which is not masked either."""
    if len(fragment) < VARIANT_MASK_WORD_MIN or re.search(r"\s", fragment):
        return False
    if _BARE_WORD_RE.fullmatch(fragment):
        return True
    core = fragment.rstrip(".!?;:,")
    return bool(_LETTER_OR_DIGIT_RE.search(core)) and not _BARE_WORD_RE.fullmatch(core)


_PROSE_OK = _bounded(_Opening(_NOT_JOINED_BEFORE), _edge(_NOT_JOINED_AFTER, _BEFORE_EMPHASIS))
# A bare word takes no flag and no emphasis on one side only (`--pass`, `-pass`, `_pass`, `pass_`
# stay), but a `-` that starts a line is a diff marker: `-pass now` on a removed line.
_TOKEN_OK = _bounded(_Opening(_TOKEN_BEFORE, ("escape", "colour", "block", "slashes", "diff")),
                     _edge(_TOKEN_AFTER, _BEFORE_BLOCK_CLOSE))
# A colour code as the terminal gets it or as a log escapes it, whole.
_COLOUR_SEQ = r"(?:\x1b|\\+(?:x1[bB]|u001[bB]|033|e))\[[\d;]{0,16}m"
_ESCAPED_SPACES = r"(?:[ \t]|\\+[nrt])*"
# A whole line: from the start of a line, or an escaped newline, only markers stand before the
# text (anything but a word character; a colour code or an escaped tab counts as one), and only
# markers or colour codes after it, up to the end of the line or an escaped newline. A block
# comment is a line of its own: from its opener to its closer, only markers and escaped whitespace
# beside the text (`x = 1; /* ok */`, `/*// ok\n*/`). The marker directly before the text must not
# join it to a path or a name: not a `.`, `/`, backslash, `~`, `<` or `-`, unless it ends a run of
# wrapper units: one hyphen of a diff or list marker, the slashes of a comment opener, or a block
# opener (`-ok`, `//ok`, `<!--//ok`; `./ok`, `://ok`, `--ok` stay).
_MARK = r"(?:" + _COLOUR_SEQ + r"|[^\w\n])"
_BLOCK_MARK = r"(?:" + _COLOUR_SEQ + r"|\\+[nrt]|[^\w\n])"
_BLOCK_CLOSER = r"(?:\*/|--%?>|-\})"
_LINE_LEAD_ENDS = re.compile(r"(?m)(?:^|(?<=\\[nr]))(?:\\+t|" + _MARK + r")*\Z")
_LINE_TAIL = re.compile(r"(?m)(?![/\\])(?=" + _MARK + r"*$)|(?=" + _COLOUR_SEQ + _MARK + r"*$)|(?=(?:" + _COLOUR_SEQ
                        + r"|[^\w\n/\\])*\\+[nr])")
_BLOCK_LEAD_ENDS = re.compile(r"(?:/\*|<[!%]--|\{-)" + _BLOCK_MARK + r"*\Z")
_BLOCK_TAIL = re.compile(r"(?![/\\](?!\\*[nrt]))" + _BLOCK_MARK + r"*?" + _BLOCK_CLOSER)
_LINE_OPEN = _Opening(r"(?<![\w./\\~<-])", ("escape", "colour", "block", "slashes", "dash"))
_LINE_REACH = 256  # characters searched for the start of the line


def _whole_line(text: str, start: int, end: int) -> bool:
    """Whether text[start:end] is all that its line, or its block comment, holds apart from markers."""
    if _LINE_OPEN.match(text, start) is None:
        return False
    low = max(0, start - _LINE_REACH)
    return ((_LINE_TAIL.match(text, end) is not None and _LINE_LEAD_ENDS.search(text, low, start) is not None)
            or (_BLOCK_TAIL.match(text, end) is not None and _BLOCK_LEAD_ENDS.search(text, low, start) is not None))


# A layer is a pair of markers with nothing but the wrapped text between them.
_EMPHASIS_OPEN = re.compile(r"(?:(?<!\*)\*+|(?<!_)_+|(?<!~)~~|(?<!=)==)\Z")
_QUOTE_OPEN = re.compile(r"(?P<quote>\\*[\"'`])" + _ESCAPED_SPACES + r"\Z")
_QUOTE_PAD = re.compile(_ESCAPED_SPACES)
_COLOUR_OPEN = re.compile(_COLOUR_CODE + r"[ \t]*\Z")
_COLOUR_CLOSE = re.compile(_BEFORE_COLOUR)
_EMPHASIS_BEFORE = _Opening(r"(?<![\w*~=])", ("escape", "colour"))
_EMPHASIS_AFTER = re.compile(r"(?![\w*~=])")
_EMPHASIS_BLOCK_CLOSE = re.compile(r"\*+/")
_QUOTE_BEFORE = _Opening(r"(?<!\w)", ("escape", "colour"))
_LAYER_REACH = 64  # characters searched for one opener
_LAYER_DEPTH = 8  # layers around one text


def _layers(text: str, start: int, end: int):
    """Each layer directly around text[start:end], as (start, end, delimited). An emphasis layer is
    the same run of `*` or `_`, `~~` or `==` on both sides, and is delimited where no word character
    or further emphasis marker joins it; the `*/` that closes a block comment may follow it
    (`*ok**/`). A quoted layer is the same quote on both sides, escaped or not, with spaces or
    escaped whitespace inside it (`'ok\\n'`, `\\"ok\\"`), and is delimited where no word character
    stands before it. A colour code with another one after the text delimits itself. A layer also
    starts after an escape or a colour code."""
    low = max(0, start - _LAYER_REACH)
    m = _EMPHASIS_OPEN.search(text, low, start)
    if m is not None:
        mark = m.group()
        stop = end + len(mark)
        if text.startswith(mark, end) and (not text.startswith(mark[0], stop)
                                           or _EMPHASIS_BLOCK_CLOSE.match(text, stop) is not None):
            yield (m.start(), stop,
                   _EMPHASIS_BEFORE.match(text, m.start()) is not None and _EMPHASIS_AFTER.match(text, stop) is not None)
    m = _QUOTE_OPEN.search(text, low, start)
    if m is not None:
        stop = _QUOTE_PAD.match(text, end).end()
        # The opener may carry more backslashes than the closer (`\\"ok"`): try each count.
        for at in range(m.start("quote"), m.end("quote")):
            quote = text[at:m.end("quote")]
            if text.startswith(quote, stop):
                yield at, stop + len(quote), _QUOTE_BEFORE.match(text, at) is not None
    m = _COLOUR_OPEN.search(text, low, start)
    if m is not None and _COLOUR_CLOSE.match(text, end) is not None:
        yield m.start(), end, True


def _wrapped(text: str, start: int, end: int, depth: int = _LAYER_DEPTH) -> bool:
    """Whether text[start:end] is all that a quoted, emphasised or coloured string holds, under one
    layer or several (`**_ok_**`, `_"ok"_`): some layer around it is delimited, or is a whole line
    or a whole block comment (`//_ok_`, `/*_ok_*/`)."""
    for outer_start, outer_end, delimited in _layers(text, start, end):
        if (delimited or _whole_line(text, outer_start, outer_end)
                or (depth > 1 and _wrapped(text, outer_start, outer_end, depth - 1))):
            return True
    return False


def _short_fragment_subs(as_written: set[str], stripped: set[str]) -> list[tuple]:
    """Substitutions for instruction fragments under VARIANT_MASK_LINE_MIN characters, longest first.
    A prose-like fragment is masked anywhere it is not joined to an identifier or a path. Any other
    fragment is masked only as written, never in its stripped form: where it is all that a line or a
    block comment holds apart from markers (see _whole_line); where it is all that a quoted,
    emphasised or coloured string holds, under one layer or several (see _wrapped); and a single
    word of VARIANT_MASK_WORD_MIN or more characters, bare or with punctuation of its own (see
    _word_like), also wherever it stands as a whole token.
    A line also starts after an escaped newline and ends before one."""
    subs: list[tuple] = []
    short = {f for f in as_written | stripped if 0 < len(f) < VARIANT_MASK_LINE_MIN and re.search(r"\w", f)}
    for frag in sorted(short, key=lambda f: (-len(f), f)):
        esc = re.escape(frag)
        if _prose_like(frag):
            subs.append((re.compile(esc), "<instruction-line>", _PROSE_OK))
        elif frag in as_written:
            subs.append((re.compile(esc), "<instruction-line>",
                         lambda text, m: (_whole_line(text, m.start(), m.end())
                                          or _wrapped(text, m.start(), m.end()))))
            if _word_like(frag):
                subs.append((re.compile(esc), "<instruction-line>", _TOKEN_OK))
    return subs


_NAME_OK = _bounded(_Opening(r"(?<![\w-])"), _edge(r"(?![\w-])", _BEFORE_EMPHASIS, _BEFORE_BLOCK_CLOSE))


def _name_sub(name: str) -> tuple:
    """`name` as a whole word, in any case: not next to a letter, digit, underscore or hyphen,
    except that it may follow a run of wrapper units (see _UNITS) and end before closing emphasis or
    the closer of a block comment."""
    return (re.compile(re.escape(name), re.IGNORECASE), "<arm>", _NAME_OK)


# A directory one segment deep (`/app`) is also a common part of other paths (`a/app/main.py` in a
# diff header), so it is masked only where a path starts.
_ROOT_DIR_BEFORE = _Opening(r"(?<![\w./~-])|(?<=://)", (*_GLUE, "dashes"))
_DIR_AFTER = _edge(_PATH_END, r"(?=_+" + _PATH_END + ")")


def _dir_subs(vdir: Path, arm_dirs: dict[str, Path]) -> list[tuple]:
    """Substitutions for the absolute --variants path and each arm's absolute workdir, longest first.
    A directory two or more segments deep is masked whatever stands before it (`-IDIR`, `file://DIR`,
    `x\\nDIR`); what follows must end the path, see _PATH_END."""
    paths = {(f, "<variants>") for f in _abs_forms(vdir)}
    for wdir in arm_dirs.values():
        paths |= {(f, "<workdir>") for f in _abs_forms(wdir)}
    subs: list[tuple] = []
    for form, token in sorted(paths, key=lambda p: (-len(p[0]), p)):
        before = None if form.count("/") > 1 else _ROOT_DIR_BEFORE
        subs.append((re.compile(re.escape(form)), token, _bounded(before, _DIR_AFTER)))
    return subs


def _masks_any(subs: list[tuple], text: str) -> bool:
    return any(_apply_sub(text, sub) != text for sub in subs)


def _strings(value):
    """Every string in a JSON-like value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


_REL_PATH_BEFORE = _Opening(r"(?<![\w.-])", (*_GLUE, "dashes"))
_TEXT_BEFORE = _Opening(r"(?<!\w)")
_TEXT_AFTER = _edge(r"(?!\w)", _BEFORE_EMPHASIS)


def _variant_masker(vdir: Path, vid: str, variant: dict, arm_dirs: dict[str, Path], names: list[str]):
    """Variant mode: return the function that masks one text of either arm. Both arms get the same
    function, so whatever it hides in one arm it hides in the other. In order it masks:
    an instruction path `[DIR/]<id>/files|baseline/...` as <instructions>; a line found in only one of
    an entry's files/ and baseline/ copies, or a sentence of it, as <instruction-line>: anywhere
    when 8 or more characters, by context when shorter (see _short_fragment_subs);
    the absolute --variants path as <variants> and each arm's absolute workdir as <workdir> (see
    _dir_subs); each arm name and the variant id as <arm>, only as whole words (see _name_sub).
    A value also starts directly after a run of wrapper units: escapes, colour codes, comment
    openers, a flag and emphasis, in any order (see _UNITS); a short single word takes no flag and
    no emphasis on one side only."""
    subs: list[tuple] = []
    vforms = sorted(_abs_forms(vdir), key=len, reverse=True)
    prefix = "(?P<abs>(?:" + "|".join(map(re.escape, vforms)) + ")/)?" if vforms else "(?P<abs>(?!))?"
    subs.append((re.compile(prefix + re.escape(vid) + r"/(?:files|baseline)(?:/[^\s'\"`<>()\[\]{},;]*)?"),
                 "<instructions>",
                 lambda text, m: m.group("abs") is not None or _REL_PATH_BEFORE.match(text, m.start()) is not None))
    as_written: set[str] = set()
    stripped: set[str] = set()
    for entry in variant["entries"]:
        base = vdir / vid
        for line in (_instruction_lines(base / "files" / entry["target"])
                     ^ _instruction_lines(base / "baseline" / entry["target"])):
            written, bare = _line_fragments(line)
            as_written |= written
            stripped |= bare
    lines = as_written | stripped
    for line in sorted((ln for ln in lines if len(ln) >= VARIANT_MASK_LINE_MIN), key=lambda ln: (-len(ln), ln)):
        accept = _bounded(_TEXT_BEFORE if re.match(r"\w", line) else None,
                          _TEXT_AFTER if re.search(r"\w$", line) else None)
        subs.append((re.compile(re.escape(line)), "<instruction-line>", accept))
    subs += _dir_subs(vdir, arm_dirs)
    subs += _short_fragment_subs(as_written, stripped)
    subs += [_name_sub(name) for name in sorted(set(names), key=lambda n: (-len(n), n))]

    def mask(text: str) -> str:
        for sub in subs:
            text = _apply_sub(text, sub)
        return text
    return mask


# --------------------------------------------------------------------------
# bench package, variant mode: the check on the finished packet
#
# Nothing here uses the masker, its fragments or its wrapper rules: the check reads the stored
# instruction files again and looks for their text in the packet as it would be written. Whatever
# the masker missed, for whatever reason, is found here or is not a whole instruction.
# --------------------------------------------------------------------------

_PRIVATE_MARKERS_RE = re.compile(r"(?:(?:[-*+>#]+|\d+[.)])\s+)+")  # leading list, heading and quote markers
# Marks that open or close a text: emphasis and code marks and the backslash that escapes one,
# quotes straight and curly, and brackets. Any number of them comes off either end of a text.
_PRIVATE_MARKS = "*_~=`\\\"'“”‘’„‚«»‹›()[]{}<>"
_PRIVATE_CLOSERS = ".!?;:,"
_PRIVATE_PUNCTUATION_RE = re.compile(r"[.!?]+")
_PRIVATE_MARK_RE = re.compile(r"[^\w\s]|_")  # one mark or punctuation character
_PRIVATE_SUPERSCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_PRIVATE_BRACKETS = {")": "(", "]": "[", "}": "{"}
# An HTML tag: `<b>`, `</b>`, `<br/>`, `<a href="x.md">`. Its groups are the `/` of a closing
# tag, the name, and the `/` of a self-closing one.
_PRIVATE_TAG_RE = re.compile(r"<(/?)([A-Za-z][\w:-]*)(?:\s[^<>]*?)?(/?)>")
_PRIVATE_LAST_TAG_RE = re.compile(_PRIVATE_TAG_RE.pattern + r"\Z")
# The tags HTML lets stand with no closing tag: the empty elements and those whose end is implied.
_PRIVATE_OPEN_TAGS = frozenset({"br", "hr", "img", "wbr", "li", "p", "dt", "dd", "tr", "td", "th"})
# A note in square brackets: numbers (`[1]`, `[1, 2]`, `[1-3]`), a footnote (`[^1]`, `[^note]`)
# or citation keys (`[@key]`). A slice (`[0:2]`) and a word (`[sic]`, `[ch]`) are none.
_PRIVATE_NOTE_RE = re.compile(r"\[(?:\d[\d\s,;–-]*|\^[\w-]+|@[^\[\]]*)\]")
# What a backslash escapes in a link: any ASCII punctuation character.
_PRIVATE_ESCAPABLE = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_PRIVATE_TITLE_CLOSE = {'"': '"', "'": "'", "(": ")"}  # what opens the title of a link, and what closes it


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _private_tag_names(text: str) -> set[str]:
    """The names whose opening tag is markup in a text: those the text both opens and closes
    (`b` in `<b>Never push.</b>`), and those HTML lets stand unclosed (`<br>`, `<li>`)."""
    names: dict[bool, set[str]] = {False: set(), True: set()}
    for tag in _PRIVATE_TAG_RE.finditer(text):
        names[bool(tag[1])].add(tag[2].lower())
    return names[False] & names[True] | _PRIVATE_OPEN_TAGS


def _private_is_markup(tag: re.Match, names: set[str]) -> bool:
    """Whether a tag is markup: a closing tag, a self-closing one, or an opening one of a name
    that its line or its file closes or that HTML lets stand unclosed. Any other opening tag is
    text, as the placeholders `<model>` and `<arm>` are."""
    return bool(tag[1] or tag[3]) or tag[2].lower() in names


class _Link(NamedTuple):
    """An inline link: where the `[` of its text, the `(` of its target and the end of that target
    are, the end being the place just past the closing `)`. In a slice of the line, `text` or
    `opened` is -1 when the slice starts after it, and `closed` is false when the slice ends
    before the `)`: `end` is then the end of the slice."""
    text: int
    opened: int
    end: int
    closed: bool = True


def _private_link_end(text: str, at: int) -> int | None:
    """Where the target of an inline link ends, given the `(` that opens it: just past its `)`,
    or None when what follows is no target. A target is a destination, then after a space an
    optional title. The destination is in angle brackets (`<docs/a b.md>`, where spaces and round
    brackets are plain text) or bare, with no space and with its round brackets in pairs
    (`docs/a(b).md`). The title is in double quotes, single quotes or round brackets
    (`"Use ) here"`). A backslash takes the next punctuation character out of all of this, so
    `docs/a\\)b.md` and `"Say \\"hi\\""` each stay one piece, and the `\\\\` of `docs/a\\\\)` is a
    backslash that leaves the `)` to close the target."""
    size = len(text)

    def spaces(i: int) -> int:
        while i < size and text[i] == " ":
            i += 1
        return i

    def step(i: int) -> int:  # past one character, or past a backslash and the character it escapes
        return i + 2 if text[i] == "\\" and text[i + 1:i + 2] in _PRIVATE_ESCAPABLE else i + 1

    i = spaces(at + 1)
    if text[i:i + 1] == "<":
        i += 1
        while i < size and text[i] not in "<>":
            i = step(i)
        if text[i:i + 1] != ">":
            return None
        i += 1
    else:
        depth = 0
        while i < size and text[i] != " ":
            if text[i] == "(":
                depth += 1
            elif text[i] == ")":
                if not depth:
                    break
                depth -= 1
            i = step(i)
        if depth:
            return None
    after = spaces(i)
    if i < after < size and text[after] in _PRIVATE_TITLE_CLOSE:
        close = _PRIVATE_TITLE_CLOSE[text[after]]
        i = after + 1
        while i < size and text[i] != close:
            if close == ")" and text[i] == "(":
                return None
            i = step(i)
        if i >= size:
            return None
        after = spaces(i + 1)
    return after + 1 if text[after:after + 1] == ")" else None


def _private_links(text: str) -> list[_Link]:
    """The inline links of a line, an image among them: square brackets in a pair, then a target
    as `_private_link_end` reads it. A backslash before a bracket takes it out of the pairing, so
    `\\[Never push.](docs/x.md)` holds no link. A reference link (`[text][ref]`) is none of these."""
    links: list[_Link] = []
    opened: list[int] = []
    at, size = 0, len(text)
    while at < size:
        if text[at] == "\\" and text[at + 1:at + 2] in _PRIVATE_ESCAPABLE:
            at += 2
            continue
        if text[at] == "[":
            opened.append(at)
        elif text[at] == "]" and opened:
            first = opened.pop()
            end = _private_link_end(text, at + 1) if text[at + 1:at + 2] == "(" else None
            if end:
                links.append(_Link(first, at + 1, end))
                at = end
                continue
        at += 1
    return links


def _private_targets(links: list[_Link], lo: int, hi: int) -> list[_Link]:
    """The link targets that the slice `lo` to `hi` of a line holds, whole or in part, with their
    places counted from the start of the slice."""
    return [_Link(link.text - lo if link.text >= lo else -1, link.opened - lo if link.opened >= lo else -1,
                  min(link.end, hi) - lo, link.end <= hi)
            for link in links if link.opened < hi and link.end > lo]


def _private_inside(size: int, targets: list[_Link]) -> list[int]:
    """For each place of a text, -1 when it is outside every link target, and otherwise where
    that target opens: the place of its `(`, or 0 when the text starts inside the target. The `(`
    itself is outside, and the `)` that closes the target is inside."""
    inside = [-1] * size
    for target in targets:
        for at in range(target.opened + 1, target.end):
            inside[at] = max(target.opened, 0)
    return inside


def _private_closing_steps(form: str, names: set[str], targets: list[_Link] = ()) -> dict[int, set[int]]:
    """For each place in a text, where the pieces of closing markup that start there end. A piece
    is one mark or superscript digit; a tag (`</b>`) or a whole element (`<sup>1</sup>`); a note
    in square brackets (`[1]`, `[^1]`, `[@key]`); the target of a link; or an attribute list
    (`{.rule}`, `{#id}`, `{: .rule}`). Brackets of the same kind nest.

    The target of an inline link is one piece, from its `(` to the end `_private_link_end` found
    (`](docs/a\\)b.md)`, `](docs/x.md "Use ) here")`), or to the end of the text when the text
    stops inside it. Nothing in the target is a piece of its own or pairs with a bracket outside
    it. Round or square brackets straight after a `]` that are no such target count as one all
    the same, paired by nesting alone: `][ref]`, and the `(x "a" b)` of `[Never push.](x "a" b)`."""
    steps: dict[int, set[int]] = {}
    inside = _private_inside(len(form), targets)
    ends = {target.opened: target.end for target in targets if target.opened >= 0}
    opened: dict[str, list[int]] = {"(": [], "[": [], "{": []}
    for at, char in enumerate(form):
        if inside[at] >= 0:
            continue
        if at in ends:
            steps[at] = {ends[at]}
            continue
        if char in _PRIVATE_SUPERSCRIPTS or _PRIVATE_MARK_RE.match(char):
            steps.setdefault(at, set()).add(at + 1)
        if char in opened:
            opened[char].append(at)
        elif char in _PRIVATE_BRACKETS and opened[_PRIVATE_BRACKETS[char]]:
            first = opened[_PRIVATE_BRACKETS[char]].pop()
            inner, before = form[first + 1], form[first - 1] if first else ""
            if (before == "]" and char in ")]") or (char == "]" and _PRIVATE_NOTE_RE.fullmatch(form, first, at + 1)) \
                    or (char == "}" and inner in "#.:"):
                steps[first].add(at + 1)
    unclosed: dict[str, list[int]] = {}
    for tag in _PRIVATE_TAG_RE.finditer(form):
        if inside[tag.start()] >= 0 or not _private_is_markup(tag, names):
            continue
        steps[tag.start()].add(tag.end())
        if tag[1]:
            if unclosed.get(tag[2].lower()):
                steps[unclosed[tag[2].lower()].pop()].add(tag.end())
        elif not tag[3]:
            unclosed.setdefault(tag[2].lower(), []).append(tag.start())
    return steps


def _private_sentences(form: str, names: set[str],
                       targets: list[_Link] = ()) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """The sentences of a text, and what follows its last one, each as the places where it starts
    and ends. A sentence ends at its `.`, `!` or `?` when closing markup, of any number of pieces,
    leads from there to a space or to the end of the text (`push.** No`, `Ready.”) No`,
    `push.</b> No`, `push.](docs/x.md)**[1] No`); `calc.py` and `v1.2` end none. The markup
    belongs to neither sentence, and what opens the next one stays on it. Markup that holds a
    letter or a digit closes a sentence only when a letter or a digit stands before the
    punctuation in the same word and no backslash escapes the punctuation, so `'.[0]'` and the
    pattern `v[0-9]+\\.[0-9]+` end none.

    The target of an inline link is no text: no sentence ends or starts in it, so the title of
    `[Never push.](docs/x.md "First. Next.") No UI.` gives no sentence `Next.`, and its spaces
    split no word, so the word before the period of `[Never push](docs/x.md "A - "). No` runs
    back to `push`."""
    size = len(form)
    inside = _private_inside(size, targets)
    runs = [run for run in _PRIVATE_PUNCTUATION_RE.finditer(form) if inside[run.start()] < 0]
    if not runs:
        return [], [(0, size)]
    steps = _private_closing_steps(form, names, targets)
    # A target that holds no letter and no digit is passed like the marks it is made of.
    plain = {target.opened: target.end for target in targets
             if target.opened >= 0 and not _LETTER_OR_DIGIT_RE.search(form, target.opened, target.end)}
    # From each place: whether closing markup reaches a space or the end, and where marks alone do.
    reaches, marks = [False] * size + [True], [-1] * size + [size]
    for at in range(size - 1, -1, -1):
        if inside[at] >= 0:
            continue
        if form[at] == " ":
            reaches[at], marks[at] = True, at
        else:
            reaches[at] = any(reaches[to] for to in steps.get(at, ()))
            marks[at] = marks[plain.get(at, at + 1)] if _PRIVATE_MARK_RE.match(form[at]) else -1

    def word(at: int) -> int:  # where the word that ends at a place starts
        while True:
            at = form.rfind(" ", 0, at) + 1
            if not at or inside[at - 1] < 0:
                return at
            at = inside[at - 1]

    ends, starts, live = [], {0}, set()
    for run in runs:
        at = run.end()
        worded = form[run.start() - 1:run.start()] != "\\" and _LETTER_OR_DIGIT_RE.search(
            form, word(run.start()), run.start())
        if worded and reaches[at]:
            live.add(at)
        elif marks[at] >= 0:
            starts.add(marks[at] + 1)
        else:
            continue
        ends.append(at)
    for at in range(size + 1):  # every reading of the markup counts: each place it ends starts a sentence
        if at in live:
            if at == size or form[at] == " ":
                starts.add(at + 1)
            else:
                live |= steps.get(at, set())
    closed, rest = [], []
    for start in sorted(starts):
        nxt = bisect.bisect_right(ends, start)
        if nxt < len(ends):
            closed.append((start, ends[nxt]))
        else:
            rest.append((start, size))
    return closed, rest


def _private_link_target(form: str, targets: list[_Link] = ()) -> int | None:
    """Where the target of a link that ends a text starts: the `(` of `[Never push](docs/x.md)`,
    the second `[` of `[Never push][ref]`. None when the text ends in no link: `fns[i](x)` is a
    call, since its first bracket follows a letter. An inline link is one that `_private_links`
    found in the line, so the `(` of `[Never push](docs/a\\)b.md "Use ) here")` is the one after
    the `]`; a text that stops inside such a target, or holds it without the `[` of its text, ends
    in no link. Brackets that are no inline link pair by nesting alone."""
    for target in targets:
        if target.end == len(form):
            if not target.closed or target.text < 0:
                return None
            return None if target.text and _LETTER_OR_DIGIT_RE.match(form[target.text - 1]) else target.opened

    def opener(close: int) -> int | None:
        depth = 0
        for at in range(close, -1, -1):
            if form[at] == form[close]:
                depth += 1
            elif form[at] == _PRIVATE_BRACKETS[form[close]]:
                depth -= 1
                if not depth:
                    return at
        return None
    if form[-1] not in ")]":
        return None
    target = opener(len(form) - 1)
    if not target or form[target - 1] != "]":
        return None
    text = opener(target - 1)
    if text is None or (text and _LETTER_OR_DIGIT_RE.match(form[text - 1])):
        return None
    return target


def _private_bare(line: str, lo: int, hi: int, names: set[str], links: list[_Link] = ()) -> tuple[int, int]:
    """The slice `lo` to `hi` of a line without the marks and the tags at its ends, however many
    there are, and without the target of a link that ends it when two or more words are left: a
    one-word link keeps its target, so `[Guide](docs/guide.md)` is not shown by `Guide` alone.
    Returns where the text that is left starts and ends in the line."""
    while True:
        while line[lo] == " ":
            lo += 1
        while line[hi - 1] == " ":
            hi -= 1
        tag = _PRIVATE_TAG_RE.match(line, lo, hi)
        if tag and _private_is_markup(tag, names) and _LETTER_OR_DIGIT_RE.search(line, tag.end(), hi):
            lo = tag.end()
            continue
        tag = _PRIVATE_LAST_TAG_RE.search(line, lo, hi)
        if tag and _private_is_markup(tag, names) and _LETTER_OR_DIGIT_RE.search(line, lo, tag.start()):
            hi = tag.start()
            continue
        target = _private_link_target(line[lo:hi], _private_targets(links, lo, hi))
        if target and len(line[lo:lo + target].split()) >= 2 and _LETTER_OR_DIGIT_RE.search(line, lo, lo + target):
            hi = lo + target
        elif line[hi - 1] in _PRIVATE_MARKS:  # the end first: a link target needs its `[` still in place
            hi -= 1
        elif line[lo] in _PRIVATE_MARKS:
            lo += 1
        else:
            return lo, hi


def _private_forms(line: str, tags: frozenset[str] | set[str] = frozenset()) -> set[str]:
    """The texts that count as one private line when a packet shows them: the line; the line
    without its leading markers; either without the marks and tags at its ends; each sentence of
    these, without the marks and tags at its ends; and each of two or more words without its
    closing punctuation. The steps repeat on what they give, so marks inside marks and sentences
    inside marks come apart too. A one-word text such as `Stop.` counts only as written: once a
    text has lost its closing punctuation, what the steps give from its end counts only with two
    or more words, so `Go on. Stop.` gives `Go on. Stop` and never the bare `Stop`. `tags` names
    the tags that the line's file closes, on this line or on another.

    Every text is a slice of the line, kept by its places in it. The inline links are read once,
    from the whole line, so a slice that has lost a link's `[` or the end of its target (`Go](
    docs/x.md "First. Next.") now.`) still has that target read as one."""
    whole = _squash(line)
    names = _private_tag_names(whole) | tags
    links = _private_links(whole)
    marked = _PRIVATE_MARKERS_RE.match(whole)
    # Each text with whether its end has lost closing punctuation that the line has there.
    forms = {(0, len(whole)): False} if marked and _LETTER_OR_DIGIT_RE.search(whole) else {}
    todo = [(marked.end() if marked else 0, len(whole), False)]
    while todo:
        lo, hi, cut = todo.pop()
        form = whole[lo:hi]
        if not _LETTER_OR_DIGIT_RE.search(form) or (cut and len(form.split()) < 2):
            continue
        if (lo, hi) in forms and forms[lo, hi] <= cut:  # seen cut and reached as written: again, for its end
            continue
        forms[lo, hi] = cut
        bare = _private_bare(whole, lo, hi, names, links)
        text = whole[slice(*bare)]
        # `[ ] Stop` has lost its period already: taking the mark off too would leave the bare word.
        # One word comes out of marks that a space sets off from it only with its closing
        # punctuation (`[ ] Stop.`) or from between two marks (`" Stop "`).
        if (" " in text or " " not in form or text[-1] in _PRIVATE_CLOSERS
                or (form[0] in _PRIVATE_MARKS and form[-1] in _PRIVATE_MARKS)):
            todo.append((*bare, cut))
        # Every sentence ends in punctuation of its own; what follows the last ends where the text does.
        closed, rest = _private_sentences(form, names, _private_targets(links, lo, hi))
        todo += [(lo + start, lo + end, False) for start, end in closed]
        todo += [(lo + start, lo + end, cut) for start, end in rest]
        if len(form.split()) >= 2:
            shorter = len(form.rstrip(_PRIVATE_CLOSERS).rstrip())
            todo.append((lo, lo + shorter, cut or shorter != len(form)))
    return {whole[lo:hi] for lo, hi in forms}


def _private_finder(form: str, names: list[str]):
    """The test for one text in a squashed packet text: plain containment, case kept and with no
    rule about what stands next to it. Where the text holds an arm name or the variant id, the
    packet may show that name as `<arm>`, so either reading counts. The masker replaces a name in
    any letter case, so the name alone is read in any case here too."""
    held = sorted((n for n in set(names) if n and n.lower() in form.lower()), key=lambda n: (-len(n), n))
    if not held:
        return lambda text: form in text
    parts = re.split("(" + "|".join(map(re.escape, held)) + ")", form, flags=re.IGNORECASE)
    either = re.compile("".join(f"(?:(?i:{re.escape(part)})|<arm>)" if i % 2 else re.escape(part)
                                for i, part in enumerate(parts)))
    return lambda text: either.search(text) is not None


def _private_instructions(vdir: Path, vid: str, variant: dict, names: list[str]) -> list[dict]:
    """Each line that only one of an entry's files/ and baseline/ copies holds: where it is stored
    and the tests that find it in a text."""
    found: list[dict] = []
    for entry in variant["entries"]:
        copies: dict[str, dict[str, int]] = {}
        tags: dict[str, set[str]] = {}
        for copy in ("files", "baseline"):
            path = vdir / vid / copy / entry["target"]
            try:
                text = path.read_bytes().decode("utf-8", errors="replace")
            except OSError as exc:
                raise FactoryError(f"variant {vid}: cannot read {path}: {exc.strerror or exc}")
            first: dict[str, int] = {}
            for number, line in enumerate(text.splitlines(), 1):
                if _LETTER_OR_DIGIT_RE.search(line):
                    first.setdefault(line.strip(), number)
            copies[copy] = first
            tags[copy] = _private_tag_names(text)
        for copy, other in (("files", "baseline"), ("baseline", "files")):
            for line, number in copies[copy].items():
                if line not in copies[other]:
                    found.append({"target": entry["target"], "line": number, "copy": copy,
                                  "finders": [_private_finder(f, names)
                                              for f in sorted(_private_forms(line, tags[copy]))]})
    return found


def _packet_fields(packet: dict, mapping: dict[str, str]):
    """Each string value of the packet with the name a finding gives it: `prompt`, `rubric`,
    `arm <name> diff`, `arm <name> probe stdout`. The name is the arm's own, not its label."""
    def walk(label: str, value):
        if isinstance(value, str):
            yield label, value
        elif isinstance(value, dict):
            for key, item in value.items():
                yield from walk(f"{label} {str(key).replace('_', ' ')}", item)
        elif isinstance(value, list):
            for item in value:
                yield from walk(label, item)
    for key, value in packet.items():
        if key != "arms":
            yield from walk(key.replace("_", " "), value)
    for arm in packet["arms"]:
        for key, value in arm.items():
            yield from walk(f"arm {mapping[arm['label']]} {key.replace('_', ' ')}", value)


def _visible_instructions(private: list[dict], packet: dict, mapping: dict[str, str],
                          json_text: str, md_text: str) -> list[str]:
    """One finding per private line that the finished packet shows: where the line is stored and
    which field shows it, or which file when only that file's own layout does. Never the text."""
    fields = [(label, _squash(text)) for label, text in _packet_fields(packet, mapping)]
    files = [("judge-packet.json", _squash(json_text)), ("judge-packet.md", _squash(md_text))]
    findings: list[str] = []
    for item in private:
        def shows(text: str) -> bool:
            return any(find(text) for find in item["finders"])
        where = ([label for label, text in fields if shows(text)]
                 or [label for label, text in files if shows(text)])
        if where:
            findings.append(f"{item['target']} line {item['line']} ({item['copy']}): "
                            + ", ".join(dict.fromkeys(where)))
    return findings


# --------------------------------------------------------------------------
# bench variant: instruction-file variants replayed against their baseline
# --------------------------------------------------------------------------


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _check_variant_id(vid: str, flag: str) -> str:
    if not VARIANT_ID_RE.fullmatch(vid or "") or vid in VARIANT_RESERVED:
        raise FactoryError(f"{flag} {vid!r}: a variant id matches {VARIANT_ID_RE.pattern} and is not "
                           f"{' or '.join(VARIANT_RESERVED)}")
    return vid


def _check_hypothesis(text: str) -> str:
    if not text.strip():
        raise FactoryError("--hypothesis is empty")
    if len(text) > VARIANT_HYPOTHESIS_MAX:
        raise FactoryError(f"--hypothesis is {len(text)} characters; the limit is {VARIANT_HYPOTHESIS_MAX}")
    return text


def _normalize_target(raw: str) -> str:
    """A target is a path relative to its repository root that does not leave it."""
    text = (raw or "").replace("\\", "/")
    if not text or text.startswith("/") or os.path.isabs(raw) or re.match(r"^[A-Za-z]:", text):
        raise FactoryError(f"--target {raw!r}: must be a path relative to the repository root")
    parts = PurePosixPath(text).parts
    if ".." in parts:
        raise FactoryError(f"--target {raw!r}: leaves the repository root")
    if not parts:
        raise FactoryError(f"--target {raw!r}: names no file")
    return "/".join(parts)


def _inside_work_tree(path: Path) -> bool:
    """True when path, or the nearest ancestor of it that exists, is inside a git work tree. Symlinks
    are resolved before `..`, as the OS does, so `link/../x` is checked where it really lands."""
    probe = Path(path).resolve()
    while not probe.exists():
        if probe.parent == probe:
            return False
        probe = probe.parent
    if not probe.is_dir():
        probe = probe.parent
    proc = _git_run(probe, "rev-parse", "--is-inside-work-tree")
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def _variants_dir_for_write(raw: str) -> Path:
    """The canonical --variants path: checked and then written, so the two cannot differ."""
    vdir = Path(raw).resolve()
    if _inside_work_tree(vdir):
        raise FactoryError(f"--variants {raw}: resolves inside a git work tree; keep variants outside any "
                           "tracked tree so variant text cannot be committed by accident")
    if vdir.exists() and not vdir.is_dir():
        raise FactoryError(f"--variants {raw}: not a directory")
    return vdir


def _variant_schema_errors(data: dict) -> list[str]:
    schema = json.loads((SCHEMA_DIR / VARIANT_SCHEMA).read_text(encoding="utf-8"))
    errs = sorted(StrictValidator(schema).iter_errors(data), key=lambda e: list(map(str, e.absolute_path)))
    return [f"{json_path(e.absolute_path)}: {e.message}" for e in errs]


def load_variant(vdir: Path, vid: str) -> dict:
    """Load DIR/<id>/variant.json. Exits 3 on an unsupported version, 2 on IO/parse/schema error."""
    path = vdir / vid / "variant.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FactoryError(f"variant {vid!r}: cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise FactoryError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FactoryError(f"{path}: the top level must be an object")
    if "version" in data and data["version"] != 1:
        raise FactoryError(f"{path}: unsupported variant version {data['version']!r}", VERSION)
    errs = _variant_schema_errors(data)
    if errs:
        for e in errs:
            sys.stderr.write(f"{path}: error: {e}\n")
        raise FactoryError(f"{path} is not a valid variant")
    if data["id"] != vid:
        raise FactoryError(f"{path}: id {data['id']!r} does not match its directory {vid!r}")
    for entry in data["entries"]:
        if _normalize_target_quiet(entry["target"]) != entry["target"]:
            raise FactoryError(f"{path}: entry target {entry['target']!r} is not a normalized relative path")
    return data


def _normalize_target_quiet(raw: str) -> str | None:
    try:
        return _normalize_target(raw)
    except FactoryError:
        return None


def _variant_drift(vdir: Path, variant: dict) -> list[str]:
    """Each stored file whose bytes no longer have the sha256 recorded in variant.json."""
    out: list[str] = []
    for entry in variant["entries"]:
        for sub, field in (("files", "sha256"), ("baseline", "baseline_sha256")):
            fpath = vdir / variant["id"] / sub / entry["target"]
            try:
                actual = _sha256(fpath.read_bytes())
            except OSError:
                out.append(f"{sub}/{entry['target']} is missing")
                continue
            if actual != entry[field]:
                out.append(f"{sub}/{entry['target']} has sha256 {actual[:12]}, variant.json records {entry[field][:12]}")
    return out


def _baseline_digest(entries: list[dict]) -> str:
    """One sha256 over the (target, baseline_sha256) pairs, so packages can be compared on it."""
    pairs = sorted([e["target"], e["baseline_sha256"]] for e in entries)
    return _sha256(json.dumps(pairs, separators=(",", ":")).encode("utf-8"))


def _write_variant(vdir: Path, variant: dict, blobs: dict[str, tuple[bytes, bytes]]) -> Path:
    """Write DIR/<id>/ through a temporary directory renamed into place, so a failure leaves no
    partial variant behind."""
    errs = _variant_schema_errors(variant)
    if errs:  # pragma: no cover - guarded by the callers' own checks
        raise FactoryError(f"refusing to write a variant that does not fit {VARIANT_SCHEMA}: {errs[0]}")
    final = vdir / variant["id"]
    try:
        vdir.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f".{variant['id']}.", dir=vdir))
    except OSError as exc:
        raise FactoryError(f"cannot create {vdir}: {exc.strerror}") from exc
    try:
        for target, (new, base) in blobs.items():
            for sub, raw in (("files", new), ("baseline", base)):
                dest = tmp / sub / target
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
        (tmp / "variant.json").write_text(json.dumps(variant, indent=2) + "\n", encoding="utf-8")
        if final.exists():
            raise FactoryError(f"variant {variant['id']!r} already exists in {vdir}")
        os.rename(tmp, final)
    except OSError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise FactoryError(f"cannot write variant {variant['id']!r} in {vdir}: {exc.strerror}") from exc
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return final


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cmd_bench_variant_propose(args) -> int:
    vid = _check_variant_id(args.id, "--id")
    hypothesis = _check_hypothesis(args.hypothesis)
    vdir = _variants_dir_for_write(args.variants)
    if (vdir / vid).exists():
        raise FactoryError(f"--id {vid}: a variant with this id already exists in {vdir}")
    target = _normalize_target(args.target)
    root = Path(args.root) if args.root else Path.cwd()
    if not root.is_dir():
        raise FactoryError(f"--root {root}: not a directory")
    root_resolved = root.resolve()
    tpath = (root_resolved / target).resolve()
    if tpath == root_resolved or root_resolved not in tpath.parents:
        raise FactoryError(f"--target {args.target}: resolves outside {root}")
    if not tpath.is_file():
        raise FactoryError(f"--target {args.target}: no such file under {root}")
    try:
        baseline = tpath.read_bytes()  # read once, never opened for writing
    except OSError as exc:
        raise FactoryError(f"--target {args.target}: cannot read: {exc.strerror}") from exc
    fpath = Path(args.file)
    if not fpath.is_file():
        raise FactoryError(f"--file {fpath}: no such file")
    try:
        new = fpath.read_bytes()
    except OSError as exc:
        raise FactoryError(f"--file {fpath}: cannot read: {exc.strerror}") from exc
    if len(new) > VARIANT_FILE_MAX:
        raise FactoryError(f"--file {fpath}: {len(new)} bytes; the limit is {VARIANT_FILE_MAX}")
    if new == baseline:
        raise FactoryError(f"--file {fpath}: identical to the baseline {args.target}")
    variant = {
        "version": 1, "id": vid, "subject": args.subject,
        "entries": [{"target": target, "sha256": _sha256(new), "baseline_sha256": _sha256(baseline)}],
        "hypothesis": hypothesis, "parents": [], "created": _now_iso(),
    }
    final = _write_variant(vdir, variant, {target: (new, baseline)})
    if args.json:
        sys.stdout.write(json.dumps({**variant, "path": str(final)}) + "\n")
    else:
        sys.stdout.write(f"proposed variant {vid} ({args.subject}) for {target} -> {final} "
                         f"(baseline {variant['entries'][0]['baseline_sha256'][:12]})\n")
    return OK


def cmd_bench_validate(args) -> int:
    mpath = Path(args.manifest)
    data, digest = load_bench_manifest(mpath)
    root = Path(args.root) if args.root else None
    errors: list[str] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    for raw in data["tasks"]:
        tid = raw["id"]
        if tid in seen_ids:
            errors.append(f"[duplicate-task] task id {tid!r} appears more than once")
        seen_ids.add(tid)
        task = bench_task(data, tid)
        rubric = task.get("rubric") or []
        if not rubric:
            warnings.append(f"[no-rubric] task {tid!r} has no rubric criteria")
        else:
            rdupes = _dupes([r["id"] for r in rubric])
            if rdupes:
                errors.append(f"[duplicate-rubric] task {tid!r} repeats rubric id(s): {', '.join(rdupes)}")
        if len(task["parent_sha"]) < 40:
            warnings.append(f"[short-sha] task {tid!r} parent_sha {task['parent_sha']!r} is shorter than 40 hex chars")
        if "timeout_seconds" not in (task.get("limits") or {}):
            warnings.append(f"[no-timeout] task {tid!r} has no limits.timeout_seconds")
        try:
            prompt_text = bench_prompt(mpath, task)
        except FactoryError as exc:
            errors.append(f"[prompt-file] {exc}")
            prompt_text = ""
        if prompt_text:
            tsha = task.get("target_sha")
            if tsha and (tsha in prompt_text or tsha[:7] in prompt_text):
                errors.append(f"[bench-leak] task {tid!r} prompt contains target_sha ({tsha[:7]})")
            for pat in task.get("forbidden_patterns") or []:
                if pat in prompt_text:
                    errors.append(f"[bench-leak] task {tid!r} prompt contains forbidden pattern {pat!r}")
        if root is not None:
            rpath = bench_repo_path(task, root, {})
            if not rpath.is_dir():
                errors.append(f"[repo-missing] task {tid!r}: repo {rpath} does not exist")
            elif _git_verify_commit(rpath, task["parent_sha"]) is None:
                errors.append(f"[sha-missing] task {tid!r}: parent_sha {task['parent_sha']} not found in {rpath}")
    failed = bool(errors) or (args.strict and bool(warnings))
    if args.json:
        sys.stdout.write(json.dumps({
            "manifest": str(mpath), "sha256": digest, "project": data["project"],
            "suite": data["suite"], "tasks": len(data["tasks"]),
            "errors": errors, "warnings": warnings,
        }) + "\n")
        return FINDINGS if failed else OK
    for w in warnings:
        sys.stderr.write(f"{mpath}: warning: {w}\n")
    for e in errors:
        sys.stderr.write(f"{mpath}: error: {e}\n")
    if failed:
        sys.stdout.write(f"bench validate: {len(errors)} error(s), {len(warnings)} warning(s)\n")
        return FINDINGS
    sys.stdout.write(f"bench validate: ok ({data['project']}/{data['suite']}, {len(data['tasks'])} tasks, {digest[:12]})\n")
    return OK


def cmd_bench_prepare(args) -> int:
    mpath = Path(args.manifest)
    data, digest = load_bench_manifest(mpath)
    task = bench_task(data, args.task)
    overrides = unique_map(args.repo, "--repo", lambda v, _w: v)
    root = Path(args.root) if args.root else None
    repo = bench_repo_path(task, root, overrides)
    resolved_sha = _git_verify_commit(repo, task["parent_sha"])
    if not resolved_sha:
        raise FactoryError(f"cannot resolve parent_sha {task['parent_sha']!r} in repo {repo}")
    out = Path(args.out)
    if out.exists():
        if not out.is_dir() or any(out.iterdir()):
            raise FactoryError(f"--out {out}: already exists and is not empty")
    else:
        out.mkdir(parents=True, exist_ok=True)
    archive = _git_run(repo, "archive", "--format=tar", resolved_sha, binary=True)
    if archive.returncode != 0:
        raise FactoryError(f"git archive failed in {repo}: {archive.stderr.decode('utf-8', 'replace').strip()}")
    _safe_extract_tar(archive.stdout, out)
    for git_args in (
        ("init", "-q"),
        ("config", "user.name", "bench"),
        ("config", "user.email", "bench@local"),
        ("config", "commit.gpgsign", "false"),
        ("add", "-A"),
        ("commit", "-q", "--no-verify", "--allow-empty", "-m", BENCH_BASE_MSG),
    ):
        proc = _git_run(out, *git_args)
        if proc.returncode != 0:
            raise FactoryError(f"git {' '.join(git_args)} failed in {out}: {proc.stderr.strip()}")
    base_commit = _git_run(out, "rev-parse", "HEAD").stdout.strip()
    prompt_text = bench_prompt(mpath, task)
    audit = _bench_audit_checkout(out, task=task, prompt_text=prompt_text)
    payload = {
        "project": data["project"], "suite": data["suite"], "task": task["id"],
        "manifest_sha256": digest, "parent_sha": resolved_sha, "base_commit": base_commit,
        "workdir": str(out), "clean": audit["clean"], "findings": audit["findings"],
    }
    if args.json:
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        sys.stdout.write(f"prepared {task['id']} at {out} (parent {resolved_sha[:12]}, base {base_commit[:12]})\n")
        for f in audit["findings"]:
            sys.stderr.write(f"bench audit: finding: {f}\n")
    return OK if audit["clean"] else FINDINGS


def cmd_bench_audit(args) -> int:
    workdir = Path(args.workdir)
    task = None
    prompt_text = None
    if bool(args.manifest) != bool(args.task):
        raise FactoryError("--manifest and --task must be given together")
    if args.manifest:
        mpath = Path(args.manifest)
        data, _digest = load_bench_manifest(mpath)
        task = bench_task(data, args.task)
        prompt_text = bench_prompt(mpath, task)
    res = _bench_audit_checkout(workdir, task=task, prompt_text=prompt_text)
    if args.out_diff:
        try:
            Path(args.out_diff).write_text(res["diff"], encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.out_diff}: {exc.strerror}") from exc
    out_obj = {k: v for k, v in res.items() if k != "diff"}
    if args.json:
        sys.stdout.write(json.dumps(out_obj) + "\n")
    else:
        status = "clean" if res["clean"] else f"{len(res['findings'])} finding(s)"
        sys.stdout.write(f"bench audit: {status} ({len(res['changed_files'])} files, {res['diff_bytes']} diff bytes)\n")
        for f in res["findings"]:
            sys.stdout.write(f"  finding: {f}\n")
    return OK if res["clean"] else FINDINGS


def cmd_bench_probe(args) -> int:
    mpath = Path(args.manifest)
    data, _digest = load_bench_manifest(mpath)
    task = bench_task(data, args.task)
    workdir = Path(args.workdir)
    if not workdir.is_dir():
        raise FactoryError(f"--workdir {workdir}: not a directory")
    probe_cmd = task["probe_cmd"]
    timeout = args.timeout or (task.get("limits") or {}).get("probe_timeout_seconds") or DEFAULT_PROBE_TIMEOUT
    runs = []
    for _ in range(args.repeat):
        start = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                probe_cmd,
                shell=isinstance(probe_cmd, str),
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            returncode = proc.returncode
            stdout, stderr = proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            returncode = -1
            stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        except OSError as exc:
            raise FactoryError(f"cannot run probe_cmd for {task['id']}: {exc.strerror}") from exc
        runs.append({
            "passed": (returncode == 0) and not timed_out, "returncode": returncode, "timed_out": timed_out,
            "duration_seconds": time.monotonic() - start, "stdout": stdout, "stderr": stderr,
        })
    # Output, return code and timeout come from the first failing run, else the last run.
    shown = next((r for r in runs if not r["passed"]), runs[-1])
    passed = all(r["passed"] for r in runs)
    flaky = len({r["passed"] for r in runs}) > 1
    duration = round(sum(r["duration_seconds"] for r in runs), 3)
    returncode, timed_out = shown["returncode"], shown["timed_out"]
    result = {
        "project": data["project"], "suite": data["suite"], "task": task["id"],
        "passed": passed, "returncode": returncode, "timed_out": timed_out,
        "duration_seconds": duration, "stdout": shown["stdout"], "stderr": shown["stderr"],
        "runs": len(runs), "flaky": flaky,
    }
    if args.out:
        try:
            Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.out}: {exc.strerror}") from exc
    if args.json:
        sys.stdout.write(json.dumps(result) + "\n")
    else:
        if flaky:
            verdict = f"flaky ({sum(r['passed'] for r in runs)} of {len(runs)} runs passed)"
        else:
            verdict = "pass" if passed else ("timeout" if timed_out else f"fail (exit {returncode})")
        if len(runs) > 1 and not flaky:
            verdict += f" on all {len(runs)} runs"
        sys.stdout.write(f"bench probe {task['id']}: {verdict} ({duration:.2f}s)\n")
    return OK if passed else FINDINGS


def _read_probe_file(arm: str, pfile: Path) -> dict:
    try:
        raw = json.loads(pfile.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FactoryError(f"--probe-file {arm}: cannot read JSON {pfile}: {exc}") from exc
    if not isinstance(raw, dict):
        raise FactoryError(f"--probe-file {arm}: {pfile} is not a JSON object")
    return raw


def _package_variant_context(args, mpath: Path, data: dict, task: dict, arm_dirs: dict[str, Path],
                             probe_files: dict[str, Path]) -> dict | None:
    """Check the variant-mode arguments of `bench package` and return what the packet and key need:
    the probe data, the masking function, the variant's private lines for the check on the finished
    packet, and the key's `variant` object. None outside variant mode."""
    if not args.variants:
        for flag, value in (("--model", args.model), ("--variant", args.variant)):
            if value:
                raise FactoryError(f"{flag} is only used with --variants")
        return None
    if not args.model:
        raise FactoryError("--variants needs --model, the model every arm declares it ran")
    names = list(arm_dirs)
    if len(names) != 2:
        raise FactoryError(f"variant mode takes exactly two --arm values, got {len(names)}: one is baseline")
    if "baseline" not in names:
        raise FactoryError(f"variant mode needs an arm named baseline (got {', '.join(names)})")
    other = names[0] if names[1] == "baseline" else names[1]
    if other == "control":
        if not args.variant:
            raise FactoryError("a baseline/control pair needs --variant ID, the variant whose baseline files the control ran")
        vid = _check_variant_id(args.variant, "--variant")
    else:
        vid = _check_variant_id(other, "--arm")
        if args.variant and args.variant != vid:
            raise FactoryError(f"--variant {args.variant} does not match the variant arm {vid}")
    task_text = [bench_prompt(mpath, task), *(str(item.get(k, "")) for item in task.get("rubric") or []
                                              if isinstance(item, dict) for k in ("id", "description"))]
    if any(_masks_any([_name_sub(vid)], text) for text in task_text):
        raise FactoryError(f"variant id {vid!r} appears as a word in the task prompt or rubric, which the packet "
                           "shows unmasked; propose the variant again under a more distinctive id")
    vdir = Path(args.variants)
    dir_subs = _dir_subs(vdir, arm_dirs)
    shown = {"project": data["project"], "suite": data["suite"], "task id": task["id"], "role": task.get("role"),
             "prompt": task_text[0], "rubric": task.get("rubric") or []}
    for field, value in shown.items():
        if any(_masks_any(dir_subs, text) for text in _strings(value)):
            raise FactoryError(f"the task's {field} names the --variants directory or an arm's workdir, and the "
                               "packet shows unmasked every manifest field it carries; take the path out of the "
                               "manifest, or keep the variants and the arms' workdirs somewhere the task does not name")
    variant = load_variant(vdir, vid)
    drift = _variant_drift(vdir, variant)
    if drift:
        raise FactoryError(f"variant {vid}: stored files changed since it was written: {'; '.join(drift)}")
    missing = [n for n in names if n not in probe_files]
    if missing:
        raise FactoryError(f"variant mode needs a --probe-file for each arm; missing: {', '.join(missing)}")
    probes: dict[str, dict] = {}
    for name in names:
        raw = _read_probe_file(name, probe_files[name])
        runs, flaky = raw.get("runs"), raw.get("flaky")
        if not isinstance(runs, int) or isinstance(runs, bool) or runs < 1 or not isinstance(flaky, bool):
            raise FactoryError(f"--probe-file {name}: {probe_files[name]} has no runs or flaky field; "
                               "write it with this version's `bench probe`")
        for field, kinds in (("returncode", (int,)), ("duration_seconds", (int, float))):
            value = raw.get(field)
            if value is not None and (isinstance(value, bool) or not isinstance(value, kinds)):
                raise FactoryError(f"--probe-file {name}: {probe_files[name]} has a {field} that is not a number, "
                                   "and the packet shows that field unmasked; write the file with `bench probe`")
        for field, want in (("project", data["project"]), ("suite", data["suite"]), ("task", task["id"])):
            if raw.get(field) != want:
                raise FactoryError(f"--probe-file {name}: {probe_files[name]} was written for {field} "
                                   f"{raw.get(field)!r}, not {want!r}")
        probes[name] = raw
    if other == "control":
        entries = [{"target": e["target"], "baseline_sha256": e["baseline_sha256"]} for e in variant["entries"]]
    else:
        entries = [dict(e) for e in variant["entries"]]
    return {
        "probes": probes,
        "id": vid,
        "mask": _variant_masker(vdir, vid, variant, arm_dirs, [*names, vid]),
        "private": _private_instructions(vdir, vid, variant, [*names, vid]),
        "key": {"id": other, "model": args.model, "entries": entries,
                "baseline_sha256": _baseline_digest(variant["entries"])},
    }


def cmd_bench_package(args) -> int:
    mpath = Path(args.manifest)
    data, manifest_sha = load_bench_manifest(mpath)
    task = bench_task(data, args.task)
    arm_dirs = unique_map(args.arm, "--arm", lambda v, _w: Path(v))
    if len(arm_dirs) < 2:
        raise FactoryError("bench package requires at least two --arm NAME=DIR arguments")
    probe_files = unique_map(args.probe_file, "--probe-file", lambda v, _w: Path(v))
    unknown_probes = [k for k in probe_files if k not in arm_dirs]
    if unknown_probes:
        raise FactoryError(f"--probe-file: {', '.join(unknown_probes)} not in --arm names ({', '.join(arm_dirs)})")
    vctx = _package_variant_context(args, mpath, data, task, arm_dirs, probe_files)
    out = Path(args.out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise FactoryError(f"--out {out}: already exists and is not empty")
    arm_names = list(arm_dirs.keys())
    rng = random.Random(args.seed) if args.seed is not None else random.SystemRandom()
    rng.shuffle(arm_names)
    labels = [f"arm_{chr(ord('a') + i)}" if i < 26 else f"arm_{i + 1}" for i in range(len(arm_names))]
    mapping = dict(zip(labels, arm_names))
    prompt_text = bench_prompt(mpath, task)
    rubric = task.get("rubric") or []
    packet_arms = []
    for label, real_name in mapping.items():
        wdir = arm_dirs[real_name]
        if not wdir.is_dir():
            raise FactoryError(f"--arm {real_name}: {wdir} is not a directory")
        diff_text, changed_files = _bench_workdir_diff(wdir)
        if vctx:
            scrub = vctx["mask"]
            changed_files = [scrub(f) for f in changed_files]
        else:
            def scrub(text: str) -> str:
                return _scrub_text(text, real_name, wdir)
        scrubbed_diff = scrub(diff_text)
        probe_data = None
        if real_name in probe_files:
            raw_probe = vctx["probes"][real_name] if vctx else _read_probe_file(real_name, probe_files[real_name])
            probe_data = {
                "passed": bool(raw_probe.get("passed")),
                "returncode": raw_probe.get("returncode"),
                "timed_out": bool(raw_probe.get("timed_out", False)),
                "duration_seconds": raw_probe.get("duration_seconds"),
                "stdout": scrub(str(raw_probe.get("stdout", ""))),
                "stderr": scrub(str(raw_probe.get("stderr", ""))),
            }
            if vctx:
                probe_data["runs"] = raw_probe["runs"]
                probe_data["flaky"] = raw_probe["flaky"]
        packet_arms.append({
            "label": label,
            "changed_files": changed_files,
            "diff_bytes": len(scrubbed_diff.encode("utf-8")),
            "diff": scrubbed_diff,
            "probe": probe_data,
        })
    packet = {
        "version": 1,
        "project": data["project"],
        "suite": data["suite"],
        "task_id": task["id"],
        "role": task["role"],
        "prompt": prompt_text,
        "rubric": rubric,
        "arms": packet_arms,
    }
    packet_json_bytes = (json.dumps(packet, indent=2) + "\n").encode("utf-8")
    package_sha = hashlib.sha256(packet_json_bytes).hexdigest()
    # Render blinded markdown packet for cross-lab judge
    md_lines = [
        f"# Blinded Benchmark Evaluation: {task['id']}",
        "",
        f"- **Project:** `{data['project']}`",
        f"- **Suite:** `{data['suite']}`",
        f"- **Role:** `{task['role']}`",
        f"- **Package SHA-256:** `{package_sha[:12]}`",
        "",
        "## Task Prompt",
        "",
        prompt_text,
        "",
    ]
    if rubric:
        md_lines += ["## Rubric", ""]
        for item in rubric:
            w = item.get("weight", 1)
            md_lines.append(f"- **`{item['id']}`** (weight {w}): {item['description']}")
        md_lines.append("")
    for arm in packet_arms:
        md_lines += [f"## {arm['label']}", ""]
        md_lines.append(f"- **Changed files ({len(arm['changed_files'])}):** "
                        + (", ".join(f"`{f}`" for f in arm["changed_files"]) or "none"))
        if arm["probe"] is not None:
            p = arm["probe"]
            st = "PASS" if p["passed"] else ("TIMEOUT" if p["timed_out"] else f"FAIL (exit {p['returncode']})")
            if p.get("flaky"):
                st = "FLAKY"
            runs_note = f", {p['runs']} runs" if p.get("runs", 1) > 1 else ""
            md_lines.append(f"- **Probe:** {st} ({p['duration_seconds']}s{runs_note})")
        md_lines += ["", "### Diff", "", "```diff", arm["diff"].rstrip("\n"), "```", ""]
        if arm["probe"] is not None and (arm["probe"]["stdout"] or arm["probe"]["stderr"]):
            md_lines += ["### Probe Output", "", "```text"]
            if arm["probe"]["stdout"]:
                md_lines.append(arm["probe"]["stdout"].rstrip("\n"))
            if arm["probe"]["stderr"]:
                md_lines.append("--- stderr ---")
                md_lines.append(arm["probe"]["stderr"].rstrip("\n"))
            md_lines += ["```", ""]
    arm_choices = " | ".join(f'"{l}"' for l in labels) + ' | "tie"'
    md_lines += [
        "## Required Verdict JSON",
        "",
        "Reply with a JSON object matching:",
        "```json",
        "{",
        f'  "winner": {arm_choices},',
        '  "judge_model": "<your-model-id>",',
        '  "scores": { ' + ", ".join(f'"{l}": {{}}' for l in labels) + " },",
        '  "rationale": "<concise justification>"',
        "}",
        "```",
        "",
    ]
    if vctx:
        seen = _visible_instructions(vctx["private"], packet, mapping, packet_json_bytes.decode("utf-8"),
                                     "\n".join(md_lines))
        if seen:
            sys.stderr.write(f"bench package: [instruction-visible] {len(seen)} instruction "
                             f"line{'' if len(seen) == 1 else 's'} of variant {vctx['id']} can be read in the "
                             "packet; nothing written\n" + "".join(f"  {line}\n" for line in seen))
            return FINDINGS
    out.mkdir(parents=True, exist_ok=True)
    packet_json_path = out / "judge-packet.json"
    packet_md_path = out / "judge-packet.md"
    key_path = out / "blinding-key.json"
    packet_json_path.write_bytes(packet_json_bytes)
    packet_md_path.write_text("\n".join(md_lines), encoding="utf-8")
    key_obj = {
        "version": 1,
        "project": data["project"],
        "suite": data["suite"],
        "task_id": task["id"],
        "manifest_sha256": manifest_sha,
        "package_sha256": package_sha,
        "seed": args.seed,
        "mapping": mapping,
    }
    if vctx:
        key_obj["variant"] = vctx["key"]
    key_path.write_text(json.dumps(key_obj, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    summary = {
        "package_dir": str(out), "package_sha256": package_sha, "manifest_sha256": manifest_sha,
        "arms": len(labels), "packet_md": str(packet_md_path), "packet_json": str(packet_json_path),
        "blinding_key": str(key_path),
    }
    if args.json:
        sys.stdout.write(json.dumps(summary) + "\n")
    else:
        sys.stdout.write(f"packaged {task['id']} ({len(labels)} blinded arms) -> {out} ({package_sha[:12]})\n")
    return OK


def cmd_bench_score(args) -> int:
    pkg = Path(args.package)
    key_path = pkg / "blinding-key.json"
    pkt_path = pkg / "judge-packet.json"
    if not key_path.is_file() or not pkt_path.is_file():
        raise FactoryError(f"--package {pkg}: missing blinding-key.json or judge-packet.json")
    try:
        key_bytes = key_path.read_bytes()
        key = json.loads(key_bytes.decode("utf-8"))
        pkt_bytes = pkt_path.read_bytes()
        pkt = json.loads(pkt_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise FactoryError(f"--package {pkg}: cannot read package files: {exc}") from exc
    actual_sha = hashlib.sha256(pkt_bytes).hexdigest()
    if actual_sha != key.get("package_sha256"):
        raise FactoryError(f"--package {pkg}: judge-packet.json sha256 mismatch (expected {key.get('package_sha256')}, got {actual_sha})")
    verdict_data = read_yaml(Path(args.verdict))
    if not isinstance(verdict_data, dict):
        raise FactoryError(f"--verdict {args.verdict}: expected a JSON or YAML object")
    mapping: dict[str, str] = key.get("mapping") or {}
    winner_blinded = verdict_data.get("winner")
    if winner_blinded != "tie" and winner_blinded not in mapping:
        allowed = ", ".join([*mapping.keys(), "tie"])
        raise FactoryError(f"--verdict {args.verdict}: winner {winner_blinded!r} must be one of {allowed}")
    winner_real = "tie" if winner_blinded == "tie" else mapping[winner_blinded]
    raw_scores = verdict_data.get("scores")
    unblinded_scores: dict[str, dict[str, float]] = {}
    weighted_totals: dict[str, float] = {}
    rubric_weights = {item["id"]: float(item.get("weight", 1.0)) for item in pkt.get("rubric") or []}
    if isinstance(raw_scores, dict):
        for label, crit_map in raw_scores.items():
            if label not in mapping:
                raise FactoryError(f"--verdict {args.verdict}: unknown arm {label!r} in scores")
            real = mapping[label]
            if not isinstance(crit_map, dict):
                raise FactoryError(f"--verdict {args.verdict}: scores[{label!r}] must be a mapping")
            cleaned: dict[str, float] = {}
            total = 0.0
            for cid, val in crit_map.items():
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    raise FactoryError(f"--verdict {args.verdict}: score for {label}.{cid} must be a number")
                cleaned[cid] = float(val)
                total += float(val) * rubric_weights.get(cid, 1.0)
            unblinded_scores[real] = cleaned
            weighted_totals[real] = round(total, 4)
    judge_model = verdict_data.get("judge_model")
    warnings: list[str] = []
    key_variant = key.get("variant")
    judge_lab_checked = None
    if key_variant is not None:
        if not isinstance(key_variant, dict) or not isinstance(key_variant.get("model"), str):
            raise FactoryError(f"--package {pkg}: blinding-key.json has a malformed variant object")
        model = key_variant["model"]
        mlab = _model_lab(model)
        jlab = _model_lab(judge_model) if isinstance(judge_model, str) and judge_model else "other"
        if jlab == mlab and jlab != "other":
            sys.stderr.write(f"bench score: [judge-same-lab] judge_model {judge_model!r} is from lab {jlab!r}, "
                             f"the lab of the declared model {model!r}; no score written\n")
            return FINDINGS
        judge_lab_checked = jlab != "other" and mlab != "other"
        if not judge_lab_checked:
            warnings.append(f"judge lab unchecked: judge_model {judge_model!r} (lab {jlab!r}) and model {model!r} "
                            f"(lab {mlab!r}); `variant record --verdict pass` refuses this score")
    elif isinstance(judge_model, str) and judge_model:
        jlab = _model_lab(judge_model)
        if jlab != "other":
            for real in mapping.values():
                if _model_lab(real) == jlab:
                    warnings.append(f"cross-lab warning: judge_model {judge_model!r} shares lab {jlab!r} with arm {real!r}")
    result = {
        "project": key["project"], "suite": key["suite"], "task_id": key["task_id"],
        "package_sha256": actual_sha, "manifest_sha256": key.get("manifest_sha256"),
        "winner": winner_real, "winner_blinded": winner_blinded,
        "judge_model": judge_model, "scores": unblinded_scores,
        "weighted_totals": weighted_totals, "rationale": verdict_data.get("rationale"),
        "warnings": warnings,
    }
    if key_variant is not None:
        result["variant"] = key_variant.get("id")
        result["model"] = key_variant["model"]
        result["judge_lab_checked"] = judge_lab_checked
        result["blinding_key_sha256"] = _sha256(key_bytes)
        try:
            (pkg / "score.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {pkg / 'score.json'}: {exc.strerror}") from exc
    if args.out:
        try:
            Path(args.out).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            raise FactoryError(f"cannot write {args.out}: {exc.strerror}") from exc
    warn(warnings)
    if args.json:
        sys.stdout.write(json.dumps(result) + "\n")
    else:
        sys.stdout.write(f"bench score {key['task_id']}: winner={winner_real} (blinded {winner_blinded})\n")
        for real, tot in sorted(weighted_totals.items()):
            sys.stdout.write(f"  {real}: {tot}\n")
    return OK


def cmd_bench_record(args) -> int:
    if args.manifest and args.manifest_sha256:
        raise FactoryError("pass --manifest or --manifest-sha256, not both")
    manifest_sha = args.manifest_sha256
    if args.manifest:
        _mdata, manifest_sha = load_bench_manifest(Path(args.manifest))
    if manifest_sha and not SHA256_RE.fullmatch(manifest_sha):
        raise FactoryError(f"--manifest-sha256: expected 64 lowercase hex chars, got {manifest_sha!r}")
    if args.package_sha256 and not SHA256_RE.fullmatch(args.package_sha256):
        raise FactoryError(f"--package-sha256: expected 64 lowercase hex chars, got {args.package_sha256!r}")
    tasks_total = args.tasks if args.tasks is not None else (args.wins + args.losses + args.ties)
    if tasks_total < 1:
        raise FactoryError("wins + losses + ties must be at least 1 (or pass --tasks N)")
    ev: dict = {
        "kind": "bench",
        "project": args.project,
        "suite": args.suite,
        "candidate": args.candidate,
        "incumbent": args.incumbent,
        "role": args.role,
        "verdict": args.verdict,
        "wins": args.wins,
        "losses": args.losses,
        "ties": args.ties,
        "tasks": tasks_total,
    }
    if args.probe_pass_candidate is not None:
        ev["probe_pass_candidate"] = args.probe_pass_candidate
    if args.probe_pass_incumbent is not None:
        ev["probe_pass_incumbent"] = args.probe_pass_incumbent
    if args.judge_model:
        ev["judge_model"] = args.judge_model
    if manifest_sha:
        ev["manifest_sha256"] = manifest_sha
    if args.package_sha256:
        ev["package_sha256"] = args.package_sha256
    version = plugin_version()
    if version:
        ev["factory_version"] = version
    if args.note:
        ev["note"] = args.note
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    with ramp:
        events = ramp.events()
        check_event({"seq": len(events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **ev})
        written = ramp.append(ev)
    if args.json:
        sys.stdout.write(json.dumps(written) + "\n")
    else:
        sys.stdout.write(
            f"recorded bench seq {written['seq']}: {args.candidate} vs {args.incumbent} "
            f"({args.role}): {args.verdict} ({args.wins}-{args.losses}-{args.ties})\n"
        )
    return OK


def cmd_bench_status(args) -> int:
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():
        if args.json:
            sys.stdout.write(json.dumps({"records": [], "latest": []}) + "\n")
        else:
            sys.stdout.write("no bench records\n")
        return OK
    events = ramp.events()
    warn(ramp.read_warnings)
    recs = bench_events(events, project=args.project, candidate=args.candidate, role=args.role)
    latest_map: dict[tuple[str, str, str], dict] = {}
    for r in recs:
        latest_map[(r["project"], r["candidate"], r["role"])] = r
    latest = [latest_map[k] for k in sorted(latest_map)]
    if args.json:
        sys.stdout.write(json.dumps({"records": recs, "latest": latest}) + "\n")
        return OK
    if not latest:
        sys.stdout.write("no matching bench records\n")
        return OK
    lines = ["seq  project  suite  candidate  incumbent  role  verdict  W-L-T"]
    for r in latest:
        lines.append(
            f"{r['seq']}  {r['project']}  {r['suite']}  {r['candidate']}  {r['incumbent']}  "
            f"{r['role']}  {r['verdict']}  {r['wins']}-{r['losses']}-{r['ties']}"
        )
    sys.stdout.write("\n".join(lines) + "\n")
    return OK


def _read_variant_package(pkg: Path) -> dict:
    """Read a variant package for `variant record`. Exit 2 when it cannot be read; None score when
    score.json is missing (the caller refuses with exit 1)."""
    key_path, pkt_path, score_path = pkg / "blinding-key.json", pkg / "judge-packet.json", pkg / "score.json"
    if not key_path.is_file() or not pkt_path.is_file():
        raise FactoryError(f"--package {pkg}: missing blinding-key.json or judge-packet.json")
    try:
        key_bytes = key_path.read_bytes()
        key = json.loads(key_bytes.decode("utf-8"))
        pkt_bytes = pkt_path.read_bytes()
        pkt = json.loads(pkt_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise FactoryError(f"--package {pkg}: cannot read package files: {exc}") from exc
    if not isinstance(key, dict) or not isinstance(pkt, dict):
        raise FactoryError(f"--package {pkg}: package files are not JSON objects")
    if key.get("version") not in (1, None):
        raise FactoryError(f"--package {pkg}: unsupported blinding key version {key.get('version')!r}", VERSION)
    actual = _sha256(pkt_bytes)
    if actual != key.get("package_sha256"):
        raise FactoryError(f"--package {pkg}: judge-packet.json sha256 mismatch (expected {key.get('package_sha256')}, got {actual})")
    kv = key.get("variant")
    mapping = key.get("mapping")
    if (not isinstance(kv, dict) or not isinstance(mapping, dict) or not isinstance(kv.get("id"), str)
            or not isinstance(kv.get("entries"), list) or not isinstance(kv.get("baseline_sha256"), str)
            or not isinstance(kv.get("model"), str) or not isinstance(key.get("task_id"), str)):
        raise FactoryError(f"--package {pkg}: not a variant package (built without --variants)")
    if sorted(mapping.values()) != sorted(["baseline", kv["id"]]):
        raise FactoryError(f"--package {pkg}: blinding key arms {sorted(mapping.values())} do not match its variant {kv['id']!r}")
    probes: dict[str, dict] = {}
    for arm in pkt.get("arms") or []:
        if isinstance(arm, dict) and arm.get("label") in mapping and isinstance(arm.get("probe"), dict):
            probes[mapping[arm["label"]]] = arm["probe"]
    if set(probes) != set(mapping.values()) or not all(isinstance(pr.get("flaky"), bool) for pr in probes.values()):
        raise FactoryError(f"--package {pkg}: judge-packet.json lacks a probe with a flaky field for each arm")
    score = None
    if score_path.exists():
        try:
            score = json.loads(score_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise FactoryError(f"--package {pkg}: cannot read score.json: {exc}") from exc
        if not isinstance(score, dict) or score.get("package_sha256") != actual:
            raise FactoryError(f"--package {pkg}: score.json does not belong to this packet")
        if score.get("winner") not in ("tie", *mapping.values()):
            raise FactoryError(f"--package {pkg}: score.json winner {score.get('winner')!r} is not an arm of this package")
        wrong = [f for f, a, b in (
            ("blinding_key_sha256", score.get("blinding_key_sha256"), _sha256(key_bytes)),
            ("project", score.get("project"), key.get("project")),
            ("suite", score.get("suite"), key.get("suite")),
            ("task_id", score.get("task_id"), key.get("task_id")),
            ("manifest_sha256", score.get("manifest_sha256"), key.get("manifest_sha256")),
            ("variant", score.get("variant"), kv["id"]),
            ("model", score.get("model"), kv["model"]),
        ) if a != b]
        wb = score.get("winner_blinded")
        if not isinstance(wb, str) or (wb != "tie" and wb not in mapping):
            wrong.append("winner_blinded")
        elif score["winner"] != ("tie" if wb == "tie" else mapping[wb]):
            wrong.append("winner")
        if wrong:
            raise FactoryError(f"--package {pkg}: score.json does not belong to this package: {', '.join(wrong)} "
                               "differ from blinding-key.json; run `bench score` on it again")
    return {"path": pkg, "key": key, "variant": kv, "probes": probes, "score": score, "package_sha256": actual}


def _labs(judge_model, model: str) -> tuple[str, str]:
    jlab = _model_lab(judge_model) if isinstance(judge_model, str) and judge_model else "other"
    return jlab, _model_lab(model)


def cmd_bench_variant_record(args) -> int:
    vid = _check_variant_id(args.variant, "--variant")
    vdir = Path(args.variants)
    variant = load_variant(vdir, vid)
    pkgs = [_read_variant_package(Path(raw)) for raw in args.package]
    findings: list[str] = []
    drift = _variant_drift(vdir, variant)
    if drift:
        findings.append(f"[variant-changed] variant {vid}: {'; '.join(drift)}")
    want_baseline = _baseline_digest(variant["entries"])
    first = pkgs[0]["key"]
    seen: set[tuple[str, str]] = set()
    for pk in pkgs:
        key, kv, where = pk["key"], pk["variant"], pk["path"]
        if kv["id"] not in (vid, "control"):
            findings.append(f"[variant-mixed] {where}: key names variant {kv['id']!r}, not {vid!r} or control")
        for field, a, b in (("model", kv["model"], first["variant"]["model"]),
                            ("manifest hash", key.get("manifest_sha256"), first.get("manifest_sha256")),
                            ("suite", key.get("suite"), first.get("suite"))):
            if a != b:
                findings.append(f"[variant-mixed] {where}: {field} {a!r} differs from {pkgs[0]['path']}'s {b!r}")
        if key.get("project") != args.project:
            findings.append(f"[variant-mixed] {where}: project {key.get('project')!r} is not --project {args.project!r}")
        if kv["baseline_sha256"] != want_baseline:
            findings.append(f"[variant-mixed] {where}: baseline file hashes differ from variant {vid}'s")
        if kv["id"] == vid and kv["entries"] != variant["entries"]:
            findings.append(f"[variant-changed] {where}: key entries differ from {vid}/variant.json")
        if kv["id"] == "control" and kv["entries"] != [{"target": e["target"], "baseline_sha256": e["baseline_sha256"]}
                                                     for e in variant["entries"]]:
            findings.append(f"[variant-changed] {where}: control key entries differ from {vid}/variant.json's "
                            "baseline hashes")
        if pk["score"] is None:
            findings.append(f"[no-score] {where}: no score.json; run `bench score` on it first")
        else:
            pk["labs"] = _labs(pk["score"].get("judge_model"), kv["model"])
            if pk["labs"][0] == pk["labs"][1] != "other":
                findings.append(f"[judge-same-lab] {where}: judge_model {pk['score'].get('judge_model')!r} is from "
                                f"lab {pk['labs'][0]!r}, the lab of the model {kv['model']!r}")
        pair = (key["task_id"], "control" if kv["id"] == "control" else "variant")
        if pair in seen:
            findings.append(f"[duplicate-task] {where}: task {key['task_id']!r} already has a {pair[1]} pair")
        seen.add(pair)
    if findings:
        for f in findings:
            sys.stderr.write(f"bench variant record: {f}\n")
        sys.stdout.write(f"bench variant record: refused, {len(findings)} finding(s); nothing written\n")
        return FINDINGS
    flaky_tasks = sorted({pk["key"]["task_id"] for pk in pkgs if any(pr["flaky"] for pr in pk["probes"].values())})
    counts = dict.fromkeys(("tasks", "wins", "losses", "ties", "control_tasks", "control_wins", "control_losses",
                            "control_ties", "probe_pass_variant", "probe_pass_baseline"), 0)
    judge_models: set[str] = set()
    unchecked: list[str] = []
    for pk in pkgs:
        if pk["key"]["task_id"] in flaky_tasks:
            continue
        sc, other = pk["score"], pk["variant"]["id"]
        prefix = "control_" if other == "control" else ""
        counts[f"{prefix}tasks"] += 1
        # Count from the judge's blinded label: a variant may be named tie.
        if sc["winner_blinded"] == "tie":
            counts[f"{prefix}ties"] += 1
        elif pk["key"]["mapping"][sc["winner_blinded"]] == other:
            counts[f"{prefix}wins"] += 1
        else:
            counts[f"{prefix}losses"] += 1
        if other != "control":
            counts["probe_pass_variant"] += bool(pk["probes"][other].get("passed"))
            counts["probe_pass_baseline"] += bool(pk["probes"]["baseline"].get("passed"))
        if isinstance(sc.get("judge_model"), str) and sc["judge_model"]:
            judge_models.add(sc["judge_model"])
        # Both must hold: score stored the check as done, and the labs recomputed here are known.
        if sc.get("judge_lab_checked") is not True or "other" in pk["labs"]:
            unchecked.append(str(pk["path"]))
    if args.verdict == "pass":
        if counts["tasks"] == 0:
            findings.append(f"[no-comparison] no baseline/{vid} pair is counted"
                            + (f" after excluding {len(flaky_tasks)} flaky task(s)" if flaky_tasks else ""))
        if counts["control_tasks"] == 0:
            findings.append("[no-control] no baseline/control pair is counted"
                            + (f" after excluding {len(flaky_tasks)} flaky task(s)" if flaky_tasks else ""))
        for where in unchecked:
            findings.append(f"[judge-unchecked] {where}: the judge's lab was not checked against the model's")
    if findings:
        for f in findings:
            sys.stderr.write(f"bench variant record: {f}\n")
        sys.stdout.write(f"bench variant record: --verdict pass refused, {len(findings)} finding(s); nothing written\n")
        return FINDINGS
    ev: dict = {
        "kind": "bench-variant",
        "project": args.project,
        "suite": first["suite"],
        "subject": variant["subject"],
        "variant": vid,
        "parents": list(variant["parents"]),
        "model": first["variant"]["model"],
        "verdict": args.verdict,
        "tasks": counts["tasks"],
        "excluded": len(flaky_tasks),
        **{k: counts[k] for k in ("wins", "losses", "ties", "control_tasks", "control_wins", "control_losses",
                                  "control_ties", "probe_pass_variant", "probe_pass_baseline")},
        "judge_models": sorted(judge_models),
        "manifest_sha256": first["manifest_sha256"],
        "entries": [dict(e) for e in variant["entries"]],
        "package_sha256s": [pk["package_sha256"] for pk in pkgs],
    }
    version = plugin_version()
    if version:
        ev["factory_version"] = version
    if args.note:
        ev["note"] = args.note
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    with ramp:
        written = ramp.append(ev)
    if args.json:
        sys.stdout.write(json.dumps(written) + "\n")
        return OK
    margin = ev["wins"] - ev["losses"]
    cmargin = ev["control_wins"] - ev["control_losses"]
    sys.stdout.write(
        f"recorded bench-variant seq {written['seq']}: {vid} on {ev['model']} ({args.project}/{ev['suite']}): {args.verdict}\n"
        f"  {vid:<10} vs baseline: {ev['wins']}-{ev['losses']}-{ev['ties']} over {ev['tasks']} task(s), margin {margin:+d}\n"
        f"  {'control':<10} vs baseline: {ev['control_wins']}-{ev['control_losses']}-{ev['control_ties']} "
        f"over {ev['control_tasks']} task(s), margin {cmargin:+d}\n"
        f"  excluded (flaky probe): {ev['excluded']}; probe passes: {vid} {ev['probe_pass_variant']}, "
        f"baseline {ev['probe_pass_baseline']}\n"
    )
    return OK


def _variant_events(events: list[dict], project: str | None = None) -> list[dict]:
    return [e for e in events if e.get("kind") == "bench-variant" and (project is None or e.get("project") == project)]


def _read_events(state_dir: str | None) -> list[dict]:
    ramp = Ramp(Path(state_dir) if state_dir else default_state_dir())
    if not ramp.log_path.exists():
        return []
    events = ramp.events()
    warn(ramp.read_warnings)
    return events


def _default_hypothesis(parents: list[str]) -> str:
    text = f"the edits of {', '.join(parents)} together beat the baseline"
    if len(text) > VARIANT_HYPOTHESIS_MAX:
        text = f"the edits of its {len(parents)} parents together beat the baseline"
    return text


def cmd_bench_variant_compose(args) -> int:
    vid = _check_variant_id(args.id, "--id")
    parents = [_check_variant_id(pid, "--parent") for pid in args.parent]
    if len(parents) < 2:
        raise FactoryError("compose needs at least two --parent values")
    if len(parents) > VARIANT_PARENTS_MAX:
        raise FactoryError(f"compose takes at most {VARIANT_PARENTS_MAX} --parent values, got {len(parents)}")
    dupes = _dupes(parents)
    if dupes:
        raise FactoryError(f"--parent given twice: {', '.join(dupes)}")
    if vid in parents:
        raise FactoryError(f"--id {vid}: is also a --parent")
    hypothesis = _check_hypothesis(args.hypothesis) if args.hypothesis is not None else None
    vdir = _variants_dir_for_write(args.variants)
    if (vdir / vid).exists():
        raise FactoryError(f"--id {vid}: a variant with this id already exists in {vdir}")
    loaded = [load_variant(vdir, pid) for pid in parents]
    events = _variant_events(_read_events(args.state_dir), args.project)
    findings: list[str] = []
    proofs: dict[str, dict] = {}
    for var in loaded:
        pid = var["id"]
        matching = [e for e in events if e.get("variant") == pid and e.get("suite") == args.suite
                    and e.get("model") == args.model]
        latest = matching[-1] if matching else None
        why = None
        if latest is None:
            why = "has no bench-variant event"
        elif latest.get("verdict") != "pass":
            why = f"latest event (seq {latest.get('seq')}) is {latest.get('verdict')!r}, not pass"
        elif not latest.get("tasks") or not latest.get("control_tasks"):
            why = (f"latest pass (seq {latest.get('seq')}) counted {latest.get('tasks')} variant and "
                   f"{latest.get('control_tasks')} control pair(s)")
        elif latest.get("entries") != var["entries"]:
            why = f"latest pass (seq {latest.get('seq')}) recorded other file hashes than {pid}/variant.json"
        else:
            drift = _variant_drift(vdir, var)
            if drift:
                why = f"stored files changed since its pass: {'; '.join(drift)}"
        if why:
            findings.append(f"[compose-unproven] {pid} for {args.project}/{args.suite} on {args.model}: {why}")
        else:
            proofs[pid] = latest
    owners: dict[str, str] = {}
    for var in loaded:
        for entry in var["entries"]:
            prev = owners.setdefault(entry["target"], var["id"])
            if prev != var["id"]:
                findings.append(f"[compose-overlap] {prev} and {var['id']} both change {entry['target']}; "
                                "merge the two edits by hand and propose the result")
    manifests = {pid: ev.get("manifest_sha256") for pid, ev in proofs.items()}
    if len(set(manifests.values())) > 1:
        detail = ", ".join(f"{pid} {sha[:12]}" for pid, sha in manifests.items())
        findings.append(f"[compose-mixed] the parents' pass events name different manifests: {detail}")
    if findings:
        for f in findings:
            sys.stderr.write(f"bench variant compose: {f}\n")
        sys.stdout.write(f"bench variant compose: refused, {len(findings)} finding(s); nothing written\n")
        return FINDINGS
    entries: list[dict] = []
    blobs: dict[str, tuple[bytes, bytes]] = {}
    for var in loaded:
        for entry in var["entries"]:
            entries.append(dict(entry))
            base = vdir / var["id"]
            try:
                blobs[entry["target"]] = ((base / "files" / entry["target"]).read_bytes(),
                                          (base / "baseline" / entry["target"]).read_bytes())
            except OSError as exc:  # pragma: no cover - drift was checked above
                raise FactoryError(f"cannot read {var['id']}/{entry['target']}: {exc.strerror}") from exc
    entries.sort(key=lambda e: e["target"])
    subjects = {var["subject"] for var in loaded}
    variant = {
        "version": 1, "id": vid,
        "subject": subjects.pop() if len(subjects) == 1 else VARIANT_MIXED_SUBJECT,
        "entries": entries,
        "hypothesis": hypothesis or _default_hypothesis(parents),
        "parents": parents, "created": _now_iso(),
    }
    final = _write_variant(vdir, variant, blobs)
    if args.json:
        sys.stdout.write(json.dumps({**variant, "path": str(final), "verdict": "unprobed"}) + "\n")
    else:
        sys.stdout.write(f"composed variant {vid} from {', '.join(parents)} ({len(entries)} files) -> {final}; "
                         "unprobed: replay it against the baseline before applying it\n")
    return OK


def cmd_bench_variant_status(args) -> int:
    if args.variant:
        _check_variant_id(args.variant, "--variant")
    events = _variant_events(_read_events(args.state_dir), args.project)
    stored: dict[str, dict] = {}
    if args.variants:
        vdir = Path(args.variants)
        if vdir.is_dir():
            for child in sorted(vdir.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and (child / "variant.json").exists():
                    stored[child.name] = load_variant(vdir, child.name)
        elif vdir.exists():
            raise FactoryError(f"--variants {vdir}: not a directory")
    latest: dict[str, dict] = {}
    for ev in events:
        latest[ev["variant"]] = ev
    ids = sorted(set(stored) | set(latest))
    if args.variant:
        ids = [i for i in ids if i == args.variant]
    rows = []
    for i in ids:
        ev = latest.get(i)
        var = stored.get(i)
        row = {
            "variant": i,
            "subject": (var or ev or {}).get("subject"),
            "parents": (var or ev or {}).get("parents", []),
            "verdict": ev["verdict"] if ev else "unprobed",
        }
        if ev:
            row.update({k: ev[k] for k in ("seq", "project", "suite", "model", "tasks", "wins", "losses", "ties",
                                           "control_tasks", "control_wins", "control_losses", "control_ties",
                                           "excluded")})
            if var is not None and (ev.get("entries") != var["entries"] or _variant_drift(vdir, var)):
                row["stale"] = True  # the stored files are not the ones the verdict was recorded for
        rows.append(row)
    if args.json:
        sys.stdout.write(json.dumps({"variants": rows}) + "\n")
        return OK
    if not rows:
        sys.stdout.write("no variants\n")
        return OK
    lines = ["variant  subject  verdict  seq  project/suite  model  W-L-T  control W-L-T  excluded"]
    for r in rows:
        if r["verdict"] == "unprobed":
            lines.append(f"{r['variant']}  {r['subject'] or '-'}  unprobed")
            continue
        stale = "  (stale: files changed since)" if r.get("stale") else ""
        lines.append(
            f"{r['variant']}  {r['subject']}  {r['verdict']}  {r['seq']}  {r['project']}/{r['suite']}  {r['model']}  "
            f"{r['wins']}-{r['losses']}-{r['ties']}  {r['control_wins']}-{r['control_losses']}-{r['control_ties']}  "
            f"{r['excluded']}{stale}"
        )
    sys.stdout.write("\n".join(lines) + "\n")
    return OK


def cmd_bench_variant(args) -> int:
    sub = args.variant_cmd
    if sub == "propose":
        return cmd_bench_variant_propose(args)
    if sub == "record":
        return cmd_bench_variant_record(args)
    if sub == "compose":
        return cmd_bench_variant_compose(args)
    if sub == "status":
        return cmd_bench_variant_status(args)
    return USAGE  # pragma: no cover


def cmd_bench(args) -> int:
    sub = args.bench_cmd
    if sub == "validate":
        return cmd_bench_validate(args)
    if sub == "prepare":
        return cmd_bench_prepare(args)
    if sub == "audit":
        return cmd_bench_audit(args)
    if sub == "probe":
        return cmd_bench_probe(args)
    if sub == "package":
        return cmd_bench_package(args)
    if sub == "score":
        return cmd_bench_score(args)
    if sub == "record":
        return cmd_bench_record(args)
    if sub == "status":
        return cmd_bench_status(args)
    if sub == "variant":
        return cmd_bench_variant(args)
    return USAGE  # pragma: no cover


