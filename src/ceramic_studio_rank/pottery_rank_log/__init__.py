"""Config-hash-bound ceramic studio final slate audit archive and atomic JSON exporter."""

from ceramic_studio_rank.pottery_rank_log.contracts import (
    AuditExportSummary,
    RankLogError,
    SlateArchiveEntry,
)
from ceramic_studio_rank.pottery_rank_log.service import PotteryRankLogService

__all__ = [
    "AuditExportSummary",
    "PotteryRankLogService",
    "RankLogError",
    "SlateArchiveEntry",
    # Continuation (终排单续用/封窑重排) API is re-exported lazily to avoid
    # import cycles between the archive and continuation subsystems.
    "SlateContinuationService",
    "SlateContinueService",
    "SlateConflictError",
    "StaleSlateVersionError",
    "SlateVersionConflictError",
    "SlateContinuationError",
    "ContinuationRequest",
    "ContinuationPlan",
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
        "StaleContinuationError",
        "SlateContinuationError",
        "IdempotencyKeyMismatchError",
        "ContinuationRequest",
        "ContinuationPlan",
        "ClosureEvent",
        "SeatVerdict",
        "Adjudication",
    }:
        from ceramic_studio_rank.slate_continuation import (
            Adjudication,
            ClosureEvent,
            ContinuationPlan,
            ContinuationRequest,
            IdempotencyKeyMismatchError,
            SeatVerdict,
            SlateConflictError,
            SlateContinuationError,
            SlateContinuationService,
            SlateContinueService,
            SlateReplanService,
            SlateResumeService,
            SlateVersionConflictError,
            StaleContinuationError,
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
            "StaleContinuationError": StaleContinuationError,
            "SlateContinuationError": SlateContinuationError,
            "IdempotencyKeyMismatchError": IdempotencyKeyMismatchError,
            "ContinuationRequest": ContinuationRequest,
            "ContinuationPlan": ContinuationPlan,
            "ClosureEvent": ClosureEvent,
            "SeatVerdict": SeatVerdict,
            "Adjudication": Adjudication,
        }[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
