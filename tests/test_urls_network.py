"""How the URL probe reports network failures, and which servers it tolerates.

A station on an HTTPS address could not be played: the server still
offers only a key exchange OpenSSL 3 has dropped from its default cipher list,
so the handshake failed and the raw requests exception reached the user as
"Command failed. Try again."
"""

import http.server
import os
import ssl
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import load

urls = load("urls")
exceptions = load("vendors").requests().exceptions


class NetworkMessages(unittest.TestCase):
    """Every failure the probe can hit must say what went wrong."""

    def test_each_failure_has_its_own_wording(self):
        seen = {}
        for error in (exceptions.SSLError("x"), exceptions.ConnectTimeout("x"),
                      exceptions.ReadTimeout("x"), exceptions.ConnectionError("x"),
                      exceptions.RequestException("x")):
            message = urls.describe_network_error(error)
            self.assertTrue(message, f"{type(error).__name__} has no message")
            seen[type(error).__name__] = message
        self.assertEqual(len(set(seen.values())), len(seen), f"wording repeats: {seen}")

    def test_an_unrelated_error_is_left_alone(self):
        self.assertIsNone(urls.describe_network_error(ValueError("not a request")))

    def test_the_resolver_raises_something_speakable(self):
        """A bare requests error reaches the user as a useless generic message."""
        def refuse(*args, **kwargs):
            raise exceptions.SSLError("handshake failure")

        with self.assertRaises(RuntimeError) as caught:
            urls.resolve_audio("https://example.com/a.mp3", get=refuse)
        self.assertIn("secure connection", str(caught.exception))

    def test_canceling_still_cancels(self):
        def refuse(*args, **kwargs):
            raise exceptions.SSLError("handshake failure")

        with self.assertRaises(urls.Canceled):
            urls.resolve_audio("https://example.com/a.mp3", get=refuse,
                               canceled=lambda: True)


class RealRequests(unittest.TestCase):
    """What the bundled Requests does by itself, against a server on this computer."""

    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def test_the_body_of_a_redirect_is_not_read(self):
        """Requests reads it whole even when told not to follow, and this one never ends."""
        sent = []

        class Endless(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/audio":
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mpeg")
                    self.end_headers()
                    self.wfile.write(b"\xff\xfb" * 512)
                    return
                self.send_response(302)
                self.send_header("Location", "/audio")
                self.end_headers()
                try:
                    while len(sent) < 2000:
                        self.wfile.write(b"x" * 65536)
                        sent.append(1)
                except OSError:
                    pass

        address = self.serve(Endless)
        source = urls.resolve_audio(address + "/start")
        self.assertEqual(source.url, address + "/audio")
        self.assertLess(len(sent), 500)

    def test_a_password_saved_on_the_computer_is_not_sent(self):
        seen = []

        class Audio(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()

        with tempfile.TemporaryDirectory() as folder:
            netrc = Path(folder) / "netrc"
            netrc.write_text("machine 127.0.0.1 login someone password secret\n", encoding="utf-8")
            with patch.dict(os.environ, {"NETRC": str(netrc)}):
                urls.resolve_audio(self.serve(Audio) + "/audio")
        self.assertEqual(seen, [None])


class SecondTry(unittest.TestCase):
    """A computer or a router that was asleep: the first address failed, the same one played later."""

    ADDRESS = "http://example.com/live.mp3"

    def resolve(self, *answers):
        """What comes of it, and how many requests were made."""
        asked = []

        def get(address, **kwargs):
            asked.append(address)
            answer = answers[min(len(asked), len(answers)) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

        with patch.object(urls.time, "sleep"):
            try:
                return urls.resolve_audio(self.ADDRESS, get=get).kind, len(asked)
            except RuntimeError as error:
                return str(error), len(asked)

    def station(self):
        response = unittest.mock.MagicMock(status_code=200, headers={"Content-Type": "audio/mpeg", "icy-name": "Rock"})
        response.__enter__.return_value = response
        return response

    def test_what_did_not_answer_is_asked_once_more(self):
        for error in (exceptions.ConnectTimeout("x"), exceptions.ConnectionError("x"), exceptions.ReadTimeout("x")):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.resolve(error, self.station()), ("radio", 2))

    def test_only_once_more(self):
        self.assertEqual(self.resolve(exceptions.ConnectTimeout("x")), ("The audio URL timed out.", 2))

    def test_an_answer_is_final(self):
        refused = unittest.mock.MagicMock(status_code=404, headers={})
        refused.__enter__.return_value = refused
        self.assertEqual(self.resolve(refused), ("The audio URL was not found.", 1))
        self.assertEqual(self.resolve(exceptions.SSLError("x")),
                         ("Could not establish a secure connection to the station.", 1))


class LegacyTls(unittest.TestCase):
    def test_a_handshake_failure_is_retried_with_a_wider_cipher_list(self):
        attempts = []

        class Session:
            def __init__(self, tag):
                self.tag = tag

            def get(self, url, **kwargs):
                attempts.append(self.tag)
                if self.tag == "default":
                    raise exceptions.SSLError("handshake failure")
                return "response"

            def close(self):
                pass

        fetcher = urls.Fetcher()
        fetcher._build = lambda ciphers=None: Session("default" if ciphers is None else "wide")
        self.assertEqual(fetcher("https://example.com/a.mp3"), "response")
        self.assertEqual(attempts, ["default", "wide"])

    def test_the_wider_list_still_verifies_the_certificate(self):
        """Widening ciphers must not become 'trust anything'."""
        fetcher = urls.Fetcher()
        contexts = []
        real = ssl.create_default_context

        def record(*args, **kwargs):
            context = real(*args, **kwargs)
            contexts.append(context)
            return context

        with patch.object(ssl, "create_default_context", record):
            fetcher._build(urls.LEGACY_CIPHERS)
        self.assertEqual(len(contexts), 1)
        context = contexts[0]
        self.assertTrue(context.check_hostname, "hostname checking was turned off")
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED,
                         "certificate verification was turned off")

    def test_the_wider_list_actually_adds_the_missing_cipher(self):
        strict = {c["name"] for c in ssl.create_default_context().get_ciphers()}
        wide = ssl.create_default_context()
        wide.set_ciphers(urls.LEGACY_CIPHERS)
        added = {c["name"] for c in wide.get_ciphers()} - strict
        self.assertTrue(added, "the wider list offers nothing new; the retry is pointless")


if __name__ == "__main__":
    unittest.main()
