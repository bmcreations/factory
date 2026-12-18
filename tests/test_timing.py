"""Run timing: seconds derived from a run log's `ts` values, recorded by scorecard and shown by garden --timing."""
import itertools
import json
import shlex
from datetime import datetime, timedelta, timezone

from jsonschema import Draft202012Validator

from tests.helpers import FIXTURES, REPO, run, untimed
from tests.test_next import ALPHA, Run

POLICY = FIXTURES / "garden-policy.yml"
SCHEMA = REPO / "schema" / "ramp-log.v1.schema.json"
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
UNITS = [{"id": "u1", "stage": "build", "needs": [], "scope": []},
         {"id": "u2", "stage": "build", "needs": [], "scope": []}]

FIRST_FACTS = ("risky=true", "needs_audit=true", "docs_only=false")
FIRST_STEPS = ("draft:started", "draft:passed", "draft-approval=approved", "build:started", "build:passed",
               "check:started", "check:failed", "build:started", "build:passed", "check:started", "check:passed",
               "audit:started", "audit-findings=raised", "audit-findings=approved", "audit:passed",
               "ship-go=approved", "ship:started", "ship:passed")
FIRST_AT = (0, 60, 660, 4260, 4320, 5520, 5530, 5830, 5840, 6440, 6450, 6750, 6760, 7060, 7960, 8260, 8560,
            8570, 8870)
FIRST_UNTIMED = ("--status completed --stages start,draft,build,check,audit,ship --gate draft-approval=approved "
                 "--gate audit-findings=approved --gate ship-go=approved --loop check=1")
FIRST_TIMING = ("--wall 8870 --stage-duration draft=600 --stage-duration build=1800 --stage-duration check=600 "
                "--stage-duration audit=600 --stage-duration ship=300 --stage-retry build=600 --stage-retry check=300 "
                "--stage-queue draft=60 --stage-queue build=70 --stage-queue check=20 --stage-queue audit=10 "
                "--stage-queue ship=10 --gate-wait draft-approval=3600 --gate-wait audit-findings=900 "
                "--gate-wait ship-go=300 --human-wait draft=3600 --human-wait audit=900 --role-wait ship=300")
FIRST_RECORD = {
    "run_wall_s": 8870,
    "stage_duration_s": {"draft": 600, "build": 1800, "check": 600, "audit": 600, "ship": 300},
    "stage_retry_s": {"build": 600, "check": 300},
    "stage_queue_s": {"draft": 60, "build": 70, "check": 20, "audit": 10, "ship": 10},
    "gate_wait_s": {"draft-approval": 3600, "audit-findings": 900, "ship-go": 300},
    "human_wait_s": {"draft": 3600, "audit": 900},
    "role_wait_s": {"ship": 300},
}
FIRST_TABLE = """timing: 1 of 1 runs measured, wall 147.8 min
stage  runs  compute  retry  queue  human wait  role wait
draft     1     10.0    0.0    1.0        60.0        0.0
build     1     20.0   10.0    1.2         0.0        0.0
check     1      5.0    5.0    0.3         0.0        0.0
audit     1     10.0    0.0    0.2        15.0        0.0
ship      1      5.0    0.0    0.2         0.0        5.0
total           50.0   15.0    2.8        75.0        5.0

gate            runs   wait
audit-findings     1   15.0
draft-approval     1   60.0
ship-go            1    5.0
"""
SECOND_STEPS = ("units", "build:started:u1", "build:started:u2", "build:passed:u1", "build:failed:u2",
                "build:started:u2", "build:passed:u2", "check:started", "check:passed", "ship-go=approved",
                "ship:started", "ship:passed")
SECOND_AT = (0, 30, 100, 160, 400, 500, 520, 700, 710, 1010, 1310, 1320, 1620)
SECOND_TIMING = ("--wall 1620 --stage-duration build=580 --stage-duration check=300 --stage-duration ship=300 "
                 "--stage-retry build=180 --stage-queue build=120 --stage-queue check=10 --stage-queue ship=10 "
                 "--gate-wait ship-go=300 --role-wait ship=300")
TIMING_NAMES = ("run_wall_s", "stage_duration_s", "stage_retry_s", "stage_queue_s", "gate_wait_s",
                "human_wait_s", "role_wait_s")


def timing(line: str) -> str:
    """The timing flags of a scorecard-args line, from --wall on."""
    return "--wall " + line.rstrip("\n").split(" --wall ", 1)[1]


def flags(line: str) -> dict[str, dict[str, int]]:
    """Timing flags as {flag: {key: n}}; --wall is {"": n}."""
    toks, out = timing(line).split(), {}
    for flag, value in zip(toks[::2], toks[1::2]):
        key, _, n = value.rpartition("=")
        out.setdefault(flag, {})[key] = int(n)
    return out


class Timed(Run):
    """Run logs written through `next record`, then given fixed times."""

    def steps(self, *steps):
        for step in steps:
            if step == "units":
                units = self.dir / "units.json"
                units.write_text(json.dumps(UNITS))
                args = ("--units", str(units))
            elif step.startswith("external:"):
                args = ("--external", step.split(":", 1)[1])
            elif "=" in step:
                args = ("--gate", step)
            else:
                stage, result, *unit = step.split(":")
                args = ("--stage", stage, "--result", result)
                if unit:
                    args += ("--unit", unit[0])
                    if result == "failed":
                        args += ("--verdict", "tests-failed", "--reason", "totals differ", "--evidence", "out/check.log")
            code, out, err = self.record(*args)
            self.assertEqual((code, err), (0, ""), f"{step}: {out}")

    def retime(self, *at):
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(events), len(at))
        for event, seconds in zip(events, at):
            event["ts"] = (BASE + timedelta(seconds=seconds)).isoformat()
        self.write_log(*events)

    def build(self, ask, facts, steps, at):
        self.log.unlink(missing_ok=True)
        self.start(ask, *facts)
        self.steps(*steps)
        self.retime(*at)

    def first_example(self):
        self.build("draft-first", FIRST_FACTS, FIRST_STEPS, FIRST_AT)

    def args(self, *extra):
        return self.n("scorecard-args", *extra)

    def timed_line(self, *extra):
        code, out, err = self.args(*extra)
        self.assertEqual((code, err), (0, ""), out)
        return out

    def state(self):
        return self.dir / "state"

    def record_line(self, line, task="run-1", config=None, state=None):
        return run("scorecard", "--state-dir", state or self.state(), "record", "--task", task,
                   "--config", config or self.cfg, *shlex.split(line))

    def records(self, state=None):
        path = (state or self.state()) / "ramp-log.yml"
        return [json.loads(line[2:]) for line in path.read_text().splitlines() if line.startswith("- {")]

    def garden(self, *extra, state=None, config=None):
        return run("garden", "--config", config or self.cfg, "--state-dir", state or self.state(), *extra)


class WorkedExamples(Timed):
    def test_one_run_no_units_prints_the_line(self):
        self.first_example()
        out = self.timed_line()
        self.assertEqual(out, f"{FIRST_UNTIMED} {FIRST_TIMING}\n")

    def test_one_run_no_units_every_second_lands_in_one_bucket(self):
        self.first_example()
        f = flags(self.timed_line())
        total = sum(sum(f.get(k, {}).values()) for k in ("--stage-duration", "--stage-queue", "--gate-wait"))
        self.assertEqual(total, f["--wall"][""])

    def test_one_run_no_units_record(self):
        self.first_example()
        code, _, err = self.record_line(self.timed_line())
        self.assertEqual(code, 0, err)
        rec = self.records()[-1]
        self.assertEqual({k: rec[k] for k in TIMING_NAMES}, FIRST_RECORD)
        self.assertEqual(list(rec["stage_duration_s"]), list(FIRST_RECORD["stage_duration_s"]))

    def test_one_run_no_units_garden_table_and_json(self):
        self.first_example()
        self.assertEqual(self.record_line(self.timed_line())[0], 0)
        code, out, err = self.garden("--policy", POLICY, "--timing")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, FIRST_TABLE)
        code, out, err = self.garden("--timing", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"timing": {
            "runs": 1, "measured": 1, "wall_s": 8870,
            "stages": [
                {"stage": "draft", "runs": 1, "compute_s": 600, "retry_s": 0, "queue_s": 60, "human_wait_s": 3600, "role_wait_s": 0},
                {"stage": "build", "runs": 1, "compute_s": 1200, "retry_s": 600, "queue_s": 70, "human_wait_s": 0, "role_wait_s": 0},
                {"stage": "check", "runs": 1, "compute_s": 300, "retry_s": 300, "queue_s": 20, "human_wait_s": 0, "role_wait_s": 0},
                {"stage": "audit", "runs": 1, "compute_s": 600, "retry_s": 0, "queue_s": 10, "human_wait_s": 900, "role_wait_s": 0},
                {"stage": "ship", "runs": 1, "compute_s": 300, "retry_s": 0, "queue_s": 10, "human_wait_s": 0, "role_wait_s": 300},
            ],
            "gates": [{"gate": "audit-findings", "runs": 1, "wait_s": 900},
                      {"gate": "draft-approval", "runs": 1, "wait_s": 3600},
                      {"gate": "ship-go", "runs": 1, "wait_s": 300}]}})

    def test_two_units_that_overlap(self):
        self.build("change", ("risky=false", "needs_audit=false", "docs_only=false"), SECOND_STEPS, SECOND_AT)
        out = self.timed_line()
        self.assertEqual(timing(out), SECOND_TIMING)
        code, _, err = self.record_line(out)
        self.assertEqual(code, 0, err)
        rec = self.records()[-1]
        self.assertEqual(rec["stage_duration_s"], {"build": 580, "check": 300, "ship": 300})
        self.assertEqual(rec["stage_retry_s"], {"build": 180})

    def test_log_version_1(self):
        self.first_example()
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        events[0] = self.first(ask="draft-first", facts={"risky": True, "needs_audit": True, "docs_only": False})
        self.write_log(*events)
        code, out, err = self.args()
        self.assertEqual((code, out), (0, f"{FIRST_UNTIMED} {FIRST_TIMING}\n"))
        self.assertNotIn("timing", err)  # only the existing "started with factory unknown" warning


class EdgeCases(Timed):
    def bad_ts(self, seq, value):
        self.first_example()
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        events[seq - 1]["ts"] = value
        self.write_log(*events)
        return self.args()

    def test_backwards_ts(self):
        code, out, err = self.bad_ts(9, "2026-01-01T01:37:00+00:00")
        self.assertEqual((code, out), (0, FIRST_UNTIMED + "\n"))
        self.assertEqual(err, f"factory: warning: {self.log}:9: ts is earlier than line 8; timing left out\n")

    def test_ts_does_not_parse(self):
        code, out, err = self.bad_ts(5, "yesterday")
        self.assertEqual((code, out), (0, FIRST_UNTIMED + "\n"))
        self.assertEqual(err, f"factory: warning: {self.log}:5: ts does not parse; timing left out\n")

    def test_a_bad_ts_keeps_the_prefix_and_exit_code(self):
        for n, extra in ((len(FIRST_STEPS), ()), (12, ("--aborted",))):
            with self.subTest(extra=extra):
                self.build("draft-first", FIRST_FACTS, FIRST_STEPS[:n], FIRST_AT[:n + 1])
                good = self.args(*extra)
                events = [json.loads(line) for line in self.log.read_text().splitlines()]
                events[9]["ts"] = events[1]["ts"]
                self.write_log(*events)
                bad = self.args(*extra)
                self.assertEqual(bad[0], good[0])
                self.assertEqual(bad[1], untimed(good[1]))
                self.assertIn(" --wall ", good[1])

    def test_a_bad_ts_on_an_open_run_keeps_the_error(self):
        self.start("draft-first", *FIRST_FACTS)
        self.steps("draft:started")
        good = self.args()
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        events[1]["ts"] = "yesterday"
        self.write_log(*events)
        self.assertEqual(self.args(), good)
        self.assertEqual(good[0], 1)

    def test_cut_after_gate_then_external(self):
        self.start("draft-first", *FIRST_FACTS)
        self.steps(*FIRST_STEPS[:3], "external:ci/build")
        self.retime(0, 60, 660, 4260, 5000)
        out = self.timed_line("--aborted")
        self.assertTrue(out.startswith("--status aborted --stages start,draft "), out)
        self.assertEqual(timing(out), "--wall 5000 --stage-duration draft=600 --stage-queue draft=60 "
                         "--stage-queue build=740 --gate-wait draft-approval=3600 --human-wait draft=3600")
        code, _, err = self.record_line(out)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.records()[-1]["stage_queue_s"], {"draft": 60, "build": 740})

    def test_started_as_the_last_event(self):
        self.build("change", (), ("build:started",), (0, 72))
        self.assertEqual(timing(self.timed_line("--aborted")), "--wall 72 --stage-duration build=0 --stage-queue build=72")

    def test_open_gate_has_no_closing_event(self):
        self.build("draft-first", FIRST_FACTS, FIRST_STEPS[:2], FIRST_AT[:3])
        self.assertEqual(timing(self.timed_line("--aborted")), "--wall 660 --stage-duration draft=600 --stage-queue draft=60")

    def test_same_ts_around_a_stage(self):
        self.build("change", (), ("build:started", "build:passed"), (0, 30, 30))
        out = self.timed_line("--aborted")
        self.assertEqual(timing(out), "--wall 30 --stage-duration build=0 --stage-queue build=30")
        code, _, err = self.record_line(out)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.records()[-1]["stage_duration_s"], {"build": 0})

    def test_rejected_gate_runs_the_stage_again_as_a_retry(self):
        self.build("draft-first", FIRST_FACTS,
                   ("draft:started", "draft:passed", "draft-approval=rejected", "draft:started", "draft:passed",
                    "draft-approval=approved"),
                   (0, 60, 660, 1260, 1270, 1570, 1870))
        self.assertEqual(timing(self.timed_line("--aborted")),
                         "--wall 1870 --stage-duration draft=900 --stage-retry draft=300 --stage-queue draft=70 "
                         "--gate-wait draft-approval=900 --human-wait draft=900")


class TwoGatesOnOneStage(Timed):
    """A unit run with two after-gates on draft, open together."""

    def two_gates(self, approver):
        extra = f", approver: {approver}" if approver else ""
        self.variant(("      - {id: draft-approval, at: after, text: the draft is approved}\n",
                      "      - {id: draft-approval, at: after, text: the draft is approved}\n"
                      f"      - {{id: draft-review, at: after, text: the draft is reviewed{extra}}}\n"))

    def round_trip(self, second_at):
        self.build("draft-first", (), ("units", "draft:started", "draft:passed", "draft-approval=approved",
                                       "draft-review=approved"), (0, 10, 20, 80, 140, 80 + second_at))
        out = self.timed_line("--aborted")
        code, _, err = self.record_line(out)
        self.assertEqual(code, 0, err)
        code, text, err = self.garden("--timing")
        self.assertEqual((code, err), (0, ""))
        code, js, err = self.garden("--timing", "--json")
        self.assertEqual((code, err), (0, ""))
        return out, text, json.loads(js)["timing"]

    def test_two_human_gates_count_once_for_the_stage(self):
        self.two_gates(None)
        out, text, js = self.round_trip(60)
        self.assertIn("--gate-wait draft-approval=60 --gate-wait draft-review=60 --human-wait draft=60", out)
        self.assertNotIn("--role-wait", out)
        draft = next(s for s in js["stages"] if s["stage"] == "draft")
        self.assertEqual((draft["human_wait_s"], draft["role_wait_s"]), (60, 0))
        self.assertEqual(js["gates"], [{"gate": "draft-approval", "runs": 1, "wait_s": 60},
                                       {"gate": "draft-review", "runs": 1, "wait_s": 60}])
        self.assertIn("draft-approval     1    1.0\n", text)
        self.assertIn("draft-review       1    1.0\n", text)
        self.assertRegex(text, r"\ndraft +1 +[0-9.]+ +0\.0 +[0-9.]+ +1\.0 +0\.0\n")

    def test_human_and_role_gate_give_human_precedence(self):
        self.two_gates("reviewer.routine")
        out, text, js = self.round_trip(75)
        self.assertIn("--gate-wait draft-approval=60 --gate-wait draft-review=75 --human-wait draft=60 "
                      "--role-wait draft=15", out)
        draft = next(s for s in js["stages"] if s["stage"] == "draft")
        self.assertEqual((draft["human_wait_s"], draft["role_wait_s"]), (60, 15))
        self.assertEqual([g["wait_s"] for g in js["gates"]], [60, 75])


class Record(Timed):
    UNTIMED = "--status completed --stages start,draft,build --gate draft-approval=approved"

    def setUp(self):
        super().setUp()
        self.variant()  # a fresh copy of alpha.yml

    def recorded(self, extra):
        return self.record_line(f"{self.UNTIMED} {extra}")

    def refuses(self, extra, reason):
        code, out, err = self.recorded(extra)
        self.assertEqual(code, 2, out)
        self.assertIn(reason, err)
        self.assertFalse((self.state() / "ramp-log.yml").exists())

    def test_retry_above_duration_refused(self):
        self.refuses("--wall 100 --stage-duration build=10 --stage-retry build=11", "build")

    def test_human_and_role_outside_gate_bounds_refused(self):
        self.refuses("--wall 100 --gate-wait draft-approval=50 --human-wait draft=40", "draft")
        self.refuses("--wall 100 --gate-wait draft-approval=50 --human-wait draft=40 --role-wait draft=20", "draft")
        self.refuses("--wall 100 --human-wait build=5", "build")

    def test_value_above_wall_refused(self):
        self.refuses("--wall 100 --stage-queue build=101", "101")
        self.refuses("--wall 100 --gate-wait draft-approval=101 --human-wait draft=101", "101")

    def test_timing_without_wall_refused(self):
        self.refuses("--stage-duration build=10", "--wall")

    def test_duration_key_that_did_not_run_refused(self):
        self.refuses("--wall 100 --stage-duration ship=10", "ship")
        self.refuses("--wall 100 --stage-retry ship=0", "ship")

    def test_queue_key_in_the_config_accepted(self):
        code, _, err = self.recorded("--wall 100 --stage-queue ship=10 --role-wait ship=0")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.records()[-1]["stage_queue_s"], {"ship": 10})
        self.assertNotIn("role_wait_s", self.records()[-1])

    def test_queue_key_not_in_the_config_refused(self):
        self.refuses("--wall 100 --stage-queue nowhere=10", "nowhere")

    def test_gate_key_not_in_the_config_refused(self):
        self.refuses("--wall 100 --gate-wait nowhere=10", "nowhere")

    def test_repeated_key_refused(self):
        self.refuses("--wall 100 --stage-queue build=1 --stage-queue build=2", "build")

    def test_zero_accepted(self):
        code, _, err = self.recorded("--wall 0 --stage-duration build=0")
        self.assertEqual(code, 0, err)
        rec = self.records()[-1]
        self.assertEqual((rec["run_wall_s"], rec["stage_duration_s"]), (0, {"build": 0}))

    def test_zero_keys_are_checked_then_left_out_except_duration(self):
        self.refuses("--wall 3 --stage-queue nowhere=0", "nowhere")
        self.refuses("--wall 3 --gate-wait nowhere=0", "nowhere")
        code, _, err = self.recorded("--wall 3 --stage-duration build=0 --stage-retry build=0 --stage-queue ship=0 "
                                     "--gate-wait draft-approval=0 --human-wait draft=0 --role-wait draft=0")
        self.assertEqual(code, 0, err)
        rec = self.records()[-1]
        self.assertEqual({k: rec[k] for k in TIMING_NAMES if k in rec},
                         {"run_wall_s": 3, "stage_duration_s": {"build": 0}})
        code, out, err = self.garden("--timing", "--json")
        self.assertEqual((code, err), (0, ""))
        report = json.loads(out)["timing"]
        self.assertEqual(([s["stage"] for s in report["stages"]], report["gates"]), (["build"], []))

    def test_a_zero_queue_alone_makes_no_garden_row(self):
        code, _, err = self.recorded("--wall 3 --stage-queue ship=0")
        self.assertEqual(code, 0, err)
        self.assertNotIn("stage_queue_s", self.records()[-1])
        code, out, err = self.garden("--timing", "--json")
        self.assertEqual(json.loads(out)["timing"]["stages"], [])

    def test_repeated_wall_refused(self):
        self.refuses("--wall 3 --wall 4", "--wall")

    def test_task_record_refuses_timing(self):
        code, _, err = run("scorecard", "--state-dir", self.state(), "record", "--task", "t", "--first-run", "pass",
                           "--findings", "0", "--fix-rounds", "0", "--wall", "10")
        self.assertEqual(code, 2)
        self.assertIn("--wall", err)

    def test_amend_refuses_each_timing_name(self):
        code, _, err = self.recorded("--wall 100 --stage-duration build=10")
        self.assertEqual(code, 0, err)
        seq = self.records()[-1]["seq"]
        before = (self.state() / "ramp-log.yml").read_bytes()
        for name in TIMING_NAMES:
            value = "1" if name == "run_wall_s" else "{}"
            for field in (name, f"{name}.build"):
                with self.subTest(field=field):
                    code, _, err = run("scorecard", "--state-dir", self.state(), "amend", str(seq),
                                       "--set", f"{field}={value}", "--reason", "fix")
                    self.assertEqual(code, 2, err)
        self.assertEqual((self.state() / "ramp-log.yml").read_bytes(), before)

    def test_generated_lines_always_record(self):
        """Every line the classifier prints for these logs passes the record's checks."""
        logs = [("draft-first", FIRST_FACTS, FIRST_STEPS, FIRST_AT)]
        logs += [("draft-first", FIRST_FACTS, FIRST_STEPS[:n], FIRST_AT[:n + 1]) for n in range(1, len(FIRST_STEPS))]
        logs += [("change", (), SECOND_STEPS[:n], SECOND_AT[:n + 1]) for n in range(1, len(SECOND_STEPS) + 1)]
        for i, (ask, facts, steps, at) in enumerate(logs):
            with self.subTest(i=i, steps=len(steps)):
                self.log.unlink(missing_ok=True)
                self.build(ask, facts, steps, at)
                code, out, err = self.args()
                if code:  # an open run
                    code, out, err = self.args("--aborted")
                if "no stage ever started" in out:
                    continue
                self.assertEqual(code, 0, out)
                code, _, err = self.record_line(out, task=f"run-{i}")
                self.assertEqual(code, 0, f"{out}\n{err}")


class Garden(Timed):
    def test_only_unmeasured_records(self):
        self.first_example()
        self.assertEqual(self.record_line(untimed(self.timed_line()))[0], 0)
        code, out, err = self.garden("--timing")
        self.assertEqual((code, out, err), (0, "timing: 0 of 1 runs measured\n", ""))
        code, out, err = self.garden("--timing", "--json")
        self.assertEqual(json.loads(out), {"timing": {"runs": 1, "measured": 0, "wall_s": 0, "stages": [], "gates": []}})

    def test_no_log(self):
        code, out, err = self.garden("--timing")
        self.assertEqual((code, out, err), (0, "timing: 0 of 0 runs measured\n", ""))

    def test_a_stage_absent_from_the_config_comes_last(self):
        self.first_example()
        self.assertEqual(self.record_line(self.timed_line())[0], 0)
        path = self.state() / "ramp-log.yml"
        path.write_text(path.read_text().replace('"audit"', '"zeta"').replace('"draft"', '"alpha-draft"'))
        code, out, err = self.garden("--timing", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([s["stage"] for s in json.loads(out)["timing"]["stages"]],
                         ["build", "check", "ship", "alpha-draft", "zeta"])

    def test_refused_combinations(self):
        self.variant()
        for extra in (("models",), ("verify", "1"), ("--html", "-"), ("--model", "m"), ("--model", "m", "--role", "r")):
            with self.subTest(extra=extra):
                code, out, err = self.garden("--timing", *extra)
                self.assertEqual((code, out), (2, ""), err)

    def test_garden_without_timing_is_unchanged(self):
        self.first_example()
        line = self.timed_line()
        measured, unmeasured = self.dir / "measured", self.dir / "unmeasured"
        self.assertEqual(self.record_line(line, state=measured)[0], 0)
        self.assertEqual(self.record_line(untimed(line), state=unmeasured)[0], 0)
        for extra in ((), ("--json",), ("--policy", POLICY)):
            with self.subTest(extra=extra):
                a, b = self.garden(*extra, state=measured), self.garden(*extra, state=unmeasured)
                self.assertEqual(a[0], 0, a[2])
                self.assertEqual(a, b)


class Schema(Timed):
    def test_schema_accepts_the_example_record_and_rejects_a_negative(self):
        self.first_example()
        self.assertEqual(self.record_line(self.timed_line())[0], 0)
        validator = Draft202012Validator(json.loads(SCHEMA.read_text()))
        rec = self.records()[-1]
        validator.validate(rec)
        for name, value in (("run_wall_s", -1), ("stage_queue_s", {"build": -1}), ("gate_wait_s", {"ship-go": 1.5})):
            with self.subTest(name=name):
                self.assertFalse(validator.is_valid(rec | {name: value}))


class Classifier(Timed):
    """Generated logs: the no-units sum and the three record invariants hold for every timing."""

    def test_sums_hold_for_generated_times(self):
        gaps = (0, 1, 7, 60)
        steps = ("draft:started", "draft:passed", "draft-approval=rejected", "draft:started", "draft:passed",
                 "draft-approval=approved", "build:started", "build:passed")
        for combo in itertools.islice(itertools.product(gaps, repeat=4), 0, None, 17):
            with self.subTest(combo=combo):
                self.log.unlink(missing_ok=True)
                at, t = [0], 0
                for i in range(len(steps)):
                    t += combo[i % 4]
                    at.append(t)
                self.build("draft-first", FIRST_FACTS, steps, at)
                f = flags(self.timed_line("--aborted"))
                total = sum(sum(f.get(k, {}).values()) for k in ("--stage-duration", "--stage-queue", "--gate-wait"))
                self.assertEqual(total, f["--wall"][""])
                for stage, retry in f.get("--stage-retry", {}).items():
                    self.assertLessEqual(retry, f["--stage-duration"][stage])


SECOND_FACTS = ("risky=false", "needs_audit=false", "docs_only=false")
# FIRST_STEPS cut after the first gate, then two external signals: an aborted run of 5000 s
CUT_STEPS = FIRST_STEPS[:3] + ("external:ci/build", "external:ci/done")
CUT_AT = (0, 60, 660, 4260, 4900, 5000)


class Attribution(Timed):
    """garden --timing --link/--phase: linked runs counted once, labels from the run logs, opt in only."""

    def setUp(self):
        super().setUp()
        self.logs = self.dir / "logs"
        self.logs.mkdir()

    def make(self, task, shift=0, layout="current", record=True, cut=False):
        """A run log shifted by `shift` seconds, recorded as `task` and copied under --run-logs."""
        if cut:
            self.build("draft-first", FIRST_FACTS, CUT_STEPS, tuple(a + shift for a in CUT_AT))
            line = self.timed_line("--aborted")
        else:
            self.build("change", SECOND_FACTS, SECOND_STEPS, tuple(a + shift for a in SECOND_AT))
            line = self.timed_line()
        if record:
            code, _, err = self.record_line(line, task=task)
            self.assertEqual(code, 0, err)
        dest = self.logs / task / "run.jsonl" if layout == "current" else self.logs / f"{task}.jsonl"
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(self.log.read_bytes())
        return dest

    def attr(self, *extra):
        code, out, err = self.garden("--timing", "--json", "--run-logs", self.logs, *extra)
        self.assertEqual((code, err), (0, ""), out)
        return json.loads(out)["timing"]["attribution"]

    def group(self, *extra):
        rep = self.attr(*extra)
        self.assertEqual(len(rep["groups"]), 1)
        return rep, rep["groups"][0]

    def test_without_the_flags_the_report_is_unchanged(self):
        self.make("a")
        self.make("b", 1000, layout="legacy")
        plain_text, plain_json = self.garden("--timing"), self.garden("--timing", "--json")
        self.assertEqual(plain_text[0], 0)
        code, out, err = self.garden("--timing", "--run-logs", self.logs, "--link", "a,b")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith(plain_text[1] + "\n"), out)
        got = json.loads(self.garden("--timing", "--json", "--run-logs", self.logs, "--link", "a,b")[1])
        del got["timing"]["attribution"]
        self.assertEqual(got, json.loads(plain_json[1]))
        self.assertNotIn("attribution", plain_json[1])

    def test_partial_overlap_counted_once(self):
        self.make("a")
        self.make("b", 1000, layout="legacy")  # both layouts in one group
        rep, g = self.group("--link", "a,b")
        self.assertEqual((rep["separate_wall_s"], rep["attributed_wall_s"], rep["overlap_s"]), (3240, 2620, 620))
        self.assertEqual((g["covered"], g["coverage"], g["union_s"], g["gap_s"]), (["a", "b"], "complete", 2620, 0))
        self.assertEqual((g["excluded"], g["excluded_wall_s"], rep["missing_records"]), ([], 0, []))

    def test_nested_run_adds_nothing(self):
        self.make("outer", cut=True)
        self.make("inner", 1000)
        rep, g = self.group("--link", "inner,outer")
        self.assertEqual((rep["separate_wall_s"], rep["attributed_wall_s"], g["union_s"]), (6620, 5000, 5000))

    def test_disjoint_runs_keep_both_walls_and_show_the_gap(self):
        self.make("a")
        self.make("b", 5000)
        rep, g = self.group("--link", "a,b")
        self.assertEqual((rep["attributed_wall_s"], rep["overlap_s"], g["union_s"], g["gap_s"]), (3240, 0, 3240, 3380))

    def test_overlapping_runs_are_not_grouped_without_link(self):
        self.make("a")
        self.make("b", 1000)
        rep = self.attr("--phase", "work=build")
        self.assertEqual((rep["separate_wall_s"], rep["attributed_wall_s"], rep["groups"]), (3240, 3240, []))
        self.assertEqual((rep["phases"]["units"], rep["phases"]["base_s"]), (2, 3240))

    def test_unusable_members_are_left_out_and_disclosed(self):
        self.make("good")
        self.make("nolog", 100).unlink()
        mismatch = self.make("mismatch", 200)
        mismatch.write_text(mismatch.read_text().rsplit("\n", 2)[0] + "\n")  # drop the last event
        badts = self.make("badts", 300)
        lines = badts.read_text().splitlines()
        lines[1], lines[2] = lines[1].replace(lines[1].split('"ts": "')[1].split('"')[0], "2025-01-01T00:00:00+00:00"), lines[2]
        badts.write_text("\n".join(lines) + "\n")
        badlog = self.make("badlog", 400)
        badlog.write_text("not json\n")
        self.make("norecord", 500, record=False)
        rep, g = self.group("--link", "good,nolog,mismatch,badts,badlog,norecord")
        self.assertEqual(g["coverage"], "partial")
        self.assertEqual({e["task"]: e["reason"] for e in g["excluded"]},
                         {"nolog": "no-log", "mismatch": "wall-mismatch", "badts": "bad-ts", "badlog": "bad-log",
                          "norecord": "no-record"})
        self.assertEqual((g["covered"], g["separate_s"], g["union_s"], g["overlap_s"]), (["good"], 1620, 1620, 0))
        self.assertEqual((g["excluded_wall_s"], rep["excluded_wall_s"]), (4 * 1620, 4 * 1620))
        self.assertEqual(rep["missing_records"], ["norecord"])
        # left-out walls stay in the separate total; nothing is removed for them
        self.assertEqual((rep["separate_wall_s"], rep["attributed_wall_s"]), (5 * 1620, 5 * 1620))

    def test_no_member_usable(self):
        self.make("a").unlink()
        self.make("b", 100).unlink()
        rep, g = self.group("--link", "a,b")
        self.assertEqual((g["coverage"], g["union_s"], g["overlap_s"], g["excluded_wall_s"]), ("none", 0, 0, 3240))
        self.assertEqual(rep["attributed_wall_s"], 3240)

    def test_layouts_and_direct_paths_only(self):
        self.make("both")
        (self.logs / "both.jsonl").write_bytes((self.logs / "both" / "run.jsonl").read_bytes())
        self.make("legacy", 100, layout="legacy")
        rep, g = self.group("--link", "both,legacy,../legacy")
        self.assertEqual({e["task"]: e["reason"] for e in g["excluded"]},
                         {"both": "two-logs", "../legacy": "no-record"})
        self.assertEqual(g["covered"], ["legacy"])

    def test_stage_labels_match_stage_duration(self):
        self.make("a")
        self.make("b", 1000)
        recs = [r for r in self.records() if "stage_duration_s" in r]
        self.assertEqual(len(recs), 2)
        ph = self.attr("--phase", "work=build")["phases"]
        self.assertEqual(ph["labels"][0]["seconds"], sum(r["stage_duration_s"]["build"] for r in recs))
        self.assertEqual(ph["unlabelled_s"], ph["base_s"] - ph["labels"][0]["seconds"])

    def test_first_label_wins_a_shared_second(self):
        self.make("a")
        ph = self.attr("--phase", "work=build", "--phase", "after=build,check,ship", "--phase", "none=audit")["phases"]
        rows = {r["label"]: r for r in ph["labels"]}
        self.assertEqual((rows["work"]["seconds"], rows["work"]["shared_s"]), (580, 0))
        self.assertEqual((rows["after"]["seconds"], rows["after"]["shared_s"]), (600, 580))
        self.assertEqual((rows["none"]["seconds"], rows["none"]["runs_with"]), (0, 0))
        self.assertEqual(sum(r["seconds"] for r in ph["labels"]) + ph["unlabelled_s"], ph["base_s"])

    def test_linked_runs_give_labels_once(self):
        self.make("a")
        self.make("b")  # the same times: every second shared
        ph = self.attr("--link", "a,b", "--phase", "work=build")["phases"]
        self.assertEqual((ph["units"], ph["runs"], ph["base_s"], ph["labels"][0]["seconds"]), (1, 2, 1620, 580))

    def test_external_pairs(self):
        self.make("cut", cut=True)
        ph = self.attr("--phase", "ci=external:ci/build..external:ci/done",
                       "--phase", "never=external:ci/done..external:ci/merged")["phases"]
        rows = {r["label"]: r for r in ph["labels"]}
        self.assertEqual((rows["ci"]["seconds"], rows["ci"]["open"]), (100, 0))
        self.assertEqual((rows["never"]["seconds"], rows["never"]["open"], rows["never"]["runs_with"]), (0, 1, 0))

    def test_stage_labels_need_a_replayable_log(self):
        path = self.make("a")
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events[8]["stage"] = "ship"  # ship starts before its gate: valid lines the replay refuses
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        ph = self.attr("--phase", "work=build")["phases"]
        self.assertEqual([(e["task"], e["reason"]) for e in ph["excluded"]], [("a", "replay-refused")])
        self.assertEqual((ph["units"], ph["excluded_wall_s"]), (0, 1620))
        ph = self.attr("--phase", "ci=external:ci/build..external:ci/done")["phases"]
        self.assertEqual((ph["units"], ph["excluded"]), (1, []))  # topic pairs read ts only

    def test_text(self):
        self.make("a")
        self.make("b", 1000)
        self.make("c", 2000).unlink()
        code, out, err = self.garden("--timing", "--run-logs", self.logs, "--link", "a,b,c", "--phase", "work=build")
        self.assertEqual((code, err), (0, ""))
        tail = out[out.index("attribution:"):]
        self.assertEqual(tail, """\
attribution: 1 --link group, wall 81.0 min separate, 70.7 min with each group counted once (10.3 min overlap removed)
not attributed: 27.0 min of linked runs left out, still counted separately; 0 linked task(s) with no measured record
link  runs  covered  separate  union  overlap  gap  excluded  coverage
1        3        2      54.0   43.7     10.3  0.0      27.0  partial
link 1: a, b, c
link 1 left out: c (no-log, 27.0 min)

phases: 2 runs with logs in 1 unit, 43.7 min; a second claimed by two labels goes to the one given first
phase       runs  intervals  minutes  shared  outside  open  untimed  rule
work           2          8     19.3     0.0      0.0     0        0  build
unlabelled                      24.3
phases left out (27.0 min): c (no-log, 27.0 min)
""")

    def externals(self, task, *signals, start=0):
        """A run of external signals (topic, key, payload, seconds), recorded as `task`, starting at `start`."""
        self.log.unlink(missing_ok=True)
        self.start("draft-first", *FIRST_FACTS)
        self.steps("draft:started")
        for topic, key, payload, _at in signals:
            args = ("--external", topic) + (("--key", key) if key else ()) + ("--data", json.dumps(payload))
            code, out, err = self.record(*args)
            self.assertEqual((code, err), (0, ""), out)
        self.retime(start, start, *(s[3] for s in signals))
        code, _, err = self.record_line(self.timed_line("--aborted"), task=task)
        self.assertEqual(code, 0, err)
        dest = self.logs / task / "run.jsonl"
        dest.parent.mkdir()
        dest.write_bytes(self.log.read_bytes())

    def at(self, seconds):
        return {"at": (BASE + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")}

    def test_external_pairs_match_by_key(self):
        self.externals("k", ("batch.open", "x", {}, 10), ("batch.open", "y", {}, 20),
                       ("batch.close", "x", {}, 30), ("batch.close", "z", {}, 40), ("batch.close", "y", {}, 60),
                       ("batch.open", "w", {}, 70), ("batch.close", None, {}, 80))
        row = self.attr("--phase", "s=external:batch.open..external:batch.close")["phases"]["labels"][0]
        # x 10-30 and y 20-60, never x 10 to y's done; z never started; w never done; keyless never started
        self.assertEqual((row["intervals"], row["seconds"], row["open"], row["untimed"]), (2, 50, 1, 0))

    def test_event_time_reads_the_payload(self):
        self.externals("e", ("batch.open", "a", self.at(100), 100), ("batch.close", "a", self.at(250), 300),
                       ("batch.open", "b", {}, 400), ("batch.close", "b", self.at(450), 500),
                       ("batch.open", "c", {"at": "soon"}, 600), ("batch.close", "c", self.at(650), 700),
                       ("batch.open", "d", self.at(800), 800), ("batch.close", "d", self.at(790), 900),
                       ("batch.open", "f", self.at(-50), 950), ("batch.close", "f", self.at(50), 1000))
        rule = "s=external:batch.open..external:batch.close"
        by_ts = self.attr("--phase", rule)["phases"]["labels"][0]
        self.assertEqual((by_ts["seconds"], by_ts["intervals"], by_ts["untimed"]), (200 + 100 + 100 + 100 + 50, 5, 0))
        ph = self.attr("--phase", rule, "--event-time", "at")["phases"]
        row = ph["labels"][0]
        # a: 150 s; b: no start time; c: start does not parse; d: ends before it starts; f: half before the log
        self.assertEqual((row["seconds"], row["intervals"], row["untimed"], row["outside_s"]), (200, 2, 3, 50))
        self.assertEqual((ph["event_time"], ph["base_s"] - row["seconds"]), ("at", ph["unlabelled_s"]))
        code, out, err = self.garden("--timing", "--run-logs", self.logs, "--phase", rule, "--event-time", "at")
        self.assertIn("external pairs timed by payload field 'at', not the line ts", out)

    def test_a_payload_time_counts_only_inside_its_own_run(self):
        # linked a 0-100 s and b 100-200 s; b's only pair is timed 10-50 s, inside a's span but not b's
        self.externals("a", ("batch.open", "q", {}, 100))
        self.externals("b", ("batch.open", "r", self.at(10), 150), ("batch.close", "r", self.at(50), 200), start=100)
        ph = self.attr("--link", "a,b", "--phase", "s=external:batch.open..external:batch.close",
                       "--event-time", "at")["phases"]
        row = ph["labels"][0]
        self.assertEqual((row["seconds"], row["outside_s"], row["open"]), (0, 40, 1))
        self.assertEqual((ph["base_s"], ph["unlabelled_s"]), (200, 200))

    def test_clipped_intervals_are_deduplicated_then_ranked(self):
        # linked a 0-100 s and b 50-200 s. a: x 60-90, w 80-140 (100-140 past a's end).
        # b: y 60-90 (x again), z 250-300 (past both), v 10-40 (inside a's span, before b's).
        self.externals("a", ("batch.open", "x", self.at(60), 10), ("batch.close", "x", self.at(90), 20),
                       ("batch.open", "w", self.at(80), 30), ("batch.close", "w", self.at(140), 100))
        self.externals("b", ("batch.open", "y", self.at(60), 60), ("batch.close", "y", self.at(90), 70),
                       ("batch.open", "z", self.at(250), 80), ("batch.close", "z", self.at(300), 90),
                       ("batch.open", "v", self.at(10), 100), ("batch.close", "v", self.at(40), 200), start=50)
        rule = "external:batch.open..external:batch.close"
        ph = self.attr("--link", "a,b", "--phase", f"s={rule}", "--phase", f"t={rule}", "--event-time", "at")["phases"]
        first, second = ph["labels"]
        # credited: a 60-100, b 60-90, once: 40 s. Raw union 10-40, 60-140, 250-300 is 160 s, so 120 s outside.
        self.assertEqual((first["seconds"], first["shared_s"], first["outside_s"], first["intervals"]), (40, 0, 120, 5))
        self.assertEqual((second["seconds"], second["shared_s"], second["outside_s"]), (0, 40, 120))
        self.assertEqual((ph["base_s"], ph["unlabelled_s"]), (200, 160))

    def restart(self, path, **over):
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events[0] |= over
        path.write_text("".join(json.dumps(e) + "\n" for e in events))

    def test_a_log_from_another_project_or_config_is_left_out(self):
        self.make("a")
        self.restart(self.make("b", 1000), project="other")
        self.restart(self.make("c", 2000), factory_sha256="d" * 64)
        rep, g = self.group("--link", "a,b,c")
        self.assertEqual({e["task"]: e["reason"] for e in g["excluded"]}, {"b": "project-mismatch", "c": "pin-mismatch"})
        self.assertEqual((g["coverage"], g["excluded_wall_s"], rep["overlap_s"]), ("partial", 3240, 0))
        self.assertEqual((rep["separate_wall_s"], rep["attributed_wall_s"]), (4860, 4860))

    def test_stage_labels_need_the_config_the_log_was_written_under(self):
        self.make("a")
        self.make("b", 1000)
        self.cfg.write_text(self.cfg.read_text() + "\n# edited\n")
        rep = self.attr("--link", "a,b", "--phase", "work=build",
                        "--phase", "never=external:batch.open..external:batch.close")
        # the wall still groups: the logs match their records
        self.assertEqual((rep["groups"][0]["coverage"], rep["attributed_wall_s"]), ("complete", 2620))
        ph = rep["phases"]
        self.assertEqual([(e["task"], e["reason"]) for e in ph["excluded"]],
                         [("a", "config-mismatch"), ("b", "config-mismatch")])
        self.assertEqual((ph["units"], ph["base_s"], ph["excluded_wall_s"]), (0, 0, 3240))
        # external pairs alone read no stages, so the config does not matter
        ph = self.attr("--link", "a,b", "--phase", "never=external:batch.open..external:batch.close")["phases"]
        self.assertEqual((ph["units"], ph["base_s"], ph["excluded"]), (1, 2620, []))

    def test_policy_and_role_abbreviations_still_parse(self):
        self.make("a")
        self.assertEqual(self.garden("--p", POLICY), self.garden("--policy", POLICY))
        self.assertEqual(self.garden("--model", "m", "--r", "x"), self.garden("--model", "m", "--role", "x"))
        self.assertEqual(self.garden("--p", POLICY)[0], 0)

    def test_usage_errors(self):
        self.make("a")
        self.make("b", 100)
        logs = str(self.logs)
        cases = (
            (("--run-logs", logs, "--link", "a,b"), "only with --timing"),
            (("--timing", "--run-logs", logs), "give --link, --phase or --pre-start"),
            (("--pre-start",), "--pre-start: only with --timing"),
            (("--run-logs", logs, "--pre-start"), "--run-logs, --pre-start: only with --timing"),
            (("--timing", "--pre-start"), "--pre-start: needs --run-logs"),
            (("--timing", "--pre-start", "--run-logs", self.dir / "absent"), "not a directory"),
            (("--timing", "--link", "a,b"), "needs --run-logs"),
            (("--timing", "--phase", "w=build"), "needs --run-logs"),
            (("--timing", "--run-logs", self.dir / "absent", "--link", "a,b"), "not a directory"),
            (("--timing", "--run-logs", logs, "--link", "a"), "two or more"),
            (("--timing", "--run-logs", logs, "--link", "a,a"), "two or more"),
            (("--timing", "--run-logs", logs, "--link", "a,,b"), "two or more"),
            (("--timing", "--run-logs", logs, "--link", "a,b", "--link", "b,c"), "already in"),
            (("--timing", "--run-logs", logs, "--phase", "Work=build"), "LABEL="),
            (("--timing", "--run-logs", logs, "--phase", "w"), "LABEL="),
            (("--timing", "--run-logs", logs, "--phase", "w=build", "--phase", "w=check"), "given twice"),
            (("--timing", "--run-logs", logs, "--phase", "w=Build"), "not a stage id"),
            (("--timing", "--run-logs", logs, "--phase", "w=stage:build..external:x"), "external:TOPIC"),
            (("--timing", "--run-logs", logs, "--phase", "w=external:a..external:b..external:c"), "external:TOPIC"),
            (("--event-time", "at"), "only with --timing"),
            (("--timing", "--run-logs", logs, "--phase", "w=build", "--event-time", "at"), "external:TOPIC"),
            (("--timing", "--run-logs", logs, "--link", "a,b", "--event-time", "at"), "external:TOPIC"),
            (("--timing", "--run-logs", logs, "--phase", "w=external:a..external:b", "--event-time", "a.b"),
             "payload field"),
        )
        for extra, reason in cases:
            with self.subTest(extra=extra):
                code, out, err = self.garden(*extra)
                self.assertEqual((code, out), (2, ""), err)
                self.assertIn(reason, err)


START = 1000
RECEIVED, DISPATCHED, BLOCKED, UNBLOCKED = "request.received", "orchestrator.dispatched", "run.blocked", "run.unblocked"


class PreStart(Timed):
    """garden --timing --pre-start: seconds before a log's start line, from stamps that carry the
    real time in payload.at. Every run here starts at START and writes its stamps 5 s later."""

    externals, at, attr = Attribution.externals, Attribution.at, Attribution.attr

    def setUp(self):
        super().setUp()
        self.logs = self.dir / "logs"
        self.logs.mkdir()

    def stamped(self, task, *stamps):
        """A run whose external lines carry `stamps`: (topic, key, payload)."""
        self.externals(task, *((topic, key, payload, START + 5) for topic, key, payload in stamps), start=START)

    def pre(self, *extra):
        return self.attr("--pre-start", *extra)["pre_start"]

    def one(self, *stamps):
        """The row of a single run with these stamps, without its task and wall; None when not stamped."""
        self.stamped("r", *stamps)
        rep = self.pre()
        self.assertEqual((rep["runs"], rep["excluded"]), (1, []))
        if not rep["rows"]:
            self.assertEqual((rep["stamped"], rep["unstamped"], rep["pre_start_s"]), (0, ["r"], 0))
            self.assertFalse({"intake_s", "owner_wait_s", "spawn_s"} & set(rep))
            return None
        row = dict(rep["rows"][0])
        # one stamped run: the totals are its row, a part it lacks left out of both
        self.assertEqual({k: v for k, v in rep.items() if k.endswith("_s") or k == "untimed"},
                         {k: v for k, v in row.items() if k != "task"})
        self.assertEqual((row.pop("task"), row.pop("run_wall_s"), rep["stamped"], rep["unstamped"]), ("r", 5, 1, []))
        self.assertEqual(sum(row.get(k, 0) for k in ("intake_s", "owner_wait_s", "spawn_s")), row["pre_start_s"])
        return row

    def test_no_stamps(self):
        self.assertIsNone(self.one(("ci/build", None, self.at(400))))
        plain = self.garden("--timing", "--json")
        self.assertNotIn("pre_start", plain[1])
        code, out, err = self.garden("--timing", "--run-logs", self.logs, "--pre-start")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith(self.garden("--timing")[1] + "\n"), out)
        self.assertEqual(out[out.index("before start:"):], """\
before start: 0 of 1 run with logs stamped, 0.0 min before their start lines (their wall from start: 0.0 min)
not stamped: r
""")

    def test_received_only(self):
        self.assertEqual(self.one((RECEIVED, None, self.at(400))), {"pre_start_s": 600, "intake_s": 600, "untimed": 0})

    def test_received_and_dispatched(self):
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (DISPATCHED, None, self.at(900))),
                         {"pre_start_s": 600, "intake_s": 500, "spawn_s": 100, "untimed": 0})

    def test_a_blocked_span_before_start(self):
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (BLOCKED, "q1", self.at(500)),
                                  (UNBLOCKED, "q1", self.at(700)), (DISPATCHED, None, self.at(900))),
                         {"pre_start_s": 600, "intake_s": 300, "owner_wait_s": 200, "spawn_s": 100, "untimed": 0})

    def test_a_wait_open_at_start_ends_there(self):
        want = {"pre_start_s": 600, "intake_s": 400, "owner_wait_s": 200, "untimed": 0}
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (BLOCKED, "q1", self.at(800))), want)
        # answered after start: the same wait, cut at start
        (self.logs / "r" / "run.jsonl").unlink()
        (self.logs / "r").rmdir()
        self.state().joinpath("ramp-log.yml").unlink()
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (BLOCKED, "q1", self.at(800)),
                                  (UNBLOCKED, "q1", self.at(START + 100))), want)

    def test_a_wait_that_ends_at_the_origin_is_outside_the_stretch(self):
        self.assertEqual(self.one((BLOCKED, "q1", self.at(300)), (RECEIVED, None, self.at(400)),
                                  (UNBLOCKED, "q1", self.at(400))),
                         {"pre_start_s": 600, "intake_s": 600, "untimed": 0})

    def test_an_open_wait_reaches_into_no_stretch_when_the_request_arrives_at_start(self):
        self.assertEqual(self.one((BLOCKED, "q1", self.at(300)), (RECEIVED, None, self.at(START))),
                         {"pre_start_s": 0, "intake_s": 0, "untimed": 0})

    def test_a_zero_second_wait_inside_the_stretch_is_a_measured_zero(self):
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (BLOCKED, "q1", self.at(500)),
                                  (UNBLOCKED, "q1", self.at(500))),
                         {"pre_start_s": 600, "intake_s": 600, "owner_wait_s": 0, "untimed": 0})

    def test_waits_that_overlap_count_once_and_split_at_dispatch(self):
        # q1 500-700 and q2 600-800 cover 500-800; dispatch at 650 leaves 100 s of intake and 200 s of spawn
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (BLOCKED, "q1", self.at(500)),
                                  (BLOCKED, "q2", self.at(600)), (DISPATCHED, None, self.at(650)),
                                  (UNBLOCKED, "q1", self.at(700)), (UNBLOCKED, "q2", self.at(800))),
                         {"pre_start_s": 600, "intake_s": 100, "owner_wait_s": 300, "spawn_s": 200, "untimed": 0})

    def test_an_unparseable_or_missing_at_is_no_stamp(self):
        # the lines were written 5 s after start; that ts is never used in place of the payload time
        for payload in ({"at": "soon"}, {}, {"at": 400}, {"when": self.at(400)["at"]}):
            with self.subTest(payload=payload):
                self.assertIsNone(self.one((RECEIVED, None, payload)))
                (self.logs / "r" / "run.jsonl").unlink()
                (self.logs / "r").rmdir()
                self.state().joinpath("ramp-log.yml").unlink()
        # beside a good received stamp: no spawn from a bad dispatch, no seconds from a wait missing an end
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (DISPATCHED, None, {"at": "later"}),
                                  (BLOCKED, "q1", self.at(500)), (UNBLOCKED, "q1", {}),
                                  (BLOCKED, "q2", {"at": "x"}), (BLOCKED, "q3", self.at(700)),
                                  (UNBLOCKED, "q3", self.at(650))),
                         {"pre_start_s": 600, "intake_s": 600, "untimed": 3})

    def test_a_stamp_dated_after_start_is_ignored(self):
        # dated 3 s after start, on a line written 5 s after it
        self.assertIsNone(self.one((RECEIVED, None, self.at(START + 3))))
        (self.logs / "r" / "run.jsonl").unlink()
        (self.logs / "r").rmdir()
        self.state().joinpath("ramp-log.yml").unlink()
        # a dispatch after start or before the request, and a wait that began after start, add nothing
        self.assertEqual(self.one((RECEIVED, None, self.at(400)), (DISPATCHED, None, self.at(START + 2)),
                                  (DISPATCHED, None, self.at(300)), (BLOCKED, "q1", self.at(START + 1)),
                                  (UNBLOCKED, "q1", self.at(START + 4))),
                         {"pre_start_s": 600, "intake_s": 600, "untimed": 0})

    def test_the_earliest_received_stamp_before_start_is_the_origin(self):
        self.assertEqual(self.one((RECEIVED, None, self.at(500)), (RECEIVED, None, self.at(START + 1)),
                                  (RECEIVED, None, self.at(400)), (RECEIVED, None, {"at": "never"})),
                         {"pre_start_s": 600, "intake_s": 600, "untimed": 0})

    def test_the_record_and_the_plain_report_do_not_change(self):
        self.stamped("r", (RECEIVED, None, self.at(400)), (DISPATCHED, None, self.at(900)))
        self.assertEqual(timing(self.timed_line("--aborted")), "--wall 5 --stage-duration draft=5")
        self.assertEqual(self.records()[-1]["run_wall_s"], 5)
        self.assertNotIn("pre_start", json.dumps(self.records()))
        with_flag = json.loads(self.garden("--timing", "--json", "--run-logs", self.logs, "--pre-start")[1])
        del with_flag["timing"]["attribution"]
        self.assertEqual(with_flag, json.loads(self.garden("--timing", "--json")[1]))

    def test_totals_cover_the_stamped_runs_and_name_the_rest(self):
        self.stamped("a", (RECEIVED, None, self.at(400)), (DISPATCHED, None, self.at(900)))
        self.stamped("b", (RECEIVED, None, self.at(700)), (BLOCKED, "q", self.at(800)), (UNBLOCKED, "q", self.at(950)))
        self.stamped("c", ("ci/build", None, {}))
        self.stamped("d", (RECEIVED, None, self.at(100)))
        (self.logs / "d" / "run.jsonl").unlink()
        rep = self.pre("--link", "a,b")
        self.assertEqual((rep["runs"], rep["stamped"], rep["unstamped"]), (3, 2, ["c"]))
        self.assertEqual(rep["excluded"], [{"task": "d", "reason": "no-log", "wall_s": 5}])
        # a linked group shares no seconds here: each run counts its own stretch
        self.assertEqual({k: rep[k] for k in ("pre_start_s", "intake_s", "owner_wait_s", "spawn_s", "run_wall_s", "untimed")},
                         {"pre_start_s": 900, "intake_s": 650, "owner_wait_s": 150, "spawn_s": 100, "run_wall_s": 10,
                          "untimed": 0})
        self.assertEqual([r["task"] for r in rep["rows"]], ["a", "b"])
        note = "each run counts its own stretch here; --link does not merge them\n"
        linked = self.garden("--timing", "--run-logs", self.logs, "--pre-start", "--link", "a,b")[1]
        self.assertEqual(linked[linked.index("before start:"):].splitlines(keepends=True)[1], note)
        code, out, err = self.garden("--timing", "--run-logs", self.logs, "--pre-start")
        self.assertNotIn(note, out)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out[out.index("before start:"):], """\
before start: 2 of 3 runs with logs stamped, 15.0 min before their start lines (their wall from start: 0.2 min)
run  before  intake  owner wait  spawn  wall  untimed
a      10.0     8.3           -    1.7   0.1        0
b       5.0     2.5         2.5      -   0.1        0
not stamped: c
before start left out: d (no-log, 0.1 min)
""")

    def test_parts_add_up_for_generated_stamps(self):
        from tests.helpers import _cli_main
        _cli_main()  # puts lib/ on sys.path
        from factory.next_cmd import pre_start

        def ext(topic, seconds, key=None):
            ev = {"event": "external", "topic": topic, "payload": self.at(seconds), "ts": BASE.isoformat()}
            return ev | ({"key": key} if key else {})

        marks = (300, 450, 600, 990, 1000, 1010)
        start = {"event": "start", "ts": (BASE + timedelta(seconds=START)).isoformat()}
        for d, b1, u1, b2, u2 in itertools.islice(itertools.product(marks, repeat=5), 0, None, 7):
            with self.subTest(at=(d, b1, u1, b2, u2)):
                got = pre_start([start, ext(RECEIVED, 400), ext(DISPATCHED, d), ext(BLOCKED, b1, "x"),
                                 ext(BLOCKED, b2, "y"), ext(UNBLOCKED, u1, "x"), ext(UNBLOCKED, u2, "y")])
                parts = [got.get(k, 0) for k in ("intake_s", "owner_wait_s", "spawn_s")]
                self.assertEqual(sum(parts), got["pre_start_s"])
                self.assertEqual(got["pre_start_s"], 600)
                self.assertTrue(all(p >= 0 for p in parts), got)
