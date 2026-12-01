import unittest
from unittest.mock import patch

import radio_channels as channels
import radio_lib as lib
from radio_youtube_channel import Catalog


def track(ch):
    return 'https://www.youtube.com/watch?v=' + ch * 11


A, B, C, D, MANUAL = map(track, 'abcdm')


class ChannelMixTests(unittest.TestCase):
    def setUp(self):
        self.state = lib.default_state()
        self.state.update(queue=[MANUAL], source={'type': 'manual'})
        self.a = Catalog('a', [A, B], False, {A: 'First'}, 'One')
        self.b = Catalog('b', [C, D], False, {}, 'Two')
        channels.add(self.state, self.a)
        channels.add(self.state, self.b)

    def test_alternates_and_keeps_manual_queue(self):
        self.assertEqual(self.state['queue'], [MANUAL, A, C, B, D])
        self.assertEqual(self.state['track_titles'], {A: 'First'})
        self.assertEqual([c['title'] for c in channels.info(self.state)['channels']], ['One', 'Two'])

    def test_modes_only_reorder_remaining_items(self):
        for _ in range(2):
            lib.advance(self.state)
        self.state['channel_mode'] = 'ordered'
        channels.rebuild(self.state)
        self.assertEqual(self.state['queue'], [B, C, D])
        self.state['channel_mode'] = 'random'
        with patch.object(channels.random, 'shuffle', side_effect=lambda tracks: tracks.reverse()):
            channels.rebuild(self.state)
        self.assertEqual(self.state['queue'], [D, C, B])

    def test_disable_preserves_shared_and_manual_tracks_and_excludes_from_refill(self):
        channels.add(self.state, Catalog('b', [A, C, D, MANUAL], False))
        channels.toggle(self.state, 'a')
        self.assertEqual(self.state['queue'], [MANUAL, A, C, D])
        channels.toggle(self.state, 'b')
        self.assertEqual(self.state['queue'], [MANUAL])
        self.assertEqual(channels.refill(self.state), [])
        channels.toggle(self.state, 'a')
        self.assertEqual(self.state['queue'], [MANUAL, A, B])

    def test_queue_play_does_not_rotate_and_checks_stale_selection(self):
        self.state.update(current=MANUAL, started_at=1, paused=True)
        with patch.object(lib, 'update', side_effect=lambda cb: cb(self.state)):
            with self.assertRaisesRegex(ValueError, 'изменилась'):
                lib.play_queue(3, B)
            self.assertEqual(self.state['queue'], [MANUAL, A, C, B, D])
            self.assertEqual(lib.play_queue(3, C), C)
        self.assertEqual(self.state['current'], C)
        self.assertEqual(self.state['queue'], [MANUAL, A, B, D])
        self.assertNotIn(C, self.state['channel_pending'])
        self.assertFalse(self.state['paused'])
        self.assertEqual(self.state['commands'][-1]['track'], C)
