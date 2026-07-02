from __future__ import annotations

import contextvars
import inspect
import time
import traceback
import uuid
from collections.abc import Callable
from copy import deepcopy
from typing import Any

from astrbot.api import logger
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.platform import Platform
from astrbot.core.provider.provider import Provider
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    star_handlers_registry,
)

TraceConsumer = Callable[[dict[str, Any]], None]

_MAX_DIFF_TEXT = 1200
_MAX_STREAM_CHUNKS = 200
_SESSION_TRACE_TTL = 300.0
_ACTIVE_EVENT: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "message_trace_active_event",
    default=None,
)
_SESSION_TRACE_IDS: dict[str, tuple[str, float]] = {}


# ---------------------------------------------------------------------------
# snapshot / diff / serialize helpers
#
# These are pure utilities ported from the former core helper so that the
# plugin no longer depends on ``astrbot.core.utils.plugin_trace``.  They only
# read object state and build JSON-friendly snapshots; nothing here performs
# network or disk IO.
# ---------------------------------------------------------------------------


def safe_jsonable(value: Any, *, max_depth: int = 6) -> Any:
    return _safe_jsonable(value, max_depth=max_depth, seen=set())


def snapshot_event(event: Any, args: tuple[Any, ...] = ()) -> dict[str, Any]:
    """Capture event state that can affect conversation behavior."""
    return {
        "time": time.time(),
        "event": _event_identity(event),
        "stopped": _safe_call(event, "is_stopped", False),
        "call_llm": getattr(event, "call_llm", None),
        "has_send_oper": getattr(event, "_has_send_oper", None),
        "extras": safe_jsonable(_safe_call(event, "get_extra", {}), max_depth=5),
        "result": _serialize_result(_safe_call(event, "get_result", None)),
        "args": [_serialize_trace_arg(arg) for arg in args],
    }


def diff_snapshots(
    before: dict[str, Any], after: dict[str, Any]
) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    _diff_value("", before, after, diffs)
    return diffs


def _diff_value(
    path: str, before: Any, after: Any, diffs: list[dict[str, Any]]
) -> None:
    if before == after:
        return

    if isinstance(before, dict) and isinstance(after, dict):
        keys = sorted(set(before) | set(after))
        for key in keys:
            child_path = f"{path}.{key}" if path else str(key)
            if key not in before:
                diffs.append(
                    {"path": child_path, "type": "added", "after": _shorten(after[key])}
                )
            elif key not in after:
                diffs.append(
                    {
                        "path": child_path,
                        "type": "removed",
                        "before": _shorten(before[key]),
                    }
                )
            else:
                _diff_value(child_path, before[key], after[key], diffs)
        return

    if isinstance(before, list) and isinstance(after, list):
        common = min(len(before), len(after))
        for idx in range(common):
            _diff_value(f"{path}[{idx}]", before[idx], after[idx], diffs)
        for idx in range(common, len(after)):
            diffs.append(
                {
                    "path": f"{path}[{idx}]",
                    "type": "added",
                    "after": _shorten(after[idx]),
                }
            )
        for idx in range(common, len(before)):
            diffs.append(
                {
                    "path": f"{path}[{idx}]",
                    "type": "removed",
                    "before": _shorten(before[idx]),
                }
            )
        return

    diffs.append(
        {
            "path": path or "$",
            "type": "changed",
            "before": _shorten(before),
            "after": _shorten(after),
        }
    )


def _event_trace_id(event: Any) -> str:
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra):
        try:
            trace_id = get_extra("_message_trace_trace_id", "")
            if isinstance(trace_id, str) and trace_id:
                return trace_id
        except Exception:
            pass
    trace = getattr(event, "trace", None)
    span_id = getattr(trace, "span_id", None)
    if isinstance(span_id, str) and span_id:
        return span_id
    return str(id(event))


def _remember_event_trace(event: Any) -> str:
    trace_id = _event_trace_id(event)
    session_id = str(getattr(event, "unified_msg_origin", "") or "")
    if session_id:
        _SESSION_TRACE_IDS[session_id] = (trace_id, time.time())
        _trim_session_trace_ids()
    return trace_id


def remember_event_trace(event: Any) -> str:
    return _remember_event_trace(event)


def _trace_id_from_session(session: Any, *, fallback_prefix: str) -> str:
    session_text = str(session or "")
    if session_text:
        remembered = _SESSION_TRACE_IDS.get(session_text)
        if remembered and time.time() - remembered[1] <= _SESSION_TRACE_TTL:
            return remembered[0]
        trace_id = f"{fallback_prefix}_{uuid.uuid4().hex}"
        _SESSION_TRACE_IDS[session_text] = (trace_id, time.time())
        _trim_session_trace_ids()
        return trace_id
    return f"{fallback_prefix}_{uuid.uuid4().hex}"


def _trim_session_trace_ids() -> None:
    now = time.time()
    stale = [
        session_id
        for session_id, (_, updated_at) in _SESSION_TRACE_IDS.items()
        if now - updated_at > _SESSION_TRACE_TTL
    ]
    for session_id in stale:
        _SESSION_TRACE_IDS.pop(session_id, None)
    overflow = len(_SESSION_TRACE_IDS) - 2000
    if overflow > 0:
        for session_id in list(_SESSION_TRACE_IDS)[:overflow]:
            _SESSION_TRACE_IDS.pop(session_id, None)


def _event_identity(event: Any) -> dict[str, Any]:
    return {
        "platform_id": _safe_call(event, "get_platform_id", ""),
        "platform_name": _safe_call(event, "get_platform_name", ""),
        "message_type": str(_safe_call(event, "get_message_type", "")),
        "unified_msg_origin": getattr(event, "unified_msg_origin", ""),
        "session_id": getattr(event, "session_id", ""),
        "group_id": _safe_call(event, "get_group_id", ""),
        "sender_id": _safe_call(event, "get_sender_id", ""),
        "sender_name": _safe_call(event, "get_sender_name", ""),
        "message_str": getattr(event, "message_str", ""),
        "message_outline": _safe_call(event, "get_message_outline", ""),
        "is_at_or_wake_command": getattr(event, "is_at_or_wake_command", False),
        "plugins_name": getattr(event, "plugins_name", None),
    }


def _serialize_trace_arg(arg: Any) -> Any:
    class_name = arg.__class__.__name__ if arg is not None else None
    if class_name == "ProviderRequest":
        return _serialize_provider_request(arg)
    if class_name == "LLMResponse":
        return _serialize_llm_response(arg)
    if class_name == "ContextWrapper":
        return _serialize_run_context(arg)
    if class_name == "FunctionTool":
        return _serialize_tool(arg)
    return {
        "class": class_name,
        "value": safe_jsonable(arg, max_depth=4),
    }


def _serialize_provider_request(req: Any) -> dict[str, Any]:
    conversation = getattr(req, "conversation", None)
    func_tool = getattr(req, "func_tool", None)
    tool_names: list[str] = []
    if func_tool is not None and hasattr(func_tool, "names"):
        try:
            tool_names = list(func_tool.names())
        except Exception:
            tool_names = []
    return {
        "class": "ProviderRequest",
        "prompt": getattr(req, "prompt", None),
        "session_id": getattr(req, "session_id", None),
        "image_urls": safe_jsonable(getattr(req, "image_urls", []), max_depth=3),
        "audio_urls": safe_jsonable(getattr(req, "audio_urls", []), max_depth=3),
        "extra_user_content_parts": safe_jsonable(
            getattr(req, "extra_user_content_parts", []),
            max_depth=6,
        ),
        "contexts": safe_jsonable(getattr(req, "contexts", []), max_depth=7),
        "system_prompt": getattr(req, "system_prompt", ""),
        "conversation": {
            "cid": getattr(conversation, "cid", None),
            "persona_id": getattr(conversation, "persona_id", None),
        }
        if conversation is not None
        else None,
        "tool_calls_result": safe_jsonable(
            getattr(req, "tool_calls_result", None),
            max_depth=6,
        ),
        "model": getattr(req, "model", None),
        "func_tool_names": tool_names,
    }


def _serialize_llm_response(response: Any) -> dict[str, Any]:
    return {
        "class": "LLMResponse",
        "role": getattr(response, "role", None),
        "completion_text": getattr(response, "completion_text", None),
        "result_chain": _serialize_message_chain(
            getattr(response, "result_chain", None)
        ),
        "tools_call_args": safe_jsonable(getattr(response, "tools_call_args", [])),
        "tools_call_name": safe_jsonable(getattr(response, "tools_call_name", [])),
        "tools_call_ids": safe_jsonable(getattr(response, "tools_call_ids", [])),
        "reasoning_content": getattr(response, "reasoning_content", None),
        "is_chunk": getattr(response, "is_chunk", None),
        "id": getattr(response, "id", None),
        "usage": safe_jsonable(getattr(response, "usage", None), max_depth=3),
    }


def _serialize_run_context(run_context: Any) -> dict[str, Any]:
    return {
        "class": "ContextWrapper",
        "messages": safe_jsonable(getattr(run_context, "messages", []), max_depth=7),
        "tool_call_timeout": getattr(run_context, "tool_call_timeout", None),
    }


def _serialize_tool(tool: Any) -> dict[str, Any]:
    return {
        "class": "FunctionTool",
        "name": getattr(tool, "name", None),
        "description": getattr(tool, "description", None),
    }


def _serialize_result(result: Any) -> Any:
    if result is None:
        return None
    return {
        "class": result.__class__.__name__,
        "result_type": str(getattr(result, "result_type", "")),
        "result_content_type": str(getattr(result, "result_content_type", "")),
        "chain": _serialize_message_chain(result),
        "plain_text": _safe_plain_text(result),
        "use_t2i": getattr(result, "use_t2i_", None),
        "use_markdown": getattr(result, "use_markdown_", None),
        "type": getattr(result, "type", None),
    }


def _serialize_message_chain(chain_or_result: Any) -> Any:
    if chain_or_result is None:
        return None
    chain = getattr(chain_or_result, "chain", None)
    if chain is None and isinstance(chain_or_result, list):
        chain = chain_or_result
    if chain is None:
        return safe_jsonable(chain_or_result, max_depth=4)
    return [_serialize_component(comp) for comp in chain]


def _serialize_component(comp: Any) -> dict[str, Any]:
    data: Any = None
    for method_name in ("model_dump", "dict", "toDict"):
        method = getattr(comp, method_name, None)
        if callable(method):
            try:
                data = method()
                break
            except Exception:
                data = None
    if data is None:
        data = getattr(comp, "__dict__", str(comp))
    return {
        "class": comp.__class__.__name__,
        "type": str(getattr(comp, "type", "")),
        "data": safe_jsonable(data, max_depth=5),
        "plain_text": getattr(comp, "text", None),
    }


def _safe_call(obj: Any, method_name: str, default: Any = None) -> Any:
    method = getattr(obj, method_name, None)
    if not callable(method):
        return default
    try:
        return method()
    except Exception:
        return default


def _safe_plain_text(result: Any) -> str:
    method = getattr(result, "get_plain_text", None)
    if not callable(method):
        return ""
    try:
        return method(with_other_comps_mark=True)
    except TypeError:
        try:
            return method()
        except Exception:
            return ""
    except Exception:
        return ""


def _error_payload(error: BaseException | None) -> dict[str, Any] | None:
    if error is None:
        return None
    return {
        "type": error.__class__.__name__,
        "message": str(error),
        "traceback": traceback.format_exc(),
    }


def _safe_jsonable(value: Any, *, max_depth: int, seen: set[int]) -> Any:
    if max_depth < 0:
        return _short_repr(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    value_id = id(value)
    if value_id in seen:
        return "[Circular]"
    seen.add(value_id)
    try:
        if isinstance(value, dict):
            return {
                str(k): _safe_jsonable(v, max_depth=max_depth - 1, seen=seen)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple, set)):
            return [
                _safe_jsonable(item, max_depth=max_depth - 1, seen=seen)
                for item in value
            ]
        if hasattr(value, "model_dump"):
            return _safe_jsonable(
                value.model_dump(), max_depth=max_depth - 1, seen=seen
            )
        if hasattr(value, "dict"):
            return _safe_jsonable(value.dict(), max_depth=max_depth - 1, seen=seen)
        if hasattr(value, "__dict__"):
            return _safe_jsonable(
                {
                    k: v
                    for k, v in vars(value).items()
                    if not callable(v) and not k.startswith("__")
                },
                max_depth=max_depth - 1,
                seen=seen,
            )
        return _short_repr(value)
    finally:
        seen.discard(value_id)


def _short_repr(value: Any) -> str:
    text = repr(value)
    return (
        text
        if len(text) <= _MAX_DIFF_TEXT
        else text[:_MAX_DIFF_TEXT] + "...[truncated]"
    )


def _shorten(value: Any) -> Any:
    try:
        copied = deepcopy(value)
    except Exception:
        return _short_repr(value)
    return _shorten_strings(copied)


def _shorten_strings(value: Any) -> Any:
    if isinstance(value, str):
        return (
            value
            if len(value) <= _MAX_DIFF_TEXT
            else value[:_MAX_DIFF_TEXT] + "...[truncated]"
        )
    if isinstance(value, list):
        return [_shorten_strings(item) for item in value[:30]]
    if isinstance(value, dict):
        return {k: _shorten_strings(v) for k, v in list(value.items())[:40]}
    return value


# ---------------------------------------------------------------------------
# Tracer: installs lightweight instrumentation entirely from within the plugin
# so that handler diffs, direct ``event.send()`` and ``send_by_session()``
# traffic can be observed without relying on any core trace module.
# ---------------------------------------------------------------------------


class Tracer:
    """Monkey-patches the clean core to emit trace payloads to a consumer.

    All patching code lives in the plugin folder. ``install`` wraps the hook
    handlers registered in ``star_handlers_registry`` and replaces the base
    ``send`` / ``send_streaming`` / ``send_by_session`` / ``Context`` helper /
    provider / local tool execution methods with thin wrappers that emit
    payloads. ``uninstall`` restores the originals.
    """

    def __init__(
        self,
        *,
        consumer: TraceConsumer,
        plugin_name: str,
        enabled_check: Callable[[], bool],
        capture_check: Callable[[str], bool] | None = None,
    ) -> None:
        self._consumer = consumer
        self._plugin_name = plugin_name
        self._enabled_check = enabled_check
        self._capture_check = capture_check or (lambda _name: True)
        self._installed = False
        self._wrapped: list[tuple[StarHandlerMetadata, Any]] = []
        self._orig_append: Any = None
        self._patched_methods: list[tuple[type[Any], str, Any]] = []
        self._orig_context_send_message: Any = None
        self._orig_context_llm_generate: Any = None
        self._orig_context_tool_loop_agent: Any = None
        self._orig_call_local_llm_tool: Any = None

    # -- lifecycle --------------------------------------------------------

    def install(self) -> None:
        if self._installed:
            return

        for handler in list(star_handlers_registry._handlers):
            self._wrap_handler(handler)

        self._orig_append = star_handlers_registry.append
        star_handlers_registry.append = self._patched_append

        self._patch_event_send_methods()
        self._patch_platform_send_methods()
        self._patch_provider_methods()
        self._patch_local_tool_executor()

        from astrbot.core.star.context import Context

        self._orig_context_send_message = Context.send_message
        Context.send_message = self._make_patched_context_send_message(
            self._orig_context_send_message
        )
        self._orig_context_llm_generate = Context.llm_generate
        Context.llm_generate = self._make_patched_context_llm_generate(
            self._orig_context_llm_generate
        )
        self._orig_context_tool_loop_agent = Context.tool_loop_agent
        Context.tool_loop_agent = self._make_patched_context_tool_loop_agent(
            self._orig_context_tool_loop_agent
        )

        self._installed = True
        logger.debug("[message_trace] tracer installed")

    def uninstall(self) -> None:
        if not self._installed:
            return

        if self._orig_append is not None:
            # Remove the instance attribute we added so the original class
            # method is revealed again.
            star_handlers_registry.__dict__.pop("append", None)
            self._orig_append = None

        for handler, original in self._wrapped:
            current = handler.handler
            if getattr(current, "_mt_original", None) is original:
                handler.handler = original
        self._wrapped.clear()

        for cls, method_name, original in reversed(self._patched_methods):
            current = getattr(cls, method_name, None)
            if getattr(current, "_mt_original", None) is original:
                setattr(cls, method_name, original)
        self._patched_methods.clear()

        if self._orig_context_send_message is not None:
            from astrbot.core.star.context import Context

            Context.send_message = self._orig_context_send_message
            self._orig_context_send_message = None
            if self._orig_context_llm_generate is not None:
                Context.llm_generate = self._orig_context_llm_generate
                self._orig_context_llm_generate = None
            if self._orig_context_tool_loop_agent is not None:
                Context.tool_loop_agent = self._orig_context_tool_loop_agent
                self._orig_context_tool_loop_agent = None

        if self._orig_call_local_llm_tool is not None:
            try:
                import astrbot.core.astr_agent_tool_exec as tool_exec

                tool_exec.call_local_llm_tool = self._orig_call_local_llm_tool
            except Exception:
                logger.debug(
                    "[message_trace] failed to restore local tool executor",
                    exc_info=True,
                )
            self._orig_call_local_llm_tool = None

        self._installed = False
        logger.debug("[message_trace] tracer uninstalled")

    # -- handler wrapping -------------------------------------------------

    def _is_self_handler(self, handler: StarHandlerMetadata) -> bool:
        try:
            md = star_map.get(handler.handler_module_path)
            return md is not None and md.name == self._plugin_name
        except Exception:
            return False

    def _handler_capture_enabled(self, hook_type: Any) -> bool:
        if hook_type == EventType.AdapterMessageEvent:
            return self._capture_check("capture_adapter_handler_diffs")
        if hook_type == getattr(EventType, "OnCallingFuncToolEvent", None):
            return self._capture_check("capture_tool_handler_diffs")
        return True

    def _wrap_handler(self, handler: StarHandlerMetadata) -> None:
        original = handler.handler
        if getattr(original, "_mt_wrapped", False):
            return
        if self._is_self_handler(handler):
            return

        hook_type = handler.event_type
        tracer = self
        preserve_yield_protocol = handler.event_type == EventType.AdapterMessageEvent

        if preserve_yield_protocol:

            def wrapped(event: Any, *args: Any, **kwargs: Any) -> Any:
                ready = original(event, *args, **kwargs)
                if inspect.isasyncgen(ready):
                    return tracer._trace_async_generator_handler(
                        ready,
                        event=event,
                        args=args,
                        hook_type=hook_type,
                        handler=handler,
                    )
                if inspect.isawaitable(ready):
                    return tracer._trace_coroutine_handler(
                        ready,
                        event=event,
                        args=args,
                        hook_type=hook_type,
                        handler=handler,
                    )
                return ready

        else:

            async def wrapped(event: Any, *args: Any, **kwargs: Any) -> Any:
                if not tracer._enabled_check() or not tracer._handler_capture_enabled(
                    hook_type
                ):
                    return await original(event, *args, **kwargs)
                started_at = time.time()
                before = snapshot_event(event, args)
                _remember_event_trace(event)
                token = _ACTIVE_EVENT.set(event)
                error: BaseException | None = None
                try:
                    return await original(event, *args, **kwargs)
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    _ACTIVE_EVENT.reset(token)
                    after = snapshot_event(event, args)
                    tracer._emit_handler_trace(
                        event=event,
                        hook_type=hook_type,
                        handler=handler,
                        before=before,
                        after=after,
                        started_at=started_at,
                        error=error,
                    )

        wrapped._mt_wrapped = True
        wrapped._mt_original = original
        handler.handler = wrapped
        self._wrapped.append((handler, original))

    async def _trace_coroutine_handler(
        self,
        ready: Any,
        *,
        event: Any,
        args: tuple[Any, ...],
        hook_type: Any,
        handler: StarHandlerMetadata,
    ) -> Any:
        if not self._enabled_check() or not self._handler_capture_enabled(hook_type):
            return await ready
        started_at = time.time()
        before = snapshot_event(event, args)
        _remember_event_trace(event)
        token = _ACTIVE_EVENT.set(event)
        error: BaseException | None = None
        try:
            return await ready
        except BaseException as exc:
            error = exc
            raise
        finally:
            _ACTIVE_EVENT.reset(token)
            after = snapshot_event(event, args)
            self._emit_handler_trace(
                event=event,
                hook_type=hook_type,
                handler=handler,
                before=before,
                after=after,
                started_at=started_at,
                error=error,
            )

    async def _trace_async_generator_handler(
        self,
        ready: Any,
        *,
        event: Any,
        args: tuple[Any, ...],
        hook_type: Any,
        handler: StarHandlerMetadata,
    ) -> Any:
        if not self._enabled_check() or not self._handler_capture_enabled(hook_type):
            async for item in ready:
                yield item
            return
        started_at = time.time()
        before = snapshot_event(event, args)
        _remember_event_trace(event)
        token = _ACTIVE_EVENT.set(event)
        error: BaseException | None = None
        try:
            async for item in ready:
                yield item
        except BaseException as exc:
            error = exc
            raise
        finally:
            _ACTIVE_EVENT.reset(token)
            after = snapshot_event(event, args)
            self._emit_handler_trace(
                event=event,
                hook_type=hook_type,
                handler=handler,
                before=before,
                after=after,
                started_at=started_at,
                error=error,
            )

    def _patched_append(self, handler: StarHandlerMetadata) -> None:
        self._orig_append(handler)
        self._wrap_handler(handler)

    # -- send / session patches ------------------------------------------

    def _walk_subclasses(self, cls: type[Any]) -> list[type[Any]]:
        classes = [cls]
        for subcls in cls.__subclasses__():
            classes.extend(self._walk_subclasses(subcls))
        return classes

    def _patch_method(
        self, cls: type[Any], method_name: str, factory: Callable[[Any], Any]
    ) -> None:
        original = cls.__dict__.get(method_name)
        if original is None or getattr(original, "_mt_wrapped", False):
            return
        patched = factory(original)
        patched._mt_wrapped = True
        patched._mt_original = original
        setattr(cls, method_name, patched)
        self._patched_methods.append((cls, method_name, original))

    def _patch_event_send_methods(self) -> None:
        for cls in self._walk_subclasses(AstrMessageEvent):
            self._patch_method(cls, "send", self._make_patched_send)
            self._patch_method(cls, "send_streaming", self._make_patched_send_streaming)

    def _patch_platform_send_methods(self) -> None:
        for cls in self._walk_subclasses(Platform):
            self._patch_method(
                cls,
                "send_by_session",
                self._make_patched_platform_send_by_session,
            )

    def _patch_provider_methods(self) -> None:
        for cls in self._walk_subclasses(Provider):
            self._patch_method(cls, "text_chat", self._make_patched_provider_text_chat)
            self._patch_method(
                cls,
                "text_chat_stream",
                self._make_patched_provider_text_chat_stream,
            )

    def _patch_local_tool_executor(self) -> None:
        try:
            import astrbot.core.astr_agent_tool_exec as tool_exec
        except Exception:
            logger.debug(
                "[message_trace] failed to import local tool executor",
                exc_info=True,
            )
            return
        original = getattr(tool_exec, "call_local_llm_tool", None)
        if original is None or getattr(original, "_mt_wrapped", False):
            return
        patched = self._make_patched_call_local_llm_tool(original)
        patched._mt_wrapped = True
        patched._mt_original = original
        tool_exec.call_local_llm_tool = patched
        self._orig_call_local_llm_tool = original

    def _make_patched_send(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_send(event: Any, *args: Any, **kwargs: Any) -> Any:
            result = await orig(event, *args, **kwargs)
            if tracer._enabled_check():
                _remember_event_trace(event)
                message = args[0] if args else kwargs.get("message")
                tracer._emit_send_trace(event=event, kind="send", message=message)
            return result

        return patched_send

    def _make_patched_send_streaming(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_send_streaming(event: Any, *args: Any, **kwargs: Any) -> Any:
            result = await orig(event, *args, **kwargs)
            if tracer._enabled_check():
                _remember_event_trace(event)
                use_fallback = kwargs.get(
                    "use_fallback",
                    args[1] if len(args) > 1 else False,
                )
                tracer._emit_send_trace(
                    event=event,
                    kind="send_streaming",
                    message=None,
                    use_fallback=use_fallback,
                )
            return result

        return patched_send_streaming

    def _make_patched_platform_send_by_session(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_send_by_session(
            platform: Any, *args: Any, **kwargs: Any
        ) -> Any:
            result = await orig(platform, *args, **kwargs)
            if tracer._enabled_check():
                session = args[0] if args else kwargs.get("session")
                message_chain = (
                    args[1] if len(args) > 1 else kwargs.get("message_chain")
                )
                tracer._emit_session_send_trace(
                    platform=platform,
                    session=session,
                    message=message_chain,
                    status="sent",
                )
            return result

        return patched_send_by_session

    def _make_patched_context_send_message(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_send_message(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            session = args[0] if args else kwargs.get("session")
            message_chain = args[1] if len(args) > 1 else kwargs.get("message_chain")
            try:
                result = await orig(ctx, *args, **kwargs)
                if tracer._enabled_check() and result is False:
                    tracer._emit_session_send_trace(
                        platform=None,
                        session=session,
                        message=message_chain,
                        status="failed",
                        error="Context.send_message returned False",
                    )
                return result
            except Exception as exc:
                if tracer._enabled_check():
                    tracer._emit_session_send_trace(
                        platform=None,
                        session=session,
                        message=message_chain,
                        status="failed",
                        error=str(exc),
                    )
                raise

        return patched_send_message

    def _make_patched_context_llm_generate(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_llm_generate(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            started_at = time.time()
            error: BaseException | None = None
            try:
                response = await orig(ctx, *args, **kwargs)
                return response
            except BaseException as exc:
                error = exc
                raise
            finally:
                if tracer._enabled_check() and tracer._capture_check(
                    "capture_direct_provider_calls"
                ):
                    tracer._emit_context_llm_trace(
                        kind="context_llm_generate",
                        ctx=ctx,
                        args=args,
                        kwargs=kwargs,
                        started_at=started_at,
                        response=locals().get("response"),
                        error=error,
                    )

        return patched_llm_generate

    def _make_patched_context_tool_loop_agent(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_tool_loop_agent(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            call_kwargs = dict(kwargs)
            event = call_kwargs.get("event")
            token = None
            if event is not None:
                _remember_event_trace(event)
                token = _ACTIVE_EVENT.set(event)
            if call_kwargs.get("agent_hooks") is None:
                try:
                    from astrbot.core.astr_agent_hooks import MainAgentHooks

                    call_kwargs["agent_hooks"] = MainAgentHooks()
                except Exception:
                    logger.debug(
                        "[message_trace] failed to inject MainAgentHooks",
                        exc_info=True,
                    )
            started_at = time.time()
            error: BaseException | None = None
            try:
                response = await orig(ctx, *args, **call_kwargs)
                return response
            except BaseException as exc:
                error = exc
                raise
            finally:
                if token is not None:
                    _ACTIVE_EVENT.reset(token)
                if tracer._enabled_check() and tracer._capture_check(
                    "capture_direct_provider_calls"
                ):
                    tracer._emit_context_llm_trace(
                        kind="context_tool_loop_agent",
                        ctx=ctx,
                        args=args,
                        kwargs=call_kwargs,
                        started_at=started_at,
                        response=locals().get("response"),
                        error=error,
                    )

        return patched_tool_loop_agent

    def _make_patched_provider_text_chat(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        async def patched_text_chat(provider: Any, *args: Any, **kwargs: Any) -> Any:
            started_at = time.time()
            error: BaseException | None = None
            try:
                response = await orig(provider, *args, **kwargs)
                return response
            except BaseException as exc:
                error = exc
                raise
            finally:
                if tracer._enabled_check() and tracer._capture_check(
                    "capture_direct_provider_calls"
                ):
                    tracer._emit_provider_call_trace(
                        provider=provider,
                        kind="text_chat",
                        args=args,
                        kwargs=kwargs,
                        started_at=started_at,
                        response=locals().get("response"),
                        error=error,
                    )

        return patched_text_chat

    def _make_patched_provider_text_chat_stream(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        def patched_text_chat_stream(provider: Any, *args: Any, **kwargs: Any) -> Any:
            ready = orig(provider, *args, **kwargs)

            async def traced_stream() -> Any:
                started_at = time.time()
                chunks: list[Any] = []
                chunk_count = 0
                response = None
                error: BaseException | None = None
                stream = ready
                try:
                    if inspect.isawaitable(stream):
                        stream = await stream
                    async for response in stream:
                        chunk_count += 1
                        if (
                            tracer._capture_check("capture_stream_chunks")
                            and len(chunks) < _MAX_STREAM_CHUNKS
                        ):
                            chunks.append(_serialize_llm_response(response))
                        yield response
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    if tracer._enabled_check() and tracer._capture_check(
                        "capture_direct_provider_calls"
                    ):
                        tracer._emit_provider_call_trace(
                            provider=provider,
                            kind="text_chat_stream",
                            args=args,
                            kwargs=kwargs,
                            started_at=started_at,
                            response=response,
                            error=error,
                            stream_chunks=chunks,
                            stream_chunk_count=chunk_count,
                        )

            return traced_stream()

        return patched_text_chat_stream

    def _make_patched_call_local_llm_tool(self, orig: Any) -> Callable[..., Any]:
        tracer = self

        def patched_call_local_llm_tool(
            context: Any,
            handler: Any,
            method_name: str,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            ready = orig(context, handler, method_name, *args, **kwargs)

            async def traced_tool_call() -> Any:
                event = getattr(getattr(context, "context", None), "event", None)
                if (
                    event is None
                    or not tracer._enabled_check()
                    or not tracer._capture_check("capture_tool_handler_diffs")
                ):
                    async for item in ready:
                        yield item
                    return
                started_at = time.time()
                before = snapshot_event(event, args)
                _remember_event_trace(event)
                token = _ACTIVE_EVENT.set(event)
                error: BaseException | None = None
                try:
                    async for item in ready:
                        yield item
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    _ACTIVE_EVENT.reset(token)
                    after = snapshot_event(event, args)
                    tracer._emit_tool_handler_trace(
                        event=event,
                        handler=handler,
                        method_name=method_name,
                        before=before,
                        after=after,
                        started_at=started_at,
                        error=error,
                    )

            return traced_tool_call()

        return patched_call_local_llm_tool

    # -- payload builders -------------------------------------------------

    def _dispatch(self, payload: dict[str, Any]) -> None:
        try:
            self._consumer(payload)
        except Exception:
            logger.warning("[message_trace] trace consumer failed", exc_info=True)

    def _emit_handler_trace(
        self,
        *,
        event: Any,
        hook_type: Any,
        handler: StarHandlerMetadata,
        before: dict[str, Any],
        after: dict[str, Any],
        started_at: float,
        error: BaseException | None = None,
    ) -> None:
        plugin_name = None
        plugin_display_name = None
        try:
            md = star_map.get(handler.handler_module_path)
            if md:
                plugin_name = md.name
                plugin_display_name = md.display_name
        except Exception:
            plugin_name = None

        extras = getattr(handler, "extras_configs", None)
        payload = {
            "type": "handler_trace",
            "trace_id": _event_trace_id(event),
            "hook_type": getattr(hook_type, "name", str(hook_type)),
            "plugin_name": plugin_name,
            "plugin_display_name": plugin_display_name,
            "handler_name": getattr(handler, "handler_name", None)
            or getattr(getattr(handler, "handler", None), "__name__", None),
            "handler_full_name": getattr(handler, "handler_full_name", None),
            "handler_module_path": getattr(handler, "handler_module_path", None),
            "priority": extras.get("priority") if extras else None,
            "started_at": started_at,
            "ended_at": time.time(),
            "duration_ms": int((time.time() - started_at) * 1000),
            "before": before,
            "after": after,
            "diffs": diff_snapshots(before, after),
            "error": _error_payload(error),
        }
        self._dispatch(payload)

    def _emit_tool_handler_trace(
        self,
        *,
        event: Any,
        handler: Any,
        method_name: str,
        before: dict[str, Any],
        after: dict[str, Any],
        started_at: float,
        error: BaseException | None = None,
    ) -> None:
        handler_name = getattr(handler, "__name__", None) or getattr(
            handler,
            "__qualname__",
            None,
        )
        payload = {
            "type": "handler_trace",
            "trace_id": _remember_event_trace(event),
            "hook_type": "OnCallingFuncToolEvent",
            "plugin_name": getattr(handler, "__module__", "") or "local_tool",
            "plugin_display_name": "",
            "handler_name": handler_name or method_name,
            "handler_full_name": f"{getattr(handler, '__module__', '')}.{handler_name}",
            "handler_module_path": getattr(handler, "__module__", ""),
            "priority": None,
            "started_at": started_at,
            "ended_at": time.time(),
            "duration_ms": int((time.time() - started_at) * 1000),
            "before": before,
            "after": after,
            "diffs": diff_snapshots(before, after),
            "error": _error_payload(error),
        }
        self._dispatch(payload)

    def _emit_send_trace(
        self,
        *,
        event: Any,
        kind: str,
        message: Any = None,
        use_fallback: bool | None = None,
    ) -> None:
        payload = {
            "type": "send_trace",
            "trace_id": _remember_event_trace(event),
            "kind": kind,
            "time": time.time(),
            "event": _event_identity(event),
            "message": _serialize_message_chain(message),
            "use_fallback": use_fallback,
            "result": _serialize_result(_safe_call(event, "get_result", None)),
            "extras": safe_jsonable(_safe_call(event, "get_extra", {}), max_depth=4),
        }
        self._dispatch(payload)

    def _emit_session_send_trace(
        self,
        *,
        platform: Any,
        session: Any,
        message: Any = None,
        status: str = "sent",
        error: str = "",
    ) -> None:
        meta = None
        try:
            meta = platform.meta() if platform is not None else None
        except Exception:
            meta = None
        session_text = str(session or "")
        payload = {
            "type": "session_send_trace",
            "trace_id": _trace_id_from_session(
                session_text,
                fallback_prefix="session_send",
            ),
            "kind": "send_by_session",
            "time": time.time(),
            "status": status,
            "error": error,
            "platform": {
                "id": getattr(meta, "id", "") if meta else "",
                "name": getattr(meta, "name", "") if meta else "",
                "display_name": getattr(meta, "adapter_display_name", "")
                if meta
                else "",
            },
            "session": {
                "unified_msg_origin": session_text,
                "platform_name": getattr(session, "platform_name", ""),
                "platform_id": getattr(session, "platform_id", ""),
                "message_type": str(getattr(session, "message_type", "")),
                "session_id": getattr(session, "session_id", ""),
            },
            "message": _serialize_message_chain(message),
        }
        self._dispatch(payload)

    def _emit_provider_call_trace(
        self,
        *,
        provider: Any,
        kind: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        started_at: float,
        response: Any = None,
        error: BaseException | None = None,
        stream_chunks: list[Any] | None = None,
        stream_chunk_count: int = 0,
    ) -> None:
        trace_id = self._trace_id_for_provider_call(args, kwargs)
        payload = {
            "type": "provider_call_trace",
            "trace_id": trace_id,
            "kind": kind,
            "started_at": started_at,
            "ended_at": time.time(),
            "duration_ms": int((time.time() - started_at) * 1000),
            "provider": self._provider_meta(provider),
            "request": self._provider_request_from_call(args, kwargs),
            "response": _serialize_llm_response(response) if response else None,
            "stream": {
                "chunk_count": stream_chunk_count,
                "captured_chunks": stream_chunks or [],
                "truncated": stream_chunk_count > len(stream_chunks or []),
            },
            "status": "error" if error else "ok",
            "error": _error_payload(error),
            "active_event": _event_identity(_ACTIVE_EVENT.get(None))
            if _ACTIVE_EVENT.get(None) is not None
            else None,
        }
        self._dispatch(payload)

    def _emit_context_llm_trace(
        self,
        *,
        kind: str,
        ctx: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        started_at: float,
        response: Any = None,
        error: BaseException | None = None,
    ) -> None:
        event = kwargs.get("event") or _ACTIVE_EVENT.get(None)
        trace_id = (
            _remember_event_trace(event)
            if event is not None
            else _trace_id_from_session(
                kwargs.get("session_id") or kwargs.get("chat_provider_id"),
                fallback_prefix=kind,
            )
        )
        payload = {
            "type": "context_llm_trace",
            "trace_id": trace_id,
            "kind": kind,
            "started_at": started_at,
            "ended_at": time.time(),
            "duration_ms": int((time.time() - started_at) * 1000),
            "context": {
                "class": ctx.__class__.__name__ if ctx is not None else None,
            },
            "request": self._provider_request_from_call(args, kwargs),
            "response": _serialize_llm_response(response) if response else None,
            "status": "error" if error else "ok",
            "error": _error_payload(error),
        }
        self._dispatch(payload)

    def _trace_id_for_provider_call(
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> str:
        event = _ACTIVE_EVENT.get(None)
        if event is not None:
            return _remember_event_trace(event)
        session_id = kwargs.get("session_id")
        if not session_id and len(args) > 1:
            session_id = args[1]
        return _trace_id_from_session(session_id, fallback_prefix="provider_call")

    def _provider_meta(self, provider: Any) -> dict[str, Any]:
        try:
            meta = provider.meta()
        except Exception:
            meta = None
        return {
            "class": provider.__class__.__name__ if provider is not None else None,
            "id": getattr(meta, "id", "") if meta else "",
            "name": getattr(meta, "name", "") if meta else "",
            "model": getattr(meta, "model", "") if meta else "",
            "type": getattr(meta, "type", "") if meta else "",
        }

    def _provider_request_from_call(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        names = [
            "prompt",
            "session_id",
            "image_urls",
            "audio_urls",
            "func_tool",
            "contexts",
            "system_prompt",
            "tool_calls_result",
            "model",
            "extra_user_content_parts",
            "tool_choice",
            "request_max_retries",
        ]
        positional = {
            name: args[index] for index, name in enumerate(names[: len(args)])
        }
        merged = {**positional, **kwargs}
        if merged.get("func_tool") is None and merged.get("tools") is not None:
            merged["func_tool"] = merged.get("tools")
        return {
            "args": safe_jsonable(args, max_depth=5),
            "kwargs": safe_jsonable(kwargs, max_depth=7),
            "prompt": merged.get("prompt"),
            "session_id": merged.get("session_id"),
            "image_urls": safe_jsonable(merged.get("image_urls") or [], max_depth=3),
            "audio_urls": safe_jsonable(merged.get("audio_urls") or [], max_depth=3),
            "func_tool": _serialize_tool(merged.get("func_tool")),
            "contexts": safe_jsonable(merged.get("contexts") or [], max_depth=7),
            "system_prompt": merged.get("system_prompt") or "",
            "tool_calls_result": safe_jsonable(
                merged.get("tool_calls_result") or [],
                max_depth=6,
            ),
            "model": merged.get("model"),
            "extra_user_content_parts": safe_jsonable(
                merged.get("extra_user_content_parts") or [],
                max_depth=5,
            ),
            "tool_choice": merged.get("tool_choice"),
            "request_max_retries": merged.get("request_max_retries"),
        }
