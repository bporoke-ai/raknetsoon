"""Conservative tutorial decisions based on observed quest and NPC text."""
import math
import re


def normalize(text):
    return " ".join(re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", str(text or "")).casefold().replace('"', "'").replace("«", "'").replace("»", "'").split())


def finite_point(point):
    return (isinstance(point, (tuple, list)) and len(point) == 3
            and all(type(v) in (float, int) and math.isfinite(v) for v in point))


def slava_marker(icons, labels):
    """Find a unique server marker corroborated by the named NPC's 3D label."""
    matches = [label["position"] for label in labels if finite_point(label.get("position"))
               and normalize(label.get("text")) == "дядя слава подойдите для взаимодействия"]
    if len(matches) != 1:
        return None
    candidates = []
    for marker in icons.values():
        if marker.get("type") != 85 or marker.get("style") != 0:
            continue
        point = marker.get("position")
        if not finite_point(point):
            continue
        if math.dist(point, matches[0]) <= 4:
            candidates.append(point)
    if len(candidates) != 1:
        return None
    return candidates[0], matches[0]


def slava_interaction_ready(task, icons, labels, position):
    """Conservative local readiness check, not a server interaction radius."""
    if normalize(task) != "подойти к дяде славе":
        return False
    match = slava_marker(icons, labels)
    if match is None:
        return False
    point = match[0]
    return finite_point(position) and math.dist(position, point) <= 1.0


def kiosk_marker(task, icons, pickups):
    """Match the observed kiosk marker with a unique live pickup."""
    if normalize(task) != "перекусить в уличном киоске":
        return None
    matches = []
    for marker in icons.values():
        if marker.get("type") != 85 or marker.get("style") != 0:
            continue
        point = marker.get("position")
        if not finite_point(point):
            continue
        for pickup_id, pickup in pickups.items():
            if type(pickup_id) is not int or pickup_id < 0:
                continue
            if pickup.get("model_id") != 19132 or pickup.get("spawn_type") != 23:
                continue
            location = tuple(pickup.get(axis) for axis in ("x", "y", "z"))
            if not all(type(v) in (float, int) and math.isfinite(v) for v in location):
                continue
            if math.dist(point, location) <= 0.05:
                matches.append((pickup_id, tuple(point), location))
    return matches[0] if len(matches) == 1 else None


# XY only identifies which streamed pickup to use. The server supplies its ID
# and elevation. The same store interior is used for both shopping tasks.
PICKUP_XY = {
    2: (2744.19, -2429.08), 4: (2747.95, -2424.09),
    8: (1547.13, 414.24), 10: (1544.05, 416.30),
    16: (2241.57, -1783.60), 17: (2241.66, -1796.44),
    18: (1547.13, 414.24), 19: (1544.05, 416.30),
    24: (540.51, 515.35),
}
ENTER_CAR = {5: 7, 11: 12, 20: 20, 28: 28}
EXIT_CAR = {7: 7, 8: 7, 16: 15, 23: 22, 29: 29}
WALK_STAGES = {1, 3, 7, 23, 25, 26, 27, 29, *PICKUP_XY}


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
        self.attempted = False
        self.last_pickup = float("-inf")
        self.pickups = 0
        self.mine_working = False
        self.next_scan = 0
        self.state = "waiting_checkpoint"

    def stop(self, api):
        if self.movement is not None:
            stopped = api.StopMoveToCoord(self.movement)
            self.movement = None
            if stopped:
                self.last_point = None
                self.state = "waiting_checkpoint"
            return stopped
        return False

    def _walk(self, api, position, point, limit=40):
        if not finite_point(point) or self.last_point == point:
            return
        if not 0.45 < math.dist(position, point) <= limit or abs(position[2] - point[2]) > 4:
            return
        self.movement = api.MoveToCoord(*point, mode="walk", completion_distance=0.25, stop_on_dialog=True)
        self.last_point = point
        self.state = "walk_started"
        self.log("Иду к точке " + ", ".join(f"{v:.2f}" for v in point))

    def _enter(self, api, stage, position):
        start = self.routes.start_position(ENTER_CAR[stage])
        if start is None:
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
            return
        point = cars[vehicle]
        if math.dist(position, point) > 2.5:
            self._walk(api, position, point, limit=55)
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
            return
        pos = api.getbotposition()
        if not finite_point(pos):
            return
        if stage in ENTER_CAR:
            self._enter(api, stage, pos)
            return
        if stage not in WALK_STAGES:
            return
        point = quest_point(checkpoint, icons)
        if stage in (1, 3, 29):
            match = slava_marker(icons, labels)
            if match:
                marker, label = match
                point = marker if stage == 1 else (label[0], label[1], marker[2])
                if frozen is False and math.dist(pos, point) <= 1.0:
                    self.attempted = True
                    self.interact(api)
                    self.state = "interaction_requested"
                    self.log("Дядя Слава, жду диалог")
                    return
            self._walk(api, pos, point)
            return

        pickup = None
        if stage in PICKUP_XY or (stage in (7, 23, 24, 25, 26, 27) and point):
            pickups = api.getallpickups()
            if stage == 2:
                kiosk = kiosk_marker("Перекусить в уличном киоске", icons, pickups)
                if kiosk:
                    pickup = kiosk[0], kiosk[2]
            if not pickup and stage in PICKUP_XY and not self.mine_working:
                pickup = nearby_pickup(pickups, PICKUP_XY[stage], pos, 3)
            if self.mine_working and point and math.dist(point[:2], PICKUP_XY[24]) < 1:
                return
            if not pickup and point:
                pickup = nearby_pickup(pickups, point[:2], pos, 0.75)
        if pickup:
            key, point = pickup
            if math.dist(pos, point) <= 0.6:
                # The two shop interiors and the mine can take several sync
                # ticks to offer a dialog. Never retry after a matching menu.
                limit = 6 if stage in (8, 10, 16, 17, 18, 19, 24) else 1
                if now - self.last_pickup >= 0.3 and self.pickups < limit:
                    api.SendPickup(key)
                    self.last_pickup = now
                    self.pickups += 1
                    self.state = "pickup_requested"
                    if self.pickups == 1:
                        self.log(f"Взаимодействие с объектом {key}")
                return
        self._walk(api, pos, point, limit=55 if stage == 16 else 40)
