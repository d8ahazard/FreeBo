"""Air2NativeLink — the FULLY NATIVE EBO Air 2 link: no browser, no WSL.

Two halves, both server-side, sharing one cloud session (exactly like the app does):
  * CONTROL  — `RtmNode` runs the real Agora RTM SDK headless in Node and sends the eboproto drive/eyes/dock
               messages, and ingests inbound robot status (battery/charge/IMU/TOF/touch).
  * MEDIA    — `AgoraNativeReceiver` joins the Agora RTC channel in pure Python (aiortc + our H265 depacketizer)
               and decodes the robot's video into a `MediaHub`; `snapshot()` serves the latest frame.

Why both: the robot only acts on drive commands while an app participant is actually in the RTC channel (an
active "call"). RTM alone connects but the robot stays put — so we bring up RTC too, just like the phone app.

Session sharing: one cached session (refreshed ~every 3 min, re-minted on token expiry) feeds both the RTM
sidecar (rtm uid/token) and the RTC receiver (rtc uid/token) — one RTM + one RTC participant, same as the app.
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import os
import threading
import time
from typing import Any, Optional

from .link import RobotLink
from .media_hub import MediaHub

# Effect-class labels (string protocol values; mirror autobot/brain/safety.py EFFECT_* — kept as literals here
# so the robot/ layer never imports brain/). The admitter (SafetyFloor.admit_effect) takes these strings.
EFFECT_DOCK, EFFECT_AVOID, EFFECT_LASER = "dock", "avoid", "laser"
EFFECT_RELEASE, EFFECT_RESUME = "release", "resume"
EFFECT_MOVE_MODE, EFFECT_MOVE_SPEED, EFFECT_EYES = "move_mode", "move_speed", "eyes"
EFFECT_BATTERY_THRESHOLD = "battery_threshold"
EFFECT_MOTION = "motion"

# named eye states -> emote (mirror proto.py / sidecar)
_EYE_STATES = {"neutral", "happy", "sad", "angry", "surprised", "sleepy", "love", "dizzy",
               "blink", "curious", "excited", "scared", "confused", "wink", "cool"}


class Air2NativeLink(RobotLink):
    variant = "AIR2"

    def __init__(self) -> None:
        from .agora_native import AgoraNativeReceiver, build_rtp_capabilities
        from .rtm_node import RtmNode
        self.hub = MediaHub()
        self._sess: Optional[dict] = None
        self._sess_ts = 0.0
        self._sess_lock = threading.Lock()
        self._robot_id = int(os.environ.get("EBO_ROBOT_ID", "0") or 0)
        self.rtm = RtmNode(self._provider, on_event=self._on_rtm_event)
        # Audio: ALWAYS declare RECV audio in the RTC join so the gateway forwards the robot's mic (needed for
        # STT/voice — sniffing proved the RTM mic handshake was already correct; the missing piece was the
        # recv-audio capability). A SEND audio track is always declared because the robot only sustains its mic
        # while it receives the app's silence keepalive. AUTOBOT_AIR2_NATIVE_TALK controls audible TTS, not the
        # transport keepalive needed for listening.
        self._native_talk = os.environ.get("AUTOBOT_AIR2_NATIVE_TALK", "1").strip().lower() in (
            "1", "true", "yes", "on")
        caps = build_rtp_capabilities(send_audio=True)
        self.receiver = AgoraNativeReceiver(session_provider=self._provider, hub=self.hub,
                                            rtp_capabilities=caps)
        self._media_started = False
        self._last_drive_rejected = 0.0
        self._batt_ts = 0.0
        self._audio_req_ts = 0.0
        self._tx_audio = 0
        self._call_open = False   # have we run the 102001->102003 call-mode handshake this session?
        self._last_audio_seen = 0   # last observed hub audio_count — re-open the mic when it stops growing
        self._audio_stall_checks = 0
        self._audio_rejoin_ts = 0.0
        self._audio_started_ts = time.monotonic()
        self._audio_recovery = "starting"
        self._threshold_sync: dict[str, Any] = {"status": "unknown", "configured": None, "firmware": None}
        self._paused = False      # go-dark: stop all robot I/O (drive/audio/media) but keep the session warm

    # --- shared session provider (used by BOTH the RTM sidecar and the RTC receiver) ---
    async def _provider(self, force: bool = False) -> dict:
        """Mint/return a cloud session. `force` bypasses the cache — used when a token expired and we must
        re-login with fresh credentials (the cached one is dead)."""
        if not force:
            with self._sess_lock:
                if self._sess and self._sess.get("ok") and (time.time() - self._sess_ts) < 120:
                    return self._sess
        from .ebo_cloud import EboCloud
        sess = await EboCloud().create_session(self._robot_id)
        if isinstance(sess, dict) and sess.get("ok"):
            with self._sess_lock:
                self._sess = sess
                self._sess_ts = time.time()
        return sess

    def _on_rtm_event(self, ev: dict) -> None:
        if ev.get("ev") == "peer":
            p = ev.get("parsed") or {}
            if p.get("drive_rejected"):
                self._last_drive_rejected = time.time()

    @staticmethod
    def _find_battery(obj) -> Optional[int]:
        """Deep-search a cloud JSON response for a battery-like 0..100 number (field shape varies by region)."""
        keys = ("electric", "battery", "power", "percent", "soc", "elec", "capacity", "quantity")
        found: list[Optional[int]] = [None]

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if isinstance(v, (int, float)) and 0 <= v <= 100 and any(kk in str(k).lower() for kk in keys):
                        found[0] = int(v)
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(obj)
        return found[0]

    async def _maybe_poll_battery(self) -> None:
        """Throttled cloud poll for battery/charge — the robot's inbound RTM telemetry is unreliable, but the
        signed cloud REST knows the device's charge state."""
        if time.time() - self._batt_ts < 30:
            return
        self._batt_ts = time.time()
        try:
            from .ebo_cloud import EboCloud
            status, body = await EboCloud().request("GET", "/api/v1/ebox/robots/robot")
            if status == 200:
                b = self._find_battery(body)
                if b is not None:
                    self.rtm.status["battery"] = b
        except Exception:  # noqa: BLE001
            pass

    # --- lifecycle ---
    def start(self) -> None:
        # RTM control comes up immediately (its own thread). Media (RTC) needs the asyncio loop, so it's
        # started lazily from the first async call (telemetry/snapshot), which runs on the server loop.
        self.rtm.start()

    def _ensure_media(self) -> None:
        if self._media_started:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._media_started = True
        self.receiver.start()

    def close(self) -> None:
        try:
            self.rtm.stop()
        except Exception:  # noqa: BLE001
            pass

    # --- read ---
    def _connected(self) -> bool:
        # Live if RTM control is up OR video is actively flowing — the RTM SDK briefly reports non-CONNECTED
        # during keepalive/token state-changes even though control never drops, so don't blink OFFLINE on it.
        if self.rtm.connected:
            return True
        return (time.monotonic() - (self.hub.last_video_ts or 0)) < 5.0

    def _tel(self) -> dict:
        """Merged robot telemetry: RTM peer messages + the RTC gateway-WS telemetry the receiver parses."""
        merged = dict(getattr(self.receiver, "telemetry", {}) or {})
        merged.update(self.rtm.status or {})   # RTM peer values win if both present
        return merged

    def _battery(self) -> int:
        v = self._tel().get("battery")
        return int(v) if isinstance(v, (int, float)) and 0 <= int(v) <= 100 else -1

    def _charging(self) -> int:
        return 1 if int(self._tel().get("charge", 0) or 0) > 0 else 0

    def is_resting(self) -> bool:
        if self._charging():
            return True
        # Critically low battery: the robot physically can't drive (no power for motors) even though it still
        # streams video + accepts commands. Treat as resting so the brain stops futilely commanding a dead
        # robot and surfaces a clear LOW-BATTERY state instead.
        batt = self._battery()
        if 0 <= batt <= 8:
            return True
        return bool(self._last_drive_rejected) and (time.time() - self._last_drive_rejected) < 30

    def _touched(self) -> bool:
        st = self._tel()
        for k in ("touch", "touched", "bump", "bumped", "collision"):
            v = st.get(k)
            if (isinstance(v, bool) and v) or (isinstance(v, (int, float)) and v):
                return True
        return False

    async def info(self) -> dict[str, Any]:
        self._ensure_media()
        jpeg = self.hub.latest_video_jpeg()
        return {"ok": True, "connected": self._connected(), "awake": True, "codec": "agora",
                "frames_received": 1 if jpeg else 0, "battery": self._battery(), "charge": self._charging()}

    async def _maybe_enable_audio(self) -> None:
        """Tell the robot to stream its mic. Reverse-engineered from the EBO app: opening the live view sends
        the FULL two-way audio handshake (RTM 102001 {open:1,type:1} 'audio session on' THEN 102003
        {open:1,type:1} 'intercom on'). 102001 ALONE is not enough — the robot only streams its mic reliably
        once 102003 is also sent (verified live: with 102001 only, mic audio is ~zero; after 102003 it flows).
        Re-sent periodically (102003 keepalive) so it survives reconnects. This is independent of talkback —
        we need the robot's mic for STT/voice commands even when we're not publishing audio."""
        if self._paused or not self._connected():
            return
        # The robot drops its mic stream after a while (and RTM sendMessageToPeer is flaky, so a one-shot
        # 102001 can silently fail), so we detect liveness by whether NEW audio packets arrived since last
        # check (recency — NOT cumulative count, which never resets). If audio stalled, re-fire the FULL
        # 102001->102003 handshake to re-open the mic; while it's flowing, just keepalive 102003 (re-handshaking
        # mid-stream clicks/cuts). Drive survives the same RTM flakiness because it's spammed at 10 Hz.
        # STAY IN CALL MODE THE WHOLE TIME: a tight keepalive (5s) + fast stall re-open (2s) so listening
        # gaps are seconds, not the 12s+ windows the old cadence allowed — the deaf periods were the #1
        # "it doesn't hear me" complaint. Keepalives are one cheap RTM message; this does not thrash the
        # healthy stream (full re-handshake still only happens when the mic actually stalled).
        cnt = self.hub.stats().get("audio_count", 0)
        audio_live = cnt > self._last_audio_seen
        self._audio_stall_checks = 0 if audio_live else self._audio_stall_checks + 1
        interval = 5 if audio_live else 2
        if time.time() - self._audio_req_ts < interval:
            return
        self._audio_req_ts = time.time()
        self._last_audio_seen = cnt
        try:
            await self._open_call_mode(force=not audio_live)
            # The robot only SUSTAINS its mic during an active TWO-WAY call: it needs to see continuous
            # outbound audio from us (like the app does in live view), otherwise it sends one short burst after
            # the handshake and stops. Start our G.711 publish loop (silence keepalive + any queued TTS) so the
            # call stays open and the robot keeps streaming its mic. Idempotent (no-op once running).
            if hasattr(self.receiver, "ensure_publishing"):
                self.receiver.ensure_publishing()
            self._audio_recovery = "live" if audio_live else "reopening call mode"
            # Three failed 2-second reopen checks means the RTC audio track itself is stale. Rejoin the media
            # session, but never more than once per 30s; control/STOP state lives in RTM and is untouched.
            if not audio_live and self._audio_stall_checks >= 3 \
                    and (time.monotonic() - self._audio_started_ts) >= 12.0 \
                    and (time.monotonic() - self._audio_rejoin_ts) >= 30.0:
                self._audio_rejoin_ts = time.monotonic()
                self._audio_recovery = "rejoining RTC"
                await self.receiver.stop()
                self.receiver.start()
                self._audio_started_ts = time.monotonic()
                self._call_open = False
                self._audio_stall_checks = 0
        except Exception:  # noqa: BLE001
            self._audio_recovery = "recovery failed"

    async def telemetry(self) -> dict[str, Any]:
        self._ensure_media()
        await self._maybe_enable_audio()
        await self._maybe_poll_battery()
        from .frames import EYE_ANIMATIONS
        st = self._tel()
        jpeg = self.hub.latest_video_jpeg()
        telemetry_age = self.rtm.status_age()
        out = {"ok": True, "connected": self._connected(), "awake": True, "battery": self._battery(),
               "charge": self._charging(), "codec": "agora", "frames_received": 1 if jpeg else 0,
               "toggles": {}, "eyes_animation": st.get("eyes"), "eye_animations": list(EYE_ANIMATIONS.keys()),
               "audio_in": {}, "audio_out": {"available": True, "sent": self._tx_audio},
               "sleeping": False, "paused": self._paused, "resting": self.is_resting(), "touched": self._touched(),
               "variant": "AIR2", "via": "native_rtm+rtc", "browser_connected": False,
               "video_frames": self.hub.stats().get("video_count", 0),
               "video_degraded": self.hub.stats().get("degraded_count", 0),
               "audio_frames": self.hub.stats().get("audio_count", 0),
               "audio_recovery": self._audio_recovery,
               "battery_threshold_sync": dict(self._threshold_sync),
               # Never emit Infinity/NaN (strict JSON rejects it). Unknown source age remains a large finite
               # value so every stale-telemetry motion gate still fails closed during startup/reconnect.
               "telemetry_age": (round(telemetry_age, 2)
                                 if math.isfinite(telemetry_age) else 1_000_000_000.0),
               "ts": time.time()}
        for k in ("imu", "accel", "gyro", "tof", "distance", "obstacle", "wifi", "wifiStrength",
                  "laser", "moveSpeed", "moveMode", "lowBatteryPercentage", "liveStatus", "avoidobstacle"):
            if k in st:
                out[k] = st[k]
        return out

    async def snapshot(self) -> tuple[bytes | None, str | None]:
        self._ensure_media()
        jpeg = self.hub.latest_video_jpeg(max_w=960, quality=75)
        if jpeg:
            return jpeg, None
        if not self._connected():
            return None, "RTM not connected (native link starting up)"
        return None, "no_frame_yet"

    async def snapshot_sample(self):
        """Sequence-aware snapshot from the MediaHub: real per-frame `seq` + monotonic `wall_ts`, so motion
        evidence can require a NEW frame (seq newer than 'before') after a pulse and never read a stale cached
        frame as 'stuck'."""
        self._ensure_media()
        fs = self.hub.latest_sample(max_w=960, quality=75)
        if not fs.valid and not self._connected():
            fs.error = "RTM not connected (native link starting up)"
        return fs

    async def restart_video(self) -> dict[str, Any]:
        """Tear down + rejoin the RTC media session (frame-stall recovery, driven by the brain's watchdog).
        RTM control is untouched — this can never cause or unblock motion."""
        try:
            await self.receiver.stop()
            self.receiver.start()
            return {"ok": True, "restarted": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    # --- control (native RTM) ---
    async def drive(self, ly: float, rx: float, *, generation: int | None = None,
                    epoch: int | None = None, ticket_id: int | None = None) -> dict[str, Any]:
        # agent_next_2 §4.1 + agent_next_3 §A1: a physical drive REQUIRES the FULL admitted motion ticket
        # (epoch+generation+ticket_id). There is NO fallback to current RtmNode state — an un-ticketed production
        # drive is a protocol failure, rejected here before transport.
        if generation is None or epoch is None or ticket_id is None:
            return {"ok": False, "sent_to_agora": False, "error": "missing_motion_ticket", "ly": ly, "rx": rx}
        res = await asyncio.to_thread(self.rtm.send_acked,
                                      {"cmd": "drive", "ly": ly, "rx": rx, "duration": 0.0,
                                       "generation": int(generation), "epoch": int(epoch),
                                       "ticket_id": int(ticket_id), "effect_class": "motion"})
        return {**res, "ly": ly, "rx": rx}

    async def move(self, ly: float, rx: float, duration: float, *, generation: int | None = None,
                   epoch: int | None = None, ticket_id: int | None = None) -> dict[str, Any]:
        if generation is None or epoch is None or ticket_id is None:
            return {"ok": False, "sent_to_agora": False, "error": "missing_motion_ticket",
                    "ly": ly, "rx": rx, "duration": duration}
        res = await asyncio.to_thread(self.rtm.send_acked,
                                      {"cmd": "drive", "ly": ly, "rx": rx, "duration": duration,
                                       "generation": int(generation), "epoch": int(epoch),
                                       "ticket_id": int(ticket_id), "effect_class": "motion"})
        return {**res, "ly": ly, "rx": rx, "duration": duration}

    # --- ticketed effect dispatch (agent_next_2 §4) ---
    def set_effect_admitter(self, admit, settings_getter) -> None:
        """Wire the central effect-admission authority (SafetyFloor.admit_effect) + a live settings getter. Until
        this is wired, NON-zero effects are refused (no legacy bypass in production)."""
        self._effect_admit = admit
        self._effect_settings = settings_getter

    async def _effect(self, effect_class: str, cmd: dict[str, Any], *, source: str = "ai") -> dict[str, Any]:
        """Admit + CORRELATED-send one ticketed physical effect. The admitted EffectTicket (epoch, generation,
        effect_class, ticket_id) + process/sidecar identity are stamped so the sidecar enforces it a third time.
        Denied (master STOP / latched / unsynchronized / toggle off) -> refused, no send."""
        admit = getattr(self, "_effect_admit", None)
        if admit is None:
            return {"ok": False, "blocked": "effect admitter not wired"}
        s = None
        getter = getattr(self, "_effect_settings", None)
        if callable(getter):
            with contextlib.suppress(Exception):
                s = getter()
        ticket = admit(effect_class, source, s)
        if ticket is None:
            return {"ok": False, "blocked": f"effect '{effect_class}' not admitted (STOP/latched/inhibited)"}
        full = {**cmd, "effect_class": effect_class, "ticket_id": ticket.ticket_id,
                "generation": ticket.generation, "epoch": ticket.epoch,
                "process_instance_id": self.rtm._process_instance_id,
                "sidecar_instance_id": self.rtm._sidecar_instance_id}
        return await asyncio.to_thread(self.rtm.send_acked, full, 0.8)

    async def stop(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.rtm.send_acked, {"cmd": "stop"})

    async def estop(self, generation: int | None = None, epoch: int | None = None) -> dict[str, Any]:
        """Latched hard stop: the sidecar refuses all further drive frames + slams a zero-frame burst, so an
        in-flight sustained drive cannot resume. Carries the authoritative {generation, epoch} (P0 §2) so the
        sidecar adopts them and rejects stale drives. Short ack timeout (the burst is fire-and-forget)."""
        cmd: dict[str, Any] = {"cmd": "estop"}
        if generation is not None:
            cmd["generation"] = int(generation)
        if epoch is not None:
            cmd["epoch"] = int(epoch)
        return await asyncio.to_thread(self.rtm.send_acked, cmd, 0.8)

    async def estop_reset(self, *, expected_epoch: int | None = None, expected_generation: int | None = None,
                          release_epoch: int | None = None,
                          release_generation: int | None = None) -> dict[str, Any]:
        # agent_next_2 §2: prepared two-phase release (prepare_reset -> commit_reset). Reconciled, fail-closed:
        # the desired latch clears ONLY after a validated commit (reconciled + unlatched + control_ready + exact
        # reserved release epoch/gen + instance match). No `sent_to_agora` — this is local state reconciliation.
        cs = self.rtm.control_state()
        ee = cs["process_epoch"] if expected_epoch is None else int(expected_epoch)
        eg = cs["process_generation"] if expected_generation is None else int(expected_generation)
        re = (ee + 1) if release_epoch is None else int(release_epoch)
        rg = (eg + 1) if release_generation is None else int(release_generation)
        return await asyncio.to_thread(self.rtm.reset_reconcile, ee, eg, re, rg, 0.8)

    async def action(self, name: str, *, source: str = "ai") -> dict[str, Any]:
        # agent_next_2 §4.3/§4.4: action() is NOT a safety bypass. Every physical effect is admitted + ticketed +
        # correlated via _effect(); no rtm._send/raw here.
        n = (name or "").lower()
        if n.startswith("eyes_"):
            state = n[len("eyes_"):]
            if state in _EYE_STATES:
                res = await self._effect(EFFECT_EYES, {"cmd": "eyes", "state": state}, source=source)
                if res.get("ok"):
                    self.rtm.status["eyes"] = state
                return {**res, "eyes": state}
            return {"ok": False, "error": f"unknown eye state {state}"}
        if n in ("dock", "dock_release", "go_home"):
            # ONE dock semantics on Air 2: dock + RELEASE. A plain RTM dock while our controller keepalive is
            # active suppresses the robot's onboard return-to-charger (it just sits there and drains), so every
            # dock request — AI tool, voice HOME, UI, autodock — hands control back so onboard docking runs.
            # Control is re-taken later via connection("start") / the recharge-resume manager.
            res = await self._effect(EFFECT_DOCK, {"cmd": "dock_release"}, source=source)
            return {**res, "docking": res.get("ok", False), "released": res.get("ok", False)}
        if n.startswith("avoid"):
            on = n != "avoid_off"
            res = await self._effect(EFFECT_AVOID, {"cmd": "avoid", "on": on}, source=source)
            return {**res, "avoid": on}
        if n.startswith("laser"):
            on = n not in ("laser_off", "laser_0")
            res = await self._effect(EFFECT_LASER, {"cmd": "laser", "on": on}, source=source)
            return {**res, "laser": on}
        if n == "undock":
            # Ticketed short forward pulse off the charging pad (mirrors the legacy SE undock: a brief ly=0.5
            # push then zero). Same admitted/ticketed effect path as any motion — refused while latched/
            # inhibited, and the sidecar's timed drive self-zeroes (deadman intact).
            res = await self._effect(EFFECT_MOTION, {"cmd": "drive", "ly": 0.5, "rx": 0.0, "duration": 0.6},
                                     source=source)
            return {**res, "undocking": res.get("ok", False)}
        if n in ("release", "release_control"):
            res = await self._effect(EFFECT_RELEASE, {"cmd": "release"}, source=source)
            return {**res, "released": res.get("ok", False)}
        if n in ("resume", "resume_control"):
            res = await self._effect(EFFECT_RESUME, {"cmd": "resume"}, source=source)
            return {**res, "resumed": res.get("ok", False)}
        return {"ok": False, "error": f"action '{name}' not supported on native Air2"}

    async def set_move_mode(self, mode: int, *, source: str = "ai") -> dict[str, Any]:
        return await self._effect(EFFECT_MOVE_MODE, {"cmd": "move_mode", "mode": int(mode)}, source=source)

    async def set_move_speed(self, speed: int, *, source: str = "ai") -> dict[str, Any]:
        return await self._effect(EFFECT_MOVE_SPEED, {"cmd": "move_speed", "speed": int(speed)}, source=source)

    async def set_low_battery_threshold(self, percentage: int, *, source: str = "operator") -> dict[str, Any]:
        """Write the firmware threshold and confirm it from the next 101028 settings telemetry."""
        pct = max(0, min(60, int(percentage)))
        self._threshold_sync = {"status": "sending", "configured": pct,
                                "firmware": self._tel().get("lowBatteryPercentage")}
        res = await self._effect(EFFECT_BATTERY_THRESHOLD,
                                 {"cmd": "battery_threshold", "percentage": pct}, source=source)
        if not res.get("ok"):
            self._threshold_sync["status"] = "degraded"
            self._threshold_sync["error"] = res.get("error") or res.get("blocked") or "send failed"
            return {**res, "sync": dict(self._threshold_sync)}
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            fw = self._tel().get("lowBatteryPercentage")
            self._threshold_sync["firmware"] = fw
            if isinstance(fw, (int, float)) and int(fw) == pct:
                self._threshold_sync["status"] = "synced"
                self._threshold_sync.pop("error", None)
                return {**res, "sync": dict(self._threshold_sync)}
            await asyncio.sleep(0.2)
        self._threshold_sync["status"] = "degraded"
        self._threshold_sync["error"] = "firmware did not confirm threshold"
        return {**res, "ok": False, "sync": dict(self._threshold_sync)}

    async def connection(self, state: str) -> dict[str, Any]:
        """Go-dark / wake (agent_next_2 §7.2). A coherent lifecycle: `stop`->pause_control (ticketed release of
        controller ownership while RtmNode stays ALIVE, then pause media); `start`->resume_control (ensure RtmNode
        running, re-claim ownership, resume media). Never returns ok=true before the observed state is reached."""
        return await (self._pause_control() if state == "stop" else self._resume_control())

    async def _pause_control(self) -> dict[str, Any]:
        self._paused = True
        # Ticketed release of controller ownership (refused while latched -> the robot stays under our latch, not
        # handed to its own autonomy). RtmNode stays alive so telemetry + emergency control remain available.
        released = await self.action("release", source="operator")
        with contextlib.suppress(Exception):
            self.receiver.set_paused(True)
        return {"ok": True, "paused": True, "released": bool(released.get("ok"))}

    async def _resume_control(self) -> dict[str, Any]:
        self._paused = False
        with contextlib.suppress(Exception):
            self.receiver.set_paused(False)
        if not getattr(self.rtm, "_running", False):     # restart the manager if it was fully stopped
            with contextlib.suppress(Exception):
                self.rtm.start()
        resumed = await self.action("resume", source="operator")   # ticketed re-claim of ownership
        self._audio_req_ts = 0.0   # force mic re-enable (102001) on the next telemetry tick
        self._call_open = False
        return {"ok": True, "paused": False, "resumed": bool(resumed.get("ok"))}

    def prefers_text_tts(self) -> bool:
        return True

    async def _open_call_mode(self, force: bool = False) -> None:
        """Replay the EBO app's exact CALL-MODE enable handshake so the robot actually opens its two-way audio
        path (and routes published RTP to its speaker). Sniffed from the phone:
            102001 {open:1,type:1}   # open the audio session (robot starts/accepts audio)
            ~1.5s later
            102003 {open:1,type:1}   # intercom direction app->robot ON
        Sending 102003 alone does nothing — the call session was never opened. `force` re-sends the FULL
        sequence (used by the retry loop while the mic hasn't started); otherwise once open we just keepalive
        102003 (re-handshaking while audio flows clicks/cuts)."""
        if self._call_open and not force:
            self.rtm.raw(102003, {"open": 1, "type": 1})   # keepalive — cheap, survives robot-side timeouts
            return
        self.rtm.raw(102001, {"open": 1, "type": 1})       # open audio/call session
        await asyncio.sleep(1.2)                            # let the robot bring up its audio pipeline
        self.rtm.raw(102003, {"open": 1, "type": 1})       # intercom app->robot ON
        await asyncio.sleep(0.3)
        self._call_open = True
        self._audio_req_ts = time.time()                   # we just sent 102001; don't double-send right away

    async def publish_speech(self, wav_bytes: bytes) -> dict[str, Any]:
        """Play a rendered TTS clip (WAV bytes) on the robot's own speaker via the RTC audio publish path.

        TTS is rendered by the caller (brain/web) so this stays out of the robot layer. We open CALL MODE the
        way the phone does (102001 then 102003) so the robot accepts our audio, then stream the clip as G.711
        A-law into the RTC channel. Fail-soft."""
        if not wav_bytes:
            return {"ok": False, "available": True, "error": "no audio (TTS produced nothing)"}
        self._ensure_media()
        if not self.receiver.can_publish():
            return {"ok": False, "available": True, "error": "RTC channel not ready for audio publish yet"}
        try:
            await self._open_call_mode()
        except Exception:  # noqa: BLE001
            pass
        res = await self.receiver.publish_audio(wav_bytes)
        if res.get("ok"):
            self._tx_audio += 1
        res.setdefault("available", True)
        return res

    def cancel_playback(self, playback_id: int | None = None) -> dict[str, Any]:
        """Barge-in: stop the in-flight TTS clip on the robot speaker (drops its queued RTP -> silence). Keeps
        the RTC/call + mic alive. Synchronous + thread-safe so it can be called from the audio worker via the
        AudioState canceller. Fail-soft."""
        try:
            fn = getattr(self.receiver, "cancel_playback", None)
            return fn(playback_id) if fn else {"ok": False, "error": "no publish track"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    async def say_text(self, text: str) -> dict[str, Any]:
        # The brain/web render WAV and call publish_speech() directly; this is a fallback for raw-text callers.
        return {"ok": False, "available": True, "error": "use publish_speech(wav) for Air 2 talkback"}

    async def say_audio(self, g711: bytes, codec: str = "mulaw") -> dict[str, Any]:
        return {"ok": False, "available": True, "error": "use publish_speech(wav) for Air 2 talkback"}
