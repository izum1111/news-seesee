from __future__ import annotations

from collections.abc import Mapping
from typing import Any

SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "access_token",
    "refresh_token",
    "cookie",
    "set-cookie",
    "password",
    "secret",
    "jwt",
    "bearer",
}


def redact_value(value: Any) -> Any:
    if value is None:
        return None
    text = str(value)
    if len(text) <= 8:
        return "[REDACTED]"
    return f"{text[:4]}****{text[-4:]}"


def redact_data(data: Any) -> Any:
    if isinstance(data, Mapping):
        output = {}
        for key, value in data.items():
            key_text = str(key)
            if key_text.lower() in SENSITIVE_KEYS:
                output[key_text] = redact_value(value)
            else:
                output[key_text] = redact_data(value)
        return output
    if isinstance(data, list):
        return [redact_data(item) for item in data]
    if isinstance(data, tuple):
        return [redact_data(item) for item in data]
    return data
