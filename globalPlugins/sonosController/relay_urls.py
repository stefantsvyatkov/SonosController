"""The FFmpeg fallback, layered over the direct URL player."""

from .i18n import _
from .relay import fallback_modes
from .urls import (
    AudioSource,
    Canceled,
    SourceChanged,
    _confirmed_start,
    _direct,
    _raise_direct_error,
    metadata,
    resolve_audio,
)
from .util import Played


#: Speaker responses that mean "wrong format", which local conversion can fix.
FORMAT_REFUSALS = (
    _("The speaker rejected the audio format."),
    _("The speaker rejected the stream."),
    _("The speaker did not start playing the stream."),
    _("Direct Sonos URL playback does not support Opus."),
)


class NeedsFFmpeg(Exception):
    """Something waits for the user to decide about FFmpeg; ``reason`` says what.

    ``STREAM``: the speaker refused a stream that conversion might have played.
    The text is what went wrong without FFmpeg, so whoever offers the download
    can say that as well as what may help.  ``FILES``: files cannot be
    normalized without it.  ``NEWER``: the downloaded one is an older version.
    ``again`` is the command to repeat once the user has answered.
    """

    STREAM, FILES, NEWER = "stream", "files", "newer"

    def __init__(self, problem="", reason=STREAM):
        super().__init__(problem)
        self.reason = reason
        self.again = None


def fallback_allowed(error):
    code = str(getattr(error, "error_code", ""))
    return code in ("703", "704", "714", "716", "737", "738", "739") or str(error) in FORMAT_REFUSALS


def _problem(source, error):
    """The refusal in words, as it is said when there is no conversion."""
    try:
        _raise_direct_error(source, error)
    except Exception as described:
        code = getattr(described, "error_code", None)
        return str(described) if code is None else _("Command unavailable. Sonos error {code}.").format(code=code)


def play_url(player, url, canceled=lambda: False, progress=lambda message: None,
             find_relay=lambda: None, relay_clients=()):
    """Try Sonos directly, then the isolated remux and transcode stages.

    ``find_relay`` is asked only after a refusal conversion can help with: most
    addresses play as they are, and looking for FFmpeg starts a program.
    """
    try:
        source = resolve_audio(url, canceled=canceled)
        if canceled():
            return ""
        player = player.group.coordinator
        direct_error = None
        if source.mime == "audio/opus":
            direct_error = RuntimeError(_("Direct Sonos URL playback does not support Opus."))
        else:
            try:
                if _direct(player, source, canceled, progress):
                    return Played(_("Playing {title}").format(title=source.title), source.title)
            except Canceled:
                return ""
            except Exception as error:
                direct_error = error
        if not fallback_allowed(direct_error):
            _raise_direct_error(source, direct_error)
        relay = find_relay()
        if relay is None:
            raise NeedsFFmpeg(_problem(source, direct_error)) from direct_error
        progress(_("Converting locally."))
        last_error = direct_error
        for mode in fallback_modes(source):
            session = None
            try:
                if canceled():
                    raise Canceled()
                session = relay.start(player, source, mode, relay_clients)
                local_source = AudioSource(session.url, "radio", session.content_type, source.title)
                _confirmed_start(
                    player,
                    session.url,
                    metadata(local_source, session.url),
                    canceled,
                    progress,
                    session.failed.is_set,
                )
                return Played(_("Playing {title}").format(title=source.title), source.title)
            except Canceled:
                if session is not None:
                    relay.stop(session)
                return ""
            except SourceChanged:
                # Another attempt would take the speaker back from whoever chose it.
                relay.stop(session)
                raise
            except Exception as error:
                last_error = error
                if session is not None:
                    requested = session.requested.is_set()
                    relay.stop(session)
                    if not requested:
                        raise RuntimeError(_(
                            "Local conversion could not be reached. Check firewall access for NVDA.")) from error
        raise RuntimeError(_("Local conversion could not start.")) from last_error
    except Canceled:
        return ""
