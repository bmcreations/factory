"""factory next: a run log replayed through the transition rules, and the one step it allows."""
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.helpers import DEFAULT, FIXTURES, REPO, V1_DEFAULT, run, untimed

ALPHA = FIXTURES / "next" / "alpha.yml"
PLAN_UNCHANGED = FIXTURES / "next" / "plan-unchanged.json"  # what `plan` printed at 46f768e


class Run(unittest.TestCase):
    """A copy of alpha.yml and a run log path in a temp dir."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        self.cfg = self.dir / "factory.yml"
        shutil.copy(ALPHA, self.cfg)
        self.log = self.dir / "run.jsonl"

    def n(self, *args, config=None):
        return run("next", "--run", self.log, "--config", config or self.cfg, *args)

    def start(self, ask="change", *facts):
        code, out, err = self.n("start", "--ask", ask, *[a for f in facts for a in ("--fact", f)])
        self.assertEqual(code, 0, err)
        return out

    def rec(self, *steps):
        """Record `stage:result` pairs, each of which must be accepted."""
        for step in steps:
            stage, result = step.split(":")
            code, out, err = self.n("record", "--stage", stage, "--result", result)
            self.assertEqual((code, err), (0, ""), f"{step}: {out}")

    def record(self, *args):
        return self.n("record", *args)

    def next_is(self, line, code=0):
        got = self.n()
        self.assertEqual(got[:2], (code, f"next: {line}\n"), got[2])

    def digest(self):
        return hashlib.sha256(self.cfg.read_bytes()).hexdigest()

    def refused(self, *args, reason):
        before = self.log.read_bytes()
        code, out, err = self.record(*args)
        self.assertEqual(code, 1, err)
        self.assertTrue(out.startswith(f"refused: {' '.join(args)}: "), out)
        self.assertIn(reason, out)
        self.assertIn("; next: ", out)
        self.assertEqual(self.log.read_bytes(), before)

    def write_log(self, *events):
        self.log.write_text("".join(json.dumps(e) + "\n" for e in events))

    def first(self, **over):
        ev = {"seq": 1, "ts": "2026-01-01T00:00:00+00:00", "event": "start", "log_version": 1, "project": "alpha",
              "ask": "change", "facts": {}, "platforms": [], "factory_sha256": self.digest()}
        return ev | over

    def to_ship(self, *facts):
        """ask change: build and check pass; ship's before gate waits on its role."""
        self.start("change", *facts)
        self.rec("build:started", "build:passed", "check:started", "check:passed")

    def variant(self, *edits):
        """Point self.cfg at alpha.yml with each (old, new) text edit applied; call before start."""
        text = ALPHA.read_text()
        for old, new in edits:
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        self.cfg.write_text(text)

    def past_draft_with_no_build_fact(self):
        """alpha.yml plus a no_build fact that skips build; ask draft-first, since a skip rule cannot drop
        the ask's first stage; the draft passed and approved."""
        self.variant(("  risky: The change is risky.\n", "  risky: The change is risky.\n  no_build: There is no build.\n"),
                     ("skip:\n", "skip:\n  - {stage: build, reason: no build, text: may be skipped when there is no build., "
                                  "when: {no_build: true}}\n"))
        self.start("draft-first")
        self.rec("draft:started", "draft:passed")
        self.record("--gate", "draft-approval=approved")

    def stop_on_strikes(self):
        """Two strikes on build, one from check and one from audit, with the rescope between."""
        self.start("change", "needs_audit=true")
        self.rec("build:started", "build:passed", "check:started", "check:failed",
                 "build:started", "build:passed", "check:started", "check:passed", "audit:started", "audit:failed")
        self.record("--rescope", "build")
        self.rec("build:started", "build:passed", "check:started", "check:failed",
                 "build:started", "build:passed", "check:started", "check:passed", "audit:started", "audit:failed")


class ExitOk(Run):
    def test_start_prints_the_pin_then_run_names_the_first_stage(self):
        self.assertEqual(self.start(), f"started seq 1  factory.yml {self.digest()[:12]}\n")
        self.next_is("run stage=build attempt=1 of=2 state=ready")
        first = json.loads(self.log.read_text())
        self.assertEqual((first["seq"], first["event"], first["log_version"], first["ask"], first["factory_sha256"]),
                         (1, "start", 2, "change", self.digest()))

    def test_start_again_with_the_same_inputs_writes_nothing(self):
        self.start("change", "risky=true")
        before = self.log.read_bytes()
        code, out, _ = self.n("start", "--ask", "change", "--fact", "risky=true")
        self.assertEqual((code, out), (0, "already started\n"))
        self.assertEqual(self.log.read_bytes(), before)

    def test_a_clean_run_to_done(self):
        self.start()
        self.rec("build:started")
        self.next_is("run stage=build attempt=1 of=2 state=running")
        self.rec("build:passed")
        self.next_is("run stage=check attempt=1 of=2 state=ready")
        self.rec("check:started", "check:passed")
        self.next_is("wait gate=ship-go stage=ship at=before approver=reviewer.routine")
        self.assertEqual(self.record("--gate", "ship-go=approved")[:2], (0, "recorded seq 6\n"))
        self.next_is("run stage=ship attempt=1 of=2 state=ready")
        self.rec("ship:started", "ship:passed")
        self.next_is("done")
        self.assertEqual(self.n("--json")[:2], (0, '{"action": "done"}\n'))

    def test_json_carries_the_same_fields(self):
        self.start()
        code, out, _ = self.n("--json")
        self.assertEqual(code, 0)
        self.assertEqual(list(json.loads(out).items()),
                         [("action", "run"), ("stage", "build"), ("attempt", 1), ("attempts", 2), ("state", "ready")])
        self.rec("build:started", "build:passed", "check:started", "check:failed")
        self.assertEqual(json.loads(self.n("--json")[1]),
                         {"action": "loop", "from": "check", "to": "build", "attempt": 2, "attempts": 2})

    def test_a_failure_loops_over_on_fail_and_the_target_start_turns_it_into_run(self):
        self.start()
        self.rec("build:started", "build:passed", "check:started", "check:failed")
        self.next_is("loop from=check to=build attempt=2 of=2")
        self.rec("build:started")
        self.next_is("run stage=build attempt=2 of=2 state=running")
        self.rec("build:passed")
        self.next_is("run stage=check attempt=2 of=2 state=ready")

    def test_a_failed_stage_with_no_on_fail_runs_itself_again(self):
        self.start()
        self.rec("build:started", "build:failed")
        self.next_is("run stage=build attempt=2 of=2 state=ready")

    def test_two_stages_with_one_target_share_its_count(self):
        self.start("change", "needs_audit=true")
        self.rec("build:started", "build:passed", "check:started", "check:failed",
                 "build:started", "build:passed", "check:started", "check:passed", "audit:started", "audit:failed")
        self.next_is("rescope stage=build from=audit left=1 of=1")
        self.assertEqual(self.record("--rescope", "build")[0], 0)
        self.next_is("loop from=audit to=build attempt=1 of=2")
        self.rec("build:started")
        self.next_is("run stage=build attempt=1 of=2 state=running")

    def test_a_failure_with_another_target_leaves_the_count_alone(self):
        self.start("draft-first")
        self.rec("draft:started", "draft:failed")
        self.next_is("run stage=draft attempt=2 of=2 state=ready")
        self.rec("draft:started", "draft:passed")
        self.assertEqual(self.record("--gate", "draft-approval=approved")[0], 0)
        self.next_is("run stage=build attempt=1 of=2 state=ready")
        self.rec("build:started", "build:passed", "check:started", "check:failed")
        self.next_is("loop from=check to=build attempt=2 of=2")

    def test_a_stage_skipped_by_a_fact_is_never_named(self):
        self.start("change", "docs_only=true")
        self.rec("build:started", "build:passed")
        code, out, _ = self.n()
        self.assertEqual((code, out), (0, "next: wait gate=ship-go stage=ship at=before approver=reviewer.routine\n"))
        code, out, _ = self.n("scorecard-args", "--aborted")
        self.assertEqual((code, untimed(out)), (0, "--status aborted --stages start,build --skipped check\n"))

    def test_a_fact_between_stages_adds_a_triggered_stage(self):
        self.to_ship()
        self.assertEqual(self.record("--fact", "needs_audit=true")[:2], (0, "recorded seq 6\n"))
        self.next_is("run stage=audit attempt=1 of=2 state=ready")

    def test_approved_and_overridden_both_clear(self):
        self.start("draft-first")
        self.rec("draft:started", "draft:passed")
        self.next_is("wait gate=draft-approval stage=draft at=after approver=human", code=1)
        self.assertEqual(self.record("--gate", "draft-approval=approved")[0], 0)
        self.next_is("run stage=build attempt=1 of=2 state=ready")
        self.rec("build:started", "build:passed", "check:started", "check:passed")
        self.next_is("wait gate=ship-go stage=ship at=before approver=reviewer.routine")
        self.assertEqual(self.record("--gate", "ship-go=overridden")[0], 0)
        self.next_is("run stage=ship attempt=1 of=2 state=ready")

    def test_an_after_gate_rejected_sends_the_stage_back_without_a_strike(self):
        self.start("draft-first")
        self.rec("draft:started", "draft:passed")
        self.assertEqual(self.record("--gate", "draft-approval=rejected")[0], 0)
        self.next_is("run stage=draft attempt=1 of=2 state=ready")
        self.rec("draft:started", "draft:passed")
        self.next_is("wait gate=draft-approval stage=draft at=after approver=human", code=1)

    def test_a_cleared_gate_is_asked_again_after_its_stage_is_sent_back(self):
        self.to_ship()
        self.record("--gate", "ship-go=approved")
        self.rec("ship:started", "ship:failed")
        self.next_is("wait gate=ship-go stage=ship at=before approver=reviewer.routine")

    def test_a_chained_on_fail_edge_counts_loop_and_run_attempts_alike(self):
        self.variant(("    on_fail: build\n    gates:\n      - {id: audit-findings",
                      "    on_fail: check\n    gates:\n      - {id: audit-findings"))
        self.start("change", "needs_audit=true")
        self.rec("build:started", "build:passed", "check:started", "check:passed", "audit:started", "audit:failed")
        self.next_is("loop from=audit to=check attempt=1 of=2")
        self.rec("check:started")
        self.next_is("run stage=check attempt=1 of=2 state=running")
        self.rec("check:failed")
        self.next_is("loop from=check to=build attempt=2 of=2")
        self.rec("build:started")
        self.next_is("run stage=build attempt=2 of=2 state=running")

    def test_a_target_a_fact_drops_from_the_plan_no_longer_rescopes_or_stops(self):
        self.past_draft_with_no_build_fact()
        self.rec("build:started", "build:failed", "build:started", "build:failed")
        self.next_is("rescope stage=build from=build left=1 of=1")
        self.assertEqual(self.record("--fact", "no_build=true")[0], 0)
        self.next_is("run stage=check attempt=1 of=2 state=ready")

    def test_the_worked_trace_on_the_default_file(self):
        shutil.copy(DEFAULT, self.cfg)
        self.assertEqual(self.start("change", "behavior_change=true"), f"started seq 1  factory.yml {self.digest()[:12]}\n")
        self.next_is("run stage=implement attempt=1 of=2 state=ready")
        self.rec("implement:started", "implement:passed", "verify:started", "verify:failed")
        self.next_is("loop from=verify to=implement attempt=2 of=2")
        self.rec("implement:started", "implement:passed", "verify:started", "verify:passed", "review:started",
                 "review:failed")
        self.next_is("rescope stage=implement from=review left=1 of=1")
        self.assertEqual(self.record("--rescope", "implement")[0], 0)
        self.next_is("loop from=review to=implement attempt=1 of=2")
        self.rec(*["implement:started", "implement:passed", "verify:started", "verify:failed"] * 2)
        self.next_is("stop stage=implement from=verify reason=strikes-exhausted", code=1)
        self.refused("--stage", "implement", "--result", "started", reason="the run has stopped")
        code, out, _ = self.n("scorecard-args")
        self.assertEqual((code, untimed(out)),
                         (0, "--status failed --stages start,implement,verify,review "
                             "--loop verify=2 --loop review=1 --strike implement=2\n"))
        self.log = self.dir / "spec.jsonl"
        self.start("plan-or-spec")
        self.rec("spec:started", "spec:passed")
        self.next_is("wait gate=spec-approval stage=spec at=after approver=human", code=1)

    def test_an_on_finding_gate_raised_then_approved_returns_to_the_running_stage(self):
        self.start("change", "needs_audit=true", "risky=true")
        self.rec("build:started", "build:passed", "check:started", "check:passed", "audit:started")
        self.assertEqual(self.record("--gate", "audit-findings=raised")[0], 0)
        self.next_is("wait gate=audit-findings stage=audit at=on-finding approver=human", code=1)
        self.assertEqual(self.record("--gate", "audit-findings=approved")[0], 0)
        self.next_is("run stage=audit attempt=1 of=2 state=running")

    def test_scorecard_args_round_trip_into_scorecard_record(self):
        self.start("draft-first", "needs_audit=true")
        self.rec("draft:started", "draft:passed")
        self.record("--gate", "draft-approval=rejected")
        self.rec("draft:started", "draft:passed")
        self.record("--gate", "draft-approval=approved")
        self.rec("build:started", "build:passed", "check:started", "check:failed",
                 "build:started", "build:passed", "check:started", "check:passed", "audit:started", "audit:failed")
        self.assertEqual(self.record("--rescope", "build")[0], 0)
        self.rec("build:started", "build:passed", "check:started", "check:passed", "audit:started", "audit:passed")
        self.record("--gate", "ship-go=approved")
        self.rec("ship:started", "ship:passed")
        self.next_is("done")
        code, out, err = self.n("scorecard-args")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(untimed(out), "--status completed --stages start,draft,build,check,audit,ship "
                              "--gate draft-approval=rejected,approved --gate ship-go=approved "
                              "--loop check=1 --loop audit=1 --strike build=1\n")
        state = self.dir / "state"
        code, _, err = run("scorecard", "--state-dir", state, "record", "--task", "t1", "--config", self.cfg,
                           *out.split())
        self.assertEqual(code, 0, err)
        rec = [e for e in yaml.safe_load((state / "ramp-log.yml").read_text()) if e["kind"] == "record"][-1]
        self.assertEqual(rec["status"], "completed")
        self.assertEqual(rec["stages"], ["start", "draft", "build", "check", "audit", "ship"])
        self.assertEqual(rec["loops"], {"check": 1, "audit": 1})
        self.assertEqual(rec["strikes"], {"build": 1})
        self.assertEqual(rec["gates"], {"draft-approval": ["rejected", "approved"], "ship-go": ["approved"]})

    def test_scorecard_args_at_stop_drops_the_failure_that_ended_the_run(self):
        self.stop_on_strikes()
        code, out, _ = self.n("scorecard-args")
        self.assertEqual((code, untimed(out)), (0, "--status failed --stages start,build,check,audit "
                                          "--loop check=2 --loop audit=1 --strike build=2\n"))

    def test_a_different_factory_version_warns_and_prints_the_same_line(self):
        self.write_log(self.first(factory_version="0.0.1"))
        code, out, err = self.n()
        self.assertEqual((code, out), (0, "next: run stage=build attempt=1 of=2 state=ready\n"))
        self.assertIn("factory: warning: ", err)
        self.assertIn("0.0.1", err)


class ExitOne(Run):
    def test_a_human_gate_pending_waits(self):
        self.start("draft-first")
        self.rec("draft:started", "draft:passed")
        code, out, _ = self.n("--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), {"action": "wait", "gate": "draft-approval", "stage": "draft",
                                           "at": "after", "approver": "human"})

    def test_rescopes_exhausted_across_two_stages_stop_on_the_target(self):
        self.stop_on_strikes()
        self.next_is("stop stage=build from=audit reason=strikes-exhausted", code=1)

    def test_rescopes_zero_stops_at_the_first_strike(self):
        self.cfg.write_text(self.cfg.read_text().replace("rescopes: 1", "rescopes: 0"))
        self.start()
        self.rec("build:started", "build:passed", "check:started", "check:failed",
                 "build:started", "build:passed", "check:started", "check:failed")
        self.next_is("stop stage=build from=check reason=strikes-exhausted", code=1)

    def test_a_before_gate_rejected_stops(self):
        self.to_ship()
        self.assertEqual(self.record("--gate", "ship-go=rejected")[0], 0)
        self.next_is("stop gate=ship-go stage=ship reason=gate-rejected", code=1)

    def test_scorecard_args_on_an_open_run_needs_aborted(self):
        self.start()
        code, out, _ = self.n("scorecard-args", "--aborted")
        self.assertEqual(code, 1)
        self.assertIn("no stage ever started", out)
        self.rec("build:started")
        code, out, _ = self.n("scorecard-args")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("refused: scorecard-args: the run is open"), out)
        code, out, _ = self.n("scorecard-args", "--aborted")
        self.assertEqual((code, untimed(out)), (0, "--status aborted --stages start,build\n"))

    def test_started_after_stop_is_refused(self):
        self.stop_on_strikes()
        self.refused("--stage", "build", "--result", "started", reason="the run has stopped")

    def test_started_for_a_skipped_stage_is_refused(self):
        self.start("change", "docs_only=true")
        self.rec("build:started", "build:passed")
        self.refused("--stage", "check", "--result", "started", reason="check is not in this run's plan")

    def test_started_out_of_order_is_refused(self):
        self.start()
        self.refused("--stage", "check", "--result", "started", reason="check is not the next step")
        self.rec("build:started")
        self.refused("--stage", "build", "--result", "started", reason="build is already running")

    def test_passed_for_a_stage_not_running_is_refused(self):
        self.start()
        self.refused("--stage", "build", "--result", "passed", reason="build is not running")

    def test_rescope_when_not_offered_is_refused(self):
        self.start()
        self.refused("--rescope", "build", reason="no rescope of build is offered")

    def test_a_gate_answer_when_none_waits_is_refused(self):
        self.start()
        self.refused("--gate", "ship-go=approved", reason="ship-go is not waiting for an answer")

    def test_raised_on_a_before_gate_is_refused(self):
        self.to_ship()
        self.refused("--gate", "ship-go=raised", reason="only an on-finding gate is raised")

    def test_passed_while_a_gate_waits_is_refused(self):
        self.start("change", "needs_audit=true", "risky=true")
        self.rec("build:started", "build:passed", "check:started", "check:passed", "audit:started")
        self.record("--gate", "audit-findings=raised")
        self.refused("--stage", "audit", "--result", "passed", reason="audit-findings is waiting")

    def test_a_fact_while_a_stage_runs_is_refused(self):
        self.start()
        self.rec("build:started")
        self.refused("--fact", "needs_audit=true", reason="build is running")

    def test_a_fact_that_moves_a_failed_stage_to_another_target_is_refused(self):
        self.past_draft_with_no_build_fact()
        self.rec("build:started", "build:passed", "check:started", "check:failed")
        self.refused("--fact", "no_build=true", reason="it would move the on_fail target of check")
        self.next_is("loop from=check to=build attempt=2 of=2")

    def test_any_event_after_done_is_refused(self):
        self.to_ship()
        self.record("--gate", "ship-go=approved")
        self.rec("ship:started", "ship:passed")
        self.refused("--stage", "ship", "--result", "started", reason="the run is done")
        self.refused("--fact", "risky=true", reason="the run is done")


class ExitUsage(Run):
    def assert_usage(self, got, *want):
        code, out, err = got
        self.assertEqual((code, out), (2, ""), err)
        for w in want:
            self.assertIn(w, err)

    def test_a_changed_config_is_refused_for_every_reader(self):
        self.start()
        self.rec("build:started")
        then = self.digest()
        self.cfg.write_bytes(self.cfg.read_bytes() + b"\n")
        before = self.log.read_bytes()
        for args in ((), ("record", "--stage", "build", "--result", "passed"), ("scorecard-args", "--aborted")):
            with self.subTest(args=args):
                self.assert_usage(self.n(*args), f"{self.cfg} is not the file this run started with "
                                  f"({then[:12]} then, {self.digest()[:12]} now); pass the pinned copy")
        self.assertEqual(self.log.read_bytes(), before)

    def test_malformed_lines_are_named(self):
        good = self.first()
        cases = {
            "not json": (lambda: self.log.write_text(json.dumps(good) + "\n{nope\n"), ":2: not a JSON object"),
            "seq gap": (lambda: self.write_log(good, {"seq": 3, "ts": "t", "event": "stage", "stage": "build",
                                                      "result": "started"}), ":2: seq 3 out of order"),
            "first not start": (lambda: self.write_log({"seq": 1, "ts": "t", "event": "stage", "stage": "build",
                                                        "result": "started"}), ":1: the first event is 'stage'"),
            "unknown event": (lambda: self.write_log(good, {"seq": 2, "ts": "t", "event": "wake"}),
                              ":2: unknown event 'wake'"),
            "unknown stage": (lambda: self.write_log(good, {"seq": 2, "ts": "t", "event": "stage", "stage": "nope",
                                                            "result": "started"}), ":2: stage 'nope': not a stage"),
            "does not replay": (lambda: self.write_log(good, {"seq": 2, "ts": "t", "event": "stage", "stage": "build",
                                                              "result": "passed"}), ":2: build is not running"),
            "schema": (lambda: self.write_log(good, {"seq": 2, "ts": "t", "event": "stage", "stage": "build",
                                                     "result": "done"}), ":2: does not fit run-log.v1.schema.json"),
            "cut short": (lambda: self.log.write_text(json.dumps(good)), ":1: the line has no newline"),
        }
        for name, (make, want) in cases.items():
            with self.subTest(name):
                make()
                self.assert_usage(self.n(), f"{self.log}{want}")

    def test_record_with_an_unknown_id(self):
        self.start()
        before = self.log.read_bytes()
        self.assert_usage(self.record("--stage", "nope", "--result", "started"), "stage 'nope': not a stage")
        self.assert_usage(self.record("--gate", "nope=approved"), "gate 'nope': not a gate")
        self.assert_usage(self.record("--fact", "nope=true"), "--fact nope: not declared")
        self.assert_usage(self.record("--rescope", "nope"), "stage 'nope': not a stage")
        self.assertEqual(self.log.read_bytes(), before)

    def test_record_with_two_event_forms_or_none(self):
        self.start()
        self.assert_usage(self.record("--stage", "build", "--result", "started", "--rescope", "build"),
                          "record takes one event", "--stage and --rescope")
        self.assert_usage(self.record(), "record takes one event")
        self.assert_usage(self.record("--stage", "build"), "--stage and --result go together")
        self.assert_usage(self.record("--gate", "ship-go"), "--gate expects ID=")

    def test_start_with_an_unknown_ask_or_platform(self):
        self.assert_usage(self.n("start", "--ask", "nope"), "--ask nope: unknown ask")
        self.assert_usage(self.n("start", "--ask", "change", "--platforms", "alpha,gamma"), "--platforms gamma")
        self.assertFalse(self.log.exists())

    def test_start_over_a_log_with_a_different_ask(self):
        self.start()
        before = self.log.read_bytes()
        self.assert_usage(self.n("start", "--ask", "draft-first"), "holds another run", "ask")
        self.assertEqual(self.log.read_bytes(), before)

    def test_start_does_not_create_directories(self):
        self.log = self.dir / "runs" / "r1.jsonl"
        self.assert_usage(self.n("start", "--ask", "change"), "cannot write")

    def test_no_run_a_missing_log_and_json_with_a_subcommand(self):
        code, _, err = run("next", "--config", self.cfg)
        self.assertEqual(code, 2)
        self.assertIn("--run", err)
        self.assert_usage(self.n(), "no such file")
        self.start()
        self.assert_usage(self.n("--json", "scorecard-args"), "--json goes with `factory next` alone")

    def test_aborted_on_a_finished_run(self):
        self.to_ship()
        self.record("--gate", "ship-go=rejected")
        self.assert_usage(self.n("scorecard-args", "--aborted"), "--aborted: the run is over")

    def test_a_config_broken_mid_run_is_refused_on_the_pin(self):
        self.start()
        then = self.digest()
        self.cfg.write_text("version: [\n")
        for args in ((), ("record", "--stage", "build", "--result", "started")):
            with self.subTest(args=args):
                self.assert_usage(self.n(*args), f"is not the file this run started with ({then[:12]} then")

    def test_line_1_without_a_whole_log_version(self):
        missing = self.first()
        del missing["log_version"]
        for ev, want in ((missing, ":1: does not fit run-log.v1.schema.json"),
                         (self.first(log_version=1.0), ":1: log_version 1.0 is not a whole number"),
                         (self.first(log_version=True), ":1: log_version true is not a whole number")):
            with self.subTest(ev.get("log_version")):
                self.write_log(ev)
                self.assert_usage(self.n(), f"{self.log}{want}")

    def test_a_config_that_does_not_load_or_validate(self):
        self.assert_usage(self.n("start", "--ask", "change", config=FIXTURES / "bad-yaml.yml"))
        broken = self.dir / "broken.yml"
        broken.write_text(ALPHA.read_text().replace("on_fail: build}", "on_fail: nowhere}"))
        self.assert_usage(self.n("start", "--ask", "change", config=broken), "does not validate")
        self.assertFalse(self.log.exists())


class ExitVersion(Run):
    def test_an_unsupported_config_version(self):
        code, out, _ = self.n("start", "--ask", "change", config=FIXTURES / "bad-version.yml")
        self.assertEqual((code, out), (3, ""))
        self.assertFalse(self.log.exists())

    def test_a_version_1_config_names_migrate(self):
        code, out, err = self.n("start", "--ask", "change", config=V1_DEFAULT)
        self.assertEqual((code, out), (3, ""))
        self.assertIn("factory migrate", err)
        self.assertFalse(self.log.exists())

    def test_a_log_version_it_does_not_read(self):
        self.write_log(self.first(log_version=3))
        code, out, err = self.n()
        self.assertEqual((code, out), (3, ""))
        self.assertIn(f"{self.log}:1: log_version 3; this factory reads log_version 1 or 2", err)


class Unchanged(unittest.TestCase):
    def test_plan_output_matches_46f768e(self):
        """stdout, exit code and board file of `plan` on the default file and multi.yml, as 46f768e printed them."""
        with tempfile.TemporaryDirectory() as d:
            for i, case in enumerate(json.loads(PLAN_UNCHANGED.read_text())):
                with self.subTest(config=case["config"], args=case["args"]):
                    board = Path(d) / f"b{i}.json"
                    code, out, err = run("plan", "--config", REPO / case["config"], *case["args"], "--board-file", board)
                    self.assertEqual((code, out), (case["exit"], case["stdout"]), err)
                    self.assertEqual(json.loads(board.read_text()), case["board"])


if __name__ == "__main__":
    unittest.main()
