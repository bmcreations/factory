"""Tests for `factory trace`."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from .helpers import DEFAULT, run


def _write_run(tmp: Path, events: list[dict], cfg: Path | None = None) -> Path:
    run_file = tmp / "run.jsonl"
    if cfg is not None:
        digest = hashlib.sha256(cfg.read_bytes()).hexdigest()
        events[0] = {**events[0], "factory_sha256": digest}
    run_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return run_file


def _base_events() -> list[dict]:
    return [
        {
            "seq": 1,
            "ts": "2026-06-01T10:00:00Z",
            "event": "start",
            "log_version": 2,
            "project": "acme",
            "ask": "feature",
            "facts": {"ui_change": True},
            "platforms": ["alpha", "beta"],
            "factory_sha256": "0" * 64,
        },
        {
            "seq": 2,
            "ts": "2026-06-01T10:00:05Z",
            "event": "external",
            "topic": "request.received",
            "status": "info",
            "payload": {"at": "2026-06-01T09:58:00Z"},
        },
        {
            "seq": 3,
            "ts": "2026-06-01T10:00:06Z",
            "event": "external",
            "topic": "orchestrator.dispatched",
            "status": "info",
            "payload": {"at": "2026-06-01T09:59:30Z"},
        },
        {
            "seq": 4,
            "ts": "2026-06-01T10:00:10Z",
            "event": "stage",
            "stage": "spec",
            "result": "started",
        },
        {
            "seq": 5,
            "ts": "2026-06-01T10:02:10Z",
            "event": "stage",
            "stage": "spec",
            "result": "passed",
        },
        {
            "seq": 6,
            "ts": "2026-06-01T10:02:15Z",
            "event": "gate",
            "gate": "spec-approval",
            "outcome": "raised",
        },
        {
            "seq": 7,
            "ts": "2026-06-01T10:12:15Z",
            "event": "gate",
            "gate": "spec-approval",
            "outcome": "approved",
        },
        {
            "seq": 8,
            "ts": "2026-06-01T10:12:20Z",
            "event": "units",
            "units": [
                {"id": "impl-alpha", "stage": "implement", "needs": [], "scope": ["alpha/**"]},
                {"id": "impl-beta", "stage": "implement", "needs": [], "scope": ["beta/**"]},
            ],
        },
        {
            "seq": 9,
            "ts": "2026-06-01T10:12:22Z",
            "event": "external",
            "topic": "worker.bound",
            "key": "impl-alpha",
            "status": "info",
            "payload": {
                "parent": "orchestrator",
                "stage": "implement",
                "model": "model-a",
                "effort": "high",
                "thread_url": "t3-thread://demo/alpha",
            },
        },
        {
            "seq": 10,
            "ts": "2026-06-01T10:12:25Z",
            "event": "external",
            "topic": "env.setup",
            "key": "impl-alpha",
            "status": "ok",
            "payload": {"phase": "worktree", "label": "Worktree checkout", "duration_ms": 12400},
        },
        {
            "seq": 11,
            "ts": "2026-06-01T10:12:30Z",
            "event": "stage",
            "stage": "implement",
            "unit": "impl-alpha",
            "result": "started",
        },
        {
            "seq": 12,
            "ts": "2026-06-01T10:12:35Z",
            "event": "stage",
            "stage": "implement",
            "unit": "impl-beta",
            "result": "started",
        },
        {
            "seq": 13,
            "ts": "2026-06-01T10:16:30Z",
            "event": "stage",
            "stage": "implement",
            "unit": "impl-alpha",
            "result": "passed",
        },
        {
            "seq": 14,
            "ts": "2026-06-01T10:17:00Z",
            "event": "stage",
            "stage": "implement",
            "unit": "impl-beta",
            "result": "failed",
            "verdict": "test-fail",
            "reason": "unit suite failed on widget spec",
            "evidence": "sha256:" + "a" * 64,
        },
        {
            "seq": 15,
            "ts": "2026-06-01T10:17:10Z",
            "event": "stage",
            "stage": "implement",
            "unit": "impl-beta",
            "result": "started",
        },
        {
            "seq": 16,
            "ts": "2026-06-01T10:19:10Z",
            "event": "stage",
            "stage": "implement",
            "unit": "impl-beta",
            "result": "passed",
        },
        {
            "seq": 17,
            "ts": "2026-06-01T10:19:20Z",
            "event": "external",
            "topic": "automation.event",
            "key": "ci-check",
            "status": "passed",
            "payload": {"kind": "ci", "label": "CI green (#42)"},
        },
    ]


class TraceTests(unittest.TestCase):
    def test_text_and_json_output(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            run_file = _write_run(tmp, _base_events())

            code, out, err = run("trace", "--run", str(run_file))
            self.assertEqual(code, 0, err)
            self.assertIn("trace: acme /", out)
            self.assertIn("impl-alpha", out)
            self.assertIn("impl-beta", out)
            self.assertIn("pre-start: 2m", out)

            code, out, err = run("trace", "--run", str(run_file), "--json")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["trace_version"], 1)
            lane_ids = [l["id"] for l in payload["lanes"]]
            self.assertEqual(lane_ids, ["owner", "automations", "orchestrator", "impl-alpha", "impl-beta"])

            alpha_lane = next(l for l in payload["lanes"] if l["id"] == "impl-alpha")
            self.assertEqual(alpha_lane["model"], "model-a")
            self.assertEqual(alpha_lane["effort"], "high")
            self.assertEqual(alpha_lane["thread_url"], "t3-thread://demo/alpha")
            self.assertEqual(len(alpha_lane["setup_phases"]), 1)
            self.assertEqual(alpha_lane["setup_phases"][0]["duration_s"], 12.4)

            # Owner gate wait (10m) should be detected as a gap >= 3m
            self.assertGreaterEqual(len(payload["gaps"]), 1)
            self.assertEqual(payload["run"]["owner_wait_s"], 600)

            # Retry attempt count on impl-beta
            beta_spans = [s for s in payload["spans"] if s["lane"] == "impl-beta"]
            self.assertEqual(len(beta_spans), 2)
            self.assertEqual(beta_spans[0]["status"], "failed")
            self.assertEqual(beta_spans[0]["attempt"], 1)
            self.assertEqual(beta_spans[1]["status"], "passed")
            self.assertEqual(beta_spans[1]["attempt"], 2)

            # Handoff edges connect orchestrator <-> workers
            edge_pairs = {(e["from_lane"], e["to_lane"], e["kind"]) for e in payload["edges"]}
            self.assertIn(("orchestrator", "impl-alpha", "spawn"), edge_pairs)
            self.assertIn(("impl-alpha", "orchestrator", "return"), edge_pairs)
            self.assertIn(("owner", "orchestrator", "gate"), edge_pairs)

    def test_html_output_and_script_escaping(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            evs = _base_events()
            evs[-1]["payload"]["label"] = "CI </script><script>alert(1)</script>"
            run_file = _write_run(tmp, evs)
            html_out = tmp / "trace.html"

            code, out, err = run("trace", "--run", str(run_file), "--html", str(html_out))
            self.assertEqual(code, 0, err)
            self.assertIn("trace: wrote", out)
            html = html_out.read_text(encoding="utf-8")
            self.assertIn("<!DOCTYPE html>", html)
            self.assertNotIn("__TRACE_DATA_JSON__", html)
            self.assertNotIn("</script><script>alert(1)", html)
            self.assertIn("<\\/script>", html)

            # stdout mode via --html -
            code, out, err = run("trace", "--run", str(run_file), "--html", "-")
            self.assertEqual(code, 0, err)
            self.assertTrue(out.startswith("<!DOCTYPE html>"))

    def test_links_and_telemetry_attachment(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            run_file = _write_run(tmp, _base_events())
            links = tmp / "links.json"
            links.write_text(json.dumps({
                "workers": [
                    {
                        "worker": "impl-beta",
                        "model": "model-b",
                        "effort": "medium",
                        "thread_url": "t3-thread://demo/beta",
                    }
                ]
            }), encoding="utf-8")
            tele = tmp / "tele.json"
            tele.write_text(json.dumps({
                "tool_telemetry": {
                    "digest": {
                        "by_worker": {
                            "impl-beta": {"actions": 19, "errors": 2, "duration_ms": 42000}
                        }
                    }
                }
            }), encoding="utf-8")

            code, out, err = run(
                "trace", "--run", str(run_file), "--links", str(links), "--telemetry", str(tele), "--json"
            )
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            beta = next(l for l in payload["lanes"] if l["id"] == "impl-beta")
            self.assertEqual(beta["model"], "model-b")
            self.assertEqual(beta["thread_url"], "t3-thread://demo/beta")
            self.assertEqual(beta["tool_stats"]["actions"], 19)

    def test_with_pinned_config_replays_timing(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cfg = tmp / "factory.yml"
            cfg.write_bytes(DEFAULT.read_bytes())
            evs = [
                {
                    "seq": 1,
                    "ts": "2026-06-01T10:00:00Z",
                    "event": "start",
                    "log_version": 2,
                    "project": "example",
                    "ask": "plan-or-spec",
                    "facts": {},
                    "platforms": [],
                    "factory_sha256": "0" * 64,
                },
                {"seq": 2, "ts": "2026-06-01T10:00:10Z", "event": "stage", "stage": "spec", "result": "started"},
                {"seq": 3, "ts": "2026-06-01T10:01:10Z", "event": "stage", "stage": "spec", "result": "passed"},
            ]
            run_file = _write_run(tmp, evs, cfg=cfg)
            code, out, err = run("trace", "--run", str(run_file), "--config", str(cfg), "--json")
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertIsNotNone(payload["run"]["timing"])
            self.assertEqual(payload["run"]["timing"]["stage_duration_s"]["spec"], 60)
            self.assertTrue(payload["run"]["open"])

    def test_exit_codes_on_bad_inputs(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Missing file -> exit 2
            code, _, _ = run("trace", "--run", str(tmp / "missing.jsonl"))
            self.assertEqual(code, 2)

            # Unsupported log_version -> exit 3
            bad_ver = tmp / "badver.jsonl"
            bad_ver.write_text(json.dumps({
                "seq": 1, "ts": "2026-06-01T10:00:00Z", "event": "start",
                "log_version": 99, "project": "acme", "ask": "feature",
                "facts": {}, "platforms": [], "factory_sha256": "0" * 64,
            }) + "\n", encoding="utf-8")
            code, _, _ = run("trace", "--run", str(bad_ver))
            self.assertEqual(code, 3)

            # --html pointing at a directory -> exit 2
            run_file = _write_run(tmp, _base_events())
            code, _, _ = run("trace", "--run", str(run_file), "--html", str(tmp))
            self.assertEqual(code, 2)

    def test_mcp_factory_events_trace_tool(self):
        import importlib.util
        import sys

        mod_path = Path(__file__).resolve().parent.parent / "mcp" / "events.py"
        spec = importlib.util.spec_from_file_location("factory_mcp_events", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        srv = mod.FactoryEventsServer(python_bin=sys.executable)
        tools_res = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        names = [t["name"] for t in tools_res["result"]["tools"]]
        self.assertIn("factory_events_trace", names)

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            run_file = _write_run(tmp, _base_events())
            html_out = tmp / "mcp-trace.html"
            call_res = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "factory_events_trace",
                    "arguments": {"run": str(run_file), "html": str(html_out)},
                },
            })
            payload = json.loads(call_res["result"]["content"][0]["text"])
            self.assertEqual(payload["trace_version"], 1)
            self.assertEqual(payload["htmlPath"], str(html_out))
            self.assertTrue(html_out.is_file())


if __name__ == "__main__":
    unittest.main()
