"""Contracts for continuing an issued final slate (终排单) after kiln closures.

The continuation flow reuses the same reservation session and the existing
ranking pipeline, then adjudicates per seat whether the old slate can be
repaired by an in-place backup (原位补缺) or needs a local rerank segment
(席位重排).  Persistence uses an optimistic session-slate pointer plus an
idempotency ledger so that an in-flight result computed under an old strategy
can never overwrite a newer effective slate, and identical retries return the
original continuation order without inserting another final slate.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from ceramic_studio_rank.firing_win_rerank.contracts import (
    FiringWindowRerankResult,
)

STRATEGY_ADAPTIVE = "adaptive"
STRATEGY_IN_PLACE = "in_place"
STRATEGY_FULL_RERANK = "full_rerank"

STRATEGY_ALIASES: dict[str, str] = {
    "adaptive": STRATEGY_ADAPTIVE,
    "auto": STRATEGY_ADAPTIVE,
    "system": STRATEGY_ADAPTIVE,
    "adjudicate": STRATEGY_ADAPTIVE,
    "hybrid": STRATEGY_ADAPTIVE,
    "in_place": STRATEGY_IN_PLACE,
    "in-place": STRATEGY_IN_PLACE,
    "inplace": STRATEGY_IN_PLACE,
    "fill": STRATEGY_IN_PLACE,
    "in_place_fill": STRATEGY_IN_PLACE,
    "原位补缺": STRATEGY_IN_PLACE,
    "full_rerank": STRATEGY_FULL_RERANK,
    "full-rerank": STRATEGY_FULL_RERANK,
    "full": STRATEGY_FULL_RERANK,
    "rerank_all": STRATEGY_FULL_RERANK,
    "整单重排": STRATEGY_FULL_RERANK,
}

# Seat verdict actions.
ACTION_KEEP = "KEEP_POSITION"
ACTION_IN_PLACE_FILL = "IN_PLACE_FILL"
ACTION_SEGMENT_RERANK = "SEGMENT_RERANK"
ACTION_FULL_RERANK = "FULL_RERANK"
ACTION_UNFILLED = "UNFILLED"

# Verdict reason codes.
REASON_STILL_BOOKABLE = "STILL_BOOKABLE_PRESERVED"
REASON_CLOSURE_WITHDRAWN = "TEMPORARY_KILN_CLOSURE"
REASON_UNAVAILABLE = "NO_LONGER_BOOKABLE"
REASON_WINDOW_CLOSED = "WINDOW_NOT_BOOKABLE"
REASON_ADJACENCY_SAFE = "ADJACENCY_SAFE_FILL"
REASON_COLLISION_AVOIDED = "ADJACENT_COLLISION_AVOIDED"
REASON_SEGMENT_REPLAN = "LOCAL_SEGMENT_REPLAN"
REASON_FULL_RERANK = "FULL_SLATE_RERANK"
REASON_NO_BACKUP = "NO_REMAINING_BOOKABLE_SESSION"


class SlateContinuationError(ValueError):
    """Domain error for slate continuation / seat adjudication requests."""

    code = "SLATE_CONTINUATION_ERROR"
    http_status = 400

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class SlateConflictError(SlateContinuationError):
    """Raised when a stale continuation commit would overwrite a newer slate."""

    code = "SLATE_VERSION_CONFLICT"
    http_status = 409

    def __init__(
        self,
        *,
        session_id: str,
        expected_slate_id: str | None,
        actual_slate_id: str | None,
        expected_revision: int | None = None,
        actual_revision: int | None = None,
        message: str | None = None,
    ) -> None:
        super().__init__(
            "SLATE_VERSION_CONFLICT",
            message
            or (
                "The continuation was planned from a stale slate and cannot overwrite "
                f"the effective new order for session '{session_id}' "
                f"(expected {expected_slate_id}/rev {expected_revision}, "
                f"actual {actual_slate_id}/rev {actual_revision})."
            ),
            details={
                "session_id": session_id,
                "expected_slate_id": expected_slate_id,
                "actual_slate_id": actual_slate_id,
                "expected_revision": expected_revision,
                "actual_revision": actual_revision,
            },
        )
        self.session_id = session_id
        self.expected_slate_id = expected_slate_id
        self.actual_slate_id = actual_slate_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


class IdempotencyKeyMismatchError(SlateContinuationError):
    """The same idempotency key was reused with a different request fingerprint."""

    code = "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH"
    http_status = 409


# Alternative names used by callers/tests describing the same optimistic conflict.
StaleSlateVersionError = SlateConflictError
SlateVersionConflictError = SlateConflictError
StaleContinuationError = SlateConflictError


@dataclass(frozen=True)
class ClosureEvent:
    """A temporary kiln closure (封窑) withdrawing one workshop session (场次)."""

    studio_id: str
    reason_code: str = "TEMPORARY_KILN_CLOSURE"
    closed_at_utc: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "studio_id": self.studio_id,
            "reason_code": self.reason_code,
            "closed_at_utc": self.closed_at_utc,
            "note": self.note,
        }


@dataclass(frozen=True)
class ContinuationRequest:
    """Normalized continuation request bound to one visitor reservation session."""

    session_payload: dict[str, Any]
    studios_payload: list[dict[str, Any]]
    base_slate_id: str | None
    closure_events: tuple[ClosureEvent, ...]
    strategy: str
    idempotency_key: str | None
    expected_revision: int | None
    reference_utc: datetime | None
    persist_log: bool = True

    @property
    def closure_ids(self) -> frozenset[str]:
        return frozenset(event.studio_id for event in self.closure_events)


@dataclass(frozen=True)
class OldSeatView:
    """One slot of the already-issued final slate as stored in the audit archive."""

    position: int
    studio_id: str
    studio_name: str
    primary_craft: str
    glaze_family: str
    final_rank: int
    final_rerank_score: float
    window_status: str
    countdown_hours: float

    @classmethod
    def from_slot_dict(cls, position: int, slot: dict[str, Any]) -> "OldSeatView":
        return cls(
            position=position,
            studio_id=str(slot["studio_id"]),
            studio_name=str(slot.get("studio_name") or ""),
            primary_craft=str(slot.get("primary_craft") or ""),
            glaze_family=str(slot.get("glaze_family") or ""),
            final_rank=int(slot.get("final_rank", position)),
            final_rerank_score=float(slot.get("final_rerank_score", 0.0)),
            window_status=str(slot.get("window_status") or ""),
            countdown_hours=float(slot.get("countdown_hours", 0.0)),
        )


@dataclass(frozen=True)
class BackupOption:
    """A currently bookable candidate available to repair or rerank seats."""

    studio_id: str
    studio_name: str
    primary_craft: str
    glaze_family: str
    calibrated_score: float
    urgency_boost: float
    rank_score: float
    countdown_hours: float
    window_status: str
    unseal_start_utc: str
    unseal_end_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "studio_id": self.studio_id,
            "studio_name": self.studio_name,
            "primary_craft": self.primary_craft,
            "glaze_family": self.glaze_family,
            "calibrated_score": round(self.calibrated_score, 8),
            "urgency_decay_boost": round(self.urgency_boost, 8),
            "rank_score": round(self.rank_score, 8),
            "countdown_hours": round(self.countdown_hours, 4),
            "window_status": self.window_status,
            "unseal_start_utc": self.unseal_start_utc,
            "unseal_end_utc": self.unseal_end_utc,
        }


@dataclass(frozen=True)
class SeatVerdict:
    """System adjudication for one position (席位) of the old final slate."""

    position: int
    old_studio_id: str | None
    studio_id: str | None
    action: str
    reason_code: str
    primary_craft: str | None = None
    glaze_family: str | None = None
    requires_rerank: bool = False
    changed: bool = False
    segment_id: str | None = None
    blocked_backup_studio_id: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "old_studio_id": self.old_studio_id,
            "studio_id": self.studio_id,
            "action": self.action,
            "reason_code": self.reason_code,
            "primary_craft": self.primary_craft,
            "glaze_family": self.glaze_family,
            "requires_rerank": self.requires_rerank,
            "changed": self.changed,
            "segment_id": self.segment_id,
            "blocked_backup_studio_id": self.blocked_backup_studio_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class RerankSegment:
    """A contiguous local region adjudicated for rearrangement."""

    segment_id: str
    start_position: int
    end_position: int
    seed_positions: tuple[int, ...]
    reason_code: str
    old_studio_ids: tuple[str, ...]
    new_studio_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "start_position": self.start_position,
            "end_position": self.end_position,
            "positions": list(range(self.start_position, self.end_position + 1)),
            "seed_positions": list(self.seed_positions),
            "reason_code": self.reason_code,
            "old_studio_ids": list(self.old_studio_ids),
            "new_studio_ids": list(self.new_studio_ids),
        }


@dataclass(frozen=True)
class WithdrawnSeat:
    """An old slot removed because its session is closed or no longer bookable."""

    position: int
    studio_id: str
    reason_code: str
    closure: ClosureEvent | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "studio_id": self.studio_id,
            "reason_code": self.reason_code,
            "closure": self.closure.to_dict() if self.closure is not None else None,
        }


@dataclass(frozen=True)
class Adjudication:
    """Pure seat-adjudication output for a continuation plan."""

    strategy: str
    verdicts: tuple[SeatVerdict, ...]
    segments: tuple[RerankSegment, ...]
    withdrawn: tuple[WithdrawnSeat, ...]
    final_result: FiringWindowRerankResult
    kept_positions: tuple[int, ...] = ()
    filled_positions: tuple[int, ...] = ()
    reranked_positions: tuple[int, ...] = ()
    preserved_positions: tuple[int, ...] = ()
    unfilled_positions: tuple[int, ...] = ()
    adjacent_craft_collisions: int = 0
    adjacent_glaze_collisions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "seat_count": len(self.verdicts),
            "kept_positions": list(self.kept_positions),
            "filled_positions": list(self.filled_positions),
            "reranked_positions": list(self.reranked_positions),
            "preserved_positions": list(self.preserved_positions),
            "unfilled_positions": list(self.unfilled_positions),
            "adjacent_craft_collisions": self.adjacent_craft_collisions,
            "adjacent_glaze_collisions": self.adjacent_glaze_collisions,
            "withdrawn": [item.to_dict() for item in self.withdrawn],
            "segments": [seg.to_dict() for seg in self.segments],
            "seat_decisions": [v.to_dict() for v in self.verdicts],
        }


@dataclass
class ContinuationPlan:
    """Everything computed under one policy epoch before the atomic commit."""

    request: ContinuationRequest
    session_id: str
    visitor_id: str
    base_slate_id: str
    base_revision: int | None
    policy_version: int
    config_hash: str
    reference_utc_iso: str
    fingerprint: str
    idempotency_key: str
    adjudication: Adjudication
    rejected_summary: dict[str, int] = field(default_factory=dict)
    cache_hits: dict[str, bool] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)

    @property
    def final_result(self) -> FiringWindowRerankResult:
        return self.adjudication.final_result


@dataclass(frozen=True)
class CommitOutcome:
    """Result of the atomic continuation commit (new slate or idempotent replay)."""

    committed: bool
    replay: bool
    slate_id: str
    revision: int
    idempotency_key: str
    response: dict[str, Any]


def canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def compute_request_fingerprint(descriptor: dict[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint of the semantic continuation conditions."""
    return hashlib.sha256(canonical_json_bytes(descriptor)).hexdigest()


def normalize_strategy(raw: Any) -> str:
    if raw is None or raw == "":
        return STRATEGY_ADAPTIVE
    if not isinstance(raw, str):
        raise SlateContinuationError(
            "INVALID_CONTINUATION_STRATEGY",
            "strategy must be one of 'adaptive', 'in_place', or 'full_rerank'",
        )
    key = raw.strip().lower().replace("_", "-")
    canonical = STRATEGY_ALIASES.get(key) or STRATEGY_ALIASES.get(raw.strip().lower())
    if canonical not in STRATEGY_ALIASES.values():
        raise SlateContinuationError(
            "INVALID_CONTINUATION_STRATEGY",
            f"Unsupported continuation strategy '{raw}'; expected adaptive/in_place/full_rerank",
        )
    return canonical


def _closure_id_from_dict(item: dict[str, Any]) -> str | None:
    for key in (
        "studio_id",
        "studioId",
        "studio",
        "session_slot_id",
        "slot_id",
        "candidate_id",
        "session_id",
    ):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def parse_closure_events(raw: Any) -> tuple[ClosureEvent, ...]:
    """Parse closure events from several accepted payload shapes."""
    events: list[ClosureEvent] = []
    seen: set[str] = set()

    def add(studio_id: str, reason: str | None, closed_at: Any, note: Any) -> None:
        sid = str(studio_id).strip()
        if not sid or sid in seen:
            return
        seen.add(sid)
        events.append(
            ClosureEvent(
                studio_id=sid,
                reason_code=str(reason or "TEMPORARY_KILN_CLOSURE"),
                closed_at_utc=str(closed_at) if closed_at else None,
                note=str(note) if note else None,
            )
        )

    if raw is None:
        return ()
    if isinstance(raw, ClosureEvent):
        return (raw,)
    if isinstance(raw, str):
        add(raw, None, None, None)
        return tuple(events)
    if not isinstance(raw, Sequence) or isinstance(raw, (bytes, dict)):
        raise SlateContinuationError(
            "INVALID_CLOSURE_EVENTS",
            "closure_events must be a list of studio ids or closure event objects",
        )
    for item in raw:
        if isinstance(item, ClosureEvent):
            if item.studio_id not in seen:
                seen.add(item.studio_id)
                events.append(item)
        elif isinstance(item, str):
            add(item, None, None, None)
        elif isinstance(item, dict):
            sid = _closure_id_from_dict(item)
            if sid is None:
                raise SlateContinuationError(
                    "INVALID_CLOSURE_EVENT",
                    f"Closure event missing studio/session identifier: {item}",
                )
            reason = item.get("reason_code") or item.get("reason") or item.get("code")
            closed_at = item.get("closed_at_utc") or item.get("closed_at") or item.get("at_utc") or item.get("at")
            add(sid, reason, closed_at, item.get("note"))
        else:
            raise SlateContinuationError(
                "INVALID_CLOSURE_EVENT",
                "Each closure event must be a string id or an object",
            )
    return tuple(events)


def extract_closure_events(body: dict[str, Any]) -> tuple[ClosureEvent, ...]:
    """Collect closures from every supported request field, including studio markers."""
    nested = body.get("continuation") if isinstance(body.get("continuation"), dict) else {}
    raw_lists: list[Any] = []
    for key in (
        "closure_events",
        "closures",
        "kiln_closures",
        "closed_sessions",
        "closure_studio_ids",
        "closed_studio_ids",
    ):
        if key in body and body[key] is not None:
            raw_lists.append(body[key])
        if key in nested and nested[key] is not None:
            raw_lists.append(nested[key])

    events: list[ClosureEvent] = []
    seen: set[str] = set()
    for raw in raw_lists:
        for event in parse_closure_events(raw):
            if event.studio_id not in seen:
                seen.add(event.studio_id)
                events.append(event)

    # Closure markers embedded on studio records (e.g. {"studio_id": ..., "kiln_closed": true}).
    studios = body.get("studios")
    if isinstance(studios, list):
        for item in studios:
            if not isinstance(item, dict):
                continue
            marked = (
                item.get("kiln_closed") is True
                or item.get("closed") is True
                or item.get("temporarily_closed") is True
                or isinstance(item.get("closure"), dict)
                or str(item.get("status") or "").strip().lower()
                in {"closed", "kiln_closed", "temporary_closure", "temp_closure", "封窑"}
            )
            if marked:
                sid = str(item.get("studio_id") or "").strip()
                if sid and sid not in seen:
                    seen.add(sid)
                    closure_obj = item.get("closure") if isinstance(item.get("closure"), dict) else {}
                    events.append(
                        ClosureEvent(
                            studio_id=sid,
                            reason_code=str(
                                closure_obj.get("reason_code")
                                or closure_obj.get("reason")
                                or "TEMPORARY_KILN_CLOSURE"
                            ),
                            closed_at_utc=str(closure_obj.get("closed_at_utc") or "") or None,
                            note=str(closure_obj.get("note")) if closure_obj.get("note") else None,
                        )
                    )
    return tuple(events)


def _first_present(body: dict[str, Any], keys: Sequence[str]) -> Any:
    nested = body.get("continuation") if isinstance(body.get("continuation"), dict) else {}
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
        if key in nested and nested[key] is not None:
            return nested[key]
    return None


def extract_continuation_options(body: dict[str, Any]) -> dict[str, Any]:
    """Extract continuation keyword options from an HTTP/CLI request body."""
    options: dict[str, Any] = {}
    base_id = _first_present(
        body,
        (
            "base_slate_id",
            "slate_id",
            "parent_slate_id",
            "source_slate_id",
            "from_slate_id",
            "resume_slate_id",
            "continue_slate_id",
            "continuation_slate_id",
            "original_slate_id",
            "prev_slate_id",
            "previous_slate_id",
            "root_slate_id",
            "baseSlateId",
            "parentSlateId",
            "sourceSlateId",
        ),
    )
    if base_id is not None:
        options["base_slate_id"] = str(base_id)
    strategy = _first_present(body, ("strategy", "replan_strategy", "mode", "continuation_strategy", "replan_mode"))
    if strategy is not None:
        options["strategy"] = normalize_strategy(strategy)
    key = _first_present(
        body,
        (
            "idempotency_key",
            "idempotency_token",
            "request_id",
            "client_request_id",
            "retry_key",
            "dedup_key",
            "idempotencyKey",
        ),
    )
    if key is not None:
        options["idempotency_key"] = str(key)
    rev = _first_present(
        body,
        (
            "expected_revision",
            "base_revision",
            "expected_slate_revision",
            "expected_pointer_revision",
            "slate_revision",
            "revision",
        ),
    )
    if rev is not None:
        if isinstance(rev, bool) or not isinstance(rev, int):
            raise SlateContinuationError(
                "INVALID_EXPECTED_REVISION", "expected_revision must be an integer"
            )
        options["expected_revision"] = rev
    persist = _first_present(body, ("persist_log", "persist", "archive"))
    if persist is not None:
        options["persist_log"] = bool(persist)
    return options


def has_continuation_intent(body: dict[str, Any]) -> bool:
    """Heuristic used by the existing rank entry to route continuation payloads."""
    if not isinstance(body, dict):
        return False
    if isinstance(body.get("continuation"), dict) and body["continuation"]:
        return True
    marker_keys = (
        "continuation",
        "base_slate_id",
        "slate_id",
        "parent_slate_id",
        "source_slate_id",
        "from_slate_id",
        "resume_slate_id",
        "continue_slate_id",
        "continuation_slate_id",
        "original_slate_id",
        "prev_slate_id",
        "previous_slate_id",
        "closure_events",
        "closures",
        "kiln_closures",
        "closed_sessions",
        "closed_studio_ids",
        "closure_studio_ids",
        "idempotency_key",
        "expected_revision",
        "slate_revision",
        "strategy",
        "replan_strategy",
        "resume",
        "continue_from",
    )
    for key in marker_keys:
        if key in body and body[key] not in (None, "", [], {}):
            return True
    if body.get("continue") is True or body.get("resume") is True:
        return True
    return False
