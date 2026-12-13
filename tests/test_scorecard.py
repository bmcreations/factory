import hashlib
import os
import importlib.util
import json
import shutil
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

import yaml
from jsonschema import Draft202012Validator

from tests.helpers import DEFAULT, FACTORY, FIXTURES, REPO, _cli_main, run

_cli_main()  # puts lib/ on sys.path, so mock.patch can name factory.scorecard

POLICY = FIXTURES / "ramp-policy.yml"
LOG_SCHEMA = REPO / "schema" / "ramp-log.v1.schema.json"
V040 = FIXTURES / "ramp-v040"
PLUGIN_VERSION = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text())["version"]
ALL_ROLES = ("--role-model", "orchestrator=model-o", "--role-model", "spec.writer=model-s",
             "--role-model", "implementer.first=model-i", "--role-model", "reviewer.routine=model-r")


def log_validator():
    return Draft202012Validator(json.loads(LOG_SCHEMA.read_text()))


class Card(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.addCleanup(self.check_log_fits_schema)  # runs before the dir is removed
        self.state = Path(self._dir.name) / "state"

    def check_log_fits_schema(self):
        """Every event a test in this file leaves in the log fits ramp-log.v1.schema.json."""
        path = self.state / "ramp-log.yml"
        if not path.exists():
            return
        validator = log_validator()
        for ev in yaml.safe_load(path.read_text()) or []:
            errs = [f"{list(e.absolute_path)}: {e.message}" for e in validator.iter_errors(ev)]
            self.assertEqual(errs, [], f"event does not fit the schema: {ev}")

    def tmpdir(self, name):
        d = Path(self._dir.name) / name
        d.mkdir()
        return d

    def sc(self, *args, policy=POLICY, cwd=None):
        pol = ("--policy", policy) if policy else ()
        return run("scorecard", *pol, "--state-dir", self.state, *args, cwd=cwd)

    def rec(self, task, fix=0, first="pass", findings=0, worst="none", *extra, policy=POLICY, cwd=None):
        return self.sc("record", "--task", task, "--first-run", first, "--fix-rounds", str(fix),
                       "--findings", str(findings), "--worst", worst, *extra, policy=policy, cwd=cwd)

    def run_rec(self, task, *extra, stages="start,implement,verify", config=DEFAULT, policy=POLICY, cwd=None):
        cfg = ("--config", config) if config else ()
        st = ("--stages", stages) if stages else ()
        return self.sc("record", "--task", task, *cfg, *st, *extra, policy=policy, cwd=cwd)

    def last_record(self):
        return [e for e in self.log() if e["kind"] == "record"][-1]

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

    def test_policy_float_for_an_integer_key_exits_2(self):
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text(POLICY.read_text().replace("promote: {streak: 2,", "promote: {streak: 2.0,"))
        code, _, err = self.sc("init", "--step", "1", policy=pol)
        self.assertEqual(code, 2, err)
        self.assertIn("$.promote.streak: 2.0 is not of type 'integer'", err)
        self.assertFalse(self.state.exists())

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


def load_factory():
    loader = SourceFileLoader("factory_cli", str(FACTORY))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("factory_cli", loader))
    loader.exec_module(module)
    return module


class V040Log(Card):
    """A log written by v0.4.0 reads and counts as it did then."""

    def test_status_equals_what_v040_printed(self):
        shutil.copytree(V040, self.state)
        code, out, _ = self.sc("status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(out, (V040 / "status.json").read_text())

    def test_every_v040_event_fits_the_schema(self):
        validator = log_validator()
        events = yaml.safe_load((V040 / "ramp-log.yml").read_text())
        self.assertEqual({e["kind"] for e in events}, {"step", "record", "amend"})
        for ev in events:
            self.assertEqual(list(validator.iter_errors(ev)), [], ev)


class LogSchema(unittest.TestCase):
    def test_schema_is_a_valid_draft_2020_12_schema(self):
        Draft202012Validator.check_schema(json.loads(LOG_SCHEMA.read_text()))

    def test_append_refuses_an_event_that_does_not_fit(self):
        factory = load_factory()
        with tempfile.TemporaryDirectory() as d:
            ramp = factory.Ramp(Path(d))
            with self.assertRaises(factory.FactoryError) as cm:
                ramp.append({"kind": "record", "task": "t1"})  # the v0.4.0 keys are required
            self.assertIn("'first_run_pass' is a required property", str(cm.exception))
            with self.assertRaises(factory.FactoryError) as cm:
                ramp.append({"kind": "record", "task": "t1", "first_run_pass": True, "findings": 0,
                             "worst": "none", "fix_rounds": 0, "overridden": False, "status": "done"})
            self.assertIn("$.status", str(cm.exception))
            self.assertNotIn("not valid under any", str(cm.exception))
            self.assertFalse(ramp.log_path.exists())

    def test_improvement_events_fit(self):
        validator = log_validator()
        events = [
            {"seq": 31, "ts": "2026-12-07T00:00:00+00:00", "kind": "improvement", "project": "example",
             "stage": "verify", "finding": "stage/verify:fail_rate", "edit": "text",
             "hypothesis": {"metric": "stage/verify:fail_rate", "direction": "down", "target": 0.2, "min_runs": 10},
             "base_sha256": "a" * 64, "factory_version": "0.4.3", "by": "name"},
            {"seq": 34, "ts": "2026-12-07T00:00:00+00:00", "kind": "improvement-mark", "target": 31,
             "state": "applied", "applied_sha256": "b" * 64, "by": "name"},
            {"seq": 59, "ts": "2026-12-07T00:00:00+00:00", "kind": "improvement-mark", "target": 31,
             "state": "reverted", "by": "name",
             "verdict": {"verdict": "not confirmed", "baseline": {"k": 9, "n": 20}, "after": {"k": 2, "n": 11}}},
        ]
        for ev in events:
            self.assertEqual(list(validator.iter_errors(ev)), [], ev)


class Stamps(Card):
    def test_task_record_is_stamped(self):
        code, out, _ = self.rec("t1", 0, "pass", 0, "none", "--config", DEFAULT)
        self.assertEqual(code, 0)
        rec = self.last_record()
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(rec["project"], "example")
        self.assertEqual(rec["factory_sha256"], hashlib.sha256(DEFAULT.read_bytes()).hexdigest())
        self.assertEqual(rec["factory_version"], PLUGIN_VERSION)
        self.assertIn(f"factory.yml: {DEFAULT} {rec['factory_sha256'][:12]}", out)

    def test_task_record_finds_the_config_in_the_current_directory(self):
        cwd = self.tmpdir("proj")
        shutil.copy(DEFAULT, cwd / "factory.yml")
        self.assertEqual(self.rec("t1", cwd=cwd)[0], 0)
        self.assertEqual(self.last_record()["project"], "example")

    def test_task_record_with_no_config_in_reach_is_not_stamped(self):
        code, _, err = self.rec("t1", cwd=self.tmpdir("empty"))
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        rec = self.last_record()
        self.assertNotIn("project", rec)
        self.assertNotIn("factory_sha256", rec)
        self.assertEqual((rec["status"], rec["factory_version"]), ("completed", PLUGIN_VERSION))

    def test_task_record_beside_a_config_that_does_not_validate_warns_and_is_written(self):
        for i, name in enumerate(("bad-yaml.yml", "bad-version.yml", "bad-schema.yml", "bad-semantic.yml")):
            cwd = self.tmpdir(f"bad{i}")
            shutil.copy(FIXTURES / name, cwd / "factory.yml")
            code, _, err = self.rec(f"t{i}", cwd=cwd)
            self.assertEqual(code, 0, name)
            self.assertIn(str(cwd / "factory.yml"), err, name)
            self.assertNotIn("project", self.last_record(), name)
            self.assertNotIn("factory_sha256", self.last_record(), name)
        code, _, err = self.rec("t-explicit", 0, "pass", 0, "none", "--config", FIXTURES / "bad-schema.yml")
        self.assertEqual(code, 0)
        self.assertIn("bad-schema.yml", err)

    def test_an_explicit_config_that_cannot_be_read_exits_2(self):
        code, _, err = self.rec("t1", 0, "pass", 0, "none", "--config", Path(self._dir.name) / "nope.yml")
        self.assertEqual(code, 2)
        self.assertIn("nope.yml", err)
        self.assertFalse((self.state / "ramp-log.yml").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_explicit_config_that_exists_but_cannot_be_read_exits_2(self):
        cfg = self.tmpdir("locked") / "factory.yml"
        shutil.copyfile(DEFAULT, cfg)
        cfg.chmod(0)
        self.addCleanup(cfg.chmod, 0o644)
        code, _, err = self.rec("t1", 0, "pass", 0, "none", "--config", cfg)
        self.assertEqual(code, 2, err)
        self.assertIn("factory.yml", err)
        self.assertFalse((self.state / "ramp-log.yml").exists())

    def test_a_second_config_changes_the_hash_and_stdout_names_the_file(self):
        other = self.tmpdir("other") / "factory.yml"
        other.write_bytes(DEFAULT.read_bytes() + b"# edited\n")
        self.rec("t1", 0, "pass", 0, "none", "--config", DEFAULT)
        first = self.last_record()["factory_sha256"]
        code, out, _ = self.rec("t2", 0, "pass", 0, "none", "--config", other.parent)  # a directory works too
        self.assertEqual(code, 0)
        second = self.last_record()["factory_sha256"]
        self.assertNotEqual(first, second)
        self.assertEqual(second, hashlib.sha256(other.read_bytes()).hexdigest())
        self.assertIn(f"factory.yml: {other} {second[:12]}", out)

    def test_an_empty_task_id_is_refused_and_starts_no_log(self):
        for code, _, err in (self.rec(""), self.run_rec("", *ALL_ROLES)):
            self.assertEqual(code, 2, err)
            self.assertIn("--task", err)
            self.assertFalse((self.state / "ramp-log.yml").exists())
            self.assertFalse((self.state / "ramp-step.yml").exists())

    def test_a_run_record_and_a_task_record_cannot_share_an_id(self):
        self.assertEqual(self.run_rec("r1", *ALL_ROLES)[0], 0)
        code, _, err = self.rec("r1")
        self.assertEqual(code, 2)
        self.assertIn("already recorded", err)
        self.rec("t1")
        code, _, err = self.run_rec("t1", *ALL_ROLES)
        self.assertEqual(code, 2)
        self.assertIn("already recorded", err)


class StampFile(Card):
    """--stamp-file PATH stores basename -> sha256, never the contents or the directory."""

    def files(self, *names, text="secret text\n"):
        out = []
        for i, name in enumerate(names):
            d = self.tmpdir(f"d{i}")
            (d / name).write_text(text)
            out.append(d / name)
        return out

    def test_stores_the_sha256_under_the_basename(self):
        roster, skill = self.files("roster.md", "SKILL.md")
        code, out, err = self.rec("t1", 0, "pass", 0, "none", "--stamp-file", roster, "--stamp-file", skill)
        self.assertEqual(code, 0, err)
        digest = hashlib.sha256(roster.read_bytes()).hexdigest()
        self.assertEqual(self.last_record()["stamps"], {"roster.md": digest, "SKILL.md": digest})
        log = (self.state / "ramp-log.yml").read_text()
        self.assertNotIn("secret text", log)
        self.assertNotIn(str(roster.parent), log)
        self.assertIn(f"stamp: roster.md {digest[:12]}", out)

    def test_a_run_record_takes_it_too(self):
        roster, = self.files("roster.md")
        code, _, err = self.run_rec("r1", *ALL_ROLES, "--stamp-file", roster)
        self.assertEqual(code, 0, err)
        self.assertEqual(list(self.last_record()["stamps"]), ["roster.md"])

    def test_without_the_flag_there_is_no_field(self):
        self.assertEqual(self.rec("t1")[0], 0)
        self.assertNotIn("stamps", self.last_record())

    def refused(self, *paths, want):
        code, _, err = self.rec("t1", 0, "pass", 0, "none", *(a for p in paths for a in ("--stamp-file", p)))
        self.assertEqual(code, 2, err)
        self.assertIn(want, err)
        self.assertFalse((self.state / "ramp-log.yml").exists())

    def test_the_same_basename_twice_exits_2_and_writes_nothing(self):
        a, b = self.files("roster.md", "roster.md")
        self.refused(a, b, want="--stamp-file: two files named roster.md")

    def test_a_missing_file_exits_2_and_writes_nothing(self):
        missing = Path(self._dir.name) / "nope.md"
        self.refused(missing, want=f"--stamp-file {missing}: cannot read it")

    def test_a_directory_exits_2_and_writes_nothing(self):
        d = self.tmpdir("dir")
        self.refused(d, want=f"--stamp-file {d}: cannot read it")

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_unreadable_file_exits_2_and_writes_nothing(self):
        roster, = self.files("roster.md")
        roster.chmod(0)
        self.addCleanup(roster.chmod, 0o644)
        self.refused(roster, want=f"--stamp-file {roster}: cannot read it")

    def test_stamps_are_not_amendable(self):
        roster, = self.files("roster.md")
        self.rec("t1", 0, "pass", 0, "none", "--stamp-file", roster)
        before = (self.state / "ramp-log.yml").read_bytes()
        for item in ("stamps=x", "stamps.roster.md=" + "0" * 64):
            code, _, err = self.sc("amend", "2", "--set", item, "--reason", "r")
            self.assertEqual(code, 2, err)
            self.assertIn("amendable fields are", err)
        self.assertEqual((self.state / "ramp-log.yml").read_bytes(), before)


class RunRecords(Card):
    def test_a_run_record_stores_its_fields(self):
        code, _, _ = self.run_rec(
            "r1", "--skipped", "review", "--gate", "spec-approval=rejected", "--gate", "spec-approval=approved",
            "--loop", "verify=2", "--strike", "verify=1", "--wake", "implement=1", "--spec-changed", *ALL_ROLES,
            stages="start,spec,implement,verify,open-pr,land")
        self.assertEqual(code, 0)
        rec = self.last_record()
        self.assertEqual(rec["stages"], ["start", "spec", "implement", "verify", "open-pr", "land"])
        self.assertEqual(rec["stage_reached"], "land")
        self.assertEqual(rec["skipped"], ["review"])
        self.assertEqual(rec["gates"], {"spec-approval": ["rejected", "approved"]})
        self.assertEqual(rec["loops"], {"verify": 2})
        self.assertEqual(rec["strikes"], {"verify": 1})
        self.assertEqual(rec["wake_ups"], {"implement": 1})
        self.assertIs(rec["spec_changed"], True)
        self.assertEqual(rec["models"], {"orchestrator": "model-o", "spec.writer": "model-s",
                                         "implementer.first": "model-i", "reviewer.routine": "model-r"})
        self.assertEqual((rec["project"], rec["status"], rec["factory_version"]), ("example", "completed", PLUGIN_VERSION))
        self.assertEqual(rec["factory_sha256"], hashlib.sha256(DEFAULT.read_bytes()).hexdigest())
        self.assertNotIn("role", rec)
        self.assertNotIn("model", rec)

    def test_a_run_record_derives_fix_rounds_and_first_run_pass(self):
        self.run_rec("r1", "--loop", "verify=2", "--loop", "implement=1", *ALL_ROLES)
        rec = self.last_record()
        self.assertEqual((rec["fix_rounds"], rec["first_run_pass"]), (3, False))
        self.run_rec("r2", *ALL_ROLES)
        rec = self.last_record()
        self.assertEqual((rec["fix_rounds"], rec["first_run_pass"], rec["spec_changed"]), (0, True, False))
        self.run_rec("r3", "--status", "failed", *ALL_ROLES)
        self.assertEqual((self.last_record()["fix_rounds"], self.last_record()["first_run_pass"]), (0, False))

    def assert_refused(self, *args, cwd=None, msg=None):
        code, _, err = self.sc("record", "--task", "x", *args, cwd=cwd)
        self.assertEqual(code, 2, f"{args}: {err}")
        if msg:
            self.assertIn(msg, err, args)
        self.assertFalse((self.state / "ramp-log.yml").exists(), f"{args} wrote to the log")

    def test_usage_errors_exit_2_and_write_nothing(self):
        task = ("--first-run", "pass", "--fix-rounds", "0")
        run_ = ("--config", DEFAULT, "--stages", "start,implement,verify")
        for extra in (("--first-run", "pass"), ("--fix-rounds", "0"), ("--role", "implementer.first"), ("--model", "m")):
            self.assert_refused(*run_, *extra)
        for extra in (("--skipped", "review"), ("--spec-changed",), ("--gate", "spec-approval=approved"),
                      ("--loop", "verify=1"), ("--strike", "verify=1"), ("--wake", "verify=1"),
                      ("--role-model", "orchestrator=m"), ("--stage-lines", POLICY)):
            self.assert_refused(*task, *extra)
        self.assert_refused("--config", DEFAULT)  # neither --stages nor --first-run
        self.assert_refused("--first-run", "pass")  # --fix-rounds missing
        self.assert_refused("--fix-rounds", "0")  # --first-run missing
        self.assert_refused("--config", DEFAULT, "--stages", "start,nope", msg="nope")
        self.assert_refused("--config", DEFAULT, "--stages", "start,start")
        self.assert_refused("--config", DEFAULT, "--stages", "")
        self.assert_refused(*run_, "--gate", "nope=approved", msg="nope")
        self.assert_refused(*run_, "--role-model", "nope=m", msg="nope")
        self.assert_refused(*run_, "--role-model", "human=m", msg="human")
        self.assert_refused(*run_, "--skipped", "nope", msg="nope")
        self.assert_refused(*run_, "--loop", "review=1", msg="review")
        self.assert_refused(*run_, "--strike", "review=1", msg="review")
        self.assert_refused(*run_, "--wake", "review=1", msg="review")
        self.assert_refused("--config", DEFAULT, "--stages", "start,review", "--skipped", "review", msg="review")
        self.assert_refused("--stages", "start", cwd=self.tmpdir("empty"))
        self.assert_refused("--stages", "start", "--config", FIXTURES / "bad-schema.yml")
        self.assert_refused("--stages", "start", "--config", FIXTURES / "bad-semantic.yml")
        self.assert_refused("--stages", "start", "--config", FIXTURES / "bad-version.yml")
        for bad in (("--loop", "verify"), ("--loop", "verify=x"), ("--loop", "verify=0"), ("--loop", "=1"),
                    ("--gate", "spec-approval=maybe"), ("--gate", "spec-approval"), ("--role-model", "orchestrator"),
                    ("--role-model", "orchestrator="), ("--loop", "verify=1", "--loop", "verify=2")):
            self.assert_refused(*run_, *bad)
        self.assert_refused(*task, "--status", "done")

    def test_a_role_with_no_model_is_named_in_a_warning_and_the_record_is_written(self):
        code, _, err = self.run_rec("r1", "--role-model", "orchestrator=model-o", stages="start,implement,verify")
        self.assertEqual(code, 0)
        self.assertIn("implementer.first", err)
        self.assertNotIn("orchestrator", err)
        self.assertEqual(self.last_record()["models"], {"orchestrator": "model-o"})
        code, _, err = self.run_rec("r2", *ALL_ROLES)
        self.assertEqual(err, "")
        code, _, err = self.run_rec("r1", "--role-model", "orchestrator=model-o")  # r1 is taken
        self.assertEqual(code, 2)
        self.assertNotIn("implementer.first", err)

    def test_failed_and_aborted_record_on_both_shapes(self):
        for i, status in enumerate(("failed", "aborted")):
            self.assertEqual(self.rec(f"t{i}", 0, "pass", 0, "none", "--status", status)[0], 0)
            self.assertEqual(self.last_record()["status"], status)
            self.assertEqual(self.run_rec(f"r{i}", "--status", status, *ALL_ROLES)[0], 0)
            self.assertEqual(self.last_record()["status"], status)


class RampFilter(Card):
    def counters(self):
        s = self.status()
        return s["step"], s["records"], s["clean_streak"], s["bad_streak"]

    def test_run_records_leave_the_counters_alone_and_never_demote(self):
        self.rec("t1")
        self.rec("t2")
        self.assertEqual(self.sc("promote", "--approved-by", "x")[0], 0)
        self.rec("t3", fix=1)  # one bad record of the two the policy demotes on
        before = self.counters()
        self.assertEqual(before, (1, 1, 0, 1))
        for i in range(3):
            code, out, _ = self.run_rec(f"r{i}", "--loop", "verify=2", "--status", "failed", *ALL_ROLES)
            self.assertEqual(code, 0)
            self.assertNotIn("->", out)
        self.assertEqual(self.counters(), before)

    def test_a_failed_task_record_breaks_the_clean_streak(self):
        self.rec("t1")
        self.rec("t2")
        self.assertEqual(self.counters(), (0, 2, 2, 0))
        self.rec("t3", 0, "pass", 0, "none", "--status", "failed")
        self.assertEqual(self.counters(), (0, 3, 0, 0))

    def test_an_aborted_task_record_changes_no_counter(self):
        self.rec("t1")
        before = self.counters()
        code, _, err = self.rec("t2", 2, "fail", 0, "none", "--status", "aborted")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.last_record()["task"], self.last_record()["status"]), ("t2", "aborted"))
        self.assertEqual(self.counters(), before)

    def test_a_failed_task_record_is_bad_only_by_fix_rounds(self):
        self.rec("t1", 0, "pass", 0, "none", "--status", "failed")
        self.assertEqual(self.counters(), (0, 1, 0, 0))
        self.rec("t2", 1, "fail", 0, "none", "--status", "failed")
        self.assertEqual(self.counters(), (0, 2, 0, 1))


class AmendRuns(Card):
    def setUp(self):
        super().setUp()
        self.run_rec("r1", "--loop", "review=1", "--gate", "spec-approval=approved", "--wake", "implement=1",
                     *ALL_ROLES, stages="start,spec,implement,verify,review")
        self.seq = self.last_record()["seq"]

    def amend(self, *sets, seq=None):
        args = [x for s in sets for x in ("--set", s)]
        return self.sc("amend", str(seq or self.seq), *args, "--reason", "r")

    def last_set(self):
        return self.log()[-1]["set"]

    def test_loops_rewrites_fix_rounds_and_first_run_pass(self):
        self.assertEqual(self.amend("loops.verify=2")[0], 0)
        self.assertEqual(self.last_set(), {"loops": {"review": 1, "verify": 2}, "fix_rounds": 3, "first_run_pass": False})
        self.assertEqual(self.amend("loops.verify=0", "loops.review=0")[0], 0)
        self.assertEqual(self.last_set(), {"loops": {}, "fix_rounds": 0, "first_run_pass": True})

    def test_a_later_amend_builds_on_the_earlier_one(self):
        self.amend("loops.verify=1")
        self.amend("loops.implement=2")
        self.assertEqual(self.last_set()["loops"], {"review": 1, "verify": 1, "implement": 2})
        self.assertEqual(self.last_set()["fix_rounds"], 4)

    def test_zero_removes_a_count(self):
        self.assertEqual(self.amend("wake_ups.implement=0")[0], 0)
        self.assertEqual(self.last_set(), {"wake_ups": {}})

    def test_status_gates_and_models_apply(self):
        self.assertEqual(self.amend("status=failed")[0], 0)
        self.assertEqual(self.last_set(), {"status": "failed", "fix_rounds": 1, "first_run_pass": False})
        self.assertEqual(self.amend("gates.spec-approval=rejected,approved")[0], 0)
        self.assertEqual(self.last_set(), {"gates": {"spec-approval": ["rejected", "approved"]}})
        self.assertEqual(self.amend("models.orchestrator=model-x")[0], 0)
        self.assertEqual(self.last_set()["models"]["orchestrator"], "model-x")
        self.assertEqual(self.last_set()["models"]["implementer.first"], "model-i")

    def test_stages_skipped_and_spec_changed_apply(self):
        self.assertEqual(self.amend("stages=start,spec,implement,verify,review,open-pr")[0], 0)
        self.assertEqual(self.last_set(), {"stages": ["start", "spec", "implement", "verify", "review", "open-pr"],
                                           "stage_reached": "open-pr"})
        self.assertEqual(self.amend("skipped=land", "spec_changed=true")[0], 0)
        self.assertEqual(self.last_set(), {"skipped": ["land"], "spec_changed": True})

    def test_refusals(self):
        for s in ("project=x", "factory_sha256=" + "0" * 64, "factory_version=9.9.9", "stage_reached=start",
                  "fix_rounds=1", "first_run_pass=true", "role=implementer.first", "model=m",
                  "loops.land=1", "strikes.land=1", "wake_ups.land=1", "loops.verify=-1", "loops.verify=x",
                  "skipped=implement", "stages=start,spec,implement", "stages=", "stages=start,start",
                  "status=done", "gates.spec-approval=maybe", "gates.spec-approval=", "models.orchestrator=",
                  "spec_changed=yes", "loops=1", "models.human=x"):
            code, _, err = self.amend(s)
            self.assertEqual(code, 2, f"{s}: {err}")
        self.rec("t1")
        task_seq = self.last_record()["seq"]
        for s in ("stages=start", "skipped=review", "spec_changed=true", "loops.verify=1",
                  "gates.spec-approval=approved", "models.orchestrator=m", "project=x", "model=", "role="):
            code, _, err = self.amend(s, seq=task_seq)
            self.assertEqual(code, 2, f"{s}: {err}")

    def test_task_record_takes_status_role_and_model(self):
        self.rec("t1")
        seq = self.last_record()["seq"]
        self.assertEqual(self.status()["clean_streak"], 1)
        self.assertEqual(self.amend("status=failed", "role=implementer.first", "model=m", seq=seq)[0], 0)
        self.assertEqual(self.last_set(), {"status": "failed", "role": "implementer.first", "model": "m"})
        self.assertEqual(self.status()["clean_streak"], 0)
        self.assertEqual(self.amend("fix_rounds=2", "first_run_pass=false", seq=seq)[0], 0)  # as in v0.4.0
        self.assertEqual(self.last_set(), {"fix_rounds": 2, "first_run_pass": False})


class RecordHelp(unittest.TestCase):
    def test_spec_changed_help_matches_the_field(self):
        code, out, _ = run("scorecard", "record", "--help")
        self.assertEqual(code, 0)
        self.assertIn("edited after implementation started", " ".join(out.split()))


class TaskRole(Card):
    def test_role_is_stored_on_a_task_record(self):
        self.assertEqual(self.rec("t1", 0, "pass", 0, "none", "--role", "implementer.first", "--model", "m")[0], 0)
        self.assertEqual((self.last_record()["role"], self.last_record()["model"]), ("implementer.first", "m"))


class StageLines(Card):
    def lines(self, text):
        p = Path(self._dir.name) / "lines.txt"
        p.write_text(text)
        return p

    def from_lines(self, text, *extra, task="r1"):
        return self.run_rec(task, "--stage-lines", self.lines(text), *ALL_ROLES, *extra, stages=None)

    def test_reads_what_plan_prints(self):
        code, out, _ = run("plan", "--config", DEFAULT, "--ask", "change",
                           "--fact", "behavior_change=true", "--fact", "copy_flag_or_config_only=true")
        self.assertEqual(code, 0)
        self.assertEqual(self.from_lines(out)[0], 0)
        rec = self.last_record()
        self.assertEqual(rec["stages"], ["start", "implement", "verify", "open-pr", "land"])
        self.assertEqual(rec["skipped"], ["review"])
        self.assertEqual(rec["stage_reached"], "land")

    def test_reads_lines_copied_into_a_report(self):
        text = ("Goal: something\n"
                "- stage: start → spec\n"
                "- `stage: spec → implement`\n"
                "stage: implement -> verify [review skipped: copy, flag or config only]\n"
                "stage: verify → implement\n"
                "stage: implement → verify\n"
                "stage: verify → open PR\n"
                "Done: it works\n")
        self.assertEqual(self.from_lines(text, "--loop", "verify=1")[0], 0)
        rec = self.last_record()
        self.assertEqual(rec["stages"], ["start", "spec", "implement", "verify", "open-pr"])
        self.assertEqual(rec["skipped"], ["review"])
        self.assertEqual(rec["loops"], {"verify": 1})

    def test_reads_the_closing_form_and_several_skips(self):
        text = "stage: start → implement\nstage: implement (verify skipped: a, b; review skipped: c)\n"
        self.assertEqual(self.from_lines(text)[0], 0)
        rec = self.last_record()
        self.assertEqual(rec["stages"], ["start", "implement"])
        self.assertEqual(rec["skipped"], ["verify", "review"])

    def test_refusals(self):
        for text in ("stage: start → nowhere\n", "no stage lines here\n",
                     "stage: start → review\nstage: review → land (review skipped: x)\n",
                     "stage: start → spec → implement [verify skipped: no code] → review\n",
                     "stage: start → implement (verify skipped: no code\n"):
            code, _, err = self.from_lines(text)
            self.assertEqual(code, 2, f"{text!r}: {err}")
        code, _, _ = self.run_rec("r1", "--stage-lines", Path(self._dir.name) / "missing.txt", *ALL_ROLES, stages=None)
        self.assertEqual(code, 2)
        p = self.lines("stage: start → implement\n")
        self.assertEqual(self.run_rec("r1", "--stage-lines", p, *ALL_ROLES)[0], 2)  # with --stages
        self.assertEqual(self.run_rec("r1", "--stage-lines", p, "--skipped", "review", *ALL_ROLES, stages=None)[0], 2)
        for extra in (("--first-run", "pass", "--fix-rounds", "0"), ("--role", "orchestrator")):
            self.assertEqual(self.run_rec("r1", "--stage-lines", p, *extra, stages=None)[0], 2)
        self.assertFalse((self.state / "ramp-log.yml").exists())

    def test_a_note_that_names_no_skipped_stage_is_refused(self):
        for text in ("stage: implement → verify [copy_flag_or_config_only]\n",
                     "stage: start → implement (skip: docs only)\n"):
            code, _, err = self.from_lines(text)
            self.assertEqual(code, 2, f"{text!r}: {err}")
            self.assertIn("<stage> skipped: <reason>", err)
        self.assertFalse((self.state / "ramp-log.yml").exists())


class ReviewFindings(Card):
    """`review_findings`: one {pass, category, severity, count} entry per category and severity
    in each review pass, so a record that went through two passes keeps them apart."""

    def test_a_run_record_stores_its_review_findings_in_the_order_given(self):
        code, _, err = self.run_rec("r1", "--review-finding", "1:correctness:major:2",
                                    "--review-finding", "1:test-coverage:minor:1",
                                    "--review-finding", "2:correctness:nit:1", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.last_record()["review_findings"], [
            {"pass": 1, "category": "correctness", "severity": "major", "count": 2},
            {"pass": 1, "category": "test-coverage", "severity": "minor", "count": 1},
            {"pass": 2, "category": "correctness", "severity": "nit", "count": 1},
        ])

    def test_a_record_without_review_findings_has_no_key_and_the_ramp_is_unchanged(self):
        self.run_rec("r1", *ALL_ROLES)
        r1 = self.last_record()
        self.assertNotIn("review_findings", r1)
        self.assertEqual((r1["findings"], r1["worst"]), (0, "none"))
        before = self.status()
        self.run_rec("r2", "--review-finding", "1:correctness:blocker:3", *ALL_ROLES)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"], rec["fix_rounds"], rec["first_run_pass"]), (3, "blocker", 0, True))
        self.assertEqual(self.status(), before)

    def test_run_record_derives_findings_and_worst_from_review_findings(self):
        # single pass, mixed severities
        code, _, err = self.run_rec("r1", "--review-finding", "1:correctness:major:1",
                                    "--review-finding", "1:style:minor:1", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"]), (2, "major"))

        # multi-pass, highest severity in pass 1
        code, _, err = self.run_rec("r2", "--review-finding", "1:correctness:major:2",
                                    "--review-finding", "1:test-coverage:minor:1",
                                    "--review-finding", "2:style:nit:3", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"]), (6, "major"))

        # multi-pass, highest severity in pass 2 (blocker > major > minor > nit)
        code, _, err = self.run_rec("r3", "--review-finding", "1:style:nit:1",
                                    "--review-finding", "2:security:blocker:2",
                                    "--review-finding", "2:correctness:major:1", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"]), (4, "blocker"))

    def test_explicit_findings_and_worst_override_review_findings(self):
        # both explicit
        code, _, err = self.run_rec("r1", "--review-finding", "1:correctness:minor:1",
                                    "--findings", "5", "--worst", "blocker", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"]), (5, "blocker"))

        # explicit 0/none override
        code, _, err = self.run_rec("r2", "--review-finding", "1:style:nit:2",
                                    "--findings", "0", "--worst", "none", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"]), (0, "none"))

        # partial explicit: --findings only derives --worst; --worst only derives --findings
        code, _, err = self.run_rec("r3", "--review-finding", "1:correctness:minor:2",
                                    "--findings", "4", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.last_record()["findings"], self.last_record()["worst"]), (4, "minor"))

        code, _, err = self.run_rec("r4", "--review-finding", "1:correctness:minor:2",
                                    "--worst", "major", *ALL_ROLES)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.last_record()["findings"], self.last_record()["worst"]), (2, "major"))

        # inconsistent partial overrides are refused and write nothing
        before = (self.state / "ramp-log.yml").read_bytes()
        for extra in (("--findings", "0"), ("--worst", "none")):
            code, _, err = self.run_rec("r-bad", "--review-finding", "1:correctness:minor:1", *extra, *ALL_ROLES)
            self.assertEqual(code, 2, f"{extra}: {err}")
            self.assertIn("--findings and --worst disagree", err)
        self.assertEqual((self.state / "ramp-log.yml").read_bytes(), before)

    def test_task_record_defaults_findings_and_worst_when_omitted(self):
        code, _, err = self.sc("record", "--task", "t1", "--first-run", "pass", "--fix-rounds", "0")
        self.assertEqual(code, 0, err)
        rec = self.last_record()
        self.assertEqual((rec["findings"], rec["worst"]), (0, "none"))

    def test_a_task_record_refuses_review_findings(self):
        code, _, err = self.rec("t1", 0, "pass", 0, "none", "--review-finding", "1:correctness:major:1")
        self.assertEqual(code, 2)
        self.assertIn("--review-finding", err)
        self.assertFalse((self.state / "ramp-log.yml").exists())

    def test_bad_review_findings_exit_2_and_write_nothing(self):
        bad = ("1:correctness:major", "1:correctness:major:1:x", "x:correctness:major:1", "0:correctness:major:1",
               "1::major:1", "1:Correctness:major:1", "1:test coverage:major:1", "1:-lead:major:1",
               "1:correctness:none:1", "1:correctness:high:1", "1:correctness:major:0", "1:correctness:major:-1",
               "1:correctness:major:1.5", "1:correctness:major:true", "1:correctness:major:", "correctness",
               "")
        for item in bad:
            code, _, err = self.run_rec("r1", "--review-finding", item, *ALL_ROLES)
            self.assertEqual(code, 2, f"{item!r}: {err}")
            self.assertIn("--review-finding", err)
        code, _, err = self.run_rec("r1", "--review-finding", "1:correctness:major:1",
                                    "--review-finding", "1:correctness:major:2", *ALL_ROLES)
        self.assertEqual(code, 2)
        self.assertIn("given twice", err)
        self.assertFalse((self.state / "ramp-log.yml").exists())

    def test_the_same_category_may_repeat_across_passes_and_severities(self):
        code, _, err = self.run_rec("r1", "--review-finding", "1:correctness:major:1",
                                    "--review-finding", "1:correctness:nit:1",
                                    "--review-finding", "2:correctness:major:1", *ALL_ROLES)
        self.assertEqual(code, 0, err)

    def test_amend_replaces_the_whole_list_and_an_empty_value_clears_it(self):
        self.run_rec("r1", "--review-finding", "1:correctness:major:2", *ALL_ROLES)
        seq = self.last_record()["seq"]
        code, _, err = self.sc("amend", str(seq), "--set", "review_findings=1:correctness:major:1,2:simplification:nit:3",
                               "--reason", "r")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.log()[-1]["set"], {"review_findings": [
            {"pass": 1, "category": "correctness", "severity": "major", "count": 1},
            {"pass": 2, "category": "simplification", "severity": "nit", "count": 3}]})
        code, _, err = self.sc("amend", str(seq), "--set", "review_findings=", "--reason", "r")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.log()[-1]["set"], {"review_findings": []})

    def test_amend_refuses_a_bad_list_and_a_task_record(self):
        self.run_rec("r1", *ALL_ROLES)
        seq = self.last_record()["seq"]
        for bad in ("1:correctness:major", "1:correctness:major:0", "1:correctness:high:1",
                    "1:correctness:major:1,1:correctness:major:1"):
            code, _, err = self.sc("amend", str(seq), "--set", f"review_findings={bad}", "--reason", "r")
            self.assertEqual(code, 2, f"{bad}: {err}")
        self.rec("t1")
        code, _, err = self.sc("amend", str(self.last_record()["seq"]), "--set", "review_findings=1:correctness:major:1",
                               "--reason", "r")
        self.assertEqual(code, 2)
        self.assertIn("run record", err)

    def test_the_schema_checks_the_shape(self):
        schema = json.loads((REPO / "schema" / "ramp-log.v1.schema.json").read_text())
        record = schema["$defs"]["record"]["properties"]["review_findings"]
        good = [{"pass": 1, "category": "correctness", "severity": "major", "count": 2}]
        validator = Draft202012Validator({**schema["$defs"]["reviewFindings"], "$defs": schema["$defs"]})
        self.assertEqual(record, {"$ref": "#/$defs/reviewFindings"})
        self.assertEqual(list(validator.iter_errors(good)), [])
        for entry in ({**good[0], "count": 0}, {**good[0], "count": 1.5}, {**good[0], "count": True},
                      {**good[0], "pass": 0}, {**good[0], "severity": "none"}, {**good[0], "category": ""},
                      {**good[0], "category": "Not A Slug"}, {**good[0], "extra": 1}, {"pass": 1}):
            self.assertTrue(list(validator.iter_errors([entry])), entry)
        self.assertIn("reviewFindings", schema["$defs"]["amend"]["properties"]["set"]["properties"]["review_findings"]["$ref"])

    def test_an_old_log_without_the_field_still_loads(self):
        self.run_rec("r1", *ALL_ROLES)
        code, _, err = self.sc("status", "--json")
        self.assertEqual(code, 0, err)


NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
REAL_NOW = __import__("factory.scorecard", fromlist=["now"]).now  # before any test patches it


def days_ago(n):
    return (NOW - timedelta(days=n)).isoformat()


class PostMerge(Card):
    """`scorecard postmerge` and `record --merged`, with the clock fixed at NOW."""

    def setUp(self):
        super().setUp()
        clock = mock.patch("factory.scorecard.now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def run_seq(self, task, *extra):
        code, out, err = self.run_rec(task, *ALL_ROLES, *extra)
        self.assertEqual(code, 0, err)
        return int(re.search(r"recorded seq (\d+)", out).group(1))

    def pm(self, target, *args):
        tgt = ("--task", target) if isinstance(target, str) else (str(target),)
        return self.sc("postmerge", *tgt, *args)

    def pm_ok(self, target, *args):
        code, out, err = self.pm(target, *args)
        self.assertEqual(code, 0, err)
        return int(re.search(r"recorded postmerge seq (\d+)", out).group(1))

    def merged(self, target, *extra):
        return self.pm_ok(target, "--outcome", "merged", "--by", "ops", *extra)

    def backout(self, target, outcome="reverted", cause="defect", *extra):
        return self.pm_ok(target, "--outcome", outcome, "--by", "ops", "--cause", cause, "--reason", "broke it", *extra)

    def refused(self, want, target, *args, msg=None):
        before = (self.state / "ramp-log.yml").read_bytes()
        code, _, err = self.pm(target, *args)
        self.assertEqual(code, want, f"{args}: {err}")
        if msg:
            self.assertIn(msg, err)
        self.assertEqual((self.state / "ramp-log.yml").read_bytes(), before, f"{args} wrote to the log")

    def counts(self):
        return self.status().get("postmerge")

    def merge_time(self, target):
        from factory.scorecard import postmerge_states
        return postmerge_states(self.log())[target]["merge_time"]

    def test_each_outcome_appends(self):
        a, b, c = self.run_seq("r1"), self.run_seq("r2"), self.run_seq("r3")
        self.merged(a, "--ref", "#41")
        self.backout(b, "rolled-back", "deliberate")
        self.backout(c, "reverted", "defect")
        events = [e for e in self.log() if e["kind"] == "postmerge"]
        self.assertEqual([(e["target"], e["outcome"]) for e in events],
                         [(a, "merged"), (b, "rolled-back"), (c, "reverted")])
        self.assertEqual(events[0]["ref"], "#41")
        self.assertEqual(events[0]["ts"], NOW.isoformat())
        self.assertEqual((events[2]["cause"], events[2]["reason"]), ("defect", "broke it"))
        self.assertEqual(self.counts(), {"completed_runs": 3, "merged": 3, "backed_out": 2, "defect": 1, "deliberate": 1})
        code, out, _ = self.sc("status")
        self.assertEqual(code, 0)
        self.assertIn("postmerge: 3 merged of 3 completed runs; backed out 2 (defect 1, deliberate 1)\n", out)

    def test_a_target_that_is_not_a_completed_run_record_is_refused(self):
        failed = self.run_seq("f1", "--status", "failed")
        aborted = self.run_seq("a1", "--status", "aborted")
        code, _, err = self.rec("t1")
        self.assertEqual(code, 0, err)
        task = self.last_record()["seq"]
        for target in (failed, aborted, task, 99):
            self.refused(1, target, "--outcome", "merged", "--by", "ops")
        self.refused(1, "f1", "--outcome", "merged", "--by", "ops", msg="failed run")

    def test_usage_errors_exit_2_and_write_nothing(self):
        r = self.run_seq("r1")
        future = (NOW + timedelta(minutes=5)).isoformat()
        for args, msg in (
            (("--outcome", "reverted", "--by", "ops", "--reason", "x"), "--cause"),
            (("--outcome", "rolled-back", "--by", "ops", "--cause", "defect"), "--reason"),
            (("--outcome", "merged", "--by", "ops", "--cause", "defect"), "--cause"),
            (("--outcome", "merged", "--by", "ops", "--reason", "x"), "--reason"),
            (("--outcome", "merged", "--by", "ops", "--at", "last tuesday"), "--at"),
            (("--outcome", "merged", "--by", "ops", "--at", future), "future"),
            (("--outcome", "merged", "--by", " "), "--by"),
            (("--outcome", "merged", "--by", "ops", "--ref", "x" * 201), "200"),
            (("--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x" * 201), "200"),
            (("--void", "1", "--by", "ops"), "--reason"),
            (("--void", "1", "--by", "ops", "--reason", "x", "--cause", "defect"), "--cause"),
            (("--void", "1", "--by", "ops", "--reason", "x", "--at", days_ago(1)), "--at"),
            (("--outcome", "merged", "--void", "1", "--by", "ops"), None),
            (("--outcome", "merged"), None),
            (("--outcome", "landed", "--by", "ops"), None),
        ):
            self.refused(2, r, *args, msg=msg)
        self.refused(2, "nope", "--outcome", "merged", "--by", "ops", msg="no run record")
        code, _, _ = self.sc("postmerge", "--outcome", "merged", "--by", "ops")  # neither SEQ nor --task
        self.assertEqual(code, 2)
        code, _, _ = self.sc("postmerge", str(r), "--task", "r1", "--outcome", "merged", "--by", "ops")
        self.assertEqual(code, 2)
        self.merged(r, "--ref", "x" * 200)  # the cap itself is allowed

    def test_a_second_merged_is_refused(self):
        r = self.run_seq("r1")
        self.merged(r)
        self.refused(1, r, "--outcome", "merged", "--by", "ops", "--at", days_ago(3), msg="already has a merged event")

    def test_task_picks_the_newest_run_record(self):
        self.run_seq("r1")
        self.run_seq("r2")
        # an older version could leave two records with one task id; postmerge takes the newer
        log = self.state / "ramp-log.yml"
        events = self.log()
        dup = {**next(e for e in events if e.get("task") == "r1"), "seq": len(events) + 1}
        with open(log, "a") as fh:
            fh.write("- " + json.dumps(dup) + "\n")
        code, out, err = self.pm("r1", "--outcome", "merged", "--by", "ops")
        self.assertEqual(code, 0, err)
        self.assertIn(f"run seq {dup['seq']} (r1)", out)
        self.assertEqual(self.log()[-1]["target"], dup["seq"])

    def test_a_void_stops_the_event_counting(self):
        r = self.run_seq("r1")
        ev = self.backout(r)
        self.assertEqual(self.counts()["defect"], 1)
        void = self.pm_ok(r, "--void", str(ev), "--by", "ops", "--reason", "wrong run")
        self.assertEqual(self.counts(), {"completed_runs": 1, "merged": 0, "backed_out": 0, "defect": 0, "deliberate": 0})
        self.assertEqual(self.log()[-1], {"seq": void, "ts": NOW.isoformat(), "kind": "postmerge", "target": r,
                                          "outcome": "void", "by": "ops", "voids": ev, "reason": "wrong run"})

    def test_bad_voids_are_refused(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        ev_a = self.merged(a)
        ev_b = self.merged(b)
        void = self.pm_ok(a, "--void", str(ev_a), "--by", "ops", "--reason", "x")
        args = ("--by", "ops", "--reason", "x")
        self.refused(1, a, "--void", str(void), *args, msg="cannot be voided")  # a void of a void
        self.refused(1, a, "--void", str(ev_a), *args, msg="already voided")
        self.refused(1, a, "--void", str(ev_b), *args, msg="not a postmerge event of run")  # another run's event
        self.refused(1, a, "--void", str(a), *args, msg="not a postmerge event of run")  # a record
        self.refused(1, a, "--void", "99", *args)

    def test_record_merged_appends_both_events_in_one_write(self):
        from factory.scorecard import Ramp
        with mock.patch.object(Ramp, "append_many", autospec=True, side_effect=Ramp.append_many) as spy:
            code, out, err = self.run_rec("r1", *ALL_ROLES, "--merged", "--merge-ref", "deploy-7")
        self.assertEqual(code, 0, err)
        rec_calls = [c for c in spy.call_args_list if any(e.get("kind") == "record" for e in c.args[1])]
        self.assertEqual(len(rec_calls), 1)
        rec, merged = rec_calls[0].args[1]
        self.assertEqual((rec["kind"], merged["kind"]), ("record", "postmerge"))
        rec_ev, pm_ev = self.log()[-2:]
        self.assertEqual(pm_ev, {"seq": rec_ev["seq"] + 1, "ts": rec_ev["ts"], "kind": "postmerge",
                                 "target": rec_ev["seq"], "outcome": "merged", "by": "factory", "ref": "deploy-7"})
        self.assertIn(f"recorded postmerge seq {pm_ev['seq']}: run seq {rec_ev['seq']} (r1) merged", out)

    def test_record_merged_is_refused_on_another_status_and_on_a_task_record(self):
        for args in (("--stages", "start,implement,verify", "--config", DEFAULT, "--status", "failed", "--merged"),
                     ("--first-run", "pass", "--fix-rounds", "0", "--merged"),
                     ("--stages", "start,implement,verify", "--config", DEFAULT, "--merge-ref", "x")):
            code, _, err = self.sc("record", "--task", "x", *args)
            self.assertEqual(code, 2, f"{args}: {err}")
            self.assertFalse((self.state / "ramp-log.yml").exists(), f"{args} wrote to the log")

    def test_a_backout_alone_counts_as_merged(self):
        r = self.run_seq("r1")
        self.backout(r, "rolled-back", "deliberate")
        self.assertEqual(self.counts(), {"completed_runs": 1, "merged": 1, "backed_out": 1, "defect": 0, "deliberate": 1})

    def test_rolled_back_then_reverted_is_one_run_and_a_defect_wins(self):
        r = self.run_seq("r1")
        self.backout(r, "rolled-back", "deliberate")
        self.backout(r, "reverted", "defect")
        self.assertEqual(self.counts(), {"completed_runs": 1, "merged": 1, "backed_out": 1, "defect": 1, "deliberate": 0})

    def test_a_merged_reported_after_a_backout_needs_at(self):
        r = self.run_seq("r1")
        self.backout(r, "reverted", "defect", "--at", days_ago(5))
        self.refused(1, r, "--outcome", "merged", "--by", "ops", msg="pass --at")
        self.refused(1, r, "--outcome", "merged", "--by", "ops", "--at", days_ago(4), msg="after its first backout")
        self.merged(r, "--at", days_ago(6))
        self.assertEqual(self.merge_time(r), NOW - timedelta(days=6))

    def test_a_backout_dated_before_the_merge_is_refused(self):
        r = self.run_seq("r1")
        self.merged(r, "--at", days_ago(5))
        self.refused(1, r, "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x",
                     "--at", days_ago(6), msg="before it merged")

    def test_merge_time_does_not_depend_on_report_order(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        self.merged(a, "--at", days_ago(10))
        self.backout(a, "reverted", "defect", "--at", days_ago(8))
        self.backout(b, "reverted", "defect", "--at", days_ago(8))
        self.merged(b, "--at", days_ago(10))
        self.assertEqual(self.merge_time(a), self.merge_time(b))
        self.assertEqual(self.merge_time(a), NOW - timedelta(days=10))

    def test_voiding_the_merge_returns_to_the_earliest_backout(self):
        r = self.run_seq("r1")
        ev = self.merged(r, "--at", days_ago(20))
        self.backout(r, "reverted", "defect", "--at", days_ago(3))
        self.backout(r, "rolled-back", "defect", "--at", days_ago(2))
        self.pm_ok(r, "--void", str(ev), "--by", "ops", "--reason", "wrong date")
        self.assertEqual(self.merge_time(r), NOW - timedelta(days=3))

    def test_a_zoneless_at_is_utc_and_a_date_is_midnight(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        self.merged(a, "--at", "2026-05-20T10:30:00")
        self.merged(b, "--at", "2026-05-20")
        self.assertEqual([e["at"] for e in self.log() if e["kind"] == "postmerge"],
                         ["2026-05-20T10:30:00+00:00", "2026-05-20T00:00:00+00:00"])

    def test_a_fractional_at_keeps_its_fraction_in_either_report_order(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        early, late = "2026-05-20T10:00:00Z", "2026-05-20T10:00:00.800Z"
        self.merged(a, "--at", late)
        self.assertEqual(self.log()[-1]["at"], "2026-05-20T10:00:00.800000+00:00")
        self.refused(1, a, "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x",
                     "--at", early, msg="before it merged at 2026-05-20T10:00:00.800000+00:00")
        self.backout(b, "reverted", "defect", "--at", early)
        self.refused(1, b, "--outcome", "merged", "--by", "ops", "--at", late,
                     msg="merged at 2026-05-20T10:00:00.800000+00:00, after its first backout")

    def test_a_merged_without_at_in_the_same_second_as_a_backout_is_refused(self):
        r = self.run_seq("r1")
        self.backout(r, "reverted", "defect")  # ts NOW, as the merged below would be
        self.refused(1, r, "--outcome", "merged", "--by", "ops", msg="pass --at")
        self.merged(r, "--at", NOW.isoformat())  # the same time, given on purpose, is not after it

    def test_an_implicit_time_keeps_its_fraction(self):
        clock = NOW.replace(microsecond=900000)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.astimezone(tz)

        r = self.run_seq("r1")
        with mock.patch("factory.scorecard.now", REAL_NOW), mock.patch("factory.scorecard.datetime", Clock):
            self.merged(r, "--at", NOW.replace(microsecond=500000).isoformat())  # earlier in this second
            self.backout(r, "reverted", "defect")  # now, 400 ms after the merge
        self.assertEqual([e.get("at", e["ts"]) for e in self.log() if e["kind"] == "postmerge"],
                         ["2026-06-01T12:00:00.500000+00:00", "2026-06-01T12:00:00.900000+00:00"])

    def test_record_merged_keeps_the_fraction_of_its_merge_time(self):
        clock = NOW.replace(microsecond=900000)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.astimezone(tz)

        with mock.patch("factory.scorecard.now", REAL_NOW), mock.patch("factory.scorecard.datetime", Clock):
            code, out, err = self.run_rec("r1", *ALL_ROLES, "--merged")
            self.assertEqual(code, 0, err)
            rec_ev, pm_ev = self.log()[-2:]
            self.assertEqual((rec_ev["ts"], pm_ev["ts"]), ("2026-06-01T12:00:00+00:00", "2026-06-01T12:00:00.900000+00:00"))
            self.refused(1, rec_ev["seq"], "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x",
                         "--at", NOW.replace(microsecond=500000).isoformat(), msg="before it merged")

    def test_a_reason_is_one_line(self):
        r = self.run_seq("r1")
        ev = self.merged(r)
        for reason in ("broke\nit", "broke it\n", "broke\rit", "broke it"):
            with self.subTest(reason=reason):
                self.refused(2, r, "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", reason,
                             msg="one line")
                self.refused(2, r, "--void", str(ev), "--by", "ops", "--reason", reason, msg="one line")

    def test_an_at_outside_the_utc_range_exits_2(self):
        r = self.run_seq("r1")
        for at in ("0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"):
            with self.subTest(at=at):
                self.refused(2, r, "--outcome", "merged", "--by", "ops", "--at", at, msg="--at")

    def test_an_at_finer_than_a_microsecond_exits_2(self):
        for i, at in enumerate(("2026-05-20T10:00:00.0000008Z", "2026-05-20T10:00:00,0000008Z",
                                "2026-05-20T10:00:00.123456789", "20260520T100000.0000008",
                                "2026-05-20T10:00:00.1234560+00:00", "2026-05-20T10:00:00+00:00:00.0000008")):
            with self.subTest(at=at):  # a run each, so one that is written does not fail the next
                self.refused(2, self.run_seq(f"r{i}"), "--outcome", "merged", "--by", "ops", "--at", at,
                             msg="at most six digits")

    def test_an_at_with_a_fraction_on_its_utc_offset_exits_2(self):
        for i, at in enumerate(("2026-05-20T10:00:00+00:00:00.5", "2026-05-20T10:00:00-00:00:00,500000",
                                "2026-05-20T10:00:00.5+00:00:00.000001", "20260520T100000+000000.5")):
            with self.subTest(at=at):
                self.refused(2, self.run_seq(f"r{i}"), "--outcome", "merged", "--by", "ops", "--at", at,
                             msg="a UTC offset takes no fraction")
        self.merged(self.run_seq("whole"), "--at", "2026-05-20T10:00:30+00:00:30")  # whole seconds are exact
        self.assertEqual(self.log()[-1]["at"], "2026-05-20T10:00:00+00:00")

    def test_an_at_with_a_fraction_on_a_short_utc_offset_exits_2(self):
        # 3.12 reads each of these: it drops the fraction on a zero offset and applies it on any other
        day = "2026-05-20T10:00:00"
        ats = [day + offset for offset in (
            "+00:00.5", "+00.5", "+0000,5",                   # the offset stops at the minute or the hour
            "-00:00,5", "-00.500000", "-0000.5", "+000000,5",
            "-05.5", "-05:30,25", "+0530.25", "+05:30:15.5",  # not zero
            ".5+00.5", ",500000-00:00.5")]                    # a fraction on the time does not excuse one on the offset
        ats += ["2026-05-20T10+00.5", "2026-05-20T10:00-00:00.5",              # the time stops at the hour or the minute
                "2026-05-20 10:00:00+00.5", "2026-05-20-10:00:00-00.5",         # another separator after the date
                "20260520T100000+00.5", "20260520T1000-0000,5",                 # no separators in the date or time
                "2026-W21-3T10:00:00+00,5", "2026-W21T10:00:00+00.5", "2026W213T100000-0000.5", "2026W21T10+00.5"]
        for i, at in enumerate(ats):
            with self.subTest(at=at):  # nothing is written, so one run takes both
                r = self.run_seq(f"r{i}")
                self.refused(2, r, "--outcome", "merged", "--by", "ops", "--at", at,
                             msg="a UTC offset takes no fraction")
                self.refused(2, r, "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x",
                             "--at", at, msg="a UTC offset takes no fraction")

    def test_a_fraction_on_the_time_is_kept_beside_a_whole_offset_or_none(self):
        half = "2026-05-20T10:00:00.500000+00:00"
        ats = [("2026-05-20T10:00:00.500000", half),
               ("2026-05-20T10:00:00.500000+01:00", "2026-05-20T09:00:00.500000+00:00"),
               ("2026-05-20T10:00:00.999999-05:30", "2026-05-20T15:30:00.999999+00:00"),
               ("2026-05-20T10:00:00.500000+00:00:30", "2026-05-20T09:59:30.500000+00:00"),
               # the character after the date separates it from the time, whatever it is: no offset here
               ("2026-05-20-10:00:00.500000", half), ("2026-05-20+10:00:00.500000", half),
               ("2026-05-20:10:00:00.500000", half), ("2026-05-20 10:00:00.500000", half)]
        if sys.version_info >= (3, 11):  # 3.10 reads one date shape, a fraction of three or six digits, and +HH:MM
            ats += [("2026-05-20T10:00:00.5+00:00", half), ("2026-05-20T10:00:00,5Z", half),
                    ("2026-05-20T10:00:00.500000+05", "2026-05-20T05:00:00.500000+00:00"),
                    ("2026-05-20T10:00:00.500000+0530", "2026-05-20T04:30:00.500000+00:00"),
                    ("2026-05-20T10:00:00,500000-0530", "2026-05-20T15:30:00.500000+00:00"),
                    ("2026-05-20T10:00:00.5-053015", "2026-05-20T15:30:15.500000+00:00"),
                    ("20260520T100000.500000+0000", half), ("20260520T100000,5", half),
                    ("2026-W21-3T10:00:00.5+00", half), ("2026-W21-3-10:00:00.5", half),
                    ("2026W213T100000,5-00", half), ("2026W213-100000.5", half),
                    ("2026-W21-10:00:00.500000", "2026-05-18T10:00:00.500000+00:00"),  # a week with no day is its Monday
                    ("2026W21-10:00:00.500000", "2026-05-18T10:00:00.500000+00:00")]
        for i, (at, stored) in enumerate(ats):
            with self.subTest(at=at):
                self.merged(self.run_seq(f"m{i}"), "--at", at)
                self.assertEqual(self.log()[-1]["at"], stored)
                self.backout(self.run_seq(f"b{i}"), "reverted", "defect", "--at", at)
                self.assertEqual(self.log()[-1]["at"], stored)

    def test_a_backout_800_ns_before_the_merge_is_not_read_as_the_same_time(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        early, late = "2026-05-20T10:00:00Z", "2026-05-20T10:00:00.0000008Z"
        self.refused(2, a, "--outcome", "merged", "--by", "ops", "--at", late, msg="at most six digits")
        self.backout(b, "reverted", "defect", "--at", early)
        self.refused(2, b, "--outcome", "merged", "--by", "ops", "--at", late, msg="at most six digits")
        late = "2026-05-20T10:00:00.000001Z"  # the finest time that is kept: the order holds either way
        self.merged(a, "--at", late)
        self.refused(1, a, "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x",
                     "--at", early, msg="before it merged at 2026-05-20T10:00:00.000001+00:00")
        self.refused(1, b, "--outcome", "merged", "--by", "ops", "--at", late,
                     msg="merged at 2026-05-20T10:00:00.000001+00:00, after its first backout")

    def test_an_at_900_ns_ahead_is_not_read_as_now(self):
        r = self.run_seq("r1")
        second = NOW.strftime("%Y-%m-%dT%H:%M:%S")
        self.refused(2, r, "--outcome", "merged", "--by", "ops", "--at", second + ".0000009Z", msg="at most six digits")
        self.refused(2, r, "--outcome", "merged", "--by", "ops", "--at", second + ".000001Z", msg="in the future")
        self.merged(r, "--at", second + ".000000Z")
        self.assertEqual(self.log()[-1]["at"], NOW.isoformat())

    def test_a_six_digit_fraction_is_kept_whole(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        self.merged(a, "--at", "2026-05-20T10:00:00.999999Z")
        self.assertEqual(self.log()[-1]["at"], "2026-05-20T10:00:00.999999+00:00")
        if sys.version_info >= (3, 11):  # 3.10 reads no comma, and exits 2 on it as it did before
            self.merged(b, "--at", "2026-05-20T10:00:00,999999+00:00")
            self.assertEqual(self.log()[-1]["at"], "2026-05-20T10:00:00.999999+00:00")

    def at_refused(self, r, at, msg="expected a date, or a date and a time"):
        """A merge and a backout at this `--at` each exit 2 and leave the log as it was."""
        self.refused(2, r, "--outcome", "merged", "--by", "ops", "--at", at, msg=msg)
        self.refused(2, r, "--outcome", "reverted", "--by", "ops", "--cause", "defect", "--reason", "x",
                     "--at", at, msg=msg)

    def at_stored(self, name, at, stored):
        """A merge and a backout at this `--at` are each written with this time."""
        self.merged(self.run_seq(f"m-{name}"), "--at", at)
        self.assertEqual(self.log()[-1]["at"], stored, at)
        self.backout(self.run_seq(f"b-{name}"), "reverted", "defect", "--at", at)
        self.assertEqual(self.log()[-1]["at"], stored, at)

    def test_digits_after_a_compact_time_or_offset_are_not_dropped(self):
        # 3.12 read the first six digits of each run and dropped the rest, or took them for a fraction
        a, b, c = self.run_seq("r1"), self.run_seq("r2"), self.run_seq("r3")
        self.backout(a, "reverted", "defect", "--at", "2026-05-20T10:00:00Z")
        self.at_refused(a, "2026-05-20T1000000000008")  # 800 ns after that backout: read as the same second
        self.at_refused(b, NOW.strftime("%Y-%m-%dT%H%M%S") + "0000009")  # 900 ns ahead of the clock: read as now
        self.at_refused(c, "2026-05-20T100000-05000050")  # read as -05:00:00 and half a second
        self.assertEqual(self.counts()["merged"], 1)  # the backout, and none of the three

    def test_a_compact_time_or_offset_takes_two_four_or_six_digits(self):
        """Every length of digit run, as a time and as an offset: it is refused, or it is stored as
        the time its pairs of digits spell, worked out here without `datetime.fromisoformat`."""
        r = self.run_seq("r1")
        day = datetime(2026, 5, 20, tzinfo=timezone.utc)

        def clock(digits):
            pairs = [int(digits[i:i + 2]) for i in range(0, len(digits), 2)] + [0, 0]
            return timedelta(hours=pairs[0], minutes=pairs[1], seconds=pairs[2])

        for n in range(1, 14):
            digits = "1011121314151"[:n]
            for tail, shift in (("", timedelta(0)), ("Z", timedelta(0)), ("+01:02", timedelta(hours=1, minutes=2))):
                at = "2026-05-20T" + digits + tail
                with self.subTest(at=at):
                    if n not in (2, 4, 6):
                        self.at_refused(r, at)
                    elif sys.version_info >= (3, 11):  # 3.10 reads no compact time
                        self.at_stored(f"t{n}{tail}", at, (day + clock(digits) - shift).isoformat())
        for n in range(1, 10):
            digits = "010203040"[:n]
            for time, base in (("10:11:12", "101112"), ("101112", "101112"), ("10:11", "1011"), ("10", "10")):
                for sign, way in (("+", -1), ("-", 1)):
                    at = "2026-05-20T" + time + sign + digits
                    with self.subTest(at=at):
                        if n not in (2, 4, 6):
                            self.at_refused(r, at)
                        elif sys.version_info >= (3, 11):  # 3.10 reads +HH:MM alone
                            self.at_stored(f"o{n}-{len(time)}{sign}", at, (day + clock(base) + way * clock(digits)).isoformat())
        self.assertEqual(len(self.log()), self.log()[-1]["seq"])  # every event written is a whole event

    def test_a_time_or_offset_is_all_colons_or_all_compact(self):
        r = self.run_seq("r1")
        for at in ("2026-05-20T10:1112", "2026-05-20T1011:12", "2026-05-20T10:11:1", "2026-05-20T1:11:12",
                   "2026-05-20T10:1", "2026-05-20T10:", "2026-05-20T10:11:", "2026-05-20T:10",
                   "2026-05-20T10:11:12+01:0203", "2026-05-20T10:11:12+0102:03", "2026-05-20T10:11:12+1:02",
                   "2026-05-20T10:11:12+01:2", "2026-05-20T10:11:12+01:02:3", "2026-05-20T10:11:12+01:",
                   "2026-05-20T101112-01:0203", "2026-05-20T101112-0102:03"):
            with self.subTest(at=at):
                self.at_refused(r, at)
        if sys.version_info >= (3, 11):  # the time and the offset need not match each other, or the date
            for i, (at, stored) in enumerate((("2026-05-20T101112+01:02", "2026-05-20T09:09:12+00:00"),
                                              ("2026-05-20T10:11:12-0102", "2026-05-20T11:13:12+00:00"),
                                              ("20260520T10:11:12+010203", "2026-05-20T09:09:09+00:00"),
                                              ("2026-05-20T1011-01:02:03", "2026-05-20T11:13:03+00:00"))):
                with self.subTest(at=at):
                    self.at_stored(f"x{i}", at, stored)

    def test_a_fraction_follows_the_seconds_and_nothing_else(self):
        # 3.12 read a fraction of an hour or of a minute as a fraction of a second: 10.5 as 10:00:00.5
        r = self.run_seq("r1")
        for at in ("2026-05-20T10.5", "2026-05-20T10,5", "2026-05-20T1011.5", "2026-05-20T10:11.5",
                   "2026-05-20T10:11,500000", "2026-05-20T.5", "2026-05-20T10:11:12.", "2026-05-20T101112,",
                   "2026-05-20T10:11:12.5.5", "2026-05-20T10:11:12.5,5", "2026-05-20T10:11:12.-5",
                   "2026-05-20T10:11:12.5Z5", "2026-05-20.5"):
            with self.subTest(at=at):
                self.at_refused(r, at)
        self.at_stored("ext", "2026-05-20T10:11:12.500000", "2026-05-20T10:11:12.500000+00:00")
        if sys.version_info >= (3, 11):
            self.at_stored("basic", "2026-05-20T101112.5", "2026-05-20T10:11:12.500000+00:00")
            self.at_stored("comma", "20260520T101112,123456-0102", "2026-05-20T11:13:12.123456+00:00")

    def test_a_zone_follows_a_time_and_is_z_or_a_whole_offset(self):
        r = self.run_seq("r1")
        for at in ("2026-05-20Z", "2026-05-20T10:11:12ZZ", "2026-05-20T10:11:12Z+00:00", "2026-05-20T10:11:12+00:00Z",
                   "2026-05-20T10:11:12+", "2026-05-20T10:11:12-", "2026-05-20T10:11:12++01", "2026-05-20T10:11:12+-01",
                   "2026-05-20T10:11:12 +01:00", "2026-05-20T10:11:12 Z", "2026-05-20T10:11:12+01:02+03",
                   "2026-05-20T10:11:12+00:99", "2026-05-20T10:11:12+0099", "2026-05-20T10:11:12+00:00:60",
                   "2026-05-20T10:11:12+24", "2026-05-20T10:11:12-24:00", "2026-05-20T10:11:12UTC"):
            with self.subTest(at=at):
                self.at_refused(r, at)
        for name, at in (("Z", "2026-05-20T10:11:12Z"), ("z", "2026-05-20T10:11:12z"), ("zero", "2026-05-20T10:11:12-00:00")):
            self.at_stored(name, at, "2026-05-20T10:11:12+00:00")
        self.at_stored("most", "2026-05-20T10:11:12+23:59:59", "2026-05-19T10:11:13+00:00")

    def test_a_date_and_its_time_are_one_character_apart_that_is_not_a_digit(self):
        r = self.run_seq("r1")
        for at in ("202605201101112", "2026-05-20110:11:12",  # 3.12 took the digit after the date for the separator
                   "2026-05-2010:11:12", "2026-05-20TT10:11:12", "2026-05-20T", "2026-05-20T ", "2026-05-20 T10",
                   "2026W21310", "2026-W21-310:11", "2026-05-20T24:00:00", "2026-05-20T10:60", "2026-05-20T10:11:60",
                   "2026-05-20T１０:11:12", "26-05-20T10:11:12", "2026-5-20", "2026-0520", "202605-20", "2026-W213",
                   "2026W21-3", "2026-05-20T10:11:12 2026",
                   "2026-05-20１10:11:12", "2026-05-20١10:11:12", "2026-05-20²10:11:12", "2026-05-20\u00a010:11:12"):
            with self.subTest(at=at):
                self.at_refused(r, at)
        self.at_stored("padded", " 2026-05-20T10:11:12Z\n", "2026-05-20T10:11:12+00:00")  # as `parse_time` reads a log

    def test_an_unsupported_policy_version_exits_3_and_writes_nothing(self):
        r = self.run_seq("r1")
        pol = Path(self._dir.name) / "p.yml"
        pol.write_text("version: 2\nsteps: [a]\n")
        before = (self.state / "ramp-log.yml").read_bytes()
        code, _, _ = self.sc("postmerge", str(r), "--outcome", "merged", "--by", "ops", policy=pol)
        self.assertEqual(code, 3)
        self.assertEqual((self.state / "ramp-log.yml").read_bytes(), before)

    def test_postmerge_events_do_not_move_the_ramp(self):
        for i in range(3):
            self.rec(f"t{i}")
        r = self.run_seq("r1")
        code, before_text, _ = self.sc("status")
        before = self.status()
        self.backout(r, "reverted", "defect")
        after = self.status()
        self.assertEqual(after.pop("postmerge")["defect"], 1)
        self.assertEqual(after, before)
        _, after_text, _ = self.sc("status")
        self.assertEqual(after_text, before_text + "postmerge: 1 merged of 1 completed runs; backed out 1 (defect 1, deliberate 0)\n")

    def test_status_is_unchanged_without_postmerge_events(self):
        self.run_seq("r1")
        code, out, _ = self.sc("status")
        self.assertEqual(code, 0)
        self.assertNotIn("postmerge", out)
        self.assertNotIn("postmerge", self.status())
        _, out_all, _ = self.sc("status", "--all")
        self.assertNotIn("postmerge", out_all)

    def test_status_all_carries_the_counts_in_the_global_block(self):
        self.merged(self.run_seq("r1"))
        code, out, _ = self.sc("status", "--all", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["global"]["postmerge"]["merged"], 1)
        _, text, _ = self.sc("status", "--all")
        self.assertIn("postmerge: 1 merged of 1 completed runs; backed out 0 (defect 0, deliberate 0)", text)

    def test_a_voided_merged_can_be_recorded_again(self):
        r = self.run_seq("r1")
        ev = self.merged(r, "--at", days_ago(9))
        self.pm_ok(r, "--void", str(ev), "--by", "ops", "--reason", "wrong date")
        self.assertEqual(self.counts()["merged"], 0)
        self.merged(r, "--at", days_ago(4))
        self.assertEqual(self.merge_time(r), NOW - timedelta(days=4))
        self.assertEqual(self.counts()["merged"], 1)

    def test_the_target_status_is_read_with_amendments_applied(self):
        failed, done = self.run_seq("r1", "--status", "failed"), self.run_seq("r2")
        for seq, status in ((failed, "completed"), (done, "failed")):
            code, _, err = self.sc("amend", str(seq), "--set", f"status={status}", "--reason", "misrecorded")
            self.assertEqual(code, 0, err)
        self.merged(failed)
        self.refused(1, done, "--outcome", "merged", "--by", "ops", msg="failed run")
        self.assertEqual(self.counts()["completed_runs"], 1)

    def test_other_readers_of_the_log_accept_postmerge_events(self):
        a, b = self.run_seq("r1"), self.run_seq("r2")
        self.merged(a, "--at", days_ago(12))
        ev = self.backout(a, "reverted", "defect", "--at", days_ago(10))
        self.backout(b, "rolled-back", "deliberate", "--at", days_ago(9))
        self.pm_ok(a, "--void", str(ev), "--by", "ops", "--reason", "wrong run")
        code, _, err = self.sc("init", "--model", "model-c", "--role", "implement.worker")
        self.assertEqual(code, 0, err)
        state = ("--state-dir", self.state)
        garden = ("garden", *state, "--config", DEFAULT)
        for args in (garden + ("--html", "-"),
                     garden + ("--policy", FIXTURES / "garden-policy.yml", "--json"),
                     garden + ("models",),
                     ("bench", "status", *state),
                     ("scorecard", "--policy", POLICY, *state, "status", "--model", "model-c", "--role", "implement.worker"),
                     ("scorecard", "--policy", POLICY, *state, "promote", "--approved-by", "ops")):
            code, out, err = run(*args)
            self.assertNotIn("Traceback", err, args)
            self.assertIn(code, (0, 1), f"{args}: {err}")


class PostMergeSchema(unittest.TestCase):
    def test_the_schema_holds_the_event_rules(self):
        v = log_validator()
        base = {"seq": 2, "ts": "2026-06-01T00:00:00+00:00", "kind": "postmerge", "target": 1, "by": "ops"}
        good = ({"outcome": "merged"}, {"outcome": "merged", "at": "2026-05-01", "ref": "#1"},
                {"outcome": "reverted", "cause": "defect", "reason": "x"},
                {"outcome": "void", "voids": 3, "reason": "x"})
        bad = ({"outcome": "merged", "cause": "defect"}, {"outcome": "merged", "reason": "x"},
               {"outcome": "rolled-back", "cause": "defect"}, {"outcome": "rolled-back", "reason": "x"},
               {"outcome": "reverted", "cause": "oops", "reason": "x"}, {"outcome": "void", "reason": "x"},
               {"outcome": "void", "voids": 3}, {"outcome": "void", "voids": 3, "reason": "x", "cause": "defect"},
               {"outcome": "merged", "ref": "x" * 201}, {"outcome": "landed"}, {"outcome": "merged", "extra": 1})
        for extra in good:
            self.assertEqual([e.message for e in v.iter_errors({**base, **extra})], [], extra)
        for extra in bad:
            self.assertTrue(list(v.iter_errors({**base, **extra})), extra)
