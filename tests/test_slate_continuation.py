"""Tests for continuing an issued final slate (终排单) after temporary kiln closures.

Covers the product contract:
* closure withdrawal from the next recommendation;
* adaptive per-seat adjudication (in-place fill vs local rerank segment) and the
  连屏 avoidance contrast with naive in-place filling;
* position/urgency preservation for still-bookable old slots;
* optimistic session-slate CAS so a stale old-strategy result cannot overwrite a
  newer effective slate (engine + HTTP 409);
* idempotent retry returning the original continuation slate without inserting a
  new 终排单 (derived fingerprint key and explicit key);
* HTTP routes and the existing /api/pottery/rank continuation entry;
* CLI continue subcommand roundtrip.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ceramic_studio_rank.cli import CeramicStudioRankEngine, run_cli
from ceramic_studio_rank.pottery_rank_log import RankLogError
from ceramic_studio_rank.server import create_server
from ceramic_studio_rank.slate_continuation import (
    SlateConflictError,
    SlateContinuationError,
    extract_closure_events,
    normalize_strategy,
)
from ceramic_studio_rank.firing_win_rerank.contracts import (
    FiringWindowRerankResult,
    KilnUrgencySlot,
)

ROOT = Path(__file__).resolve().parents[1]


def _http_json(url, method="GET", payload=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _sample_data():
    sessions = json.loads((ROOT / "sample_data" / "visitor_sessions.json").read_text("utf-8"))
    studios = json.loads((ROOT / "sample_data" / "woodkiln_studios.json").read_text("utf-8"))
    return sessions, studios


def _count_rank_rows(db_path: Path, session_id: str) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM pottery_rank_slates WHERE session_id = ?;",
                (session_id,),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _handmade_base(engine: CeramicStudioRankEngine, session_id: str, visitor_id: str, slots):
    snap = engine.pol_vault.get_active_policy()
    result = FiringWindowRerankResult(
        config_hash=snap.config_hash,
        policy_version=snap.version,
        status_code="OK",
        final_slots=tuple(slots),
        adjacent_craft_collisions=0,
    )
    entry = engine.rank_log.record_slate(session_id, visitor_id, snap, result, {})
    engine.slate_continuation.touch_effective_pointer(entry, snap)
    return entry


def _urgency_slot(rank, studio_id, craft, glaze, score=1.0):
    return KilnUrgencySlot(
        final_rank=rank,
        studio_id=studio_id,
        studio_name=studio_id,
        primary_craft=craft,
        glaze_family=glaze,
        base_diversity_score=score,
        urgency_decay_boost=0.1,
        final_rerank_score=score + 0.1,
        countdown_hours=2.0,
        window_status="ACTIVE_UNSEAL_WINDOW",
        unseal_start_utc="2026-12-07T00:00:00Z",
        unseal_end_utc="2026-12-08T00:00:00Z",
    )


class TestSlateContinuationEngine(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "continuation.sqlite3"
        self.engine = CeramicStudioRankEngine(db_path=self.db_path)
        self.sessions, self.studios = _sample_data()
        self.session = self.sessions[0]
        self.session_id = self.session["session_id"]
        self.base = self.engine.rank_session(self.session, self.studios)
        self.base_ids = [s["studio_id"] for s in self.base["final_rerank"]["final_slots"]]
        self.assertEqual(len(self.base_ids), 6)

    def tearDown(self):
        self._tmp.cleanup()

    def _continue(self, **overrides):
        kwargs = dict(
            session_payload=self.session,
            studios_payload=self.studios,
            base_slate_id=self.base["slate_id"],
            closure_events=[{"studio_id": "STD-JDZ-001", "reason_code": "TEMPORARY_KILN_CLOSURE"}],
        )
        kwargs.update(overrides)
        return self.engine.continue_slate(**kwargs)

    def test_continue_withdraws_closed_session_and_preserves_kept_positions(self):
        out = self._continue()
        self.assertEqual(out["mode"], "slate_continuation")
        self.assertEqual(out["status_code"], "OK")
        self.assertNotEqual(out["slate_id"], self.base["slate_id"])
        self.assertTrue(out["slate_id"].startswith("SLT-"))

        final_ids = [s["studio_id"] for s in out["final_rerank"]["final_slots"]]
        self.assertEqual(len(final_ids), 6)
        self.assertNotIn("STD-JDZ-001", final_ids)
        # Every still-bookable old seat keeps its studio and its displayed position.
        kept_ids = [sid for sid in self.base_ids if sid != "STD-JDZ-001"]
        for rank, sid in enumerate(final_ids, start=1):
            if sid in kept_ids:
                self.assertEqual(rank, self.base_ids.index(sid) + 1, f"{sid} moved from noted position")

        cont = out["continuation"]
        self.assertEqual(cont["adjacent_craft_collisions"], 0)
        self.assertEqual(cont["kept_positions"], [1, 2, 4, 5, 6])
        self.assertEqual(cont["filled_positions"], [3])
        self.assertEqual(cont["withdrawn"][0]["studio_id"], "STD-JDZ-001")
        self.assertEqual(cont["withdrawn"][0]["reason_code"], "TEMPORARY_KILN_CLOSURE")
        decisions = {d["position"]: d for d in cont["seat_decisions"]}
        self.assertEqual(decisions[3]["action"], "IN_PLACE_FILL")
        self.assertNotEqual(decisions[3]["studio_id"], "STD-JDZ-001")

        # The archived child slate is linked to its parent and carries the verdict.
        entry = self.engine.rank_log.get_slate(out["slate_id"])
        self.assertEqual(entry.session_id, self.session_id)
        self.assertIn("continuation", entry.payload)
        self.assertEqual(entry.payload["continuation"]["base_slate_id"], self.base["slate_id"])
        pointer = self.engine.slate_continuation.repo.get_pointer(self.session_id)
        self.assertEqual(pointer["current_slate_id"], out["slate_id"])
        self.assertEqual(pointer["revision"], 2)

    def test_imminent_kilo_openings_keep_their_positions_in_adaptive_mode(self):
        out = self._continue()
        ranks = {s["studio_id"]: s["final_rank"] for s in out["final_rerank"]["final_slots"]}
        # STD-JDZ-003 (0.75h countdown) and STD-DH-006 (0.25h) were ranks 2 and 6
        # in the issued order; adaptive repair must not push them to later screens.
        self.assertEqual(ranks["STD-JDZ-003"], 2)
        self.assertEqual(ranks["STD-DH-006"], 6)
        self.assertIn(2, out["continuation"]["preserved_positions"])
        self.assertIn(6, out["continuation"]["preserved_positions"])

    def test_retry_with_original_conditions_replays_original_slate_without_new_row(self):
        first = self._continue()
        rows_after_first = _count_rank_rows(self.db_path, self.session_id)
        self.assertEqual(rows_after_first, 2)  # original rank + one continuation

        second = self._continue()
        self.assertEqual(second["slate_id"], first["slate_id"])
        self.assertTrue(second["idempotent_replay"])
        self.assertTrue(second["replayed"])
        self.assertTrue(second["continuation"]["idempotent_replay"])
        self.assertTrue(second["continuation_result"]["idempotent_replay"])
        self.assertTrue(second["replan"]["replayed"])
        self.assertEqual(_count_rank_rows(self.db_path, self.session_id), 2)

        # A third retry through the service alias path behaves identically.
        third = self.engine.resume_slate(
            self.session,
            self.studios,
            base_slate_id=self.base["slate_id"],
            closure_events=[{"studio_id": "STD-JDZ-001"}],
        )
        self.assertEqual(third["slate_id"], first["slate_id"])
        self.assertTrue(third["idempotent_replay"])
        self.assertEqual(_count_rank_rows(self.db_path, self.session_id), 2)

    def test_explicit_idempotency_key_retry_and_payload_mismatch(self):
        kwargs = dict(
            session_payload=self.session,
            studios_payload=self.studios,
            base_slate_id=self.base["slate_id"],
            closure_events=[{"studio_id": "STD-YX-004"}],
            idempotency_key="RETRY-KEY-001",
        )
        first = self.engine.continue_slate(**kwargs)
        second = self.engine.continue_slate(**kwargs)
        self.assertEqual(first["slate_id"], second["slate_id"])
        self.assertTrue(second["idempotent_replay"])

        changed = dict(kwargs)
        changed["closure_events"] = [{"studio_id": "STD-CZ-008"}]
        with self.assertRaises(SlateContinuationError) as ctx:
            self.engine.continue_slate(**changed)
        self.assertEqual(ctx.exception.code, "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH")
        # The mismatched attempt must not have created another slate.
        self.assertEqual(_count_rank_rows(self.db_path, self.session_id), 2)

    def test_stale_plan_committed_after_new_effective_slate_is_rejected(self):
        request = self.engine.slate_continuation._coerce_request(
            self.session,
            self.studios,
            base_slate_id=self.base["slate_id"],
            closure_events=[{"studio_id": "STD-JDZ-001"}],
            closed_studio_ids=None,
            strategy="adaptive",
            idempotency_key=None,
            expected_revision=None,
            reference_utc=None,
            persist_log=True,
        )
        plan = self.engine.slate_continuation.build_plan(request)
        plan.idempotency_key = "stale-old-strategy-plan"

        # A newer order for the same session becomes effective while the old plan
        # is still "in the pipeline".
        new_order = self.engine.rank_session(self.session, self.studios)
        self.assertNotEqual(new_order["slate_id"], self.base["slate_id"])

        with self.assertRaises(SlateConflictError) as ctx:
            self.engine.slate_continuation.commit_plan(plan)
        self.assertEqual(ctx.exception.code, "SLATE_VERSION_CONFLICT")
        self.assertEqual(ctx.exception.expected_slate_id, self.base["slate_id"])
        self.assertEqual(ctx.exception.actual_slate_id, new_order["slate_id"])

        pointer = self.engine.slate_continuation.repo.get_pointer(self.session_id)
        self.assertEqual(pointer["current_slate_id"], new_order["slate_id"])
        self.assertEqual(_count_rank_rows(self.db_path, self.session_id), 2)

    def test_concurrent_distinct_continuations_one_commits_one_conflicts(self):
        outcomes: list[dict] = []
        conflicts: list[SlateConflictError] = []

        def worker(key, closed_id):
            try:
                outcomes.append(
                    self.engine.continue_slate(
                        self.session,
                        self.studios,
                        base_slate_id=self.base["slate_id"],
                        closure_events=[{"studio_id": closed_id}],
                        idempotency_key=key,
                    )
                )
            except SlateConflictError as exc:
                conflicts.append(exc)

        t1 = threading.Thread(target=worker, args=("conc-a", "STD-LQ-002"))
        t2 = threading.Thread(target=worker, args=("conc-b", "STD-JDZ-007"))
        t1.start(); t2.start(); t1.join(timeout=15); t2.join(timeout=15)
        self.assertFalse(t1.is_alive() or t2.is_alive())

        self.assertEqual(len(outcomes), 1)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].code, "SLATE_VERSION_CONFLICT")
        pointer = self.engine.slate_continuation.repo.get_pointer(self.session_id)
        self.assertEqual(pointer["current_slate_id"], outcomes[0]["slate_id"])
        self.assertEqual(_count_rank_rows(self.db_path, self.session_id), 2)

    def test_concurrent_identical_retry_shares_one_slate(self):
        outcomes: list[dict] = []
        errors: list[Exception] = []
        kwargs = dict(
            session_payload=self.session,
            studios_payload=self.studios,
            base_slate_id=self.base["slate_id"],
            closure_events=[{"studio_id": "STD-DH-006"}],
        )

        def worker():
            try:
                outcomes.append(self.engine.continue_slate(**kwargs))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(outcomes[0]["slate_id"], outcomes[1]["slate_id"])
        self.assertEqual(sum(1 for o in outcomes if o["idempotent_replay"]), 1)
        self.assertEqual(_count_rank_rows(self.db_path, self.session_id), 2)

    def test_collision_trap_adaptive_segment_clean_but_in_place_连屏(self):
        session = {
            "session_id": "SES-COLLIDE-01",
            "visitor_id": "VIS-COLL",
            "preferred_crafts": ["wheel_throwing", "wood_firing", "celadon_glaze", "hand_building"],
            "skill_tier": "apprentice",
            "session_start_utc": "2026-12-07T08:00:00Z",
            "session_end_utc": "2026-12-07T12:00:00Z",
            "max_bench_fee_cny": "9999.00",
            "target_slots": 4,
        }

        def studio(sid, craft, glaze, rating):
            return {
                "studio_id": sid, "studio_name": sid, "primary_craft": craft,
                "glaze_family": glaze, "skill_tiers": ["novice", "apprentice", "artisan"],
                "bench_fee_cny": "300.00", "firing_yield_rate": 0.9,
                "kiln_temp_stability": 0.9, "studio_rating": rating,
                "unseal_start_utc": "2026-12-07T00:00:00Z",
                "unseal_end_utc": "2026-12-08T00:00:00Z",
                "available_benches": 5,
            }

        studios = [
            studio("ST-CEL-A", "celadon_glaze", "longquan_celadon", 4.95),
            studio("ST-WHEEL-B", "wheel_throwing", "underglaze_cobalt", 4.82),
            studio("ST-WOOD-C", "wood_firing", "ash_natural_glaze", 4.70),
            studio("ST-HAND-D", "hand_building", "raw_stoneware", 4.86),
            studio("ST-WHEEL-W", "wheel_throwing", "tenmoku_iron", 4.62),
        ]
        base_slots = (
            _urgency_slot(1, "ST-CEL-A", "celadon_glaze", "longquan_celadon", 1.4),
            _urgency_slot(2, "ST-WHEEL-B", "wheel_throwing", "underglaze_cobalt", 1.3),
            _urgency_slot(3, "ST-WOOD-C", "wood_firing", "ash_natural_glaze", 1.2),
            _urgency_slot(4, "ST-HAND-D", "hand_building", "raw_stoneware", 1.1),
        )

        def run_strategy(strategy):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            engine = CeramicStudioRankEngine(db_path=Path(tmp.name) / "coll.sqlite3")
            base_entry = _handmade_base(engine, "SES-COLLIDE-01", "VIS-COLL", base_slots)
            return engine.continue_slate(
                session,
                studios,
                base_slate_id=base_entry.slate_id,
                closure_events=[{"studio_id": "ST-WOOD-C"}],
                strategy=strategy,
            )

        adaptive = run_strategy("adaptive")
        ac = adaptive["continuation"]
        self.assertEqual(ac["adjacent_craft_collisions"], 0)
        self.assertEqual(ac["reranked_positions"], [2, 3, 4])
        adaptive_ids = [s["studio_id"] for s in adaptive["final_rerank"]["final_slots"]]
        self.assertEqual(adaptive_ids, ["ST-CEL-A", "ST-WHEEL-B", "ST-HAND-D", "ST-WHEEL-W"])
        self.assertNotIn("ST-WOOD-C", adaptive_ids)
        self.assertEqual(len(ac["segments"]), 1)
        self.assertEqual(ac["segments"][0]["start_position"], 2)
        self.assertEqual(ac["segments"][0]["end_position"], 4)

        in_place = run_strategy("in_place")
        ic = in_place["continuation"]
        # Naive 原位补缺 places the wheel backup next to the wheel neighbor -> 连屏.
        self.assertEqual(ic["adjacent_craft_collisions"], 1)
        in_place_ids = [s["studio_id"] for s in in_place["final_rerank"]["final_slots"]]
        self.assertEqual(in_place_ids, ["ST-CEL-A", "ST-WHEEL-B", "ST-WHEEL-W", "ST-HAND-D"])
        self.assertEqual(ic["filled_positions"], [3])

    def test_full_rerank_strategy_recomputes_whole_slate_without_closed_session(self):
        out = self._continue(strategy="full_rerank", idempotency_key="full-rerank-1")
        self.assertEqual(out["strategy"], "full_rerank")
        self.assertIn("diversity_mixing", out)
        final_ids = [s["studio_id"] for s in out["final_rerank"]["final_slots"]]
        self.assertNotIn("STD-JDZ-001", final_ids)
        self.assertEqual(out["continuation"]["strategy"], "full_rerank")
        self.assertTrue(all(d["requires_rerank"] for d in out["continuation"]["seat_decisions"] if d["position"] <= 6))

    def test_missing_base_slate_and_session_mismatch_are_structured_errors(self):
        with self.assertRaises(RankLogError) as ctx:
            self.engine.continue_slate(
                self.session, self.studios, base_slate_id="SLT-DOES-NOT-EXIST",
                closure_events=[],
            )
        self.assertEqual(ctx.exception.code, "SLATE_NOT_FOUND")

        other_session = dict(self.session, session_id="SES-OTHER")
        with self.assertRaises(SlateContinuationError) as ctx:
            self.engine.continue_slate(
                other_session, self.studios, base_slate_id=self.base["slate_id"],
                closure_events=[],
            )
        self.assertEqual(ctx.exception.code, "CONTINUATION_SESSION_MISMATCH")

    def test_closure_extraction_accepts_aliases_and_embedded_markers(self):
        body = {
            "closure_events": [
                "STD-A",
                {"session_id": "STD-B", "reason": "TEMPORARY_KILN_CLOSURE"},
                {"studio_id": "STD-C", "closed_at_utc": "2026-12-07T10:00:00Z"},
            ],
            "studios": [
                {"studio_id": "STD-D", "kiln_closed": True},
                {"studio_id": "STD-E", "status": "封窑"},
                {"studio_id": "STD-F", "primary_craft": "wheel_throwing"},
            ],
        }
        events = extract_closure_events(body)
        ids = {e.studio_id for e in events}
        self.assertEqual(ids, {"STD-A", "STD-B", "STD-C", "STD-D", "STD-E"})
        self.assertEqual(normalize_strategy("原位补缺"), "in_place")
        self.assertEqual(normalize_strategy("AUTO"), "adaptive")
        self.assertEqual(normalize_strategy("full"), "full_rerank")


class TestSlateContinuationHTTP(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http_continuation.sqlite3"
        self.httpd, self.engine = create_server(host="127.0.0.1", port=0, db_path=self.db_path)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.sessions, self.studios = _sample_data()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def test_http_continue_retry_conflict_and_slate_fetch(self):
        st, routes = _http_json(f"{self.base_url}/routes")
        self.assertEqual(st, 200)
        paths = {r["path"] for r in routes["routes"]}
        for expected in (
            "/api/pottery/slate/continue",
            "/api/pottery/slate/replan",
            "/api/pottery/rank/continue",
            "/api/pottery/slate",
        ):
            self.assertIn(expected, paths)

        session = self.sessions[0]
        st, rank_out = _http_json(
            f"{self.base_url}/api/pottery/rank", "POST",
            {"session": session, "studios": self.studios},
        )
        self.assertEqual(st, 200, rank_out)
        base_id = rank_out["slate_id"]

        continue_body = {
            "session": session,
            "studios": self.studios,
            "base_slate_id": base_id,
            "closure_events": [{"studio_id": "STD-JDZ-001"}],
        }
        st, cont = _http_json(f"{self.base_url}/api/pottery/slate/continue", "POST", continue_body)
        self.assertEqual(st, 200, cont)
        child_id = cont["slate_id"]
        self.assertNotEqual(child_id, base_id)
        self.assertNotIn("STD-JDZ-001", [s["studio_id"] for s in cont["final_rerank"]["final_slots"]])
        self.assertEqual(cont["continuation"]["adjacent_craft_collisions"], 0)

        # Identical retry over HTTP returns the original continuation order.
        st, retry = _http_json(f"{self.base_url}/api/pottery/slate/continue", "POST", continue_body)
        self.assertEqual(st, 200, retry)
        self.assertEqual(retry["slate_id"], child_id)
        self.assertTrue(retry["idempotent_replay"])

        # A new effective rank for the same session supersedes the base.
        st, new_rank = _http_json(
            f"{self.base_url}/api/pottery/rank", "POST",
            {"session": session, "studios": self.studios},
        )
        self.assertEqual(st, 200, new_rank)
        new_id = new_rank["slate_id"]

        stale_body = dict(continue_body, idempotency_key="http-stale-key")
        st, conflict = _http_json(
            f"{self.base_url}/api/pottery/rank/continue", "POST", stale_body
        )
        self.assertEqual(st, 409)
        self.assertEqual(conflict["error_code"], "SLATE_VERSION_CONFLICT")
        self.assertEqual(conflict["actual_slate_id"], new_id)

        st, fetched = _http_json(
            f"{self.base_url}/api/pottery/slate?session_id={session['session_id']}"
        )
        self.assertEqual(st, 200, fetched)
        self.assertEqual(fetched["slate"]["slate_id"], new_id)

        st, fetched_child = _http_json(
            f"{self.base_url}/api/pottery/slate?slate_id={child_id}"
        )
        self.assertEqual(st, 200)
        self.assertEqual(fetched_child["slate"]["slate_id"], child_id)

        st, bad = _http_json(
            f"{self.base_url}/api/pottery/slate/continue", "POST", {"session": session}
        )
        self.assertEqual(st, 400)
        self.assertEqual(bad["error_code"], "MISSING_RANK_FIELDS")

    def test_existing_rank_entry_routes_continuation_payload(self):
        session = self.sessions[1]
        st, rank_out = _http_json(
            f"{self.base_url}/api/pottery/rank", "POST",
            {"session": session, "studios": self.studios},
        )
        self.assertEqual(st, 200, rank_out)
        base_id = rank_out["slate_id"]
        closed_id = rank_out["final_rerank"]["final_slots"][0]["studio_id"]

        # Continuation options nested under "continuation" on the existing entry.
        body = {
            "session": session,
            "studios": self.studios,
            "continuation": {
                "base_slate_id": base_id,
                "closure_events": [{"studio_id": closed_id}],
                "strategy": "adaptive",
            },
        }
        st, out = _http_json(f"{self.base_url}/api/pottery/rank", "POST", body)
        self.assertEqual(st, 200, out)
        self.assertEqual(out["mode"], "slate_continuation")
        final_ids = [s["studio_id"] for s in out["final_rerank"]["final_slots"]]
        self.assertNotIn(closed_id, final_ids)
        self.assertEqual(len(final_ids), len(rank_out["final_rerank"]["final_slots"]))


class TestSlateContinuationCLI(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "cli_continuation.sqlite3"
        self.sessions, self.studios = _sample_data()

    def tearDown(self):
        self._tmp.cleanup()

    def test_cli_continue_roundtrip_and_replay(self):
        rc, demo = run_cli(["--db-path", str(self.db_path), "demo"])
        self.assertEqual(rc, 0, demo)
        base_id = demo["slate_id"]

        doc = {
            "session": self.sessions[0],
            "studios": self.studios,
            "base_slate_id": base_id,
            "closure_events": [{"studio_id": "STD-YX-004"}],
            "strategy": "adaptive",
        }
        input_path = Path(self._tmp.name) / "continue_req.json"
        input_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        rc1, out1 = run_cli(
            ["--db-path", str(self.db_path), "continue", "--input-json", str(input_path)]
        )
        self.assertEqual(rc1, 0, out1)
        self.assertEqual(out1["mode"], "slate_continuation")
        self.assertNotIn("STD-YX-004", [s["studio_id"] for s in out1["final_rerank"]["final_slots"]])

        rc2, out2 = run_cli(
            ["--db-path", str(self.db_path), "continue", "--input-json", str(input_path)]
        )
        self.assertEqual(rc2, 0, out2)
        self.assertEqual(out2["slate_id"], out1["slate_id"])
        self.assertTrue(out2["idempotent_replay"])


if __name__ == "__main__":
    unittest.main()
