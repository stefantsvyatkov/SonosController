"""The emulator: boots the real add-on against fake NVDA and a simulated household."""

import importlib
import os
import queue
import shutil
import types
import sys
import time
from pathlib import Path

from . import fakewx, nvda
from .sonos import build_alarms_module, build_soco_module, default_household

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "globalPlugins.sonosController"

__all__ = ["Session", "Speech", "TrackedQueue", "default_household"]


class TrackedQueue(queue.Queue):
    """A task queue that also reports whether the worker is mid-task.

    ``tasks.empty()`` alone is not enough: the worker has already removed the
    item it is working on, so the emulator would stop waiting too early.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.busy = False

    def get(self, *args, **kwargs):
        self.busy = False
        item = super().get(*args, **kwargs)
        self.busy = True
        return item

    def get_nowait(self):
        # Draining on exit is not the worker starting work, so bypass the hook.
        return queue.Queue.get(self, block=False)


class Speech(list):
    """Everything NVDA was asked to speak, in order."""

    def __init__(self):
        super().__init__()
        self.mark = 0

    def drain(self):
        new = self[self.mark:]
        self.mark = len(self)
        return list(new)

    def last(self):
        return self[-1] if self else ""

    def said(self, fragment):
        return any(fragment.lower() in line.lower() for line in self)


class Session:
    """A running add-on, driven by key presses.

    ``network="sim"`` uses the simulated household.  ``network="real"`` leaves
    the vendored SoCo in place so the add-on talks to speakers on the LAN.
    ``normalize`` is "Normalize computer files" as the configuration keeps it;
    without it nothing is kept, as for a new user.
    """

    def __init__(self, household=None, network="sim", addresses=(), selected="",
                 secure=False, latency=None, normalize=None):
        self.household = household if household is not None else default_household()
        if latency is not None:
            self.household.latency = latency
        self.network = network
        self.speech = Speech()
        self.callafter = queue.Queue()
        self.clipboard = {}
        self.log = nvda.Log()
        self.dialogs = []
        self._modal_handler = None
        self._last_script = None
        self._saved_modules = {}
        self._install(addresses, selected, secure, normalize)

    # ------------------------------------------------------------ set-up
    def _install(self, addresses, selected, secure, normalize):
        modules, self.repeat, self.conf = nvda.build(
            self.speech, self.callafter, self.clipboard, self.log)
        self.wx = fakewx.build(self.callafter)
        modules["wx"] = self.wx
        modules["gui"].mainFrame = fakewx.MainFrame()
        modules["globalVars"].appArgs.secure = secure
        self.responder = self.wx.responder
        self.inputCore = modules["inputCore"]
        self.speech_module = modules["speech"]

        self.config_dir = Path(modules["NVDAState"].WritePaths.configDir)
        for name, module in modules.items():
            self._saved_modules[name] = sys.modules.get(name)
            sys.modules[name] = module

        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        for name in [n for n in sys.modules if n.startswith("globalPlugins")]:
            del sys.modules[name]

        self.conf["sonosController"]["selectedRoom"] = selected
        self.conf["sonosController"]["knownAddresses"] = ",".join(addresses)
        if normalize is not None:
            self.conf["sonosController"]["normalizeFiles"] = normalize

        self.package = importlib.import_module(PACKAGE)
        self.discovery = importlib.import_module(PACKAGE + ".discovery")
        self.vendors = importlib.import_module(PACKAGE + ".vendors")

        if self.network == "sim":
            self._patch_vendors()
            self._patch_discovery()

        # Swap in the tracking queue before the worker thread is created.
        self.package.queue = types.SimpleNamespace(
            Queue=TrackedQueue, Full=queue.Full, Empty=queue.Empty)

        fakewx.Dialog.modal_hook = self._on_modal
        self.plugin = self.package.GlobalPlugin()

    def _patch_vendors(self):
        household = self.household
        soco_module = build_soco_module(household)
        alarms_module = build_alarms_module(
            household, lambda uid: next((p for p in household.players if p.uid == uid), None))
        alarms_module.reset()
        self.alarms_module = alarms_module
        ifaddr_module = type(sys)("ifaddr")
        ifaddr_module.get_adapters = lambda: []

        self.vendors.load = lambda: (soco_module, ifaddr_module)
        self.vendors.soco = lambda: soco_module
        self.vendors.ifaddr = lambda: ifaddr_module
        self.vendors.soco_submodule = lambda name: (
            alarms_module if name == "alarms" else getattr(soco_module, name))

    def _patch_discovery(self):
        household = self.household
        self.discovery.reachable = lambda ip, port=1400: any(
            p.ip_address == ip and p.port == port and p.online for p in household.players)
        self.discovery.discover_rooms = lambda soco, timeout=4: [
            p for p in household.players if p.is_visible and p.online]

    def close(self):
        try:
            self.plugin.terminate()
        except Exception:
            pass
        self.pump()
        fakewx.Dialog.modal_hook = None
        for name, module in self._saved_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        for name in [n for n in sys.modules if n.startswith("globalPlugins")]:
            del sys.modules[name]
        shutil.rmtree(self.config_dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------- modal
    def _on_modal(self, dialog):
        self.dialogs.append(dialog)
        if self._modal_handler is None:
            return fakewx.ID_CANCEL
        handler, self._modal_handler = self._modal_handler, None
        result = handler(dialog)
        if result not in (None, True, fakewx.ID_OK):
            return fakewx.ID_CANCEL
        button = dialog.FindWindowById(fakewx.ID_OK)
        if button is not None and dialog.returncode != fakewx.ID_OK:
            # The dialog's own handler decides: it keeps the dialog open when a
            # field is wrong, and a test then sees nothing saved.
            button.fire(fakewx.EVT_BUTTON)
        return dialog.returncode

    def on_dialog(self, handler):
        """Register a one-shot handler for the next modal dialog."""
        self._modal_handler = handler

    # -------------------------------------------------------------- keys
    def pump(self):
        """Run everything queued with ``wx.CallAfter`` on the main thread."""
        while True:
            try:
                function, args, kwargs = self.callafter.get_nowait()
            except queue.Empty:
                return
            function(*args, **kwargs)

    def settle(self, timeout=15.0):
        """Wait until the worker, the network and the main-thread queue are idle."""
        deadline = time.monotonic() + timeout
        stable = 0
        while time.monotonic() < deadline:
            self.pump()
            idle = (self.plugin.tasks.empty() and not self.plugin.tasks.busy
                    and self.callafter.empty() and self.household.inflight == 0)
            stable = stable + 1 if idle else 0
            if stable >= 4:
                return True
            time.sleep(0.005)
        return False

    def press(self, *keys, settle=True):
        """Send one or more gestures exactly the way NVDA dispatches them."""
        for key in keys:
            gesture = nvda.Gesture(key)
            if self.inputCore.decide_executeGesture.decide(gesture):
                name, script = self.plugin.getScript(gesture)
                self.repeat.note(name, self._last_script)
                self._last_script = name
                if script is not None:
                    script(gesture)
                else:
                    self.speech.append(f"<passed to Windows: {key}>")
                    self._last_script = None
            else:
                self.speech.append(f"<blocked: {key}>")
            if settle:
                self.settle()
        return self.speech.drain()

    def return_focus(self, ancestor="Desktop list", focus="Recycle Bin not selected 1 of 4",
                     own=False, other=False):
        """Give the focus back to the window behind, as Windows does when a dialog closes.

        NVDA handles it as one gainFocus: the foreground event, whose own handler
        stops all speech, the ancestors the focus enters, then the focus; the
        add-on's handler for each runs first.  ``own`` makes it a window of
        NVDA's own process, ``other`` one of a program that was not in front.
        Returns what was spoken.
        """
        obj = types.SimpleNamespace(processID=os.getpid() + (0 if own else 2 if other else 1))
        speech = self.speech_module
        steps = (("foreground", speech.cancelSpeech),
                 ("focusEntered", lambda: speech.speakMessage(ancestor)),
                 ("gainFocus", lambda: speech.speakMessage(focus)))
        for name, nvda_handler in steps:
            handler = getattr(self.plugin, f"event_{name}", None)
            if handler is None:
                nvda_handler()
            else:
                handler(obj, nvda_handler)
        self.settle()
        return self.speech.drain()

    def say(self, *keys):
        """Press keys and return the transcript as one readable block."""
        return "\n".join(self.press(*keys))

    def select_room(self, name):
        """Step Right through the groups until ``name`` is the selected one."""
        for _ in range(len(self.household.players) + 1):
            if name in self.speech.last():
                return self.speech.last()
            self.press("kb:rightArrow")
        raise LookupError(f"Could not select {name!r}; heard {self.speech.last()!r}")

    # ------------------------------------------------------------- state
    @property
    def mode(self):
        plugin = self.plugin
        if plugin.mode:
            prefix = "menu:" if plugin.mode in self.package.MENU_MODES else ""
            return prefix + plugin.mode
        return "layer" if plugin.active else "off"

    @property
    def bound_keys(self):
        return sorted(self.plugin._gestureMap)

    def calls(self):
        return list(self.household.calls)

    def count_calls(self, reset=True):
        total = len(self.household.calls)
        if reset:
            self.household.reset_calls()
        return total
