"""Alias module naming the continuation entry as ``slate_continue``."""

from ceramic_studio_rank.slate_continuation import (
    SlateContinueService,
    SlateContinuationService,
    SlateConflictError,
    SlateContinuationError,
    ContinuationRequest,
    ContinuationPlan,
    STRATEGY_ADAPTIVE,
    STRATEGY_IN_PLACE,
    STRATEGY_FULL_RERANK,
    extract_closure_events,
    extract_continuation_options,
)

__all__ = [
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
