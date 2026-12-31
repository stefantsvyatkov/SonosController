"""Seek guards, metadata fallbacks and immediate settings changes."""
import time
import unittest
from unittest.mock import patch

from test_sonos_backend import Player, Group, backend
from support import load

media = load("media")
describe, source_name, seconds = media.describe, media.source_name, media.seconds
util = load("util")
readable = util.readable
Settings = load("settings").Settings


class MediaTests(unittest.TestCase):
    def test_sources_and_unknown_metadata(self):
        for uri, source in (("x-sonos-vli:test,spotify:abc", "Spotify"),
                            ("x-sonos-vli:bluetooth", "Bluetooth"),
                            ("x-sonos-htastream:test", "TV"),
                            ("x-rincon-stream:test", "Line in"),
                            ("x-rincon-mp3radio:test", "Internet radio"),
                            ("x-sonos-airplay:test", "AirPlay")):
            self.assertEqual(source_name(uri), source)
        self.assertIn("Track information unavailable", describe({"uri": "x-sonos-vli:test"}, "PLAYING"))

    def test_radio_metadata_and_invalid_xml(self):
        xml = '<item><title>Station</title><streamContent>Artist - Song</streamContent></item>'
        self.assertIn("Station, Artist - Song", describe({"metadata": xml}, "PLAYING"))
        self.assertIn("unavailable", describe({"metadata": "NOT_IMPLEMENTED"}, "STOPPED"))
        self.assertIsNone(seconds("NOT_IMPLEMENTED"))
        self.assertIsNone(seconds("0:99:00"))

    def test_a_playing_station_is_named_without_its_stream_file(self):
        """What two of the owner's speakers reported on 10 November 2026."""
        def didl(body):
            return ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
                    'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
                    f'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"><item>{body}</item></DIDL-Lite>')

        def station(name, uri):
            return {"CurrentURI": uri, "CurrentURIMetaData": didl(f"<dc:title>{name}</dc:title>")}

        stream = "aac://https://25703.live.streamtheworld.com:443/RADIO_ENERGYAAC_H.aac?dist=TUNEIN"
        track = {"title": "DIGIDI DIGIDI", "artist": "DJ.ILHAM", "uri": stream, "metadata": didl(
            "<r:streamContent>DJ.ILHAM - DIGIDI DIGIDI</r:streamContent>"
            "<dc:title>RADIO_ENERGYAAC_H.aac?dist=TUNEIN</dc:title>")}
        self.assertEqual(
            describe(track, "playing", station("Radio Energy", "x-sonosapi-stream:tunein%3a17501?sid=303")),
            "Internet radio, Radio Energy, DIGIDI DIGIDI, DJ.ILHAM, playing")
        stream = "hls-radio://https://bss1.neterra.tv/thevoicefm/thevoicefm.m3u8"
        track = {"title": "", "artist": "", "uri": stream, "metadata": didl(
            "<r:streamContent></r:streamContent><dc:title>thevoicefm.m3u8</dc:title>")}
        self.assertEqual(
            describe(track, "playing", station("The Voice Radio", "x-sonosapi-stream:r%3a414762?sid=268")),
            "Internet radio, The Voice Radio, playing")

    def test_what_a_speaker_reports_while_connecting_or_mangled_is_cleaned(self):
        """The owner's Play, given a stream named in UTF-8 and one in Windows-1251."""
        mangled = "Тестово радио  с   интервали".encode("utf-8").decode("latin-1")
        stream = "x-rincon-mp3radio://http://192.0.2.1/stream.mp3"
        media = {"CurrentURI": stream, "CurrentURIMetaData":
                 '<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/"><item>'
                 '<dc:title>Тестово радио с интервали</dc:title></item></DIDL-Lite>'}
        self.assertEqual(describe({"title": mangled, "uri": stream}, "playing", media),
                         "Internet radio, Тестово радио с интервали, playing")
        self.assertEqual(describe({"title": "ZPSTR_BUFFERING", "uri": stream}, "transitioning", media),
                         "Internet radio, Тестово радио с интервали, transitioning")
        self.assertEqual(readable("Радио Тест 1251".encode("cp1251").decode("latin-1")), "Радио Тест 1251")
        for text in ("Café FM", "Müller Radio", "Radio 1", "Радио 1"):
            self.assertEqual(readable(text), text)

    def test_a_queue_track_keeps_its_own_source_and_title(self):
        track = {"title": "01-silence.mp3", "uri": "http://192.168.0.2:4100/a1b2/01-silence.mp3"}
        self.assertEqual(describe(track, "playing", {"CurrentURI": "x-rincon-queue:RINCON_1#0"}),
                         "Network audio, 01-silence.mp3, playing")

    def test_seek_and_limits(self):
        p = Player("a", "Room")
        Group(p)
        p.actions = "Play,Seek"
        p.get_current_track_info = lambda: {"position": "0:00:05", "duration": "0:01:00"}
        positions = []
        p.seek = lambda position: positions.append(position)
        c = backend.Controller(lambda **kw: [p], selected=p.uid)
        # The jump is heard; the position is said only when E asks for it.
        self.assertEqual([c.execute("seekBack"), c.execute("seekForward")], ["", ""])
        self.assertEqual(positions, ["0:00:00", "0:00:15"])
        p.actions = "Play"
        self.assertIn("unavailable", c.execute("seekForward"))
        self.assertEqual(len(positions), 2)

    def file_rooms(self, *muted, uri="http://192.168.0.2:4100/sonosController/a/song.mp3"):
        """A group playing a file; what happens to its rooms is written down in order."""
        rooms, self.happened, self.refusals, self.fixed = [], [], [], ()

        def write(room, value):
            if room.player_name in self.fixed:
                error = RuntimeError("UPnP Error 803 received")
                error.error_code = "803"
                raise error
            if self.refusals and value is False:
                self.refusals.pop()
                raise TimeoutError
            self.happened.append((room.player_name, value))
            room.is_muted = value

        cls = type("Room", (Player,), {"mute": property(lambda room: room.is_muted, write)})
        for name in ("Bath", "Den", "Hall")[:len(muted)]:
            room = cls(name.lower(), name)
            room.is_muted = muted[len(rooms)]
            rooms.append(room)
        Group(*rooms)
        self.happened.clear()
        first = rooms[0]
        first.actions, first.state = "Play,Seek", "PLAYING"
        #: Where the speaker is, what it still says instead, and what it says of its state.
        self.position, self.late, self.states, self.duration = 60, [], [], "0:05:00"
        first.get_current_track_info = lambda: {"uri": uri, "duration": self.duration, "position": util.timestamp(
            self.late.pop() if self.late else self.position)}
        first.get_current_transport_info = lambda: {
            "current_transport_state": self.states.pop() if self.states else first.state}

        def seek(position):
            self.happened.append(position)
            self.position = seconds(position)

        first.seek = seek
        self.enterContext(patch.multiple(backend, HUSH=0.1, ENTERED=0.05))
        return backend.Controller(lambda **kw: rooms, selected=first.uid)

    def test_a_jump_in_a_file_is_muted_until_the_music_goes_on(self):
        """A speaker crackles as it enters an MP3 in the middle (the owner's ears, 31 December 2026)."""
        controller = self.file_rooms(False, True, False)
        self.assertEqual(controller.execute("seekForward"), "")
        self.assertEqual(self.happened, [("Bath", True), ("Hall", True), "0:01:10", ("Bath", False), ("Hall", False)],
                         "a room muted by the user stays as it is")

    def test_only_files_are_muted_for_a_jump(self):
        for uri, wanted in (("x-file-cifs://nas/song.mp3", 3), ("x-sonos-http:song.mp4?sid=1", 1), ("", 1)):
            self.file_rooms(False, uri=uri).execute("seekBack")
            self.assertEqual(len(self.happened), wanted, uri)

    def test_jumps_in_a_row_are_muted_once_and_added_together(self):
        controller = self.file_rooms(False)
        waiting = [(0, False), (-10, False), (20, False), (0, False), (10, False)]
        controller.following = lambda: waiting.pop() if waiting else (0, False)
        controller.execute("seekForward")
        self.assertEqual(self.happened, [("Bath", True), "0:01:20", "0:01:30", ("Bath", False)])

    def test_a_speaker_that_still_says_the_place_before_loses_no_jump(self):
        controller = self.file_rooms(False)
        waiting = [(10, False), (0, False)]
        controller.following = lambda: waiting.pop() if waiting else (0, False)
        # Read twice before the first jump: the rooms are muted in between.
        with patch.object(self, "late", [60, 60, 60]):
            controller.execute("seekForward")
        self.assertEqual(self.happened, [("Bath", True), "0:01:10", "0:01:20", ("Bath", False)])

    def test_it_waits_for_a_speaker_that_loads_the_file_or_plays_on_before_the_jump(self):
        for states, late in ((["TRANSITIONING"] * 8, []), ([], [61] * 8)):
            controller = self.file_rooms(False)
            # Before the jump it is read whether it plays, and twice where it is.
            self.states, self.late = states + ["PLAYING"] * bool(states), late + [60, 60] * bool(late)
            started = time.monotonic()
            controller.execute("seekForward")
            self.assertGreater(time.monotonic() - started, 0.25)
            self.assertEqual(self.states + self.late, [])
            self.assertEqual(self.happened[-1], ("Bath", False))

    def test_it_does_not_wait_for_good_and_another_command_ends_it(self):
        controller = self.file_rooms(False)
        self.states = ["TRANSITIONING"] * 1000 + ["PLAYING"]
        with patch.object(backend, "LOADING", 0.2):
            controller.execute("seekForward")
        self.assertEqual(self.happened[-1], ("Bath", False))
        controller = self.file_rooms(False)
        self.states = ["TRANSITIONING"] * 1000 + ["PLAYING"]
        controller.following = lambda: (0, True)
        started = time.monotonic()
        controller.execute("seekForward")
        self.assertLess(time.monotonic() - started, 0.1)
        self.assertEqual(self.happened[-1], ("Bath", False))

    def test_a_jump_in_the_pause_is_muted_when_it_plays_again(self):
        controller = self.file_rooms(False)
        room = controller.discover()[0]
        room.state = "PAUSED_PLAYBACK"
        controller.execute("seekForward")
        self.assertEqual(self.happened, ["0:01:10"], "nothing is heard in the pause")
        room.play = lambda: (self.happened.append("play"), setattr(room, "state", "PLAYING"))
        self.assertEqual(controller.execute("playPause"), "Play")
        self.assertEqual(self.happened[1:], [("Bath", True), "play", ("Bath", False)])
        room.state = "PAUSED_PLAYBACK"
        self.assertEqual(controller.execute("playPause"), "Play")
        self.assertEqual(self.happened[4:], ["play"], "once for each jump")

    def test_the_place_is_read_again_once_the_rooms_are_muted(self):
        """A room that does not answer takes three seconds, and the next song may have begun."""
        controller = self.file_rooms(False)
        self.late, self.position = [60], 4
        controller.execute("seekForward")
        self.assertEqual(self.happened, [("Bath", True), "0:00:14", ("Bath", False)])

    def test_a_room_that_refuses_to_be_muted_is_left_as_it_is(self):
        controller = self.file_rooms(False, False)
        self.fixed = ("Den",)
        self.assertEqual(controller.execute("seekForward"), "", "said as a room that does not respond")
        self.assertEqual(self.happened, [("Bath", True), "0:01:10", ("Bath", False)])
        self.happened.clear()
        self.fixed = ("Bath", "Den")
        self.assertEqual(controller.execute("seekForward"), "")
        self.assertEqual(self.happened, ["0:01:20"])

    def test_a_jump_right_after_play_goes_on_in_the_same_silence(self):
        for actions, said, jumps in (("Play,Seek", "Play", ["0:01:20"]), ("Play", "Seeking unavailable.", [])):
            controller = self.file_rooms(False)
            room = controller.discover()[0]
            room.state = "PAUSED_PLAYBACK"
            controller.execute("seekForward")

            def play():
                self.happened.append("play")
                room.state, room.actions = "PLAYING", actions
                controller.following = lambda: waiting.pop() if waiting else (0, False)

            waiting, room.play = [(10, False)], play
            self.assertEqual(controller.execute("playPause"), said)
            self.assertEqual(self.happened[1:], [("Bath", True), "play", *jumps, ("Bath", False)])

    def test_past_the_length_a_speaker_says_nothing_jumps(self):
        """An MP3 that does not say how long it is: 87 minutes were called 37, and Forward went back."""
        controller = self.file_rooms(False)
        self.duration, self.position = "0:00:30", 60
        for action in ("seekForward", "seekBack"):
            self.assertEqual(controller.execute(action), "Seeking unavailable.")
        self.assertEqual(self.happened, [])

    def test_forward_at_the_very_end_does_not_go_back(self):
        controller = self.file_rooms(False)
        for self.position in (299, 300, 301):
            self.assertEqual(controller.execute("seekForward"), "")
        self.assertEqual(self.happened, [])
        self.position = 295
        controller.execute("seekForward")
        self.assertEqual(self.happened, [("Bath", True), "0:04:59", ("Bath", False)])

    def test_a_late_answer_to_a_jump_is_checked_against_the_place(self):
        controller = self.file_rooms(False)
        room = controller.discover()[0]
        seek = room.seek

        def late(position):
            seek(position)
            raise TimeoutError

        room.seek = late
        self.assertEqual(controller.execute("seekForward"), "")
        self.assertEqual(self.happened, [("Bath", True), "0:01:10", ("Bath", False)])

    def test_the_sound_comes_back_whatever_happens(self):
        controller = self.file_rooms(False)

        def refuse(position):
            raise TimeoutError

        room = controller.discover()[0]
        seek, room.seek = room.seek, refuse
        with self.assertRaises(TimeoutError):
            controller.execute("seekForward")
        self.assertEqual(self.happened, [("Bath", True), ("Bath", False)])
        room.seek = seek
        self.refusals = [1, 1]
        self.assertEqual(controller.execute("seekForward"), "")
        self.assertEqual(self.happened[-1], ("Bath", False), "tried again until it worked")
        self.refusals = [1, 1, 1]
        with self.assertRaisesRegex(RuntimeError, "Bath, not responding"):
            controller.execute("seekForward")

    def test_live_stream_never_seeks(self):
        p = Player("a", "Room")
        Group(p)
        p.actions = "Seek"
        p.get_current_track_info = lambda: {"position": "0:03:00", "duration": "0:00:00"}
        p.seek = lambda **kw: self.fail("Must not seek a stream without duration")
        self.assertIn("unavailable", backend.Controller(lambda **kw: [p], selected=p.uid).execute("seekForward"))

    def test_spotify_dlna_time_seek(self):
        p = Player("a", "Room")
        Group(p)
        p.actions = "Set, Stop, Pause, Play, X_DLNA_SeekTime, Next, Previous"
        p.get_current_track_info = lambda: {"uri": "x-sonos-vli:spotify:session", "position": "0:01:00", "duration": "0:03:00"}
        positions = []
        p.seek = lambda position: positions.append(position)
        backend.Controller(lambda **kw: [p], selected=p.uid).execute("seekForward")
        self.assertEqual(positions, ["0:01:10"])


class SettingsTests(unittest.TestCase):
    def test_immediate_numeric_and_boolean_updates(self):
        p = Player("a", "Room")
        Group(p)
        p.bass, p.treble, p.loudness, p.status_light, p.buttons_enabled = 10, 0, True, False, True
        settings = Settings(backend.Controller(lambda **kw: [p], selected=p.uid))
        settings.adjust(1)
        self.assertEqual(p.bass, 10)
        settings.adjust(-1)
        self.assertEqual(p.bass, 9)
        settings.move(1)
        settings.move(1)
        settings.adjust(-1)
        self.assertFalse(p.loudness)
        settings.adjust(1)
        self.assertTrue(p.loudness)

    def test_a_switch_goes_round_and_every_level_stops(self):
        """Left at 0 must never put a speaker at 100 percent (the owner's poll, 30 December 2026)."""
        p = Player("a", "Room")
        Group(p)
        p.bass, p.treble, p.loudness, p.status_light, p.buttons_enabled = 10, -10, True, False, True
        p.volume, p.balance = 0, (100, 0)
        settings = Settings(backend.Controller(lambda **kw: [p], selected=p.uid))
        at = {option.key: index for index, (_room, option) in enumerate(settings.items)}
        for key, delta, expected in (("bass", 1, 10), ("treble", -1, -10), ("volume", -1, 0), ("balance", -1, (100, 0)),
                                     ("loudness", 1, False), ("status_light", -1, True)):
            settings.index = at[key]
            settings.adjust(delta)
            self.assertEqual(getattr(p, key), expected, key)
        settings.index = at["volume"]
        p.volume = 100
        settings.values.clear()
        settings.adjust(1)
        self.assertEqual(p.volume, 100)

    def test_unsupported_settings_not_listed(self):
        p = Player("a", "Room")
        Group(p)
        p.status_light = True
        settings = Settings(backend.Controller(lambda **kw: [p], selected=p.uid))
        self.assertEqual({option.key for _, option in settings.items}, {"status_light", "volume", "mute"})
        self.assertIn("Status light", settings.describe())

    def model(self, name, **flags):
        p = Player("a", "Room")
        Group(p)
        p.get_speaker_info = lambda: {"model_name": name}
        for key, value in flags.items():
            setattr(p, key, value)
        return p

    def test_soundbar_without_surround_or_sub_hides_controls(self):
        p = self.model("Sonos Beam", is_soundbar=True, has_satellites=False, has_subwoofer=False,
                       night_mode=False, dialog_mode=True, audio_delay=0, surround_enabled=True, sub_enabled=True)
        settings = Settings(backend.Controller(lambda **kw: [p], selected=p.uid))
        keys = {o.key for _, o in settings.items}
        self.assertTrue({"night_mode", "dialog_mode", "audio_delay"} <= keys)
        self.assertFalse({"surround_enabled", "sub_enabled"} & keys)
        self.assertIn("Sonos Beam", settings.describe())

    def test_arc_ultra_with_satellites(self):
        p = self.model("Sonos Arc Ultra", is_soundbar=True, is_ultra_soundbar=True,
                       has_satellites=True, _ht_sat_chan_map="rear:LR;rear2:RR;sub:SW",
                       has_subwoofer=True, surround_enabled=True, sub_enabled=True,
                       sub_gain=0, speech_enhance_enabled=True, dialog_mode=True)
        keys = {o.key for _, o in Settings(backend.Controller(lambda **kw: [p], selected=p.uid)).items}
        self.assertTrue({"sub_gain", "sub_enabled", "surround_enabled", "speech_enhance_enabled"} <= keys)
        self.assertNotIn("dialog_mode", keys)

    def test_amp_crossover_and_calibration_none(self):
        p = self.model("Sonos Amp", sub_crossover=80, trueplay=None)
        settings = Settings(backend.Controller(lambda **kw: [p], selected=p.uid))
        keys = {o.key for _, o in settings.items}
        self.assertIn("sub_crossover", keys)
        self.assertNotIn("trueplay", keys)

    def test_fixed_output_is_left_to_the_sonos_app(self):
        # Switched on by accident, it can send an amplifier to full volume.
        p = self.model("Sonos Port", supports_fixed_volume=True, fixed_volume=False)
        self.assertNotIn("fixed_volume", {o.key for _, o in Settings(backend.Controller(lambda **kw: [p], selected=p.uid)).items})
        p.get_speaker_info = lambda: {"model_name": "Sonos Era 100"}
        self.assertNotIn("fixed_volume", {o.key for _, o in Settings(backend.Controller(lambda **kw: [p], selected=p.uid)).items})

    def test_balance_and_timer_conversion(self):
        p = self.model("Sonos Port", balance=(100, 100), is_coordinator=True)
        p.get_current_media_info = lambda: {"uri": "x-rincon-queue:a"}
        p.get_sleep_timer = lambda: None
        saved = []
        p.set_sleep_timer = saved.append
        settings = Settings(backend.Controller(lambda **kw: [p], selected=p.uid))
        settings.index = next(i for i, (_, o) in enumerate(settings.items) if o.key == "balance")
        settings.adjust(1)
        self.assertEqual(p.balance, (99, 100))
        self.assertNotIn("sleep_timer", {o.key for _, o in settings.items})
        self.assertEqual(saved, [])
