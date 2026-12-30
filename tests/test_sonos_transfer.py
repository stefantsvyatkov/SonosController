"""Transfer behavior and cancellation without touching real speakers."""
import itertools
import unittest
from unittest.mock import patch
from test_sonos_backend import Player, Group, backend

from support import load

module = load("transfer")


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.source = Player("s", "Living Room")
        self.target = Player("t", "Move 2")
        self.target.state = "PAUSED_PLAYBACK"
        self.source.volume = 31
        self.target.volume = 13
        self.source.fixed_volume = self.target.fixed_volume = False
        self.source.all_zones = self.target.all_zones = [self.source, self.target]
        Group(self.source)
        Group(self.target)
        self.controller = backend.Controller(lambda **kw: [self.source, self.target], selected=self.source.uid)
        self.canceled = False
        self.calls = []
        def join(source):
            self.calls.append("join")
            Group(source, self.target)
        def source_unjoin():
            self.calls.append("source unjoin")
            Group(self.source)
            Group(self.target)
            self.target.state = "PLAYING"
        def target_unjoin():
            self.calls.append("target unjoin")
            Group(self.source)
            Group(self.target)
        self.target.join = join
        self.source.unjoin = source_unjoin
        self.target.unjoin = target_unjoin

    def transfer(self):
        return module.Transfer(self.controller, lambda: self.canceled)

    def test_open_reuses_discovered_rooms(self):
        self.controller.refresh()
        self.controller.refresh = lambda: self.fail("Must not repeat SSDP discovery")
        self.transfer()

    def test_success(self):
        transfer = self.transfer()
        self.assertIn("Move 2", transfer.describe())
        self.assertIn("transferred", transfer.commit())
        self.assertEqual(self.calls, ["join", "source unjoin"])
        self.assertEqual(self.controller.selected, "t")
        self.assertEqual(self.target.volume, 31)

    def test_a_stream_that_arrives_stopped_is_started_there(self):
        # A station by HTTPS stopped in the new room, and in both of them nothing played (the owner's speakers).
        for obeys in (True, False):
            self.setUp()
            unjoin = self.source.unjoin

            def stopped(unjoin=unjoin):
                unjoin()
                self.target.state = "STOPPED"

            def play(obeys=obeys):
                self.calls.append("play")
                if obeys:
                    self.target.state = "PLAYING"

            self.source.unjoin = stopped
            self.target.play = play
            with self.subTest(obeys=obeys):
                if obeys:
                    self.assertIn("transferred", self.transfer().commit())
                else:
                    with self.assertRaisesRegex(RuntimeError, "could not be confirmed"):
                        self.transfer().commit()
                self.assertEqual(self.calls, ["join", "source unjoin", "play"])
                self.assertEqual(self.target.volume, 31)

    def test_cancel_before_commit(self):
        transfer = self.transfer()
        self.canceled = True
        self.assertIn("canceled", transfer.commit())
        self.assertEqual(self.calls, [])

    def test_cancel_after_join_rolls_back(self):
        transfer = self.transfer()
        join = self.target.join
        def cancel_after_join(source):
            join(source)
            self.canceled = True
        self.target.join = cancel_after_join
        self.assertIn("canceled", transfer.commit())
        self.assertEqual(self.calls, ["join", "target unjoin"])
        self.assertEqual(self.target.volume, 13)

    def test_destination_started_playing(self):
        transfer = self.transfer()
        self.target.state = "PLAYING"
        with self.assertRaisesRegex(RuntimeError, "Rooms have changed"):
            transfer.commit()
        self.assertEqual(self.calls, [])

    def test_failed_detach_rolls_back(self):
        transfer = self.transfer()
        def fail():
            raise OSError("offline")
        self.source.unjoin = fail
        with self.assertRaisesRegex(RuntimeError, "could not be confirmed"):
            transfer.commit()
        self.assertEqual(self.calls, ["join", "target unjoin"])

    def test_a_late_answer_is_checked_instead_of_undone(self):
        """A room can take longer to answer than to do what it was asked."""
        for name in ("join", "source unjoin"):
            self.setUp()
            room = self.target if name == "join" else self.source
            method = "join" if name == "join" else "unjoin"
            operation = getattr(room, method)

            def late(*args, operation=operation):
                operation(*args)
                raise TimeoutError("no answer")

            setattr(room, method, late)
            with self.subTest(name):
                self.assertIn("transferred", self.transfer().commit())
                self.assertEqual(self.calls, ["join", "source unjoin"])
                self.assertEqual(self.target.volume, 31)

    def test_a_volume_comes_back_only_once_the_room_is_out(self):
        """The topology still shows two rooms, but the target reports the group's music."""
        self.target.volume = 90
        transfer = self.transfer()
        def late_join(source):
            self.calls.append("join")
            self.target.state = "PLAYING"
            self.canceled = True
        def slow_leave():
            self.calls.append("target unjoin")
        self.target.join = late_join
        self.target.unjoin = slow_leave
        with patch.object(module.wait_for.__globals__["time"], "monotonic", side_effect=itertools.count(0, 2)):
            with self.assertRaisesRegex(RuntimeError, "Cleanup could not be confirmed"):
                transfer.commit()
        self.assertEqual(self.target.volume, 31, "the loud volume must not come back over the music")

    def test_a_volume_that_could_not_be_set_is_restored_only_in_a_silent_room(self):
        """Another command had started the destination by then: its old volume is the louder one."""
        self.target.volume = 90
        transfer = self.transfer()
        test = self

        class Target(type(self.target)):
            @property
            def volume(self):
                return self.level

            @volume.setter
            def volume(self, value):
                self.level = value
                if value == 31:
                    self.state = test.now
                    raise OSError("offline")

        self.target.level = 90
        del self.target.volume
        self.target.__class__ = Target
        for self.now, problem, volume in (("PLAYING", "Cleanup could not be confirmed", 31),
                                          ("STOPPED", "Transfer could not be confirmed", 90)):
            self.target.state, self.target.level = "STOPPED", 90
            with self.subTest(self.now), self.assertRaisesRegex(RuntimeError, problem):
                transfer.commit()
            self.assertEqual(self.target.level, volume)
        self.assertEqual(self.calls, [])

    def test_a_destination_taken_by_another_group_is_left_there(self):
        third = Player("k", "Kitchen")
        transfer = self.transfer()
        def taken(source):
            self.calls.append("join")
            Group(third, self.target)
            raise ValueError("refused")
        self.target.join = taken
        with self.assertRaisesRegex(RuntimeError, "Cleanup could not be confirmed"):
            transfer.commit()
        self.assertEqual(self.calls, ["join"], "it is not ours to take out")
        self.assertEqual(self.target.volume, 31)

    def test_a_source_that_stopped_changes_nothing(self):
        transfer = self.transfer()
        self.source.state = "STOPPED"
        with self.assertRaisesRegex(RuntimeError, "not playing"):
            transfer.commit()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.target.volume, 13)

    def test_music_that_moved_keeps_its_volume(self):
        """The error came after the move: the target's old volume would be a jump."""
        transfer = self.transfer()
        unjoin = self.source.unjoin
        def moved_then_refused():
            unjoin()
            raise ValueError("bad answer")
        self.source.unjoin = moved_then_refused
        with self.assertRaisesRegex(RuntimeError, "could not be confirmed"):
            transfer.commit()
        self.assertEqual(self.calls, ["join", "source unjoin"])
        self.assertEqual(self.target.volume, 31)

    def test_a_cancel_once_the_music_is_moving_comes_too_late(self):
        transfer = self.transfer()
        unjoin = self.source.unjoin
        def cancel_while_moving():
            self.canceled = True
            unjoin()
        self.source.unjoin = cancel_while_moving
        self.assertIn("transferred", transfer.commit())

    def test_a_room_of_another_home_is_not_offered(self):
        self.source.all_zones = [self.source]
        with self.assertRaisesRegex(RuntimeError, "No available"):
            self.transfer()

    def test_no_free_destination(self):
        self.target.state = "PLAYING"
        with self.assertRaisesRegex(RuntimeError, "No available"):
            self.transfer()


if __name__ == "__main__":
    unittest.main()
