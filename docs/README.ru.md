# Telegram Radio Player

[English](../README.md) · Русский · [日本語](README.ja.md)

Автономный RTMP-стример музыки для канала или супергруппы Telegram. Авторизованный аккаунт открывает или переиспользует прямой эфир, получает адрес публикации от Telegram и отправляет туда поток FFmpeg. Бот и админ-панель не нужны.

- Локальные записи, ссылки YouTube и Archive.org и доверенные прямые потоки. При воспроизведении по ссылке аудиофайл не записывается на диск.
- Очередь, плейлисты, несколько YouTube-каналов и режимы чередования управляются из CLI.
- Ограниченный буфер в памяти; при ручной смене трека плеер сначала готовит звук нового источника, затем делает плавный переход. Недоступный источник или сбой Telegram могут прервать музыку.
- Стерео AAC-LC и статичная H.264-обложка 720p/15 FPS. Обложка кодируется один раз, затем отправляется без перекодирования.

## Запуск

Нужны Linux, Python 3.11+, FFmpeg с `libx264`, FFprobe и Node.js для извлечения YouTube через yt-dlp.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p music
install -m 600 config.example.json config.json
```

1. В `config.json` укажите собственные `api_id` и `api_hash` с [my.telegram.org](https://my.telegram.org/) и `chat_id` целевого канала (`-100…` или `@username` для профиля `mix`). Аккаунту нужны права на управление прямыми эфирами. Если хотите обложку, положите `cover.png` в каталог проекта; без неё будет чёрный экран.
2. Авторизуйте аккаунт командой `.venv/bin/python login.py`. Это интерактивная команда; сессию Telegram и `config.json` не публикуйте.
3. Добавьте локальные аудиофайлы в `music/` или поставьте в очередь разрешённые к ретрансляции записи по ссылке. Пустой эфир может передавать тишину.

```sh
.venv/bin/python radio_cli.py queue -- https://www.youtube.com/watch?v=VIDEO_ID
.venv/bin/python rtmp_radio.py --url
.venv/bin/python rtmp_radio.py --start
```

`--url` проверяет доступ к RTMP без вывода ключа. `--start` начинает публикацию или использует уже открытый RTMP-эфир; если открыт обычный видеочат, плеер не заменяет его. `Ctrl+C` останавливает отправку, не закрывая сам видеочат. `--stop` завершает открытый видеочат в выбранном канале; используйте его только для своего эфира. Не публикуйте список аргументов процессов FFmpeg: RTMP-ключ передаётся процессу в адресе назначения.

## Управление во время эфира

```sh
.venv/bin/python radio_cli.py status
.venv/bin/python radio_cli.py previous
.venv/bin/python radio_cli.py next
.venv/bin/python radio_cli.py pause
.venv/bin/python radio_cli.py resume
.venv/bin/python radio_cli.py channel -- @channel_name
.venv/bin/python radio_cli.py channel-mode alternate
.venv/bin/python radio_cli.py channels
```

Дополнительные профили `gaming` и `world` используют `stations/<профиль>/config.json`, отдельный числовой `chat_id` и отдельную сессию. Скопируйте шаблон, задайте уникальные `session_name` и `chat_id`, затем передавайте `--station gaming` (или `world`) в `login.py`, `radio_cli.py` и `rtmp_radio.py`. Каталог музыки общий. Для прямых потоков добавьте точные доверенные HTTPS-адреса в `direct_streams` (адрес → название); не принимайте произвольные ссылки от посторонних. YouTube может ограничивать доступ независимо от плеера.

Для автозапуска приложен пример `systemd/telegram-radio-player@.service`: проверьте пути, заведите отдельного системного пользователя `radio`, предоставьте ему доступ к своему каталогу установки и авторизуйте сессию от его имени. После установки unit выберите экземпляр, например `telegram-radio-player@mix.service`.

## Проверки

```sh
.venv/bin/python -m unittest discover -q
```

Тесты используют фиктивные настройки и локальные источники; они не открывают эфир в Telegram. Используйте музыку и изображения, на которые у вас есть права.


## Лицензия и авторство

Код открыт под [лицензией MIT](../LICENSE). Если используете проект, буду рад упоминанию ника **kurumi**, но это необязательно. При распространении кода сохраняйте уведомление MIT.
