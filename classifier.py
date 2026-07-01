from __future__ import annotations

from typing import Any

from .models import new_id

CONTEXT_BUCKETS = (
    "system_prompt",
    "current_user_input",
    "short_term_memory",
    "group_short_term_memory",
    "long_term_memory",
    "tool_results",
    "plugin_static_instructions",
    "unknown",
)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                elif "content" in item:
                    parts.append(_as_text(item.get("content")))
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    return str(value)


def classify_segment(segment: dict[str, Any]) -> dict[str, Any]:
    location = str(segment.get("location") or "")
    role = str(segment.get("role") or "unknown")
    content = _as_text(segment.get("content"))
    lower = content.lower()
    category = "unknown"
    source_plugin = "unknown"
    confidence = 0.0
    evidence: list[str] = []

    if location == "system_prompt":
        category = "system_prompt"
        source_plugin = "astrbot"
        confidence = 0.45
        evidence.append("location=system_prompt")
    elif location == "prompt":
        category = "current_user_input"
        source_plugin = "astrbot"
        confidence = 0.7
        evidence.append("location=prompt")
    elif role in {"user", "assistant", "tool"} and location == "contexts":
        category = "short_term_memory"
        source_plugin = "astrbot"
        confidence = 0.55
        evidence.append("OpenAI context history")

    if "livingmemory" in lower or "memory injection" in lower or "长期记忆" in content:
        category = "long_term_memory"
        source_plugin = "astrbot_plugin_livingmemory"
        confidence = max(confidence, 0.82)
        evidence.append("matched LivingMemory markers")
    elif (
        "<system_reminder>" in lower
        or "--- begin context" in lower
        or "--- end context" in lower
        or "群聊上下文" in content
    ):
        category = "group_short_term_memory"
        source_plugin = "astrbot"
        confidence = max(confidence, 0.78)
        evidence.append("matched group context markers")
    elif "contextaware" in lower or "场景注入" in content or "当前发言人" in content:
        category = "group_short_term_memory"
        source_plugin = "astrbot_plugin_context_aware"
        confidence = max(confidence, 0.72)
        evidence.append("matched ContextAware markers")
    elif location == "tool_calls_result" or role == "tool":
        category = "tool_results"
        confidence = max(confidence, 0.8)
        evidence.append("tool result context")

    char_count = len(content)
    segment.update(
        {
            "category": category,
            "source_plugin": source_plugin,
            "source_handler": "",
            "confidence": confidence,
            "evidence": evidence,
            "char_count": char_count,
            "token_estimate": max(1, char_count // 4) if char_count else 0,
            "is_temporary": location
            in {"extra_user_content_parts", "tool_calls_result"},
            "saved_to_history": location == "contexts",
        }
    )
    return segment


def normalize_request_context(
    trace_id: str, request_id: str, request: dict[str, Any]
) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []

    if request.get("system_prompt"):
        segments.append(
            {
                "id": new_id("ctxseg"),
                "trace_id": trace_id,
                "request_id": request_id,
                "location": "system_prompt",
                "role": "system",
                "content": request.get("system_prompt"),
                "raw": {},
                "index": 0,
            }
        )

    if request.get("prompt"):
        segments.append(
            {
                "id": new_id("ctxseg"),
                "trace_id": trace_id,
                "request_id": request_id,
                "location": "prompt",
                "role": "user",
                "content": request.get("prompt"),
                "raw": {},
                "index": 0,
            }
        )

    for index, ctx in enumerate(request.get("contexts") or []):
        role = ctx.get("role", "unknown") if isinstance(ctx, dict) else "unknown"
        content = ctx.get("content") if isinstance(ctx, dict) else ctx
        segments.append(
            {
                "id": new_id("ctxseg"),
                "trace_id": trace_id,
                "request_id": request_id,
                "location": "contexts",
                "role": role,
                "content": content,
                "raw": ctx,
                "index": index,
            }
        )

    for index, part in enumerate(request.get("extra_user_content_parts") or []):
        segments.append(
            {
                "id": new_id("ctxseg"),
                "trace_id": trace_id,
                "request_id": request_id,
                "location": "extra_user_content_parts",
                "role": "user",
                "content": part,
                "raw": part,
                "index": index,
            }
        )

    for index, item in enumerate(request.get("tool_calls_result") or []):
        segments.append(
            {
                "id": new_id("ctxseg"),
                "trace_id": trace_id,
                "request_id": request_id,
                "location": "tool_calls_result",
                "role": "tool",
                "content": item,
                "raw": item,
                "index": index,
            }
        )

    return [classify_segment(segment) for segment in segments]


def bucket_segments(segments: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    buckets = {name: [] for name in CONTEXT_BUCKETS}
    for segment in segments:
        category = str(segment.get("category") or "unknown")
        buckets.setdefault(category, []).append(segment)
    return buckets
