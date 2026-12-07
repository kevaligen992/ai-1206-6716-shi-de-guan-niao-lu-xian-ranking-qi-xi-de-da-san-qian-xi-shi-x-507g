"""End-to-end integration tests covering CLI, HTTP server, sample_data, and propagation."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

from birding_marsh_rank.cli import MarshRankingPipeline
from birding_marsh_rank.server import create_http_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestEndToEndBirdingMarshRank(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e_marsh.sqlite3"
        self.export_dir = Path(self.tmp_dir.name) / "exports"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_cli_demo_and_degraded_scenarios(self) -> None:
        demo_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "birding_marsh_rank.cli",
                "--db-path",
                str(self.db_path),
                "--export-dir",
                str(self.export_dir),
                "demo",
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        demo_json = json.loads(demo_proc.stdout)
        self.assertEqual(demo_json["mode"], "demo")
        self.assertEqual(demo_json["single"]["status"], "FLYWAY_RERANKED_OK")
        self.assertEqual(
            Decimal(demo_json["single"]["fine_rank"]["prob_sum_decimal"]),
            Decimal("1.000000000"),
        )
        self.assertEqual(demo_json["single"]["diversity_mix"]["consecutive_habitat_repeats"], 0)

        deg_proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "birding_marsh_rank.cli",
                "--db-path",
                str(self.db_path),
                "--export-dir",
                str(self.export_dir),
                "degraded",
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        deg_json = json.loads(deg_proc.stdout)
        scenarios = deg_json["scenarios"]
        self.assertTrue(scenarios["ood_non_birding_query"]["ood_rejected"])
        self.assertEqual(scenarios["ood_non_birding_query"]["status"], "OOD_REJECTED")
        self.assertEqual(scenarios["constant_variance_and_extreme_logits"]["status"], "FLYWAY_RERANKED_OK")
        self.assertEqual(scenarios["empty_candidate_pool"]["status"], "EMPTY_CANDIDATE_POOL")

    def test_cli_rank_publish_rollback_and_logs_commands(self) -> None:
        normal_file = PROJECT_ROOT / "sample_data" / "estuary_trails_normal.json"
        patch_file = PROJECT_ROOT / "sample_data" / "tidal_policy_patch.json"

        pub = subprocess.run(
            [
                sys.executable, "-m", "birding_marsh_rank.cli",
                "--db-path", str(self.db_path), "--export-dir", str(self.export_dir),
                "publish", "--input", str(patch_file),
            ],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, check=True,
        )
        pub_json = json.loads(pub.stdout)
        self.assertEqual(pub_json["active_policy"]["version"], 2)

        rank_res = subprocess.run(
            [
                sys.executable, "-m", "birding_marsh_rank.cli",
                "--db-path", str(self.db_path), "--export-dir", str(self.export_dir),
                "rank", "--input", str(normal_file),
            ],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, check=True,
        )
        rank_json = json.loads(rank_res.stdout)
        self.assertEqual(rank_json["policy_version"], 2)

        rb = subprocess.run(
            [
                sys.executable, "-m", "birding_marsh_rank.cli",
                "--db-path", str(self.db_path), "--export-dir", str(self.export_dir),
                "rollback", "--expected-version", "2", "--target-version", "1",
            ],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(rb.stdout)["active_policy"]["version"], 1)

        logs_res = subprocess.run(
            [
                sys.executable, "-m", "birding_marsh_rank.cli",
                "--db-path", str(self.db_path), "--export-dir", str(self.export_dir),
                "logs", "--limit", "5",
            ],
            cwd=str(PROJECT_ROOT), capture_output=True, text=True, check=True,
        )
        self.assertGreaterEqual(json.loads(logs_res.stdout)["total_returned"], 1)

    def test_http_server_roundtrip_and_malformed_errors(self) -> None:
        pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)
        server = create_http_server(host="127.0.0.1", port=0, pipeline=pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["active_version"], 1)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))["routes"]
                paths = {r["path"] for r in routes}
                self.assertIn("/api/birding/rank", paths)
                self.assertIn("/api/birding/policy/publish", paths)

            normal_payload = (PROJECT_ROOT / "sample_data" / "estuary_trails_normal.json").read_bytes()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/birding/rank",
                data=normal_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                ranked = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ranked["status"], "FLYWAY_RERANKED_OK")

            # Publish v2
            patch_bytes = (PROJECT_ROOT / "sample_data" / "tidal_policy_patch.json").read_bytes()
            pub_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/birding/policy/publish",
                data=patch_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(pub_req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["active_policy"]["version"], 2)

            # Stale publish (expected_version=1 again) -> HTTP 400 with STALE_POLICY_VERSION
            stale_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/birding/policy/publish",
                data=patch_bytes,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(stale_req, timeout=3)
            self.assertEqual(http_err.exception.code, 400)
            err_body = json.loads(http_err.exception.read().decode("utf-8"))
            self.assertEqual(err_body["error"]["code"], "STALE_POLICY_VERSION")

            # Logs endpoint returns archived slate
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/birding/logs?limit=10", timeout=3) as resp:
                logs_body = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(logs_body["total_returned"], 1)
        finally:
            server.shutdown()
            server.server_close()
            pipeline.close()

    def test_cross_module_config_hash_propagation_invalidates_all_caches(self) -> None:
        pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)
        try:
            normal = json.loads((PROJECT_ROOT / "sample_data" / "estuary_trails_normal.json").read_text(encoding="utf-8"))
            r1 = pipeline.rank_single(normal)
            r2 = pipeline.rank_single(normal)
            self.assertTrue(r2["fine_rank"]["cache_hit"])
            self.assertTrue(r2["flyway_rerank"]["cache_hit"])

            patch = json.loads((PROJECT_ROOT / "sample_data" / "tidal_policy_patch.json").read_text(encoding="utf-8"))
            pub_out = pipeline.policy_service.publish_policy(patch)
            self.assertEqual(
                set(pub_out.invalidation["invalidated_stages"]),
                {"trail_fine_ranker", "flyway_win_rerank", "birding_rank_log"},
            )

            r3 = pipeline.rank_single(normal)
            self.assertFalse(r3["fine_rank"]["cache_hit"])
            self.assertFalse(r3["flyway_rerank"]["cache_hit"])
            self.assertNotEqual(r1["config_hash"], r3["config_hash"])
            self.assertEqual(r3["archive"]["config_hash"], pub_out.active_policy.config_hash)
        finally:
            pipeline.close()

    def test_batch_invariance_end_to_end_pipeline(self) -> None:
        pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)
        try:
            normal = json.loads((PROJECT_ROOT / "sample_data" / "estuary_trails_normal.json").read_text(encoding="utf-8"))
            degraded = json.loads((PROJECT_ROOT / "sample_data" / "estuary_trails_degraded.json").read_text(encoding="utf-8"))
            short_req = degraded["scenarios"]["constant_variance_and_extreme_logits"]

            single_short = pipeline.rank_single(short_req)
            batch_out = pipeline.rank_batch([short_req, normal])
            batched_short = batch_out["results"][0]

            s_probs = [t["calibrated_prob"] for t in single_short["fine_rank"]["ranked_trails"]]
            b_probs = [t["calibrated_prob"] for t in batched_short["fine_rank"]["ranked_trails"]]
            self.assertEqual(len(s_probs), len(b_probs))
            for sp, bp in zip(s_probs, b_probs):
                self.assertLess(abs(sp - bp), 1e-9)
        finally:
            pipeline.close()

    def test_malformed_http_payload_returns_structured_400(self) -> None:
        pipeline = MarshRankingPipeline(db_path=self.db_path, export_dir=self.export_dir)
        server = create_http_server(host="127.0.0.1", port=0, pipeline=pipeline)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/birding/rank",
                data=b"{not-valid-json",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(http_err.exception.code, 400)
            body = json.loads(http_err.exception.read().decode("utf-8"))
            self.assertEqual(body["error"]["code"], "MALFORMED_JSON")
        finally:
            server.shutdown()
            server.server_close()
            pipeline.close()


if __name__ == "__main__":
    unittest.main()
