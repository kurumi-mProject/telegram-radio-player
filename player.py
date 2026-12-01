#!/usr/bin/env python3
"""Непрерывный RTMP-эфир из очереди: звук из файлов и онлайн-источников, видео — готовая обложка.

ffmpeg читает сырой PCM из stdin и *не знает* о переключении треков, поэтому
смена трека не рвёт соединение с Telegram. Переход по границе кадра (10 мс)
со сглаживанием PCM. Пауза — это цифровая тишина, а не остановка
потока: эфир продолжается, зритель не переподключается.

Служебные сообщения (только для человека, читающего лог) пишутся в stderr,
а сам PCM — в stdout: поэтому в лог не попадает бинарный мусор.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import os
import subprocess
import sys
import threading
import time
from array import array
from pathlib import Path

import radio_lib as lib
import radio_media as media

log = logging.getLogger("player")

SAMPLE_RATE = 44100
CHANNELS = 2
BYTES_PER_FRAME = 4                    # s16le stereo
CHUNK = SAMPLE_RATE // 100             # 10 мс
BYTE_RATE = SAMPLE_RATE * BYTES_PER_FRAME
BITRATE = "256k"
STATION_BITRATES = {"gaming": "320k"}
COVER_FPS = 15
START_TIMEOUT = 25.0
STALL_TIMEOUT = 25.0
RETRY_DELAY = 1.0
REMOTE_ATTEMPTS = 2
FADE_IN_FRAMES = 4 * CHUNK             # 40 ms
FADE_OUT_FRAMES = 8 * CHUNK            # 80 ms
SWITCH_FADE_FRAMES = 8 * CHUNK         # at most 80 ms of already buffered PCM
TAIL_BYTES = FADE_OUT_FRAMES * BYTES_PER_FRAME
ONLINE_PREROLL = BYTE_RATE * 12         # cover a 5–6 s source interruption with headroom
WORLD_PREROLL = BYTE_RATE * 18


def _gain(position: int, span: int, smooth: bool) -> float:
    t = min(position, span) / span
    return t * t * (3 - 2 * t) if smooth else t


def _ramp(pcm: bytes, gain: int, step: int, span: int, peak: float = 1.0, *, smooth: bool = False) -> bytes:
    """Scale both channels together; manual envelopes ease at both ends."""
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    for i in range(0, len(samples), CHANNELS):
        if gain < span or peak != 1.0:
            scale = peak * _gain(gain, span, smooth)
            samples[i] = int(samples[i] * scale)
            samples[i + 1] = int(samples[i + 1] * scale)
        gain += step
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def prepare_cover_video(cover: Path | None) -> Path:
    """Бесконечно зацикливаемая обложка: H.264 кодируется один раз, в эфире copy."""
    width, height, fps = 1280, 720, COVER_FPS
    recipe = b"cover-v3-gaming-720p15-crf20"  # keep the existing Games cache key
    digest = hashlib.sha256(recipe + (cover.read_bytes() if cover else b"")).hexdigest()[:16]
    output = lib.runtime_dir() / f".rtmp-cover-{digest}.mp4"
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.is_file() and output.stat().st_size > 0:
        return output
    inputs = (["-loop", "1", "-framerate", str(fps), "-i", str(cover)] if cover else
              ["-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r={fps}"])
    quality = ["-preset", "fast", "-tune", "stillimage", "-crf", "20", "-bf", "0"]
    temp = output.with_suffix(".tmp.mp4")
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *inputs, "-an",
        "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:"
        f"out_range=tv,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1",
        "-frames:v", str(fps * 2), "-c:v", "libx264", "-threads", "1",
        "-pix_fmt", "yuv420p", "-g", str(fps * 2), "-sc_threshold", "0", *quality, str(temp),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
    temp.replace(output)
    return output


def audio_bitrate() -> str:
    return STATION_BITRATES.get(lib.station_name(), BITRATE)


def build_ffmpeg_cmd(rtmp_url: str, key: str, cover_video: Path) -> list[str]:
    """Кодируем PCM в AAC-LC, копируем готовое видео и отправляем в RTMP."""
    # serve() supplies PCM in real time; muxing interleaves the video with it.
    # A second realtime throttle (-re) on the looping cover can hold back
    # the muxer after startup and cause the audio pipe to back up.
    target = f"{rtmp_url.rstrip('/')}/{key}" if key else rtmp_url
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning",
        "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-i", "pipe:0",
        "-stream_loop", "-1", "-i", str(cover_video),
        "-map", "1:v:0", "-map", "0:a:0",
        "-c:v", "copy", "-c:a", "aac", "-profile:a", "aac_low", "-b:a", audio_bitrate(),
        "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
        "-flush_packets", "1", "-flvflags", "no_duration_filesize",
        "-f", "flv", target,
    ]


class Decoder:
    """One subprocess producing PCM with a bounded, station-specific buffer."""

    def __init__(self, path: Path | str, seek: float = 0.0, *, stream: bool = False):
        self.stream = stream
        if stream:
            cmd = media.ytdlp_command(str(path), lib.BASE, SAMPLE_RATE, CHANNELS, seek)
        else:
            cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
            if seek > 0:
                cmd += ["-ss", f"{seek:.3f}"]
            cmd += ["-protocol_whitelist", "file", "-i", str(path),
                    "-map", "0:a:0", "-vn", "-sn", "-dn", "-f", "s16le",
                    "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"]
        self.last_data = time.monotonic()
        self.audio_bytes = 0
        self.error = ""
        self.buf = bytearray()
        self.lock = threading.Condition()
        self.eof = False
        self.closed = False
        self.buffering = stream
        self.preroll = WORLD_PREROLL if stream and lib.station_name() == 'world' else ONLINE_PREROLL
        self.max_buffer = (self.preroll + BYTE_RATE * 10) if stream else BYTE_RATE * 2
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE if stream else subprocess.DEVNULL,
                                     bufsize=0, start_new_session=True)
        self.threads = [threading.Thread(target=self._pump, daemon=True)]
        if stream:
            self.threads.append(threading.Thread(target=self._read_errors, daemon=True))
        for thread in self.threads:
            thread.start()

    def _read_errors(self) -> None:
        with self.proc.stderr as errors:
            # Bound the diagnostic buffer even if a child emits a very long line.
            while chunk := errors.read(4096):
                self.error = media.failure_label(chunk)

    def _pump(self) -> None:
        try:
            with self.proc.stdout as source:
                while True:
                    with self.lock:
                        self.lock.wait_for(lambda: self.closed or len(self.buf) < self.max_buffer)
                        if self.closed:
                            return
                        count = min(BYTE_RATE // 4, self.max_buffer - len(self.buf))
                    chunk = source.read(count)
                    if not chunk:
                        return
                    with self.lock:
                        self.buf.extend(chunk)
                        self.audio_bytes += len(chunk)
                        self.last_data = time.monotonic()
        finally:
            with self.lock:
                self.eof = True

    def take(self, want_bytes: int, *, fade_out: bool = False, reserve_tail: bool = True) -> bytes:
        with self.lock:
            available = len(self.buf)
            # Retain a fixed tail in the existing buffer until PCM EOF is known,
            # independent of the source's duration or subprocess exit status.
            retained = TAIL_BYTES if fade_out and reserve_tail and not self.eof else 0
            size = min(want_bytes, max(0, available - retained))
            size -= size % BYTES_PER_FRAME
            out = bytes(self.buf[:size])
            del self.buf[:size]
            fade = fade_out and self.eof and size and available - size < TAIL_BYTES
            total_frames = self.audio_bytes // BYTES_PER_FRAME if fade else 0
            if out:
                # A pause can leave the buffer full for hours; that's not a stall.
                self.last_data = time.monotonic()
                self.lock.notify()
        if fade:
            span = max(1, min(total_frames, FADE_OUT_FRAMES) - 1)
            return _ramp(out, available // BYTES_PER_FRAME - 1, -1, span)
        return out

    def playback_ready(self) -> bool:
        with self.lock:
            if not getattr(self, 'buffering', False):
                return True
            if not self.eof and len(self.buf) < getattr(self, 'preroll', ONLINE_PREROLL) + TAIL_BYTES:
                return False
            self.buffering = False
            if self.stream and not self.eof:
                log.info("буфер онлайн-источника готов: %.1f с аудио", len(self.buf) / BYTE_RATE)
            return True

    def result(self, *, fade_out: bool = False) -> str | None:
        """Return None while running; otherwise 'done' or a fixed failure label."""
        with self.lock:
            retained = TAIL_BYTES if fade_out and not self.eof else 0
            if len(self.buf) >= retained + BYTES_PER_FRAME and (self.eof or not getattr(self, 'buffering', False)):
                return None
            if self.eof:
                code = self.proc.poll()
                if code is not None:
                    if code == 0 and self.audio_bytes >= BYTES_PER_FRAME:
                        return "done"
                    return self.error or "источник не отдал аудио"
            limit = STALL_TIMEOUT if self.audio_bytes else START_TIMEOUT
            if time.monotonic() - self.last_data > limit:
                return self.error or "таймаут ожидания аудио"
            return None

    def close(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
            self.lock.notify_all()
        media.stop_process_group(self.proc)
        for thread in self.threads:
            thread.join(timeout=0.25)


def open_track(name: str, state: dict, *, restart: bool = False) -> Decoder:
    stream = media.is_remote_url(name)
    seek = 0.0
    # A generic URL may be live; don't assume it can seek. Keep the old resume
    # behaviour for local tracks and direct Archive audio links.
    if not restart and (not stream or name.startswith("https://archive.org/download/")):
        if state.get("started_at"):
            seek = max(0.0, time.time() - float(state["started_at"]))
    path = name if stream else lib.abs_path(name)
    return Decoder(path, seek, stream=stream)


SILENCE = b"\0" * (CHUNK * BYTES_PER_FRAME)


class _Prefetch:
    """Single-use handoff. Only the worker opens/closes unclaimed decoders."""

    def __init__(self, selection: tuple, name: str, state: dict):
        self.source = selection
        self.name = name
        self.started = time.monotonic()
        self.ready = threading.Event()
        self.release = threading.Event()
        self.decoder = None
        self.thread = threading.Thread(target=contextvars.copy_context().run,
                                       args=(self._run, state), daemon=True)
        self.thread.start()

    def _run(self, state: dict) -> None:
        try:
            if not self.release.is_set() and lib.normalize([self.name]) == [self.name]:
                self.decoder = open_track(self.name, state, restart=True)
        except (OSError, ValueError):
            pass  # The foreground open retains its normal retry/error policy.
        finally:
            self.ready.set()
        self.release.wait()
        if self.decoder is not None:
            self.decoder.close()

    def claim(self) -> Decoder | None:
        # Caller has observed ready; worker cannot touch decoder until release.
        decoder, self.decoder = self.decoder, None
        self.release.set()
        return decoder


class Playback:
    """Drive both output loops from the same station-local playback state."""

    def __init__(self, dec: Decoder | None = None, *, prefetch: bool = False):
        self.dec = dec
        self.prefetch = prefetch
        self._upcoming: _Prefetch | None = None
        self._retiring: threading.Thread | None = None
        self._closing: threading.Thread | None = None
        self._selected_prefetch = False
        self.selection = self._selection(lib.load()) if dec is not None else None
        self.attempts = 0
        self.retry_at = 0.0
        self.fade_in_at = 0
        self.switch_fade_in = False
        self.switch_tail = b""
        self.can_fade_switch = False
        self._cached_state = None
        self._cached_signature = None

    def state(self) -> dict:
        signature = lib.state_signature()
        if self._cached_state is None or signature != self._cached_signature:
            self._cached_state = lib.load()
            self._cached_signature = signature
        return self._cached_state

    @staticmethod
    def _selection(state: dict) -> tuple:
        return state["playback_revision"], state.get("current"), state.get("started_at")

    def _discard_upcoming(self) -> None:
        if self._upcoming is not None:
            self._retiring = self._upcoming.thread
            self._upcoming.release.set()
            self._upcoming = None
        self._selected_prefetch = False

    def _warm_next(self, state: dict) -> None:
        """Start at most one bounded decoder; only the committed queue selects what plays."""
        queue = state.get("queue") or []
        name = queue[0] if queue and not state.get("stream_loop") else None
        if self._upcoming is not None:
            return  # _sync invalidates a changed selection or queue head.
        if name and not (self._retiring and self._retiring.is_alive()):
            self._upcoming = _Prefetch(self.selection, name, state)

    def close(self) -> None:
        self._discard_upcoming()
        self._close_current()
        if self._closing is not None:
            self._closing.join(timeout=1)

    def _close_current(self, *, background: bool = False) -> None:
        self.switch_tail = b""
        self.can_fade_switch = False
        self.fade_in_at = 0
        self.switch_fade_in = False
        dec, self.dec = self.dec, None
        if dec is not None:
            if background:
                self._closing = threading.Thread(target=dec.close, daemon=True)
                self._closing.start()
            else:
                dec.close()

    def _sync(self, state: dict, *, fade_switch: bool = False, prepared: bool = False) -> bool:
        """Reconcile selection; return whether closing a decoder may have blocked."""
        selection = self._selection(state)
        job = self._upcoming
        if selection == self.selection:
            if job and not self._selected_prefetch:
                queue = state.get('queue')
                if state.get('stream_loop') or not queue or queue[0] != job.name:
                    self._discard_upcoming()
            return False
        had_decoder = self.dec is not None
        tail = b""
        if (fade_switch and self.dec is not None and self.can_fade_switch
                and not state.get("paused") and selection[0] == self.selection[0]):
            # No waiting on the old source: only use PCM already buffered.
            tail = self.dec.take(SWITCH_FADE_FRAMES * BYTES_PER_FRAME, fade_out=True, reserve_tail=False)
            if tail:
                last = len(tail) // BYTES_PER_FRAME - 1
                peak = _gain(self.fade_in_at - 1, self._fade_in_span(), self.switch_fade_in)
                tail = _ramp(tail, last, -1, max(1, last), peak, smooth=True)
        if job is not None:
            if (job.source == self.selection and job.source[0] == selection[0]
                    and job.name == selection[1]):
                self._selected_prefetch = True
            else:
                self._discard_upcoming()
        self._close_current(background=prepared)
        self.switch_tail = tail
        self.switch_fade_in = bool(tail)
        self.selection = selection
        self.attempts = 0
        self.retry_at = 0.0
        return had_decoder

    def _fade_in_span(self) -> int:
        return (SWITCH_FADE_FRAMES if self.switch_fade_in else FADE_IN_FRAMES) - 1

    def _take_commands(self) -> dict:
        state = self.state()
        if not state.get('commands'):
            return state
        for cmd in lib.take_commands():
            revision = cmd["playback_revision"]
            action = cmd.get("action")
            if action in ("next", "previous"):
                change = lib.advance if action == "next" else lib.previous
                lib.update(change, expected_revision=revision)
                self.retry_at = 0.0
            elif action == "jump" and cmd.get("track"):
                def jump(st):
                    target = cmd["track"]
                    st.update(current=target, started_at=time.time())
                    if cmd.get("loop") and media.is_remote_url(target):
                        st["stream_loop"] = target
                    else:
                        st.pop("stream_loop", None)
                    if cmd.get("queue") is not None:
                        st["queue"] = lib.normalize(cmd["queue"])
                        st.pop("channel_pending", None)
                lib.update(jump, expected_revision=revision)
            # clear is a notification: radio_lib has already changed the state.
            # pause/play are also already reflected in state.
        return self.state()

    def _transition(self, state: dict, *, loop: bool = False, error: str | None = None) -> None:
        selection = self._selection(state)

        def mutate(st):
            # Don't overwrite a newer play_now/jump or consume its next track.
            if self._selection(st) != selection or st.get("commands") or st.get("paused"):
                return
            if error:
                st["last_error"] = error
            if loop:
                st["started_at"] = time.time()
            else:
                lib.advance(st)

        updated = lib.update(mutate, expected_revision=selection[0])
        self._sync(updated if updated is not None else lib.load())
        self.retry_at = time.monotonic() + RETRY_DELAY if updated and not updated.get("current") else 0.0

    def _prepare_switch(self, state: dict) -> bool:
        """Keep the current decoder audible until the replacement has usable PCM."""
        target = self._selection(state)
        if (not self.prefetch or self.dec is None or self.selection is None
                or target == self.selection or target[0] != self.selection[0]
                or not target[1] or state.get('paused')):
            return False
        job = self._upcoming
        if job is not None and (job.source != self.selection or job.name != target[1]):
            self._discard_upcoming()
            job = None
        if job is None:
            if not (self._retiring and self._retiring.is_alive()):
                self._upcoming = _Prefetch(self.selection, target[1], state)
            return True
        if not job.ready.is_set() and time.monotonic() - job.started < START_TIMEOUT:
            return True
        incoming = job.decoder if job.ready.is_set() else None
        if incoming is not None:
            ready = incoming.playback_ready()
            with incoming.lock:
                enough = len(incoming.buf) >= (BYTES_PER_FRAME if incoming.eof else len(SILENCE) + TAIL_BYTES)
            if ready and enough:
                return bool(self._closing and self._closing.is_alive())
            if incoming.result() is None and time.monotonic() - job.started < START_TIMEOUT:
                return True
        # Preserve the playing source on failure; a newer command wins.
        old = self.selection
        self._discard_upcoming()

        def restore(st):
            if self._selection(st) == target and not st.get('commands'):
                st.update(current=old[1], started_at=old[2],
                          last_error='Не удалось подготовить выбранный трек; продолжаю текущий.')

        lib.update(restore, expected_revision=target[0])
        return True

    def frame(self) -> bytes:
        state = self._take_commands()
        waiting_for_switch = self._prepare_switch(state)
        prepared = (not waiting_for_switch and self.prefetch and self.dec is not None
                    and self._selection(state) != self.selection
                    and self._upcoming is not None and self._upcoming.ready.is_set()
                    and self._upcoming.name == state.get('current') and not state.get('paused')
                    and self.selection[0] == state['playback_revision'])
        if not waiting_for_switch and self._sync(state, fade_switch=True, prepared=prepared):
            # Clear/pause may have landed while tearing down the old source.
            state = lib.load()
            self._sync(state)
        if state.get("paused"):
            self.switch_tail = b""
            self.can_fade_switch = False
            return SILENCE
        if self.switch_tail:
            payload, self.switch_tail = self.switch_tail[:len(SILENCE)], self.switch_tail[len(SILENCE):]
            return payload.ljust(len(SILENCE), b"\0")
        now = time.monotonic()
        if now < self.retry_at:
            return SILENCE
        name = state.get("current")
        if not name:
            self._transition(state)
            return SILENCE

        if self._selected_prefetch:
            job = self._upcoming
            if not job.ready.is_set():
                return SILENCE
            self.dec = job.claim()
            self._discard_upcoming()
            self.attempts = int(self.dec is not None)
        if self.dec is None:
            self.attempts += 1
            try:
                self.dec = open_track(name, state, restart=self.attempts > 1)
            except (OSError, ValueError) as exc:
                # MediaError has only fixed, operator-facing messages.
                reason = str(exc) if isinstance(exc, media.MediaError) else "не удалось открыть источник"
                self._failed(state, reason, retry=not isinstance(exc, media.MediaError))
                return SILENCE
            # If clear landed during process creation, don't play even a frame
            # from the new (now stale) decoder.
            state = lib.load()
            self._sync(state)
            if self.dec is None or state.get("paused"):
                return SILENCE
        ready = self.dec.playback_ready()
        payload = self.dec.take(len(SILENCE), fade_out=True) if ready else b""
        if ready and self.dec.stream and len(payload) < len(SILENCE) and not self.dec.eof:
            self.dec.buffering = True
            self.fade_in_at = 0
            log.warning("онлайн-источник не успевает отдавать аудио; пополняю буфер")
        self.can_fade_switch = len(payload) == len(SILENCE)
        if payload:
            if self.prefetch and not waiting_for_switch and self.fade_in_at >= FADE_IN_FRAMES - 1:
                self._warm_next(state)
            error = state.get("last_error")
            if error and error.startswith("Воспроизведение:"):
                lib.recover_error(error, revision=state["playback_revision"])
            span = self._fade_in_span()
            if self.fade_in_at < span:
                payload = _ramp(payload, self.fade_in_at, 1, span, smooth=self.switch_fade_in)
                self.fade_in_at += len(payload) // BYTES_PER_FRAME
        else:
            # Don't return old audio on a tick that tears down the decoder or
            # commits a queue transition: either can race with clear.
            result = self.dec.result(fade_out=True)
            if result is not None and not waiting_for_switch:
                retry = not self.dec.audio_bytes
                loop = (result == "done" and state.get("stream_loop") == name
                        and self.dec.stream and self.dec.audio_bytes >= BYTE_RATE * 10)
                self._close_current()
                if result == "done":
                    self._transition(state, loop=loop)
                else:
                    self._failed(state, result, retry=retry)
        return payload.ljust(len(SILENCE), b"\0") if payload else SILENCE

    def _failed(self, state: dict, reason: str, *, retry: bool) -> None:
        if (media.is_remote_url(state.get("current")) and retry
                and reason != "требуется вход" and self.attempts < REMOTE_ATTEMPTS):
            self.retry_at = time.monotonic() + RETRY_DELAY
            return
        log.warning("ошибка воспроизведения: %s", reason)
        self._transition(state, error=f"Воспроизведение: {reason}; продолжаю очередь.")


def write(pipe, data: bytes) -> bool:
    try:
        pipe.write(data)
        pipe.flush()
        return True
    except OSError:
        return False


def serve_forever(pipe, dec: Decoder | None) -> int:
    """Legacy synchronous PCM output."""
    with lib.use_station():
        playback = Playback(dec)
        deadline = time.monotonic()
        try:
            while write(pipe, playback.frame()):
                now = time.monotonic()
                deadline = max(deadline + CHUNK / SAMPLE_RATE, now - 0.1)
                time.sleep(max(0.0, deadline - now))
            return 1
        finally:
            playback.close()


async def _wait_writable(fd: int, timeout: float = 0.25) -> None:
    """Wake on pipe space, not a polling tick; periodically recheck stop/clear."""
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    loop.add_writer(fd, ready.set)
    try:
        await asyncio.wait_for(ready.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        loop.remove_writer(fd)


async def serve(rtmp_url: str, key: str, should_stop=None) -> int:
    """Broadcast without exposing RTMP/stream URLs in errors or blocking on stdin."""
    with lib.use_station():
        cover_video = prepare_cover_video(lib.cover_path())
        cmd = build_ffmpeg_cmd(rtmp_url, key, cover_video)
        log.info("запускаю ffmpeg (PCM -> AAC %s)", audio_bitrate())
        playback = Playback(prefetch=True)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                bufsize=0, start_new_session=True)
        started = deadline = time.monotonic()
        recovered_output = False
        try:
            fd = proc.stdin.fileno()
            os.set_blocking(fd, False)
            while should_stop is None or not should_stop():
                if proc.poll() is not None:
                    log.error("ffmpeg завершился с кодом %s", proc.returncode)
                    lib.set_error("FFmpeg: выход RTMP недоступен.")
                    return 1
                payload = memoryview(playback.frame())
                revision = playback.selection[0]
                blocked_at = time.monotonic()
                while payload:
                    try:
                        payload = payload[os.write(fd, payload):]
                    except BlockingIOError:
                        if should_stop is not None and should_stop():
                            return 0
                        if time.monotonic() - blocked_at >= STALL_TIMEOUT:
                            lib.set_error("FFmpeg: таймаут выхода RTMP.")
                            return 1
                        await _wait_writable(fd)
                        # A clear must also invalidate audio waiting on a full
                        # pipe. Keep the remaining byte count for PCM alignment.
                        if payload.obj is not SILENCE:
                            state = playback.state()
                            if state["playback_revision"] != revision or state.get("paused"):
                                payload = memoryview(SILENCE)[-len(payload):]
                    except BrokenPipeError:
                        lib.set_error("FFmpeg: выход RTMP недоступен.")
                        return 1
                now = time.monotonic()
                if not recovered_output and now >= started + 5:
                    error = lib.load().get("last_error")
                    if error and error.startswith("FFmpeg:"):
                        lib.recover_error(error)
                    recovered_output = True
                deadline = max(deadline + CHUNK / SAMPLE_RATE, now - 0.1)
                await asyncio.sleep(max(0.0, deadline - now))
        finally:
            try:
                playback.close()
            finally:
                proc.stdin.close()
                media.stop_process_group(proc)
    return 0
