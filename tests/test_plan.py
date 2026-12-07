import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import DEFAULT, FIXTURES, run

MULTI = FIXTURES / "multi.yml"


def lines(out: str) -> list[str]:
    return out.strip().split("\n")


class PlanS1(unittest.TestCase):
    """A small change on one platform: the review skip shows up on the stage line."""

    def test_default_file_copy_change(self):
        code, out, _ = run(
            "plan", "--config", DEFAULT, "--ask", "change",
            "--fact", "behavior_change=true", "--fact", "copy_flag_or_config_only=true",
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            [l for l in lines(out) if l.startswith("stage:")],
            [
                "stage: start → implement",
                "stage: implement → verify",
                "stage: verify → open PR (review skipped: copy, flag or config only)",
                "stage: open PR → land",
            ],
        )

    def test_same_change_without_the_skip_fact_keeps_review(self):
        code, out, _ = run("plan", "--config", DEFAULT, "--ask", "change", "--fact", "behavior_change=true")
        self.assertEqual(code, 0)
        self.assertIn("stage: verify → review", out)
        self.assertNotIn("skipped", out)

    def test_two_platform_fixture_one_platform_task(self):
        code, out, _ = run(
            "plan", "--config", MULTI, "--ask", "one-repo-change", "--platforms", "beta",
            "--fact", "behavior_change=true", "--fact", "copy_flag_or_config_only=true",
            "--fact", "touches_hotspot=false",
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            lines(out),
            [
                "stage: start → implement",
                "stage: implement → verify",
                "stage: verify → open PR (review skipped: copy, flag or config only)",
                "stage: open PR → land",
                "tasks: implement beta implementer.first; verify, open-pr, land on beta",
            ],
        )


class PlanS2(unittest.TestCase):
    """Both platforms, a hotspot, from a written spec."""

    ARGS = (
        "plan", "--config", MULTI, "--ask", "plan-or-spec", "--platforms", "alpha,beta",
        "--fact", "behavior_change=true", "--fact", "on_both_platforms=true",
        "--fact", "touches_hotspot=true", "--fact", "from_written_spec=true",
    )

    def test_stage_lines_gates_and_tasks(self):
        code, out, _ = run(*self.ARGS)
        self.assertEqual(code, 0)
        self.assertEqual(
            lines(out),
            [
                "stage: start → spec",
                "stage: spec → implement",
                "stage: implement → verify",
                "stage: verify → parity",
                "stage: parity → hotspot-check",
                "stage: hotspot-check → review",
                "stage: review → open PR",
                "stage: open PR → land",
                "stage: land → finalize spec",
                "gates: spec-approval (after spec), hotspot-findings (on finding in hotspot-check)",
                "tasks: implement alpha implementer.first; implement beta implementer.port; "
                "verify, hotspot-check, review, open-pr, land per platform; parity, finalize-spec once",
            ],
        )

    def test_platform_order_follows_the_config_not_the_flag(self):
        code, out, _ = run(*self.ARGS[:6], "beta,alpha", *self.ARGS[7:])
        self.assertEqual(code, 0)
        self.assertIn("implement alpha implementer.first; implement beta implementer.port", out)

    def test_board_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp, "board.json")
            code, _, _ = run(*self.ARGS, "--board-file", out_path)
            self.assertEqual(code, 0)
            tasks = json.loads(out_path.read_text())
        by_key = {t["key"]: t for t in tasks}
        self.assertEqual(
            list(by_key),
            ["implement-alpha", "implement-beta", "verify-alpha", "verify-beta", "parity",
             "hotspot-check-alpha", "hotspot-check-beta", "review-alpha", "review-beta",
             "open-pr-alpha", "open-pr-beta", "land-alpha", "land-beta", "finalize-spec"],
        )
        self.assertEqual(
            by_key["implement-beta"]["labels"],
            {"step": "implement", "slice": "none", "role": "implementer.port", "platform": "beta"},
        )
        self.assertEqual(by_key["verify-beta"]["needs"], ["implement-beta"])
        self.assertEqual(by_key["parity"]["needs"], ["verify-alpha", "verify-beta"])
        self.assertEqual(by_key["review-alpha"]["needs"], ["verify-alpha", "hotspot-check-alpha"])
        self.assertNotIn("platform", by_key["parity"]["labels"])


class PlanS3(unittest.TestCase):
    def test_a_question_about_landing_goes_straight_to_parity(self):
        code, out, _ = run("plan", "--config", MULTI, "--ask", "did-it-land")
        self.assertEqual(code, 0)
        self.assertEqual(lines(out), ["stage: start → parity", "tasks: parity once"])


class PlanErrors(unittest.TestCase):
    def test_unknown_ask_is_a_usage_error(self):
        code, _, err = run("plan", "--config", MULTI, "--ask", "nope")
        self.assertEqual(code, 2)
        self.assertIn("unknown ask", err)

    def test_undeclared_fact_is_a_usage_error(self):
        code, _, err = run("plan", "--config", MULTI, "--ask", "question", "--fact", "nope=true")
        self.assertEqual(code, 2)
        self.assertIn("not declared under facts", err)

    def test_malformed_fact_is_a_usage_error(self):
        code, _, _ = run("plan", "--config", MULTI, "--ask", "question", "--fact", "behavior_change=maybe")
        self.assertEqual(code, 2)

    def test_unknown_platform_is_a_usage_error(self):
        code, _, err = run("plan", "--config", MULTI, "--ask", "question", "--platforms", "gamma")
        self.assertEqual(code, 2)
        self.assertIn("not in platforms.order", err)

    def test_invalid_config_is_a_finding(self):
        code, _, _ = run("plan", "--config", FIXTURES / "bad-semantic.yml", "--ask", "question")
        self.assertEqual(code, 1)

    def test_unsupported_version(self):
        code, _, _ = run("plan", "--config", FIXTURES / "bad-version.yml", "--ask", "question")
        self.assertEqual(code, 3)

    def test_missing_ask_flag(self):
        code, _, _ = run("plan", "--config", MULTI)
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
