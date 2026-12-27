"""Puts the simulated household behind the real add-on inside Windows Sandbox.

The sandbox has no Sonos speakers, and it cannot reach the ones on the house
network either: its network is behind its own virtual switch, so SSDP never
leaves it.  What the sandbox is for is the half the host tests cannot reach -
real NVDA, real wxPython, real speech - so the speakers are the part that gets
simulated, not the screen reader.

The agent stages this module and the emulator's simulator into the add-on's
own folder as ``_sandbox_household.py`` and ``_sandbox_sonos.py``, then appends
four lines to the staged ``vendors.py`` and ``discovery.py`` that call in here
when ``SONOS_SIM`` is set.  Only the staged copy is touched; the add-on in the
repository is never modified, and without the variable these files do nothing.

``SONOS_SIM`` names the household: ``default`` is the one the host tests use,
``empty`` has no speakers at all, for the "No Sonos rooms found" path,
``products`` has one of every kind of Sonos product (``product_household``), and
``media`` is the default one with what the ``media`` scenario needs (``media``).
"""

import http.server
import os
import threading
import time
import types
import urllib.request

from . import _sandbox_sonos as simulator


_household = None
_alarms = None


def household():
    """The one household, built on first use."""
    global _household
    if _household is None:
        if os.environ.get("SONOS_SIM") == "empty":
            _household = simulator.Household()
        elif os.environ.get("SONOS_SIM") == "products":
            _household = simulator.product_household()
        else:
            _household = simulator.default_household()
            if os.environ.get("SONOS_SIM") == "media":
                media(_household)
    return _household


#: Where the ``media`` household has its radio station.
STATION_PORT = 8765


def media(house):
    """A queue to lose, speakers that fetch files, and a station that needs FFmpeg.

    The station is an Ogg stream served in the sandbox, which the speakers
    refuse until FFmpeg is "installed": a stand-in for the download that takes
    five seconds and can be canceled, since what is tested here is the dialog.
    """
    from . import ffmpeg

    installed = []
    living = house.find("Living Room")
    living.playback.queue = [simulator.DidlMusicTrack("Song", resources=[
        simulator.DidlResource("x-file-cifs://nas/song.mp3")])]
    play_uri = simulator.SimPlayer.play_uri
    play_from_queue = simulator.SimPlayer.play_from_queue

    def play(player, uri, meta="", start=True, **kwargs):
        if uri.endswith("/live.ogg") and not installed:
            raise simulator.SoCoUPnPException("Illegal MIME type", "714")
        play_uri(player, uri, meta, start, **kwargs)

    def fetch(player, index, start=True):
        play_from_queue(player, index, start)
        uri = player.coordinator().playback.queue[index].resources[0].uri
        with urllib.request.urlopen(uri, timeout=5) as response:
            response.read()

    def install(progress=None, canceled=lambda: False):
        for step in range(1, 51):
            if canceled():
                raise ffmpeg.Canceled()
            time.sleep(0.1)
            progress(ffmpeg.SIZE * step // 50, ffmpeg.SIZE)
        installed.append(True)

    class Station(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/ogg")
            self.send_header("icy-name", "Test Station")
            self.end_headers()
            self.wfile.write(b"OggS" + bytes(1000))

        def log_message(self, *args):
            pass

    simulator.SimPlayer.play_uri = play
    simulator.SimPlayer.play_from_queue = fetch
    ffmpeg.install = install
    ffmpeg.find = lambda configured="", run=None: None
    house.station = http.server.HTTPServer(("127.0.0.1", STATION_PORT), Station)
    threading.Thread(target=house.station.serve_forever, daemon=True).start()


def addresses():
    """The speakers' addresses, for the add-on's saved-address reconnect."""
    return [player.ip_address for player in household().players]


def patch_vendors(namespace):
    """Replace the private SoCo and ifaddr with the simulator's."""
    global _alarms
    house = household()
    soco = simulator.build_soco_module(house)
    _alarms = simulator.build_alarms_module(
        house, lambda uid: next((p for p in house.players if p.uid == uid), None))
    _alarms.reset()
    ifaddr = types.ModuleType("ifaddr")
    ifaddr.get_adapters = lambda: []

    namespace["load"] = lambda: (soco, ifaddr)
    namespace["soco"] = lambda: soco
    namespace["ifaddr"] = lambda: ifaddr
    namespace["soco_submodule"] = lambda name: (
        _alarms if name == "alarms" else getattr(soco, name))


def patch_discovery(namespace):
    """Answer discovery from the simulator instead of the network.

    SSDP itself is the one thing the sandbox cannot exercise, so it is stubbed
    here exactly as the host emulator stubs it; the saved-address reconnect
    path still runs the add-on's own code.
    """
    house = household()
    namespace["reachable"] = lambda ip, port=1400: any(
        p.ip_address == ip and p.port == port and p.online for p in house.players)
    namespace["discover_rooms"] = lambda soco, timeout=4: [
        player for player in house.players if player.is_visible and player.online]
