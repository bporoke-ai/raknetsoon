"""Simulate quest UI, local movement and the server's task updates. No network."""
import sys
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

import main
import rakbot
from slava import GOALS, SlavaTutorial, shop_choice
from tutorial_routes import TutorialRoutes


class TutorialTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.log = []
        self.api = Mock()
        self.api.session.connected = True
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbotposition.return_value = (0, 0, 0)
        self.api.getbottargetposition.return_value = None
        self.api.getallpickups.return_value = {}
        self.api.getallvehicles.return_value = {}
        self.api.getbotvehicle.return_value = {"vehicle_id": 25}
        self.api.setbotvehicle.return_value = True
        self.api.GetDialog.return_value = None
        self.api.MoveToCoord.return_value = 41
        self.routes = TutorialRoutes(self.log.append, clock=lambda: self.now)
        self.interact = Mock()
        self.driver = SlavaTutorial(self.routes, self.log.append, self.interact, clock=lambda: self.now)
        modules = patch.object(sys, "path", [str(rakbot.ENGINE), *sys.path])
        modules.start()
        self.addCleanup(modules.stop)

    def send(self, gui, **data):
        self.driver.ui(self.api, gui, data)

    def goal(self, i):
        self.send(39, o=1, mq=GOALS[i - 1])
        self.assertEqual(self.driver.stage, i)

    def tick(self, dt=1, **options):
        self.now += dt
        self.driver.tick(self.api, **options)

    @property
    def replies(self):
        return [call.args for call in self.api.session.send_json.call_args_list]

    def test_all_stages_and_duplicate_goal_messages(self):
        for i in range(1, 31):
            self.goal(i)
            self.send(39, o=1, mq="{A0B1C2}" + GOALS[i - 1].upper().replace("'", '"'))
            self.assertEqual(self.driver.stage, i)
            self.send(39, c=1)
            self.assertEqual(self.driver.stage, 0)
            self.goal(i)
        self.driver.reset()
        self.goal(3)
        self.assertEqual(self.driver.progress, 3)

    def test_repeated_npc_event_does_not_postpone_or_duplicate_response(self):
        self.goal(1)
        for _ in range(10):
            self.send(63, o=1, n="Дядя Слава | Обучение", d="Привет!", b=[{"bk": 11}])
            self.tick()
        self.assertEqual(self.replies, [(63, {"bk": 11})])
        self.send(63, o=1, n="Дядя Слава", d="Дальше", b=[{"bk": 1}])
        self.send(63, c=1)
        self.tick(10)
        self.assertEqual(len(self.replies), 1)

    def test_returning_player_can_identify_a_repeated_goal_by_position(self):
        for stage, section in ((11, 12), (20, 20), (28, 28), (29, 29)):
            with self.subTest(stage=stage):
                self.driver.reset()
                self.api.getbotposition.return_value = self.routes.start_position(section)
                self.goal(stage)

    def test_task_updates_without_open_flag_and_style_close_across_transition(self):
        self.send(39, mq="Отправиться в магазин 24/7")
        self.assertEqual(self.driver.stage, 7)
        self.send(39, mq="Отправиться в стайлинг центр")
        self.assertEqual(self.driver.stage, 12)
        self.send(28, c=1)
        self.goal(13)
        self.tick()
        self.send(28, c=1)
        self.tick()
        self.assertEqual(self.replies, [(28, {"t": 0})])

    def test_hidden_panel_keeps_the_prize_but_a_price_does_not_complete_the_story(self):
        self.goal(30)
        self.tick()
        self.send(39, c=1)
        self.send(127, o=1, cdata=[{"id": i} for i in (1, 2, 3, 4)])
        self.tick()
        self.tick()
        self.send(73, bcc=0, cc=1)
        self.tick(5)
        self.assertEqual([gui for gui, _ in self.replies], [127, 127, 73])
        for message in ("Баланс 20 000 ₽", "Цена 20000", "Вы не получили 20 000 ₽",
                        "Вы получили 120 000 ₽", "Получите 20000 за задание"):
            self.send(13, o=1, i=message)
            self.assertFalse(self.driver.complete, message)
        self.send(13, o=1, i="Начислено 20\u00a0000 ₽")
        self.assertEqual(self.driver.state, "completed")

    def test_invalid_or_unrelated_npc_is_ignored(self):
        self.goal(1)
        for buttons in ([], [{"bk": "foo"}], None, [None], [{"bk": 0}, {"bk": 1}]):
            self.send(63, o=1, n="Дядя Слава", b=buttons)
            self.tick(4)
        self.send(63, o=1, n="Продавец", b=[{"bk": 2}])
        self.tick(5)
        self.assertEqual(self.replies, [])

    def test_stale_action_cancelled_on_manual_control_unknown_goal_and_disconnect(self):
        self.goal(2)
        for reason in ("manual", "unknown", "reset"):
            self.send(3, o=1, m=100000)
            if reason == "manual":
                self.driver.control(self.api, "walk")
            elif reason == "unknown":
                self.send(39, o=1, mq="Неизвестное задание")
            else:
                self.driver.reset()
            self.tick(3)
            self.assertFalse(self.replies)
            self.goal(1)
            self.goal(2)

    def test_pause_resume_and_authorization(self):
        self.goal(2)
        self.send(3, o=1, m=100000)
        self.tick(2, active=False)
        self.driver.control(self.api, "tutorial_pause")
        self.tick(2)
        self.assertEqual(self.driver.state, "paused")
        self.assertFalse(self.replies)
        self.driver.control(self.api, "tutorial_resume")
        self.tick()
        self.assertEqual(self.replies, [(3, {"r": 8, "t": 1})])

    def test_walk_and_unique_live_pickup(self):
        self.goal(2)
        self.api.getbotposition.return_value = (2740, -2429, 21)
        self.api.getallpickups.return_value = {77: dict(x=2744.19, y=-2429.08, z=21)}
        self.tick(frozen=True)
        self.api.MoveToCoord.assert_not_called()
        self.tick()
        self.assertEqual(self.api.MoveToCoord.call_args.args, (2744.19, -2429.08, 21))
        self.api.getbotposition.return_value = (2744.19, -2429.08, 21)
        self.tick()
        self.tick()
        self.api.SendPickup.assert_called_once_with(77)

    def test_kiosk_with_delayed_stream_and_no_menu_has_bounded_retries(self):
        self.goal(2)
        point = (2744.19, -2429.08, 21)
        self.api.getbotposition.return_value = (2741, -2429, 21)
        self.tick(checkpoint=(2750, -2413, 21, 1))  # Previous task's marker
        self.assertEqual(self.api.MoveToCoord.call_args.args, point)
        self.api.getbotposition.return_value = point
        self.tick()
        self.api.SendPickup.assert_not_called()
        self.api.getallpickups.return_value = {10: {"x": point[0], "y": point[1], "z": 21}}
        for _ in range(32):
            self.tick(.5)
        self.assertEqual(self.api.SendPickup.call_count, 3)
        self.interact.assert_called_once_with(self.api)
        self.assertEqual(self.driver.state, "kiosk_pickup_failed")
        self.assertEqual(self.replies, [])
        self.driver.control(self.api, "tutorial_pickup")
        self.assertEqual(self.api.SendPickup.call_count, 4)
        self.assertFalse(self.driver.manual)
        self.send(3, o=1, m="100000")
        self.assertEqual(self.driver.state, "kiosk_menu_open")
        self.tick()
        self.send(3, o=1, m=100000)
        self.tick(10)
        self.assertEqual(self.api.SendPickup.call_count, 4)
        self.assertEqual(self.replies, [(3, {"r": 8, "t": 1})])

    def test_kiosk_ignores_distant_objects_and_respects_pause_and_menu_close(self):
        self.goal(2)
        self.api.getbotposition.return_value = (2744.19, -2429.08, 21)
        self.api.getallpickups.return_value = {99: {"x": 2747.95, "y": -2424.09, "z": 21}}
        self.tick()
        self.driver.control(self.api, "tutorial_pause")
        self.tick(10)
        self.api.SendPickup.assert_not_called()
        self.interact.assert_not_called()
        with self.assertRaises(ValueError):
            self.driver.control(self.api, "tutorial_interact")
        self.driver.control(self.api, "tutorial_resume")
        self.send(3, o=1, m=100000)
        self.send(3, c=1)
        self.tick(2)
        self.assertFalse(self.driver.block_movement)
        self.assertEqual(self.replies, [])
        self.goal(3)
        self.send(3, o=1, m=100000)
        self.tick(5)
        self.assertEqual(self.replies, [])

    def test_freeze_stops_own_walk_and_unfreeze_allows_retry(self):
        self.goal(4)
        checkpoint = (5, 0, 0, 1)
        self.tick(checkpoint=checkpoint)
        self.tick(frozen=True, checkpoint=checkpoint)
        self.api.StopMoveToCoord.assert_called_once_with(41)
        self.tick(checkpoint=checkpoint)
        self.assertEqual(self.api.MoveToCoord.call_count, 2)

    def test_hiding_and_redisplaying_task_does_not_repeat_purchase(self):
        for _ in range(2):
            self.goal(2)
            self.send(3, o=1, m=100000)
            self.tick(2)
            self.send(39, c=1)
        self.assertEqual(self.replies, [(3, {"r": 8, "t": 1})])

    def test_initial_and_return_interactions_use_new_stage(self):
        icons = {1: {"type": 85, "style": 0, "position": (0, 0, 0)}}
        labels = [{"text": "Дядя Слава Подойдите для взаимодействия", "position": (0, 0, 1)}]
        for stage in (1, 3):
            self.goal(stage)
            for _ in range(3):
                self.tick(icons=icons, labels=labels, frozen=False)
        self.assertEqual(self.interact.call_count, 2)

    def test_shopping_rechecks_dialog_and_uses_actual_row(self):
        self.goal(8)
        self.api.getbotposition.return_value = (1547.13, 414.24, 1001.04)
        self.api.getallpickups.return_value = {12: dict(x=1547.13, y=414.24, z=1001.04)}
        self.tick(0)
        for _ in range(5):
            self.tick(0.31)
        self.assertEqual(self.api.SendPickup.call_count, 5)
        text = "Товар\tЦена\nВода\t100\nЕда\t200\n{FF0123}2. Аптечка\t300"
        self.driver.dialog(88, 5, "Магазин 24/7", text, 1)
        self.api.GetDialog.return_value = {"dialog_id": 88, "updated_at": 2}
        self.tick(1)
        self.tick(2)
        self.assertEqual(self.replies, [])  # No notice or purchase for a stale snapshot.
        self.driver.dialog(88, 5, "Магазин 24/7", text, 2)
        self.tick(.4)
        self.assertEqual(self.replies, [(13, {"c": 13, "t": 1, "s": -1, "b": 1})])
        self.tick(1.1)
        self.assertIn((10, {"r": 1, "i": "2. Аптечка", "l": 2}), self.replies)
        self.send(87, o=1, id=22)
        self.tick(2)
        self.assertIn((87, {"c": 1}), self.replies)
        self.assertIsNone(shop_choice(8, "Банк", text, 5))
        self.assertIsNone(shop_choice(18, "Магазин 24/7", text, 5))

    def test_car_selection_and_call(self):
        self.goal(5)
        x, y, z = self.routes.start_position(7)
        self.api.getbotposition.return_value = (x, y, z)
        car = {"x": x, "y": y, "z": z, "health": 900}
        self.api.getallvehicles.return_value = {25: car, 26: car}
        self.tick()
        self.api.setbotvehicle.assert_not_called()
        self.api.getallvehicles.return_value = {25: car}
        self.tick()
        self.tick()
        self.api.setbotvehicle.assert_called_once_with(25)
        self.goal(6)
        self.tick(2)
        self.assertFalse(self.replies)
        self.api.getbotsyncstate.return_value = "vehicle"
        self.tick()
        self.assertEqual(self.replies[0][1]["s"], 3)
        self.goal(7)
        self.send(65, o=1, t=2)
        self.tick(2)
        self.send(114, o=1, d=3, t="Алло")
        self.tick(1)
        self.assertFalse(self.driver.call_done)
        self.tick(2)
        self.assertTrue(self.driver.call_done)
        self.assertEqual([gui for gui, _ in self.replies], [13, 65, 114])

    def test_shop_requires_five_at_counter_and_restarts_after_stepping_away(self):
        self.goal(18)
        point = (1547.13, 414.24, 1001.04)
        self.api.getallpickups.return_value = {20: {"x": point[0], "y": point[1], "z": point[2]}}
        self.api.getbotposition.return_value = (*point[:2], 21)
        self.tick()
        self.api.SendPickup.assert_not_called()
        self.api.getbotposition.return_value = point
        self.tick()
        self.tick(.05)
        self.api.SendPickup.assert_not_called()
        self.tick(.15)
        self.api.GetDialog.return_value = {"dialog_id": 88, "updated_at": 2}
        self.driver.dialog(88, 2, "Магазин 24/7", "Вода\n6. Ремонтный набор - 500 ₽", 2)
        self.tick(2, dialog_open=True)
        self.assertEqual(self.driver.move.pickups, 2)
        self.assertFalse(self.replies)
        self.api.getbotposition.return_value = (1544, 416, 1001)
        self.tick()
        self.assertEqual(self.driver.move.pickups, 0)
        self.api.getbotposition.return_value = point
        self.tick()
        for _ in range(4):
            self.tick(.31, frozen=True, dialog_open=True)
            self.assertFalse(self.replies)
        self.tick(.31, frozen=True, dialog_open=True)
        self.assertEqual(self.replies, [(10, {"r": 1, "i": "6. Ремонтный набор", "l": 1})])
        before = self.driver.shop_count
        self.tick(5.1)
        self.assertGreater(self.driver.shop_count, before)
        self.assertEqual(self.driver.move.pickups, 5)
        self.assertTrue(any("подсказку 24" in msg for msg in self.log))
        self.assertEqual(len(self.replies), 1)

    def test_closing_or_replacing_shop_menu_releases_movement(self):
        self.goal(8)
        self.driver.dialog(5, 2, "Магазин 24/7", "2. Аптечка", 1)
        self.assertTrue(self.driver.block_movement)
        self.driver.dialog(7, 0, "Другое меню", "", 2)
        self.assertFalse(self.driver.block_movement)
        self.tick(4)
        self.assertFalse(self.replies)
        self.assertIsNone(shop_choice(8, "Магазин 24/7", "2. Аптечка\n2. Аптечка", 2))
        self.assertIsNone(shop_choice(18, "Магазин 24/7", "6. Ремонтный набор премиум", 2))

    def test_medkit_requires_personal_inventory_and_item(self):
        self.goal(9)
        self.tick(1)
        self.api.open_inventory.assert_called_once()
        self.send(33, o=1, i=1, it=[22])
        self.send(33, o=1, i=0, it=[12])
        self.tick(4)
        self.assertFalse(self.replies)
        self.send(33, o=1, i=0, it=[22])
        self.tick(4)
        self.assertEqual(self.replies, [(33, {"ga": 22, "os": 1, "s": 1, "t": 19})])

    def test_styling_and_fuel_are_stage_specific(self):
        self.goal(12)
        self.send(28, o=1)
        self.tick(5)
        self.send(28, c=1)
        self.tick()
        self.send(2, o=1, m=30)
        self.tick(2)
        self.assertEqual(len(self.replies), 2)
        self.goal(14)
        self.send(2, o=1, m="bad")
        self.tick(2)
        self.send(2, o=1, m=30)
        self.tick(2)
        self.assertEqual(self.replies[-1], (2, {"f": 1, "t": 0, "v": 30}))

    def test_trip_requires_prompt_and_ack(self):
        self.goal(22)
        self.send(13, **{"not": 1})
        self.assertFalse(self.driver.trip_accepted)
        self.send(13, o=1, t=5, s=71, k="Да")
        self.tick(2)
        self.assertFalse(self.driver.trip_accepted)
        self.send(13, **{"not": 1})
        self.assertTrue(self.driver.trip_accepted)
        self.goal(28)
        self.assertFalse(self.driver.trip_accepted)

    def test_after_accepting_mine_job_go_to_ore(self):
        self.goal(24)
        self.api.getbotposition.return_value = (540.51, 515.35, 10)
        self.api.getallpickups.return_value = {4: dict(x=540.51, y=515.35, z=10)}
        self.api.GetDialog.return_value = {"dialog_id": 8, "updated_at": 123}
        self.driver.dialog(8, 0, "Работа шахтёра", "", 123)
        self.tick()
        self.tick(checkpoint=(545, 515, 10, 2))
        self.assertEqual(self.api.MoveToCoord.call_args.args, (545, 515, 10))
        self.send(31, o=1, g=1, p_max=50)
        self.tick(10)
        self.send(31, o=1, g=2)
        self.tick(1)
        self.assertEqual(self.replies[-2:], [(31, {"t": 1}), (31, {"s": 1})])

    def test_reward_sequence(self):
        self.goal(30)
        self.tick()
        self.api.session._sender.send.assert_called_once()
        self.send(127, o=1, cdata=[{"id": i} for i in (1, 2, 3, 4)])
        self.tick()
        self.tick()
        self.assertEqual([data["cmd"] for gui, data in self.replies], [8, 4])
        self.send(73, bcc=0, cc=1)
        self.tick(5)
        self.send(73, t=2, pr=[22, 23])
        self.tick(6)
        self.send(73, bcc=1)
        self.tick(2)
        self.assertEqual([data["t"] for gui, data in self.replies if gui == 73], [2, 3, 4])
        self.assertFalse(self.driver.complete)
        self.send(13, o=1, i="Вы получили 20 000 ₽")
        self.assertEqual(self.driver.state, "completed")

    def test_hiding_task_allows_hint_and_completion_windows_but_no_purchase(self):
        self.goal(2)
        self.send(3, o=1, m=100000)
        self.send(87, o=1, id=23)
        self.send(39, c=1)
        self.tick(2)
        self.assertEqual(self.replies, [(87, {"c": 1})])
        self.goal(3)
        self.tick(5)
        self.assertEqual(len(self.replies), 1)
        self.goal(30)
        self.send(13, o=1, i="Начислено 120000")
        self.assertFalse(self.driver.complete)
        self.send(13, o=1, i="Вы получили 20 000 ₽")
        self.send(31, o=1, h="Задание выполнено", m="Награда")
        self.send(39, o=1, mq="Новое задание")
        self.send(127, o=1, rub=20000)
        self.tick(1)
        self.tick(1)
        self.assertEqual(self.replies[1:], [(31, {"c": 1}), (127, {"c": 1})])
        self.assertTrue(self.driver.complete)
        self.api.session._sender.send.assert_not_called()

    def test_final_cinematic_delay_and_repeated_mining(self):
        self.goal(24)
        for _ in range(2):
            self.send(31, o=1, g=1, p_max=100)
            self.tick(9.2)
            self.send(31, o=1, g=2)
            self.tick()
        self.assertEqual(self.replies, [(31, {"t": 1}), (31, {"s": 1})] * 2)
        self.goal(28)
        self.goal(29)
        self.send(76, o=1)
        self.tick(2.1)
        self.assertEqual(len(self.replies), 4)
        self.tick(.2)
        self.assertEqual(self.replies[-1], (76, {"t": 1}))

    def test_status_pause_and_resume_controls(self):
        entry = dict(tutorial_enabled=True, process=SimpleNamespace(poll=lambda: None))
        ctx = SimpleNamespace(bot_data={"batch": "abc"})
        for paused in (False, True):
            details = {"state": "submitted", "tutorial_paused": paused, "tutorial_stage": 22}
            with patch.object(main, "read_status", return_value=details):
                keyboard = main.bot_keyboard(ctx, 1, entry)
            buttons = {b.callback_data for row in keyboard.inline_keyboard for b in row}
            self.assertIn("b:abc:1:tutorial_" + ("resume" if paused else "pause"), buttons)
            self.assertIn("22 из 30", main.tutorial_summary(details, True))
