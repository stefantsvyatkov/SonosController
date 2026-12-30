"""Cancelable transfer between standalone rooms (including stereo pairs)."""

from .grouping import change, member_ids, never, refresh, wait_for
from .i18n import _
from .util import PLAYING

#: What a room may be doing to receive the music.
FREE = ("STOPPED", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT")


def transport_state(player):
    return player.get_current_transport_info()["current_transport_state"]


def alone(player):
    """Whether a room is on its own and silent.

    Its own transport is asked as well as the topology, which can lag behind:
    a room that is still in the group reports the group's music.
    """
    return (player.group.coordinator.uid == player.uid and member_ids(player.group) == {player.uid}
            and transport_state(player) not in PLAYING)


class Transfer:
    def __init__(self, controller, canceled, began=lambda: None):
        self.controller = controller
        self.canceled = canceled
        self.began = began
        self.source = controller.current().coordinator
        if len(controller.members(self.source.group)) != 1:
            raise RuntimeError(_("Select a room that is not grouped."))
        if transport_state(self.source) not in PLAYING:
            raise RuntimeError(_("Source is not playing."))
        self.description = controller.execute("playing")
        self.targets = []
        home = {p.uid for p in controller.household(self.source)}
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
        joined = leaving = moved = False
        failure = None
        # A Port or Connect at fixed output has no volume to give or take: it
        # reports the full one, and refuses any other.  While a room does not
        # say, nothing is moved: 100 percent could reach a speaker, or the music
        # start in the target at the louder volume it was left at.
        fixed = [self.controller.fixed(room) for room in (self.source, target)]
        if None in fixed:
            raise RuntimeError(_("The speaker did not answer. Try again."))
        volumes = not any(fixed)
        if volumes:
            previous_volume = target.volume
            source_volume = self.source.volume
        try:
            if volumes:
                target.volume = source_volume
            if not self.canceled():
                joined = True  # A timeout can occur after the speaker applied the request.
                self.began()
                if (change(self.canceled, lambda: target.join(self.source), self.source,
                           lambda: target.uid in member_ids(self.source.group))
                        and not self.canceled()):
                    # From here the music moves: it is carried through rather than left
                    # between the two rooms, and a late answer is checked, not repeated.
                    leaving = True
                    change(never, self.source.unjoin, target,
                           lambda: self.source.uid not in member_ids(target.group))
                    moved = True
                    self.controller.select(target.group)
                    self._carry_on(target)
                    return _("Audio transferred to {room}.").format(room=target.player_name)
        except Exception as error:
            failure = error
        if not moved:
            try:
                moved = self._undo(target, joined, leaving)
            except Exception as error:
                raise RuntimeError(_(
                    "Transfer failed. Cleanup could not be confirmed. Check the rooms in the Sonos app."
                )) from (failure or error)
        if not moved and volumes:
            try:
                target.volume = previous_volume
            except Exception as error:
                raise RuntimeError(_(
                    "Transfer failed. Could not restore the destination volume.")) from (failure or error)
        if failure is None:
            return _("Transfer canceled.")
        raise RuntimeError(_(
            "Transfer could not be confirmed. Check playback and grouping in the Sonos app.")) from failure

    @staticmethod
    def _carry_on(target):
        """See that the music goes on in ``target``.

        A stream that cannot be entered in the middle, as a station by HTTPS or
        one converted here, arrives stopped: it is started there, once.
        """
        def playing():
            return transport_state(target) in PLAYING

        def as_it_is(player):
            pass

        try:
            wait_for(never, target, playing, as_it_is, 1.5)
        except RuntimeError:
            change(never, target.play, target, playing, as_it_is)

    def _undo(self, target, joined, leaving):
        """Leave the target on its own and silent, as it was; True when it has the music after all.

        Its old volume may be the louder one, so it comes back only once this is
        certain: anything else raises.  A target that got the music keeps the
        volume it has, and must not be taken out of its own group.
        """
        refresh(target)
        coordinator = target.group.coordinator.uid
        if leaving and coordinator == target.uid:
            return True
        if joined and coordinator in (self.source.uid, target.uid):
            # Also when it seems to be out: the topology can lag behind a join
            # that has just been sent.
            change(never, target.unjoin, target, lambda: alone(target))
        elif not alone(target):
            raise RuntimeError("The destination is in use")
        return False
