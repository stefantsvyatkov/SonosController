"""The optional FFmpeg: found if the machine has one, downloaded if not.

The add-on ships no executable.  That is what lets it be published: a binary
inside the package would bring its license obligations with it, and the store
has no reason to trust an executable it cannot see the source of.  Instead the
add-on uses an FFmpeg the machine already has, or offers to fetch the official
Windows build once, on the first stream a speaker refuses.

A download is kept in NVDA's configuration folder, so updating the add-on does
not throw it away, and it is checked against its SHA-256 before anything is
unpacked.  Nothing is fetched until the user says yes.

Where it looks, first hit wins:

1. The path set in NVDA's configuration, if the user pointed at one.
2. The copy this module downloaded and checked.
3. ``ffmpeg`` on ``PATH``: an FFmpeg already installed saves the download.
"""

import hashlib
import shutil
import ssl
import subprocess
import threading
import urllib.request
import zipfile
from pathlib import Path

from .i18n import _

#: How long to wait for ``ffmpeg -version`` before giving up on a candidate.
PROBE_TIMEOUT = 10

#: The encoder conversion needs, as FFmpeg's own build line names it.
REQUIRED_ENCODER = "--enable-libmp3lame"

#: The official Windows build, pinned by version and checked by digest.  A newer
#: one reaches the user with a new version of the add-on: the copy downloaded
#: for an older one is then ``outdated``, and the user is asked.
VERSION = "9.1"
URL = f"https://github.com/GyanD/codexffmpeg/releases/download/{VERSION}/ffmpeg-{VERSION}-essentials_build.zip"
SIZE = 119_467_219
SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
#: What is kept from the archive, by its name in the FFmpeg folder.  ffprobe is
#: not needed: the relay asks FFmpeg itself what a stream contains.
MEMBERS = {
    "ffmpeg.exe": f"ffmpeg-{VERSION}-essentials_build/bin/ffmpeg.exe",
    "LICENSE.txt": f"ffmpeg-{VERSION}-essentials_build/LICENSE",
}
#: Written beside them: which version they are.
VERSION_FILE = "version.txt"
CHUNK = 256 * 1024
#: One installation at a time: a canceled one may still wait for the network.
_installing = threading.Lock()


class Canceled(Exception):
    """Raised by :func:`install` when ``canceled()`` asks it to stop."""


def folder():
    """Where a downloaded FFmpeg lives: NVDA's configuration folder."""
    from NVDAState import WritePaths

    return Path(WritePaths.configDir) / "sonosController-ffmpeg"


def downloaded():
    """The downloaded FFmpeg's path when it is there, else None."""
    try:
        path = folder() / "ffmpeg.exe"
    except Exception:
        return None
    return path if path.is_file() else None


def outdated(executable):
    """Whether this is the downloaded copy, of another version than this add-on would download.

    An FFmpeg of the user's own is theirs to update.
    """
    if executable is None or executable != downloaded():
        return False
    try:
        return (executable.parent / VERSION_FILE).read_text(encoding="utf-8").strip() != VERSION
    except (OSError, UnicodeDecodeError):
        return True


def size_mb():
    """The download's size in megabytes, for the question that offers it."""
    return round(SIZE / (1024 * 1024))


def candidates(configured=""):
    """Every place worth looking, in order of preference."""
    found = []
    if configured:
        found.append(Path(configured))
    ours = downloaded()
    if ours is not None:
        found.append(ours)
    on_path = shutil.which("ffmpeg")
    if on_path:
        found.append(Path(on_path))
    unique = []
    for path in found:
        if path not in unique:
            unique.append(path)
    return unique


def usable(executable, run=None):
    """Whether a candidate is an FFmpeg that can make MP3.

    The executable is asked to identify itself rather than trusted on its
    name, so a stray file called ffmpeg.exe cannot be launched as a decoder.
    """
    run = run or subprocess.run
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # As a Path: a relative path with forward slashes does not always start
        # on Windows, and candidates can arrive as plain strings.
        result = run([str(Path(executable)), "-hide_banner", "-version"],
                     capture_output=True, text=True, timeout=PROBE_TIMEOUT,
                     creationflags=creationflags)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode == 0 and "ffmpeg version" in output.lower() and REQUIRED_ENCODER in output


def find(configured="", run=None):
    """The path of a usable FFmpeg, or None.

    The downloaded copy was checked by its digest.  It is not asked again:
    Windows sometimes holds a program up as it starts, and the add-on would
    offer to download what is already there.
    """
    ours = downloaded()
    for path in candidates(configured):
        try:
            if path.is_file() and (path == ours or usable(path, run)):
                return path
        except OSError:
            continue
    return None


def _tls():
    """Certificates checked against the bundled authorities.

    A freshly installed Windows does not always have GitHub's issuer in its
    own store, and NVDA's Python reads that store; certifi travels with the
    add-on, so the check holds either way.
    """
    from . import vendors

    try:
        return ssl.create_default_context(cafile=vendors._module("certifi").where())
    except Exception:
        return ssl.create_default_context()


def install(progress=None, canceled=lambda: False):
    """Download, check and unpack FFmpeg; returns its path.

    ``progress(done, total)`` is called with the bytes downloaded so far, and
    ``canceled()`` returning True stops the download (:class:`Canceled`).
    Raises RuntimeError with a message to speak when the download is not the
    expected one, and OSError on other failures.  Everything happens in a
    scratch folder that is removed either way, so a failed or canceled install
    never leaves a half-written FFmpeg behind for :func:`find` to pick up, and
    an FFmpeg installed earlier stays until the new one is in its place.
    """
    def check():
        if canceled():
            raise Canceled()

    target = folder()
    while not _installing.acquire(timeout=0.2):
        check()
    work = target.with_name(target.name + ".download")
    old = work / "old"
    try:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        archive = work / "ffmpeg.zip"
        digest = hashlib.sha256()
        done = 0
        request = urllib.request.Request(URL, headers={"User-Agent": "Sonos Controller"})
        with (
            urllib.request.urlopen(request, timeout=30, context=_tls()) as response,
            open(archive, "wb") as out,
        ):
            while True:
                check()
                chunk = response.read(CHUNK)
                if not chunk:
                    break
                done += len(chunk)
                # Whatever else answers at that address must not fill the disk.
                if done > SIZE:
                    break
                out.write(chunk)
                digest.update(chunk)
                if progress:
                    progress(done, SIZE)
        if done != SIZE or digest.hexdigest() != SHA256:
            raise RuntimeError(_("The FFmpeg download could not be verified."))
        check()
        unpacked = work / "unpacked"
        unpacked.mkdir()
        with zipfile.ZipFile(archive) as zipped:
            for name, member in MEMBERS.items():
                with zipped.open(member) as source, open(unpacked / name, "wb") as copy:
                    shutil.copyfileobj(source, copy)
        (unpacked / VERSION_FILE).write_text(VERSION, encoding="utf-8")
        check()
        if target.exists():
            target.rename(old)
        try:
            unpacked.rename(target)
        except OSError:
            if old.exists():
                old.rename(target)
            raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _installing.release()
    return target / "ffmpeg.exe"
