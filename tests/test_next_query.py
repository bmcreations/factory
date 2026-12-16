"""factory next --graph and the read-only queries behind it: units, status, scope over time and
path ownership, replayed from the run log without writing to it."""
import json
import sys
import unittest

from tests.helpers import LIB
from tests.test_next_units import SLICES, Units

if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from factory import FactoryError, replay_file  # noqa: E402

WHY = "the fix needs the shared gamma module"


class Query(Units):
    def graph(self, *args, code=0):
        before = self.log.read_bytes()
        got, out, err = self.n("--graph", *args)
        self.assertEqual((got, err), (code, ""), out)
        self.assertEqual(self.log.read_bytes(), before)
        return json.loads(out)

    def s2_running(self):
        """The three slices declared; s0 and s1 passed, s2 running."""
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        self.go("build", "build-s1", "started", "passed")
        self.go("build", "build-s2", "started")

    def widen(self, unit, *add):
        code, out, err = self.record("--units", "--expand", unit, "--add", *add, "--reason", WHY)
        self.assertEqual((code, err), (0, ""), out)


class Units_(Query):
    def test_a_run_without_units_has_none_and_exits_0(self):
        self.start("change")
        out = self.graph()
        self.assertEqual(out, {"tip": 1, "at": 1, "units_on": False, "units": []})

    def test_a_log_version_1_run_has_none(self):
        self.write_log(self.first())
        self.assertEqual(self.graph()["units"], [])

    def test_each_unit_has_its_stage_needs_scope_and_status(self):
        self.s2_running()
        units = {u["id"]: u for u in self.graph()["units"]}
        s1 = units["build-s1"]
        self.assertEqual((s1["stage"], s1["declared"], s1["status"]), ("build", True, "done"))
        self.assertEqual((s1["needs"], s1["declared_needs"], s1["scope"]),
                         (["build-s0", "start"], ["build-s0"], ["src/alpha/**"]))  # needs gains the earlier stage
        self.assertEqual(s1["scope_history"], [{"seq": 2, "add": ["src/alpha/**"]}])
        self.assertEqual(units["build-s2"]["status"], "running")
        # a stage with no declared units is the one unit named after it: no scope, needs filled in
        check = units["check"]
        self.assertEqual((check["declared"], check["scope"], check["declared_needs"]), (False, [], []))
        self.assertEqual(check["needs"], ["build-s0", "build-s1", "build-s2"])
        self.assertEqual(check["status"], "hold")
        # the ids keep graph order: stage by stage, declared order within a stage
        self.assertEqual(list(units)[:4], ["start", "build-s0", "build-s1", "build-s2"])

    def test_a_ready_unit_says_ready(self):
        self.start("change")
        self.declare(SLICES)
        self.go("build", "build-s0", "started", "passed")
        units = {u["id"]: u["status"] for u in self.graph()["units"]}
        self.assertEqual((units["build-s1"], units["build-s2"]), ("ready", "ready"))

    def test_an_expansion_shows_in_scope_and_history(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        tip = len(self.log.read_text().splitlines())
        s2 = next(u for u in self.graph()["units"] if u["id"] == "build-s2")
        self.assertEqual(s2["scope"], ["src/beta/**", "src/gamma/**"])
        self.assertEqual(s2["scope_history"], [{"seq": 2, "add": ["src/beta/**"]}, {"seq": tip, "add": ["src/gamma/**"]}])

    def test_at_replays_an_earlier_prefix(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        tip = len(self.log.read_text().splitlines())
        out = self.graph("--at", str(tip - 1))
        self.assertEqual((out["tip"], out["at"]), (tip, tip - 1))
        s2 = next(u for u in out["units"] if u["id"] == "build-s2")
        self.assertEqual(s2["scope"], ["src/beta/**"])
        self.assertEqual(self.graph("--at", "1")["units"], [])


class Paths(Query):
    def test_each_path_names_its_owner_and_exits_0(self):
        self.s2_running()
        out = self.graph("--path", "src/alpha/a.py", "--path", "src/shared/x")
        self.assertEqual(out["paths"], {"src/alpha/a.py": ["build-s1"], "src/shared/x": ["build-s0"]})
        self.assertEqual((out["unowned"], out["overlaps"], out["unscoped"]), ([], {}, []))

    def test_an_unowned_path_exits_1(self):
        self.s2_running()
        out = self.graph("--path", "src/alpha/a.py", "--path", "docs/x.md", code=1)
        self.assertEqual(out["unowned"], ["docs/x.md"])
        self.assertEqual(out["paths"]["docs/x.md"], [])

    def test_a_path_two_units_own_exits_1(self):
        self.start("change")
        self.declare([{"id": "build-a", "stage": "build", "scope": ["src/**"]},
                      {"id": "build-b", "stage": "build", "scope": ["src/beta/**"]}])
        out = self.graph("--path", "src/beta/b.py", code=1)
        self.assertEqual(out["overlaps"], {"src/beta/b.py": ["build-a", "build-b"]})
        self.assertEqual(out["unowned"], [])

    def test_a_unit_without_scope_owns_nothing_here_and_is_listed(self):
        self.start("change")
        self.declare([{"id": "build-a", "stage": "build", "scope": ["src/alpha/**"]},
                      {"id": "build-b", "stage": "build"}])
        out = self.graph("--path", "src/beta/b.py", code=1)
        self.assertEqual((out["unowned"], out["unscoped"]), (["src/beta/b.py"], ["build-b"]))

    def test_with_at_a_later_expansion_owns_nothing(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        tip = len(self.log.read_text().splitlines())
        self.assertEqual(self.graph("--path", "src/gamma/g.py")["paths"], {"src/gamma/g.py": ["build-s2"]})
        out = self.graph("--at", str(tip - 1), "--path", "src/gamma/g.py", code=1)
        self.assertEqual(out["unowned"], ["src/gamma/g.py"])

    def test_without_units_every_path_is_unowned(self):
        self.start("change")
        out = self.graph("--path", "src/a", code=1)
        self.assertEqual((out["unowned"], out["unscoped"]), (["src/a"], []))


class Refusals(Query):
    def test_usage_errors_exit_2_and_write_nothing(self):
        self.s2_running()
        cases = {
            ("--graph", "--json"): "--graph goes with",
            ("--graph", "--json", "--since", "0"): "--graph goes with",
            ("--graph", "--unit", "build-s2"): "--graph goes with",
            ("--graph", "scorecard-args"): "--graph goes with",
            ("--graph", "record", "--stage", "build", "--unit", "build-s2", "--result", "passed"): "--graph goes with",
            ("--at", "2"): "--at and --path go with",
            ("--path", "src/a"): "--at and --path go with",
            ("--graph", "--at", "0"): "--at 0",
            ("--graph", "--at", "999"): "--at 999",
            ("--graph", "--at", "x"): "",
        }
        for args, want in cases.items():
            with self.subTest(args=args):
                self.usage(*args, want=want)

    def test_a_config_other_than_the_pinned_one_exits_2(self):
        self.s2_running()
        self.cfg.write_text(self.cfg.read_text() + "\n# changed\n")
        self.usage("--graph", want="is not the file this run started with")

    def test_a_log_that_does_not_replay_exits_2(self):
        self.start("change")
        self.declare(SLICES)
        lines = self.log.read_text().splitlines()
        bad = {"seq": len(lines) + 1, "ts": "2026-01-01T00:00:00+00:00", "event": "units",
               "expand": {"unit": "nowhere", "add": ["src/x/**"], "reason": WHY}}
        self.log.write_text("\n".join(lines + [json.dumps(bad)]) + "\n")
        self.usage("--graph", want="unit nowhere: not a unit of this run")

    def test_a_missing_log_exits_2(self):
        self.usage("--graph", want="no such file")

    def test_an_unsupported_log_version_exits_3(self):
        self.write_log(self.first(log_version=99))
        code, out, err = self.n("--graph")
        self.assertEqual((code, out), (3, ""), err)
        self.assertIn("log_version 99", err)


class Api(Query):
    def test_replay_file_matches_the_cli(self):
        self.s2_running()
        state, events = replay_file(self.log, self.cfg)
        self.assertEqual(len(events), len(self.log.read_text().splitlines()))
        self.assertEqual(state.units_query(), self.graph()["units"])

    def test_scope_at_is_none_before_the_declaration_and_grows_with_expansions(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        state, events = replay_file(self.log, self.cfg)
        tip = len(events)
        self.assertIsNone(state.scope_at("build-s2", 1))
        self.assertEqual(state.scope_at("build-s2", 2), ["src/beta/**"])
        self.assertEqual(state.scope_at("build-s2", tip - 1), ["src/beta/**"])
        self.assertEqual(state.scope_at("build-s2", tip), ["src/beta/**", "src/gamma/**"])
        self.assertEqual(state.scope_at("build-s2"), ["src/beta/**", "src/gamma/**"])
        self.assertIsNone(state.scope_at("nowhere"))

    def test_owners_at_a_seq_ignore_later_scope(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        state, events = replay_file(self.log, self.cfg)
        self.assertEqual(state.owners(["src/gamma/g.py"], len(events) - 1)["unowned"], ["src/gamma/g.py"])
        self.assertEqual(state.owners(["src/gamma/g.py"], 1),
                         {"paths": {"src/gamma/g.py": []}, "unowned": ["src/gamma/g.py"], "overlaps": {},
                          "unscoped": []})

    def test_owners_take_a_cutoff_per_unit(self):
        self.s2_running()
        self.widen("build-s2", "src/gamma/**")
        state, events = replay_file(self.log, self.cfg)
        tip = len(events)
        self.assertEqual(state.owners(["src/gamma/g.py"], cutoffs={"build-s2": tip - 1})["unowned"],
                         ["src/gamma/g.py"])
        self.assertEqual(state.owners(["src/gamma/g.py"], 1, cutoffs={"build-s2": tip})["paths"],
                         {"src/gamma/g.py": ["build-s2"]})
        self.assertEqual(state.owners(["src/beta/b.py"], cutoffs={"build-s2": 1})["unowned"], ["src/beta/b.py"])

    def test_upto_out_of_range_raises(self):
        self.s2_running()
        with self.assertRaises(FactoryError):
            replay_file(self.log, self.cfg, upto=0)

    def test_replay_writes_nothing(self):
        self.s2_running()
        before = self.log.read_bytes()
        replay_file(self.log, self.cfg)
        self.assertEqual(self.log.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
