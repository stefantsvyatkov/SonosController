"""Worker-side favorites, sleep timer, and alarm workflows."""

import copy
import logging
import queue
from datetime import time

from .i18n import _
from .library import key
from .media import spoken
from .playback import select_and_play, selected_uri, source_identity
from .util import around, valid_url
from . import vendors

log = logging.getLogger(__name__)

__all__ = ["valid_url", "favorites", "Favorites", "History", "SleepTimer", "AlarmMenu",
           "parse_alarm", "alarm_mode_supported", "play_favorite", "find_favorite",
           "enqueued", "keep"]


def playable_favorite(item):
    try:
        reference = item.reference
        resources = reference.resources
        kind = reference.item_class.lower()
        return bool(resources and resources[0].uri and (
            kind.startswith("object.item.audioitem") or
            kind.startswith("object.container.album") or
            kind.startswith("object.container.playlistcontainer")))
    except Exception:
        # SoCo raises an error of its own for a favorite whose description is
        # missing or broken: that one is left out, and the others stay.
        log.debug("A Sonos favorite could not be read", exc_info=True)
        return False


def favorites(player):
    return [item for item in player.music_library.get_sonos_favorites(complete_result=True)
            if playable_favorite(item)]


def favorite_uri(favorite):
    return favorite.reference.resources[0].uri


def find_favorite(player, uri):
    """The Sonos favorite a history entry points at, if the household still has it."""
    for favorite in favorites(player):
        if favorite_uri(favorite) == uri:
            return favorite
    raise RuntimeError(_("This Sonos favorite is no longer available."))


#: A room's own inputs and other apps' sessions: nothing a favorite could start again.
LIVE_SOURCES = ("x-sonos-htastream:", "x-rincon-stream:", "x-rincon:", "x-sonos-vli:", "x-sonos-airplay:",
                "x-rincon-queue:")

#: Seconds a speaker has to report what its queue was filled from.
EVENT_WAIT = 5


def enqueued(player):
    """What the queue was filled from (an album, a playlist or a song): its URI and metadata.

    Only a speaker's events carry it, so this subscribes, reads the first event and leaves.
    """
    subscription = player.avTransport.subscribe(requested_timeout=60, auto_renew=False)
    try:
        variables = subscription.events.get(timeout=EVENT_WAIT).variables
    except queue.Empty:
        raise RuntimeError(_("Could not identify the audio in the queue. Check firewall access for NVDA.")) from None
    finally:
        subscription.unsubscribe(strict=False)
    uri = variables.get("enqueued_transport_uri") or ""
    if not uri or uri.startswith("x-rincon-queue:"):
        raise RuntimeError(_("Could not find out which album or playlist is playing."))
    return uri, variables.get("enqueued_transport_uri_meta_data") or ""


def keep(player, uri, metadata):
    """Shift+F for what Sonos plays: add it to Sonos favorites, as the Sonos app would."""
    if not uri:
        raise RuntimeError(_("Nothing is selected in this room."))
    if uri.startswith(LIVE_SOURCES):
        raise RuntimeError(_("This source cannot be added to favorites."))
    identity = source_identity(uri)
    for favorite in favorites(player):
        if source_identity(favorite_uri(favorite)) == identity:
            return _("{title} is already a Sonos favorite.").format(title=favorite.title)
    soco = vendors.soco()
    if isinstance(metadata, str):
        # Metadata from GetMediaInfo is text; from an event, SoCo has read it already.
        try:
            items = soco.data_structures_entry.from_didl_string(metadata) if metadata else []
        except Exception:
            items = []
        metadata = items[0] if items else None
    if metadata is None or not getattr(metadata, "title", ""):
        # Started by an app that said nothing about it: there is no name to keep it by.
        raise RuntimeError(_("This source cannot be added to favorites."))
    protocol = next((r.protocol_info for r in getattr(metadata, "resources", None) or ()
                     if getattr(r, "protocol_info", "")), "")
    metadata.resources = [soco.data_structures.DidlResource(
        uri=uri, protocol_info=protocol or uri.split(":", 1)[0] + ":*:*:*")]
    title = spoken(metadata.title)
    try:
        player.favorites.add(metadata)
    except soco.exceptions.FavoritesAlreadyAddedError:
        return _("{title} is already a Sonos favorite.").format(title=title)
    except soco.exceptions.FavoritesFullError:
        raise RuntimeError(_("Sonos favorites are full. Remove some first.")) from None
    return _("Added {title} to Sonos favorites.").format(title=title)


def title_of(item):
    return item["title"] if isinstance(item, dict) else item.title


class EntryList:
    """A list of the add-on's own entries: Local favorites or the history."""

    #: Which of the library's lists this is.
    list_name = "history"

    def entries(self):
        return self.library.favorites if self.list_name == "favorites" else self.library.history

    def items(self):
        return self.entries()

    def name(self, entry):
        """Which list the selected entry belongs to, for the question before removing it."""
        return self.list_name

    def wanted(self, entry):
        """What finds the entry again after a dialog, whatever it is called by then."""
        return key(entry)

    def index(self):
        return 0

    def set_index(self, value):
        pass

    def current(self):
        items = self.items()
        if not items:
            return None
        index = min(self.index(), len(items) - 1)
        self.set_index(index)
        return items[index]

    def empty(self):
        return _("History is empty.")

    def describe(self):
        item = self.current()
        if item is None:
            return self.empty()
        return _("{title}, {position} of {total}").format(
            title=title_of(item), position=self.index() + 1, total=len(self.items()))

    def move(self, delta):
        items = self.items()
        if items:
            self.set_index((self.index() + delta) % len(items))
        return self.describe()

    def remove(self, wanted):
        if not self.library.remove(self.list_name, wanted):
            raise RuntimeError(_("This item is no longer in the list."))
        return _("Removed. {entry}").format(entry=self.describe())

    def rename(self, wanted, title):
        if not self.library.rename(self.list_name, wanted, title):
            raise RuntimeError(_("This item is no longer in the list."))
        return _("Renamed. {entry}").format(entry=self.describe())


class Favorites(EntryList):
    """F: the household's Sonos favorites and the add-on's Local favorites.

    Left and Right switch between the two sections; each keeps its own place.
    F2 and Delete work in both (the owner's poll of 10 November 2026).  A Sonos
    favorite is shared by everyone in the home, so a change made here is the
    one the Sonos app shows too.
    """

    SONOS, LOCAL = 0, 1
    list_name = "favorites"

    def __init__(self, controller, library):
        self.player = controller.current().coordinator
        self.library = library
        library.load()
        self.sonos = []
        #: The Sonos favorites could not be read; the Local ones need no speaker.
        self.unread = False
        try:
            self.sonos = favorites(self.player)
        except Exception:
            if not library.favorites:
                raise
            log.debug("Sonos favorites could not be read", exc_info=True)
            self.unread = True
        if not self.sonos and not library.favorites:
            raise RuntimeError(_("No favorites."))
        self.section = self.SONOS if self.sonos else self.LOCAL
        self.indexes = [0, 0]

    def items(self):
        return self.sonos if self.section == self.SONOS else self.entries()

    def index(self):
        return self.indexes[self.section]

    def set_index(self, value):
        self.indexes[self.section] = value

    def empty(self):
        if self.section == self.SONOS:
            if self.unread:
                return _("Could not load Sonos favorites. Try again.")
            return _("No Sonos favorites.")
        return _("No local favorites. Shift+F adds what is playing.")

    def heading(self):
        if self.current() is None:
            return self.empty()
        heading = _("Sonos favorites. {entry}") if self.section == self.SONOS else _("Local favorites. {entry}")
        return heading.format(entry=self.describe())

    def switch(self):
        self.section = self.LOCAL if self.section == self.SONOS else self.SONOS
        if self.section == self.SONOS and self.unread:
            try:
                self.sonos = favorites(self.player)
                self.unread = False
            except Exception:
                log.debug("Sonos favorites could not be read", exc_info=True)
        return self.heading()

    def name(self, entry):
        return "favorites" if isinstance(entry, dict) else "sonos"

    def wanted(self, entry):
        return key(entry) if isinstance(entry, dict) else ("sonos-favorite", entry.item_id)

    def remove(self, wanted):
        if wanted[0] != "sonos-favorite":
            return super().remove(wanted)
        self._change_sonos(wanted, self.player.favorites.remove, self.sonos.remove)
        return _("Removed. {entry}").format(entry=self.describe())

    def rename(self, wanted, title):
        if wanted[0] != "sonos-favorite":
            return super().rename(wanted, title)
        self._change_sonos(wanted, lambda favorite: self.player.favorites.rename(favorite, title),
                           lambda favorite: setattr(favorite, "title", title))
        return _("Renamed. {entry}").format(entry=self.describe())

    def _change_sonos(self, wanted, change, note):
        """Change one Sonos favorite, then read the list the way every controller now sees it.

        The change is made by then, so a list that cannot be read again is no
        failure: ``note`` makes the same change in the one that is here.
        """
        favorite = next((f for f in self.sonos if f.item_id == wanted[1]), None)
        if favorite is None:
            raise RuntimeError(_("This item is no longer in the list."))
        try:
            change(favorite)
        except Exception as error:
            # 701: someone removed it in the Sonos app meanwhile.
            if str(getattr(error, "error_code", "")) == "701":
                raise RuntimeError(_("This item is no longer in the list.")) from error
            raise
        self.section = self.SONOS
        try:
            self.sonos = favorites(self.player)
        except Exception:
            log.debug("Sonos favorites could not be read again", exc_info=True)
            note(favorite)
        # A renamed favorite may move in the list; the selection follows it.
        moved = next((i for i, f in enumerate(self.sonos) if f.item_id == wanted[1]), None)
        if moved is not None:
            self.indexes[self.SONOS] = moved


class History(EntryList):
    """H: what the add-on played, newest first."""

    def __init__(self, controller, library):
        self.player = controller.current().coordinator
        self.library = library
        library.load()
        if not library.history:
            raise RuntimeError(_("History is empty."))
        self.position = 0

    def index(self):
        return self.position

    def set_index(self, value):
        self.position = value

    def heading(self):
        return _("History. {entry}").format(entry=self.describe())


def play_favorite(player, favorite, canceled=lambda: False):
    """Play one Sonos favorite on ``player``'s group and say how it went."""
    if not playable_favorite(favorite):
        raise RuntimeError(_("Favorite has no playable URL."))
    reference = favorite.reference
    uri = reference.resources[0].uri
    kind = str(getattr(reference, "item_class", "")).lower()
    player = player.group.coordinator
    if canceled():
        return ""
    broadcast = ("broadcast" in kind or uri.startswith(
        ("x-sonosapi-stream:", "x-sonosapi-radio:", "x-rincon-mp3radio:", "http:", "https:")))
    if broadcast:
        def select():
            player.play_uri(uri, meta=favorite.resource_meta_data, start=False)

        def matches():
            return selected_uri(player, uri)
    else:
        # Never retry AddURIToQueue: a timeout could already have appended the item.
        position = player.add_to_queue(reference)

        def select():
            player.play_from_queue(position - 1, start=False)

        def matches():
            return selected_uri(player, uri, position)
    result = select_and_play(player, select, matches, canceled)
    if result == "starting":
        return _("Starting {title}").format(title=favorite.title)
    if result:
        return _("Playing {title}").format(title=favorite.title)
    return ""


class SleepTimer:
    ROWS = 2

    def __init__(self, controller):
        self.player = controller.current().coordinator
        remaining = self.player.get_sleep_timer()
        self.custom = max(1, min(90, round((remaining or 300) / 60)))
        # A running timer opens on what is left of it, not on "Timer off".
        self.row = 1 if remaining else 0
        self.index = 0
        self.values = [0] + list(range(5, 91, 5))

    def describe(self):
        if self.row:
            if self.custom == 1:
                return _("Custom, 1 minute.")
            return _("Custom, {minutes} minutes.").format(minutes=self.custom)
        value = self.values[self.index]
        return _("Timer off") if value == 0 else _("{minutes} minutes").format(minutes=value)

    def move(self, delta):
        # Wrap like every other list in the add-on rather than stopping silently.
        self.row = (self.row + delta) % self.ROWS
        return self.describe()

    def adjust(self, delta):
        if self.row:
            self.custom = around(self.custom, delta, 1, 90)
            if self.custom == 1:
                return _("1 minute")
            return _("{minutes} minutes").format(minutes=self.custom)
        self.index = around(self.index, delta, 0, len(self.values) - 1)
        return self.describe()

    def apply(self):
        value = self.custom if self.row else self.values[self.index]
        self.player.group.coordinator.set_sleep_timer(value * 60 if value else None)
        if not value:
            return _("Timer off")
        if value == 1:
            return _("Timer, 1 minute")
        return _("Timer, {minutes} minutes").format(minutes=value)


def alarm_mode_supported(context, source):
    """Only identified collections have a meaningful alarm playback order."""
    kind = ""
    if source >= 3:
        kind = getattr(context["favorites"][source - 3].reference, "item_class", "")
    elif source == 0 and context.get("alarm"):
        from xml.etree import ElementTree as ET
        try:
            root = ET.fromstring(context["alarm"].program_metadata or "")
            kind = root.findtext(".//{urn:schemas-upnp-org:metadata-1-0/upnp/}class", "")
        except (ET.ParseError, AttributeError):
            pass
    return kind.lower().startswith(("object.container.album", "object.container.playlistcontainer"))


def parse_alarm(data):
    def clock(text, optional=False):
        if optional and not text.strip():
            return None
        try:
            parts = text.strip().split(":")
            if len(parts) in (2, 3) and all(p.isdigit() for p in parts):
                return time(*map(int, parts))
        except ValueError:
            pass
        raise ValueError(_("Use HH:MM or HH:MM:SS."))

    is_valid_recurrence = vendors.soco_submodule("alarms").is_valid_recurrence
    recurrence = data["recurrence"].strip().upper()
    if not is_valid_recurrence(recurrence):
        raise ValueError(_("Use DAILY, ONCE, WEEKDAYS, WEEKENDS, or ON_0123456 (0 is Sunday)."))
    duration = clock(data["duration"], True)
    if duration is not None and duration == time(0, 0, 0):
        raise ValueError(_("A custom duration must be longer than zero."))
    return dict(start_time=clock(data["time"]), duration=duration,
                recurrence=recurrence, enabled=data["enabled"], volume=int(data["volume"]),
                include_linked_zones=data["linked"], play_mode=data["play_mode"])


def repeat_name(recurrence):
    """An alarm's repeat in the alarm dialog's words, not Sonos's code ("ON_135")."""
    names = {"ONCE": _("Once"), "DAILY": _("Every day"), "WEEKDAYS": _("Weekdays"),
             "WEEKENDS": _("Weekends")}
    if recurrence in names:
        return names[recurrence]
    if recurrence.startswith("ON_") and recurrence[3:].isdigit():
        days = [_("Sunday"), _("Monday"), _("Tuesday"), _("Wednesday"),
                _("Thursday"), _("Friday"), _("Saturday")]
        # In the dialog's order, which is Sonos's: Sunday is 0.
        return ", ".join(days[int(day)] for day in sorted(set(recurrence[3:])) if int(day) < 7)
    return recurrence


def save_alarm(alarm):
    """Save, saying in words why Sonos refused a second alarm like one it has."""
    try:
        alarm.save()
    except Exception as error:
        # 801: the room already has an alarm at that time with that repeat.
        if str(getattr(error, "error_code", "")) == "801":
            raise RuntimeError(_("This room already has an alarm with the same time and repeat settings.")) from error
        raise


class AlarmMenu:
    def __init__(self, controller):
        Alarms = vendors.soco_submodule("alarms").Alarms
        self.controller = controller
        self.player = controller.current().coordinator
        self.store = Alarms()
        self.index = 0
        #: Deleted here. The list is read from one speaker and the alarm deleted on
        #: its own, and the first may still have it for a moment.
        self.deleted = set()
        self.reload()

    def reload(self):
        # The registry is a process-wide singleton, and it takes a new list only
        # when its number is higher.  Another Sonos system counts its own, so the
        # alarms of the first one would stay, and Space and Delete reach them.
        if self.store.last_uid not in {zone.uid for zone in self.player.all_zones}:
            self._forget()
        try:
            self._update()
        except Exception:
            # A stale number from an earlier network would keep rejecting the
            # list.  Forget it once and read again.
            self._forget()
            self._update()
        self.items = sorted((a for a in self.store if a.alarm_id not in self.deleted),
                            key=lambda a: (a.start_time, str(a.alarm_id)))
        self.index = min(self.index, len(self.items))

    def _forget(self):
        # The public setter parses the value it is given, so clear the fields directly.
        self.store._last_alarm_list_version = None
        self.store.last_uid = None
        self.store.last_id = 0
        self.store.alarms = {}
        self.store.alarms_skipped = {}

    def _update(self):
        self.store.update(self.player)
        for room in self.controller.rooms:
            self.store.update_skipped(room)

    def current(self):
        return self.items[self.index] if self.index < len(self.items) else None

    def describe(self):
        alarm = self.current()
        if alarm is None:
            return _("New alarm")
        room = alarm.zone.player_name if alarm.zone else _("Room unavailable")
        state = _("on") if alarm.enabled else _("off")
        return f"{alarm.start_time:%H:%M}, {room}, {state}, {repeat_name(alarm.recurrence)}"

    def move(self, delta):
        self.index = (self.index + delta) % (len(self.items) + 1)
        return self.describe()

    def toggle(self):
        alarm = self.current()
        if alarm is None:
            return _("Enter to create.")
        old = alarm.enabled
        try:
            alarm.enabled = not old
            save_alarm(alarm)
        except Exception:
            alarm.enabled = old
            raise
        return self.describe()

    def editor(self, new=False):
        alarm = None if new else self.current()
        rooms = self.controller.household(self.player)
        if alarm is not None and alarm.zone is None:
            raise RuntimeError(_("Alarm room unavailable."))
        try:
            choices = favorites(self.player)
        except Exception as error:
            raise RuntimeError(_("Could not load alarm sounds. Try again.")) from error
        return {"alarm": alarm, "rooms": rooms, "roomNames": [p.player_name for p in rooms],
                "roomIds": [p.uid for p in rooms],
                "favorites": choices, "favoriteNames": [f.title for f in choices],
                "defaultRoom": self.player.uid}

    def save(self, payload):
        Alarm = vendors.soco_submodule("alarms").Alarm
        data, context = payload
        values = parse_alarm(data)
        room = context["rooms"][data["room"]]
        old = context["alarm"]
        # Work on a copy so a failed save cannot leave the registry holding
        # half-applied values.
        alarm = copy.copy(old) if old is not None else Alarm(room)
        alarm.zone = room
        alarm.room_uuid = room.uid
        source = data["source"]
        if source == 1:
            values.update(program_uri=None, program_metadata="")
        elif source == 2:
            if not valid_url(data["url"]):
                raise ValueError(_("Enter an HTTP or HTTPS audio URL."))
            values.update(program_uri=data["url"].strip(), program_metadata="")
        elif source >= 3:
            favorite = context["favorites"][source - 3]
            values.update(program_uri=favorite.reference.resources[0].uri,
                          program_metadata=favorite.resource_meta_data)
        elif old is None:
            values.update(program_uri=None, program_metadata="")
        alarm.update(**values)
        save_alarm(alarm)
        # Not read again: the list closes now, and it is saved whatever a read would say.
        return _("Alarm saved.")

    def delete(self, alarm_id):
        # Resolve by ID, not the potentially changed list selection.
        alarm = next((a for a in self.items if a.alarm_id == alarm_id), None)
        if alarm is None:
            raise RuntimeError(_("Alarm is no longer available."))
        alarm.remove()
        # Gone from here at once, whether or not the list can be read again: it has
        # no number any more, and Space on it would create it anew.
        self.deleted.add(alarm_id)
        self.items = [a for a in self.items if a is not alarm]
        self.index = min(self.index, len(self.items))
        try:
            self.reload()
        except Exception:
            log.debug("Alarms could not be read again", exc_info=True)
        try:
            return _("Alarm deleted. {entry}").format(entry=self.describe())
        except Exception:
            # The name of the next alarm's room can take a request too.
            log.debug("The next alarm could not be described", exc_info=True)
            return _("Alarm deleted.")
