"""Bounded URL inspection and source-aware local Sonos playback."""
from dataclasses import dataclass
import ipaddress
import os
import socket
import time
from urllib.parse import quote, urljoin, urlsplit, urlunsplit, unquote
from xml.etree import ElementTree as ET
from .i18n import _
from .playback import source_identity
from .util import readable, transient, valid_url
from . import vendors


PLAYLIST_MIME = {"audio/x-scpls", "audio/mpegurl", "audio/x-mpegurl", "application/x-mpegurl", "application/vnd.apple.mpegurl"}
FILE_MIME = {".mp3": "audio/mpeg", ".flac": "audio/flac", ".ogg": "application/ogg", ".wav": "audio/wav",
             ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac", ".wma": "audio/x-ms-wma",
             ".aif": "audio/aiff", ".aiff": "audio/aiff"}


#: Some broadcast servers still offer only a key exchange that OpenSSL 3 has
#: dropped from its default list, so the handshake fails before a byte moves.
#: Widening the cipher list lets those stations work.  Certificate and
#: hostname checking stay fully on, which is the part that proves who answered.
LEGACY_CIPHERS = "DEFAULT@SECLEVEL=1"


class Canceled(Exception):
    pass


def describe_network_error(error):
    """Turn a request failure into something worth speaking.

    Without this every one of them reached the user as "Command failed", which
    says nothing about what to do next.
    """
    exceptions = vendors.requests().exceptions
    if isinstance(error, exceptions.SSLError):
        return _("Could not establish a secure connection to the station.")
    if isinstance(error, exceptions.ConnectTimeout):
        return _("The audio URL timed out.")
    if isinstance(error, exceptions.ReadTimeout):
        return _("The audio URL stopped responding.")
    if isinstance(error, exceptions.TooManyRedirects):
        return _("Playlist or redirect loop detected.")
    if isinstance(error, exceptions.ConnectionError):
        return _("Could not reach the audio URL. Check the URL and your network connection.")
    if isinstance(error, exceptions.RequestException):
        return _("Could not read the audio URL.")
    return None


class Fetcher:
    """Performs the probe requests, retrying a server with an older TLS setup."""

    def __init__(self):
        self._session = None
        self._compatible = None

    def _build(self, ciphers=None):
        requests = vendors.requests()

        class Session(requests.Session):
            def resolve_redirects(self, *args, **kwargs):
                # Even told not to follow a redirect, Requests prepares the next
                # request for Response.next, and reads the whole body to do so: a
                # server could fill NVDA's memory or hold the worker with one.
                return iter(())

        session = Session()
        # An address is played as it was typed; without this a .netrc on the
        # computer would add its password to it.
        session.auth = lambda request: request
        if ciphers is not None:
            import ssl

            context = ssl.create_default_context()
            context.set_ciphers(ciphers)

            class Adapter(requests.adapters.HTTPAdapter):
                def init_poolmanager(self, *args, **kwargs):
                    kwargs["ssl_context"] = context
                    return super().init_poolmanager(*args, **kwargs)

            session.mount("https://", Adapter())
        return session

    def __call__(self, url, **kwargs):
        if self._session is None:
            self._session = self._build()
        try:
            return self._session.get(url, **kwargs)
        except vendors.requests().exceptions.SSLError:
            if self._compatible is None:
                self._compatible = self._build(LEGACY_CIPHERS)
            return self._compatible.get(url, **kwargs)

    def close(self):
        for session in (self._session, self._compatible):
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass


@dataclass(frozen=True)
class AudioSource:
    url: str
    kind: str
    mime: str
    title: str


def clean_url(url):
    url = str(url or "").strip()
    if len(url) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in url) or not valid_url(url):
        raise RuntimeError(_("Enter an HTTP or HTTPS audio URL."))
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError as error:
        raise RuntimeError(_("Invalid port in URL.")) from error
    if port is not None and not 1 <= port <= 65535:
        raise RuntimeError(_("Invalid port in URL."))
    # A browser shows "https://радио.бг/поток.mp3" as typed, but a speaker
    # takes only ASCII: the host in IDNA, the rest percent-encoded.  Escapes
    # already there are kept.
    netloc = parts.netloc
    if not netloc.isascii():
        try:
            host = parts.hostname.encode("idna").decode("ascii")
        except UnicodeError as error:
            raise RuntimeError(_("Enter an HTTP or HTTPS audio URL.")) from error
        netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((parts.scheme.lower(), netloc, quote(parts.path, safe=URL_SAFE),
                       quote(parts.query, safe=URL_SAFE), ""))


#: What a URL may carry unescaped; "%" keeps the escapes it already has.
URL_SAFE = "/%:@!$&'()*+,;=-._~?[]"


class HomeAddress(RuntimeError):
    """Something on the internet leads into the local network."""


def _at_home(address):
    """Whether an address leads to this computer or into the local network."""
    try:
        found = socket.getaddrinfo(urlsplit(address).hostname, None)
        return any(not ipaddress.ip_address(entry[4][0].split("%")[0]).is_global for entry in found)
    except (OSError, ValueError):
        return False  # The request itself says what is wrong with it.


#: How long after an address could not be reached it is tried once more, in seconds.
SECOND_TRY = 1.0


def _unreachable(error):
    """Whether nothing answered, which may be over a second later.

    A computer or a router that was asleep needs a moment (the owner, 31
    December 2026: a station failed once and played right after another one).
    """
    exceptions = vendors.requests().exceptions
    while error is not None:
        if isinstance(error, exceptions.SSLError):
            return False
        if isinstance(error, (exceptions.ConnectionError, exceptions.Timeout)):
            return True
        error = error.__cause__
    return False


def resolve_audio(url, get=None, canceled=lambda: False):
    if canceled():
        raise Canceled()
    owned = None
    if get is None:
        owned = get = Fetcher()
    deadline = time.monotonic() + 20
    budget = [10]

    def check():
        if canceled():
            raise Canceled()
        if time.monotonic() >= deadline or budget[0] <= 0:
            raise RuntimeError(_("Audio URL lookup timed out."))

    def resolve(address, depth, visited):
        check()
        address = clean_url(address)
        # A list or a redirect from the internet has no business at home; an
        # address the user gave, and what it leads to there, does.
        if depth and _at_home(address) and not _at_home(clean_url(url)):
            raise HomeAddress(_("A link from the internet to your local network was blocked."))
        if address in visited or depth > 4:
            raise RuntimeError(_("Playlist or redirect loop detected."))
        visited = visited | {address}
        budget[0] -= 1
        try:
            response = get(address, stream=True, allow_redirects=False, timeout=(3, 4),
                           headers={"User-Agent": "SonosController/0.1",
                                    "Accept-Encoding": "identity"})
        except Canceled:
            raise
        except Exception as error:
            explanation = describe_network_error(error)
            if explanation is None:
                raise
            raise RuntimeError(explanation) from error
        with response:
            headers = {k.lower(): v for k, v in response.headers.items()}
            status = response.status_code
            if status in (301, 302, 303, 307, 308):
                location = headers.get("location")
                if not location:
                    raise RuntimeError(_("Redirect has no URL."))
                target = clean_url(urljoin(address, location))
                if urlsplit(address).scheme == "https" and urlsplit(target).scheme != "https":
                    raise RuntimeError(_("Insecure redirect from HTTPS rejected."))
                return resolve(target, depth + 1, visited)
            if status in (401, 403):
                raise RuntimeError(_("This audio URL requires authorization."))
            if status in (404, 410):
                raise RuntimeError(_("The audio URL was not found."))
            if status >= 400:
                raise RuntimeError(_("The audio URL answered with error {code}.").format(code=status))
            mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            path = urlsplit(address).path.lower()
            extension = os.path.splitext(path)[1]
            if mime in ("text/html", "application/xhtml+xml"):
                raise RuntimeError(_("This is a web page. Enter a direct audio URL."))
            playlist = mime in PLAYLIST_MIME or extension in (".m3u", ".m3u8", ".pls")
            if playlist:
                data = bytearray()
                for chunk in response.iter_content(4096):
                    check()
                    data.extend(chunk)
                    if len(data) > 65536:
                        raise RuntimeError(_("Playlist is too large."))
                text = data.decode("utf-8-sig", errors="replace")
                if "#EXT-X-" in text:
                    return AudioSource(address, "hls", "application/vnd.apple.mpegurl", _("Internet audio"))
                entries = []
                pls = extension == ".pls" or "[playlist]" in text.lower() or mime == "audio/x-scpls"
                for line in text.splitlines():
                    line = line.strip()
                    if not line or line.startswith(("#", "[")):
                        continue
                    if pls:
                        key, sep, value = line.partition("=")
                        if not sep or not key.lower().startswith("file") or not key[4:].isdigit():
                            continue
                        line = value.strip()
                    target = urljoin(address, line)
                    if valid_url(target):
                        if urlsplit(address).scheme == "https" and urlsplit(target).scheme != "https":
                            continue
                        entries.append(target)
                # Continuous Ogg streams can be reachable but rejected by Sonos.
                # Prefer explicit MP3/AAC alternatives while preserving ties and
                # retaining Ogg as a last choice when no preferred entry resolves.
                def priority(target):
                    extension = os.path.splitext(urlsplit(target).path.lower())[1]
                    return 2 if extension in (".ogg", ".opus") else 0 if extension in (".mp3", ".aac", ".m3u8") else 1
                entries.sort(key=priority)
                errors = []
                for target in entries[:8]:
                    try:
                        return resolve(target, depth + 1, visited)
                    except Canceled:
                        raise
                    except Exception as error:
                        errors.append(error)
                if errors and all(isinstance(error, HomeAddress) for error in errors):
                    raise errors[-1]
                raise RuntimeError(_("Playlist contains no reachable audio URL.")) from (errors or [None])[-1]
            if mime and not (mime.startswith("audio/") or mime in ("application/ogg", "application/octet-stream", "binary/octet-stream")):
                raise RuntimeError(_("The URL does not return audio."))
            # An Ogg stream may be Opus, which no speaker plays: knowing it now
            # spares twelve seconds of waiting for the speaker to give up.
            if mime == "audio/ogg" and b"OpusHead" in next(response.iter_content(512), b""):
                mime = "audio/opus"
            # Unknown MIME types need a small bounded sniff, not a whole stream download.
            if mime in ("", "application/octet-stream", "binary/octet-stream", "application/ogg"):
                sample = next(response.iter_content(512), b"")
                check()
                if sample.lstrip().lower().startswith((b"<!doctype html", b"<html")):
                    raise RuntimeError(_("This is a web page. Enter a direct audio URL."))
                if b"OpusHead" in sample:
                    mime = "audio/opus"
                elif sample.startswith(b"OggS"):
                    mime = "application/ogg"
                elif sample.startswith(b"fLaC"):
                    mime = "audio/flac"
                elif sample.startswith(b"RIFF") and sample[8:12] == b"WAVE":
                    mime = "audio/wav"
                elif sample.startswith(b"ID3"):
                    mime = "audio/mpeg"
                elif mime != "application/ogg":
                    mime = FILE_MIME.get(extension, "audio/mpeg")
            radio = any(k.startswith("icy-") for k in headers) or (mime.startswith("audio/") and "content-length" not in headers)
            title = readable(headers.get("icy-name", "")).strip() or unquote(os.path.basename(urlsplit(address).path)) or _("Internet audio")
            title = " ".join(title.split())[:160]
            return AudioSource(address, "radio" if radio else "file", mime or FILE_MIME.get(extension, "audio/mpeg"), title)

    try:
        try:
            return resolve(url, 0, set())
        except RuntimeError as error:
            if not _unreachable(error) or canceled():
                raise
        time.sleep(SECOND_TRY)
        budget[0] = 10
        return resolve(url, 0, set())
    finally:
        if owned is not None:
            owned.close()


def transport_candidates(source):
    # The legacy radio wrapper is only used for HTTP; converting HTTPS would
    # discard its transport scheme. HLS must retain its original manifest URI.
    if source.kind == "radio" and urlsplit(source.url).scheme == "http":
        return ["x-rincon-mp3radio:" + source.url.split(":", 1)[1], source.url]
    if source.kind == "file" and source.mime == "audio/mpeg" and urlsplit(source.url).scheme == "http":
        return [source.url, "x-rincon-mp3radio:" + source.url.split(":", 1)[1]]
    return [source.url]


def metadata(source, uri):
    didl = "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
    dc = "http://purl.org/dc/elements/1.1/"
    upnp = "urn:schemas-upnp-org:metadata-1-0/upnp/"
    root = ET.Element("DIDL-Lite", xmlns=didl)
    item = ET.SubElement(root, "item", id="-1", parentID="-1", restricted="true")
    ET.SubElement(item, "{" + dc + "}title").text = source.title
    ET.SubElement(item, "{" + upnp + "}class").text = "object.item.audioItem.audioBroadcast" if source.kind in ("radio", "hls") else "object.item.audioItem.musicTrack"
    if uri.startswith("x-rincon-mp3radio:"):
        # Match the metadata shape used by SoCo for the legacy radio transport.
        ET.SubElement(item, "desc", id="cdudn", nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/").text = "SA_RINCON65031_"
    else:
        ET.SubElement(item, "res", protocolInfo=f"http-get:*:{source.mime}:*").text = source.url
    return ET.tostring(root, encoding="unicode")


class SourceChanged(RuntimeError):
    """Somebody else gave the speaker something to play: there is nothing more to try."""


def _confirmed_start(player, uri, meta, canceled, progress, abort=None):
    def matches():
        return source_identity(player.get_current_media_info().get("uri", "")) == source_identity(uri)
    if canceled():
        raise Canceled()
    try:
        player.play_uri(uri, meta=meta, start=False)
    except Exception as error:
        if not transient(error) or not matches():
            raise
    if canceled():
        raise Canceled()
    pending = None
    try:
        player.play()
    except Exception as error:
        if not transient(error):
            raise
        pending = error
    progress(_("Starting..."))
    # Acknowledgment of Play is not confirmation of decoding. Allow radio
    # buffering, and never reset the URI while the device is transitioning.
    deadline = time.monotonic() + 12
    retries = 0
    playing = 0
    while time.monotonic() < deadline:
        if canceled():
            raise Canceled()
        try:
            state = player.get_current_transport_info()
            # Before the end of the conversion, which another source may have caused.
            if not matches():
                raise SourceChanged(_("Playback source changed."))
            if abort is not None and abort():
                raise RuntimeError(_("Local audio fallback failed."))
            status = state.get("current_transport_status", "OK")
            current = state.get("current_transport_state")
            if status not in ("", "OK", None):
                raise RuntimeError(_("The speaker rejected the stream."))
            if current == "PLAYING":
                playing += 1
                if playing >= 2:
                    return True
            else:
                playing = 0
            if (current in ("STOPPED", "PAUSED_PLAYBACK") and pending is not None
                    and str(getattr(pending, "error_code", "")) == "701" and retries < 2):
                retries += 1
                time.sleep(0.4)
                if canceled():
                    raise Canceled()
                try:
                    player.play()
                    pending = None
                except Exception as error:
                    if not transient(error):
                        raise
                    pending = error
        except Canceled:
            raise
        except Exception as error:
            if not transient(error):
                raise
            pending = error
        time.sleep(0.4)
    raise RuntimeError(NOT_STARTED) from pending


NOT_STARTED = _("The speaker did not start playing the stream.")


def _raise_direct_error(source, error):
    code = str(getattr(error, "error_code", ""))
    if code in ("704", "714"):
        raise RuntimeError(_("The speaker rejected the audio format.")) from error
    if source.mime == "application/ogg" and str(error) == NOT_STARTED:
        raise RuntimeError(_(
            "The speaker did not start the Ogg stream. Try the station’s MP3 or AAC URL.")) from error
    raise error


def _direct(player, source, canceled, progress):
    last_error = None
    candidates = transport_candidates(source)
    for index, uri in enumerate(candidates):
        try:
            _confirmed_start(player, uri, metadata(source, uri), canceled, progress)
            return True
        except Canceled:
            raise
        except Exception as error:
            last_error = error
            code = str(getattr(error, "error_code", ""))
            if code in ("714", "704") and index + 1 < len(candidates):
                continue
            raise
    if last_error is not None:
        raise last_error
    return False
