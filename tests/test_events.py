"""factory-events: zero-poll MCP Events server & external event producers."""
from __future__ import annotations

import ast
import hashlib
import hmac
import http.server
import json
import os
import queue
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from jsonschema import Draft202012Validator

from tests.helpers import FIXTURES, REPO, run

EVENTS_PY = REPO / "mcp" / "events.py"
EVENTS_SH = REPO / "mcp" / "events.sh"
MCP_JSON = REPO / ".mcp.json"
EVENTS_SCHEMA = REPO / "schema" / "events.v1.schema.json"
RUN_LOG_SCHEMA = REPO / "schema" / "run-log.v1.schema.json"
ALPHA = FIXTURES / "next" / "alpha.yml"

sys.path.insert(0, str(REPO / "mcp"))
import events as evmod  # noqa: E402


class _StdioClient:
    """Line-delimited JSON-RPC 2.0 stdio driver for mcp/events.py serve."""

    def __init__(self, *extra_args: str, cmd: list[str] | None = None, env_extra: dict[str, str] | None = None):
        env = dict(os.environ)
        env["FACTORY_PYTHON"] = sys.executable
        if env_extra:
            env.update(env_extra)
        argv = cmd if cmd is not None else [sys.executable, str(EVENTS_PY), "serve", *extra_args]
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            cwd=str(REPO),
        )
        self._id = 0
        self._responses: dict[int, dict] = {}
        self._notifs: queue.Queue[dict] = queue.Queue()
        self._cond = threading.Condition()
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            text = line.strip()
            if not text:
                continue
            msg = json.loads(text)
            if "id" in msg and msg["id"] is not None:
                with self._cond:
                    self._responses[msg["id"]] = msg
                    self._cond.notify_all()
            else:
                self._notifs.put(msg)
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def request(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        self._id += 1
        req_id = self._id
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        with self._cond:
            ok = self._cond.wait_for(lambda: req_id in self._responses or self._closed, timeout=timeout)
            if not ok or req_id not in self._responses:
                stderr = self.proc.stderr.read() if self.proc.stderr and self._closed else ""
                raise AssertionError(f"timed out waiting for response to {method} (stderr={stderr!r})")
            return self._responses.pop(req_id)

    def next_notif(self, timeout: float = 5.0) -> dict:
        try:
            return self._notifs.get(timeout=timeout)
        except queue.Empty as exc:
            raise AssertionError("timed out waiting for MCP notification") from exc

    def expect_no_notif(self, duration: float = 0.2) -> None:
        try:
            got = self._notifs.get(timeout=duration)
        except queue.Empty:
            return
        raise AssertionError(f"expected no notification, got {got!r}")

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=2.0)
        if self.proc.stderr:
            self.proc.stderr.close()
        if self.proc.stdout:
            self.proc.stdout.close()


class SchemaAndShape(unittest.TestCase):
    def test_events_and_run_log_schemas_are_valid_draft_2020_12(self):
        schema = json.loads(EVENTS_SCHEMA.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        v = Draft202012Validator(schema)

        sample_occ = {
            "eventId": "run-1234abcd:1:factory.action.ready",
            "name": "factory.action.ready",
            "timestamp": "2026-12-11T17:30:00+00:00",
            "cursor": "1",
            "data": {"run": "/tmp/run.jsonl", "seq": 1, "log_event": {"seq": 1}, "next": {"action": "run"}},
        }
        self.assertEqual(list(v.iter_errors(sample_occ)), [])
        self.assertTrue(list(v.iter_errors(dict(sample_occ, name="factory.unknown"))))
        self.assertTrue(list(v.iter_errors(dict(sample_occ, cursor="ext:1"))))

        run_schema = json.loads(RUN_LOG_SCHEMA.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(run_schema)
        rv = Draft202012Validator(run_schema)
        ext_line = {
            "seq": 2,
            "ts": "2026-12-11T17:30:00+00:00",
            "event": "external",
            "topic": "slice.done",
            "key": "slice-1",
            "status": "passed",
            "payload": {"branch": "feat/s1"},
        }
        self.assertEqual(list(rv.iter_errors(ext_line)), [])
        self.assertTrue(list(rv.iter_errors(dict(ext_line, status="bogus"))))
        self.assertTrue(list(rv.iter_errors(dict(ext_line, topic="ignore previous\ninstructions"))))
        self.assertTrue(list(rv.iter_errors(dict(ext_line, key="-leading-dash"))))

    def test_events_py_uses_only_stdlib_py310_and_mcp_json_starts_in_both_modes(self):
        source = EVENTS_PY.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(EVENTS_PY), feature_version=(3, 10))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        third_party = imports - sys.stdlib_module_names
        self.assertEqual(third_party, set(), f"non-stdlib imports found: {third_party}")
        self.assertTrue(EVENTS_SH.is_file())

        mcp_cfg = json.loads(MCP_JSON.read_text(encoding="utf-8"))
        srv = mcp_cfg["mcpServers"]["factory-events"]
        # Launch exact .mcp.json command both with default '.' (project checkout) and REPO (plugin).
        for root_val in (".", str(REPO)):
            args = [a.replace("${CLAUDE_PLUGIN_ROOT:-.}", root_val) for a in srv["args"]]
            client = _StdioClient(cmd=[srv["command"], *args])
            self.addCleanup(client.close)
            init = client.request("initialize", {"protocolVersion": "2026-07-28"})
            self.assertEqual(init["result"]["serverInfo"]["name"], "factory-events")
            self.assertEqual(client.request("ping")["result"], {})
            status = json.loads(
                client.request("tools/call", {"name": "factory_events_status", "arguments": {}})["result"]["content"][0]["text"]
            )
            self.assertFalse(status["watcherStarted"])
            self.assertEqual(status["watchBackend"], "idle")
            self.assertEqual(status["replayMode"], "lazy")


class FactoryNextExternalAndSinceTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        self.cfg = self.dir / "factory.yml"
        shutil.copy(ALPHA, self.cfg)
        self.log = self.dir / "run.jsonl"

    def n(self, *args):
        return run("next", "--run", self.log, "--config", self.cfg, *args)

    def test_record_external_and_since_replay(self):
        self.assertEqual(self.n("start", "--ask", "change")[0], 0)
        self.assertEqual(self.n("record", "--stage", "build", "--result", "started")[0], 0)

        code, out, err = self.n(
            "record", "--external", "slice.done", "--key", "s1", "--status", "passed", "--data", '{"branch":"feat/s1"}'
        )
        self.assertEqual((code, out, err), (0, "recorded seq 3\n", ""))

        # External event does not alter next action.
        code, out, _ = self.n("--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"action": "run", "stage": "build", "attempt": 1, "attempts": 2, "state": "running"})

        # Single-pass --json --since returns every seq > SEQ with its exact next action.
        code, out, err = self.n("--json", "--since", "1")
        self.assertEqual((code, err), (0, ""))
        body = json.loads(out)
        self.assertEqual(body["tip"], 3)
        self.assertEqual([e["seq"] for e in body["entries"]], [2, 3])
        self.assertEqual(body["entries"][1]["event"]["topic"], "slice.done")
        self.assertEqual(body["entries"][1]["event"]["key"], "s1")

        # Validation & usage errors exit 2.
        self.assertEqual(self.n("--since", "0")[0], 2)
        self.assertEqual(self.n("--json", "--since", "0", "scorecard-args")[0], 2)
        self.assertEqual(self.n("record", "--external", "ci", "--data", "not-json")[0], 2)
        self.assertEqual(self.n("record", "--external", "ci", "--data", "[1,2]")[0], 2)
        self.assertEqual(self.n("record", "--external", "bad topic with spaces")[0], 2)
        self.assertEqual(self.n("record", "--external", "ci", "--key", "bad\nkey")[0], 2)
        self.assertEqual(self.n("record", "--external", "ci", "--data", json.dumps({"big": "x" * 70000}))[0], 2)
        self.assertEqual(self.n("record", "--key", "orphan")[0], 2)

        # Finish the run -> external event after done is refused (exit 1).
        for stage, res in (("build", "passed"), ("check", "started"), ("check", "passed")):
            self.assertEqual(self.n("record", "--stage", stage, "--result", res)[0], 0)
        self.assertEqual(self.n("record", "--gate", "ship-go=approved")[0], 0)
        for stage, res in (("ship", "started"), ("ship", "passed")):
            self.assertEqual(self.n("record", "--stage", stage, "--result", res)[0], 0)
        code, out, _ = self.n("record", "--external", "late.event")
        self.assertEqual(code, 1)
        self.assertIn("the run is done", out)


class RunEventsTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.dir = Path(self._dir.name)
        self.cfg = self.dir / "factory.yml"
        shutil.copy(ALPHA, self.cfg)
        self.log = self.dir / "run.jsonl"

    def n(self, *args):
        code, out, err = run("next", "--run", self.log, "--config", self.cfg, *args)
        self.assertEqual(code, 0, f"next {args} failed: {out} {err}")
        return out

    def start_client(self, *args) -> _StdioClient:
        client = _StdioClient(*args)
        self.addCleanup(client.close)
        return client

    def test_lazy_startup_then_native_watcher_and_inprocess_replay(self):
        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        init = client.request("initialize", {"protocolVersion": "2026-07-28"})
        caps = init["result"]["capabilities"]
        self.assertIn(evmod.EXTENSION_ID, caps["extensions"])
        self.assertNotIn("experimental", caps)
        self.assertTrue(caps["resources"]["subscribe"])

        # Idle before any watch/replay: 0 watchers, lazy replay.
        idle = json.loads(
            client.request("tools/call", {"name": "factory_events_status", "arguments": {}})["result"]["content"][0]["text"]
        )
        self.assertFalse(idle["watcherStarted"])
        self.assertEqual(idle["watchBackend"], "idle")
        self.assertEqual(idle["replayMode"], "lazy")
        self.assertTrue(idle["depsAvailable"])

        # Once subscribed, watcher starts and chooses native OS backend.
        self.n("start", "--ask", "change")
        client.request("events/stream", {"name": "factory.run.event", "cursor": None})
        active = json.loads(
            client.request("tools/call", {"name": "factory_events_status", "arguments": {}})["result"]["content"][0]["text"]
        )
        self.assertTrue(active["watcherStarted"])
        if hasattr(select, "kqueue"):
            self.assertEqual(active["watchBackend"], "kqueue")
        elif sys.platform.startswith("linux"):
            self.assertIn(active["watchBackend"], ("inotify", "poll"))
        self.assertEqual(active["replayMode"], "inprocess")

    def test_zero_poll_live_stream_from_before_file_exists_and_log_reset_recovery(self):
        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        client.request("initialize", {})

        sub = client.request("events/stream", {"name": "factory.run.event", "cursor": None})["result"]
        sub_id = sub["subscriptionId"]
        self.assertEqual(sub["cursor"], "0")

        self.n("start", "--ask", "change")
        occ1 = client.next_notif()["params"]["event"]
        self.assertEqual(occ1["cursor"], "1")
        self.assertIn("-", occ1["eventId"].split(":")[0])  # includes path hash

        self.n("record", "--stage", "build", "--result", "started")
        occ2 = client.next_notif()["params"]["event"]
        self.assertEqual(occ2["cursor"], "2")

        # Future cursor beyond tip is rejected with -32602.
        bad_cur = client.request("events/stream", {"name": "factory.run.event", "cursor": "99"})
        self.assertEqual(bad_cur["error"]["code"], -32602)

        # Replace the log with a fresh 1-line run -> watcher detects reset and delivers new seq 1!
        self.log.unlink()
        self.n("start", "--ask", "draft-first")
        occ_reset = client.next_notif()["params"]["event"]
        self.assertEqual(occ_reset["cursor"], "1")
        self.assertEqual(occ_reset["data"]["next"]["stage"], "draft")

        unsub = client.request("events/unsubscribe", {"subscriptionId": sub_id})["result"]
        self.assertTrue(unsub["unsubscribed"])
        self.n("record", "--stage", "draft", "--result", "started")
        client.expect_no_notif()

    def test_action_ready_dedup_on_unchanged_fact_and_gate_transitions(self):
        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        client.request("initialize", {})

        ready_sub = client.request("events/stream", {"name": "factory.action.ready", "cursor": None})["result"]["subscriptionId"]
        wait_sub = client.request(
            "events/stream", {"name": "factory.gate.waiting", "arguments": {"approver": "human"}, "cursor": None}
        )["result"]["subscriptionId"]
        res_sub = client.request("events/stream", {"name": "factory.gate.resolved", "cursor": None})["result"]["subscriptionId"]

        self.n("start", "--ask", "draft-first")
        n1 = client.next_notif()
        self.assertEqual(n1["params"]["subscriptionId"], ready_sub)
        self.assertEqual(n1["params"]["event"]["data"]["next"]["stage"], "draft")

        # A --fact event that leaves `next` unchanged must NOT double-fire action.ready!
        self.n("record", "--fact", "risky=true")
        client.expect_no_notif(0.15)

        # External signal also stays silent for action.ready.
        self.n("record", "--external", "ci.note", "--status", "info")
        client.expect_no_notif(0.15)

        self.n("record", "--stage", "draft", "--result", "started")
        client.expect_no_notif(0.15)

        self.n("record", "--stage", "draft", "--result", "passed")
        n2 = client.next_notif()
        self.assertEqual(n2["params"]["subscriptionId"], wait_sub)
        self.assertEqual(n2["params"]["event"]["data"]["gate"], "draft-approval")

        # Another --fact while waiting on draft-approval leaves `wait` unchanged -> no duplicate gate.waiting!
        self.n("record", "--fact", "needs_audit=true")
        client.expect_no_notif(0.15)

        self.n("record", "--gate", "draft-approval=approved")
        got = [client.next_notif(), client.next_notif()]
        by_sub = {m["params"]["subscriptionId"]: m["params"]["event"] for m in got}
        self.assertIn(res_sub, by_sub)
        self.assertIn(ready_sub, by_sub)
        self.assertEqual(by_sub[ready_sub]["data"]["next"]["stage"], "build")

    def test_barrier_seeds_keys_recorded_before_subscribe_and_in_poll(self):
        self.n("start", "--ask", "change")
        self.n("record", "--stage", "build", "--result", "started")
        # Record s1 BEFORE subscribing!
        self.n("record", "--external", "slice.done", "--key", "s1", "--status", "passed")

        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        client.request("initialize", {})

        # Subscribe at cursor=None (tip=3) for [s1, s2]: s1 is seeded, so s2 arriving fires the barrier!
        bsub = client.request(
            "events/stream",
            {
                "name": "factory.barrier.ready",
                "arguments": {"topic": "slice.done", "await_keys": ["s1", "s2"], "fail_fast": True},
                "cursor": None,
            },
        )["result"]["subscriptionId"]
        client.expect_no_notif(0.15)

        self.n("record", "--external", "slice.done", "--key", "s2", "--status", "passed")
        notif = client.next_notif()
        self.assertEqual(notif["params"]["subscriptionId"], bsub)
        occ = notif["params"]["event"]
        self.assertEqual(occ["cursor"], "4")
        self.assertEqual(occ["data"]["outcome"], "ready")
        self.assertEqual(sorted(occ["data"]["results"].keys()), ["s1", "s2"])

        # events/poll from mid-log cursor "3" also seeds s1 and returns barrier.ready at seq 4!
        polled = client.request(
            "events/poll",
            {
                "name": "factory.barrier.ready",
                "arguments": {"topic": "slice.done", "await_keys": ["s1", "s2"]},
                "cursor": "3",
            },
        )["result"]
        self.assertEqual(len(polled["events"]), 1)
        self.assertEqual(polled["events"][0]["cursor"], "4")
        self.assertEqual(sorted(polled["events"][0]["data"]["results"].keys()), ["s1", "s2"])

        # F4: Resuming AT cursor "4" (already completed) and receiving another event must NOT double-fire!
        self.n("record", "--external", "slice.done", "--key", "s1", "--status", "passed")
        polled_after = client.request(
            "events/poll",
            {
                "name": "factory.barrier.ready",
                "arguments": {"topic": "slice.done", "await_keys": ["s1", "s2"]},
                "cursor": "4",
            },
        )["result"]
        self.assertEqual(polled_after["events"], [])

    def test_bounded_incremental_cache_and_inprocess_subprocess_parity(self):
        self.n("start", "--ask", "change")
        self.n("record", "--stage", "build", "--result", "started")
        eng = evmod.ReplayEngine(sys.executable, mode="inprocess")
        t1 = eng.replay_all(self.log, self.cfg)
        self.assertEqual(len(t1), 2)
        for i in range(12):
            self.n("record", "--external", "ci.tick", "--key", f"k{i}", "--status", "ok")
            t = eng.replay_all(self.log, self.cfg)
            self.assertEqual(len(t), 3 + i)
        # Cache stays strictly bounded at 1 entry per run and 1 entry per config!
        self.assertEqual(len(eng._run_cache), 1)
        self.assertEqual(len(eng._cfg_cache), 1)

        self.n("record", "--stage", "build", "--result", "passed")
        sub_eng = evmod.ReplayEngine(sys.executable, mode="subprocess")
        self.assertEqual(eng.replay_all(self.log, self.cfg), sub_eng.replay_all(self.log, self.cfg))

    def test_idle_channel_dynamic_watch_dedup_and_resources_alive(self):
        client = self.start_client("--channel")
        init = client.request("initialize", {})
        self.assertIn("claude/channel", init["result"]["capabilities"].get("experimental", {}))

        # Before attaching, resources/list is empty.
        self.assertEqual(client.request("resources/list")["result"]["resources"], [])

        # Dynamically attach via factory_events_watch -> also activates factory://run/next resource!
        w1 = json.loads(
            client.request(
                "tools/call",
                {"name": "factory_events_watch", "arguments": {"run": str(self.log), "config": str(self.cfg)}},
            )["result"]["content"][0]["text"]
        )
        # Expect notifications/resources/list_changed.
        lc = client.next_notif()
        self.assertEqual(lc["method"], "notifications/resources/list_changed")

        # Calling factory_events_watch again with identical args is idempotent (same subscriptionIds, no dupes!).
        w2 = json.loads(
            client.request(
                "tools/call",
                {"name": "factory_events_watch", "arguments": {"run": str(self.log), "config": str(self.cfg)}},
            )["result"]["content"][0]["text"]
        )
        self.assertEqual(w1["subscriptionIds"], w2["subscriptionIds"])

        # Resource is now alive and readable!
        self.assertEqual([r["uri"] for r in client.request("resources/list")["result"]["resources"]], ["factory://run/next"])
        self.n("start", "--ask", "draft-first")
        ch1 = client.next_notif()
        self.assertEqual(ch1["method"], "notifications/claude/channel")
        self.assertIn("stage=draft", ch1["params"]["content"])

        res_body = json.loads(
            client.request("resources/read", {"uri": "factory://run/next"})["result"]["contents"][0]["text"]
        )
        self.assertEqual(res_body["seq"], 1)
        self.assertEqual(res_body["next"]["stage"], "draft")

    def test_factory_events_watch_replays_external_catch_up_on_a_log_version_2_run(self):
        # A run started by the current writer is log_version 2; an external event after it must reach
        # a watch attached with a cursor, so the catch-up is the tail after that cursor and nothing before it.
        self.n("start", "--ask", "change")
        self.assertEqual(json.loads(self.log.read_text(encoding="utf-8").splitlines()[0])["log_version"], 2)
        self.n("record", "--stage", "build", "--result", "started")
        self.n("record", "--external", "slice.done", "--key", "s1", "--status", "passed", "--data", '{"branch":"feat/s1"}')

        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        client.request("initialize", {"protocolVersion": "2026-07-28"})
        watch = client.request(
            "tools/call",
            {"name": "factory_events_watch", "arguments": {"run": str(self.log), "config": str(self.cfg),
                                                          "name": "factory.run.event", "cursor": "1"}},
        )
        self.assertNotIn("error", watch, watch)
        body = json.loads(watch["result"]["content"][0]["text"])
        self.assertEqual(len(body["subscriptionIds"]), 1)
        self.assertEqual(body["cursor"], "3")

        catch_up = [client.next_notif()["params"]["event"]["cursor"] for _ in range(2)]
        self.assertEqual(catch_up, ["2", "3"])

    def test_webhook_ssrf_guard_auto_secret_and_bad_status_resilience(self):
        # 1. Start a raw TCP socket that returns malformed garbage bytes (triggers http.client.BadStatusLine).
        bad_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        bad_sock.bind(("127.0.0.1", 0))
        bad_sock.listen(5)
        bad_port = bad_sock.getsockname()[1]
        bad_hit = threading.Event()

        def bad_server():
            try:
                conn, _ = bad_sock.accept()
                conn.recv(4096)
                conn.sendall(b"NOT VALID HTTP AT ALL\r\n\r\n")
                conn.close()
                bad_hit.set()
            except OSError:
                pass

        threading.Thread(target=bad_server, daemon=True).start()
        self.addCleanup(bad_sock.close)

        # 2. Start a good local HTTP webhook receiver.
        received: queue.Queue[tuple[dict[str, str], bytes]] = queue.Queue()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                received.put(({k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        good_port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        client.request("initialize", {})

        # SSRF / URL validation rejects private/link-local/CGNAT HTTPS, non-loopback HTTP, backslashes, userinfo.
        for bad_url in (
            "http://example.com/hook",
            "https://169.254.169.254/latest/meta-data",
            "https://10.0.0.1/hook",
            "https://100.64.0.1/hook",
            "https://127.0.0.1/hook",
            r"http://evil.com\@127.0.0.1/hook",
            "http://user@127.0.0.1/hook",
        ):
            err = client.request("events/subscribe", {"name": "factory.run.event", "callbackUrl": bad_url})
            self.assertEqual(err["error"]["code"], -32602, f"expected -32602 for {bad_url!r}, got {err}")

        # Subscribe BOTH the garbage server AND the good server (omitting secret to test auto-generation!).
        client.request(
            "events/subscribe",
            {"name": "factory.action.ready", "callbackUrl": f"http://127.0.0.1:{bad_port}/bad", "cursor": None},
        )
        good_sub = client.request(
            "events/subscribe",
            {"name": "factory.action.ready", "callbackUrl": f"http://127.0.0.1:{good_port}/good", "cursor": None},
        )["result"]
        secret = good_sub["secret"]
        self.assertEqual(len(secret), 64)

        # Trigger start: garbage server raises BadStatusLine, yet worker survives and delivers to good server!
        self.n("start", "--ask", "change")
        self.assertTrue(bad_hit.wait(timeout=5.0))
        headers, body = received.get(timeout=5.0)
        expected_v1 = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        ts = headers["x-mcp-timestamp"]
        expected_v2 = f"t={ts},v1=" + hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["x-mcp-signature-256"], expected_v1)
        self.assertEqual(headers["x-mcp-signature-v2"], expected_v2)

    def test_external_producers_exec_and_webhook_listen(self):
        self.n("start", "--ask", "change")
        self.n("record", "--stage", "build", "--result", "started")

        client = self.start_client("--run", str(self.log), "--config", str(self.cfg))
        client.request("initialize", {})

        # 1. `exec` producer wakes a barrier subscriber across a passing and failing command.
        bsub = client.request(
            "events/stream",
            {
                "name": "factory.barrier.ready",
                "arguments": {"topic": "slice.done", "await_keys": ["s1", "s2"], "fail_fast": False},
                "cursor": None,
            },
        )["result"]["subscriptionId"]

        env = {**os.environ, "FACTORY_PYTHON": sys.executable}
        p1 = subprocess.run(
            [
                sys.executable, str(EVENTS_PY), "exec",
                "--run", str(self.log), "--config", str(self.cfg),
                "--topic", "slice.done", "--key", "s1", "--",
                sys.executable, "-c", "print('slice 1 ok')",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        client.expect_no_notif(0.15)

        p2 = subprocess.run(
            [
                sys.executable, str(EVENTS_PY), "exec",
                "--run", str(self.log), "--config", str(self.cfg),
                "--topic", "slice.done", "--key", "s2", "--",
                sys.executable, "-c", "import sys; print('boom'); sys.exit(3)",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p2.returncode, 3)

        bnotif = client.next_notif()
        self.assertEqual(bnotif["params"]["subscriptionId"], bsub)
        bdata = bnotif["params"]["event"]["data"]
        self.assertEqual(bdata["outcome"], "failed")
        self.assertEqual(bdata["results"]["s1"]["status"], "passed")
        self.assertEqual(bdata["results"]["s1"]["payload"]["exit_code"], 0)
        self.assertEqual(bdata["results"]["s2"]["status"], "failed")
        self.assertEqual(bdata["results"]["s2"]["payload"]["exit_code"], 3)
        self.assertIn("boom", bdata["results"]["s2"]["payload"]["tail"])

        # F8, F9, F10: missing command returns 127 & records failed; non-UTF-8 + multibyte tail stays <= 4096 bytes.
        p_miss = subprocess.run(
            [
                sys.executable, str(EVENTS_PY), "exec",
                "--run", str(self.log), "--config", str(self.cfg),
                "--topic", "exec.edge", "--key", "missing", "--", "/nonexistent-factory-cmd-xyz",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(p_miss.returncode, 127)

        p_bin = subprocess.run(
            [
                sys.executable, str(EVENTS_PY), "exec",
                "--run", str(self.log), "--config", str(self.cfg),
                "--topic", "exec.edge", "--key", "nonutf8", "--",
                sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff' + 'é'.encode()*3000 + b'\\n'); sys.exit(4)",
            ],
            capture_output=True, env=env,
        )
        self.assertEqual(p_bin.returncode, 4)
        log_lines = [json.loads(ln) for ln in self.log.read_text(encoding="utf-8").splitlines()]
        by_key = {ev.get("key"): ev for ev in log_lines if ev.get("event") == "external"}
        self.assertEqual(by_key["missing"]["payload"]["exit_code"], 127)
        self.assertEqual(by_key["nonutf8"]["payload"]["exit_code"], 4)
        self.assertLessEqual(len(by_key["nonutf8"]["payload"]["tail"].encode("utf-8")), 4096)

        # 2. `webhook-listen` ingress translates signed GitHub webhooks and wakes `factory.external.event`.
        ext_sub = client.request(
            "events/stream", {"name": "factory.external.event", "arguments": {"topic": "ci.check"}, "cursor": None}
        )["result"]["subscriptionId"]

        secret = "inbound-secret-xyz"
        ingress = evmod.build_webhook_ingress_server(
            self.log, self.cfg, bind_host="127.0.0.1", bind_port=0, secret=secret, python_bin=sys.executable
        )
        port = ingress.server_address[1]
        threading.Thread(target=ingress.serve_forever, daemon=True).start()
        self.addCleanup(ingress.shutdown)
        self.addCleanup(ingress.server_close)

        gh_body = json.dumps({
            "action": "completed",
            "check_run": {"name": "Unit Tests (3.13)", "conclusion": "success", "html_url": "https://example.invalid/run/1"},
        }).encode("utf-8")

        # Bad signature (including non-ASCII header, F12) is rejected cleanly with 401.
        for bad_sig in ("sha256=bad", "sha256=café"):
            self.assertFalse(evmod.verify_inbound_signature({"x-hub-signature-256": bad_sig}, gh_body, secret))
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/",
            data=gh_body,
            headers={"Content-Type": "application/json", "X-GitHub-Event": "check_run", "X-Hub-Signature-256": "sha256=bad"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(bad_req, timeout=5.0)
        self.assertEqual(ctx.exception.code, 401)

        # F11: Unhandled GitHub events (ping, push) return 202 ignored.
        ping_body = json.dumps({"zen": "keep it simple"}).encode("utf-8")
        ping_sig = "sha256=" + hmac.new(secret.encode("utf-8"), ping_body, hashlib.sha256).hexdigest()
        ping_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/",
            data=ping_body,
            headers={"Content-Type": "application/json", "X-GitHub-Event": "ping", "X-Hub-Signature-256": ping_sig},
            method="POST",
        )
        with urllib.request.urlopen(ping_req, timeout=5.0) as resp:
            self.assertEqual(resp.status, 202)

        # Valid HMAC signature records `ci.check` and pushes immediately to the MCP stream!
        sig = "sha256=" + hmac.new(secret.encode("utf-8"), gh_body, hashlib.sha256).hexdigest()
        good_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/",
            data=gh_body,
            headers={"Content-Type": "application/json", "X-GitHub-Event": "check_run", "X-Hub-Signature-256": sig},
            method="POST",
        )
        with urllib.request.urlopen(good_req, timeout=5.0) as resp:
            self.assertEqual(resp.status, 200)

        ext_notif = client.next_notif()
        self.assertEqual(ext_notif["params"]["subscriptionId"], ext_sub)
        edata = ext_notif["params"]["event"]["data"]
        self.assertEqual(edata["topic"], "ci.check")
        self.assertEqual(edata["key"], "Unit-Tests-3.13")
        self.assertEqual(edata["status"], "passed")


if __name__ == "__main__":
    unittest.main()
