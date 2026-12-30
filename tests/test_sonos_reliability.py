"""What must hold when speakers, saved data or the user do the unexpected.

Most of these came from the review of December 2026: two Sonos systems on one
network, a change of rooms the user interrupts, keys pressed before a refusal
is heard, and what an alarm keeps when only its time is edited.
"""

import datetime
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from harness import Session, nvda
from harness.sonos import default_household

SOUND = "x-rincon-cpcontainer:1006206cspotify"
METADATA = "<DIDL-Lite><item><dc:title>Morning</dc:title></item></DIDL-Lite>"


class ReliabilityTest(unittest.TestCase):
    def layer(self, house=None):
        self.session = Session(household=house) if house else Session()
        self.addCleanup(self.session.close)
        self.house = self.session.household
        self.session.press("kb:NVDA+shift+control+s")
        self.session.select_room("Living Room")
        self.session.speech.drain()
        return self.session

    def press(self, *keys, **kwargs):
        return self.session.press(*keys, **kwargs)


class TwoHomes(ReliabilityTest):
    """Speakers left on the S1 app are a system of their own."""

    def setUp(self):
        house = default_household()
        for player in house.players:
            player.home = "S2"
        house.add("Cabin", "Sonos Play:5").home = "S1"
        self.layer(house)

    def walk(self, key):
        first = self.press(key)[-1].split(",")[0]
        heard = [first]
        while len(heard) < 10:
            name = self.press(key)[-1].split(",")[0]
            if name == first:
                break
            heard.append(name)
        return heard

    def test_every_room_is_still_reached(self):
        self.assertIn("Cabin", self.walk("kb:rightArrow"))

    def test_only_rooms_of_the_same_home_are_offered(self):
        for key in ("kb:g", "kb:t"):
            with self.subTest(key):
                self.press(key)
                heard = self.walk("kb:rightArrow")
                self.assertTrue(any("Kitchen" in text for text in heard), heard)
                self.assertFalse(any("Cabin" in text for text in heard), heard)
                self.press("kb:escape")

    def test_an_alarm_cannot_be_given_to_the_other_home(self):
        rooms = []

        def read(dialog):
            rooms.extend(dialog.focus_on("Room").choices)
            return False

        self.session.on_dialog(read)
        self.press("kb:a", "kb:n")
        self.assertIn("Kitchen", rooms)
        self.assertNotIn("Cabin", rooms)

    def test_each_home_shows_its_own_alarms(self):
        # The first home's list has the higher number, and the second one's was taken for an old copy of it.
        for hour in (6, 7, 8):
            self.house.add_alarm(self.house.find("Living Room"), start=f"0{hour}:00:00")
        cabin = self.house.add_alarm(self.house.find("Cabin"), start="09:15:00")
        self.press("kb:a", "kb:escape")
        self.session.select_room("Cabin")
        self.assertRegex(self.press("kb:a")[-1], r"^Alarms\. 09:15, Cabin, on")
        self.press("kb:space")
        self.assertFalse(self.house.alarms[cabin]["enabled"])
        self.assertTrue(all(a["enabled"] for i, a in self.house.alarms.items() if i != cabin))
        self.press("kb:escape")
        self.session.select_room("Living Room")
        self.assertIn("Living Room", self.press("kb:a")[-1])

    def test_an_open_alarm_list_stays_with_its_home(self):
        """Its home drops off the network, so the selected room becomes one of the other home."""
        self.press("kb:a")
        rooms = []

        def read(dialog):
            rooms.extend(dialog.focus_on("Room").choices)
            return False

        self.session.on_dialog(read)
        controller = sys.modules[self.session.package.__name__ + ".backend"].Controller
        cabin = self.house.find("Cabin").group
        with patch.object(controller, "current", lambda _self: cabin):
            self.press("kb:n")
        self.assertIn("Kitchen", rooms)
        self.assertNotIn("Cabin", rooms)


class SilentRoom(ReliabilityTest):
    """The selected room falls asleep or leaves the network while the layer is on."""

    def setUp(self):
        self.layer()
        self.before = self.state()
        self.house.find("Living Room").online = False

    def state(self):
        return {p.uid: (p._values["volume"], p._values["mute"], p.playback.state, p._coordinator)
                for p in self.house.players}

    def test_no_command_reaches_another_room(self):
        for key in ("kb:upArrow", "kb:pageDown", "kb:m", "kb:space", "kb:shift+g", "kb:shift+f",
                    "kb:u", "kb:control+f", "kb:g", "kb:t", "kb:f", "kb:s", "kb:a", "kb:control+s", "kb:control+p"):
            with self.subTest(key):
                self.assertEqual(self.press(key), ["Living Room, not responding"])
                self.assertEqual(self.session.mode, "layer")
        self.assertEqual(self.state(), self.before)
        self.assertEqual(self.session.conf["sonosController"]["selectedRoom"], self.house.find("Living Room").uid)

    def test_the_arrows_name_another_room_and_go_on_there(self):
        heard = self.press("kb:rightArrow")[-1]
        self.assertRegex(heard, r"^\w[\w ]*, \d+ percent$")
        self.assertNotIn("Living Room", heard)
        self.assertRegex(self.press("kb:upArrow")[-1], r"^\d+ percent$")

    def test_the_room_works_again_once_it_answers(self):
        self.press("kb:upArrow")
        self.house.find("Living Room").online = True
        volume = self.before[self.house.find("Living Room").uid][0]
        self.assertEqual(self.press("kb:upArrow"), [f"{volume + 1} percent"])

    def test_the_first_command_after_no_room_was_found_changes_nothing(self):
        for player in self.house.players:
            player.online = False
        self.press("kb:NVDA+shift+control+s", "kb:NVDA+shift+control+s")
        for player in self.house.players:
            player.online = player.player_name != "Living Room"
        self.assertEqual(self.press("kb:upArrow"), ["The speaker did not answer. Try again."])
        self.assertEqual(self.state(), self.before)


class HeldKeys(ReliabilityTest):
    """A key held down repeats faster than a speaker answers."""

    def hold(self, key, times=20):
        for _ in range(times):
            self.press(key, settle=False)
            time.sleep(0.01)

    def test_the_volume_stops_soon_after_the_key_is_let_go(self):
        self.layer()
        self.house.latency = 0.05
        room = self.house.find("Living Room")
        room._values["volume"] = 10
        self.hold("kb:pageUp")
        released = room._values["volume"]
        self.session.settle()
        self.assertLessEqual(room._values["volume"] - released, 10)
        self.assertNotIn("Sonos is busy.", self.session.speech.drain())

    def test_a_setting_stops_soon_after_the_key_is_let_go(self):
        self.layer()
        self.press("kb:control+s")
        self.house.latency = 0.05
        room = self.house.find("Living Room")
        self.hold("kb:leftArrow", 12)
        released = room._values["bass"]
        self.session.settle()
        self.assertLessEqual(released - room._values["bass"], 2)

    def test_the_same_key_counts_again_after_another_command(self):
        self.layer()
        self.house.latency = 0.05
        rooms = {p.player_name: p._values["volume"] for p in self.house.players}
        for key in ("kb:p", "kb:upArrow", "kb:rightArrow", "kb:upArrow"):
            self.press(key, settle=False)
        self.session.settle()
        raised = [p.player_name for p in self.house.players if p._values["volume"] == rooms[p.player_name] + 1]
        self.assertEqual(len(raised), 2, raised)

    def test_separate_presses_all_count(self):
        self.layer()
        room = self.house.find("Living Room")
        start = room._values["volume"]
        self.press(*["kb:upArrow"] * 6)
        self.assertEqual(room._values["volume"], start + 6)


class Centered(ReliabilityTest):
    """Every dialog opens in the middle of the screen; NVDA's hidden window, its parent, is near the corner."""

    def test_the_alarm_dialog_also_after_it_grew(self):
        self.layer()
        centered = []

        def look(dialog):
            centered.append(dialog.centered)
            dialog.centered = False
            repeat = dialog.controls["recurrence"]
            repeat.SetSelection(4)
            dialog.updateFields()
            centered.append(dialog.centered)
            return False

        self.session.on_dialog(look)
        self.press("kb:a", "kb:n")
        self.assertEqual(centered, [True, True])

    def test_the_local_files_dialog(self):
        self.layer()
        centered = []
        self.session.on_dialog(lambda dialog: centered.append(dialog.centered))
        self.press("kb:control+f")
        self.assertEqual(centered, [True])

    def test_the_download_dialog(self):
        self.layer()
        from globalPlugins.sonosController.dialogs import DownloadDialog
        self.assertTrue(DownloadDialog(None, lambda: None).centered)


class MenuKeysElsewhere(ReliabilityTest):
    """Enter, Delete, F2 and N where they have nothing to do (the owner's poll, 28 December 2026)."""

    KEYS = ("kb:enter", "kb:delete", "kb:f2", "kb:n")

    def test_they_do_nothing_in_the_layer(self):
        self.layer()
        self.assertEqual(self.press(*self.KEYS), [])
        self.assertEqual(self.session.mode, "layer")

    def test_delete_after_a_favorite_was_played_stays_in_the_layer(self):
        self.layer()
        self.assertEqual(self.press("kb:f", "kb:enter")[-1], "Playing Test Radio")
        self.assertEqual(self.press("kb:delete"), [])
        self.assertEqual(self.session.mode, "layer")

    def test_a_menu_without_a_use_for_them_stays_open(self):
        self.layer()
        for opening, mode, unused in (("kb:control+s", "settings", self.KEYS),
                                      ("kb:s", "menu:timer", ("kb:delete", "kb:f2", "kb:n")),
                                      ("kb:f", "menu:favorites", ("kb:n",)),
                                      ("kb:a", "menu:alarms", ("kb:f2",)),
                                      ("kb:g", "group", ("kb:delete", "kb:f2", "kb:n"))):
            with self.subTest(mode):
                if mode == "group":
                    self.house.find("Living Room").playback.state = "PLAYING"
                self.press(opening)
                self.assertEqual(self.press(*unused), [])
                self.assertEqual(self.session.mode, mode)
                self.press("kb:escape")

    def test_space_plays_the_selected_entry(self):
        self.layer()
        self.assertEqual(self.press("kb:f", "kb:space")[-1], "Playing Test Radio")
        self.assertEqual(self.press("kb:h", "kb:space")[-1], "Playing Test Radio")
        self.assertEqual(self.session.mode, "layer")

    def test_another_key_still_leaves_and_goes_through(self):
        self.layer()
        self.assertEqual(self.press("kb:j"), ["<passed to Windows: kb:j>", "Sonos off."])


class OwnToggleKey(ReliabilityTest):
    """The layer's command on a key of the user's own, from NVDA's Input gestures."""

    def test_it_turns_the_layer_off(self):
        self.layer()
        plugin = self.session.plugin
        gesture = nvda.Gesture("kb:control+shift+f9")
        gesture.script = plugin.script_toggle
        self.assertTrue(self.session.inputCore.decide_executeGesture.decide(gesture))
        gesture.script(gesture)
        self.session.settle()
        self.assertFalse(plugin.active)
        self.assertEqual(self.session.speech.drain(), ["Sonos off."])

    def test_it_does_nothing_in_secure_mode(self):
        self.session = Session(secure=True)
        self.addCleanup(self.session.close)
        self.session.plugin.script_toggle(None)
        self.assertFalse(self.session.plugin.active)
        self.assertEqual(self.session.bound_keys, [])
        self.assertEqual(self.session.speech.drain(), [])

    def test_the_keys_of_an_open_dialog_stay_its_own(self):
        self.layer()
        plugin = self.session.plugin
        heard = []

        def toggle(_dialog):
            plugin.script_toggle(None)
            plugin.script_toggle(None)
            heard.append([key for key in self.session.bound_keys if "nvda" not in key])
            return False

        self.session.on_dialog(toggle)
        self.press("kb:a", "kb:n")
        self.assertEqual(heard, [[]])
        self.assertIn("kb:p", self.session.bound_keys)


class InterruptedRooms(ReliabilityTest):
    def interrupt(self, call, script):
        """Press Escape, or leave the layer, while the speaker handles ``call``."""
        def fault():
            self.house.faults.pop(call)
            script(self.session.plugin)
        self.house.fail(call, fault)

    def test_a_group_left_half_made_is_said_after_escape(self):
        self.layer()
        self.press("kb:g", "kb:rightArrow", "kb:space")
        self.interrupt("join", lambda plugin: plugin.script_back(None))
        self.assertEqual(self.press("kb:enter"),
                         ["Sonos", "Grouping canceled. Some changes may remain."])

    def test_and_after_leaving_the_layer(self):
        self.layer()
        self.press("kb:g", "kb:rightArrow", "kb:space")
        self.interrupt("join", lambda plugin: plugin.script_exit(None))
        heard = self.press("kb:enter")
        self.assertCountEqual(heard, ["Canceling... Sonos off.",
                                      "Grouping canceled. Some changes may remain."])

    def test_escape_between_the_result_and_its_announcement_loses_nothing(self):
        """The worker had finished and queued the message; Escape then came first."""
        self.layer()
        self.press("kb:g", "kb:rightArrow", "kb:space")
        self.session.press("kb:enter", settle=False)
        deadline = time.monotonic() + 5
        while self.session.callafter.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.session.plugin.script_back(None)
        self.session.settle()
        self.assertEqual(self.session.speech.drain(), ["Sonos", "Playing rooms: Living Room, Office"])

    def test_an_interrupted_split_is_said_as_one(self):
        self.layer()
        for name in ("Kitchen", "Office"):
            self.house.find(name).join(self.house.find("Living Room"))
        self.interrupt("unjoin", lambda plugin: plugin.script_exit(None))
        self.assertCountEqual(self.press("kb:shift+g"), [
            "Canceling... Sonos off.", "Splitting canceled. Some rooms may still be grouped."])

    def test_a_canceled_transfer_is_undone_and_said(self):
        self.layer()
        before = self.house.topology()
        volumes = [p.playback.state for p in self.house.players], self.house.find("Kitchen").volume
        self.press("kb:t")
        self.interrupt("join", lambda plugin: plugin.script_back(None))
        self.assertEqual(self.press("kb:enter"), ["Sonos", "Transfer canceled."])
        self.assertEqual(self.house.topology(), before)
        self.assertEqual(([p.playback.state for p in self.house.players],
                          self.house.find("Kitchen").volume), volumes)

    def test_leaving_a_mode_where_nothing_was_begun_cancels_nothing(self):
        for key in ("kb:g", "kb:t"):
            with self.subTest(key):
                self.layer()
                self.press(key)
                self.assertEqual(self.press("kb:NVDA+shift+control+s"), ["Sonos off."])


class SpeakerSettings(ReliabilityTest):
    def test_a_value_that_cannot_be_read_back_is_not_said_as_set(self):
        self.layer()
        heard = self.press("kb:control+s")[-1]
        self.assertIn("Bass", heard)
        before = self.house.find("Living Room").bass
        self.house.fail("get bass", TimeoutError("no answer"))
        self.assertEqual(self.press("kb:rightArrow"), ["Could not confirm the new value for Bass."])
        self.house.faults.clear()
        self.press("kb:rightArrow")
        self.assertEqual(self.house.find("Living Room").bass, before + 2)

    def test_a_change_that_timed_out_is_read_again(self):
        """The speaker may have applied it: the old value would make the next step wrong."""
        self.layer()
        self.press("kb:control+s")
        room = self.house.find("Living Room")
        before = room.bass

        def applied_but_silent():
            room._values["bass"] = before + 1
            raise TimeoutError("no answer")

        self.house.fail("set bass", applied_but_silent)
        self.press("kb:rightArrow")
        self.house.faults.clear()
        self.press("kb:rightArrow")
        self.assertEqual(room.bass, before + 2)

    def test_a_command_in_a_menu_says_only_its_result(self):
        self.layer()
        self.press("kb:f")
        self.assertEqual(self.press("kb:b"), self.press("kb:b"))
        self.press("kb:f")
        self.assertEqual(self.press("kb:escape"), ["Sonos"])

    def test_a_key_pressed_before_the_refusal_changes_nothing(self):
        """The settings of the last room stayed in place when another room's would not open."""
        self.layer()
        self.press("kb:control+s", "kb:escape", "kb:rightArrow")
        values = [dict(p._values) for p in self.house.players]
        self.house.fail("group", TimeoutError("no answer"))
        for name in ("get_speaker_info", "all_zones", "capability"):
            self.house.fail(name, TimeoutError("no answer"))
        self.session.press("kb:control+s", settle=False)
        self.session.press("kb:rightArrow", settle=False)
        self.session.settle()
        self.house.faults.clear()
        self.assertEqual([dict(p._values) for p in self.house.players], values)


class ConvertedStation(ReliabilityTest):
    """On a real speaker Play after Pause of a stream converted here ended in silence."""

    def test_space_stops_it_and_pauses_files(self):
        self.layer()
        playback = self.house.find("Living Room").coordinator().playback
        for uri, said, state in (
                ("http://192.0.2.9:9000/sonosController/token/radio.mp3", "Stopped", "STOPPED"),
                ("http://192.0.2.9:9000/song.mp3", "Pause", "PAUSED_PLAYBACK"),
                ("x-rincon-queue:RINCON_1#0", "Pause", "PAUSED_PLAYBACK")):
            with self.subTest(uri=uri):
                playback.uri, playback.state, playback.actions = uri, "PLAYING", ["Play", "Stop", "Pause"]
                self.assertEqual(self.press("kb:space"), [said])
                self.assertEqual(playback.state, state)
                self.assertEqual(self.press("kb:space"), ["Play"])


    def test_space_stops_it_once_for_a_group(self):
        self.layer()
        living, kitchen = self.house.find("Living Room"), self.house.find("Kitchen")
        kitchen.join(living)
        living.playback.uri = "http://192.0.2.9:9000/sonosController/token/radio.mp3"
        living.playback.state, living.playback.actions = "PLAYING", ["Play", "Stop", "Pause"]
        self.house.reset_calls()
        self.assertEqual(self.press("kb:space"), ["Stopped"])
        self.assertEqual((self.house.calls.count("Stop"), self.house.calls.count("Pause")), (1, 0))


class AlarmDeleted(ReliabilityTest):
    """A deleted alarm is gone, also while another speaker still lists it."""

    def test_a_speaker_that_still_lists_the_alarm(self):
        self.layer()
        self.house.alarms.clear()
        for start in ("07:00:00", "08:00:00"):
            self.house.add_alarm(self.house.find("Kitchen"), start=start)
        self.assertIn("07:00", self.press("kb:a")[-1])
        store = self.session.alarms_module.Alarms
        real, late = store.update, dict(self.house.alarms)

        def stale(alarms, zone=None):
            now, self.house.alarms = self.house.alarms, late
            try:
                real(alarms, zone)
            finally:
                self.house.alarms = now

        store.update = stale
        self.addCleanup(setattr, store, "update", real)
        self.session.responder.message_answer = self.session.wx.YES
        self.assertRegex(self.press("kb:delete")[-1], r"^Alarm deleted\. 08:00")
        self.assertRegex(self.press("kb:delete")[-1], r"^Alarm deleted\. New alarm")


class AlarmListUnread(ReliabilityTest):
    """The change is made, and only the list cannot be read again after it."""

    def setUp(self):
        self.layer()
        self.house.alarms.clear()
        self.living = self.house.find("Living Room")
        self.ids = [self.house.add_alarm(self.living, start=start) for start in ("07:00:00", "08:00:00")]
        self.press("kb:a")
        self.house.fail("ListAlarms", TimeoutError("no answer"))

    def test_a_deleted_alarm_cannot_come_back(self):
        self.session.responder.message_answer = self.session.wx.YES
        self.assertRegex(self.press("kb:delete")[-1], r"^Alarm deleted\. 08:00")
        # Space once made the deleted alarm anew: SoCo had taken its number away.
        self.assertRegex(self.press("kb:space")[-1], r"^08:00, Living Room, off")
        self.assertEqual(list(self.house.alarms), self.ids[1:])

    def test_an_alarm_is_deleted_also_when_the_next_one_cannot_be_named(self):
        self.session.responder.message_answer = self.session.wx.YES
        menu = sys.modules[self.session.package.__name__ + ".menus"].AlarmMenu
        real = menu.describe

        def describe(alarms):
            if len(alarms.items) == 1:
                raise TimeoutError("no answer")
            return real(alarms)

        with patch.object(menu, "describe", describe):
            self.assertEqual(self.press("kb:delete")[-1], "Alarm deleted.")
        self.assertEqual(list(self.house.alarms), self.ids[1:])

    def test_a_saved_alarm_is_said_to_be_saved(self):
        def later(dialog):
            dialog.controls["timeHour"].SetSelection(9)
            return True

        self.session.on_dialog(later)
        self.assertEqual(self.press("kb:enter")[-1], "Alarm saved.")
        self.assertEqual(str(self.house.alarms[self.ids[0]]["start_time"]), "09:00:00")


class AlarmKeeps(ReliabilityTest):
    """Editing one thing about an alarm leaves the rest as the Sonos app made it."""

    def setUp(self):
        self.layer()
        self.living = self.house.find("Living Room")
        self.house.alarms.clear()

    def edit(self, change, **alarm):
        alarm_id = self.house.add_alarm(self.living, **alarm)

        def answer(dialog):
            change(dialog)
            return True

        self.session.on_dialog(answer)
        self.press("kb:a")
        self.session.count_calls()
        self.press("kb:enter")
        self.assertIn("SaveAlarm", self.house.calls)
        return self.house.alarms[alarm_id]

    @staticmethod
    def later(dialog):
        dialog.focus_on("Hour")
        dialog.press("up")

    def test_the_sound_and_its_order_stay(self):
        # Recognized as a favorite, the alarm used to get the favorite's own
        # description and lose its playback order.
        self.house.add_favorite("Morning", SOUND, "object.item.audioItem.musicTrack")
        saved = self.edit(self.later, start="07:30:00", program_uri=SOUND,
                          program_metadata=METADATA, play_mode="SHUFFLE")
        self.assertEqual(saved["start_time"], datetime.time(8, 30))
        self.assertEqual((saved["program_uri"], saved["program_metadata"], saved["play_mode"]),
                         (SOUND, METADATA, "SHUFFLE"))

    def test_an_address_with_its_own_description_stays(self):
        address = "http://radio.example/live.mp3"
        saved = self.edit(self.later, program_uri=address, program_metadata=METADATA)
        self.assertEqual((saved["program_uri"], saved["program_metadata"]), (address, METADATA))

    def test_the_seconds_stay_until_the_time_is_changed(self):
        saved = self.edit(lambda dialog: None, start="07:30:15", duration="00:00:45")
        self.assertEqual((saved["start_time"], saved["duration"]),
                         (datetime.time(7, 30, 15), datetime.time(0, 0, 45)))
        self.house.alarms.clear()
        self.assertEqual(self.edit(self.later, start="07:30:15")["start_time"], datetime.time(8, 30))

    def test_another_sound_replaces_everything_about_the_old_one(self):
        def chime(dialog):
            sound = dialog.focus_on("Sound")
            while sound.GetStringSelection() != "Sonos chime":
                dialog.press("down")

        saved = self.edit(chime, program_uri=SOUND, program_metadata=METADATA, play_mode="SHUFFLE")
        self.assertEqual((saved["program_uri"], saved["program_metadata"], saved["play_mode"]),
                         (None, "", "NORMAL"))


class FavoritesThatFail(ReliabilityTest):
    def setUp(self):
        self.layer()
        library = self.session.plugin.library
        module = sys.modules[type(library).__module__]
        self.local = module.url_entry("http://radio.example/live.mp3", "Local Radio")
        self.sonos = module.sonos_entry("Old Station", "x-sonosapi-stream:gone")
        library.load()

    def test_one_damaged_favorite_leaves_the_others(self):
        class Damaged:
            title = "Broken"
            item_id = "FV:2/99"

            @property
            def reference(self):
                raise LookupError("DIDL metadata without a resource")

        self.house.favorites.insert(0, Damaged())
        self.assertEqual(self.press("kb:f"), ["Sonos favorites. Test Radio, 1 of 2"])

    def test_local_favorites_open_without_the_sonos_ones(self):
        self.session.plugin.library.add_favorite(self.local)
        self.house.fail("get_sonos_favorites", TimeoutError("no answer"))
        self.assertEqual(self.press("kb:f"), ["Local favorites. Local Radio, 1 of 1"])
        self.assertEqual(self.press("kb:leftArrow"), ["Could not load Sonos favorites. Try again."])
        self.house.faults.clear()
        self.press("kb:leftArrow")
        self.assertEqual(self.press("kb:leftArrow"), ["Sonos favorites. Test Radio, 1 of 2"])

    def test_shift_f_does_not_call_a_removed_favorite_one(self):
        self.session.plugin.library.remember(self.sonos)
        self.press("kb:h")
        self.assertEqual(self.press("kb:shift+f"), ["This Sonos favorite is no longer available."])


if __name__ == "__main__":
    unittest.main()
