"""Ceramic studio wood-kiln fine ranking, glaze diversity mixing, and unsealing urgency reranking."""

from ceramic_studio_rank.core.pottery_wal_store import (
    PolicyEpochBus,
    PotteryWalStore,
    StaleVersionError,
    StoragePersistenceError,
    canonical_config_hash,
)

__version__ = "0.1.0"

__all__ = [
    "PolicyEpochBus",
    "PotteryWalStore",
    "StaleVersionError",
    "StoragePersistenceError",
    "canonical_config_hash",
    "SlateContinuationService",
    "SlateConflictError",
    "SlateContinuationError",
    "__version__",
]


def __getattr__(name: str):
    if name in {
        "SlateContinuationService",
        "SlateContinueService",
        "SlateResumeService",
        "SlateReplanService",
        "SlateConflictError",
        "StaleSlateVersionError",
        "SlateVersionConflictError",
        "SlateContinuationError",
        "ContinuationRequest",
        "ContinuationPlan",
    }:
        from ceramic_studio_rank.slate_continuation import (
            ContinuationPlan,
            ContinuationRequest,
            SlateConflictError,
            SlateContinuationError,
            SlateContinuationService,
            SlateContinueService,
            SlateReplanService,
            SlateResumeService,
            SlateVersionConflictError,
            StaleSlateVersionError,
        )

        return {
            "SlateContinuationService": SlateContinuationService,
            "SlateContinueService": SlateContinueService,
            "SlateResumeService": SlateResumeService,
            "SlateReplanService": SlateReplanService,
            "SlateConflictError": SlateConflictError,
            "StaleSlateVersionError": StaleSlateVersionError,
            "SlateVersionConflictError": SlateVersionConflictError,
            "SlateContinuationError": SlateContinuationError,
            "ContinuationRequest": ContinuationRequest,
            "ContinuationPlan": ContinuationPlan,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
