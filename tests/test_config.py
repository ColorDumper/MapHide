"""Tests for loading, saving, and sanitising the config file."""

import json
import threading

import pytest

from maphide import config as config_module
from maphide.config import (
    DEFAULT_HIDE_DELAY_MS,
    MAX_HIDE_DELAY_MS,
    MAX_PORT,
    MIN_HIDE_DELAY_MS,
    MIN_PORT,
    AppConfig,
    clamp_hide_delay,
    config_from_form,
    connection_from_form,
    default_config,
    form_ready,
    load_config,
    missing_connection_detail,
    save_config,
    worker_settings_differ,
)

BASE = {
    "host": "192.0.2.2",
    "port": 4455,
    "password": "secret",
    "scene_item_name": "Overlay",
}


def test_from_dict_keeps_valid_values():
    cfg = AppConfig.from_dict({**BASE, "hotkey": "M", "hide_hotkey": "ESC", "hide_delay_ms": 200})
    assert (cfg.hotkey, cfg.hide_hotkey, cfg.hide_delay_ms, cfg.port) == (
        "M",
        "ESC",
        200,
        4455,
    )


def test_from_dict_clamps_hide_delay_out_of_range():
    assert AppConfig.from_dict({**BASE, "hide_delay_ms": -50}).hide_delay_ms == MIN_HIDE_DELAY_MS
    assert (
        AppConfig.from_dict({**BASE, "hide_delay_ms": 10_000}).hide_delay_ms == MAX_HIDE_DELAY_MS
    )


def test_from_dict_clamps_out_of_range_port():
    assert AppConfig.from_dict({**BASE, "port": 999_999}).port == MAX_PORT
    assert AppConfig.from_dict({**BASE, "port": 0}).port == MIN_PORT


def test_from_dict_falls_back_on_unusable_hotkeys():
    cfg = AppConfig.from_dict({**BASE, "hotkey": "F13", "hide_hotkey": "CTRL+ALT+DEL"})
    assert (cfg.hotkey, cfg.hide_hotkey) == ("G", "H")


def test_from_dict_accepts_a_lowercase_hotkey():
    assert AppConfig.from_dict({**BASE, "hotkey": "m"}).hotkey == "M"


def test_from_dict_requires_the_core_keys():
    with pytest.raises(KeyError):
        AppConfig.from_dict({"host": "x", "port": 4455, "password": ""})


def test_from_dict_defaults_auto_reconnect_on_for_configs_saved_before_it_existed():
    assert AppConfig.from_dict(BASE).auto_reconnect is True


# --- a hand-edited file must be reported as unreadable, never crash startup ---
# The callers that load the config catch ValueError (and KeyError for a
# missing key) and fall back to the default settings.


@pytest.mark.parametrize("content", [[], None, "text", 5])
def test_a_config_that_is_not_an_object_is_unreadable(content):
    with pytest.raises(ValueError):
        AppConfig.from_dict(content)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("port", None),
        ("port", "abc"),
        ("port", float("inf")),
        ("hide_delay_ms", "abc"),
    ],
)
def test_a_number_that_is_not_a_number_is_unreadable(field, value):
    with pytest.raises(ValueError):
        AppConfig.from_dict({**BASE, field: value})


@pytest.mark.parametrize("field", ["host", "scene_item_name"])
def test_a_required_value_left_null_is_unreadable(field):
    with pytest.raises(ValueError):
        AppConfig.from_dict({**BASE, field: None})


def test_optional_values_left_null_fall_back_to_their_defaults():
    cfg = AppConfig.from_dict(
        {
            **BASE,
            "password": None,
            "hide_delay_ms": None,
            "auto_reconnect": None,
            "hotkey": None,
        }
    )

    assert cfg.password == ""
    assert cfg.hide_delay_ms == DEFAULT_HIDE_DELAY_MS
    assert cfg.auto_reconnect is True
    assert cfg.hotkey == "G"


def test_a_config_file_holding_null_is_unreadable(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("null", encoding="utf-8")

    with pytest.raises(ValueError):
        load_config(path)


def test_save_then_load_round_trips(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig.from_dict(
        {**default_config().to_dict(), "host": "192.0.2.5", "scene_item_name": "Map"}
    )
    save_config(cfg, path)
    assert load_config(path) == cfg


def test_a_save_cut_short_leaves_the_old_settings_intact(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    old = AppConfig.from_dict({**default_config().to_dict(), "host": "192.0.2.5"})
    save_config(old, path)

    def dump_then_fail(data, file, **_options):
        file.write('{"host": "10.0.')
        raise OSError("disk full")

    monkeypatch.setattr(config_module.json, "dump", dump_then_fail)
    new = AppConfig.from_dict({**default_config().to_dict(), "host": "198.51.100.9"})

    with pytest.raises(OSError):
        save_config(new, path)
    monkeypatch.undo()

    assert load_config(path) == old
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_a_save_waits_out_something_holding_the_file_for_a_moment(tmp_path):
    # Python opens files without letting them be replaced, as a virus
    # scanner or backup tool reading the file would.
    path = tmp_path / "config.json"
    save_config(default_config(), path)
    new = AppConfig.from_dict({**default_config().to_dict(), "host": "198.51.100.9"})
    held = open(path, "rb")  # noqa: SIM115 - closed by the timer below
    release = threading.Timer(0.2, held.close)
    release.start()
    try:
        save_config(new, path)
    finally:
        release.join()
        held.close()

    assert load_config(path) == new
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_a_file_held_for_good_still_fails_and_keeps_the_old_settings(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    old = AppConfig.from_dict({**default_config().to_dict(), "host": "192.0.2.5"})
    save_config(old, path)
    monkeypatch.setattr(config_module, "SAVE_RETRY_SECONDS", 0.01)
    new = AppConfig.from_dict({**default_config().to_dict(), "host": "198.51.100.9"})

    with open(path, "rb"), pytest.raises(PermissionError):
        save_config(new, path)

    assert load_config(path) == old
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_only_a_file_in_use_is_retried(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    attempts = []

    def full_disk(source, target):
        attempts.append(1)
        raise OSError("disk full")

    monkeypatch.setattr(config_module.os, "replace", full_disk)

    with pytest.raises(OSError, match="disk full"):
        save_config(default_config(), path)
    assert len(attempts) == 1


def test_a_save_leaves_no_temporary_file_behind(tmp_path):
    path = tmp_path / "config.json"

    save_config(default_config(), path)
    save_config(default_config(), path)

    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_hand_edited_delay_is_sanitised_on_load(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({**BASE, "hide_delay_ms": 99_999}), encoding="utf-8")
    assert load_config(path).hide_delay_ms == MAX_HIDE_DELAY_MS


def test_to_loggable_dict_excludes_the_password_and_the_network_address():
    # host/port are effectively someone's network address, and password is
    # never allowed near the log file - everything else is safe to include
    # so a pasted debug log can be cross-referenced against what was
    # actually configured at the time.
    cfg = AppConfig.from_dict({**BASE, "hotkey": "M"})

    loggable = cfg.to_loggable_dict()

    assert "password" not in loggable
    assert "host" not in loggable
    assert "port" not in loggable
    assert loggable["hotkey"] == "M"
    assert loggable["scene_item_name"] == "Overlay"


# --- building settings from what a form holds ---

FORM = {
    "host": " 192.0.2.2 ",
    "port": " 4455 ",
    "password": " pass ",
    "scene_item_name": " Overlay ",
    "hotkey": "m",
    "toggle_mode": False,
    "hide_hotkey": "",
    "hide_delay_ms": 150.0,
    "auto_connect": True,
    "auto_reconnect": False,
    "log_enabled": True,
}


def test_a_filled_in_form_becomes_settings():
    cfg = config_from_form(**FORM)

    assert cfg == AppConfig(
        host="192.0.2.2",
        port=4455,
        password=" pass ",
        scene_item_name="Overlay",
        auto_connect=True,
        auto_reconnect=False,
        hotkey="M",
        toggle_mode=False,
        hide_hotkey="",
        hide_delay_ms=150,
        log_enabled=True,
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("port", "", "OBS Port is required."),
        ("hotkey", "ESC", "Show key supports A-Z."),
        ("port", "44a5", "OBS Port must be a number."),
        ("port", "0", "OBS Port must be between 1 and 65535."),
        ("port", "70000", "OBS Port must be between 1 and 65535."),
    ],
)
def test_a_form_with_a_problem_says_what_to_fix(field, value, message):
    with pytest.raises(ValueError, match=message):
        config_from_form(**{**FORM, field: value})


def test_a_form_without_a_host_or_source_name_is_still_kept():
    cfg = config_from_form(**{**FORM, "host": "  ", "scene_item_name": " "})

    assert (cfg.host, cfg.scene_item_name) == ("", "")
    assert cfg.hotkey == "M"


def test_a_form_without_a_host_still_needs_a_usable_port():
    with pytest.raises(ValueError, match="OBS Port must be a number."):
        config_from_form(**{**FORM, "host": "", "port": "44a5"})


def test_test_link_still_needs_a_host():
    with pytest.raises(ValueError, match="OBS Host is required."):
        connection_from_form("  ", "4455")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"host": ""}, "OBS Host is required."),
        ({"host": "  "}, "OBS Host is required."),
        ({"scene_item_name": ""}, "OBS Source Name is required."),
        ({"host": "", "scene_item_name": ""}, "OBS Host is required."),
    ],
)
def test_settings_without_a_host_or_source_name_cant_connect(changes, message):
    cfg = AppConfig.from_dict({**BASE, **changes})

    assert missing_connection_detail(cfg) == message


def test_filled_in_settings_can_connect():
    assert missing_connection_detail(AppConfig.from_dict(BASE)) is None


def test_saved_settings_without_a_host_or_source_name_load_as_saved(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig.from_dict({**BASE, "host": "", "scene_item_name": "", "hotkey": "M"})
    save_config(cfg, path)

    assert load_config(path) == cfg


@pytest.mark.parametrize("port", ["1", "65535"])
def test_the_lowest_and_highest_ports_are_accepted(port):
    assert config_from_form(**{**FORM, "port": port}).port == int(port)


def test_toggle_mode_needs_a_usable_hide_key():
    with pytest.raises(ValueError, match="Hide key supports"):
        config_from_form(**{**FORM, "toggle_mode": True, "hide_hotkey": "CTRL"})

    cfg = config_from_form(**{**FORM, "toggle_mode": True, "hide_hotkey": "shift+h"})
    assert cfg.hide_hotkey == "SHIFT+H"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(250.7, 250), ("90", 90), (-5, MIN_HIDE_DELAY_MS), (10_000, MAX_HIDE_DELAY_MS), ("x", 120)],
)
def test_clamp_hide_delay(value, expected):
    assert clamp_hide_delay(value) == expected


def test_form_ready_replaces_what_a_form_cannot_show():
    cfg = AppConfig(
        host="h",
        port=1,
        password="",
        scene_item_name="s",
        hotkey="F13",
        hide_hotkey="CTRL",
        hide_delay_ms=9_999,
    )

    ready = form_ready(cfg)

    assert (ready.hotkey, ready.hide_hotkey, ready.hide_delay_ms) == ("G", "H", MAX_HIDE_DELAY_MS)


# --- the theme setting ---


def test_the_theme_is_saved_and_read_back(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig.from_dict({**BASE, "theme": "legacy"})

    save_config(cfg, path)

    assert json.loads(path.read_text(encoding="utf-8"))["theme"] == "legacy"
    assert load_config(path).theme == "legacy"


@pytest.mark.parametrize("saved", [None, "", "neon", 7])
def test_a_missing_or_unknown_theme_falls_back_to_the_default(saved):
    data = dict(BASE) if saved is None else {**BASE, "theme": saved}

    assert AppConfig.from_dict(data).theme == "field"


def test_a_form_without_a_theme_picker_keeps_the_default_theme():
    assert config_from_form(**FORM).theme == "field"
    assert config_from_form(**FORM, theme="Legacy").theme == "legacy"


# --- the update check setting ---


def test_checking_for_updates_is_on_unless_turned_off(tmp_path):
    assert AppConfig.from_dict(BASE).check_updates is True
    assert config_from_form(**FORM).check_updates is True

    path = tmp_path / "config.json"
    save_config(AppConfig.from_dict({**BASE, "check_updates": False}), path)

    assert load_config(path).check_updates is False


@pytest.mark.parametrize(
    ("change", "differs"),
    [
        ({"theme": "legacy"}, False),
        ({"auto_connect": True}, False),
        ({"check_updates": False}, False),
        ({"hotkey": "M"}, True),
        ({"host": "192.0.2.9"}, True),
        ({"log_enabled": True}, True),
        ({"auto_reconnect": False}, True),
    ],
)
def test_only_settings_the_worker_uses_count_as_a_change_for_it(change, differs):
    old = AppConfig.from_dict(BASE)
    new = AppConfig.from_dict({**BASE, **change})

    assert worker_settings_differ(old, new) is differs
