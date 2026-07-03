from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from .models import new_id, now_ts
from .redaction import redact_data
from .serializers import safe_json
from .trace_store import TraceStore

WORD_RE = re.compile(r"[A-Za-z0-9_./:\\-]+|[\u4e00-\u9fff]")
ANCHOR_RE = re.compile(
    r"https?://\S+|[A-Za-z]:[\\/][^\s]+|[A-Za-z0-9_.-]+\.[A-Za-z0-9_.-]+"
    r"|v?\d+(?:\.\d+){1,4}|\d{4}-\d{1,2}-\d{1,2}|\d+(?:\.\d+)?%?"
)
SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")

CLAIM_TYPES = {
    "tool_result_claim",
    "memory_claim",
    "instruction_following",
    "style_cue",
    "format_decision",
    "action_decision",
    "factual_claim",
    "unclear",
}

SOURCE_PRIORITIES = {
    "tool_results": 0.96,
    "current_user_input": 0.9,
    "system_prompt": 0.78,
    "plugin_static_instructions": 0.76,
    "long_term_memory": 0.74,
    "semantic_memory": 0.74,
    "group_short_term_memory": 0.68,
    "short_term_memory": 0.62,
    "unknown": 0.45,
}

PROVENANCE_SCHEMA_VERSION = 2

OUTPUT_MIRROR_EVENT_TYPES = {
    "llm_response",
    "agent_done",
    "decorating_result",
    "message_sent",
    "send_trace",
    "session_send_trace",
}


@dataclass
class Source:
    source_id: str
    parent_segment_id: str
    source_type: str
    category: str
    source_plugin: str
    location: str
    index: int
    text: str
    metadata: dict[str, Any]
    timestamp: float


@dataclass
class Chunk:
    chunk_id: str
    source: Source
    text: str
    start_char: int
    end_char: int
    chunk_index: int


class SemanticProvenanceAnalyzer:
    """Local semantic provenance pipeline for one recorded message trace."""

    def __init__(self, store: TraceStore, config: dict[str, Any] | None = None) -> None:
        self.store = store
        self.config = config or {}

    async def latest_for_message(self, message_id: str) -> dict[str, Any] | None:
        runs = [
            item
            for item in self.store.read_jsonl("semantic_provenance.jsonl")
            if item.get("message_id") == message_id
            and item.get("schema_version") == PROVENANCE_SCHEMA_VERSION
        ]
        if not runs:
            return None
        return sorted(runs, key=lambda item: item.get("created_at", 0), reverse=True)[0]

    async def run_detail(self, run_id: str) -> dict[str, Any] | None:
        run = next(
            (
                item
                for item in self.store.read_jsonl("semantic_provenance.jsonl")
                if item.get("id") == run_id
            ),
            None,
        )
        if not run:
            return None
        payload = self.store.read_payload(str(run.get("payload_ref") or ""))
        return {"run": run, "payload": payload}

    async def clear(self, message_id: str = "") -> dict[str, Any]:
        kept = []
        deleted = 0
        for item in self.store.read_jsonl("semantic_provenance.jsonl"):
            if message_id and item.get("message_id") != message_id:
                kept.append(item)
            else:
                deleted += 1
        await self._rewrite_jsonl("semantic_provenance.jsonl", kept)
        kept_runs = []
        for item in self.store.read_jsonl("semantic_provenance_runs.jsonl"):
            if message_id and item.get("message_id") != message_id:
                kept_runs.append(item)
        if message_id:
            await self._rewrite_jsonl("semantic_provenance_runs.jsonl", kept_runs)
        else:
            await self._rewrite_jsonl("semantic_provenance_runs.jsonl", [])
        return {"deleted": deleted}

    async def analyze(
        self,
        *,
        message_id: str,
        top_k: int = 5,
        mode: str = "standard",
        force: bool = False,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        options = options or {}
        top_k = min(20, max(1, int(top_k or 5)))
        mode = mode if mode in {"quick", "standard", "deep"} else "standard"
        if not force:
            latest = await self.latest_for_message(message_id)
            if (
                latest
                and latest.get("mode") == mode
                and int(latest.get("top_k") or 0) == top_k
            ):
                return latest

        started_at = now_ts()
        run_id = new_id("prov")
        run_meta = {
            "id": run_id,
            "message_id": message_id,
            "mode": mode,
            "top_k": top_k,
            "status": "running",
            "created_at": started_at,
            "options": safe_json(options, limit=40000),
        }
        await self.store.append_jsonl("semantic_provenance_runs.jsonl", run_meta)
        try:
            bundle = self._load_bundle(message_id)
            result, payload = self._analyze_bundle(
                run_id=run_id,
                bundle=bundle,
                top_k=top_k,
                mode=mode,
                options=options,
                started_at=started_at,
            )
            payload_ref = await self.store.write_payload(
                str(result.get("trace_id") or "semantic_provenance"),
                f"semantic_provenance_{run_id}.json",
                payload,
            )
            result["payload_ref"] = payload_ref
            await self.store.append_jsonl("semantic_provenance.jsonl", result)
            await self.store.append_jsonl(
                "semantic_provenance_runs.jsonl",
                {
                    **run_meta,
                    "status": "completed",
                    "ended_at": now_ts(),
                    "duration_ms": int((now_ts() - started_at) * 1000),
                    "result_id": result["id"],
                    "payload_ref": payload_ref,
                },
            )
            return result
        except Exception as exc:
            failed = {
                **run_meta,
                "status": "failed",
                "ended_at": now_ts(),
                "duration_ms": int((now_ts() - started_at) * 1000),
                "error": str(exc),
            }
            await self.store.append_jsonl("semantic_provenance_runs.jsonl", failed)
            raise

    def _load_bundle(self, message_id: str) -> dict[str, Any]:
        message = next(
            (
                item
                for item in self.store.read_jsonl("messages.jsonl")
                if item.get("id") == message_id
            ),
            None,
        )
        if not message:
            raise ValueError("message not found")
        trace_id = str(message.get("trace_id") or "")
        if not trace_id:
            raise ValueError("message has no trace_id")
        output_text = str(message.get("output", {}).get("plain_text") or "")
        if not output_text.strip():
            raise ValueError("message has no output text")
        events = self.store.events_for_trace(trace_id)
        contexts = [
            item
            for item in self.store.read_jsonl("context_segments.jsonl")
            if item.get("trace_id") == trace_id
        ]
        tool_calls = [
            item
            for item in self.store.read_jsonl("tool_calls.jsonl")
            if item.get("trace_id") == trace_id
        ]
        plugin_diffs = [
            item
            for item in self.store.read_jsonl("plugin_diffs.jsonl")
            if item.get("trace_id") == trace_id
        ]
        return {
            "message": message,
            "trace_id": trace_id,
            "output_text": output_text,
            "events": events,
            "contexts": contexts,
            "tool_calls": tool_calls,
            "plugin_diffs": plugin_diffs,
        }

    def _analyze_bundle(
        self,
        *,
        run_id: str,
        bundle: dict[str, Any],
        top_k: int,
        mode: str,
        options: dict[str, Any],
        started_at: float,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        sources = self._build_sources(bundle)
        chunks = self._chunk_sources(sources, mode=mode)
        claims = self._decompose_claims(
            bundle["output_text"], mode=mode, options=options
        )
        rankings = self._rank_candidates(claims, chunks, mode=mode, options=options)
        top_sources = self._select_sources(claims, rankings, top_k)
        unattributed = self._unattributed_claims(claims, rankings)
        conflicts = self._detect_conflicts(claims, rankings)
        warnings = self._warnings(bundle, sources, chunks, options)
        explained_claim_ids = {
            claim_id
            for source in top_sources
            for claim_id in source.get("supported_claims", [])
        }
        unsupported = [
            item
            for item in unattributed
            if item.get("status") in {"unsupported_output", "no_clear_source"}
        ]
        model_prior = [
            item for item in unattributed if item.get("status") == "model_prior"
        ]
        confidence = self._overall_confidence(top_sources, claims, warnings)
        result = {
            "id": run_id,
            "schema_version": PROVENANCE_SCHEMA_VERSION,
            "message_id": bundle["message"]["id"],
            "trace_id": bundle["trace_id"],
            "created_at": started_at,
            "mode": mode,
            "top_k": top_k,
            "status": "completed",
            "summary": {
                "overall_confidence": confidence,
                "source_count": len(sources),
                "chunk_count": len(chunks),
                "claim_count": len(claims),
                "explained_claim_count": len(explained_claim_ids),
                "unsupported_claim_count": len(unsupported),
                "model_prior_claim_count": len(model_prior),
                "decoy_susceptibility": 0.0,
                "analysis_engine": "local_hybrid_bm25_anchor_nli",
            },
            "claims": claims,
            "top_sources": top_sources,
            "unattributed_claims": unattributed,
            "conflicts": conflicts,
            "warnings": warnings,
        }
        payload = {
            "bundle_meta": {
                "message_id": bundle["message"]["id"],
                "trace_id": bundle["trace_id"],
                "mode": mode,
            },
            "sources": [source.__dict__ for source in sources],
            "chunks": [
                {
                    "chunk_id": chunk.chunk_id,
                    "parent_segment_id": chunk.source.parent_segment_id,
                    "source_id": chunk.source.source_id,
                    "text": chunk.text,
                    "start_char": chunk.start_char,
                    "end_char": chunk.end_char,
                    "chunk_index": chunk.chunk_index,
                }
                for chunk in chunks
            ],
            "candidate_rankings": rankings,
            "options": safe_json(options, limit=40000),
        }
        return redact_data(result), redact_data(payload)

    def _build_sources(self, bundle: dict[str, Any]) -> list[Source]:
        sources: list[Source] = []
        sent_at = float(bundle["message"].get("sent_at") or now_ts())
        output_text = str(bundle.get("output_text") or "")
        trigger = bundle["message"].get("trigger") or {}
        trigger_text = str(trigger.get("message") or trigger.get("outline") or "")
        if trigger_text.strip():
            sources.append(
                Source(
                    source_id=new_id("src"),
                    parent_segment_id=str(bundle["message"].get("id") or ""),
                    source_type="message_trigger",
                    category="current_user_input",
                    source_plugin="astrbot",
                    location="message.trigger",
                    index=0,
                    text=trigger_text,
                    metadata={"trigger": safe_json(trigger, limit=20000)},
                    timestamp=float(bundle["message"].get("created_at") or 0),
                )
            )
        for index, segment in enumerate(bundle["contexts"]):
            text = self._text(segment.get("content"))
            if not text.strip():
                continue
            sources.append(
                Source(
                    source_id=new_id("src"),
                    parent_segment_id=str(segment.get("id") or f"ctx_{index}"),
                    source_type="context_segment",
                    category=str(segment.get("category") or "unknown"),
                    source_plugin=str(segment.get("source_plugin") or "unknown"),
                    location=str(segment.get("location") or ""),
                    index=int(segment.get("index") or index),
                    text=text,
                    metadata=safe_json(segment, limit=30000),
                    timestamp=float(segment.get("timestamp") or 0),
                )
            )
        for index, tool in enumerate(bundle["tool_calls"]):
            if tool.get("status") not in {"succeeded", "failed"}:
                continue
            text = self._text({"args": tool.get("args"), "result": tool.get("result")})
            if not text.strip():
                continue
            sources.append(
                Source(
                    source_id=new_id("src"),
                    parent_segment_id=str(
                        tool.get("tool_call_id") or tool.get("id") or index
                    ),
                    source_type="tool_call",
                    category="tool_results",
                    source_plugin=str(tool.get("tool", {}).get("name") or "tool"),
                    location="tool_calls",
                    index=index,
                    text=text,
                    metadata=safe_json(tool, limit=30000),
                    timestamp=float(tool.get("timestamp") or 0),
                )
            )
        for index, diff in enumerate(bundle["plugin_diffs"]):
            text = self._text(diff.get("diff_json") or diff)
            if not text.strip() or self._is_output_mirror(text, output_text):
                continue
            sources.append(
                Source(
                    source_id=new_id("src"),
                    parent_segment_id=str(diff.get("id") or index),
                    source_type="plugin_diff",
                    category="plugin_static_instructions",
                    source_plugin=str(diff.get("plugin_name") or "plugin"),
                    location=str(diff.get("hook_type") or "plugin_diffs"),
                    index=index,
                    text=text,
                    metadata=safe_json(diff, limit=30000),
                    timestamp=float(diff.get("ended_at") or diff.get("timestamp") or 0),
                )
            )
        for index, event in enumerate(bundle["events"]):
            if float(event.get("timestamp") or 0) > sent_at:
                continue
            event_type = str(event.get("event_type") or "")
            if event_type in OUTPUT_MIRROR_EVENT_TYPES:
                continue
            payload = self.store.read_payload(str(event.get("payload_ref") or ""))
            text = self._event_source_text(event, payload)
            if not text.strip() or self._is_output_mirror(text, output_text):
                continue
            sources.append(
                Source(
                    source_id=new_id("src"),
                    parent_segment_id=str(event.get("id") or index),
                    source_type="trace_event",
                    category=self._event_category(event_type, payload),
                    source_plugin=str(
                        event.get("plugin") or payload.get("plugin") or "astrbot"
                    ),
                    location=str(event.get("stage") or event_type),
                    index=index,
                    text=text,
                    metadata=safe_json(
                        {"event": event, "payload": payload}, limit=30000
                    ),
                    timestamp=float(event.get("timestamp") or 0),
                )
            )
        return sources

    def _event_source_text(self, event: dict[str, Any], payload: dict[str, Any]) -> str:
        event_type = str(event.get("event_type") or "")
        if event_type in {"llm_request", "provider_call_trace", "context_llm_trace"}:
            request_data = payload.get("request") or {}
            return self._text(
                {
                    "system_prompt": request_data.get("system_prompt"),
                    "prompt": request_data.get("prompt"),
                    "contexts": request_data.get("contexts"),
                    "tool_calls_result": request_data.get("tool_calls_result"),
                    "extra_user_content_parts": request_data.get(
                        "extra_user_content_parts"
                    ),
                }
            )
        if event_type in {"tool_call_started", "tool_call_finished"}:
            return self._text(payload)
        return str(event.get("summary") or "")

    def _event_category(self, event_type: str, payload: dict[str, Any]) -> str:
        if "tool" in event_type:
            return "tool_results"
        if event_type in {"llm_request", "provider_call_trace", "context_llm_trace"}:
            return "short_term_memory"
        if event_type == "decorating_result":
            return "plugin_static_instructions"
        return "unknown"

    def _chunk_sources(self, sources: list[Source], *, mode: str) -> list[Chunk]:
        max_chars = {"quick": 900, "standard": 1200, "deep": 1600}.get(mode, 1200)
        overlap = max(80, max_chars // 7)
        chunks: list[Chunk] = []
        max_chunks = int(self.config.get("provenance_max_chunks", 300))
        for source in sources:
            parts = self._structured_parts(source.text)
            merged: list[tuple[int, int, str]] = []
            for start, end, text in parts:
                if len(text) <= max_chars:
                    merged.append((start, end, text))
                    continue
                cursor = start
                while cursor < end:
                    window_end = min(end, cursor + max_chars)
                    merged.append((cursor, window_end, source.text[cursor:window_end]))
                    if window_end == end:
                        break
                    cursor = max(start, window_end - overlap)
            for index, (start, end, text) in enumerate(merged):
                if len(chunks) >= max_chunks:
                    return chunks
                if not text.strip():
                    continue
                chunks.append(
                    Chunk(
                        chunk_id=new_id("chunk"),
                        source=source,
                        text=text.strip(),
                        start_char=start,
                        end_char=end,
                        chunk_index=index,
                    )
                )
        return chunks

    def _structured_parts(self, text: str) -> list[tuple[int, int, str]]:
        parts: list[tuple[int, int, str]] = []
        current = []
        current_start = 0
        cursor = 0
        for match in re.finditer(
            r"\n\s*\n|^#{1,6}\s+|^\s*[-*]\s+", text, flags=re.MULTILINE
        ):
            split_at = match.start()
            if split_at > current_start:
                part = text[current_start:split_at]
                if part.strip():
                    parts.append((current_start, split_at, part))
            current_start = split_at
            cursor = match.end()
            current.append(cursor)
        if current_start < len(text):
            part = text[current_start:]
            if part.strip():
                parts.append((current_start, len(text), part))
        if not parts:
            parts = [(0, len(text), text)]
        compact: list[tuple[int, int, str]] = []
        for start, end, part in parts:
            if compact and len(part.strip()) < 120:
                prev_start, _, prev_text = compact.pop()
                compact.append((prev_start, end, prev_text + "\n" + part))
            else:
                compact.append((start, end, part))
        return compact

    def _decompose_claims(
        self, output_text: str, *, mode: str, options: dict[str, Any]
    ) -> list[dict[str, Any]]:
        max_claims = int(
            options.get("max_claims") or self.config.get("provenance_max_claims", 20)
        )
        if mode == "quick":
            max_claims = min(max_claims, 10)
        claims = []
        for index, match in enumerate(SENTENCE_RE.finditer(output_text)):
            text = match.group(0).strip()
            if not text:
                continue
            claim_type = self._claim_type(text)
            importance = self._claim_importance(text, claim_type)
            claims.append(
                {
                    "claim_id": f"c{len(claims) + 1}",
                    "text": text,
                    "type": claim_type,
                    "importance": importance,
                    "requires_source": claim_type not in {"style_cue", "unclear"}
                    or len(text) > 20,
                    "output_span": {
                        "start_char": match.start(),
                        "end_char": match.end(),
                        "text": text,
                    },
                    "attribution_status": "pending",
                    "best_source_ids": [],
                }
            )
            if len(claims) >= max_claims:
                break
        if not claims and output_text.strip():
            claims.append(
                {
                    "claim_id": "c1",
                    "text": output_text.strip(),
                    "type": "unclear",
                    "importance": 0.4,
                    "requires_source": False,
                    "output_span": {
                        "start_char": 0,
                        "end_char": len(output_text),
                        "text": output_text.strip(),
                    },
                    "attribution_status": "pending",
                    "best_source_ids": [],
                }
            )
        return claims

    def _claim_type(self, text: str) -> str:
        lower = text.lower()
        if any(
            marker in lower
            for marker in ["工具", "查询", "搜索", "返回", "result", "api"]
        ):
            return "tool_result_claim"
        if any(
            marker in lower
            for marker in ["记得", "偏好", "喜欢", "不喜欢", "memory", "习惯"]
        ):
            return "memory_claim"
        if any(
            marker in lower for marker in ["格式", "json", "markdown", "列表", "步骤"]
        ):
            return "format_decision"
        if any(
            marker in lower for marker in ["不能", "不要", "必须", "只能", "需要", "请"]
        ):
            return "instruction_following"
        if any(marker in lower for marker in ["建议", "可以", "应该", "继续", "执行"]):
            return "action_decision"
        if len(text) <= 12:
            return "style_cue"
        if re.search(r"\d|[A-Z][A-Za-z0-9_]+", text):
            return "factual_claim"
        return "factual_claim"

    def _claim_importance(self, text: str, claim_type: str) -> float:
        base = {
            "factual_claim": 0.75,
            "tool_result_claim": 0.9,
            "memory_claim": 0.86,
            "instruction_following": 0.72,
            "format_decision": 0.62,
            "style_cue": 0.35,
            "action_decision": 0.7,
            "unclear": 0.4,
        }.get(claim_type, 0.55)
        if len(text) > 80:
            base += 0.08
        if ANCHOR_RE.search(text):
            base += 0.08
        return round(min(1.0, base), 3)

    def _rank_candidates(
        self,
        claims: list[dict[str, Any]],
        chunks: list[Chunk],
        *,
        mode: str,
        options: dict[str, Any],
    ) -> dict[str, list[dict[str, Any]]]:
        tokenized_chunks = {
            chunk.chunk_id: self._tokens(chunk.text) for chunk in chunks
        }
        df = Counter()
        for tokens in tokenized_chunks.values():
            for token in set(tokens):
                df[token] += 1
        avg_len = (
            sum(len(tokens) for tokens in tokenized_chunks.values())
            / len(tokenized_chunks)
            if tokenized_chunks
            else 1
        )
        rankings: dict[str, list[dict[str, Any]]] = {}
        max_candidates = int(
            options.get("max_candidates_per_claim")
            or self.config.get("provenance_max_candidates_per_claim", 30)
        )
        for claim in claims:
            claim_tokens = self._tokens(str(claim.get("text") or ""))
            claim_anchors = self._anchors(str(claim.get("text") or ""))
            candidates = []
            for chunk in chunks:
                chunk_tokens = tokenized_chunks[chunk.chunk_id]
                if not chunk_tokens:
                    continue
                bm25 = self._bm25(claim_tokens, chunk_tokens, df, len(chunks), avg_len)
                semantic = self._semantic_overlap(claim_tokens, chunk_tokens)
                anchors = self._anchor_score(claim_anchors, self._anchors(chunk.text))
                priority = SOURCE_PRIORITIES.get(chunk.source.category, 0.45)
                nli = self._local_nli_score(
                    claim_type=str(claim.get("type") or "unclear"),
                    bm25=bm25,
                    semantic=semantic,
                    anchors=anchors,
                    source=chunk.source,
                )
                span = self._best_span(str(claim.get("text") or ""), chunk)
                span_quality = 0.8 if span.get("text") else 0.2
                uncertainty_penalty = 0.18 if nli < 0.32 and anchors == 0 else 0.0
                final_score = (
                    0.2 * semantic
                    + 0.18 * bm25
                    + 0.16 * anchors
                    + 0.26 * nli
                    + 0.1 * priority
                    + 0.1 * span_quality
                    - uncertainty_penalty
                )
                if final_score <= 0.08:
                    continue
                candidates.append(
                    {
                        "claim_id": claim["claim_id"],
                        "chunk_id": chunk.chunk_id,
                        "source_id": chunk.source.source_id,
                        "parent_segment_id": chunk.source.parent_segment_id,
                        "relationship": self._relationship(
                            nli, anchors, semantic, chunk.source
                        ),
                        "influence_type": self._influence_type(claim, chunk.source),
                        "final_score": round(max(0.0, min(1.0, final_score)), 4),
                        "scores": {
                            "semantic_similarity": round(semantic, 4),
                            "bm25": round(bm25, 4),
                            "anchor_match": round(anchors, 4),
                            "nli_support": round(nli, 4),
                            "span_quality": round(span_quality, 4),
                            "source_priority": round(priority, 4),
                            "ablation_impact": 0.0,
                            "replacement_impact": 0.0,
                            "sufficiency": round(
                                min(1.0, (nli + anchors + semantic) / 2.2), 4
                            ),
                            "judge_agreement": 1.0,
                            "decoy_penalty": 0.0,
                            "conflict_penalty": 0.0,
                            "uncertainty_penalty": round(uncertainty_penalty, 4),
                        },
                        "evidence_span": span,
                        "reason": self._reason(claim, chunk.source, span),
                        "uncertainty": self._uncertainty(nli, anchors, semantic),
                        "source": self._source_preview(chunk.source),
                    }
                )
            candidates.sort(key=lambda item: item["final_score"], reverse=True)
            rankings[claim["claim_id"]] = candidates[:max_candidates]
            best = candidates[0] if candidates else None
            if best and best["final_score"] >= 0.24:
                claim["attribution_status"] = "attributed"
                claim["best_source_ids"] = [best["source_id"]]
            elif self._looks_model_prior(str(claim.get("text") or "")):
                claim["attribution_status"] = "model_prior"
            elif claim.get("requires_source"):
                claim["attribution_status"] = "no_clear_source"
            else:
                claim["attribution_status"] = "no_clear_source"
        return rankings

    def _select_sources(
        self,
        claims: list[dict[str, Any]],
        rankings: dict[str, list[dict[str, Any]]],
        top_k: int,
    ) -> list[dict[str, Any]]:
        by_source: dict[str, dict[str, Any]] = {}
        claim_importance = {
            claim["claim_id"]: float(claim.get("importance") or 0.5) for claim in claims
        }
        for claim_id, candidates in rankings.items():
            for candidate in candidates[:8]:
                if candidate["final_score"] < 0.22:
                    continue
                item = by_source.setdefault(
                    candidate["source_id"],
                    {
                        **candidate["source"],
                        "source_id": candidate["source_id"],
                        "influence_type": candidate["influence_type"],
                        "final_score": 0.0,
                        "confidence": "low",
                        "supported_claims": [],
                        "evidence_spans": [],
                        "scores": defaultdict(float),
                        "reason": "",
                        "uncertainty": "",
                    },
                )
                weighted = candidate["final_score"] * claim_importance.get(
                    claim_id, 0.5
                )
                item["final_score"] += weighted
                item["supported_claims"].append(claim_id)
                span = dict(candidate["evidence_span"])
                span["supports_claims"] = [claim_id]
                item["evidence_spans"].append(span)
                for key, value in candidate["scores"].items():
                    item["scores"][key] = max(item["scores"][key], float(value))
                if not item["reason"]:
                    item["reason"] = candidate["reason"]
                if candidate["uncertainty"]:
                    item["uncertainty"] = candidate["uncertainty"]
        sources = []
        for item in by_source.values():
            item["supported_claims"] = sorted(set(item["supported_claims"]))
            item["final_score"] = round(min(1.0, item["final_score"]), 4)
            item["confidence"] = self._confidence_label(item["final_score"])
            item["scores"] = {
                key: round(value, 4) for key, value in item["scores"].items()
            }
            item["evidence_spans"] = self._merge_spans(item["evidence_spans"])[:5]
            sources.append(item)
        sources.sort(
            key=lambda item: (item["final_score"], len(item["supported_claims"])),
            reverse=True,
        )
        return sources[:top_k]

    def _unattributed_claims(
        self, claims: list[dict[str, Any]], rankings: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        output = []
        for claim in claims:
            if claim.get("attribution_status") == "attributed":
                continue
            best = (rankings.get(claim["claim_id"]) or [{}])[0]
            status = str(claim.get("attribution_status") or "no_clear_source")
            output.append(
                {
                    "claim_id": claim["claim_id"],
                    "text": claim["text"],
                    "status": status,
                    "reason": self._unattributed_reason(status, best),
                    "best_candidate_score": best.get("final_score", 0),
                }
            )
        return output

    def _detect_conflicts(
        self, claims: list[dict[str, Any]], rankings: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        conflicts = []
        for claim in claims:
            nums_by_source = []
            for candidate in (rankings.get(claim["claim_id"]) or [])[:6]:
                nums = set(
                    re.findall(
                        r"\d+(?:\.\d+)?",
                        candidate.get("evidence_span", {}).get("text", ""),
                    )
                )
                if nums:
                    nums_by_source.append((candidate["source_id"], nums))
            if len(nums_by_source) >= 2:
                all_nums = {tuple(sorted(nums)) for _, nums in nums_by_source}
                if len(all_nums) > 1:
                    conflicts.append(
                        {
                            "claim_id": claim["claim_id"],
                            "detected": True,
                            "winning_source": nums_by_source[0][0],
                            "conflicting_sources": [
                                source_id for source_id, _ in nums_by_source[1:]
                            ],
                            "reason": "多个候选来源包含不同数字，建议优先核对工具结果或最新上下文。",
                            "severity": "medium",
                        }
                    )
        return conflicts

    def _warnings(
        self,
        bundle: dict[str, Any],
        sources: list[Source],
        chunks: list[Chunk],
        options: dict[str, Any],
    ) -> list[str]:
        warnings = [
            "当前实现使用本地 BM25/anchor/规则 NLI 评分，不会把上下文发送给外部 LLM。",
            "语义溯源是后验归因，不代表模型内部真实因果链路。",
        ]
        if options.get("enable_llm_judge"):
            warnings.append(
                "LLM judge 选项已接收，但外部 judge 默认关闭，本轮按本地 judge 降级。"
            )
        if not bundle["contexts"]:
            warnings.append(
                "本 trace 没有 context_segments，归因只能依赖消息、工具、事件和插件 diff。"
            )
        if len(chunks) >= int(self.config.get("provenance_max_chunks", 300)):
            warnings.append("候选 chunk 达到上限，部分长上下文可能被截断。")
        if not sources:
            warnings.append("未找到可用来源片段。")
        return warnings

    def _overall_confidence(
        self,
        top_sources: list[dict[str, Any]],
        claims: list[dict[str, Any]],
        warnings: list[str],
    ) -> float:
        if not claims:
            return 0.0
        attributed = sum(
            1 for claim in claims if claim.get("attribution_status") == "attributed"
        )
        avg_source_score = (
            sum(float(item.get("final_score") or 0) for item in top_sources)
            / len(top_sources)
            if top_sources
            else 0
        )
        confidence = 0.55 * (attributed / len(claims)) + 0.45 * avg_source_score
        if any("没有 context_segments" in warning for warning in warnings):
            confidence -= 0.08
        return round(max(0.0, min(1.0, confidence)), 4)

    def _tokens(self, text: str) -> list[str]:
        raw = [match.group(0).lower() for match in WORD_RE.finditer(text)]
        tokens = []
        cjk_run = []
        for token in raw:
            if len(token) == 1 and "\u4e00" <= token <= "\u9fff":
                cjk_run.append(token)
            else:
                if cjk_run:
                    joined = "".join(cjk_run)
                    tokens.extend(cjk_run)
                    tokens.extend(
                        joined[i : i + 2] for i in range(max(1, len(joined) - 1))
                    )
                    cjk_run = []
                tokens.append(token)
        if cjk_run:
            joined = "".join(cjk_run)
            tokens.extend(cjk_run)
            tokens.extend(joined[i : i + 2] for i in range(max(1, len(joined) - 1)))
        return [token for token in tokens if token and len(token) <= 80]

    def _anchors(self, text: str) -> set[str]:
        anchors = {
            match.group(0).lower().strip(".,;:") for match in ANCHOR_RE.finditer(text)
        }
        for token in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", text):
            anchors.add(token.lower())
        return anchors

    def _bm25(
        self,
        query_tokens: list[str],
        doc_tokens: list[str],
        df: Counter[str],
        doc_count: int,
        avg_len: float,
    ) -> float:
        if not query_tokens or not doc_tokens:
            return 0.0
        tf = Counter(doc_tokens)
        score = 0.0
        k1 = 1.5
        b = 0.75
        for token in set(query_tokens):
            if token not in tf:
                continue
            idf = math.log(1 + (doc_count - df[token] + 0.5) / (df[token] + 0.5))
            denom = tf[token] + k1 * (1 - b + b * len(doc_tokens) / max(1.0, avg_len))
            score += idf * (tf[token] * (k1 + 1) / denom)
        return min(1.0, score / max(1.0, len(set(query_tokens)) * 1.8))

    def _semantic_overlap(
        self, claim_tokens: list[str], chunk_tokens: list[str]
    ) -> float:
        if not claim_tokens or not chunk_tokens:
            return 0.0
        claim_set = set(claim_tokens)
        chunk_set = set(chunk_tokens)
        overlap = len(claim_set & chunk_set)
        return min(1.0, overlap / max(1, min(len(claim_set), 18)))

    def _anchor_score(self, claim_anchors: set[str], chunk_anchors: set[str]) -> float:
        if not claim_anchors:
            return 0.0
        return len(claim_anchors & chunk_anchors) / len(claim_anchors)

    def _local_nli_score(
        self,
        *,
        claim_type: str,
        bm25: float,
        semantic: float,
        anchors: float,
        source: Source,
    ) -> float:
        source_bonus = 0.0
        if claim_type == "tool_result_claim" and source.category == "tool_results":
            source_bonus = 0.25
        elif claim_type == "memory_claim" and source.category in {
            "long_term_memory",
            "semantic_memory",
        }:
            source_bonus = 0.22
        elif (
            claim_type in {"instruction_following", "format_decision"}
            and source.category == "system_prompt"
        ):
            source_bonus = 0.2
        elif claim_type == "style_cue" and source.category in {
            "system_prompt",
            "long_term_memory",
            "semantic_memory",
            "current_user_input",
        }:
            source_bonus = 0.16
        return min(1.0, 0.36 * bm25 + 0.34 * semantic + 0.2 * anchors + source_bonus)

    def _best_span(self, claim_text: str, chunk: Chunk) -> dict[str, Any]:
        claim_tokens = set(self._tokens(claim_text))
        best = (0.0, 0, min(len(chunk.text), 260), chunk.text[:260])
        for match in SENTENCE_RE.finditer(chunk.text):
            text = match.group(0).strip()
            if not text:
                continue
            tokens = set(self._tokens(text))
            score = len(claim_tokens & tokens) / max(1, len(claim_tokens))
            if score > best[0]:
                best = (score, match.start(), match.end(), text)
        if best[0] <= 0 and len(chunk.text) > 260:
            best = (0.0, 0, 260, chunk.text[:260])
        source_start = chunk.start_char + best[1]
        source_end = chunk.start_char + best[2]
        context_chars = 100
        if len(chunk.source.text) <= len(best[3]) + context_chars * 2:
            context_start = 0
            context_end = len(chunk.source.text)
        else:
            context_start = max(0, source_start - context_chars)
            context_end = min(len(chunk.source.text), source_end + context_chars)
        return {
            "start_char": source_start,
            "end_char": source_end,
            "text": best[3],
            "context": {
                "text": chunk.source.text[context_start:context_end],
                "highlight_start": source_start - context_start,
                "highlight_end": source_end - context_start,
                "source_start_char": context_start,
                "source_end_char": context_end,
            },
            "reason": "该 span 与输出 claim 的关键词、实体或语义线索重合度最高。",
        }

    def _relationship(
        self, nli: float, anchors: float, semantic: float, source: Source
    ) -> str:
        if nli >= 0.72:
            return "supports"
        if nli >= 0.48:
            return "partially_supports"
        if source.category == "system_prompt" and semantic >= 0.18:
            return "instructional"
        if anchors > 0:
            return "related_but_not_supporting"
        return "irrelevant"

    def _influence_type(self, claim: dict[str, Any], source: Source) -> str:
        if source.category == "tool_results":
            return "tool_result_source"
        if source.category in {"long_term_memory", "semantic_memory"}:
            return "memory_source"
        if source.category == "system_prompt":
            if claim.get("type") == "style_cue":
                return "style_source"
            return "instruction_source"
        if source.category in {"short_term_memory", "group_short_term_memory"}:
            return "conversation_history_source"
        if source.source_type == "plugin_diff":
            return "plugin_injection_source"
        if source.category == "current_user_input":
            return "factual_source"
        return "multi_source_fused"

    def _reason(
        self, claim: dict[str, Any], source: Source, span: dict[str, Any]
    ) -> str:
        return (
            f"该来源属于 {source.category}，与 claim「{claim.get('text', '')[:60]}」"
            f"在实体、关键词或语义线索上匹配；最佳证据 span 为「{span.get('text', '')[:80]}」。"
        )

    def _uncertainty(self, nli: float, anchors: float, semantic: float) -> str:
        if nli >= 0.72:
            return ""
        if anchors == 0 and semantic < 0.25:
            return "缺少强锚点，可能只是弱语义相关。"
        return "存在多来源融合或仅部分支持的可能。"

    def _source_preview(self, source: Source) -> dict[str, Any]:
        return {
            "parent_segment_id": source.parent_segment_id,
            "source_type": source.source_type,
            "category": source.category,
            "source_plugin": source.source_plugin,
            "location": source.location,
            "index": source.index,
            "text_preview": source.text[:1200],
            "metadata": source.metadata,
        }

    def _merge_spans(self, spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
        merged = []
        seen = set()
        for span in spans:
            normalized_text = re.sub(r"\s+", "", str(span.get("text") or ""))
            key = normalized_text or (
                span.get("start_char"),
                span.get("end_char"),
                span.get("text"),
            )
            if key in seen:
                continue
            seen.add(key)
            merged.append(span)
        return merged

    def _is_output_mirror(self, text: str, output_text: str) -> bool:
        """Check whether a trace source is just the final answer reflected back.

        Args:
            text: Candidate source text.
            output_text: Final generated output for the traced message.

        Returns:
            True when the candidate mostly contains the final output itself.
        """
        normalized_output = re.sub(r"\s+", "", output_text)
        normalized_text = re.sub(r"\s+", "", text)
        if len(normalized_output) < 8 or not normalized_text:
            return False
        if normalized_output in normalized_text:
            return True
        output_tokens = set(self._tokens(output_text))
        if not output_tokens:
            return False
        text_tokens = set(self._tokens(text))
        overlap = len(output_tokens & text_tokens) / len(output_tokens)
        return overlap >= 0.92 and len(normalized_text) <= len(normalized_output) * 3

    def _confidence_label(self, score: float) -> str:
        if score >= 0.75:
            return "high"
        if score >= 0.45:
            return "medium"
        return "low"

    def _looks_model_prior(self, text: str) -> bool:
        return not ANCHOR_RE.search(text) and len(set(self._tokens(text))) <= 8

    def _unattributed_reason(self, status: str, best: dict[str, Any]) -> str:
        if status == "model_prior":
            return "上下文中没有强证据，更可能来自模型常识或通用表达。"
        if not best:
            return "没有找到可用候选来源。"
        return "最高候选分数不足，避免硬性归因。"

    def _text(self, value: Any) -> str:
        value = redact_data(value)
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            parts = []
            for key, item in value.items():
                text = self._text(item)
                if text:
                    parts.append(f"{key}: {text}")
            return "\n".join(parts)
        if isinstance(value, list | tuple | set):
            return "\n".join(self._text(item) for item in value if self._text(item))
        return str(value)

    async def _rewrite_jsonl(self, name: str, items: list[dict[str, Any]]) -> None:
        self.store.ensure()
        path = self.store.data_dir / name
        async with self.store._lock:
            with path.open("w", encoding="utf-8") as f:
                for item in items:
                    import json

                    f.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
