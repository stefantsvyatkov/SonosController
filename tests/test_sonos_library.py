"""Local favorites and the history (F, Shift+F, H, Delete and F2), through the emulator.

The owner's polls of 10 and 11 November 2026 set the behavior: F has two
sections, Sonos favorites and Local favorites, switched with Left and Right;
Shift+F adds what the add-on is playing to Local favorites and what the Sonos app
started to Sonos favorites, and in the history the selected entry; Delete asks
before removing anything; F2 renames, in both sections.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import Session
from harness.sonos import DidlItem, DidlMusicTrack, DidlResource, didl
from support import load

library = load("library")


class Relay:
    """Plays a URL on the simulated speaker the way the real relay reports it."""

    def __init__(self, played, names):
        self.played = played
        self.names = names
        self.calls = []

    def play_url(self, player, url, canceled, progress, addresses=()):
        self.calls.append(url)
        player.play_uri(url, meta="", start=True)
        name = self.names.get(url, url)
        return self.played(f"Playing {name}", name)

    def close(self):
        pass


STATION = "http://radio.example/live.mp3"


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.session = Session()
        self.addCleanup(self.session.close)
        util = sys.modules[self.session.package.__name__ + ".util"]
        self.relay = Relay(util.Played, {STATION: "Example Radio"})
        self.session.plugin.relay = self.relay
        self.session.press("kb:NVDA+shift+control+s")
        self.session.select_room("Living Room")
        self.session.speech.drain()

    def press(self, *keys):
        return self.session.press(*keys)[-1]

    def localfiles(self):
        return sys.modules[self.session.package.__name__ + ".localfiles"]

    def folder(self, track="one"):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / (track + ".mp3")).write_bytes(b"audio")
        return folder

    def play_folder(self, folder, meanwhile=lambda: None):
        """Control+F with the real server on this computer; the simulated speaker never fetches."""
        def choose(dialog):
            dialog.kind.SetSelection(1)
            dialog.onKind(None)
            dialog.recursive.SetValue(True)
            dialog.path.SetValue(str(folder))
            meanwhile()
            return True

        requested = patch.object(self.localfiles().Share, "was_requested", return_value=True)
        if not isinstance(self.localfiles().Share.was_requested, Mock):
            requested.start()
            self.addCleanup(requested.stop)
        for module in ("localfiles", "relay"):
            name = f"{self.session.package.__name__}.{module}"
            server = patch.object(sys.modules[name], "local_address", return_value="127.0.0.1")
            server.start()
            self.addCleanup(server.stop)
        self.session.on_dialog(choose)
        return self.press("kb:control+f")

    def play_station(self):
        self.session.responder.text_answer = STATION
        return self.press("kb:u")

    def stored(self):
        return json.loads((self.session.config_dir / library.FILE_NAME).read_text(encoding="utf-8"))


class Adding(LibraryTest):
    def test_shift_f_adds_the_station_the_add_on_is_playing(self):
        self.assertEqual(self.play_station(), "Playing Example Radio")
        self.assertEqual(self.press("kb:shift+f"), "Added Example Radio to Local favorites.")
        self.assertEqual(self.press("kb:shift+f"), "Example Radio is already in Local favorites.")
        self.assertEqual([e["url"] for e in self.stored()["favorites"]], [STATION])

    def test_shift_f_on_a_sonos_favorite_says_it_already_is_one(self):
        self.press("kb:f")
        self.press("kb:enter")
        self.assertEqual(self.press("kb:shift+f"), "Test Radio is already a Sonos favorite.")

    def test_a_folder_played_with_control_f_can_be_added(self):
        folder = self.folder()
        self.assertEqual(self.play_folder(folder), "Playing one")
        heard = self.press("kb:shift+f")
        self.assertEqual(heard, f"Added {folder.name} to Local favorites.")
        self.assertEqual(self.stored()["favorites"][0]["recursive"], True)

    def test_a_folder_replaced_by_the_sonos_app_is_not_what_shift_f_adds(self):
        """Another program on this computer may serve music as well: only the add-on's own address counts."""
        self.play_folder(self.folder())
        living = self.session.household.find("Living Room")
        localhost = "http://127.0.0.1:32400/library/two.mp3"
        living.playback.queue = [DidlMusicTrack("two", resources=[DidlResource(localhost)])]
        self.assertEqual(self.press("kb:shift+f"), "Could not find out which album or playlist is playing.")

    def test_a_queue_is_replaced_only_after_a_question(self):
        living = self.session.household.find("Living Room")
        living.playback.queue = [DidlMusicTrack("song", resources=[DidlResource("x-file-cifs://nas/song.mp3")])]
        folder = self.folder()
        boxes = self.session.responder.message_boxes
        self.assertEqual(self.play_folder(folder), "Sonos", "No is the default and keeps everything")
        caption, question, style = boxes[-1]
        self.assertEqual((caption, question), ("Local audio", "Replace the current queue in Living Room?"))
        self.assertTrue(style & self.session.wx.NO_DEFAULT)
        self.assertEqual([item.title for item in living.playback.queue], ["song"])
        self.session.responder.message_answer = self.session.wx.YES
        self.assertEqual(self.play_folder(folder), "Playing one")
        self.assertEqual([item.title for item in living.playback.queue], ["one"])
        # What the add-on put there itself is replaced without asking.
        asked = len(boxes)
        self.assertEqual(self.play_folder(self.folder("two")), "Playing two")
        self.assertEqual(len(boxes), asked)

    def test_an_answer_holds_only_for_the_queue_it_was_about(self):
        living = self.session.household.find("Living Room")
        mine, late = (DidlMusicTrack(name, resources=[DidlResource(f"x-file-cifs://nas/{name}.mp3")])
                      for name in ("mine", "late"))
        living.playback.queue = [mine]
        answers = []

        def answer(message, caption="", style=0, parent=None):
            answers.append(message)
            if len(answers) == 1:
                living.playback.queue = [mine, late]  # Somebody adds a song from a phone.
                return self.session.wx.YES
            return self.session.wx.NO

        with patch.object(self.session.wx, "MessageBox", answer):
            self.assertEqual(self.play_folder(self.folder()), "Sonos")
        self.assertEqual(len(answers), 2, "the other queue is asked about again")
        self.assertEqual(len(living.playback.queue), 2)

    def test_rooms_grouped_while_the_dialog_was_open_change_nothing(self):
        kitchen = self.session.household.find("Kitchen")
        kitchen.playback.queue = [DidlMusicTrack("song", resources=[DidlResource("x-file-cifs://nas/song.mp3")])]
        joined = lambda: self.session.household.find("Living Room").join(kitchen)
        self.assertEqual(self.play_folder(self.folder(), meanwhile=joined),
                         "Room grouping has changed. Try again.")
        self.assertEqual([item.title for item in kitchen.playback.queue], ["song"])

    def test_playback_nobody_confirmed_stays_out_of_the_history(self):
        with patch.object(self.localfiles().Share, "was_requested", return_value=False), \
                patch.object(self.localfiles().time, "sleep"):
            self.assertEqual(self.play_folder(self.folder()), "Files added to the queue. Could not confirm playback. "
                             "Check the audio format and firewall settings.")
        self.assertEqual(self.press("kb:h"), "History is empty.")


class AddingFromSonos(LibraryTest):
    """Shift+F on what the Sonos app started: Sonos favorites (the owner's poll, 11 November 2026)."""

    def setUp(self):
        super().setUp()
        self.living = self.session.household.find("Living Room")

    def sonos_titles(self):
        return [f.title for f in self.session.household.favorites]

    def test_a_station_goes_to_sonos_favorites(self):
        self.living.play_uri("x-sonosapi-stream:s1234?sid=254&flags=8232&sn=1", meta=didl("Radio Paradise"))
        self.assertEqual(self.press("kb:shift+f"), "Added Radio Paradise to Sonos favorites.")
        self.assertEqual(self.press("kb:shift+f"), "Radio Paradise is already a Sonos favorite.")
        self.assertEqual(self.sonos_titles(), ["Test Radio", "Jazz Playlist", "Radio Paradise"])
        self.assertFalse((self.session.config_dir / library.FILE_NAME).exists(), "nothing goes to Local favorites")
        self.assertEqual(self.press("kb:f"), "Sonos favorites. Test Radio, 1 of 3")

    def test_a_favorite_the_sonos_app_started_is_one_already(self):
        # The speaker reports other flags than the favorite keeps.
        self.living.play_uri("x-sonosapi-stream:test?sid=254&flags=8232", meta=didl("Test Radio"))
        self.session.household.reset_calls()
        self.assertEqual(self.press("kb:shift+f"), "Test Radio is already a Sonos favorite.")
        self.assertNotIn("CreateObject", self.session.household.calls)

    def test_an_album_from_the_queue_is_added_whole(self):
        album = DidlItem("Blue Lines", "object.container.album.musicAlbum", "album1",
                         [DidlResource("x-rincon-cpcontainer:album1?sid=12&flags=8300&sn=1")])
        self.living.clear_queue()
        self.living.add_to_queue(album)
        self.living.play_from_queue(0)
        self.assertEqual(self.press("kb:shift+f"), "Added Blue Lines to Sonos favorites.")
        added = self.session.household.favorites[-1]
        self.assertEqual(added.reference.resources[0].uri, "x-rincon-cpcontainer:album1?sid=12&flags=8300&sn=1")
        self.assertEqual(added.reference.item_class, "object.container.album.musicAlbum")
        self.assertTrue(all(s.unsubscribed for s in self.session.household.subscriptions))

    def test_a_queue_of_single_songs_has_no_album_to_add(self):
        self.living.clear_queue()
        self.living.add_multiple_to_queue([DidlMusicTrack("one", resources=[DidlResource("x-file-cifs://nas/one.mp3")])])
        self.living.play_from_queue(0)
        self.assertEqual(self.press("kb:shift+f"), "Could not find out which album or playlist is playing.")
        self.assertEqual(len(self.session.household.favorites), 2)

    def test_events_kept_out_by_a_firewall_are_named(self):
        menus = sys.modules[self.session.package.__name__ + ".menus"]
        self.addCleanup(setattr, menus, "EVENT_WAIT", menus.EVENT_WAIT)
        menus.EVENT_WAIT = 0.1
        self.living.events_blocked = True
        self.living.add_to_queue(DidlItem("Blue Lines", "object.container.album.musicAlbum", "album1",
                                          [DidlResource("x-rincon-cpcontainer:album1?sid=12")]))
        self.living.play_from_queue(0)
        self.assertEqual(self.press("kb:shift+f"),
                         "Could not identify the audio in the queue. Check firewall access for NVDA.")
        self.assertTrue(all(s.unsubscribed for s in self.session.household.subscriptions))

    def test_tv_and_an_empty_room_cannot_be_added(self):
        self.living.play_uri(f"x-sonos-htastream:{self.living.uid}:spdif")
        self.assertEqual(self.press("kb:shift+f"), "This source cannot be added to favorites.")
        self.session.select_room("Kitchen")
        self.assertEqual(self.press("kb:shift+f"), "Nothing is selected in this room.")
        self.assertEqual(len(self.session.household.favorites), 2)

    def test_a_stream_this_computer_serves_never_becomes_a_sonos_favorite(self):
        # Also one from before NVDA restarted, whose address nobody knows any more.
        self.living.play_uri("x-rincon-mp3radio://192.0.2.9:9000/sonosController/token/radio.mp3", meta=didl("Relayed"))
        self.assertEqual(self.press("kb:shift+f"), "This source cannot be added to favorites.")
        self.assertEqual(len(self.session.household.favorites), 2)

    def test_a_full_list_is_said(self):
        self.session.household.favorites_limit = 2
        self.living.play_uri("x-sonosapi-stream:s1234?sid=254", meta=didl("Radio Paradise"))
        self.assertEqual(self.press("kb:shift+f"), "Sonos favorites are full. Remove some first.")


class Sections(LibraryTest):
    def add_station(self):
        self.play_station()
        self.press("kb:shift+f")

    def test_left_and_right_switch_sections_and_keep_their_places(self):
        self.add_station()
        self.assertEqual(self.press("kb:f"), "Sonos favorites. Test Radio, 1 of 2")
        self.assertEqual(self.press("kb:downArrow"), "Jazz Playlist, 2 of 2")
        self.assertEqual(self.press("kb:rightArrow"), "Local favorites. Example Radio, 1 of 1")
        self.assertEqual(self.press("kb:leftArrow"), "Sonos favorites. Jazz Playlist, 2 of 2")

    def test_an_empty_local_section_says_how_to_fill_it(self):
        self.press("kb:f")
        self.assertEqual(self.press("kb:rightArrow"), "No local favorites. Shift+F adds what is playing.")
        self.assertEqual(self.press("kb:enter"), "No local favorites. Shift+F adds what is playing.")

    def test_enter_plays_a_local_favorite_and_leaves_the_menu(self):
        self.add_station()
        self.relay.calls.clear()
        self.press("kb:f")
        self.press("kb:rightArrow")
        self.assertEqual(self.press("kb:enter"), "Playing Example Radio")
        self.assertEqual(self.relay.calls, [STATION])
        self.assertEqual(self.session.mode, "layer")


class SonosFavorites(LibraryTest):
    """F2 and Delete in the Sonos section (the owner's poll of 10 November 2026)."""

    def titles(self):
        return [f.title for f in self.session.household.favorites]

    def test_f2_renames_a_sonos_favorite_for_the_whole_home(self):
        self.press("kb:f")
        self.press("kb:downArrow")
        self.session.responder.text_answer = "Джаз  вечер"
        self.assertEqual(self.press("kb:f2"), "Renamed. Джаз вечер, 2 of 2")
        self.assertEqual(self.session.responder.text_entries[-1].field.GetValue(), "Джаз  вечер")
        self.assertEqual(self.titles(), ["Test Radio", "Джаз вечер"])
        self.assertEqual(self.session.mode, "menu:favorites")

    def test_delete_asks_and_removes_a_sonos_favorite(self):
        self.press("kb:f")
        self.session.responder.message_answer = self.session.wx.NO
        self.assertEqual(self.session.press("kb:delete"), ["Test Radio, 1 of 2"])
        self.assertEqual(self.session.responder.message_boxes[-1][1], "Remove Test Radio from Sonos favorites?")
        self.assertEqual(self.titles(), ["Test Radio", "Jazz Playlist"])
        self.session.responder.message_answer = self.session.wx.YES
        self.assertEqual(self.press("kb:delete"), "Removed. Jazz Playlist, 1 of 1")
        self.assertEqual(self.titles(), ["Jazz Playlist"])
        self.assertEqual(self.press("kb:delete"), "Removed. No Sonos favorites.")

    def test_a_change_made_is_said_when_the_list_cannot_be_read_again(self):
        self.press("kb:f")
        self.session.household.fail("get_sonos_favorites", TimeoutError("no answer"))
        self.session.responder.text_answer = "Morning"
        self.assertEqual(self.press("kb:f2"), "Renamed. Morning, 1 of 2")
        self.session.responder.message_answer = self.session.wx.YES
        self.assertEqual(self.press("kb:delete"), "Removed. Jazz Playlist, 1 of 1")
        self.assertEqual(self.titles(), ["Jazz Playlist"])

    def test_a_favorite_removed_in_the_sonos_app_meanwhile_is_said(self):
        self.press("kb:f")
        self.session.household.favorites.pop(0)
        self.session.responder.message_answer = self.session.wx.YES
        self.assertEqual(self.press("kb:delete"), "This item is no longer in the list.")


class Removing(LibraryTest):
    def setUp(self):
        super().setUp()
        self.play_station()
        self.press("kb:shift+f")
        self.press("kb:f")
        self.press("kb:rightArrow")

    def test_delete_asks_and_no_keeps_the_favorite(self):
        self.session.responder.message_answer = self.session.wx.NO
        # No says where the user is back, as Escape does (the owner's poll, 3 December 2026).
        self.assertEqual(self.session.press("kb:delete"), ["Example Radio, 1 of 1"])
        caption, question, style = self.session.responder.message_boxes[-1]
        self.assertEqual(question, "Remove Example Radio from Local favorites?")
        self.assertTrue(style & self.session.wx.NO_DEFAULT, "No must be the default answer")
        self.assertEqual(len(self.stored()["favorites"]), 1)
        self.assertEqual(self.session.mode, "menu:favorites")

    def test_delete_and_yes_removes_it(self):
        self.session.responder.message_answer = self.session.wx.YES
        self.assertEqual(self.press("kb:delete"),
                         "Removed. No local favorites. Shift+F adds what is playing.")
        self.assertEqual(self.stored()["favorites"], [])


class Renaming(LibraryTest):
    def test_f2_renames_a_local_favorite(self):
        self.play_station()
        self.press("kb:shift+f")
        self.press("kb:f")
        self.press("kb:rightArrow")
        self.session.responder.text_answer = "  My   station "
        self.assertEqual(self.press("kb:f2"), "Renamed. My station, 1 of 1")
        dialog = self.session.responder.text_entries[-1]
        self.assertEqual(dialog.title, "Rename")
        self.assertEqual(self.stored()["favorites"][0]["title"], "My station")

    def test_a_pasted_page_is_cut_to_a_name(self):
        self.play_station()
        self.press("kb:h")
        self.session.responder.text_answer = "x" * 2000
        self.press("kb:f2")
        self.assertEqual(len(self.stored()["history"][0]["title"]), library.TITLE_SIZE)

    def test_an_unchanged_name_is_said(self):
        self.play_station()
        self.press("kb:h")
        self.session.responder.text_answer = "Example Radio"
        self.assertEqual(self.press("kb:f2"), "Name not changed.")

    def test_a_renamed_history_entry_keeps_its_name_when_played_again(self):
        self.play_station()
        self.press("kb:h")
        self.session.responder.text_answer = "Morning radio"
        self.press("kb:f2")
        self.press("kb:escape")
        self.play_station()
        self.assertEqual(self.press("kb:h"), "History. Morning radio, 1 of 1")


class HistoryList(LibraryTest):
    def test_empty_history_is_said_and_the_menu_closes(self):
        self.assertEqual(self.press("kb:h"), "History is empty.")
        self.assertEqual(self.session.mode, "layer")

    def test_newest_first_and_a_replay_moves_to_the_top(self):
        self.play_station()
        self.press("kb:f")
        self.press("kb:enter")
        self.assertEqual(self.press("kb:h"), "History. Test Radio, 1 of 2")
        self.assertEqual(self.press("kb:downArrow"), "Example Radio, 2 of 2")
        self.assertEqual(self.press("kb:enter"), "Playing Example Radio")
        self.assertEqual(self.press("kb:h"), "History. Example Radio, 1 of 2")

    def test_shift_f_in_the_history_adds_the_selected_entry(self):
        self.play_station()
        self.press("kb:h")
        self.assertEqual(self.press("kb:shift+f"), "Added Example Radio to Local favorites.")
        self.assertEqual(self.session.mode, "menu:history")

    def test_delete_asks_before_removing_from_the_history(self):
        self.play_station()
        self.press("kb:h")
        self.session.responder.message_answer = self.session.wx.YES
        self.assertEqual(self.press("kb:delete"), "Removed. History is empty.")
        self.assertEqual(self.session.responder.message_boxes[-1][1],
                         "Remove Example Radio from the history?")
        self.assertEqual(self.stored()["history"], [])

    def test_a_sonos_favorite_gone_from_the_household_is_reported(self):
        self.press("kb:f")
        self.press("kb:enter")
        self.session.household.favorites.clear()
        self.press("kb:h")
        self.assertEqual(self.press("kb:enter"), "This Sonos favorite is no longer available.")

    def test_the_history_keeps_fifty(self):
        store = library.Library(self.session.config_dir / "other.json")
        for number in range(60):
            store.remember(library.url_entry(f"http://radio.example/{number}"))
        self.assertEqual(len(store.history), library.HISTORY_SIZE)
        self.assertEqual(store.history[0]["url"], "http://radio.example/59")


class Storage(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = self.folder / library.FILE_NAME

    def test_entries_survive_a_restart(self):
        first = library.Library(self.path)
        first.add_favorite(library.url_entry(STATION, "Example Radio"))
        first.remember(library.url_entry(STATION, "Example Radio"), media=STATION)
        second = library.Library(self.path)
        second.load()
        self.assertEqual(second.favorites[0]["title"], "Example Radio")
        self.assertNotIn("media", second.favorites[0])
        self.assertEqual(second.playing(STATION)["url"], STATION)

    def test_a_damaged_file_is_set_aside_not_overwritten(self):
        self.path.write_text("{not json", encoding="utf-8")
        store = library.Library(self.path)
        store.add_favorite(library.url_entry(STATION))
        self.assertEqual(self.path.with_suffix(".json.bad").read_text(encoding="utf-8"), "{not json")
        self.assertEqual(len(store.favorites), 1)

    def test_a_list_in_place_of_the_library_is_set_aside_too(self):
        self.path.write_text("[1, 2]", encoding="utf-8")
        store = library.Library(self.path)
        store.add_favorite(library.url_entry(STATION))
        self.assertEqual(self.path.with_suffix(".json.bad").read_text(encoding="utf-8"), "[1, 2]")

    def test_a_file_held_by_another_program_is_never_replaced(self):
        """A backup or a sync client may hold it for a moment; the lists in it are the user's."""
        library.Library(self.path).add_favorite(library.url_entry(STATION, "Kept"))
        store = library.Library(self.path)
        with patch.object(Path, "read_text", side_effect=PermissionError(13, "in use")):
            with self.assertRaises(PermissionError):
                store.remember(library.url_entry(STATION + "2"))
        self.assertFalse(self.path.with_suffix(".json.bad").exists())
        store.remember(library.url_entry(STATION + "2"))
        again = library.Library(self.path)
        again.load()
        self.assertEqual([e["title"] for e in again.favorites], ["Kept"])

    def test_a_change_that_cannot_be_saved_does_not_happen_later(self):
        """A failed removal used to be written for good by the next thing played."""
        store = library.Library(self.path)
        store.add_favorite(library.url_entry(STATION, "Kept"))
        wanted = library.key(library.url_entry(STATION))
        changes = (lambda: store.remove("favorites", wanted),
                   lambda: store.rename("favorites", wanted, "Other"),
                   lambda: store.add_favorite(library.url_entry(STATION + "2")))
        for change in changes:
            with (patch.object(library.os, "replace", side_effect=PermissionError(13, "in use")),
                  self.assertLogs(library.log, "WARNING"),
                  self.assertRaisesRegex(RuntimeError, "Could not save")):
                change()
            self.assertEqual([e["title"] for e in store.favorites], ["Kept"])
        store.remember(library.url_entry(STATION + "3"))
        again = library.Library(self.path)
        again.load()
        self.assertEqual([e["title"] for e in again.favorites], ["Kept"])
        self.assertEqual(len(again.history), 1)

    def test_what_played_is_kept_until_it_can_be_saved(self):
        store = library.Library(self.path)
        with patch.object(library.os, "replace", side_effect=PermissionError(13, "in use")):
            with self.assertRaises(PermissionError):
                store.remember(library.url_entry(STATION), media=STATION)
        self.assertEqual(store.playing(STATION)["url"], STATION)
        store.remember(library.url_entry(STATION + "2"))
        again = library.Library(self.path)
        again.load()
        self.assertEqual(len(again.history), 2)

    def test_one_damaged_list_leaves_the_other(self):
        text = json.dumps({"favorites": None, "history": [library.url_entry(STATION, "Played")]})
        self.path.write_text(text, encoding="utf-8")
        store = library.Library(self.path)
        store.add_favorite(library.url_entry(STATION, "New"))
        self.assertEqual([e["title"] for e in store.history], ["Played"])
        self.assertEqual(self.path.with_suffix(".json.bad").read_text(encoding="utf-8"), text)

    def test_a_second_damaged_file_does_not_replace_the_first(self):
        for text in ("{first", "{second"):
            self.path.write_text(text, encoding="utf-8")
            library.Library(self.path).load()
        self.assertEqual(self.path.with_suffix(".json.bad").read_text(encoding="utf-8"), "{first")
        self.assertEqual(self.path.with_suffix(".json.bad2").read_text(encoding="utf-8"), "{second")

    def test_invalid_entries_are_skipped(self):
        self.path.write_text(json.dumps({"favorites": [
            {"kind": "url", "title": "Good", "url": STATION},
            {"kind": "url", "title": "Bad", "url": "javascript:alert(1)"},
            {"kind": "files", "title": "", "path": "C:/Music"},
            {"kind": "other", "title": "Odd"},
        ]}), encoding="utf-8")
        store = library.Library(self.path)
        store.load()
        self.assertEqual([e["title"] for e in store.favorites], ["Good"])


if __name__ == "__main__":
    unittest.main()
