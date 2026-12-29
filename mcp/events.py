#!/usr/bin/env python3
"""factory-events: zero-poll MCP Events server & external event producers.

Watches factory run logs (<run>.jsonl) using OS file notifications (kqueue on
macOS/BSD, inotify on Linux) and pushes cursor-indexed events so waiting agents
never poll.

    python3 mcp/events.py serve [--run FILE --config FILE] [--channel]
                                [--channel-events NAME,...]
                                [--watch-mode auto|kqueue|inotify|poll]
                                [--replay-mode auto|inprocess|subprocess]
    python3 mcp/events.py emit  --run FILE --config FILE --topic TOPIC
                                [--key KEY] [--status ok|passed|failed|info]
                                [--data JSON]
    python3 mcp/events.py exec  --run FILE --config FILE --topic TOPIC
                                [--key KEY] [--tail-lines N] -- CMD [ARGS...]
    python3 mcp/events.py webhook-listen --run FILE --config FILE
                                [--bind 127.0.0.1:0] [--secret-env VAR]

Standard library only (Python 3.10+). Run-state replay uses bin/factory's
RunState (which requires PyYAML + jsonschema): directly in-process when
importable (< 2 ms incremental), or via a single-pass `bin/factory next --json
--since SEQ` subprocess. Only `bin/factory next` ever writes <run>.jsonl.
"""
from __future__ import annotations

import argparse
import collections
import ctypes
import ctypes.util
import hashlib
import hmac
import http.client
import http.server
import importlib.machinery
import importlib.util
import ipaddress
import json
import os
import queue
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

PROTOCOL_VERSION = "2026-07-28"
EXTENSION_ID = "io.modelcontextprotocol/events"
SERVER_NAME = "factory-events"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
FACTORY_BIN = PLUGIN_ROOT / "bin" / "factory"
PLUGIN_JSON = PLUGIN_ROOT / ".claude-plugin" / "plugin.json"

EXTERNAL_STATUSES = ("ok", "passed", "failed", "info")
EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
GATE_RESOLVED_OUTCOMES = ("approved", "rejected", "overridden")
DEFAULT_CHANNEL_EVENTS = (
    "factory.action.ready",
    "factory.gate.waiting",
    "factory.gate.resolved",
    "factory.external.event",
)
MAX_WEBHOOK_TTL = 86400
DEFAULT_WEBHOOK_TTL = 3600
WEBHOOK_TIMEOUT = 5.0
WEBHOOK_TOTAL_DEADLINE = 10.0
WEBHOOK_MAX_RESP_BYTES = 65536
WEBHOOK_QUEUE_MAXSIZE = 256
WEBHOOK_INGRESS_MAX_BYTES = 65536
WEBHOOK_INGRESS_TIMEOUT = 5.0
NEXT_TIMEOUT = 10.0

# Linux inotify event mask bits (portable across architectures; init flags use os.O_NONBLOCK|os.O_CLOEXEC)
_IN_MODIFY = 0x00000002
_IN_CLOSE_WRITE = 0x00000008
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_CREATE = 0x00000100
_IN_DELETE_SELF = 0x00000400
_IN_MOVE_SELF = 0x00000800
_IN_DIR_MASK = _IN_MODIFY | _IN_CLOSE_WRITE | _IN_MOVED_FROM | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE_SELF | _IN_MOVE_SELF


class EventsError(Exception):
    """Domain or protocol error with an optional JSON-RPC error code."""

    def __init__(self, message: str, code: int = -32602):
        super().__init__(message)
        self.code = code


def _log_err(msg: str) -> None:
    try:
        sys.stderr.write(f"factory-events: {msg}\n")
        sys.stderr.flush()
    except OSError:
        pass


def plugin_version() -> str:
    try:
        return str(json.loads(PLUGIN_JSON.read_text(encoding="utf-8")).get("version") or "0.0.0")
    except (OSError, ValueError, TypeError):
        return "0.0.0"


def find_factory_python() -> str:
    """Locate a Python 3.10+ interpreter with PyYAML and jsonschema for bin/factory."""
    override = os.environ.get("FACTORY_PYTHON")
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if plugin_data:
        venv_py = os.path.join(plugin_data, "venv", "bin", "python")
        if os.path.isfile(venv_py) and os.access(venv_py, os.X_OK):
            return venv_py
    if importlib.util.find_spec("yaml") and importlib.util.find_spec("jsonschema"):
        return sys.executable
    xdg = os.environ.get("XDG_CACHE_HOME")
    home = os.environ.get("HOME")
    cache_root = xdg or (os.path.join(home, ".cache") if home else "")
    if cache_root:
        cache_py = os.path.join(cache_root, "factory-guard", "venv", "bin", "python")
        if os.path.isfile(cache_py) and os.access(cache_py, os.X_OK):
            return cache_py
    return sys.executable


def sanitize_slug(raw: str, fallback: str = "item") -> str:
    """Turn an external label (e.g. a CI check name) into a valid external topic/key slug."""
    cleaned = re.sub(r"[^A-Za-z0-9._:/-]+", "-", str(raw).strip()).strip("-")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    return cleaned[:128]


def _clean_token(value: Any, limit: int = 128) -> str:
    text = re.sub(r"[\x00-\x1f\x7f\r\n\t]+", " ", str(value)).strip()
    return text[:limit]


# --------------------------------------------------------------------------
# Event definitions (SEP-3415 events/list catalog)
# --------------------------------------------------------------------------

EVENT_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "factory.run.event",
        "description": "Fires on every validated line appended to a factory run log (<run>.jsonl), paired with the computed `factory next` action at that seq.",
        "deliveryModes": ["stream", "poll", "webhook"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "run": {"type": "string", "description": "Path to the run log JSONL file (optional when server --run is set)."},
                "config": {"type": "string", "description": "Path to the pinned factory.yml (optional when server --config is set)."},
                "events": {"type": "array", "items": {"enum": ["start", "stage", "gate", "rescope", "fact", "external"]}},
                "actions": {"type": "array", "items": {"enum": ["run", "loop", "rescope", "wait", "stop", "done"]}},
            },
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "required": ["run", "seq", "log_event", "next"],
            "properties": {
                "run": {"type": "string"},
                "seq": {"type": "integer", "minimum": 1},
                "log_event": {"type": "object"},
                "next": {"type": "object"},
            },
        },
    },
    {
        "name": "factory.action.ready",
        "description": "Fires when a non-external run event transitions `factory next` to a new actionable step: run (state=ready), loop, rescope, stop, or done. Stays silent on unchanged next actions, state=running, wait, or external signals.",
        "deliveryModes": ["stream", "poll", "webhook"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "run": {"type": "string"},
                "config": {"type": "string"},
                "actions": {"type": "array", "items": {"enum": ["run", "loop", "rescope", "stop", "done"]}},
            },
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "required": ["run", "seq", "log_event", "next"],
            "properties": {
                "run": {"type": "string"},
                "seq": {"type": "integer", "minimum": 1},
                "log_event": {"type": "object"},
                "next": {"type": "object"},
            },
        },
    },
    {
        "name": "factory.gate.waiting",
        "description": "Fires when a non-external run event transitions `factory next` into `wait` on a human or role gate.",
        "deliveryModes": ["stream", "poll", "webhook"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "run": {"type": "string"},
                "config": {"type": "string"},
                "approver": {"type": "string", "description": "Optional approver filter (e.g. 'human' or a role id)."},
                "gate": {"type": "string", "description": "Optional gate id filter."},
            },
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "required": ["run", "seq", "gate", "stage", "at", "approver", "next"],
            "properties": {
                "run": {"type": "string"},
                "seq": {"type": "integer", "minimum": 1},
                "gate": {"type": "string"},
                "stage": {"type": "string"},
                "at": {"type": "string"},
                "approver": {"type": "string"},
                "next": {"type": "object"},
            },
        },
    },
    {
        "name": "factory.gate.resolved",
        "description": "Fires when a gate event with outcome approved, rejected, or overridden is appended to the run log.",
        "deliveryModes": ["stream", "poll", "webhook"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "run": {"type": "string"},
                "config": {"type": "string"},
                "gate": {"type": "string", "description": "Optional gate id filter."},
            },
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "required": ["run", "seq", "gate", "outcome", "next"],
            "properties": {
                "run": {"type": "string"},
                "seq": {"type": "integer", "minimum": 1},
                "gate": {"type": "string"},
                "outcome": {"enum": ["approved", "rejected", "overridden"]},
                "next": {"type": "object"},
            },
        },
    },
    {
        "name": "factory.external.event",
        "description": "Fires when an `external` event (CI check, PR review, build, slice worker) is appended to the run log via `factory next record --external`.",
        "deliveryModes": ["stream", "poll", "webhook"],
        "inputSchema": {
            "type": "object",
            "properties": {
                "run": {"type": "string"},
                "config": {"type": "string"},
                "topic": {"type": "string"},
                "key": {"type": "string"},
                "status": {"enum": list(EXTERNAL_STATUSES)},
            },
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "required": ["run", "seq", "topic", "status", "payload", "next"],
            "properties": {
                "run": {"type": "string"},
                "seq": {"type": "integer", "minimum": 1},
                "topic": {"type": "string"},
                "key": {"type": "string"},
                "status": {"enum": list(EXTERNAL_STATUSES)},
                "payload": {"type": "object"},
                "next": {"type": "object"},
            },
        },
    },
    {
        "name": "factory.barrier.ready",
        "description": "Fan-in barrier over `external` events in the run log: seeds prior keys, then fires once when all keys in await_keys have reported for a topic (or immediately when any awaited key reports status=failed if fail_fast is true).",
        "deliveryModes": ["stream", "poll", "webhook"],
        "inputSchema": {
            "type": "object",
            "required": ["topic", "await_keys"],
            "properties": {
                "run": {"type": "string"},
                "config": {"type": "string"},
                "topic": {"type": "string", "minLength": 1},
                "await_keys": {
                    "type": "array",
                    "minItems": 1,
                    "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1},
                },
                "fail_fast": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
        "payloadSchema": {
            "type": "object",
            "required": ["run", "seq", "topic", "outcome", "results", "missing", "next"],
            "properties": {
                "run": {"type": "string"},
                "seq": {"type": "integer", "minimum": 1},
                "topic": {"type": "string"},
                "outcome": {"enum": ["ready", "failed"]},
                "results": {"type": "object"},
                "missing": {"type": "array", "items": {"type": "string"}},
                "next": {"type": "object"},
            },
        },
    },
]

EVENT_DEFS_BY_NAME = {e["name"]: e for e in EVENT_DEFINITIONS}
EVENT_NAMES = set(EVENT_DEFS_BY_NAME)


# --------------------------------------------------------------------------
# Zero-poll OS file watchers (kqueue / inotify / poll fallback)
# --------------------------------------------------------------------------


def _canonical_path(path: str | Path) -> Path:
    p = Path(os.path.expanduser(str(path)))
    parent = Path(os.path.realpath(str(p.parent)))
    return parent / p.name


def _file_sig(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


class BaseWatcher:
    backend = "base"

    def __init__(self, on_change: Callable[[Path], None]):
        self._on_change = on_change
        self._lock = threading.Lock()
        self._targets: dict[Path, tuple[int, int, int, int] | None] = {}
        self._stop = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"factory-watch-{self.backend}", daemon=True)
        self._thread.start()

    def watch(self, path: Path) -> None:
        canon = _canonical_path(path)
        with self._lock:
            if canon not in self._targets:
                self._targets[canon] = _file_sig(canon)
        self._wakeup()

    def unwatch(self, path: Path) -> None:
        canon = _canonical_path(path)
        with self._lock:
            self._targets.pop(canon, None)
        self._wakeup()

    def stop(self) -> None:
        self._stop = True
        self._wakeup()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _wakeup(self) -> None:
        raise NotImplementedError

    def _run(self) -> None:
        raise NotImplementedError

    def _dispatch_changed(self, candidates: list[Path] | None = None) -> None:
        changed: list[tuple[Path, tuple[int, int, int, int] | None]] = []
        with self._lock:
            paths = list(self._targets.keys()) if candidates is None else [p for p in candidates if p in self._targets]
            for path in paths:
                sig = _file_sig(path)
                if sig != self._targets.get(path):
                    changed.append((path, sig))
        for path, sig in changed:
            try:
                ok = self._on_change(path)
            except Exception as exc:
                _log_err(f"watcher callback error for {path}: {exc}")
                continue
            if ok is False:
                # Replay failed; keep previous signature so the next signal retries.
                continue
            with self._lock:
                if path in self._targets:
                    self._targets[path] = sig


class KqueueWatcher(BaseWatcher):
    """macOS/BSD zero-poll watcher using kqueue EVFILT_VNODE + self-pipe."""

    backend = "kqueue"

    def __init__(self, on_change: Callable[[Path], None]):
        super().__init__(on_change)
        self._kq = select.kqueue()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._pipe_lock = threading.Lock()
        self._pipes_closed = False
        self._kq.control(
            [select.kevent(self._wake_r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)],
            0,
        )
        self._file_fds: dict[Path, tuple[int, tuple[int, int]]] = {}
        self._dir_fds: dict[Path, int] = {}

    def _wakeup(self) -> None:
        with self._pipe_lock:
            if self._pipes_closed:
                return
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass

    def _drain_wake(self) -> None:
        while True:
            try:
                if not os.read(self._wake_r, 64):
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def _sync_watches(self) -> None:
        with self._lock:
            targets = list(self._targets.keys())
        target_set = set(targets)
        vnode_flags = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_ATTRIB
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_DELETE
        )
        dir_flags = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE

        # Prune watches for unwatched files and directories.
        for t in list(self._file_fds):
            if t not in target_set:
                self._close_fd(self._file_fds.pop(t)[0])
        needed_dirs = {t.parent for t in targets}
        for d in list(self._dir_fds):
            if d not in needed_dirs:
                self._close_fd(self._dir_fds.pop(d))

        for d in needed_dirs:
            if d not in self._dir_fds and d.is_dir():
                try:
                    fd = os.open(str(d), os.O_RDONLY)
                    ev = select.kevent(
                        fd,
                        filter=select.KQ_FILTER_VNODE,
                        flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                        fflags=dir_flags,
                    )
                    self._kq.control([ev], 0)
                    self._dir_fds[d] = fd
                except OSError:
                    pass

        for t in targets:
            sig = _file_sig(t)
            cur = self._file_fds.get(t)
            if sig is None:
                if cur is not None:
                    self._close_fd(cur[0])
                    del self._file_fds[t]
                continue
            dev_ino = (sig[0], sig[1])
            if cur is not None and cur[1] == dev_ino:
                continue
            if cur is not None:
                self._close_fd(cur[0])
                del self._file_fds[t]
            try:
                fd = os.open(str(t), os.O_RDONLY)
                ev = select.kevent(
                    fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=vnode_flags,
                )
                self._kq.control([ev], 0)
                self._file_fds[t] = (fd, dev_ino)
            except OSError:
                pass

    def _close_fd(self, fd: int) -> None:
        try:
            self._kq.control([select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_DELETE)], 0)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _run(self) -> None:
        try:
            self._sync_watches()
            while not self._stop:
                try:
                    events = self._kq.control(None, 32, None)
                except InterruptedError:
                    continue
                except OSError:
                    break
                if self._stop:
                    break
                woke = False
                fd_hits: set[int] = set()
                for ev in events:
                    if ev.ident == self._wake_r:
                        woke = True
                    else:
                        fd_hits.add(ev.ident)
                if woke:
                    self._drain_wake()
                if self._stop:
                    break
                self._sync_watches()
                if woke:
                    # Re-check all targets whenever woken so a concurrent add+write is never missed.
                    self._dispatch_changed(None)
                elif fd_hits:
                    candidates: list[Path] = []
                    for t, (fd, _) in list(self._file_fds.items()):
                        if fd in fd_hits:
                            candidates.append(t)
                    hit_dirs = {d for d, fd in self._dir_fds.items() if fd in fd_hits}
                    if hit_dirs:
                        with self._lock:
                            for t in self._targets:
                                if t.parent in hit_dirs and t not in candidates:
                                    candidates.append(t)
                    self._dispatch_changed(candidates or None)
        finally:
            for fd, _ in self._file_fds.values():
                self._close_fd(fd)
            for fd in self._dir_fds.values():
                self._close_fd(fd)
            self._file_fds.clear()
            self._dir_fds.clear()
            with self._pipe_lock:
                self._pipes_closed = True
                for fd in (self._wake_r, self._wake_w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            try:
                self._kq.close()
            except OSError:
                pass


def _load_inotify_libc() -> Any | None:
    if not sys.platform.startswith("linux"):
        return None
    name = ctypes.util.find_library("c")
    if not name:
        return None
    try:
        libc = ctypes.CDLL(name, use_errno=True)
        if not hasattr(libc, "inotify_init1") or not hasattr(libc, "inotify_add_watch"):
            return None
        libc.inotify_init1.argtypes = [ctypes.c_int]
        libc.inotify_init1.restype = ctypes.c_int
        libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        libc.inotify_add_watch.restype = ctypes.c_int
        libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        libc.inotify_rm_watch.restype = ctypes.c_int
        return libc
    except OSError:
        return None


class InotifyWatcher(BaseWatcher):
    """Linux zero-poll watcher using ctypes inotify + self-pipe."""

    backend = "inotify"

    def __init__(self, on_change: Callable[[Path], None], libc: Any):
        super().__init__(on_change)
        self._libc = libc
        init_flags = getattr(os, "O_NONBLOCK", 0x800) | getattr(os, "O_CLOEXEC", 0x80000)
        self._ifd = libc.inotify_init1(init_flags)
        if self._ifd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)
        self._pipe_lock = threading.Lock()
        self._pipes_closed = False
        self._dir_wds: dict[Path, tuple[int, tuple[int, int]]] = {}

    def _wakeup(self) -> None:
        with self._pipe_lock:
            if self._pipes_closed:
                return
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass

    def _drain_fd(self, fd: int) -> None:
        while True:
            try:
                if not os.read(fd, 4096):
                    break
            except BlockingIOError:
                break
            except OSError:
                break

    def _sync_watches(self) -> None:
        with self._lock:
            dirs = {t.parent for t in self._targets}
        # Prune unwatched or recreated directories.
        for d in list(self._dir_wds):
            wd, old_id = self._dir_wds[d]
            sig = _file_sig(d)
            if d not in dirs or sig is None or (sig[0], sig[1]) != old_id:
                self._libc.inotify_rm_watch(self._ifd, wd)
                del self._dir_wds[d]
        for d in dirs:
            if d not in self._dir_wds and d.is_dir():
                sig = _file_sig(d)
                if sig is None:
                    continue
                wd = self._libc.inotify_add_watch(self._ifd, os.fsencode(str(d)), _IN_DIR_MASK)
                if wd >= 0:
                    self._dir_wds[d] = (wd, (sig[0], sig[1]))

    def _run(self) -> None:
        try:
            self._sync_watches()
            while not self._stop:
                try:
                    readable, _, _ = select.select([self._ifd, self._wake_r], [], [])
                except InterruptedError:
                    continue
                except OSError:
                    break
                if self._stop:
                    break
                if self._wake_r in readable:
                    self._drain_fd(self._wake_r)
                if self._stop:
                    break
                if self._ifd in readable:
                    self._drain_fd(self._ifd)
                self._sync_watches()
                self._dispatch_changed(None)
        finally:
            for wd, _ in self._dir_wds.values():
                self._libc.inotify_rm_watch(self._ifd, wd)
            self._dir_wds.clear()
            with self._pipe_lock:
                self._pipes_closed = True
                for fd in (self._ifd, self._wake_r, self._wake_w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass


class PollWatcher(BaseWatcher):
    """Portable fallback watcher for filesystems without kqueue/inotify."""

    backend = "poll"

    def __init__(self, on_change: Callable[[Path], None], interval: float = 0.05):
        super().__init__(on_change)
        self._interval = interval
        self._ev = threading.Event()

    def _wakeup(self) -> None:
        self._ev.set()

    def _run(self) -> None:
        while not self._stop:
            self._ev.wait(self._interval)
            self._ev.clear()
            if self._stop:
                break
            self._dispatch_changed()


def make_watcher(on_change: Callable[[Path], None], mode: str = "auto") -> BaseWatcher:
    if mode == "poll":
        return PollWatcher(on_change)
    if mode in ("auto", "kqueue") and hasattr(select, "kqueue"):
        return KqueueWatcher(on_change)
    if mode in ("auto", "inotify"):
        libc = _load_inotify_libc()
        if libc is not None:
            return InotifyWatcher(on_change, libc)
        if mode == "inotify":
            raise EventsError("inotify watcher requested but unavailable on this platform")
    if mode == "kqueue":
        raise EventsError("kqueue watcher requested but unavailable on this platform")
    return PollWatcher(on_change)


# --------------------------------------------------------------------------
# Fast bounded two-tier replay engine (lazy, incremental O(k) in-process)
# --------------------------------------------------------------------------

_FACTORY_MOD: Any | None = None
_FACTORY_MOD_TRIED = False


def _load_factory_module() -> Any | None:
    """Import bin/factory in-process lazily when PyYAML + jsonschema are present."""
    global _FACTORY_MOD, _FACTORY_MOD_TRIED
    if _FACTORY_MOD_TRIED:
        return _FACTORY_MOD
    _FACTORY_MOD_TRIED = True
    if not (importlib.util.find_spec("yaml") and importlib.util.find_spec("jsonschema")):
        return None
    try:
        loader = importlib.machinery.SourceFileLoader("factory_cli_inproc", str(FACTORY_BIN))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        if spec is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _FACTORY_MOD = mod
    except Exception:
        _FACTORY_MOD = None
    return _FACTORY_MOD


def read_run_tip(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        raw = path.read_bytes()
    except OSError:
        return 0
    tip = 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            break
        if isinstance(obj, dict) and isinstance(obj.get("seq"), int):
            tip = obj["seq"]
    return tip


class ReplayEngine:
    """Bounded, lazy replay engine.

    - Lazily loads bin/factory on first replay (zero imports while idle).
    - Keeps at most 1 cached config per config_path and 1 cached trace/RunState per (run, config).
    - Extends the cached RunState incrementally on append (O(k) instead of O(N)).
    - Uses open_run_log (shared flock) in-process so reads never race partial writes.
    """

    def __init__(self, python_bin: str, mode: str = "auto"):
        self.python_bin = python_bin
        self._requested_mode = mode
        self._initialized = False
        self._mod: Any | None = None
        self.mode: str = "lazy"
        self.last_error: str | None = None
        self._lock = threading.Lock()
        # Bounded caches: 1 entry per config_path, 1 entry per (run_path, config_path).
        self._cfg_cache: dict[str, tuple[tuple[int, int, int, int], str, dict[str, Any]]] = {}
        self._run_cache: dict[tuple[str, str], dict[str, Any]] = {}

    def _ensure_init(self) -> None:
        if self._initialized:
            return
        self._initialized = True
        if self._requested_mode in ("auto", "inprocess"):
            self._mod = _load_factory_module()
        if self._requested_mode == "inprocess" and self._mod is None:
            raise EventsError("inprocess replay requested, but PyYAML/jsonschema are not importable", code=-32603)
        self.mode = "inprocess" if self._mod is not None else "subprocess"

    def deps_available(self) -> bool:
        if self._mod is not None:
            return True
        if importlib.util.find_spec("yaml") and importlib.util.find_spec("jsonschema"):
            return True
        if self.python_bin != sys.executable and os.path.isfile(self.python_bin):
            return True
        return False

    def _load_cfg_inproc(self, config_path: Path) -> tuple[str, dict[str, Any]]:
        assert self._mod is not None
        sig = _file_sig(config_path)
        if sig is None:
            raise EventsError(f"cannot read {config_path}", code=-32603)
        key = str(config_path)
        cached = self._cfg_cache.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2]
        try:
            cfg, digest = self._mod.next_config(key)
            data = self._mod.next_load(cfg)
        except Exception as exc:
            raise EventsError(str(exc), code=-32603) from exc
        self._cfg_cache[key] = (sig, digest, data)
        return digest, data

    def replay_all(self, run_path: Path, config_path: Path) -> list[dict[str, Any]]:
        """Return full [{seq, event, next}] trace for (run_path, config_path) using bounded incremental cache."""
        with self._lock:
            self._ensure_init()
            if not run_path.is_file():
                self._run_cache.pop((str(run_path), str(config_path)), None)
                return []
            sig = _file_sig(run_path)
            if sig is None:
                return []
            rkey = (str(run_path), str(config_path))
            cached = self._run_cache.get(rkey)
            if cached is not None and cached["sig"] == sig:
                return list(cached["trace"])

            try:
                if self._mod is not None:
                    trace = self._replay_inproc(run_path, config_path, sig, cached)
                else:
                    trace = self._replay_subproc(run_path, config_path, sig)
                self.last_error = None
                return trace
            except EventsError as exc:
                self.last_error = str(exc)
                raise

    def _replay_inproc(
        self,
        run_path: Path,
        config_path: Path,
        sig: tuple[int, int, int, int],
        cached: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        assert self._mod is not None
        digest, data = self._load_cfg_inproc(config_path)
        try:
            with self._mod.open_run_log(run_path, False) as fh:
                raw = fh.read()
            events = self._mod.parse_run_log(run_path, raw)
            self._mod.check_pin(config_path, digest, events[0])
        except Exception as exc:
            raise EventsError(f"factory next replay failed: {exc}", code=-32603) from exc

        dev_ino = (sig[0], sig[1])
        # Incremental O(k) fast path when the same inode grew by appending.
        if (
            cached is not None
            and cached.get("run_state") is not None
            and cached["dev_ino"] == dev_ino
            and cached["cfg_digest"] == digest
            and len(events) >= len(cached["trace"])
            and len(cached["trace"]) > 0
            and events[len(cached["trace"]) - 1] == cached["trace"][-1]["event"]
        ):
            run_state = cached["run_state"]
            trace: list[dict[str, Any]] = cached["trace"]
            start_idx = len(trace)
            try:
                for n, ev in enumerate(events[start_idx:], start_idx + 1):
                    run_state.apply(ev)
                    trace.append({"seq": ev["seq"], "event": ev, "next": run_state.action()})
            except Exception as exc:
                raise EventsError(f"{run_path}:{n}: {exc}", code=-32603) from exc
            cached["sig"] = sig
            return list(trace)

        # Fresh O(N) replay (first load, or after log replacement/truncation).
        try:
            trace = []
            run_state = self._mod.replay_run(run_path, events, data, trace=trace)
        except Exception as exc:
            raise EventsError(f"factory next replay failed: {exc}", code=-32603) from exc
        self._run_cache[(str(run_path), str(config_path))] = {
            "sig": sig,
            "dev_ino": dev_ino,
            "cfg_digest": digest,
            "run_state": run_state,
            "trace": trace,
        }
        return list(trace)

    def _replay_subproc(
        self,
        run_path: Path,
        config_path: Path,
        sig: tuple[int, int, int, int],
    ) -> list[dict[str, Any]]:
        try:
            proc = subprocess.run(
                [
                    self.python_bin,
                    str(FACTORY_BIN),
                    "next",
                    "--run",
                    str(run_path),
                    "--config",
                    str(config_path),
                    "--json",
                    "--since",
                    "0",
                ],
                capture_output=True,
                text=True,
                timeout=NEXT_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EventsError(f"factory next --json --since failed: {exc}", code=-32603) from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise EventsError(f"factory next --json --since failed (exit {proc.returncode}): {detail}", code=-32603)
        try:
            body = json.loads(proc.stdout.strip())
            trace = body["entries"]
        except (ValueError, KeyError, TypeError) as exc:
            raise EventsError(f"factory next --json --since returned invalid JSON: {proc.stdout!r}", code=-32603) from exc
        self._run_cache[(str(run_path), str(config_path))] = {
            "sig": sig,
            "dev_ino": (sig[0], sig[1]),
            "cfg_digest": None,
            "run_state": None,
            "trace": trace,
        }
        return list(trace)


def record_external_via_cli(
    python_bin: str,
    run_path: Path,
    config_path: Path,
    topic: str,
    *,
    key: str | None = None,
    status: str = "info",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append an `external` event to <run>.jsonl via `bin/factory next record --external=...`."""
    if not isinstance(topic, str) or not EXTERNAL_ID_RE.match(topic):
        raise EventsError("topic must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    if key is not None and (not isinstance(key, str) or not EXTERNAL_ID_RE.match(key)):
        raise EventsError("key must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    if status not in EXTERNAL_STATUSES:
        raise EventsError(f"status must be one of {', '.join(EXTERNAL_STATUSES)}; got {status!r}")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise EventsError("payload must be a JSON object")

    cmd = [
        python_bin,
        str(FACTORY_BIN),
        "next",
        "--run",
        str(run_path),
        "--config",
        str(config_path),
        "record",
        f"--external={topic}",
        f"--status={status}",
        f"--data={json.dumps(payload, separators=(',', ':'))}",
    ]
    if key is not None:
        cmd.append(f"--key={key}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=NEXT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EventsError(f"factory next record --external failed: {exc}", code=-32603) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise EventsError(f"factory next record --external failed (exit {proc.returncode}): {detail}")
    out = proc.stdout.strip()
    seq = read_run_tip(run_path)
    if out.startswith("recorded seq "):
        try:
            seq = int(out.split()[-1])
        except ValueError:
            pass
    result: dict[str, Any] = {"seq": seq, "event": "external", "topic": topic, "status": status, "payload": payload}
    if key is not None:
        result["key"] = key
    return result


def trace_run_via_cli(
    python_bin: str,
    run_path: Path,
    *,
    config_path: Path | None = None,
    telemetry_path: Path | None = None,
    links_path: Path | None = None,
    html_path: Path | None = None,
) -> dict[str, Any]:
    """Build a structured multi-lane trace of <run>.jsonl via `bin/factory trace --json`."""
    cmd = [python_bin, str(FACTORY_BIN), "trace", "--run", str(run_path), "--json"]
    if config_path is not None:
        cmd.extend(["--config", str(config_path)])
    if telemetry_path is not None:
        cmd.extend(["--telemetry", str(telemetry_path)])
    if links_path is not None:
        cmd.extend(["--links", str(links_path)])
    if html_path is not None:
        cmd.extend(["--html", str(html_path)])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=NEXT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EventsError(f"factory trace failed: {exc}", code=-32603) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise EventsError(f"factory trace failed: {detail}")
    try:
        out = json.loads(proc.stdout)
    except ValueError as exc:
        raise EventsError(f"factory trace returned invalid JSON: {exc}") from exc
    if html_path is not None:
        out["htmlPath"] = str(html_path)
    return out


def action_summary(act: dict[str, Any]) -> str:
    kind = act.get("action")
    if kind == "run":
        return f"run stage={act['stage']} attempt={act['attempt']} of={act['attempts']} state={act['state']}"
    if kind == "loop":
        return f"loop from={act['from']} to={act['to']} attempt={act['attempt']} of={act['attempts']}"
    if kind == "rescope":
        return f"rescope stage={act['stage']} from={act['from']} left={act['left']} of={act['rescopes']}"
    if kind == "wait":
        return f"wait gate={act['gate']} stage={act['stage']} at={act['at']} approver={act['approver']}"
    if kind == "stop":
        if "gate" in act:
            return f"stop gate={act['gate']} stage={act['stage']} reason={act['reason']}"
        return f"stop stage={act['stage']} from={act['from']} reason={act['reason']}"
    if kind == "done":
        return "done"
    return str(kind)


# --------------------------------------------------------------------------
# Webhook validation (SSRF-hardened) & resilient signed delivery
# --------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect refused ({newurl})", headers, fp)


_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _is_public_ip(ip_str: str) -> bool:
    return ipaddress.ip_address(ip_str).is_global


def validate_callback_url(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        raise EventsError("callbackUrl must be a non-empty URL string")
    if "\\" in url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise EventsError(f"callbackUrl contains forbidden characters: {url!r}")
    parsed = urllib.parse.urlsplit(url)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise EventsError("callbackUrl must not include userinfo")
    host = parsed.hostname
    if not host:
        raise EventsError(f"callbackUrl has no host: {url!r}")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise EventsError(f"callbackUrl has invalid port: {exc}") from exc

    if parsed.scheme == "http":
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise EventsError(
                f"http:// callbackUrl is only allowed for loopback (127.0.0.1, localhost, ::1); got {url!r}"
            )
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise EventsError(f"cannot resolve loopback callbackUrl host {host!r}: {exc}") from exc
        if not infos or not all(ipaddress.ip_address(info[4][0]).is_loopback for info in infos):
            raise EventsError(f"callbackUrl host {host!r} did not resolve strictly to loopback")
        return url

    if parsed.scheme == "https":
        # Check literal IP first so private/link-local targets fail fast even without DNS.
        try:
            if not _is_public_ip(host):
                raise EventsError(f"https:// callbackUrl must not target private, loopback, or link-local IP {host!r}")
            return url
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise EventsError(f"cannot resolve callbackUrl host {host!r}: {exc}") from exc
        if not infos:
            raise EventsError(f"callbackUrl host {host!r} returned no addresses")
        for info in infos:
            if not _is_public_ip(info[4][0]):
                raise EventsError(
                    f"https:// callbackUrl host {host!r} resolved to non-public address {info[4][0]!r}"
                )
        return url

    raise EventsError(f"callbackUrl must use https:// or loopback http://; got {url!r}")


def post_webhook(url: str, occurrence: dict[str, Any], secret: str) -> None:
    # Re-validate at delivery time to mitigate DNS rebinding between subscribe and delivery.
    try:
        validate_callback_url(url)
    except EventsError as exc:
        _log_err(f"refused webhook delivery to {url!r}: {exc}")
        return
    body = json.dumps(occurrence, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time()))
    sig_body = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    sig_v2 = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"{SERVER_NAME}/{plugin_version()}",
        "X-MCP-Event": occurrence["name"],
        "X-MCP-Event-Id": occurrence["eventId"],
        "X-MCP-Timestamp": ts,
        "X-MCP-Signature-256": f"sha256={sig_body}",
        "X-MCP-Signature-V2": f"t={ts},v1={sig_v2}",
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    deadline = time.monotonic() + WEBHOOK_TOTAL_DEADLINE
    try:
        with _HTTP_OPENER.open(req, timeout=WEBHOOK_TIMEOUT) as resp:
            remaining = WEBHOOK_MAX_RESP_BYTES
            while remaining > 0 and time.monotonic() < deadline:
                chunk = resp.read(min(4096, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
    except (OSError, http.client.HTTPException, ValueError, UnicodeError) as exc:
        _log_err(f"webhook delivery to {url!r} failed: {exc}")


# --------------------------------------------------------------------------
# Event matching & occurrence building (unified run log)
# --------------------------------------------------------------------------


def parse_cursor(cursor: Any) -> int | None:
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor.isascii() or not cursor.isdigit():
        raise EventsError(f"cursor must be an ASCII non-negative integer string or null; got {cursor!r}")
    return int(cursor)


def parse_positive_int(value: Any, name: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EventsError(f"{name} must be an integer")
    if value <= 0 or (maximum is not None and value > maximum):
        bound = f" between 1 and {maximum}" if maximum is not None else " > 0"
        raise EventsError(f"{name} must be{bound}")
    return value


def is_action_ready(act: dict[str, Any]) -> bool:
    kind = act.get("action")
    if kind == "run":
        return act.get("state") == "ready"
    return kind in ("loop", "rescope", "stop", "done")


def _path_tag(run_path: Path) -> str:
    return hashlib.sha256(str(run_path).encode("utf-8")).hexdigest()[:8]


def seed_barrier_state(arguments: dict[str, Any], trace: list[dict[str, Any]], upto_seq: int, *, mark_fired_if_complete: bool) -> dict[str, Any]:
    """Seed barrier seen-keys from external events with seq <= upto_seq."""
    topic = arguments["topic"]
    await_keys: list[str] = arguments["await_keys"]
    fail_fast = arguments.get("fail_fast", True)
    seen: dict[str, dict[str, Any]] = {}
    fired = False
    for entry in trace:
        if entry["seq"] > upto_seq:
            break
        ev = entry["event"]
        if ev.get("event") != "external" or ev.get("topic") != topic:
            continue
        key = ev.get("key")
        if not key or key not in await_keys:
            continue
        seen[key] = ev
        if mark_fired_if_complete:
            missing = [k for k in await_keys if k not in seen]
            if (not missing) or (fail_fast and ev.get("status") == "failed"):
                fired = True
                break
    return {"seen": seen, "fired": fired}


def match_occurrence(
    event_name: str,
    arguments: dict[str, Any],
    run_path: Path,
    log_event: dict[str, Any],
    act: dict[str, Any],
    *,
    prev_next: dict[str, Any] | None = None,
    barrier_state: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    seq = int(log_event["seq"])
    ts = str(log_event.get("ts") or datetime.now(timezone.utc).isoformat(timespec="seconds"))
    run_str = str(run_path)
    kind = log_event.get("event")

    if event_name == "factory.run.event":
        ev_filter = arguments.get("events")
        act_filter = arguments.get("actions")
        if ev_filter and kind not in ev_filter:
            return None
        if act_filter and act.get("action") not in act_filter:
            return None
        data: dict[str, Any] = {"run": run_str, "seq": seq, "log_event": log_event, "next": act}

    elif event_name == "factory.action.ready":
        if kind == "external" or not is_action_ready(act) or act == prev_next:
            return None
        act_filter = arguments.get("actions")
        if act_filter and act.get("action") not in act_filter:
            return None
        data = {"run": run_str, "seq": seq, "log_event": log_event, "next": act}

    elif event_name == "factory.gate.waiting":
        if kind == "external" or act.get("action") != "wait" or act == prev_next:
            return None
        if arguments.get("approver") and act.get("approver") != arguments["approver"]:
            return None
        if arguments.get("gate") and act.get("gate") != arguments["gate"]:
            return None
        data = {
            "run": run_str,
            "seq": seq,
            "gate": act["gate"],
            "stage": act["stage"],
            "at": act["at"],
            "approver": act["approver"],
            "next": act,
        }

    elif event_name == "factory.gate.resolved":
        if kind != "gate" or log_event.get("outcome") not in GATE_RESOLVED_OUTCOMES:
            return None
        if arguments.get("gate") and log_event.get("gate") != arguments["gate"]:
            return None
        data = {
            "run": run_str,
            "seq": seq,
            "gate": log_event["gate"],
            "outcome": log_event["outcome"],
            "next": act,
        }

    elif event_name == "factory.external.event":
        if kind != "external":
            return None
        if arguments.get("topic") and log_event.get("topic") != arguments["topic"]:
            return None
        if arguments.get("key") and log_event.get("key") != arguments["key"]:
            return None
        if arguments.get("status") and log_event.get("status") != arguments["status"]:
            return None
        data = {
            "run": run_str,
            "seq": seq,
            "topic": log_event["topic"],
            "status": log_event.get("status", "info"),
            "payload": log_event.get("payload", {}),
            "next": act,
        }
        if "key" in log_event:
            data["key"] = log_event["key"]

    elif event_name == "factory.barrier.ready":
        if kind != "external" or barrier_state is None or barrier_state.get("fired"):
            return None
        if log_event.get("topic") != arguments["topic"]:
            return None
        key = log_event.get("key")
        await_keys: list[str] = arguments["await_keys"]
        if not key or key not in await_keys:
            return None
        seen: dict[str, dict[str, Any]] = barrier_state.setdefault("seen", {})
        seen[key] = log_event
        fail_fast = arguments.get("fail_fast", True)
        missing = [k for k in await_keys if k not in seen]
        any_failed = any(item.get("status") == "failed" for item in seen.values())
        should_fire = (not missing) or (fail_fast and log_event.get("status") == "failed")
        if not should_fire:
            return None
        barrier_state["fired"] = True
        outcome = "failed" if any_failed else "ready"
        data = {
            "run": run_str,
            "seq": seq,
            "topic": arguments["topic"],
            "outcome": outcome,
            "results": {k: seen[k] for k in await_keys if k in seen},
            "missing": missing,
            "next": act,
        }
    else:
        return None

    event_id = f"{run_path.stem}-{_path_tag(run_path)}:{seq}:{event_name}"
    if event_name == "factory.barrier.ready":
        event_id += f":{arguments['topic']}"
    return {
        "eventId": event_id,
        "name": event_name,
        "timestamp": ts,
        "cursor": str(seq),
        "data": data,
    }


def format_channel_params(occ: dict[str, Any]) -> dict[str, Any]:
    name = _clean_token(occ["name"])
    data = occ["data"]
    meta: dict[str, str] = {
        "event": name,
        "cursor": _clean_token(occ["cursor"]),
        "event_id": _clean_token(occ["eventId"]),
    }
    if name in ("factory.run.event", "factory.action.ready"):
        nxt = data["next"]
        content = f"{name}: next: {_clean_token(action_summary(nxt), 256)}"
        meta["action"] = _clean_token(nxt.get("action", ""))
        if "stage" in nxt:
            meta["stage"] = _clean_token(nxt["stage"])
    elif name == "factory.gate.waiting":
        gate = _clean_token(data["gate"])
        stage = _clean_token(data["stage"])
        at = _clean_token(data["at"])
        approver = _clean_token(data["approver"])
        content = f"{name}: gate={gate} stage={stage} at={at} approver={approver}"
        meta["gate"] = gate
        meta["approver"] = approver
    elif name == "factory.gate.resolved":
        nxt = data["next"]
        gate = _clean_token(data["gate"])
        outcome = _clean_token(data["outcome"])
        content = f"{name}: gate={gate} outcome={outcome}; next: {_clean_token(action_summary(nxt), 256)}"
        meta["gate"] = gate
        meta["outcome"] = outcome
        meta["action"] = _clean_token(nxt.get("action", ""))
    elif name == "factory.barrier.ready":
        topic = _clean_token(data["topic"])
        outcome = _clean_token(data["outcome"])
        keys = ",".join(_clean_token(k) for k in data["results"].keys())
        content = f"{name}: topic={topic} outcome={outcome} keys={keys}"
        meta["topic"] = topic
        meta["outcome"] = outcome
    else:
        topic = _clean_token(data["topic"])
        status = _clean_token(data["status"])
        key_part = f" key={_clean_token(data['key'])}" if "key" in data else ""
        content = f"{name}: topic={topic}{key_part} status={status}"
        meta["topic"] = topic
        meta["status"] = status
    return {"content": content, "meta": meta}


# --------------------------------------------------------------------------
# MCP Events Server (lazy watcher/webhook/replay for 0 idle overhead)
# --------------------------------------------------------------------------


class Subscription:
    def __init__(
        self,
        sub_id: str,
        mode: str,
        name: str,
        arguments: dict[str, Any],
        run_path: Path,
        config_path: Path,
        last_seq: int,
        *,
        callback_url: str | None = None,
        secret: str | None = None,
        expires_at: float | None = None,
        mirror_channel: bool = False,
        barrier_state: dict[str, Any] | None = None,
    ):
        self.sub_id = sub_id
        self.mode = mode
        self.name = name
        self.arguments = arguments
        self.run_path = run_path
        self.config_path = config_path
        self.last_seq = last_seq
        self.callback_url = callback_url
        self.secret = secret
        self.expires_at = expires_at
        self.mirror_channel = mirror_channel
        self.barrier_state: dict[str, Any] = barrier_state if barrier_state is not None else {}
        # Live notifications arriving before the subscribe response + catch-up finish buffer here.
        self.ready = True
        self.pending: list[dict[str, Any]] = []

    def expired(self) -> bool:
        return self.expires_at is not None and time.monotonic() >= self.expires_at

    def dedup_key(self) -> tuple[Any, ...]:
        return (self.mode, self.name, str(self.run_path), str(self.config_path), json.dumps(self.arguments, sort_keys=True))


class FactoryEventsServer:
    def __init__(
        self,
        *,
        default_run: Path | None = None,
        default_config: Path | None = None,
        channel: bool = False,
        channel_events: list[str] | None = None,
        watch_mode: str = "auto",
        replay_mode: str = "auto",
        python_bin: str | None = None,
        writer: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.default_run = _canonical_path(default_run) if default_run else None
        self.default_config = Path(os.path.realpath(str(default_config))) if default_config else None
        self.channel = channel
        self.channel_events = channel_events
        self._watch_mode = watch_mode
        self.python_bin = python_bin or find_factory_python()
        self._replay = ReplayEngine(self.python_bin, mode=replay_mode)
        self._write_lock = threading.Lock()
        self._writer = writer or self._stdout_write

        self._state_lock = threading.Lock()
        self._next_sub_num = 0
        self._subs: dict[str, Subscription] = {}
        self._resource_subs: set[str] = set()

        # Lazy resources: 0 threads, 0 fds, 0 imports while idle.
        self._watcher: BaseWatcher | None = None
        self._webhook_q: queue.Queue[tuple[str, dict[str, Any], str] | None] | None = None
        self._webhook_thread: threading.Thread | None = None

    def _ensure_watcher(self) -> BaseWatcher:
        if self._watcher is None:
            self._watcher = make_watcher(self._on_file_changed, mode=self._watch_mode)
            self._watcher.start()
        return self._watcher

    def _ensure_webhook_worker(self) -> queue.Queue[tuple[str, dict[str, Any], str] | None]:
        if self._webhook_q is None:
            self._webhook_q = queue.Queue(maxsize=WEBHOOK_QUEUE_MAXSIZE)
            self._webhook_thread = threading.Thread(target=self._webhook_worker, name="factory-webhooks", daemon=True)
            self._webhook_thread.start()
        return self._webhook_q

    def start(self) -> None:
        if self.channel and self.default_run and self.default_config:
            self._setup_default_channel_subs(self.default_run, self.default_config)

    def stop(self) -> None:
        if self._watcher is not None:
            self._watcher.stop()
        if self._webhook_q is not None and self._webhook_thread is not None:
            self._webhook_q.put(None)
            self._webhook_thread.join(timeout=2.0)

    def _stdout_write(self, msg: dict[str, Any]) -> None:
        line = json.dumps(msg, separators=(",", ":")) + "\n"
        with self._write_lock:
            sys.stdout.write(line)
            sys.stdout.flush()

    def _send_notification(self, method: str, params: dict[str, Any]) -> None:
        self._writer({"jsonrpc": "2.0", "method": method, "params": params})

    def _webhook_worker(self) -> None:
        assert self._webhook_q is not None
        while True:
            item = self._webhook_q.get()
            if item is None:
                return
            url, occ, secret = item
            try:
                post_webhook(url, occ, secret)
            except Exception as exc:
                _log_err(f"unexpected webhook worker error: {exc}")

    def _setup_default_channel_subs(self, run_path: Path, config_path: Path) -> list[str]:
        names = [n for n in (self.channel_events or list(DEFAULT_CHANNEL_EVENTS)) if n in EVENT_NAMES and n != "factory.barrier.ready"]
        ids: list[str] = []
        for name in names:
            sub, _ = self._create_subscription(
                mode="channel",
                name=name,
                arguments={"run": str(run_path), "config": str(config_path)},
                cursor=None,
                defer_live=False,
            )
            ids.append(sub.sub_id)
        return ids

    def _validate_arguments(self, name: str, arguments: dict[str, Any]) -> None:
        if name not in EVENT_NAMES:
            raise EventsError(f"unknown event name: {name!r}")
        if not isinstance(arguments, dict):
            raise EventsError("arguments must be a JSON object")
        allowed = set(EVENT_DEFS_BY_NAME[name]["inputSchema"]["properties"])
        extra = set(arguments) - allowed
        if extra:
            raise EventsError(f"{name}: unknown argument(s): {', '.join(sorted(extra))}")
        if name == "factory.barrier.ready":
            topic = arguments.get("topic")
            await_keys = arguments.get("await_keys")
            if not isinstance(topic, str) or not EXTERNAL_ID_RE.match(topic):
                raise EventsError("factory.barrier.ready requires a valid 'topic'")
            if (
                not isinstance(await_keys, list)
                or not await_keys
                or not all(isinstance(k, str) and EXTERNAL_ID_RE.match(k) for k in await_keys)
                or len(set(await_keys)) != len(await_keys)
            ):
                raise EventsError("factory.barrier.ready requires a non-empty list of unique valid 'await_keys'")
            if "fail_fast" in arguments and not isinstance(arguments["fail_fast"], bool):
                raise EventsError("fail_fast must be a boolean")

    def _resolve_target(self, name: str, arguments: dict[str, Any]) -> tuple[Path, Path]:
        self._validate_arguments(name, arguments)
        run_arg = arguments.get("run")
        cfg_arg = arguments.get("config")
        run_path = _canonical_path(run_arg) if run_arg else self.default_run
        cfg_path = Path(os.path.realpath(str(cfg_arg))) if cfg_arg else self.default_config
        if not run_path or not cfg_path:
            raise EventsError(f"{name} requires 'run' and 'config' paths (in arguments or server flags)")
        return run_path, cfg_path

    def _advance_sub_from_trace(self, sub: Subscription, trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Advance `sub` across `trace` (handling log reset/truncation and prev_next transitions)."""
        if not trace:
            return []
        tip = int(trace[-1]["seq"])
        if tip < sub.last_seq:
            # Log was replaced or truncated: reset cursor and barrier state to recover cleanly.
            sub.last_seq = 0
            sub.barrier_state = {}
        out: list[dict[str, Any]] = []
        prev_next: dict[str, Any] | None = None
        for entry in trace:
            seq = int(entry["seq"])
            act = entry["next"]
            if seq <= sub.last_seq:
                prev_next = act
                continue
            sub.last_seq = seq
            occ = match_occurrence(
                sub.name,
                sub.arguments,
                sub.run_path,
                entry["event"],
                act,
                prev_next=prev_next,
                barrier_state=sub.barrier_state,
            )
            prev_next = act
            if occ is not None:
                out.append(occ)
        return out

    def _emit_occurrence(self, sub: Subscription, occ: dict[str, Any]) -> None:
        if sub.mode == "stream":
            self._send_notification(
                "notifications/events/occurrence",
                {"subscriptionId": sub.sub_id, "event": occ},
            )
            if sub.mirror_channel and self.channel:
                self._send_notification("notifications/claude/channel", format_channel_params(occ))
        elif sub.mode == "channel":
            self._send_notification("notifications/claude/channel", format_channel_params(occ))
        elif sub.mode == "webhook" and sub.callback_url and sub.secret:
            q = self._ensure_webhook_worker()
            try:
                q.put_nowait((sub.callback_url, occ, sub.secret))
            except queue.Full:
                _log_err(f"webhook queue full ({WEBHOOK_QUEUE_MAXSIZE}); dropping {occ['eventId']}")

    def _maybe_unwatch_path(self, path: Path) -> None:
        if self._watcher is None:
            return
        with self._state_lock:
            still_used = any(s.run_path == path for s in self._subs.values()) or (
                self.default_run == path and "factory://run/next" in self._resource_subs
            )
        if not still_used:
            self._watcher.unwatch(path)

    def _create_subscription(
        self,
        *,
        mode: str,
        name: str,
        arguments: dict[str, Any],
        cursor: Any,
        callback_url: str | None = None,
        secret: str | None = None,
        ttl_seconds: int | None = None,
        mirror_channel: bool = False,
        dedup: bool = False,
        defer_live: bool = True,
    ) -> tuple[Subscription, list[dict[str, Any]]]:
        run_path, config_path = self._resolve_target(name, arguments)
        parsed_cursor = parse_cursor(cursor)

        expires_at = None
        if mode == "webhook":
            ttl = DEFAULT_WEBHOOK_TTL if ttl_seconds is None else parse_positive_int(ttl_seconds, "ttlSeconds", maximum=MAX_WEBHOOK_TTL)
            expires_at = time.monotonic() + ttl
            self._ensure_webhook_worker()

        if dedup:
            probe_key = (mode, name, str(run_path), str(config_path), json.dumps(dict(arguments), sort_keys=True))
            with self._state_lock:
                for existing_sub in self._subs.values():
                    if existing_sub.dedup_key() == probe_key and not existing_sub.expired():
                        return existing_sub, []

        # Start watcher FIRST so no append between reading trace and watching can be missed.
        watcher = self._ensure_watcher()
        watcher.watch(run_path)

        trace = self._replay.replay_all(run_path, config_path) if run_path.is_file() else []
        tip = int(trace[-1]["seq"]) if trace else 0
        if parsed_cursor is not None and parsed_cursor > tip and tip > 0:
            raise EventsError(f"cursor {parsed_cursor} exceeds run log tip {tip}")
        start_seq = tip if parsed_cursor is None else parsed_cursor

        barrier_state: dict[str, Any] = {}
        if name == "factory.barrier.ready" and trace and start_seq > 0:
            # Always mark fired if completion occurred at or before start_seq so resuming never double-fires.
            barrier_state = seed_barrier_state(arguments, trace, start_seq, mark_fired_if_complete=True)

        with self._state_lock:
            self._next_sub_num += 1
            sub_id = f"sub-{self._next_sub_num}"
            sub = Subscription(
                sub_id=sub_id,
                mode=mode,
                name=name,
                arguments=dict(arguments),
                run_path=run_path,
                config_path=config_path,
                last_seq=start_seq,
                callback_url=callback_url,
                secret=secret,
                expires_at=expires_at,
                mirror_channel=mirror_channel,
                barrier_state=barrier_state,
            )
            sub.ready = not defer_live
            self._subs[sub_id] = sub
            catchup = self._advance_sub_from_trace(sub, trace) if parsed_cursor is not None else []
        return sub, catchup

    def _finish_post_emit(self, post_emit: list[tuple[Subscription, list[dict[str, Any]]]]) -> None:
        """Emit catch-up occurrences, re-check for appends during subscribe, and drain pending strictly in order."""
        checked_paths: set[Path] = set()
        for sub, catchup in post_emit:
            for occ in catchup:
                self._emit_occurrence(sub, occ)
            if sub.run_path not in checked_paths:
                checked_paths.add(sub.run_path)
                self._on_file_changed(sub.run_path)
            while True:
                with self._state_lock:
                    if not sub.pending:
                        sub.ready = True
                        break
                    buffered = list(sub.pending)
                    sub.pending.clear()
                for occ in buffered:
                    self._emit_occurrence(sub, occ)

    def _on_file_changed(self, path: Path) -> bool:
        expired_paths: set[Path] = set()
        with self._state_lock:
            expired_ids = [sid for sid, s in self._subs.items() if s.expired()]
            for sid in expired_ids:
                expired_paths.add(self._subs.pop(sid).run_path)
            matching = [s for s in self._subs.values() if s.run_path == path]
            notify_resource = self.default_run == path and "factory://run/next" in self._resource_subs
        for ep in expired_paths:
            self._maybe_unwatch_path(ep)

        # Replay outside _state_lock so stdin requests are never blocked.
        traces_by_cfg: dict[Path, list[dict[str, Any]]] = {}
        any_failed = False
        for sub in matching:
            if sub.config_path not in traces_by_cfg:
                try:
                    traces_by_cfg[sub.config_path] = self._replay.replay_all(path, sub.config_path)
                except Exception as exc:
                    _log_err(f"replay failed for {path}: {exc}")
                    traces_by_cfg[sub.config_path] = []
                    any_failed = True

        to_deliver: list[tuple[Subscription, dict[str, Any]]] = []
        with self._state_lock:
            for sub in matching:
                if sub.sub_id not in self._subs:
                    continue
                trace = traces_by_cfg.get(sub.config_path)
                if not trace:
                    continue
                try:
                    occs = self._advance_sub_from_trace(sub, trace)
                except Exception as exc:
                    _log_err(f"matching failed for {sub.sub_id}: {exc}")
                    any_failed = True
                    continue
                for occ in occs:
                    if sub.ready:
                        to_deliver.append((sub, occ))
                    else:
                        sub.pending.append(occ)

        for sub, occ in to_deliver:
            self._emit_occurrence(sub, occ)
        if notify_resource:
            self._send_notification("notifications/resources/updated", {"uri": "factory://run/next"})
        return not any_failed

    # ------------------------------------------------------------------
    # JSON-RPC dispatch
    # ------------------------------------------------------------------

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if msg_id is None:
            return None

        try:
            result, post_emit, list_changed = self._dispatch(method, params)
            resp = {"jsonrpc": "2.0", "id": msg_id, "result": result}
            if post_emit or list_changed:
                self._writer(resp)
                if list_changed:
                    self._send_notification("notifications/resources/list_changed", {})
                if post_emit:
                    self._finish_post_emit(post_emit)
                return None
            return resp
        except EventsError as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": exc.code, "message": str(exc)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32603, "message": str(exc)}}

    def _dispatch(
        self, method: Any, params: dict[str, Any]
    ) -> tuple[dict[str, Any], list[tuple[Subscription, list[dict[str, Any]]]], bool]:
        if method == "initialize":
            client_ver = params.get("protocolVersion") or PROTOCOL_VERSION
            caps: dict[str, Any] = {
                "tools": {},
                "resources": {"subscribe": True, "listChanged": True},
                "extensions": {
                    EXTENSION_ID: {
                        "deliveryModes": ["stream", "poll", "webhook"],
                    }
                },
            }
            if self.channel:
                caps["experimental"] = {"claude/channel": {}}
            return {
                "protocolVersion": client_ver,
                "capabilities": caps,
                "serverInfo": {"name": SERVER_NAME, "version": plugin_version()},
            }, [], False

        if method == "ping":
            return {}, [], False

        if method == "events/list":
            return {"events": EVENT_DEFINITIONS}, [], False

        if method == "events/stream":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            cursor = params.get("cursor", None)
            mirror_channel = bool(params.get("channel", False))
            sub, catchup = self._create_subscription(
                mode="stream",
                name=name,
                arguments=arguments,
                cursor=cursor,
                mirror_channel=mirror_channel,
            )
            return {
                "subscriptionId": sub.sub_id,
                "cursor": str(sub.last_seq),
            }, [(sub, catchup)], False

        if method == "events/subscribe":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            cursor = params.get("cursor", None)
            callback_url = validate_callback_url(params.get("callbackUrl"))
            raw_secret = params.get("secret")
            if raw_secret is not None and not isinstance(raw_secret, str):
                raise EventsError("secret must be a string")
            secret = raw_secret if raw_secret else secrets.token_hex(32)
            ttl_seconds = params.get("ttlSeconds")
            sub, catchup = self._create_subscription(
                mode="webhook",
                name=name,
                arguments=arguments,
                cursor=cursor,
                callback_url=callback_url,
                secret=secret,
                ttl_seconds=ttl_seconds,
            )
            ttl_out = DEFAULT_WEBHOOK_TTL if ttl_seconds is None else int(ttl_seconds)
            return {
                "subscriptionId": sub.sub_id,
                "cursor": str(sub.last_seq),
                "ttlSeconds": ttl_out,
                "secret": secret,
            }, [(sub, catchup)], False

        if method == "events/unsubscribe":
            sub_id = params.get("subscriptionId")
            if not isinstance(sub_id, str) or not sub_id:
                raise EventsError("subscriptionId must be a non-empty string")
            with self._state_lock:
                removed = self._subs.pop(sub_id, None)
            if removed is not None:
                self._maybe_unwatch_path(removed.run_path)
            return {"unsubscribed": removed is not None}, [], False

        if method == "events/poll":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            cursor = params.get("cursor", "0")
            limit = parse_positive_int(params.get("limit", 100), "limit", maximum=10000)
            run_path, config_path = self._resolve_target(name, arguments)
            start_seq = parse_cursor(cursor)
            trace = self._replay.replay_all(run_path, config_path)
            tip = int(trace[-1]["seq"]) if trace else 0
            if start_seq is None:
                return {"events": [], "cursor": str(tip), "hasMore": False}, [], False
            if start_seq > tip and tip > 0:
                raise EventsError(f"cursor {start_seq} exceeds run log tip {tip}")
            barrier_state = (
                seed_barrier_state(arguments, trace, start_seq, mark_fired_if_complete=True)
                if name == "factory.barrier.ready" and start_seq > 0
                else {}
            )
            temp_sub = Subscription(
                "poll", "poll", name, arguments, run_path, config_path, start_seq, barrier_state=barrier_state
            )
            all_occ = self._advance_sub_from_trace(temp_sub, trace)
            has_more = len(all_occ) > limit
            page = all_occ[:limit]
            out_cursor = page[-1]["cursor"] if page else str(temp_sub.last_seq)
            return {"events": page, "cursor": out_cursor, "hasMore": has_more}, [], False

        if method == "resources/list":
            resources = []
            if self.default_run and self.default_config:
                resources.append(
                    {
                        "uri": "factory://run/next",
                        "name": "Factory Next Action",
                        "description": "Live computed `factory next --json` action for the active run log.",
                        "mimeType": "application/json",
                    }
                )
            return {"resources": resources}, [], False

        if method == "resources/read":
            uri = params.get("uri")
            if uri != "factory://run/next" or not (self.default_run and self.default_config):
                raise EventsError(f"unknown resource: {uri!r}")
            trace = self._replay.replay_all(self.default_run, self.default_config)
            body = {"seq": 0, "next": None} if not trace else {"seq": trace[-1]["seq"], "next": trace[-1]["next"]}
            return {
                "contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(body)}]
            }, [], False

        if method == "resources/subscribe":
            uri = params.get("uri")
            if uri != "factory://run/next" or not (self.default_run and self.default_config):
                raise EventsError(f"unknown resource: {uri!r}")
            with self._state_lock:
                self._resource_subs.add(uri)
            self._ensure_watcher().watch(self.default_run)
            return {}, [], False

        if method == "resources/unsubscribe":
            uri = params.get("uri")
            with self._state_lock:
                self._resource_subs.discard(str(uri))
            if self.default_run is not None:
                self._maybe_unwatch_path(self.default_run)
            return {}, [], False

        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": "factory_events_watch",
                        "description": "Attach a factory run log (<run>.jsonl) to receive zero-poll push notifications (channel or stream) for its transitions, gates, external signals, or a fan-in barrier.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["run", "config"],
                            "properties": {
                                "run": {"type": "string"},
                                "config": {"type": "string"},
                                "name": {"enum": sorted(EVENT_NAMES)},
                                "arguments": {"type": "object"},
                                "cursor": {"type": ["string", "null"]},
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "factory_events_unwatch",
                        "description": "Cancel an active watch subscription by subscriptionId.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["subscriptionId"],
                            "properties": {"subscriptionId": {"type": "string", "minLength": 1}},
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "factory_events_emit",
                        "description": "Record an external async event (e.g. slice.done, ci.check, pr.review) into a run log via `bin/factory next record --external`.",
                        "inputSchema": {
                            "type": "object",
                            "required": ["topic"],
                            "properties": {
                                "run": {"type": "string"},
                                "config": {"type": "string"},
                                "topic": {"type": "string", "minLength": 1},
                                "key": {"type": "string"},
                                "status": {"enum": list(EXTERNAL_STATUSES)},
                                "payload": {"type": "object"},
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "factory_events_status",
                        "description": "Inspect the watcher state, replay mode, dependency health, cursors, and active subscriptions.",
                        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                    },
                    {
                        "name": "factory_events_trace",
                        "description": "Build a structured multi-lane timeline trace (lanes, spans, handoff edges, idle gaps, waits, failures) for a run log, and optionally write an interactive HTML Run Debugger.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "run": {"type": "string", "minLength": 1},
                                "config": {"type": "string", "minLength": 1},
                                "telemetry": {"type": "string", "minLength": 1},
                                "links": {"type": "string", "minLength": 1},
                                "html": {"type": "string", "minLength": 1},
                            },
                            "additionalProperties": False,
                        },
                    },
                ]
            }, [], False

        if method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments") or {}
            if not isinstance(targs, dict):
                raise EventsError("tool arguments must be an object")
            post_emit: list[tuple[Subscription, list[dict[str, Any]]]] = []
            list_changed = False
            if tname == "factory_events_watch":
                allowed = {"run", "config", "name", "arguments", "cursor"}
                extra = set(targs) - allowed
                if extra:
                    raise EventsError(f"factory_events_watch: unknown argument(s): {', '.join(sorted(extra))}")
                run_arg = targs.get("run")
                cfg_arg = targs.get("config")
                if not run_arg or not cfg_arg:
                    raise EventsError("factory_events_watch requires 'run' and 'config'")
                ev_name = targs.get("name")
                extra_args = dict(targs.get("arguments") or {})
                extra_args["run"] = run_arg
                extra_args["config"] = cfg_arg
                cursor = targs.get("cursor", None)
                sub_mode = "channel" if self.channel else "stream"
                if self.default_run is None or self.default_config is None:
                    self.default_run = _canonical_path(run_arg)
                    self.default_config = Path(os.path.realpath(str(cfg_arg)))
                    list_changed = True
                if ev_name:
                    sub, catchup = self._create_subscription(
                        mode=sub_mode, name=ev_name, arguments=extra_args, cursor=cursor, dedup=True
                    )
                    post_emit.append((sub, catchup))
                    payload: dict[str, Any] = {
                        "subscriptionIds": [sub.sub_id],
                        "mode": sub_mode,
                        "cursor": str(sub.last_seq),
                    }
                else:
                    sub_ids: list[str] = []
                    last_c = "0"
                    for n in self.channel_events or list(DEFAULT_CHANNEL_EVENTS):
                        if n == "factory.barrier.ready":
                            continue
                        sub, catchup = self._create_subscription(
                            mode=sub_mode, name=n, arguments=extra_args, cursor=cursor, dedup=True
                        )
                        sub_ids.append(sub.sub_id)
                        last_c = str(sub.last_seq)
                        post_emit.append((sub, catchup))
                    payload = {"subscriptionIds": sub_ids, "mode": sub_mode, "cursor": last_c}
            elif tname == "factory_events_unwatch":
                sub_id = targs.get("subscriptionId")
                if not isinstance(sub_id, str) or not sub_id:
                    raise EventsError("subscriptionId must be a non-empty string")
                with self._state_lock:
                    removed = self._subs.pop(sub_id, None)
                if removed is not None:
                    self._maybe_unwatch_path(removed.run_path)
                payload = {"unsubscribed": removed is not None}
            elif tname == "factory_events_emit":
                allowed = {"run", "config", "topic", "key", "status", "payload"}
                extra = set(targs) - allowed
                if extra:
                    raise EventsError(f"factory_events_emit: unknown argument(s): {', '.join(sorted(extra))}")
                run_arg = targs.get("run")
                cfg_arg = targs.get("config")
                run_path = _canonical_path(run_arg) if run_arg else self.default_run
                cfg_path = Path(os.path.realpath(str(cfg_arg))) if cfg_arg else self.default_config
                if not run_path or not cfg_path:
                    raise EventsError("factory_events_emit requires 'run' and 'config' (or server flags)")
                payload = record_external_via_cli(
                    self.python_bin,
                    run_path,
                    cfg_path,
                    targs.get("topic", ""),
                    key=targs.get("key"),
                    status=targs.get("status", "info"),
                    payload=targs.get("payload"),
                )
            elif tname == "factory_events_status":
                with self._state_lock:
                    subs = [
                        {
                            "subscriptionId": s.sub_id,
                            "mode": s.mode,
                            "name": s.name,
                            "cursor": str(s.last_seq),
                            "run": str(s.run_path),
                        }
                        for s in self._subs.values()
                    ]
                payload = {
                    "watcherStarted": self._watcher is not None,
                    "watchBackend": self._watcher.backend if self._watcher is not None else "idle",
                    "replayMode": self._replay.mode,
                    "depsAvailable": self._replay.deps_available(),
                    "lastError": self._replay.last_error,
                    "channelEnabled": self.channel,
                    "subscriptions": subs,
                }
            elif tname == "factory_events_trace":
                allowed = {"run", "config", "telemetry", "links", "html"}
                extra = set(targs) - allowed
                if extra:
                    raise EventsError(f"factory_events_trace: unknown argument(s): {', '.join(sorted(extra))}")
                run_arg = targs.get("run")
                cfg_arg = targs.get("config")
                run_path = _canonical_path(run_arg) if run_arg else self.default_run
                if not run_path:
                    raise EventsError("factory_events_trace requires 'run' (or server --run flag)")
                cfg_path = Path(os.path.realpath(str(cfg_arg))) if cfg_arg else self.default_config
                tele_path = Path(os.path.realpath(str(targs["telemetry"]))) if targs.get("telemetry") else None
                links_path = Path(os.path.realpath(str(targs["links"]))) if targs.get("links") else None
                html_path = Path(str(targs["html"])).expanduser() if targs.get("html") else None
                payload = trace_run_via_cli(
                    self.python_bin,
                    run_path,
                    config_path=cfg_path,
                    telemetry_path=tele_path,
                    links_path=links_path,
                    html_path=html_path,
                )
            else:
                raise EventsError(f"unknown tool: {tname!r}")
            return {"content": [{"type": "text", "text": json.dumps(payload)}]}, post_emit, list_changed

        raise EventsError(f"method not found: {method!r}", code=-32601)

    def serve_stdio(self) -> int:
        self.start()
        try:
            for line in sys.stdin:
                text = line.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except ValueError as exc:
                    self._writer({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}})
                    continue
                if not isinstance(msg, dict):
                    self._writer({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "request must be an object"}})
                    continue
                resp = self.handle_message(msg)
                if resp is not None:
                    self._writer(resp)
        finally:
            self.stop()
        return 0


# --------------------------------------------------------------------------
# External event producers: `exec` (command/slice wrapper) & `webhook-listen`
# --------------------------------------------------------------------------


def _truncate_utf8_tail(text: str, max_bytes: int = 4096) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    return raw[-max_bytes:].decode("utf-8", errors="ignore")


def cmd_exec(args: argparse.Namespace) -> int:
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise EventsError("exec requires a command after --")
    if not EXTERNAL_ID_RE.match(args.topic):
        raise EventsError("--topic must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    if args.key is not None and not EXTERNAL_ID_RE.match(args.key):
        raise EventsError("--key must match ^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")

    tail_lines = max(0, int(args.tail_lines))
    tail_buf: collections.deque[str] = collections.deque(maxlen=tail_lines or None)
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        duration_s = round(time.monotonic() - t0, 3)
        rc = 127
        payload: dict[str, Any] = {"exit_code": rc, "duration_s": duration_s, "tail": _truncate_utf8_tail(str(exc))}
        try:
            record_external_via_cli(
                find_factory_python(), Path(args.run), Path(args.config), args.topic,
                key=args.key, status="failed", payload=payload,
            )
        except EventsError as rec_exc:
            _log_err(f"exec recorded failed: {rec_exc}")
        return rc

    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        if tail_lines > 0:
            tail_buf.append(line.rstrip("\r\n"))
    proc.stdout.close()
    rc = proc.wait()
    duration_s = round(time.monotonic() - t0, 3)

    tail = _truncate_utf8_tail("\n".join(tail_buf)) if tail_lines > 0 else ""
    status = "passed" if rc == 0 else "failed"
    payload = {"exit_code": rc, "duration_s": duration_s}
    if tail:
        payload["tail"] = tail
    try:
        record_external_via_cli(
            find_factory_python(),
            Path(args.run),
            Path(args.config),
            args.topic,
            key=args.key,
            status=status,
            payload=payload,
        )
    except EventsError as rec_exc:
        _log_err(f"exec failed to record external event: {rec_exc}")
    # Always preserve the child command's exit code (128+sig on signal death).
    return (128 - rc) if rc < 0 else rc


def translate_webhook_payload(headers: dict[str, str], body: dict[str, Any]) -> tuple[str, str | None, str, dict[str, Any]] | None:
    """Translate a GitHub webhook or generic JSON webhook into (topic, key, status, payload), or None to ignore."""
    gh_event = headers.get("x-github-event", "").strip().lower()
    if gh_event:
        if gh_event == "check_run":
            if body.get("action") != "completed":
                return None
            cr = body.get("check_run") or {}
            conclusion = str(cr.get("conclusion") or "").lower()
            status = "passed" if conclusion in ("success", "neutral", "skipped") else "failed"
            key = sanitize_slug(cr.get("name") or "check", "check")
            return "ci.check", key, status, {"conclusion": conclusion, "html_url": str(cr.get("html_url") or "")}

        if gh_event == "check_suite":
            if body.get("action") != "completed":
                return None
            cs = body.get("check_suite") or {}
            conclusion = str(cs.get("conclusion") or "").lower()
            status = "passed" if conclusion in ("success", "neutral", "skipped") else "failed"
            key = sanitize_slug(cs.get("head_branch") or "suite", "suite")
            return "ci.suite", key, status, {"conclusion": conclusion, "head_sha": str(cs.get("head_sha") or "")}

        if gh_event == "pull_request_review":
            if body.get("action") != "submitted":
                return None
            rev = body.get("review") or {}
            pr = body.get("pull_request") or {}
            state = str(rev.get("state") or "").lower()
            status = "passed" if state == "approved" else ("failed" if state == "changes_requested" else "info")
            key = sanitize_slug(f"pr-{pr.get('number', 'unknown')}", "pr")
            return "pr.review", key, status, {"state": state, "number": pr.get("number")}

        if gh_event == "status":
            state = str(body.get("state") or "").lower()
            if state not in ("success", "failure", "error"):
                return None
            status = "passed" if state == "success" else "failed"
            key = sanitize_slug(body.get("context") or "status", "status")
            return "ci.status", key, status, {"state": state, "sha": str(body.get("sha") or "")}

        # Unhandled GitHub events (ping, push, etc.) are acknowledged cleanly with 202.
        return None

    # Generic JSON webhook: {"topic": "...", "key": "...", "status": "...", "payload": {...}}
    topic = body.get("topic")
    if not isinstance(topic, str) or not EXTERNAL_ID_RE.match(topic):
        raise EventsError("generic webhook requires valid 'topic'")
    key = body.get("key")
    if key is not None and (not isinstance(key, str) or not EXTERNAL_ID_RE.match(key)):
        raise EventsError("generic webhook 'key' must be a valid slug")
    status = str(body.get("status") or "info")
    if status not in EXTERNAL_STATUSES:
        raise EventsError(f"generic webhook 'status' must be one of {', '.join(EXTERNAL_STATUSES)}")
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    return topic, key, status, payload


def verify_inbound_signature(headers: dict[str, str], raw_body: bytes, secret: str) -> bool:
    sig_hdr = headers.get("x-hub-signature-256") or headers.get("x-factory-signature-256") or ""
    if not sig_hdr.startswith("sha256="):
        return False
    expected = ("sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()).encode("ascii")
    return hmac.compare_digest(sig_hdr.encode("utf-8", errors="replace"), expected)


def build_webhook_ingress_server(
    run_path: Path,
    config_path: Path,
    *,
    bind_host: str = "127.0.0.1",
    bind_port: int = 0,
    secret: str,
    python_bin: str,
) -> http.server.ThreadingHTTPServer:
    class IngressHandler(http.server.BaseHTTPRequestHandler):
        def setup(self) -> None:
            self.request.settimeout(WEBHOOK_INGRESS_TIMEOUT)
            super().setup()

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400, "invalid content-length")
                return
            if length <= 0:
                self.send_error(400, "empty body")
                return
            if length > WEBHOOK_INGRESS_MAX_BYTES:
                self.send_error(413, "payload too large")
                return
            try:
                raw = self.rfile.read(length)
            except OSError:
                self.send_error(408, "request timeout")
                return
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            if not verify_inbound_signature(hdrs, raw, secret):
                self.send_error(401, "invalid signature")
                return
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.send_error(400, "invalid json")
                return
            if not isinstance(body, dict):
                self.send_error(400, "json object expected")
                return
            try:
                translated = translate_webhook_payload(hdrs, body)
            except EventsError as exc:
                self.send_error(400, str(exc))
                return
            if translated is None:
                resp_body = json.dumps({"ignored": True}).encode("utf-8")
                self.send_response(202)
            else:
                topic, key, status, payload = translated
                try:
                    rec = record_external_via_cli(
                        python_bin, run_path, config_path, topic, key=key, status=status, payload=payload
                    )
                except Exception as exc:
                    _log_err(f"webhook-listen record failed: {exc}")
                    self.send_error(500, "failed to record event")
                    return
                resp_body = json.dumps(rec).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return http.server.ThreadingHTTPServer((bind_host, bind_port), IngressHandler)


def cmd_webhook_listen(args: argparse.Namespace) -> int:
    host, sep, port_str = args.bind.rpartition(":")
    if not sep:
        raise EventsError("--bind expects HOST:PORT (e.g. 127.0.0.1:0)")
    host = host.strip("[]")
    if not args.allow_non_loopback and host not in ("127.0.0.1", "localhost", "::1"):
        raise EventsError(f"refusing non-loopback bind {host!r} without --allow-non-loopback")
    try:
        port = int(port_str)
    except ValueError as exc:
        raise EventsError(f"invalid port in --bind: {port_str!r}") from exc

    if args.secret_env:
        secret = os.environ.get(args.secret_env, "")
        if not secret:
            raise EventsError(f"environment variable {args.secret_env!r} is unset or empty")
    else:
        secret = secrets.token_hex(32)

    srv = build_webhook_ingress_server(
        Path(args.run),
        Path(args.config),
        bind_host=host,
        bind_port=port,
        secret=secret,
        python_bin=args.python or find_factory_python(),
    )
    actual_port = srv.server_address[1]
    url_host = f"[{host}]" if ":" in host else host
    ready = {"url": f"http://{url_host}:{actual_port}/", "host": host, "port": actual_port}
    if not args.secret_env:
        ready["secret"] = secret
    sys.stdout.write(json.dumps(ready) + "\n")
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="factory-events", description="Zero-poll MCP Events server & producers for factory runs.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="Run the MCP Events JSON-RPC server over stdio.")
    serve.add_argument("--run", help="Default run log JSONL path (<run>.jsonl).")
    serve.add_argument("--config", help="Default pinned factory.yml path.")
    serve.add_argument("--channel", action="store_true", help="Enable notifications/claude/channel push frames.")
    serve.add_argument("--channel-events", help="Comma-separated event names to auto-stream in --channel mode.")
    serve.add_argument("--watch-mode", choices=("auto", "kqueue", "inotify", "poll"), default="auto")
    serve.add_argument("--replay-mode", choices=("auto", "inprocess", "subprocess"), default="auto")
    serve.add_argument("--python", help="Python interpreter with PyYAML + jsonschema for bin/factory.")

    emit = sub.add_parser("emit", help="Append an `external` event to <run>.jsonl via `bin/factory next record`.")
    emit.add_argument("--run", required=True, help="Path to the run log JSONL file (<run>.jsonl).")
    emit.add_argument("--config", required=True, help="Path to the pinned factory.yml.")
    emit.add_argument("--topic", required=True, help="Event topic slug (e.g. slice.done, ci.check, pr.review).")
    emit.add_argument("--key", help="Optional item key slug within the topic (e.g. slice-1).")
    emit.add_argument("--status", choices=EXTERNAL_STATUSES, default="info")
    emit.add_argument("--data", default="{}", help="JSON object payload.")

    ex = sub.add_parser("exec", help="Run a command and record its pass/fail outcome as an `external` event.")
    ex.add_argument("--run", required=True, help="Path to the run log JSONL file (<run>.jsonl).")
    ex.add_argument("--config", required=True, help="Path to the pinned factory.yml.")
    ex.add_argument("--topic", required=True, help="Event topic slug (e.g. slice.done, verify.tests).")
    ex.add_argument("--key", help="Optional item key slug within the topic (e.g. slice-1).")
    ex.add_argument("--tail-lines", type=int, default=20, help="Lines of output tail to include in payload (default: 20).")
    ex.add_argument("command", nargs=argparse.REMAINDER, help="Command to run (preceded by --).")

    wh = sub.add_parser("webhook-listen", help="Listen on loopback HTTP for signed GitHub or generic JSON webhooks and record them as `external` events.")
    wh.add_argument("--run", required=True, help="Path to the run log JSONL file (<run>.jsonl).")
    wh.add_argument("--config", required=True, help="Path to the pinned factory.yml.")
    wh.add_argument("--bind", default="127.0.0.1:0", help="HOST:PORT to bind (default: 127.0.0.1:0).")
    wh.add_argument("--secret-env", help="Environment variable holding the HMAC-SHA256 webhook secret (if omitted, one is generated).")
    wh.add_argument("--allow-non-loopback", action="store_true", help="Allow binding on a non-loopback address.")
    wh.add_argument("--python", help="Python interpreter with PyYAML + jsonschema for bin/factory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.cmd == "emit":
            try:
                payload = json.loads(args.data)
            except ValueError as exc:
                raise EventsError(f"--data is not valid JSON: {exc}") from exc
            ev = record_external_via_cli(
                find_factory_python(),
                Path(args.run),
                Path(args.config),
                args.topic,
                key=args.key,
                status=args.status,
                payload=payload,
            )
            sys.stdout.write(json.dumps(ev) + "\n")
            return 0

        if args.cmd == "exec":
            return cmd_exec(args)

        if args.cmd == "webhook-listen":
            return cmd_webhook_listen(args)

        channel_events = [s.strip() for s in args.channel_events.split(",") if s.strip()] if args.channel_events else None
        server = FactoryEventsServer(
            default_run=Path(args.run) if args.run else None,
            default_config=Path(args.config) if args.config else None,
            channel=args.channel,
            channel_events=channel_events,
            watch_mode=args.watch_mode,
            replay_mode=args.replay_mode,
            python_bin=args.python,
        )
        return server.serve_stdio()
    except EventsError as exc:
        sys.stderr.write(f"factory-events: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
