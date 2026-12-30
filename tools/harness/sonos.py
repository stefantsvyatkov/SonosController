"""A simulated Sonos household that behaves like the SoCo objects the add-on uses.

Every operation that would cross the network goes through ``Household.call``,
so a test can count round trips and give them a realistic latency.  That makes
the emulator useful for responsiveness questions, not just for logic.
"""

import datetime
import itertools
import queue
import threading
import time
import types
import xml.etree.ElementTree as ET


# Attributes the add-on reads or writes as speaker settings.  Each access is a
# separate UPnP request on real hardware, so each one is counted here.
SETTING_KEYS = {
    "volume", "mute", "bass", "treble", "loudness", "status_light",
    "buttons_enabled", "balance", "trueplay", "night_mode", "dialog_mode",
    "speech_enhance_enabled", "audio_delay", "surround_enabled",
    "surround_full_volume_enabled", "surround_volume_tv", "surround_volume_music",
    "sub_enabled", "sub_gain", "sub_crossover", "fixed_volume",
    "cross_fade", "shuffle", "repeat",
}

# SoCo's own lists (soco.core.SOUNDBARS and ULTRA_SOUNDBARS): SoCo decides from
# the model name alone, and so does this.  A test keeps the copies equal.
SOUNDBARS = ("arc", "arc sl", "arc ultra", "beam", "beam ultra", "playbase", "playbar",
             "ray", "sonos amp")
ULTRA_SOUNDBARS = ("arc ultra", "beam ultra")

_COMMON = ["volume", "mute", "bass", "treble", "loudness", "status_light", "buttons_enabled",
           "balance", "trueplay", "shuffle", "repeat", "cross_fade"]
_SOUNDBAR = _COMMON + ["night_mode", "dialog_mode", "audio_delay"]
_HOME_THEATER = ["surround_enabled", "surround_full_volume_enabled",
                 "surround_volume_tv", "surround_volume_music"]
_SUB = ["sub_enabled", "sub_gain"]
#: What a component without touch controls says when asked about them.
_NO_BUTTONS = {"buttons_enabled": "401"}

#: The products the add-on is meant for, as SoCo sees them.  ``settings`` are the
#: ones the speaker answers; asking for another raises AttributeError, or the
#: UPnP error named in ``refuses``.  Surround and subwoofer settings come from
#: the bonded speakers (Household.home_theater and stereo_pair), not from here.
MODELS = {
    # Speakers
    "Sonos Era 100": {"settings": _COMMON},
    "Sonos Era 300": {"settings": _COMMON},
    "Sonos Era 100 Pro": {"settings": _COMMON},
    "Sonos Five": {"settings": _COMMON},
    "Sonos One": {"settings": _COMMON},
    "Sonos One SL": {"settings": _COMMON},
    "SYMFONISK Bookshelf": {"settings": _COMMON},
    # An S1 speaker: no battery page at all, so SoCo gets an error status.
    "Sonos Play:5": {"settings": _COMMON, "battery": "missing"},
    # Portables
    "Sonos Move 2": {"settings": _COMMON, "battery": True},
    "Sonos Move": {"settings": _COMMON, "battery": True},
    "Sonos Roam 2": {"settings": _COMMON, "battery": True},
    "Sonos Roam": {"settings": _COMMON, "battery": True},
    "Sonos Roam SL": {"settings": _COMMON, "battery": True},
    # Soundbars
    "Sonos Arc Ultra": {"settings": _SOUNDBAR + ["speech_enhance_enabled"]},
    "Sonos Beam Ultra": {"settings": _SOUNDBAR + ["speech_enhance_enabled"]},
    "Sonos Arc": {"settings": _SOUNDBAR},
    "Sonos Beam": {"settings": _SOUNDBAR},
    "Sonos Ray": {"settings": _SOUNDBAR},
    # Subwoofers: never a room of their own.
    "Sonos Sub 4": {"settings": ["volume", "mute"]},
    "Sonos Sub Mini": {"settings": ["volume", "mute"]},
    "Sonos Sub": {"settings": ["volume", "mute"]},
    # Components.  SoCo counts the Amp as a soundbar (it has HDMI ARC) and as
    # always having a subwoofer (its RCA output).
    "Sonos Amp": {"settings": _SOUNDBAR + _SUB + ["sub_crossover"]},
    "Sonos Port": {"settings": _COMMON + ["fixed_volume"], "fixed": True, "refuses": _NO_BUTTONS},
    "Sonos Connect": {"settings": _COMMON + ["fixed_volume"], "fixed": True, "refuses": _NO_BUTTONS},
    # One amplifier, several rooms: the further zones answer on other ports.
    "Sonos Amp Multi": {"settings": _COMMON, "refuses": _NO_BUTTONS},
}

DEFAULTS = {
    "volume": 25, "mute": False, "bass": 0, "treble": 0, "loudness": True,
    "status_light": True, "buttons_enabled": True, "balance": (100, 100),
    "trueplay": False, "night_mode": False, "dialog_mode": False,
    "speech_enhance_enabled": False, "audio_delay": 0, "surround_enabled": True,
    "surround_full_volume_enabled": False, "surround_volume_tv": 0,
    "surround_volume_music": 0, "sub_enabled": True, "sub_gain": 0,
    "sub_crossover": 80, "fixed_volume": False, "cross_fade": False,
    "shuffle": False, "repeat": False,
}


class SoCoUPnPException(Exception):
    def __init__(self, message, error_code=None):
        super().__init__(message)
        self.error_code = error_code


class NotSupportedException(Exception):
    pass


class FavoritesFullError(Exception):
    pass


class FavoritesAlreadyAddedError(Exception):
    pass


class Household:
    """Owns the players, the topology and the network-call accounting."""

    def __init__(self, latency=0.0):
        self.players = []
        self.latency = latency
        self.calls = []
        self.inflight = 0
        self.lock = threading.RLock()
        self.favorites = []
        self.subscriptions = []
        self.alarms = {}
        self.alarm_ids = itertools.count(1)
        self.favorite_ids = itertools.count(1)
        #: How many favorites the household takes before it refuses with 805.
        self.favorites_limit = 70
        #: The number of each home's list of alarms, higher with every change.
        self.alarm_lists = {}
        self.faults = {}

    # -- accounting ------------------------------------------------------
    def call(self, name):
        with self.lock:
            self.inflight += 1
        try:
            if self.latency:
                time.sleep(self.latency)
            with self.lock:
                self.calls.append(name)
            fault = self.faults.get(name)
            if fault is not None:
                if callable(fault):
                    fault()
                else:
                    raise fault
        finally:
            with self.lock:
                self.inflight -= 1

    def reset_calls(self):
        with self.lock:
            self.calls = []

    def fail(self, name, error):
        """Make the next calls named ``name`` raise ``error``."""
        self.faults[name] = error

    # -- topology --------------------------------------------------------
    def add(self, name, model="Sonos Era 100", ip=None, **kwargs):
        ip = ip or f"192.168.1.{10 + len(self.players)}"
        kwargs.setdefault("uid", f"RINCON_{0x48A6B8000000 + len(self.players):012X}01400")
        player = SimPlayer(self, name=name, model=model, ip=ip, **kwargs)
        self.players.append(player)
        return player

    def _bond(self, main, model, channel):
        """A speaker that plays as part of ``main``'s room and is never a room itself."""
        part = self.add(main.player_name, model, visible=False)
        part.bonded_to = main.uid
        part._coordinator = main._coordinator
        part.channel = channel
        return part

    def home_theater(self, name, model="Sonos Arc Ultra", surrounds=None, sub=None, ip=None):
        """A soundbar with optional rear speakers and subwoofer, as one room."""
        bar = self.add(name, model, ip=ip)
        mapping = [f"{bar.uid}:LF,RF"]
        if surrounds:
            for channel in ("LR", "RR"):
                mapping.append(f"{self._bond(bar, surrounds, channel).uid}:{channel}")
        if sub:
            mapping.append(f"{self._bond(bar, sub, 'SW').uid}:SW")
        bar._ht_map = ";".join(mapping)
        return bar

    def stereo_pair(self, name, model="Sonos Era 100", sub=None, ip=None):
        """Two speakers as left and right of one room, optionally with a subwoofer."""
        left = self.add(name, model, ip=ip)
        left.channel = "LF"
        right = self._bond(left, model, "RF")
        mapping = [f"{left.uid}:LF,LF", f"{right.uid}:RF,RF"]
        if sub:
            mapping.append(f"{self._bond(left, sub, 'SW').uid}:SW,SW")
        left._pair_map = ";".join(mapping)
        return left

    def multi_zone(self, names, model="Sonos Amp Multi", ip=None):
        """One amplifier serving several rooms: one address, one port per room."""
        ip = ip or f"192.168.1.{10 + len(self.players)}"
        return [self.add(name, model, ip=ip, port=1400 + 10 * index)
                for index, name in enumerate(names)]

    def visible(self):
        return [p for p in self.players if p.is_visible]

    def find(self, name):
        return next(p for p in self.players if p.player_name == name)

    def topology(self):
        """A readable snapshot, e.g. ``Kitchen+Bedroom | Office``."""
        groups = {}
        for player in self.visible():
            groups.setdefault(player._coordinator, []).append(player.player_name)
        parts = []
        for coordinator, names in sorted(groups.items(), key=lambda item: item[1]):
            state = next(p for p in self.players if p.uid == coordinator).playback.state
            mark = " [playing]" if state == "PLAYING" else ""
            parts.append("+".join(names) + mark)
        return " | ".join(parts)

    def add_favorite(self, title, uri, item_class="object.item.audioItem.audioBroadcast"):
        favorite = Favorite(title, uri, item_class, f"FV:2/{next(self.favorite_ids)}")
        self.favorites.append(favorite)
        return favorite

    def add_alarm(self, player, start="07:00:00", recurrence="DAILY", enabled=True,
                  volume=20, program_uri=None, program_metadata="", duration=None,
                  play_mode="NORMAL", include_linked_zones=False):
        alarm_id = str(next(self.alarm_ids))
        self.alarms[alarm_id] = {
            "alarm_id": alarm_id, "room_uuid": player.uid,
            "start_time": _clock(start), "duration": _clock(duration) if duration else None,
            "recurrence": recurrence, "enabled": enabled, "volume": volume,
            "program_uri": program_uri, "program_metadata": program_metadata,
            "play_mode": play_mode, "include_linked_zones": include_linked_zones,
        }
        self.alarms_changed(player)
        return alarm_id

    def alarms_changed(self, player):
        self.alarm_lists[player.home] = self.alarm_lists.get(player.home, 0) + 1


def _clock(text):
    parts = [int(p) for p in str(text).split(":")]
    while len(parts) < 3:
        parts.append(0)
    return datetime.time(*parts[:3])


class ZoneGroupState:
    def __init__(self, household):
        self.household = household
        self.polls = 0

    def clear_cache(self):
        pass

    def poll(self, player):
        self.polls += 1
        player._call("zone_group_state.poll")


class Service:
    """Stands in for ``player.avTransport`` and friends."""

    def __init__(self, player):
        self.player = player

    def GetCurrentTransportActions(self, args):
        self.player._call("GetCurrentTransportActions")
        return {"Actions": ",".join(self.player.coordinator().actions)}

    def GetMediaInfo(self, args):
        self.player._call("GetMediaInfo")
        playback = self.player.coordinator().playback
        return {"CurrentURI": playback.uri, "CurrentURIMetaData": playback.metadata}

    def subscribe(self, requested_timeout=None, auto_renew=False, **kwargs):
        """An event subscription whose first event is the speaker's whole state, as on a real one."""
        self.player._call("SUBSCRIBE")
        return Subscription(self.player)


class Subscription:
    def __init__(self, player):
        self.player = player
        self.events = queue.Queue()
        self.unsubscribed = False
        # A firewall that keeps the speaker's NOTIFY out leaves the queue empty.
        if not player.events_blocked:
            playback = player.coordinator().playback
            self.events.put(types.SimpleNamespace(variables={
                "av_transport_uri": playback.uri,
                "enqueued_transport_uri": playback.enqueued_uri,
                "enqueued_transport_uri_meta_data": playback.enqueued_metadata,
            }))
        player.household.subscriptions.append(self)

    def unsubscribe(self, strict=True):
        self.unsubscribed = True


class Favorite:
    def __init__(self, title, uri, item_class, item_id="FV:2/0"):
        self.title = title
        self.item_id = item_id
        self.resource_meta_data = f"<DIDL-Lite><item><dc:title>{title}</dc:title></item></DIDL-Lite>"
        self.reference = types.SimpleNamespace(
            item_class=item_class,
            resources=[types.SimpleNamespace(uri=uri)],
            title=title,
        )


class Playback:
    def __init__(self):
        self.state = "STOPPED"
        self.status = "OK"
        self.uri = ""
        self.metadata = ""
        #: What the queue or the stream was filled from; only events report it.
        self.enqueued_uri = ""
        self.enqueued_metadata = ""
        self.title = ""
        self.artist = ""
        self.position = 0
        self.duration = 0
        self.queue = []
        self.queue_position = 0
        self.actions = None
        self.sleep_timer = None


class SimGroup:
    def __init__(self, coordinator, members):
        self.coordinator = coordinator
        self.members = members

    @property
    def uid(self):
        return self.coordinator.uid

    @property
    def label(self):
        return "+".join(p.player_name for p in self.members)

    def _rooms(self):
        """The members whose volume can change: visible, and not at fixed output."""
        rooms = [p for p in self.members if p.is_visible and not p._values["fixed_volume"]]
        if not rooms:
            raise SoCoUPnPException("UPnP Error 800 received", error_code="800")
        return rooms

    @property
    def volume(self):
        self.coordinator._call("group.volume")
        rooms = self._rooms()
        return round(sum(p._values["volume"] for p in rooms) / len(rooms))

    @volume.setter
    def volume(self, value):
        self.coordinator._call("group.volume=")
        for player in self._rooms():
            player._values["volume"] = max(0, min(100, int(value)))

    def set_relative_volume(self, delta):
        self.coordinator._call("group.set_relative_volume")
        rooms = self._rooms()
        for player in rooms:
            player._values["volume"] = max(0, min(100, player._values["volume"] + delta))
        return round(sum(p._values["volume"] for p in rooms) / len(rooms))

    @property
    def mute(self):
        self.coordinator._call("group.mute")
        return all(p._values["mute"] for p in self.members if p.is_visible)

    @mute.setter
    def mute(self, value):
        self.coordinator._call("group.mute=")
        for player in self.members:
            player._values["mute"] = bool(value)


class SimPlayer:
    """A SoCo-compatible speaker."""

    def __init__(self, household, name, model, ip, visible=True, uid=None, port=1400):
        object.__setattr__(self, "_ready", False)
        self.household = household
        self.player_name = name
        self.model = model
        self.ip_address = ip
        self.port = port
        self.uid = uid or f"RINCON_{abs(hash(name)) % 10**12:012d}"
        self.is_visible = visible
        #: Speakers of another Sonos system on the same network have another home.
        self.home = "home"
        #: False while the speaker does not answer: asleep, or out of range.
        self.online = True
        #: True when its events never reach this computer (a firewall).
        self.events_blocked = False
        #: The room a surround, subwoofer or second stereo speaker belongs to.
        self.bonded_to = None
        self.channel = None
        self._ht_map = ""
        self._pair_map = ""
        self._coordinator = self.uid
        self._values = dict(DEFAULTS)
        product = MODELS[model]
        self._product = product
        self._supported = set(product["settings"])
        self._refuses = dict(product.get("refuses", {}))
        self.battery_level = 82
        self.power_source = "BATTERY"
        self.playback = Playback()
        self.avTransport = Service(self)
        self.renderingControl = Service(self)
        self.zone_group_state = ZoneGroupState(household)
        self.music_library = MusicLibrary(self)
        self.favorites = Favorites(self)
        object.__setattr__(self, "_ready", True)

    def __repr__(self):
        return f"<SimPlayer {self.player_name}>"

    def _call(self, name):
        """Network calls go through the player, so one that stopped answering
        fails the way SoCo would, and only that one."""
        self.household.call(name)
        if not self.online:
            raise TimeoutError(f"{self.player_name} did not answer {name}")

    # -- settings routed through the call counter ------------------------
    def __getattr__(self, name):
        if name in SETTING_KEYS:
            player = object.__getattribute__(self, "_ready") and self
            if not player:
                raise AttributeError(name)
            if name in self._refuses:
                self._call(f"get {name}")
                raise SoCoUPnPException(f"UPnP Error {self._refuses[name]} received",
                                        error_code=self._refuses[name])
            # SoCo asks every speaker about fixed output, and one without it says no.
            if name != "fixed_volume" and name not in self._bonded_settings():
                raise AttributeError(name)
            self._call(f"get {name}")
            return self._values[name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if getattr(self, "_ready", False) and name in SETTING_KEYS:
            if name not in self._bonded_settings():
                raise AttributeError(name)
            self._call(f"set {name}")
            if name == "volume" and self._values["fixed_volume"]:
                # Like the group's volume; not checked on a real Port.
                raise SoCoUPnPException("UPnP Error 800 received", error_code="800")
            self._values[name] = value
            return
        object.__setattr__(self, name, value)

    def _bonded_settings(self):
        """The model's settings, plus the ones its bonded speakers bring."""
        supported = set(self._supported)
        if ":LR" in self._ht_map:
            supported.update(_HOME_THEATER)
        if ":SW" in self._ht_map + self._pair_map:
            supported.update(_SUB)
        return supported

    # -- capability flags ------------------------------------------------
    # SoCo asks the device for each of these, so they cost a request just like
    # a setting does.  Counting them keeps the responsiveness numbers honest.
    # Like SoCo, they come from the model name and the bonded speakers.
    def _flag(self, name, value):
        self._call(f"capability {name}")
        return value

    @property
    def is_soundbar(self):
        return self._flag("is_soundbar", self.model.lower().endswith(SOUNDBARS))

    @property
    def is_ultra_soundbar(self):
        return self._flag("is_ultra_soundbar", self.model.lower().endswith(ULTRA_SOUNDBARS))

    @property
    def is_arc_ultra_soundbar(self):
        return self._flag("is_arc_ultra_soundbar", self.model.lower().endswith("arc ultra"))

    @property
    def has_satellites(self):
        return self._flag("has_satellites", ":LR" in self._ht_map)

    @property
    def _ht_sat_chan_map(self):
        return self._flag("_ht_sat_chan_map", self._ht_map)

    @property
    def _channel_map(self):
        return self._flag("_channel_map", self._pair_map)

    @property
    def has_subwoofer(self):
        if self.model.lower().endswith("sonos amp"):
            return self._flag("has_subwoofer", True)
        return self._flag("has_subwoofer", ":SW" in self._pair_map + self._ht_map)

    @property
    def supports_fixed_volume(self):
        return self._flag("supports_fixed_volume", bool(self._product.get("fixed")))

    @property
    def is_coordinator(self):
        return self._coordinator == self.uid

    # -- topology --------------------------------------------------------
    def coordinator(self):
        return next(p for p in self.household.players if p.uid == self._coordinator)

    @property
    def group(self):
        self._call("group")
        coordinator = self.coordinator()
        members = [p for p in self.household.players if p._coordinator == self._coordinator]
        return SimGroup(coordinator, members)

    @property
    def all_zones(self):
        self._call("all_zones")
        return [p for p in self.household.players if p.home == self.home]

    def _room(self):
        """This speaker and the ones bonded to it, which always move together."""
        return [p for p in self.household.players if p is self or p.bonded_to == self.uid]

    def join(self, other):
        self._call("join")
        coordinator = other.coordinator()._coordinator
        for player in self._room():
            player._coordinator = coordinator

    def unjoin(self):
        self._call("unjoin")
        room = {p.uid for p in self._room()}
        followers = [p for p in self.household.players
                     if p._coordinator == self._coordinator and p.uid not in room]
        if self.is_coordinator and followers:
            # Hand coordination to the first remaining room, as Sonos does.
            new = next(p for p in followers if p.is_visible)
            for player in followers:
                player._coordinator = new.uid
            new.playback = self.playback
            self.playback = Playback()
        elif not self.is_coordinator:
            # A room that leaves a group is silent until something plays there.
            self.playback.state = "STOPPED"
        for player in self._room():
            player._coordinator = self.uid

    # -- transport -------------------------------------------------------
    def get_current_transport_info(self):
        self._call("GetTransportInfo")
        playback = self.coordinator().playback
        return {"current_transport_state": playback.state,
                "current_transport_status": playback.status}

    def get_current_media_info(self):
        self._call("GetMediaInfo")
        playback = self.coordinator().playback
        return {"uri": playback.uri, "channel_count": "1"}

    def get_current_track_info(self):
        self._call("GetPositionInfo")
        playback = self.coordinator().playback
        # From a queue, the speaker reports the track's own address.
        queued = playback.uri.startswith("x-rincon-queue:") and 0 < playback.queue_position <= len(playback.queue)
        track = playback.queue[playback.queue_position - 1] if queued else None
        return {
            "title": playback.title, "artist": playback.artist, "album": "",
            "uri": track.resources[0].uri if track is not None else playback.uri, "metadata": playback.metadata,
            "playlist_position": str(playback.queue_position),
            "position": _timestamp(playback.position),
            "duration": _timestamp(playback.duration),
        }

    @property
    def actions(self):
        playback = self.playback
        if playback.actions is not None:
            return playback.actions
        if playback.uri.startswith(("x-sonosapi-stream:", "x-rincon-mp3radio:")):
            return ["Play", "Stop"]
        if not playback.uri:
            return ["Stop"]
        return ["Play", "Pause", "Stop", "Next", "Previous", "Seek", "X_DLNA_SeekTime"]

    def play(self):
        self._call("Play")
        self.coordinator().playback.state = "PLAYING"

    def pause(self):
        self._call("Pause")
        self.coordinator().playback.state = "PAUSED_PLAYBACK"

    def stop(self):
        self._call("Stop")
        self.coordinator().playback.state = "STOPPED"

    def next(self):
        self._call("Next")
        playback = self.coordinator().playback
        playback.queue_position = min(len(playback.queue) or 1, playback.queue_position + 1)

    def previous(self):
        self._call("Previous")
        playback = self.coordinator().playback
        playback.queue_position = max(1, playback.queue_position - 1)

    def seek(self, position=None, **kwargs):
        self._call("Seek")
        hours, minutes, seconds = (int(p) for p in str(position).split(":"))
        self.coordinator().playback.position = hours * 3600 + minutes * 60 + seconds

    def play_uri(self, uri, meta="", start=True, **kwargs):
        self._call("SetAVTransportURI")
        playback = self.coordinator().playback
        playback.uri, playback.metadata = uri, meta
        playback.enqueued_uri, playback.enqueued_metadata = uri, meta
        playback.title = playback.title or "Stream"
        if start:
            playback.state = "PLAYING"

    def get_queue(self, start=0, max_items=100, **kwargs):
        self._call("Browse(queue)")
        return Queue(self.coordinator().playback.queue, start, max_items)

    def clear_queue(self):
        self._call("RemoveAllTracksFromQueue")
        self.coordinator().playback.queue = []

    def add_to_queue(self, item, **kwargs):
        self._call("AddURIToQueue")
        playback = self.coordinator().playback
        playback.queue.append(item)
        # SoCo passes the item as EnqueuedURI, which the speaker keeps.
        playback.enqueued_uri, playback.enqueued_metadata = item.resources[0].uri, item
        return len(playback.queue)

    def add_multiple_to_queue(self, items, container=None, **kwargs):
        """One request per batch, the way SoCo chunks AddMultipleURIsToQueue."""
        self._call("AddMultipleURIsToQueue")
        playback = self.coordinator().playback
        playback.queue.extend(items)
        playback.enqueued_uri, playback.enqueued_metadata = (
            (container.resources[0].uri, container) if container else ("", ""))
        return len(playback.queue)

    def play_from_queue(self, index, start=True):
        self._call("SetAVTransportURI(queue)")
        playback = self.coordinator().playback
        playback.uri = f"x-rincon-queue:{self.uid}#0"
        playback.queue_position = index + 1
        item = playback.queue[index] if index < len(playback.queue) else None
        playback.title = getattr(item, "title", "") or "Track"
        if start:
            playback.state = "PLAYING"

    # -- misc ------------------------------------------------------------
    def get_speaker_info(self, **kwargs):
        self._call("get_speaker_info")
        return {"model_name": self.model, "zone_name": self.player_name,
                "software_version": "90.0"}

    def get_battery_info(self, timeout=3):
        self._call("get_battery_info")
        battery = self._product.get("battery")
        if battery == "missing":
            # SoCo turns the S1 speakers' error status into ConnectionError.
            raise ConnectionError("No battery status page")
        if not battery:
            raise NotSupportedException("No battery")
        return {"Level": self.battery_level, "PowerSource": self.power_source, "Health": "GREEN"}

    def get_sleep_timer(self):
        self._call("GetRemainingSleepTimerDuration")
        return self.coordinator().playback.sleep_timer

    def set_sleep_timer(self, seconds):
        self._call("ConfigureSleepTimer")
        self.coordinator().playback.sleep_timer = seconds


def _timestamp(total):
    return f"{total // 3600}:{total // 60 % 60:02}:{total % 60:02}"


class Favorites:
    """SoCo's ``Favorites``: the household's list, changed through any speaker."""

    def __init__(self, player):
        self.player = player

    def _find(self, favorite):
        wanted = getattr(favorite, "item_id", favorite)
        for item in self.player.household.favorites:
            if item.item_id == wanted:
                return item
        raise SoCoUPnPException("UPnP Error 701 received", error_code="701")

    def rename(self, favorite, new_title):
        self.player._call("UpdateObject")
        item = self._find(favorite)
        item.title = item.reference.title = new_title

    def remove(self, favorite):
        self.player._call("DestroyObject")
        self.player.household.favorites.remove(self._find(favorite))

    def add(self, item, title=None, description=None):
        self.player._call("CreateObject")
        household = self.player.household
        uri = item.resources[0].uri
        if any(f.reference.resources[0].uri == uri for f in household.favorites):
            raise FavoritesAlreadyAddedError("This item is already in the Sonos favorites list")
        if len(household.favorites) >= household.favorites_limit:
            raise FavoritesFullError("The Sonos favorites list is full")
        return household.add_favorite(title or item.title, uri, item.item_class)


class MusicLibrary:
    def __init__(self, player):
        self.player = player

    def get_sonos_favorites(self, complete_result=False, **kwargs):
        self.player._call("get_sonos_favorites")
        return list(self.player.household.favorites)


# ------------------------------------------------------------------- alarms

VALID_RECURRENCE = ("DAILY", "ONCE", "WEEKDAYS", "WEEKENDS")


def is_valid_recurrence(text):
    if text in VALID_RECURRENCE:
        return True
    return (text.startswith("ON_") and len(text) > 3
            and all(c in "0123456" for c in text[3:])
            and len(set(text[3:])) == len(text[3:]))


def build_alarms_module(household, resolve):
    """Return a stand-in for ``soco.alarms`` bound to this household."""

    class Alarm:
        def __init__(self, zone, start_time=None, duration=None, recurrence="DAILY",
                     enabled=True, program_uri=None, program_metadata="",
                     play_mode="NORMAL", volume=20, include_linked_zones=False, **kwargs):
            self.zone = zone
            self.room_uuid = zone.uid if zone else kwargs.get("room_uuid")
            self.start_time = start_time or datetime.time(7, 0)
            self.duration = duration
            self.recurrence = recurrence
            self.enabled = enabled
            self.program_uri = program_uri
            self.program_metadata = program_metadata
            self.play_mode = play_mode
            self.volume = volume
            self.include_linked_zones = include_linked_zones
            self._alarm_id = None

        @property
        def alarm_id(self):
            return self._alarm_id

        def update(self, **kwargs):
            for key, value in kwargs.items():
                setattr(self, key, value)

        def save(self):
            if self.zone is None:
                raise RuntimeError("Cannot save alarm: zone is not set.")
            household.call("SaveAlarm")
            record = {
                "room_uuid": self.zone.uid, "start_time": self.start_time,
                "duration": self.duration, "recurrence": self.recurrence,
                "enabled": self.enabled, "volume": self.volume,
                "program_uri": self.program_uri, "program_metadata": self.program_metadata,
                "play_mode": self.play_mode, "include_linked_zones": self.include_linked_zones,
            }
            if self._alarm_id is None:
                self._alarm_id = str(next(household.alarm_ids))
            record["alarm_id"] = self._alarm_id
            household.alarms[self._alarm_id] = record
            household.alarms_changed(self.zone)
            return self._alarm_id

        def remove(self):
            household.call("DestroyAlarm")
            household.alarms.pop(self._alarm_id, None)
            Alarms().alarms.pop(self._alarm_id, None)
            household.alarms_changed(self.zone)
            self._alarm_id = None

    class Alarms:
        """Like SoCo's: one for the process, and a list is read only when its number is higher."""

        _instance = None

        def __new__(cls):
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance.alarms = {}
                cls._instance.alarms_skipped = {}
                cls._instance._last_alarm_list_version = None
                cls._instance.last_uid = None
                cls._instance.last_id = 0
            return cls._instance

        def __iter__(self):
            return iter(list(self.alarms.values()))

        def update(self, zone=None):
            household.call("ListAlarms")
            home = [p.uid for p in household.players if p.home == zone.home]
            number = household.alarm_lists.get(zone.home, 0)
            if self._last_alarm_list_version:
                if number <= self.last_id:
                    return
            self.last_uid, self.last_id = home[0], number
            self._last_alarm_list_version = f"{home[0]}:{number}"
            self.alarms = {}
            self.alarms_skipped = {}
            for alarm_id, record in household.alarms.items():
                zone_for = resolve(record["room_uuid"])
                if zone_for is not None and zone_for.home != zone.home:
                    continue
                alarm = Alarm(zone_for, **{k: v for k, v in record.items()
                                           if k not in ("alarm_id", "room_uuid")})
                alarm.room_uuid = record["room_uuid"]
                alarm._alarm_id = alarm_id
                if zone_for is None:
                    self.alarms_skipped[alarm_id] = alarm
                else:
                    self.alarms[alarm_id] = alarm

        def update_skipped(self, zone):
            for alarm_id, alarm in list(self.alarms_skipped.items()):
                if zone.uid == alarm.room_uuid:
                    alarm.zone = zone
                    self.alarms[alarm_id] = alarm
                    self.alarms_skipped.pop(alarm_id)

    module = types.ModuleType("soco.alarms")
    module.Alarm = Alarm
    module.Alarms = Alarms
    module.is_valid_recurrence = is_valid_recurrence
    module.reset = lambda: setattr(Alarms, "_instance", None)
    return module


# ----------------------------------------------------- fake ``soco`` package

class DidlResource:
    def __init__(self, uri, protocol_info="", **kwargs):
        self.uri = uri
        self.protocol_info = protocol_info


class Queue(list):
    """What SoCo returns for a queue; ``update_id`` changes with what is in it."""

    def __init__(self, tracks, start=0, max_items=100):
        super().__init__(tracks[start:start + max_items])
        self.total_matches = len(tracks)
        self.update_id = hash(tuple(id(track) for track in tracks))


class DidlMusicTrack:
    def __init__(self, title="", parent_id="0", item_id="", resources=(), **kwargs):
        self.title = title
        self.parent_id = parent_id
        self.item_id = item_id
        self.resources = list(resources)
        self.item_class = "object.item.audioItem.musicTrack"


class DidlItem:
    """What SoCo makes of a DIDL item: its title, class and resources."""

    def __init__(self, title="", item_class="object.item", item_id="-1", resources=()):
        self.title = title
        self.item_class = item_class
        self.item_id = item_id
        self.resources = list(resources)


def didl(title, item_class="object.item.audioItem.audioBroadcast"):
    """DIDL-Lite text for one item, as a controller sends it with a URI."""
    return ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
            'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
            f'<item id="-1" parentID="-1" restricted="true"><dc:title>{title}</dc:title>'
            f"<upnp:class>{item_class}</upnp:class></item></DIDL-Lite>")


def from_didl_string(text):
    items = []
    for node in ET.fromstring(text):
        values = {child.tag.rsplit("}", 1)[-1]: child.text for child in node}
        items.append(DidlItem(values.get("title", ""), values.get("class", "object.item"), node.get("id", "-1")))
    return items


def build_soco_module(household):
    """Return a stand-in for the vendored ``soco`` package."""
    module = types.ModuleType("soco")

    def SoCo(ip, port=1400):
        player = next((p for p in household.players if p.ip_address == ip and p.port == port), None)
        if player is None:
            raise OSError(f"No speaker at {ip}:{port}")
        return player

    data_structures = types.ModuleType("soco.data_structures")
    data_structures.DidlResource = DidlResource
    data_structures.DidlMusicTrack = DidlMusicTrack
    data_structures_entry = types.ModuleType("soco.data_structures_entry")
    data_structures_entry.from_didl_string = from_didl_string

    exceptions = types.ModuleType("soco.exceptions")
    exceptions.SoCoUPnPException = SoCoUPnPException
    exceptions.NotSupportedException = NotSupportedException
    exceptions.FavoritesFullError = FavoritesFullError
    exceptions.FavoritesAlreadyAddedError = FavoritesAlreadyAddedError

    module.SoCo = SoCo
    module.config = types.SimpleNamespace(REQUEST_TIMEOUT=3)
    module.data_structures = data_structures
    module.data_structures_entry = data_structures_entry
    module.exceptions = exceptions
    module.discover = lambda **kwargs: [p for p in household.players if p.online]
    return module


def default_household(latency=0.0):
    """A small household that exercises most of the add-on."""
    house = Household(latency=latency)
    living = house.add("Living Room", "Sonos Era 100", ip="192.168.1.10")
    kitchen = house.add("Kitchen", "Sonos Era 100", ip="192.168.1.11")
    house.add("Office", "Sonos Move 2", ip="192.168.1.12")
    house.add("TV Room", "Sonos Arc", ip="192.168.1.13")

    living.playback.state = "PLAYING"
    living.playback.uri = "x-rincon-queue:%s#0" % living.uid
    living.playback.title = "Blue Monday"
    living.playback.artist = "New Order"
    living.playback.duration = 268
    living.playback.position = 42
    living.playback.queue_position = 1
    kitchen.playback.state = "STOPPED"

    house.add_favorite("Test Radio", "x-sonosapi-stream:test?sid=254")
    house.add_favorite("Jazz Playlist", "file:///jazz",
                       "object.container.playlistContainer")
    house.add_alarm(living, start="07:30:00", recurrence="WEEKDAYS", volume=18)
    return house


def product_household(latency=0.0):
    """Every kind of Sonos product the add-on is meant for, set up as people do.

    Soundbars with and without rear speakers and subwoofers, a stereo pair with
    a subwoofer, portables (one of them asleep), a fixed-output Port, an Amp with
    its own subwoofer, a three-room Amp Multi, IKEA's speaker and an S1 speaker.
    """
    house = Household(latency=latency)
    house.home_theater("Living Room", "Sonos Arc Ultra", surrounds="Sonos Era 100", sub="Sonos Sub 4")
    house.home_theater("TV Room", "Sonos Beam Ultra")
    house.home_theater("Den", "Sonos Ray", sub="Sonos Sub Mini")
    house.home_theater("Cinema", "Sonos Arc", surrounds="Sonos One SL", sub="Sonos Sub")
    house.home_theater("Guest Room", "Sonos Beam")
    house.stereo_pair("Bedroom", "Sonos Era 300", sub="Sonos Sub Mini")
    house.add("Kitchen", "Sonos Era 100")
    house.add("Study", "Sonos Five")
    house.add("Lobby", "Sonos Era 100 Pro")
    house.add("Bathroom", "Sonos One")
    house.add("Bookshelf", "SYMFONISK Bookshelf")
    house.add("Attic", "Sonos Play:5")
    patio = house.add("Patio", "Sonos Move 2")
    patio.power_source = "SONOS_CHARGING_RING"
    house.add("Garden", "Sonos Move")
    house.add("Beach Bag", "Sonos Roam 2").battery_level = 46
    house.add("Balcony", "Sonos Roam")
    asleep = house.add("Garage", "Sonos Roam SL")
    asleep.online = False
    hifi = house.add("Hi-Fi", "Sonos Port")
    hifi._values.update(fixed_volume=True, volume=100)
    house.add("Record Player", "Sonos Connect")
    house.add("Terrace", "Sonos Amp")
    house.multi_zone(["Zone 1", "Zone 2", "Zone 3"])

    living = house.find("Living Room")
    living.playback.state = "PLAYING"
    living.playback.uri = f"x-sonos-htastream:{living.uid}:spdif"
    kitchen = house.find("Kitchen")
    kitchen.playback.state = "PLAYING"
    kitchen.playback.uri = "x-sonosapi-stream:test?sid=254"
    kitchen.playback.title = "Test Radio"
    house.add_favorite("Test Radio", "x-sonosapi-stream:test?sid=254")
    house.add_alarm(house.find("Bedroom"), start="06:45:00", recurrence="WEEKDAYS", volume=15)
    return house
