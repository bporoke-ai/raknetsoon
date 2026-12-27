"""One continuous tutorial session. Only vehicle frame playback is skipped."""
import sys
import unittest
from unittest.mock import Mock, patch

import rakbot
from slava import SlavaTutorial
from tutorial_routes import TutorialRoutes


class StoryTest(unittest.TestCase):
    def setUp(self):
        path = patch.object(sys, "path", [str(rakbot.ENGINE), *sys.path])
        path.start()
        self.addCleanup(path.stop)
        self.now = 0
        self.api = Mock()
        self.api.session.connected = True
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbotposition.return_value = (0, 0, 0)
        self.api.getbottargetposition.return_value = None
        self.api.getallpickups.return_value = {}
        self.api.getbotvehicle.return_value = {"vehicle_id": 25}
        self.api.GetDialog.return_value = None
        self.routes = TutorialRoutes(Mock(), clock=lambda: self.now)
        self.bot = SlavaTutorial(self.routes, Mock(), Mock(), clock=lambda: self.now)

    def send(self, gui, **data):
        self.bot.ui(self.api, gui, data)

    def goal(self, stage, text):
        self.send(39, o=1, mq=text)
        self.assertEqual(self.bot.stage, stage, text)

    def tick(self, dt=1, **kwargs):
        self.now += dt
        self.bot.tick(self.api, dialog_open=bool(self.api.GetDialog()), **kwargs)

    def expect(self, *messages):
        replies = self.api.session.send_json
        self.assertEqual([c.args for c in replies.call_args_list], list(messages), self.bot.stage)
        replies.reset_mock()

    def exchange(self, gui, event, reply, delay=2):
        self.send(gui, **event)
        self.tick(delay)
        self.expect((gui, reply))

    def pickup(self, x, y, z):
        key = 100 + self.bot.stage
        self.api.getbotposition.return_value = (x, y, z)
        self.api.getallpickups.return_value = {key: dict(x=x, y=y, z=z)}
        self.api.SendPickup.reset_mock()
        self.tick()
        if self.bot.stage in (8, 18):
            self.tick(0.11)
        self.api.SendPickup.assert_called_once_with(key)

    def dialog(self, title, item="", row=-1):
        self.api.GetDialog.return_value = dict(dialog_id=88, updated_at=self.now)
        info = "Вода\n2. Аптечка\nЕда\nЧай\nКофе\n6. Ремонтный набор" if item else ""
        self.bot.dialog(88, 2 if item else 0, title, info, self.now)
        if item:
            for _ in range(4):
                self.tick(0.31)
            self.assertGreaterEqual(self.api.SendPickup.call_count, 5)
            if row == 1:
                self.expect((13, dict(c=13, t=1, s=-1, b=1)))
            else:
                self.expect()
        self.tick(2)
        self.expect((10, dict(r=1, i=item, l=row)))
        self.api.GetDialog.return_value = None

    def enter(self, section):
        x, y, z = self.routes.start_position(section)
        self.api.getbotposition.return_value = (x, y, z)
        self.api.getallvehicles.return_value = {25: dict(x=x, y=y, z=z, health=900)}
        self.api.setbotvehicle.reset_mock()
        self.tick()
        self.api.setbotvehicle.assert_called_once_with(25)
        self.api.getbotsyncstate.return_value = "vehicle"

    def arrive(self, section, exit_car=False):
        self.tick()
        self.assertEqual(self.routes.section, section)
        self.routes.completed.add(section)
        if exit_car:
            self.exit_car()

    def exit_car(self):
        self.api.setbotvehicle.reset_mock()
        self.tick()
        self.api.setbotvehicle.assert_called_once_with(0)
        self.api.getbotsyncstate.return_value = "onfoot"

    def skip(self, section):
        self.exchange(13, dict(o=1, t=5, s=71, k="Да"), dict(c=13, t=0, s=71, b=0))
        self.assertFalse(self.bot.trip_accepted)
        self.send(13, **{"not": 1})
        self.assertTrue(self.bot.trip_accepted)
        self.arrive(section)

    def test_from_uncle_to_gift(self):
        self.goal(1, "Подойти к дяде Славе")
        self.exchange(76, dict(o=1), dict(t=1))
        self.exchange(63, dict(o=1, b=[dict(bk=11)]), dict(bk=11), 3)
        self.goal(2, "Перекусить в уличном киоске")
        self.pickup(2744.19, -2429.08, 21)
        self.exchange(3, dict(o=1, m=100000), dict(r=8, t=1))
        self.goal(3, "Вернуться к дяде Славе")
        self.exchange(63, dict(t=1, b=[dict(bk=1)]), dict(bk=1), 3)
        self.goal(4, "Подойти к парковке автомобилей")
        self.pickup(2747.95, -2424.09, 21)
        self.exchange(10, dict(o=1, c="Вызов транспорта"), dict(r=1, i="1.", l=0))
        self.goal(5, "Сядьте в свою ласточку")
        self.enter(7)
        self.goal(6, "Заведите двигатель автомобиля")
        self.tick(2)
        self.expect((13, dict(c=13, t=0, s=3, b=2)))
        self.goal(7, "Отправиться в магазин '24/7'")
        self.exchange(65, dict(o=1, t=2), dict(b=1, t=2))
        self.exchange(114, dict(o=1, d=3, t="Алло"), dict(c=1), 3)
        self.arrive(7, exit_car=True)
        self.assertTrue(self.routes.call_done)

        self.goal(8, "Купить аптечку")
        self.pickup(1547.13, 414.24, 1001.04)
        self.dialog("Магазин 24/7", "2. Аптечка", 1)
        self.send(87, o=1, id=22)
        self.goal(9, "Откройте инвентарь и примените аптечку")
        self.tick()
        self.api.open_inventory.assert_called_once()
        self.tick()
        self.expect((87, dict(c=1)))
        self.exchange(33, dict(o=1, i=0, it=[22]), dict(ga=22, os=1, s=1, t=19), 3)
        self.goal(10, "Выйти из магазина")
        self.tick()
        self.expect((33, dict(t=16)))
        self.pickup(1544.05, 416.30, 1001.04)
        self.goal(11, "Сесть в автомобиль")
        self.enter(12)
        self.goal(12, "Отправиться в Стайлинг-центр")
        self.arrive(12)
        self.routes.interior_changed(1)
        self.exchange(28, dict(o=1), dict(t=1, d="FF840410", m=-1), 5)
        self.exchange(28, dict(c=1), dict(t=0))
        self.routes.interior_changed(0)
        self.goal(13, "Ехать на заправку")
        self.arrive(13)
        self.goal(14, "Заправить автомобиль")
        self.exchange(2, dict(o=1, m=30), dict(f=1, t=0, v=30))
        self.goal(15, "Отъехать от заправки")
        self.arrive(15)
        self.goal(16, "Купить канистру с бензином")
        self.exit_car()
        self.pickup(2241.57, -1783.60, 10)
        self.dialog("Покупка канистры")
        self.goal(17, "Войти в магазин '24/7'")
        self.pickup(2241.66, -1796.44, 10)
        self.goal(18, "Купить ремонтный набор")
        self.pickup(1547.13, 414.24, 1001.04)
        self.dialog("Магазин 24/7", "6. Ремонтный набор", 5)
        self.exchange(87, dict(o=1, id=24), dict(c=1))
        self.goal(19, "Выйти из магазина '24/7'")
        self.pickup(1544.05, 416.30, 1001.04)
        self.exchange(13, dict(o=1, i="Цель изменена", b=1), dict(c=13, t=1, s=-1, b=0))

        self.goal(20, "Сесть в автомобиль")
        self.enter(20)
        self.goal(21, "Отправиться в Арзамас")
        self.arrive(20)
        self.goal(22, "Отправиться к шахте")
        self.skip(22)
        self.goal(23, "Войти в шахту")
        self.exit_car()
        self.exchange(63, dict(o=1, b=[dict(bk=2)]), dict(bk=2))
        self.goal(24, "Переодеться в рабочую форму")
        self.pickup(540.51, 515.35, 10)
        self.dialog("Работа шахтера")
        self.tick(checkpoint=(545, 515, 10, 2))
        self.assertEqual(self.api.MoveToCoord.call_args.args, (545, 515, 10))
        self.exchange(31, dict(o=1, g=1, p_max=100), dict(t=1), 10)
        self.exchange(31, dict(o=1, g=2), dict(s=1))
        self.goal(25, "Сдайте руду на ленту")
        self.dialog("Рабочий день - Завершен")
        self.goal(26, "Уволиться с работы и сдать форму")
        self.exchange(63, dict(o=1, b=[dict(bk=0), dict(bk=1)]), dict(bk=0))
        self.goal(27, "Выйти из шахты")
        self.exchange(31, dict(o=1, h="Задание выполнено"), dict(c=1))
        self.goal(28, "Сесть в автомобиль")
        self.enter(28)
        self.arrive(28)
        self.goal(29, "Вернуться к дяде Славе")
        self.skip(29)
        self.exit_car()
        self.exchange(76, dict(o=1), dict(t=1), 3)
        self.exchange(63, dict(o=1, b=[dict(bk=1)]), dict(bk=1))
        self.dialog("Награда")

        self.goal(30, "Нажми [Получить], чтобы открыть свой подарок")
        self.api.session._sender.send.reset_mock()
        self.tick()
        self.api.session._sender.send.assert_called_once()
        self.exchange(127, dict(o=1, cdata=[dict(id=n) for n in range(1, 5)]),
                      dict(cmd=8, pg=1, vn=[4, 2, 3, 1]))
        self.tick()
        self.expect((127, dict(cmd=4, id=4, pg=1)))
        self.exchange(128, dict(o=1), dict(c=2), 4)
        self.exchange(73, dict(bcc=0, cc=1), dict(cs=2, t=2, type=1), 5)
        self.exchange(73, dict(t=2, pr=[22, 23]), dict(bt1=[22, 23], t=3), 6)
        self.exchange(73, dict(bcc=1), dict(d=1, t=4))
        self.send(13, o=1, s=91, b=1)
        self.send(13, o=1, b=2, i="100 опыта")
        self.tick(8)
        self.tick()
        self.expect((13, dict(c=13, t=1, s=91, b=1)), (13, dict(c=13, t=1, s=-1, b=2)))
        self.assertFalse(self.bot.complete)
        self.send(13, o=1, i="Вы получили 20000 ₽")
        self.assertEqual(self.bot.state, "completed")
        self.exchange(127, dict(o=1), dict(c=1))
