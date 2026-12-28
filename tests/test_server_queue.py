"""Verify server queue handling with a virtual clock and no network."""

import queue
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import main
import rakbot

if str(rakbot.ENGINE) not in sys.path:
    sys.path.insert(0, str(rakbot.ENGINE))

from samp.constants import RPC
from samp.interfaces import InterfaceID, build_json_packet
from samp.packets import PacketBuilder, RPCBuilder

from tests.test_connection import new_session


class ServerQueueTests(unittest.TestCase):
    def test_positions_from_capture_and_auth_window(self):
        session = new_session("Test_Name", "777777")
        for position in (22, 21, 19, 18, 17, 16, 15, 14):
            self.receive_position(session, struct.pack("<I", position))
            self.assertEqual(session.server_queue_position, position)
        for malformed in (b"", b"\x01", b"\xff" * 4, struct.pack("<II", 20, 1)):
            self.receive_position(session, malformed)
            self.assertEqual(session.server_queue_position, 14)

        self.assertEqual(session.protocol.sent, [])
        auth = build_json_packet(InterfaceID.AUTH, {"o": 1, "r": 0})
        session.handler.process_packet({"type": "packet", "data": auth})
        self.assertIsNone(session.server_queue_position)
        self.receive_position(session, struct.pack("<I", 18))
        self.assertIsNone(session.server_queue_position)
        session.registration.tick()
        self.assertEqual(session.registration.status()["pending"], "password")
        session._reset_for_connect()
        self.receive_position(session, struct.pack("<I", 30))
        self.assertEqual(session.server_queue_position, 30)

    @staticmethod
    def receive_position(session, payload):
        rpc = RPCBuilder.create(RPC.SERVER_QUEUE_POSITION, payload)
        session.handler.process_packet({"type": "packet", "data": PacketBuilder.rpc(rpc)})

    def test_handshake_waits_past_its_deadline_only_in_server_queue(self):
        for action in ("admit", "cancel", "stall", "leave"):
            with self.subTest(action=action):
                session = new_session("Test_Name", "777777")
                now = 0

                def poll_handshake(timeout):
                    nonlocal now
                    now += 1
                    if now == 1:
                        return {"type": "connection_request_accepted"}
                    if now == 2 and action != "stall":
                        self.receive_position(session, struct.pack("<I", 22))
                    if now == 66 and action == "admit":
                        session.mark_init_game_received()
                    if now == 66 and action == "cancel":
                        session.cancel_connect()
                    if now == 66 and action == "leave":
                        self.receive_position(session, struct.pack("<I", 0))
                    if now > 100:
                        self.fail("Timed out waiting for connect() to return")
                    raise queue.Empty

                def send_join():
                    # Stub the accepted transport. The test starts at CLIENT_JOIN.
                    session._connection_request_sent = True

                def start_network():
                    session._handshake_packets = Mock(get=poll_handshake)

                with (
                    patch("samp.session.time", SimpleNamespace(monotonic=lambda: now, time=lambda: now)),
                    patch.object(session, "_reset_protocol_runtime_state"),
                    patch.object(session, "_open_transport", return_value=True),
                    patch.object(session, "_start_network_loop", side_effect=start_network),
                    patch.object(session, "send_open_connection_request"),
                    patch.object(session, "_send_post_handshake_packets", side_effect=send_join) as join,
                    patch.object(session, "report_handshake_failure") as failure,
                ):
                    self.assertEqual(session.connect(), action == "admit")
                    join.assert_called_once()
                    if action == "stall":
                        self.assertLess(now, 20)
                        failure.assert_called_once()
                    elif action == "leave":
                        self.assertGreaterEqual(now, 79)
                        failure.assert_called_once()
                    else:
                        self.assertEqual(now, 66)
                        failure.assert_not_called()


class BatchQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_keeps_connection_and_restarts_auth_timeout_after_queue(self):
        for authorize in (True, False):
            with self.subTest(authorize=authorize):
                now = 0
                process = Mock(poll=lambda: None)
                progress = SimpleNamespace(text="", edit_text=AsyncMock())
                accounts = [("192.0.2.1", 7777, "Test_Name", "777777")]
                shared = {"bots": {}, "stop_launch": False, "batch_total": 1}

                async def sleep(value):
                    nonlocal now
                    now += value
                    if now > 200:
                        self.fail("Batch kept waiting after leaving the queue")

                async def launch(function, *args):
                    return process, Path("status.json")

                def status(entry):
                    if now < 2:
                        return {"state": "connecting"}
                    if now < 100:
                        return {"state": "server_queue", "server_queue_position": 18}
                    return {"state": "authenticated" if authorize and now >= 110 else "idle"}

                loop = SimpleNamespace(time=lambda: now)
                scheduler = SimpleNamespace(get_running_loop=lambda: loop, to_thread=launch, sleep=sleep)
                with (
                    patch.object(main, "asyncio", scheduler),
                    patch.object(main, "resource_snapshot", return_value=None),
                    patch.object(main, "read_state_info", side_effect=status),
                    patch.object(main, "stop_process", AsyncMock()) as stop,
                ):
                    await main.run_batch(shared, accounts, "existing", progress)

                self.assertIn("позиция 18", "\n".join(call.args[0] for call in progress.edit_text.await_args_list))
                if authorize:
                    self.assertEqual(now, 110)
                    stop.assert_not_awaited()
                else:
                    self.assertEqual(now, 160)
                    stop.assert_awaited_once()
                    self.assertTrue(shared["bots"][1]["launch_timeout"])
