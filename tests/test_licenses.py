"""The licenses that ship next to MapHide.exe."""

import re
import ssl
from importlib.metadata import version

from tools.licenses import GPL_TEXT, PACKAGES, QT_PACKAGES, ROOT, write_licenses


def runtime_packages():
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    return {name.lower() for name in re.findall(r"^([A-Za-z0-9_.-]+)==", text, re.MULTILINE)}


def test_maphide_is_gpl_3():
    text = GPL_TEXT.read_text(encoding="utf-8")

    assert text.lstrip().startswith("GNU GENERAL PUBLIC LICENSE")
    assert "Version 3, 29 June 2007" in text


def words(text):
    return text.split()


def test_the_license_on_github_has_the_same_words_as_the_official_text():
    markdown = (ROOT / "LICENSE.md").read_text(encoding="utf-8")
    # Take away only what Markdown adds: heading marks, code fences, escapes.
    markdown = re.sub(r"^#+ |^```(text)?$", "", markdown, flags=re.MULTILINE)
    markdown = markdown.replace("\\`", "`")

    assert words(markdown) == words(GPL_TEXT.read_text(encoding="utf-8"))


def test_every_bundled_package_has_its_license_listed():
    # A new package in requirements.in needs an entry in tools/licenses.py.
    listed = {name.lower() for name in PACKAGES} | set(QT_PACKAGES)

    assert runtime_packages() == listed


def test_the_build_gets_every_license(tmp_path):
    write_licenses(tmp_path)

    assert (tmp_path / "LICENSE.txt").read_bytes() == GPL_TEXT.read_bytes()
    shipped = {path.name: path.stat().st_size for path in (tmp_path / "licenses").iterdir()}
    expected = {f"{name}.txt" for name in PACKAGES} | {
        "Qt-LGPL-3.0.txt",
        "Python.txt",
        "Barlow-OFL.txt",
        "IBMPlexMono-OFL.txt",
        "THIRD-PARTY-NOTICES.txt",
    }
    assert set(shipped) == expected
    assert all(size > 500 for size in shipped.values()), shipped


def test_the_notices_name_each_package_with_its_version(tmp_path):
    write_licenses(tmp_path)
    notices = (tmp_path / "licenses" / "THIRD-PARTY-NOTICES.txt").read_text(encoding="utf-8")

    for name in PACKAGES:
        assert f"{name} {version(name)}" in notices
    assert f"Qt {version('pyside6-essentials')}" in notices
    assert "GPL-3.0-only" in notices
    assert f"OpenSSL {ssl.OPENSSL_VERSION.split()[1]}" in notices


def test_qt_ships_with_the_lgpl(tmp_path):
    write_licenses(tmp_path)
    text = (tmp_path / "licenses" / "Qt-LGPL-3.0.txt").read_text(encoding="utf-8")

    assert text.lstrip().startswith("GNU LESSER GENERAL PUBLIC LICENSE")


def test_a_rebuild_replaces_the_old_licenses(tmp_path):
    (tmp_path / "licenses").mkdir()
    (tmp_path / "licenses" / "left-over.txt").write_text("old", encoding="utf-8")

    write_licenses(tmp_path)

    assert not (tmp_path / "licenses" / "left-over.txt").exists()
