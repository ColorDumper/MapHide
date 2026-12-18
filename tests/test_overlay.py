"""Tests for the per-scene visibility tracking that lets a hotkey toggle touch
only the active scene while every other known scene still converges to the
same value shortly after.

Two scenarios get a dedicated test:
- a key blip landing on the same poll as a detected scene switch must not
  leak into what gets written to OBS, and
- a scene that isn't currently active must be caught up in the background
  before you switch back to it, not reactively (and visibly) at the moment
  you do.
"""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from obsws_python.error import OBSSDKRequestError

import maphide.overlay as overlay_module
from maphide import logs
from maphide.config import AppConfig
from maphide.obs import ObsAuthError, ObsConnectionError
from maphide.overlay import (
    MapHideService,
    catch_up_one_stale_scene,
    find_stale_scene,
    recheck_missing_source,
    scene_is_stale,
    scene_status,
    seed_key_edge_tracking,
    stop_wait_should_continue,
    sync_scene,
)
from maphide.state import HIDE, SHOW, OverlayState, decide

START = datetime(2026, 1, 1, 12, 0, 0)


def at(ms):
    return START + timedelta(milliseconds=ms)


def hold_config(hide_delay_ms=120):
    return AppConfig(
        host="192.0.2.2",
        port=4455,
        password="",
        scene_item_name="Overlay",
        hotkey="G",
        toggle_mode=False,
        hide_hotkey="H",
        hide_delay_ms=hide_delay_ms,
    )


class RecordingClient:
    def __init__(self):
        self.calls = []

    def send(self, req_type, payload, raw=True):
        self.calls.append((req_type, payload))
        return {}

    def disconnect(self):
        pass


class SceneItemLookupClient:
    """Like RecordingClient, but GetSceneItemList returns a configured
    response instead of {} - everything else is recorded the same way."""

    def __init__(self, get_scene_item_list_response):
        self.get_scene_item_list_response = get_scene_item_list_response
        self.calls = []

    def send(self, req_type, payload, raw=True):
        self.calls.append((req_type, payload))
        if req_type == "GetSceneItemList":
            return self.get_scene_item_list_response
        return {}


class FailingSceneClient:
    """Like RecordingClient, but raises when writing to a specific scene
    item ID - simulates OBS rejecting a write because the scene (or the
    source's place in it) no longer exists."""

    def __init__(self, fails_for_scene_item_id):
        self.fails_for_scene_item_id = fails_for_scene_item_id
        self.calls = []

    def send(self, req_type, payload, raw=True):
        self.calls.append((req_type, payload))
        if (
            req_type == "SetSceneItemEnabled"
            and payload["sceneItemId"] == self.fails_for_scene_item_id
        ):
            raise OBSSDKRequestError("SetSceneItemEnabled", 600, "scene item not found")
        return {}


class SceneBGetsDroppedClient:
    """A two-scene OBS: SceneA (the active one) never carries the source.
    SceneB does, but every write to it is rejected - as if OBS had just had
    that scene deleted or renamed out from under it."""

    def __init__(self):
        self.calls = []

    def send(self, req_type, payload=None, raw=True):
        self.calls.append((req_type, payload))
        if req_type == "GetCurrentProgramScene":
            return {"currentProgramSceneName": "SceneA"}
        if req_type == "GetSceneList":
            return {"scenes": [{"sceneName": "SceneA"}, {"sceneName": "SceneB"}]}
        if req_type == "GetSceneItemList":
            if payload["sceneName"] == "SceneB":
                return {"sceneItems": [{"sourceName": "Overlay", "sceneItemId": 9}]}
            return {"sceneItems": []}
        if req_type == "SetSceneItemEnabled" and payload["sceneItemId"] == 9:
            raise OBSSDKRequestError("SetSceneItemEnabled", 600, "scene item not found")
        return {}

    def disconnect(self):
        pass


class ActiveSceneMissingSourceClient:
    """A two-scene OBS: SceneA (the active one) never carries the source.
    SceneB does, and every write to it succeeds - the ordinary "source lives
    in a scene you aren't currently on" case, not a rejected write."""

    def __init__(self):
        self.calls = []

    def send(self, req_type, payload=None, raw=True):
        self.calls.append((req_type, payload))
        if req_type == "GetCurrentProgramScene":
            return {"currentProgramSceneName": "SceneA"}
        if req_type == "GetSceneList":
            return {"scenes": [{"sceneName": "SceneA"}, {"sceneName": "SceneB"}]}
        if req_type == "GetSceneItemList":
            if payload["sceneName"] == "SceneB":
                return {"sceneItems": [{"sourceName": "Overlay", "sceneItemId": 9}]}
            return {"sceneItems": []}
        return {}

    def disconnect(self):
        pass


class SingleSceneWithSourceClient:
    """One scene, which carries the source - the ordinary case, where the
    source exists right where you're standing."""

    def __init__(self):
        self.calls = []

    def send(self, req_type, payload=None, raw=True):
        self.calls.append((req_type, payload))
        if req_type == "GetCurrentProgramScene":
            return {"currentProgramSceneName": "Gameplay"}
        if req_type == "GetSceneList":
            return {"scenes": [{"sceneName": "Gameplay"}]}
        if req_type == "GetSceneItemList":
            return {"sceneItems": [{"sourceName": "Overlay", "sceneItemId": 1}]}
        return {}

    def disconnect(self):
        pass


def _scene_call(scene_name, scene_item_id, enabled):
    return (
        "SetSceneItemEnabled",
        {
            "sceneName": scene_name,
            "sceneItemId": scene_item_id,
            "sceneItemEnabled": enabled,
        },
    )


# --- MapHideService._emit -----------------------------------------------------


def test_emit_includes_the_event_kind_and_code():
    # map_hider.py's run_headless() branches on event["kind"] to know when
    # an error or a stop means the run is truly over, not just mid-retry - a
    # dict missing that key crashes the moment the first event arrives. A
    # window reads event["code"] to pick its own wording for the event.
    service = MapHideService()

    service._emit("status", overlay_module.EVENT_CONNECTED, "Connected to OBS.")

    event = service.events.get_nowait()
    assert event["kind"] == "status"
    assert event["code"] == overlay_module.EVENT_CONNECTED


def test_emit_carries_the_scene_an_event_is_about():
    service = MapHideService()

    service._emit("status", overlay_module.EVENT_SCENE, "Switched to scene: Gameplay.")
    service._emit(
        "status", overlay_module.EVENT_SCENE, "Switched to scene: Camera.", subject="Camera"
    )

    assert service.events.get_nowait()["subject"] is None
    assert service.events.get_nowait()["subject"] == "Camera"


def test_a_new_service_reads_as_idle():
    status = MapHideService().status

    assert (status.state, status.message) == (overlay_module.IDLE, "Idle")


def test_stopping_a_service_that_is_not_running_changes_nothing():
    service = MapHideService()

    service.stop()

    assert service.status.state == overlay_module.IDLE


def test_a_running_service_reads_as_stopping_until_it_has_stopped():
    service = MapHideService()
    service._running = True

    service.stop()
    assert service.status.state == overlay_module.STOPPING

    # A late event from the worker cannot undo it...
    service._set_status(overlay_module.CONNECTED, "Connected to OBS.")
    assert service.status.state == overlay_module.STOPPING

    # ...only the stop finishing can.
    service._set_status(overlay_module.STOPPED, "MapHide stopped.")
    assert service.status.state == overlay_module.STOPPED


def test_a_stop_after_the_worker_has_finished_is_not_shown_as_stopping():
    service = MapHideService()
    service._running = True
    service._set_status(overlay_module.STOPPED, "MapHide stopped.")

    service.stop()

    assert service.status.state == overlay_module.STOPPED


def test_starting_reads_as_starting_before_the_worker_has_done_anything(monkeypatch):
    service = MapHideService()
    monkeypatch.setattr(service, "_run", lambda cfg: None)

    service.start(hold_config())

    status = service.status
    assert (status.state, status.message) == (overlay_module.CONNECTING, "Starting...")


def test_starting_again_clears_a_previous_stop(monkeypatch):
    service = MapHideService()
    monkeypatch.setattr(service, "_run", lambda cfg: None)
    service._set_status(overlay_module.STOPPING, "Stopping...")

    service.start(hold_config())

    assert service.status.state == overlay_module.CONNECTING


def test_stopped_is_queued_before_running_flips_false(monkeypatch):
    # The controller polls is_running to know when it is safe to start the
    # replacement worker after saving settings restarts it. If
    # "stopped" were queued *after* is_running flips False, a poll landing
    # in that gap could start the new worker - and let it enqueue its own
    # events - before the old "stopped" event even reaches the queue,
    # letting a stale "MapHide stopped." land on top of the new worker's
    # live status a moment after it was already showing something current.
    service = MapHideService()
    service._running = True  # normally set by start(), bypassed here
    running_when_stopped_was_emitted = []
    original_emit = service._emit

    def spying_emit(kind, code, message, **kwargs):
        if kind == "stopped":
            running_when_stopped_was_emitted.append(service.is_running)
        original_emit(kind, code, message, **kwargs)

    monkeypatch.setattr(service, "_emit", spying_emit)

    def fail_fast(host, port, password):
        raise ObsAuthError("bad password")

    monkeypatch.setattr(overlay_module, "connect_obs", fail_fast)

    cfg = AppConfig(
        host="192.0.2.2",
        port=4455,
        password="wrong",
        scene_item_name="Overlay",
        hotkey="G",
        toggle_mode=False,
        hide_hotkey="H",
    )

    # A bad password gives up immediately (no retry), reaching finally fast
    # and deterministically - run synchronously, no real thread needed.
    service._run(cfg)

    assert running_when_stopped_was_emitted == [True]


def test_a_failed_debug_log_start_is_reported_as_an_event(monkeypatch):
    # configure_logging can't write its own failure to the file it just
    # failed to open - this has to reach the user some other way, or a
    # ticked "write a debug log" checkbox silently produces nothing.
    monkeypatch.setattr(overlay_module, "configure_logging", lambda enabled: "Permission denied")

    def fail_fast(host, port, password):
        raise ObsAuthError("bad password")

    monkeypatch.setattr(overlay_module, "connect_obs", fail_fast)

    service = MapHideService()
    service._running = True
    cfg = AppConfig(
        host="192.0.2.2",
        port=4455,
        password="wrong",
        scene_item_name="Overlay",
        hotkey="G",
        toggle_mode=False,
        hide_hotkey="H",
        log_enabled=True,
    )

    service._run(cfg)

    messages = []
    while not service.events.empty():
        messages.append(service.events.get_nowait()["message"])

    assert any("Permission denied" in m for m in messages)


def test_the_active_config_is_logged_at_startup_without_the_password_or_address(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(logs, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(logs, "LOG_PATH", tmp_path / "maphide-debug.log")
    monkeypatch.setattr(logs, "_rolled_this_process", False)

    def fail_fast(host, port, password):
        raise ObsAuthError("bad password")

    monkeypatch.setattr(overlay_module, "connect_obs", fail_fast)

    service = MapHideService()
    service._running = True
    cfg = AppConfig(
        host="192.0.2.2",
        port=4455,
        password="super secret",
        scene_item_name="Overlay",
        hotkey="M",
        toggle_mode=False,
        hide_hotkey="H",
        log_enabled=True,
    )

    service._run(cfg)
    logs.configure_logging(False)  # detach, matching tests/test_logs.py's own fixture teardown

    contents = (tmp_path / "maphide-debug.log").read_text(encoding="utf-8")
    assert "Overlay" in contents
    assert "hotkey=M" in contents
    assert "192.0.2.2" not in contents
    assert "super secret" not in contents


def test_a_mid_session_drop_updates_the_status_immediately(monkeypatch):
    # The status line reflects a lost OBS connection right away. Leaving the
    # reconnect countdown to say so would let the line go on showing
    # "Connected to OBS." for up to a full RECONNECT_TICK after the link died.
    connect_attempts = []

    def fake_connect(host, port, password):
        connect_attempts.append(1)
        if len(connect_attempts) == 1:
            return RecordingClient()
        # Give up on the retry so _run reaches "stopped" without a real wait.
        raise ObsAuthError("bad password")

    monkeypatch.setattr(overlay_module, "connect_obs", fake_connect)

    def failing_get_current_scene(client):
        raise ObsConnectionError("The connection to OBS was lost.")

    monkeypatch.setattr(overlay_module, "get_current_scene", failing_get_current_scene)
    # Not what's under test here (see the _wait_with_countdown tests) - kept
    # tiny so a real reconnect attempt doesn't slow this test down.
    monkeypatch.setattr(overlay_module, "RECONNECT_TICK", 0.001)
    monkeypatch.setattr(overlay_module, "RECONNECT_DELAY", 0.001)

    service = MapHideService()
    service._running = True
    status_after_each_event = []
    original_emit = service._emit

    def spying_emit(kind, code, message, **kwargs):
        original_emit(kind, code, message, **kwargs)
        status_after_each_event.append((message, service.status))

    monkeypatch.setattr(service, "_emit", spying_emit)

    service._run(hold_config())

    status_after_drop = next(
        status for message, status in status_after_each_event if "lost" in message
    )
    assert status_after_drop.state == overlay_module.RECONNECTING
    assert "lost" in status_after_drop.message


def test_overlay_available_does_not_go_stale_once_the_only_carrying_scene_is_dropped(
    monkeypatch,
):
    # catch_up_one_stale_scene can drop the one background scene
    # that actually carries the source (a rejected write - the scene was
    # deleted/renamed in OBS). If overlay_available isn't recomputed
    # afterward, MapHide keeps treating the overlay as available and can log
    # "Overlay shown."/"Overlay hidden." even though no scene left in
    # scene_items carries the source - nothing was actually written to OBS.
    client = SceneBGetsDroppedClient()
    monkeypatch.setattr(overlay_module, "connect_obs", lambda host, port, password: client)

    service = MapHideService()
    service._running = True
    poll_calls = {"n": 0}

    def fake_poll_hotkey(vk_codes):
        poll_calls["n"] += 1
        # Call 1 is the connect-time seed; call 2 is the first main-loop
        # iteration, while SceneB (the only scene carrying the source) still
        # exists - keep the key up so the drop happens with nothing pressed.
        # From call 3 on, the key is held, to see whether a SHOW still fires
        # once nothing left in scene_items actually carries the source.
        down = poll_calls["n"] >= 3
        if poll_calls["n"] >= 8:
            service._stop_event.set()  # stop after a few more iterations either way
        return down, down

    monkeypatch.setattr(overlay_module, "poll_hotkey", fake_poll_hotkey)

    service._run(hold_config())

    events = []
    while not service.events.empty():
        events.append(service.events.get_nowait())

    assert any("no longer available" in e["message"] for e in events), (
        "test setup sanity: SceneB should have been dropped before the key was held"
    )
    assert [e for e in events if e["kind"] == "overlay"] == [], (
        "MapHide logged an overlay action after the only scene carrying the "
        "source was dropped - overlay_available was not recomputed"
    )


def test_no_overlay_event_is_logged_when_the_active_scene_has_nothing_to_write_to(
    monkeypatch,
):
    # overlay_available can be True from a source that only
    # exists in a *different* scene - correctly, since sync_scene keeps that
    # background scene caught up. But sync_scene silently no-ops for the
    # active scene when it has nothing to write to, so logging "Overlay
    # shown."/"Overlay hidden." here is misleading: nothing changed on the
    # scene actually being watched.
    client = ActiveSceneMissingSourceClient()
    monkeypatch.setattr(overlay_module, "connect_obs", lambda host, port, password: client)

    service = MapHideService()
    service._running = True
    poll_calls = {"n": 0}

    def fake_poll_hotkey(vk_codes):
        poll_calls["n"] += 1
        # Call 1 is the connect-time seed; call 2 is the first main-loop
        # iteration. From call 3 on, the key is held.
        down = poll_calls["n"] >= 3
        if poll_calls["n"] >= 6:
            service._stop_event.set()
        return down, down

    monkeypatch.setattr(overlay_module, "poll_hotkey", fake_poll_hotkey)

    service._run(hold_config())

    events = []
    while not service.events.empty():
        events.append(service.events.get_nowait())

    assert [e for e in events if e["kind"] == "overlay"] == []


def test_an_overlay_event_is_still_logged_when_the_active_scene_has_the_source(
    monkeypatch,
):
    # The ordinary case - the active scene really does carry the source -
    # must keep its log line. Only the "nothing to write to" case goes quiet.
    client = SingleSceneWithSourceClient()
    monkeypatch.setattr(overlay_module, "connect_obs", lambda host, port, password: client)

    service = MapHideService()
    service._running = True
    poll_calls = {"n": 0}

    def fake_poll_hotkey(vk_codes):
        poll_calls["n"] += 1
        down = poll_calls["n"] >= 3
        if poll_calls["n"] >= 6:
            service._stop_event.set()
        return down, down

    monkeypatch.setattr(overlay_module, "poll_hotkey", fake_poll_hotkey)

    service._run(hold_config())

    events = []
    while not service.events.empty():
        events.append(service.events.get_nowait())

    assert [e["message"] for e in events if e["kind"] == "overlay"] == ["Overlay shown."]


# --- seed_key_edge_tracking ---------------------------------------------------


def test_seed_key_edge_tracking_seeds_from_a_real_poll(monkeypatch):
    calls = []

    def fake_poll_hotkey(vk_codes):
        calls.append(list(vk_codes))
        return (vk_codes == [1], False)

    monkeypatch.setattr(overlay_module, "poll_hotkey", fake_poll_hotkey)
    cfg = replace(hold_config(), toggle_mode=True)

    seeded = seed_key_edge_tracking(OverlayState(), cfg, [1], [2])

    assert calls == [[1], [2]]
    assert seeded.show_key_was_down is True
    assert seeded.hide_key_was_down is False


def test_seed_key_edge_tracking_keeps_everything_but_the_key_edges(monkeypatch):
    # A reconnect keeps the intent, what OBS was last told and a hide still
    # counting down; only the key edges come from the fresh poll.
    monkeypatch.setattr(overlay_module, "poll_hotkey", lambda vk_codes: (False, False))
    cfg = replace(hold_config(), toggle_mode=True)
    before = OverlayState(
        desired_visible=False,
        overlay_visible=True,
        last_action_time=datetime(2026, 1, 1, 12, 0, 0),
        hide_requested_at=datetime(2026, 1, 1, 12, 0, 1),
        show_key_was_down=True,
        hide_key_was_down=True,
    )

    seeded = seed_key_edge_tracking(before, cfg, [1], [2])

    assert seeded == replace(before, show_key_was_down=False, hide_key_was_down=False)


def test_seed_key_edge_tracking_skips_the_hide_poll_in_hold_mode(monkeypatch):
    # Matches the same toggle_mode gate the main poll loop already uses -
    # hold mode never reads hide_key_was_down, so there is nothing to poll.
    calls = []

    def fake_poll_hotkey(vk_codes):
        calls.append(list(vk_codes))
        return (True, False)

    monkeypatch.setattr(overlay_module, "poll_hotkey", fake_poll_hotkey)
    cfg = hold_config()

    seeded = seed_key_edge_tracking(OverlayState(), cfg, [1], [2])

    assert calls == [[1]]
    assert seeded.hide_key_was_down is False


# --- scene_is_stale ----------------------------------------------------------


def test_scene_is_stale_when_never_synced():
    scene_items = {"Gameplay": 1}
    assert scene_is_stale(scene_items, {}, "Gameplay", True) is True
    assert scene_is_stale(scene_items, {}, "Gameplay", False) is True


def test_scene_is_not_stale_once_it_matches():
    scene_items = {"Gameplay": 1}
    scene_synced = {"Gameplay": True}
    assert scene_is_stale(scene_items, scene_synced, "Gameplay", True) is False


def test_scene_is_stale_again_once_the_target_changes():
    scene_items = {"Gameplay": 1}
    scene_synced = {"Gameplay": True}
    assert scene_is_stale(scene_items, scene_synced, "Gameplay", False) is True


def test_a_scene_without_the_source_is_never_stale():
    scene_items = {"Just Chatting": 2}  # no "Gameplay" entry at all
    assert scene_is_stale(scene_items, {}, "Gameplay", True) is False


# --- find_stale_scene ---------------------------------------------------------


def test_find_stale_scene_returns_the_first_one_needing_a_write():
    scene_items = {"Gameplay": 1, "Just Chatting": 2, "Break": 3}
    scene_synced = {"Gameplay": True}  # already matches; the other two do not

    assert find_stale_scene(scene_items, scene_synced, "Gameplay", True) == "Just Chatting"


def test_find_stale_scene_excludes_the_active_scene():
    scene_items = {"Gameplay": 1}
    # "Gameplay" is stale, but it is also the excluded (active) scene.
    assert find_stale_scene(scene_items, {}, "Gameplay", True) is None


def test_find_stale_scene_returns_none_once_everything_matches():
    scene_items = {"Gameplay": 1, "Just Chatting": 2}
    scene_synced = {"Gameplay": True, "Just Chatting": True}
    assert find_stale_scene(scene_items, scene_synced, "Gameplay", True) is None


# --- sync_scene ----------------------------------------------------------------


def test_sync_scene_writes_and_records_exactly_one_scene():
    client = RecordingClient()
    scene_items = {"Gameplay": 1, "Just Chatting": 2}
    scene_synced = {}

    sync_scene(client, scene_items, scene_synced, "Gameplay", True)

    assert client.calls == [_scene_call("Gameplay", 1, True)]
    assert scene_synced == {"Gameplay": True}


def test_sync_scene_does_not_mark_a_scene_synced_when_its_item_id_is_unknown():
    # A scene whose source hasn't been detected there yet (scene_items maps
    # it to None) has nothing to write to. Marking it "synced" anyway would
    # make scene_is_stale wrongly report it as already correct once the
    # source is later found there, permanently skipping the write it needs.
    client = RecordingClient()
    scene_items = {"SceneA": 1, "SceneB": None}
    scene_synced = {}

    sync_scene(client, scene_items, scene_synced, "SceneB", True)

    assert client.calls == []
    assert scene_synced == {}


# --- catch_up_one_stale_scene --------------------------------------------------


def test_catch_up_one_stale_scene_does_nothing_when_nothing_is_stale():
    client = RecordingClient()
    scene_items = {"Gameplay": 1}
    scene_synced = {"Gameplay": True}

    dropped = catch_up_one_stale_scene(client, scene_items, scene_synced, "Gameplay", True)

    assert dropped is None
    assert client.calls == []


def test_catch_up_one_stale_scene_writes_normally_on_success():
    client = RecordingClient()
    scene_items = {"Gameplay": 1, "Just Chatting": 2}
    scene_synced = {}

    dropped = catch_up_one_stale_scene(client, scene_items, scene_synced, "Gameplay", True)

    assert dropped is None
    assert client.calls == [_scene_call("Just Chatting", 2, True)]
    assert scene_synced == {"Just Chatting": True}


def test_catch_up_one_stale_scene_drops_a_scene_whose_write_is_rejected():
    # A deleted or renamed scene's cached item ID goes stale - OBS rejects
    # the write, and this must be handled locally (drop the scene from
    # tracking) rather than letting the failure propagate and look like the
    # whole connection died.
    client = FailingSceneClient(fails_for_scene_item_id=2)
    scene_items = {"Gameplay": 1, "Deleted Scene": 2}
    scene_synced = {}

    dropped = catch_up_one_stale_scene(client, scene_items, scene_synced, "Gameplay", True)

    assert dropped == "Deleted Scene"
    assert scene_items == {"Gameplay": 1}
    assert scene_synced == {}


# --- recheck_missing_source ---------------------------------------------------


def test_recheck_missing_source_does_nothing_once_already_known():
    client = RecordingClient()
    scene_items = {"Gameplay": 7}

    found = recheck_missing_source(client, scene_items, "Gameplay", "Overlay")

    assert found is False
    assert client.calls == []  # never asks OBS - nothing to catch up on
    assert scene_items == {"Gameplay": 7}


def test_recheck_missing_source_still_not_found_changes_nothing():
    client = SceneItemLookupClient({"sceneItems": []})
    scene_items = {"Gameplay": None}

    found = recheck_missing_source(client, scene_items, "Gameplay", "Overlay")

    assert found is False
    assert scene_items == {"Gameplay": None}


def test_recheck_missing_source_finds_it_when_added():
    client = SceneItemLookupClient({"sceneItems": [{"sourceName": "Overlay", "sceneItemId": 7}]})
    scene_items = {"Gameplay": None}

    found = recheck_missing_source(client, scene_items, "Gameplay", "Overlay")

    assert found is True
    assert scene_items == {"Gameplay": 7}
    assert client.calls == [("GetSceneItemList", {"sceneName": "Gameplay"})]


# --- scene_status ----------------------------------------------------------------


def test_scene_status_reports_a_switch_by_default():
    assert scene_status("Gameplay") == "Switched to scene: Gameplay."


def test_scene_status_reports_first_detection_separately():
    assert scene_status("Gameplay", is_first_detection=True) == "New scene detected: Gameplay."


# --- a blip during a scene switch must not leak into the write --------------


def test_a_hold_mode_blip_never_reaches_a_write_for_either_scene():
    cfg = hold_config(hide_delay_ms=120)
    state = OverlayState()
    scene_items = {"Gameplay": 1, "Just Chatting": 2}
    scene_synced = {}
    client = RecordingClient()

    # Press and hold G on Gameplay: shows immediately, and the hot path
    # records it synced the same way overlay.py's SHOW branch would.
    state, action = decide(cfg, state, True, False, False, True, at(0))
    assert action == SHOW
    sync_scene(client, scene_items, scene_synced, "Gameplay", state.overlay_visible)

    # A brief real release lands on the same poll a scene switch to
    # "Just Chatting" is being handled. desired_visible reflects it (that's
    # correct, it's the raw key state) but overlay_visible must not, since
    # the hide hasn't survived its debounce and hide_delay yet.
    state, action = decide(cfg, state, False, False, False, True, at(10))
    assert action is None
    assert state.desired_visible is False
    assert state.overlay_visible is True

    # The entered scene has never been synced, so it needs a write - but it
    # must use the settled value, not anything derived from the blip.
    assert scene_is_stale(scene_items, scene_synced, "Just Chatting", state.overlay_visible)
    sync_scene(client, scene_items, scene_synced, "Just Chatting", state.overlay_visible)

    assert client.calls == [
        _scene_call("Gameplay", 1, True),
        _scene_call("Just Chatting", 2, True),
    ]

    # The key was released for real, though, so the ordinary hide-delay logic
    # still fires the hide once it elapses - untouched by any of the above.
    state, action = decide(cfg, state, False, False, False, True, at(200))
    assert action == HIDE
    assert state.overlay_visible is False


# --- a scene must be caught up before you switch back to it -----------------


def test_background_catch_up_fixes_a_stale_scene_before_you_return_to_it():
    scene_items = {"Gameplay": 1, "Just Chatting": 2}
    scene_synced = {}
    client = RecordingClient()

    # Show while on Gameplay, then switch to Just Chatting (still shown) -
    # both scenes end up correctly synced to True.
    sync_scene(client, scene_items, scene_synced, "Gameplay", True)
    sync_scene(client, scene_items, scene_synced, "Just Chatting", True)

    # Release the key while on Just Chatting: only the active scene is
    # touched by the hot path, exactly like overlay.py's HIDE branch.
    sync_scene(client, scene_items, scene_synced, "Just Chatting", False)

    # At this instant, Gameplay is genuinely stale - left uncorrected, it
    # would still show True in OBS until something writes False to it.
    assert scene_is_stale(scene_items, scene_synced, "Gameplay", False) is True

    # One background catch-up step, run the way overlay.py runs it every
    # poll while on Just Chatting, fixes it well before anyone could
    # plausibly switch back.
    stale = find_stale_scene(scene_items, scene_synced, "Just Chatting", False)
    assert stale == "Gameplay"
    sync_scene(client, scene_items, scene_synced, stale, False)

    # Switching back now needs no write at all - nothing to flash.
    assert scene_is_stale(scene_items, scene_synced, "Gameplay", False) is False
    calls_before_returning = len(client.calls)
    if scene_is_stale(scene_items, scene_synced, "Gameplay", False):
        sync_scene(client, scene_items, scene_synced, "Gameplay", False)
    assert len(client.calls) == calls_before_returning

    assert client.calls == [
        _scene_call("Gameplay", 1, True),
        _scene_call("Just Chatting", 2, True),
        _scene_call("Just Chatting", 2, False),
        _scene_call("Gameplay", 1, False),
    ]


# --- adding the source to the active scene needs no switch -----------------


def test_source_added_to_the_active_scene_is_picked_up_without_a_switch():
    cfg = hold_config(hide_delay_ms=0)
    scene_items = {"Gameplay": None}  # source isn't in the active scene yet
    scene_synced = {}
    client = SceneItemLookupClient({"sceneItems": [{"sourceName": "Overlay", "sceneItemId": 5}]})
    state = OverlayState()

    # G is pressed while the source is still missing - overlay_available is
    # False, so nothing happens, exactly like overlay.py's own gating.
    overlay_available = any(found is not None for found in scene_items.values())
    assert overlay_available is False
    state, action = decide(cfg, state, True, False, False, overlay_available, at(0))
    assert action is None

    # The source gets added to Gameplay in OBS. The periodic recheck (run
    # independently of any scene switch, the way overlay.py's _run() runs
    # it) picks it up.
    found = recheck_missing_source(client, scene_items, "Gameplay", cfg.scene_item_name)
    assert found is True
    overlay_available = any(found is not None for found in scene_items.values())
    assert overlay_available is True

    # G is still held - the very next poll now actually shows it, no scene
    # switch required.
    state, action = decide(cfg, state, True, False, False, overlay_available, at(10))
    assert action == SHOW
    sync_scene(client, scene_items, scene_synced, "Gameplay", state.overlay_visible)

    assert client.calls[-1] == _scene_call("Gameplay", 5, True)


def test_a_press_while_the_active_scenes_item_id_is_unknown_does_not_block_the_later_correction():
    # overlay_available can already be True because the source exists in a
    # *different* scene, so a press while on a scene whose item_id isn't
    # known yet still fires a SHOW/HIDE action and calls sync_scene. That
    # must not mark the scene "synced" when nothing was written - doing so
    # would permanently block the real write once the source is later found
    # there too.
    cfg = hold_config(hide_delay_ms=0)
    scene_items = {"SceneA": 1, "SceneB": None}
    scene_synced = {}
    client = SceneItemLookupClient({"sceneItems": [{"sourceName": "Overlay", "sceneItemId": 7}]})
    state = OverlayState()
    overlay_available = any(found is not None for found in scene_items.values())
    assert overlay_available is True  # source already exists in SceneA

    # Press G while on SceneB, whose item_id isn't known yet.
    state, action = decide(cfg, state, True, False, False, overlay_available, at(0))
    assert action == SHOW
    sync_scene(client, scene_items, scene_synced, "SceneB", state.overlay_visible)
    assert client.calls == []  # nothing to write to yet

    # The source gets added to SceneB in OBS; the periodic recheck finds it.
    found = recheck_missing_source(client, scene_items, "SceneB", cfg.scene_item_name)
    assert found is True

    # SceneB must still be considered stale - the sync above wrote nothing,
    # so this is the first real chance to.
    assert scene_is_stale(scene_items, scene_synced, "SceneB", state.overlay_visible) is True
    sync_scene(client, scene_items, scene_synced, "SceneB", state.overlay_visible)

    assert client.calls[-1] == _scene_call("SceneB", 7, True)


# --- stop_wait_should_continue -------------------------------------------------
#
# The cutoff both the window's exit path (controller.py) and headless Ctrl+C (map_hider.py)
# use to decide when it's safe to stop waiting on a MapHideService to
# actually finish stopping. Pure on purpose: a single fixed wait could give
# up on a slow, multi-scene shutdown cleanup before it finished, so real
# elapsed time must never be the reason to stop waiting on its own - only
# is_running going False (or a ceiling meant as a backstop, not a
# normal-case budget) can be.

CEILING = 15_000


def test_keeps_waiting_while_running_and_under_the_ceiling():
    assert stop_wait_should_continue(True, 0, CEILING) is True
    assert stop_wait_should_continue(True, CEILING - 1, CEILING) is True


def test_stops_the_instant_the_service_reports_not_running():
    assert stop_wait_should_continue(False, 0, CEILING) is False
    assert stop_wait_should_continue(False, CEILING * 10, CEILING) is False


def test_stops_once_the_ceiling_is_reached_even_if_still_running():
    # The backstop: quitting (GUI or headless) must still eventually finish
    # even if something someday blocks past its own timeouts.
    assert stop_wait_should_continue(True, CEILING, CEILING) is False
    assert stop_wait_should_continue(True, CEILING + 1, CEILING) is False


def test_no_ceiling_means_wait_indefinitely_while_running():
    # The GUI's restart path (ceiling_ms=None): the app keeps running either
    # way, so there's no reason to ever give up on the old worker's cleanup.
    assert stop_wait_should_continue(True, 10**9, None) is True


def test_no_ceiling_still_stops_once_not_running():
    assert stop_wait_should_continue(False, 10**9, None) is False


# --- the snapshot a window draws from ---------------------------------------


def test_the_snapshot_is_empty_while_no_scene_is_known():
    snapshot = overlay_module.obs_snapshot(None, {"Gameplay": 2}, overlay_visible=True)

    assert snapshot == overlay_module.ObsSnapshot()


def test_the_snapshot_counts_only_scenes_that_carry_the_source():
    snapshot = overlay_module.obs_snapshot(
        "Gameplay", {"Gameplay": 2, "Camera": 5, "Chatting": None}, overlay_visible=False
    )

    assert snapshot == overlay_module.ObsSnapshot(
        scene="Gameplay", covered=False, source_scene_count=2
    )


def test_the_map_counts_as_covered_only_on_a_scene_that_carries_the_source():
    scene_items = {"Gameplay": 2, "Chatting": None}

    assert overlay_module.obs_snapshot("Gameplay", scene_items, overlay_visible=True).covered
    assert not overlay_module.obs_snapshot("Chatting", scene_items, overlay_visible=True).covered
    assert not overlay_module.obs_snapshot("Gameplay", scene_items, overlay_visible=False).covered


def test_a_new_service_has_an_empty_snapshot():
    assert MapHideService().snapshot == overlay_module.ObsSnapshot()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"host": ""}, "OBS Host is required."),
        ({"scene_item_name": ""}, "OBS Source Name is required."),
    ],
)
def test_the_worker_wont_start_without_a_host_or_source_name(changes, message):
    service = MapHideService()

    with pytest.raises(ValueError, match=message):
        service.start(replace(hold_config(), **changes))

    assert service.is_running is False
    assert service.status.state == overlay_module.IDLE
    assert service.events.empty()


def test_a_start_without_a_source_name_says_why_in_the_debug_log(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(logs, "LOG_PATH", tmp_path / "maphide-debug.log")
    monkeypatch.setattr(logs, "_rolled_this_process", False)
    cfg = replace(hold_config(), scene_item_name="", log_enabled=True)
    try:
        with pytest.raises(ValueError):
            MapHideService().start(cfg)
        written = (tmp_path / "maphide-debug.log").read_text(encoding="utf-8")
    finally:
        logs.configure_logging(False)

    assert "Not connecting: OBS Source Name is required." in written


# --- the window's test button -------------------------------------------------


def test_the_test_button_stands_for_the_show_key_in_hold_mode():
    cfg = AppConfig(host="h", port=1, password="", scene_item_name="s")

    assert overlay_module.manual_input_target(cfg, False, desired_visible=True) == SHOW


def test_in_toggle_mode_the_test_button_stands_for_whichever_key_changes_things():
    cfg = AppConfig(host="h", port=1, password="", scene_item_name="s", toggle_mode=True)

    assert overlay_module.manual_input_target(cfg, False, desired_visible=False) == SHOW
    assert overlay_module.manual_input_target(cfg, False, desired_visible=True) == HIDE


def test_with_one_key_for_both_the_test_button_is_always_that_key():
    cfg = AppConfig(host="h", port=1, password="", scene_item_name="s", toggle_mode=True)

    assert overlay_module.manual_input_target(cfg, True, desired_visible=True) == SHOW


def test_a_test_press_is_remembered_until_the_worker_reads_it():
    service = MapHideService()

    service.set_manual_input(True)
    service.set_manual_input(False)

    assert service._take_manual_input() == (False, True)
    assert service._take_manual_input() == (False, False)


def test_holding_the_test_button_is_one_press_not_many():
    service = MapHideService()

    service.set_manual_input(True)
    service.set_manual_input(True)

    assert service._take_manual_input() == (True, True)
    assert service._take_manual_input() == (True, False)
