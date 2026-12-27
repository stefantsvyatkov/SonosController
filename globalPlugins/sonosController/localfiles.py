"""Serve explicitly selected audio files to Sonos over the local network."""

import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

from .grouping import member_ids
from .i18n import _
from .serving import Holder, Server, local_address, new_route
from . import vendors

#: Refuse folders bigger than this; each batch of 16 is one speaker request.
MAX_FILES = 1000
#: Tracks per AddMultipleURIsToQueue request, as SoCo chunks them.
QUEUE_BATCH = 16
#: How many things played earlier stay served: one for each room that may still
#: be playing its own files.
MAX_SHARES = 16

MIME = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav",
        ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "application/ogg",
        ".wma": "audio/x-ms-wma", ".aif": "audio/aiff", ".aiff": "audio/aiff"}


class QueueInUse(Exception):
    """The room has a queue the files would replace, so the user decides."""

    def __init__(self, player, entry):
        super().__init__()
        self.player = player
        self.entry = entry
        self.room = player.player_name
        self.members = member_ids(player.group)


def audio_files(path, recursive=False):
    path = os.path.realpath(path)
    if os.path.isfile(path):
        files = [path]
    elif os.path.isdir(path):
        files = []
        for directory, dirs, names in os.walk(path, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(directory, d))) if recursive else []
            for name in names:
                candidate = os.path.join(directory, name)
                if not os.path.islink(candidate) and os.path.splitext(name)[1].lower() in MIME:
                    if len(files) >= MAX_FILES:
                        raise RuntimeError(
                            _("Select a folder containing no more than {count} audio files.").format(
                                count=MAX_FILES))
                    files.append(candidate)
    else:
        raise RuntimeError(_("File or folder not found."))
    files = [f for f in files if os.path.splitext(f)[1].lower() in MIME and os.path.getsize(f) > 0]
    if not files:
        raise RuntimeError(_("No supported audio files found."))
    def order(filename):
        return tuple((1, int(part)) if part.isdigit() else (0, part.casefold())
                     for part in re.split(r"(\d+)", os.path.relpath(filename, path)))
    return sorted(files, key=order)


def byte_range(header, size):
    if header is None:
        return 0, size - 1, False
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or not any(match.groups()) or size == 0:
        raise ValueError("Invalid range")
    start, end = match.groups()
    if not start:
        length = int(end)
        if length <= 0:
            raise ValueError("Invalid suffix")
        return max(0, size - length), size - 1, True
    start = int(start)
    end = min(int(end), size - 1) if end else size - 1
    if start >= size or start > end:
        raise ValueError("Unsatisfiable range")
    return start, end, True


class Share(Holder):
    """The files of one file or folder that was played, and who plays them."""

    def __init__(self, player, entry):
        super().__init__(player)
        self.entry = entry
        self.files = {}
        self.requested = set()

    def was_requested(self, url):
        return urlsplit(url).path in self.requested


class AudioServer:
    def __init__(self, address):
        self.shares = []
        self.lock = threading.Lock()
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(10)
            def log_message(self, *args):
                pass
            def do_HEAD(self):
                self.serve(False)
            def do_GET(self):
                self.serve(True)
            def serve(self, body):
                route = urlsplit(self.path).path
                share = owner.find(self.path)
                if share is None:
                    self.send_error(404)
                    return
                filename, mime = share.files[route]
                try:
                    file = open(filename, "rb")
                except OSError:
                    self.send_error(404)
                    return
                with file:
                    size = os.fstat(file.fileno()).st_size
                    try:
                        start, end, partial = byte_range(self.headers.get("Range"), size)
                    except ValueError:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(206 if partial else 200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(max(0, end - start + 1)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Connection", "close")
                    if partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    if body:
                        share.client = self.client_address[0]
                        share.requested.add(route)
                        file.seek(start)
                        left = end - start + 1
                        try:
                            while left > 0:
                                data = file.read(min(left, 65536))
                                if not data:
                                    break
                                self.wfile.write(data)
                                left -= len(data)
                        except (OSError, ConnectionError):
                            pass
        self.server = Server(address, Handler, "SonosAudioHTTP")

    def find(self, url):
        """What the address belongs to, or None when it is not served any more."""
        route = urlsplit(url).path
        with self.lock:
            return next((share for share in self.shares if route in share.files), None)

    def share(self, player, entry, paths):
        """Serve ``paths`` to the speakers; returns the share and an address and type for each."""
        share = Share(player, entry)
        address, port = self.server.server_address
        served = []
        for path in paths:
            filename = os.path.realpath(path)
            mime = MIME.get(os.path.splitext(filename)[1].lower())
            if mime is None or not os.path.isfile(filename):
                raise RuntimeError(_("Unsupported audio file."))
            route = new_route(os.path.basename(filename))
            share.files[route] = (filename, mime)
            served.append((f"http://{address}:{port}{route}", mime))
        with self.lock:
            self.shares = self.shares[1 - MAX_SHARES:] + [share]
        return share, served

    def forget(self, share):
        with self.lock:
            self.shares = [other for other in self.shares if other is not share]

    def replaced(self, player, share):
        """``share`` has taken the queue of ``player``: what it played before is over.

        What another room plays stays, or its next track would have nothing to
        load.
        """
        with self.lock:
            self.shares = [other for other in self.shares if other is share or not other.held_by(player)]

    def close(self):
        self.server.close()


class LocalFiles:
    def __init__(self):
        self.servers = {}
        self.lock = threading.Lock()
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            servers = list(self.servers.values())
            self.servers.clear()
        for server in servers:
            server.close()

    def server_for(self, player):
        address = local_address(player)
        with self.lock:
            if self.closed:
                raise RuntimeError(_("Local playback stopped."))
            if address not in self.servers:
                self.servers[address] = AudioServer(address)
            return self.servers[address]

    def entry(self, uri):
        """The file or folder the track at ``uri`` was played from, or None."""
        with self.lock:
            servers = list(self.servers.values())
        shares = (server.find(uri) for server in servers)
        return next((share.entry for share in shares if share is not None), None)

    def replaceable(self, player):
        """Whether replacing the queue loses nothing: it is empty, or holds only files played from here."""
        size = player.queue_size
        if size == 0:
            return True
        try:
            first = player.get_queue(0, 1)[0].resources[0].uri
        except Exception:
            return False
        with self.lock:
            servers = list(self.servers.values())
        return any(share is not None and len(share.files) == size
                   for share in (server.find(first) for server in servers))

    def play(self, player, entry, canceled=lambda: False, replace=False):
        """Replace the queue of ``player``'s group with a file or a folder and play it.

        Raises :class:`QueueInUse` when there is a queue to lose and ``replace``
        does not say that the user agreed.
        """
        structures = vendors.soco().data_structures
        DidlMusicTrack = structures.DidlMusicTrack
        DidlResource = structures.DidlResource
        paths = audio_files(entry["path"], entry.get("recursive", False))
        if canceled():
            return ""
        player = player.group.coordinator
        if not replace and not self.replaceable(player):
            raise QueueInUse(player, entry)
        server = self.server_for(player)
        share, served = server.share(player, entry, paths)
        items = [DidlMusicTrack(title=os.path.splitext(os.path.basename(path))[0], parent_id="0", item_id=url,
                                resources=[DidlResource(uri=url, protocol_info=f"http-get:*:{mime}:*")])
                 for path, (url, mime) in zip(paths, served)]
        first = items[0].resources[0].uri
        added = 0
        try:
            if canceled():
                server.forget(share)
                return ""
            player.clear_queue()
            server.replaced(player, share)
            # AddMultipleURIsToQueue takes sixteen tracks per request, so a
            # large folder costs a handful of requests instead of one each.
            for start in range(0, len(items), QUEUE_BATCH):
                if canceled():
                    return ""
                batch = items[start:start + QUEUE_BATCH]
                player.add_multiple_to_queue(batch)
                added += len(batch)
            if canceled():
                return ""
            player.play_from_queue(0)
            for attempt in range(8):
                if canceled():
                    return ""
                state = player.get_current_transport_info()
                if state.get("current_transport_state") == "PLAYING" and share.was_requested(first):
                    if len(items) == 1:
                        return _("Playing {title}").format(title=items[0].title)
                    return _("Playing {count} files.").format(count=len(items))
                time.sleep(0.5)
        except Exception as error:
            blocked = added and not share.was_requested(first)
            failure = (_("Local playback failed. Check firewall access for NVDA. {count} files added to the queue.")
                       if blocked else _("Local playback failed. {count} files added to the queue."))
            raise RuntimeError(failure.format(count=added)) from error
        # An error, so that what may never have played stays out of the history.
        raise RuntimeError(_("Files added to the queue. Could not confirm playback. "
                             "Check the audio format and firewall settings."))
