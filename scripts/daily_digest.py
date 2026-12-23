#!/usr/bin/env python3
"""Daily 24-hour watchlist digest.

Reads the live roster from people.json, checks YouTube / blog / X updates,
writes a self-contained HTML report, and optionally uploads it to the
"合一投研资讯 / 一手信息" IMA knowledge-base folder.

The roster is intentionally the single source of truth: adding a person to
people.json is enough for future runs to pick them up.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import feedparser
import requests
from dateutil import parser as dateutil_parser
from requests.adapters import HTTPAdapter

try:  # optional: only used to make the report visually cleaner
    from PIL import Image
except Exception:  # pragma: no cover - Pillow is present in this environment
    Image = None


ROOT = Path(__file__).resolve().parent.parent
PEOPLE_PATH = ROOT / "people.json"
CONFIG_PATH = ROOT / "scripts" / "digest-config.json"
REPORT_DIR = ROOT / "reports"
CACHE_DIR = ROOT / "scripts" / ".cache"
YT_CACHE_PATH = CACHE_DIR / "youtube_channels.json"
IMA_SKILL_DIR = Path(
    os.environ.get("IMA_SKILL_DIR", str(Path.home() / ".agents" / "skills" / "ima-skill"))
).expanduser()

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 "
    "WhoToFollowDigest/1.0"
)
REQUEST_TIMEOUT = 25
COMMON_FEED_PATHS = (
    "feed/",
    "feed",
    "rss.xml",
    "rss",
    "atom.xml",
    "index.xml",
    "feed.xml",
    "feeds/all.xml",
    "posts.atom",
    "rss/",
    "feed/all",
)
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MIDNIGHT_RE = re.compile(r"(?:T|\s)00:00:00(?:\.0+)?(?:Z|[+-]\d\d:?\d\d)?$")

PLATFORMS = ("youtube", "blog", "twitter")
PLATFORM_LABELS = {"youtube": "YouTube", "blog": "博客", "twitter": "X / Twitter"}
PLATFORM_KICKERS = {"youtube": "VIDEO", "blog": "WRITING", "twitter": "SOCIAL"}
PLATFORM_SHORT = {"youtube": "YouTube", "blog": "博客", "twitter": "Twitter"}
PLATFORM_ICON = {"youtube": "▶", "blog": "文", "twitter": "X"}

_thread_local = threading.local()


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def log(message: str) -> None:
    print(message, flush=True)


def get_session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
        adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _thread_local.session = session
    return session


def safe_get(
    url: str,
    *,
    timeout: int = REQUEST_TIMEOUT,
    retries: int = 1,
    allow_redirects: bool = True,
    headers: dict[str, str] | None = None,
) -> tuple[requests.Response | None, str]:
    """GET with a small retry budget. Returns (response, error_text)."""
    last_error = ""
    for attempt in range(retries + 1):
        try:
            request_headers = {"Referer": url}
            if headers:
                request_headers.update(headers)
            response = get_session().get(
                url,
                timeout=(8, timeout),
                allow_redirects=allow_redirects,
                headers=request_headers,
            )
            if response.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                retry_after = response.headers.get("Retry-After", "")
                wait = 1.5
                try:
                    wait = min(5.0, max(0.5, float(retry_after)))
                except Exception:
                    pass
                time.sleep(wait)
                continue
            return response, ""
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"[:220]
            if attempt < retries:
                time.sleep(0.8)
    return None, last_error or "request failed"


def parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, time.struct_time):
        dt = datetime(*value[:6], tzinfo=timezone.utc)
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            dt = dateutil_parser.parse(text)
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def date_precision(raw: Any, dt: datetime) -> str:
    if isinstance(raw, str):
        value = raw.strip()
        if DATE_ONLY_RE.fullmatch(value) or MIDNIGHT_RE.search(value):
            return "date"
    elif dt.hour == 0 and dt.minute == 0 and dt.second == 0:
        # Some feeds turn a date into midnight before we see it.
        return "date"
    return "minute"


def local_date(dt: datetime, tz: ZoneInfo):
    return dt.astimezone(tz).date()


def in_window(dt: datetime, precision: str, start: datetime, now: datetime, tz: ZoneInfo) -> bool:
    """Whether a timestamp belongs to the rolling window.

    Date-only values have unknown time-of-day. Include them when their local
    calendar day overlaps the rolling window rather than silently dropping a
    publication because its site only exposes a date.
    """
    if precision == "date":
        day = local_date(dt, tz)
        start_local = start.astimezone(tz)
        end_local = now.astimezone(tz)
        day_start = datetime(day.year, day.month, day.day, tzinfo=tz)
        day_end = day_start + timedelta(days=1)
        return day_end > start_local and day_start < end_local
    return start <= dt <= now + timedelta(minutes=2)


def strip_html(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", value)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def trim(text: str, length: int) -> str:
    text = (text or "").strip()
    if len(text) <= length:
        return text
    return text[: length - 1].rstrip() + "…"


def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def normalized_url(url: str) -> str:
    """Remove tracking and fragments for deduplication; keep the display URL."""
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https"):
            return url.strip()
        query = []
        for part in parts.query.split("&"):
            if not part:
                continue
            name = part.split("=", 1)[0].lower()
            if name.startswith("utm_") or name in {"fbclid", "gclid", "yclid", "mc_cid", "mc_eid"}:
                continue
            query.append(part)
        path = parts.path.rstrip("/") or "/"
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "&".join(query), ""))
    except Exception:
        return url.strip()


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Roster / source grouping
# ---------------------------------------------------------------------------


def load_roster() -> dict[str, Any]:
    payload = read_json(PEOPLE_PATH, {})
    people = payload.get("people")
    if not isinstance(people, list) or not people:
        raise RuntimeError(f"失败：{PEOPLE_PATH} 中没有 people 名单")
    if len({p.get("id") for p in people}) != len(people):
        raise RuntimeError("失败：people.json 中存在重复 id")
    return payload


def load_config() -> dict[str, Any]:
    config = read_json(CONFIG_PATH, {})
    if not config.get("ima", {}).get("knowledge_base_id") or not config.get("ima", {}).get("folder_id"):
        raise RuntimeError(f"失败：{CONFIG_PATH} 缺少 IMA 目标配置")
    return config


def twitter_handle(person: dict[str, Any]) -> str:
    url = (person.get("twitter") or "").strip()
    if not url:
        return ""
    return urlsplit(url).path.strip("/").split("/")[0]


def build_groups(people: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in PLATFORMS}
    for person in people:
        pid = person["id"]
        yt = (person.get("youtube") or "").strip()
        if yt:
            key = normalized_url(yt)
            group = grouped["youtube"].setdefault(
                key, {"kind": "youtube", "url": yt, "key": key, "person_ids": []}
            )
            group["person_ids"].append(pid)
        blog = (person.get("blog") or "").strip()
        if blog:
            key = normalized_url(blog)
            group = grouped["blog"].setdefault(
                key, {"kind": "blog", "url": blog, "key": key, "person_ids": []}
            )
            group["person_ids"].append(pid)
        handle = twitter_handle(person)
        if handle:
            key = handle.lower()
            group = grouped["twitter"].setdefault(
                key,
                {
                    "kind": "twitter",
                    "url": person.get("twitter", ""),
                    "key": key,
                    "handle": handle,
                    "person_ids": [],
                },
            )
            group["person_ids"].append(pid)
    return {kind: list(groups.values()) for kind, groups in grouped.items()}


def make_result(
    group: dict[str, Any],
    *,
    status: str,
    items: list[dict[str, Any]] | None = None,
    via: str = "",
    source_url: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    return {
        "kind": group["kind"],
        "person_ids": list(group["person_ids"]),
        "source_url": source_url or group.get("url", ""),
        "status": status,
        "via": via,
        "note": note,
        "items": items or [],
    }


def make_item(
    *,
    title: str,
    url: str,
    published_dt: datetime,
    precision: str,
    description: str = "",
    metrics: str = "",
    via: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item = {
        "title": (title or "").strip(),
        "url": (url or "").strip(),
        "published_at": published_dt.astimezone(timezone.utc).isoformat(),
        "precision": precision,
        "description": (description or "").strip(),
        "metrics": (metrics or "").strip(),
    }
    if extra:
        item.update(extra)
    return item


# ---------------------------------------------------------------------------
# YouTube: channel page -> official RSS
# ---------------------------------------------------------------------------


def load_yt_cache() -> dict[str, Any]:
    cache = read_json(YT_CACHE_PATH, {})
    return cache if isinstance(cache, dict) else {}


def resolve_youtube_channel(url: str, cache: dict[str, Any]) -> tuple[str, str]:
    """Return (channel_id, error). Channel IDs are cached."""
    key = normalized_url(url)
    cached = cache.get(key)
    if isinstance(cached, str) and re.fullmatch(r"UC[0-9A-Za-z_-]{20,}", cached):
        return cached, ""
    response, error = safe_get(url, timeout=35, retries=1)
    if response is not None and response.status_code == 200:
        text = response.text[:250000]
        patterns = (
            r'"externalId"\s*:\s*"(UC[0-9A-Za-z_-]{20,})"',
            r'itemprop="identifier"\s+content="(UC[0-9A-Za-z_-]{20,})"',
            r'<meta[^>]+content="(UC[0-9A-Za-z_-]{20,})"[^>]+itemprop="identifier"',
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                cache[key] = match.group(1)
                return match.group(1), ""
    # Slow but useful fallback if YouTube changes the HTML payload.
    yt_dlp = shutil.which("yt-dlp")
    if yt_dlp and (not error or response is not None):
        try:
            proc = subprocess.run(
                [
                    yt_dlp,
                    "--flat-playlist",
                    "--playlist-end",
                    "1",
                    "--dump-single-json",
                    "--no-warnings",
                    "--no-update",
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if proc.returncode == 0 and proc.stdout:
                data = json.loads(proc.stdout)
                channel_id = data.get("channel_id")
                if channel_id and re.fullmatch(r"UC[0-9A-Za-z_-]{20,}", channel_id):
                    cache[key] = channel_id
                    return channel_id, ""
        except Exception:
            pass
    return "", error or f"无法从频道页解析 channel_id（HTTP {getattr(response, 'status_code', 'n/a')}）"


def fetch_youtube_group(
    group: dict[str, Any],
    cache: dict[str, Any],
    *,
    start: datetime,
    now: datetime,
    tz: ZoneInfo,
) -> dict[str, Any]:
    channel_id, error = resolve_youtube_channel(group["url"], cache)
    if not channel_id:
        return make_result(group, status="unconfirmed", via="YouTube", note=error)
    feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    response, error = safe_get(feed_url, timeout=30, retries=1)
    if response is None or response.status_code != 200:
        return make_result(
            group,
            status="unconfirmed",
            via="YouTube 官方 RSS",
            source_url=feed_url,
            note=error or f"YouTube RSS HTTP {getattr(response, 'status_code', 'n/a')}",
        )
    try:
        root = ET.fromstring(response.content)
    except Exception as exc:
        return make_result(
            group,
            status="unconfirmed",
            via="YouTube 官方 RSS",
            source_url=feed_url,
            note=f"YouTube RSS 解析失败：{type(exc).__name__}",
        )
    atom = "{http://www.w3.org/2005/Atom}"
    yt = "{http://www.youtube.com/xml/schemas/2015}"
    media = "{http://search.yahoo.com/mrss/}"
    items: list[dict[str, Any]] = []
    for entry in root.findall(atom + "entry"):
        title = (entry.findtext(atom + "title") or "").strip()
        video_id = (entry.findtext(yt + "videoId") or "").strip()
        published_raw = (entry.findtext(atom + "published") or "").strip()
        dt = parse_dt(published_raw)
        if not dt or not video_id:
            continue
        precision = "minute"
        if not in_window(dt, precision, start, now, tz):
            continue
        link_el = entry.find(atom + "link")
        url = (link_el.attrib.get("href") if link_el is not None else "") or (
            f"https://www.youtube.com/watch?v={video_id}"
        )
        description = entry.findtext(media + "description") or entry.findtext(
            "{http://www.w3.org/2005/Atom}summary"
        )
        stats = entry.find(media + "statistics")
        views = ""
        if stats is not None and stats.attrib.get("views"):
            views = f"{int(stats.attrib['views']):,} 次观看"
        items.append(
            make_item(
                title=title,
                url=url,
                published_dt=dt,
                precision=precision,
                description=strip_html(description),
                metrics=views,
                via="YouTube 官方 RSS",
                extra={"video_id": video_id},
            )
        )
    return make_result(
        group,
        status="ok",
        items=items,
        via="YouTube 官方 RSS",
        source_url=feed_url,
    )


# ---------------------------------------------------------------------------
# Blogs: RSS/Atom discovery, then sitemap + article metadata fallback
# ---------------------------------------------------------------------------


def parse_feed_response(response: requests.Response):
    if not response.content:
        return None
    parsed = feedparser.parse(response.content)
    if parsed.version or parsed.entries:
        return parsed
    return None


def entry_authors(entry: Any) -> list[str]:
    names: list[str] = []
    raw_authors = entry.get("authors") or []
    if not isinstance(raw_authors, list):
        raw_authors = [raw_authors]
    for author in raw_authors:
        if isinstance(author, dict):
            name = author.get("name")
        else:
            name = getattr(author, "name", None) or str(author)
        if name and str(name).strip():
            names.append(str(name).strip())
    if not names and entry.get("author"):
        names.append(str(entry.get("author")).strip())
    return names


def entry_datetime(entry: Any) -> tuple[datetime | None, str]:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = entry.get(key)
        if value:
            try:
                dt = datetime(*value[:6], tzinfo=timezone.utc)
                raw = entry.get("published") or entry.get("updated") or entry.get("created") or ""
                return dt, date_precision(raw, dt)
            except Exception:
                pass
    for key in ("published", "updated", "created"):
        raw = entry.get(key)
        dt = parse_dt(raw)
        if dt:
            return dt, date_precision(raw, dt)
    return None, "minute"


def feed_entries_to_items(
    feed: Any,
    *,
    start: datetime,
    now: datetime,
    tz: ZoneInfo,
    author_filter: str = "",
) -> tuple[list[dict[str, Any]], int, int]:
    items: list[dict[str, Any]] = []
    considered = 0
    matched_author = 0
    for entry in feed.entries:
        dt, precision = entry_datetime(entry)
        if not dt:
            continue
        authors = entry_authors(entry)
        if author_filter:
            if not any(author_filter.casefold() in name.casefold() for name in authors):
                continue
            matched_author += 1
        considered += 1
        if not in_window(dt, precision, start, now, tz):
            continue
        url = entry.get("link") or ""
        if not url:
            continue
        if url.startswith("/") and getattr(feed, "href", ""):
            url = urljoin(feed.href, url)
        if not url.startswith(("http://", "https://")):
            continue
        summary = entry.get("summary") or entry.get("description")
        if not summary and entry.get("content"):
            try:
                summary = entry.content[0].get("value", "")
            except Exception:
                summary = ""
        items.append(
            make_item(
                title=strip_html(entry.get("title") or "") or "(无标题)",
                url=url,
                published_dt=dt,
                precision=precision,
                description=strip_html(summary),
                via="RSS / Atom",
            )
        )
    return items, considered, matched_author


def feed_page_links(html_text: str, base_url: str) -> list[str]:
    class FeedLinkParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.links: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() != "link":
                return
            values = {k.lower(): (v or "") for k, v in attrs}
            rel = values.get("rel", "").lower()
            kind = values.get("type", "").lower()
            href = values.get("href", "")
            if "alternate" in rel and href and any(
                token in kind for token in ("rss", "atom", "feed+json")
            ):
                self.links.append(urljoin(base_url, href))

    parser = FeedLinkParser()
    try:
        parser.feed(html_text)
    except Exception:
        pass
    return parser.links


def fetch_feed_for_blog(
    group: dict[str, Any], hint: dict[str, Any]
) -> tuple[Any | None, str, list[str]]:
    """Return (feed, feed_url, errors)."""
    errors: list[str] = []
    original_url = group["url"]
    feed_url_hint = hint.get("feed_url")
    if feed_url_hint:
        response, error = safe_get(feed_url_hint, timeout=30, retries=1)
        if response is not None and response.status_code == 200:
            feed = parse_feed_response(response)
            if feed is not None:
                return feed, response.url or feed_url_hint, []
        errors.append(
            error
            or f"feed HTTP {getattr(response, 'status_code', 'n/a')}"
        )
        return None, "", errors

    response, error = safe_get(original_url, timeout=30, retries=1)
    if response is None:
        return None, "", [error]
    if response.status_code >= 400:
        return None, "", [f"页面 HTTP {response.status_code}"]

    page_url = response.url or original_url
    direct_feed = parse_feed_response(response)
    if direct_feed is not None:
        return direct_feed, page_url, []

    candidates: list[str] = []
    host = (urlsplit(page_url).hostname or "").lower()

    if host in {"blog.google", "www.blog.google"}:
        # blog.google exposes category/topic feeds; avoid its global RSS feed.
        candidates.append(page_url.rstrip("/") + "/rss/")

    candidates.extend(feed_page_links(response.text[:350000], page_url))
    if host.endswith("substack.com"):
        candidates.append(urljoin(page_url, "/feed"))

    base_variants = {page_url.rstrip("/") + "/"}
    parsed_page = urlsplit(page_url)
    base_variants.add(
        urlunsplit((parsed_page.scheme, parsed_page.netloc, "/", "", ""))
    )
    for base in base_variants:
        for suffix in COMMON_FEED_PATHS:
            candidates.append(urljoin(base, suffix))

    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen or candidate == page_url:
            continue
        seen.add(candidate)
        candidate_response, candidate_error = safe_get(candidate, timeout=20, retries=0)
        if candidate_response is None:
            errors.append(candidate_error)
            continue
        if candidate_response.status_code >= 400:
            continue
        feed = parse_feed_response(candidate_response)
        if feed is not None:
            return feed, candidate_response.url or candidate, []
    return None, "", errors or ["未发现 RSS/Atom 订阅源"]


class PageMetadataParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.jsonld: list[str] = []
        self.title_parts: list[str] = []
        self.time_values: list[str] = []
        self._in_title = False
        self._in_jsonld = False
        self._jsonld_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k.lower(): v or "" for k, v in attrs}
        if tag.lower() == "meta":
            key = (values.get("property") or values.get("name") or "").lower()
            content = values.get("content", "")
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif tag.lower() == "title":
            self._in_title = True
            self.title_parts = []
        elif tag.lower() == "time" and values.get("datetime"):
            self.time_values.append(values["datetime"])
        elif (
            tag.lower() == "script"
            and values.get("type", "").lower().strip() == "application/ld+json"
        ):
            self._in_jsonld = True
            self._jsonld_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False
        elif tag.lower() == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld.append("".join(self._jsonld_parts))
            self._jsonld_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._in_jsonld:
            self._jsonld_parts.append(data)


def _jsonld_nodes(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, list):
        for item in value:
            yield from _jsonld_nodes(item)
    elif isinstance(value, dict):
        yield value
        if "@graph" in value:
            yield from _jsonld_nodes(value["@graph"])
        for key, child in value.items():
            if key != "@graph" and isinstance(child, (dict, list)):
                yield from _jsonld_nodes(child)


def _jsonld_types(node: dict[str, Any]) -> set[str]:
    raw = node.get("@type") or node.get("type") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return set()
    return {str(item).rsplit("/", 1)[-1].lower() for item in raw}


def _author_names(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        names: list[str] = []
        for item in value:
            names.extend(_author_names(item))
        return names
    if isinstance(value, dict):
        name = value.get("name")
        return [str(name)] if name else []
    return []


def extract_article_metadata(
    html_text: str, url: str
) -> dict[str, Any] | None:
    parser = PageMetadataParser()
    try:
        parser.feed(html_text[:1500000])
    except Exception:
        pass

    article_nodes: list[dict[str, Any]] = []
    for raw in parser.jsonld:
        try:
            value = json.loads(raw.strip())
        except Exception:
            # Some sites wrap JSON-LD with invalid control characters.
            try:
                value = json.loads(raw.strip().replace("\n", " "))
            except Exception:
                continue
        for node in _jsonld_nodes(value):
            if _jsonld_types(node) & {
                "article",
                "newsarticle",
                "blogposting",
                "techarticle",
                "reportagearticle",
            }:
                article_nodes.append(node)

    def pick(node: dict[str, Any], *keys: str) -> str:
        for key in keys:
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    title = ""
    description = ""
    published_raw = ""
    authors: list[str] = []
    for node in article_nodes:
        title = title or pick(node, "headline", "name")
        description = description or pick(node, "description")
        published_raw = published_raw or pick(node, "datePublished", "dateCreated")
        authors.extend(_author_names(node.get("author")))

    if not published_raw:
        published_raw = (
            parser.meta.get("article:published_time")
            or parser.meta.get("og:published_time")
            or parser.meta.get("datepublished")
            or (parser.time_values[0] if parser.time_values else "")
        )
    if not published_raw:
        return None
    dt = parse_dt(published_raw)
    if not dt:
        return None

    title = (
        title
        or parser.meta.get("og:title")
        or parser.meta.get("twitter:title")
        or re.sub(r"\s+", " ", "".join(parser.title_parts)).strip()
    )
    description = (
        description
        or parser.meta.get("og:description")
        or parser.meta.get("description")
        or ""
    )
    if not authors:
        authors.extend(
            name.strip()
            for name in (parser.meta.get("author") or "").split(",")
            if name.strip()
        )
    return {
        "title": strip_html(title) or "(无标题)",
        "description": strip_html(description),
        "published_at": dt,
        "precision": date_precision(published_raw, dt),
        "authors": authors,
        "url": url,
    }


def _sitemap_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _sitemap_child_text(element: ET.Element, name: str) -> str:
    for child in list(element):
        if _sitemap_local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def find_blog_sitemap(base_url: str, hint: dict[str, Any]) -> str:
    if hint.get("sitemap_url"):
        return str(hint["sitemap_url"])
    candidates: list[str] = []
    robots_url = urljoin(base_url, "/robots.txt")
    robots, _ = safe_get(robots_url, timeout=15, retries=0)
    if robots is not None and robots.status_code == 200:
        for line in robots.text.splitlines():
            if line.lower().strip().startswith("sitemap:"):
                candidate = line.split(":", 1)[1].strip()
                if candidate.startswith("http"):
                    candidates.append(candidate)
    for path in (
        "/sitemap.xml",
        "/sitemap_index.xml",
        "/sitemap-index.xml",
        "/wp-sitemap.xml",
    ):
        candidates.append(urljoin(base_url, path))
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        response, _ = safe_get(candidate, timeout=25, retries=0)
        if response is None or response.status_code != 200:
            continue
        preview = response.text[:10000].lower()
        if "<urlset" in preview or "<sitemapindex" in preview:
            return response.url
    return ""


def sitemap_recent_candidates(
    sitemap_url: str,
    *,
    start: datetime,
    now: datetime,
    page_limit: int = 45,
) -> tuple[list[str], str]:
    """Read a sitemap (or sitemap index) and return recently modified URLs."""
    queue = [sitemap_url]
    seen_docs: set[str] = set()
    records: list[tuple[datetime, str]] = []
    child_count = 0
    while queue and len(seen_docs) < 35:
        current = queue.pop(0)
        if current in seen_docs:
            continue
        seen_docs.add(current)
        response, _ = safe_get(current, timeout=30, retries=0)
        if response is None or response.status_code != 200:
            continue
        try:
            root = ET.fromstring(response.content)
        except Exception:
            continue
        root_name = _sitemap_local(root.tag).lower()
        if root_name == "sitemapindex":
            for child in list(root):
                if _sitemap_local(child.tag) == "sitemap":
                    location = _sitemap_child_text(child, "loc")
                    if location and location not in seen_docs:
                        queue.append(location)
                        child_count += 1
                        if child_count > 30:
                            break
            continue
        if root_name != "urlset":
            continue
        for child in list(root):
            if _sitemap_local(child.tag) != "url":
                continue
            location = _sitemap_child_text(child, "loc")
            lastmod = _sitemap_child_text(child, "lastmod")
            if not location or not lastmod:
                continue
            dt = parse_dt(lastmod)
            if not dt:
                continue
            if start - timedelta(hours=12) <= dt <= now + timedelta(hours=6):
                records.append((dt, location))
    if not records:
        return [], "站点地图已读取，没有近 24 小时的 lastmod 候选"
    records.sort(key=lambda item: item[0], reverse=True)
    urls: list[str] = []
    seen_urls: set[str] = set()
    for _, location in records:
        if location not in seen_urls:
            seen_urls.add(location)
            urls.append(location)
        if len(urls) >= page_limit:
            break
    return urls, ""


def fetch_sitemap_blog(
    group: dict[str, Any], hint: dict[str, Any], *, start: datetime, now: datetime, tz: ZoneInfo
) -> dict[str, Any] | None:
    sitemap_url = find_blog_sitemap(group["url"], hint)
    if not sitemap_url:
        return None
    candidates, candidate_note = sitemap_recent_candidates(sitemap_url, start=start, now=now)
    if not candidates:
        return make_result(
            group,
            status="ok",
            via="站点地图",
            source_url=sitemap_url,
            note=candidate_note,
        )

    author_filter = hint.get("author_filter", "")

    def check(url: str) -> tuple[dict[str, Any] | None, str]:
        response, _ = safe_get(url, timeout=25, retries=0)
        if response is None or response.status_code >= 400:
            return None, ""
        meta = extract_article_metadata(response.text, response.url or url)
        if meta is None:
            return None, ""
        authors = meta.get("authors") or []
        if author_filter and not any(
            author_filter.casefold() in name.casefold() for name in authors
        ):
            return None, ""
        if not in_window(meta["published_at"], meta["precision"], start, now, tz):
            return None, ""
        return meta, ""

    items: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        for meta, _ in pool.map(check, candidates):
            if meta is None:
                continue
            items.append(
                make_item(
                    title=meta["title"],
                    url=meta["url"],
                    published_dt=meta["published_at"],
                    precision=meta["precision"],
                    description=meta["description"],
                    via="站点地图 + 文章元数据",
                )
            )
    note = ""
    if author_filter:
        note = f"站点地图 + 文章元数据；按作者「{author_filter}」筛选"
    return make_result(
        group,
        status="ok",
        items=items,
        via="站点地图 + 文章元数据",
        source_url=sitemap_url,
        note=note,
    )


def fetch_blog_group(
    group: dict[str, Any],
    config: dict[str, Any],
    *,
    start: datetime,
    now: datetime,
    tz: ZoneInfo,
) -> dict[str, Any]:
    hints = config.get("blog_hints", {})
    hint: dict[str, Any] = {}
    for person_id in group["person_ids"]:
        if person_id in hints:
            hint = hints[person_id]
            break
    if "linktr.ee" in (urlsplit(group["url"]).hostname or "").lower():
        return make_result(
            group,
            status="unconfirmed",
            via="网页",
            note="linktr.ee 是链接聚合页，没有可核验的文章时间线",
        )

    # A hint with a sitemap URL but no feed URL means the site has no usable
    # feed (Every). Go straight to its sitemap instead of probing 11 URLs.
    if hint.get("sitemap_url") and not hint.get("feed_url"):
        direct_sitemap = fetch_sitemap_blog(
            group, hint, start=start, now=now, tz=tz
        )
        if direct_sitemap is not None:
            return direct_sitemap

    feed, feed_url, errors = fetch_feed_for_blog(group, hint)
    if feed is not None:
        items, _, matched_author = feed_entries_to_items(
            feed,
            start=start,
            now=now,
            tz=tz,
            author_filter=hint.get("author_filter", ""),
        )
        note = hint.get("note", "")
        if hint.get("author_filter") and not matched_author:
            note = f"{note}；本轮订阅条目中没有该作者的文章"
        return make_result(
            group,
            status="ok",
            items=items,
            via="RSS / Atom",
            source_url=feed_url,
            note=note,
        )

    # If the hint explicitly points at a sitemap (Every), skip generic discovery.
    sitemap_result = fetch_sitemap_blog(group, hint, start=start, now=now, tz=tz)
    if sitemap_result is not None:
        return sitemap_result

    error = "; ".join(dict.fromkeys(errors))[:220] if errors else "未发现 RSS/Atom 或可用站点地图"
    return make_result(
        group,
        status="unconfirmed",
        via="网页",
        note=f"未取得可核验时间线（{error}）",
    )


# ---------------------------------------------------------------------------
# X / Twitter: public LunarCrush post index
# ---------------------------------------------------------------------------


LUNARCRUSH_RE = re.compile(
    r'"([\s\S]*?)"\s*\n\[X Link\]\((https?://x\.com/[^)]+/status/(\d+))\)\s+'
    r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?Z)\s+([^\n]+)'
)


def parse_lunarcrush_markdown(text: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for match in LUNARCRUSH_RE.finditer(text):
        raw_dt = match.group(4)
        try:
            dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00")).astimezone(timezone.utc)
        except Exception:
            continue
        items.append(
            make_item(
                title="",
                url=match.group(2),
                published_dt=dt,
                precision="minute",
                description=match.group(1).strip(),
                metrics=match.group(5).strip(),
                via="LunarCrush 公开索引",
                extra={"tweet_id": match.group(3)},
            )
        )
    return items


def fetch_twitter_group(group: dict[str, Any], *, start: datetime, now: datetime, tz: ZoneInfo) -> dict[str, Any]:
    handle = group.get("handle", "")
    if not handle:
        return make_result(group, status="unconfirmed", via="LunarCrush", note="缺少 X handle")
    url = f"https://lunarcrush.ai/creator/twitter/{quote(handle, safe='')}/posts"
    # LunarCrush serves its small machine-readable tweet list only when the
    # request does not negotiate an HTML page.
    response, error = safe_get(
        url,
        timeout=30,
        retries=1,
        headers={"Accept": "text/markdown, text/plain, */*"},
    )
    if response is None or response.status_code != 200:
        return make_result(
            group,
            status="unconfirmed",
            via="LunarCrush 公开索引",
            source_url=url,
            note=error or f"公开索引 HTTP {getattr(response, 'status_code', 'n/a')}",
        )
    text = response.text
    if "no data generated" in text.lower() and "[X Link]" not in text:
        return make_result(
            group,
            status="unconfirmed",
            via="LunarCrush 公开索引",
            source_url=url,
            note="公开索引未返回该账号的帖子时间线",
        )
    parsed = parse_lunarcrush_markdown(text)
    if "[X Link]" in text and not parsed:
        return make_result(
            group,
            status="unconfirmed",
            via="LunarCrush 公开索引",
            source_url=url,
            note="公开索引页面格式发生变化，无法解析",
        )
    items = [
        item
        for item in parsed
        if in_window(parse_dt(item["published_at"]), "minute", start, now, tz)
    ]
    return make_result(
        group,
        status="ok",
        items=items,
        via="LunarCrush 公开索引",
        source_url=url,
        note="公开索引最多展示最近 4 条帖子",
    )


# ---------------------------------------------------------------------------
# Merge + summary
# ---------------------------------------------------------------------------


def merge_and_build_report(
    roster: dict[str, Any],
    config: dict[str, Any],
    results: list[dict[str, Any]],
    *,
    now_utc: datetime,
    start_utc: datetime,
    tz: ZoneInfo,
) -> dict[str, Any]:
    people = roster["people"]
    by_id = {p["id"]: p for p in people}
    categories = roster.get("categories", {})
    groups = build_groups(people)
    people_for_kind = {
        kind: {
            pid
            for group in groups[kind]
            for pid in group["person_ids"]
        }
        for kind in PLATFORMS
    }

    merged_by_kind: dict[str, dict[str, dict[str, Any]]] = {k: {} for k in PLATFORMS}
    checked: dict[str, set[str]] = {k: set() for k in PLATFORMS}
    pending_by_person: dict[tuple[str, str], list[str]] = defaultdict(list)
    for result in results:
        kind = result["kind"]
        if result["status"] == "ok":
            checked[kind].update(result["person_ids"])
        else:
            for pid in result["person_ids"]:
                pending_by_person[(kind, pid)].append(result["note"])
        for item in result["items"]:
            key = normalized_url(item["url"])
            existing = merged_by_kind[kind].get(key)
            if existing is None:
                merged_by_kind[kind][key] = {
                    **item,
                    "_owner_ids": list(result["person_ids"]),
                    "_via": result.get("via", ""),
                }
            else:
                existing["_owner_ids"] = list(
                    dict.fromkeys(existing["_owner_ids"] + result["person_ids"])
                )

    platforms: dict[str, Any] = {}
    for kind in PLATFORMS:
        accounts = people_for_kind[kind]
        checked_ids = checked[kind] & accounts
        merged_items = list(merged_by_kind[kind].values())
        merged_items.sort(key=lambda item: item["published_at"], reverse=True)
        # A few blog feeds list both a canonical article and its newsletter
        # duplicate with the same title seconds apart. Collapse only such
        # near-identical entries, never two genuinely separate dated posts.
        if kind == "blog":
            deduped: list[dict[str, Any]] = []
            for item in merged_items:
                item_dt = parse_dt(item["published_at"])
                duplicate = None
                for kept in deduped:
                    kept_dt = parse_dt(kept["published_at"])
                    if (
                        item_dt
                        and kept_dt
                        and item.get("title")
                        and kept.get("title")
                        and item["title"].casefold() == kept["title"].casefold()
                        and abs((item_dt - kept_dt).total_seconds()) <= 7200
                        and set(item["_owner_ids"]) & set(kept["_owner_ids"])
                    ):
                        duplicate = kept
                        break
                if duplicate is None:
                    deduped.append(item)
                else:
                    duplicate["_owner_ids"] = list(
                        dict.fromkeys(duplicate["_owner_ids"] + item["_owner_ids"])
                    )
                    # Prefer the shorter canonical URL.
                    if len(item.get("url", "")) < len(duplicate.get("url", "")):
                        duplicate["url"] = item["url"]
            merged_items = deduped

        updated_ids: set[str] = set()
        for item in merged_items:
            item["_owner_ids"] = [pid for pid in item["_owner_ids"] if pid in by_id]
            updated_ids.update(item["_owner_ids"])
            item["owners"] = [
                {
                    "id": pid,
                    "name": by_id[pid].get("name", pid),
                    "role": by_id[pid].get("role", ""),
                    "category": categories.get(by_id[pid].get("category"), "")
                    or by_id[pid].get("category", ""),
                    "handle": by_id[pid].get("handle", ""),
                    "avatar": by_id[pid].get("avatar", ""),
                }
                for pid in item["_owner_ids"]
            ]
            del item["_owner_ids"]
            del item["_via"]
        updated_ids &= accounts
        quiet_ids = checked_ids - updated_ids
        pending_ids = accounts - checked_ids
        platforms[kind] = {
            "kind": kind,
            "accounts": len(accounts),
            "checked": len(checked_ids),
            "updated": len(updated_ids),
            "unconfirmed": len(pending_ids),
            "items": merged_items,
            "updated_ids": sorted(updated_ids, key=lambda pid: [p["id"] for p in people].index(pid)),
            "quiet": [
                {"id": person["id"], "name": person.get("name", person["id"])}
                for person in people
                if person["id"] in quiet_ids
            ],
            "pending": [
                {
                    "id": person["id"],
                    "name": person.get("name", person["id"]),
                    "reason": "；".join(
                        dict.fromkeys(pending_by_person.get((kind, person["id"]), []))
                    )[:500],
                }
                for person in people
                if person["id"] in pending_ids
            ],
        }

    total_updated_people = len(
        {
            owner["id"]
            for platform in platforms.values()
            for item in platform["items"]
            for owner in item["owners"]
        }
    )
    total_items = sum(p["items"].__len__() for p in platforms.values())
    return {
        "generated_at": now_utc.isoformat(),
        "window_start": start_utc.isoformat(),
        "window_end": now_utc.isoformat(),
        "timezone": config.get("timezone", "Asia/Shanghai"),
        "roster_updated": roster.get("updated", ""),
        "people_count": len(people),
        "people": [
            {
                "id": p["id"],
                "name": p.get("name", p["id"]),
                "handle": p.get("handle", ""),
                "role": p.get("role", ""),
                "category": categories.get(p.get("category"), "")
                or p.get("category", ""),
                "avatar": p.get("avatar", ""),
                "twitter": p.get("twitter", ""),
                "youtube": p.get("youtube", ""),
                "blog": p.get("blog", ""),
            }
            for p in people
        ],
        "platforms": platforms,
        "summary": {
            "total_items": total_items,
            "total_updated_people": total_updated_people,
            "checked_people": len(
                {
                    pid
                    for kind in PLATFORMS
                    for pid in checked[kind] & people_for_kind[kind]
                }
            ),
        },
        "source_results": [
            {
                "kind": r["kind"],
                "person_ids": r["person_ids"],
                "source_url": r["source_url"],
                "status": r["status"],
                "via": r["via"],
                "note": r["note"],
                "items": len(r["items"]),
            }
            for r in results
        ],
    }


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------


CSS = r"""
:root {
  --paper: #f7f2e8;
  --paper-deep: #eee6d6;
  --ink: #1c3028;
  --ink-soft: #495d53;
  --muted: #748177;
  --line: #d6ccba;
  --line-dark: rgba(23, 61, 51, .18);
  --forest: #123e34;
  --forest-2: #20594a;
  --copper: #bb6a3f;
  --cream: #fbf6ec;
  --yt: #c8493e;
  --blog: #1b7568;
  --tw: #276ca4;
  --amber-bg: #f5ead4;
  --amber-text: #77511e;
  --shadow: 0 16px 44px rgba(29, 44, 37, .08);
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  color: var(--ink);
  background: #e9e2d4;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
    "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans SC", sans-serif;
  line-height: 1.75;
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}
body::before {
  content: "";
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  opacity: .42;
  background-image: radial-gradient(rgba(18, 62, 52, .18) .65px, transparent .65px);
  background-size: 7px 7px;
}
a { color: inherit; }
.page {
  width: min(1120px, calc(100% - 36px));
  margin: 30px auto 52px;
  position: relative;
  z-index: 1;
  background: var(--paper);
  box-shadow: 0 34px 90px rgba(40, 45, 34, .18);
  overflow: hidden;
}
.hero {
  position: relative;
  overflow: hidden;
  padding: 30px 54px 78px;
  color: var(--cream);
  background:
    radial-gradient(circle at 88% 14%, rgba(203, 144, 94, .32), transparent 25%),
    radial-gradient(circle at 12% 95%, rgba(108, 154, 132, .19), transparent 34%),
    linear-gradient(132deg, #0d3028 0%, #143f35 51%, #1a4a3d 100%);
}
.hero::after {
  content: "";
  position: absolute;
  right: -100px;
  bottom: -160px;
  width: 520px;
  height: 520px;
  border: 1px solid rgba(251, 246, 236, .15);
  border-radius: 50%;
  box-shadow: 0 0 0 64px rgba(251, 246, 236, .035), 0 0 0 128px rgba(251, 246, 236, .025);
}
.hero-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  position: relative;
  z-index: 1;
  padding-bottom: 24px;
  border-bottom: 1px solid rgba(251, 246, 236, .22);
}
.brand { display: flex; align-items: center; gap: 12px; font-weight: 600; letter-spacing: .02em; }
.brand-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  border: 1px solid rgba(251, 246, 236, .6);
  border-radius: 50%;
  font-family: "Songti SC", "STSong", serif;
  font-size: 21px;
  color: #f4d7aa;
}
.brand small { color: rgba(251, 246, 236, .68); font-weight: 400; }
.hero-top-right {
  font-size: 11px;
  letter-spacing: .14em;
  text-transform: uppercase;
  color: rgba(251, 246, 236, .72);
  text-align: right;
}
.hero-main {
  position: relative;
  z-index: 1;
  display: flex;
  gap: 32px;
  align-items: flex-end;
  justify-content: space-between;
  padding-top: 45px;
}
.eyebrow {
  margin: 0 0 15px;
  color: #d7b988;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: .22em;
}
.hero h1 {
  margin: 0;
  font-family: "Songti SC", "STSong", "Noto Serif CJK SC", Georgia, serif;
  font-size: clamp(54px, 7.7vw, 92px);
  font-weight: 600;
  letter-spacing: -.045em;
  line-height: 1.06;
}
.hero h1 em { font-style: normal; color: #e4b477; }
.hero-desc {
  max-width: 670px;
  margin: 22px 0 0;
  color: rgba(251, 246, 236, .78);
  font-size: 15px;
  line-height: 1.9;
}
.hero-desc strong { color: var(--cream); font-weight: 600; }
.hero-date {
  flex: 0 0 auto;
  width: 198px;
  padding: 18px 20px;
  border: 1px solid rgba(251, 246, 236, .25);
  border-radius: 2px;
  color: rgba(251, 246, 236, .75);
  font-size: 12px;
  line-height: 1.8;
}
.hero-date b { display: block; color: var(--cream); font-size: 27px; font-weight: 500; line-height: 1.35; }
.hero-date span { display: block; margin-top: 7px; letter-spacing: .03em; }
.container { padding: 0 54px; }
.metrics {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 18px;
  position: relative;
  z-index: 2;
  margin-top: -43px;
}
.metric {
  display: block;
  padding: 22px 24px 20px;
  background: var(--cream);
  border-top: 4px solid var(--kind);
  box-shadow: var(--shadow);
  text-decoration: none;
  transition: transform .18s ease, box-shadow .18s ease;
}
.metric:hover { transform: translateY(-3px); box-shadow: 0 20px 46px rgba(29, 44, 37, .16); }
.metric-yt { --kind: var(--yt); }
.metric-blog { --kind: var(--blog); }
.metric-twitter { --kind: var(--tw); }
.metric-top { display: flex; justify-content: space-between; align-items: center; }
.metric-name { font-size: 15px; font-weight: 700; letter-spacing: .02em; }
.metric-index { color: var(--muted); font-size: 11px; letter-spacing: .13em; }
.metric-number { display: flex; align-items: baseline; gap: 8px; margin-top: 10px; }
.metric-number strong { font-size: 44px; font-weight: 600; line-height: 1.05; letter-spacing: -.04em; color: var(--kind); }
.metric-number span { color: var(--ink-soft); font-size: 13px; }
.metric-detail { margin: 8px 0 0; color: var(--ink-soft); font-size: 12px; }
.metric-strip { display: flex; justify-content: space-between; gap: 12px; margin-top: 14px; padding-top: 10px; border-top: 1px solid var(--line); color: var(--muted); font-size: 11px; }
.metric-strip b { color: var(--ink-soft); font-weight: 500; }
.metric-unknown { color: var(--amber-text); }
.toc {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 22px;
  padding: 24px 0 18px;
  border-bottom: 1px solid var(--line);
  color: var(--muted);
  font-size: 12px;
}
.toc-label { margin-right: 4px; letter-spacing: .12em; font-weight: 700; color: var(--ink-soft); }
.toc a { text-decoration: none; padding-bottom: 2px; border-bottom: 1px solid transparent; }
.toc a:hover { border-color: var(--copper); color: var(--ink); }
.toc .toc-method { margin-left: auto; }
.intro-note {
  margin: 24px 0 0;
  padding: 17px 20px;
  border-left: 3px solid var(--copper);
  background: var(--paper-deep);
  color: var(--ink-soft);
  font-size: 13px;
  line-height: 1.85;
}
.intro-note strong { color: var(--ink); }
.platform { padding-top: 54px; scroll-margin-top: 15px; }
.section-head {
  display: flex;
  align-items: flex-start;
  gap: 18px;
  padding: 22px 0 18px;
  border-top: 2px solid var(--ink);
}
.section-yt { --kind: var(--yt); }
.section-blog { --kind: var(--blog); }
.section-twitter { --kind: var(--tw); }
.section-index {
  min-width: 52px;
  color: var(--kind);
  font-family: Georgia, serif;
  font-size: 31px;
  font-style: italic;
  line-height: 1.05;
}
.section-kicker { margin: 4px 0 2px; color: var(--kind); font-size: 10px; font-weight: 700; letter-spacing: .2em; }
.section-head h2 {
  margin: 0;
  font-family: "Songti SC", "STSong", Georgia, serif;
  font-size: 33px;
  font-weight: 600;
  letter-spacing: -.025em;
  line-height: 1.25;
}
.section-head h2 small { margin-left: 10px; color: var(--muted); font-family: inherit; font-size: 13px; font-weight: 400; letter-spacing: 0; }
.section-meta { margin: 5px 0 0; color: var(--muted); font-size: 12px; }
.update {
  display: grid;
  grid-template-columns: 108px minmax(0, 1fr);
  gap: 22px;
  padding: 22px 0 0;
}
.when {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  padding-top: 7px;
  color: var(--muted);
  line-height: 1.45;
}
.when-day { font-family: Georgia, serif; font-size: 21px; color: var(--ink-soft); letter-spacing: -.02em; }
.when-time { font-size: 15px; font-variant-numeric: tabular-nums; color: var(--kind); }
.when-rel { margin-top: 3px; font-size: 10px; letter-spacing: .03em; }
.card {
  position: relative;
  padding: 21px 24px 18px;
  background: #fffdf8;
  border: 1px solid var(--line);
  border-left: 3px solid var(--kind);
}
.who-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 14px; }
.who { display: flex; align-items: center; gap: 11px; min-width: 0; }
.avatar {
  flex: 0 0 auto;
  width: 38px;
  height: 38px;
  object-fit: cover;
  border-radius: 50%;
  border: 1px solid rgba(28, 48, 40, .15);
  background: var(--paper-deep);
}
.avatar-mono { display: inline-flex; align-items: center; justify-content: center; font-weight: 700; color: var(--cream); background: var(--kind); font-size: 15px; }
.who-text { min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.who-name { font-size: 14px; font-weight: 700; line-height: 1.5; }
.who-role { color: var(--muted); font-size: 11px; line-height: 1.5; overflow-wrap: anywhere; }
.badge {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border: 1px solid var(--kind);
  color: var(--kind);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: .05em;
  line-height: 1.7;
  white-space: nowrap;
}
.item-title { margin: 15px 0 5px; font-size: 21px; font-weight: 600; line-height: 1.45; letter-spacing: -.01em; }
.item-title a { text-decoration: none; background-image: linear-gradient(transparent 88%, rgba(187, 106, 63, .25) 88%); background-repeat: no-repeat; }
.item-title a:hover { color: var(--kind); }
.desc { margin: 8px 0 0; color: var(--ink-soft); font-size: 13px; line-height: 1.85; overflow-wrap: anywhere; }
.tweet-text {
  margin: 14px 0 0;
  padding: 2px 0 2px 17px;
  border-left: 2px solid color-mix(in srgb, var(--kind) 45%, transparent);
  color: #293c32;
  font-family: Georgia, "Songti SC", "STSong", serif;
  font-size: 16px;
  line-height: 1.8;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.meta-row { display: flex; flex-wrap: wrap; align-items: center; gap: 7px 12px; margin-top: 14px; color: var(--muted); font-size: 11px; }
.meta-row .kind-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--kind); display: inline-block; margin-right: 3px; }
.meta-row .spacer { flex: 1 1 30px; }
.meta-row a { color: var(--kind); font-weight: 600; text-decoration: none; border-bottom: 1px solid transparent; }
.meta-row a:hover { border-color: currentColor; }
.empty-card { padding: 32px 24px; border: 1px dashed var(--line); background: #fffdf8; color: var(--muted); font-size: 14px; text-align: center; }
.coverage {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 18px;
  margin-top: 24px;
  padding: 20px 22px;
  background: var(--paper-deep);
  border: 1px solid var(--line);
}
.coverage h3 { margin: 0 0 10px; color: var(--ink-soft); font-size: 13px; font-weight: 700; letter-spacing: .02em; }
.coverage h3 span { display: inline-block; min-width: 20px; margin-left: 4px; padding: 0 5px; border-radius: 20px; background: rgba(28, 48, 40, .09); text-align: center; font-size: 11px; }
.quiet { grid-column: 1 / -1; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chip { display: inline-block; padding: 3px 9px; border: 1px solid rgba(28, 48, 40, .12); background: rgba(255, 253, 248, .55); color: var(--ink-soft); font-size: 11px; line-height: 1.65; }
.pending { grid-column: 1 / -1; margin-top: 0; }
.pending p { margin: 0 0 9px; color: var(--ink-soft); font-size: 12px; }
.pending details { color: var(--muted); font-size: 11px; }
.pending summary { cursor: pointer; color: var(--amber-text); font-weight: 600; }
.pending ul { columns: 2; column-gap: 28px; margin: 10px 0 0; padding-left: 18px; }
.pending li { break-inside: avoid; margin: 0 0 5px; }
.pending .reason { color: var(--muted); }
.divider-or { display: flex; align-items: center; gap: 14px; color: var(--muted); font-size: 11px; letter-spacing: .12em; }
.divider-or::before, .divider-or::after { content: ""; flex: 1; height: 1px; background: var(--line); }
.footer { margin-top: 58px; padding: 34px 54px 28px; color: rgba(251, 246, 236, .76); background: var(--forest); font-size: 12px; line-height: 1.9; }
.footer-top { display: flex; align-items: flex-start; gap: 16px; padding-bottom: 16px; border-bottom: 1px solid rgba(251, 246, 236, .2); }
.footer-mark { display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 36px; border: 1px solid rgba(251, 246, 236, .5); border-radius: 50%; font-family: "Songti SC", "STSong", serif; color: #e4b477; font-size: 20px; flex: 0 0 auto; }
.footer h2 { margin: 0; color: var(--cream); font-family: "Songti SC", "STSong", serif; font-size: 23px; font-weight: 600; line-height: 1.35; }
.footer-sub { margin: 3px 0 0; color: rgba(251, 246, 236, .56); font-size: 11px; }
.method-list { display: grid; grid-template-columns: 1fr 1fr; gap: 11px 34px; margin: 18px 0 0; padding: 0; list-style: none; counter-reset: methods; }
.method-list li { position: relative; padding-left: 22px; counter-increment: methods; }
.method-list li::before { content: "0" counter(methods); position: absolute; left: 0; top: 0; color: #d7b988; font-family: Georgia, serif; font-size: 12px; }
.method-list b { color: var(--cream); font-weight: 600; }
.footer-foot { display: flex; justify-content: space-between; gap: 20px; margin-top: 22px; padding-top: 13px; border-top: 1px solid rgba(251, 246, 236, .18); color: rgba(251, 246, 236, .45); font-size: 10px; letter-spacing: .03em; }
.footer-foot a { color: rgba(251, 246, 236, .68); }
.to-top { display: block; text-align: center; margin: 32px 0 0; color: var(--muted); font-size: 11px; text-decoration: none; letter-spacing: .1em; }
@media (max-width: 800px) {
  .page { width: min(100% - 20px, 1120px); margin-top: 10px; }
  .hero { padding: 22px 24px 72px; }
  .hero-main { display: block; padding-top: 29px; }
  .hero-date { width: 100%; margin-top: 25px; display: flex; gap: 12px; align-items: baseline; }
  .hero-date b { font-size: 22px; }
  .hero-date span { margin-top: 0; }
  .container { padding: 0 24px; }
  .metrics { grid-template-columns: 1fr; gap: 10px; margin-top: -45px; }
  .metric { padding: 16px 20px; }
  .metric-number { margin-top: 4px; }
  .section-head h2 { font-size: 28px; }
  .update { grid-template-columns: 66px minmax(0, 1fr); gap: 11px; }
  .when-day { font-size: 17px; }
  .when-time { font-size: 13px; }
  .card { padding: 17px 16px 15px; }
  .item-title { font-size: 18px; }
  .coverage { grid-template-columns: 1fr; padding: 17px; }
  .pending ul { columns: 1; }
  .footer { padding: 28px 24px 22px; }
  .method-list { grid-template-columns: 1fr; }
  .footer-foot { display: block; }
  .footer-foot span { display: block; }
  .toc .toc-method { margin-left: 0; }
}
@media print {
  body { background: #fff; }
  body::before { display: none; }
  .page { width: 100%; margin: 0; box-shadow: none; }
  .hero, .footer, .metric, .card { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  .when { break-inside: avoid; }
  .card { break-inside: avoid; }
}
"""


_AVATAR_CACHE: dict[str, str] = {}


def avatar_data_uri(person: dict[str, Any]) -> str:
    pid = person.get("id", "")
    if pid in _AVATAR_CACHE:
        return _AVATAR_CACHE[pid]
    path = ROOT / (person.get("avatar") or "")
    uri = ""
    if Image is not None and person.get("avatar") and path.is_file():
        try:
            image = Image.open(path).convert("RGB")
            width, height = image.size
            side = min(width, height)
            left = max(0, (width - side) // 2)
            top = max(0, (height - side) // 2)
            image = image.crop((left, top, left + side, top + side)).resize(
                (88, 88), Image.Resampling.LANCZOS
            )
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=78, optimize=True)
            uri = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
        except Exception:
            uri = ""
    _AVATAR_CACHE[pid] = uri
    return uri


def fmt_local(dt: datetime, tz: ZoneInfo, pattern: str) -> str:
    return dt.astimezone(tz).strftime(pattern)


WEEKDAY_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def zh_date(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    return (
        f"{local.year} 年 {local.month} 月 {local.day} 日 · "
        f"{WEEKDAY_ZH[local.weekday()]}"
    )


def relative_time(dt: datetime, now: datetime) -> str:
    seconds = max(0, int((now - dt).total_seconds()))
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{seconds // 60} 分钟前"
    if seconds < 86400:
        return f"{seconds // 3600} 小时前"
    return f"{seconds // 86400} 天前"


def render_avatar(person: dict[str, Any]) -> str:
    uri = avatar_data_uri(person)
    if uri:
        return f'<img class="avatar" src="{uri}" alt="" loading="lazy">'
    initial = esc((person.get("name") or "?")[:1].upper())
    return f'<span class="avatar avatar-mono" aria-hidden="true">{initial}</span>'


def render_update(item: dict[str, Any], kind: str, tz: ZoneInfo, now: datetime) -> str:
    owners = item.get("owners") or []
    primary = owners[0] if owners else {"id": "", "name": "未知", "role": "", "avatar": ""}
    owner_names = " · ".join(owner.get("name", "") for owner in owners) or primary.get("name", "")
    dt = parse_dt(item["published_at"])
    if not dt:
        return ""
    if item.get("precision") == "date":
        day = fmt_local(dt, tz, "%m.%d")
        time_html = '<span class="when-time">日期</span>'
        meta_time = f"{fmt_local(dt, tz, '%Y-%m-%d')} · 站点仅提供日期"
    else:
        day = fmt_local(dt, tz, "%m.%d")
        time_html = f'<span class="when-time">{fmt_local(dt, tz, "%H:%M")}</span>'
        meta_time = fmt_local(dt, tz, "%Y-%m-%d %H:%M")
    title = esc(item.get("title") or "")
    url = esc(item.get("url") or "#")
    description = item.get("description") or ""
    body = ""
    if kind == "twitter":
        if description:
            body = f'<p class="tweet-text">{esc(trim(description, 520))}</p>'
    else:
        if title:
            body = f'<h3 class="item-title"><a href="{url}" target="_blank" rel="noopener noreferrer">{title}</a></h3>'
        if description:
            body += f'<p class="desc">{esc(trim(description, 260))}</p>'
    if kind == "twitter":
        heading = ""
    elif not title:
        heading = ""
    else:
        heading = ""
    meta_parts = [f'<span><i class="kind-dot"></i>{meta_time}（UTC+8）</span>']
    if item.get("metrics"):
        if kind == "twitter":
            meta_parts.append(f"<span>互动 {esc(item['metrics'].replace(' engagements', ''))}</span>")
        else:
            meta_parts.append(f"<span>{esc(item['metrics'])}</span>")
    read_label = "查看原帖 ↗" if kind == "twitter" else "阅读原文 ↗"
    rel_label = "按日期收录" if item.get("precision") == "date" else relative_time(dt, now)
    return f"""
<article class="update">
  <aside class="when">
    <span class="when-day">{day}</span>
    {time_html}
    <span class="when-rel">{esc(rel_label)}</span>
  </aside>
  <div class="card">
    <div class="who-row">
      <div class="who">
        {render_avatar(primary)}
        <div class="who-text">
          <span class="who-name">{esc(owner_names)}</span>
          <span class="who-role">{esc(primary.get("role", ""))}</span>
        </div>
      </div>
      <span class="badge">{esc(PLATFORM_SHORT[kind])}</span>
    </div>
    {heading}
    {body}
    <div class="meta-row">
      {''.join(meta_parts)}
      <span class="spacer"></span>
      <a href="{url}" target="_blank" rel="noopener noreferrer">{read_label}</a>
    </div>
  </div>
</article>"""


def render_platform(platform: dict[str, Any], tz: ZoneInfo, now: datetime) -> str:
    kind = platform["kind"]
    items = platform["items"]
    section_class = f"section-{kind}"
    renders = "\n".join(render_update(item, kind, tz, now) for item in items)
    if not items:
        renders = '<div class="empty-card">本轮在已核验来源中未发现更新。</div>'
    quiet = platform["quiet"]
    pending = platform["pending"]
    quiet_chips = "".join(f'<span class="chip">{esc(p["name"])}</span>' for p in quiet)
    if not quiet:
        quiet_block = ""
    else:
        quiet_block = f"""
<div class="quiet">
  <h3>已核验 · 本轮无更新 <span>{len(quiet)}</span></h3>
  <div class="chips">{quiet_chips}</div>
</div>"""
    pending_block = ""
    if pending:
        pending_rows = "".join(
            f'<li><b>{esc(p["name"])}</b> <span class="reason">— {esc(p["reason"])}</span></li>'
            for p in pending
        )
        pending_block = f"""
<div class="pending">
  <p><b>以下 {len(pending)} 位暂未确认</b>：没有取得可核验的时间线，<b>不代表没有更新</b>。</p>
  <details>
    <summary>查看未确认来源与原因</summary>
    <ul>{pending_rows}</ul>
  </details>
</div>"""
    coverage = ""
    if quiet_block or pending_block:
        coverage = f'<div class="coverage">{quiet_block}{pending_block}</div>'
    label = PLATFORM_LABELS[kind]
    meta = (
        f"{platform['accounts']} 个关注对象有该渠道 · 已核验 {platform['checked']} · "
        f"{platform['updated']} 位有更新 · {len(items)} 条作品"
    )
    return f"""
<section class="platform {section_class}" id="{kind}">
  <header class="section-head">
    <div class="section-index">{ {'youtube': '01', 'blog': '02', 'twitter': '03'}[kind] }</div>
    <div>
      <p class="section-kicker">{PLATFORM_KICKERS[kind]} / {label}</p>
      <h2>{esc(label)} <small>{len(items)} 条更新</small></h2>
      <p class="section-meta">{esc(meta)}</p>
    </div>
  </header>
  <div class="updates">{renders}</div>
  {coverage}
</section>"""


def generate_html(report: dict[str, Any]) -> str:
    tz = ZoneInfo(report.get("timezone", "Asia/Shanghai"))
    now = parse_dt(report["window_end"]) or datetime.now(timezone.utc)
    start = parse_dt(report["window_start"]) or (now - timedelta(hours=24))
    generated = parse_dt(report["generated_at"]) or now

    platform_cards = []
    for kind in PLATFORMS:
        platform = report["platforms"][kind]
        covered = platform["checked"]
        accounts = platform["accounts"]
        pct = min(100, round(100 * covered / accounts)) if accounts else 0
        unconfirmed_text = (
            f'<span class="metric-unknown">未确认 {platform["unconfirmed"]}</span>'
            if platform["unconfirmed"]
            else "全覆盖"
        )
        platform_cards.append(
            f"""
<a class="metric metric-{kind}" href="#{kind}">
  <div class="metric-top">
    <span class="metric-name">{esc(PLATFORM_LABELS[kind])}</span>
    <span class="metric-index">0{ {'youtube': 1, 'blog': 2, 'twitter': 3}[kind] } / 03</span>
  </div>
  <div class="metric-number"><strong>{platform["updated"]}</strong><span>位关注对象有更新</span></div>
  <p class="metric-detail">{len(platform["items"])} 条新作品 · {platform["accounts"]} 个可查账号</p>
  <div class="metric-strip"><span>已核验 <b>{covered}/{accounts}</b></span><span>{unconfirmed_text}</span></div>
  <div style="height:2px;margin-top:12px;background:rgba(28,48,40,.10)"><div style="width:{pct}%;height:2px;background:var(--kind)"></div></div>
</a>"""
        )

    sections = "\n".join(render_platform(report["platforms"][kind], tz, now) for kind in PLATFORMS)
    window_start = fmt_local(start, tz, "%Y-%m-%d %H:%M")
    window_end = fmt_local(now, tz, "%Y-%m-%d %H:%M")
    generated_local = fmt_local(generated, tz, "%Y-%m-%d %H:%M")
    summary = report["summary"]
    hero_desc = (
        f"自动巡检 <strong>{report['people_count']}</strong> 位关注对象的 YouTube、博客与 X 动态；"
        f"窗口内共捕获 <strong>{summary['total_items']}</strong> 条作品，"
        f"来自 <strong>{summary['total_updated_people']}</strong> 位关注对象。"
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>值得关注的人 · 24 小时更新 · {generated_local[:10]}</title>
<style>{CSS}</style>
</head>
<body>
<div class="page">
  <header class="hero" id="top">
    <div class="hero-top">
      <div class="brand"><span class="brand-mark">合</span><span>合一投研资讯 <small>· 一手信息</small></span></div>
      <div class="hero-top-right">DAILY WATCH<br>24H EDITION</div>
    </div>
    <div class="hero-main">
      <div>
        <p class="eyebrow">WHO TO FOLLOW / DAILY DIGEST</p>
        <h1>值得关注的人<br><em>24 小时更新</em></h1>
        <p class="hero-desc">{hero_desc}</p>
      </div>
      <div class="hero-date">
        <b>{generated_local[:10]}</b>
        <span>数据窗口<br>{window_start} → {window_end}<br>Asia/Shanghai · UTC+8</span>
      </div>
    </div>
  </header>

  <div class="container">
    <div class="metrics">{''.join(platform_cards)}</div>
    <nav class="toc" aria-label="目录">
      <span class="toc-label">本期目录</span>
      <a href="#youtube">01 YouTube</a>
      <a href="#blog">02 博客</a>
      <a href="#twitter">03 X / Twitter</a>
      <a class="toc-method" href="#method">数据口径与来源 ↓</a>
    </nav>
    <p class="intro-note">
      <strong>先看这里：</strong>只有成功取得时间线并落在窗口内的作品才会出现在下方；“已核验、无更新”与“未确认”分开展示，
      后者表示来源暂时取不到可核验数据，不等同于没有更新。同一作品被多个关注条目共同指向时只展示一次。
    </p>
    {sections}
    <a class="to-top" href="#top">↑ 回到顶部</a>
  </div>

  <footer class="footer" id="method">
    <div class="footer-top">
      <span class="footer-mark">合</span>
      <div>
        <h2>口径与数据源</h2>
        <p class="footer-sub">AUTOMATION NOTES / READ BEFORE USE</p>
      </div>
    </div>
    <ol class="method-list">
      <li><b>时间窗.</b> 最近 {report.get("window_hours", 24)} 小时：{window_start} — {window_end}（Asia/Shanghai，UTC+8）。只收录首次发布时间落入窗口的作品；站点仅给日期的，按本地日期计入并标记。</li>
      <li><b>YouTube.</b> 频道页解析 channel_id，读取 YouTube 官方频道 RSS（每频道最近 15 条）；以视频发布时间筛选。共享频道作品只计一次。</li>
      <li><b>博客.</b> 优先读取 RSS / Atom；没有订阅源的站点尝试官方 sitemap 与文章页 datePublished 元数据。无法取得可核验文章时间线的站点列为“未确认”。</li>
      <li><b>X / Twitter.</b> 通过公开 LunarCrush 账号页读取近期帖子（每账号最多展示最近 4 条），只作“是否有更新”的线索；当前环境没有可用的 X 登录态。索引没有数据的账号列为“未确认”。</li>
      <li><b>准确性.</b> 标题、摘要、互动数字来自各来源公开 Feed；仅做节选与转义排版。外链指向原始作品，未抓取付费墙后的正文。</li>
      <li><b>名单.</b> 读取 people.json 当前版本（{report.get('people_count', 0)} 人，更新日期 {esc(report.get('roster_updated', '未标注'))}）；名单增加后下一次任务自动覆盖。</li>
    </ol>
    <div class="footer-foot">
      <span>生成时间 · {generated_local}（UTC+8） · 自动巡检脚本 scripts/daily_digest.py</span>
      <span><a href="#top">回到顶部 ↑</a></span>
    </div>
  </footer>
</div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Upload to IMA
# ---------------------------------------------------------------------------


def _node_executable() -> str:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("找不到 node，可执行 IMA 上传失败")
    return node


def _run_node(script: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [_node_executable(), str(script), *args],
        cwd=str(IMA_SKILL_DIR),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        message = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(message[:2000] or f"{script.name} 退出码 {proc.returncode}")
    return proc


def ima_api(endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
    script = IMA_SKILL_DIR / "ima_api.cjs"
    if not script.is_file():
        raise RuntimeError(f"找不到 IMA 技能脚本：{script}")
    proc = _run_node(script, endpoint, json.dumps(payload, ensure_ascii=False), timeout=180)
    try:
        response = json.loads(proc.stdout)
    except Exception as exc:
        raise RuntimeError(f"IMA 响应不是合法 JSON：{type(exc).__name__}") from exc
    if response.get("code") != 0:
        raise RuntimeError(str(response.get("msg") or f"IMA 业务错误 code={response.get('code')}"))
    return response.get("data") or {}


def upload_to_ima(report_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Execute the IMA file-upload workflow, in the required order."""
    ima = config["ima"]
    kb_id = ima["knowledge_base_id"]
    folder_id = ima["folder_id"]
    preflight_script = IMA_SKILL_DIR / "knowledge-base" / "scripts" / "preflight-check.cjs"
    cos_script = IMA_SKILL_DIR / "knowledge-base" / "scripts" / "cos-upload.cjs"
    if not preflight_script.is_file() or not cos_script.is_file():
        raise RuntimeError(f"IMA 技能脚本不完整：{IMA_SKILL_DIR}")

    # Step 1: original-file preflight. Do not continue if it fails.
    proc = _run_node(preflight_script, "--file", str(report_path), timeout=60)
    preflight = json.loads(proc.stdout)
    if not preflight.get("pass"):
        raise RuntimeError(f"IMA 文件预检未通过：{preflight.get('reason', '未知原因')}")
    file_name = str(preflight["file_name"])
    file_size = int(preflight["file_size"])
    media_type = int(preflight["media_type"])
    content_type = str(preflight["content_type"])
    file_ext = str(preflight["file_ext"])

    # Step 2: duplicate-name check. Never silently overwrite.
    check = ima_api(
        "openapi/wiki/v1/check_repeated_names",
        {
            "params": [{"name": file_name, "media_type": media_type}],
            "knowledge_base_id": kb_id,
            "folder_id": folder_id,
        },
    )
    repeated = bool((check.get("results") or [{}])[0].get("is_repeated"))
    if repeated:
        raise RuntimeError(f"IMA 中已存在同名文件：{file_name}；按规则停止，未覆盖")

    # Step 3: create media + COS credentials.
    created = ima_api(
        "openapi/wiki/v1/create_media",
        {
            "file_name": file_name,
            "file_size": file_size,
            "content_type": content_type,
            "knowledge_base_id": kb_id,
            "file_ext": file_ext,
        },
    )
    create_media_id = str(created.get("media_id") or "")
    credential = created.get("cos_credential") or {}
    required_cred = ("secret_id", "secret_key", "token", "bucket_name", "region", "cos_key")
    if not create_media_id or any(not credential.get(key) for key in required_cred):
        raise RuntimeError("IMA create_media 未返回完整上传凭证")

    # Step 4: COS upload. Do not remove credential values from memory until done.
    cos_args = [
        "--file",
        str(report_path),
        "--secret-id",
        str(credential["secret_id"]),
        "--secret-key",
        str(credential["secret_key"]),
        "--token",
        str(credential["token"]),
        "--bucket",
        str(credential["bucket_name"]),
        "--region",
        str(credential["region"]),
        "--cos-key",
        str(credential["cos_key"]),
        "--content-type",
        content_type,
        "--timeout",
        "120000",
    ]
    if credential.get("start_time"):
        cos_args += ["--start-time", str(credential["start_time"])]
    if credential.get("expired_time"):
        cos_args += ["--expired-time", str(credential["expired_time"])]
    _run_node(cos_script, *cos_args, timeout=150)

    # Step 5: finalize knowledge. Only reached after successful COS upload.
    added = ima_api(
        "openapi/wiki/v1/add_knowledge",
        {
            "media_type": media_type,
            "media_id": create_media_id,
            "title": file_name,
            "knowledge_base_id": kb_id,
            "folder_id": folder_id,
            "file_info": {
                "cos_key": str(credential["cos_key"]),
                "file_size": file_size,
                "file_name": file_name,
            },
        },
    )
    final_media_id = str(added.get("media_id") or create_media_id)
    return {
        "media_id": final_media_id,
        "file_name": file_name,
        "knowledge_base_id": kb_id,
        "folder_id": folder_id,
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
    }


def verify_ima_upload(upload_result: dict[str, Any]) -> bool:
    """Confirm the newly-uploaded title is present in the target folder."""
    target_title = upload_result.get("file_name", "")
    if not target_title:
        return False
    for attempt in range(3):
        try:
            data = ima_api(
                "openapi/wiki/v1/get_knowledge_list",
                {
                    "knowledge_base_id": upload_result["knowledge_base_id"],
                    "folder_id": upload_result["folder_id"],
                    "cursor": "",
                    "limit": 50,
                },
            )
            entries = data.get("knowledge_list") or []
            if any(entry.get("title") == target_title for entry in entries):
                return True
        except Exception:
            pass
        if attempt < 2:
            time.sleep(1.0)
    return False


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def fetch_all(
    people: list[dict[str, Any]], config: dict[str, Any], *, now_utc: datetime, start_utc: datetime, tz: ZoneInfo
) -> list[dict[str, Any]]:
    groups = build_groups(people)
    results: list[dict[str, Any]] = []

    yt_cache = load_yt_cache()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        yt_results = list(
            pool.map(
                lambda g: fetch_youtube_group(
                    g, yt_cache, start=start_utc, now=now_utc, tz=tz
                ),
                groups["youtube"],
            )
        )
    write_json(YT_CACHE_PATH, yt_cache)
    results.extend(yt_results)
    log(f"  YouTube：{len(yt_results)} 个频道 · 成功 {sum(r['status'] == 'ok' for r in yt_results)}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
        blog_results = list(
            pool.map(
                lambda g: fetch_blog_group(g, config, start=start_utc, now=now_utc, tz=tz),
                groups["blog"],
            )
        )
    results.extend(blog_results)
    log(f"  博客：{len(blog_results)} 个来源 · 成功 {sum(r['status'] == 'ok' for r in blog_results)}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        twitter_results = list(
            pool.map(
                lambda g: fetch_twitter_group(g, start=start_utc, now=now_utc, tz=tz),
                groups["twitter"],
            )
        )
    results.extend(twitter_results)
    log(f"  X / Twitter：{len(twitter_results)} 个账号 · 成功 {sum(r['status'] == 'ok' for r in twitter_results)}")

    # One isolated retry for transient network errors. Sites with genuinely
    # unavailable feeds are left as "unconfirmed" and are not hammered.
    transient_tokens = (
        "timeout",
        "timed out",
        "connection",
        "429",
        "500",
        "502",
        "503",
        "504",
        "reset",
    )

    def is_transient(result: dict[str, Any]) -> bool:
        if result.get("status") == "ok":
            return False
        note = (result.get("note") or "").lower()
        return any(token in note for token in transient_tokens)

    recovered = 0
    for index, result in enumerate(results):
        if not is_transient(result):
            continue
        groups_for_kind = groups[result["kind"]]
        matching_group = next(
            (g for g in groups_for_kind if g["person_ids"] == result["person_ids"]),
            None,
        )
        if matching_group is None:
            continue
        time.sleep(0.8)
        if result["kind"] == "youtube":
            fresh = fetch_youtube_group(
                matching_group, yt_cache, start=start_utc, now=now_utc, tz=tz
            )
        elif result["kind"] == "blog":
            fresh = fetch_blog_group(
                matching_group, config, start=start_utc, now=now_utc, tz=tz
            )
        else:
            fresh = fetch_twitter_group(
                matching_group, start=start_utc, now=now_utc, tz=tz
            )
        if fresh.get("status") == "ok":
            results[index] = fresh
            recovered += 1
    if recovered:
        log(f"  网络失败重试：恢复 {recovered} 个来源")
    return results


def make_report_filename(now_local: datetime) -> str:
    return f"值得关注的人-24小时更新-{now_local.strftime('%Y-%m-%d-%H%M%S')}.html"


def main() -> int:
    parser = argparse.ArgumentParser(description="Who To Follow daily 24h digest")
    parser.add_argument(
        "--upload-ima",
        action="store_true",
        help="上传生成的 HTML 到 IMA「合一投研资讯 / 一手信息」",
    )
    parser.add_argument("--now", help="用于调试的窗口终点 ISO 时间（默认当前时间）")
    args = parser.parse_args()

    roster = load_roster()
    config = load_config()
    tz = ZoneInfo(config.get("timezone", "Asia/Shanghai"))
    now_utc = parse_dt(args.now) if args.now else datetime.now(timezone.utc)
    if now_utc is None:
        raise RuntimeError("--now 不是合法时间")
    start_utc = now_utc - timedelta(hours=int(config.get("window_hours", 24)))

    log(
        f"开始巡检：{len(roster['people'])} 人 · "
        f"{fmt_local(start_utc, tz, '%Y-%m-%d %H:%M')} → {fmt_local(now_utc, tz, '%Y-%m-%d %H:%M')}（{tz.key}）"
    )
    results = fetch_all(roster["people"], config, now_utc=now_utc, start_utc=start_utc, tz=tz)
    report = merge_and_build_report(
        roster, config, results, now_utc=now_utc, start_utc=start_utc, tz=tz
    )
    report["window_hours"] = int(config.get("window_hours", 24))

    ok_sources = sum(1 for result in results if result["status"] == "ok")
    if ok_sources == 0:
        log("失败：所有来源都未成功，不生成也不上传报告。")
        return 2

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    now_local = now_utc.astimezone(tz)
    filename = make_report_filename(now_local)
    report_path = REPORT_DIR / filename
    html_text = generate_html(report)
    report_path.write_text(html_text, encoding="utf-8")
    json_path = report_path.with_suffix(".json")
    write_json(json_path, report)
    (REPORT_DIR / "latest.html").write_text(html_text, encoding="utf-8")
    write_json(REPORT_DIR / "latest.json", report)
    summary = report["summary"]
    log(f"报告已生成：{report_path}")
    log(
        f"摘要：{summary['total_items']} 条更新 · {summary['total_updated_people']} 位关注对象有更新 · "
        f"成功来源 {ok_sources}/{len(results)}"
    )
    for kind in PLATFORMS:
        p = report["platforms"][kind]
        log(
            f"  {PLATFORM_LABELS[kind]}：{p['updated']} 位有更新 / {len(p['items'])} 条 · "
            f"已核验 {p['checked']}/{p['accounts']} · 未确认 {p['unconfirmed']}"
        )

    upload_path = report_path.with_suffix(".upload.json")
    if args.upload_ima:
        log("开始上传 IMA：合一投研资讯 / 一手信息 ...")
        upload_result = upload_to_ima(report_path, config)
        upload_result["verified_in_folder"] = verify_ima_upload(upload_result)
        upload_result["report_path"] = str(report_path)
        write_json(upload_path, upload_result)
        log(
            f"IMA 上传成功：{upload_result['file_name']} · media_id={upload_result['media_id']}"
            f" · 文件夹核验={'通过' if upload_result['verified_in_folder'] else '未找到（请稍后复查）'}"
        )
    else:
        log("未指定 --upload-ima，仅本地生成（未上传）。")
        upload_path = None

    log("完成。")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
