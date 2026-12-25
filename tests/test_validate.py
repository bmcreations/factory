import json
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from tests.helpers import DEFAULT, FIXTURES, REPO, V1_DEFAULT, run


class SchemaFiles(unittest.TestCase):
    def test_schema_is_valid_draft_2020_12(self):
        for version in (1, 2):
            schema = json.loads((REPO / "schema" / f"factory.v{version}.schema.json").read_text())
            Draft202012Validator.check_schema(schema)

    def test_roles_have_no_duplicates_and_no_models(self):
        roles = yaml.safe_load((REPO / "schema" / "roles.v1.yml").read_text())["roles"]
        ids = [r["id"] for r in roles]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("human", ids)


class ExitCodes(unittest.TestCase):
    def test_0_default_file_is_valid(self):
        code, out, _ = run("validate", DEFAULT)
        self.assertEqual(code, 0)
        self.assertIn("8 stages", out)

    def test_0_warnings_do_not_fail(self):
        code, _, err = run("validate", FIXTURES / "multi.yml")
        self.assertEqual(code, 0)
        self.assertIn("hotspot 'codec' has no paths", err)
        self.assertIn("specs_in_progress", err)

    def test_1_schema_finding(self):
        code, _, err = run("validate", FIXTURES / "bad-schema.yml")
        self.assertEqual(code, 1)
        self.assertIn("'limits' is a required property", err)
        self.assertIn("'surprise'", err)

    def test_1_semantic_findings(self):
        code, _, err = run("validate", FIXTURES / "bad-semantic.yml")
        self.assertEqual(code, 1)
        self.assertIn("unknown stage 'verifyy'", err)
        self.assertIn("unknown role 'reviewer.nonesuch'", err)
        self.assertIn("fact 'no_such_fact' is not declared", err)

    def test_1_strict_turns_warnings_into_findings(self):
        code, _, _ = run("validate", "--strict", FIXTURES / "multi.yml")
        self.assertEqual(code, 1)

    def test_2_yaml_parse_error(self):
        code, _, err = run("validate", FIXTURES / "bad-yaml.yml")
        self.assertEqual(code, 2)
        self.assertIn("not valid YAML", err)
        # The pure-Python parser's words and its quoted line, whichever parser read the file first.
        self.assertIn("expected ',' or ']', but got '<stream end>'", err)
        self.assertIn("project: [unclosed", err)

    def test_2_missing_file(self):
        code, _, _ = run("validate", FIXTURES / "nope.yml")
        self.assertEqual(code, 2)

    def test_2_no_config_in_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run("validate", cwd=tmp)
        self.assertEqual(code, 2)
        self.assertIn("no factory.yml found", err)

    def test_2_unknown_subcommand(self):
        code, _, _ = run("frobnicate")
        self.assertEqual(code, 2)

    def test_3_unknown_version(self):
        code, _, err = run("validate", FIXTURES / "bad-version.yml")
        self.assertEqual(code, 3)
        self.assertIn("unsupported version 3", err)


class Discovery(unittest.TestCase):
    def test_finds_docs_factory_yml(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp, "docs")
            docs.mkdir()
            (docs / "factory.yml").write_text(DEFAULT.read_text())
            code, out, _ = run("validate", cwd=tmp)
        self.assertEqual(code, 0)
        self.assertIn("docs/factory.yml", out)

    def test_root_file_wins_over_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "docs").mkdir()
            Path(tmp, "docs", "factory.yml").write_text("version: 2\n")
            Path(tmp, "factory.yml").write_text(DEFAULT.read_text())
            code, _, _ = run("validate", cwd=tmp)
        self.assertEqual(code, 0)


class SemanticRules(unittest.TestCase):
    def check(self, mutate, base=DEFAULT):
        data = yaml.safe_load(base.read_text())
        mutate(data)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "factory.yml")
            path.write_text(yaml.safe_dump(data))
            return run("validate", path)

    def test_duplicate_stage_id(self):
        code, _, err = self.check(lambda d: d["stages"].append(dict(d["stages"][0])))
        self.assertEqual(code, 1)
        self.assertIn("duplicate stage id 'start'", err)

    def test_id_must_equal_slug_of_name(self):
        def mut(d):
            d["stages"][7]["name"] = "wrap up"
        code, _, err = self.check(mut)
        self.assertEqual(code, 1)
        self.assertIn("must equal slug(name)", err)

    def test_needs_cycle(self):
        def mut(d):
            d["stages"][1]["needs"] = ["finalize-spec"]
        code, _, err = self.check(mut)
        self.assertEqual(code, 1)
        self.assertIn("needs cycle", err)

    def test_inherit_cycle(self):
        def mut(d):
            by = {s["id"]: s for s in d["stages"]}
            by["implement"]["role"] = {"inherit": "verify"}
        code, _, err = self.check(mut)
        self.assertEqual(code, 1)
        self.assertIn("inherit cycle", err)

    def test_roles_extra_cannot_shadow_builtin(self):
        code, _, err = self.check(
            lambda d: d.update(roles_extra=[{"id": "orchestrator", "description": "x"}])
        )
        self.assertEqual(code, 1)
        self.assertIn("shadows a built-in role", err)

    def test_roles_extra_adds_a_role(self):
        def mut(d):
            d["roles_extra"] = [{"id": "implementer.custom", "description": "x"}]
            d["stages"][2]["role"] = "implementer.custom"
        code, _, _ = self.check(mut)
        self.assertEqual(code, 0)

    def test_gate_approver_must_be_known(self):
        code, _, err = self.check(lambda d: d["stages"][1]["gates"][0].update(approver="nobody.here"))
        self.assertEqual(code, 1)
        self.assertIn("stages[1].gates[0].approver: [role] unknown role 'nobody.here'", err)

    def test_v1_gate_approver_must_be_known(self):
        code, _, err = self.check(lambda d: d["gates"][0].update(approver="nobody.here"), V1_DEFAULT)
        self.assertEqual(code, 1)
        self.assertIn("gates[0].approver: [role] unknown role 'nobody.here'", err)

    def test_two_never_skips(self):
        def mut(d):
            rule = {"stage": "land", "text": "never", "never": True}
            d["skip"] += [rule, dict(rule)]
        code, _, err = self.check(mut)
        self.assertEqual(code, 1)
        self.assertIn("more than one never", err)

    def test_never_and_when_skip_on_one_stage(self):
        def mut(d):
            d["skip"].append({"stage": "review", "text": "never", "never": True})
        code, _, err = self.check(mut)
        self.assertEqual(code, 1)
        self.assertIn("both a never rule and a when rule", err)

    def test_unknown_check_reference(self):
        code, _, err = self.check(lambda d: d["stages"][4].update(checks=["ghost"]))
        self.assertEqual(code, 1)
        self.assertIn("unknown check 'ghost'", err)

    def test_platform_must_match_a_repo(self):
        code, _, err = self.check(lambda d: d.update(platforms={"order": ["ghost"]}))
        self.assertEqual(code, 1)
        self.assertIn("matches no repo platform", err)

    def test_repo_needs_base_branch(self):
        code, _, err = self.check(lambda d: d["repos"][0].pop("base_branch"))
        self.assertEqual(code, 1)
        self.assertIn("no base_branch", err)

    def test_extension_keys_are_allowed(self):
        code, _, _ = self.check(lambda d: d.update({"x-note": "kept"}))
        self.assertEqual(code, 0)

    def test_hotspot_vectors_checked_under_root(self):
        code, _, _ = run("validate", FIXTURES / "multi.yml", "--root", FIXTURES)
        self.assertEqual(code, 0)
        with tempfile.TemporaryDirectory() as tmp:
            code, _, err = run("validate", FIXTURES / "multi.yml", "--root", tmp)
        self.assertEqual(code, 1)
        self.assertIn("vectors/parser.json does not exist", err)


class ConstraintKeys(unittest.TestCase):
    check = SemanticRules.check

    def unmark(self, d):
        for s in d["stages"]:
            s.pop("constraints", None)

    def test_the_default_marks_spec_and_implement_and_passes_strict(self):
        data = yaml.safe_load(DEFAULT.read_text())
        self.assertEqual([s["id"] for s in data["stages"] if s.get("constraints")], ["spec", "implement"])
        self.assertEqual(data["limits"]["constraints"], {"per_brief": 10, "max_age_days": 180})
        self.assertEqual(run("validate", DEFAULT, "--strict")[0], 0)

    def test_limits_with_no_marked_stage_warns_constraints_unused(self):
        code, _, err = self.check(self.unmark)
        self.assertEqual(code, 0)
        self.assertIn("limits.constraints: [constraints-unused] no stage has constraints: true", err)
        with tempfile.TemporaryDirectory() as tmp:
            data = yaml.safe_load(DEFAULT.read_text())
            self.unmark(data)
            path = Path(tmp, "factory.yml")
            path.write_text(yaml.safe_dump(data))
            self.assertEqual(run("validate", path, "--strict")[0], 1)

    def test_no_limits_block_and_no_marks_is_clean(self):
        def both(d):
            self.unmark(d)
            del d["limits"]["constraints"]
        code, _, err = self.check(both)
        self.assertEqual(code, 0)
        self.assertNotIn("constraints", err)

    def test_the_schema_rejects_bad_constraint_keys(self):
        cases = [
            lambda d: d["limits"]["constraints"].update(per_brief=0),
            lambda d: d["limits"]["constraints"].update(max_age_days=0),
            lambda d: d["limits"]["constraints"].update(extra=1),
            lambda d: d["limits"]["constraints"].pop("max_age_days"),
            lambda d: d["limits"]["constraints"].pop("per_brief"),
            lambda d: d["stages"][1].update(constraints="yes"),
        ]
        for mutate in cases:
            code, _, err = self.check(mutate)
            self.assertNotEqual(code, 0, err)
            self.assertIn("constraints", err)
        self.assertEqual(self.check(lambda d: d["limits"]["constraints"].update({"x-note": "kept"}))[0], 0)


if __name__ == "__main__":
    unittest.main()
