from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .api import MessageTraceApi
from .classifier import normalize_request_context
from .instrument import Tracer, remember_event_trace
from .models import new_id, now_ts
from .serializers import (
    safe_json,
    serialize_chain,
    serialize_event_identity,
    serialize_input,
    serialize_llm_response,
    serialize_provider_request,
    serialize_result,
    serialize_tool,
)
from .trace_store import TraceStore

PLUGIN_NAME = "astrbot_plugin_message_trace"
MAX_SEND_DEDUPE_KEYS = 5000
SEND_MESSAGE_DEDUPE_WINDOW = 2.0


class MessageTracePlugin(Star):
    """Bot message generation trace and inspection plugin."""

    name = PLUGIN_NAME

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context, config)
        self.context = context
        self.config = config or {}
        self.data_dir = StarTools.get_data_dir(PLUGIN_NAME)
        self.taskbook_path = Path(__file__).resolve().with_name("TASKBOOK.md")
        self.store = TraceStore(self.data_dir)
        self.api = MessageTraceApi(self, self.store)
        self._tracer = Tracer(
            consumer=self._consume_core_trace,
            plugin_name=PLUGIN_NAME,
            enabled_check=self._enabled,
            capture_check=self._capture_enabled,
        )
        self._last_request_id_by_trace: dict[str, str] = {}
        self._tool_started_at: dict[str, float] = {}
        self._message_ids_by_send: set[str] = set()
        self._recent_message_writes: dict[str, float] = {}
        self._llm_by_trace: dict[str, dict[str, Any]] = {}

    async def initialize(self) -> None:
        self.store.ensure()
        self.api.register_routes()
        self._tracer.install()
        logger.info(
            "[message_trace] loaded. Taskbook: %s, data_dir: %s",
            self.taskbook_path,
            self.data_dir,
        )

    async def terminate(self) -> None:
        self._tracer.uninstall()
        logger.info("[message_trace] terminated.")

    def _enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    def _capture_enabled(self, name: str) -> bool:
        return self._enabled() and bool(self.config.get(name, True))

    def _trace_id(self, event: AstrMessageEvent) -> str:
        trace_id = event.get_extra("_message_trace_trace_id", "")
        if not trace_id:
            trace = getattr(event, "trace", None)
            trace_id = getattr(trace, "span_id", "") or new_id("trace")
            event.set_extra("_message_trace_trace_id", trace_id)
            event.set_extra("_message_trace_started_at", now_ts())
        remember_event_trace(event)
        return str(trace_id)

    def _consume_core_trace(self, payload: dict[str, Any]) -> None:
        if not self._enabled():
            return
        if payload.get("type") in {"provider_call_trace", "context_llm_trace"}:
            self._remember_llm_side_state(payload)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("[message_trace] core trace arrived without running loop")
            return
        loop.create_task(self._handle_core_trace(payload))

    def _remember_llm_side_state(self, payload: dict[str, Any]) -> None:
        trace_id = str(payload.get("trace_id") or "")
        if not trace_id:
            return
        provider_data = payload.get("provider") or {}
        request_data = payload.get("request") or {}
        response_data = payload.get("response") or {}
        llm_state = self._llm_by_trace.setdefault(trace_id, {"called": True})
        llm_state.update(
            {
                "called": True,
                "provider_id": str(
                    provider_data.get("id") or llm_state.get("provider_id", "") or ""
                ),
                "model": str(
                    provider_data.get("model")
                    or request_data.get("model")
                    or llm_state.get("model", "")
                    or "",
                ),
                "provider_type": str(
                    provider_data.get("type") or llm_state.get("provider_type", "")
                ),
                "conversation_id": str(
                    request_data.get("conversation_id")
                    or llm_state.get("conversation_id", "")
                ),
                "usage": response_data.get("usage", llm_state.get("usage", {})),
            }
        )

    async def _handle_core_trace(self, payload: dict[str, Any]) -> None:
        trace_type = payload.get("type")
        if trace_type == "handler_trace":
            await self._record_handler_trace(payload)
        elif trace_type == "send_trace":
            await self._record_send_trace(payload)
        elif trace_type == "session_send_trace":
            await self._record_session_send_trace(payload)
        elif trace_type in {"provider_call_trace", "context_llm_trace"}:
            await self._record_llm_side_trace(payload)

    async def _record_handler_trace(self, payload: dict[str, Any]) -> None:
        trace_id = str(payload.get("trace_id") or "")
        if not trace_id:
            return
        diffs = payload.get("diffs") or []
        if not diffs and not payload.get("error"):
            return
        item = {
            "id": new_id("pdiff"),
            "trace_id": trace_id,
            "hook_type": payload.get("hook_type", ""),
            "plugin_name": payload.get("plugin_name", ""),
            "handler_name": payload.get("handler_name", ""),
            "priority": payload.get("priority"),
            "started_at": payload.get("started_at"),
            "ended_at": payload.get("ended_at"),
            "duration_ms": payload.get("duration_ms", 0),
            "diff_json": diffs,
            "error": payload.get("error"),
        }
        await self.store.append_jsonl("plugin_diffs.jsonl", item)
        await self.store.append_jsonl(
            "trace_events.jsonl",
            {
                "id": new_id("evt"),
                "trace_id": trace_id,
                "event_type": "plugin_handler",
                "timestamp": payload.get("ended_at") or now_ts(),
                "stage": payload.get("hook_type", ""),
                "plugin": payload.get("plugin_name", ""),
                "handler": payload.get("handler_name", ""),
                "summary": self._summarize_handler_trace(payload),
                "payload_ref": "",
                "duration_ms": payload.get("duration_ms", 0),
                "status": "error" if payload.get("error") else "ok",
                "error": str(payload.get("error") or ""),
            },
        )

    async def _record_send_trace(self, payload: dict[str, Any]) -> None:
        trace_id = str(payload.get("trace_id") or "")
        if not trace_id:
            return
        send_key = f"{trace_id}:{payload.get('time')}:{payload.get('kind')}"
        if send_key in self._message_ids_by_send:
            return
        self._message_ids_by_send.add(send_key)
        self._trim_send_dedupe_keys()
        message_snapshot = payload.get("message") or {}
        result_snapshot = payload.get("result")
        direct_send = not result_snapshot
        llm_state = self._llm_by_trace.get(trace_id, {})
        await self.store.append_jsonl(
            "trace_events.jsonl",
            {
                "id": new_id("evt"),
                "trace_id": trace_id,
                "event_type": "send_trace",
                "timestamp": payload.get("time") or now_ts(),
                "stage": payload.get("kind", "send"),
                "plugin": "",
                "handler": "",
                "summary": self._summarize_send_trace(payload),
                "payload_ref": await self.store.write_payload(
                    trace_id,
                    f"send_trace_{new_id('payload')}.json",
                    payload,
                ),
                "duration_ms": 0,
                "status": "ok",
                "error": "",
            },
        )
        if not direct_send:
            return
        identity = payload.get("event") or {}
        plain_text = self._plain_text_from_core_message(message_snapshot)
        message_key = self._message_dedupe_key(
            trace_id=trace_id,
            source="direct_event_send",
            session_id=str(identity.get("unified_msg_origin", "")),
            plain_text=plain_text,
        )
        if self._is_recent_message_duplicate(message_key, payload.get("time")):
            return
        message_id = new_id("msg")
        await self.store.append_jsonl(
            "messages.jsonl",
            {
                "id": message_id,
                "trace_id": trace_id,
                "created_at": payload.get("time") or now_ts(),
                "sent_at": payload.get("time") or now_ts(),
                "status": "sent",
                "source": "direct_event_send",
                "platform": {
                    "id": identity.get("platform_id", ""),
                    "name": identity.get("platform_name", ""),
                    "message_type": identity.get("message_type", ""),
                },
                "session": {
                    "unified_msg_origin": identity.get("unified_msg_origin", ""),
                    "session_id": identity.get("session_id", ""),
                    "group_id": identity.get("group_id", ""),
                },
                "trigger": {
                    "sender_id": identity.get("sender_id", ""),
                    "sender_name": identity.get("sender_name", ""),
                    "message": identity.get("message_str", ""),
                    "outline": identity.get("message_outline", ""),
                    "components": [],
                },
                "llm": {
                    "called": bool(llm_state),
                    "provider_id": str(llm_state.get("provider_id", "")),
                    "model": str(llm_state.get("model", "")),
                    "conversation_id": str(llm_state.get("conversation_id", "")),
                    "usage": llm_state.get("usage", {}),
                },
                "output": {
                    "plain_text": plain_text,
                    "chain": message_snapshot,
                    "result_content_type": "",
                    "component_types": self._component_types_from_core_message(
                        message_snapshot
                    ),
                },
                "summary": {
                    "plugin_count": 0,
                    "tool_call_count": 0,
                    "memory_count": 0,
                    "context_count": 0,
                    "duration_ms": 0,
                },
            },
        )

    async def _record_session_send_trace(self, payload: dict[str, Any]) -> None:
        trace_id = str(payload.get("trace_id") or new_id("session_send"))
        send_key = f"{trace_id}:{payload.get('time')}:{payload.get('kind')}"
        if send_key in self._message_ids_by_send:
            return
        self._message_ids_by_send.add(send_key)
        self._trim_send_dedupe_keys()

        message_snapshot = payload.get("message") or {}
        plain_text = self._plain_text_from_core_message(message_snapshot)
        session = payload.get("session") or {}
        platform = payload.get("platform") or {}
        status = str(payload.get("status") or "sent")
        message_type_text = str(session.get("message_type", ""))
        session_key = str(session.get("unified_msg_origin", "")) or (
            f"{platform.get('id', '') or session.get('platform_id', '')}:"
            f"{session.get('session_id', '')}"
        )
        message_key = self._message_dedupe_key(
            trace_id="",
            source="session_send",
            session_id=session_key,
            plain_text=plain_text,
        )
        if self._is_recent_message_duplicate(message_key, payload.get("time")):
            return
        message_id = new_id("msg")
        llm_state = self._llm_by_trace.get(trace_id, {})

        await self.store.append_jsonl(
            "trace_events.jsonl",
            {
                "id": new_id("evt"),
                "trace_id": trace_id,
                "event_type": "session_send_trace",
                "timestamp": payload.get("time") or now_ts(),
                "stage": payload.get("kind", "send_by_session"),
                "plugin": "",
                "handler": "",
                "summary": self._summarize_send_trace(payload),
                "payload_ref": await self.store.write_payload(
                    trace_id,
                    f"session_send_{new_id('payload')}.json",
                    payload,
                ),
                "duration_ms": 0,
                "status": "error" if status == "failed" else "ok",
                "error": str(payload.get("error") or ""),
            },
        )
        await self.store.append_jsonl(
            "messages.jsonl",
            {
                "id": message_id,
                "trace_id": trace_id,
                "created_at": payload.get("time") or now_ts(),
                "sent_at": payload.get("time") or now_ts(),
                "status": "failed" if status == "failed" else "sent",
                "source": "session_send",
                "platform": {
                    "id": platform.get("id", "") or session.get("platform_id", ""),
                    "name": platform.get("name", "")
                    or session.get("platform_name", ""),
                    "message_type": session.get("message_type", ""),
                },
                "session": {
                    "unified_msg_origin": session.get("unified_msg_origin", ""),
                    "session_id": session.get("session_id", ""),
                    "group_id": session.get("session_id", "")
                    if "GROUP" in message_type_text.upper()
                    else "",
                },
                "trigger": {
                    "sender_id": "",
                    "sender_name": "",
                    "message": "",
                    "outline": "主动发送 / send_by_session",
                    "components": [],
                },
                "llm": {
                    "called": bool(llm_state),
                    "provider_id": str(llm_state.get("provider_id", "")),
                    "model": str(llm_state.get("model", "")),
                    "conversation_id": str(llm_state.get("conversation_id", "")),
                    "usage": llm_state.get("usage", {}),
                },
                "output": {
                    "plain_text": plain_text,
                    "chain": message_snapshot,
                    "result_content_type": "",
                    "component_types": self._component_types_from_core_message(
                        message_snapshot,
                    ),
                },
                "summary": {
                    "plugin_count": 0,
                    "tool_call_count": 0,
                    "memory_count": 0,
                    "context_count": 0,
                    "duration_ms": 0,
                },
            },
        )

    async def _record_llm_side_trace(self, payload: dict[str, Any]) -> None:
        trace_id = str(payload.get("trace_id") or "")
        if not trace_id:
            return
        request_id = new_id("req")
        request_data = payload.get("request") or {}
        classified = normalize_request_context(trace_id, request_id, request_data)
        for segment in classified:
            segment["capture_source"] = str(payload.get("type") or "")
            segment["capture_kind"] = str(payload.get("kind") or "")
            await self.store.append_jsonl("context_segments.jsonl", segment)

        provider_data = payload.get("provider") or {}
        response_data = payload.get("response") or {}
        llm_state = self._llm_by_trace.setdefault(trace_id, {"called": True})
        llm_state.update(
            {
                "called": True,
                "provider_id": str(provider_data.get("id", "")),
                "model": str(
                    provider_data.get("model")
                    or request_data.get("model")
                    or llm_state.get("model", "")
                    or "",
                ),
                "provider_type": str(provider_data.get("type", "")),
                "conversation_id": str(request_data.get("conversation_id", "")),
                "usage": response_data.get("usage", llm_state.get("usage", {})),
                "request_id": request_id,
            }
        )
        if response_data.get("id"):
            llm_state["response_id"] = response_data.get("id", "")

        await self.store.append_jsonl(
            "trace_events.jsonl",
            {
                "id": new_id("evt"),
                "trace_id": trace_id,
                "event_type": str(payload.get("type") or "llm_side_trace"),
                "timestamp": payload.get("ended_at") or now_ts(),
                "stage": str(payload.get("kind") or payload.get("type") or ""),
                "plugin": "",
                "handler": "",
                "summary": self._summarize_llm_side_trace(payload, len(classified)),
                "payload_ref": await self.store.write_payload(
                    trace_id,
                    f"{payload.get('type')}_{new_id('payload')}.json",
                    payload,
                ),
                "duration_ms": int(payload.get("duration_ms") or 0),
                "status": str(payload.get("status") or "ok"),
                "error": str(payload.get("error") or ""),
            },
        )

    def _summarize_handler_trace(self, payload: dict[str, Any]) -> str:
        plugin_name = payload.get("plugin_name") or "unknown"
        handler_name = payload.get("handler_name") or "unknown"
        diffs = payload.get("diffs") or []
        if payload.get("error"):
            return f"{plugin_name}.{handler_name} error"
        return f"{plugin_name}.{handler_name} changed {len(diffs)} field(s)"

    def _summarize_send_trace(self, payload: dict[str, Any]) -> str:
        plain_text = self._plain_text_from_core_message(payload.get("message"))
        if plain_text:
            return f"{payload.get('kind', 'send')}: {plain_text[:80]}"
        return str(payload.get("kind") or "send")

    def _summarize_llm_side_trace(
        self, payload: dict[str, Any], context_count: int
    ) -> str:
        kind = str(payload.get("kind") or payload.get("type") or "llm")
        provider = payload.get("provider") or {}
        model = provider.get("model") or (payload.get("request") or {}).get("model")
        status = str(payload.get("status") or "ok")
        suffix = f", model={model}" if model else ""
        return f"{kind} {status}, contexts={context_count}{suffix}"

    def _provider_snapshot(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> dict[str, str]:
        extra_provider = event.get_extra("_message_trace_provider", {})
        if isinstance(extra_provider, dict) and extra_provider:
            return {
                "id": str(extra_provider.get("id") or ""),
                "model": str(
                    extra_provider.get("model") or getattr(req, "model", "") or "",
                ),
                "type": str(extra_provider.get("type") or ""),
            }
        try:
            provider = self.context.get_using_provider(event.unified_msg_origin)
            if provider:
                meta = provider.meta()
                return {
                    "id": str(getattr(meta, "id", "") or ""),
                    "model": str(getattr(meta, "model", "") or ""),
                    "type": str(getattr(meta, "type", "") or ""),
                }
        except Exception:
            logger.debug(
                "[message_trace] failed to resolve provider snapshot",
                exc_info=True,
            )
        return {"id": "", "model": str(getattr(req, "model", "") or ""), "type": ""}

    def _plain_text_from_core_message(self, message: Any) -> str:
        parts = []
        if isinstance(message, list):
            for item in message:
                if not isinstance(item, dict):
                    continue
                plain = item.get("plain_text")
                if plain:
                    parts.append(str(plain))
                    continue
                data = item.get("data")
                if isinstance(data, dict):
                    text = data.get("text")
                    if text:
                        parts.append(str(text))
        return "".join(parts)

    def _component_types_from_core_message(self, message: Any) -> list[str]:
        if not isinstance(message, list):
            return []
        return [
            str(item.get("class") or item.get("type") or "unknown")
            for item in message
            if isinstance(item, dict)
        ]

    async def _append_event(
        self,
        event: AstrMessageEvent,
        event_type: str,
        stage: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        *,
        status: str = "ok",
        duration_ms: int = 0,
    ) -> None:
        trace_id = self._trace_id(event)
        payload_ref = ""
        if payload:
            payload_ref = await self.store.write_payload(
                trace_id, f"{event_type}_{new_id('payload')}.json", payload
            )
        await self.store.append_jsonl(
            "trace_events.jsonl",
            {
                "id": new_id("evt"),
                "trace_id": trace_id,
                "event_type": event_type,
                "timestamp": now_ts(),
                "stage": stage,
                "plugin": PLUGIN_NAME,
                "handler": stage,
                "summary": summary,
                "payload_ref": payload_ref,
                "duration_ms": duration_ms,
                "status": status,
                "error": "",
            },
        )

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-(10**18))
    async def on_message_input(self, event: AstrMessageEvent) -> None:
        if not self._enabled():
            return
        trace_id = self._trace_id(event)
        payload = {
            "event": "adapter_message",
            "trace_id": trace_id,
            "timestamp": now_ts(),
            "event_identity": serialize_event_identity(event),
            "input": serialize_input(event),
            "extras": safe_json(event.get_extra(), limit=20000),
        }
        await self._append_event(
            event,
            "adapter_message",
            "received_message",
            payload["input"].get("message_outline")
            or payload["input"].get("message_str")
            or "message received",
            payload,
        )

    @filter.on_waiting_llm_request(priority=-(10**18))
    async def on_waiting_llm_request(self, event: AstrMessageEvent) -> None:
        if not self._enabled():
            return
        await self._append_event(
            event, "waiting_llm_request", "waiting_llm", "waiting for LLM request slot"
        )

    @filter.on_llm_request(priority=-(10**18))
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        if not self._enabled():
            return
        trace_id = self._trace_id(event)
        request_id = new_id("req")
        self._last_request_id_by_trace[trace_id] = request_id
        request_data = serialize_provider_request(req)
        provider_data = self._provider_snapshot(event, req)
        classified = normalize_request_context(trace_id, request_id, request_data)
        for segment in classified:
            await self.store.append_jsonl("context_segments.jsonl", segment)
        payload = {
            "event": "llm_request",
            "trace_id": trace_id,
            "request_id": request_id,
            "provider": {
                "selected_provider": provider_data.get("id", ""),
                "request_model": provider_data.get("model", "")
                or request_data.get("model", ""),
                "provider_type": provider_data.get("type", ""),
            },
            "conversation": {
                "conversation_id": request_data.get("conversation_id", ""),
                "persona_id": str(event.get_extra("persona_id", "") or ""),
            },
            "request": request_data,
            "classified_context": classified,
        }
        self._llm_by_trace[trace_id] = {
            "called": True,
            "provider_id": provider_data.get("id", ""),
            "model": provider_data.get("model", "") or request_data.get("model", ""),
            "provider_type": provider_data.get("type", ""),
            "conversation_id": request_data.get("conversation_id", ""),
            "usage": {},
            "request_id": request_id,
        }
        await self._append_event(
            event,
            "llm_request",
            "on_llm_request",
            f"captured provider request, contexts={len(classified)}",
            payload,
        )

    @filter.on_llm_response(priority=-(10**18))
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse) -> None:
        if not self._enabled():
            return
        trace_id = self._trace_id(event)
        request_id = self._last_request_id_by_trace.get(trace_id, "")
        payload = {
            "event": "llm_response",
            "trace_id": trace_id,
            "request_id": request_id,
            "response_id": getattr(resp, "id", "") or new_id("resp"),
            "response": serialize_llm_response(resp),
        }
        llm_state = self._llm_by_trace.setdefault(trace_id, {"called": True})
        llm_state["usage"] = payload["response"].get("usage", {})
        llm_state["response_id"] = payload.get("response_id", "")
        await self._append_event(
            event,
            "llm_response",
            "on_llm_response",
            f"captured LLM response, text={len(payload['response'].get('completion_text', ''))} chars",
            payload,
        )

    @filter.on_agent_begin(priority=-(10**18))
    async def on_agent_begin(self, event: AstrMessageEvent, run_context: Any) -> None:
        if not self._enabled():
            return
        await self._append_event(
            event,
            "agent_begin",
            "on_agent_begin",
            "agent started",
            {"run_context": safe_json(run_context, limit=20000)},
        )

    @filter.on_agent_done(priority=-(10**18))
    async def on_agent_done(
        self, event: AstrMessageEvent, run_context: Any, response: LLMResponse
    ) -> None:
        if not self._enabled():
            return
        await self._append_event(
            event,
            "agent_done",
            "on_agent_done",
            "agent finished",
            {
                "run_context": safe_json(run_context, limit=20000),
                "response": serialize_llm_response(response),
            },
        )

    @filter.on_using_llm_tool(priority=-(10**18))
    async def on_using_llm_tool(
        self, event: AstrMessageEvent, tool: Any, tool_args: dict | None
    ) -> None:
        if not self._enabled():
            return
        trace_id = self._trace_id(event)
        tool_info = serialize_tool(tool)
        key = f"{trace_id}:{tool_info['name']}:{len(self._tool_started_at)}"
        self._tool_started_at[key] = now_ts()
        payload = {
            "event": "tool_call",
            "trace_id": trace_id,
            "tool_call_id": key,
            "tool": tool_info,
            "args": safe_json(tool_args or {}, limit=20000),
            "status": "started",
        }
        await self.store.append_jsonl("tool_calls.jsonl", payload)
        await self._append_event(
            event,
            "tool_call_started",
            "on_using_llm_tool",
            f"tool started: {tool_info['name']}",
            payload,
        )

    @filter.on_llm_tool_respond(priority=-(10**18))
    async def on_llm_tool_respond(
        self,
        event: AstrMessageEvent,
        tool: Any,
        tool_args: dict | None,
        tool_result: Any,
    ) -> None:
        if not self._enabled():
            return
        trace_id = self._trace_id(event)
        tool_info = serialize_tool(tool)
        started_key = next(
            (
                key
                for key in reversed(self._tool_started_at)
                if key.startswith(f"{trace_id}:{tool_info['name']}:")
            ),
            "",
        )
        started_at = (
            self._tool_started_at.pop(started_key, now_ts())
            if started_key
            else now_ts()
        )
        result_json = safe_json(tool_result, limit=40000)
        result_text = str(result_json).lower()
        failed = (
            "error" in result_text
            or "exception" in result_text
            or "traceback" in result_text
        )
        payload = {
            "event": "tool_call",
            "trace_id": trace_id,
            "tool_call_id": started_key or new_id("tool"),
            "tool": tool_info,
            "args": safe_json(tool_args or {}, limit=20000),
            "result": result_json,
            "status": "failed" if failed else "succeeded",
            "duration_ms": int((now_ts() - started_at) * 1000),
            "error": str(result_json)[:1000] if failed else "",
        }
        await self.store.append_jsonl("tool_calls.jsonl", payload)
        await self._append_event(
            event,
            "tool_call_finished",
            "on_llm_tool_respond",
            f"tool finished: {tool_info['name']}",
            payload,
            duration_ms=payload["duration_ms"],
        )

    @filter.on_plugin_error(priority=-(10**18))
    async def on_plugin_error(
        self,
        event: AstrMessageEvent,
        plugin_name: str,
        handler_name: str,
        error: Exception,
        traceback_text: str,
    ) -> None:
        if not self._enabled():
            return
        payload = {
            "event": "plugin_error",
            "trace_id": self._trace_id(event),
            "plugin": plugin_name,
            "handler": handler_name,
            "error": str(error),
            "traceback": traceback_text,
        }
        await self._append_event(
            event,
            "plugin_error",
            "on_plugin_error",
            f"{plugin_name}.{handler_name} failed: {error}",
            payload,
            status="error",
        )

    @filter.on_decorating_result(priority=-(10**18))
    async def on_decorating_result(self, event: AstrMessageEvent) -> None:
        if not self._enabled():
            return
        payload = {
            "event": "decorating_result",
            "trace_id": self._trace_id(event),
            "result_snapshot": serialize_result(event.get_result()),
            "extras": safe_json(event.get_extra(), limit=20000),
        }
        await self._append_event(
            event,
            "decorating_result",
            "on_decorating_result",
            f"captured result before send, text={len(payload['result_snapshot'].get('plain_text', ''))} chars",
            payload,
        )

    @filter.after_message_sent(priority=-(10**18))
    async def after_message_sent(self, event: AstrMessageEvent) -> None:
        if not self._enabled():
            return
        trace_id = self._trace_id(event)
        result = event.get_result()
        result_snapshot = serialize_result(result)
        trigger = serialize_input(event)
        identity = serialize_event_identity(event)
        trace_events = self.store.events_for_trace(trace_id)
        contexts = [
            item
            for item in self.store.read_jsonl("context_segments.jsonl")
            if item.get("trace_id") == trace_id
        ]
        tool_calls = [
            item
            for item in self.store.read_jsonl("tool_calls.jsonl")
            if item.get("trace_id") == trace_id and item.get("status") == "succeeded"
        ]
        started_at = float(
            event.get_extra(
                "_message_trace_started_at", getattr(event, "created_at", now_ts())
            )
            or now_ts()
        )
        message_id = new_id("msg")
        llm_event = next(
            (
                item
                for item in reversed(trace_events)
                if item.get("event_type")
                in {"llm_request", "provider_call_trace", "context_llm_trace"}
            ),
            None,
        )
        llm_state = self._llm_by_trace.get(trace_id, {})
        message = {
            "id": message_id,
            "trace_id": trace_id,
            "created_at": getattr(event, "created_at", started_at),
            "sent_at": now_ts(),
            "status": "sent",
            "source": "llm_default_reply" if llm_event else "plugin_direct_result",
            "platform": {
                "id": identity.get("platform_id", ""),
                "name": identity.get("platform_name", ""),
                "message_type": identity.get("message_type", ""),
            },
            "session": {
                "unified_msg_origin": identity.get("unified_msg_origin", ""),
                "session_id": identity.get("session_id", ""),
                "group_id": identity.get("group_id", ""),
            },
            "trigger": {
                "sender_id": identity.get("sender_id", ""),
                "sender_name": identity.get("sender_name", ""),
                "message": trigger.get("message_str", ""),
                "outline": trigger.get("message_outline", ""),
                "components": trigger.get("components", []),
            },
            "llm": {
                "called": bool(llm_event or llm_state),
                "provider_id": str(llm_state.get("provider_id", "")),
                "model": str(llm_state.get("model", "")),
                "conversation_id": str(llm_state.get("conversation_id", "")),
                "usage": llm_state.get("usage", {}),
            },
            "output": {
                "plain_text": result_snapshot.get("plain_text", ""),
                "chain": result_snapshot.get("chain", []),
                "result_content_type": result_snapshot.get("result_content_type", ""),
                "component_types": result_snapshot.get("component_types", []),
            },
            "summary": {
                "plugin_count": len(set(trigger.get("plugins_name", []) or [])),
                "tool_call_count": len(tool_calls),
                "memory_count": sum(
                    1
                    for item in contexts
                    if item.get("category") in {"long_term_memory", "semantic_memory"}
                ),
                "context_count": len(contexts),
                "duration_ms": int((now_ts() - started_at) * 1000),
            },
        }
        await self.store.append_jsonl("messages.jsonl", message)
        final_chain = serialize_chain(getattr(result, "chain", []) if result else [])
        await self._append_event(
            event,
            "message_sent",
            "after_message_sent",
            "message sent",
            {
                "event": "message_sent",
                "trace_id": trace_id,
                "bot_message_id": message_id,
                "sent_at": message["sent_at"],
                "final_output": {
                    "plain_text": final_chain.get("plain_text", ""),
                    "chain": final_chain.get("components", []),
                    "component_types": final_chain.get("component_types", []),
                },
                **(
                    {
                        "event_trace": safe_json(
                            getattr(event, "trace", None),
                            limit=80000,
                        )
                    }
                    if self._capture_enabled("capture_event_trace")
                    else {}
                ),
            },
        )
        self._cleanup_trace_state(trace_id)

    def _cleanup_trace_state(self, trace_id: str) -> None:
        self._last_request_id_by_trace.pop(trace_id, None)
        self._llm_by_trace.pop(trace_id, None)
        stale_tool_keys = [
            key for key in self._tool_started_at if key.startswith(f"{trace_id}:")
        ]
        for key in stale_tool_keys:
            self._tool_started_at.pop(key, None)

    def _trim_send_dedupe_keys(self) -> None:
        overflow = len(self._message_ids_by_send) - MAX_SEND_DEDUPE_KEYS
        if overflow <= 0:
            return
        for key in list(self._message_ids_by_send)[:overflow]:
            self._message_ids_by_send.discard(key)

    def _message_dedupe_key(
        self, *, trace_id: str, source: str, session_id: str, plain_text: str
    ) -> str:
        """Build a short-lived dedupe key for outbound message rows.

        Args:
            trace_id: Trace id for event-send rows, or empty for session sends.
            source: Message source written to ``messages.jsonl``.
            session_id: Unified session identifier when available.
            plain_text: Rendered outbound text.

        Returns:
            Stable key for detecting duplicate instrumentation emissions.
        """
        compact_text = " ".join(str(plain_text or "").split())
        return f"{trace_id}:{source}:{session_id}:{compact_text}"

    def _is_recent_message_duplicate(self, key: str, timestamp: Any) -> bool:
        """Return whether the same outbound message was just written.

        Args:
            key: Value from ``_message_dedupe_key``.
            timestamp: Event timestamp, falling back to current time.

        Returns:
            True when a matching message row was written within the window.
        """
        now = float(timestamp or now_ts())
        stale_before = now - SEND_MESSAGE_DEDUPE_WINDOW
        for item_key, item_time in list(self._recent_message_writes.items()):
            if item_time < stale_before:
                self._recent_message_writes.pop(item_key, None)
        previous = self._recent_message_writes.get(key)
        if previous is not None and abs(now - previous) <= SEND_MESSAGE_DEDUPE_WINDOW:
            return True
        self._recent_message_writes[key] = now
        return False
