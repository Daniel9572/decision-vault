from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = PLUGIN_ROOT / "scripts" / "decision_kb.py"


class DecisionKBCLITest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.config = self.root / "state" / "config.json"
        self.kb = self.root / "kb"
        self.env = os.environ.copy()
        self.env["DECISION_KB_CONFIG"] = str(self.config)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_cli(
        self, *arguments: str, expected_code: int = 0
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            expected_code,
            msg=f"stdout={result.stdout}\nstderr={result.stderr}",
        )
        return result

    def save_decision(self, filename: str, payload: dict[str, object]) -> str:
        input_path = self.root / filename
        input_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        result = self.run_cli("save", "--input", str(input_path), "--json")
        return str(json.loads(result.stdout)["id"])

    def enable_fake_semantic(self) -> Path:
        worker = self.root / "fake_semantic_worker.py"
        worker.write_text(
            textwrap.dedent(
                """
                import argparse
                import json
                import os
                from pathlib import Path

                parser = argparse.ArgumentParser()
                parser.add_argument("--model")
                parser.add_argument("--cache-dir")
                parser.add_argument("--input")
                parser.add_argument("--output")
                args = parser.parse_args()
                texts = json.loads(Path(args.input).read_text(encoding="utf-8"))["texts"]
                vectors = []
                for text in texts:
                    if any(term in text for term in ("故障", "兜底", "备用", "热备", "容灾")):
                        vectors.append([1.0, 0.0, 0.0, 0.0])
                    else:
                        vectors.append([0.0, 1.0, 0.0, 0.0])
                log_path = os.environ.get("DECISION_KB_TEST_EMBED_LOG")
                if log_path:
                    with open(log_path, "a", encoding="utf-8") as handle:
                        handle.write(str(len(texts)) + "\\n")
                Path(args.output).write_text(
                    json.dumps({"vectors": vectors}), encoding="utf-8"
                )
                """
            ).strip()
            + "\n",
            encoding="utf-8",
        )
        self.env["DECISION_KB_SEMANTIC_PYTHON"] = sys.executable
        self.env["DECISION_KB_SEMANTIC_WORKER"] = str(worker)
        self.env["DECISION_KB_SEMANTIC_MODEL"] = "test/fake-semantic"
        self.env["DECISION_KB_SEMANTIC_DIMENSION"] = "4"
        self.env["DECISION_KB_SEMANTIC_CACHE"] = str(self.root / "model-cache")
        return worker

    def test_unbound_status_reports_default_without_binding(self) -> None:
        result = self.run_cli("status", "--json")
        payload = json.loads(result.stdout)
        self.assertFalse(payload["bound"])
        self.assertIn("default_path", payload)
        self.assertFalse(self.config.exists())

    def test_bind_save_chinese_search_show_and_reindex(self) -> None:
        bind_result = self.run_cli("bind", str(self.kb), "--json")
        bind_payload = json.loads(bind_result.stdout)
        self.assertTrue(bind_payload["bound"])
        self.assertEqual(Path(bind_payload["knowledge_base_path"]), self.kb.resolve())

        input_path = self.root / "decision.json"
        input_path.write_text(
            json.dumps(
                {
                    "title": "支付供应商主备方案",
                    "date": "2026-08-28",
                    "status": "active",
                    "summary": "主供应商保持不变，同时接入备用通道。",
                    "context": "单一供应商存在恢复时间过长的风险。",
                    "decision": "继续使用 A 作为主通道，本季度完成 B 的热备接入。",
                    "rationale": "这样能平衡供应商风险、稳定性和迁移成本。",
                    "tags": ["支付", "供应商", "容灾"],
                    "stakeholders": ["支付团队"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        save_result = self.run_cli(
            "save", "--input", str(input_path), "--json"
        )
        save_payload = json.loads(save_result.stdout)
        record_id = save_payload["id"]
        record_path = Path(save_payload["record_path"])
        self.assertTrue(record_path.exists())
        self.assertIn("支付供应商主备方案", record_path.read_text(encoding="utf-8"))

        search_result = self.run_cli(
            "search",
            "供应商风险",
            "--status",
            "active",
            "--limit",
            "6",
            "--json",
        )
        search_payload = json.loads(search_result.stdout)
        self.assertEqual(search_payload["count"], 1)
        self.assertEqual(search_payload["results"][0]["id"], record_id)
        self.assertEqual(search_payload["retrieval"]["mode"], "sparse")
        self.assertIn("excerpt", search_payload["results"][0])
        self.assertNotIn("summary", search_payload["results"][0])
        self.assertLess(len(search_result.stdout), 2000)

        tag_result = self.run_cli(
            "search", "", "--tag", "容灾", "--json"
        )
        self.assertEqual(json.loads(tag_result.stdout)["count"], 1)

        show_result = self.run_cli("show", record_id)
        self.assertIn("## 最终决策", show_result.stdout)
        self.assertIn("热备接入", show_result.stdout)

        reindex_result = self.run_cli("reindex", "--json")
        self.assertEqual(json.loads(reindex_result.stdout)["record_count"], 1)
        search_again = self.run_cli(
            "search", "支付供应商", "--json"
        )
        self.assertEqual(json.loads(search_again.stdout)["count"], 1)

    def test_save_requires_binding_and_never_overwrites_id(self) -> None:
        input_path = self.root / "decision.json"
        input_path.write_text(
            json.dumps(
                {
                    "id": "D-fixed-001",
                    "title": "固定 ID",
                    "decision": "采用方案 A。",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.run_cli(
            "save",
            "--input",
            str(input_path),
            "--json",
            expected_code=2,
        )
        self.run_cli("bind", str(self.kb))
        self.run_cli("save", "--input", str(input_path))
        duplicate = self.run_cli(
            "save",
            "--input",
            str(input_path),
            "--json",
            expected_code=2,
        )
        self.assertIn("未覆盖", duplicate.stderr)

    def test_rebinding_does_not_move_old_records(self) -> None:
        first = self.root / "first"
        second = self.root / "second"
        self.run_cli("bind", str(first), "--json")
        result = self.run_cli("bind", str(second), "--json")
        payload = json.loads(result.stdout)
        self.assertEqual(Path(payload["previous_path"]), first.resolve())
        self.assertEqual(Path(payload["knowledge_base_path"]), second.resolve())
        self.assertTrue(first.exists())
        self.assertTrue(second.exists())

    def test_adaptive_hybrid_only_upgrades_weak_queries_and_reuses_cache(self) -> None:
        self.run_cli("bind", str(self.kb), "--json")
        target_id = self.save_decision(
            "resilience.json",
            {
                "id": "D-hybrid-001",
                "title": "支付通道容灾",
                "summary": "保留主供应商，同时启用备用通道。",
                "context": "单一供应商的恢复耗时难以预测。",
                "decision": "完成备用支付通道的热备接入。",
                "rationale": "降低服务中断风险并控制迁移成本。",
                "tags": ["支付", "容灾"],
            },
        )
        self.save_decision(
            "office.json",
            {
                "id": "D-hybrid-002",
                "title": "办公采购审批",
                "summary": "小额采购采用月度集中审批，审批结果不可撤销。",
                "decision": "行政团队每月统一处理办公采购。",
                "tags": ["行政"],
            },
        )
        self.enable_fake_semantic()
        embed_log = self.root / "embed.log"
        self.env["DECISION_KB_TEST_EMBED_LOG"] = str(embed_log)

        first = json.loads(
            self.run_cli("search", "业务不可用时怎样兜底", "--json").stdout
        )
        self.assertEqual(first["retrieval"]["mode"], "hybrid")
        self.assertEqual(
            first["retrieval"]["semantic_trigger"], "low_sparse_confidence"
        )
        self.assertEqual(first["results"][0]["id"], target_id)
        self.assertEqual(first["retrieval"]["cache"]["documents_embedded"], 2)
        self.assertEqual(embed_log.read_text(encoding="utf-8").splitlines(), ["3"])

        second = json.loads(
            self.run_cli("search", "业务不可用时怎样兜底", "--json").stdout
        )
        self.assertEqual(second["retrieval"]["mode"], "hybrid")
        self.assertEqual(second["retrieval"]["cache"]["documents_embedded"], 0)
        self.assertEqual(second["retrieval"]["cache"]["query_cache_hit"], 1)
        self.assertEqual(embed_log.read_text(encoding="utf-8").splitlines(), ["3"])

    def test_strong_sparse_query_does_not_start_semantic_worker(self) -> None:
        self.run_cli("bind", str(self.kb), "--json")
        target_id = self.save_decision(
            "resilience.json",
            {
                "id": "D-sparse-001",
                "title": "支付通道容灾",
                "decision": "启用备用支付通道。",
            },
        )
        self.env["DECISION_KB_SEMANTIC_PYTHON"] = sys.executable
        self.env["DECISION_KB_SEMANTIC_WORKER"] = str(
            self.root / "worker-must-not-run.py"
        )
        result = json.loads(
            self.run_cli("search", "支付通道容灾", "--json").stdout
        )
        self.assertEqual(result["retrieval"]["mode"], "sparse")
        self.assertEqual(result["results"][0]["id"], target_id)
        self.assertNotIn("warnings", result)

    def test_semantic_never_keeps_weak_query_on_sparse_channel(self) -> None:
        self.run_cli("bind", str(self.kb), "--json")
        self.save_decision(
            "resilience.json",
            {
                "id": "D-never-001",
                "title": "支付通道容灾",
                "decision": "启用备用支付通道。",
            },
        )
        self.enable_fake_semantic()
        result = json.loads(
            self.run_cli(
                "search",
                "单点故障怎么处理",
                "--semantic",
                "never",
                "--json",
            ).stdout
        )
        self.assertEqual(result["retrieval"]["mode"], "sparse")
        self.assertEqual(result["count"], 0)


if __name__ == "__main__":
    unittest.main()
