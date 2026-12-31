"""Local Sonos operations, called exclusively from the worker thread."""

import logging
import time

from .i18n import _
from .media import describe, seconds, spoken
from .serving import served_here
from .util import PAGE_STEP, PLAYING, timestamp, transient

log = logging.getLogger(__name__)

#: How much each volume key changes the group volume.
VOLUME_STEPS = {"up": 1, "down": -1, "pageUp": PAGE_STEP, "pageDown": -PAGE_STEP}

#: Sonos returns these when a transport command does not apply right now.
REJECTED_CODES = ("701", "710", "711")

#: What moves in the current track, and by how many seconds.
SEEKS = {"seekBack": -10, "seekForward": 10}
#: Files: a speaker enters them in the middle with a crackle, which is muted.
CRACKLING = ("http:", "https:", "x-file-cifs:")
#: How long a jump is muted at least, and for how long once the music goes on.
HUSH = 0.4
ENTERED = 0.2
#: How long to wait for a speaker that loads the file, or still plays on before the jump.
LOADING = 12.0
LEAVING = 3.0
#: How far from the place asked for a speaker may say it is.
ARRIVED = 3


class Controller:
    def __init__(self, discover, selected="", remember=lambda uid: None,
                 following=lambda: (0, False)):
        """``following`` takes the jumps waiting next: their sum in seconds, and whether another command waits."""
        self.discover = discover
        self.selected = selected
        self.remember = remember
        self.following = following
        #: The room and the file that was jumped in while it was paused.
        self.entering = None
        #: The rooms muted for a jump just now.  The add-on waits for them as it ends.
        self.muted = []
        self.rooms = []

    def refresh(self):
        self.rooms = sorted(self.discover(timeout=4) or [],
                            key=lambda p: (p.player_name.casefold(), p.uid))
        if not self.rooms:
            raise RuntimeError(_("No Sonos rooms found."))

    def groups(self):
        if not self.rooms:
            self.refresh()
        groups = {}
        failure = None
        # The topology is shared, so the first room that answers serves the
        # rest.  Ask the selected room first: a portable that has gone to sleep
        # must not hold up every command, or stop the others being listed.
        for room in sorted(self.rooms, key=lambda p: p.uid != self.selected):
            try:
                group = room.group
            except Exception as error:
                if not transient(error):
                    raise
                failure = error
                continue
            # Topology can be mid-update, in which case SoCo has no group yet.
            if group is None or group.coordinator is None:
                continue
            groups[group.coordinator.uid] = group
        if not groups:
            if failure is not None:
                raise failure
            raise RuntimeError(_("Room grouping is still updating. Try again."))
        return sorted(groups.values(), key=lambda g: self.label(g).casefold())

    def members(self, group):
        return sorted((p for p in group.members if p in self.rooms and p.is_visible),
                      key=lambda p: p.player_name.casefold())

    def household(self, player):
        """The rooms of ``player``'s own household, out of all that were found.

        Older speakers left on the S1 app are a system of their own: their rooms
        cannot be grouped with the others, and an alarm saved to one would go to
        a list where its number belongs to another alarm.
        """
        uids = {p.uid for p in player.all_zones}
        return [p for p in self.rooms if p.uid in uids]

    def label(self, group):
        return ", ".join(p.player_name for p in self.members(group)) or group.coordinator.player_name

    def current(self, moving=False):
        """The selected room's group.

        A selected room that does not answer is never exchanged for another
        without a word: the volume would go up, or music start, in a room nobody
        chose.  Only opening the layer and Left and Right, which name the room
        they reach, pass ``moving`` and go on from the first one.
        """
        groups = self.groups()
        for group in groups:
            if any(p.uid == self.selected for p in group.members):
                return group
        if not moving:
            room = next((p for p in self.rooms if p.uid == self.selected), None)
            if room is None:
                raise RuntimeError(_("The speaker did not answer. Try again."))
            raise RuntimeError(_("{room}, not responding").format(room=room.player_name))
        group = groups[0]
        self.select(group)
        return group

    def select(self, group):
        self.selected = group.coordinator.uid
        self.remember(self.selected)

    def describe(self, group):
        parts = []
        for p in self.members(group):
            try:
                status = _("{room}, {volume} percent, muted") if p.mute else _("{room}, {volume} percent")
                parts.append(status.format(room=p.player_name, volume=p.volume))
            except Exception as error:
                # A grouped portable that went to sleep still leaves the others to hear.
                if not transient(error):
                    raise
                parts.append(_("{room}, not responding").format(room=p.player_name))
        return "; ".join(parts) or self.label(group)

    # -- seeking ---------------------------------------------------------

    def _seek(self, group, step):
        """Jump ``step`` seconds; rooms that would crackle are muted meanwhile, once for jumps in a row."""
        player = group.coordinator
        source = target = None
        try:
            while step:
                track = player.get_current_track_info()
                uri = str(track.get("uri", ""))
                position, duration = seconds(track.get("position")), seconds(track.get("duration"))
                if target is not None and uri == source:
                    position = target  # The speaker may still report the place before the last jump.
                if (not {"Seek", "X_DLNA_SeekTime"}.intersection(self.transport_actions(player))
                        or position is None or not duration
                        # An MP3 that does not say how long it is; a jump would land near its end.
                        or position > duration + 2):
                    return _("Seeking unavailable.")
                if step > 0 and position >= duration - 1:
                    return ""  # Its end: a jump would only go back.
                if not self.muted and uri.lower().startswith(CRACKLING):
                    if player.get_current_transport_info()["current_transport_state"] in PLAYING:
                        self.entering = None
                        self._hush(group)
                        if self.muted:
                            continue  # The music went on meanwhile, perhaps into the next song.
                    else:
                        self.entering = (player.uid, uri)
                # A key held down repeats faster than a speaker jumps.
                step += self.following()[0]
                source, target = uri, max(0, min(duration - 1, position + step))
                if not self._jump(player, target):
                    return _("Seeking unavailable.")
                step = self._settle(player, uri, target if target < duration - 1 else None) if self.muted else 0
        finally:
            self._unhush()
        # The jump is heard in the music; E says the position to whoever wants it.
        return ""

    @staticmethod
    def _jump(player, target):
        """Ask the speaker to go to ``target``; False when it cannot now."""
        try:
            player.seek(position=timestamp(target))
        except Exception as error:
            if str(getattr(error, "error_code", "")) in REJECTED_CODES:
                return False
            if not transient(error):
                raise
            # A speaker waiting for the file answers late, and jumps all the same.
            time.sleep(0.5)
            position = seconds(player.get_current_track_info().get("position"))
            if position is None or abs(position - target) > ARRIVED:
                raise
        return True

    def _resume(self, group):
        """Play after a jump made in the pause: the crackle comes only now."""
        player = group.coordinator
        self.entering = None
        try:
            self._hush(group)
            self.confirm(player, player.play, PLAYING)
            # A jump that follows at once goes on in the same silence.
            return self._seek(group, self._settle(player)) or _("Play")
        finally:
            self._unhush()

    def _hush(self, group):
        """Mute the group's rooms; one that is muted already stays so, and is not unmuted after."""
        for room in self.members(group):
            try:
                if not room.mute:
                    # Before the request: it may be carried out though the answer is lost.
                    self.muted.append(room)
                    room.mute = True
            except Exception as error:
                if not transient(error) and room in self.muted:
                    self.muted.remove(room)  # It refused, so there is nothing to give back.
                log.debug("%s was not muted for a jump: %r", room.player_name, error)

    def _settle(self, player, source="", target=None):
        """Wait until the music has gone on at ``target``; returns the next jump, if one comes first.

        Another command ends the wait: the sound comes back and it is its turn.
        """
        begun = time.monotonic()
        until = begun + HUSH
        while time.monotonic() < until:
            step, other = self.following()
            if step or other:
                return step
            limit = 0
            try:
                if player.get_current_transport_info()["current_transport_state"] == "TRANSITIONING":
                    limit = LOADING
                elif target is not None:
                    track = player.get_current_track_info()
                    position = seconds(track.get("position"))
                    if track.get("uri") == source and position is not None and abs(position - target) > ARRIVED:
                        limit = LEAVING
            except Exception as error:
                if not transient(error):
                    raise
                limit = LOADING
            now = time.monotonic()
            if now < begun + limit:
                until = max(until, now + ENTERED)
            time.sleep(0.03)
        return 0

    def _unhush(self):
        """Give the sound back, trying more than once: a room must not stay silent."""
        for attempt in range(3):
            for room in list(self.muted):
                try:
                    room.mute = False
                    self.muted.remove(room)
                except Exception as error:
                    log.debug("%s was not unmuted after a jump: %r", room.player_name, error)
            if not self.muted:
                return
            time.sleep(0.5)
        silent, self.muted = self.muted, []
        raise RuntimeError(_("{room}, not responding").format(room=", ".join(r.player_name for r in silent)))

    def execute(self, action):
        if action == "open":
            self.refresh()
            return _("Sonos, {status}").format(status=self.describe(self.current(moving=True)))
        if action in ("left", "right"):
            groups = self.groups()
            current = self.current(moving=True)
            index = next((i for i, g in enumerate(groups)
                          if g.coordinator.uid == current.coordinator.uid), None)
            if index is None:
                raise RuntimeError(_("Room grouping has changed. Try again."))
            group = groups[(index + (1 if action == "right" else -1)) % len(groups)]
            self.select(group)
            return self.describe(group)
        group = self.current()
        player = group.coordinator
        if action in ("elapsed", "remaining"):
            track = player.get_current_track_info()
            position, duration = seconds(track.get("position")), seconds(track.get("duration"))
            if position is None or not duration:
                return _("Track time unavailable.")
            value = position if action == "elapsed" else max(0, duration - position)
            label = _("Elapsed") if action == "elapsed" else _("Remaining")
            return f"{label} {timestamp(value)}"
        if action == "copyTrack":
            track = player.get_current_track_info()
            uri = track.get("uri", "").lower()
            title, artist = spoken(track.get("title")), spoken(track.get("artist"))
            if uri.startswith(("x-sonos-htastream:", "x-rincon-stream:")) or not title:
                return _("Track information cannot be copied.")
            if uri.startswith(("x-sonosapi-stream:", "x-sonosapi-radio:", "x-rincon-mp3radio:")) and not artist:
                return _("Track information cannot be copied.")
            return {"copy": " — ".join(v for v in (title, artist) if v)}
        if action in SEEKS:
            return self._seek(group, SEEKS[action])
        if action == "battery":
            reports = []
            unread = False
            for room in self.members(group):
                try:
                    info = room.get_battery_info(timeout=3)
                except Exception as error:
                    name = type(error).__name__
                    # One silent speaker must not hide the others' batteries.
                    if isinstance(error, TimeoutError) or "Timeout" in name:
                        unread = True
                        continue
                    # An older speaker answers the battery page with an error
                    # status: it has no battery to report.
                    if (name == "NotSupportedException" or isinstance(error, ConnectionError)
                            or "ConnectionError" in name):
                        continue
                    raise
                level = info.get("Level")
                # A Move 2 just switched on reports level 0 from an unknown
                # power source: no reading yet, not an empty battery.
                if str(info.get("PowerSource", "")).upper().startswith("UNKNOWN"):
                    unread = True
                    continue
                if level is not None:
                    power = str(info.get("PowerSource", "")).replace("_", " ").lower()
                    report = (_("{room}, battery {level} percent, power source {source}") if power
                              else _("{room}, battery {level} percent"))
                    reports.append(report.format(room=room.player_name, level=level, source=power))
            if reports:
                return "; ".join(reports)
            return _("Could not read battery level.") if unread else _("Battery information unavailable.")
        if action in VOLUME_STEPS or action == "mute":
            try:
                if action == "mute":
                    group.mute = not group.mute
                    return _("Muted") if group.mute else _("Unmuted")
                volume = group.set_relative_volume(VOLUME_STEPS[action])
                return _("{volume} percent").format(volume=volume)
            except Exception as error:
                # A Port or Connect set to fixed line output refuses volume
                # changes; say why instead of quoting a Sonos error number.
                fixed = self.fixed_rooms(group) if getattr(error, "error_code", None) else []
                if fixed:
                    return _("Fixed volume on {rooms}.").format(rooms=", ".join(fixed))
                raise
        if action == "playPause":
            actions = self.transport_actions(player)
            # A stream still buffering counts as playing: Space then stops it,
            # where saying "Play" again would leave it starting.
            state = player.get_current_transport_info()["current_transport_state"]
            if state in PLAYING:
                self.entering = None  # It was started elsewhere since that jump.
                if "Pause" not in actions or self.converted(player):
                    if "Stop" not in actions:
                        return _("Pause and stop unavailable.")
                    self.confirm(player, player.stop, ("STOPPED",))
                    return _("Stopped")
                self.confirm(player, player.pause, ("PAUSED_PLAYBACK", "STOPPED"))
                return _("Pause")
            if "Play" not in actions:
                return _("Nothing to play. Select music in the Sonos app.")
            if self.entering and self.entering == (player.uid, player.get_current_track_info().get("uri")):
                return self._resume(group)
            self.confirm(player, player.play, PLAYING)
            return _("Play")
        if action in ("previous", "next"):
            if action.capitalize() not in self.transport_actions(player):
                return _("Track skipping unavailable.")
            try:
                getattr(player, action)()
            except Exception as error:
                if str(getattr(error, "error_code", "")) in ("701", "711"):
                    return _("Track skipping unavailable.")
                raise
            return _("Previous track") if action == "previous" else _("Next track")
        if action == "playing":
            track = player.get_current_track_info()
            # The source holds a station's name; the track only what it plays now.
            try:
                media = player.avTransport.GetMediaInfo([("InstanceID", 0)])
            except Exception:
                media = {}
            state = player.get_current_transport_info()["current_transport_state"]
            return describe(track, state.replace("_", " ").lower(), media)
        raise ValueError(_("This Sonos command is unavailable."))

    @staticmethod
    def confirm(player, command, wanted):
        """Send a transport command; a slow answer counts if the speaker obeyed.

        A room just taken out of a group took over three seconds to answer
        Play on the owner's speakers, and played anyway.  Saying "Command
        failed" then would have the user press Space again and stop it.
        """
        try:
            command()
        except Exception as error:
            if not transient(error):
                raise
            time.sleep(0.5)
            if player.get_current_transport_info()["current_transport_state"] not in wanted:
                raise

    @staticmethod
    def converted(player):
        """Whether ``player`` plays a stream FFmpeg converts here, not files in its queue.

        The speaker offers Pause for one, but Play after it asks for the rest of
        the stream, gets it from its start and gives up.  After Stop it plays.
        """
        return served_here(player.avTransport.GetMediaInfo([("InstanceID", 0)]).get("CurrentURI", ""))

    @staticmethod
    def fixed(room):
        """Whether ``room`` is at fixed output; None when there is no clear answer."""
        try:
            return bool(room.fixed_volume)
        except Exception as error:
            # Only an error from the room itself says that it has no such output.
            refused = getattr(error, "error_code", None) and not transient(error)
            return False if refused else None

    def fixed_rooms(self, group):
        return [room.player_name for room in self.members(group) if self.fixed(room)]

    @staticmethod
    def transport_actions(player):
        response = player.avTransport.GetCurrentTransportActions([("InstanceID", 0)])
        return {action.strip() for action in response.get("Actions", "").split(",") if action.strip()}
