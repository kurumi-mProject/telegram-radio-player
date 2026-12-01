import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import radio_cli
import radio_lib as lib
import radio_youtube_channel as youtube


CHANNEL = "UC" + "a" * 22
UPLOADS = "UU" + CHANNEL[2:]
ORIGIN = "https://www.youtube.com"
CATALOG_URL = f"{ORIGIN}/playlist?list={UPLOADS}"
FIRST, SECOND, THIRD = "Z1234567890", "a1234567890", "B1234567890"


def watch(vid):
    return f"{ORIGIN}/watch?v={vid}"


def video(vid, **fields):
    return {"ie_key": "Youtube", "id": vid, "url": watch(vid), **fields}


def listing(*entries, id=UPLOADS, **fields):
    return {"_type": "playlist", "id": id, "entries": list(entries), **fields}


def response(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b"")


class ChannelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(
            lib, BASE=root, STATE_PATH=root / "radio_state.json",
            LOCK_PATH=root / ".radio_state.lock", CONFIG_PATH=root / "config.json",
        ))
        self.binary = self.enterContext(patch.object(youtube.shutil, "which", return_value="/bin/yt-dlp"))
        self.run = self.enterContext(patch.object(youtube.subprocess, "run"))

    def cli(self, target, station="world"):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["radio_cli.py", "--station", station, "channel", "--", target]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = radio_cli.main()
        return result, out.getvalue(), err.getvalue()

    def test_names_use_channel_search_then_ordered_uploads(self):
        self.run.side_effect = [response(listing(
            video(FIRST), {"ie_key": "YoutubeTab", "id": CHANNEL, "channel_id": CHANNEL}, id="search",
        )), response(listing(video(FIRST, title="First"), video(SECOND, url=f"{ORIGIN}/shorts/{SECOND}")))]
        result = youtube.resolve_catalog("Name: Music & query=value", lib.BASE)
        self.assertEqual(result.urls, [watch(FIRST), watch(SECOND)])
        self.assertFalse(result.truncated)
        search, uploads = (call.args[0] for call in self.run.call_args_list)
        self.assertEqual(search[search.index("--use-extractors") + 1], "youtube:search_url")
        self.assertEqual(parse_qs(urlsplit(search[-1]).query), {
            "search_query": ["Name: Music & query=value"], "sp": ["EgIQAg%3D%3D"],
        })
        self.assertEqual(uploads[-2:], ["--", CATALOG_URL])
        self.assertEqual(uploads[uploads.index("--playlist-items") + 1], f"1:{youtube.MAX_ENTRIES + 1}")
        for call in self.run.call_args_list:
            self.assertLessEqual(call.kwargs["timeout"], youtube.TIMEOUT)
            self.assertTrue(call.kwargs["check"])
            self.assertIn("--simulate", call.args[0])
            self.assertIn("--ignore-config", call.args[0])
            self.assertIn("--flat-playlist", call.args[0])

    def test_handle_and_legacy_channel_url_resolve_about(self):
        for target, path in [("@Канал", "/@%D0%9A%D0%B0%D0%BD%D0%B0%D0%BB"),
                             ("https://m.youtube.com/@example/shorts?x=y", "/@example"),
                             ("https://youtube.com/c/example/featured#ignored", "/c/example"),
                             ("youtube.com/user/example", "/user/example"),
                             ("https://youtube.com/LegacyName", "/LegacyName")]:
            with self.subTest(target=target):
                self.run.reset_mock()
                self.run.side_effect = [response(listing(id=CHANNEL, channel_id=CHANNEL)),
                                        response(listing(video(FIRST)))]
                self.assertEqual(youtube.resolve_catalog(target, lib.BASE).urls, [watch(FIRST)])
                self.assertEqual(self.run.call_args_list[0].args[0][-1], ORIGIN + path + "/about")
                self.assertEqual(self.run.call_args_list[1].args[0][-1], CATALOG_URL)

    def test_video_variants_resolve_uploader_not_the_video_playlist(self):
        for url in (f"{ORIGIN}/watch?list=ignored&v={FIRST}", f"https://youtu.be/{FIRST}?si=ignored",
                    *(f"{ORIGIN}/{kind}/{FIRST}" for kind in ("shorts", "live", "embed"))):
            with self.subTest(url=url):
                self.run.reset_mock()
                self.run.side_effect = [response({"_type": "video", "id": FIRST,
                                                  "channel_url": f"{ORIGIN}/channel/{CHANNEL}"}),
                                        response(listing(video(SECOND), video(FIRST)))]
                self.assertEqual(youtube.resolve_catalog(url, lib.BASE).urls, [watch(SECOND), watch(FIRST)])
                args = self.run.call_args_list[0].args[0]
                self.assertEqual(args[-2:], ["--", watch(FIRST)])
                self.assertEqual(args[args.index("--use-extractors") + 1], "youtube")
                self.assertIn("--no-playlist", args)

    def test_add_preserves_manual_queue_and_station_state_and_filters_entries(self):
        with lib.use_station("world"):
            lib.update(lambda state: state.update(queue=["legacy.mp3", watch(FIRST)], paused=True,
                                                  current=watch(THIRD), shuffle=True))
        before = lib.load("world")
        mix = lib.load("mix")
        self.run.return_value = response(listing(
            video(FIRST, title="A  Title\x1b"), video(FIRST), video(THIRD, availability="unlisted"),
            video(THIRD, title="[Private video]"), video(THIRD, live_status="is_upcoming"),
            video(THIRD, url=f"https://example.org/watch?v={THIRD}"),
            video(THIRD, url=watch(FIRST)), video("bad-id"), None,
            video(SECOND, availability="public"),
        ))
        result, output, error = self.cli(f"{ORIGIN}/channel/{CHANNEL}/videos")
        self.assertEqual((result, error), (0, ""))
        self.assertIn("2 видео", output)
        after = lib.load("world")
        self.assertEqual(after["queue"], before["queue"] + [watch(SECOND)])
        self.assertEqual(after["channel_pending"], [watch(SECOND)])
        self.assertTrue(after["youtube_channels"][CHANNEL]["enabled"])
        self.assertEqual(after["track_titles"], {watch(FIRST): "A Title"})
        self.assertEqual(after["version"], before["version"] + 1)
        for key in ("current", "paused", "shuffle", "source", "commands", "playback_revision"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(lib.load("mix"), mix)
        self.run.assert_called_once()

    def test_cap_uses_one_lookahead_and_reports_truncation(self):
        for entries in [(video(FIRST), video(SECOND)), (video(FIRST), video(SECOND), None)]:
            with self.subTest(entries=entries), patch.object(youtube, "MAX_ENTRIES", 2):
                self.run.return_value = response(listing(*entries))
                status, output, _ = self.cli(CHANNEL)
                self.assertEqual(status, 0)
                self.assertEqual("усечён" in output, len(entries) > 2)
                self.assertEqual(lib.load("world")["queue"][-2:], [watch(FIRST), watch(SECOND)])

    def test_invalid_inputs_never_start_extractor_or_write_state(self):
        for target in ("", "@bad/path", "file:///tmp/list", "ytsearch:term", "//youtube.com/watch",
                       f"youtube.com.evil.test/watch?v={FIRST}",
                       f"https://youtube.com.evil.test/watch?v={FIRST}",
                       f"https://evil.test@youtube.com/watch?v={FIRST}",
                       f"https://youtube.com:443/watch?v={FIRST}",
                       f"{ORIGIN}/watch?v={FIRST}&v={SECOND}", f"{ORIGIN}/shorts/invalid",
                       f"{ORIGIN}/channel/UCinvalid", f"{ORIGIN}/playlist?list={UPLOADS}",
                       f"{ORIGIN}/@valid%2Fbad", f"{ORIGIN}/redirect?q=https://evil.test/"):
            with self.subTest(target=target):
                status, _, error = self.cli(target)
                self.assertEqual(status, 1)
                self.assertTrue(error)
        self.binary.assert_not_called()
        self.run.assert_not_called()
        self.assertFalse(lib.runtime_dir("world").exists())

    def test_resolution_and_listing_failures_leave_existing_file_unchanged(self):
        with lib.use_station("world"):
            lib.update(lambda state: state.update(queue=[watch(FIRST)]))
        state_file = lib.runtime_dir("world") / lib.STATE_PATH.name
        before = state_file.read_bytes()
        for failure in (subprocess.TimeoutExpired("yt-dlp", 1, output=b"partial"),
                        subprocess.CalledProcessError(1, "yt-dlp", stderr=b"sensitive diagnostic"),
                        subprocess.CompletedProcess([], 0, b"{broken", b""), response(listing()),
                        response(listing(video(SECOND), id="PLwrong")),
                        response(listing(video(SECOND), channel_id="UC" + "x" * 22)),
                        response({"id": UPLOADS, "_type": "playlist", "entries": {}})):
            with self.subTest(failure=failure):
                self.run.side_effect = [response({"id": FIRST, "channel_id": CHANNEL}), failure]
                status, out, err = self.cli(watch(FIRST))
                self.assertEqual((status, out), (1, ""))
                self.assertNotIn("sensitive", err)
                self.assertEqual(state_file.read_bytes(), before)
        self.run.side_effect = [response(listing(video(FIRST), id="search"))]
        self.assertEqual(self.cli("nonexistent")[0], 1)
        self.assertEqual(state_file.read_bytes(), before)

    def test_deadline_is_shared_across_lookups(self):
        self.run.side_effect = [response({"id": FIRST, "channel_id": CHANNEL})]
        with patch.object(youtube.time, "monotonic", side_effect=[100, 100, 100 + youtube.TIMEOUT]):
            with self.assertRaisesRegex(youtube.ChannelError, "таймаут"):
                youtube.resolve_catalog(watch(FIRST), lib.BASE)
        self.run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
