import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import radio_cli
import radio_lib as lib


class StationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            lib, BASE=self.root, CONFIG_PATH=self.root / "config.json",
            STATE_PATH=self.root / "radio_state.json", LOCK_PATH=self.root / ".radio_state.lock",
            DURATION_PATH=self.root / "radio_durations.json",
        ))
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("RADIO_STATION", None)
        (self.root / "config.json").write_text(json.dumps({"music_dir": "collection"}))
        (self.root / "collection").mkdir()
        self.track = "collection/test.mp3"
        (self.root / self.track).write_bytes(b"test fixture")

    def test_legacy_default_env_and_explicit_selection(self):
        lib.STATE_PATH.write_text(json.dumps({"version": 10, "playlists": {"legacy": []}}))
        before = lib.STATE_PATH.read_bytes()
        self.assertEqual(lib.station_name(), "mix")
        self.assertEqual(lib.load()["playlists"], {"legacy": []})
        self.assertEqual(lib.load()["playback_revision"], 0)
        os.environ["RADIO_STATION"] = "world"
        self.assertEqual(lib.load()["playlists"], {})
        self.assertFalse((self.root / "stations").exists())
        lib.playlist_create("world-only")
        with lib.use_station("gaming"):
            lib.playlist_create("gaming-only")
            self.assertEqual(lib.library(), [self.root / self.track])
        self.assertEqual(lib.load()["playlists"], {"world-only": []})
        self.assertEqual(lib.load("gaming")["playlists"], {"gaming-only": []})
        self.assertEqual(lib.STATE_PATH.read_bytes(), before)
        self.assertFalse(lib.LOCK_PATH.exists())
        for station in ("world", "gaming"):
            self.assertTrue((lib.runtime_dir(station) / lib.LOCK_PATH.name).is_file())
        os.environ["RADIO_STATION"] = "../mix"
        with self.assertRaises(ValueError):
            lib.load()

    def test_config_cover_and_duration_cache_are_station_specific(self):
        for station in ("world", "gaming"):
            base = lib.runtime_dir(station)
            base.mkdir(parents=True)
            (base / "config.json").write_text(json.dumps({"cover": "profile.jpg", "music_dir": "ignored"}))
            (base / "profile.jpg").touch()
            self.assertEqual(lib.cover_path(station), base / "profile.jpg")
        with patch.object(lib, "probe_duration", side_effect=[1, 2]):
            with lib.use_station("world"):
                self.assertEqual(lib.duration(self.track), 1)
            with lib.use_station("gaming"):
                self.assertEqual(lib.duration(self.track), 2)
            with lib.use_station("world"):
                self.assertEqual(lib.duration(self.track), 1)
        self.assertFalse(lib.DURATION_PATH.exists())

    def test_previous_commands_restore_history_and_forward_order(self):
        import player
        a, b, c, d = [f"https://www.youtube.com/watch?v={ch * 11}" for ch in "abcd"]
        with lib.use_station("gaming"):
            lib.update(lambda s: s.update(current=c, started_at=100, paused=True,
                                         history=[a, b, 'missing.mp3'], queue=[d], stream_loop=c))
            playback = player.Playback()
            for action, target, queue in (("previous", b, [c, d]), ("previous", a, [b, c, d]),
                                          ("previous", a, [b, c, d]), ("next", b, [c, d]),
                                          ("next", c, [d])):
                lib.command(action)
                state = playback._take_commands()
                self.assertEqual((state['current'], state['queue']), (target, queue))
                self.assertTrue(state['paused'])
                self.assertNotIn('stream_loop', state)
            self.assertIsNone(lib.load('world')['current'])

    def test_clear_is_atomic_and_invalidates_already_drained_actions(self):
        with lib.use_station("world"):
            lib.playlist_create("saved")
            lib.play_now([self.track])
            lib.enqueue([self.track])
            lib.update(lambda state: state.update(stream_loop=self.track))
            (stale,) = lib.take_commands()
            lib.command("next")
            before = lib.load()
            clear = lib.command("clear")
            state = lib.load()
            self.assertEqual(state["version"], before["version"] + 1)
            self.assertEqual(state["playback_revision"], stale["playback_revision"] + 1)
            self.assertEqual(state["commands"], [clear])
            self.assertEqual(state["queue"], [])
            self.assertIsNone(state["current"])
            self.assertIsNone(state["started_at"])
            self.assertNotIn("stream_loop", state)
            self.assertTrue(state["paused"])
            self.assertEqual(state["playlists"], {"saved": []})
            self.assertIsNone(lib.update(lambda st: st.update(current=self.track),
                                          expected_revision=stale["playback_revision"]))
            lib.play_now([self.track])
            first, second = lib.take_commands()
            self.assertEqual((first["action"], second["action"]), ("clear", "jump"))
            self.assertEqual(first["playback_revision"], second["playback_revision"])
            self.assertFalse(lib.load()["paused"])
            self.assertEqual(lib.load()["current"], self.track)
        self.assertEqual(lib.load("mix"), lib.default_state())

    def test_status_is_read_only_and_cli_flag_overrides_env(self):
        os.environ["RADIO_STATION"] = "world"
        out = io.StringIO()
        with patch.object(sys, "argv", ["radio_cli.py", "--station", "gaming", "status", "--json"]):
            with contextlib.redirect_stdout(out):
                self.assertEqual(radio_cli.main(), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["station"], "gaming")
        self.assertEqual(data["library"], 1)
        self.assertFalse((self.root / "stations").exists())
        lib.play_now([self.track])
        with patch.object(lib, "probe_duration", return_value=10):
            self.assertEqual(lib.status("world")["duration"], 10)
        self.assertFalse((lib.runtime_dir("world") / lib.DURATION_PATH.name).exists())

    def test_redacts_legacy_rtmp_errors_from_status(self):
        lib.STATE_PATH.write_text(json.dumps({"last_error": "error rtmps://test.invalid/app/fake-key"}))
        self.assertNotIn("fake-key", lib.status()["last_error"])


try:
    import rtmp_radio as rtmp
except ModuleNotFoundError as exc:
    if exc.name != "pyrogram":
        raise
    rtmp = None


@unittest.skipUnless(rtmp is not None, "Pyrogram is required for RTMP tests; use .venv/bin/python")
class TelegramTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(lib, BASE=self.root, CONFIG_PATH=self.root / "config.json"))
        self.enterContext(patch.object(rtmp, "LEGACY_UNIT", self.root / "legacy.service"))
        self.legacy_id = -1000000000001
        self.world_id = -1000000000002
        self.enterContext(lib.use_station("world"))
        lib.runtime_dir().mkdir(parents=True)
        lib.config_path().write_text(json.dumps({"chat_id": self.world_id}))

    def test_fresh_profiles_do_not_reuse_mix_session_or_chat(self):
        cfg = rtmp.load_config()
        self.assertEqual(Path(cfg["session_dir"]), lib.runtime_dir() / "sessions")
        with self.assertRaisesRegex(ValueError, "совпадать"):
            rtmp.select_chat(cfg, str(self.legacy_id))
        with self.assertRaisesRegex(ValueError, "авторизованная"):
            rtmp.make_client(cfg)
        lib.config_path().write_text(json.dumps({"chat_id": self.world_id, "session_dir": str(self.root)}))
        with self.assertRaisesRegex(ValueError, "внутри"):
            rtmp.load_config()
        with lib.use_station("mix"):
            self.assertEqual(rtmp.select_chat(rtmp.load_config(), str(self.legacy_id)), self.legacy_id)

    def test_detects_duplicate_with_legacy_unit_using_canonical_peer(self):
        rtmp.LEGACY_UNIT.write_text(f"[Service]\nExecStart=/bin/python rtmp_radio.py --chat={self.legacy_id}\n")
        peer = rtmp.InputPeerChannel(channel_id=rtmp.utils.get_channel_id(self.legacy_id), access_hash=0)
        app = AsyncMock()
        app.resolve_peer.return_value = peer
        with self.assertRaisesRegex(ValueError, "другой станции"):
            asyncio.run(rtmp.resolve_station_peer(app, self.world_id))
        distinct = rtmp.InputPeerChannel(channel_id=rtmp.utils.get_channel_id(self.world_id), access_hash=0)
        app.resolve_peer.return_value = distinct
        self.assertIs(asyncio.run(rtmp.resolve_station_peer(app, self.world_id)), distinct)

    def test_watchdog_requires_two_successful_missing_call_checks(self):
        from types import SimpleNamespace as NS

        async def check():
            call = NS(id=42)
            online = NS(full_chat=NS(call=call))
            offline = NS(full_chat=NS(call=None))
            app = AsyncMock()
            app.invoke.side_effect = [offline, TimeoutError(), offline, online, offline, offline]
            lost = asyncio.Event()
            await rtmp.watch_call(app, object(), call, lost)
            self.assertTrue(lost.is_set())
            self.assertEqual(app.invoke.await_count, 6)

        with patch.object(rtmp, 'CALL_CHECK_INTERVAL', 0):
            asyncio.run(check())

    def test_watchdog_returns_failure_only_on_unexpected_call_loss(self):
        async def lost_call(app, peer, call, lost):
            lost.set()

        async def serve(url, key, should_stop):
            await asyncio.sleep(0)
            self.assertTrue(should_stop())
            return 0

        async def check():
            stop = asyncio.Event()
            self.assertEqual(await rtmp.serve_with_watchdog(None, None, None, '', '', stop), 1)
            stop.set()
            self.assertEqual(await rtmp.serve_with_watchdog(None, None, None, '', '', stop), 0)

        with patch.object(rtmp, 'watch_call', lost_call), patch.object(rtmp.player, 'serve', serve):
            asyncio.run(check())

    def test_url_check_never_prints_credentials(self):
        args = rtmp.build_parser().parse_args(["--station", "world", "--url"])
        app = AsyncMock()
        app.connect.return_value = True
        peer = rtmp.InputPeerChannel(channel_id=rtmp.utils.get_channel_id(self.world_id), access_hash=0)
        app.resolve_peer.return_value = peer
        out = io.StringIO()
        with patch.object(rtmp, "make_client", return_value=app), \
                patch.object(rtmp, "cmd_url", new_callable=AsyncMock, return_value=("rtmp://test.invalid", "fake-key")):
            with contextlib.redirect_stdout(out):
                self.assertEqual(asyncio.run(rtmp.main_async(args, rtmp.load_config())), 0)
        self.assertNotIn("fake-key", out.getvalue())
        self.assertNotIn("test.invalid", out.getvalue())
        app.disconnect.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
