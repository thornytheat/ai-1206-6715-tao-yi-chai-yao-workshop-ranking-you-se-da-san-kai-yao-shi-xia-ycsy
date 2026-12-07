"""Slate continuation (终排单续用) after temporary kiln closures.

Public entry point: :class:`SlateContinuationService.continue_slate`.
The package also exports the adjudication contracts and error types used by
the HTTP/CLI layers and downstream tests.
"""

from ceramic_studio_rank.slate_continuation.contracts import (
    ACTION_IN_PLACE_FILL,
    ACTION_KEEP,
    ACTION_SEGMENT_RERANK,
    ACTION_UNFILLED,
    Adjudication,
    BackupOption,
    ClosureEvent,
    CommitOutcome,
    ContinuationPlan,
    ContinuationRequest,
    IdempotencyKeyMismatchError,
    OldSeatView,
    RerankSegment,
    SeatVerdict,
    SlateConflictError,
    SlateContinuationError,
    SlateVersionConflictError,
    StaleContinuationError,
    StaleSlateVersionError,
    STRATEGY_ADAPTIVE,
    STRATEGY_FULL_RERANK,
    STRATEGY_IN_PLACE,
    compute_request_fingerprint,
    extract_closure_events,
    extract_continuation_options,
    has_continuation_intent,
    normalize_strategy,
    parse_closure_events,
)
from ceramic_studio_rank.slate_continuation.repository import (
    SlateContinuationRepository,
    new_slate_id,
    utc_now_iso,
)
from ceramic_studio_rank.slate_continuation.seat_adjudicator import (
    SEAT_CRAFT_AFFINITY_WEIGHT,
    adjudicate_repair,
    build_full_rerank_adjudication,
)
from ceramic_studio_rank.slate_continuation.service import SlateContinuationService

# Common alternative class names used by callers describing the same flow.
SlateResumeService = SlateContinuationService
SlateReplanService = SlateContinuationService
SlateContinueService = SlateContinuationService

__all__ = [
    "SlateContinuationService",
    "SlateResumeService",
    "SlateReplanService",
    "SlateContinueService",
    "SlateContinuationRepository",
    "SlateContinuationError",
    "SlateConflictError",
    "StaleSlateVersionError",
    "SlateVersionConflictError",
    "StaleContinuationError",
    "IdempotencyKeyMismatchError",
    "ContinuationRequest",
    "ContinuationPlan",
    "CommitOutcome",
    "ClosureEvent",
    "OldSeatView",
    "BackupOption",
    "SeatVerdict",
    "RerankSegment",
    "Adjudication",
    "STRATEGY_ADAPTIVE",
    "STRATEGY_IN_PLACE",
    "STRATEGY_FULL_RERANK",
    "ACTION_KEEP",
    "ACTION_IN_PLACE_FILL",
    "ACTION_SEGMENT_RERANK",
    "ACTION_UNFILLED",
    "adjudicate_repair",
    "build_full_rerank_adjudication",
    "parse_closure_events",
    "extract_closure_events",
    "extract_continuation_options",
    "has_continuation_intent",
    "normalize_strategy",
    "compute_request_fingerprint",
    "new_slate_id",
    "utc_now_iso",
    "SEAT_CRAFT_AFFINITY_WEIGHT",
]
