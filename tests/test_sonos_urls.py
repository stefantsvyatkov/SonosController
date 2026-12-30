"""URL validation and confirmation regressions without network access."""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
package = types.ModuleType('url_test_package')
package.__path__ = [str(Path(__file__).resolve().parents[1] / 'globalPlugins/sonosController')]
sys.modules[package.__name__] = package
from url_test_package import relay_urls, urls

class Response:
    def __init__(self, url, mime, body=b'', status=200, **headers):
        self.url, self.body, self.status_code = url, body, status
        self.headers = {'Content-Type': mime, **headers}
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def raise_for_status(self):
        if self.status_code >= 400: raise RuntimeError('HTTP failure')
    def iter_content(self, size): yield self.body

class Player:
    def __init__(self, states=('PLAYING', 'PLAYING'), error=None):
        self.group = types.SimpleNamespace(coordinator=self)
        self.states = iter(states)
        self.state = 'STOPPED'
        self.uri = ''
        self.calls = []
        self.error = error
    def play_uri(self, uri, **kwargs):
        self.calls.append('uri')
        self.uri = uri
    def play(self):
        self.calls.append('play')
        if self.error:
            error, self.error = self.error, None
            raise error
    def get_current_media_info(self): return {'uri': self.uri}
    def get_current_transport_info(self):
        self.state = next(self.states, self.state)
        return {'current_transport_state': self.state}

class UrlTests(unittest.TestCase):
    def test_another_source_is_seen_before_the_end_of_the_conversion(self):
        # The speaker left for another station, FFmpeg ended with an error, and the next attempt took it back.
        player = Player()

        def leave(uri, **kwargs):
            player.uri = 'x-rincon-mp3radio://example.com/chosen-on-the-phone'
        player.play_uri = leave
        with self.assertRaises(urls.SourceChanged):
            urls._confirmed_start(player, 'http://192.0.2.9:9000/x.mp3', '', lambda: False, lambda msg: None,
                                  lambda: True)

    def setUp(self):
        # Names are never looked up here: only what is written as an address is at home.
        def lookup(host, port):
            if not host.replace('.', '').isdigit():
                host = '93.184.215.14'
            return [(None, None, None, '', (host, 0))]
        patcher = patch.object(urls.socket, 'getaddrinfo', lookup)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_public_list_does_not_lead_into_the_home(self):
        asked = []
        def get(url, **kwargs):
            asked.append(url)
            if url.endswith('/list.m3u'):
                return Response(url, 'audio/x-mpegurl', b'http://192.168.1.1/reboot')
            if url.endswith('/moved'):
                return Response(url, 'audio/mpeg', status=302, Location='http://127.0.0.1:8080/x')
            return Response(url, 'audio/mpeg')
        for address in ('http://example.com/list.m3u', 'http://example.com/moved'):
            with self.assertRaisesRegex(RuntimeError, 'to your local network was blocked'):
                urls.resolve_audio(address, get=get)
        self.assertEqual(asked, ['http://example.com/list.m3u', 'http://example.com/moved'])
        # The user's own server at home may do both.
        self.assertEqual(urls.resolve_audio('http://192.168.1.5/list.m3u', get=get).url, 'http://192.168.1.1/reboot')
        self.assertEqual(urls.resolve_audio('http://192.168.1.5/moved', get=get).url, 'http://127.0.0.1:8080/x')

    def test_playlist_resolves_and_html_rejected(self):
        def get(url, **kwargs):
            if url.endswith('.pls'):
                return Response(url, 'audio/x-scpls', b'[playlist]\nFile1=https://example.com/stream\nTitle1=Radio')
            return Response(url, 'audio/mpeg')
        self.assertEqual(urls.resolve_audio('https://example.com/a.pls', get).url, 'https://example.com/stream')
        with self.assertRaisesRegex(RuntimeError, 'web page'):
            urls.resolve_audio('https://example.com', lambda *a, **kw: Response(a[0], 'text/html'))

    def test_hls_keeps_manifest_and_https(self):
        address = 'https://example.com/live.m3u8'
        source = urls.resolve_audio(address, lambda *a, **kw: Response(address, 'application/vnd.apple.mpegurl', b'#EXTM3U\n#EXT-X-VERSION:3\nsegment.ts'))
        self.assertEqual(source.kind, 'hls')
        self.assertEqual(urls.transport_candidates(source), [address])

    def test_redirect_downgrade_and_loop_rejected(self):
        address = 'https://example.com/live'
        for target, message in [('http://example.com/live', 'Insecure'), (address, 'loop')]:
            with self.assertRaisesRegex(RuntimeError, message):
                urls.resolve_audio(address, lambda *a, **kw: Response(address, '', status=302, Location=target))

    def test_playlist_tries_reachable_alternative(self):
        def get(address, **kwargs):
            if address.endswith('.m3u'): return Response(address, 'audio/mpegurl', b'missing\nworking')
            return Response(address, 'audio/mpeg', status=404 if address.endswith('missing') else 200)
        self.assertTrue(urls.resolve_audio('http://example.com/list.m3u', get).url.endswith('/working'))

    def test_unsafe_urls_rejected(self):
        for address in ['file:///music.mp3', 'http://user:password@example.com/a', 'http://:password@example.com/a', 'http://example.com:99999/a', 'http://example.com/a\nb']:
            with self.assertRaises(RuntimeError): urls.clean_url(address)

    def test_701_retries_only_play(self):
        class NotReady(Exception): error_code = '701'
        player = Player(('STOPPED', 'TRANSITIONING', 'PLAYING', 'PLAYING'), NotReady())
        with patch.object(urls.time, 'sleep'):
            urls._confirmed_start(player, 'http://example.com/live', '', lambda: False, lambda msg: None)
        self.assertEqual(player.calls, ['uri', 'play', 'play'])

    def test_timeout_after_success_does_not_restart(self):
        # A timeout may arrive after the speaker has already started.
        player = Player(error=TimeoutError())
        with patch.object(urls.time, 'sleep'):
            urls._confirmed_start(player, 'http://example.com/live', '', lambda: False, lambda msg: None)
        self.assertEqual(player.calls, ['uri', 'play'])

    def test_stopped_is_not_success(self):
        player = Player(('STOPPED',))
        with patch.object(urls.time, 'sleep'), patch.object(urls.time, 'monotonic', side_effect=range(30)):
            with self.assertRaisesRegex(RuntimeError, 'did not start'):
                urls._confirmed_start(player, 'http://example.com/live', '', lambda: False, lambda msg: None)

    def test_cancel_does_not_touch_speaker(self):
        player = Player()
        self.assertEqual(relay_urls.play_url(player, 'http://example.com/live', canceled=lambda: True), '')
        self.assertEqual(player.calls, [])

    def test_changed_source_is_not_success(self):
        player = Player()
        player.get_current_media_info = lambda: {'uri': 'http://example.com/other'}
        with self.assertRaisesRegex(RuntimeError, 'source changed'):
            urls._confirmed_start(player, 'http://example.com/live', '', lambda: False, lambda msg: None)

    def test_format_rejection_tries_second_direct_transport(self):
        class Rejected(Exception): error_code = '714'
        source = urls.AudioSource('http://example.com/live', 'radio', 'audio/mpeg', 'Radio')
        with patch.object(relay_urls, 'resolve_audio', return_value=source), patch.object(urls, '_confirmed_start', side_effect=[Rejected(), True]) as start:
            self.assertEqual(relay_urls.play_url(Player(), source.url), 'Playing Radio')
            self.assertEqual(start.call_count, 2)


    def test_playlist_prefers_explicit_aac_over_ogg(self):
        requested = []
        def get(address, **kwargs):
            requested.append(address)
            if address.endswith('.m3u'):
                return Response(address, 'audio/mpegurl', b'#EXTM3U\nradio.ogg\nradio.aac')
            return Response(address, 'audio/aac')
        source = urls.resolve_audio('http://example.com/radio.m3u', get)
        self.assertTrue(source.url.endswith('radio.aac'))
        self.assertEqual(len(requested), 2)

    def test_failed_ogg_has_actionable_error(self):
        source = urls.AudioSource('http://example.com/radio.ogg', 'radio', 'application/ogg', 'Radio')
        with self.assertRaisesRegex(RuntimeError, 'MP3 or AAC'):
            urls._raise_direct_error(source, RuntimeError(urls.NOT_STARTED))

    def test_opus_is_detected(self):
        sample = b"OggS" + b"\0" * 24 + b"OpusHead"
        source = urls.resolve_audio("http://example.com/live", lambda *a, **kw: Response(a[0], "application/octet-stream", sample))
        self.assertEqual(source.mime, "audio/opus")

    def test_opus_served_as_audio_ogg_is_detected(self):
        # Icecast serves Opus as audio/ogg; found on the owner's Play, 10 November 2026.
        sample = b"OggS" + b"\0" * 24 + b"OpusHead"
        source = urls.resolve_audio("http://example.com/live", lambda *a, **kw: Response(a[0], "audio/ogg", sample))
        self.assertEqual(source.mime, "audio/opus")

    def test_not_found_and_server_errors_are_said(self):
        for status, said in ((404, "was not found"), (410, "was not found"), (500, "error 500"),
                             (503, "error 503")):
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, said):
                urls.resolve_audio("http://example.com/live",
                                   lambda *a, **kw: Response(a[0], "text/plain", status=status))

    def test_a_url_as_a_browser_shows_it_reaches_the_speaker_in_ascii(self):
        self.assertEqual(urls.clean_url("http://example.com/Вложена%20папка/песен.mp3?име=да"),
                         "http://example.com/%D0%92%D0%BB%D0%BE%D0%B6%D0%B5%D0%BD%D0%B0%20%D0%BF%D0%B0%D0%BF%D0%BA%D0%B0"
                         "/%D0%BF%D0%B5%D1%81%D0%B5%D0%BD.mp3?%D0%B8%D0%BC%D0%B5=да".replace("да", "%D0%B4%D0%B0"))
        self.assertEqual(urls.clean_url("http://пример.бг:8000/a.mp3"), "http://xn--e1afmkfd.xn--90ae:8000/a.mp3")
        self.assertEqual(urls.clean_url("http://example.com/a%20b.mp3?x=1&y=%2F"), "http://example.com/a%20b.mp3?x=1&y=%2F")

    def test_a_station_name_in_utf8_is_read_as_utf8(self):
        name = "Радио Тест".encode("utf-8").decode("latin-1")
        source = urls.resolve_audio("http://example.com/live",
                                    lambda *a, **kw: Response(a[0], "audio/mpeg", **{"icy-name": name}))
        self.assertEqual(source.title, "Радио Тест")
        source = urls.resolve_audio("http://example.com/live",
                                    lambda *a, **kw: Response(a[0], "audio/mpeg", **{"icy-name": "Café FM"}))
        self.assertEqual(source.title, "Café FM")
