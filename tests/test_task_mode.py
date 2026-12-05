from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crawler_state import CrawlerState
from main import JobController, _resolve_source_selection


def _config(root: Path) -> dict:
    return {
        "output_dir": str(root),
        "crawl": {},
        "upload": {"task_mode": "crawl_upload"},
        "ragflow": {"base_url": "", "api_key": ""},
        "schedule": {},
        "logging": {},
    }


class TaskModeTests(unittest.TestCase):
    def test_task_mode_setting_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            controller = JobController(state, _config(root))
            self.assertEqual(controller.get_settings()["task_mode"], "crawl_upload")

            settings = controller.set_settings(task_mode="upload_only")
            self.assertEqual(settings["task_mode"], "upload_only")
            self.assertEqual(controller.task_mode, "upload_only")
            with self.assertRaises(ValueError):
                controller.set_settings(task_mode="bad-mode")

    def test_start_crawl_dispatches_upload_only_without_crawling(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            controller = JobController(state, _config(root))
            controller.task_mode = "upload_only"
            with patch.object(
                controller, "start_upload_only", return_value={"started": True}
            ) as upload_only, patch.object(
                controller, "_run_crawl_with_upload"
            ) as crawl:
                result = controller.start_crawl()
            self.assertTrue(result["started"])
            upload_only.assert_called_once_with(
                sources=["ccdi", "bit", "dzb"]
            )
            crawl.assert_not_called()

    def test_upload_only_builds_index_then_uploads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            controller = JobController(state, _config(root))
            controller.task_mode = "upload_only"
            with patch.object(
                controller, "_version_index_is_ready", return_value=False
            ), patch.object(
                controller,
                "prepare_version_index_on_startup",
                return_value={"ready": True},
            ) as prepare, patch.object(controller, "_upload_blocking") as upload:
                controller.upload_only_sync()
            prepare.assert_called_once()
            upload.assert_called_once()
            self.assertFalse(controller._upload_running)

    def test_upload_only_reports_index_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            controller = JobController(state, _config(root))
            controller.task_mode = "upload_only"
            with patch.object(
                controller, "_version_index_is_ready", return_value=False
            ), patch.object(
                controller,
                "prepare_version_index_on_startup",
                return_value={"ready": False, "message": "索引失败"},
            ), patch.object(controller, "_upload_blocking") as upload:
                controller.upload_only_sync()
            upload.assert_not_called()
            progress = state.snapshot()["progress"]["upload"]
            self.assertEqual(progress["status"], "error")
            self.assertIn("索引失败", progress["message"])

    def test_crawl_only_skips_auto_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            controller = JobController(state, _config(root))
            controller.task_mode = "crawl_only"
            with patch.object(controller, "_crawl_blocking"), patch.object(
                controller, "_after_crawl"
            ), patch.object(
                controller, "_post_crawl_maintenance_and_upload"
            ) as post:
                controller.crawl_sync(source="ccdi")
            post.assert_called_once_with(
                "ccdi", was_first_run=True, allow_upload=False
            )


class SourceSelectionTests(unittest.TestCase):
    def test_resolve_single_and_multi_sources(self):
        self.assertEqual(
            _resolve_source_selection("all", None), ["ccdi", "bit", "dzb"]
        )
        self.assertEqual(_resolve_source_selection("bit", None), ["bit"])
        self.assertEqual(
            _resolve_source_selection(None, ["dzb", "ccdi"]), ["ccdi", "dzb"]
        )
        self.assertEqual(_resolve_source_selection(None, []), [])

    def test_test_scope_and_sources_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "crawler_state.json")
            controller = JobController(state, _config(root))
            settings = controller.set_settings(
                test_scope="selected", test_sources=["ccdi", "dzb"]
            )
            self.assertEqual(settings["test_scope"], "selected")
            self.assertEqual(settings["test_sources"], ["ccdi", "dzb"])
            self.assertEqual(controller.selected_test_sources(), ["ccdi", "dzb"])
            settings = controller.set_settings(test_scope="all")
            self.assertEqual(settings["test_sources"], ["ccdi", "bit", "dzb"])
            self.assertEqual(
                controller.selected_test_sources(), ["ccdi", "bit", "dzb"]
            )
            with self.assertRaises(ValueError):
                controller.set_settings(test_scope="selected", test_sources=[])

            settings = controller.set_settings(
                upload_scope="selected", upload_sources=["ccdi", "dzb"]
            )
            self.assertEqual(settings["upload_scope"], "selected")
            self.assertEqual(settings["upload_sources"], ["ccdi", "dzb"])
            self.assertEqual(controller.selected_upload_sources(), ["ccdi", "dzb"])
            settings = controller.set_settings(upload_scope="all")
            self.assertEqual(
                controller.selected_upload_sources(), ["ccdi", "bit", "dzb"]
            )
            with self.assertRaises(ValueError):
                controller.set_settings(upload_scope="selected", upload_sources=[])


if __name__ == "__main__":
    unittest.main()
