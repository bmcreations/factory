"""factory telemetry: a digest of a frozen atel scope, read through a stub `atel` placed first on PATH.

Every test makes a temporary project with an empty .atel/events.sqlite that nothing opens. No
test runs a real atel or reads a real database."""
import itertools
import json
import os
import re
import shlex
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tests.helpers import FIXTURES, _cli_main, run
from tests.test_timing import Timed

_cli_main()  # puts lib/ on sys.path, so mock.patch can name factory.telemetry
from factory import telemetry  # noqa: E402

HERE = FIXTURES / "telemetry"
STUB_BIN = HERE / "bin"
CONFIG = HERE / "factory.yml"
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)
SENTINEL = "private_value"
EXAMPLE = """telemetry: scope run-a through 240
coverage: 2 sessions (h1 1, h2 1); 14 actions, 1 protected, 0 outside window, 13 digested
outcomes: ok 6, failed 5, denied 0, unknown 2; times from source 0 of 13

failing commands   failed  total  exit codes
gh pr                   2      3  1
git push                2      3  1
python3 -c              1      5  1

retries            retries  same  changed  longest
gh pr                    2     2        0        2
git push                 2     1        1        2
python3 -c               1     0        1        1

ad hoc scripts     runs  sessions
python3 -c            5         2

gaps (>= 300 s): 1, 900 s total
  900 s  s1  after python3 -c  before script:.sh

candidates
adhoc-repeat  python3 -c  5 runs in 2 sessions
retry-chain   gh pr       longest 2
retry-chain   git push    longest 2
"""
EXAMPLE_LEAKS = ("KEY=abc", "tools/sync.sh", "topic", "keys.txt")
IDS_RE = re.compile(r"\s+\[[^\]]*\]$")


def iso(seconds: float) -> str:
    t = BASE + timedelta(seconds=seconds)
    return t.strftime("%Y-%m-%dT%H:%M:%S") + (f".{t.microsecond:06d}" if t.microsecond else "") + "Z"


def session(sid, harness="h1", wd="/work/one", started=-3600, ended=None):
    s = {"id": sid, "harness": harness, "working_directory": wd, "started_at": iso(started), "event_count": 1}
    if ended is not None:
        s["ended_at"] = iso(ended)
    if wd is None:
        del s["working_directory"]
    return s


def action(seq, sid, preview, exit_code=None, at=0, tool="shell", state=None, agent=None, source=None):
    a = {"id": f"act-{seq}", "sequence": seq, "session_id": sid, "harness": "h1", "tool_name": tool,
         "preview": preview, "first_observed": {"received_at": iso(at)}}
    if source is not None:
        a["first_observed"]["source_timestamp"] = iso(source)
    if agent:
        a["agent_id"] = agent
    if exit_code is not None:
        a["exit_code"] = exit_code
        a["tool_error"] = exit_code != 0
    a["state"] = state or ("result_observed" if exit_code is not None else "started")
    return a


def strip_ids(text: str) -> str:
    return "".join(IDS_RE.sub("", line) + "\n" for line in text.splitlines())


class Telemetry(unittest.TestCase):
    """A temp project with an empty database, and the stub atel first on PATH."""

    config = CONFIG

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.project = self.tmp / "project"
        (self.project / ".atel").mkdir(parents=True)
        (self.project / ".atel" / "events.sqlite").write_bytes(b"")
        self.stub_log = self.tmp / "stub.log"
        self.extra: dict[str, str] = {}

    def environ(self, path=None, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ATEL")}
        env["PATH"] = path if path is not None else f"{STUB_BIN}{os.pathsep}{os.environ['PATH']}"
        env["ATEL_STUB_LOG"] = str(self.stub_log)
        return env | self.extra | extra

    def tel(self, *args, path=None, config=None, project=None, **extra):
        argv = ["telemetry", *args, "--config", config or self.config, "--project", project or self.project]
        with mock.patch.dict(os.environ, self.environ(path, **extra), clear=True):
            return run(*argv)

    def ok(self, *args, **kw):
        code, out, err = self.tel(*args, **kw)
        self.assertEqual((code, err), (0, ""), out)
        return out

    def calls(self) -> list[list[str]]:
        if not self.stub_log.exists():
            return []
        return [json.loads(line) for line in self.stub_log.read_text().splitlines()]

    def data(self, sessions, actions, scopes=None, name="data") -> Path:
        d = self.tmp / name
        d.mkdir(exist_ok=True)
        if scopes is None:
            scopes = {"run-a": {"name": "run-a", "session_ids": [s["id"] for s in sessions], "through_sequence": 10**6}}
        (d / "scopes.json").write_text(json.dumps(scopes))
        (d / "sessions.json").write_text(json.dumps(sessions))
        (d / "actions.json").write_text(json.dumps(actions))
        self.extra["ATEL_STUB_DATA"] = str(d)
        return d

    def scope_json(self, *args, **kw) -> dict:
        return json.loads(self.ok("--scope", "run-a", "--json", *args, **kw))["telemetry"]

    def not_available(self, reason, *args, **kw):
        out = self.ok(*args, **kw)
        self.assertEqual(out, f"telemetry: not available ({reason})\n")
        return out


class Example(Telemetry):
    def test_text_matches_the_spec_without_ids(self):
        out = self.ok("--scope", "run-a")
        self.assertEqual(strip_ids(out), EXAMPLE)

    def test_each_row_carries_up_to_three_ids_lowest_sequence_first(self):
        out = self.ok("--scope", "run-a")
        self.assertIn("gh pr                   2      3  1           [act-201 act-202]", out)
        self.assertIn("  900 s  s1  after python3 -c  before script:.sh  [act-107 act-108]", out)
        self.assertIn("adhoc-repeat  python3 -c  5 runs in 2 sessions  [act-104 act-105 act-106]", out)

    def test_text_and_json_are_the_same_twice(self):
        for args in ((), ("--json",)):
            with self.subTest(args=args):
                self.assertEqual(self.ok("--scope", "run-a", *args), self.ok("--scope", "run-a", *args))

    def test_nothing_from_a_preview_leaves(self):
        for args in ((), ("--json",)):
            code, out, err = self.tel("--scope", "run-a", *args)
            for leak in EXAMPLE_LEAKS:
                with self.subTest(args=args, leak=leak):
                    self.assertNotIn(leak, out)
                    self.assertNotIn(leak, err)

    def test_json_holds_the_sections(self):
        d = self.scope_json()
        self.assertTrue(d["available"])
        self.assertEqual(d["actions"], {"read": 14, "protected": 1, "outside_window": 0, "unparsed": 0,
                                        "digested": 13, "other_only": 0})
        self.assertEqual(d["outcomes"], {"ok": 6, "failed": 5, "denied": 0, "unknown": 2})
        self.assertEqual([c["rule"] for c in d["candidates"]], ["adhoc-repeat", "retry-chain", "retry-chain"])
        self.assertEqual(d["gaps"], {"count": 1, "total_s": 900, "longest": [
            {"seconds": 900, "session": "s1", "after": "python3 -c", "before": "script:.sh",
             "ids": ["act-107", "act-108"]}]})
        self.assertNotIn("run_window", d)

    def test_atel_gets_the_project_and_read_commands_only(self):
        self.ok("--scope", "run-a", ATEL_PROJECT="/elsewhere")
        calls = self.calls()
        real = os.path.realpath(self.project)
        self.assertTrue(all(c[:3] == ["--json", "--project", real] for c in calls), calls)
        self.assertEqual([c[3] for c in calls], ["scope", "sessions", "actions", "actions"])
        self.assertEqual([c[c.index("--session") + 1] for c in calls if c[3] == "actions"], ["s1", "s2"])
        self.assertTrue(all("--through" in c and c[c.index("--through") + 1] == "240" for c in calls
                            if c[3] == "actions"))

    def test_the_thresholds_change_the_digest(self):
        out = self.ok("--scope", "run-a", "--min-repeats", "6", "--gap-seconds", "1000")
        self.assertIn("gaps (>= 1000 s): 0, 0 s total\n", out)
        self.assertNotIn("900 s  s1", out)
        self.assertNotIn("adhoc-repeat", out)
        self.assertIn("retry-chain  gh pr     longest 2", out)


class Unavailable(Telemetry):
    def test_no_atel_on_path(self):
        only_git = self.tmp / "only-git"
        only_git.mkdir()
        (only_git / "git").symlink_to(shutil.which("git"))
        self.not_available("no atel on PATH", "--scope", "run-a", path=str(only_git))

    def test_no_git_for_a_config_in_a_checkout_fails_closed(self):
        empty = self.tmp / "empty-bin"
        empty.mkdir()
        self.not_available("git did not say where the config's checkout is", "--scope", "run-a", path=str(empty))

    def test_no_database(self):
        (self.project / ".atel" / "events.sqlite").unlink()
        self.not_available("no .atel/events.sqlite in the project", "--scope", "run-a")
        self.assertEqual(self.calls(), [])

    def test_scope_not_found(self):
        self.not_available("scope not found", "--scope", "run-b")

    def test_stub_failures(self):
        cases = [("exit1", None, "atel scope exited 1"), ("exit1", "sessions", "atel sessions exited 1"),
                 ("exit1", "actions", "atel actions exited 1"), ("exit4", "actions", "atel actions exited 4"),
                 ("nonjson", None, "atel scope output is not JSON"),
                 ("nonjson", "actions", "atel actions output is not JSON")]
        for mode, on, reason in cases:
            with self.subTest(mode=mode, on=on):
                extra = {"ATEL_STUB_MODE": mode} | ({"ATEL_STUB_ON": on} if on else {})
                self.not_available(reason, "--scope", "run-a", **extra)

    def test_a_corrupt_database_is_atel_failing(self):
        """atel, not telemetry, opens the database: a corrupt one is a non-zero exit, with no message passed on."""
        (self.project / ".atel" / "events.sqlite").write_bytes(b"not a database")
        code, out, err = self.tel("--scope", "run-a", "--json", ATEL_STUB_MODE="exit1")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {"telemetry": {"available": False, "reason": "atel scope exited 1"}})
        self.assertNotIn("locked", out)

    def test_timeout(self):
        with mock.patch("factory.telemetry.ATEL_TIMEOUT", 1):
            self.not_available("atel scope timed out", "--scope", "run-a", ATEL_STUB_MODE="sleep")

    def test_scope_without_sessions(self):
        self.data([session("s1")], [], scopes={"run-a": {"session_ids": [], "through_sequence": 5}})
        self.not_available("the scope has no sessions", "--scope", "run-a")

    def test_scope_with_a_bad_through_sequence(self):
        for through in (0, -1, "5", 1.5, None):
            with self.subTest(through=through):
                self.data([session("s1")], [], scopes={"run-a": {"session_ids": ["s1"], "through_sequence": through}})
                self.not_available("the scope's through_sequence is not a positive integer", "--scope", "run-a")

    def test_output_not_in_the_pinned_shape(self):
        bad = [
            ([{"id": "s1", "started_at": iso(0)}], []),  # no harness
            ([session("s1")], [{"id": "act-1", "sequence": 1, "session_id": "s1"}]),
            ([session("s1")], [action(1, "s1", "ls") | {"exit_code": "1"}]),
            ([session("s1")], [action(1, "s1", "ls") | {"first_observed": {"received_at": "yesterday"}}]),
            # a state outside atel's four, and a source_timestamp that is there but not a time: each on its own
            ([session("s1")], [action(1, "s1", "ls", 0, state="finished")]),
            ([session("s1")], [action(1, "s1", "ls", 0) | {"state": "RESULT_OBSERVED"}]),
            ([session("s1")], [action(1, "s1", "ls", 0) | {"first_observed": {"received_at": iso(0),
                                                                             "source_timestamp": "yesterday"}}]),
            ([session("s1")], [action(1, "s1", "ls", 0) | {"first_observed": {"received_at": iso(0),
                                                                             "source_timestamp": 5}}]),
        ]
        for sessions, actions in bad:
            with self.subTest(sessions=sessions, actions=actions):
                self.data(sessions, actions, scopes={"run-a": {"session_ids": ["s1"], "through_sequence": 9}})
                self.not_available(telemetry.BAD_OUTPUT, "--scope", "run-a")

    def test_each_pinned_state_and_a_null_source_timestamp_are_read(self):
        acts = [action(i + 1, "s1", "ls", state=state) for i, state in
                enumerate(("proposed", "denied", "started", "result_observed"))]
        acts.append(action(5, "s1", "ls", 0) | {"first_observed": {"received_at": iso(0), "source_timestamp": None}})
        self.data([session("s1")], acts)
        d = self.scope_json()
        self.assertEqual((d["actions"]["digested"], d["times_from_source"]), (5, 0))

    def test_not_available_in_json(self):
        (self.project / ".atel" / "events.sqlite").unlink()
        out = self.ok("--scope", "run-a", "--json")
        self.assertEqual(json.loads(out), {"telemetry": {"available": False,
                                                         "reason": "no .atel/events.sqlite in the project"}})


class ProtectedPaths(Telemetry):
    """A config outside any git checkout, with vault/ beside it as the protected repo."""

    def setUp(self):
        super().setUp()
        self.config = self.tmp / "factory.yml"
        shutil.copy(CONFIG, self.config)
        self.vault = self.tmp / "vault"
        self.vault.mkdir()

    def database(self, project: Path):
        (project / ".atel").mkdir(parents=True)
        (project / ".atel" / "events.sqlite").write_bytes(b"")
        return project

    def test_project_inside_a_protected_repo(self):
        inner = self.database(self.vault / "rec")
        self.not_available("the project is inside a protected repo", "--scope", "run-a", project=inner)
        self.assertFalse(self.stub_log.exists())

    def test_project_reached_through_a_link_into_a_protected_repo(self):
        inner = self.database(self.vault / "rec")
        link = self.tmp / "looks-fine"
        link.symlink_to(inner)
        self.not_available("the project is inside a protected repo", "--scope", "run-a", project=link)
        self.assertFalse(self.stub_log.exists())

    def test_database_or_scope_linked_into_a_protected_repo(self):
        target = self.vault / "events.sqlite"
        target.write_bytes(b"")
        db = self.project / ".atel" / "events.sqlite"
        scopes = self.project / ".atel" / "scopes"
        cases = {
            "database": lambda: (db.unlink(), db.symlink_to(target)),
            "scope": lambda: (scopes.mkdir(), (scopes / "run-a.json").symlink_to(target)),
            "scopes folder": lambda: scopes.symlink_to(self.vault, target_is_directory=True),
            ".atel": lambda: (shutil.rmtree(self.project / ".atel"),
                              (self.project / ".atel").symlink_to(self.vault, target_is_directory=True)),
        }
        for name, make in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.project / ".atel", ignore_errors=True)
                if (self.project / ".atel").is_symlink():
                    (self.project / ".atel").unlink()
                self.database(self.project)
                make()
                self.not_available("an .atel path is protected or leaves the project", "--scope", "run-a")
                self.assertFalse(self.stub_log.exists())

    def declare(self, path):
        text = self.config.read_text()
        self.assertIn("path: vault,", text)
        self.config.write_text(text.replace("path: vault,", f"path: {path},"))

    def test_a_declared_path_is_resolved_before_its_dots(self):
        # hop/../keys is real/keys on disk, and keys/ beside the config as written: both are protected
        real = self.tmp / "real"
        (real / "deep").mkdir(parents=True)
        (self.tmp / "hop").symlink_to(real / "deep", target_is_directory=True)
        self.declare("hop/../keys")
        for inner in (real / "keys" / "rec", self.tmp / "keys" / "rec"):
            with self.subTest(inner=str(inner.relative_to(self.tmp))):
                self.not_available("the project is inside a protected repo", "--scope", "run-a",
                                   project=self.database(inner))
                self.assertFalse(self.stub_log.exists())

    def test_a_declared_link_protects_its_target_by_name_too(self):
        real = self.tmp / "real" / "keys"
        real.mkdir(parents=True)
        (self.tmp / "secrets").symlink_to(real, target_is_directory=True)
        self.declare("secrets")
        self.data([session("s1")], [action(1, "s1", "cat ../keys/a", 0), action(2, "s1", "cat secrets/a", 0),
                                    action(3, "s1", "ls", 0)])
        d = self.scope_json()
        self.assertEqual((d["actions"]["protected"], d["actions"]["digested"]), (2, 1))

    def test_a_config_reached_through_a_link_and_dots_protects_its_own_repos(self):
        # hop/../factory.yml opens real/factory.yml, so vault/ is real/vault, not the vault/ beside hop
        real = self.tmp / "real"
        (real / "deep").mkdir(parents=True)
        shutil.copy(CONFIG, real / "factory.yml")
        hop = self.tmp / "hop"
        hop.symlink_to(real / "deep", target_is_directory=True)
        inner = self.database(real / "vault" / "rec")
        self.not_available("the project is inside a protected repo", "--scope", "run-a", project=inner,
                           config=f"{hop}/../factory.yml")
        self.assertFalse(self.stub_log.exists())

    def test_database_linked_out_of_the_project(self):
        elsewhere = self.tmp / "elsewhere.sqlite"
        elsewhere.write_bytes(b"")
        db = self.project / ".atel" / "events.sqlite"
        db.unlink()
        db.symlink_to(elsewhere)
        self.not_available("an .atel path is protected or leaves the project", "--scope", "run-a")
        self.assertFalse(self.stub_log.exists())

    def test_session_in_a_protected_repo_is_never_read(self):
        self.data([session("s1", wd="/work/one"), session("s2", wd=str(self.vault / "sub")),
                   session("s3", wd=None), session("s4", wd="relative/dir")],
                  [action(1, "s1", "git status", 0), action(2, "s2", "git status", 0)])
        d = self.scope_json()
        self.assertEqual(d["sessions"], {"count": 1, "by_harness": {"h1": 1}, "dropped": 3})
        self.assertEqual([c[c.index("--session") + 1] for c in self.calls() if c[3] == "actions"], ["s1"])
        self.assertIn(", 3 dropped;", self.ok("--scope", "run-a"))

    def test_scope_session_missing_from_the_list_is_dropped(self):
        self.data([session("s1")], [action(1, "s1", "ls", 0)],
                  scopes={"run-a": {"session_ids": ["s1", "s9"], "through_sequence": 9}})
        self.assertEqual(self.scope_json()["sessions"]["dropped"], 1)

    def test_preview_naming_a_protected_repo_is_dropped_first(self):
        vault = str(self.vault)
        previews = [f"cat {vault}/keys.txt", "cat ../vault/keys.txt", "ls vault", "cat 'vault/a b'",
                    f"python3 -c 'open(\"{vault}/x\")'", "x" * 200 + " vault"]
        kept = ["ls vaults", "ls my-vault", "ls vault.bak"]
        self.data([session("s1")], [action(i + 1, "s1", p, 0) for i, p in enumerate(previews + kept)])
        d = self.scope_json()
        self.assertEqual((d["actions"]["protected"], d["actions"]["digested"]), (len(previews), len(kept)))


class Shapes(unittest.TestCase):
    def shapes(self, preview, tool="shell"):
        return telemetry.action_shapes(tool, preview)

    def test_labels(self):
        cases = {
            "git push origin topic": ["git push"],
            "git frobnicate": ["git"],
            "/usr/bin/git status": ["git status"],
            "FOO=1 BAR=2 git fetch": ["git fetch"],
            "FOO=1": ["other"],
            "git status | grep x": ["git status", "grep"],
            "git add . && git commit -m 'a; b' || git status": ["git add", "git commit", "git status"],
            "git push; git push": ["git push"],
            'echo "a; private_value ; b"': ["echo"],
            "echo 'a | b'": ["echo"],
            r"echo a\;b \| c": ["echo"],
            "python3 -c 'print(1)'": ["python3 -c"],
            "node -e x": ["node -e"],
            "bash -": ["bash -"],
            "python3 -m pytest": ["python3 -m"],
            "python3 tools/x.py": ["script:.py"],
            "./tools/sync.sh --all": ["script:.sh"],
            "bash run.sh": ["script:.sh"],
            "sudo git push": ["other"],
            "env A=1 git push": ["other"],
            "'git' push": ["other"],
            "git 'push'": ["git"],
            "unknown-program arg": ["other"],
            "issue#12": ["other"],
            "gh pr checks 12": ["gh pr"],
        }
        for preview, want in cases.items():
            with self.subTest(preview=preview):
                self.assertEqual(self.shapes(preview), want)

    def test_unparsed(self):
        cases = ["echo 'unterminated", 'echo "unterminated', "echo $HOME", "echo `id`", 'echo "$(id)"',
                 "echo $(id)", "cat < x", "ls > x", "ls 2>&1", "sleep 1 &", "(cd x)", "{ ls; }", "ls # note",
                 "a &&", "&& a", "a ;; b", "a\nb", "a\tb\r", "if true; then ls; fi", "for x in y; do ls; done",
                 "! ls", "cat <<EOF", "echo trailing\\", "", "   ", "x" * 160, "git push " + "x" * 151]
        for preview in cases:
            with self.subTest(preview=preview):
                with self.assertRaises(telemetry.Unparsed):
                    self.shapes(preview)

    def test_just_under_the_cut_is_read(self):
        self.assertEqual(self.shapes("git push " + "x" * 150), ["git push"])

    def test_a_truncation_marker_under_the_cut_is_unparsed(self):
        for preview in ("git push [truncated]", "git push [Truncated 40 chars]", "git push origin …",
                        "git push origin...", "git push origin ... "):
            for tool in ("shell", "read_file"):
                with self.subTest(preview=preview, tool=tool):
                    with self.assertRaises(telemetry.Unparsed):
                        self.shapes(preview, tool=tool)
        self.assertEqual(self.shapes("git diff main...HEAD"), ["git diff"])
        self.assertEqual(self.shapes("ls [abc]"), ["ls"])

    def test_tools_are_labelled_from_the_table(self):
        self.assertEqual(self.shapes('{"path": "x"}', tool="read_file"), ["tool:read_file"])
        self.assertEqual(self.shapes("git push", tool=SENTINEL), ["other"])
        with self.assertRaises(telemetry.Unparsed):
            self.shapes("x" * 160, tool="read_file")

    def test_every_label_is_from_the_table(self):
        words = ["git", "push", SENTINEL, "python3", "-c", "-m", "x.sh", "A=1", "sudo", "'q'", '"d"', "\\;"]
        for n in (1, 2, 3):
            for combo in itertools.product(words, repeat=n):
                try:
                    shapes = self.shapes(" ".join(combo))
                except telemetry.Unparsed:
                    continue
                self.assertTrue(set(shapes) <= telemetry.LABELS, combo)
                self.assertFalse(any(SENTINEL in s for s in shapes), combo)

    def test_step_stages_are_sorted_and_deduplicated(self):
        class FakeRun:
            gates = {"g1": {"stage": "zeta"}}

            def unit_stage(self, unit):
                return {"u1": "zeta", "u2": "alpha", "u3": "zeta"}[unit]

        units = {"action": "units", "running": ["u1", "u2", "u3"], "ready": [], "gates": ["g1"]}
        self.assertEqual(telemetry.step_stages(units, FakeRun()), ["alpha", "zeta"])
        self.assertEqual(telemetry.step_stages(units | {"running": []}, FakeRun()), ["zeta"])
        self.assertEqual(telemetry.step_stages(units | {"running": [], "gates": [], "ready": ["u2"]}, FakeRun()),
                         ["alpha"])
        self.assertEqual(telemetry.step_stages(units | {"running": [], "gates": []}, FakeRun()), ["idle"])


class Sentinel(Telemetry):
    """A sentinel argument, quoted, escaped and separated every way, never reaches the output."""

    QUOTED = [SENTINEL, f"'{SENTINEL}'", f'"{SENTINEL}"', f"\\{SENTINEL}", f'"a; {SENTINEL} ; b"',
              f"'a | {SENTINEL}'", f"{SENTINEL}\\;", f'"{SENTINEL}', f"'{SENTINEL}", f"x={SENTINEL}",
              f"./{SENTINEL}.sh", f"{SENTINEL}#1", f"$({SENTINEL})", f"`{SENTINEL}`", f"{SENTINEL}>out"]
    HEADS = ["echo", "git push", "git", "gh pr", "python3 -c", "unknown", "FOO=1 git status", "sudo", ""]
    SEPARATORS = ["", " && ls", " || ls", " ; ls", " | ls", "; ", " &", "\\; ls"]

    def previews(self):
        out = ['echo "a; private_value ; b"', "echo 'a | private_value' | grep x", r"echo a\;private_value\|b",
               "echo 'private_value", "git private_value", "private_value push", "git push " + SENTINEL * 20]
        for head, word, sep in itertools.product(self.HEADS, self.QUOTED, self.SEPARATORS):
            out.append(f"{head} {word}{sep}".strip())
            out.append(f"{word} {head}{sep}".strip())
        return out

    def test_never_emitted(self):
        previews = self.previews()
        acts = [action(i + 1, "s1", p, i % 3 - 1 if i % 3 else None, at=i * 400) for i, p in enumerate(previews)]
        acts += [action(len(acts) + 1, "s1", "ls", 0, tool=SENTINEL, agent=SENTINEL)]
        self.data([session("s1")], acts)
        for args in ((), ("--json",)):
            with self.subTest(args=args):
                code, out, err = self.tel("--scope", "run-a", *args)
                self.assertEqual(code, 0)
                self.assertNotIn(SENTINEL, out)
                self.assertNotIn(SENTINEL, err)
        d = self.scope_json()
        self.assertEqual(d["actions"]["read"], len(acts))
        self.assertGreater(d["actions"]["unparsed"], 0)
        self.assertGreater(d["actions"]["digested"], 0)


class Candidates(Telemetry):
    def test_always_fails_needs_observed_failures_and_no_success(self):
        acts, seq = [], itertools.count(1)

        def add(sid, preview, *outcomes):
            for o in outcomes:
                state = "denied" if o == "denied" else None
                code = {"failed": 1, "ok": 0}.get(o)
                acts.append(action(next(seq), sid, preview, code, state=state))

        add("s1", "make all", "unknown", "unknown", "unknown")
        add("s2", "cat x", "denied", "denied", "denied")
        add("s3", "git push", "failed", "failed", "failed")
        add("s4", "git fetch", "failed", "denied", "failed")
        add("s5", "git status", "failed", "failed", "ok", "failed")
        add("s6", "git pull", "failed", "unknown", "unknown", "failed")
        self.data([session(f"s{i}") for i in range(1, 7)], acts)
        d = self.scope_json()
        self.assertEqual([c["shape"] for c in d["candidates"] if c["rule"] == "always-fails"], ["git push"])
        self.assertEqual(d["outcomes"], {"ok": 1, "failed": 10, "denied": 4, "unknown": 5})
        self.assertEqual(
            [c["shape"] for c in self.scope_json("--min-repeats", "2")["candidates"] if c["rule"] == "always-fails"],
            ["git fetch", "git pull", "git push"])

    def test_truncated_previews_are_unparsed_and_never_evidence(self):
        acts = [action(i + 1, "s1", p, 1) for i, p in enumerate(["git push [truncated]", "git push [truncated]",
                                                                  "git push origin …", "git push x [truncated]"])]
        self.data([session("s1")], acts)
        d = self.scope_json()
        self.assertEqual((d["actions"]["unparsed"], d["actions"]["digested"]), (4, 0))
        self.assertEqual((d["failing"], d["retries"], d["candidates"]), ([], [], []))
        self.assertTrue(d["no_data"])

    def test_retries_need_one_session_and_agent_and_stop_at_ok(self):
        acts = [action(1, "s1", "git push a", 1), action(2, "s1", "git push a", 1, agent="b"),
                action(3, "s1", "git push a", 1), action(4, "s1", "git push b", None),
                action(5, "s1", "git push c", 0), action(6, "s1", "git push c", 1),
                action(7, "s2", "git push a", 1), action(8, "s1", "ls", 1), action(9, "s1", "unknown-tool x", 1),
                action(10, "s1", "unknown-tool y", 1)]
        self.data([session("s1"), session("s2")], acts)
        d = self.scope_json()
        self.assertEqual(d["retries"], [{"shape": "git push", "retries": 3, "same": 1, "changed": 2, "longest": 3,
                                         "ids": ["act-3", "act-4", "act-5"]}])
        self.assertEqual(d["actions"]["other_only"], 2)
        self.assertNotIn("other", json.dumps(d["failing"]))


class GapsAndPaging(Telemetry):
    """Six equal gaps over three sessions, with tied times and source times out of sequence."""

    def gap_data(self, shuffle=0):
        sessions = [session("sa", wd="/work/a"), session("sb", wd="/work/b"), session("sc", wd="/work/c")]
        acts = [action(1, "sa", "ls", 0, at=100), action(2, "sa", "ls", 0, at=120), action(3, "sa", "pwd", 0, at=140),
                action(4, "sa", "pwd", 0, at=140),
                action(11, "sb", "git status", 0, at=100), action(12, "sb", "ls", 0, at=120),
                action(13, "sb", "ls", 0, at=140),
                action(21, "sc", "cat x", 0, at=900, source=145), action(22, "sc", "head x", 0, at=900, source=125),
                action(23, "sc", "tail x", 0, at=900, source=105)]
        rng = __import__("random").Random(shuffle)
        rng.shuffle(sessions)
        rng.shuffle(acts)
        return sessions, acts

    WANT = [{"seconds": 20, "session": "sa", "after": "ls", "before": "ls", "ids": ["act-1", "act-2"]},
            {"seconds": 20, "session": "sb", "after": "git status", "before": "ls", "ids": ["act-11", "act-12"]},
            {"seconds": 20, "session": "sc", "after": "tail", "before": "head", "ids": ["act-22", "act-23"]},
            {"seconds": 20, "session": "sa", "after": "ls", "before": "pwd", "ids": ["act-2", "act-3"]},
            {"seconds": 20, "session": "sb", "after": "ls", "before": "ls", "ids": ["act-12", "act-13"]}]

    def test_same_five_gaps_for_any_page_size_and_order(self):
        seen = []
        for shuffle, (spage, apage) in enumerate([(1000, 1000), (1, 1), (2, 3), (1, 2), (3, 1)]):
            with self.subTest(sessions_page=spage, actions_page=apage):
                self.data(*self.gap_data(shuffle))
                with mock.patch("factory.telemetry.SESSIONS_PAGE", spage), \
                        mock.patch("factory.telemetry.ACTIONS_PAGE", apage):
                    d = self.scope_json("--gap-seconds", "10")
                self.assertEqual(d["gaps"]["count"], 6)
                self.assertEqual(d["gaps"]["total_s"], 120)
                self.assertEqual(d["gaps"]["longest"], self.WANT)
                self.assertEqual(d["times_from_source"], 3)
                seen.append(d)
        self.assertTrue(all(d == seen[0] for d in seen))

    def test_gaps_sort_by_the_exact_length_before_whole_seconds_are_shown(self):
        # both print as 300 s; the 300.900 s gap is longer though it starts later
        self.data([session("sa", wd="/work/a"), session("sb", wd="/work/b")],
                  [action(1, "sa", "ls", 0, at=0), action(2, "sa", "pwd", 0, at=300.1),
                   action(11, "sb", "ls", 0, at=10), action(12, "sb", "pwd", 0, at=310.9)])
        d = self.scope_json()
        self.assertEqual([(g["session"], g["seconds"]) for g in d["gaps"]["longest"]], [("sb", 300), ("sa", 300)])

    def test_paging_gives_the_example_digest(self):
        whole = self.ok("--scope", "run-a", "--json")
        with mock.patch("factory.telemetry.SESSIONS_PAGE", 1), mock.patch("factory.telemetry.ACTIONS_PAGE", 3):
            self.stub_log.unlink()
            paged = self.ok("--scope", "run-a", "--json")
        self.assertEqual(paged, whole)
        afters = [c[c.index("--after") + 1] for c in self.calls() if "--after" in c]
        self.assertEqual(afters, ["103", "106", "109", "203"])
        self.assertTrue(any("--before" in c for c in self.calls()))

    def test_a_page_of_the_wrong_size_or_out_of_order_is_refused(self):
        self.data([session("s1")], [action(2, "s1", "ls", 0), action(1, "s1", "ls", 0)])
        with mock.patch("factory.telemetry.ACTIONS_PAGE", 1):
            # the stub sorts, so a page of one is in order: same digest as one page
            self.assertEqual(self.scope_json()["actions"]["digested"], 2)
        acts = [action(1, "s1", "ls", 0), action(1, "s1", "ls", 0) | {"id": "act-dup"}]
        self.data([session("s1")], acts)
        self.not_available(telemetry.BAD_OUTPUT, "--scope", "run-a")


class WithRun(Timed, Telemetry):
    """A run log on the telemetry config: two units on build, at fixed times from BASE."""

    def setUp(self):
        Telemetry.setUp(self)
        Timed.setUp(self)
        shutil.copy(CONFIG, self.cfg)
        self.config = self.cfg
        (self.dir / "vault").mkdir()
        # 0 start, 30 units, 60 u1 started, 90 u2 started, 200 u1 passed, 300 u2 passed
        self.build("change", (), ("units", "build:started:u1", "build:started:u2", "build:passed:u1",
                                  "build:passed:u2"), (0, 30, 60, 90, 200, 300))

    def test_a_fractional_run_end_is_kept_to_the_microsecond(self):
        self.retime(0, 30, 60, 90, 200, 300.5)
        acts = [action(1, "s1", "ls", 0, at=300.4), action(2, "s1", "ls", 0, at=300.5),
                action(3, "s1", "ls", 0, at=300.6)]
        self.data([session("s1")], acts)
        d = self.scope_json("--run", self.log)
        self.assertEqual((d["actions"]["outside_window"], d["actions"]["digested"]), (1, 2))

    def test_actions_outside_the_window_are_counted_and_left_out(self):
        # the window is 0 to 300 inclusive: 300 is in, 300.999 is not
        acts = [action(1, "s1", "ls", 0, at=-10), action(2, "s1", "ls", 0, at=0),
                action(3, "s1", "ls", 0, at=300.999), action(4, "s1", "ls", 0, at=301),
                action(5, "s1", "ls", 0, at=-50, source=100), action(6, "s1", "ls", 0, at=100, source=400),
                action(7, "s1", "ls", 0, at=300), action(8, "s1", "ls", 0, at=-0.001)]
        self.data([session("s1")], acts)
        d = self.scope_json("--run", self.log)
        self.assertEqual(d["run_window"], {"start": "2026-01-01T00:00:00+00:00", "end": "2026-01-01T00:05:00+00:00"})
        self.assertEqual((d["actions"]["outside_window"], d["actions"]["digested"]), (5, 3))
        self.assertEqual(d["times_from_source"], 1)
        out = self.ok("--scope", "run-a", "--run", self.log)
        self.assertTrue(out.startswith("telemetry: scope run-a through 1000000, run 2026-01-01T00:00:00+00:00 to "
                                       "2026-01-01T00:05:00+00:00\n"), out)

    def test_gaps_are_labelled_with_the_stages_once_each(self):
        acts = [action(1, "s1", "ls", 0, at=10), action(2, "s1", "ls", 0, at=40), action(3, "s1", "ls", 0, at=100),
                action(4, "s1", "ls", 0, at=250), action(5, "s1", "ls", 0, at=299),
                action(11, "s2", "ls", 0, at=95, source=100), action(12, "s2", "pwd", 0, at=95, source=130)]
        self.data([session("s1"), session("s2")], acts)
        d = self.scope_json("--run", self.log, "--gap-seconds", "20")
        got = [(g["session"], g["seconds"], g["stages"]) for g in d["gaps"]["longest"]]
        # build is ready, then running for u1, for both (one label, not two) and for u2
        self.assertEqual(got, [("s1", 150, ["build"]), ("s1", 60, ["build"]), ("s1", 49, ["build"]),
                               ("s1", 30, ["build"]), ("s2", 30, ["build"])])
        self.assertEqual(d["gaps"]["count"], 5)

    def test_concurrent_stages_are_one_sorted_label(self):
        units = [{"id": "u1", "stage": "build"}, {"id": "u3", "stage": "build"},
                 {"id": "u2", "stage": "assets", "needs": ["u1"]}]
        with mock.patch("tests.test_timing.UNITS", units):
            # 0 start, 10 units, 20 u1 and 30 u3 started, 100 u1 passed, 110 u2 started (assets, while u3 still
            # runs), 200 u3 passed, 300 u2 passed
            self.build("change", (), ("units", "build:started:u1", "build:started:u3", "build:passed:u1",
                                      "assets:started:u2", "build:passed:u3", "assets:passed:u2"),
                       (0, 10, 20, 30, 100, 110, 200, 300))
        acts = [action(1, "s1", "ls", 0, at=115), action(2, "s1", "ls", 0, at=150),
                action(3, "s1", "ls", 0, at=210), action(4, "s1", "ls", 0, at=250),
                action(5, "s1", "ls", 0, at=255)]
        self.data([session("s1")], acts)
        d = self.scope_json("--run", self.log, "--gap-seconds", "20")
        got = [(g["seconds"], g["stages"]) for g in d["gaps"]["longest"]]
        # a gap takes the stages at its start: both units, then only u2, then both again
        self.assertEqual(got, [(60, ["assets", "build"]), (40, ["assets"]), (35, ["assets", "build"])])
        self.assertEqual(d["gaps"]["count"], 3)
        out = self.ok("--scope", "run-a", "--run", self.log, "--gap-seconds", "20")
        self.assertRegex(out, r"\n  40 s  s1  during assets +after ls  before ls")
        self.assertRegex(out, r"\n  35 s  s1  during assets,build  after ls  before ls")

    def test_run_alone_lists_overlapping_sessions(self):
        vault = str(self.dir / "vault")
        self.data([session("sa", started=-100, ended=-50), session("sb", started=-100, ended=5),
                   session("sc", harness="h2", started=30), session("sd", started=301),
                   session("se", started=20, wd=vault + "/x"), session("sf", started=-1, ended=0),
                   session("sg", started=300), session("sh", started=300.999), session("si", started=-5, ended=-0.001)],
                  [])
        out = self.ok("--run", self.log)
        create = shlex.join(["atel", "--project", str(self.project), "scope", "create", "--session", "sb",
                             "--session", "sf", "--session", "sc", "--session", "sg", "NAME"])
        self.assertEqual(out, "telemetry: run 2026-01-01T00:00:00+00:00 to 2026-01-01T00:05:00+00:00\n"
                              "sessions overlapping the run: 4, 1 dropped\n"
                              "  sb  h1  2025-12-31T23:58:20Z  2026-01-01T00:00:05Z\n"
                              "  sf  h1  2025-12-31T23:59:59Z  2026-01-01T00:00:00Z\n"
                              "  sc  h2  2026-01-01T00:00:30Z  open\n"
                              "  sg  h1  2026-01-01T00:05:00Z  open\n"
                              f"{create}\n")
        self.assertEqual({c[3] for c in self.calls()}, {"sessions"})
        d = json.loads(self.ok("--run", self.log, "--json"))["telemetry"]
        self.assertEqual([s["id"] for s in d["sessions"]], ["sb", "sf", "sc", "sg"])
        self.assertEqual(d["scope_create"][-1], "NAME")

    def test_run_alone_with_no_overlap(self):
        self.data([session("sa", started=-100, ended=-50)], [])
        self.assertEqual(self.ok("--run", self.log), "telemetry: run 2026-01-01T00:00:00+00:00 to "
                                                     "2026-01-01T00:05:00+00:00\nsessions overlapping the run: 0\n")

    def test_a_run_log_in_a_protected_repo_is_never_read(self):
        inside = self.dir / "vault" / "run.jsonl"
        shutil.copy(self.log, inside)
        linked = self.dir / "linked.jsonl"
        linked.symlink_to(inside)
        for path in (inside, linked):
            with self.subTest(path=path.name):
                with mock.patch("factory.telemetry.load_run") as load:
                    self.not_available("the run log is inside a repo telemetry leaves out", "--run", path)
                load.assert_not_called()

    def test_a_run_log_reached_through_a_link_and_dots_is_never_read(self):
        # hop/../run.jsonl reads vault/run.jsonl; written out it looks like the unprotected run.jsonl
        deep = self.dir / "vault" / "deep"
        deep.mkdir()
        shutil.copy(self.log, self.dir / "vault" / "run.jsonl")
        hop = self.dir / "hop"
        hop.symlink_to(deep, target_is_directory=True)
        for args in (("--run", f"{hop}/../run.jsonl"), ("--scope", "run-a", "--run", f"{hop}/../run.jsonl")):
            with self.subTest(args=args[0]):
                with mock.patch("factory.telemetry.load_run") as load:
                    self.not_available("the run log is inside a repo telemetry leaves out", *args)
                load.assert_not_called()
                self.assertFalse(self.stub_log.exists())

    def test_a_bad_ts_is_exit_2(self):
        events = [json.loads(line) for line in self.log.read_text().splitlines()]
        events[2]["ts"] = "2025-01-01T00:00:00+00:00"
        self.write_log(*events)
        code, out, err = self.tel("--scope", "run-a", "--run", self.log)
        self.assertEqual(code, 2, (out, err))
        self.assertIn("the run's window cannot be read", err)


class RowLimit(Telemetry):
    def test_more_than_twenty_rows_are_cut_after_twenty(self):
        programs = telemetry.PROGRAMS[:21]
        acts = [action(i * 3 + k + 1, "s1", f"{p} x", 1) for i, p in enumerate(programs) for k in range(3)]
        self.data([session("s1")], acts)
        d = self.scope_json()
        self.assertEqual(len(d["failing"]), 21)
        self.assertEqual(len([c for c in d["candidates"] if c["rule"] == "always-fails"]), 21)
        out = self.ok("--scope", "run-a").splitlines()
        for title, total in (("failing", len(d["failing"])), ("candidates", len(d["candidates"]))):
            with self.subTest(section=title):
                head = next(i for i, line in enumerate(out) if line.startswith(title))
                more = f"… {total - 20} more"
                rows = out[head + 1:out.index(more, head)]
                self.assertEqual(len(rows), 20, rows)


class ExitCodes(Telemetry):
    def test_usage_is_exit_2(self):
        cases = [(), ("--min-repeats", "2"), ("--run", "x", "--gap-seconds", "5"),
                 ("--scope", "run-a", "--min-repeats", "0"), ("--scope", "run-a", "--gap-seconds", "-1"),
                 ("--scope", "run-a", "--min-repeats", "two"), ("--scope", "../run-a"), ("--scope", "-x"),
                 ("--scope", "a/b"), ("--run", str(self.tmp / "missing.jsonl"))]
        for args in cases:
            with self.subTest(args=args):
                code, out, err = self.tel(*args)
                self.assertEqual(code, 2, (out, err))
                self.assertEqual(self.calls(), [])

    def test_missing_project_or_config_is_exit_2(self):
        code, _out, err = self.tel("--scope", "run-a", project=self.tmp / "nope")
        self.assertEqual(code, 2, err)
        code, _out, err = self.tel("--scope", "run-a", config=self.tmp / "nope.yml")
        self.assertEqual(code, 2, err)
        bad = self.tmp / "bad.yml"
        bad.write_text("version: 2\nproject: x\nstages: []\n")
        code, _out, err = self.tel("--scope", "run-a", config=bad)
        self.assertEqual(code, 2, err)
        self.assertEqual(self.calls(), [])

    def test_unsupported_version_is_exit_3(self):
        code, _out, err = self.tel("--scope", "run-a", config=FIXTURES / "bad-version.yml")
        self.assertEqual(code, 3, err)

    def test_never_exit_1(self):
        """Candidates are not findings: a digest full of them, and every not-available case, exit 0."""
        for extra in ({}, {"ATEL_STUB_MODE": "exit1"}, {"ATEL_STUB_MODE": "nonjson"}):
            with self.subTest(extra=extra):
                code, out, _err = self.tel("--scope", "run-a", "--min-repeats", "1", **extra)
                self.assertEqual(code, 0, out)


if __name__ == "__main__":
    unittest.main()
