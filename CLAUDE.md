# Sonos Controller - developer notes

An NVDA global plugin (NVDA 2026.1.1+, Python 3.13) that controls Sonos speakers on the local network from a
persistent keyboard layer. The user guide is `doc/en/readme.html`; it is written by hand and holds only what users
need. Everything about building and testing is here.

It has no changelog until the second public version (the owner, 30 December 2026). From then on the changelog names the
version, so it changes together with `manifest.ini`.

The guide has the look every app's documentation shares (the owner, 25 November 2026; BST Radio's
`Windows\shared\README.md`, "Documentation pages"): `color-scheme: light dark`, so it follows Windows' light or dark
theme, Verdana at 1.2rem, centered headings, and no color or background of its own.

Its text does not repeat itself (the owner, 30 December 2026): no word comes back in every line of a list or twice in a
sentence where it can be left out ("Space or Enter - Play.", "F2 - Rename."), and the keys the favorites, history and
alarm lists share are written once, under Menus. README.md is as short as TikTok Live Reader's: what the add-on does, a
link to the guide and the license. The link opens the guide as a page of GitHub Pages (main, the root folder);
`.nojekyll` makes GitHub serve the files as they are, with nothing to build that could fail.

## Layout

| Path | What it holds |
|---|---|
| `globalPlugins/sonosController/` | the add-on itself |
| `globalPlugins/sonosController/_vendor/` | generated private dependency tree (SoCo and friends) |
| `doc/en/readme.html` | the user guide, packaged with the add-on |
| `tests/` | unit tests and emulator-driven end-to-end tests |
| `tools/` | build, vendoring, and the NVDA emulator |
| `tools/harness/` | headless NVDA + simulated Sonos household |
| `sandbox/` | the same add-on in real NVDA, in a Windows Sandbox |
| `build/` | generated packages and the pip staging area; not committed |

## Working on it

```bash
python -m unittest discover -s tests -v   # everything, no hardware needed
python tools/harness/scenarios.py         # walk through the behavior as speech
python tools/build.py                     # build/SonosController-<version>.nvda-addon
ruff check globalPlugins tools sandbox    # ruff 0.14.5, settings in pyproject.toml
```

The tests run with Python 3.13 before every push, as NVDA and the GitHub workflow (`Tests and build`) have it: each failed
run there sends the owner an email. From 27 to 30 December 2026 sixteen did, over one test that passed on 3.14 only.

`tools/build.py` takes the version from `manifest.ini`, so that file is the one place a release number lives. The
version is the date of the build, year.month.day with the month and day in two digits (2026.12.04); every build of
one day has that day's name and replaces the earlier one (the owner's rule of 2 December 2026, for every app). The
build is deterministic and refuses a package that carries an executable or native extension. It takes only the files
its patterns name plus those the `_vendor` manifest lists, stops at any other file in those folders, and replaces the day's earlier package only
once the new one has passed its checks.

The add-on's name in `manifest.ini` is SonosController (the owner, 30 December 2026). The package folder, the section in
NVDA's configuration and the saved files keep `sonosController`, so nothing saved is lost. NVDA compares add-on names
without regard to capitals, so the new name replaces an installed `sonosController`.

For development, the junction `%APPDATA%\nvda\addons\SonosController` points at this project root and its name
matches `manifest.ini`. Restart NVDA after updating the checkout, and do not install a second copy alongside it.

## Conventions

- The interface is English. Strings go through gettext (`i18n.py`), so a translation can be added later without
  touching the code.
- Every message is one whole string with placeholders (`Group. {rooms}. Press Space to select, Enter to apply.`),
  never pieces joined with punctuation: the owner reviews and edits the list, and a translator needs whole
  sentences (the owner's poll answer, 10 November 2026). Text that goes inside a comma list (a room name, track
  details) has no full stop of its own. The owner's wording, edited on 10 November 2026, is the reference.
- Commit messages are one short line in the imperative, with no body and no trailer.
- The layer's keys are fixed; there is no NVDA settings panel.

## Settled behavior

These came from use with a screen reader. Do not change them without asking.

- Normal wx controls (sliders, dropdowns), with their direction fixed: Up gives the larger value everywhere.
- Page Up and Page Down move 5 wherever Up and Down change a value, in the arrows' direction, the volume included.
  In the favorites and alarm lists they move five entries.
- The alarm's hour and minute wrap (23 -> 00), page keys with them; the duration fields stop at their ends.
- Left and Right go round where they choose: a setting that is on or off, the surround music mode, repeat, and both rows
  of the sleep timer (`util.around`; the owner's poll, 30 December 2026). Every level stops at its ends, the room volume
  above all: one press of Left at 0 would put a speaker at 100 percent. Page Up and Page Down stop at the ends too.
- A new alarm repeats Once, and Once is first in the list.
- The alarm's volume slider has no 0, 100 or value labels (the owner's poll answer, 10 November 2026): they are
  loose static texts, which NVDA read with the dialog as "Volume 0 100". The slider says its value when reached.
- Grouping and transfer: Left and Right choose, Up and Down keep moving the volume.
- Shift+G splits the selected group at once, without asking: the playing room (the coordinator) keeps
  playing, the others stop and stand alone. The word is "split" in every string and in the guide, never "ungroup",
  which the owner's voice reads strangely (the owner's poll, 30 December 2026).
- Seeking says nothing when it works: the jump is heard, and E says the position (the owner, 30 December 2026). The
  place in a list after the name in F and H ("3 of 10") stays (the poll of the same day).
- In the guide's list of shortcuts, a key that opens a menu is followed by the menu's name alone ("A - Alarms."),
  without "Open" on every line (the owner, 30 December 2026).
- F has two sections, Sonos favorites and Local favorites, switched with Left and Right; each keeps its place.
  Shift+F adds what the add-on is playing (a U address, a file or a folder) to Local favorites, and in the
  history the selected entry. What the Sonos app started goes to Sonos favorites, without asking: the station, or
  the album, playlist or song the queue was started with (the owner's poll, 11 November 2026). Delete asks before
  removing, in both sections of F and in the history alike (No is the default); F2 renames. A Sonos favorite
  added, renamed or removed here changes for the whole home, through SoCo's `favorites` (CreateObject,
  UpdateObject, DestroyObject), and the list is read again after. H lists what the add-on played, newest first,
  the last 50; a replay moves to the top and keeps a name given with F2 (the owner's polls, 10 November 2026;
  Sonos favorites editable by the poll of that evening).
- "Line in" has no hyphen, in the strings and in the guide: the owner's voice reads "Line-in" strangely (31 December 2026).
- Speaker settings name the speaker once, when the selection reaches it, and never twice ("Move 2, Sonos Move 2").
- Long messages and the voice announcements stay.
- A main-layer command pressed inside a menu leaves the menu and says only its own result; Escape says "Sonos" (the
  owner's poll, 27 December 2026).
- Enter, Delete, F2 and N belong to the menus. Where they have nothing to do, in the main layer too, they do nothing and
  say nothing, the layer stays on, and the program behind does not get them (`MODE_ONLY`; the owner's poll, 28 December
  2026). Any other key that is not the layer's still turns it off and goes through.
- Space in F and H plays the selected entry, like Enter (the same poll).
- Every window of the add-on opens in the center of the screen (the owner, 28 December 2026): `CenterOnScreen`, never
  `CenterOnParent`, since the parent is NVDA's hidden window near the corner. The sandbox measures each one. Windows
  places two kinds itself: a question about 30 pixels above the middle, and the file and folder pickers where they were
  last.
- Speaker settings do not offer the fixed line output of a Port or Connect (the same poll): switched on by accident it
  can send an amplifier to full volume, and the Sonos app has it. A refused volume change is still named.
- When one of the add-on's dialogs closes in the layer, the add-on says its result and NVDA nothing of the window
  the focus goes back to: while the user is still in the layer, nothing else is worth saying. Escape or No says where
  the user is back: the entry, the alarm, or "Sonos" after U and Control+F (the owner's polls, 3 December 2026).
  NVDA's foreground handler stops all speech, and it cut the result 35 to 100 ms in. So `event_foreground`,
  `event_focusEntered` and `event_gainFocus` run NVDA's own handlers for that return with the speech mode off
  (`speech.cancelSpeech` and `speak` do nothing then), only for windows outside NVDA's process, and for
  `RETURN_WINDOW` after a key pressed in the dialog or after its close: in real NVDA the return was once handled
  before ShowModal gave control back (Escape in the rename dialog). A key that switches windows (Alt+Tab, the
  Windows key, Control+Escape) ends that wait. Braille still follows the focus. Only the program that was in front when
  the dialog opened is a return: another one that comes in front is said, also in the middle of the return. Leaving the layer or unloading the add-on
  turns speech back on at once.
- Escape while rooms are being grouped, split or moved still says how it ended, wherever the user is by then:
  some rooms may already have changed, or the result was already waiting to be said. "Canceling..." is said only once
  the first room is about to change (`began` in `grouping.py` and `transfer.py`).
- Editing an alarm changes only what was edited. The dialog names the sound it recognizes, but unless another one is
  chosen the alarm keeps its URI, metadata and play mode; the seconds of its time and duration stay until those are
  changed.

## Dependencies

Pinned in `requirements-sonos.txt` and installed outside the add-on, so NVDA never loads them from a development
checkout:

```bash
python -m pip install -r requirements-sonos.txt --target build/vendor-src
```

That staging area is only needed to re-pin a dependency. `python tools/vendorize.py` regenerates the private
`_vendor` tree from it and `python tools/vendorize.py --check` audits it. The generated tree lives in the add-on's
private module namespace, so it never uses or replaces another add-on's top-level SoCo, Requests, urllib3 or ifaddr.
It refuses a staging area whose versions differ from the pinned ones or that lacks a license file.
It replaces SoCo's two lxml uses with standard-library XML, so the package ships no native extensions, and its XML
diagnostics do not need `xml.dom`, which frozen NVDA lacks (`tools/check_soco_logging.py`).

Every change to the tree is made by `vendorize.py`; a file edited by hand is lost at the next regeneration. That
happened with the `xml.dom` guard in SoCo's `utils.prettify` when SoCo went to 0.32.2. SoCo prettifies every SOAP
body for a debug line whether or not anything logs it, so in NVDA each command failed and discovery said "local
control on port 1400 is unavailable". The emulator and the sandbox replace SoCo, so neither could see it. Two tests
in `tests/test_vendor_isolation.py` guard it now:

- One drives the vendored SoCo over HTTP against a local stand-in speaker with `xml.dom` missing.
- One checks every unguarded standard-library import against an installed NVDA's `library.zip`.

More patches there keep the only worker thread from waiting for good and let ended work go, each with a test:
`get_speaker_info` (which `play_from_queue` calls too) gets the configured timeout, an ended event subscription is no
longer registered for exit, one whose time ran out included, the request that stops the event listener has a timeout,
and the listener closes its socket when it ends, reads at most 1 MiB of an event and waits ten seconds for it.

## FFmpeg

The package ships no executable: a binary inside an add-on brings its license obligations along, and the store has
no reason to trust one. `ffmpeg.py` looks for an FFmpeg the machine has (the `ffmpegPath` setting, then the copy
downloaded earlier, then PATH) and, failing that, downloads the pinned official Windows build into NVDA's configuration
folder. The download stops past the known size and is checked against its SHA-256 before anything is unpacked. Only
`ffmpeg.exe` and its license are kept, an earlier copy stays until the new one is in its place, and a candidate must
identify itself as an FFmpeg that can make MP3 before it is used.

A new version reaches the user with an add-on update (the owner's poll, 31 December 2026): `ffmpeg.VERSION`, `SIZE` and
`SHA256` name the pinned one, `version.txt` beside the downloaded copy says what it is, and `outdated` compares them for
that copy alone, never for the user's own FFmpeg. The next command that needs FFmpeg then asks. No keeps the older one
and is remembered for that version (`ffmpegDeclined`), so it is asked once for each. The question comes before the
add-on has started any FFmpeg in the session, so the copy is not in use when it is replaced. The downloaded copy, checked
by its digest, is not asked to identify itself: a slow start of Windows' would offer the same download again.

The speaker is always tried directly first, and FFmpeg is looked for only after a refusal conversion can help with, on
the worker thread and without holding a lock. Nothing is fetched until the user says yes: `NeedsFFmpeg`
(`relay_urls.py`) carries the reason (a refused stream, files to normalize, a newer version) and the command to repeat,
the layer offers the download (`_offerFFmpeg`), and repeats the command after it. The question
and `DownloadDialog` are one modal block, so the layer's keys belong to the dialog until it closes; Cancel closes it at
once, says "Sonos", and the download thread ends by itself. Declining leaves playback as it was.

One stream is converted at a time for the whole home (the owner, 27 December 2026). It ends when another one starts,
when the speaker closes its connection, as it does when it plays something else, or when the add-on unloads. The
add-on does not guess which room has it.

Space stops a converted stream and never pauses it, though the speaker offers Pause: Play after a pause made the speaker
ask for the rest of the stream, which has none, and it went silent after the add-on had said "Play" (the owner's
speakers, 28 December 2026). After Stop it plays. A short file is converted and sent whole before the speaker reports that
it plays; the end of FFmpeg's output counts as a failure only when FFmpeg says so. When somebody else gives the speaker
another source during the conversion, the other attempts are not made (`urls.SourceChanged`).

`tests/test_ffmpeg.py` serves a stand-in archive from a local HTTP server, so no test touches the network; it covers
a good download, a tampered one, cancellation, and that neither failure leaves a half-written FFmpeg behind.

## Normalizing files from the computer

Songs from this computer are brought to about the same loudness (the owner, 31 December 2026): "Normalize computer
files" in Control+P, off by default: who wants it turns it on. Without FFmpeg the first file after that asks once; No turns
the setting off, and turning it on again asks at the next file.

- `leveling.py` measures a song with FFmpeg's `ebur128` and aims at -16 LUFS. A quiet one is raised by 12 dB at most and
  never so far that its loudest sample passes -1 dB. Only the first fifteen minutes are measured, so a longer recording is
  never raised. The files on the disk are never touched, and one that cannot be measured is played as it is.
- `mp3gain.py` changes an MP3 as it is sent: the `global_gain` of every frame, in steps of 1.5 dB, with the checksum put
  right. Nothing is encoded again and the size stays, so ranges and seeking work. A level the file itself names
  (iTunNORM, ReplayGain) is made unknown, since some speakers may follow it and the song would be changed twice.
- Anything else is turned into a FLAC in a temporary folder and gets a `.flac` address. Lossless files over 150 MB and
  others over 25 MB are played as they are, since the speaker would wait too long, and an MP3 over 100 MB too, since it is
  walked through from its start for every part asked for. The last eight a speaker asked for are kept, the folder goes
  when the add-on ends, and one left by a crash is removed after a day.
- A song keeps the level, or the file, it was first sent with until it is played from the add-on again, since the speaker
  asks for its start several times: `Share.steps` and `Share.sent`. When its FLAC is gone and cannot be made again, the rest is refused, never taken from the original.
- The first two songs, by the order the speaker really has in its queue, are ready before Play, and the next two are
  prepared while one plays (`AHEAD`). A speaker looks at the second one before it starts the first and answers Play only
  then: a slow second song once made Play time out, which the add-on called a failure. A late answer to Play is now
  checked against the state.
- A speaker goes by the address: the original sent under a `.flac` address is not played, whatever its Content-Type, a
  redirect to its own address included, and an address without an extension plays but has no length and no seeking. So
  when the first two are not ready in time, or the first cannot be converted, the queue is filled again with the files as
  they are (`LocalFiles.play`). A later one the speaker skips, and it waits ten seconds for an answer (a Move 2, 31 December 2026).
- FFmpeg usually needs 0.2 seconds for a song, but Windows sometimes holds a program up for seconds, once for a minute,
  as it starts. A speaker is kept waiting 8 seconds at most. For what can be played as it is, an MP3 or the first song,
  the next wait is half a second until FFmpeg answers in time again (`Leveling.wait`).
- Tried on a Move 2 at 1 percent (31 December 2026): MP3, FLAC, M4A, Ogg, WAV, WMA and 96 kHz AIFF play with the right
  length, title and seeking, one runs into the next, and with Shuffle on the first song is the one prepared. A speaker
  asks for a file from its start several times, for its last 128 bytes, and for the next song a few seconds after the
  current one begins; the longest wait for a FLAC was 0.8 seconds.
- A speaker crackles as it goes on after seeking in a file: an MP3 entered in the middle lacks the data of the frames before,
  and with FFmpeg's decoder the first 30 to 80 ms come out wrong too. A speaker mostly seeks in what it has already fetched
  and asks for nothing. The owner listened to five ways on an Era 100 pair (31 December 2026): as it was and with Pause and Play
  around the jump it crackled; as FLAC there was a low click; the same MP3 laid out so that no frame leans on another seemed
  clean; muted for the moment was the best. So `Controller._seek` mutes the group's rooms (not one that is muted already)
  until the music goes on at the new place and 0.2 seconds more, and tries three times to give the sound back. Only for files
  (`CRACKLING`): the owner has not complained about a music service. A jump made in the pause is muted when Space plays again
  (`_resume`), since the crackle comes only then. The place is read again once the rooms are muted: a room that does not answer
  takes three seconds, and the next song may have begun. The rooms muted just now are in `Controller.muted`; the add-on ends in
  one second, but gives such a room three more, or it would stay silent after NVDA.
- Measured on the same pair with recordings of an hour and a half (31 December 2026; MP3 with a constant and a changing
  bitrate, FLAC, WAV, M4A, Ogg, a normalized MP3): the speaker says TRANSITIONING within 0.1 seconds of a jump and PLAYING
  after half a second, as the music begins; Ogg and a place not fetched yet take 1 to 1.5 seconds. On a slow network it loads
  for 3 to 8 seconds, still says for up to a second that it plays at the old place, and may answer the jump late. `_settle` waits
  for both, 12 seconds at most, and ends at once when another command waits.
- A key held down gives some thirty jumps a second, more than a speaker takes. Those waiting are added together into one
  (`_followingJumps`), so each press counts and nothing goes on after the key is let go. The limit of eight waiting commands
  (`MOST_WAITING`) is not for them.
- An MP3 with a changing bitrate that does not say how long it is gets a wrong length from the speaker (37 minutes for 87),
  and its jumps go by that. Past that length a jump would land near the end of the file, so it is refused.

## Playback and discovery

- URL playback inspects a bounded response, follows validated HTTP/HTTPS redirects, resolves M3U/PLS lists (MP3/AAC
  alternatives before Ogg) and keeps HLS manifests. HTML pages and authenticated URLs are rejected. HTTPS is never
  rewritten to HTTP.
- Some broadcast servers offer only a key exchange OpenSSL 3 dropped from its default list. Such a server is retried
  with a wider cipher list; the certificate and host name are still checked in full. Each network failure has its
  own wording (`urls.describe_network_error`).
- An address that does not answer is tried once more after a second, the whole lookup, before the failure is said: a
  station failed at the first try and played a minute later (the owner, 31 December 2026). Any answer is final, a 404 too.
- Success is announced only after the coordinator reports the selected URI and a repeated PLAYING state. A transient
  701 may retry Play without resetting the stream; buffering is allowed up to 12 seconds.
- Favorite playback separates source selection from Play and verifies the actual source after an ambiguous response.
- Local files are served by a small HTTP server bound to the interface that reaches the speaker: random URLs for the
  chosen files only, GET, HEAD and byte ranges, no directory listing, 32 connections at most. The add-on creates no
  firewall rules. `serving.py` holds what this server and the FFmpeg relay share.
- A room with Shuffle on puts the queue in an order of its own as it is filled, so it starts with another file than the
  first one added. Any file the speaker fetched shows that it plays; waiting for the first one said "Could not confirm
  playback" over music that played (the owner, 31 December 2026).
- The last 32 files or folders played stay served, by when a speaker last fetched from them (`MAX_SHARES`). Which room
  still plays one is not known for certain: the Sonos app moves music too, and an Amp Multi has one address for all
  its rooms.
- Local files replace the room's queue, so a queue that is not empty is replaced only after a question, No by default,
  unless every track in it is one the add-on put there. The answer holds for that room and that queue (`update_id`)
  alone: another queue by then is asked about again. Rooms grouped while the dialog was open stop it.
- A playlist or a redirect from the internet that points into the local network is refused; an address of the user's
  own at home may lead there.
- Discovery saves up to 32 speaker IPv4 addresses in NVDA's configuration and probes them first on entry; SSDP runs
  only when none answers, and stops after the response window once one speaker has replied (four seconds if none
  does). Addresses are hints, never saved room or group state. A player's port comes from its SSDP LOCATION or the
  topology, so the further rooms of an Amp Multi, which share its address on other ports, are found too.
- A command runs in the selected room or not at all. When that room does not answer, `Controller.current()` says so
  ("Living Room, not responding") and changes nothing; it once took the first room instead, and raised its volume without
  naming it (Fable's review, 28 December 2026). Only opening the layer and Left and Right, which name the room they reach,
  go on elsewhere (`moving=True`).
- A key held down repeats faster than a speaker answers. A volume or settings step (`STEPS`) that waits last in the queue
  is not put there again: eight of them once went on for more than four seconds after Page Up was let go. After another
  command it counts again, since it is for another room or setting.
- The topology is shared, so `Controller.groups()` asks the selected room first and skips a room that does not
  answer: a portable gone to sleep must not stop the others being listed. A battery read that times out is
  reported as unread rather than failing the whole group.
- Ultra soundbars (Arc Ultra, Beam Ultra; SoCo's `is_ultra_soundbar`) get the speech-enhancement switch; the
  others the older dialog mode. A volume change a fixed-output Port or Connect refuses is named as fixed volume.
- Transfer and grouping reuse the rooms found on entry. Both wait for fresh topology after each change before
  confirming; commands are not repeated blindly, and partial changes are reported. A transfer is carried through once
  the source starts to leave, and the target's old volume comes back only once the target is certainly on its own and
  silent (`Transfer._undo`); a target somebody else has put in another group is left there. The target takes the source's
  volume, except where either of them is at fixed output, which reports 100 percent. While one of them does not say
  whether it is, nothing is moved: the music could start in the target at the louder volume it was left at. Only an error
  of the room's own (`error_code`) means it has no such output; a broken answer says nothing (Fable and Astra, 30 December
  2026). A stream that cannot be entered in the middle, a station by HTTPS or one converted here, arrives in the target
  stopped, and once nothing played in either room (the owner's speakers, the same day): `Transfer._carry_on` starts it there.
- Two speakers changed within a fraction of a second can bring a deleted alarm back or give two new ones the same number,
  since they pass the list on to each other. It took keys with no pause at all; 0.3 seconds between them was enough.
- Two Sonos systems can share a network (S1 beside S2). Left and Right reach every room, but grouping, transfer and an
  alarm's room offer only the selected room's own household (`Controller.household`).
- The probe of a URL never reads a redirect's body and never sends a password saved in `.netrc`; an address with a user
  name or password is refused.
- A changed setting is read back; if it cannot be, the new value is not said and the next key reads it again.
- Requests run in a background queue, eight waiting at most, jumps aside. Pending commands are discarded when the layer turns off; a request
  already sent cannot be recalled.
- Volume is an integer 0-100; speakers truncate fractions. The add-on is disabled in secure mode.

What the stress test of 10 November 2026 found on the owner's speakers (an Era 100 pair, a Move 2, a Sonos
Play), each now covered by a unit test:

- A station the speaker plays reports its stream's file name as the title (`thevoicefm.m3u8`), its own
  placeholders while it connects (`ZPSTR_BUFFERING`), "Artist - Song" again after the song and the artist, and a
  station name sent in UTF-8 or Windows-1251 read as Latin-1. P names a station from GetMediaInfo
  (`media.describe`) and cleans the rest (`media.spoken`, `util.readable`); the U title is cleaned the same way.
- A radio takes two to seven seconds to start, and a room just given music is TRANSITIONING meanwhile. Space, G,
  Shift+G and T count that as playing (`util.PLAYING`), or Space said "Play" twice and T refused the room.
- A room just taken out of a group answered Play after more than three seconds, and played. A transport command
  that times out is checked against the state before it is called a failure (`Controller.confirm`). Any other
  timeout says "The speaker did not answer. Try again."; timeouts and Sonos error codes are logged at debug level,
  not as tracebacks.
- A URL typed as a browser shows it (Cyrillic path, IDN host) reaches the speaker percent-encoded and in IDNA; a
  404 or 500 has its own message; Opus served as `audio/ogg` goes to FFmpeg at once instead of after twelve seconds.
- A Move 2 just switched on reports battery level 0 from `UNKNOWN_powerSource`: read as unread, not as empty.
- Sonos refuses a second alarm with the same room, time and repeat with error 801; it is said in words. The alarm
  list says the repeat in the dialog's words, not `ON_135`. S with a timer running opens on what is left of it.
- The alarm list is read from one speaker, and an alarm is deleted on its own. The first may list it a moment longer, so
  what was deleted here stays out of the open list (28 December 2026; it was said as still there right after "Alarm
  deleted"). It leaves the list also when the list cannot be read again: SoCo has taken its number away, and Space on it
  would create it anew.
- SoCo's `Alarms` is one for the process and reads a list only when its number is higher. Another Sonos system counts its
  own, so `AlarmMenu.reload` forgets the list of the first one; the simulated `Alarms` numbers them the same way.
- One file played with Control+F is named ("Playing 01-silence"), not counted ("Playing 1 files."). F2 keeps a
  name to 160 characters, like a station's name.
- The scripts and the fuzzer that found these live outside the repository; they drive `Session(network="real")`
  with a watchdog that puts any playing speaker above 2 percent back to 1.

## Local favorites and history

`library.py` keeps both lists in `sonosController-library.json` in NVDA's configuration folder
(`NVDAState.WritePaths.configDir`), beside the downloaded FFmpeg, so they survive updates and follow a portable
copy. It is written to a temporary file and moved into place; a file that cannot be read is renamed `.json.bad`
rather than overwritten (a second one gets its own number), and entries that do not validate are skipped. A change the
user makes is kept only once it is on the disk; what played stays in memory and is written with the next change. Entries are plain dicts of three kinds:
`url`, `files` (path and `recursive`) and `sonos` (a Sonos favorite's URI, history only, looked up again in the
household when replayed).

Every play the add-on starts (`urlPlay`, `localPlay`, Enter in F or H) goes through `_playEntry` or `_record`, which
puts the entry at the top of the history with `media`, the URI the speaker reports once playing. Shift+F in the
layer (`_addPlaying`) looks that URI up, so Local favorites get only what the add-on started, even after NVDA
restarts. Every queue has the same URI, so a queue counts as the add-on's only while its track comes from this
add-on: every address it serves starts with `/sonosController/` (`serving.served_here`), and `LocalFiles.entry` knows
which file or folder a track came from. A file or relayed stream served here never becomes a Sonos favorite, since it
plays only while NVDA runs. Anything else goes to `menus.keep`, which adds it with SoCo's `Favorites.add` unless a
favorite with the same `source_identity` exists (the speaker reports other flags than the favorite keeps; it
refuses a true duplicate itself with 803). A station's URI and metadata come from GetMediaInfo. A queue's album
or playlist is known only as EnqueuedTransportURI, which no action returns: `menus.enqueued` subscribes to
AVTransport, takes the first event (the whole state, within a second on the owner's speakers) and unsubscribes,
and SoCo stops its event listener with the last subscription. Its NOTIFY needs NVDA allowed through the firewall,
as local files do; without it the add-on says so after `EVENT_WAIT`. URL playback returns a
`util.Played`, a str that also carries the stream's name (`name`, since `title` is a str method), taken from
`icy-name` or the playlist; that is the name a history entry gets.

`menus.EntryList` is the shared list behavior (move, remove, rename); `Favorites` adds the Sonos section and
`History` is the plain list. The worker asks on the main thread (`_confirmRemove`, `_askRename`) and acts on the
answer as `menuDeleteConfirmed` / `menuRenamed`, by entry key rather than position.

## The emulator

`tools/harness` loads the real, unmodified `globalPlugins/sonosController` against fake NVDA modules and a
simulated household, so a test can press keys and read back what NVDA would say. It needs only the standard
library.

```
tools/harness/
  session.py           the emulator: boots the add-on, presses keys, collects speech
  nvda.py              fake config / ui / inputCore / scriptHandler / logHandler
  fakewx.py            fake wx that models Win32 control keyboard behavior
  sonos.py             simulated speakers, groups, favorites, alarms, transport; product_household()
  scenarios.py         runnable walk-throughs of the behavior
```

```python
from harness import Session

session = Session()                              # 4 rooms, 2 favorites, 1 alarm
session.press("kb:NVDA+shift+control+s")         # toggle the layer
session.select_room("Living Room")
print(session.press("kb:p"))                     # -> ['Sonos queue, Blue Monday, ...']
session.close()
```

`press()` reproduces NVDA's dispatch order: every `decide_executeGesture` handler runs first, and only then is the
gesture looked up in the add-on's bindings. That is what makes mode-switching bugs visible, because the add-on
unbinds keys from inside its own handler. Names in a gesture are sorted as NVDA sorts them, by the alphabet and the
main key with them: Windows+D is `kb:d+windows`. After each press the emulator waits until the worker thread, the
simulated network and the `wx.CallAfter` queue are idle, so assertions do not race.

Modal dialogs are driven from the test through `session.on_dialog(callback)`; the dialog's `read()` gives the title
and every visible control in tab order, `focus_on()` and `press()` use real Win32 key semantics per control, and the
callback returns True to press the default button, whose handler then decides, or False to cancel. `wx.MessageBox`, `wx.TextEntryDialog` and file
pickers are answered through `session.responder`.

Every operation that would cross the network goes through `Household.call`, so round trips can be counted
(`session.count_calls()`) and given a latency (`default_household(latency=0.05)`); that is how the responsiveness
limits in `tests/test_sonos_emulator.py` are set. `house.fail(...)` injects a SoCo error.

`MODELS` in `sonos.py` lists the products the add-on is meant for. Like SoCo, a simulated speaker decides from its
model name whether it is a soundbar or an Ultra soundbar, and from its bonded speakers whether it has surrounds or
a subwoofer: `house.home_theater(...)`, `house.stereo_pair(...)` and `house.multi_zone(...)` (an Amp Multi: one
address, a port per room) build them, with the bonded speakers invisible. Reading a setting a model lacks raises
`AttributeError`, or the UPnP error the model gives (a Port asked about touch controls). `player.online = False`
makes one speaker time out and only that one, and `player.home` puts a speaker in another Sonos system. A speaker keeps what its queue or stream was filled from, as a real
one does, and reports it in the first event of `avTransport.subscribe()`; `player.events_blocked = True` keeps the
events out, as a firewall would. `house.favorites_limit` makes adding a favorite refuse, and `sonos.didl(title)` is
the metadata another controller sends with a stream. `product_household()` has one of every kind, and
`tests/test_sonos_products.py` walks it; its `SoCoDrift` tests fail when a name the add-on or the simulator uses is
not the vendored SoCo's, which is what keeps a SoCo update honest.

Each `Session` gets its own NVDA configuration folder (`session.config_dir`, a fake `NVDAState`), removed on
`close()`, so the library file a test writes never outlives it; `tests/test_sonos_library.py` reads it back.

`session.return_focus()` gives the focus back to the window behind a dialog the way NVDA handles it: the foreground
event, whose handler stops speech (written `<cut>` in the transcript), the ancestors, then the focus, each through the
add-on's handler first. The fake `speech` module says nothing while the speech mode is off, as NVDA's does.

`Session(network="real")` keeps the vendored SoCo, so the add-on performs genuine discovery and control on the LAN.
Use it only against speakers you are willing to have change state.

Limits:

- SSDP is stubbed in `sim` mode; the saved-address reconnect path runs the real `discovery.py`.
- `fakewx` models focus, visibility, tab order and key handling, not layout or what a screen reader says.
- Capability lookups (`is_soundbar`, `has_subwoofer`, ...) count as requests, because SoCo asks the device.
- The `Alarms` registry in `sonos.py` is a singleton, like SoCo's: call `session.alarms_module.reset()` when stale
  alarm state matters. `fakewx.Dialog.modal_hook` is process-global, so one `Session` at a time.

## Real NVDA in Windows Sandbox

The emulator cannot tell what a screen reader actually says, whether a wx control raises the events NVDA listens
for, or whether a dialog is usable with the keyboard. `sandbox/` answers that with a portable NVDA, the built
add-on and real key presses.

```bash
.\sandbox\Run-Sandbox.ps1 -Scenario smoke
.\sandbox\Run-Sandbox.ps1 -Scenario alarms -Nvda 2026.3.3
.\sandbox\Run-Sandbox.ps1 -Scenario norooms -Household empty
.\sandbox\Run-Sandbox.ps1 -Scenario products -Household products
.\sandbox\Run-Sandbox.ps1 -Scenario media -Household media
.\sandbox\Run-Sandbox.ps1 -Stop
```

The first run starts the sandbox and leaves it open; later runs reuse it. It starts minimized, without taking the
focus, and the agent mutes every playback device of the sandbox before each run and again every 2 seconds while it
lasts; a run whose devices cannot all be muted does not start. The host mutes the sandbox's sessions in its own mixer
too, as the sandbox starts and every second while a run is waited for, with `Set-SandboxHostSilent` from the shared
module's `Sandbox.psm1` (BST Radio's): on 11 December 2026 JAWS unmuted the device inside BST Radio's sandbox and was
heard. A run's `host-audio.txt` and `audio-sounding.txt` say what was found unmuted. Windows Sandbox runs one instance
at a time, so `-Stop` when finished.

`Run-Sandbox.ps1` builds the package with `tools/build.py` and unpacks it into the stage, so a run exercises exactly
what would be published. `artifacts\sandbox` is mapped read-only as `C:\Stage` and `artifacts\sandbox-runs` writable
as `C:\Runs`; the agent writes a heartbeat there and takes one request at a time. Per run, `SandboxAgent.ps1` makes
a portable NVDA of the requested version once and starts it with a fresh configuration (no welcome or update
dialogs, log level 12, the staged add-on). It speaks through BST Radio's `speechLog.py`, the shared NVDA synthesizer
for the tests (`BST Radio\Windows\shared\scripts\nvda`, staged by `Run-Sandbox.ps1 -SpeechLog`): silence as long as
the text would take to say, and in NVDA's log each utterance cut off before its end. NVDA's silent synthesizer
finishes at once and can never show a cut. `driver.py` presses keys with SendInput, reads the
speech from NVDA's log and writes `results.txt`: one PASS/FAIL line per check, then the transcript. First it
turns off the sandbox's foreground lock: a portable NVDA has no UIAccess, and Windows kept its first dialog behind the
desktop, where NVDA read nothing of it (27 December 2026); an installed NVDA has no such limit. Each call
removes the earlier run folders. Changing `SandboxAgent.ps1` needs `-Stop` first: the running agent keeps its copy.

The sandbox's network sits behind its own virtual switch, so SSDP never reaches real speakers. The agent copies
`sandbox/household.py` and `tools/harness/sonos.py` into the staged add-on and appends four lines to the staged
`vendors.py` and `discovery.py` that use them when `SONOS_SIM` is set. The repository is never modified, and
`tests/test_sandbox_staging.py` does the same staging on the host so the hook is checked by the suite.

Scenarios:

- `smoke` - the layer turns on and names a room, the arrows move the volume, play and track reporting answer, seeking
  moves the position without a word, and a key of the user's own (the agent's `gestures.ini`) turns the layer on and off.
- `pagekeys` - Page Up and Page Down move five, in the arrows' direction, for the volume and in speaker settings.
- `alarms` - editing and adding an alarm say nothing about the volume on opening, Up gives the next larger hour,
  the hours wrap, a new alarm repeats Once, a custom duration stops at its largest hour.
- `settings` - the settings sweep, the room named once rather than twice, and Left and Right going round in a switch and
  in the sleep timer.
- `norooms` - an empty household is reported instead of hanging.
- `groups` - G groups two rooms, Shift+G splits them and then says the room is not grouped, T moves the music.
- `products` - with `-Household products`: all 22 rooms answer, the Arc Ultra on TV and its speech enhancement, a
  Move 2's battery, a Port at fixed output.
- `library` - F's two sections, a Sonos favorite renamed and removed, another played, Shift+F knowing it is one,
  found in H, F2 renaming it in NVDA's own reading of the dialog, and Delete asking first (Enter keeps, Y removes).
  After each dialog closes the result is said whole and nothing of the window behind it; Escape and No say the entry.

- `media` - with `-Household media`: normalizing is off, and once it is turned on the next file asks about FFmpeg and No turns it off. Control+F
  asks before it replaces a queue (No keeps it) and not when the queue is the add-on's own, a refused station offers
  FFmpeg, Escape in the download dialog cancels it and leaves the layer on, and the station plays once a stand-in for
  the download ends. The real download is not tried here.

Every scenario also fails if NVDA logged an error or left a crash dump; the agent keeps the log written while NVDA
closes as `nvda-closing.log`, since a restarted NVDA writes its log anew.

Tests with NVDA use the newest stable release (the owner, 30 December 2026: 2026.3.3), checked at
<https://github.com/nvaccess/nvda/releases> before a round; the default of `-Nvda` in `Run-Sandbox.ps1` follows it. Before a build that is to be published, all nine
scenarios also run in the oldest NVDA the add-on is for, 2026.1.1, and in no version between the two (the owner, the same
day). Both passed on 30 December 2026 with the same words. In 2026.1.1 `library` and `media` report errors in NVDA's log
(`getSpeechSequenceWithLangs`, 'NoneType' object has no attribute 'replace') when text is typed: NVDA's own fault with a
voice that names no language, as speechLog's does not, gone in 2026.2; no line of the add-on is in them.
NVDA carries only some of Python's standard modules, and an older one fewer: 2026.1.1 has no `secrets`, `multiprocessing`
and `unittest.mock`, which 2026.2 and 2026.3.3 have. `import secrets` alone kept the add-on from loading there until 30
December 2026; `test_nothing_needs_a_module_the_oldest_nvda_lacks` guards it, since the sandbox replaces SoCo and would
not see it in the libraries. An installer holds two `library.zip`: NVDA's own is the one beside `nvda.exe`.

Staged by hand: `artifacts\sandbox\nvda\nvda_<version>.exe`, one installer per NVDA version, and the portable Python
for the driver in `.tools\python313`.
