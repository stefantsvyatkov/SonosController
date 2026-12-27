"""The one place the optional FFmpeg fallback plugs into the layer.

URL playback always tries the speaker first.  Only when Sonos refuses the
format does this look for an FFmpeg and, if one is there, remux or transcode
the stream locally so the speaker can play it.

Nothing is bundled, and nothing is fetched behind the user's back.  When the
speaker refuses a stream that conversion may fix and no FFmpeg is found,
:class:`NeedsFFmpeg` asks the layer to offer the download; declining leaves
playback exactly as it was, with the speaker's refusal reported.
"""

import threading

from . import ffmpeg as ffmpeg_finder
from .i18n import _
from .relay import RelayManager
from .relay_urls import NeedsFFmpeg, play_url  # noqa: F401 (NeedsFFmpeg is for the layer)


class Relay:
    """Runs the local conversion when the machine has a usable FFmpeg."""

    def __init__(self, configured="", finder=None):
        self._configured = configured
        self._finder = finder or ffmpeg_finder.find
        self._lock = threading.Lock()
        self._manager = None
        self._closed = False

    def _find(self):
        """The relay manager, or None when there is no FFmpeg.

        FFmpeg is looked for without holding the lock: a path on a network that
        does not answer takes long, and closing must not wait for it.  Nothing
        found is not remembered, so one installed meanwhile is found next time.
        """
        with self._lock:
            manager = self._manager
        if manager is not None and manager.available:
            return manager
        executable = self._finder(self._configured)
        if executable is None:
            return None
        with self._lock:
            if self._closed:
                raise RuntimeError(_("Local playback stopped."))
            if self._manager is None:
                self._manager = RelayManager(executable)
            else:
                self._manager.executable = executable
            return self._manager

    # -- the layer's interface -------------------------------------------
    def play_url(self, player, url, canceled, progress, addresses=()):
        return play_url(player, url, canceled, progress, self._find, addresses)

    def release(self, player, media):
        """``player`` now plays ``media``: a conversion it was playing before ends."""
        with self._lock:
            manager = self._manager
        if manager is not None:
            manager.release(player, media)

    def close(self):
        with self._lock:
            self._closed = True
            manager, self._manager = self._manager, None
        if manager is not None:
            manager.close()
