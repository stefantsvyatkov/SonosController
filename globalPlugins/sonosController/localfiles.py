"""Serve explicitly selected audio files to Sonos over the local network."""

import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

from .grouping import member_ids
from .i18n import _
from .serving import Server, local_address, new_route
from .util import PLAYING, transient
from . import vendors

#: Refuse folders bigger than this; each batch of 16 is one speaker request.
MAX_FILES = 1000
#: Tracks per AddMultipleURIsToQueue request, as SoCo chunks them.
QUEUE_BATCH = 16
#: How many files or folders stay served, those fetched last.  Which room still
#: plays one is not known for certain (the Sonos app moves music too), and
#: ending it too early would leave that room silent at its next track.
MAX_SHARES = 32
#: How many times, half a second apart, a speaker is asked whether it plays: as
#: long as a station gets, and less for one that is not even starting.
START_CHECKS = 24
STOPPED_CHECKS = 8
#: Tracks per request when a queue is looked through.
QUEUE_PAGE = 100

MIME = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav",
        ".m4a": "audio/mp4", ".aac": "audio/aac", ".ogg": "application/ogg",
        ".wma": "audio/x-ms-wma", ".aif": "audio/aiff", ".aiff": "audio/aiff"}


class QueueInUse(Exception):
    """The room has a queue the files would replace, so the user decides.

    ``state`` is the queue the question is about: an answer holds for it alone.
    """

    def __init__(self, player, entry, state):
        super().__init__()
        self.player = player
        self.entry = entry
        self.state = state
        self.room = player.player_name
        self.members = member_ids(player.group)


def audio_files(path, recursive=False, canceled=lambda: False):
    path = os.path.realpath(path)
    if os.path.isfile(path):
        files = [path]
    elif os.path.isdir(path):
        files = []
        for directory, dirs, names in os.walk(path, followlinks=False):
            # A whole disk, or one folder on a slow network, takes minutes to walk.
            if canceled():
                return []
            dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(directory, d))) if recursive else []
            for name in names:
                if canceled():
                    return []
                candidate = os.path.join(directory, name)
                if os.path.splitext(name)[1].lower() in MIME and not os.path.islink(candidate):
                    if len(files) >= MAX_FILES:
                        raise RuntimeError(
                            _("Select a folder containing no more than {count} audio files.").format(
                                count=MAX_FILES))
                    files.append(candidate)
    else:
        raise RuntimeError(_("File or folder not found."))
    files = [f for f in files if not canceled() and os.path.splitext(f)[1].lower() in MIME and os.path.getsize(f) > 0]
    if canceled():
        return []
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


class Share:
    """The files of one file or folder that was played."""

    def __init__(self, entry):
        self.entry = entry
        self.files = {}
        self.requested = set()

    def was_requested(self):
        """Whether a speaker has fetched any of them.

        Not the first in particular: a room with Shuffle on puts the queue in an
        order of its own, and starts with another file.
        """
        return bool(self.requested)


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
                share = owner.find(self.path, fetched=body)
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

    def find(self, url, fetched=False):
        """What the address belongs to, or None when it is not served any more."""
        route = urlsplit(url).path
        with self.lock:
            share = next((share for share in self.shares if route in share.files), None)
            if share is not None and fetched:
                self.shares = [other for other in self.shares if other is not share] + [share]
            return share

    def prepare(self, entry, paths, canceled=lambda: False):
        """Give ``paths`` addresses; returns the share, not yet served, and an address and type for each."""
        share = Share(entry)
        address, port = self.server.server_address
        served = []
        for path in paths:
            if canceled():
                break
            filename = os.path.realpath(path)
            mime = MIME.get(os.path.splitext(filename)[1].lower())
            if mime is None or not os.path.isfile(filename):
                raise RuntimeError(_("Unsupported audio file."))
            route = new_route(os.path.basename(filename))
            share.files[route] = (filename, mime)
            served.append((f"http://{address}:{port}{route}", mime))
        return share, served

    def serve(self, share):
        """Start answering for ``share``; past the limit, what was not fetched for the longest ends."""
        with self.lock:
            self.shares = self.shares[1 - MAX_SHARES:] + [share]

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

    def queue(self, player):
        """What ``player``'s queue is, and whether replacing it loses nothing.

        It does not when the queue is empty or holds only files played from here.
        """
        try:
            page = player.get_queue(0, QUEUE_PAGE)
            first, seen = page.update_id, len(page)
            # The first track that is somebody else's settles it.
            while all(self.entry(track.resources[0].uri) is not None for track in page):
                if seen >= page.total_matches:
                    return (player.uid, first), True
                page = player.get_queue(seen, QUEUE_PAGE)
                if not page or page.update_id != first:
                    break
                seen += len(page)
            # The newest one: a queue that changed meanwhile is another queue.
            return (player.uid, page.update_id), False
        except Exception as error:
            if transient(error):
                raise
            # Something in it SoCo cannot read is not the add-on's.  Which queue
            # it is can still be told, without reading what is in it.
            answer = player.contentDirectory.Browse([
                ("ObjectID", "Q:0"), ("BrowseFlag", "BrowseDirectChildren"), ("Filter", "*"),
                ("StartingIndex", 0), ("RequestedCount", 1), ("SortCriteria", "")])
            return (player.uid, int(answer["UpdateID"])), False

    def play(self, player, entry, canceled=lambda: False, agreed=None):
        """Replace the queue of ``player``'s group with a file or a folder and play it.

        Raises :class:`QueueInUse` when there is a queue to lose, unless it is
        the one the user ``agreed`` to replace.
        """
        structures = vendors.soco().data_structures
        DidlMusicTrack = structures.DidlMusicTrack
        DidlResource = structures.DidlResource
        paths = audio_files(entry["path"], entry.get("recursive", False), canceled)
        if canceled():
            return ""
        player = player.group.coordinator
        server = self.server_for(player)
        share, served = server.prepare(entry, paths, canceled)
        if canceled():
            return ""
        items = [DidlMusicTrack(title=os.path.splitext(os.path.basename(path))[0], parent_id="0", item_id=url,
                                resources=[DidlResource(uri=url, protocol_info=f"http-get:*:{mime}:*")])
                 for path, (url, mime) in zip(paths, served)]
        # Looked at last, so that nothing slow stands between this and the change.
        state, ours = self.queue(player)
        if canceled():
            return ""
        if not ours and state != agreed:
            raise QueueInUse(player, entry, state)
        added = 0
        try:
            player.clear_queue()
            server.serve(share)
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
            for attempt in range(START_CHECKS):
                if canceled():
                    return ""
                state = player.get_current_transport_info().get("current_transport_state")
                if state == "PLAYING" and share.was_requested():
                    if len(items) == 1:
                        return _("Playing {title}").format(title=items[0].title)
                    return _("Playing {count} files.").format(count=len(items))
                if attempt + 1 >= STOPPED_CHECKS and state not in PLAYING:
                    break
                time.sleep(0.5)
        except Exception as error:
            blocked = added and not share.was_requested()
            failure = (_("Local playback failed. Check firewall access for NVDA. {count} files added to the queue.")
                       if blocked else _("Local playback failed. {count} files added to the queue."))
            raise RuntimeError(failure.format(count=added)) from error
        # An error, so that what may never have played stays out of the history.
        raise RuntimeError(_("Files added to the queue. Could not confirm playback. "
                             "Check the audio format and firewall settings."))
