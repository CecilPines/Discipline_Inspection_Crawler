from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crawler_state import CrawlerState
from main import JobController
from monitor_web_ui import create_monitor_app


class WebApiTests(unittest.TestCase):
    def test_status_and_version_family_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            state.register_document(
                "ccdi:1",
                source="ccdi",
                title="测试条例（2010年修改）",
                url="https://example/1",
                pdf_path=str(root / "old.pdf"),
                publish_date="2010",
            )
            state.register_document(
                "ccdi:2",
                source="ccdi",
                title="测试条例",
                url="https://example/2",
                pdf_path=str(root / "new.pdf"),
                publish_date="2024",
            )
            # 历史登记：有 uploaded_at 但没有 RAGFlow 文档 ID
            state.mark_uploaded("ccdi:1", "dataset-old")
            config = {
                "output_dir": str(root),
                "crawl": {},
                "upload": {},
                "ragflow": {"base_url": "", "api_key": ""},
                "schedule": {},
                "logging": {},
            }
            controller = JobController(state, config)
            app = create_monitor_app(controller)
            client = app.test_client()
            self.assertEqual(client.get("/").status_code, 200)
            status_response = client.get("/api/status")
            self.assertEqual(status_response.status_code, 200)
            status_payload = status_response.get_json()
            self.assertIn("date_progress", status_payload["summary"])
            self.assertIn("backfill_status", status_payload["summary"])
            self.assertIn("dzb", status_payload["summary"]["progress"])
            self.assertEqual(status_payload["summary"]["count_dzb"], 0)
            self.assertEqual(
                status_payload["summary"]["upload_stats"]["ccdi"]["uploaded"], 1
            )
            self.assertEqual(
                status_payload["summary"]["upload_stats"]["ccdi"]["with_doc_id"], 0
            )
            self.assertIn("backup", status_payload)
            backup_leaf = root / "备份源" / "二级" / "三级"
            backup_leaf.mkdir(parents=True)
            (backup_leaf / "a.pdf").write_bytes(b"pdf")
            scan_response = client.post(
                "/api/backup/scan", json={"root": str(root / "备份源")}
            )
            self.assertEqual(scan_response.status_code, 200)
            self.assertEqual(scan_response.get_json()["total_dirs"], 1)
            repair_response = client.post("/api/repair_paths", json={})
            self.assertEqual(repair_response.status_code, 200)
            self.assertIn("repaired", repair_response.get_json())
            with patch.object(
                controller, "start_crawl", return_value={"started": True}
            ) as start_crawl:
                crawl_response = client.post("/api/crawl", json={"source": "dzb"})
            self.assertEqual(crawl_response.status_code, 200)
            start_crawl.assert_called_once_with("dzb")
            bad_source = client.post("/api/crawl", json={"source": "nope"})
            self.assertEqual(bad_source.status_code, 400)
            with patch.object(
                controller, "start_crawl", return_value={"started": True}
            ) as start_multi:
                multi = client.post(
                    "/api/crawl", json={"sources": ["ccdi", "dzb"]}
                )
            self.assertEqual(multi.status_code, 200)
            start_multi.assert_called_once_with(sources=["ccdi", "dzb"])
            empty = client.post("/api/crawl", json={"sources": []})
            self.assertEqual(empty.status_code, 400)
            with patch.object(
                controller, "start_upload", return_value={"started": True}
            ) as start_upload:
                upload_response = client.post(
                    "/api/upload", json={"sources": ["ccdi", "dzb"]}
                )
            self.assertEqual(upload_response.status_code, 200)
            start_upload.assert_called_once_with(sources=["ccdi", "dzb"])
            bad_upload = client.post("/api/upload", json={"sources": []})
            self.assertEqual(bad_upload.status_code, 400)
            switched = client.post(
                "/api/settings", json={"task_mode": "upload_only"}
            )
            self.assertEqual(switched.status_code, 200)
            self.assertEqual(
                switched.get_json()["settings"]["task_mode"], "upload_only"
            )
            self.assertEqual(
                client.get("/api/status").get_json()["settings"]["task_mode"],
                "upload_only",
            )
            payload = client.get("/api/files").get_json()
            self.assertEqual(payload["total"], 2)
            self.assertEqual(len(payload["multi_versions"]), 1)
            family = payload["multi_versions"][0]
            self.assertEqual(family["latest_document_key"], "ccdi:2")
            self.assertEqual(len(family["versions"]), 2)
            with patch.object(
                controller,
                "cancel_all_parsing",
                return_value={
                    "cancelled": 3,
                    "datasets": {},
                    "errors": [],
                },
            ):
                response = client.post("/api/cancel_parsing")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["cancelled"], 3)


if __name__ == "__main__":
    unittest.main()
