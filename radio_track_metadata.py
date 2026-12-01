"""YouTube titles for radio links. Only collect_titles performs provider I/O."""
from __future__ import annotations

from collections.abc import Iterable
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import parse_qs, urlsplit

WATCH = "https://www.youtube.com/watch?v="
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
HOSTS = {"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
TITLE_LIMIT = 160
LOOKUP_LIMIT = 20
LOOKUP_TIMEOUT = 8
TITLE_TEMPLATE = "%(.{id,title})j"


def youtube_id(value: str) -> str | None:
    """Recognize single-video URLs, never a playlist, redirect or arbitrary input."""
    if (not isinstance(value, str) or not value.startswith(("http://", "https://"))
            or len(value) > 2048 or any(c.isspace() or not c.isprintable() or c == "\\" for c in value)):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = parts.netloc.lower()
    if host not in HOSTS:
        return None
    bits = parts.path.removeprefix("/").removesuffix("/").split("/")
    if host == "youtu.be" and len(bits) == 1:
        video = bits[0]
    elif host != "youtu.be" and bits == ["watch"]:
        ids = parse_qs(parts.query, keep_blank_values=True).get("v", [])
        video = ids[0] if len(ids) == 1 else ""
    elif host != "youtu.be" and len(bits) == 2 and bits[0] in {"shorts", "live", "embed", "v"}:
        video = bits[1]
    else:
        return None
    return video if VIDEO_ID.fullmatch(video) else None


def clean_title(value: object, limit: int = TITLE_LIMIT) -> str:
    """Store a bounded plain-text label (HTML escaping belongs at render time)."""
    if not isinstance(value, str):
        return ""
    return " ".join("".join(" " if c.isspace() else c for c in value
                            if c.isspace() or c.isprintable()).split())[:limit].rstrip()


def youtube_title(value: object, video: str = "") -> str:
    title = clean_title(value)
    if title.casefold() in {"[private video]", "[deleted video]", "[unavailable video]", "n/a"}:
        return ""
    if video and title in {video, WATCH + video, f"YouTube · {video}"}:
        return ""
    return title


def stored_title(state: dict, track: str, video: str | None = None) -> str:
    titles = state.get("track_titles")
    if not isinstance(titles, dict):
        return ""
    if video:
        return (youtube_title(titles.get(track), video)
                or youtube_title(titles.get(WATCH + video), video))
    return clean_title(titles.get(track))


def title_rows(output: str, *, wanted: set[str] | None = None) -> dict[str, str]:
    """Read yt-dlp's JSON-lines title output; ignore corrupted/non-video rows."""
    found = {}
    for line in output.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        video = row.get("id")
        if (isinstance(video, str) and VIDEO_ID.fullmatch(video)
                and (wanted is None or video in wanted) and (title := youtube_title(row.get("title"), video))):
            found.setdefault(video, title)
    return found


def collect_titles(tracks: Iterable[str], state: dict, base: Path, *,
                   hints: dict[str, str] | None = None) -> dict[str, str]:
    """Best-effort, deduplicated YouTube lookup before a station write/lock.

    Pass trusted search-result titles as optional URL-keyed hints to avoid a
    second request. Call from CLI ingress or off the async UI thread, never on
    the PCM path. Missing titles are omitted, not permanently cached.
    """
    by_id = {}
    known = {}
    hints = hints or {}
    for track in dict.fromkeys(tracks):
        video = youtube_id(track)
        if not video or stored_title(state, track, video):
            continue
        by_id.setdefault(video, []).append(track)
        title = youtube_title(hints.get(track), video) or youtube_title(hints.get(WATCH + video), video)
        if title:
            known.setdefault(video, title)
    wanted = [video for video in by_id if video not in known][:LOOKUP_LIMIT]
    if wanted:
        bundled = base / ".venv" / "bin" / "yt-dlp"
        binary = str(bundled) if bundled.is_file() and os.access(bundled, os.X_OK) else shutil.which("yt-dlp")
        if binary:
            args = [binary, "--ignore-config", "--no-plugin-dirs", "--no-cache-dir", "--no-js-runtimes",
                    "--no-remote-components", "--no-check-formats", "--simulate", "--no-playlist",
                    "--ignore-no-formats-error", "--use-extractors", "youtube", "--socket-timeout", "4",
                    "--retries", "0", "--extractor-retries", "0", "--no-abort-on-error",
                    "--extractor-args", "youtube:skip=hls,dash;player_skip=js", "--print", TITLE_TEMPLATE,
                    "--", *(WATCH + video for video in wanted)]
            try:
                proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, timeout=LOOKUP_TIMEOUT)
                output = proc.stdout or b""
            except subprocess.TimeoutExpired as exc:
                output = exc.stdout or b""
            except OSError:
                output = b""
            known.update(title_rows(output.decode("utf-8", errors="replace"), wanted=set(wanted)))
    return {track: known[video] for video, tracks in by_id.items() if video in known for track in tracks}


def merge_titles(state: dict, titles: dict[str, str]) -> None:
    """Merge sanitized labels into the in-flight station mutation (no I/O)."""
    if titles:
        saved = state.get("track_titles")
        if not isinstance(saved, dict):
            saved = state["track_titles"] = {}
        for track, value in titles.items():
            video = youtube_id(track)
            if (title := youtube_title(value, video) if video else clean_title(value)):
                if not stored_title(state, track, video):
                    saved[track] = title
