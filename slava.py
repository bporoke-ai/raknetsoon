"""Event-driven adaptation of rip_dyadya_slava/scripts/tutorial.py for PyRakBR.

Only the worker loop calls the driver. Network callbacks enqueue events, and
the vehicle scheduler advances its own position independently of UI timers.
"""
from dataclasses import dataclass
import math
import re
import struct
import time

from tutorial import INTERACT_STAGES, PICKUP_XY, SHOP_STAGES, TutorialMovement, finite_point, normalize

GOALS = (
    "Подойти к дяде Славе", "Перекусить в уличном киоске",
    "Вернуться к дяде Славе", "Подойти к парковке автомобилей",
    "ласточку", "Заведите двигатель автомобиля",
    "Отправиться в магазин '24/7'", "Купить аптечку",
    "Откройте инвентарь и примените аптечку", "Выйти из магазина",
    "Сесть в автомобиль", "Отправиться в Стайлинг-центр",
    "Ехать на заправку",
    "Заправить автомобиль",
    "Отъехать от заправки", "Купить канистру с бензином",
    "Войти в магазин '24/7'", "Купить ремонтный набор",
    "Выйти из магазина '24/7'", "Сесть в автомобиль",
    "Отправиться в Арзамас", "Отправиться к шахте", "Войти в шахту",
    "Переодеться в рабочую форму", "Сдайте руду на ленту",
    "Уволиться с работы и сдать форму", "Выйти из шахты",
    "Сесть в автомобиль", "Вернуться к дяде Славе",
    "Нажми [Получить], чтобы открыть свой подарок",
)

# Interaction status from the two 24/7 interiors in the supplied tutorial.
SHOP_STATUS = bytes.fromhex(
    "0200000009000000070000005777000003000000577700000500000057770000"
    "0600000057770000c70000007f36010004000000577700000000000057770000"
    "02000000577700000100000057770000"
)
REPAIR_SHOP_STATUS = bytes.fromhex(
    "02000000150000000a000000577700000b000000577700000d000000018301000700000057770000"
    "030000005777000005000000577700000600000057770000c7000000ffee00000400000057770000"
    "0c0000000183010009000000577700000e0000005777000010000000577700001200000057770000"
    "11000000577700000000000057770000130000005777000002000000577700000100000057770000"
    "08000000577700000f00000057770000"
)


def goal_name(text):
    return normalize(text).replace("'24/7'", "24/7").replace("стайлинг центр", "стайлинг-центр")


NAMES = tuple(goal_name(goal) for goal in GOALS)
# These windows have a lifetime independent of the current objective.
OVERLAYS = {"hint", "quest_reward", "cinematic", "cleanup", "level", "experience", "reward_ack"}
SHOP_HINT = {8: 22, 18: 24}


def stage_for(goal, previous):
    """Match the longest goal first, then disambiguate by quest progress."""
    text = goal_name(goal)
    matches = [(len(name), i) for i, name in enumerate(NAMES, 1) if name in text]
    if not matches:
        return 0
    size = max(matches)[0]
    stages = [i for length, i in matches if length == size]
    return next((i for i in stages if i >= previous), stages[-1])


def is_reward_notice(message):
    """Distinguish a credit from a balance, a price, or a failed claim."""
    if not re.search(r"(?<!\d)20000(?!\d)", message.replace(" ", "")):
        return False
    if re.search(r"\b(?:не|нельзя|отказ|ошибка)\b", message):
        return False
    return bool(re.search(
        r"\b(?:получил[аи]?|получен[оаы]?|зачислен[оаы]?|начислен[оаы]?|выдан[оаы]?|пополнен[оаы]?)\b"
        r"|\+\s*20\s?000\b", message))


def shop_choice(stage, title, info, style):
    if stage not in SHOP_STAGES or "магазин 24/7" not in normalize(title).replace("'", ""):
        return None
    item = "2. Аптечка" if stage == 8 else "6. Ремонтный набор"
    rows = str(info).splitlines()
    if style == 5:
        rows = rows[1:]
    # A single-column menu can append a price instead of using a second tab.
    name = re.escape(normalize(item))
    choices = [i for i, row in enumerate(rows)
               if re.fullmatch(name + r"(?:\s*[-–—:]?\s*[($₽]?\d[\d .,]*[₽$)]*)?",
                               normalize(row.split("\t")[0]))]
    if len(choices) == 1:
        return {"r": 1, "i": item, "l": choices[0]}
    return None


@dataclass
class Reply:
    due: float
    gui: int
    data: dict | bytes
    label: str
    dialog: tuple | None = None


class SlavaTutorial:
    def __init__(self, routes, log, interact, clock=time.monotonic):
        self.routes = routes
        self.log = log
        self.clock = clock
        self.move = TutorialMovement(routes, log, interact)
        self.reset()

    def reset(self):
        self.routes.reset()
        self.move.vehicle = self.move.movement = None
        self.move.reset_stage()
        self.goal = ""
        self.stage = self.progress = self.previous_stage = 0
        self.hidden_stage = 0
        self.resume_hint = 0
        self.waiting = ""
        self.paused = self.manual = self.complete = False
        self.call_done = self.trip_accepted = False
        self.pending = {}
        self.sent = set()
        self.block_movement = False
        self.shop_due = self.shop_count = 0
        self.shop_check_due = None
        self.shop_hint_seen = False
        self.final_notice = False
        self.reward_time = None
        self.last_action = ""

    def _resolve_stage(self, api, goal):
        stage = stage_for(goal, self.progress or self.resume_hint)
        if self.progress or self.resume_hint or stage not in (3, 11):
            return stage
        # A returning player can have identical quest captions in three towns.
        # Use the actual position only for an ambiguous first server task.
        position = api.getbotposition()
        if not finite_point(position):
            return stage
        if stage == 3:
            if api.getbotsyncstate() == "vehicle":
                return 29
            start = self.routes.start_position(29)
            if start and math.dist(position, start) <= 35:
                return 29
        if stage == 11:
            for boarding, section in ((11, 12), (20, 20), (28, 28)):
                start = self.routes.start_position(section)
                if start and math.dist(position, start) <= 75:
                    return boarding
        return stage

    @property
    def state(self):
        if self.paused:
            return "paused"
        if self.complete:
            return "completed"
        if self.manual or (self.goal and not self.stage):
            return "manual_stage"
        if not self.stage:
            return "waiting_quest"
        if self.stage == 2 and "meal" in self.pending:
            return "kiosk_menu_open"
        if self.pending:
            return "waiting_reply"
        if self.block_movement or (self.last_action and self.move.state == "waiting_checkpoint"):
            return "waiting_server"
        return self.move.state

    def _plan(self, key, gui, data, delay, label, dialog=None):
        if key not in self.sent and key not in self.pending:
            self.pending[key] = Reply(self.clock() + delay, gui, data, label, dialog)

    def _close(self, gui):
        if (gui == 10 and "dialog" in self.pending) or (gui == 3 and "meal" in self.pending):
            self.block_movement = False
        self.pending = {key: job for key, job in self.pending.items() if job.gui != gui}

    def control(self, api, action):
        if action in ("tutorial_pickup", "tutorial_interact"):
            if self.paused or self.manual or self.complete or not api.session.connected:
                raise ValueError("Автопрохождение неактивно")
            if self.block_movement or api.getbotsyncstate() != "onfoot":
                raise ValueError("Дождитесь завершения текущего действия")
            if action == "tutorial_pickup":
                if self.stage not in PICKUP_XY or not self.move.request_pickup(api, self.stage, self.clock()):
                    raise ValueError("Рядом нет подходящего объекта или повтор запрошен слишком рано")
                self.log("Повторно запрошен объект задания")
            else:
                if self.stage not in INTERACT_STAGES:
                    raise ValueError("На этом этапе нет такого взаимодействия")
                self.move.interact(api)
                self.log("Запрошено взаимодействие по заданию")
            return True
        if action == "tutorial_resume":
            if not (self.manual or self.paused):
                return
            if self.manual:
                self.move.reset_stage()
                self.move.mine_working = self.stage == 24 and "dialog" in self.sent
                self.block_movement = False
            self.manual = self.paused = False
            self._initial_actions()
            self.log("Автопрохождение продолжено")
            return
        if action == "tutorial_pause":
            self.paused = True
            self.log("Автопрохождение приостановлено")
        elif self.stage:
            self.manual = True
            self.pending.clear()
            self.log("Ручное управление до смены задания")
        stopped = self.move.stop(api)
        self.routes.update(self.stage or self.progress, active=False, call_done=self.call_done,
                           trip_accepted=self.trip_accepted, frozen=False)
        return stopped

    def _initial_actions(self):
        if self.paused or self.manual or self.complete:
            return
        if self.stage == 6:
            self._plan("engine", 13, {"c": 13, "t": 0, "s": 3, "b": 2}, 1.7, "Запуск двигателя")
        elif self.stage == 9:
            self._plan("open_inventory", 33, {}, 0.6, "Открытие инвентаря")
        elif self.stage == 10:
            self._plan("close_inventory", 33, {"t": 16}, 0.3, "Закрытие инвентаря")
        elif self.stage == 30:
            self._plan("gift", 0, struct.pack("<IB", 14, 2), 0.9, "Открытие подарка")

    def quest(self, api, text):
        goal = goal_name(text)
        if goal == self.goal:
            return
        stage = self._resolve_stage(api, goal) if not self.complete else 0
        self.goal = goal
        if stage and self.stage == stage:
            return
        self.hidden_stage = self.stage if not goal else 0
        self.stage = stage
        self.move.stop(api)
        if not goal:
            # Pause walking and purchases, but keep the context for an NPC
            # conversation or a prize screen which obscures the quest HUD.
            return
        if stage and stage == self.progress:
            self._initial_actions()
            return
        self.move.reset_stage()
        keep = OVERLAYS.copy()
        if self.progress == 12 and stage == 13:
            keep.add("style_exit")
        if stage:
            self.sent.intersection_update(keep)
        self.pending = {k: v for k, v in self.pending.items() if k in keep}
        self.manual = self.block_movement = False
        self.shop_check_due = None
        self.shop_hint_seen = False
        if not stage:
            if goal and not self.complete:
                self.log("Неизвестное задание, жду ручного действия")
            return
        self.last_action = ""
        self.previous_stage, self.progress = self.progress, stage
        self.log(f"Этап {stage}/{len(GOALS)} — {GOALS[stage - 1]}")
        self.shop_count = 0
        self.shop_due = self.clock() + 1.2
        if stage == 7:
            self.call_done = False
        if stage in (20, 28):
            self.trip_accepted = False
        self._initial_actions()

    def dialog(self, dialog_id, style, title, info, updated):
        if self.manual or self.complete:
            return
        previous = self.pending.get("dialog")
        self._close(10)
        if not self.stage or dialog_id in (None, -1, 65535) or "dialog" in self.sent:
            self.pending.pop("store_notice", None)
            return
        stage, title = self.stage, normalize(title)
        choice = shop_choice(stage, title, info, style)
        delay = {16: 0.9, 25: 1.2, 29: 1.2, 30: 1.4}.get(stage, 0.8)
        if choice:
            delay = 1.42
            if previous is None:
                self.log(f"Получено меню 24/7, выбран товар «{choice['i']}»")
            if stage == 8:
                self._plan("store_notice", 13, {"c": 13, "t": 1, "s": -1, "b": 1},
                           0.36, "Подтверждение уведомления магазина")
        elif stage == 4 and "вызов транспорта" in title:
            choice = {"r": 1, "i": "1.", "l": 0}
        elif ((stage == 16 and "покупка канистры" in title)
              or (stage == 24 and "работа шахтера" in title.replace("ё", "е"))
              or (stage == 25 and "рабочий день - завершен" in title)
              or (stage in (29, 30) and "награда" in title)):
            choice = {"r": 1, "i": "", "l": -1}
        if choice:
            self.block_movement = True
            self._plan("dialog", 10, choice, delay, choice["i"] or title, (dialog_id, updated))
            if previous and previous.data == choice:
                self.pending["dialog"].due = previous.due
        else:
            self.pending.pop("store_notice", None)

    def _notification(self, data):
        stage = self.stage
        button = data.get("b")
        message = normalize(data.get("i"))
        if stage in (22, 29) and data.get("s") == 71 and data.get("t") == 5 and data.get("k") == "Да":
            self._plan("skip", 13, {"c": 13, "t": 0, "s": 71, "b": 0}, 1.1, "Пропуск поездки по предложению сервера")
            return
        if self.progress == 30:
            if data.get("s") == 91:
                self._plan("level", 13, {"c": 13, "t": 1, "s": 91, "b": button if button in (0, 1, 2) else 1},
                           7.1, "Уведомление об уровне")
                return
            if button == 2 and "опыта" in message:
                self.final_notice = True
                self._experience()
                return
            if not self.complete and is_reward_notice(message):
                self.complete = True
                self.reward_time = self.clock()
                self.pending = {k: v for k, v in self.pending.items() if k in OVERLAYS or k == "case_close"}
                self.log("Сервер прислал уведомление о финальной награде")
        if stage >= 7 and button in (0, 1, 2) and not data.get("k"):
            if stage in SHOP_STAGES or (stage == 19 and message == "цель изменена"):
                button = 0
            delay = {8: 1.0, 18: 3.0, 19: 1.5}.get(stage, 0) if message == "цель изменена" else 0
            key = "reward_ack" if self.complete else ("notice", button, message[:64])
            self._plan(key, 13, {"c": 13, "t": 1, "s": -1, "b": button},
                       delay, "Уведомление принято")

    def _experience(self):
        if self.final_notice and "level" in self.sent:
            self._plan("experience", 13, {"c": 13, "t": 1, "s": -1, "b": 2}, 0.5, "Уведомление об опыте")

    def _npc(self, data):
        queued = {k: v for k, v in self.pending.items() if v.gui == 63}
        self._close(63)
        stage = self.stage or self.hidden_stage
        buttons = data.get("b")
        if stage not in (1, 3, 23, 26, 29) or not isinstance(buttons, list) or not buttons:
            return
        if not all(isinstance(item, dict) for item in buttons):
            return
        if len(buttons) != 1 and not (stage == 26 and [b.get("bk") for b in buttons] == [0, 1]):
            return
        if stage in (1, 3, 29) and data.get("n") and "дядя слава" not in normalize(data["n"]):
            return
        key = buttons[0].get("bk", 0)
        if isinstance(key, str) and key.isascii() and key.isdigit() and len(key) <= 6:
            key = int(key)
        if type(key) is not int or key < 0:
            return
        delay = {23: 1.2, 26: 2, 29: 1.7}.get(stage, 3)
        self.block_movement = True
        token = ("npc", key, normalize(data.get("d"))[:120])
        if token in queued:
            self.pending[token] = queued[token]
            return
        self._plan(token, 63, {"bk": key}, delay, f"Ответ NPC, кнопка {key}")

    def _reward(self, gui, data):
        if gui == 127:
            items = data.get("cdata")
            if isinstance(items, list) and all(any(isinstance(i, dict) and i.get("id") == n
                                                  for i in items) for n in (1, 2, 3, 4)):
                self.pending.pop("gift", None)
                self._plan("packages", 127, {"cmd": 8, "pg": 1, "vn": [4, 2, 3, 1]}, 0.8, "Выбор подарка")
        elif gui == 128:
            self._plan("viewed", 128, {"c": 2}, 3.1, "Просмотр награды")
        elif gui == 73:
            prizes = data.get("pr")
            if data.get("bcc") == 0 and "cc" in data:
                self._plan("case", 73, {"cs": 2, "t": 2, "type": 1}, 4.9, "Открытие подарочного кейса")
            elif (data.get("t") == 2 and isinstance(prizes, list) and 0 < len(prizes) <= 100
                  and all(type(v) is int for v in prizes)):
                self._plan("reveal", 73, {"bt1": prizes, "t": 3}, 5.5, "Получение приза")
            elif data.get("bcc") == 1:
                self._plan("case_close", 73, {"d": 1, "t": 4}, 1.4, "Закрытие кейса")

    def ui(self, api, gui, data):
        if not isinstance(data, dict):
            return
        if gui == 39:
            if (isinstance(data.get("mq"), str) and normalize(data["mq"])
                    and (data.get("o") == 1 or data.get("c") != 1)):
                self.quest(api, data["mq"])
            elif data.get("c") == 1:
                self.quest(api, "")
            return
        if self.manual:
            return
        stage = self.stage
        if gui == 127 and type(data.get("rub")) is int and data["rub"] >= 0:
            self.log(f"Наличные — {data['rub']} ₽")
        if gui == 13 and data.get("not") == 1 and stage in (22, 29) and "skip" in self.sent:
            self.trip_accepted = True
            self.log("Сервер подтвердил пропуск поездки, жду автомобиль")
            return
        panel_stage = stage or self.hidden_stage
        if data.get("o") != 1 and not (gui == 63 and data.get("t") == 1 or gui == 73 and panel_stage == 30):
            if data.get("c") == 1:
                self._close(gui)
                if gui == 28 and (panel_stage == 12 or (panel_stage == 13 and self.previous_stage == 12)):
                    self._plan("style_exit", 28, {"t": 0}, 0.1, "Выход из стайлинг-центра")
            return
        if gui == 76:
            self.sent.discard("cinematic")
            self._plan("cinematic", 76, {"t": 1}, 2.2 if self.progress >= 29 else 0, "Пропуск катсцены")
        elif gui == 31 and data.get("h") == "Задание выполнено":
            self.log(f"Награда за задание — {str(data.get('m', ''))[:120]}")
            self.sent.discard("quest_reward")
            self._plan("quest_reward", 31, {"c": 1}, 0.8, "Закрытие награды за задание")
        elif gui == 127 and self.reward_time is not None:
            if self.clock() - self.reward_time < 30:
                self._plan("cleanup", 127, {"c": 1}, 1.4, "Закрытие экрана добычи")
        elif gui == 13 and (stage or self.progress == 30):
            self._notification(data)
        elif gui == 87 and data.get("id") in (23, 21, 22, 24, 2, 3):
            hint_id = data["id"]
            if hint_id == SHOP_HINT.get(self.progress):
                self.shop_hint_seen = True
                self.shop_check_due = None
            self.log(f"Получена подсказка {hint_id} на этапе {self.progress}")
            self.sent.discard("hint")
            self._plan("hint", 87, {"c": 1}, {22: 1.8, 24: 0.15, 3: 1.3}.get(hint_id, 0.8),
                       "Закрытие подсказки")
        elif gui == 63:
            self._npc(data)
        elif gui in (73, 127, 128) and panel_stage == 30 and not self.complete:
            self._reward(gui, data)
        elif not stage:
            return
        elif gui == 3 and stage == 2 and data.get("m") in (100000, "100000"):
            self.block_movement = True
            self.move.stop(api)
            if "meal" not in self.sent and "meal" not in self.pending:
                self.log("Ларёк открыл меню еды")
            self._plan("meal", 3, {"r": 8, "t": 1}, 1, "Покупка еды в киоске")
        elif gui == 10 and stage == 4 and "вызов транспорта" in normalize(data.get("c")):
            self.block_movement = True
            self._plan("dialog", 10, {"r": 1, "i": "1.", "l": 0}, 0.8, "Вызов учебного автомобиля")
        elif gui == 65 and stage >= 7 and data.get("t") == 2:
            self._plan("answer", 65, {"b": 1, "t": 2}, 1.2, "Ответ на звонок")
        elif gui == 114 and stage >= 7:
            duration = data.get("d")
            delay = min(30, max(0.5, duration)) if type(duration) in (float, int) else 1
            self._plan(("line", str(data.get("t"))[:100]), 114, {"c": 1}, delay, "Реплика Дяди Славы")
        elif gui == 28 and stage == 12:
            self._plan("style", 28, {"t": 1, "d": "FF840410", "m": -1}, 4.8, "Стайлинг учебного авто")
        elif gui == 2 and stage == 14:
            amount = str(data.get("m"))
            if amount.isascii() and amount.isdigit() and 0 < len(amount) <= 6:
                self._plan("fuel", 2, {"f": 1, "t": 0, "v": int(amount)}, 1.1, "Заправка автомобиля")
        elif gui == 33 and stage == 9 and data.get("i", 0) == 0:
            self.pending.pop("open_inventory", None)
            if isinstance(data.get("it"), list) and 22 in data["it"]:
                self._plan("medkit", 33, {"ga": 22, "os": 1, "s": 1, "t": 19}, 3, "Использование аптечки")
        elif gui == 31 and stage == 24:
            if data.get("g") == 1 and data.get("p_max") in (50, 100):
                if "dig_confirm" in self.sent:
                    self.sent.difference_update(("dig", "dig_confirm"))
                self._plan("dig", 31, {"t": 1}, 9.1, "Добыча руды")
            elif data.get("g") == 2:
                self.pending.pop("dig", None)
                self._plan("dig_confirm", 31, {"s": 1}, 0.8, "Подтверждение добычи")

    @staticmethod
    def _interaction(api, payload):
        from samp.constants import RPC
        from samp.packets import PacketBuilder, RPCBuilder

        packet = PacketBuilder.rpc(RPCBuilder.create(RPC.PICKED_UP_INTERACT, payload))
        api.session._sender.send(packet, rpc_name="picked_up_interact")

    def _send(self, api, key, job):
        if job.dialog is not None:
            current = api.GetDialog() or {}
            if (current.get("dialog_id"), current.get("updated_at")) != job.dialog:
                self.block_movement = False
                self.log("Диалог изменился, старый ответ отменён")
                return
        if key == "open_inventory":
            ok = api.open_inventory()
        elif job.gui == 0:
            self._interaction(api, job.data)
            ok = True
        else:
            ok = api.session.send_json(job.gui, job.data, packet_name="interface_tutorial")
        if not ok:
            self.manual = True
            self.log("Движок не принял действие, управление передано владельцу")
            return
        self.sent.add(key)
        self.last_action = job.label
        self.log(job.label)
        if job.gui == 114 and self.stage == 7:
            self.call_done = True
        if key == "packages":
            self._plan("package", 127, {"cmd": 4, "id": 4, "pg": 1}, 0.5, "Открытие пакета")
        if key == "level":
            self._experience()
        if key == "dialog" and self.stage in SHOP_STAGES and not self.shop_hint_seen:
            self.shop_check_due = self.clock() + 5.0
        if key == "dialog" and self.stage == 24:
            self.block_movement = False
            self.move.reset_stage()
            # The next checkpoint is the ore, not the changing room.
            self.move.mine_working = True

    def _shop(self, api, now, frozen, dialog_open):
        purchased = "dialog" in self.sent
        pending = self.pending.get("dialog")
        if pending and pending.dialog:
            current = api.GetDialog() or {}
            if (current.get("dialog_id"), current.get("updated_at")) != pending.dialog:
                self._close(10)
                self.pending.pop("store_notice", None)
                self.log("Меню 24/7 изменилось, старый выбор отменён")
        if self.shop_check_due is not None and now >= self.shop_check_due:
            self.shop_check_due = None
            self.log(f"За 5 с нет ответа магазина, жду подсказку {SHOP_HINT[self.stage]} или смену цели")
        # A shop menu can freeze movement. Its own pickup sequence still has
        # to finish, but never start one behind an unrelated dialog.
        counter_open = "dialog" in self.pending
        allow_pickup = not purchased and (counter_open or not (frozen or dialog_open))
        near = self.move.shop_tick(api, self.stage, now, allow_pickup=allow_pickup)
        if near and now >= self.shop_due:
            self._interaction(api, SHOP_STATUS if self.stage == 8 else REPAIR_SHOP_STATUS)
            self.shop_count += 1
            if self.shop_count == 1:
                self.log("Начата передача состояния магазина 24/7")
            self.shop_due = now + 1.01
        return near and self.move.pickups >= 5

    def tick(self, api, *, checkpoint=None, icons=None, labels=(), frozen=False, npc_open=False,
             dialog_open=False, active=True):
        self.waiting = ""
        enabled = active and api.session.connected and not self.paused and not self.manual
        moving = enabled and bool(self.stage) and not self.complete
        route_stage = self.stage if self.goal else self.progress
        self.routes.update(route_stage, active=moving, call_done=self.call_done,
                           trip_accepted=self.trip_accepted, frozen=frozen)
        if frozen or not moving:
            self.move.stop(api)
        if not enabled:
            return
        if frozen:
            self.waiting = "Сервер временно заблокировал движение"
        elif npc_open:
            self.waiting = "Открыт диалог с персонажем"
        elif dialog_open:
            self.waiting = "Открыт игровой диалог"
        now = self.clock()
        shopping = self.stage in SHOP_STAGES
        can_buy = not shopping or self._shop(api, now, frozen, dialog_open)
        for key, job in sorted(self.pending.items(), key=lambda item: item[1].due):
            if job.due > now:
                break
            if not self.stage and key not in OVERLAYS and key != "style_exit" and job.gui not in (63, 73, 127, 128):
                continue
            if key == "dialog" and not can_buy:
                continue
            if key == "engine" and api.getbotsyncstate() != "vehicle":
                continue
            del self.pending[key]
            self._send(api, key, job)
            return
        if moving and not self.block_movement and not npc_open and not dialog_open:
            self.move.tick(api, self.stage, now, checkpoint, icons or {}, labels, frozen)
            if not self.waiting:
                self.waiting = self.move.reason
