"""Playback-only media plumbing. Remote queue entries are plain HTTP(S) URLs.

Only feed URLs from trusted operators/sources: scheme validation is not an
SSRF boundary (extractors, redirects and manifests can make further requests).
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


class MediaError(ValueError):
    pass


def is_remote_url(value: object) -> bool:
    if not isinstance(value, str) or not value or len(value) > 4096:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in value):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in {"http", "https"} and bool(url.hostname)
                and url.username is None and url.password is None
                and (url.port is None or url.port > 0))
    except ValueError:
        return False


def ytdlp_command(url: str, base: Path, rate: int, channels: int, seek: float = 0) -> list[str]:
    if not is_remote_url(url):
        raise MediaError("нужна полная HTTP(S)-ссылка без учётных данных")
    bundled = base / ".venv" / "bin" / "yt-dlp"
    binary = str(bundled) if bundled.is_file() and os.access(bundled, os.X_OK) else shutil.which("yt-dlp")
    if binary is None:
        raise MediaError("yt-dlp не установлен")
    # FFmpeg is the downloader, not a postprocessor: no fragments or completed
    # files on disk, and even non-streamable MP4 is decoded at the HTTP input.
    # Use the output argument slot after yt-dlp's default '-c copy'.
    # Do not reconnect non-seekable HTTP inputs: FFmpeg reopens those at
    # byte zero and can feed old audio into the same continuous PCM stream.
    protocols = "[protocol~='^(https?|m3u8(_native)?)$']"
    args = [
        binary, "--ignore-config", "--no-plugin-dirs", "--no-cache-dir",
        "--quiet", "--no-progress", "--no-playlist", "--playlist-items", "1",
        "--socket-timeout", "10", "--extractor-retries", "1", "--retries", "2",
        "--fixup", "never", "--js-runtimes", "node", "--downloader", "ffmpeg",
        "--downloader-args", "ffmpeg_i:-rw_timeout 12000000 -reconnect 1 "
        "-reconnect_streamed 0 -reconnect_on_network_error 1 "
        "-reconnect_on_http_error 408,429,5xx -reconnect_delay_max 4 "
        "-protocol_whitelist http,https,tls,tcp,crypto,httpproxy"
        + (f" -ss {seek:.3f}" if seek > 0 else ""),
        "--downloader-args", f"ffmpeg_o:-vn -sn -dn -c:a pcm_s16le -ar {rate} -ac {channels} -f s16le",
        "-f", f"ba{protocols}/b{protocols}/b*[acodec!=none]{protocols}",
        "-o", "-", "--", url,
    ]
    return args


_FAILURES = (
    (rb"\b403\b", "HTTP 403"), (rb"\b429\b", "HTTP 429"),
    (rb"sign in", "требуется вход"), (rb"not available|unavailable", "недоступное видео"),
    (rb"format", "нет аудиоформата"), (rb"timed? out|timeout", "таймаут"),
)


def failure_label(error: bytes) -> str:
    """Only return fixed messages, never log URLs/headers from the subprocess."""
    return next((label for pattern, label in _FAILURES if re.search(pattern, error, re.I)),
                "источник не отдал аудио")


def stop_process_group(proc: subprocess.Popen, grace: float = 0.25) -> None:
    """Reap our child and stop any ffmpeg/JS subprocesses that share its group."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    # The group can still contain a descendant after the leader exits.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()
