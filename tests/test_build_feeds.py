#!/usr/bin/env python3
"""Unit tests for build_feeds.py (pure stdlib)."""

import datetime as dt
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build_feeds as bf


SAMPLE_ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example Atom</title>
  <entry>
    <title>Formal Methods &amp; Theater</title>
    <id>tag:example.com,2026:1</id>
    <link rel="self" href="https://example.com/atom/1" />
    <link rel="alternate" href="https://example.com/posts/formal-methods" />
    <published>2026-12-10T08:00:00Z</published>
    <author><name>Hillel Wayne</name></author>
    <summary type="html">&lt;p&gt;A &lt;b&gt;short&lt;/b&gt; summary about formal verification.&lt;/p&gt;</summary>
  </entry>
</feed>
"""

SAMPLE_RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Example RSS</title>
    <description>Demo</description>
    <item>
      <title>Lessons from 12 Evals\x0b</title>
      <link>https://example.com/evals</link>
      <guid isPermaLink="false">eval-12</guid>
      <pubDate>Sat, 12 Dec 2026 10:00:00 +0000</pubDate>
      <dc:creator>Eugene Yan</dc:creator>
      <description><![CDATA[<p>Evaluation lessons learned in production LLM pipelines.</p>]]></description>
    </item>
  </channel>
</rss>
"""


class DummyTranslator:
    provider = "dummy"

    def translate(self, text: str, is_title: bool = True) -> str:
        return f"译:{text}"


class TestBuildFeeds(unittest.TestCase):
    def test_parse_atom(self) -> None:
        _, entries = bf.parse_feed_xml(SAMPLE_ATOM)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e.title, "Formal Methods & Theater")
        self.assertEqual(e.link, "https://example.com/posts/formal-methods")
        self.assertEqual(e.guid, "tag:example.com,2026:1")
        self.assertFalse(e.guid_is_permalink)
        self.assertEqual(e.author, "Hillel Wayne")
        self.assertEqual(e.excerpt, "A short summary about formal verification.")
        self.assertEqual(e.published, dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.timezone.utc))

    def test_parse_rss_and_sanitize_control_chars(self) -> None:
        _, entries = bf.parse_feed_xml(SAMPLE_RSS)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e.title, "Lessons from 12 Evals")
        self.assertEqual(e.guid, "eval-12")
        self.assertFalse(e.guid_is_permalink)
        self.assertEqual(e.author, "Eugene Yan")

        xml_bytes, previews = bf.build_rss_xml(
            feed_cfg={"title": "Eugene Yan", "html_url": "https://eugeneyan.com/"},
            entries=entries,
            translator=DummyTranslator(),
            self_url="https://star977.github.io/bilingual-rss/feeds/eugene-yan.xml",
            title_format="bilingual",
            translate_excerpt=True,
            now_utc=dt.datetime(2026, 12, 15, 6, 0, tzinfo=dt.timezone.utc),
        )
        root = ET.fromstring(xml_bytes)
        item_title = root.find("./channel/item/title").text
        self.assertEqual(item_title, "译:Lessons from 12 Evals | Lessons from 12 Evals")
        self.assertEqual(previews[0][1], "https://example.com/evals")

    def test_is_mostly_chinese(self) -> None:
        self.assertTrue(bf.is_mostly_chinese("科技爱好者周刊（第 423 期）"))
        self.assertFalse(bf.is_mostly_chinese("New paper: Emerging trends in AI agent evaluation"))

    def test_postprocess_tech_zh(self) -> None:
        self.assertEqual(
            bf.postprocess_tech_zh("How US and Chinese LLMs Build on Each Other", "美国和中国的法学硕士如何相互促进"),
            "美国和中国的LLM如何相互促进",
        )
        self.assertEqual(
            bf.postprocess_tech_zh("Law school LLM degree", "法学院法学硕士学位"),
            "法学院法学硕士学位",
        )

    def test_cache_and_provider_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "translations.json"
            c = bf.TranslationCache(p)
            c.set("zh-CN", "Hello world", "你好世界", "google")
            c.save()

            c2 = bf.TranslationCache(p)
            self.assertEqual(c2.get("zh-CN", "Hello world", "google"), "你好世界")
            self.assertIsNone(c2.get("zh-CN", "Hello world", "openai"))

            c2.set("zh-CN", "Hello world", "你好，世界", "openai")
            self.assertEqual(c2.get("zh-CN", "Hello world", "openai"), "你好，世界")

    def test_build_opml(self) -> None:
        cfg = {
            "title": "Test OPML",
            "feeds": [
                {
                    "slug": "a",
                    "category": "01_AI",
                    "title": "Feed A",
                    "xml_url": "https://a.example/feed",
                    "html_url": "https://a.example/",
                    "translate": True,
                },
                {
                    "slug": "b",
                    "category": "02_ZH",
                    "title": "Feed B",
                    "xml_url": "https://b.example/rss.xml",
                    "html_url": "https://b.example/",
                    "translate": False,
                },
            ],
        }
        opml_bytes = bf.build_opml(
            cfg,
            "https://star977.github.io/bilingual-rss",
            dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc),
            available_slugs={"a"},
        )
        root = ET.fromstring(opml_bytes)
        outlines = root.findall(".//outline[@type='rss']")
        self.assertEqual(len(outlines), 2)
        self.assertEqual(outlines[0].attrib["xmlUrl"], "https://star977.github.io/bilingual-rss/feeds/a.xml")
        self.assertEqual(outlines[1].attrib["xmlUrl"], "https://b.example/rss.xml")

        # Missing proxy slug falls back to original xml_url instead of dead 404 link
        opml_fallback = bf.build_opml(
            cfg,
            "https://star977.github.io/bilingual-rss",
            dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc),
            available_slugs=set(),
        )
        fb_outlines = ET.fromstring(opml_fallback).findall(".//outline[@type='rss']")
        self.assertEqual(fb_outlines[0].attrib["xmlUrl"], "https://a.example/feed")


if __name__ == "__main__":
    unittest.main()
