"""Latency of the guard hook, run by hand: python3 tests/bench_guard.py [--runs N] [--hook-python PATH]

Times `sh hooks/guard.sh` as a subprocess, the way Claude Code starts it, for the four cases in the
spec's latency table, prints p50 and p95 in ms, and exits 1 when a p95 is over its target. The
python3 that guard.sh starts is the one running this script, or --hook-python (for example the
system /usr/bin/python3). The Python running this script fills the cache for the warm cases, so it
needs yaml and jsonschema; the cache-miss case needs them in the hook's Python and is skipped otherwise.
CI runner timing varies too much for a unittest, so the suite checks imports under -X importtime instead.
"""
import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GUARD_SH = REPO / "hooks" / "guard.sh"
ALPHA = REPO / "tests" / "fixtures" / "guard" / "alpha.yml"
TARGETS_MS = {"no config": None, "warm, no git": 40, "warm, git": 75, "cache miss": 300}


def git(cwd, *args):
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    *args], cwd=cwd, check=True, capture_output=True)


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))]


def time_hook(env, payload, runs, before=None):
    text = json.dumps(payload)
    samples, out = [], None
    for _ in range(runs):
        if before:
            before()
        start = time.perf_counter()
        proc = subprocess.run(["sh", str(GUARD_SH)], input=text, capture_output=True, text=True, env=env)
        samples.append((time.perf_counter() - start) * 1000)
        out = proc.stdout
    return samples, out


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=40)
    parser.add_argument("--hook-python", default=sys.executable,
                        help="the python3 guard.sh starts; its folder must hold a python3")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(os.path.realpath(tmp))
        root, bare, data = tmp / "alpha", tmp / "bare", tmp / "plugin-data"
        root.mkdir()
        bare.mkdir()
        git(root, "init", "-q", "-b", "main")
        (root / "README.md").write_text("alpha\n")
        shutil.copy(ALPHA, root / "factory.yml")
        git(root, "add", ".")
        git(root, "commit", "-q", "-m", "init")
        (root / "vault").mkdir()
        # guard.sh runs `python3` from PATH, so the hook's Python goes first by its folder; a symlink
        # elsewhere would lose a venv's site-packages.
        shim = Path(args.hook_python).parent
        if not (shim / "python3").exists():
            sys.exit(f"bench_guard: {shim} has no python3 for guard.sh to start")
        args.hook_python = str(shim / "python3")

        env = {k: v for k, v in os.environ.items()
               if k not in ("FACTORY_GUARD_ALLOW", "ALPHA_ALLOW_EDITS", "XDG_CACHE_HOME")}
        env.update(CLAUDE_PLUGIN_ROOT=str(REPO), CLAUDE_PLUGIN_DATA=str(data), CLAUDE_PROJECT_DIR=str(root),
                   PATH=f"{shim}{os.pathsep}{os.environ.get('PATH', '')}")
        read = {"tool_name": "Read", "tool_input": {"file_path": str(root / "vault" / "key")}, "cwd": str(root)}
        write = {"tool_name": "Write", "tool_input": {"file_path": str(root / "README.md")}, "cwd": str(root)}
        if not all(importlib.util.find_spec(m) for m in ("yaml", "jsonschema")):
            sys.exit(f"bench_guard: {sys.executable} cannot import yaml and jsonschema to fill the cache")
        hook_parser = subprocess.run([args.hook_python, "-c", "import yaml, jsonschema, sys; "
                                      "sys.exit(sys.version_info < (3, 10))"], capture_output=True).returncode == 0

        results = {}
        results["no config"] = time_hook(dict(env, CLAUDE_PROJECT_DIR=str(bare)), read, args.runs)
        if hook_parser:
            results["cache miss"] = time_hook(env, read, args.runs,
                                              before=lambda: shutil.rmtree(data / "guard", ignore_errors=True))
        subprocess.run([sys.executable, str(REPO / "hooks" / "guard.py")], input=json.dumps(read), text=True,
                       capture_output=True, env=env, check=True)
        results["warm, no git"] = time_hook(env, read, args.runs)
        results["warm, git"] = time_hook(env, write, args.runs)

        expect = {"no config": "", "cache miss": "never-read", "warm, no git": "never-read", "warm, git": "checkout"}
        failed = False
        version = subprocess.run([args.hook_python, "-c", "import sys; print(sys.version.split()[0])"],
                                 capture_output=True, text=True).stdout.strip()
        print(f"hook python3 {version} ({args.hook_python}), {args.runs} runs")
        print(f"{'case':<14} {'p50 ms':>8} {'p95 ms':>8} {'target':>8}  result")
        for case, target in TARGETS_MS.items():
            if case not in results:
                print(f"{case:<14} {'-':>8} {'-':>8} {target:>8}  skipped: the hook's python3 cannot compile")
                continue
            samples, out = results[case]
            p50, p95 = percentile(samples, 50), percentile(samples, 95)
            want = expect[case]
            right = (out == "") if not want else f"[{want}]" in out
            over = target is not None and p95 > target
            failed |= over or not right
            verdict = "wrong decision" if not right else ("over target" if over else "ok")
            print(f"{case:<14} {p50:>8.1f} {p95:>8.1f} {('-' if target is None else target):>8}  {verdict}")
        return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
