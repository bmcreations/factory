"""trace subcommand: build a multi-lane timeline trace from a run log (and optional telemetry/links)."""
from __future__ import annotations

import calendar
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from .common import FactoryError, OK, USAGE, resolve_config
from .next_cmd import (
    PRE_START_TIME,
    PRE_START_TOPICS,
    check_pin,
    next_config,
    next_load,
    open_run_log,
    parse_run_log,
    pre_start,
    replay_run,
    run_timing,
    ts_problem,
)
from .scorecard import parse_time

TRACE_VERSION = 1

# Standardized optional `external` topics recognized on run-log.v2 without changing the schema.
TOPIC_WORKER_BOUND = "worker.bound"
TOPIC_WORKER_HANDOFF = "worker.handoff"
TOPIC_ENV_SETUP = "env.setup"
TOPIC_AUTOMATION = "automation.event"

LIFECYCLE_TOPICS = frozenset({
    *PRE_START_TOPICS.values(),
    TOPIC_WORKER_BOUND,
    TOPIC_WORKER_HANDOFF,
    TOPIC_ENV_SETUP,
})

GAP_MIN_SECONDS = 180  # compress idle gaps >= 3 minutes in compressed-time view


def _ts_epoch(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    dt = parse_time(raw)
    if dt is None:
        return None
    return calendar.timegm(dt.utctimetuple())


def _fmt_iso(epoch_s: int) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_dur(seconds: int | float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m}m {rem:02d}s" if rem else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if m else f"{h}h"


def _read_json(path_str: str, label: str) -> dict:
    p = Path(path_str)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise FactoryError(f"{label} {path_str}: cannot read file: {exc}") from exc
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        raise FactoryError(f"{label} {path_str}: invalid JSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise FactoryError(f"{label} {path_str}: expected a JSON object")
    return obj


def _try_discover_config(run_path: Path, first: dict) -> tuple[Path, dict] | None:
    """If a sibling factory.yml matches first['factory_sha256'], load it automatically."""
    candidate = run_path.resolve().parent / "factory.yml"
    if not candidate.is_file():
        return None
    try:
        cfg_path, digest = next_config(str(candidate))
        if digest != first.get("factory_sha256"):
            return None
        return cfg_path, next_load(cfg_path)
    except FactoryError:
        return None


def _normalize_links(links_doc: dict | None) -> dict[str, dict]:
    """Accept either {'workers': [{worker, ...}]} or {'<id>': {...}}."""
    out: dict[str, dict] = {}
    if not links_doc:
        return out
    workers = links_doc.get("workers")
    if isinstance(workers, list):
        for item in workers:
            if not isinstance(item, dict):
                continue
            key = item.get("worker") or item.get("unit") or item.get("id")
            if isinstance(key, str) and key:
                out[key] = dict(item)
        return out
    for key, val in links_doc.items():
        if isinstance(key, str) and isinstance(val, dict):
            out[key] = dict(val)
    return out


def _normalize_telemetry(tele_doc: dict | None) -> dict[str, dict]:
    """Extract per-worker / per-label tool stats from `factory_tool_telemetry.py closeout --json` or core telemetry."""
    if not tele_doc:
        return {}
    root = tele_doc.get("tool_telemetry") if isinstance(tele_doc.get("tool_telemetry"), dict) else tele_doc
    digest = root.get("digest") if isinstance(root.get("digest"), dict) else root
    out: dict[str, dict] = {}
    by_label = digest.get("by_label") or digest.get("labels")
    if isinstance(by_label, dict):
        for k, v in by_label.items():
            if isinstance(v, dict):
                out[str(k)] = dict(v)
    by_worker = digest.get("by_worker") or digest.get("workers")
    if isinstance(by_worker, dict):
        for k, v in by_worker.items():
            if isinstance(v, dict):
                out[str(k)] = dict(v)
    if not out and isinstance(digest.get("actions"), (int, float)):
        out["__run__"] = {
            "actions": digest.get("actions", 0),
            "errors": digest.get("errors", 0),
            "duration_ms": digest.get("duration_ms", 0),
            "dropped": digest.get("dropped", 0),
        }
    return out


def _detect_gaps(spans: list[dict], start_s: int, end_s: int) -> list[dict]:
    """Find idle intervals >= GAP_MIN_SECONDS where no orchestrator/worker span is active."""
    busy: list[tuple[int, int]] = []
    for sp in spans:
        if sp["lane"] in ("owner", "automations"):
            continue
        if sp["kind"] in ("gate_wait", "owner_wait", "queue"):
            continue
        a, b = sp["start_s"], sp["end_s"]
        if b > a:
            busy.append((a, b))
    busy.sort()
    merged: list[tuple[int, int]] = []
    for a, b in busy:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    gaps: list[dict] = []
    cursor = start_s
    for a, b in merged:
        if a - cursor >= GAP_MIN_SECONDS:
            gaps.append({"start_s": cursor, "end_s": a, "duration_s": a - cursor})
        cursor = max(cursor, b)
    if end_s - cursor >= GAP_MIN_SECONDS:
        gaps.append({"start_s": cursor, "end_s": end_s, "duration_s": end_s - cursor})
    return gaps


def _event_summary(ev: dict) -> str:
    kind = ev.get("event")
    if kind == "start":
        plats = ", ".join(ev.get("platforms") or []) or "default"
        return f"Run started · ask={ev.get('ask')} · platforms={plats}"
    if kind == "stage":
        unit = f" ({ev['unit']})" if ev.get("unit") else ""
        extra = ""
        if ev.get("verdict"):
            extra += f" · verdict={ev['verdict']}"
        if ev.get("reason"):
            extra += f" · {ev['reason']}"
        return f"Stage {ev.get('stage')}{unit} {ev.get('result')}{extra}"
    if kind == "gate":
        unit = f" ({ev['unit']})" if ev.get("unit") else ""
        return f"Gate {ev.get('gate')}{unit} {ev.get('outcome')}"
    if kind == "rescope":
        unit = f" ({ev['unit']})" if ev.get("unit") else ""
        return f"Rescope {ev.get('stage')}{unit}"
    if kind == "fact":
        pairs = ", ".join(f"{k}={str(v).lower()}" for k, v in (ev.get("facts") or {}).items())
        return f"Facts updated · {pairs}"
    if kind == "units":
        if ev.get("units"):
            ids = ", ".join(u["id"] for u in ev["units"][:6])
            more = f" +{len(ev['units']) - 6}" if len(ev["units"]) > 6 else ""
            return f"Declared {len(ev['units'])} unit(s): {ids}{more}"
        exp = ev.get("expand") or {}
        return f"Expanded unit {exp.get('unit')} (+{len(exp.get('add') or [])} globs): {exp.get('reason', '')}"
    if kind == "external":
        topic = ev.get("topic", "external")
        key = f" [{ev['key']}]" if ev.get("key") else ""
        status = ev.get("status", "info")
        payload = ev.get("payload") or {}
        label = payload.get("label") or payload.get("phase") or ""
        suffix = f" · {label}" if label else ""
        return f"{topic}{key} ({status}){suffix}"
    return str(kind)


def build_trace_payload(
    run_path: Path,
    config_path: str | None = None,
    telemetry_doc: dict | None = None,
    links_doc: dict | None = None,
) -> dict:
    """Build the full structured trace dictionary for one run log."""
    with open_run_log(run_path, write=False) as fh:
        raw = fh.read()
    events = parse_run_log(run_path, raw)
    first = events[0]
    bad_ts = ts_problem(run_path, events)
    if bad_ts:
        raise FactoryError(bad_ts)

    data: dict | None = None
    trace: list[dict] | None = None
    run_state = None
    timing_fields: dict | None = None

    if config_path is not None:
        cfg_p, digest = next_config(config_path)
        check_pin(cfg_p, digest, first)
        data = next_load(cfg_p)
    else:
        found = _try_discover_config(run_path, first)
        if found is not None:
            _, data = found

    if data is not None:
        trace = []
        run_state = replay_run(run_path, events, data, trace)
        timing_fields = run_timing(events, trace, run_state)

    links_map = _normalize_links(links_doc)
    tele_map = _normalize_telemetry(telemetry_doc)

    first_ts = _ts_epoch(first["ts"])
    last_ts = _ts_epoch(events[-1]["ts"])
    assert first_ts is not None and last_ts is not None

    # Pre-start stamps (request.received, orchestrator.dispatched, run.blocked/unblocked)
    pre = pre_start(events)
    min_ts = first_ts
    pre_stamps: dict[str, int] = {}
    blocked_open: dict[str, int] = {}
    blocked_spans: list[tuple[str, int, int]] = []
    for ev in events:
        if ev.get("event") != "external":
            continue
        topic = ev.get("topic")
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        at_s = _ts_epoch(payload.get(PRE_START_TIME)) if PRE_START_TIME in payload else _ts_epoch(ev["ts"])
        if at_s is None:
            continue
        if topic in PRE_START_TOPICS.values():
            min_ts = min(min_ts, at_s)
        if topic == PRE_START_TOPICS["received"]:
            pre_stamps["received"] = min(pre_stamps.get("received", at_s), at_s)
        elif topic == PRE_START_TOPICS["dispatched"]:
            pre_stamps["dispatched"] = min(pre_stamps.get("dispatched", at_s), at_s)
        elif topic == PRE_START_TOPICS["blocked"]:
            key = ev.get("key") or f"block-{ev['seq']}"
            blocked_open.setdefault(key, at_s)
        elif topic == PRE_START_TOPICS["unblocked"]:
            key = ev.get("key") or ""
            if key in blocked_open:
                a = blocked_open.pop(key)
                blocked_spans.append((key, a, max(a, at_s)))
    for key, a in blocked_open.items():
        blocked_spans.append((key, a, max(a, last_ts)))

    # Collect units metadata and worker bindings
    units_meta: dict[str, dict] = {}
    bound_meta: dict[str, dict] = {}
    setup_by_worker: dict[str, list[dict]] = {}
    for ev in events:
        if ev.get("event") == "units":
            if ev.get("units"):
                for u in ev["units"]:
                    units_meta[u["id"]] = {
                        "id": u["id"],
                        "stage": u["stage"],
                        "needs": list(u.get("needs") or []),
                        "scope": list(u.get("scope") or []),
                    }
            elif ev.get("expand"):
                exp = ev["expand"]
                uid = exp["unit"]
                if uid in units_meta:
                    for g in exp.get("add") or []:
                        if g not in units_meta[uid]["scope"]:
                            units_meta[uid]["scope"].append(g)
        elif ev.get("event") == "external":
            topic = ev.get("topic")
            key = ev.get("key") or ""
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if topic == TOPIC_WORKER_BOUND and key:
                bound_meta[key] = {**bound_meta.get(key, {}), **payload}
            elif topic == TOPIC_ENV_SETUP and key:
                dur_ms = payload.get("duration_ms")
                dur_s = round(dur_ms / 1000.0, 2) if isinstance(dur_ms, (int, float)) else 0
                setup_by_worker.setdefault(key, []).append({
                    "phase": str(payload.get("phase") or "setup"),
                    "label": str(payload.get("label") or payload.get("phase") or "setup"),
                    "duration_s": dur_s,
                    "ts_s": _ts_epoch(ev["ts"]) or first_ts,
                })

    # Build lanes registry
    lanes: list[dict] = [
        {"id": "owner", "label": "Owner", "kind": "human", "sub": "approvals & asks"},
        {"id": "automations", "label": "Automations", "kind": "automation", "sub": "CI · PR · hooks"},
        {"id": "orchestrator", "label": "Orchestrator", "kind": "orchestrator", "sub": first.get("ask", "run")},
    ]
    lane_ids = {l["id"] for l in lanes}

    def ensure_worker_lane(wid: str, stage: str | None = None) -> None:
        if wid in lane_ids:
            return
        lane_ids.add(wid)
        u = units_meta.get(wid, {})
        b = bound_meta.get(wid, {})
        lk = links_map.get(wid, {})
        st = stage or u.get("stage") or b.get("stage") or lk.get("stage") or ""
        model = lk.get("model") or b.get("model") or ""
        effort = lk.get("effort") or b.get("effort") or ""
        provider = lk.get("provider") or b.get("provider") or ""
        role = lk.get("role") or b.get("role") or st
        parent = lk.get("parent") or b.get("parent") or "orchestrator"
        thread_url = lk.get("thread_url") or b.get("thread_url") or ""
        tool_stats = tele_map.get(wid) or (tele_map.get(st) if st else None) or {}
        sub_parts = [p for p in (st, model, effort) if p]
        lanes.append({
            "id": wid,
            "label": wid,
            "kind": "worker",
            "stage": st,
            "parent": parent,
            "role": role,
            "provider": provider,
            "model": model,
            "effort": effort,
            "thread_url": thread_url,
            "scope": list(u.get("scope") or []),
            "needs": list(u.get("needs") or []),
            "setup_phases": setup_by_worker.get(wid, []),
            "tool_stats": tool_stats,
            "sub": " · ".join(sub_parts) if sub_parts else "worker",
        })

    # Pre-register declared units and bound workers in declaration order
    for uid, u in units_meta.items():
        ensure_worker_lane(uid, u.get("stage"))
    for wid, b in bound_meta.items():
        ensure_worker_lane(wid, b.get("stage"))

    spans: list[dict] = []
    markers: list[dict] = []
    edges: list[dict] = []
    feed: list[dict] = []
    span_seq = 0

    def next_span_id() -> str:
        nonlocal span_seq
        span_seq += 1
        return f"sp-{span_seq}"

    # Pre-start spans on owner / orchestrator lanes
    if "received" in pre_stamps:
        recv_s = pre_stamps["received"]
        disp_s = pre_stamps.get("dispatched")
        if disp_s is not None and disp_s >= recv_s:
            spans.append({
                "id": next_span_id(),
                "lane": "owner",
                "kind": "intake",
                "label": "Intake",
                "stage": "intake",
                "unit": "",
                "start_s": recv_s,
                "end_s": disp_s,
                "duration_s": max(0, disp_s - recv_s),
                "status": "passed",
                "attempt": 1,
                "verdict": "",
                "reason": "",
                "setup_phases": [],
                "seq_start": 1,
                "seq_end": 1,
            })
            if first_ts >= disp_s:
                spans.append({
                    "id": next_span_id(),
                    "lane": "orchestrator",
                    "kind": "spawn",
                    "label": "Orchestrator startup",
                    "stage": "start",
                    "unit": "",
                    "start_s": disp_s,
                    "end_s": first_ts,
                    "duration_s": max(0, first_ts - disp_s),
                    "status": "passed",
                    "attempt": 1,
                    "verdict": "",
                    "reason": "",
                    "setup_phases": [],
                    "seq_start": 1,
                    "seq_end": 1,
                })
                edges.append({
                    "from_lane": "owner",
                    "to_lane": "orchestrator",
                    "ts_s": disp_s,
                    "kind": "spawn",
                    "label": "dispatched",
                })

    for key, a, b in blocked_spans:
        spans.append({
            "id": next_span_id(),
            "lane": "owner",
            "kind": "owner_wait",
            "label": f"Owner wait ({key})",
            "stage": "blocked",
            "unit": "",
            "start_s": a,
            "end_s": b,
            "duration_s": max(0, b - a),
            "status": "wait",
            "attempt": 1,
            "verdict": "",
            "reason": "",
            "setup_phases": [],
            "seq_start": 1,
            "seq_end": 1,
        })

    # Walk run.jsonl events to build spans, markers, edges, and feed
    open_spans: dict[tuple[str, str], dict] = {}  # (stage, unit_or_stage) -> open span dict
    attempts: dict[tuple[str, str], int] = {}
    open_gates: dict[str, dict] = {}  # gate_id -> {start_s, seq, stage, approver}

    # Track when a gate implicitly opened from replay trace (when config was loaded)
    if trace:
        for i, entry in enumerate(trace):
            step = entry["next"]
            ev_ts = _ts_epoch(events[i]["ts"]) or first_ts
            if step.get("action") == "wait" and step.get("gate"):
                g = step["gate"]
                open_gates.setdefault(g, {
                    "start_s": ev_ts,
                    "seq": events[i]["seq"],
                    "stage": step.get("stage") or "",
                    "approver": step.get("approver") or "human",
                })
            elif step.get("action") == "units":
                for g in step.get("gates") or []:
                    approver = "human"
                    st_name = ""
                    if run_state and g in run_state.gates:
                        approver = run_state.gates[g].get("approver") or "human"
                        st_name = run_state.gates[g].get("stage") or ""
                    open_gates.setdefault(g, {
                        "start_s": ev_ts,
                        "seq": events[i]["seq"],
                        "stage": st_name,
                        "approver": approver,
                    })

    gate_wait_started: dict[str, dict] = {}

    for idx, ev in enumerate(events):
        ev_ts = _ts_epoch(ev["ts"]) or first_ts
        kind = ev.get("event")
        seq = ev.get("seq", idx + 1)
        lane_for_feed = "orchestrator"

        if kind == "start":
            markers.append({
                "id": f"mk-{seq}",
                "lane": "orchestrator",
                "ts_s": ev_ts,
                "kind": "start",
                "label": f"start · {ev.get('ask')}",
                "status": "ok",
                "seq": seq,
            })

        elif kind == "units":
            if ev.get("units"):
                markers.append({
                    "id": f"mk-{seq}",
                    "lane": "orchestrator",
                    "ts_s": ev_ts,
                    "kind": "units",
                    "label": f"{len(ev['units'])} units declared",
                    "status": "info",
                    "seq": seq,
                })
            elif ev.get("expand"):
                uid = ev["expand"]["unit"]
                ensure_worker_lane(uid)
                lane_for_feed = uid
                markers.append({
                    "id": f"mk-{seq}",
                    "lane": uid,
                    "ts_s": ev_ts,
                    "kind": "expand",
                    "label": f"scope +{len(ev['expand'].get('add') or [])}",
                    "status": "info",
                    "seq": seq,
                })

        elif kind == "stage":
            st = ev["stage"]
            uid = ev.get("unit") or ""
            res = ev["result"]
            if uid:
                ensure_worker_lane(uid, st)
                lane = uid
            else:
                lane = "orchestrator"
            lane_for_feed = lane
            key = (st, uid or st)

            if res == "started":
                attempts[key] = attempts.get(key, 0) + 1
                att = attempts[key]
                lk = links_map.get(uid or st, {})
                b = bound_meta.get(uid or st, {})
                sp = {
                    "id": next_span_id(),
                    "lane": lane,
                    "kind": "stage",
                    "label": f"{st}" if not uid else f"{uid} ({st})",
                    "stage": st,
                    "unit": uid,
                    "start_s": ev_ts,
                    "end_s": ev_ts,
                    "duration_s": 0,
                    "status": "running",
                    "attempt": att,
                    "verdict": "",
                    "reason": "",
                    "model": lk.get("model") or b.get("model") or "",
                    "effort": lk.get("effort") or b.get("effort") or "",
                    "thread_url": lk.get("thread_url") or b.get("thread_url") or "",
                    "setup_phases": setup_by_worker.get(uid, []) if uid and att == 1 else [],
                    "seq_start": seq,
                    "seq_end": seq,
                }
                open_spans[key] = sp
                spans.append(sp)
                if lane != "orchestrator":
                    parent_lane = lk.get("parent") or b.get("parent") or "orchestrator"
                    if parent_lane not in lane_ids:
                        parent_lane = "orchestrator"
                    edges.append({
                        "from_lane": parent_lane,
                        "to_lane": lane,
                        "ts_s": ev_ts,
                        "kind": "spawn",
                        "label": f"start {st}",
                    })
            else:
                sp = open_spans.pop(key, None)
                if sp is not None:
                    sp["end_s"] = max(sp["start_s"], ev_ts)
                    sp["duration_s"] = sp["end_s"] - sp["start_s"]
                    sp["status"] = res
                    sp["verdict"] = ev.get("verdict") or ""
                    sp["reason"] = ev.get("reason") or ""
                    sp["seq_end"] = seq
                else:
                    spans.append({
                        "id": next_span_id(),
                        "lane": lane,
                        "kind": "stage",
                        "label": f"{st}" if not uid else f"{uid} ({st})",
                        "stage": st,
                        "unit": uid,
                        "start_s": ev_ts,
                        "end_s": ev_ts,
                        "duration_s": 0,
                        "status": res,
                        "attempt": attempts.get(key, 1),
                        "verdict": ev.get("verdict") or "",
                        "reason": ev.get("reason") or "",
                        "model": "",
                        "effort": "",
                        "thread_url": "",
                        "setup_phases": [],
                        "seq_start": seq,
                        "seq_end": seq,
                    })
                if lane != "orchestrator":
                    lk = links_map.get(uid, {})
                    b = bound_meta.get(uid, {})
                    parent_lane = lk.get("parent") or b.get("parent") or "orchestrator"
                    if parent_lane not in lane_ids:
                        parent_lane = "orchestrator"
                    edges.append({
                        "from_lane": lane,
                        "to_lane": parent_lane,
                        "ts_s": ev_ts,
                        "kind": "return",
                        "label": res,
                    })

        elif kind == "gate":
            gate_id = ev["gate"]
            outcome = ev["outcome"]
            lane_for_feed = "owner"
            if outcome == "raised":
                gate_wait_started[gate_id] = {"start_s": ev_ts, "seq": seq}
            else:
                started = gate_wait_started.pop(gate_id, None) or open_gates.pop(gate_id, None)
                start_s = started["start_s"] if started else ev_ts
                start_seq = started["seq"] if started else seq
                spans.append({
                    "id": next_span_id(),
                    "lane": "owner",
                    "kind": "gate_wait",
                    "label": f"{gate_id} ({outcome})",
                    "stage": (started or {}).get("stage", ""),
                    "unit": ev.get("unit") or "",
                    "start_s": min(start_s, ev_ts),
                    "end_s": ev_ts,
                    "duration_s": max(0, ev_ts - start_s),
                    "status": "passed" if outcome in ("approved", "overridden") else "failed",
                    "attempt": 1,
                    "verdict": outcome,
                    "reason": "",
                    "setup_phases": [],
                    "seq_start": start_seq,
                    "seq_end": seq,
                })
                edges.append({
                    "from_lane": "owner",
                    "to_lane": "orchestrator",
                    "ts_s": ev_ts,
                    "kind": "gate",
                    "label": f"{gate_id}: {outcome}",
                })
            markers.append({
                "id": f"mk-{seq}",
                "lane": "owner",
                "ts_s": ev_ts,
                "kind": "gate",
                "label": f"{gate_id} · {outcome}",
                "status": "passed" if outcome in ("approved", "overridden") else ("failed" if outcome == "rejected" else "info"),
                "seq": seq,
            })

        elif kind == "rescope":
            uid = ev.get("unit") or ""
            lane = uid if uid and uid in lane_ids else "orchestrator"
            lane_for_feed = lane
            markers.append({
                "id": f"mk-{seq}",
                "lane": lane,
                "ts_s": ev_ts,
                "kind": "rescope",
                "label": f"rescope {ev['stage']}" + (f" ({uid})" if uid else ""),
                "status": "warn",
                "seq": seq,
            })

        elif kind == "external":
            topic = ev.get("topic") or "external"
            key = ev.get("key") or ""
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            if topic == TOPIC_WORKER_BOUND and key:
                ensure_worker_lane(key, payload.get("stage"))
                lane_for_feed = key
            elif topic == TOPIC_WORKER_HANDOFF and key:
                ensure_worker_lane(key)
                lane_for_feed = key
                parent_lane = payload.get("parent") or "orchestrator"
                if parent_lane not in lane_ids:
                    parent_lane = "orchestrator"
                edges.append({
                    "from_lane": key,
                    "to_lane": parent_lane,
                    "ts_s": ev_ts,
                    "kind": "return",
                    "label": str(payload.get("outcome") or "handoff"),
                })
            elif topic == TOPIC_ENV_SETUP and key:
                ensure_worker_lane(key)
                lane_for_feed = key
            elif topic not in LIFECYCLE_TOPICS:
                lane_for_feed = "automations"
                markers.append({
                    "id": f"mk-{seq}",
                    "lane": "automations",
                    "ts_s": ev_ts,
                    "kind": str(payload.get("kind") or "automation"),
                    "label": str(payload.get("label") or (f"{topic}:{key}" if key else topic)),
                    "status": ev.get("status") or "info",
                    "url": str(payload.get("url") or ""),
                    "seq": seq,
                })

        feed.append({
            "seq": seq,
            "ts": ev["ts"],
            "ts_s": ev_ts,
            "event": kind,
            "lane": lane_for_feed,
            "summary": _event_summary(ev),
            "raw": {k: v for k, v in ev.items() if k not in ("seq", "ts", "event")},
        })

    # Close any still-running spans at last_ts (or now if run is open)
    next_step = trace[-1]["next"] if trace else None
    is_open = bool(next_step and next_step.get("action") not in ("stop", "done")) if next_step else bool(open_spans)
    end_ts = max(last_ts, first_ts)
    for sp in open_spans.values():
        sp["end_s"] = max(sp["start_s"], end_ts)
        sp["duration_s"] = sp["end_s"] - sp["start_s"]

    # Any open gates still waiting at end of log
    for gate_id, ginfo in gate_wait_started.items():
        spans.append({
            "id": next_span_id(),
            "lane": "owner",
            "kind": "gate_wait",
            "label": f"{gate_id} (waiting)",
            "stage": ginfo.get("stage", ""),
            "unit": "",
            "start_s": ginfo["start_s"],
            "end_s": max(ginfo["start_s"], end_ts),
            "duration_s": max(0, end_ts - ginfo["start_s"]),
            "status": "wait",
            "attempt": 1,
            "verdict": "waiting",
            "reason": "",
            "setup_phases": [],
            "seq_start": ginfo["seq"],
            "seq_end": events[-1].get("seq", len(events)),
        })

    # Attach orchestrator/run-level tool stats if present
    if "__run__" in tele_map:
        for ln in lanes:
            if ln["id"] == "orchestrator":
                ln["tool_stats"] = tele_map["__run__"]

    # Compute KPI totals
    active_intervals = [
        (sp["start_s"], sp["end_s"])
        for sp in spans
        if sp["lane"] not in ("owner", "automations") and sp["kind"] == "stage" and sp["end_s"] > sp["start_s"]
    ]
    active_intervals.sort()
    active_s = 0
    reach = min_ts
    for a, b in active_intervals:
        lo = max(a, reach)
        if b > lo:
            active_s += b - lo
            reach = b

    owner_wait_s = sum(
        sp["duration_s"] for sp in spans if sp["lane"] == "owner" and sp["kind"] in ("gate_wait", "owner_wait")
    )
    gaps = _detect_gaps(spans, min_ts, end_ts)

    run_id = run_path.parent.name if run_path.name == "run.jsonl" and run_path.parent.name else run_path.stem
    status = "open" if is_open else (
        "failed" if (next_step and next_step.get("action") == "stop") else "completed"
    )

    return {
        "trace_version": TRACE_VERSION,
        "run": {
            "id": run_id,
            "project": first.get("project", ""),
            "ask": first.get("ask", ""),
            "platforms": list(first.get("platforms") or []),
            "facts": dict(first.get("facts") or {}),
            "factory_sha": str(first.get("factory_sha256") or "")[:12],
            "started_at": _fmt_iso(min_ts),
            "ended_at": _fmt_iso(end_ts),
            "start_s": min_ts,
            "end_s": end_ts,
            "wall_s": max(0, end_ts - min_ts),
            "run_wall_s": max(0, last_ts - first_ts),
            "active_s": active_s,
            "owner_wait_s": owner_wait_s,
            "open": is_open,
            "status": status,
            "next": next_step,
            "pre_start": pre,
            "timing": timing_fields,
        },
        "lanes": lanes,
        "spans": spans,
        "markers": markers,
        "edges": edges,
        "gaps": gaps,
        "events": feed,
    }


def format_trace_text(payload: dict) -> str:
    run = payload["run"]
    lines = [
        f"trace: {run['project']} / {run['id']} ({run['status']})",
        f"ask: {run['ask']} · platforms: {', '.join(run['platforms']) or '-'} · "
        f"wall: {_fmt_dur(run['wall_s'])} · active: {_fmt_dur(run['active_s'])} · "
        f"owner wait: {_fmt_dur(run['owner_wait_s'])}",
    ]
    if run.get("pre_start"):
        ps = run["pre_start"]
        parts = [f"{k}={_fmt_dur(ps[k])}" for k in ("intake_s", "owner_wait_s", "spawn_s") if k in ps]
        lines.append(f"pre-start: {_fmt_dur(ps['pre_start_s'])}" + (f" ({', '.join(parts)})" if parts else ""))
    lines.append(f"lanes ({len(payload['lanes'])}):")
    spans_by_lane: dict[str, list[dict]] = {}
    for sp in payload["spans"]:
        spans_by_lane.setdefault(sp["lane"], []).append(sp)
    for ln in payload["lanes"]:
        lsp = spans_by_lane.get(ln["id"], [])
        total = sum(s["duration_s"] for s in lsp)
        sub = f" [{ln['sub']}]" if ln.get("sub") else ""
        lines.append(f"  - {ln['label']}{sub}: {len(lsp)} span(s), {_fmt_dur(total)}")
    if run.get("next"):
        nxt = run["next"]
        summary = " ".join(str(nxt[k]) for k in ("action", "stage", "state", "gate") if k in nxt)
        lines.append(f"next: {summary}")
    return "\n".join(lines) + "\n"


def cmd_trace(args) -> int:
    run_path = Path(args.run)
    tele_doc = _read_json(args.telemetry, "--telemetry") if args.telemetry else None
    links_doc = _read_json(args.links, "--links") if args.links else None
    payload = build_trace_payload(
        run_path=run_path,
        config_path=args.config,
        telemetry_doc=tele_doc,
        links_doc=links_doc,
    )
    if args.html:
        from .trace_html import write_trace_html
        write_trace_html(args.html, payload)
        if args.html != "-" and not args.json:
            sys.stdout.write(f"trace: wrote {args.html}\n")
    if args.json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    elif not args.html:
        sys.stdout.write(format_trace_text(payload))
    return OK
