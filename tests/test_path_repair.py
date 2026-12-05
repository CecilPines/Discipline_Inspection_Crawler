# -*- coding: utf-8 -*-
import tempfile
import unittest
from pathlib import Path

from crawler_state import CrawlerState


class PathRepairTests(unittest.TestCase):
    def test_rebases_windows_path_to_current_output_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "中纪检" / "党内法规制度" / "党章" / "file.pdf"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"pdf")
            state = CrawlerState(root / "state.json")
            state.register_document(
                "ccdi:1",
                source="ccdi",
                title="党章",
                url="https://example/1",
                pdf_path=r"C:\Users\old\data\regulations\中纪检\党内法规制度\党章\file.pdf",
                category_path="党内法规制度/党章",
                publish_date="2024",
            )
            result = state.repair_local_paths(root)
            self.assertEqual(result["repaired"], 1)
            self.assertEqual(result["by_source"]["ccdi"], 1)
            meta = state.snapshot()["documents"]["ccdi:1"]
            self.assertEqual(meta["pdf_path"], str(target.resolve()))

    def test_dzb_external_root_is_used_when_project_copy_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "data" / "regulations"
            external = root / "server" / "党办规范"
            target = external / "党委文件" / "办法.pdf"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"pdf")
            state = CrawlerState(output / "state.json")
            state.register_document(
                "dzb:1",
                source="dzb",
                title="办法",
                url="https://example/1",
                pdf_path=r"D:\old\党办规范\党委文件\办法.pdf",
                category_path="党委文件",
                publish_date="2026",
            )
            result = state.repair_local_paths(
                output, extra_roots={"dzb": [external]}
            )
            self.assertEqual(result["repaired"], 1)
            meta = state.snapshot()["documents"]["dzb:1"]
            self.assertEqual(meta["pdf_path"], str(target.resolve()))

    def test_unresolved_path_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "state.json")
            state.register_document(
                "bit:1",
                source="bit",
                title="找不到",
                url="https://example/1",
                pdf_path=r"C:\missing\校纪检\a.pdf",
                publish_date="2024",
            )
            result = state.repair_local_paths(root)
            self.assertEqual(result["repaired"], 0)
            self.assertEqual(result["unresolved_count"], 1)


if __name__ == "__main__":
    unittest.main()
