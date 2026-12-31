"""Files from this computer brought to about the same loudness before a speaker plays them.

FFmpeg measures each song as broadcasters do (EBU R 128).  An MP3 is then sent
with its own level changed (``mp3gain``); anything else is turned into a FLAC in
a temporary folder, since its level cannot be changed in place.  The files
themselves are never touched, and one that cannot be measured is played as it is.
"""

from collections import OrderedDict
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

from . import mp3gain

log = logging.getLogger(__name__)

#: The loudness every song is brought to, in LUFS, and how close to full scale
#: its loudest sample may come, in dB.  The level Apple's Sound Check uses.
TARGET = -16.0
CEILING = -1.0
#: A very quiet recording is not raised further than this.
LOUDEST_CHANGE = 12.0
#: Below this there is nothing to measure.
SILENCE = -60.0
#: How much of a long recording is measured, in seconds.
MEASURED = 900
#: How long FFmpeg may take for one song, and how long a speaker is kept waiting:
#: it gives a song up after ten seconds and plays the next one.
PROCESS_SECONDS = 30
WAIT_SECONDS = 8.0
#: The same after it once waited in vain: Windows sometimes holds a program up
#: for a minute as it starts, and every song would begin that much late.
LATE_SECONDS = 0.5
#: How old a temporary folder is before nobody can be using it.
LEFT_SECONDS = 24 * 3600
#: Songs measured or converted at the same time.
AT_ONCE = 2
#: Converted songs kept, the ones used last.
KEPT = 8
#: Larger files are played as they are, since converting them would keep the
#: speaker waiting: about fifteen minutes of music.
LOSSLESS = (".flac", ".wav", ".aif", ".aiff")
LARGEST_LOSSLESS = 150 * 1024 * 1024
LARGEST_OTHER = 25 * 1024 * 1024
#: An MP3 is walked through from its start for every part a speaker asks for,
#: which takes a second and a half for this much.
LARGEST_MP3 = 100 * 1024 * 1024


def change(loudness, peak):
    """How many dB louder a song is to be played: never so loud that it is cut off."""
    if loudness <= SILENCE:
        return 0.0
    wanted = TARGET - loudness
    if wanted > 0:
        wanted = max(0.0, min(wanted, LOUDEST_CHANGE, CEILING - peak))
    return wanted


class Song:
    """One file being measured, and converted when it has to be."""

    def __init__(self):
        self.done = threading.Event()
        self.gain = 0.0
        self.file = None


class Leveling:
    def __init__(self, normalize=True, remember=lambda value: None):
        self._normalize = normalize
        self._remember = remember
        #: What runs FFmpeg (``relay.RelayManager``), once one is found.
        self.tools = None
        self.lock = threading.Lock()
        self.gate = threading.BoundedSemaphore(AT_ONCE)
        self.songs = OrderedDict()
        self.measured = {}
        self.late = False
        self.folder = None
        self.closed = False

    # -- the setting -------------------------------------------------------
    @property
    def normalize(self):
        return self._normalize

    @normalize.setter
    def normalize(self, value):
        self._normalize = bool(value)
        self._remember(self._normalize)

    @property
    def on(self):
        return self._normalize and self.tools is not None and not self.closed

    # -- what the file server asks -----------------------------------------
    def converts(self, path):
        """Whether ``path`` is to be sent as a FLAC."""
        extension = os.path.splitext(path)[1].lower()
        if not self.on or extension == ".mp3":
            return False
        return os.path.getsize(path) <= (LARGEST_LOSSLESS if extension in LOSSLESS else LARGEST_OTHER)

    def adjusts(self, path):
        """Whether the level of ``path``, an MP3, is to be changed as it is sent."""
        return self.on and path.lower().endswith(".mp3") and os.path.getsize(path) <= LARGEST_MP3

    def start(self, path, convert):
        """Begin with a song, unless it is begun or done already."""
        status = os.stat(path)
        file = (path, status.st_size, status.st_mtime_ns)
        key = (*file, convert, self._normalize)
        with self.lock:
            song = self.songs.get(key)
            if song is not None:
                self.songs.move_to_end(key)
                return song
            song = self.songs[key] = Song()
            self._forget()
        threading.Thread(target=self._work, args=(song, file, convert, self._normalize),
                         name="SonosLeveling", daemon=True).start()
        return song

    def wait(self, song, seconds, canceled=lambda: False):
        """Whether ``song`` is done, waiting ``seconds`` for it at most.

        For a song that can be played as it is when it is not done.
        """
        deadline = time.monotonic() + (min(seconds, LATE_SECONDS) if self.late else seconds)
        while not song.done.wait(0.1):
            if canceled():
                return False
            if time.monotonic() >= deadline:
                self.late = True
                log.debug("Sonos: a song was not normalized in time")
                return False
        return True

    def steps(self, path):
        """How many steps an MP3's level is changed by; waits for the measuring, but not for long."""
        try:
            if not self.adjusts(path):
                return 0
            song = self.start(path, False)
        except OSError:
            return 0
        if not self.wait(song, WAIT_SECONDS):
            return 0
        steps = song.gain / mp3gain.STEP
        # Rounded down when it gets louder, or its loudest place could be cut off.
        return int(steps) if steps > 0 else round(steps)

    def converted(self, path):
        """The FLAC made of ``path``, or None when there is none in time."""
        if self.tools is None or self.closed:
            return None
        try:
            song = self.start(path, True)
        except OSError:
            return None
        song.done.wait(WAIT_SECONDS)
        return song.file

    def used(self, file):
        """``file``, a converted song, was asked for again: a room still plays it."""
        with self.lock:
            key = next((key for key, song in self.songs.items() if song.file == file), None)
            if key is not None:
                self.songs.move_to_end(key)

    def close(self):
        with self.lock:
            self.closed = True
            folder, self.folder = self.folder, None
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)

    # -- the work ----------------------------------------------------------
    def _forget(self):
        """Delete the converted songs past the limit, but for one that is being sent."""
        done = [(key, song.file) for key, song in self.songs.items() if song.file is not None]
        for key, file in done[:-KEPT]:
            if _remove(file):
                del self.songs[key]

    def _work(self, song, file, convert, normalize):
        try:
            with self.gate:
                if self.closed:
                    return
                if normalize:
                    if file not in self.measured:
                        self.measured[file] = self._measure(file[0])
                    song.gain = self.measured[file]
                if convert:
                    song.file = self._convert(file[0], song.gain)
        except subprocess.TimeoutExpired:
            log.debug("Sonos: FFmpeg did not finish in time")
            with self.lock:
                self.songs = OrderedDict((key, other) for key, other in self.songs.items() if other is not song)
        except Exception:
            # Played as it is.  A song that failed once is not tried at every request.
            log.debug("Sonos: a song could not be measured or converted", exc_info=True)
        else:
            self.late = False
        finally:
            song.done.set()

    def _run(self, *arguments):
        """Run FFmpeg to its end; returns what it wrote about the work."""
        process = self.tools.spawn(
            [str(self.tools.executable), "-hide_banner", "-nostdin", "-nostats", "-protocol_whitelist", "file,pipe",
             *arguments],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, background=True)
        try:
            report = process.communicate(timeout=PROCESS_SECONDS)[1].decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        if process.returncode != 0:
            raise RuntimeError("FFmpeg ended with code {}: {}".format(process.returncode, report[-500:]))
        return report

    def _measure(self, path):
        report = self._run("-t", str(MEASURED), "-i", path, "-map", "0:a:0",
                           "-af", "ebur128=peak=sample:dualmono=true:framelog=quiet", "-f", "null", "-")
        summary = report[report.rindex("Summary:"):]
        loudness = re.search(r"\bI:\s+(-?[\d.]+|-inf|nan) LUFS", summary)[1]
        peak = re.search(r"\bPeak:\s+(-?[\d.]+|-inf|nan) dBFS", summary)[1]
        if not loudness.lstrip("-")[0].isdigit() or not peak.lstrip("-")[0].isdigit():
            return 0.0  # Silence.
        gain = change(float(loudness), float(peak))
        length = re.search(r"Duration: (\d+):(\d+):(\d+)", report)
        whole = length and int(length[1]) * 3600 + int(length[2]) * 60 + int(length[3]) < MEASURED
        # What follows a quiet beginning may be loud.
        return gain if whole else min(gain, 0.0)

    def _convert(self, path, gain):
        with self.lock:
            if self.closed:
                raise RuntimeError("Leveling stopped.")
            if self.folder is None:
                remove_leftovers()
                parent().mkdir(exist_ok=True)
                self.folder = tempfile.mkdtemp(dir=parent())
            folder = self.folder
        handle, target = tempfile.mkstemp(suffix=".flac", dir=folder)
        os.close(handle)
        try:
            # An Ogg keeps its title with the sound rather than with the file.
            titles = ("-map_metadata:g", "0:s:0") if path.lower().endswith(".ogg") else ()
            # Speakers play up to 48000 Hz, and the levels a file names for
            # itself would change it twice.
            self._run("-y", "-i", path, "-map", "0:a:0", *titles,
                      "-af", f"volume={gain:.2f}dB,aformat=sample_fmts=s16:sample_rates=44100|48000"
                             ":channel_layouts=mono|stereo",
                      "-metadata", "REPLAYGAIN_TRACK_GAIN=", "-metadata", "iTunNORM=",
                      "-c:a", "flac", "-compression_level", "2", target)
        except BaseException:
            _remove(target)
            raise
        return target


def _remove(path):
    """Delete a converted song; False while it is being sent."""
    try:
        Path(path).unlink(missing_ok=True)
        return True
    except OSError:
        return False


def parent():
    """The add-on's own temporary folder, with one in it for each NVDA that runs."""
    return Path(tempfile.gettempdir()) / "sonosController-normalized"


def remove_leftovers():
    """Delete the converted songs an NVDA that ended suddenly left behind."""
    for folder in parent().glob("*"):
        try:
            # Another NVDA may be running with the add-on right now.
            left = time.time() - folder.stat().st_mtime > LEFT_SECONDS
        except OSError:
            continue
        if left:
            shutil.rmtree(folder, ignore_errors=True)
