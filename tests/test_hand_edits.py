"""A hand-edited log with a float where the schema wants an integer: readers warn and read on."""
import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import run
from tests.test_garden_verify import Verify
from tests.test_scorecard import load_factory


class Floats(Verify):
    def hand_edit(self, seq, change):
        """Rewrite one event in place, as a person editing the log by hand would."""
        log = self.state / "ramp-log.yml"
        lines = log.read_text().splitlines()
        event = json.loads(lines[seq - 1][2:])
        change(event)
        lines[seq - 1] = "- " + json.dumps(event)
        log.write_text("\n".join(lines) + "\n")

    def status(self):
        return run("scorecard", "--state-dir", self.state, "status", "--json")

    def test_garden_warns_names_the_seq_and_field_and_prints_the_same(self):
        seqs = self.fails(5, "--review-finding", "1:correctness:minor:1")
        before = self.g(), self.g("--json")
        self.hand_edit(seqs[0], lambda e: e["loops"].update(verify=1.0))
        self.hand_edit(seqs[1], lambda e: e["review_findings"][0].update(count=1.0))
        for args, (code, out, _) in zip(((), ("--json",)), before):
            code2, out2, err2 = self.g(*args)
            self.assertEqual((code2, out2), (code, out))
            self.assertIn(f"factory: warning: seq {seqs[0]}: loops.verify is 1.0, not an integer", err2)
            self.assertIn(f"factory: warning: seq {seqs[1]}: review_findings[0].count is 1.0, not an integer", err2)
            self.assertEqual(err2.count("warning:"), 2, err2)
        self.assertNotIn("warnings", json.loads(before[1][1]))

    def test_status_warns_and_prints_the_same(self):
        self.task_rec("t1")
        self.task_rec("t2")
        before = self.status()
        self.hand_edit(3, lambda e: e.update(fix_rounds=0.0))
        code, out, err = self.status()
        self.assertEqual((code, out), before[:2])
        self.assertEqual(err, "factory: warning: seq 3: fix_rounds is 0.0, not an integer; read as 0\n")

    def test_an_amend_with_a_float_is_read_too(self):
        seq = self.fails(1)[0]
        self.task_rec("t1")
        self.amend(seq + 1, "findings=2", "worst=minor")
        before = self.status()
        self.hand_edit(seq + 2, lambda e: e["set"].update(findings=2.0))
        code, out, err = self.status()
        self.assertEqual((code, out), before[:2])
        self.assertIn(f"seq {seq + 2}: set.findings is 2.0, not an integer", err)

    def test_verify_reads_floats_and_keeps_its_verdict(self):
        iid = self.applied(4, 0)
        after = self.runs(4)
        _, plain = self.verify(iid)
        self.hand_edit(after[0], lambda e: e.update(findings=0.0, fix_rounds=0.0))
        self.hand_edit(4, lambda e: e["loops"].update(verify=1.0))
        code, out, err = self.g("--json", "verify", str(iid))
        self.assertEqual(json.loads(out), plain)
        self.assertIn(f"seq {after[0]}: fix_rounds is 0.0", err)
        self.assertIn("seq 4: loops.verify is 1.0", err)

    def test_a_float_in_a_field_that_is_not_an_integer_gets_no_float_warning(self):
        seqs = self.fails(5)
        self.hand_edit(seqs[0], lambda e: e.update(task=2.0, spec_changed=1.0, note=1.5))
        for args in ((), ("--json",)):
            code, _, err = self.g(*args)
            self.assertNotIn("Traceback", err)
            self.assertNotIn("not an integer", err)
        _, _, err = self.status()
        self.assertNotIn("not an integer", err)

    def test_a_fraction_still_loads(self):
        seqs = self.fails(5)
        self.hand_edit(seqs[0], lambda e: e["loops"].update(verify=1.5))
        code, _, err = self.g()
        self.assertEqual(code, 1, err)
        self.assertIn(f"seq {seqs[0]}: loops.verify is 1.5, not an integer\n", err)
        iid = self.propose()["id"]
        self.change_config()
        self.mark(iid, "applied")
        self.runs(4)
        code, _, err = self.g("verify", str(iid))
        self.assertIn(code, (0, 1), err)
        self.assertNotIn("Traceback", err)

    def test_a_float_in_a_number_field_is_not_a_warning(self):
        iid = self.applied(4, 0)
        self.assertIsInstance(self.events()[iid - 1]["hypothesis"]["target"], float)
        _, _, err = self.g()
        self.assertNotIn("warning", err)

    def test_writing_a_float_is_still_refused(self):
        factory = load_factory()
        with tempfile.TemporaryDirectory() as d:
            ramp = factory.Ramp(Path(d))
            with self.assertRaises(factory.FactoryError) as cm:
                ramp.append({"kind": "record", "task": "t1", "first_run_pass": True, "findings": 1.0,
                             "worst": "minor", "fix_rounds": 0, "overridden": False})
            self.assertIn("$.findings", str(cm.exception))
            self.assertFalse(ramp.log_path.exists())


if __name__ == "__main__":
    unittest.main()
