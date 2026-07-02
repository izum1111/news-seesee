from __future__ import annotations

from typing import Any

from quart import request

from .classifier import bucket_segments
from .models import error, ok
from .provenance import SemanticProvenanceAnalyzer
from .trace_store import TraceStore


class MessageTraceApi:
    def __init__(self, plugin: Any, store: TraceStore) -> None:
        self.plugin = plugin
        self.store = store

    def register_routes(self) -> None:
        register = self.plugin.context.register_web_api
        base = f"/{self.plugin.name}"
        register(f"{base}/overview", self.overview, ["GET"], "Message trace overview")
        register(f"{base}/messages", self.messages, ["GET"], "Message trace list")
        register(f"{base}/message", self.message, ["GET"], "Message trace detail")
        register(f"{base}/flow", self.flow, ["GET"], "Message trace flow")
        register(f"{base}/context", self.context, ["GET"], "Message trace context")
        register(f"{base}/plugins", self.plugins, ["GET"], "Message trace plugin diffs")
        register(f"{base}/config", self.get_config, ["GET"], "Message trace config")
        register(
            f"{base}/config", self.save_config, ["POST"], "Save message trace config"
        )
        register(f"{base}/export", self.export, ["POST"], "Export message trace")
        register(f"{base}/clear", self.clear, ["POST"], "Clear message trace data")
        register(
            f"{base}/provenance",
            self.provenance,
            ["GET", "POST"],
            "Analyze semantic provenance",
        )
        register(
            f"{base}/provenance/run",
            self.provenance_run,
            ["GET"],
            "Semantic provenance run detail",
        )
        register(
            f"{base}/provenance/clear",
            self.provenance_clear,
            ["POST"],
            "Clear semantic provenance results",
        )

    async def overview(self) -> dict[str, Any]:
        messages = self.store.read_jsonl("messages.jsonl")
        events = self.store.read_jsonl("trace_events.jsonl")
        contexts = self.store.read_jsonl("context_segments.jsonl")
        tool_calls = self.store.read_jsonl("tool_calls.jsonl")
        provenance = self.store.read_jsonl("semantic_provenance.jsonl")
        outbound_sources = {
            "plugin_direct_result",
            "direct_event_send",
            "session_send",
        }
        return ok(
            {
                "total_messages": len(messages),
                "llm_messages": sum(
                    1 for item in messages if item.get("llm", {}).get("called")
                ),
                "plugin_direct_messages": sum(
                    1
                    for item in messages
                    if item.get("source") == "plugin_direct_result"
                ),
                "outbound_messages": sum(
                    1 for item in messages if item.get("source") in outbound_sources
                ),
                "session_sends": sum(
                    1 for item in messages if item.get("source") == "session_send"
                ),
                "tool_calls": len(tool_calls),
                "memory_injections": sum(
                    1
                    for item in contexts
                    if item.get("category") in {"long_term_memory", "semantic_memory"}
                ),
                "unknown_context_segments": sum(
                    1 for item in contexts if item.get("category") == "unknown"
                ),
                "trace_events": len(events),
                "semantic_provenance_runs": len(provenance),
                "top_plugins": [],
            }
        )

    async def messages(self) -> dict[str, Any]:
        page = _int_arg("page", 1)
        page_size = _int_arg("page_size", 50)
        q = str(request.args.get("q") or "").strip()
        return ok(self.store.list_messages(page=page, page_size=page_size, q=q))

    async def message(self) -> dict[str, Any]:
        message_id = str(request.args.get("id") or "").strip()
        if not message_id:
            return error("missing id")
        message = next(
            (
                item
                for item in self.store.read_jsonl("messages.jsonl")
                if item.get("id") == message_id
            ),
            None,
        )
        if not message:
            return error("message not found")
        return ok(
            {
                "message": message,
                "trigger": message.get("trigger", {}),
                "output": message.get("output", {}),
                "llm": message.get("llm", {}),
                "summary": message.get("summary", {}),
            }
        )

    async def flow(self) -> dict[str, Any]:
        message_id = str(request.args.get("id") or "").strip()
        if not message_id:
            return error("missing id")
        message = next(
            (
                item
                for item in self.store.read_jsonl("messages.jsonl")
                if item.get("id") == message_id
            ),
            None,
        )
        if not message:
            return error("message not found")
        trace_id = str(message.get("trace_id") or "")
        nodes = sorted(
            self.store.events_for_trace(trace_id),
            key=lambda item: item.get("timestamp", 0),
        )
        return ok({"trace_id": trace_id, "nodes": nodes})

    async def context(self) -> dict[str, Any]:
        message_id = str(request.args.get("id") or "").strip()
        if not message_id:
            return error("missing id")
        message, segments = self.store.context_for_message(message_id)
        if not message:
            return error("message not found")
        category = str(request.args.get("category") or "").strip()
        if category:
            segments = [item for item in segments if item.get("category") == category]
        return ok(bucket_segments(segments))

    async def plugins(self) -> dict[str, Any]:
        message_id = str(request.args.get("id") or "").strip()
        if not message_id:
            return error("missing id")
        message = next(
            (
                item
                for item in self.store.read_jsonl("messages.jsonl")
                if item.get("id") == message_id
            ),
            None,
        )
        if not message:
            return error("message not found")
        trace_id = str(message.get("trace_id") or "")
        diffs = [
            item
            for item in self.store.read_jsonl("plugin_diffs.jsonl")
            if item.get("trace_id") == trace_id
        ]
        return ok({"items": diffs})

    async def get_config(self) -> dict[str, Any]:
        return ok(dict(self.plugin.config or {}))

    async def save_config(self) -> dict[str, Any]:
        data = await request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return error("config payload must be an object")
        self.plugin.config.update(data)
        return ok(dict(self.plugin.config), "saved in runtime config")

    async def export(self) -> dict[str, Any]:
        message_id = str(
            (await request.get_json(silent=True) or {}).get("id") or ""
        ).strip()
        if not message_id:
            return ok(
                {
                    "messages": self.store.read_jsonl("messages.jsonl"),
                    "trace_events": self.store.read_jsonl("trace_events.jsonl"),
                    "context_segments": self.store.read_jsonl("context_segments.jsonl"),
                    "tool_calls": self.store.read_jsonl("tool_calls.jsonl"),
                    "semantic_provenance": self.store.read_jsonl(
                        "semantic_provenance.jsonl"
                    ),
                }
            )
        message = next(
            (
                item
                for item in self.store.read_jsonl("messages.jsonl")
                if item.get("id") == message_id
            ),
            None,
        )
        if not message:
            return error("message not found")
        trace_id = str(message.get("trace_id") or "")
        return ok(
            {
                "message": message,
                "trace_events": self.store.events_for_trace(trace_id),
                "context_segments": [
                    item
                    for item in self.store.read_jsonl("context_segments.jsonl")
                    if item.get("trace_id") == trace_id
                ],
                "tool_calls": [
                    item
                    for item in self.store.read_jsonl("tool_calls.jsonl")
                    if item.get("trace_id") == trace_id
                ],
                "semantic_provenance": [
                    item
                    for item in self.store.read_jsonl("semantic_provenance.jsonl")
                    if item.get("message_id") == message_id
                ],
            }
        )

    async def clear(self) -> dict[str, Any]:
        data = await request.get_json(silent=True) or {}
        scope = str(data.get("scope") or "all")
        if scope != "all":
            return error("only scope=all is implemented in the MVP")
        deleted = await self.store.clear_all()
        return ok({"deleted": deleted})

    async def provenance(self) -> dict[str, Any]:
        analyzer = SemanticProvenanceAnalyzer(self.store, self.plugin.config)
        if request.method == "GET":
            message_id = str(request.args.get("id") or "").strip()
            if not message_id:
                return error("missing id")
            result = await analyzer.latest_for_message(message_id)
            return ok({"result": result, "status": "completed" if result else "empty"})

        data = await request.get_json(silent=True) or {}
        message_id = str(data.get("id") or data.get("message_id") or "").strip()
        if not message_id:
            return error("missing id")
        try:
            result = await analyzer.analyze(
                message_id=message_id,
                top_k=int(data.get("top_k") or 5),
                mode=str(data.get("mode") or "standard"),
                force=bool(data.get("force", False)),
                options=data.get("options")
                if isinstance(data.get("options"), dict)
                else {},
            )
        except Exception as exc:
            return error(str(exc))
        return ok(
            {
                "run_id": result.get("id"),
                "status": result.get("status", "completed"),
                "result": result,
            }
        )

    async def provenance_run(self) -> dict[str, Any]:
        run_id = str(request.args.get("id") or "").strip()
        if not run_id:
            return error("missing id")
        analyzer = SemanticProvenanceAnalyzer(self.store, self.plugin.config)
        result = await analyzer.run_detail(run_id)
        if not result:
            return error("run not found")
        return ok(result)

    async def provenance_clear(self) -> dict[str, Any]:
        data = await request.get_json(silent=True) or {}
        message_id = str(data.get("message_id") or data.get("id") or "").strip()
        analyzer = SemanticProvenanceAnalyzer(self.store, self.plugin.config)
        result = await analyzer.clear(message_id)
        return ok(result)


def _int_arg(name: str, default: int) -> int:
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
