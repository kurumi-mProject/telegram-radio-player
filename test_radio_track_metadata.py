import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import radio_lib as lib
import radio_track_metadata as metadata

A = 'abcdefghijk'
B = 'lmnopqrstuv'
WATCH = metadata.WATCH + A
SHORT = f'https://youtu.be/{A}?t=3'


class TrackMetadataTests(unittest.TestCase):
    def test_lookup_passes_only_canonical_videos_and_accepts_matching_rows(self):
        output = '\n'.join(['invalid JSON', json.dumps({'id': B, 'title': 'Wrong video'}),
                            json.dumps({'id': A, 'title': '  音楽\nLive\u202e\x1b 🎵  '})]).encode()
        with patch.object(metadata.shutil, 'which', return_value='/bin/yt-dlp'), patch.object(
                metadata.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, output)) as run:
            result = metadata.collect_titles([SHORT, WATCH, SHORT, 'music/file.mp3',
                f'https://youtube.com@bad.example/watch?v={B}',
                'https://youtube.com/playlist?list=PL123', f'{WATCH}&v={B}'], {}, Path('/not/installed'))
        self.assertEqual(result, {SHORT: '音楽 Live 🎵', WATCH: '音楽 Live 🎵'})
        args = run.call_args.args[0]
        self.assertEqual(args[-2:], ['--', WATCH])
        self.assertIn('--simulate', args)
        self.assertIn('--no-playlist', args)
        self.assertNotIn('-o', args)
        self.assertLessEqual(run.call_args.kwargs['timeout'], 8)

    def test_cache_hints_and_rendering_do_not_fetch(self):
        state = {'track_titles': {WATCH: 'Existing\u202e\n title'}}
        hint_url = metadata.WATCH + B
        with patch.object(metadata.subprocess, 'run', side_effect=AssertionError('network')):
            self.assertEqual(metadata.collect_titles([SHORT, hint_url], state, lib.BASE,
                             hints={hint_url: ' New \n track '}), {hint_url: 'New track'})
            self.assertEqual(lib.display(SHORT, state), 'Existing title')
            self.assertEqual(lib.display(hint_url, {'track_titles': []}), f'YouTube · {B}')
            self.assertEqual(lib.display('https://archive.org/download/test/the_song.mp3'), 'the song')
            self.assertEqual(lib.display('music/the_file.mp3'), 'the file')
        metadata.merge_titles(state, {WATCH: 'Do not overwrite', hint_url: '🎵' * 200})
        self.assertEqual(lib.display(WATCH, state), 'Existing title')
        self.assertEqual(len(state['track_titles'][hint_url]), 160)

    def test_timeout_keeps_completed_rows_but_not_placeholders(self):
        output = (json.dumps({'id': A, 'title': '[Unavailable video]'}) + '\n' +
                  json.dumps({'id': B, 'title': 'Found'}) + '\n{"id":').encode()
        with patch.object(metadata.shutil, 'which', return_value='/bin/yt-dlp'), patch.object(
                metadata.subprocess, 'run', side_effect=subprocess.TimeoutExpired('yt-dlp', 8, output=output)):
            titles = metadata.collect_titles([WATCH, metadata.WATCH + B], {}, Path('/not/installed'))
        self.assertEqual(titles, {metadata.WATCH + B: 'Found'})
        self.assertEqual(lib.display(WATCH, {'track_titles': titles}), f'YouTube · {A}')
