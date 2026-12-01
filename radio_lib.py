#!/usr/bin/env python3
"""Библиотека треков, очередь, плейлисты и общее состояние плеера.

Состояние живёт в radio_state.json. Пишут его трое: сам плеер, CLI и
админ-панель Мирабели, поэтому любая запись идёт под flock через update().
Команды кладутся в st["commands"], а плеер забирает их в своём цикле.
Очистка сразу останавливает логическое воспроизведение и меняет ревизию.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import radio_channels as channels
from radio_station import STATIONS, runtime_dir as _runtime_dir, station_name, use_station

BASE = Path(__file__).resolve().parent
STATE_PATH = BASE / "radio_state.json"
LOCK_PATH = BASE / ".radio_state.lock"
DURATION_PATH = BASE / "radio_durations.json"
CONFIG_PATH = BASE / "config.json"
AUDIO_EXT = {".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav", ".aac"}
HISTORY_LIMIT = 50


# ---------------- пути и библиотека ----------------

def runtime_dir(station: str | None = None) -> Path:
    return _runtime_dir(BASE, station)


def _station_path(legacy: Path, station: str | None = None) -> Path:
    return legacy if station_name(station) == "mix" else runtime_dir(station) / legacy.name


def config_path(station: str | None = None) -> Path:
    return _station_path(CONFIG_PATH, station)


def station_config(station: str | None = None) -> dict:
    try:
        data = json.loads(config_path(station).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (UnicodeError, ValueError, OSError):
        raise ValueError("не удалось прочитать конфигурацию станции") from None
    if not isinstance(data, dict):
        raise ValueError("некорректная конфигурация станции")
    return data

def music_dir() -> Path:
    name = "music"
    try:
        name = json.loads(CONFIG_PATH.read_text(encoding="utf-8")).get("music_dir") or name
    except Exception:
        pass
    path = Path(name)
    return path if path.is_absolute() else (BASE / path)


def cover_path(station: str | None = None) -> Path | None:
    name = station_config(station).get("cover") or "cover-radio.jpg"
    path = Path(name)
    path = path if path.is_absolute() else (runtime_dir(station) / path)
    return path if path.is_file() else None


def chat_id(station: str | None = None) -> int | str | None:
    return station_config(station).get("chat_id")


def rel(path: Path | str) -> str:
    """Путь внутри BASE в виде relative posix-строки — так он переносится между машинами."""
    path = Path(path)
    try:
        return path.resolve().relative_to(BASE).as_posix()
    except ValueError:
        return path.as_posix()


def abs_path(name: str) -> Path:
    path = Path(name)
    return path if path.is_absolute() else (BASE / path)


def library() -> list[Path]:
    root = music_dir()
    if not root.is_dir():
        return []
    found = []
    for path in root.rglob("*"):
        if (path.is_file() and not path.is_symlink() and path.suffix.lower() in AUDIO_EXT
                and not any(part.startswith(".") for part in path.relative_to(root).parts)):
            try:
                if path.stat().st_size > 0:
                    found.append(path)
            except OSError:
                pass
    return sorted(found, key=lambda p: p.name.casefold())


def title(name: str) -> str:
    return Path(name).stem


def display(name: str, state: dict | None = None) -> str:
    """Render a track from an optional state snapshot; never fetch metadata."""
    from radio_track_metadata import stored_title, youtube_id

    video = youtube_id(name)
    cached = stored_title(state or {}, name, video)
    if cached:
        return cached
    if video:
        return "YouTube · " + video
    if is_stream(name):
        label = direct_streams().get(name)
        if label:
            return label
        parts = urlsplit(name)
        name = unquote(parts.path.rsplit("/", 1)[-1])
    stem = title(name).replace("_", " ").strip()
    return re.sub(r"\s+", " ", stem) or name


def is_stream(name: str) -> bool:
    return name.startswith(("https://www.youtube.com/watch?v=", "https://archive.org/download/")) or (
        name.startswith("https://") and name in direct_streams()
    )


def direct_streams() -> dict[str, str]:
    """Only exact operator-configured URLs may bypass the media site allowlist."""
    from radio_media import is_remote_url

    try:
        entries = station_config().get("direct_streams") or {}
    except ValueError:
        return {}
    if not isinstance(entries, dict):
        return {}
    return {url: title.strip()[:120] for url, title in entries.items()
            if is_remote_url(url) and url.startswith("https://") and isinstance(title, str) and title.strip()}


# ---------------- длительности ----------------

def _load_durations(path: Path) -> dict:
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return cache if isinstance(cache, dict) else {}


def duration(name: str, *, cache_write: bool = True) -> float:
    """Длительность из кэша, при промахе — ffprobe (и запись в кэш)."""
    if is_stream(name):
        return 0.0
    path = abs_path(name)
    cache_path = _station_path(DURATION_PATH)
    cache = _load_durations(cache_path)
    key = rel(path)
    try:
        stamp = f"{path.stat().st_size}:{int(path.stat().st_mtime)}"
    except OSError:
        return 0.0
    hit = cache.get(key)
    if isinstance(hit, dict) and hit.get("stamp") == stamp:
        return float(hit.get("seconds") or 0.0)
    seconds = probe_duration(path)
    if seconds and cache_write:
        try:
            with locked():
                cache = _load_durations(cache_path)
                cache[key] = {"stamp": stamp, "seconds": seconds}
                tmp = cache_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
                tmp.replace(cache_path)
        except OSError:
            pass
    return seconds


def probe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a:0", "-show_entries",
             "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        return round(float(out.stdout.strip() or 0), 2)
    except Exception:
        return 0.0


def total_duration(names: list[str], *, cache_write: bool = True) -> float:
    return sum(duration(n, cache_write=cache_write) for n in names)


def human(seconds: float) -> str:
    seconds = int(seconds or 0)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


# ---------------- состояние под flock ----------------

@contextlib.contextmanager
def locked():
    path = _station_path(LOCK_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def default_state() -> dict:
    return {
        "version": 0,
        "playback_revision": 0,
        "queue": [],
        "current": None,
        "started_at": None,
        "paused": False,
        "shuffle": False,
        "source": {"type": "library" if station_name() == "mix" else "manual", "name": None},
        "playlists": {},
        "history": [],
        "commands": [],
        "last_error": None,
    }


def _read_state() -> dict:
    try:
        data = json.loads(_station_path(STATE_PATH).read_text(encoding="utf-8"))
    except Exception:
        data = {}
    state = default_state()
    state.update(data if isinstance(data, dict) else {})
    return state


def _write_state(state: dict) -> None:
    path = _station_path(STATE_PATH)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def load(station: str | None = None) -> dict:
    # All writers publish by atomic replace; reads need not create a lock file.
    with use_station(station):
        return _read_state()


def state_signature():
    """Atomic state replacement changes the inode even for same-size writes."""
    try:
        info = _station_path(STATE_PATH).stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _commit(state: dict) -> None:
    state["version"] = int(state.get("version") or 0) + 1
    _write_state(state)


def update(mutate, *, expected_revision: int | None = None) -> dict | None:
    """Run a mutation under flock; return None if clear invalidated the revision."""
    with use_station(), locked():
        state = _read_state()
        if expected_revision is not None and state["playback_revision"] != expected_revision:
            return None
        mutate(state)
        _commit(state)
        return state


def take_commands() -> list[dict]:
    """Drain commands atomically; never remove a newer command by list length."""
    if not load().get("commands"):
        return []
    with use_station(), locked():
        state = _read_state()
        commands = state.get("commands") or []
        if commands:
            state["commands"] = []
            _commit(state)
        # Old on-disk commands belong to the legacy revision.
        return [{"playback_revision": 0, **cmd} for cmd in commands]


def _new_command(state: dict, action: str, **payload) -> dict:
    entry = {**payload, "id": f"{action}-{time.time_ns()}", "action": action,
             "at": time.time(), "playback_revision": state["playback_revision"]}
    state.setdefault("commands", []).append(entry)
    return entry


def clear(station: str | None = None) -> dict:
    """Stop playback and empty the queue, preserving the configured source.

    The player must discard decoders from previous revisions, including any
    decoder opened by a previously drained command. Paused silence holds until
    explicit playback; applying the clear notification must not clear again.
    """
    def mutate(state):
        state.update(queue=[], current=None, started_at=None, paused=True, commands=[],
                     playback_revision=state["playback_revision"] + 1)
        state.pop("stream_loop", None)
        state.pop("channel_pending", None)
        _new_command(state, "clear")

    with use_station(station):
        state = update(mutate)
        return state["commands"][0]


def command(action: str, *, station: str | None = None, **payload) -> dict:
    """Положить команду для плеера. Возвращает её же (для отчёта CLI)."""
    if action == "clear":
        return clear(station)
    entry = {}

    def mutate(state):
        entry.update(_new_command(state, action, **payload))
        if action == "pause":
            state["paused"] = True
        elif action == "play":
            state["paused"] = False

    with use_station(station):
        update(mutate)
    return entry


# ---------------- очередь ----------------

def normalize(names: list[str]) -> list[str]:
    """Keep local library tracks and supported streams, deduplicating neighbors."""
    out = []
    root = music_dir().resolve()
    for name in names:
        if not isinstance(name, str):
            continue
        if is_stream(name) and not any(c.isspace() or not c.isprintable() or c == "\\" for c in name):
            key = name
        else:
            path = abs_path(name)
            if not path.is_file() or path.suffix.lower() not in AUDIO_EXT or not path.resolve().is_relative_to(root):
                continue
            key = rel(path)
        if not out or out[-1] != key:
            out.append(key)
    return out


def fill_queue(state: dict, exclude_current: bool = True) -> None:
    """Дозаправка очереди из источника: плейлист или вся библиотека."""
    source = state.get("source") or {}
    if source.get("type") == "manual":
        return
    if source.get("type") == "playlist" and source.get("name"):
        pool = normalize(state.get("playlists", {}).get(source["name"]) or [])
    else:
        pool = [rel(p) for p in library()]
    disabled = channels.disabled_tracks(state)
    pool = [track for track in pool if track not in disabled]
    current = state.get("current")
    # A one-track source loops instead of falling silent every other turn.
    if exclude_current and any(n != current for n in pool):
        if source.get("type") == "playlist" and not state.get("shuffle") and current in pool:
            index = pool.index(current)
            pool = pool[index + 1:] + pool[:index]
        else:
            pool = [n for n in pool if n != current]
    if not pool:
        return
    if state.get("shuffle"):
        random.shuffle(pool)
    state["queue"] = normalize(pool)


def advance(state: dict, keep_source: bool = True) -> str | None:
    """Перейти к следующему треку: обновляет current/history/queue."""
    state.pop("stream_loop", None)
    current = state.get("current")
    if current:
        history = state.get("history") or []
        history.append(current)
        state["history"] = history[-HISTORY_LIMIT:]
    state["queue"] = normalize(state.get("queue") or [])
    if not state["queue"]:
        state["queue"] = channels.refill(state)
        if not state["queue"]:
            fill_queue(state)
    queue = state["queue"]
    nxt = queue.pop(0) if queue else None
    channels.forget_pending(state, nxt)
    state["queue"] = queue
    state["current"] = nxt
    state["started_at"] = time.time() if nxt else None
    return nxt


def play_queue(position: int, expected: str) -> str:
    """Select exactly the clicked item without rotating or replacing the queue."""
    def mutate(state):
        queue = state.get("queue") or []
        if not 1 <= position <= len(queue) or queue[position - 1] != expected:
            raise ValueError("очередь изменилась, обновите её и выберите трек снова")
        if normalize([expected]) != [expected]:
            raise ValueError("трек больше недоступен")
        queue.pop(position - 1)
        if expected not in queue:
            channels.forget_pending(state, expected)
        current = state.get("current")
        if current and current != expected:
            state["history"] = [*(state.get("history") or []), current][-HISTORY_LIMIT:]
        state.update(current=expected, started_at=time.time(), paused=False)
        state.pop("stream_loop", None)
        _new_command(state, "jump", track=expected)

    update(mutate)
    return expected


def previous(state: dict) -> str | None:
    """Return to the last available track; forward then returns to this one."""
    history = state.get("history") or []
    disabled = channels.disabled_tracks(state)
    while history:
        track = history.pop()
        if track in disabled:
            continue
        candidates = normalize([track])
        if not candidates:
            continue
        target = candidates[0]
        current = state.get("current")
        queue = state.get("queue") or []
        if current and current not in disabled and (not queue or queue[0] != current):
            state["queue"] = [current, *queue]
        state.pop("stream_loop", None)
        state.update(current=target, started_at=time.time())
        return target
    return None


def enqueue(names: list[str], first: bool = False) -> list[str]:
    """Добавить треки в очередь. first=True — играть сразу после текущего."""
    added = normalize(names)

    def mutate(state):
        queue = state.get("queue") or []
        state["queue"] = normalize(added + queue) if first else normalize(queue + added)

    update(mutate)
    return added


def play_now(names: list[str]) -> list[str]:
    """Сыграть треки сейчас: они идут первыми, а дальше — прежняя очередь."""
    names = normalize(names)
    if not names:
        return []

    def mutate(state):
        current = state.get("current")
        if current and current not in names:
            history = state.setdefault("history", [])
            history.append(current)
            state["history"] = history[-HISTORY_LIMIT:]
        state["queue"] = normalize(names[1:] + (state.get("queue") or []))
        state["current"] = names[0]
        state["started_at"] = time.time()
        state["paused"] = False
        _new_command(state, "jump", track=names[0])

    update(mutate)
    return names


def queue_stream(url: str, *, loop: bool = False) -> None:
    """Play a remote source; optionally reopen it on clean EOF."""
    if not is_stream(url):
        raise ValueError("неподдерживаемый источник")

    def mutate(state):
        state["paused"] = False
        _new_command(state, "jump", track=url, loop=loop)

    update(mutate)


def search(query: str, limit: int = 20) -> list[str]:
    """Поиск по библиотеке: все слова запроса должны встречаться в имени."""
    words = [w for w in re.split(r"[\s,]+", (query or "").strip().casefold()) if w]
    found = []
    for path in library():
        haystack = f"{path.name} {display(str(path))}".casefold()
        if all(word in haystack for word in words):
            found.append(rel(path))
    return found[:limit]


def current_info() -> dict:
    state = load()
    name = state.get("current")
    if not name:
        return {"name": None}
    seconds = duration(name)
    started = float(state.get("started_at") or 0)
    return {
        "name": name,
        "title": display(name, state),
        "elapsed": max(0.0, time.time() - started) if started else 0.0,
        "duration": seconds,
        "paused": bool(state.get("paused")),
        "queue": list(state.get("queue") or []),
    }


def status(station: str | None = None) -> dict:
    with use_station(station) as name:
        return _status(name)


def _status(station: str) -> dict:
    state = load()
    current = state.get("current")
    started = float(state.get("started_at") or 0)
    queue = list(state.get("queue") or [])
    return {
        "station": station,
        "version": state["version"],
        "playback_revision": state["playback_revision"],
        "current": current,
        "title": display(current, state) if current else None,
        "elapsed": max(0.0, time.time() - started) if started else 0.0,
        "duration": duration(current, cache_write=False) if current else 0.0,
        "paused": bool(state.get("paused")),
        "queue": queue,
        "queue_title": [display(q, state) for q in queue],
        "queue_duration": total_duration(queue, cache_write=False),
        "source": state.get("source") or {},
        "playlists": {k: len(v) for k, v in (state.get("playlists") or {}).items()},
        "library": len(library()),
        "history": [display(h, state) for h in (state.get("history") or [])[-10:]],
        "last_error": _safe_error(state.get("last_error")),
    }


# ---------------- плейлисты ----------------

def playlist_create(name: str) -> str:
    name = name.strip()[:40]
    if not name:
        raise ValueError("пустое имя плейлиста")

    def mutate(state):
        state.setdefault("playlists", {}).setdefault(name, [])

    update(mutate)
    return name


def playlist_delete(name: str) -> bool:
    result = {"ok": False}

    def mutate(state):
        result["ok"] = state.setdefault("playlists", {}).pop(name, None) is not None
        if (state.get("source") or {}).get("name") == name:
            state["source"] = {"type": "library" if station_name() == "mix" else "manual", "name": None}

    update(mutate)
    return result["ok"]


def playlist_add(name: str, names: list[str]) -> list[str]:
    added = normalize(names)

    def mutate(state):
        playlists = state.setdefault("playlists", {})
        if name not in playlists:
            raise KeyError(name)
        existing = normalize(playlists[name])
        new = list(dict.fromkeys(track for track in added if track not in existing))
        playlists[name] = list(dict.fromkeys(existing + new))
        added[:] = new

    update(mutate)
    return added


def playlist_remove(name: str, track: str) -> bool:
    result = {"ok": False}

    def mutate(state):
        playlists = state.setdefault("playlists", {})
        items = playlists.get(name)
        key = track if track.startswith(("https://", "http://")) else rel(abs_path(track))
        if items and key in items:
            playlists[name] = [item for item in items if item != key]
            if state.get("source") == {"type": "playlist", "name": name}:
                state["queue"] = [item for item in state["queue"] if item != key]
            result["ok"] = True

    update(mutate)
    return result["ok"]


def playlist_play(name: str, start_track: str | None = None) -> list[str]:
    """Включить плейлист с начала или с выбранного в нём трека."""
    result = {"tracks": []}

    def mutate(state):
        items = normalize(state.setdefault("playlists", {}).get(name) or [])
        if not items:
            raise KeyError(name)
        if start_track is not None:
            if start_track not in items:
                raise ValueError("трек не входит в плейлист")
            index = items.index(start_track)
            items = items[index:] + items[:index]
        state["shuffle"] = False
        state["paused"] = False
        state["source"] = {"type": "playlist", "name": name}
        result["tracks"] = items
        _new_command(state, "jump", track=items[0], queue=items[1:])

    update(mutate)
    return result["tracks"]


def library_play() -> list[str]:
    """Переключить источник на библиотеку и заменить старую очередь."""
    items = [rel(p) for p in library()]
    if not items:
        return []

    def mutate(state):
        state["source"] = {"type": "library", "name": None}
        state["paused"] = False
        if state.get("shuffle"):
            random.shuffle(items)
        _new_command(state, "jump", track=items[0], queue=items[1:])

    update(mutate)
    return items


def set_source(kind: str, name: str | None = None) -> None:
    def mutate(state):
        state["source"] = {"type": kind, "name": name}

    update(mutate)


def set_shuffle(flag: bool) -> bool:
    result = {"flag": flag}

    def mutate(state):
        state["shuffle"] = bool(flag)
        queue = state.get("queue") or []
        if flag:
            random.shuffle(queue)
        result["flag"] = bool(flag)
        state["queue"] = queue

    update(mutate)
    return result["flag"]


def _safe_error(message: str | None) -> str | None:
    # ffmpeg diagnostics can include the entire RTMP destination (with key).
    return re.sub(r"(?i)\brtmps?://\S+", "[RTMP скрыто]", message) if message else None


def set_error(message: str | None) -> None:
    update(lambda state: state.__setitem__("last_error", _safe_error(message)))


def recover_error(expected: str, *, revision: int | None = None) -> None:
    def recover(state):
        if state.get("last_error") == expected:
            state["last_error"] = None

    update(recover, expected_revision=revision)
