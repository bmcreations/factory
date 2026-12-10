import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FACTORY = REPO / "bin" / "factory"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
DEFAULT = REPO / "skills" / "factory" / "references" / "factory.default.yml"
V1_DEFAULT = FIXTURES / "v1" / "default.yml"  # the default as v0.3.0 shipped it
GUARD_EXAMPLE = ("# The guard hook denies", "# A repo with never: edit or never: read is guarded too")


def default_minus_hand_edits():
    """The shipped default without what was added to it by hand after migrate produced it: the
    on_fail and decided_by lines and the commented guard example. Only comment lines of the example
    are dropped, so a line in it that is not a comment still fails the comparison."""
    out, in_example = [], False
    for line in DEFAULT.read_text().splitlines(True):
        if line.startswith(GUARD_EXAMPLE[0]):
            in_example = True
        if in_example and line.startswith("#"):
            in_example = not line.startswith(GUARD_EXAMPLE[1])
            continue
        in_example = False
        if line.strip() != "on_fail: implement" and not line.strip().startswith("decided_by: "):
            out.append(line)
    return "".join(out)


def run(*args, cwd=None, env=None):
    """Run bin/factory and return (exit code, stdout, stderr)."""
    proc = subprocess.run(
        [sys.executable, str(FACTORY), *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
    )
    return proc.returncode, proc.stdout, proc.stderr
