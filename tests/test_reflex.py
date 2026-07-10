"""Phase 0.9 — video-rate visual reflex: cheap callback + dedicated worker + loop-handoff firing."""
from __future__ import annotations

import threading
import time
import types

import pytest

from autobot.brain.reflex_vision import LoomingDetector, VisualReflex
from autobot.robot.media_hub import MediaHub


def _frame():
    return types.SimpleNamespace(wall_ts=time.monotonic(), seq=1, gray=lambda: "G")


def test_callback_only_enqueues_no_processing():
    rf = VisualReflex(on_loom=lambda s: None, threshold=0.1)
    rf._det.update_gray = lambda g: 0.9          # would fire IF the callback processed (it must not)
    rf._on_frame(_frame())
    assert rf._pending is not None and rf.fires == 0   # callback only stored the frame + returned


def test_visual_reflex_fires_via_worker():
    hub = MediaHub()
    got = {}
    done = threading.Event()

    def on_loom(stages):
        got["stages"] = stages
        done.set()

    rf = VisualReflex(on_loom=on_loom, threshold=0.1, confirm_frames=1, cooldown_s=0.0)
    rf._det.update_gray = lambda g: 0.5          # force a looming detection in the worker
    rf.attach(hub)
    try:
        hub.publish_video(_frame())
        assert done.wait(2.0)
        st = got["stages"]
        assert st["score"] == 0.5 and "arrival" in st and "detection" in st
        assert rf.fires == 1 and rf.last_latency_ms >= 0.0
    finally:
        rf.stop()


def test_visual_reflex_drops_superseded_frames():
    hub = MediaHub()
    seen = []
    ev = threading.Event()

    def on_loom(score):
        seen.append(score)
        ev.set()

    rf = VisualReflex(on_loom=on_loom, threshold=0.1)
    rf._det.update_gray = lambda g: 0.3
    # don't attach the worker; verify the bounded single-slot holder keeps only the newest frame
    rf._on_frame(types.SimpleNamespace(wall_ts=1.0, seq=1, gray=lambda: "A"))
    rf._on_frame(types.SimpleNamespace(wall_ts=2.0, seq=2, gray=lambda: "B"))
    frame, _arrival = rf._pending
    assert frame.seq == 2          # newest only; the older frame was superseded


def test_visual_reflex_start_stop_restart_no_leaks():
    hub = MediaHub()
    rf = VisualReflex(on_loom=lambda s: None, threshold=0.1)
    base = hub.stats()["video_subs"]
    rf.attach(hub)
    assert hub.stats()["video_subs"] == base + 1 and rf._thread is not None and rf._thread.is_alive()
    rf.stop()
    assert hub.stats()["video_subs"] == base and rf._thread is None
    # restart -> exactly one subscriber again, fresh worker, no leak
    rf.attach(hub)
    assert hub.stats()["video_subs"] == base + 1
    rf.stop()
    assert hub.stats()["video_subs"] == base


def test_looming_still_when_no_motion():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    d = LoomingDetector()
    g = np.zeros((120, 160), dtype=np.uint8)
    assert d.update_gray(g) == 0.0     # first frame: no previous
    assert d.update_gray(g) == 0.0     # identical view: no expansion -> not looming


# --- debounce (the June 28 wedge: single-frame spikes / rapid refires must not spam stops) ---

def _wait_until(pred, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _run_debounced(scores, *, confirm_frames, cooldown_s):
    """Feed the worker a deterministic per-frame score sequence; return the number of fires."""
    hub = MediaHub()
    fires = []
    processed = []
    it = iter(scores)

    def update(_g):
        s = next(it)
        processed.append(s)
        return s

    rf = VisualReflex(on_loom=lambda st: fires.append(st["score"]),
                      threshold=0.1, confirm_frames=confirm_frames, cooldown_s=cooldown_s)
    rf._det.update_gray = update
    rf.attach(hub)
    try:
        for i in range(len(scores)):
            hub.publish_video(_frame())
            assert _wait_until(lambda: len(processed) > i), "worker did not process the frame"
    finally:
        rf.stop()
    return fires


def test_loom_single_frame_spike_does_not_fire():
    # One frame over threshold then quiet: confirmation requires 2 consecutive -> no stop.
    fires = _run_debounced([0.5, 0.0, 0.0], confirm_frames=2, cooldown_s=0.0)
    assert fires == []


def test_loom_sustained_fires_once_then_cooldown_blocks_refire():
    # Sustained loom fires exactly once; the burst that follows is inside the cooldown -> suppressed.
    fires = _run_debounced([0.5, 0.5, 0.5, 0.5, 0.5], confirm_frames=2, cooldown_s=60.0)
    assert len(fires) == 1


def test_loom_streak_resets_on_quiet_frame():
    # over, quiet, over -> the streak reset means confirm_frames=2 is never reached.
    fires = _run_debounced([0.5, 0.0, 0.5, 0.0, 0.5], confirm_frames=2, cooldown_s=0.0)
    assert fires == []
