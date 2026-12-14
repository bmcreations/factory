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


class PlanConstraints(unittest.TestCase):
    """`plan --constraints` attaches constraints to marked stages; with no file nothing changes."""

    EVENTS = [("beta-tz-names", "2026-01-01", "src/beta/**"),
              ("alpha-cache-keys", "2026-01-02", "src/alpha/**"),
              ("shared-ids", "2026-01-03", "src/shared/ids/**"),
              ("beta-report-dates", "2026-01-04", "src/beta/reports/**")]

    def setUp(self):
        import yaml
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        data = yaml.safe_load(DEFAULT.read_text())
        data["repos"] = [{"id": f"{p}-app", "path": p, "base_branch": "main", "kind": "app", "platform": p}
                         for p in ("alpha", "beta")]
        data["platforms"] = {"order": ["alpha", "beta"],
                             "paths": {"alpha": ["src/alpha/**", "src/shared/**"],
                                       "beta": ["src/beta/**", "src/shared/**"]}}
        next(s for s in data["stages"] if s["id"] == "implement")["per_platform"] = True
        data["limits"]["constraints"]["per_brief"] = 2
        self.data = data
        self.cfg = self.root / "factory.yml"
        self.cfg.write_text(yaml.safe_dump(data, sort_keys=False))
        self.file = self.root / "constraints.jsonl"
        self.write_events(self.EVENTS)

    def write_events(self, rows, extra=()):
        self.file.write_text("".join(json.dumps(
            {"v": 1, "kind": "constraint", "id": cid, "ts": f"{day}T00:00:00+00:00", "by": "tester",
             "text": f"Rule for {cid}.", "paths": [glob], "source": {"type": "run", "seq": 1}}) + "\n"
            for cid, day, glob in rows) + "".join(json.dumps(e) + "\n" for e in extra))

    def plan(self, *args, cfg=None, cwd=None):
        return run("plan", "--config", cfg or self.cfg, *args, cwd=cwd)

    def board(self, *args):
        out_path = self.root / "board.json"
        code, out, err = self.plan(*args, "--board-file", out_path)
        self.assertEqual(code, 0, err)
        return out, {t["key"]: t for t in json.loads(out_path.read_text())}

    def cline(self, out):
        return [l for l in lines(out) if l.startswith("constraints")]

    def test_the_spec_example(self):
        import hashlib
        code, out, err = self.plan("--ask", "plan-or-spec", "--platforms", "alpha,beta", cwd=self.root)
        self.assertEqual(code, 0, err)
        sha = hashlib.sha256(self.file.read_bytes()).hexdigest()[:12]
        self.assertEqual(self.cline(out), [
            "constraints: spec beta-report-dates, shared-ids",
            "constraints-more: spec alpha-cache-keys, beta-tz-names",
            "constraints: implement-alpha shared-ids, alpha-cache-keys",
            "constraints: implement-beta beta-report-dates, shared-ids",
            "constraints-more: implement-beta beta-tz-names",
            f"constraints-file: constraints.jsonl {sha}",
        ])

    def test_board_entries_carry_text_paths_and_the_cut_ids(self):
        out, tasks = self.board("--ask", "plan-or-spec", "--platforms", "alpha,beta")
        self.assertNotIn("spec", tasks)  # plan_task: false: lines only
        self.assertEqual(tasks["implement-alpha"]["constraints"], [
            {"id": "shared-ids", "text": "Rule for shared-ids.", "paths": ["src/shared/ids/**"]},
            {"id": "alpha-cache-keys", "text": "Rule for alpha-cache-keys.", "paths": ["src/alpha/**"]}])
        self.assertNotIn("constraints_more", tasks["implement-alpha"])
        self.assertEqual(tasks["implement-beta"]["constraints_more"], ["beta-tz-names"])
        unmarked = [k for k in tasks if not k.startswith("implement")]
        self.assertTrue(unmarked)
        for key in unmarked:  # unmarked stages get none
            self.assertNotIn("constraints", tasks[key])

    def test_at_the_cap_there_is_no_more_line(self):
        self.write_events(self.EVENTS[:2])
        code, out, _ = self.plan("--ask", "change")
        self.assertEqual(code, 0)
        self.assertEqual(self.cline(out)[0], "constraints: implement alpha-cache-keys, beta-tz-names")
        self.assertFalse(any(l.startswith("constraints-more") for l in self.cline(out)))

    def test_touch_narrows_and_a_retired_constraint_is_left_out(self):
        retire = {"v": 1, "kind": "retire", "id": "beta-report-dates", "ts": "2026-02-01T00:00:00+00:00",
                  "by": "tester", "reason": "moved"}
        self.write_events(self.EVENTS, extra=[retire])
        code, out, _ = self.plan("--ask", "change", "--touch", "src/beta/reports/a.py")
        self.assertEqual(code, 0)
        self.assertEqual(self.cline(out)[0], "constraints: implement beta-tz-names")
        code, out, _ = self.plan("--ask", "change", "--touch", "docs/x.md")
        self.assertEqual([l for l in self.cline(out) if not l.startswith("constraints-file")], [])
        self.assertEqual(len(self.cline(out)), 1)

    def test_no_file_leaves_text_and_board_byte_identical(self):
        import yaml
        plain = dict(self.data)
        plain["stages"] = [{k: v for k, v in s.items() if k != "constraints"} for s in self.data["stages"]]
        plain["limits"] = {k: v for k, v in self.data["limits"].items() if k != "constraints"}
        unmarked = self.root / "plain" / "factory.yml"
        unmarked.parent.mkdir()
        unmarked.write_text(yaml.safe_dump(plain, sort_keys=False))
        self.file.unlink()
        for ask in ("plan-or-spec", "change"):
            a, b = self.root / "a.json", self.root / "b.json"
            args = ("--ask", ask, "--platforms", "alpha,beta", "--fact", "behavior_change=true")
            code, marked_out, err = run("plan", "--config", self.cfg, *args, "--board-file", a)
            self.assertEqual(code, 0, err)
            code, plain_out, err = run("plan", "--config", unmarked, *args, "--board-file", b)
            self.assertEqual(code, 0, err)
            self.assertEqual(marked_out, plain_out)
            self.assertEqual(a.read_bytes(), b.read_bytes())
        for cfg in (DEFAULT, MULTI):
            self.assertFalse((cfg.parent / "constraints.jsonl").exists())
            code, out, _ = run("plan", "--config", cfg, "--ask", "plan-or-spec")
            self.assertEqual(code, 0)
            self.assertNotIn("constraints", out)

    def test_bad_inputs_exit_2_or_3(self):
        self.file.write_text("{oops\n")
        self.assertEqual(self.plan("--ask", "change")[0], 2)
        self.write_events([], extra=[{"v": 2, "kind": "constraint"}])
        self.assertEqual(self.plan("--ask", "change")[0], 3)
        self.write_events(self.EVENTS)
        self.assertEqual(self.plan("--ask", "change", "--constraints", self.root / "missing.jsonl")[0], 2)
        self.assertEqual(self.plan("--ask", "change", "--touch", "/abs/x")[0], 2)
        self.assertEqual(self.plan("--ask", "change", "--touch", "../x")[0], 2)

    def test_a_named_file_overrides_the_one_beside_the_config(self):
        other = self.root / "other.jsonl"
        other.write_text(self.file.read_text().splitlines()[0] + "\n")
        code, out, _ = self.plan("--ask", "change", "--constraints", other)
        self.assertEqual(code, 0)
        self.assertEqual(self.cline(out)[0], "constraints: implement beta-tz-names")
