"""The licenses that ship with MapHide: its own, and those of everything
bundled inside it. MapHide.spec writes them next to MapHide.exe after each
build, so the download and the installer both carry them."""

import shutil
import ssl
import sys
from importlib.metadata import distribution
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = "https://github.com/ColorDumper/MapHide"
# The official texts. LICENSE.md is the FSF's Markdown copy of the GPL, which
# GitHub shows full width; the app ships the plain text.
GPL_TEXT = ROOT / "licenses" / "GPL-3.0.txt"
LGPL_TEXT = ROOT / "licenses" / "LGPL-3.0.txt"
FONTS = ROOT / "assets" / "fonts"
QT_SOURCE = (
    "https://download.qt.io/official_releases/qt/ (Qt) and "
    "https://download.qt.io/official_releases/QtForPython/ (PySide6, shiboken6)"
)

# Each package in requirements.txt: its license, and where its source is.
# The packages that only carry Qt are covered by the Qt entry below.
PACKAGES = {
    "obsws-python": ("GPL-3.0-only", "https://github.com/aatikturk/obsws-python"),
    "websocket-client": ("Apache-2.0", "https://github.com/websocket-client/websocket-client"),
    "truststore": ("MIT", "https://github.com/sethmlarson/truststore"),
    "certifi": ("MPL-2.0", "https://github.com/certifi/python-certifi"),
}
QT_PACKAGES = ("pyside6-essentials", "shiboken6")


def _package_license(name):
    """The license file `name` ships in its package metadata."""
    dist = distribution(name)
    wanted = dist.metadata.get_all("License-File") or []
    for file in dist.files or ():
        if ".dist-info" in str(file) and file.name in wanted:
            return Path(dist.locate_file(file))
    raise SystemExit(f"No license file found for {name}")


def _python_license():
    path = Path(sys.base_prefix) / "LICENSE.txt"
    if not path.is_file():
        raise SystemExit(f"Python's license file is missing: {path}")
    return path


def write_licenses(folder):
    """Write LICENSE.txt and the licenses folder into `folder`, the built
    MapHide folder. Stops the build if a license can't be found."""
    folder = Path(folder)
    target = folder / "licenses"
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    shutil.copyfile(GPL_TEXT, folder / "LICENSE.txt")

    entries = []
    for name, (license_id, source) in PACKAGES.items():
        version = distribution(name).version
        shutil.copyfile(_package_license(name), target / f"{name}.txt")
        entries.append((f"{name} {version}", license_id, f"{name}.txt", source))

    qt_version = distribution(QT_PACKAGES[0]).version
    shutil.copyfile(LGPL_TEXT, target / "Qt-LGPL-3.0.txt")
    entries.append(
        (
            f"Qt {qt_version}, with PySide6 and shiboken6",
            "LGPL-3.0-only",
            "Qt-LGPL-3.0.txt, which builds on the GPL-3.0 in LICENSE.txt",
            QT_SOURCE,
        )
    )

    python_version = ".".join(map(str, sys.version_info[:3]))
    shutil.copyfile(_python_license(), target / "Python.txt")
    entries.append(
        (
            f"Python {python_version}",
            "PSF-2.0, with the licenses of the parts it includes",
            "Python.txt",
            "https://www.python.org/downloads/source/",
        )
    )
    # Comes with Python. Python.txt carries its license, without naming it.
    openssl_version = ssl.OPENSSL_VERSION.split()[1]
    entries.append(
        (
            f"OpenSSL {openssl_version}, included with Python",
            "Apache-2.0",
            "Python.txt (the Apache License section)",
            "https://github.com/openssl/openssl",
        )
    )

    for font in ("Barlow", "IBMPlexMono"):
        shutil.copyfile(FONTS / f"{font}-OFL.txt", target / f"{font}-OFL.txt")
    entries.append(
        (
            "Barlow and IBM Plex Mono fonts",
            "OFL-1.1",
            "Barlow-OFL.txt, IBMPlexMono-OFL.txt",
            "https://github.com/jpt/barlow and https://github.com/IBM/plex",
        )
    )

    (target / "THIRD-PARTY-NOTICES.txt").write_text(_notices(entries), encoding="utf-8")


def _notices(entries):
    lines = [
        "MapHide is free software, licensed under the GNU General Public License",
        "version 3 (GPL-3.0-only). The license is in LICENSE.txt, next to",
        f"MapHide.exe. The source code is at {SOURCE}.",
        "",
        "MapHide includes the software below. Each license is in this folder.",
        "",
    ]
    for name, license_id, file, source in entries:
        lines += [name, f"  License: {license_id}", f"  File: {file}", f"  Source: {source}", ""]
    lines += [
        "Qt, PySide6 and shiboken6 are in the _internal\\PySide6 and",
        "_internal\\shiboken6 folders. You may replace them with your own build of",
        "the same version.",
        "",
    ]
    return "\n".join(lines)
