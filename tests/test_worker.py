"""Drive the real worker, event dispatcher and status writer without a server."""
from functools import partial
import json
import os
from pathlib import Path
import signal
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
from samp.interfaces import InterfaceID, build_json_packet
from samp.session import SampSession


class WorkerTests(unittest.TestCase):
    def test_auto_tutorial_handles_npc_and_kiosk_once(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        profile = Path(temp.name) / "account.json"
        password = "777777"
        profile.write_text(json.dumps({
            "ip": "192.0.2.1", "port": 7777, "nick": "Test_Profile", "password": password,
        }))
        status = profile.with_name("status.json")
        state = profile.with_name("state.json")
        snapshots = {}
        signals = {}
        clock = Mock(wraps=time)
        clock.monotonic.return_value = 0
        outgoing = Mock()
        session = None

        def ui(gui, **data):
            session.handler.process_packet({"type": "packet", "data": build_json_packet(gui, data)})

        def npc():
            ui(InterfaceID.NPC_DIALOG, o=1, n="Дядя Слава | Обучение", d="Пример " + password,
               b=[{"bn": "Хорошо", "bk": 12}])

        def kiosk():
            ui(InterfaceID.QUEST_TASK, o=1, mq="Перекусить в уличном киоске")
            ui(InterfaceID.SHOP_FOOD, o=1, m=100000)

        def connect(client):
            nonlocal session
            session = client
            session.protocol.send_with_header = outgoing
            session.connected = True
            session.registration.state = "submitted"
            session._emit_callback("OnSetPosition", 0.0, 0.0, 0.0)
            ui(InterfaceID.QUEST_TASK, o=1, mq="Подойти к дяде Славе")
            npc()
            return True

        def advance(_delay):
            # One simulated second per iteration. Detailed reports refresh every three.
            now = clock.monotonic.return_value
            snapshots[now] = (status.read_text(), state.read_text())
            clock.monotonic.return_value += 1
            if now == 3:
                npc()  # Duplicate after the initial reply.
            elif now in (7, 9):
                kiosk()  # A repeated objective and menu must not buy another meal.
            elif now == 12:
                ui(InterfaceID.QUEST_TASK, o=1, mq="Вернуться к дяде Славе")
            elif now >= 15:
                signals[signal.SIGTERM](signal.SIGTERM, None)

        clock.sleep.side_effect = advance
        driver = partial(rakbot.SlavaTutorial, clock=clock.monotonic)
        # A normal worker owns an entire process and shuts down its event pool on exit.
        with (
            patch.dict(os.environ, {"_BBOT_WORKER_PROXY": ""}),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(emitter, "_listeners", {}),
            patch.object(emitter, "_keyed_listeners", {}),
            patch("core.logger.configure"),
            patch("bot.Network"),
            patch.object(Bot, "_load_scripts"),
            patch.object(Bot, "close"),
            patch.object(SampSession, "connect", connect),
            patch.object(rakbot.signal, "signal", signals.__setitem__),
            patch.object(rakbot, "time", clock),
            patch.object(rakbot, "SlavaTutorial", driver),
        ):
            result = rakbot.worker(profile, "auto", tutorial=True)

        final = json.loads(status.read_text())
        self.assertEqual(result, 0, final["failure"])
        self.assertEqual(final["state"], "stopped")
        self.assertEqual(json.loads(state.read_text()), {"state": "stopped", "in_world": False})
        for raw, summary in [*snapshots.values(), (status.read_text(), state.read_text())]:
            self.assertNotIn(password, raw + summary)
        for second, stage in ((3, 1), (12, 2), (15, 3)):
            raw, summary = snapshots[second]
            self.assertEqual(json.loads(raw)["tutorial_stage"], stage)
            self.assertEqual(json.loads(summary), {"state": "submitted", "in_world": True})
        self.assertIn("[скрыто]", snapshots[3][0])
        self.assertEqual(final["tutorial_task"], "Вернуться к дяде Славе")
        self.assertFalse(final["tutorial_paused"])
        # Exactly these two UI responses, with no RPC for /stopq.
        self.assertEqual([call.args[0] for call in outgoing.call_args_list], [
            build_json_packet(InterfaceID.NPC_DIALOG, {"bk": 12}),
            build_json_packet(InterfaceID.SHOP_FOOD, {"r": 8, "t": 1}),
        ])
