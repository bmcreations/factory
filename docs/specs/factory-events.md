# Spec: `factory-events` (MCP Events server & external producers)

## GOAL

Agents waiting on a factory run stop polling. A thin, optional MCP server watches a run's single
append-only JSONL log (`<run>.jsonl`) using OS file notifications (`kqueue` on macOS/BSD, `inotify`
on Linux) and pushes cursor-indexed events the moment a run's `factory next` action transitions, a
human gate waits or resolves, or external async work (CI checks, PR reviews, parallel slices)
records an `external` event. Built-in producers (`exec` and `webhook-listen`) feed command/slice
completions and signed webhooks into the same log so waiting agents wake at zero polling tokens.

## DONE MEANS

- `schema/run-log.v1.schema.json` accepts the `external` event kind (`topic`, optional `key`
  constrained to `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`, `status`, `payload`), and `bin/factory
  next record --external TOPIC [--key KEY] [--status S] [--data JSON]` validates (with a 64 KiB
  payload cap) and appends it under `flock` + `fsync` while the run is open.
- `bin/factory next --run FILE --config PATH --json --since SEQ` replays the log in one `O(N)`
  pass and prints `{"tip": N, "entries": [{"seq": ..., "event": ..., "next": ...}, ...]}` for
  every `seq > SEQ` (always exit 0 on valid replay).
- `schema/events.v1.schema.json` validates as Draft 2020-12 and defines the canonical SEP-3415
  event occurrence envelope.
- `mcp/events.py` (standard library only, Python 3.10+) runs as a stdio MCP JSON-RPC 2.0 server
  advertising the `io.modelcontextprotocol/events` extension (SEP-3415), push channel frames
  (`--channel`), and MCP resource subscriptions (`factory://run/next`).
- `.mcp.json` at the plugin root registers `factory-events` (working both when installed as a
  plugin and when opened directly in a repo checkout). Until a run is watched, the server starts
  completely lazy: 0 watchers, 0 background threads, 0 `bin/factory`/YAML imports.
- `events/list` returns all six event definitions (`factory.run.event`, `factory.action.ready`,
  `factory.gate.waiting`, `factory.gate.resolved`, `factory.external.event`,
  `factory.barrier.ready`) with `inputSchema`, `payloadSchema`, and `deliveryModes`.
- `factory.action.ready` and `factory.gate.waiting` fire only on actual transitions (`next !=
  prev_next`), never double-firing on unchanged actions.
- `factory.barrier.ready` seeds previously recorded keys before subscribing or polling so keys
  arriving before subscription never cause a hang.
- `events/subscribe` always signs webhooks with HMAC-SHA256 (generating and returning a secret
  when omitted) + timestamped `X-MCP-Signature-V2`, blocks private/link-local/loopback `https://`
  targets, disables proxy env vars and redirects, caps response reads, and survives malformed
  receiver responses without killing the worker thread.
- `mcp/events.py exec` runs a command and records its pass/fail outcome and output tail as an
  `external` event; `mcp/events.py webhook-listen` accepts HMAC-signed GitHub or generic JSON
  webhooks on loopback HTTP and records them via `bin/factory next record --external`.
- `skills/factory/SKILL.md` recommends event-driven waiting as an ordered recipe when an MCP
  event transport is attached and keeps harness-native wake-ups as the fallback.
- Every command in Acceptance passes, and `schema/factory.v1.schema.json`,
  `schema/factory.v2.schema.json`, and `requirements.txt` are unchanged.

## NEVER

- `bin/factory` never starts a daemon or opens a socket. All file watching, JSON-RPC framing, and
  HTTP webhook handling stay in `mcp/events.py`.
- `mcp/events.py` adds no dependency beyond the Python standard library (zero edits to
  `requirements.txt`). Evaluating run state still requires a Python 3.10+ interpreter with PyYAML
  and jsonschema (`bin/factory`'s dependencies), surfaced clearly via `factory_events_status` and
  RPC errors when absent.
- `mcp/events.py` never writes to `<run>.jsonl` directly. Only `bin/factory next` writes the run
  log (including `external` events via `bin/factory next record --external`).
- An `external` event never mutates stage, gate, loop, or strike counts in `RunState`.
- Outbound webhooks refuse userinfo, backslashes, redirects, proxies, non-loopback `http://`, and
  any `https://` host resolving to a non-global IP (`not ip.is_global`, blocking private,
  loopback, link-local, CGNAT `100.64.0.0/10`, multicast, and reserved ranges).
- A gate resolution event never bypasses the human-sender check in `SKILL.md`: `factory next
  record` remains the only writer of gate outcomes.
- No real company, repo, platform, or model name appears in `mcp/`, schemas, fixtures, tests, or
  this spec (beyond protocol-required identifiers such as `claude/channel` and
  `CLAUDE_PLUGIN_ROOT`). Fixtures use invented stages and the names `alpha` and `beta`.

## OWNER

Brandon McAnsh approves this spec and merges the PR.

## What exists and what this extends

| Existing mechanism | Where | This spec |
|---|---|---|
| Append-only run log with monotonic `seq` under `flock` + `fsync` | `bin/factory` (`cmd_next`), `schema/run-log.v1.schema.json` | Unified event source: gains `external` event kind and single-pass `--json --since SEQ` replay; `seq` is the sole resumption cursor |
| Pure state machine returning canonical JSON action | `bin/factory` (`RunState`, `replay_run`) | Reused directly in-process with bounded incremental caching when PyYAML+jsonschema are importable, or via one `factory next --json --since SEQ` call |
| Standard-library sidecar locating a PyYAML+jsonschema interpreter | `hooks/guard.py` (`data_dirs`, venv lookup) | Same pattern in `mcp/events.sh` / `mcp/events.py` (`FACTORY_PYTHON`, plugin venv, or `python3`) |
| Three-layer architecture and human-gate wake-ups | `skills/factory/SKILL.md` | Recommends MCP Events when attached; harness-native wake-ups remain the fallback |

## Architecture

```text
  bin/factory next record ──────────────┐
  mcp/events.sh exec (slice / build) ───┼──▶ <run>.jsonl ──▶ OS watcher (kqueue / inotify)
  mcp/events.sh webhook-listen (CI/PR) ─┘                           │
                                                                    ▼
                                                        mcp/events.py (stdio, lazy until watched)
                                                        ├─ Tier 1: incremental in-process RunState
                                                        └─ Tier 2: 1x `factory next --json --since`
                                                     ┌──────────────┼──────────────┐
                                                     ▼              ▼              ▼
                                              SEP-3415 stream   Push channel    HMAC webhook
                                             (events/stream)  (claude/channel) (signed POST)
```

- **One log, one cursor.** Every run has a single append-only `<run>.jsonl`. Stage transitions,
  gate answers, rescopes, mid-run facts, and async external signals (`external`) all share one
  monotonic `seq` cursor (`"1"`, `"2"`, …).
- **Zero polling on disk.** The watcher uses `select.kqueue()` (`KQ_FILTER_VNODE` + self-pipe) on
  macOS/BSD, `ctypes` Linux `inotify` (with `os.O_NONBLOCK | os.O_CLOEXEC` + self-pipe) on Linux,
  and a `stat` fallback only when neither OS primitive is available or `--watch-mode poll` is
  passed. Unwatching removes file/directory watches when no subscription remains.
- **Lazy startup & bounded incremental replay.**
  - At startup with no `--run`/`--config`, the server opens 0 watchers, starts 0 background threads,
    and imports neither `bin/factory` nor YAML/jsonschema.
  - On first watch/replay, **Tier 1 (`inprocess`)** loads `bin/factory` once, reads under
    `open_run_log` (shared `flock`), keeps at most 1 cached config per path and 1 cached
    `(RunState, trace)` per `(run, config)`, and extends `RunState` incrementally (`O(k)` per
    append). **Tier 2 (`subprocess`)** calls `bin/factory next --json --since 0` once per file
    snapshot. Both tiers require PyYAML and jsonschema in the chosen `bin/factory` interpreter.
- **Log reset recovery.** If a watched log is replaced/truncated so `tip < last_seq`, the
  subscription resets its cursor and barrier state cleanly; explicit cursors beyond `tip` are
  rejected with `-32602`.

## Event catalog (`events/list`)

Every occurrence follows the SEP-3415 (`io.modelcontextprotocol/events`) envelope with a
path-hashed `eventId` (`<stem>-<sha8>:<seq>:<name>`):

```json
{
  "eventId": "run-a1b2c3d4:3:factory.action.ready",
  "name": "factory.action.ready",
  "timestamp": "2026-12-11T17:30:00+00:00",
  "cursor": "3",
  "data": { ... }
}
```

| Event name | Trigger | `data` payload | Primary subscriber |
|---|---|---|---|
| `factory.run.event` | Any line appended to `<run>.jsonl` (optional filters: `events`, `actions`) | `{"run", "seq", "log_event", "next"}` | Dashboards, audit logs, generic orchestrators |
| `factory.action.ready` | Non-external event transitions `next` to a new actionable step (`run` with `state=ready`, `loop`, `rescope`, `stop`, or `done`) | `{"run", "seq", "log_event", "next"}` | Sleeping orchestrator waiting to take its next step |
| `factory.gate.waiting` | Non-external event transitions `next` into `wait` (optional filters: `approver`, `gate`) | `{"run", "seq", "gate", "stage", "at", "approver", "next"}` | Main session / human approval surface |
| `factory.gate.resolved` | A `gate` event with `outcome` in `approved\|rejected\|overridden` | `{"run", "seq", "gate", "outcome", "next"}` | Orchestrator waiting at a human or role gate |
| `factory.external.event` | An `external` event in `<run>.jsonl` (optional filters: `topic`, `key`, `status`) | `{"run", "seq", "topic", "key"?, "status", "payload", "next"}` | Agent waiting on CI, PR review, or a single worker |
| `factory.barrier.ready` | Seeds prior keys up to `start_seq`, then fires once when all keys in `await_keys` have reported for `topic` (or any reports `status: "failed"` when `fail_fast: true`) | `{"run", "seq", "topic", "outcome", "results", "missing", "next"}` | Orchestrator fanning in parallel slices or check matrices |

## CLI & producer interface

```sh
# Record an external event directly via bin/factory:
bin/factory next --run FILE --config PATH record \
    --external TOPIC [--key KEY] [--status ok|passed|failed|info] [--data JSON]

# Single-pass historical replay for cursor catch-up (always exit 0 on valid replay):
bin/factory next --run FILE --config PATH --json --since SEQ

# Run the MCP Events stdio server:
mcp/events.sh serve [--run FILE --config FILE] [--channel] \
    [--channel-events NAME,...] [--watch-mode auto|kqueue|inotify|poll] \
    [--replay-mode auto|inprocess|subprocess]

# Wrap any command/build/slice worker so completion pushes an external event:
mcp/events.sh exec --run FILE --config PATH --topic TOPIC [--key KEY] -- <cmd...>

# Receive signed GitHub or generic JSON webhooks on loopback HTTP:
mcp/events.sh webhook-listen --run FILE --config PATH [--bind 127.0.0.1:0] [--secret-env VAR]
```

## Security and limits

- **Local trust model:** `<run>.jsonl` lives in the project's local state directory and is pinned
  by `factory_sha256`. Only `bin/factory next` writes it.
- **Prompt injection defense:** `topic` and `key` are restricted to `^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$`,
  payloads are capped at 64 KiB and excluded from push channel `content`, and channel fields are
  stripped of control characters.
- **Gate authenticity:** `factory.gate.resolved` only reports what `bin/factory next record` wrote;
  it never replaces the human-sender check in `SKILL.md` (Human gates).
- **Outbound webhook safety:** Only public `https://` and verified loopback `http://` targets are
  allowed; userinfo, backslashes, proxies, and redirects are refused; DNS is re-checked at delivery
  time; every delivery is HMAC-SHA256 signed (`X-MCP-Signature-256` and timestamped
  `X-MCP-Signature-V2`); responses are capped at 64 KiB.
- **Inbound webhook safety (`webhook-listen`):** Binds loopback by default, caps request bodies at
  64 KiB, and verifies HMAC-SHA256 (`X-Hub-Signature-256` or `X-Factory-Signature-256`).
- **Filesystem caveat:** Network filesystems (NFS/SMB) may not fire `kqueue`/`inotify` for remote
  writes; `--watch-mode poll` exists as an explicit fallback.

## Owned paths

- New: `.mcp.json`, `docs/specs/factory-events.md`, `schema/events.v1.schema.json`, `mcp/events.py`,
  `mcp/events.sh`, `tests/test_events.py`.
- Updated: `schema/run-log.v1.schema.json`, `bin/factory`, `skills/factory/SKILL.md`,
  `skills/factory/references/next.md`, `docs/cli.md`, `docs/architecture.md`, `README.md`,
  `AGENTS.md`, `.claude-plugin/plugin.json`.

## Acceptance

```sh
python3 -m unittest tests.test_events
python3 -m unittest
bin/factory validate skills/factory/references/factory.default.yml --strict
bin/factory preflight docs/specs/factory-events.md --header-only
claude plugin validate .
```

## Settled decisions

| # | Decision | Settled choice | Notes |
|---|---|---|---|
| 1 | Where external async events (CI, PR, slices) land | **`external` event kind in `schema/run-log.v1.schema.json`** | Unified `<run>.jsonl` timeline and single `seq` cursor; `external` changes no stage/gate/strike state |
| 2 | Should the plugin auto-register the MCP server | **Yes, via `.mcp.json` at plugin root** | Works in both installed-plugin and repo-checkout sessions; server stays lazy (0 watchers, 0 threads, 0 YAML imports) until a run is watched |
| 3 | Replay of `next` action during multi-event cursor catch-up | **Per-seq `next` action, bounded & incremental** | Single-pass `bin/factory next --json --since SEQ` plus incremental in-process `RunState` caching (`O(k)` per append) |
| 4 | Should `SKILL.md` mandate zero-poll waiting | **Recommend MCP Events when attached, keep harness-native wake-ups as fallback** | Preserves portability across hosts with and without push event transports |
