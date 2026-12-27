"""Offline route checks. No sockets or real accounts are needed."""

import struct
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tutorial_routes import ROUTES, Route, TutorialRoutes, route_for


class RouteFilesTest(unittest.TestCase):
    def test_assets_and_starts(self):
        routes = TutorialRoutes(self.fail)
        self.assertEqual(routes.routes.keys(), ROUTES.keys())
        self.assertEqual(sum(len(p.times) for p in routes.routes.values()), 9168)
        x, y, z = routes.start_position(7)
        self.assertAlmostEqual(x, 2750.61, places=2)
        self.assertAlmostEqual(y, -2419.57, places=2)
        self.assertAlmostEqual(z, 20.89, places=2)
        self.assertIsNone(routes.start_position(1))

    def test_corrupt_route(self):
        data = TutorialRoutes(self.fail).routes[7].data
        for bad in [data[1:], b"BAD!" + data[4:], data[:10] + b"\x00" + data[11:],
                    data[:76] + struct.pack("<f", float("nan")) + data[80:]]:
            with self.assertRaises(ValueError):
                Route(Mock(read_bytes=lambda: bad))

    def test_transitions(self):
        self.assertEqual(route_for(14, False), 13)
        self.assertEqual(route_for(21, False), 20)
        self.assertEqual(route_for(22, False), 20)
        self.assertEqual(route_for(22, True), 22)
        self.assertEqual(route_for(23, True), 22)
        self.assertEqual(route_for(29, False), 28)
        self.assertEqual(route_for(29, True), 29)
        self.assertIsNone(route_for(30, True))


class SchedulerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from rakbot import ENGINE
        with patch.object(sys, "path", [str(ENGINE), *sys.path]):
            from logic.managers import PlayerInfo, StreamVehicleInfo
            from samp.sync import PlayerSyncScheduler
        cls.Player = PlayerInfo
        cls.Car = StreamVehicleInfo
        cls.scheduler_class = PlayerSyncScheduler

    def setUp(self):
        self.now = 0.0
        self.log = []
        self.routes = TutorialRoutes(self.log.append, clock=lambda: self.now)
        self.scheduler = self.routes.scheduler(self.scheduler_class)
        self.player = self.Player(11)
        self.player.set_vehicle_state(247)
        self.player.health = 73
        self.player.armour = 29
        self.player.vehicle_health = 900
        self.car = self.Car(247, 410, 0, 0, 0, 0)
        self.scheduler.session = SimpleNamespace(
            connected=True, players=SimpleNamespace(bot=self.player),
            stream=SimpleNamespace(get_vehicle=lambda v: self.car if v == 247 else None),
            _sender=SimpleNamespace(send=self.capture),
        )

    def capture(self, packet, *, packet_name):
        self.assertEqual(packet_name, "vehicle_sync")
        self.sent = packet

    def step(self, stage, *, active=True, accepted=False, frozen=False, called=True):
        self.now += .025
        self.routes.update(stage, active=active, trip_accepted=accepted,
                           call_done=called, frozen=frozen)
        self.scheduler.send_vehicle_sync()

    def test_entire_routes_and_live_player_fields(self):
        for stage, route in self.routes.routes.items():
            with self.subTest(stage=stage):
                self.player.update_position(*self.routes.start_position(stage))
                for _ in range(3 * len(route.times)):
                    self.step(stage, accepted=stage in (22, 29))
                    if self.routes.arrived_at(stage):
                        break
                self.assertTrue(self.routes.arrived)
                self.assertTrue(self.routes.arrived_at(stage))
                self.assertEqual(self.player.get_position(), route.motion(len(route.times) - 1)[1])
                self.assertEqual(self.player.get_position(), (self.car.x, self.car.y, self.car.z))
                self.assertEqual(self.player.get_velocity(), (0, 0, 0))
                self.assertEqual(struct.unpack_from("<BH", self.sent), (0x22, 247))
                self.assertEqual(struct.unpack_from("<fBB", self.sent, 49), (900, 73, 29))
        self.routes.reset()
        self.assertFalse(any(self.routes.arrived_at(stage) for stage in ROUTES))

    def test_stop_when_frozen_manual_lost_or_distant(self):
        self.step(7)
        self.assertEqual(self.player.get_position(), (0, 0, 0))
        self.player.update_position(*self.routes.start_position(7))
        for _ in range(120):
            self.step(7)
        point = self.player.get_position()
        self.assertNotEqual(point, self.routes.start_position(7))
        for _ in range(5):
            self.step(7, frozen=True)
            self.step(7, active=False)
        self.assertEqual(point, self.player.get_position())
        self.assertEqual(self.player.get_velocity(), (0, 0, 0))
        self.player.set_vehicle_state(248)
        self.step(7)
        self.player.set_vehicle_state(247)
        self.step(7)
        self.assertEqual(point, self.player.get_position())
        self.assertIn("Сменился автомобиль", self.log[-1])

    def test_wait_for_call_and_server_transfer(self):
        self.player.update_position(*self.routes.start_position(7))
        for _ in range(2000):
            self.step(7, called=False)
        self.assertFalse(self.routes.arrived)
        self.assertEqual(self.player.get_velocity(), (0, 0, 0))
        for _ in range(100):
            self.step(7)
        self.assertTrue(self.routes.arrived_at(7))
        old = self.player.get_position()
        self.step(22, accepted=True)
        self.assertEqual(old, self.player.get_position())
        self.player.update_position(*self.routes.start_position(22))
        for _ in range(100):
            self.step(22, accepted=True)
        self.assertNotEqual(self.routes.start_position(22), self.player.get_position())
