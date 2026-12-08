"""`factory garden propose`, `mark` and `verify` (spec tests 25-37)."""
import hashlib
import json
import re
import unittest

import yaml

from tests.helpers import DEFAULT, FIXTURES, run
from tests.test_garden import BASE, POLICY, Garden

RAMP_POLICY = FIXTURES / "ramp-policy.yml"
MODELS = ("--role-model", "orchestrator=m-a", "--role-model", "implementer.first=m-a")
EDIT = "-    on_fail: implement\n+    on_fail: spec\n"


class Verify(Garden):
    """The fixture policy: min_runs_floor 4, min_baseline_runs 4, baseline_max 10, margin 0.10 / 0.25."""

    def setUp(self):
        super().setUp()
        self.cfg = self.write("factory.yml", DEFAULT.read_text())
        self.old = self.write("old.yml", DEFAULT.read_text())  # same bytes, so the same hash
        self.edit = self.write("edit.diff", EDIT)
        self.edits = 0
        self.n = 0

    # ---- building a log

    def runs(self, count, *extra, models=MODELS, config=None, stages=BASE):
        seqs = []
        for _ in range(count):
            self.n += 1
            seqs.append(self.rec(f"r{self.n}", *models, *extra, config=config or self.cfg, stages=stages))
        return seqs

    def fails(self, count, *extra, **kw):
        return self.runs(count, "--loop", "verify=1", *extra, **kw)

    def change_config(self, path=None):
        """The person makes an edit: here, a comment line, so the hash changes and the file still validates."""
        path = path or self.cfg
        self.edits += 1
        path.write_text(path.read_text() + f"# edit {self.edits}\n")

    def raw(self, event):
        """Append an event the way an earlier version would have written it (readers never validate)."""
        log = self.state / "ramp-log.yml"
        seq = len(yaml.safe_load(log.read_text()) or [])
        with open(log, "a") as fh:
            fh.write("- " + json.dumps({"seq": seq + 1, "ts": "2026-12-07T00:00:00+00:00", **event}) + "\n")
        return seq + 1

    def events(self):
        return yaml.safe_load((self.state / "ramp-log.yml").read_text())

    # ---- the commands

    def g(self, *args, policy=POLICY, config=None):
        pol = ("--policy", policy) if policy else ()
        return run("garden", *pol, "--state-dir", self.state, "--config", config or self.cfg, *args)

    def propose_raw(self, *extra, stage="verify", finding="stage/verify:fail_rate", metric="stage/verify:fail_rate",
                    direction="down", target="0.2", min_runs="4", edit=None, policy=POLICY, config=None, json_out=False):
        args = ["--json"] if json_out else []
        args += ["propose", "--stage", stage, "--finding", finding, "--edit-file", edit or self.edit,
                 "--metric", metric, "--direction", direction, "--target", target, "--min-runs", min_runs,
                 "--by", "tester", *extra]
        return self.g(*args, policy=policy, config=config)

    def propose(self, **kw):
        code, out, err = self.propose_raw(json_out=True, **kw)
        self.assertEqual(code, 0, err + out)
        return json.loads(out)

    def mark(self, iid, state, want=0, policy=POLICY, config=None):
        code, out, err = self.g("mark", str(iid), state, "--by", "tester", policy=policy, config=config)
        self.assertEqual(code, want, err + out)
        return out, err

    def verify(self, iid, want=None, config=None):
        code, out, err = self.g("--json", "verify", str(iid), config=config)
        self.assertIn(code, (0, 1), err)
        data = json.loads(out)
        if want is not None:
            self.assertEqual(data["verdict"], want, data)
        return code, data

    def verify_text(self, iid):
        return self.g("verify", str(iid))

    def applied(self, base_fails, base_oks, **kw):
        """Baseline records, a proposal, the edit made, the applied mark. Returns the entry id."""
        self.fails(base_fails)
        self.runs(base_oks)
        iid = self.propose(**kw)["id"]
        self.change_config()
        self.mark(iid, "applied")
        return iid


class Propose(Verify):
    def test_appends_an_entry_prints_baseline_and_edit_and_changes_nothing(self):  # 25
        self.fails(3)
        self.runs(3)
        before = self.cfg.read_bytes()
        code, out, err = self.propose_raw()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cfg.read_bytes(), before)
        iid = int(re.search(r"improvement #(\d+)", out).group(1))
        entry = self.events()[-1]
        self.assertEqual(entry["seq"], iid)
        self.assertEqual(entry["kind"], "improvement")
        self.assertEqual(entry["base_sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(entry["project"], "example")
        self.assertEqual(entry["edit"], EDIT)
        self.assertEqual(entry["hypothesis"], {"metric": "stage/verify:fail_rate", "direction": "down",
                                               "target": 0.2, "min_runs": 4})
        self.assertRegex(out, r"baseline: seq \d+\.\.\d+\s+3/6\s+0\.50")
        self.assertIn(EDIT, out)
        self.assertIn("nothing was changed. To apply: make the edit above in factory.yml, then run\n"
                      f"  factory garden mark {iid} applied --by NAME\n", out)

    def test_baseline_under_the_minimum_warns(self):
        self.fails(2)
        code, out, err = self.propose_raw()
        self.assertEqual(code, 0, err)
        self.assertIn("min_baseline_runs", out + err)

    def test_scorecard_status_is_the_same_before_and_after_propose_and_mark(self):  # 26
        self.fails(3)
        self.runs(3)
        status = lambda: run("scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state, "status", "--json")
        before = status()
        iid = self.propose()["id"]
        self.assertEqual(status(), before)
        self.change_config()
        self.mark(iid, "applied")
        self.assertEqual(status(), before)
        self.mark(iid, "kept")
        self.assertEqual(status(), before)

    def test_propose_on_an_empty_state_dir_writes_no_step(self):
        self.propose_raw()
        self.assertEqual([e["kind"] for e in self.events()], ["improvement"])
        self.assertFalse((self.state / "ramp-step.yml").exists())

    def test_run_and_gate_metrics_are_accepted(self):
        self.fails(3)
        self.runs(3, "--gate", "spec-approval=overridden", "--wake", "implement=1", stages="start,spec,implement,verify")
        self.propose(metric="run:fix_rounds", target="0.1")
        self.propose(stage="implement", finding="stage/implement:wake_ups", metric="run:wake_ups", target="0.1")
        self.propose(stage="spec", finding="gate/spec-approval:never_rejects", metric="gate/spec-approval:override_rate", target="0.1")
        self.propose(stage="start", finding="stage/start:fail_rate", metric="run:override_rate", target="0.1")

    def test_json_carries_the_entry_and_baseline(self):
        self.fails(3)
        self.runs(3)
        data = self.propose()
        self.assertEqual(data["event"]["kind"], "improvement")
        self.assertEqual((data["baseline"]["k"], data["baseline"]["n"]), (3, 6))


class ProposeRefusals(Verify):
    def test_a_second_open_entry_on_the_stage_exits_1(self):  # 27
        self.fails(3)
        self.runs(3)
        self.propose()
        code, _, err = self.propose_raw()
        self.assertEqual(code, 1, err)
        self.assertIn("open", err)
        self.assertEqual(sum(e["kind"] == "improvement" for e in self.events()), 1)

    def test_min_runs_under_the_floor_exits_1(self):
        self.fails(3)
        self.runs(3)
        code, _, err = self.propose_raw(min_runs="3")
        self.assertEqual(code, 1, err)
        self.assertIn("min_runs_floor", err)

    def test_a_baseline_that_already_meets_the_target_exits_1(self):
        self.fails(1)
        self.runs(4)  # 1/5 = 0.20, and the target is <= 0.20
        code, _, err = self.propose_raw()
        self.assertEqual(code, 1, err)
        self.assertIn("already", err)
        code, _, err = self.propose_raw(direction="up", target="0.1")
        self.assertEqual(code, 1, err)

    def test_a_second_entry_is_accepted_once_the_first_closes(self):
        self.fails(3)
        self.runs(3)
        first = self.propose()["id"]
        self.mark(first, "withdrawn")
        second = self.propose()["id"]
        self.change_config()
        self.mark(second, "applied")
        self.fails(4)
        self.mark(second, "reverted")
        third = self.propose()["id"]
        self.change_config()
        self.mark(third, "applied")
        self.fails(4)
        self.mark(third, "kept")
        self.propose(target="0.1")

    def test_the_same_stage_in_another_project_is_accepted(self):
        other = self.config(name="elsewhere.yml", project="elsewhere")
        self.fails(3)
        self.fails(3, config=other)
        self.propose()
        self.propose(config=other)

    def test_exit_2_on_bad_input_and_nothing_is_written(self):  # 28
        self.fails(3)
        self.runs(3)
        big = self.write("big.diff", "x" * (16 * 1024 + 1))
        exact = self.write("exact.diff", "x" * (16 * 1024))
        for kw in ({"stage": "nope"}, {"finding": "stage/nope:fail_rate"}, {"finding": "stage/verify:nope"},
                   {"metric": "stage/verify:nope"}, {"metric": "stage/nope:fail_rate"}, {"metric": "nope"},
                   {"metric": "gate/spec-approval:never_rejects"}, {"metric": "role/nobody:fix_rounds"},
                   {"metric": "skip/verify:skip_rate"},
                   {"target": "1.5"}, {"target": "-0.1"}, {"target": "x"},
                   {"metric": "run:fix_rounds", "target": "-1"}, {"direction": "sideways"},
                   {"edit": self.root / "missing.diff"}, {"edit": big}, {"edit": self.root},
                   {"policy": None}, {"min_runs": "0"}):
            code, _, err = self.propose_raw(**kw)
            self.assertEqual(code, 2, f"{kw}: {err}")
        self.assertNotIn("improvement", [e["kind"] for e in self.events()])
        code, _, err = self.propose_raw(edit=exact)
        self.assertEqual(code, 0, err)

    def test_a_mean_target_above_1_is_accepted(self):
        self.fails(3)
        self.runs(3)
        self.propose(metric="run:fix_rounds", target="0.25")
        self.propose(stage="implement", finding="stage/implement:wake_ups", metric="run:wake_ups", target="3",
                     direction="up")


class Mark(Verify):
    def setUp(self):
        super().setUp()
        self.fails(3)
        self.runs(3)

    def test_each_allowed_move(self):  # 29
        a = self.propose()["id"]
        self.mark(a, "withdrawn")
        b = self.propose()["id"]
        self.change_config()
        out, _ = self.mark(b, "applied")
        self.assertIn(f"#{b}", out)
        mark = self.events()[-1]
        self.assertEqual((mark["kind"], mark["target"], mark["state"]), ("improvement-mark", b, "applied"))
        self.assertEqual(mark["applied_sha256"], hashlib.sha256(self.cfg.read_bytes()).hexdigest())
        self.fails(4)
        self.mark(b, "kept")
        c = self.propose(target="0.1")["id"]
        self.change_config()
        self.mark(c, "applied")
        self.mark(c, "reverted")

    def test_each_disallowed_move_exits_1(self):
        a = self.propose()["id"]
        for state in ("kept", "reverted", "proposed"):
            code, _, err = self.g("mark", str(a), state, "--by", "tester")
            self.assertIn(code, (1, 2), err)
        self.mark(a, "kept", want=1)
        self.mark(a, "reverted", want=1)
        self.change_config()
        self.mark(a, "applied")
        self.mark(a, "applied", want=1)
        self.mark(a, "withdrawn", want=1)
        self.mark(a, "kept")
        for state in ("applied", "kept", "reverted", "withdrawn"):
            self.mark(a, state, want=1)
        b = self.propose(target="0.01")["id"]
        self.mark(b, "withdrawn")
        for state in ("applied", "kept", "reverted", "withdrawn"):
            self.mark(b, state, want=1)

    def test_an_id_that_is_not_an_improvement_exits_2(self):
        for iid in (1, 2, 999):  # the step event, a record, past the end
            self.mark(iid, "applied", want=2)

    def test_applied_with_an_unchanged_config_exits_1(self):
        a = self.propose()["id"]
        out, err = self.mark(a, "applied", want=1)
        self.assertIn("base_sha256", err)
        self.assertEqual(self.events()[-1]["kind"], "improvement")

    def test_kept_and_reverted_store_the_verdict(self):
        a = self.propose()["id"]
        self.change_config()
        self.mark(a, "applied")
        self.runs(4)
        _, want = self.verify(a)
        self.mark(a, "kept")
        stored = self.events()[-1]["verdict"]
        self.assertEqual(stored["verdict"], "confirmed")
        self.assertEqual((stored["baseline"]["k"], stored["baseline"]["n"]), (want["baseline"]["k"], want["baseline"]["n"]))
        self.assertEqual((stored["after"]["k"], stored["after"]["n"]), (0, 4))
        b = self.propose(target="0.1", stage="review", finding="stage/review:fail_rate", metric="run:fix_rounds")["id"]
        self.change_config()
        self.mark(b, "applied")
        self.fails(4)
        self.mark(b, "reverted")
        self.assertEqual(self.events()[-1]["verdict"]["verdict"], "regressed")

    def test_kept_and_reverted_need_a_policy(self):
        a = self.propose()["id"]
        self.change_config()
        self.mark(a, "applied", policy=None)
        self.mark(a, "kept", want=2, policy=None)
        self.mark(a, "reverted", want=2, policy=None)

    def test_an_entry_of_another_project_exits_2(self):
        a = self.propose()["id"]
        other = self.config(name="elsewhere.yml", project="elsewhere")
        self.mark(a, "withdrawn", want=2, config=other)
        code, _, err = self.g("verify", str(a), config=other)
        self.assertEqual(code, 2, err)


class Cut(Verify):
    """29a: a later entry's baseline never reaches back past an earlier edit to the stage."""

    def test_after_a_kept_entry_the_baseline_starts_at_its_effective_seq(self):
        first = self.applied(3, 3, target="0.25")
        after = self.fails(1) + self.runs(3)
        self.mark(first, "kept")
        data = self.propose(target="0.1")
        self.assertEqual((data["baseline"]["k"], data["baseline"]["n"]), (1, 4))
        self.assertEqual(data["baseline"]["seq"], [after[0], after[-1]])

    def test_after_a_reverted_entry_the_baseline_starts_at_the_reverted_mark(self):
        first = self.applied(3, 3)
        self.fails(4)
        self.mark(first, "reverted")
        later = self.fails(2) + self.runs(2)
        data = self.propose()
        self.assertEqual((data["baseline"]["k"], data["baseline"]["n"]), (2, 4))
        self.assertEqual(data["baseline"]["seq"], [later[0], later[-1]])

    def test_a_withdrawn_entry_leaves_the_earlier_cut_in_place(self):
        first = self.applied(3, 3, target="0.25")
        self.fails(1)
        self.runs(3)
        self.mark(first, "kept")
        second = self.propose(target="0.1")["id"]
        self.mark(second, "withdrawn")
        data = self.propose(target="0.1")
        self.assertEqual((data["baseline"]["k"], data["baseline"]["n"]), (1, 4))


class Verdicts(Verify):  # 30, 31
    def test_inconclusive_when_not_applied(self):
        self.fails(3)
        self.runs(3)
        iid = self.propose()["id"]
        self.change_config()
        self.runs(2)
        code, data = self.verify(iid, "inconclusive")
        self.assertEqual(code, 0)
        self.assertIn("not marked applied", data["reason"])
        self.assertIn("2 records since", data["reason"])

    def test_inconclusive_when_after_is_under_min_runs(self):
        iid = self.applied(3, 3)
        self.runs(3)
        code, data = self.verify(iid, "inconclusive")
        self.assertEqual(code, 0)
        self.assertIn("3/4 runs", data["reason"])

    def test_inconclusive_when_the_baseline_is_under_the_minimum(self):
        iid = self.applied(2, 1)
        self.runs(4)
        code, data = self.verify(iid, "inconclusive")
        self.assertEqual(code, 0)
        self.assertIn("baseline", data["reason"])
        self.assertIn("3/4", data["reason"])

    def test_confirmed(self):
        iid = self.applied(3, 3)
        self.runs(4)
        code, data = self.verify(iid, "confirmed")
        self.assertEqual(code, 0)
        code, out, _ = self.verify_text(iid)
        self.assertEqual(code, 0)
        self.assertIn(f"factory garden mark {iid} kept --by NAME", out)
        self.assertRegex(out, r"baseline: seq \d+\.\.\d+\s+3/6\s+0\.50")
        self.assertRegex(out, r"after:\s+seq \d+\.\.\d+\s+0/4\s+0\.00")
        self.assertIn("verdict: confirmed", out)
        self.assertTrue(out.endswith("nothing was changed.\n"), out)

    def test_regressed(self):
        iid = self.applied(2, 4)
        self.fails(4)
        code, data = self.verify(iid, "regressed")
        self.assertEqual(code, 1)

    def test_not_confirmed_target_missed(self):
        iid = self.applied(3, 3)
        self.fails(2)
        self.runs(2)
        code, data = self.verify(iid, "not confirmed")
        self.assertEqual(code, 1)
        self.assertEqual(data["reason"], "target missed")

    def test_not_confirmed_target_met_and_a_guard_worse(self):
        iid = self.applied(3, 3)
        self.runs(4, "--wake", "implement=1")
        code, data = self.verify(iid, "not confirmed")
        self.assertEqual(code, 1)
        self.assertEqual(data["reason"], "target met; run:wake_ups got worse")
        guard = next(g for g in data["guards"] if g["metric"] == "run:wake_ups")
        self.assertEqual((guard["baseline"]["k"], guard["baseline"]["n"], guard["after"]["k"], guard["after"]["n"]), (0, 6, 4, 4))
        self.assertEqual(guard["state"], "worse")
        code, out, _ = self.verify_text(iid)
        self.assertRegex(out, r"run:wake_ups\s+0/6\s+0\.00\s+->\s+4/4\s+1\.00\s+worse by 1\.00 \(margin 0\.25\)")

    def test_guards_leave_out_the_hypothesis_metric(self):
        iid = self.applied(3, 3, metric="run:fix_rounds", target="0.2")
        self.runs(4)
        _, data = self.verify(iid, "confirmed")
        self.assertEqual([g["metric"] for g in data["guards"]], ["run:wake_ups", "run:override_rate"])

    def test_a_verify_on_a_withdrawn_entry_is_inconclusive(self):
        self.fails(3)
        self.runs(3)
        iid = self.propose()["id"]
        self.mark(iid, "withdrawn")
        self.verify(iid, "inconclusive")

    def test_verify_exit_2_and_3(self):
        iid = self.applied(3, 3)
        for args, policy in ((("verify", "1"), POLICY), (("verify", "2"), POLICY), (("verify", str(iid)), None)):
            code, _, err = self.g(*args, policy=policy)
            self.assertEqual(code, 2, f"{args} {policy}: {err}")
        v2 = self.write("v2.yml", POLICY.read_text().replace("version: 1", "version: 2"))
        code, _, err = self.g("verify", str(iid), policy=v2)
        self.assertEqual(code, 3, err)


class Boundaries(Verify):
    """The verdict rules at their exact edges: min_runs, min_baseline_runs, the margins, the target."""

    def test_after_n_equal_to_min_runs_is_conclusive(self):
        iid = self.applied(3, 3)
        self.runs(3)
        self.verify(iid, "inconclusive")
        self.runs(1)
        self.verify(iid, "confirmed")

    def test_baseline_n_equal_to_min_baseline_runs_is_conclusive(self):
        iid = self.applied(2, 2)
        self.runs(4)
        _, data = self.verify(iid, "confirmed")
        self.assertEqual(data["baseline"]["n"], 4)

    def test_baseline_n_one_under_min_baseline_runs_is_inconclusive(self):
        iid = self.applied(2, 1)
        self.runs(4)
        self.verify(iid, "inconclusive")

    def test_a_rate_one_run_worse_at_n_10_is_not_regressed(self):
        # 3/10 -> 4/10 moves 0.10 against the direction: equal to the margin, so not more than it.
        iid = self.applied(3, 7, target="0.1", min_runs="10")
        self.fails(4)
        self.runs(6)
        _, data = self.verify(iid, "not confirmed")
        self.assertEqual(data["reason"], "target missed")

    def test_a_rate_two_runs_worse_at_n_10_is_regressed(self):
        iid = self.applied(3, 7, target="0.1", min_runs="10")
        self.fails(5)
        self.runs(5)
        self.verify(iid, "regressed")

    def test_up_direction_margin_edge(self):
        # up: B - A > margin regresses. 7/10 -> 6/10 is 0.10, not more; 7/10 -> 5/10 is.
        iid = self.applied(7, 3, direction="up", target="0.9", min_runs="10")
        self.fails(6)
        self.runs(4)
        self.verify(iid, "not confirmed")

    def test_up_direction_two_runs_worse_is_regressed(self):
        iid = self.applied(7, 3, direction="up", target="0.9", min_runs="10")
        self.fails(5)
        self.runs(5)
        self.verify(iid, "regressed")

    def test_a_value_equal_to_the_target_meets_it(self):
        iid = self.applied(3, 3, target="0.25")
        self.fails(1)
        self.runs(3)
        self.verify(iid, "confirmed")

    def test_a_value_equal_to_the_baseline_is_not_better(self):
        self.fails(3)
        self.runs(3)
        iid = self.propose(target="0.4")["id"]  # 3/6 = 0.50 does not meet <= 0.40
        self.runs(2)  # recorded between propose and applied: baseline 3/8 = 0.375, already at the target
        self.change_config()
        self.mark(iid, "applied")
        self.fails(3)
        self.runs(5)  # 3/8 = 0.375: meets the target, equal to the baseline
        _, data = self.verify(iid, "not confirmed")
        self.assertEqual(data["reason"], "target met; no better than the baseline")

    def test_a_mean_guard_worse_by_exactly_its_margin_is_ok(self):
        iid = self.applied(3, 3)
        self.runs(1, "--wake", "implement=1")
        self.runs(3)  # run:wake_ups 0.00 -> 0.25, the margin
        self.verify(iid, "confirmed")

    def test_a_mean_guard_worse_by_more_than_its_margin_fails(self):
        iid = self.applied(3, 3)
        self.runs(1, "--wake", "implement=2")
        self.runs(3)  # run:wake_ups 0.00 -> 0.50
        self.verify(iid, "not confirmed")

    def test_a_rate_guard_worse_by_exactly_its_margin_is_ok(self):
        # run:override_rate 0/10 -> 1/10 is 0.10, the margin: ok. 2/10 is worse.
        iid = self.applied(3, 7, target="0.25", min_runs="10")
        self.runs(1, "--overridden")
        self.runs(9)
        self.verify(iid, "confirmed")

    def test_a_rate_guard_worse_by_more_than_its_margin_fails(self):
        iid = self.applied(3, 7, target="0.25", min_runs="10")
        self.runs(2, "--overridden")
        self.runs(8)
        _, data = self.verify(iid, "not confirmed")
        self.assertEqual(data["reason"], "target met; run:override_rate got worse")


class Windows(Verify):
    def test_a_record_on_the_old_hash_after_applied_is_left_out_and_counted(self):  # 32
        iid = self.applied(3, 3)
        self.fails(2, config=self.old)
        self.runs(4)
        _, data = self.verify(iid, "confirmed")
        self.assertEqual(data["left_out"], 2)
        self.assertEqual(data["after"]["n"], 4)
        _, out, _ = self.verify_text(iid)
        self.assertIn(f"(2 records after seq", out)
        self.assertIn("ran the old factory.yml: left out", out)

    def test_baseline_is_the_last_baseline_max_before_the_effective_seq(self):  # 33
        early = self.fails(4)
        base = self.fails(2) + self.runs(6)
        iid = self.propose(target="0.1")["id"]
        between = self.runs(2)
        self.change_config()
        self.mark(iid, "applied")
        self.runs(4)
        _, data = self.verify(iid)
        self.assertEqual(data["baseline"]["n"], 10)
        self.assertEqual(data["baseline"]["seq"], [base[0], between[-1]])
        self.assertEqual(data["baseline"]["k"], 2)
        self.assertGreater(base[0], early[-1])

    def test_the_after_window_ends_at_the_kept_mark(self):
        iid = self.applied(3, 3)
        self.runs(4)
        self.mark(iid, "kept")
        self.fails(4)
        _, data = self.verify(iid, "confirmed")
        self.assertEqual((data["after"]["k"], data["after"]["n"]), (0, 4))

    def test_other_projects_and_task_records_are_in_neither_window(self):
        other = self.config(name="elsewhere.yml", project="elsewhere")
        iid = self.applied(3, 3)
        self.fails(3, config=other)
        self.task_rec("t1", config=self.cfg)
        self.runs(4)
        _, data = self.verify(iid, "confirmed")
        self.assertEqual((data["baseline"]["n"], data["after"]["n"]), (6, 4))

    def test_an_amendment_in_a_window_changes_the_verdict(self):  # 36
        iid = self.applied(3, 3)
        after = self.runs(4)
        self.verify(iid, "confirmed")
        self.amend(after[0], "loops.verify=1")
        _, data = self.verify(iid, "not confirmed")
        self.assertEqual(data["reason"], "target missed")


class Confounders(Verify):  # 34
    """Each confounder is listed, and the verdict is the one the same log has without it."""

    def scenario(self, confound):
        """Baseline 3/6, an applied edit, 4 clean runs after: confirmed. `confound` adds one thing."""
        iid = self.applied(3, 3)
        confound(iid)
        _, data = self.verify(iid)
        return data

    def fresh(self):
        self.state = self.root / f"state{self.edits}-{self.n}"
        self.cfg = self.write(f"factory{self.n}.yml", DEFAULT.read_text())

    def check(self, confound, plain, prefix):
        with_it = self.scenario(confound)
        self.fresh()
        without = self.scenario(plain)
        self.assertTrue(any(c.startswith(prefix) for c in with_it["confounders"]), with_it["confounders"])
        self.assertFalse(any(c.startswith(prefix) for c in without["confounders"]), without["confounders"])
        self.assertEqual(with_it["verdict"], without["verdict"])
        self.assertEqual(with_it["verdict"], "confirmed")
        return with_it

    def test_a_second_model_for_a_role(self):
        data = self.check(lambda _i: (self.runs(2), self.runs(2, models=("--role-model", "orchestrator=m-a",
                                                                         "--role-model", "implementer.first=m-b"))),
                          lambda _i: self.runs(4), "model:")
        line = next(c for c in data["confounders"] if c.startswith("model:"))
        self.assertIn("implementer.first", line)
        self.assertIn("m-a x6", line)
        self.assertIn("m-b x2", line)
        self.assertNotIn("orchestrator", line)

    def test_a_missing_model_reads_unknown(self):
        data = self.check(lambda _i: (self.runs(3), self.runs(1, models=("--role-model", "orchestrator=m-a"))),
                          lambda _i: self.runs(4), "model:")
        self.assertIn("unknown x1", next(c for c in data["confounders"] if c.startswith("model:")))

    def test_a_second_hash_in_the_after_window(self):
        def confound(_i):
            self.runs(2)
            self.change_config()
            self.runs(2)
        self.check(confound, lambda _i: self.runs(4), "factory.yml:")

    def test_a_second_factory_version(self):
        def confound(_i):
            self.runs(3)
            rec = dict(self.events()[-1], task="old-version", factory_version="0.4.0")
            rec.pop("seq")
            rec.pop("ts")
            self.raw(rec)
        self.check(confound, lambda _i: self.runs(4), "factory version:")

    def test_a_step_event_in_the_span(self):
        def confound(_i):
            self.runs(2)
            self.raw({"kind": "step", "from": 0, "to": 1, "reason": "test", "by": "tester"})
            self.runs(2)
        self.check(confound, lambda _i: self.runs(4), "ramp:")

    def test_another_entrys_applied_mark_in_the_span(self):
        def confound(_i):
            self.runs(2)
            other = self.propose(stage="review", finding="stage/review:fail_rate", metric="run:fix_rounds",
                                 target="0.1")["id"]
            self.change_config()
            self.mark(other, "applied")
            self.runs(2)
        def plain(_i):
            self.runs(2)
            self.change_config()
            self.runs(2)
        data = self.check(confound, plain, "other entries:")
        self.assertIn("applied", next(c for c in data["confounders"] if c.startswith("other entries:")))

    def test_a_stamp_in_the_after_window_only(self):
        roster = self.write("roster.md", "v1\n")
        data = self.check(lambda _i: self.runs(4, "--stamp-file", roster), lambda _i: self.runs(4), "stamp ")
        self.assertIn("stamp roster.md differs", data["confounders"])

    def stamped(self, after_text):
        roster = self.write("roster.md", "v1\n")
        self.fails(3, "--stamp-file", roster)
        self.runs(3, "--stamp-file", roster)
        iid = self.propose()["id"]
        self.change_config()
        self.mark(iid, "applied")
        roster.write_text(after_text)
        self.runs(4, "--stamp-file", roster)
        _, data = self.verify(iid)
        return data

    def test_a_stamp_that_changed_between_the_windows(self):
        changed = self.stamped("v2\n")
        self.fresh()
        same = self.stamped("v1\n")
        self.assertIn("stamp roster.md differs", changed["confounders"])
        self.assertFalse(any(c.startswith("stamp ") for c in same["confounders"]), same["confounders"])
        self.assertEqual((changed["verdict"], same["verdict"]), ("confirmed", "confirmed"))
        _, out, _ = self.verify_text(next(e["seq"] for e in self.events() if e["kind"] == "improvement"))
        self.assertNotIn("stamp", out)


class Proposals(Verify):  # 35
    def test_regressed_prints_the_revert_proposal_with_the_edit_and_writes_nothing(self):
        iid = self.applied(2, 4)
        self.fails(4)
        before = self.snapshot()
        config = self.cfg.read_bytes()
        code, out, err = self.verify_text(iid)
        self.assertEqual(code, 1, err)
        self.assertIn(f"proposal: revert the edit registered in #{iid}", out)
        self.assertIn(EDIT, out)
        self.assertIn(f"factory garden mark {iid} reverted --by NAME", out)
        self.assertTrue(out.endswith("nothing was changed.\n"), out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.cfg.read_bytes(), config)

    def test_not_confirmed_prints_the_drop_proposal_and_writes_nothing(self):
        iid = self.applied(3, 3)
        self.fails(2)
        self.runs(2)
        before = self.snapshot()
        code, out, err = self.verify_text(iid)
        self.assertEqual(code, 1, err)
        self.assertIn(f"proposal: drop the rule. Revert the edit registered in #{iid}, then run\n"
                      f"  factory garden mark {iid} reverted --by NAME\n", out)
        self.assertEqual(self.snapshot(), before)
        _, data = self.verify(iid)
        self.assertIn("drop the rule", data["proposal"])

    def test_verify_takes_no_lock(self):
        iid = self.applied(3, 3)
        self.runs(4)
        (self.state / "ramp.lock").unlink()
        before = self.snapshot()
        self.verify_text(iid)
        self.verify(iid)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.state / "ramp.lock").exists())

    def test_factory_yml_is_byte_identical_around_every_command(self):
        self.fails(3)
        self.runs(3)
        for step in ("propose", "mark", "verify", "garden"):
            before = self.cfg.read_bytes()
            if step == "propose":
                iid = self.propose()["id"]
                self.change_config()
                continue
            if step == "mark":
                self.mark(iid, "applied")
                self.runs(4)
                before = self.cfg.read_bytes()
                self.mark(iid, "kept")
            elif step == "verify":
                self.verify(iid)
            else:
                self.g()
            self.assertEqual(self.cfg.read_bytes(), before, step)


class GardenRows(Verify):  # 37
    def rows(self, key):
        code, out, err = self.g("--json")
        self.assertIn(code, (0, 1), err)
        data = json.loads(out)
        return data, [r for r in data["rows"] if r["key"] == key]

    def test_open_entry_marks_the_stage_rows_and_they_never_fire(self):
        self.fails(4)
        iid = self.propose()["id"]
        data, rows = self.rows("stage/verify")
        self.assertEqual({r["state"] for r in rows}, {f"improvement #{iid} open"})
        self.assertEqual(data["open"], [iid])
        fail = next(r for r in rows if r["kind"] == "fail_rate")
        self.assertEqual((fail["k"], fail["n"]), (4, 4))
        _, other = self.rows("stage/implement")
        self.assertNotIn(f"improvement #{iid} open", {r["state"] for r in other})
        code, out, _ = self.g()
        self.assertRegex(out, rf"stage/verify\s+fail_rate\s+4/4\s+1\.00\s+>= 0\.50\s+improvement #{iid} open")
        self.assertIn("open improvements: 1", out)
        self.change_config()
        self.mark(iid, "applied")
        _, rows = self.rows("stage/verify")
        self.assertEqual({r["state"] for r in rows}, {f"improvement #{iid} open"})

    def test_open_entry_marks_the_stage_gate_and_skip_rows(self):
        self.runs(4, "--gate", "spec-approval=approved", stages="start,spec,implement,verify,review")
        spec = self.propose(stage="spec", finding="gate/spec-approval:never_rejects",
                            metric="gate/spec-approval:reject_rate", direction="up", target="0.2")["id"]
        review = self.propose(stage="review", finding="skip/review:never_fires", metric="skip/review:skip_rate",
                              direction="up", target="0.2")["id"]
        _, gate = self.rows("gate/spec-approval")
        self.assertEqual(gate[0]["state"], f"improvement #{spec} open")
        _, skip = self.rows("skip/review")
        self.assertEqual(skip[0]["state"], f"improvement #{review} open")
        data, role = self.rows("role/implementer.first")
        self.assertNotIn("improvement", role[0]["state"])
        self.assertEqual(sorted(data["open"]), sorted([spec, review]))

    def test_after_kept_the_rows_read_only_later_records(self):
        iid = self.applied(3, 3)
        self.runs(4)
        self.mark(iid, "kept")
        self.fails(1)
        _, rows = self.rows("stage/verify")
        fail = next(r for r in rows if r["kind"] == "fail_rate")
        self.assertEqual((fail["k"], fail["n"]), (1, 5))
        self.assertNotIn("improvement", fail["state"])
        data, _ = self.rows("stage/verify")
        self.assertEqual(data["open"], [])

    def test_an_open_entry_after_a_kept_one_counts_what_its_baseline_counts(self):
        first = self.applied(3, 3, target="0.25")
        self.fails(1)
        self.runs(3)
        self.mark(first, "kept")
        data = self.propose(target="0.1")
        _, rows = self.rows("stage/verify")
        fail = next(r for r in rows if r["kind"] == "fail_rate")
        self.assertEqual((fail["k"], fail["n"]), (data["baseline"]["k"], data["baseline"]["n"]))
        self.assertEqual(fail["state"], f"improvement #{data['id']} open")

    def test_after_reverted_the_rows_read_only_records_after_the_mark(self):
        iid = self.applied(3, 3)
        self.fails(4)
        self.mark(iid, "reverted")
        self.runs(2)
        _, rows = self.rows("stage/verify")
        fail = next(r for r in rows if r["kind"] == "fail_rate")
        self.assertEqual((fail["k"], fail["n"]), (0, 2))

    def test_a_withdrawn_entry_changes_nothing(self):
        self.fails(4)
        iid = self.propose()["id"]
        self.mark(iid, "withdrawn")
        _, rows = self.rows("stage/verify")
        fail = next(r for r in rows if r["kind"] == "fail_rate")
        self.assertEqual((fail["k"], fail["n"], fail["state"]), (4, 4, "finding"))

    def test_another_projects_entry_does_not_touch_the_rows(self):
        other = self.config(name="elsewhere.yml", project="elsewhere")
        self.fails(4)
        self.fails(4, config=other)
        self.propose(config=other)
        data, rows = self.rows("stage/verify")
        self.assertEqual(data["open"], [])
        self.assertNotIn("improvement", next(r for r in rows if r["kind"] == "fail_rate")["state"])


class FixRound(Verify):
    """Review findings on PR 3: the up direction at its edges, the model confounder with no model
    recorded, an unapplied baseline, and the refusals that must leave nothing behind."""

    REVIEW = "start,implement,verify,review"
    NOT_SKIPPED = ("--stages", REVIEW)

    def skips(self, count):
        return self.runs(count, "--skipped", "review", stages="start,implement,verify")

    def fires(self, count):
        return self.runs(count, stages=self.REVIEW)

    def propose_skip(self, target, min_runs="4"):
        return self.propose(stage="review", finding="skip/review:never_fires", metric="skip/review:skip_rate",
                            direction="up", target=target, min_runs=min_runs)["id"]

    def apply(self, iid):
        self.change_config()
        self.mark(iid, "applied")

    def test_up_confirmed(self):
        self.skips(2)
        self.fires(2)
        iid = self.propose_skip("0.8")
        self.apply(iid)
        self.skips(4)  # 2/4 -> 4/4
        self.verify(iid, "confirmed")

    def test_up_value_equal_to_the_target_meets_it(self):
        self.skips(2)
        self.fires(2)
        iid = self.propose_skip("0.75")
        self.apply(iid)
        self.skips(3)
        self.fires(1)  # 2/4 -> 3/4 = 0.75, the target
        self.verify(iid, "confirmed")

    def test_up_target_met_and_worse_than_the_baseline_is_not_confirmed(self):
        self.skips(1)
        self.fires(3)
        iid = self.propose_skip("0.5")  # 1/4 does not meet >= 0.50
        self.skips(3)  # between propose and applied: baseline 4/7 = 0.57
        self.apply(iid)
        self.skips(2)
        self.fires(2)  # 2/4 = 0.50: meets the target, under the baseline by 0.07, inside the margin
        _, data = self.verify(iid, "not confirmed")
        self.assertEqual(data["reason"], "target met; no better than the baseline")

    def test_up_value_equal_to_the_baseline_is_not_better(self):
        self.skips(1)
        self.fires(2)
        iid = self.propose_skip("0.5")  # 1/3 does not meet >= 0.50
        self.skips(1)  # baseline 2/4 = 0.50
        self.apply(iid)
        self.skips(2)
        self.fires(2)  # 2/4 = 0.50: meets the target, equal to the baseline
        _, data = self.verify(iid, "not confirmed")
        self.assertEqual(data["reason"], "target met; no better than the baseline")

    def test_no_model_recorded_lists_the_roles_as_unknown(self):
        self.fails(3, models=())
        self.runs(3, models=())
        iid = self.propose()["id"]
        self.apply(iid)
        self.runs(4, models=())
        _, data = self.verify(iid, "confirmed")
        model = [c for c in data["confounders"] if c.startswith("model")]
        self.assertEqual(model, ["model unknown for role orchestrator", "model unknown for role implementer.first"])
        _, out, _ = self.verify_text(iid)
        self.assertIn("  model unknown for role implementer.first\n", out)

    def test_a_role_named_in_one_window_only_keeps_the_counts(self):
        self.fails(3, models=())
        self.runs(3, models=())
        iid = self.propose()["id"]
        self.apply(iid)
        self.runs(4)
        _, data = self.verify(iid, "confirmed")
        self.assertIn("model: implementer.first  baseline unknown x6 | after m-a x4", data["confounders"])
        self.assertNotIn("model unknown for role implementer.first", data["confounders"])

    def test_an_unapplied_baseline_runs_to_the_next_seq_as_propose_counts_it(self):
        self.fails(3)
        iid = self.propose()["id"]  # baseline 3/3, under min_baseline_runs
        self.runs(5)
        _, data = self.verify(iid, "inconclusive")
        self.assertEqual(data["baseline"]["n"], 8)
        self.assertIn("not marked applied", data["reason"])
        self.assertNotIn("baseline", data["reason"])

    def test_a_closed_entry_exits_on_its_verdict_and_prints_no_proposal(self):
        iid = self.applied(2, 4)
        self.fails(4)
        self.mark(iid, "reverted")
        code, out, err = self.verify_text(iid)
        self.assertEqual(code, 1, err)
        self.assertIn("verdict: regressed", out)
        self.assertNotIn("proposal:", out)
        self.assertIn("entry is reverted; no proposal", out)

    def test_a_failed_mark_on_a_missing_state_dir_creates_nothing(self):
        for state in ("applied", "withdrawn"):
            code, _, err = self.g("mark", "1", state, "--by", "tester")
            self.assertEqual(code, 2, err)
        self.assertFalse(self.state.exists())

    def test_an_empty_edit_file_exits_2(self):
        self.fails(3)
        self.runs(3)
        code, _, err = self.propose_raw(edit=self.write("empty.diff", ""))
        self.assertEqual(code, 2, err)
        self.assertNotIn("improvement", [e["kind"] for e in self.events()])

    def test_parallel_proposals_on_one_stage_leave_one_entry(self):
        import subprocess
        import sys
        from tests.helpers import FACTORY
        self.fails(3)
        self.runs(3)
        before = len(self.events())
        args = [sys.executable, str(FACTORY), "garden", "--policy", str(POLICY), "--state-dir", str(self.state),
                "--config", str(self.cfg), "propose", "--stage", "verify", "--finding", "stage/verify:fail_rate",
                "--edit-file", str(self.edit), "--metric", "stage/verify:fail_rate", "--direction", "down",
                "--target", "0.2", "--min-runs", "4", "--by", "tester"]
        procs = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(6)]
        codes = sorted(p.wait() for p in procs)
        for p in procs:
            p.stdout.close()
            p.stderr.close()
        self.assertEqual(codes, [0, 1, 1, 1, 1, 1])
        events = self.events()
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(len(events), before + 1)
        self.assertEqual(events[-1]["kind"], "improvement")


class Schema(Verify):
    def test_every_event_written_fits_the_schema(self):
        from jsonschema import Draft202012Validator
        from tests.helpers import REPO
        schema = json.loads((REPO / "schema" / "ramp-log.v1.schema.json").read_text())
        iid = self.applied(3, 3)
        self.runs(4)
        self.mark(iid, "kept")
        errs = [e.message for ev in self.events() for e in Draft202012Validator(schema).iter_errors(ev)]
        self.assertEqual(errs, [])


if __name__ == "__main__":
    unittest.main()
