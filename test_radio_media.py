import functools
import http.server
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

import player
import radio_lib as lib
import radio_media as media

URL = "https://www.youtube.com/watch?v=abcdefghijk"


class MediaTests(unittest.TestCase):
    def test_contract_and_argv(self):
        url = URL + "&x=$(echo);y=z"
        self.assertTrue(media.is_remote_url(url))
        for bad in (None, {}, "-o", "file:///tmp/x", "//example.org", "https://u:p@example.org/a",
                    "https://example.org:bad/a", "https://example.org/a\n", "https://[broken"):
            self.assertFalse(media.is_remote_url(bad), bad)
        with tempfile.TemporaryDirectory() as root, patch.object(media.shutil, "which", return_value="yt-dlp"):
            args = media.ytdlp_command(url, Path(root), 44100, 2)
        self.assertEqual(args[-4:], ["-o", "-", "--", url])
        self.assertIn("--ignore-config", args)
        self.assertNotIn("--exec", args)
        opts = next(arg.split() for arg in args if arg.startswith("ffmpeg_i:"))
        self.assertEqual(opts[opts.index("-reconnect_streamed") + 1], "0")
        self.assertEqual(opts[opts.index("-reconnect") + 1], "1")
        self.assertEqual(media.failure_label(b"ERROR: HTTP 403 URL?token=secret"), "HTTP 403")

    def test_decoder_stall_and_shutdown(self):
        command = [sys.executable, "-c", "import time; time.sleep(60)"]
        with patch.object(media, "ytdlp_command", return_value=command), patch.object(player, "START_TIMEOUT", 0):
            dec = player.Decoder(URL, stream=True)
            try:
                self.assertEqual(dec.result(), "таймаут ожидания аудио")
            finally:
                dec.close()
        self.assertIsNotNone(dec.proc.poll())
        self.assertTrue(all(not thread.is_alive() for thread in dec.threads))
        self.assertTrue(dec.proc.stdout.closed and dec.proc.stderr.closed)

    def test_real_ytdlp_pipe_no_track_written(self):
        repo = Path(__file__).resolve().parent
        bin_path = repo / ".venv/bin/yt-dlp"
        if not shutil.which("ffmpeg") or not os.access(bin_path, os.X_OK):
            self.skipTest("requires FFmpeg and repository yt-dlp")

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "tone.wav"
            with wave.open(str(source), "wb") as wav:
                wav.setparams((1, 2, player.SAMPLE_RATE, 0, "NONE", "not compressed"))
                wav.writeframes(b"\xf0\x01" * player.SAMPLE_RATE)
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=tmp)) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/{source.name}"
                    cmd = media.ytdlp_command(url, repo, player.SAMPLE_RATE, player.CHANNELS)
                    with subprocess.Popen(cmd, cwd=tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, start_new_session=True) as proc:
                        try:
                            pcm, stderr = proc.communicate(timeout=20)
                        finally:
                            media.stop_process_group(proc)
                finally:
                    server.shutdown()
                    thread.join()
            self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))
            self.assertEqual(len(pcm), player.BYTE_RATE)
            self.assertNotEqual(pcm[:4096], bytes(4096))
            self.assertEqual(list(root.iterdir()), [source])


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RADIO_STATION": "gaming"}))
        self.enterContext(patch.object(lib, "BASE", self.root))
        self.enterContext(patch.object(lib, "STATE_PATH", self.root / "radio_state.json"))
        self.enterContext(patch.object(lib, "LOCK_PATH", self.root / ".radio_state.lock"))
        self.enterContext(patch.object(lib, "CONFIG_PATH", self.root / "config.json"))
        self.playback = player.Playback()
        self.addCleanup(self.playback.close)

    def select(self):
        lib.update(lambda st: st.update(current=URL, started_at=time.time()))

    def test_clear_is_revision_change_and_preserves_later_work(self):
        self.select()
        dec = Mock()
        dec.take.return_value = b"\x01" * len(player.SILENCE)
        with patch.object(player, "open_track", return_value=dec):
            self.assertNotEqual(self.playback.frame(), player.SILENCE)
        lib.clear()
        lib.update(lambda st: st["queue"].append("queued-after-clear"))
        self.assertEqual(self.playback.frame(), player.SILENCE)
        dec.close.assert_called_once_with()
        self.assertIsNone(lib.load()["current"])
        self.assertEqual(lib.load()["queue"], ["queued-after-clear"])
        self.assertEqual(lib.load("mix")["playback_revision"], 0)
        self.assertTrue((self.root / "stations/gaming/radio_state.json").is_file())

    def test_clear_during_open_never_emits_stale_audio(self):
        self.select()
        dec = Mock()

        def open_and_clear(*args, **kw):
            lib.clear()
            return dec

        with patch.object(player, "open_track", side_effect=open_and_clear):
            self.assertEqual(self.playback.frame(), player.SILENCE)
        dec.close.assert_called_once_with()
        dec.take.assert_not_called()

    def test_drained_jump_cannot_resurrect_cleared_track(self):
        lib.command("jump", track=URL)
        drain = lib.take_commands

        def drain_and_clear():
            commands = drain()
            lib.clear()
            return commands

        with patch.object(lib, "take_commands", side_effect=drain_and_clear), patch.object(player, "open_track") as start:
            self.assertEqual(self.playback.frame(), player.SILENCE)
        start.assert_not_called()
        self.assertIsNone(lib.load()["current"])

    def test_two_startup_attempts_then_advances(self):
        self.select()
        decs = [Mock(), Mock()]
        for dec in decs:
            dec.take.return_value = b""
            dec.result.return_value = "HTTP 403"
            dec.audio_bytes = 0
        with patch.object(player, "open_track", side_effect=decs) as start, patch.object(player, "RETRY_DELAY", 0):
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(lib.load()["current"], URL)
            self.assertEqual(self.playback.frame(), player.SILENCE)
        self.assertEqual(start.call_count, 2)
        for dec in decs:
            dec.close.assert_called_once_with()
        self.assertIsNone(lib.load()["current"])
        self.assertIn("HTTP 403", lib.load()["last_error"])
        self.assertNotIn(URL, lib.load()["last_error"])


if __name__ == "__main__":
    unittest.main()
