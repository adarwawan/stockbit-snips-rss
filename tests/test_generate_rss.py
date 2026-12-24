import datetime as dt
import gzip
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import generate_rss

NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
}


class TestHelpers(unittest.TestCase):
    def test_clean_html_strips_wrappers_styles_and_scripts(self) -> None:
        raw = (
            '<div class="sqs-layout" data-layout-label="Post Body">'
            '<style>.x { color: red; }</style>'
            '<script>alert(1)</script>'
            '<div class="sqs-code-container" data-localized="{}">'
            '<p style="font-size: 12px">Halo <a href="/snips-terbaru/foo" onclick="evil()">link</a></p>'
            '<img src="//example.com/a.png" style="width:100%" alt="Chart">'
            '</div></div>'
        )
        cleaned = generate_rss._clean_html(raw)
        self.assertNotIn("sqs-layout", cleaned)
        self.assertNotIn("sqs-code-container", cleaned)
        self.assertNotIn("<style", cleaned)
        self.assertNotIn("<script", cleaned)
        self.assertNotIn("onclick", cleaned)
        self.assertNotIn("style=", cleaned)
        self.assertIn('href="https://snips.stockbit.com/snips-terbaru/foo"', cleaned)
        self.assertIn('src="https://example.com/a.png"', cleaned)
        self.assertIn('alt="Chart"', cleaned)

    def test_html_to_text_truncates_cleanly(self) -> None:
        text = generate_rss._html_to_text("<p>Hello <b>world</b> from Stockbit Snips.</p>", max_len=20)
        self.assertTrue(text.endswith("…"))
        self.assertLessEqual(len(text), 20)

    def test_cdata_escapes_terminator_and_control_chars(self) -> None:
        out = generate_rss._cdata("abc]]>def\x00\x07ghi")
        self.assertEqual(out, "<![CDATA[abc]]]]><![CDATA[>defghi]]>")

    def test_match_tickers(self) -> None:
        item = {
            "tags": ["bbri", "snips"],
            "title": "Rekap Dividen BBCA",
            "body": '<a href="https://stockbit.com/symbol/BMRI">$BMRI</a> dan $TLKM',
        }
        self.assertEqual(
            generate_rss._match_tickers(item, ["BBRI", "BBCA", "BMRI", "TLKM", "ASII"]),
            ["BBRI", "BBCA", "BMRI", "TLKM"],
        )

    def test_match_tickers_respects_word_boundaries(self) -> None:
        item = {"tags": [], "title": "BBRIS news", "body": "$BBRIS"}
        self.assertEqual(generate_rss._match_tickers(item, ["BBRI"]), [])

    def test_parse_csv_empty_string(self) -> None:
        self.assertEqual(generate_rss._parse_csv(""), [])
        self.assertEqual(generate_rss._parse_csv(None), [])
        self.assertEqual(generate_rss._parse_csv(" BBRI, , BBCA "), ["BBRI", "BBCA"])

    def test_write_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "feed.xml"
            generate_rss.write_atomic(target, "<rss/>")
            self.assertEqual(target.read_text(encoding="utf-8"), "<rss/>")

    def test_fetch_json_decompresses_gzip(self) -> None:
        payload = json.dumps({"items": [{"title": "Halo 🏦"}]}).encode("utf-8")
        compressed = gzip.compress(payload)
        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.read.return_value = compressed
        fake_resp.headers.get.side_effect = lambda key, default=None: "gzip" if key == "Content-Encoding" else default
        fake_resp.headers.get_content_charset.return_value = "utf-8"

        with mock.patch("urllib.request.urlopen", return_value=fake_resp) as mocked_open:
            data = generate_rss._fetch_json("https://example.com/test?format=json", timeout=5)
        self.assertEqual(data, {"items": [{"title": "Halo 🏦"}]})
        req = mocked_open.call_args.args[0]
        self.assertEqual(req.headers.get("Accept-encoding"), "gzip")

    def test_daily_schedule(self) -> None:
        self.assertEqual(generate_rss._parse_schedule_time("17:00"), (17, 0))
        for bad in ("24:00", "17:60", "5pm"):
            with self.assertRaises(ValueError):
                generate_rss._parse_schedule_time(bad)
        for hour, expected_day in ((16, 24), (17, 25), (18, 25)):
            now = dt.datetime(2026, 12, 24, hour, 0).astimezone()
            _, target = generate_rss._seconds_until_next_run(17, 0, now)
            self.assertEqual((target.day, target.hour, target.minute), (expected_day, 17, 0))


class TestBuildRss(unittest.TestCase):
    def _sample_items(self) -> dict[str, list[dict]]:
        return {
            "snips-terbaru": [
                {
                    "id": "1",
                    "title": "🏦 BBCA &amp; BBRI Update",
                    "fullUrl": "/snips-terbaru/bbca-bbri",
                    "publishOn": 1798025421000,
                    "updatedOn": 1798025423000,
                    "author": {"displayName": "Stockbit Investment Research"},
                    "assetUrl": "https://images.squarespace-cdn.com/content/cover.png",
                    "categories": None,
                    "tags": ["snips"],
                    "excerpt": "<p>Ringkasan BBCA &amp; BBRI.</p>",
                    "body": '<p>Bank (<a href="https://stockbit.com/symbol/BBRI">$BBRI</a>)</p>',
                },
                {
                    "id": "2",
                    "title": "⛏️ DEWA Guidance",
                    "fullUrl": "/snips-terbaru/dewa",
                    "publishOn": 1797939944000,
                    "updatedOn": 1797939944000,
                    "author": {"displayName": "Stockbit"},
                    "categories": [],
                    "tags": ["snips"],
                    "excerpt": "",
                    "body": "<p>Target volume DEWA naik.</p>",
                },
            ],
            "stockbit-research": [
                {
                    "id": "1",  # duplicate ID should be deduplicated
                    "title": "Duplicate",
                    "fullUrl": "/snips-terbaru/bbca-bbri",
                    "publishOn": 1798025421000,
                },
                {
                    "id": "3",
                    "title": "BBRI 5M26 Earnings",
                    "fullUrl": "/stockbit-research/bbri-5m26",
                    "publishOn": 1797855709000,
                    "updatedOn": 1797855709000,
                    "author": {"displayName": "Research"},
                    "tags": ["BBRI"],
                    "excerpt": "",
                    "body": "<p>Laba bersih tumbuh 10% YoY.</p>",
                },
            ],
        }

    def test_build_rss_merges_dedupes_and_fixes_entities(self) -> None:
        data = self._sample_items()

        def fake_fetch(collection, limit=20, timeout=20, max_pages=5, tag=None):
            items = data.get(collection, [])
            if tag:
                items = [it for it in items if tag in (it.get("tags") or [])]
            return collection, [dict(it, _collection_slug=collection) for it in items]

        with mock.patch.object(generate_rss, "fetch_collection_items", side_effect=fake_fetch):
            xml_str = generate_rss.build_rss(
                collections=["snips-terbaru", "stockbit-research"],
                feed_url="https://example.com/feed.xml",
            )

        root = ET.fromstring(xml_str)
        ch = root.find("channel")
        self.assertIsNotNone(ch)
        assert ch is not None
        self.assertEqual(ch.findtext("language"), "id")
        self.assertIsNotNone(ch.find("atom:link", NS))
        items = ch.findall("item")
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].findtext("title"), "🏦 BBCA & BBRI Update")
        self.assertEqual(items[0].findtext("description"), "Ringkasan BBCA & BBRI.")
        enc = items[0].find("enclosure")
        self.assertIsNotNone(enc)
        assert enc is not None
        self.assertEqual(enc.attrib["type"], "image/png")
        # Fallback description from body when excerpt is empty
        self.assertEqual(items[1].findtext("description"), "Target volume DEWA naik.")

    def test_build_rss_ticker_filter_combines_tag_and_body_scan(self) -> None:
        data = self._sample_items()

        def fake_fetch(collection, limit=20, timeout=20, max_pages=5, tag=None):
            items = data.get(collection, [])
            if tag:
                items = [it for it in items if tag in (it.get("tags") or [])]
            return collection, [dict(it, _collection_slug=collection) for it in items]

        with mock.patch.object(generate_rss, "fetch_collection_items", side_effect=fake_fetch):
            xml_str = generate_rss.build_rss(
                collections=["snips-terbaru", "stockbit-research"],
                tickers=["bbri"],
            )

        root = ET.fromstring(xml_str)
        items = root.findall("./channel/item")
        titles = [it.findtext("title") for it in items]
        self.assertEqual(titles, ["🏦 BBCA & BBRI Update", "BBRI 5M26 Earnings"])
        self.assertIn("tickers: BBRI", root.findtext("./channel/title") or "")


if __name__ == "__main__":
    unittest.main()
