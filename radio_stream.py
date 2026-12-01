"""Resolve supported public music links; stream audio without writing a track file."""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlsplit

import music_agent as music
import radio_lib as lib
import radio_track_metadata as metadata

ARCHIVE_FORMATS = {".mp3": "mp3", ".ogg": "ogg", ".opus": "ogg", ".flac": "flac",
                   ".m4a": "mov", ".wav": "wav", ".aac": "aac"}


def source(raw: str, *, resolve_archive=True) -> tuple[str, str | None]:
    """Return a canonical URL and the Archive audio demuxer, if applicable."""
    raw = raw.strip()
    if raw in lib.direct_streams():
        return raw, None
    if len(raw) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise music.MusicError("пришли одну полную ссылку на трек")
    parts = urlsplit(raw)
    if parts.scheme not in {"https", "http"}:
        raise music.MusicError("нужна ссылка YouTube или Archive.org")
    if parts.netloc.lower() not in {"archive.org", "www.archive.org"}:
        target = music.youtube_target(raw)
        if not target.startswith("https://www.youtube.com/watch?v="):
            raise music.MusicError("для потока нужна ссылка на одно видео YouTube")
        return target, None
    bits = parts.path.strip("/").split("/", 2)
    if len(bits) < 2 or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,149}", bits[1]):
        raise music.MusicError("не удалось распознать запись Archive.org")
    mode, identifier, *rest = bits
    if mode == "details" and resolve_archive:
        files = music.item_files(identifier)
        name = next((f["name"] for f in files if f["name"].lower().endswith(tuple(ARCHIVE_FORMATS))), "")
    elif mode == "download" and rest:
        name = unquote(rest[0])
    else:
        name = ""
    ext = "." + name.rsplit(".", 1)[-1].lower()
    if (ext not in ARCHIVE_FORMATS or any(part in ("", ".", "..") for part in name.split("/"))
            or any(ord(ch) < 32 or ch == "\\" for ch in name)):
        raise music.MusicError("не нашёл поддерживаемый аудиофайл Archive.org")
    return f"https://archive.org/download/{identifier}/{quote(name, safe='/')}", ARCHIVE_FORMATS[ext]


def request(raw: str, *, loop: bool = False, title: str | None = None) -> str:
    """Play one remote URL; call in a worker when invoked from an async UI.

    `title` can reuse the provider metadata from an existing search result.
    """
    url, _ = source(raw)
    state = lib.load()
    titles = metadata.collect_titles([url], state, lib.BASE, hints={url: title} if title else None)
    if titles:
        state = lib.update(lambda state: metadata.merge_titles(state, titles))
    lib.queue_stream(url, loop=loop)
    return lib.display(url, state)


def youtube_command(url: str) -> list[str]:
    if not music.yt_available():
        raise music.MusicError("yt-dlp не установлен")
    return [str(music.YTDLP), "--ignore-config", "--no-playlist", "--no-progress",
            "--socket-timeout", "12", "--retries", "2", "--fragment-retries", "2",
            "--js-runtimes", "node", "--downloader", "native", "-f", "bestaudio[protocol=https]/bestaudio[protocol=http]",
            "-o", "-", "--", url]
