"""factory next --unit: units declared in the run log, one result per unit, and failures routed by scope."""
import json
import sys
import unittest

import yaml

from tests.helpers import DEFAULT, LIB, REPO, run, untimed
from tests.test_next import ALPHA, Run

if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from factory.next_cmd import next_load, parse_run_log, replay_run, run_log_problem  # noqa: E402

# the spec's three slices, on alpha's build stage
SLICES = [
    {"id": "build-s0", "stage": "build", "needs": [], "scope": ["src/shared/**"]},
    {"id": "build-s1", "stage": "build", "needs": ["build-s0"], "scope": ["src/alpha/**"]},
    {"id": "build-s2", "stage": "build", "needs": ["build-s0"], "scope": ["src/beta/**"]},
]
# two independent build units, each with its own check unit
PAIRS = [
    {"id": "build-a", "stage": "build", "scope": ["src/alpha/**"]},
    {"id": "build-b", "stage": "build", "scope": ["src/beta/**"]},
    {"id": "check-a", "stage": "check", "needs": ["build-a"]},
    {"id": "check-b", "stage": "check", "needs": ["build-b"]},
]
# the three slices, with a check unit and an audit unit behind each of the two later ones
AUDITS = SLICES + [
    {"id": "check-1", "stage": "check", "needs": ["build-s1"]},
    {"id": "check-2", "stage": "check", "needs": ["build-s2"]},
    {"id": "audit-1", "stage": "audit", "needs": ["check-1"]},
    {"id": "audit-2", "stage": "audit", "needs": ["check-2"]},
]
FAIL =("--verdict", "tests-failed", "--reason", "report totals differ", "--evidence", "out/check.log")
PER_PLATFORM = (("produces_diff: true, needs: [draft]}", "produces_diff: true, per_platform: true, needs: [draft]}"),
                ("needs: [build], on_fail: build}", "needs: [build], on_fail: build, per_platform: true}"))


def with_gate(stage_line_end: str, gate: str) -> tuple[str, str]:
    """An edit that gives the one-line stage ending in `stage_line_end` a gates list."""
    return stage_line_end, stage_line_end[:-1] + f", gates: [{gate}]}}"


BUILD_AFTER = with_gate("produces_diff: true, needs: [draft]}", "{id: build-ok, at: after, text: the build is approved}")
CHECK_AFTER = with_gate("needs: [build], on_fail: build}", "{id: check-ok, at: after, text: the checks are approved}")
CHECK_BEFORE = with_gate("needs: [build], on_fail: build}", "{id: check-go, at: before, text: a person says go}")


class Units(Run):
    def units_file(self, units, name="units.json"):
        path = self.dir / name
        path.write_text(json.dumps(units))
        return path

    def declare(self, units, name="units.json"):
        code, out, err = self.record("--units", str(self.units_file(units, name)))
        self.assertEqual((code, err), (0, ""), out)

    def go(self, stage, unit, *results):
        for result in results:
            code, out, err = self.record("--stage", stage, "--unit", unit, "--result", result)
            self.assertEqual((code, err), (0, ""), f"{unit}:{result}: {out}")

    def flunk(self, stage, unit, *scope):
        args = ["--stage", stage, "--unit", unit, "--result", "failed", *FAIL]
        if scope:
            args += ["--scope", *scope]
        code, out, err = self.record(*args)
        self.assertEqual((code, err), (0, ""), out)

    def unit_is(self, unit, line, code=0):
        got = self.n("--unit", unit)
        self.assertEqual(got[:2], (code, f"next: {line}\n"), got[2])

    def unit_json(self, unit):
        code, out, err = self.n("--unit", unit, "--json")
        self.assertIn(code, (0, 1), err)
        return json.loads(out)

    def usage(self, *args, want=""):
        before = self.log.read_bytes() if self.log.exists() else None
        code, out, err = self.n(*args)
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn(want, err)
        if before is not None:
            self.assertEqual(self.log.read_bytes(), before)

    def state(self):
        data = next_load(self.cfg)
        return replay_run(self.log, parse_run_log(self.log, self.log.read_bytes()), data)

    def slices_passed(self):
        """ask change with an audit: the three slices declared, started and passed."""
        self.start("change", "needs_audit=true")
        self.declare(SLICES)
        for u in ("build-s0", "build-s1", "build-s2"):
            self.go("build", u, "started", "passed")

    def pairs_passed(self, *edits):
        self.variant(*edits) if edits else None
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        for b, c in (("build-a", "check-a"), ("build-b", "check-b")):
            self.go("build", b, "started", "passed")
            self.go("check", c, "started", "passed")


class Declaration(Units):
    def test_seven_files_are_refused_and_write_nothing(self):
        self.start("change", "needs_audit=true")
        cases = {
            "a duplicate id": ([SLICES[0], dict(SLICES[0])], "unit build-s0: a duplicate id"),
            "a stage id": ([{"id": "check", "stage": "build"}], "unit check: the id of a stage"),
            "a stage not in the plan": ([{"id": "draft-1", "stage": "draft"}], "stage draft is not in this run's plan"),
            "a need that names no unit": ([{"id": "build-1", "stage": "build", "needs": ["nowhere"]}],
                                          "unit build-1 needs nowhere, which names no unit"),
            "a need on a later stage": ([{"id": "build-1", "stage": "build", "needs": ["check"]}],
                                        "needs check, a unit of the later stage check"),
            "a cycle": ([{"id": "build-1", "stage": "build", "needs": ["build-2"]},
                         {"id": "build-2", "stage": "build", "needs": ["build-1"]}], "form a cycle"),
            "no unit of the target": ([{"id": "check-1", "stage": "check", "needs": ["start"]}],
                                      "unit check-1 (check, on_fail build) needs no unit of build"),
        }
        for name, (units, want) in cases.items():
            with self.subTest(name):
                self.usage("record", "--units", str(self.units_file(units)), want=want)
        self.next_is("run stage=build attempt=1 of=2 state=ready")

    def test_caps_globs_and_file_shape(self):
        self.start("change")
        many = [{"id": f"build-{i}", "stage": "build"} for i in range(65)]
        wide = [{"id": "build-1", "stage": "build", "needs": [f"n{i}" for i in range(17)]}]
        globs = [{"id": "build-1", "stage": "build", "scope": [f"src/{i}/**" for i in range(17)]}]
        cases = {
            "65 units": (many, "65 units; a file holds at most 64"),
            "17 needs": (wide, "unit build-1: 17 needs; a unit has at most 16"),
            "17 globs": (globs, "unit build-1: 17 scope; a unit has at most 16"),
            "a glob that matches nothing": ([{"id": "build-1", "stage": "build", "scope": ["../x/**"]}],
                                            "can match no path"),
            "an id the pattern refuses": ([{"id": "-bad", "stage": "build"}], "does not fit run-log.v2.schema.json"),
            "an unknown key": ([{"id": "build-1", "stage": "build", "owner": "x"}], "does not fit run-log.v2.schema.json"),
            "an empty file": ([], "declares no unit"),
            "not an array": ({"id": "build-1"}, "expects a JSON array"),
        }
        for name, (units, want) in cases.items():
            with self.subTest(name):
                self.usage("record", "--units", str(self.units_file(units)), want=want)
        bad = self.dir / "bad.json"
        bad.write_text("[{")
        self.usage("record", "--units", str(bad), want="is not valid JSON")
        self.usage("record", "--units", str(self.dir / "missing.json"), want="cannot read --units")

    def test_a_stage_is_declared_once_and_before_it_has_a_result(self):
        self.start("change", "needs_audit=true")
        self.declare(SLICES[:1])
        self.refused("--units", str(self.units_file(SLICES[1:2], "more.json")),
                     reason="build already has declared units; a stage is declared once")
        self.refused("--stage", "build", "--result", "started", reason="name one with --unit")
        self.go("build", "build-s0", "started", "passed")
        self.go("check", "check", "started")
        self.refused("--units", str(self.units_file([{"id": "check-1", "stage": "check"}], "c.json")),
                     reason="check already has a result; declare a stage's units before any of them starts")
        self.assertEqual(self.log.read_text().count('"event": "units"'), 1)

    def test_from_plan_declares_one_unit_per_platform_task(self):
        self.variant(*PER_PLATFORM)
        board = self.dir / "board.json"
        code, _, err = run("plan", "--config", self.cfg, "--ask", "change", "--fact", "needs_audit=true",
                           "--platforms", "alpha,beta", "--board-file", board)
        self.assertEqual(code, 0, err)
        self.start("change", "needs_audit=true")
        code, out, err = self.record("--units", "--from-plan", str(board))
        self.assertEqual((code, out, err), (0, "recorded seq 2\n", ""))
        units = json.loads(self.log.read_text().splitlines()[1])["units"]
        self.assertEqual([(u["id"], u["stage"], u["needs"]) for u in units],
                         [("build-alpha", "build", []), ("build-beta", "build", []),
                          ("check-alpha", "check", ["build-alpha"]), ("check-beta", "check", ["build-beta"])])
        self.next_is("units ready=build-alpha,build-beta running=- held=4 gates=- stopped=-")

    def test_from_plan_on_the_default_file_declares_none(self):
        self.cfg.write_text(DEFAULT.read_text())
        board = self.dir / "board.json"
        code, _, err = run("plan", "--config", self.cfg, "--ask", "change", "--fact", "behavior_change=true",
                           "--board-file", board)
        self.assertEqual(code, 0, err)
        self.start("change", "behavior_change=true")
        before = self.log.read_bytes()
        code, out, err = self.record("--units", "--from-plan", str(board))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("no step has more than one entry", out)
        self.assertEqual(self.log.read_bytes(), before)

    def test_from_plan_that_is_not_a_board_file(self):
        self.start()
        self.usage("record", "--units", "--from-plan", str(self.units_file({"x": 1}, "b.json")),
                   want="not a `factory plan --board-file` file")
        for needs in ([{}], [["build-alpha"]], [None], "build-alpha"):
            with self.subTest(needs=needs):
                board = [{"key": "build-alpha", "labels": {"step": "build"}, "needs": []},
                         {"key": "build-beta", "labels": {"step": "build"}, "needs": needs}]
                self.usage("record", "--units", "--from-plan", str(self.units_file(board, "b.json")),
                           want="not a `factory plan --board-file` file")


class NothingToDeclare(Units):
    """`--units --from-plan` on a board with one entry per step declares nothing. It is still a
    record: it writes nothing while the run is open and is refused once the run is over."""

    STOPPED = "the run has stopped; another try needs a new run log"
    GATE_STOP = "stop gate=check-go stage=check reason=gate-rejected"

    def board(self, *facts):
        """The `plan --board-file` file of self.cfg for ask change: one entry per step."""
        board = self.dir / "board.json"
        code, _, err = run("plan", "--config", self.cfg, "--ask", "change", *[a for f in facts for a in ("--fact", f)],
                           "--board-file", board)
        self.assertEqual(code, 0, err)
        self.assertEqual(len({t["labels"]["step"] for t in json.loads(board.read_text())}),
                         len(json.loads(board.read_text())))
        return board

    def nothing_written(self, board):
        before = self.log.read_bytes()
        self.assertEqual(self.record("--units", "--from-plan", str(board)),
                         (0, f"--units --from-plan {board}: no step has more than one entry, so there is no unit "
                             "to declare; nothing written\n", ""))
        self.assertEqual(self.log.read_bytes(), before)

    def over(self, board, reason, action):
        before = self.log.read_bytes()
        got = self.record("--units", "--from-plan", str(board))
        self.assertEqual(got[:2], (1, f"refused: --units --from-plan {board}: {reason}; next: {action}\n"), got[2])
        self.assertEqual(self.log.read_bytes(), before)

    def test_it_is_refused_after_a_rejected_before_gate(self):
        self.variant(CHECK_BEFORE)
        board = self.board("needs_audit=true")
        self.start("change", "needs_audit=true")
        self.nothing_written(board)
        self.rec("build:started")
        self.nothing_written(board)  # a stage runs
        self.rec("build:passed")
        self.next_is("wait gate=check-go stage=check at=before approver=human", code=1)
        self.nothing_written(board)  # a gate waits; the run is open
        self.assertEqual(self.record("--gate", "check-go=rejected")[0], 0)
        self.over(board, self.STOPPED, self.GATE_STOP)
        self.refused("--units", str(self.units_file(SLICES)), reason=self.STOPPED)

    def test_it_is_refused_after_a_rejected_before_gate_on_a_run_with_units(self):
        self.variant(CHECK_BEFORE)
        board = self.board("needs_audit=true")
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        self.go("build", "build-a", "started", "passed")
        self.go("build", "build-b", "started")
        self.nothing_written(board)  # a unit runs
        self.assertEqual(self.record("--gate", "check-go=rejected")[0], 0)
        self.over(board, self.STOPPED, self.GATE_STOP)

    def test_a_stopped_unit_leaves_the_run_open_until_the_gate_is_rejected(self):
        self.variant(CHECK_BEFORE)
        board = self.board("needs_audit=true")
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        self.go("build", "build-b", "started", "passed")
        for n in range(4):
            if n == 2:
                self.assertEqual(self.record("--rescope", "build", "--unit", "build-a")[0], 0)
            self.go("build", "build-a", "started")
            self.flunk("build", "build-a")
        self.next_is("units ready=- running=- held=4 gates=check-go stopped=build-a", code=1)
        self.nothing_written(board)  # one unit has stopped; the run has not
        self.assertEqual(self.record("--gate", "check-go=rejected")[0], 0)
        self.over(board, self.STOPPED, "stop stage=build unit=build-a from=build-a reason=strikes-exhausted")

    def test_it_is_refused_after_the_strikes_run_out(self):
        board = self.board()
        self.start("change")
        for n in range(4):
            if n == 2:
                self.assertEqual(self.record("--rescope", "build")[0], 0)
            self.rec("build:started", "build:failed")
        self.over(board, self.STOPPED, "stop stage=build from=build reason=strikes-exhausted")

    def test_it_is_refused_once_the_run_is_done(self):
        board = self.board()
        self.to_ship()
        self.nothing_written(board)
        self.assertEqual(self.record("--gate", "ship-go=approved")[0], 0)
        self.rec("ship:started", "ship:passed")
        self.over(board, "the run is done", "done")

    def test_a_version_1_log_is_refused_for_its_version_stopped_or_not(self):
        self.variant(CHECK_BEFORE)
        board = self.board()
        version = "this run is log_version 1; units need a run started on log_version 2"
        ts = self.first()["ts"]
        self.write_log(self.first())
        self.over(board, version, "run stage=build attempt=1 of=2 state=ready")
        self.write_log(self.first(), *[dict(e, seq=n, ts=ts) for n, e in enumerate((
            {"event": "stage", "stage": "build", "result": "started"},
            {"event": "stage", "stage": "build", "result": "passed"},
            {"event": "gate", "gate": "check-go", "outcome": "rejected"}), 2)])
        self.next_is(self.GATE_STOP, code=1)
        self.over(board, version, self.GATE_STOP)


class Unreachable(Units):
    def setUp(self):
        super().setUp()
        self.start("draft-first", "needs_audit=true")

    def test_a_check_unit_that_needs_only_the_draft_is_refused(self):
        self.usage("record", "--units", str(self.units_file([{"id": "check-1", "stage": "check", "needs": ["draft"]}])),
                   want="unit check-1 (check, on_fail build) needs no unit of build")

    def test_the_same_unit_with_a_build_unit_behind_it_is_accepted_and_its_failure_counts(self):
        self.declare([{"id": "check-1", "stage": "check", "needs": ["draft", "build"]}])
        self.rec("draft:started", "draft:passed")
        self.record("--gate", "draft-approval=approved")
        self.go("build", "build", "started", "passed")
        self.go("check", "check-1", "started")
        self.flunk("check", "check-1")
        self.unit_is("build", "loop from=check-1 to=build attempt=2 of=2 verdict=tests-failed "
                              "evidence=out/check.log routed=all")
        self.assertEqual(self.state().fails, {"build": 1})

    def test_a_second_file_that_replaces_a_needed_unit(self):
        self.declare([{"id": "check-1", "stage": "check", "needs": ["build"]}])
        self.usage("record", "--units", str(self.units_file(SLICES, "build.json")),
                   want="unit check-1 needs build, which names no unit")


class Facts(Units):
    NO_BUILD = (("  risky: The change is risky.\n", "  risky: The change is risky.\n  no_build: There is no build.\n"),
                ("skip:\n", "skip:\n  - {stage: build, reason: no build, text: may be skipped when there is no build., "
                            "when: {no_build: true}}\n"))

    def test_a_fact_that_would_give_a_unit_a_target_it_has_no_unit_of(self):
        self.variant(*self.NO_BUILD)
        self.start("draft-first", "no_build=true")
        self.declare([{"id": "check-1", "stage": "check", "needs": ["draft"]}])  # target is check itself
        self.refused("--fact", "no_build=false", reason="under the new plan unit check-1 (check, on_fail build) "
                                                        "needs no unit of build")

    def test_a_fact_that_drops_a_stage_a_unit_needs(self):
        self.variant(*self.NO_BUILD)
        self.start("draft-first")
        self.declare([{"id": "check-1", "stage": "check", "needs": ["build"]}])
        self.refused("--fact", "no_build=true", reason="under the new plan unit check-1 needs build, which names no unit")

    def test_a_fact_while_a_unit_runs(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started")
        self.refused("--fact", "risky=true", reason="build-s0 is running; record a fact when no unit runs")
        self.go("build", "build-s0", "passed")
        self.assertEqual(self.record("--fact", "risky=true")[0], 0)


class Routing(Units):
    def test_a_scope_that_matches_one_candidate(self):
        self.slices_passed()
        self.go("check", "check", "started")
        self.flunk("check", "check", "src/beta/report.py")
        self.unit_is("build-s2", "loop from=check to=build-s2 attempt=2 of=2 verdict=tests-failed "
                                 "evidence=out/check.log routed=scope")
        self.unit_is("build-s0", "done unit=build-s0")
        self.unit_is("build-s1", "done unit=build-s1")
        self.unit_is("check", "hold stage=check unit=check needs=build-s2")
        got = self.unit_json("build-s2")
        self.assertEqual(got["failure"], {"unit": "check", "verdict": "tests-failed", "reason": "report totals differ",
                                          "evidence": "out/check.log", "scope": ["src/beta/report.py"]})
        self.assertEqual(self.state().fails, {"build-s2": 1})

    def every_candidate(self, *scope):
        self.slices_passed()
        self.go("check", "check", "started")
        self.flunk("check", "check", *scope)
        self.unit_is("build-s0", "loop from=check to=build-s0 attempt=2 of=2 verdict=tests-failed "
                                 "evidence=out/check.log routed=all")
        # sent back too, but held behind build-s0 until it passes again
        self.unit_is("build-s1", "hold stage=build unit=build-s1 needs=build-s0")
        self.go("build", "build-s0", "started", "passed")
        self.unit_is("build-s1", "loop from=check to=build-s1 attempt=2 of=2 verdict=tests-failed "
                                 "evidence=out/check.log routed=all")
        self.assertEqual(self.state().fails, {"build-s0": 1, "build-s1": 1, "build-s2": 1})

    def test_a_scope_that_matches_none_sends_every_candidate(self):
        self.every_candidate("docs/readme.md")

    def test_no_scope_sends_every_candidate(self):
        self.every_candidate()

    def test_a_unit_that_is_its_own_target(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        self.go("build", "build-s1", "started")
        self.go("build", "build-s2", "started")
        self.flunk("build", "build-s1", "src/alpha/x.py")
        self.unit_is("build-s1", "run stage=build unit=build-s1 attempt=2 of=2 state=ready")
        self.unit_is("build-s2", "run stage=build unit=build-s2 attempt=1 of=2 state=running")
        self.unit_is("build-s0", "done unit=build-s0")
        self.assertEqual(self.state().fails, {"build-s1": 1})


class SentBack(Units):
    def test_running_downstream_stops_and_running_elsewhere_keeps_running(self):
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        for b in ("build-a", "build-b"):
            self.go("build", b, "started", "passed")
        self.go("check", "check-a", "started")
        self.go("check", "check-b", "started")
        self.flunk("check", "check-b", "src/beta/y.py")
        self.unit_is("check-a", "run stage=check unit=check-a attempt=1 of=2 state=running")
        self.unit_is("build-a", "done unit=build-a")
        self.unit_is("check-b", "hold stage=check unit=check-b needs=build-b")
        self.go("check", "check-a", "passed")

    def test_a_target_takes_every_unit_behind_it_back(self):
        self.slices_passed()
        self.assertEqual(self.state().passed, {"start", "build-s0", "build-s1", "build-s2"})
        self.go("check", "check", "started")
        self.flunk("check", "check", "src/shared/lib.py")  # routes to build-s0 only
        self.assertEqual(self.state().passed, {"start"})
        self.assertEqual(self.state().fails, {"build-s0": 1})
        self.unit_is("build-s1", "hold stage=build unit=build-s1 needs=build-s0")
        self.unit_is("check", "hold stage=check unit=check needs=build-s0,build-s1,build-s2")
        self.refused("--stage", "check", "--unit", "check", "--result", "passed", reason="check is not running")

    def test_a_running_sibling_downstream_of_the_target_stops(self):
        self.start("change", "needs_audit=true")
        self.declare(SLICES + [{"id": "check-1", "stage": "check", "needs": ["build-s1"]},
                               {"id": "check-0", "stage": "check", "needs": ["build-s0"]}], "u.json")
        for u in ("build-s0", "build-s1", "build-s2"):
            self.go("build", u, "started", "passed")
        self.go("check", "check-1", "started")
        self.go("check", "check-0", "started")
        self.flunk("check", "check-0")  # target build-s0; build-s1 and check-1 are behind it
        self.unit_is("check-1", "hold stage=check unit=check-1 needs=build-s1")
        self.refused("--stage", "check", "--unit", "check-1", "--result", "passed", reason="check-1 is not running")

    def test_gates_of_a_stage_in_the_set_lose_cleared(self):
        self.pairs_passed(CHECK_AFTER)
        self.next_is("units ready=- running=- held=2 gates=check-ok stopped=-", code=1)
        self.assertEqual(self.record("--gate", "check-ok=approved")[0], 0)
        self.go("audit", "audit", "started")
        self.flunk("audit", "audit", "src/beta/z.py")
        self.go("build", "build-b", "started", "passed")
        self.go("check", "check-b", "started", "passed")
        self.next_is("units ready=- running=- held=2 gates=check-ok stopped=-", code=1)


class Strikes(Units):
    def test_the_fourth_failure_stops_one_unit_while_its_siblings_run(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        self.go("build", "build-s2", "started")
        for n in range(4):
            if n == 2:
                self.unit_is("build-s1", "rescope stage=build unit=build-s1 from=build-s1 left=1 of=1")
                self.assertEqual(self.record("--rescope", "build", "--unit", "build-s1")[0], 0)
            self.go("build", "build-s1", "started")
            self.flunk("build", "build-s1")
        self.unit_is("build-s1", "stop stage=build unit=build-s1 from=build-s1 reason=strikes-exhausted", code=1)
        self.assertEqual(self.unit_json("build-s1")["failure"]["verdict"], "tests-failed")
        self.unit_is("build-s2", "run stage=build unit=build-s2 attempt=1 of=2 state=running")
        self.next_is("units ready=- running=build-s2 held=2 gates=- stopped=build-s1", code=1)
        self.go("build", "build-s2", "passed")
        self.next_is("stop stage=build unit=build-s1 from=build-s1 reason=strikes-exhausted", code=1)
        self.refused("--stage", "check", "--result", "started", reason="the run has stopped")

    def test_a_rescope_that_is_not_offered(self):
        self.start("change")
        self.declare(SLICES)
        self.refused("--rescope", "build", "--unit", "build-s1", reason="no rescope of build-s1 is offered")


class Gates(Units):
    def test_an_after_gate_holds_units_behind_its_stage(self):
        self.variant(BUILD_AFTER)
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        self.go("build", "build-a", "started", "passed")
        self.unit_is("check-a", "hold stage=check unit=check-a needs=build-b")
        self.go("build", "build-b", "started", "passed")
        self.unit_is("check-a", "wait gate=build-ok stage=build unit=check-a at=after approver=human", code=1)
        self.next_is("units ready=- running=- held=4 gates=build-ok stopped=-", code=1)
        self.assertEqual(self.record("--gate", "build-ok=approved")[0], 0)
        self.unit_is("check-a", "run stage=check unit=check-a attempt=1 of=2 state=ready")

    def test_a_rejected_before_gate_stops_every_unit_and_refuses_what_follows(self):
        self.variant(CHECK_BEFORE)
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        self.go("build", "build-a", "started", "passed")
        self.go("build", "build-b", "started")
        self.refused("--gate", "check-go=rejected", "--unit", "check-a", reason="check-go is a before gate")
        self.assertEqual(self.record("--gate", "check-go=rejected")[0], 0)
        stop = "stop gate=check-go stage=check reason=gate-rejected"
        self.next_is(stop, code=1)
        for u in ("build-a", "build-b", "check-a", "audit"):
            self.unit_is(u, stop, code=1)
        self.assertEqual(self.state().passed, {"start", "build-a"})
        self.refused("--stage", "build", "--unit", "build-b", "--result", "passed", reason="the run has stopped")

    def test_a_unit_out_of_strikes_prints_its_own_stop_after_a_before_rejection(self):
        self.variant(CHECK_BEFORE)
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        self.go("build", "build-b", "started", "passed")
        for n in range(4):
            if n == 2:
                self.assertEqual(self.record("--rescope", "build", "--unit", "build-a")[0], 0)
            self.go("build", "build-a", "started")
            self.flunk("build", "build-a")
        self.next_is("units ready=- running=- held=4 gates=check-go stopped=build-a", code=1)
        self.assertEqual(self.record("--gate", "check-go=rejected")[0], 0)
        own = "stop stage=build unit=build-a from=build-a reason=strikes-exhausted"
        self.next_is(own, code=1)
        self.unit_is("build-a", own, code=1)
        self.unit_is("check-b", "stop gate=check-go stage=check reason=gate-rejected", code=1)

    def test_a_rejected_after_gate_sends_back_without_changing_fails(self):
        self.pairs_passed(CHECK_AFTER)
        self.assertEqual(self.record("--gate", "check-ok=rejected", "--unit", "check-b")[0], 0)
        self.unit_is("build-b", "loop from=check-b to=build-b attempt=1 of=2 routed=all")
        self.unit_is("build-a", "done unit=build-a")
        self.unit_is("check-a", "done unit=check-a")
        self.assertEqual(self.state().fails, {})
        self.go("build", "build-b", "started", "passed")
        self.go("check", "check-b", "started", "passed")
        self.assertEqual(self.record("--gate", "check-ok=rejected")[0], 0)
        for b, c in (("build-a", "check-a"), ("build-b", "check-b")):
            self.unit_is(b, f"loop from={c} to={b} attempt=1 of=2 routed=all")
        self.assertEqual(self.state().fails, {})

    def test_an_on_finding_gate_is_raised_while_a_unit_runs(self):
        self.start("change", "needs_audit=true", "risky=true")
        self.declare(SLICES + [{"id": "audit-1", "stage": "audit"}, {"id": "audit-2", "stage": "audit"}], "u.json")
        self.refused("--gate", "audit-findings=raised", reason="no unit of audit is running")
        for u in ("build-s0", "build-s1", "build-s2"):
            self.go("build", u, "started", "passed")
        self.go("check", "check", "started", "passed")
        self.go("audit", "audit-1", "started")
        self.assertEqual(self.record("--gate", "audit-findings=raised")[0], 0)
        self.unit_is("audit-2", "wait gate=audit-findings stage=audit unit=audit-2 at=on-finding approver=human", code=1)
        self.refused("--stage", "audit", "--unit", "audit-1", "--result", "passed",
                     reason="gate audit-findings is waiting for an answer")
        self.assertEqual(self.record("--gate", "audit-findings=approved")[0], 0)
        self.go("audit", "audit-1", "passed")

    def finding_raised(self):
        """audit-1 runs with audit-findings raised while check-2, on the other slice, still runs."""
        self.start("change", "needs_audit=true", "risky=true")
        self.declare(AUDITS)
        for u in ("build-s0", "build-s1", "build-s2"):
            self.go("build", u, "started", "passed")
        self.go("check", "check-1", "started", "passed")
        self.go("check", "check-2", "started")
        self.go("audit", "audit-1", "started")
        self.assertEqual(self.record("--gate", "audit-findings=raised")[0], 0)

    def test_a_raised_gate_stays_when_a_unit_of_its_stage_is_not_sent_back(self):
        self.finding_raised()
        self.flunk("check", "check-2", "src/beta/report.py")  # sends back build-s2, check-2 and audit-2
        self.assertEqual(self.state().raised, {"audit-findings"})
        wait = "wait gate=audit-findings stage=audit unit=audit-1 at=on-finding approver=human"
        self.unit_is("audit-1", wait, code=1)
        self.refused("--stage", "audit", "--unit", "audit-1", "--result", "passed",
                     reason="gate audit-findings is waiting for an answer")
        self.assertEqual(self.record("--gate", "audit-findings=approved")[0], 0)
        self.go("audit", "audit-1", "passed")
        self.assertIn("audit-findings", self.state().cleared)
        # the next send back that reaches audit-2 asks the cleared gate again; audit-1 stays passed
        self.go("build", "build-s2", "started", "passed")
        self.go("check", "check-2", "started")
        self.flunk("check", "check-2", "src/beta/report.py")
        state = self.state()
        self.assertNotIn("audit-findings", state.cleared)
        self.assertIn("audit-1", state.passed)
        self.unit_is("audit-1", "done unit=audit-1")

    def test_a_raised_gate_goes_when_every_unit_of_its_stage_is_sent_back(self):
        self.finding_raised()
        self.flunk("check", "check-2", "src/shared/util.py")  # build-s0: every unit behind it goes back
        self.assertEqual(self.state().raised, set())
        self.unit_is("audit-1", "hold stage=audit unit=audit-1 needs=check-1")
        self.assertEqual(self.unit_json("build-s0")["action"], "loop")

    def test_a_raised_gate_goes_when_no_unit_of_its_stage_still_runs(self):
        self.start("change", "needs_audit=true", "risky=true")
        self.declare(AUDITS + [{"id": "check-1b", "stage": "check", "needs": ["build-s1"]}])
        for u in ("build-s0", "build-s1", "build-s2"):
            self.go("build", u, "started", "passed")
        self.go("check", "check-1", "started", "passed")
        self.go("check", "check-2", "started", "passed")
        self.go("audit", "audit-2", "started", "passed")
        self.go("check", "check-1b", "started")
        self.go("audit", "audit-1", "started")
        self.assertEqual(self.record("--gate", "audit-findings=raised")[0], 0)
        self.flunk("check", "check-1b", "src/alpha/core.py")  # sends back build-s1 and every unit behind it
        state = self.state()
        self.assertIn("audit-2", state.passed)  # outside the set, keeps its state
        self.assertEqual(state.raised, set())
        self.unit_is("audit-1", "hold stage=audit unit=audit-1 needs=check-1")

    def test_unit_with_any_answer_to_a_before_gate_is_refused(self):
        self.variant(CHECK_BEFORE)
        self.start("change", "needs_audit=true")
        self.declare(PAIRS)
        self.go("build", "build-a", "started", "passed")
        wait = "wait gate=check-go stage=check unit=check-a at=before approver=human"
        self.unit_is("check-a", wait, code=1)
        before = self.log.read_bytes()
        for outcome in ("approved", "overridden", "rejected", "raised"):
            with self.subTest(outcome):
                code, out, err = self.record("--gate", f"check-go={outcome}", "--unit", "check-a")
                self.assertEqual((code, err), (1, ""), out)
                self.assertTrue(out.startswith(f"refused: --gate check-go={outcome} --unit check-a: "
                                               "check-go is a before gate"), out)
                self.assertTrue(out.endswith(f"; next: {wait}\n"), out)
                self.assertEqual(self.log.read_bytes(), before)
        self.unit_is("check-a", wait, code=1)


class RunLevel(Units):
    def test_ready_running_stopped_and_a_human_gate(self):
        self.start("change")
        self.declare(SLICES)
        self.next_is("units ready=build-s0 running=- held=4 gates=- stopped=-")
        self.go("build", "build-s0", "started")
        self.next_is("units ready=- running=build-s0 held=4 gates=- stopped=-")
        code, out, _ = self.n("--json")
        self.assertEqual((code, json.loads(out)),
                         (0, {"action": "units", "ready": [], "running": ["build-s0"], "held": 4, "gates": [],
                              "stopped": []}))

    def test_a_role_gate_at_run_level_exits_0(self):
        self.slices_passed()
        self.go("check", "check", "started", "passed")
        self.go("audit", "audit", "started", "passed")
        self.next_is("units ready=- running=- held=1 gates=ship-go stopped=-")
        self.assertEqual(self.record("--gate", "ship-go=approved")[0], 0)
        self.go("ship", "ship", "started", "passed")
        self.next_is("done")

    def test_since_gives_the_units_object(self):
        self.start("change")
        self.declare(SLICES)
        code, out, _ = self.n("--json", "--since", "1")
        entries = json.loads(out)["entries"]
        self.assertEqual((code, entries[0]["next"]["action"]), (0, "units"))

    def test_the_worked_trace_on_the_default_file(self):
        self.cfg.write_text(DEFAULT.read_text())
        self.start("plan-or-spec", "behavior_change=true")  # the spec's setup: units at seq 5, the failure at 13
        self.rec("spec:started", "spec:passed")
        self.assertEqual(self.record("--gate", "spec-approval=approved")[0], 0)
        implement = [dict(u, id=u["id"].replace("build", "implement"), stage="implement",
                          needs=[n.replace("build", "implement") for n in u["needs"]]) for u in SLICES]
        self.declare(implement)
        self.next_is("units ready=implement-s0 running=- held=6 gates=- stopped=-")
        for u in ("implement-s0", "implement-s1", "implement-s2"):
            self.go("implement", u, "started", "passed")
        self.go("verify", "verify", "started")
        code, out, err = self.record("--stage", "verify", "--unit", "verify", "--result", "failed",
                                     "--verdict", "tests-failed", "--reason", "report totals differ",
                                     "--evidence", "out/verify.log", "--scope", "src/beta/report.py")
        self.assertEqual((code, out, err), (0, "recorded seq 13\n", ""))
        self.unit_is("implement-s2", "loop from=verify to=implement-s2 attempt=2 of=2 verdict=tests-failed "
                                     "evidence=out/verify.log routed=scope")
        self.unit_is("implement-s1", "done unit=implement-s1")
        self.unit_is("verify", "hold stage=verify unit=verify needs=implement-s2")


class Compatibility(Units):
    def test_a_version_1_log_refuses_units_and_unit(self):
        self.write_log(self.first())
        path = self.units_file(SLICES)
        for args in (("--units", str(path)), ("--stage", "build", "--unit", "build-s0", "--result", "started"),
                     ("--units", "--from-plan", str(path))):
            with self.subTest(args=args):
                self.refused(*args, reason="this run is log_version 1; units need a run started on log_version 2")
        code, out, _ = self.n("--unit", "build-s0")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("refused: --unit build-s0: this run is log_version 1"), out)
        self.next_is("run stage=build attempt=1 of=2 state=ready")

    def test_a_version_2_run_with_no_units_prints_what_it_printed(self):
        self.start("change")
        self.next_is("run stage=build attempt=1 of=2 state=ready")
        self.rec("build:started", "build:passed")
        self.next_is("run stage=check attempt=1 of=2 state=ready")
        self.refused("--stage", "check", "--unit", "check", "--result", "started", reason="this run declares no units")

    def test_units_declared_while_a_stage_runs_carry_its_state(self):
        self.start("change", "needs_audit=true")
        self.rec("build:started")
        self.declare([{"id": "check-1", "stage": "check"}])
        self.next_is("units ready=- running=build held=3 gates=- stopped=-")
        self.rec("build:passed")
        self.unit_is("check-1", "run stage=check unit=check-1 attempt=1 of=2 state=ready")

    def test_scorecard_args_fold_unit_counts_into_stage_keys(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        for u in ("build-s1", "build-s2"):
            self.go("build", u, "started")
            self.flunk("build", u)
            self.go("build", u, "started", "passed")
        self.go("check", "check", "started", "passed")
        self.record("--gate", "ship-go=approved")
        self.go("ship", "ship", "started", "passed")
        self.next_is("done")
        code, out, err = self.n("scorecard-args")
        self.assertEqual((code, untimed(out)), (0, "--status completed --stages start,build,check,ship "
                                          "--gate ship-go=approved --loop build=1\n"), err)
        state = self.dir / "state"
        code, _, err = run("scorecard", "--state-dir", state, "record", "--task", "t1", "--config", self.cfg,
                           *out.split())
        self.assertEqual(code, 0, err)
        rec = [e for e in yaml.safe_load((state / "ramp-log.yml").read_text()) if e["kind"] == "record"][-1]
        self.assertEqual(rec["loops"], {"build": 1})

    def test_scorecard_args_at_a_unit_stop(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        for n in range(4):
            if n == 2:
                self.record("--rescope", "build", "--unit", "build-s1")
            self.go("build", "build-s1", "started")
            self.flunk("build", "build-s1")
        self.go("build", "build-s2", "started", "passed")
        code, out, _ = self.n("scorecard-args")
        self.assertEqual((code, untimed(out)), (0, "--status failed --stages start,build --loop build=3 --strike build=2\n"))


class UnitUsage(Units):
    def test_next_unit_exits(self):
        self.start("change")
        self.usage("--unit", "build-s0", want="this run declares no units")
        self.declare(SLICES)
        self.usage("--unit", "nope", want="--unit nope: not a unit of this run")
        self.usage("--unit", "build-s0", "--json", "--since", "1", want="--unit goes with `factory next [--json]` alone")
        self.usage("--unit", "build-s0", "record", "--stage", "build", "--result", "started", want="--unit goes with")
        self.unit_is("build-s0", "run stage=build unit=build-s0 attempt=1 of=2 state=ready")

    def test_record_unit_exits(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started")
        sha = "sha256:" + "a" * 64
        cases = {
            "an unknown unit": (("--stage", "build", "--unit", "nope", "--result", "started"), "unit nope: not a unit"),
            "a unit of another stage": (("--stage", "check", "--unit", "build-s1", "--result", "started"),
                                        "unit build-s1 is a unit of build, not check"),
            "a declared stage with no --unit": (("--stage", "build", "--result", "passed"), ""),
            "a failed unit with no verdict": (("--stage", "build", "--unit", "build-s0", "--result", "failed"),
                                              "needs --verdict, --reason and --evidence"),
            "a verdict without --unit": (("--stage", "build", "--result", "failed", *FAIL), "go with --stage ID --unit ID"),
            "a verdict on a pass": (("--stage", "build", "--unit", "build-s0", "--result", "passed", *FAIL),
                                    "go with --stage ID --unit ID --result failed"),
            "a missing reason": (("--stage", "build", "--unit", "build-s0", "--result", "failed", "--verdict", "x",
                                  "--evidence", "e"), "missing --reason"),
            "a verdict of two words": (("--stage", "build", "--unit", "build-s0", "--result", "failed",
                                        "--verdict", "Tests Failed", "--reason", "r", "--evidence", "e"), "--verdict must"),
            "a reason of two lines": (("--stage", "build", "--unit", "build-s0", "--result", "failed",
                                       "--verdict", "x", "--reason", "a\nb", "--evidence", "e"), "--reason must"),
            "a reason too long": (("--stage", "build", "--unit", "build-s0", "--result", "failed",
                                   "--verdict", "x", "--reason", "r" * 501, "--evidence", "e"), "--reason must"),
            "evidence too long": (("--stage", "build", "--unit", "build-s0", "--result", "failed",
                                   "--verdict", "x", "--reason", "r", "--evidence", "e" * 257), "--evidence must"),
            "a short sha256": (("--stage", "build", "--unit", "build-s0", "--result", "failed",
                                "--verdict", "x", "--reason", "r", "--evidence", sha[:-1]), "--evidence must"),
            "an absolute scope": (("--stage", "build", "--unit", "build-s0", "--result", "failed", *FAIL,
                                   "--scope", "/etc/x"), "a path relative to the repository root"),
            "51 scope paths": (("--stage", "build", "--unit", "build-s0", "--result", "failed", *FAIL,
                                "--scope", *[f"p{i}" for i in range(51)]), "at most 50"),
            "--unit with a fact": (("--fact", "risky=true", "--unit", "build-s0"), "--unit goes with --stage"),
            "--unit with --units": (("--units", "f.json", "--unit", "build-s0"), "--unit goes with --stage"),
            "--unit on a gate answer that clears": (("--gate", "audit-findings=approved", "--unit", "audit"),
                                                    "--gate ID=rejected takes --unit"),
            "--unit on a before gate's answer": (("--gate", "ship-go=approved", "--unit", "ship"), ""),
            "--from-plan without --units": (("--from-plan", "b.json"), "--from-plan goes with --units"),
            "--units with no file": (("--units",), "--units needs a FILE"),
            "a bad unit id": (("--stage", "build", "--unit", ".hidden", "--result", "started"), "--unit must match"),
        }
        for name, (args, want) in cases.items():
            with self.subTest(name):
                if name == "a declared stage with no --unit":
                    self.refused(*args, reason="build has declared units; name one with --unit")
                    continue
                if name == "--unit on a before gate's answer":
                    self.refused(*args, reason="ship-go is a before gate")
                    continue
                self.usage("record", *args, want=want)
        code, out, err = self.record("--stage", "build", "--unit", "build-s0", "--result", "failed", "--verdict", "x",
                                     "--reason", "r", "--evidence", sha, "--scope", "a/b", "a/b")
        self.assertEqual((code, err), (0, ""), out)
        last = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((last["evidence"], last["scope"]), (sha, ["a/b"]))

    def test_a_refusal_names_the_units_action(self):
        self.start("change")
        self.declare(SLICES)
        code, out, _ = self.record("--stage", "build", "--unit", "build-s1", "--result", "started")
        self.assertEqual((code, out), (1, "refused: --stage build --unit build-s1 --result started: build-s1 waits "
                                          "for build-s0; next: hold stage=build unit=build-s1 needs=build-s0\n"))


class Replay(Units):
    def append(self, *events):
        lines = self.log.read_text().splitlines()
        ts = json.loads(lines[0])["ts"]
        extra = [json.dumps(dict(e, seq=len(lines) + i, ts=ts)) for i, e in enumerate(events, 1)]
        self.log.write_text("\n".join(lines + extra) + "\n")

    def does_not_replay(self, want):
        code, out, err = self.n()
        self.assertEqual((code, out), (2, ""), err)
        self.assertIn(want, err)

    def test_hand_written_unit_lines_that_do_not_replay(self):
        declared = {"event": "units", "units": [dict(u, needs=u["needs"], scope=u["scope"]) for u in SLICES]}
        cycle = {"event": "units", "units": [{"id": "build-1", "stage": "build", "needs": ["build-2"], "scope": []},
                                             {"id": "build-2", "stage": "build", "needs": ["build-1"], "scope": []}]}
        cases = {
            "a verdict on a pass": ([declared, {"event": "stage", "stage": "build", "unit": "build-s0",
                                                "result": "started"},
                                     {"event": "stage", "stage": "build", "unit": "build-s0", "result": "passed",
                                      "verdict": "x", "reason": "r", "evidence": "e"}],
                                    ":4: does not fit run-log.v2.schema.json"),
            "a verdict with no reason": ([declared, {"event": "stage", "stage": "build", "unit": "build-s0",
                                                     "result": "failed", "verdict": "x"}],
                                         ":3: does not fit run-log.v2.schema.json"),
            **{f"a failed unit with {name}": (
                [declared, {"event": "stage", "stage": "build", "unit": "build-s0", "result": "started"},
                 {"event": "stage", "stage": "build", "unit": "build-s0", "result": "failed", **fields}],
                ":4: does not fit run-log.v2.schema.json")
               for name, fields in (("no failure fields", {}),
                                    ("a scope and nothing else", {"scope": ["src/shared/a.py"]}),
                                    ("no evidence", {"verdict": "x", "reason": "r"}),
                                    ("no reason", {"verdict": "x", "evidence": "e"}),
                                    ("no verdict", {"reason": "r", "evidence": "e"}))},
            "a cycle": ([cycle], ":2: "),
            "a pass for a unit that is not running": ([declared, {"event": "stage", "stage": "build",
                                                                  "unit": "build-s0", "result": "passed"}],
                                                      ":3: "),
        }
        for name, (events, want) in cases.items():
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                self.start("change")
                self.append(*events)
                self.does_not_replay(want)

    def test_a_version_1_log_with_a_units_line(self):
        self.write_log(self.first())
        self.append({"event": "units", "units": [{"id": "build-1", "stage": "build", "needs": [], "scope": []}]})
        self.does_not_replay(":2: does not fit run-log.v1.schema.json")

    def test_the_events_server_replays_a_units_run_both_ways(self):
        sys.path.insert(0, str(REPO / "mcp"))
        import events as evmod
        self.slices_passed()
        self.go("check", "check", "started")
        self.flunk("check", "check", "src/beta/report.py")
        inproc = evmod.ReplayEngine(sys.executable, mode="inprocess").replay_all(self.log, self.cfg)
        sub = evmod.ReplayEngine(sys.executable, mode="subprocess").replay_all(self.log, self.cfg)
        self.assertEqual(inproc, sub)
        self.assertEqual([e["next"]["action"] for e in inproc[-2:]], ["units", "units"])
        self.assertEqual(inproc[-1]["next"]["held"], 3)


WHY = "the fix needs the shared gamma module"


class Expand(Units):
    """record --units --expand: a running unit's scope gains globs; nothing else changes."""

    append = Replay.append
    does_not_replay = Replay.does_not_replay

    def widen(self, unit, *add, reason=WHY):
        code, out, err = self.record("--units", "--expand", unit, "--add", *add, "--reason", reason)
        self.assertEqual((code, err), (0, ""), out)

    def refused_widen(self, unit, *add, want):
        before = self.log.read_bytes()
        code, out, err = self.record("--units", "--expand", unit, "--add", *add, "--reason", WHY)
        self.assertEqual(code, 1, err)
        self.assertTrue(out.startswith(f"refused: --units --expand {unit}: "), out)
        self.assertIn(want, out)
        self.assertEqual(self.log.read_bytes(), before)

    def s2_running(self):
        """The three slices declared; s0 and s1 passed, s2 running."""
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        self.go("build", "build-s1", "started", "passed")
        self.go("build", "build-s2", "started")

    def test_a_running_unit_gains_globs_and_keeps_everything_else(self):
        self.s2_running()
        before = self.state()
        lines = self.log.read_text().splitlines()
        self.widen("build-s2", "src/gamma/**", "lib/gamma.py")
        added = self.log.read_text().splitlines()
        self.assertEqual(added[:-1], lines)
        line = json.loads(added[-1])
        self.assertEqual(set(line), {"seq", "ts", "event", "expand"})
        self.assertEqual((line["seq"], line["event"]), (len(lines) + 1, "units"))
        self.assertEqual(line["expand"], {"unit": "build-s2", "add": ["src/gamma/**", "lib/gamma.py"], "reason": WHY})
        after = self.state()
        self.assertEqual(after.declared["build-s2"]["scope"], ["src/beta/**", "src/gamma/**", "lib/gamma.py"])
        # the declaring event keeps the scope it logged, in the log and in the events replay was given
        self.assertEqual(json.loads(lines[1])["units"][2]["scope"], ["src/beta/**"])
        events = parse_run_log(self.log, self.log.read_bytes())
        replay_run(self.log, events, next_load(self.cfg))
        self.assertEqual(events[1]["units"][2]["scope"], ["src/beta/**"])
        self.assertEqual(before.declared["build-s2"]["scope"], ["src/beta/**"])
        for name in ("active", "passed", "fails", "rescopes", "strikes", "cleared", "raised", "sent_back",
                     "cause", "started", "failed", "answers", "facts", "kept"):
            with self.subTest(name):
                self.assertEqual(getattr(after, name), getattr(before, name))
        self.assertEqual({u: x["needs"] for u, x in after.graph().items()},
                         {u: x["needs"] for u, x in before.graph().items()})
        self.assertEqual({u: after.unit_action(u) for u in after.graph()},
                         {u: before.unit_action(u) for u in before.graph()})
        for u in ("build-s0", "build-s1"):
            self.assertEqual(after.declared[u], before.declared[u])
        self.unit_is("build-s2", "run stage=build unit=build-s2 attempt=1 of=2 state=running")

    def test_a_widen_after_a_failure_keeps_its_counts_and_routes(self):
        self.slices_passed()
        self.go("check", "check", "started")
        self.flunk("check", "check", "src/gamma/x.py")
        self.go("build", "build-s0", "started", "passed")
        self.go("build", "build-s2", "started")
        before = self.state()
        self.widen("build-s2", "src/gamma/**")
        after = self.state()
        self.assertEqual(after.fails, {"build-s0": 1, "build-s1": 1, "build-s2": 1})
        for name in ("active", "passed", "fails", "rescopes", "strikes", "sent_back", "cause", "started", "failed"):
            with self.subTest(name):
                self.assertEqual(getattr(after, name), getattr(before, name))
        # the failure already routed stays routed to every candidate; nothing passes on the wider scope
        self.unit_is("build-s1", "loop from=check to=build-s1 attempt=2 of=2 verdict=tests-failed "
                                 "evidence=out/check.log routed=all")
        self.unit_is("build-s2", "run stage=build unit=build-s2 attempt=2 of=2 state=running")
        self.unit_is("check", "hold stage=check unit=check needs=build-s1,build-s2")
        self.refused_widen("build-s1", "src/gamma/**", want="unit build-s1 is not running; start it first")

    def test_a_failure_on_a_gained_path_routes_to_the_unit(self):
        for widened, routed in ((False, "all"), (True, "scope")):
            with self.subTest(widened=widened):
                self.log.unlink(missing_ok=True)
                self.s2_running()
                if widened:
                    self.widen("build-s2", "src/gamma/**")
                self.go("build", "build-s2", "passed")
                self.go("check", "check", "started")
                self.flunk("check", "check", "src/gamma/x.py")
                to = "build-s2" if widened else "build-s0"
                self.unit_is(to, f"loop from=check to={to} attempt=2 of=2 verdict=tests-failed "
                                 f"evidence=out/check.log routed={routed}")

    def test_units_that_are_not_running_are_refused(self):
        self.start("change")
        self.declare(SLICES)
        self.refused_widen("build-s0", "src/gamma/**", want="unit build-s0 is not running; start it first")
        self.refused_widen("build-s1", "src/gamma/**", want="unit build-s1 waits for build-s0")
        self.go("build", "build-s0", "started", "passed")
        self.refused_widen("build-s0", "src/gamma/**", want="unit build-s0 has passed; its result stands")
        for n in range(4):
            if n == 2:
                self.record("--rescope", "build", "--unit", "build-s1")
            self.go("build", "build-s1", "started")
            self.flunk("build", "build-s1")
            if n == 1:
                self.refused_widen("build-s1", "src/gamma/**", want="unit build-s1 waits for a rescope")
        self.refused_widen("build-s1", "src/gamma/**", want="unit build-s1 has stopped")

    def test_a_run_with_no_units_refuses(self):
        self.start("change")
        self.rec("build:started")
        self.refused_widen("build", "src/gamma/**", want="this run declares no units")

    def test_bad_units_and_globs_are_usage_errors(self):
        self.start("change")
        self.declare(SLICES + [{"id": "build-all", "stage": "build"}])
        self.go("build", "build-s0", "started", "passed")
        self.go("build", "build-s1", "started")
        self.go("build", "build-all", "started")
        many = [f"src/g{i}/**" for i in range(16)]
        cases = {
            "an unknown unit": (("nowhere", "src/x/**"), "unit nowhere: not a unit of this run"),
            "a unit with no scope": (("build-all", "src/x/**"), "unit build-all: no scope, so it owns every path"),
            "a glob already in scope": (("build-s1", "src/alpha/**"), "'src/alpha/**' is already in its scope"),
            "a glob given twice": (("build-s1", "src/x/**", "src/x/**"), "--add names a glob twice"),
            "a control character": (("build-s1", "bad\nname/**"), "does not fit run-log.v2.schema.json"),
            "a glob that matches nothing": (("build-s1", "../x/**"), "'../x/**' can match no path"),
            **{f"no literal first segment: {g}": (("build-s1", g), f"{g!r} has no literal first segment")
               for g in ("**", "*/**", "**/*.py", "*.md", "src*/**")},
            "over the cap": (("build-s1", *many), "its scope would hold 17 globs, over 16"),
        }
        for name, ((unit, *add), want) in cases.items():
            with self.subTest(name):
                self.usage("record", "--units", "--expand", unit, "--add", *add, "--reason", WHY, want=want)
        self.unit_is("build-s1", "run stage=build unit=build-s1 attempt=1 of=2 state=running")

    def test_the_one_unit_of_an_undeclared_stage_owns_every_path(self):
        self.s2_running()
        self.go("build", "build-s2", "passed")
        self.go("check", "check", "started")
        self.usage("record", "--units", "--expand", "check", "--add", "src/x/**", "--reason", WHY,
                   want="unit check: the one unit of an undeclared stage owns every path")

    def test_flag_misuse_is_a_usage_error(self):
        self.s2_running()
        units = str(self.units_file(SLICES))
        add = ("--add", "src/gamma/**")
        cases = {
            "no --units": (("--expand", "build-s2", *add, "--reason", WHY), "--expand goes with --units alone"),
            "with a FILE": (("--units", units, "--expand", "build-s2", *add, "--reason", WHY),
                            "--expand goes with --units alone"),
            "with --from-plan": (("--units", "--from-plan", units, "--expand", "build-s2", *add, "--reason", WHY),
                                 "--expand goes with --units alone"),
            "no --add": (("--units", "--expand", "build-s2", "--reason", WHY), "--expand needs --add"),
            "no --reason": (("--units", "--expand", "build-s2", *add), "--expand needs --add GLOB ... and --reason"),
            "--add alone": (("--units", *add), "--add goes with --units --expand UNIT"),
            "two lines": (("--units", "--expand", "build-s2", *add, "--reason", "a\nb"), "--reason must be one"),
            "an empty reason": (("--units", "--expand", "build-s2", *add, "--reason", " "), "--reason must be one"),
            "a bad id": (("--units", "--expand", "a!b", *add, "--reason", WHY), "--expand must match"),
            "with --unit": (("--units", "--expand", "build-s2", *add, "--reason", WHY, "--unit", "build-s2"),
                            "--unit goes with --stage, --gate or --rescope, not --units"),
            "with --stage": (("--stage", "build", "--result", "passed", "--expand", "build-s2", *add,
                              "--reason", WHY), "record takes one event"),
            "17 globs": (("--units", "--expand", "build-s2", "--add", *[f"g{i}/**" for i in range(17)],
                          "--reason", WHY), "--add names 17 globs"),
        }
        for name, (args, want) in cases.items():
            with self.subTest(name):
                self.usage("record", *args, want=want)

    def test_a_version_1_run_refuses(self):
        self.write_log(self.first())
        self.refused_widen("build", "src/gamma/**", want="this run is log_version 1")

    def test_hand_written_expand_lines_that_do_not_replay(self):
        declared = {"event": "units", "units": [dict(u) for u in SLICES]}
        exp = {"unit": "build-s0", "add": ["src/gamma/**"], "reason": WHY}
        start = {"event": "stage", "stage": "build", "unit": "build-s0", "result": "started"}
        cases = {
            "before any units": ([{"event": "units", "expand": exp}], ":2: this run declares no units"),
            "a unit not running": ([declared, {"event": "units", "expand": exp}], ":3: "),
            "a unit that passed": ([declared, start, dict(start, result="passed"), {"event": "units", "expand": exp}],
                                   ":5: "),
            "units and expand on one line": ([declared, start, {"event": "units", "units": [], "expand": exp}],
                                             ":4: does not fit run-log.v2.schema.json"),
            "nothing to add": ([declared, start, {"event": "units", "expand": dict(exp, add=[])}],
                               ":4: does not fit run-log.v2.schema.json"),
            "no reason": ([declared, start, {"event": "units", "expand": {"unit": "build-s0", "add": ["a/**"]}}],
                          ":4: does not fit run-log.v2.schema.json"),
            "a catch-all": ([declared, start, {"event": "units", "expand": dict(exp, add=["**/*"])}], ":4: "),
            **{f"control in {g!r}": ([declared, start, {"event": "units", "expand": dict(exp, add=[g])}],
                                     ":4: does not fit run-log.v2.schema.json")
               for g in ("bad\nname/**", "src/\tfile", "src/file\n", "src/\x00file", "src/\x1ffile")},
            **{f"a reason of {r!r}": ([declared, start, {"event": "units", "expand": dict(exp, reason=r)}],
                                      ":4: does not fit run-log.v2.schema.json")
               for r in (" ", "\t", "a\n", "a\r", "a\nb", "\n")},
        }
        for name, (events, want) in cases.items():
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                self.start("change")
                self.append(*events)
                self.does_not_replay(want)

    def test_an_expand_line_leaves_timing_as_it_was(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        self.go("build", "build-s2", "passed")
        self.go("check", "check", "started", "passed")
        lines = [json.loads(x) for x in self.log.read_text().splitlines()]
        t0 = lines[0]["ts"]
        for i, e in enumerate(lines):  # a fixed minute apart, so each interval has a known length
            e["ts"] = t0[:10] + f"T00:{i:02d}:00+00:00"

        def flags_of(events):
            self.log.write_text("".join(json.dumps(dict(e, seq=i)) + "\n" for i, e in enumerate(events, 1)))
            code, out, err = self.n("scorecard-args", "--aborted")
            self.assertEqual(code, 0, err)
            return out

        widened = flags_of(lines)
        k = next(i for i, e in enumerate(lines) if "expand" in e)
        # without the line, its interval joins the one before it: the step did not change
        plain = flags_of(lines[:k] + lines[k + 1:])
        self.assertEqual(widened, plain)
        self.assertIn("--stage-duration build=", widened)

    def test_the_events_server_replays_an_expand_both_ways(self):
        sys.path.insert(0, str(REPO / "mcp"))
        import events as evmod
        self.s2_running()
        cached = evmod.ReplayEngine(sys.executable, mode="inprocess")
        cached.replay_all(self.log, self.cfg)
        self.widen("build-s2", "src/gamma/**")
        cached.replay_all(self.log, self.cfg)  # extends the cached state by the expand line
        self.go("build", "build-s2", "passed")
        self.go("check", "check", "started")
        self.flunk("check", "check", "src/gamma/x.py")
        incremental = cached.replay_all(self.log, self.cfg)
        inproc = evmod.ReplayEngine(sys.executable, mode="inprocess").replay_all(self.log, self.cfg)
        sub = evmod.ReplayEngine(sys.executable, mode="subprocess").replay_all(self.log, self.cfg)
        self.assertEqual(incremental, inproc)
        self.assertEqual(inproc, sub)
        self.assertEqual(inproc[-1]["next"]["ready"], ["build-s2"])


class EarlyStart(Units):
    """A slice start that names its slice id is refused until the units are declared."""

    def test_a_slice_start_before_its_units_writes_nothing(self):
        self.start("change")
        self.refused("--stage", "build", "--unit", "build-s0", "--result", "started",
                     reason="this run declares no units")
        self.declare(SLICES)
        self.go("build", "build-s0", "started")

    def test_a_slice_start_when_another_stage_has_units(self):
        self.start("change")
        self.declare([{"id": "check-1", "stage": "check", "needs": ["build"]}])
        self.usage("record", "--stage", "build", "--unit", "build-s0", "--result", "started",
                   want="unit build-s0: not a unit of this run")


class Schema(unittest.TestCase):
    def test_version_2_is_version_1_plus_units(self):
        v1 = json.loads((REPO / "schema" / "run-log.v1.schema.json").read_text())
        v2 = json.loads((REPO / "schema" / "run-log.v2.schema.json").read_text())
        self.assertEqual(set(v2["$defs"]) - set(v1["$defs"]), {"unit_id", "rel_path", "unit", "units"})
        for kind in ("external", "fact"):
            self.assertEqual(v1["$defs"][kind], v2["$defs"][kind])
        self.assertEqual(v2["$defs"]["start"]["properties"]["log_version"], {"const": 2})

    def test_a_units_line_holds_units_or_expand(self):
        line = {"seq": 2, "ts": "1970-01-01T00:00:00+00:00", "event": "units"}
        exp = {"unit": "build-s0", "add": ["src/gamma/**"], "reason": "r"}
        units = [{"id": "build-s0", "stage": "build", "needs": [], "scope": []}]
        self.assertIsNone(run_log_problem(dict(line, units=units), 2))
        self.assertIsNone(run_log_problem(dict(line, expand=exp), 2))
        self.assertIsNotNone(run_log_problem(line, 2))
        self.assertIsNotNone(run_log_problem(dict(line, units=units, expand=exp), 2))
        self.assertIsNotNone(run_log_problem(dict(line, expand=exp), 1))
        for reason in (" ", "\t", "a\n", "a\r", "a\r\n", "a\nb"):
            with self.subTest(reason=reason):
                self.assertIsNotNone(run_log_problem(dict(line, expand=dict(exp, reason=reason)), 2))
        self.assertIsNone(run_log_problem(dict(line, expand=dict(exp, reason=" a ")), 2))

    def test_a_failed_unit_needs_all_three_failure_fields(self):
        ts = "1970-01-01T00:00:00+00:00"
        full = {"verdict": "x", "reason": "r", "evidence": "e"}

        def stage(version, **keys):
            return run_log_problem({"seq": 2, "ts": ts, "event": "stage", "stage": "build", **keys}, version)

        self.assertIsNone(stage(2, unit="build-s0", result="failed", **full))
        self.assertIsNone(stage(2, unit="build-s0", result="failed", **full, scope=["src/a.py"]))
        for missing in ("verdict", "reason", "evidence"):
            with self.subTest(missing=missing):
                partial = {k: v for k, v in full.items() if k != missing}
                self.assertIsNotNone(stage(2, unit="build-s0", result="failed", **partial))
        self.assertIsNotNone(stage(2, unit="build-s0", result="failed"))
        # no unit key: a stage, or the one unit of an undeclared stage, fails with no fields as before
        self.assertIsNone(stage(2, result="failed"))
        self.assertIsNone(stage(1, result="failed"))
        for result in ("started", "passed"):
            self.assertIsNone(stage(2, unit="build-s0", result=result))


if __name__ == "__main__":
    unittest.main()
