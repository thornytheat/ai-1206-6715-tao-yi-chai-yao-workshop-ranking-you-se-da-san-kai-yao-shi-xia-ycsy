"""Seat adjudication for continuing an issued final slate after kiln closures.

The adjudicator implements the three behaviors described by the product contract:

* ``in_place`` -- naive 原位补缺: each withdrawn seat takes the best matching
  remaining backup at the same position.  It preserves every noted position but
  can emit adjacent same-craft 连屏 when the backup technique matches a neighbor.
* ``adaptive`` (default) -- the system rules per seat: still-bookable old slots
  are kept at their positions (so visitor-noted ranks and imminent kiln openings
  are not pushed back); vacant seats are filled in place only when the replacement
  is adjacency-safe; seats where an in-place fill would cause 连屏 are grouped into
  contiguous local rerank segments and solved with boundary-constrained ordering.
* ``full_rerank`` is assembled by the service through the existing pipeline; this
  module only packages its result into the same adjudication shape.

All functions are deterministic and side-effect free so they can be unit tested
directly and replayed under an old policy epoch before the atomic commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ceramic_studio_rank.firing_win_rerank.contracts import (
    ExpiredOrOutsideWindowItem,
    FiringWindowRerankResult,
    KilnUrgencySlot,
)
from ceramic_studio_rank.slate_continuation.contracts import (
    ACTION_IN_PLACE_FILL,
    ACTION_KEEP,
    ACTION_SEGMENT_RERANK,
    ACTION_UNFILLED,
    Adjudication,
    BackupOption,
    OldSeatView,
    REASON_ADJACENCY_SAFE,
    REASON_CLOSURE_WITHDRAWN,
    REASON_COLLISION_AVOIDED,
    REASON_NO_BACKUP,
    REASON_SEGMENT_REPLAN,
    REASON_STILL_BOOKABLE,
    REASON_UNAVAILABLE,
    REASON_WINDOW_CLOSED,
    RerankSegment,
    SeatVerdict,
    STRATEGY_ADAPTIVE,
    STRATEGY_IN_PLACE,
    WithdrawnSeat,
)

#: Small continuity preference for a backup carrying the vacated seat's craft.
SEAT_CRAFT_AFFINITY_WEIGHT = 0.05
#: Tiny bias keeping an originally-noted studio at its exact position inside a segment.
POSITION_PRESERVE_EPS = 1e-5
#: Backtracking node budget for the boundary-constrained segment search.
SEGMENT_SEARCH_NODE_BUDGET = 20_000


@dataclass(frozen=True)
class _Assignment:
    studio_id: str
    action: str
    reason_code: str
    changed: bool = False
    segment_id: str | None = None
    blocked_backup_studio_id: str | None = None
    detail: str = ""


def _fill_score(option: BackupOption, old_seat: OldSeatView, affinity_weight: float) -> float:
    affinity = affinity_weight if option.primary_craft == old_seat.primary_craft else 0.0
    return option.rank_score + affinity


def _craft_collision_count(crafts: Sequence[str | None]) -> int:
    return sum(1 for i in range(1, len(crafts)) if crafts[i] is not None and crafts[i - 1] == crafts[i])


def _glaze_collision_count(glazes: Sequence[str | None]) -> int:
    return sum(1 for i in range(1, len(glazes)) if glazes[i] is not None and glazes[i - 1] == glazes[i])


def _to_urgency_slot(rank: int, option: BackupOption) -> KilnUrgencySlot:
    return KilnUrgencySlot(
        final_rank=rank,
        studio_id=option.studio_id,
        studio_name=option.studio_name,
        primary_craft=option.primary_craft,
        glaze_family=option.glaze_family,
        base_diversity_score=round(option.calibrated_score, 8),
        urgency_decay_boost=round(option.urgency_boost, 8),
        final_rerank_score=round(option.rank_score, 8),
        countdown_hours=round(option.countdown_hours, 4),
        window_status=option.window_status,
        unseal_start_utc=option.unseal_start_utc,
        unseal_end_utc=option.unseal_end_utc,
    )


def _solve_segment_order(
    *,
    positions: Sequence[int],
    old_studio_by_position: Mapping[int, str],
    pool: Sequence[BackupOption],
    left_boundary_craft: str | None,
    right_boundary_craft: str | None,
    hard_no_adjacent: bool,
) -> tuple[list[BackupOption], bool]:
    """Find a score-ordered collision-free assignment for a local segment.

    Returns ``(ordered_options, feasible_hard)``.  When no hard constraint solution
    exists the search falls back to the highest-score ordering with collisions
    allowed (mirroring the pipeline's relaxed-pool behavior).
    """
    k = len(positions)
    if k == 0 or not pool:
        return [], False

    by_id = {opt.studio_id: opt for opt in pool}

    def position_ordered_candidates(pos_index: int) -> list[BackupOption]:
        position = positions[pos_index]
        original_id = old_studio_by_position.get(position)
        return sorted(
            pool,
            key=lambda opt: (
                -(opt.rank_score + (POSITION_PRESERVE_EPS if opt.studio_id == original_id else 0.0)),
                opt.studio_id,
            ),
        )

    search_state = {"nodes": 0, "truncated": False}

    def dfs(
        pos_index: int,
        chosen_ids: set[str],
        sequence: list[BackupOption],
        prev_craft: str | None,
    ) -> list[BackupOption] | None:
        search_state["nodes"] += 1
        if search_state["nodes"] > SEGMENT_SEARCH_NODE_BUDGET:
            search_state["truncated"] = True
            return None
        if pos_index == k:
            if (
                hard_no_adjacent
                and right_boundary_craft is not None
                and sequence[-1].primary_craft == right_boundary_craft
            ):
                return None
            return list(sequence)

        for opt in position_ordered_candidates(pos_index):
            if opt.studio_id in chosen_ids:
                continue
            if hard_no_adjacent and prev_craft is not None and opt.primary_craft == prev_craft:
                continue
            if (
                hard_no_adjacent
                and pos_index == 0
                and left_boundary_craft is not None
                and opt.primary_craft == left_boundary_craft
            ):
                continue
            chosen_ids.add(opt.studio_id)
            sequence.append(opt)
            found = dfs(pos_index + 1, chosen_ids, sequence, opt.primary_craft)
            if found is not None:
                return found
            sequence.pop()
            chosen_ids.remove(opt.studio_id)
        return None

    if hard_no_adjacent and not search_state["truncated"]:
        solved = dfs(0, set(), [], None)
        if solved is not None:
            return solved, True

    # Relaxed fallback: greedily take the highest-score distinct options in order.
    ranked = sorted(pool, key=lambda opt: (-opt.rank_score, opt.studio_id))
    return list(ranked[:k]), False


def _build_final_result(
    *,
    config_hash: str,
    policy_version: int,
    positions: Sequence[int],
    assignments: Mapping[int, _Assignment],
    options: Mapping[str, BackupOption],
    window_filtered: Sequence[ExpiredOrOutsideWindowItem],
    status_code: str | None = None,
) -> FiringWindowRerankResult:
    ordered_options: list[BackupOption] = []
    for position in positions:
        assignment = assignments.get(position)
        if assignment is None or assignment.studio_id is None:
            continue
        option = options.get(assignment.studio_id)
        if option is None:
            continue
        ordered_options.append(option)

    if not ordered_options:
        return FiringWindowRerankResult(
            config_hash=config_hash,
            policy_version=policy_version,
            status_code=status_code or "EMPTY_CANDIDATE_POOL",
            final_slots=(),
            filtered_out=tuple(window_filtered),
            adjacent_craft_collisions=0,
            cache_hit=False,
        )

    slots = tuple(
        _to_urgency_slot(rank=rank, option=option)
        for rank, option in enumerate(ordered_options, start=1)
    )
    craft_collisions = sum(
        1 for i in range(1, len(slots)) if slots[i].primary_craft == slots[i - 1].primary_craft
    )
    return FiringWindowRerankResult(
        config_hash=config_hash,
        policy_version=policy_version,
        status_code=status_code or "OK",
        final_slots=slots,
        filtered_out=tuple(window_filtered),
        adjacent_craft_collisions=craft_collisions,
        cache_hit=False,
    )


def adjudicate_repair(
    *,
    old_seats: Sequence[OldSeatView],
    options: Mapping[str, BackupOption],
    closure_ids: frozenset[str],
    config_hash: str,
    policy_version: int,
    strategy: str = STRATEGY_ADAPTIVE,
    hard_no_adjacent: bool = True,
    craft_affinity_weight: float = SEAT_CRAFT_AFFINITY_WEIGHT,
    window_filtered: Sequence[ExpiredOrOutsideWindowItem] = (),
    window_blocked_ids: frozenset[str] | None = None,
) -> Adjudication:
    """Adjudicate every old seat and assemble the repaired position-ordered slate."""
    if strategy not in (STRATEGY_ADAPTIVE, STRATEGY_IN_PLACE):
        raise ValueError(f"adjudicate_repair supports adaptive/in_place, got {strategy!r}")

    length = len(old_seats)
    old_by_position = {seat.position: seat for seat in old_seats}
    assignments: dict[int, _Assignment] = {}
    withdrawn: list[WithdrawnSeat] = []
    closure_reason_by_id: dict[str, str] = {}
    window_blocked_ids = window_blocked_ids or frozenset()

    # Phase 1: classify old seats into KEEP vs VACANT.
    vacant_positions: list[int] = []
    for seat in old_seats:
        sid = seat.studio_id
        if sid in closure_ids:
            reason = REASON_CLOSURE_WITHDRAWN
            withdrawn.append(WithdrawnSeat(position=seat.position, studio_id=sid, reason_code=reason))
            closure_reason_by_id[sid] = reason
            vacant_positions.append(seat.position)
            continue
        option = options.get(sid)
        if option is None:
            # Distinguish kiln-window closure from total disappearance.
            reason = REASON_WINDOW_CLOSED if sid in window_blocked_ids else REASON_UNAVAILABLE
            withdrawn.append(
                WithdrawnSeat(position=seat.position, studio_id=sid, reason_code=reason)
            )
            vacant_positions.append(seat.position)
            continue
        assignments[seat.position] = _Assignment(
            studio_id=sid,
            action=ACTION_KEEP,
            reason_code=REASON_STILL_BOOKABLE,
        )

    used_ids = {a.studio_id for a in assignments.values() if a.studio_id}

    if strategy == STRATEGY_IN_PLACE:
        # Naive 原位补缺: best match per vacant seat, no adjacency escalation.
        for position in vacant_positions:
            old_seat = old_by_position[position]
            available = [
                opt
                for opt in options.values()
                if opt.studio_id not in used_ids and opt.studio_id not in closure_ids
            ]
            if not available:
                assignments[position] = _Assignment(
                    studio_id=None,
                    action=ACTION_UNFILLED,
                    reason_code=REASON_NO_BACKUP,
                    detail="No remaining bookable session for this seat",
                )
                continue
            ranked = sorted(
                available,
                key=lambda opt: (
                    -_fill_score(opt, old_seat, craft_affinity_weight),
                    opt.studio_id,
                ),
            )
            chosen = ranked[0]
            used_ids.add(chosen.studio_id)
            assignments[position] = _Assignment(
                studio_id=chosen.studio_id,
                action=ACTION_IN_PLACE_FILL,
                reason_code="BEST_MATCH_IN_PLACE",
            )
        return _build_adjudication(
            strategy=strategy,
            old_seats=old_seats,
            assignments=assignments,
            options=options,
            withdrawn=tuple(withdrawn),
            segments=(),
            config_hash=config_hash,
            policy_version=policy_version,
            window_filtered=window_filtered,
        )

    # Phase 2 (adaptive): adjacency-guarded in-place fill, escalating blocked seats.
    escalated: dict[int, str] = {}
    for position in vacant_positions:
        old_seat = old_by_position[position]
        left_assignment = assignments.get(position - 1)
        right_assignment = assignments.get(position + 1)
        left_option = options.get(left_assignment.studio_id) if left_assignment and left_assignment.studio_id else None
        right_option = options.get(right_assignment.studio_id) if right_assignment and right_assignment.studio_id else None
        available = [
            opt
            for opt in options.values()
            if opt.studio_id not in used_ids and opt.studio_id not in closure_ids
        ]
        if not available:
            escalated[position] = REASON_NO_BACKUP
            continue

        def is_safe(opt: BackupOption) -> bool:
            # An in-place fill is safe only when it differs from every already
            # resolved neighbor craft.  Unlike the global mixer's relaxed fallback,
            # a collision-producing fill is escalated to a local rerank segment,
            # which may move the adjacent kept seat instead of emitting 连屏.
            if not hard_no_adjacent:
                return True
            if left_option is not None and opt.primary_craft == left_option.primary_craft:
                return False
            if right_option is not None and opt.primary_craft == right_option.primary_craft:
                return False
            return True

        safe_options = [opt for opt in available if is_safe(opt)]
        ranked = sorted(
            available,
            key=lambda opt: (-_fill_score(opt, old_seat, craft_affinity_weight), opt.studio_id),
        )
        top_overall = ranked[0]
        if safe_options:
            best_safe = sorted(
                safe_options,
                key=lambda opt: (-_fill_score(opt, old_seat, craft_affinity_weight), opt.studio_id),
            )[0]
            used_ids.add(best_safe.studio_id)
            assignments[position] = _Assignment(
                studio_id=best_safe.studio_id,
                action=ACTION_IN_PLACE_FILL,
                reason_code=(
                    REASON_ADJACENCY_SAFE
                    if best_safe.studio_id == top_overall.studio_id
                    else REASON_COLLISION_AVOIDED
                ),
                blocked_backup_studio_id=(
                    top_overall.studio_id
                    if best_safe.studio_id != top_overall.studio_id
                    else None
                ),
                detail=(
                    "Top backup would create adjacent same-craft 连屏; "
                    "selected adjacency-safe replacement at the same position"
                    if best_safe.studio_id != top_overall.studio_id
                    else "Replacement keeps the original position with adjacency guard"
                ),
            )
        else:
            blockers: list[str] = []
            if left_option is not None and all(
                a.primary_craft == left_option.primary_craft for a in available
            ):
                blockers.append(f"left:{left_option.studio_id}:{left_option.primary_craft}")
            if right_option is not None and all(
                a.primary_craft == right_option.primary_craft for a in available
            ):
                blockers.append(f"right:{right_option.studio_id}:{right_option.primary_craft}")
            escalated[position] = ";".join(blockers) or "ADJACENT_CRAFT_COLLISION"

    # Phase 3: group escalated seats into local rerank segments, expanding to the
    # adjacent old (kept) seats whose craft would otherwise form the 连屏.
    segment_ranges = _build_segment_ranges(
        escalated_positions=sorted(escalated),
        length=length,
        assignments=assignments,
        old_by_position=old_by_position,
    )

    segments: list[RerankSegment] = []
    for seg_index, (lo, hi, seeds) in enumerate(segment_ranges, start=1):
        segment_id = f"SEG-{seg_index:02d}"
        seg_positions = list(range(lo, hi + 1))
        old_ids = tuple(
            old_by_position[p].studio_id if p in old_by_position else None
            for p in seg_positions
        )
        old_ids = tuple(sid for sid in old_ids if sid)

        # Pool: studios currently assigned inside the segment (expanded keeps) plus
        # every option not fixed to a position outside the segment.
        outside_assigned_ids = {
            a.studio_id
            for pos, a in assignments.items()
            if pos not in set(seg_positions) and a.studio_id
        }
        pool = [
            opt
            for opt in options.values()
            if opt.studio_id not in outside_assigned_ids and opt.studio_id not in closure_ids
        ]
        # Segment positions currently hold expanded KEEP assignments; release them
        # from the global used set conceptually by rebuilding assignments below.
        left_craft = _assigned_craft(assignments, options, lo - 1)
        right_craft = _assigned_craft(assignments, options, hi + 1)
        old_studio_by_position = {p: old_by_position[p].studio_id for p in seg_positions if p in old_by_position}

        ordered, feasible = _solve_segment_order(
            positions=seg_positions,
            old_studio_by_position=old_studio_by_position,
            pool=pool,
            left_boundary_craft=left_craft,
            right_boundary_craft=right_craft,
            hard_no_adjacent=hard_no_adjacent,
        )

        new_ids: list[str] = []
        for offset, position in enumerate(seg_positions):
            if offset < len(ordered):
                chosen = ordered[offset]
                new_ids.append(chosen.studio_id)
                old_sid = old_by_position.get(position).studio_id if position in old_by_position else None
                assignments[position] = _Assignment(
                    studio_id=chosen.studio_id,
                    action=ACTION_SEGMENT_RERANK,
                    reason_code=REASON_SEGMENT_REPLAN,
                    changed=old_sid != chosen.studio_id,
                    segment_id=segment_id,
                    detail=(
                        "Local segment reordered to remove adjacent same-craft 连屏 "
                        "while keeping all positions outside the segment fixed"
                        if feasible or hard_no_adjacent
                        else "Hard diversity constraint infeasible; relaxed segment ordering"
                    ),
                )
            else:
                assignments[position] = _Assignment(
                    studio_id=None,
                    action=ACTION_UNFILLED,
                    reason_code=REASON_NO_BACKUP,
                    segment_id=segment_id,
                    detail="Segment had fewer remaining sessions than seats",
                )

        segments.append(
            RerankSegment(
                segment_id=segment_id,
                start_position=lo,
                end_position=hi,
                seed_positions=tuple(seeds),
                reason_code=REASON_SEGMENT_REPLAN,
                old_studio_ids=old_ids,
                new_studio_ids=tuple(new_ids),
            )
        )

    return _build_adjudication(
        strategy=strategy,
        old_seats=old_seats,
        assignments=assignments,
        options=options,
        withdrawn=tuple(withdrawn),
        segments=tuple(segments),
        config_hash=config_hash,
        policy_version=policy_version,
        window_filtered=window_filtered,
    )


def build_full_rerank_adjudication(
    *,
    old_seats: Sequence[OldSeatView],
    final_result: FiringWindowRerankResult,
    config_hash: str,
    policy_version: int,
) -> Adjudication:
    """Package a standard full-pipeline rerank as the ``full_rerank`` verdict."""
    new_by_id = {slot.studio_id: slot for slot in final_result.final_slots}
    verdicts: list[SeatVerdict] = []
    for seat in old_seats:
        slot = new_by_id.get(seat.studio_id)
        verdicts.append(
            SeatVerdict(
                position=seat.position,
                old_studio_id=seat.studio_id,
                studio_id=seat.studio_id if slot is not None else None,
                action=ACTION_SEGMENT_RERANK,
                reason_code="FULL_SLATE_RERANK",
                primary_craft=seat.primary_craft,
                glaze_family=seat.glaze_family,
                requires_rerank=True,
                changed=False,
                detail="Entire slate recomputed by the standard ranking pipeline",
            )
        )
    # Any brand-new studios introduced by the full rerank are appended as decisions
    # keyed by their new rank position so the audit trail stays complete.
    old_ids = {seat.studio_id for seat in old_seats}
    for slot in final_result.final_slots:
        if slot.studio_id in old_ids:
            continue
        verdicts.append(
            SeatVerdict(
                position=slot.final_rank,
                old_studio_id=None,
                studio_id=slot.studio_id,
                action=ACTION_SEGMENT_RERANK,
                reason_code="FULL_SLATE_RERANK_NEW_ENTRY",
                primary_craft=slot.primary_craft,
                glaze_family=slot.glaze_family,
                requires_rerank=True,
                changed=True,
                detail="Candidate promoted by full-slate rerank",
            )
        )
    verdicts.sort(key=lambda v: v.position)
    return Adjudication(
        strategy="full_rerank",
        verdicts=tuple(verdicts),
        segments=(),
        withdrawn=(),
        final_result=final_result,
        reranked_positions=tuple(seat.position for seat in old_seats),
        adjacent_craft_collisions=final_result.adjacent_craft_collisions,
        adjacent_glaze_collisions=getattr(final_result, "adjacent_glaze_collisions", 0),
    )


def _build_segment_ranges(
    *,
    escalated_positions: Sequence[int],
    length: int,
    assignments: Mapping[int, _Assignment],
    old_by_position: Mapping[int, OldSeatView],
) -> list[tuple[int, int, list[int]]]:
    """Expand each blocked seat to include adjacent old kept seats, then merge."""
    raw_ranges: list[tuple[int, int, int]] = []
    for position in escalated_positions:
        lo = hi = position
        # Pull in adjacent positions that still hold an original (KEEP) studio:
        # the 连屏 conflict is precisely between the substitute and such a neighbor.
        for neighbor in (position - 1, position + 1):
            if neighbor < 1 or neighbor > length:
                continue
            assignment = assignments.get(neighbor)
            if assignment is None or not assignment.studio_id:
                continue
            # Pull in any fixed adjacent seat (an original KEEP or an earlier
            # in-place fill) so the local segment has enough freedom to remove
            # the 连屏; positions farther outside the segment stay untouched.
            lo = min(lo, neighbor)
            hi = max(hi, neighbor)
        raw_ranges.append((lo, hi, position))

    # Merge overlapping or adjacent ranges (a rerank region must be contiguous).
    merged: list[list[Any]] = []
    for lo, hi, seed in sorted(raw_ranges, key=lambda r: (r[0], r[1])):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], hi)
            if seed not in merged[-1][2]:
                merged[-1][2].append(seed)
        else:
            merged.append([lo, hi, [seed]])
    return [(int(lo), int(hi), list(seeds)) for lo, hi, seeds in merged]
def _assigned_craft(
    assignments: Mapping[int, _Assignment],
    options: Mapping[str, BackupOption],
    position: int,
) -> str | None:
    assignment = assignments.get(position)
    if assignment is None or not assignment.studio_id:
        return None
    option = options.get(assignment.studio_id)
    return option.primary_craft if option is not None else None


def _build_adjudication(
    *,
    strategy: str,
    old_seats: Sequence[OldSeatView],
    assignments: Mapping[int, _Assignment],
    options: Mapping[str, BackupOption],
    withdrawn: tuple[WithdrawnSeat, ...],
    segments: tuple[RerankSegment, ...],
    config_hash: str,
    policy_version: int,
    window_filtered: Sequence[ExpiredOrOutsideWindowItem],
) -> Adjudication:
    positions = sorted(assignments.keys())
    final_result = _build_final_result(
        config_hash=config_hash,
        policy_version=policy_version,
        positions=positions,
        assignments=assignments,
        options=options,
        window_filtered=window_filtered,
    )

    segment_by_position: dict[int, str] = {}
    reranked_positions: set[int] = set()
    for segment in segments:
        for pos in range(segment.start_position, segment.end_position + 1):
            segment_by_position[pos] = segment.segment_id
            reranked_positions.add(pos)

    verdicts: list[SeatVerdict] = []
    kept: list[int] = []
    filled: list[int] = []
    preserved: list[int] = []
    unfilled: list[int] = []

    for position in positions:
        assignment = assignments[position]
        option = options.get(assignment.studio_id) if assignment.studio_id else None
        old_seat = old_seats[position - 1] if 1 <= position <= len(old_seats) else None
        verdict = SeatVerdict(
            position=position,
            old_studio_id=old_seat.studio_id if old_seat is not None else None,
            studio_id=assignment.studio_id,
            action=assignment.action,
            reason_code=assignment.reason_code,
            primary_craft=option.primary_craft if option is not None else None,
            glaze_family=option.glaze_family if option is not None else None,
            requires_rerank=position in reranked_positions,
            changed=assignment.changed
            or (
                assignment.action == ACTION_IN_PLACE_FILL
                and old_seat is not None
                and assignment.studio_id != old_seat.studio_id
            ),
            segment_id=assignment.segment_id or segment_by_position.get(position),
            blocked_backup_studio_id=assignment.blocked_backup_studio_id,
            detail=assignment.detail,
        )
        verdicts.append(verdict)
        if assignment.action == ACTION_KEEP:
            kept.append(position)
            preserved.append(position)
        elif assignment.action == ACTION_IN_PLACE_FILL:
            filled.append(position)
        elif assignment.action == ACTION_UNFILLED:
            unfilled.append(position)

    # Collision metrics describe the actually emitted (renumbered) final slate,
    # so an UNFILLED gap never creates a phantom adjacency across it.
    emitted_crafts = [slot.primary_craft for slot in final_result.final_slots]
    emitted_glazes = [slot.glaze_family for slot in final_result.final_slots]

    return Adjudication(
        strategy=strategy,
        verdicts=tuple(verdicts),
        segments=segments,
        withdrawn=withdrawn,
        final_result=final_result,
        kept_positions=tuple(kept),
        filled_positions=tuple(filled),
        reranked_positions=tuple(sorted(reranked_positions)),
        preserved_positions=tuple(preserved),
        unfilled_positions=tuple(unfilled),
        adjacent_craft_collisions=_craft_collision_count(emitted_crafts),
        adjacent_glaze_collisions=_glaze_collision_count(emitted_glazes),
    )
