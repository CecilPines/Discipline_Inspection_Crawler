from __future__ import annotations

import unittest
from unittest.mock import patch

from crawl_bit_jwjc_regulations import BitListItem, collect_bit_pages


class BitPageCollectTests(unittest.TestCase):
    def test_slugs_are_grouped_by_web_page(self):
        page1 = [
            BitListItem("a", "第一页A", "https://example/a", "2024-01-01"),
            BitListItem("b", "第一页B", "https://example/b", "2024-01-02"),
        ]
        page2 = [
            BitListItem("c", "第二页C", "https://example/c", "2024-01-03"),
            # 与第一页重复的链接不应重复计数
            BitListItem("a", "第一页A", "https://example/a", "2024-01-01"),
        ]

        def fake_parse(_html):
            return page1 if _html == "page1" else page2

        with patch(
            "crawl_bit_jwjc_regulations._fetch_html",
            side_effect=lambda url: "page1" if url.endswith("index.htm") else "page2",
        ), patch(
            "crawl_bit_jwjc_regulations._list_page_urls",
            return_value=["https://example/index.htm", "https://example/index1.htm"],
        ), patch(
            "crawl_bit_jwjc_regulations._parse_declared_total",
            return_value=3,
        ), patch(
            "crawl_bit_jwjc_regulations._parse_list_page",
            side_effect=fake_parse,
        ):
            items, total, page_of_slug, page_totals = collect_bit_pages()

        self.assertEqual(total, 3)
        self.assertEqual([item.slug for item in items], ["a", "b", "c"])
        self.assertEqual(page_of_slug, {"a": 1, "b": 1, "c": 2})
        self.assertEqual(page_totals, {1: 2, 2: 1})


if __name__ == "__main__":
    unittest.main()
