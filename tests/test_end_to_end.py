"""End-to-end integration tests across M1..M7, CLI subcommands, and live ThreadingHTTPServer."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from hydraulic_hose_query.cli import (
    HoseQueryOrchestrator,
    run_degraded_scenario,
    run_demo_scenario,
)
from hydraulic_hose_query.server import create_server


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "e2e.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_pipeline_mixed_imperial_metric_rewrite(self) -> None:
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        res = orch.process_query(
            raw_query="采煤机主进液　ＪＩＣ　１－１／１６－１２\u200b　4SH-12　42MPa",
            zone_id="mine-shanxi-01",
            query_id="E2E-001",
            timestamp_utc="2026-12-05T08:30:00Z",
        )
        self.assertEqual(res["final_decision"], "ACCEPT")
        self.assertEqual(res["score_result"]["candidates"][0]["candidate_id"], "HS-4SH-12-JIC106")
        self.assertTrue(res["score_result"]["decimal_sum_ok"])
        self.assertTrue(
            orch.lexer.verify_byte_alignment(
                orch.lexer.tokenize("采煤机主进液　ＪＩＣ　１－１／１６－１２\u200b　4SH-12　42MPa")
            )
        )

    def test_version_propagation_across_modules(self) -> None:
        """Dictionary deploy and rollback propagate config_hash across crimp_syngraph, burst_safety_gate, and hose_trace_journal."""
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        init_hash = orch.deploy_service.current_state().config_hash
        self.assertEqual(orch.crimp_graph.active_config_hash, init_hash)
        self.assertEqual(orch.safety_gate.active_config_hash, init_hash)
        self.assertEqual(orch.journal.active_config_hash, init_hash)

        broadcast = orch.deploy_dictionary(
            edition_id="v2026.12.09-canary",
            operator="e2e-tester",
            extra_windows=[
                {
                    "window_id": "WIN-E2E-4SH",
                    "zone_id": "mine-shanxi-01",
                    "target_series": "EN856_4SH",
                    "action": "SUSPEND_BATCH",
                    "reason": "e2e canary suspension",
                    "start_utc": "2026-12-05T00:00:00Z",
                    "end_utc": "2026-12-06T00:00:00Z",
                }
            ],
        )
        new_hash = broadcast["config_hash"]
        self.assertNotEqual(new_hash, init_hash)
        self.assertEqual(orch.crimp_graph.active_config_hash, new_hash)
        self.assertEqual(orch.safety_gate.active_config_hash, new_hash)
        self.assertEqual(orch.journal.active_config_hash, new_hash)

        blocked = orch.process_query(
            raw_query="采煤机 4SH-12 42MPa",
            zone_id="mine-shanxi-01",
            query_id="E2E-AFTER-DEPLOY",
            timestamp_utc="2026-12-05T12:00:00Z",
        )
        self.assertEqual(blocked["final_decision"], "BLOCK_WINDOW")

        rollback = orch.rollback_dictionary(target_edition_id="v2026.12.01-base", operator="e2e-oncall")
        self.assertEqual(rollback["config_hash"], init_hash)
        restored = orch.process_query(
            raw_query="采煤机 4SH-12 42MPa",
            zone_id="mine-shanxi-01",
            query_id="E2E-AFTER-ROLLBACK",
            timestamp_utc="2026-12-05T12:00:00Z",
        )
        self.assertEqual(restored["final_decision"], "ACCEPT")

    def test_cli_demo_scenario_produces_valid_summary(self) -> None:
        out = run_demo_scenario(db_path=self.tmp_dir / "cli_demo.db")
        self.assertEqual(out["mode"], "demo")
        self.assertEqual(out["processed_queries"], 5)
        decisions = {d["query_id"]: d["final_decision"] for d in out["decisions"]}
        self.assertEqual(decisions["MQ-20261205-001"], "ACCEPT")
        self.assertEqual(decisions["MQ-20261205-004"], "BLOCK_WINDOW")
        self.assertEqual(decisions["MQ-20261205-005"], "REJECT_OOD")

    def test_cli_degraded_scenario_catches_all_hazards(self) -> None:
        out = run_degraded_scenario(db_path=self.tmp_dir / "cli_degraded.db")
        self.assertEqual(out["mode"], "degraded")
        self.assertGreaterEqual(out["broken_scc_cycles"], 1)
        self.assertGreaterEqual(out["downrate_blocked_count"], 1)
        self.assertTrue(out["optimistic_lock_conflict_caught"])

    def test_live_http_server_ephemeral_port_workflow(self) -> None:
        server = create_server(host="127.0.0.1", port=0, db_path=str(self.tmp_dir / "http.db"))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            rev1 = health["active_edition"]["revision"]

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/hose/rewrite",
                data=json.dumps({"raw_query": "掘进机 M30×2 4SP DN19 350bar", "zone_id": "mine-neimeng-02"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                rw_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(rw_body["final_decision"], "ACCEPT")

            deploy_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/hose/dict/deploy",
                data=json.dumps({"edition_id": "v2026.12.10-http", "expected_revision": rev1}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(deploy_req, timeout=3) as resp:
                dep_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(dep_body["to_revision"], rev1 + 1)

            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/hose/dict/deploy",
                data=json.dumps({"edition_id": "v-stale", "expected_revision": rev1}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/hose/audit/recent", timeout=3) as resp:
                audit_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(audit_body["summary"]["config_hash"], dep_body["config_hash"])
        finally:
            server.shutdown()
            server.server_close()

    def test_atomic_snapshot_export_after_pipeline_run(self) -> None:
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        orch.process_query("采煤机 4SH-12 42MPa", query_id="SNAP-1")
        snap_file = self.tmp_dir / "export" / "latest_snapshot.json"
        written = orch.journal.export_atomic_snapshot(snap_file)
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(data["summary"]["total_queries"], 1)
        self.assertEqual(data["recent_audits"][0]["query_id"], "SNAP-1")


if __name__ == "__main__":
    unittest.main()


class TestPressureEditionSwitchEndToEnd(unittest.TestCase):
    """A pressure dictionary reissue must switch rewrite AND ranking to the new table at once,
    and a single query must read exactly one pressure edition."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "pressure_swap.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _four_sp_12_rating(self, result: dict) -> float | None:
        for cand in result["score_result"]["candidates"]:
            if cand["candidate_id"] == "HS-4SP-12-M30":
                return cand["working_mpa"]
        return None

    def test_pressure_reissue_switches_rewrite_and_ranking_together(self) -> None:
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        initial_hash = orch.pressure.active_config_hash
        pre = orch.process_query(
            "掘进机 4SP-12 42MPa", zone_id="mine-neimeng-02",
            query_id="PRE", timestamp_utc="2026-12-05T10:00:00Z",
        )
        self.assertEqual(pre["score_result"]["pressure_config_hash"], initial_hash)
        self.assertEqual(self._four_sp_12_rating(pre), 35.0)
        self.assertIs(pre["score_result"]["candidates"][
            [c["candidate_id"] for c in pre["score_result"]["candidates"]].index("HS-4SP-12-M30")
        ]["pressure_ok"], False)

        new_table = json.loads(json.dumps(orch.pressure.snapshot().to_dict()["table"]))
        new_table["EN856_4SP"]["working_mpa"]["12"] = 44.0
        broadcast = orch.deploy_dictionary(
            edition_id="v2026.12.05-pressure-reissue", operator="chief-eng", pressure_table=new_table,
        )
        new_hash = broadcast["config_hash"]
        self.assertNotEqual(new_hash, initial_hash)
        self.assertIn("pressure_class_norm", broadcast["notified_modules"])
        for module in (orch.pressure, orch.crimp_graph, orch.safety_gate, orch.journal):
            self.assertEqual(module.active_config_hash, new_hash)

        post = orch.process_query(
            "掘进机 4SP-12 42MPa", zone_id="mine-neimeng-02",
            query_id="POST", timestamp_utc="2026-12-05T10:00:00Z",
        )
        # Rewrite and ranking both switched to the same new pressure table in one step.
        self.assertEqual(post["rewrite_tree"]["metadata"]["pressure_config_hash"], new_hash)
        self.assertEqual(post["score_result"]["pressure_config_hash"], new_hash)
        self.assertEqual(self._four_sp_12_rating(post), 44.0)
        self.assertIs(
            [c for c in post["score_result"]["candidates"] if c["candidate_id"] == "HS-4SP-12-M30"][0]["pressure_ok"],
            True,
        )

    def test_rollback_restores_previous_pressure_table(self) -> None:
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        base_hash = orch.pressure.active_config_hash
        new_table = json.loads(json.dumps(orch.pressure.snapshot().to_dict()["table"]))
        new_table["EN856_4SP"]["working_mpa"]["12"] = 44.0
        orch.deploy_dictionary(edition_id="v-bump", operator="chief", pressure_table=new_table)
        orch.rollback_dictionary("v2026.12.01-base", operator="oncall")
        self.assertEqual(orch.pressure.active_config_hash, base_hash)
        restored = orch.process_query(
            "掘进机 4SP-12 42MPa", zone_id="mine-neimeng-02",
            query_id="AFTER-ROLLBACK", timestamp_utc="2026-12-05T10:00:00Z",
        )
        self.assertEqual(restored["score_result"]["pressure_config_hash"], base_hash)
        self.assertEqual(self._four_sp_12_rating(restored), 35.0)

    def test_query_uses_single_pressure_snapshot(self) -> None:
        """Every stage of one query reports the same pressure edition, even across a live swap."""
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        res = orch.process_query(
            "采煤机 4SH-12 42MPa", zone_id="mine-shanxi-01",
            query_id="SINGLE-VERSION", timestamp_utc="2026-12-05T12:00:00Z",
        )
        tree_hash = res["rewrite_tree"]["metadata"]["pressure_config_hash"]
        self.assertEqual(tree_hash, orch.pressure.active_config_hash)
        self.assertEqual(res["gate_decision"]["metadata"]["pressure_config_hash"], tree_hash)
        self.assertEqual(res["score_result"]["pressure_config_hash"], tree_hash)

    def test_cross_bore_hint_survives_but_missing_spec_is_not_same_dash(self) -> None:
        """Bore-16 4SH rated 38 < required 42: it stays visible as a cross-bore clue, not a same-dash pick."""
        orch = HoseQueryOrchestrator(db_path=self.db_path)
        res = orch.process_query(
            "采煤机主进液 4SH-16 42MPa", zone_id="mine-shanxi-01",
            query_id="BORE16", timestamp_utc="2026-12-05T10:00:00Z",
        )
        cands = {c["candidate_id"]: c for c in res["score_result"]["candidates"]}
        same = cands["HS-4SH-16-BSPP1"]
        cross = cands["HS-4SH-12-JIC106"]
        self.assertTrue(same["same_dash"])
        self.assertIs(same["pressure_ok"], False)
        self.assertFalse(cross["same_dash"])
        self.assertIs(cross["pressure_ok"], True)
        # Same-bore part (even at reduced pressure) outranks the cross-bore adequate part.
        self.assertEqual(same["rank"], 1)
