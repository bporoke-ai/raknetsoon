"""Drive the real worker, event dispatcher and status writer without a server."""
from functools import partial
import json
import os
from pathlib import Path
import signal
import struct
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import rakbot

if str(rakbot.ENGINE) not in sys.path:
    sys.path.insert(0, str(rakbot.ENGINE))

from bot import Bot
from logic.events import emitter
from slava import REPAIR_SHOP_STATUS
from samp.constants import PacketID, RPC
from samp.packets import PacketBuilder, RPCBuilder
from samp.interfaces import InterfaceID, build_json_packet
from samp.session import SampSession


class WorkerTests(unittest.TestCase):
    def run_worker(self, scenario, duration, step=1, *, mode="auto", resume_stage=None,
                   tutorial=True, queued=False):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        profile = Path(temp.name) / "account.json"
        password = "777777"
        profile.write_text(json.dumps({
            "ip": "192.0.2.1", "port": 7777, "nick": "Test_Profile", "password": password,
        }))
        status = profile.with_name("status.json")
        state = profile.with_name("state.json")
        self.progress = profile.with_name("tutorial_stage.txt")
        if resume_stage is not None:
            self.progress.write_text(str(resume_stage))
        snapshots = {}
        signals = {}
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 0
        outgoing = Mock()
        session = None

        def ui(gui, **data):
            session.handler.process_packet({"type": "packet", "data": build_json_packet(gui, data)})

        def rpc(code, payload):
            packet = PacketBuilder.rpc(RPCBuilder.create(code, payload))
            session.handler.process_packet({"type": "packet", "data": packet})

        def packets():
            return [call.args[0] for call in outgoing.call_args_list]

        def connect(client):
            nonlocal session
            session = client
            session.protocol.send_with_header = outgoing
            session.connected = True
            session.registration.clock = clock.monotonic
            if mode == "auto" and not queued:
                session.registration.state = "submitted"
            scenario(0, ui, rpc, packets(), session)
            if queued:
                # The worker must publish the position before connect() returns.
                self.assertEqual(json.loads(state.read_text()), {
                    "state": "server_queue", "in_world": False, "server_queue_position": 22,
                })
            return True

        def advance(_delay):
            # Round simulated time to keep event timestamps stable across 0.1s ticks.
            now = clock.monotonic.return_value
            snapshots[now] = (status.read_text(), state.read_text())
            clock.monotonic.return_value = round(now + step, 3)
            if now >= duration:
                signals[signal.SIGTERM](signal.SIGTERM, None)
            else:
                session.registration.tick()
                scenario(clock.monotonic.return_value, ui, rpc, packets(), session)

        clock.sleep.side_effect = advance
        driver = partial(rakbot.SlavaTutorial, clock=clock.monotonic)
        # A normal worker owns an entire process and shuts down its event pool on exit.
        with (
            patch.dict(os.environ, {"_BBOT_WORKER_PROXY": ""}),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(emitter, "_listeners", {}),
            patch.object(emitter, "_keyed_listeners", {}),
            patch("core.logger.configure"),
            patch("core.logger.dialog"),
            patch("logic.movement.time", clock),
            patch("bot.Network"),
            patch.object(Bot, "_load_scripts"),
            patch.object(Bot, "close"),
            patch.object(SampSession, "connect", connect),
            patch.object(rakbot.signal, "signal", signals.__setitem__),
            patch.object(rakbot, "time", clock),
            patch.object(rakbot, "SlavaTutorial", driver),
        ):
            result = rakbot.worker(profile, mode, tutorial=tutorial)

        final = json.loads(status.read_text())
        self.assertEqual(result, 0, final["failure"])
        self.assertEqual(final["state"], "stopped")
        self.assertEqual(json.loads(state.read_text()), {"state": "stopped", "in_world": False})
        for raw, summary in [*snapshots.values(), (status.read_text(), state.read_text())]:
            self.assertNotIn(password, raw + summary)
        return final, snapshots, packets()

    def test_waits_for_auth_after_a_long_server_queue_in_every_mode(self):
        for mode, tutorial in (("auto", False), ("existing", False), ("auto", True), ("existing", True)):
            with self.subTest(mode=mode, tutorial=tutorial):
                login = mode == "existing"
                code = RPC.SERVER_QUEUE_POSITION

                def scenario(now, ui, rpc, packets, session):
                    if now == 0:
                        rpc(code, struct.pack("<I", 22))
                    elif now == 3:
                        rpc(code, struct.pack("<I", 18))
                    elif now == 68:
                        self.assertEqual(packets, [])
                        rpc(code, struct.pack("<I", 0))
                    elif now == 70:
                        self.assertEqual(packets, [])
                        ui(38, o=1, r=int(login))
                    elif now == 72:
                        ui(38, t=0)

                _, snapshots, packets = self.run_worker(
                    scenario, 73, mode=mode, tutorial=tutorial, queued=True,
                )
                self.assertEqual(json.loads(snapshots[67][1])["server_queue_position"], 18)
                self.assertEqual(json.loads(snapshots[68][1])["state"], "idle")
                self.assertEqual(json.loads(snapshots[71][1])["state"], "logging_in" if login else "registering")
                expected = {"t": 6, "s": "777777", "r": 0} if login else {"t": 1, "s": "", "p": "777777"}
                self.assertEqual(packets[0], build_json_packet(38, expected))

    def test_existing_account_waits_for_current_goal_then_resumes_after_mine(self):
        def scenario(now, ui, rpc, packets, session):
            if now == 0:
                ui(38, o=1, r=1)
            elif now == 1:
                ui(38, t=0)
                ui(50, o=1, m=["bad", -7, 4, 9])
            elif now == 2:
                ui(50, o=1, m=["bad", -7, 4, 9])
            elif now == 3:
                ui(50, c=1)
            elif now == 4:
                ui(39, mq="Сесть в автомобиль")

        final, snapshots, packets = self.run_worker(scenario, 7, mode="existing", resume_stage=27)
        self.assertEqual(packets, [
            build_json_packet(38, {"t": 6, "s": "777777", "r": 0}),
            build_json_packet(50, {"t": 4}),
        ])
        self.assertEqual(json.loads(snapshots[3][0])["tutorial_stage"], 0)
        self.assertEqual(final["tutorial_stage"], 28)
        self.assertEqual(final["tutorial_task"], "Сесть в автомобиль")
        self.assertEqual(rakbot.saved_stage(self.progress), 28)

    def test_saved_progress_cannot_override_the_server_task(self):
        def scenario(now, ui, rpc, packets, session):
            if now == 0:
                ui(38, o=1, r=1)
            if now == 1:
                ui(38, t=0)
                ui(39, o=1, mq="Подойти к дяде Славе")
                ui(39, c=1)
                ui(63, o=1, n="Дядя Слава", b=[{"bk": 11}])
            if now == 5:
                ui(63, c=1)
                ui(39, mq="Перекусить в уличном киоске")

        final, _, packets = self.run_worker(scenario, 7, mode="existing", resume_stage=30)
        self.assertEqual(final["tutorial_stage"], 2)
        self.assertEqual(rakbot.saved_stage(self.progress), 2)
        self.assertEqual(packets[1:], [build_json_packet(63, {"bk": 11})])

    def test_auto_tutorial_handles_npc_and_kiosk_once(self):
        def scenario(now, ui, rpc, packets, session):
            if now == 0:
                session._emit_callback("OnSetPosition", 0.0, 0.0, 0.0)
                ui(InterfaceID.QUEST_TASK, o=1, mq="Подойти к дяде Славе")
            if now in (0, 4):
                ui(InterfaceID.NPC_DIALOG, o=1, n="Дядя Слава | Обучение", d="Пример 777777",
                   b=[{"bn": "Хорошо", "bk": 12}])
            elif now in (8, 10):
                ui(InterfaceID.QUEST_TASK, o=1, mq="Перекусить в уличном киоске")
                ui(InterfaceID.SHOP_FOOD, o=1, m=100000)
            elif now == 13:
                ui(InterfaceID.QUEST_TASK, o=1, mq="Вернуться к дяде Славе")

        final, snapshots, packets = self.run_worker(scenario, 15)
        for second, stage in ((3, 1), (12, 2), (15, 3)):
            raw, summary = snapshots[second]
            self.assertEqual(json.loads(raw)["tutorial_stage"], stage)
            self.assertEqual(json.loads(summary), {"state": "submitted", "in_world": True})
        self.assertIn("[скрыто]", snapshots[3][0])
        self.assertEqual(final["tutorial_task"], "Вернуться к дяде Славе")
        self.assertFalse(final["tutorial_paused"])
        # Exactly these two UI responses, with no RPC for /stopq.
        self.assertEqual(packets, [
            build_json_packet(InterfaceID.NPC_DIALOG, {"bk": 12}),
            build_json_packet(InterfaceID.SHOP_FOOD, {"r": 8, "t": 1}),
        ])

    def test_kiosk_walk_missing_first_response_replaced_pickup_then_menu(self):
        x, y, z = 2744.19, -2429.08, 21.0
        first = PacketBuilder.rpc_build("picked_up_pickup", 73)
        second = PacketBuilder.rpc_build("picked_up_pickup", 81)
        interact = PacketBuilder.rpc_build("picked_up_interact", 18)
        meal = build_json_packet(3, {"r": 8, "t": 1})
        replaced = opened = finished = False

        def scenario(now, ui, rpc, packets, session):
            nonlocal replaced, opened, finished
            if now == 0:
                rpc(RPC.SCR_SET_PLAYER_POS, struct.pack("<fff", x - 5, y, z))
                rpc(RPC.SCR_SET_MAP_ICON, struct.pack("<HfffBIB", 1, x, y, z, 85, 0, 0))
                rpc(RPC.CREATE_PICKUP, struct.pack("<iiifff", 73, 19132, 23, x, y, z))
                ui(39, o=1, mq="Перекусить в уличном киоске")
                return
            # Exercise PyRakBR's actual walking code, serializer and server stream cache.
            session.sync.send_player_sync()
            if first in packets and not replaced:
                self.assertAlmostEqual(session.players.bot.x, x, delta=.25)
                self.assertNotIn(meal, packets)
                rpc(RPC.DESTROY_PICKUP, struct.pack("<i", 73))
                rpc(RPC.CREATE_PICKUP, struct.pack("<iiifff", 81, 19132, 23, x, y, z))
                ui(39, o=1)  # Partial HUD refresh must not erase the active task.
                replaced = True
            if second in packets and not opened:
                self.assertNotIn(meal, packets)
                ui(3, o=1, m=100000)
                ui(3, o=1, m=100000)
                opened = True
            elif meal in packets and not finished:
                ui(39, o=1, mq="Вернуться к дяде Славе")
                finished = True

        final, _, packets = self.run_worker(scenario, 12, step=.1)
        actions = [p for p in packets if p[0] != PacketID.PLAYER_SYNC]
        self.assertEqual(actions, [first, interact, second, meal], final["tutorial_trace"])
        self.assertEqual(final["tutorial_stage"], 3)
        self.assertFalse(final["tutorial_paused"])

    def test_repair_purchase_with_live_dialog_and_exit(self):
        counter = PacketBuilder.rpc_build("picked_up_pickup", 71)
        exit_shop = PacketBuilder.rpc_build("picked_up_pickup", 72)
        status = PacketBuilder.rpc(RPCBuilder.create(413, REPAIR_SHOP_STATUS))
        purchase = build_json_packet(10, {"r": 1, "i": "6. Ремонтный набор", "l": 5})
        cinematic = build_json_packet(76, {"t": 1})
        hint = build_json_packet(87, {"c": 1})
        notice = build_json_packet(13, {"c": 13, "t": 1, "s": -1, "b": 0})

        def short(text):
            data = text.encode()
            return bytes([len(data)]) + data

        rows = ("Товар\tЦена\n1. Вода\n2. Аптечка\n3. Еда\n4. Чипсы\n5. Сок\n"
                "6. Ремонтный набор\t500").encode()
        dialog = (struct.pack("<HB", 88, 5) + short("Магазин 24/7") + short("Купить")
                  + short("Назад") + struct.pack("<I", len(rows)) + rows)
        opened = bought = None

        def scenario(now, ui, rpc, packets, session):
            nonlocal opened, bought

            def position_and_pickup(key, x, y):
                xyz = struct.pack("<fff", x, y, 1001.04)
                rpc(RPC.SCR_SET_PLAYER_POS, xyz)
                rpc(RPC.CREATE_PICKUP, struct.pack("<iii", key, 19132, 23) + xyz)

            if now == 0:
                ui(76, o=1, ur="cin_ftue_intro")
            elif now == 3:
                ui(39, o=1, mq="Купить ремонтный набор")
                position_and_pickup(71, 1547.13, 414.24)
            elif opened is None and counter in packets:
                self.assertEqual(packets.count(counter), 1)
                opened = now
                rpc(RPC.SCR_DIALOG_BOX, dialog)
            elif opened is not None and round(now - opened, 1) == 0.5:
                rpc(RPC.SCR_DIALOG_BOX, dialog)
            elif bought is None and purchase in packets:
                bought = now
                ui(87, o=1, id=24)
            elif bought is not None and round(now - bought, 1) == 0.1:
                ui(39, o=1, mq="Выйти из магазина '24/7'")
                ui(13, o=1, i="Цель изменена", b=1)
                position_and_pickup(72, 1544.05, 416.30)

        final, _, packets = self.run_worker(scenario, 18, step=0.1)
        self.assertEqual(packets.count(purchase), 1, final["tutorial_trace"])
        self.assertGreaterEqual(packets[:packets.index(purchase)].count(counter), 5)
        self.assertIn(status, packets[:packets.index(purchase)])
        self.assertEqual(packets.count(cinematic), 1)
        self.assertLess(packets.index(cinematic), packets.index(counter))
        self.assertEqual(packets.count(hint), 1)
        self.assertEqual(packets.count(notice), 1)
        self.assertLess(packets.index(hint), packets.index(notice))
        self.assertIn(exit_shop, packets[packets.index(purchase):])
        self.assertEqual(final["tutorial_stage"], 19)
        self.assertFalse(final["tutorial_paused"])
        self.assertFalse(set(packets) - {cinematic, counter, status, purchase, hint, notice, exit_shop})
