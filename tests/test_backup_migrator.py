# -*- coding: utf-8 -*-
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from backup_migrator import BackupMigrationController, _file_info
from crawler_state import CrawlerState


class _FakeJob:
    def __init__(self, state, config):
        self.state = state
        self.config = config


def _controller(root: Path, *, dataset_name_ccdi: str = "中纪检"):
    state = CrawlerState(root / "state.json")
    config = {
        "ragflow": {
            "base_url": "http://example",
            "api_key": "key",
            "dataset_name_ccdi": dataset_name_ccdi,
            "dataset_name_bit": "校纪检",
        },
        "upload": {"max_parsing_documents": 30},
    }
    return BackupMigrationController(_FakeJob(state, config))


class BackupScanTests(unittest.TestCase):
    def test_scan_sorts_by_file_count_and_builds_dataset_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            small = root / "二级A" / "三级1"
            large = root / "二级A" / "三级2"
            empty = root / "二级B" / "空目录"
            for d in (small, large, empty):
                d.mkdir(parents=True)
            (small / "a.pdf").write_bytes(b"a")
            (large / "b.pdf").write_bytes(b"b")
            (large / "c.pdf").write_bytes(b"c")
            controller = _controller(root)
            result = controller.scan(str(root))
            self.assertEqual(result["total_dirs"], 3)
            self.assertEqual(
                [item["rel_path"] for item in result["dirs"]],
                ["二级B/空目录", "二级A/三级1", "二级A/三级2"],
            )
            self.assertEqual(
                result["dirs"][1]["dataset_name"], "备份-二级A-三级1"
            )

    def test_ccdi_directory_reuses_existing_dataset_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaf = root / "备份" / "中纪检"
            leaf.mkdir(parents=True)
            (leaf / "[1] 中国共产党纪律处分条例_20240101.pdf").write_bytes(b"pdf")
            controller = _controller(root)
            result = controller.scan(str(root))
            item = result["dirs"][0]
            self.assertEqual(item["source"], "ccdi")
            self.assertEqual(item["dataset_name"], "中纪检")

    def test_file_info_extracts_category_year_and_title(self):
        info = _file_info(
            Path("[党委文件][2026] 北京理工大学会议室使用管理办法.pdf")
        )
        self.assertEqual(info["name_category"], "党委文件")
        self.assertEqual(info["title"], "北京理工大学会议室使用管理办法")
        self.assertEqual(info["publish_date"], "2026")
        self.assertEqual(info["date_precision"], "year")

    def test_import_backup_files_registers_local_documents_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf = root / "中纪检" / "党章" / "纪律处分条例.pdf"
            pdf.parent.mkdir(parents=True)
            pdf.write_bytes(b"pdf")
            state = CrawlerState(root / "state.json")
            entry = {
                "path": str(pdf),
                "source": "ccdi",
                "title": "纪律处分条例",
                "category_path": "党章",
                "publish_date": "2024",
                "date_precision": "year",
            }
            first = state.import_backup_files([entry])
            second = state.import_backup_files([entry])
            self.assertEqual(first, second)
            docs = state.snapshot()["documents"]
            self.assertEqual(len(docs), 1)
            meta = next(iter(docs.values()))
            self.assertEqual(meta["source"], "ccdi")
            self.assertEqual(meta["title"], "纪律处分条例")
            self.assertEqual(meta["publish_date"], "2024")
            self.assertTrue(meta["imported_from_backup"])


class _FakeUploader:
    def __init__(self, *args, **kwargs):
        self.datasets = {}
        self.docs = {}
        self._seq = 0

    def ensure_dataset_id(self, name, configured_id="", **kwargs):
        dataset_id = f"ds-{name}"
        self.datasets[name] = dataset_id
        self.docs.setdefault(dataset_id, {})
        return dataset_id

    def list_document_objects(self, dataset_id):
        return [
            {"id": doc_id, "name": doc["name"], "run": doc["run"]}
            for doc_id, doc in self.docs.get(dataset_id, {}).items()
        ]

    def upload_documents_detailed(self, dataset_id, paths):
        result = []
        for path in paths:
            self._seq += 1
            doc_id = f"doc-{self._seq}"
            self.docs.setdefault(dataset_id, {})[doc_id] = {
                "name": Path(path).name,
                "run": "UNSTART",
            }
            result.append({"id": doc_id, "name": Path(path).name})
        return result

    def start_parsing(self, dataset_id, document_ids):
        for doc_id in document_ids:
            self.docs[dataset_id][doc_id]["run"] = "DONE"


class BackupRunTests(unittest.TestCase):
    def test_run_uploads_short_directories_first_and_registers_ccdi(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "backup"
            short = root / "教务" / "少"
            long = root / "教务" / "多"
            ccdi = root / "党务" / "中纪检"
            for folder in (short, long, ccdi):
                folder.mkdir(parents=True)
            (short / "a.pdf").write_bytes(b"a")
            (long / "b.pdf").write_bytes(b"b")
            (long / "c.pdf").write_bytes(b"c")
            (ccdi / "[1] 纪律处分条例_20240101.pdf").write_bytes(b"d")

            state = CrawlerState(Path(tmp) / "state.json")
            config = {
                "ragflow": {
                    "base_url": "http://example",
                    "api_key": "key",
                    "dataset_name_ccdi": "中纪检",
                },
                "upload": {"max_parsing_documents": 30, "parse_poll_seconds": 1},
            }
            controller = BackupMigrationController(_FakeJob(state, config))
            with patch("backup_migrator.RagflowKbUploader", _FakeUploader):
                controller.start(str(root))
                deadline = time.time() + 8
                while controller.status()["running"] and time.time() < deadline:
                    time.sleep(0.02)
            status = controller.status()
            self.assertFalse(status["running"])
            self.assertEqual(status["uploaded"], 4)
            self.assertEqual(status["parsed"], 4)
            self.assertEqual(status["failed"], 0)
            self.assertEqual(
                [item["rel_path"] for item in status["dirs"]],
                ["党务/中纪检", "教务/少", "教务/多"],
            )
            docs = state.snapshot()["documents"]
            self.assertEqual(len(docs), 1)
            meta = next(iter(docs.values()))
            self.assertEqual(meta["source"], "ccdi")
            self.assertEqual(meta["title"], "纪律处分条例")
            self.assertTrue(meta["uploaded_at"])
            self.assertTrue(meta["ragflow_document_id"])


if __name__ == "__main__":
    unittest.main()
