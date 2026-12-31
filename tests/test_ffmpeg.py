"""Finding FFmpeg, downloading one, and what happens when there is none."""

import hashlib
import http.server
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import load

ffmpeg = load("ffmpeg")
relayhooks = load("relayhooks")

def result(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


VERSION = "ffmpeg version 7.1 Copyright (c) 2000-2024\nconfiguration: --enable-libmp3lame\n"


class Usable(unittest.TestCase):
    def usable(self, run, path="anything"):
        return ffmpeg.usable(path, run=run)

    def test_a_real_ffmpeg_identifies_itself(self):
        self.assertTrue(self.usable(lambda *a, **k: result(stdout=VERSION)))
        self.assertTrue(self.usable(lambda *a, **k: result(stdout=VERSION), "C:/x/ffmpeg.exe"))

    def test_an_ffmpeg_that_cannot_make_mp3_is_no_use(self):
        without = VERSION.replace(" --enable-libmp3lame", "")
        self.assertFalse(self.usable(lambda *a, **k: result(stdout=without)))

    def test_something_that_is_not_ffmpeg_is_rejected(self):
        other = "Microsoft Windows [Version 10]"
        self.assertFalse(self.usable(lambda *a, **k: result(stdout=other)))

    def test_a_failing_executable_is_rejected(self):
        self.assertFalse(self.usable(lambda *a, **k: result(returncode=1, stdout=VERSION)))

    def test_a_missing_or_hanging_executable_is_rejected(self):
        for error in (OSError("not found"), subprocess.TimeoutExpired("ffmpeg", ffmpeg.PROBE_TIMEOUT)):
            def explode(*a, **k):
                raise error

            self.assertFalse(self.usable(explode))


class Find(unittest.TestCase):
    def test_path_is_searched(self):
        with patch.object(ffmpeg.shutil, "which", return_value="C:/tools/ffmpeg.exe"):
            names = [p.as_posix() for p in ffmpeg.candidates()]
        self.assertIn("C:/tools/ffmpeg.exe", names)

    def test_a_configured_path_is_tried_first(self):
        names = [p.as_posix() for p in ffmpeg.candidates("D:/mine/ffmpeg.exe")]
        self.assertEqual(names[0], "D:/mine/ffmpeg.exe")

    def test_a_configured_path_that_is_missing_does_not_end_the_search(self):
        """The download would be found missing again, and offered again."""
        with tempfile.TemporaryDirectory() as folder:
            ours = Path(folder) / "ffmpeg.exe"
            ours.write_bytes(b"MZ")
            with patch.object(ffmpeg, "downloaded", return_value=ours):
                found = ffmpeg.find("D:/nowhere/ffmpeg.exe", run=lambda *a, **k: result(stdout=VERSION))
        self.assertEqual(found, ours)

    def test_nothing_found_is_none(self):
        with patch.object(ffmpeg, "candidates", return_value=[]):
            self.assertIsNone(ffmpeg.find())


class Install(unittest.TestCase):
    """The download: served locally, so nothing here touches the network."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.target = root / "ffmpeg"
        self.archive = self.release(root / "release.zip")
        self.served = self.archive.read_bytes()
        self.digest = hashlib.sha256(self.served).hexdigest()
        self.server, self.address = self.serve()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def release(self, path):
        """An archive shaped like the real one, with stand-ins inside."""
        root = next(iter(ffmpeg.MEMBERS.values())).split("/", 1)[0]
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(f"{root}/bin/ffmpeg.exe", b"MZ not really ffmpeg")
            archive.writestr(f"{root}/LICENSE", "the license text")
            archive.writestr(f"{root}/bin/ffprobe.exe", b"MZ not wanted")
        return path

    def serve(self):
        body = self.served

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(handler):
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)

            def log_message(handler, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, f"http://127.0.0.1:{server.server_port}/ffmpeg.zip"

    def pinned(self, digest=None):
        return patch.multiple(ffmpeg, URL=self.address, SHA256=digest or self.digest,
                              SIZE=len(self.served), folder=lambda: self.target)

    def test_a_good_download_is_unpacked(self):
        seen = []
        with self.pinned():
            path = ffmpeg.install(progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(path, self.target / "ffmpeg.exe")
        self.assertEqual(path.read_bytes(), b"MZ not really ffmpeg")
        self.assertEqual((self.target / "LICENSE.txt").read_text(encoding="utf-8"),
                         "the license text")
        # Only what MEMBERS asks for: ffprobe is in the archive but not wanted.
        self.assertEqual(sorted(p.name for p in self.target.iterdir()),
                         ["LICENSE.txt", "ffmpeg.exe", "version.txt"])
        with self.pinned():
            self.assertFalse(ffmpeg.outdated(path))
            with patch.object(ffmpeg, "VERSION", "99"):
                self.assertTrue(ffmpeg.outdated(path), "a newer add-on brings a newer FFmpeg")
                self.assertFalse(ffmpeg.outdated(Path("C:/tools/ffmpeg.exe")), "the user's own is theirs to update")
            (self.target / "version.txt").unlink()
            self.assertTrue(ffmpeg.outdated(path), "a copy from before the version was written down")
        self.assertFalse(ffmpeg.outdated(None))
        self.assertTrue(seen, "progress was never reported")
        self.assertEqual(seen[-1][0], len(self.served))

    def test_a_tampered_download_is_refused_and_leaves_nothing(self):
        with self.pinned(digest="0" * 64):
            with self.assertRaisesRegex(RuntimeError, "could not be verified"):
                ffmpeg.install()
        self.assertFalse(self.target.exists(), "a refused download must not be installed")
        self.assertFalse(self.target.with_name(self.target.name + ".download").exists())

    def test_a_download_larger_than_the_release_stops(self):
        seen = []
        with self.pinned(), patch.multiple(ffmpeg, SIZE=100, CHUNK=64):
            with self.assertRaisesRegex(RuntimeError, "could not be verified"):
                ffmpeg.install(progress=lambda done, total: seen.append(done))
        self.assertEqual(seen, [64], "nothing past the known size is kept")

    def test_a_failed_replacement_keeps_the_old_one(self):
        self.target.mkdir(parents=True)
        (self.target / "ffmpeg.exe").write_bytes(b"MZ old")
        rename = Path.rename

        def refuse(path, target):
            if path.name == "unpacked":
                raise PermissionError("in use")
            return rename(path, target)

        with self.pinned(), patch.object(Path, "rename", refuse):
            with self.assertRaises(PermissionError):
                ffmpeg.install()
        self.assertEqual((self.target / "ffmpeg.exe").read_bytes(), b"MZ old")

    def test_one_installation_at_a_time(self):
        """A canceled download may still wait for the network when the next one starts."""
        with ffmpeg._installing:
            with self.pinned(), self.assertRaises(ffmpeg.Canceled):
                ffmpeg.install(canceled=lambda: True)
            self.assertFalse(self.target.exists())
        with self.pinned():
            self.assertTrue(ffmpeg.install().is_file())

    def test_canceling_after_the_download_installs_nothing(self):
        done = []
        with self.pinned():
            with self.assertRaises(ffmpeg.Canceled):
                ffmpeg.install(progress=lambda so_far, total: done.append(so_far == total),
                               canceled=lambda: bool(done and done[-1]))
        self.assertFalse(self.target.exists())

    def test_canceling_leaves_nothing(self):
        with self.pinned():
            with self.assertRaises(ffmpeg.Canceled):
                ffmpeg.install(canceled=lambda: True)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.target.with_name(self.target.name + ".download").exists())

    def test_installing_again_replaces_what_was_there(self):
        self.target.mkdir(parents=True)
        (self.target / "stale.txt").write_text("from an older version", encoding="utf-8")
        with self.pinned():
            ffmpeg.install()
        self.assertFalse((self.target / "stale.txt").exists())
        self.assertTrue((self.target / "ffmpeg.exe").is_file())

    def test_a_downloaded_copy_is_offered_to_the_finder(self):
        self.target.mkdir(parents=True)
        (self.target / "ffmpeg.exe").write_bytes(b"MZ")
        with patch.object(ffmpeg, "folder", lambda: self.target):
            with patch.object(ffmpeg.shutil, "which", return_value=None):
                names = [p.as_posix() for p in ffmpeg.candidates()]
        self.assertEqual(names, [(self.target / "ffmpeg.exe").as_posix()])

    def test_the_checked_download_is_not_asked_what_it_is(self):
        """A slow start of Windows' made it look unusable, and it was offered for download again."""
        self.target.mkdir(parents=True)
        (self.target / "ffmpeg.exe").write_bytes(b"MZ")

        def slow(*args, **kwargs):
            raise ffmpeg.subprocess.TimeoutExpired("ffmpeg", 10)

        with patch.object(ffmpeg, "folder", lambda: self.target), \
                patch.object(ffmpeg.shutil, "which", return_value=None):
            self.assertEqual(ffmpeg.find(run=slow), self.target / "ffmpeg.exe")
            self.assertEqual(ffmpeg.find("D:/mine/ffmpeg.exe", run=slow), self.target / "ffmpeg.exe")

    def test_the_checked_download_comes_before_an_ffmpeg_on_path(self):
        self.target.mkdir(parents=True)
        (self.target / "ffmpeg.exe").write_bytes(b"MZ")
        with patch.object(ffmpeg, "folder", lambda: self.target):
            with patch.object(ffmpeg.shutil, "which", return_value="C:/tools/ffmpeg.exe"):
                names = [p.as_posix() for p in ffmpeg.candidates()]
        self.assertEqual(names, [(self.target / "ffmpeg.exe").as_posix(), "C:/tools/ffmpeg.exe"])


class Fallback(unittest.TestCase):
    """The layer's view: conversion only exists when FFmpeg does."""

    def setUp(self):
        self.searches = []
        self.found = None
        self.relay = relayhooks.Relay("D:/mine/ffmpeg.exe", finder=self.search)
        self.addCleanup(self.relay.close)

    def search(self, configured):
        self.searches.append(configured)
        return self.found

    def test_ffmpeg_is_looked_for_only_when_asked(self):
        with patch.object(relayhooks, "play_url", return_value="Playing Radio") as play:
            self.assertEqual(self.relay.play_url("player", "http://x/a.mp3", bool, print), "Playing Radio")
        self.assertEqual(self.searches, [], "an address that plays as it is starts no program")
        self.assertIsNone(play.call_args.args[4]())
        self.assertEqual(self.searches, ["D:/mine/ffmpeg.exe"])

    def test_one_installed_meanwhile_is_found_and_then_kept(self):
        self.assertIsNone(self.relay._find())
        with tempfile.TemporaryDirectory() as folder:
            self.found = Path(folder) / "ffmpeg.exe"
            self.found.write_bytes(b"MZ")
            manager = self.relay._find()
            self.assertIs(self.relay._find(), manager)
            self.assertEqual(len(self.searches), 2)

    def test_an_older_download_is_used_only_after_the_user_was_asked(self):
        with tempfile.TemporaryDirectory() as folder:
            self.found = Path(folder) / "ffmpeg.exe"
            self.found.write_bytes(b"MZ")
            with patch.object(relayhooks.ffmpeg_finder, "outdated", return_value=True):
                for look in (self.relay._find, self.relay.tools):
                    with self.assertRaises(relayhooks.NeedsFFmpeg) as asked:
                        look()
                    self.assertEqual(asked.exception.reason, "newer")
                self.relay.declined = ffmpeg.VERSION
                self.assertEqual(self.relay.tools().executable, self.found)

    def test_normalizing_without_ffmpeg_asks_for_it(self):
        with self.assertRaises(relayhooks.NeedsFFmpeg) as asked:
            self.relay.tools()
        self.assertEqual(asked.exception.reason, "files")

    def test_closing_does_not_wait_for_a_slow_search(self):
        """A path on a network that does not answer held the lock, and NVDA with it."""
        searching, go = threading.Event(), threading.Event()
        errors = []

        def slow(configured):
            searching.set()
            go.wait(5)
            return Path("C:/ffmpeg.exe")

        def look():
            try:
                self.relay._find()
            except RuntimeError as error:
                errors.append(str(error))

        self.relay._finder = slow
        thread = threading.Thread(target=look)
        thread.start()
        self.assertTrue(searching.wait(5))
        started = time.monotonic()
        self.relay.close()
        self.assertLess(time.monotonic() - started, 1.0)
        go.set()
        thread.join(5)
        self.assertEqual(errors, ["Local playback stopped."], "nothing starts after closing")

    def test_a_relay_never_used_is_harmless(self):
        self.relay.close()


if __name__ == "__main__":
    unittest.main()
