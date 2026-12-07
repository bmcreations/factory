import re
import tempfile
import unittest
from pathlib import Path

from tests.helpers import FIXTURES, run

CONFIG = FIXTURES / "multi.yml"
GOLDEN = (FIXTURES / "doc-marked.md").read_text()
MARKER = re.compile(r"^<!-- /?factory:[a-z-]+ -->\n", re.M)


def strip_bodies(text: str) -> str:
    """The doc with every marked block emptied."""
    return re.sub(r"(<!-- factory:([a-z-]+) -->\n).*?(<!-- /factory:\2 -->)", r"\1\3", text, flags=re.S)


def strip_markers(text: str) -> str:
    """The doc as it reads before markers are added."""
    return MARKER.sub("", text)


class Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def doc(self, text: str) -> Path:
        path = self.dir / "doc.md"
        path.write_text(text)
        return path


class Render(Tmp):
    def test_write_fills_empty_blocks_to_the_golden_doc(self):
        path = self.doc(strip_bodies(GOLDEN))
        code, out, _ = run("render", path, "--config", CONFIG, "--write")
        self.assertEqual(code, 0)
        self.assertIn("rewrote 5 block(s)", out)
        self.assertEqual(path.read_text(), GOLDEN)

    def test_write_twice_is_a_no_op(self):
        path = self.doc(GOLDEN)
        code, out, _ = run("render", path, "--config", CONFIG, "--write")
        self.assertEqual((code, path.read_text()), (0, GOLDEN))
        self.assertIn("unchanged", out)

    def test_check_passes_on_the_golden_doc(self):
        code, _, _ = run("render", self.doc(GOLDEN), "--config", CONFIG, "--check")
        self.assertEqual(code, 0)

    def test_check_prints_a_unified_diff_for_a_stale_block(self):
        stale = GOLDEN.replace("| land | Drive CI to merge |", "| land | Merge it |")
        code, out, _ = run("render", self.doc(stale), "--config", CONFIG, "--check")
        self.assertEqual(code, 1)
        self.assertIn("block stages: differs", out)
        self.assertIn("-| land | Merge it | implementing worker |", out)
        self.assertIn("+| land | Drive CI to merge | implementing worker |", out)

    def test_text_outside_blocks_is_untouched(self):
        edited = GOLDEN.replace("Tables between", "Hand-written: tables between")
        path = self.doc(strip_bodies(edited))
        run("render", path, "--config", CONFIG, "--write")
        self.assertEqual(path.read_text(), edited)

    def test_no_markers_is_a_finding(self):
        code, _, err = run("render", self.doc("# plain\n"), "--config", CONFIG, "--check")
        self.assertEqual(code, 1)
        self.assertIn("no <!-- factory:ID --> markers", err)

    def test_unknown_block_unclosed_block_and_duplicate(self):
        for text, msg in [
            ("<!-- factory:nope -->\n<!-- /factory:nope -->\n", "unknown block 'nope'"),
            ("<!-- factory:asks -->\nx\n", "never closed"),
            ("<!-- factory:asks -->\n<!-- /factory:asks -->\n<!-- factory:asks -->\n<!-- /factory:asks -->\n", "appears twice"),
            ("<!-- /factory:asks -->\n", "no matching opener"),
        ]:
            with self.subTest(msg):
                code, _, err = run("render", self.doc(text), "--config", CONFIG, "--check")
                self.assertEqual(code, 1)
                self.assertIn(msg, err)

    def test_render_needs_a_mode(self):
        code, _, _ = run("render", self.doc(GOLDEN), "--config", CONFIG)
        self.assertEqual(code, 2)

    def test_invalid_config_is_refused(self):
        code, _, err = run("render", self.doc(GOLDEN), "--config", FIXTURES / "bad-schema.yml", "--check")
        self.assertEqual(code, 1)
        self.assertIn("does not validate", err)

    def test_unsupported_config_version(self):
        code, _, _ = run("render", self.doc(GOLDEN), "--config", FIXTURES / "bad-version.yml", "--check")
        self.assertEqual(code, 3)


class CheckDoc(Tmp):
    def test_marked_doc_passes(self):
        code, out, _ = run("check-doc", self.doc(GOLDEN), "--config", CONFIG)
        self.assertEqual(code, 0)
        self.assertIn("blocks: ok", out)
        self.assertIn("gates: ok (2)", out)
        self.assertIn("hotspots: ok (2)", out)

    def test_marked_doc_with_a_stale_block_fails_with_a_diff(self):
        code, out, _ = run("check-doc", self.doc(GOLDEN.replace("| parity | Did it land on both |", "| parity | x |")), "--config", CONFIG)
        self.assertEqual(code, 1)
        self.assertIn("block stages: differs", out)

    def test_marked_doc_checks_gates_and_hotspots_outside_blocks(self):
        text = GOLDEN.replace("- hotspot findings\n", "").replace("Codec", "Encoder")
        path = self.doc(text)
        code, out, _ = run("check-doc", path, "--config", CONFIG)
        self.assertEqual(code, 1)
        self.assertIn(f"gates: {path} 1 bullets, factory.yml 2 gates", out)
        self.assertIn('hotspots: "Codec" not found in the Hotspots paragraph', out)

    def test_unmarked_doc_without_the_flag_is_refused(self):
        code, _, err = run("check-doc", self.doc(strip_markers(GOLDEN)), "--config", CONFIG)
        self.assertEqual(code, 1)
        self.assertIn("use --unmarked", err)

    def test_human_gates_heading_is_read_like_human_checkpoints(self):
        text = strip_markers(GOLDEN).replace("## Human checkpoints", "## Human gates")
        code, out, _ = run("check-doc", self.doc(text), "--config", CONFIG, "--unmarked")
        self.assertEqual(code, 0, out)
        self.assertIn("gates: ok (2)", out)

    def test_unmarked_doc_that_matches_passes(self):
        code, out, _ = run("check-doc", self.doc(strip_markers(GOLDEN)), "--config", CONFIG, "--unmarked")
        self.assertEqual(code, 0)
        for line in ("stages: ok (11)", "asks: ok (4)", "triggers: ok (6)", "skip: ok (3)", "gates: ok (2)", "hotspots: ok (2)"):
            self.assertIn(line, out)

    def test_unmarked_doc_reports_each_drift_by_section(self):
        text = strip_markers(GOLDEN)
        text = text.replace("| finalize spec | Reconcile the spec with what landed | task owner |\n", "")
        text = text.replace("| Did X land on both? | parity |\n", "")
        text = text.replace("- **research** is optional and never gates anything.\n", "")
        path = self.doc(text)
        code, out, _ = run("check-doc", path, "--config", CONFIG, "--unmarked")
        self.assertEqual(code, 1)
        self.assertIn(f"stages: {path} 10, factory.yml 11", out)
        self.assertIn(f"- finalize spec  factory.yml, missing from {path}", out)
        self.assertIn(f"asks: {path} 3, factory.yml 4", out)
        self.assertIn(f"skip: {path} 2, factory.yml 3", out)
        self.assertIn("triggers: ok (6)", out)

    def test_unmarked_doc_names_the_doc_line_of_an_extra_stage(self):
        text = strip_markers(GOLDEN).replace("| start | Classify the ask |", "| triage | Scope it | orchestrator |\n| start | Classify the ask |")
        code, out, _ = run("check-doc", self.doc(text), "--config", CONFIG, "--unmarked")
        self.assertEqual(code, 1)
        self.assertRegex(out, r"- triage  \S+doc\.md:\d+, missing from factory\.yml")

    def test_a_hotspot_name_that_wraps_mid_name_still_matches(self):
        # "Parser and printer" is split across a line break in the paragraph.
        text = strip_markers(GOLDEN).replace("Parser and printer, and the\nCodec.", "Parser and\nprinter, and the\nCodec.")
        code, out, _ = run("check-doc", self.doc(text), "--config", CONFIG, "--unmarked")
        self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
