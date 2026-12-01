#!/usr/bin/env python3
"""RTMP-эфир в канале Telegram (как live stream, а не голосовой чат).

Почему так: голосовой чат кодирует звук как речь (Opus низкого битрейта +
шумоподавление), из-за чего музыка звучит глухо и «глотает» ноты. RTMP-стрим
кодируется как обычное аудио/видео — качество другое.

Схема:
  CreateGroupCall(rtmp_stream=True)  ->  GetGroupCallStreamRtmpUrl
  -> ffmpeg пушит поток на rtmp://... с ключом

Запуск:
    .venv/bin/python rtmp_radio.py --chat -100... --start     # поднять стрим
    .venv/bin/python rtmp_radio.py --chat -100... --url       # проверить доступ к RTMP
    .venv/bin/python rtmp_radio.py --chat -100... --stop      # погасить
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shlex
import shutil
import signal
import sys
from pathlib import Path

from pyrogram import Client, utils
from pyrogram.raw.functions.channels import GetFullChannel
from pyrogram.raw.types import InputPeerChannel
from pyrogram.raw.functions.phone import CreateGroupCall, GetGroupCall
from pyrogram.raw.functions.phone import DiscardGroupCall

from pyrogram.raw.functions.phone import GetGroupCallStreamRtmpUrl

import player
import radio_lib as lib

LEGACY_UNIT = Path("/etc/systemd/system/telegram-radio-player@mix.service")
CALL_CHECK_INTERVAL = 10

log = logging.getLogger("rtmp")


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("pyrogram").setLevel(logging.WARNING)


def load_config() -> dict:
    station = lib.station_name()
    root = lib.runtime_dir()
    cfg = {"api_id": None, "api_hash": None, "chat_id": None}
    cfg.update(lib.station_config())
    if station == "mix":
        directory = (lib.BASE / (cfg.get("session_dir") or "sessions")).resolve()
        cfg["session_dir"] = str(directory)
        cfg.setdefault("session_name", "mix")
    else:
        # Relative paths live inside this station; external/symlinked directories
        # and the legacy account's SQLite session are not valid fallbacks.
        directory = root / (cfg.get("session_dir") or "sessions")
        if directory.resolve() != directory or root.resolve() != root or not directory.is_relative_to(root):
            raise ValueError("каталог сессии должен быть внутри каталога станции")
        cfg["session_dir"] = str(directory)
        cfg.setdefault("session_name", station)
    name = cfg["session_name"]
    if not isinstance(name, str) or not name or name in (".", "..") or Path(name).name != name:
        raise ValueError("некорректное имя сессии Telegram")
    return cfg


def parse_chat(value) -> int | str | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and value.strip():
        value = value.strip()
        return int(value) if value.removeprefix("-").isascii() and value.removeprefix("-").isdigit() else value
    return None


def legacy_unit_chat() -> int | str | None:
    """The installed legacy unit sets --chat instead of config.json."""
    try:
        lines = LEGACY_UNIT.read_text(encoding="utf-8").splitlines()
        for line in lines:
            if line.strip().startswith("ExecStart="):
                args = shlex.split(line.split("=", 1)[1])
                for i, arg in enumerate(args):
                    if arg == "--chat" and i + 1 < len(args):
                        return parse_chat(args[i + 1])
                    if arg.startswith("--chat="):
                        return parse_chat(arg.split("=", 1)[1])
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ValueError("не удалось проверить канал legacy-сервиса") from None
    return None


def select_chat(cfg: dict, requested: str | None) -> int | str:
    configured = parse_chat(cfg.get("chat_id"))
    chat = parse_chat(requested) if requested is not None else configured
    if chat is None:
        raise ValueError("не указан канал: chat_id или --chat")
    if lib.station_name() != "mix":
        if not isinstance(configured, int) or configured >= utils.MAX_CHANNEL_ID:
            raise ValueError("для этой станции укажите числовой chat_id канала в её config.json")
        if chat != configured:
            raise ValueError("--chat должен совпадать с chat_id станции")
    return chat


async def resolve_station_peer(app: Client, chat_id: int | str):
    peer = await app.resolve_peer(chat_id)
    if not isinstance(peer, InputPeerChannel):
        raise ValueError("цель эфира должна быть каналом или супергруппой Telegram")
    station = lib.station_name()
    for other in lib.STATIONS:
        if other == station:
            continue
        other_config = parse_chat(lib.chat_id(other))
        targets = [other_config] if other_config is not None else []
        if other == "mix":
            unit_chat = legacy_unit_chat()
            if unit_chat is not None and unit_chat not in targets:
                targets.append(unit_chat)
        for target in targets:
            if isinstance(target, str):
                other_peer = await app.resolve_peer(target)
                if not isinstance(other_peer, InputPeerChannel):
                    raise ValueError("не удалось проверить канал другой станции")
                target = utils.MAX_CHANNEL_ID - other_peer.channel_id
            if utils.get_channel_id(target) == peer.channel_id:
                raise ValueError("канал уже назначен другой станции")
    return peer


def resolve_api(cfg: dict) -> tuple[int, str]:
    if cfg.get("api_id") and cfg.get("api_hash"):
        return int(cfg["api_id"]), str(cfg["api_hash"])
    meta = Path(cfg["session_dir"]) / f"{cfg['session_name']}.json"
    if meta.exists():
        data = json.loads(meta.read_text(encoding="utf-8"))
        api_id = data.get("app_id") or data.get("api_id")
        api_hash = data.get("app_hash") or data.get("api_hash")
        if api_id and api_hash:
            return int(api_id), str(api_hash)
    raise SystemExit("нет api_id/api_hash")


def make_client(cfg: dict) -> Client:
    if lib.station_name() != "mix":
        session = Path(cfg["session_dir"]) / f"{cfg['session_name']}.session"
        with lib.use_station("mix"):
            legacy = load_config()
        legacy_session = Path(legacy["session_dir"]) / f"{legacy['session_name']}.session"
        if (session.resolve() != session or not session.is_file() or
                session.stat().st_nlink != 1 or session == legacy_session.resolve()):
            raise ValueError("нужна отдельная заранее авторизованная .session для этой станции")
    api_id, api_hash = resolve_api(cfg)
    return Client(
        name=cfg["session_name"],
        workdir=cfg["session_dir"],
        api_id=api_id,
        api_hash=api_hash,
        no_updates=True,
        skip_updates=True,
        sleep_threshold=60,
    )


async def get_or_create_call(app: Client, peer, rtmp: bool) -> object:
    """Reuse a live RTMP call; never end a video chat opened by someone else."""
    ch_full = await app.invoke(GetFullChannel(channel=peer))
    call = getattr(ch_full.full_chat, "call", None)
    if call is not None:
        details = await app.invoke(GetGroupCall(call=call, limit=1))
        if not getattr(details.call, "rtmp_stream", False) or getattr(details.call, "schedule_date", None):
            raise ValueError("в группе уже открыт другой видеочат; радио его не прерывает")
        log.info("подключаюсь к текущему RTMP-эфиру")
        return call

    log.info("создаю новый звонок (rtmp_stream=%s)", rtmp)
    await app.invoke(
        CreateGroupCall(peer=peer, random_id=random_id(), rtmp_stream=rtmp)
    )
    ch_full = await app.invoke(GetFullChannel(channel=peer))
    call = getattr(ch_full.full_chat, "call", None)
    if call is None:
        raise SystemExit("не удалось создать звонок в канале")
    return call


async def watch_call(app: Client, peer, call, lost: asyncio.Event) -> None:
    """Two successful checks must agree before asking systemd to recreate a call."""
    misses = 0
    while True:
        await asyncio.sleep(CALL_CHECK_INTERVAL)
        try:
            full = await asyncio.wait_for(app.invoke(GetFullChannel(channel=peer)), timeout=8)
        except Exception as exc:
            misses = 0
            log.warning("не удалось проверить видеочат: %s", type(exc).__name__)
            continue
        current = getattr(full.full_chat, "call", None)
        misses = misses + 1 if getattr(current, "id", None) != call.id else 0
        if misses >= 2:
            log.warning("видеочат завершён или сменился; перезапускаю эфир")
            lost.set()
            return


async def serve_with_watchdog(app, peer, call, url, key, stop: asyncio.Event) -> int:
    lost = asyncio.Event()
    watcher = asyncio.create_task(watch_call(app, peer, call, lost))
    try:
        result = await player.serve(url, key, lambda: stop.is_set() or lost.is_set())
        return 1 if lost.is_set() and not stop.is_set() else result
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


def random_id() -> int:
    """random_id в Telegram — знаковое 32-битное целое."""
    return int.from_bytes(os.urandom(4), "big", signed=True)


async def cmd_url(app: Client, peer, revoke: bool = False) -> tuple[str, str]:
    res = await app.invoke(
        GetGroupCallStreamRtmpUrl(peer=peer, revoke=revoke)
    )
    return res.url, res.key


async def main_async(args, cfg: dict) -> int:
    chat_id = select_chat(cfg, args.chat)
    app = make_client(cfg)
    # Authorization is performed separately; services must not wait for stdin.
    if not await app.connect():
        await app.disconnect()
        raise ValueError("сессия станции не авторизована")
    try:
        peer = await resolve_station_peer(app, chat_id)

        if args.stop:
            full = await app.invoke(GetFullChannel(channel=peer))
            call = getattr(full.full_chat, "call", None)
            if call is None:
                log.info("звонка нет — нечего останавливать")
                return 0
            await app.invoke(DiscardGroupCall(call=call))
            log.info("стрим остановлен")
            return 0

        if args.url:
            await cmd_url(app, peer, revoke=False)
            print("RTMP доступен")
            return 0

        # --- поднять эфир ---
        first = Path(args.track).expanduser().resolve() if getattr(args, "track", None) else None
        if first is not None and not first.is_file():
            raise SystemExit(f"нет такого файла: {first}")
        if first is not None:
            lib.play_now([lib.rel(first)])

        if lib.cover_path() is None:
            log.info("обложки нет — идёт чёрный экран")

        call = await get_or_create_call(app, peer, rtmp=True)
        url, key = await cmd_url(app, peer, revoke=False)
        stop = asyncio.Event()

        def on_term(*_a):
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, on_term)
            except ValueError:
                pass

        # The player selects the initial track; do not refill a cleared/pause state here.
        log.info("запускаю эфир из очереди (AAC %s)", player.audio_bitrate())
        return await serve_with_watchdog(app, peer, call, url, key, stop)
    finally:
        await app.disconnect()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="RTMP-радио в канале Telegram")
    p.add_argument("--station", choices=lib.STATIONS, help="станция (по умолчанию RADIO_STATION или mix)")
    p.add_argument("--chat", help="канал: @username или -100...")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--start", action="store_true", help="поднять эфир (по умолчанию)")
    action.add_argument("--url", action="store_true", help="проверить доступ к RTMP, не показывая ключ")
    action.add_argument("--stop", action="store_true", help="остановить стрим")
    p.add_argument("--track", help="трек, поставить первым в эфире")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        station = lib.station_name(args.station)
    except ValueError as exc:
        parser.error(str(exc))
    setup_logging(args.verbose)
    if not (args.stop or args.url) and not shutil.which("ffmpeg"):
        log.error("ffmpeg не найден")
        return 1
    with lib.use_station(station):
        try:
            cfg = load_config()
            select_chat(cfg, args.chat)
        except (ValueError, TypeError, OSError):
            log.error("некорректная конфигурация станции %s (проверьте chat_id и пути сессии)", station)
            return 1
        try:
            return asyncio.run(main_async(args, cfg))
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            # Raw Telegram/ffmpeg exceptions may contain sensitive values.
            log.error("ошибка эфира станции %s: %s", station, type(exc).__name__)
            return 1


if __name__ == "__main__":
    sys.exit(main())
