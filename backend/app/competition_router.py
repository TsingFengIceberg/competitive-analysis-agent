"""Competition analysis API router — App layer gateway.

Per COMPETITION_PLAN.md §8 Week 2:
- POST /api/competition/analyze — Start competitive analysis
- GET /api/competition/report/{thread_id} — Get generated report
- GET /api/competition/stream/{thread_id} — SSE stream of graph execution

Version history is persisted via BranchSnapshotStore (branchtree module).
Runtime state (_store) tracks status, current state dict, and token usage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue as _queue_mod
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, Field

from competition.branchtree.checkpoint_ops import CheckpointOps
from competition.branchtree.store import BranchSnapshotStore

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/competition", tags=["competition"])

_observation_runtime_thread: threading.Thread | None = None
_observation_runtime_stop = threading.Event()
_observation_runtime_last_tick: str | None = None
_observation_runtime_last_error: str | None = None
_knowledge_executor: ThreadPoolExecutor | None = None
_knowledge_executor_lock = threading.Lock()
_task_worker = None
_task_worker_lock = threading.Lock()

# ── Persisted version history ──

_history_store = BranchSnapshotStore()

# ── Checkpoint replay support (P1) ──

_replay_saver = InMemorySaver()
_replay_ops = CheckpointOps(_replay_saver)

# ── User-aware storage (§User System) ──

_thread_owners: dict[str, str] = {}  # thread_id → user_id


# ── Request / Response Models ──


class AnalyzeRequest(BaseModel):
    """Request body for starting a competitive analysis."""

    query: str = Field(..., description="Natural language analysis request")
    target_products: list[str] = Field(default_factory=list, description="Products to compare. Optional — leave empty for AI auto-detection.")
    industry: str = Field(default="general", description="Industry selection: 'saas' | 'devtools' | 'ai' | 'database' | 'hardware' | 'gaming' | 'general'")
    persona: Literal["pm", "entrepreneur"] = Field(default="pm", description="Analysis persona: 'pm' (product manager) or 'entrepreneur'.")
    uploaded_files: list[str] | None = Field(default=None, description="Sandbox paths of uploaded files")
    context_report: dict | None = Field(default=None, description="Previous report data to use as analysis context")
    budget_policy: dict | None = Field(default=None, description="Optional total_tokens and stage_tokens limits for this run")
    confirmation_mode: str = Field(default="auto", description="auto | always | skip")


class AnalyzeResponse(BaseModel):
    """Response after starting an analysis."""

    thread_id: str
    status: str = "running"  # "running" | "awaiting_confirmation" | "completed" | "failed"
    analysis_brief: dict | None = None


class ReportResponse(BaseModel):
    """Response for report retrieval."""

    thread_id: str
    status: str
    query: str = ""
    title: str = ""
    report_data: dict | None = None
    metrics: dict | None = None
    error: str | None = None
    history_count: int = 0
    token_usage: list[dict] = []
    created_at: str | None = None
    phases: list[dict] = []
    stage_results: list[dict] = []
    analysis_brief: dict | None = None


class ConfirmAnalysisRequest(BaseModel):
    """Editable Analysis Brief submitted to start a waiting thread."""

    expected_revision: int = Field(..., ge=1)
    brief: dict


class SettingsUpdateRequest(BaseModel):
    settings: dict
    expected_updated_at: str = ""


class SettingsConnectionRequest(BaseModel):
    kind: str
    name: str = Field(..., min_length=1, max_length=120)


class AnalysisTemplateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    brief: dict


class ObservationScheduleRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    products: list[str] = Field(..., min_length=1, max_length=20)
    dimensions: list[str] = Field(..., min_length=1, max_length=30)
    market_scope: str = "Global / unspecified"
    daily_times: list[str] = Field(default_factory=list, max_length=24)
    interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    enabled: bool = True


class AlertRuleRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    event_types: list[str] = Field(..., min_length=1, max_length=20)
    products: list[str] = Field(default_factory=list, max_length=20)
    dimensions: list[str] = Field(default_factory=list, max_length=30)
    min_severity: str = "major"
    cooldown_minutes: int = Field(default=60, ge=0, le=43200)
    quiet_start: str | None = None
    quiet_end: str | None = None
    timezone: str = "Asia/Shanghai"
    delivery_mode: str = "immediate"
    enabled: bool = True


class IntelligenceSubscriptionRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    products: list[str] = Field(default_factory=list, max_length=20)
    dimensions: list[str] = Field(default_factory=list, max_length=30)
    space_id: str = Field(default="", max_length=120)
    min_severity: str = Field(default="major", pattern=r"^(minor|major|critical)$")
    channels: list[str] = Field(default_factory=lambda: ["in_app"], max_length=10)
    enabled: bool = True


class AlertFeedbackRequest(BaseModel):
    action: str = Field(..., pattern=r"^(confirmed|ignored|corrected)$")
    correction: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=1000)


class KnowledgeInboxImportRequest(BaseModel):
    relative_path: str = Field(..., min_length=1, max_length=500)
    title: str = Field(default="", max_length=300)
    product: str = Field(default="", max_length=200)
    dimension: str = Field(default="", max_length=120)
    market_scope: str = Field(default="Global / unspecified", max_length=200)
    authority_tier: str = "third_party"
    published_at: str | None = None
    space_id: str | None = None


class KnowledgeIntelligenceImportRequest(BaseModel):
    item_keys: list[str] = Field(..., min_length=1, max_length=200)
    title: str = Field(default="Intelligence pool selection", max_length=300)
    authority_tier: str = "structured_fact"
    space_id: str | None = None


class KnowledgeSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    products: list[str] = Field(default_factory=list, max_length=20)
    dimensions: list[str] = Field(default_factory=list, max_length=30)
    market_scope: str = Field(default="", max_length=200)
    source_types: list[str] = Field(default_factory=list, max_length=20)
    authority_tiers: list[str] = Field(default_factory=list, max_length=10)
    published_after: str | None = None
    published_before: str | None = None
    include_reports: bool = False
    temporal_mode: str = Field(default="current", pattern=r"^(current|historical|all|as_of)$")
    as_of: str | None = None
    space_ids: list[str] = Field(default_factory=list, max_length=20)
    advanced: bool = True
    ranking_profile: str = Field(default="balanced", pattern=r"^(balanced|freshness|authority)$")
    retrieval_mode: str = Field(default="hybrid", pattern=r"^(hybrid|dense|sparse|auto)$")
    rerank: bool = True
    query_expansion: bool | None = None
    limit: int = Field(default=12, ge=1, le=50)


class KnowledgeEvaluationRequest(BaseModel):
    dataset_name: str = Field(default="ad-hoc", min_length=1, max_length=120)
    cases: list[dict] = Field(default_factory=list, max_length=500)
    verification_cases: list[dict] = Field(default_factory=list, max_length=500)
    planning_cases: list[dict] = Field(default_factory=list, max_length=500)
    governance_cases: list[dict] = Field(default_factory=list, max_length=500)
    answer_quality_cases: list[dict] = Field(default_factory=list, max_length=500)
    runtime_logs: list[dict] = Field(default_factory=list, max_length=1000)
    pricing: dict[str, dict[str, float]] = Field(default_factory=dict)
    runtime_wall_time_ms: float | None = Field(default=None, ge=0)
    runtime_concurrency: int = Field(default=1, ge=1, le=1000)
    k: int = Field(default=5, ge=1, le=50)
    thresholds: dict[str, float] = Field(default_factory=dict)
    minimum_case_count: int = Field(default=0, ge=0, le=100000)
    required_categories: list[str] = Field(default_factory=list, max_length=30)


class KnowledgeDatasetRequest(BaseModel):
    dataset_name: str = Field(..., min_length=1, max_length=120)
    version: str = Field(default="v1", min_length=1, max_length=40)
    cases: list[dict] = Field(default_factory=list, max_length=1000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeFeedbackDatasetRequest(BaseModel):
    dataset_name: str = Field(default="feedback-derived", min_length=1, max_length=120)
    version: str = Field(default="v1", min_length=1, max_length=40)
    limit: int = Field(default=500, ge=1, le=5000)


class KnowledgeExperimentRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    baseline: dict[str, Any] = Field(default_factory=dict)
    candidate: dict[str, Any] = Field(default_factory=dict)
    dataset_name: str = Field(default="", max_length=120)
    dataset_version: str = Field(default="", max_length=40)
    baseline_cases: list[dict] = Field(default_factory=list, max_length=500)
    candidate_cases: list[dict] = Field(default_factory=list, max_length=500)
    k: int = Field(default=5, ge=1, le=50)


class KnowledgeSourceRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    uri: str = Field(..., min_length=8, max_length=2000)
    product: str = Field(default="", max_length=200)
    dimension: str = Field(default="", max_length=120)
    market_scope: str = Field(default="Global / unspecified", max_length=200)
    authority_tier: str = Field(default="primary", pattern=r"^(primary|structured_fact|change_event|third_party|report)$")
    media_type: str = Field(default="application/octet-stream", max_length=120)
    space_id: str = Field(default="", max_length=120)
    source_type: str = Field(default="web", max_length=40)
    enabled: bool = True
    sync_interval_minutes: int = Field(default=360, ge=5, le=10080)
    timeout_seconds: int = Field(default=20, ge=3, le=120)
    priority: int = Field(default=50, ge=0, le=1000)
    max_pages: int = Field(default=1, ge=1, le=20)
    page_param: str = Field(default="", max_length=40)


class KnowledgeSourceUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    uri: str | None = Field(default=None, min_length=8, max_length=2000)
    product: str | None = Field(default=None, max_length=200)
    dimension: str | None = Field(default=None, max_length=120)
    market_scope: str | None = Field(default=None, max_length=200)
    authority_tier: str | None = Field(default=None, pattern=r"^(primary|structured_fact|change_event|third_party|report)$")
    media_type: str | None = Field(default=None, max_length=120)
    source_type: str | None = Field(default=None, max_length=40)
    enabled: bool | None = None
    sync_interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    timeout_seconds: int | None = Field(default=None, ge=3, le=120)
    priority: int | None = Field(default=None, ge=0, le=1000)
    max_pages: int | None = Field(default=None, ge=1, le=20)
    page_param: str | None = Field(default=None, max_length=40)


class KnowledgeRetrievalFeedbackRequest(BaseModel):
    retrieval_id: str | None = Field(default=None, max_length=120)
    query: str = Field(..., min_length=1, max_length=2000)
    chunk_id: str = Field(..., min_length=1, max_length=200)
    action: str = Field(..., pattern=r"^(relevant|not_relevant|citation_used)$")
    note: str = Field(default="", max_length=1000)


class KnowledgeOnlineMetricRequest(BaseModel):
    metric_name: str = Field(..., min_length=1, max_length=120)
    value: float = Field(..., ge=-1_000_000, le=1_000_000)
    sample_count: int = Field(default=1, ge=1, le=1_000_000)
    dimensions: dict[str, Any] = Field(default_factory=dict)
    observed_at: str | None = None


class KnowledgeEntityAliasRequest(BaseModel):
    alias: str = Field(..., min_length=1, max_length=200)


class KnowledgeEntityMergeRequest(BaseModel):
    target_entity_id: str = Field(..., min_length=1, max_length=120)
    reason: str = Field(default="", max_length=1000)


class KnowledgeSpaceCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    require_approval: bool = True
    retention_days: int = Field(default=0, ge=0, le=3650)


class KnowledgeSpaceUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    require_approval: bool | None = None
    retention_days: int | None = Field(default=None, ge=0, le=3650)


class KnowledgeSpaceMemberRequest(BaseModel):
    user_id: str = Field(..., min_length=1, max_length=200)
    role: str = Field(..., pattern=r"^(editor|viewer)$")


class KnowledgeReviewRequest(BaseModel):
    decision: str = Field(..., pattern=r"^(approved|rejected)$")
    feedback_type: str | None = Field(default=None, pattern=r"^(verified|conflict|error|outdated)$")
    reason: str = Field(default="", max_length=1000)
    correction: str = Field(default="", max_length=2000)


class KnowledgeRelationReviewRequest(BaseModel):
    action: str = Field(..., pattern=r"^(approve|reject|override|restore|resolve_conflict)$")
    reason: str = Field(default="", max_length=2000)
    statement: str | None = Field(default=None, max_length=4000)
    confidence: float | None = Field(default=None, ge=0, le=1)
    citation_eligible: bool | None = None


class KnowledgeHypothesisRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    statement: str = Field(..., min_length=1, max_length=4000)
    confidence: float = Field(default=0.5, ge=0, le=1)
    relation_id: str | None = Field(default=None, max_length=120)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    notes: str = Field(default="", max_length=4000)
    valid_until: str | None = None
    space_id: str | None = None


class KnowledgeHypothesisTransitionRequest(BaseModel):
    status: str = Field(..., pattern=r"^(proposed|approved|rejected|validated|expired)$")
    notes: str | None = Field(default=None, max_length=4000)


class StreamEvent(BaseModel):
    """Single SSE event payload."""

    event: str  # "node_start" | "node_end" | "state_update" | "error" | "end"
    node: str | None = None
    data: dict | None = None


class PhaseTraceEntry(BaseModel):
    """Per-phase trace data for the process viewer panel (R9/R10)."""

    phase_key: str
    label: str
    icon: str
    agent_name: str
    tokens: int = 0
    start_time: str | None = None
    end_time: str | None = None
    duration_ms: int = 0
    status: str = "completed"
    content: dict[str, str] = {}
    details: list[dict] = []
    json_output: dict | None = None


class GenerationTrace(BaseModel):
    """One generation unit (initial analysis or HITL re-execution)."""

    version: int
    generation_id: str | None = None
    report_version: int | None = None
    parent_report_version: int | None = None
    association: str = "unresolved"
    action: str
    label: str
    phases: list[PhaseTraceEntry]


class DagNode(BaseModel):
    id: str
    label: str
    icon: str
    status: str


class DagEdge(BaseModel):
    id: str
    from_: str = Field(alias="from")
    to: str
    type: str
    active: bool = False

    model_config = {"populate_by_name": True}


class DagStructure(BaseModel):
    nodes: list[DagNode]
    edges: list[DagEdge]


class TraceResponse(BaseModel):
    """Full execution trace for the process viewer panel."""

    thread_id: str
    generations: list[GenerationTrace]
    dag: DagStructure
    current_version: int | None = None


# ── Runtime store (status, current state, token usage — ephemeral) ──
# Version history is persisted in _history_store (SQLite branch_snapshots).

_store: dict[str, dict] = {}
_cancel_flags: dict[str, bool] = {}  # thread_id → cancelled (cooperative cancellation)

# ── SSE streaming (§19) ──
#
# A thread can have more than one browser subscribed to its stream (for
# example, the user may have the report open in two tabs).  A single queue per
# thread makes those clients compete for events, so live delivery is modelled
# as one bounded queue per subscriber.  ``_stream_queues`` remains as a small
# compatibility/orphan queue for older tests and for events emitted before a
# subscriber has connected; replay is still sourced from ``_event_buffers``.
_stream_queues: dict[str, _queue_mod.Queue] = {}
_stream_subscribers: dict[str, set[_queue_mod.Queue]] = {}
_stream_lock = threading.RLock()
_event_counters: dict[str, int] = {}  # thread_id → monotonic event id
_event_buffers: dict[str, list[tuple[int, str]]] = {}  # thread_id → [(id, formatted_sse_line)]
MAX_BUFFERED_EVENTS = 128


def _get_or_create_queue(thread_id: str) -> _queue_mod.Queue:
    """Get or create a thread-safe queue for a thread's SSE stream."""
    with _stream_lock:
        if thread_id not in _stream_queues:
            _stream_queues[thread_id] = _queue_mod.Queue(maxsize=1024)
        return _stream_queues[thread_id]


def _reset_stream_queue(thread_id: str) -> None:
    """Reset the compatibility queue without disconnecting live subscribers.

    Re-analysis starts a new generation, but existing browser connections must
    stay subscribed so they receive the new generation's events.
    """
    with _stream_lock:
        _stream_queues[thread_id] = _queue_mod.Queue(maxsize=1024)


def _register_stream_subscriber(thread_id: str) -> _queue_mod.Queue:
    """Create and register an independent bounded queue for one SSE client."""
    subscriber: _queue_mod.Queue = _queue_mod.Queue(maxsize=1024)
    with _stream_lock:
        _stream_subscribers.setdefault(thread_id, set()).add(subscriber)
    return subscriber


def _unregister_stream_subscriber(thread_id: str, subscriber: _queue_mod.Queue) -> None:
    """Remove a disconnected SSE client and release its queue."""
    with _stream_lock:
        subscribers = _stream_subscribers.get(thread_id)
        if not subscribers:
            return
        subscribers.discard(subscriber)
        if not subscribers:
            _stream_subscribers.pop(thread_id, None)


def _put_queue_frame(
    q: _queue_mod.Queue,
    frame: str,
    thread_id: str,
    event_type: str,
) -> None:
    """Put a frame into one subscriber queue, isolating slow consumers."""
    try:
        q.put_nowait(frame)
        return
    except _queue_mod.Full:
        # Drop the oldest live frame for this client only.  A terminal frame
        # therefore remains deliverable even when that client is slow.
        try:
            q.get_nowait()
        except _queue_mod.Empty:
            pass
        try:
            q.put_nowait(frame)
        except _queue_mod.Full:
            logging.getLogger(__name__).warning(
                "SSE live queue saturated for %s [%s]; dropped frame",
                thread_id[:12],
                event_type,
            )


def _put_stream_frame(thread_id: str, frame: str, event_type: str) -> None:
    # Keep the legacy/orphan queue behaviour for callers that emit before a
    # client connects, while broadcasting the same frame to every subscriber.
    with _stream_lock:
        queues = [_get_or_create_queue(thread_id)]
        queues.extend(_stream_subscribers.get(thread_id, ()))
        unique_queues = list(dict.fromkeys(queues))
    for q in unique_queues:
        _put_queue_frame(q, frame, thread_id, event_type)


def _format_sse(event: str, data, *, event_id: str | None = None) -> str:
    """Format a single SSE frame matching the standard SSE wire format.

    Field order: event: -> data: -> id: (optional) -> blank line.
    """
    payload = json.dumps(data, default=str, ensure_ascii=False)
    parts = [f"event: {event}", f"data: {payload}"]
    if event_id:
        parts.append(f"id: {event_id}")
    parts.append("")
    parts.append("")
    return "\n".join(parts)


def _frame_event_id(frame: str) -> str | None:
    """Return the SSE id from a formatted frame, if it has one."""
    for line in frame.splitlines():
        if line.startswith("id: "):
            return line[4:]
    return None


def _emit_event(thread_id: str, event_type: str, data: dict) -> None:
    """Emit an SSE event into the thread's stream queue (thread-safe).

    Events are assigned monotonic IDs and buffered for Last-Event-ID replay.
    Uses _get_or_create_queue so events are buffered even if the SSE client
    hasn't connected yet — critical for the ~2min product-resolution phase.
    """
    import logging

    _log = logging.getLogger(__name__)
    try:
        with _stream_lock:
            if event_type == "end" and data.get("status") == "interrupted":
                existing = _event_buffers.get(thread_id, [])
                if existing and "event: end" in existing[-1][1] and '"status": "interrupted"' in existing[-1][1]:
                    return
            # Assign monotonic event ID
            seq = _event_counters.get(thread_id, 0) + 1
            _event_counters[thread_id] = seq
            event_id = f"{thread_id[-8:]}-{seq:05d}"

            # Format and buffer
            frame = _format_sse(event_type, data, event_id=event_id)

            # Circular buffer for replay
            buf = _event_buffers.setdefault(thread_id, [])
            buf.append((seq, frame))
            if len(buf) > MAX_BUFFERED_EVENTS:
                del buf[: len(buf) - MAX_BUFFERED_EVENTS]

        # Push to live queue
        _put_stream_frame(thread_id, frame, event_type)
        _log.info("SSE emit #%d [%s]", seq, event_type)
    except Exception:
        _log.exception("SSE emit failed for %s [%s]", thread_id, event_type)


# ── User helpers (§User System) ──


def _get_user_id(request: Request | None = None) -> str:
    """Get the current user ID from JWT cookie, falling back to 'default'."""
    if request is None:
        return "default"
    token = request.cookies.get("access_token", "")
    if not token:
        return "default"
    try:
        import jwt as _jwt

        payload = _jwt.decode(token, options={"verify_signature": False})
        user_id = payload.get("sub", "")
        return user_id if user_id else "default"
    except Exception:
        return "default"


async def _ensure_demo_user() -> None:
    """No-op: independent gateway has no auth DB. All users are 'default'."""
    logger.info("Demo user: not required (no-auth mode)")


def _associate_thread(thread_id: str, user_id: str) -> None:
    """Record which user owns a thread."""
    if user_id and user_id != "default":
        _thread_owners[thread_id] = user_id


def _get_user_threads(user_id: str) -> list[str]:
    """Return all thread_ids belonging to a user."""
    if user_id == "default":
        return list(_store.keys())
    return [tid for tid, uid in _thread_owners.items() if uid == user_id]


def _assert_thread_access(thread_id: str, request: Request | None = None) -> None:
    """Reject cross-user access while preserving the local debug-mode fallback."""
    user_id = _get_user_id(request)
    if user_id == "default":
        return
    owner = _thread_owners.get(thread_id)
    if owner is None:
        try:
            from competition.db import get_analysis, init_db

            conn = init_db()
            record = get_analysis(thread_id, conn=conn)
            conn.close()
            owner = record.get("user_id") if record else None
            if owner:
                _thread_owners[thread_id] = owner
        except Exception:
            owner = None
    if owner != user_id:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")


def _serialize_snapshot_value(value):
    """Return an immutable, JSON-safe copy of a runtime value."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if hasattr(value, "model_dump"):
        return _serialize_snapshot_value(value.model_dump())
    if hasattr(value, "isoformat") and callable(value.isoformat):
        try:
            return value.isoformat()
        except Exception:
            logger.debug("isoformat() failed for %r, falling back to str", value, exc_info=True)
            pass
    if isinstance(value, dict):
        return {str(key): _serialize_snapshot_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_serialize_snapshot_value(item) for item in value]
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _build_report_snapshot(
    thread_id: str,
    action: str,
    *,
    report_data=None,
    comment: str = "",
    generation_id: str | None = None,
) -> dict:
    """Build a detached snapshot of all report-facing state for one version."""
    entry = _store.get(thread_id, {})
    state = entry.get("state", {})
    resolved_report = report_data if report_data is not None else state.get("report_data")
    return _serialize_snapshot_value(
        {
            "snapshot_schema_version": 1,
            "snapshot_status": "complete" if resolved_report is not None else "partial",
            "report_data": resolved_report,
            "analysis_brief": state.get("analysis_brief") or entry.get("analysis_brief"),
            "analysis_context_pack": state.get("analysis_context_pack"),
            "rag_context": state.get("rag_context"),
            "budget_policy": state.get("budget_policy"),
            "budget_summary": state.get("budget_summary"),
            "analysis_result": state.get("analysis_result"),
            "review_verdict": state.get("review_verdict"),
            "stage_results": state.get("stage_results") or [],
            "usage_summary": state.get("usage_summary") or {},
            "token_usage": entry.get("token_usage") or [],
            "collected_data": state.get("collected_data") or [],
            "query": entry.get("query") or state.get("user_request") or "",
            "products": entry.get("products") or state.get("target_products") or [],
            "comment": comment or state.get("hitl_decision", {}).get("comment", ""),
            "generation_id": generation_id or entry.get("generation_id") or state.get("generation_id"),
            "status": entry.get("status") or state.get("run_status") or "completed",
            "action": action,
        }
    )


def _persist_report_version(
    thread_id: str,
    action: str,
    *,
    parent_version: int | None = None,
    report_data=None,
    comment: str = "",
    generation_id: str | None = None,
) -> int | None:
    """Persist one complete, detached report version through the single entry point."""
    snapshot = _build_report_snapshot(
        thread_id,
        action,
        report_data=report_data,
        comment=comment,
        generation_id=generation_id,
    )
    stored_report = snapshot.get("report_data")
    metadata = {
        "report_data": stored_report,  # legacy clients read this top-level field
        "snapshot": snapshot,
        "snapshot_status": snapshot.get("snapshot_status", "partial"),
        "comment": snapshot.get("comment", ""),
        "generation_id": snapshot.get("generation_id"),
    }
    try:
        return _history_store.insert(thread_id, parent_version, "", action, metadata)
    except Exception:
        logger.exception("Failed to persist report version for %s", thread_id[:12])
        return None


def _snapshot_from_metadata(metadata: dict, *, fallback_report=None) -> tuple[dict | None, str]:
    """Read new and legacy metadata without fabricating missing historical content."""
    snapshot = metadata.get("snapshot")
    if isinstance(snapshot, dict):
        status = str(snapshot.get("snapshot_status") or metadata.get("snapshot_status") or "partial")
        return _serialize_snapshot_value(snapshot), status
    legacy_report = metadata.get("report_data", fallback_report)
    if legacy_report is not None:
        return {"snapshot_schema_version": 0, "snapshot_status": "complete", "report_data": _serialize_snapshot_value(legacy_report)}, "complete"
    if metadata:
        return None, "partial"
    return None, "unavailable"


def _snapshot_to_history(thread_id: str, version: int) -> dict | None:
    """Read a single immutable version from persisted history."""
    meta = _history_store.get(thread_id, version)
    if meta is None:
        return None
    metadata = meta.get("metadata_json") or {}
    snapshot, snapshot_status = _snapshot_from_metadata(metadata)
    stored_rd = snapshot.get("report_data") if snapshot else metadata.get("report_data")
    return {
        "version": version,
        "parent_version": meta.get("parent_version"),
        "action": meta.get("action"),
        "is_approved": meta.get("is_approved"),
        "created_at": meta.get("created_at"),
        "report_data": stored_rd,
        "snapshot": snapshot,
        "snapshot_status": snapshot_status,
        "analysis_result": snapshot.get("analysis_result") if snapshot else None,
        "collected_data": snapshot.get("collected_data") if snapshot else None,
        "analysis_context_pack": snapshot.get("analysis_context_pack") if snapshot else None,
        "rag_context": snapshot.get("rag_context") if snapshot else None,
    }


def _load_phases(thread_id: str) -> list[dict]:
    """Load persisted phase records from DB for history reconstruction."""
    try:
        from competition.db import get_phases, init_db

        conn = init_db()
        phases = get_phases(thread_id, conn=conn)
        conn.close()
        return phases
    except Exception:
        return []


def _normalize_restored_analysis_brief(
    raw_brief: dict | None,
    *,
    query: str = "",
    products: list[str] | None = None,
) -> dict | None:
    """Upgrade legacy persisted briefs to the current frontend contract."""
    if not raw_brief:
        return None
    from competition.brief import normalize_brief

    try:
        return normalize_brief(query, editable=raw_brief).model_dump()
    except (TypeError, ValueError):
        logger.warning("Normalizing an incomplete persisted analysis brief")
        fallback_products = products or raw_brief.get("target_products") or []
        return normalize_brief(query, target_products=fallback_products).model_dump()


def _list_history(thread_id: str) -> list[dict]:
    """List all version entries from persisted immutable metadata."""
    rows = _history_store.list_by_thread(thread_id)
    result = []
    for r in rows:
        metadata = r.get("metadata_json") or {}
        # Never fill a missing historical row from current runtime state: that
        # would make an old version appear to contain the latest report.
        snapshot, snapshot_status = _snapshot_from_metadata(metadata)
        stored_rd = snapshot.get("report_data") if snapshot else metadata.get("report_data")
        result.append(
            {
                "version": r["version"],
                "parent_version": r["parent_version"],
                "checkpoint_id": r["checkpoint_id"],
                "action": r["action"],
                "is_approved": r["is_approved"],
                "created_at": r["created_at"],
                "metadata": r.get("metadata_json", {}),
                "report_data": stored_rd,
                "snapshot": snapshot,
                "snapshot_status": snapshot_status,
                "analysis_result": snapshot.get("analysis_result") if snapshot else None,
                "collected_data": snapshot.get("collected_data") if snapshot else None,
                "analysis_context_pack": snapshot.get("analysis_context_pack") if snapshot else None,
                "rag_context": snapshot.get("rag_context") if snapshot else None,
            }
        )
    return result


def _safe_dict(obj) -> dict | None:
    """Convert a Pydantic model or dict to a plain dict for JSON serialization."""
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, dict):
        return obj
    return None


def _current_db_version(thread_id: str) -> int | None:
    """Get the latest version number from history store."""
    rows = _history_store.list_by_thread(thread_id)
    if not rows:
        return None
    return max(r["version"] for r in rows)


def _assess_complexity(query: str, products: list[str]) -> str:
    """Determine task complexity (quick/standard/deep) based on query + products.

    Heuristic assessment (§3.17.1) — no extra LLM call needed:
    - quick: 1-2 products, short query, no deep-analysis keywords
    - standard: 2-4 products, normal query
    - deep: 5+ products, long query, or contains strategic/forecast keywords

    Stored in state["complexity"] — Collector uses this to adjust search budget.
    """
    n_products = len(products)
    query_lower = query.lower()
    query_len = len(query)

    # Deep indicators: strategic keywords or explicit depth requests
    deep_keywords = [
        "深度",
        "全面",
        "预测",
        "战略",
        "市场格局",
        "全景",
        "详细",
        "deep",
        "comprehensive",
        "strategic",
        "forecast",
        "landscape",
        "详细对比",
        "完整分析",
        "竞争格局",
    ]
    deep_score = sum(1 for kw in deep_keywords if kw in query_lower)

    # Quick indicators: simple compare/overview
    quick_keywords = ["对比", "比较", "区别", "vs", "compare", "versus", "diff", "哪个好"]
    quick_score = sum(1 for kw in quick_keywords if kw in query_lower)

    if n_products >= 5 or deep_score >= 2 or query_len > 200:
        return "deep"
    elif n_products >= 3 or query_len > 80 or (deep_score >= 1 and n_products >= 2):
        return "standard"
    elif n_products <= 2 and quick_score >= 1 and deep_score == 0:
        return "quick"
    else:
        return "standard"


# ── Product name extraction & correction ──


def _llm_extract_products(query: str, thread_id: str | None = None) -> list[str]:
    """Multi-round LLM+Search extraction with progressive relaxation.

    Round 1: LLM extracts → search strictly verifies each candidate
    Round 2: Retry with broader search, accept partial matches
    Round 3: Most permissive — accept any search hit, only filter complete garbage

    Stops early once we have ≥2 verified products, or after round 3.
    Synchronous — caller must wrap in executor.

    If thread_id is provided, emits intermediate SSE progress events
    so the frontend shows live updates during the ~2-3min resolution phase.
    """
    all_candidates: list[str] = []

    for round_num in range(1, 4):
        remaining = _build_round_prompt(query, all_candidates, round_num)

        if thread_id:
            _emit_event(
                thread_id,
                "progress",
                {
                    "phase": "resolving",
                    "message": f"第 {round_num} 轮: LLM 提取竞品名称...",
                    "round": round_num,
                },
            )

        new_candidates = _llm_extract_candidates(remaining)
        if not new_candidates:
            if thread_id:
                _emit_event(
                    thread_id,
                    "progress",
                    {
                        "phase": "resolving",
                        "message": f"第 {round_num} 轮: 未提取到新候选",
                        "round": round_num,
                    },
                )
            continue

        if thread_id:
            _emit_event(
                thread_id,
                "progress",
                {
                    "phase": "resolving",
                    "message": f"第 {round_num} 轮: 候选 {', '.join(new_candidates)} → 搜索验证...",
                    "round": round_num,
                    "candidates": new_candidates,
                },
            )

        verified = _verify_products_via_search(new_candidates, strictness=round_num, query_hint=query)
        for v in verified:
            if v not in all_candidates:
                all_candidates.append(v)

        logger.info("Product extraction round %d: got %d candidates, %d verified (total: %d)", round_num, len(new_candidates), len(verified), len(all_candidates))

        if thread_id:
            _emit_event(
                thread_id,
                "progress",
                {
                    "phase": "resolving",
                    "message": f"第 {round_num} 轮: {len(verified)} 个验证通过 ({', '.join(verified) if verified else '无'})",
                    "round": round_num,
                    "verified": verified,
                },
            )

        if len(all_candidates) >= 2:
            break

    return all_candidates


def _build_round_prompt(query: str, already_found: list[str], round_num: int) -> str:
    """Build progressively more permissive extraction prompts."""
    base = f"User request: {query}\n\nExtract the names of software products or tools they want to compare. Return ONLY a JSON array of product name strings.\n"
    if already_found:
        base += f"Already identified: {json.dumps(already_found)}. Find any ADDITIONAL products.\n"

    if round_num == 1:
        base += "Be strict: only extract clearly named, well-known tools."
    elif round_num == 2:
        base += "Be moderate: include products mentioned by description or nickname. Resolve references like '微软的那个AI编程工具' → 'GitHub Copilot'. If uncertain, still include the candidate."
    else:
        base += (
            "Be very permissive: extract ANY possible product mention, even vague ones. "
            "Resolve ALL indirect references. Infer from context. If the query seems to "
            "compare tools in a specific domain, list the most likely candidates even "
            "if not explicitly named. Return at least 2 products."
        )
    return base


def _llm_extract_candidates(query: str) -> list[str]:
    """LLM extracts candidate product names from a prompt string."""
    try:
        from competition.executor import execute_agent

        prompt = 'You are a product name extractor. Return ONLY a JSON array of product name strings, e.g. ["GitHub Copilot", "Cursor"].'
        result, _tokens = execute_agent(
            prompt,
            query,
            temperature=0.0,
            max_tokens=200,
            agent_name="ProductResolver",
        )
        if result:
            text = result.strip()
            text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(p).strip() for p in parsed if str(p).strip()]
    except Exception:
        logger.warning("LLM candidate extraction failed", exc_info=True)
    return []


def _verify_products_via_search(
    candidates: list[str],
    strictness: int = 1,
    query_hint: str = "",
    *,
    return_audit: bool = False,
    preserve_membership: bool = False,
) -> list[str] | tuple[list[str], list[dict]]:
    """Verify & correct product names: search for ground truth, then LLM judges.

    Step 2-3 of the resolution pipeline:
      Step 2: Search each candidate (no judgment — just collect titles).
      Step 3: Single LLM call judges all candidates against search titles + query context.
              Corrects typos, expands partial names, keeps confirmed names.

    Deleted: alias table triage (C1/C2/C3), canonical name extraction, all string-matching rules.
    Reason: hardcoded rules can't understand domain context (e.g. "Power" + "数据分析工具" = "Power BI").
    """
    try:
        from competition.tools.search import search as web_search
    except ImportError:
        audit = [{"requested_name": name, "resolved_name": name, "confidence": "low"} for name in candidates]
        return (list(candidates), audit) if return_audit else candidates

    # ── Step 2: Search each candidate (parallel, collect titles only, no judgment) ──
    # Strategy: dual queries per candidate:
    #   1. Context search (quoted): candidate + co-competitor → competitive landscape
    #   2. Independent search (UNquoted): candidate alone → search engine auto-corrects typos
    # Quoted search ("Noton") forces exact-match, blocking auto-correction.
    # Unquoted search (Noton product) lets the engine suggest "Notion" in results.
    search_titles: dict[str, list[str]] = {}

    def _search_one(name: str) -> tuple[str, list[str]] | None:
        """Search for a single candidate. Returns (name, titles) or None if discarded."""
        # Small jitter to avoid thundering herd on search API (especially DDG rate limits)
        import random as _random
        import time as _time

        _time.sleep(_random.uniform(0, 0.5))
        all_titles: list[str] = []
        try:
            other_names = [c for c in candidates if c.lower() != name.lower()]
            context = other_names[0] if other_names else None

            if strictness <= 2:
                # Context search: quoted for precision (find co-mentioned pages)
                if context:
                    resp = web_search(f'"{name}" "{context}"', max_results=5)
                    if resp and resp.results:
                        t = [r.title if hasattr(r, "title") else r.get("title", "") for r in resp.results]
                        all_titles.extend(t)

                # Independent search: UNquoted — lets search engine auto-correct typos
                resp2 = web_search(f"{name} product", max_results=5)
                if resp2 and resp2.results:
                    t2 = [r.title if hasattr(r, "title") else r.get("title", "") for r in resp2.results]
                    for title in t2:
                        if title not in all_titles:
                            all_titles.append(title)
            else:
                resp = web_search(f"{name} product review", max_results=3)
                if resp and resp.results:
                    all_titles = [r.title if hasattr(r, "title") else r.get("title", "") for r in resp.results]

            all_titles = all_titles[:8]

            if not all_titles:
                # Fallback: direct name search (works across all strictness levels)
                resp3 = web_search(name, max_results=3)
                if resp3 and resp3.results:
                    all_titles = [r.title if hasattr(r, "title") else r.get("title", "") for r in resp3.results]
                    logger.info("Product '%s' — fallback search found %d results", name, len(all_titles))
                elif strictness >= 2:
                    logger.warning("Product '%s' — no search results, keeping as-is", name)
                else:
                    logger.info("Product '%s' discarded (no search results)", name)
                    return None
        except Exception:
            if strictness >= 2:
                logger.warning("Search failed for '%s' — keeping", name)
            else:
                logger.info("Product '%s' discarded (search error)", name)
                return None

        return (name, all_titles)

    from concurrent.futures import ThreadPoolExecutor, as_completed

    with ThreadPoolExecutor(max_workers=min(len(candidates), 8)) as executor:
        futures = {executor.submit(_search_one, name): name for name in candidates}
        for future in as_completed(futures):
            try:
                result = future.result()
                if result is not None:
                    search_titles[result[0]] = result[1]
            except Exception:
                logger.warning("Search task failed for '%s'", futures[future], exc_info=True)

    if not search_titles:
        audit = [{"requested_name": name, "resolved_name": name, "confidence": "low"} for name in candidates]
        result = list(candidates) if preserve_membership else []
        return (result, audit) if return_audit else result

    # ── Step 3: LLM judges all candidates at once ──
    resolved = _llm_judge_and_correct(search_titles, query_hint)

    # Merge: LLM output drives, fall back to originals for anything missing
    result: list[str] = []
    audit: list[dict] = []
    accepted_names: set[str] = set()
    for name in candidates:
        if name in resolved:
            decision = resolved[name]
            corrected = decision["resolved"]
            confidence = decision["confidence"]
            if preserve_membership and (confidence != "high" or corrected.casefold() in accepted_names):
                corrected = name
            if corrected != name:
                logger.info("LLM judge: '%s' → '%s'", name, corrected)
            else:
                logger.info("LLM judge: '%s' confirmed", name)
            result.append(corrected)
            accepted_names.add(corrected.casefold())
            audit.append({"requested_name": name, "resolved_name": corrected, "confidence": confidence})
        else:
            logger.info("LLM judge: '%s' not in response — keeping original", name)
            result.append(name)
            audit.append({"requested_name": name, "resolved_name": name, "confidence": "low"})

    return (result, audit) if return_audit else result


def _llm_judge_and_correct(
    search_titles: dict[str, list[str]],
    query_hint: str = "",
) -> dict[str, dict[str, str]]:
    """Single LLM call: judge all candidates against search titles + query context.

    Replaces the old Phase 2 batch LLM + all C1/C2/C3 rules. The LLM sees:
      - The user's original query (domain context)
      - Each candidate name
      - Search result titles for that candidate (ground truth)

    Returns a mapping of original_name → resolved_name.
    Candidates not in the returned dict are kept as-is by the caller.
    """
    try:
        from competition.executor import execute_agent
    except ImportError:
        return {}

    if not search_titles:
        return {}

    # ── Build the task prompt ──
    parts: list[str] = []

    if query_hint:
        parts.append(f'User query: "{query_hint}"\n')

    parts.append("Candidates to resolve:\n")
    for name, titles in search_titles.items():
        if titles:
            lines = "\n".join(f"      {i + 1}. {t}" for i, t in enumerate(titles[:5]))
            parts.append(f'  - "{name}" → search titles:\n{lines}\n')
        else:
            parts.append(f'  - "{name}" → search titles: (no results)\n')

    task = "\n".join(parts)
    task += (
        "\nFor each candidate, determine the canonical product name. Use these rules:\n"
        "\n"
        "1. **Search titles are ground truth.** If titles consistently show a different "
        'but related name (e.g. "Notion" when candidate is "Noton"), the titles are correct.\n'
        "2. **Query context is critical for disambiguation.** The user's query tells you "
        "the product domain. Use it to expand common words and abbreviations:\n"
        '   - "Power" + "数据分析" → "Power BI" (data analytics domain)\n'
        '   - "Tab" + "数据分析" → "Tableau" (data analytics domain)\n'
        '   - "force" + "CRM" → "Salesforce" (CRM domain)\n'
        '   - "spot" + "CRM" → "HubSpot" (CRM domain)\n'
        '   - "DD" + "监控" → "Datadog" (monitoring domain)\n'
        '   - "SF" + "CRM" → "Salesforce" (CRM domain)\n'
        "3. **Correct typos aggressively.** Common misspellings of well-known products "
        "should be corrected even when search titles are sparse or mixed. "
        "Examples: Noton→Notion, MonngoDB→MongoDB, Githbu→GitHub, Postgre→PostgreSQL. "
        "The independent search is unquoted so the search engine may auto-correct; "
        "if even ONE title shows the corrected name, that's strong evidence.\n"
        '4. **Be concise.** "Power BI" not "Microsoft Power BI Desktop". '
        '"Salesforce" not "Salesforce CRM Platform".\n'
        "5. **Don't hallucinate.** If search titles don't clearly support a correction, "
        "keep the original name. Do NOT guess based on domain alone — there must be "
        "evidence in the search titles.\n"
        '6. **Proper nouns stay proper.** Respect original capitalization: "MongoDB", "GitHub", "iOS".\n'
        "7. **Each candidate is independent.** Don't change candidate A because candidate B's "
        "search results are about a different product. Judge each candidate on its OWN titles.\n"
        "\n"
        "Return ONLY a JSON array. Each entry must have three fields:\n"
        '  {"original": "<candidate>", "resolved": "<canonical name>", "confidence": "<high|medium|low>"}\n'
        "\n"
        "- **high**: Search titles overwhelmingly confirm the resolved name.\n"
        "- **medium**: Reasonable inference from query context + partial title evidence.\n"
        "- **low**: Sparse results, keeping original as best guess.\n"
        "\n"
        "Include EVERY candidate in the output.\n"
    )

    try:
        raw, tokens = execute_agent(
            (
                "You are a product name resolver. Your job: determine the canonical "
                "product name for each candidate by cross-referencing search titles "
                "with the user's original query context.\n"
                "\n"
                "CRITICAL: The user's query tells you the product DOMAIN. "
                "Common English words in a tech context are almost always partial names:\n"
                "  - CRM context: force→Salesforce, spot→HubSpot, sugar→SugarCRM\n"
                "  - Data analytics: power→Power BI, tab→Tableau, looker→Looker\n"
                "  - Monitoring: dd→Datadog, pd→PagerDuty\n"
                "  - Design: figma→Figma, sketch→Sketch, xd→Adobe XD\n"
                "\n"
                "TYPO CORRECTION: The independent search for each candidate is UNQUOTED, "
                "so the search engine may auto-correct typos (e.g. searching 'Noton product' "
                "may return titles about 'Notion'). When you see a candidate that looks like "
                "a misspelling of a well-known product AND the independent search titles "
                "mention that product, correct it. Common typos:\n"
                "  - Noton → Notion, MonngoDB → MongoDB, Githbu → GitHub\n"
                "  - Postgre → PostgreSQL, Doker → Docker, Kubernets → Kubernetes\n"
                "  - Figam → Figma, Sktech → Sketch, Obisidian → Obsidian\n"
                "\n"
                "Use search titles as evidence to support or refine these expansions. "
                "A candidate with 0 search results should still be expanded if the "
                "query context is clear (use medium confidence). "
                "Return ONLY valid JSON array."
            ),
            task,
            temperature=0.0,
            max_tokens=500,
            agent_name="ProductJudge",
        )
        if not raw:
            logger.warning("LLM judge returned empty — keeping %d candidates as-is", len(search_titles))
            return {}

        parsed = _parse_json_safe(raw)
        if not isinstance(parsed, list):
            logger.warning("LLM judge returned non-array: %s", str(parsed)[:100])
            return {}

        # Convert to {original: resolved} mapping with validation
        result: dict[str, dict[str, str]] = {}
        for entry in parsed:
            if not isinstance(entry, dict):
                continue
            orig = entry.get("original", "")
            resolved = entry.get("resolved", "")
            confidence = entry.get("confidence", "medium")
            if not orig or not resolved:
                continue
            # Length guard: reject overly long / descriptive names
            if len(resolved) > 50:
                logger.warning("LLM judge returned overly long name for '%s': '%s' — keeping original", orig, resolved[:80])
                result[orig] = {"resolved": orig, "confidence": "low"}
            else:
                normalized_confidence = confidence if confidence in {"high", "medium", "low"} else "low"
                result[orig] = {"resolved": resolved, "confidence": normalized_confidence}
                logger.debug("LLM judge: '%s' → '%s' [%s]", orig, resolved, confidence)

        corrected = sum(1 for k, v in result.items() if v["resolved"].lower() != k.lower())
        logger.info("LLM judge: %d/%d candidates corrected (%d tokens)", corrected, len(result), tokens)
        return result

    except Exception:
        logger.warning("LLM judge failed — keeping all candidates as-is", exc_info=True)
        return {}


def _parse_json_safe(raw: str) -> dict | list | None:
    """Extract JSON from LLM output, handling markdown code blocks."""
    text = raw.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


# ── Routes ──


def _process_knowledge_job(job_id: str, operation: str) -> None:
    """Run CPU-heavy parsing/indexing outside the HTTP request lifecycle."""
    from competition.knowledge_service import get_knowledge_service

    service = get_knowledge_service()
    if operation == "rebuild":
        service.process_rebuild_job(job_id)
    elif operation == "import_history":
        service.process_intelligence_history_job(job_id)
    else:
        service.process_job(job_id)


def _run_background_observation_task(task: dict) -> dict:
    """Execute one durable observation task in the worker thread."""
    payload = task.get("payload") or {}
    schedule_id = str(payload.get("schedule_id") or "")
    user_id = str(payload.get("user_id") or task.get("user_id") or "default")
    if not schedule_id:
        raise ValueError("observation task is missing schedule_id")
    run = _run_observation_now_sync(schedule_id, user_id)
    if run is None:
        raise ValueError("Observation schedule not found or ownership changed")
    return {"run": run, "schedule_id": schedule_id}


def _run_background_knowledge_task(task: dict) -> dict:
    payload = task.get("payload") or {}
    operation = str(payload.get("operation") or "ingest")
    # Source connector refreshes are durable tasks but do not create an
    # ingestion job until a changed response is registered. Dispatch them
    # before validating the ingestion-specific job_id.
    if operation == "source_sync":
        return _run_background_source_sync_task(task)
    job_id = str(payload.get("job_id") or "")
    if not job_id:
        raise ValueError("knowledge task is missing job_id")
    _process_knowledge_job(job_id, operation)
    from competition.knowledge_service import get_knowledge_service

    return get_knowledge_service().get_job(job_id, str(task.get("user_id") or "default")) or {"job_id": job_id}


def _run_background_source_sync_task(task: dict) -> dict:
    """Run one connector refresh in the durable worker, outside the API loop."""
    from competition.knowledge_service import get_knowledge_service
    from competition.knowledge_sources import SourceRepository, sync_source

    payload = task.get("payload") or {}
    source_id = str(payload.get("source_id") or "")
    user_id = str(payload.get("user_id") or task.get("user_id") or "default")
    if not source_id:
        raise ValueError("source sync task is missing source_id")
    with SourceRepository() as repository:
        source = repository.get(source_id, user_id)
        if source is None:
            raise KeyError("Knowledge source not found")
        result = sync_source(
            source,
            user_id=user_id,
            repository=repository,
            register=lambda **kwargs: get_knowledge_service().register_bytes(user_id=user_id, **kwargs),
        )
    registrations = result.get("registrations") if isinstance(result, dict) else None
    if not isinstance(registrations, list):
        registration = result.get("registration") if isinstance(result, dict) else None
        registrations = [registration] if registration else []
    queued_jobs = []
    for registration in registrations:
        if isinstance(registration, dict) and registration.get("job"):
            queued_jobs.append(_queue_knowledge_job(registration))
    queued_items = []
    for item in result.get("needs_fetch") or []:
        queued_items.append(_queue_knowledge_source_item_sync(source, item, user_id))
    return {
        "source_id": source_id,
        "status": result.get("status"),
        "changed": bool(result.get("changed")),
        "source": result.get("source"),
        "sync_run_id": result.get("sync_run_id"),
        "item_changes": result.get("item_changes") or [],
        "background_jobs": queued_jobs,
        "background_item_tasks": queued_items,
    }


def _run_background_source_item_sync_task(task: dict) -> dict:
    """Fetch one sitemap-discovered page and register it independently."""
    from competition.knowledge_service import get_knowledge_service
    from competition.knowledge_sources import SourceRepository, _source_item_filename, fetch_http_source

    payload = task.get("payload") or {}
    source_id = str(payload.get("source_id") or "")
    entry_id = str(payload.get("entry_id") or "")
    user_id = str(payload.get("user_id") or task.get("user_id") or "default")
    if not source_id or not entry_id:
        raise ValueError("source item task is missing source_id or entry_id")
    with SourceRepository() as repository:
        source = repository.get(source_id, user_id)
        item = repository.get_item(source_id, entry_id, user_id)
        if source is None or item is None:
            raise KeyError("Knowledge source item not found")
        child_source = {**source, "uri": item.get("source_uri") or source.get("uri"), "source_type": "web", "max_pages": 1}
        fetched = fetch_http_source(child_source)
        if not fetched.changed:
            repository.upsert_item(
                source_id=source_id,
                user_id=user_id,
                entry_id=entry_id,
                title=item.get("title") or "Source item",
                source_uri=item.get("source_uri") or source.get("uri") or "",
                content_hash=item.get("content_hash") or "",
                status="failed" if fetched.status == "failed" else "unchanged",
                error=fetched.error,
                metadata=item.get("metadata") or {},
            )
            if fetched.status == "failed":
                raise RuntimeError(fetched.error or "Source item fetch failed")
            return {"source_id": source_id, "entry_id": entry_id, "status": "unchanged"}
        service = get_knowledge_service()
        registration = service.register_bytes(
            user_id=user_id,
            filename=_source_item_filename(item),
            data=fetched.data,
            title=item.get("title") or source.get("name") or "Source item",
            media_type=fetched.media_type or "text/html",
            source_type="web",
            source_uri=item.get("source_uri") or source.get("uri") or "",
            product=source.get("product") or "",
            dimension=source.get("dimension") or "",
            market_scope=source.get("market_scope") or "Global / unspecified",
            authority_tier=source.get("authority_tier") or "primary",
            published_at=(item.get("metadata") or {}).get("published_at"),
            metadata={
                "connector_kind": source.get("source_type") or "sitemap",
                "source_id": source_id,
                "source_entry_id": entry_id,
                "sync_run_id": payload.get("sync_run_id"),
            },
            space_id=source.get("space_id") or None,
        )
        document_id = (registration.get("document") or {}).get("document_id")
        repository.upsert_item(
            source_id=source_id,
            user_id=user_id,
            entry_id=entry_id,
            title=item.get("title") or "Source item",
            source_uri=item.get("source_uri") or source.get("uri") or "",
            content_hash=fetched.content_hash or item.get("content_hash") or "",
            status="queued",
            document_id=document_id,
            changed=True,
            metadata=item.get("metadata") or {},
        )
    if registration.get("job"):
        _queue_knowledge_job(registration)
    return {"source_id": source_id, "entry_id": entry_id, "status": "queued", "document_id": document_id}


def _queue_knowledge_source_item_sync(source: dict, item: dict, user_id: str) -> dict:
    from competition.task_queue import TaskRepository

    source_id = str(source.get("source_id") or item.get("source_id") or "")
    entry_id = str(item.get("entry_id") or "")
    key_digest = __import__("hashlib").sha256(f"{source_id}:{entry_id}:{item.get('content_hash', '')}".encode()).hexdigest()
    repository = TaskRepository()
    try:
        return repository.enqueue(
            user_id=user_id,
            task_type="knowledge.source_item_sync",
            payload={"source_id": source_id, "entry_id": entry_id, "user_id": user_id, "sync_run_id": item.get("sync_run_id")},
            idempotency_key=f"knowledge-source-item:{key_digest}",
            max_attempts=3,
            priority=int(source.get("priority") or 50),
        )
    finally:
        repository.close()


def _enqueue_observation_task(schedule: dict, manual: bool = False) -> dict:
    """Create an idempotent durable task for one schedule execution."""
    from competition.task_queue import TaskRepository

    schedule_id = str(schedule.get("schedule_id") or "")
    user_id = str(schedule.get("user_id") or "default")
    if not schedule_id:
        raise ValueError("schedule_id is required")
    # Scheduled executions are keyed by the due slot; manual executions are
    # intentionally unique so each explicit click can be retried independently.
    slot = str(schedule.get("next_run_at") or "")
    key = f"observation:{schedule_id}:manual:{__import__('uuid').uuid4().hex}" if manual else f"observation:{schedule_id}:{slot}"
    repository = TaskRepository()
    try:
        task = repository.enqueue(
            user_id=user_id,
            task_type="observation.run",
            payload={"schedule_id": schedule_id, "user_id": user_id, "manual": manual},
            idempotency_key=key,
            max_attempts=3,
        )
        if not manual:
            from datetime import UTC, datetime

            from competition.observation_scheduler import ObservationScheduler

            next_run = ObservationScheduler.next_run(schedule, datetime.now(UTC)).isoformat()
            repository.conn.execute(
                "UPDATE observation_schedules SET next_run_at = ?, updated_at = ? WHERE schedule_id = ?",
                (next_run, datetime.now(UTC).isoformat(), schedule_id),
            )
            repository.conn.commit()
        return task
    finally:
        repository.close()


def start_task_runtime() -> None:
    """Start the durable worker and recover leases left by a crashed process."""
    global _task_worker
    with _task_worker_lock:
        if _task_worker is not None:
            return
        from competition.task_queue import BackgroundTaskWorker

        _task_worker = BackgroundTaskWorker(
            handlers={
                "observation.run": _run_background_observation_task,
                "knowledge.ingest": _run_background_knowledge_task,
                "knowledge.import_history": _run_background_knowledge_task,
                "knowledge.rebuild": _run_background_knowledge_task,
                "knowledge.reindex": _run_background_knowledge_task,
                "knowledge.source_sync": _run_background_knowledge_task,
                "knowledge.source_item_sync": _run_background_source_item_sync_task,
            },
            poll_seconds=float(os.getenv("CI_AGENT_TASK_POLL_SECONDS", "1")),
        )
        _task_worker.start()


def stop_task_runtime() -> None:
    global _task_worker
    with _task_worker_lock:
        if _task_worker is not None:
            _task_worker.stop()
            _task_worker = None


def _get_knowledge_executor() -> ThreadPoolExecutor:
    global _knowledge_executor
    with _knowledge_executor_lock:
        if _knowledge_executor is None:
            _knowledge_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="knowledge-worker")
        return _knowledge_executor


def start_knowledge_runtime() -> None:
    """Warm local retrieval models in the background without delaying API startup."""

    def warmup() -> None:
        from competition.knowledge_service import get_knowledge_service

        service = get_knowledge_service()
        if os.getenv("CI_AGENT_RAG_PREWARM", "true").lower() == "true":
            service.warmup()
        else:
            service.purge_expired()

    _get_knowledge_executor().submit(warmup)


def _queue_knowledge_job(result: dict) -> dict:
    job = result.get("job") or result
    if job.get("status") == "queued":
        from competition.task_queue import TaskRepository

        operation = str(job.get("operation", "ingest"))
        repository = TaskRepository()
        try:
            task = repository.enqueue(
                user_id=str(job.get("user_id") or "default"),
                task_type=f"knowledge.{operation}",
                payload={"job_id": job["job_id"], "operation": operation},
                idempotency_key=f"knowledge-job:{job['job_id']}",
                max_attempts=3,
            )
        finally:
            repository.close()
        if isinstance(result, dict):
            result.setdefault("background_task", task)
    return result


def _queue_knowledge_source_sync(source_id: str, user_id: str, *, manual: bool = False, priority: int = 50) -> dict:
    """Enqueue connector I/O and return immediately to the caller."""
    from competition.task_queue import TaskRepository

    repository = TaskRepository()
    try:
        active = repository.find_active(
            user_id=user_id,
            task_type="knowledge.source_sync",
            payload_key="source_id",
            payload_value=source_id,
        )
        if active is not None:
            return active
        key = f"knowledge-source:{source_id}:manual:{__import__('uuid').uuid4().hex}" if manual else f"knowledge-source:{source_id}:due"
        return repository.enqueue(
            user_id=user_id,
            task_type="knowledge.source_sync",
            payload={"source_id": source_id, "user_id": user_id, "operation": "source_sync"},
            idempotency_key=key,
            max_attempts=3,
            priority=priority,
        )
    finally:
        repository.close()


def _queue_report_snapshot_knowledge(thread_id: str, version: int | None) -> dict | None:
    """Deposit a completed report version without making report completion depend on RAG."""
    if not version:
        return None
    entry = _store.get(thread_id) or {}
    state = entry.get("state") or {}
    report = state.get("report_data") or {}
    if hasattr(report, "model_dump"):
        report = report.model_dump()
    if not isinstance(report, dict) or not report:
        return None
    try:
        from competition.knowledge_service import get_knowledge_service

        result = get_knowledge_service().register_report_snapshot(
            user_id=_thread_owners.get(thread_id, "default"),
            thread_id=thread_id,
            version=version,
            report_data=report,
            analysis_brief=state.get("analysis_brief") or entry.get("analysis_brief"),
            generation_id=entry.get("generation_id") or state.get("generation_id"),
        )
        _queue_knowledge_job(result)
        return result
    except Exception:
        logger.exception("Automatic report knowledge ingestion failed for %s v%d", thread_id[:12], version)
        return None


def stop_knowledge_runtime() -> None:
    """Stop accepting ingestion work while allowing an active atomic update to finish."""
    global _knowledge_executor
    with _knowledge_executor_lock:
        executor = _knowledge_executor
        _knowledge_executor = None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=False)


@router.get("/knowledge/status")
async def knowledge_status(fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    return await asyncio.to_thread(get_knowledge_service().status, _get_user_id(fastapi_request))


@router.post("/knowledge/sources", status_code=201)
async def create_knowledge_source(body: KnowledgeSourceRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service
    from competition.knowledge_sources import KnowledgeSourceConnector, SourceRepository

    user_id = _get_user_id(fastapi_request)
    service = get_knowledge_service()
    if body.space_id:
        try:
            service._resolve_space(user_id, body.space_id, roles=frozenset({"owner", "editor"}))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    try:
        source = KnowledgeSourceConnector(**body.model_dump(), user_id=user_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    with SourceRepository() as repository:
        return {"source": repository.save(source)}


@router.get("/knowledge/sources")
async def list_knowledge_sources(
    fastapi_request: Request,
    enabled_only: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_sources import SourceRepository

    with SourceRepository() as repository:
        return {"sources": repository.list(_get_user_id(fastapi_request), enabled_only=enabled_only, limit=limit)}


@router.patch("/knowledge/sources/{source_id}")
async def update_knowledge_source(source_id: str, body: KnowledgeSourceUpdateRequest, fastapi_request: Request) -> dict:
    """Edit connector configuration without losing its synchronization history."""
    from competition.knowledge_sources import SourceRepository

    values = body.model_dump(exclude_unset=True)
    user_id = _get_user_id(fastapi_request)
    try:
        with SourceRepository() as repository:
            source = repository.update_config(source_id, user_id, **values)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if source is None:
        raise HTTPException(status_code=404, detail="Knowledge source not found")
    return {"source": source}


@router.delete("/knowledge/sources/{source_id}")
async def delete_knowledge_source(source_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_sources import SourceRepository

    with SourceRepository() as repository:
        if not repository.delete(source_id, _get_user_id(fastapi_request)):
            raise HTTPException(status_code=404, detail="Knowledge source not found")
    return {"deleted": True, "source_id": source_id}


@router.post("/knowledge/sources/{source_id}/sync", status_code=202)
async def sync_knowledge_source(source_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_sources import SourceRepository

    user_id = _get_user_id(fastapi_request)
    with SourceRepository() as repository:
        if repository.get(source_id, user_id) is None:
            raise HTTPException(status_code=404, detail="Knowledge source not found")
    task = _queue_knowledge_source_sync(source_id, user_id, manual=True)
    return {"source_id": source_id, "status": "queued", "changed": False, "background_task": task}


@router.post("/knowledge/sources/{source_id}/retry", status_code=202)
async def retry_knowledge_source(source_id: str, fastapi_request: Request) -> dict:
    """Clear connector backoff and enqueue an explicit owner/editor retry."""
    from competition.knowledge_sources import SourceRepository

    user_id = _get_user_id(fastapi_request)
    with SourceRepository() as repository:
        source = repository.get(source_id, user_id)
        if source is None:
            raise HTTPException(status_code=404, detail="Knowledge source not found")
        repository.update_result(
            source_id,
            user_id,
            last_status="idle",
            last_error=None,
            failure_count=0,
            cooldown_until=None,
        )
    task = _queue_knowledge_source_sync(source_id, user_id, manual=True, priority=100)
    return {"source_id": source_id, "status": "queued", "retry": True, "background_task": task}


def _sync_due_knowledge_sources(limit: int = 10) -> list[dict[str, Any]]:
    """Scheduler hook that queues connector refreshes without blocking polling."""
    from competition.knowledge_sources import SourceRepository

    results: list[dict[str, Any]] = []
    with SourceRepository() as repository:
        for source in repository.list_due(limit=limit):
            try:
                task = _queue_knowledge_source_sync(
                    str(source.get("source_id") or ""),
                    str(source.get("user_id") or "default"),
                    priority=int(source.get("priority") or 50),
                )
                results.append({"source_id": source.get("source_id"), "status": "queued", "task_id": task.get("task_id")})
            except Exception as exc:
                logger.warning("Knowledge source sync failed for %s", source.get("source_id"), exc_info=True)
                repository.update_result(
                    str(source.get("source_id") or ""),
                    str(source.get("user_id") or "default"),
                    last_status="failed",
                    last_checked_at=datetime.now(UTC).isoformat(),
                    last_error=str(exc)[:500],
                )
                results.append({"source_id": source.get("source_id"), "status": "failed", "error": str(exc)[:300]})
    return results


@router.post("/knowledge/sources/sync-due")
async def sync_due_knowledge_sources(fastapi_request: Request, limit: int = Query(default=10, ge=1, le=50)) -> dict:
    del fastapi_request
    return {"results": await asyncio.to_thread(_sync_due_knowledge_sources, limit)}


@router.get("/knowledge/sources/health")
async def knowledge_source_health(fastapi_request: Request, limit: int = Query(default=100, ge=1, le=500)) -> dict:
    from competition.knowledge_sources import SourceRepository

    with SourceRepository() as repository:
        return {"health": repository.health(_get_user_id(fastapi_request), limit=limit)}


@router.get("/knowledge/sources/{source_id}/items")
async def list_knowledge_source_items(source_id: str, fastapi_request: Request, limit: int = Query(default=200, ge=1, le=1000)) -> dict:
    from competition.knowledge_sources import SourceRepository

    with SourceRepository() as repository:
        user_id = _get_user_id(fastapi_request)
        if repository.get(source_id, user_id) is None:
            raise HTTPException(status_code=404, detail="Knowledge source not found")
        return {"items": repository.list_items(source_id, user_id, limit=limit)}


@router.get("/knowledge/sources/{source_id}/sync-runs")
async def list_knowledge_source_sync_runs(source_id: str, fastapi_request: Request, limit: int = Query(default=50, ge=1, le=500)) -> dict:
    from competition.knowledge_sources import SourceRepository

    with SourceRepository() as repository:
        user_id = _get_user_id(fastapi_request)
        if repository.get(source_id, user_id) is None:
            raise HTTPException(status_code=404, detail="Knowledge source not found")
        return {"runs": repository.list_sync_runs(user_id, source_id=source_id, limit=limit)}


@router.post("/knowledge/upload", status_code=202)
async def upload_knowledge_document(
    fastapi_request: Request,
    file: UploadFile = File(...),
    title: str = Form(""),
    product: str = Form(""),
    dimension: str = Form(""),
    market_scope: str = Form("Global / unspecified"),
    authority_tier: str = Form("third_party"),
    published_at: str | None = Form(None),
    space_id: str | None = Form(None),
) -> dict:
    from competition.knowledge_service import MAX_UPLOAD_BYTES, get_knowledge_service

    filename = file.filename or "document"
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    await file.close()
    try:
        result = await asyncio.to_thread(
            get_knowledge_service().register_bytes,
            user_id=_get_user_id(fastapi_request),
            filename=filename,
            data=data,
            title=title,
            media_type=file.content_type or "application/octet-stream",
            product=product,
            dimension=dimension,
            market_scope=market_scope,
            authority_tier=authority_tier,
            published_at=published_at,
            space_id=space_id,
        )
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _queue_knowledge_job(result)


@router.post("/knowledge/import-inbox", status_code=202)
async def import_knowledge_inbox(
    body: KnowledgeInboxImportRequest,
    fastapi_request: Request,
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        result = await asyncio.to_thread(
            get_knowledge_service().register_inbox_path,
            user_id=_get_user_id(fastapi_request),
            relative_path=body.relative_path,
            title=body.title,
            product=body.product,
            dimension=body.dimension,
            market_scope=body.market_scope,
            authority_tier=body.authority_tier,
            published_at=body.published_at,
            space_id=body.space_id,
        )
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _queue_knowledge_job(result)


def _load_intelligence_items(item_keys: list[str]) -> list[dict]:
    from competition.intelligence_repo import IntelligenceRepository

    with IntelligenceRepository() as repository:
        items = repository.get_items_by_keys(item_keys)
        for item in items:
            item["versions"] = repository.get_versions(item["item_key"])
        return items


@router.post("/knowledge/import-intelligence", status_code=202)
async def import_intelligence_to_knowledge(
    body: KnowledgeIntelligenceImportRequest,
    fastapi_request: Request,
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    items = await asyncio.to_thread(_load_intelligence_items, body.item_keys)
    if not items:
        raise HTTPException(status_code=404, detail="No matching intelligence items were found")
    service = get_knowledge_service()
    imports: list[dict] = []
    for item in items:
        result = await asyncio.to_thread(
            service.queue_intelligence_history,
            user_id=_get_user_id(fastapi_request),
            item=item,
            title=body.title,
            authority_tier=body.authority_tier,
            space_id=body.space_id,
        )
        imports.append(_queue_knowledge_job(result))
    return {"imports": imports, "requested": len(body.item_keys), "found": len(items)}


@router.get("/knowledge/documents")
async def list_knowledge_documents(
    fastapi_request: Request,
    status: str | None = None,
    product: str | None = None,
    source_type: str | None = None,
    space_id: str | None = None,
    approval_status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    documents = await asyncio.to_thread(
        get_knowledge_service().list_documents,
        _get_user_id(fastapi_request),
        status=status,
        product=product,
        source_type=source_type,
        space_id=space_id,
        approval_status=approval_status,
        limit=limit,
        offset=offset,
    )
    return {"documents": documents}


@router.get("/knowledge/documents/{document_id}")
async def get_knowledge_document(document_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    document = await asyncio.to_thread(get_knowledge_service().document_detail, document_id, _get_user_id(fastapi_request))
    if document is None:
        raise HTTPException(status_code=404, detail="Knowledge document not found")
    return document


@router.delete("/knowledge/documents/{document_id}")
async def delete_knowledge_document(document_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    deleted = await asyncio.to_thread(get_knowledge_service().delete_document, document_id, _get_user_id(fastapi_request))
    if not deleted:
        raise HTTPException(status_code=404, detail="Knowledge document not found")
    return {"deleted": True, "document_id": document_id}


@router.post("/knowledge/documents/{document_id}/reindex", status_code=202)
async def reindex_knowledge_document(document_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        job = await asyncio.to_thread(get_knowledge_service().queue_reindex, document_id, _get_user_id(fastapi_request))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _queue_knowledge_job(job)


@router.post("/knowledge/rebuild", status_code=202)
async def rebuild_knowledge_index(fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    job = await asyncio.to_thread(get_knowledge_service().queue_rebuild, _get_user_id(fastapi_request))
    return _queue_knowledge_job(job)


@router.get("/knowledge/jobs")
async def list_knowledge_jobs(fastapi_request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict:
    from competition.knowledge_service import get_knowledge_service

    jobs = await asyncio.to_thread(get_knowledge_service().list_jobs, _get_user_id(fastapi_request), limit)
    return {"jobs": jobs}


@router.get("/knowledge/jobs/{job_id}")
async def get_knowledge_job(job_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    job = await asyncio.to_thread(get_knowledge_service().get_job, job_id, _get_user_id(fastapi_request))
    if job is None:
        raise HTTPException(status_code=404, detail="Knowledge job not found")
    return job


@router.post("/knowledge/jobs/{job_id}/retry", status_code=202)
async def retry_knowledge_job(job_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        job = await asyncio.to_thread(
            get_knowledge_service().retry_job,
            job_id,
            _get_user_id(fastapi_request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _queue_knowledge_job(job)


@router.post("/knowledge/search")
async def search_knowledge(body: KnowledgeSearchRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_index import KnowledgeUnavailableError
    from competition.knowledge_quota import QuotaExceeded
    from competition.knowledge_service import get_knowledge_service
    from competition.knowledge_types import RetrievalFilters

    if body.temporal_mode == "as_of":
        if not body.as_of:
            raise HTTPException(status_code=422, detail="as_of is required when temporal_mode is 'as_of'")
        try:
            from datetime import datetime

            datetime.fromisoformat(body.as_of.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="as_of must be an ISO 8601 timestamp") from exc

    filters = RetrievalFilters(
        products=tuple(body.products),
        dimensions=tuple(body.dimensions),
        market_scope=body.market_scope,
        source_types=tuple(body.source_types),
        authority_tiers=tuple(body.authority_tiers),
        published_after=body.published_after,
        published_before=body.published_before,
        include_reports=body.include_reports,
        temporal_mode=body.temporal_mode,
        as_of=body.as_of,
        space_ids=tuple(body.space_ids),
        retrieval_mode=body.retrieval_mode,
    )
    try:
        service = get_knowledge_service()
        if body.advanced:
            hits, plan = await asyncio.to_thread(
                service.search_planned,
                body.query,
                user_id=_get_user_id(fastapi_request),
                filters=filters,
                limit=body.limit,
                query_expansion=body.query_expansion,
                ranking_profile=body.ranking_profile,
                retrieval_mode=body.retrieval_mode,
                rerank=body.rerank,
            )
        else:
            hits = await asyncio.to_thread(
                service.search,
                body.query,
                user_id=_get_user_id(fastapi_request),
                filters=filters,
                limit=body.limit,
                ranking_profile=body.ranking_profile,
                retrieval_mode=body.retrieval_mode,
                rerank=body.rerank,
            )
            plan = None
    except KnowledgeUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(exc.retry_after)}) from exc
    return {
        "query": body.query,
        "hits": [hit.to_dict() for hit in hits],
        "plan": plan.to_dict() if plan is not None else None,
        "ranking_profile": body.ranking_profile,
        "retrieval_mode": body.retrieval_mode,
        "rerank": body.rerank,
    }


@router.get("/knowledge/timeline")
async def get_knowledge_timeline(
    fastapi_request: Request,
    product: str | None = None,
    dimension: str | None = None,
    space_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    return await asyncio.to_thread(
        get_knowledge_service().timeline,
        _get_user_id(fastapi_request),
        product=product,
        dimension=dimension,
        space_id=space_id,
        limit=limit,
    )


@router.post("/knowledge/evaluate")
async def evaluate_knowledge_retrieval(body: KnowledgeEvaluationRequest, fastapi_request: Request) -> dict:
    """Run deterministic offline retrieval/grounding evaluation and persist its result."""
    from competition.knowledge_eval import (
        EvaluationThresholds,
        check_thresholds,
        compute_answer_quality_metrics,
        compute_governance_metrics,
        compute_planning_metrics,
        compute_retrieval_metrics,
        compute_robustness_metrics,
        compute_runtime_metrics,
        compute_verification_metrics,
        evaluate_governance_cases,
        evaluation_coverage,
    )
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository, compare_evaluation_metrics
    from competition.knowledge_quota import QuotaExceeded, quota

    if not body.cases and not body.verification_cases and not body.planning_cases and not body.governance_cases and not body.answer_quality_cases:
        raise HTTPException(status_code=422, detail="At least one evaluation case is required")
    try:
        quota.check(_get_user_id(fastapi_request), "evaluation")
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(exc.retry_after)}) from exc
    metrics: dict[str, Any] = {}
    if body.cases:
        metrics["retrieval"] = compute_retrieval_metrics(body.cases, k=body.k)
        metrics["robustness"] = compute_robustness_metrics(body.cases, k=body.k)
        metrics["runtime"] = compute_runtime_metrics(
            body.cases,
            body.runtime_logs,
            pricing=body.pricing,
            wall_time_ms=body.runtime_wall_time_ms,
            concurrency=body.runtime_concurrency,
        )
        metrics["coverage"] = evaluation_coverage(
            body.cases,
            minimum_cases=body.minimum_case_count,
            required_categories=tuple(body.required_categories),
        )
    if body.verification_cases:
        metrics["verification"] = compute_verification_metrics(body.verification_cases)
    if body.planning_cases:
        metrics["planning"] = compute_planning_metrics(body.planning_cases)
    if body.governance_cases:
        governance = evaluate_governance_cases(body.governance_cases)
        metrics["governance"] = compute_governance_metrics(governance)
    if body.answer_quality_cases:
        metrics["answer_quality"] = compute_answer_quality_metrics(body.answer_quality_cases)
    threshold_fields = set(EvaluationThresholds.__dataclass_fields__)
    threshold_values = {key: value for key, value in body.thresholds.items() if key in threshold_fields}
    thresholds = EvaluationThresholds(**threshold_values)
    failures: list[str] = []
    if metrics.get("retrieval"):
        failures.extend(check_thresholds(metrics["retrieval"], thresholds, k=body.k))
    failures.extend(f"coverage.{warning}" for warning in (metrics.get("coverage") or {}).get("warnings", []))
    for group in ("verification", "planning", "governance", "robustness", "runtime"):
        group_metrics = metrics.get(group)
        if group_metrics:
            failures.extend(check_thresholds({group: group_metrics}, thresholds, k=body.k))
    status = "passed" if not failures else "failed"
    user_id = _get_user_id(fastapi_request)
    with KnowledgeEvaluationRepository() as repository:
        previous = repository.previous(user_id, body.dataset_name)
        regression = compare_evaluation_metrics(metrics, previous)
        run = repository.save(
            user_id=user_id,
            dataset_name=body.dataset_name,
            status=status,
            metrics={"schema_version": "rag-evaluation.v1", **metrics, "regression": regression},
            failures=failures,
            case_count=(
                len(body.cases)
                + len(body.verification_cases)
                + len(body.planning_cases)
                + len(body.governance_cases)
                + len(body.answer_quality_cases)
            ),
        )
    return {"ok": not failures, "regression": regression, **run}


@router.get("/knowledge/evaluations")
async def list_knowledge_evaluations(fastapi_request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        return {"runs": repository.list(_get_user_id(fastapi_request), limit=limit)}


@router.post("/knowledge/evaluation-datasets", status_code=201)
async def save_knowledge_evaluation_dataset(body: KnowledgeDatasetRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    if not body.cases:
        raise HTTPException(status_code=422, detail="At least one evaluation case is required")
    with KnowledgeEvaluationRepository() as repository:
        dataset = repository.save_dataset(
            user_id=_get_user_id(fastapi_request),
            dataset_name=body.dataset_name,
            version=body.version,
            cases=body.cases,
            metadata=body.metadata,
        )
    return {"dataset": dataset}


@router.get("/knowledge/evaluation-datasets")
async def list_knowledge_evaluation_datasets(fastapi_request: Request, dataset_name: str | None = None, limit: int = Query(default=100, ge=1, le=500)) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        return {"datasets": repository.list_datasets(_get_user_id(fastapi_request), dataset_name=dataset_name, limit=limit)}


@router.post("/knowledge/evaluation-datasets/from-feedback", status_code=201)
async def create_feedback_evaluation_dataset(body: KnowledgeFeedbackDatasetRequest, fastapi_request: Request) -> dict:
    """Turn explicit retrieval judgments into a versioned evaluation dataset."""
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        dataset = repository.build_feedback_dataset(
            _get_user_id(fastapi_request),
            dataset_name=body.dataset_name,
            version=body.version,
            limit=body.limit,
        )
    return {"dataset": dataset}


@router.post("/knowledge/retrieval-experiments", status_code=201)
async def create_knowledge_retrieval_experiment(body: KnowledgeExperimentRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_eval import (
        aggregate_query_metrics,
        compare_metric_sets,
        compute_retrieval_metrics,
        evaluation_coverage,
    )
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository
    from competition.knowledge_quota import QuotaExceeded, quota

    user_id = _get_user_id(fastapi_request)
    try:
        quota.check(user_id, "evaluation")
    except QuotaExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(exc.retry_after)}) from exc
    with KnowledgeEvaluationRepository() as repository:
        baseline_cases = list(body.baseline_cases)
        candidate_cases = list(body.candidate_cases)
        if body.dataset_name and (not baseline_cases or not candidate_cases):
            dataset = repository.get_dataset(user_id, body.dataset_name, body.dataset_version or "v1")
            if dataset:
                baseline_cases = baseline_cases or list(dataset.get("cases") or [])
                candidate_cases = candidate_cases or list(dataset.get("cases") or [])
        metrics: dict[str, Any] = {"baseline_strategy": body.baseline, "candidate_strategy": body.candidate}
        if baseline_cases:
            metrics["baseline"] = compute_retrieval_metrics(baseline_cases, k=body.k)
            metrics["baseline_by_group"] = aggregate_query_metrics(baseline_cases, k=body.k)
            metrics["baseline_coverage"] = evaluation_coverage(baseline_cases)
        if candidate_cases:
            metrics["candidate"] = compute_retrieval_metrics(candidate_cases, k=body.k)
            metrics["candidate_by_group"] = aggregate_query_metrics(candidate_cases, k=body.k)
            metrics["candidate_coverage"] = evaluation_coverage(candidate_cases)
        if "baseline" in metrics and "candidate" in metrics:
            comparison = compare_metric_sets(metrics["baseline"], metrics["candidate"])
            metrics["delta"] = comparison["absolute_delta"]
            metrics["comparison"] = comparison
        experiment = repository.save_experiment(
            user_id=user_id,
            name=body.name,
            baseline=body.baseline,
            candidate=body.candidate,
            metrics=metrics,
            status="completed" if "baseline" in metrics and "candidate" in metrics else "draft",
        )
    return {"experiment": experiment}


@router.get("/knowledge/retrieval-experiments")
async def list_knowledge_retrieval_experiments(fastapi_request: Request, limit: int = Query(default=100, ge=1, le=500)) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        return {"experiments": repository.list_experiments(_get_user_id(fastapi_request), limit=limit)}


@router.post("/knowledge/retrieval-feedback", status_code=201)
async def save_knowledge_retrieval_feedback(
    body: KnowledgeRetrievalFeedbackRequest,
    fastapi_request: Request,
) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository
    from competition.knowledge_service import get_knowledge_service

    user_id = _get_user_id(fastapi_request)
    chunk = await asyncio.to_thread(get_knowledge_service().get_chunk, body.chunk_id, user_id)
    if chunk is None:
        raise HTTPException(status_code=404, detail="Knowledge chunk not found")
    with KnowledgeEvaluationRepository() as repository:
        feedback = repository.save_feedback(
            user_id=user_id,
            retrieval_id=body.retrieval_id,
            query=body.query,
            chunk_id=body.chunk_id,
            action=body.action,
            note=body.note,
        )
        summary = repository.feedback_summary(user_id)
    get_knowledge_service().invalidate_retrieval_cache(user_id)
    return {"feedback": feedback, "summary": summary}


@router.get("/knowledge/retrieval-feedback")
async def list_knowledge_retrieval_feedback(
    fastapi_request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        return {
            "feedback": repository.list_feedback(_get_user_id(fastapi_request), limit=limit),
            "summary": repository.feedback_summary(_get_user_id(fastapi_request)),
        }


@router.post("/knowledge/online-metrics", status_code=201)
async def record_knowledge_online_metric(body: KnowledgeOnlineMetricRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    user_id = _get_user_id(fastapi_request)
    try:
        with KnowledgeEvaluationRepository() as repository:
            metric = repository.record_online_metric(
                user_id=user_id,
                metric_name=body.metric_name,
                value=body.value,
                sample_count=body.sample_count,
                dimensions=body.dimensions,
                observed_at=body.observed_at,
            )
            summary = repository.online_metric_summary(user_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"metric": metric, "summary": summary}


@router.get("/knowledge/online-metrics")
async def list_knowledge_online_metrics(
    fastapi_request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        return {
            "metrics": repository.list_online_metrics(_get_user_id(fastapi_request), limit=limit),
            "summary": repository.online_metric_summary(_get_user_id(fastapi_request), limit=limit),
        }


@router.get("/knowledge/online-metrics/trends")
async def list_knowledge_online_metric_trends(
    fastapi_request: Request,
    metric_name: str = Query(..., min_length=1, max_length=120),
    limit: int = Query(default=30, ge=1, le=365),
) -> dict:
    from competition.knowledge_evaluation_repo import KnowledgeEvaluationRepository

    with KnowledgeEvaluationRepository() as repository:
        return {
            "metric_name": metric_name,
            "trend": repository.online_metric_trend(_get_user_id(fastapi_request), metric_name, limit=limit),
        }


@router.get("/knowledge/retrieval-logs")
async def list_knowledge_retrieval_logs(
    fastapi_request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    """Expose the caller-scoped retrieval trace for RAG explainability."""
    from competition.knowledge_service import get_knowledge_service

    logs = await asyncio.to_thread(
        get_knowledge_service().retrieval_logs,
        _get_user_id(fastapi_request),
        limit=limit,
    )
    return {"logs": logs}


@router.get("/knowledge/spaces")
async def list_knowledge_spaces(fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    spaces = await asyncio.to_thread(get_knowledge_service().list_spaces, _get_user_id(fastapi_request))
    return {"spaces": spaces}


@router.post("/knowledge/spaces", status_code=201)
async def create_knowledge_space(body: KnowledgeSpaceCreateRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    space = await asyncio.to_thread(
        get_knowledge_service().create_space,
        _get_user_id(fastapi_request),
        name=body.name,
        description=body.description,
        require_approval=body.require_approval,
        retention_days=body.retention_days,
    )
    return {"space": space}


@router.patch("/knowledge/spaces/{space_id}")
async def update_knowledge_space(space_id: str, body: KnowledgeSpaceUpdateRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    values = body.model_dump(exclude_none=True)
    try:
        space = await asyncio.to_thread(
            get_knowledge_service().update_space,
            _get_user_id(fastapi_request),
            space_id,
            **values,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"space": space}


@router.get("/knowledge/spaces/{space_id}/members")
async def list_knowledge_space_members(space_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        members = await asyncio.to_thread(get_knowledge_service().list_space_members, _get_user_id(fastapi_request), space_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"members": members}


@router.put("/knowledge/spaces/{space_id}/members")
async def set_knowledge_space_member(space_id: str, body: KnowledgeSpaceMemberRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        members = await asyncio.to_thread(
            get_knowledge_service().set_space_member,
            _get_user_id(fastapi_request),
            space_id,
            body.user_id,
            body.role,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"members": members}


@router.delete("/knowledge/spaces/{space_id}/members/{member_id}")
async def remove_knowledge_space_member(space_id: str, member_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        removed = await asyncio.to_thread(
            get_knowledge_service().remove_space_member,
            _get_user_id(fastapi_request),
            space_id,
            member_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="Knowledge-space member not found")
    return {"removed": True}


@router.post("/knowledge/documents/{document_id}/review")
async def review_knowledge_document(document_id: str, body: KnowledgeReviewRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        document = await asyncio.to_thread(
            get_knowledge_service().review_document,
            _get_user_id(fastapi_request),
            document_id,
            body.decision,
            feedback_type=body.feedback_type,
            reason=body.reason,
            correction=body.correction,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"document": document}


@router.get("/knowledge/reviews")
async def list_knowledge_reviews(
    fastapi_request: Request,
    space_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    reviews = await asyncio.to_thread(
        get_knowledge_service().list_review_feedback,
        _get_user_id(fastapi_request),
        space_id=space_id,
        limit=limit,
    )
    return {"reviews": reviews}


@router.get("/knowledge/governance/stats")
async def get_knowledge_governance_stats(
    fastapi_request: Request,
    space_id: str | None = None,
) -> dict:
    """Return aggregate document, relation, and hypothesis governance metrics."""
    from competition.knowledge_service import get_knowledge_service

    try:
        stats = await asyncio.to_thread(
            get_knowledge_service().governance_stats,
            _get_user_id(fastapi_request),
            space_id=space_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"stats": stats}


@router.get("/knowledge/deletions")
async def list_knowledge_deletions(
    fastapi_request: Request,
    space_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    records = await asyncio.to_thread(
        get_knowledge_service().deletion_audit,
        _get_user_id(fastapi_request),
        space_id=space_id,
        limit=limit,
    )
    return {"records": records}


@router.post("/knowledge/retention/run")
async def run_knowledge_retention(fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    return await asyncio.to_thread(
        get_knowledge_service().purge_expired,
        actor_id=_get_user_id(fastapi_request),
    )


@router.get("/knowledge/events")
async def list_knowledge_events(
    fastapi_request: Request,
    space_id: str | None = None,
    entity_id: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    events = await asyncio.to_thread(
        get_knowledge_service().list_events,
        _get_user_id(fastapi_request),
        space_id=space_id,
        entity_id=entity_id,
        limit=limit,
    )
    return {"events": events}


@router.get("/knowledge/insights")
async def list_knowledge_insights(fastapi_request: Request, space_id: str | None = None) -> dict:
    from competition.knowledge_service import get_knowledge_service

    insights = await asyncio.to_thread(
        get_knowledge_service().list_insights,
        _get_user_id(fastapi_request),
        space_id=space_id,
    )
    return {"insights": insights}


@router.get("/knowledge/entities")
async def list_knowledge_entities(
    fastapi_request: Request,
    space_id: str | None = None,
    entity_type: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        entities = await asyncio.to_thread(
            get_knowledge_service().list_entities,
            _get_user_id(fastapi_request),
            space_id=space_id,
            entity_type=entity_type,
            limit=limit,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"entities": entities}


@router.post("/knowledge/entities/{entity_id}/aliases", status_code=201)
async def add_knowledge_entity_alias(
    entity_id: str,
    body: KnowledgeEntityAliasRequest,
    fastapi_request: Request,
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        entity = await asyncio.to_thread(
            get_knowledge_service().add_entity_alias,
            _get_user_id(fastapi_request),
            entity_id,
            body.alias,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"entity": entity}


@router.post("/knowledge/entities/{entity_id}/merge", status_code=201)
async def merge_knowledge_entity(entity_id: str, body: KnowledgeEntityMergeRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        entity = await asyncio.to_thread(
            get_knowledge_service().merge_entities,
            _get_user_id(fastapi_request),
            entity_id,
            body.target_entity_id,
            reason=body.reason,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"entity": entity}


@router.get("/knowledge/entity-merge-audits")
async def list_knowledge_entity_merge_audits(fastapi_request: Request, space_id: str | None = None, limit: int = Query(default=100, ge=1, le=500)) -> dict:
    from competition.knowledge_service import get_knowledge_service

    return {"audits": await asyncio.to_thread(get_knowledge_service().list_entity_merge_audits, _get_user_id(fastapi_request), space_id=space_id, limit=limit)}


@router.post("/knowledge/entity-merge-audits/{audit_id}/restore")
async def restore_knowledge_entity_merge(audit_id: str, fastapi_request: Request) -> dict:
    """Restore the entity state captured before a merge operation."""
    from competition.knowledge_service import get_knowledge_service

    try:
        entity = await asyncio.to_thread(
            get_knowledge_service().restore_entity_merge,
            _get_user_id(fastapi_request),
            audit_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "entity": entity}


@router.post("/knowledge/insights/refresh")
async def refresh_knowledge_insights(space_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        insights = await asyncio.to_thread(
            get_knowledge_service().refresh_insights,
            _get_user_id(fastapi_request),
            space_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"insights": insights}


@router.get("/knowledge/graph")
async def get_knowledge_graph(
    fastapi_request: Request,
    space_id: str | None = None,
    entity_id: str | None = None,
    relation_type: str | None = None,
    temporal_mode: str = Query(default="current", pattern=r"^(current|historical|all|as_of)$"),
    as_of: str | None = None,
    limit: int = Query(default=500, ge=1, le=2000),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        return await asyncio.to_thread(
            get_knowledge_service().graph,
            _get_user_id(fastapi_request),
            space_id=space_id,
            entity_id=entity_id,
            relation_type=relation_type,
            temporal_mode=temporal_mode,
            as_of=as_of,
            limit=limit,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/knowledge/graph/rebuild")
async def rebuild_knowledge_graph(space_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        return await asyncio.to_thread(
            get_knowledge_service().rebuild_graph,
            _get_user_id(fastapi_request),
            space_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/knowledge/graph/relations/{relation_id}/review")
async def review_knowledge_relation(
    relation_id: str,
    body: KnowledgeRelationReviewRequest,
    fastapi_request: Request,
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        relation = await asyncio.to_thread(
            get_knowledge_service().review_relation,
            _get_user_id(fastapi_request),
            relation_id,
            **body.model_dump(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "relation": relation}


@router.get("/knowledge/graph/audits")
async def list_knowledge_relation_audits(
    fastapi_request: Request,
    relation_id: str | None = None,
    space_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        audits = await asyncio.to_thread(
            get_knowledge_service().relation_audits,
            _get_user_id(fastapi_request),
            relation_id=relation_id,
            space_id=space_id,
            limit=limit,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"audits": audits}


@router.get("/knowledge/graph/conflicts")
async def list_knowledge_relation_conflicts(
    fastapi_request: Request,
    space_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        conflicts = await asyncio.to_thread(
            get_knowledge_service().relation_conflicts,
            _get_user_id(fastapi_request),
            space_id=space_id,
            limit=limit,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"conflicts": conflicts}


@router.post("/knowledge/graph/hypotheses", status_code=201)
async def create_knowledge_hypothesis(body: KnowledgeHypothesisRequest, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        hypothesis = await asyncio.to_thread(
            get_knowledge_service().create_hypothesis,
            _get_user_id(fastapi_request),
            **body.model_dump(),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "hypothesis": hypothesis}


@router.get("/knowledge/graph/hypotheses")
async def list_knowledge_hypotheses(
    fastapi_request: Request,
    space_id: str | None = None,
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        hypotheses = await asyncio.to_thread(
            get_knowledge_service().list_hypotheses,
            _get_user_id(fastapi_request),
            space_id=space_id,
            status=status,
            limit=limit,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"hypotheses": hypotheses}


@router.post("/knowledge/graph/hypotheses/{hypothesis_id}/transition")
async def transition_knowledge_hypothesis(
    hypothesis_id: str,
    body: KnowledgeHypothesisTransitionRequest,
    fastapi_request: Request,
) -> dict:
    from competition.knowledge_service import get_knowledge_service

    try:
        hypothesis = await asyncio.to_thread(
            get_knowledge_service().transition_hypothesis,
            _get_user_id(fastapi_request),
            hypothesis_id,
            body.status,
            notes=body.notes,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True, "hypothesis": hypothesis}


@router.get("/knowledge/chunks/{chunk_id}")
async def get_knowledge_chunk(chunk_id: str, fastapi_request: Request) -> dict:
    from competition.knowledge_service import get_knowledge_service

    chunk = await asyncio.to_thread(get_knowledge_service().get_chunk, chunk_id, _get_user_id(fastapi_request))
    if chunk is None:
        raise HTTPException(status_code=404, detail="Knowledge chunk not found")
    return chunk


@router.post("/analyze", response_model=AnalyzeResponse)
async def analyze(request: AnalyzeRequest, fastapi_request: Request) -> AnalyzeResponse:
    """Create an analysis thread and start only after its Brief is effective."""
    import uuid
    from datetime import UTC, datetime

    from competition.brief import brief_from_request_with_optional_model, detect_confirmation_mode, validate_confirmation_brief
    from competition.db import claim_analysis_start, init_db, upsert_analysis
    from competition.db import list_history as _db_list_history

    thread_id = f"comp-{uuid.uuid4().hex[:12]}"
    user_id = _get_user_id(fastapi_request)
    _associate_thread(thread_id, user_id)

    mode = detect_confirmation_mode(request.query, request.confirmation_mode)
    brief_builder = brief_from_request_with_optional_model
    brief_future = asyncio.get_event_loop().run_in_executor(
        None,
        brief_builder,
        request.query,
        request.target_products,
        request.industry,
        request.persona,
    )
    brief = (
        await brief_future
        if brief_future is not None
        else brief_builder(
            request.query,
            request.target_products,
            request.industry,
            request.persona,
        )
    )
    if mode == "skip" and brief.readiness != "ready":
        raise HTTPException(
            status_code=422,
            detail={"message": "confirmation_mode=skip requires at least two clear products and an unambiguous scope", "analysis_brief": brief.model_dump()},
        )

    # Persist to DB on creation (§18)
    # Generate initial title: "新建分析 {N}"
    conn = init_db()
    existing_count = len(_db_list_history(conn, limit=1000))
    conn.close()
    initial_title = f"新建分析 {existing_count + 1}"

    # Store entry immediately — frontend can start polling right away
    _store[thread_id] = {
        "status": "awaiting_confirmation",
        "state": {
            "messages": [],
            "thread_id": thread_id,
            "user_id": user_id,
            "user_request": request.query,
            "target_products": brief.target_products,
            "analysis_brief": brief.model_dump(),
            "persona": request.persona,
            "industry": request.industry,
            "collected_data": [],
            "context_report": request.context_report,
            "budget_policy": request.budget_policy,
        },
        "created_at": datetime.now(UTC).isoformat(),
        "query": request.query,
        "products": brief.target_products,
        "title": initial_title,
    }

    upsert_analysis(
        thread_id=thread_id,
        status="awaiting_confirmation",
        user_id=user_id,
        query=request.query,
        products=brief.target_products,
        industry=request.industry,
        persona=request.persona,
        title=initial_title,
        analysis_brief=brief.model_dump(),
    )

    if mode == "always" or brief.readiness != "ready":
        return AnalyzeResponse(thread_id=thread_id, status="awaiting_confirmation", analysis_brief=brief.model_dump())

    confirmed = validate_confirmation_brief(brief).model_copy(
        update={
            "confirmation_source": "bypass" if mode == "skip" else "auto",
        }
    )
    result = claim_analysis_start(
        thread_id,
        brief.revision,
        confirmed.model_dump(),
        confirmation_source="bypass" if mode == "skip" else "auto",
    )
    if result.get("result") != "claimed":
        raise HTTPException(status_code=409, detail="Unable to claim analysis start")
    _start_analysis_worker(thread_id, request.query, confirmed.model_dump(), user_id)

    return AnalyzeResponse(thread_id=thread_id, status="running", analysis_brief=confirmed.model_dump())


def _start_analysis_worker(
    thread_id: str,
    query: str,
    analysis_brief: dict,
    user_id: str = "default",
    event_loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Submit exactly one resolver/graph worker after the DB claim."""
    entry = _store.get(thread_id)
    if entry is not None:
        entry["status"] = "running"
        entry.setdefault("state", {})["analysis_brief"] = analysis_brief
        entry["state"]["thread_id"] = thread_id
        entry["state"]["user_id"] = user_id
        entry["state"]["target_products"] = analysis_brief.get("target_products", [])
    try:
        loop = event_loop or asyncio.get_event_loop()
        loop.run_in_executor(
            None,
            _resolve_and_run_graph,
            thread_id,
            query,
            analysis_brief.get("target_products", []),
            user_id,
            analysis_brief,
        )
    except Exception as exc:
        from competition.db import restore_analysis_to_waiting

        restore_analysis_to_waiting(thread_id, error=f"Worker submission failed: {exc}")
        if entry is not None:
            entry["status"] = "awaiting_confirmation"
        raise HTTPException(status_code=503, detail="Analysis worker could not be started") from exc


def start_analysis_for_a2a(
    query: str,
    target_products: list[str] | None = None,
    *,
    user_id: str = "default",
    context_report: dict | None = None,
    event_loop: asyncio.AbstractEventLoop | None = None,
) -> dict:
    """Create an internal analysis thread for the standalone A2A adapter."""
    import uuid
    from datetime import UTC, datetime

    from competition.brief import brief_from_request_with_optional_model
    from competition.db import (
        claim_analysis_start,
        init_db,
        upsert_analysis,
    )
    from competition.db import (
        list_history as _db_list_history,
    )

    query = str(query or "").strip()
    if not query:
        raise ValueError("A2A message must contain text")
    products = [str(item).strip() for item in (target_products or []) if str(item).strip()]
    brief = brief_from_request_with_optional_model(query, products, "general", "pm")
    thread_id = f"comp-a2a-{uuid.uuid4().hex[:12]}"
    _associate_thread(thread_id, user_id)
    conn = init_db()
    title = f"新建分析 {len(_db_list_history(conn, limit=1000)) + 1}"
    conn.close()
    entry = {
        "status": "awaiting_confirmation",
        "state": {
            "messages": [],
            "thread_id": thread_id,
            "user_id": user_id,
            "user_request": query,
            "target_products": brief.target_products,
            "analysis_brief": brief.model_dump(),
            "persona": "pm",
            "industry": "general",
            "collected_data": [],
            "context_report": context_report,
        },
        "created_at": datetime.now(UTC).isoformat(),
        "query": query,
        "products": brief.target_products,
        "title": title,
    }
    _store[thread_id] = entry
    upsert_analysis(
        thread_id=thread_id,
        status="awaiting_confirmation",
        user_id=user_id,
        query=query,
        products=brief.target_products,
        industry="general",
        persona="pm",
        title=title,
        analysis_brief=brief.model_dump(),
    )
    if brief.readiness != "ready":
        return {"thread_id": thread_id, "status": "awaiting_confirmation", "analysis_brief": brief.model_dump()}
    confirmed = brief.model_copy(update={"confirmation_source": "a2a"})
    result = claim_analysis_start(thread_id, confirmed.revision, confirmed.model_dump(), confirmation_source="a2a")
    if result.get("result") != "claimed":
        raise RuntimeError("Unable to claim analysis start")
    _start_analysis_worker(thread_id, query, confirmed.model_dump(), user_id, event_loop=event_loop)
    return {"thread_id": thread_id, "status": "running", "analysis_brief": confirmed.model_dump()}


def continue_analysis_for_a2a(
    thread_id: str,
    message: str,
    *,
    user_id: str = "default",
    brief: dict | None = None,
    event_loop: asyncio.AbstractEventLoop | None = None,
) -> dict:
    """Continue an A2A task after an Analysis Brief/input-required pause."""
    from competition.brief import validate_confirmation_brief
    from competition.db import claim_analysis_start

    entry = _store.get(thread_id) or _restore_state_from_db(thread_id)
    if not entry:
        raise ValueError("Analysis thread not found")
    owner = _thread_owners.get(thread_id) or entry.get("state", {}).get("user_id") or "default"
    if owner != user_id and user_id != "default":
        raise PermissionError("Analysis thread belongs to another caller")
    current = entry.get("state", {}).get("analysis_brief") or {}
    effective = brief or current
    if not effective:
        raise ValueError("A2A continuation requires an analysis brief")
    confirmed = validate_confirmation_brief(effective).model_copy(update={"confirmation_source": "a2a"})
    result = claim_analysis_start(thread_id, confirmed.revision, confirmed.model_dump(), confirmation_source="a2a")
    if result.get("result") != "claimed":
        status = entry.get("status") or "running"
        return {"thread_id": thread_id, "status": status, "analysis_brief": confirmed.model_dump()}
    query = entry.get("query") or entry.get("state", {}).get("user_request") or message
    _start_analysis_worker(thread_id, query, confirmed.model_dump(), user_id, event_loop=event_loop)
    return {"thread_id": thread_id, "status": "running", "analysis_brief": confirmed.model_dump()}


def get_analysis_for_a2a(thread_id: str, *, user_id: str = "default") -> dict | None:
    """Return a sanitized internal snapshot for the A2A task adapter."""
    entry = _store.get(thread_id) or _restore_state_from_db(thread_id)
    if not entry:
        return None
    owner = _thread_owners.get(thread_id) or entry.get("state", {}).get("user_id") or "default"
    if owner != user_id and user_id != "default":
        raise PermissionError("Analysis thread belongs to another caller")
    state = entry.get("state", {})
    report = state.get("report_data")
    if hasattr(report, "model_dump"):
        report = report.model_dump()
    return {
        "thread_id": thread_id,
        "status": entry.get("status") or state.get("run_status") or "unknown",
        "progress": state.get("progress") or state.get("current_node") or "",
        "current_node": state.get("current_node") or "",
        "error": str(state.get("error") or "")[:500],
        "analysis_brief": state.get("analysis_brief") or entry.get("analysis_brief"),
        "report_data": report,
        "analysis_result": state.get("analysis_result"),
        "collected_data": state.get("collected_data") or [],
        "metrics": report.get("metrics") if isinstance(report, dict) else {},
    }


def cancel_analysis_for_a2a(thread_id: str, *, user_id: str = "default") -> bool:
    """Request cooperative cancellation for an internal analysis thread."""
    snapshot = get_analysis_for_a2a(thread_id, user_id=user_id)
    if snapshot is None:
        return False
    _cancel_flags[thread_id] = True
    entry = _store.get(thread_id)
    if entry:
        entry["status"] = "interrupted"
        entry.setdefault("state", {})["error"] = "Analysis cancelled by A2A caller"
    return True


@router.post("/{thread_id}/confirm", response_model=AnalyzeResponse)
async def confirm_analysis(thread_id: str, body: ConfirmAnalysisRequest, fastapi_request: Request) -> AnalyzeResponse:
    """Validate and atomically start a waiting Analysis Brief."""
    from competition.brief import validate_confirmation_brief
    from competition.db import claim_analysis_start, init_db

    _assert_thread_access(thread_id, fastapi_request)

    entry = _store.get(thread_id)
    if entry is None:
        entry = _restore_state_from_db(thread_id)
        if entry is not None:
            _store[thread_id] = entry
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

    try:
        confirmed = validate_confirmation_brief(body.brief)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    conn = init_db()
    try:
        result = claim_analysis_start(thread_id, body.expected_revision, confirmed.model_dump(), conn=conn)
    finally:
        conn.close()
    if result.get("result") == "not_found":
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")
    if result.get("result") == "conflict":
        raise HTTPException(status_code=409, detail={"message": "Brief revision or lifecycle conflict", "analysis_brief": result.get("brief")})
    if result.get("result") == "idempotent":
        return AnalyzeResponse(thread_id=thread_id, status=result.get("status", "running"), analysis_brief=result.get("brief"))

    _start_analysis_worker(thread_id, result.get("query", entry.get("query", "")), result["brief"], result.get("user_id", "default"))
    return AnalyzeResponse(thread_id=thread_id, status="running", analysis_brief=result["brief"])


@router.post("/{thread_id}/cancel")
async def cancel_analysis(thread_id: str, fastapi_request: Request) -> dict:
    """Cancel a running analysis. Data is preserved with status='interrupted'.

    Uses cooperative cancellation — the background thread checks the flag
    at node boundaries and exits gracefully, saving current state to DB.
    """
    _assert_thread_access(thread_id, fastapi_request)
    entry = _store.get(thread_id)
    if entry is None:
        entry = _restore_state_from_db(thread_id)
        if entry is not None:
            _store[thread_id] = entry
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

    if entry.get("status") == "awaiting_confirmation":
        entry["status"] = "interrupted"
        entry.setdefault("state", {})["error"] = "用户手动终止分析"
        try:
            from competition.db import upsert_analysis

            upsert_analysis(
                thread_id=thread_id,
                status="interrupted",
                user_id=_thread_owners.get(thread_id, "default"),
                query=entry.get("query", ""),
                products=entry.get("products", []),
            )
        except Exception:
            logger.exception("Failed to persist awaiting cancellation for %s", thread_id)
        return {"thread_id": thread_id, "status": "interrupted", "message": "Analysis cancelled before confirmation"}

    if entry.get("status") != "running":
        return {"thread_id": thread_id, "status": entry["status"], "message": "Analysis is not running"}

    # Set cooperative cancellation flag — the worker thread checks this
    _cancel_flags[thread_id] = True

    # Immediately mark as interrupted in the store so the frontend sees the
    # status change right away (polling every 2s). The background thread will
    # also call _finalize_cancelled when it reaches a check point, which is
    # idempotent.
    _store[thread_id]["status"] = "interrupted"
    _store[thread_id]["state"]["error"] = "用户手动终止分析"
    try:
        from competition.db import upsert_analysis

        upsert_analysis(
            thread_id=thread_id,
            status="interrupted",
            user_id=_thread_owners.get(thread_id, "default"),
            query=_store[thread_id].get("query", ""),
            products=_store[thread_id].get("products", []),
        )
    except Exception:
        logger.warning("Failed to persist interrupted status for thread %s", thread_id, exc_info=True)

    # Notify every SSE client through the same monotonic/replayable path as
    # graph events.  The old code only wrote to the shared queue, so one tab
    # could consume the cancellation event before another tab saw it.
    _emit_event(
        thread_id,
        "end",
        {"status": "interrupted", "message": "分析已终止"},
    )

    return {"thread_id": thread_id, "status": "cancelling", "message": "Cancellation requested"}


@router.get("/report/{thread_id}", response_model=ReportResponse)
async def get_report(
    thread_id: str,
    summary: bool = Query(False, description="Return a lightweight polling payload while analysis is active"),
    fastapi_request: Request = None,
) -> ReportResponse:
    """Get the generated report for a completed analysis."""
    _assert_thread_access(thread_id, fastapi_request)
    entry = _store.get(thread_id)
    if entry is None:
        # Fallback: load from SQLite (survives gateway restart)
        from competition.db import get_analysis, init_db

        conn = init_db()
        db_record = get_analysis(thread_id, conn=conn)
        conn.close()
        if db_record is None:
            raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

        history = _list_history(thread_id)
        record_status = db_record.get("status", "unknown")
        compact = summary and record_status not in {"completed", "approved", "failed", "interrupted", "error"}
        restored_phases = [] if compact else _load_phases(thread_id)
        restored_stage_results = [detail for phase in restored_phases for detail in (phase.get("details") or []) if isinstance(detail, dict) and detail.get("stage")]
        return ReportResponse(
            thread_id=thread_id,
            status=record_status,
            query=db_record.get("query", ""),
            title=db_record.get("title", ""),
            report_data=None if compact else db_record.get("report_data"),
            metrics=None if compact else db_record.get("metrics"),
            error=None,
            history_count=len(history),
            token_usage=[] if compact else db_record.get("token_usage", []),
            created_at=db_record.get("created_at"),
            phases=restored_phases,
            stage_results=restored_stage_results,
            analysis_brief=_normalize_restored_analysis_brief(
                db_record.get("analysis_brief"),
                query=db_record.get("query", ""),
                products=db_record.get("products") or [],
            ),
        )

    status = entry.get("status", "unknown")
    report_data = entry.get("state", {}).get("report_data")
    metrics = entry.get("state", {}).get("report_data", {}).get("metrics") if report_data else None
    error = entry.get("state", {}).get("error")
    history = _list_history(thread_id)
    token_usage_list = entry.get("token_usage", [])

    compact = summary and status not in {"completed", "approved", "failed", "interrupted", "error"}
    return ReportResponse(
        thread_id=thread_id,
        status=status,
        query=entry.get("query", ""),
        title=entry.get("title", ""),
        report_data=None if compact else report_data,
        metrics=None if compact else metrics,
        error=error,
        history_count=len(history),
        token_usage=[] if compact else token_usage_list,
        created_at=entry.get("created_at"),
        phases=[] if compact else _load_phases(thread_id),
        stage_results=[] if compact else (entry.get("state", {}).get("stage_results") or []),
        analysis_brief=_normalize_restored_analysis_brief(
            entry.get("state", {}).get("analysis_brief"),
            query=entry.get("query", ""),
            products=entry.get("products") or [],
        ),
    )


@router.get("/report/{thread_id}/history")
async def get_report_history(thread_id: str, fastapi_request: Request = None):
    """Get report revision history (from persisted BranchSnapshotStore)."""
    _assert_thread_access(thread_id, fastapi_request)
    entry = _store.get(thread_id)
    if entry is None:
        # Fallback: return history from DB even when _store is gone (gateway restart)
        from competition.db import get_analysis, init_db

        conn = init_db()
        db_record = get_analysis(thread_id, conn=conn)
        conn.close()
        if db_record is None:
            raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")
        history = _list_history(thread_id)
        return {"history": history, "count": len(history)}
    history = _list_history(thread_id)
    return {"history": history, "count": len(history)}


@router.get("/report/{thread_id}/versions/{version}")
async def get_report_version(thread_id: str, version: int, fastapi_request: Request = None):
    """Return the complete immutable snapshot for one report version."""
    _assert_thread_access(thread_id, fastapi_request)
    item = _snapshot_to_history(thread_id, version)
    if item is None:
        raise HTTPException(status_code=404, detail=f"Report version not found: {thread_id}/v{version}")
    latest = _current_db_version(thread_id)
    return {
        "thread_id": thread_id,
        "version": item["version"],
        "parent_version": item.get("parent_version"),
        "action": item.get("action"),
        "snapshot_status": item.get("snapshot_status", "unavailable"),
        "snapshot": item.get("snapshot"),
        "report_data": item.get("report_data"),
        "created_at": item.get("created_at"),
        "is_latest": latest == version,
    }


@router.get("/report/{thread_id}/versions/{from_version}/evidence-diff/{to_version}")
async def get_report_evidence_diff(
    thread_id: str,
    from_version: int,
    to_version: int,
    fastapi_request: Request = None,
):
    """Compare evidence facts between two immutable report versions."""
    _assert_thread_access(thread_id, fastapi_request)
    if from_version == to_version:
        raise HTTPException(status_code=422, detail="Evidence diff requires two different versions")
    old_item = _snapshot_to_history(thread_id, from_version)
    new_item = _snapshot_to_history(thread_id, to_version)
    if old_item is None or new_item is None:
        raise HTTPException(status_code=404, detail="Report version not found")
    from competition.evidence_diff import build_evidence_diff

    return build_evidence_diff(
        old_item.get("snapshot"),
        new_item.get("snapshot"),
        old_version=from_version,
        new_version=to_version,
    )


@router.get("/report/{thread_id}/trace")
async def get_execution_trace(thread_id: str, fastapi_request: Request = None) -> dict:
    """Return per-phase trace data for ALL analysis generations (R9/R10 process viewer)."""
    _assert_thread_access(thread_id, fastapi_request)
    from competition.db import get_phases, init_db

    conn = init_db()
    phase_rows = get_phases(thread_id, conn=conn)
    conn.close()

    # Keep the integer grouping for the legacy DAG calculation. New rows are
    # grouped by opaque generation_id below so report versions never drift from
    # reanalysis rounds or forks.
    version_phases: dict[int, list[dict]] = {}
    for p in phase_rows:
        v = p.get("version", 0)
        version_phases.setdefault(v, []).append(p)

    history_rows: list[dict] = []
    try:
        history_rows = _history_store.list_by_thread(thread_id)
    except Exception:
        logger.warning("Failed to load branch history for thread %s", thread_id, exc_info=True)

    version_actions = {row["version"]: row.get("action", "initial") for row in history_rows}
    exact_reports: dict[str, dict] = {}
    for row in history_rows:
        metadata = row.get("metadata_json") or {}
        generation_id = metadata.get("generation_id")
        if generation_id:
            exact_reports[str(generation_id)] = row

    action_label_map = {"initial": "初始分析", "rewrite": "重写", "reanalyze": "重分析", "replan": "重采集"}
    agent_map = {
        "orchestrator": "Orchestrator",
        "collector": "Collector",
        "analyst": "Analyst",
        "reviewer": "Reviewer",
        "writer": "Writer",
        "hitl_gate": "HITL Gate",
    }

    generations: list[GenerationTrace] = []
    grouped_phases: dict[tuple[str, str], list[dict]] = {}
    for phase in phase_rows:
        generation_id = phase.get("generation_id")
        group_key = ("exact", str(generation_id)) if generation_id else ("legacy", str(phase.get("version", 0)))
        grouped_phases.setdefault(group_key, []).append(phase)

    def _legacy_association(version: int) -> tuple[int | None, str, dict | None]:
        candidates = [row for row in history_rows if row.get("action", "initial") == version_actions.get(version, "initial")]
        if len(candidates) == 1:
            return candidates[0].get("version"), "legacy_inferred", candidates[0]
        return None, "unresolved", None

    for (association_kind, group_id), group_rows in sorted(grouped_phases.items(), key=lambda item: min((row.get("start_time") or "") for row in item[1])):
        version = int(group_rows[0].get("version", 0))
        exact_row = exact_reports.get(group_id) if association_kind == "exact" else None
        report_version = exact_row.get("version") if exact_row else None
        association = "exact" if exact_row else ("unresolved" if association_kind == "exact" else "legacy_inferred")
        if not exact_row and association_kind == "legacy":
            report_version, association, exact_row = _legacy_association(version)
        action = (exact_row or {}).get("action") if exact_row else version_actions.get(version, "initial")
        action = action or "initial"
        base_label = action_label_map.get(action, action)
        label = base_label if report_version in (None, 1) else f"{base_label} #{report_version}"
        if report_version is None and association_kind == "exact":
            label = f"{base_label}（未生成报告）"

        phases = []
        for p in group_rows:
            agent_name = p["phase_key"]
            for prefix, name in agent_map.items():
                if p["phase_key"].startswith(prefix):
                    agent_name = name
                    break
            start = p.get("start_time")
            end = p.get("end_time")
            duration_ms = 0
            if start and end:
                try:
                    from datetime import datetime as _dt

                    s = _dt.fromisoformat(start)
                    e = _dt.fromisoformat(end)
                    duration_ms = int((e - s).total_seconds() * 1000)
                except Exception:
                    logger.debug("Failed to parse phase timestamps start=%r end=%r", start, end, exc_info=True)

            phases.append(
                PhaseTraceEntry(
                    phase_key=p["phase_key"],
                    label=p["label"],
                    icon=p["icon"],
                    agent_name=agent_name,
                    tokens=p.get("tokens", 0),
                    start_time=start,
                    end_time=end,
                    duration_ms=duration_ms,
                    status=p.get("status", "completed"),
                    content=p.get("content", {}),
                    details=p.get("details", []),
                    json_output=p.get("json_output"),
                )
            )

        generations.append(
            GenerationTrace(
                version=version,
                generation_id=(group_id if association_kind == "exact" else None),
                report_version=report_version,
                parent_report_version=(exact_row or {}).get("parent_version") if exact_row else None,
                association=association,
                action=action,
                label=label,
                phases=phases,
            )
        )

    # Build dynamic DAG from actual execution data (not hardcoded)
    # Collect all phase keys and detect feedback loops from execution history
    all_phase_keys: set[str] = set()
    for phases in version_phases.values():
        for p in phases:
            all_phase_keys.add(p["phase_key"])

    def _node_ran(node_id: str) -> bool:
        return any(k == node_id or k.startswith(node_id + "_") or k.startswith(node_id) for k in all_phase_keys)

    # Detect feedback loops: if collector/analyst/writer ran in multiple versions, a loop happened
    collector_gens = {v for v, phases in version_phases.items() if any(p["phase_key"].startswith("collector") for p in phases)}
    has_reviewer_feedback = len(collector_gens) > 1
    has_hitl_replan = any(a == "replan" for a in version_actions.values())
    has_hitl_reanalyze = any(a == "reanalyze" for a in version_actions.values())
    has_hitl_rewrite = any(a == "rewrite" for a in version_actions.values())

    dag = DagStructure(
        nodes=[
            DagNode(id="orchestrator", label="解析意图", icon="🎯", status="done" if _node_ran("orchestrator") else "waiting"),
            DagNode(id="collector", label="信息采集", icon="🔍", status="done" if _node_ran("collector") else "waiting"),
            DagNode(id="analyst", label="对比分析", icon="📊", status="done" if _node_ran("analyst") else "waiting"),
            DagNode(id="reviewer", label="质量审查", icon="✅", status="done" if _node_ran("reviewer") else "waiting"),
            DagNode(id="writer", label="报告生成", icon="📝", status="done" if _node_ran("writer") else "waiting"),
            DagNode(id="hitl_gate", label="等待审批", icon="👤", status="done" if _node_ran("hitl_gate") else "waiting"),
        ],
        edges=[
            # Main forward edges: active if both endpoints ran
            DagEdge(id="e1", from_="orchestrator", to="collector", type="main", active=_node_ran("orchestrator") and _node_ran("collector")),
            DagEdge(id="e2", from_="collector", to="analyst", type="main", active=_node_ran("collector") and _node_ran("analyst")),
            DagEdge(id="e3", from_="analyst", to="reviewer", type="main", active=_node_ran("analyst") and _node_ran("reviewer")),
            DagEdge(id="e4", from_="reviewer", to="writer", type="main", active=_node_ran("reviewer") and _node_ran("writer")),
            DagEdge(id="e5", from_="writer", to="hitl_gate", type="main", active=_node_ran("writer") and _node_ran("hitl_gate")),
            # Feedback edges: only active if the corresponding loop actually happened
            DagEdge(id="e6", from_="reviewer", to="collector", type="feedback", active=has_reviewer_feedback),
            DagEdge(id="e7", from_="hitl_gate", to="collector", type="hitl_replan", active=has_hitl_replan),
            DagEdge(id="e8", from_="hitl_gate", to="analyst", type="hitl_reanalyze", active=has_hitl_reanalyze),
            DagEdge(id="e9", from_="hitl_gate", to="writer", type="hitl_rewrite", active=has_hitl_rewrite),
        ],
    )

    current_version = max((row.get("version") for row in history_rows), default=None)
    return TraceResponse(
        thread_id=thread_id,
        generations=generations,
        dag=dag,
        current_version=current_version,
    ).model_dump(by_alias=True)


class HitlDecisionRequest(BaseModel):
    """HITL decision or what-if input from frontend."""

    action: str = "rewrite"  # "approve" | "rewrite" | "reanalyze" | "replan" | "auto"
    comment: str = ""
    target_focus: list[str] | None = None
    fork_version: int | None = None  # If set, fork from this historical version instead of current


class SectionUpdate(BaseModel):
    """Single section edit for human correction (R6)."""

    id: str
    content: str


class SectionUpdateRequest(BaseModel):
    """Request body for human correction endpoint."""

    sections: list[SectionUpdate]


class SectionUpdateResponse(BaseModel):
    """Response after applying human corrections."""

    thread_id: str
    updated_count: int
    edit_count: int
    improvement_ratio: float | None = None
    version: int | None = None


@router.patch("/report/{thread_id}/sections", response_model=SectionUpdateResponse)
async def update_sections(thread_id: str, body: SectionUpdateRequest, fastapi_request: Request = None) -> SectionUpdateResponse:
    """Apply human corrections to report sections (R6 — feedback improvement quantification)."""
    _assert_thread_access(thread_id, fastapi_request)
    entry = _store.get(thread_id)
    if entry is None:
        entry = _restore_state_from_db(thread_id)
        if entry is not None:
            _store[thread_id] = entry
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

    state = entry.get("state", {})
    report_data = state.get("report_data")
    if not report_data:
        raise HTTPException(status_code=409, detail="No report data available")

    # Convert Pydantic model to dict if needed
    if hasattr(report_data, "model_dump"):
        report_dict = report_data.model_dump()
    else:
        report_dict = dict(report_data)

    # Apply section updates
    sections: list[dict] = report_dict.get("sections", [])
    section_by_id: dict[str, dict] = {s["id"]: s for s in sections}
    updated = 0
    for update in body.sections:
        if update.id in section_by_id:
            section_by_id[update.id]["content"] = update.content
            updated += 1

    # Track edit count for R6 improvement_ratio
    edit_count = entry.setdefault("_edit_count", 0) + 1
    entry["_edit_count"] = edit_count
    entry["state"]["report_data"] = report_dict
    _store[thread_id] = entry

    # Compute improvement ratio (simplified proxy: 1/edit_count)
    improvement_ratio = round(1.0 / edit_count, 4) if edit_count > 0 else None

    # Persist to DB
    try:
        from competition.db import upsert_analysis

        upsert_analysis(
            thread_id=thread_id,
            report_data=report_dict,
            metrics=report_dict.get("metrics"),
        )
    except Exception:
        logger.warning("Failed to persist human edit for thread %s", thread_id, exc_info=True)

    # Human edits are immutable report revisions, so the previous version can
    # still be opened and compared after the current report is changed.
    from uuid import uuid4

    generation_id = str(uuid4())
    entry["generation_id"] = generation_id
    state["generation_id"] = generation_id
    parent_version = _current_db_version(thread_id)
    new_version = _persist_report_version(
        thread_id,
        "human_edit",
        parent_version=parent_version,
        report_data=report_dict,
        comment="人工修订报告章节",
        generation_id=generation_id,
    )
    _queue_report_snapshot_knowledge(thread_id, new_version)

    return SectionUpdateResponse(
        thread_id=thread_id,
        updated_count=updated,
        edit_count=edit_count,
        improvement_ratio=improvement_ratio,
        version=new_version,
    )


def _restore_state_from_db(thread_id: str) -> dict | None:
    """Reconstruct in-memory entry from SQLite so reanalysis works after restart.

    Loads report_data + phases (with json_output from each node) and rebuilds
    a state dict containing the key fields needed by _reanalyze_sync.
    """
    import json as _json

    try:
        from competition.db import get_analysis, get_phases, init_db

        conn = init_db()
        db_record = get_analysis(thread_id, conn=conn)
        if db_record is None:
            conn.close()
            return None

        report_data = db_record.get("report_data") or {}
        if isinstance(report_data, str):
            report_data = _json.loads(report_data)

        products_raw = db_record.get("products") or "[]"
        target_products: list[str] = _json.loads(products_raw) if isinstance(products_raw, str) else list(products_raw or [])

        # Reconstruct state from phase json_output fields
        state: dict = {
            "thread_id": thread_id,
            "report_data": report_data,
            "target_products": target_products,
            "user_request": db_record.get("query", ""),
            "persona": db_record.get("persona") or "pm",
            "industry": db_record.get("industry") or "general",
            "orchestration_result": {},
            "collected_data": [],
            "analysis_result": {},
            "review_verdict": {},
            "analysis_brief": db_record.get("analysis_brief"),
            "product_resolution": None,
        }

        # Load per-phase structured outputs into the state
        phases = get_phases(thread_id, conn=conn)
        conn.close()

        for p in phases:
            details = p.get("details") or []
            if isinstance(details, list):
                for detail in details:
                    if isinstance(detail, dict) and detail.get("stage"):
                        state.setdefault("stage_results", []).append(detail)
            jo = p.get("json_output")
            if not jo:
                continue
            if isinstance(jo, str):
                jo = _json.loads(jo)
            phase_key = p.get("phase_key", "")
            version = p.get("version") or 0
            # Only restore version 0 (original) for base state
            if version != 0:
                continue
            if phase_key == "orchestrator":
                state["orchestration_result"] = jo
            elif phase_key == "collector":
                # collector json_output has summary + data_points_count, not full data
                state["collection_summary"] = jo.get("summary", {})
            elif phase_key == "analyst":
                state["analysis_result"] = jo
            elif phase_key == "reviewer":
                state["review_verdict"] = jo
            elif phase_key == "writer":
                # ReportData stored as json_output; keep as backup if report_data missing
                if not state.get("report_data"):
                    state["report_data"] = jo

        if state.get("stage_results"):
            from competition.stage_result import summarize_stage_results

            state["current_stage"] = state["stage_results"][-1].get("stage")
            state["usage_summary"] = summarize_stage_results(state["stage_results"])
            state["run_status"] = "completed" if db_record.get("status") in {"completed", "approved"} else db_record.get("status", "running")

        entry = {
            "state": state,
            "query": db_record.get("query", ""),
            "products": target_products,
            "status": db_record.get("status", "completed"),
            "created_at": db_record.get("created_at", ""),
            "token_usage": db_record.get("token_usage") if isinstance(db_record.get("token_usage"), list) else _json.loads(db_record.get("token_usage") or "[]"),
            "analysis_brief": db_record.get("analysis_brief"),
        }
        logger.info("Restored state for %s from DB (v=%d phases)", thread_id[:12], len(phases))
        return entry
    except Exception:
        logger.exception("Failed to restore state for %s from DB", thread_id)
        return None


@router.put("/report/{thread_id}", response_model=ReportResponse)
async def submit_decision(thread_id: str, decision: HitlDecisionRequest, fastapi_request: Request) -> ReportResponse:
    """Handle HITL decision or what-if rewrite request.

    For "rewrite" (what-if): runs Writer with the existing analysis + user's
    what-if assumption, generates updated report without re-running Collector/Analyst.
    """
    import asyncio

    _assert_thread_access(thread_id, fastapi_request)
    entry = _store.get(thread_id)
    if entry is None:
        # Try to restore state from DB (survives gateway restart)
        entry = _restore_state_from_db(thread_id)
        if entry is not None:
            _store[thread_id] = entry
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

    if entry.get("status") == "running":
        raise HTTPException(status_code=409, detail="分析正在进行中，请等待完成后再提交")

    if entry.get("status") == "approved":
        raise HTTPException(status_code=409, detail="报告已批准发布，无法再修改")

    state = entry.get("state", {})

    action = decision.action
    comment = decision.comment
    target_focus = decision.target_focus
    # Preserve a precise workbench comment as an explicit focus contract so a
    # targeted collection does not degrade into a generic rework run.
    if action == "replan" and not target_focus and comment.strip():
        target_focus = [comment.strip()]
    if action == "auto":
        from competition.nodes.rework_intent import parse_rework_intent

        intent = parse_rework_intent(state, comment)
        action = intent["action"]
        comment = intent["comment"]
        target_focus = intent["target_focus"]
        state["rework_intent"] = intent
        logger.info("Auto rework intent for %s: action=%s focus=%s", thread_id[:12], action, target_focus)

    state["hitl_decision"] = {
        "action": action,
        "comment": comment,
        "target_focus": target_focus,
        "timestamp": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
    }

    if decision.fork_version is not None and decision.fork_version > 0:
        # Fork from a historical version: mark fork parent for _reanalyze_sync
        # (_reanalyze_sync handles saving the old state as a version entry)
        target = _history_store.get(thread_id, decision.fork_version)
        if target:
            state["_fork_parent_version"] = decision.fork_version
            logger.info("Forked thread %s from v%d → new branch", thread_id[:12], decision.fork_version)

    _store[thread_id]["state"] = state

    if action in ("rewrite", "reanalyze", "replan"):
        _reset_stream_queue(thread_id)
        _store[thread_id]["status"] = "running"
        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, _reanalyze_sync, thread_id, action)

    if action == "approve":
        _store[thread_id]["status"] = "approved"
        # Mark latest version as approved in history store
        latest = _current_db_version(thread_id)
        if latest:
            _history_store.approve(thread_id, latest)
        # Persist to SQLite
        _save_to_db(thread_id, entry)

    report_data = state.get("report_data")
    metrics = report_data.get("metrics") if report_data else None
    error = state.get("error")

    return ReportResponse(
        thread_id=thread_id,
        status=_store[thread_id]["status"],
        report_data=report_data,
        metrics=metrics,
        error=error,
        stage_results=state.get("stage_results") or [],
    )


def _reanalyze_sync(thread_id: str, action: str) -> None:
    """Run reanalysis in background thread and emit SSE phase events.

    Emits progress + node_end events so the frontend can render per-phase
    bubbles for HITL re-executions (re-collect, re-analyze, rewrite).
    """
    import logging

    logger = logging.getLogger(__name__)

    class _ReanalysisCancelled(Exception):
        """Internal signal used to stop a re-execution without marking it done."""

    from competition.executor import (
        clear_cancel_checker,
        clear_progress_callback,
        clear_stream_callback,
        set_cancel_checker,
        set_progress_callback,
        set_stream_callback,
    )

    try:
        entry = _store.get(thread_id)
        if not entry:
            return
        state = entry["state"]

        # Extract fork parent before processing (set by submit_decision for historical fork)
        fork_parent = state.pop("_fork_parent_version", None)
        from uuid import uuid4

        generation_id = str(uuid4())
        entry["generation_id"] = generation_id
        state["generation_id"] = generation_id

        # Inject user feedback into user_request for reanalyze/replan
        comment = state.get("hitl_decision", {}).get("comment", "")
        if comment and action in ("reanalyze", "replan"):
            state["user_request"] = f"{state.get('user_request', '')}\n\n用户反馈意见: {comment}"
            logger.info("Reanalysis with feedback: %s", comment[:100])

        from competition.nodes.writer import writer_node

        # Track reanalysis round for unique phase keys (writer_r2, analyst_r2, ...)
        round_num = entry.setdefault("reanalysis_round", 0) + 1
        entry["reanalysis_round"] = round_num
        suffix = f"_r{round_num}"

        action_labels = {"rewrite": "重写报告", "reanalyze": "重新分析", "replan": "重新搜索"}
        label = f"{action_labels.get(action, action)}"

        # ── Node metadata for re-execution phases ──
        _RE_NODES: dict[str, tuple[str, str, str]] = {
            "collector": ("collector", "📊", "重新采集"),
            "analyst": ("analyst", "🔍", "重新分析"),
            "reviewer": ("reviewer", "✅", "重新审查"),
            "writer": ("writer", "📝", "重写报告"),
        }

        # Set up streaming callback so re-execution phase content is captured
        _re_content: dict[str, str] = {}  # agent_name → accumulated text

        def _re_stream(agent_name: str, chunk_text: str) -> None:
            nonlocal _chunk_seq
            _chunk_seq += 1
            _emit_event(
                thread_id,
                "messages-tuple",
                [
                    {
                        "type": "AIMessageChunk",
                        "name": agent_name or "analysis",
                        "content": chunk_text,
                        "id": f"comp-{thread_id[-8:]}-re-{_chunk_seq}",
                    }
                ],
            )
            if chunk_text and chunk_text != "\x00THINK\x00":
                _re_content[agent_name] = _re_content.get(agent_name, "") + chunk_text

        def _re_progress(payload: dict) -> None:
            allowed = {key: payload[key] for key in ("phase", "task_key", "section_id", "status", "completed", "total", "message") if key in payload}
            _emit_event(thread_id, "progress", allowed)

        _chunk_seq = 0
        set_stream_callback(_re_stream)
        set_cancel_checker(lambda: _cancel_flags.get(thread_id, False))
        set_progress_callback(_re_progress)

        def _stop_if_cancelled() -> None:
            if not _cancel_flags.get(thread_id, False):
                return
            _cancel_flags.pop(thread_id, None)
            if _store.get(thread_id, {}).get("status") != "interrupted":
                _finalize_cancelled(thread_id)
            raise _ReanalysisCancelled

        def _run_re_node(node_key: str, node_fn, st: dict) -> None:
            """Execute one re-execution node and emit SSE phase events."""
            nonlocal _re_content
            _stop_if_cancelled()
            _, icon, display_label = _RE_NODES[node_key]
            phase_key = f"{node_key}{suffix}"
            start_time = __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat()

            _emit_event(
                thread_id,
                "progress",
                {
                    "phase": phase_key,
                    "label": display_label,
                    "icon": icon,
                    "message": f"{display_label} 开始…",
                },
            )

            from competition.graph import _instrument_node

            try:
                instrumented_node = _instrument_node(node_key, node_fn)
                result = instrumented_node(st)
            except Exception:
                logger.exception("%s node failed", node_key)
                result = {"error": f"{node_key} failed during re-execution"}
            _stop_if_cancelled()
            stage_result = (result.get("stage_results") or [{}])[-1]
            prior_stage_results = st.get("stage_results") or []
            result["stage_results"] = list(prior_stage_results) + [stage_result]
            st.update(result)
            delta_tokens = int((stage_result.get("token_usage") or {}).get("total_tokens", 0) or 0)
            end_time = __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat()

            _emit_event(
                thread_id,
                "node_end",
                {
                    "node": phase_key,
                    "label": display_label,
                    "icon": icon,
                    "status": stage_result.get("status", "completed"),
                    "progress": f"{display_label} 完成",
                    "tokens": delta_tokens,
                    "duration_ms": stage_result.get("duration_ms", 0),
                    "llm_calls": stage_result.get("llm_calls", 0),
                    "error_code": stage_result.get("error_code"),
                },
            )

            # Extract structured JSON output from the node result
            _json_output: dict | None = None
            if node_key == "collector":
                _json_output = {"summary": _safe_dict(result.get("collection_summary")), "data_points_count": len(result.get("collected_data") or [])}
            elif node_key == "analyst":
                _json_output = _safe_dict(result.get("analysis_result"))
            elif node_key == "reviewer":
                _json_output = _safe_dict(result.get("review_verdict"))
            elif node_key == "writer":
                _json_output = _safe_dict(result.get("report_data"))

            # Persist re-execution phase with captured content
            from competition.db import save_phase

            save_phase(
                thread_id=thread_id,
                phase_key=phase_key,
                label=display_label,
                icon=icon,
                status=stage_result.get("status", "completed"),
                start_time=start_time,
                end_time=end_time,
                tokens=delta_tokens,
                content=dict(_re_content),
                details=[stage_result] if stage_result else [],
                json_output=_json_output,
                version=round_num,
                generation_id=generation_id,
            )
            _re_content.clear()

        _stop_if_cancelled()

        # Change status so frontend SSE reconnects
        _store[thread_id]["status"] = "running"
        _stop_if_cancelled()
        _store[thread_id]["state"] = state

        if action == "rewrite":
            _run_re_node("writer", writer_node, state)
        elif action == "reanalyze":
            from competition.nodes.analyst import analyst_node
            from competition.nodes.reviewer import reviewer_node

            # Reset review state so G7/G8 re-validates the new analysis data
            state["review_round"] = 0
            state.pop("review_verdict", None)
            state.pop("review_package", None)

            logger.info("Reanalysis starting for %s", thread_id[:12])
            _run_re_node("analyst", analyst_node, state)
            _run_re_node("reviewer", reviewer_node, state)
            _run_re_node("writer", writer_node, state)
            logger.info("Reanalysis completed for %s", thread_id[:12])
        elif action == "replan":
            from competition.nodes.analyst import analyst_node
            from competition.nodes.collector import collector_node
            from competition.nodes.reviewer import reviewer_node

            # Reset review state so G7/G8 re-validates the new collected data
            state["review_round"] = 0
            state.pop("review_verdict", None)
            state.pop("review_package", None)

            logger.info("Replan starting for %s", thread_id[:12])
            _run_re_node("collector", collector_node, state)
            _run_re_node("analyst", analyst_node, state)
            _run_re_node("reviewer", reviewer_node, state)
            _run_re_node("writer", writer_node, state)
            logger.info("Replan completed for %s", thread_id[:12])

        _store[thread_id]["state"] = state
        _add_token_entry(thread_id, label)
        _store[thread_id]["status"] = "completed"

        # Emit completion so frontend stops the re-execution SSE stream
        _emit_event(thread_id, "end", {"status": "completed"})

        # Save new report as a version after reanalysis completes
        new_report = state.get("report_data")
        if new_report:
            parent = fork_parent if fork_parent is not None else _current_db_version(thread_id)
            version = _persist_report_version(
                thread_id,
                action,
                parent_version=parent,
                report_data=new_report,
                comment=state.get("hitl_decision", {}).get("comment", ""),
                generation_id=generation_id,
            )
            _queue_report_snapshot_knowledge(thread_id, version)
            logger.info("Saved post-%s report v%d for %s", action, version or _current_db_version(thread_id), thread_id[:12])
    except _ReanalysisCancelled:
        logger.info("Reanalysis %s cancelled", thread_id)
    except Exception as e:
        logger.exception("Reanalysis %s failed: %s", thread_id, e)
        if thread_id in _store:
            _store[thread_id]["status"] = "failed"
            _store[thread_id]["state"]["error"] = str(e)
        _emit_event(thread_id, "error", {"error": str(e)[:200], "status": "failed"})
    finally:
        clear_stream_callback()
        clear_cancel_checker()
        clear_progress_callback()


def _save_to_db(thread_id: str, entry: dict) -> None:
    """Persist an approved report to the SQLite analysis_history table."""
    try:
        from competition.db import init_db, record_analysis

        conn = init_db()
        state = entry.get("state", {})
        report = state.get("report_data") or {}
        sections = report.get("sections", [])
        # Extract key findings from report sections
        findings: list[str] = []
        for s in sections:
            if s.get("id") in ("sec-executive-summary", "sec-swot"):
                for line in s.get("content", "").split("\n"):
                    stripped = line.strip("- ").strip()
                    if stripped and len(stripped) > 10:
                        findings.append(stripped[:200])
        record_analysis(
            thread_id=thread_id,
            query=entry.get("query", ""),
            products=entry.get("products", []),
            persona=report.get("persona", "pm"),
            deep_mode=False,
            key_findings=findings[:5],
            report_path="",
            metrics=report.get("metrics") or {},
            report_data=report,
            conn=conn,
        )
        conn.close()
        logger.info("Saved approved report %s to DB", thread_id[:12])
    except Exception as e:
        logger.exception("Failed to save report %s to DB: %s", thread_id, e)


def _render_report_markdown(entry: dict) -> str:
    """Render a competition report as a Markdown string for export."""
    report = entry.get("state", {}).get("report_data") or {}
    lines: list[str] = []
    lines.append(f"# {report.get('title', '竞品分析报告')}")
    lines.append(f"\n*生成时间: {report.get('generated_at', '')}*")
    lines.append(f"*视角: {report.get('persona', '')}*")
    lines.append(f"*产品: {', '.join(report.get('products', []))}*\n")
    lines.append("---\n")
    for section in report.get("sections", []):
        lines.append(f"## {section.get('title', '')}")
        content = section.get("content", "")
        if section.get("content_type") == "table":
            lines.append(content)
        else:
            lines.append(content)
        lines.append("")
    # Metrics footer
    metrics = report.get("metrics") or {}
    if metrics:
        lines.append("---\n")
        lines.append("## 报告指标")
        lines.append(f"- 覆盖率: {metrics.get('coverage', 0):.0%}")
        lines.append(f"- 交叉验证率: {metrics.get('cross_validation_rate', 0):.0%}")
        lines.append(f"- 溯源完成度: {metrics.get('trace_completeness', 0):.0%}")
    return "\n".join(lines)


# ── Survey Response `[§14, feature flag]` ──


class SurveyResponseRequest(BaseModel):
    """Single survey response submission. `[§14 问卷回传]`"""

    question_id: str
    answer: str | list[str]
    respondent_label: str = "anonymous"


@router.post("/report/{thread_id}/survey-response")
async def submit_survey_response(thread_id: str, response: SurveyResponseRequest) -> dict:
    """Submit a survey response for a running questionnaire. `[§14 问卷调研]`

    Responses are accumulated in state["survey_responses"] (Annotated[list, op_add]).
    When sufficient responses are collected, Collector can be re-invoked to
    structure them as CollectedDataPoint[] for Analyst consumption.

    Currently gated: enable_questionnaire=False by default. This endpoint is
    reserved for the §14 questionnaire feedback loop.
    """
    entry = _store.get(thread_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

    state = entry.get("state", {})
    if not state.get("enable_questionnaire"):
        raise HTTPException(
            status_code=409,
            detail="问卷功能未开启（enable_questionnaire=False）。请先启用。",
        )

    questionnaire = state.get("questionnaire")
    if not questionnaire:
        raise HTTPException(status_code=409, detail="该分析尚未生成问卷。请等待 Collector 完成后重试。")

    # Validate question_id exists in questionnaire
    valid_ids = {q.get("id") for q in questionnaire.get("questions", [])}
    if response.question_id not in valid_ids:
        raise HTTPException(
            status_code=400,
            detail=f"无效的 question_id: {response.question_id}。有效 ID: {valid_ids}",
        )

    entry_data = {
        "question_id": response.question_id,
        "answer": response.answer,
        "respondent_label": response.respondent_label,
        "submitted_at": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
    }

    # Append to survey_responses (op_add accumulator in state)
    existing = state.get("survey_responses") or []
    existing.append(entry_data)
    state["survey_responses"] = existing
    _store[thread_id]["state"] = state

    logger.info("Survey response submitted: thread=%s q=%s label=%s", thread_id[:12], response.question_id, response.respondent_label)

    return {"status": "received", "total_responses": len(existing)}


@router.get("/report/{thread_id}/export")
async def export_report(thread_id: str, format: str = "md"):
    """Export an approved report as Markdown (md) or JSON (json)."""
    from fastapi.responses import PlainTextResponse

    entry = _store.get(thread_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")

    if entry.get("status") != "approved":
        raise HTTPException(status_code=409, detail="报告尚未批准发布，无法导出")

    if format == "json":
        import json

        report = entry.get("state", {}).get("report_data") or {}
        return PlainTextResponse(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename=report-{thread_id[:12]}.json"},
        )

    md = _render_report_markdown(entry)
    return PlainTextResponse(
        md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=report-{thread_id[:12]}.md"},
    )


@router.get("/report/{thread_id}/export-feishu")
async def export_to_feishu(thread_id: str, fastapi_request: Request):
    """Export a completed report to Feishu Docx. Returns the doc URL."""
    from competition.db import get_user_settings
    from competition.executor import clear_user_context, set_user_context
    from competition.feishu_doc import export_report_to_doc, is_manual_export_enabled

    user_id = _get_user_id(fastapi_request)
    user_settings = get_user_settings(user_id) if user_id != "default" else None
    set_user_context(user_id, user_settings)
    try:
        if not is_manual_export_enabled():
            raise HTTPException(status_code=400, detail="飞书手动导出未开启，请在设置中启用 doc_manual_export")

        entry = _store.get(thread_id)
        if entry is None:
            # Fallback: load from SQLite
            from competition.db import get_analysis, init_db

            conn = init_db()
            db_record = get_analysis(thread_id, conn=conn)
            conn.close()
            if db_record is None:
                raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")
            report = db_record.get("report_data") or {}
            title = db_record.get("title", "")
        else:
            report = entry.get("state", {}).get("report_data") or {}
            title = report.get("title", "") if isinstance(report, dict) else str(getattr(report, "title", ""))

        products = report.get("products", []) if isinstance(report, dict) else getattr(report, "products", [])

        md = _render_report_markdown({"state": {"report_data": report}, "title": title, "products": products})
        doc_url = export_report_to_doc(str(title), md)
        if doc_url:
            return {"status": "ok", "doc_url": doc_url}
        raise HTTPException(status_code=500, detail="飞书文档创建失败，请检查 app_id/app_secret/tenant/open_id 和应用权限")
    finally:
        clear_user_context()


@router.get("/stream/{thread_id}")
async def stream(
    thread_id: str,
    fastapi_request: Request,
    last_event_id_query: str | None = Query(default=None, alias="last_event_id"),
):
    """SSE stream of graph execution events.

    Supports Last-Event-ID header for reconnection.
    Events are formatted with event:, data:, and id: fields matching
    the standard SSE wire format.
    """
    _assert_thread_access(thread_id, fastapi_request)
    entry = _store.get(thread_id)
    if entry is None:
        # Try to restore from DB (survives gateway restart)
        entry = _restore_state_from_db(thread_id)
        if entry is not None:
            _store[thread_id] = entry
    if entry is None:
        raise HTTPException(status_code=404, detail=f"Thread not found: {thread_id}")
    if entry.get("status") == "awaiting_confirmation":
        raise HTTPException(status_code=409, detail="Analysis is awaiting Brief confirmation")

    # Native EventSource reconnects can carry Last-Event-ID in the header, but
    # the frontend also performs bounded manual reconnects so it can expose a
    # degraded state. Those new EventSource instances cannot set headers, so
    # accept the equivalent query parameter as a backwards-compatible fallback.
    last_event_id = fastapi_request.headers.get("Last-Event-ID") or last_event_id_query

    return StreamingResponse(
        _stream_events_sync(thread_id, last_event_id=last_event_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/history")
async def list_history(limit: int = Query(default=10, le=50), fastapi_request: Request = None):
    """List recent analysis history, filtered by current user if authenticated."""
    user_id = _get_user_id(fastapi_request) if fastapi_request else "default"
    history = []
    for tid, entry in list(_store.items()):
        # Filter by user if authenticated
        if user_id != "default":
            owner = _thread_owners.get(tid, "default")
            if owner != user_id:
                continue
        history.append(
            {
                "thread_id": tid,
                "query": entry.get("query", ""),
                "products": entry.get("products", []),
                "status": entry.get("status", "unknown"),
                "created_at": entry.get("created_at", ""),
                "versions": len(_history_store.list_by_thread(tid)),
            }
        )
    # Return most recent first, limited
    history.sort(key=lambda h: h.get("created_at", ""), reverse=True)
    history = history[:limit]
    try:
        from competition.db import init_db
        from competition.db import list_history as db_list_history

        conn = init_db()
        persisted = db_list_history(conn, limit=limit, user_id=user_id)
        conn.close()
        by_id = {item["thread_id"]: item for item in persisted}
        for item in history:
            by_id[item["thread_id"]] = {**by_id.get(item["thread_id"], {}), **item}
        history = sorted(by_id.values(), key=lambda item: item.get("created_at", ""), reverse=True)[:limit]
    except Exception:
        logger.exception("Failed to merge persisted competition history")
    return {"history": history, "total": len(history), "user_id": user_id}


@router.get("/templates")
async def list_analysis_templates(fastapi_request: Request):
    """List reusable Analysis Brief templates for the current user."""
    from competition.db import list_analysis_templates as _list_templates

    user_id = _get_user_id(fastapi_request)
    return {"templates": _list_templates(user_id)}


@router.post("/templates")
async def save_analysis_template(body: AnalysisTemplateRequest, fastapi_request: Request):
    """Create or update a reusable Analysis Brief template."""
    from competition.db import save_analysis_template as _save_template

    user_id = _get_user_id(fastapi_request)
    return {"template": _save_template(user_id, body.name.strip(), body.brief)}


@router.delete("/templates/{template_id}")
async def delete_analysis_template(template_id: int, fastapi_request: Request):
    """Delete a user-owned Analysis Brief template."""
    from competition.db import delete_analysis_template as _delete_template

    user_id = _get_user_id(fastapi_request)
    if not _delete_template(user_id, template_id):
        raise HTTPException(status_code=404, detail="Template not found")
    return {"ok": True, "template_id": template_id}


@router.get("/me")
async def current_user(fastapi_request: Request):
    """Return current user info for the frontend auth state."""
    user_id = _get_user_id(fastapi_request)
    thread_count = len(_get_user_threads(user_id))

    email = None
    if user_id != "default":
        try:
            import os as _os
            import sqlite3 as _sqlite

            auth_db = _os.path.join(_os.path.dirname(__file__), "..", "..", ".ci-agent", "auth.db")
            if _os.path.exists(auth_db):
                ac = _sqlite.connect(auth_db)
                row = ac.execute("SELECT email FROM users WHERE id = ?", (user_id,)).fetchone()
                ac.close()
                if row:
                    email = row[0]
        except Exception:
            logger.debug("Failed to look up email for user %s", user_id, exc_info=True)

    config_mode = "db"
    try:
        from competition.config_mode import is_file_mode

        config_mode = "file" if is_file_mode() else "db"
    except Exception:
        logger.debug("Failed to detect config_mode, defaulting to 'db'", exc_info=True)

    return {
        "user_id": user_id,
        "authenticated": user_id != "default",
        "thread_count": thread_count,
        "email": email or "",
        "config_mode": config_mode,
    }


# ── Observation schedules, change alerts, and notification observability ──


@router.get("/intelligence/changes")
async def list_intelligence_changes(
    fastapi_request: Request,
    product: str | None = None,
    dimension: str | None = None,
    material_only: bool = False,
    limit: int = Query(default=100, le=500),
):
    from competition.intelligence_repo import IntelligenceRepository

    repository = IntelligenceRepository()
    try:
        return {"changes": repository.list_changes(product=product, dimension=dimension, material_only=material_only, limit=limit)}
    finally:
        repository.close()


@router.get("/intelligence/changes/{change_id}")
async def get_intelligence_change(change_id: str, fastapi_request: Request):
    """Return one change with its fact snapshot, sources, and version history."""
    from competition.intelligence_repo import IntelligenceRepository

    repository = IntelligenceRepository()
    try:
        detail = repository.get_change_detail(change_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Intelligence change not found")
        return detail
    finally:
        repository.close()


@router.get("/intelligence/items")
async def list_intelligence_items(
    fastapi_request: Request,
    product: str | None = None,
    dimension: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    """Expose durable facts for explicit user-selected knowledge ingestion."""
    del fastapi_request
    from competition.intelligence_repo import IntelligenceRepository

    def load() -> list[dict]:
        with IntelligenceRepository() as repository:
            return repository.list_items(product=product, dimension=dimension, limit=limit)

    return {"items": await asyncio.to_thread(load)}


@router.get("/intelligence/sources")
async def list_intelligence_sources(
    fastapi_request: Request,
    product: str | None = None,
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict:
    """Expose source health and fallback diagnostics without raw credentials."""
    del fastapi_request
    from competition.intelligence_repo import IntelligenceRepository

    def load() -> list[dict]:
        with IntelligenceRepository() as repository:
            return repository.list_sources(product=product, status=status, limit=limit)

    return {"sources": await asyncio.to_thread(load)}


def _build_observation_brief(schedule: dict, *, complexity: str) -> dict:
    """Build the canonical analysis scope shared by observation runs."""
    from datetime import UTC, datetime

    from competition.brief import normalize_brief
    from competition.schema import BriefTimeRange

    products = schedule.get("products") or []
    dimension_ids = schedule.get("dimensions") or ["features", "pricing", "users", "market"]
    query = f"定期观察竞品：{', '.join(products)}"
    brief = normalize_brief(
        query,
        target_products=products,
        persona="pm",
        extracted={
            "dimensions": dimension_ids,
            "market_scope": schedule.get("market_scope") or "Global / unspecified",
            "complexity": complexity,
            "output_focus": ["实质变化", "关键差异", "可执行建议"],
        },
    )
    brief.time_range = BriefTimeRange(mode="latest", label="最新可用证据")
    brief.confirmation_source = "bypass"
    brief.confirmed_at = datetime.now(UTC).isoformat()
    return brief.model_dump()


def _run_scheduled_collection(schedule: dict) -> dict:
    """Run the existing Collector for a watch schedule and return change stats."""
    from competition.nodes.collector import collector_node

    brief = _build_observation_brief(schedule, complexity="quick")
    state = {
        "user_request": f"定期观察竞品：{', '.join(schedule.get('products') or [])}",
        "target_products": schedule.get("products") or [],
        "analysis_brief": brief,
        "collected_data": [],
        "industry": "general",
        "complexity": "quick",
    }
    result = collector_node(state)
    persistence = (result.get("collection_summary") or {}).get("intelligence_persistence") or {}
    material = int(persistence.get("material_changes", 0) or 0)
    knowledge_ingestion = (
        _queue_observation_knowledge(schedule, persistence)
        if material
        else {
            "requested": 0,
            "queued": 0,
            "approved": 0,
            "quarantined": 0,
            "jobs": [],
        }
    )
    return {
        **persistence,
        "knowledge_ingestion": knowledge_ingestion,
        "status": "completed" if material else "skipped",
        "skip_reason": None if material else "no_material_change",
        "collection_summary": result.get("collection_summary") or {},
    }


def _queue_observation_knowledge(schedule: dict, persistence: dict) -> dict:
    """Queue only materially changed observation facts for governed ingestion."""
    material_keys = list(dict.fromkeys(str(event.get("item_key") or "") for event in persistence.get("change_events") or [] if event.get("material") and event.get("item_key")))
    if not material_keys:
        return {"requested": 0, "queued": 0, "approved": 0, "quarantined": 0, "jobs": []}
    items = _load_intelligence_items(material_keys)
    from competition.knowledge_service import get_knowledge_service

    service = get_knowledge_service()
    jobs: list[dict] = []
    approved = 0
    quarantined = 0
    for item in items:
        try:
            result = service.queue_governed_intelligence_history(
                user_id=str(schedule.get("user_id") or "default"),
                item=item,
                title=f"竞品观察：{schedule.get('name') or '未命名观察'}",
            )
            job = result.get("job") or result
            governance = (job.get("metadata") or {}).get("governance") or {}
            approved += int(governance.get("approval_status") == "approved")
            quarantined += int(governance.get("approval_status") != "approved")
            jobs.append(_queue_knowledge_job(result).get("job") or result)
        except Exception as exc:
            logger.exception("Automatic observation knowledge ingestion failed for %s", item.get("item_key"))
            jobs.append({"status": "failed", "error": str(exc)[:500], "item_key": item.get("item_key")})
    return {
        "requested": len(material_keys),
        "queued": sum(1 for job in jobs if job.get("status") in {"queued", "running", "completed"}),
        "approved": approved,
        "quarantined": quarantined,
        "jobs": [
            {
                **{key: job.get(key) for key in ("job_id", "status", "error", "item_key") if job.get(key) is not None},
                **({"task_id": (job.get("background_task") or {}).get("task_id")} if (job.get("background_task") or {}).get("task_id") else {}),
            }
            for job in jobs
        ],
    }


def _run_scheduled_deep_analysis(schedule: dict, collection_result: dict) -> dict:
    """Start the normal graph only after the observation found material changes."""
    import uuid
    from datetime import UTC, datetime

    from competition.db import upsert_analysis

    # Keep the observation -> knowledge -> analysis ordering deterministic.
    # The durable task remains the outer retry boundary; processing these small
    # governed imports here makes the subsequent Collector see the new graph
    # relations instead of racing the ingestion worker.
    for queued in (collection_result.get("knowledge_ingestion") or {}).get("jobs") or []:
        job_id = str(queued.get("job_id") or "")
        if not job_id:
            continue
        try:
            from competition.knowledge_service import get_knowledge_service

            job = get_knowledge_service().get_job(job_id, str(schedule.get("user_id") or "default"))
            if job and job.get("status") == "queued":
                _process_knowledge_job(job_id, str(job.get("operation") or "import_history"))
        except Exception:
            logger.warning("Observation knowledge sync degraded for job %s", job_id, exc_info=True)

    thread_id = f"comp-watch-{uuid.uuid4().hex[:12]}"
    products = schedule.get("products") or []
    brief = _build_observation_brief(schedule, complexity="standard")
    user_id = schedule.get("user_id") or "default"
    _associate_thread(thread_id, user_id)
    _store[thread_id] = {
        "status": "running",
        "state": {
            "messages": [],
            "thread_id": thread_id,
            "user_request": f"定期观察竞品：{', '.join(products)}",
            "target_products": products,
            "analysis_brief": brief,
            "collected_data": [],
            "industry": "general",
            "complexity": "standard",
        },
        "created_at": datetime.now(UTC).isoformat(),
        "query": f"定期观察竞品：{', '.join(products)}",
        "products": products,
        "title": f"定期观察：{'、'.join(products)}",
    }
    upsert_analysis(thread_id=thread_id, status="running", user_id=user_id, query=_store[thread_id]["query"], products=products, industry="general", persona="pm", title=_store[thread_id]["title"], analysis_brief=brief)
    _resolve_and_run_graph(thread_id, _store[thread_id]["query"], products, user_id, brief)
    return {"thread_id": thread_id, "status": _store.get(thread_id, {}).get("status", "completed")}


def start_observation_runtime(poll_seconds: int = 30) -> None:
    """Start the single-process schedule poller used by the FastAPI runtime."""
    global _observation_runtime_last_error, _observation_runtime_last_tick, _observation_runtime_thread
    if _observation_runtime_thread and _observation_runtime_thread.is_alive():
        return
    _observation_runtime_stop.clear()
    _observation_runtime_last_tick = None
    _observation_runtime_last_error = None

    def loop() -> None:
        global _observation_runtime_last_error, _observation_runtime_last_tick
        while not _observation_runtime_stop.is_set():
            repository = None
            try:
                from datetime import UTC, datetime

                from competition.observation_scheduler import ObservationScheduler, ScheduleRepository

                repository = ScheduleRepository()
                scheduler = ObservationScheduler(
                    repository=repository,
                    runner=_run_scheduled_collection,
                    deep_runner=_run_scheduled_deep_analysis,
                    task_submitter=_enqueue_observation_task,
                )
                scheduler.tick()
                # Publish the scheduler heartbeat before connector I/O so health
                # checks do not race with a slow or unavailable source.
                _observation_runtime_last_tick = datetime.now(UTC).isoformat()
                _sync_due_knowledge_sources(limit=10)
                _observation_runtime_last_error = None
            except Exception as exc:
                _observation_runtime_last_error = str(exc)[:500]
                logger.exception("Observation runtime tick failed")
            finally:
                if repository is not None:
                    repository.close()
            _observation_runtime_stop.wait(max(5, int(poll_seconds)))

    _observation_runtime_thread = threading.Thread(target=loop, name="ci-observation-runtime", daemon=True)
    _observation_runtime_thread.start()


def stop_observation_runtime() -> None:
    global _observation_runtime_thread
    _observation_runtime_stop.set()
    if _observation_runtime_thread and _observation_runtime_thread is not threading.current_thread():
        _observation_runtime_thread.join(timeout=5)
    if not _observation_runtime_thread or not _observation_runtime_thread.is_alive():
        _observation_runtime_thread = None


@router.get("/observation/runtime")
async def observation_runtime_status():
    return {
        "running": bool(_observation_runtime_thread and _observation_runtime_thread.is_alive()),
        "last_tick_at": _observation_runtime_last_tick,
        "last_error": _observation_runtime_last_error,
        "task_worker_running": bool(_task_worker and _task_worker._thread and _task_worker._thread.is_alive()),
    }


@router.get("/tasks")
async def list_background_tasks(
    fastapi_request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    status: str | None = None,
) -> dict:
    """List durable background work for the current user."""
    from competition.task_queue import TaskRepository

    repository = TaskRepository()
    try:
        statuses = [status] if status else None
        return {"tasks": repository.list(_get_user_id(fastapi_request), limit=limit, statuses=statuses)}
    finally:
        repository.close()


@router.get("/tasks/{task_id}")
async def get_background_task(task_id: str, fastapi_request: Request) -> dict:
    from competition.task_queue import TaskRepository

    repository = TaskRepository()
    try:
        task = repository.get(task_id, _get_user_id(fastapi_request))
        if task is None:
            raise HTTPException(status_code=404, detail="Background task not found")
        return {"task": task}
    finally:
        repository.close()


@router.post("/tasks/{task_id}/cancel")
async def cancel_background_task(task_id: str, fastapi_request: Request) -> dict:
    from competition.task_queue import TaskRepository

    repository = TaskRepository()
    try:
        task = repository.cancel(task_id, _get_user_id(fastapi_request))
        if task is None:
            raise HTTPException(status_code=404, detail="Background task not found")
        return {"ok": True, "task": task}
    finally:
        repository.close()


@router.post("/tasks/{task_id}/retry", status_code=202)
async def retry_background_task(task_id: str, fastapi_request: Request) -> dict:
    from competition.task_queue import TaskRepository

    repository = TaskRepository()
    try:
        task = repository.retry(task_id, _get_user_id(fastapi_request))
        if task is None:
            raise HTTPException(status_code=404, detail="Background task not found")
        return {"ok": True, "task": task}
    finally:
        repository.close()


@router.post("/observation/schedules")
async def create_observation_schedule(body: ObservationScheduleRequest, fastapi_request: Request):
    from competition.observation_scheduler import ObservationScheduler, ScheduleRepository, ScheduleSpec

    user_id = _get_user_id(fastapi_request)
    repository = ScheduleRepository()
    try:
        spec = ScheduleSpec(**body.model_dump(), user_id=user_id)
        return {"ok": True, "schedule": ObservationScheduler(repository=repository).add_schedule(spec)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.get("/observation/schedules")
async def list_observation_schedules(fastapi_request: Request):
    from competition.observation_scheduler import ScheduleRepository

    repository = ScheduleRepository()
    try:
        return {"schedules": repository.list(user_id=_get_user_id(fastapi_request))}
    finally:
        repository.close()


@router.get("/observation/runs")
async def list_observation_runs(
    fastapi_request: Request,
    schedule_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
):
    from competition.observation_scheduler import ScheduleRepository

    repository = ScheduleRepository()
    try:
        return {"runs": repository.list_runs(user_id=_get_user_id(fastapi_request), schedule_id=schedule_id, limit=limit)}
    finally:
        repository.close()


@router.get("/observation/reports")
async def list_observation_reports(
    fastapi_request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """Return a compact, paginated index of observation runs with reports."""
    from competition.observation_scheduler import ScheduleRepository

    repository = ScheduleRepository()
    try:
        user_id = _get_user_id(fastapi_request)
        return {
            "reports": repository.list_report_runs(
                user_id=user_id,
                limit=limit,
                offset=offset,
            ),
            "total": repository.count_report_runs(user_id=user_id),
            "limit": limit,
            "offset": offset,
        }
    finally:
        repository.close()


@router.get("/observation/reports/{run_id}")
async def get_observation_report(run_id: str, fastapi_request: Request) -> dict:
    """Return the complete report pointer and collection summary for one run."""
    from competition.observation_scheduler import ScheduleRepository

    repository = ScheduleRepository()
    try:
        report = repository.get_report_run(run_id, user_id=_get_user_id(fastapi_request))
    finally:
        repository.close()
    if report is None:
        raise HTTPException(status_code=404, detail="Observation report not found")
    return {"report": report}


@router.put("/observation/schedules/{schedule_id}")
async def update_observation_schedule(schedule_id: str, body: ObservationScheduleRequest, fastapi_request: Request):
    from competition.observation_scheduler import ObservationScheduler, ScheduleRepository, ScheduleSpec

    repository = ScheduleRepository()
    try:
        existing = repository.get(schedule_id)
        user_id = _get_user_id(fastapi_request)
        if not existing or existing.get("user_id") != user_id:
            raise HTTPException(status_code=404, detail="Observation schedule not found")
        spec = ScheduleSpec(**body.model_dump(), schedule_id=schedule_id, user_id=user_id)
        return {"ok": True, "schedule": ObservationScheduler(repository=repository).add_schedule(spec)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.delete("/observation/schedules/{schedule_id}")
async def delete_observation_schedule(schedule_id: str, fastapi_request: Request):
    from competition.observation_scheduler import ObservationScheduler, ScheduleRepository

    repository = ScheduleRepository()
    try:
        existing = repository.get(schedule_id)
        if not existing or existing.get("user_id") != _get_user_id(fastapi_request):
            raise HTTPException(status_code=404, detail="Observation schedule not found")
        ObservationScheduler(repository=repository).remove_schedule(schedule_id)
        return {"ok": True}
    finally:
        repository.close()


def _run_observation_now_sync(schedule_id: str, user_id: str) -> dict | None:
    """Run one observation with its SQLite connection owned by this worker thread."""
    from competition.observation_scheduler import ObservationScheduler, ScheduleRepository

    repository = ScheduleRepository()
    try:
        schedule = repository.get(schedule_id)
        if not schedule or schedule.get("user_id") != user_id:
            return None
        scheduler = ObservationScheduler(
            repository=repository,
            runner=_run_scheduled_collection,
            deep_runner=_run_scheduled_deep_analysis,
        )
        return scheduler.run_now(schedule_id)
    finally:
        repository.close()


@router.post("/observation/schedules/{schedule_id}/run-now")
async def run_observation_now(schedule_id: str, fastapi_request: Request):
    user_id = _get_user_id(fastapi_request)
    from competition.observation_scheduler import ScheduleRepository

    repository = ScheduleRepository()
    try:
        schedule = repository.get(schedule_id)
        if not schedule or schedule.get("user_id") != user_id:
            raise HTTPException(status_code=404, detail="Observation schedule not found")
    finally:
        repository.close()
    task = await asyncio.to_thread(_enqueue_observation_task, schedule, True)
    return {"ok": True, "task": task, "run": {"status": "queued", "task_id": task["task_id"], "schedule_id": schedule_id}}


def _run_observation_tick_sync(user_id: str) -> list[dict]:
    """Run due observations with a SQLite connection owned by this worker thread."""
    from competition.observation_scheduler import ObservationScheduler, ScheduleRepository

    repository = ScheduleRepository()
    try:
        scheduler = ObservationScheduler(
            repository=repository,
            runner=_run_scheduled_collection,
            deep_runner=_run_scheduled_deep_analysis,
            task_submitter=_enqueue_observation_task,
        )
        return scheduler.tick(user_id=user_id)
    finally:
        repository.close()


@router.post("/observation/tick")
async def tick_observation_schedules(fastapi_request: Request):
    """Run due schedules once; intended for a process supervisor or cron."""
    runs = await asyncio.to_thread(
        _run_observation_tick_sync,
        _get_user_id(fastapi_request),
    )
    return {"ok": True, "runs": runs}


@router.post("/alerts/rules")
async def create_alert_rule(body: AlertRuleRequest, fastapi_request: Request):
    from competition.alerts import AlertRepository, AlertRule

    repository = AlertRepository()
    try:
        rule = AlertRule(**body.model_dump(), user_id=_get_user_id(fastapi_request))
        return {"ok": True, "rule": repository.save_rule(rule)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.get("/alerts/rules")
async def list_alert_rules(fastapi_request: Request):
    from competition.alerts import AlertRepository

    repository = AlertRepository()
    try:
        return {"rules": repository.list_rules(user_id=_get_user_id(fastapi_request))}
    finally:
        repository.close()


@router.put("/alerts/rules/{rule_id}")
async def update_alert_rule(rule_id: str, body: AlertRuleRequest, fastapi_request: Request):
    from competition.alerts import AlertRepository, AlertRule

    repository = AlertRepository()
    try:
        existing = repository.get_rule(rule_id)
        user_id = _get_user_id(fastapi_request)
        if not existing or existing.get("user_id") != user_id:
            raise HTTPException(status_code=404, detail="Alert rule not found")
        return {"ok": True, "rule": repository.save_rule(AlertRule(**body.model_dump(), rule_id=rule_id, user_id=user_id))}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.delete("/alerts/rules/{rule_id}")
async def delete_alert_rule(rule_id: str, fastapi_request: Request):
    from competition.alerts import AlertRepository

    repository = AlertRepository()
    try:
        existing = repository.get_rule(rule_id)
        if not existing or existing.get("user_id") != _get_user_id(fastapi_request):
            raise HTTPException(status_code=404, detail="Alert rule not found")
        repository.delete_rule(rule_id)
        return {"ok": True}
    finally:
        repository.close()


@router.get("/alerts/events")
async def list_alert_events(fastapi_request: Request, status: str | None = None, limit: int = Query(default=50, le=500)):
    from competition.alerts import AlertRepository
    from competition.subscriptions import SubscriptionRepository

    repository = AlertRepository()
    feedback_repository = SubscriptionRepository()
    try:
        user_id = _get_user_id(fastapi_request)
        events = repository.list_events(user_id=user_id, status=status, limit=limit)
        feedback = {item["event_id"]: item for item in feedback_repository.list_feedback(user_id, limit=max(limit, 100))}
        for event in events:
            event["feedback"] = feedback.get(event["event_id"])
        return {"events": events}
    finally:
        repository.close()
        feedback_repository.close()


@router.post("/subscriptions")
async def create_intelligence_subscription(body: IntelligenceSubscriptionRequest, fastapi_request: Request):
    from competition.subscriptions import IntelligenceSubscription, SubscriptionRepository

    user_id = _get_user_id(fastapi_request)
    repository = SubscriptionRepository()
    try:
        subscription = IntelligenceSubscription(**body.model_dump(), user_id=user_id)
        return {"ok": True, "subscription": repository.save(subscription)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.get("/subscriptions")
async def list_intelligence_subscriptions(fastapi_request: Request, enabled_only: bool = False):
    from competition.subscriptions import SubscriptionRepository

    repository = SubscriptionRepository()
    try:
        return {"subscriptions": repository.list(_get_user_id(fastapi_request), enabled_only=enabled_only)}
    finally:
        repository.close()


@router.put("/subscriptions/{subscription_id}")
async def update_intelligence_subscription(subscription_id: str, body: IntelligenceSubscriptionRequest, fastapi_request: Request):
    from competition.subscriptions import IntelligenceSubscription, SubscriptionRepository

    user_id = _get_user_id(fastapi_request)
    repository = SubscriptionRepository()
    try:
        if repository.get(subscription_id, user_id) is None:
            raise HTTPException(status_code=404, detail="Subscription not found")
        subscription = IntelligenceSubscription(**body.model_dump(), subscription_id=subscription_id, user_id=user_id)
        return {"ok": True, "subscription": repository.save(subscription)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        repository.close()


@router.delete("/subscriptions/{subscription_id}")
async def delete_intelligence_subscription(subscription_id: str, fastapi_request: Request):
    from competition.subscriptions import SubscriptionRepository

    repository = SubscriptionRepository()
    try:
        if not repository.delete(subscription_id, _get_user_id(fastapi_request)):
            raise HTTPException(status_code=404, detail="Subscription not found")
        return {"ok": True}
    finally:
        repository.close()


@router.post("/alerts/events/{event_id}/feedback")
async def save_alert_feedback(event_id: str, body: AlertFeedbackRequest, fastapi_request: Request):
    from competition.alerts import AlertRepository
    from competition.subscriptions import SubscriptionRepository

    user_id = _get_user_id(fastapi_request)
    alerts = AlertRepository()
    feedback = SubscriptionRepository()
    try:
        event = alerts.get_event(event_id, user_id=user_id)
        if event is None:
            raise HTTPException(status_code=404, detail="Alert event not found")
        try:
            record = feedback.save_feedback(
                event_id=event_id,
                user_id=user_id,
                action=body.action,
                correction=body.correction,
                note=body.note,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "feedback": record}
    finally:
        alerts.close()
        feedback.close()


@router.get("/alerts/feedback")
async def list_alert_feedback(fastapi_request: Request, limit: int = Query(default=100, ge=1, le=500)):
    from competition.subscriptions import SubscriptionRepository

    repository = SubscriptionRepository()
    try:
        return {"feedback": repository.list_feedback(_get_user_id(fastapi_request), limit=limit)}
    finally:
        repository.close()


@router.get("/alerts/feedback/summary")
async def get_alert_feedback_summary(fastapi_request: Request):
    from competition.subscriptions import SubscriptionRepository

    repository = SubscriptionRepository()
    try:
        return {"summary": repository.feedback_summary(_get_user_id(fastapi_request))}
    finally:
        repository.close()


@router.post("/alerts/dispatch")
async def dispatch_pending_alerts(fastapi_request: Request, limit: int = Query(default=50, le=200)):
    from competition.alerts import AlertRepository, deliver_alert_events

    repository = AlertRepository()
    try:
        user_id = _get_user_id(fastapi_request)
        events = repository.list_events(user_id=user_id, status="pending", limit=limit)
        return {"ok": True, "deliveries": deliver_alert_events(repository, events)}
    finally:
        repository.close()


# ── User Settings (§User System) ──


@router.get("/settings")
async def get_settings(fastapi_request: Request):
    """Get current user's settings."""
    from competition.db import get_user_settings

    user_id = _get_user_id(fastapi_request)
    settings = get_user_settings(user_id)
    return {"user_id": user_id, "settings": settings}


@router.put("/settings")
async def save_settings(body: SettingsUpdateRequest | dict, fastapi_request: Request):
    """Save current user's settings."""
    from competition.db import save_user_settings_if_current

    user_id = _get_user_id(fastapi_request)
    if user_id == "default":
        raise HTTPException(status_code=401, detail="Login required to save settings")
    payload = body if isinstance(body, dict) else body.model_dump()
    settings = payload.get("settings", payload)
    expected = str(payload.get("expected_updated_at", ""))
    result = save_user_settings_if_current(user_id, settings, expected)
    if result["result"] == "conflict":
        raise HTTPException(status_code=409, detail={"code": "settings_conflict", "message": "设置已在其他窗口更新。", "settings": result["settings"]})
    return {"ok": True, "user_id": user_id, "settings": result["settings"]}


@router.post("/settings/test-connection")
async def test_settings_connection(body: SettingsConnectionRequest, fastapi_request: Request):
    """Run one explicit bounded check against a provider already saved by this user."""
    from competition.db import get_user_settings
    from competition.settings_connection import ConnectionCheckError, run_connection_check

    user_id = _get_user_id(fastapi_request)
    if user_id == "default":
        raise HTTPException(status_code=401, detail="Login required to test settings")
    try:
        return await asyncio.to_thread(run_connection_check, body.kind, body.name, get_user_settings(user_id))
    except ConnectionCheckError as exc:
        status = 504 if exc.code == "timeout" else 422 if exc.code == "missing_config" else 400
        raise HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message}) from None


@router.post("/settings/migrate")
async def migrate_data(fastapi_request: Request):
    """Assign all 'default' user data to the current user."""
    from competition.db import migrate_default_data

    user_id = _get_user_id(fastapi_request)
    if user_id == "default":
        raise HTTPException(status_code=401, detail="Login required to migrate data")
    count = migrate_default_data(user_id)
    return {"ok": True, "migrated_rows": count, "user_id": user_id}


@router.get("/db-history")
async def list_db_history(limit: int = Query(default=20, le=100), fastapi_request: Request = None):
    """List analysis records saved to SQLite (approved reports)."""
    try:
        from competition.db import init_db
        from competition.db import list_history as db_list_history

        user_id = _get_user_id(fastapi_request)
        conn = init_db()
        records = db_list_history(conn, limit=limit, user_id=user_id)
        conn.close()
        return {"history": records, "total": len(records)}
    except Exception as e:
        logger.exception("Failed to read DB history: %s", e)
        return {"history": [], "total": 0, "error": str(e)}


@router.get("/db-report/{thread_id}")
async def get_db_report(thread_id: str, fastapi_request: Request = None):
    """Retrieve a saved (approved) report from the SQLite database."""
    _assert_thread_access(thread_id, fastapi_request)
    try:
        from competition.db import get_analysis, init_db

        conn = init_db()
        record = get_analysis(thread_id, conn=conn)
        conn.close()
        if record is None:
            raise HTTPException(status_code=404, detail=f"Report not found in DB: {thread_id}")
        return record
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to read DB report %s: %s", thread_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/db-report/{thread_id}")
async def delete_db_report(thread_id: str, fastapi_request: Request = None):
    """Delete a saved report from the SQLite database."""
    _assert_thread_access(thread_id, fastapi_request)
    try:
        from competition.db import delete_analysis, delete_phase_history, init_db

        conn = init_db()
        deleted = delete_analysis(thread_id, conn=conn)
        delete_phase_history(thread_id, conn=conn)
        conn.close()
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Report not found: {thread_id}")
        return {"deleted": True, "thread_id": thread_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to delete DB report %s: %s", thread_id, e)
        raise HTTPException(status_code=500, detail=str(e))


@router.patch("/db-report/{thread_id}/pin")
async def pin_db_report(thread_id: str, pinned: bool = True, fastapi_request: Request = None):
    """Pin or unpin a saved report (pinned reports sort first and cannot be deleted)."""
    _assert_thread_access(thread_id, fastapi_request)
    try:
        from competition.db import init_db, pin_analysis

        conn = init_db()
        updated = pin_analysis(thread_id, pinned, conn=conn)
        conn.close()
        if not updated:
            raise HTTPException(status_code=404, detail=f"Report not found: {thread_id}")
        return {"pinned": pinned, "thread_id": thread_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to pin DB report %s: %s", thread_id, e)
        raise HTTPException(status_code=500, detail=str(e))


class RenameRequest(BaseModel):
    title: str


@router.patch("/db-report/{thread_id}/title")
async def rename_db_report(thread_id: str, body: RenameRequest, fastapi_request: Request = None):
    """Rename a saved report."""
    _assert_thread_access(thread_id, fastapi_request)
    try:
        from competition.db import get_analysis, init_db, upsert_analysis

        conn = init_db()
        record = get_analysis(thread_id, conn=conn)
        if record is None:
            conn.close()
            raise HTTPException(status_code=404, detail=f"Report not found: {thread_id}")

        upsert_analysis(thread_id=thread_id, title=body.title, conn=conn)
        conn.close()
        return {"title": body.title, "thread_id": thread_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to rename report %s: %s", thread_id, e)
        raise HTTPException(status_code=500, detail=str(e))


# ── Execution Replay (P1) ──


@router.get("/report/{thread_id}/timeline")
async def get_execution_timeline(thread_id: str):
    """Get checkpoint timeline for execution replay.

    Returns all checkpoints for a thread as a tree structure,
    suitable for a frontend timeline slider.
    """
    try:
        history = _replay_ops.get_history(thread_id)
        tree = _replay_ops.build_tree(thread_id)
        return {
            "thread_id": thread_id,
            "checkpoints": [
                {
                    "checkpoint_id": h.config.get("configurable", {}).get("checkpoint_id", ""),
                    "parent_checkpoint_id": h.parent_config.get("configurable", {}).get("checkpoint_id") if h.parent_config else None,
                    "created_at": h.created_at,
                    "source": h.metadata.get("source") if h.metadata else None,
                    "step": h.metadata.get("step") if h.metadata else None,
                }
                for h in history
            ],
            "tree": {k: v for k, v in tree.items()},
            "count": len(history),
        }
    except Exception as e:
        logger.exception("Failed to get timeline for %s: %s", thread_id, e)
        return {"thread_id": thread_id, "checkpoints": [], "tree": {}, "count": 0, "error": str(e)}


@router.get("/report/{thread_id}/checkpoint/{checkpoint_id}")
async def get_checkpoint_state(thread_id: str, checkpoint_id: str):
    """Get the full state at a specific checkpoint for replay."""
    try:
        state = _replay_ops.get_state(thread_id, checkpoint_id)
        return {
            "thread_id": thread_id,
            "checkpoint_id": checkpoint_id,
            "state": state.values,
        }
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("Failed to get checkpoint %s: %s", checkpoint_id, e)
        raise HTTPException(status_code=500, detail=str(e))


# ── Internal ──


def _add_token_entry(thread_id: str, label: str) -> None:
    """Record a labelled token entry using StageResult as the source of truth.

    Called after each graph run or HITL action so the frontend can render a
    segmented token bar coloured by version.
    """
    state = _store[thread_id].get("state") or {}
    stage_results = state.get("stage_results") or []
    if stage_results:
        from competition.stage_result import summarize_stage_results

        summary = summarize_stage_results(stage_results)
        total = int(summary.get("total_tokens", 0) or 0)
        input_tokens = int(summary.get("input_tokens", 0) or 0)
        output_tokens = int(summary.get("output_tokens", 0) or 0)
        tool_calls = int(summary.get("total_tool_calls", 0) or 0)
        agents: dict[str, int] = {}
        stage_labels = {
            "orchestrator": "Orchestrator",
            "collector": "Collector",
            "analyst": "Analyst",
            "reviewer": "Reviewer",
            "writer": "Writer",
            "hitl_gate": "HITL",
            "error_handler": "ErrorHandler",
        }
        for result in stage_results:
            stage = str(result.get("stage") or "unknown")
            usage = result.get("token_usage") or {}
            label = stage_labels.get(stage, stage)
            agents[label] = agents.get(label, 0) + int(usage.get("total_tokens", 0) or 0)
    else:
        # Compatibility fallback for legacy runs/checkpoints without stage results.
        from competition.executor import get_agent_tokens, get_total_tokens

        total = get_total_tokens()
        input_tokens = 0
        output_tokens = 0
        tool_calls = 0
        agents = get_agent_tokens()
    entries: list[dict] = _store[thread_id].setdefault("token_usage", [])
    prev_total = entries[-1].get("stage_total_tokens", entries[-1].get("cumulative", 0)) if entries else 0
    delta = total - prev_total
    entries.append(
        {
            "label": label,
            "tokens": max(delta, 0),
            "cumulative": total,
            "agents": agents,
            "stage_total_tokens": total,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "tool_calls": tool_calls,
            "timestamp": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
        }
    )
    logger.info("Token entry [%s] for %s: +%d tokens (cumulative %d)", label, thread_id[:12], max(delta, 0), total)


def _finalize_cancelled(thread_id: str) -> None:
    """Mark an analysis as interrupted and persist current state to DB."""
    if thread_id not in _store:
        return
    entry = _store[thread_id]
    state = entry.setdefault("state", {})
    from competition.stage_result import build_stage_result, summarize_stage_results

    stage = state.get("current_stage") or "pipeline"
    marker = build_stage_result(
        stage=stage,
        run_id=thread_id,
        started_at=__import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
        status="cancelled",
        error_code="cancelled",
        error_message="用户手动终止分析",
        degraded_reason="用户手动终止分析",
    )
    state["stage_results"] = list(state.get("stage_results") or []) + [marker]
    state["current_stage"] = stage
    state["run_status"] = "cancelled"
    state["usage_summary"] = summarize_stage_results(state["stage_results"])
    entry["status"] = "interrupted"
    state["error"] = "用户手动终止分析"
    conn = None
    try:
        from competition.db import get_phases, init_db, save_phase, upsert_analysis

        conn = init_db()
        phases = get_phases(thread_id, conn=conn)
        existing = next((item for item in reversed(phases) if item.get("phase_key") == stage), None)
        save_phase(
            thread_id=thread_id,
            phase_key=stage,
            label=(existing or {}).get("label", "分析流程"),
            icon=(existing or {}).get("icon", "⚙️"),
            status="cancelled",
            start_time=(existing or {}).get("start_time"),
            end_time=__import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
            tokens=(existing or {}).get("tokens", 0),
            content=(existing or {}).get("content", {}),
            details=[*((existing or {}).get("details") or []), marker],
            json_output=(existing or {}).get("json_output", {}),
            version=(existing or {}).get("version", 0),
            generation_id=(existing or {}).get("generation_id") or state.get("generation_id"),
            conn=conn,
        )
        upsert_analysis(
            thread_id=thread_id,
            status="interrupted",
            user_id=_thread_owners.get(thread_id, "default"),
            query=_store[thread_id].get("query", ""),
            products=_store[thread_id].get("products", []),
            conn=conn,
        )
    except Exception:
        logger.warning("Failed to persist interrupted status for thread %s", thread_id, exc_info=True)
    finally:
        if conn is not None:
            conn.close()
    _emit_event(thread_id, "end", {"status": "interrupted", "message": "分析已终止"})


def _resolve_and_run_graph(
    thread_id: str,
    query: str,
    explicit_products: list[str],
    user_id: str = "default",
    analysis_brief: dict | None = None,
) -> None:
    """ProductResolver (pre-graph) → Orchestrator (graph entry).

    Phase 1 (pre-graph): ProductResolver — LLM extract + search verify + LLM correct
      → verified products → state["target_products"]
    Phase 2 (graph): Orchestrator → Collector → ... — semantic strategy from verified products

    Runs in background thread because LLM + search calls are synchronous and
    take ~2min total, which would block the event loop.

    Checks _cancel_flags at key points for cooperative cancellation.
    """
    import logging

    _log = logging.getLogger(__name__)

    def _cancelled() -> bool:
        return _cancel_flags.pop(thread_id, False)

    # Set per-user context for settings override in executor
    from competition.executor import set_user_context

    set_user_context(user_id)

    # One opaque ID joins resolving/graph phases to the report version created
    # later. Failed runs retain the ID but intentionally have no report version.
    from uuid import uuid4

    generation_id = str(uuid4())
    if thread_id in _store:
        _store[thread_id].setdefault("state", {})["generation_id"] = generation_id
        _store[thread_id]["generation_id"] = generation_id

    # Set cancel checker so LLM calls during product resolution can be interrupted
    from competition.executor import clear_cancel_checker, set_cancel_checker

    set_cancel_checker(lambda: _cancel_flags.get(thread_id, False))

    try:
        # ── Phase 1: ProductResolver (pre-graph) ──
        if _cancelled():
            clear_cancel_checker()
            _finalize_cancelled(thread_id)
            return
        # ── Phase 1: ProductResolver (pre-graph) ──
        resolve_start = __import__("datetime").datetime.now(__import__("datetime").UTC)
        _emit_event(
            thread_id,
            "progress",
            {
                "phase": "resolving",
                "message": "正在解析竞品名称...",
                "timestamp": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
            },
        )

        products: list[str] = []

        effective_brief = analysis_brief or (_store.get(thread_id, {}).get("state", {}).get("analysis_brief"))
        fixed_products = list((effective_brief or {}).get("target_products") or explicit_products)
        if fixed_products:
            for p in fixed_products:
                p = p.strip()
                if p and p not in products:
                    products.append(p)

        product_audit = [{"requested_name": product, "resolved_name": product, "confidence": "low"} for product in products]
        if products:
            # Verify/correct explicit products via search + LLM judge
            # A confirmed Brief fixes membership; keep user order and spelling
            # when verification cannot establish a high-confidence correction.
            if effective_brief:
                # Verification may collect evidence and suggest corrections, but
                # the confirmed Brief owns membership, order, and user spelling.
                verified = _verify_products_via_search(
                    products,
                    1,
                    query,
                    return_audit=True,
                    preserve_membership=True,
                )
                products, product_audit = verified

        if not products:
            # No explicit products — extract from query via LLM + search
            _log.info("No explicit products — extracting via ProductResolver")
            products = _llm_extract_products(query, thread_id)

        # Deduplicate while preserving order
        seen: set[str] = set()
        resolved: list[str] = []
        for p in products:
            if p.lower() not in seen:
                seen.add(p.lower())
                resolved.append(p)
        products = resolved

        _log.info("ProductResolver: %s (query: '%.80s')", products, query)

        if not products:
            _log.warning("ProductResolver found 0 products — marking as failed")
            if thread_id in _store:
                _store[thread_id]["status"] = "failed"
                _store[thread_id]["state"]["error"] = "无法从分析请求中提取竞品名称，请在「竞品名称」输入框中明确指定（逗号分隔）。"
            _emit_event(thread_id, "error", {"error": "无法解析竞品名称", "status": "failed"})
            return

        # Emit products resolved event
        resolve_end = __import__("datetime").datetime.now(__import__("datetime").UTC)
        _emit_event(
            thread_id,
            "progress",
            {
                "phase": "resolved",
                "message": f"竞品解析完成: {', '.join(products)}",
                "products": products,
                "timestamp": resolve_end.isoformat(),
            },
        )

        # Persist resolving + resolved phases so history reconstruction has them
        from competition.db import save_phase as _sp

        _sp(
            thread_id=thread_id,
            phase_key="resolving",
            label="竞品解析",
            icon="🔎",
            status="completed",
            start_time=resolve_start.isoformat(),
            end_time=resolve_end.isoformat(),
            tokens=0,
            content={},
            details=[
                {"message": "正在解析竞品名称...", "phase": "resolving"},
                {"message": f"竞品解析完成: {', '.join(products)}", "phase": "resolved", "products": products},
            ],
            generation_id=generation_id,
        )

        # Update store with verified products
        if thread_id in _store:
            _store[thread_id]["products"] = products
            _store[thread_id]["status"] = "running"
            _store[thread_id]["state"]["target_products"] = products
            _store[thread_id]["state"]["product_resolution"] = product_audit
            _store[thread_id]["state"]["complexity"] = (effective_brief or {}).get("complexity", "standard")
            if effective_brief:
                _store[thread_id]["state"]["analysis_brief"] = effective_brief

        # Auto-generate title from resolved products
        try:
            n = len(products)
            if n == 1:
                title = f"{products[0]} 竞品分析"
            elif n == 2:
                title = f"{products[0]} vs {products[1]}"
            elif n >= 3:
                title = f"{products[0]}、{products[1]} 等产品竞品分析"
            else:
                title = ""
            if title:
                from competition.db import upsert_analysis as _ua

                _ua(thread_id=thread_id, title=title, status="running", products=products)
                _store[thread_id]["title"] = title
                _emit_event(thread_id, "title", {"title": title, "thread_id": thread_id})
        except Exception:
            pass  # Title is cosmetic; don't block analysis

        if _cancelled():
            clear_cancel_checker()
            _finalize_cancelled(thread_id)
            return

        # ── Phase 2: Graph (Orchestrator → Collector → ...) ──
        clear_cancel_checker()  # _run_graph_sync sets its own
        _run_graph_sync(thread_id)

    except Exception as e:
        _log.exception("Resolve+graph failed for %s: %s", thread_id, e)
        if thread_id in _store:
            _store[thread_id]["status"] = "failed"
            _store[thread_id]["state"]["error"] = str(e)
    finally:
        from competition.executor import clear_user_context

        clear_user_context()


def _run_graph_sync(thread_id: str) -> None:
    """Run the competition graph synchronously (called from thread executor).

    LLM calls (langchain) are synchronous and would block the asyncio event loop
    for ~2 minutes. This function runs in a separate thread so the event loop
    stays free to handle other requests.
    """
    try:
        from competition.graph import build_competition_graph
        from competition.state import CompetitionState

        entry = _store.get(thread_id)
        if not entry:
            return
        generation_id = entry.get("generation_id") or entry.get("state", {}).get("generation_id")

        from competition.graph import register_nodes
        from competition.nodes.analyst import analyst_node
        from competition.nodes.collector import collector_node
        from competition.nodes.error_handler import error_handler_node
        from competition.nodes.hitl_gate import hitl_gate_node
        from competition.nodes.orchestrator import orchestrator_node
        from competition.nodes.reviewer import reviewer_node
        from competition.nodes.writer import writer_node

        register_nodes(
            {
                "orchestrator": orchestrator_node,
                "collector": collector_node,
                "analyst": analyst_node,
                "reviewer": reviewer_node,
                "writer": writer_node,
                "hitl_gate": hitl_gate_node,
                "error_handler": error_handler_node,
            }
        )

        graph = build_competition_graph(checkpointer=_replay_saver)
        initial_state = CompetitionState(**entry["state"])

        # ── Set up SSE streaming callback (§19) ──
        # Each LLM call inside nodes will stream token chunks to the frontend
        # via this callback, matching the standard messages-tuple SSE format.
        from competition.executor import (
            clear_cancel_checker,
            clear_progress_callback,
            clear_stream_callback,
            set_cancel_checker,
            set_progress_callback,
            set_stream_callback,
        )

        _chunk_seq = 0
        _phase_content: dict[str, str] = {}  # agent_name → accumulated streaming text
        _node_start_time: str = __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat()

        def _stream_chunk(agent_name: str, chunk_text: str) -> None:
            nonlocal _chunk_seq
            _chunk_seq += 1
            _emit_event(
                thread_id,
                "messages-tuple",
                [
                    {
                        "type": "AIMessageChunk",
                        "name": agent_name or "analysis",
                        "content": chunk_text,
                        "id": f"comp-{thread_id[-8:]}-chunk-{_chunk_seq}",
                    }
                ],
            )

        _current_agent: list = [""]

        # Agent display names for the thinking progress events
        _AGENT_LABELS = {
            "Orchestrator": "解析意图",
            "Collector": "信息采集",
            "Analyst": "对比分析",
            "Reviewer": "质量审查",
            "Writer": "报告生成",
        }

        def _stream_chunk_labeled(agent_name: str, chunk_text: str) -> None:
            nonlocal _chunk_seq
            # Thinking sentinel: emitted before streaming starts for thinking models.
            if chunk_text == "\x00THINK\x00":
                label = _AGENT_LABELS.get(agent_name, agent_name or "分析")
                _emit_event(thread_id, "progress", {"message": f"{label} 正在深度思考..."})
                return
            # Accumulate streaming content for phase persistence
            if chunk_text:
                _phase_content[agent_name] = _phase_content.get(agent_name, "") + chunk_text
            if agent_name and agent_name != _current_agent[0]:
                _current_agent[0] = agent_name
                # Emit agent label as a system chunk
                _emit_event(
                    thread_id,
                    "messages-tuple",
                    [
                        {
                            "type": "AIMessageChunk",
                            "name": "system",
                            "content": f"\n\n**[{agent_name}]** ",
                            "id": f"comp-{thread_id[-8:]}-label-{_chunk_seq}",
                        }
                    ],
                )
            _stream_chunk(agent_name, chunk_text)

        def _writer_progress(payload: dict) -> None:
            allowed = {key: payload[key] for key in ("phase", "task_key", "section_id", "status", "completed", "total", "message") if key in payload}
            _emit_event(thread_id, "progress", allowed)

        set_stream_callback(_stream_chunk_labeled)
        set_cancel_checker(lambda: _cancel_flags.get(thread_id, False))
        set_progress_callback(_writer_progress)

        # Stream execution — updates store + DB on each node completion (§18)
        event_num = 0
        prev_state: dict = {}
        _NODE_LABELS = {
            "orchestrator": "解析意图",
            "collector": "信息采集",
            "analyst": "对比分析",
            "reviewer": "质量审查",
            "writer": "报告生成",
            "hitl_gate": "等待审批",
            "error_handler": "错误处理",
        }
        for event in graph.stream(initial_state, {"configurable": {"thread_id": thread_id}}, stream_mode=["values"]):
            event_num += 1

            # Cooperative cancellation — check flag before processing each node boundary
            if _cancel_flags.pop(thread_id, False):
                _finalize_cancelled(thread_id)
                clear_stream_callback()
                clear_cancel_checker()
                clear_progress_callback()
                return

            if isinstance(event, tuple):
                update = event[-1]
            else:
                update = event
            if isinstance(update, dict):
                _store[thread_id]["state"] = update

                # StageResult is the source of truth for node completion. The
                # legacy payload diff remains a compatibility fallback for
                # checkpoints created before stage_results existed.
                current_node = None
                progress = None
                node_json: dict | None = None
                stage_result = None
                current_results = update.get("stage_results") or []
                previous_results = prev_state.get("stage_results") or []
                if len(current_results) > len(previous_results) and isinstance(current_results[-1], dict):
                    stage_result = current_results[-1]
                    current_node = stage_result.get("stage")
                    status = stage_result.get("status", "completed")
                    if current_node == "orchestrator":
                        node_json = _safe_dict(update.get("orchestration_result"))
                    elif current_node == "collector":
                        progress = f"已采集 {(update.get('collection_summary') or {}).get('total_data_points', 0)} 条数据"
                        node_json = {"summary": _safe_dict(update.get("collection_summary")), "data_points_count": len(update.get("collected_data") or [])}
                    elif current_node == "analyst":
                        progress = "对比矩阵+SWOT已生成"
                        node_json = _safe_dict(update.get("analysis_result"))
                    elif current_node == "reviewer":
                        progress = "质量审查完成"
                        node_json = _safe_dict(update.get("review_verdict"))
                    elif current_node == "writer":
                        progress = "报告已生成"
                        node_json = _safe_dict(update.get("report_data"))
                    elif current_node == "hitl_gate":
                        progress = "人工确认完成"
                        node_json = _safe_dict(update.get("hitl_decision"))
                    elif current_node == "error_handler":
                        progress = "错误处理完成"
                    if status != "completed":
                        progress = f"{progress or _NODE_LABELS.get(current_node, current_node)}（{status}）"
                elif update.get("orchestration_result") and not prev_state.get("orchestration_result"):
                    current_node = "orchestrator"
                    node_json = _safe_dict(update.get("orchestration_result"))
                elif update.get("collection_summary") and not prev_state.get("collection_summary"):
                    current_node = "collector"
                    progress = f"已采集 {update['collection_summary'].get('total_data_points', 0)} 条数据"
                    node_json = {"summary": _safe_dict(update.get("collection_summary")), "data_points_count": len(update.get("collected_data") or [])}
                elif update.get("analysis_result") and not prev_state.get("analysis_result"):
                    current_node = "analyst"
                    progress = "对比矩阵+SWOT已生成"
                    node_json = _safe_dict(update.get("analysis_result"))
                elif update.get("review_verdict") and not prev_state.get("review_verdict"):
                    current_node = "reviewer"
                    progress = "质量审查完成"
                    node_json = _safe_dict(update.get("review_verdict"))
                elif update.get("report_data") and not prev_state.get("report_data"):
                    current_node = "writer"
                    progress = "报告已生成"
                    node_json = _safe_dict(update.get("report_data"))
                prev_state = update

                if current_node:
                    from competition.db import upsert_analysis

                    delta_tokens = int((stage_result or {}).get("token_usage", {}).get("total_tokens", 0) or 0)
                    upsert_analysis(
                        thread_id=thread_id,
                        status="running",
                        current_node=current_node,
                        progress=progress or _NODE_LABELS.get(current_node, ""),
                    )
                    # SSE event (§19)
                    _emit_event(
                        thread_id,
                        "node_end",
                        {
                            "node": current_node,
                            "status": (stage_result or {}).get("status", "done"),
                            "progress": progress or _NODE_LABELS.get(current_node, ""),
                            "tokens": max(delta_tokens, 0),
                            "duration_ms": (stage_result or {}).get("duration_ms", 0),
                            "llm_calls": (stage_result or {}).get("llm_calls", 0),
                            "tool_calls": (stage_result or {}).get("tool_calls", 0),
                            "error_code": (stage_result or {}).get("error_code"),
                            "degraded_reason": (stage_result or {}).get("degraded_reason"),
                            "timestamp": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
                        },
                    )
                    # Persist phase content for history reconstruction
                    from competition.db import save_phase as _sp

                    _now = __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat()

                    _sp(
                        thread_id=thread_id,
                        phase_key=current_node,
                        label=_NODE_LABELS.get(current_node, current_node),
                        icon="⚙️",
                        status=(stage_result or {}).get("status", "completed"),
                        start_time=_node_start_time,
                        end_time=_now,
                        tokens=max(delta_tokens, 0),
                        content=dict(_phase_content),
                        details=[stage_result] if stage_result else [],
                        json_output=node_json,
                        version=0,
                        generation_id=generation_id,
                    )
                    _phase_content.clear()
                    _node_start_time = _now  # next phase starts now

                flags = []
                if current_node:
                    flags.append(current_node)
                if update.get("error"):
                    flags.append(f"error={update['error'][:50]}")
                logger.info("Analysis %s event#%d: %s", thread_id[:12], event_num, " → ".join(flags) if flags else "init")

        state = _store[thread_id]["state"]
        terminal_error = str(state.get("error") or "").strip()
        if not terminal_error and not state.get("report_data"):
            terminal_error = "FATAL: 分析流程结束但未生成报告"
            state["error"] = terminal_error
        if terminal_error:
            failure_message = terminal_error.removeprefix("FATAL:").strip() or "分析未生成有效结果"
            _add_token_entry(thread_id, "初始分析")
            _store[thread_id]["status"] = "failed"
            state["run_status"] = "failed"

            from competition.db import upsert_analysis

            rd = state.get("report_data")
            upsert_analysis(
                thread_id=thread_id,
                status="failed",
                current_node="",
                progress=f"失败: {failure_message[:100]}",
                report_data=rd.model_dump() if hasattr(rd, "model_dump") else rd,
                metrics=(rd.get("metrics") if isinstance(rd, dict) else None),
                token_usage=_store[thread_id].get("token_usage", []),
            )
            _emit_event(thread_id, "error", {"error": failure_message[:200], "status": "failed"})
            clear_stream_callback()
            clear_cancel_checker()
            clear_progress_callback()
            logger.error("Analysis %s failed at graph termination: %s", thread_id, failure_message)
            return

        # Emit completion, preserving a partial/degraded terminal state.
        summary = state.get("usage_summary") or {}
        final_status = "partial" if any(status == "partial" for status in (summary.get("statuses") or {}).values()) else "completed"
        state["run_status"] = final_status
        _emit_event(thread_id, "end", {"status": final_status})
        clear_stream_callback()
        clear_cancel_checker()
        clear_progress_callback()

        _add_token_entry(thread_id, "初始分析")
        _store[thread_id]["status"] = "completed"

        # Persist completion to DB (§18)
        from competition.db import upsert_analysis

        rd = state.get("report_data")
        upsert_analysis(
            thread_id=thread_id,
            status="completed",
            current_node="",
            progress="分析完成",
            report_data=rd.model_dump() if hasattr(rd, "model_dump") else rd,
            metrics=(rd.get("metrics") if isinstance(rd, dict) else None),
            token_usage=_store[thread_id].get("token_usage", []),
        )

        # Record initial version in history store
        if _current_db_version(thread_id) is None and _store[thread_id].get("state", {}).get("report_data"):
            rd = _store[thread_id]["state"]["report_data"]
            version = _persist_report_version(
                thread_id,
                "initial",
                parent_version=None,
                report_data=rd,
                generation_id=_store[thread_id].get("generation_id") or state.get("generation_id"),
            )
            _queue_report_snapshot_knowledge(thread_id, version)
            logger.info("Saved initial report v%d for %s", version or 0, thread_id[:12])

        logger.info("Analysis %s completed", thread_id)

        # ── Feishu: auto-export doc + notification ──
        try:
            from competition.feishu_doc import export_report_to_doc, is_doc_export_enabled
            from competition.feishu_notify import is_notify_enabled
            from competition.notifications import NotificationMessage, dispatch_notification

            st = _store[thread_id].get("state", {})
            rd = st.get("report_data")
            if rd:
                title = rd.get("title", "") if isinstance(rd, dict) else str(getattr(rd, "title", ""))
                products = rd.get("products", []) if isinstance(rd, dict) else getattr(rd, "products", [])
                products_str = ", ".join(products[:3])

                doc_url = ""
                if is_doc_export_enabled():
                    md = _render_report_markdown({"state": {"report_data": rd}, "products": products, "title": title})
                    doc_url = export_report_to_doc(str(title), md) or ""

                if is_notify_enabled():
                    body = f"产品：{products_str}"
                    if doc_url:
                        body += f"\n\n飞书文档：{doc_url}"
                    dispatch_notification(
                        NotificationMessage(route="report", title="竞品分析完成", body=f"{title}\n{body}", thread_id=thread_id),
                        channels=["feishu"],
                    )
        except Exception as ex:
            logger.warning("Feishu post-completion error: %s", ex)

    except Exception as e:
        logger.exception("Analysis %s failed: %s", thread_id, e)
        clear_stream_callback()
        clear_cancel_checker()
        clear_progress_callback()
        _emit_event(thread_id, "error", {"error": str(e)[:200], "status": "failed"})
        if thread_id in _store:
            _store[thread_id]["status"] = "failed"
            _store[thread_id]["state"]["error"] = str(e)
            from competition.db import upsert_analysis

            upsert_analysis(thread_id=thread_id, status="failed", progress=f"失败: {str(e)[:100]}")


def _stream_events_sync(thread_id: str, last_event_id: str | None = None):
    """SSE event stream — sync generator matching the standard SSE wire format.

    - Uses pre-formatted SSE frames from _emit_event (event: + data: + id:)
    - Supports Last-Event-ID replay for reconnection
    - Heartbeat via SSE comment lines (: heartbeat) every 15s
    - No hard timeout — stays alive as long as the analysis is running
    """
    import time as _time

    subscriber = _register_stream_subscriber(thread_id)
    try:
        # Register before taking the snapshot.  Any event emitted after this
        # point is queued for this client, so replay and live delivery have no
        # registration gap.
        with _stream_lock:
            entry = _store.get(thread_id)
            buffered = list(_event_buffers.get(thread_id, []))
        # Events emitted between subscriber registration and the first live
        # read are present both in this snapshot and in the subscriber queue.
        # Remember the snapshot IDs so those queued copies are not delivered a
        # second time after replay.  Events emitted after this snapshot have a
        # new ID and are delivered normally.
        snapshot_event_ids = {event_id for _seq, frame in buffered if (event_id := _frame_event_id(frame)) is not None}

        if entry:
            init_id = f"{thread_id[-8:]}-init"
            yield _format_sse(
                "metadata",
                {
                    "run_id": thread_id,
                    "thread_id": thread_id,
                    "query": entry.get("query", ""),
                    "products": entry.get("products", []),
                },
                event_id=init_id,
            )
            yield _format_sse(
                "values",
                {
                    "status": entry.get("status", "unknown"),
                    "thread_id": thread_id,
                },
                event_id=f"{thread_id[-8:]}-values",
            )
        else:
            yield _format_sse("error", {"error": "Thread not found"}, event_id=f"{thread_id[-8:]}-err")
            return

        # ── Replay buffered events ──
        # A first connection catches up with the retained buffer (including
        # events emitted during product resolution before the UI connected).
        # A reconnect starts strictly after the browser's Last-Event-ID.  If
        # that ID was evicted, replay all retained events rather than silently
        # losing the remainder of the run.
        replay_frames: list[str]
        if last_event_id:
            replay_index = next(
                (index for index, (_seq, frame) in enumerate(buffered) if f"id: {last_event_id}" in frame),
                None,
            )
            replay_frames = [frame for _seq, frame in (buffered[replay_index + 1 :] if replay_index is not None else buffered)]
        else:
            replay_frames = [frame for _seq, frame in buffered]

        for frame in replay_frames:
            yield frame

        # If a completed run is replayed after its terminal event, close the
        # connection.  Also close when Last-Event-ID already points at the
        # terminal event (so a reconnect after a lost response does not leave
        # an idle stream open for five minutes).  When a new re-analysis is
        # already running, keep the connection open even if retained history
        # contains an older end.
        current_status = entry.get("status", "")
        if current_status not in {"running", "awaiting_confirmation"}:
            if not replay_frames:
                return
            if "event: error" in replay_frames[-1] or "event: end" in replay_frames[-1]:
                return

        # ── Live event loop ──
        last_heartbeat = _time.monotonic()
        heartbeat_interval = 15

        while True:
            try:
                frame = subscriber.get(timeout=heartbeat_interval)
                if _frame_event_id(frame) in snapshot_event_ids:
                    continue
                yield frame
                last_heartbeat = _time.monotonic()

                # Detect end/error to terminate stream
                if "event: error" in frame or "event: end" in frame:
                    return

            except _queue_mod.Empty:
                # No event — send SSE comment heartbeat
                elapsed = _time.monotonic() - last_heartbeat
                if elapsed >= 300:  # 5 min of total idle → terminate
                    yield _format_sse("end", {"status": "timeout"}, event_id=f"{thread_id[-8:]}-timeout")
                    return
                yield ": heartbeat\n\n"
    finally:
        _unregister_stream_subscriber(thread_id, subscriber)
