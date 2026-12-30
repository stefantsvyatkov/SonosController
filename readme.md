# Sonos Controller

Sonos Controller is an NVDA add-on for controlling Sonos speakers over your local network without opening the Sonos app.

Press **NVDA+Shift+Control+S** to turn on the command layer. You can control playback and volume, group rooms, transfer playback, manage favorites and alarms, set a sleep timer, and adjust speaker settings. You can also play internet radio streams and audio files from your computer.

See the [user guide](doc/en/readme.html) for the full list of commands and supported features.

## Requirements

- NVDA 2026.1.1 or later.
- Sonos speakers on the same local network as your computer, with local control available.
- FFmpeg is optional. If a stream requires conversion, the add-on can download it with your permission.

The add-on is available in English.

## Installation

1. Download the `.nvda-addon` file from the latest release under Releases.
2. Open the downloaded file with NVDA running.
3. Follow the installation prompts and restart NVDA.

## Building and testing

Use Python 3.13 and run the following commands from the repository root. The required libraries are included in the repository.

Run the test suite:

```sh
python -m unittest discover -s tests -v
```

Walk through the main behavior with simulated speakers and see what NVDA would say:

```sh
python tools/harness/scenarios.py
```

Neither command requires Sonos hardware.

Build the add-on:

```sh
python tools/build.py
```

The package is created in the `build` directory. Its version comes from `manifest.ini`.

## License

Sonos Controller is distributed under the [GNU General Public License, version 2 or later](COPYING.txt).

SoCo and the other bundled libraries retain their respective licenses. Their license files are included in the add-on.
