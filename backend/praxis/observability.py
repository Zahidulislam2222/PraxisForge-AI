"""Secret-safe structured logs and request correlation.

Log lines are single JSON objects. They carry identifiers, route templates,
status codes and durations only: never request bodies, query strings,
cookies, document text, prompts or model output.
"""

import json
import logging
import re
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import uuid4

REQUEST_ID_HEADER = "x-request-id"
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{8,128}$")
request_id: ContextVar[str] = ContextVar("praxis_request_id", default="")


def accept_request_id(supplied: str | None) -> str:
    """Keep a well-formed upstream ID so edge and app logs join; otherwise mint one."""
    if supplied and REQUEST_ID_PATTERN.fullmatch(supplied):
        return supplied
    return uuid4().hex


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        current = request_id.get()
        if current:
            line["request_id"] = current
        if record.exc_info and record.exc_info[0] is not None:
            # The class only: exception messages and tracebacks can carry request data.
            line["error"] = record.exc_info[0].__name__
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            line.update(fields)
        return json.dumps(line, separators=(",", ":"), default=str)


def configure(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    # The server's own lifecycle and error loggers use the same JSON format.
    for name in ("praxis", "uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers[:] = [handler]
        logger.setLevel(level)
        logger.propagate = False


def log_event(logger: logging.Logger, event: str, **fields: object) -> None:
    logger.info(event, extra={"fields": fields})


class Timer:
    def __init__(self) -> None:
        self.started = time.perf_counter()

    def milliseconds(self) -> float:
        return round((time.perf_counter() - self.started) * 1000, 2)
