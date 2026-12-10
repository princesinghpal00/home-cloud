"""Hub logging: logs\\hub.log, 2 MB x 3, UTF-8, with a secret-masking filter on every record."""
from __future__ import annotations

import logging
import logging.handlers
import re
import sys
import threading
from pathlib import Path

from .state import tail_lines

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"
_SECRET_RE = re.compile(r"(?i)(api[-_]?key|password|passwd|token|secret|authorization)"
                        r"([\"']?\s*[:=]\s*[\"']?)(?:bearer\s+)?([^\s\"',;}]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")

_secrets: set = set()
_secrets_lock = threading.Lock()


def add_secret(value: str) -> None:
    """Exact values (Syncthing API key, GUI password) that must never reach the log."""
    if value and len(value) >= 6:
        with _secrets_lock:
            _secrets.add(value)


def mask(text: str) -> str:
    with _secrets_lock:
        values = list(_secrets)
    for v in values:
        if v in text:
            text = text.replace(v, "***")
    text = _SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)}***", text)


class SecretFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:                       # bad format args: keep the raw message
            msg = str(record.msg)
        masked = mask(msg)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = mask(record.exc_text)
        record.msg, record.args = masked, None
        return True


class _SafeRotatingHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that never raises out of emit() when Windows refuses the rename (file held open)."""

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            if self.stream is None:
                self.stream = self._open()

    def handleError(self, record):
        pass


_configured: dict = {}


def setup(log_file, to_stderr: bool = False, level=logging.INFO) -> logging.Logger:
    """Configure the "hub" logger once per log file. Returns it."""
    logger = logging.getLogger("hub")
    key = str(Path(log_file).resolve())
    if _configured.get("file") == key and _configured.get("stderr") == to_stderr:
        return logger
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(FORMAT, DATEFMT)
    flt = SecretFilter()
    fh = _SafeRotatingHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8", delay=True)
    fh.setFormatter(fmt)
    fh.addFilter(flt)
    logger.addHandler(fh)
    if to_stderr and sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        sh.addFilter(flt)
        logger.addHandler(sh)
    logger.setLevel(level)
    logger.propagate = False
    _configured.update(file=key, stderr=to_stderr)
    return logger


def close() -> None:
    logger = logging.getLogger("hub")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    _configured.clear()


def tail(path, lines: int = 200, max_bytes: int = 2_000_000) -> list:
    return tail_lines(path, lines, max_bytes)
