"""Local audio is scoped to selected files and supports Sonos range requests."""
import http.client
import os
from pathlib import Path
import socket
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

    @property
    def queue_size(self):
        return len(self.queue)

    def get_queue(self, start, count):
        return self.queue[start:start + count]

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

    def test_another_room_keeps_what_it_plays(self):
        """Files started in the kitchen used to cut the living room off before its next track."""
        files = self.local()
        living, kitchen = Room("Living Room"), Room("Kitchen", "127.0.0.2")
        files.play(living, {"path": str(self.file)})
        files.play(kitchen, {"path": str(self.root)})
        self.assertEqual(living.fetch(), b"0123456789")
        # A new file in the same room does end the old one.
        old = living.queue[0].resources[0].uri
        files.play(living, {"path": str(self.file)})
        with self.assertRaises(HTTPError) as error:
            urlopen(old, timeout=3)
        self.assertEqual(error.exception.code, 404)
        error.exception.close()
        self.assertEqual(files.entry(living.queue[0].resources[0].uri), {"path": str(self.file)})
        self.assertIsNone(files.entry(old))

    def test_music_moved_to_another_room_stays_with_it(self):
        files = self.local()
        living, kitchen = Room("Living Room"), Room("Kitchen", "127.0.0.2")
        files.play(living, {"path": str(self.file)})
        moved = kitchen.queue = living.queue
        kitchen.fetch()  # From here on the kitchen's speaker fetches it.
        files.play(living, {"path": str(self.file)})
        self.assertEqual(kitchen.fetch(), b"0123456789")
        files.play(kitchen, {"path": str(self.file)}, replace=True)
        kitchen.queue = moved
        with self.assertRaises(HTTPError) as error:
            kitchen.fetch()
        error.exception.close()

    def test_a_queue_is_kept_until_the_user_agrees(self):
        files = self.local()
        room = Room("Living Room")
        room.queue = [track("x-file-cifs://nas/song.mp3")]
        with self.assertRaises(localfiles.QueueInUse) as question:
            files.play(room, {"path": str(self.file)})
        self.assertEqual(question.exception.room, "Living Room")
        self.assertEqual(len(room.queue), 1)
        files.play(room, {"path": str(self.file)}, replace=True)
        # Something the user queued after the add-on's file is worth a question again.
        room.queue.append(track("x-file-cifs://nas/song.mp3"))
        with self.assertRaises(localfiles.QueueInUse):
            files.play(room, {"path": str(self.file)})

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
        _share, served = server.share(Room("Living Room"), {}, [self.file])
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

    def test_http_get_head_ranges_and_scope(self):
        server = AudioServer("127.0.0.1")
        self.addCleanup(server.close)
        share, [(url, mime)] = server.share(Room("Living Room"), {}, [self.file])
        self.assertEqual(mime, "audio/mpeg")
        self.assertTrue(serving.served_here(url))
        with urlopen(Request(url, method="HEAD"), timeout=3) as r:
            self.assertEqual(r.headers["Content-Length"], "10")
            self.assertEqual(r.read(), b"")
        self.assertFalse(share.was_requested(url))
        with urlopen(Request(url, headers={"Range": "bytes=2-5"}), timeout=3) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 2-5/10")
            self.assertEqual(r.read(), b"2345")
        self.assertTrue(share.was_requested(url))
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
        mode = PlaybackSettings(c)
        self.assertEqual(mode.adjust(-1), "Shuffle, off")
        self.assertTrue(p.repeat)
        mode.move(1)
        self.assertEqual(mode.adjust(1), "Repeat, one")
        self.assertEqual(p.repeat, "ONE")
        mode.move(1)
        self.assertEqual(mode.adjust(1), "Crossfade, on")

    def test_source_change_rejects_write(self):
        p, c = self.player()
        mode = PlaybackSettings(c)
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
        mode = PlaybackSettings(SimpleNamespace(current=lambda: SimpleNamespace(coordinator=Ignored())))
        with patch("sonosAddon.playbacksettings.time.sleep"), self.assertRaisesRegex(RuntimeError, "Could not apply"):
            mode.adjust(1)
