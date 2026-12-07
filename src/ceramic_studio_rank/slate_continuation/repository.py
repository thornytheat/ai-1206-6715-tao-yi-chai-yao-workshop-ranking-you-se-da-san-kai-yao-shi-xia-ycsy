"""SQLite persistence for slate continuation: pointer CAS, idempotency, lineage.

The commit is a single ``BEGIN IMMEDIATE`` transaction.  Inside it we first
check the idempotency ledger (identical retry -> replay the stored response and
write nothing), then compare the session's effective slate pointer against the
base slate the plan was computed from (concurrent version swap -> conflict, no
insert), and only then insert the new final slate, lineage edge, pointer advance
and idempotency record.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from ceramic_studio_rank.core.pottery_wal_store import PotteryWalStore
from ceramic_studio_rank.slate_continuation.contracts import (
    CommitOutcome,
    IdempotencyKeyMismatchError,
    SlateConflictError,
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def new_slate_id() -> str:
    """Generate a ``SLT-<12 hex>`` id consistent with the archive id prefix."""
    seed = f"{datetime.now(timezone.utc).isoformat()}|{uuid.uuid4().hex}"
    return f"SLT-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"


class SlateContinuationRepository:
    """Atomic compare-and-set persistence for continued final slates."""

    def __init__(self, wal_store: PotteryWalStore) -> None:
        self.wal_store = wal_store

    def get_pointer(self, session_id: str) -> dict[str, Any] | None:
        with self.wal_store.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM pottery_session_slate_pointer WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_idempotency_record(self, key: str) -> dict[str, Any] | None:
        with self.wal_store.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM pottery_slate_idempotency WHERE idempotency_key = ?;",
                (key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def touch_pointer(
        self,
        *,
        session_id: str,
        slate_id: str,
        parent_slate_id: str | None,
        policy_version: int,
        config_hash: str,
        now_iso: str | None = None,
    ) -> int:
        """Advance the session pointer to an effective slate (used by the rank entry)."""
        now = now_iso or utc_now_iso()
        with self.wal_store.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT revision FROM pottery_session_slate_pointer WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
            revision = int(row["revision"]) + 1 if row is not None else 1
            conn.execute(
                """
                INSERT INTO pottery_session_slate_pointer (
                    session_id, current_slate_id, parent_slate_id, revision,
                    policy_version, config_hash, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    current_slate_id = excluded.current_slate_id,
                    parent_slate_id = excluded.parent_slate_id,
                    revision = excluded.revision,
                    policy_version = excluded.policy_version,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc;
                """,
                (
                    session_id,
                    slate_id,
                    parent_slate_id,
                    revision,
                    policy_version,
                    config_hash,
                    now,
                ),
            )
        return revision

    def commit_continuation(
        self,
        *,
        idempotency_key: str,
        request_fingerprint: str,
        session_id: str,
        visitor_id: str,
        base_slate_id: str | None,
        expected_revision: int | None,
        policy_version: int,
        config_hash: str,
        strategy: str,
        status_code: str,
        slate_body: dict[str, Any],
        verdict_payload: dict[str, Any],
        response_factory: Callable[[str, int], dict[str, Any]],
        slate_id: str | None = None,
        now_iso: str | None = None,
    ) -> CommitOutcome:
        """Atomically replay an idempotent retry or commit a CAS-protected new slate."""
        child_slate_id = slate_id or new_slate_id()
        now = now_iso or utc_now_iso()
        verdict_json = json.dumps(verdict_payload, sort_keys=True, ensure_ascii=False)
        slate_json = json.dumps(slate_body, sort_keys=True, ensure_ascii=False)

        with self.wal_store.immediate_transaction() as conn:
            idem_row = conn.execute(
                "SELECT response_json, outcome_slate_id, request_fingerprint "
                "FROM pottery_slate_idempotency WHERE idempotency_key = ?;",
                (idempotency_key,),
            ).fetchone()
            if idem_row is not None:
                if str(idem_row["request_fingerprint"]) != request_fingerprint:
                    raise IdempotencyKeyMismatchError(
                        "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH",
                        f"Idempotency key '{idempotency_key}' was already used with "
                        "different continuation conditions; retrying with the same "
                        "key must reuse the original request fingerprint.",
                        details={
                            "idempotency_key": idempotency_key,
                            "stored_fingerprint": str(idem_row["request_fingerprint"]),
                            "request_fingerprint": request_fingerprint,
                        },
                    )
                stored_response = json.loads(idem_row["response_json"])
                return CommitOutcome(
                    committed=False,
                    replay=True,
                    slate_id=str(idem_row["outcome_slate_id"]),
                    revision=int(
                        stored_response.get("continuation", {}).get("revision", 0) or 0
                    ),
                    idempotency_key=idempotency_key,
                    response=stored_response,
                )

            pointer = conn.execute(
                "SELECT * FROM pottery_session_slate_pointer WHERE session_id = ?;",
                (session_id,),
            ).fetchone()
            actual_slate_id = str(pointer["current_slate_id"]) if pointer is not None else None
            actual_revision = int(pointer["revision"]) if pointer is not None else 0

            # Optimistic CAS: the plan must be based on the currently effective order.
            if base_slate_id is not None and actual_slate_id is not None and actual_slate_id != base_slate_id:
                raise SlateConflictError(
                    session_id=session_id,
                    expected_slate_id=base_slate_id,
                    actual_slate_id=actual_slate_id,
                    expected_revision=expected_revision,
                    actual_revision=actual_revision,
                )
            if expected_revision is not None and actual_revision != expected_revision:
                raise SlateConflictError(
                    session_id=session_id,
                    expected_slate_id=base_slate_id,
                    actual_slate_id=actual_slate_id,
                    expected_revision=expected_revision,
                    actual_revision=actual_revision,
                    message=(
                        f"Stale slate revision for session '{session_id}': "
                        f"expected {expected_revision}, actual {actual_revision}"
                    ),
                )

            new_revision = actual_revision + 1
            conn.execute(
                """
                INSERT INTO pottery_rank_slates (
                    slate_id, session_id, visitor_id, policy_version,
                    config_hash, status_code, slate_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    child_slate_id,
                    session_id,
                    visitor_id,
                    policy_version,
                    config_hash,
                    status_code,
                    slate_json,
                    now,
                ),
            )
            lineage_id = f"LIN-{hashlib.sha256(f'{child_slate_id}|{now}'.encode()).hexdigest()[:12]}"
            conn.execute(
                """
                INSERT INTO pottery_slate_lineage (
                    lineage_id, child_slate_id, parent_slate_id, session_id,
                    strategy, verdict_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    lineage_id,
                    child_slate_id,
                    base_slate_id,
                    session_id,
                    strategy,
                    verdict_json,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO pottery_session_slate_pointer (
                    session_id, current_slate_id, parent_slate_id, revision,
                    policy_version, config_hash, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    current_slate_id = excluded.current_slate_id,
                    parent_slate_id = excluded.parent_slate_id,
                    revision = excluded.revision,
                    policy_version = excluded.policy_version,
                    config_hash = excluded.config_hash,
                    updated_at_utc = excluded.updated_at_utc;
                """,
                (
                    session_id,
                    child_slate_id,
                    base_slate_id,
                    new_revision,
                    policy_version,
                    config_hash,
                    now,
                ),
            )

            response = response_factory(child_slate_id, new_revision)
            conn.execute(
                """
                INSERT INTO pottery_slate_idempotency (
                    idempotency_key, session_id, request_fingerprint, base_slate_id,
                    strategy, outcome_slate_id, response_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    idempotency_key,
                    session_id,
                    request_fingerprint,
                    base_slate_id or "",
                    strategy,
                    child_slate_id,
                    json.dumps(response, sort_keys=True, ensure_ascii=False),
                    now,
                ),
            )

        return CommitOutcome(
            committed=True,
            replay=False,
            slate_id=child_slate_id,
            revision=new_revision,
            idempotency_key=idempotency_key,
            response=response,
        )

    def list_lineage(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.wal_store.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM pottery_slate_lineage WHERE session_id = ? "
                "ORDER BY rowid DESC LIMIT ?;",
                (session_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]
