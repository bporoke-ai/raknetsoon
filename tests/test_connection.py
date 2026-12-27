"""Exercise the bundled client on a memory-only transport, without a capture."""

import sys
import unittest
from unittest.mock import patch

import rakbot

if str(rakbot.ENGINE) not in sys.path:
    sys.path.insert(0, str(rakbot.ENGINE))

from logic.json_ui import JsonUIConfig
from logic.registration import RegistrationConfig
from samp.constants import PacketID, PacketReliability as Rel, RPC
from samp.interfaces import InterfaceID, build_json_packet, parse_json_payload
from samp.parsers import RPC as RPCParser
from samp.session import SampSession
from samp.sync import PlayerSyncScheduler


class MemoryTransport:
    def __init__(self):
        self.sent = []

    def send_with_header(self, payload, reliability, *, ordering_channel, priority):
        self.sent.append((payload, reliability, ordering_channel))


def new_session(nick, password):
    session = SampSession(
        MemoryTransport(), "192.0.2.1", 7777, nick, PlayerSyncScheduler(),
        http_pre_ping=False, json_ui=JsonUIConfig(console_output=False),
        registration=RegistrationConfig(
            enabled=True, auto_login=False, password=password, step_delay=0,
        ),
    )
    session.connected = True
    return session


def show_auth(session, registered):
    body = build_json_packet(InterfaceID.AUTH, {"o": 1, "r": int(registered)})
    session.handler.process_packet({"type": "packet", "data": body})
    session.registration.tick()


class ConnectionTests(unittest.TestCase):
    def test_post_accept_order_and_per_profile_join(self):
        prefixes = []
        for nick, password in (("Ann_Li", "000000"), ("Max_Example", "555555")):
            with self.subTest(nick=nick):
                session = new_session(nick, password)
                with patch("samp.session.time.sleep"), patch("samp.session.logger.info"):
                    session._send_post_handshake_packets()
                sent = session.protocol.sent
                self.assertEqual([(data[0], rel, ch) for data, rel, ch in sent], [
                    (PacketID.NEW_INCOMING_CONNECTION, Rel.RELIABLE_ORDERED, 0),
                    (PacketID.INTERNAL_PING, Rel.UNRELIABLE, 0),
                    (PacketID.INTERNAL_PING, Rel.UNRELIABLE, 0),
                    (PacketID.USER_INTERFACE_SYNC, Rel.RELIABLE, 0),
                    (PacketID.USER_INTERFACE_SYNC, Rel.RELIABLE, 0),
                    (PacketID.USER_INTERFACE_SYNC, Rel.RELIABLE, 0),
                    (PacketID.RPC, Rel.RELIABLE_ORDERED, 0),
                ])
                interfaces = [parse_json_payload(data[1:]) for data, _, _ in sent[3:6]]
                self.assertEqual([(ui["interface_id"], ui["json"]) for ui in interfaces],
                                 [(24, {"t": 3}), (30, {"c": 1}), (24, {"t": 3})])
                join = RPCParser.read_rpc(sent[-1][0][1:])
                self.assertEqual(join["rpc_id"], RPC.CLIENT_JOIN)
                self.assertEqual(join["payload"][10:], bytes([len(nick)]) + nick.encode("ascii"))
                prefixes.append(join["payload"][:10])
                for data, _, _ in sent:
                    self.assertNotIn(password.encode("ascii"), data)
        self.assertEqual(prefixes[0], prefixes[1])

    def test_disconnect_during_ui_wait_cancels_join(self):
        session = new_session("Test_Name", "111111")

        def disconnect(_delay):
            session.connected = False

        with patch("samp.session.time.sleep", side_effect=disconnect):
            session._send_post_handshake_packets()
        self.assertEqual([data[0] for data, _, _ in session.protocol.sent], [
            PacketID.NEW_INCOMING_CONNECTION, PacketID.INTERNAL_PING, PacketID.INTERNAL_PING,
        ])

    def test_registration_password_sent_once_and_only_to_own_session(self):
        first = new_session("Test_First", "000000")
        second = new_session("Test_Second", "888888")
        show_auth(first, registered=False)
        self.assertEqual(second.protocol.sent, [])
        show_auth(second, registered=False)
        for session, password in ((first, "000000"), (second, "888888")):
            show_auth(session, registered=False)
            self.assertEqual(session.registration.status()["state"], "registering")
            self.assertEqual(session.registration.status()["pending"], "password")
            self.assertNotIn(password, repr(session.registration.config))
            self.assertEqual(session.protocol.sent, [(
                build_json_packet(InterfaceID.AUTH, {"t": 1, "s": "", "p": password}),
                Rel.RELIABLE_ORDERED, 0,
            )])

    def test_new_profile_never_submits_password_to_login_prompt(self):
        session = new_session("Test_Taken", "333333")
        show_auth(session, registered=True)
        self.assertEqual(session.protocol.sent, [])
        self.assertEqual(session.registration.status()["state"], "idle")
