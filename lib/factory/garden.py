"""garden subcommand: findings from run records, improvements, and per-model slicing."""
from __future__ import annotations

import calendar
import json
import re
import sys
from fractions import Fraction
from pathlib import Path

from . import scorecard as sc
from .common import FINDINGS, FactoryError, OK, load_roles
from .garden_html import _garden_html_payload, _threshold_text, _write_garden_html
from .next_cmd import (
    PRE_START_PARTS, open_run_log, parse_run_log, pre_start, replay_run, run_intervals, ts_problem,
)
from .plan import resolve_role
from .scorecard import (
    COUNT_MAPS,
    REVIEW_SEVERITIES,
    postmerge_states,
    Ramp,
    completed_runs,
    default_state_dir,
    effective_records,
    plugin_version,
    read_policy,
    record_config,
    warn,
)
from .validate import gates_of, stage_map

# --------------------------------------------------------------------------
# garden: findings from run records, keyed to factory.yml ids
# --------------------------------------------------------------------------

GARDEN_POLICY_SCHEMA = "garden-policy.v1.schema.json"
STAGE_KINDS = ("fail_rate", "stop_rate", "strike_rate", "wake_ups")
MEAN_METRICS = ("wake_ups", "fix_rounds")
# metric names per key kind: the spec's Metrics table. Findings rows use some; a hypothesis may name any.
METRICS = {
    "stage": STAGE_KINDS,
    "gate": ("reject_rate", "override_rate"),
    "role": ("fix_rounds",),
    "skip": ("skip_rate",),
    "run": ("fix_rounds", "wake_ups", "override_rate", "stop_rate", "spec_changed_rate", "backout_rate"),
}
DOWN_ONLY = ("run:backout_rate",)  # a hypothesis on these may only aim down
REVIEW_KIND = "review_category_recurs"
GUARDS = ("run:fix_rounds", "run:wake_ups", "run:override_rate")  # lower is better for all three
OPEN_STATES = ("proposed", "applied")
MOVES = {"proposed": ("applied", "withdrawn"), "applied": ("kept", "reverted")}
EDIT_MAX = 16 * 1024


def metric_point(rec: dict, key: str, name: str, stages: dict[str, dict],
                 settled: dict[int, int] | None = None) -> int | None:
    """One run record's part in metric `key:name`: None when the record is not eligible, else
    0 or 1 for a rate and the record's count for a mean. Absent map keys count as 0. Stage-to-role
    and on_fail come from `stages`, the config garden was given. `run:backout_rate` reads `settled`,
    from settled_points: a run not in it is not eligible."""
    kind, _, ident = key.partition("/")
    ran = rec.get("stages") or []
    status = rec.get("status", "completed")
    reached = rec.get("stage_reached", ran[-1] if ran else None)
    loops = rec.get("loops") or {}
    if kind == "stage":
        if ident not in ran:
            return None
        if name == "fail_rate":
            return int(loops.get(ident, 0) >= 1 or (status == "failed" and reached == ident))
        if name == "stop_rate":
            return int(status != "completed" and reached == ident)
        if name == "strike_rate":
            return int((rec.get("strikes") or {}).get(ident, 0) >= 1)
        if name == "wake_ups":
            return (rec.get("wake_ups") or {}).get(ident, 0)
    elif kind == "gate":
        gates = rec.get("gates") or {}
        if ident not in gates:
            return None
        if name == "reject_rate":
            return int("rejected" in gates[ident])
        if name == "override_rate":
            return int("overridden" in gates[ident])
    elif kind == "run" and not ident:
        if name == "fix_rounds":
            return rec.get("fix_rounds", 0)
        if name == "wake_ups":
            return sum((rec.get("wake_ups") or {}).values())
        if name == "override_rate":
            return int(bool(rec.get("overridden")) or any("overridden" in v for v in (rec.get("gates") or {}).values()))
        if name == "stop_rate":
            return int(status != "completed")
        if name == "spec_changed_rate":
            return int(bool(rec.get("spec_changed")))
        if name == "backout_rate":
            return (settled or {}).get(rec["seq"])
    elif kind == "role":
        if not any(s in stages and resolve_role(stages, s) == ident for s in ran):
            return None
        if name == "fix_rounds":
            return sum(n for t, n in loops.items()
                       if t in stages and resolve_role(stages, stages[t].get("on_fail") or t) == ident)
    elif kind == "skip":
        skipped = rec.get("skipped") or []
        if ident not in ran and ident not in skipped:
            return None
        if name == "skip_rate":
            return int(ident in skipped)
    raise FactoryError(f"no metric {key}:{name}")  # pragma: no cover - rows only ask for known ones


def garden_specs(data: dict) -> list[tuple[str, str, str, str | None, str]]:
    """(key, finding kind, metric name, threshold key or None, minimum key) per row, in config order."""
    stages = stage_map(data)
    specs = [(f"stage/{s}", k, k, f"stage_{k}", "min_runs") for s in stages for k in STAGE_KINDS]
    roles: list[str] = []
    for sid in stages:
        role = resolve_role(stages, sid)
        if role != "human" and role not in roles:
            roles.append(role)
    specs += [(f"role/{r}", "fix_rounds", "fix_rounds", "role_fix_rounds", "min_runs") for r in roles]
    specs += [(f"gate/{g['id']}", "never_rejects", "reject_rate", None, "gate_never_rejects_min_asks") for g in gates_of(data)]
    skips: list[str] = []
    for rule in data.get("skip") or []:
        if "when" in rule and rule["stage"] not in skips:
            skips.append(rule["stage"])
    specs += [(f"skip/{s}", "never_fires", "skip_rate", None, "skip_never_fires_min_runs") for s in skips]
    return specs


def window_warnings(data: dict, policy: dict) -> list[str]:
    """One line per row minimum above `findings.window`: those rows never see enough runs to fire."""
    findings, kinds = policy["findings"], {}
    for _key, kind, _name, _threshold, min_key in garden_specs(data):
        if findings[min_key] > findings["window"] and kind not in kinds.setdefault(min_key, []):
            kinds[min_key].append(kind)
    out = []
    for min_key, names in kinds.items():
        listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        out.append(f"findings.window {findings['window']} is below findings.{min_key} {findings[min_key]}: "
                   f"{listed} rows cannot leave \"not enough data\"")
    if policy["review_category"]["min_runs"] > findings["window"]:
        out.append(f"findings.window {findings['window']} is below review_category.min_runs "
                   f"{policy['review_category']['min_runs']}: {REVIEW_KIND} rows cannot leave \"not enough data\"")
    if policy["review_category"]["min_runs_with"] > findings["window"]:  # k never exceeds the window
        out.append(f"findings.window {findings['window']} is below review_category.min_runs_with "
                   f"{policy['review_category']['min_runs_with']}: {REVIEW_KIND} rows can never be a finding")
    if policy["postmerge"]["min_merged"] > findings["window"]:
        out.append(f"findings.window {findings['window']} is below postmerge.min_merged "
                   f"{policy['postmerge']['min_merged']}: the backout_rate row cannot leave \"not enough data\"")
    return out


def row_stage(key: str, data: dict) -> str | None:
    """The stage whose improvement entries change this row: the stage itself, the stage a gate sits
    under, the stage a skip rule removes. Role rows belong to no one stage."""
    kind, _, ident = key.partition("/")
    if kind in ("stage", "skip"):
        return ident
    if kind == "gate":
        return next((g.get("stage") for g in gates_of(data) if g.get("id") == ident), None)
    return None


def garden_rows(records: list[dict], data: dict, policy: dict | None,
                deciders: dict[str, tuple[int | None, int]] | None = None) -> list[dict]:
    """`deciders` maps a stage to (the id of its open entry or None, the seq its records start after)."""
    stages = stage_map(data)
    findings = policy["findings"] if policy else None
    rows = []
    for key, kind, name, threshold_key, min_key in garden_specs(data):
        open_id, cut = (deciders or {}).get(row_stage(key, data), (None, 0))
        points = [p for p in (metric_point(r, key, name, stages) for r in records if r["seq"] > cut) if p is not None]
        if findings:
            points = points[-findings["window"]:]
        k, n = sum(points), len(points)
        value = k / n if n else None
        if not findings:
            threshold, state = None, "no policy"
        else:
            minimum = findings[min_key]
            threshold = findings[threshold_key] if threshold_key else minimum
            if open_id is not None:
                state = ""
            elif n < minimum:
                value, state = None, f"not enough data (n < {minimum})"
            elif threshold_key:
                state = "finding" if value >= threshold else "ok"
            else:
                state = "finding" if k == 0 else "ok"
        if open_id is not None:
            state = f"improvement #{open_id} open"  # an open entry's rows never fire
        rows.append({"key": key, "kind": kind, "k": k, "n": n, "value": value, "threshold": threshold, "state": state})
    return rows + review_rows(records, stages, policy)


def settled_runs(records: list[dict], events: list[dict], policy: dict | None) -> tuple[list[tuple], dict]:
    """The completed runs among `records` that are merged or backed out and at least
    postmerge.min_age_days past their merge time, as (merge time, seq, 1 for a defect backout else 0)
    sorted oldest first; and what is pending: runs marked but younger than that, and completed runs
    with no live postmerge event. With no policy every marked run is settled, whatever its age."""
    states = postmerge_states(events)
    # whole days of age against min_age_days, not a cutoff date: any schema-valid minimum, however
    # large, compares without leaving the calendar
    min_age = policy["postmerge"]["min_age_days"] if policy else None
    clock = sc.now()
    settled, young, young_out, unmarked = [], 0, 0, 0
    for r in completed_runs(records):
        st = states.get(r["seq"])
        if st is None or st["merge_time"] is None:
            unmarked += 1
        elif min_age is not None and (clock - st["merge_time"]).days < min_age:
            young += 1
            young_out += st["state"] != "merged"
        else:
            settled.append((st["merge_time"], r["seq"], int(st["state"] == "defect")))
    settled.sort()
    return settled, {"young": young, "young_backed_out": young_out, "unmarked": unmarked}


def settled_points(records: list[dict], events: list[dict], policy: dict | None) -> dict[int, int]:
    return {seq: point for _t, seq, point in settled_runs(records, events, policy)[0]}


def backout_row(records: list[dict], events: list[dict], policy: dict | None) -> dict:
    """The `run` backout_rate row over the most recent findings.window settled runs."""
    settled, pending = settled_runs(records, events, policy)
    if policy:
        settled = settled[-policy["findings"]["window"]:]
        pending["min_age_days"] = policy["postmerge"]["min_age_days"]
    k, n = sum(p for *_x, p in settled), len(settled)
    value = k / n if n else None
    if not policy:
        threshold, state = None, "no policy"
    else:
        rule = policy["postmerge"]
        threshold = rule["backout_rate"]
        if n < rule["min_merged"]:
            value, state = None, f"not enough data (n < {rule['min_merged']})"
        else:
            state = "finding" if value >= threshold else "ok"
    return {"key": "run", "kind": "backout_rate", "k": k, "n": n, "value": value, "threshold": threshold,
            "state": state, "pending": pending}


def pending_text(pending: dict) -> str:
    unmarked = f"{pending['unmarked']} completed run{'' if pending['unmarked'] == 1 else 's'} not marked merged"
    if "min_age_days" not in pending:
        return f"pending: {unmarked}"
    return (f"pending: {pending['young']} merged under {pending['min_age_days']} days, "
            f"{pending['young_backed_out']} of them backed out; {unmarked}")


def review_rows(records: list[dict], stages: dict[str, dict], policy: dict | None) -> list[dict]:
    """One review_category_recurs row per category in the window's runs that ran a reviewer.* stage.
    n is those runs, with or without review_findings; k is the runs that name the category, once per
    run whatever its passes and severities."""
    runs = [r for r in records
            if any(s in stages and resolve_role(stages, s).startswith("reviewer.") for s in r.get("stages") or [])]
    if policy:
        runs = runs[-policy["findings"]["window"]:]
    n, seen = len(runs), {}  # category -> (k, index of the worst severity)
    for r in runs:
        worst: dict[str, int] = {}
        for f in r.get("review_findings") or []:
            sev = REVIEW_SEVERITIES.index(f["severity"]) if f.get("severity") in REVIEW_SEVERITIES else 0
            worst[f.get("category")] = max(worst.get(f.get("category"), 0), sev)
        for cat, sev in worst.items():
            k, w = seen.get(cat, (0, 0))
            seen[cat] = (k + 1, max(w, sev))
    rule = policy["review_category"] if policy else None
    rows = []
    for cat in sorted(seen, key=str):
        k, w = seen[cat]
        value, threshold = k / n, rule["min_runs_with"] if rule else None
        if not rule:
            state = "no policy"
        elif n < rule["min_runs"]:
            value, state = None, f"not enough data (n < {rule['min_runs']})"
        else:
            state = "finding" if k >= threshold else "ok"
        rows.append({"key": f"review/{cat}", "kind": REVIEW_KIND, "k": k, "n": n, "value": value,
                     "threshold": threshold, "state": state, "worst": REVIEW_SEVERITIES[w]})
    return rows


# ---- improvements: entries, the baseline cut, verify


def improvements(events: list[dict]) -> dict[int, dict]:
    """Each `improvement` event by seq, with its state (its last mark's, else proposed), the seq of
    its applied mark (the effective seq) and of its kept or reverted mark."""
    out: dict[int, dict] = {}
    for e in events:
        if e.get("kind") == "improvement":
            out[e["seq"]] = {"entry": e, "state": "proposed", "applied": None, "closed": None}
        elif e.get("kind") == "improvement-mark" and e.get("target") in out:
            x = out[e["target"]]
            x["state"] = e.get("state")
            if e.get("state") == "applied":
                x["applied"] = e["seq"]
            elif e.get("state") in ("kept", "reverted"):
                x["closed"] = e["seq"]
    return out


def stage_decider(entries: dict[int, dict], project: str, stage: str, before: float = float("inf")) -> tuple[int | None, int]:
    """(open entry id or None, cut) from the most recent entry on this project and stage with a seq
    below `before`. A withdrawn entry changed nothing, so the one before it decides. The cut is the
    effective seq of a kept entry, the reverted mark's seq of a reverted one, else 0; an open entry
    keeps the cut of the entries before it, so its rows count what its baseline counts."""
    for seq in sorted(entries, reverse=True):
        x = entries[seq]
        e = x["entry"]
        if seq >= before or e.get("project") != project or e.get("stage") != stage:
            continue
        if x["state"] in OPEN_STATES:
            return seq, stage_decider(entries, project, stage, seq)[1]
        if x["state"] == "kept":
            return None, x["applied"] or 0
        if x["state"] == "reverted":
            return None, x["closed"] or 0
    return None, 0


def split_metric(text: str) -> tuple[str, str]:
    key, sep, name = text.rpartition(":")
    return (key, name) if sep else (text, "")


def metric_keys(data: dict) -> set[str]:
    """Every metric key the config has an id for: the garden row keys, and `run`."""
    return {spec[0] for spec in garden_specs(data)} | {"run"}


def check_metric(text: str, data: dict) -> tuple[str, str]:
    key, name = split_metric(text)
    kind = key.partition("/")[0]
    if name not in METRICS.get(kind, ()):
        known = ", ".join(f"{k}{'' if k == 'run' else '/<id>'}:{'|'.join(v)}" for k, v in METRICS.items())
        raise FactoryError(f"--metric {text}: not a metric ({known})")
    if key not in metric_keys(data):
        raise FactoryError(f"--metric {text}: {key} is not an id in factory.yml")
    return key, name


def margin_of(name: str, policy: dict) -> Fraction:
    return Fraction(str(policy["verify"]["margin"]["mean" if name in MEAN_METRICS else "rate"]))


def _stats(points: list[int], seqs: list[int]) -> dict:
    n = len(points)
    return {"k": sum(points), "n": n, "value": Fraction(sum(points)) / n if n else None,
            "seq": [seqs[0], seqs[-1]] if seqs else None}


def _num(v: Fraction | None) -> float | None:
    return None if v is None else float(v)


def _counts(c: dict[str, int]) -> str:
    return ", ".join(f"{m} x{n}" for m, n in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


def baseline_records(events: list[dict], entries: dict[int, dict], entry: dict, data: dict, policy: dict,
                     before: int, upto: int) -> list[tuple[dict, int]]:
    """(record, point) for the last verify.baseline_max eligible records with cut < seq < upto, where
    the cut comes from the most recent entry on the stage below `before`."""
    key, name = split_metric(entry["hypothesis"]["metric"])
    stages = stage_map(data)
    _open, cut = stage_decider(entries, entry["project"], entry["stage"], before)
    runs = [r for r in effective_records(events) if "stages" in r and r.get("project") == entry["project"]]
    settled = settled_points(runs, events, policy) if name == "backout_rate" else None
    pts = [(r, p) for r in runs if cut < r["seq"] < upto for p in [metric_point(r, key, name, stages, settled)] if p is not None]
    return pts[-policy["verify"]["baseline_max"]:]


def meets(value: Fraction | None, hyp: dict) -> bool:
    if value is None:
        return False
    target = Fraction(str(hyp["target"]))
    return value <= target if hyp["direction"] == "down" else value >= target


def evaluate(events: list[dict], iid: int, data: dict, policy: dict) -> dict:
    """What `verify ID` prints, as data. Pure: reads the events, writes nothing."""
    entries = improvements(events)
    x = entries[iid]
    e, hyp = x["entry"], x["entry"]["hypothesis"]
    key, name = split_metric(hyp["metric"])
    stages = stage_map(data)
    a = x["applied"]
    # Unapplied, `a` is the next seq, as propose takes it: marking it applied now would give this baseline.
    base = baseline_records(events, entries, e, data, policy, before=iid, upto=a or len(events) + 1)
    runs = [r for r in effective_records(events) if "stages" in r and r.get("project") == e["project"]]
    settled = settled_points(runs, events, policy) if name == "backout_rate" else None
    after, left_out = [], 0
    if a:
        end = x["closed"] or float("inf")
        for r in runs:
            if a < r["seq"] < end:
                p = metric_point(r, key, name, stages, settled)
                if p is None:
                    continue
                if r.get("factory_sha256") == e["base_sha256"]:
                    left_out += 1
                else:
                    after.append((r, p))
    b_stats = _stats([p for _, p in base], [r["seq"] for r, _ in base])
    a_stats = _stats([p for _, p in after], [r["seq"] for r, _ in after])
    guards = []
    for g in GUARDS:
        if g == hyp["metric"]:
            continue
        gname = split_metric(g)[1]
        gb = _stats([metric_point(r, "run", gname, stages) for r, _ in base], [])
        ga = _stats([metric_point(r, "run", gname, stages) for r, _ in after], [])
        margin = margin_of(gname, policy)
        worse_by = ga["value"] - gb["value"] if gb["n"] and ga["n"] else None
        state = "-" if worse_by is None else ("worse" if worse_by > margin else "ok")
        guards.append({"metric": g, "baseline": gb, "after": ga, "worse_by": worse_by, "margin": margin, "state": state})

    vp = policy["verify"]
    missing = []
    if not a:
        moved = sum(1 for r in runs if r["seq"] > iid and r.get("factory_sha256") != e["base_sha256"])
        missing.append(f"not marked applied; {moved} records since #{iid} carry a different factory.yml hash")
    elif a_stats["n"] < hyp["min_runs"]:
        missing.append(f"after: {a_stats['n']}/{hyp['min_runs']} runs")
    if b_stats["n"] < vp["min_baseline_runs"]:
        missing.append(f"baseline: {b_stats['n']}/{vp['min_baseline_runs']} runs")
    margin = margin_of(name, policy)
    if missing:
        verdict, reason = "inconclusive", "; ".join(missing)
    else:
        B, A = b_stats["value"], a_stats["value"]
        against = A - B if hyp["direction"] == "down" else B - A
        better = A < B if hyp["direction"] == "down" else A > B
        worse = [g["metric"] for g in guards if g["state"] == "worse"]
        if against > margin:
            verdict, reason = "regressed", f"{hyp['metric']} moved the wrong way by {float(against):.2f} (margin {float(margin):.2f})"
        elif meets(A, hyp) and better and not worse:
            verdict, reason = "confirmed", "target met"
        elif not meets(A, hyp):
            verdict, reason = "not confirmed", "target missed"
        elif not better:
            verdict, reason = "not confirmed", "target met; no better than the baseline"
        else:
            verdict, reason = "not confirmed", f"target met; {', '.join(worse)} got worse"

    proposal = None
    if x["state"] == "applied" and verdict != "inconclusive":
        mark = "\n  factory garden mark {id} {state} --by NAME"
        if verdict == "regressed":
            edit = e["edit"] if e["edit"].endswith("\n") else e["edit"] + "\n"
            proposal = (f"revert the edit registered in #{iid}. The edit was:\n{edit}then run"
                        + mark.format(id=iid, state="reverted"))
        elif verdict == "not confirmed":
            proposal = f"drop the rule. Revert the edit registered in #{iid}, then run" + mark.format(id=iid, state="reverted")
        else:
            proposal = "keep the edit. Run" + mark.format(id=iid, state="kept")

    return {"id": iid, "entry": e, "state": x["state"], "applied": a, "hypothesis": hyp, "baseline": b_stats,
            "after": a_stats, "left_out": left_out, "guards": guards,
            "confounders": confounders(events, entries, iid, base, after, stages),
            "verdict": verdict, "reason": reason, "proposal": proposal}


def confounders(events: list[dict], entries: dict[int, dict], iid: int, base: list, after: list,
                stages: dict[str, dict]) -> list[str]:
    """What else changed across the two windows. Listed only; never changes the verdict."""
    e = entries[iid]["entry"]
    out: list[str] = []
    recs = [r for r, _ in base] + [r for r, _ in after]
    roles: list[str] = []  # the roles each record's stages resolve to, and the roles it names a model for
    for r in recs:
        used = [resolve_role(stages, s) for s in r.get("stages") or [] if s in stages]
        for role in [*used, *(r.get("models") or {})]:
            if role != "human" and role not in roles:
                roles.append(role)

    def models(window, role):
        c: dict[str, int] = {}
        for r, _ in window:
            used = {resolve_role(stages, s) for s in r.get("stages") or [] if s in stages}
            if role in used or role in (r.get("models") or {}):
                m = (r.get("models") or {}).get(role, "unknown")
                c[m] = c.get(m, 0) + 1
        return c

    for role in roles:
        bc, ac = models(base, role), models(after, role)
        if set(bc) | set(ac) == {"unknown"}:
            out.append(f"model unknown for role {role}")
        elif set(bc) != set(ac) or "unknown" in bc or "unknown" in ac:
            out.append(f"model: {role}  baseline {_counts(bc) or 'none'} | after {_counts(ac) or 'none'}")
    other_hash = sum(1 for r, _ in base if r.get("factory_sha256") != e["base_sha256"])
    if other_hash:
        out.append(f"factory.yml: {other_hash} baseline records ran a factory.yml other than the one #{iid} was proposed on")
    hashes = {r.get("factory_sha256") for r, _ in after}
    if len(hashes) > 1:
        out.append(f"factory.yml: {len(hashes)} hashes in the after window")
    if base and after:  # a stamp per window, a record without it as None
        names = list(dict.fromkeys(n for r in recs for n in r.get("stamps") or {}))
        for name in names:
            if ({(r.get("stamps") or {}).get(name) for r, _ in base}
                    != {(r.get("stamps") or {}).get(name) for r, _ in after}):
                out.append(f"stamp {name} differs")
    versions: dict[str, int] = {}
    for r in recs:
        v = r.get("factory_version", "unknown")
        versions[v] = versions.get(v, 0) + 1
    if len(versions) > 1:
        out.append(f"factory version: {_counts(versions)}")
    if recs:
        lo, hi = min(r["seq"] for r in recs), max(r["seq"] for r in recs)
        for ev in events:
            if not lo < ev["seq"] < hi:
                continue
            if ev.get("kind") == "step":
                who = f" ({ev['model']}/{ev['role']})" if ev.get("model") and ev.get("role") else ""
                out.append(f"ramp: step {ev.get('from')} -> {ev.get('to')}{who} at seq {ev['seq']}")
            elif (ev.get("kind") == "improvement-mark" and ev.get("target") != iid and ev.get("state") in ("applied", "reverted")
                  and entries.get(ev.get("target"), {}).get("entry", {}).get("project") == e["project"]):
                out.append(f"other entries: #{ev['target']} {ev['state']} at seq {ev['seq']}")
    return out


def unknown_ids(records: list[dict], data: dict) -> dict[str, int]:
    """Stage, gate and role ids that records carry and the config lacks, with how many records carry each."""
    stages = stage_map(data)
    gates = {g.get("id") for g in gates_of(data)}
    roles = set(load_roles()) | {r.get("id") for r in data.get("roles_extra") or [] if isinstance(r, dict)}
    counts: dict[str, int] = {}
    for rec in records:
        ids = {f"stage/{s}" for s in [*(rec.get("stages") or []), *(rec.get("skipped") or []),
                                      *(k for m in COUNT_MAPS for k in rec.get(m) or {})] if s not in stages}
        ids |= {f"gate/{g}" for g in rec.get("gates") or {} if g not in gates}
        ids |= {f"role/{r}" for r in rec.get("models") or {} if r not in roles}
        for i in ids:
            counts[i] = counts.get(i, 0) + 1
    return dict(sorted(counts.items()))



def _filter_runs_by_model(runs: list[dict], model: str, role: str | None = None) -> list[dict]:
    """Keep run records where `model` participated (in `role` when given, else in any role)."""
    out = []
    for r in runs:
        models = r.get("models") or {}
        if role is not None:
            if models.get(role) == model:
                out.append(r)
        elif model in models.values():
            out.append(r)
    return out


def _model_metric(mruns: list[dict], key: str, name: str, stages: dict[str, dict]) -> dict:
    pts = [p for p in (metric_point(r, key, name, stages) for r in mruns) if p is not None]
    n = len(pts)
    k = sum(pts)
    return {"k": k, "n": n, "value": (k / n) if n else None}


def _backout_metric(rows: list[dict]) -> dict:
    """The models column: the backout row's k/n, with no value under postmerge.min_merged."""
    row = next((r for r in rows if r["kind"] == "backout_rate"), None)
    if row is None:
        return {"k": 0, "n": 0, "value": None}
    return {"k": row["k"], "n": row["n"], "value": row["value"]}


def cmd_garden_models(args) -> int:
    """Slice and compare live-run metrics by model (optionally scoped to a role). Read-only."""
    if args.html:
        raise FactoryError("--html cannot be combined with garden models")
    policy = read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy") if args.policy else None
    _path, digest, data = record_config(args.config, run=True, who="garden models")
    project = data["project"]
    stages = stage_map(data)
    role = args.models_role or args.role
    if role is not None:
        known_roles = (set(load_roles()) | {r.get("id") for r in data.get("roles_extra") or [] if isinstance(r, dict)}) - {"human"}
        if role not in known_roles:
            raise FactoryError(f"--role {role}: not a role a model can fill (human is not one)")
    selected_models = list(dict.fromkeys([*(args.models_list or []), *([args.model] if args.model else [])]))
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():
        if args.json:
            sys.stdout.write(json.dumps({"project": project, "factory_sha256": digest, "role": role,
                                         "models": [], "delta": None}) + "\n")
        else:
            sys.stdout.write("no records\n")
        return OK
    events = ramp.events()
    warn(ramp.read_warnings)
    every = effective_records(events)
    runs = [r for r in every if "stages" in r and r.get("project") == project]
    if selected_models:
        model_names = selected_models
    else:
        seen: set[str] = set()
        for r in runs:
            mm = r.get("models") or {}
            if role is not None:
                if role in mm:
                    seen.add(mm[role])
            else:
                seen.update(mm.values())
        model_names = sorted(seen)
    if not model_names:
        if args.json:
            sys.stdout.write(json.dumps({"project": project, "factory_sha256": digest, "role": role,
                                         "models": [], "delta": None}) + "\n")
        else:
            scope = f" for role {role}" if role else ""
            sys.stdout.write(f"no model-attributed run records for {project}{scope}\n")
        return OK
    role_in_config = role is not None and any(resolve_role(stages, s) == role for s in stages)
    fix_key = f"role/{role}" if role_in_config else "run"
    summaries = []
    any_finding = False
    for m in model_names:
        mruns = _filter_runs_by_model(runs, m, role)
        rows = garden_rows(mruns, data, policy) + [backout_row(mruns, events, policy)] if mruns else []
        n_findings = sum(1 for row in rows if row["state"] == "finding")
        if n_findings > 0:
            any_finding = True
        summaries.append({
            "model": m,
            "runs": len(mruns),
            "stop_rate": _model_metric(mruns, "run", "stop_rate", stages),
            "fix_rounds": _model_metric(mruns, fix_key, "fix_rounds", stages),
            "override_rate": _model_metric(mruns, "run", "override_rate", stages),
            "wake_ups": _model_metric(mruns, "run", "wake_ups", stages),
            "backout_rate": _backout_metric(rows),
            "findings": n_findings,
            "rows": rows,
        })
    delta = None
    if len(selected_models) == 2:
        a, b = summaries[0], summaries[1]
        delta = {"incumbent": a["model"], "candidate": b["model"]}
        for metric in ("stop_rate", "fix_rounds", "override_rate", "wake_ups", "backout_rate"):
            av, bv = a[metric]["value"], b[metric]["value"]
            delta[metric] = round(bv - av, 4) if (av is not None and bv is not None) else None
    code = FINDINGS if (policy and any_finding) else OK
    if args.json:
        sys.stdout.write(json.dumps({
            "project": project, "factory_sha256": digest, "role": role,
            "models": summaries, "delta": delta,
        }) + "\n")
        return code
    scope = f"  role {role}" if role else ""
    lines = [f"garden models: {project}{scope}  factory.yml {digest[:12]}"]
    table = [("model", "runs", "stop_rate", "fix_rounds", "override_rate", "wake_ups", "backout_rate", "findings")]
    for s in summaries:
        def _fmt(mstat):
            return "-" if mstat["value"] is None else f"{mstat['value']:.2f} ({mstat['k']}/{mstat['n']})"
        table.append((
            s["model"], str(s["runs"]), _fmt(s["stop_rate"]), _fmt(s["fix_rounds"]),
            _fmt(s["override_rate"]), _fmt(s["wake_ups"]), _fmt(s["backout_rate"]),
            str(s["findings"]) if policy else "-",
        ))
    widths = [max(len(row[i]) for row in table) for i in range(len(table[0]) - 1)]
    lines += ["  ".join([*(c.ljust(w) for c, w in zip(row, widths)), row[-1]]) for row in table]
    if delta is not None:
        parts = []
        for metric in ("stop_rate", "fix_rounds", "override_rate", "wake_ups", "backout_rate"):
            val = delta[metric]
            parts.append(f"{metric} {'-' if val is None else f'{val:+.2f}'}")
        lines.append(f"delta ({delta['candidate']} - {delta['incumbent']}): " + ", ".join(parts))
    if not policy:
        lines.append("no --policy: counts only, no thresholds applied")
    sys.stdout.write("\n".join(lines) + "\n")
    return code


TIMING_STAGE_MAPS = ("stage_duration_s", "stage_retry_s", "stage_queue_s", "human_wait_s", "role_wait_s")


def minutes(seconds: int) -> str:
    """Whole seconds as minutes to one decimal, rounded half up with integer arithmetic."""
    tenths = (seconds * 10 + 30) // 60
    return f"{tenths // 10}.{tenths % 10}"


def timing_report(runs: list[dict], data: dict) -> dict:
    """Per stage and per gate, the seconds summed over the measured runs (those with run_wall_s).
    Stages follow the config's order, then ids the config no longer has; gates are in id order."""
    measured = [r for r in runs if isinstance(r.get("run_wall_s"), int)]
    stages: dict[str, dict] = {}
    gates: dict[str, dict] = {}
    for r in measured:
        keys = list(dict.fromkeys(k for m in TIMING_STAGE_MAPS for k in r.get(m) or {}))
        for s in keys:
            row = stages.setdefault(s, {"runs": 0, **{m: 0 for m in TIMING_STAGE_MAPS}})
            row["runs"] += 1
            for m in TIMING_STAGE_MAPS:
                row[m] += (r.get(m) or {}).get(s, 0)
        for g, v in (r.get("gate_wait_s") or {}).items():
            row = gates.setdefault(g, {"runs": 0, "wait_s": 0})
            row["runs"] += 1
            row["wait_s"] += v
    order = [s["id"] for s in data["stages"]]
    ids = [s for s in order if s in stages] + sorted(s for s in stages if s not in order)
    return {"runs": len(runs), "measured": len(measured), "wall_s": sum(r["run_wall_s"] for r in measured),
            "stages": [{"stage": s, "runs": stages[s]["runs"],
                        "compute_s": stages[s]["stage_duration_s"] - stages[s]["stage_retry_s"],
                        "retry_s": stages[s]["stage_retry_s"], "queue_s": stages[s]["stage_queue_s"],
                        "human_wait_s": stages[s]["human_wait_s"], "role_wait_s": stages[s]["role_wait_s"]}
                       for s in ids],
            "gates": [{"gate": g, "runs": gates[g]["runs"], "wait_s": gates[g]["wait_s"]} for g in sorted(gates)]}


def _timing_table(rows: list[list[str]], minute_cols: int) -> list[str]:
    """The first column left-aligned, the rest right-aligned, two spaces apart. The last
    `minute_cols` columns are at least five wide, room for 999.9 under a short header."""
    n = len(rows[0])
    widths = [max(len(r[i]) for r in rows) for i in range(n)]
    for i in range(n - minute_cols, n):
        widths[i] = max(widths[i], 5)
    return ["  ".join([r[0].ljust(widths[0]), *(c.rjust(w) for c, w in zip(r[1:], widths[1:]))]) for r in rows]


def timing_text(report: dict) -> str:
    lines = [f"timing: {report['measured']} of {report['runs']} runs measured"
             + (f", wall {minutes(report['wall_s'])} min" if report["measured"] else "")]
    cols = ("compute_s", "retry_s", "queue_s", "human_wait_s", "role_wait_s")
    if report["stages"]:
        rows = [["stage", "runs", "compute", "retry", "queue", "human wait", "role wait"]]
        rows += [[r["stage"], str(r["runs"]), *(minutes(r[c]) for c in cols)] for r in report["stages"]]
        rows.append(["total", "", *(minutes(sum(r[c] for r in report["stages"])) for c in cols)])
        lines += _timing_table(rows, len(cols))
    if report["gates"]:
        if report["stages"]:
            lines.append("")
        rows = [["gate", "runs", "wait"]] + [[r["gate"], str(r["runs"]), minutes(r["wait_s"])] for r in report["gates"]]
        lines += _timing_table(rows, 1)
    return "\n".join(lines) + "\n"


def cmd_garden_timing(args) -> int:
    """Where the measured runs spent their time. Read-only, and never a finding: exit 0 or 2."""
    if args.garden_cmd:
        raise FactoryError(f"--timing cannot be combined with garden {args.garden_cmd}")
    for flag, value in (("--html", args.html), ("--model", args.model), ("--role", args.role)):
        if value:
            raise FactoryError(f"--timing cannot be combined with {flag}")
    attribution = timing_attribution_args(args)
    policy = read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy") if args.policy else None
    _path, digest, data = record_config(args.config, run=True, who="garden")
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    runs: list[dict] = []
    if ramp.log_path.exists():
        events = ramp.events()
        warn(ramp.read_warnings)
        runs = [r for r in effective_records(events) if "stages" in r and r.get("project") == data["project"]]
        if policy:
            runs = runs[-policy["findings"]["window"]:]
    report = timing_report(runs, data)
    if attribution:
        report["attribution"] = attribution_report(runs, attribution, data, digest)
    text = "" if args.json else timing_text(report)
    if attribution and not args.json:
        text += "\n" + attribution_text(report["attribution"])
    sys.stdout.write(json.dumps({"timing": report}) + "\n" if args.json else text)
    return OK


# --------------------------------------------------------------------------
# garden --timing attribution: explicit --link groups and --phase labels, read from run logs.
# Opt in only: nothing here runs, and nothing in the report changes, without one of its flags.
# --------------------------------------------------------------------------

PHASE_LABEL = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
STAGE_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
TOPIC = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")  # run-log.v2 external topic
EVENT_FIELD = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")


def parse_phases(raws: list[str]) -> list[dict]:
    """--phase LABEL=STAGE[,STAGE...] or LABEL=external:TOPIC..external:TOPIC, labels unique."""
    out, seen = [], set()
    for raw in raws:
        label, sep, spec = raw.partition("=")
        if not sep or not PHASE_LABEL.match(label) or not spec:
            raise FactoryError(f"--phase {raw}: give LABEL=STAGE[,STAGE...] or LABEL=external:TOPIC..external:TOPIC, "
                               "LABEL in lowercase letters, digits and single hyphens")
        if label in seen:
            raise FactoryError(f"--phase {raw}: label {label!r} given twice")
        seen.add(label)
        if ".." in spec:
            ends = spec.split("..")
            topics = [e[len("external:"):] for e in ends if e.startswith("external:")]
            if len(ends) != 2 or len(topics) != 2 or not all(TOPIC.match(t) for t in topics):
                raise FactoryError(f"--phase {raw}: an interval is external:TOPIC..external:TOPIC")
            out.append({"label": label, "rule": spec, "topics": topics})
            continue
        stages = spec.split(",")
        bad = [s for s in stages if not STAGE_ID.match(s)]
        if bad:
            raise FactoryError(f"--phase {raw}: {bad[0]!r} is not a stage id")
        out.append({"label": label, "rule": spec, "stages": set(stages)})
    return out


def parse_links(raws: list[str]) -> list[list[str]]:
    groups: list[list[str]] = []
    owner: dict[str, str] = {}
    for raw in raws:
        tasks = list(dict.fromkeys(t.strip() for t in raw.split(",")))
        if any(not t for t in tasks) or len(tasks) < 2:
            raise FactoryError(f"--link {raw}: give two or more distinct task ids, comma separated")
        for t in tasks:
            if t in owner:
                raise FactoryError(f"--link {raw}: {t} is already in --link {owner[t]}; a run belongs to one group")
            owner[t] = raw
        groups.append(tasks)
    return groups


def timing_attribution_args(args) -> dict | None:
    """The parsed attribution flags, or None when none was given. Refuses them without --timing."""
    links, phases, logs = getattr(args, "link", None), getattr(args, "phase", None), getattr(args, "run_logs", None)
    before = bool(getattr(args, "pre_start", False))
    if not (links or phases or logs or before) and getattr(args, "event_time", None) is not None:
        raise FactoryError("--event-time: only with --timing and a --phase external pair")
    if not (links or phases or logs or before):
        return None
    if not getattr(args, "timing", False):
        given = [f for f, v in (("--run-logs", logs), ("--link", links), ("--phase", phases),
                                ("--pre-start", before)) if v]
        raise FactoryError(f"{', '.join(given)}: only with --timing")
    if not (links or phases or before):
        raise FactoryError("--run-logs: give --link, --phase or --pre-start to read the logs for")
    if not logs:
        flag = "--link" if links else "--phase" if phases else "--pre-start"
        raise FactoryError(f"{flag}: needs --run-logs DIR, the directory of run logs")
    if not Path(logs).is_dir():
        raise FactoryError(f"--run-logs {logs}: not a directory")
    parsed = parse_phases(phases or [])
    event_time = getattr(args, "event_time", None)
    if event_time is not None:
        if not any("topics" in p for p in parsed):
            raise FactoryError("--event-time: only with a --phase LABEL=external:TOPIC..external:TOPIC")
        if not EVENT_FIELD.match(event_time):
            raise FactoryError(f"--event-time {event_time}: give one top-level payload field name")
    return {"dir": Path(logs), "links": parse_links(links or []), "phases": parsed, "event_time": event_time,
            "pre_start": before}


def _epoch(ts: str) -> int:
    return calendar.timegm(sc.parse_time(ts).utctimetuple())


def run_log_path(logs: Path, task: str) -> tuple[Path | None, str | None]:
    """DIR/<task>/run.jsonl, else DIR/<task>.jsonl; never a search. A task id that is not one plain
    path segment names no log, and a task with both files is left out rather than guessed."""
    if Path(task).name != task or task in (".", ".."):
        return None, "no-log"
    found = [p for p in (logs / task / "run.jsonl", logs / f"{task}.jsonl") if p.is_file()]
    if len(found) == 2:
        return None, "two-logs"
    return (found[0], None) if found else (None, "no-log")


def read_run_log(logs: Path, task: str, record: dict) -> tuple[dict | None, str | None]:
    """The run's events and span and None, or None and why the log cannot stand for the record. Its
    start event must name the record's project and factory_sha256 where the record has them, and its
    first-to-last `ts` must equal the record's run_wall_s."""
    path, reason = run_log_path(logs, task)
    if path is None:
        return None, reason
    try:
        fh = open_run_log(path, False)
        try:
            raw = fh.read()
        finally:
            fh.close()
        events = parse_run_log(path, raw)
    except (FactoryError, OSError):
        return None, "bad-log"
    if ts_problem(path, events):
        return None, "bad-ts"
    for field, reason in (("project", "project-mismatch"), ("factory_sha256", "pin-mismatch")):
        if field in record and events[0].get(field) != record[field]:
            return None, reason
    span = (_epoch(events[0]["ts"]), _epoch(events[-1]["ts"]))
    if span[1] - span[0] != record["run_wall_s"]:
        return None, "wall-mismatch"
    return {"path": path, "events": events, "span": span}, None


def stage_intervals(log: dict, data: dict, digest: str) -> tuple[list[dict] | None, str | None]:
    """The run's timed intervals from `run_intervals`, replayed against the config garden read, and
    None; or None and why not. The log must have been written under that same config (its start
    event's factory_sha256), since another config can give other stages."""
    if log["events"][0].get("factory_sha256") != digest:
        return None, "config-mismatch"
    trace: list[dict] = []
    try:
        run = replay_run(log["path"], log["events"], data, trace)
    except FactoryError:
        return None, "replay-refused"
    return run_intervals(log["events"], trace, run), None


def _union(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _length(intervals: list[tuple[int, int]]) -> int:
    return sum(b - a for a, b in _union(intervals))


def _minus(intervals: list[tuple[int, int]], taken: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """`intervals` less `taken`, a union (sorted and disjoint)."""
    out = []
    for a, b in _union(intervals):
        for c, d in taken:
            if d <= a or c >= b:
                continue
            if c > a:
                out.append((a, c))
            a = max(a, d)
            if a >= b:
                break
        if a < b:
            out.append((a, b))
    return out


def phase_intervals(phase: dict, log: dict, event_time: str | None) -> dict:
    """A label's intervals in one run. Stages: the intervals `run_intervals` counts toward any of the
    stages' duration, as `stage_duration_s` does. Topics: an `external` event on the first topic opens
    an interval for its `key`, and the next one on the second topic with the same key closes it, so
    intervals of different keys never pair with each other. Their times are the lines' `ts`, or with
    `event_time` the payload field of that name; a pair either end of which has no such time, or
    ends before it starts, is `untimed`. An interval still open at the last event is `open`. Neither
    counts any seconds."""
    if "stages" in phase:
        return {"intervals": [(iv["start"], iv["end"]) for iv in log["intervals"]
                              if phase["stages"] & set(iv["duration"])], "open": 0, "untimed": 0}
    first, second = phase["topics"]
    closed, began, untimed = [], {}, 0

    def when(ev: dict) -> int | None:
        if event_time is None:
            return _epoch(ev["ts"])
        value = ev.get("payload", {}).get(event_time)
        return _epoch(value) if sc.parse_time(value) is not None else None

    for ev in log["events"]:
        if ev.get("event") != "external":
            continue
        key = ev.get("key")
        if ev.get("topic") == second and key in began:
            a, b = began.pop(key), when(ev)
            if a is None or b is None or b < a:
                untimed += 1
            else:
                closed.append((a, b))
        elif ev.get("topic") == first and key not in began:
            began[key] = when(ev)
    return {"intervals": closed, "open": len(began), "untimed": untimed}


def _within(intervals: list[tuple[int, int]], spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The parts of `intervals` inside `spans`, a union."""
    return [(max(a, c), min(b, d)) for a, b in intervals for c, d in spans if min(b, d) > max(a, c)]


def pre_start_report(tasks: list[str], load, left_out) -> dict:
    """Seconds before each run's `start` line, from the stamps in its log (`next_cmd.pre_start`).
    Each run counts its own: a `--link` group changes nothing here. A run whose log cannot stand for
    its record is `excluded` with the reason, and one whose log has no usable `request.received`
    stamp is `unstamped`; neither adds seconds, so a total covers the `stamped` runs only, and a
    part no stamped run has is left out of the totals as it is of the rows. The record's
    `run_wall_s` still starts at the `start` line and is not part of `pre_start_s`."""
    rows, unstamped = [], []
    for task in tasks:
        log = load(task)[0]
        if log is None:
            continue
        got = pre_start(log["events"])
        if got is None:
            unstamped.append(task)
        else:
            rows.append({"task": task, "run_wall_s": log["span"][1] - log["span"][0], **got})
    out = {"runs": len(rows) + len(unstamped), "stamped": len(rows), "unstamped": unstamped,
           "excluded": left_out(tasks)}
    for field in ("pre_start_s", *PRE_START_PARTS, "run_wall_s", "untimed"):
        if field not in PRE_START_PARTS or any(field in r for r in rows):
            out[field] = sum(r.get(field, 0) for r in rows)
    out["rows"] = rows
    return out


def attribution_report(runs: list[dict], opts: dict, data: dict, digest: str) -> dict:
    """Group walls counted once and optional phase seconds, for the measured runs of the report.
    A run is used only when its log stands for its record (`read_run_log`); every other run is listed
    with a reason and keeps its recorded wall in the separate total (as `excluded_wall_s`). Stage
    labels also need the log replayed under the config garden read; a run that cannot be is left
    out of the phases only. A linked task with no measured record adds nothing and is listed."""
    measured = {r["task"]: r for r in runs if isinstance(r.get("run_wall_s"), int) and isinstance(r.get("task"), str)}
    separate = sum(r["run_wall_s"] for r in runs if isinstance(r.get("run_wall_s"), int))
    cache: dict[str, tuple] = {}

    def load(task: str) -> tuple[dict | None, str | None]:
        if task not in cache:
            cache[task] = read_run_log(opts["dir"], task, measured[task]) if task in measured else (None, "no-record")
        return cache[task]

    def phase_load(task: str) -> tuple[dict | None, str | None]:
        log, reason = load(task)
        if log is None or not any("stages" in p for p in opts["phases"]):
            return log, reason
        if "intervals" not in log:
            log["intervals"], log["replay"] = stage_intervals(log, data, digest)
        return (None, log["replay"]) if log["replay"] else (log, None)

    def left_out(tasks, how=load) -> list[dict]:
        return [{"task": t, "reason": how(t)[1], "wall_s": measured[t]["run_wall_s"] if t in measured else None}
                for t in tasks if how(t)[0] is None]

    groups, grouped = [], set()
    for tasks in opts["links"]:
        covered = [t for t in tasks if load(t)[0] is not None]
        excluded = left_out(tasks)
        spans = [load(t)[0]["span"] for t in covered]
        own = sum(measured[t]["run_wall_s"] for t in covered)
        union = _length(spans)
        reach = (max(b for _a, b in spans) - min(a for a, _b in spans)) if spans else 0
        groups.append({"runs": tasks, "covered": covered, "excluded": excluded,
                       "coverage": "complete" if not excluded else "partial" if covered else "none",
                       "separate_s": own, "union_s": union, "overlap_s": own - union, "gap_s": reach - union,
                       "excluded_wall_s": sum(e["wall_s"] or 0 for e in excluded),
                       "missing_records": [e["task"] for e in excluded if e["reason"] == "no-record"]})
        grouped.update(tasks)
    overlap = sum(g["overlap_s"] for g in groups)
    out: dict = {"separate_wall_s": separate, "attributed_wall_s": separate - overlap, "overlap_s": overlap,
                 "excluded_wall_s": sum(g["excluded_wall_s"] for g in groups),
                 "missing_records": [t for g in groups for t in g["missing_records"]], "groups": groups}
    if opts.get("pre_start"):
        out["pre_start"] = pre_start_report(list(measured), load, left_out)
    if not opts["phases"]:
        return out
    members = [[t for t in tasks if t in measured] for tasks in opts["links"]]
    members += [[t] for t in measured if t not in grouped]
    units = [u for u in ([t for t in m if phase_load(t)[0] is not None] for m in members) if u]
    excluded = [e for m in members for e in left_out(m, phase_load)]
    labels = [{"label": p["label"], "rule": p["rule"], "seconds": 0, "shared_s": 0, "runs_with": 0, "intervals": 0,
               "open": 0, "untimed": 0, "outside_s": 0}
              for p in opts["phases"]]
    base = 0
    for unit in units:
        spans = _union([load(t)[0]["span"] for t in unit])
        base += _length(spans)
        taken: list[tuple[int, int]] = []
        for p, row in zip(opts["phases"], labels):
            found: list[tuple[int, int]] = []
            claimed: list[tuple[int, int]] = []
            for t in unit:
                log = load(t)[0]
                got = phase_intervals(p, log, opts["event_time"])
                mine_raw = [iv for iv in got["intervals"] if iv[1] > iv[0]]
                found += mine_raw
                # payload times can fall outside the run that logged them; only the part inside that
                # run's own span counts, even when a linked run was running then
                claimed += _within(mine_raw, [log["span"]])
                for k in ("open", "untimed"):
                    row[k] += got[k]
                row["intervals"] += len(got["intervals"])
                row["runs_with"] += int(bool(got["intervals"]))
            claimed = _union(claimed)
            # seconds + shared_s + outside_s is the union of the label's intervals before clipping
            row["outside_s"] += _length(found) - _length(claimed)
            mine = _minus(claimed, taken)
            row["seconds"] += _length(mine)
            row["shared_s"] += _length(claimed) - _length(mine)
            taken = _union(taken + claimed)
    out["phases"] = {"base_s": base, "units": len(units), "runs": sum(len(u) for u in units), "excluded": excluded,
                     "excluded_wall_s": sum(e["wall_s"] for e in excluded), "event_time": opts["event_time"],
                     "labels": labels, "unlabelled_s": base - sum(r["seconds"] for r in labels)}
    return out


def _rows(rows: list[list[str]], right: int) -> list[str]:
    """The first column left-aligned, the next `right` columns right-aligned, the rest left-aligned;
    two spaces apart, trailing spaces trimmed."""
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    out = []
    for r in rows:
        cells = [c.rjust(w) if 1 <= i <= right else c.ljust(w) for i, (c, w) in enumerate(zip(r, widths))]
        out.append("  ".join(cells).rstrip())
    return out


def _left_out(items: list[dict]) -> str:
    return ", ".join(f"{e['task']} ({e['reason']}" + (f", {minutes(e['wall_s'])} min" if e["wall_s"] is not None else "")
                     + ")" for e in items)


def attribution_text(rep: dict) -> str:
    n = len(rep["groups"])
    lines = [] if not n else [
        f"attribution: {n} --link group{'' if n == 1 else 's'}, wall {minutes(rep['separate_wall_s'])} min "
        f"separate, {minutes(rep['attributed_wall_s'])} min with each group counted once "
        f"({minutes(rep['overlap_s'])} min overlap removed)"]
    if n and (rep["excluded_wall_s"] or rep["missing_records"]):
        lines.append(f"not attributed: {minutes(rep['excluded_wall_s'])} min of linked runs left out, still counted "
                     f"separately; {len(rep['missing_records'])} linked task(s) with no measured record")
    if rep["groups"]:
        rows = [["link", "runs", "covered", "separate", "union", "overlap", "gap", "excluded", "coverage"]]
        for i, g in enumerate(rep["groups"], 1):
            rows.append([str(i), str(len(g["runs"])), str(len(g["covered"])), minutes(g["separate_s"]),
                         minutes(g["union_s"]), minutes(g["overlap_s"]), minutes(g["gap_s"]),
                         minutes(g["excluded_wall_s"]), g["coverage"]])
        lines += _rows(rows, 7)
        for i, g in enumerate(rep["groups"], 1):
            lines.append(f"link {i}: {', '.join(g['runs'])}")
            if g["excluded"]:
                lines.append(f"link {i} left out: {_left_out(g['excluded'])}")
    ph = rep.get("phases")
    if ph:
        lines += ([""] if lines else []) + [f"phases: {ph['runs']} run{'' if ph['runs'] == 1 else 's'} with logs in {ph['units']} "
                      f"unit{'' if ph['units'] == 1 else 's'}, {minutes(ph['base_s'])} min; a second claimed by two "
                      "labels goes to the one given first"]
        rows = [["phase", "runs", "intervals", "minutes", "shared", "outside", "open", "untimed", "rule"]]
        rows += [[r["label"], str(r["runs_with"]), str(r["intervals"]),
                  minutes(r["seconds"]) if r["runs_with"] else "missing", minutes(r["shared_s"]),
                  minutes(r["outside_s"]), str(r["open"]), str(r["untimed"]), r["rule"]] for r in ph["labels"]]
        rows.append(["unlabelled", "", "", minutes(ph["unlabelled_s"]), "", "", "", "", ""])
        lines += _rows(rows, 7)
        if ph["event_time"]:
            lines.append(f"external pairs timed by payload field {ph['event_time']!r}, not the line ts")
        if ph["excluded"]:
            lines.append(f"phases left out ({minutes(ph['excluded_wall_s'])} min): {_left_out(ph['excluded'])}")
    pre = rep.get("pre_start")
    if pre:
        lines += ([""] if lines else []) + [
            f"before start: {pre['stamped']} of {pre['runs']} run{'' if pre['runs'] == 1 else 's'} with logs "
            f"stamped, {minutes(pre['pre_start_s'])} min before their start lines "
            f"(their wall from start: {minutes(pre['run_wall_s'])} min)"]
        if rep["groups"]:
            lines.append("each run counts its own stretch here; --link does not merge them")
        if pre["rows"]:
            rows = [["run", "before", "intake", "owner wait", "spawn", "wall", "untimed"]]
            rows += [[r["task"], minutes(r["pre_start_s"])]
                     + [minutes(r[p]) if p in r else "-" for p in PRE_START_PARTS]
                     + [minutes(r["run_wall_s"]), str(r["untimed"])] for r in pre["rows"]]
            lines += _rows(rows, 6)
        if pre["unstamped"]:
            lines.append(f"not stamped: {', '.join(pre['unstamped'])}")
        if pre["excluded"]:
            lines.append(f"before start left out: {_left_out(pre['excluded'])}")
    return "\n".join(lines) + "\n"


def cmd_garden(args) -> int:
    """The table is read-only: no lock, no state dir created, nothing written. propose and mark append
    to the ramp log under its lock; verify reads like the table does."""
    if getattr(args, "timing", False):
        return cmd_garden_timing(args)
    timing_attribution_args(args)  # refuses --run-logs, --link, --phase, --event-time and --pre-start without --timing
    if args.garden_cmd == "models":
        return cmd_garden_models(args)
    if args.garden_cmd in ("propose", "mark", "verify"):
        if args.html:
            raise FactoryError(f"--html cannot be combined with garden {args.garden_cmd}")
        if args.model or args.role:
            raise FactoryError(f"--model/--role cannot be combined with garden {args.garden_cmd}")
        if args.garden_cmd == "propose":
            return cmd_garden_propose(args)
        if args.garden_cmd == "mark":
            return cmd_garden_mark(args)
        return cmd_garden_verify(args)
    if args.role and not args.model:
        raise FactoryError("--role requires --model (or use `factory garden models --role ROLE`)")
    if args.html and args.json:
        raise FactoryError("--html and --json cannot be combined")
    policy = read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy") if args.policy else None
    _path, digest, data = record_config(args.config, run=True, who="garden")
    if policy:
        warn(window_warnings(data, policy))
    project = data["project"]
    filter_obj = {"model": args.model, "role": args.role} if args.model else None
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():
        if args.html:
            payload = _garden_html_payload(project, digest, data, [], [], policy, [])
            _write_garden_html(args.html, payload)
            if args.html != "-":
                sys.stdout.write(f"garden: wrote {args.html} (0 runs, 0 findings)\n")
        elif args.json:
            out = {"project": project, "records": {"run": 0, "task": 0, "other": 0},
                   "factory_sha256": digest, "rows": [], "open": [], "unknown_ids": {}}
            if filter_obj:
                out["filter"] = filter_obj
            sys.stdout.write(json.dumps(out) + "\n")
        else:
            sys.stdout.write("no records\n")
        return OK
    events = ramp.events()
    warn(ramp.read_warnings)
    every = effective_records(events)
    all_runs = [r for r in every if "stages" in r and r.get("project") == project]
    runs = _filter_runs_by_model(all_runs, args.model, args.role) if args.model else all_runs
    entries = improvements(events)
    open_ids = sorted(seq for seq, x in entries.items()
                      if x["entry"]["project"] == project and x["state"] in OPEN_STATES)
    task = sum(1 for r in every if "stages" not in r)
    other = len(every) - len(all_runs) - task
    if not runs:
        if args.html:
            payload = _garden_html_payload(project, digest, data, [], [], policy, open_ids)
            _write_garden_html(args.html, payload)
            if args.html != "-":
                sys.stdout.write(f"garden: wrote {args.html} (0 runs, 0 findings)\n")
        elif args.json:
            out = {"project": project, "records": {"run": 0, "task": task, "other": other},
                   "factory_sha256": digest, "rows": [], "open": open_ids, "unknown_ids": {}}
            if filter_obj:
                out["filter"] = filter_obj
            sys.stdout.write(json.dumps(out) + "\n")
        elif args.model:
            scope = f" (role {args.role})" if args.role else ""
            sys.stdout.write(f"no run records for {project} matching model {args.model}{scope}\n")
        else:
            sys.stdout.write(f"no run records for {project} ({task} task, {other} other projects)\n")
        return OK
    deciders = {s: stage_decider(entries, project, s) for s in stage_map(data)}
    rows = garden_rows(runs, data, policy, deciders) + [backout_row(runs, events, policy)]
    unknown = unknown_ids(runs, data)
    code = FINDINGS if any(r["state"] == "finding" for r in rows) else OK
    if args.html:
        payload = _garden_html_payload(project, digest, data, runs, rows, policy, open_ids)
        _write_garden_html(args.html, payload)
        if args.html != "-":
            sys.stdout.write(f"garden: wrote {args.html} ({len(runs)} runs, {len(payload['findings'])} findings)\n")
        return code
    if args.json:
        out = {"project": project, "records": {"run": len(runs), "task": task, "other": other},
               "factory_sha256": digest, "rows": rows, "open": open_ids, "unknown_ids": unknown}
        if filter_obj:
            out["filter"] = filter_obj
        sys.stdout.write(json.dumps(out) + "\n")
        return code
    table = [("key", "kind", "k/n", "value", "threshold", "state")]
    for r in rows:
        value = "-" if r["value"] is None else f"{r['value']:.2f}"
        state = f"{r['state']}; worst {r['worst']}" if r["kind"] == REVIEW_KIND else r["state"]
        table.append((r["key"], r["kind"], f"{r['k']}/{r['n']}", value, _threshold_text(r), state))
    widths = [max(len(line[i]) for line in table) for i in range(5)]
    model_tag = ""
    if args.model:
        model_tag = f"  model: {args.model}" + (f" (role {args.role})" if args.role else "")
    lines = [f"garden: {project}  {len(every)} records ({len(runs)} run, {task} task; {other} other projects)  "
             f"factory.yml {digest[:12]}{model_tag}"]
    for r, line in zip([None, *rows], table):
        lines.append("  ".join([*(c.ljust(w) for c, w in zip(line, widths)), line[5]]))
        if r is not None and "pending" in r:
            lines.append(" " * (widths[0] + 2) + pending_text(r["pending"]))
    if policy:
        lines.append(f"findings: {sum(r['state'] == 'finding' for r in rows)}   "
                     f"not enough data: {sum(r['state'].startswith('not enough data') for r in rows)}   open improvements: {len(open_ids)}")
    else:
        lines.append("no --policy: counts only, no thresholds applied")
    if unknown:
        lines.append("ids in records but not in factory.yml: " + ", ".join(f"{i} ({n})" for i, n in unknown.items()))
    sys.stdout.write("\n".join(lines) + "\n")
    return code


def read_edit(path: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise FactoryError(f"--edit-file {path}: not a regular file")
    size = p.stat().st_size
    if size == 0:
        raise FactoryError(f"--edit-file {path}: empty; propose stores the edit, so it needs one")
    if size > EDIT_MAX:
        raise FactoryError(f"--edit-file {path}: {size} bytes; the limit is {EDIT_MAX}")
    try:
        return p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise FactoryError(f"--edit-file {path}: cannot read it as UTF-8 text: {exc}") from exc


def need_policy(args, what: str) -> dict:
    if not args.policy:
        raise FactoryError(f"garden {what} needs --policy (a garden policy file, before the subcommand)")
    return read_policy(args.policy, GARDEN_POLICY_SCHEMA, "garden policy")


def find_entry(events: list[dict], iid: int, project: str) -> dict:
    entries = improvements(events)
    if iid not in entries:
        raise FactoryError(f"#{iid} is not an improvement entry")
    if entries[iid]["entry"]["project"] != project:
        raise FactoryError(f"#{iid} belongs to project {entries[iid]['entry']['project']}, not {project} (--config)")
    return entries[iid]


def _window_text(stats: dict) -> str:
    seq = f"seq {stats['seq'][0]}..{stats['seq'][1]}" if stats["seq"] else "seq -"
    value = "-" if stats["value"] is None else f"{float(stats['value']):.2f}"
    return f"{seq}  {stats['k']}/{stats['n']}  {value}"


def _window_json(stats: dict) -> dict:
    return {"k": stats["k"], "n": stats["n"], "value": _num(stats["value"]), "seq": stats["seq"]}


def _hypothesis_text(hyp: dict) -> str:
    op = "<=" if hyp["direction"] == "down" else ">="
    return f"{hyp['metric']} {hyp['direction']} to {op} {float(hyp['target']):.2f}, min_runs {hyp['min_runs']}"


def cmd_garden_propose(args) -> int:
    policy = need_policy(args, "propose")
    _path, digest, data = record_config(args.config, run=True, who="garden propose")
    project, stages = data["project"], stage_map(data)
    if args.stage not in stages:
        raise FactoryError(f"--stage {args.stage}: not a stage in factory.yml")
    fkey, fkind = split_metric(args.finding)
    if (fkey, fkind) not in {(spec[0], spec[1]) for spec in garden_specs(data)} | {("run", "backout_rate")}:
        raise FactoryError(f"--finding {args.finding}: not a garden row (KEY:KIND as `factory garden` prints it)")
    _key, name = check_metric(args.metric, data)
    if args.metric in DOWN_ONLY and args.direction != "down":
        raise FactoryError(f"--metric {args.metric}: takes --direction down only")
    if name in MEAN_METRICS:
        if args.target < 0:
            raise FactoryError(f"--target {args.target}: a mean target must be 0 or more")
    elif not 0 <= args.target <= 1:
        raise FactoryError(f"--target {args.target}: a rate target must be between 0 and 1")
    edit = read_edit(args.edit_file)
    hyp = {"metric": args.metric, "direction": args.direction, "target": args.target, "min_runs": args.min_runs}
    floor = policy["verify"]["min_runs_floor"]
    with Ramp(Path(args.state_dir) if args.state_dir else default_state_dir()) as ramp:
        events = ramp.events()
        warn(ramp.read_warnings)
        entries = improvements(events)
        for seq, x in entries.items():
            e = x["entry"]
            if e["project"] == project and e["stage"] == args.stage and x["state"] in OPEN_STATES:
                raise FactoryError(f"#{seq} is still {x['state']} on {project} stage {args.stage}; "
                                   "mark it kept, reverted or withdrawn first (one open entry per stage)", FINDINGS)
        if args.min_runs < floor:
            raise FactoryError(f"--min-runs {args.min_runs} is under verify.min_runs_floor {floor}", FINDINGS)
        nxt = len(events) + 1
        draft = {"project": project, "stage": args.stage, "hypothesis": hyp}
        base = baseline_records(events, entries, draft, data, policy, before=nxt, upto=nxt)
        stats = _stats([p for _, p in base], [r["seq"] for r, _ in base])
        if meets(stats["value"], hyp):
            raise FactoryError(f"the baseline {_window_text(stats)} already meets {_hypothesis_text(hyp)}; "
                               "there is nothing for the edit to show", FINDINGS)
        event = {"kind": "improvement", "project": project, "stage": args.stage, "finding": args.finding,
                 "edit": edit, "hypothesis": hyp, "base_sha256": digest}
        version = plugin_version()
        if version:
            event["factory_version"] = version
        event["by"] = args.by
        if args.note:
            event["note"] = args.note
        event = ramp.append(event)
    iid = event["seq"]
    warnings = []
    if stats["n"] < policy["verify"]["min_baseline_runs"]:
        warnings.append(f"the baseline has {stats['n']} runs, under verify.min_baseline_runs "
                        f"{policy['verify']['min_baseline_runs']}: verify reads inconclusive until it has more")
    if args.json:
        sys.stdout.write(json.dumps({"id": iid, "event": event, "baseline": _window_json(stats), "warnings": warnings}) + "\n")
        return OK
    lines = [f"improvement #{iid}  {project}  stage {args.stage}  proposed by {args.by}",
             f"finding: {args.finding}",
             f"hypothesis: {_hypothesis_text(hyp)}",
             f"baseline: {_window_text(stats)}",
             *(f"warning: {w}" for w in warnings),
             "edit:"]
    sys.stdout.write("\n".join(lines) + "\n" + edit + ("" if edit.endswith("\n") else "\n")
                     + "nothing was changed. To apply: make the edit above in factory.yml, then run\n"
                     + f"  factory garden mark {iid} applied --by NAME\n")
    return OK


def cmd_garden_mark(args) -> int:
    policy = need_policy(args, f"mark {args.state}") if args.state in ("kept", "reverted") else None
    _path, digest, data = record_config(args.config, run=True, who="garden mark")
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    if not ramp.log_path.exists():  # no entry to mark; refuse before the lock creates the state dir
        raise FactoryError(f"#{args.id} is not an improvement entry (no ramp log in {ramp.dir})")
    with ramp:
        events = ramp.events()
        warn(ramp.read_warnings)
        x = find_entry(events, args.id, data["project"])
        if args.state not in MOVES.get(x["state"], ()):
            raise FactoryError(f"#{args.id} is {x['state']}; it cannot move to {args.state}", FINDINGS)
        event = {"kind": "improvement-mark", "target": args.id, "state": args.state}
        if args.state == "applied":
            if digest == x["entry"]["base_sha256"]:
                raise FactoryError(f"factory.yml still has the hash #{args.id} was proposed on (base_sha256 "
                                   f"{digest[:12]}); make the edit first", FINDINGS)
            event["applied_sha256"] = digest
        elif policy:
            result = evaluate(events, args.id, data, policy)
            event["verdict"] = {"verdict": result["verdict"],
                                "baseline": {"k": result["baseline"]["k"], "n": result["baseline"]["n"]},
                                "after": {"k": result["after"]["k"], "n": result["after"]["n"]}}
        event["by"] = args.by
        if args.note:
            event["note"] = args.note
        event = ramp.append(event)
    if args.json:
        sys.stdout.write(json.dumps(event) + "\n")
        return OK
    line = f"#{args.id} {args.state} by {args.by} (seq {event['seq']})"
    if "verdict" in event:
        line += f"; verify read {event['verdict']['verdict']}"
    if args.state == "applied":
        line += f"\n  factory garden verify {args.id} once {x['entry']['hypothesis']['min_runs']} runs are recorded"
    sys.stdout.write(line + "\n")
    return OK


def cmd_garden_verify(args) -> int:
    """Read-only, like `garden`: no lock, nothing written."""
    policy = need_policy(args, "verify")
    _path, _digest, data = record_config(args.config, run=True, who="garden verify")
    ramp = Ramp(Path(args.state_dir) if args.state_dir else default_state_dir())
    events = ramp.events()
    warn(ramp.read_warnings)
    x = find_entry(events, args.id, data["project"])
    r = evaluate(events, args.id, data, policy)
    code = OK if r["verdict"] in ("confirmed", "inconclusive") else FINDINGS
    if args.json:
        sys.stdout.write(json.dumps({
            "id": r["id"], "state": r["state"], "hypothesis": r["hypothesis"],
            "baseline": _window_json(r["baseline"]), "after": _window_json(r["after"]), "left_out": r["left_out"],
            "guards": [{"metric": g["metric"], "baseline": _window_json(g["baseline"]), "after": _window_json(g["after"]),
                        "worse_by": _num(g["worse_by"]), "margin": float(g["margin"]), "state": g["state"]}
                       for g in r["guards"]],
            "confounders": r["confounders"], "verdict": r["verdict"], "reason": r["reason"],
            "proposal": r["proposal"]}) + "\n")
        return code
    e = x["entry"]
    state = r["state"]
    if r["applied"]:
        state = f"applied at seq {r['applied']}" if state == "applied" else f"{state}, applied at seq {r['applied']}"
    lines = [f"improvement #{args.id}  {e['project']}  stage {e['stage']}  {state}  by {e['by']}",
             f"hypothesis: {_hypothesis_text(r['hypothesis'])}",
             f"baseline: {_window_text(r['baseline'])}",
             f"after:    {_window_text(r['after'])}"
             + (f"  ({r['left_out']} records after seq {r['applied']} ran the old factory.yml: left out)" if r["left_out"] else "")]
    if r["guards"]:
        lines.append("other metrics:")
        width = max(len(g["metric"]) for g in r["guards"])
        for g in r["guards"]:
            gb, ga = g["baseline"], g["after"]
            b = f"{gb['k']}/{gb['n']}  " + ("-" if gb["value"] is None else f"{float(gb['value']):.2f}")
            a = f"{ga['k']}/{ga['n']}  " + ("-" if ga["value"] is None else f"{float(ga['value']):.2f}")
            verdict = (f"worse by {float(g['worse_by']):.2f} (margin {float(g['margin']):.2f})" if g["state"] == "worse"
                       else g["state"])
            lines.append(f"  {g['metric'].ljust(width)}  {b}  ->  {a}  {verdict}")
    lines.append("confounders:" + ("" if r["confounders"] else " none"))
    lines += [f"  {c}" for c in r["confounders"]]
    lines.append(f"verdict: {r['verdict']} ({r['reason']})")
    if r["proposal"]:
        lines.append(f"proposal: {r['proposal']}")
    elif r["verdict"] != "inconclusive":
        lines.append(f"entry is {r['state']}; no proposal")
    lines.append("nothing was changed.")
    sys.stdout.write("\n".join(lines) + "\n")
    return code


