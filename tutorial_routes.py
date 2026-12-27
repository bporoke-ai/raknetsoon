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
HEADER = struct.Struct("<4sH")
# Only read the timestamp, type, quaternion, position and velocity. Discard
# recorded IDs, keys, health, weapons and all other session-specific fields.
FRAME = struct.Struct("<fB8x10f17x")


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
        for stamp, kind, *values in FRAME.iter_unpack(memoryview(self.data)[HEADER.size:]):
            if (kind != 0x22 or not all(map(math.isfinite, (stamp, *values)))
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
        return values[2:6], values[6:9], values[9:12]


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
            self.enabled = self.call_done = False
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

    def update(self, stage, *, active, call_done, trip_accepted, frozen):
        """Called by the worker. Only the scheduler thread changes the player."""
        section = route_for(stage, trip_accepted)
        with self.lock:
            if section != self.section:
                self._select(section)
            self.updated = self.clock()
            self.enabled = active and not frozen
            self.call_done = call_done
            if not self.enabled:
                self.last_tick = None

    def _advance(self, player, stream):
        with self.lock:
            now = self.clock()
            # Clear only our own previous velocity, never a server correction
            # or a movement set by another controller.
            if self.last_velocity == (player.vehicle_id, player.get_velocity()):
                player.reset_velocity()
            self.last_velocity = None
            route = self.routes.get(self.section)
            if (not route or not self.enabled or self.blocked or self.section in self.completed
                    or now - self.updated > 1 or player.frozen or player.has_position_target()
                    or player.sync_state != "vehicle" or player.seat_id != 0
                    or not 0 < player.vehicle_id < 65535):
                self.last_tick = None
                return False, None

            if self.vehicle is not None and player.vehicle_id != self.vehicle:
                self.blocked = True
                return False, f"Маршрут {self.section} остановлен. Сменился автомобиль"
            car = stream.get_vehicle(player.vehicle_id)
            if car is None:
                self.last_tick = None
                return False, None

            # Trip skips and interior transitions can change the position.
            # Wait for the server to move the car before starting the new path.
            if not math.dist(player.get_position(), route.motion(self.index)[1]) <= 5:
                self.last_tick = None
                if self.vehicle is not None:
                    self.blocked = True
                    return False, f"Маршрут {self.section} остановлен. Изменились координаты"
                if not self.waiting:
                    self.waiting = True
                    return False, f"Маршрут {self.section} ждёт автомобиль в пределах 5 м от старта"
                return False, None

            note = None
            if self.vehicle is None:
                self.vehicle = player.vehicle_id
                note = f"Маршрут {self.section} начат, автомобиль {self.vehicle}"
            if self.last_tick is not None:
                self.elapsed += SPEED * max(0.0, now - self.last_tick)
            self.last_tick = now
            limit = len(route.times) - 1
            if self.section == 7 and not self.call_done:
                limit = max(0, len(route.times) - 50)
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
                return False, f"Маршрут {self.section} завершён"
            if self.index == limit:
                return False, note
            player.update_vehicle_velocity(*(v * SPEED for v in velocity))
            self.last_velocity = (self.vehicle, player.get_velocity())
            return True, note

    def scheduler(self, scheduler_class):
        routes = self

        class RouteScheduler(scheduler_class):
            def send_vehicle_sync(self):
                driving, note = routes._advance(self.session.players.bot, self.session.stream)
                if note:
                    routes.log(note)
                self.rate_vehicle_min = self.rate_vehicle_max = 0.025 if driving else self.rate_player_min
                super().send_vehicle_sync()

        return RouteScheduler()
