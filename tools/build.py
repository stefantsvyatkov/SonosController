"""Package the junction-compatible root layout without build dependencies."""
from pathlib import Path
import json
import os
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vendorize import DESTINATION as VENDOR, MANIFEST as VENDOR_MANIFEST, check as check_vendor_tree

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_TIME = (1980, 1, 1, 0, 0, 0)


#: What the package holds besides the bundled libraries, whose own manifest
#: lists every file.  Anything else in these folders is a mistake: a log, a copy
#: of a configuration or another work file must not be published by accident.
PATTERNS = ("manifest.ini", "COPYING.txt", "globalPlugins/sonosController/*.py", "doc/*/readme.html")


def _files():
    compiled = {path for folder in ("globalPlugins", "doc") for path in (ROOT / folder).rglob("*")
                if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo")}
    files = {path for pattern in PATTERNS for path in ROOT.glob(pattern)}
    vendored = json.loads(VENDOR_MANIFEST.read_text(encoding="utf-8"))["files"]
    files |= {VENDOR / name for name in vendored} | {VENDOR_MANIFEST}
    present = {path for folder in ("globalPlugins", "doc") for path in (ROOT / folder).rglob("*")
               if path.is_file()} - compiled
    if present - files:
        raise RuntimeError("Files that do not belong in the add-on: " + ", ".join(
            sorted(path.relative_to(ROOT).as_posix() for path in present - files)))
    return sorted(files)


def _write_file(archive, path):
    info = zipfile.ZipInfo(path.relative_to(ROOT).as_posix(), ARCHIVE_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    data = path.read_bytes()
    try:
        data = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    except UnicodeDecodeError:
        pass
    archive.writestr(info, data)


def _verify_archive(output):
    forbidden_roots = (
        "globalPlugins/sonosController/lib/",      # the old in-tree staging area
        "globalPlugins/sonosController/_vendor/lxml/",
        "globalPlugins/sonosController/bin/",
        "thirdParty/ffmpeg/",
    )
    # relay.py and relay_urls.py are part of the public package now: they are
    # pure Python and only do anything when the user already has FFmpeg.  What
    # must never ship is an executable, which the suffix check below covers.
    forbidden_files = set()
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise RuntimeError("The add-on contains duplicate archive entries")
        if "globalPlugins/sonosController/_vendor/vendor-manifest.json" not in names:
            raise RuntimeError("The private vendor manifest is missing from the add-on")
        if "doc/en/readme.html" not in names:
            raise RuntimeError("The user guide is missing from the add-on")
        forbidden = [
            name for name in names
            if name.startswith(forbidden_roots)
            or name in forbidden_files
            or Path(name).suffix.lower() in {".pyd", ".dll", ".exe"}
        ]
        if forbidden:
            raise RuntimeError("Forbidden public-build files: " + ", ".join(forbidden))
        bad = archive.testzip()
        if bad:
            raise RuntimeError(f"Corrupt add-on entry: {bad}")


def _output_path():
    """Name the package from manifest.ini so the version lives in one place."""
    values = {}
    for line in (ROOT / "manifest.ini").read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip().strip('"')
    folder = ROOT / "build"
    folder.mkdir(exist_ok=True)
    return folder / f"{values['name']}-{values['version']}.nvda-addon"


def build():
    check_vendor_tree()
    output = _output_path()
    files = _files()
    # Every build of one day has the same name, so a build that fails must not
    # take the good one with it.
    temporary = output.with_suffix(".tmp")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                _write_file(archive, path)
        _verify_archive(temporary)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    # Only the latest build is kept: an older version's package goes once the
    # new one has passed its checks.
    name = output.name.split("-", 1)[0]
    for old in output.parent.glob(f"{name}-*.nvda-addon"):
        if old != output:
            old.unlink()
            print(f"removed {old.name}")
    print(output)


if __name__ == "__main__":
    build()
