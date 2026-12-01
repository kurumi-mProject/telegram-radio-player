<div align="center">

<img src="docs/banner.svg" alt="Telegram Radio Player" width="100%">

**A standalone music broadcaster for Telegram channels and supergroups.**

[English](README.md) · [Русский](docs/README.ru.md) · [日本語](docs/README.ja.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-65e6b8.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-8da7ff.svg)](requirements.txt)
[![Platform: Linux](https://img.shields.io/badge/Platform-Linux-303d60.svg)](#quick-start)

</div>

No bot, admin panel, or OBS required. An authorized Telegram account opens or reuses an RTMP live stream, and FFmpeg publishes the audio and cover art.

| Feature | What you get |
| --- | --- |
| Sources | Local files, supported YouTube and Archive.org links, and explicitly configured HTTPS streams |
| Queue | Playlists, multiple YouTube channels, and sequential, alternating, or random playback |
| Transitions | Bounded in-memory buffering; prepare the next selection before fading out the current track |
| Output | AAC-LC stereo and a 720p/15 FPS H.264 cover, encoded once and copied during the broadcast |

## Quick start

Requires Linux, Python 3.11+, FFmpeg with `libx264`, and FFprobe. For YouTube, install a Node.js version supported by your yt-dlp release.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p music
install -m 600 config.example.json config.json
```

1. Fill in `api_id`, `api_hash` from [my.telegram.org](https://my.telegram.org/), and `chat_id` (`-100…` or `@username` for the default `mix` profile). The account needs permission to manage live streams in that chat.
2. Run `.venv/bin/python login.py` to authorize the account. Keep `config.json` and all Telegram session files private.
3. Add audio files to `music/`, or queue an authorized URL. Optionally add `cover.png`; without artwork, the video is black.

```sh
.venv/bin/python radio_cli.py queue -- 'https://www.youtube.com/watch?v=VIDEO_ID'
.venv/bin/python rtmp_radio.py --url
.venv/bin/python rtmp_radio.py --start
```

`--url` checks access without printing the RTMP key. `Ctrl+C` stops sending without closing the live chat. Use `--stop` only to end your own live chat. Never publish a live FFmpeg argument list: the RTMP destination contains the stream key.

## On-air controls

```sh
.venv/bin/python radio_cli.py status
.venv/bin/python radio_cli.py previous
.venv/bin/python radio_cli.py next
.venv/bin/python radio_cli.py channel -- @channel_name
.venv/bin/python radio_cli.py channel-mode alternate
```

Profiles `gaming` and `world` use `stations/<profile>/config.json`, separate numeric chat IDs, and separate sessions. Add `--station <profile>` before the CLI command. For unattended operation, see the [systemd template](systemd/telegram-radio-player%40.service).

Remote playback uses a bounded buffer rather than saving the whole audio file. Providers can still deny access, and Telegram controls playback on the listener's device. Only rebroadcast content you have permission to use.

## Tests

```sh
.venv/bin/python -m unittest discover -q
```

Tests do not open a real Telegram broadcast.

## License and credit

Released under the [MIT License](LICENSE). If you build on this project, a mention of **kurumi** is appreciated but entirely optional. The MIT notice still applies when redistributing the code.
