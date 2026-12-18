"""next subcommand: replay a run log through transition rules."""
from __future__ import annotations

import calendar
import fcntl
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from .common import (
    FINDINGS,
    FactoryError,
    OK,
    SCHEMA_DIR,
    USAGE,
    VERSION,
    best_match,
    load_config,
    resolve_config,
)
from .globs import glob_compile, glob_match, literal_prefix
from .plan import build_plan, declared_facts
from .scorecard import StrictValidator, parse_time, plugin_version, warn
from .validate import check_config, gates_of, json_path, matches, stage_map

# --------------------------------------------------------------------------
# next: a run log, replayed through the transition rules, and the one step it allows
# --------------------------------------------------------------------------

RUN_LOG_SCHEMAS = {1: "run-log.v1.schema.json", 2: "run-log.v2.schema.json"}
RUN_LOG_VERSION = 2  # what start writes; a log keeps the version it started with
RUN_LOG_SCHEMA = RUN_LOG_SCHEMAS[RUN_LOG_VERSION]
RUN_EVENTS = ("start", "stage", "gate", "rescope", "fact", "external", "units")
STAGE_RESULTS = ("started", "passed", "failed")
GATE_ANSWERS = ("raised", "approved", "rejected", "overridden")
EXTERNAL_STATUSES = ("ok", "passed", "failed", "info")
EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
EXTERNAL_PAYLOAD_MAX_BYTES = 65536
UNIT_ID_RE = EXTERNAL_ID_RE
VERDICT_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
EVIDENCE_SHA_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
UNITS_MAX, UNIT_NEEDS_MAX, UNIT_SCOPE_MAX = 64, 16, 16
FAILURE_SCOPE_MAX, REASON_MAX, EVIDENCE_MAX = 50, 500, 256
NEXT_USAGE = """\
Read a run log and the pinned factory.yml it started with, and print the one next step:
run, loop, rescope, wait, stop or done; on a run with units, `units` or one unit's step.

  factory next --run FILE [--config PATH] [--json [--since N]]
  factory next --run FILE [--config PATH] --unit ID [--json]
  factory next --run FILE [--config PATH] --graph [--at SEQ] [--path PATH ...]
  factory next --run FILE [--config PATH] start --ask ID [--fact NAME=true|false ...] [--platforms A,B]
  factory next --run FILE [--config PATH] record (--stage ID --result started|passed|failed [--unit ID]
      | --stage ID --unit ID --result failed --verdict WORD --reason TEXT --evidence REF [--scope PATH ...]
      | --gate ID=raised|approved|rejected|overridden [--unit ID] | --rescope STAGE [--unit ID]
      | --units FILE | --units --from-plan FILE | --units --expand UNIT --add GLOB ... --reason TEXT
      | --fact NAME=true|false ... | --external TOPIC [--key KEY] [--status ok|passed|failed|info] [--data JSON])
  factory next --run FILE [--config PATH] scorecard-args [--aborted]

Only start and record write, and only to the run log, one line per call. Exit codes: 0 go on;
1 wait on a human, stop, a refused event, or a --graph --path that no unit or
more than one unit owns; 2 usage, IO, a config that does not validate or
is not the one the run started with, or a log that does not replay; 3 unsupported version."""
_run_log_schemas: dict[int, dict] = {}


class Refused(Exception):
    """An event the transition rules do not allow now. `record` exits 1 on one; a log that
    holds one does not replay (exit 2)."""


def run_log_problem(event: dict, version: int = RUN_LOG_VERSION) -> str | None:
    """How `event` fails the run-log schema of `version`, or None when it fits."""
    if version not in _run_log_schemas:
        _run_log_schemas[version] = json.loads((SCHEMA_DIR / RUN_LOG_SCHEMAS[version]).read_text(encoding="utf-8"))
    schema = _run_log_schemas[version]
    kind = event.get("event")
    if kind in RUN_EVENTS and kind in schema["$defs"]:  # check against that event's entry, so the error names the field
        schema = {k: v for k, v in schema.items() if k != "oneOf"} | {"$ref": f"#/$defs/{kind}"}
    err = best_match(StrictValidator(schema).iter_errors(event))
    return None if err is None else f"{json_path(err.absolute_path)}: {err.message}"


def next_config(arg: str | None) -> tuple[Path, str]:
    """The config file and the SHA-256 of its bytes. Reads nothing else."""
    path = resolve_config(arg)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    return path, hashlib.sha256(raw).hexdigest()


def next_load(path: Path) -> dict:
    """A config next can follow: exit 3 on an unsupported version or version 1, 2 when it does
    not validate (as for a run record, not 1 as in plan)."""
    data = load_config(path)
    if data.get("version") == 1:
        raise FactoryError(f"{path}: version 1 has no on_fail, so factory next cannot follow its loops; "
                           f"convert it with `factory migrate {path} --write`", VERSION)
    report = check_config(data, None)
    if report.errors:
        for e in report.errors:
            sys.stderr.write(f"{path}: error: {e}\n")
        raise FactoryError(f"{path} does not validate; factory next needs one that does (`factory validate {path}`)")
    for s in data["stages"]:
        s.setdefault("name", s["id"])
    return data


def fact_pairs(data: dict, raw: list[str] | None) -> dict[str, bool]:
    """The --fact pairs as given, checked against facts; a repeated name keeps its last value."""
    out: dict[str, bool] = {}
    for item in raw or []:
        name, sep, value = item.partition("=")
        if not sep or value not in ("true", "false"):
            raise FactoryError(f"--fact expects name=true or name=false, got {item!r}")
        if name not in data["facts"]:
            raise FactoryError(f"--fact {name}: not declared under facts ({', '.join(data['facts']) or 'none'})")
        out[name] = value == "true"
    return out


def next_platforms(data: dict, platforms: list[str], what: str) -> list[str]:
    known = (data.get("platforms") or {}).get("order")
    if not known:
        return platforms
    bad = [p for p in platforms if p not in known]
    if bad:
        raise FactoryError(f"{what} {','.join(bad)}: not in platforms.order ({', '.join(known)})")
    return sorted(platforms, key=known.index)


def open_run_log(path: Path, write: bool):
    """The log, open and locked on its own descriptor: shared to read, exclusive to append.
    Never creates it."""
    try:
        fh = open(path, "r+b" if write else "rb")
    except FileNotFoundError:
        raise FactoryError(f"cannot read {path}: no such file; `factory next --run {path} start` writes it") from None
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    try:
        fcntl.flock(fh, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
    except OSError as exc:
        fh.close()
        raise FactoryError(f"cannot lock {path}: {exc.strerror}") from exc
    return fh


def parse_run_log(path: Path, raw: bytes) -> list[dict]:
    """The events of a run log, each checked for shape and against the schema. Replaying them
    is separate (`replay_run`)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError(f"{path}: not valid UTF-8 ({exc.reason})") from exc
    if not text:
        raise FactoryError(f"{path}: empty; `factory next --run {path} start` writes line 1")
    lines = text.split("\n")
    if lines[-1]:
        raise FactoryError(f"{path}:{len(lines)}: the line has no newline at its end; a write was cut short")
    events = []
    version = 1  # until line 1 names one; a line 1 with none fails the version 1 schema
    for n, line in enumerate(lines[:-1], 1):
        where = f"{path}:{n}"
        try:
            ev = json.loads(line)
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            raise FactoryError(f"{where}: not a JSON object")
        kind = ev.get("event")
        if n == 1:
            if kind != "start":
                raise FactoryError(f"{where}: the first event is {kind!r}, not start")
            given = ev.get("log_version")  # a missing one is left to the schema check (exit 2)
            if type(given) is int and given not in RUN_LOG_SCHEMAS:
                raise FactoryError(f"{where}: log_version {given}; this factory reads log_version "
                                   f"{' or '.join(map(str, RUN_LOG_SCHEMAS))}", VERSION)
            if "log_version" in ev and type(given) is not int:
                raise FactoryError(f"{where}: log_version {json.dumps(given)} is not a whole number")
            if type(given) is int:
                version = given
        elif kind == "start":
            raise FactoryError(f"{where}: a second start event; one log holds one run")
        if kind not in RUN_EVENTS:
            raise FactoryError(f"{where}: unknown event {kind!r} ({', '.join(RUN_EVENTS)})")
        seq = ev.get("seq")
        if type(seq) is not int or seq != n:
            raise FactoryError(f"{where}: seq {seq!r} out of order; line {n} has seq {n}")
        problem = run_log_problem(ev, version)
        if problem:
            raise FactoryError(f"{where}: does not fit {RUN_LOG_SCHEMAS[version]}: {problem}")
        events.append(ev)
    return events


def check_pin(config: Path, digest: str, first: dict) -> None:
    then = first["factory_sha256"]
    if then != digest:
        raise FactoryError(f"{config} is not the file this run started with ({then[:12]} then, {digest[:12]} now); "
                           "pass the pinned copy")


def action_text(act: dict) -> str:
    """`run stage=x attempt=1 of=2 state=ready`: the JSON fields, with attempts and rescopes as `of`.
    A list prints comma-joined, `-` when empty. `failure` prints only its verdict and evidence,
    just before `routed`."""
    parts = [act["action"]]
    for key, value in act.items():
        if key in ("action", "failure"):
            continue
        if key == "routed" and act.get("failure"):
            parts += [f"verdict={act['failure']['verdict']}", f"evidence={act['failure']['evidence']}"]
        if isinstance(value, list):
            value = ",".join(value) or "-"
        parts.append(f"{'of' if key in ('attempts', 'rescopes') else key}={value}")
    return " ".join(parts)


class RunState:
    """A run rebuilt from its log by replaying each event through the transition rules.
    Nothing here is stored."""

    def __init__(self, data: dict, start: dict):
        self.data = data
        self.stages = stage_map(data)
        self.order = [s["id"] for s in data["stages"]]
        self.gates = {g["id"]: g for g in gates_of(data)}
        strikes = data["limits"]["two_strikes"]
        self.m, self.r = strikes["attempts"], strikes["rescopes"]
        asks = [a["id"] for a in data["asks"]]
        if start["ask"] not in asks:
            raise FactoryError(f"ask {start['ask']!r}: not an ask in factory.yml ({', '.join(asks)})")
        self.ask = start["ask"]
        self.version = start.get("log_version", 1)
        self._graph: dict | None = None  # the unit graph for self.kept and self.declared, built on demand
        self.platforms = next_platforms(data, list(start["platforms"]), "platform")
        self.given: dict[str, bool] = {}
        self.set_facts(start["facts"])
        self.passed: set[str] = {"start"} if "start" in self.stages else set()
        self.running: str | None = None
        self.sent_back: dict[str, str] = {}  # target -> the later stage that sent work back to it
        self.fails: dict[str, int] = {}  # per target, since its last rescope
        self.rescopes: dict[str, int] = {}
        self.reached_from: dict[str, str] = {}  # per target: the stage whose failure took fails to m
        self.cleared: set[str] = set()
        self.raised: set[str] = set()
        self.rejected_before: str | None = None
        # what scorecard-args reports
        self.started: list[str] = []
        self.failed: dict[str, int] = {}
        self.strikes: dict[str, int] = {}
        self.answers: dict[str, list[str]] = {}
        # units: off until the first units event; from then on every count above is keyed by unit
        # id, and a stage with no declared units is the one unit named after it
        self.units_on = False
        self.declared: dict[str, dict] = {}  # unit id -> {id, stage, needs, scope}, in declaration order
        self.scope_log: dict[str, list[tuple[int | None, list[str]]]] = {}  # unit id -> (seq, globs added), oldest first
        self.active: set[str] = set()  # the running units
        self.last_failure: dict[str, dict] = {}  # per target unit: the failure that last raised its fails
        self.cause: dict[str, tuple[str, dict | None]] = {}  # per sent-back unit: (routed, failure or None)

    def check_fact_names(self, facts: dict) -> None:
        unknown = [k for k in facts if k not in self.data["facts"]]
        if unknown:
            raise FactoryError(f"fact {', '.join(unknown)}: not declared under facts "
                               f"({', '.join(self.data['facts']) or 'none'})")

    def plan_with(self, facts: dict) -> tuple[dict, dict, list[str], list[str]]:
        """The given facts, all facts, kept and skipped once `facts` are added; changes nothing."""
        given = {**self.given, **facts}
        merged = {**declared_facts(self.data), **given}
        plan = build_plan(self.data, self.ask, merged, self.platforms)
        return given, merged, plan["kept"], plan["skipped"]

    def set_facts(self, facts: dict) -> None:
        self.check_fact_names(facts)
        self.given, self.facts, self.kept, self.skipped = self.plan_with(facts)
        self._graph = None

    def target(self, sid: str, kept: list[str] | None = None) -> str:
        to = self.stages[sid].get("on_fail")
        return to if to in (self.kept if kept is None else kept) else sid

    def applicable_gates(self) -> list[dict]:
        return [g for g in gates_of(self.data) if g["stage"] in self.kept and matches(g.get("when"), self.facts)]

    def next_stage(self) -> str | None:
        return next((s for s in self.kept if s not in self.passed), None)

    def action(self) -> dict:
        if self.units_on:
            return self.units_action()
        targets = [t for t in self.order if t in self.kept]  # a count left behind by a fact event is not read
        for t in targets:
            if self.fails.get(t, 0) >= self.m and self.rescopes.get(t, 0) >= self.r:
                return {"action": "stop", "stage": t, "from": self.reached_from[t], "reason": "strikes-exhausted"}
        if self.rejected_before:
            g = self.gates[self.rejected_before]
            return {"action": "stop", "gate": g["id"], "stage": g["stage"], "reason": "gate-rejected"}
        for t in targets:
            if self.fails.get(t, 0) >= self.m:
                return {"action": "rescope", "stage": t, "from": self.reached_from[t],
                        "left": self.r - self.rescopes.get(t, 0), "rescopes": self.r}
        x = self.next_stage()
        upto = self.kept.index(x) if x else len(self.kept)
        gates = self.applicable_gates()
        waiting = (
            next((g for g in gates if g["at"] == "on-finding" and g["id"] in self.raised), None)
            or next((g for g in gates if g["at"] == "after" and g["stage"] in self.passed
                     and self.kept.index(g["stage"]) < upto and g["id"] not in self.cleared), None)
            or next((g for g in gates if g["at"] == "before" and g["stage"] == x and g["id"] not in self.cleared), None)
        )
        if waiting:
            return {"action": "wait", "gate": waiting["id"], "stage": waiting["stage"], "at": waiting["at"],
                    "approver": waiting["approver"]}
        if x is None:
            return {"action": "done"}
        if self.running != x and x in self.sent_back:
            return {"action": "loop", "from": self.sent_back[x], "to": x,
                    "attempt": self.fails.get(self.target(x), 0) + 1,
                    "attempts": self.m}
        return {"action": "run", "stage": x, "attempt": self.fails.get(self.target(x), 0) + 1, "attempts": self.m,
                "state": "running" if self.running == x else "ready"}

    def send_back(self, sid: str, target: str) -> None:
        """From `sid` to its target: every kept stage between them is not passed and not running,
        and their gates are asked again."""
        i, j = sorted((self.kept.index(target), self.kept.index(sid)))
        span = self.kept[i:j + 1]
        for s in span:
            self.passed.discard(s)
            self.sent_back.pop(s, None)
            if self.running == s:
                self.running = None
        for gid, g in self.gates.items():
            if g["stage"] in span:
                self.cleared.discard(gid)
                self.raised.discard(gid)
        if target != sid:
            self.sent_back[target] = sid

    def apply(self, ev: dict) -> None:
        """Apply one event, or raise Refused and change nothing. An id the config lacks raises
        FactoryError (exit 2) before any rule is consulted."""
        kind = ev["event"]
        if kind in ("stage", "rescope") and ev["stage"] not in self.stages:
            raise FactoryError(f"stage {ev['stage']!r}: not a stage in factory.yml ({', '.join(self.stages)})")
        if kind == "gate" and ev["gate"] not in self.gates:
            raise FactoryError(f"gate {ev['gate']!r}: not a gate in factory.yml ({', '.join(self.gates) or 'none'})")
        if kind == "fact":
            self.check_fact_names(ev["facts"])
        if (kind == "units" or "unit" in ev) and self.version < 2:
            raise Refused(f"this run is log_version {self.version}; units need a run started on log_version 2")
        if "unit" in ev and not self.units_on:
            raise Refused("this run declares no units; `record --units FILE` declares them")
        act = self.action()
        self.check_open(act)
        if kind == "units" and "expand" in ev:
            self.expand(ev["expand"])
            self.scope_log[ev["expand"]["unit"]].append((ev.get("seq"), list(ev["expand"]["add"])))
        elif kind == "units":
            self.declare(ev["units"])
            for u in ev["units"]:
                self.scope_log[u["id"]] = [(ev.get("seq"), list(u["scope"]))]
        elif self.units_on:
            self._apply_units(ev)
        elif kind == "stage":
            self._stage(ev["stage"], ev["result"], act)
        elif kind == "rescope":
            t = ev["stage"]
            if not (act["action"] == "rescope" and act["stage"] == t):
                raise Refused(f"no rescope of {t} is offered")
            self.rescopes[t] = self.rescopes.get(t, 0) + 1
            self.fails[t] = 0
        elif kind == "gate":
            self._gate(self.gates[ev["gate"]], ev["outcome"], act)
        elif kind == "fact":
            if self.running:
                raise Refused(f"{self.running} is running; record a fact between stages")
            kept = self.plan_with(ev["facts"])[2]
            moved = [s for s in self.order if self.failed.get(s) and self.target(s) != self.target(s, kept)]
            if moved:
                raise Refused(f"it would move the on_fail target of {', '.join(moved)}, which already failed, "
                              "and split its strike count")
            self.set_facts(ev["facts"])
        elif kind == "external":
            # Recorded on the run's timeline while open; changes no stage, gate or strike state.
            pass

    @staticmethod
    def check_open(act: dict) -> None:
        """Refuse a record once the run-level action `act` says the run is over."""
        if act["action"] == "stop":
            raise Refused("the run has stopped; another try needs a new run log")
        if act["action"] == "done":
            raise Refused("the run is done")

    def _stage(self, sid: str, result: str, act: dict) -> None:
        if result == "started":
            if not ((act["action"] == "run" and act["stage"] == sid and act["state"] == "ready")
                    or (act["action"] == "loop" and act["to"] == sid)):
                if sid not in self.kept:
                    raise Refused(f"{sid} is not in this run's plan")
                if self.running == sid:
                    raise Refused(f"{sid} is already running")
                raise Refused(f"{sid} is not the next step")
            self.running = sid
            self.sent_back.pop(sid, None)
            if sid not in self.started:
                self.started.append(sid)
            return
        if self.running != sid:
            raise Refused(f"{sid} is not running")
        if act["action"] == "wait":
            raise Refused(f"gate {act['gate']} is waiting for an answer")
        self.running = None
        if result == "passed":
            self.passed.add(sid)
            return
        t = self.target(sid)
        self.failed[sid] = self.failed.get(sid, 0) + 1
        self.fails[t] = self.fails.get(t, 0) + 1
        if self.fails[t] == self.m:
            self.strikes[t] = self.strikes.get(t, 0) + 1
            self.reached_from[t] = sid
        self.send_back(sid, t)

    def _gate(self, g: dict, outcome: str, act: dict) -> None:
        gid, at = g["id"], g["at"]
        if outcome == "raised":
            if at != "on-finding":
                raise Refused(f"{gid} is a {at} gate; only an on-finding gate is raised")
            if g["stage"] not in self.kept or not matches(g.get("when"), self.facts):
                raise Refused(f"{gid} does not apply to this run")
            if self.running != g["stage"]:
                raise Refused(f"{g['stage']} is not running")
            self.raised.add(gid)
            self.cleared.discard(gid)
            return
        if not (act["action"] == "wait" and act["gate"] == gid):
            raise Refused(f"{gid} is not waiting for an answer")
        self.answers.setdefault(gid, []).append(outcome)
        self.raised.discard(gid)
        if outcome in ("approved", "overridden"):
            self.cleared.add(gid)
        elif at == "before":
            self.rejected_before = gid
        else:  # after, on-finding: the work goes back; fails does not change
            self.send_back(g["stage"], self.target(g["stage"]))

    # ---------------------------------------------------------------- units

    def unit_stage(self, u: str) -> str:
        return self.declared[u]["stage"] if u in self.declared else u

    def build_graph(self, kept: list[str], declared: dict[str, dict]) -> dict[str, dict]:
        """Every unit of the kept stages, in stage order: the declared ones with their needs
        filled in by the two order rules, and one unit named after each undeclared stage."""
        by_stage: dict[str, list[dict]] = {s: [] for s in kept}
        for u in declared.values():
            if u["stage"] in by_stage:
                by_stage[u["stage"]].append(u)
        graph: dict[str, dict] = {}
        prev: list[str] = []  # the units of the nearest earlier kept stage
        for s in kept:
            here = []
            for u in by_stage[s] or [{"id": s, "stage": s, "needs": [], "scope": []}]:
                needs = list(u["needs"])
                if not any(n in graph and graph[n]["stage"] != s for n in needs):
                    needs += [p for p in prev if p not in needs]
                graph[u["id"]] = {"stage": s, "needs": needs, "scope": list(u["scope"]),
                                  "declared": u["id"] in declared}
                here.append(u["id"])
            prev = here
        return graph

    def graph(self) -> dict[str, dict]:
        if self._graph is None:
            self._graph = self.build_graph(self.kept, self.declared)
            self._anc: dict[str, list[str]] = {}
        return self._graph

    @staticmethod
    def _ancestors(graph: dict[str, dict], uid: str) -> list[str]:
        """Every unit `uid` needs, directly or through other units, in graph order. The graph
        is acyclic and every need names a unit (graph_problem has passed)."""
        seen: set[str] = set()
        stack = list(graph[uid]["needs"])
        while stack:
            n = stack.pop()
            if n not in seen:
                seen.add(n)
                stack.extend(graph[n]["needs"])
        return [u for u in graph if u in seen]

    def ancestors(self, uid: str) -> list[str]:
        graph = self.graph()
        if uid not in self._anc:
            self._anc[uid] = self._ancestors(graph, uid)
        return self._anc[uid]

    def graph_problem(self, graph: dict[str, dict], kept: list[str]) -> str | None:
        """The first way `graph` breaks the unit rules, or None: a need that names no unit, a
        need on a later stage, a cycle, or a unit with no unit of its target stage behind it."""
        pos = {s: i for i, s in enumerate(kept)}
        for uid, u in graph.items():
            for n in u["needs"]:
                if n not in graph:
                    return f"unit {uid} needs {n}, which names no unit of this run's plan"
                if pos[graph[n]["stage"]] > pos[u["stage"]]:
                    return f"unit {uid} ({u['stage']}) needs {n}, a unit of the later stage {graph[n]['stage']}"
        state: dict[str, int] = {}  # 1 on the path, 2 done
        for root in graph:
            if root in state:
                continue
            path, stack = [root], [iter(graph[root]["needs"])]
            state[root] = 1
            while stack:
                n = next(stack[-1], None)
                if n is None:
                    state[path.pop()] = 2
                    stack.pop()
                elif state.get(n) == 1:
                    cycle = path[path.index(n):] + [n]
                    return f"units {' -> '.join(cycle)} form a cycle"
                elif n not in state:
                    state[n] = 1
                    path.append(n)
                    stack.append(iter(graph[n]["needs"]))
        for uid, u in graph.items():
            t = self.target(u["stage"], kept)
            if t != u["stage"] and not any(graph[a]["stage"] == t for a in self._ancestors(graph, uid)):
                return (f"unit {uid} ({u['stage']}, on_fail {t}) needs no unit of {t}, so its failure "
                        "would have no unit to go back to")
        return None

    def declare(self, units: list[dict]) -> None:
        """A units event: state refusals first (exit 1), then the file's checks (exit 2)."""
        for s in dict.fromkeys(u["stage"] for u in units):
            if any(d["stage"] == s for d in self.declared.values()):
                raise Refused(f"{s} already has declared units; a stage is declared once")
            if s in self.started or s in self.passed:
                raise Refused(f"{s} already has a result; declare a stage's units before any of them starts")
        seen: set[str] = set()
        for u in units:
            uid, s = u["id"], u["stage"]
            if uid in seen or uid in self.declared:
                raise FactoryError(f"unit {uid}: a duplicate id")
            seen.add(uid)
            if uid in self.stages:
                raise FactoryError(f"unit {uid}: the id of a stage; a unit id is not a stage id")
            if s not in self.kept:
                raise FactoryError(f"unit {uid}: stage {s} is not in this run's plan ({', '.join(self.kept)})")
            bad = [g for g in u["scope"] if glob_compile(g) is None]
            if bad:
                raise FactoryError(f"unit {uid}: scope {bad[0]!r} can match no path (a leading '/' or a '..' segment)")
        declared = {**self.declared, **{u["id"]: dict(u) for u in units}}
        problem = self.graph_problem(self.build_graph(self.kept, declared), self.kept)
        if problem:
            raise FactoryError(problem)
        if not self.units_on:  # stage ids are unit ids, so every count carries over as it is
            self.units_on = True
            if self.running:
                self.active.add(self.running)
            self.running = None
        self.declared = declared
        self._graph = None

    def expand(self, exp: dict) -> None:
        """An expand event: add globs to the scope of one running declared unit. The unit's
        attempts, strikes, needs and timing stay as they are; only failure routing sees the
        new paths, from this event on."""
        if not self.units_on:
            raise Refused("this run declares no units; `record --units FILE` declares them")
        uid, add = exp["unit"], exp["add"]
        graph = self.graph()
        if uid not in graph:
            if uid in self.declared:
                raise FactoryError(f"unit {uid}: its stage {self.declared[uid]['stage']} is not in this run's plan")
            raise FactoryError(f"unit {uid}: not a unit of this run")
        if uid not in self.declared:
            raise FactoryError(f"unit {uid}: the one unit of an undeclared stage owns every path; nothing to widen")
        cur = self.declared[uid]["scope"]
        if not cur:
            raise FactoryError(f"unit {uid}: no scope, so it owns every path; nothing to widen")
        act = self.unit_action(uid)
        if not (act["action"] == "run" and act["state"] == "running"):
            why = {"done": "has passed; its result stands for the scope it had",
                   "stop": "has stopped", "rescope": "waits for a rescope",
                   "wait": f"waits for gate {act.get('gate')}",
                   "hold": f"waits for {', '.join(act.get('needs', []))}"}.get(act["action"], "is not running; start it first")
            raise Refused(f"unit {uid} {why}; only a running unit's scope widens")
        seen: set[str] = set()
        for g in add:
            if g in cur or g in seen:
                raise FactoryError(f"unit {uid}: {g!r} is already in its scope")
            seen.add(g)
            compiled = glob_compile(g)
            if compiled is None:
                raise FactoryError(f"unit {uid}: {g!r} can match no path (a leading '/' or a '..' segment)")
            if not literal_prefix(compiled):
                raise FactoryError(f"unit {uid}: {g!r} has no literal first segment, so it reaches across the "
                                   "repository; name the directory or file the unit gains")
        if len(cur) + len(add) > UNIT_SCOPE_MAX:
            raise FactoryError(f"unit {uid}: its scope would hold {len(cur) + len(add)} globs, over {UNIT_SCOPE_MAX}")
        # A new dict and list: the earlier units event shares the old scope list.
        self.declared = {**self.declared, uid: {**self.declared[uid], "scope": [*cur, *add]}}
        self._graph = None

    # ---------------------------------------------------------------- read-only queries

    def scope_at(self, uid: str, seq: int | None = None) -> list[str] | None:
        """The scope of declared unit `uid` as it stood after line `seq` (now when None), or None
        when the unit had not been declared by then."""
        steps = [add for at, add in self.scope_log.get(uid, []) if seq is None or at is None or at <= seq]
        return [g for add in steps for g in add] if steps else None

    def units_query(self) -> list[dict]:
        """One record per unit of the graph, in graph order: stage, needs (with the order rules
        applied) and the needs as declared, scope now and how it grew, and status: the unit's
        action, or for a run action its state (ready or running). Empty on a run without units."""
        if not self.units_on:
            return []
        out = []
        for uid, u in self.graph().items():
            act = self.unit_action(uid)
            status = act["state"] if act["action"] == "run" else act["action"]
            out.append({"id": uid, "stage": u["stage"], "declared": u["declared"], "needs": list(u["needs"]),
                        "declared_needs": list(self.declared[uid]["needs"]) if u["declared"] else [],
                        "scope": list(u["scope"]), "status": status,
                        "scope_history": [{"seq": at, "add": list(add)} for at, add in self.scope_log.get(uid, [])]})
        return out

    def owners(self, paths: list[str], seq: int | None = None,
               cutoffs: dict[str, int] | None = None) -> dict:
        """Which declared units own each path by scope as it stood after line `seq`, or for a unit
        named in `cutoffs`, after its own line there. A unit with an empty scope owns no path
        here; it is listed under `unscoped`, and so is left to the caller. `unowned` lists paths
        no unit owns, `overlaps` paths more than one unit owns."""
        cutoffs = cutoffs or {}
        scopes = {u: self.scope_at(u, cutoffs.get(u, seq)) for u in self.scope_log}
        scopes = {u: sc for u, sc in scopes.items() if sc is not None}
        owned = {p: [u for u, sc in scopes.items() if any(glob_match(g, p) for g in sc)] for p in paths}
        return {"paths": owned, "unowned": [p for p, us in owned.items() if not us],
                "overlaps": {p: us for p, us in owned.items() if len(us) > 1},
                "unscoped": [u for u, sc in scopes.items() if not sc]}

    def units_of(self, stage: str) -> list[str]:
        return [u for u, x in self.graph().items() if x["stage"] == stage]

    def candidates(self, uid: str) -> list[str]:
        """The units a failure of `uid` can go back to: itself when its stage is its own target,
        else the units of the target stage it needs."""
        s = self.graph()[uid]["stage"]
        t = self.target(s)
        if t == s:
            return [uid]
        return [a for a in self.ancestors(uid) if self.graph()[a]["stage"] == t]

    def attempt(self, uid: str) -> int:
        return max(self.fails.get(c, 0) for c in self.candidates(uid)) + 1

    def route(self, uid: str, scope: list[str]) -> tuple[list[str], str]:
        cands = self.candidates(uid)
        if cands == [uid]:
            return cands, "all"
        if scope:
            graph = self.graph()
            hit = [c for c in cands
                   if not graph[c]["scope"] or any(glob_match(g, p) for g in graph[c]["scope"] for p in scope)]
            if hit:
                return hit, "scope"
        return cands, "all"

    def _barriers(self, uid: str) -> list[dict]:
        """The after gates, not cleared, of an earlier stage `uid` is behind."""
        graph = self.graph()
        s = graph[uid]["stage"]
        behind = {graph[a]["stage"] for a in self.ancestors(uid)} - {s}
        return [g for g in self.applicable_gates()
                if g["at"] == "after" and g["stage"] in behind and g["id"] not in self.cleared]

    def blockers(self, uid: str) -> list[str]:
        """The units `uid` waits for: its needs that have not passed, then the open units of a
        stage whose after gate holds it."""
        out = [n for n in self.graph()[uid]["needs"] if n not in self.passed]
        for g in self._barriers(uid):
            out += [x for x in self.units_of(g["stage"]) if x not in self.passed and x not in out]
        return out

    def unit_gate(self, uid: str) -> dict | None:
        """The gate `uid` waits on, or None. Only for a unit that has not passed."""
        s = self.graph()[uid]["stage"]
        gates = self.applicable_gates()
        for g in gates:
            if g["at"] == "on-finding" and g["stage"] == s and g["id"] in self.raised:
                return g
        for g in self._barriers(uid):
            if all(x in self.passed for x in self.units_of(g["stage"])):
                return g
        if uid not in self.active and not self.blockers(uid):
            for g in gates:
                if g["at"] == "before" and g["stage"] == s and g["id"] not in self.cleared:
                    return g
        return None

    def waiting_gates(self) -> list[dict]:
        """The gates waiting for an answer: each gate a unit waits on, and an after gate whose
        stage has passed in full even when no unit is behind it."""
        held = {g["id"] for u in self.graph() if u not in self.passed and (g := self.unit_gate(u))}
        out = []
        for g in self.applicable_gates():
            units = self.units_of(g["stage"])
            if g["id"] in held or (g["at"] == "after" and g["id"] not in self.cleared
                                   and units and all(x in self.passed for x in units)):
                out.append(g)
        return out

    def _with_failure(self, act: dict, failure: dict | None) -> dict:
        if failure:
            act["failure"] = failure
        return act

    def unit_action(self, uid: str) -> dict:
        """The first action that applies to one unit: stop, rescope, done, wait, hold, run or loop."""
        s = self.graph()[uid]["stage"]
        fails = self.fails.get(uid, 0)
        if fails >= self.m and self.rescopes.get(uid, 0) >= self.r:
            return self._with_failure({"action": "stop", "stage": s, "unit": uid, "from": self.reached_from[uid],
                                       "reason": "strikes-exhausted"}, self.last_failure.get(uid))
        if self.rejected_before:
            g = self.gates[self.rejected_before]
            return {"action": "stop", "gate": g["id"], "stage": g["stage"], "reason": "gate-rejected"}
        if fails >= self.m:
            return self._with_failure({"action": "rescope", "stage": s, "unit": uid, "from": self.reached_from[uid],
                                       "left": self.r - self.rescopes.get(uid, 0), "rescopes": self.r},
                                      self.last_failure.get(uid))
        if uid in self.passed:
            return {"action": "done", "unit": uid}
        g = self.unit_gate(uid)
        if g:
            return {"action": "wait", "gate": g["id"], "stage": g["stage"], "unit": uid, "at": g["at"],
                    "approver": g["approver"]}
        open_needs = self.blockers(uid)
        if open_needs:
            return {"action": "hold", "stage": s, "unit": uid, "needs": open_needs}
        if uid not in self.active and uid in self.sent_back:
            routed, failure = self.cause.get(uid, ("all", None))
            return self._with_failure({"action": "loop", "from": self.sent_back[uid], "to": uid,
                                       "attempt": self.attempt(uid), "attempts": self.m, "routed": routed}, failure)
        return {"action": "run", "stage": s, "unit": uid, "attempt": self.attempt(uid), "attempts": self.m,
                "state": "running" if uid in self.active else "ready"}

    def units_action(self) -> dict:
        """The run-level action of a run with units: a stop, done, or one `units` line."""
        acts = {u: self.unit_action(u) for u in self.graph()}
        stopped = [u for u, a in acts.items() if a["action"] == "stop" and a["reason"] == "strikes-exhausted"]
        if self.rejected_before:
            if stopped:
                return acts[stopped[0]]
            g = self.gates[self.rejected_before]
            return {"action": "stop", "gate": g["id"], "stage": g["stage"], "reason": "gate-rejected"}
        gates = [g["id"] for g in self.waiting_gates()]
        ready = [u for u, a in acts.items() if a["action"] == "loop" or (a["action"] == "run" and a["state"] == "ready")]
        running = [u for u, a in acts.items() if a["action"] == "run" and a["state"] == "running"]
        if not ready and not running and not gates:
            if stopped:
                return acts[stopped[0]]
            if all(a["action"] == "done" for a in acts.values()):
                return {"action": "done"}
        done = sum(1 for a in acts.values() if a["action"] == "done")
        return {"action": "units", "ready": ready, "running": running,
                "held": len(acts) - done - len(ready) - len(running) - len(stopped), "gates": gates,
                "stopped": stopped}

    def _unit_of(self, stage: str, uid: str | None) -> str:
        """The unit an event names: --unit as given, else the one unit of an undeclared stage."""
        graph = self.graph()
        if uid is None:
            if any(d["stage"] == stage for d in self.declared.values()):
                raise Refused(f"{stage} has declared units; name one with --unit")
            if stage not in graph:
                raise Refused(f"{stage} is not in this run's plan")
            return stage
        if uid not in graph:
            if uid in self.declared:
                raise FactoryError(f"unit {uid}: its stage {self.declared[uid]['stage']} is not in this run's plan")
            raise FactoryError(f"unit {uid}: not a unit of this run")
        if graph[uid]["stage"] != stage:
            raise FactoryError(f"unit {uid} is a unit of {graph[uid]['stage']}, not {stage}")
        return uid

    def unit_send_back(self, sources: dict[str, str], routed: str, failure: dict | None) -> None:
        """Each target unit (a key of `sources`) and every unit behind it is not passed and not
        running, and the gates of their stages are asked again. Every other unit keeps its state.
        A raised gate still waits for its answer while a unit of its stage outside the set runs:
        it is not keyed by unit, so that unit may be the one it holds."""
        graph = self.graph()
        targets = set(sources)
        back = [u for u in graph if u in targets or targets & set(self.ancestors(u))]
        for u in back:
            self.passed.discard(u)
            self.active.discard(u)
            self.sent_back.pop(u, None)
            self.cause.pop(u, None)
        stages = {graph[u]["stage"] for u in back}
        for gid, g in self.gates.items():
            if g["stage"] in stages:
                self.cleared.discard(gid)
                if not any(u in self.active for u in self.units_of(g["stage"])):
                    self.raised.discard(gid)
        for t, src in sources.items():
            if t != src:
                self.sent_back[t] = src
                self.cause[t] = (routed, failure)

    def _apply_units(self, ev: dict) -> None:
        kind = ev["event"]
        if kind == "stage":
            uid = self._unit_of(ev["stage"], ev.get("unit"))
            self._unit_result(uid, ev)
        elif kind == "rescope":
            uid = self._unit_of(ev["stage"], ev.get("unit"))
            if self.unit_action(uid)["action"] != "rescope":
                raise Refused(f"no rescope of {uid} is offered")
            self.rescopes[uid] = self.rescopes.get(uid, 0) + 1
            self.fails[uid] = 0
        elif kind == "gate":
            self._unit_gate_event(self.gates[ev["gate"]], ev["outcome"], ev.get("unit"))
        elif kind == "fact":
            if self.active:
                names = [u for u in self.graph() if u in self.active]
                raise Refused(f"{', '.join(names)} {'is' if len(names) == 1 else 'are'} running; "
                              "record a fact when no unit runs")
            kept = self.plan_with(ev["facts"])[2]
            failed_stages = {self.unit_stage(u) for u, n in self.failed.items() if n}
            moved = [s for s in self.order if s in failed_stages and self.target(s) != self.target(s, kept)]
            if moved:
                raise Refused(f"it would move the on_fail target of {', '.join(moved)}, which already failed, "
                              "and split its strike count")
            problem = self.graph_problem(self.build_graph(kept, self.declared), kept)
            if problem:
                raise Refused(f"under the new plan {problem}")
            self.set_facts(ev["facts"])
        # external: on the run's timeline only

    def _unit_result(self, uid: str, ev: dict) -> None:
        result = ev["result"]
        act = self.unit_action(uid)
        if result == "started":
            if not ((act["action"] == "run" and act["state"] == "ready") or act["action"] == "loop"):
                reason = {"stop": f"{uid} has stopped", "rescope": f"{uid} waits for a rescope",
                          "done": f"{uid} has passed", "run": f"{uid} is already running",
                          "wait": f"gate {act.get('gate')} is waiting for an answer",
                          "hold": f"{uid} waits for {','.join(act.get('needs', []))}"}[act["action"]]
                raise Refused(reason)
            self.active.add(uid)
            self.sent_back.pop(uid, None)
            self.cause.pop(uid, None)
            s = self.graph()[uid]["stage"]
            if s not in self.started:
                self.started.append(s)
            return
        if uid not in self.active:
            raise Refused(f"{uid} is not running")
        if act["action"] == "wait":
            raise Refused(f"gate {act['gate']} is waiting for an answer")
        self.active.discard(uid)
        if result == "passed":
            self.passed.add(uid)
            return
        self.failed[uid] = self.failed.get(uid, 0) + 1
        failure = None
        if "verdict" in ev:
            failure = {"unit": uid, "verdict": ev["verdict"], "reason": ev["reason"], "evidence": ev["evidence"],
                       "scope": list(ev.get("scope", []))}
        targets, routed = self.route(uid, ev.get("scope", []))
        for t in targets:
            self.fails[t] = self.fails.get(t, 0) + 1
            if failure:
                self.last_failure[t] = failure
            else:
                self.last_failure.pop(t, None)
            if self.fails[t] == self.m:
                self.strikes[t] = self.strikes.get(t, 0) + 1
                self.reached_from[t] = uid
        self.unit_send_back({t: uid for t in targets}, routed, failure)

    def _unit_gate_event(self, g: dict, outcome: str, uid: str | None) -> None:
        gid, at = g["id"], g["at"]
        if uid is not None:
            if at == "before":
                raise Refused(f"{gid} is a before gate; no unit of {g['stage']} has started, so --unit names nothing to send back")
            self._unit_of(g["stage"], uid)
        if outcome == "raised":
            if at != "on-finding":
                raise Refused(f"{gid} is a {at} gate; only an on-finding gate is raised")
            if g["stage"] not in self.kept or not matches(g.get("when"), self.facts):
                raise Refused(f"{gid} does not apply to this run")
            if not any(u in self.active for u in self.units_of(g["stage"])):
                raise Refused(f"no unit of {g['stage']} is running")
            self.raised.add(gid)
            self.cleared.discard(gid)
            return
        if gid not in [w["id"] for w in self.waiting_gates()]:
            raise Refused(f"{gid} is not waiting for an answer")
        self.answers.setdefault(gid, []).append(outcome)
        self.raised.discard(gid)
        if outcome in ("approved", "overridden"):
            self.cleared.add(gid)
        elif at == "before":
            self.rejected_before = gid
        else:  # after, on-finding: back as a failure with no --scope would send it; fails does not change
            sources: dict[str, str] = {}
            for u in [uid] if uid else self.units_of(g["stage"]):
                for t in self.candidates(u):
                    sources.setdefault(t, u)
            self.unit_send_back(sources, "all", None)

    def scorecard_args(self, act: dict) -> list[str]:
        status = {"done": "completed", "stop": "failed"}.get(act["action"], "aborted")
        stages = (["start"] if "start" in self.stages else []) + [s for s in self.started if s != "start"]
        out = ["--status", status, "--stages", ",".join(stages)]
        skipped = [s for s in self.order if s in self.skipped and s not in self.started]
        if skipped:
            out += ["--skipped", ",".join(skipped)]
        for gid in self.gates:
            if self.answers.get(gid):
                out += ["--gate", f"{gid}={','.join(self.answers[gid])}"]
        # a stage's units fold into the stage's key: the largest count among them (a stage with no
        # declared units is its own one unit, so this is the stage's count)
        ended = act["from"] if act.get("reason") == "strikes-exhausted" else None
        loops: dict[str, int] = {}
        for u, n in self.failed.items():
            s = self.unit_stage(u)
            loops[s] = max(loops.get(s, 0), n - (1 if u == ended else 0))
        strikes: dict[str, int] = {}
        for u, n in self.strikes.items():
            s = self.unit_stage(u)
            strikes[s] = max(strikes.get(s, 0), n)
        for s in self.order:
            if loops.get(s, 0) > 0:
                out += ["--loop", f"{s}={loops[s]}"]
        for t in self.order:
            if strikes.get(t):
                out += ["--strike", f"{t}={strikes[t]}"]
        return out


def replay_run(path: Path, events: list[dict], data: dict, trace: list[dict] | None = None) -> RunState:
    try:
        run = RunState(data, events[0])
    except FactoryError as exc:
        raise FactoryError(f"{path}:1: {exc}", exc.code) from exc
    if trace is not None:
        trace.append({"seq": events[0]["seq"], "event": events[0], "next": run.action()})
    for n, ev in enumerate(events[1:], 2):
        try:
            run.apply(ev)
        except Refused as exc:
            raise FactoryError(f"{path}:{n}: {exc}") from exc
        except FactoryError as exc:
            raise FactoryError(f"{path}:{n}: {exc}", exc.code) from exc
        if trace is not None:
            trace.append({"seq": ev["seq"], "event": ev, "next": run.action()})
    return run


def replay_file(path: Path | str, config: str | Path | None = None,
                upto: int | None = None) -> tuple[RunState, list[dict]]:
    """Replay a run log read-only, as `factory next --run` does: the config (`config`, else
    discovered as for --config), the log under a shared lock, the pin, then every event, or the
    first `upto` (seq 1 to upto). Returns the state and every event of the log, so len() is the
    tip. Raises FactoryError."""
    path = Path(path)
    conf, digest = next_config(None if config is None else str(config))
    with open_run_log(path, False) as fh:
        events = parse_run_log(path, fh.read())
    check_pin(conf, digest, events[0])
    data = next_load(conf)
    if upto is not None and not 1 <= upto <= len(events):
        raise FactoryError(f"--at {upto}: {path} holds seq 1 to {len(events)}")
    return replay_run(path, events[:upto] if upto is not None else events, data), events


# --------------------------------------------------------------------------
# timing: each interval between two events, counted by the step after the first
# --------------------------------------------------------------------------

# record field, scorecard-args flag, and the key of an interval that feeds it
TIMING_MAPS = (("stage_duration_s", "--stage-duration", "duration"), ("stage_retry_s", "--stage-retry", "retry"),
               ("stage_queue_s", "--stage-queue", "queue"), ("gate_wait_s", "--gate-wait", "gates"),
               ("human_wait_s", "--human-wait", "human"), ("role_wait_s", "--role-wait", "role"))


def ts_problem(path: Path, events: list[dict]) -> str | None:
    """The warning for the first `ts` that does not parse or is earlier than the line before it;
    None when every `ts` can be timed. Equal times are fine."""
    prev = None
    for n, ev in enumerate(events, 1):
        t = parse_time(ev.get("ts"))
        if t is None:
            return f"{path}:{n}: ts does not parse; timing left out"
        if prev is not None and t < prev:
            return f"{path}:{n}: ts is earlier than line {n - 1}; timing left out"
        prev = t
    return None


def _first(items) -> list:
    return list(dict.fromkeys(items))


def run_intervals(events: list[dict], trace: list[dict], run: RunState) -> list[dict]:
    """One entry per pair of consecutive events: `start` and `end` in whole seconds since the epoch,
    and the stages and gates the interval counts toward, from the step after the earlier event
    (`trace[i]["next"]`, as `replay_run` builds it). Call only when `ts_problem` found nothing."""
    times = [calendar.timegm(parse_time(ev["ts"]).utctimetuple()) for ev in events]
    starts: dict[tuple[str, str], int] = {}  # (stage, unit id) -> started events so far

    def retry(uid: str) -> bool:
        return starts.get((run.unit_stage(uid), uid), 0) >= 2

    out = []
    for i, ev in enumerate(events[:-1]):
        if ev["event"] == "stage" and ev["result"] == "started":
            key = (ev["stage"], ev.get("unit") or ev["stage"])
            starts[key] = starts.get(key, 0) + 1
        step = trace[i]["next"]
        got: dict[str, list[str]] = {k: [] for _f, _flag, k in TIMING_MAPS}
        kind = step["action"]
        if kind == "run" and step["state"] == "running":
            got["duration"] = [step["stage"]]
            got["retry"] = [step["stage"]] if retry(step["stage"]) else []
        elif kind == "run":
            got["queue"] = [step["stage"]]
        elif kind == "loop":
            got["queue"] = [step["to"]]
        elif kind == "rescope":
            got["queue"] = [step["stage"]]
        elif kind == "wait":
            got["gates"] = [step["gate"]]
            got["human" if step["approver"] == "human" else "role"] = [step["stage"]]
        elif kind == "units":
            running = _first(run.unit_stage(u) for u in step["running"])
            got["duration"] = running
            got["retry"] = _first(run.unit_stage(u) for u in step["running"] if retry(u))
            got["queue"] = [s for s in _first(run.unit_stage(u) for u in step["ready"]) if s not in running]
            got["gates"] = list(step["gates"])
            for s in _first(run.gates[g]["stage"] for g in step["gates"]):
                human = any(run.gates[g]["approver"] == "human" for g in step["gates"] if run.gates[g]["stage"] == s)
                got["human" if human else "role"].append(s)
        # stop, done: nothing; no event can follow them
        out.append({"start": times[i], "end": times[i + 1], **got})
    return out


def run_timing(events: list[dict], trace: list[dict], run: RunState) -> dict:
    """The seven timing fields of a run record. `stage_duration_s` has a key for every stage that
    started, 0 included, in the order of first start; the other maps leave out zeros and are left
    out when empty. Keys come in the order each first received an interval."""
    intervals = run_intervals(events, trace, run)
    maps: dict[str, dict[str, int]] = {f: {} for f, _flag, _k in TIMING_MAPS}
    maps["stage_duration_s"] = {s: 0 for s in run.started}
    for iv in intervals:
        for field, _flag, key in TIMING_MAPS:
            for k in iv[key]:
                maps[field][k] = maps[field].get(k, 0) + iv["end"] - iv["start"]
    first = calendar.timegm(parse_time(events[0]["ts"]).utctimetuple())
    last = calendar.timegm(parse_time(events[-1]["ts"]).utctimetuple())
    out: dict = {"run_wall_s": last - first}
    for field, _flag, _k in TIMING_MAPS:
        kept = maps[field] if field == "stage_duration_s" else {k: v for k, v in maps[field].items() if v}
        if kept:
            out[field] = kept
    return out


def timing_args(fields: dict) -> list[str]:
    out = ["--wall", str(fields["run_wall_s"])]
    for field, flag, _k in TIMING_MAPS:
        for k, v in fields.get(field, {}).items():
            out += [flag, f"{k}={v}"]
    return out


# --------------------------------------------------------------------------
# time before the start line: read from four external topics, never from a line's own ts
# --------------------------------------------------------------------------

# An external line is written after `start`, so its `ts` cannot say when something before `start`
# happened. A stamp is one of these topics with that real time, ISO 8601, in payload[PRE_START_TIME].
PRE_START_TOPICS = {"received": "request.received", "dispatched": "orchestrator.dispatched",
                    "blocked": "run.blocked", "unblocked": "run.unblocked"}
PRE_START_TIME = "at"
PRE_START_PARTS = ("intake_s", "owner_wait_s", "spawn_s")


def _covered(spans: list[tuple[int, int]], lo: int, hi: int) -> int:
    """Seconds of lo..hi that any of `spans` covers, each second once."""
    total, reach = 0, lo
    for a, b in sorted(spans):
        a, b = max(a, reach), min(b, hi)
        if b > a:
            total += b - a
            reach = b
    return total


def pre_start(events: list[dict]) -> dict | None:
    """The whole seconds before the `start` line that the log's stamps account for, or None when it
    has no usable `request.received` stamp. Call only when `ts_problem` found nothing.

    `pre_start_s` runs from the earliest `request.received` time at or before `start` to `start`.
    Its parts add up to it: `owner_wait_s`, the seconds in it that a `run.blocked` to `run.unblocked`
    pair of one `key` covers (a wait still open at `start` ends there); `intake_s`, the rest of the
    stretch up to the earliest `orchestrator.dispatched` time in it, or up to `start` without one;
    and `spawn_s`, the rest from that time to `start`. `owner_wait_s` is left out when no timed wait
    reaches into the stretch (one that only touches an end of it does not) and `spawn_s` when no dispatch is timed in it. A stamp whose time is
    missing or does not parse is no stamp, and a wait anywhere in the log either end of which has
    none, or that ends before it starts, counts in `untimed` and adds no seconds. Nothing here reads
    a line's `ts` but the start line's."""
    start = calendar.timegm(parse_time(events[0]["ts"]).utctimetuple())

    def at(ev: dict) -> int | None:
        payload = ev.get("payload")
        t = parse_time(payload.get(PRE_START_TIME)) if isinstance(payload, dict) else None
        return None if t is None else calendar.timegm(t.utctimetuple())

    stamps = [ev for ev in events if ev.get("event") == "external"]

    def earliest(name: str, lo: int | None) -> int | None:
        times = (at(ev) for ev in stamps if ev.get("topic") == PRE_START_TOPICS[name])
        return min((t for t in times if t is not None and (lo is None or lo <= t) and t <= start), default=None)

    received = earliest("received", None)
    if received is None:
        return None
    dispatched = earliest("dispatched", received)
    waits, began, untimed = [], {}, 0
    for ev in stamps:
        key = ev.get("key")
        if ev.get("topic") == PRE_START_TOPICS["unblocked"] and key in began:
            a, b = began.pop(key), at(ev)
            if a is None or b is None or b < a:
                untimed += 1
            else:
                waits.append((a, b))
        elif ev.get("topic") == PRE_START_TOPICS["blocked"] and key not in began:
            began[key] = at(ev)
    for a in began.values():  # never answered in this log: open until `start` at least
        if a is None:
            untimed += 1
        else:
            waits.append((a, max(a, start)))
    out = {"pre_start_s": start - received}
    waited = _covered(waits, received, start)
    split = start if dispatched is None else dispatched
    before = _covered(waits, received, split)
    out["intake_s"] = split - received - before
    if any(a < start and b > received for a, b in waits):  # touching an end of the stretch is outside it
        out["owner_wait_s"] = waited
    if dispatched is not None:
        out["spawn_s"] = start - dispatched - (waited - before)
    out["untimed"] = untimed
    return out


def read_json_file(arg: str, what: str):
    try:
        return json.loads(Path(arg).read_text(encoding="utf-8"))
    except OSError as exc:
        raise FactoryError(f"cannot read {what} {arg}: {exc.strerror}") from exc
    except ValueError as exc:
        raise FactoryError(f"{what} {arg} is not valid JSON: {exc}") from exc


def units_from_plan(arg: str) -> list[dict]:
    """One unit per entry of every step with more than one entry in a `plan --board-file` file.
    A need on a step's only entry names that step's one unit, the step id."""
    board = read_json_file(arg, "--from-plan")
    if not isinstance(board, list) or not all(
            isinstance(t, dict) and isinstance(t.get("key"), str) and isinstance(t.get("labels"), dict)
            and isinstance(t["labels"].get("step"), str) and isinstance(t.get("needs", []), list)
            and all(isinstance(n, str) for n in t.get("needs", [])) for t in board):
        raise FactoryError(f"--from-plan {arg}: not a `factory plan --board-file` file")
    entries: dict[str, list[str]] = {}
    for t in board:
        entries.setdefault(t["labels"]["step"], []).append(t["key"])
    alias = {keys[0]: step for step, keys in entries.items() if len(keys) == 1}
    return [{"id": t["key"], "stage": t["labels"]["step"],
             "needs": list(dict.fromkeys(alias.get(n, n) for n in t.get("needs", []))), "scope": []}
            for t in board if len(entries[t["labels"]["step"]]) > 1]


def units_from_file(arg: str) -> list[dict]:
    """A units file: a JSON array of {id, stage, needs, scope}, needs and scope optional."""
    units = read_json_file(arg, "--units")
    if not isinstance(units, list) or not all(isinstance(u, dict) for u in units):
        raise FactoryError(f"--units {arg}: expects a JSON array of {{id, stage, needs, scope}} objects")
    if len(units) > UNITS_MAX:
        raise FactoryError(f"--units {arg}: {len(units)} units; a file holds at most {UNITS_MAX}")
    out = []
    for n, u in enumerate(units, 1):
        name = u.get("id", f"#{n}")
        for key, cap in (("needs", UNIT_NEEDS_MAX), ("scope", UNIT_SCOPE_MAX)):
            if isinstance(u.get(key), list) and len(u[key]) > cap:
                raise FactoryError(f"unit {name}: {len(u[key])} {key}; a unit has at most {cap}")
        out.append({"needs": [], "scope": [], **u})
    return out


def check_units(units: list[dict], arg: str) -> None:
    problem = run_log_problem({"seq": 2, "ts": "1970-01-01T00:00:00+00:00", "event": "units", "units": units}, 2)
    if problem:
        raise FactoryError(f"--units {arg}: does not fit {RUN_LOG_SCHEMAS[2]}: {problem}")


def check_reason(reason: str) -> None:
    if not reason.strip() or "\n" in reason or "\r" in reason or len(reason) > REASON_MAX:
        raise FactoryError(f"--reason must be one non-empty line of at most {REASON_MAX} characters")


def expand_event(args) -> tuple[dict, str]:
    """`--units --expand UNIT --add GLOB ... --reason TEXT`, checked against the log schema."""
    if args.units is not True or args.from_plan is not None:
        raise FactoryError("--expand goes with --units alone: record --units --expand UNIT --add GLOB ... --reason TEXT")
    if not args.add or args.reason is None:
        raise FactoryError("--expand needs --add GLOB ... and --reason TEXT")
    if not UNIT_ID_RE.match(args.expand):
        raise FactoryError(f"--expand must match {UNIT_ID_RE.pattern}")
    check_reason(args.reason)
    if len(set(args.add)) != len(args.add):
        raise FactoryError("--add names a glob twice")
    if len(args.add) > UNIT_SCOPE_MAX:
        raise FactoryError(f"--add names {len(args.add)} globs; a unit's scope holds at most {UNIT_SCOPE_MAX}")
    ev = {"event": "units", "expand": {"unit": args.expand, "add": list(args.add), "reason": args.reason}}
    problem = run_log_problem({"seq": 2, "ts": "1970-01-01T00:00:00+00:00", **ev}, 2)
    if problem:
        raise FactoryError(f"--units --expand {args.expand}: does not fit {RUN_LOG_SCHEMAS[2]}: {problem}")
    return ev, f"--units --expand {args.expand}"


def failure_fields(args) -> dict:
    """--verdict, --reason, --evidence and --scope, checked; empty when none was given."""
    given = [f for f, v in (("--verdict", args.verdict), ("--reason", args.reason), ("--evidence", args.evidence),
                            ("--scope", args.scope)) if v is not None]
    if not given:
        return {}
    if args.unit is None or args.result != "failed":
        raise FactoryError(f"{', '.join(given)} go with --stage ID --unit ID --result failed")
    missing = [f for f, v in (("--verdict", args.verdict), ("--reason", args.reason), ("--evidence", args.evidence))
               if v is None]
    if missing:
        raise FactoryError(f"a failed --unit result needs --verdict, --reason and --evidence; missing {', '.join(missing)}")
    if not VERDICT_RE.match(args.verdict):
        raise FactoryError(f"--verdict must be one word matching {VERDICT_RE.pattern}, got {args.verdict!r}")
    check_reason(args.reason)
    ev = args.evidence
    if (not ev or len(ev) > EVIDENCE_MAX or any(ord(c) < 32 for c in ev)
            or (ev.startswith("sha256:") and not EVIDENCE_SHA_RE.match(ev))):
        raise FactoryError(f"--evidence must be a path or sha256:<64 hex>, at most {EVIDENCE_MAX} characters")
    out = {"verdict": args.verdict, "reason": args.reason, "evidence": ev}
    if args.scope is not None:
        scope = list(dict.fromkeys(args.scope))
        if len(scope) > FAILURE_SCOPE_MAX:
            raise FactoryError(f"--scope names {len(scope)} paths; a failure names at most {FAILURE_SCOPE_MAX}")
        bad = [x for x in scope if not x or x.startswith("/") or ".." in x.split("/")
               or any(ord(c) < 32 for c in x) or len(x) > 1024]
        if bad:
            raise FactoryError(f"--scope {bad[0]!r}: a path relative to the repository root, with no '..' segment")
        out["scope"] = scope
    return out


def record_event(args, data: dict, version: int = RUN_LOG_VERSION) -> tuple[dict | None, str]:
    """The one event a `record` call gives, and how the refusal line names it. On a version 2
    log, `--units --from-plan` that finds no step with more than one entry gives no event."""
    ext_given = (args.external is not None or args.key is not None
                 or args.status is not None or args.data is not None)
    expanding = args.expand is not None or args.add is not None
    units_given = args.units is not None or args.from_plan is not None or expanding
    forms = [flag for flag, given in (("--stage", args.stage is not None or args.result is not None),
                                      ("--gate", args.gate is not None), ("--rescope", args.rescope is not None),
                                      ("--fact", bool(args.fact)), ("--external", ext_given),
                                      ("--units", units_given)) if given]
    if len(forms) != 1:
        raise FactoryError("record takes one event: --stage ID --result R, --gate ID=OUTCOME, --rescope STAGE, "
                           "--units FILE, --fact NAME=true|false ..., or --external TOPIC"
                           + (f"; got {' and '.join(forms)}" if forms else ""))
    form = forms[0]
    if args.unit is not None:
        if form not in ("--stage", "--gate", "--rescope"):
            raise FactoryError(f"--unit goes with --stage, --gate or --rescope, not {form}")
        if not UNIT_ID_RE.match(args.unit):
            raise FactoryError(f"--unit must match {UNIT_ID_RE.pattern}")
    failure = failure_fields(args) if form == "--stage" else {}
    reason = None if form == "--units" and expanding else args.reason
    if form != "--stage" and any(v is not None for v in (args.verdict, reason, args.evidence, args.scope)):
        raise FactoryError("--verdict, --reason, --evidence and --scope go with --stage ID --unit ID --result failed")
    unit = {"unit": args.unit} if args.unit is not None else {}
    shown_unit = f" --unit {args.unit}" if args.unit is not None else ""
    if form == "--units" and expanding:
        if args.expand is None:
            raise FactoryError("--add goes with --units --expand UNIT")
        ev, shown = expand_event(args)
        return ({"event": "units", "units": []} if version < 2 else ev), shown
    if form == "--units":
        if args.units is None:
            raise FactoryError("--from-plan goes with --units: record --units --from-plan FILE")
        if args.units is not True and args.from_plan is not None:
            raise FactoryError("--units takes a FILE or --from-plan FILE, not both")
        if args.units is True and args.from_plan is None:
            raise FactoryError("--units needs a FILE, or --from-plan FILE")
        arg = args.from_plan if args.from_plan is not None else args.units
        shown = f"--units --from-plan {arg}" if args.from_plan is not None else f"--units {arg}"
        if version < 2:  # the refusal names the log version, not the file
            return {"event": "units", "units": []}, shown
        units = units_from_plan(arg) if args.from_plan is not None else units_from_file(arg)
        if not units:
            if args.from_plan is None:
                raise FactoryError(f"--units {arg}: declares no unit")
            return None, shown
        check_units(units, arg)
        return {"event": "units", "units": units}, shown
    if form == "--stage":
        if args.stage is None or args.result is None:
            raise FactoryError("--stage and --result go together")
        if args.unit is not None and args.result == "failed" and not failure:
            raise FactoryError("a failed --unit result needs --verdict, --reason and --evidence")
        shown = f"--stage {args.stage}{shown_unit} --result {args.result}"
        return {"event": "stage", "stage": args.stage, **unit, "result": args.result, **failure}, shown
    if form == "--gate":
        gid, sep, outcome = args.gate.partition("=")
        if not sep or not gid or outcome not in GATE_ANSWERS:
            raise FactoryError(f"--gate expects ID={'|'.join(GATE_ANSWERS)}, got {args.gate!r}")
        before = any(g["id"] == gid and g["at"] == "before" for g in gates_of(data))
        # --unit on a before gate is refused against the run (exit 1), whatever the answer
        if args.unit is not None and outcome != "rejected" and not before:
            raise FactoryError("--gate ID=rejected takes --unit; an answer that clears or raises a gate is for the stage")
        return {"event": "gate", "gate": gid, **unit, "outcome": outcome}, f"--gate {args.gate}{shown_unit}"
    if form == "--rescope":
        return {"event": "rescope", "stage": args.rescope, **unit}, f"--rescope {args.rescope}{shown_unit}"
    if forms[0] == "--external":
        if not args.external or not EXTERNAL_ID_RE.match(args.external):
            raise FactoryError("--external TOPIC must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
        status = args.status or "info"
        if args.data is None:
            payload = {}
        else:
            try:
                payload = json.loads(args.data)
            except ValueError as exc:
                raise FactoryError(f"--data is not valid JSON: {exc}") from exc
            if not isinstance(payload, dict):
                raise FactoryError("--data must be a JSON object")
            if len(json.dumps(payload, separators=(",", ":")).encode("utf-8")) > EXTERNAL_PAYLOAD_MAX_BYTES:
                raise FactoryError(f"--data exceeds {EXTERNAL_PAYLOAD_MAX_BYTES} bytes")
        ev: dict = {"event": "external", "topic": args.external, "status": status, "payload": payload}
        shown = f"--external {args.external}"
        if args.key is not None:
            if not EXTERNAL_ID_RE.match(args.key):
                raise FactoryError("--key must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
            ev["key"] = args.key
            shown += f" --key {args.key}"
        return ev, shown
    facts = fact_pairs(data, args.fact)
    return {"event": "fact", "facts": facts}, " ".join(f"--fact {k}={str(v).lower()}" for k, v in facts.items())


def version_warning(path: Path, first: dict) -> None:
    then, now = first.get("factory_version"), plugin_version()
    if then != now:
        warn([f"{path}:1: the run started with factory {then or 'unknown'}; this is {now or 'unknown'}"])


def next_start(args) -> int:
    path = Path(args.run)
    config, digest = next_config(args.config)
    data = next_load(config)
    asks = [a["id"] for a in data["asks"]]
    if args.ask not in asks:
        raise FactoryError(f"--ask {args.ask}: unknown ask ({', '.join(asks)})")
    given = fact_pairs(data, args.fact)
    platforms = next_platforms(data, list(dict.fromkeys(p for p in (args.platforms or "").split(",") if p)), "--platforms")
    first = {"seq": 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": "start",
             "log_version": RUN_LOG_VERSION, "project": data["project"], "ask": args.ask, "facts": given,
             "platforms": platforms, "factory_sha256": digest}
    version = plugin_version()
    if version:
        first["factory_version"] = version
    problem = run_log_problem(first, RUN_LOG_VERSION)
    if problem:
        raise FactoryError(f"refusing to write a start event that does not fit {RUN_LOG_SCHEMA}: {problem}")
    RunState(data, first)  # the plan builds
    try:  # every check has passed; only now may the log come into being
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    with os.fdopen(fd, "r+b") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
        except OSError as exc:
            raise FactoryError(f"cannot lock {path}: {exc.strerror}") from exc
        raw = fh.read()
        if raw:
            old = parse_run_log(path, raw)[0]
            differ = [name for name, then, now in (("ask", old["ask"], args.ask), ("facts", old["facts"], given),
                                                   ("platforms", old["platforms"], platforms),
                                                   ("factory.yml", old["factory_sha256"], digest)) if then != now]
            if differ:
                raise FactoryError(f"{path} holds another run (its {', '.join(differ)} differ); a new run needs a new log")
            sys.stdout.write("already started\n")
            return OK
        try:
            fh.write((json.dumps(first) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        except OSError as exc:
            raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    sys.stdout.write(f"started seq 1  factory.yml {digest[:12]}\n")
    return OK


def next_graph(args) -> int:
    """`factory next --graph`: the unit graph and, with --path, who owns each path. Reads only."""
    run, events = replay_file(args.run, args.config, args.next_at)
    out = {"tip": len(events), "at": args.next_at or len(events),
           "units_on": run.units_on, "units": run.units_query()}
    findings = False
    if args.next_paths:
        own = run.owners(args.next_paths)
        out.update(own)
        findings = bool(own["unowned"] or own["overlaps"])
    sys.stdout.write(json.dumps(out) + "\n")
    return FINDINGS if findings else OK


def cmd_next(args) -> int:
    if args.json and args.next_cmd:
        raise FactoryError(f"--json goes with `factory next` alone, not with {args.next_cmd}")
    if args.since is not None and (args.next_cmd or not args.json):
        raise FactoryError("--since goes with `factory next --json` alone")
    if args.next_unit is not None and (args.next_cmd or args.since is not None):
        raise FactoryError("--unit goes with `factory next [--json]` alone; record takes its own --unit")
    graph = getattr(args, "next_graph", False)
    if not graph and (getattr(args, "next_at", None) is not None or getattr(args, "next_paths", None)):
        raise FactoryError("--at and --path go with `factory next --graph`")
    if graph:
        if args.next_cmd or args.json or args.since is not None or args.next_unit is not None:
            raise FactoryError("--graph goes with `factory next --run FILE [--config PATH]` alone, "
                               "plus --at and --path")
        return next_graph(args)
    if args.next_cmd == "start":
        return next_start(args)
    path = Path(args.run)
    config, digest = next_config(args.config)
    write = args.next_cmd == "record"
    with open_run_log(path, write) as fh:
        events = parse_run_log(path, fh.read())
        check_pin(config, digest, events[0])
        data = next_load(config)
        version_warning(path, events[0])
        version = events[0].get("log_version", 1)
        if write:
            ev, shown = record_event(args, data, version)
        timed = args.next_cmd == "scorecard-args"
        trace: list[dict] | None = [] if args.since is not None or timed else None
        run = replay_run(path, events, data, trace=trace)
        act = run.action()
        if args.next_cmd is None and args.next_unit is not None:
            uid = args.next_unit
            if version < 2:
                sys.stdout.write(f"refused: --unit {uid}: this run is log_version {version}; units need a run "
                                 f"started on log_version 2; next: {action_text(act)}\n")
                return FINDINGS
            if not run.units_on:
                raise FactoryError(f"--unit {uid}: this run declares no units (next: {action_text(act)})")
            if uid not in run.graph():
                raise FactoryError(f"--unit {uid}: not a unit of this run ({', '.join(run.graph())})")
            act = run.unit_action(uid)
        if args.next_cmd is None:
            if trace is not None:
                entries = [entry for entry in trace if entry["seq"] > args.since]
                sys.stdout.write(json.dumps({"tip": len(events), "entries": entries}) + "\n")
                return OK
            sys.stdout.write((json.dumps(act) if args.json else f"next: {action_text(act)}") + "\n")
            human = act["action"] == "wait" and act["approver"] == "human"
            if act["action"] == "units":
                human = any(run.gates[g]["approver"] == "human" for g in act["gates"])
                return FINDINGS if human or act["stopped"] else OK
            return FINDINGS if human or act["action"] == "stop" else OK
        if args.next_cmd == "scorecard-args":
            finished = act["action"] in ("stop", "done")
            if args.aborted and finished:
                raise FactoryError(f"--aborted: the run is over (next: {action_text(act)}); "
                                   "scorecard-args gives its status without it")
            if not run.started:
                reason = "no stage ever started"
            elif not finished and not args.aborted:
                reason = "the run is open; pass --aborted to record it as aborted"
            else:
                line = run.scorecard_args(act)
                problem = ts_problem(path, events)
                if problem:
                    warn([problem])
                else:
                    line += timing_args(run_timing(events, trace, run))
                sys.stdout.write(" ".join(line) + "\n")
                return OK
            sys.stdout.write(f"refused: scorecard-args: {reason}; next: {action_text(act)}\n")
            return FINDINGS
        try:
            if ev is None:  # a board that declares nothing is still a record: refused once the run is over
                run.check_open(act)
            else:
                run.apply(ev)
        except Refused as exc:
            uid = ev.get("unit") if ev is not None else None
            if uid is not None and run.units_on and uid in run.graph():
                act = run.unit_action(uid)
            sys.stdout.write(f"refused: {shown}: {exc}; next: {action_text(act)}\n")
            return FINDINGS
        if ev is None:
            sys.stdout.write(f"{shown}: no step has more than one entry, so there is no unit to declare; "
                             "nothing written\n")
            return OK
        event = {"seq": len(events) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **ev}
        problem = run_log_problem(event, version)
        if problem:
            raise FactoryError(f"refusing to write an event that does not fit {RUN_LOG_SCHEMAS[version]}: {problem}")
        try:
            fh.seek(0, os.SEEK_END)
            fh.write((json.dumps(event) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        except OSError as exc:
            raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    sys.stdout.write(f"recorded seq {event['seq']}\n")
    return OK


