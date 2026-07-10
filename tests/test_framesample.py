"""Phase 0.6 — sequence-aware FrameSample: motion evidence can tell a NEW frame from a stale cached one."""
from __future__ import annotations

import pytest

from autobot.robot.link import RobotLink
from autobot.robot.media_hub import FrameSample, MediaHub, VideoFrame
from autobot.robot.mock_link import MockRobotLink


def _video_frame(seq: int, val: int = 0, degraded: bool = False):
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    import time
    bgr = np.full((16, 16, 3), val % 256, dtype=np.uint8)
    return VideoFrame(bgr=bgr, width=16, height=16, seq=seq, rtp_ts=seq * 3000,
                      wall_ts=time.monotonic(), degraded=degraded)


def test_media_hub_latest_sample_atomic_and_seq():
    hub = MediaHub()
    assert hub.latest_sample().valid is False
    hub.publish_video(_video_frame(1, 10))
    s1 = hub.latest_sample()
    assert s1.valid and s1.seq == 1 and s1.jpeg
    hub.publish_video(_video_frame(2, 200))
    s2 = hub.latest_sample()
    assert s2.seq == 2 and s2.seq > s1.seq


def test_degraded_frames_skipped_by_sample_and_jpeg():
    # Corrupt-decode frames count for liveness but never feed vision/evidence/UI: latest_sample and
    # latest_video_jpeg keep serving the last GOOD frame (whose age honestly grows during the episode).
    hub = MediaHub()
    hub.publish_video(_video_frame(1, 10))
    good = hub.latest_sample()
    assert good.seq == 1
    hub.publish_video(_video_frame(2, 200, degraded=True))
    hub.publish_video(_video_frame(3, 250, degraded=True))
    s = hub.latest_sample()
    assert s.seq == 1                              # still the last good frame
    assert hub.latest_frame().seq == 3             # raw latest (liveness) still advances
    assert hub.stats()["degraded_count"] == 2
    # recovery: the next clean frame becomes the vision source again
    hub.publish_video(_video_frame(4, 30))
    assert hub.latest_sample().seq == 4


def test_all_degraded_from_start_yields_no_sample():
    hub = MediaHub()
    hub.publish_video(_video_frame(1, 128, degraded=True))
    s = hub.latest_sample()
    assert s.valid is False and s.seq is None      # no good frame yet -> honest "no frame", motion stays blocked
    assert hub.latest_video_jpeg() is None


def test_corruption_detector_flags_flat_grey_but_not_scene():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    from autobot.robot.agora_native import _frame_degraded
    grey = np.full((72, 96, 3), 128, dtype=np.uint8)      # decoder garbage: flat neutral mid-grey
    assert _frame_degraded(grey) is True
    rng = np.random.default_rng(7)
    scene = rng.integers(0, 255, size=(72, 96, 3), dtype=np.uint8)   # busy colorful "scene"
    assert _frame_degraded(scene) is False


async def test_mock_snapshot_sample_advances_seq():
    link = MockRobotLink()
    a = await link.snapshot_sample()
    b = await link.snapshot_sample()
    assert a.valid and b.valid
    assert b.seq is not None and a.seq is not None and b.seq > a.seq


async def test_mock_freeze_seq_is_stale():
    link = MockRobotLink()
    a = await link.snapshot_sample()
    link._freeze_seq = True
    b = await link.snapshot_sample()
    assert b.seq == a.seq          # stalled stream -> same seq (evidence must read UNKNOWN, not moved/stuck)


async def test_contract_default_wrap_has_no_seq():
    # A link that only implements snapshot() gets the default wrap -> seq is None (freshness unprovable).
    class _Tiny(RobotLink):
        async def info(self): return {}
        async def telemetry(self): return {"awake": True}
        async def snapshot(self): return b"jpegbytes", None
        async def drive(self, ly, rx, *, generation=None, epoch=None, ticket_id=None): return {"ok": True}
        async def move(self, ly, rx, duration, *, generation=None, epoch=None, ticket_id=None): return {"ok": True}
        async def stop(self): return {"ok": True}
        async def action(self, name): return {"ok": True}
        async def connection(self, state): return {"ok": True}
        async def say_audio(self, g711, codec="mulaw"): return {"ok": True}
        async def say_text(self, text): return {"ok": True}

    fs = await _Tiny().snapshot_sample()
    assert isinstance(fs, FrameSample)
    assert fs.valid is True and fs.seq is None and fs.jpeg == b"jpegbytes"


async def test_perceive_attaches_frame():
    from autobot.brain.perception import perceive
    obs = await perceive(MockRobotLink(), want_image=True)
    assert obs.frame is not None and obs.frame.valid
    assert obs.jpeg == obs.frame.jpeg          # jpeg retained as a plain field for compatibility
