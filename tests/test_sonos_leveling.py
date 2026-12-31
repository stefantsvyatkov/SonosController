"""Files from this computer brought to the same loudness: the measuring, the MP3 changer and what is sent."""

import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import load
from test_sonos_localfiles import Room

leveling, localfiles, mp3gain, relay = load("leveling"), load("localfiles"), load("mp3gain"), load("relay")

#: Headers after the sync: MPEG 1 stereo 128 kbps 44100 Hz (417 or 418 bytes), the same with a checksum,
#: mono, and MPEG 2 stereo 64 kbps 22050 Hz.
STEREO, CHECKED, MONO, HALF = b"\xfb\x90\x00", b"\xfa\x90\x00", b"\xfb\x90\xc0", b"\xf3\x80\x00"
LAYOUT = {STEREO: (32, 20, 4, 59, 4), CHECKED: (32, 20, 4, 59, 6), MONO: (17, 18, 2, 59, 4), HALF: (17, 10, 2, 63, 4)}


def frame(level, header=STEREO, padded=False):
    """One MP3 frame with ``level`` as the global_gain of each of its parts, and ones everywhere else."""
    length, skipped, parts, each, side = LAYOUT[header]
    header = bytes([0xFF, header[0], header[1] | (2 if padded else 0), header[2]])
    size = (208 if header[1] == 0xF3 else 417) + padded
    info = (1 << length * 8) - 1
    for part in range(parts):
        shift = length * 8 - (skipped + part * each + 21) - 8
        info -= (0xFF - level) << shift
    data = bytearray(header + bytes(side - 4) + info.to_bytes(length, "big"))
    if side == 6:
        data[4:6] = mp3gain._crc(data[2:4] + data[6:]).to_bytes(2, "big")
    return bytes(data) + bytes([0x55]) * (size - len(data))


def adjusted(data, steps, start=0, end=None):
    end = len(data) - 1 if end is None else end
    return b"".join(mp3gain.adjusted(io.BytesIO(data), start, end, lambda: steps))


class Mp3(unittest.TestCase):
    def test_only_the_level_changes(self):
        for header in LAYOUT:
            for padded in (False, True):
                with self.subTest(header=header, padded=padded):
                    song = b"".join(frame(150, header, padded) for _ in range(5))
                    self.assertEqual(adjusted(song, -4), b"".join(frame(146, header, padded) for _ in range(5)))
                    self.assertEqual(adjusted(song, 7), b"".join(frame(157, header, padded) for _ in range(5)))

    def test_silence_stays_and_the_ends_hold(self):
        song = frame(0) + frame(3) + frame(250) + frame(150)
        self.assertEqual(adjusted(song, -6), frame(0) + frame(1) + frame(244) + frame(144))
        self.assertEqual(adjusted(song, 9), frame(0) + frame(12) + frame(255) + frame(159))

    def test_any_part_is_the_same_as_in_the_whole(self):
        song = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + bytes(10) + b"".join(
            frame(100 + number % 50, padded=number % 3 == 0) for number in range(60)) + b"TAG" + bytes(125)
        whole = adjusted(song, -5)
        self.assertEqual(len(whole), len(song))
        for block in (3000, 5000, mp3gain.BLOCK):
            with patch.object(mp3gain, "BLOCK", block):
                self.assertEqual(adjusted(song, -5), whole)
                last = len(song) - 1
                for start, end in ((0, 0), (5, 25), (19, 20), (20, 700), (437, 438), (9000, 20000), (last, last)):
                    self.assertEqual(adjusted(song, -5, start, end), whole[start:end + 1], (start, end))

    def test_what_only_looks_like_a_frame_is_left_alone(self):
        """Cover art and other data may hold the two bytes a frame starts with."""
        junk = b"\xff\xfb\x90\x00" + b"\xff" * 700
        song = junk + frame(150) * 4 + b"cover" + junk + frame(150) * 4
        self.assertEqual(adjusted(song, -2), junk + frame(148) * 4 + b"cover" + junk + frame(148) * 4)
        for other in (b"RIFF" + bytes(range(256)) * 40, b"", b"\xff", junk):
            self.assertEqual(adjusted(other, -2), other)

    def test_a_level_the_file_names_is_made_unknown(self):
        """Some speakers follow it, and the song would be changed twice."""
        for name in ("iTunNORM", "replaygain_track_gain", "REPLAYGAIN_TRACK_GAIN"):
            for encoding in ("latin-1", "utf-16"):
                body = "Song Title".encode(encoding) + name.encode(encoding) + b"-3 dB"
                song = b"ID3\x04\x00\x00\x00\x00\x00" + bytes([len(body)]) + body + frame(150) * 3
                sent = adjusted(song, 0)
                self.assertEqual(len(sent), len(song))
                self.assertNotIn(name.encode(encoding)[2:], sent)
                self.assertIn("Song Title".encode(encoding), sent)
                self.assertTrue(sent.endswith(frame(150) * 3))

    def test_the_title_does_not_wait_for_the_measuring(self):
        song = b"ID3\x04\x00\x00\x00\x00\x00\x0a" + bytes(10) + frame(150) * 3
        parts = mp3gain.adjusted(io.BytesIO(song), 0, len(song) - 1, lambda: self.fail("measured"))
        self.assertEqual(next(parts), song[:20])


REPORT = """Input #0, mp3, from 'song.mp3':
  Duration: {length}, start: 0.000000, bitrate: 128 kb/s
[Parsed_ebur128_0 @ 0] Summary:

  Integrated loudness:
    I:         {loudness} LUFS
    Threshold: -34.0 LUFS

  Loudness range:
    LRA:         4.4 LU

  Sample peak:
    Peak:       {peak} dBFS
"""


class Tools:
    """Stands in for FFmpeg: reports a loudness by the file's name, and writes what it is asked to make."""

    executable = "ffmpeg.exe"

    def __init__(self, **songs):
        self.songs = songs
        self.commands = []
        #: Nothing but what is ``quick`` ends before this is set.
        self.go = threading.Event()
        self.go.set()
        self.quick = ()
        self.length = "00:03:20.05"

    def spawn(self, command, background, stdout, stderr):
        name = Path(command[command.index("-i") + 1]).stem
        made = command[-1] if command[-1] != "-" else None
        self.commands.append(("convert " if made else "measure ") + name)
        process = types.SimpleNamespace(returncode=0, kill=lambda: None)

        def communicate(timeout=None):
            if name not in self.quick and not self.go.wait(5):
                raise subprocess.TimeoutExpired("ffmpeg", timeout)
            report = self.songs.get(name)
            if report is None:
                process.returncode = 1
                return None, b"Invalid data"
            if made:
                Path(made).write_bytes(b"fLaC" + command[command.index("-af") + 1].split(",")[0].encode())
            loudness, peak = report
            return None, REPORT.format(loudness=loudness, peak=peak, length=self.length).encode()

        process.communicate = communicate
        return process


class LevelingTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def level(self, tools, normalize=True):
        level = leveling.Leveling(normalize)
        level.tools = tools
        self.addCleanup(level.close)
        return level

    def file(self, name, data=b"audio"):
        path = self.root / name
        path.write_bytes(data)
        return str(path)


class Measuring(LevelingTest):
    def test_loud_songs_are_lowered_and_quiet_ones_raised_as_far_as_they_can_be(self):
        for loudness, peak, wanted in ((-9.0, 0.0, -7.0), (-16.0, -1.0, 0.0), (-20.0, -8.0, 4.0),
                                       (-20.0, -3.0, 2.0), (-20.0, 0.0, 0.0), (-40.0, -30.0, 12.0), (-70.0, -60.0, 0.0)):
            self.assertAlmostEqual(leveling.change(loudness, peak), wanted, msg=str((loudness, peak)))

    def test_the_steps_of_an_mp3(self):
        level = self.level(Tools(loud=(-9.0, 0.0), quiet=(-20.0, -8.0), silent=("-70.0", "-inf")))
        self.assertEqual([level.steps(self.file(name + ".mp3")) for name in ("loud", "quiet", "silent", "broken")],
                         [-5, 2, 0, 0])

    def test_a_recording_measured_only_in_part_is_not_raised(self):
        """What follows a quiet beginning may be loud."""
        for length, wanted in (("00:14:59.90", [-5, 2]), ("00:15:00.00", [-5, 0]), ("01:30:00.00", [-5, 0]), ("N/A", [-5, 0])):
            tools = Tools(loud=(-9.0, 0.0), quiet=(-20.0, -8.0))
            tools.length = length
            level = self.level(tools)
            self.assertEqual([level.steps(self.file(name)) for name in ("loud.mp3", "quiet.mp3")], wanted, length)

    def test_nothing_is_begun_after_closing(self):
        tools = Tools(one=(-9.0, 0.0), two=(-9.0, 0.0), three=(-9.0, 0.0))
        tools.go.clear()
        level = self.level(tools)
        songs = [level.start(self.file(name + ".mp3"), False) for name in ("one", "two", "three")]
        level.close()
        tools.go.set()
        for song in songs:
            self.assertTrue(song.done.wait(5))
        self.assertLessEqual(len(tools.commands), leveling.AT_ONCE)

    def test_a_song_is_measured_once(self):
        tools = Tools(loud=(-9.0, 0.0))
        level = self.level(tools)
        song = self.file("loud.mp3")
        self.assertEqual([level.steps(song), level.steps(song)], [-5, -5])
        level.normalize = False
        self.assertEqual(level.steps(song), 0)
        level.normalize = True
        self.assertEqual(level.steps(song), -5)
        self.assertEqual(tools.commands, ["measure loud"])

    def test_a_computer_that_is_held_up_is_waited_for_once(self):
        """Every song would begin seconds late."""
        tools = Tools(one=(-9.0, 0.0), two=(-9.0, 0.0), three=(-9.0, 0.0))
        level = self.level(tools)
        tools.go.clear()
        with patch.object(leveling, "WAIT_SECONDS", 0.3), patch.object(leveling, "LATE_SECONDS", 0.1):
            self.assertEqual(level.steps(self.file("one.mp3")), 0)
            self.assertTrue(level.late)
            self.assertEqual(level.steps(self.file("two.mp3")), 0)
        tools.go.set()
        self.assertEqual(level.steps(self.file("three.mp3")), -5)
        self.assertFalse(level.late)
        self.assertEqual(level.steps(self.file("one.mp3")), -5)

    def test_only_what_the_speaker_need_not_wait_for_is_converted(self):
        level = self.level(Tools())
        song = self.file("song.flac")
        self.assertTrue(level.converts(song))
        self.assertFalse(level.converts(self.file("song.mp3")))
        with patch.object(leveling, "LARGEST_LOSSLESS", 3):
            self.assertFalse(level.converts(song))
        level.normalize = False
        self.assertFalse(level.converts(song))

    def test_an_mp3_that_would_take_long_to_walk_through_is_sent_as_it_is(self):
        tools = Tools(loud=(-9.0, 0.0))
        level = self.level(tools)
        with patch.object(leveling, "LARGEST_MP3", 3):
            self.assertEqual(level.steps(self.file("loud.mp3")), 0)
        self.assertEqual(tools.commands, [])

    def test_a_song_a_room_still_plays_is_kept(self):
        level = self.level(Tools(**{f"song{number}": (-9.0, 0.0) for number in range(5)}))
        with patch.object(leveling, "KEPT", 2):
            playing = level.converted(self.file("song0.flac"))
            for number in range(1, 5):
                level.used(playing)
                level.converted(self.file(f"song{number}.flac"))
            self.assertTrue(os.path.exists(playing))
            # Windows does not delete a file that is open: it is tried again later.
            with patch.object(leveling, "_remove", return_value=False):
                level.converted(self.file("song1.flac"))
                level.converted(self.file("song2.flac"))
            self.assertIn(playing, [song.file for song in level.songs.values()])

    def test_the_converted_songs_used_last_are_kept(self):
        level = self.level(Tools(**{f"song{number}": (-9.0, 0.0) for number in range(5)}))
        songs = [self.file(f"song{number}.flac") for number in range(5)]
        with patch.object(leveling, "KEPT", 2):
            made = [level.converted(song) for song in songs]
        self.assertEqual([os.path.exists(path) for path in made], [False, False, True, True, True])
        folder = Path(level.folder)
        level.close()
        self.assertFalse(folder.exists())

    def test_what_a_sudden_end_left_is_removed_when_nobody_can_be_using_it(self):
        ours = self.root / "sonosController-normalized"
        old, new, other = ours / "old", ours / "new", self.root / "sonosController-something"
        for folder in (old, new, other):
            folder.mkdir(parents=True)
        for folder in (old, other):
            os.utime(folder, (1, 1))
        with patch.object(leveling.tempfile, "gettempdir", return_value=str(self.root)):
            leveling.remove_leftovers()
        self.assertEqual([folder.exists() for folder in (old, new, other)], [False, True, True])


class ServerTest(LevelingTest):
    def setUp(self):
        super().setUp()
        patcher = patch.object(localfiles, "local_address", return_value="127.0.0.1")
        patcher.start()
        self.addCleanup(patcher.stop)

    def server(self, level, *names, data=b"audio"):
        server = localfiles.AudioServer("127.0.0.1", level)
        self.addCleanup(server.close)
        share, served = server.prepare({}, [self.file(name, data) for name in names])
        server.serve(share)
        return share, served

    def get(self, url, wanted=None):
        with urlopen(Request(url, headers={"Range": wanted} if wanted else {}), timeout=10) as response:
            return response.headers["Content-Type"], response.read()


class Sending(ServerTest):
    def test_an_mp3_is_sent_at_its_new_level_and_stays_as_it_is_on_the_disk(self):
        song = frame(150) * 20
        level = self.level(Tools(loud=(-9.0, 0.0)))
        _share, [(url, mime)] = self.server(level, "loud.mp3", data=song)
        self.assertEqual(self.get(url), ("audio/mpeg", frame(145) * 20))
        self.assertEqual(self.get(url, "bytes=417-833"), ("audio/mpeg", frame(145)))
        self.assertEqual((self.root / "loud.mp3").read_bytes(), song)
        # A song stays at the level it was first sent with: the speaker asks for its start again and again.
        level.normalize = False
        self.assertEqual(self.get(url, "bytes=417-833"), ("audio/mpeg", frame(145)))
        self.assertEqual(self.get(url), ("audio/mpeg", frame(145) * 20))

    def test_a_song_first_sent_as_it_is_stays_so(self):
        song = frame(150) * 20
        tools = Tools(loud=(-9.0, 0.0))
        level = self.level(tools)
        _share, [(url, _mime)] = self.server(level, "loud.mp3", data=song)
        tools.go.clear()
        with patch.object(leveling, "WAIT_SECONDS", 0.1):
            self.assertEqual(self.get(url)[1], song)
        tools.go.set()
        next(iter(level.songs.values())).done.wait(5)
        self.assertEqual(self.get(url)[1], song)

    def test_anything_else_is_sent_as_a_flac(self):
        level = self.level(Tools(loud=(-9.0, 0.0)))
        _share, [(url, mime), (broken, _mime)] = self.server(level, "loud.m4a", "broken.m4a")
        self.assertEqual((url.rsplit(".", 1)[1], mime), ("flac", "audio/flac"))
        self.assertEqual(self.get(url), ("audio/flac", b"fLaCvolume=-7.00dB"))
        self.assertEqual(self.get(url, "bytes=4-9"), ("audio/flac", b"volume"))
        self.assertEqual(self.get(broken), ("audio/mp4", b"audio"), "what FFmpeg cannot read is sent as it is")

    def test_a_song_begun_as_it_is_ends_so(self):
        tools = Tools(loud=(-9.0, 0.0))
        level = self.level(tools)
        _share, [(url, _mime)] = self.server(level, "loud.flac")
        tools.go.clear()
        with patch.object(leveling, "WAIT_SECONDS", 0.1):
            self.assertEqual(self.get(url), ("audio/flac", b"audio"))
        tools.go.set()
        next(iter(level.songs.values())).done.wait(5)
        self.assertEqual(self.get(url, "bytes=1-3"), ("audio/flac", b"udi"))
        self.assertEqual(self.get(url)[1], b"audio")

    def test_what_is_no_flac_is_tried_again(self):
        """The speaker could not play it, so nothing of it was heard."""
        tools = Tools(loud=(-9.0, 0.0))
        level = self.level(tools)
        _share, [(url, _mime)] = self.server(level, "loud.m4a")
        tools.go.clear()
        with patch.object(leveling, "WAIT_SECONDS", 0.1):
            self.assertEqual(self.get(url), ("audio/mp4", b"audio"))
        tools.go.set()
        self.assertEqual(self.get(url), ("audio/flac", b"fLaCvolume=-7.00dB"))

    def test_a_song_is_not_finished_with_another_file(self):
        """Its later parts were asked for after the FLAC was gone and could not be made again."""
        level = self.level(Tools(loud=(-9.0, 0.0)))
        share, [(url, _mime)] = self.server(level, "loud.m4a")
        self.assertEqual(self.get(url)[1], b"fLaCvolume=-7.00dB")
        os.unlink(share.sent[next(iter(share.files))])
        level.songs.clear()
        self.assertEqual(self.get(url, "bytes=4-9"), ("audio/flac", b"volume"), "it is made again")
        os.unlink(share.sent[next(iter(share.files))])
        level.songs.clear()
        level.tools.songs.clear()
        with self.assertRaises(HTTPError) as refused:
            self.get(url, "bytes=4-9")
        self.assertEqual(refused.exception.code, 404)
        refused.exception.close()

    def test_nothing_is_measured_that_is_sent_as_it_is(self):
        """A long recording is not converted, so measuring it ahead was for nothing."""
        tools = Tools(big=(-9.0, 0.0), next=(-9.0, 0.0))
        with patch.object(leveling, "LARGEST_OTHER", 3):
            share, [(url, _mime), _next] = self.server(self.level(tools), "big.m4a", "next.m4a")
            self.assertEqual(self.get(url), ("audio/mp4", b"audio"))
        self.assertEqual(tools.commands, [])

    def test_nothing_is_changed_or_looked_for_when_it_is_off(self):
        tools = Tools()
        _share, [(url, mime), (other, _mime)] = self.server(self.level(tools, normalize=False), "a.m4a", "b.mp3")
        self.assertEqual(mime, "audio/mp4")
        self.assertEqual([self.get(url), self.get(other)], [("audio/mp4", b"audio"), ("audio/mpeg", b"audio")])
        self.assertEqual(tools.commands, [])

    def test_the_songs_a_shuffled_queue_starts_with_are_ready_first(self):
        names = ["a", "b", "c", "d", "e", "f"]
        tools = Tools(**{name: (-9.0, 0.0) for name in names})
        for name in names:
            self.file(name + ".mp3", frame(150) * 3)
        files = localfiles.LocalFiles(self.level(tools))
        self.addCleanup(files.close)

        class Shuffled(Room):
            def add_multiple_to_queue(self, items):
                self.queue = [items[number] for number in (4, 1, 3, 0, 5, 2)]

            def play_from_queue(self, index):
                self.ready = list(tools.commands)
                self.heard = self.fetch(index)

        room = Shuffled("Living Room")
        self.assertEqual(files.play(room, {"path": str(self.root)}), "Playing 6 files.")
        self.assertEqual((sorted(room.ready), room.heard), (["measure b", "measure e"], frame(145) * 3))
        for song in list(files.leveling.songs.values()):
            song.done.wait(5)
        self.assertEqual(sorted(tools.commands), ["measure b", "measure d", "measure e"], "and the next two")


class FirstSong(ServerTest):
    """A speaker plays nothing but a FLAC under a FLAC's address (a Move 2, 31 December 2026)."""

    def play(self, tools, *names):
        for name in names:
            self.file(name, frame(150) * 3 if name.endswith(".mp3") else b"audio")
        files = localfiles.LocalFiles(self.level(tools))
        self.addCleanup(files.close)
        room = Room("Living Room")
        with patch.object(localfiles, "FIRST_SECONDS", 0.5):
            heard = files.play(room, {"path": str(self.root)})
        return heard, [track.resources[0].uri.rsplit(".", 1)[1] for track in room.queue], room

    def test_one_that_cannot_be_converted_sends_the_files_as_they_are(self):
        heard, kinds, room = self.play(Tools(good=(-9.0, 0.0), tune=(-9.0, 0.0)), "bad.m4a", "good.ogg", "tune.mp3")
        self.assertEqual((heard, kinds), ("Playing 3 files.", ["m4a", "ogg", "mp3"]))
        self.assertEqual(room.fetch(0), b"audio")
        self.assertEqual(room.fetch(2), frame(145) * 3, "an MP3 needs no other address")

    def test_one_that_is_late_too(self):
        tools = Tools(slow=(-9.0, 0.0))
        tools.go.clear()
        self.addCleanup(tools.go.set)
        heard, kinds, _room = self.play(tools, "slow.m4a")
        self.assertEqual((heard, kinds), ("Playing slow", ["m4a"]))

    def test_music_added_meanwhile_is_asked_about(self):
        """The queue is filled a second time, seconds after the first."""
        self.file("bad.m4a")
        files = localfiles.LocalFiles(self.level(Tools()))
        self.addCleanup(files.close)
        room = Room("Living Room")
        theirs = types.SimpleNamespace(resources=[types.SimpleNamespace(uri="x-file-cifs://nas/song.mp3")])
        make_ready = files.make_ready

        def add_theirs(*args):
            room.queue = room.queue + [theirs]
            return make_ready(*args)

        files.make_ready = add_theirs
        with self.assertRaises(localfiles.QueueInUse) as asked:
            files.play(room, {"path": str(self.root)})
        self.assertIn(theirs, room.queue)
        files.make_ready = make_ready
        self.assertEqual(files.play(room, {"path": str(self.root)}, agreed=asked.exception.state), "Playing bad")
        self.assertNotIn(theirs, room.queue)

    def test_a_late_second_one_holds_up_the_first(self):
        """The speaker looks at it before it starts, and Play was not answered in time."""
        tools = Tools(a=(-9.0, 0.0), b=(-9.0, 0.0))
        tools.quick = ("a",)
        tools.go.clear()
        self.addCleanup(tools.go.set)
        heard, kinds, _room = self.play(tools, "a.wav", "b.m4a", "c.mp3")
        self.assertEqual((heard, kinds), ("Playing 3 files.", ["wav", "m4a", "mp3"]))

    def test_a_later_one_is_left_to_the_speaker_which_skips_it(self):
        heard, kinds, _room = self.play(Tools(a=(-9.0, 0.0)), "a.m4a", "bad.m4a")
        self.assertEqual((heard, kinds), ("Playing 2 files.", ["flac", "flac"]))

    def test_a_converted_song_is_waited_for_in_full(self):
        """Its original would not be played, so half a second is not enough even after a delay."""
        tools = Tools(song=(-9.0, 0.0))
        level = self.level(tools)
        level.late = True
        tools.go.clear()
        threading.Timer(0.3, tools.go.set).start()
        with patch.object(leveling, "LATE_SECONDS", 0.05):
            self.assertIsNotNone(level.converted(self.file("song.m4a")))


FFMPEG = shutil.which("ffmpeg")


@unittest.skipUnless(FFMPEG, "needs an FFmpeg on this computer")
class RealFFmpeg(ServerTest):
    """What a speaker gets, measured again."""

    def loudness(self, data, name):
        path = self.file(name, data)
        report = subprocess.run([FFMPEG, "-hide_banner", "-nostats", "-i", path, "-af", "ebur128=dualmono=true", "-f", "null", "-"],
                                capture_output=True, timeout=30).stderr.decode("utf-8", "replace")
        self.assertNotRegex(report, "Header missing|Error|Invalid")
        return float(re.search(r"I:\s+(-?[\d.]+) LUFS", report[report.rindex("Summary:"):])[1])

    def test_every_kind_arrives_at_the_same_loudness(self):
        if "--enable-libmp3lame" not in subprocess.run([FFMPEG, "-version"], capture_output=True, text=True).stdout:
            self.skipTest("this FFmpeg cannot make an MP3")
        paths = []
        for name, volume, options in (("loud.mp3", "0dB", ("-b:a", "128k")), ("quiet.mp3", "-12dB", ("-q:a", "2")),
                                      ("half.mp3", "-3dB", ("-ar", "22050", "-ac", "1", "-b:a", "64k")),
                                      ("song.flac", "0dB", ()), ("song.m4a", "-9dB", ()), ("fast.wav", "0dB", ("-ar", "96000",))):
            paths.append(str(self.root / name))
            subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anoisesrc=color=pink:duration=8:amplitude=1:seed=3",
                            "-af", "volume=" + volume, "-ac", "2", *options, paths[-1]], check=True, timeout=30)
        tools = relay.RelayManager(FFMPEG)
        self.addCleanup(tools.close)
        server = localfiles.AudioServer("127.0.0.1", self.level(tools))
        self.addCleanup(server.close)
        share, served = server.prepare({}, paths)
        server.serve(share)
        for number, (path, (url, mime)) in enumerate(zip(paths, served)):
            with self.subTest(name=os.path.basename(path)):
                kind, data = self.get(url)
                self.assertEqual(kind, mime)
                self.assertAlmostEqual(self.loudness(data, f"arrived{number}" + os.path.splitext(url)[1]), leveling.TARGET, delta=1.6)
                self.assertEqual(self.get(url, f"bytes={len(data) // 2}-")[1], data[len(data) // 2:])


if __name__ == "__main__":
    unittest.main()
