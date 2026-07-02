from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .models import new_id, now_ts


class TraceStore:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.payload_dir = self.data_dir / "payloads"
        self._lock = asyncio.Lock()

    def ensure(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.payload_dir.mkdir(parents=True, exist_ok=True)

    async def append_jsonl(self, name: str, item: dict[str, Any]) -> None:
        self.ensure()
        item = dict(item)
        item.setdefault("id", new_id("evt"))
        item.setdefault("timestamp", now_ts())
        line = json.dumps(item, ensure_ascii=False, default=str)
        path = self.data_dir / name
        async with self._lock:
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    async def write_payload(
        self, trace_id: str, filename: str, payload: dict[str, Any]
    ) -> str:
        self.ensure()
        safe_trace_id = trace_id.replace("\\", "_").replace("/", "_")
        safe_filename = filename.replace("\\", "_").replace("/", "_")
        trace_dir = self.payload_dir / safe_trace_id
        trace_dir.mkdir(parents=True, exist_ok=True)
        path = trace_dir / safe_filename
        async with self._lock:
            with path.open("w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        return str(path.relative_to(self.data_dir))

    def read_jsonl(self, name: str) -> list[dict[str, Any]]:
        path = self.data_dir / name
        if not path.exists():
            return []
        items = []
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    items.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    logger.warning(
                        "[message_trace] skip broken jsonl line in %s: %s", path, exc
                    )
        return items

    def read_payload(self, payload_ref: str) -> dict[str, Any]:
        if not payload_ref:
            return {}
        path = (self.data_dir / payload_ref).resolve(strict=False)
        try:
            path.relative_to(self.data_dir.resolve(strict=False))
        except ValueError:
            return {}
        if not path.exists():
            return {}
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)

    async def clear_all(self) -> int:
        self.ensure()
        deleted = 0
        async with self._lock:
            for path in self.data_dir.glob("*.jsonl"):
                try:
                    path.unlink()
                    deleted += 1
                except OSError:
                    logger.warning("[message_trace] failed to delete %s", path)
            if self.payload_dir.exists():
                for path in sorted(self.payload_dir.rglob("*"), reverse=True):
                    try:
                        if path.is_file():
                            path.unlink()
                            deleted += 1
                        elif path.is_dir() and path != self.payload_dir:
                            path.rmdir()
                    except OSError:
                        logger.warning("[message_trace] failed to delete %s", path)
        return deleted

    def list_messages(
        self, *, page: int = 1, page_size: int = 50, q: str = ""
    ) -> dict[str, Any]:
        page = max(1, int(page or 1))
        page_size = min(200, max(1, int(page_size or 50)))
        messages = list(reversed(self.read_jsonl("messages.jsonl")))
        recent_session_sends: dict[str, float] = {}
        deduped_messages = []
        for item in messages:
            if item.get("source") == "session_send":
                session = item.get("session") or {}
                output = item.get("output") or {}
                plain_text = " ".join(str(output.get("plain_text") or "").split())
                session_key = str(
                    session.get("unified_msg_origin") or session.get("session_id") or ""
                )
                dedupe_key = f"{session_key}:{plain_text}"
                timestamp = float(item.get("sent_at") or item.get("created_at") or 0)
                previous = recent_session_sends.get(dedupe_key)
                if previous is not None and abs(previous - timestamp) <= 2.0:
                    continue
                recent_session_sends[dedupe_key] = timestamp
            deduped_messages.append(item)
        messages = deduped_messages
        if q:
            needle = q.lower()
            messages = [
                item
                for item in messages
                if needle in json.dumps(item, ensure_ascii=False, default=str).lower()
            ]
        total = len(messages)
        start = (page - 1) * page_size
        return {
            "items": messages[start : start + page_size],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    def events_for_trace(self, trace_id: str) -> list[dict[str, Any]]:
        return [
            item
            for item in self.read_jsonl("trace_events.jsonl")
            if item.get("trace_id") == trace_id
        ]

    def context_for_message(
        self, message_id: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        message = next(
            (
                item
                for item in self.read_jsonl("messages.jsonl")
                if item.get("id") == message_id
            ),
            None,
        )
        if not message:
            return None, []
        trace_id = str(message.get("trace_id") or "")
        segments = [
            item
            for item in self.read_jsonl("context_segments.jsonl")
            if item.get("trace_id") == trace_id
        ]
        return message, segments
