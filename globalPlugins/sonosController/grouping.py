"""Select the rooms that should retain the source's current playback."""

import time

from .i18n import _
from .util import PLAYING

# Spoken whenever a cancellation lands between two speaker requests.
PARTIAL = _("Grouping canceled. Some changes may remain.")
UNGROUPING_PARTIAL = _("Ungrouping canceled. Some rooms may still be grouped.")


def member_ids(group):
    return {p.uid for p in group.members if p.is_visible}


def refresh(player):
    state = getattr(player, "zone_group_state", None)
    if state is not None:
        state.clear_cache()
        state.poll(player)


def _transient(error):
    return (isinstance(error, (TimeoutError, ConnectionError))
            or "Timeout" in type(error).__name__ or "ConnectionError" in type(error).__name__)


def wait_for(canceled, player, condition, poll=refresh):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if canceled():
            return False
        try:
            poll(player)
            if condition():
                return True
        except Exception as error:
            if not _transient(error):
                raise
        time.sleep(0.2)
    raise RuntimeError(_("Group update could not be confirmed."))


def change(canceled, operation, player, condition, poll=refresh):
    try:
        operation()
    except Exception as error:
        if not _transient(error):
            raise
    # Never repeat a mutation after an ambiguous timeout; verify its effect.
    return wait_for(canceled, player, condition, poll)


def never():
    return False


def break_up(controller, canceled, began=lambda: None):
    """Leave the playing room of the selected group on its own; the others stop.

    ``began`` is called right before the first change to the rooms, here and in
    the grouping and transfer below: from then on the outcome matters even to a
    user who presses Escape.
    """
    source = controller.current().coordinator
    refresh(source)
    others = [p for p in controller.members(source.group) if p.uid != source.uid]
    if not others:
        return _("{room} is not grouped.").format(room=source.player_name)
    playing = source.get_current_transport_info()["current_transport_state"] in PLAYING
    changed = False
    try:
        for room in others:
            if canceled():
                return UNGROUPING_PARTIAL if changed else ""
            changed = True
            began()
            if not change(canceled, room.unjoin, source,
                          lambda: room.uid not in member_ids(source.group)):
                return UNGROUPING_PARTIAL
    except Exception as error:
        if changed:
            raise RuntimeError(_("Could not ungroup the rooms. Some may still be grouped.")) from error
        raise
    controller.select(source.group)
    if playing:
        return _("Rooms ungrouped. {room} keeps playing.").format(room=source.player_name)
    return _("Rooms ungrouped.")


class Grouping:
    def __init__(self, controller, canceled, began=lambda: None):
        self.controller = controller
        self.canceled = canceled
        self.began = began
        self.source = controller.current().coordinator
        if self.source.get_current_transport_info()["current_transport_state"] not in PLAYING:
            raise RuntimeError(_("Select a room that is playing."))
        self.rooms = controller.household(self.source)
        self.refresh(self.source)
        self.original = self.member_ids(self.source.group)
        if not self.original.issubset({p.uid for p in self.rooms}):
            raise RuntimeError(_("Group members unavailable."))
        self.selected = set(self.original)
        self.index = next((i for i, p in enumerate(self.rooms) if p.uid == self.source.uid), 0)

    member_ids = staticmethod(member_ids)
    refresh = staticmethod(refresh)

    def wait_for(self, player, condition):
        return wait_for(self.canceled, player, condition, self.refresh)

    def change(self, operation, player, condition):
        return change(self.canceled, operation, player, condition, self.refresh)

    def describe(self):
        room = self.rooms[self.index]
        state = _("selected") if room.uid in self.selected else _("not selected")
        return f"{room.player_name}, {state}"

    def move(self, delta):
        self.index = (self.index + delta) % len(self.rooms)
        return self.describe()

    def toggle(self):
        uid = self.rooms[self.index].uid
        if uid in self.selected:
            self.selected.remove(uid)
        else:
            self.selected.add(uid)
        return self.describe()

    def commit(self):
        if not self.selected:
            raise RuntimeError(_("Select at least one room. Start grouping again."))
        if self.canceled():
            return _("Grouping canceled.")
        self.refresh(self.source)
        if self.member_ids(self.source.group) != self.original or self.source.group.coordinator.uid != self.source.uid:
            raise RuntimeError(_("Group changed. Open grouping again."))
        changed = False
        try:
            # Add destinations before removing any source, keeping playback alive.
            for room in self.rooms:
                if room.uid in self.selected - self.original:
                    if self.canceled():
                        return PARTIAL if changed else _("Grouping canceled.")
                    changed = True
                    self.began()
                    if not self.change(lambda: room.join(self.source), self.source,
                                       lambda: room.uid in self.member_ids(self.source.group)):
                        return PARTIAL
            removed = [p for p in self.rooms if p.uid in self.original - self.selected]
            # The coordinator leaves last so the retained rooms inherit playback.
            removed.sort(key=lambda p: p.uid == self.source.uid)
            for room in removed:
                if self.canceled():
                    return PARTIAL if changed else _("Grouping canceled.")
                changed = True
                self.began()
                retained = next(p for p in self.rooms if p.uid in self.selected)
                if not self.change(room.unjoin, retained,
                                   lambda: room.uid not in self.member_ids(retained.group)):
                    return PARTIAL
            target = next(p for p in self.rooms if p.uid in self.selected)
            if not self.wait_for(target, lambda: self.member_ids(target.group) == self.selected):
                return PARTIAL
            self.controller.select(target.group)
            return _("Playing rooms: {rooms}").format(rooms=", ".join(
                p.player_name for p in self.rooms if p.uid in self.selected))
        except Exception as error:
            if changed:
                raise RuntimeError(_("Grouping failed. Some changes may remain. Check the groups.")) from error
            raise
