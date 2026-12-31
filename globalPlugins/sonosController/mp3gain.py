"""An MP3 made louder or quieter while it is sent, without decoding it.

Every frame of an MP3 carries the level it is played at (``global_gain``), in
steps of 1.5 dB.  Changing that number changes how loud the song is and nothing
else: the sound is not encoded again, and every byte stays in its place, so a
speaker can still ask for any part of the file.  The file on the disk is not
touched.
"""

import re

#: What one step of global_gain is worth, in dB.
STEP = 1.505
#: Read from the file at a time.
BLOCK = 256 * 1024
#: No frame is longer, with the header of the next one and some room to spare.
LONGEST = 2048
#: A larger tag is left alone; cover art takes a few megabytes at most.
LARGEST_TAG = 16 * 1024 * 1024

#: Kilobits per second by the header's index: MPEG 1, then MPEG 2 and 2.5.
RATES = ((0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
         (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))
#: Samples per second by the header's version and index.
FREQUENCIES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}

#: Other levels a file may name for itself, which some speakers follow.  The
#: song would be changed twice, so the names are made unknown, equally long.
LEVEL_NAMES = [re.compile(re.escape(name.encode(encoding)), re.IGNORECASE)
               for name in ("iTunNORM", "replaygain_track_gain") for encoding in ("latin-1", "utf-16-le", "utf-16-be")]


def _crc_table():
    table = []
    for value in range(256):
        value <<= 8
        for _bit in range(8):
            value = (value << 1 ^ 0x8005 if value & 0x8000 else value << 1) & 0xFFFF
        table.append(value)
    return table


CRC = _crc_table()


def _crc(data):
    value = 0xFFFF
    for byte in data:
        value = (value << 8 ^ CRC[value >> 8 ^ byte]) & 0xFFFF
    return value


def _frame(data, at):
    """The frame whose header is at ``at``: its size, kind and side information, or None."""
    if at + 4 > len(data) or data[at] != 0xFF or data[at + 1] & 0xE6 != 0xE2:
        return None
    version, rate, frequency = data[at + 1] >> 3 & 3, data[at + 2] >> 4, data[at + 2] >> 2 & 3
    if version == 1 or rate in (0, 15) or frequency == 3:
        return None
    first = version == 3
    size = ((144000 if first else 72000) * RATES[0 if first else 1][rate] // FREQUENCIES[version][frequency]
            + (data[at + 2] >> 1 & 1))
    return size, (version, frequency), data[at + 3] >> 6 == 3


class Frames:
    """Changes the frames of one file, given block by block."""

    def __init__(self, steps):
        self.steps = steps
        self.kind = None
        self.certain = False
        #: Where the next frame starts in what is given next.
        self.at = 0

    def _follows(self, data, at, frame, last):
        """Whether another frame comes after this one: two bytes that look like a header may be anything."""
        after = at + frame[0]
        if last and after + 4 > len(data):
            return self.kind is not None
        found = _frame(data, after)
        return found is not None and found[1] == frame[1]

    def change(self, data, last):
        """Change the frames in ``data``, a bytearray; returns how much of it is finished."""
        at = self.at
        limit = len(data) if last else len(data) - LONGEST
        while at < limit:
            frame = _frame(data, at)
            if (frame is None or self.kind not in (None, frame[1])
                    or not (self.certain or self._follows(data, at, frame, last))):
                self.certain = False
                at = data.find(0xFF, at + 1)
                if at < 0:
                    at = len(data)
                continue
            size, self.kind, mono = frame
            self.certain = True
            self._gain(data, at, mono)
            at += size
        finished = min(at, len(data))
        self.at = at - finished
        return finished

    def _gain(self, data, at, mono):
        checked = not data[at + 1] & 1
        side = at + (6 if checked else 4)
        if self.kind[0] == 3:
            length, skipped, parts, each = (17, 18, 2, 59) if mono else (32, 20, 4, 59)
        else:
            length, skipped, parts, each = (9, 9, 1, 63) if mono else (17, 10, 2, 63)
        if side + length > len(data):
            return
        info = before = int.from_bytes(data[side:side + length], "big")
        for part in range(parts):
            # Each part starts with 12 and 9 bits of something else.
            shift = length * 8 - (skipped + part * each + 21) - 8
            level = info >> shift & 0xFF
            if level:  # Silence, and the frame that describes the file, have none.
                info += (max(1, min(255, level + self.steps)) - level) << shift
        if info == before:
            return
        data[side:side + length] = info.to_bytes(length, "big")
        if checked:
            data[at + 4:at + 6] = _crc(data[at + 2:at + 4] + data[side:side + length]).to_bytes(2, "big")


def _tag(file):
    """What stands before the sound, with the level the file names for itself made unknown."""
    head = file.read(10)
    if len(head) < 10 or head[:3] != b"ID3":
        file.seek(0)
        return b""
    size = (head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14 | (head[8] & 0x7F) << 7 | head[9] & 0x7F
    if head[5] & 0x10:
        size += 10  # A footer.
    if size > LARGEST_TAG:
        file.seek(0)
        return b""
    tag = head + file.read(size)
    for name in LEVEL_NAMES:
        tag = name.sub(lambda found: found[0].replace(b"n", b"x").replace(b"N", b"X"), tag)
    return tag


def adjusted(file, start, end, steps):
    """The bytes from ``start`` to ``end`` of an MP3, its sound changed by ``steps()``.

    What stands before the sound is sent at once: a speaker gets the title
    without waiting for the song to be measured, which ``steps`` may do.
    """
    tag = _tag(file)
    if start < len(tag):
        yield tag[start:end + 1]
    position = len(tag)
    if end < position:
        return
    steps = steps()
    if not steps:
        file.seek(max(start, position))
        left = end + 1 - max(start, position)
        while left > 0:
            data = file.read(min(left, BLOCK))
            if not data:
                return
            yield data
            left -= len(data)
        return
    frames = Frames(steps)
    waiting = bytearray()
    while position <= end:
        block = file.read(BLOCK)
        waiting += block
        finished = frames.change(waiting, not block)
        # Only what was asked for is sent, but every frame before it is walked
        # through: the next one starts where the last one ends.
        part = waiting[max(0, start - position):min(finished, end + 1 - position)]
        if part:
            yield bytes(part)
        del waiting[:finished]
        position += finished
        if not block:
            return
