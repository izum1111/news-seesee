from __future__ import annotations

import time
import uuid
from typing import Any


def now_ts() -> float:
    return time.time()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def ok(data: Any = None, message: str = "") -> dict[str, Any]:
    return {
        "status": "ok",
        "message": message,
        "data": data if data is not None else {},
    }


def error(message: str, data: Any = None) -> dict[str, Any]:
    return {
        "status": "error",
        "message": message,
        "data": data if data is not None else {},
    }
