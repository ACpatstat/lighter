"""Rotating file logging for Lighter.

lighter.log is written ONLY through a RotatingFileHandler (1 MB x 2 backups),
so Windows can rename it during rotation. Under pythonw.exe sys.stdout and
sys.stderr are None; they are pointed at a stream that forwards lines into the
logging system (never at an open handle on lighter.log, which would block the
rename on Windows). The launch scripts do not redirect stdout to lighter.log.
"""

from __future__ import annotations

import logging
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = PROJECT_ROOT / "lighter.log"
MAX_BYTES = 1_000_000
BACKUP_COUNT = 2
HANDLER_NAME = "lighter-rotating-file"

_configured = False
_lock = threading.Lock()


class RotatingLogHandler(RotatingFileHandler):
    """RotatingFileHandler that never raises if Windows refuses a rename."""

    def doRollover(self) -> None:  # noqa: N802 (stdlib name)
        try:
            super().doRollover()
        except OSError:
            # Keep appending to the current file; try again at the next rollover.
            if self.stream is None:
                try:
                    self.stream = self._open()
                except OSError:
                    pass


class LoggingStream:
    """File-like object that forwards complete lines to a logger."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, logger: logging.Logger, level: int) -> None:
        self._logger = logger
        self._level = level
        self._buf = ""
        self._local = threading.local()

    def write(self, data) -> int:  # type: ignore[no-untyped-def]
        if data is None:
            return 0
        if isinstance(data, bytes):
            data = data.decode("utf-8", "replace")
        text = str(data)
        if getattr(self._local, "busy", False):
            return len(text)
        self._local.busy = True
        try:
            self._buf += text
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line = line.rstrip("\r")
                if line.strip():
                    self._logger.log(self._level, line)
        except Exception:
            pass
        finally:
            self._local.busy = False
        return len(text)

    def writelines(self, lines) -> None:  # type: ignore[no-untyped-def]
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        buf, self._buf = self._buf, ""
        if buf.strip() and not getattr(self._local, "busy", False):
            self._local.busy = True
            try:
                self._logger.log(self._level, buf.rstrip())
            finally:
                self._local.busy = False

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("LoggingStream has no file descriptor")

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def close(self) -> None:
        self.flush()

    @property
    def closed(self) -> bool:
        return False


def get_file_handler() -> Optional[RotatingFileHandler]:
    for h in logging.getLogger().handlers:
        if getattr(h, "name", None) == HANDLER_NAME:
            return h  # type: ignore[return-value]
    return None


def setup_logging(log_path: Optional[Path] = None, max_bytes: int = MAX_BYTES,
                  backup_count: int = BACKUP_COUNT, level: int = logging.INFO) -> RotatingFileHandler:
    """Install the rotating lighter.log handler on the root logger (idempotent)."""
    global _configured
    with _lock:
        path = Path(log_path) if log_path else LOG_PATH
        root = logging.getLogger()
        handler = get_file_handler()
        if handler is None or Path(getattr(handler, "baseFilename", "")) != path.resolve():
            if handler is not None:
                root.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
            handler = RotatingLogHandler(
                str(path), maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8", delay=False
            )
            handler.name = HANDLER_NAME
            handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
            root.addHandler(handler)
        root.setLevel(level)
        # uvicorn loggers (log_config=None) propagate to root -> rotating file.
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            lg = logging.getLogger(name)
            lg.handlers = [h for h in lg.handlers if isinstance(h, RotatingFileHandler)]
            lg.propagate = True
        _configured = True
        return handler


def redirect_missing_std_streams() -> None:
    """pythonw.exe: give sys.stdout/sys.stderr a safe target routed to the log."""
    if sys.stdout is None:
        sys.stdout = LoggingStream(logging.getLogger("lighter.stdout"), logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = LoggingStream(logging.getLogger("lighter.stderr"), logging.WARNING)  # type: ignore[assignment]


def logging_status() -> dict:
    h = get_file_handler()
    info = {
        "rotating": isinstance(h, RotatingFileHandler),
        "file": str(LOG_PATH),
        "max_bytes": getattr(h, "maxBytes", None),
        "backup_count": getattr(h, "backupCount", None),
    }
    try:
        info["size_bytes"] = LOG_PATH.stat().st_size
    except OSError:
        info["size_bytes"] = None
    info["backups"] = [p.name for p in sorted(PROJECT_ROOT.glob(LOG_PATH.name + ".*"))]
    return info
