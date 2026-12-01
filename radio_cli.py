#!/usr/bin/env python3
"""CLI управления эфиром: очередь, плейлисты, библиотека, статус.

Выбор станции: --station world|gaming|mix либо RADIO_STATION (по умолчанию mix).
Панель Мирабели и ИИ-команды зовут именно эти подкоманды.

    python radio_cli.py status
    python radio_cli.py list [фильтр] [--limit 20]
    python radio_cli.py queue [a b c | --replace]
    python radio_cli.py --station world channel -- "название или ссылка YouTube"
    python radio_cli.py play "запрос" | play --track music/x.mp3
    python radio_cli.py previous | next | pause | resume | toggle | clear | shuffle
    python radio_cli.py pl list | pl show ИМЯ | pl create ИМЯ
    python radio_cli.py pl add ИМЯ "запрос" | pl play ИМЯ | pl del ИМЯ
    python radio_cli.py start | stop | restart
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import radio_lib as lib
import radio_channels as channels
import radio_track_metadata as metadata



def service(action: str) -> int:
    station = lib.station_name()
    unit = f"telegram-radio-player@{station}.service"
    proc = subprocess.run(["systemctl", action, unit], capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stderr.strip() or f"systemctl {action}: код {proc.returncode}")
        return proc.returncode
    if action in ("start", "restart"):
        # systemd запускает rtmp_radio.py, тот поднимает звонок и ffmpeg
        print("эфир запускается")
    else:
        print("эфир остановлен")
    return 0


def print_status(as_json: bool = False) -> int:
    data = lib.status()
    if as_json:
        print(json.dumps(data, ensure_ascii=False))
        return 0
    print(f"станция: {data['station']}")
    if data["current"]:
        print(f"сейчас: {data['title']}")
        print(f"  {lib.human(data['elapsed'])} / {lib.human(data['duration'])}"
              + (" (пауза)" if data["paused"] else ""))
    else:
        print("сейчас: ничего не играет")
    source = data.get("source") or {}
    print(f"источник: {source.get('type', 'библиотека')}"
          + (f" «{source['name']}»" if source.get("name") else ""))
    print(f"в библиотеке: {data['library']} трек(ов)")
    queue = data.get("queue") or []
    if queue:
        print(f"в очереди: {len(queue)} трек(ов), {lib.human(data['queue_duration'])}")
        for i, title in enumerate(data["queue_title"][:5], 1):
            print(f"  {i}. {title}")
        if len(queue) > 5:
            print(f"  … и ещё {len(queue) - 5}")
    else:
        print("очередь пуста — эфир на паузе" if data["paused"] else
              "очередь пуста — доберётся из источника автоматически")
    if data.get("playlists"):
        names = ", ".join(f"{n} ({c})" for n, c in data["playlists"].items())
        print(f"плейлисты: {names}")
    if data.get("last_error"):
        print(f"последняя ошибка: {data['last_error']}")
    return 0


def resolve(query: str, limit: int = 50) -> list[str]:
    """Запрос -> треки: точная подкоманда --track, поиск по имени или номер."""
    query = query.strip()
    if query.startswith(("http://", "https://")):
        import radio_stream
        try:
            url, _ = radio_stream.source(query)
        except (ValueError, radio_stream.music.MusicError):
            return []
        return [url]
    path = lib.abs_path(query)
    if path.is_file():
        return [lib.rel(path)]
    found = lib.search(query, limit)
    return found


def remember_titles(tracks):
    titles = metadata.collect_titles(tracks, lib.load(), lib.BASE)
    if titles:
        lib.update(lambda state: metadata.merge_titles(state, titles))


def cmd_play(args) -> int:
    tracks = []
    for raw in args.tracks or []:
        found = resolve(raw)
        if not found:
            print(f"не нашёл: {raw}")
            return 1
        tracks.extend(found)
    if not tracks:
        print("нужен запрос: play \"название\"")
        return 1
    remember_titles(tracks)
    lib.play_now(tracks)
    state = lib.load()
    print("ставлю в эфир: " + ", ".join(lib.display(t, state) for t in tracks[:5]))
    return 0


def cmd_queue(args) -> int:
    if args.replace:
        names = []
        for raw in args.tracks or []:
            names.extend(resolve(raw))
        remember_titles(names)
        def replace(state):
            state['queue'] = lib.normalize(names)
            state.pop('channel_pending', None)
        lib.update(replace)
        print(f"очередь заменена: {len(lib.normalize(names))} трек(ов)")
        return 0
    names = []
    for raw in args.tracks or []:
        found = resolve(raw)
        if not found:
            print(f"не нашёл: {raw}")
            return 1
        names.extend(found)
    if not names:
        return print_status()
    remember_titles(names)
    lib.enqueue(names)
    print(f"добавлено в очередь: {len(names)} трек(ов)")
    return 0


def cmd_channel(args) -> int:
    import radio_youtube_channel as youtube

    try:
        catalog = youtube.resolve_catalog(args.target, lib.BASE)
        lib.update(lambda state: channels.add(state, catalog))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print("не удалось записать очередь", file=sys.stderr)
        return 1
    print(f"Канал «{catalog.title or catalog.channel_id}» подключён: {len(catalog.urls)} видео YouTube")
    if catalog.truncated:
        print(f"каталог усечён: просмотрено только первых {youtube.MAX_ENTRIES} позиций")
    return 0


def cmd_list(args) -> int:
    items = lib.search(" ".join(args.query or ""), args.limit) if args.query else \
        [lib.rel(p) for p in lib.library()][:args.limit]
    if not items:
        print("ничего не найдено")
        return 1
    for i, name in enumerate(items, 1):
        print(f"{i:2}. {lib.display(name)}  ({lib.human(lib.duration(name))})")
    return 0


def cmd_playlist(args) -> int:
    action = args.action
    if action == "list":
        names = lib.load().get("playlists") or {}
        if not names:
            return print("плейлистов нет")
        for name, items in names.items():
            print(f"• {name}: {len(items)} трек(ов), {lib.human(lib.total_duration(items))}")
        return 0
    if action == "show":
        state = lib.load()
        items = (state.get("playlists") or {}).get(args.name) or []
        if not items:
            return print(f"плейлист «{args.name}» пуст или не найден")
        for i, name in enumerate(items, 1):
            print(f"{i:2}. {lib.display(name, state)}")
        return 0
    if action == "create":
        print(f"плейлист «{lib.playlist_create(args.name)}» создан")
        return 0
    if action == "del":
        deleted = lib.playlist_delete(args.name)
        print("удалён" if deleted else "плейлист не найден")
        return 0 if deleted else 1
    if action == "remove":
        if len(args.tracks) != 1:
            print("укажите точный ID трека")
            return 1
        removed = lib.playlist_remove(args.name, args.tracks[0])
        print("трек удалён" if removed else "трек не найден")
        return 0 if removed else 1
    if action == "play":
        try:
            tracks = lib.playlist_play(args.name, args.tracks[0] if args.tracks else None)
        except KeyError:
            print(f"плейлист «{args.name}» пуст или не найден")
            return 1
        print(f"играю плейлист «{args.name}»: {len(tracks)} трек(ов)")
        return 0
    if action == "add":
        names = []
        for raw in args.tracks or []:
            found = resolve(raw)
            if not found:
                print(f"не нашёл: {raw}")
                return 1
            names.extend(found)
        remember_titles(names)
        try:
            added = lib.playlist_add(args.name, names)
        except KeyError:
            print(f"плейлиста «{args.name}» нет — создай: pl create {args.name}")
            return 1
        print(f"в «{args.name}» добавлено {len(added)} трек(ов)")
        return 0
    print("неизвестное действие")
    return 1


def remove_from_queue(position: int, expected: str | None) -> int:
    def mutate(state):
        queue = state.get("queue") or []
        if not 1 <= position <= len(queue) or (expected is not None and queue[position - 1] != expected):
            raise ValueError("очередь изменилась или позиции нет")
        removed = queue.pop(position - 1)
        if removed not in queue:
            channels.forget_pending(state, removed)

    lib.update(mutate)
    print("трек убран из очереди")
    return 0


def cmd_simple(args) -> int:
    action = args.command
    if action in ("previous", "next"):
        lib.command(action)
        print("переключаю на предыдущий" if action == "previous" else "переключаю на следующий")
    elif action == "pause":
        lib.command("pause")
        print("пауза")
    elif action == "resume":
        lib.command("play")
        print("продолжаю")
    elif action == "toggle":
        paused = lib.load().get("paused")
        lib.command("play" if paused else "pause")
        print("продолжаю" if paused else "пауза")
    elif action == "clear":
        lib.clear()
        print("очередь очищена, воспроизведение остановлено")
    elif action == "shuffle":
        lib.set_shuffle(True)
        print("очередь перемешана")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Управление Telegram RTMP Radio")
    p.add_argument("--station", choices=lib.STATIONS, help="станция (по умолчанию RADIO_STATION или mix)")
    sub = p.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="что играет и что в очереди")
    status.add_argument("--json", action="store_true", help="машиночитаемый статус")
    sub.add_parser("snapshot", help="очередь и плейлисты в JSON")

    lst = sub.add_parser("list", help="библиотека или поиск")
    lst.add_argument("query", nargs="*")
    lst.add_argument("--limit", type=int, default=20)

    q = sub.add_parser("queue", help="добавить в очередь")
    q.add_argument("tracks", nargs="*")
    q.add_argument("--replace", action="store_true")
    channel = sub.add_parser("channel", help="подключить канал YouTube к станции")
    channel.add_argument("target", help="название, @handle, ссылка на канал или видео YouTube")
    sub.add_parser("channels", help="подключённые каналы в JSON")
    sub.add_parser("refresh-titles", help="дозаполнить названия текущих треков и плейлистов")
    sub.add_parser("channel-toggle", help="включить или отключить канал").add_argument("channel_id")
    sub.add_parser("channel-mode", help="режим чередования каналов").add_argument("mode", choices=channels.MODES)
    pick = sub.add_parser("queue-play", help="сыграть выбранную позицию очереди")
    pick.add_argument("position", type=int)
    pick.add_argument("--expect", required=True)
    remove = sub.add_parser("remove", help="убрать позицию из очереди")
    remove.add_argument("position", type=int)
    remove.add_argument("--expect")
    sub.add_parser("library", help="играть из общей библиотеки")

    play = sub.add_parser("play", help="играть сейчас (поиск по имени)")
    play.add_argument("tracks", nargs="*")

    for name, help_text in (("previous", "предыдущий трек"), ("next", "следующий трек"), ("pause", "пауза"),
                            ("resume", "продолжить"), ("toggle", "пауза/продолжить"),
                            ("clear", "очистить очередь"), ("shuffle", "перемешать очередь")):
        sub.add_parser(name, help=help_text)

    for name in ("start", "stop", "restart"):
        sub.add_parser(name, help=f"{name} эфира")

    pl = sub.add_parser("pl", help="плейлисты")
    pl.add_argument("action", choices=["list", "show", "create", "del", "play", "add", "remove"])
    pl.add_argument("name", nargs="?", default="")
    pl.add_argument("tracks", nargs="*")
    for command_parser in sub.choices.values():
        command_parser.add_argument("--station", choices=lib.STATIONS, default=argparse.SUPPRESS,
                                    help="станция (по умолчанию RADIO_STATION или mix)")
    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        station = lib.station_name(args.station)
    except ValueError as exc:
        parser.error(str(exc))
    with lib.use_station(station):
        try:
            return run(args)
        except ValueError as exc:
            print(str(exc))
            return 1


def run(args) -> int:
    if args.command == "status":
        return print_status(args.json)
    if args.command == "snapshot":
        state = lib.load()
        print(json.dumps({key: state[key] for key in ("queue", "playlists", "current", "source", "paused")}, ensure_ascii=False))
        return 0
    if args.command == "remove":
        return remove_from_queue(args.position, args.expect)
    if args.command == "library":
        tracks = lib.library_play()
        print("источник: общая библиотека" if tracks else "библиотека пуста")
        return 0 if tracks else 1
    if args.command == "list":
        return cmd_list(args)
    if args.command == "queue":
        return cmd_queue(args)
    if args.command == "channel":
        return cmd_channel(args)
    if args.command == "channels":
        print(json.dumps(channels.info(lib.load()), ensure_ascii=False))
        return 0
    if args.command == "refresh-titles":
        state = lib.load()
        tracks = ([state['current']] if state.get('current') else []) + state.get('queue', [])
        for playlist in state.get('playlists', {}).values():
            tracks.extend(playlist)
        titles = metadata.collect_titles(tracks, state, lib.BASE)
        if titles:
            lib.update(lambda latest: metadata.merge_titles(latest, titles))
        print(f'Добавлено названий: {len(titles)}')
        return 0
    if args.command == "channel-toggle":
        state = lib.update(lambda s: channels.toggle(s, args.channel_id))
        enabled = state['youtube_channels'][args.channel_id]['enabled']
        print('Канал включён' if enabled else 'Канал отключён')
        return 0
    if args.command == "channel-mode":
        def mode(state):
            state['channel_mode'] = args.mode
            channels.rebuild(state)
        lib.update(mode)
        print('Режим обновлён')
        return 0
    if args.command == "queue-play":
        track = lib.play_queue(args.position, args.expect)
        print('Ставлю в эфир: ' + lib.display(track, lib.load()))
        return 0
    if args.command == "play":
        return cmd_play(args)
    if args.command == "pl":
        return cmd_playlist(args)
    if args.command in ("start", "stop", "restart"):
        return service(args.command)
    return cmd_simple(args)


if __name__ == "__main__":
    sys.exit(main())
