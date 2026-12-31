"""Serve explicitly selected audio files to Sonos over the local network."""

import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

from .grouping import member_ids
from .i18n import _
from .leveling import Leveling
from .mp3gain import adjusted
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
#: How many of the following tracks are normalized while one plays.
AHEAD = 2
#: How long the first one may take before playback starts without waiting for it.
FIRST_SECONDS = 6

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
        #: By the path of its address: the file, its type, and whether a FLAC is made of it.
        self.files = {}
        #: The same paths in the order the speaker plays them, as far as it is known.
        self.order = []
        self.requested = set()
        #: How much the level of each MP3 is changed, decided when it is first sent.
        self.steps = {}
        #: Which file was sent for each that a FLAC is made of: the FLAC, or the file itself.
        self.sent = {}

    def was_requested(self):
        """Whether a speaker has fetched any of them.

        Not the first in particular: a room with Shuffle on puts the queue in an
        order of its own, and starts with another file.
        """
        return bool(self.requested)


class AudioServer:
    def __init__(self, address, leveling=None):
        self.leveling = leveling or Leveling(False)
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
                try:
                    filename, mime = owner.source(share, route, self.headers.get("Range") or "bytes=0-")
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
                        owner.prepare_next(share, route)
                        try:
                            for data in owner.content(share, route, file, start, end):
                                self.wfile.write(data)
                        except (OSError, ConnectionError):
                            pass
        self.server = Server(address, Handler, "SonosAudioHTTP")

    def source(self, share, route, wanted):
        """The file to send for ``route``, and its type; ``wanted`` is the range asked for."""
        filename, mime, made = share.files[route]
        if not made:
            return filename, mime
        # Decided once: a speaker asks for the start of a song again and again,
        # and its parts must all be of one file.
        sent = share.sent.get(route)
        if sent is None or not os.path.isfile(sent):
            converted = self.leveling.converted(filename)
            if converted is None and sent is not None and not wanted.strip().startswith("bytes=0-"):
                raise FileNotFoundError(sent)
            sent = converted or filename
            # Only a FLAC is played under this address: anything else is tried again.
            if sent.lower().endswith(".flac"):
                share.sent[route] = sent
        elif sent != filename:
            self.leveling.used(sent)
        return sent, MIME[os.path.splitext(sent)[1].lower()]

    def content(self, share, route, file, start, end):
        """The bytes of a file from ``start`` to ``end``, an MP3 at the level it is normalized to."""
        filename, mime, _made = share.files[route]
        # One level for the whole song, however often the speaker asks for its parts.
        if mime == "audio/mpeg" and share.steps.get(route) != 0 and (
                route in share.steps or self.leveling.adjusts(filename)):
            def steps():
                if route not in share.steps:
                    share.steps.setdefault(route, self.leveling.steps(filename))
                return share.steps[route]

            yield from adjusted(file, start, end, steps)
            return
        share.steps[route] = 0
        file.seek(start)
        left = end - start + 1
        while left > 0:
            data = file.read(min(left, 65536))
            if not data:
                return
            yield data
            left -= len(data)

    def prepare_next(self, share, route):
        """Normalize what plays after ``route``, so that the speaker does not wait for it."""
        if not self.leveling.on or route not in share.order:
            return
        after = share.order.index(route) + 1
        for following in share.order[after:after + AHEAD]:
            self.begin(share, following)

    def begin(self, share, route):
        filename, _mime, made = share.files[route]
        try:
            return self.leveling.start(filename, made) if made or self.leveling.adjusts(filename) else None
        except OSError:
            return None  # Gone meanwhile; the speaker will be told so.

    def find(self, url, fetched=False):
        """What the address belongs to, or None when it is not served any more."""
        route = urlsplit(url).path
        with self.lock:
            share = next((share for share in self.shares if route in share.files), None)
            if share is not None and fetched:
                self.shares = [other for other in self.shares if other is not share] + [share]
            return share

    def prepare(self, entry, paths, canceled=lambda: False, convert=True):
        """Give ``paths`` addresses; returns the share, not yet served, and an address and type for each.

        Without ``convert`` none is announced as the FLAC that is made of it.
        """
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
            name = os.path.basename(filename)
            made = convert and self.leveling.converts(filename)
            if made:
                name, mime = os.path.splitext(name)[0] + ".flac", MIME[".flac"]
            route = new_route(name)
            share.files[route] = (filename, mime, made)
            share.order.append(route)
            served.append((f"http://{address}:{port}{route}", mime))
        return share, served

    def serve(self, share):
        """Start answering for ``share``; past the limit, what was not fetched for the longest ends."""
        with self.lock:
            self.shares = self.shares[1 - MAX_SHARES:] + [share]

    def close(self):
        self.server.close()


class LocalFiles:
    def __init__(self, leveling=None):
        self.leveling = leveling or Leveling(False)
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
        self.leveling.close()

    def server_for(self, player):
        address = local_address(player)
        with self.lock:
            if self.closed:
                raise RuntimeError(_("Local playback stopped."))
            if address not in self.servers:
                self.servers[address] = AudioServer(address, self.leveling)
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

    def make_ready(self, player, server, share, canceled):
        """Normalize what the speaker asks for as it starts; False when the files must go as they are.

        That is the first two tracks: it looks at the second one before it
        starts the first, and does not answer Play until then.
        """
        try:
            page = [urlsplit(track.resources[0].uri).path for track in player.get_queue(0, QUEUE_PAGE)]
        except Exception:
            page = []  # Only a guess at what plays next: the speaker asks for what it wants.
        # Shuffled, the queue has an order of its own.
        if page and page != share.order[:len(page)] and all(route in share.files for route in page):
            share.order = page
        songs = [(server.begin(share, route), share.files[route][2]) for route in share.order[:2]]
        deadline = time.monotonic() + FIRST_SECONDS
        for song, made in songs:
            done = song is not None and self.leveling.wait(song, max(0, deadline - time.monotonic()), canceled)
            # Announced as a FLAC, a track is played only as one.  The second is
            # skipped when it is none, but holds up the first when it is late.
            if made and not (done and (song.file is not None or song is not songs[0][0])):
                return False
        return True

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

        def prepared(convert):
            share, served = server.prepare(entry, paths, canceled, convert)
            return share, [
                DidlMusicTrack(title=os.path.splitext(os.path.basename(path))[0], parent_id="0", item_id=url,
                               resources=[DidlResource(uri=url, protocol_info=f"http-get:*:{mime}:*")])
                for path, (url, mime) in zip(paths, served)]

        share, items = prepared(True)
        if canceled():
            return ""

        def check_queue():
            """Looked at last, so that nothing slow stands between this and the change."""
            state, ours = self.queue(player)
            if not ours and state != agreed and not canceled():
                raise QueueInUse(player, entry, state)

        check_queue()
        if canceled():
            return ""
        added = 0
        try:
            while True:
                player.clear_queue()
                server.serve(share)
                added = 0
                # AddMultipleURIsToQueue takes sixteen tracks per request, so a
                # large folder costs a handful of requests instead of one each.
                for start in range(0, len(items), QUEUE_BATCH):
                    if canceled():
                        return ""
                    batch = items[start:start + QUEUE_BATCH]
                    player.add_multiple_to_queue(batch)
                    added += len(batch)
                ready = not self.leveling.on or self.make_ready(player, server, share, canceled)
                if canceled():
                    return ""
                if ready:
                    break
                # FFmpeg did not manage them: the files go as they are.
                share, items = prepared(False)
                check_queue()  # Somebody else may have added to it meanwhile.
                if canceled():
                    return ""
            try:
                player.play_from_queue(0)
            except Exception as error:
                if not transient(error):
                    raise
                # Late, not refused: its state says what came of it.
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
        except QueueInUse:
            raise
        except Exception as error:
            blocked = added and not share.was_requested()
            failure = (_("Local playback failed. Check firewall access for NVDA. {count} files added to the queue.")
                       if blocked else _("Local playback failed. {count} files added to the queue."))
            raise RuntimeError(failure.format(count=added)) from error
        # An error, so that what may never have played stays out of the history.
        raise RuntimeError(_("Files added to the queue. Could not confirm playback. "
                             "Check the audio format and firewall settings."))
