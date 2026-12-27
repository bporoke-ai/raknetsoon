"""Drive the tutorial paths through PyRakBR's normal vehicle scheduler."""

import math
import struct
import time
from bisect import bisect_right
from pathlib import Path
from threading import Lock


ROUTES = {
    7: "car", 12: "styling", 13: "fuel", 15: "fuel_exit",
    20: "arzamas", 22: "mine_approach", 28: "return", 29: "uncle_approach",
}
SPEED = 1.25  # The source plays its recorded positions and velocities at this rate.
# A new objective can arrive before the last braking frames of a drive.
PREVIOUS_ROUTE = {8: 7, 13: 12, 14: 13, 15: 13, 16: 15}
APPROACH_ROUTE = {22: 22, 23: 22, 29: 29}
CALL_WAIT = 35.0  # Allow up to 30 seconds for UI 114 plus the phone answer.
HEADER = struct.Struct("<4sH")
# Leave the vehicle ID, health, weapons and trailer fields to the live session.
FRAME = struct.Struct("<fB2xhhH10f17x")


class Route:
    def __init__(self, path):
        self.data = path.read_bytes()
        if len(self.data) < HEADER.size:
            raise ValueError("BRTR header")
        tag, count = HEADER.unpack_from(self.data)
        if tag != b"BRTR" or count < 2 or len(self.data) != HEADER.size + count * FRAME.size:
            raise ValueError("BRTR length")
        times = []
        previous = None
        for stamp, kind, lr, ud, keys, *values in FRAME.iter_unpack(memoryview(self.data)[HEADER.size:]):
            if (kind != 0x22 or keys & ~(8 | 32 | 128) or not all(map(math.isfinite, (stamp, *values)))
                    or (stamp <= times[-1] if times else stamp != 0)
                    or not 0.99 <= math.hypot(*values[:4]) <= 1.01):
                raise ValueError("BRTR frame")
            point = values[4:7]
            if previous is not None and math.dist(previous, point) > 5:
                raise ValueError("BRTR discontinuity")
            previous = point
            times.append(stamp)
        self.times = tuple(times)

    def motion(self, index):
        values = FRAME.unpack_from(self.data, HEADER.size + index * FRAME.size)
        return values[5:9], values[9:12], values[12:15]

    def controls(self, index):
        return FRAME.unpack_from(self.data, HEADER.size + index * FRAME.size)[2:5]


def route_for(stage, trip_accepted):
    if stage in (20, 21, 22):
        return 22 if stage == 22 and trip_accepted else 20
    if stage == 23 and trip_accepted:
        return 22
    if stage in (28, 29):
        return 29 if stage == 29 and trip_accepted else 28
    if stage == 14:
        return 13
    return stage if stage in ROUTES else None


class TutorialRoutes:
    def __init__(self, log, *, clock=time.monotonic):
        self.log = log
        self.clock = clock
        self.lock = Lock()
        self.routes = {}
        for stage, name in ROUTES.items():
            path = Path(__file__).with_name("routes") / f"tutorial_{name}_route.bin"
            try:
                self.routes[stage] = Route(path)
            except (OSError, ValueError):
                log(f"Маршрут {stage} недоступен. Проверьте {path.name}")
        self.reset()

    def start_position(self, stage):
        route = self.routes.get(stage)
        return route.motion(0)[1] if route else None

    def walk_to_uncle(self, position):
        """Use short sections of the recorded approach if the car was lost."""
        route = self.routes.get(29)
        if not route:
            return None
        indices = range(len(route.times))
        closest = min(indices, key=lambda i: math.dist(position, route.motion(i)[1]))
        target = None
        for i in indices[closest:]:
            point = route.motion(i)[1]
            if math.dist(position, point) > 35 or abs(position[2] - point[2]) > 4:
                break
            target = point
            if math.dist(position, point) >= 15:
                break
        return target

    @property
    def arrived(self):
        with self.lock:
            return self.section in self.completed

    def arrived_at(self, stage):
        with self.lock:
            return stage in self.completed

    def reset(self):
        with self.lock:
            self.completed = set()
            self.styling_inside = self.styling_exited = False
            self.refuel_vehicle = None
            self.enabled = False
            self.stage = None
            self.last_velocity = None
            self.updated = 0.0
            self._select(None)

    def _select(self, section):
        self.section = section
        self.vehicle = None
        self.elapsed = 0.0
        self.last_tick = None
        self.index = 0
        self.waiting = self.blocked = False
        self.call_done = False
        self.call_wait = 0.0
        self.transfer_due = None
        self.lost_since = None
        self._lost_car = False

    @property
    def lost_car(self):
        with self.lock:
            return self._lost_car

    def interior_changed(self, interior_id):
        with self.lock:
            self._observe_interior(interior_id)

    def _observe_interior(self, interior_id):
        # Either event can arrive first: the new objective or the interior.
        approaching = self.section == 12 and (12 in self.completed or self.vehicle is not None)
        awaiting_exit = self.section == 13 and 12 in self.completed and self.vehicle is None
        if interior_id == 1 and (approaching or awaiting_exit):
            self.styling_inside = True
            self.styling_exited = False
        elif self.styling_inside and interior_id == 0:
            self.styling_inside = False
            self.styling_exited = True

    def _on_foot(self, player):
        with self.lock:
            self.last_tick = None
            self._observe_interior(player.interior)
            if self.stage != 29 or self._lost_car or 29 in self.completed:
                return
            now = self.clock()
            x, y, z = player.get_position()
            if (not self.enabled or player.frozen or now - self.updated > 1
                    or not (15 < z < 60 and math.hypot(x - 2768.04, y + 1994.95) < 35)):
                self.lost_since = None
                return
            if self.section != 29:
                # The server may have moved the character without the vehicle.
                self._select(29)
            if self.lost_since is None:
                self.lost_since = now
            elif now - self.lost_since >= 2:
                self._lost_car = self.blocked = True
                return "После пропуска поездки машина потеряна, иду к дяде Славе"

    def update(self, stage, *, active, call_done, trip_accepted, frozen):
        """Called by the worker. Only the scheduler thread changes the player."""
        with self.lock:
            self.updated = self.clock()
            self.enabled = active and not frozen
            if not self.enabled:
                self.lost_since = None
                self.last_tick = None
            if not active and not stage:
                # Hiding the quest HUD during a pause must not rewind the drive.
                return
            self.stage = stage
            section = route_for(stage, trip_accepted)
            if self.section is not None and self.section == APPROACH_ROUTE.get(stage):
                # A position update can precede the trip confirmation.
                section = self.section
            elif (self.vehicle is not None and self.section == PREVIOUS_ROUTE.get(stage)
                  and self.section not in self.completed and not self.blocked):
                section = self.section
            elif stage == 14 and 13 not in self.completed:
                # Finish an active approach, but don't start it during refuelling.
                section = None
            if section != self.section:
                self._select(section)
            if section in (22, 29) and trip_accepted and self.transfer_due is None:
                self.transfer_due = self.updated + 2.5
            if section == 7 and (call_done or stage == 8):
                self.call_done = True

    def _advance(self, player, stream):
        with self.lock:
            now = self.clock()
            self.lost_since = None
            self._observe_interior(player.interior)
            # Clear only our own previous velocity, never a server correction
            # or a movement set by another controller.
            if self.last_velocity == (player.vehicle_id, player.get_velocity()):
                player.reset_velocity()
            self.last_velocity = None
            if (not self.enabled or now - self.updated > 1 or player.frozen or player.interior
                    or player.has_position_target()
                    or player.sync_state != "vehicle" or player.seat_id != 0
                    or not 0 < player.vehicle_id < 65535):
                self.last_tick = None
                return None, None

            position = player.get_position()
            approach = APPROACH_ROUTE.get(self.stage)
            if approach is not None and approach != self.section:
                # Resume after a transfer when its notification was lost.
                # Without confirmation, require an actual position at the start.
                start = self.start_position(approach)
                if start is not None and math.dist(position, start) <= 5:
                    self._select(approach)
            elif self.section == 12 and self.stage == 13:
                # Leaving the styling interior supersedes any braking frames.
                start = self.start_position(13)
                if self.styling_exited or (start is not None and math.dist(position, start) <= 5):
                    self._select(13)

            route = self.routes.get(self.section)
            if not route or self.blocked or self.section in self.completed:
                return None, None
            if self.vehicle is not None and player.vehicle_id != self.vehicle:
                self.blocked = True
                return None, f"Маршрут {self.section} остановлен. Сменился автомобиль"
            car = stream.get_vehicle(player.vehicle_id)
            if car is None:
                self.last_tick = None
                return None, None

            # Native coordinates can lag behind a confirmed transition. Only
            # allow a stale position on the first frame of the new route.
            distance = math.dist(position, route.motion(self.index)[1])
            transition = (
                (self.section == 13 and self.styling_exited)
                or (self.section == 15 and player.vehicle_id == self.refuel_vehicle)
                or (self.transfer_due is not None and now >= self.transfer_due)
            )
            allow_stale = self.vehicle is None and transition
            if not math.isfinite(distance) or (distance > 5 and not allow_stale):
                self.last_tick = None
                if self.vehicle is not None:
                    self.blocked = True
                    return None, f"Маршрут {self.section} остановлен. Изменились координаты"
                if not self.waiting:
                    self.waiting = True
                    return None, f"Маршрут {self.section} ждёт автомобиль в пределах 5 м от старта"
                return None, None

            note = None
            if self.vehicle is None:
                self.vehicle = player.vehicle_id
                note = f"Маршрут {self.section} начат, автомобиль {self.vehicle}"
            dt = 0 if self.last_tick is None else max(0.0, now - self.last_tick)
            self.last_tick = now
            limit = len(route.times) - 1
            if self.section == 7 and not self.call_done:
                gate = max(0, len(route.times) - 50)
                if self.index == gate:
                    self.call_wait += dt
                    if self.call_wait < CALL_WAIT:
                        return None, None
                    self.call_done = True
                    note = f"Звонок Дяди Славы не получен за {CALL_WAIT:g} с, завершаю путь до магазина"
                else:
                    limit = gate
            self.elapsed += SPEED * dt
            # Do not jump ahead after a slow tick or while waiting for the call.
            target = bisect_right(route.times, self.elapsed) - 1
            self.index = min(target, self.index + 2, limit)
            if self.index < target or self.index == limit:
                self.elapsed = route.times[self.index]

            rotation, point, velocity = route.motion(self.index)
            player.update_vehicle_position(*point)
            player.update_quaternion(*rotation)
            # PyRakBR uses this cache to check distance on re-entering the car.
            car.update_position(*point)
            if self.index == len(route.times) - 1:
                self.completed.add(self.section)
                if self.section == 13:
                    self.refuel_vehicle = player.vehicle_id
                return None, f"Маршрут {self.section} завершён"
            if self.index == limit:
                return None, "У магазина жду окончания звонка Дяди Славы"
            player.update_vehicle_velocity(*(v * SPEED for v in velocity))
            self.last_velocity = (self.vehicle, player.get_velocity())
            return route.controls(self.index), note

    def scheduler(self, scheduler_class):
        routes = self

        class RouteScheduler(scheduler_class):
            def send_player_sync(self):
                super().send_player_sync()
                note = routes._on_foot(self.session.players.bot)
                if note:
                    routes.log(note)

            def send_vehicle_sync(self):
                player = self.session.players.bot
                controls, note = routes._advance(player, self.session.stream)
                if note:
                    routes.log(note)
                self.rate_vehicle_min = self.rate_vehicle_max = 0.025 if controls else self.rate_player_min
                if controls is None:
                    return super().send_vehicle_sync()
                # Apply recorded inputs only while serializing this moving frame.
                # A pause, exit or another controller must never inherit them.
                previous = player.lr, player.ud, player.keys
                player.lr, player.ud, player.keys = controls
                try:
                    super().send_vehicle_sync()
                finally:
                    if (player.lr, player.ud, player.keys) == controls:
                        player.lr, player.ud, player.keys = previous

        return RouteScheduler()
