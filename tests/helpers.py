import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FACTORY = REPO / "bin" / "factory"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
DEFAULT = REPO / "skills" / "factory" / "references" / "factory.default.yml"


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
