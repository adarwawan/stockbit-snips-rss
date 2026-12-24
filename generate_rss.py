#!/usr/bin/env python3
"""Generate a clean RSS 2.0 feed for Stockbit Snips (zero dependencies, Python 3.9+).

Stockbit Snips runs on Squarespace. While Squarespace exposes a native feed at
``https://snips.stockbit.com/<collection>?format=rss``, that feed strips emojis
from titles, serves a stale ``lastBuildDate``, omits cover images and tags, and
only covers a single collection per URL. This script uses Squarespace's
``?format=json`` endpoint instead and builds a clean, combined RSS 2.0 feed.

Examples:
    # Write a static feed file (great for cron + Nginx/Caddy)
    python3 generate_rss.py --output /var/www/feeds/stockbit-snips.xml

    # Combine multiple collections with up to 30 items per collection
    python3 generate_rss.py \
        --collections snips-terbaru,stockbit-research,unboxing,unboxing-ipo \
        --limit 30 \
        --feed-url https://example.com/stockbit-snips.xml \
        --output stockbit-snips.xml

    # Filter by Squarespace tags natively across collections
    python3 generate_rss.py \
        --collections stockbit-research,unboxing,ai-reports-stockbit \
        --tags BBRI,BBCA \
        --output my-tagged-stocks.xml

    # Filter by stock tickers (uses native ?tag=TICKER AND scans recent posts
    # for $TICKER / title / symbol links, covering snips-terbaru too!)
    python3 generate_rss.py \
        --collections snips-terbaru,stockbit-research,unboxing,ai-reports-stockbit \
        --tickers BBRI,BBCA,TLKM \
        --output my-portfolio.xml

    # Run a lightweight built-in HTTP server with in-memory caching
    python3 generate_rss.py --serve --host 127.0.0.1 --port 8080 --cache-seconds 900
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import gzip
import html
import html.parser
import json
import mimetypes
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from xml.sax.saxutils import escape as xml_escape
from xml.sax.saxutils import quoteattr

BASE_URL = "https://snips.stockbit.com"
USER_AGENT = "stockbit-snips-rss/1.0 (+https://snips.stockbit.com)"

KNOWN_COLLECTIONS = (
    "snips-terbaru",
    "stockbit-research",
    "unboxing",
    "unboxing-ipo",
    "ai-reports-stockbit",
    "investasi",
    "edukasi",
    "event",
    "fitur-stockbit",
)

# XML 1.0 forbids most C0 control characters except \t, \n, \r.
_INVALID_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s+")
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
_DROP_CONTENT_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "object", "template"})
_ALLOWED_ATTRS = {
    "a": frozenset({"href", "title"}),
    "img": frozenset({"src", "alt", "title", "width", "height"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan"}),
}
_BLOCK_TAGS_FOR_TEXT = frozenset({"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "blockquote"})


def _strip_invalid_xml(text: str) -> str:
    return _INVALID_XML_CHARS_RE.sub("", text)


def _cdata(text: str) -> str:
    cleaned = _strip_invalid_xml(text).replace("]]>", "]]]]><![CDATA[>")
    return f"<![CDATA[{cleaned}]]>"


def _xml_text(text: str) -> str:
    return xml_escape(_strip_invalid_xml(text))


def _xml_attr(value: str) -> str:
    return quoteattr(_strip_invalid_xml(value))


def _unescape_text(raw: Optional[str]) -> str:
    if not raw:
        return ""
    return html.unescape(raw).strip()


def _ms_to_datetime(ms: Optional[int]) -> Optional[dt.datetime]:
    if ms is None:
        return None
    try:
        return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _format_rfc2822(value: dt.datetime) -> str:
    return email.utils.format_datetime(value.astimezone(dt.timezone.utc), usegmt=False)


class _BodyCleaner(html.parser.HTMLParser):
    """Strip Squarespace layout wrappers, inline styles, scripts, and data-* noise."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth:
            return
        if t in {"div", "span", "section", "article"}:
            return
        allowed = _ALLOWED_ATTRS.get(t, frozenset())
        rendered_attrs: list[str] = []
        for k, v in attrs:
            kl = k.lower()
            if kl in allowed and v is not None:
                val = v.strip()
                if kl in {"href", "src"}:
                    val = _normalize_url(val)
                    if not val:
                        continue
                rendered_attrs.append(f" {kl}={quoteattr(val)}")
        if t in _VOID_TAGS:
            self.parts.append(f"<{t}{''.join(rendered_attrs)}>")
        else:
            self.parts.append(f"<{t}{''.join(rendered_attrs)}>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
            return
        if self._drop_depth or t in _VOID_TAGS or t in {"div", "span", "section", "article"}:
            return
        self.parts.append(f"</{t}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS or self._drop_depth:
            return
        if t in {"div", "span", "section", "article"}:
            return
        allowed = _ALLOWED_ATTRS.get(t, frozenset())
        rendered_attrs: list[str] = []
        for k, v in attrs:
            kl = k.lower()
            if kl in allowed and v is not None:
                val = v.strip()
                if kl in {"href", "src"}:
                    val = _normalize_url(val)
                    if not val:
                        continue
                rendered_attrs.append(f" {kl}={quoteattr(val)}")
        self.parts.append(f"<{t}{''.join(rendered_attrs)}>")

    def handle_data(self, data: str) -> None:
        if not self._drop_depth:
            self.parts.append(xml_escape(data))

    def handle_entityref(self, name: str) -> None:
        if not self._drop_depth:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._drop_depth:
            self.parts.append(f"&#{name};")

    def get_html(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "".join(self.parts)).strip()


class _TextExtractor(html.parser.HTMLParser):
    """Extract clean plain text from HTML for RSS <description>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            self._drop_depth += 1
        elif not self._drop_depth and t in _BLOCK_TAGS_FOR_TEXT:
            self.chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _DROP_CONTENT_TAGS:
            if self._drop_depth > 0:
                self._drop_depth -= 1
        elif not self._drop_depth and t in _BLOCK_TAGS_FOR_TEXT:
            self.chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._drop_depth:
            self.chunks.append(data)

    def get_text(self) -> str:
        return _WHITESPACE_RE.sub(" ", "".join(self.chunks)).strip()


def _normalize_url(url: str) -> str:
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return urllib.parse.urljoin(BASE_URL, url)
    lower = url.lower()
    if lower.startswith(("http://", "https://", "data:image/", "mailto:")):
        return url
    return ""


def _clean_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaner = _BodyCleaner()
    cleaner.feed(raw_html)
    cleaner.close()
    return cleaner.get_html()


def _html_to_text(raw_html: str, max_len: int = 400) -> str:
    if not raw_html:
        return ""
    extractor = _TextExtractor()
    extractor.feed(raw_html)
    extractor.close()
    text = extractor.get_text()
    if max_len and len(text) > max_len:
        cut = text[: max_len - 1].rsplit(" ", 1)[0]
        return (cut if cut else text[: max_len - 1]).rstrip(".,;:") + "…"
    return text


def _guess_image_mime(url: str) -> str:
    parsed_path = urllib.parse.urlparse(url).path
    mime, _ = mimetypes.guess_type(parsed_path)
    if mime and mime.startswith("image/"):
        return mime
    return "image/jpeg"


def _fetch_json(url: str, timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_bytes = resp.read()
        if (resp.headers.get("Content-Encoding") or "").lower().strip() == "gzip":
            raw_bytes = gzip.decompress(raw_bytes)
        charset = resp.headers.get_content_charset() or "utf-8"
        raw = raw_bytes.decode(charset, errors="replace")
    return json.loads(raw)


def fetch_collection_items(
    collection: str,
    limit: int = 20,
    timeout: int = 20,
    max_pages: int = 5,
    tag: Optional[str] = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch up to ``limit`` items from a Squarespace collection JSON endpoint."""
    slug = collection.strip().strip("/")
    if not slug or not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        raise ValueError(f"Invalid collection slug: {collection!r}")

    collected: list[dict[str, Any]] = []
    collection_title = slug
    offset: Optional[int] = None

    for _ in range(max_pages):
        params: dict[str, str] = {"format": "json"}
        if tag:
            params["tag"] = tag
        if offset is not None:
            params["offset"] = str(offset)
        url = f"{BASE_URL}/{slug}?{urllib.parse.urlencode(params)}"
        data = _fetch_json(url, timeout=timeout)

        if not collected:
            col_meta = data.get("collection") or {}
            collection_title = _unescape_text(col_meta.get("title")) or slug

        page_items = data.get("items") or []
        if not page_items:
            break
        for item in page_items:
            item_copy = dict(item)
            item_copy["_collection_slug"] = slug
            item_copy["_collection_title"] = collection_title
            collected.append(item_copy)
            if len(collected) >= limit:
                return collection_title, collected[:limit]

        pagination = data.get("pagination") or {}
        if not pagination.get("nextPage") or pagination.get("nextPageOffset") is None:
            break
        next_offset = pagination["nextPageOffset"]
        if next_offset == offset:
            break
        offset = next_offset

    return collection_title, collected


def _match_tickers(item: dict[str, Any], tickers: list[str]) -> list[str]:
    """Return tickers from ``tickers`` mentioned in tags, title, or body."""
    if not tickers:
        return []
    item_tags_upper = {
        _unescape_text(str(t)).upper() for t in (item.get("tags") or []) if t
    }
    title = _unescape_text(item.get("title"))
    body = item.get("body") or ""

    matched: list[str] = []
    for tk in tickers:
        if tk in item_tags_upper:
            matched.append(tk)
            continue
        if re.search(rf"(?<![A-Z0-9]){re.escape(tk)}(?![A-Z0-9])", title):
            matched.append(tk)
            continue
        if re.search(
            rf"(\${re.escape(tk)}(?![A-Z0-9])|stockbit\.com/symbol/{re.escape(tk)}(?![A-Z0-9]))",
            body,
        ):
            matched.append(tk)
    return matched


def build_rss(
    collections: list[str],
    limit_per_collection: int = 20,
    timeout: int = 20,
    feed_title: Optional[str] = None,
    feed_link: Optional[str] = None,
    feed_description: Optional[str] = None,
    feed_url: Optional[str] = None,
    language: str = "id",
    tags: Optional[list[str]] = None,
    tickers: Optional[list[str]] = None,
    scan_limit: int = 40,
) -> str:
    """Fetch the requested collections and return an RSS 2.0 XML string."""
    norm_tags = [t.strip() for t in (tags or []) if t.strip()]
    norm_tickers = [t.strip().lstrip("$").upper() for t in (tickers or []) if t.strip().lstrip("$")]

    all_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    col_titles: list[str] = []
    errors: list[str] = []
    max_pages = max(5, (max(limit_per_collection, scan_limit) + 19) // 20)

    def _add_item(item: dict[str, Any], matched_tickers: Optional[list[str]] = None) -> None:
        full_url = _normalize_url(item.get("fullUrl") or "")
        dedupe_key = str(item.get("id") or full_url)
        if not dedupe_key or dedupe_key in seen_keys:
            return
        seen_keys.add(dedupe_key)
        if matched_tickers:
            item["_matched_tickers"] = matched_tickers
        all_items.append(item)

    def _fetch_one_collection(col: str) -> tuple[bool, str, list[tuple[dict[str, Any], Optional[list[str]]]], Optional[str]]:
        col_items: list[tuple[dict[str, Any], Optional[list[str]]]] = []
        col_succeeded = False
        col_title = col
        try:
            if norm_tags:
                # Native Squarespace tag queries (?tag=...&format=json) — case-sensitive on server.
                for tag in norm_tags:
                    col_title, items = fetch_collection_items(
                        col,
                        limit=limit_per_collection,
                        timeout=timeout,
                        max_pages=max_pages,
                        tag=tag,
                    )
                    col_succeeded = True
                    for item in items:
                        if norm_tickers:
                            matched = _match_tickers(item, norm_tickers)
                            if not matched:
                                continue
                            col_items.append((item, matched))
                        else:
                            col_items.append((item, None))
            elif norm_tickers:
                # 1) Query native ?tag=<TICKER> to catch tagged historical posts (research, unboxing, AI reports).
                for tk in norm_tickers:
                    col_title, items = fetch_collection_items(
                        col,
                        limit=limit_per_collection,
                        timeout=timeout,
                        max_pages=max_pages,
                        tag=tk,
                    )
                    col_succeeded = True
                    for item in items:
                        col_items.append((item, _match_tickers(item, norm_tickers) or [tk]))
                # 2) Also scan recent untagged items (snips-terbaru stopped adding ticker tags in late 2025).
                effective_scan = max(scan_limit, limit_per_collection)
                col_title, recent_items = fetch_collection_items(
                    col,
                    limit=effective_scan,
                    timeout=timeout,
                    max_pages=max(5, (effective_scan + 19) // 20),
                )
                col_succeeded = True
                for item in recent_items:
                    matched = _match_tickers(item, norm_tickers)
                    if matched:
                        col_items.append((item, matched))
            else:
                col_title, items = fetch_collection_items(
                    col,
                    limit=limit_per_collection,
                    timeout=timeout,
                    max_pages=max_pages,
                )
                col_succeeded = True
                for item in items:
                    col_items.append((item, None))
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] failed to fetch collection {col!r}: {exc}", file=sys.stderr)
            return col_succeeded, col_title, col_items, f"{col}: {exc}"
        return col_succeeded, col_title, col_items, None

    if len(collections) > 1:
        with ThreadPoolExecutor(max_workers=min(len(collections), 5)) as pool:
            results = list(pool.map(_fetch_one_collection, collections))
    else:
        results = [_fetch_one_collection(col) for col in collections]

    for col_succeeded, col_title, col_items, err in results:
        if err:
            errors.append(err)
        for item, matched in col_items:
            _add_item(item, matched)
        if col_succeeded and col_title not in col_titles:
            col_titles.append(col_title)

    if not col_titles:
        raise RuntimeError(f"All collections failed to fetch: {'; '.join(errors)}")

    # Sort newest first by publishOn (fallback to updatedOn / addedOn).
    def _sort_key(item: dict[str, Any]) -> int:
        return int(item.get("publishOn") or item.get("updatedOn") or item.get("addedOn") or 0)

    all_items.sort(key=_sort_key, reverse=True)

    # Determine channel metadata.
    if not feed_title:
        if len(collections) == 1:
            feed_title = f"{col_titles[0]} - Stockbit Snips"
        else:
            feed_title = f"Stockbit Snips ({', '.join(col_titles)})"
        filters: list[str] = []
        if norm_tags:
            filters.append(f"tags: {', '.join(norm_tags)}")
        if norm_tickers:
            filters.append(f"tickers: {', '.join(norm_tickers)}")
        if filters:
            feed_title = f"{feed_title} [{'; '.join(filters)}]"

    if not feed_link:
        if len(collections) == 1 and len(norm_tags) == 1 and not norm_tickers:
            feed_link = f"{BASE_URL}/{collections[0].strip('/')}?{urllib.parse.urlencode({'tag': norm_tags[0]})}"
        elif len(collections) == 1:
            feed_link = f"{BASE_URL}/{collections[0].strip('/')}"
        else:
            feed_link = BASE_URL

    if not feed_description:
        feed_description = (
            "Market news snippets setiap hari, analisis pasar, dan riset saham dari Stockbit Snips."
        )

    latest_dt: Optional[dt.datetime] = None
    for item in all_items:
        ts = _ms_to_datetime(item.get("updatedOn") or item.get("publishOn") or item.get("addedOn"))
        if ts and (latest_dt is None or ts > latest_dt):
            latest_dt = ts
    build_dt = latest_dt or dt.datetime.now(tz=dt.timezone.utc)

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            '<rss version="2.0"'
            ' xmlns:content="http://purl.org/rss/1.0/modules/content/"'
            ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
            ' xmlns:atom="http://www.w3.org/2005/Atom"'
            ' xmlns:media="http://search.yahoo.com/mrss/">'
        ),
        "<channel>",
        f"<title>{_xml_text(feed_title)}</title>",
        f"<link>{_xml_text(feed_link)}</link>",
        f"<description>{_xml_text(feed_description)}</description>",
        f"<language>{_xml_text(language)}</language>",
        f"<lastBuildDate>{_format_rfc2822(build_dt)}</lastBuildDate>",
        "<generator>stockbit-snips-rss/1.0</generator>",
    ]

    if feed_url:
        lines.append(
            f'<atom:link href={_xml_attr(feed_url)} rel="self" type="application/rss+xml"/>'
        )

    for item in all_items:
        title = _unescape_text(item.get("title")) or "(Untitled)"
        link = _normalize_url(item.get("fullUrl") or "")
        if not link:
            continue
        author = _unescape_text((item.get("author") or {}).get("displayName"))
        pub_dt = _ms_to_datetime(item.get("publishOn") or item.get("addedOn") or item.get("updatedOn"))
        asset_url = _normalize_url(item.get("assetUrl") or "")

        cleaned_body = _clean_html(item.get("body") or "")
        excerpt_text = _html_to_text(item.get("excerpt") or "", max_len=500)
        description = excerpt_text or _html_to_text(cleaned_body, max_len=500)

        categories_seen: list[str] = []
        col_slug = item.get("_collection_slug")
        for cat in [
            col_slug,
            *(item.get("_matched_tickers") or []),
            *(item.get("categories") or []),
            *(item.get("tags") or []),
        ]:
            cat_text = _unescape_text(str(cat)) if cat else ""
            if cat_text and cat_text not in categories_seen:
                categories_seen.append(cat_text)

        lines.append("<item>")
        lines.append(f"<title>{_xml_text(title)}</title>")
        lines.append(f"<link>{_xml_text(link)}</link>")
        lines.append(f'<guid isPermaLink="true">{_xml_text(link)}</guid>')
        if pub_dt:
            lines.append(f"<pubDate>{_format_rfc2822(pub_dt)}</pubDate>")
        if author:
            lines.append(f"<dc:creator>{_xml_text(author)}</dc:creator>")
        for cat in categories_seen:
            lines.append(f"<category>{_xml_text(cat)}</category>")
        if asset_url:
            mime = _guess_image_mime(asset_url)
            lines.append(f'<enclosure url={_xml_attr(asset_url)} length="0" type={_xml_attr(mime)}/>')
            lines.append(
                f'<media:content url={_xml_attr(asset_url)} medium="image" type={_xml_attr(mime)}/>'
            )
        lines.append(f"<description>{_cdata(description)}</description>")
        if cleaned_body:
            lines.append(f"<content:encoded>{_cdata(cleaned_body)}</content:encoded>")
        lines.append("</item>")

    lines.append("</channel>")
    lines.append("</rss>")
    return "\n".join(lines) + "\n"


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _parse_collections(raw: str) -> list[str]:
    cols = [c.strip().strip("/") for c in raw.split(",") if c.strip().strip("/")]
    if not cols:
        raise ValueError("At least one collection must be specified.")
    return cols


def _parse_csv(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    return [c.strip() for c in raw.split(",") if c.strip()]


def _parse_schedule_time(raw: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", raw.strip())
    if not match:
        raise ValueError(f"Invalid daily schedule time {raw!r}; expected HH:MM (24-hour format).")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid daily schedule time {raw!r}; hour must be 00-23 and minute 00-59.")
    return hour, minute


def _seconds_until_next_run(
    hour: int,
    minute: int,
    now: Optional[dt.datetime] = None,
) -> tuple[float, dt.datetime]:
    current = now.astimezone() if now is not None else dt.datetime.now().astimezone()
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += dt.timedelta(days=1)
    return (target - current).total_seconds(), target


def run_server(args: argparse.Namespace) -> None:
    default_collections = _parse_collections(args.collections)
    default_tags = _parse_csv(args.tags)
    default_tickers = _parse_csv(args.tickers)
    static_path = Path(args.static_output) if args.static_output else None
    schedule_hm = _parse_schedule_time(args.schedule_daily) if args.schedule_daily else None
    if schedule_hm and not static_path:
        raise ValueError("--schedule-daily requires --static-output.")

    cache: dict[tuple[Any, ...], tuple[float, bytes]] = {}
    lock = threading.Lock()
    stop_event = threading.Event()
    initial_done = threading.Event()

    def refresh_static(reason: str) -> bool:
        if not static_path:
            return True
        t0 = time.monotonic()
        try:
            feed_url = args.feed_url or f"http://127.0.0.1:{args.port}/feed.xml"
            xml_str = build_rss(
                collections=default_collections,
                limit_per_collection=args.limit,
                timeout=args.timeout,
                feed_title=args.title,
                feed_url=feed_url,
                language=args.language,
                tags=default_tags,
                tickers=default_tickers,
                scan_limit=args.scan_limit,
            )
            write_atomic(static_path, xml_str)
            payload = xml_str.encode("utf-8")
            default_key = (
                tuple(default_collections),
                tuple(default_tags),
                tuple(default_tickers),
                args.limit,
                args.scan_limit,
            )
            with lock:
                cache[default_key] = (time.monotonic(), payload)
            elapsed = time.monotonic() - t0
            print(
                f"[static] generated {static_path} ({reason}, {len(payload)} bytes, {elapsed:.2f}s)",
                file=sys.stderr,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            print(
                f"[static] failed to refresh {static_path} ({reason}): {exc}",
                file=sys.stderr,
            )
            return False

    def refresh_with_retry(reason: str) -> None:
        # Without a retry, one network blip would leave the feed stale until the next day.
        for wait_seconds in (60, 300, 900):
            if refresh_static(reason) or stop_event.wait(wait_seconds):
                return
        refresh_static(reason)

    def static_worker() -> None:
        try:
            started = refresh_static("startup")
        finally:
            initial_done.set()
        if not started and not stop_event.wait(60):
            refresh_with_retry("startup retry")
        if not schedule_hm:
            return
        hour, minute = schedule_hm
        while not stop_event.is_set():
            _, target = _seconds_until_next_run(hour, minute)
            print(
                f"[static] next scheduled refresh at {target.isoformat(timespec='seconds')}",
                file=sys.stderr,
            )
            # Re-check the wall clock: one long wait would run late after the host sleeps.
            while (remaining := (target - dt.datetime.now().astimezone()).total_seconds()) > 0:
                if stop_event.wait(min(remaining, 30)):
                    return
            refresh_with_retry(f"scheduled {hour:02d}:{minute:02d}")

    def get_feed(
        cols: list[str],
        tags: list[str],
        tickers: list[str],
        limit: int,
        scan_limit: int,
        request_url: Optional[str],
    ) -> bytes:
        key = (tuple(cols), tuple(tags), tuple(tickers), limit, scan_limit)
        now = time.monotonic()
        with lock:
            cached = cache.get(key)
            if cached and (now - cached[0]) < args.cache_seconds:
                return cached[1]
        is_default = (
            cols == default_collections
            and tags == default_tags
            and tickers == default_tickers
            and limit == args.limit
        )
        xml_str = build_rss(
            collections=cols,
            limit_per_collection=limit,
            timeout=args.timeout,
            feed_title=args.title if is_default else None,
            feed_url=(args.feed_url if is_default else None) or request_url,
            language=args.language,
            tags=tags,
            tickers=tickers,
            scan_limit=scan_limit,
        )
        payload = xml_str.encode("utf-8")
        with lock:
            cache[key] = (now, payload)
        return payload

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/health":
                self._send(200, b"ok\n", "text/plain; charset=utf-8")
                return

            if path in {"/", "/feed.xml", "/rss.xml"}:
                if not qs and static_path is not None:
                    if not static_path.exists() and not initial_done.is_set():
                        initial_done.wait(timeout=args.timeout + 10)
                    if static_path.exists():
                        self._send(200, static_path.read_bytes(), "application/rss+xml; charset=utf-8")
                        return
                cols_param = qs.get("collections", [None])[0]
                try:
                    cols = _parse_collections(cols_param) if cols_param else default_collections
                except ValueError as exc:
                    self._send(400, f"{exc}\n".encode("utf-8"), "text/plain; charset=utf-8")
                    return
            elif path.endswith(".xml") and path.count("/") == 1:
                slug = path[1:-4]
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
                    self._send(404, b"Not found\n", "text/plain; charset=utf-8")
                    return
                cols = [slug]
            else:
                self._send(404, b"Not found\n", "text/plain; charset=utf-8")
                return

            tags = _parse_csv(qs["tags"][0]) if "tags" in qs else default_tags
            tickers = _parse_csv(qs["tickers"][0]) if "tickers" in qs else default_tickers
            try:
                limit = int(qs["limit"][0]) if "limit" in qs else args.limit
                scan_limit = int(qs["scan_limit"][0]) if "scan_limit" in qs else args.scan_limit
                if limit < 1 or scan_limit < 1:
                    raise ValueError("limit and scan_limit must be >= 1")
                if limit > 100 or scan_limit > 200:
                    raise ValueError("limit must be <= 100 and scan_limit must be <= 200")
            except ValueError as exc:
                self._send(400, f"{exc}\n".encode("utf-8"), "text/plain; charset=utf-8")
                return

            try:
                host = self.headers.get("Host")
                req_url = f"http://{host}{self.path}" if host else None
                payload = get_feed(cols, tags, tickers, limit, scan_limit, req_url)
            except Exception as exc:  # noqa: BLE001
                print(f"[error] {self.path}: {exc}", file=sys.stderr)
                self._send(502, f"Feed generation failed: {exc}\n".encode("utf-8"), "text/plain; charset=utf-8")
                return

            self._send(200, payload, "application/rss+xml; charset=utf-8")

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if status == 200 and "rss+xml" in content_type:
                self.send_header("Cache-Control", f"public, max-age={args.cache_seconds}")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *log_args: Any) -> None:
            sys.stderr.write(f"[http] {self.address_string()} - {format % log_args}\n")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    if static_path is not None:
        threading.Thread(target=static_worker, name="static-refresh", daemon=True).start()
    print(
        f"Serving Stockbit Snips RSS on http://{args.host}:{args.port}/feed.xml "
        f"(collections={','.join(default_collections)}, cache={args.cache_seconds}s"
        + (f", static={static_path}" if static_path else "")
        + (f", schedule={schedule_hm[0]:02d}:{schedule_hm[1]:02d}" if schedule_hm else "")
        + ")",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.", file=sys.stderr)
    finally:
        stop_event.set()
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate a clean RSS 2.0 feed for Stockbit Snips.")
    parser.add_argument(
        "--collections",
        default="snips-terbaru",
        help=(
            "Comma-separated collection slugs (default: snips-terbaru). "
            f"Active examples: {', '.join(KNOWN_COLLECTIONS)}"
        ),
    )
    parser.add_argument(
        "--tags",
        default=None,
        help=(
            "Comma-separated Squarespace tags to filter via ?tag=... (case-sensitive on Squarespace). "
            "Example: BBRI,BBCA or dividen,MSCI"
        ),
    )
    parser.add_argument(
        "--tickers",
        default=None,
        help=(
            "Comma-separated IDX stock tickers (e.g. BBRI,BBCA,TLKM). Combines native ?tag=TICKER "
            "lookup with scanning recent posts for ticker tags, title mentions, $TICKER, and "
            "stockbit.com/symbol/TICKER links."
        ),
    )
    parser.add_argument(
        "--scan-limit",
        type=int,
        default=40,
        help="Recent items per collection to scan when using --tickers (default: 40).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Max items to fetch per collection/tag (default: 20; >20 paginates automatically).",
    )
    parser.add_argument("--title", default=None, help="Custom RSS channel title.")
    parser.add_argument("--feed-url", default=None, help="Public URL for atom:link rel=self.")
    parser.add_argument("--language", default="id", help="RSS language tag (default: id).")
    parser.add_argument("--timeout", type=int, default=20, help="HTTP timeout in seconds (default: 20).")
    parser.add_argument(
        "--output",
        default=None,
        help="Write RSS XML atomically to this file path (prints to stdout if omitted).",
    )
    parser.add_argument("--serve", action="store_true", help="Run a built-in HTTP server instead of exiting.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for --serve (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8080, help="Bind port for --serve (default: 8080).")
    parser.add_argument(
        "--cache-seconds",
        type=int,
        default=900,
        help="Cache TTL in seconds for --serve (default: 900).",
    )
    parser.add_argument(
        "--static-output",
        default=None,
        help=(
            "In --serve mode, generate this static RSS XML file on startup and serve it "
            "for /feed.xml requests without query overrides."
        ),
    )
    parser.add_argument(
        "--schedule-daily",
        default=None,
        help=(
            "In --serve mode with --static-output, regenerate the static file daily at HH:MM "
            "in local timezone (e.g. 17:00)."
        ),
    )
    args = parser.parse_args()

    if args.limit < 1 or args.scan_limit < 1:
        parser.error("--limit and --scan-limit must be >= 1")
    if args.schedule_daily and not args.static_output:
        parser.error("--schedule-daily requires --static-output")

    if args.serve:
        run_server(args)
        return 0

    collections = _parse_collections(args.collections)
    rss_xml = build_rss(
        collections=collections,
        limit_per_collection=args.limit,
        timeout=args.timeout,
        feed_title=args.title,
        feed_url=args.feed_url,
        language=args.language,
        tags=_parse_csv(args.tags),
        tickers=_parse_csv(args.tickers),
        scan_limit=args.scan_limit,
    )

    if args.output:
        write_atomic(Path(args.output), rss_xml)
    else:
        sys.stdout.write(rss_xml)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
