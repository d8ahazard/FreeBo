"""Vision reflex (brainstem) — a fast, non-LLM "something is looming, STOP" signal from the camera alone.

The EBO Air 2 exposes no ToF/IR distance in its cloud stream, so the original `agent._reflex_loop` ToF reflex
never fires there (docs/MOTION.md). This restores a reflex using only the camera: when the robot drives
toward a near obstacle, the optical-flow field EXPANDS (diverges) outward from the image center. Crucially,
divergence isolates *approach* from *turning* — a pure in-place pivot produces translational flow with ~zero
divergence, so this does not false-fire on turns.

Cheap (sparse Lucas-Kanade on a small grayscale frame), optional cv2 (returns 0 when unavailable), and
self-gating (≈0 when still). It is a best-effort guard between decisions, not a precise rangefinder; the
cerebellum's per-step camera confirmation (locomotion.py) remains the primary protection.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Callable, Optional

# Tunables (env-overridable). Threshold is normalized mean radial expansion per frame; conservative so it
# rarely false-fires. 0 disables. Enabled by default only for robots without real proximity sensing.
LOOM_THRESHOLD = float(os.environ.get("AUTOBOT_LOOM_THRESHOLD", "0.018"))
# Debounce (the June 28 live wedge: 5 fires in ~0.1s on the robot's OWN forward motion — scene expansion
# looks like looming, and each fire cut the in-flight move, cascading into a circuit-breaker HOLD):
#  * require this many CONSECUTIVE frames over threshold before firing (a real approaching obstacle keeps
#    expanding across frames; single-frame flow spikes from a start-of-motion jolt don't)
#  * then a cooldown before the reflex may fire again (mirrors the ToF reflex's `_reflex_active` anti-spam).
LOOM_CONFIRM_FRAMES = int(os.environ.get("AUTOBOT_LOOM_CONFIRM_FRAMES", "2"))
LOOM_COOLDOWN_S = float(os.environ.get("AUTOBOT_LOOM_COOLDOWN_S", "3.0"))
_WIDTH = 192
_CENTER_FRAC = 0.7   # only count features in the central region (where a head-on obstacle looms)


class LoomingDetector:
    """Feed it consecutive JPEG frames; get back a looming score (>= 0). Higher = expanding toward something."""

    def __init__(self) -> None:
        self._prev = None
        self._ok = True

    def _gray(self, jpeg: bytes):
        try:
            import cv2
            import numpy as np
            arr = np.frombuffer(jpeg, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
            if img is None:
                return None
            h = max(1, int(img.shape[0] * _WIDTH / img.shape[1]))
            return cv2.resize(img, (_WIDTH, h), interpolation=cv2.INTER_AREA)
        except Exception:  # noqa: BLE001
            self._ok = False
            return None

    def _resize(self, gray):
        """Resize an already-decoded grayscale array to the working width (aspect kept)."""
        try:
            import cv2
            h = max(1, int(gray.shape[0] * _WIDTH / gray.shape[1]))
            return cv2.resize(gray, (_WIDTH, h), interpolation=cv2.INTER_AREA)
        except Exception:  # noqa: BLE001
            return None

    def update(self, jpeg: Optional[bytes]) -> float:
        """Looming score from a JPEG frame (decodes, then runs the flow). 0 when unavailable/still."""
        if not jpeg or not self._ok:
            return 0.0
        return self._flow_score(self._gray(jpeg))

    def update_gray(self, gray) -> float:
        """Looming score from an ALREADY-DECODED grayscale frame (no JPEG re-decode) — for the video-rate
        reflex consuming MediaHub `VideoFrame.gray()` directly."""
        if gray is None or not self._ok:
            return 0.0
        return self._flow_score(self._resize(gray))

    def _flow_score(self, gray) -> float:
        prev = self._prev
        self._prev = gray
        if gray is None or prev is None or prev.shape != gray.shape:
            return 0.0
        try:
            import cv2
            import numpy as np
            feats = cv2.goodFeaturesToTrack(prev, maxCorners=120, qualityLevel=0.01, minDistance=6)
            if feats is None or len(feats) < 8:
                return 0.0
            nxt, st, _err = cv2.calcOpticalFlowPyrLK(prev, gray, feats, None)
            if nxt is None or st is None:
                return 0.0
            h, w = gray.shape
            cx, cy = w / 2.0, h / 2.0
            rx, ry = w * _CENTER_FRAC / 2.0, h * _CENTER_FRAC / 2.0
            radials = []
            for (p0, p1, ok) in zip(feats.reshape(-1, 2), nxt.reshape(-1, 2), st.reshape(-1)):
                if not ok:
                    continue
                dx0, dy0 = float(p0[0] - cx), float(p0[1] - cy)
                if abs(dx0) > rx or abs(dy0) > ry:
                    continue   # outside the central region — ignore edge flow
                dist = (dx0 * dx0 + dy0 * dy0) ** 0.5
                if dist < 4.0:
                    continue
                vx, vy = float(p1[0] - p0[0]), float(p1[1] - p0[1])
                radials.append((vx * dx0 + vy * dy0) / dist)   # outward (expansion) component
            if len(radials) < 6:
                return 0.0
            return max(0.0, float(np.mean(radials)) / w)
        except Exception:  # noqa: BLE001
            return 0.0


class VisualReflex:
    """Video-RATE looming reflex (the fastest *available* visual collision cue — NOT hard real-time, since it
    rides a cloud video stream). The MediaHub video callback only stores the newest frame and returns; a
    dedicated worker does the grayscale + optical-flow work and, on a looming detection, fires `on_loom`
    (which must schedule the actual robot stop/preempt onto the asyncio loop). Superseded frames are dropped —
    we never process a backlog. Latency is measured from frame arrival to the on_loom dispatch."""

    def __init__(self, on_loom: Callable[[dict], None], *, threshold: Optional[float] = None,
                 confirm_frames: Optional[int] = None, cooldown_s: Optional[float] = None) -> None:
        # on_loom receives a stage dict {"arrival", "detection", "score"} (monotonic times) so the consumer can
        # measure end-to-end latency through to the stop-command dispatch (the worker can't see that step).
        self.on_loom = on_loom
        self.threshold = LOOM_THRESHOLD if threshold is None else threshold
        self.confirm_frames = max(1, LOOM_CONFIRM_FRAMES if confirm_frames is None else int(confirm_frames))
        self.cooldown_s = max(0.0, LOOM_COOLDOWN_S if cooldown_s is None else float(cooldown_s))
        self._det = LoomingDetector()
        self._lock = threading.Lock()
        self._pending = None          # newest (VideoFrame, arrival_monotonic); only the latest is kept
        self._event = threading.Event()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._unsub = None                # MediaHub unsubscribe handle
        self.fires = 0
        self.last_score = 0.0
        self.last_latency_ms = 0.0
        self._over_streak = 0         # consecutive frames at/over threshold (confirmation counter)
        self._last_fire_ts = 0.0      # monotonic time of the last fire (cooldown anchor)

    def attach(self, hub) -> None:
        if self.threshold <= 0:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="visual-reflex", daemon=True)
        self._thread.start()
        self._unsub = hub.subscribe_video(self._on_frame)

    def stop(self) -> None:
        """Unsubscribe + wake + join the worker so a restart leaves no duplicate subscribers / leaked threads."""
        self._running = False
        if self._unsub is not None:
            try:
                self._unsub()
            except Exception:  # noqa: BLE001
                pass
            self._unsub = None
        self._event.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None

    def debug(self) -> dict:
        return {"threshold": self.threshold, "fires": self.fires,
                "confirm_frames": self.confirm_frames, "cooldown_s": self.cooldown_s,
                "last_score": round(self.last_score, 4), "last_latency_ms": round(self.last_latency_ms, 1)}

    def _on_frame(self, frame) -> None:
        # CHEAP: store newest ref + signal, then return. No decode/flow here (that's the worker's job).
        # Degraded (corrupt-decode) frames are dropped outright: grey macroblock soup reads as a huge
        # radial-flow spike and would false-fire the looming estop.
        if getattr(frame, "degraded", False):
            return
        with self._lock:
            self._pending = (frame, time.monotonic())
        self._event.set()

    def _loop(self) -> None:
        while self._running:
            if not self._event.wait(timeout=0.5):
                continue
            self._event.clear()
            if not self._running:
                break
            with self._lock:
                item = self._pending
                self._pending = None            # drop superseded frames; only process the freshest
            if not item:
                continue
            frame, arrival = item
            gray = None
            try:
                gray = frame.gray()
            except Exception:  # noqa: BLE001
                gray = None
            score = self._det.update_gray(gray)
            self.last_score = score
            if score < self.threshold:
                self._over_streak = 0
                continue
            self._over_streak += 1
            now = time.monotonic()
            # Fire only on a SUSTAINED loom (confirm_frames consecutive) and outside the cooldown window —
            # a single-frame flow spike or a rapid refire burst must not spam stops (see header comment).
            if self._over_streak < self.confirm_frames or (now - self._last_fire_ts) < self.cooldown_s:
                continue
            detection = now
            self.fires += 1
            self._last_fire_ts = now
            self._over_streak = 0
            self.last_latency_ms = (detection - arrival) * 1000.0   # arrival->detection (worker partial)
            try:
                self.on_loom({"arrival": arrival, "detection": detection, "score": score})
            except Exception:  # noqa: BLE001
                pass
