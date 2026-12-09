#!/usr/bin/env python3
"""Automatically cross-post X (Twitter) posts from an RSS/Atom feed to Mastodon and Bluesky."""

from __future__ import annotations

import argparse
import dataclasses
import email.utils
import fcntl
import html
import io
import json
import logging
import mimetypes
import os
import re
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]

LOG = logging.getLogger("x-crossposter")

DEFAULT_USER_AGENT = "gelecekbilimde-x-crossposter/1.0 (+https://github.com/gelecekbilimde/x-crossposter)"
BSKY_MAX_IMAGE_BYTES = 976_000  # Bluesky blob limit is 1,000,000 bytes (~976.56 KiB)
MAX_IMAGES = 4
HTTP_TIMEOUT = 25
VIDEO_TIMEOUT = 180
MAX_VIDEO_BYTES = 100_000_000  # Bluesky's video limit; most Mastodon servers allow ~40-100 MB
BSKY_VIDEO_SERVICE = "https://video.bsky.app"
# How long after the previous own post a self-reply without reply context is still treated as its thread
SELF_THREAD_FALLBACK_WINDOW = timedelta(hours=6)

TWEET_ID_RE = re.compile(r"/status(?:es)?/(\d+)")
URL_RE = re.compile(r"https?://[^\s<>()\"']+")
# Hashtag regex supporting Unicode letters/numbers/underscores (e.g. Turkish characters)
HASHTAG_RE = re.compile(r"(?:(?<=\s)|^)#([^\W\d_][\w]*)", re.UNICODE)
TRAILING_PUNCT = ".,;:!?)]}\"'"


@dataclasses.dataclass
class MediaItem:
    url: str
    alt: str = ""
    width: int | None = None
    height: int | None = None


@dataclasses.dataclass
class Person:
    """Someone to tag on Mastodon/Bluesky when a post names them (they may have no X account)."""

    name: str = ""
    x: str = ""
    mastodon: str = ""  # "@user@instance"
    bluesky: str = ""  # "handle.bsky.social" (no @)

    def handle_for(self, platform: str) -> str:
        if platform == "mastodon" and self.mastodon:
            return "@" + self.mastodon.lstrip("@")
        if platform == "bluesky" and self.bluesky:
            return "@" + self.bluesky.lstrip("@")
        return ""


@dataclasses.dataclass
class DownloadedMedia:
    url: str
    data: bytes
    content_type: str
    alt: str = ""
    width: int | None = None
    height: int | None = None


@dataclasses.dataclass
class FeedPost:
    post_id: str
    source_url: str
    x_url: str
    text: str
    published_at: datetime | None
    is_retweet: bool
    is_reply: bool
    media: list[MediaItem] = dataclasses.field(default_factory=list)
    videos: list[MediaItem] = dataclasses.field(default_factory=list)
    reply_to_id: str | None = None
    reply_to_user: str | None = None
    is_self_reply: bool = False


@dataclasses.dataclass
class Config:
    rss_urls: list[str]
    state_file: Path
    lock_file: Path
    x_username: str

    # Filtering & formatting
    include_retweets: bool = False
    include_replies: bool = False
    include_self_threads: bool = True
    include_videos: bool = True
    people: list[Person] = dataclasses.field(default_factory=list)
    append_x_link: bool = False
    rewrite_nitter_links: bool = True
    max_posts_per_run: int = 5
    max_post_age_hours: int = 24
    post_language: str = ""

    # Mastodon
    mastodon_instance: str = ""
    mastodon_access_token: str = ""
    mastodon_visibility: str = "public"
    mastodon_char_limit: int = 500

    # Bluesky
    bsky_pds_url: str = "https://bsky.social"
    bsky_handle: str = ""
    bsky_app_password: str = ""
    bsky_char_limit: int = 300

    @property
    def mastodon_enabled(self) -> bool:
        return bool(self.mastodon_instance and self.mastodon_access_token)

    @property
    def bsky_enabled(self) -> bool:
        return bool(self.bsky_handle and self.bsky_app_password)


def load_dotenv(path: Path) -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].strip()
        os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return int(val.strip())


def load_people(path: Path) -> list[Person]:
    """Load the people-to-mention list (YAML list of {name, x, mastodon, bluesky}). Missing file = empty."""
    if not path.is_file():
        return []
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:  # pragma: no cover
        LOG.warning("PyYAML is not installed; ignoring %s", path)
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    if isinstance(raw, dict):
        raw = raw.get("people") or []
    people: list[Person] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        person = Person(
            name=str(entry.get("name") or "").strip(),
            x=str(entry.get("x") or "").lstrip("@").strip(),
            mastodon=str(entry.get("mastodon") or "").strip(),
            bluesky=str(entry.get("bluesky") or "").lstrip("@").strip(),
        )
        if (person.name or person.x) and (person.mastodon or person.bluesky):
            people.append(person)
    return people


def load_config(base_dir: Path) -> Config:
    rss_raw = os.environ.get("X_RSS_URLS") or os.environ.get("X_RSS_URL", "")
    rss_urls = [u.strip() for u in rss_raw.split(",") if u.strip()]

    state_raw = os.environ.get("STATE_FILE_PATH", str(base_dir / "state.json"))
    state_file = Path(state_raw).expanduser()
    lock_file = Path(os.environ.get("LOCK_FILE_PATH", str(state_file.with_suffix(".lock")))).expanduser()

    return Config(
        rss_urls=rss_urls,
        state_file=state_file,
        lock_file=lock_file,
        x_username=os.environ.get("X_USERNAME", "gelecekbilimde").lstrip("@").strip(),
        include_retweets=_env_bool("INCLUDE_RETWEETS", False),
        include_replies=_env_bool("INCLUDE_REPLIES", False),
        include_self_threads=_env_bool("INCLUDE_SELF_THREADS", True),
        include_videos=_env_bool("INCLUDE_VIDEOS", True),
        people=load_people(Path(os.environ.get("PEOPLE_FILE", str(base_dir / "people.yml"))).expanduser()),
        append_x_link=_env_bool("APPEND_X_LINK", False),
        rewrite_nitter_links=_env_bool("REWRITE_NITTER_LINKS", True),
        max_posts_per_run=_env_int("MAX_POSTS_PER_RUN", 5),
        max_post_age_hours=_env_int("MAX_POST_AGE_HOURS", 24),
        post_language=os.environ.get("POST_LANGUAGE", "tr").strip(),
        mastodon_instance=os.environ.get("MASTODON_INSTANCE", "").rstrip("/").strip(),
        mastodon_access_token=os.environ.get("MASTODON_ACCESS_TOKEN", "").strip(),
        mastodon_visibility=os.environ.get("MASTODON_VISIBILITY", "public").strip(),
        mastodon_char_limit=_env_int("MASTODON_CHAR_LIMIT", 500),
        bsky_pds_url=os.environ.get("BSKY_PDS_URL", "https://bsky.social").rstrip("/").strip(),
        bsky_handle=os.environ.get("BSKY_HANDLE", "").lstrip("@").strip(),
        bsky_app_password=os.environ.get("BSKY_APP_PASSWORD", "").strip(),
        bsky_char_limit=_env_int("BSKY_CHAR_LIMIT", 300),
    )


class StateStore:
    """Atomic JSON state store tracking per-platform cross-post status (git-friendly)."""

    def __init__(self, state_path: Path) -> None:
        self.path = state_path
        self.data: dict[str, Any] = {"version": 1, "posts": {}}
        if self.path.is_file():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("posts"), dict):
                self.data = loaded

    def get(self, post_id: str) -> dict[str, Any] | None:
        return self.data["posts"].get(post_id)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(self.data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def mark_seeded(self, post: FeedPost) -> bool:
        """Record a post as already seen without cross-posting it. Returns True if newly added."""
        if post.post_id in self.data["posts"]:
            return False
        now = datetime.now(timezone.utc).isoformat()
        self.data["posts"][post.post_id] = {
            "x_url": post.x_url,
            "published_at": post.published_at.isoformat() if post.published_at else None,
            "mastodon_id": None,
            "bsky_uri": None,
            "seeded": True,
            "created_at": now,
            "updated_at": now,
        }
        self._save()
        return True

    def upsert_result(
        self,
        post: FeedPost,
        *,
        mastodon_id: str | None = None,
        bsky_uri: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        existing = self.data["posts"].get(post.post_id)
        if existing is None:
            self.data["posts"][post.post_id] = {
                "x_url": post.x_url,
                "published_at": post.published_at.isoformat() if post.published_at else None,
                "mastodon_id": mastodon_id,
                "bsky_uri": bsky_uri,
                "seeded": False,
                "created_at": now,
                "updated_at": now,
            }
        else:
            if mastodon_id is not None:
                existing["mastodon_id"] = mastodon_id
            if bsky_uri is not None:
                existing["bsky_uri"] = bsky_uri
            existing["updated_at"] = now
        self._save()


class _FeedHTMLParser(HTMLParser):
    """Extracts plain text (preserving line breaks and link targets) and image tags from RSS HTML."""

    def __init__(self, base_url: str, rewrite_nitter_links: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.base_host = urllib.parse.urlparse(base_url).netloc.lower()
        self.rewrite_nitter_links = rewrite_nitter_links
        self._chunks: list[str] = []
        self.images: list[MediaItem] = []
        self.videos: list[MediaItem] = []
        # RSSHub (includeReplyContext=1) prepends the parent posts in <div class="rsshub-reply-context">.
        # Its links are collected (the last one is the direct parent) and its text/media are skipped.
        self.reply_context_links: list[str] = []
        self._reply_context_depth = 0
        self._in_ignored_tag = 0
        self._current_href: str | None = None
        self._link_text_parts: list[str] = []
        self._current_video: MediaItem | None = None

    @staticmethod
    def _int_attr(value: str) -> int | None:
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def _add_video(self, src: str, attr_map: dict[str, str]) -> MediaItem | None:
        src = src.strip()
        if not src:
            return None
        resolved = urllib.parse.urljoin(self.base_url, src)
        if any(v.url == resolved for v in self.videos):
            return None
        item = MediaItem(
            url=resolved,
            width=self._int_attr(attr_map.get("width", "")),
            height=self._int_attr(attr_map.get("height", "")),
        )
        self.videos.append(item)
        return item

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if self._reply_context_depth:
            if tag == "div":
                self._reply_context_depth += 1
            elif tag == "a" and attr_map.get("href"):
                self.reply_context_links.append(urllib.parse.urljoin(self.base_url, attr_map["href"].strip()))
            return
        if tag == "div" and "rsshub-reply-context" in attr_map.get("class", "").split():
            self._reply_context_depth = 1
            return

        if tag in ("script", "style"):
            self._in_ignored_tag += 1
            return

        if tag == "video":
            # Hidden 0x0 copies (RSSHub "pics prefix") repeat the same src and are de-duplicated
            self._current_video = self._add_video(attr_map.get("src", ""), attr_map)
            return
        if tag == "source":
            if attr_map.get("type", "video/mp4").lower().startswith("video/") or not attr_map.get("type"):
                self._add_video(attr_map.get("src", ""), attr_map)
            return

        if tag == "br":
            self._append("\n")
        elif tag in ("p", "div", "blockquote"):
            if self._chunks and not self._chunks[-1].endswith("\n"):
                self._append("\n")
        elif tag == "a":
            self._current_href = attr_map.get("href", "").strip()
            self._link_text_parts = []
        elif tag == "img":
            src = attr_map.get("src", "").strip()
            alt = attr_map.get("alt", "").strip()
            if src:
                resolved = urllib.parse.urljoin(self.base_url, src)
                if not _is_ignored_image(resolved, alt):
                    self.images.append(MediaItem(url=resolved, alt=alt))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._reply_context_depth:
            if tag == "div":
                self._reply_context_depth -= 1
            return
        if tag == "video":
            self._current_video = None
            return
        if tag in ("script", "style") and self._in_ignored_tag > 0:
            self._in_ignored_tag -= 1
            return

        if tag in ("p", "div", "blockquote"):
            self._append("\n\n")
        elif tag == "a":
            link_text = "".join(self._link_text_parts).strip()
            href = self._current_href or ""
            self._current_href = None
            self._link_text_parts = []
            rendered = self._render_link(link_text, href)
            if rendered:
                self._append(rendered)

    def handle_data(self, data: str) -> None:
        if self._in_ignored_tag > 0 or self._reply_context_depth or self._current_video is not None:
            return
        if self._current_href is not None:
            self._link_text_parts.append(data)
        else:
            self._append(data)

    def _append(self, text: str) -> None:
        if self._current_href is not None:
            self._link_text_parts.append(text)
        else:
            self._chunks.append(text)

    def _render_link(self, link_text: str, href: str) -> str:
        if not href:
            return link_text

        resolved = urllib.parse.urljoin(self.base_url, href)
        parsed = urllib.parse.urlparse(resolved)

        # Skip bare image-wrapper links (<a><img/></a>) that had no visible text
        if not link_text:
            return ""

        # Keep @mentions and #hashtags as clean text instead of Nitter profile/search URLs
        if link_text.startswith(("@", "#")):
            return link_text

        # Drop pic.twitter.com / Nitter media proxy text links when images are attached
        lowered_text = link_text.lower()
        if lowered_text.startswith(("pic.twitter.com/", "pic.x.com/")):
            return ""
        if self.base_host and parsed.netloc.lower() == self.base_host and "/pic/" in parsed.path:
            return ""

        # Expand truncated visible URLs like "example.com/some/very..." to their full href
        if link_text.endswith("…") or link_text.endswith("...") or link_text.startswith(("http://", "https://")):
            return _normalize_url(resolved, self.base_host, self.rewrite_nitter_links)

        # If the link text looks like a bare domain/path (e.g. "youtu.be/abc"), use the full href
        if re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(/.*)?$", link_text):
            return _normalize_url(resolved, self.base_host, self.rewrite_nitter_links)

        return link_text

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        raw = html.unescape(raw)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        cleaned = "\n".join(lines)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        return cleaned


def _is_ignored_image(url: str, alt: str) -> bool:
    lower = url.lower()
    if any(skip in lower for skip in ("/emoji/", "twemoji", "abs-0.twimg.com/emoji", "profile_images", "favicon")):
        return True
    if alt and len(alt) <= 2 and any(unicodedata.category(ch) == "So" for ch in alt):
        return True
    return False


def _normalize_url(url: str, feed_host: str, rewrite_nitter_links: bool) -> str:
    parsed = urllib.parse.urlparse(url)
    if rewrite_nitter_links and feed_host and parsed.netloc.lower() == feed_host:
        if TWEET_ID_RE.search(parsed.path) or parsed.path.count("/") == 1:
            return urllib.parse.urlunparse(("https", "x.com", parsed.path, "", "", ""))
    if parsed.fragment == "m" and TWEET_ID_RE.search(parsed.path):
        return urllib.parse.urlunparse(parsed._replace(fragment=""))
    return url


def canonicalize_x_url(source_url: str, fallback_username: str = "") -> tuple[str, str]:
    """Return (post_id, canonical_x_url) from a feed item link or guid."""
    parsed = urllib.parse.urlparse(source_url)
    match = TWEET_ID_RE.search(parsed.path)
    if match:
        tweet_id = match.group(1)
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        username = fallback_username
        if len(parts) >= 3 and parts[1] in ("status", "statuses"):
            username = parts[0]
        if username:
            return tweet_id, f"https://x.com/{username}/status/{tweet_id}"
        return tweet_id, f"https://x.com/i/web/status/{tweet_id}"
    return source_url.strip(), source_url.strip()


def parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip()
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        iso = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _find_child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local_name(child.tag) in wanted and child.text:
            return child.text.strip()
    return ""


def parse_feed(
    xml_bytes: bytes,
    feed_url: str,
    *,
    x_username: str = "",
    rewrite_nitter_links: bool = True,
) -> list[FeedPost]:
    """Parse an RSS 2.0 or Atom feed into chronologically ordered FeedPost objects."""
    root = ET.fromstring(xml_bytes)
    root_name = _local_name(root.tag)

    is_atom = root_name == "feed"
    if is_atom:
        raw_entries = [el for el in root if _local_name(el.tag) == "entry"]
    else:
        channel = next((el for el in root if _local_name(el.tag) == "channel"), root)
        raw_entries = [el for el in channel if _local_name(el.tag) == "item"]

    posts: list[FeedPost] = []
    for entry in raw_entries:
        title = _find_child_text(entry, "title")
        guid = _find_child_text(entry, "guid", "id")

        link = ""
        if is_atom:
            for child in entry:
                if _local_name(child.tag) == "link":
                    rel = child.attrib.get("rel", "alternate")
                    href = child.attrib.get("href", "").strip()
                    if href and rel == "alternate":
                        link = href
                        break
                    if href and not link:
                        link = href
        else:
            link = _find_child_text(entry, "link")

        source_url = link or guid
        if not source_url:
            continue

        post_id, x_url = canonicalize_x_url(source_url, fallback_username=x_username)

        pub_raw = _find_child_text(entry, "pubdate", "published", "updated", "date")
        published_at = parse_datetime(pub_raw)

        body_html = (
            _find_child_text(entry, "encoded", "content")
            or _find_child_text(entry, "description", "summary")
            or title
        )

        parser = _FeedHTMLParser(feed_url, rewrite_nitter_links=rewrite_nitter_links)
        parser.feed(body_html)
        parser.close()
        text = parser.get_text() or html.unescape(title).strip()

        title_clean = html.unescape(title).strip()
        is_retweet = bool(
            re.match(r"^(?:RT\s+by\s+@|RT\s+@|Re\s+tweeted|🔁)", title_clean, re.IGNORECASE)
            or re.match(r"^RT\s+@", text)
        )

        # RSSHub marks replies with a "Re " prefix in front of the text ("Re @user ...").
        # X often drops the leading "@user" of replies, leaving just "Re <text>"; the reply context confirms it.
        rsshub_reply_prefix = bool(
            re.match(r"^(?:Re|↩️)\s+@", text) or (parser.reply_context_links and re.match(r"^(?:Re|↩️)\s", text))
        )
        if rsshub_reply_prefix:
            text = re.sub(r"^(?:Re|↩️)\s+", "", text)

        reply_to_id: str | None = None
        reply_to_user: str | None = None
        if parser.reply_context_links:
            parent_url = next(
                (u for u in reversed(parser.reply_context_links) if TWEET_ID_RE.search(urllib.parse.urlparse(u).path)),
                "",
            )
            if parent_url:
                reply_to_id, _ = canonicalize_x_url(parent_url)
                parts = [p for p in urllib.parse.urlparse(parent_url).path.strip("/").split("/") if p]
                if parts:
                    reply_to_user = parts[0]

        leading = re.match(r"^((?:@\w{1,15}\s+)+)", text)
        leading_mentions = re.findall(r"@(\w{1,15})", leading.group(1)) if leading else []
        if reply_to_user is None and leading_mentions and (rsshub_reply_prefix or re.match(r"^R\s+to\s+@", title_clean, re.IGNORECASE)):
            reply_to_user = leading_mentions[0]

        is_reply = bool(
            reply_to_id
            or rsshub_reply_prefix
            or re.match(r"^R\s+to\s+@", title_clean, re.IGNORECASE)
            or re.match(r"^Re\s+@", title_clean, re.IGNORECASE)
            or text.startswith("@")
        )
        own = x_username.lower().lstrip("@")
        is_self_reply = bool(
            is_reply
            and own
            and reply_to_user is not None
            and reply_to_user.lower() == own
            # Only our own handle may lead the text: "@gelecekbilimde @someone ..." is a reply to someone else too
            and all(m.lower() == own for m in leading_mentions)
        )
        if is_self_reply and leading:
            # X keeps "@gelecekbilimde " at the start of self-replies; it is noise on other platforms
            text = text[leading.end():].lstrip()

        media_items: list[MediaItem] = []
        seen_urls: set[str] = set()

        def add_media(url: str, alt: str = "") -> None:
            resolved = urllib.parse.urljoin(feed_url, url.strip())
            if not resolved or resolved in seen_urls or _is_ignored_image(resolved, alt):
                return
            seen_urls.add(resolved)
            media_items.append(MediaItem(url=resolved, alt=alt))

        for item in parser.images:
            add_media(item.url, item.alt)

        videos: list[MediaItem] = list(parser.videos)

        for child in entry:
            lname = _local_name(child.tag)
            if lname == "enclosure":
                mtype = child.attrib.get("type", "").lower()
                url = child.attrib.get("url", "")
                if url and mtype.startswith("video/"):
                    resolved_video = urllib.parse.urljoin(feed_url, url.strip())
                    if all(v.url != resolved_video for v in videos):
                        videos.append(MediaItem(url=resolved_video))
                elif url and (mtype.startswith("image/") or not mtype):
                    add_media(url)
            elif lname in ("content", "thumbnail") and "media" in child.tag.lower():
                mtype = child.attrib.get("type", "").lower()
                medium = child.attrib.get("medium", "").lower()
                url = child.attrib.get("url", "")
                if url and (mtype.startswith("image/") or medium == "image" or (not mtype and not medium)):
                    add_media(url)

        posts.append(
            FeedPost(
                post_id=post_id,
                source_url=source_url,
                x_url=x_url,
                text=text,
                published_at=published_at,
                is_retweet=is_retweet,
                is_reply=is_reply,
                media=media_items[:MAX_IMAGES],
                videos=videos,
                reply_to_id=reply_to_id,
                reply_to_user=reply_to_user,
                is_self_reply=is_self_reply,
            )
        )

    posts.sort(key=lambda p: p.published_at or datetime.min.replace(tzinfo=timezone.utc))

    # A self-reply without reply context (other feed providers) continues our latest earlier post
    for idx, post in enumerate(posts):
        if not post.is_self_reply or post.reply_to_id:
            continue
        for prev in reversed(posts[:idx]):
            if prev.is_retweet or (prev.is_reply and not prev.is_self_reply):
                continue
            if post.published_at and prev.published_at and post.published_at - prev.published_at > SELF_THREAD_FALLBACK_WINDOW:
                break
            post.reply_to_id = prev.post_id
            break
    return posts


def fetch_feed_posts(session: requests.Session, config: Config) -> list[FeedPost]:
    """Try each configured RSS URL until one succeeds."""
    if not config.rss_urls:
        raise ValueError("No RSS feed URL configured. Set X_RSS_URLS in your .env file or environment.")

    last_error: Exception | None = None
    for url in config.rss_urls:
        try:
            LOG.debug("Fetching RSS feed: %s", url)
            resp = session.get(url, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            posts = parse_feed(
                resp.content,
                url,
                x_username=config.x_username,
                rewrite_nitter_links=config.rewrite_nitter_links,
            )
            LOG.info("Fetched %d items from %s", len(posts), url)
            return posts
        except Exception as exc:
            LOG.warning("Failed to fetch/parse feed %s: %s", url, exc)
            last_error = exc

    raise RuntimeError(f"All RSS feed URLs failed. Last error: {last_error}") from last_error


def format_post_text(text: str, *, limit: int, suffix: str = "") -> str:
    """Format and smartly truncate text to fit a platform's character limit."""
    text = text.strip()
    suffix = suffix.strip()

    if suffix:
        sep = "\n\n" if text else ""
        combined = f"{text}{sep}{suffix}"
        if len(combined) <= limit:
            return combined
        available = limit - len(sep) - len(suffix) - 1
        if available <= 0:
            return suffix[:limit]
        truncated = _truncate_on_word(text, available)
        return f"{truncated}…{sep}{suffix}"

    if len(text) <= limit:
        return text
    return f"{_truncate_on_word(text, limit - 1)}…"


def _truncate_on_word(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    cut = text[:max_len]
    last_space = max(cut.rfind(" "), cut.rfind("\n"))
    if last_space > int(max_len * 0.6):
        cut = cut[:last_space]
    return cut.rstrip()


def apply_mentions(text: str, people: list[Person], platform: str) -> str:
    """Turn known people into real mentions for one platform.

    - An X handle of someone on the list ("@xhandle") is replaced by their handle on this platform.
    - A listed name ("Barış Bayraktar") gets their handle added after it: "Barış Bayraktar (@astrobaris…)".
    People without an account on this platform are left as plain text.
    """
    for person in people:
        handle = person.handle_for(platform)
        if not handle:
            continue
        if person.x:
            text = re.sub(
                rf"(?<![\w@])@{re.escape(person.x)}(?![\w@.])",
                lambda _m, h=handle: h,
                text,
                flags=re.IGNORECASE,
            )
        if person.name:
            pattern = re.compile(rf"(?<![\w@]){re.escape(person.name)}(?!\w)(?!\s*\(?\s*{re.escape(handle)})", re.IGNORECASE)
            if handle.lower() not in text.lower():
                text = pattern.sub(lambda m, h=handle: f"{m.group(0)} ({h})", text, count=1)
    return text


def extract_bsky_facets(text: str, mention_dids: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Build ATProto richtext facets (mentions, links and hashtags) using UTF-8 byte offsets."""
    facets: list[dict[str, Any]] = []
    occupied: list[tuple[int, int]] = []

    def byte_span(start: int, end: int) -> tuple[int, int]:
        b_start = len(text[:start].encode("utf-8"))
        b_end = b_start + len(text[start:end].encode("utf-8"))
        return b_start, b_end

    def overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in occupied)

    for handle, did in (mention_dids or {}).items():
        for match in re.finditer(rf"(?<![\w@])@{re.escape(handle)}(?![\w.-]*\w)", text, flags=re.IGNORECASE):
            start, end = match.start(), match.end()
            if overlaps(start, end):
                continue
            b_start, b_end = byte_span(start, end)
            occupied.append((start, end))
            facets.append(
                {
                    "index": {"byteStart": b_start, "byteEnd": b_end},
                    "features": [{"$type": "app.bsky.richtext.facet#mention", "did": did}],
                }
            )

    for match in URL_RE.finditer(text):
        raw_url = match.group(0)
        trimmed = raw_url.rstrip(TRAILING_PUNCT)
        if trimmed.count("(") > trimmed.count(")") and raw_url[len(trimmed) :].startswith(")"):
            trimmed += ")"
        start = match.start()
        end = start + len(trimmed)
        if not trimmed or overlaps(start, end):
            continue
        b_start, b_end = byte_span(start, end)
        occupied.append((start, end))
        facets.append(
            {
                "index": {"byteStart": b_start, "byteEnd": b_end},
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": trimmed}],
            }
        )

    for match in HASHTAG_RE.finditer(text):
        start, end = match.start(), match.end()
        tag = match.group(1)
        if overlaps(start, end) or len(tag) > 64:
            continue
        b_start, b_end = byte_span(start, end)
        occupied.append((start, end))
        facets.append(
            {
                "index": {"byteStart": b_start, "byteEnd": b_end},
                "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}],
            }
        )

    facets.sort(key=lambda f: f["index"]["byteStart"])
    return facets


def download_media(session: requests.Session, items: list[MediaItem]) -> list[DownloadedMedia]:
    """Download image attachments up to MAX_IMAGES."""
    downloaded: list[DownloadedMedia] = []
    for item in items[:MAX_IMAGES]:
        try:
            resp = session.get(item.url, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            content_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if not content_type or content_type == "application/octet-stream":
                guessed, _ = mimetypes.guess_type(urllib.parse.urlparse(item.url).path)
                content_type = guessed or ""
            if not content_type.startswith("image/"):
                LOG.debug("Skipping non-image attachment %s (%s)", item.url, content_type)
                continue

            data = resp.content
            width = height = None
            if Image is not None:
                try:
                    with Image.open(io.BytesIO(data)) as img:
                        width, height = img.size
                except Exception:
                    pass

            downloaded.append(
                DownloadedMedia(
                    url=item.url,
                    data=data,
                    content_type=content_type,
                    alt=item.alt,
                    width=width,
                    height=height,
                )
            )
        except Exception as exc:
            LOG.warning("Failed to download media %s: %s", item.url, exc)
    return downloaded


def download_video(session: requests.Session, item: MediaItem, *, max_bytes: int = MAX_VIDEO_BYTES) -> DownloadedMedia:
    """Download one video (streamed, size-capped). Raises if it fails or is too large."""
    with session.get(item.url, timeout=VIDEO_TIMEOUT, stream=True) as resp:
        resp.raise_for_status()
        declared = resp.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > max_bytes:
            raise ValueError(f"video is {int(declared)} bytes (> {max_bytes})")
        content_type = resp.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        buf = io.BytesIO()
        for chunk in resp.iter_content(chunk_size=1 << 20):
            if not chunk:
                continue
            buf.write(chunk)
            if buf.tell() > max_bytes:
                raise ValueError(f"video is larger than {max_bytes} bytes")
    if not content_type.startswith("video/"):
        guessed, _ = mimetypes.guess_type(urllib.parse.urlparse(item.url).path)
        content_type = guessed if guessed and guessed.startswith("video/") else "video/mp4"
    return DownloadedMedia(
        url=item.url,
        data=buf.getvalue(),
        content_type=content_type,
        alt=item.alt,
        width=item.width,
        height=item.height,
    )


def prepare_image_for_bsky(media: DownloadedMedia) -> tuple[bytes, str, int | None, int | None]:
    """Ensure image fits within Bluesky's ~976KB blob limit, resizing/recompressing if needed."""
    if len(media.data) <= BSKY_MAX_IMAGE_BYTES:
        return media.data, media.content_type, media.width, media.height

    if Image is None:
        raise ValueError(
            f"Image {media.url} is {len(media.data)} bytes (> {BSKY_MAX_IMAGE_BYTES}), "
            "and Pillow is not installed to compress it."
        )

    with Image.open(io.BytesIO(media.data)) as img:
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")

        work = img.copy()
        for scale in (1.0, 0.85, 0.7, 0.55, 0.4):
            if scale < 1.0:
                new_size = (max(1, int(img.width * scale)), max(1, int(img.height * scale)))
                work = img.resize(new_size, Image.Resampling.LANCZOS)
            for quality in (88, 78, 68, 55):
                buf = io.BytesIO()
                work.save(buf, format="JPEG", quality=quality, optimize=True)
                raw = buf.getvalue()
                if len(raw) <= BSKY_MAX_IMAGE_BYTES:
                    return raw, "image/jpeg", work.width, work.height

    raise ValueError(f"Could not compress image {media.url} below {BSKY_MAX_IMAGE_BYTES} bytes")


class MastodonClient:
    def __init__(
        self,
        session: requests.Session,
        instance: str,
        access_token: str,
        *,
        visibility: str = "public",
        language: str = "",
    ) -> None:
        self.session = session
        self.instance = instance.rstrip("/")
        self.headers = {"Authorization": f"Bearer {access_token}"}
        self.visibility = visibility
        self.language = language

    def _upload_media(self, media: DownloadedMedia) -> str:
        is_video = media.content_type.startswith("video/")
        ext = ".mp4" if media.content_type == "video/mp4" else (mimetypes.guess_extension(media.content_type) or ".jpg")
        files = {"file": (f"upload{ext}", media.data, media.content_type)}
        data = {"description": media.alt} if media.alt else {}
        resp = self.session.post(
            f"{self.instance}/api/v2/media",
            headers=self.headers,
            files=files,
            data=data,
            timeout=VIDEO_TIMEOUT if is_video else HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        media_id = str(payload["id"])

        if resp.status_code == 202:
            # Videos are transcoded asynchronously; 206 means "still processing"
            attempts, delay = (90, 2.0) if is_video else (15, 1.0)
            for _ in range(attempts):
                time.sleep(delay)
                check = self.session.get(
                    f"{self.instance}/api/v1/media/{media_id}",
                    headers=self.headers,
                    timeout=HTTP_TIMEOUT,
                )
                if check.status_code == 200:
                    break
                if check.status_code != 206:
                    check.raise_for_status()
            else:
                raise TimeoutError(f"Mastodon is still processing media {media_id}")
        return media_id

    def post(
        self,
        text: str,
        media_list: list[DownloadedMedia],
        *,
        idempotency_key: str,
        in_reply_to_id: str | None = None,
        video: DownloadedMedia | None = None,
    ) -> str:
        # Mastodon allows either one video or up to four images per post
        if video is not None:
            media_ids = [self._upload_media(video)]
        else:
            media_ids = [self._upload_media(m) for m in media_list[:MAX_IMAGES]]
        payload: dict[str, Any] = {
            "status": text,
            "visibility": self.visibility,
        }
        if media_ids:
            payload["media_ids"] = media_ids
        if in_reply_to_id:
            payload["in_reply_to_id"] = in_reply_to_id
        if self.language:
            payload["language"] = self.language

        headers = {**self.headers, "Idempotency-Key": f"x-crosspost-{idempotency_key}"}
        resp = self.session.post(
            f"{self.instance}/api/v1/statuses",
            headers=headers,
            json=payload,
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return str(resp.json()["id"])


class BlueskyClient:
    def __init__(
        self,
        session: requests.Session,
        pds_url: str,
        handle: str,
        app_password: str,
        *,
        language: str = "",
    ) -> None:
        self.session = session
        self.pds_url = pds_url.rstrip("/")
        self.handle = handle
        self.app_password = app_password
        self.language = language
        self._did: str | None = None
        self._access_jwt: str | None = None
        self._service_endpoint: str | None = None  # the account's real PDS (bsky.social is an entryway)
        self._did_cache: dict[str, str | None] = {}

    def _ensure_session(self) -> None:
        if self._did and self._access_jwt:
            return
        resp = self.session.post(
            f"{self.pds_url}/xrpc/com.atproto.server.createSession",
            json={"identifier": self.handle, "password": self.app_password},
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        self._did = data["did"]
        self._access_jwt = data["accessJwt"]
        did_doc = data.get("didDoc") if isinstance(data, dict) else None
        if isinstance(did_doc, dict):
            for service in did_doc.get("service") or []:
                if isinstance(service, dict) and str(service.get("id", "")).endswith("#atproto_pds"):
                    self._service_endpoint = str(service.get("serviceEndpoint") or "").rstrip("/") or None

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access_jwt}"}

    def resolve_handle(self, handle: str) -> str | None:
        """Return the DID for a Bluesky handle (cached); None if it can't be resolved."""
        handle = handle.lstrip("@").lower()
        if handle in self._did_cache:
            return self._did_cache[handle]
        did: str | None = None
        try:
            resp = self.session.get(
                f"{self.pds_url}/xrpc/com.atproto.identity.resolveHandle",
                params={"handle": handle},
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            did = str(resp.json().get("did") or "") or None
        except Exception as exc:
            LOG.warning("Could not resolve Bluesky handle %s: %s", handle, exc)
        self._did_cache[handle] = did
        return did

    def get_post_ref(self, uri: str) -> tuple[dict[str, str], dict[str, str]]:
        """Return ({uri,cid} of the post, {uri,cid} of its thread root) for reply references."""
        self._ensure_session()
        match = re.match(r"^at://([^/]+)/([^/]+)/([^/]+)$", uri)
        if not match:
            raise ValueError(f"Not an AT URI: {uri}")
        repo, collection, rkey = match.groups()
        resp = self.session.get(
            f"{self.pds_url}/xrpc/com.atproto.repo.getRecord",
            params={"repo": repo, "collection": collection, "rkey": rkey},
            headers=self._auth(),
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        ref = {"uri": str(data["uri"]), "cid": str(data["cid"])}
        root = ((data.get("value") or {}).get("reply") or {}).get("root")
        if isinstance(root, dict) and root.get("uri") and root.get("cid"):
            return ref, {"uri": str(root["uri"]), "cid": str(root["cid"])}
        return ref, ref

    def _upload_video(self, video: DownloadedMedia) -> dict[str, Any]:
        """Upload through Bluesky's video service (transcodes for playback); returns an embed."""
        self._ensure_session()
        pds_host = urllib.parse.urlparse(self._service_endpoint or self.pds_url).netloc
        auth = self.session.get(
            f"{self.pds_url}/xrpc/com.atproto.server.getServiceAuth",
            params={
                "aud": f"did:web:{pds_host}",
                "lxm": "com.atproto.repo.uploadBlob",
                "exp": int(time.time()) + 30 * 60,
            },
            headers=self._auth(),
            timeout=HTTP_TIMEOUT,
        )
        auth.raise_for_status()
        service_token = auth.json()["token"]

        resp = self.session.post(
            f"{BSKY_VIDEO_SERVICE}/xrpc/app.bsky.video.uploadVideo",
            params={"did": self._did, "name": f"x-crosspost-{int(time.time())}.mp4"},
            headers={"Authorization": f"Bearer {service_token}", "Content-Type": video.content_type or "video/mp4"},
            data=video.data,
            timeout=VIDEO_TIMEOUT,
        )
        job: dict[str, Any] = {}
        try:
            body = resp.json()
            job = body.get("jobStatus", body) if isinstance(body, dict) else {}
        except Exception:
            body = None
        # 409 = this exact file was uploaded before; its job id still points at the processed video
        if resp.status_code >= 400 and not (resp.status_code == 409 and job.get("jobId")):
            resp.raise_for_status()

        blob = job.get("blob")
        job_id = job.get("jobId")
        deadline = time.time() + VIDEO_TIMEOUT
        while not blob:
            if not job_id:
                raise RuntimeError(f"Bluesky video upload returned no job: {body}")
            if time.time() > deadline:
                raise TimeoutError(f"Bluesky video job {job_id} did not finish in time")
            time.sleep(3.0)
            status = self.session.get(
                f"{BSKY_VIDEO_SERVICE}/xrpc/app.bsky.video.getJobStatus",
                params={"jobId": job_id},
                timeout=HTTP_TIMEOUT,
            )
            status.raise_for_status()
            job = status.json().get("jobStatus", {})
            if job.get("state") == "JOB_STATE_FAILED":
                raise RuntimeError(f"Bluesky video processing failed: {job.get('error') or job.get('message')}")
            blob = job.get("blob")

        embed: dict[str, Any] = {"$type": "app.bsky.embed.video", "video": blob}
        if video.alt:
            embed["alt"] = video.alt
        if video.width and video.height:
            embed["aspectRatio"] = {"width": video.width, "height": video.height}
        return embed

    def _upload_blob(self, media: DownloadedMedia) -> dict[str, Any]:
        self._ensure_session()
        raw, content_type, width, height = prepare_image_for_bsky(media)
        resp = self.session.post(
            f"{self.pds_url}/xrpc/com.atproto.repo.uploadBlob",
            headers={
                "Authorization": f"Bearer {self._access_jwt}",
                "Content-Type": content_type,
            },
            data=raw,
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        image_entry: dict[str, Any] = {
            "alt": media.alt or "",
            "image": resp.json()["blob"],
        }
        if width and height:
            image_entry["aspectRatio"] = {"width": width, "height": height}
        return image_entry

    def post(
        self,
        text: str,
        media_list: list[DownloadedMedia],
        *,
        reply_to_uri: str | None = None,
        video: DownloadedMedia | None = None,
        mention_handles: list[str] | None = None,
    ) -> str:
        self._ensure_session()
        record: dict[str, Any] = {
            "$type": "app.bsky.feed.post",
            "text": text,
            "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        mention_dids: dict[str, str] = {}
        for handle in mention_handles or []:
            handle = handle.lstrip("@")
            if f"@{handle}".lower() in text.lower():
                did = self.resolve_handle(handle)
                if did:
                    mention_dids[handle] = did
        facets = extract_bsky_facets(text, mention_dids)
        if facets:
            record["facets"] = facets
        if self.language:
            record["langs"] = [self.language]
        if reply_to_uri:
            parent, root = self.get_post_ref(reply_to_uri)
            record["reply"] = {"root": root, "parent": parent}
        if video is not None:
            record["embed"] = self._upload_video(video)
        elif media_list:
            images = [self._upload_blob(m) for m in media_list[:MAX_IMAGES]]
            record["embed"] = {
                "$type": "app.bsky.embed.images",
                "images": images,
            }

        resp = self.session.post(
            f"{self.pds_url}/xrpc/com.atproto.repo.createRecord",
            headers={"Authorization": f"Bearer {self._access_jwt}"},
            json={
                "repo": self._did,
                "collection": "app.bsky.feed.post",
                "record": record,
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        return str(resp.json()["uri"])


def should_include_post(post: FeedPost, config: Config, *, now: datetime | None = None) -> tuple[bool, str]:
    if post.is_retweet and not config.include_retweets:
        return False, "retweet"
    if post.is_reply and not config.include_replies and not (post.is_self_reply and config.include_self_threads):
        return False, "reply"
    if not post.text and not post.media and not post.videos:
        return False, "empty"
    if config.max_post_age_hours > 0 and post.published_at is not None:
        ref_now = now or datetime.now(timezone.utc)
        if ref_now - post.published_at > timedelta(hours=config.max_post_age_hours):
            return False, f"older than {config.max_post_age_hours}h"
    return True, ""


def run_sync(
    config: Config,
    *,
    dry_run: bool = False,
    init_state: bool = False,
    limit: int | None = None,
    session: requests.Session | None = None,
    mastodon: MastodonClient | None = None,
    bluesky: BlueskyClient | None = None,
) -> int:
    """Execute one sync cycle. Returns 0 on success, 1 on partial/full errors."""
    http = session or requests.Session()
    http.headers.setdefault("User-Agent", DEFAULT_USER_AGENT)

    posts = fetch_feed_posts(http, config)
    store = StateStore(config.state_file)
    errors = 0

    if init_state:
        seeded = sum(1 for post in posts if store.mark_seeded(post))
        LOG.info(
            "Initialized state file (%s) with %d new posts (out of %d in feed). Nothing was posted.",
            config.state_file,
            seeded,
            len(posts),
        )
        return 0

    if not config.mastodon_enabled and not config.bsky_enabled and not dry_run:
        LOG.error("Neither Mastodon nor Bluesky credentials are configured.")
        return 1

    if mastodon is None and config.mastodon_enabled:
        mastodon = MastodonClient(
            http,
            config.mastodon_instance,
            config.mastodon_access_token,
            visibility=config.mastodon_visibility,
            language=config.post_language,
        )
    if bluesky is None and config.bsky_enabled:
        bluesky = BlueskyClient(
            http,
            config.bsky_pds_url,
            config.bsky_handle,
            config.bsky_app_password,
            language=config.post_language,
        )

    max_posts = limit if limit is not None else config.max_posts_per_run
    processed = 0
    # Posts from this feed that are not (fully) cross-posted yet; replies to them must wait
    pending: set[str] = set()
    dry_posted: set[str] = set()
    bsky_mention_handles = [p.bluesky for p in config.people if p.bluesky]

    def parent_target(post: FeedPost, platform_key: str) -> tuple[str, str | None]:
        """Where a post goes on one platform: ("standalone"|"reply"|"defer", parent id on that platform)."""
        if not post.is_self_reply or not post.reply_to_id:
            return "standalone", None
        if dry_run and post.reply_to_id in dry_posted:
            return "reply", f"(dry-run parent {post.reply_to_id})"
        parent_state = store.get(post.reply_to_id)
        if parent_state is not None and parent_state.get(platform_key):
            return "reply", str(parent_state[platform_key])
        if post.reply_to_id in pending:
            return "defer", None
        if parent_state is not None and not parent_state.get("seeded"):
            # The parent went out on the other platform but not (yet) on this one: wait for its retry
            return "defer", None
        # Parent predates the cross-poster, was filtered out or is gone: post as a normal post
        return "standalone", None

    for post in posts:
        existing = store.get(post.post_id)
        if existing is not None and existing.get("seeded"):
            continue

        need_mastodon = (mastodon is not None or dry_run) and (existing is None or not existing.get("mastodon_id"))
        need_bsky = (bluesky is not None or dry_run) and (existing is None or not existing.get("bsky_uri"))

        if dry_run and (config.mastodon_enabled or config.bsky_enabled):
            need_mastodon = config.mastodon_enabled and (existing is None or not existing.get("mastodon_id"))
            need_bsky = config.bsky_enabled and (existing is None or not existing.get("bsky_uri"))

        if not need_mastodon and not need_bsky:
            continue

        ok, reason = should_include_post(post, config)
        if not ok:
            LOG.debug("Skipping %s (%s)", post.post_id, reason)
            continue

        if max_posts > 0 and processed >= max_posts:
            LOG.info("Reached max_posts_per_run (%d); remaining posts will run next cycle.", max_posts)
            break

        masto_mode, masto_parent = parent_target(post, "mastodon_id") if need_mastodon else ("skip", None)
        bsky_mode, bsky_parent = parent_target(post, "bsky_uri") if need_bsky else ("skip", None)
        deferred = False
        if masto_mode == "defer":
            need_mastodon, deferred = False, True
        if bsky_mode == "defer":
            need_bsky, deferred = False, True
        if not need_mastodon and not need_bsky:
            LOG.info("Deferring %s until its parent post %s is cross-posted.", post.post_id, post.reply_to_id)
            pending.add(post.post_id)
            continue

        video_item = post.videos[0] if (post.videos and config.include_videos) else None
        suffix = post.x_url if config.append_x_link else ""
        masto_body = apply_mentions(post.text, config.people, "mastodon")
        bsky_body = apply_mentions(post.text, config.people, "bluesky")
        masto_text = format_post_text(masto_body, limit=config.mastodon_char_limit, suffix=suffix)
        bsky_text = format_post_text(bsky_body, limit=config.bsky_char_limit, suffix=suffix)
        # Used when a video can't be carried over: the X link lets people watch it there
        masto_text_link = format_post_text(masto_body, limit=config.mastodon_char_limit, suffix=post.x_url)
        bsky_text_link = format_post_text(bsky_body, limit=config.bsky_char_limit, suffix=post.x_url)

        if dry_run:
            LOG.info(
                "[DRY-RUN] post_id=%s images=%d video=%s reply_to=%s\n  Mastodon (%s): %s\n  Bluesky  (%s): %s",
                post.post_id,
                0 if video_item else len(post.media),
                video_item.url if video_item else "no",
                post.reply_to_id if post.is_self_reply else "-",
                f"reply to {masto_parent}" if masto_mode == "reply" else ("yes" if need_mastodon else "skip"),
                masto_text.replace("\n", " \\n "),
                f"reply to {bsky_parent}" if bsky_mode == "reply" else ("yes" if need_bsky else "skip"),
                bsky_text.replace("\n", " \\n "),
            )
            dry_posted.add(post.post_id)
            processed += 1
            continue

        video: DownloadedMedia | None = None
        if video_item is not None:
            try:
                video = download_video(http, video_item)
                LOG.info("Downloaded video for %s (%d bytes)", post.post_id, len(video.data))
            except Exception as exc:
                LOG.warning("Could not download video for %s (%s); posting with the X link instead.", post.post_id, exc)
        downloaded_media = download_media(http, post.media) if (post.media and video_item is None) else []
        video_missing = video_item is not None and video is None

        masto_id: str | None = None
        bsky_uri: str | None = None
        failed = False

        if need_mastodon and mastodon is not None:
            try:
                try:
                    masto_id = mastodon.post(
                        masto_text_link if video_missing else masto_text,
                        downloaded_media,
                        idempotency_key=post.post_id,
                        in_reply_to_id=masto_parent,
                        video=video,
                    )
                except Exception as exc:
                    if video is None:
                        raise
                    LOG.warning("Mastodon video upload failed for %s (%s); posting with the X link instead.", post.post_id, exc)
                    masto_id = mastodon.post(
                        masto_text_link, [], idempotency_key=f"{post.post_id}-link", in_reply_to_id=masto_parent
                    )
                LOG.info("Posted %s to Mastodon (id=%s%s)", post.post_id, masto_id, ", reply" if masto_parent else "")
            except Exception as exc:
                LOG.error("Mastodon post failed for %s: %s", post.post_id, exc)
                errors += 1
                failed = True

        if need_bsky and bluesky is not None:
            try:
                try:
                    bsky_uri = bluesky.post(
                        bsky_text_link if video_missing else bsky_text,
                        downloaded_media,
                        reply_to_uri=bsky_parent,
                        video=video,
                        mention_handles=bsky_mention_handles,
                    )
                except Exception as exc:
                    if video is None:
                        raise
                    LOG.warning("Bluesky video upload failed for %s (%s); posting with the X link instead.", post.post_id, exc)
                    bsky_uri = bluesky.post(
                        bsky_text_link, [], reply_to_uri=bsky_parent, mention_handles=bsky_mention_handles
                    )
                LOG.info("Posted %s to Bluesky (uri=%s%s)", post.post_id, bsky_uri, ", reply" if bsky_parent else "")
            except Exception as exc:
                LOG.error("Bluesky post failed for %s: %s", post.post_id, exc)
                errors += 1
                failed = True

        if masto_id is not None or bsky_uri is not None:
            store.upsert_result(post, mastodon_id=masto_id, bsky_uri=bsky_uri)
        if failed or deferred:
            pending.add(post.post_id)

        processed += 1

    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cross-post X (Twitter) posts from RSS/Atom feeds to Mastodon and Bluesky."
    )
    script_dir = Path(__file__).resolve().parent
    parser.add_argument(
        "--env",
        type=Path,
        default=script_dir / ".env",
        help="Path to .env config file (default: .env next to script)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and log posts that would be cross-posted without posting or updating state.",
    )
    parser.add_argument(
        "--init-state",
        action="store_true",
        help="Mark all posts currently in the feed as already seen without posting them.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Override MAX_POSTS_PER_RUN for this invocation.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    load_dotenv(args.env)
    config = load_config(script_dir)

    config.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with config.lock_file.open("w", encoding="utf-8") as lock_fh:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info("Another instance is already running; exiting.")
            return 0
        try:
            return run_sync(
                config,
                dry_run=args.dry_run,
                init_state=args.init_state,
                limit=args.limit,
            )
        except Exception as exc:
            LOG.error("Sync failed: %s", exc)
            return 1


if __name__ == "__main__":
    sys.exit(main())
