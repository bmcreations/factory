import json
import re
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from tests.helpers import DEFAULT, FIXTURES, REPO, run

POLICY = FIXTURES / "garden-policy.yml"
POLICY_SCHEMA = REPO / "schema" / "garden-policy.v1.schema.json"
BASE = "start,implement,verify"
ROW_RE = re.compile(r"^(\S+)\s+(\S+)\s+(\d+)/(\d+)\s+(\S+)\s+(>= \S+|\d+ \w+|-)\s+(.+?)\s*$")


class Garden(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.state = self.root / "state"

    def write(self, name, text):
        path = self.root / name
        path.write_text(text)
        return path

    def policy(self, review=None, **findings):
        data = yaml.safe_load(POLICY.read_text())
        data["findings"].update(findings)
        data["review_category"].update(review or {})
        return self.write("policy.yml", yaml.safe_dump(data))

    def config(self, name="other.yml", project="example", extra=""):
        text = DEFAULT.read_text().replace("project: example", f"project: {project}")
        return self.write(name, text.replace("\n# The start stage", extra + "\n# The start stage"))

    def rec(self, task, *extra, stages=BASE, config=DEFAULT):
        code, out, err = run("scorecard", "--state-dir", self.state, "record", "--task", task,
                             "--config", config, "--stages", stages, *extra)
        self.assertEqual(code, 0, err)
        return int(re.search(r"recorded seq (\d+)", out).group(1))

    def task_rec(self, task, config=DEFAULT):
        code, _, err = run("scorecard", "--state-dir", self.state, "record", "--task", task,
                           "--config", config, "--first-run", "pass", "--fix-rounds", "0")
        self.assertEqual(code, 0, err)

    def amend(self, seq, *sets):
        args = [a for s in sets for a in ("--set", s)]
        code, _, err = run("scorecard", "--state-dir", self.state, "amend", str(seq), *args, "--reason", "test")
        self.assertEqual(code, 0, err)

    def garden(self, *args, policy=POLICY, config=DEFAULT, cwd=None):
        pol = ("--policy", policy) if policy else ()
        cfg = ("--config", config) if config else ()
        return run("garden", *pol, "--state-dir", self.state, *cfg, *args, cwd=cwd)

    def report(self, policy=POLICY, config=DEFAULT):
        code, out, err = self.garden("--json", policy=policy, config=config)
        self.assertIn(code, (0, 1), err)
        return code, json.loads(out)

    def row(self, key, kind, policy=POLICY):
        _, data = self.report(policy=policy)
        return next(r for r in data["rows"] if r["key"] == key and r["kind"] == kind)

    def snapshot(self):
        return {p.relative_to(self.state): p.read_bytes() for p in sorted(self.state.rglob("*")) if p.is_file()}


class Empty(Garden):
    def test_no_state_dir_prints_no_records_and_creates_nothing(self):  # 14
        code, out, err = self.garden()
        self.assertEqual(code, 0, err)
        self.assertIn("no records", out)
        self.assertFalse(self.state.exists())

    def test_no_run_records_for_the_project_prints_no_records(self):
        self.task_rec("t1")
        self.rec("o1", config=self.config(project="elsewhere"))
        code, out, err = self.garden()
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "no run records for example (1 task, 1 other projects)\n")
        code, data = self.report()
        self.assertEqual(code, 0)
        self.assertEqual(data["records"], {"run": 0, "task": 1, "other": 1})
        self.assertEqual((data["rows"], data["open"], data["unknown_ids"]), ([], [], {}))

    def test_no_state_dir_and_no_config_exits_2(self):
        code, _, err = self.garden(config=None, cwd=self.root)
        self.assertEqual(code, 2, err)
        self.assertIn("no factory.yml found", err)
        self.assertFalse(self.state.exists())


class NoPolicy(Garden):
    def test_counts_only(self):  # 15
        for i in range(5):
            self.rec(f"r{i}", "--loop", "verify=1")
        code, out, err = self.garden(policy=None)
        self.assertEqual(code, 0, err)
        self.assertIn("no --policy: counts only, no thresholds applied", out)
        self.assertRegex(out, r"stage/verify\s+fail_rate\s+5/5\s+1\.00\s+-\s+no policy")
        _, data = self.report(policy=None)
        self.assertEqual({r["state"] for r in data["rows"]}, {"no policy"})
        self.assertEqual({r["threshold"] for r in data["rows"]}, {None})


class FindingKinds(Garden):
    """Each finding kind fires at its threshold, and not with one matching record fewer."""

    def assert_state(self, key, kind, k, n, state):
        row = self.row(key, kind)
        self.assertEqual((row["k"], row["n"], row["state"]), (k, n, state), row)

    def test_stage_fail_rate(self):
        seqs = [self.rec(f"r{i}", *(("--loop", "verify=1") if i < 2 else ())) for i in range(4)]
        self.assert_state("stage/verify", "fail_rate", 2, 4, "finding")
        self.amend(seqs[0], "loops.verify=0")
        self.assert_state("stage/verify", "fail_rate", 1, 4, "ok")

    def test_stage_fail_rate_counts_a_failed_run_where_it_stopped(self):
        for i in range(4):
            self.rec(f"r{i}", *(("--status", "failed") if i < 2 else ()))
        self.assert_state("stage/verify", "fail_rate", 2, 4, "finding")
        self.assert_state("stage/implement", "fail_rate", 0, 4, "ok")

    def test_stage_stop_rate(self):
        seqs = [self.rec(f"r{i}", *(("--status", "aborted") if i < 2 else ())) for i in range(4)]
        self.assert_state("stage/verify", "stop_rate", 2, 4, "finding")
        self.assert_state("stage/verify", "fail_rate", 0, 4, "ok")
        self.amend(seqs[0], "status=completed")
        self.assert_state("stage/verify", "stop_rate", 1, 4, "ok")

    def test_stage_strike_rate(self):
        seqs = [self.rec(f"r{i}", *(("--strike", "implement=1") if i < 2 else ())) for i in range(4)]
        self.assert_state("stage/implement", "strike_rate", 2, 4, "finding")
        self.amend(seqs[0], "strikes.implement=0")
        self.assert_state("stage/implement", "strike_rate", 1, 4, "ok")

    def test_stage_wake_ups(self):
        seqs = [self.rec(f"r{i}", "--wake", "verify=1") for i in range(4)]
        self.assert_state("stage/verify", "wake_ups", 4, 4, "finding")
        self.assertEqual(self.row("stage/verify", "wake_ups")["value"], 1.0)
        self.amend(seqs[0], "wake_ups.verify=0")
        self.assert_state("stage/verify", "wake_ups", 3, 4, "ok")

    def test_role_fix_rounds(self):
        seqs = [self.rec(f"r{i}", "--loop", "verify=1") for i in range(4)]
        self.assert_state("role/implementer.first", "fix_rounds", 4, 4, "finding")
        self.amend(seqs[0], "loops.verify=0")
        self.assert_state("role/implementer.first", "fix_rounds", 3, 4, "ok")

    def test_gate_never_rejects(self):
        gated = ("--gate", "spec-approval=approved")
        stages = "start,spec,implement"
        for i in range(2):
            self.rec(f"r{i}", *gated, stages=stages)
        self.assert_state("gate/spec-approval", "never_rejects", 0, 2, "not enough data (n < 3)")
        seq = self.rec("r2", *gated, stages=stages)
        self.assert_state("gate/spec-approval", "never_rejects", 0, 3, "finding")
        self.amend(seq, "gates.spec-approval=rejected,approved")
        self.assert_state("gate/spec-approval", "never_rejects", 1, 3, "ok")

    def test_skip_never_fires(self):
        stages = "start,implement,verify,review"
        for i in range(2):
            self.rec(f"r{i}", stages=stages)
        self.assert_state("skip/review", "never_fires", 0, 2, "not enough data (n < 3)")
        self.rec("r2", stages=stages)
        self.assert_state("skip/review", "never_fires", 0, 3, "finding")
        self.rec("r3", "--skipped", "review", stages=BASE)
        self.assert_state("skip/review", "never_fires", 1, 4, "ok")


class Rows(Garden):
    def test_under_the_minimum_is_not_a_finding(self):  # 17
        for i in range(3):
            self.rec(f"r{i}", "--loop", "verify=1")
        code, out, err = self.garden()
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"stage/verify\s+fail_rate\s+3/3\s+-\s+>= 0\.50\s+not enough data \(n < 4\)")
        row = self.row("stage/verify", "fail_rate")
        self.assertEqual((row["value"], row["state"]), (None, "not enough data (n < 4)"))

    def test_every_row_has_k_over_n_and_json_carries_the_same_rows(self):  # 18
        for i in range(4):
            self.rec(f"r{i}", "--loop", "verify=1", "--wake", "implement=2")
        code, out, _ = self.garden()
        self.assertEqual(code, 1)
        lines = out.splitlines()
        start = next(i for i, l in enumerate(lines) if l.startswith("key "))
        body = [l for l in lines[start + 1:] if not l.startswith(("findings:", "ids in records"))]
        parsed = []
        for line in body:
            m = ROW_RE.match(line)
            self.assertIsNotNone(m, f"row without k/n: {line!r}")
            parsed.append((m[1], m[2], int(m[3]), int(m[4]), m[7]))
        _, data = self.report()
        self.assertEqual(parsed, [(r["key"], r["kind"], r["k"], r["n"], r["state"]) for r in data["rows"]])
        # the default file: 8 stages x 4 kinds, 4 roles, 1 gate, 1 skip rule
        self.assertEqual(len(parsed), 38)
        self.assertRegex(out, r"findings: \d+\s+not enough data: \d+\s+open improvements: 0")
        self.assertEqual(data["open"], [])

    def test_task_and_other_project_records_are_in_the_header_only(self):  # 19
        self.rec("r1", "--loop", "verify=1")
        self.rec("r2")
        self.task_rec("t1")
        self.rec("o1", "--loop", "verify=1", config=self.config(project="other"))
        code, out, err = self.garden(policy=None)
        self.assertEqual(code, 0, err)
        header = out.splitlines()[0]
        self.assertRegex(header, r"^garden: example\s+4 records \(2 run, 1 task; 1 other projects\)\s+factory\.yml [0-9a-f]{12}$")
        _, data = self.report(policy=None)
        self.assertEqual(data["project"], "example")
        self.assertEqual(data["records"], {"run": 2, "task": 1, "other": 1})
        self.assertEqual(len(data["factory_sha256"]), 64)
        row = next(r for r in data["rows"] if r["key"] == "stage/verify" and r["kind"] == "fail_rate")
        self.assertEqual((row["k"], row["n"]), (1, 2))

    def test_window_drops_older_records(self):  # 20
        self.rec("r0", "--loop", "verify=1")
        for i in range(1, 5):
            self.rec(f"r{i}")
        self.assertEqual((lambda r: (r["k"], r["n"]))(self.row("stage/verify", "fail_rate")), (1, 5))
        row = self.row("stage/verify", "fail_rate", policy=self.policy(window=4))
        self.assertEqual((row["k"], row["n"]), (0, 4))

    def test_role_fix_rounds_follows_on_fail_and_inherit(self):  # 21
        self.rec("a", "--loop", "review=1", stages="start,implement,verify,review")
        self.rec("b", "--loop", "land=2", stages="start,implement,verify,review,open-pr,land")
        self.rec("c", "--loop", "spec=1", stages="start,spec,implement")
        _, data = self.report(policy=None)
        roles = {r["key"]: (r["k"], r["n"]) for r in data["rows"] if r["kind"] == "fix_rounds"}
        self.assertEqual(roles, {
            "role/orchestrator": (0, 3),
            "role/spec.writer": (1, 1),
            "role/implementer.first": (3, 3),  # review's on_fail and land's inherit both land here
            "role/reviewer.routine": (0, 2),
        })

    def test_ids_the_config_lacks_are_listed_last(self):  # 22
        design = "\n  - id: design\n    does: A design pass\n    owner: orchestrator\n    role: orchestrator\n    needs: [spec]\n"
        cfg = self.config(extra=design)
        self.rec("d1", "--loop", "design=1", stages="start,spec,design,implement", config=cfg)
        self.rec("r1")
        code, out, err = self.garden(policy=None)
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines()[-1], "ids in records but not in factory.yml: stage/design (1)")
        _, data = self.report(policy=None)
        self.assertEqual(data["unknown_ids"], {"stage/design": 1})


class ExitCodes(Garden):  # 23
    def test_finding_exits_1(self):
        for i in range(4):
            self.rec(f"r{i}", "--loop", "verify=1")
        code, out, _ = self.garden()
        self.assertEqual(code, 1)
        self.assertRegex(out, r"stage/verify\s+fail_rate\s+4/4\s+1\.00\s+>= 0\.50\s+finding")

    def test_no_finding_exits_0(self):
        for i in range(4):
            self.rec(f"r{i}", "--skipped", "review")
        code, out, err = self.garden()
        self.assertEqual(code, 0, err + out)
        self.assertIn("findings: 0", out)

    def test_no_config_exits_2(self):
        self.rec("r0")
        code, _, err = self.garden(config=None, cwd=self.root)
        self.assertEqual(code, 2)
        self.assertIn("no factory.yml found", err)

    def test_config_that_does_not_validate_exits_2(self):
        self.rec("r0")
        for bad in ("bad-semantic.yml", "bad-schema.yml", "bad-version.yml"):
            code, _, err = self.garden(config=FIXTURES / bad)
            self.assertEqual(code, 2, f"{bad}: {err}")
            self.assertIn(bad, err)

    def test_policy_missing_a_key_exits_2_and_names_the_path(self):
        data = yaml.safe_load(POLICY.read_text())
        del data["findings"]["min_runs"]
        code, _, err = self.garden(policy=self.write("p.yml", yaml.safe_dump(data)))
        self.assertEqual(code, 2)
        self.assertIn("findings: 'min_runs' is a required property", err)

    def test_policy_missing_verify_exits_2(self):
        data = yaml.safe_load(POLICY.read_text())
        del data["verify"]
        code, _, err = self.garden(policy=self.write("p.yml", yaml.safe_dump(data)))
        self.assertEqual(code, 2)
        self.assertIn("'verify' is a required property", err)

    def test_policy_version_2_exits_3(self):
        data = yaml.safe_load(POLICY.read_text())
        data["version"] = 2
        self.assertEqual(self.garden(policy=self.write("p.yml", yaml.safe_dump(data)))[0], 3)

    def test_policy_float_or_bool_for_an_integer_key_exits_2(self):
        for i in range(4):
            self.rec(f"r{i}")
        for key, val in (("window", 4.0), ("min_runs", 8.0), ("window", True)):
            with self.subTest(key=key, val=val):
                code, out, err = self.garden(policy=self.policy(**{key: val}))
                self.assertEqual(code, 2, err)
                self.assertIn(f"$.findings.{key}: {val!r} is not of type 'integer'", err)
                self.assertEqual(out, "")

    def test_unreadable_policy_exits_2(self):
        code, _, err = self.garden(policy=self.root / "missing.yml")
        self.assertEqual(code, 2)
        self.assertIn("missing.yml", err)
        self.assertNotIn("invalid choice", err)


class ReadOnly(Garden):
    def test_garden_writes_nothing(self):
        for i in range(4):
            self.rec(f"r{i}", "--loop", "verify=1")
        (self.state / "ramp.lock").unlink()  # recording made it; garden must not make it again
        before = self.snapshot()
        config = DEFAULT.read_bytes()
        for args, policy, want in (((), POLICY, 1), (("--json",), POLICY, 1), ((), None, 0), (("--json",), None, 0)):
            code, _, err = self.garden(*args, policy=policy)
            self.assertEqual(code, want, err)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.state / "ramp.lock").exists())
        self.assertEqual(DEFAULT.read_bytes(), config)


class SmallWindow(Garden):
    """A window below a row minimum leaves those rows at "not enough data" for good."""

    def warnings(self, *args, **findings):
        self.rec("r1")
        plain = self.garden(*args)
        code, out, err = self.garden(*args, policy=self.policy(**findings))
        return code, out, [line for line in err.splitlines() if "warning" in line], plain

    def test_one_line_per_minimum_naming_its_row_kinds_and_both_numbers(self):
        _, _, lines, _ = self.warnings(window=3, gate_never_rejects_min_asks=5)
        self.assertEqual(lines, [
            "factory: warning: findings.window 3 is below findings.min_runs 4: fail_rate, stop_rate, "
            "strike_rate, wake_ups and fix_rounds rows cannot leave \"not enough data\"",
            "factory: warning: findings.window 3 is below findings.gate_never_rejects_min_asks 5: "
            "never_rejects rows cannot leave \"not enough data\"",
        ])

    def test_json_warns_too_and_output_and_exit_code_are_unchanged(self):
        code, out, lines, _ = self.warnings("--json", window=3, skip_never_fires_min_runs=4)
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("findings.skip_never_fires_min_runs 4: never_fires rows", lines[1])
        self.assertEqual(code, 0)
        self.assertNotIn("warnings", json.loads(out))

    def test_a_window_equal_to_a_minimum_is_not_a_warning(self):
        _, _, lines, _ = self.warnings(window=4, min_runs=4, gate_never_rejects_min_asks=4,
                                       skip_never_fires_min_runs=4)
        self.assertEqual(lines, [])

    def test_no_policy_no_warning(self):
        self.rec("r1")
        _, _, err = self.garden(policy=None)
        self.assertEqual(err, "")


REVIEWED = "start,implement,verify,review"


class ReviewCategory(Garden):
    """review_category_recurs: a category in at least review_category.min_runs_with of the window's
    runs with a review stage. The fixture has min_runs_with 2 and min_runs 3."""

    def reviewed(self, task, *findings, stages=REVIEWED):
        return self.rec(task, *(a for f in findings for a in ("--review-finding", f)), stages=stages)

    def review_rows(self, policy=POLICY):
        _, data = self.report(policy=policy)
        return {r["key"]: r for r in data["rows"] if r["kind"] == "review_category_recurs"}

    def test_a_category_in_min_runs_with_runs_is_a_finding(self):
        first = self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2", "1:correctness:major:2")
        self.reviewed("r3")
        row = self.review_rows()["review/correctness"]
        self.assertEqual((row["k"], row["n"], row["threshold"], row["state"], row["worst"]),
                         (2, 3, 2, "finding", "major"))
        quiet = self.policy(skip_never_fires_min_runs=99)  # the review skip rule's row stays out of the exit code
        self.assertEqual(self.garden(policy=quiet)[0], 1)
        self.amend(first, "review_findings=1:test-coverage:nit:1")
        rows = self.review_rows()
        self.assertEqual((rows["review/correctness"]["k"], rows["review/correctness"]["state"]), (1, "ok"))
        self.assertEqual((rows["review/test-coverage"]["k"], rows["review/test-coverage"]["worst"]), (1, "nit"))
        self.assertEqual(self.garden(policy=quiet)[0], 0)

    def test_n_at_min_runs_has_enough_data(self):
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2", "1:correctness:minor:1")
        row = self.review_rows()["review/correctness"]
        self.assertEqual((row["k"], row["n"], row["value"], row["state"]),
                         (2, 2, None, "not enough data (n < 3)"))
        self.reviewed("r3")
        self.assertEqual(self.review_rows()["review/correctness"]["state"], "finding")

    def test_n_counts_runs_with_a_review_stage_and_only_those(self):
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2")
        self.reviewed("r3")
        self.reviewed("x1", "1:correctness:blocker:1", stages=BASE)  # no review stage: not counted
        self.rec("x2")
        row = self.review_rows()["review/correctness"]
        self.assertEqual((row["k"], row["n"], row["worst"]), (1, 3, "minor"))

    def test_a_category_counts_once_per_run(self):
        self.reviewed("r1", "1:correctness:minor:1", "1:correctness:nit:3", "2:correctness:major:1")
        self.reviewed("r2")
        self.reviewed("r3")
        row = self.review_rows()["review/correctness"]
        self.assertEqual((row["k"], row["n"], row["state"], row["worst"]), (1, 3, "ok", "major"))

    def test_the_window_counts_runs_with_a_review_stage(self):
        self.reviewed("r0", "1:style:nit:1")
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2", "1:correctness:minor:1")
        for i in range(3):
            self.reviewed(f"r{i + 3}")
        for i in range(5):
            self.rec(f"x{i}")  # runs without a review stage take no place in the window
        rows = self.review_rows(policy=self.policy(window=5))
        self.assertEqual(sorted(rows), ["review/correctness"])
        self.assertEqual((rows["review/correctness"]["k"], rows["review/correctness"]["n"]), (2, 5))
        rows = self.review_rows(policy=None)
        self.assertEqual({k: (r["k"], r["n"], r["state"]) for k, r in rows.items()},
                         {"review/style": (1, 6, "no policy"), "review/correctness": (2, 6, "no policy")})

    def test_the_text_row_prints_k_over_n_the_category_and_the_worst_severity(self):
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2", "1:correctness:major:1", "1:style:nit:1")
        self.reviewed("r3")
        code, out, _ = self.garden()
        self.assertEqual(code, 1)
        self.assertRegex(out, r"(?m)^review/correctness\s+review_category_recurs\s+2/3\s+0\.67\s+>= 2 runs\s+finding; worst major$")
        self.assertRegex(out, r"(?m)^review/style\s+review_category_recurs\s+1/3\s+0\.33\s+>= 2 runs\s+ok; worst nit$")
        for line in out.splitlines():
            if line.startswith("review/"):
                m = ROW_RE.match(line)
                self.assertIsNotNone(m, line)

    def test_without_a_policy_counts_only(self):
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2", "1:correctness:minor:1")
        code, out, err = self.garden(policy=None)
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"(?m)^review/correctness\s+review_category_recurs\s+2/2\s+1\.00\s+-\s+no policy; worst minor$")
        row = self.review_rows(policy=None)["review/correctness"]
        self.assertEqual((row["threshold"], row["state"]), (None, "no policy"))

    def test_no_review_findings_no_rows(self):
        for i in range(3):
            self.reviewed(f"r{i}")
        self.assertEqual(self.review_rows(), {})

    def test_a_window_below_review_category_min_runs_warns(self):
        self.reviewed("r1")
        _, _, err = self.garden(policy=self.policy(window=4, review={"min_runs": 5}))
        self.assertIn("factory: warning: findings.window 4 is below review_category.min_runs 5: "
                      "review_category_recurs rows cannot leave \"not enough data\"", err)

    def test_a_window_equal_to_review_category_min_runs_is_not_a_warning(self):
        self.reviewed("r1")
        _, _, err = self.garden(policy=self.policy(window=4, review={"min_runs": 4, "min_runs_with": 4}))
        self.assertNotIn("review_category", err)

    def test_a_window_below_review_category_min_runs_with_warns(self):
        self.reviewed("r1")
        _, _, err = self.garden(policy=self.policy(window=4, review={"min_runs_with": 5}))
        self.assertIn("factory: warning: findings.window 4 is below review_category.min_runs_with 5: "
                      "review_category_recurs rows can never be a finding", err)

    def test_a_policy_without_review_category_is_refused(self):
        self.reviewed("r1")
        data = yaml.safe_load(POLICY.read_text())
        del data["review_category"]
        code, _, err = self.garden(policy=self.write("old.yml", yaml.safe_dump(data)))
        self.assertEqual(code, 2)
        self.assertIn("review_category", err)

    def test_propose_does_not_take_a_review_row(self):
        self.reviewed("r1", "1:correctness:minor:1")
        edit = self.write("edit.txt", "x\n")
        code, _, err = self.garden("propose", "--stage", "review", "--finding", "review/correctness:review_category_recurs",
                                   "--metric", "stage/review:fail_rate", "--direction", "down", "--target", "0.2",
                                   "--min-runs", "4", "--edit-file", edit, "--by", "tester")
        self.assertEqual(code, 2)
        self.assertIn("not a garden row", err)


class PolicySchema(unittest.TestCase):  # 24
    def test_schema_is_valid_and_the_fixture_fits(self):
        schema = json.loads(POLICY_SCHEMA.read_text())
        Draft202012Validator.check_schema(schema)
        errs = [e.message for e in Draft202012Validator(schema).iter_errors(yaml.safe_load(POLICY.read_text()))]
        self.assertEqual(errs, [])

    def test_review_category_and_both_its_keys_are_required(self):
        validator = Draft202012Validator(json.loads(POLICY_SCHEMA.read_text()))
        fixture = yaml.safe_load(POLICY.read_text())
        self.assertEqual(fixture["review_category"], {"min_runs_with": 2, "min_runs": 3})
        for change in (lambda d: d.pop("review_category"),
                       lambda d: d["review_category"].pop("min_runs_with"),
                       lambda d: d["review_category"].pop("min_runs"),
                       lambda d: d["review_category"].update(window=5),
                       lambda d: d["review_category"].update(min_runs=0)):
            data = yaml.safe_load(POLICY.read_text())
            change(data)
            self.assertTrue(list(validator.iter_errors(data)), data)


class GardenHtml(Garden):
    def _extract_payload(self, html: str) -> dict:
        m = re.search(r"const DATA = (\{.*?\});\n", html, re.S)
        self.assertIsNotNone(m, "DATA payload not found in HTML")
        return json.loads(m.group(1).replace("<\\/", "</"))

    def test_html_clean_runs_exits_0_and_creates_parents(self):
        self.rec("r1", "--note", "PR #12 done")
        self.rec("r2", "--skipped", "review")
        out_path = self.root / "nested" / "report.html"
        code, out, err = self.garden("--html", str(out_path))
        self.assertEqual(code, 0, err)
        self.assertIn("garden: wrote", out)
        self.assertTrue(out_path.is_file())
        html = out_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", html)
        payload = self._extract_payload(html)
        self.assertEqual(payload["project"], "example")
        self.assertEqual(payload["total_runs"], 2)
        self.assertEqual(payload["findings"], [])
        self.assertEqual(payload["runs"][1]["prs"], ["#12"])

    def test_html_empty_state_when_no_log(self):
        out_path = self.root / "empty.html"
        code, out, err = self.garden("--html", str(out_path))
        self.assertEqual(code, 0, err)
        self.assertIn("(0 runs, 0 findings)", out)
        payload = self._extract_payload(out_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["total_runs"], 0)
        self.assertEqual(payload["runs"], [])

    def test_html_stdout_dash(self):
        self.rec("r1")
        code, out, err = self.garden("--html", "-")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("<!DOCTYPE html>"))
        payload = self._extract_payload(out)
        self.assertEqual(payload["total_runs"], 1)

    def test_html_with_findings_exits_1(self):
        pol = self.policy(min_runs=2, stage_fail_rate=0.5)
        self.rec("r1", "--loop", "implement=1")
        self.rec("r2", "--loop", "implement=1")
        out_path = self.root / "findings.html"
        code, out, err = self.garden("--html", str(out_path), policy=pol)
        self.assertEqual(code, 1, err)
        self.assertIn("2 findings", out)
        payload = self._extract_payload(out_path.read_text(encoding="utf-8"))
        self.assertIn("stage/implement", {f["key"] for f in payload["findings"]})

    def test_html_escapes_script_closing_tag_in_note(self):
        self.rec("r1", "--note", "bad </script><script>alert(1)</script>")
        code, out, err = self.garden("--html", "-")
        self.assertEqual(code, 0, err)
        self.assertNotIn("bad </script>", out)
        self.assertIn(r"bad <\/script>", out)

    def test_html_rejects_json_subcommand_and_directory(self):
        self.rec("r1")
        code, _, err = self.garden("--json", "--html", str(self.root / "a.html"))
        self.assertEqual(code, 2)
        self.assertIn("cannot be combined", err)

        code, _, err = self.garden("--html", str(self.root))
        self.assertEqual(code, 2)
        self.assertIn("is a directory", err)

        edit = self.write("edit.txt", "x\n")
        code, _, err = self.garden("--html", str(self.root / "a.html"), "propose",
                                   "--stage", "verify", "--finding", "stage/verify:fail_rate",
                                   "--metric", "stage/verify:fail_rate", "--direction", "down",
                                   "--target", "0.2", "--min-runs", "4", "--edit-file", edit, "--by", "tester")
        self.assertEqual(code, 2)
        self.assertIn("cannot be combined", err)


if __name__ == "__main__":
    unittest.main()
