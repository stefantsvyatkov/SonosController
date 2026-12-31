"""Local audio is scoped to selected files and supports Sonos range requests."""
import http.client
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlsplit
from unittest.mock import patch
from types import SimpleNamespace
from test_sonos_backend import backend
from support import load

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from harness.sonos import Queue  # noqa: E402

localfiles, serving = load("localfiles"), load("serving")
AudioServer, audio_files = localfiles.AudioServer, localfiles.audio_files
PlaybackSettings = load("playbacksettings").PlaybackSettings


def track(uri):
    return SimpleNamespace(resources=[SimpleNamespace(uri=uri)])


class Room:
    """A speaker with a queue, which fetches its first track as it starts to play."""

    def __init__(self, name, address="127.0.0.1"):
        self.uid = self.player_name = name
        self.ip_address = address
        self.is_visible = True
        self.group = SimpleNamespace(coordinator=self, members=[self])
        self.queue = []

    def get_queue(self, start, count):
        return Queue(self.queue, start, count)

    def clear_queue(self):
        self.queue = []

    def add_multiple_to_queue(self, items):
        self.queue = self.queue + list(items)

    def play_from_queue(self, index):
        self.fetch(index)

    def fetch(self, index=0):
        address = urlsplit(self.queue[index].resources[0].uri)
        connection = http.client.HTTPConnection(address.hostname, address.port, timeout=3,
                                                source_address=(self.ip_address, 0))
        try:
            connection.request("GET", address.path)
            response = connection.getresponse()
            body = response.read()
            if response.status != 200:
                raise HTTPError(address.path, response.status, "", {}, None)
            return body
        finally:
            connection.close()

    def get_current_transport_info(self):
        return {"current_transport_state": "PLAYING"}


class LocalFileTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(localfiles, "local_address", return_value="127.0.0.1")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.file = self.root / "track 2.mp3"
        self.file.write_bytes(b"0123456789")

    def local(self):
        files = localfiles.LocalFiles()
        self.addCleanup(files.close)
        return files

    def test_one_file_is_named_and_several_are_counted(self):
        files = self.local()
        (self.root / "track 10.mp3").write_bytes(b"audio")
        room = Room("Living Room")
        self.assertEqual(files.play(room, {"path": str(self.file)}), "Playing track 2")
        self.assertEqual(files.play(room, {"path": str(self.root)}), "Playing 2 files.")

    def test_a_shuffled_queue_starts_with_another_file(self):
        """With Shuffle on the music played, and the add-on said that it could not confirm it."""
        (self.root / "track 10.mp3").write_bytes(b"audio")
        room = Room("Living Room")
        with patch.object(room, "play_from_queue", lambda index: room.fetch(1)):
            self.assertEqual(self.local().play(room, {"path": str(self.root)}), "Playing 2 files.")

    def started(self, *states):
        """What is said, and after how many checks, by a speaker that goes through ``states``."""
        room, asked = Room("Living Room"), []

        def answer():
            asked.append(states[min(len(asked), len(states) - 1)])
            return {"current_transport_state": asked[-1]}

        with patch.object(room, "get_current_transport_info", answer), patch.object(localfiles.time, "sleep"):
            try:
                return self.local().play(room, {"path": str(self.file)}), len(asked)
            except RuntimeError as error:
                return str(error), len(asked)

    def test_a_slow_start_is_waited_for(self):
        self.assertEqual(self.started(*["TRANSITIONING"] * 15, "PLAYING"), ("Playing track 2", 16))

    def test_a_speaker_that_stays_stopped_is_not_waited_for_as_long(self):
        message = "Files added to the queue. Could not confirm playback. Check the audio format and firewall settings."
        self.assertEqual(self.started("STOPPED"), (message, 8))
        self.assertEqual(self.started("TRANSITIONING"), (message, 24))

    def test_a_late_answer_to_play_is_not_a_refusal(self):
        """The speaker looks at the next file first, and may take more than three seconds over it."""
        class Late(Room):
            def play_from_queue(self, index):
                self.fetch(index)
                raise TimeoutError()

        class Refused(Room):
            def play_from_queue(self, index):
                self.fetch(index)
                raise RuntimeError("UPnP Error 714")

        files = self.local()
        self.assertEqual(files.play(Late("Living Room"), {"path": str(self.file)}), "Playing track 2")
        with self.assertRaisesRegex(RuntimeError, "Local playback failed"):
            files.play(Refused("Living Room"), {"path": str(self.file)})

    def test_another_room_keeps_what_it_plays(self):
        """Files started in the kitchen used to cut the living room off before its next track."""
        files = self.local()
        living, kitchen = Room("Living Room"), Room("Kitchen", "127.0.0.2")
        files.play(living, {"path": str(self.file)})
        files.play(kitchen, {"path": str(self.root)})
        self.assertEqual(living.fetch(), b"0123456789")
        self.assertEqual(files.entry(living.queue[0].resources[0].uri), {"path": str(self.file)})

    def test_what_was_not_fetched_for_the_longest_ends_first(self):
        """The Sonos app moves music between rooms, so only this is certain."""
        files = self.local()
        rooms = [Room(str(number)) for number in range(4)]
        with patch.object(localfiles, "MAX_SHARES", 3):
            for room in rooms[:3]:
                files.play(room, {"path": str(self.file)})
            rooms[0].fetch()
            files.play(rooms[3], {"path": str(self.file)})
        for room in (rooms[0], rooms[2], rooms[3]):
            self.assertEqual(room.fetch(), b"0123456789")
        with self.assertRaises(HTTPError) as error:
            rooms[1].fetch()
        error.exception.close()

    def test_a_queue_is_kept_until_the_user_agrees(self):
        files = self.local()
        room = Room("Living Room")
        song = track("x-file-cifs://nas/song.mp3")
        room.queue = [song]
        with self.assertRaises(localfiles.QueueInUse) as question:
            files.play(room, {"path": str(self.file)})
        self.assertEqual(question.exception.room, "Living Room")
        self.assertEqual(room.queue, [song])
        files.play(room, {"path": str(self.root)}, agreed=question.exception.state)
        # As many tracks as the add-on put there, but one of them is the user's.
        (self.root / "track 3.mp3").write_bytes(b"audio")
        files.play(room, {"path": str(self.root)})
        room.queue[1] = song
        with self.assertRaises(localfiles.QueueInUse):
            files.play(room, {"path": str(self.file)}, agreed=question.exception.state)
        self.assertIn(song, room.queue)

    def test_a_long_queue_is_looked_through_to_its_end(self):
        for number in range(3, 8):
            (self.root / f"track {number}.mp3").write_bytes(b"audio")
        files = self.local()
        room = Room("Living Room")
        with patch.object(localfiles, "QUEUE_PAGE", 2):
            files.play(room, {"path": str(self.root)})
            self.assertGreater(len(room.queue), 4)
            files.play(room, {"path": str(self.root)})
            room.queue[-1] = track("x-file-cifs://nas/song.mp3")
            with self.assertRaises(localfiles.QueueInUse):
                files.play(room, {"path": str(self.root)})

    def test_a_queue_that_changes_while_it_is_read_is_another_queue(self):
        (self.root / "track 3.mp3").write_bytes(b"audio")
        files = self.local()
        room = Room("Living Room")
        files.play(room, {"path": str(self.root)})
        before = (room.uid, room.get_queue(0, 1).update_id)
        read = Room.get_queue

        def changing(self, start, count):
            page = read(self, start, count)
            self.queue = [*self.queue, track("x-file-cifs://nas/song.mp3")]
            return page

        with patch.object(localfiles, "QUEUE_PAGE", 1), patch.object(Room, "get_queue", changing):
            with self.assertRaises(localfiles.QueueInUse) as question:
                files.play(room, {"path": str(self.file)}, agreed=before)
        self.assertNotEqual(question.exception.state, before)

    def test_a_queue_nobody_can_read_is_asked_about(self):
        room = Room("Living Room")
        room.contentDirectory = SimpleNamespace(Browse=lambda arguments: {"UpdateID": str(update)})
        with patch.object(Room, "get_queue", side_effect=ValueError("odd metadata")):
            update = 7
            with self.assertRaises(localfiles.QueueInUse) as question:
                self.local().play(room, {"path": str(self.file)})
            agreed = question.exception.state
            update = 8  # Another queue by the time the user answers, just as unreadable.
            with self.assertRaises(localfiles.QueueInUse):
                self.local().play(room, {"path": str(self.file)}, agreed=agreed)
            update = 7
            self.assertEqual(self.local().play(room, {"path": str(self.file)}, agreed=agreed), "Playing track 2")
        with patch.object(Room, "get_queue", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.local().play(room, {"path": str(self.file)})

    def test_a_queue_that_cannot_be_cleared_keeps_playing(self):
        files = self.local()
        room = Room("Living Room")
        files.play(room, {"path": str(self.file)})
        with patch.object(Room, "clear_queue", side_effect=TimeoutError()):
            with self.assertRaisesRegex(RuntimeError, "Local playback failed"):
                files.play(room, {"path": str(self.file)})
        self.assertEqual(room.fetch(), b"0123456789")

    def test_a_crowd_of_connections_is_turned_away(self):
        server = AudioServer("127.0.0.1")
        self.addCleanup(server.close)
        share, served = server.prepare({}, [self.file])
        server.serve(share)
        address = server.server.server_address
        gate = server.server.gate = threading.BoundedSemaphore(2)
        idle = [socket.create_connection(address, timeout=3) for _ in range(2)]
        try:
            deadline = time.monotonic() + 3
            while gate._value and time.monotonic() < deadline:
                time.sleep(0.01)
            with self.assertRaises(OSError):
                urlopen(served[0][0], timeout=3)
        finally:
            for connection in idle:
                connection.close()
        while not gate._value and time.monotonic() < deadline:
            time.sleep(0.01)
        with urlopen(served[0][0], timeout=3) as response:
            self.assertEqual(response.read(), b"0123456789")

    def test_folder_order_filter_and_optional_subfolders(self):
        (self.root / "track 10.mp3").write_bytes(b"audio")
        (self.root / "track 1.mp3").write_bytes(b"audio")
        (self.root / "private.txt").write_text("secret")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "other.flac").write_bytes(b"audio")
        self.assertEqual([Path(f).name for f in audio_files(self.root)], ["track 1.mp3", "track 2.mp3", "track 10.mp3"])
        self.assertEqual(len(audio_files(self.root, True)), 4)
        with self.assertRaisesRegex(RuntimeError, "No supported"):
            audio_files(self.root / "private.txt")

    def test_a_long_search_can_be_canceled(self):
        for number in range(5):
            (self.root / f"sub{number}").mkdir()
        asked = []

        def canceled():
            asked.append(True)
            return len(asked) > 2

        self.assertEqual(audio_files(self.root, True, canceled), [])
        self.assertEqual(len(asked), 3)

    def test_one_large_folder_can_be_left_too(self):
        for number in range(5):
            (self.root / f"{number}.mp3").write_bytes(b"audio")
        asked = iter([False, False, False, True])
        with patch.object(localfiles.os.path, "getsize", side_effect=AssertionError("the walk went on")):
            self.assertEqual(audio_files(self.root, False, lambda: next(asked)), [])

    def test_a_large_folder_can_be_left_while_its_files_get_addresses(self):
        for number in range(5):
            (self.root / f"{number}.mp3").write_bytes(b"audio")
        room, left = Room("Living Room"), []
        room.queue = [track("x-file-cifs://home/before.mp3")]
        real = localfiles.new_route

        def leaving(name):
            left.append(name)
            return real(name)

        with patch.object(localfiles, "new_route", leaving):
            self.assertEqual(self.local().play(room, {"path": str(self.root)}, lambda: len(left) >= 2), "")
        self.assertEqual(len(left), 2)
        self.assertEqual(len(room.queue), 1)

    def test_http_get_head_ranges_and_scope(self):
        server = AudioServer("127.0.0.1")
        self.addCleanup(server.close)
        share, [(url, mime)] = server.prepare({}, [self.file])
        server.serve(share)
        self.assertEqual(mime, "audio/mpeg")
        self.assertTrue(serving.served_here(url))
        with urlopen(Request(url, method="HEAD"), timeout=3) as r:
            self.assertEqual(r.headers["Content-Length"], "10")
            self.assertEqual(r.read(), b"")
        self.assertFalse(share.was_requested())
        with urlopen(Request(url, headers={"Range": "bytes=2-5"}), timeout=3) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(r.read(), b"2345")
        self.assertTrue(share.was_requested())
        with urlopen(Request(url, headers={"Range": "bytes=-3"}), timeout=3) as r:
            self.assertEqual(r.read(), b"789")
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(url, headers={"Range": "bytes=99-"}), timeout=3)
        self.assertEqual(error.exception.code, 416)
        error.exception.close()
        with self.assertRaises(HTTPError) as error:
            urlopen(url.rsplit("/", 1)[0] + "/../private.txt", timeout=3)
        self.assertEqual(error.exception.code, 404)
        error.exception.close()
        self.file.unlink()
        with self.assertRaises(HTTPError) as error:
            urlopen(url, timeout=3)
        self.assertEqual(error.exception.code, 404)
        error.exception.close()


class PlaybackTests(unittest.TestCase):
    def player(self):
        p = SimpleNamespace(shuffle=True, repeat=True, cross_fade=False,
            get_current_media_info=lambda: {"uri": "x-rincon-queue:test"})
        return p, SimpleNamespace(current=lambda: SimpleNamespace(coordinator=p))

    def test_shuffle_off_preserves_repeat_and_repeat_one(self):
        p, c = self.player()
        mode = PlaybackSettings(c, SimpleNamespace(normalize=True))
        self.assertEqual(mode.adjust(-1), "Shuffle, off")
        self.assertTrue(p.repeat)
        mode.move(1)
        self.assertEqual(mode.adjust(1), "Repeat, one")
        self.assertEqual(p.repeat, "ONE")
        mode.move(1)
        self.assertEqual(mode.adjust(1), "Crossfade, on")

    def test_left_and_right_go_round(self):
        p, c = self.player()
        mode = PlaybackSettings(c, SimpleNamespace(normalize=True))
        self.assertEqual([mode.adjust(1) for _ in range(2)], ["Shuffle, off", "Shuffle, on"])
        mode.move(1)
        self.assertEqual([mode.adjust(1) for _ in range(3)], ["Repeat, one", "Repeat, off", "Repeat, all"])
        self.assertEqual([mode.adjust(-1) for _ in range(3)], ["Repeat, off", "Repeat, one", "Repeat, all"])
        self.assertEqual([mode.adjust(5), mode.adjust(5)], ["Repeat, one", "Repeat, one"])

    def test_source_change_rejects_write(self):
        p, c = self.player()
        mode = PlaybackSettings(c, SimpleNamespace(normalize=True))
        p.get_current_media_info = lambda: {"uri": "x-sonos-vli:spotify:session"}
        with self.assertRaisesRegex(RuntimeError, "Sonos queue"):
            mode.adjust(-1)
        self.assertTrue(p.shuffle)

    def test_ignored_write_is_reported(self):
        class Ignored:
            repeat = False
            cross_fade = False
            def get_current_media_info(self): return {"uri": "x-rincon-queue:test"}
            @property
            def shuffle(self): return False
            @shuffle.setter
            def shuffle(self, value): pass
        mode = PlaybackSettings(SimpleNamespace(current=lambda: SimpleNamespace(coordinator=Ignored())), None)
        with patch("sonosAddon.playbacksettings.time.sleep"), self.assertRaisesRegex(RuntimeError, "Could not apply"):
            mode.adjust(1)
