"""One offline playthrough. The scripted server waits for actions before advancing.

The worker, dialog cache, RPC and UI codecs, movement and scheduler are real.
Only the server's events and timings are simulated. No live accounts or sockets.
"""
from collections import deque
import json
import math
import os
from pathlib import Path
import random
import signal
from struct import pack, unpack_from
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rakbot
from slava import GOALS, SlavaTutorial
from tutorial import SHOP_STAGES

with patch.object(sys, "path", [str(rakbot.ENGINE), *sys.path]):
    from bot import Bot
    from logic.events import emitter
    from samp.constants import PacketID, RPC
    from samp.interfaces import build_json_packet, parse_json_payload
    from samp.packets import PacketBuilder, RPCBuilder
    from samp.parsers import RPC as RPCReader
    from samp.session import SampSession


CAR = 247
UNCLE = (2741.0, -2439.0, 21.0)
SHOP = (1547.13, 414.24, 1001.04)
SHOP_EXIT = (1544.05, 416.30, 1001.04)
STATION = (2241.66, -1796.44, 21.0)
MINE = (2382.0, 1664.0, 13.0)


class StoryFlowTest(unittest.TestCase):
    def receive(self, body):
        return self.session.handler.process_packet({"type": "packet", "data": body})

    def ui(self, gui, **data):
        self.receive(build_json_packet(gui, data))

    def rpc(self, kind, fmt, *values):
        body = PacketBuilder.rpc(RPCBuilder.create(kind, pack("<" + fmt, *values)))
        self.assertIsNotNone(self.receive(body)["parsed_payload"], f"Could not parse RPC {kind}")

    def capture(self, data, *args, **kwargs):
        kind = data[0]
        if kind == PacketID.PLAYER_SYNC:
            self.walk_pos = unpack_from("<3f", data, 7)
        elif kind == PacketID.VEHICLE_SYNC:
            self.assertEqual(unpack_from("<H", data, 1)[0], CAR)
            self.car_pos = unpack_from("<3f", data, 25)
            self.car_frames += 1
        elif kind == PacketID.USER_INTERFACE_SYNC:
            payload = parse_json_payload(data[1:])
            self.answers.append((payload["interface_id"], payload["json"]))
        elif kind == PacketID.RPC:
            msg = RPCReader.read_rpc(data[1:], parse_payload=False)
            if msg["rpc_id"] == RPC.PICKED_UP_INTERACT and len(msg["payload"]) > 5:
                # Periodic shop status is independent of the dialog response.
                self.assertIn(self.driver.stage, (8, 18))
                self.shop_reports.add(self.driver.stage)
            else:
                self.answers.append((msg["rpc_id"], msg["payload"]))
        else:
            self.fail(f"Unexpected outgoing packet {kind}")

    def wait_for(self, condition, what, seconds=35):
        deadline = self.now + seconds
        while not condition():
            if self.now >= deadline:
                self.fail(f"Stage {self.driver.stage}, waiting for {what}, state {self.driver.state}, "
                          f"position {self.session.api.getbotposition()}, queued {self.answers}")
            yield

    def expect(self, code, payload):
        yield from self.wait_for(lambda: self.answers, (code, payload))
        self.assertEqual(self.answers.popleft(), (code, payload), f"stage {self.driver.stage}")

    def goal(self, stage):
        self.assertFalse(self.answers, f"Unexpected response before goal {stage}")
        self.assertEqual(stage, len(self.seen) + 1)
        text = "Сядьте в свою «ласточку»" if stage == 5 else GOALS[stage - 1]
        if stage == 3:
            self.ui(39, mq=text)  # Server updates the existing task panel in place.
        else:
            self.ui(39, o=1, mq=text)
        yield
        self.assertEqual(self.driver.stage, stage)
        self.seen.append(stage)

    def pickup(self, point):
        item = 700 + self.driver.stage
        self.rpc(RPC.SET_CHECKPOINT, "4f", *point, 1)
        self.rpc(RPC.CREATE_PICKUP, "iii3f", item, 19132, 23, *point)
        yield from self.expect(RPC.PICKED_UP_PICKUP, pack("<i", item))
        if self.driver.stage in SHOP_STAGES:
            self.assertLessEqual(math.dist(self.walk_pos[:2], point[:2]), 1.6)
            self.assertLessEqual(abs(self.walk_pos[2] - point[2]), 2)
            for _ in range(4):
                yield from self.expect(RPC.PICKED_UP_PICKUP, pack("<i", item))
        else:
            self.assertLessEqual(math.dist(self.walk_pos, point), 0.81 if self.driver.stage == 2 else 0.61)
        self.rpc(RPC.DESTROY_PICKUP, "i", item)

    def npc(self, uncle=False):
        if uncle:
            yield from self.expect(RPC.PICKED_UP_INTERACT, pack("<I", 18))
            self.assertLessEqual(math.dist(self.walk_pos, UNCLE), 1.01)
        buttons = [{"bk": 0}, {"bk": 1}] if self.driver.stage == 26 else [{"bk": 9}]
        self.ui(63, o=1, n="Дядя Слава | Обучение" if uncle else "Шахтёр", b=buttons)
        yield from self.expect(63, {"bk": buttons[0]["bk"]})
        self.ui(63, c=1)

    def dialog(self, title, *, info="", row=-1, choice=""):
        caption, text = title.encode(), info.encode()
        self.rpc(RPC.SCR_DIALOG_BOX, f"HBB{len(caption)}sBBI{len(text)}s",
                 50 + self.driver.stage, 2 if row >= 0 else 0, len(caption), caption,
                 0, 0, len(text), text)
        if self.driver.stage == 8:
            yield from self.expect(13, {"c": 13, "t": 1, "s": -1, "b": 1})
        yield from self.expect(10, {"r": 1, "i": choice, "l": row})
        # Deliberately leave GetDialog() populated like the real engine.

    def board(self):
        yield from self.expect(RPC.ENTER_VEHICLE, pack("<HB", CAR, 0))
        yield from self.wait_for(lambda: self.session.api.getbotsyncstate() == "vehicle", "driver seat")

    def drive(self, section):
        route = self.routes.routes[section]
        end = route.motion(len(route.times) - 1)[1]
        frames = self.car_frames
        yield from self.wait_for(lambda: self.car_pos == end, f"car route {section}", seconds=95)
        self.assertGreater(self.car_frames - frames, 30)

    def skip_trip(self, section):
        self.ui(13, o=1, t=5, s=71, k="Да")
        yield from self.expect(13, {"c": 13, "t": 0, "s": 71, "b": 0})
        self.ui(13, **{"not": 1})
        yield
        self.rpc(RPC.SCR_SET_VEHICLE_POS, "H3f", CAR, *self.routes.start_position(section))
        yield from self.drive(section)

    def story(self):
        self.ui(38, o=1, r=0)
        yield from self.expect(38, {"t": 1, "s": "", "p": "000000"})
        self.ui(38, t=0)
        yield from self.expect(38, {"t": 2, "s": "", "r": 0})
        yield from self.expect(38, {"t": 4, "s": ""})
        self.ui(38, t=0)
        yield from self.expect(38, {"t": 3, "r": 0})
        self.ui(38, t=0)
        yield from self.expect(38, {"t": 5, "r": 78})
        yield from self.expect(38, {"c": 1})
        self.ui(50, o=1, m=[3, 5])
        yield from self.expect(50, {"t": 3})
        self.ui(50, c=1)
        # The server supplies a spawn and the NPC marker. No client-side position edits.
        self.rpc(RPC.SCR_TOGGLE_PLAYER_CONTROLLABLE, "B", 1)
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", 2739, -2448, 21)
        self.rpc(RPC.SCR_SET_MAP_ICON, "H3fBIB", 1, *UNCLE, 85, 0, 0)
        text = "Дядя Слава Подойдите для взаимодействия".encode()
        self.rpc(RPC.SCR_CREATE_3D_TEXT_LABEL, f"HI4fBHHI{len(text)}s",
                 27, 0, *UNCLE, 30, 0, 65535, 65535, len(text), text)
        yield from self.goal(1)
        yield from self.npc(uncle=True)
        yield from self.goal(2)
        yield from self.pickup((2744.19, -2429.08, 21))
        self.ui(3, o=1, m=100000)
        yield from self.expect(3, {"r": 8, "t": 1})
        yield from self.goal(3)
        yield from self.npc(uncle=True)
        yield from self.goal(4)
        yield from self.pickup((2747.95, -2424.09, 21))
        yield from self.dialog("Вызов транспорта", row=0, choice="1.")
        self.rpc(RPC.WORLD_VEHICLE_ADD, "HI4fBBfB", CAR, 410, *self.routes.start_position(7),
                 0, 0, 0, 1000, 0)
        yield from self.goal(5)
        yield from self.board()
        yield from self.goal(6)
        yield from self.expect(13, {"c": 13, "t": 0, "s": 3, "b": 2})

        yield from self.goal(7)
        self.ui(65, o=1, t=2)
        yield from self.expect(65, {"b": 1, "t": 2})
        self.ui(114, o=1, t="Алло", d=2)
        yield from self.expect(114, {"c": 1})
        yield from self.drive(7)
        yield from self.expect(RPC.EXIT_VEHICLE, pack("<H", CAR))
        door = (2308, -1916, 21)
        yield from self.pickup(door)
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", *SHOP_EXIT)
        yield from self.goal(8)
        yield from self.pickup(SHOP)
        goods = "1. Вода\n2. Аптечка\n3. Еда\n4. Чипсы\n5. Сок\n6. Ремонтный набор"
        yield from self.dialog("Магазин 24/7", info=goods, row=1, choice="2. Аптечка")
        self.ui(87, o=1, id=22)
        yield from self.goal(9)
        yield from self.expect(RPC.SERVER_COMMAND, pack("<I", 4) + b"/inv")
        self.ui(33, o=1, i=0, it=[22])
        yield from self.expect(87, {"c": 1})
        yield from self.expect(33, {"ga": 22, "os": 1, "s": 1, "t": 19})
        yield from self.goal(10)
        yield from self.expect(33, {"t": 16})
        yield from self.pickup(SHOP_EXIT)
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", *door)
        yield from self.goal(11)
        yield from self.board()
        yield from self.goal(12)
        yield from self.drive(12)
        self.ui(28, o=1)
        yield from self.expect(28, {"t": 1, "d": "FF840410", "m": -1})
        self.ui(28, c=1)
        yield from self.expect(28, {"t": 0})
        self.rpc(RPC.SCR_SET_VEHICLE_POS, "H3f", CAR, *self.routes.start_position(13))
        yield from self.goal(13)
        yield from self.drive(13)
        yield from self.goal(14)
        self.ui(2, o=1, m=38)
        yield from self.expect(2, {"f": 1, "t": 0, "v": 38})
        yield from self.goal(15)
        yield from self.drive(15)
        yield from self.goal(16)
        yield from self.expect(RPC.EXIT_VEHICLE, pack("<H", CAR))
        yield from self.pickup((2241.57, -1783.60, 21))
        yield from self.dialog("Покупка канистры")
        yield from self.goal(17)
        yield from self.pickup(STATION)
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", *SHOP_EXIT)
        yield from self.goal(18)
        yield from self.pickup(SHOP)
        yield from self.dialog("Магазин 24/7", info=goods, row=5, choice="6. Ремонтный набор")
        yield from self.goal(19)
        yield from self.pickup(SHOP_EXIT)
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", *STATION)
        yield from self.goal(20)
        yield from self.board()

        yield from self.goal(21)
        yield from self.drive(20)
        yield from self.goal(22)
        yield from self.skip_trip(22)
        yield from self.goal(23)
        yield from self.expect(RPC.EXIT_VEHICLE, pack("<H", CAR))
        yield from self.pickup(MINE)
        yield from self.npc()
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", 536, 515, 10)
        yield from self.goal(24)
        yield from self.pickup((540.51, 515.35, 10))
        yield from self.dialog("Работа шахтёра")
        yield from self.pickup((546, 516, 10))
        self.ui(31, o=1, g=1, p_max=50)
        yield from self.expect(31, {"t": 1})
        self.ui(31, o=1, g=2)
        yield from self.expect(31, {"s": 1})
        yield from self.goal(25)
        yield from self.pickup((551, 515, 10))
        yield from self.dialog("Рабочий день - Завершен")
        yield from self.goal(26)
        yield from self.pickup((540.51, 515.35, 10))
        yield from self.npc()
        yield from self.goal(27)
        yield from self.pickup((536, 515, 10))
        self.rpc(RPC.SCR_SET_PLAYER_POS, "3f", *MINE)
        yield from self.goal(28)
        yield from self.board()
        yield from self.drive(28)
        yield from self.goal(29)
        yield from self.skip_trip(29)
        yield from self.expect(RPC.EXIT_VEHICLE, pack("<H", CAR))
        yield from self.npc(uncle=True)
        yield from self.dialog("Награда")
        yield from self.goal(30)
        yield from self.expect(RPC.PICKED_UP_INTERACT, pack("<IB", 14, 2))
        self.ui(127, o=1, cdata=[{"id": i} for i in (1, 2, 3, 4)])
        yield from self.expect(127, {"cmd": 8, "pg": 1, "vn": [4, 2, 3, 1]})
        yield from self.expect(127, {"cmd": 4, "id": 4, "pg": 1})
        self.ui(128, o=1)
        yield from self.expect(128, {"c": 2})
        self.ui(73, bcc=0, cc=1)
        yield from self.expect(73, {"cs": 2, "t": 2, "type": 1})
        self.ui(73, t=2, pr=[22, 23])
        yield from self.expect(73, {"bt1": [22, 23], "t": 3})
        self.ui(73, bcc=1)
        yield from self.expect(73, {"d": 1, "t": 4})
        self.assertFalse(self.driver.complete)
        self.ui(13, o=1, i="Вы получили 20 000 ₽")
        yield
        self.assertTrue(self.driver.complete)

    def test_story_flow(self):
        self.now = 1
        self.seen, self.answers, self.shop_reports = [], deque(), set()
        self.walk_pos = self.car_pos = None
        self.car_frames = 0
        signals, timers, errors = {}, deque(), []
        script = self.story()

        def driver(routes, log, interact):
            self.routes = routes
            routes.clock = lambda: self.now
            self.driver = SlavaTutorial(routes, log, interact, clock=routes.clock)
            return self.driver

        def connect(session):
            self.session = session
            session.protocol.send_with_header = self.capture
            session.connected = True
            session.registration.clock = lambda: self.now
            return True

        def boarding_timer(target, daemon):
            # Run PyRakBR's normal delayed driver-seat transition on virtual time.
            return SimpleNamespace(start=lambda: timers.append((self.now + 3, target)))

        def advance(_delay):
            try:
                for _ in range(5):  # Five 50 Hz network ticks per 10 Hz worker iteration.
                    self.now += .02
                    while timers and timers[0][0] <= self.now:
                        timers.popleft()[1]()
                    self.session.registration.tick()
                    self.session.sync.tick()
                next(script)
            except StopIteration:
                signals[signal.SIGTERM](signal.SIGTERM, None)
            except Exception as exc:
                # The worker catches exceptions. Re-raise assertions in the test itself.
                errors.append(exc)
                signals[signal.SIGTERM](signal.SIGTERM, None)

        clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now,
                                sleep=advance, strftime=time.strftime, gmtime=time.gmtime)
        with (
            TemporaryDirectory() as folder,
            patch.dict(os.environ, {"_BBOT_WORKER_PROXY": ""}),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(emitter, "_listeners", {}),
            patch.object(emitter, "_keyed_listeners", {}),
            patch("core.logger.configure"),
            patch("core.logger.info", lambda *a, **kw: None),
            patch("core.logger.dialog", lambda *a, **kw: None),
            patch("bot.Network"),
            patch.object(Bot, "_load_scripts"),
            patch.object(Bot, "close"),
            patch.object(SampSession, "connect", connect),
            patch("samp.api.threading", SimpleNamespace(Thread=boarding_timer)),
            patch("samp.api.time", SimpleNamespace(sleep=lambda _: None)),
            patch("samp.sync.time", clock),
            patch("logic.managers.time", clock),
            patch("logic.movement.time", clock),
            patch("logic.movement.random", random.Random(42)),
            patch.object(rakbot.signal, "signal", signals.__setitem__),
            patch.object(rakbot, "time", clock),
            patch.object(rakbot, "SlavaTutorial", driver),
        ):
            profile = Path(folder) / "account.json"
            profile.write_text(json.dumps({"ip": "192.0.2.1", "port": 7777, "nick": "Test_Story",
                                           "password": "000000"}))
            result = rakbot.worker(profile, "auto", tutorial=True)
            final = json.loads(profile.with_name("status.json").read_text())

        if errors:
            raise errors[0]
        self.assertEqual(result, 0, final["failure"])
        self.assertEqual(self.seen, list(range(1, 31)))
        self.assertEqual(self.shop_reports, {8, 18})
        self.assertEqual(final["tutorial"], "completed")
        self.assertFalse(self.answers)
