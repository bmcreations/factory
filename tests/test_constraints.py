import json
import os
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from jsonschema import Draft202012Validator

from tests.helpers import DEFAULT, FIXTURES, REPO, _cli_main, run

_cli_main()  # puts lib/ on sys.path, so mock.patch can name factory.scorecard

POLICY = FIXTURES / "garden-policy.yml"
SCHEMA = REPO / "schema" / "constraints.v1.schema.json"
REVIEWED = "start,implement,verify,review"
TS = "2026-01-01T00:00:00+00:00"


def event(cid, paths, ts=TS, text="Keep the cache key stable.", **extra):
    e = {"v": 1, "kind": "constraint", "id": cid, "ts": ts, "by": "tester", "text": text, "paths": paths,
         "source": {"type": "run", "seq": 2}}
    e.update(extra)
    return e


class Constraints(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.state = self.root / "state"
        self.file = self.root / "constraints.jsonl"

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def lines(self, *events):
        self.file.write_text("".join(json.dumps(e) + "\n" for e in events))

    def events(self):
        return [json.loads(line) for line in self.file.read_text().splitlines() if line.strip()]

    def config(self, project="example", name="other.yml"):
        return self.write(name, DEFAULT.read_text().replace("project: example", f"project: {project}"))

    def rec(self, task, *extra, stages="start,implement,verify", config=DEFAULT):
        code, out, err = run("scorecard", "--state-dir", self.state, "record", "--task", task,
                             "--config", config, "--stages", stages, *extra)
        self.assertEqual(code, 0, err)
        return int(re.search(r"recorded seq (\d+)", out).group(1))

    def c(self, *args, config=DEFAULT):
        cfg = ("--config", config) if config else ()
        sub, rest = args[0], args[1:]
        return run("constraints", sub, "--constraints", self.file, *cfg, *rest)

    def add(self, cid="cache-keys", *evidence, paths=("src/alpha/**",), text="Keep the cache key stable.",
            config=DEFAULT):
        return self.c("add", "--id", cid, "--text", text, "--paths", *paths, "--by", "tester",
                      "--state-dir", self.state, *evidence, config=config)

    def matched(self, *paths):
        code, out, err = run("constraints", "match", "--constraints", self.file, "--paths", *paths, "--json")
        self.assertEqual(code, 0, err)
        return [c["id"] for c in json.loads(out)]


class AddFromRun(Constraints):
    def test_a_completed_run_adds_a_constraint_that_matches_the_schema(self):
        seq = self.rec("r1", "--status", "completed")
        code, out, err = self.add("cache-keys", "--from-run", str(seq))
        self.assertEqual(code, 0, err)
        self.assertIn(f"added cache-keys to {self.file}", out)
        [e] = self.events()
        Draft202012Validator(json.loads(SCHEMA.read_text())).validate(e)
        self.assertEqual((e["kind"], e["id"], e["by"], e["paths"], e["source"]),
                         ("constraint", "cache-keys", "tester", ["src/alpha/**"], {"type": "run", "seq": seq}))
        datetime.fromisoformat(e["ts"])

    def test_a_failed_or_aborted_run_is_refused_and_nothing_is_written(self):
        for status in ("failed", "aborted"):
            seq = self.rec(f"r-{status}", "--status", status)
            code, _, err = self.add(f"from-{status}", "--from-run", str(seq))
            self.assertEqual(code, 1, err)
            self.assertIn(f"the run has status {status};", err)
        self.assertFalse(self.file.exists())

    def test_a_run_record_without_a_status_is_refused(self):
        seq = self.rec("r1")
        log = self.state / "ramp-log.yml"
        log.write_text(log.read_text().replace('"status": "completed", ', ""))
        code, _, err = self.add("cache-keys", "--from-run", str(seq))
        self.assertEqual(code, 1, err)
        self.assertIn("no status", err)

    def test_a_task_record_a_missing_seq_and_another_project_are_refused(self):
        code, _, err = run("scorecard", "--state-dir", self.state, "record", "--task", "t1", "--config", DEFAULT,
                           "--first-run", "pass", "--fix-rounds", "0")
        self.assertEqual(code, 0, err)
        code, _, err = self.add("cache-keys", "--from-run", "2")
        self.assertEqual(code, 1, err)
        self.assertIn("a task record", err)
        code, _, err = self.add("cache-keys", "--from-run", "99")
        self.assertEqual(code, 1, err)
        self.assertIn("no record with that seq", err)
        seq = self.rec("r1", "--status", "completed", config=self.config(project="other"))
        code, _, err = self.add("cache-keys", "--from-run", str(seq))
        self.assertEqual(code, 1, err)
        self.assertIn("project 'other'", err)
        self.assertFalse(self.file.exists())

    def test_policy_with_from_run_and_neither_evidence_flag_are_usage_errors(self):
        seq = self.rec("r1", "--status", "completed")
        self.assertEqual(self.add("cache-keys", "--from-run", str(seq), "--policy", POLICY)[0], 2)
        self.assertEqual(self.add("cache-keys")[0], 2)
        self.assertEqual(self.add("cache-keys", "--from-run", str(seq), "--from-review", "correctness")[0], 2)
        self.assertEqual(self.add("cache-keys", "--from-run", "0")[0], 2)


class AddFromReview(Constraints):
    def reviewed(self, task, *findings):
        return self.rec(task, *(a for f in findings for a in ("--review-finding", f)), stages=REVIEWED)

    def test_a_category_that_is_a_finding_adds_with_its_counts(self):
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2", "1:correctness:major:2")
        self.reviewed("r3")
        code, _, err = self.add("review-dates", "--from-review", "correctness", "--policy", POLICY)
        self.assertEqual(code, 0, err)
        [e] = self.events()
        self.assertEqual(e["source"], {"type": "review", "category": "correctness", "runs_with": 2, "runs": 3})

    def test_a_category_below_the_threshold_or_absent_is_refused(self):
        self.reviewed("r1", "1:correctness:minor:1")
        self.reviewed("r2")
        self.reviewed("r3")
        code, _, err = self.add("review-dates", "--from-review", "correctness", "--policy", POLICY)
        self.assertEqual(code, 1, err)
        self.assertIn("review/correctness is ok", err)
        code, _, err = self.add("review-dates", "--from-review", "naming", "--policy", POLICY)
        self.assertEqual(code, 1, err)
        self.assertFalse(self.file.exists())

    def test_no_policy_or_a_bad_category_is_a_usage_error(self):
        code, _, err = self.add("review-dates", "--from-review", "correctness")
        self.assertEqual(code, 2)
        self.assertIn("--from-review needs --policy", err)
        self.assertEqual(self.add("review-dates", "--from-review", "Bad Cat", "--policy", POLICY)[0], 2)


class AddInputs(Constraints):
    def setUp(self):
        super().setUp()
        self.seq = self.rec("r1", "--status", "completed")

    def test_a_duplicate_id_exits_2_even_when_retired(self):
        self.assertEqual(self.add("cache-keys", "--from-run", str(self.seq))[0], 0)
        code, _, err = self.add("cache-keys", "--from-run", str(self.seq))
        self.assertEqual(code, 2)
        self.assertIn("already in", err)
        self.assertEqual(self.c("retire", "cache-keys", "--by", "tester", "--reason", "gone")[0], 0)
        self.assertEqual(self.add("cache-keys", "--from-run", str(self.seq))[0], 2)

    def test_a_bad_glob_id_or_text_exits_2_and_writes_nothing(self):
        ev = ("--from-run", str(self.seq))
        for paths in (["/abs/**"], ["../x/**"], ["src/a/../b"]):
            code, _, err = self.add("cache-keys", *ev, paths=paths)
            self.assertEqual(code, 2, paths)
            self.assertIn("can match no path", err)
        self.assertEqual(self.add("Cache_Keys", *ev)[0], 2)
        self.assertEqual(self.add("-lead", *ev)[0], 2)
        self.assertEqual(self.add("x" * 41, *ev)[0], 2)
        self.assertEqual(self.add("cache-keys", *ev, text="x" * 301)[0], 2)
        self.assertEqual(self.add("cache-keys", *ev, text="two\nlines")[0], 2)
        self.assertEqual(self.add("cache-keys", *ev, paths=[f"src/{i}/**" for i in range(9)])[0], 2)
        self.assertFalse(self.file.exists())

    def test_the_limits_are_inclusive(self):
        ev = ("--from-run", str(self.seq))
        code, _, err = self.add("x" * 40, *ev, text="y" * 300, paths=[f"src/{i}/**" for i in range(8)])
        self.assertEqual(code, 0, err)

    def test_a_file_without_a_trailing_newline_gets_one_before_the_new_line(self):
        self.file.write_text(json.dumps(event("old-rule", ["src/beta/**"])))
        self.assertEqual(self.add("cache-keys", "--from-run", str(self.seq))[0], 0)
        self.assertEqual([e["id"] for e in self.events()], ["old-rule", "cache-keys"])

    def test_the_default_file_sits_beside_the_config(self):
        cfg = self.config()
        code, out, err = run("constraints", "add", "--id", "cache-keys", "--text", "t", "--paths", "src/**",
                             "--by", "tester", "--state-dir", self.state, "--from-run", str(self.seq),
                             "--config", cfg)
        self.assertEqual(code, 0, err)
        self.assertTrue((self.root / "constraints.jsonl").exists())


class ReadFile(Constraints):
    def test_an_unsupported_version_exits_3(self):
        self.lines(event("a-rule", ["src/**"]), dict(event("b-rule", ["src/**"]), v=2))
        before = Path(self.file).read_bytes()
        for args in (("list",), ("match", "--paths", "src/x"), ("check",),
                     ("add", "--id", "c-rule", "--text", "t", "--paths", "src/**", "--by", "t", "--from-run", "1"),
                     ("renew", "a-rule", "--by", "t", "--from-run", "1"),
                     ("retire", "a-rule", "--by", "t", "--reason", "r")):
            code, _, err = self.c(*args, config=DEFAULT if args[0] == "check" else None)
            self.assertEqual(code, 3, args)
            self.assertIn(":2: unsupported constraints version 2", err)
        self.assertEqual(Path(self.file).read_bytes(), before)

    def test_a_schema_failure_bad_json_or_bad_order_exits_2(self):
        cases = [
            [json.dumps(dict(event("a-rule", ["src/**"]), extra=1))],
            [json.dumps(event("a-rule", []))],
            [json.dumps(event("a-rule", ["src/**"], ts="yesterday"))],
            ["{not json"],
            ["[1, 2]"],
            [json.dumps(event("a-rule", ["src/**"])), json.dumps(event("a-rule", ["src/**"]))],
            [json.dumps({"v": 1, "kind": "retire", "id": "a-rule", "ts": TS, "by": "x", "reason": "r"})],
            [json.dumps(event("a-rule", ["src/**"])),
             json.dumps({"v": 1, "kind": "retire", "id": "a-rule", "ts": TS, "by": "x", "reason": "r"}),
             json.dumps({"v": 1, "kind": "renew", "id": "a-rule", "ts": TS, "by": "x",
                         "source": {"type": "run", "seq": 3}})],
        ]
        for lines in cases:
            self.file.write_text("\n".join(lines) + "\n")
            code, _, err = self.c("list", config=None)
            self.assertEqual(code, 2, (lines, err))

    def test_blank_lines_are_skipped_and_an_absent_default_file_is_empty(self):
        self.file.write_text("\n" + json.dumps(event("a-rule", ["src/**"])) + "\n\n")
        self.assertEqual(self.c("list", config=None)[1].split()[0], "a-rule")
        code, out, _ = run("constraints", "list", "--config", self.config(name="sub/factory.yml"))
        self.assertEqual((code, out), (0, "no constraints\n"))

    def test_a_named_file_that_is_missing_exits_2(self):
        code, _, err = self.c("list", config=None)
        self.assertEqual(code, 2)
        self.assertIn("no such file", err)


class RenewRetire(Constraints):
    def setUp(self):
        super().setUp()
        self.seq = self.rec("r1", "--status", "completed")
        self.assertEqual(self.add("cache-keys", "--from-run", str(self.seq))[0], 0)

    def test_renew_and_retire_only_append(self):
        before = self.file.read_bytes()
        code, out, err = self.c("renew", "cache-keys", "--by", "tester", "--state-dir", self.state,
                                "--from-run", str(self.seq))
        self.assertEqual(code, 0, err)
        self.assertIn("renewed cache-keys", out)
        mid = self.file.read_bytes()
        self.assertTrue(mid.startswith(before) and len(mid) > len(before))
        code, out, err = self.c("retire", "cache-keys", "--by", "tester", "--reason", "the cache is gone",
                                config=None)
        self.assertEqual(code, 0, err)
        self.assertIn("retired cache-keys", out)
        after = self.file.read_bytes()
        self.assertTrue(after.startswith(mid))
        kinds = [e["kind"] for e in self.events()]
        self.assertEqual(kinds, ["constraint", "renew", "retire"])
        schema = Draft202012Validator(json.loads(SCHEMA.read_text()))
        for e in self.events():
            schema.validate(e)

    def test_an_unknown_or_retired_id_is_refused(self):
        ev = ("--by", "tester", "--state-dir", self.state, "--from-run", str(self.seq))
        self.assertEqual(self.c("renew", "nope", *ev)[0], 1)
        self.assertEqual(self.c("retire", "nope", "--by", "t", "--reason", "r", config=None)[0], 1)
        self.assertEqual(self.c("retire", "cache-keys", "--by", "t", "--reason", "r", config=None)[0], 0)
        size = self.file.stat().st_size
        code, _, err = self.c("renew", "cache-keys", *ev)
        self.assertEqual(code, 1)
        self.assertIn("already retired", err)
        self.assertEqual(self.c("retire", "cache-keys", "--by", "t", "--reason", "r", config=None)[0], 1)
        self.assertEqual(self.file.stat().st_size, size)

    def test_renew_needs_evidence_that_holds(self):
        failed = self.rec("r2", "--status", "failed")
        size = self.file.stat().st_size
        code, _, _ = self.c("renew", "cache-keys", "--by", "tester", "--state-dir", self.state,
                            "--from-run", str(failed))
        self.assertEqual(code, 1)
        self.assertEqual(self.c("renew", "cache-keys", "--by", "tester")[0], 2)
        self.assertEqual(self.file.stat().st_size, size)

    def test_a_reason_over_200_characters_or_on_two_lines_exits_2(self):
        self.assertEqual(self.c("retire", "cache-keys", "--by", "t", "--reason", "r" * 201, config=None)[0], 2)
        self.assertEqual(self.c("retire", "cache-keys", "--by", "t", "--reason", "a\nb", config=None)[0], 2)
        self.assertEqual(self.c("retire", "cache-keys", "--by", "t", "--reason", "r" * 200, config=None)[0], 0)


class ListMatch(Constraints):
    def setUp(self):
        super().setUp()
        retire = {"v": 1, "kind": "retire", "id": "old-rule", "ts": TS, "by": "tester", "reason": "moved"}
        self.lines(event("beta-names", ["src/beta/**"]), event("old-rule", ["src/alpha/**"]), retire,
                   event("beta-reports", ["src/beta/reports/*.py"], ts="2026-02-01T00:00:00+00:00"))

    def test_list_shows_active_by_default_and_all_with_the_flag(self):
        code, out, _ = self.c("list", config=None)
        self.assertEqual((code, [line.split()[0] for line in out.splitlines()]), (0, ["beta-names", "beta-reports"]))
        code, out, _ = self.c("list", "--all", "--json", config=None)
        rows = json.loads(out)
        self.assertEqual([r["id"] for r in rows], ["beta-names", "old-rule", "beta-reports"])
        self.assertEqual(rows[1]["retired"], {"ts": TS, "by": "tester", "reason": "moved"})
        self.assertFalse(rows[1]["active"])
        self.assertIn("old-rule (src/alpha/**) retired: moved.", self.c("list", "old-rule", config=None)[1])

    def test_list_of_an_unknown_id_exits_2_and_an_empty_file_lists_nothing(self):
        self.assertEqual(self.c("list", "nope", config=None)[0], 2)
        self.file.write_text("")
        self.assertEqual(self.c("list", config=None)[:2], (0, "no constraints\n"))
        self.assertEqual(self.c("list", "--json", config=None)[:2], (0, "[]\n"))

    def test_match_by_path_and_by_glob_overlap(self):
        self.assertEqual(self.matched("src/beta/reports/x.py"), ["beta-reports", "beta-names"])
        self.assertEqual(self.matched("src/beta/main.py"), ["beta-names"])
        self.assertEqual(self.matched("src/beta/reports/*.md"), ["beta-reports", "beta-names"])  # same prefix
        self.assertEqual(self.matched("src/beta/other/*.md"), ["beta-names"])
        self.assertEqual(self.matched("src/beta/**"), ["beta-reports", "beta-names"])
        self.assertEqual(self.matched("src/alpha/**"), [])
        self.assertEqual(self.c("match", "--paths", "src/gamma/x", config=None)[:2], (0, "no constraint matches\n"))

    def test_globs_under_a_shared_double_star_overlap(self):
        self.lines(event("py-rule", ["src/beta/**/*.py"]))
        self.assertEqual(self.matched("src/beta/**/*.md"), ["py-rule"])
        self.assertEqual(self.matched("src/alpha/**/*.md"), [])

    def test_the_longer_literal_prefix_comes_first_then_the_newer(self):
        self.lines(event("new-broad", ["src/**"], ts="2026-03-01T00:00:00+00:00"),
                   event("old-deep", ["src/beta/reports/**"]),
                   event("old-broad", ["src/**"]))
        self.assertEqual(self.matched("src/beta/reports/a.py"), ["old-deep", "new-broad", "old-broad"])

    def test_a_bad_input_path_exits_2(self):
        self.assertEqual(self.c("match", "--paths", "/abs", config=None)[0], 2)
        self.assertEqual(self.c("match", "--paths", "../up", config=None)[0], 2)


class Check(Constraints):
    def now(self, when):
        return mock.patch("factory.scorecard.now", return_value=datetime.fromisoformat(when))

    def test_a_clean_file_exits_0(self):
        self.lines(event("cache-keys", ["src/alpha/**"]))
        self.write("src/alpha/a.py", "")
        with self.now("2026-02-01T00:00:00+00:00"):
            code, out, err = self.c("check", "--root", self.root)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "constraints: 1 active, no findings\n")

    def test_broad_stale_and_dead_findings_exit_1(self):
        self.lines(event("all-files", ["**/*.py"]), event("cache-keys", ["src/alpha/**"]),
                   event("fresh-gone", ["src/gone/**"], ts="2026-07-01T00:00:00+00:00"))
        self.write("src/alpha/a.py", "")
        with self.now("2026-07-02T00:00:00+00:00"):
            code, out, _ = self.c("check", "--root", self.root)
        self.assertEqual(code, 1)
        self.assertIn("all-files.paths[0]: [constraint-broad] **/*.py has no literal prefix", out)
        self.assertIn("cache-keys: [constraint-stale] added or last renewed 2026-01-01T00:00:00+00:00, 182 days ago; "
                      "limits.constraints.max_age_days is 180", out)
        self.assertIn("fresh-gone.paths[0]: [constraint-dead] src/gone/** matches no file", out)
        self.assertNotIn("fresh-gone: [constraint-stale]", out)
        self.assertNotIn("[constraint-dead]", self.c("check")[1])

    def test_a_renewal_resets_the_age_and_a_retired_constraint_is_not_checked(self):
        renew = {"v": 1, "kind": "renew", "id": "cache-keys", "ts": "2026-06-01T00:00:00+00:00", "by": "t",
                 "source": {"type": "run", "seq": 3}}
        retire = {"v": 1, "kind": "retire", "id": "all-files", "ts": TS, "by": "t", "reason": "r"}
        self.lines(event("cache-keys", ["src/alpha/**"]), renew, event("all-files", ["**"]), retire)
        with self.now("2026-07-02T00:00:00+00:00"):
            self.assertEqual(self.c("check")[:2], (0, "constraints: 1 active, no findings\n"))

    def test_a_bad_root_or_config_exits_2(self):
        self.lines(event("cache-keys", ["src/alpha/**"]))
        self.assertEqual(self.c("check", "--root", self.root / "missing")[0], 2)
        bad = self.write("bad.yml", "version: 2\n")
        self.assertEqual(self.c("check", config=bad)[0], 2)


class Usage(unittest.TestCase):
    def test_no_subcommand_or_a_missing_required_flag_exits_2(self):
        self.assertEqual(run("constraints")[0], 2)
        self.assertEqual(run("constraints", "add", "--id", "x", "--text", "t", "--paths", "a/**")[0], 2)
        self.assertEqual(run("constraints", "retire", "x", "--by", "t")[0], 2)
        self.assertEqual(run("constraints", "match")[0], 2)


# Each character Python's str.splitlines() splits on. A field holding one would end the line.
LINE_BREAKS = ("\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


class LineBreaks(Constraints):
    """Every accepted event reads back; a field with a line break is refused and the file keeps its bytes."""

    def setUp(self):
        super().setUp()
        self.seq = self.rec("r1", "--status", "completed")
        self.assertEqual(self.add("cache-keys", "--from-run", str(self.seq))[0], 0)
        self.before = self.file.read_bytes()

    def unchanged(self, code, what):
        self.assertEqual(code, 2, what)
        self.assertEqual(self.file.read_bytes(), self.before, what)

    def test_a_line_break_in_a_field_is_refused_and_writes_nothing(self):
        ev = ("--from-run", str(self.seq))
        for ch in LINE_BREAKS:
            with self.subTest(ch=ch):
                self.unchanged(self.add("new-rule", *ev, text=f"a{ch}b")[0], "text")
                self.unchanged(self.add("new-rule", *ev, paths=(f"src/a{ch}b/**",))[0], "paths")
                self.unchanged(self.c("add", "--id", "new-rule", "--text", "t", "--paths", "src/**",
                                      "--by", f"a{ch}b", "--state-dir", self.state, *ev)[0], "add --by")
                self.unchanged(self.c("renew", "cache-keys", "--by", f"a{ch}b", "--state-dir", self.state, *ev)[0],
                               "renew --by")
                self.unchanged(self.c("retire", "cache-keys", "--by", f"a{ch}b", "--reason", "r", config=None)[0],
                               "retire --by")
                self.unchanged(self.c("retire", "cache-keys", "--by", "t", "--reason", f"a{ch}b", config=None)[0],
                               "retire --reason")

    def test_a_trailing_newline_that_the_schema_pattern_lets_through_is_refused(self):
        ev = ("--from-run", str(self.seq))
        self.unchanged(self.add("new-rule\n", *ev)[0], "id")
        self.unchanged(self.add("new-rule", *ev, text="one line\n")[0], "text")
        self.unchanged(self.c("renew", "cache-keys\n", "--by", "t", "--state-dir", self.state, *ev)[0], "renew id")
        self.unchanged(self.c("retire", "cache-keys", "--by", "t\n", "--reason", "r", config=None)[0], "by")
        self.unchanged(self.c("retire", "cache-keys", "--by", "t", "--reason", "r\n", config=None)[0], "reason")

    def test_a_line_separator_in_a_file_is_a_field_error_on_its_own_line(self):
        for field, value in (("text", "a\u2028b"), ("id", "a-rule\n"), ("by", "t\x85"), ("ts", TS + "\n")):
            with self.subTest(field=field):
                self.file.write_bytes(self.before + (json.dumps(dict(event("a-rule", ["src/**"]), **{field: value}),
                                                                ensure_ascii=False) + "\n").encode())
                code, _, err = self.c("list", config=None)
                self.assertEqual(code, 2, err)
                self.assertIn(":2:", err)
                self.assertNotIn("not JSON", err)
        self.file.write_bytes(self.before + "\u2028\n".encode())
        self.assertEqual(self.c("list", config=None)[0], 2)  # not skipped as a blank line

    def test_non_utf8_argv_bytes_are_refused_before_the_file_is_opened(self):
        # A real process: the argv byte 0xff decodes to the lone surrogate U+DCFF.
        env = dict(os.environ)
        ev = ("--from-run", str(self.seq))
        new = self.root / "new.jsonl"
        for target in (self.file, new):
            with self.subTest(target=target.name):
                code, _, err = run("constraints", "add", "--constraints", target, "--config", DEFAULT,
                                   "--id", "new-rule", "--text", "bad\udcff", "--paths", "src/**", "--by", "t",
                                   "--state-dir", self.state, *ev, env=env)
                self.assertEqual(code, 2, err)
                self.assertIn("text is not valid UTF-8", err)
                self.assertNotIn("Traceback", err)
        self.assertEqual(self.file.read_bytes(), self.before)
        self.assertFalse(new.exists())
        self.unchanged(self.c("renew", "cache-keys", "--by", "t\udcff", "--state-dir", self.state, *ev)[0],
                       "renew --by")
        self.unchanged(self.c("retire", "cache-keys", "--by", "t", "--reason", "r\udcff", config=None)[0],
                       "retire --reason")

    def test_an_escaped_lone_surrogate_in_a_file_is_a_field_error(self):
        self.file.write_bytes(self.before + (json.dumps(event("a-rule", ["src/**"], text="a\udcffb")) + "\n").encode())
        code, _, err = self.c("list", config=None)
        self.assertEqual(code, 2, err)
        self.assertIn(":2: text is not valid UTF-8", err)

    def test_accepted_input_reads_back_with_crlf_and_non_ascii_text(self):
        text = "Use the caf\u00e9 helper \u2014 not strftime \u65e5\u4ed8."
        code, _, err = self.add("dates", "--from-run", str(self.seq), text=text, paths=("src/\u00e9t\u00e9/**",))
        self.assertEqual(code, 0, err)
        code, out, err = self.c("list", "--json", config=None)
        self.assertEqual(code, 0, err)
        self.assertEqual([(c["id"], c["text"]) for c in json.loads(out)],
                         [("cache-keys", "Keep the cache key stable."), ("dates", text)])
        self.file.write_bytes(self.file.read_bytes().replace(b"\n", b"\r\n"))
        code, out, err = self.c("list", config=None)
        self.assertEqual(code, 0, err)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["cache-keys", "dates"])


class IntegralFloatLimits(Constraints):
    def test_max_age_days_180_0_is_used_as_180(self):
        cfg = self.write("factory.yml", DEFAULT.read_text().replace("max_age_days: 180}", "max_age_days: 180.0}"))
        self.assertIn("max_age_days: 180.0}", cfg.read_text())
        self.assertEqual(run("validate", cfg, "--strict")[0], 0)
        self.lines(event("cache-keys", ["src/alpha/**"]))
        with mock.patch("factory.scorecard.now", return_value=datetime.fromisoformat("2026-07-02T00:00:00+00:00")):
            code, out, err = self.c("check", config=cfg)
        self.assertEqual(code, 1, err)
        self.assertIn("limits.constraints.max_age_days is 180\n", out)


class NamedFileMissing(Constraints):
    """A file named with --constraints that is not there: renew and retire exit 2 and create nothing;
    add creates it. The default file, when absent, is empty: renew and retire find no id and exit 1."""

    def setUp(self):
        super().setUp()
        self.seq = self.rec("r1", "--status", "completed")

    def test_renew_and_retire_exit_2_and_create_nothing(self):
        code, _, err = self.c("renew", "cache-keys", "--by", "t", "--state-dir", self.state,
                              "--from-run", str(self.seq))
        self.assertEqual(code, 2, err)
        self.assertIn("no such file", err)
        code, _, err = self.c("retire", "cache-keys", "--by", "t", "--reason", "r", config=None)
        self.assertEqual(code, 2, err)
        self.assertIn("no such file", err)
        self.assertFalse(self.file.exists())

    def test_add_creates_a_named_file(self):
        self.file = self.root / "sub" / "named.jsonl"
        self.file.parent.mkdir()
        self.assertEqual(self.add("cache-keys", "--from-run", str(self.seq))[0], 0)
        self.assertEqual([e["id"] for e in self.events()], ["cache-keys"])

    def test_an_absent_default_file_still_exits_1(self):
        cfg = self.config(name="sub/factory.yml")
        default = cfg.parent / "constraints.jsonl"
        code, _, err = run("constraints", "renew", "cache-keys", "--by", "t", "--config", cfg,
                           "--state-dir", self.state, "--from-run", str(self.seq))
        self.assertEqual(code, 1, err)
        code, _, err = run("constraints", "retire", "cache-keys", "--by", "t", "--reason", "r", "--config", cfg)
        self.assertEqual(code, 1, err)
        self.assertFalse(default.exists())


if __name__ == "__main__":
    unittest.main()
