#!/usr/bin/env python3
"""Bridge file logging: rotating, private (0600) log files.

Extracted from bridge.py so bridge.py stays under its line cap
(scripts/agent_text_check.py). Text format is the default so
`tail logs/bridge_debug.log` keeps working; JSON is opt-in via
ZS_BRIDGE_LOG_JSON=1. stdlib only.
"""

import json
import logging
import logging.handlers
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


class _JsonLogFormatter(logging.Formatter):
    """One JSON object per line ({ts, level, message}) for log tail parsing."""

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003 - stdlib name
        return json.dumps(
            {
                "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                "level": record.levelname,
                "message": record.getMessage(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )


def _chmod_private_logs(log_path: Path) -> None:
    # Tool output is tailed back to clients; the live log and its rotated
    # backups must not be world-readable.
    candidates = [log_path] + [
        log_path.with_name(f"{log_path.name}.{i}") for i in range(1, LOG_BACKUP_COUNT + 1)
    ]
    for path in candidates:
        try:
            path.chmod(0o600)
        except OSError:
            pass


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Rotating file handler that keeps rotated backups at mode 0600."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._log_path = Path(self.baseFilename)

    def doRollover(self) -> None:  # noqa: N802 - stdlib name
        super().doRollover()
        _chmod_private_logs(self._log_path)


def configure_logging(log_path: Path) -> logging.Handler:
    """Attach one rotating private handler to the root logger (idempotent)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if os.environ.get("ZS_BRIDGE_LOG_JSON", "").lower() in ("1", "true", "yes"):
        formatter: logging.Formatter = _JsonLogFormatter()
    else:
        formatter = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in root.handlers:
        if isinstance(handler, _PrivateRotatingFileHandler) and handler.baseFilename == str(log_path):
            _chmod_private_logs(log_path)
            return handler
    handler = _PrivateRotatingFileHandler(
        str(log_path),
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(formatter)
    root.addHandler(handler)
    _chmod_private_logs(log_path)
    return handler
