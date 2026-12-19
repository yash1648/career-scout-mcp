"""Dedicated subprocess worker for thread-affine Scrapling StealthySession."""

from __future__ import annotations

import json
import signal
import sys
from contextlib import suppress
from typing import Any


def _extract_html(page: Any) -> str:
    for attr in ("html_content", "text", "body"):
        val = getattr(page, attr, None)
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="replace")
        if isinstance(val, str) and val:
            return val
    return ""


def _extract_text(page: Any) -> str:
    get_text = getattr(page, "get_all_text", None)
    if callable(get_text):
        val = get_text()
        return val if isinstance(val, str) else str(val)
    return str(page)


def main() -> int:
    from scrapling.fetchers import StealthySession

    session: Any = None
    running = True

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal running
        running = False
        if session is not None:
            with suppress(Exception):
                session.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sigterm)

    for raw_line in sys.stdin:
        if not running:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = req.get("cmd")
            if cmd == "init":
                if session is None:
                    cfg = req.get("config") or {}
                    session = StealthySession(**cfg)
                    session.start()
                resp: dict[str, Any] = {"ok": True}
            elif cmd == "fetch":
                if session is None:
                    raise RuntimeError("Worker session not initialized")
                url = str(req["url"])
                kwargs = req.get("kwargs") or {}
                page = session.fetch(url, **kwargs)
                resp = {
                    "ok": True,
                    "status": int(getattr(page, "status", 0)),
                    "html": _extract_html(page),
                    "text": _extract_text(page),
                }
            elif cmd == "close":
                if session is not None:
                    try:
                        session.close()
                    finally:
                        session = None
                sys.stdout.write(json.dumps({"ok": True}) + "\n")
                sys.stdout.flush()
                return 0
            else:
                resp = {
                    "ok": False,
                    "error_type": "ValueError",
                    "error": f"Unknown command: {cmd!r}",
                }
        except Exception as exc:  # noqa: BLE001  # serialize worker errors to parent
            resp = {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }

        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()

    if session is not None:
        with suppress(Exception):
            session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
