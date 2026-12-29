"""Self-contained HTML Swimlane Run Debugger writer for `factory trace --html`."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from .common import FactoryError

_TEMPLATE_PATH = Path(__file__).resolve().parent / "trace_report.html"


def write_trace_html(dest: str, payload: dict) -> None:
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    safe_json = json.dumps(payload).replace("</", "<\\/")
    html = template.replace("__TRACE_DATA_JSON__", safe_json)
    if dest == "-":
        sys.stdout.write(html)
        return
    p = Path(dest)
    try:
        if p.exists() and p.is_dir():
            raise FactoryError(f"--html {dest}: is a directory")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(html, encoding="utf-8")
    except OSError as exc:
        raise FactoryError(f"--html {dest}: cannot write file: {exc}") from exc
