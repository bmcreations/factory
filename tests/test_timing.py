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
