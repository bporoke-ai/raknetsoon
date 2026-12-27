"""Verify overlapping game RPCs through the normal packet handler, without a socket."""

import struct
import sys
import unittest
from unittest.mock import Mock, call, patch

import rakbot

if str(rakbot.ENGINE) not in sys.path:
    sys.path.insert(0, str(rakbot.ENGINE))

from core.bitstream import BitStream
from samp.constants import PacketID, RPC
from samp.packet_handler import SampPacketHandler
from samp.packets import RPCBuilder


class SharedRpcTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.handler = SampPacketHandler(self.session)

    def receive(self, rpc_id, payload=b""):
        packet = bytes([PacketID.RPC]) + RPCBuilder.create(rpc_id, payload)
        result = self.handler.process_packet({"type": "packet", "data": packet})
        self.assertEqual(result["rpc_id"], rpc_id)
        self.assertEqual(result["payload"], payload)
        return result["parsed_payload"]

    def test_empty_421_disables_checkpoint(self):
        self.assertEqual(RPC.DISABLE_CHECKPOINT, RPC.INIT_GAME)
        self.assertEqual(self.receive(RPC.DISABLE_CHECKPOINT), {"state": "disable_checkpoint"})
        self.session._emit_callback.assert_called_with("OnDisableCheckpoint")
        self.session.mark_init_game_received.assert_not_called()
        self.session.send_rpc_request_class.assert_not_called()

    def test_nonempty_421_initializes_game(self):
        body = BitStream()
        body.write_bits(0, 72)
        body.write_uint32(3)
        body.write_uint16(17)
        body.write_bits(0, 3 + 272)
        body.write_uint8(4)
        body.write_bytes(b"Test")
        self.assertEqual(self.receive(RPC.INIT_GAME, body.get_bytes()), {
            "state": "init_game", "player_id": 17, "hostname": "Test", "d_spawns_available": 3,
        })
        self.session._emit_callback.assert_called_with("onconnect")
        self.session.mark_init_game_received.assert_called_once_with()
        self.session.send_rpc_request_class.assert_called_once_with(0)

    def test_empty_362_removes_player_from_vehicle(self):
        self.assertEqual(RPC.SCR_REMOVE_PLAYER_FROM_VEHICLE, RPC.SCR_GIVE_PLAYER_MONEY)
        self.assertEqual(self.receive(RPC.SCR_REMOVE_PLAYER_FROM_VEHICLE), {"state": "remove_player_from_vehicle"})
        self.session._emit_callback.assert_called_with("onRemoveFromVehicle")

    def test_nonempty_362_preserves_money_including_zero(self):
        for amount in (0, 250, -20):
            with self.subTest(amount=amount):
                result = self.receive(RPC.SCR_GIVE_PLAYER_MONEY, struct.pack("<i", amount))
                self.assertEqual(result, {"state": "give_player_money", "amount": amount})
                self.session._emit_callback.assert_called_with("OnSetMoney", amount)
        self.assertNotIn(call("onRemoveFromVehicle"), self.session._emit_callback.call_args_list)

    def test_short_nonempty_payload_never_triggers_empty_event(self):
        with patch("samp.parsers.logger.rpc_parse_error"):
            for rpc_id in (RPC.INIT_GAME, RPC.SCR_GIVE_PLAYER_MONEY):
                self.assertIsNone(self.receive(rpc_id, b"\x00"))
        events = self.session._emit_callback.call_args_list
        self.assertNotIn(call("OnDisableCheckpoint"), events)
        self.assertNotIn(call("onRemoveFromVehicle"), events)
