"""Persistent keyboard layer for local Sonos control."""

import os
import queue
import threading
import time

import config
import globalPluginHandler
import globalVars
import inputCore
import scriptHandler
import speech
import ui
import wx
from logHandler import log
from scriptHandler import script

from .backend import SEEKS, Controller
from .discovery import RoomDiscovery
from .grouping import Grouping, break_up, member_ids, refresh
from .i18n import _
from .leveling import Leveling
from .library import Library, files_entry, sonos_entry, url_entry
from .localfiles import LocalFiles, QueueInUse
from .menus import (AlarmMenu, EntryList, Favorites, History, SleepTimer, enqueued, favorite_uri,
                    find_favorite, keep, play_favorite, title_of)
from .modes import KEYS, MENU_MODES, MODE_ONLY, MODES, ROOM_MODES, TOGGLE
from .playbacksettings import PlaybackSettings
from .relayhooks import NeedsFFmpeg, Relay
from .serving import served_here
from .settings import Settings
from .transfer import Transfer
from .util import PAGE_STEP, transient, valid_url
from . import vendors

CONFIG_SECTION = "sonosController"
CONFIG_SPEC = {
    "selectedRoom": "string(default='')",
    "knownAddresses": "string(default='')",
    # Only needed when FFmpeg is installed somewhere unusual; the add-on
    # otherwise finds the copy it downloaded or the one on PATH.
    "ffmpegPath": "string(default='')",
    # The newer version of FFmpeg the user chose not to download.
    "ffmpegDeclined": "string(default='')",
    # Whether files from this computer are brought to the same loudness.
    "normalizeFiles": "boolean(default=False)",
}
# Registered at import time, before any profile reads the section.
config.conf.spec[CONFIG_SECTION] = CONFIG_SPEC

#: Seconds after one of the add-on's dialogs closes in which the focus going
#: back to the window behind it counts as that return; it takes 35 to 100 ms.
RETURN_WINDOW = 2.0
#: What changes which rooms play together: its outcome is said even to a user
#: who has pressed Escape, since some of it may already have happened.
ROOM_CHANGES = ("groupCommit", "breakUp", "transferCommit")
#: Keys that leave a dialog for another window rather than close it, beside
#: every combination with the Windows key.  Sets, since NVDA sorts the names in
#: a gesture by the alphabet: Windows+D is "d+windows".
SWITCH_WINDOW = ({"alt", "tab"}, {"alt", "shift", "tab"}, {"alt", "escape"}, {"alt", "shift", "escape"},
                 {"control", "escape"})
#: Steps of a value.  A key held down repeats faster than a speaker answers, and
#: the steps left waiting went on raising the volume after it was let go, so a
#: step waits only once.  After another command it counts again: it is for
#: another room or setting.
STEPS = ("up", "down", "pageUp", "pageDown",
         "settingsLeft", "settingsRight", "settingsPageUp", "settingsPageDown")
#: How many commands may wait.  Jumps always may, since they become a single one.
MOST_WAITING = 8


def _saved():
    """The add-on's section of NVDA's base configuration.

    What the add-on remembers belongs to the home, not to a profile: written
    through ``config.conf`` it went to whatever profile the program in front
    had switched on, and was not found at the next start.
    """
    base = config.conf.profiles[0]
    if CONFIG_SECTION not in base:
        base[CONFIG_SECTION] = {}
    return base[CONFIG_SECTION]


def _switches_window(identifier):
    keys = set(identifier.partition(":")[2].split("+"))
    return "windows" in keys or keys in SWITCH_WINDOW


def _normalize(gestures):
    return {inputCore.normalizeGestureIdentifier(key) for key in gestures}


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    # Translators: the category the add-on's commands appear under in NVDA's
    # Input gestures dialog.
    scriptCategory = _("Sonos Controller")

    #: Gestures accepted in the main layer, normalized once at class level.
    _mainGestures = _normalize(key for key, action in KEYS.items()
                               if action not in MODE_ONLY)
    #: Gestures that are the layer's own everywhere, even where they do nothing.
    _heldGestures = _normalize(key for key, action in KEYS.items() if action in MODE_ONLY) | _normalize((TOGGLE,))
    _modeGestures = {name: _normalize(mode.gestures()) for name, mode in MODES.items()}

    def __init__(self):
        super().__init__()
        self.active = False
        self.closed = False
        self.generation = 0
        self.mode = None
        self.tasks = queue.Queue()
        self.stop = threading.Event()
        self.dialogOpen = False
        self.returnUntil = 0.0
        self.returnProcess = None
        self.returned = False
        self.hushed = None
        self.changingRooms = False
        self.library = Library()
        self.transferCancel = threading.Event()
        self.download = None
        self.controller = None
        self.worker = None
        self._inputHookRegistered = False
        settings = _saved()
        # Older installations do not have the address cache yet.
        self.selected = settings.get("selectedRoom", "")
        self.relay = Relay(settings.get("ffmpegPath", ""), declined=settings.get("ffmpegDeclined", ""))
        # Text when it comes from the file as it stands there.
        self.leveling = Leveling(str(settings.get("normalizeFiles", False)).lower() == "true",
                                 lambda value: wx.CallAfter(self._rememberNormalize, value))
        self.localFiles = LocalFiles(self.leveling)
        self.knownAddresses = [address for address in settings.get("knownAddresses", "").split(",")
                               if address]
        if globalVars.appArgs.secure:
            self.clearGestureBindings()
            return
        self.worker = threading.Thread(target=self._work, name="SonosController", daemon=True)
        self.worker.start()
        inputCore.decide_executeGesture.register(self._onGesture)
        self._inputHookRegistered = True

    def _onGesture(self, gesture):
        if self.dialogOpen and self.active and not gesture.isModifier:
            self._keyInDialog(gesture)
        if not self.active or self.closed or self.dialogOpen or gesture.isModifier:
            return True
        identifiers = gesture.normalizedIdentifiers
        if not any(identifier.startswith("kb") for identifier in identifiers):
            return True
        allowed = self._heldGestures | (self._modeGestures[self.mode] if self.mode else self._mainGestures)
        # The toggle may also be on a key of the user's own, from Input gestures.
        # Leaving the layer here would have the script turn it on again.
        if allowed.intersection(identifiers) or getattr(gesture, "script", None) == self.script_toggle:
            return True
        # An unrelated key leaves the layer; a main-layer command inside a mode
        # returns to the layer first and then runs as usual.
        # Its own result says where the user is, so leaving the mode says nothing.
        if self.mode and self._mainGestures.intersection(identifiers):
            self._leaveMode()
        else:
            self.script_exit(None)
        return True

    # -- the return from a dialog ----------------------------------------
    # When one of the add-on's dialogs closes, Windows gives the focus back to
    # the window behind it, and NVDA stops all speech and names that window.
    # That cut the add-on's own result ("Renamed...") 35 to 100 ms in, and
    # named a window the user is not working in while the layer is on (the
    # owner, 3 December 2026: the result first, nothing else). So NVDA is kept
    # quiet for that return alone: its foreground event, the ancestors the
    # focus enters and the focus itself. Braille still follows the focus.

    def _expectReturn(self):
        self.returnUntil = time.monotonic() + RETURN_WINDOW

    def _noReturn(self):
        """Nothing more is expected of the last dialog, and speech is on again.

        Called wherever the layer ends: ``_hush`` counts on a later event to
        turn speech back on, which must not depend on an add-on being unloaded.
        """
        self.returnUntil = 0.0
        self._unhush()

    def _keyInDialog(self, gesture):
        """A key pressed in one of the add-on's dialogs may close it.

        NVDA sees the key before the dialog does, while the return can be
        handled before ShowModal gives control back (Escape in the rename
        dialog, in real NVDA). A key that switches windows is the user leaving
        the dialog, and is said as usual.
        """
        if any(map(_switches_window, gesture.normalizedIdentifiers)):
            self.returnUntil = 0.0
        else:
            self._expectReturn()

    def _returning(self, obj, front=False):
        """Whether ``obj`` is on the way back to the program the dialog opened over.

        Another program that takes the focus in the meantime, by the mouse or on
        its own, is news to the user and is said as usual.  Once the program is
        back in front, the focus inside it may belong to another process (a
        browser's or a store app's), so only ``front`` asks for the same one.
        """
        if not self.active or self.closed or time.monotonic() >= self.returnUntil:
            return False
        process = getattr(obj, "processID", None)
        if process == os.getpid():
            return False
        return self.returnProcess in (None, process) or (self.returned and not front)

    def _noteReturn(self):
        """Remember the program in front before a dialog opens over it."""
        import api
        self.returned = False
        process = getattr(api.getForegroundObject(), "processID", None)
        # One dialog straight after another: the program behind both is the first one's.
        if process != os.getpid():
            self.returnProcess = process

    def _hush(self):
        if self.hushed is None:
            self.hushed = speech.getState().speechMode
            speech.setSpeechMode(speech.SpeechMode.off)
            # For a return that ends without a focus event of its own.
            wx.CallAfter(self._unhush)

    def _unhush(self):
        if self.hushed is not None:
            if speech.getState().speechMode == speech.SpeechMode.off:
                speech.setSpeechMode(self.hushed)
            self.hushed = None

    def event_foreground(self, obj, nextHandler):
        # NVDA's own handler is what stops the speech, so it runs hushed too.
        if self._returning(obj, front=True):
            self.returned = True
            self._hush()
        elif getattr(obj, "processID", None) == os.getpid():
            self._unhush()
        else:
            self._noReturn()
        nextHandler()

    def event_focusEntered(self, obj, nextHandler):
        if self._returning(obj):
            self._hush()
        else:
            self._unhush()
        nextHandler()

    def event_gainFocus(self, obj, nextHandler):
        if not self._returning(obj):
            self._unhush()
            nextHandler()
            return
        self._hush()
        try:
            nextHandler()
        finally:
            self._unhush()

    def _say(self, text):
        self._unhush()
        ui.message(text)

    def _stay(self, generation):
        """Escape or No in a dialog: say where the user is back."""
        if self.closed or not self.active or generation != self.generation:
            return
        if self.mode in MENU_MODES:
            self._enqueue("menuHere")
        else:
            # Translators: said when the user returns to the main Sonos layer.
            self._say(_("Sonos"))

    def _remember(self, uid):
        if not self.closed:
            _saved()["selectedRoom"] = uid

    def _rememberAddresses(self, addresses):
        if not self.closed:
            _saved()["knownAddresses"] = ",".join(addresses)

    def _rememberNormalize(self, value):
        if not self.closed:
            _saved()["normalizeFiles"] = value

    def _canceled(self, generation):
        """A single cancellation test shared by every long worker operation."""
        return lambda: generation != self.generation or self.stop.is_set()

    def _work(self):
        controller = None
        transfer = None
        grouping = None
        settings = None
        menu = None
        while not self.stop.is_set():
            self.changingRooms = False
            item = self.tasks.get()
            if item is None:
                return
            generation, action = item
            payload = None
            if isinstance(action, tuple):
                action, payload = action
            if generation != self.generation:
                continue
            canceled = self._canceled(generation)
            message = None
            try:
                if controller is None:
                    soco, _ifaddr = vendors.load()
                    discovery = RoomDiscovery(soco, self.knownAddresses,
                                              lambda addresses: wx.CallAfter(self._rememberAddresses, addresses))
                    controller = Controller(discovery, self.selected,
                                            lambda uid: wx.CallAfter(self._remember, uid),
                                            self._followingJumps)
                    self.controller = controller
                if action in ("menuFavoritesStart", "menuHistoryStart"):
                    menu = (Favorites if action == "menuFavoritesStart" else History)(controller, self.library)
                    message = menu.heading()
                elif action in ("menuTimerStart", "menuAlarmsStart"):
                    menu = (SleepTimer if action == "menuTimerStart" else AlarmMenu)(controller)
                    opening = _("Sleep timer. {entry}") if action == "menuTimerStart" else _("Alarms. {entry}")
                    message = opening.format(entry=menu.describe())
                elif action.startswith("menu"):
                    if menu is None:
                        continue
                    if action == "menuHere":
                        message = menu.describe()
                    elif isinstance(menu, SleepTimer):
                        if action == "menuEnter":
                            message = menu.apply()
                            menu = None
                            wx.CallAfter(self._finishMode, generation)
                        elif action in ("menuUp", "menuDown"):
                            message = menu.move(1 if action == "menuDown" else -1)
                        elif action in ("menuLeft", "menuRight"):
                            message = menu.adjust(1 if action == "menuRight" else -1)
                        elif action in ("menuPageUp", "menuPageDown"):
                            step = PAGE_STEP if action == "menuPageUp" else -PAGE_STEP
                            message = menu.adjust(step)
                        else:
                            continue
                    elif action in ("menuUp", "menuDown"):
                        message = menu.move(1 if action == "menuDown" else -1)
                    elif action in ("menuPageUp", "menuPageDown"):
                        message = menu.move(PAGE_STEP if action == "menuPageDown" else -PAGE_STEP)
                    elif isinstance(menu, EntryList):
                        if action == "menuEnter":
                            entry = menu.current()
                            if entry is None:
                                message = menu.describe()
                            else:
                                player = controller.current().coordinator
                                menu = None
                                wx.CallAfter(self._finishMode, generation)
                                if isinstance(entry, dict):
                                    message = self._playEntry(controller, player, entry, canceled, generation)
                                else:
                                    message = play_favorite(player, entry, canceled)
                                    if message:
                                        self._record(player, sonos_entry(entry.title, favorite_uri(entry)))
                        elif action in ("menuLeft", "menuRight") and isinstance(menu, Favorites):
                            message = menu.switch()
                        elif action in ("menuDelete", "menuRename"):
                            entry = menu.current()
                            if entry is None:
                                message = menu.describe()
                            elif action == "menuDelete":
                                wx.CallAfter(self._confirmRemove, generation, menu.name(entry),
                                             menu.wanted(entry), title_of(entry))
                                continue
                            else:
                                wx.CallAfter(self._askRename, generation, menu.wanted(entry), title_of(entry))
                                continue
                        elif action == "menuDeleteConfirmed":
                            message = menu.remove(payload[1])
                        elif action == "menuRenamed":
                            message = menu.rename(*payload)
                        elif action == "menuAddFavorite":
                            entry = menu.current()
                            if entry and entry["kind"] == "sonos":
                                # Says so when it is no longer one.
                                find_favorite(menu.player, entry["uri"])
                            message = self._addFavorite(entry) if entry else menu.describe()
                        else:
                            continue
                    elif isinstance(menu, AlarmMenu):
                        if action == "menuSpace":
                            message = menu.toggle()
                        elif action in ("menuEnter", "menuNew"):
                            context = menu.editor(new=action == "menuNew")
                            wx.CallAfter(self._showAlarm, generation, context)
                            continue
                        elif action == "menuSave":
                            message = menu.save(payload)
                            menu = None
                            wx.CallAfter(self._finishMode, generation)
                        elif action == "menuDeleteConfirmed":
                            message = menu.delete(payload)
                        elif action == "menuDelete":
                            alarm = menu.current()
                            if alarm is None:
                                message = _("Select an alarm")
                            else:
                                wx.CallAfter(self._confirmDelete, generation,
                                             alarm.alarm_id, menu.describe())
                                continue
                        else:
                            continue
                    else:
                        continue
                elif action == "localStart":
                    group = controller.current()
                    wx.CallAfter(self._showLocal, generation, group.coordinator,
                                 group.coordinator.player_name, member_ids(group))
                    continue
                elif action == "localPlay":
                    player, entry, members, agreed = payload
                    if "kind" not in entry:
                        # Here rather than in the dialog: a path on a network
                        # that does not answer would hold NVDA up.
                        entry = files_entry(**entry)
                    # Somebody may have grouped the rooms while the dialog was open.
                    refresh(player)
                    if member_ids(player.group) != members:
                        raise RuntimeError(_("Room grouping has changed. Try again."))
                    message = self._playEntry(controller, player, entry, canceled, generation, agreed)
                elif action == "urlStart":
                    urlPlayer = controller.current().coordinator
                    wx.CallAfter(self._showUrl, generation, urlPlayer.player_name, urlPlayer)
                    continue
                elif action == "urlPlay":
                    urlPlayer, url = payload[:2]
                    if not valid_url(url):
                        raise RuntimeError(_("Enter an HTTP or HTTPS audio URL."))
                    message = self._playEntry(controller, urlPlayer, url_entry(url, "".join(payload[2:])),
                                              canceled, generation)
                elif action in ("settingsStart", "playbackSettingsStart"):
                    # An arrow pressed before a refusal is heard must not reach
                    # the room these settings were last opened for.
                    settings = None
                    settings = (PlaybackSettings(controller, self.leveling) if action == "playbackSettingsStart"
                                else Settings(controller))
                    opening = (_("Settings. {setting}. Some settings are unavailable.")
                               if settings.unavailable else _("Settings. {setting}"))
                    message = opening.format(setting=settings.describe())
                elif action.startswith("settings"):
                    if settings is None:
                        continue
                    if action in ("settingsUp", "settingsDown"):
                        message = settings.move(1 if action == "settingsDown" else -1)
                    elif action in ("settingsPageUp", "settingsPageDown"):
                        step = PAGE_STEP if action == "settingsPageUp" else -PAGE_STEP
                        message = settings.adjust(step)
                    else:
                        message = settings.adjust(1 if action == "settingsRight" else -1)
                elif action == "groupStart":
                    grouping = Grouping(controller, self._roomCancel(canceled), self._roomsChange)
                    message = _("Group. {rooms}. Press Space to select, Enter to apply.").format(
                        rooms=grouping.describe())
                elif action.startswith("group"):
                    if grouping is None or grouping.canceled():
                        continue
                    if action == "groupCommit":
                        message = grouping.commit()
                        grouping = None
                        wx.CallAfter(self._finishMode, generation)
                    elif action == "groupToggle":
                        message = grouping.toggle()
                    else:
                        message = grouping.move(1 if action == "groupRight" else -1)
                elif action == "breakUp":
                    message = break_up(controller, canceled, self._roomsChange)
                elif action == "addFavorite":
                    message = self._addPlaying(controller.current().coordinator)
                elif action == "transferStart":
                    transfer = Transfer(controller, self._roomCancel(canceled), self._roomsChange)
                    message = transfer.describe()
                elif action.startswith("transfer"):
                    if transfer is None or transfer.canceled():
                        continue
                    if action == "transferCommit":
                        message = transfer.commit()
                        transfer = None
                        wx.CallAfter(self._finishMode, generation)
                    else:
                        message = transfer.move(1 if action == "transferRight" else -1)
                else:
                    message = controller.execute(action)
            except NeedsFFmpeg as needed:
                # Asking belongs on the main thread, and so does repeating the
                # command once the user has answered.
                wx.CallAfter(self._offerFFmpeg, generation, needed)
                continue
            except QueueInUse as queued:
                wx.CallAfter(self._confirmReplace, generation, queued)
                continue
            except Exception as error:
                # A RuntimeError or ValueError carrying a message is one the
                # add-on raised on purpose and is about to speak: an expected
                # condition, not a fault. NVDA's log is what users are asked to
                # send to developers, so filling it with tracebacks for "No
                # Sonos rooms found." would bury the faults that matter.
                # A speaker that did not answer in time is weather, not a fault,
                # and one that refused with its own error code said why.
                code = getattr(error, "error_code", None)
                silent = transient(error) and code is None
                if isinstance(error, (RuntimeError, ValueError)) and str(error):
                    log.debug("Sonos: %s", error)
                elif silent or code is not None:
                    log.debug("Sonos: %s", error, exc_info=True)
                else:
                    log.exception("Sonos operation failed")
                if action in ("settingsStart", "playbackSettingsStart",
                              "menuFavoritesStart", "menuHistoryStart", "menuTimerStart",
                              "menuAlarmsStart"):
                    if action.startswith("menu"):
                        menu = None
                    wx.CallAfter(self._finishMode, generation)
                if action.startswith("transfer"):
                    transfer = None
                    wx.CallAfter(self._finishMode, generation)
                if action.startswith("group"):
                    grouping = None
                    wx.CallAfter(self._finishMode, generation)
                # A rejected playback command does not invalidate discovered rooms.
                if code is not None:
                    message = _("Command unavailable. Sonos error {code}.").format(code=code)
                elif isinstance(error, (RuntimeError, ValueError)):
                    message = str(error)
                else:
                    message = _("The speaker did not answer. Try again.") if silent else _("Command failed. Try again.")
            if isinstance(message, dict) and "copy" in message:
                wx.CallAfter(self._copyTrack, generation, message["copy"])
            elif message and action in ROOM_CHANGES:
                wx.CallAfter(self._sayOutcome, message)
            elif message:
                wx.CallAfter(self._announce, generation, message)

    def _playEntry(self, controller, player, entry, canceled, generation, agreed=None):
        """Play an address, file, folder or Sonos favorite the add-on keeps, then remember it."""
        kind = entry["kind"]
        if kind == "url":
            try:
                message = self.relay.play_url(
                    player.group.coordinator, entry["url"], canceled,
                    lambda text: wx.CallAfter(self._announce, generation, text),
                    [room.ip_address for room in controller.rooms])
            except NeedsFFmpeg as needed:
                needed.again = ("urlPlay", (player, entry["url"], entry["title"]))
                raise
            if message and entry["title"] == entry["url"]:
                entry = dict(entry, title=getattr(message, "name", "") or entry["url"])
        elif kind == "files":
            if self.leveling.normalize:
                try:
                    self.leveling.tools = self.relay.tools()
                except NeedsFFmpeg as needed:
                    needed.again = ("localPlay", (player, entry, member_ids(player.group), agreed))
                    raise
            message = self.localFiles.play(player, entry, canceled, agreed)
        else:
            favorite = find_favorite(player, entry["uri"])
            message = play_favorite(player, favorite, canceled)
        if message:
            self._record(player, entry)
        return message

    def _record(self, player, entry):
        """Put what started at the top of the history, with the URI the speaker now plays."""
        try:
            media = player.group.coordinator.get_current_media_info().get("uri", "")
        except Exception:
            media = ""
        try:
            self.library.remember(entry, media)
        except OSError:
            log.warning("Sonos: the history could not be saved", exc_info=True)

    def _addPlaying(self, player):
        """Shift+F in the layer: what the add-on started goes to Local favorites, the rest to Sonos favorites.

        What the add-on serves from this computer, a file or a relayed stream,
        plays only while NVDA runs, so it can never be a Sonos favorite.
        """
        media = player.avTransport.GetMediaInfo([("InstanceID", 0)])
        uri, metadata = media.get("CurrentURI", ""), media.get("CurrentURIMetaData", "")
        queued = uri.startswith("x-rincon-queue:")
        source = player.get_current_track_info().get("uri", "") if queued else uri
        ours = served_here(source)
        entry = self.localFiles.entry(source) if ours else None
        if entry:
            entry = self.library.recall(entry)
        elif ours or not queued:
            # Every queue has the same address, so the history knows it only while the add-on's files play.
            entry = self.library.playing(uri)
        if entry and entry["kind"] != "sonos":
            return self._addFavorite(entry)
        if ours:
            raise RuntimeError(_("This source cannot be added to favorites."))
        if queued:
            uri, metadata = enqueued(player)
        return keep(player, uri, metadata)

    def _addFavorite(self, entry):
        if entry["kind"] == "sonos":
            return _("{title} is already a Sonos favorite.").format(title=entry["title"])
        if self.library.add_favorite(entry):
            return _("Added {title} to Local favorites.").format(title=entry["title"])
        return _("{title} is already in Local favorites.").format(title=entry["title"])

    def _roomCancel(self, canceled):
        """Grouping and transfer also stop when the user presses Escape."""
        token = self.transferCancel
        return lambda: token.is_set() or canceled()

    def _finishMode(self, generation):
        if generation == self.generation:
            self.mode = None

    def _copyTrack(self, generation, text):
        if not self.closed and self.active and generation == self.generation:
            import api
            result = api.copyToClip(text)
            self._say(_("Copied") if result is not False else _("Copy failed."))

    def _announce(self, generation, message):
        if message and not self.closed and self.active and generation == self.generation:
            self._say(message)

    def _roomsChange(self):
        """The worker is about to change which rooms play together."""
        self.changingRooms = True

    def _sayOutcome(self, message):
        """What became of a change to the rooms, wherever the user is by now.

        Not left to ``_announce``: Escape between the worker's last look and
        this call would drop the message together with the old generation.
        """
        if not self.closed:
            self._say(message)

    def _submit(self, action):
        if not self.active or self.closed:
            return
        mode = self.mode
        if mode is not None and action != MODES[mode].start:
            translated = MODES[mode].translate(action)
            if translated is None and action not in MODE_ONLY:
                # Nothing in this mode handles the key; fall back to the layer.
                self.script_back(None)
                return
            action = translated or action
        if action in MODE_ONLY:
            return  # Nothing for it to do here.
        if not self._enqueue(action) and action.endswith("Start"):
            self.mode = None

    def _enqueue(self, action):
        if self.closed or not self.active:
            return False
        if action in STEPS and self._waiting(action):
            return True
        # A list, since a command may carry what cannot be looked up in a dictionary.
        if self.tasks.qsize() >= MOST_WAITING and action not in list(SEEKS):
            self._say(_("Sonos is busy."))
            return False
        self.tasks.put_nowait((self.generation, action))
        return True

    def _waiting(self, action):
        with self.tasks.mutex:
            return bool(self.tasks.queue) and self.tasks.queue[-1] == (self.generation, action)

    def _followingJumps(self):
        """Take the jumps waiting next out of the queue; see ``Controller._seek``."""
        step = 0
        with self.tasks.mutex:
            waiting = self.tasks.queue
            while waiting and waiting[0] in [(self.generation, action) for action in SEEKS]:
                step += SEEKS[waiting.popleft()[1]]
            return step, bool(waiting)

    def _drain(self):
        while True:
            try:
                self.tasks.get_nowait()
            except queue.Empty:
                return

    def _unbind(self):
        for key in KEYS:
            try:
                self.removeGestureBinding(key)
            except KeyError:
                pass

    # -- layer control ---------------------------------------------------

    @script(
        # Translators: description of the command that turns the Sonos layer on and off.
        description=_("Turn the Sonos command layer on or off"),
        gesture=TOGGLE,
    )
    def script_toggle(self, gesture):
        if self.active:
            self.script_exit(gesture)
            return
        if self.worker is None:
            return  # In secure mode a key of the user's own can still lead here.
        self.active = True
        self.generation += 1
        if not self.dialogOpen:  # The dialog's keys are its own; the layer's come back as it closes.
            self.bindGestures(KEYS)
        self._say(_("Connecting..."))
        self._submit("open")

    def script_back(self, gesture):
        if self.mode is None:
            self.script_exit(gesture)
            return
        self._leaveMode()
        self._say(_("Sonos"))

    def _leaveMode(self):
        self.transferCancel.set()
        self.mode = None
        self.generation += 1
        self._drain()

    def script_exit(self, gesture):
        changingRooms = self.changingRooms
        self._noReturn()
        self.transferCancel.set()
        self.mode = None
        self.active = False
        self.generation += 1
        self._drain()
        self._unbind()
        wx.CallAfter(self._say,
                     _("Canceling... Sonos off.") if changingRooms else _("Sonos off."))

    # -- main layer commands ---------------------------------------------

    def script_left(self, gesture):
        self._submit("left")

    def script_right(self, gesture):
        self._submit("right")

    def script_up(self, gesture):
        self._submit("up")

    def script_down(self, gesture):
        self._submit("down")

    def script_mute(self, gesture):
        self._submit("mute")

    def script_playPause(self, gesture):
        self._submit("playPause")

    def script_previous(self, gesture):
        self._submit("previous")

    def script_next(self, gesture):
        self._submit("next")

    def script_playing(self, gesture):
        repeat = getattr(scriptHandler, "getLastScriptRepeatCount", lambda: 0)()
        self._submit("copyTrack" if repeat else "playing")

    def script_battery(self, gesture):
        self._submit("battery")

    def script_elapsed(self, gesture):
        self._submit("elapsed")

    def script_remaining(self, gesture):
        self._submit("remaining")

    def script_pageUp(self, gesture):
        self._submit("pageUp")

    def script_pageDown(self, gesture):
        self._submit("pageDown")

    def script_seekBack(self, gesture):
        self._submit("seekBack")

    def script_seekForward(self, gesture):
        self._submit("seekForward")

    def script_localFiles(self, gesture):
        self._submit("localStart")

    def script_url(self, gesture):
        self._submit("urlStart")

    def script_breakUp(self, gesture):
        self._submit("breakUp")

    def script_applyGroup(self, gesture):
        self._submit("applyGroup")

    def script_newAlarm(self, gesture):
        self._submit("newAlarm")

    def script_delete(self, gesture):
        self._submit("delete")

    def script_rename(self, gesture):
        self._submit("rename")

    def script_addFavorite(self, gesture):
        self._submit("addFavorite")

    # -- modes -----------------------------------------------------------

    def _startMode(self, name):
        """Enter a mode, or leave it when its own shortcut is pressed again."""
        if self.mode is not None:
            self.script_back(None)
            return
        if name in ROOM_MODES:
            self.transferCancel = threading.Event()
        self.mode = name
        self._submit(MODES[name].start)

    def script_transfer(self, gesture):
        self._startMode("transfer")

    def script_group(self, gesture):
        self._startMode("group")

    def script_settings(self, gesture):
        self._startMode("settings")

    def script_playbackSettings(self, gesture):
        self._startMode("playbackSettings")

    def script_favorites(self, gesture):
        self._startMode("favorites")

    def script_sleepTimer(self, gesture):
        self._startMode("timer")

    def script_alarms(self, gesture):
        self._startMode("alarms")

    def script_history(self, gesture):
        self._startMode("history")

    # -- dialogs ---------------------------------------------------------

    def _modal(self, generation, callback):
        if self.closed or not self.active or self.dialogOpen or generation != self.generation:
            return
        import gui
        self._noteReturn()
        self.dialogOpen = True
        self._unbind()
        gui.mainFrame.prePopup()
        try:
            callback(gui.mainFrame)
        finally:
            gui.mainFrame.postPopup()
            self.dialogOpen = False
            if self.active and not self.closed:
                self.bindGestures(KEYS)
                self._expectReturn()

    def _showLocal(self, generation, player, room, members):
        def show(parent):
            from .dialogs import LocalFilesDialog
            dialog = LocalFilesDialog(parent, room)
            try:
                if dialog.ShowModal() != wx.ID_OK:
                    self._stay(generation)
                elif generation == self.generation:
                    self._enqueue(("localPlay", (player, dialog.result, members, None)))
            finally:
                dialog.Destroy()
        self._modal(generation, show)

    def _showUrl(self, generation, room, player):
        def show(parent):
            import api
            try:
                clipboard = api.getClipData()
            except Exception:
                clipboard = ""
            initial = clipboard.strip() if valid_url(clipboard) else ""
            dialog = wx.TextEntryDialog(
                parent, _("Audio address"),
                _("Play URL on {room}").format(room=room), initial)
            try:
                while dialog.ShowModal() == wx.ID_OK:
                    url = dialog.GetValue().strip()
                    if valid_url(url):
                        if generation == self.generation:
                            self._enqueue(("urlPlay", (player, url)))
                        break
                    wx.MessageBox(_("Enter an HTTP or HTTPS audio URL."),
                                  _("Invalid URL"), wx.OK | wx.ICON_ERROR, parent)
                else:
                    self._stay(generation)
            finally:
                dialog.Destroy()
        self._modal(generation, show)

    def _showAlarm(self, generation, context):
        def show(parent):
            from .dialogs import AlarmDialog
            dialog = AlarmDialog(parent, context)
            try:
                if dialog.ShowModal() != wx.ID_OK:
                    self._stay(generation)
                elif generation == self.generation:
                    self._enqueue(("menuSave", (dialog.result, context)))
            finally:
                dialog.Destroy()
        self._modal(generation, show)

    def _confirmDelete(self, generation, alarm_id, description):
        def show(parent):
            answer = wx.MessageBox(
                _("Delete {alarm}?").format(alarm=description), _("Delete alarm"),
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, parent)
            if answer != wx.YES:
                self._stay(generation)
            elif generation == self.generation:
                self._enqueue(("menuDeleteConfirmed", alarm_id))
        self._modal(generation, show)

    def _confirmRemove(self, generation, name, wanted, title):
        def show(parent):
            question = {"favorites": _("Remove {title} from Local favorites?"),
                        "sonos": _("Remove {title} from Sonos favorites?")}.get(
                            name, _("Remove {title} from the history?"))
            answer = wx.MessageBox(question.format(title=title), _("Remove"),
                                   wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, parent)
            if answer != wx.YES:
                self._stay(generation)
            elif generation == self.generation:
                self._enqueue(("menuDeleteConfirmed", (name, wanted)))
        self._modal(generation, show)

    def _askRename(self, generation, wanted, title):
        def show(parent):
            dialog = wx.TextEntryDialog(parent, _("Name"), _("Rename"), title)
            try:
                if dialog.ShowModal() != wx.ID_OK:
                    self._stay(generation)
                    return
                if generation != self.generation:
                    return
                name = " ".join(dialog.GetValue().split())
                if name and name != title:
                    self._enqueue(("menuRenamed", (wanted, name)))
                else:
                    self._announce(generation, _("Name not changed."))
            finally:
                dialog.Destroy()
        self._modal(generation, show)

    def _confirmReplace(self, generation, queued):
        """Ask before local files take the place of what the room has in its queue."""
        def show(parent):
            answer = wx.MessageBox(
                _("Replace the current queue in {room}?").format(room=queued.room), _("Local audio"),
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, parent)
            if answer != wx.YES:
                self._stay(generation)
            elif generation == self.generation:
                self._enqueue(("localPlay", (queued.player, queued.entry, queued.members, queued.state)))
        self._modal(generation, show)

    def _declineFFmpeg(self, generation, needed):
        """Go on without the download, and do not ask the same again."""
        from . import ffmpeg
        if needed.reason == needed.STREAM:
            # Declining must not be silent: the user pressed play and is
            # still waiting to hear what happened to the stream.
            self._announce(generation, str(needed))
            return
        if needed.reason == needed.FILES:
            self.leveling.normalize = False
        else:
            self.relay.declined = ffmpeg.VERSION
            if not self.closed:
                _saved()["ffmpegDeclined"] = ffmpeg.VERSION
        if generation == self.generation:
            self._enqueue(needed.again)

    def _offerFFmpeg(self, generation, needed):
        """Offer the FFmpeg something needs, then repeat the command that needed it."""
        def show(parent):
            from . import ffmpeg
            from .dialogs import DownloadDialog
            question = {
                needed.STREAM: _("{problem}\n\nFFmpeg may be able to play this stream. Download FFmpeg ({size} MB)?"),
                needed.FILES: _("Download FFmpeg ({size} MB) to normalize computer files?\n\n"
                                "Choose No to turn this setting off."),
                needed.NEWER: _("A newer version of FFmpeg is available. Download it ({size} MB)?\n\n"
                                "Choose No to keep the current version and skip this update."),
            }[needed.reason]
            if wx.MessageBox(question.format(problem=needed, size=ffmpeg.size_mb()),
                             _("Sonos Controller"), wx.YES_NO | wx.ICON_QUESTION, parent) != wx.YES:
                self._declineFFmpeg(generation, needed)
                return
            if self.closed or generation != self.generation:
                return  # NVDA reloaded the add-on under the question.
            dialog = self.download = DownloadDialog(parent, self._expectReturn)
            try:
                if not dialog.run():
                    self._stay(generation)
                elif dialog.error is None:
                    if generation == self.generation:
                        self._enqueue(needed.again)
                elif isinstance(dialog.error, RuntimeError):
                    self._announce(generation, str(dialog.error))
                else:
                    self._announce(generation, _("Could not install FFmpeg. Try again later."))
            finally:
                self.download = None
                dialog.Destroy()
        self._modal(generation, show)

    # -- shutdown --------------------------------------------------------

    def terminate(self):
        if self.closed:
            return
        self.closed = True
        self.active = False
        self.generation += 1
        self._noReturn()
        self.stop.set()
        self.transferCancel.set()
        if self.download is not None:
            self.download.cancel()
        if self._inputHookRegistered:
            try:
                inputCore.decide_executeGesture.unregister(self._onGesture)
            except Exception:
                log.exception("Could not unregister the Sonos input hook")
            self._inputHookRegistered = False
        self.clearGestureBindings()
        self._drain()
        self.tasks.put_nowait(None)  # A waiting worker always wakes up.
        ending = [threading.Thread(target=self.localFiles.close, name="SonosAudioShutdown", daemon=True),
                  threading.Thread(target=self.relay.close, name="SonosRelayShutdown", daemon=True)]
        for thread in ending:
            thread.start()
        if self.worker is not None and self.worker.is_alive():
            ending.append(self.worker)
        # A request already in flight cannot be interrupted, but every one of
        # these ends on its own thread and nothing it still holds has to be
        # released here.  Together they get one second; waiting longer would
        # only freeze NVDA.
        deadline = time.monotonic() + 1.0
        for thread in ending:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread is self.worker and self.controller is not None and self.controller.muted:
                # Except a room muted for a jump, which would stay silent: it
                # waits for one late answer of the speaker.
                thread.join(timeout=3.0)
            if thread.is_alive():
                log.debug("%s is finishing in the background", thread.name)
        super().terminate()
