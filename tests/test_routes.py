"""Offline route checks. No sockets or real accounts are needed."""

import struct
import sys
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tutorial_routes import CALL_WAIT, ROUTES, Route, TutorialRoutes, route_for


class RouteFilesTest(unittest.TestCase):
    def test_all_eight_paths_match_the_supplied_recordings(self):
        root = Path(__file__).resolve().parents[1]
        with zipfile.ZipFile(root / "sources" / "rip_dyadya_slava.zip") as original:
            paths = [root / "routes" / f"tutorial_{name}_route.bin" for name in ROUTES.values()]
            self.assertEqual({name for name in original.namelist() if name.endswith(".bin")},
                             {f"scripts/{path.name}" for path in paths})
            for path in paths:
                self.assertEqual(path.read_bytes(), original.read(f"scripts/{path.name}"), path.name)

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

    def test_onfoot_fallback_reaches_uncle_along_recorded_approach(self):
        routes = TutorialRoutes(self.fail)
        route = routes.routes[29]
        point = routes.start_position(29)
        end = route.motion(len(route.times) - 1)[1]
        for _ in range(50):
            target = routes.walk_to_uncle(point)
            self.assertIsNotNone(target)
            self.assertLessEqual(abs(point[2] - target[2]), 4)
            if target == end:
                break
            self.assertNotEqual(point, target)
            point = target
        self.assertEqual(target, end)
        self.assertIsNone(routes.walk_to_uncle((0, 0, 0)))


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

    def drive_until(self, stage, condition, **options):
        for _ in range(4000):
            self.step(stage, **options)
            if condition():
                return
        self.fail(f"Stage {stage} stalled. Last events: {self.log[-4:]}")

    def approach_end(self, stage, route, frames=20, **options):
        end = len(self.routes.routes[route].times)
        self.drive_until(stage, lambda: self.routes.section == route and self.routes.index >= end - frames,
                         **options)
        self.assertFalse(self.routes.arrived_at(route))

    def test_early_goals_preserve_driving_until_exit(self):
        for route, next_goal in ((7, 8), (15, 16)):
            with self.subTest(route=route):
                self.player.update_position(*self.routes.start_position(route))
                self.approach_end(route, route, frames=50, called=False)
                self.drive_until(next_goal, lambda: self.routes.arrived_at(route), called=False)
                self.assertEqual(self.player.get_velocity(), (0, 0, 0))

    def test_styling_and_refuelling_chain(self):
        self.player.update_position(*self.routes.start_position(12))
        self.approach_end(12, 12)
        self.drive_until(13, lambda: self.routes.arrived_at(12))
        before = self.player.get_position()
        self.now += 60
        self.step(13)
        self.assertEqual(self.player.get_position(), before)
        self.player.update_position(*self.routes.start_position(13))
        self.approach_end(13, 13, frames=70)
        self.approach_end(14, 13, frames=25)
        self.approach_end(15, 15, frames=40)
        self.assertTrue(self.routes.arrived_at(13))
        self.drive_until(16, lambda: self.routes.arrived_at(15))

    def test_styling_transfer_takes_precedence_over_final_frames(self):
        self.player.update_position(*self.routes.start_position(12))
        self.approach_end(12, 12)
        self.player.interior = 1
        before = self.player.get_position()
        for _ in range(10):
            self.step(13)
        self.assertEqual(self.player.get_position(), before)
        self.player.update_position(*self.routes.start_position(13))
        self.player.interior = 0
        self.step(13)
        self.assertEqual(self.routes.section, 13)
        self.assertEqual(self.player.get_position(), self.routes.start_position(13))

    def test_both_trips_and_early_mine_entry(self):
        for first, last in ((20, 22), (28, 29)):
            with self.subTest(first=first):
                self.player.update_position(*self.routes.start_position(first))
                for stage in range(first, last):
                    for _ in range(75):
                        self.step(stage)
                self.drive_until(last, lambda: self.routes.arrived_at(first))
                before = self.player.get_position()
                for _ in range(20):
                    self.step(last, accepted=True)
                self.assertEqual(self.player.get_position(), before)
                self.assertFalse(self.routes.arrived_at(last))
                self.player.update_position(*self.routes.start_position(last))
                self.approach_end(last, last, accepted=True)
                self.drive_until(23 if last == 22 else 29, lambda: self.routes.arrived_at(last))

    def test_already_transferred_can_resume_without_old_prompt(self):
        for stage in (22, 29):
            with self.subTest(stage=stage):
                self.routes.reset()
                self.step(stage)
                self.now += 30
                self.step(stage)
                self.assertNotEqual(self.routes.section, stage)
                self.player.update_position(*self.routes.start_position(stage))
                self.drive_until(stage, lambda: self.routes.arrived_at(stage))

    def test_return_on_foot_after_transfer_without_old_prompt(self):
        self.scheduler.session._sender.send = Mock()
        self.player.set_onfoot()
        self.player.update_position(*self.routes.start_position(29))
        for _ in range(25):
            self.now += .1
            self.routes.update(29, active=True, trip_accepted=False, call_done=True, frozen=False)
            self.scheduler.send_player_sync()
        self.assertTrue(self.routes.lost_car)

    def test_pause_resume_and_temporarily_hidden_hud(self):
        self.player.update_position(*self.routes.start_position(7))
        self.approach_end(7, 7, frames=500)
        before, index = self.player.get_position(), self.routes.index
        self.step(0, active=False)
        self.now += 60
        self.step(7, frozen=True)
        self.assertEqual(self.player.get_position(), before)
        self.step(7)
        self.assertEqual(self.routes.index, index)
        self.drive_until(7, lambda: self.routes.arrived_at(7))

    def test_missing_call_does_not_stall_and_paused_time_is_excluded(self):
        self.player.update_position(*self.routes.start_position(7))
        self.approach_end(7, 7, frames=50, called=False)
        self.step(7, active=False, called=False)
        self.now += 120
        self.step(7, called=False)
        self.assertEqual(self.routes.call_wait, 0)
        self.drive_until(7, lambda: self.routes.arrived_at(7), called=False)
        self.assertGreaterEqual(self.routes.call_wait, CALL_WAIT)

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

    def test_styling_exit_releases_next_route(self):
        self.player.update_position(*self.routes.start_position(12))
        for _ in range(5000):
            self.step(12)
            if self.routes.arrived:
                break
        self.assertTrue(self.routes.arrived)
        old = self.player.get_position()
        self.player.interior = 1
        self.step(12)
        self.step(13)
        self.assertEqual(self.player.get_position(), old)
        self.player.interior = 0
        self.routes.interior_changed(0)
        self.step(13)
        self.assertEqual(self.player.get_position(), self.routes.start_position(13))
        self.player.update_position(*old)
        self.step(13)
        self.assertTrue(self.routes.blocked)
        self.assertEqual(self.player.get_position(), old)

    def test_styling_interior_after_objective_change(self):
        self.player.update_position(*self.routes.start_position(12))
        self.drive_until(12, lambda: self.routes.arrived)
        old = self.player.get_position()
        self.step(13)
        self.player.interior = 1
        self.step(13)
        self.assertEqual(self.player.get_position(), old)
        self.player.interior = 0
        self.step(13)
        self.assertEqual(self.player.get_position(), self.routes.start_position(13))

    def test_fuel_exit_requires_nearby_position(self):
        self.routes.completed.add(13)
        self.step(15)
        self.assertIsNone(self.routes.vehicle)
        fuel = self.routes.routes[13]
        self.player.update_position(*fuel.motion(len(fuel.times) - 1)[1])
        self.step(15)
        self.assertEqual(self.player.get_position(), self.routes.start_position(15))

    def test_skip_confirmation_waits_for_transfer(self):
        for stage, previous in ((22, 20), (29, 28)):
            old = self.routes.start_position(previous)
            self.player.update_position(*old)
            self.step(stage)
            self.now += 3
            self.step(stage, accepted=True)
            self.now += 2.4
            self.step(stage, accepted=True)
            self.assertEqual(self.player.get_position(), old)
            self.now += .1
            self.step(stage, accepted=True)
            self.assertEqual(self.player.get_position(), self.routes.start_position(stage))

    def test_lost_car_requires_continuous_onfoot_sync_near_transfer(self):
        self.scheduler.session._sender.send = Mock()
        self.player.set_onfoot()
        start = self.routes.start_position(29)
        self.player.update_position(*start)

        def walk(seconds):
            for _ in range(int(seconds * 10)):
                self.now += .1
                self.routes.update(29, active=True, trip_accepted=True, call_done=True, frozen=False)
                self.scheduler.send_player_sync()

        walk(1.5)
        self.player.update_position(0, 0, 0)
        walk(.2)
        self.player.update_position(*start)
        walk(1.5)
        self.assertFalse(self.routes.lost_car)
        self.player.set_vehicle_state(247)
        self.step(29, accepted=True)
        self.player.set_onfoot()
        walk(1.5)
        self.assertFalse(self.routes.lost_car)
        walk(1)
        self.assertTrue(self.routes.lost_car)
        self.player.set_vehicle_state(247)
        self.step(29, accepted=True)
        self.assertTrue(self.routes.blocked)
        self.step(30)
        self.assertFalse(self.routes.lost_car)

    def test_pause_preserves_frame_and_scaled_velocity(self):
        self.player.update_position(*self.routes.start_position(7))
        for _ in range(150):
            self.step(7)
        index = self.routes.index
        rotation, point, velocity = self.routes.routes[7].motion(index)
        self.assertEqual(struct.unpack_from("<7f", self.sent, 9), rotation + point)
        for actual, expected in zip(struct.unpack_from("<3f", self.sent, 37), velocity):
            self.assertAlmostEqual(actual, expected * 1.25)
        self.step(7, active=False)
        self.assertEqual(struct.unpack_from("<3f", self.sent, 37), (0, 0, 0))
        self.now += 60
        self.step(7)
        self.assertEqual(self.routes.index, index)
        self.now += 1
        self.step(7)
        self.assertEqual(self.routes.index, index + 2)

    def test_recorded_steering_and_keys_do_not_leak_into_idle_frames(self):
        route = self.routes.routes[7]
        self.player.update_position(*route.motion(0)[1])
        for _ in range(1000):
            self.step(7)
            # Compare actual packet bytes to the recording, independent of Route.controls().
            offset = 6 + self.routes.index * 70 + 4
            expected = route.data[offset + 3:offset + 9]
            self.assertEqual(self.sent[3:9], expected)
            if any(expected[:4]) and any(expected[4:]):
                break
        else:
            self.fail("No moving frame with steering input")
        self.assertEqual((self.player.lr, self.player.ud, self.player.keys), (0, 0, 0))
        self.step(7, active=False)
        self.assertEqual(self.sent[3:9], bytes(6))

    def test_refuelling_transition_only_releases_the_arriving_car(self):
        self.player.update_position(*self.routes.start_position(13))
        for _ in range(5000):
            self.step(13)
            if self.routes.arrived:
                break
        self.assertTrue(self.routes.arrived_at(13))
        self.step(14)
        self.player.update_position(2252, -1785, 21)
        self.step(15)
        self.assertEqual(self.player.get_position(), self.routes.start_position(15))

    def test_refuelling_never_starts_approach(self):
        self.player.update_position(*self.routes.start_position(13))
        self.step(14)
        self.assertIsNone(self.routes.vehicle)
        self.routes.completed.add(13)
        self.step(14)
        self.assertTrue(self.routes.arrived)
