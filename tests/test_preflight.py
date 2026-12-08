"""factory preflight: the spec header lint, and whether each check of a gate has its input."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.helpers import DEFAULT, FIXTURES, REPO, V1_DEFAULT, run

SPECS = FIXTURES / "specs"
V044 = FIXTURES / "v044"
GARDEN_SPEC = REPO / "docs" / "specs" / "factory-garden.md"
THIS_SPEC = REPO / "docs" / "specs" / "factory-subcommands.md"
SHAPES_V1 = FIXTURES / "v1" / "gates-shapes.yml"
SHAPES_V2 = FIXTURES / "v2" / "gates-shapes.yml"
NOTE = "note: version 1 is read until v0.5.0; run factory migrate"
APPLICABLE = ("tests-pass", "build-clean", "owned-paths", "never-and-done")

HEADER = """# Spec: alpha

GOAL: Alpha does one thing.

DONE MEANS: The thing is done.

NEVER: Alpha breaks.

OWNER: The alpha maintainer.
"""


class Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def write(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def config(self, mutate=None, base=DEFAULT, name="factory.yml") -> Path:
        data = yaml.safe_load(base.read_text())
        if mutate:
            mutate(data)
        return self.write(name, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))

    def lint(self, text: str, *extra):
        return run("preflight", self.write("spec.md", text), "--header-only", *extra)


class SpecHeader(Tmp):
    def assertLintFails(self, text, *needles):
        code, out, err = self.lint(text)
        self.assertEqual(code, 1, out + err)
        self.assertIn("[spec-header]", err)
        for needle in needles:
            self.assertIn(needle, err)
        return err

    def test_label_lines_pass(self):
        for spec in (SPECS / "label.md", GARDEN_SPEC):
            with self.subTest(spec=spec.name):
                code, out, err = run("preflight", spec, "--header-only")
                self.assertEqual(code, 0, err)
                self.assertEqual(out, f"{spec}: header ok\n")
                self.assertEqual(err, "")

    def test_headings_pass(self):
        for spec in (SPECS / "heading.md", THIS_SPEC):
            with self.subTest(spec=spec.name):
                code, out, err = run("preflight", spec, "--header-only")
                self.assertEqual(code, 0, err)
                self.assertEqual(out, f"{spec}: header ok\n")

    def test_column_form_passes(self):
        self.assertIn("GOAL        Beta", (SPECS / "column.md").read_text())
        self.assertIn("OWNER\tThe beta", (SPECS / "column.md").read_text())
        code, _, err = run("preflight", SPECS / "column.md", "--header-only")
        self.assertEqual(code, 0, err)

    def test_mixed_forms_pass(self):
        code, out, err = run("preflight", SPECS / "mixed.md", "--header-only", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        got = json.loads(out)
        self.assertEqual(set(got), {"ok", "spec"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["spec"], {
            "path": str(SPECS / "mixed.md"),
            "ok": True,
            "forms": {"GOAL": "heading", "DONE MEANS": "label", "NEVER": "heading", "OWNER": "column"},
            "findings": [],
        })

    def test_front_matter_and_title_may_precede_goal(self):
        code, _, err = run("preflight", SPECS / "front-matter.md", "--header-only")
        self.assertEqual(code, 0, err)
        # without a title, and front matter alone
        self.assertEqual(self.lint("---\na: b\n---\n" + HEADER.split("\n", 2)[2])[0], 0)

    def test_text_before_goal_fails(self):
        err = self.assertLintFails("# Spec: alpha\n\nThis spec covers alpha.\n\n" + HEADER.split("\n", 2)[2],
                                   'line 3: expected GOAL, found "This spec covers alpha."')
        # a second title is not allowed either
        self.assertLintFails("# One\n# Two\n" + HEADER.split("\n", 2)[2], 'line 2: expected GOAL, found heading "Two"')
        self.assertTrue(err.endswith("spec.md: 1 finding(s)\n"), err)

    def test_missing_label_fails(self):
        text = HEADER.replace("NEVER: Alpha breaks.\n\n", "")
        self.assertLintFails(text, "expected NEVER, found OWNER")

    def test_file_that_ends_early_names_each_missing_label(self):
        err = self.assertLintFails("GOAL: Alpha does one thing.\n",
                                   "DONE MEANS is missing", "NEVER is missing", "OWNER is missing")
        self.assertNotIn("GOAL is missing", err)
        self.assertIn("3 finding(s)", err)
        err = self.assertLintFails("", "GOAL is missing", "OWNER is missing")
        self.assertIn("4 finding(s)", err)

    def test_wrong_order_fails(self):
        text = "GOAL: a\n\nNEVER: c\n\nDONE MEANS: b\n\nOWNER: d\n"
        self.assertLintFails(text, "line 3: expected DONE MEANS, found NEVER")
        # a repeat is out of turn too
        self.assertLintFails("GOAL: a\nGOAL: again\n", "line 2: expected DONE MEANS, found GOAL")

    def test_other_heading_inside_the_header_fails(self):
        text = "## GOAL\n\nAlpha.\n\n## Background\n\nWhy.\n\n## DONE MEANS\n\nb\n\n## NEVER\n\nc\n\n## OWNER\n\nd\n"
        self.assertLintFails(text, 'line 5: expected DONE MEANS, found heading "Background"')

    def test_lowercase_label_fails(self):
        self.assertLintFails("# Title\n\n## Goal\n\nAlpha.\n", 'line 3: found heading "Goal"; write GOAL')
        # a label inside a longer heading is just another heading
        self.assertLintFails("## Goal and scope\n\nAlpha.\n", 'line 1: expected GOAL, found heading "Goal and scope"')
        # one space and no colon is not the column form
        self.assertLintFails("GOAL one sentence\n", 'line 1: expected GOAL, found "GOAL one sentence"')

    def test_bold_label_fails(self):
        self.assertLintFails("**GOAL:** Alpha.\n", 'line 1: expected GOAL, found "**GOAL:** Alpha."')

    def test_empty_section_fails(self):
        text = "## GOAL\na\n## DONE MEANS\nb\n## NEVER\n## OWNER\nd\n"
        err = self.assertLintFails(text, "NEVER is empty")
        self.assertIn("1 finding(s)", err)
        self.assertLintFails("GOAL: a\nDONE MEANS: b\nNEVER: c\nOWNER:\n", "OWNER is empty")
        # OWNER's content stops at the next heading
        self.assertLintFails("GOAL: a\nDONE MEANS: b\nNEVER: c\nOWNER:\n\n## Details\n\ntext\n", "OWNER is empty")

    def test_labels_in_a_code_fence_do_not_count(self):
        fenced = "```\nGOAL: a\nDONE MEANS: b\nNEVER: c\nOWNER: d\n```\n"
        self.assertLintFails(fenced, 'line 1: expected GOAL, found "```"')
        self.assertLintFails("# Title\n\n" + fenced, "line 3: expected GOAL")
        # inside a section, a fenced heading-like line is content, not a heading
        text = "GOAL: a\n```sh\n# not a heading\n```\nDONE MEANS: b\nNEVER: c\nOWNER: d\n"
        self.assertEqual(self.lint(text)[0], 0)

    def test_header_only_reads_no_config(self):
        self.assertFalse((self.dir / "factory.yml").exists())
        spec = self.write("spec.md", HEADER)
        code, out, err = run("preflight", spec, "--header-only", cwd=self.dir)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"{spec}: header ok\n")
        # an unreadable factory.yml beside it is not read either
        self.write("factory.yml", "version: [unclosed\n")
        self.assertEqual(run("preflight", spec, "--header-only", cwd=self.dir)[0], 0)

    def test_header_only_refuses_gate_flags(self):
        spec = self.write("spec.md", HEADER)
        for flags in (("--stage", "review"), ("--config", DEFAULT), ("--fact", "ui_change=true"),
                      ("--input", "tests-pass=x"), ("--files", "x"), ("--strict",)):
            with self.subTest(flags=flags):
                code, _, err = run("preflight", spec, "--header-only", *flags)
                self.assertEqual(code, 2, err)
                self.assertIn(flags[0], err)

    def test_unreadable_spec_exits_2(self):
        code, _, err = run("preflight", self.dir / "nope.md", "--header-only")
        self.assertEqual(code, 2)
        self.assertIn("cannot read", err)
        code, _, _ = run("preflight", self.dir, "--header-only")
        self.assertEqual(code, 2)
        bad = self.dir / "latin1.md"
        bad.write_bytes(b"GOAL: caf\xe9\n")
        self.assertEqual(run("preflight", bad, "--header-only")[0], 2)


class Gate(Tmp):
    def setUp(self):
        super().setUp()
        self.spec = self.write("spec.md", HEADER)
        self.tests = self.write("out/tests.txt", "Ran 3 tests\nOK\n")
        self.build = self.write("out/build.txt", "build ok\n")
        self.files = self.write("out/files.txt", "alpha-app/a.kt\n")

    def inputs(self, skip=()):
        out = []
        if "tests-pass" not in skip:
            out += ["--input", f"tests-pass={self.tests}"]
        if "build-clean" not in skip:
            out += ["--input", f"build-clean={self.build}"]
        if "files" not in skip:
            out += ["--files", self.files]
        return out

    def gate(self, *extra, config=DEFAULT, spec=None, skip=()):
        return run("preflight", spec or self.spec, "--config", config, *self.inputs(skip), *extra)

    def test_every_input_present(self):
        code, out, err = self.gate()
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(out.splitlines(), [
            f"{self.spec}: header ok",
            f"check tests-pass: evidence ok ({self.tests})",
            f"check build-clean: evidence ok ({self.build})",
            "check ui-exercised: not applicable (when ui_change=true)",
            f"check owned-paths: diff ok ({self.files})",
            "check never-and-done: reviewer ok (spec header)",
            "preflight: ok (5 checks at review, 0 warning(s))",
        ])
        self.assertEqual(self.gate("--strict")[0], 0)

    def test_missing_evidence_input(self):
        code, out, err = self.gate(skip=("tests-pass",))
        self.assertEqual(code, 1)
        self.assertIn("check tests-pass: evidence missing\n", out)
        self.assertIn(f"{DEFAULT}: error: [input-missing] check tests-pass is decided by evidence; "
                      "pass --input tests-pass=PATH\n", err)
        self.assertTrue(err.endswith(f"{DEFAULT}: 1 finding(s)\n"), err)
        self.assertNotIn("preflight: ok", out)

    def test_evidence_file_absent_or_empty(self):
        empty = self.write("out/empty.txt", "")
        for path in (self.dir / "out" / "nope.txt", empty, self.dir / "out"):
            with self.subTest(path=path.name):
                code, out, err = run("preflight", self.spec, "--config", DEFAULT, "--input", f"tests-pass={path}",
                                     "--input", f"build-clean={self.build}", "--files", self.files)
                self.assertEqual(code, 1, err)
                self.assertIn(f"check tests-pass: evidence missing ({path})", out)
                self.assertIn("[input-missing] check tests-pass", err)

    def test_diff_check_needs_files(self):
        code, out, err = self.gate(skip=("files",))
        self.assertEqual(code, 1)
        self.assertIn("check owned-paths: diff missing\n", out)
        self.assertIn("[input-missing] check owned-paths is decided by diff; pass --files FILE", err)
        nope = self.dir / "nope.txt"
        code, out, err = self.gate("--files", nope, skip=("files",))
        self.assertEqual(code, 1)
        self.assertIn(f"check owned-paths: diff missing ({nope})", out)
        self.assertIn("[input-missing] check owned-paths", err)
        # an empty list is a list
        self.assertEqual(self.gate("--files", self.write("empty.txt", ""), skip=("files",))[0], 0)

    def test_reviewer_check_needs_the_header(self):
        spec = self.write("bad.md", "This spec has no header.\n")
        code, out, err = self.gate(spec=spec)
        self.assertEqual(code, 1)
        self.assertIn(f"{spec}: error: [spec-header] line 1: expected GOAL", err)
        self.assertIn("check never-and-done: reviewer missing\n", out)
        self.assertIn("[input-missing] check never-and-done is decided by reviewer", err)
        # the other checks are still reported
        self.assertIn(f"check tests-pass: evidence ok ({self.tests})", out)

    def test_when_false_needs_no_input(self):
        code, out, _ = self.gate()
        self.assertIn("check ui-exercised: not applicable (when ui_change=true)", out)
        code, out, err = self.gate("--fact", "ui_change=true")
        self.assertEqual(code, 1)
        self.assertIn("check ui-exercised: evidence missing\n", out)
        self.assertIn("[input-missing] check ui-exercised", err)
        shot = self.write("out/shot.png", "png")
        code, out, err = self.gate("--fact", "ui_change=true", "--input", f"ui-exercised={shot}")
        self.assertEqual(code, 0, err)
        self.assertIn(f"check ui-exercised: evidence ok ({shot})", out)

    def test_stage_selects_the_checks(self):
        def move(d):
            next(c for c in d["checks"] if c["id"] == "build-clean")["stage"] = "implement"
            stages = {s["id"]: s for s in d["stages"]}
            stages["review"]["checks"].remove("build-clean")
            stages["implement"]["checks"] = ["build-clean"]
        cfg = self.config(move)
        code, out, err = self.gate(config=cfg, skip=("build-clean",))
        self.assertEqual(code, 0, err)
        self.assertNotIn("build-clean", out)
        self.assertIn("preflight: ok (4 checks at review, 0 warning(s))", out)
        code, out, err = run("preflight", self.spec, "--config", cfg, "--stage", "implement")
        self.assertEqual(code, 1)
        self.assertEqual(out.splitlines()[1:], ["check build-clean: evidence missing"])
        # an input for a check outside the stage is ignored
        code, out, err = run("preflight", self.spec, "--config", cfg, "--stage", "implement",
                             "--input", f"build-clean={self.build}", "--input", f"tests-pass={self.tests}")
        self.assertEqual(code, 0, err)
        self.assertIn("preflight: ok (1 checks at implement, 0 warning(s))", out)
        code, _, err = self.gate("--stage", "nope")
        self.assertEqual(code, 2)
        self.assertIn("--stage nope", err)

    def test_unknown_input_id_exits_2(self):
        code, _, err = self.gate("--input", f"nope={self.tests}")
        self.assertEqual(code, 2)
        self.assertIn("--input nope", err)
        code, _, err = self.gate("--input", "tests-pass")
        self.assertEqual(code, 2)
        self.assertIn("--input", err)
        code, _, err = self.gate("--input", f"tests-pass={self.tests}")
        self.assertEqual(code, 2)
        self.assertIn("given twice", err)
        # an input for a check that is not decided by evidence is ignored
        code, _, err = self.gate("--input", f"owned-paths={self.tests}")
        self.assertEqual(code, 0, err)

    def test_undeclared_fact_exits_2(self):
        code, _, err = self.gate("--fact", "nope=true")
        self.assertEqual(code, 2)
        self.assertIn("--fact nope", err)
        self.assertEqual(self.gate("--fact", "ui_change=maybe")[0], 2)

    def test_invalid_config_exits_1(self):
        cfg = self.write("factory.yml", (FIXTURES / "bad-schema.yml").read_text())
        code, out, err = run("preflight", self.spec, "--config", cfg)
        self.assertEqual(code, 1)
        self.assertIn("does not validate", err)

    def test_unsupported_version_exits_3(self):
        code, _, err = run("preflight", self.spec, "--config", FIXTURES / "bad-version.yml")
        self.assertEqual(code, 3, err)
        code, _, err = run("preflight", self.spec, "--config", self.dir / "nope.yml")
        self.assertEqual(code, 2, err)

    def test_config_is_found_as_plan_finds_it(self):
        shutil.copy(DEFAULT, self.dir / "factory.yml")
        code, out, err = run("preflight", self.spec, *self.inputs(), cwd=self.dir)
        self.assertEqual(code, 0, err)

    def test_json_shape(self):
        def undeclare(d):
            d["checks"][1].pop("decided_by", None)
        cfg = self.config(undeclare)
        code, out, err = run("preflight", self.spec, "--config", cfg, "--input", f"tests-pass={self.tests}", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(err, "")
        got = json.loads(out)
        self.assertEqual(list(got), ["ok", "spec", "stage", "checks", "warnings"])
        self.assertFalse(got["ok"])
        self.assertEqual(got["stage"], "review")
        self.assertEqual(got["spec"]["forms"], dict.fromkeys(("GOAL", "DONE MEANS", "NEVER", "OWNER"), "label"))
        self.assertEqual(got["checks"], [
            {"id": "tests-pass", "decided_by": "evidence", "status": "ok", "input": str(self.tests)},
            {"id": "build-clean", "decided_by": None, "status": "undeclared", "input": None},
            {"id": "ui-exercised", "decided_by": "evidence", "status": "not-applicable", "input": None},
            {"id": "owned-paths", "decided_by": "diff", "status": "missing", "input": None},
            {"id": "never-and-done", "decided_by": "reviewer", "status": "ok", "input": str(self.spec)},
        ])
        self.assertEqual({c["status"] for c in got["checks"]}, {"ok", "missing", "undeclared", "not-applicable"})
        self.assertEqual(len(got["warnings"]), 1)
        self.assertIn("[undeclared] check build-clean", got["warnings"][0])
        code, out, _ = self.gate("--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])


class DecidedBy(Tmp):
    def test_field_present_validates(self):
        for value in ("evidence", "diff", "reviewer"):
            with self.subTest(value=value):
                cfg = self.config(lambda d: d["checks"][0].update(decided_by=value))
                code, _, err = run("validate", cfg, "--strict")
                self.assertEqual(code, 0, err)

    def test_unknown_value_is_a_schema_error(self):
        cfg = self.config(lambda d: d["checks"][0].update(decided_by="ci"))
        code, _, err = run("validate", cfg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn("$.checks[0].decided_by: [schema]", err)

    def test_field_absent_warns_in_preflight_only(self):
        def strip(d):
            for c in d["checks"]:
                c.pop("decided_by", None)
        cfg = self.config(strip)
        code, out, err = run("validate", cfg, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertIn("0 warning(s)", out)
        spec = self.write("spec.md", HEADER)
        code, out, err = run("preflight", spec, "--config", cfg)
        self.assertEqual(code, 0, err)
        warnings = [l for l in err.splitlines() if "[undeclared]" in l]
        self.assertEqual(len(warnings), len(APPLICABLE), err)
        for cid in APPLICABLE:
            self.assertIn(f"check {cid}: undeclared", out)
            self.assertIn(f"{cfg}: warning: [undeclared] check {cid} has no decided_by", err)
        self.assertIn("check ui-exercised: not applicable", out)
        self.assertIn("preflight: ok (5 checks at review, 4 warning(s))", out)
        code, out, err = run("preflight", spec, "--config", cfg, "--strict")
        self.assertEqual(code, 1)
        self.assertIn(f"{cfg}: 4 warning(s) with --strict", err)
        self.assertNotIn("preflight: ok", out)

    def test_v1_refuses_the_field(self):
        def add(d):
            d["checks"][0]["decided_by"] = "evidence"
        cfg = self.config(add, base=V1_DEFAULT)
        code, _, err = run("validate", cfg)
        self.assertEqual(code, 1)
        self.assertIn("decided_by", err)

    def test_v1_config_is_all_undeclared(self):
        spec = self.write("spec.md", HEADER)
        code, out, err = run("preflight", spec, "--config", V1_DEFAULT)
        self.assertEqual(code, 0, err)
        for cid in APPLICABLE:
            self.assertIn(f"check {cid}: undeclared", out)
        self.assertIn("check ui-exercised: not applicable (when ui_change=true)", out)
        self.assertEqual(out.count(": undeclared"), len(APPLICABLE))

    def test_x_key_on_a_check_is_ignored(self):
        def mark(d):
            d["checks"][0].pop("decided_by", None)
            d["checks"][0]["x-decided-by"] = "reviewer"
        cfg = self.config(mark)
        self.assertEqual(run("validate", cfg, "--strict")[0], 0)
        spec = self.write("spec.md", HEADER)
        code, out, _ = run("preflight", spec, "--config", cfg, "--json")
        self.assertEqual(json.loads(out)["checks"][0],
                         {"id": "tests-pass", "decided_by": None, "status": "undeclared", "input": None})

    def test_the_default_declares_every_check(self):
        data = yaml.safe_load(DEFAULT.read_text())
        self.assertEqual([c["id"] for c in data["checks"] if "decided_by" not in c], [])
        self.assertEqual({c["id"]: c["decided_by"] for c in data["checks"]}, {
            "tests-pass": "evidence", "build-clean": "evidence", "ui-exercised": "evidence",
            "owned-paths": "diff", "never-and-done": "reviewer",
        })


class Unchanged(Tmp):
    def test_v044_default_validates_as_it_did(self):
        code, out, err = run("validate", "default.yml", "--strict", cwd=V044)
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(out, (V044 / "validate.txt").read_text())

    def test_v044_default_plans_as_it_did(self):
        code, out, err = run("plan", "--config", "default.yml", "--ask", "plan-or-spec", cwd=V044)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, (V044 / "plan.txt").read_text())

    def test_field_changes_no_plan_or_render(self):
        for ask in ("plan-or-spec", "change"):
            with self.subTest(ask=ask):
                old = run("plan", "--config", V044 / "default.yml", "--ask", ask, "--fact", "ui_change=true")
                new = run("plan", "--config", DEFAULT, "--ask", ask, "--fact", "ui_change=true")
                self.assertEqual(old, new)
        written = []
        for cfg in (V044 / "default.yml", DEFAULT):
            doc = self.write(f"doc-{len(written)}.md", "# Gate\n\n<!-- factory:review-gate -->\n<!-- /factory:review-gate -->\n")
            code, _, err = run("render", doc, "--config", cfg, "--write")
            self.assertEqual(code, 0, err)
            written.append(doc.read_bytes())
        self.assertEqual(written[0], written[1])
        self.assertIn(b"- The build or typecheck is clean.\n", written[1])

    def test_v1_default_is_unchanged(self):
        code, out, err = run("validate", V1_DEFAULT, "--strict")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"{V1_DEFAULT}: ok (8 stages, 0 warning(s))\n")
        self.assertEqual(err, f"{V1_DEFAULT}: {NOTE}\n")
        code, out, _ = run("migrate", V1_DEFAULT)
        self.assertEqual(code, 0)
        hand = "".join(l for l in DEFAULT.read_text().splitlines(True)
                       if l.strip() != "on_fail: implement" and not l.strip().startswith("decided_by: "))
        self.assertEqual(out, hand)
        code, out, err = run("migrate", SHAPES_V1)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, SHAPES_V2.read_text())

    def test_ramp_v040_status_is_unchanged(self):
        state = self.dir / "state"
        shutil.copytree(FIXTURES / "ramp-v040", state)
        code, out, err = run("scorecard", "--policy", FIXTURES / "ramp-policy.yml", "--state-dir", state,
                             "status", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, (FIXTURES / "ramp-v040" / "status.json").read_text())


if __name__ == "__main__":
    unittest.main()
