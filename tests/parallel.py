"""Run the unit tests on every core: `python3 -m tests.parallel [-j N] [name ...]`.

`python3 -m unittest` runs the same tests in one process. A name is anything unittest loads,
such as `tests.test_bench` or `tests.test_bench.BenchVariantRecord`; with none, every test runs.
Exit codes: 0 every test passed, 1 a test failed or didn't run, 2 no tests found.
"""
from __future__ import annotations

import argparse
import io
import os
import sys
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, as_completed
from multiprocessing import get_context
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def load(names: list[str]) -> list[unittest.TestCase]:
    loader = unittest.TestLoader()
    if names:
        return list(cases(loader.loadTestsFromNames(names)))
    return list(cases(loader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))))


def units(tests: list[unittest.TestCase]) -> list[list[str]]:
    """What one worker takes at a time: a test, or a whole class that has class fixtures."""
    grouped: dict[str, list[str]] = {}
    for test in tests:
        cls = type(test)
        shared = any(
            getattr(cls, hook).__func__ is not getattr(unittest.TestCase, hook).__func__
            for hook in ("setUpClass", "tearDownClass")
        )
        key = f"{cls.__module__}.{cls.__qualname__}" if shared else test.id()
        grouped.setdefault(key, []).append(test.id())
    return list(grouped.values())


def run_unit(ids: list[str]) -> tuple[int, int, bool, str]:
    """(tests run, tests skipped, passed, the runner's report)."""
    out = io.StringIO()
    suite = unittest.defaultTestLoader.loadTestsFromNames(ids)
    result = unittest.TextTestRunner(stream=out, verbosity=0).run(suite)
    return result.testsRun, len(result.skipped), result.wasSuccessful(), out.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m tests.parallel")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1)
    parser.add_argument("names", nargs="*")
    args = parser.parse_args(argv)

    os.chdir(ROOT)
    started = time.monotonic()
    tests = load(args.names)
    if not tests:
        print("no tests found", file=sys.stderr)
        return 2
    ran = skipped = 0
    failed = False
    # spawn, so a worker starts clean on macOS and Linux alike.
    with ProcessPoolExecutor(max(1, args.jobs), mp_context=get_context("spawn")) as pool:
        pending = {pool.submit(run_unit, ids): ids for ids in units(tests)}
        for future in as_completed(pending):
            try:
                count, skips, passed, report = future.result()
            except Exception as exc:  # the worker died: name what it was running
                count, skips, passed = 0, 0, False
                report = f"{', '.join(pending[future])}: {exc!r}\n"
            ran += count
            skipped += skips
            if not passed:
                failed = True
                sys.stderr.write(report)
    print(f"Ran {ran} of {len(tests)} tests in {time.monotonic() - started:.1f}s"
          f" on {args.jobs} workers, {skipped} skipped")
    if failed or ran != len(tests):
        print("FAILED")
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
