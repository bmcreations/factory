import json
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.helpers import FIXTURES, run

POLICY = FIXTURES / "ramp-policy.yml"


class Card(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.state = Path(self._dir.name) / "state"

    def sc(self, *args, policy=POLICY):
        pol = ("--policy", policy) if policy else ()
        return run("scorecard", *pol, "--state-dir", self.state, *args)

    def rec(self, task, fix=0, first="pass", findings=0, worst="none", *extra, policy=POLICY):
        return self.sc("record", "--task", task, "--first-run", first, "--fix-rounds", str(fix),
                       "--findings", str(findings), "--worst", worst, *extra, policy=policy)

    def status(self, policy=POLICY):
        code, out, _ = self.sc("status", "--json", policy=policy)
        self.assertEqual(code, 0)
        return json.loads(out)

    def log(self):
        return yaml.safe_load((self.state / "ramp-log.yml").read_text())


class Counters(Card):
    def test_empty_state_reports_step_zero(self):
        code, out, _ = self.sc("status")
        self.assertEqual(code, 0)
        self.assertIn("step: 0", out)
        self.assertFalse(self.state.exists())

    def test_clean_streak_counts_trailing_clean_records(self):
        self.rec("t1")
        self.rec("t2", findings=1, worst="nit")
        self.assertEqual(self.status()["clean_streak"], 2)
        self.rec("t3", fix=1)
        self.assertEqual(self.status()["clean_streak"], 0)
        self.rec("t4")
        self.assertEqual(self.status()["clean_streak"], 1)

    def test_a_finding_above_the_policy_severity_is_not_clean(self):
        self.rec("t1")
        self.rec("t2", findings=1, worst="major")
        self.assertEqual(self.status()["clean_streak"], 0)

    def test_first_run_failure_is_not_clean(self):
        self.rec("t1", first="fail")
        self.assertEqual(self.status()["clean_streak"], 0)

    def test_override_breaks_the_streak_by_default(self):
        self.rec("t1")
        self.rec("t2", 0, "pass", 0, "none", "--overridden")
        self.assertEqual(self.status()["clean_streak"], 0)

    def test_override_can_be_allowed_by_policy(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text(POLICY.read_text().replace("override_breaks_streak: true", "override_breaks_streak: false"))
        self.rec("t1", policy=pol)
        self.rec("t2", 0, "pass", 0, "none", "--overridden", policy=pol)
        self.assertEqual(self.status(pol)["clean_streak"], 2)

    def test_no_policy_shows_counters_only(self):
        code, out, _ = self.rec("t1", policy=None)
        self.assertEqual(code, 0)
        self.assertIn("no --policy", out)
        self.assertEqual(self.status(policy=None)["records"], 1)


class Transitions(Card):
    def test_promote_is_refused_until_eligible(self):
        self.rec("t1")
        code, _, err = self.sc("promote", "--approved-by", "someone")
        self.assertEqual(code, 1)
        self.assertIn("not eligible", err)

    def test_promote_needs_a_human_by_default(self):
        self.rec("t1")
        self.rec("t2")
        self.assertTrue(self.status()["promote_eligible"])
        code, _, err = self.sc("promote")
        self.assertEqual(code, 1)
        self.assertIn("--approved-by", err)
        self.assertEqual(self.status()["step"], 0)

    def test_promote_moves_the_step_and_resets_the_counters(self):
        self.rec("t1")
        self.rec("t2")
        code, out, _ = self.sc("promote", "--approved-by", "someone")
        self.assertEqual(code, 0)
        self.assertIn("step: 0 -> 1 (step-b), by someone", out)
        state = self.status()
        self.assertEqual((state["step"], state["records"], state["clean_streak"]), (1, 0, 0))
        self.assertEqual(self.log()[-1]["by"], "someone")

    def test_cannot_promote_past_the_last_step(self):
        for step_records in (("a1", "a2"), ("b1", "b2")):
            for t in step_records:
                self.rec(t)
            self.assertEqual(self.sc("promote", "--approved-by", "x")[0], 0)
        self.rec("c1")
        self.rec("c2")
        self.assertFalse(self.status()["promote_eligible"])

    def test_demote_applies_on_record_when_the_policy_allows(self):
        self.rec("t1")
        self.rec("t2")
        self.sc("promote", "--approved-by", "x")
        self.rec("t3", fix=1)
        code, out, _ = self.rec("t4", fix=2)
        self.assertEqual(code, 0)
        self.assertIn("step: 1 -> 0 (step-a), by factory", out)
        self.assertEqual(self.status()["step"], 0)

    def test_demote_stops_at_min_step(self):
        self.rec("t1", fix=1)
        self.rec("t2", fix=1)
        state = self.status()
        self.assertEqual(state["step"], 0)
        self.assertFalse(state["demote_eligible"])

    def test_min_step_is_a_floor_above_zero(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text(POLICY.read_text().replace("min_step: 0", "min_step: 1"))
        self.sc("init", "--step", "1", policy=pol)
        self.rec("t1", fix=1, policy=pol)
        self.rec("t2", fix=1, policy=pol)
        self.assertEqual(self.status(pol)["step"], 1)

    def test_demote_waiting_for_a_human(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text(POLICY.read_text().replace("fix_rounds_at_least: 1, needs_human: false}", "fix_rounds_at_least: 1, needs_human: true}"))
        self.sc("init", "--step", "2", policy=pol)
        self.rec("t1", fix=1, policy=pol)
        self.rec("t2", fix=1, policy=pol)
        state = self.status(pol)
        self.assertEqual((state["step"], state["demote_eligible"]), (2, True))
        self.assertEqual(self.sc("demote", policy=pol)[0], 1)
        self.assertEqual(self.sc("demote", "--approved-by", "x", policy=pol)[0], 0)
        self.assertEqual(self.status(pol)["step"], 1)

    def test_promote_without_a_policy_is_a_usage_error(self):
        code, _, err = self.sc("promote", policy=None)
        self.assertEqual(code, 2)
        self.assertIn("needs --policy", err)


class Amend(Card):
    def test_amend_appends_and_changes_the_derived_streak(self):
        self.rec("t1")
        self.rec("t2")
        self.assertEqual(self.status()["clean_streak"], 2)
        before = (self.state / "ramp-log.yml").read_text()
        code, _, _ = self.sc("amend", "3", "--set", "overridden=true", "--reason", "human reworked it")
        self.assertEqual(code, 0)
        after = (self.state / "ramp-log.yml").read_text()
        self.assertTrue(after.startswith(before))  # append-only
        self.assertEqual(self.status()["clean_streak"], 0)
        self.assertEqual(self.log()[-1]["kind"], "amend")

    def test_amend_rejects_a_non_record_unknown_field_and_inconsistent_pair(self):
        self.rec("t1")
        self.assertEqual(self.sc("amend", "1", "--set", "note=x", "--reason", "r")[0], 2)  # seq 1 is the init step
        self.assertEqual(self.sc("amend", "2", "--set", "task=x", "--reason", "r")[0], 2)
        self.assertEqual(self.sc("amend", "2", "--set", "findings=2", "--reason", "r")[0], 2)  # worst still none


class PolicySchema(unittest.TestCase):
    def test_schema_is_a_valid_draft_2020_12_schema(self):
        from jsonschema import Draft202012Validator
        schema = json.loads((Path(__file__).resolve().parent.parent / "schema" / "ramp-policy.v1.schema.json").read_text())
        Draft202012Validator.check_schema(schema)


class Rejections(Card):
    def test_duplicate_task_is_refused(self):
        self.rec("t1")
        code, _, err = self.rec("t1")
        self.assertEqual(code, 2)
        self.assertIn("already recorded", err)

    def test_findings_and_worst_must_agree(self):
        self.assertEqual(self.rec("t1", findings=2, worst="none")[0], 2)
        self.assertEqual(self.rec("t1", findings=0, worst="nit")[0], 2)

    def test_hand_edited_log_is_refused(self):
        self.rec("t1")
        log = self.state / "ramp-log.yml"
        log.write_text(log.read_text().replace('"seq": 2', '"seq": 7'))
        code, _, err = self.sc("status")
        self.assertEqual(code, 2)
        self.assertIn("edited by hand", err)

    def test_bad_policy_is_refused_with_its_path(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text("version: 1\nsteps: []\n")
        code, _, err = self.sc("status", policy=pol)
        self.assertEqual(code, 2)
        self.assertIn("not a valid ramp policy", err)

    def test_policy_must_state_every_threshold_and_who_approves(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text("version: 1\nsteps: [a, b]\npromote: {streak: 2}\ndemote: {streak: 1, fix_rounds_at_least: 1}\n")
        code, _, err = self.sc("status", policy=pol)
        self.assertEqual(code, 2)
        self.assertIn("needs_human", err)
        self.assertIn("worst_at_most", err)

    def test_unsupported_policy_version(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text("version: 2\nsteps: [a]\n")
        self.assertEqual(self.sc("status", policy=pol)[0], 3)

    def test_init_twice_is_refused(self):
        self.assertEqual(self.sc("init")[0], 0)
        self.assertEqual(self.sc("init")[0], 2)

    def test_state_dir_env_var(self):
        code, _, _ = run("scorecard", "record", "--task", "t1", "--first-run", "pass", "--fix-rounds", "0",
                         env={"FACTORY_STATE_DIR": str(self.state)})
        self.assertEqual(code, 0)
        self.assertTrue((self.state / "ramp-log.yml").exists())


if __name__ == "__main__":
    unittest.main()


class StartStep(Card):
    """A policy's start_step (else min_step) decides where a fresh log starts."""

    def policy(self, **over):
        d = yaml.safe_load(POLICY.read_text())
        d.update(over)
        p = Path(self._dir.name) / "p.yml"
        p.write_text(yaml.safe_dump(d))
        return p

    def test_status_before_any_state_uses_start_step(self):
        self.assertEqual(self.status(policy=self.policy(start_step=2))["step"], 2)

    def test_min_step_is_the_default_start(self):
        self.assertEqual(self.status(policy=self.policy(min_step=1))["step"], 1)

    def test_record_and_init_start_at_it(self):
        pol = self.policy(start_step=1)
        self.assertEqual(self.rec("t1", policy=pol)[0], 0)
        self.assertEqual(self.status(policy=pol)["step"], 1)
        self.state = Path(self._dir.name) / "state2"
        self.assertEqual(self.sc("init", policy=pol)[0], 0)
        self.assertEqual(self.status(policy=pol)["step"], 1)

    def test_promote_on_fresh_state_starts_at_start_step(self):
        pol = self.policy(start_step=1)
        self.sc("promote", "--approved-by", "x", policy=pol)
        self.sc("demote", "--approved-by", "x", policy=pol)
        self.assertEqual(self.status(policy=pol)["step"], 1)

    def test_init_below_min_step_is_refused(self):
        code, _, err = self.sc("init", "--step", "0", policy=self.policy(min_step=1))
        self.assertEqual(code, 2)
        self.assertIn("min_step", err)

    def test_start_step_must_fit_the_policy(self):
        self.assertEqual(self.sc("status", policy=self.policy(start_step=9))[0], 2)
        self.assertEqual(self.sc("status", policy=self.policy(min_step=2, start_step=0))[0], 2)
