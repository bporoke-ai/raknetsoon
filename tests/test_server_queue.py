import queue
import unittest
from unittest.mock import Mock, patch

import main
from server_queue import QueueAwareDeadline, ServerQueue


class Session:
    _HANDSHAKE_REACTIONS = {"original": lambda *_: True}

    def _reset_session_runtime_flags(self):
        self._handshake_packets = queue.Queue()
        self._handshake_stage = "init_game"
        self.connected = True


class ServerQueueTests(unittest.TestCase):
    def test_only_active_queue_refreshes_the_init_game_deadline(self):
        session = Session()
        server_queue = ServerQueue()
        server_queue.install(session)
        session._reset_session_runtime_flags()

        def receive():
            return session._handshake_packets.get(timeout=0)

        with self.assertRaises(queue.Empty):
            receive()
        self.assertTrue(server_queue.update(b"\x16\x00\x00\x00"))
        self.assertEqual(server_queue.position, 22)
        self.assertFalse(server_queue.update(b"\x16"))
        event = receive()
        self.assertIsNone(session._HANDSHAKE_REACTIONS[event["type"]](session, event))
        existing = {"type": "original"}
        session._handshake_packets.put(existing)
        self.assertIs(receive(), existing)

        session.connected = False
        with self.assertRaises(queue.Empty):
            receive()
        session.connected = True
        server_queue.open_auth()
        self.assertFalse(server_queue.update(b"\x12\x00\x00\x00"))
        with self.assertRaises(queue.Empty):
            receive()

        session._reset_session_runtime_flags()
        self.assertIsNone(server_queue.position)
        self.assertTrue(server_queue.update(b"\x12\x00\x00\x00"))
        self.assertTrue(server_queue.update(b"\x00\x00\x00\x00"))
        with self.assertRaises(queue.Empty):
            receive()

    def test_launch_can_wait_over_a_minute_and_get_fresh_time_after_admission(self):
        for seconds in (45, 60, 65, 150, 300, 900, 1200):
            with self.subTest(seconds=seconds):
                deadline = QueueAwareDeadline(0, seconds)
                self.assertFalse(deadline.expired(1, "connecting"))
                self.assertFalse(deadline.expired(seconds * 2, "server_queue"))
                self.assertFalse(deadline.expired(seconds * 3, "server_queue"))
                self.assertFalse(deadline.expired(seconds * 4, "logging_in"))
                self.assertTrue(deadline.expired(seconds * 5, "logging_in"))

    def test_batch_status_pairs_position_with_the_right_bot(self):
        def entry(state, alive=True, **details):
            return {"process": Mock(poll=lambda: None if alive else 1),
                    "snapshot": {"state": state, **details}}

        shared = {"bots": {1: entry("stopped", alive=False), 2: entry("authenticated"),
                           3: entry("server_queue", server_queue_position=18)}}
        with patch.object(main, "read_state_info", side_effect=lambda e: e["snapshot"]):
            text = main.batch_summary(shared)
        self.assertIn("В игровой очереди: 1", text)
        self.assertIn("#3 — 18", text)
