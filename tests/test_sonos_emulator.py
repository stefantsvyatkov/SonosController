"""End-to-end checks driven through the NVDA emulator.

These run the real add-on the way a user does: a key press goes through
``decide_executeGesture``, then through the gesture bindings, into the worker
thread, and back out as speech.

``FixedDefects`` covers the problems the code review found, asserted the way
they are meant to behave, and ``Cost`` puts a ceiling on how many speaker
requests a key press may make.
"""

import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import Session
from harness.session import default_household


class EmulatorTest(unittest.TestCase):
    def session(self, **kwargs):
        session = Session(**kwargs)
        self.addCleanup(session.close)
        return session

    def layer(self, **kwargs):
        session = self.session(**kwargs)
        session.press("kb:NVDA+shift+control+s")
        return session


class LayerBasics(EmulatorTest):
    def test_toggle_announces_the_selected_room(self):
        session = self.layer()
        self.assertEqual(session.speech[0], "Connecting...")
        self.assertIn("Sonos,", session.speech[1])
        self.assertEqual(session.mode, "layer")

    def test_volume_up_and_down(self):
        session = self.layer()
        up = session.press("kb:upArrow")[-1]
        down = session.press("kb:downArrow")[-1]
        self.assertEqual(up, "26 percent")
        self.assertEqual(down, "25 percent")

    def test_seeking_moves_without_a_word(self):
        session = self.layer()
        session.select_room("Living Room")
        playback = session.household.find("Living Room").playback
        before = playback.position
        self.assertEqual(session.press("kb:control+shift+rightArrow"), [])
        self.assertEqual(playback.position, before + 10)
        self.assertEqual(session.press("kb:control+shift+leftArrow"), [])
        self.assertEqual(playback.position, before)
        self.assertEqual(session.mode, "layer")

    def test_jumps_in_a_file_pressed_in_a_row_are_muted_once(self):
        """A speaker crackles as it enters an MP3 in the middle (the owner's ears, 31 December 2026)."""
        session = self.layer()
        session.select_room("Living Room")
        room = session.household.find("Living Room")
        room.playback.uri = "http://192.0.2.1:4100/sonosController/a/song.mp3"
        before, said = room.playback.position, len(session.speech)
        session.count_calls()
        session.press(*["kb:control+shift+rightArrow"] * 3, settle=False)
        self.assertTrue(session.settle())
        self.assertEqual(session.speech[said:], [])
        self.assertEqual(room.playback.position, before + 30)
        calls = [call for call in session.household.calls if call in ("set mute", "Seek")]
        self.assertEqual((calls[0], calls[-1], calls.count("set mute")), ("set mute", "set mute", 2))
        self.assertLess(calls.count("Seek"), 4)
        self.assertFalse(room.mute)

    def test_a_jump_key_held_down_is_never_too_much(self):
        """It said "Sonos is busy." fifteen times in a second and a half (31 December 2026)."""
        session = self.layer(latency=0.01)
        session.select_room("Living Room")
        room = session.household.find("Living Room")
        room.playback.uri = "http://192.0.2.1:4100/sonosController/a/song.mp3"
        room.playback.duration = 5400
        before, said = room.playback.position, len(session.speech)
        for _press in range(30):
            session.press("kb:control+shift+rightArrow", settle=False)
            time.sleep(0.033)
        self.assertTrue(session.settle())
        self.assertEqual(session.speech[said:], [])
        self.assertEqual(room.playback.position, before + 300)
        self.assertFalse(room.mute)

    def slow_jump(self):
        """A room muted for a jump the speaker does not answer until the event is set."""
        session = self.layer()
        session.select_room("Living Room")
        room = session.household.find("Living Room")
        room.playback.uri = "http://192.0.2.1:4100/sonosController/a/song.mp3"
        asked, answer = threading.Event(), threading.Event()
        self.addCleanup(answer.set)
        session.household.fail("Seek", lambda: (asked.set(), answer.wait(10)))
        session.press("kb:control+shift+rightArrow", settle=False)
        self.assertTrue(asked.wait(5))
        self.assertTrue(room.mute)
        return session, room, answer

    def test_leaving_the_layer_during_a_jump_gives_the_sound_back(self):
        session, room, answer = self.slow_jump()
        session.press("kb:escape", settle=False)
        answer.set()
        self.assertTrue(session.settle())
        self.assertEqual(session.mode, "off")
        self.assertFalse(room.mute)

    def test_nvda_ends_during_a_jump_only_after_the_sound_is_back(self):
        """The thread went with NVDA after a second, and the room stayed silent (Astra, 31 December 2026)."""
        session, room, answer = self.slow_jump()
        threading.Timer(1.5, answer.set).start()
        started = time.monotonic()
        session.plugin.terminate()
        self.assertFalse(room.mute)
        self.assertLess(time.monotonic() - started, 3)

    def test_nvda_does_not_wait_for_good_for_a_silent_room(self):
        session, _room, _answer = self.slow_jump()
        started = time.monotonic()
        session.plugin.terminate()
        self.assertLess(time.monotonic() - started, 5)

    def test_jumps_pressed_while_a_speaker_does_not_answer_all_count(self):
        """More than the queue holds: "Sonos is busy." for a held key (Fable, 31 December 2026)."""
        session, room, answer = self.slow_jump()
        before, said = room.playback.position, len(session.speech)
        for _press in range(20):
            session.press("kb:control+shift+rightArrow", settle=False)
        answer.set()
        self.assertTrue(session.settle())
        self.assertEqual(session.speech[said:], [])
        self.assertEqual(room.playback.position, min(room.playback.duration - 1, before + 210))

    def test_music_started_elsewhere_after_a_jump_in_the_pause_is_not_muted_later(self):
        session = self.layer()
        session.select_room("Living Room")
        room = session.household.find("Living Room")
        room.playback.uri, room.playback.state = "x-file-cifs://nas/song.mp3", "PAUSED_PLAYBACK"
        session.press("kb:control+shift+rightArrow")
        room.playback.state = "PLAYING"
        self.assertEqual(session.press("kb:space")[-1], "Pause")
        session.count_calls()
        self.assertEqual(session.press("kb:space")[-1], "Play")
        self.assertNotIn("set mute", session.household.calls)

    def test_left_and_right_move_between_groups(self):
        session = self.layer()
        first = session.press("kb:rightArrow")[-1]
        back = session.press("kb:leftArrow")[-1]
        self.assertNotEqual(first, back)

    def test_double_p_copies_the_track(self):
        session = self.layer()
        session.select_room("Living Room")
        session.press("kb:p")
        session.press("kb:p")
        self.assertEqual(session.clipboard.get("value"), "Blue Monday — New Order")
        self.assertIn("Copied", session.speech)

    def test_unrelated_key_leaves_the_layer_and_reaches_windows(self):
        session = self.layer()
        heard = session.press("kb:x")
        self.assertEqual(session.mode, "off")
        self.assertIn("<passed to Windows: kb:x>", heard)

    def test_escape_in_a_submode_returns_to_the_layer(self):
        session = self.layer()
        session.press("kb:f")
        self.assertEqual(session.mode, "menu:favorites")
        session.press("kb:escape")
        self.assertEqual(session.mode, "layer")

    def test_secure_mode_binds_nothing(self):
        session = self.session(secure=True)
        self.assertEqual(session.plugin.worker, None)
        self.assertEqual(session.bound_keys, [])


class Discovery(EmulatorTest):
    def test_saved_addresses_skip_the_broadcast_scan(self):
        house = default_household()
        session = self.session(household=house,
                               addresses=[p.ip_address for p in house.players])
        session.press("kb:NVDA+shift+control+s")
        self.assertIn("Sonos,", session.speech[1])
        # The fast path polls topology instead of running SSDP.
        self.assertIn("all_zones", house.calls)

    def test_addresses_are_remembered_after_discovery(self):
        session = self.layer()
        saved = session.conf["sonosController"]["knownAddresses"]
        self.assertEqual(sorted(saved.split(",")),
                         sorted(p.ip_address for p in session.household.players))


class Menus(EmulatorTest):
    def test_favorites_play_and_return(self):
        session = self.layer()
        session.press("kb:f")
        heard = session.press("kb:enter")[-1]
        self.assertTrue(heard.startswith(("Playing", "Starting")), heard)
        self.assertEqual(session.mode, "layer")

    def test_alarm_list_reads_the_existing_alarm(self):
        session = self.layer()
        heard = session.press("kb:a")[-1]
        self.assertIn("07:30", heard)
        self.assertIn("Living Room", heard)
        self.assertIn("Weekdays", heard)
        self.assertNotIn("WEEKDAYS", heard, "Sonos's code is not what the dialog calls it")

    def test_space_toggles_an_alarm(self):
        session = self.layer()
        session.press("kb:a")
        heard = session.press("kb:space")[-1]
        self.assertIn("off", heard)

    def test_sleep_timer_presets_move_with_left_and_right(self):
        session = self.layer()
        session.press("kb:s")
        self.assertEqual(session.press("kb:rightArrow")[-1], "5 minutes")
        self.assertEqual(session.press("kb:leftArrow")[-1], "Timer off")


class Grouping(EmulatorTest):
    def test_group_selection_applies(self):
        house = default_household()
        session = self.layer(household=house)
        session.select_room("Living Room")
        session.press("kb:g")
        session.press("kb:rightArrow", "kb:space")
        heard = session.press("kb:enter")[-1]
        self.assertTrue(heard.startswith("Playing rooms:"), heard)
        self.assertEqual(session.mode, "layer")

    def test_transfer_moves_playback(self):
        house = default_household()
        session = self.layer(household=house)
        session.select_room("Living Room")
        session.press("kb:t")
        heard = session.press("kb:space")[-1]
        self.assertIn("transferred", heard)
        self.assertEqual(house.find("Kitchen").playback.state, "PLAYING")


class Errors(EmulatorTest):
    def test_upnp_error_code_is_reported_plainly(self):
        from harness.sonos import SoCoUPnPException
        house = default_household()
        session = self.layer(household=house)
        session.select_room("Living Room")
        house.fail("Pause", SoCoUPnPException("no", error_code="701"))
        self.assertEqual(session.press("kb:space")[-1],
                         "Command unavailable. Sonos error 701.")

    def test_network_failure_does_not_leak_a_traceback(self):
        house = default_household()
        session = self.layer(household=house)
        house.fail("GetPositionInfo", OSError("unreachable"))
        self.assertEqual(session.press("kb:p")[-1], "Command failed. Try again.")

    def test_a_speaker_that_does_not_answer_is_said_and_not_logged_as_a_fault(self):
        house = default_household()
        session = self.layer(household=house)
        house.fail("GetPositionInfo", TimeoutError("timed out"))
        self.assertEqual(session.press("kb:p")[-1], "The speaker did not answer. Try again.")
        self.assertFalse([r for r in session.log.records if r[0] == "exception"])

    def test_no_rooms_is_explained(self):
        house = default_household()
        house.players.clear()
        session = self.session(household=house)
        heard = session.press("kb:NVDA+shift+control+s")
        self.assertIn("No Sonos rooms found.", heard)

    def test_an_expected_message_is_not_logged_as_a_fault(self):
        """Found by running the empty household in real NVDA.

        Every exception used to be logged with a traceback, including the
        messages the add-on raises on purpose and then speaks. NVDA's log is
        what users are asked to send to developers, so an expected condition
        must not look like a crash in it.
        """
        house = default_household()
        house.players.clear()
        session = self.session(household=house)
        session.press("kb:NVDA+shift+control+s")
        faults = [text for level, text in session.log.records
                  if level in ("error", "exception")]
        self.assertEqual(faults, [], "an expected message was logged as a fault")

    def test_an_unexpected_failure_is_still_logged_as_a_fault(self):
        house = default_household()
        session = self.layer(household=house)
        house.fail("GetPositionInfo", OSError("unreachable"))
        session.press("kb:p")
        faults = [text for level, text in session.log.records
                  if level in ("error", "exception")]
        self.assertTrue(faults, "a real failure must still reach NVDA's log")


class FixedDefects(EmulatorTest):
    """Behavior the review found wrong, now asserted the right way round."""

    def test_up_arrow_in_group_mode_keeps_the_selection(self):
        session = self.layer()
        session.select_room("Living Room")
        session.press("kb:g")
        session.press("kb:rightArrow", "kb:space")
        heard = session.press("kb:upArrow")
        self.assertEqual(session.mode, "group", "grouping must survive a volume key")
        self.assertIn("percent", heard[-1])
        # The selection is still live, so Enter still applies it.
        self.assertTrue(session.press("kb:enter")[-1].startswith("Playing rooms:"))

    def test_up_arrow_in_transfer_mode_keeps_the_selection(self):
        session = self.layer()
        session.select_room("Living Room")
        session.press("kb:t")
        heard = session.press("kb:downArrow")
        self.assertEqual(session.mode, "transfer")
        self.assertIn("percent", heard[-1])
        self.assertIn("transferred", session.press("kb:space")[-1])

    def numeric_field(self, name):
        """Walk one numeric alarm field and report what each key did."""
        session = self.layer()
        session.press("kb:a")
        seen = {}

        def inspect(dialog):
            control = dialog.focus_on(name)
            seen["role"] = control.role
            seen["start"] = self.number(control)
            dialog.press("up")
            seen["up"] = self.number(control)
            dialog.press("down")
            seen["down"] = self.number(control)
            dialog.press("pageup")
            seen["pageup"] = self.number(control)
            dialog.press("pagedown")
            seen["pagedown"] = self.number(control)
            return False

        session.on_dialog(inspect)
        session.press("kb:enter")
        return seen

    @staticmethod
    def number(control):
        value = getattr(control, "GetValue", None)
        return value() if value else int(control.GetStringSelection())

    def test_alarm_volume_slider_follows_the_arrows(self):
        seen = self.numeric_field("Volume (%)")
        self.assertEqual(seen["role"], "slider", "it should still be an ordinary slider")
        self.assertEqual(seen["up"], seen["start"] + 1, "Up must raise the volume")
        self.assertEqual(seen["down"], seen["start"], "Down must lower it again")

    def test_alarm_hour_dropdown_counts_up_on_up(self):
        seen = self.numeric_field("Hour")
        self.assertEqual(seen["role"], "combo box", "it should still be a dropdown")
        self.assertEqual(seen["up"], seen["start"] + 1, "Up must move to a later hour")
        self.assertEqual(seen["down"], seen["start"])

    def test_number_dropdown_home_is_smallest_and_end_largest(self):
        """Home and End still reach the extremes, and the ends join up.

        This used to assert that the ends stop.  The hours and minutes now wrap
        instead, so getting from 23 to 00 no longer means holding a key down.
        """
        session = self.layer()
        session.press("kb:a")
        seen = {}

        def inspect(dialog):
            hour = dialog.focus_on("Hour")
            dialog.press("end")
            seen["end"] = hour.GetStringSelection()
            dialog.press("up")
            seen["up at the end"] = hour.GetStringSelection()
            dialog.press("home")
            seen["home"] = hour.GetStringSelection()
            dialog.press("down")
            seen["down at the start"] = hour.GetStringSelection()
            return False

        session.on_dialog(inspect)
        session.press("kb:enter")
        self.assertEqual(seen, {"end": "23", "up at the end": "00",
                                "home": "00", "down at the start": "23"})

    def test_number_dropdowns_wrap_at_both_ends(self):
        """The alarm's hour and minute are a ring, pages included."""
        for name, last in (("Hour", "23"), ("Minute", "59")):
            with self.subTest(field=name):
                session = self.layer()
                session.press("kb:a")
                seen = {}

                def inspect(dialog, seen=seen, last=last):
                    field = dialog.focus_on(name)
                    dialog.press("end")
                    dialog.press("up")
                    seen["past the top"] = field.GetStringSelection()
                    dialog.press("down")
                    seen["back down again"] = field.GetStringSelection()
                    dialog.press("end")
                    dialog.press("pageup")
                    seen["page past the top"] = field.GetStringSelection()
                    return False

                session.on_dialog(inspect)
                session.press("kb:enter")
                self.assertEqual(seen["past the top"], "00")
                self.assertEqual(seen["back down again"], last)
                self.assertEqual(seen["page past the top"], "04",
                                 "a page past the last value lands five in")

    def test_duration_dropdowns_stop_at_both_ends(self):
        """A duration is a span, not a clock: its fields stop instead of wrapping."""
        for name, last in (("Duration hours", "23"), ("Duration minutes", "59")):
            with self.subTest(field=name):
                session = self.layer()
                session.press("kb:a")
                seen = {}

                def inspect(dialog, seen=seen):
                    mode = dialog.focus_on("Duration")
                    while mode.GetStringSelection() != "Custom":
                        dialog.press("down")
                    field = dialog.focus_on(name)
                    dialog.press("end")
                    dialog.press("up")
                    seen["up at the top"] = field.GetStringSelection()
                    dialog.press("end")
                    dialog.press("pageup")
                    seen["page at the top"] = field.GetStringSelection()
                    dialog.press("home")
                    dialog.press("down")
                    seen["down at the bottom"] = field.GetStringSelection()
                    dialog.press("pagedown")
                    seen["page at the bottom"] = field.GetStringSelection()
                    dialog.press("pageup")
                    seen["page up from the bottom"] = field.GetStringSelection()
                    return False

                session.on_dialog(inspect)
                session.press("kb:enter")
                self.assertEqual(seen, {"up at the top": last, "page at the top": last,
                                        "down at the bottom": "00", "page at the bottom": "00",
                                        "page up from the bottom": "05"})

    def test_a_new_alarm_repeats_once(self):
        """A one-off alarm is the safe default; it cannot keep going off unnoticed."""
        session = self.layer()
        session.press("kb:a")
        seen = {}

        def inspect(dialog):
            repeat = dialog.focus_on("Repeat")
            seen["order"] = list(repeat.choices)
            seen["selected"] = repeat.GetStringSelection()
            seen["stored"] = dialog.RECURRENCES[repeat.GetSelection()]
            return False

        session.on_dialog(inspect)
        session.press("kb:n")                 # N creates a new alarm
        self.assertEqual(seen["order"][0], "Once", "Once belongs at the top")
        self.assertEqual(seen["selected"], "Once")
        self.assertEqual(seen["stored"], "ONCE")

    def test_an_existing_alarm_keeps_its_own_repeat(self):
        session = self.layer()
        session.press("kb:a")
        seen = {}

        def inspect(dialog):
            seen["selected"] = dialog.focus_on("Repeat").GetStringSelection()
            return False

        session.on_dialog(inspect)
        session.press("kb:enter")             # edit the WEEKDAYS alarm already there
        self.assertEqual(seen["selected"], "Weekdays")

    def test_page_keys_move_five_in_the_arrows_direction(self):
        for name in ("Volume (%)", "Hour", "Minute"):
            with self.subTest(field=name):
                seen = self.numeric_field(name)
                self.assertEqual(seen["pageup"], seen["start"] + 5,
                                 "Page Up must add five, like five presses of Up")
                self.assertEqual(seen["pagedown"], seen["start"],
                                 "Page Down must undo it")

    def test_sleep_timer_rows_wrap(self):
        session = self.layer()
        session.press("kb:s")
        first = session.press("kb:downArrow")[-1]
        second = session.press("kb:downArrow")[-1]
        self.assertNotEqual(first, second, "the row list must wrap, not stop")

    def test_unload_does_not_block_nvda(self):
        house = default_household(latency=1.5)
        session = self.session(household=house)
        session.press("kb:NVDA+shift+control+s", settle=False)
        time.sleep(0.3)
        start = time.monotonic()
        session.plugin.terminate()
        self.assertLess(time.monotonic() - start, 2.0,
                        "unload must not wait out a slow speaker request")

    def test_alarm_dialog_stays_quiet_when_fields_appear(self):
        """Showing a field is not worth announcing; NVDA reads it on focus."""
        session = self.layer()
        session.press("kb:a")

        def inspect(dialog):
            repeat = dialog.focus_on("Repeat")
            while repeat.GetStringSelection() != "Selected days":
                dialog.press("down")
            self.assertIn("Days", [c.GetName() for c in dialog.tab_order()])
            during.extend(session.speech[before:])
            return False

        during = []
        session.on_dialog(inspect)
        before = len(session.speech)
        # Escape then says where the user is back, the alarm.
        self.assertEqual(session.press("kb:enter"), ["07:30, Living Room, on, Weekdays"])
        self.assertEqual(during, [], f"the dialog spoke: {during}")


class PageKeys(EmulatorTest):
    """Page Up and Page Down move five, in the arrows' direction, everywhere."""

    def test_main_layer_volume(self):
        session = self.layer()
        start = int(session.press("kb:upArrow")[-1].split()[0])
        self.assertEqual(session.press("kb:pageUp")[-1], f"{start + 5} percent")
        self.assertEqual(session.press("kb:pageDown")[-1], f"{start} percent")

    def test_volume_still_pages_inside_group_and_transfer(self):
        for key, mode in (("kb:g", "group"), ("kb:t", "transfer")):
            with self.subTest(mode=mode):
                session = self.layer()
                session.select_room("Living Room")
                session.press(key)
                before = int(session.press("kb:upArrow")[-1].split()[0])
                heard = session.press("kb:pageUp")[-1]
                self.assertEqual(heard, f"{before + 5} percent")
                self.assertEqual(session.mode, mode, "paging must not drop the mode")

    def test_speaker_settings_value(self):
        session = self.layer()
        session.press("kb:control+s")
        session.press("kb:rightArrow")            # Bass, 1
        self.assertEqual(session.press("kb:pageUp")[-1], "Bass, 6")
        self.assertEqual(session.press("kb:pageDown")[-1], "Bass, 1")

    def test_sleep_timer_presets_and_custom_row(self):
        session = self.layer()
        session.press("kb:s")
        session.press("kb:rightArrow")            # 5 minutes
        self.assertEqual(session.press("kb:pageUp")[-1], "30 minutes")
        session.press("kb:downArrow")             # the Custom row
        heard = session.press("kb:pageUp")[-1]
        self.assertTrue(heard.endswith("minutes"), heard)

    def test_lists_move_five_entries(self):
        house = default_household()
        for index in range(8):
            house.add_favorite(f"Station {index}", f"x-sonosapi-stream:s{index}")
        session = self.layer(household=house)
        session.press("kb:f")
        self.assertIn("1 of 10", session.speech[-1])
        self.assertIn("6 of 10", session.press("kb:pageDown")[-1])
        self.assertIn("1 of 10", session.press("kb:pageUp")[-1])

    def test_a_page_is_five_everywhere(self):
        """The step lives in one place, so nothing can drift."""
        from support import load
        self.assertEqual(load("util").PAGE_STEP, 5)
        self.assertEqual(load("backend").VOLUME_STEPS["pageUp"], 5)
        self.assertEqual(load("backend").VOLUME_STEPS["pageDown"], -5)


class SpeakerNaming(EmulatorTest):
    def test_a_room_named_after_its_model_is_said_once(self):
        house = default_household()
        house.find("Office").player_name = "Move 2"    # a Sonos Move 2
        session = self.layer(household=house)
        session.select_room("Move 2")
        heard = session.press("kb:control+s")[-1]
        self.assertIn("Move 2, Bass", heard)
        self.assertNotIn("Sonos Move 2", heard)

    def test_an_unrelated_room_name_still_gets_the_model(self):
        session = self.layer()
        heard = session.press("kb:control+s")[-1]
        self.assertIn("Sonos Era 100", heard)


class OptionalFFmpeg(EmulatorTest):
    """A speaker refusing a convertible stream offers the download."""

    PROBLEM = "The speaker rejected the audio format."

    class Relay:
        """Stands in for the real relay: refuses until FFmpeg arrives."""

        def __init__(self, error):
            self.error = error
            self.installed = False

        def play_url(self, *args, **kwargs):
            if self.installed:
                return "Playing Radio"
            raise self.error

        def close(self):
            pass

    def setUp(self):
        super().setUp()
        self.running = self.layer()
        self.running.select_room("Living Room")
        relayhooks = self.module("relayhooks")
        self.relay = self.running.plugin.relay = self.Relay(relayhooks.NeedsFFmpeg(self.PROBLEM))
        self.running.responder.message_answer = self.running.wx.YES

    def module(self, name):
        return sys.modules[f"{self.running.package.__name__}.{name}"]

    def play(self, install, dialog=None):
        """Hand the worker a URL, as the address dialog does; ``install`` stands in for the download."""
        ffmpeg = self.module("ffmpeg")
        plugin = self.running.plugin

        def finish(shown):
            """Wait as the real dialog does, handling what the thread reports."""
            deadline = time.monotonic() + 5
            while shown.returncode != self.running.wx.ID_OK and time.monotonic() < deadline:
                self.running.pump()
                time.sleep(0.005)
            return True

        self.running.on_dialog(dialog or finish)
        player = types.SimpleNamespace()
        player.group = types.SimpleNamespace(coordinator=player)
        self.running.speech.drain()
        with patch.object(ffmpeg, "install", install):
            plugin._enqueue(("urlPlay", (player, "http://example.com/a.ogg")))
            self.running.settle()
        return self.running.speech.drain()

    def test_saying_yes_downloads_and_plays_the_address(self):
        size = self.module("ffmpeg").SIZE
        shown = []

        def install(progress, canceled):
            progress((size + 1) // 2, size)
            self.running.callafter.put((lambda: shown.append(self.running.dialogs[-1].status.GetLabel()), (), {}))
            self.relay.installed = True

        heard = self.play(install)
        caption, offered, _style = self.running.responder.message_boxes[-1]
        self.assertEqual(offered, f"{self.PROBLEM}\n\nFFmpeg may be able to play this stream. Download FFmpeg (114 MB)?")
        self.assertEqual(shown, ["Downloaded 57 of 114 MB"])
        self.assertEqual(self.running.dialogs[-1].gauge.value, 50)
        self.assertEqual(heard, ["Playing Radio"], "what the user asked for is the whole answer")
        # No key closed the dialog, but the window behind it is still not worth a word.
        self.assertGreater(self.running.plugin.returnUntil, 0.0)

    def test_the_layer_leaves_the_keys_to_the_download(self):
        """Escape turned the layer off and left the download running."""
        ended = threading.Event()

        def install(progress, canceled):
            while not canceled():
                time.sleep(0.005)
            ended.set()
            raise self.module("ffmpeg").Canceled()

        def press_escape(dialog):
            self.assertEqual(dialog.read().splitlines()[1:], ["  Cancel  button"])
            for key in ("kb:tab", "kb:downArrow", "kb:escape"):
                self.assertIn(f"<passed to Windows: {key}>", self.running.press(key, settle=False))
            self.assertTrue(self.running.plugin.active)
            return False

        self.assertEqual(self.play(install, press_escape), ["Sonos"])
        self.assertTrue(ended.wait(5), "the download goes on after Cancel")
        self.running.settle()
        self.assertEqual(self.running.speech.drain(), [])
        self.assertEqual(self.running.mode, "layer")
        self.assertEqual(self.running.wx.Dialog.modal_hook, self.running._on_modal)

    def test_saying_no_reports_the_refusal_instead(self):
        self.running.responder.message_answer = self.running.wx.NO
        self.assertEqual(self.play(None), [self.PROBLEM])

    def test_a_failed_download_is_said_once_and_nothing_plays(self):
        unverified = "The FFmpeg download could not be verified."
        for error, said in ((OSError("[WinError 32] the network went away"), "Could not install FFmpeg. Try again later."),
                            (RuntimeError(unverified), unverified)):
            def explode(progress, canceled):
                raise error

            self.assertEqual(self.play(explode), [said])

    def test_unloading_the_add_on_under_the_question_downloads_nothing(self):
        def answer(*args):
            self.running.plugin.terminate()
            return self.running.wx.YES

        with patch.object(self.running.wx, "MessageBox", answer):
            self.assertEqual(self.play(lambda *args: self.fail("downloaded")), [])
        self.assertEqual(self.running.dialogs, [])

    def test_unloading_the_add_on_closes_the_download(self):
        def install(progress, canceled):
            while not canceled():
                time.sleep(0.005)
            raise self.module("ffmpeg").Canceled()

        def unload(dialog):
            dialog.returncode = None
            self.running.plugin.terminate()
            self.assertEqual(dialog.returncode, self.running.wx.ID_CANCEL)
            return False

        self.assertEqual(self.play(install, unload), [])


class Normalizing(EmulatorTest):
    """Files from this computer, which FFmpeg has to measure (the owner's polls, 31 December 2026)."""

    FILES = "Download FFmpeg (114 MB) to normalize computer files?\n\nChoose No to turn this setting off."
    NEWER = ("A newer version of FFmpeg is available. Download it (114 MB)?\n\n"
             "Choose No to keep the current version and skip this update.")

    def setUp(self):
        super().setUp()
        self.running = self.layer(normalize=True)
        self.running.select_room("Kitchen")
        self.plugin = self.running.plugin
        self.found = None
        self.plugin.relay = self.module("relayhooks").Relay(finder=lambda configured: self.found)
        self.addCleanup(self.plugin.relay.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.song = Path(folder.name) / "song.mp3"
        self.song.write_bytes(b"audio")
        self.played = []
        self.plugin.localFiles.play = self.play

    def module(self, name):
        return sys.modules[f"{self.running.package.__name__}.{name}"]

    def play(self, player, entry, canceled, agreed):
        self.played.append((player.player_name, entry["path"], self.plugin.leveling.on))
        return "Playing song"

    def choose(self):
        """Control+F with the song; the download, when there is one, puts an FFmpeg in place."""
        def answer(dialog):
            if hasattr(dialog, "path"):
                dialog.path.SetValue(str(self.song))
                self.running.on_dialog(answer)
                return True
            deadline = time.monotonic() + 5
            while dialog.returncode != self.running.wx.ID_OK and time.monotonic() < deadline:
                self.running.pump()
                time.sleep(0.005)
            return True

        def install(progress, canceled):
            self.found = self.song

        self.running.on_dialog(answer)
        with patch.object(self.module("ffmpeg"), "install", install):
            return self.running.press("kb:control+f")

    def questions(self):
        return [text for _caption, text, _style in self.running.responder.message_boxes]

    def test_yes_downloads_it_and_plays_the_file(self):
        self.running.responder.message_answer = self.running.wx.YES
        self.assertEqual(self.choose()[-1], "Playing song")
        self.assertEqual(self.questions(), [self.FILES])
        self.assertEqual(self.played, [("Kitchen", str(self.song), True)])
        self.choose()
        self.assertEqual(len(self.questions()), 1)

    def test_no_turns_it_off_and_asks_no_more(self):
        self.running.responder.message_answer = self.running.wx.NO
        self.assertEqual(self.choose()[-1], "Playing song")
        self.assertEqual(self.choose()[-1], "Playing song")
        self.assertEqual(self.questions(), [self.FILES])
        self.assertEqual(self.played, [("Kitchen", str(self.song), False)] * 2)
        self.assertFalse(self.running.conf["sonosController"]["normalizeFiles"])

    def test_the_history_asks_too(self):
        self.running.responder.message_answer = self.running.wx.NO
        self.choose()
        self.plugin.leveling.normalize = True
        self.running.press("kb:h")
        self.assertEqual(self.running.press("kb:enter")[-1], "Playing song")
        self.assertEqual(self.questions(), [self.FILES] * 2)

    def test_a_newer_one_is_offered_once(self):
        self.found = self.song
        self.running.responder.message_answer = self.running.wx.NO
        ffmpeg = self.module("ffmpeg")
        with patch.object(ffmpeg, "outdated", return_value=True):
            self.assertEqual(self.choose()[-1], "Playing song")
            self.assertEqual(self.choose()[-1], "Playing song")
        self.assertEqual(self.questions(), [self.NEWER])
        self.assertEqual([on for _room, _path, on in self.played], [True, True], "the older one goes on working")
        self.assertEqual(self.running.conf["sonosController"]["ffmpegDeclined"], ffmpeg.VERSION)

    def test_the_setting_is_with_shuffle_and_repeat(self):
        session = self.running
        session.household.find("Kitchen").playback.uri = "x-rincon-queue:kitchen#0"
        self.assertEqual(session.press("kb:control+p"), ["Settings. Shuffle, off"])
        self.assertEqual(session.press("kb:upArrow"), ["Normalize computer files, on"])
        self.assertEqual(session.press("kb:rightArrow"), ["Normalize computer files, off"])
        self.assertFalse(self.plugin.leveling.normalize)
        self.assertFalse(session.conf["sonosController"]["normalizeFiles"])
        self.assertEqual(session.press("kb:leftArrow"), ["Normalize computer files, on"])
        self.assertTrue(session.conf["sonosController"]["normalizeFiles"])

    def test_it_is_off_until_somebody_turns_it_on(self):
        """The owner, 31 December 2026: who wants it turns it on."""
        self.running.close()
        session = self.layer()
        self.assertNotIn("normalizeFiles", session.conf["sonosController"])
        self.assertIs(session.plugin.leveling.normalize, False)
        self.assertEqual(session.package.CONFIG_SPEC["normalizeFiles"], "boolean(default=False)")
        session.close()

    def test_it_is_remembered_as_the_configuration_file_has_it(self):
        self.running.close()
        for saved, wanted in (("False", False), ("True", True), (False, False)):
            session = self.layer(normalize=saved)
            self.assertIs(session.plugin.leveling.normalize, wanted)
            session.close()


class Cost(EmulatorTest):
    """Round-trip budgets, so a regression in responsiveness is visible."""

    def test_browsing_settings_costs_nothing(self):
        session = self.layer()
        session.press("kb:control+s")
        session.count_calls()
        session.press("kb:downArrow", "kb:downArrow", "kb:upArrow")
        self.assertEqual(session.count_calls(reset=False), 0,
                         "moving between settings must read from the snapshot")

    def test_capabilities_are_probed_once_per_room(self):
        """Gating each option separately once cost 420 checks instead of 20."""
        house = default_household()
        for name in ("Kitchen", "Office", "TV Room"):
            house.find(name)._coordinator = house.find("Living Room").uid
        session = self.layer(household=house)
        session.count_calls()
        session.press("kb:control+s")
        checks = [c for c in session.household.calls if c.startswith("capability")]
        rooms = len(house.players)
        self.assertLessEqual(len(checks), rooms * 6,
                             "capability checks must not scale with the option count")

    def test_changing_one_setting_writes_and_confirms(self):
        session = self.layer()
        session.press("kb:control+s")
        session.count_calls()
        session.press("kb:rightArrow")
        self.assertLessEqual(session.count_calls(reset=False), 2)

    def test_a_folder_costs_one_request_per_batch(self):
        import os
        import shutil
        import tempfile
        house = default_household()
        session = self.layer(household=house)
        folder = tempfile.mkdtemp(prefix="sonos-emu-")
        self.addCleanup(shutil.rmtree, folder, True)
        for index in range(32):
            with open(os.path.join(folder, f"track {index:02d}.mp3"), "wb") as handle:
                handle.write(bytes([0xFF, 0xFB]) + bytes(400))

        def choose(dialog):
            dialog.focus_on("Open").key("down")          # Folder
            dialog.focus_on("Path").SetValue(folder)
            return True

        session.on_dialog(choose)
        session.count_calls()
        session.press("kb:control+f")
        adds = [c for c in session.household.calls if c == "AddMultipleURIsToQueue"]
        self.assertEqual(len(adds), 2, "32 tracks should take two batched requests")


if __name__ == "__main__":
    unittest.main(verbosity=2)
