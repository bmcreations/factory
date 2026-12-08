"""Regression tests for the review round on the first factory.yml tooling."""
import ast
import json
import re
import os
import tempfile
import unittest
from pathlib import Path

from tests.helpers import DEFAULT, FACTORY, FIXTURES, REPO, run

MULTI = FIXTURES / "multi.yml"
POLICY = FIXTURES / "ramp-policy.yml"
GOLDEN = (FIXTURES / "doc-marked.md").read_text()


class Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.write_text(text)
        return path


class BoardNeeds(Tmp):
    """M2: a task's needs run through stages that are not tasks in this plan."""

    def board(self, *facts):
        out = self.dir / "board.json"
        args = ["plan", "--config", DEFAULT, "--ask", "plan-or-spec", "--board-file", out]
        for f in facts:
            args += ["--fact", f]
        code, _, err = run(*args)
        self.assertEqual(code, 0, err)
        return {t["key"]: t for t in json.loads(out.read_text())}

    def test_skipped_review_still_orders_open_pr_after_implement(self):
        tasks = self.board("behavior_change=true", "copy_flag_or_config_only=true")
        self.assertNotIn("review", tasks)
        self.assertEqual(tasks["open-pr"]["needs"], ["verify"])
        self.assertEqual(tasks["verify"]["needs"], ["implement"])

    def test_untriggered_stage_does_not_free_its_dependents(self):
        tasks = self.board()
        for key, task in tasks.items():
            if key == "implement":
                continue
            self.assertTrue(task["needs"], f"{key} has no needs")
        self.assertEqual(tasks["review"]["needs"], ["implement"])


class Utf8(Tmp):
    """m1: an unreadable file is an I/O error (2), not a finding (1)."""

    def test_non_utf8_config_is_exit_2(self):
        path = self.dir / "factory.yml"
        path.write_bytes(b"version: 1\nproject: \xff\xfe\n")
        code, _, err = run("validate", path)
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)
        self.assertNotIn("Traceback", err)

    def test_non_utf8_doc_is_exit_2(self):
        doc = self.dir / "doc.md"
        doc.write_bytes(b"\xff\xfe<!-- factory:asks -->\n")
        code, _, err = run("render", doc, "--config", MULTI, "--check")
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)


@unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a non-root POSIX user")
class UnwritableDoc(Tmp):
    """m2: render --write on a read-only doc is exit 2."""

    def test_render_write_to_read_only_doc(self):
        doc = self.write("doc.md", GOLDEN.replace("| land | Drive CI to merge |", "| land | stale |"))
        doc.chmod(0o444)
        code, _, err = run("render", doc, "--config", MULTI, "--write")
        self.assertEqual(code, 2)
        self.assertIn("cannot write", err)
        self.assertNotIn("Traceback", err)


class StatusJson(Tmp):
    """m3: --json prints JSON even before any state exists."""

    def test_empty_state_prints_json(self):
        code, out, _ = run("scorecard", "--state-dir", self.dir / "none", "status", "--json")
        self.assertEqual(code, 0)
        state = json.loads(out)
        self.assertEqual((state["step"], state["records"]), (0, 0))
        self.assertFalse((self.dir / "none").exists())


class DuplicateKeys(Tmp):
    """m4: a repeated key is a finding, not a silent last-wins."""

    def test_top_level_duplicate_is_exit_1(self):
        path = self.write("factory.yml", DEFAULT.read_text() + "\nhotspots: []\n")
        code, _, err = run("validate", path)
        self.assertEqual(code, 1)
        self.assertIn("duplicate key 'hotspots'", err)

    def test_nested_duplicate_is_exit_1(self):
        text = DEFAULT.read_text().replace("  two_strikes: {attempts: 2, rescopes: 1}\n", "  two_strikes: {attempts: 2, rescopes: 1}\n  two_strikes: {attempts: 3, rescopes: 1}\n")
        code, _, err = run("validate", self.write("factory.yml", text))
        self.assertEqual(code, 1)
        self.assertIn("duplicate key 'two_strikes'", err)

    def test_plan_refuses_a_duplicate_key_too(self):
        path = self.write("factory.yml", DEFAULT.read_text() + "\nhotspots: []\n")
        code, _, _ = run("plan", "--config", path, "--ask", "question")
        self.assertEqual(code, 1)

    def test_default_file_has_none(self):
        self.assertEqual(run("validate", DEFAULT)[0], 0)


class NullVersion(Tmp):
    """m5: `version:` with no value is treated like a missing key."""

    def test_null_version_matches_missing_version(self):
        text = DEFAULT.read_text()
        null = self.write("null.yml", text.replace("version: 2", "version:", 1))
        missing = self.write("missing.yml", text.replace("version: 2\n", "", 1))
        a, b = run("validate", null), run("validate", missing)
        self.assertEqual((a[0], b[0]), (1, 1))
        self.assertIn("version", a[2])


class AmendDemotes(Tmp):
    """m8: an amendment that completes a bad streak applies the automatic demotion."""

    def sc(self, *args):
        return run("scorecard", "--policy", POLICY, "--state-dir", self.dir / "state", *args)

    def test_amend_applies_demotion(self):
        self.sc("init", "--step", "1")
        self.sc("record", "--task", "t1", "--first-run", "pass", "--fix-rounds", "1")
        self.sc("record", "--task", "t2", "--first-run", "pass", "--fix-rounds", "0")
        code, out, _ = self.sc("amend", "3", "--set", "fix_rounds=1", "--reason", "rework was missed")
        self.assertEqual(code, 0)
        self.assertIn("step: 1 -> 0", out)
        state = json.loads(self.sc("status", "--json")[1])
        self.assertEqual(state["step"], 0)

    def test_amend_that_does_not_complete_a_streak_leaves_the_step(self):
        self.sc("init", "--step", "1")
        self.sc("record", "--task", "t1", "--first-run", "pass", "--fix-rounds", "0")
        code, out, _ = self.sc("amend", "2", "--set", "fix_rounds=1", "--reason", "r")
        self.assertEqual(code, 0)
        self.assertNotIn("->", out)
        self.assertEqual(json.loads(self.sc("status", "--json")[1])["step"], 1)


class MissingMarkers(Tmp):
    """m13: check-doc fails when a block named in render.blocks lost its markers."""

    def test_removed_marker_pair_is_a_finding(self):
        text = GOLDEN.replace("<!-- factory:stages -->\n", "").replace("<!-- /factory:stages -->\n", "")
        text = text.replace("| land | Drive CI to merge |", "| land | stale |")
        doc = self.write("doc.md", text)
        code, out, _ = run("check-doc", doc, "--config", MULTI)
        self.assertEqual(code, 1)
        self.assertIn("block stages: declared in render.blocks but has no marker pair", out)

    def test_config_without_render_blocks_does_not_require_any(self):
        text = MULTI.read_text().replace("render: {blocks: [stages, asks, triggers, skip, review-gate]}\n", "")
        cfg = self.write("c.yml", text)
        doc = self.write("doc.md", GOLDEN.replace("<!-- factory:stages -->\n", "").replace("<!-- /factory:stages -->\n", ""))
        code, out, _ = run("check-doc", doc, "--config", cfg)
        self.assertEqual(code, 0, out)


class Docs(unittest.TestCase):
    def test_module_docstring_lists_every_subcommand(self):
        doc = ast.get_docstring(ast.parse(FACTORY.read_text()))
        for cmd in ("validate", "render", "check-doc", "plan", "scorecard", "garden", "migrate", "preflight", "derive"):
            self.assertIn(f"factory {cmd}", doc)

    def test_docstring_flags_exist_on_the_parser(self):
        doc = ast.get_docstring(ast.parse(FACTORY.read_text()))
        for line in doc.splitlines():
            m = re.match(r"\s*factory (\S+)", line)
            if not m:
                continue
            _, help_text, _ = run(m.group(1), "--help")
            for flag in re.findall(r"--[a-z-]+", line):
                self.assertRegex(help_text, re.escape(flag) + r"\b", f"{line.strip()}: {flag}")


if __name__ == "__main__":
    unittest.main()
