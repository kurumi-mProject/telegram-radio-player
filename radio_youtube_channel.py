"""Resolve YouTube channels and list their public uploads without downloading media."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import unicodedata
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

from radio_track_metadata import youtube_title


ORIGIN = "https://www.youtube.com"
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
TABS = {"featured", "videos", "shorts", "streams", "live", "playlists", "community",
        "posts", "channels", "about", "releases", "podcasts", "store", "membership"}
RESERVED = TABS | set(("channel c user playlist watch w v embed e watch_popup clip movies "
                       "results search shared hashtag trending explore feed feeds browse oembed "
                       "get_video_info iframe_api s source storefront oops index account t upload "
                       "signin logout redirect attribution_link").split())
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
MAX_ENTRIES = 1000
TIMEOUT = 45.0  # One wall-clock budget for search, resolution and catalog together.
SEARCH_ENTRIES = 20


class ChannelError(ValueError):
    pass


@dataclass(frozen=True)
class Catalog:
    channel_id: str
    urls: list[str]
    truncated: bool
    titles: dict[str, str] = field(default_factory=dict)
    title: str = ""


def _matches(pattern: re.Pattern, value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _watch(video_id: str) -> str:
    return f"{ORIGIN}/watch?v={video_id}"


def _slug(value: str, limit: int) -> bool:
    return 0 < len(value) <= limit and all(
        unicodedata.category(ch)[0] in "LMN" or ch in "_.-·" for ch in value
    ) and value[0] not in "_.-·" and value[-1] not in "_.-·"


def _youtube_url(value: str) -> tuple[str, str]:
    """Parse only known URL shapes and discard user query/fragment data."""
    invalid = ChannelError("нужна ссылка на канал или видео YouTube")
    if any(ch.isspace() or not ch.isprintable() or ch == "\\" for ch in value):
        raise invalid
    try:
        parts = urlsplit(value)
        # Compare the entire authority, rejecting userinfo, ports and lookalikes.
        if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in HOSTS:
            raise invalid
        path = parts.path.removeprefix("/").removesuffix("/")
        segments = [unquote(seg, errors="strict") for seg in path.split("/")]
    except (ValueError, UnicodeError):
        raise invalid from None

    video_id = None
    if parts.netloc.lower() == "youtu.be":
        if len(segments) == 1:
            video_id = segments[0]
    elif segments == ["watch"]:
        ids = parse_qs(parts.query, keep_blank_values=True).get("v", [])
        if len(ids) == 1:
            video_id = ids[0]
    elif len(segments) == 2 and segments[0] in {"shorts", "embed", "live", "v"}:
        video_id = segments[1]
    else:
        root_length = 2 if segments[0] in {"channel", "c", "user"} else 1
        if len(segments) == root_length + 1 and segments[-1] in TABS:
            segments.pop()
        if len(segments) == 2 and segments[0] == "channel" and _matches(CHANNEL_ID, segments[1]):
            return "id", segments[1]
        if len(segments) == 2 and segments[0] in {"c", "user"} and _slug(segments[1], 100):
            return "channel", f"{ORIGIN}/{segments[0]}/{quote(segments[1])}"
        if len(segments) == 1:
            slug = segments[0]
            if slug.startswith("@") and _slug(slug[1:], 30):
                return "channel", f"{ORIGIN}/{quote(slug, safe='@')}"
            if slug.casefold() not in RESERVED and _slug(slug, 100):
                return "channel", f"{ORIGIN}/{quote(slug)}"

    if _matches(VIDEO_ID, video_id):
        return "video", video_id
    raise invalid


def _target(raw: str) -> tuple[str, str]:
    value = raw.strip()
    if not value or len(value) > 2048 or any(not ch.isprintable() for ch in value):
        raise ChannelError("укажите название, @handle или ссылку YouTube")
    if value.startswith("@"):
        if not _slug(value[1:], 30):
            raise ChannelError("некорректный @handle YouTube")
        return "channel", f"{ORIGIN}/{quote(value, safe='@')}"
    if _matches(CHANNEL_ID, value):
        return "id", value
    if value.split("/", 1)[0].lower() in HOSTS:
        return _youtube_url("https://" + value)
    if (re.match(r"^[a-z][a-z0-9+.-]*:(?:\S|$)", value, re.I) or "://" in value
            or value.startswith("//") or re.match(r"^[^\s/]+\.[^\s/]+/", value)):
        return _youtube_url(value)
    # Match yt-dlp's channel-only search URL filter. Names are only query data.
    return "search", f"{ORIGIN}/results?" + urlencode({"search_query": value, "sp": "EgIQAg%3D%3D"})


def _metadata(binary: str, url: str, extractor: str, deadline: float, *, items: int = 0) -> dict:
    args = [
        binary, "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
        "--no-js-runtimes", "--no-remote-components", "--no-check-formats",
        "--simulate", "--dump-single-json", "--abort-on-error",
        "--socket-timeout", "8", "--extractor-retries", "1", "--retries", "0",
        "--use-extractors", extractor,
    ]
    if items:
        args.extend(["--flat-playlist", "--playlist-items", f"1:{items}",
                     "--compat-options", "no-youtube-unavailable-videos",
                     "--extractor-args", "youtube:raise_incomplete_data=true"])
    else:
        args.extend(["--no-playlist", "--ignore-no-formats-error",
                     "--extractor-args", "youtube:skip=hls,dash;player_skip=js"])
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ChannelError("таймаут получения каталога YouTube")
    try:
        proc = subprocess.run([*args, "--", url], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=remaining, check=True)
    except subprocess.TimeoutExpired:
        raise ChannelError("таймаут получения каталога YouTube") from None
    except (OSError, subprocess.CalledProcessError):
        raise ChannelError("не удалось получить метаданные YouTube") from None
    try:
        data = json.loads(proc.stdout)
    except (ValueError, RecursionError):
        raise ChannelError("некорректные метаданные YouTube") from None
    if not isinstance(data, dict):
        raise ChannelError("некорректные метаданные YouTube")
    return data


def _entries(data: dict) -> list:
    entries = data.get("entries")
    if data.get("_type") != "playlist" or not isinstance(entries, list):
        raise ChannelError("YouTube не вернул список")
    return entries


def _channel_id(data: dict) -> str | None:
    channel_id = data.get("channel_id")
    if _matches(CHANNEL_ID, channel_id):
        return channel_id
    url = data.get("channel_url")
    if isinstance(url, str):
        try:
            kind, value = _youtube_url(url)
        except ChannelError:
            return None
        if kind == "id":
            return value
    return None


def _video_entry(entry: object) -> str | None:
    if not isinstance(entry, dict) or entry.get("ie_key") != "Youtube":
        return None
    if entry.get("availability") not in (None, "public") or entry.get("live_status") == "is_upcoming":
        return None
    title = entry.get("title")
    if isinstance(title, str) and title.strip().casefold() in {
        "[private video]", "[deleted video]", "[unavailable video]",
    }:
        return None
    video_id, url = entry.get("id"), entry.get("url")
    if not _matches(VIDEO_ID, video_id) or not isinstance(url, str):
        return None
    try:
        if _youtube_url(url) == ("video", video_id):
            return video_id
    except ChannelError:
        pass
    return None


def resolve_catalog(target: str, base: Path) -> Catalog:
    kind, value = _target(target)
    bundled = base / ".venv" / "bin" / "yt-dlp"
    binary = str(bundled) if bundled.is_file() and os.access(bundled, os.X_OK) else shutil.which("yt-dlp")
    if binary is None:
        raise ChannelError("yt-dlp не установлен")
    deadline = time.monotonic() + TIMEOUT

    if kind == "id":
        channel_id = value
    elif kind == "channel":
        data = _metadata(binary, value + "/about", "youtube:tab", deadline, items=1)
        _entries(data)
        channel_id = _channel_id(data)
    elif kind == "video":
        data = _metadata(binary, _watch(value), "youtube", deadline)
        if data.get("id") != value or data.get("_type") not in (None, "video"):
            raise ChannelError("YouTube не вернул метаданные этого видео")
        channel_id = _channel_id(data)
    else:
        data = _metadata(binary, value, "youtube:search_url", deadline, items=SEARCH_ENTRIES)
        channel_id = next((cid for entry in _entries(data)[:SEARCH_ENTRIES]
                           if isinstance(entry, dict) and entry.get("ie_key") == "YoutubeTab"
                           and (cid := _channel_id(entry)) and entry.get("id") == cid), None)
    if not channel_id:
        raise ChannelError("канал YouTube не найден")

    # The uploads playlist is one ordered catalog, unlike separately concatenated tabs.
    playlist_id = "UU" + channel_id[2:]
    data = _metadata(binary, f"{ORIGIN}/playlist?list={playlist_id}", "youtube:tab",
                     deadline, items=MAX_ENTRIES + 1)
    if (data.get("id") != playlist_id or _channel_id(data) not in (None, channel_id)
            or data.get("availability") not in (None, "public")):
        raise ChannelError("YouTube не вернул каталог этого канала")
    entries = _entries(data)
    seen = set()
    urls = []
    titles = {}
    for entry in entries[:MAX_ENTRIES]:
        video_id = _video_entry(entry)
        if video_id and video_id not in seen:
            seen.add(video_id)
            url = _watch(video_id)
            urls.append(url)
            if title := youtube_title(entry.get("title"), video_id):
                titles[url] = title
    if not urls:
        raise ChannelError("в каталоге канала нет доступных публичных видео")
    name = next((data[key] for key in ('channel', 'uploader', 'title')
                 if isinstance(data.get(key), str) and data[key].strip()), '')
    name = ' '.join(''.join(ch for ch in name if ch.isprintable()).split())[:100]
    return Catalog(channel_id, urls, len(entries) > MAX_ENTRIES, titles, name)
