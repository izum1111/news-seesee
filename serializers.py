from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from typing import Any

from astrbot.core.message.message_event_result import MessageEventResult

from .redaction import redact_data


def safe_json(value: Any, *, limit: int = 20000) -> Any:
    try:
        converted = _to_jsonable(value)
        redacted = redact_data(converted)
        encoded = json.dumps(redacted, ensure_ascii=False, default=str)
        if len(encoded) <= limit:
            return redacted
        return {
            "type": type(value).__name__,
            "truncated": True,
            "preview": encoded[:limit],
            "chars": len(encoded),
        }
    except Exception as exc:
        return {"type": type(value).__name__, "error": str(exc)}


def _to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Mapping):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_to_jsonable(item) for item in value]
    if dataclasses.is_dataclass(value):
        return _to_jsonable(dataclasses.asdict(value))
    if hasattr(value, "model_dump"):
        return _to_jsonable(value.model_dump())
    if hasattr(value, "dict"):
        return _to_jsonable(value.dict())
    if hasattr(value, "toDict"):
        return _to_jsonable(value.toDict())
    if hasattr(value, "__dict__"):
        return {
            key: _to_jsonable(val)
            for key, val in vars(value).items()
            if not key.startswith("_") or key in {"_completion_text"}
        }
    return str(value)


def serialize_chain(chain: Any) -> dict[str, Any]:
    if chain is None:
        return {"plain_text": "", "components": [], "component_types": []}
    raw_chain = getattr(chain, "chain", chain)
    components = []
    if isinstance(raw_chain, list):
        for component in raw_chain:
            components.append(safe_json(component, limit=8000))
    plain_text = ""
    if hasattr(chain, "get_plain_text"):
        try:
            plain_text = chain.get_plain_text()
        except Exception:
            plain_text = ""
    if not plain_text:
        plain_parts = []
        for component in raw_chain if isinstance(raw_chain, list) else []:
            text = getattr(component, "text", "")
            if text:
                plain_parts.append(str(text))
        plain_text = "".join(plain_parts)
    return {
        "plain_text": plain_text,
        "components": components,
        "component_types": [
            str(
                getattr(
                    getattr(component, "type", ""),
                    "value",
                    getattr(component, "type", ""),
                )
            )
            for component in raw_chain
        ]
        if isinstance(raw_chain, list)
        else [],
    }


def serialize_result(result: MessageEventResult | None) -> dict[str, Any]:
    if result is None:
        return {
            "result_content_type": "",
            "plain_text": "",
            "chain": [],
            "component_types": [],
            "is_stopped": False,
        }
    chain_data = serialize_chain(getattr(result, "chain", []))
    return {
        "result_content_type": str(
            getattr(result, "type", "") or getattr(result, "result_type", "")
        ),
        "plain_text": chain_data["plain_text"],
        "chain": chain_data["components"],
        "component_types": chain_data["component_types"],
        "use_t2i": getattr(result, "use_t2i_", None),
        "use_markdown": getattr(result, "use_markdown_", None),
        "is_stopped": result.is_stopped() if hasattr(result, "is_stopped") else False,
    }


def serialize_event_identity(event: Any) -> dict[str, Any]:
    return {
        "platform_id": _call(event, "get_platform_id"),
        "platform_name": _call(event, "get_platform_name"),
        "message_type": str(_call(event, "get_message_type")),
        "unified_msg_origin": getattr(event, "unified_msg_origin", ""),
        "session_id": _call(event, "get_session_id"),
        "group_id": _call(event, "get_group_id"),
        "sender_id": _call(event, "get_sender_id"),
        "sender_name": _call(event, "get_sender_name"),
    }


def serialize_input(event: Any) -> dict[str, Any]:
    return {
        "message_str": _call(event, "get_message_str"),
        "message_outline": _call(event, "get_message_outline"),
        "components": [
            safe_json(item, limit=4000) for item in (_call(event, "get_messages") or [])
        ],
        "is_at_or_wake_command": bool(getattr(event, "is_at_or_wake_command", False)),
        "plugins_name": list(getattr(event, "plugins_name", []) or []),
    }


def serialize_provider_request(req: Any) -> dict[str, Any]:
    func_tool = getattr(req, "func_tool", None)
    tools = []
    if func_tool is not None:
        for attr in ("tools", "func_list", "_tools"):
            candidates = getattr(func_tool, attr, None)
            if isinstance(candidates, list):
                tools = [str(getattr(tool, "name", tool)) for tool in candidates]
                break
    conversation = getattr(req, "conversation", None)
    return {
        "system_prompt": getattr(req, "system_prompt", "") or "",
        "prompt": getattr(req, "prompt", "") or "",
        "contexts": safe_json(getattr(req, "contexts", []) or [], limit=120000),
        "extra_user_content_parts": safe_json(
            getattr(req, "extra_user_content_parts", []) or [], limit=80000
        ),
        "image_urls": safe_json(getattr(req, "image_urls", []) or [], limit=10000),
        "audio_urls": safe_json(getattr(req, "audio_urls", []) or [], limit=10000),
        "tool_calls_result": safe_json(
            getattr(req, "tool_calls_result", None), limit=60000
        ),
        "tools": tools,
        "conversation_id": getattr(conversation, "cid", "") if conversation else "",
        "session_id": getattr(req, "session_id", "") or "",
        "model": getattr(req, "model", "") or "",
    }


def serialize_llm_response(resp: Any) -> dict[str, Any]:
    chain_data = serialize_chain(getattr(resp, "result_chain", None))
    usage = safe_json(getattr(resp, "usage", None), limit=4000)
    return {
        "role": getattr(resp, "role", ""),
        "completion_text": getattr(resp, "completion_text", "")
        or chain_data["plain_text"],
        "result_chain": chain_data["components"],
        "tools_call_name": safe_json(
            getattr(resp, "tools_call_name", []) or [], limit=10000
        ),
        "tools_call_args": safe_json(
            getattr(resp, "tools_call_args", []) or [], limit=20000
        ),
        "tools_call_ids": safe_json(
            getattr(resp, "tools_call_ids", []) or [], limit=10000
        ),
        "reasoning_content": getattr(resp, "reasoning_content", "") or "",
        "usage": usage,
        "raw_completion": safe_json(getattr(resp, "raw_completion", None), limit=12000),
        "is_chunk": bool(getattr(resp, "is_chunk", False)),
        "id": getattr(resp, "id", "") or "",
    }


def serialize_tool(tool: Any) -> dict[str, Any]:
    return {
        "name": str(getattr(tool, "name", "") or getattr(tool, "__name__", "") or tool),
        "display_name": str(getattr(tool, "display_name", "") or ""),
        "source": str(
            getattr(tool, "source", "")
            or getattr(tool, "handler_module_path", "")
            or "unknown"
        ),
    }


def _call(obj: Any, name: str, default: Any = "") -> Any:
    func = getattr(obj, name, None)
    if not callable(func):
        return default
    try:
        return func()
    except Exception:
        return default
