import http.client
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import music_agent as m


class SearchTests(unittest.TestCase):
    def test_archive_ranks_track_number_and_does_not_sort_by_downloads(self):
        docs = [{"identifier": "one", "title": "Chopin Nocturne Op. 9 No. 1"},
                {"identifier": "two", "title": "Nocturne Op. 9 No. 2", "creator": "Chopin"},
                {"identifier": "unrelated", "title": "Chopin interview"}]
        with patch.object(m, "_get_json", return_value={"response": {"docs": docs}}) as get:
            rows = m.search("Chopin: Nocturne Op. 9 No. 2", 2)
        self.assertEqual([r["identifier"] for r in rows], ["two", "one"])
        params = parse_qs(urlsplit(get.call_args.args[0]).query)
        self.assertNotIn("sort[]", params)
        self.assertIn('(title:"Chopin" OR creator:"Chopin")', params["q"][0])
        self.assertNotIn("Chopin:", params["q"][0])

    def test_archive_uses_bounded_broader_pass_without_returning_one_word_matches(self):
        docs = [{"identifier": "mix", "title": "Группа"},
                {"identifier": "song", "title": "Группа крови"}]
        with patch.object(m, "_get_json", side_effect=[{"response": {"docs": []}},
                                                         {"response": {"docs": docs}}]) as get:
            self.assertEqual([r["identifier"] for r in m.search("Кино — Группа крови")], ["song"])
        self.assertEqual(get.call_count, 2)

    def test_archive_bad_response_distinct_from_no_hits(self):
        with patch.object(m, "_get_json", return_value={"error": "bad query"}):
            with self.assertRaisesRegex(m.MusicError, "поиск Archive.org"):
                m.search("Nocturne")
        with patch.object(m, "_get_json", return_value={"response": {"docs": []}}):
            self.assertEqual(m.search("Nocturne"), [])

    def test_youtube_search_overfetches_filters_and_reranks(self):
        rows = [dict(id="X" * 11, title="Группа крови • Live", live_status="is_live"),
                dict(id="Y" * 11, title="Группа крови", duration=1201),
                dict(id="Z" * 11, title="Группа крови\tcover", duration=180),
                dict(id="A" * 11, title="Группа крови", channel="Кино", duration=285)]
        cmd_result = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, rows + rows)), "")
        with patch.object(m, "_yt_run", return_value=cmd_result) as run:
            found = m.yt_search("Кино — Группа крови", 1)
        self.assertEqual([r["id"] for r in found], ["A" * 11])
        self.assertEqual(run.call_args.args[0][-1], "ytsearch5:Кино — Группа крови")

    def test_youtube_preserves_provider_error_without_cookie_advice_or_urls(self):
        result = subprocess.CompletedProcess([], 1, "", "ERROR: Sign in to confirm you’re not a bot. Use --cookies here https://example.com")
        with patch.object(m, "_yt_run", return_value=result):
            with self.assertRaises(m.MusicError) as err:
                m.yt_search("Nocturne")
        self.assertIn("Sign in to confirm you’re not a bot", str(err.exception))
        self.assertNotIn("cookies", str(err.exception))
        self.assertNotIn("example.com", str(err.exception))

    def test_search_limits_allow_larger_bounded_ai_batches(self):
        docs = [{"identifier": f"item-{i}", "title": "Tune"} for i in range(100)]
        with patch.object(m, "_get_json", return_value={"response": {"docs": docs}}) as get:
            self.assertEqual(len(m.search("Tune", 10000)), 30)
        self.assertEqual(parse_qs(urlsplit(get.call_args.args[0]).query)["rows"], ["90"])
        rows = [dict(id=f"{i:011d}", title="Tune", duration=120) for i in range(60)]
        result = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, rows)), "")
        with patch.object(m, "_yt_run", return_value=result) as run:
            self.assertEqual(len(m.yt_search("Tune", 10000)), 25)
        self.assertEqual(run.call_args.args[0][-1], "ytsearch50:Tune")
        self.assertEqual(m.youtube_target("ytsearch20:Tune"), "ytsearch20:Tune")
        with self.assertRaises(m.MusicError):
            m.youtube_target("ytsearch21:Tune")


class Response(io.BytesIO):
    def __init__(self, body, length=None):
        super().__init__(body)
        self.headers = {} if length is None else {"Content-Length": str(length)}


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.music = self.root / "music"
        self.enterContext(patch.object(m.lib, "music_dir", return_value=self.music))
        self.enterContext(patch.object(m.lib, "STATE_PATH", self.root / "state.json"))
        self.enterContext(patch.object(m.lib, "LOCK_PATH", self.root / ".lock"))
        self.enterContext(patch.object(m, "LICENSES_PATH", self.root / "licenses.json"))
        self.enterContext(patch.object(m, "probe_ok", return_value=True))
        self.enterContext(patch.object(m, "MIN_FREE_BYTES", 0))
        self.enterContext(patch.object(m.time, "sleep"))

    def test_archive_retries_short_body_and_remembers_license(self):
        with patch.object(m.urllib.request, "urlopen", side_effect=[Response(b"short", 10), Response(b"music", 5)]) as get:
            path = m.download("album", "disc 1/track.mp3", max_bytes=10, license_url="https://creativecommons.org/licenses/by/4.0/")
        self.assertEqual(path.read_bytes(), b"music")
        self.assertTrue(get.call_args.args[0].full_url.endswith("album/disc%201/track.mp3"))
        self.assertEqual(sorted(p.name for p in self.music.iterdir()), ["track.mp3"])
        record = json.loads(m.LICENSES_PATH.read_text())[path.name]
        self.assertIn("creativecommons.org", record["license"])
        with patch.object(m.urllib.request, "urlopen", side_effect=AssertionError("unexpected transfer")):
            self.assertEqual(m.download("album", "disc 1/track.mp3", max_bytes=10), path)

    def test_archive_rejects_oversize_and_cleans_staging(self):
        with patch.object(m.urllib.request, "urlopen", return_value=Response(b"music")):
            with self.assertRaisesRegex(m.MusicError, "больше лимита"):
                m.download("album", "track.mp3", max_bytes=3)
        self.assertEqual(list(self.music.iterdir()), [])

    def test_archive_truncated_after_retry_never_publishes(self):
        with patch.object(m.urllib.request, "urlopen", side_effect=[Response(b"a", 2), Response(b"a", 2)]) as get:
            with self.assertRaisesRegex(m.MusicError, "IncompleteRead"):
                m.download("album", "track.mp3", max_bytes=9)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(list(self.music.iterdir()), [])
        self.assertTrue(m._transient(http.client.RemoteDisconnected()))

    def test_archive_invalid_input_never_requests(self):
        with patch.object(m.urllib.request, "urlopen", side_effect=AssertionError("unexpected transfer")):
            for identifier, name in [("..", "track.mp3"), ("album", "disc/../track.mp3"),
                                     ("album", "/track.mp3"), ("album", "track.m3u")]:
                with self.subTest(identifier=identifier, name=name), self.assertRaises(m.MusicError):
                    m.download(identifier, name)

    def test_archive_fetch_prefers_matching_track_and_skips_duplicate_derivatives(self):
        meta = {"files": [{"name": "01 Intro.mp3"},
                          {"name": "02 Fugue.flac", "title": "Fugue"},
                          {"name": "02 Fugue.mp3", "size": "unknown", "original": "02 Fugue.flac", "title": "Fugue"},
                          {"name": "03 Hidden.mp3", "private": "true"}],
                "metadata": {"licenseurl": "license"}}
        with patch.object(m, "_get_json", return_value=meta), patch.object(
                m.urllib.request, "urlopen", side_effect=lambda *a, **kw: Response(b"audio")):
            rows = m.fetch("album", 3, query="Fugue")
        self.assertEqual([r["name"] for r in rows], ["02 Fugue.mp3", "01 Intro.mp3"])
        self.assertEqual(rows[0]["license"], "license")

    def test_explicit_archive_import_limit_is_larger_but_bounded(self):
        files = [{"name": f"{i}.mp3", "original": f"{i}.mp3", "title": str(i), "license": ""}
                 for i in range(25)]
        self.music.mkdir()
        dummy = self.music / "track.mp3"
        dummy.write_bytes(b"audio")
        with patch.object(m, "item_files", return_value=files), patch.object(m, "download", return_value=dummy) as save:
            rows = m.fetch("album", wanted=1000)
        self.assertEqual(len(rows), 20)
        self.assertEqual(save.call_count, 20)

    def test_youtube_playlist_prefers_audio_preserves_partial_results_and_source(self):
        def execute(args, *_):
            self.assertIn("--yes-playlist", args)
            self.assertEqual(args[args.index("-f") + 1].split("/")[0], "bestaudio[protocol=https]")
            self.assertEqual(args[args.index("--playlist-end") + 1], "2")
            stage = Path(args[args.index("-o") + 1]).parent
            (stage / "00001-Tune [AAAAAAAAAAA].mp3").write_bytes(b"audio")
            self.assertIn("--no-simulate", args)
            self.assertEqual(args[args.index("--print") + 1], "after_move:" + m.metadata.TITLE_TEMPLATE)
            return subprocess.CompletedProcess(args, 1, json.dumps({"id": "AAAAAAAAAAA", "title": "Мелодия\n\u202e 🎵"}),
                                               "ERROR: Video unavailable")

        with patch.object(m, "yt_available", return_value=True), patch.object(m, "_yt_run", side_effect=execute):
            result = m.yt_download("https://youtube.com/playlist?list=PLabc", limit=2, max_bytes=9)
        self.assertEqual(result["errors"], ["ERROR: Video unavailable"])
        item = result["added"][0]
        self.assertEqual(item["source"], "https://www.youtube.com/watch?v=AAAAAAAAAAA")
        self.assertEqual(item["title"], "Мелодия 🎵")
        self.assertEqual(m.lib.display(item["track"], m.lib.load()), "Мелодия 🎵")
        self.assertEqual([f.name for f in self.music.iterdir()], ["Tune [AAAAAAAAAAA].mp3"])

    def test_youtube_search_download_resolves_ranked_id(self):
        with patch.object(m, "yt_available", return_value=True), patch.object(
                m, "yt_search", return_value=[{"id": "AAAAAAAAAAA"}]) as find, patch.object(
                m, "_yt_run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            with self.assertRaisesRegex(m.MusicError, "нет подходящего аудио"):
                m.yt_download("ytsearch1:A tune", limit=5, max_bytes=10)
        find.assert_called_once_with("A tune", 1)
        self.assertIn("--no-playlist", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][-1], "https://www.youtube.com/watch?v=AAAAAAAAAAA")
        self.assertEqual(list(self.music.iterdir()), [])


class StationMutationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(m.lib, "BASE", root))
        for name, path in (("STATE_PATH", "radio_state.json"), ("LOCK_PATH", ".radio_state.lock"),
                           ("CONFIG_PATH", "config.json")):
            self.enterContext(patch.object(m.lib, name, root / path))
        self.enterContext(patch.dict(os.environ, {"RADIO_STATION": "mix"}))
        self.enterContext(patch.object(m.metadata, "collect_titles", return_value={}))
        self.a, self.b = "music/A.mp3", "music/B.mp3"
        (root / "music").mkdir()
        for track in (self.a, self.b):
            (root / track).write_bytes(b"audio")

    def test_station_selection_is_explicit_with_environment_fallback(self):
        m.queue_add([self.a], station="world")
        with patch.dict(os.environ, {"RADIO_STATION": "gaming"}):
            m.queue_add([self.b])
        self.assertEqual(m.lib.load("world")["queue"], [self.a])
        self.assertEqual(m.lib.load("gaming")["queue"], [self.b])
        self.assertEqual(m.lib.load()["queue"], [])
        with self.assertRaises(ValueError):
            m.queue_add([self.a], station="../mix")

    def test_parallel_writes_keep_each_station_context_isolated(self):
        jobs = [("world", f"https://youtu.be/{i:011d}") for i in range(10)]
        jobs += [("gaming", f"https://youtu.be/{i:011d}") for i in range(10, 20)]

        def enqueue(job):
            station, link = job
            return m.enqueue_youtube(link, station=station)

        with ThreadPoolExecutor(max_workers=4) as pool:
            links = list(pool.map(enqueue, jobs))
        self.assertCountEqual(m.lib.load("world")["queue"], links[:10])
        self.assertCountEqual(m.lib.load("gaming")["queue"], links[10:])
        self.assertEqual(m.lib.load()["queue"], [])

    def test_exact_queue_removal_and_confirmed_clear_preserve_playback(self):
        with m.lib.use_station("world"):
            m.lib.update(lambda state: state.update(current=self.a, paused=True, started_at=123))
        self.assertEqual(m.queue_add([self.a, self.a, self.b, self.a], station="world"),
                         [self.a, self.b, self.a])
        before = m.lib.load("world")
        for confirm in (False, "true", 1):
            with self.assertRaises(m.ConfirmationRequired):
                m.queue_clear(station="world", confirm=confirm)
        self.assertEqual(m.lib.load("world"), before)
        self.assertEqual(m.queue_remove(["A.mp3"], station="world"), [])
        self.assertEqual(m.queue_remove([self.a], station="world"), [self.a, self.a])
        self.assertEqual(m.queue_clear(station="world", confirm=True), 1)
        after = m.lib.load("world")
        self.assertEqual(after["queue"], [])
        for key in ("current", "paused", "started_at", "source", "commands", "playback_revision"):
            self.assertEqual(after[key], before[key])

    def test_playlist_mutations_are_exact_create_does_not_overwrite(self):
        m.playlist_create("Night", station="world")
        m.playlist_create("Night", station="gaming")
        self.assertEqual(m.playlist_add("Night", [self.a, self.a, self.b], station="world"), [self.a, self.b])
        m.playlist_create("Night", station="world")
        m.queue_add([self.a], station="world")
        before = m.lib.load("world")
        for operation in (m.playlist_clear, m.playlist_delete):
            with self.assertRaises(m.ConfirmationRequired):
                operation("Night", station="world")
        self.assertEqual(m.lib.load("world"), before)
        self.assertEqual(m.playlist_remove("Night", [self.a], station="world"), [self.a])
        self.assertEqual(m.playlist_clear("Night", station="world", confirm=True), 1)
        self.assertIn("Night", m.lib.load("world")["playlists"])
        self.assertTrue(m.playlist_delete("Night", station="world", confirm=True))
        self.assertFalse(m.playlist_delete("Night", station="world", confirm=True))
        self.assertEqual(m.lib.load("world")["queue"], [self.a])
        self.assertEqual(m.lib.load("gaming")["playlists"], {"Night": []})

    def test_invalid_batch_and_missing_playlist_do_not_commit(self):
        for tracks in ([self.a, "music/missing.mp3"], ["music/../music/A.mp3"], [self.a] * 51, self.a):
            with self.subTest(tracks=tracks), self.assertRaises(m.MusicError):
                m.queue_add(tracks, station="world")
        with self.assertRaises(m.MusicError):
            m.playlist_add("Missing", [self.a], station="world")
        with self.assertRaises(m.MusicError):
            m.playlist_create("Night" * 20, station="world")
        with m.lib.use_station("world"):
            self.assertEqual(m.lib.load(), m.lib.default_state())

    def test_remote_enqueue_only_accepts_individual_youtube_and_never_downloads(self):
        link = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
        with patch.object(m, "_yt_run", side_effect=AssertionError("unexpected provider call")), patch.object(
                m.urllib.request, "urlopen", side_effect=AssertionError("unexpected HTTP call")):
            for invalid in ("https://example.org/tune.mp3", "https://youtube.com@evil.example/watch?v=AAAAAAAAAAA",
                            "https://www.youtube.com/playlist?list=PL123", "ytsearch:A Tune", "AAAAAAAAAAA"):
                with self.subTest(invalid=invalid), self.assertRaises(m.MusicError):
                    m.enqueue_youtube(invalid, station="gaming")
            self.assertEqual(m.enqueue_youtube("https://youtu.be/AAAAAAAAAAA?si=ignored", station="gaming"), link)
        state = m.lib.load("gaming")
        self.assertEqual(state["queue"], [link])
        self.assertIsNone(state["current"])
        self.assertEqual(state["commands"], [])

    def test_remote_enqueue_stores_title_in_same_queue_commit(self):
        link = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
        m.metadata.collect_titles.return_value = {link: "Title\n\u202e"}
        m.enqueue_youtube("https://youtu.be/AAAAAAAAAAA", station="world")
        state = m.lib.load("world")
        self.assertEqual(state["version"], 1)
        self.assertEqual(state["queue"], [link])
        self.assertEqual(state["track_titles"], {link: "Title"})

    def test_enqueued_video_survives_core_advancement(self):
        link = m.enqueue_youtube("https://m.youtube.com/shorts/AAAAAAAAAAA", station="gaming")
        with m.lib.use_station("gaming"):
            self.assertEqual(m.lib.advance(m.lib.load()), link)

    def test_playlist_accepts_video_link_and_removes_only_exact_canonical_id(self):
        link = "https://www.youtube.com/watch?v=AAAAAAAAAAA"
        m.playlist_create("Remote", station="world")
        m.metadata.collect_titles.return_value = {link: "Sample\nTrack\u202e"}
        self.assertEqual(m.playlist_add("Remote", ["https://youtu.be/AAAAAAAAAAA"], station="world"), [link])
        self.assertEqual(m.lib.load("world")["track_titles"], {link: "Sample Track"})
        self.assertNotIn("track_titles", m.lib.load("gaming"))
        self.assertEqual(m.playlist_remove("Remote", ["https://youtu.be/AAAAAAAAAAA"], station="world"), [])
        self.assertEqual(m.playlist_remove("Remote", [link], station="world"), [link])


if __name__ == "__main__":
    unittest.main()
