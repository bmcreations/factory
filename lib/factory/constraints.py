"""factory constraints: rules about paths, learned from past runs, kept in constraints.jsonl
beside factory.yml and attached by `plan` to the briefs of marked stages."""
from __future__ import annotations

import fcntl
import hashlib
import json
import sys
from datetime import timedelta
from pathlib import Path

from . import scorecard as sc
from .common import FINDINGS, OK, SCHEMA_DIR, VERSION, FactoryError, resolve_config
from .globs import Glob, glob_compile, glob_dead_checks, globs_overlap, literal_prefix

FILE_NAME = "constraints.jsonl"
SCHEMA_NAME = "constraints.v1.schema.json"
DEFAULT_LIMITS = {"per_brief": 10, "max_age_days": 180}
# Each character str.splitlines() ends a line at. The file is split on "\n" alone, and no field may
# hold any of these, so an event stays one line wherever it is read or printed.
LINE_BREAKS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")

_schema = None


def _validator(kind):
    """The validator for one event kind, so an error names the field and not the oneOf."""
    global _schema
    if _schema is None:
        _schema = json.loads((SCHEMA_DIR / SCHEMA_NAME).read_text(encoding="utf-8"))
    schema = _schema
    if kind in ("constraint", "renew", "retire"):
        schema = {k: v for k, v in schema.items() if k != "oneOf"} | {"$ref": f"#/$defs/{kind}"}
    return sc.StrictValidator(schema)


def limits(data: dict | None) -> dict:
    """per_brief and max_age_days as ints. JSON Schema counts 1.0 as an integer, so a YAML
    `per_brief: 1.0` validates; it is used as 1."""
    block = ((data or {}).get("limits") or {}).get("constraints")
    if not isinstance(block, dict):
        return dict(DEFAULT_LIMITS)
    return {k: int(block.get(k, d)) for k, d in DEFAULT_LIMITS.items()}


# ---- reading


def compile_glob(glob: str, what: str) -> Glob:
    g = glob_compile(glob) if isinstance(glob, str) else None
    if g is None:
        raise FactoryError(f"{what} {glob!r} can match no path: a glob is relative, with no leading '/' and no '..'")
    return g


def _bad_string(value, at: str) -> tuple[str, str] | None:
    """The field path of the first string under `value` that holds a line break or does not
    encode as UTF-8 (a lone surrogate, as non-UTF-8 argv bytes decode to), and which it is."""
    if isinstance(value, str):
        if LINE_BREAKS.intersection(value):
            return at, "holds a line break; every field is one line"
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return at, "is not valid UTF-8"
        return None
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for k, v in items:
        found = _bad_string(v, f"{at}[{k}]" if isinstance(k, int) else f"{at}.{k}" if at else k)
        if found:
            return found
    return None


def check_event(e: dict, where: str) -> None:
    """One event against the schema, its ts and its globs: exit 3 on a version other than 1,
    2 on anything else."""
    v = e.get("v")
    if isinstance(v, int) and not isinstance(v, bool) and v != 1:
        raise FactoryError(f"{where}: unsupported constraints version {v}", VERSION)
    bad = _bad_string(e, "")
    if bad:
        raise FactoryError(f"{where}: {bad[0]} {bad[1]}")
    errs = sorted(_validator(e.get("kind")).iter_errors(e), key=lambda x: list(map(str, x.absolute_path)))
    if errs:
        from .validate import json_path
        for x in errs:
            sys.stderr.write(f"{where}: error: {json_path(x.absolute_path)}: {x.message}\n")
        raise FactoryError(f"{where}: not a valid constraints event (schema/{SCHEMA_NAME})")
    if sc.parse_time(e["ts"]) is None:
        raise FactoryError(f"{where}: ts {e['ts']!r} is not an ISO 8601 time")
    for j, g in enumerate(e.get("paths") or []):
        compile_glob(g, f"{where}: paths[{j}]")


def parse_events(raw: bytes, label: str) -> list[tuple[int, dict]]:
    """(line number, event) for each non-blank line, each checked. Lines end at "\n" only: the
    other characters str.splitlines() splits on can sit inside a JSON string."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FactoryError(f"{label}: not UTF-8 ({exc.reason})") from exc
    out = []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip(" \t\r"):  # JSON whitespace only; "\r" for a file with CRLF line ends
            continue
        try:
            e = json.loads(line)
        except ValueError as exc:
            raise FactoryError(f"{label}:{n}: not JSON ({exc})") from exc
        if not isinstance(e, dict):
            raise FactoryError(f"{label}:{n}: a line must be a JSON object")
        check_event(e, f"{label}:{n}")
        out.append((n, e))
    return out


def fold(events: list[tuple[int, dict]], label: str) -> dict[str, dict]:
    """Each constraint by id, in file order: its event, whether it is active, the time and line
    of its latest constraint or renew event, its latest source, and its retire event."""
    state: dict[str, dict] = {}
    for n, e in events:
        cid, kind = e["id"], e["kind"]
        if kind == "constraint":
            if cid in state:
                raise FactoryError(f"{label}:{n}: duplicate constraint id {cid!r} (first on line {state[cid]['line']})")
            state[cid] = {"event": e, "active": True, "ts": e["ts"], "age": sc.parse_time(e["ts"]), "line": n,
                          "at": n, "source": e["source"], "retired": None}
            continue
        if cid not in state:
            raise FactoryError(f"{label}:{n}: {kind} names {cid!r}, which no constraint event before it adds")
        c = state[cid]
        if not c["active"]:
            raise FactoryError(f"{label}:{n}: {kind} names {cid!r}, which line {c['retired_line']} retired")
        if kind == "renew":
            c.update(ts=e["ts"], age=sc.parse_time(e["ts"]), at=n, source=e["source"])
        else:
            c.update(active=False, retired=e, retired_line=n)
    return state


def read_file(path: Path, explicit: bool) -> tuple[dict[str, dict], bytes | None]:
    """The folded file and its bytes. A file that is not there is empty, unless it was named."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if explicit:
            raise FactoryError(f"cannot read {path}: no such file") from None
        return {}, None
    except OSError as exc:
        raise FactoryError(f"cannot read {path}: {exc.strerror}") from exc
    return fold(parse_events(raw, str(path)), str(path)), raw


def file_path(args) -> tuple[Path, bool]:
    """(path, whether it was named): --constraints, else constraints.jsonl beside the config."""
    if getattr(args, "constraints", None):
        return Path(args.constraints), True
    return resolve_config(getattr(args, "config", None)).parent / FILE_NAME, False


# ---- matching and order


def prefix_len(c: dict) -> int:
    return max(len(literal_prefix(glob_compile(g))) for g in c["event"]["paths"])


def overlaps(c: dict, inputs: list[Glob]) -> bool:
    return any(globs_overlap(glob_compile(g), i) for g in c["event"]["paths"] for i in inputs)


def ordered(cs: list[dict]) -> list[dict]:
    """Longest literal prefix first, then newest, then the later line."""
    return sorted(cs, key=lambda c: (prefix_len(c), c["age"], c["at"]), reverse=True)


def candidates(state: dict[str, dict], touch: list[Glob] | None, narrow: list[Glob] | None = None) -> list[dict]:
    cs = [c for c in state.values() if c["active"]]
    if touch is not None:
        cs = [c for c in cs if overlaps(c, touch)]
    if narrow:
        cs = [c for c in cs if overlaps(c, narrow)]
    return ordered(cs)


def compile_inputs(raw: list[str], flag: str) -> list[Glob]:
    return [compile_glob(p, flag) for p in raw]


# ---- writing


def append_event(path: Path, event: dict, check) -> None:
    """Append one line under a lock on the file, after `check(state)` passes on what is there.
    A file that does not end in a newline gets one first, so the old bytes stay a prefix."""
    check_event(event, "the new event")
    line = json.dumps(event, ensure_ascii=False) + "\n"
    try:
        f = open(path, "a+b")
    except OSError as exc:
        raise FactoryError(f"cannot write {path}: {exc.strerror}") from exc
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        raw = f.read()
        check(fold(parse_events(raw, str(path)), str(path)))
        if raw and not raw.endswith(b"\n"):
            line = "\n" + line
        f.write(line.encode("utf-8"))
        f.flush()


def evidence(args) -> dict:
    """The source for an add or renew: exit 1 when the evidence does not hold."""
    if args.from_run is not None:
        if args.policy:
            raise FactoryError("--policy goes with --from-review, not --from-run")
        _path, _digest, data = sc.record_config(args.config, run=True, who="constraints")
        records = _records(args)
        rec = next((r for r in records if r.get("seq") == args.from_run), None)
        seq = args.from_run
        if rec is None:
            raise FactoryError(f"--from-run {seq}: no record with that seq in the ramp log", FINDINGS)
        if "stages" not in rec:
            raise FactoryError(f"--from-run {seq}: a task record, not a run record", FINDINGS)
        if rec.get("project") != data["project"]:
            raise FactoryError(f"--from-run {seq}: a run of project {rec.get('project')!r}, not {data['project']!r}",
                               FINDINGS)
        if rec.get("status") != "completed":
            got = f"status {rec['status']}" if "status" in rec else "no status"
            raise FactoryError(f"--from-run {seq}: the run has {got}; a constraint needs a completed run", FINDINGS)
        return {"type": "run", "seq": seq}
    cat = args.from_review
    if not args.policy:
        raise FactoryError("--from-review needs --policy FILE (schema/garden-policy.v1.schema.json); "
                           "the tool ships no garden policy")
    if not sc.CATEGORY_RE.fullmatch(cat):
        raise FactoryError(f"--from-review {cat!r}: a category is lowercase letters, digits, '-' and '_'")
    from .garden import GARDEN_POLICY_SCHEMA, review_rows  # garden imports plan, which imports this module
    from .validate import stage_map
    policy = sc.read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy")
    _path, _digest, data = sc.record_config(args.config, run=True, who="constraints")
    runs = [r for r in _records(args) if "stages" in r and r.get("project") == data["project"]]
    row = next((r for r in review_rows(runs, stage_map(data), policy) if r["key"] == f"review/{cat}"), None)
    if row is None:
        raise FactoryError(f"--from-review {cat}: no run in the window names that category", FINDINGS)
    if row["state"] != "finding":
        raise FactoryError(f"--from-review {cat}: review/{cat} is {row['state']} ({row['k']} of {row['n']} runs), "
                           "not a finding", FINDINGS)
    return {"type": "review", "category": cat, "runs_with": row["k"], "runs": row["n"]}


def _records(args) -> list[dict]:
    ramp = sc.Ramp(Path(args.state_dir) if args.state_dir else sc.default_state_dir())
    if not ramp.log_path.exists():
        return []
    events = ramp.events()
    for w in ramp.read_warnings:
        sys.stderr.write(f"factory: warning: {w}\n")
    return sc.effective_records(events)


def _active(cid: str):
    def check(state: dict) -> None:
        if cid not in state:
            raise FactoryError(f"{cid}: no constraint has that id", FINDINGS)
        if not state[cid]["active"]:
            raise FactoryError(f"{cid}: already retired", FINDINGS)
    return check


def cmd_add(args, path: Path) -> int:
    for g in args.paths:
        compile_glob(g, "--paths")
    base = {"v": 1, "kind": "constraint", "id": args.id, "ts": sc.iso(sc.now()), "by": args.by,
            "text": args.text, "paths": list(args.paths), "source": {"type": "run", "seq": 1}}
    check_event(base, "--id/--text/--paths/--by")

    def fresh(state: dict) -> None:
        if args.id in state:
            raise FactoryError(f"--id {args.id}: a constraint with that id is already in {path}")

    if path.exists():
        fresh(read_file(path, True)[0])
    base["source"] = evidence(args)
    append_event(path, base, fresh)
    sys.stdout.write(f"added {args.id} to {path}\n")
    return OK


def cmd_renew(args, path: Path, explicit: bool) -> int:
    event = {"v": 1, "kind": "renew", "id": args.id, "ts": sc.iso(sc.now()), "by": args.by,
             "source": {"type": "run", "seq": 1}}
    check_event(event, "ID/--by")
    _active(args.id)(read_file(path, explicit)[0])
    event["source"] = evidence(args)
    append_event(path, event, _active(args.id))
    sys.stdout.write(f"renewed {args.id} in {path}\n")
    return OK


def cmd_retire(args, path: Path, explicit: bool) -> int:
    event = {"v": 1, "kind": "retire", "id": args.id, "ts": sc.iso(sc.now()), "by": args.by, "reason": args.reason}
    check_event(event, "ID/--by/--reason")
    _active(args.id)(read_file(path, explicit)[0])
    append_event(path, event, _active(args.id))
    sys.stdout.write(f"retired {args.id} in {path}\n")
    return OK


# ---- output


def as_json(c: dict) -> dict:
    e = c["event"]
    out = {"id": e["id"], "text": e["text"], "paths": e["paths"], "active": c["active"], "ts": c["ts"],
           "source": c["source"]}
    if c["retired"]:
        r = c["retired"]
        out["retired"] = {"ts": r["ts"], "by": r["by"], "reason": r["reason"]}
    return out


def as_line(c: dict) -> str:
    e = c["event"]
    mark = f" retired: {c['retired']['reason']}." if c["retired"] else ""
    return f"{e['id']} ({', '.join(e['paths'])}){mark} {e['text']}"


def _print(cs: list[dict], as_json_out: bool, empty: str) -> None:
    if as_json_out:
        sys.stdout.write(json.dumps([as_json(c) for c in cs], ensure_ascii=False) + "\n")
    elif cs:
        sys.stdout.write("".join(as_line(c) + "\n" for c in cs))
    else:
        sys.stdout.write(empty + "\n")


def cmd_list(args, path: Path, explicit: bool) -> int:
    state, _ = read_file(path, explicit)
    if args.ids:
        unknown = [i for i in args.ids if i not in state]
        if unknown:
            raise FactoryError(f"no constraint has the id {', '.join(unknown)}")
        cs = [state[i] for i in dict.fromkeys(args.ids)]
    else:
        cs = [c for c in state.values() if c["active"] or args.all]
    _print(cs, args.json, "no constraints")
    return OK


def cmd_match(args, path: Path, explicit: bool) -> int:
    inputs = compile_inputs(args.paths, "--paths")
    state, _ = read_file(path, explicit)
    _print(candidates(state, inputs), args.json, "no constraint matches")
    return OK


def cmd_check(args, path: Path, explicit: bool) -> int:
    _cfg, _digest, data = sc.record_config(args.config, run=True, who="constraints check")
    root = Path(args.root) if args.root else None
    if root is not None and not root.is_dir():
        raise FactoryError(f"--root {root}: not a directory")
    state, _ = read_file(path, explicit)
    active = [c for c in state.values() if c["active"]]
    max_age = limits(data)["max_age_days"]
    from .validate import Report
    report = Report()
    homes = []
    now = sc.now()
    for c in active:
        cid = c["event"]["id"]
        for j, g in enumerate(c["event"]["paths"]):
            homes.append((f"{cid}.paths[{j}]", g))
            if not literal_prefix(glob_compile(g)):
                report.warn(f"{cid}.paths[{j}]", f"[constraint-broad] {g} has no literal prefix, so it overlaps every input")
        days = (now - c["age"]) / timedelta(days=1)
        if days > max_age:
            report.warn(cid, f"[constraint-stale] added or last renewed {c['ts']}, {int(days)} days ago; "
                             f"limits.constraints.max_age_days is {max_age}")
    if root is not None and homes:
        glob_dead_checks({"repos": [{"id": "root", "path": "."}]}, report, root, homes=homes, tag="constraint-dead")
    for n in report.notes:
        sys.stderr.write(f"factory: note: {n}\n")
    if report.warnings:
        sys.stdout.write("".join(w + "\n" for w in report.warnings))
        return FINDINGS
    sys.stdout.write(f"constraints: {len(active)} active, no findings\n")
    return OK


def cmd_constraints(args) -> int:
    path, explicit = file_path(args)
    cmd = args.constraints_cmd
    if cmd == "add":
        return cmd_add(args, path)
    if cmd == "renew":
        return cmd_renew(args, path, explicit)
    if cmd == "retire":
        return cmd_retire(args, path, explicit)
    if cmd == "list":
        return cmd_list(args, path, explicit)
    if cmd == "match":
        return cmd_match(args, path, explicit)
    return cmd_check(args, path, explicit)


# ---- plan


def plan_lists(data: dict, cfg_path: Path, named: str | None, touch_raw: list[str] | None,
               kept: list[str], platforms: list[str]) -> tuple[list[tuple[str, list[dict], list[dict]]], str | None]:
    """For `plan`: (key, attached, cut) for each list of each kept stage marked `constraints: true`,
    and the `constraints-file` line, or None when no file was read."""
    touch = compile_inputs(touch_raw, "--touch") if touch_raw is not None else None
    stages = {s["id"]: s for s in data["stages"]}
    marked = [sid for sid in kept if stages[sid].get("constraints")]
    path = Path(named) if named else cfg_path.parent / FILE_NAME
    if not marked and not named:
        return [], None
    state, raw = read_file(path, bool(named))  # a named file is read, so a bad one exits, even with no stage marked
    if raw is None or not marked:
        return [], None
    cap = limits(data)["per_brief"]
    plat_paths = ((data.get("platforms") or {}).get("paths") or {})
    out = []
    for sid in marked:
        if stages[sid].get("per_platform") and platforms:
            lists = [(f"{sid}-{p}", p) for p in platforms]
        else:
            lists = [(sid, None)]
        for key, p in lists:
            narrow = [compile_glob(g, f"platforms.paths.{p}") for g in plat_paths.get(p) or []] if p else None
            cs = candidates(state, touch, narrow)
            out.append((key, cs[:cap], cs[cap:]))
    return out, f"{_shown(path)} {hashlib.sha256(raw).hexdigest()[:12]}"


def _shown(path: Path) -> str:
    """A path relative to the working directory when it is under it, as given otherwise."""
    try:
        return str(path.resolve().relative_to(Path.cwd().resolve()))
    except (OSError, ValueError):
        return str(path)
