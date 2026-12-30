"""Verify that bundled Sonos dependencies stay in the add-on namespace."""

from pathlib import Path
import ast
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "globalPlugins" / "sonosController"
NVDA_LIBRARY = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "NVDA" / "library.zip"
#: Standard modules NVDA 2026.3.3 carries and 2026.1.1, the oldest one the add-on is for, does
#: not (compared from the two installers' library.zip on 30 December 2026).
NOT_IN_OLDEST_NVDA = {"multiprocessing", "secrets", "unittest.mock"}


def _catches_import_error(handler):
    names = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(name is None or getattr(name, "id", None) in ("ImportError", "ModuleNotFoundError", "Exception")
               for name in names)


def unguarded_imports():
    """Every import the add-on cannot do without: ``(where, module)``."""
    for path in PLUGIN.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        guarded = [range(node.body[0].lineno, node.body[-1].end_lineno + 1) for node in ast.walk(tree)
                   if isinstance(node, ast.Try) and any(map(_catches_import_error, node.handlers))]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
            else:
                continue
            if not any(node.lineno in lines for lines in guarded):
                yield from ((f"{path.relative_to(PLUGIN)}:{node.lineno}", name) for name in names)


def run_isolated(code):
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=PLUGIN,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise AssertionError(
            f"Isolated Python process failed ({result.returncode})\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result.stdout


class VendorIsolationTests(unittest.TestCase):
    def test_preloaded_foreign_dependencies_are_untouched(self):
        output = run_isolated(
            r'''
            import sys
            from pathlib import Path
            from types import ModuleType

            sys.path.insert(0, str(Path.cwd()))
            roots = ("soco", "requests", "urllib3", "ifaddr", "lxml",
                     "xmltodict", "appdirs", "certifi", "charset_normalizer", "idna")
            optional = ("brotli", "brotlicffi", "socks", "cryptography", "OpenSSL",
                        "backports", "win32api", "win32com", "h2", "aiohttp", "twisted")
            foreign = {}
            for name in roots + optional:
                module = ModuleType(name)
                module.marker = object()
                module.__path__ = []
                foreign[name] = module
                sys.modules[name] = module

            import vendors
            private_soco, private_ifaddr = vendors.load()
            private_requests = vendors.requests()
            vendors._module("appdirs")

            assert private_soco.__name__ == "_vendor.soco"
            assert private_ifaddr.__name__ == "_vendor.ifaddr"
            assert private_requests.__name__ == "_vendor.requests"
            for name, module in foreign.items():
                assert sys.modules[name] is module, name
            assert private_soco is not foreign["soco"]
            assert private_requests is not foreign["requests"]
            assert private_ifaddr is not foreign["ifaddr"]
            for module_name, module in sys.modules.items():
                if module_name.startswith("_vendor."):
                    assert not any(
                        value is foreign_module
                        for value in vars(module).values()
                        for foreign_module in foreign.values()
                    ), module_name
            print("foreign-preserved")
            '''
        )
        self.assertIn("foreign-preserved", output)

    def test_loading_addon_first_does_not_claim_top_level_names(self):
        output = run_isolated(
            r'''
            import sys
            from pathlib import Path
            from types import ModuleType

            sys.path.insert(0, str(Path.cwd()))
            roots = ("soco", "requests", "urllib3", "ifaddr", "lxml",
                     "xmltodict", "appdirs", "certifi", "charset_normalizer", "idna")
            import vendors
            private_soco, private_ifaddr = vendors.load()
            private_requests = vendors.requests()
            assert not any(name.split('.', 1)[0] in roots for name in sys.modules)

            foreign = {}
            for name in roots:
                module = ModuleType(name)
                module.marker = object()
                foreign[name] = module
                sys.modules[name] = module
            for name, module in foreign.items():
                assert sys.modules[name] is module, name
            assert vendors.load() == (private_soco, private_ifaddr)
            assert vendors.requests() is private_requests
            print("addon-first-isolated")
            '''
        )
        self.assertIn("addon-first-isolated", output)

    def test_reload_and_concurrent_imports_are_stable(self):
        output = run_isolated(
            r'''
            import importlib
            import sys
            from concurrent.futures import ThreadPoolExecutor
            from pathlib import Path

            sys.path.insert(0, str(Path.cwd()))
            roots = ("soco", "requests", "urllib3", "ifaddr", "lxml",
                     "xmltodict", "appdirs", "certifi", "charset_normalizer", "idna")
            import vendors

            with ThreadPoolExecutor(max_workers=16) as pool:
                results = list(pool.map(lambda _: vendors.load(), range(64)))
            first = results[0]
            assert all(result[0] is first[0] and result[1] is first[1] for result in results)
            assert all(name not in sys.modules for name in roots)

            importlib.reload(vendors)
            second = vendors.load()
            assert second[0] is first[0] and second[1] is first[1]
            assert not any(name.split('.', 1)[0] in roots for name in sys.modules)
            print("reload-concurrency-stable")
            '''
        )
        self.assertIn("reload-concurrency-stable", output)

    def test_private_package_can_be_unloaded_and_imported_again(self):
        output = run_isolated(
            r'''
            import gc
            import importlib
            import sys
            from pathlib import Path
            from types import ModuleType

            roots = ("soco", "requests", "urllib3", "ifaddr", "lxml",
                     "xmltodict", "appdirs", "certifi", "charset_normalizer", "idna")
            foreign = {}
            for name in roots:
                module = ModuleType(name)
                module.marker = object()
                foreign[name] = module
                sys.modules[name] = module

            def package():
                module = ModuleType("isolated_addon")
                module.__path__ = [str(Path.cwd())]
                module.__package__ = "isolated_addon"
                sys.modules[module.__name__] = module

            package()
            first = importlib.import_module("isolated_addon.vendors").load()
            first_names = {name for name in sys.modules if name.startswith("isolated_addon.")}
            assert "isolated_addon._vendor.soco" in first_names
            for name in list(first_names):
                del sys.modules[name]
            del sys.modules["isolated_addon"]
            del first
            gc.collect()

            package()
            second = importlib.import_module("isolated_addon.vendors").load()
            assert second[0].__name__ == "isolated_addon._vendor.soco"
            for name, module in foreign.items():
                assert sys.modules[name] is module, name
            print("unload-reload-isolated")
            '''
        )
        self.assertIn("unload-reload-isolated", output)

    def test_stdlib_xml_replacements_cover_runtime_paths(self):
        output = run_isolated(
            r'''
            import sys
            from pathlib import Path

            sys.path.insert(0, str(Path.cwd()))
            from _vendor.soco.data_structures_entry import from_didl_string
            from _vendor.soco.zonegroupstate import normalize_zgs_xml

            didl = (
                '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
                '<item id="1" parentID="0" restricted="true">'
                '<dc:title>A & B&#1;</dc:title>'
                '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
                '</item></DIDL-Lite>'
            )
            items = from_didl_string(didl)
            assert len(items) == 1 and items[0].title == "A & B"

            first = normalize_zgs_xml(
                '<ZoneGroupState> text <ZoneGroups>'
                '<ZoneGroup Coordinator="B"><ZoneGroupMember UUID="D"/>'
                '<ZoneGroupMember UUID="C"/></ZoneGroup>'
                '<ZoneGroup Coordinator="A"><ZoneGroupMember UUID="B"/>'
                '<ZoneGroupMember UUID="A"/></ZoneGroup>'
                '</ZoneGroups></ZoneGroupState>'
            )
            second = normalize_zgs_xml(
                '<ZoneGroupState><ZoneGroups>'
                '<ZoneGroup Coordinator="A"><ZoneGroupMember UUID="A"/>'
                '<ZoneGroupMember UUID="B"/></ZoneGroup>'
                '<ZoneGroup Coordinator="B"><ZoneGroupMember UUID="C"/>'
                '<ZoneGroupMember UUID="D"/></ZoneGroup>'
                '</ZoneGroups></ZoneGroupState>'
            )
            from xml.etree import ElementTree as ET
            assert ET.tostring(first) == ET.tostring(second)
            assert "lxml" not in sys.modules
            print("stdlib-xml-ok")
            '''
        )
        self.assertIn("stdlib-xml-ok", output)

    def test_real_soco_controls_a_speaker_without_xml_dom(self):
        """The emulator replaces SoCo, so only this drives the vendored one over HTTP.

        Frozen NVDA has no xml.dom.  SoCo 0.32 prettifies every SOAP body for a
        debug line whether or not anything logs it, so without the vendor patch
        each command failed and discovery said local control was unavailable.
        """
        output = run_isolated(
            r'''
            import http.server
            import importlib.abc
            import sys
            import threading
            from pathlib import Path
            from xml.sax.saxutils import escape

            ACTIONS = {
                "GetHouseholdID": ([], "CurrentHouseholdID", "Sonos_test"),
                "GetZoneGroupState": ([], "ZoneGroupState", None),
                "GetVolume": (["InstanceID", "Channel"], "CurrentVolume", "23"),
            }
            ZGS = ('<ZoneGroupState><ZoneGroups><ZoneGroup Coordinator="RINCON_A1400" ID="RINCON_A1400:1">'
                   '<ZoneGroupMember UUID="RINCON_A1400" ZoneName="Living Room" BootSeq="10" '
                   'Location="http://127.0.0.1:{port}/xml/device_description.xml"/>'
                   '</ZoneGroup></ZoneGroups><VanishedDevices/></ZoneGroupState>')

            class Speaker(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def reply(self, data):
                    self.send_response(200)
                    self.send_header("CONTENT-TYPE", 'text/xml; charset="utf-8"')
                    self.send_header("CONTENT-LENGTH", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

                def do_GET(self):
                    arguments = lambda ins, out: "".join(
                        f"<argument><name>{name}</name><direction>{direction}</direction>"
                        "<relatedStateVariable>X</relatedStateVariable></argument>"
                        for name, direction in [(n, "in") for n in ins] + [(out, "out")])
                    actions = "".join(f"<action><name>{name}</name><argumentList>{arguments(ins, out)}"
                                      "</argumentList></action>" for name, (ins, out, _) in ACTIONS.items())
                    self.reply(('<?xml version="1.0"?><scpd xmlns="urn:schemas-upnp-org:service-1-0">'
                                f'<actionList>{actions}</actionList><serviceStateTable><stateVariable>'
                                '<name>X</name><dataType>string</dataType></stateVariable>'
                                '</serviceStateTable></scpd>').encode())

                def do_POST(self):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    action = self.headers["SOAPACTION"].strip('"').split("#")[1]
                    service = self.path.split("/")[-2]
                    _, out, value = ACTIONS[action]
                    value = value or escape(ZGS.format(port=self.server.server_port))
                    self.reply(('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                                f'<u:{action}Response xmlns:u="urn:schemas-upnp-org:service:{service}:1">'
                                f'<{out}>{value}</{out}></u:{action}Response></s:Body></s:Envelope>').encode())

            class FrozenNVDA(importlib.abc.MetaPathFinder):
                def find_spec(self, name, path=None, target=None):
                    if name == "xml.dom" or name.startswith("xml.dom."):
                        raise ModuleNotFoundError(f"No module named {name!r}", name=name)

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Speaker)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            for name in [n for n in sys.modules if n == "xml.dom" or n.startswith("xml.dom.")]:
                del sys.modules[name]
            sys.meta_path.insert(0, FrozenNVDA())
            sys.path.insert(0, str(Path.cwd()))
            import vendors
            soco, _ = vendors.load()
            player = soco.SoCo("127.0.0.1", server.server_port)
            assert player.player_name == "Living Room", player.player_name
            assert player.uid == "RINCON_A1400"
            assert player.is_visible
            assert player.volume == 23
            assert "xml.dom" not in sys.modules
            server.shutdown()
            print("real-soco-ok")
            '''
        )
        self.assertIn("real-soco-ok", output)

    def test_a_speaker_that_takes_the_connection_and_says_nothing_is_given_up(self):
        """get_speaker_info has a timeout of its own, none by default, and held the only worker."""
        output = run_isolated(
            r'''
            import socket
            import sys
            import time
            from pathlib import Path

            sys.path.insert(0, str(Path.cwd()))
            import vendors
            silent = socket.create_server(("127.0.0.1", 0))
            soco, _ = vendors.load()
            soco.config.REQUEST_TIMEOUT = 0.3
            player = soco.SoCo("127.0.0.1", silent.getsockname()[1])
            started = time.monotonic()
            try:
                player.get_speaker_info()
            except vendors.requests().exceptions.ReadTimeout:
                assert time.monotonic() - started < 5
                print("given-up")
            '''
        )
        self.assertIn("given-up", output)

    def test_an_ended_subscription_leaves_nothing_behind(self):
        """Shift+F subscribes for one event; SoCo kept every such subscription until exit."""
        output = run_isolated(
            r'''
            import atexit
            import gc
            import http.server
            import queue
            import sys
            import threading
            import weakref
            from pathlib import Path

            class Speaker(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_SUBSCRIBE(self):
                    self.send_response(200)
                    self.send_header("SID", f"uuid:{id(self)}")
                    self.send_header("TIMEOUT", "Second-60")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                do_UNSUBSCRIBE = do_SUBSCRIBE

            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Speaker)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            sys.path.insert(0, str(Path.cwd()))
            import vendors
            soco, _ = vendors.load()
            player = soco.SoCo("127.0.0.1", server.server_port)
            player._household_id = "Sonos_test"
            registered = []
            ended = []
            servers = []
            for expired in (False, False, True):
                subscription = player.avTransport.subscribe(requested_timeout=60, auto_renew=False)
                servers.append(subscription.event_listener._listener_thread.server)
                try:
                    subscription.events.get(timeout=0.1)
                    raise AssertionError("no event was sent")
                except queue.Empty:
                    pass
                finally:
                    if expired:
                        subscription._timestamp = 0.0
                    subscription.unsubscribe(strict=False)
                ended.append(weakref.ref(subscription))
                registered.append(atexit._ncallbacks())
                del subscription
            gc.collect()
            # The first one also loads modules that register something of their own.
            assert len(set(registered)) == 1, registered
            assert not any(ref() for ref in ended)
            assert not any("Event" in type(thread).__name__ for thread in threading.enumerate())
            assert [s.socket.fileno() for s in servers] == [-1] * 3, "a listening socket stayed open"
            server.shutdown()
            print("nothing-left")
            '''
        )
        self.assertIn("nothing-left", output)

    def test_the_event_listener_reads_only_what_an_event_can_be(self):
        """Any program on the network can reach it while an event is waited for."""
        output = run_isolated(
            r'''
            import socket
            import sys
            import threading
            import time
            from pathlib import Path

            sys.path.insert(0, str(Path.cwd()))
            import vendors
            soco, _ = vendors.load()
            events = soco.config.EVENTS_MODULE
            server = events.EventServer(("127.0.0.1", 0), events.EventNotifyHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def notify(length):
                with socket.create_connection(server.server_address, timeout=5) as caller:
                    caller.sendall(b"NOTIFY / HTTP/1.1\r\nContent-Length: " + length + b"\r\n\r\n")
                    return caller.recv(1000)

            for length in (b"1048577", b"-1"):
                assert b" 413 " in notify(length).splitlines()[0], length
            events.EventNotifyHandler.timeout = 0.3
            started = time.monotonic()
            # Announced and never sent: the connection ends instead of holding a thread.
            notify(b"1000")
            assert time.monotonic() - started < 3
            server.shutdown()
            server.server_close()
            print("bounded")
            '''
        )
        self.assertIn("bounded", output)

    @unittest.skipUnless(NVDA_LIBRARY.is_file(), "needs an installed NVDA")
    def test_every_unguarded_import_exists_in_frozen_nvda(self):
        """Frozen NVDA carries only the standard-library modules its own code uses."""
        with zipfile.ZipFile(NVDA_LIBRARY) as library:
            present = {name.rsplit(".", 1)[0].removesuffix("/__init__").replace("/", ".")
                       for name in library.namelist() if name.endswith(".pyc")}
        present |= {path.name.split(".")[0] for path in NVDA_LIBRARY.parent.glob("*.pyd")}
        present |= set(sys.builtin_module_names) | {"collections.abc", "os.path"}
        # A name imported from a module may be a module itself, which only its parent's list shows.
        missing = [f"{where} {name}" for where, name in unguarded_imports()
                   if name.split(".")[0] in sys.stdlib_module_names and name not in present
                   and name.rpartition(".")[0] not in present]
        self.assertEqual(missing, [])

    def test_nothing_needs_a_module_the_oldest_nvda_lacks(self):
        """``import secrets`` alone kept the add-on from loading in NVDA 2026.1.1 (30 December 2026)."""
        found = [f"{where} {name}" for where, name in unguarded_imports()
                 if any(name == lacking or name.startswith(lacking + ".") for lacking in NOT_IN_OLDEST_NVDA)]
        self.assertEqual(found, [])

    def test_generated_tree_is_current_and_contains_no_native_extensions(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "vendorize.py"), "--check"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        vendor = PLUGIN / "_vendor"
        self.assertFalse((vendor / "lxml").exists())
        binaries = [
            path for path in vendor.rglob("*")
            if path.suffix.lower() in {".pyd", ".dll", ".exe"}
        ]
        self.assertEqual(binaries, [])

    def test_a_stray_file_stops_the_build_and_the_last_package_stays(self):
        sys.path.insert(0, str(ROOT / "tools"))
        self.addCleanup(sys.path.remove, str(ROOT / "tools"))
        import build

        build.build()
        package = build._output_path()
        before = package.read_bytes()
        # Folders named tests are left out of the bundled libraries' own list.
        for folder in (PLUGIN, PLUGIN / "_vendor", PLUGIN / "_vendor" / "soco"):
            handle, name = tempfile.mkstemp(prefix="test_stray", suffix=".log", dir=folder)
            os.close(handle)
            try:
                with self.assertRaisesRegex(RuntimeError, "do not belong.*" + re.escape(Path(name).name)):
                    build.build()
            finally:
                os.unlink(name)
        with patch.object(build, "_verify_archive", side_effect=RuntimeError("bad archive")):
            with self.assertRaisesRegex(RuntimeError, "bad archive"):
                build.build()
        self.assertEqual(package.read_bytes(), before)
        self.assertEqual(list(package.parent.glob("*.tmp")), [])

    def test_build_is_reproducible_and_excludes_source_vendor_tree(self):
        """Build twice and compare, using the path the build itself reports.

        This used to hash a hard-coded name in the project root.  The build has
        written into build/ for a while now, so the test was hashing a package
        left over from an earlier version: the two digests always matched
        because nothing had rebuilt that file, and the content checks below
        were inspecting a stale archive.  Taking the path from the build's own
        output means the two cannot drift apart again.
        """
        command = [sys.executable, str(ROOT / "tools" / "build.py")]
        digests = []
        packages = []
        for _ in range(2):
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            package = Path(result.stdout.strip().splitlines()[-1])
            self.assertTrue(package.is_file(), f"the build reported {package}, which is not there")
            packages.append(package)
            digests.append(hashlib.sha256(package.read_bytes()).hexdigest())
        self.assertEqual(packages[0], packages[1], "the build moved its output between runs")
        self.assertEqual(digests[0], digests[1], "two identical builds differ")

        with zipfile.ZipFile(packages[0]) as archive:
            names = archive.namelist()
        self.assertIn("globalPlugins/sonosController/_vendor/vendor-manifest.json", names)
        self.assertFalse(any(name.startswith("globalPlugins/sonosController/lib/") for name in names))
        native = {
            name for name in names
            if Path(name).suffix.lower() in {".pyd", ".dll", ".exe"}
        }
        self.assertEqual(native, set(), "the public package must carry no executables")
        # relay.py and relay_urls.py are part of the public package: pure Python
        # that does nothing until the machine has an FFmpeg of its own.  The
        # guard that matters is the one above, that nothing executable ships.
        self.assertIn("globalPlugins/sonosController/relay.py", names)
        self.assertIn("globalPlugins/sonosController/relay_urls.py", names)
        # What must never ship is the executable itself, nor its license folder,
        # which belong only to the personal build.
        self.assertFalse(any(name.startswith("globalPlugins/sonosController/bin/") for name in names))
        self.assertFalse(any(name.startswith("thirdParty/ffmpeg/") for name in names))
        # The two packages used to be told apart by scanning the text for
        # "ffmpeg" and "relaymanager".  Both words belong in the public package
        # now: it looks for an FFmpeg the machine already has, and says so in
        # its own documentation.  What separates the personal build is the
        # executable it adds, so check for that by name as well as by folder,
        # in case a future build puts it somewhere else.
        forbidden = {"ffmpeg.exe", "ffmpeg.sha256", "ffmpeg-components.txt",
                     "ffmpeg-imports.txt"}
        shipped = {Path(name).name.lower() for name in names}
        self.assertEqual(shipped & forbidden, set(),
                         "the public package must not carry a bundled FFmpeg")


if __name__ == "__main__":
    unittest.main()
