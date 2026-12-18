"""The scan line on the map box picks up where it was after the map has been
covered, instead of jumping to a new spot."""

import time

import pytest

pytest.importorskip("PySide6")

import PySide6.QtQuick  # noqa: E402,F401
from PySide6.QtGui import QGuiApplication  # noqa: E402
from test_controller import FakeService  # noqa: E402
from test_qt_status import connect  # noqa: E402

from maphide.overlay import ObsSnapshot  # noqa: E402
from maphide.qt.app import Backend, build_window  # noqa: E402

# Far less than the line travels while the map is covered in the test
# (about 100 px), and far more than it moves in the moments around it.
STILL_PX = 30


@pytest.fixture
def setup(qt_app):
    service = FakeService()
    backend = Backend(update_checks=False, save=lambda cfg: None, service=service)
    engine, window, warnings = build_window(backend)
    assert window is not None, warnings
    window.show()
    window.requestActivate()
    QGuiApplication.processEvents()
    yield backend, service, window
    window.hide()
    del engine


def run_for(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QGuiApplication.processEvents()
        time.sleep(0.005)


def scan_line(window):
    pending = [window.contentItem()]
    while pending:
        item = pending.pop(0)
        if item.objectName() == "scanLine":
            return item
        pending.extend(item.childItems())
    return None


def show_covered(backend, service, covered):
    service.snapshot = ObsSnapshot(scene="Gameplay", covered=covered)
    backend.refresh()


def test_the_scan_line_picks_up_where_it_was_after_the_map_is_covered(setup):
    backend, service, window = setup
    connect(backend, service, "Gameplay")
    line = scan_line(window)
    run_for(0.3)
    moving_from = line.y()
    run_for(0.2)
    assert line.y() != moving_from, "the line should be moving while linked"

    before = line.y()
    show_covered(backend, service, True)
    run_for(0.05)
    assert not line.isVisible()
    run_for(1.0)
    show_covered(backend, service, False)
    run_for(0.1)

    assert line.isVisible()
    assert abs(line.y() - before) < STILL_PX
