import asyncio
import os
import unittest

import player


class OutputWaitTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_pipe_wakes_after_read_and_can_wait_again(self):
        r, w = os.pipe2(os.O_NONBLOCK)
        try:
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(w, bytes(4096))
            task = asyncio.create_task(player._wait_writable(w, 2))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            os.read(r, 4096)
            await asyncio.wait_for(task, 1)
            os.write(w, bytes(4096))
            await asyncio.wait_for(player._wait_writable(w, 0.01), 1)
            os.read(r, 4096)
            await asyncio.wait_for(player._wait_writable(w, 2), 1)
        finally:
            os.close(w)
            os.close(r)
