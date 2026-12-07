"""Version 2: inline gates, on_fail loops, the stricter checks, and v1 kept as it was."""
import tempfile
import unittest
from pathlib import Path

import yaml

from tests.helpers import DEFAULT, FIXTURES, V1_DEFAULT, run

SHAPES_V1 = FIXTURES / "v1" / "gates-shapes.yml"
SHAPES_V2 = FIXTURES / "v2" / "gates-shapes.yml"
GATES_MOVED = "[gates-moved] gates is not a v2 key; declare each gate under its stage (factory migrate does this)"
NOTE = "note: version 1 is read until v0.5.0; run factory migrate"
V1_GATE = {"id": "spec-approval", "stage": "spec", "at": "after", "approver": "human", "text": "approved"}


class Tmp(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)

    def config(self, mutate=None, base=DEFAULT) -> Path:
        data = yaml.safe_load(base.read_text())
        if mutate:
            mutate(data)
        path = self.dir / "factory.yml"
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        return path

    def validate(self, mutate, base=DEFAULT):
        return run("validate", self.config(mutate, base))


class InlineGates(Tmp):
    def test_top_level_gates_is_one_finding(self):
        for gates in ([], [V1_GATE]):
            with self.subTest(gates=gates):
                code, _, err = self.validate(lambda d: d.update(gates=gates))
                self.assertEqual(code, 1)
                self.assertIn(GATES_MOVED, err)
                self.assertEqual(err.count(": error: "), 1)

    def test_stage_key_in_an_inline_gate_is_a_schema_finding(self):
        code, _, err = self.validate(lambda d: d["stages"][1]["gates"][0].update(stage="spec"))
        self.assertEqual(code, 1)
        self.assertIn("stages[1].gates[0]: [schema]", err)

    def test_a_gate_id_used_in_two_stages_is_a_finding(self):
        gate = {"id": "spec-approval", "at": "before", "text": "again"}
        code, _, err = self.validate(lambda d: d["stages"][2].update(gates=[gate]))
        self.assertEqual(code, 1)
        self.assertIn("[gates-id] duplicate id 'spec-approval'", err)

    def test_an_undeclared_fact_names_the_inline_path(self):
        code, _, err = self.validate(lambda d: d["stages"][1]["gates"][0].update(when={"ghost": True}))
        self.assertEqual(code, 1)
        self.assertIn("stages[1].gates[0].when: [fact] fact 'ghost' is not declared", err)

    def test_name_defaults_to_the_id(self):
        code, out, _ = run("plan", "--config", DEFAULT, "--ask", "change")
        self.assertEqual(code, 0)
        self.assertIn("stage: implement → review", out)
        self.assertIn("stage: review → open PR", out)

    def test_plan_lists_gates_in_stage_order(self):
        args = ("--ask", "plan", "--fact", "release=true")
        _, v1, _ = run("plan", "--config", SHAPES_V1, *args)
        _, v2, _ = run("plan", "--config", SHAPES_V2, *args)
        self.assertIn("gates: spec-approval (after spec), spec-cap (before spec), release (before open PR), findings (on finding in check)", v1)
        self.assertIn("gates: spec-approval (after spec), spec-cap (before spec), findings (on finding in check), release (before open PR)", v2)


class Loops(Tmp):
    def test_on_fail_must_run_earlier(self):
        cases = [
            (lambda d: d["stages"][2].update(on_fail="ghost"), "stages[2].on_fail: [stage-ref] on_fail refers to unknown stage 'ghost'"),
            (lambda d: d["stages"][2].update(on_fail="review"), "[on-fail] 'review' does not run before 'implement' through needs or next"),
            (lambda d: d["stages"][4].update(on_fail="review"), "[on-fail] 'review' does not run before 'review'"),
        ]
        for mutate, message in cases:
            with self.subTest(message=message):
                code, _, err = self.validate(mutate)
                self.assertEqual(code, 1)
                self.assertIn(message, err)

    def test_on_fail_may_follow_next_backwards(self):
        # spec reaches implement only through spec.next
        code, _, err = self.validate(lambda d: d["stages"][2].update(on_fail="spec"))
        self.assertEqual(code, 0, err)

    def test_plan_prints_a_loop_only_when_both_stages_are_in_it(self):
        _, out, _ = run("plan", "--config", DEFAULT, "--ask", "change", "--fact", "behavior_change=true")
        loops = [l for l in out.splitlines() if l.startswith("loop:")]
        self.assertEqual(loops, [
            "loop: verify fails → implement (two strikes: 2 attempts, 1 rescope)",
            "loop: review fails → implement (two strikes: 2 attempts, 1 rescope)",
        ])
        _, out, _ = run("plan", "--config", DEFAULT, "--ask", "change")
        self.assertEqual([l for l in out.splitlines() if l.startswith("loop:")], [loops[1]])

    def test_a_loop_to_a_stage_outside_the_plan_is_not_printed(self):
        path = self.config(lambda d: d["stages"][2].update(on_fail="spec"))
        _, out, _ = run("plan", "--config", path, "--ask", "change")
        self.assertNotIn("implement fails", out)


class StricterChecks(Tmp):
    def test_check_stage_and_stage_checks_agree(self):
        code, _, err = self.validate(lambda d: d["checks"][0].update(stage="verify"))
        self.assertEqual(code, 1)
        self.assertIn("stages[4].checks: [check-stage] check 'tests-pass' is listed here but its stage is 'verify'", err)
        code, _, err = self.validate(lambda d: d["stages"][4]["checks"].remove("build-clean"))
        self.assertEqual(code, 1)
        self.assertIn("[check-stage] check 'build-clean' has stage 'review' but is not listed here", err)

    def test_params_are_closed(self):
        code, _, err = self.validate(lambda d: d["checks"][0].update(params={"tail_line": 20}))
        self.assertEqual(code, 1)
        self.assertIn("[schema]", err)
        code, _, err = self.validate(lambda d: d["checks"][0].update(params={"tail_lines": 0}))
        self.assertEqual(code, 1)
        code, _, err = self.validate(lambda d: d["checks"][0].update(params={"tail_lines": 20, "x-note": "kept"}))
        self.assertEqual(code, 0, err)

    @staticmethod
    def platforms(seams, paths):
        def mutate(d):
            d["repos"][0]["platform"] = "alpha"
            d["platforms"] = {"order": ["alpha"]}
            d["slices"]["seams"] = {seams: ["screens"]}
            d["hotspots"] = [{"id": "h", "name": "H", "paths": {paths: ["b/**"]}, "vectors": ["h.json"]}]
        return mutate

    def test_a_seam_platform_must_be_declared(self):
        code, _, err = self.validate(self.platforms(seams="beta", paths="alpha"))
        self.assertEqual(code, 1)
        self.assertIn("error: slices.seams: [platform] 'beta' is not in platforms.order", err)
        self.assertEqual(err.count(": error: "), 1)

    def test_a_hotspot_path_platform_must_be_declared(self):
        code, _, err = self.validate(self.platforms(seams="alpha", paths="beta"))
        self.assertEqual(code, 1)
        self.assertIn("error: hotspots[0].paths: [platform] 'beta' is not in platforms.order", err)
        self.assertEqual(err.count(": error: "), 1)

    def test_x_keys_are_not_platforms(self):
        def mutate(d):
            d["repos"][0]["platform"] = "alpha"
            d["platforms"] = {"order": ["alpha"]}
            d["slices"]["seams"] = {"alpha": ["screens"], "x-note": "kept"}
            d["hotspots"] = [{"id": "h", "name": "H", "paths": {"alpha": ["a/**"], "x-note": "kept"}}]
        code, _, err = self.validate(mutate)
        self.assertEqual(code, 0, err)

    def test_x_keys_are_allowed_where_v1_refused_them(self):
        def mutate(d):
            d["stages"][3]["role"] = {"inherit": "implement", "x-why": "same worker"}
            d["stages"][2]["role_variants"] = {"port": "implementer.first", "x-why": "a note, not a role"}
            d["facts"]["ui_change"] = {"description": "The diff changes something a user sees.", "x-why": "kept"}
            d["limits"]["two_strikes"]["x-why"] = "default"
            d["slices"]["kinds"]["x-why"] = "not a role"
        code, _, err = self.validate(mutate)
        self.assertEqual(code, 0, err)
        code, _, _ = self.validate(mutate, V1_DEFAULT)
        self.assertEqual(code, 1)

    def test_an_x_key_in_slices_kinds_is_still_a_role_in_version_1(self):
        code, _, err = self.validate(lambda d: d["slices"]["kinds"].update({"x-note": "kept"}), V1_DEFAULT)
        self.assertEqual(code, 1)
        self.assertIn("slices.kinds.x-note: [role] unknown role 'kept'", err)

    def test_x_keys_reach_no_output(self):
        def mutate(d):
            d["repos"][0]["platform"] = "alpha"
            d["platforms"] = {"order": ["alpha"]}
            d["stages"][2]["role_variants"] = {"slice": "from-slices", "x-why": "kept"}
            d["slices"]["kinds"]["x-why"] = "not a role"
            d["slices"]["seams"] = {"alpha": ["screens"], "x-note": "kept"}
            d["hotspots"] = [{"id": "h", "name": "H", "paths": {"alpha": ["a/**"], "x-note": "kept"}, "vectors": ["h.json"]}]
            d["render"] = {"blocks": ["stages", "asks", "triggers", "skip", "review-gate", "gates", "loops"]}
        path = self.config(mutate)
        code, _, err = run("validate", path)
        self.assertEqual(code, 0, err)
        doc = self.dir / "pipeline.md"
        doc.write_text("".join(f"<!-- factory:{b} -->\n<!-- /factory:{b} -->\n" for b in yaml.safe_load(path.read_text())["render"]["blocks"]))
        code, _, err = run("render", doc, "--config", path, "--write")
        self.assertEqual(code, 0, err)
        self.assertNotIn("x-", doc.read_text())
        board = self.dir / "board.json"
        for ask in ("plan-or-spec", "change", "ambiguous"):
            for extra in ((), ("--platforms", "alpha", "--board-file", board)):
                with self.subTest(ask=ask, extra=extra):
                    code, out, err = run("plan", "--config", path, "--ask", ask, *extra)
                    self.assertEqual(code, 0, err)
                    self.assertNotIn("x-", out + err)
                    if extra:
                        self.assertNotIn("x-", board.read_text())

    def test_a_when_skip_on_an_entry_only_stage_warns(self):
        rule = {"stage": "spec", "reason": "r", "text": "is skipped.", "when": {"behavior_change": True}}
        code, _, err = self.validate(lambda d: d["skip"].append(rule))
        self.assertEqual(code, 0)
        self.assertIn("skip[1]: never applies: 'spec' is reached only as an ask's entry", err)
        code, _, err = self.validate(lambda d: d["skip"].append(rule), V1_DEFAULT)
        self.assertNotIn("never applies", err)

    def test_a_never_or_optional_skip_on_an_entry_only_stage_does_not_warn(self):
        for key in ("never", "optional"):
            with self.subTest(key=key):
                rule = {"stage": "spec", "text": "is skipped.", key: True}
                code, _, err = run("validate", "--strict", self.config(lambda d: d["skip"].append(rule)))
                self.assertEqual(code, 0, err)
                self.assertNotIn("never applies", err)


class VersionOneUnchanged(Tmp):
    def test_validate_adds_only_the_note(self):
        code, out, err = run("validate", V1_DEFAULT, "--strict")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"{V1_DEFAULT}: ok (8 stages, 0 warning(s))\n")
        self.assertEqual(err, f"{V1_DEFAULT}: {NOTE}\n")
        _, _, err = run("validate", DEFAULT)
        self.assertNotIn("note:", err)

    def test_plan_matches_the_v2_default_apart_from_loops(self):
        for args in (("--ask", "change"), ("--ask", "change", "--fact", "behavior_change=true"),
                     ("--ask", "plan-or-spec", "--fact", "from_written_spec=true")):
            with self.subTest(args=args):
                _, v1, _ = run("plan", "--config", V1_DEFAULT, *args)
                _, v2, _ = run("plan", "--config", DEFAULT, *args)
                self.assertEqual(v1, "".join(l for l in v2.splitlines(True) if not l.startswith("loop:")))


class Blocks(Tmp):
    DOC = "<!-- factory:gates -->\n<!-- /factory:gates -->\n\n<!-- factory:loops -->\n<!-- /factory:loops -->\n"

    def setUp(self):
        super().setUp()
        self.config(lambda d: d.update(render={"doc": "pipeline.md", "blocks": ["gates", "loops"]}))
        (self.dir / "pipeline.md").write_text(self.DOC)

    def test_render_falls_back_to_render_doc(self):
        code, out, err = run("render", "--write", cwd=self.dir)
        self.assertEqual(code, 0, err)
        self.assertIn("rewrote 2 block(s): gates, loops", out)
        self.assertEqual((self.dir / "pipeline.md").read_text(), (
            "<!-- factory:gates -->\n"
            "- the frozen spec is approved before implementation starts\n"
            "<!-- /factory:gates -->\n\n"
            "<!-- factory:loops -->\n"
            "- verify fails → implement (two strikes: 2 attempts, 1 rescope)\n"
            "- review fails → implement (two strikes: 2 attempts, 1 rescope)\n"
            "<!-- /factory:loops -->\n"
        ))

    def test_check_doc_compares_the_gates_block_as_text(self):
        run("render", "--write", cwd=self.dir)
        code, out, _ = run("check-doc", cwd=self.dir)
        self.assertEqual(code, 0, out)
        self.assertIn("blocks: ok", out)
        self.assertNotIn("gates: ok (", out)
        doc = self.dir / "pipeline.md"
        doc.write_text(doc.read_text().replace("starts\n", "starts;\n"))
        code, out, _ = run("check-doc", cwd=self.dir)
        self.assertEqual(code, 1)
        self.assertIn("block gates: differs from factory.yml", out)

    def test_no_doc_and_no_render_doc_is_a_usage_error(self):
        self.config()
        code, _, err = run("render", "--check", cwd=self.dir)
        self.assertEqual(code, 2)
        self.assertIn("no DOC given and render.doc is not set", err)


if __name__ == "__main__":
    unittest.main()
