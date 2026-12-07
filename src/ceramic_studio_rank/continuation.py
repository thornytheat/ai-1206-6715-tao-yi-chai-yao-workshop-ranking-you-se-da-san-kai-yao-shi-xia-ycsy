"""Top-level alias for the slate continuation (续用终排单) capability."""

from ceramic_studio_rank.slate_continuation import (
    SlateContinuationService,
    SlateConflictError,
    SlateContinuationError,
    ContinuationPlan,
    ContinuationRequest,
    STRATEGY_ADAPTIVE,
    STRATEGY_IN_PLACE,
    STRATEGY_FULL_RERANK,
    extract_closure_events,
    extract_continuation_options,
)

SlateContinueService = SlateContinuationService
ContinuationService = SlateContinuationService

__all__ = [
    "ContinuationService",
    "SlateContinueService",
    "SlateContinuationService",
    "SlateContinuationError",
    "SlateConflictError",
    "ContinuationRequest",
    "ContinuationPlan",
    "extract_closure_events",
    "extract_continuation_options",
    "STRATEGY_ADAPTIVE",
    "STRATEGY_IN_PLACE",
    "STRATEGY_FULL_RERANK",
]
