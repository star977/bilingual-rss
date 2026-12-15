#!/usr/bin/env python3
"""Zero-dependency bilingual title RSS generator for GitHub Actions + Pages.

Fetches RSS 2.0 / Atom 1.0 feeds configured in feeds.json, translates titles
(and optional short copyright-safe excerpts) with persistent caching, and
generates static RSS 2.0 XML files, a ready-to-import OPML 2.0 file, and a
minimal index.html landing page.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import datetime as dt
import email.utils
import gzip
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, List, Optional, Tuple

USER_AGENT = "bilingual-rss/1.0 (+https://github.com/star977/bilingual-rss)"
XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
XML_INVALID_BYTES_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

ATOM_NS = "http://www.w3.org/2005/Atom"
ET.register_namespace("atom", ATOM_NS)


@dataclasses.dataclass
class FeedEntry:
    title: str
    link: str
    guid: str
    guid_is_permalink: bool
    published: Optional[dt.datetime]
    author: str
    excerpt: str


def clean_xml_text(text: str) -> str:
    """Remove characters illegal in XML 1.0."""
    return XML_INVALID_RE.sub("", text or "")


def strip_html_excerpt(raw: str, max_chars: int = 220) -> str:
    """Convert raw HTML/text snippet into a compact plain-text excerpt."""
    if not raw:
        return ""
    text = HTML_TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = WHITESPACE_RE.sub(" ", text).strip()
    text = clean_xml_text(text)
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1].rsplit(" ", 1)[0]
    if len(cut) < max_chars // 2:
        cut = text[: max_chars - 1]
    return cut.rstrip(" ,;:-") + "…"


def is_mostly_chinese(text: str) -> bool:
    """Skip translation when text already contains substantial Chinese."""
    cleaned = WHITESPACE_RE.sub("", text or "")
    if not cleaned:
        return True
    cjk_count = len(CJK_RE.findall(cleaned))
    return (cjk_count / len(cleaned)) >= 0.30


def local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_datetime(raw: Optional[str]) -> Optional[dt.datetime]:
    """Parse RFC 2822 or ISO 8601 date strings into UTC-aware datetimes."""
    if not raw or not raw.strip():
        return None
    s = raw.strip()
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:
        pass

    iso = s[:-1] + "+00:00" if s.endswith("Z") else s
    # Handle fractional seconds with >6 digits if present
    iso = re.sub(r"(\.\d{6})\d+", r"\1", iso)
    try:
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:
        return None


def first_child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if local_tag(child.tag) in wanted:
            txt = "".join(child.itertext()).strip()
            if txt:
                return txt
    return ""


def parse_feed_xml(xml_bytes: bytes, max_items: int = 25, max_excerpt_chars: int = 220) -> Tuple[str, List[FeedEntry]]:
    """Parse RSS 2.0, Atom 1.0, or RDF/RSS 1.0 XML into FeedEntry objects."""
    # Strip UTF-8 BOM, invalid XML 1.0 control bytes, and leading garbage whitespace
    data = XML_INVALID_BYTES_RE.sub(b"", xml_bytes.lstrip(b"\xef\xbb\xbf \t\r\n"))
    root = ET.fromstring(data)
    root_name = local_tag(root.tag)

    entries: List[FeedEntry] = []
    feed_desc = ""

    if root_name == "feed":
        # Atom 1.0
        feed_desc = first_child_text(root, "subtitle", "tagline")
        for child in root:
            if local_tag(child.tag) != "entry":
                continue
            title = clean_xml_text(html.unescape(first_child_text(child, "title")))
            link = ""
            fallback_link = ""
            for sub in child:
                if local_tag(sub.tag) == "link":
                    href = (sub.attrib.get("href") or "").strip()
                    rel = (sub.attrib.get("rel") or "alternate").strip().lower()
                    if href and not fallback_link:
                        fallback_link = href
                    if href and rel == "alternate":
                        link = href
                        break
            link = link or fallback_link
            entry_id = first_child_text(child, "id") or link or title
            pub_raw = first_child_text(child, "published", "updated")
            author = ""
            for sub in child:
                if local_tag(sub.tag) == "author":
                    author = first_child_text(sub, "name") or "".join(sub.itertext()).strip()
                    if author:
                        break
            raw_excerpt = first_child_text(child, "summary", "content")
            excerpt = strip_html_excerpt(raw_excerpt, max_chars=max_excerpt_chars)
            if not title and not link:
                continue
            entries.append(
                FeedEntry(
                    title=title or "(Untitled)",
                    link=link,
                    guid=clean_xml_text(entry_id),
                    guid_is_permalink=entry_id.startswith(("http://", "https://")),
                    published=parse_datetime(pub_raw),
                    author=clean_xml_text(author),
                    excerpt=excerpt,
                )
            )
    else:
        # RSS 2.0 or RDF/RSS 1.0
        channel = None
        for child in root:
            if local_tag(child.tag) == "channel":
                channel = child
                break
        feed_desc = first_child_text(channel, "description") if channel is not None else ""
        item_parents = [channel] if channel is not None else []
        item_parents.append(root)
        seen_items = set()
        for parent in item_parents:
            for child in parent:
                if local_tag(child.tag) != "item":
                    continue
                if id(child) in seen_items:
                    continue
                seen_items.add(id(child))
                title = clean_xml_text(html.unescape(first_child_text(child, "title")))
                link = first_child_text(child, "link")
                guid_elem = None
                for sub in child:
                    if local_tag(sub.tag) == "guid":
                        guid_elem = sub
                        break
                if guid_elem is not None and (guid_elem.text or "").strip():
                    guid = guid_elem.text.strip()
                    is_pl = guid_elem.attrib.get("isPermaLink", "").lower()
                    guid_is_permalink = is_pl == "true" or (is_pl != "false" and guid.startswith(("http://", "https://")))
                else:
                    guid = link or title
                    guid_is_permalink = guid.startswith(("http://", "https://"))
                pub_raw = first_child_text(child, "pubdate", "date", "published", "updated")
                author = first_child_text(child, "creator", "author")
                raw_excerpt = first_child_text(child, "description", "summary", "encoded", "content")
                excerpt = strip_html_excerpt(raw_excerpt, max_chars=max_excerpt_chars)
                if not title and not link:
                    continue
                entries.append(
                    FeedEntry(
                        title=title or "(Untitled)",
                        link=link,
                        guid=clean_xml_text(guid),
                        guid_is_permalink=guid_is_permalink,
                        published=parse_datetime(pub_raw),
                        author=clean_xml_text(author),
                        excerpt=excerpt,
                    )
                )

    return clean_xml_text(feed_desc), entries[:max_items]


def fetch_url(url: str, timeout: int = 20, retries: int = 2) -> bytes:
    """Fetch URL bytes with gzip support and retries."""
    last_err: Optional[Exception] = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    assert last_err is not None
    raise last_err


class TranslationCache:
    """Persistent SHA-256 keyed translation cache."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: Dict[str, Dict[str, str]] = {}
        self.dirty = False
        self._lock = threading.Lock()
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
            except Exception as exc:
                print(f"[WARN] Could not parse cache {path}: {exc}", file=sys.stderr)

    @staticmethod
    def make_key(target_lang: str, text: str) -> str:
        return hashlib.sha256(f"{target_lang}|{text}".encode("utf-8")).hexdigest()[:24]

    def get(self, target_lang: str, text: str, preferred_provider: str) -> Optional[str]:
        with self._lock:
            entry = self.data.get(self.make_key(target_lang, text))
        if not entry or not entry.get("translated"):
            return None
        # If user upgraded to openai LLM, allow re-translating old google entries.
        if preferred_provider == "openai" and entry.get("provider") != "openai":
            return None
        return entry["translated"]

    def set(self, target_lang: str, text: str, translated: str, provider: str) -> None:
        key = self.make_key(target_lang, text)
        with self._lock:
            self.data[key] = {
                "translated": translated,
                "provider": provider,
            }
            self.dirty = True

    def save(self) -> None:
        with self._lock:
            if not self.dirty:
                return
            snapshot = json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            self.dirty = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(snapshot, encoding="utf-8")


class Translator:
    """Translates titles/excerpts via OpenAI-compatible LLM or free Google endpoint."""

    def __init__(self, target_lang: str, cache: TranslationCache) -> None:
        self.target_lang = target_lang
        self.cache = cache
        self.openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
        self.openai_base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        self.openai_model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
        explicit = os.environ.get("TRANSLATE_PROVIDER", "").strip().lower()
        if explicit in ("openai", "google", "none"):
            self.provider = explicit
        else:
            self.provider = "openai" if self.openai_key else "google"
        if self.provider == "openai" and not self.openai_key:
            print("[WARN] TRANSLATE_PROVIDER=openai but OPENAI_API_KEY is empty; falling back to google.", file=sys.stderr)
            self.provider = "google"

    def translate(self, text: str, is_title: bool = True) -> str:
        text = clean_xml_text(text).strip()
        if not text or self.provider == "none" or is_mostly_chinese(text):
            return text

        cached = self.cache.get(self.target_lang, text, self.provider)
        if cached:
            return cached

        translated: Optional[str] = None
        used_provider = self.provider

        if self.provider == "openai":
            translated = self._translate_openai(text, is_title=is_title)
            if not translated:
                print("[WARN] OpenAI translation failed; falling back to Google Translate.", file=sys.stderr)
                used_provider = "google"
                translated = self._translate_google(text)
        elif self.provider == "google":
            translated = self._translate_google(text)

        if translated:
            translated = postprocess_tech_zh(text, clean_xml_text(translated).strip())
            self.cache.set(self.target_lang, text, translated, used_provider)
            return translated
        return text

    def _translate_google(self, text: str) -> Optional[str]:
        params = urllib.parse.urlencode(
            {
                "client": "gtx",
                "sl": "auto",
                "tl": self.target_lang,
                "dt": "t",
                "q": text,
            }
        )
        url = f"https://translate.googleapis.com/translate_a/single?{params}"
        for attempt in range(3):
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                segments = payload[0] if isinstance(payload, list) and payload else []
                out = "".join(seg[0] for seg in segments if isinstance(seg, list) and seg and seg[0])
                if out.strip():
                    time.sleep(0.15)
                    return out.strip()
            except Exception as exc:
                if attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                else:
                    print(f"[WARN] Google Translate error: {exc}", file=sys.stderr)
        return None

    def _translate_openai(self, text: str, is_title: bool) -> Optional[str]:
        kind = "article title" if is_title else "brief article excerpt"
        system_prompt = (
            f"You translate technical English {kind}s into concise, natural Simplified Chinese ({self.target_lang}). "
            "Preserve well-known CS/AI acronyms and proper nouns (e.g. LLM, RL, Eval, Agent, MCP, API, Rust, SQL) "
            "when natural in Chinese tech writing. Output ONLY the translated text with no quotes or explanation."
        )
        body = json.dumps(
            {
                "model": self.openai_model,
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": text},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.openai_base}/chat/completions",
            data=body,
            headers={
                "Authorization": f"Bearer {self.openai_key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            content = payload["choices"][0]["message"]["content"].strip()
            return content.strip('"\'“”') if content else None
        except Exception as exc:
            print(f"[WARN] OpenAI-compatible translate error: {exc}", file=sys.stderr)
            return None


def postprocess_tech_zh(orig: str, translated: str) -> str:
    """Fix notorious machine-translation mistranslations of common CS/AI terms."""
    out = translated
    if re.search(r"\bLLMs?\b", orig) and not re.search(r"\b(law|legal|lawyer|jd|degree)\b", orig, re.I):
        out = out.replace("法学硕士", "LLM")
    return out


def format_bilingual_title(zh_title: str, orig_title: str, mode: str = "bilingual") -> str:
    zh = clean_xml_text(zh_title).strip()
    orig = clean_xml_text(orig_title).strip()
    if not zh or zh.lower() == orig.lower():
        return orig
    if mode == "zh_only":
        return zh
    return f"{zh} | {orig}"


def build_rss_xml(
    feed_cfg: Dict,
    entries: List[FeedEntry],
    translator: Translator,
    self_url: str,
    title_format: str,
    translate_excerpt: bool,
    now_utc: dt.datetime,
) -> Tuple[bytes, List[Tuple[str, str]]]:
    """Generate clean, copyright-safe bilingual RSS 2.0 XML bytes."""
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = clean_xml_text(feed_cfg["title"])
    ET.SubElement(channel, "link").text = feed_cfg["html_url"]
    ET.SubElement(channel, "description").text = (
        f"Bilingual title proxy for {feed_cfg['title']} (titles & brief excerpts only; click through to read full original articles)."
    )
    ET.SubElement(channel, "language").text = "zh-CN"
    ET.SubElement(channel, "lastBuildDate").text = email.utils.format_datetime(now_utc, usegmt=True)
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {"href": self_url, "rel": "self", "type": "application/rss+xml"},
    )

    preview_titles: List[Tuple[str, str]] = []

    def _translate_entry(entry: FeedEntry) -> Tuple[FeedEntry, str, str]:
        zh_t = translator.translate(entry.title, is_title=True)
        zh_e = translator.translate(entry.excerpt, is_title=False) if (translate_excerpt and entry.excerpt) else ""
        return entry, zh_t, zh_e

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        translated_entries = list(pool.map(_translate_entry, entries))

    for entry, zh_title, zh_excerpt in translated_entries:
        display_title = format_bilingual_title(zh_title, entry.title, mode=title_format)
        if len(preview_titles) < 3:
            preview_titles.append((display_title, entry.link))

        desc_parts: List[str] = []
        if entry.excerpt:
            if translate_excerpt and zh_excerpt and zh_excerpt != entry.excerpt:
                desc_parts.append(f"<p>{html.escape(zh_excerpt)}</p>")
            desc_parts.append(f'<p style="color:#666;">{html.escape(entry.excerpt)}</p>')
        if entry.link:
            safe_link = html.escape(entry.link, quote=True)
            desc_parts.append(f'<p><a href="{safe_link}">阅读原文 →</a>（在 NetNewsWire 中按 ⌘⇧O 可直接用浏览器沉浸式翻译精读）</p>')

        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = display_title
        if entry.link:
            ET.SubElement(item, "link").text = entry.link
        guid_el = ET.SubElement(
            item,
            "guid",
            {"isPermaLink": "true" if entry.guid_is_permalink else "false"},
        )
        guid_el.text = entry.guid
        if entry.published is not None:
            ET.SubElement(item, "pubDate").text = email.utils.format_datetime(entry.published, usegmt=True)
        if entry.author:
            ET.SubElement(item, "author").text = entry.author
        ET.SubElement(item, "description").text = "".join(desc_parts)

    ET.indent(rss, space="  ")
    xml_str = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="unicode") + "\n"
    return xml_str.encode("utf-8"), preview_titles


def build_opml(
    config: Dict,
    pages_base_url: str,
    now_utc: dt.datetime,
    available_slugs: Optional[set] = None,
) -> bytes:
    """Build OPML 2.0 combining translated HTTPS URLs and passthrough URLs."""
    opml = ET.Element("opml", {"version": "2.0"})
    head = ET.SubElement(opml, "head")
    ET.SubElement(head, "title").text = clean_xml_text(config.get("title", "Bilingual RSS Feeds"))
    ET.SubElement(head, "dateCreated").text = email.utils.format_datetime(now_utc, usegmt=True)
    body = ET.SubElement(opml, "body")

    categories: Dict[str, ET.Element] = {}
    base = pages_base_url.rstrip("/")

    for f in config["feeds"]:
        cat_name = f.get("category", "General")
        if cat_name not in categories:
            categories[cat_name] = ET.SubElement(body, "outline", {"text": cat_name, "title": cat_name})
        use_proxy = bool(f.get("translate", True)) and (
            available_slugs is None or f["slug"] in available_slugs
        )
        xml_url = f"{base}/feeds/{f['slug']}.xml" if use_proxy else f["xml_url"]
        ET.SubElement(
            categories[cat_name],
            "outline",
            {
                "type": "rss",
                "text": f["title"],
                "title": f["title"],
                "xmlUrl": xml_url,
                "htmlUrl": f["html_url"],
            },
        )

    ET.indent(opml, space="  ")
    xml_str = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(opml, encoding="unicode") + "\n"
    return xml_str.encode("utf-8")


def build_index_html(
    config: Dict,
    statuses: List[Dict],
    pages_base_url: str,
    provider: str,
    now_utc: dt.datetime,
) -> str:
    bjt = now_utc.astimezone(dt.timezone(dt.timedelta(hours=8)))
    base = pages_base_url.rstrip("/")
    rows = []
    for s in statuses:
        badge = "✅ 正常" if s["ok"] else ("⚠️ 沿用缓存" if s["fallback"] else "❌ 失败")
        mode_tag = "双语中转" if s["translate"] else "中文直连"
        rss_url = f"{base}/feeds/{s['slug']}.xml" if s["translate"] else s["xml_url"]
        latest = ""
        if s["previews"]:
            t, u = s["previews"][0]
            latest = f'<a href="{html.escape(u, quote=True)}" target="_blank" rel="noopener">{html.escape(t)}</a>'
        rows.append(
            f"<tr>"
            f"<td>{html.escape(s['category'])}</td>"
            f"<td><a href=\"{html.escape(s['html_url'], quote=True)}\" target=\"_blank\" rel=\"noopener\">{html.escape(s['title'])}</a></td>"
            f"<td>{mode_tag}</td>"
            f"<td>{badge}</td>"
            f"<td><a href=\"{html.escape(rss_url, quote=True)}\">RSS XML</a></td>"
            f"<td>{latest}</td>"
            f"</tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(config.get('title', 'Bilingual RSS'))}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 1080px; margin: 2rem auto; padding: 0 1rem; color: #1f2328; line-height: 1.6; }}
    .bar {{ background: #f6f8fa; border: 1px solid #d0d7de; border-radius: 8px; padding: 1rem 1.25rem; margin-bottom: 1.5rem; }}
    .btn {{ display: inline-block; background: #0969da; color: #fff; text-decoration: none; padding: 0.45rem 0.9rem; border-radius: 6px; font-weight: 600; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ border-bottom: 1px solid #d8dee4; padding: 0.6rem 0.5rem; text-align: left; vertical-align: top; }}
    th {{ background: #f6f8fa; }}
    code {{ background: #eff1f3; padding: 0.1rem 0.3rem; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>{html.escape(config.get('title', 'Bilingual RSS'))}</h1>
  <div class="bar">
    <p><a class="btn" href="./bilingual-feeds.opml" download>下载双语 OPML（可直接导入 NetNewsWire / Reeder）</a></p>
    <p>最近更新：<code>{bjt.strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)</code> · 翻译引擎：<code>{html.escape(provider)}</code> · 仅转译标题与极短摘录，精读请跳转原文。</p>
  </div>
  <table>
    <thead>
      <tr><th>分组</th><th>信源</th><th>模式</th><th>状态</th><th>订阅地址</th><th>最新双语标题</th></tr>
    </thead>
    <tbody>
      {''.join(rows)}
    </tbody>
  </table>
</body>
</html>
"""


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build bilingual RSS XML feeds and OPML.")
    parser.add_argument("--config", default="feeds.json", help="Path to feeds.json")
    parser.add_argument("--output", default="site", help="Output directory for GitHub Pages")
    parser.add_argument("--cache", default="cache/translations.json", help="Persistent translation cache file")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("PAGES_BASE_URL", "https://star977.github.io/bilingual-rss"),
        help="Public HTTPS base URL of GitHub Pages site",
    )
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    output_dir = Path(args.output)
    feeds_dir = output_dir / "feeds"
    feeds_dir.mkdir(parents=True, exist_ok=True)

    config = json.loads(config_path.read_text(encoding="utf-8"))
    target_lang = config.get("target_lang", "zh-CN")
    title_format = config.get("title_format", "bilingual")
    translate_excerpt = bool(config.get("translate_excerpt", True))
    max_items = int(config.get("max_items_per_feed", 25))
    max_excerpt_chars = int(config.get("max_excerpt_chars", 220))
    base_url = args.base_url.rstrip("/")

    cache = TranslationCache(Path(args.cache))
    translator = Translator(target_lang=target_lang, cache=cache)
    now_utc = dt.datetime.now(dt.timezone.utc)

    statuses: List[Dict] = []
    translated_total = 0
    translated_ok = 0

    for feed_cfg in config["feeds"]:
        slug = feed_cfg["slug"]
        should_translate = bool(feed_cfg.get("translate", True))
        if not should_translate:
            statuses.append(
                {
                    **feed_cfg,
                    "ok": True,
                    "fallback": False,
                    "previews": [],
                }
            )
            continue

        translated_total += 1
        self_url = f"{base_url}/feeds/{slug}.xml"
        out_xml_path = feeds_dir / f"{slug}.xml"

        try:
            raw = fetch_url(feed_cfg["xml_url"])
            _, entries = parse_feed_xml(raw, max_items=max_items, max_excerpt_chars=max_excerpt_chars)
            if not entries:
                raise ValueError("Feed returned 0 entries")
            xml_bytes, previews = build_rss_xml(
                feed_cfg=feed_cfg,
                entries=entries,
                translator=translator,
                self_url=self_url,
                title_format=title_format,
                translate_excerpt=translate_excerpt,
                now_utc=now_utc,
            )
            # Validate output XML before writing
            ET.fromstring(xml_bytes)
            out_xml_path.write_bytes(xml_bytes)
            cache.save()
            translated_ok += 1
            print(f"[OK] {slug}: {len(entries)} items -> {previews[0][0] if previews else ''}")
            statuses.append({**feed_cfg, "ok": True, "fallback": False, "previews": previews})
        except Exception as exc:
            print(f"[WARN] {slug} failed ({exc}); attempting fallback...", file=sys.stderr)
            fallback_ok = False
            if out_xml_path.exists():
                fallback_ok = True
            else:
                try:
                    prev = fetch_url(self_url, timeout=10, retries=0)
                    ET.fromstring(prev)
                    out_xml_path.write_bytes(prev)
                    fallback_ok = True
                except Exception:
                    fallback_ok = False
            statuses.append({**feed_cfg, "ok": False, "fallback": fallback_ok, "previews": []})

    available_slugs = {s["slug"] for s in statuses if s["translate"] and (s["ok"] or s["fallback"])}
    opml_bytes = build_opml(config, base_url, now_utc, available_slugs=available_slugs)
    ET.fromstring(opml_bytes)
    (output_dir / "bilingual-feeds.opml").write_bytes(opml_bytes)

    index_html = build_index_html(config, statuses, base_url, translator.provider, now_utc)
    (output_dir / "index.html").write_text(index_html, encoding="utf-8")

    # Disable Jekyll processing on GitHub Pages
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

    cache.save()
    print(f"Done: {translated_ok}/{translated_total} English feeds built. Provider={translator.provider}, cache_entries={len(cache.data)}")
    return 0 if (translated_total == 0 or translated_ok > 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
