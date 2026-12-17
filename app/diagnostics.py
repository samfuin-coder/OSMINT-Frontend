"""Persistent diagnostic logging with Frontend vs. Backend error origin attribution."""

from __future__ import annotations

import logging
import os
import threading
import traceback
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

FRONTEND_ROOT = Path(__file__).resolve().parent.parent
DIAG_LOGGER_NAME = "osmint.frontend"

_setup_lock = threading.Lock()
_active_log_path: Optional[Path] = None
_active_handlers: List[Tuple[logging.Logger, logging.Handler]] = []


def get_log_dir() -> Path:
    """Returns the directory where frontend diagnostic logs are written."""
    override = os.environ.get("OSMINT_FRONTEND_LOG_DIR", "").strip()
    return Path(override) if override else (FRONTEND_ROOT / "logs")


def get_log_file() -> Path:
    """Returns the path to the rotating diagnostic log file."""
    return get_log_dir() / "frontend.log"


def get_diag_logger() -> logging.Logger:
    """Returns the configured frontend diagnostic logger."""
    ensure_file_logging()
    return logging.getLogger(DIAG_LOGGER_NAME)


def ensure_file_logging() -> Path:
    """Attaches a rotating UTF-8 file handler to frontend and backend loggers."""
    global _active_log_path

    target_file = get_log_file()
    with _setup_lock:
        if _active_log_path == target_file and _active_handlers:
            return target_file

        for lg, h in _active_handlers:
            lg.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        _active_handlers.clear()

        target_file.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            target_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        )

        diag_logger = logging.getLogger(DIAG_LOGGER_NAME)
        if diag_logger.level == logging.NOTSET or diag_logger.level > logging.INFO:
            diag_logger.setLevel(logging.INFO)
        diag_logger.addHandler(handler)
        _active_handlers.append((diag_logger, handler))

        src_logger = logging.getLogger("src")
        if src_logger.level == logging.NOTSET or src_logger.level > logging.INFO:
            src_logger.setLevel(logging.INFO)
        src_logger.addHandler(handler)
        _active_handlers.append((src_logger, handler))

        _active_log_path = target_file
        return target_file


def classify_error_origin(exc: Optional[BaseException]) -> str:
    """Determines whether an exception originated in BACKEND (OSMINTCollector) or FRONTEND (OSMINTFrontEnd)."""
    if exc is None or exc.__traceback__ is None:
        return "UNKNOWN"

    frontend_root_norm = str(FRONTEND_ROOT).replace("\\", "/").lower().rstrip("/") + "/"
    frames = traceback.extract_tb(exc.__traceback__)
    for frame in reversed(frames):
        norm = frame.filename.replace("\\", "/").lower()
        if "/osmintcollector/" in norm or "/src/watchers/" in norm or "/src/core/" in norm or "/src/backend/" in norm:
            return "BACKEND"
        if norm.startswith(frontend_root_norm) or "/osmintfrontend/" in norm or "/osmint-frontend/" in norm:
            return "FRONTEND"
    return "EXTERNAL"


def log_event(message: str, level: str = "INFO") -> None:
    """Writes a single frontend diagnostic lifecycle line to the persistent log."""
    lg = get_diag_logger()
    lvl = getattr(logging, level.upper(), logging.INFO)
    lg.log(lvl, message)


def log_exception(context: str, exc: BaseException) -> Tuple[str, str]:
    """Logs a full traceback tagged with [ORIGIN=BACKEND|FRONTEND|EXTERNAL] and returns (origin, tb_text)."""
    lg = get_diag_logger()
    origin = classify_error_origin(exc)
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    lg.error("[ORIGIN=%s] %s: %s\n%s", origin, context, exc, tb_text.rstrip())
    return origin, tb_text


def read_recent_logs(lines: int = 200) -> Dict[str, Any]:
    """Reads up to the last `lines` lines from the persistent diagnostic log file."""
    log_file = ensure_file_logging()
    clamped = max(1, min(int(lines), 2000))
    if not log_file.exists():
        return {"log_file": str(log_file), "line_count": 0, "lines": []}

    with log_file.open("r", encoding="utf-8", errors="replace") as fh:
        tail = list(deque(fh, maxlen=clamped))
    cleaned = [line.rstrip("\r\n") for line in tail]
    return {
        "log_file": str(log_file),
        "line_count": len(cleaned),
        "lines": cleaned,
    }
