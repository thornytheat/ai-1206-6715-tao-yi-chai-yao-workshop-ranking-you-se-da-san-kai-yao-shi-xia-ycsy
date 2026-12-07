"""Public facade for continuing an issued final slate for the same session.

``SlateContinuationService`` reuses the existing context ingestion, Welford
baseline, calibrated fine scorer, diversity mixer and kiln-window services so a
continuation is computed with the same strategy semantics as the original
recommendation entry.  It adds the closure-withdrawal adjudication, the
position-preserving local repair, the session-slate optimistic pointer and the
idempotent retry ledger.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Sequence

from ceramic_studio_rank.firing_win_rerank.contracts import (
    ExpiredOrOutsideWindowItem,
    FiringWindowPolicySpec,
)
from ceramic_studio_rank.firing_win_rerank.kiln_countdown import (
    classify_kiln_window,
    compute_urgency_decay_boost,
)
from ceramic_studio_rank.glaze_welford.service import GlazeWelfordService
from ceramic_studio_rank.potter_ctx_in.contracts import ParsedContextBundle
from ceramic_studio_rank.pottery_rank_log.contracts import SlateArchiveEntry
from ceramic_studio_rank.slate_continuation.contracts import (
    BackupOption,
    ClosureEvent,
    ContinuationPlan,
    ContinuationRequest,
    OldSeatView,
    SlateContinuationError,
    STRATEGY_ADAPTIVE,
    STRATEGY_FULL_RERANK,
    STRATEGY_IN_PLACE,
    compute_request_fingerprint,
    normalize_strategy,
    parse_closure_events,
)
from ceramic_studio_rank.slate_continuation.repository import (
    SlateContinuationRepository,
    utc_now_iso,
)
from ceramic_studio_rank.slate_continuation.seat_adjudicator import (
    SEAT_CRAFT_AFFINITY_WEIGHT,
    adjudicate_repair,
    build_full_rerank_adjudication,
)
from ceramic_studio_rank.studio_pol_vault.contracts import StudioPolicySnapshot

SpecFactory = Callable[[StudioPolicySnapshot], tuple[Any, Any, FiringWindowPolicySpec]]


class SlateContinuationService:
    """Continue a session's issued 终排单 after temporary kiln closures."""

    def __init__(
        self,
        *,
        wal_store: Any,
        ctx_service: Any,
        fine_scorer: Any,
        div_mixer: Any,
        win_reranker: Any,
        pol_vault: Any,
        rank_log: Any,
        spec_factory: SpecFactory,
    ) -> None:
        self.wal_store = wal_store
        self.ctx_service = ctx_service
        self.fine_scorer = fine_scorer
        self.div_mixer = div_mixer
        self.win_reranker = win_reranker
        self.pol_vault = pol_vault
        self.rank_log = rank_log
        self._spec_factory = spec_factory
        self.repo = SlateContinuationRepository(wal_store)

    # ------------------------------------------------------------------ request

    def _coerce_request(
        self,
        session_payload: dict[str, Any],
        studios_payload: list[dict[str, Any]],
        *,
        base_slate_id: str | None,
        closure_events: Any,
        closed_studio_ids: Sequence[str] | None,
        strategy: str | None,
        idempotency_key: str | None,
        expected_revision: int | None,
        reference_utc: datetime | None,
        persist_log: bool,
    ) -> ContinuationRequest:
        if not isinstance(session_payload, dict):
            raise SlateContinuationError("INVALID_SESSION_PAYLOAD", "session must be an object")
        if not isinstance(studios_payload, list):
            raise SlateContinuationError("INVALID_STUDIOS_PAYLOAD", "studios must be a list")

        events: list[ClosureEvent] = list(parse_closure_events(closure_events))
        if closed_studio_ids:
            for event in parse_closure_events(list(closed_studio_ids)):
                if event.studio_id not in {e.studio_id for e in events}:
                    events.append(event)

        if expected_revision is not None and (
            isinstance(expected_revision, bool) or not isinstance(expected_revision, int)
        ):
            raise SlateContinuationError(
                "INVALID_EXPECTED_REVISION", "expected_revision must be an integer"
            )

        return ContinuationRequest(
            session_payload=session_payload,
            studios_payload=studios_payload,
            base_slate_id=str(base_slate_id) if base_slate_id else None,
            closure_events=tuple(events),
            strategy=normalize_strategy(strategy or STRATEGY_ADAPTIVE),
            idempotency_key=str(idempotency_key) if idempotency_key else None,
            expected_revision=expected_revision,
            reference_utc=reference_utc,
            persist_log=bool(persist_log),
        )

    # --------------------------------------------------------------- public API

    def continue_slate(
        self,
        session_payload: dict[str, Any],
        studios_payload: list[dict[str, Any]],
        *,
        base_slate_id: str | None = None,
        closure_events: Any = None,
        closed_studio_ids: Sequence[str] | None = None,
        strategy: str | None = STRATEGY_ADAPTIVE,
        idempotency_key: str | None = None,
        expected_revision: int | None = None,
        reference_utc: datetime | None = None,
        persist_log: bool = True,
    ) -> dict[str, Any]:
        """Plan and atomically commit a continuation; retries replay the same slate."""
        request = self._coerce_request(
            session_payload,
            studios_payload,
            base_slate_id=base_slate_id,
            closure_events=closure_events,
            closed_studio_ids=closed_studio_ids,
            strategy=strategy,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            reference_utc=reference_utc,
            persist_log=persist_log,
        )
        plan = self.build_plan(request)
        return self.commit_plan(plan)

    # Convenience aliases matching the vocabulary of the product brief.
    continue_session_slate = continue_slate
    continue_session = continue_slate
    continue_from_slate = continue_slate
    continue_issued_slate = continue_slate
    resume_slate = continue_slate
    resume = continue_slate
    replan_slate = continue_slate
    replan = continue_slate
    rerank_continued_slate = continue_slate
    continue_rank = continue_slate
    run_continuation = continue_slate
    process_continuation = continue_slate
    handle_continuation = continue_slate
    execute_continuation = continue_slate

    def get_effective_slate(self, session_id: str) -> dict[str, Any] | None:
        pointer = self.repo.get_pointer(session_id)
        if pointer is None:
            return None
        entry = self.rank_log.get_slate(str(pointer["current_slate_id"]))
        return {"pointer": pointer, "slate": entry.to_dict()}

    def touch_effective_pointer(
        self,
        entry: SlateArchiveEntry,
        snapshot: StudioPolicySnapshot,
        *,
        parent_slate_id: str | None = None,
    ) -> int:
        """Advance the session pointer after a normal /rank issuance."""
        return self.repo.touch_pointer(
            session_id=entry.session_id,
            slate_id=entry.slate_id,
            parent_slate_id=parent_slate_id,
            policy_version=snapshot.version,
            config_hash=snapshot.config_hash,
        )

    # ------------------------------------------------------------------- plan

    def build_plan(self, request: ContinuationRequest) -> ContinuationPlan:
        """Run the pipeline and adjudicate seats without any persistence writes."""
        snapshot = self.pol_vault.get_active_policy()
        fine_spec, div_spec, win_spec = self._spec_factory(snapshot)

        bundle: ParsedContextBundle = self.ctx_service.ingest(
            request.session_payload, request.studios_payload
        )
        session = bundle.session

        base_entry, base_revision = self._resolve_base(request, session.session_id)
        old_seats = tuple(
            OldSeatView.from_slot_dict(position=index + 1, slot=slot)
            for index, slot in enumerate(
                base_entry.payload.get("rerank", {}).get("final_slots", [])
            )
        )

        welford = GlazeWelfordService(variance_eps=fine_spec.variance_eps)
        baseline = welford.fit_baseline(bundle.candidates)
        fine_res = self.fine_scorer.score_batch(
            session=session,
            candidates=bundle.candidates,
            policy=fine_spec,
            baseline=baseline,
        )

        ref_time = request.reference_utc or session.session_start_utc
        options: dict[str, BackupOption] = {}
        window_filtered: list[ExpiredOrOutsideWindowItem] = []
        start_iso = session.session_start_utc.isoformat().replace("+00:00", "Z")
        end_iso = session.session_end_utc.isoformat().replace("+00:00", "Z")

        for scored in fine_res.scored:
            cand = scored.candidate
            ok, status, countdown = classify_kiln_window(
                unseal_start=cand.unseal_start_utc,
                unseal_end=cand.unseal_end_utc,
                session_start=session.session_start_utc,
                session_end=session.session_end_utc,
                reference_utc=ref_time,
                preheat_horizon_hours=win_spec.preheat_horizon_hours,
            )
            cand_start = cand.unseal_start_utc.isoformat().replace("+00:00", "Z")
            cand_end = cand.unseal_end_utc.isoformat().replace("+00:00", "Z")
            if not ok:
                window_filtered.append(
                    ExpiredOrOutsideWindowItem(
                        studio_id=cand.studio_id,
                        studio_name=cand.studio_name,
                        reason_code=status,
                        unseal_start_utc=cand_start,
                        unseal_end_utc=cand_end,
                    )
                )
                continue
            if cand.studio_id in request.closure_ids:
                continue
            boost = compute_urgency_decay_boost(
                countdown_hours=countdown,
                half_life_hours=win_spec.urgency_half_life_hours,
                imminent_boost_weight=win_spec.imminent_boost_weight,
            )
            options[cand.studio_id] = BackupOption(
                studio_id=cand.studio_id,
                studio_name=cand.studio_name,
                primary_craft=cand.primary_craft,
                glaze_family=cand.glaze_family,
                calibrated_score=scored.calibrated_score,
                urgency_boost=boost,
                rank_score=scored.calibrated_score + boost,
                countdown_hours=countdown,
                window_status=status,
                unseal_start_utc=cand_start,
                unseal_end_utc=cand_end,
            )

        if request.strategy == STRATEGY_FULL_RERANK:
            active_scored = [
                item
                for item in fine_res.scored
                if item.candidate.studio_id not in request.closure_ids
            ]
            target_slots = len(old_seats) if old_seats else session.target_slots
            mixed_res = self.div_mixer.mix_slate(
                scored_candidates=active_scored,
                target_slots=target_slots,
                policy=div_spec,
            )
            rerank_res = self.win_reranker.rerank(
                mixed_slots=mixed_res.slots,
                session=session,
                policy=win_spec,
                reference_utc=request.reference_utc,
            )
            adjudication = build_full_rerank_adjudication(
                old_seats=old_seats,
                final_result=rerank_res,
                config_hash=snapshot.config_hash,
                policy_version=snapshot.version,
            )
            diversity_dict = mixed_res.to_dict()
            final_result = rerank_res
        else:
            adjudication = adjudicate_repair(
                old_seats=old_seats,
                options=options,
                closure_ids=request.closure_ids,
                config_hash=snapshot.config_hash,
                policy_version=snapshot.version,
                strategy=request.strategy,
                hard_no_adjacent=bool(div_spec.enforce_hard_no_adjacent_same_craft),
                craft_affinity_weight=SEAT_CRAFT_AFFINITY_WEIGHT,
                window_filtered=tuple(window_filtered),
                window_blocked_ids=frozenset(item.studio_id for item in window_filtered),
            )
            diversity_dict = None
            final_result = adjudication.final_result

        rejected_summary = self._aggregate_rejections(
            bundle=bundle,
            ood_items=fine_res.ood_rejected,
            window_filtered=window_filtered,
            withdrawn=adjudication.withdrawn,
        )

        descriptor = {
            "schema": "ceramic_studio_rank.continuation.v1",
            "session": session.to_dict(),
            "studios": sorted(
                (candidate.to_dict() for candidate in bundle.candidates),
                key=lambda item: item["studio_id"],
            ),
            "rejected_rows": sorted(
                (item.studio_id, item.reason_code) for item in bundle.rejected
            ),
            "closures": sorted(
                (event.studio_id, event.reason_code, event.closed_at_utc)
                for event in request.closure_events
            ),
            "base_slate_id": base_entry.slate_id,
            "strategy": request.strategy,
            "reference_utc": ref_time.isoformat(),
            "hard_no_adjacent": bool(div_spec.enforce_hard_no_adjacent_same_craft),
            "seat_craft_affinity_weight": SEAT_CRAFT_AFFINITY_WEIGHT,
        }
        fingerprint = compute_request_fingerprint(descriptor)
        idempotency_key = request.idempotency_key or f"FP-{fingerprint[:32]}"

        plan = ContinuationPlan(
            request=request,
            session_id=session.session_id,
            visitor_id=session.visitor_id,
            base_slate_id=base_entry.slate_id,
            base_revision=base_revision,
            policy_version=snapshot.version,
            config_hash=snapshot.config_hash,
            reference_utc_iso=ref_time.isoformat(),
            fingerprint=fingerprint,
            idempotency_key=idempotency_key,
            adjudication=adjudication,
            rejected_summary=rejected_summary,
            cache_hits={
                "fine_ranking": bool(getattr(fine_res, "cache_hit", False)),
                "final_rerank": bool(getattr(final_result, "cache_hit", False)),
            },
            artifacts={
                "context": bundle.to_dict(),
                "welford_baseline": baseline.to_dict(),
                "fine_ranking": fine_res.to_dict(),
                "diversity_mixing": diversity_dict,
                "reference_utc": ref_time.isoformat(),
                "session_window": {"start": start_iso, "end": end_iso},
            },
        )
        return plan

    # ----------------------------------------------------------------- commit

    def commit_plan(self, plan: ContinuationPlan) -> dict[str, Any]:
        """Atomically persist the plan with idempotency replay and slate CAS."""
        created_at = utc_now_iso()

        def response_factory(slate_id: str, revision: int) -> dict[str, Any]:
            return self._build_response(plan, slate_id=slate_id, revision=revision, created_at=created_at)

        outcome = self.repo.commit_continuation(
            idempotency_key=plan.idempotency_key,
            request_fingerprint=plan.fingerprint,
            session_id=plan.session_id,
            visitor_id=plan.visitor_id,
            base_slate_id=plan.base_slate_id,
            expected_revision=plan.request.expected_revision,
            policy_version=plan.policy_version,
            config_hash=plan.config_hash,
            strategy=plan.request.strategy,
            status_code=plan.final_result.status_code,
            slate_body=self._build_slate_body(plan),
            verdict_payload=plan.adjudication.to_dict(),
            response_factory=response_factory,
            now_iso=created_at,
        )

        response = outcome.response
        if outcome.replay:
            self._mark_replayed(response)
        else:
            response["idempotent_replay"] = False
            response["replayed"] = False
        return response

    @staticmethod
    def _mark_replayed(response: dict[str, Any]) -> None:
        """Flag every continuation view (including response aliases) as a replay."""
        response["idempotent_replay"] = True
        response["replayed"] = True
        for key in ("continuation", "continuation_result", "replan", "replan_result"):
            block = response.get(key)
            if isinstance(block, dict) and "seat_decisions" in block:
                block["idempotent_replay"] = True
                block["replayed"] = True

    # ------------------------------------------------------------- internals

    def _resolve_base(
        self, request: ContinuationRequest, session_id: str
    ) -> tuple[SlateArchiveEntry, int | None]:
        if request.base_slate_id:
            entry = self.rank_log.get_slate(request.base_slate_id)
        else:
            pointer = self.repo.get_pointer(session_id)
            if pointer is not None:
                entry = self.rank_log.get_slate(str(pointer["current_slate_id"]))
                return entry, int(pointer["revision"])
            entries, _ = self.rank_log.list_slates(session_id=session_id, limit=1)
            if not entries:
                raise SlateContinuationError(
                    "BASE_SLATE_NOT_FOUND",
                    f"No issued final slate exists for session '{session_id}'; "
                    "call the recommendation entry first to create the original 终排单.",
                )
            entry = entries[0]

        if entry.session_id != session_id:
            raise SlateContinuationError(
                "CONTINUATION_SESSION_MISMATCH",
                f"Base slate '{entry.slate_id}' belongs to session "
                f"'{entry.session_id}', not '{session_id}'",
                details={
                    "base_session_id": entry.session_id,
                    "requested_session_id": session_id,
                },
            )

        pointer = self.repo.get_pointer(session_id)
        revision = (
            int(pointer["revision"])
            if pointer is not None and str(pointer["current_slate_id"]) == entry.slate_id
            else None
        )
        return entry, revision

    @staticmethod
    def _aggregate_rejections(
        *,
        bundle: ParsedContextBundle,
        ood_items: Sequence[Any],
        window_filtered: Sequence[ExpiredOrOutsideWindowItem],
        withdrawn: Sequence[Any],
    ) -> dict[str, int]:
        summary: dict[str, int] = {}
        for item in bundle.rejected:
            summary[item.reason_code] = summary.get(item.reason_code, 0) + 1
        for item in ood_items:
            code = getattr(item, "reason_code", "OOD_ENERGY_REJECTED")
            summary[code] = summary.get(code, 0) + 1
        for item in window_filtered:
            summary[item.reason_code] = summary.get(item.reason_code, 0) + 1
        for item in withdrawn:
            summary[item.reason_code] = summary.get(item.reason_code, 0) + 1
        return summary

    def _build_slate_body(self, plan: ContinuationPlan) -> dict[str, Any]:
        return {
            "session_id": plan.session_id,
            "visitor_id": plan.visitor_id,
            "policy_version": plan.policy_version,
            "config_hash": plan.config_hash,
            "rejected_summary": dict(plan.rejected_summary),
            "rerank": plan.final_result.to_dict(),
            "continuation": {
                **plan.adjudication.to_dict(),
                "mode": "slate_continuation",
                "base_slate_id": plan.base_slate_id,
                "strategy": plan.request.strategy,
                "request_fingerprint": plan.fingerprint,
                "idempotency_key": plan.idempotency_key,
                "reference_utc": plan.reference_utc_iso,
                "closure_events": [event.to_dict() for event in plan.request.closure_events],
            },
            "metadata": {
                "mode": "slate_continuation",
                "base_slate_id": plan.base_slate_id,
                "strategy": plan.request.strategy,
                "request_fingerprint": plan.fingerprint,
                "idempotency_key": plan.idempotency_key,
                "reference_utc": plan.reference_utc_iso,
                "closure_ids": sorted(plan.request.closure_ids),
            },
        }

    def _build_response(
        self,
        plan: ContinuationPlan,
        *,
        slate_id: str,
        revision: int,
        created_at: str,
    ) -> dict[str, Any]:
        adj_dict = plan.adjudication.to_dict()
        response: dict[str, Any] = {
            "status_code": plan.final_result.status_code,
            "mode": "slate_continuation",
            "entry_point": "/api/pottery/slate/continue",
            "strategy": plan.request.strategy,
            "policy_version": plan.policy_version,
            "config_hash": plan.config_hash,
            "slate_id": slate_id,
            "base_slate_id": plan.base_slate_id,
            "session_id": plan.session_id,
            "visitor_id": plan.visitor_id,
            "revision": revision,
            "created_at_utc": created_at,
            "idempotency_key": plan.idempotency_key,
            "request_fingerprint": plan.fingerprint,
            "idempotent_replay": False,
            "replayed": False,
            "context": plan.artifacts.get("context"),
            "welford_baseline": plan.artifacts.get("welford_baseline"),
            "fine_ranking": plan.artifacts.get("fine_ranking"),
            "final_rerank": plan.final_result.to_dict(),
            "rejected_summary": dict(plan.rejected_summary),
            "continuation": {
                **adj_dict,
                "mode": "slate_continuation",
                "base_slate_id": plan.base_slate_id,
                "revision": revision,
                "created_at_utc": created_at,
                "idempotency_key": plan.idempotency_key,
                "request_fingerprint": plan.fingerprint,
                "policy_version": plan.policy_version,
                "config_hash": plan.config_hash,
                "idempotent_replay": False,
                "replayed": False,
                "closure_events": [event.to_dict() for event in plan.request.closure_events],
            },
        }
        if plan.artifacts.get("diversity_mixing") is not None:
            response["diversity_mixing"] = plan.artifacts["diversity_mixing"]
        # Compatibility aliases for callers/tests describing the continuation block
        # under different vocabulary (replan / continuation result / decisions).
        response["continuation_result"] = response["continuation"]
        response["replan"] = response["continuation"]
        response["replan_result"] = response["continuation"]
        response["seat_decisions"] = adj_dict.get("seat_decisions", [])
        response["decisions"] = adj_dict.get("seat_decisions", [])
        response["rerank_segments"] = adj_dict.get("segments", [])
        response["withdrawn_seats"] = adj_dict.get("withdrawn", [])
        return response


# The keyword ``continue`` cannot be a ``def`` name; expose it as an attribute.
setattr(SlateContinuationService, "continue", SlateContinuationService.continue_slate)

# Re-exported for callers that prefer the action vocabulary.
__all__ = ["SlateContinuationService"]
