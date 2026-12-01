import asyncio
import os
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import player
import radio_lib as lib


TRACK = "https://www.youtube.com/watch?v=abcdefghijk"
NEXT = "https://www.youtube.com/watch?v=lmnopqrstuv"
LEVEL = 12000


def pcm(frames, level=LEVEL):
    return struct.pack("<hh", level, -level) * frames


def levels(payload):
    pairs = list(struct.iter_unpack("<hh", payload))
    assert all(left == -right for left, right in pairs)
    return [left for left, _ in pairs]


def decoder(frames=0, *, eof=False):
    # Drive the production buffer and EOF code without real-time subprocesses.
    dec = player.Decoder.__new__(player.Decoder)
    dec.lock = threading.Condition()
    dec.buf = bytearray(pcm(frames))
    dec.audio_bytes = len(dec.buf)
    dec.last_data = time.monotonic()
    dec.eof = eof
    dec.stream = True
    dec.error = ""
    dec.proc = Mock()
    dec.proc.poll.return_value = 0 if eof else None
    dec.close = Mock()
    return dec


class OutputCommandTests(unittest.TestCase):
    def test_rtmp_music_uses_high_bitrate_aac_lc_stereo(self):
        for station, bitrate in (("gaming", "320k"), ("world", "256k"), ("mix", "256k")):
            with self.subTest(station=station), lib.use_station(station):
                cmd = player.build_ffmpeg_cmd("rtmp://example.org", "", Path("cover.mp4"))
                options = dict(zip(cmd, cmd[1:]))
                for flag, value in {"-c:a": "aac", "-profile:a": "aac_low", "-b:a": bitrate,
                                    "-ac": "2", "-ar": "44100", "-c:v": "copy"}.items():
                    self.assertEqual(options[flag], value)

    def test_rtmp_cover_has_no_second_realtime_throttle(self):
        cmd = player.build_ffmpeg_cmd("rtmp://example.org", "", Path("cover.mp4"))
        self.assertNotIn("-re", cmd)
        self.assertNotIn("-readrate", cmd)
        self.assertEqual(cmd[cmd.index("-stream_loop") + 1], "-1")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")


class FadeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RADIO_STATION": "gaming"}))
        for name, value in {"BASE": root, "STATE_PATH": root / "radio_state.json",
                            "LOCK_PATH": root / ".radio_state.lock",
                            "CONFIG_PATH": root / "config.json"}.items():
            self.enterContext(patch.object(lib, name, value))
        lib.update(lambda st: st.update(current=TRACK, started_at=time.time(), queue=[NEXT],
                                        source={"type": "manual"}))
        self.playback = player.Playback()
        self.addCleanup(self.playback.close)

    def frames(self, count):
        return levels(b"".join(self.playback.frame() for _ in range(count)))

    def test_cached_state_reloads_after_atomic_write(self):
        with patch.object(lib, 'load', wraps=lib.load) as load:
            self.assertFalse(self.playback.state()['paused'])
            self.assertFalse(self.playback.state()['paused'])
            self.assertEqual(load.call_count, 1)
            lib.command('pause')
            self.assertTrue(self.playback.state()['paused'])
            self.assertEqual(load.call_count, 2)

    def test_online_preroll_resumes_after_buffer_fills(self):
        dec = decoder(player.CHUNK)
        dec.buffering = True
        self.assertFalse(dec.playback_ready())
        dec.buf.extend(bytes(player.ONLINE_PREROLL + player.TAIL_BYTES))
        self.assertTrue(dec.playback_ready())
        self.assertFalse(dec.buffering)

    def test_gaming_audio_continues_for_six_seconds_without_source_input(self):
        dec = decoder(player.ONLINE_PREROLL // player.BYTES_PER_FRAME + player.FADE_OUT_FRAMES)
        dec.buffering = True
        with patch.object(player, "open_track", return_value=dec):
            for _ in range(600):
                self.assertNotEqual(self.playback.frame(), player.SILENCE)
        self.assertFalse(dec.buffering)

    def test_world_buffer_covers_six_seconds_without_input(self):
        dec = decoder(player.WORLD_PREROLL // player.BYTES_PER_FRAME + player.FADE_OUT_FRAMES)
        dec.buffering = True
        dec.preroll = player.WORLD_PREROLL
        self.assertTrue(dec.playback_ready())
        for _ in range(600):
            self.assertEqual(len(dec.take(len(player.SILENCE), fade_out=True)), len(player.SILENCE))

    def test_partially_filled_buffer_does_not_hide_stall(self):
        dec = decoder(player.SAMPLE_RATE)
        dec.buffering = True
        dec.last_data -= player.STALL_TIMEOUT + 1
        self.assertFalse(dec.playback_ready())
        self.assertEqual(dec.result(fade_out=True), 'таймаут ожидания аудио')

    def test_unknown_duration_fades_on_eof_before_process_exits(self):
        head_frames = 5 * player.CHUNK
        dec = decoder(head_frames + player.FADE_OUT_FRAMES)
        with patch.object(player, "open_track", return_value=dec):
            head = self.frames(5)
            self.assertEqual(head[0], 0)
            self.assertEqual(head, sorted(head))
            self.assertEqual(head[player.FADE_IN_FRAMES - 1:], [LEVEL] * (player.CHUNK + 1))
            self.assertEqual(len(dec.buf), player.TAIL_BYTES)
            dec.eof = True
            tail = self.frames(8)
            self.assertEqual(tail[0], LEVEL)
            self.assertEqual(tail[-1], 0)
            self.assertEqual(tail, sorted(tail, reverse=True))
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(lib.load()["current"], TRACK)
            dec.proc.poll.return_value = 0
            self.assertEqual(self.playback.frame(), player.SILENCE)
        self.assertEqual(lib.load()["current"], NEXT)
        dec.close.assert_called_once_with()

    def test_short_eof_tail_and_padding(self):
        dec = decoder(101, eof=True)
        with patch.object(player, "open_track", return_value=dec):
            data = self.frames(1)
            self.assertEqual(data[0], 0)
            self.assertGreater(data[50], 0)
            self.assertEqual(data[100:], [0] * (player.CHUNK - 100))
            self.assertEqual(self.playback.frame(), player.SILENCE)
        self.assertEqual(lib.load()["current"], NEXT)

    def test_next_decoder_is_prepared_while_current_is_playing(self):
        self.playback.prefetch = True
        old = decoder(14 * player.CHUNK, eof=True)
        next_decoder = decoder(20 * player.CHUNK, eof=True)
        opening, release = threading.Event(), threading.Event()
        stations = []

        def open_track(name, state, *, restart=False):
            if name == TRACK:
                return old
            stations.append(lib.station_name())
            opening.set()
            release.wait(3)
            return next_decoder

        self.addCleanup(release.set)
        with lib.use_station('gaming'), patch.dict(os.environ, RADIO_STATION='world'), \
             patch.object(player, "open_track", side_effect=open_track) as start:
            self.frames(5)
            self.assertTrue(opening.wait(1))
            self.assertEqual(stations, ['gaming'])
            self.assertEqual(lib.load()["current"], TRACK)
            self.assertEqual(start.call_args.args[0], NEXT)
            self.assertTrue(start.call_args.kwargs["restart"])
            for _ in range(9):
                self.assertNotEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(self.playback.frame(), player.SILENCE)  # pending selected open
            release.set()
            self.assertTrue(self.playback._upcoming.ready.wait(1))
            incoming = self.frames(1)
            self.assertGreater(incoming[-1], 0)
            self.assertEqual(start.call_count, 2)
        self.assertEqual(lib.load()["current"], NEXT)
        old.close.assert_called_once_with()

    def test_clear_discards_prepared_decoder(self):
        self.playback.prefetch = True
        old = decoder(20 * player.CHUNK)
        prepared = decoder(20 * player.CHUNK)
        fresh = decoder(20 * player.CHUNK, eof=True)
        with patch.object(player, "open_track", side_effect=[old, prepared, fresh]) as start:
            self.frames(5)
            job = self.playback._upcoming
            self.assertTrue(job.ready.wait(1))
            lib.clear()
            lib.queue_stream(NEXT)
            self.assertGreater(self.frames(1)[-1], 0)
            self.assertEqual(start.call_count, 3)
        job.thread.join(1)
        prepared.close.assert_called_once_with()

    def test_clear_reselect_during_pending_open_uses_fresh_decoder(self):
        self.playback.prefetch = True
        old, stale, fresh = [decoder(30 * player.CHUNK) for _ in range(3)]
        opening, release = threading.Event(), threading.Event()

        def open_track(name, state, *, restart=False):
            if restart:
                opening.set()
                release.wait(3)
                return stale
            return old if name == TRACK else fresh

        self.addCleanup(release.set)
        with patch.object(player, 'open_track', side_effect=open_track):
            self.frames(5)
            self.assertTrue(opening.wait(1))
            job = self.playback._upcoming
            lib.clear()
            lib.queue_stream(NEXT)
            self.assertNotEqual(self.playback.frame(), player.SILENCE)
            self.assertIs(self.playback.dec, fresh)
            self.assertFalse(job.ready.is_set())
            release.set()
            job.thread.join(1)
            self.assertFalse(job.thread.is_alive())
            self.assertNotEqual(self.playback.frame(), player.SILENCE)
            self.assertIs(self.playback.dec, fresh)
        stale.close.assert_called_once_with()

    def test_failed_prefetch_retries_only_when_selected(self):
        self.playback.prefetch = True
        old, fresh = decoder(12 * player.CHUNK, eof=True), decoder(20 * player.CHUNK)
        with patch.object(player, 'open_track', side_effect=[old, OSError(), fresh]) as start:
            self.frames(5)
            self.assertTrue(self.playback._upcoming.ready.wait(1))
            self.frames(7)
            self.assertEqual(start.call_count, 2)
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertNotEqual(self.playback.frame(), player.SILENCE)
            self.assertIs(self.playback.dec, fresh)
            self.assertEqual(start.call_count, 3)

    def test_queue_churn_during_speculative_disposal_keeps_playing(self):
        self.playback.prefetch = True
        old, stale = decoder(80 * player.CHUNK), decoder()
        closing, release = threading.Event(), threading.Event()

        def slow_close():
            closing.set()
            release.wait(3)

        stale.close.side_effect = slow_close
        self.addCleanup(release.set)
        with patch.object(player, 'open_track', side_effect=[old, stale]) as start:
            self.frames(5)
            job = self.playback._upcoming
            self.assertTrue(job.ready.wait(1))
            for head in [TRACK, NEXT] * 5:
                lib.update(lambda st: st.update(queue=[head]))
                self.assertNotEqual(self.playback.frame(), player.SILENCE)
            self.assertTrue(closing.wait(1))
            self.assertTrue(job.thread.is_alive())
            self.assertEqual(start.call_count, 2)
            release.set()
            job.thread.join(1)
        self.assertFalse(job.thread.is_alive())
        stale.close.assert_called_once_with()

    def test_shutdown_during_open_reaps_late_decoder(self):
        self.playback.prefetch = True
        old, stale = decoder(30 * player.CHUNK), decoder()
        opening, release = threading.Event(), threading.Event()

        def slow_open(name, state, *, restart=False):
            if name == TRACK:
                return old
            opening.set()
            release.wait(3)
            return stale

        self.addCleanup(release.set)
        with patch.object(player, 'open_track', side_effect=slow_open):
            self.frames(5)
            self.assertTrue(opening.wait(1))
            job = self.playback._upcoming
            self.playback.close()
            self.assertFalse(job.ready.is_set())
            release.set()
            job.thread.join(1)
        self.assertFalse(job.thread.is_alive())
        old.close.assert_called_once_with()
        stale.close.assert_called_once_with()

    def test_skip_waits_for_pcm_before_fading_current_track(self):
        self.playback.prefetch = True
        old = decoder(100 * player.CHUNK)
        new = decoder()
        new.buffering = True
        with patch.object(player, 'open_track', side_effect=[old, new]):
            self.frames(5)
            self.assertTrue(self.playback._upcoming.ready.wait(1))
            lib.command('next')
            self.assertEqual(self.frames(12), [LEVEL] * (12 * player.CHUNK))
            old.close.assert_not_called()
            with new.lock:
                new.buf.extend(pcm(player.ONLINE_PREROLL // player.BYTES_PER_FRAME + player.FADE_OUT_FRAMES))
            ticks = player.SWITCH_FADE_FRAMES // player.CHUNK
            tail = self.frames(ticks)
            self.assertEqual(tail[0], LEVEL)
            self.assertEqual(tail[-1], 0)
            incoming = self.frames(ticks)
            self.assertEqual(incoming, tail[::-1])
        self.playback.close()
        old.close.assert_called_once_with()

    def test_failed_switch_keeps_current_audio(self):
        self.playback.prefetch = True
        old = decoder(100 * player.CHUNK)
        rejected = decoder(eof=True)
        rejected.proc.poll.return_value = 1
        with patch.object(player, 'open_track', side_effect=[old, rejected]):
            self.frames(5)
            job = self.playback._upcoming
            self.assertTrue(job.ready.wait(1))
            lib.command('next')
            self.assertEqual(self.frames(3), [LEVEL] * (3 * player.CHUNK))
            self.assertEqual(lib.load()['current'], TRACK)
            self.assertIn('Не удалось подготовить', lib.load()['last_error'])
            old.close.assert_not_called()
        job.thread.join(1)
        rejected.close.assert_called_once_with()

    def test_skip_is_bounded_and_restarts_fade_in(self):
        old = decoder(20 * player.CHUNK)
        new = decoder(20 * player.CHUNK)
        with patch.object(player, "open_track", side_effect=[old, new]) as start:
            self.frames(4)
            lib.command("next")
            ticks = player.SWITCH_FADE_FRAMES // player.CHUNK
            self.assertGreater(ticks, 3)
            self.assertLessEqual(ticks, 10)
            tail = self.frames(ticks)
            self.assertEqual(lib.load()["current"], NEXT)
            self.assertEqual(tail[0], LEVEL)
            self.assertEqual(tail[-1], 0)
            self.assertEqual(tail, sorted(tail, reverse=True))
            self.assertGreater(tail[len(tail) // 4], LEVEL * 0.8)
            self.assertEqual(start.call_count, 1)
            incoming = self.frames(ticks)
            self.assertEqual(start.call_count, 2)
            self.assertEqual(incoming, tail[::-1])
        old.close.assert_called_once_with()

    def test_back_during_incoming_fade_continues_from_audible_gain(self):
        with patch.object(player, "open_track", side_effect=[decoder(24 * player.CHUNK) for _ in range(2)]):
            self.frames(4)
            lib.command("next")
            self.frames(player.SWITCH_FADE_FRAMES // player.CHUNK)
            last = self.frames(2)[-1]
            self.assertTrue(0 < last < LEVEL)
            # The fade layer sees the committed selection, not the command direction.
            lib.update(lambda st: st.update(current=TRACK, started_at=time.time()))
            back = self.frames(1)
            self.assertEqual(back[0], last)
            self.assertLess(back[-1], last)
            lib.command("pause")
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(self.playback.switch_tail, b"")

    def test_switch_near_eof_uses_only_remaining_frames(self):
        old = decoder(5 * player.CHUNK + 101, eof=True)
        new = decoder(20 * player.CHUNK)
        with patch.object(player, "open_track", side_effect=[old, new]):
            last = self.frames(5)[-1]
            lib.command("next")
            tail = self.frames(1)
            self.assertTrue(0 < tail[0] <= last)
            self.assertEqual(tail, sorted(tail, reverse=True))
            self.assertEqual(tail[100:], [0] * (player.CHUNK - 100))
            self.assertGreater(self.frames(1)[-1], 0)

    def test_clear_cancels_pending_skip_even_when_followed_by_play(self):
        # A new revision invalidates the old tail even if it selects the same target.
        old = decoder(20 * player.CHUNK)
        new = decoder(20 * player.CHUNK)
        with patch.object(player, "open_track", side_effect=[old, new]):
            self.frames(4)
            lib.command("next")
            self.assertEqual(self.frames(1)[0], LEVEL)
            lib.clear()
            lib.queue_stream(NEXT)
            self.assertEqual(self.frames(1)[0], 0)
        self.assertEqual(self.playback.switch_tail, b"")
        self.assertEqual(lib.load()["playback_revision"], 1)
        self.assertEqual(lib.load("mix")["playback_revision"], 0)

    def test_clear_during_skip_teardown_drops_entire_tail(self):
        dec = decoder(20 * player.CHUNK)
        dec.close.side_effect = lib.clear
        with patch.object(player, "open_track", return_value=dec):
            self.frames(4)
            lib.command("next")
            self.assertEqual(self.playback.frame(), player.SILENCE)
        self.assertEqual(self.playback.switch_tail, b"")
        self.assertIsNone(lib.load()["current"])

    def test_pause_is_silent_during_eof_fade_and_preserves_tail(self):
        dec = decoder(15 * player.CHUNK, eof=True)
        with patch.object(player, "open_track", return_value=dec):
            self.frames(8)
            queued = len(dec.buf)
            lib.command("pause")
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(len(dec.buf), queued)
            lib.command("play")
            resumed = self.frames(1)
            self.assertGreater(resumed[0], resumed[-1])
            self.assertGreater(resumed[-1], 0)

    def test_clean_stream_loop_fades_out_and_reopens_with_fade_in(self):
        lib.update(lambda st: st.update(stream_loop=TRACK))
        old = decoder(12 * player.CHUNK, eof=True)
        old.audio_bytes = player.BYTE_RATE * 10
        new = decoder(20 * player.CHUNK)
        with patch.object(player, "open_track", side_effect=[old, new]) as start:
            self.assertEqual(self.frames(12)[-1], 0)
            self.assertEqual(self.playback.frame(), player.SILENCE)
            self.assertEqual(lib.load()["current"], TRACK)
            self.assertEqual(lib.load()["queue"], [NEXT])
            incoming = self.frames(1)
            self.assertEqual(incoming[0], 0)
            self.assertGreater(incoming[-1], 0)
            self.assertEqual(start.call_count, 2)

    def test_stall_with_a_retained_tail_still_advances(self):
        dec = decoder(player.FADE_OUT_FRAMES)
        dec.last_data -= player.STALL_TIMEOUT + 1
        with patch.object(player, "open_track", return_value=dec), self.assertLogs("player", "WARNING"):
            self.assertEqual(self.playback.frame(), player.SILENCE)
        self.assertEqual(lib.load()["current"], NEXT)
        self.assertIn("таймаут", lib.load()["last_error"])
        dec.close.assert_called_once_with()

    def test_clear_silences_unwritten_pcm_during_output_backpressure(self):
        dec = decoder(20 * player.CHUNK)
        proc = Mock()
        proc.stdin.fileno.return_value = 3
        proc.poll.return_value = None
        writes = []

        def write(fd, payload):
            writes.append(bytes(payload))
            if len(writes) == 1:
                return player.BYTES_PER_FRAME
            if len(writes) == 2:
                raise BlockingIOError
            return len(payload)

        async def sleep(delay):
            if len(writes) == 2:
                lib.clear()

        with patch.object(player, "open_track", return_value=dec), \
             patch.object(player, "prepare_cover_video", return_value=Path("cover.mp4")), \
             patch.object(player.subprocess, "Popen", return_value=proc), \
             patch.object(player.media, "stop_process_group"), \
             patch.object(player.os, "set_blocking"), \
             patch.object(player.os, "write", side_effect=write), \
             patch.object(player, "_wait_writable", side_effect=sleep), \
             patch.object(player.asyncio, "sleep", side_effect=sleep):
            result = asyncio.run(player.serve("rtmp://example.org", "", lambda: len(writes) == 3))
        self.assertEqual(result, 0)
        self.assertNotEqual(writes[1], bytes(len(writes[1])))
        self.assertEqual(writes[2], bytes(len(player.SILENCE) - player.BYTES_PER_FRAME))


if __name__ == "__main__":
    unittest.main()
