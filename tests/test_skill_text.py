"""SKILL.md cites real factory.yml keys and leaves numbers to the default file."""
import json
import re
import unittest

from tests.helpers import REPO


class SkillText(unittest.TestCase):
    def test_skill_cites_only_real_factory_yml_keys(self):
        schema = json.loads((REPO / "schema" / "factory.v2.schema.json").read_text())
        keys = set(schema["properties"])
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        cited = set()
        for group in re.findall(r"\*\*[^*]+\*\* \[([^\]]+)\]", skill):
            cited |= {k.split(".")[0] for k in re.findall(r"`([a-z_.]+)`", group)}
        self.assertTrue(cited)
        self.assertEqual(cited - keys, set())

    def test_skill_prose_carries_no_number_the_default_file_owns(self):
        skill = (REPO / "skills" / "factory" / "SKILL.md").read_text()
        for phrase in ("three or more", "last 20 lines", "fails the same task twice", "Below three pieces"):
            self.assertNotIn(phrase, skill)


if __name__ == "__main__":
    unittest.main()
