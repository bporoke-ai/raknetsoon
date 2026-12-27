"""Out-of-order quest markers, incomplete NPC data and interrupted walks."""
import unittest
from unittest.mock import Mock

from tutorial import PICKUP_XY, TutorialMovement, slava_interaction_ready


class StoryWalkTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getbottargetposition.return_value = None
        self.api.getbotposition.return_value = (2741, -2439, 21)
        self.api.getallpickups.return_value = {}
        self.routes = Mock(lost_car=False)
        self.routes.start_position.return_value = (2308, -1917, 21)
        self.interact = Mock()
        self.move = TutorialMovement(self.routes, Mock(), self.interact)

    def tick(self, stage, now, checkpoint=None, icons=None, labels=(), frozen=None):
        self.move.tick(self.api, stage, now, checkpoint, icons or {}, labels, frozen)

    def test_checkpoint_alone_can_start_a_conversation_with_bounded_retries(self):
        position = self.api.getbotposition()
        checkpoint = (*position, 2)
        self.assertTrue(slava_interaction_ready("Подойти к дяде Славе", {}, [], position, checkpoint))
        self.tick(1, 0, checkpoint, frozen=True)
        self.interact.assert_not_called()
        for seconds in range(1, 20):
            self.tick(1, seconds, checkpoint)
            self.assertEqual(self.interact.call_count, min(3, 1 + (seconds - 1) // 5))
        self.assertIn("Взаимодействие", self.move.reason)

    def test_late_label_overrides_stale_kiosk_checkpoint_without_climbing_to_label(self):
        kiosk = (*PICKUP_XY[2], 21)
        self.api.getbotposition.return_value = kiosk
        icons = {1: dict(type=85, style=0, position=kiosk)}
        self.tick(3, 0, kiosk, icons)
        self.api.MoveToCoord.assert_not_called()
        self.interact.assert_not_called()
        labels = [dict(text="{aabbcc}Дядя Слава | Обучение", position=(2741, -2439, 23))]
        self.tick(3, 1, kiosk, icons, labels)
        self.assertEqual(self.api.MoveToCoord.call_args.args, (2741, -2439, 21))
        self.api.getbotposition.return_value = (2741, -2439, 21)
        self.tick(3, 2, kiosk, icons, labels)
        self.interact.assert_called_once_with(self.api)

    def test_parking_waits_for_live_object_instead_of_reusing_previous_kiosk(self):
        kiosk = (*PICKUP_XY[2], 21)
        self.api.getbotposition.return_value = kiosk
        self.api.getallpickups.return_value = {6: dict(zip("xyz", kiosk))}
        self.tick(4, 0, kiosk)
        self.api.SendPickup.assert_not_called()
        parking = (*PICKUP_XY[4], 21)
        self.assertEqual(self.api.MoveToCoord.call_args.args, parking)
        self.api.getbotposition.return_value = parking
        self.api.getallpickups.return_value[7] = dict(zip("xyz", parking))
        self.tick(4, 1, kiosk)
        self.api.SendPickup.assert_called_once_with(7)

    def test_door_pickup_if_next_objective_arrives_before_interior(self):
        door = (2308, -1916, 21)
        self.api.getbotposition.return_value = door
        self.api.getallpickups.return_value = {99: dict(zip("xyz", door))}
        self.tick(8, 0, checkpoint=(*PICKUP_XY[4], 21))
        self.api.SendPickup.assert_not_called()
        for step in (1, 2, 3):
            self.tick(8, step, checkpoint=door)
        self.api.SendPickup.assert_called_once_with(99)
        self.assertEqual(self.move.pickups, 0)

    def test_interrupted_walk_retries_at_intervals_until_target_changes(self):
        point = (2748, -2439, 21)
        for second in range(10):
            self.tick(1, second, point)
            self.assertEqual(self.api.MoveToCoord.call_count, min(3, 1 + second // 2))
        self.tick(1, 11, (2749, -2439, 21))
        self.assertEqual(self.api.MoveToCoord.call_count, 4)
