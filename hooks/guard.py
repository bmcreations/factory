"""factory guard: a Claude Code hook that enforces the repo rules a project's factory.yml declares.

    guard.py              PreToolUse: read the hook JSON on stdin; print a deny, or nothing to allow
    guard.py --prepare    SessionStart: compile the rules; print one systemMessage when the guard is off
    guard.py --build      SessionStart, async: build the venv that holds bin/factory's two dependencies

Rules, per declared repo that owns the target path (the longest resolved `path` prefix):
- never-edit: `never: edit` denies Edit, Write and NotebookEdit under the repo;
- never-read: `never: read` denies those and Read, Grep, Glob, and a Bash command that names a path
  inside the repo;
- checkout: on a `kind: orchestrator` repo, an edit tool may not change a file git tracks or would
  track in the main checkout. Linked worktrees, nested repos, ignored paths and `guard.allow`
  entries pass.

The hot path parses no YAML: `bin/factory guard --json` compiles the rules once per config content
and root into a JSON cache. Every failure (bad input, no parser, a config that fails validate, git
missing, failing or slow) exits 0 with no decision. It is a backstop, not a boundary.

Standard library only and Python 3.9 syntax: python3 on PATH may be the system one. subprocess,
fcntl and importlib load only off the hot path.
"""
import json
import os
import sys

# The builtin sha256 module: importing hashlib loads OpenSSL, about 5 ms of a warm call.
try:
    from _sha2 import sha256  # 3.12 and later
except ImportError:
    try:
        from _sha256 import sha256  # 3.9 to 3.11
    except ImportError:
        from hashlib import sha256

FORMAT = 1  # bin/factory GUARD_FORMAT; the cache key carries it
CONFIG_NAMES = ("factory.yml", "docs/factory.yml", "factory/factory.yml")
TOOLS = ("Read", "Edit", "Write", "NotebookEdit", "Grep", "Glob", "Bash")
EDIT_TOOLS = ("Edit", "Write", "NotebookEdit")
GIT_ENV_DROP = ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")
GIT_TIMEOUT = 2
COMPILE_TIMEOUT = 5
VENV_TIMEOUT = 30
PIP_TIMEOUT = 85  # an async hook's timeout is not enforced, so the build bounds itself
WILDCARDS = "*?[{"
BASH_SEPARATORS = "'\"`;|&<>()$=:,{}"
MARKER = "factory-requirements.sha256"
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FACTORY_BIN = os.path.join(PLUGIN_ROOT, "bin", "factory")
REQUIREMENTS = os.path.join(PLUGIN_ROOT, "requirements.txt")
PLUGIN_JSON = os.path.join(PLUGIN_ROOT, ".claude-plugin", "plugin.json")
# Entries kept for a config that does not compile: validate findings (exit 1 with an error line), an
# unsupported version (3), and a YAML parse error (2 with that text). Other failures recompile: a
# missing dependency, an unreadable file, and a crash, which also exits 1 but prints a traceback.
CACHED_FINDING = ": error: "
CACHED_USAGE_ERROR = "not valid YAML"


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def data_dirs():
    """(data dir, cache dir). The venv and the build files live in the data dir."""
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if plugin_data:
        return plugin_data, os.path.join(plugin_data, "guard")
    base = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "factory-guard")
    return base, base


def find_config():
    """(R, config name, config path) for the first config name that is a file, or None."""
    start = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    for name in CONFIG_NAMES:
        path = os.path.join(start, name)
        if os.path.isfile(path):
            return os.path.realpath(start), name, path
    return None


def resolve(path, cwd):
    return os.path.realpath(os.path.join(cwd, os.path.expanduser(path)))


def inside(target, folder, strict=False):
    """target is folder or below it, on a path-separator boundary."""
    if target == folder:
        return not strict
    return target.startswith(folder if folder.endswith(os.sep) else folder + os.sep)


def in_git_tree(folder):
    """A .git entry at folder or above it: git should be able to answer for folder."""
    while True:
        if os.path.lexists(os.path.join(folder, ".git")):
            return True
        up = os.path.dirname(folder)
        if up == folder:
            return False
        folder = up


def existing_folder(path):
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    while not os.path.isdir(folder):
        up = os.path.dirname(folder)
        if up == folder:
            return None
        folder = up
    return folder


# --------------------------------------------------------------------------
# git (every call lives here)
# --------------------------------------------------------------------------


def git(folder, *args):
    """(exit code, stdout) of a git command run in folder, or None when it did not run or timed out."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    try:
        proc = subprocess.run(["git", "-C", folder] + list(args), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env=env, timeout=GIT_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.returncode, proc.stdout


def git_complaint(folder):
    """git's first stderr line when rev-parse fails in folder; None when it works or does not run."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    try:
        proc = subprocess.run(["git", "-C", folder, "rev-parse", "--git-dir"], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env=env, timeout=GIT_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return None
    lines = [line.strip() for line in proc.stderr.splitlines() if line.strip()]
    return lines[0] if lines else "exit %d" % proc.returncode


def rev_parse(folder):
    """(git dir, common dir, toplevel) for the tree holding folder; "fail" when git says it is none;
    None when git did not answer (missing, timed out)."""
    out = git(folder, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel")
    if out is None:
        return None
    lines = out[1].splitlines()
    if out[0] != 0 or len(lines) != 3:
        return "fail"
    return tuple(os.path.realpath(x) for x in lines)


# --------------------------------------------------------------------------
# Compiling and caching the rules
# --------------------------------------------------------------------------


def requirements_hash():
    with open(REQUIREMENTS, "rb") as fh:
        return sha256(fh.read()).hexdigest()


def interpreter():
    """A Python that can run bin/factory, or None."""
    data, _ = data_dirs()
    venv_python = os.path.join(data, "venv", "bin", "python")
    try:
        with open(os.path.join(data, "venv", MARKER)) as fh:
            marked = fh.read().strip()
        if os.path.isfile(venv_python) and marked == requirements_hash():
            return venv_python
    except OSError:
        pass
    if sys.version_info >= (3, 10):
        import importlib.util

        if importlib.util.find_spec("yaml") and importlib.util.find_spec("jsonschema"):
            return sys.executable
    return None


def first_error(stderr):
    lines = [line for line in stderr.splitlines() if line.strip()]
    for line in lines:
        if ": error: " in line:
            return line.split(": error: ", 1)[1].strip()
    if lines:
        line = lines[0].strip()
        return line[len("factory: "):] if line.startswith("factory: ") else line
    return "bin/factory guard failed"


def compile_rules(found):
    """The cache entry for a config: compiled rules, or {"error": ...} for one that fails validate.
    The second value says whether the entry may be cached. None when no answer can be had."""
    import subprocess

    root, name, path = found
    python = interpreter()
    if python is None:
        return None, False
    try:
        proc = subprocess.run([python, FACTORY_BIN, "guard", "--config", path, "--json"], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=COMPILE_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, False
    if proc.returncode != 0:
        if proc.returncode not in (1, 2, 3):
            return None, False
        cacheable = (proc.returncode == 3 or (proc.returncode == 1 and CACHED_FINDING in proc.stderr)
                     or (proc.returncode == 2 and CACHED_USAGE_ERROR in proc.stderr))
        return {"format": FORMAT, "config": name, "error": first_error(proc.stderr)}, cacheable
    guard = json.loads(proc.stdout)
    if not isinstance(guard, dict) or guard.get("format") != FORMAT:
        return None, False
    cacheable = True
    roots = [root]
    seen = {}

    def tree(folder):
        if folder not in seen:
            seen[folder] = rev_parse(folder)
        return seen[folder]

    here = tree(root)
    if here is None or (here == "fail" and in_git_tree(root)):
        cacheable = False  # git did not answer, or failed where it should have: R' may be missing
    elif here != "fail" and here[0] != here[1]:
        roots.append(os.path.dirname(here[1]))  # R': the main checkout of the worktree R
    dirs, commons = [], []
    for repo in guard["repos"]:
        resolved = []
        for r in roots:
            d = os.path.realpath(os.path.join(r, repo["path"]))
            if d not in resolved:
                resolved.append(d)
        dirs.append(resolved)
        common = None  # resolved again at decision time when git gave no answer here
        if repo["kind"] == "orchestrator":
            folder = next((d for d in resolved if os.path.isdir(d)), None)
            answer = tree(folder) if folder else "fail"
            if answer is not None and answer != "fail":
                common = answer[1]
        commons.append(common)
    entry = {"format": FORMAT, "config": name, "roots": roots, "guard": guard, "dirs": dirs, "common": commons}
    return entry, cacheable


def plugin_version():
    try:
        with open(PLUGIN_JSON) as fh:
            version = json.load(fh).get("version")
    except (OSError, ValueError, AttributeError):
        return ""
    return version if isinstance(version, str) else ""


def cache_key(root, raw):
    """SHA-256 of the format, the plugin version, R and the config's bytes."""
    return sha256(("%d\0%s\0%s\0" % (FORMAT, plugin_version(), root)).encode("utf-8") + raw).hexdigest()


def well_formed(entry):
    if not isinstance(entry, dict) or entry.get("format") != FORMAT:
        return False
    if "error" in entry:
        return isinstance(entry["error"], str)
    return (isinstance(entry.get("guard"), dict) and isinstance(entry["guard"].get("repos"), list)
            and isinstance(entry.get("dirs"), list) and isinstance(entry.get("common"), list)
            and isinstance(entry.get("roots"), list)
            and len(entry["dirs"]) == len(entry["common"]) == len(entry["guard"]["repos"]))


def entry_file(found):
    root, _, path = found
    with open(path, "rb") as fh:
        raw = fh.read()
    _, cache = data_dirs()
    return cache, os.path.join(cache, cache_key(root, raw) + ".json")


def load_rules(found):
    """The cache entry for this config and root, compiling it on a miss. None when the guard is off."""
    cache, entry_path = entry_file(found)
    try:
        with open(entry_path) as fh:
            entry = json.load(fh)
        if well_formed(entry):
            return entry
    except (OSError, ValueError):
        pass
    entry, cacheable = compile_rules(found)
    if entry is not None and cacheable:
        try:
            os.makedirs(cache, exist_ok=True)
            tmp = "%s.%d.tmp" % (entry_path, os.getpid())
            with open(tmp, "w") as fh:
                json.dump(entry, fh)
            os.replace(tmp, entry_path)
        except OSError:
            pass  # an unwritable cache costs a recompile next time, not a decision
    return entry


# --------------------------------------------------------------------------
# Deciding
# --------------------------------------------------------------------------


def dir_ids(entry):
    """(st_dev, st_ino) of each declared repo directory that exists, to its (repo, directory)."""
    ids = {}
    for repo, dirs in zip(entry["guard"]["repos"], entry["dirs"]):
        for d in dirs:
            try:
                st = os.stat(d)
            except (OSError, ValueError):
                continue
            ids.setdefault((st.st_dev, st.st_ino), (repo, d))
    return ids


def owner(entry, target, ids):
    """(repo, its matching directory, target) for the declared repo that owns target, with target
    rewritten onto that directory. The owner is the longest directory prefix, unless an existing
    ancestor below it is a repo directory under another name: a case variant on a case-insensitive
    volume, a firmlink, or a symlink that replaced the directory after the cache was written. Those
    are found by comparing (st_dev, st_ino), deepest first."""
    best, best_dir = None, None
    for repo, dirs in zip(entry["guard"]["repos"], entry["dirs"]):
        for d in dirs:
            if inside(target, d) and (best_dir is None or len(d) > len(best_dir)):
                best, best_dir = repo, d
    p = target
    while p != best_dir:
        try:
            st = os.stat(p)
        except (OSError, ValueError):
            st = None
        if st is not None:
            hit = ids.get((st.st_dev, st.st_ino))
            if hit is not None:
                return hit[0], hit[1], hit[1] + target[len(p):]
        up = os.path.dirname(p)
        if up == p:
            break
        p = up
    return best, best_dir, target


def shown(target, entry):
    for r in entry["roots"]:
        if inside(target, r, strict=True):
            return os.path.relpath(target, r)
    return target


def never_reason(rule, target, repo, entry):
    return ("factory guard [%s]: %s is in repo %s, which %s marks never: %s. To lift the rule, the user starts the "
            "session with FACTORY_GUARD_ALLOW=%s." % (rule, shown(target, entry), repo["id"], entry["config"],
                                                     repo["never"], rule))


def allowed(rel, allow):
    rel = rel.replace(os.sep, "/")
    for entry in allow:
        if entry.startswith("./"):
            entry = entry[2:]
        if entry.endswith("/"):
            if rel.startswith(entry):  # a folder: what is below it, not a file of that name
                return True
        elif rel == entry:
            return True
    return False


def lift_text(repo):
    lift = "FACTORY_GUARD_ALLOW=checkout"
    if repo["allow_env"]:
        lift += " or %s=1" % repo["allow_env"]
    return lift


def below_by_inode(target, folder):
    """An existing ancestor of target, below folder's parent, is folder under another spelling (.GIT on a
    case-insensitive volume, say)."""
    try:
        want = os.stat(folder)
    except (OSError, ValueError):
        return False
    top = os.path.dirname(folder)
    p = target
    while inside(p, top, strict=True):
        try:
            st = os.stat(p)
        except (OSError, ValueError):
            st = None
        if st is not None and (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
            return True
        p = os.path.dirname(p)
    return False


def checkout_reason(target, repo, folder, common):
    if allowed(os.path.relpath(target, folder), repo["allow"]):
        return None  # 1
    if common is None:  # git gave no answer when the rules were compiled
        tree = rev_parse(folder)
        if tree is None or tree == "fail":
            return None  # 2
        common = tree[1]
    if inside(target, common) or below_by_inode(target, common):
        return ("factory guard [checkout]: %s is inside the git directory of %s (%s). Change the repo through git "
                "commands, not by editing its git directory. To lift the rule, the user starts the session with %s."
                % (os.path.relpath(target, os.path.dirname(common)), repo["id"], common, lift_text(repo)))
    start = existing_folder(target)
    tree = rev_parse(start) if start else None
    if tree is None or tree == "fail":
        return None  # 2
    git_dir, target_common, top = tree
    if target_common != common:
        return None  # 3: an undeclared repo nested in the checkout
    if git_dir != target_common:
        return None  # 4: a linked worktree
    rel = os.path.relpath(target, top)
    ignored = git(top, "check-ignore", "-q", "--", rel)
    if ignored is None or ignored[0] != 1:
        return None  # 5: ignored (0), or git failed (anything else)
    return ("factory guard [checkout]: %s is a file git tracks or would track in the main checkout of %s (%s). "
            "Change it in a linked worktree and land it by PR; do not make this write another way. To lift the rule, "
            "the user starts the session with %s." % (rel, repo["id"], top, lift_text(repo)))


def bash_targets(command, cwd):
    """(path, strict) pairs: each piece of the command, and the cwd itself."""
    table = {ord(c): " " for c in BASH_SEPARATORS}
    out = [(cwd, False)]
    for piece in command.translate(table).split():
        try:
            out.append((resolve(piece, cwd), True))
        except ValueError:
            continue
    return out


def decide(payload, entry):
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = os.getcwd()
    skip = {x.strip() for x in os.environ.get("FACTORY_GUARD_ALLOW", "").split(",")}
    if "all" in skip:
        return None
    repos = entry["guard"]["repos"]
    has_read = any(r["never"] == "read" for r in repos)
    targets = []
    if tool in EDIT_TOOLS or tool == "Read":
        path = tool_input.get("notebook_path" if tool == "NotebookEdit" else "file_path")
        if not isinstance(path, str) or not path:
            return None
        targets.append((resolve(path, cwd), False))
    elif tool in ("Grep", "Glob"):
        if not has_read:
            return None
        base = tool_input.get("path")
        base = base if isinstance(base, str) and base else cwd
        targets.append((resolve(base, cwd), False))
        pattern = tool_input.get("pattern")
        if tool == "Glob" and isinstance(pattern, str):
            cut = min([pattern.index(c) for c in WILDCARDS if c in pattern] or [len(pattern)])
            if pattern[:cut]:
                targets.append((resolve(os.path.join(base, pattern[:cut]), cwd), False))
    elif tool == "Bash":
        command = tool_input.get("command")
        if not has_read or not isinstance(command, str):
            return None
        targets = bash_targets(command, os.path.realpath(cwd))
    else:
        return None

    edit = tool in EDIT_TOOLS
    ids = dir_ids(entry)
    for target, strict in targets:
        repo, folder, target = owner(entry, target, ids)
        if repo is None or (strict and target == folder):
            continue
        if repo["never"] == "read" and "never-read" not in skip:
            return never_reason("never-read", target, repo, entry)
        if edit and repo["never"] == "edit" and "never-edit" not in skip:
            return never_reason("never-edit", target, repo, entry)
    if not edit:
        return None
    repo, folder, target = owner(entry, targets[0][0], ids)
    if repo is None or repo["kind"] != "orchestrator" or "checkout" in skip:
        return None
    if repo["allow_env"] and os.environ.get(repo["allow_env"]) == "1":
        return None
    common = entry["common"][repos.index(repo)]
    return checkout_reason(target, repo, folder, common)


# --------------------------------------------------------------------------
# SessionStart: --prepare and --build
# --------------------------------------------------------------------------


def build_running(data):
    import fcntl

    try:
        with open(os.path.join(data, "venv.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_UN)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def off_cause():
    if sys.version_info < (3, 10):
        return ("factory guard is off: it needs Python 3.10 or later to read factory.yml, and python3 on PATH is "
                "%d.%d." % sys.version_info[:2])
    data, _ = data_dirs()
    if build_running(data):
        return ("factory guard is off until its Python environment is built; the build is running in the background "
                "and the guard turns on when it finishes.")
    if os.path.isfile(os.path.join(data, "venv.failed")):
        return ("factory guard is off: the last build of its Python environment failed (log: %s). It retries in "
                "the background at each session start." % os.path.join(data, "venv-build.log"))
    return ("factory guard is off until its Python environment is built; it builds in the background at session "
            "start and the guard turns on when it finishes.")


def prepare(found):
    message = None
    if interpreter() is None:
        message = off_cause()
    else:
        entry = load_rules(found)
        if entry is not None and "error" in entry:
            message = "factory guard is off: %s does not pass validate (%s)." % (found[1], entry["error"])
        elif entry is not None and not os.path.isfile(entry_file(found)[1]) and in_git_tree(found[0]):
            complaint = git_complaint(found[0])  # only here: the compile was not kept, so git may be failing
            if complaint:
                message = ("factory guard recompiles its rules on every tool call because git fails in %s: %s"
                           % (found[0], complaint))
    if message:
        sys.stdout.write(json.dumps({"systemMessage": message}) + "\n")


def build():
    if sys.version_info < (3, 10) or interpreter() is not None:
        return
    import fcntl
    import shutil
    import subprocess
    import tempfile

    data, _ = data_dirs()
    os.makedirs(data, exist_ok=True)
    failed = os.path.join(data, "venv.failed")
    with open(os.path.join(data, "venv.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if interpreter() is not None:
            return  # another session built it while this one waited
        for name in os.listdir(data):  # left by a build that was killed; this one holds the lock
            if name.startswith(("venv.tmp-", "venv.old-")):
                shutil.rmtree(os.path.join(data, name), ignore_errors=True)
        tmp = tempfile.mkdtemp(prefix="venv.tmp-", dir=data)
        try:
            with open(os.path.join(data, "venv-build.log"), "w") as log:
                subprocess.run([sys.executable, "-m", "venv", tmp], stdin=subprocess.DEVNULL, stdout=log,
                               stderr=subprocess.STDOUT, timeout=VENV_TIMEOUT, check=True)
                subprocess.run([os.path.join(tmp, "bin", "python"), "-m", "pip", "install", "--disable-pip-version-check",
                                "--require-hashes", "-r", REQUIREMENTS], stdin=subprocess.DEVNULL, stdout=log,
                               stderr=subprocess.STDOUT, timeout=PIP_TIMEOUT, check=True)
            with open(os.path.join(tmp, MARKER), "w") as fh:
                fh.write(requirements_hash() + "\n")
            venv = os.path.join(data, "venv")
            if os.path.lexists(venv):
                old = "%s.old-%d" % (venv, os.getpid())
                os.rename(venv, old)
                shutil.rmtree(old, ignore_errors=True)
            os.rename(tmp, venv)
            if os.path.exists(failed):
                os.remove(failed)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            with open(failed, "w") as fh:
                fh.write(requirements_hash() + "\n")


# --------------------------------------------------------------------------


def main(argv):
    found = find_config()
    if found is None:
        return
    mode = argv[1] if len(argv) > 1 else ""
    if mode == "--prepare":
        prepare(found)
        return
    if mode == "--build":
        build()
        return
    payload = json.loads(sys.stdin.read())
    if not isinstance(payload, dict) or payload.get("tool_name") not in TOOLS:
        return
    entry = load_rules(found)
    if not entry or "error" in entry:
        return
    reason = decide(payload, entry)
    if reason:
        sys.stdout.write(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}) + "\n")


if __name__ == "__main__":
    try:
        main(sys.argv)
    except BaseException:  # fail open: every error lets the tool call through
        pass
    sys.exit(0)
