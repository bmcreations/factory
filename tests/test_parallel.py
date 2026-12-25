"""The parallel runner agrees with unittest about what passed, failed and was skipped."""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class ParallelRunner(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def run_module(self, body: str):
        (self.dir / "sample_case.py").write_text("import os, unittest\n" + textwrap.dedent(body))
        env = {**os.environ, "PYTHONPATH": str(self.dir), "SAMPLE_LOG": str(self.dir / "log")}
        return subprocess.run(
            [sys.executable, "-m", "tests.parallel", "-j", "2", "sample_case"],
            cwd=ROOT, env=env, capture_output=True, text=True)

    def test_a_failing_test_fails_the_run_and_the_others_still_run(self):
        done = self.run_module("""
            class T(unittest.TestCase):
                def test_good(self): pass
                def test_bad(self): self.assertEqual(1, 2)
            """)
        self.assertEqual(done.returncode, 1)
        self.assertIn("Ran 2 of 2 tests", done.stdout)
        self.assertIn("1 != 2", done.stderr)

    def test_a_dead_worker_fails_the_run(self):
        done = self.run_module("""
            class T(unittest.TestCase):
                def test_exit(self): os._exit(0)
            """)
        self.assertEqual(done.returncode, 1)
        self.assertIn("sample_case.T.test_exit", done.stderr)

    def test_a_module_that_does_not_import_reports_the_real_error(self):
        done = self.run_module("import no_such_package\n")
        self.assertEqual(done.returncode, 1)
        self.assertIn("No module named 'no_such_package'", done.stderr)
        self.assertIn("sample_case", done.stderr)

    def test_a_class_fixture_that_skips_passes(self):
        done = self.run_module("""
            class T(unittest.TestCase):
                @classmethod
                def setUpClass(cls): raise unittest.SkipTest("not here")
                def test_a(self): pass
                def test_b(self): pass
            """)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("1 skipped", done.stdout)

    def test_a_module_fixture_runs_once(self):
        done = self.run_module("""
            def setUpModule():
                with open(os.environ["SAMPLE_LOG"], "a") as log: log.write("up\\n")
            class A(unittest.TestCase):
                def test_a(self): pass
            class B(unittest.TestCase):
                def test_b(self): pass
            """)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.dir / "log").read_text(), "up\n")

    def test_a_static_class_fixture_runs_once(self):
        done = self.run_module("""
            class T(unittest.TestCase):
                @staticmethod
                def setUpClass():
                    with open(os.environ["SAMPLE_LOG"], "a") as log: log.write("up\\n")
                def test_a(self): pass
                def test_b(self): pass
            """)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.dir / "log").read_text(), "up\n")


if __name__ == "__main__":
    unittest.main()
