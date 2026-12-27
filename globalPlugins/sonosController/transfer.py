"""Cancelable transfer between standalone rooms (including stereo pairs)."""

from .grouping import change, member_ids, never, refresh, wait_for
from .i18n import _
from .util import PLAYING

#: What a room may be doing to receive the music.
FREE = ("STOPPED", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT")


def transport_state(player):
    return player.get_current_transport_info()["current_transport_state"]


class Transfer:
    def __init__(self, controller, canceled):
        self.controller = controller
        self.canceled = canceled
        self.source = controller.current().coordinator
        if len(controller.members(self.source.group)) != 1:
            raise RuntimeError(_("Select a room that is not grouped."))
        if transport_state(self.source) not in PLAYING:
            raise RuntimeError(_("Source is not playing."))
        self.description = controller.execute("playing")
        self.targets = []
        home = {p.uid for p in controller.household()}
        for group in controller.groups():
            player = group.coordinator
            if (player.uid == self.source.uid or player.uid not in home
                    or len(controller.members(group)) != 1):
                continue
            if transport_state(player) in FREE:
                self.targets.append(player)
        if not self.targets:
            raise RuntimeError(_("No available rooms."))
        self.index = 0

    def describe(self):
        return _("Transfer from {source} to {target}. {track}. Press Space or Enter to confirm.").format(
            source=self.source.player_name, target=self.targets[self.index].player_name,
            track=self.description)

    def move(self, delta):
        self.index = (self.index + delta) % len(self.targets)
        return self.targets[self.index].player_name

    def commit(self):
        target = self.targets[self.index]
        if self.canceled():
            return _("Transfer canceled.")
        # Recheck eligibility immediately before changing the system.
        refresh(self.source)
        if (target.group.coordinator.uid != target.uid
                or len(self.controller.members(target.group)) != 1
                or transport_state(target) not in FREE
                or self.source.group.coordinator.uid != self.source.uid
                or len(self.controller.members(self.source.group)) != 1):
            raise RuntimeError(_("Rooms have changed. Start the transfer again."))
        if transport_state(self.source) not in PLAYING:
            raise RuntimeError(_("Source is not playing."))
        if self.canceled():
            return _("Transfer canceled.")
        joined = False
        leaving = False
        moved = False
        previous_volume = target.volume
        source_volume = self.source.volume
        try:
            target.volume = source_volume
            if self.canceled():
                target.volume = previous_volume
                return _("Transfer canceled.")
            joined = True  # A timeout can occur after the speaker applied the request.
            if (not change(self.canceled, lambda: target.join(self.source), self.source,
                           lambda: target.uid in member_ids(self.source.group))
                    or self.canceled()):
                change(never, target.unjoin, self.source,
                       lambda: target.uid not in member_ids(self.source.group))
                joined = False
                target.volume = previous_volume
                return _("Transfer canceled.")
            # From here the music moves: it is carried through rather than left
            # between the two rooms, and a late answer is checked, not repeated.
            leaving = True
            change(never, self.source.unjoin, target,
                   lambda: self.source.uid not in member_ids(target.group))
            moved = True
            self.controller.select(target.group)
            wait_for(never, target, lambda: transport_state(target) in PLAYING, lambda player: None)
            return _("Audio transferred to {room}.").format(room=target.player_name)
        except Exception as error:
            if joined and not moved:
                try:
                    refresh(target)
                    coordinator = target.group.coordinator.uid
                    # Do not detach the destination if it already became coordinator.
                    if coordinator == self.source.uid:
                        target.unjoin()
                    # It has the music after all: its volume is the right one now,
                    # and the louder one it had before would come as a shock.
                    moved = leaving and coordinator == target.uid
                except Exception:
                    raise RuntimeError(_(
                        "Transfer failed. Cleanup could not be confirmed. Check the rooms in the Sonos app.")) from error
            if not moved:
                try:
                    target.volume = previous_volume
                except Exception:
                    raise RuntimeError(_(
                        "Transfer failed. Could not restore the destination volume.")) from error
            raise RuntimeError(_(
                "Transfer could not be confirmed. Check playback and grouping in the Sonos app.")) from error
