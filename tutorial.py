"""Walking, world interactions and boarding for the «Дядя Слава» storyline."""
import math
import re


def normalize(text):
    value = re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", str(text or ""))
    value = value.casefold().replace("ё", "е").replace("–", "-").replace("—", "-")
    return " ".join(re.sub(r'[«»“”"’]', "'", value).split())


def finite_point(point):
    return (isinstance(point, (tuple, list)) and len(point) == 3
            and all(type(v) in (float, int) and math.isfinite(v) for v in point))


def slava_label(text):
    return bool(re.match(r"^дядя\s+слава\b", normalize(text)))


def slava_target(icons, labels, checkpoint, pos):
    """Prefer a named NPC. The server may stream the label later than the goal."""
    if not finite_point(pos):
        return None
    names = [entry["position"] for entry in labels
             if slava_label(entry.get("text")) and finite_point(entry.get("position"))
             and abs(entry["position"][2] - pos[2]) <= 5]
    target = quest_point(checkpoint, icons)
    if len(names) == 1:
        # A floating label is above the NPC. Use the ground height from the
        # nearby quest marker, or the current walking plane if there is none.
        x, y, _ = names[0]
        z = target[2] if target and math.dist(target[:2], (x, y)) <= 4 else pos[2]
        return x, y, z
    # The kiosk marker can outlive the meal. Do not retry the NPC interaction
    # at the counter while waiting for the new checkpoint.
    for candidate in (target, quest_point(None, icons)):
        if candidate and math.dist(candidate[:2], PICKUP_XY[2]) >= 1 and math.dist(pos, candidate) <= 55:
            return candidate
    return None


def slava_interaction_ready(task, icons, labels, position, checkpoint=None):
    """Conservative local readiness check, not a server interaction radius."""
    if normalize(task) != "подойти к дяде славе":
        return False
    point = slava_target(icons, labels, checkpoint, position)
    return point is not None and math.dist(position, point) <= 1.0


def kiosk_marker(task, icons, pickups):
    """Match the observed kiosk marker with a unique live pickup."""
    if normalize(task) != "перекусить в уличном киоске":
        return None
    matches = []
    for marker in icons.values():
        if marker.get("type") != 85 or marker.get("style") != 0:
            continue
        point = marker.get("position")
        if not finite_point(point) or math.dist(point[:2], PICKUP_XY[2]) > 5:
            continue
        for pickup_id, pickup in pickups.items():
            if type(pickup_id) is not int or not 0 <= pickup_id < 2**31:
                continue
            if pickup.get("model_id") != 19132 or pickup.get("spawn_type") != 23:
                continue
            location = tuple(pickup.get(axis) for axis in ("x", "y", "z"))
            if not all(type(v) in (float, int) and math.isfinite(v) for v in location):
                continue
            if math.dist(point[:2], location[:2]) <= 0.75 and abs(point[2] - location[2]) <= 2:
                matches.append((pickup_id, tuple(point), location))
    return matches[0] if len(matches) == 1 else None


# The two purchases share an interior. Always take object IDs from the live stream.
SHOP_POINT = (1547.13, 414.24, 1001.04)
SHOP_STAGES = (8, 18)
INTERACT_STAGES = (1, 2, 3, 4, 29)
PICKUP_XY = {
    2: (2744.19, -2429.08), 4: (2747.95, -2424.09),
    8: SHOP_POINT[:2], 10: (1544.05, 416.30),
    16: (2241.57, -1783.60), 17: (2241.66, -1796.44),
    18: SHOP_POINT[:2], 19: (1544.05, 416.30),
    24: (540.51, 515.35),
}
ENTER_CAR = {5: 7, 11: 12, 20: 20, 28: 28}
EXIT_CAR = {7: 7, 8: 7, 16: 15, 23: 22, 29: 29}
WALK_STAGES = {1, 3, 7, 23, 25, 26, 27, 29, *PICKUP_XY}
PICKUP_LIMITS = {2: 3, 8: 30, 10: 30, 16: 30, 17: 30, 18: 30, 19: 30, 24: 6}


def nearby_pickup(pickups, xy, position, radius):
    matches = []
    for key, value in pickups.items():
        if type(key) is not int or not 0 <= key < 2**31:
            continue
        point = tuple(value.get(axis) for axis in "xyz")
        if not finite_point(point) or abs(point[2] - position[2]) > 4:
            continue
        distance = math.dist(point[:2], xy)
        if distance <= radius:
            matches.append((distance, key, point))
    matches.sort()
    if not matches or (len(matches) > 1 and matches[1][0] - matches[0][0] < 0.05):
        return None
    return matches[0][1:]


def quest_point(checkpoint, icons):
    if checkpoint and finite_point(checkpoint[:3]):
        return tuple(checkpoint[:3])
    markers = [tuple(icon["position"]) for icon in icons.values()
               if icon.get("type") == 85 and icon.get("style") == 0 and finite_point(icon.get("position"))]
    return markers[0] if len(markers) == 1 else None


class TutorialMovement:
    def __init__(self, routes, log, interact):
        self.routes = routes
        self.log = log
        self.interact = interact
        self.vehicle = None
        self.movement = None
        self.reset_stage()

    def reset_stage(self):
        self.last_point = None
        self.walk_attempts = 0
        self.retry_after = 0
        self.attempted = False
        self.interactions = 0
        self.interact_after = 0
        self.last_pickup = float("-inf")
        self.pickups = 0
        self.near_since = None
        self.pickup_id = None
        self.door_id = None
        self.kiosk_interacted = False
        self.mine_working = False
        self.next_scan = 0
        self.state = "waiting_checkpoint"
        self.reason = ""

    def stop(self, api):
        if self.movement is not None:
            stopped = api.StopMoveToCoord(self.movement)
            self.movement = None
            if stopped:
                self.state = "waiting_checkpoint"
            return stopped
        return False

    def _walk(self, api, position, point, now):
        if not finite_point(point):
            self.reason = "Жду координаты цели от сервера"
            return
        distance = math.dist(position, point)
        if distance <= 0.45:
            self.reason = "На месте, жду взаимодействие или новое задание"
            return
        if distance > 55 or abs(position[2] - point[2]) > 4:
            self.reason = f"Цель в {distance:.1f} м, жду ближайшую путевую точку"
            return
        if self.last_point is None or math.dist(self.last_point, point) > 0.25:
            self.walk_attempts = 0
        elif self.walk_attempts >= 3 or now < self.retry_after:
            self.reason = "Движение прервано, жду обновления цели"
            return
        self.movement = api.MoveToCoord(*point, mode="walk", completion_distance=0.25, stop_on_dialog=True)
        self.last_point = tuple(point)
        self.walk_attempts += 1
        self.retry_after = now + 2.0
        self.state = "walk_started"
        self.log("Иду к точке " + ", ".join(f"{v:.2f}" for v in point))

    def _send_pickup(self, api, key, stage, now, *, manual=False):
        limit = PICKUP_LIMITS.get(stage, 1)
        if now - self.last_pickup < (1.5 if stage == 2 else 0.3):
            return False
        if self.pickup_id != key or (manual and self.pickups >= limit):
            self.pickup_id = key
            self.pickups = 0
        if stage == 2 and manual:
            self.kiosk_interacted = False
            self.near_since = now
        if self.pickups >= limit:
            return False
        api.SendPickup(key)
        self.last_pickup = now
        self.pickups += 1
        self.state = "pickup_requested"
        if self.pickups in (1, 5, limit):
            self.log(f"Объект {key}, взаимодействий {self.pickups} из {limit}")
        return True

    def _kiosk(self, api, pos, point, icons, now):
        pickups = api.getallpickups()
        marker = kiosk_marker("Перекусить в уличном киоске", icons, pickups)
        pickup = ((marker[0], marker[2]) if marker else
                  nearby_pickup(pickups, PICKUP_XY[2], pos, 5))
        if pickup:
            key, point = pickup
        elif not point or math.dist(point[:2], PICKUP_XY[2]) > 5:
            # The quest can change before the old checkpoint is removed.
            # Approach the recorded XY on the current street, never guess an ID.
            point = (*PICKUP_XY[2], pos[2])
            parking = self.routes.start_position(7)
            if not parking or abs(pos[2] - parking[2]) > 4:
                return
        if math.dist(pos[:2], point[:2]) > 0.8 or abs(pos[2] - point[2]) > 2:
            self.near_since = None
            self._walk(api, pos, point, now)
            return
        if self.near_since is None:
            self.near_since = now
            self.log("У ларька, жду меню еды")
        if pickup and self._send_pickup(api, key, 2, now):
            self.state = "kiosk_pickup_requested"
        elif not self.kiosk_interacted and now - max(self.near_since, self.last_pickup) >= 0.7:
            # The source exposes both tutorial_pickup and tutorial_interact at the kiosk.
            self.interact(api)
            self.kiosk_interacted = True
            self.state = "kiosk_pickup_requested"
            self.log("Меню ларька ещё не пришло, запрошено взаимодействие")
        elif (now - self.near_since >= 6 and self.state != "kiosk_pickup_failed"
              and (not pickup or self.pickups >= PICKUP_LIMITS[2])):
            self.state = "kiosk_pickup_failed"
            self.log("Ларёк не прислал меню еды. Можно повторить взаимодействие из статуса")

    def shop_tick(self, api, stage, now, *, allow_pickup, manual=False):
        """Track the counter separately from walking, even with its menu open."""
        pos = api.getbotposition()
        on_floor = (api.getbotsyncstate() == "onfoot" and finite_point(pos)
                    and abs(pos[2] - SHOP_POINT[2]) <= 2)
        distance = math.dist(pos[:2], SHOP_POINT[:2]) if on_floor else math.inf
        if distance > 1.6:
            self.near_since = None
            if distance > 2 and self.pickups and allow_pickup:
                self.pickups = 0
                self.last_pickup = float("-inf")
                self.log("Персонаж отошёл от прилавка, счётчик взаимодействий сброшен")
            return False
        if self.near_since is None:
            self.near_since = now
            self.log("Персонаж у прилавка 24/7")
        if allow_pickup and now - self.near_since >= 0.1 and now - self.last_pickup >= 0.3:
            pickup = nearby_pickup(api.getallpickups(), PICKUP_XY[stage], pos, 3)
            if pickup:
                self._send_pickup(api, pickup[0], stage, now, manual=manual)
        return True

    def _shop_door(self, api, pos, point, icons, now):
        # Stage 8 can arrive before the first shop's interior. Only use the
        # exterior door near the parked car, and keep it out of the counter count.
        parking = self.routes.start_position(12)
        if parking and math.dist(pos, parking) > 55:
            self.reason = "Жду прибытия к магазину 24/7"
            return
        if not point or math.dist(pos, point) > 55:
            point = quest_point(None, icons)
        if point and math.dist(pos, point) <= 1.5:
            pickup = nearby_pickup(api.getallpickups(), point[:2], pos, 0.75)
            if pickup:
                key, point = pickup
                if math.dist(pos, point) <= 0.6:
                    if self.door_id != key:
                        api.SendPickup(key)
                        self.door_id = key
                        self.state = "pickup_requested"
                        self.log(f"Вход в магазин 24/7, объект {key}")
                    return
        self._walk(api, pos, point, now)

    def request_pickup(self, api, stage, now):
        if stage not in PICKUP_XY or self.mine_working or api.getbotsyncstate() != "onfoot":
            return False
        if stage in SHOP_STAGES:
            previous = self.last_pickup
            self.shop_tick(api, stage, now, allow_pickup=True, manual=True)
            return self.last_pickup != previous
        pos = api.getbotposition()
        if not finite_point(pos):
            return False
        pickup = nearby_pickup(api.getallpickups(), PICKUP_XY[stage], pos,
                               5 if stage in (2, 4, 16, 17, 24) else 3)
        if not pickup or math.dist(pos, pickup[1]) > 5:
            return False
        return self._send_pickup(api, pickup[0], stage, now, manual=True)

    def _enter(self, api, stage, position, now):
        start = self.routes.start_position(ENTER_CAR[stage])
        if start is None:
            self.reason = "Нет координат начала маршрута"
            return
        cars = {}
        for vehicle, data in api.getallvehicles().items():
            point = tuple(data.get(axis) for axis in "xyz")
            if (finite_point(point) and math.dist(point, start) <= 5 and 0 < vehicle < 65535
                    and data.get("health", 0) > 0):
                cars[vehicle] = point
        if self.vehicle in cars:
            vehicle = self.vehicle
        elif len(cars) == 1:
            vehicle = next(iter(cars))
        else:
            self.state = "waiting_car"
            self.reason = "У начала маршрута несколько машин" if cars else "Жду появления учебной машины"
            return
        point = cars[vehicle]
        if math.dist(position, point) > 2.5:
            self._walk(api, position, point, now)
            return
        self.attempted = True
        if api.setbotvehicle(vehicle):
            self.vehicle = vehicle
            self.state = "boarding"
            self.log(f"Запрошена посадка в автомобиль {vehicle}")
        else:
            self.state = "manual_stage"
            self.log("Движок отклонил посадку в автомобиль")

    def tick(self, api, stage, now, checkpoint, icons, labels, frozen):
        if frozen or now < self.next_scan:
            return
        self.next_scan = now + 0.25
        self.reason = ""
        if api.getbottargetposition() is not None:
            return
        sync = api.getbotsyncstate()
        if sync == "vehicle":
            self.state = "driving"
            self.vehicle = api.getbotvehicle()["vehicle_id"]
            if stage in EXIT_CAR and self.routes.arrived_at(EXIT_CAR[stage]):
                if api.setbotvehicle(0):
                    self.state = "waiting_checkpoint"
                    self.log("Вышел из автомобиля в конце маршрута")
            return
        if sync != "onfoot" or self.attempted:
            if self.interactions >= 3:
                self.reason = "Жду диалог Дяди Славы. Повторить можно через «Взаимодействие»"
            return
        pos = api.getbotposition()
        if not finite_point(pos):
            return
        if stage in ENTER_CAR:
            self._enter(api, stage, pos, now)
            return
        if stage not in WALK_STAGES:
            return
        point = quest_point(checkpoint, icons)
        if stage == 2:
            self._kiosk(api, pos, point, icons, now)
            return
        if stage in (1, 3, 29):
            point = slava_target(icons, labels, checkpoint, pos)
            if point and math.dist(pos, point) <= 1.0:
                if now >= self.interact_after:
                    self.interact(api)
                    self.interactions += 1
                    self.interact_after = now + 5.0
                    self.attempted = self.interactions >= 3
                    self.state = "interaction_requested"
                    self.log(f"Обращение к Дяде Славе, попытка {self.interactions} из 3")
                return
            if stage == 29 and self.routes.lost_car and (not point or math.dist(pos, point) > 40):
                point = self.routes.walk_to_uncle(pos) or point
            self._walk(api, pos, point, now)
            return

        if stage in (7, 8) and abs(pos[2] - SHOP_POINT[2]) > 2:
            self._shop_door(api, pos, point, icons, now)
            return
        if stage in SHOP_STAGES:
            # The counter's pickup can appear only after entering the interior.
            if self.near_since is None:
                self._walk(api, pos, SHOP_POINT if abs(pos[2] - SHOP_POINT[2]) <= 2 else point, now)
            return

        pickup = None
        if stage in PICKUP_XY or (stage in (23, 25, 26, 27) and point):
            pickups = api.getallpickups()
            if stage in PICKUP_XY and not self.mine_working:
                pickup = nearby_pickup(pickups, PICKUP_XY[stage], pos, 5 if stage in (4, 16, 17, 24) else 3)
            if stage == 4 and not pickup and math.dist(pos[:2], PICKUP_XY[4]) <= 55:
                # The kiosk can remain streamed while the parking object loads.
                self._walk(api, pos, (*PICKUP_XY[4], pos[2]), now)
                return
            if self.mine_working and point and math.dist(point[:2], PICKUP_XY[24]) < 1:
                return
            if not pickup and point:
                pickup = nearby_pickup(pickups, point[:2], pos, 0.75)
        if pickup:
            key, point = pickup
            if math.dist(pos, point) <= 0.6:
                self._send_pickup(api, key, stage, now)
                return
        elif stage in (10, 19) and abs(pos[2] - SHOP_POINT[2]) <= 2:
            point = (*PICKUP_XY[stage], SHOP_POINT[2])
        self._walk(api, pos, point, now)
