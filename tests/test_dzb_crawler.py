from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crawl_dzb_regulations import (
    DzbAttachmentMissing,
    DzbItem,
    crawl_dzb_regulations,
    download_pdf,
    dzb_filename,
    fetch_catalog,
)
from crawler_state import CrawlerState


class DzbFilenameTests(unittest.TestCase):
    def test_filename_contains_category_and_year(self):
        item = DzbItem(
            article_id="abc",
            title="北京理工大学智算平台管理办法",
            category="行政文件",
            year=2026,
        )
        self.assertEqual(
            dzb_filename(item),
            "[行政文件][2026] 北京理工大学智算平台管理办法.pdf",
        )

    def test_filename_sanitizes_illegal_characters(self):
        item = DzbItem(
            article_id="abc",
            title="关于调整/聘任有关重点实验室主任的通知",
            category="校发文件",
            year=2019,
        )
        name = dzb_filename(item)
        self.assertNotIn("/", name)
        self.assertIn("／", name)
        self.assertTrue(name.startswith("[校发文件][2019] "))
        self.assertTrue(name.endswith(".pdf"))

    def test_unknown_year_is_marked(self):
        item = DzbItem(article_id="abc", title="标题", category="其他", year=0)
        self.assertIn("[年份未知]", dzb_filename(item))


class DzbCatalogTests(unittest.TestCase):
    def test_unfiltered_rows_get_year_from_year_filter(self):
        rows = [
            {"articleID": "a1", "title": "文件一", "wjzl": "党委文件"},
            {"articleID": "a2", "title": "文件二", "wjzl": "行政文件"},
        ]
        extra = {"articleID": "a3", "title": "新发布", "wjzl": "党办文件"}

        def fake_iter(payload, **_kwargs):
            year = payload.get("year")
            if year is None:
                return list(rows)
            if year == "2026年":
                return [rows[0], extra]
            if year == "2020年":
                return [rows[1]]
            return []

        with patch(
            "crawl_dzb_regulations._iter_search", side_effect=fake_iter
        ), patch(
            "crawl_dzb_regulations._search",
            return_value={"page": {"count": 3}},
        ):
            items, total = fetch_catalog()

        by_id = {item.article_id: item for item in items}
        self.assertEqual(total, 3)
        self.assertEqual(set(by_id), {"a1", "a2", "a3"})
        self.assertEqual(by_id["a1"].year, 2026)
        self.assertEqual(by_id["a1"].category, "党委文件")
        self.assertEqual(by_id["a2"].year, 2020)
        # 年份过滤里才出现的新条目也要补进目录，避免漏抓
        self.assertEqual(by_id["a3"].year, 2026)

    def test_empty_catalog_raises(self):
        with patch("crawl_dzb_regulations._iter_search", return_value=[]), patch(
            "crawl_dzb_regulations._search",
            return_value={"page": {"count": 0}},
        ):
            with self.assertRaises(RuntimeError):
                fetch_catalog()


class _FakeResponse:
    def __init__(self, content: bytes, content_type: str = "application/pdf"):
        self.content = content
        self.headers = {"Content-Type": content_type}
        self.status_code = 200

    def raise_for_status(self):
        return None


class _FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, *_args, **_kwargs):
        return self.response


class DzbDownloadTests(unittest.TestCase):
    def test_missing_attachment_is_reported(self):
        item = DzbItem("id", "标题", "党委文件", 2024)
        fake = _FakeSession(
            _FakeResponse(
                "<h1 style='color:red;'>当前附件不存在 ,请联系管理员~</h1>".encode(
                    "utf-8"
                ),
                "text/html",
            )
        )
        with tempfile.TemporaryDirectory() as tmp, patch(
            "crawl_dzb_regulations.time.sleep"
        ):
            with self.assertRaises(DzbAttachmentMissing):
                download_pdf(item, Path(tmp) / "x.pdf", session=fake)

    def test_valid_pdf_is_written_atomically(self):
        item = DzbItem("id", "标题", "党委文件", 2024)
        fake = _FakeSession(_FakeResponse(b"%PDF-1.6" + b"0" * 4096))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "x.pdf"
            download_pdf(item, dest, session=fake)
            self.assertTrue(dest.exists())
            self.assertEqual(dest.read_bytes()[:4], b"%PDF")
            self.assertFalse((Path(tmp) / "x.pdf.part").exists())


class DzbCrawlRegistrationTests(unittest.TestCase):
    def _item(self, title="测试文件", category="党委文件", year=2026):
        return DzbItem(
            article_id="guid-1",
            title=title,
            category=category,
            year=year,
        )

    def test_new_document_registers_category_path_and_year(self):
        item = self._item()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "state.json")

            def fake_download(_item, dest, **_kwargs):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"%PDF-1.6" + b"0" * 2048)

            with patch(
                "crawl_dzb_regulations.fetch_catalog",
                return_value=([item], 1),
            ), patch(
                "crawl_dzb_regulations.download_pdf", side_effect=fake_download
            ):
                new_count = crawl_dzb_regulations(
                    root, state, request_delay_seconds=0
                )

            self.assertEqual(new_count, 1)
            doc = state.snapshot()["documents"]["dzb:guid-1"]
            self.assertEqual(doc["source"], "dzb")
            self.assertEqual(doc["category_path"], "党办规范/党委文件")
            self.assertEqual(doc["publish_date"], "2026")
            self.assertEqual(doc["date_precision"], "year")
            self.assertTrue(Path(doc["pdf_path"]).exists())
            self.assertEqual(
                Path(doc["pdf_path"]).name,
                "[党委文件][2026] 测试文件.pdf",
            )
            self.assertTrue((root / "党办规范" / "党委文件").is_dir())
            # 8 个标准分类目录都应提前建好
            for name in ("校发文件", "纪委文件", "党办文件", "行政文件"):
                self.assertTrue((root / "党办规范" / name).is_dir())
            categories = state.snapshot()["progress"]["dzb"]["categories"]
            self.assertEqual(categories[0]["name"], "党委文件")
            self.assertEqual(categories[0]["total"], 1)
            self.assertEqual(categories[0]["crawled"], 1)
            self.assertEqual(categories[0]["status"], "done")

    def test_second_run_skips_download_when_signature_unchanged(self):
        item = self._item()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "state.json")

            def fake_download(_item, dest, **_kwargs):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"%PDF-1.6" + b"0" * 2048)

            with patch(
                "crawl_dzb_regulations.fetch_catalog",
                return_value=([item], 1),
            ), patch(
                "crawl_dzb_regulations.download_pdf", side_effect=fake_download
            ) as first_download:
                crawl_dzb_regulations(root, state, request_delay_seconds=0)
            self.assertEqual(first_download.call_count, 1)

            with patch(
                "crawl_dzb_regulations.fetch_catalog",
                return_value=([item], 1),
            ), patch(
                "crawl_dzb_regulations.download_pdf"
            ) as second_download:
                new_count = crawl_dzb_regulations(
                    root, state, request_delay_seconds=0
                )
            self.assertEqual(new_count, 0)
            second_download.assert_not_called()
            self.assertEqual(len(state.snapshot()["documents"]), 1)

    def test_title_change_creates_new_version(self):
        item = self._item()
        changed = DzbItem(
            article_id="guid-1",
            title="测试文件（修订）",
            category="党委文件",
            year=2026,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = CrawlerState(root / "state.json")

            def fake_download(_item, dest, **_kwargs):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"%PDF-1.6" + b"0" * 2048)

            with patch(
                "crawl_dzb_regulations.fetch_catalog",
                return_value=([item], 1),
            ), patch(
                "crawl_dzb_regulations.download_pdf", side_effect=fake_download
            ):
                crawl_dzb_regulations(root, state, request_delay_seconds=0)

            with patch(
                "crawl_dzb_regulations.fetch_catalog",
                return_value=([changed], 1),
            ), patch(
                "crawl_dzb_regulations.download_pdf", side_effect=fake_download
            ):
                new_count = crawl_dzb_regulations(
                    root, state, request_delay_seconds=0
                )

            self.assertEqual(new_count, 1)
            snap = state.snapshot()
            doc = snap["documents"]["dzb:guid-1"]
            self.assertEqual(doc["title"], "测试文件（修订）")
            # 本地保留旧版本文件，新版本另外落盘
            pdfs = list((root / "党办规范" / "党委文件").glob("*.pdf"))
            self.assertEqual(len(pdfs), 2)
            family = snap["version_indices"]["dzb"]
            self.assertTrue(
                any(len(entry["versions"]) == 2 for entry in family.values())
            )


if __name__ == "__main__":
    unittest.main()
