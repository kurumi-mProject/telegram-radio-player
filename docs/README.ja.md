# Telegram Radio Player

[English](../README.md) · [Русский](README.ru.md) · 日本語

Telegram のチャンネルやスーパーグループで音楽を配信する、セルフホスト型の RTMP プレーヤーです。認証済みの Telegram アカウントでライブ配信を開始し、FFmpeg から音声とカバー画像を送信します。ボットや管理パネルは不要です。

- ローカル音源、YouTube、Archive.org、設定済みの HTTPS 音源に対応。
- キューとプレイリストを CLI で管理。複数の YouTube チャンネルを順番・交互・ランダムに再生できます。
- 音源はディスクに丸ごと保存せず、サイズ制限付きのメモリバッファで再生。手動切り替え時は、次の曲を準備してから現在の曲をフェードアウトします。
- AAC-LC ステレオ音声と 720p / 15 FPS の H.264 カバー画像。配信中にカバー画像を再エンコードしません。

## セットアップ

Linux、Python 3.11 以上、`libx264` 対応の FFmpeg、FFprobe が必要です。YouTube を使う場合は、yt-dlp がサポートするバージョンの Node.js も用意してください。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p music
install -m 600 config.example.json config.json
```

1. `config.json` に [my.telegram.org](https://my.telegram.org/) で取得した `api_id` と `api_hash`、配信先の `chat_id` を設定します。アカウントにはライブ配信の管理権限が必要です。
2. `.venv/bin/python login.py` で認証します。設定ファイルやセッションファイルは公開しないでください。
3. `music/` に音源を置くか、再配信が許可された URL をキューに追加します。カバー画像を付ける場合は `cover.png` を用意します。

```sh
.venv/bin/python radio_cli.py queue -- 'https://www.youtube.com/watch?v=VIDEO_ID'
.venv/bin/python rtmp_radio.py --url
.venv/bin/python rtmp_radio.py --start
```

`--url` は配信キーを表示せずに接続権限を確認します。`Ctrl+C` は送信のみ停止し、`--stop` はライブチャット自体を終了します。FFmpeg の起動引数には配信キーが含まれるため、共有しないでください。

キューは `radio_cli.py status` で確認できます。自動起動には [systemd テンプレート](../systemd/telegram-radio-player%40.service) を利用できます。使い方の詳細は [英語版](../README.md) を参照してください。

## ライセンス・クレジット

[MIT ライセンス](../LICENSE) で公開しています。派生プロジェクトなどで **kurumi** の名前を紹介してもらえたら嬉しいですが、任意です。コードを再配布する場合は MIT の著作権表示と許諾文を残してください。
