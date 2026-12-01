#!/usr/bin/env python3
"""Поиск, импорт и явное управление очередью/плейлистами радио.

Наличие записи в поиске не подтверждает права на её скачивание или эфир.

Правила безопасности: не качаем больше лимита за раз, не качаем при нехватке
места, проверяем файл через ffprobe и не плодим дубликаты по имени файла.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import subprocess
import time
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import radio_lib as lib
import radio_track_metadata as metadata

SEARCH_URL = "https://archive.org/advancedsearch.php"
METADATA_URL = "https://archive.org/metadata/{identifier}"
DOWNLOAD_URL = "https://archive.org/download/{identifier}/{name}"
LICENSES_PATH = lib.BASE / "radio_licenses.json"

MIN_FREE_BYTES = 400 * 1024 * 1024      # меньше — не качаем, диск и так под завязку
MAX_FILE_BYTES = 80 * 1024 * 1024
DEFAULT_IMPORT_LIMIT = 10
MAX_PER_REQUEST = 20                   # imports retain byte, disk and time limits
MAX_ARCHIVE_RESULTS = 30
MAX_YOUTUBE_RESULTS = 25
MAX_MUTATION_TRACKS = 50
MAX_PLAYLIST_NAME = 40
AUDIO_EXT = (".mp3", ".ogg", ".flac", ".m4a", ".opus", ".wav")
YTDLP = lib.BASE / ".venv" / "bin" / "yt-dlp"
YT_MAX_MINUTES = 20
YT_ID = metadata.VIDEO_ID
ARCHIVE_ID = re.compile(r"[A-Za-z0-9_.-]{1,150}")
UA = {"User-Agent": "TelegramRadioPlayer/1.0"}


class MusicError(Exception):
    """Ошибка, которую не стыдно показать пользователю."""


def _get_json(url: str, timeout: float = 25) -> dict:
    req = urllib.request.Request(url, headers=UA)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                value = json.load(resp)
            if not isinstance(value, dict):
                raise ValueError("неожиданный ответ JSON")
            return value
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if attempt or not _transient(exc):
                raise
            time.sleep(0.5)


def _transient(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in {408, 500, 502, 503, 504}
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, (TimeoutError, ConnectionError, http.client.IncompleteRead))


def _tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold().replace("ё", "е"))


def _relevance(query: str, title: str, creator: str = "") -> tuple:
    words = _tokens(query)
    title_words = _tokens(title)
    creator_words = _tokens(creator)
    requested = set(words)
    available = set(title_words + creator_words)
    phrase = " ".join(words)
    return (len(requested & available),
            bool(phrase and f" {phrase} " in f" {' '.join(title_words)} "),
            bool(phrase and f" {phrase} " in f" {' '.join(creator_words + title_words)} "),
            len(requested & set(title_words)))


def _query_text(query: str) -> str:
    query = " ".join((query or "").split())
    if not _tokens(query):
        raise MusicError("пустой запрос")
    if len(query) > 220:
        raise MusicError("поисковый запрос длиннее 220 символов")
    return query


def free_bytes() -> int:
    return shutil.disk_usage(lib.BASE).free


def popularity(value) -> int:
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def search(query: str, limit: int = 8, *, popular: bool = False) -> list[dict]:
    """Поиск записей на Archive.org. Возвращает кандидатов без файлов."""
    query = _query_text(query)
    # Only use literal words, never user-supplied Lucene operators or fields.
    words = list(dict.fromkeys(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", query))))
    clauses = [f'(title:"{word}" OR creator:"{word}")' for word in words]
    count = len(set(_tokens(query)))
    limit = max(1, min(limit, MAX_ARCHIVE_RESULTS))
    params = {
        "fl[]": ["identifier", "title", "creator", "year", "licenseurl", "downloads"],
        "rows": min(90, max(20, limit * 3)),
        "page": 1,
        "output": "json",
    }
    if popular:
        params["sort[]"] = "downloads desc"
    result = {}
    # A broader pass can recover alternate spellings or catalogs without creator tags.
    for terms in dict.fromkeys((" AND ".join(clauses), " OR ".join(clauses))):
        params["q"] = f"mediatype:audio AND -collection:librivox AND ({terms})"
        url = SEARCH_URL + "?" + urllib.parse.urlencode(params, doseq=True)
        try:
            data = _get_json(url, timeout=10)
            docs = data["response"]["docs"]
            if not isinstance(docs, list):
                raise ValueError("неожиданный формат результатов")
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as exc:
            if result:
                break
            raise MusicError(f"поиск Archive.org: {_error_text(exc)}") from exc
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            identifier = doc.get("identifier")
            if not _valid_identifier(identifier):
                continue
            title, creator = _plain(doc.get("title")), _plain(doc.get("creator"))
            score = _relevance(query, title, creator)
            if score[0] < max(1, count - 1, min(2, count)):
                continue
            result.setdefault(identifier, ({
                "identifier": identifier, "title": title, "creator": creator,
                "year": _plain(doc.get("year")), "license": _plain(doc.get("licenseurl")),
                "downloads": popularity(doc.get("downloads")),
            }, score))
        if len(result) >= limit or any(score[0] == count for _, score in result.values()):
            break
    return [row for row, _ in sorted(result.values(), key=lambda entry: (
        (entry[1][0], entry[0]["downloads"], entry[1]) if popular else entry[1]
    ), reverse=True)][:limit]


def _error_text(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason
    return re.sub(r"https?://\S+", "<URL>", str(exc))[:240] or type(exc).__name__


def _plain(value) -> str:
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    return str(value or "").strip()


def _valid_identifier(identifier) -> bool:
    return isinstance(identifier, str) and bool(ARCHIVE_ID.fullmatch(identifier)) and identifier not in {".", ".."}


def _valid_file_name(name) -> bool:
    return (isinstance(name, str) and name.lower().endswith(AUDIO_EXT) and "\\" not in name
            and all(p not in {"", ".", ".."} for p in name.split("/"))
            and all(ch.isprintable() for ch in name))


def item_files(identifier: str) -> list[dict]:
    """Аудиофайлы записи, готовые к скачиванию."""
    if not _valid_identifier(identifier):
        raise MusicError("некорректный идентификатор Archive.org")
    try:
        meta = _get_json(METADATA_URL.format(identifier=urllib.parse.quote(identifier)))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise MusicError(f"метаданные Archive.org для {identifier}: {_error_text(exc)}") from exc
    if not meta or meta.get("error") or meta.get("is_dark"):
        raise MusicError(f"запись Archive.org недоступна: {identifier}")
    files = []
    metadata = meta.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    for item in meta.get("files") or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name") or ""
        if not _valid_file_name(name) or str(item.get("private", "")).lower() in {"true", "1"}:
            continue
        try:
            size = int(item.get("size") or 0)
        except (ValueError, TypeError):
            size = 0
        if size < 0 or size > MAX_FILE_BYTES:
            continue
        files.append({
            "name": name,
            "size": size,
            "title": _plain(item.get("title")) or Path(name).stem,
            "length": item.get("length"),
            "license": _plain(item.get("licenseurl") or metadata.get("licenseurl")),
            "original": _plain(item.get("original")) or name,
        })
    files.sort(key=lambda f: (f["original"].casefold(), Path(f["name"]).suffix.lower() != ".mp3", f["name"].casefold()))
    return files


def _safe_name(name: str) -> str:
    name = Path(name).name.replace("/", "_").replace("\\", "_")
    name = "".join(ch for ch in name if ch.isprintable())
    return name.strip()[:120] or "track"


def download(identifier: str, file_name: str, max_bytes: int = MAX_FILE_BYTES, *, license_url: str = "") -> Path:
    """Скачать один файл в библиотеку. Возвращает путь внутри music_dir."""
    if not _valid_identifier(identifier) or not _valid_file_name(file_name):
        raise MusicError("некорректная запись или имя аудиофайла Archive.org")
    max_bytes = _byte_limit(max_bytes)
    target_dir = lib.music_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(target_dir).free < MIN_FREE_BYTES + max_bytes:
        raise MusicError("на диске мало места — скачивание отменено")
    suffix = Path(file_name).suffix.lower()
    safe = _safe_name(Path(file_name).stem) + suffix
    target = target_dir / safe
    if target.exists() or target.is_symlink():
        token = hashlib.sha256(f"{identifier}/{file_name}".encode()).hexdigest()[:10]
        for path in (target, target.with_name(f"{target.stem} [{token}]{suffix}")):
            if not path.exists() and not path.is_symlink():
                target = path
                break
            try:
                record = json.loads(LICENSES_PATH.read_text(encoding="utf-8")).get(path.name, {})
            except (OSError, ValueError):
                record = {}
            if (record.get("source") == f"https://archive.org/details/{identifier}" and record.get("file") == file_name
                    and path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= max_bytes and probe_ok(path)):
                return path
        else:
            raise MusicError(f"{safe}: имя файла уже занято")

    url = DOWNLOAD_URL.format(identifier=urllib.parse.quote(identifier),
                              name=urllib.parse.quote(file_name))
    req = urllib.request.Request(url, headers=UA)
    deadline = time.monotonic() + 90
    with tempfile.TemporaryDirectory(prefix=".archive-", dir=target_dir) as workspace:
        part = Path(workspace) / "audio.part"
        for attempt in range(2):
            try:
                _transfer_archive(req, part, max_bytes, deadline)
                break
            except (OSError, http.client.HTTPException) as exc:
                if attempt or not _transient(exc) or time.monotonic() >= deadline:
                    raise MusicError(f"скачивание Archive.org ({safe}): {_error_text(exc)}") from exc
                time.sleep(0.5)
        if not probe_ok(part):
            raise MusicError(f"{safe}: не похоже на аудио")
        try:
            os.link(part, target)  # publish without overwriting another import
        except FileExistsError as exc:
            raise MusicError(f"{safe}: имя файла уже занято") from exc
    remember_license(target, identifier, file_name, license_url)
    return target


def _byte_limit(max_bytes: int) -> int:
    if max_bytes <= 0:
        raise MusicError("лимит размера аудио должен быть больше нуля")
    return min(max_bytes, MAX_FILE_BYTES)


def _transfer_archive(req, part: Path, max_bytes: int, deadline: float) -> None:
    written = 0
    with part.open("wb") as fh, urllib.request.urlopen(req, timeout=min(15, max(0.1, deadline - time.monotonic()))) as resp:
        raw_length = resp.headers.get("Content-Length", "")
        expected = int(raw_length) if raw_length.isdecimal() else None
        if expected is not None and expected > max_bytes:
            raise MusicError(f"Archive.org: файл больше лимита ({max_bytes} байт)")
        while True:
            if time.monotonic() > deadline:
                raise MusicError("скачивание с Archive.org заняло слишком много времени")
            chunk = resp.read1(min(256 * 1024, max_bytes - written + 1))
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise MusicError(f"Archive.org: файл больше лимита ({max_bytes} байт)")
            fh.write(chunk)
        if expected is not None and expected != written:
            raise http.client.IncompleteRead(b"", max(0, expected - written))
        if not written:
            raise MusicError("Archive.org вернул пустой файл")


def probe_ok(path: Path) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return out.returncode == 0 and bool(out.stdout.strip())
    except Exception:
        return False


def remember_license(path: Path, identifier: str, file_name: str, license_url: str = "") -> None:
    """Атрибуция: источник и лицензия рядом с библиотекой."""
    try:
        data = json.loads(LICENSES_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data[path.name] = {
        "source": f"https://archive.org/details/{identifier}",
        "file": file_name,
        "license": license_url,
        "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        tmp = LICENSES_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(LICENSES_PATH)
    except OSError:
        pass


def fetch(identifier: str, wanted: int = 5, query: str = "") -> list[dict]:
    """Скачать до wanted треков из записи (одна запись = альбом/сборник)."""
    wanted = max(1, min(wanted, MAX_PER_REQUEST))
    saved = []
    candidates = item_files(identifier)
    if query:
        candidates.sort(key=lambda item: _relevance(query, item["title"]), reverse=True)
    if not candidates:
        raise MusicError(f"Archive.org: в {identifier} нет доступных аудиофайлов в пределах лимита")
    seen = set()
    for item in candidates:
        key = item["original"]
        if key in seen or len(saved) >= wanted:
            continue
        seen.add(key)
        try:
            path = download(identifier, item["name"], MAX_FILE_BYTES, license_url=item["license"])
        except MusicError as exc:
            saved.append({"name": item["name"], "error": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            saved.append({"name": item["name"], "error": str(exc)[:200]})
            continue
        saved.append({
            "name": path.name,
            "track": lib.rel(path),
            "title": item["title"],
            "size_mb": round((path.stat().st_size if path.exists() else 0) / 1048576, 1),
            "source": f"https://archive.org/details/{identifier}",
            "license": item["license"],
        })
    return saved


# ---------------- YouTube через yt-dlp ----------------

def yt_available() -> bool:
    return YTDLP.is_file()


def _yt_run(args: list[str], timeout: int, action: str) -> subprocess.CompletedProcess:
    if not yt_available():
        raise MusicError("yt-dlp не установлен в .venv радио")
    cmd = [str(YTDLP), "--ignore-config", "--no-colors", "--no-warnings", "--js-runtimes", "node",
           "--socket-timeout", "12", "--retries", "2", "--extractor-retries", "1", *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, cwd=str(lib.BASE))
    except subprocess.TimeoutExpired as exc:
        raise MusicError(f"{action} YouTube: превышено время ожидания ({timeout} с)") from exc
    except OSError as exc:
        raise MusicError(f"не удалось запустить yt-dlp: {_error_text(exc)}") from exc


def _yt_errors(proc: subprocess.CompletedProcess) -> list[str]:
    lines = [line.strip() for line in (proc.stderr or "").splitlines() if "ERROR:" in line]
    if not lines and proc.returncode:
        lines = [f"yt-dlp завершился с кодом {proc.returncode}"]
    lines = [re.split(r" Use --cookies| See\s+https?://", line, maxsplit=1)[0] for line in lines]
    return [re.sub(r"https?://\S+", "<URL>", line)[:240] for line in dict.fromkeys(lines)][:3]


def yt_search(query: str, limit: int = 5, *, popular: bool = False) -> list[dict]:
    """Поиск на YouTube без скачивания: id, название, длительность."""
    query = _query_text(query)
    limit = max(1, min(limit, MAX_YOUTUBE_RESULTS))
    count = min(50, max(5, limit * (5 if popular else 2)))
    out = _yt_run(["--flat-playlist", "--skip-download", "--dump-json", "--", f"ytsearch{count}:{query}"], 35, "поиск")
    found = []
    seen = set()
    malformed = False
    for line in out.stdout.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            malformed = True
            continue
        if not isinstance(entry, dict):
            malformed = True
            continue
        video = entry.get("id")
        if not isinstance(video, str) or not YT_ID.fullmatch(video) or video in seen:
            continue
        title = metadata.youtube_title(entry.get("title"), video)
        if not title:
            continue
        if entry.get("is_live") or entry.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
            continue
        try:
            duration = float(entry.get("duration") or 0)
            if not 0 <= duration <= YT_MAX_MINUTES * 60:
                continue
            duration = int(duration)
        except (TypeError, ValueError):
            duration = 0
        seen.add(video)
        found.append({"id": video, "title": title, "duration": duration,
                      "uploader": _plain(entry.get("uploader") or entry.get("channel")),
                      "views": popularity(entry.get("view_count"))})
    errors = _yt_errors(out)
    if not found and (errors or malformed):
        raise MusicError("поиск YouTube: " + ("; ".join(errors) or "неожиданный ответ yt-dlp"))
    return rank_youtube(found, query, limit, popular=popular)


def rank_youtube(found: list[dict], query: str, limit: int, *, popular: bool = False) -> list[dict]:
    def rank(row):
        score = _relevance(query, row["title"], row.get("uploader", ""))
        return (popularity(row.get("views")), score) if popular else score

    return sorted(found, key=rank, reverse=True)[:limit]


def youtube_target(target: str) -> str:
    target = target.strip()
    if YT_ID.fullmatch(target):
        return f"https://www.youtube.com/watch?v={target}"
    search_target = re.fullmatch(r"ytsearch([1-9][0-9]?)?:[^\r\n]{1,220}", target)
    if search_target and int(search_target[1] or "1") <= MAX_PER_REQUEST:
        return target
    try:
        parts = urllib.parse.urlsplit(target)
    except ValueError as exc:
        raise MusicError("некорректная ссылка YouTube") from exc
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in {
        "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
    }:
        raise MusicError("нужна ссылка YouTube, ID видео или поисковый запрос")
    if video := metadata.youtube_id(target):
        return metadata.WATCH + video
    query = urllib.parse.parse_qs(parts.query)
    playlist = query.get("list", [""])[0]
    if parts.path == "/playlist" and re.fullmatch(r"[A-Za-z0-9_-]{2,100}", playlist):
        return f"https://www.youtube.com/playlist?list={playlist}"
    raise MusicError("не распознал видео или плейлист YouTube")


# ---------------- явные операции со станцией ----------------

class ConfirmationRequired(MusicError):
    """The caller must obtain confirmation for this exact action and station."""


def _require_confirmation(confirm: bool) -> None:
    # No string/number coercion. Only trusted UI code should supply this flag.
    if confirm is not True:
        raise ConfirmationRequired("нужно подтверждение действия")


def _playlist_name(name: str) -> str:
    if (not isinstance(name, str) or not name.strip() or len(name) > MAX_PLAYLIST_NAME
            or not name.isprintable() or name != name.strip()):
        raise MusicError(f"нужно точное имя плейлиста (1–{MAX_PLAYLIST_NAME} символов, без крайних пробелов)")
    return name


def _track_ids(tracks: list[str]) -> list[str]:
    if (not isinstance(tracks, list) or not 1 <= len(tracks) <= MAX_MUTATION_TRACKS
            or any(not isinstance(track, str) or not 1 <= len(track) <= 4096
                   or not track.strip() or not track.isprintable() for track in tracks)):
        raise MusicError(f"нужен список из 1–{MAX_MUTATION_TRACKS} точных ID треков")
    return tracks


def _youtube_video(url: str) -> str:
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048
            or any(ch.isspace() or not ch.isprintable() for ch in url.strip())
            or not url.strip().startswith(("https://", "http://"))):
        raise MusicError("нужна ссылка на одно видео YouTube")
    target = youtube_target(url)
    if not target.startswith("https://www.youtube.com/watch?v="):
        raise MusicError("нужна ссылка на одно видео YouTube, не на плейлист")
    return target


def _add_tracks(tracks: list[str]) -> list[str]:
    """Validate all requested tracks before mutating either collection."""
    result = []
    for track in _track_ids(tracks):
        if "://" in track:
            key = _youtube_video(track)
        else:
            if lib.normalize([track]) != [track]:
                raise MusicError("трек не найден по точному ID библиотеки")
            key = track
        result.append(key)
    return result


def queue_add(tracks: list[str], *, station: str | None = None) -> list[str]:
    """Append library IDs or individual YouTube URLs; do not jump or unpause."""
    added = []

    def mutate(state):
        queue = state["queue"]
        for track in incoming:
            if not queue or queue[-1] != track:
                queue.append(track)
                added.append(track)

    with lib.use_station(station):
        incoming = _add_tracks(tracks)
        titles = metadata.collect_titles(incoming, lib.load(), lib.BASE)

        def save(state):
            mutate(state)
            metadata.merge_titles(state, titles)

        lib.update(save)
    return added


def enqueue_youtube(url: str, *, station: str | None = None) -> str:
    """Queue one canonical watch URL for later streaming; do not fetch media."""
    track = _youtube_video(url)
    queue_add([track], station=station)
    return track


def _remove_matching(items: list[str], tracks: list[str]) -> list[str]:
    keys = set(_track_ids(tracks))
    removed = [item for item in items if item in keys]
    items[:] = [item for item in items if item not in keys]
    return removed


def _edit_items(edit, *, station: str | None, playlist: str | None = None, titles=None):
    result = None

    def mutate(state):
        nonlocal result
        if playlist is None:
            items = state["queue"]
        else:
            try:
                items = state["playlists"][playlist]
            except KeyError:
                raise MusicError("плейлист не найден на этой станции") from None
        result = edit(items)
        if titles:
            metadata.merge_titles(state, titles)

    with lib.use_station(station):
        lib.update(mutate)
    return result


def queue_remove(tracks: list[str], *, station: str | None = None) -> list[str]:
    """Remove all pending occurrences of exact IDs; leave the current track alone."""
    return _edit_items(lambda items: _remove_matching(items, tracks), station=station)


def _clear_items(items: list[str]) -> int:
    count = len(items)
    items.clear()
    return count


def queue_clear(*, station: str | None = None, confirm: bool = False) -> int:
    """Empty the pending queue only; automatic refill from the source still applies."""
    _require_confirmation(confirm)
    return _edit_items(_clear_items, station=station)


def playlist_create(name: str, *, station: str | None = None) -> str:
    """Create an empty playlist without replacing an existing one."""
    with lib.use_station(station):
        return lib.playlist_create(_playlist_name(name))


def playlist_add(name: str, tracks: list[str], *, station: str | None = None) -> list[str]:
    """Append unique tracks to an existing playlist, without changing playback."""
    name = _playlist_name(name)

    def add(items):
        existing = set(items)
        added = list(dict.fromkeys(track for track in incoming if track not in existing))
        items.extend(added)
        return added

    with lib.use_station(station):
        incoming = _add_tracks(tracks)
        state = lib.load()
        if name not in state["playlists"]:
            raise MusicError("плейлист не найден на этой станции")
        titles = metadata.collect_titles(incoming, state, lib.BASE)
        return _edit_items(add, station=station, playlist=name, titles=titles)


def playlist_remove(name: str, tracks: list[str], *, station: str | None = None) -> list[str]:
    """Remove exact IDs from a playlist, not from the station's pending queue."""
    return _edit_items(lambda items: _remove_matching(items, tracks),
                       station=station, playlist=_playlist_name(name))


def playlist_clear(name: str, *, station: str | None = None, confirm: bool = False) -> int:
    """Empty one playlist without deleting it or modifying the pending queue."""
    _require_confirmation(confirm)
    return _edit_items(_clear_items, station=station, playlist=_playlist_name(name))


def playlist_delete(name: str, *, station: str | None = None, confirm: bool = False) -> bool:
    """Delete one playlist, not its media files or the pending queue."""
    _require_confirmation(confirm)
    with lib.use_station(station):
        return lib.playlist_delete(_playlist_name(name))


def import_link(url: str, *, limit: int = DEFAULT_IMPORT_LIMIT) -> list[dict]:
    """Импорт по ссылке с поддерживаемого источника; произвольные URL не запрашиваем."""
    url = url.strip()
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise MusicError("некорректная ссылка") from exc
    if parts.scheme not in {"http", "https"}:
        raise MusicError("нужна ссылка HTTPS на YouTube или Archive.org")
    if parts.netloc.lower() in {"archive.org", "www.archive.org"}:
        pieces = parts.path.strip("/").split("/", 2)
        if len(pieces) >= 2 and pieces[0] == "details":
            return fetch(pieces[1], limit)
        if len(pieces) == 3 and pieces[0] == "download":
            identifier = pieces[1]
            filename = urllib.parse.unquote(pieces[2])
            item = next((item for item in item_files(identifier) if item["name"] == filename), None)
            if item is None:
                raise MusicError("файл не найден среди аудиотреков записи Archive.org")
            path = download(identifier, filename, license_url=item["license"])
            return [{"name": path.name, "track": lib.rel(path), "title": item["title"],
                     "size_mb": round(path.stat().st_size / 1048576, 1),
                     "source": f"https://archive.org/details/{identifier}", "license": item["license"]}]
        raise MusicError("нужна страница записи или ссылка на аудио Archive.org")
    return yt_download(url, limit=limit)["added"]


def yt_download(target: str, max_bytes: int = MAX_FILE_BYTES, *, limit: int = DEFAULT_IMPORT_LIMIT) -> dict:
    """Скачать трек или плейлист с YouTube в mp3 внутри библиотеки."""
    target = youtube_target(target)
    limit = max(1, min(limit, MAX_PER_REQUEST))
    max_bytes = _byte_limit(max_bytes)
    if not yt_available():
        raise MusicError("yt-dlp не установлен в .venv радио")
    playlist = target.startswith("https://www.youtube.com/playlist?")
    targets = [target]
    if target.startswith("ytsearch"):
        prefix, query = target.split(":", 1)
        limit = min(limit, int(prefix[8:] or "1"))
        targets = [youtube_target(row["id"]) for row in yt_search(query, limit)]
        if not targets:
            raise MusicError("поиск YouTube: нет подходящих видео")
    elif not playlist:
        limit = 1
    music = lib.music_dir()
    music.mkdir(parents=True, exist_ok=True)
    # Input and converted output can coexist in staging during post-processing.
    if shutil.disk_usage(music).free < MIN_FREE_BYTES + max_bytes * (limit + 1):
        raise MusicError("на диске мало места — скачивание отменено")
    result = []
    titles = {}
    with tempfile.TemporaryDirectory(prefix=".radio-import-", dir=music) as workspace:
        stage = Path(workspace)
        cmd = ["--no-abort-on-error", "--no-progress", "--yes-playlist" if playlist else "--no-playlist",
               "--playlist-end", str(limit), "-f", "bestaudio[protocol=https]/bestaudio/best",
               "-x", "--audio-format", "mp3", "--audio-quality", "4",
               "--max-filesize", str(max_bytes), "--fragment-retries", "2",
               "--match-filter", f"!is_live & !is_upcoming & duration > 0 & duration <= {YT_MAX_MINUTES * 60}",
               "--embed-metadata", "--restrict-filenames",
               "--no-simulate", "--print", "after_move:" + metadata.TITLE_TEMPLATE,
               "-o", str(stage / "%(autonumber)05d-%(title).90s [%(id)s].%(ext)s"), "--", *targets]
        proc = _yt_run(cmd, 240, "скачивание")
        errors = _yt_errors(proc)
        provider_titles = metadata.title_rows(proc.stdout or "")
        for staged in sorted(stage.glob("*.mp3"))[:limit]:
            if not 0 < staged.stat().st_size <= max_bytes or not probe_ok(staged):
                errors.append(f"{staged.name}: невалидное аудио или превышен лимит размера")
                continue
            path = music / staged.name.split("-", 1)[-1]
            try:
                os.link(staged, path)
            except FileExistsError:
                if (path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= max_bytes
                        or not probe_ok(path)):
                    errors.append(f"{path.name}: имя файла уже занято")
                    continue
            video = re.search(r"\[([A-Za-z0-9_-]{11})\]$", path.stem)
            track = lib.rel(path)
            title = provider_titles.get(video[1]) if video else None
            if title:
                titles[track] = title
            result.append({"name": path.name, "track": track,
                           "title": title or lib.display(path.name),
                           "size_mb": round(path.stat().st_size / 1048576, 1),
                           "source": youtube_target(video[1]) if video else target})
    if not result:
        raise MusicError("скачивание YouTube: " + ("; ".join(errors[:3]) if errors else
                        "нет подходящего аудио (доступность, длительность или размер)"))
    if titles:
        lib.update(lambda state: metadata.merge_titles(state, titles))
    return {"added": result, "errors": errors[:3]}
