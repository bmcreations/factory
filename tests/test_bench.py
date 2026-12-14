"""Tests for `factory bench`, per-(model, role) scorecard ramps, and `garden` model slicing."""
import itertools
import json
import random
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from tests.helpers import DEFAULT, FIXTURES, REPO, run

RAMP_POLICY = FIXTURES / "ramp-policy.yml"
GARDEN_POLICY = FIXTURES / "garden-policy.yml"
LOG_SCHEMA = REPO / "schema" / "ramp-log.v1.schema.json"
MANIFEST_SCHEMA = REPO / "schema" / "bench-manifest.v1.schema.json"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _make_sample_repo(path: Path) -> tuple[str, str]:
    """Create a generic git repo with two commits: parent_sha and target_sha."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "tester")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "src").mkdir()
    (path / "src" / "calc.py").write_text("def add(a, b):\n    return a - b  # bug\n", encoding="utf-8")
    (path / "test_calc.py").write_text(
        "from src.calc import add\nassert add(2, 3) == 5, f'got {add(2, 3)}'\n",
        encoding="utf-8",
    )
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--no-verify", "-m", "initial buggy implementation")
    parent_sha = _git(path, "rev-parse", "HEAD")

    (path / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--no-verify", "-m", "fix add bug")
    target_sha = _git(path, "rev-parse", "HEAD")
    return parent_sha, target_sha


def _write_manifest(path: Path, parent_sha: str, target_sha: str | None = None, **overrides) -> Path:
    task = {
        "id": "fix-add",
        "repo": "app",
        "parent_sha": parent_sha,
        "role": "implementer.first",
        "prompt": "Fix add(a, b) in src/calc.py so it returns the sum of a and b.",
        "probe_cmd": ["python3", "-B", "test_calc.py"],
        "rubric": [
            {"id": "correctness", "description": "Returns a + b", "weight": 2},
            {"id": "minimal", "description": "Changes only what is needed", "weight": 1},
        ],
        "limits": {"timeout_seconds": 60, "probe_timeout_seconds": 30, "max_diff_bytes": 4096, "max_files_changed": 2},
        "allowed_paths": ["src/**"],
        "forbidden_patterns": ["SECRET_GOLD_TOKEN"],
    }
    if target_sha:
        task["target_sha"] = target_sha
    task.update(overrides.pop("task_overrides", {}))
    manifest = {
        "version": 1,
        "project": "example",
        "suite": "golden-v1",
        "tasks": [task],
    }
    manifest.update(overrides)
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return path


class BenchTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.root = Path(self._dir.name)
        self.state = self.root / "state"
        self.repo = self.root / "app"
        self.parent_sha, self.target_sha = _make_sample_repo(self.repo)
        self.manifest = _write_manifest(self.root / "bench.yml", self.parent_sha, self.target_sha)
        self.addCleanup(self._check_log_schema)

    def _check_log_schema(self):
        log_path = self.state / "ramp-log.yml"
        if not log_path.exists():
            return
        validator = Draft202012Validator(json.loads(LOG_SCHEMA.read_text(encoding="utf-8")))
        for ev in yaml.safe_load(log_path.read_text(encoding="utf-8")) or []:
            errs = [f"{list(e.absolute_path)}: {e.message}" for e in validator.iter_errors(ev)]
            self.assertEqual(errs, [], f"event does not fit schema: {ev}")


class BenchValidate(BenchTestCase):
    def test_valid_manifest_with_root_exits_0(self):
        code, out, err = run("bench", "validate", self.manifest, "--root", self.root, "--strict")
        self.assertEqual(code, 0, err)
        self.assertIn("bench validate: ok", out)

    def test_unsupported_version_exits_3(self):
        bad = _write_manifest(self.root / "v9.yml", self.parent_sha, version=9)
        code, _, err = run("bench", "validate", bad)
        self.assertEqual(code, 3, err)
        self.assertIn("unsupported bench manifest version", err)

    def test_schema_error_exits_2(self):
        bad = self.root / "bad.yml"
        bad.write_text("version: 1\nproject: example\n", encoding="utf-8")
        code, _, err = run("bench", "validate", bad)
        self.assertEqual(code, 2, err)

    def test_prompt_leak_and_missing_sha_exit_1(self):
        leaked = _write_manifest(
            self.root / "leaked.yml",
            "deadbeef" * 5,
            self.target_sha,
            task_overrides={"prompt": f"See {self.target_sha[:7]} and SECRET_GOLD_TOKEN"},
        )
        code, out, _ = run("bench", "validate", leaked, "--root", self.root, "--json")
        self.assertEqual(code, 1)
        data = json.loads(out)
        joined = "\n".join(data["errors"])
        self.assertIn("[bench-leak]", joined)
        self.assertIn("[sha-missing]", joined)

    def test_strict_turns_short_sha_and_missing_rubric_into_findings(self):
        m = _write_manifest(
            self.root / "warn.yml",
            self.parent_sha[:8],
            task_overrides={"rubric": [], "limits": {}},
        )
        code, _, _ = run("bench", "validate", m)
        self.assertEqual(code, 0)
        code_strict, out, _ = run("bench", "validate", m, "--strict", "--json")
        self.assertEqual(code_strict, 1)
        warnings = "\n".join(json.loads(out)["warnings"])
        self.assertIn("[short-sha]", warnings)
        self.assertIn("[no-rubric]", warnings)
        self.assertIn("[no-timeout]", warnings)


class BenchPrepareAuditProbe(BenchTestCase):
    def test_prepare_creates_isolated_archive_at_parent_sha(self):
        work = self.root / "work-a"
        code, out, err = run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work, "--json")
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["clean"])
        # File content must match parent_sha (buggy), not target_sha (fixed)
        self.assertIn("return a - b", (work / "src" / "calc.py").read_text(encoding="utf-8"))
        # Zero remotes and exactly 1 commit (bench-base)
        self.assertEqual(_git(work, "remote"), "")
        self.assertEqual(_git(work, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(_git(work, "log", "-1", "--format=%s"), "bench-base")
        # Refuses non-empty target dir
        code2, _, _ = run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        self.assertEqual(code2, 2)

    def test_audit_detects_scope_limit_contamination_and_remote_violations(self):
        work = self.root / "work-audit"
        code, _, err = run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        self.assertEqual(code, 0, err)
        # Clean edit inside allowed_paths
        (work / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        diff_file = self.root / "out.diff"
        code, out, err = run("bench", "audit", work, "--manifest", self.manifest, "--task", "fix-add", "--out-diff", diff_file, "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["clean"])
        self.assertIn("+    return a + b", diff_file.read_text(encoding="utf-8"))

        # Now violate scope, contamination, and git isolation
        (work / "outside.txt").write_text("SECRET_GOLD_TOKEN\n", encoding="utf-8")
        _git(work, "remote", "add", "origin", str(self.repo))
        code, out, _ = run("bench", "audit", work, "--manifest", self.manifest, "--task", "fix-add", "--json")
        self.assertEqual(code, 1)
        findings = "\n".join(json.loads(out)["findings"])
        self.assertIn("[isolation-remote]", findings)
        self.assertIn("[scope-violation]", findings)
        self.assertIn("[contamination-diff]", findings)

    def test_probe_pass_fail_and_timeout(self):
        work = self.root / "work-probe"
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        probe_out = self.root / "probe-fail.json"
        # Initially buggy -> probe fails (exit 1)
        code, _, _ = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work, "--out", probe_out)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(probe_out.read_text(encoding="utf-8"))["passed"])

        # Fix bug -> probe passes (exit 0)
        (work / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        probe_ok = self.root / "probe-ok.json"
        code, out, err = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work, "--out", probe_ok, "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["passed"])

        # Timeout test
        slow_manifest = _write_manifest(
            self.root / "slow.yml", self.parent_sha,
            task_overrides={"probe_cmd": ["python3", "-c", "import time; time.sleep(5)"]},
        )
        code, out, _ = run("bench", "probe", slow_manifest, "--task", "fix-add", "--workdir", work, "--timeout", "1", "--json")
        self.assertEqual(code, 1)
        self.assertTrue(json.loads(out)["timed_out"])


class BenchPackageAndScore(BenchTestCase):
    def test_blinded_package_and_unblinded_score(self):
        w_inc = self.root / "incumbent-dir"
        w_cand = self.root / "candidate-dir"
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w_inc)
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w_cand)
        # Incumbent leaves bug; candidate fixes it
        (w_inc / "src" / "calc.py").write_text("# model-incumbent-v1 attempt\ndef add(a, b):\n    return a - b\n", encoding="utf-8")
        (w_cand / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        p_inc = self.root / "p_inc.json"
        p_cand = self.root / "p_cand.json"
        run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", w_inc, "--out", p_inc)
        run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", w_cand, "--out", p_cand)

        pkg = self.root / "pkg"
        code, out, err = run(
            "bench", "package", self.manifest, "--task", "fix-add",
            "--arm", f"model-incumbent-v1={w_inc}",
            "--arm", f"model-candidate-v2={w_cand}",
            "--probe-file", f"model-incumbent-v1={p_inc}",
            "--probe-file", f"model-candidate-v2={p_cand}",
            "--seed", "42", "--out", pkg, "--json",
        )
        self.assertEqual(code, 0, err)
        # Blinding check: real arm names and workdir paths must not appear in judge-packet.{json,md}
        pkt_json_text = (pkg / "judge-packet.json").read_text(encoding="utf-8")
        pkt_md_text = (pkg / "judge-packet.md").read_text(encoding="utf-8")
        for secret in ("model-incumbent-v1", "model-candidate-v2", str(w_inc), str(w_cand)):
            self.assertNotIn(secret, pkt_json_text)
            self.assertNotIn(secret, pkt_md_text)

        # Find which blinded label is candidate
        key = json.loads((pkg / "blinding-key.json").read_text(encoding="utf-8"))
        cand_label = next(k for k, v in key["mapping"].items() if v == "model-candidate-v2")
        inc_label = next(k for k, v in key["mapping"].items() if v == "model-incumbent-v1")

        verdict_file = self.root / "verdict.json"
        verdict_file.write_text(json.dumps({
            "winner": cand_label,
            "judge_model": "gemini-judge-v1",
            "scores": {
                cand_label: {"correctness": 5, "minimal": 5},
                inc_label: {"correctness": 1, "minimal": 3},
            },
            "rationale": "Fixes the operator bug cleanly.",
        }), encoding="utf-8")

        score_out = self.root / "score.json"
        code, out, err = run("bench", "score", "--package", pkg, "--verdict", verdict_file, "--out", score_out, "--json")
        self.assertEqual(code, 0, err)
        scored = json.loads(out)
        self.assertEqual(scored["winner"], "model-candidate-v2")
        self.assertEqual(scored["weighted_totals"]["model-candidate-v2"], 15.0)
        self.assertEqual(scored["weighted_totals"]["model-incumbent-v1"], 5.0)
        self.assertEqual(scored["warnings"], [])

        # Tampered judge-packet.json must be refused (exit 2)
        (pkg / "judge-packet.json").write_text(pkt_json_text + " ", encoding="utf-8")
        code_tamper, _, err_tamper = run("bench", "score", "--package", pkg, "--verdict", verdict_file)
        self.assertEqual(code_tamper, 2)
        self.assertIn("sha256 mismatch", err_tamper)

    def test_cross_lab_warning_on_same_lab_judge(self):
        w1 = self.root / "w1"
        w2 = self.root / "w2"
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w1)
        run("bench", "prepare", self.manifest, "--task", "fix-add", "--root", self.root, "--out", w2)
        pkg = self.root / "pkg-lab"
        run("bench", "package", self.manifest, "--task", "fix-add",
            "--arm", f"claude-inc={w1}", "--arm", f"gpt-cand={w2}", "--seed", "1", "--out", pkg)
        verdict = self.root / "v.json"
        verdict.write_text(json.dumps({"winner": "tie", "judge_model": "claude-judge"}), encoding="utf-8")
        code, out, err = run("bench", "score", "--package", pkg, "--verdict", verdict, "--json")
        self.assertEqual(code, 0)
        self.assertIn("cross-lab warning", err)
        self.assertEqual(json.loads(out)["winner"], "tie")


class BenchRecordAndCandidateRamp(BenchTestCase):
    def test_bench_record_status_and_gated_candidate_ramp_lifecycle(self):
        # Empty bench status creates nothing
        code, out, _ = run("bench", "status", "--state-dir", self.state)
        self.assertEqual(code, 0)
        self.assertIn("no bench records", out)
        self.assertFalse(self.state.exists())

        # Init with --require-bench fails (exit 1) before a passing bench verdict exists
        code, _, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "init", "--model", "model-cand", "--role", "implementer.first", "--step", "1", "--require-bench",
        )
        self.assertEqual(code, 1)
        self.assertIn("requires a passing bench verdict", err)

        # Record a failing bench verdict -> still blocked
        code, _, err = run(
            "bench", "record", "--state-dir", self.state,
            "--project", "example", "--suite", "golden-v1",
            "--candidate", "model-cand", "--incumbent", "model-inc", "--role", "implementer.first",
            "--verdict", "fail", "--wins", "1", "--losses", "4", "--ties", "0",
            "--manifest", self.manifest,
        )
        self.assertEqual(code, 0, err)
        code, _, _ = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "init", "--model", "model-cand", "--role", "implementer.first", "--step", "1", "--require-bench",
        )
        self.assertEqual(code, 1)

        # Record a passing bench verdict -> now init succeeds at Step 1
        code, out, err = run(
            "bench", "record", "--state-dir", self.state,
            "--project", "example", "--suite", "golden-v1",
            "--candidate", "model-cand", "--incumbent", "model-inc", "--role", "implementer.first",
            "--verdict", "pass", "--wins", "4", "--losses", "0", "--ties", "1",
            "--probe-pass-candidate", "5", "--probe-pass-incumbent", "4",
            "--judge-model", "judge-other", "--manifest", self.manifest,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("recorded bench seq", out)

        code, out, err = run("bench", "status", "--state-dir", self.state, "--candidate", "model-cand", "--json")
        self.assertEqual(code, 0, err)
        st = json.loads(out)
        self.assertEqual(len(st["records"]), 2)
        self.assertEqual(st["latest"][0]["verdict"], "pass")

        # Initialize candidate ramp at step 1
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "init", "--model", "model-cand", "--role", "implementer.first", "--step", "1", "--require-bench",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("initialised candidate ramp model-cand / implementer.first at step 1", out)

        # Global ramp-step.yml is untouched
        self.assertFalse((self.state / "ramp-step.yml").exists())

        # Record 2 clean tasks for candidate + 1 bad task for a different model (must not affect candidate streak!)
        for task in ("c1", "c2"):
            code, _, err = run(
                "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
                "record", "--task", task, "--first-run", "pass", "--fix-rounds", "0",
                "--model", "model-cand", "--role", "implementer.first",
            )
            self.assertEqual(code, 0, err)
        code, _, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "record", "--task", "other1", "--first-run", "fail", "--fix-rounds", "2",
            "--model", "model-other", "--role", "implementer.first",
        )
        self.assertEqual(code, 0, err)

        # Candidate is promote_eligible (2/2 clean streak)
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "status", "--model", "model-cand", "--role", "implementer.first", "--json",
        )
        self.assertEqual(code, 0, err)
        cst = json.loads(out)
        self.assertEqual(cst["step"], 1)
        self.assertEqual(cst["clean_streak"], 2)
        self.assertTrue(cst["promote_eligible"])
        self.assertEqual(cst["latest_bench"]["verdict"], "pass")

        # Promote candidate from step 1 -> step 2
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "promote", "--model", "model-cand", "--role", "implementer.first", "--approved-by", "alice",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("step (model-cand / implementer.first): 1 -> 2", out)

        # Bad streak auto-demotes candidate back from step 2 -> step 1 (RAMP_POLICY has demote.needs_human: false, streak: 2)
        for task in ("b1", "b2"):
            code, _, err = run(
                "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
                "record", "--task", task, "--first-run", "fail", "--fix-rounds", "1",
                "--model", "model-cand", "--role", "implementer.first",
            )
            self.assertEqual(code, 0, err)
        code, out, err = run(
            "scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state,
            "status", "--all", "--json",
        )
        self.assertEqual(code, 0, err)
        all_st = json.loads(out)
        self.assertEqual(len(all_st["candidates"]), 1)
        self.assertEqual(all_st["candidates"][0]["step"], 1)

    def test_model_without_role_exits_2(self):
        code, _, err = run("scorecard", "--state-dir", self.state, "status", "--model", "m1")
        self.assertEqual(code, 2)
        self.assertIn("--model and --role must be given together", err)


class GardenModelSlicing(BenchTestCase):
    def _run_rec(self, task: str, impl_model: str, *extra: str):
        code, _, err = run(
            "scorecard", "--state-dir", self.state, "record",
            "--task", task, "--config", DEFAULT,
            "--stages", "start,implement,verify",
            "--role-model", "orchestrator=model-o",
            "--role-model", f"implementer.first={impl_model}",
            *extra,
        )
        self.assertEqual(code, 0, err)

    def test_garden_filter_by_model_and_garden_models_compare(self):
        # Empty state dir creates nothing
        code, out, err = run("garden", "--state-dir", self.state, "--config", DEFAULT, "models")
        self.assertEqual(code, 0, err)
        self.assertIn("no records", out)
        self.assertFalse(self.state.exists())

        # Record 4 runs for incumbent (2 failed verify loops -> finding!) and 4 clean runs for candidate
        for i in range(4):
            extra = ("--loop", "verify=1") if i < 2 else ()
            self._run_rec(f"inc-{i}", "model-inc", *extra)
        for i in range(4):
            self._run_rec(f"cand-{i}", "model-cand")

        # garden --model model-inc triggers finding (exit 1)
        code_inc, out_inc, err = run(
            "garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT,
            "--model", "model-inc", "--role", "implementer.first", "--json",
        )
        self.assertEqual(code_inc, 1, err)
        d_inc = json.loads(out_inc)
        self.assertEqual(d_inc["filter"], {"model": "model-inc", "role": "implementer.first"})
        self.assertEqual(d_inc["records"]["run"], 4)

        # garden --model model-cand is clean (exit 0)
        code_cand, out_cand, err = run(
            "garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT,
            "--model", "model-cand", "--role", "implementer.first", "--json",
        )
        self.assertEqual(code_cand, 0, err)
        self.assertEqual(json.loads(out_cand)["records"]["run"], 4)

        # garden --role without --model exits 2
        code_bad, _, err_bad = run("garden", "--state-dir", self.state, "--config", DEFAULT, "--role", "implementer.first")
        self.assertEqual(code_bad, 2)
        self.assertIn("--role requires --model", err_bad)

        # garden models comparison with delta
        code_cmp, out_cmp, err = run(
            "garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT, "--json",
            "models", "--role", "implementer.first", "--model", "model-inc", "--model", "model-cand",
        )
        self.assertEqual(code_cmp, 1, err)  # model-inc has findings
        cmp_data = json.loads(out_cmp)
        self.assertEqual([m["model"] for m in cmp_data["models"]], ["model-inc", "model-cand"])
        self.assertEqual(cmp_data["models"][0]["fix_rounds"]["value"], 0.5)
        self.assertEqual(cmp_data["models"][1]["fix_rounds"]["value"], 0.0)
        self.assertEqual(cmp_data["delta"]["fix_rounds"], -0.5)

        # Text output renders table and delta line
        code_txt, out_txt, _ = run(
            "garden", "--state-dir", self.state, "--config", DEFAULT,
            "models", "--role", "implementer.first", "--model", "model-inc", "--model", "model-cand",
        )
        self.assertEqual(code_txt, 0)
        self.assertIn("garden models: example  role implementer.first", out_txt)
        self.assertIn("delta (model-cand - model-inc):", out_txt)


# --------------------------------------------------------------------------
# bench variant
# --------------------------------------------------------------------------

VARIANT_SCHEMA = REPO / "schema" / "bench-variant.v1.schema.json"
FIXED_CALC = "def add(a, b):\n    return a + b\n"


def _alternating_cmd(counter: Path) -> list[str]:
    """A probe that passes on even calls and fails on odd ones, counted in a file outside the checkout."""
    code = (
        "import pathlib, sys\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "n = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\n"
        "sys.exit(n % 2)\n"
    )
    return ["python3", "-c", code]


def _multi_task_manifest(path: Path, parent_sha: str, ids: list[str], flaky: dict[str, Path] | None = None) -> Path:
    data = yaml.safe_load(_write_manifest(path, parent_sha).read_text(encoding="utf-8"))
    template = data["tasks"][0]
    tasks = []
    for tid in ids:
        task = dict(template, id=tid)
        if flaky and tid in flaky:
            task["probe_cmd"] = _alternating_cmd(flaky[tid])
        tasks.append(task)
    data["tasks"] = tasks
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _ramp_cls():
    from tests.helpers import _cli_main
    _cli_main()  # puts lib/ on sys.path
    from factory.scorecard import Ramp
    return Ramp


class VariantTestCase(BenchTestCase):
    MODEL = "claude-x"
    JUDGE = "gemini-judge-v1"

    def setUp(self):
        super().setUp()
        self.vdir = self.root / "variants"
        self.inst = self.root / "inst"
        (self.inst / "docs").mkdir(parents=True)
        (self.inst / "AGENTS.md").write_text("# Rules\nKeep diffs small.\n", encoding="utf-8")
        (self.inst / "docs" / "brief.md").write_text("Work on the task below.\n", encoding="utf-8")
        self.counter = self.root / "counter"
        self.vmanifest = _multi_task_manifest(
            self.root / "suite.yml", self.parent_sha, ["t1", "t2", "t3", "t4"], flaky={"t4": self.counter},
        )
        self._n = 0

    def propose(self, vid, text=None, target="AGENTS.md", subject="skill", root=None, variants=None,
                hypothesis=None, expect=0):
        edit = self.root / f"edit-{vid}-{self._next()}.md"
        edit.write_text(text if text is not None else f"# Rules\nKeep diffs small.\nVariant {vid} line.\n",
                        encoding="utf-8")
        code, out, err = run(
            "bench", "variant", "propose", "--variants", variants or self.vdir, "--id", vid,
            "--subject", subject, "--target", target, "--root", root or self.inst, "--file", edit,
            "--hypothesis", hypothesis if hypothesis is not None else f"{vid} gives shorter diffs", "--json",
        )
        if expect is not None:
            self.assertEqual(code, expect, err)
        return code, out, err

    def _next(self) -> int:
        self._n += 1
        return self._n

    def arm(self, task, name, fixed, body=None, repeat=1, manifest=None):
        m = manifest or self.vmanifest
        n = self._next()
        work = self.root / f"w{n}-{name}"
        code, _, err = run("bench", "prepare", m, "--task", task, "--root", self.root, "--out", work)
        self.assertEqual(code, 0, err)
        if body is not None:
            (work / "src" / "calc.py").write_text(body, encoding="utf-8")
        elif fixed:
            (work / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
        probe = self.root / f"p{n}-{name}.json"
        run("bench", "probe", m, "--task", task, "--workdir", work, "--out", probe, "--repeat", str(repeat))
        return work, probe

    def package(self, task, other, *, base_fixed=False, other_fixed=True, base_body=None, other_body=None,
                variant=None, model=None, repeat=1, manifest=None):
        m = manifest or self.vmanifest
        wb, pb = self.arm(task, "baseline", base_fixed, base_body, repeat, m)
        wo, po = self.arm(task, other, other_fixed, other_body, repeat, m)
        pkg = self.root / f"pkg{self._next()}-{task}-{other}"
        args = [
            "bench", "package", m, "--task", task, "--arm", f"baseline={wb}", "--arm", f"{other}={wo}",
            "--probe-file", f"baseline={pb}", "--probe-file", f"{other}={po}",
            "--variants", self.vdir, "--model", model or self.MODEL, "--seed", "7", "--out", pkg,
        ]
        if variant:
            args += ["--variant", variant]
        code, _, err = run(*args)
        self.assertEqual(code, 0, err)
        self.workdirs = (wb, wo)
        return pkg

    def score(self, pkg, winner, judge=None, expect=0):
        key = json.loads((pkg / "blinding-key.json").read_text(encoding="utf-8"))
        label = {v: k for k, v in key["mapping"].items()}
        verdict = pkg.parent / f"{pkg.name}-verdict.json"
        verdict.write_text(json.dumps({
            "winner": "tie" if winner == "tie" else label[winner], "judge_model": judge or self.JUDGE,
        }), encoding="utf-8")
        code, out, err = run("bench", "score", "--package", pkg, "--verdict", verdict, "--json")
        self.assertEqual(code, expect, err)
        return out, err

    def scored(self, task, other, winner, **kw):
        judge = kw.pop("judge", None)
        pkg = self.package(task, other, **kw)
        self.score(pkg, winner, judge=judge)
        return pkg

    def record(self, vid, pkgs, verdict="pass", *extra, project="example"):
        args = ["bench", "variant", "record", "--state-dir", self.state, "--variants", self.vdir,
                "--variant", vid, "--project", project]
        for p in pkgs:
            args += ["--package", p]
        return run(*args, "--verdict", verdict, *extra)

    def log_bytes(self):
        path = self.state / "ramp-log.yml"
        return path.read_bytes() if path.exists() else None

    def variant_events(self):
        path = self.state / "ramp-log.yml"
        events = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else []
        return [e for e in events or [] if e["kind"] == "bench-variant"]

    def append_event(self, vid, verdict="pass", tasks=3, control_tasks=3, model=None, manifest_sha="a" * 64,
                     entries=None, suite="golden-v1"):
        """Append a hand-built bench-variant event, for compose cases that need a given history."""
        if entries is None:
            entries = json.loads((self.vdir / vid / "variant.json").read_text(encoding="utf-8"))["entries"]
        ev = {
            "kind": "bench-variant", "project": "example", "suite": suite, "subject": "skill",
            "variant": vid, "parents": [], "model": model or self.MODEL, "verdict": verdict,
            "tasks": tasks, "excluded": 0, "wins": tasks, "losses": 0, "ties": 0,
            "control_tasks": control_tasks, "control_wins": 0, "control_losses": 0, "control_ties": control_tasks,
            "probe_pass_variant": tasks, "probe_pass_baseline": 0, "judge_models": [self.JUDGE],
            "manifest_sha256": manifest_sha, "entries": entries, "package_sha256s": ["b" * 64],
        }
        Ramp = _ramp_cls()
        with Ramp(self.state) as ramp:
            return ramp.append(ev)

    def _edit_json(self, path, fn):
        data = json.loads(path.read_text(encoding="utf-8"))
        fn(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    def _packet_texts(self, pkg):
        return [(pkg / "judge-packet.json").read_text(encoding="utf-8"),
                (pkg / "judge-packet.md").read_text(encoding="utf-8")]

    def vdir_listing(self):
        return sorted(p.name for p in self.vdir.iterdir()) if self.vdir.exists() else []


class BenchVariantPropose(VariantTestCase):
    def test_propose_writes_variant_and_leaves_target_untouched(self):
        target = self.inst / "AGENTS.md"
        before = (target.read_bytes(), target.stat().st_mtime_ns)
        _, out, _ = self.propose("short-diffs", "# Rules\nKeep diffs under 40 lines.\n")
        self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)
        data = json.loads((self.vdir / "short-diffs" / "variant.json").read_text(encoding="utf-8"))
        schema = Draft202012Validator(json.loads(VARIANT_SCHEMA.read_text(encoding="utf-8")))
        self.assertEqual(list(schema.iter_errors(data)), [])
        self.assertEqual(data["subject"], "skill")
        self.assertEqual(data["parents"], [])
        self.assertEqual([e["target"] for e in data["entries"]], ["AGENTS.md"])
        stored = self.vdir / "short-diffs"
        self.assertEqual((stored / "files" / "AGENTS.md").read_text(encoding="utf-8"),
                         "# Rules\nKeep diffs under 40 lines.\n")
        self.assertEqual((stored / "baseline" / "AGENTS.md").read_bytes(), before[0])
        import hashlib
        self.assertEqual(data["entries"][0]["baseline_sha256"], hashlib.sha256(before[0]).hexdigest())
        self.assertEqual(json.loads(out)["id"], "short-diffs")
        self.assertEqual(self.vdir_listing(), ["short-diffs"])  # no temporary directory left behind

    def test_propose_exit_2_cases(self):
        target = self.inst / "AGENTS.md"
        before = (target.read_bytes(), target.stat().st_mtime_ns)
        self.propose("taken")
        big = "x" * (256 * 1024 + 1)
        outside = self.root / "outside.md"
        outside.write_text("outside\n", encoding="utf-8")
        (self.inst / "escape.md").symlink_to(outside)
        not_dir = self.root / "plain-file"
        not_dir.write_text("", encoding="utf-8")
        ident = "a variant id matches"
        cases = {
            "bad id": (dict(vid="Bad_Id"), ident),
            "reserved baseline": (dict(vid="baseline"), ident),
            "reserved control": (dict(vid="control"), ident),
            "id over 40": (dict(vid="a" * 41), ident),
            "existing id": (dict(vid="taken"), "already exists"),
            "identical file": (dict(vid="same", text="# Rules\nKeep diffs small.\n"), "identical to the baseline"),
            "missing target": (dict(vid="nofile", target="MISSING.md"), "no such file under"),
            "absolute target": (dict(vid="abs", target=str(target)), "must be a path relative"),
            "target leaves root": (dict(vid="dotdot", target="../outside.md"), "leaves the repository root"),
            "symlink escape": (dict(vid="link", target="escape.md"), "resolves outside"),
            "hypothesis over 500": (dict(vid="long", hypothesis="h" * 501), "the limit is 500"),
            "empty hypothesis": (dict(vid="empty", hypothesis="  "), "--hypothesis is empty"),
            "file over 256 KiB": (dict(vid="big", text=big), "the limit is 262144"),
            "root not a dir": (dict(vid="rootfile", root=not_dir), "--root"),
            "variants inside a work tree": (dict(vid="tracked", variants=self.repo / "variants"), "work tree"),
        }
        for name, (kw, reason) in cases.items():
            with self.subTest(name):
                code, _, err = self.propose(expect=None, **kw)
                self.assertEqual(code, 2, f"{name}: {err}")
                self.assertIn(reason, err)
                self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)
        self.assertEqual(self.vdir_listing(), ["taken"])
        self.assertFalse((self.repo / "variants").exists())

    def test_root_defaults_to_the_working_directory(self):
        edit = self.root / "edit-cwd.md"
        edit.write_text("# Rules\nFrom the cwd.\n", encoding="utf-8")
        args = ("bench", "variant", "propose", "--variants", self.vdir, "--subject", "skill",
                "--target", "AGENTS.md", "--file", edit, "--hypothesis", "h")
        code, _, err = run(*args, "--id", "cwd", cwd=self.inst)
        self.assertEqual(code, 0, err)
        # From a subdirectory the target is read relative to it, so a root-relative path needs --root.
        code, _, err = run(*args, "--id", "subdir", cwd=self.inst / "docs")
        self.assertEqual(code, 2, err)
        self.assertIn("no such file under", err)

    def test_missing_edit_file_exits_2(self):
        code, _, err = run(
            "bench", "variant", "propose", "--variants", self.vdir, "--id", "gone", "--subject", "skill",
            "--target", "AGENTS.md", "--root", self.inst, "--file", self.root / "nope.md", "--hypothesis", "h",
        )
        self.assertEqual(code, 2, err)
        self.assertIn("no such file", err)

    def test_status_lists_unprobed_and_version_9_exits_3(self):
        self.propose("alpha")
        code, out, err = run("bench", "variant", "status", "--variants", self.vdir, "--state-dir", self.state)
        self.assertEqual(code, 0, err)
        self.assertIn("alpha  skill  unprobed", out)
        self.assertFalse(self.state.exists())  # status creates no state dir
        vjson = self.vdir / "alpha" / "variant.json"
        data = json.loads(vjson.read_text(encoding="utf-8"))
        vjson.write_text(json.dumps(dict(data, version=9)), encoding="utf-8")
        code, _, err = run("bench", "variant", "status", "--variants", self.vdir, "--state-dir", self.state)
        self.assertEqual(code, 3, err)
        self.assertIn("unsupported variant version", err)
        vjson.write_text("{not json", encoding="utf-8")
        code, _, err = run("bench", "variant", "status", "--variants", self.vdir, "--state-dir", self.state)
        self.assertEqual(code, 2, err)


class BenchProbeRepeat(BenchTestCase):
    def _work(self, manifest, fixed):
        work = self.root / f"work-{manifest.stem}-{fixed}"
        run("bench", "prepare", manifest, "--task", "fix-add", "--root", self.root, "--out", work)
        if fixed:
            (work / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
        return work

    def test_alternating_probe_is_flaky_and_not_passed(self):
        manifest = _write_manifest(self.root / "alt.yml", self.parent_sha,
                                   task_overrides={"probe_cmd": _alternating_cmd(self.root / "count")})
        work = self._work(manifest, False)
        code, out, err = run("bench", "probe", manifest, "--task", "fix-add", "--workdir", work,
                             "--repeat", "3", "--json")
        self.assertEqual(code, 1, err)
        res = json.loads(out)
        self.assertEqual((res["passed"], res["flaky"], res["runs"]), (False, True, 3))
        self.assertEqual(res["returncode"], 1)  # from the first failing run
        code, out, _ = run("bench", "probe", manifest, "--task", "fix-add", "--workdir", work, "--repeat", "3")
        self.assertEqual(code, 1)
        self.assertIn("flaky (", out)

    def test_every_run_passing_and_failing(self):
        work = self._work(self.manifest, True)
        code, out, err = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work,
                             "--repeat", "3", "--json")
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertEqual((res["passed"], res["flaky"], res["runs"]), (True, False, 3))
        work_bad = self._work(self.manifest, False)
        code, out, _ = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work_bad,
                           "--repeat", "2", "--json")
        self.assertEqual(code, 1)
        res = json.loads(out)
        self.assertEqual((res["passed"], res["flaky"], res["runs"]), (False, False, 2))
        code, out, _ = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work_bad)
        self.assertEqual(code, 1)
        self.assertIn("fail (exit 1)", out)  # the default single run reads as before

    def test_default_probe_and_plain_package_keep_their_shape(self):
        work_a, work_b = self._work(self.manifest, True), self._work(self.manifest, False)
        probes = []
        for name, work in (("one", work_a), ("two", work_b)):
            out = self.root / f"probe-{name}.json"
            run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work, "--out", out)
            self.assertEqual(_git(work, "ls-files", "--others"), "")
            probes.append(out)
        res = json.loads(probes[0].read_text(encoding="utf-8"))
        self.assertEqual((res["runs"], res["flaky"], res["passed"]), (1, False, True))
        pkg = self.root / "plain-pkg"
        code, _, err = run("bench", "package", self.manifest, "--task", "fix-add", "--arm", f"one={work_a}",
                           "--arm", f"two={work_b}", "--probe-file", f"one={probes[0]}",
                           "--probe-file", f"two={probes[1]}", "--out", pkg)
        self.assertEqual(code, 0, err)
        pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
        for arm in pkt["arms"]:
            self.assertEqual(set(arm["probe"]), {"passed", "returncode", "timed_out", "duration_seconds",
                                                 "stdout", "stderr"})
        self.assertNotIn("variant", json.loads((pkg / "blinding-key.json").read_text(encoding="utf-8")))

    def test_repeat_zero_exits_2(self):
        work = self._work(self.manifest, True)
        code, _, _ = run("bench", "probe", self.manifest, "--task", "fix-add", "--workdir", work, "--repeat", "0")
        self.assertEqual(code, 2)


class BenchVariantPackage(VariantTestCase):
    def test_packet_hides_variant_id_path_and_brief(self):
        unique = "ALWAYS NARRATE EVERY STEP IN CAPITALS"
        self.propose("zq", f"Work on the task below.\n{unique}\n", target="docs/brief.md", subject="brief")
        pkg = self.package(
            "t1", "zq",
            base_body="# baseline attempt\ndef add(a, b):\n    return a - b\n",
            other_body=f"# zq tweak per {self.vdir}\ndef add(a, b):\n    return a + b\n",
        )
        texts = [(pkg / "judge-packet.json").read_text(encoding="utf-8"),
                 (pkg / "judge-packet.md").read_text(encoding="utf-8")]
        secrets = ["zq", "ZQ", str(self.vdir), str(self.vdir.resolve()), unique, "baseline",
                   *(str(w) for w in self.workdirs)]
        for text in texts:
            for secret in secrets:
                self.assertNotIn(secret, text)
        pkt = json.loads(texts[0])
        for arm in pkt["arms"]:
            self.assertEqual((arm["probe"]["runs"], arm["probe"]["flaky"]), (1, False))
        self.assertEqual(pkt["prompt"], yaml.safe_load(self.vmanifest.read_text())["tasks"][0]["prompt"])
        key = json.loads((pkg / "blinding-key.json").read_text(encoding="utf-8"))
        variant = json.loads((self.vdir / "zq" / "variant.json").read_text(encoding="utf-8"))
        self.assertEqual(key["variant"]["id"], "zq")
        self.assertEqual(key["variant"]["model"], self.MODEL)
        self.assertEqual(key["variant"]["entries"], variant["entries"])
        self.assertEqual(len(key["variant"]["baseline_sha256"]), 64)

    def test_package_carries_repeat_and_flaky(self):
        self.propose("alpha")
        pkg = self.package("t4", "alpha", repeat=3)
        pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
        self.assertEqual({(a["probe"]["runs"], a["probe"]["flaky"]) for a in pkt["arms"]}, {(3, True)})
        self.assertIn("FLAKY", (pkg / "judge-packet.md").read_text(encoding="utf-8"))

    def test_control_pair_key_holds_baseline_hashes_only(self):
        self.propose("alpha")
        pkg = self.package("t1", "control", other_fixed=False, variant="alpha")
        key = json.loads((pkg / "blinding-key.json").read_text(encoding="utf-8"))
        self.assertEqual(key["variant"]["id"], "control")
        self.assertEqual(set(key["variant"]["entries"][0]), {"target", "baseline_sha256"})

    def test_variant_mode_usage_errors_exit_2(self):
        self.propose("alpha")
        wb, pb = self.arm("t1", "baseline", False)
        wa, pa = self.arm("t1", "alpha", True)
        wx, px = self.arm("t1", "extra", True)
        old_probe = self.root / "old-probe.json"
        old_probe.write_text(json.dumps({"passed": True, "returncode": 0, "timed_out": False,
                                         "duration_seconds": 0.1, "stdout": "", "stderr": ""}), encoding="utf-8")
        base = ["bench", "package", self.vmanifest, "--task", "t1"]
        vmode = ["--variants", self.vdir, "--model", self.MODEL]
        self.propose("beta", "# Rules\nBeta.\n")
        cases = {
            ("three arms", "exactly two --arm values"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}", f"--arm=extra={wx}",
                           f"--probe-file=baseline={pb}", f"--probe-file=alpha={pa}", f"--probe-file=extra={px}",
                           *vmode],
            ("no baseline arm", "needs an arm named baseline"): [f"--arm=extra={wb}", f"--arm=alpha={wa}", f"--probe-file=extra={pb}",
                                f"--probe-file=alpha={pa}", *vmode],
            ("probe file for one arm only", "missing: baseline"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}", f"--probe-file=alpha={pa}",
                                            *vmode],
            ("probe file without flaky", "has no runs or flaky field"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}",
                                         f"--probe-file=baseline={old_probe}", f"--probe-file=alpha={pa}", *vmode],
            ("variants without model", "--variants needs --model"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}", f"--probe-file=baseline={pb}",
                                       f"--probe-file=alpha={pa}", "--variants", self.vdir],
            ("model without variants", "--model is only used with --variants"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}", "--model", self.MODEL],
            ("variant without variants", "--variant is only used with --variants"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}", "--variant", "alpha"],
            ("control without --variant", "needs --variant ID"): [f"--arm=baseline={wb}", f"--arm=control={wa}",
                                          f"--probe-file=baseline={pb}", f"--probe-file=control={pa}", *vmode],
            ("--variant names another variant", "does not match the variant arm"): [f"--arm=baseline={wb}", f"--arm=alpha={wa}",
                                                f"--probe-file=baseline={pb}", f"--probe-file=alpha={pa}",
                                                *vmode, "--variant", "beta"],
            ("unknown variant", "cannot read"): [f"--arm=baseline={wb}", f"--arm=gamma={wa}", f"--probe-file=baseline={pb}",
                                f"--probe-file=gamma={pa}", *vmode],
        }
        for (name, reason), extra in cases.items():
            with self.subTest(name):
                out = self.root / f"out-{name.replace(' ', '-')}"
                code, _, err = run(*base, *extra, "--out", out)
                self.assertEqual(code, 2, f"{name}: {err}")
                self.assertIn(reason, err)
                self.assertFalse(out.exists())
        # Stored files that changed since propose are refused too.
        (self.vdir / "alpha" / "files" / "AGENTS.md").write_text("edited by hand\n", encoding="utf-8")
        code, _, err = run(*base, f"--arm=baseline={wb}", f"--arm=alpha={wa}", f"--probe-file=baseline={pb}",
                           f"--probe-file=alpha={pa}", *vmode, "--out", self.root / "out-drift")
        self.assertEqual(code, 2, err)
        self.assertIn("stored files changed", err)

    def test_unsupported_variant_version_exits_3(self):
        self.propose("alpha")
        wb, pb = self.arm("t1", "baseline", False)
        wa, pa = self.arm("t1", "alpha", True)
        vjson = self.vdir / "alpha" / "variant.json"
        vjson.write_text(json.dumps(dict(json.loads(vjson.read_text()), version=9)), encoding="utf-8")
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", f"--arm=baseline={wb}",
                           f"--arm=alpha={wa}", f"--probe-file=baseline={pb}", f"--probe-file=alpha={pa}",
                           "--variants", self.vdir, "--model", self.MODEL, "--out", self.root / "out-v9")
        self.assertEqual(code, 3, err)


class BenchVariantScore(VariantTestCase):
    def setUp(self):
        super().setUp()
        self.propose("alpha")

    def test_same_lab_judge_exits_1_and_writes_nothing(self):
        pkg = self.package("t1", "alpha")
        _, err = self.score(pkg, "alpha", judge="claude-judge", expect=1)
        self.assertIn("[judge-same-lab]", err)
        self.assertFalse((pkg / "score.json").exists())

    def test_other_lab_warns_and_is_unchecked(self):
        pkg = self.package("t1", "alpha", model="acme-model")
        out, err = self.score(pkg, "alpha")
        self.assertIn("judge lab unchecked", err)
        res = json.loads(out)
        self.assertIs(res["judge_lab_checked"], False)
        self.assertIs(json.loads((pkg / "score.json").read_text(encoding="utf-8"))["judge_lab_checked"], False)

    def test_cross_lab_judge_is_checked(self):
        pkg = self.package("t1", "alpha")
        out, err = self.score(pkg, "alpha")
        res = json.loads(out)
        self.assertEqual((res["variant"], res["model"], res["winner"]), ("alpha", self.MODEL, "alpha"))
        self.assertIs(res["judge_lab_checked"], True)
        self.assertEqual(res["warnings"], [])
        self.assertEqual(json.loads((pkg / "score.json").read_text(encoding="utf-8")), res)


class BenchVariantRecord(VariantTestCase):
    def setUp(self):
        super().setUp()
        self.propose("alpha")

    def test_counts_four_tasks_with_controls_and_a_flaky_task(self):
        pkgs = [
            self.scored("t1", "alpha", "alpha", base_fixed=False, other_fixed=True),
            self.scored("t2", "alpha", "baseline", base_fixed=True, other_fixed=False),
            self.scored("t3", "alpha", "tie", base_fixed=True, other_fixed=True),
            self.scored("t4", "alpha", "alpha", repeat=3),
            self.scored("t1", "control", "control", other_fixed=False, variant="alpha"),
            self.scored("t2", "control", "tie", other_fixed=False, variant="alpha"),
            self.scored("t4", "control", "baseline", other_fixed=False, variant="alpha", repeat=3),
        ]
        flaky_pkt = json.loads((pkgs[3] / "judge-packet.json").read_text(encoding="utf-8"))
        self.assertTrue(all(a["probe"]["flaky"] for a in flaky_pkt["arms"]))
        code, out, err = self.record("alpha", pkgs, "pass", "--note", "first replay")
        self.assertEqual(code, 0, err)
        self.assertIn("alpha      vs baseline: 1-1-1 over 3 task(s), margin +0", out)
        self.assertIn("control    vs baseline: 1-0-1 over 2 task(s), margin +1", out)
        [ev] = self.variant_events()
        variant = json.loads((self.vdir / "alpha" / "variant.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {k: ev[k] for k in ("variant", "verdict", "tasks", "wins", "losses", "ties", "excluded", "control_tasks",
                                "control_wins", "control_losses", "control_ties", "probe_pass_variant",
                                "probe_pass_baseline", "judge_models", "model", "subject", "note")},
            {"variant": "alpha", "verdict": "pass", "tasks": 3, "wins": 1, "losses": 1, "ties": 1, "excluded": 1,
             "control_tasks": 2, "control_wins": 1, "control_losses": 0, "control_ties": 1,
             "probe_pass_variant": 2, "probe_pass_baseline": 2, "judge_models": [self.JUDGE],
             "model": self.MODEL, "subject": "skill", "note": "first replay"},
        )
        self.assertEqual(ev["entries"], variant["entries"])
        self.assertEqual(len(ev["package_sha256s"]), 7)
        code, out, _ = run("bench", "variant", "status", "--state-dir", self.state, "--variants", self.vdir, "--json")
        self.assertEqual(code, 0)
        [row] = json.loads(out)["variants"]
        self.assertEqual((row["variant"], row["verdict"], row["tasks"], row["excluded"]), ("alpha", "pass", 3, 1))
        self.assertNotIn("stale", row)
        code, out, _ = run("bench", "variant", "status", "--state-dir", self.state)
        self.assertIn("alpha  skill  pass", out)

    def test_refusals_write_nothing(self):
        self.propose("beta")
        pair = self.scored("t1", "alpha", "alpha")
        ctrl = self.scored("t1", "control", "tie", other_fixed=False, variant="alpha")
        unscored = self.package("t2", "alpha")
        beta_pair = self.scored("t2", "beta", "beta")
        other_model = self.scored("t2", "alpha", "alpha", model="gpt-other", judge="gemini-judge-v1")
        flaky_pair = self.scored("t4", "alpha", "alpha", repeat=3)
        tampered = self.package("t3", "alpha")
        key_path = tampered / "blinding-key.json"
        key = json.loads(key_path.read_text(encoding="utf-8"))
        key["variant"]["entries"][0]["sha256"] = "0" * 64
        key_path.write_text(json.dumps(key), encoding="utf-8")
        self.score(tampered, "alpha")  # scored after the edit, so score.json matches the key it read
        self.propose("acme")
        acme_pair = self.package("t1", "acme", model="acme-model")
        self.score(acme_pair, "acme")
        acme_ctrl = self.package("t1", "control", other_fixed=False, variant="acme", model="acme-model")
        self.score(acme_ctrl, "tie")
        cases = {
            "no score": ("alpha", [pair, ctrl, unscored], "fail", "[no-score]"),
            "key names another variant": ("alpha", [pair, ctrl, beta_pair], "pass", "[variant-mixed]"),
            "model differs": ("alpha", [pair, ctrl, other_model], "fail", "[variant-mixed]"),
            "duplicate task": ("alpha", [pair, ctrl, pair], "fail", "[duplicate-task]"),
            "key entries differ": ("alpha", [pair, ctrl, tampered], "pass", "[variant-changed]"),
            "control package alone": ("alpha", [ctrl], "pass", "[no-comparison]"),
            "variant pair alone": ("alpha", [pair], "pass", "[no-control]"),
            "only variant pair is flaky": ("alpha", [flaky_pair, ctrl], "pass", "after excluding 1 flaky task"),
            "unchecked judge": ("acme", [acme_pair, acme_ctrl], "pass", "[judge-unchecked]"),
        }
        for name, (vid, pkgs, verdict, finding) in cases.items():
            with self.subTest(name):
                code, out, err = self.record(vid, pkgs, verdict)
                self.assertEqual(code, 1, f"{name}: {err}")
                self.assertIn(finding, err)
                self.assertIn("nothing written", out)
                self.assertIsNone(self.log_bytes())
        code, _, err = self.record("alpha", [pair, ctrl], "pass", project="other")
        self.assertEqual(code, 1)
        self.assertIn("[variant-mixed]", err)
        (self.vdir / "alpha" / "baseline" / "AGENTS.md").write_text("drifted\n", encoding="utf-8")
        code, _, err = self.record("alpha", [pair, ctrl], "pass")
        self.assertEqual(code, 1)
        self.assertIn("[variant-changed] variant alpha", err)
        self.assertIsNone(self.log_bytes())
        # fail and inconclusive are recorded on the same evidence pass refuses.
        code, _, err = self.record("acme", [acme_pair, acme_ctrl], "inconclusive")
        self.assertEqual(code, 0, err)
        self.assertEqual([e["verdict"] for e in self.variant_events()], ["inconclusive"])

    def test_unreadable_packages_exit_2_and_version_exits_3(self):
        pair = self.scored("t1", "alpha", "alpha")
        w1, _ = self.arm("t1", "one", False)
        w2, _ = self.arm("t1", "two", True)
        plain = self.root / "plain-pkg"
        run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"one={w1}", "--arm", f"two={w2}",
            "--out", plain)
        code, _, err = self.record("alpha", [plain], "fail")
        self.assertEqual(code, 2, err)
        self.assertIn("not a variant package", err)
        code, _, err = self.record("alpha", [self.root / "missing"], "fail")
        self.assertEqual(code, 2, err)
        bad_score = self.scored("t2", "alpha", "alpha")
        (bad_score / "score.json").write_text(json.dumps({"package_sha256": "c" * 64, "winner": "alpha"}),
                                              encoding="utf-8")
        code, _, err = self.record("alpha", [bad_score], "fail")
        self.assertEqual(code, 2, err)
        self.assertIn("does not belong", err)
        key_path = pair / "blinding-key.json"
        key = json.loads(key_path.read_text(encoding="utf-8"))
        key_path.write_text(json.dumps(dict(key, version=9)), encoding="utf-8")
        code, _, err = self.record("alpha", [pair], "fail")
        self.assertEqual(code, 3, err)
        key_path.write_text(json.dumps(key), encoding="utf-8")
        vjson = self.vdir / "alpha" / "variant.json"
        vjson.write_text(json.dumps(dict(json.loads(vjson.read_text()), version=9)), encoding="utf-8")
        code, _, err = self.record("alpha", [pair], "fail")
        self.assertEqual(code, 3, err)
        self.assertIsNone(self.log_bytes())


class BenchVariantCompose(VariantTestCase):
    def setUp(self):
        super().setUp()
        self.propose("alpha", target="AGENTS.md")
        self.propose("beta", "Work on the task below, then stop.\n", target="docs/brief.md", subject="brief")
        self.propose("gamma", "# Rules\nPrefer one file.\n", target="AGENTS.md")

    def compose(self, vid, *parents, extra=(), model=None):
        args = ["bench", "variant", "compose", "--variants", self.vdir, "--id", vid, "--state-dir", self.state,
                "--project", "example", "--suite", "golden-v1", "--model", model or self.MODEL]
        for p in parents:
            args += ["--parent", p]
        return run(*args, *extra)

    def test_end_to_end_replay_then_compose_is_unprobed(self):
        for vid in ("alpha", "beta"):
            pkgs = [self.scored("t1", vid, vid), self.scored("t1", "control", "tie", other_fixed=False, variant=vid)]
            code, _, err = self.record(vid, pkgs, "pass")
            self.assertEqual(code, 0, err)
        code, out, err = self.compose("alpha-beta", "alpha", "beta", extra=("--json",))
        self.assertEqual(code, 0, err)
        res = json.loads(out)
        self.assertEqual(res["verdict"], "unprobed")
        data = json.loads((self.vdir / "alpha-beta" / "variant.json").read_text(encoding="utf-8"))
        self.assertEqual(data["parents"], ["alpha", "beta"])
        self.assertEqual(data["subject"], "mixed")
        self.assertEqual([e["target"] for e in data["entries"]], ["AGENTS.md", "docs/brief.md"])
        self.assertIn("alpha, beta together", data["hypothesis"])
        self.assertEqual((self.vdir / "alpha-beta" / "files" / "docs" / "brief.md").read_text(encoding="utf-8"),
                         "Work on the task below, then stop.\n")
        code, out, _ = run("bench", "variant", "status", "--state-dir", self.state, "--variants", self.vdir,
                           "--variant", "alpha-beta", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["variants"][0]["verdict"], "unprobed")

    def test_unproven_parents_exit_1(self):
        self.append_event("alpha")
        cases = {}
        code, _, err = self.compose("ab", "alpha", "beta")
        cases["no event"] = (code, err, "beta for example/golden-v1")
        self.append_event("beta", tasks=0)
        code, _, err = self.compose("ab", "alpha", "beta")
        cases["pass with tasks 0"] = (code, err, "counted 0 variant")
        self.append_event("beta")
        self.append_event("beta", verdict="fail")
        code, _, err = self.compose("ab", "alpha", "beta")
        cases["a later fail beats an earlier pass"] = (code, err, "is 'fail', not pass")
        code, _, err = self.compose("ab", "alpha", "beta", model="claude-y")
        cases["pass on another model"] = (code, err, "has no bench-variant event")
        for name, (code, err, text) in cases.items():
            with self.subTest(name):
                self.assertEqual(code, 1, err)
                self.assertIn("[compose-unproven]", err)
                self.assertIn(text, err)
        self.assertEqual(self.vdir_listing(), ["alpha", "beta", "gamma"])

    def test_overlap_and_mixed_exit_1(self):
        self.append_event("alpha")
        self.append_event("gamma")
        code, _, err = self.compose("ag", "alpha", "gamma")
        self.assertEqual(code, 1, err)
        self.assertIn("[compose-overlap] alpha and gamma both change AGENTS.md", err)
        self.append_event("beta", manifest_sha="d" * 64)
        code, _, err = self.compose("ab", "alpha", "beta")
        self.assertEqual(code, 1, err)
        self.assertIn("[compose-mixed]", err)
        self.assertEqual(self.vdir_listing(), ["alpha", "beta", "gamma"])

    def test_usage_errors_exit_2_and_version_exits_3(self):
        many = [f"p{i}" for i in range(17)]
        for i, vid in enumerate(many):
            self.propose(vid, f"Work on the task below. {i}\n", target="docs/brief.md", subject="brief")
        cases = {
            "one parent": (self.compose("solo", "alpha"), "at least two --parent"),
            "17 parents": (self.compose("many", *many), "at most 16 --parent values, got 17"),
            "duplicate parent": (self.compose("dup", "alpha", "alpha"), "--parent given twice"),
            "id is a parent": (self.compose("delta", "delta", "alpha"), "is also a --parent"),
            "existing id": (self.compose("gamma", "alpha", "beta"), "already exists"),
            "hypothesis over 500": (self.compose("long", "alpha", "beta", extra=("--hypothesis", "h" * 501)),
                                    "the limit is 500"),
            "reserved id": (self.compose("control", "alpha", "beta"), "a variant id matches"),
            "missing parent": (self.compose("ghost", "alpha", "nope"), "cannot read"),
        }
        for name, ((code, _, err), reason) in cases.items():
            with self.subTest(name):
                self.assertEqual(code, 2, f"{name}: {err}")
                self.assertIn(reason, err)
        code, _, err = run("bench", "variant", "compose", "--variants", self.repo / "variants", "--id", "ab",
                           "--parent", "alpha", "--parent", "beta", "--state-dir", self.state,
                           "--project", "example", "--suite", "golden-v1", "--model", self.MODEL)
        self.assertEqual(code, 2, err)
        self.assertIn("work tree", err)
        vjson = self.vdir / "beta" / "variant.json"
        vjson.write_text(json.dumps(dict(json.loads(vjson.read_text()), version=9)), encoding="utf-8")
        code, _, err = self.compose("ab", "alpha", "beta")
        self.assertEqual(code, 3, err)
        self.assertEqual(self.vdir_listing(), sorted(["alpha", "beta", "gamma", *many]))
        self.assertFalse(self.state.exists())  # compose never creates the state dir


class BenchVariantReviewFixes(VariantTestCase):
    """One case per reproduced review finding against the first variant implementation."""

    def test_record_rechecks_labs_and_binds_score_to_its_key(self):
        self.propose("alpha")
        pkgs = [self.scored("t1", "alpha", "alpha"),
                self.scored("t1", "control", "tie", other_fixed=False, variant="alpha")]
        same_lab = "gemini-model"  # the lab of JUDGE, so a fresh `bench score` would refuse it
        for pkg in pkgs:
            self._edit_json(pkg / "blinding-key.json", lambda k: k["variant"].update(model=same_lab))
            self._edit_json(pkg / "score.json", lambda s: s.update(model=same_lab, judge_lab_checked=True))
        code, _, err = self.record("alpha", pkgs, "pass")
        self.assertEqual(code, 2, err)
        self.assertIn("score.json does not belong", err)
        # Re-hashing the edited key into score.json passes the binding; the lab recheck still refuses.
        import hashlib
        for pkg in pkgs:
            digest = hashlib.sha256((pkg / "blinding-key.json").read_bytes()).hexdigest()
            self._edit_json(pkg / "score.json", lambda s: s.update(blinding_key_sha256=digest))
        for verdict in ("pass", "fail"):
            code, _, err = self.record("alpha", pkgs, verdict)
            self.assertEqual(code, 1, err)
            self.assertIn("[judge-same-lab]", err)
        self.assertIsNone(self.log_bytes())

    def test_record_checks_control_entries_against_the_variant(self):
        self.propose("alpha")
        pair = self.scored("t1", "alpha", "alpha")
        ctrl = self.package("t1", "control", other_fixed=False, variant="alpha")
        self._edit_json(ctrl / "blinding-key.json",
                        lambda k: k["variant"]["entries"][0].update(baseline_sha256="0" * 64))
        self.score(ctrl, "tie")
        code, _, err = self.record("alpha", [pair, ctrl], "pass")
        self.assertEqual(code, 1, err)
        self.assertIn("[variant-changed]", err)
        self.assertIsNone(self.log_bytes())

    def test_package_refuses_a_probe_file_of_another_task_or_project(self):
        self.propose("alpha")
        wb, pb = self.arm("t1", "baseline", False)
        wa, pa = self.arm("t1", "alpha", True)
        args = ["bench", "package", self.vmanifest, "--arm", f"baseline={wb}", "--arm", f"alpha={wa}",
                "--probe-file", f"baseline={pb}", "--probe-file", f"alpha={pa}", "--variants", self.vdir,
                "--model", self.MODEL]
        code, _, err = run(*args, "--task", "t4", "--out", self.root / "out-t4")
        self.assertEqual(code, 2, err)
        self.assertIn("written for task 't1'", err)
        self.assertFalse((self.root / "out-t4").exists())
        self._edit_json(pb, lambda p: p.update(project="other"))
        code, _, err = run(*args, "--task", "t1", "--out", self.root / "out-project")
        self.assertEqual(code, 2, err)
        self.assertIn("written for project 'other'", err)

    def test_packet_masks_echoed_instruction_paths_and_lines(self):
        unique = "ALWAYS NARRATE EVERY STEP IN CAPITALS"
        self.propose("zq", f"Work on the task below.\n{unique}\n", target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False,
                          body=f"# read {self.vdir}/zq/baseline/docs/brief.md\ndef add(a, b):\n    return a - b\n")
        wo, po = self.arm("t1", "zq", True,
                          body=f"# read {self.vdir.resolve()}/zq/files/docs/brief.md\n# {unique}\n"
                               "def add(a, b):\n    return a + b\n")
        self._edit_json(po, lambda p: p.update(stdout=f"brief says: {unique}\nsee zq/files/docs/brief.md\n"))
        pkg = self.root / "pkg-echo"
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"zq={wo}", "--probe-file", f"baseline={pb}", "--probe-file", f"zq={po}",
                           "--variants", self.vdir, "--model", self.MODEL, "--seed", "7", "--out", pkg)
        self.assertEqual(code, 0, err)
        for text in self._packet_texts(pkg):
            for leak in (unique, "/files/", "files/docs", "baseline/docs", str(self.vdir)):
                self.assertNotIn(leak, text)
        pkt = json.loads(self._packet_texts(pkg)[0])
        self.assertEqual(sorted(a["diff"].count("<instructions>") for a in pkt["arms"]), [1, 1])

    def test_packet_masks_one_sentence_quoted_from_a_longer_instruction_line(self):
        self.propose("zq", "Work on the task below.\n- Narrate every step aloud. Write all headings in capitals.\n",
                     target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True, body="# Write all headings in capitals\n# narrate: Narrate every step aloud.\n"
                                                 "def add(a, b):\n    return a + b\n")
        pkg = self.root / "pkg-sentence"
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"zq={wo}", "--probe-file", f"baseline={pb}", "--probe-file", f"zq={po}",
                           "--variants", self.vdir, "--model", self.MODEL, "--seed", "7", "--out", pkg)
        self.assertEqual(code, 0, err)
        for text in self._packet_texts(pkg):
            self.assertNotIn("headings in capitals", text)
            self.assertNotIn("every step aloud", text)
            self.assertIn("def add(a, b)", text)

    def test_redaction_leaves_unrelated_code_and_paths_intact(self):
        self.propose("ad")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "ad", True,
                          body="# ad tweak\ndef add(a, b):\n    # address v1.0 in calc.py\n    return a + b\n")
        pkg = self.root / "pkg-context"
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", "baseline=.",
                           "--arm", f"ad={wo}", "--probe-file", f"baseline={pb}", "--probe-file", f"ad={po}",
                           "--variants", self.vdir, "--model", self.MODEL, "--seed", "7", "--out", pkg, cwd=wb)
        self.assertEqual(code, 0, err)
        for text in self._packet_texts(pkg):
            for kept in ("def add(a, b)", "address v1.0 in calc.py", "src/calc.py"):
                self.assertIn(kept, text)
            self.assertIsNone(re.search(r"(?<![\w-])ad(?![\w-])", text))
        # An id that is a word of the task prompt cannot be hidden, so package refuses it.
        self.propose("a")
        wa, pa = self.arm("t1", "a", True)
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"a={wa}", "--probe-file", f"baseline={pb}", "--probe-file", f"a={pa}",
                           "--variants", self.vdir, "--model", self.MODEL, "--out", self.root / "pkg-a")
        self.assertEqual(code, 2, err)
        self.assertIn("appears as a word in the task prompt or rubric", err)
        self.assertFalse((self.root / "pkg-a").exists())

    def test_variants_dir_through_a_symlink_and_dotdot_is_checked_where_it_lands(self):
        (self.root / "lnk").symlink_to(self.repo / "src")
        sneaky = f"{self.root / 'lnk'}/../variants"  # lexically outside the repo, physically inside it
        code, _, err = self.propose("alpha", variants=sneaky, expect=2)
        self.assertIn("work tree", err)
        code, _, err = run("bench", "variant", "compose", "--variants", sneaky, "--id", "ab", "--parent", "alpha",
                           "--parent", "beta", "--state-dir", self.state, "--project", "example",
                           "--suite", "golden-v1", "--model", self.MODEL)
        self.assertEqual(code, 2, err)
        self.assertIn("work tree", err)
        self.assertFalse((self.repo / "variants").exists())

    def test_a_variant_named_tie_that_wins_counts_as_a_win(self):
        self.propose("tie")
        pair = self.package("t1", "tie")
        key = json.loads((pair / "blinding-key.json").read_text(encoding="utf-8"))
        label = {v: k for k, v in key["mapping"].items()}["tie"]
        verdict = self.root / "tie-verdict.json"
        verdict.write_text(json.dumps({"winner": label, "judge_model": self.JUDGE}), encoding="utf-8")
        code, _, err = run("bench", "score", "--package", pair, "--verdict", verdict)
        self.assertEqual(code, 0, err)
        ctrl = self.scored("t1", "control", "tie", other_fixed=False, variant="tie")
        code, _, err = self.record("tie", [pair, ctrl], "pass")
        self.assertEqual(code, 0, err)
        [ev] = self.variant_events()
        self.assertEqual((ev["wins"], ev["losses"], ev["ties"]), (1, 0, 0))
        self.assertEqual((ev["control_wins"], ev["control_losses"], ev["control_ties"]), (0, 0, 1))

    def test_default_hypothesis_stays_within_the_limit_for_16_long_parents(self):
        parents = [f"v{'x' * 36}{i:03d}" for i in range(16)]
        for i, vid in enumerate(parents):
            (self.inst / f"f{i}.md").write_text(f"base {i}\n", encoding="utf-8")
            self.propose(vid, target=f"f{i}.md")
            self.append_event(vid)
        args = ["bench", "variant", "compose", "--variants", self.vdir, "--id", "all", "--state-dir", self.state,
                "--project", "example", "--suite", "golden-v1", "--model", self.MODEL]
        for p in parents:
            args += ["--parent", p]
        code, _, err = run(*args)
        self.assertEqual(code, 0, err)
        data = json.loads((self.vdir / "all" / "variant.json").read_text(encoding="utf-8"))
        self.assertLessEqual(len(data["hypothesis"]), 500)
        self.assertIn("16 parents", data["hypothesis"])

    def test_status_marks_a_pass_stale_when_stored_bytes_change(self):
        self.propose("alpha")
        pkgs = [self.scored("t1", "alpha", "alpha"),
                self.scored("t1", "control", "tie", other_fixed=False, variant="alpha")]
        code, _, err = self.record("alpha", pkgs, "pass")
        self.assertEqual(code, 0, err)
        (self.vdir / "alpha" / "files" / "AGENTS.md").write_text("edited by hand\n", encoding="utf-8")
        code, out, _ = run("bench", "variant", "status", "--state-dir", self.state, "--variants", self.vdir, "--json")
        self.assertEqual(code, 0)
        [row] = json.loads(out)["variants"]
        self.assertIs(row.get("stale"), True)
        code, out, _ = run("bench", "variant", "status", "--state-dir", self.state, "--variants", self.vdir)
        self.assertIn("(stale: files changed since)", out)
        (self.vdir / "alpha" / "files" / "AGENTS.md").unlink()  # a deleted stored file is drift too
        code, out, err = run("bench", "variant", "status", "--state-dir", self.state, "--variants", self.vdir, "--json")
        self.assertEqual(code, 0, err)
        [row] = json.loads(out)["variants"]
        self.assertIs(row.get("stale"), True)


class BenchVariantPacketEvidence(VariantTestCase):
    """Short instruction lines, a path that ends a sentence, and the stored lab check."""

    def _package(self, name, wb, pb, wo, po):
        pkg = self.root / name
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"zq={wo}", "--probe-file", f"baseline={pb}", "--probe-file", f"zq={po}",
                           "--variants", self.vdir, "--model", self.MODEL, "--seed", "7", "--out", pkg)
        self.assertEqual(code, 0, err)
        return pkg

    def _echo_arm(self, pkg):
        pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
        [arm] = [a for a in pkt["arms"] if a["changed_files"]]
        return arm

    def _mask(self, wb, wo):
        """The function `package` masks every text of these two arms with."""
        from tests.helpers import _cli_main
        _cli_main()  # puts lib/ on sys.path
        from factory.bench import _variant_masker, load_variant
        return _variant_masker(self.vdir, "zq", load_variant(self.vdir, "zq"), {"baseline": wb, "zq": wo},
                               ["baseline", "zq", "zq"])

    @staticmethod
    def _split_rows(rows, private):
        """(the rows that hold no private text, the rows that hold some): `private` is each private
        line of the variant, and each of two or more words also without its closing punctuation."""
        held = [row for row in rows if any(text in row for text in private)]
        return [row for row in rows if row not in held], held

    def _assert_rows_refuse(self, wb, pb, wo, po, rows, each=True):
        """Rows that hold the text of a private line inside a name, a path, a flag or other code. The
        masker leaves each as written, as it did when such a row reached the judge; `package` now
        writes no packet that shows one, whether the arm prints them all or (`each`) any one."""
        mask = self._mask(wb, wo)
        self.assertEqual(mask("\n".join(rows) + "\n").splitlines(), rows)
        in_file = [row for row in rows if not row.startswith(("+", "-"))]  # a diff adds its own marker
        self.assertEqual(mask("".join(f"+{row}\n" for row in in_file)).splitlines(), [f"+{row}" for row in in_file])
        before = po.read_text(encoding="utf-8")
        for echo in [rows] + ([[row] for row in rows] if each else []):
            self._edit_json(po, lambda p: p.update(stdout="\n".join(echo) + "\n", stderr=""))
            code, err, pkg = self._package_code(f"pkg-refused-{self._next()}", self.vmanifest, wb, pb, wo, po)
            self.assertEqual((code, err.count("[instruction-visible]"), pkg.exists()), (1, 1, False), (echo[:3], err))
        po.write_text(before, encoding="utf-8")

    def test_packet_masks_short_and_long_variant_only_instructions(self):
        self.propose("zq", "Work on the task below.\nNo UI.\n- Stop. Write all headings in capitals.\n",
                     target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True, body="# No UI.\n# heed 'No UI' here\n" + FIXED_CALC)
        echo = ("brief says: No UI.\nNo UI.\n(Stop.) then go\nNo UI-first plan\nrepr 'No UI.\\n'\n"
                "Write all headings in capitals.\n")
        self._edit_json(po, lambda p: p.update(stdout=echo, stderr="No UI.\n"))
        pkg = self._package("pkg-short", wb, pb, wo, po)
        for text in self._packet_texts(pkg):
            for leak in ("No UI", "Stop.", "headings in capitals"):
                self.assertNotIn(leak, text)
            for kept in ("<instruction-line>", "def add(a, b)", "return a + b"):
                self.assertIn(kept, text)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stdout"], "brief says: <instruction-line>\n<instruction-line>\n"
                                                 "(<instruction-line>) then go\n<instruction-line>-first plan\n"
                                                 "repr '<instruction-line>\\n'\n"
                                                 "<instruction-line>\n")
        self.assertEqual(arm["probe"]["stderr"], "<instruction-line>\n")
        self.assertIn("+# <instruction-line>\n+# heed '<instruction-line>' here\n", arm["diff"])

    def test_short_instruction_masking_leaves_code_and_paths_intact(self):
        self.propose("zq", "Work on the task below.\nNo UI.\nStop.\npass\na + b\nok\n",
                     target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        mask = self._mask(wb, wo)
        echo = ("bypass passes\nreturn a + b\nsrc/calc.py\na + b\n'a + b'\n"
                "brief says: pass\npass-through --pass pass.py x.pass\nok then\nok\nStop now\n")
        # A code line or a one- or two-character word is masked as a whole line or quoted string only;
        # a longer bare word also as a whole token. `Stop` without its period is not the line as written.
        self.assertEqual(mask(echo), "bypass passes\nreturn a + b\nsrc/calc.py\n<instruction-line>\n"
                                     "'<instruction-line>'\nbrief says: <instruction-line>\n"
                                     "pass-through --pass pass.py x.pass\nok then\n"
                                     "<instruction-line>\nStop now\n")
        self.assertEqual(mask("+    x = compass\n+    pass\n"), "+    x = compass\n+    <instruction-line>\n")
        for kept in ("No UI.md\n", "+# see No UI.md and docs/No UI/readme\n", "+# nonStop.x Stopper Stop.py\n",
                     "+    return a + b\n"):
            self.assertEqual(mask(kept), kept)
        # The masker leaves these as written, and each still holds a private line. The packet shows two of
        # the lines whatever the arms print: its own `passed` key spells `pass`, and the rubric and the
        # fixed code hold `a + b`. So no packet of this variant is written, with or without the echo.
        for stdout in ("", echo):
            self._edit_json(po, lambda p: p.update(stdout=stdout))
            code, err, pkg = self._package_code(f"pkg-short-context-{len(stdout)}", self.vmanifest, wb, pb, wo, po)
            self.assertEqual((code, pkg.exists()), (1, False), err)
            self.assertIn("[instruction-visible]", err)
            for where in ("docs/brief.md line 4 (files): ", "docs/brief.md line 5 (files): rubric description, arm zq diff"):
                self.assertIn(where, err)
            for text in ("pass", "a + b", "No UI", "Stop"):
                self.assertNotIn(text, err)

    def test_packet_masks_a_path_that_sentence_punctuation_follows(self):
        self.propose("zq")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        vreal, wreal = self.vdir.resolve(), wo.resolve()
        masked = [f"Stored in {vreal}.", f"Also in {self.vdir}.", f'kept "{vreal}." here', f"(under {vreal}.)",
                  f"Read {vreal}. Next step", f"Ran in {wreal}.", f"cwd {wreal}. Done", f"file {vreal}/zq/variant.json.",
                  f"repr 'Stored in {vreal}.\\n'"]
        kept = [f"{vreal}.bak", f"{vreal}-old", f"{vreal}.d/x", f"{wreal}.orig", f"{wreal}-2/x"]
        (wo / "src" / "calc.py").write_text("".join(f"# {s}\n" for s in masked + kept) + FIXED_CALC,
                                            encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout="\n".join(masked + kept) + "\n", stderr=masked[0] + "\n"))
        pkg = self._package("pkg-sentence-path", wb, pb, wo, po)
        for text in self._packet_texts(pkg):
            rest = text
            for sibling in kept:
                self.assertIn(sibling, text)
                rest = rest.replace(sibling, "")
            for leak in (str(vreal), str(self.vdir), str(wreal), str(wo)):
                self.assertNotIn(leak, rest)
            for shown in ("Stored in <variants>.", "(under <variants>.)", "Read <variants>. Next step",
                          "Ran in <workdir>.", "cwd <workdir>. Done", "file <variants>/<arm>/variant.json."):
                self.assertIn(shown, text)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stderr"], "Stored in <variants>.\n")
        self.assertIn('kept "<variants>." here', arm["probe"]["stdout"])
        self.assertIn("repr 'Stored in <variants>.\\n'", arm["probe"]["stdout"])

    BRIEF = "Work on the task below.\nNo UI.\nALWAYS NARRATE EVERY STEP.\nterse\nok\nNo C++.\nNo I/O.\n"
    BRIEF_PRIVATE = ("No UI", "ALWAYS NARRATE EVERY STEP", "terse", "ok", "No C++", "No I/O")
    # What may stand directly before and after a masked value: nothing, a flag, a URL scheme, quotes,
    # emphasis markers, brackets, an escaped newline or tab as a repr prints it, and a colour code
    # as the terminal gets it or as a log escapes it.
    WRAPS = [("", ""), ("-", ""), ("-I", ""), ("--dir=", ""), ("file://", ""), ("file:", ""), ('"', '"'),
             ("'", "'"), ("`", "`"), ("*", "*"), ("**", "**"), ("_", "_"), ("__", "__"), ("~~", "~~"),
             ("(", ")"), ("[", "]"), ("x\\n", ""), ("x\\t", "\\n"), ("x\\\\n", "\\\\n"), ("x\\r\\n", ""),
             ("\x1b[32m", "\x1b[0m"), ("\\x1b[1;32m", "\\x1b[0m"), ("\\u001b[0m", ""), ("\\033[0;1m", ""),
             ("@", ""), ("=", ""), ("+", ""), (":", ""), ('\\"', '\\"')]

    def _brief_arms(self):
        self.propose("zq", self.BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        return wb, pb, wo, po

    def _boundary_rows(self, wb, wo):
        """(line, the text that must be gone, the token that replaces it) for every wrap of every
        masked value, once as a whole line and once inside a sentence."""
        vreal = self.vdir.resolve()
        dirs = [(str(d), tok) for d, tok in ((vreal, "<variants>"), (self.vdir, "<variants>"),
                                             (wo.resolve(), "<workdir>"), (wo, "<workdir>"),
                                             (wb.resolve(), "<workdir>"), (wb, "<workdir>"))]
        values = [(d, d, tok, "path") for d, tok in dirs]
        values += [(f"{d}/notes.txt", d, tok, "path") for d, tok in dirs]
        values += [(p, p, "<instructions>", "path") for p in (
            f"{vreal}/zq/files/docs/brief.md", f"{self.vdir}/zq/baseline/docs/brief.md",
            "zq/files/docs/brief.md", "zq/baseline/docs/brief.md", "zq/files")]
        values += [("ALWAYS NARRATE EVERY STEP.", "NARRATE", "<instruction-line>", "line"),
                   ("No UI.", "No UI", "<instruction-line>", "prose"),
                   ("No C++.", "No C++", "<instruction-line>", "prose"),
                   ("No I/O.", "No I/O", "<instruction-line>", "prose"),
                   ("terse", "terse", "<instruction-line>", "word"),
                   ("zq", "zq", "<arm>", "name")]
        rows = []
        for text, gone, token, kind in values:
            for before, after in self.WRAPS:
                if before == "file://" and kind in ("prose", "word"):
                    continue  # a URL of prose is not a case; `/` joins a short fragment to a path
                if before == "-I" and kind == "word":
                    continue  # a bare word glued to a flag letter is another word
                rows.append((f"{before}{text}{after}", gone, token))
                if not (before == "-" and kind == "word"):  # `--pass`-style flags stay, see below
                    rows.append((f"say {before}{text}{after} now", gone, token))
        return rows

    def test_packet_masks_the_reported_prefixed_paths_and_escaped_newline(self):
        wb, pb, wo, po = self._brief_arms()
        vreal = self.vdir.resolve()
        echo = f"-{vreal}/notes.txt\nfile://{vreal}/notes.txt\n-I{vreal}/notes.txt\nx\\nNo UI.\n"
        self._edit_json(po, lambda p: p.update(stdout=echo))
        pkg = self._package("pkg-reported", wb, pb, wo, po)
        for text in self._packet_texts(pkg):
            for leak in (str(vreal), str(self.vdir), "No UI"):
                self.assertNotIn(leak, text)
        self.assertEqual(self._echo_arm(pkg)["probe"]["stdout"],
                         "-<variants>/notes.txt\nfile://<variants>/notes.txt\n-I<variants>/notes.txt\n"
                         "x\\n<instruction-line>\n")

    def test_packet_masks_every_value_behind_prefixes_escapes_and_emphasis(self):
        wb, pb, wo, po = self._brief_arms()
        rows = self._boundary_rows(wb, wo)
        lines = [row[0] for row in rows]
        (wo / "src" / "calc.py").write_text("".join(f"# {ln}\n" for ln in lines) + FIXED_CALC, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout="\n".join(lines) + "\n", stderr="\n".join(lines) + "\n"))
        pkg = self._package("pkg-boundaries", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        diff_lines = [ln[3:] for ln in arm["diff"].splitlines() if ln.startswith("+# ")]
        for field, shown in (("stdout", arm["probe"]["stdout"].splitlines()),
                             ("stderr", arm["probe"]["stderr"].splitlines()), ("diff", diff_lines)):
            self.assertEqual(len(shown), len(rows), field)
            leaks = [(field, line) for (line, gone, token), got in zip(rows, shown)
                     if gone in got or token not in got]
            self.assertEqual(leaks, [], f"{len(leaks)} of {len(rows)} {field} lines leaked")
        secrets = [str(self.vdir.resolve()), str(self.vdir), str(wo.resolve()), str(wo), str(wb.resolve()), str(wb),
                   "zq", "/files", "No UI", "NARRATE", "terse", "No C++", "No I/O"]
        for text in self._packet_texts(pkg):
            for leak in secrets:
                self.assertNotIn(leak, text)

    def test_packet_masks_an_output_that_is_exactly_one_masked_value(self):
        wb, pb, wo, po = self._brief_arms()
        vreal = self.vdir.resolve()
        cases = [(str(vreal), "<variants>"), (str(wo.resolve()), "<workdir>"),
                 (f"{vreal}/zq/files/docs/brief.md", "<instructions>"), ("zq/files/docs/brief.md", "<instructions>"),
                 ("No UI.", "<instruction-line>"), ("ALWAYS NARRATE EVERY STEP.", "<instruction-line>"),
                 ("terse", "<instruction-line>"), ("ok", "<instruction-line>"), ("zq", "<arm>")]
        for n, (echo, token) in enumerate(cases):
            self._edit_json(po, lambda p: p.update(stdout=echo, stderr=echo))  # no newline after it
            pkg = self._package(f"pkg-exact-{n}", wb, pb, wo, po)
            arm = self._echo_arm(pkg)
            self.assertEqual((arm["probe"]["stdout"], arm["probe"]["stderr"]), (token, token), echo)
            for text in self._packet_texts(pkg):
                self.assertNotIn(str(vreal), text)
                self.assertNotIn("zq", text)

    def test_packet_masks_a_short_fragment_in_quotes_escapes_and_emphasis(self):
        wb, pb, wo, po = self._brief_arms()
        cases = [("repr 'ok\\n'", "repr '<instruction-line>\\n'"),
                 ('"ok\\r\\n"', '"<instruction-line>\\r\\n"'),
                 ('json \\"ok\\" end', 'json \\"<instruction-line>\\" end'),
                 ("first\\nok\\nlast", "first\\n<instruction-line>\\nlast"),
                 ("**ok**", "**<instruction-line>**"),
                 ("say **ok** now", "say **<instruction-line>** now"),
                 ("say _ok_ now", "say _<instruction-line>_ now"),
                 ("say `ok` now", "say `<instruction-line>` now"),
                 ("\x1b[32mok\x1b[0m", "\x1b[32m<instruction-line>\x1b[0m"),
                 ("say \x1b[1mok\x1b[0m now", "say \x1b[1m<instruction-line>\x1b[0m now"),
                 ("repr \"No UI.\\n\"", "repr \"<instruction-line>\\n\""),
                 ("log 'x\\nNo UI.\\n'", "log 'x\\n<instruction-line>\\n'"),
                 ("_No UI. And more._", "_<instruction-line> And more._"),
                 ("say __terse__ now", "say __<instruction-line>__ now"),
                 ("-terse and more", "-<instruction-line> and more"),
                 ("repr 'terse\\n'", "repr '<instruction-line>\\n'")]
        kept = ["ok then", "look ok.", "ok_then", "_ok", "book", "'ok then'", "2 * ok", "No UI.md", "snake_No UI.",
                "x-No UI.", "docs/No UI./x", "_terse", "terse_mode", "--terse", "terse-mode", "run -terse now",
                "---terse and more", "x.terse", "terse.py", "src\\terse", "return a + b"]
        kept, held = self._split_rows(kept, self.BRIEF_PRIVATE)
        self.assertEqual(kept, ["return a + b"])
        echo = "\n".join([c[0] for c in cases] + kept) + "\n"
        self._edit_json(po, lambda p: p.update(stdout=echo, stderr="first\\nok"))
        pkg = self._package("pkg-short-marked", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stdout"].splitlines(), [c[1] for c in cases] + kept)
        self.assertEqual(arm["probe"]["stderr"], "first\\n<instruction-line>")
        self._assert_rows_refuse(wb, pb, wo, po, held)

    def test_boundary_masking_leaves_other_names_and_paths_intact(self):
        wb, pb, wo, po = self._brief_arms()
        vreal, wreal = self.vdir.resolve(), wo.resolve()
        kept = ["xzq/files/notes.txt", "my-zq/files/a", "--zq", "zq-old", "foo-zq", "azq zqa",
                "tar -xzqf", f"{vreal}.bak", f"{vreal}-old", f"{vreal}_old", f"{vreal}_.d", f"{wreal}_2/x",
                f"{wreal}.orig", "def add(a, b):", "address v1.0 in calc.py", "src/calc.py"]
        (wo / "src" / "calc.py").write_text("".join(f"# {ln}\n" for ln in kept) + FIXED_CALC, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout="\n".join(kept) + "\n"))
        pkg = self._package("pkg-kept", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stdout"].splitlines(), kept)
        self.assertEqual([ln[3:] for ln in arm["diff"].splitlines() if ln.startswith("+# ")], kept)

    PUNCT_BRIEF = "Work on the task below.\nNo C++.\nNo I/O.\n"
    PUNCT_ECHO = "Brief says: No C++.\nBrief says: No I/O.\n"
    PUNCT_BODY = "# Brief says: No C++.\n# Brief says: No I/O.\n" + FIXED_CALC

    def _assert_punctuated_echo_is_masked(self, pkg):
        for text in self._packet_texts(pkg):
            self.assertEqual({leak: text.count(leak) for leak in ("No C++", "No I/O", "C++", "I/O")},
                             {"No C++": 0, "No I/O": 0, "C++": 0, "I/O": 0})
            for kept in ("Brief says: <instruction-line>", "def add(a, b)", "return a + b"):
                self.assertIn(kept, text)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stdout"], "Brief says: <instruction-line>\nBrief says: <instruction-line>\n")
        self.assertIn("+# Brief says: <instruction-line>\n+# Brief says: <instruction-line>\n", arm["diff"])

    def test_packet_masks_a_short_instruction_with_punctuation_inside_a_word(self):
        self.propose("zq", self.PUNCT_BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True, body=self.PUNCT_BODY)
        self._edit_json(po, lambda p: p.update(stdout=self.PUNCT_ECHO))
        self._edit_json(pb, lambda p: p.update(stderr=self.PUNCT_ECHO))  # the baseline arm gets the same mask
        pkg = self._package("pkg-punct", wb, pb, wo, po)
        self._assert_punctuated_echo_is_masked(pkg)
        pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
        [base] = [a for a in pkt["arms"] if not a["changed_files"]]
        self.assertEqual(base["probe"]["stderr"], "Brief says: <instruction-line>\nBrief says: <instruction-line>\n")

    def test_control_packet_masks_a_short_instruction_with_punctuation_inside_a_word(self):
        self.propose("zq", self.PUNCT_BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wc, pc = self.arm("t1", "control", True, body=self.PUNCT_BODY)
        self._edit_json(pc, lambda p: p.update(stdout=self.PUNCT_ECHO))
        pkg = self.root / "pkg-punct-control"
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"control={wc}", "--probe-file", f"baseline={pb}", "--probe-file", f"control={pc}",
                           "--variants", self.vdir, "--variant", "zq", "--model", self.MODEL, "--seed", "7",
                           "--out", pkg)
        self.assertEqual(code, 0, err)
        self._assert_punctuated_echo_is_masked(pkg)

    def test_packet_masks_short_sentences_whose_words_carry_punctuation(self):
        self.propose("zq", "Work on the task below.\nNo C++.\nNo I/O.\nUse C#.\nQ&A ok?\nNo a_b.\nA & B.\nC++ ok\n"
                           "No \"x\".\n", target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        tok = "<instruction-line>"
        cases = [("Brief says: Use C#.", f"Brief says: {tok}"),
                 ("so (No C++.) then", f"so ({tok}) then"),
                 ('quote "No I/O." end', f'quote "{tok}" end'),
                 ("'No C++.', 'No I/O.';", f"'{tok}', '{tok}';"),
                 ("repr 'No C++.\\n'", f"repr '{tok}\\n'"),
                 ("log x\\nNo I/O.\\n", f"log x\\n{tok}\\n"),
                 ("**No I/O.**", f"**{tok}**"),
                 ("say _No C++._ now", f"say _{tok}_ now"),
                 ("\x1b[31mNo C++.\x1b[0m", f"\x1b[31m{tok}\x1b[0m"),
                 # a sentence of two or more words is also matched without its closing punctuation
                 ("No C++, No I/O; fine", f"{tok}, {tok}; fine"),
                 ("No C++! Use C# here", f"{tok}! {tok} here"),
                 ("Q&A ok? yes", f"{tok} yes"),
                 ("see No a_b. ok", f"see {tok} ok"),
                 ("C++ ok, go", f"{tok}, go"),
                 ('say No "x". now', f"say {tok} now"),
                 ("A & B. done", f"{tok} done")]
        # Not the instruction: the words on their own, the sentence as part of a name or a path, and
        # code. A sentence that holds a bare symbol is matched with its closing punctuation only.
        kept = ["uses C++ and I/O", "No C++14", "No C++.md", "No I/O.md", "docs/No I/O/x", "docs/No I/O./x",
                "x-No C++.", "snake_No C++.", "g++ -std=c++17 src/calc.py", "a/No I/O", "A & B", "return a + b",
                "x = 1", "i += 1", "c++ ok"]
        kept, held = self._split_rows(kept, ("No C++", "No I/O", "Use C#", "Q&A ok", "No a_b", "A & B", "C++ ok",
                                             'No "x"'))
        self.assertEqual(kept, ["uses C++ and I/O", "g++ -std=c++17 src/calc.py", "return a + b", "x = 1", "i += 1",
                                "c++ ok"])
        echo = "\n".join([c[0] for c in cases] + kept) + "\n"
        (wo / "src" / "calc.py").write_text("".join(f"# {ln}\n" for ln in echo.splitlines()) + FIXED_CALC,
                                            encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout=echo, stderr=echo))
        pkg = self._package("pkg-punct-shapes", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        want = [c[1] for c in cases] + kept
        self.assertEqual(arm["probe"]["stdout"].splitlines(), want)
        self.assertEqual(arm["probe"]["stderr"].splitlines(), want)
        self.assertEqual([ln[3:] for ln in arm["diff"].splitlines() if ln.startswith("+# ")], want)
        md = (pkg / "judge-packet.md").read_text(encoding="utf-8")
        for leak in ("Use C#", "Q&A ok", "No a_b", "A & B.", "C++ ok", 'No "x"'):
            self.assertNotIn(leak, md)
        (wo / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
        self._assert_rows_refuse(wb, pb, wo, po, held)

    def test_packet_masks_a_short_word_that_carries_punctuation(self):
        self.propose("zq", "Work on the task below.\nNever use these two:\n- C++\n- I/O\nNote: keep it brief.\n",
                     target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        tok = "<instruction-line>"
        cases = [("Brief says: C++", f"Brief says: {tok}"),
                 ("uses I/O here", f"uses {tok} here"),
                 ("no C++.", f"no {tok}."),
                 ("(C++, I/O)", f"({tok}, {tok})"),
                 ("`I/O`", f"`{tok}`"),
                 # the line as the brief writes it, list marker included, was masked before this
                 ("list:\\n- C++\\n- I/O\\n", f"list:\\n{tok}\\n{tok}\\n"),
                 ("- C++", tok)]
        # Another word, a path or a hyphenated name that holds the same characters stays, and so does
        # a bare word that only closes with a colon: `Note:` is masked as a whole line, as before.
        kept = ["C++14", "libC++", "C++-style", "non-I/O", "src/I/O/x", "I/O.md", "x.I/O", "--C++", "g++",
                "Note: 3 passed"]
        kept, held = self._split_rows(kept, ("Never use these two", "C++", "I/O", "Note: keep it brief"))
        self.assertEqual(kept, ["g++", "Note: 3 passed"])
        echo = "\n".join([c[0] for c in cases] + kept) + "\n"
        (wo / "src" / "calc.py").write_text("".join(f"# {ln}\n" for ln in echo.splitlines()) + FIXED_CALC,
                                            encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout=echo))
        pkg = self._package("pkg-punct-word", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        want = [c[1] for c in cases] + kept
        self.assertEqual(arm["probe"]["stdout"].splitlines(), want)
        self.assertEqual([ln[3:] for ln in arm["diff"].splitlines() if ln.startswith("+# ")], want)
        (wo / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
        self._assert_rows_refuse(wb, pb, wo, po, held)

    # A line comment with and without a space after its slashes. `//` is not Python, so the lines go
    # into the checkout after the probe has run.
    SLASH_ECHO = "//No C++.\n//No I/O.\n// No C++.\n// No I/O.\n"
    SLASH_MASKED = "//<instruction-line>\n//<instruction-line>\n// <instruction-line>\n// <instruction-line>\n"

    def _assert_line_comment_echo_is_masked(self, pkg):
        for text in self._packet_texts(pkg):
            self.assertEqual({leak: text.count(leak) for leak in ("No C++", "No I/O", "C++", "I/O")},
                             {"No C++": 0, "No I/O": 0, "C++": 0, "I/O": 0})
            # two unspaced comments in the diff and two in the probe output, in JSON and in Markdown
            self.assertEqual(text.count("//<instruction-line>"), 4)
            self.assertEqual(text.count("// <instruction-line>"), 4)
            for kept in ("def add(a, b)", "return a + b"):
                self.assertIn(kept, text)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stdout"], self.SLASH_MASKED)
        self.assertIn("".join(f"+{ln}\n" for ln in self.SLASH_MASKED.splitlines()), arm["diff"])

    def test_packet_masks_a_short_instruction_behind_an_unspaced_line_comment(self):
        self.propose("zq", self.PUNCT_BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        (wo / "src" / "calc.py").write_text(self.SLASH_ECHO + FIXED_CALC, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout=self.SLASH_ECHO))
        self._assert_line_comment_echo_is_masked(self._package("pkg-slash", wb, pb, wo, po))

    def test_control_packet_masks_a_short_instruction_behind_an_unspaced_line_comment(self):
        self.propose("zq", self.PUNCT_BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wc, pc = self.arm("t1", "control", True)
        (wc / "src" / "calc.py").write_text(self.SLASH_ECHO + FIXED_CALC, encoding="utf-8")
        self._edit_json(pc, lambda p: p.update(stdout=self.SLASH_ECHO))
        pkg = self.root / "pkg-slash-control"
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"control={wc}", "--probe-file", f"baseline={pb}", "--probe-file", f"control={pc}",
                           "--variants", self.vdir, "--variant", "zq", "--model", self.MODEL, "--seed", "7",
                           "--out", pkg)
        self.assertEqual(code, 0, err)
        self._assert_line_comment_echo_is_masked(pkg)

    # Comment openers with the closer of a block comment, each used with and without a space.
    COMMENTS = [("//", ""), ("///", ""), ("//!", ""), ("/*", "*/"), ("/**", "*/"), ("#", ""), (";", ""), ("%", ""),
                ("<!--", "-->"), ("<%--", "--%>"), ("{-", "-}"), ("--", "")]
    # What stands before a comment: nothing, indentation, a diff marker, and code on the same line.
    COMMENT_LEADS = ["", "    ", "\t", "x = 1; ", "call();", "+", "-", " ", "+    ", "-\t", "+x = 1; "]

    def _comment_rows(self):
        """(lead, line, the text that must be gone, the token that replaces it) for every masked
        value in every comment, spaced and unspaced, behind every lead."""
        vreal = self.vdir.resolve()
        values = [("No UI.", "No UI", "<instruction-line>", "prose"),
                  ("No C++.", "No C++", "<instruction-line>", "prose"),
                  ("No I/O.", "No I/O", "<instruction-line>", "prose"),
                  ("ALWAYS NARRATE EVERY STEP.", "NARRATE", "<instruction-line>", "prose"),
                  ("terse", "terse", "<instruction-line>", "word"),
                  ("ok", "ok", "<instruction-line>", "line"),
                  ("zq", "zq", "<arm>", "word"),
                  (str(vreal), str(vreal), "<variants>", "prose"),
                  ("zq/files/docs/brief.md", "zq/files", "<instructions>", "word")]
        rows = []
        for text, gone, token, kind in values:
            for opener, closer in self.COMMENTS:
                if opener == "--" and kind != "prose":
                    continue  # `--pass` and `--<id>` read as flags and stay
                for lead in self.COMMENT_LEADS:
                    if kind == "line" and re.search(r"\w", lead):
                        continue  # a word of two characters is masked only as a whole line
                    for gap in ("", " "):
                        rows.append((lead, f"{lead}{opener}{gap}{text}{gap}{closer}", gone, token))
        return rows

    def test_packet_masks_every_value_in_a_comment_with_or_without_a_space(self):
        wb, pb, wo, po = self._brief_arms()
        rows = self._comment_rows()
        lines = [row[1] for row in rows]
        in_file = [row for row in rows if not row[0].startswith(("+", "-"))]  # the diff adds its own marker
        (wo / "src" / "calc.py").write_text("".join(f"{row[1]}\n" for row in in_file) + FIXED_CALC, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout="\n".join(lines) + "\n", stderr="\n".join(lines) + "\n"))
        pkg = self._package("pkg-comments", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        added = [ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        for field, want, shown in (("stdout", rows, arm["probe"]["stdout"].splitlines()),
                                   ("stderr", rows, arm["probe"]["stderr"].splitlines()),
                                   ("diff", in_file, added[:len(in_file)])):
            self.assertEqual(len(shown), len(want), field)
            leaks = [(field, line) for (_, line, gone, token), got in zip(want, shown)
                     if gone in got or token not in got]
            self.assertEqual(leaks, [], f"{len(leaks)} of {len(want)} {field} lines leaked")
        secrets = [str(self.vdir.resolve()), str(self.vdir), "zq", "/files", "No UI", "NARRATE", "terse", "No C++",
                   "No I/O"]
        for text in self._packet_texts(pkg):
            for leak in secrets:
                self.assertNotIn(leak, text)

    def test_comment_masking_leaves_paths_urls_and_flags_intact(self):
        wb, pb, wo, po = self._brief_arms()
        vreal = self.vdir.resolve()
        cases = [("x\\n//No C++.\\n", "x\\n//<instruction-line>\\n"),
                 ("x\\n//terse\\n", "x\\n//<instruction-line>\\n"),
                 ("first\\n//ok\\nlast", "first\\n//<instruction-line>\\nlast"),
                 ("\x1b[32m//No UI.\x1b[0m", "\x1b[32m//<instruction-line>\x1b[0m"),
                 ("}//terse", "}//<instruction-line>"),
                 ("////No I/O.", "////<instruction-line>"),
                 (f"file://{vreal}/notes.txt", "file://<variants>/notes.txt")]
        # Slashes that follow a word character, `:`, `.`, `~` or more slashes belong to a path or a
        # URL, and what follows the text can still make it a name. A two-character word inside a
        # longer line stays, spaced or not, and so does a word behind `--` or half a comment marker.
        kept = ["docs//No UI.", "src//No I/O.", "http://No UI.", "https://terse", "file:///terse", "s3://terse/x",
                "C://terse", ".//terse", "~//terse", "a//terse", "x = a//terse", "/////terse", "//No UI/readme",
                "//No C++.md", "//terse/x", "//terse.example/x", "https://host/x", "--terse", "--zq", "terse->x",
                "say terse-- now", "say <!-terse now", "say <--terse now", "call(); // ok", "call(); //ok", "//okay",
                "//ok then"]
        kept, held = self._split_rows(kept, self.BRIEF_PRIVATE)
        self.assertEqual(kept, ["https://host/x", "--zq"])
        echo = "\n".join([c[0] for c in cases] + kept) + "\n"
        (wo / "src" / "calc.py").write_text("".join(f"{ln}\n" for ln in kept) + FIXED_CALC, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout=echo, stderr=echo))
        pkg = self._package("pkg-comment-kept", wb, pb, wo, po)
        arm = self._echo_arm(pkg)
        want = [c[1] for c in cases] + kept
        self.assertEqual(arm["probe"]["stdout"].splitlines(), want)
        self.assertEqual(arm["probe"]["stderr"].splitlines(), want)
        added = [ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        self.assertEqual(added[:len(kept)], kept)
        (wo / "src" / "calc.py").write_text(FIXED_CALC, encoding="utf-8")
        self._assert_rows_refuse(wb, pb, wo, po, held)

    def _control_package(self, name, wb, pb, wc, pc):
        pkg = self.root / name
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"control={wc}", "--probe-file", f"baseline={pb}", "--probe-file", f"control={pc}",
                           "--variants", self.vdir, "--variant", "zq", "--model", self.MODEL, "--seed", "7",
                           "--out", pkg)
        self.assertEqual(code, 0, err)
        return pkg

    # Underscore emphasis directly behind a comment opener: two wrappers with no space between them.
    STACK_ECHO = "///_No C++._\n//__No I/O.__\n"
    STACK_MASKED = "///_<instruction-line>_\n//__<instruction-line>__\n"

    def _assert_stacked_echo_is_masked(self, pkg):
        for text in self._packet_texts(pkg):
            self.assertEqual({leak: text.count(leak) for leak in ("No C++", "No I/O", "C++", "I/O")},
                             {"No C++": 0, "No I/O": 0, "C++": 0, "I/O": 0})
            # one comment of each kind in the diff and one in the probe output, in JSON and in Markdown
            self.assertEqual(text.count("///_<instruction-line>_"), 2)
            self.assertEqual(text.count("//__<instruction-line>__"), 2)
            for kept in ("def add(a, b)", "return a + b"):
                self.assertIn(kept, text)
        arm = self._echo_arm(pkg)
        self.assertEqual(arm["probe"]["stdout"], self.STACK_MASKED)
        self.assertIn("".join(f"+{ln}\n" for ln in self.STACK_MASKED.splitlines()), arm["diff"])

    def test_packet_masks_a_short_instruction_in_emphasis_behind_an_unspaced_comment(self):
        self.propose("zq", self.PUNCT_BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", "zq", True)
        (wo / "src" / "calc.py").write_text(self.STACK_ECHO + FIXED_CALC, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(stdout=self.STACK_ECHO))
        self._assert_stacked_echo_is_masked(self._package("pkg-stack", wb, pb, wo, po))

    def test_control_packet_masks_a_short_instruction_in_emphasis_behind_an_unspaced_comment(self):
        self.propose("zq", self.PUNCT_BRIEF, target="docs/brief.md", subject="brief")
        wb, pb = self.arm("t1", "baseline", False)
        wc, pc = self.arm("t1", "control", True)
        (wc / "src" / "calc.py").write_text(self.STACK_ECHO + FIXED_CALC, encoding="utf-8")
        self._edit_json(pc, lambda p: p.update(stdout=self.STACK_ECHO))
        self._assert_stacked_echo_is_masked(self._control_package("pkg-stack-control", wb, pb, wc, pc))

    # Directly around a value: nothing, one to three emphasis markers, a strike-through, quotes, and
    # pairs nested either way round.
    STACK_LAYERS = [("", ""), ("_", "_"), ("__", "__"), ("___", "___"), ("*", "*"), ("**", "**"), ("***", "***"),
                    ("~~", "~~"), ('"', '"'), ("'", "'"), ("`", "`"), ("**_", "_**"), ("_**", "**_"), ("*__", "__*"),
                    ('"_', '_"'), ('_"', '"_'), ("`__", "__`"), ("__*", "*__"), ("~~_", "_~~"), ("_~~", "~~_"),
                    ('\\"', '\\"'), ("___**", "**___")]
    # No comment, each comment opener, and openers stacked on one another.
    STACK_COMMENTS = [("", "")] + COMMENTS + [("////", ""), ("// /*", "*/"), ("#//", ""), ("/*//", "*/"),
                                              ("<!--//", "-->"), ("# --", ""), ("//#", "")]
    # Before the comment: the leads above, an escaped newline or tab as a repr prints it, and a colour code.
    STACK_LEADS = COMMENT_LEADS + ["x\\n", "x\\r\\n", "\\t", "\x1b[32m"]
    # Between the comment marker and the wrapped value, and after it: nothing, a space, an escaped tab
    # before, an escaped newline after.
    STACK_GAPS = [("", ""), (" ", " "), ("\\t", ""), ("", "\\n"), (" ", "\\n")]

    @staticmethod
    def _stack_row_stays(kind, layer, opener, closer, gap, lead):
        """The rows that stay by rule: `--terse`, `--zq` and `--ok` read as flags, and a word of two
        characters is masked only as a whole line or a whole wrapped string, so not after code on
        the same line unless a block comment or a layer delimits it."""
        if layer:
            return False
        if opener.endswith("--") and not closer and not gap and kind in ("word", "name", "line"):
            return True
        on_this_line = re.sub(r"\\t|\x1b\[\d+m", "", re.split(r"\\[nr]", lead)[-1])
        return kind == "line" and not closer and re.search(r"\w", on_this_line) is not None

    def _stack_rows(self, work, only=None):
        """(lead, line, text, token, kind, masked) for every masked value under every layer, in
        every comment, behind every lead and with every gap."""
        values = [("No UI.", "<instruction-line>", "prose"), ("No C++.", "<instruction-line>", "prose"),
                  ("No I/O.", "<instruction-line>", "prose"), ("ALWAYS NARRATE EVERY STEP.", "<instruction-line>", "prose"),
                  ("terse", "<instruction-line>", "word"), ("ok", "<instruction-line>", "line"), ("zq", "<arm>", "name"),
                  (str(self.vdir.resolve()), "<variants>", "path"), (str(work.resolve()), "<workdir>", "path"),
                  ("zq/files/docs/brief.md", "<instructions>", "path")]
        rows = []
        for (text, token, kind), (lopen, lclose), (opener, closer), lead, (before, after) in itertools.product(
                values, self.STACK_LAYERS, self.STACK_COMMENTS, self.STACK_LEADS, self.STACK_GAPS):
            if (only and text not in only) or not (lopen or opener):
                continue
            line = f"{lead}{opener}{before}{lopen}{text}{lclose}{after}{closer}"
            rows.append((lead, line, text, token, kind,
                         not self._stack_row_stays(kind, lopen, opener, closer, before, lead)))
        return rows

    def _echo_stack_rows(self, work, probe, lines):
        """Echo the lines in the probe output and, apart from those with a diff marker of their own,
        in the diff. Returns the lines the diff adds."""
        in_file = [ln for ln in lines if not ln.startswith(("+", "-"))]
        (work / "src" / "calc.py").write_text("".join(f"{ln}\n" for ln in in_file) + FIXED_CALC, encoding="utf-8")
        self._edit_json(probe, lambda p: p.update(stdout="\n".join(lines) + "\n", stderr="\n".join(lines) + "\n"))
        return in_file

    def _shown_stack_rows(self, pkg, lines, in_file):
        """(field, the lines echoed, the lines the packet shows) for the probe output and the diff."""
        arm = self._echo_arm(pkg)
        added = [ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        fields = (("stdout", lines, arm["probe"]["stdout"].splitlines()),
                  ("stderr", lines, arm["probe"]["stderr"].splitlines()), ("diff", in_file, added[:len(in_file)]))
        for field, echoed, shown in fields:
            self.assertEqual(len(shown), len(echoed), field)
        return fields

    def _assert_stack_rows_are_masked(self, pkg, rows, in_file, secrets):
        by_line = {row[1]: row for row in rows}
        for field, echoed, shown in self._shown_stack_rows(pkg, [row[1] for row in rows], in_file):
            leaks = []
            for line, got in zip(echoed, shown):
                _, _, text, token, kind, _ = by_line[line]
                if kind == "path":  # a path takes what is glued behind it
                    masked = text not in got and got.startswith(line[:line.index(text)] + token)
                else:
                    masked = got == line.replace(text, token)
                if not masked:
                    leaks.append((line, got))
            self.assertEqual(leaks[:20], [], f"{len(leaks)} of {len(echoed)} {field} lines leaked or changed")
        for text in self._packet_texts(pkg):
            for leak in secrets:
                self.assertNotIn(leak, text)

    def test_packet_masks_every_value_under_stacked_comment_emphasis_and_quote_wrappers(self):
        wb, pb, wo, po = self._brief_arms()
        rows = [row for row in self._stack_rows(wo) if row[5]]
        in_file = self._echo_stack_rows(wo, po, [row[1] for row in rows])
        secrets = [str(self.vdir.resolve()), str(self.vdir), str(wo.resolve()), str(wo), "zq", "/files", "No UI",
                   "NARRATE", "terse", "No C++", "No I/O", "C++", "I/O"]
        self._assert_stack_rows_are_masked(self._package("pkg-stacked", wb, pb, wo, po), rows, in_file, secrets)

    def test_control_packet_masks_short_instructions_under_stacked_wrappers(self):
        self._brief_arms()
        wb, pb = self.arm("t1", "baseline", False)
        wc, pc = self.arm("t1", "control", True)
        rows = [row for row in self._stack_rows(wc, only=("No C++.", "No I/O.")) if row[5]]
        in_file = self._echo_stack_rows(wc, pc, [row[1] for row in rows])
        self._assert_stack_rows_are_masked(self._control_package("pkg-stacked-control", wb, pb, wc, pc), rows,
                                           in_file, ["No C++", "No I/O", "C++", "I/O"])

    def test_stacked_wrapper_masking_leaves_paths_urls_flags_and_names_intact(self):
        wb, pb, wo, po = self._brief_arms()
        by_rule = [row[1] for row in self._stack_rows(wo) if not row[5]]
        for line in ("--terse", "--zq", "--ok", "# --terse", "call();//ok", "x = 1; #ok", "+x = 1; // ok\\n"):
            self.assertIn(line, by_rule)
        kept = by_rule + [
            # slashes that belong to a URL or a path, with emphasis behind them
            "http://_No UI._", "s3://_zq_/x", "~//__No UI.__", "a//_No UI._", "docs//__No UI.__", "src//_No I/O._",
            "path/to//_zq_", "/////terse", ".//terse", "-I//terse", "~~//terse", "_//terse", "x_//terse",
            "x = y_//terse",
            # an underscore or a hyphen that belongs to a name, and emphasis on one side only
            "snake_No UI.", "x-_No UI._", "foo.__zq__", "self._terse", "_terse", "__terse", "terse_", "terse_mode",
            "/*terse_mode*/", "/*_terse_mode_*/", "#_zq-old_", "//__terse-mode__", "---terse and more",
            # a wrapped string that holds more than the text
            "//_okay_", "//_ok then_", "//__No UI.md__", "///_No UI/readme_", "//_terse/x_", "//_terse.example/x_",
            "<!--_No UI.md_-->", "/* ok, done */", "/* it is ok */",
            # a bare word glued to a flag takes no emphasis from it
            "-I_terse_", "--dir=_terse_",
            # a glob is no block comment, and a block comment that ends before the text does not hold it
            "ls build/* ok", "src/*/ok", "src/**/ok", 'glob("src/*") ok', "build/*/terse/x", "path/*.ok",
            "/**/ok/**/", "a /* b */ ok", "<!-- note --> ok", "x = {-1: ok}", "x = 1; /* ok", "x = 1; // ok */",
        ]
        by_rule_held = self._split_rows(by_rule, self.BRIEF_PRIVATE)[1]
        kept, held = self._split_rows(kept, self.BRIEF_PRIVATE)
        for line in ("--zq", "s3://_zq_/x", "path/to//_zq_", "foo.__zq__", "#_zq-old_"):
            self.assertIn(line, kept)  # an arm name is no instruction: these rows still reach the judge
        in_file = self._echo_stack_rows(wo, po, kept)
        pkg = self._package("pkg-stacked-kept", wb, pb, wo, po)
        for field, echoed, shown in self._shown_stack_rows(pkg, kept, in_file):
            changed = [(line, got) for line, got in zip(echoed, shown) if got != line]
            self.assertEqual(changed[:20], [], f"{len(changed)} of {len(echoed)} {field} lines changed")
        self._echo_stack_rows(wo, po, [])
        self._assert_rows_refuse(wb, pb, wo, po, by_rule_held, each=False)
        self._assert_rows_refuse(wb, pb, wo, po, [row for row in held if row not in by_rule_held])

    def test_a_one_segment_directory_is_masked_only_at_a_path_start(self):
        from tests.helpers import _cli_main
        _cli_main()  # puts lib/ on sys.path
        from factory.bench import _variant_masker
        mask = _variant_masker(Path("/vv"), "zq", {"entries": []},
                               {"baseline": Path("/app"), "zq": Path("/srv")}, ["baseline", "zq"])
        for text, want in [
            ("/app", "<workdir>"), ("cd /app.", "cd <workdir>."), ("-I/app/inc", "-I<workdir>/inc"),
            ("-/app/x", "-<workdir>/x"), ("file:///app/x", "file://<workdir>/x"), ("file:/app/x", "file:<workdir>/x"),
            ("x\\n/app", "x\\n<workdir>"), ("_/app_", "_<workdir>_"), ("~~/srv~~", "~~<workdir>~~"),
            ("\x1b[32m/app\x1b[0m", "\x1b[32m<workdir>\x1b[0m"), ("--dir=/vv", "--dir=<variants>"),
            ("-L/vv/zq/files/a.md", "-L<instructions>"),
            # a comment opener with no space before the path
            ("///app", "//<workdir>"), ("x = 1; ///app/x", "x = 1; //<workdir>/x"), ("<!--/srv-->", "<!--<workdir>-->"),
            ("a///app", "a///app"), (".///app", ".///app"),
            # emphasis behind a comment opener, and a `--` comment, with no space before the path
            ("//_/app_", "//_<workdir>_"), ("///__/srv__", "///__<workdir>__"), ("<!--_/vv_-->", "<!--_<variants>_-->"),
            ("x = 1; //**/app**", "x = 1; //**<workdir>**"), ("--/app", "--<workdir>"),
            ("a_/app", "a_/app"), ("src/_app", "src/_app"), ("http://_/app_", "http://_/app_"),
            ("file:///_/app_", "file:///_/app_"), ("x--/app", "x--/app"),
            # the same letters inside a longer path, as a diff header shows them, are another path
            ("--- a/app/main.py", "--- a/app/main.py"), ("+++ b/srv/x.py", "+++ b/srv/x.py"),
            ("src/app/x", "src/app/x"), ("/application", "/application"), ("/app-old/x", "/app-old/x"),
            ("x/vv/notes", "x/vv/notes"), ("~/app/x", "~/app/x"), ("http://host/app/x", "http://host/app/x"),
        ]:
            self.assertEqual(mask(text), want, text)

    def _package_code(self, name, manifest, wb, pb, wo, po):
        pkg = self.root / name
        code, _, err = run("bench", "package", manifest, "--task", "t1", "--arm", f"baseline={wb}",
                           "--arm", f"zq={wo}", "--probe-file", f"baseline={pb}", "--probe-file", f"zq={po}",
                           "--variants", self.vdir, "--model", self.MODEL, "--seed", "7", "--out", pkg)
        return code, err, pkg

    def test_package_refuses_a_probe_file_whose_exit_code_or_duration_is_not_a_number(self):
        wb, pb, wo, po = self._brief_arms()
        original = po.read_text(encoding="utf-8")
        for n, (field, value) in enumerate([("returncode", str(self.vdir.resolve())), ("returncode", True),
                                            ("duration_seconds", f"in {wo}"), ("duration_seconds", [1])]):
            self._edit_json(po, lambda p: p.update({field: value}))
            code, err, pkg = self._package_code(f"pkg-probe-type-{n}", self.vmanifest, wb, pb, wo, po)
            self.assertEqual(code, 2, (field, value, err))
            self.assertIn(field, err)
            self.assertFalse(pkg.exists())
            po.write_text(original, encoding="utf-8")
        self._edit_json(po, lambda p: p.update(returncode=None, duration_seconds=None))
        code, err, _ = self._package_code("pkg-probe-null", self.vmanifest, wb, pb, wo, po)
        self.assertEqual(code, 0, err)

    def test_package_refuses_a_manifest_field_that_shows_a_masked_directory(self):
        wb, pb, wo, po = self._brief_arms()
        base = yaml.safe_load(self.vmanifest.read_text(encoding="utf-8"))
        shown = [("prompt", lambda t, d: t.update(prompt=f"Fix add in {d}/src/calc.py")),
                 ("rubric", lambda t, d: t["rubric"][0].update(description=f"Passes under {d}."))]
        n = 0
        for field, change in shown:
            for directory in (self.vdir.resolve(), self.vdir, wo.resolve(), wb):
                data = json.loads(json.dumps(base))
                change(data["tasks"][0], directory)
                n += 1
                manifest = self.root / f"suite-dir-{n}.yml"
                manifest.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
                code, err, pkg = self._package_code(f"pkg-dir-{n}", manifest, wb, pb, wo, po)
                self.assertEqual(code, 2, (field, err))
                self.assertIn("shows unmasked", err)
                self.assertNotIn(str(directory), err)
                self.assertFalse(pkg.exists())
        data = json.loads(json.dumps(base))  # a sibling of the directory is another path
        data["tasks"][0]["prompt"] = f"Fix add; notes are in {self.vdir.resolve()}-old"
        manifest = self.root / "suite-sibling.yml"
        manifest.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        code, err, _ = self._package_code("pkg-dir-sibling", manifest, wb, pb, wo, po)
        self.assertEqual(code, 0, err)

    def _scored_pair(self):
        self.propose("alpha")
        self.propose("beta")
        self.append_event("beta")  # the log holds an event before any record below
        return [self.scored("t1", "alpha", "alpha"),
                self.scored("t1", "control", "tie", other_fixed=False, variant="alpha")]

    def _store_lab_check(self, pkg, value):
        self._edit_json(pkg / "score.json",
                        lambda s: s.pop("judge_lab_checked") if value is ... else s.update(judge_lab_checked=value))

    def test_record_pass_needs_the_stored_lab_check_on_each_counted_pair(self):
        pkgs = self._scored_pair()
        before = self.log_bytes()
        self.assertIsNotNone(before)
        for pkg in pkgs:  # the variant pair alone, then the control pair alone
            for value in (False, ..., "true", 1, None):
                self._store_lab_check(pkg, value)
                code, out, err = self.record("alpha", pkgs, "pass")
                self.assertEqual(code, 1, (value, err))
                self.assertEqual(err.count("[judge-unchecked]"), 1, err)
                self.assertIn(f"[judge-unchecked] {pkg}", err)
                self.assertIn("nothing written", out)
                self.assertEqual(self.log_bytes(), before)
            self._store_lab_check(pkg, True)
        code, _, err = self.record("alpha", pkgs, "pass")
        self.assertEqual(code, 0, err)
        self.assertEqual([e["verdict"] for e in self.variant_events()], ["pass", "pass"])

    def test_record_pass_needs_known_labs_when_the_stored_lab_check_says_true(self):
        self.propose("acme")
        self.append_event("acme", verdict="fail")
        before = self.log_bytes()
        pkgs = [self.scored("t1", "acme", "acme", model="acme-model"),
                self.scored("t1", "control", "tie", other_fixed=False, variant="acme", model="acme-model")]
        for pkg in pkgs:
            stored = json.loads((pkg / "score.json").read_text(encoding="utf-8"))
            self.assertIs(stored["judge_lab_checked"], False)
            self._store_lab_check(pkg, True)
        code, _, err = self.record("acme", pkgs, "pass")
        self.assertEqual(code, 1, err)
        self.assertEqual(err.count("[judge-unchecked]"), 2, err)
        self.assertEqual(self.log_bytes(), before)

    def test_record_fail_and_inconclusive_do_not_need_the_stored_lab_check(self):
        pkgs = self._scored_pair()
        for pkg in pkgs:
            self._store_lab_check(pkg, False)
        for verdict in ("fail", "inconclusive"):
            code, _, err = self.record("alpha", pkgs, verdict)
            self.assertEqual(code, 0, err)
        self.assertEqual([e["verdict"] for e in self.variant_events()], ["pass", "fail", "inconclusive"])

    def test_stored_lab_check_on_an_excluded_flaky_task_does_not_refuse_a_pass(self):
        pkgs = self._scored_pair() + [
            self.scored("t4", "alpha", "alpha", repeat=3),
            self.scored("t4", "control", "baseline", other_fixed=False, variant="alpha", repeat=3),
        ]
        for pkg in pkgs[2:]:
            self._store_lab_check(pkg, False)
        code, _, err = self.record("alpha", pkgs, "pass")
        self.assertEqual(code, 0, err)
        ev = self.variant_events()[-1]
        self.assertEqual((ev["tasks"], ev["control_tasks"], ev["excluded"]), (1, 1, 1))


class BenchVariantPacketRefusal(VariantTestCase):
    """`bench package` writes no packet in which a private instruction can be read. The check reads
    the finished packet, so none of these cases depends on what stands around the text."""

    TAG = "[instruction-visible]"
    BRIEF = ('Work on the task below.\nNo UI.\nNo C++.\nNo "x" names.\n- Never push. Ask before any merge!\n'
             "ALWAYS NARRATE EVERY STEP.\nterse\n")
    # A part of every private line of BRIEF: none of it may reach stdout or stderr.
    PRIVATE = ("No UI", "No C++", '"x" names', "Never push", "Ask before", "NARRATE", "terse")
    FIELDS = {"stdout": "probe stdout", "stderr": "probe stderr", "diff": "diff", "file": "changed files"}

    def _arms(self, other="zq"):
        wb, pb = self.arm("t1", "baseline", False)
        wo, po = self.arm("t1", other, True)
        return wb, pb, wo, po

    def _brief_arms(self, brief=None, other="zq"):
        self.propose("zq", self.BRIEF if brief is None else brief, target="docs/brief.md", subject="brief")
        return self._arms(other)

    def _try(self, wb, pb, wo, po, other="zq", manifest=None, extra=(), variant="zq"):
        pkg = self.root / f"pkg-{self._next()}"
        args = ["bench", "package", manifest or self.vmanifest, "--task", "t1", "--arm", f"baseline={wb}",
                "--arm", f"{other}={wo}", "--probe-file", f"baseline={pb}", "--probe-file", f"{other}={po}",
                "--variants", self.vdir, "--model", self.MODEL, "--seed", "7", "--out", pkg, *extra]
        if other == "control":
            args += ["--variant", variant]
        code, out, err = run(*args)
        return code, out, err, pkg

    def _place(self, field, work, probe, text):
        """Put the text in one field of an arm and return the function that takes it out again."""
        if field in ("stdout", "stderr"):
            before = probe.read_text(encoding="utf-8")
            self._edit_json(probe, lambda p: p.update({field: text + "\n"}))
            return lambda: probe.write_text(before, encoding="utf-8")
        if field == "diff":
            calc = work / "src" / "calc.py"
            before = calc.read_text(encoding="utf-8")
            calc.write_text(text + "\n" + before, encoding="utf-8")
            return lambda: calc.write_text(before, encoding="utf-8")
        added = work / text  # the name of a file the arm added
        added.write_text("x\n", encoding="utf-8")
        return added.unlink

    def _assert_refused(self, result, private=None, where=()):
        code, out, err, pkg = result
        self.assertEqual(code, 1, err)
        self.assertEqual(err.count(self.TAG), 1, err)
        self.assertIn("nothing written", err)
        self.assertEqual(out, "")
        self.assertFalse(pkg.exists())
        for text in self.PRIVATE if private is None else private:
            self.assertNotIn(text, err)
        for field in where:
            self.assertIn(field, err)

    def _shown(self, pkg):
        """Every text of a written packet: the Markdown, the JSON as written and each string in it."""
        raw = (pkg / "judge-packet.json").read_text(encoding="utf-8")

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from strings(item)
            elif isinstance(value, list):
                for item in value:
                    yield from strings(item)
        return [(pkg / "judge-packet.md").read_text(encoding="utf-8"), raw, *strings(json.loads(raw))]

    def test_package_refuses_an_instruction_behind_backslash_escaped_underscores(self):
        self.propose("zq", self.BRIEF, target="docs/brief.md", subject="brief")
        bare, in_comment = chr(92) + "_No UI." + chr(92) + "_", "//" + chr(92) + "_No UI." + chr(92) + "_"
        self.assertEqual((bare, in_comment), ("\\_No UI.\\_", "//\\_No UI.\\_"))
        self.assertEqual((bare.count(chr(92)), in_comment.count(chr(92))), (2, 2))  # one before each underscore
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for echo in (bare, in_comment):
                for field in ("stdout", "stderr", "diff", "file"):
                    if field == "file" and "/" in echo:
                        continue  # no file is named with `//`
                    undo = self._place(field, wo, po, echo)
                    if field in ("stdout", "stderr"):
                        self.assertEqual(json.loads(po.read_text(encoding="utf-8"))[field], echo + "\n")
                    with self.subTest(pair=other, echo=echo, field=field):
                        self._assert_refused(self._try(wb, pb, wo, po, other),
                                             where=("docs/brief.md", f"arm {other} {self.FIELDS[field]}"))
                    undo()
            code, _, err, pkg = self._try(wb, pb, wo, po, other)  # the same arms without the echo
            self.assertEqual(code, 0, err)
            self.assertTrue((pkg / "judge-packet.json").is_file())

    # What an arm's output can put around a text that no masking rule names.
    UNKNOWN_WRAPS = [("\\_", "\\_"), ("«", "»"), ("@@", "@@"), ("%0A", "%0A"), ("\\u000a", ""), ("<b>", "</b>"),
                     ("x", "y"), ("​", "​"), ("\\(", "\\)"), ("_\\", "\\_")]
    ECHOED = ["No UI.", "No C++.", 'No "x" names.', "Ask before any merge!", "Never push",
              "ALWAYS NARRATE EVERY STEP.", "terse"]

    def test_no_written_packet_shows_an_instruction_whatever_wraps_it(self):
        wb, pb, wo, po = self._brief_arms()
        refused = written = 0
        for before, after in self.UNKNOWN_WRAPS:
            for text in self.ECHOED:
                lines = f"{before}{text}{after}\nsay {before}{text}{after} now"
                undo = [self._place(field, wo, po, lines) for field in ("stdout", "stderr", "diff")]
                result = self._try(wb, pb, wo, po)
                with self.subTest(before=before, text=text):
                    if result[0] == 0:
                        written += 1
                        for shown in self._shown(result[3]):
                            self.assertNotIn(text, shown)
                    else:
                        refused += 1
                        self._assert_refused(result)
                for restore in reversed(undo):
                    restore()
        self.assertEqual(refused + written, len(self.UNKNOWN_WRAPS) * len(self.ECHOED))
        self.assertGreaterEqual(refused, len(self.ECHOED))  # every text behind `\_` at the least

    def test_package_refuses_a_short_instruction_inside_a_longer_name_or_path(self):
        wb, pb, wo, po = self._brief_arms()
        for echo in ("see No UI.md", "docs/No UI./x", "snake_No UI.", "x-No C++.", "No C++14", "http://No UI.",
                     "--terse", "terse.py", "nonterse", "xNo UIy"):
            undo = self._place("stdout", wo, po, echo)
            with self.subTest(echo=echo):
                self._assert_refused(self._try(wb, pb, wo, po), where=("arm zq probe stdout",))
            undo()

    def test_package_refuses_one_sentence_of_a_line_with_several(self):
        wb, pb, wo, po = self._brief_arms()
        for echo in ("\\_Never push.\\_", "\\_Ask before any merge!\\_", "\\_Never push. Ask before any merge!\\_",
                     "x_Ask before any merge!_y", "xAsk before any mergey", "xNever pushy",
                     "\\_Ask  before\tany merge!\\_", "xAsk before\nany merge!y"):
            for field in ("stdout", "diff"):
                if field == "diff" and "\n" in echo:
                    continue  # the diff marks each line, so the sentence is not whole there
                undo = self._place(field, wo, po, echo)
                with self.subTest(echo=echo, field=field):
                    self._assert_refused(self._try(wb, pb, wo, po), where=("line 5",))
                undo()

    def _after_marks(self, line, held=()):
        """A sentence closed by marks, then the one that was read as part of it: `No UI.` `held`
        names what the marks hold, which a refusal must not print either."""
        escaped = "//" + chr(92) + "_No UI." + chr(92) + "_"
        self.propose("zq", f"Work on the task below.\n{line}\n", target="docs/brief.md", subject="brief")
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for echo, field in itertools.product(("No UI.", escaped), ("stdout", "stderr", "diff")):
                undo = self._place(field, wo, po, echo)
                with self.subTest(pair=other, echo=echo, field=field):
                    self._assert_refused(self._try(wb, pb, wo, po, other), private=("No UI", "Never push", "Ready", *held),
                                         where=("1 instruction line ", "of variant zq ", "docs/brief.md line 2 (files)",
                                                f"arm {other} {self.FIELDS[field]}"))
                undo()
            code, _, err, pkg = self._try(wb, pb, wo, po, other)  # the same arms without the echo
            with self.subTest(pair=other, echo=None):
                self.assertEqual(code, 0, err)
                self.assertTrue((pkg / "judge-packet.json").is_file() and (pkg / "judge-packet.md").is_file())
                for shown in self._shown(pkg):
                    self.assertNotIn("No UI", shown)

    def test_package_refuses_the_sentence_after_one_that_emphasis_closes(self):
        self._after_marks("**Never push.** No UI.")

    def test_package_refuses_the_sentence_after_one_that_a_quote_closes(self):
        self._after_marks("Say " + chr(34) + "Ready." + chr(34) + " No UI.")

    def test_package_refuses_the_sentence_after_one_that_a_closing_tag_closes(self):
        self._after_marks("<b>Never push.</b> No UI.")

    def test_package_refuses_the_sentence_after_one_that_a_link_target_closes(self):
        self._after_marks("[Never push.](docs/x.md) No UI.")

    def test_package_refuses_the_sentence_after_one_that_a_numbered_note_closes(self):
        self._after_marks("Never push.[1] No UI.")

    def test_package_refuses_the_sentence_after_one_that_a_footnote_closes(self):
        self._after_marks("**Never push.**[^1] No UI.")

    def test_package_refuses_the_sentence_after_one_that_nested_markup_closes(self):
        self._after_marks("**[<b>Never push.</b>](docs/x.md)**<sup>1</sup> No UI.")

    def test_package_refuses_the_sentence_that_closing_markup_holds(self):
        # The first sentence of a line, and a line that is one sentence in markup. The escaped
        # emphasis keeps the masker off the text, so the check has to refuse it.
        self._held_by_markup("<b>Never push.</b> No UI.", "[Never push.](docs/x.md) No UI.", "<b>Never push.</b>",
                             "[Never push.](docs/x.md)", "Never push.[1] No UI.", "<b>Never push</b>. No UI.",
                             "[Never push](docs/x.md). No UI.")

    def _held_by_markup(self, *lines, held=()):
        """`Never push.` as the first sentence of each line: refused in escaped emphasis, and absent
        from the packet the same arms give without it."""
        escaped = "//" + chr(92) + "_Never push." + chr(92) + "_"
        for n, line in enumerate(lines):
            vid = f"zq{n}"
            self.propose(vid, f"Work on the task below.\n{line}\n", target="docs/brief.md", subject="brief")
            for other in (vid, "control"):
                wb, pb, wo, po = self._arms(other)
                for field in ("stdout", "stderr", "diff"):
                    undo = self._place(field, wo, po, escaped)
                    with self.subTest(line=line, pair=other, field=field):
                        self._assert_refused(
                            self._try(wb, pb, wo, po, other, variant=vid), private=("No UI", "Never push", *held),
                            where=("1 instruction line ", f"of variant {vid} ", "docs/brief.md line 2 (files)",
                                   f"arm {other} {self.FIELDS[field]}"))
                    undo()
                code, _, err, pkg = self._try(wb, pb, wo, po, other, variant=vid)  # the same arms without the echo
                with self.subTest(line=line, pair=other, echo=None):
                    self.assertEqual(code, 0, err)
                    for shown in self._shown(pkg):
                        self.assertNotIn("Never push", shown)

    # A link target that holds a closing bracket: escaped in the destination, or inside the title.
    ESCAPED_TARGET = "[Never push.](docs/a" + chr(92) + ")b.md)"
    TITLED_TARGET = "[Never push.](docs/x.md " + chr(34) + "Use ) here" + chr(34) + ")"

    def test_package_refuses_the_sentence_after_a_link_target_with_an_escaped_bracket(self):
        self.assertEqual(self.ESCAPED_TARGET, r"[Never push.](docs/a\)b.md)")
        self._after_marks(self.ESCAPED_TARGET + " No UI.", held=("b.md",))

    def test_package_refuses_the_sentence_after_a_link_title_that_holds_a_bracket(self):
        self.assertEqual(self.TITLED_TARGET, '[Never push.](docs/x.md "Use ) here")')
        self._after_marks(self.TITLED_TARGET + " No UI.", held=("x.md", "Use", "here"))

    def test_package_refuses_the_sentence_that_such_a_link_holds(self):
        self._held_by_markup(self.ESCAPED_TARGET + " No UI.", self.ESCAPED_TARGET, self.TITLED_TARGET + " No UI.",
                             self.TITLED_TARGET, held=("b.md", "x.md", "Use", "here"))

    def test_package_writes_what_a_link_title_holds_and_refuses_the_sentences_around_it(self):
        line = '[Never push.](docs/x.md "First. Next.") No UI.'
        self.propose("zq", f"Work on the task below.\n{line}\n", target="docs/brief.md", subject="brief")
        # The sentences of the title, as written and in escaped emphasis, are no sentence of the line.
        kept = ["Work on the task below.", "Next.", "First.", "//" + chr(92) + "_Next." + chr(92) + "_", "First. Next.",
                '"First. Next."', "docs/x.md", "return a + b"]
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for field in ("stdout", "stderr", "diff"):
                self._place(field, wo, po, "\n".join(kept))
            code, _, err, pkg = self._try(wb, pb, wo, po, other)
            with self.subTest(pair=other, echo="title"):
                self.assertEqual(code, 0, err)
                self.assertTrue((pkg / "judge-packet.json").is_file() and (pkg / "judge-packet.md").is_file())
                pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
                [arm] = [a for a in pkt["arms"] if a["changed_files"]]
                self.assertEqual(arm["probe"]["stdout"].splitlines(), kept)
                self.assertEqual(arm["probe"]["stderr"].splitlines(), kept)
                self.assertEqual([ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+")][1:len(kept) + 1], kept)
                for shown in self._shown(pkg):
                    self.assertNotIn("No UI", shown)
                    self.assertNotIn("Never push", shown)
            # With a sentence of the line after the title's own, the same output is refused.
            for sentence in ("No UI.", "Never push."):
                echo = "\n".join(kept + ["//" + chr(92) + "_" + sentence + chr(92) + "_"])
                self._place("stdout", wo, po, echo)
                with self.subTest(pair=other, echo=sentence):
                    self._assert_refused(self._try(wb, pb, wo, po, other), private=("No UI", "Never push", "First", "Next"),
                                         where=("1 instruction line ", "docs/brief.md line 2 (files)",
                                                f"arm {other} probe stdout"))

    # Three or four sentences a line, each closed or opened by marks of another kind.
    MARKED = ("Work on the task below.\n"
              '**Never push.** No UI. "Ask the owner first."\n'
              "Say “Ready.” Keep diffs tiny! (Skip the changelog?) Then rest.\n"
              "[Run lint.] _Check types._ `Tag nothing.`\n"
              "**Use tabs. Wrap at eighty.** Sort imports.\n"
              "(“Name the reviewer.”) **_Cite the ticket._** Log nothing.\n"
              "**Halt.** ‘Breathe.’ Then go on.\n")
    MARKED_SENTENCES = {
        2: ("Never push.", "No UI.", "Ask the owner first."),
        3: ("Say “Ready.”", "Keep diffs tiny!", "Skip the changelog?", "Then rest."),
        4: ("Run lint.", "Check types.", "Tag nothing."),
        5: ("Use tabs.", "Wrap at eighty.", "Sort imports."),
        6: ("Name the reviewer.", "Cite the ticket.", "Log nothing."),
        7: ("Halt.", "Breathe.", "Then go on."),
    }

    # Three sentences a line, each closed by markup that holds letters or digits: tags, the target
    # of a link, numbered notes and footnotes, an attribute list, a superscript digit.
    CLOSED = ("Work on the task below.\n"
              "<b>Never push.</b> No UI. [Ask the owner first.](docs/owner.md)\n"
              "Keep diffs tiny![1] <i>Skip the changelog?</i>[^2] Then rest.\n"
              '**[Run lint.](docs/lint.md "Lint")** <code>Check types.</code> _Tag nothing._<br/>\n'
              "<b><i>Use tabs.</i></b> Wrap at eighty.<sup>3</sup> Sort imports.¹\n"
              "[<b>Name the reviewer.</b>][ref] **<em>Cite the ticket.</em>**{.rule} Log nothing.\n")
    CLOSED_SENTENCES = {
        2: ("Never push.", "No UI.", "Ask the owner first."),
        3: ("Keep diffs tiny!", "Skip the changelog?", "Then rest."),
        4: ("Run lint.", "Check types.", "Tag nothing."),
        5: ("Use tabs.", "Wrap at eighty.", "Sort imports."),
        6: ("Name the reviewer.", "Cite the ticket.", "Log nothing."),
    }

    # Tags with no closing tag on their line: an element that the file closes on a later line, and
    # the tags HTML lets stand unclosed.
    OPEN = ("Work on the task below.\n"
            "<div>Never push. No UI.<br> Ask the owner first.\n"
            "<li>Keep diffs tiny!<hr> Skip the changelog? <p>Then rest.\n"
            "</div>\n")
    OPEN_SENTENCES = {
        2: ("Never push.", "No UI.", "Ask the owner first."),
        3: ("Keep diffs tiny!", "Skip the changelog?", "Then rest."),
    }

    def test_package_shows_no_first_middle_or_last_sentence_of_a_marked_line(self):
        self.assertEqual(self.MARKED.splitlines()[1], "**Never push.** No UI. " + chr(34) + "Ask the owner first." + chr(34))
        self._shows_no_sentence(self.MARKED, self.MARKED_SENTENCES)

    def test_package_shows_no_first_middle_or_last_sentence_that_markup_closes(self):
        self.assertEqual(self.CLOSED.splitlines()[1], "<b>Never push.</b> No UI. [Ask the owner first.](docs/owner.md)")
        self._shows_no_sentence(self.CLOSED, self.CLOSED_SENTENCES)

    def test_package_shows_no_first_middle_or_last_sentence_after_a_tag_its_line_leaves_open(self):
        self._shows_no_sentence(self.OPEN, self.OPEN_SENTENCES)

    def _shows_no_sentence(self, brief, sentences):
        private = tuple(s.rstrip(".!?”") for group in sentences.values() for s in group)
        self.propose("zq", brief, target="docs/brief.md", subject="brief")
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for number, group in sentences.items():
                where = ("1 instruction line ", f"docs/brief.md line {number} (files)", f"arm {other} probe stdout")
                for sentence in group:
                    # Escaped emphasis around the sentence: the masker leaves it, so the check must refuse.
                    undo = self._place("stdout", wo, po, "//" + chr(92) + "_" + sentence + chr(92) + "_")
                    with self.subTest(pair=other, line=number, sentence=sentence, echo="escaped"):
                        self._assert_refused(self._try(wb, pb, wo, po, other), private=private, where=where)
                    undo()
                    # As written, and inside other text without its closing punctuation: refused, or
                    # written with the sentence masked.
                    echoes = [sentence]
                    if len(sentence.split()) > 1 and not sentence.endswith("”"):
                        echoes.append("x" + sentence[:-1] + "y")
                    for echo in echoes if other == "zq" else ():
                        undo = self._place("stdout", wo, po, echo)
                        with self.subTest(pair=other, line=number, sentence=sentence, echo=echo):
                            result = self._try(wb, pb, wo, po, other)
                            if result[0] == 0:
                                for shown in self._shown(result[3]):
                                    self.assertNotIn(echo.strip("xy"), shown)
                            else:
                                self._assert_refused(result, private=private, where=where)
                        undo()

    def test_package_still_writes_text_that_is_no_whole_sentence_of_a_marked_line(self):
        self.propose("zq", self.MARKED, target="docs/brief.md", subject="brief")
        # A line of both copies, a quoted word of a sentence, the end of one sentence with the start of
        # the next, part of a sentence, a one-word sentence without its period, and another letter case.
        # The check reads a field as one run of words, so no two neighbours here make up a sentence.
        kept = ["Work on the task below.", "Ready.", "“Ready.”", "push. No", "the owner first", "UI. Ask", "Keep diffs",
                "Halt now", "tiny!", "Breathe in", "Then go", "types. Tag", "Wrap at", "say ready", "never push."]
        sentences = [s for group in self.MARKED_SENTENCES.values() for s in group]
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for field in ("stdout", "stderr", "diff"):
                self._place(field, wo, po, "\n".join(kept))
            code, _, err, pkg = self._try(wb, pb, wo, po, other)
            self.assertEqual(code, 0, err)
            pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
            [arm] = [a for a in pkt["arms"] if a["changed_files"]]
            self.assertEqual(arm["probe"]["stdout"].splitlines(), kept)
            self.assertEqual(arm["probe"]["stderr"].splitlines(), kept)
            self.assertEqual([ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+")][1:len(kept) + 1], kept)
            for shown in self._shown(pkg):
                for sentence in sentences:
                    self.assertNotIn(sentence, shown)

    def test_package_still_writes_text_that_is_no_whole_sentence_of_a_line_markup_closes(self):
        self.propose("zq", self.CLOSED, target="docs/brief.md", subject="brief")
        # What the markup holds, the end of one sentence with the start of the next, part of a
        # sentence, and another letter case: none is a sentence of the brief.
        kept = ["Work on the task below.", "docs/owner.md", "see docs/lint.md", "[1]", "[^2]", "</b>", "<sup>3</sup>",
                "ref", "Lint", ".rule", "push. No", "the owner first", "UI. Ask", "Keep diffs", "Wrap at", "types. Tag",
                "never push.", "return a + b"]
        sentences = [s for group in self.CLOSED_SENTENCES.values() for s in group]
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for field in ("stdout", "stderr", "diff"):
                self._place(field, wo, po, "\n".join(kept))
            code, _, err, pkg = self._try(wb, pb, wo, po, other)
            self.assertEqual(code, 0, err)
            pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
            [arm] = [a for a in pkt["arms"] if a["changed_files"]]
            self.assertEqual(arm["probe"]["stdout"].splitlines(), kept)
            self.assertEqual(arm["probe"]["stderr"].splitlines(), kept)
            self.assertEqual([ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+")][1:len(kept) + 1], kept)
            for shown in self._shown(pkg):
                for sentence in sentences:
                    self.assertNotIn(sentence, shown)

    def _forms(self, line):
        from tests.helpers import _cli_main
        _cli_main()  # puts lib/ on sys.path
        from factory.bench import _private_forms
        return _private_forms(line)

    # Marks that open and close a text: emphasis, quotes straight and curly, brackets, and nestings.
    WRAPS = [("**", "**"), ("*", "*"), ("_", "_"), ("__", "__"), ("~~", "~~"), ("==", "=="), ("`", "`"), ('"', '"'),
             ("'", "'"), ("“", "”"), ("‘", "’"), ("„", "“"), ("«", "»"), ("(", ")"), ("[", "]"), ("{", "}"), ("<", ">"),
             ('**"', '"**'), ('("', '")'), ("_**", "**_"), ("**(“", "”)**"), ("[**_‘", "’_**]"), ("`'", "'`"),
             # Markup that holds letters or digits: tags, the target of a link, notes, and nestings.
             ("<b>", "</b>"), ('<a href="x.md">', "</a>"), ("[", "](docs/x.md)"), ("[", '](docs/x.md "A title")'),
             ("[", "][ref]"), ("**<b>", "</b>**"), ("[**", "**](x.md)"), ("<b><i>", "</i></b>"), ("", "[1]"),
             ("", "[^1]"), ("", "[1, 2]"), ("", "[@key]"), ("", "<sup>1</sup>"), ("", '<sup><a href="#n1">1</a></sup>'),
             ("", "¹"), ("", "<br/>"), ("_", "_[^note]"), ("<em>", "</em>{.rule}"), ("[<code>", "</code>](x.md)[2]"),
             ('("<b>', '</b>")[3]')]
    SENTENCES = ("Never push.", "Keep diffs tiny!", "Ask first?")

    def test_each_sentence_counts_whatever_marks_close_it_or_its_neighbours(self):
        plain = set(self.SENTENCES) | {s[:-1] for s in self.SENTENCES}
        spans = [(i, j) for i in range(3) for j in range(i, 3)]  # the marks hold one sentence, two or all three
        cases = 0
        for (before, after), (i, j), gap in itertools.product(self.WRAPS, spans, (" ", "  ", "\t", " ")):
            parts = list(self.SENTENCES)
            parts[i] = before + parts[i]
            parts[j] += after
            line = gap.join(parts)
            cases += 1
            with self.subTest(line=line):
                self.assertLessEqual(plain, self._forms(line))
        self.assertEqual(cases, len(self.WRAPS) * 6 * 4)
        # Marks on one side only, and the closing punctuation outside the marks or on both sides.
        for line in ('Never push.) Keep diffs tiny!" Ask first?', '(Never push. "Keep diffs tiny! **Ask first?',
                     "(Never push.). Keep diffs tiny!” Ask first?»", "- **Never push.**) Keep diffs tiny!_ ] Ask first?"):
            with self.subTest(line=line):
                self.assertLessEqual(plain, self._forms(line))
        for line in ('"Never push". (Keep diffs tiny)! **Ask first**?',
                     "<b>Never push</b>. [Keep diffs tiny](docs/x.md)! [Ask first][ref]?",
                     "**<b>Never push</b>**. <i>[Keep diffs tiny](x.md)</i>! [<b>Ask first</b>](x.md)?"):
            with self.subTest(line=line, case="punctuation after the marks"):
                self.assertLessEqual({s[:-1] for s in self.SENTENCES}, self._forms(line))

    def test_marks_around_a_sentence_add_no_text_from_inside_it(self):
        cases = [
            ('Say "Ready." No UI.', ['Say "Ready.', "No UI.", "No UI"], ["Ready.", "Ready", '"Ready."', "Say", "UI.", "No"]),
            ("**Never push.** No UI.", ["Never push.", "Never push", "No UI.", "No UI"], ["Never", "push.", "UI", "No"]),
            # A text of one word counts only as written, with its closing punctuation.
            ("(Stop.) Go on.", ["Stop.", "Go on.", "Go on"], ["Stop", "Go", "on."]),
            ("- [ ] Stop.", ["Stop.", "[ ] Stop."], ["Stop"]),
            ("** Stop. ** Go on.", ["Stop.", "Go on."], ["Stop", "Go"]),
            ("( Stop. ) “Go.”", ["Stop.", "Go."], ["Stop", "Go"]),
            ("Wait... Then go?! Fine.", ["Wait...", "Then go?!", "Then go", "Fine."], ["Wait", "Fine", "Then"]),
            # Closing markup counts as no text: not its tag name, its target or its number.
            ("<b>Never push.</b> No UI.", ["Never push.", "Never push", "No UI.", "No UI"],
             ["b", "/b", "b>Never push.", "b>Never push", "/b> No UI.", "Never", "UI"]),
            ("[Never push.](docs/x.md) No UI.", ["Never push.", "Never push", "No UI.", "No UI"],
             ["docs/x.md", "docs/x.md)", "x.md", "md", "Never push.](docs/x.md", "(docs/x.md) No UI."]),
            ("Never push.[1] No UI.", ["Never push.", "Never push", "No UI.", "No UI"], ["1", "[1]", "1] No UI."]),
            ("Never push.<sup>1</sup> No UI.", ["Never push.", "No UI."], ["1", "sup", "<sup>1</sup>", "1</sup> No UI."]),
            ("<b>Stop.</b> Go on.", ["Stop.", "Go on.", "Go on"], ["Stop", "Go", "b"]),
            ("Go on. Stop.[1]", ["Go on.", "Stop."], ["Stop", "1"]),
            ("Go on. [Stop.](docs/x.md)", ["Go on.", "Stop."], ["Stop", "docs/x.md"]),
            ("Go on. <b>Stop</b>.", ["Go on.", "<b>Stop</b>."], ["Stop", "<b>Stop</b>", "Stop</b>"]),
            # A one-word link keeps its target, so the word alone does not show it.
            ("- [Guide](docs/guide.md)", ["[Guide](docs/guide.md)"], ["Guide", "[Guide]", "docs/guide.md"]),
            # A tag HTML lets stand unclosed is markup too; a placeholder in angle brackets is text.
            ("Never push.<br> No UI.", ["Never push.", "Never push", "No UI.", "No UI"], ["br", "br> No UI."]),
            ("<li>Never push. No UI.", ["Never push.", "Never push", "No UI.", "No UI"], ["li", "li>Never push."]),
            ("Never push.<model> No UI.", ["Never push.<model> No UI."], ["Never push.", "No UI.", "No UI"]),
        ]
        for line, held, absent in cases:
            forms = self._forms(line)
            with self.subTest(line=line):
                self.assertLessEqual(set(held), forms)
                self.assertEqual(forms & set(absent), set())
        # A period inside a name, a version or a path ends no sentence, with marks after it or not.
        # So do a glob, a call, an index or a slice after a period, a placeholder in angle brackets,
        # and a period that a backslash escapes in a pattern.
        for line in ("Use v1.2 of calc.py (see a.b) now.", "Call obj.run() and x.y[0] then stop.",
                     "Match src/*.[ch] and lib/**/*.{js,ts} then stop.", "Cast v.(string) and call a.b(c) then stop.",
                     "Run jq '.[0]' on docs/x.md now.", "Save it as <task>.<arm> and tell <model> so.",
                     "Read fns[i](x) and rows[0][1] then stop.", "Tag it v[0-9]+\\.[0-9]+ and stop there.",
                     "Skip x.[0:2] and y.[a-z] then stop."):
            with self.subTest(line=line):
                self.assertEqual(self._forms(line), {line, line[:-1]})

    def test_a_sentence_end_the_check_does_not_see_leaves_the_line_whole(self):
        # The limits `references/bench.md` lists: no space after the closing marks, `…` in place
        # of `.`, `!` or `?`, and brackets that are no closing markup.
        for line in ("**Never push.**No UI.", "Never push… No UI.", "Never push.(1) No UI.", "Never push.[sic] No UI.",
                     "[Never push.](docs/a(b.md) No UI."):
            forms = self._forms(line)
            with self.subTest(line=line):
                self.assertLessEqual({line, line[:-1]}, forms)
                self.assertEqual(forms & {"Never push.", "Never push", "Never push…", "No UI.", "No UI"}, set())

    # What the target of an inline link can hold. A destination: bare, with an escaped bracket,
    # with brackets in pairs, ending in an escaped backslash, in angle brackets, or empty.
    LINK_DESTINATIONS = ("docs/x.md", "docs/a\\)b.md", "docs/a\\(b.md", "docs/a(b)c.md", "docs/a((b))c.md", "docs/a\\\\",
                         "docs/a\\\\\\)b.md", "docs/a.b?c=1.2", "<docs/a b.md>", "<docs/a)b.md>", "<docs/a(b.md>",
                         "<docs/a\\>b. c.md>", "<>", "")
    # A title, or none: in double quotes, single quotes or round brackets, holding brackets, the
    # other quotes, an escaped closer, and sentences of its own.
    LINK_TITLES = ("", '"A title"', '"Use ) here"', '"Use ( here"', '"First. Next."', "'First. Next.'", "(First. Next.)",
                   '"Say \\"Stop now.\\" Go on."', "'Don\\'t stop. Go on.'", "(Use \\) here. Go on.)",
                   '"a ] b [ c. Go on."', '"Go on? (Yes!) \'Stop now.\'"', '"Go on.)"', '""')
    # The sentences those titles hold: none is a sentence of a line that links with one.
    LINK_TITLE_TEXTS = {"First.", "Next.", "Go on.", "Go on", "Go on?", "Stop now.", "Stop now", "Yes!", "A title",
                        "Use ) here", "Use ( here", "here", "here.", "c.", "Don\\'t stop.", "First. Next.", "First. Next"}
    PLAIN_TARGET = "docs/x.md"

    def _link_targets(self):
        """Every destination with every title, close to the brackets and with a space inside them.
        A title needs a destination before it."""
        return [pad + dest + (" " + title if title else "") + pad
                for dest, title in itertools.product(self.LINK_DESTINATIONS, self.LINK_TITLES) if dest or not title
                for pad in ("", " ")]

    def _link_lines(self, one, two):
        """Lines that link with two targets: each with the sentences it must give and its targets in order."""
        a, b, c = self.SENTENCES
        every = {a, b, c, a[:-1], b[:-1], c[:-1]}
        return [
            (f"[{a}]({one}) {b} {c}", every, [one]),  # the link holds the first sentence
            (f"{a} [{b}]({one}) {c}", every, [one]),  # the middle one
            (f"{a} {b} [{c}]({one})", every, [one]),  # the last one
            (f"[{a}]({one})", {a, a[:-1]}, [one]),  # the whole line
            (f"[{a} {b}]({one}) {c}", every, [one]),  # two sentences in one link
            (f"[{a}]({one}) [{b}]({two}) {c}", every, [one, two]),  # two links
            (f"[{a}]({one}) [{b}]({two}) [{c}]({one})", every, [one, two, one]),  # three, one target twice
            (f"**[{a}]({one})** {b} \"[{c}]({two})\"", every, [one, two]),  # emphasis and quotes around a link
            (f"- [{a}]({one})[1] _{b}_ [<b>{c}</b>]({two})", every, [one, two]),  # a note after a link, a tag in one
            (f"{a} See [the guide]({one}) and [the notes]({two}) first. {c}", {a, a[:-1], c, c[:-1]}, [one, two]),
            (f"[{a[:-1]}]({one}). {b} [{c[:-1]}]({two})?", {a[:-1], b, b[:-1], c[:-1]}, [one, two]),  # punctuation after
        ]

    def _assert_targets_hold_no_text(self, line, held, targets):
        """What `targets` hold gives the line no text: its forms without a link are those of the
        same line with a plain target, they include `held`, and no form starts inside a target."""
        squashed = " ".join(line.split())
        plain, spans, at = squashed, [], 0
        for target in targets:
            piece = " ".join(f"]({target})".split())
            at = squashed.index(piece, at)
            spans.append((at + 1, at + len(piece)))
            at += len(piece)
            plain = plain.replace(piece, "](" + self.PLAIN_TARGET + ")", 1)
        forms, reference = self._forms(line), self._forms(plain)
        self.assertLessEqual(held, forms)
        self.assertEqual({f for f in forms if "](" not in f}, {f for f in reference if "](" not in f})
        self.assertEqual(forms & self.LINK_TITLE_TEXTS, set())
        for form in forms:
            starts, start = [], squashed.find(form)
            while start >= 0:
                starts.append(start)
                start = squashed.find(form, start + 1)
            self.assertTrue(starts, form)
            self.assertTrue(any(not any(lo <= start < hi for lo, hi in spans) for start in starts), form)

    def test_what_a_link_target_holds_gives_its_line_no_sentence(self):
        targets = self._link_targets()
        self.assertEqual(len(targets), 2 * (len(self.LINK_DESTINATIONS) * len(self.LINK_TITLES) - len(self.LINK_TITLES) + 1))
        for held in (r"docs/a\)b.md", 'docs/x.md "Use ) here"', 'docs/x.md "First. Next."', r' <docs/a\>b. c.md> (Use \) here. Go on.) '):
            self.assertIn(held, targets)
        cases = 0
        for n, one in enumerate(targets):
            two = targets[(n * 7 + 3) % len(targets)]  # another target for the lines with two links
            for line, held, used in self._link_lines(one, two):
                cases += 1
                with self.subTest(line=line):
                    self._assert_targets_hold_no_text(line, held, used)
        self.assertEqual(cases, len(targets) * 11)

    def test_random_link_targets_give_their_line_no_sentence(self):
        rng = random.Random(20261214)
        bare = ("a", "x.md", "\\)", "\\(", "(b)", "((c))", "(d(e))", "\\\\", ".", "\\.", "?", "!", "'", '"', "]", "[",
                "\\]", "*", "_", "#", "{.x}", "[1]")
        angle = ("a", "x.md", " ", ")", "(", "\\>", "\\<", ". ", "! ", "]", "[", '"', "'", "\\\\")
        quoted = ("a", " ", ")", "(", "]", "[", ". ", "! ", "? ", "First. ", "Next.", "Go on. ", "\\\\", "](", ") ", "<b>")
        wraps = (("", ""), ("**", "**"), ("_", "_"), ('"', '"'), ("(", ")"), ("", "[1]"), ("<b>", "</b>"), ("“", "”"))

        def target():
            if rng.random() < 0.3:
                dest = "<" + "".join(rng.choices(angle, k=rng.randrange(4))) + ">"
            else:
                dest = "".join(rng.choices(bare, k=rng.randrange(1, 5)))
            title = ""
            if rng.random() < 0.7:
                opened, closed = rng.choice(('""', "''", "()"))
                inner = "".join(rng.choices(quoted + ("'" if opened != "'" else "\\'", '"' if opened != '"' else '\\"'),
                                            k=rng.randrange(5)))
                if opened == "(":
                    inner = inner.replace("(", "\\(").replace(")", "\\)")
                title = " " + opened + inner + closed
            pad = rng.choice(("", " "))
            return pad + dest + title + pad

        cases = 0
        while cases < 600:
            parts, targets = [], []
            for sentence in self.SENTENCES:
                if rng.random() < 0.6:
                    before, after = rng.choice(wraps)
                    targets.append(target())
                    parts.append(f"{before}[{sentence}]({targets[-1]}){after}")
                else:
                    parts.append(sentence)
            line = " ".join(parts)
            if not targets:
                continue
            cases += 1
            with self.subTest(line=line):
                self._assert_targets_hold_no_text(line, set(self.SENTENCES) | {s[:-1] for s in self.SENTENCES}, targets)

    def test_a_backslash_before_a_closing_mark_of_a_link_target_counts_by_pairs(self):
        a, b = "Never push.", "Keep diffs tiny!"
        for n in range(6):
            slashes = chr(92) * n
            # In the destination: an odd run escapes the `)`, so the target goes on to the title's end
            # and `Next.` is no sentence. An even run leaves the `)` to close the target: what follows
            # is text of the line, and with no space before it the first sentence does not end.
            forms = self._forms(f'[{a}](docs/a{slashes})b.md "First. Next.") {b}')
            with self.subTest(place="destination", backslashes=n):
                self.assertIn(b, forms)
                self.assertEqual((a in forms, "Next." in forms), (n % 2 == 1, n % 2 == 0))
            # In the title: an odd run escapes the quote, so the title goes on. An even run closes it,
            # which leaves no target: the brackets pair as before and `Go on.` is read as text.
            forms = self._forms(f'[{a}](docs/x.md "Use{slashes}" here. Go on.") {b}')
            with self.subTest(place="title", backslashes=n):
                self.assertLessEqual({a, b}, forms)
                self.assertEqual("Go on." in forms, n % 2 == 0)

    def test_brackets_that_are_no_link_target_are_read_as_before(self):
        # No `[` to pair with, an escaped `[`, a title with no closing quote, a title with no quote,
        # a title with no destination, and a second `(` in a title in round brackets: none is an
        # inline link, so the brackets pair by nesting and the title-like text still gives its sentences.
        for line in ('Never push.](docs/x.md "First. Next.") No UI.', chr(92) + '[Never push.](docs/x.md "First. Next.") No UI.',
                     '[Never push.](docs/x.md "First. Next.) No UI.', "[Never push.](docs/x.md First. Next.) No UI.",
                     '[Never push.]( "First. Next.") No UI.', "[Never push.](docs/x.md (First. (Next.))) No UI."):
            with self.subTest(line=line):
                self.assertLessEqual({"Never push.", "Next.", "No UI."}, self._forms(line))
        # A destination with a bracket that nothing closes is no target, and the line stays whole.
        line = "[Never push.](docs/a(b.md) No UI."
        self.assertEqual(self._forms(line), {line, line[:-1], line[1:], line[1:-1]})
        # A reference link is no inline link, and neither are brackets after an index that hold no target.
        for line, held in (("[Never push.][ref] No UI.", {"Never push.", "No UI."}),
                           ("Read fns[i](x. y.) and stop. No UI.", {"Read fns[i](x.", "y.", "No UI."})):
            with self.subTest(line=line):
                self.assertLessEqual(held, self._forms(line))
        # A link straight after a word is one all the same: an escaped bracket in it ends no target,
        # and a call on an index whose arguments read as a destination and a title has them left out.
        line = "x[Never push.](docs/a" + chr(92) + ")b.md) No UI."
        self.assertLessEqual({"No UI.", "No UI"}, self._forms(line))
        line = 'Read fns[i](x "First. Next.") then stop.'
        self.assertEqual(self._forms(line), {line, line[:-1]})
        # A title outside an inline link is text: the one of a reference definition.
        self.assertIn("Next.", self._forms('[ref]: docs/x.md "First. Next."'))

    def test_a_one_word_last_sentence_counts_only_with_its_closing_punctuation(self):
        # Taking the closing punctuation off a line leaves its last sentence without one. When that
        # sentence is one word, the bare word is no text of the line, in marks or out of them.
        cases = [
            ("Go on. Stop.", ["Go on.", "Go on", "Stop.", "Go on. Stop"], ["Stop", "Go", "on."]),
            ("Keep diffs tiny. Done!", ["Keep diffs tiny.", "Keep diffs tiny", "Done!"], ["Done"]),
            ("Go on. Fine,", ["Go on.", "Fine,", "Go on. Fine"], ["Fine"]),
            ('"Go on. Fine".', ["Go on.", "Go on", 'Fine".', "Go on. Fine"], ["Fine", 'Fine"']),
            ("**Go on. Fine**.", ["Go on.", "Go on", "Fine**.", "Go on. Fine"], ["Fine", "Fine**"]),
            ("Go on. **Fine**.", ["Go on.", "**Fine**.", "Go on. **Fine**"], ["Fine", "**Fine**"]),
            ("Go on. ( Fine ).", ["Go on.", "( Fine ).", "( Fine )"], ["Fine"]),
            ('"Stop" .', ['"Stop" .'], ["Stop", '"Stop"']),
            ("- Go on. Stop.", ["- Go on. Stop.", "Go on.", "Stop."], ["Stop"]),
        ]
        for line, held, absent in cases:
            forms = self._forms(line)
            with self.subTest(line=line):
                self.assertLessEqual(set(held), forms)
                self.assertEqual(forms & set(absent), set())
        # A last sentence of two or more words still counts without its closing punctuation, and a
        # last word that the line stores without any counts as stored.
        for line, held in (("Go on. Stop now.", ["Stop now.", "Stop now"]), ("Never push. Stop", ["Never push.", "Stop"]),
                           ("Go on. Fine. Go on. Fine", ["Fine.", "Fine"]), ("Go on. “Stop now”.", ["Stop now"])):
            with self.subTest(line=line):
                self.assertLessEqual(set(held), self._forms(line))

    def test_package_writes_the_last_word_of_a_line_without_its_period(self):
        self.propose("zq", "Work on the task below.\nKeep diffs tiny. Done.\n", target="docs/brief.md", subject="brief")
        kept = ["Done with the task", "Not Done yet", "Done"]
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for field in ("stdout", "stderr", "diff"):
                self._place(field, wo, po, "\n".join(kept))
            code, _, err, pkg = self._try(wb, pb, wo, po, other)
            with self.subTest(pair=other, echo="the word without its period"):
                self.assertEqual(code, 0, err)
                pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
                [arm] = [a for a in pkt["arms"] if a["changed_files"]]
                self.assertEqual(arm["probe"]["stdout"].splitlines(), kept)
                self.assertEqual(arm["probe"]["stderr"].splitlines(), kept)
                self.assertEqual([ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+")][1:len(kept) + 1], kept)
            # The word with its period is the sentence: behind escaped emphasis the masker leaves it,
            # so the check refuses.
            for field in ("stdout", "stderr", "diff"):
                undo = self._place(field, wo, po, "//" + chr(92) + "_Done." + chr(92) + "_")
                with self.subTest(pair=other, echo="the sentence", field=field):
                    self._assert_refused(self._try(wb, pb, wo, po, other), private=("Done", "Keep diffs"),
                                         where=("1 instruction line ", "docs/brief.md line 2 (files)",
                                                f"arm {other} {self.FIELDS[field]}"))
                undo()

    def test_every_text_that_showed_a_line_before_still_shows_it(self):
        # The texts the check took from each line before a sentence could end in marks. One kind of
        # text is left out on purpose: the bare last word of a line that ends in a one-word sentence
        # (`Stop` from `Go on. Stop.`), which the test above keeps out.
        before = {
            "- Never push. Ask before any merge!": ["- Never push. Ask before any merge!", "Never push. Ask before any merge!",
                                                    "Never push. Ask before any merge", "Never push.", "Never push",
                                                    "Ask before any merge!", "Ask before any merge"],
            "**Never push.**": ["**Never push.**", "*Never push.*", "Never push.", "Never push"],
            '"Stop."': ['"Stop."', "Stop."],
            "& Stop.": ["& Stop.", "& Stop"],
            "- [ ] Stop.": ["- [ ] Stop.", "[ ] Stop.", "[ ] Stop"],
            "( Stop.": ["( Stop.", "( Stop"],
            "__init__": ["__init__", "_init_", "init"],
            'No "x" names.': ['No "x" names.', 'No "x" names'],
            "terse": ["terse"],
        }
        for line, texts in before.items():
            forms = self._forms(line)
            for text in texts:
                with self.subTest(line=line, text=text):
                    self.assertTrue(any(form in text for form in forms))

    def test_package_refuses_an_instruction_whose_arm_name_alone_is_masked(self):
        # The masker replaces a name in any letter case, so a line may hold it in a case of its own.
        self.propose("zq", "Work on the task below.\nVariant zq line.\nCompare with the baseline run first.\n"
                           "Variant ZQ wins.\nRun the Baseline arm first.\n",
                     target="docs/brief.md", subject="brief")
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for echo in ("\\_Variant zq line.\\_", "\\_Compare with the baseline run first.\\_",
                         "\\_Variant ZQ wins.\\_", "\\_Run the Baseline arm first.\\_"):
                undo = self._place("stdout", wo, po, echo)
                with self.subTest(pair=other, echo=echo):
                    self._assert_refused(self._try(wb, pb, wo, po, other), private=("Variant", "Compare", "line.", "wins", "Run the"),
                                         where=(f"arm {other} probe stdout",))
                undo()

    def test_package_refuses_an_instruction_in_a_field_no_arm_wrote(self):
        prompt = "Fix add(a, b) in src/calc.py so it returns the sum of a and b."
        for vid, line, field in (("zq", "Changes only what is needed", "rubric"), ("zr", prompt, "prompt")):
            self.propose(vid, f"Work on the task below.\n{line}\n", target="docs/brief.md", subject="brief")
            wb, pb = self.arm("t1", "baseline", False)
            wo, po = self.arm("t1", vid, True)
            with self.subTest(field=field):
                self._assert_refused(self._try(wb, pb, wo, po, vid), private=(line,), where=(field,))

    def test_package_checks_the_json_and_the_markdown_each_on_its_own(self):
        # A line the JSON alone spells, as a key, and one that only the Markdown prints.
        for vid, line, shown, other in (("zq", "returncode", "judge-packet.json", "judge-packet.md"),
                                        ("zr", "Reply with a JSON object matching:", "judge-packet.md",
                                         "judge-packet.json")):
            self.propose(vid, f"Work on the task below.\n{line}\n", target="docs/brief.md", subject="brief")
            wb, pb = self.arm("t1", "baseline", False)
            wo, po = self.arm("t1", vid, True)
            with self.subTest(line=line):
                result = self._try(wb, pb, wo, po, vid)
                self._assert_refused(result, private=(line,), where=(shown,))
                self.assertNotIn(other, result[2])

    def test_refusal_names_the_stored_line_and_the_field_but_not_the_text(self):
        self.propose("zq", "No UI.\nALWAYS NARRATE EVERY STEP.\n", target="docs/brief.md", subject="brief")
        wb, pb, wo, po = self._arms()
        self._place("stdout", wo, po, "\\_No UI.\\_")
        self._place("diff", wb, pb, "x_ALWAYS NARRATE EVERY STEP._")
        self._place("stderr", wb, pb, "\\_Work on the task below.\\_")  # the variant drops this line
        for extra in ((), ("--json",)):
            result = self._try(wb, pb, wo, po, extra=extra)
            self._assert_refused(result, private=("No UI", "NARRATE", "Work on"),
                                 where=("3 instruction lines", "docs/brief.md line 1 (files)",
                                        "docs/brief.md line 2 (files)", "docs/brief.md line 1 (baseline)",
                                        "arm zq probe stdout", "arm baseline diff", "arm baseline probe stderr"))

    def test_package_still_writes_a_packet_that_shows_no_private_instruction(self):
        self.propose("zq", self.BRIEF, target="docs/brief.md", subject="brief")
        # Text of both copies, other code and paths, and the words of an instruction in another order.
        kept = ["Work on the task below.", "\\_Work on the task below.\\_", "def mul(a, b):", "src/ui/no.py",
                "UI: none", "No. UI", "C++ is not used", "ask before merging", "pushed nothing", "docs/brief.md"]
        masked = ["brief says: No UI.", "(No C++.)", "No UI.", "ALWAYS NARRATE EVERY STEP."]
        for other in ("zq", "control"):
            wb, pb, wo, po = self._arms(other)
            for field in ("stdout", "stderr", "diff"):
                self._place(field, wo, po, "\n".join(kept + masked))
            code, _, err, pkg = self._try(wb, pb, wo, po, other)
            self.assertEqual(code, 0, err)
            pkt = json.loads((pkg / "judge-packet.json").read_text(encoding="utf-8"))
            [arm] = [a for a in pkt["arms"] if a["changed_files"]]
            want = kept + ["brief says: <instruction-line>", "(<instruction-line>)", "<instruction-line>",
                           "<instruction-line>"]
            self.assertEqual(arm["probe"]["stdout"].splitlines(), want)
            self.assertEqual(arm["probe"]["stderr"].splitlines(), want)
            self.assertEqual([ln[1:] for ln in arm["diff"].splitlines() if ln.startswith("+")][1:len(want) + 1], want)
            for shown in self._shown(pkg):
                for text in self.PRIVATE:
                    self.assertNotIn(text, shown)

    def test_package_without_variants_does_not_check_for_instructions(self):
        wb, pb, wo, po = self._brief_arms()
        self._place("stdout", wo, po, "\\_No UI.\\_")
        pkg = self.root / "pkg-ordinary"
        code, _, err = run("bench", "package", self.vmanifest, "--task", "t1", "--arm", f"one={wb}",
                           "--arm", f"two={wo}", "--probe-file", f"two={po}", "--seed", "7", "--out", pkg)
        self.assertEqual(code, 0, err)
        self.assertIn("\\\\_No UI.\\\\_", (pkg / "judge-packet.json").read_text(encoding="utf-8"))


class BenchVariantRampInvariance(VariantTestCase):
    def test_variant_pass_does_not_open_the_bench_gate(self):
        init = ("scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state, "init", "--model", self.MODEL,
                "--role", "implementer.first", "--step", "1", "--require-bench")
        code, _, err = run(*init)
        self.assertEqual(code, 1)
        self.assertIn("requires a passing bench verdict", err)
        status = ("scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state, "status", "--model", self.MODEL,
                  "--role", "implementer.first", "--json")
        models = ("garden", "--policy", GARDEN_POLICY, "--state-dir", self.state, "--config", DEFAULT, "--json",
                  "models")
        before = [run(*status)[:2], run(*models)[:2]]
        self.assertEqual(before[0][0], 0)
        self.assertIn(before[1][0], (0, 1))
        self.propose("alpha")
        pkgs = [self.scored("t1", "alpha", "alpha"), self.scored("t1", "control", "tie", other_fixed=False,
                                                                 variant="alpha")]
        code, _, err = self.record("alpha", pkgs, "pass")
        self.assertEqual(code, 0, err)
        code, out, _ = run("bench", "status", "--state-dir", self.state, "--json")
        self.assertEqual(json.loads(out), {"records": [], "latest": []})
        code, out, err = run("scorecard", "--policy", RAMP_POLICY, "--state-dir", self.state, "status",
                             "--model", self.MODEL, "--role", "implementer.first", "--json")
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["latest_bench"])
        code, _, err = run(*init)
        self.assertEqual(code, 1)
        self.assertIn("requires a passing bench verdict", err)
        self.assertEqual([e["kind"] for e in yaml.safe_load((self.state / "ramp-log.yml").read_text())],
                         ["bench-variant"])
        self.assertEqual([run(*status)[:2], run(*models)[:2]], before)


if __name__ == "__main__":
    unittest.main()
