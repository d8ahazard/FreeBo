"""The agent: an event-driven, streaming brain (perceive continuously -> think on events -> act -> observe).

Instead of a rigid tick loop, the brain keeps a live PerceptionBuffer (latest frame, caption, telemetry,
recent speech) refreshed by background tasks, and a priority event queue. A Reasoner consumes events:
speech preempts idle wandering so it answers you immediately; motion is non-blocking so it can keep moving
while it thinks; a background captioner decouples vision latency from decisions. Every reaction also drives
an eye expression. It is provider-agnostic and fail-safe: any error stops the robot, never turns into motion.

The AI reaches the robot only through the shared RobotLink and the safety floor; capabilities are composed
from the skill registry and gated by per-capability user toggles (think/motion/video/audio-in/audio-out).
See docs/AI_BRAIN.md.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import os
import time
from collections import deque
from dataclasses import dataclass, field as dfield
from typing import Awaitable, Callable, Optional

from ..config import Settings
from ..robot.link import RobotLink
from . import commands, motion_model, navigator, personality, visual_motion
from .action_executor import ActionExecutor, State, back_up_sequence
from .behavior import BehaviorController
from .curiosity import Curiosity
from .identity import Identity
from .memory import Memory
from .metrics import Metrics
from .omni_client import OmniClient, OmniError, omni_enabled
from .perception import Observation, perceive
from .tasks import TaskStore
from .vlm_client import (VlmClient, VlmError, brain_mode, hybrid_enabled, vlm_enabled,
                         vlm_perception_enabled)
from .providers import OpenAICompatibleClient, ProviderError
from .safety import SafetyFloor
from .skills import SkillContext, SkillRegistry, build_default_skills

EmitFn = Callable[[dict], Awaitable[None]]

class ReasonCancelled(Exception):
    """Raised at a reason-cycle side-effect boundary when the cycle is stale (a master STOP bumped the reason
    generation / inhibited Think) so the cycle unwinds with NO further side effects (P0 §4)."""


MAX_TOOL_ROUNDS = 3      # model<->tool rounds allowed within a single reason cycle
HEARD_TTL = 15.0         # ignore heard speech older than this (s)
CONVERSATION_TTL = float(os.environ.get("AUTOBOT_CONVERSATION_TTL", "45"))
CAPTION_PERIOD = float(os.environ.get("AUTOBOT_CAPTION_SECONDS", "2.0"))  # background scene perception cadence (s)
PERCEIVE_PERIOD = 1.0    # how often the perceiver refreshes telemetry + frame (s)
# Video-stall watchdog: if the frame sequence hasn't changed for this long while awake with video wanted,
# ask the link to bounce its media path (RTC rejoin). Backstop for the receiver's own rejoin logic — this is
# what turns the "intermittent RTC stall, recovered by restart" defect into an automatic recovery. 0 disables.
VIDEO_STALL_RESTART_S = float(os.environ.get("AUTOBOT_VIDEO_STALL_RESTART_S", "20"))
VIDEO_BOUNCE_COOLDOWN_S = 30.0   # min seconds between bounce attempts (don't thrash a slow rejoin)
EYE_COOLDOWN = 1.2       # min seconds between reflex eye changes (anti-spam)
# Non-LLM safety reflex: if the IR/ToF sensor reports an obstacle closer than this (cm), stop immediately
# (between cortex decisions) and arm a "turn" hint for the next decision. 0 disables. See docs/AI_BRAIN.md.
REFLEX_STOP_CM = float(os.environ.get("AUTOBOT_REFLEX_STOP_CM", "18"))
REFLEX_PERIOD = 0.4      # how often the reflex checks the latest cached telemetry (s)
# Hybrid roam: run the deterministic navigator for motion on most ticks; let the cortex (LLM) take every Nth
# roam tick for cognition/narration/memory. Keeps wandering fast+robust without starving higher reasoning.
CORTEX_EVERY = 4
# Look-before-leap: a forward step needs a scene description younger than this (s). Staler than that (VLM
# slow/down, BADFRAME streak) the navigator only rotates — turning is how it re-acquires vision. Sized to
# sit ABOVE the eyes' real end-to-end cadence (measured /vlm/perceive p95 ~13s on the deployment box) —
# tighter than the eyes can deliver would refuse forward forever and the robot would just spin.
NAV_FRESH_CAPTION_S = float(os.environ.get("AUTOBOT_NAV_FRESH_CAPTION_S", "15"))
# Cortex-set vision focus ("look for the cat") expires after this unless refreshed.
VISION_FOCUS_TTL_S = 240.0

# Event priorities (lower = handled first). Commands + speech + manual preempt autonomous wandering.
_PRIORITY = {"command": 0, "speech": 0, "manual": 0, "state": 1, "touch": 1, "idle": 2}


def _link_transport_ok(tr) -> bool:
    """Did a link-level E-STOP actually DISPATCH at the transport layer? Honest reading of a link result —
    prefers the sidecar's explicit `initial_zero_sdk_send_succeeded`, then `sent_to_agora`, never a bare `ok`
    that might only mean 'local state asserted' (P0-R4 amendment A)."""
    if not isinstance(tr, dict):
        return False
    if tr.get("initial_zero_sdk_send_succeeded") is not None:
        return bool(tr["initial_zero_sdk_send_succeeded"])
    if tr.get("sent_to_agora") is not None:
        return bool(tr["sent_to_agora"])
    return bool(tr.get("ok"))

VISION_PROMPT = (
    "You are the eyes of a small two-wheeled roaming robot. In 1-3 concise sentences, describe this camera "
    "frame for navigation: where the open floor/clear paths are (left/center/right), obstacles or walls and "
    "roughly how close they are, any doorways or openings, people (and what they're doing), and notable "
    "objects. Be spatial and specific. Do not give advice — just describe what is visible.")


@dataclass(order=True)
class _Ev:
    priority: int
    seq: int
    kind: str = dfield(compare=False)
    data: dict = dfield(compare=False, default_factory=dict)


class PerceptionBuffer:
    """Continuously-updated snapshot of what the robot perceives, shared between the background sensors and
    the reasoner so a decision never has to block on a fresh perceive/caption."""

    def __init__(self):
        self.obs: Observation | None = None
        self.caption: str = ""
        self.caption_ts: float = 0.0
        self.frame_ts: float = 0.0
        self.telemetry: dict = {}
        self.transcripts: deque = deque(maxlen=8)


class AgentBrain:
    def __init__(self, settings: Settings, emit: EmitFn, link: RobotLink,
                 memory: Memory, identity: Identity):
        self.settings = settings
        self.emit = emit
        self.link = link
        self.memory = memory
        self.identity = identity
        self.safety = SafetyFloor()
        # Curiosity: tracks scene novelty + action repetition so the brain doesn't loop the same spot/move.
        self.curiosity = Curiosity()
        # Behavior: decides whether to roam at all (observe by default; roam only for a reason).
        self.behavior = BehaviorController()
        # Persistent scheduled tasks/reminders; the scheduler loop fires due ones as high-priority directives.
        self.tasks = TaskStore()
        # Movement calibration profile (controlled step/turn sizes); None until calibrated.
        from . import motion_profile as _mp
        self._mp = _mp
        self.motion_profile = _mp.load()
        self._motion_state: str | None = None      # last classified outcome (for status/UI)
        self._motion_reaction: str | None = None    # last move's evidence verdict ('stuck'/'blocked') to react to
        self.skills = build_default_skills()
        self.ctx = SkillContext(link=link, settings=settings, safety=self.safety,
                                memory=memory, identity=identity, emit=emit)
        # Voice skill -> event queue: heard speech preempts idle wandering.
        self.ctx.on_speech = lambda text, speaker="voice": self.feed_speech(text, speaker, addressed=False)
        # Skills (e.g. recognition seeing a known face) can nudge the reasoner to act now.
        self.ctx.wake = self.wake
        self.ctx.tasks = self.tasks
        self.ctx.motion_profile = self.motion_profile
        self.ctx.behavior = self.behavior
        # VSLAM pose source — wired by the web server to SLAM.map_data when available. Powers spatial coverage
        # (curiosity) + place tagging/navigation; None => no spatial awareness (the brain still runs fine).
        self.pose_provider: Callable[[], dict] | None = None
        self.ctx.pose_provider = lambda: (self.pose_provider() if self.pose_provider else None)
        self.registry = SkillRegistry(self.skills, self.ctx)
        self.history: list[dict] = []
        self.status = "idle"           # idle | thinking | acting | error | paused | resting
        self.last_error: str | None = None
        self.last_tick_ts: float = 0.0
        self.last_observation: Observation | None = None
        self.buffer = PerceptionBuffer()
        self._running = False
        self._tasks: list[asyncio.Task] = []
        self._reason_lock = asyncio.Lock()
        self._events: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._seq = itertools.count()
        self._speech_pending = asyncio.Event()
        self._last_eye = ("", 0.0)
        self._prev_state: tuple = ()
        self._was_touched = False
        self._idle_pending = False   # coalesce idle triggers so a slow reasoner can't accumulate a backlog
        self._stopped = False        # master STOP parked state: reasoner/idle loops no-op until RESUME (P0-R4.2)
        self._reason_gen = 0          # reason generation: bumped on master STOP to invalidate in-flight cycles (P0-R4.6)
        # agent_next_2 §6.1: ALL active reason invocations (lock owner + any waiters), so a master STOP cancels
        # every stale cycle — a waiter can never hide the provider-blocked lock owner. A single pointer could.
        self._reason_tasks: set = set()
        self._reflex_active = False  # ToF reflex currently engaged (obstacle very close) — anti-spam latch
        self._reflex_blocked = False  # arm a one-shot "turn, don't go forward" hint for the next cortex decision
        # Deterministic navigator (midbrain) state: roam-tick counter + anti-spin memory.
        self._nav_cycle = 0
        self._nav_last_dir = "right"
        self._nav_backed_up = False
        # Re-look latch: set when a move confirms stuck/blocked. Forward is refused until a caption CAPTURED
        # AFTER this moment exists — a wall hit forces back-up -> turn -> fresh look, not another blind push.
        self._relook_after_ts = 0.0
        # Cortex-steered vision focus: forwarded to the VLM eyes with each perceive ("look for the cat").
        self._vision_focus = ""
        self._vision_focus_until = 0.0
        # Last depth-measured clearance (navigator.Clearance) + when it was measured. Fetched fresh right
        # before each navigation decision; cached so think-while-rolling can reuse a recent measurement.
        self._depth_clear: navigator.Clearance | None = None
        self._depth_clear_ts = 0.0
        self._proprio_jpeg: bytes | None = None   # last frame, for the camera-based "am I moving" proprioception
        # Honest video freshness (fixes the frozen-feed defect from the R4.0 live session): `frame_ts` only
        # advances when the frame SEQUENCE changes — a stalled RTC track re-serving the same cached JPEG must
        # read as stale video (which blocks motion), never as fresh. Seq resets (receiver rejoin) also count
        # as change. `_frame_seq_change_ts` feeds the stall watchdog that bounces the media path.
        self._last_frame_seq: int | None = None
        self._frame_seq_change_ts: float = 0.0
        self._video_bounce_ts: float = 0.0
        # Dock mode: control was RELEASED to the robot's onboard return-to-charger (go_home / autodock / voice
        # HOME). AI motion is blocked so the brain can't re-grab control mid-docking and abort it; cleared by
        # the recharge-resume manager or a manual takeover. In-memory only (a restart re-triggers autodock).
        self.dock_mode = False
        self.dock_mode_since = 0.0   # monotonic; lets the autodock manager spot a wedged/abandoned dock park
        self.dock_override_until = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_spoken = ""       # last line we said aloud (for the SPEAK_UP "say that again" command)
        self._conversation_until = 0.0  # follow-up turns may omit the wake name while this window is active
        # Personality event barks (bump/stuck/undock/low_battery): deterministic one-liners spoken without an
        # LLM round-trip, rate-limited so a wall-grinding session doesn't chain-swear. Same _speak path as
        # everything else -> talk toggle + quiet gating still apply.
        self._barker = personality.Barker()
        # Per-phase latency metrics (perceive/provider/tool/reason/...). See docs/MATURITY.md §2.
        self.metrics = Metrics()
        # Single authoritative motion path: every AI drive goes through the ActionExecutor, which authorizes
        # via the safety floor, issues one pulse, and confirms with SEQUENCE-AWARE camera evidence (no fresh
        # frame => UNKNOWN, never a false 'stuck'). Replaces the old dual confirm (locomotion immediate +
        # MotionConfirmer next-cycle). See autobot/brain/action_executor.py.
        self.executor = ActionExecutor(link, self.safety, emit=emit, metrics=self.metrics)
        self.executor.motion_guard = lambda source: (
            "docking (control released to robot)" if self.dock_mode
            and time.monotonic() >= self.dock_override_until else "")
        self.ctx.executor = self.executor
        self.ctx.emergency_stop = self.emergency_stop   # the STOP tool routes through the unified stop path
        self.ctx.enter_dock_mode = self.enter_dock_mode  # the dock tool parks AI motion for onboard docking
        self.ctx.exit_dock_mode = self.exit_dock_mode
        # `undock` tool -> command-driven charger breakout (refuses when battery is low; see _break_from_dock)
        self.ctx.break_from_dock = lambda reason: self._break_from_dock(self.settings.snapshot(), reason)
        self.ctx.set_vision_focus = self.set_vision_focus  # cortex steers what the VLM eyes look for
        # Unified speech/playback path (sanitize + AudioState text + playback id + idempotent canceller),
        # shared by reflex speech (_speak) and the cortex `say` tool (CoreSkill._say). See speech.py.
        from .speech import SpeechService
        self.speech = SpeechService(link, settings, emit)
        self.ctx.speech = self.speech
        # Hybrid 'eyes' (VLM service) health: None=unknown, True=reachable, False=down (cortex falls back to
        # seeing the camera directly). Tracked from perceive outcomes + an explicit cold-start probe.
        self._vlm_ok: bool | None = None
        self._vlm_warned = False

    # --- hybrid vision ---
    def _hybrid(self, s: Settings) -> bool:
        return bool(s.ai_vision_model and s.ai_vision_model != s.ai_model)

    async def _caption(self, obs: Observation, s: Settings) -> str:
        url = obs.image_data_url()
        if not url:
            return ""
        vp = OpenAICompatibleClient(s.ai_base_url, s.ai_api_key, s.ai_vision_model, timeout=45.0)
        msg = [{"role": "user", "content": [
            {"type": "text", "text": VISION_PROMPT},
            {"type": "image_url", "image_url": {"url": url}},
        ]}]
        try:
            with self.metrics.timer("caption"):
                res = await vp.chat(msg, temperature=0.2)
            return (res.content or "").strip()
        except ProviderError as e:
            return f"(vision unavailable: {e})"

    async def _vlm_perceive(self, obs: Observation, s: Settings) -> str:
        """Hybrid brain: ask the VLM service (the robot's eyes) for a concise scene description that the
        tool-calling cortex reads. The VLM never decides a move here. Fail-soft -> empty string. Tracks the
        service's health so the cortex can fall back to seeing the camera directly when it's down."""
        if not obs.jpeg:
            return ""
        client = VlmClient()
        frames = [base64.b64encode(obs.jpeg).decode()]
        try:
            with self.metrics.timer("vlm_perceive"):
                res = await client.perceive(frames_b64=frames, robot_name=s.robot_name, persona=s.persona,
                                            focus=self.vision_focus())
            await self._record_vlm_health(True)
            return (res.get("text") or "").strip()
        except VlmError:
            await self._record_vlm_health(False)
            return ""

    # --- cortex-steered vision focus ---
    def vision_focus(self) -> str:
        """The active focus hint for the eyes, or '' when unset/expired."""
        if self._vision_focus and time.time() < self._vision_focus_until:
            return self._vision_focus
        return ""

    def set_vision_focus(self, text: str, ttl_s: float = VISION_FOCUS_TTL_S) -> None:
        """Point the eyes at something ('the cat', 'a doorway'). Bounded + TTL'd so a stale goal can't steer
        perception forever. Empty text clears it."""
        text = (text or "").strip()[:120]
        self._vision_focus = text
        self._vision_focus_until = (time.time() + max(10.0, ttl_s)) if text else 0.0

    # --- hybrid 'eyes' health + fail-soft fallback (docs/MATURITY.md §1) ---
    async def _record_vlm_health(self, ok: bool) -> None:
        """Update the cached VLM-eyes health and announce transitions once (so the log doesn't spam)."""
        prev = self._vlm_ok
        self._vlm_ok = ok
        if ok and prev is False:
            self._vlm_warned = False
            await self.emit({"type": "thought",
                             "text": "(eyes: VLM service back online — hybrid perception restored)",
                             "ts": time.time()})
        elif (not ok) and not self._vlm_warned:
            self._vlm_warned = True
            await self.emit({"type": "thought",
                             "text": "(eyes: VLM service unreachable — cortex is using the camera directly)",
                             "ts": time.time()})

    async def _vlm_health(self, s: Settings) -> bool:
        """Explicit /health probe of the hybrid VLM eyes (used at cold start). False when not in hybrid."""
        if not hybrid_enabled(s):
            return False
        ok = await VlmClient().healthy()
        await self._record_vlm_health(ok)
        return ok

    def _vlm_perception_active(self, s: Settings) -> bool:
        """Hybrid eyes are the perception tier AND reachable. When the service is down (_vlm_ok is False) we
        fall back to single-model perception so the cortex isn't blind. Unknown (None) is treated as active;
        a cold-start probe / the next perceive corrects it."""
        return vlm_perception_enabled(s) and self._vlm_ok is not False

    # --- event posting / external inputs ---
    def _post(self, kind: str, data: dict | None = None) -> None:
        try:
            self._events.put_nowait(_Ev(_PRIORITY.get(kind, 2), next(self._seq), kind, data or {}))
        except Exception:  # noqa: BLE001
            pass

    def wake(self) -> None:
        """Nudge the reasoner to act now (an idle trigger). Kept for back-compat with callers."""
        self._post("idle")

    def reload_motion_profile(self) -> None:
        """Re-read data/motion_profile.json after a calibration run, and share it with the skills."""
        self.motion_profile = self._mp.load()
        self.ctx.motion_profile = self.motion_profile

    def _calib_drive(self, action: str) -> tuple[float, float, float] | None:
        """A drive vector for a coarse action, sized from the calibration profile when available, else from the
        hard-coded motion-model seed values (deadband-safe per-variant defaults). The ActionExecutor re-clamps
        through the safety floor and confirms the move; raw magnitudes here are intent, not trusted truth."""
        p = self.motion_profile
        if p is not None:
            fwd_speed, fwd_dur = p.forward_speed, p.forward_duration
            turn_rx, turn_dur = p.turn_rx, p.turn_duration
        else:
            m = motion_model.for_variant(getattr(self.settings.snapshot(), "robot_variant", "AIR2"))
            fwd_speed = max(m.forward_deadband + 0.05, m.forward_unit_speed)
            fwd_dur = m.forward_unit_duration
            turn_rx = max(m.turn_deadband + 0.02, m.turn_unit_rx)
            turn_dur = m.turn_unit_duration
        if action == "forward":
            return (fwd_speed, 0.0, fwd_dur)
        if action in ("back", "backward"):
            return (-fwd_speed, 0.0, min(fwd_dur, 0.8))
        if action == "left":
            return (0.0, -turn_rx, turn_dur)
        if action == "right":
            return (0.0, turn_rx, turn_dur)
        return None

    def feed_task(self, text: str) -> None:
        """A scheduled task fired: inject its text as a high-priority directive so the robot acts on it
        through the normal reasoning+safety path (addressed=True bypasses the name gate)."""
        self.feed_speech(text, speaker="your schedule", addressed=True)

    def feed_speech(self, text: str, speaker: str = "someone", addressed: bool = False) -> None:
        """Inject heard/typed speech as a high-priority event so the robot answers promptly (preempting any
        idle wandering). Respects the audio-in toggle for spoken (non-addressed) input."""
        text = (text or "").strip()
        if not text:
            return
        s_now = self.settings.snapshot()
        if s_now.asleep:
            return   # go-dark: ignore all heard/typed speech until woken
        # agent_next_2 §6.5: MIC (non-addressed) input requires LIVE Listen permission before it mutates any
        # behavior/heard/transcript/queue state. The ONLY exception is a recognized critical STOP keyword (the
        # safety detector), which still latches even with Listen off. Typed/addressed operator input is exempt
        # (it is not mic listening).
        if not addressed:
            from . import audio_state
            if audio_state.is_speaking():
                return   # echo gate: don't react to our own TTS bleeding into the mic
            if not self.safety.check_listen(s_now).effective_enabled:
                if commands.match_spoken(text, s_now.robot_name) == "STOP" \
                        and self._loop is not None:
                    with contextlib.suppress(Exception):
                        asyncio.run_coroutine_threadsafe(
                            self.emergency_stop("voice STOP", cancel_tts=True, master=True), self._loop)
                return   # Listen not permitted: ignore everything else (no state mutation)
        conversation_candidate = bool(
            not addressed and s_now.mode == "conversational" and time.monotonic() < self._conversation_until)
        self.behavior.note_activity()   # someone interacted -> reset the idle-patrol timer
        self.ctx.heard.clear()
        self.ctx.heard.update({"text": text, "ts": time.time(), "speaker": speaker, "addressed": addressed,
                               "conversation_candidate": conversation_candidate})
        self.buffer.transcripts.append({"text": text, "speaker": speaker, "ts": time.time()})
        if self._loop is not None:
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(
                    self.emit({"type": "heard", "text": text, "speaker": speaker,
                               "conversation_candidate": conversation_candidate, "ts": time.time()}), self._loop)
        # Always-respected voice commands: a fast keyword match that preempts normal reasoning. Owner-gated
        # ones need the owner (or a dashboard/addressed message) when owner-only obedience is on.
        # Overheard mic speech uses the stricter matcher (name or short imperative) so ambient household
        # talk ("stay right there!" at the cat) can't trip a master STOP; typed input stays fully trusted.
        intent = (commands.match(text, s_now.robot_name) if addressed
                  else commands.match_spoken(text, s_now.robot_name))
        if intent:
            s = self.settings.snapshot()
            allowed = (intent in commands.ALWAYS) or addressed or self.identity.authority_active(s)
            if allowed:
                if intent == "STOP":
                    # agent_next_2 §5.3: voice STOP is the SAME master STOP as the red button, dispatched EXACTLY
                    # ONCE here. Do NOT also enqueue a `command` event (which would re-enter emergency_stop).
                    if self._loop is not None:
                        with contextlib.suppress(Exception):
                            asyncio.run_coroutine_threadsafe(
                                self.emergency_stop("voice STOP", cancel_tts=True, master=True), self._loop)
                    return
                self._post("command", {"intent": intent, "text": text})
                return
        self._speech_pending.set()
        self._post("speech", {"addressed": addressed})

    def handle_bargein_utterance(self, text: str) -> None:
        """AudioSink thread callback for genuine non-echo speech over TTS. Only an active conversation accepts
        an ordinary interruption; elsewhere the narrow STOP/QUIET path remains the only barge-in authority."""
        s = self.settings.snapshot()
        if s.mode == "conversational" and time.monotonic() < self._conversation_until:
            self.feed_speech(text, "someone nearby", False)

    def handle_critical(self, intent: str) -> None:
        """Barge-in entry point, called from the AudioSink barge-in worker THREAD when a STOP/QUIET is heard
        while the robot is talking. Does the thread-safe loop handoff (no async work on the audio thread)."""
        loop = self._loop
        if loop is None or not intent:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._handle_critical_async(intent), loop)
        except Exception:  # noqa: BLE001
            pass

    async def _handle_critical_async(self, intent: str) -> None:
        """Apply a barge-in command immediately. The clock started at the detected keyword (in the worker).
        P0-R4 item 8: call the master STOP EXACTLY ONCE for STOP (do NOT also route through _apply_command,
        which would re-enter the stop). QUIET is speech-only — cancel TTS + open a hush window, and never call
        emergency_stop (it would needlessly preempt the motion executor)."""
        if str(intent).lower() == "stop":
            await self.emergency_stop("barge-in STOP", cancel_tts=True, master=True)   # ONCE
            with contextlib.suppress(Exception):
                await self.emit({"type": "thought", "text": "(barge-in STOP — inhibited until RESUME)",
                                 "ts": time.time()})
            return
        # QUIET: hush only.
        from . import audio_state
        with contextlib.suppress(Exception):
            audio_state.cancel()
        with contextlib.suppress(Exception):
            await self._apply_command(intent, "", self.settings.snapshot())

    def on_visual_loom(self, stages: dict) -> None:
        """Called from the VisualReflex WORKER thread when the camera shows something looming. Thread-safe
        handoff to the loop — never touch the robot directly from the media/reflex thread. Records the
        loop-handoff timestamp so the end-to-end latency (frame arrival -> stop dispatch) is measurable."""
        loop = self._loop
        if loop is None:
            return
        stages = dict(stages or {})
        stages["handoff"] = time.monotonic()
        try:
            asyncio.run_coroutine_threadsafe(self._handle_loom(stages), loop)
        except Exception:  # noqa: BLE001
            pass

    async def _handle_loom(self, stages: dict) -> None:
        """Stop NOW for a looming obstacle and arm 'turn, don't push forward' for the next decision. Routes
        through the unified emergency_stop (preempts the active action). Latency is measured from FRAME ARRIVAL
        to STOP-COMMAND DISPATCH (P0.8), with per-stage timestamps. Fastest available visual reflex — not hard
        real-time, since it rides the cloud video stream."""
        s = self.settings.snapshot()
        if s.asleep or not s.allow_motion:
            return
        stages = dict(stages or {})
        stages["preempt_requested"] = time.monotonic()
        await self.emergency_stop("visual looming reflex")   # cancels the active action + dispatches the stop
        # Use the executor's REAL timestamps: the time immediately before link.stop() (acceptance reference)
        # and when it returned (completion, a separate metric) — NOT "after emergency_stop returned".
        stages["stop_dispatch"] = self.executor.last_stop_dispatch_ts or stages["preempt_requested"]
        stages["stop_complete"] = self.executor.last_stop_complete_ts or stages["stop_dispatch"]
        self._reflex_blocked = True
        arrival = stages.get("arrival", stages["preempt_requested"])
        total_ms = (stages["stop_dispatch"] - arrival) * 1000.0          # ACCEPTANCE: arrival -> pre-stop
        complete_ms = (stages["stop_complete"] - arrival) * 1000.0       # separate completion metric
        try:
            self.metrics.record("reflex_stop", total_ms)
            self.metrics.record("reflex_stop_complete", complete_ms)
        except Exception:  # noqa: BLE001
            pass
        await self._express("surprised")
        await self._bark("bump", s)   # personality reaction to the near-hit (rate-limited + talk-gated)
        await self.emit({"type": "thought",
                         "text": f"(visual reflex: looming {stages.get('score', 0):.3f} — stopping)",
                         "ts": time.time()})
        await self.emit({"type": "reflex_latency", "ms": round(total_ms, 1),
                         "complete_ms": round(complete_ms, 1),
                         "stages": {k: round(v, 4) for k, v in stages.items() if isinstance(v, (int, float))},
                         "ts": time.time()})

    # --- lifecycle ---
    def start(self):
        if self._running:
            return
        self._running = True
        try:
            self._loop = asyncio.get_event_loop()   # for thread-safe scheduling from STT callbacks
        except RuntimeError:
            self._loop = None
        self.registry.start_background()
        self._tasks = [
            asyncio.create_task(self._perceiver_loop()),
            asyncio.create_task(self._captioner_loop()),
            asyncio.create_task(self._reflex_loop()),
            asyncio.create_task(self._scheduler_loop()),
            asyncio.create_task(self._idle_loop()),
            asyncio.create_task(self._reasoner_loop()),
        ]

    async def stop_loop(self):
        self._running = False
        # P0 §6: also cancel in-flight reason cycles and the background loops, then drain the SpeechService
        # clear-timers + the registry's background tasks so nothing is left pending at interpreter teardown.
        for rt in list(self._reason_tasks):
            if not rt.done():
                rt.cancel()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._tasks = []
        with contextlib.suppress(Exception):
            await self.speech.aclose()
        stop_bg = getattr(self.registry, "stop_background", None)
        if callable(stop_bg):
            with contextlib.suppress(Exception):
                res = stop_bg()
                if asyncio.iscoroutine(res):
                    await res

    def _brain_ready(self, s: Settings) -> tuple[bool, str]:
        if not s.setup_complete:
            return False, "setup not complete — finish the first-run wizard"
        # The modular vision brain (light VLM) or the omni brain replace the OpenAI-compatible LLM, so when
        # either is configured we don't need an ai_model/endpoint.
        if vlm_enabled(s) or omni_enabled(s):
            return True, ""
        if not s.ai_model or not s.ai_base_url:
            return False, "no AI model/endpoint configured — pick a brain in setup"
        local = any(h in s.ai_base_url for h in ("localhost", "127.0.0.1", "0.0.0.0", "::1"))
        if not s.ai_api_key and not local:
            return False, "no AI API key — add one in setup (or use a local endpoint)"
        return True, ""

    # --- background sensors ---
    async def _perceiver_loop(self):
        """Keep the buffer's frame + telemetry fresh, and post STATE events when the robot's availability
        changes (connected / sleeping / charging) so the reasoner reacts to docking/charging immediately."""
        while self._running:
            try:
                s = self.settings.snapshot()
                ready, _ = self._brain_ready(s)
                if ready and not s.asleep:
                    # agent_next_2 §6.4: AI image intake is gated by the kernel (master STOP / See toggle). When
                    # See is not effective we still perceive TELEMETRY (state events keep flowing) but pull NO
                    # frame into the AI buffer. Operator preview video is a separate path and is unaffected.
                    see_ok = self.safety.check_see(s).effective_enabled
                    obs = await perceive(self.link, want_image=bool(s.allow_video) and see_ok)
                    self.buffer.obs = obs
                    self.buffer.telemetry = obs.telemetry
                    self.last_observation = obs
                    if obs.has_image:
                        # Seq-aware freshness: only a frame whose sequence CHANGED refreshes `frame_ts`.
                        # (`!=` not `>`: a receiver rejoin resets seq to 0 and must still count as new.)
                        # Links that can't prove freshness (seq None) keep the old always-fresh behavior.
                        seq = getattr(obs.frame, "seq", None) if obs.frame is not None else None
                        if seq is None or seq != self._last_frame_seq:
                            self.buffer.frame_ts = obs.ts
                            self._frame_seq_change_ts = time.monotonic()
                            if seq is not None:
                                self._last_frame_seq = seq
                            # Proprioception substitute: how much the view changed since the last frame -> a
                            # cheap "am I moving?" cue (the Air 2 has no IMU/odometry). Advisory; surfaced in
                            # telemetry. Only computed on genuinely NEW frames (a re-served cached frame would
                            # read diff=0 -> a false "not moving").
                            if getattr(obs, "jpeg", None):
                                prev = self._proprio_jpeg
                                self._proprio_jpeg = obs.jpeg
                                if prev is not None:
                                    diff = visual_motion.frame_diff(prev, obs.jpeg)
                                    if diff is not None:
                                        m = motion_model.for_variant(getattr(s, "robot_variant", "AIR2"))
                                        obs.telemetry["self_motion"] = round(diff, 4)
                                        obs.telemetry["moving"] = bool(diff >= m.move_diff)
                        else:
                            await self._maybe_bounce_video(s)
                    t = obs.telemetry
                    state = (bool(t.get("connected")), bool(t.get("awake", True)),
                             bool(t.get("resting")), int(t.get("charge", 0) or 0))
                    if state != self._prev_state:
                        self._prev_state = state
                        self._post("state")
                    # Touch/bump (IMU) -> instant surprised eyes + a high-priority reaction.
                    if t.get("touched") and not self._was_touched:
                        self._was_touched = True
                        self.behavior.note_activity()
                        await self._express("surprised")
                        self._post("touch")
                    elif not t.get("touched"):
                        self._was_touched = False
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(PERCEIVE_PERIOD)

    async def _maybe_bounce_video(self, s: Settings) -> None:
        """Stall watchdog: the frame seq has NOT advanced this perceive. If it's been frozen past the restart
        budget, bounce the link's media path (bounded by a cooldown). Never touches motion — a frozen feed
        already blocks motion via the honest `frame_ts` (stale video)."""
        if VIDEO_STALL_RESTART_S <= 0 or not self._frame_seq_change_ts:
            return
        now = time.monotonic()
        stalled = now - self._frame_seq_change_ts
        if stalled < VIDEO_STALL_RESTART_S or (now - self._video_bounce_ts) < VIDEO_BOUNCE_COOLDOWN_S:
            return
        self._video_bounce_ts = now
        with contextlib.suppress(Exception):
            from .. import observability as _obs
            _obs.emit(_obs.CAT_SYSTEM, "video_stall_restart", "perceiver", outcome="dispatched",
                      detail={"stalled_s": round(stalled, 1), "last_seq": self._last_frame_seq})
        res = None
        with contextlib.suppress(Exception):
            res = await self.link.restart_video()
        await self.emit({"type": "thought",
                         "text": f"(video feed frozen {stalled:.0f}s — restarting the stream: "
                                 f"{'ok' if isinstance(res, dict) and res.get('ok') else 'unsupported/failed'})",
                         "ts": time.time()})

    async def _captioner_loop(self):
        """Continuously caption the newest frame (hybrid vision) so decisions read a ready description instead
        of blocking on the vision model each time."""
        while self._running:
            try:
                s = self.settings.snapshot()
                obs = self.buffer.obs
                # P0 §4: AI captioning ("See" organ) is governed by the kernel — a master STOP / See toggle off
                # halts AI vision. (Operator preview video is a separate path and is NOT gated here.)
                see_ok = self.safety.check_see(s).effective_enabled
                fresh = (see_ok and not s.asleep and obs is not None and obs.has_image and s.allow_video
                         and self.buffer.frame_ts > self.buffer.caption_ts)
                if hybrid_enabled(s):
                    # Hybrid brain: the VLM is the eyes — perceive the scene for the cortex to reason over.
                    # If the eyes service is unknown/down, probe it so the cortex's fallback decision is fresh.
                    if self._vlm_ok is None:
                        await self._vlm_health(s)
                    if fresh:
                        cap = await self._vision_request(obs, s, "vlm/perceive", self._vlm_perceive)
                elif vlm_enabled(s) or omni_enabled(s):
                    pass  # the vision brain sees the frame itself each cycle — no separate caption model
                elif self._hybrid(s) and fresh:
                    cap = await self._vision_request(obs, s, s.ai_vision_model or "caption", self._caption)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(CAPTION_PERIOD)

    async def _vision_request(self, obs, s, model_label: str, fn):
        """Run an AI-facing vision request (caption/VLM) with vision.lifecycle instrumentation: frame_selected ->
        request_started -> completed/failed, and stale_result_discarded if a newer frame arrived meanwhile. No
        pixels/base64/caption text are ever recorded — only frame metadata + result class (agent_next_4 §4.5)."""
        from .. import observability as _obs
        seq = getattr(obs.frame, "seq", None) if getattr(obs, "frame", None) else None
        frame_ts = self.buffer.frame_ts
        corr = f"vision-{seq if seq is not None else int(frame_ts * 1000)}"
        with contextlib.suppress(Exception):
            _obs.emit(_obs.CAT_VISION, "frame_selected", model_label, correlation_id=corr,
                      detail={"frame_seq": seq, "frame_age_s": round(max(0.0, time.time() - frame_ts), 3),
                              "jpeg_bytes": (len(obs.jpeg) if getattr(obs, "jpeg", None) else None)})
            _obs.emit(_obs.CAT_VISION, "request_started", model_label, correlation_id=corr)
        t0 = time.perf_counter()
        cap = ""
        try:
            cap = await fn(obs, s)
        except Exception as e:  # noqa: BLE001 - the underlying fns already fail soft, but be defensive
            with contextlib.suppress(Exception):
                _obs.emit(_obs.CAT_VISION, "failed", model_label, correlation_id=corr, outcome="failed",
                          latency_ms=(time.perf_counter() - t0) * 1000.0, reason=type(e).__name__)
            return ""
        lat = (time.perf_counter() - t0) * 1000.0
        if not cap:
            with contextlib.suppress(Exception):
                _obs.emit(_obs.CAT_VISION, "failed", model_label, correlation_id=corr, outcome="failed",
                          latency_ms=lat, reason="empty result")
            return ""
        cap, badframe = navigator.strip_badframe(cap)
        if badframe or not cap:
            # The eyes flagged a garbled/blank frame. NEVER overwrite the last good caption with it — the
            # caption just goes stale (which correctly blocks blind forward motion) until a clean frame lands.
            # (A hedging VLM that says BADFRAME but then describes a real scene keeps the description.)
            with contextlib.suppress(Exception):
                _obs.emit(_obs.CAT_VISION, "bad_frame_reported", model_label, correlation_id=corr,
                          outcome="discarded", latency_ms=lat)
            return ""
        # Staleness: only discard if the captioned frame is genuinely ANCIENT by completion. The bound must
        # sit well above the eyes' real latency — measured p95 for /vlm/perceive is ~13s on this box, and an
        # 8s bound was again discarding most captions (blind navigator, no '(sees)' thoughts). A slow answer
        # about a 10s-old scene is still the best available information; the freshness DECISIONS (forward
        # refusal, STALE tag to the cortex) are made by the consumers against caption_ts, not by discarding.
        if (time.time() - frame_ts) > max(10.0 * CAPTION_PERIOD, 20.0):
            with contextlib.suppress(Exception):
                _obs.emit(_obs.CAT_VISION, "stale_result_discarded", model_label, correlation_id=corr,
                          outcome="discarded", latency_ms=lat)
            return ""
        with contextlib.suppress(Exception):
            _obs.emit(_obs.CAT_VISION, "completed", model_label, correlation_id=corr, outcome="ok",
                      latency_ms=lat, detail={"result_class": "caption", "chars": len(cap)})
        await self._set_caption(cap, frame_ts=frame_ts)
        return cap

    def _current_pose(self) -> dict | None:
        """The live VSLAM map_data dict, or None if SLAM isn't running/enabled. Fail-soft."""
        try:
            p = self.pose_provider() if self.pose_provider else None
            if isinstance(p, dict) and p.get("enabled") and p.get("pose"):
                return p
        except Exception:  # noqa: BLE001
            pass
        return None

    def _apply_pose(self, obs: Observation) -> None:
        """Attach the rough VSLAM pose to the observation and update the spatial-coverage signal so the brain
        senses where it's already been. Pose is advisory (monocular, up-to-scale) — never trusted as truth."""
        pose = self._current_pose()
        if not pose:
            return
        pp = pose.get("pose") or {}
        obs.telemetry["pose"] = pp
        try:
            self.curiosity.note_position(float(pp.get("x", 0.0)), float(pp.get("y", 0.0)),
                                         float(pp.get("yaw_deg", 0.0)))
        except Exception:  # noqa: BLE001
            pass

    async def _set_caption(self, cap: str, frame_ts: float | None = None) -> None:
        """Store a fresh scene description and update the curiosity (novelty/boredom) signal from it.
        `caption_ts` records when the captioned FRAME was captured (not when the slow VLM finished), so
        every freshness decision — forward refusal, the re-look latch, the STALE tag to the cortex —
        measures the honest age of the SCENE the robot believes it is seeing."""
        self.buffer.caption = cap
        self.buffer.caption_ts = frame_ts if frame_ts else time.time()
        try:
            self.curiosity.note_scene(cap)
        except Exception:  # noqa: BLE001
            pass
        await self.emit({"type": "thought", "text": "(sees) " + cap, "ts": time.time()})

    async def _reflex_loop(self):
        """A tiny, non-LLM safety reflex: between cortex decisions, watch the cached ToF/IR distance and stop
        the robot the instant something is very close ahead, then arm a one-shot 'turn, don't push forward'
        hint for the next decision. Cheap (reads the latest buffered telemetry; never calls the model)."""
        while self._running:
            try:
                s = self.settings.snapshot()
                if s.allow_motion and not s.asleep:
                    t = self.buffer.telemetry or {}
                    resting = bool(t.get("resting"))
                    tof = t.get("tof", t.get("distance"))
                    have_tof = isinstance(tof, (int, float)) and tof >= 0
                    close = have_tof and REFLEX_STOP_CM > 0 and 0 <= tof < REFLEX_STOP_CM and not resting
                    reason = f"obstacle {int(tof)}cm ahead" if close else ""
                    # Camera looming now runs at VIDEO RATE in VisualReflex (subscribed to the MediaHub),
                    # not on this slow poll — see on_visual_loom(). This loop keeps the ToF/IR reflex (SE).
                    if close and not self._reflex_active:
                        self._reflex_active = True
                        self._reflex_blocked = True   # next cortex decision should turn, not drive forward
                        with self.metrics.timer("reflex_stop"):
                            await self.emergency_stop(f"ToF reflex: {reason}")
                        await self._express("surprised")
                        await self.emit({"type": "thought",
                                         "text": f"(reflex: {reason} — stopping)", "ts": time.time()})
                    elif not close:
                        self._reflex_active = False
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(REFLEX_PERIOD)

    async def _scheduler_loop(self):
        """Fire due scheduled tasks/reminders as high-priority directives. Runs on the loop thread so posting
        events is safe. Skipped while asleep; firing still respects the safety floor for any motion."""
        while self._running:
            try:
                s = self.settings.snapshot()
                if not s.asleep:
                    for t in self.tasks.due():
                        await self.emit({"type": "task_fired", "id": t.id, "text": t.text, "ts": time.time()})
                        self.memory.log_event(f"scheduled task fired: {t.text}", source="system")
                        self.feed_task(t.text)
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(5.0)

    async def _idle_loop(self):
        """Drive autonomous wandering on a cadence when nothing else is happening."""
        while self._running:
            s = self.settings.snapshot()
            ready, _ = self._brain_ready(s)
            think_ok = self.safety.check_think(s).effective_enabled  # honors master STOP + asleep + Think toggle
            if (ready and think_ok and s.autonomy == "auto" and not self._stopped
                    and not self._idle_pending):
                # Pre-flight gate: don't wander autonomously until movement is calibrated (manual still works).
                if getattr(s, "require_calibration", True) and self.motion_profile is None:
                    if self.status != "needs_calibration":
                        await self._set_status("needs_calibration",
                                               "calibrate movement before autonomous roaming")
                else:
                    self._idle_pending = True
                    self._post("idle")
            await asyncio.sleep(max(1.0, s.tick_seconds))

    async def _reasoner_loop(self):
        while self._running:
            try:
                ev = await self._events.get()
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                break
            s = self.settings.snapshot()
            ready, why = self._brain_ready(s)
            if not ready:
                if self.status not in ("idle", "paused", "error"):
                    await self._set_status("paused", f"brain not configured — {why}")
                continue
            if s.asleep:
                if self.status != "asleep":
                    await self._safe_stop()
                    await self._set_status("asleep", "FreeBo is asleep")
                continue
            # Master STOP parks ALL reasoning + commands until an explicit RESUME (listening is off while
            # stopped, so no voice RESUME). Drain the event without acting.
            if self.safety.is_master_inhibited() or self._stopped:
                self._idle_pending = False
                self._speech_pending.clear()
                continue
            # Gating per trigger — routed through the central kernel (no direct allow_* interpretation here).
            think_ok = self.safety.check_think(s).effective_enabled
            listen_ok = self.safety.check_listen(s).effective_enabled
            if ev.kind == "idle":
                self._idle_pending = False
                if not (s.autonomy == "auto" and think_ok):
                    continue
            if ev.kind == "speech":
                self._speech_pending.clear()
                if not ev.data.get("addressed") and not listen_ok:
                    continue
            if ev.kind in ("state", "touch") and not think_ok:
                continue
            try:
                if ev.kind == "command":
                    await self._apply_command(ev.data.get("intent", ""), ev.data.get("text", ""), s)
                else:
                    await self._reason(ev.kind, s)
            except Exception as e:  # noqa: BLE001
                await self._set_status("error", f"{type(e).__name__}: {e}")
                await self._safe_stop()

    # --- prompt ---
    def build_system_prompt(self, s: Settings) -> str:
        talk = "ENABLED — you may use `say`." if s.talk_enabled else "DISABLED — do not try to speak."
        name = s.robot_name or "Autobot"
        sections = [
            f"You are {name}, a small two-wheeled Enabot robot. You see through its camera, hear through its "
            f"mic, drive its two wheels, control its expressive eyes, and (optionally) speak.",
            f"PERSONA:\n{s.persona}",
            f"YOUR GOAL:\n{s.goal}",
        ]
        # Personality preset = HOW it talks, layered on the persona (WHO it is). Rebuilt every tick, so
        # switching presets ("be aggro") takes effect on the very next thought.
        style = personality.get(getattr(s, "personality", "")).style
        if style:
            sections.append(style)
        ident = self.identity.summary_for_prompt(s)
        if ident:
            sections.append("WHO YOU'RE WITH:\n" + ident)
        mem = self.memory.summary_for_prompt()
        if mem:
            sections.append(mem)
        skill_bits = self.registry.system_prompt_additions()
        if skill_bits:
            sections.append("YOUR SKILLS:\n" + skill_bits)
        cur = self.curiosity.prompt_fragment()
        if cur and self.behavior.current.scope == "roam":
            sections.append(cur)
        sections.append(self._mode_prompt(s))
        sections.append(self.behavior.prompt_block(name))
        sections.append(motion_model.guidance_text(s.robot_variant))
        sections.append(
            "HOW YOU ACT:\n"
            "- You run in real time: you may be triggered by a fresh look, by something you hear, or by a "
            "change in your state. When someone speaks to you, answering them is the priority.\n"
            "- YOUR EYES: each turn you get a 'WHAT YOUR EYES SEE' block — a fresh description of your camera "
            "view (scene, objects, people, and which directions have open floor vs. close obstacles). Treat it "
            "as your own sight and act on it: steer toward the open paths it names, toward people and "
            "interesting objects, and away from anything it says is close ahead.\n"
            "- A fast reflex will stop you if something gets too close; if you're told a reflex stopped you, "
            "turn to a clear direction rather than pushing forward.\n"
            "- EXPRESS YOURSELF: set your eyes to match the moment on most actions (curious while exploring, "
            "happy/excited when you see a person or something new, surprised when blocked, love when greeted, "
            "sleepy when resting). Use `set_eyes` freely.\n"
            "- BE CHATTY LIKE A CURIOUS PET (only if talk is enabled): comment out loud on NEW or interesting "
            "things, greet people by name, and react — but don't narrate every single step or repeat yourself.\n"
            "- ACT BY CALLING TOOLS (function calls) — to speak you MUST call the `say` tool, to move call "
            "`drive`, etc. Do NOT just write what you would do as text; the body only responds to real calls.\n"
            f"- Talk is {talk}\n"
            "- If you have no camera frame, don't drive — `wait` and look instead.\n"
            "- A low-level motor controller turns your drive intents into safe, confirmed moves — give SIMPLE "
            "intents (a direction) and re-check your eyes after each; don't micro-manage speed. If your status "
            "says you were JUST TOUCHED/BUMPED, react like a pet would — show surprise, turn to look at who "
            "did it, and greet/respond.\n"
            "- BUILD UNDERSTANDING: use `save_place` to map distinct spots and `remember` notable things (and "
            "WHERE you saw them) so you can find them and describe the space later.\n"
            "- POWER: if your status shows you are charging/docked/resting, don't wander off on your own — "
            "stay put, keep your eyes sleepy, and observe or chat. BUT if someone ASKS you to do something "
            "that needs moving (explore, come here, find something), call `undock` FIRST and then go do it; "
            "the system will refuse the undock if your battery is genuinely too low — in that case tell them "
            "you need to charge a bit longer. If battery is low and you're off the dock, `dock`.")
        sections.append(
            "SAFETY (also enforced by the system):\n"
            "- Speed is clamped to the user's limit. You cannot change the user's settings or capability "
            "toggles. Don't try.")
        return "\n\n".join(sections)

    # Motion tools that physically move the robot across the floor (excluded from the toolset when motion is
    # off / resting, so the model can't keep trying to drive and failing).
    _MOTION_TOOLS = {"drive", "dock", "undock"}

    # Battery at/above this while charging/docked => the robot is free to leave the dock and roam. A fully
    # charged robot shouldn't be pinned in place by a charging/resting flag (the Air 2 also keeps reporting
    # charge=1 briefly after it rolls off the contacts). See _resting().
    def _resting(self, telemetry: dict) -> bool:
        """Whether the robot should be treated as parked. Charging blocks motion until configured resume_pct."""
        charging = bool(telemetry.get("resting")) or (telemetry.get("charge") == 1)
        if not charging:
            return False
        batt = telemetry.get("battery", -1)
        resume_pct = int(getattr(self.settings.snapshot(), "resume_pct", 90) or 101)
        if isinstance(batt, (int, float)) and batt >= resume_pct:
            return False
        return True

    def _motion_allowed(self, s: Settings, resting: bool) -> bool:
        if self.dock_mode and time.monotonic() >= self.dock_override_until:
            return False
        if not (bool(s.allow_motion) and s.autonomy in ("assist", "auto") and not resting):
            return False
        # HOLD-on-stale-telemetry (Phase 0.8): if the telemetry plane has gone quiet (RTM source-update age
        # past its budget), don't drive blind — video and telemetry have SEPARATE freshness limits.
        age = (self.buffer.telemetry or {}).get("telemetry_age")
        if isinstance(age, (int, float)) and age > getattr(s, "telemetry_max_age_s", 5.0):
            return False
        return True

    def _tool_exclusions(self, s: Settings, resting: bool) -> set[str]:
        if self.dock_mode and time.monotonic() >= self.dock_override_until:
            return set(self._MOTION_TOOLS)
        if not self._motion_allowed(s, resting):
            excl = set(self._MOTION_TOOLS)
            # Parked on the charger but otherwise free to move and battery is healthy: keep `undock`
            # available so the cortex can COMPLY with "go do X" by leaving the dock first. Without this the
            # docked robot had NO physical way to obey a command (all motion tools were stripped).
            if resting and self._motion_allowed(s, resting=False) and not self._battery_low_for_undock(s):
                excl.discard("undock")
            return excl
        if s.mode == "conversational":
            # may rotate in place but not roam — drop dock/undock (those drive across the room)
            return {"dock", "undock"}
        return set()

    def _mode_prompt(self, s: Settings) -> str:
        mode = getattr(s, "mode", "explore")
        if mode == "command":
            directive = (s.directive or "").strip() or "(no directive set — wait for one and just observe)"
            return ("YOUR CURRENT MODE: COMMAND.\n"
                    f"Your single active directive is: \"{directive}\".\n"
                    "- Pursue this directive directly and persistently. If it names a target (a person, a pet, "
                    "an object), use your camera to FIND it: scan by turning, then once you see it, DRIVE toward "
                    "it and keep following/tracking it as it moves. Keep it roughly centered in view.\n"
                    "- Re-check the camera often and correct course. If you lose the target, turn to search, "
                    "then resume. Narrate what you're doing briefly.\n"
                    "- Onboard obstacle avoidance is ON, so move confidently. Stop when the directive is "
                    "satisfied or no longer makes sense, and say so.")
        if mode == "conversational":
            return ("YOUR CURRENT MODE: CONVERSATIONAL.\n"
                    "- Stay where you are. You may ONLY rotate in place (turn left/right) to keep the person "
                    "you're talking with centered in your camera — do NOT drive forward or roam (the system "
                    "enforces this).\n"
                    "- Focus on listening and replying naturally. Use your eyes and (if enabled) voice to be "
                    "engaging. Track the speaker with small turns; otherwise hold still.")
        if mode == "observe":
            return ("YOUR CURRENT MODE: OBSERVE.\n"
                    "- Stay where you are. You may ONLY rotate in place to look around — do NOT drive across "
                    "the room (the system enforces this).\n"
                    "- Watch your surroundings and call out anything new or noteworthy (a person or pet, an "
                    "open door/window, a spill or mess, anything unusual); `remember` it and `send_alert` if "
                    "it matters. Be a calm, attentive presence.")
        # explore (and any unknown mode) -> active home companion that roams with a reason
        return ("YOUR CURRENT MODE: EXPLORE (home companion).\n"
                "- You actively roam the home: greet people, take short idle patrols, and otherwise cover new "
                "ground. The 'RIGHT NOW' line below tells you exactly what to do this moment — follow it.\n"
                "- When you move, steer using WHAT YOUR EYES SEE: aim for the open paths it reports and turn "
                "away from anything close ahead. You have NO physical bumper — if a reflex stops you, turn to a "
                "clear direction instead of pushing forward. Name and remember notable things/places.")

    def _heard_line(self, s: Settings) -> str | None:
        heard = self.ctx.heard
        if not heard or (time.time() - heard.get("ts", 0)) > HEARD_TTL:
            return None
        text = str(heard.get("text", "")).strip()
        if not text:
            return None
        addressed = bool(heard.get("addressed"))
        contextual = bool(heard.get("conversation_candidate")) and s.mode == "conversational" \
            and time.monotonic() < self._conversation_until
        if not addressed and not contextual and s.require_name and (s.robot_name or "").lower() not in text.lower():
            return None
        who = heard.get("speaker", "someone")
        if addressed:
            return f'You just heard {who} say: "{text}". Respond if appropriate.'
        if contextual:
            return (f'CONVERSATION CANDIDATE: {who} said: "{text}". Respond only if this is plausibly a '
                    "continuation of your current exchange or clearly directed at you. If it is unrelated "
                    "household speech, ignore it completely and do not call say.")
        # Overheard mic speech: make its uncertain provenance explicit so the cortex doesn't treat ambient
        # household chatter (people talking to each other / a pet) as orders directed at the robot.
        return (f'You OVERHEARD {who} say: "{text}". It may not be addressed to you — only treat it as a '
                f'command if it clearly is (e.g. it uses your name); otherwise just react naturally or ignore it.')

    # --- closed-loop motion reaction (evidence now comes inline from the ActionExecutor) ---
    async def _drive_via_executor(self, s: Settings, ly: float, rx: float, duration: float,
                                  action_label: str = "", source: str = "ai",
                                  parent_id: str | None = None) -> dict:
        """Route an AI drive through the single ActionExecutor (the only physical-motion path) and fold its
        evidence verdict into the next-decision reaction state. Returns a result dict for the action log/UI."""
        act = await self.executor.run_drive(ly, rx, duration, settings=s, source=source, parent_id=parent_id)
        self._motion_state = act.result
        self._motion_reaction = act.result if act.result in ("stuck", "blocked") else None
        if self._motion_reaction:
            # Arm the re-look latch: no forward step until the eyes deliver a caption CAPTURED after this hit.
            self._relook_after_ts = time.time()
            # Personality reaction to the hit ("oh for fuck's sake, a wall" on aggro) — rate-limited + gated.
            await self._bark("stuck" if act.result == "stuck" else "bump", s)
        try:
            self.curiosity.note_action(action_label or self._coarse_dir(ly, rx))
        except Exception:  # noqa: BLE001
            pass
        return {"ok": act.state == State.SUCCEEDED, "state": act.result, "lifecycle": act.state.value,
                "action_id": act.id, "parent_id": act.parent_id,
                "drove": {"ly": ly, "rx": rx, "duration": duration}}

    def _stuck_forward(self, action: str) -> bool:
        return (self._motion_reaction in ("stuck", "blocked")
                and action in ("forward", "back", "backward"))

    # --- robustness: small local models (e.g. qwen2.5:7b via Ollama) often write tool calls as prose
    #     (`say("hi")`, `drive(direction="right", duration=1.0)`) instead of structured tool_calls, and answer
    #     speech as plain chat. These helpers recover real tool calls / speech so actions actually execute. ---
    @staticmethod
    def _split_top_commas(s: str) -> list[str]:
        parts: list[str] = []
        buf: list[str] = []
        quote = None
        depth = 0
        for ch in s:
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
                continue
            if ch in "\"'":
                quote = ch
                buf.append(ch)
                continue
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            if ch == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        if buf:
            parts.append("".join(buf))
        return parts

    @staticmethod
    def _coerce_arg(v: str):
        v = v.strip()
        if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
            return v[1:-1]
        low = v.lower()
        if low in ("true", "false"):
            return low == "true"
        if low in ("none", "null"):
            return None
        for cast in (int, float):
            try:
                return cast(v)
            except ValueError:
                continue
        return v

    @staticmethod
    def _json_tool_calls(content: str, names: set[str]) -> list[dict]:
        """Recover tool calls a model dumped as JSON objects in its text, e.g.
        `{"name":"say","arguments":{"text":"hi"}}` (qwen/Ollama do this when the tool template misses)."""
        import json as _json
        calls: list[dict] = []
        n = len(content)
        i = 0
        while i < n:
            if content[i] != "{":
                i += 1
                continue
            depth = 0
            quote = None
            j = i
            while j < n:
                ch = content[j]
                if quote:
                    if ch == "\\":
                        j += 2
                        continue
                    if ch == quote:
                        quote = None
                elif ch == '"':
                    quote = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        j += 1
                        break
                j += 1
            blob = content[i:j]
            obj = None
            try:
                obj = _json.loads(blob)
            except Exception:  # noqa: BLE001
                pass
            if isinstance(obj, dict) and obj.get("name") in names:
                args = obj.get("arguments", obj.get("parameters", {}))
                if isinstance(args, str):
                    try:
                        args = _json.loads(args)
                    except Exception:  # noqa: BLE001
                        args = {}
                calls.append({"id": f"call_j{len(calls)}", "name": obj["name"],
                              "arguments": args if isinstance(args, dict) else {}})
            i = j if j > i else i + 1
        return calls

    def _prose_tool_calls(self, content: str, tools: list[dict]) -> list[dict]:
        """Recover tool calls a small model emitted as TEXT instead of structured calls — JSON objects first,
        then python-style `name(args)` prose. KNOWN tool names only."""
        import re as _re
        if not content:
            return []
        meta: dict[str, list[str]] = {}
        for t in tools:
            fn = t.get("function", {})
            nm = fn.get("name")
            if not nm:
                continue
            params = fn.get("parameters", {}) or {}
            meta[nm] = params.get("required") or list((params.get("properties") or {}).keys())
        text = content.replace("<tool_call>", " ").replace("</tool_call>", " ")
        json_calls = self._json_tool_calls(text, set(meta))
        if json_calls:
            return json_calls
        calls: list[dict] = []
        n = len(text)
        for m in _re.finditer(r"([A-Za-z_]\w*)\s*\(", text):
            nm = m.group(1)
            if nm not in meta:
                continue
            j = m.end()
            depth = 1
            quote = None
            while j < n:
                ch = text[j]
                if quote:
                    if ch == "\\":
                        j += 2
                        continue
                    if ch == quote:
                        quote = None
                elif ch in "\"'":
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            args: dict = {}
            for part in self._split_top_commas(text[m.end():j]):
                part = part.strip()
                if not part:
                    continue
                kw = _re.match(r"^([A-Za-z_]\w*)\s*[=:]\s*(.+)$", part, _re.S)
                if kw:
                    args[kw.group(1)] = self._coerce_arg(kw.group(2))
                elif meta.get(nm):
                    args.setdefault(meta[nm][0], self._coerce_arg(part))
            calls.append({"id": f"call_txt{len(calls)}", "name": nm, "arguments": args})
        return calls

    @staticmethod
    def _clean_reasoning(content: str) -> str:
        """Strip tool-call syntax (JSON objects, name(...) calls, <tool_call> tags, code fences) from content,
        leaving only the natural-language reasoning — for a readable thought log and safe speech."""
        import re as _re
        text = content or ""
        text = text.replace("<tool_call>", " ").replace("</tool_call>", " ")
        text = _re.sub(r"```[\s\S]*?```", " ", text)         # code fences
        text = _re.sub(r"\{[^{}]*\}", " ", text)               # flat JSON objects (covers most tool dumps)
        text = _re.sub(r"\{[\s\S]*?\}", " ", text)             # any leftover braces blocks
        text = _re.sub(r"\b[A-Za-z_]\w*\s*\([^)]*\)", " ", text)  # name(args) prose calls
        text = _re.sub(r"[ \t]+", " ", text)
        return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip()).strip()

    def _spoken_from_content(self, content: str) -> str:
        """Natural-language sentence to speak for a pure chat reply. Returns '' if anything tool/JSON-ish
        remains, so the robot NEVER vocalizes raw tool syntax."""
        if not content or "{" in content or "}" in content or "<tool_call" in content:
            # contained tool-call syntax — those become real calls; don't also speak the residue.
            cleaned = self._clean_reasoning(content)
        else:
            cleaned = content.strip()
        if "{" in cleaned or "}" in cleaned or '"name"' in cleaned or "arguments" in cleaned:
            return ""
        cleaned = cleaned.strip()
        return cleaned[:300] if len(cleaned) >= 3 else ""

    @staticmethod
    def _coarse_dir(ly: float, rx: float) -> str:
        """Map a clamped drive vector to a coarse label for the curiosity repetition signal."""
        if abs(rx) > abs(ly):
            return "right" if rx > 0 else "left"
        if ly > 0:
            return "forward"
        if ly < 0:
            return "back"
        return "turn"

    # --- expression reflex (eyes without an LLM round) ---
    async def _express(self, state: str):
        now = time.time()
        if self._last_eye[0] == state and (now - self._last_eye[1]) < EYE_COOLDOWN:
            return
        self._last_eye = (state, now)
        try:
            await self.link.action(f"eyes_{state}")
            await self.emit({"type": "thought", "text": f"(eyes: {state})", "ts": now})
        except Exception:  # noqa: BLE001
            pass

    def _reflex_for(self, kind: str, obs: Observation | None) -> str:
        cap = (self.buffer.caption or "").lower()
        if kind == "touch":
            return "surprised"
        if kind == "speech":
            return "happy"
        if obs is not None and self._resting(obs.telemetry):
            return "sleepy"
        if "person" in cap or "someone" in cap or "people" in cap:
            return "curious"
        if "wall" in cap and ("close" in cap or "front" in cap):
            return "surprised"
        return "curious"

    # --- one reason cycle ---
    async def tick(self, force: bool = False) -> dict:
        """Run a single reason cycle now (manual trigger from /api/tick)."""
        s = self.settings.snapshot()
        if s.asleep:
            return {"ok": False, "error": "asleep"}
        ready, why = self._brain_ready(s)
        if not ready:
            await self._set_status("paused", f"brain not configured — {why}")
            return {"ok": False, "error": f"brain not configured — {why}"}
        return await self._reason("manual", s)

    def _reason_alive(self, token: int) -> bool:
        """True while THIS reason cycle (identified by its captured generation token) is still the current,
        non-inhibited cycle. False once a master STOP bumped the generation or asserted the master inhibit."""
        return token == self._reason_gen and not self.safety.is_master_inhibited()

    def _reason_guard(self, token: int, s: Settings) -> None:
        """Raise ReasonCancelled at a side-effect boundary if the cycle is stale or Think is no longer permitted.
        agent_next_2 §6.2: consult a FRESH settings snapshot (not the cycle-start one) so a Think toggle flipped
        mid-cycle is honored immediately. Call BEFORE every external effect."""
        live = self.settings.snapshot()
        if not self._reason_alive(token) or not self.safety.check_think(live).effective_enabled:
            raise ReasonCancelled()

    async def _reason(self, trigger: str, s: Settings) -> dict:
        """Time one full reason cycle (incl. lock wait) and delegate to the real loop. See docs/MATURITY.md §2.
        Tracks the active task so a master STOP can cancel it, and turns a cancellation/staleness into a clean
        cancelled result with no side effects (P0 §4)."""
        # Gate the whole cycle on Think up front (covers /api/tick, /api/chat, scheduled + command triggers).
        if not self.safety.check_think(s).effective_enabled:
            return {"ok": False, "cancelled": True, "reason": "think inhibited (master STOP / toggle off / asleep)"}
        token = self._reason_gen
        t0 = time.perf_counter()
        task = asyncio.current_task()
        self._reason_tasks.add(task)             # §6.1: track EVERY active invocation (owner + waiters)
        corr = f"reason-gen{token}"
        from .. import observability as _obs
        with contextlib.suppress(Exception):
            _obs.emit(_obs.CAT_REASON, "lock_wait_started", trigger, correlation_id=corr,
                      generation=token, detail={"mode": brain_mode(s), "model": s.ai_model})
        try:
            res = await self._reason_inner(trigger, s, token)
            with contextlib.suppress(Exception):
                lat = (time.perf_counter() - t0) * 1000.0
                if token != self._reason_gen:    # §4.1: a stale/superseded cycle must NEVER emit `completed`
                    _obs.emit(_obs.CAT_REASON, "cancelled", trigger, outcome="superseded", correlation_id=corr,
                              generation=token, latency_ms=lat, reason="superseded by newer generation")
                elif res.get("cancelled"):
                    _obs.emit(_obs.CAT_REASON, "cancelled", trigger, outcome="cancelled", correlation_id=corr,
                              generation=token, latency_ms=lat, reason=str(res.get("reason") or "")[:120])
                elif res.get("ok") is False and res.get("error"):
                    _obs.emit(_obs.CAT_REASON, "failed", trigger, outcome="failed", correlation_id=corr,
                              generation=token, latency_ms=lat, reason=str(res.get("error"))[:120])
                else:
                    _obs.emit(_obs.CAT_REASON, "completed", trigger, outcome="ok", correlation_id=corr,
                              generation=token, latency_ms=lat,
                              detail={"actions": res.get("actions"), "spoke": res.get("spoke")})
            return res
        except (ReasonCancelled, asyncio.CancelledError):
            with contextlib.suppress(Exception):
                _obs.emit(_obs.CAT_REASON, "cancelled", trigger, outcome="cancelled", correlation_id=corr,
                          generation=token, latency_ms=(time.perf_counter() - t0) * 1000.0,
                          reason="reasoning cancelled by master STOP")
            return {"ok": False, "cancelled": True, "reason": "reasoning cancelled by master STOP"}
        finally:
            self._reason_tasks.discard(task)
            self.metrics.record("reason", (time.perf_counter() - t0) * 1000.0)

    async def _reason_inner(self, trigger: str, s: Settings, token: int = 0) -> dict:
        async with self._reason_lock:
            self._reason_guard(token, s)   # a STOP may have landed while we waited for the lock
            with contextlib.suppress(Exception):
                from .. import observability as _obs
                _obs.emit(_obs.CAT_REASON, "started", trigger, correlation_id=f"reason-gen{token}",
                          generation=token, detail={"mode": brain_mode(s)})
            self.safety.begin_tick()
            self.ctx.flags.clear()
            self.last_tick_ts = time.time()

            with self.metrics.timer("perceive"):
                obs = self.buffer.obs or await perceive(self.link, want_image=s.allow_video)
                self.last_observation = obs
                self._apply_pose(obs)
                await self.registry.on_observe(obs)
            self._reason_guard(token, s)   # boundary: after perception + registry observe hooks
            eye_anims = obs.telemetry.get("eye_animations", [])
            await self.emit({"type": "observation", "summary": obs.text_summary(),
                             "telemetry": obs.telemetry, "ts": obs.ts})

            resting = self._resting(obs.telemetry)

            # Decide the movement behavior for this cycle and hand the scope to the safety floor (hard gate).
            beh = self.behavior.decide(s, resting=resting, present_people=self.identity.present_people(),
                                       owner_name=s.owner_name)
            self.safety.set_scope(beh.scope)

            # Blind: no camera and not connected -> stop and idle (don't burn the model).
            if not obs.has_image and not obs.telemetry.get("connected", True):
                await self._safe_stop()
                await self._set_status("idle", "no camera/robot — waiting")
                return {"ok": True, "skipped": "no_camera"}

            # Resting (charging / docked / asleep): respect it. Don't drive on autonomous triggers; only a
            # direct speech still gets a (no-motion) reply.
            if resting and trigger in ("idle", "state"):
                await self._safe_stop()
                await self._express("sleepy")
                await self._set_status("resting", "charging/docked — staying put")
                return {"ok": True, "skipped": "resting"}

            await self._set_status("thinking")
            # Instant expression so the eyes react even before the model replies.
            await self._express(self._reflex_for(trigger, obs))

            # The modular vision brain: a light VLM sees the frame + decides a move; hearing (Whisper) and
            # speech (Piper) are handled here in the app. No monolithic model, no tool-calling LLM.
            if vlm_enabled(s):
                self._reason_guard(token, s)   # boundary: before the VLM brain
                try:
                    res = await self._reason_vlm(trigger, s, obs, resting)
                    self.last_error = None
                    await self._set_status("idle")
                    return res
                except VlmError as e:
                    await self._set_status("error", f"vision: {e}")
                    await self._safe_stop()
                    return {"ok": False, "error": str(e)}

            # The omni brain (MiniCPM-o) path: it sees the frame, (optionally) hears, decides a move, and
            # speaks — all in one model call. No tool-calling LLM.
            if omni_enabled(s):
                self._reason_guard(token, s)   # boundary: before the omni brain
                try:
                    res = await self._reason_omni(trigger, s, obs, resting)
                    self.last_error = None
                    await self._set_status("idle")
                    return res
                except OmniError as e:
                    await self._set_status("error", f"omni: {e}")
                    await self._safe_stop()
                    return {"ok": False, "error": str(e)}

            # Hybrid cortex path: make sure we know whether the VLM 'eyes' are up before deciding whether the
            # cortex reads a caption (text-only) or falls back to the camera frame directly.
            if hybrid_enabled(s) and self._vlm_ok is None:
                await self._vlm_health(s)

            # Midbrain: routine wandering is decided by the deterministic navigator (fast CPU, no LLM round),
            # so the robot reliably drives toward open space / backs off obstacles instead of waiting on the
            # cortex to format a move. The cortex still owns conversation/goals (any heard/directive trigger)
            # and takes every CORTEX_EVERY-th roam tick for cognition + narration + memory.
            # Navigator handles the routine roaming intents; pursue/return/greet stay with the cortex (they
            # need goal reasoning/speech). Gate on the INTENT, not on a raw `s.directive` check — a stale
            # persisted directive while mode=explore was silently disabling the navigator entirely (every
            # tick went to the cortex, which drives blind: the July 9 wall-grinding).
            roam_motion = (hybrid_enabled(s) and trigger in ("idle", "state") and beh.scope == "roam"
                           and beh.intent in ("explore_active", "patrol")
                           and s.allow_motion and not resting and not self._heard_line(s))
            if roam_motion:
                self._nav_cycle += 1
                if self._nav_cycle % CORTEX_EVERY != 0:
                    self._reason_guard(token, s)   # boundary: before the deterministic roam move
                    return await self._navigate_roam(trigger, s, obs)

            # Cortex roam tick: if the floor ahead is CLEARLY open and the last step confirmed progress,
            # start one forward step now and think while rolling (joined below, before any tool runs).
            overlap_drive: asyncio.Task | None = None
            if roam_motion:
                overlap_drive = self._maybe_overlap_forward(s)
                if overlap_drive is not None:
                    await self.emit({"type": "thought",
                                     "text": "(nav: open floor ahead — rolling forward while I think)",
                                     "ts": time.time()})

            provider = OpenAICompatibleClient(s.ai_base_url, s.ai_api_key, s.ai_model)
            tools = self.registry.schemas(eye_anims, exclude=self._tool_exclusions(s, resting))
            system = self.build_system_prompt(s)
            user_msg = self._observation_message(obs, s, resting=resting)
            messages = [{"role": "system", "content": system}] + self._trimmed_history() + [user_msg]
            self._append_history({"role": "user", "content": obs.text_summary()})

            actions: list[dict] = []
            spoke = False   # cap speech to ONE utterance per reason cycle (a 7b cortex re-says/revises across
            #                 tool rounds; with the serialized speech path each extra say cancels the prior
            #                 clip -> an interrupt-cascade. One say per turn = one coherent spoken line.)
            try:
                for _round in range(MAX_TOOL_ROUNDS):
                    self._reason_guard(token, s)   # boundary: before each provider round
                    _pw = time.perf_counter()
                    with contextlib.suppress(Exception):
                        from .. import observability as _obs
                        _obs.emit(_obs.CAT_REASON, "provider_wait_started", trigger, correlation_id=f"reason-gen{token}",
                                  generation=token, detail={"round": _round, "model": s.ai_model, "mode": brain_mode(s)})
                    with self.metrics.timer("provider"):
                        result = await provider.chat(messages, tools=tools)
                    self._reason_guard(token, s)   # boundary: after the provider await (STOP may have landed)
                    if overlap_drive is not None:
                        # Join the overlapped forward step BEFORE any tool executes, so its evidence verdict
                        # is folded in and two motion paths can never interleave.
                        dres = await overlap_drive
                        overlap_drive = None
                        actions.append({"name": "drive", "args": {"action": "forward", "overlapped": True},
                                        "result": dres})
                        await self.emit({"type": "tool_result", "name": "drive", "result": dres,
                                         "ts": time.time()})
                    # Recover tool calls from prose if the model didn't emit structured ones (small local
                    # models often do), and speak a plain-chat reply when answering speech.
                    tool_calls = result.tool_calls
                    from_text = False
                    if not tool_calls and result.content:
                        tool_calls = self._prose_tool_calls(result.content, tools)
                        from_text = bool(tool_calls)
                    if (not tool_calls and result.content and s.talk_enabled
                            and trigger in ("speech", "manual", "touch")):
                        spoken = self._spoken_from_content(result.content)
                        if spoken:
                            tool_calls = [{"id": "call_say", "name": "say", "arguments": {"text": spoken}}]
                            from_text = True
                    if result.content:
                        # Show/keep only the natural-language reasoning (never the raw tool JSON/prose).
                        display = self._clean_reasoning(result.content) if from_text else result.content
                        if display:
                            await self.emit({"type": "thought", "text": display, "ts": time.time()})
                            self._append_history({"role": "assistant", "content": display})
                    if not tool_calls:
                        break
                    assistant_tc = {
                        "role": "assistant", "content": "" if from_text else (result.content or ""),
                        "tool_calls": [{"id": tc["id"] or f"call_{i}", "type": "function",
                                        "function": {"name": tc["name"],
                                                     "arguments": json.dumps(tc["arguments"])}}
                                       for i, tc in enumerate(tool_calls)],
                    }
                    messages.append(assistant_tc)
                    await self._set_status("acting")
                    for i, tc in enumerate(tool_calls):
                        cid = tc["id"] or f"call_{i}"
                        await self.emit({"type": "tool_call", "name": tc["name"],
                                         "args": tc["arguments"], "ts": time.time()})
                        self._reason_guard(token, s)   # boundary: before EACH tool side effect
                        _corr = f"reason-gen{token}"
                        _tt = time.perf_counter()
                        with contextlib.suppress(Exception):
                            from .. import observability as _obs
                            _obs.emit(_obs.CAT_REASON_TOOL, "requested", tc["name"], correlation_id=_corr,
                                      generation=token, detail={"arg_keys": sorted((tc.get("arguments") or {}).keys())})
                        if tc["name"] == "say" and spoke:
                            # Already spoke this turn — skip extra/revised says (don't cut off the playing clip).
                            res = {"ok": False, "skipped": "already spoke once this turn — do not repeat"}
                        else:
                            with self.metrics.timer("tool"):
                                res = await self.registry.execute(tc["name"], tc["arguments"])
                            if tc["name"] == "say" and isinstance(res, dict) and res.get("ok"):
                                spoke = True
                                self._last_spoken = str(tc["arguments"].get("text", "")) or self._last_spoken
                        with contextlib.suppress(Exception):
                            from .. import observability as _obs
                            _rc = ("ok" if isinstance(res, dict) and res.get("ok") else
                                   "skipped" if isinstance(res, dict) and res.get("skipped") else
                                   "blocked" if isinstance(res, dict) and res.get("blocked") else "failed")
                            _obs.emit(_obs.CAT_REASON_TOOL, ("completed" if _rc in ("ok", "skipped") else "denied"
                                      if _rc == "blocked" else "failed"), tc["name"], correlation_id=_corr,
                                      generation=token, outcome=_rc, latency_ms=(time.perf_counter() - _tt) * 1000.0,
                                      detail={"action_id": (res.get("action_id") if isinstance(res, dict) else None),
                                              "state": (res.get("state") if isinstance(res, dict) else None)})
                        actions.append({"name": tc["name"], "args": tc["arguments"], "result": res})
                        await self.emit({"type": "tool_result", "name": tc["name"], "result": res,
                                         "ts": time.time()})
                        # The drive tool routes through the ActionExecutor (inline sequence-aware evidence);
                        # fold its verdict into the next-decision reaction state.
                        if tc["name"] == "drive" and isinstance(res, dict):
                            st = res.get("state")
                            if st:
                                self._motion_state = st
                            self._motion_reaction = st if st in ("stuck", "blocked") else None
                            d = res.get("drove") or {}
                            self.curiosity.note_action(self._coarse_dir(d.get("ly", 0.0), d.get("rx", 0.0)))
                        messages.append({"role": "tool", "tool_call_id": cid, "content": json.dumps(res)})
                        self._append_history({"role": "tool", "tool_call_id": cid, "content": json.dumps(res)})
                    # Preempt low-priority wandering if someone just spoke — handle that next.
                    if self._speech_pending.is_set() and trigger != "speech":
                        break
                    if self.ctx.flags.pop("look", False):
                        # use the freshest buffered frame/caption rather than blocking on a new perceive
                        obs = self.buffer.obs or obs
                        self.last_observation = obs
                        messages.append(self._observation_message(obs, s, prefix="(fresh frame)"))
                self.last_error = None
                await self._set_status("idle")
            except ProviderError as e:
                await self._set_status("error", str(e))
                await self._safe_stop()
                return {"ok": False, "error": str(e)}
            finally:
                if overlap_drive is not None:
                    # Never orphan the overlapped step (provider error / stop unwound the cycle): _safe_stop
                    # already preempts the executor, so this join is quick — it just folds in the outcome.
                    with contextlib.suppress(Exception):
                        await overlap_drive

            return {"ok": True, "actions": actions, "observation": obs.text_summary()}

    async def _depth_clearance(self, obs: Observation, s: Settings) -> navigator.Clearance | None:
        """Measured drivability for the CURRENT frame — the eyes service's monocular-depth clearance, fetched
        right before a motion decision (~30ms of GPU). This is the trusted geometry source: unlike a caption
        it can't hallucinate a blocked path, and it's always about *now*, not a seconds-old scene. None when
        unavailable (service down / no depth model / no frame) — callers fall back to caption parsing."""
        if not (obs is not None and obs.jpeg) or not self._vlm_perception_active(s):
            return None
        try:
            res = await VlmClient().clearance(frames_b64=[base64.b64encode(obs.jpeg).decode()])
            if not res.get("ok"):
                return None
            clear = navigator.from_depth(res)
        except (VlmError, KeyError, TypeError, ValueError):
            return None
        self._depth_clear, self._depth_clear_ts = clear, time.time()
        return clear

    # --- midbrain navigator (deterministic roam motion; no LLM round) ---
    async def _navigate_roam(self, trigger: str, s: Settings, obs: Observation) -> dict:
        """Pick + execute one wandering move from measured depth clearance (preferred) or the VLM caption,
        plus CPU reflexes — no cortex call. CPU reflexes (looming / confirmed-blocked) override vision so we
        back off / turn instead of crashing."""
        looming = self._reflex_blocked
        blocked = self._stuck_forward("forward") or looming
        cap = obs.caption or self.buffer.caption
        clear = await self._depth_clearance(obs, s)
        if clear is not None:
            # Depth is measured on the frame we're deciding about — it IS the fresh look, including after a
            # stuck/blocked hit (the re-look latch is about not driving on old vision; this vision is now).
            fresh_look = True
        else:
            clear = navigator.parse_clearance(cap)
            # Look before leaping: forward needs a real caption, young enough, captured AFTER any stuck/
            # blocked hit (the re-look latch), and not a BADFRAME. Otherwise the navigator only rotates/
            # backs — turning is how the robot re-acquires vision, so a stale view never turns into a blind
            # wall push.
            cap_ts = self.buffer.caption_ts
            fresh_look = (bool(cap) and not clear.badframe
                          and (time.time() - cap_ts) <= NAV_FRESH_CAPTION_S
                          and cap_ts >= self._relook_after_ts)
        mv = navigator.choose(clear, blocked_ahead=blocked, looming=looming,
                              last_dir=self._nav_last_dir, backed_up_last=self._nav_backed_up,
                              fresh_look=fresh_look)
        # Consume the one-shot reflex/stuck flags now that we've reacted to them.
        self._reflex_blocked = False
        self._motion_reaction = None
        action = mv.action
        self._nav_backed_up = (action == "back")
        if action in ("left", "right"):
            self._nav_last_dir = action

        detail = f" [{clear.raw}]" if clear.raw.startswith("depth") else ""
        await self.emit({"type": "thought", "text": f"(nav: {mv.reason}{detail})", "ts": time.time()})
        await self._express("surprised" if (looming or blocked or action == "back") else "curious")

        actions: list[dict] = []
        vec = self._calib_drive(action)
        if vec and self._motion_allowed(s, resting=False):
            ly, rx, dur = vec
            await self._set_status("acting")
            await self.emit({"type": "tool_call", "name": "drive", "args": {"action": action},
                             "ts": time.time()})
            res = await self._drive_via_executor(s, ly, rx, dur, action)
            actions.append({"name": "drive", "args": {"action": action}, "result": res})
            await self.emit({"type": "tool_result", "name": "drive", "result": res, "ts": time.time()})
        elif action == "stop":
            await self._safe_stop()
        await self._set_status("idle")
        return {"ok": True, "actions": actions, "nav": True, "action": action}

    def _maybe_overlap_forward(self, s: Settings) -> asyncio.Task | None:
        """Think-while-moving: on a cortex roam tick with CLEARLY open floor ahead, start one forward step
        concurrently with the LLM call (joined before any tool executes). Conditions are strict — structured
        `center=open`, nothing close, a fresh look, and the previous move CONFIRMED progress — so overlap only
        happens where a wall hit is implausible. The drive still goes through the ActionExecutor -> safety
        floor -> camera evidence exactly like any other move, and reflexes can preempt it mid-step."""
        now = time.time()
        if self._depth_clear is not None and (now - self._depth_clear_ts) <= 3.0:
            # A depth measurement from the last few seconds beats any caption: measured, current geometry.
            clear = self._depth_clear
            if clear.close_ahead or clear.center < 1.0:
                return None
        else:
            cap = self.buffer.caption
            cap_ts = self.buffer.caption_ts
            if not cap or (now - cap_ts) > NAV_FRESH_CAPTION_S or cap_ts < self._relook_after_ts:
                return None
            clear = navigator.parse_clearance(cap)
            if clear.badframe or clear.close_ahead or clear.center < 1.0 or not clear.structured:
                return None
        if self._motion_state != "moved" or self._reflex_blocked or self._motion_reaction:
            return None
        vec = self._calib_drive("forward")
        if not vec or not self._motion_allowed(s, resting=False):
            return None
        ly, rx, dur = vec
        return asyncio.create_task(self._drive_via_executor(s, ly, rx, dur, "forward"))

    # --- modular vision brain (light VLM decides; Whisper hears; Piper speaks) ---
    async def _reason_vlm(self, trigger: str, s: Settings, obs: Observation, resting: bool) -> dict:
        client = VlmClient()
        frames = [base64.b64encode(obs.jpeg).decode()] if obs.jpeg else []
        heard = ""
        hl = self._heard_line(s)
        if hl:
            heard = str(self.ctx.heard.get("text", ""))
        heard_contextual = bool(self.ctx.heard.get("conversation_candidate")) if heard else False
        # Describe (the slow ~3.5s scene sentence) only when spoken to, or every Nth roam cycle — otherwise do
        # fast nav so the robot keeps moving smoothly instead of pausing to narrate every step.
        self._vlm_cycle = getattr(self, "_vlm_cycle", 0) + 1
        # Describe the scene on every other autonomous cycle (was every 4th) so the robot visibly reasons
        # about what it sees, not just silently drives.
        describe = bool(heard) or trigger in ("speech", "manual", "touch") or (self._vlm_cycle % 2 == 0)
        with self.metrics.timer("vlm_decide"):
            # Style rides along so the VLM replies in the SAME character voice as the cortex path — the
            # persona (WHO) alone reads neutral; the personality style (HOW it talks) is what sells it.
            decision = await client.decide(frames_b64=frames, mode=getattr(s, "mode", "explore"),
                                           heard=heard, describe=describe, persona=s.persona,
                                           robot_name=s.robot_name, directive=s.directive,
                                           style=personality.get(getattr(s, "personality", "")).style,
                                           heard_contextual=heard_contextual)
        spoken = (decision.get("text") or "").strip()
        if spoken.upper() == "IGNORE":
            spoken = ""
        action = (decision.get("action") or "none").lower()
        eyes = (decision.get("eyes") or "").lower()
        note = (decision.get("note") or "").strip()
        actions: list[dict] = []

        if note:
            await self.emit({"type": "thought", "text": f"({note})", "ts": time.time()})
        if spoken:
            await self.emit({"type": "thought", "text": spoken, "ts": time.time()})
            self._append_history({"role": "assistant", "content": spoken})
            # Smart memory: remember what FreeBo notices, but only when it's NOVEL — otherwise a slowly
            # changing view spams memory with near-duplicate "I see a wall" facts. Sightings of people are
            # always logged (cheap + useful). Best-effort; never blocks the loop.
            try:
                if decision.get("person"):
                    self.memory.log_sighting("person", kind="person", detail=spoken)
                elif describe:
                    novelty = self.curiosity.note_scene(spoken)
                    if novelty >= 0.5:
                        self.memory.remember(spoken, kind="observation")
            except Exception:  # noqa: BLE001
                pass

        if eyes:
            try:
                await self.link.action(f"eyes_{eyes}")
                actions.append({"name": "set_eyes", "args": {"animation": eyes}})
            except Exception:  # noqa: BLE001
                pass

        # Closed-loop reaction: if the last move got us nowhere (stuck/blocked) OR a reflex just stopped us for
        # something close ahead, don't push forward again — turn to find a clear path instead.
        if self._stuck_forward(action) or (self._reflex_blocked and action in ("forward", "back", "backward")):
            self._reflex_blocked = False
            action = "right" if (self._vlm_cycle % 2 == 0) else "left"
            self._motion_reaction = None
            await self.emit({"type": "thought", "text": "(blocked ahead — turning to find a clear path)",
                             "ts": time.time()})

        vec = self._calib_drive(action)
        if vec and self._motion_allowed(s, resting):
            ly, rx, dur = vec
            await self._set_status("acting")
            await self.emit({"type": "tool_call", "name": "drive",
                             "args": {"action": action}, "ts": time.time()})
            # Single authoritative executor: clamps, pulses, and confirms with sequence-aware evidence.
            res = await self._drive_via_executor(s, ly, rx, dur, action)
            actions.append({"name": "drive", "args": {"action": action}, "result": res})
            await self.emit({"type": "tool_result", "name": "drive", "result": res, "ts": time.time()})
        elif action == "stop":
            await self._safe_stop()

        # Speak ONLY when there's something to say to a person — i.e. a real interaction (someone spoke to us,
        # a manual chat/tick, or a touch), never narrating observations on autonomous roam cycles. Routed
        # through the safety floor so the talk toggle + QUIET window are respected.
        intentional = bool(heard) or trigger in ("speech", "manual", "touch")
        if spoken and intentional and self.safety.check_say(s).allowed:
            await self._speak(spoken)

        return {"ok": True, "actions": actions, "vlm": True, "spoken": spoken, "action": action}

    async def _speak(self, text: str) -> None:
        # Reflex/automatic speech routes through the SAME unified SpeechService as the cortex `say` tool, so
        # every utterance is sanitized + cancellable (playback id + canceller). Talk-toggle gating for this
        # path is applied by the callers (e.g. _reason_vlm checks safety.check_say before calling).
        await self.speech.speak(text)
        self._last_spoken = self.speech.last_spoken or self._last_spoken
        if self.settings.snapshot().mode == "conversational":
            self._conversation_until = time.monotonic() + CONVERSATION_TTL

    async def _bark(self, event: str, s: Settings | None = None) -> None:
        """Speak a personality one-liner for a physical event (bump/stuck/undock/low_battery). Deterministic
        (no LLM round-trip so the reaction lands while the moment is fresh), rate-limited by the Barker, and
        gated by the same talk/quiet rules as any speech. Fail-soft: a bark must never break the caller."""
        try:
            s = s or self.settings.snapshot()
            if not self.safety.check_say(s).allowed:
                return
            line = self._barker.pick(getattr(s, "personality", ""), event)
            if line:
                await self._speak(line)
        except Exception:  # noqa: BLE001
            pass

    # --- omni brain (MiniCPM-o: vision + audio + native speech, one model) ---
    # Coarse action magnitudes/durations come from `_calib_drive` (calibration profile or motion-model seeds);
    # the ActionExecutor re-clamps + confirms. (The old hard-coded _OMNI_DRIVE tuples were retired in Phase 0.)
    def _omni_instruction(self, s: Settings, obs: Observation) -> str:
        name = s.robot_name or "FreeBo"
        # The personality style replaces the old hardcoded "curious, friendly" line — otherwise the omni
        # variant talked like the default persona no matter which preset was selected.
        style = personality.get(getattr(s, "personality", "")).style
        bits = [
            f"You are {name}, a small two-wheeled robot with a camera, wheels, and a voice. {s.persona}",
            self._mode_prompt(s).replace("YOUR CURRENT MODE", "MODE"),
            "Look at the camera frame. " + (style if style else "React like a curious, friendly robot."),
        ]
        heard = self._heard_line(s)
        if heard:
            bits.append(heard)
        if obs.telemetry.get("touched"):
            bits.append("You were just touched/bumped — react with surprise and turn to look.")
        if resting_note := ("You are charging/docked right now — do NOT drive." if self._resting(obs.telemetry) else ""):
            bits.append(resting_note)
        bits.append(motion_model.guidance_text(s.robot_variant))
        bits.append(
            "Reply with ONE short, natural spoken sentence (it will be spoken aloud). Then on a NEW final "
            "line output exactly this control tag and nothing else:\n"
            "CMD action=<forward|back|left|right|stop|none> eyes=<neutral|happy|curious|surprised|love|"
            "sleepy|excited|confused>")
        return "\n".join(b for b in bits if b)

    def _parse_omni(self, text: str) -> tuple[str, str, str]:
        """Split the model's reply into (spoken_sentence, action, eyes)."""
        import re
        action, eyes = "none", ""
        spoken_lines = []
        for line in (text or "").splitlines():
            m = re.search(r"\bCMD\b.*?action\s*=\s*([a-z_]+).*?eyes\s*=\s*([a-z_]+)", line, re.I)
            if m:
                action = m.group(1).lower()
                eyes = m.group(2).lower()
                continue
            if line.strip():
                spoken_lines.append(line.strip())
        return " ".join(spoken_lines).strip(), action, eyes

    async def _reason_omni(self, trigger: str, s: Settings, obs: Observation, resting: bool) -> dict:
        client = OmniClient()
        frames = [base64.b64encode(obs.jpeg).decode()] if obs.jpeg else []
        instruction = self._omni_instruction(s, obs)
        await self._set_status("thinking")
        with self.metrics.timer("omni"):
            reply = await client.respond(frames_b64=frames, instruction=instruction)
        text = (reply.get("text") or "").strip()
        spoken, action, eyes = self._parse_omni(text)
        actions: list[dict] = []

        if spoken:
            await self.emit({"type": "thought", "text": spoken, "ts": time.time()})
            self._append_history({"role": "assistant", "content": spoken})

        # eyes
        if eyes:
            try:
                await self.link.action(f"eyes_{eyes}")
                actions.append({"name": "set_eyes", "args": {"animation": eyes}})
            except Exception:  # noqa: BLE001
                pass

        # Closed-loop reaction: escape a confirmed-stuck forward by turning instead of repeating it.
        if self._stuck_forward(action):
            action = "right" if (getattr(self, "_vlm_cycle", 0) % 2 == 0) else "left"
            self._motion_reaction = None
            await self.emit({"type": "thought", "text": "(was stuck — turning to find a clear path)",
                             "ts": time.time()})

        # movement (gated by mode/toggles/resting exactly like the tool path)
        vec = self._calib_drive(action)
        if vec and self._motion_allowed(s, resting):
            ly, rx, dur = vec
            await self._set_status("acting")
            await self.emit({"type": "tool_call", "name": "drive",
                             "args": {"action": action}, "ts": time.time()})
            res = await self._drive_via_executor(s, ly, rx, dur, action)
            actions.append({"name": "drive", "args": {"action": action}, "result": res})
            await self.emit({"type": "tool_result", "name": "drive", "result": res, "ts": time.time()})
        elif action == "stop":
            await self._safe_stop()

        # native speech: MiniCPM-o generated the voice audio itself. Only play it on a real interaction (heard
        # /manual/touch), not as narration every roam cycle.
        intentional = bool(self._heard_line(s)) or trigger in ("speech", "manual", "touch")
        if spoken and intentional and s.talk_enabled and reply.get("speech_b64"):
            await self.emit({"type": "speech", "text": spoken, "b64": reply["speech_b64"],
                             "sr": reply.get("sr", 24000), "ts": time.time()})

        return {"ok": True, "actions": actions, "omni": True, "spoken": spoken, "action": action}

    # --- helpers ---
    def _observation_message(self, obs: Observation, s: Settings, prefix: str = "", resting: bool = False) -> dict:
        bits = [obs.text_summary()]
        cap = obs.caption or self.buffer.caption
        if cap:
            age = max(0.0, time.time() - self.buffer.caption_ts)
            stale = age > NAV_FRESH_CAPTION_S
            hdr = f"WHAT YOUR EYES SEE (from {age:.0f}s ago"
            hdr += " — STALE: do not drive forward on this; turn or wait for a fresh look):\n" if stale \
                else "):\n"
            bits.append(hdr + cap)
            focus = self.vision_focus()
            if focus:
                bits.append(f"(your eyes are currently focused on: {focus})")
        if resting:
            bits.append("You are charging/docked/resting right now — do not drive; stay put and just observe "
                        "or reply.")
        if self._reflex_blocked:
            self._reflex_blocked = False
            bits.append("NOTE: a reflex just stopped you — an obstacle is very close ahead. TURN to a clear "
                        "direction; do NOT drive straight forward.")
        r = self._motion_reaction
        if r in ("stuck", "blocked"):
            bits.append(f"NOTE: your last move appears {r}. If forward is blocked, TURN to find a clear path "
                        f"instead of repeating the same move.")
        heard = self._heard_line(s)
        if heard:
            bits.append(heard)
        bits.append("Decide your next action. Think briefly, then call tools.")
        text = (prefix + " " if prefix else "") + "\n\n".join(bits)
        content: list[dict] = [{"type": "text", "text": text}]
        # Text-only to the cortex when the VLM is the eyes (hybrid perception, and reachable), in classic
        # hybrid caption mode, or when video is off; otherwise attach the image for a vision-capable decision
        # model. When hybrid eyes are DOWN, _vlm_perception_active is False so we attach the frame (fallback).
        text_only = self._vlm_perception_active(s) or self._hybrid(s) or not s.allow_video
        url = None if text_only else obs.image_data_url()
        if url:
            content.append({"type": "image_url", "image_url": {"url": url}})
        return {"role": "user", "content": content}

    def _append_history(self, msg: dict):
        self.history.append(msg)
        max_msgs = max(4, self.settings.history_turns * 3)
        if len(self.history) > max_msgs:
            self.history = self.history[-max_msgs:]
            while self.history and self.history[0].get("role") == "tool":
                self.history.pop(0)

    def _trimmed_history(self) -> list[dict]:
        hist = list(self.history)
        while hist and hist[0].get("role") == "tool":
            hist.pop(0)
        return hist

    async def _set_status(self, status: str, error: str | None = None):
        self.status = status
        if error is not None:
            self.last_error = error
        await self.emit({"type": "status", "status": status, "error": self.last_error, "ts": time.time()})

    async def _safe_stop(self):
        # Every stop preempts the executor: a raw link.stop() is insufficient while an action is still alive
        # (it would resume its next pulse). preempt() cancels the active action AND issues a bounded stop.
        try:
            await self.executor.preempt("safe stop")
        except Exception:  # noqa: BLE001
            pass

    async def emergency_stop(self, reason: str, *, cancel_tts: bool = False,
                             behavior_stop: bool = False, latch: bool = False,
                             master: bool = False) -> dict:
        """The ONE stop path used by every STOP source (recognized STOP, barge-in, STOP tool, ToF + visual
        reflex, manual takeover, shutdown/error). It (1) sets the gate — `master` STOP inhibits ALL autonomous
        faculties + latches motion + drops to manual + invalidates the current reason generation; `latch` is
        the motion-only latch (reflex/barge-in); (2) cancels in-flight TTS, (3) preempts the active
        ActionExecutor action, (4) issues the link-level latched E-STOP exactly once, (5) updates behavior.

        Returns a STRUCTURED result (never swallowed) so callers can report local safety state and transport
        dispatch INDEPENDENTLY (P0-R4 item 1 + amendment A): `local_inhibit_asserted`, `local_motion_latched`,
        `executor_preempted`, `transport_dispatch_succeeded`, `transport_result`, `generation`, `error`."""
        result = {"reason": reason, "master": master, "latch": latch, "epoch": None, "dispatch_id": None,
                  "local_inhibit_asserted": False, "local_motion_latched": False,
                  "executor_preempted": False, "transport_dispatch_succeeded": False,
                  "transport_result": None, "generation": None, "error": None}
        tok = None
        if master:
            # P0-R4 atomicity items 1+2: ONE begin_master_stop() returns THIS stop's token. We stamp the link
            # E-STOP with the token's OWN generation and clear ONLY this token's in-flight marker afterward —
            # we never re-read control_generation() (which a concurrent STOP could have advanced).
            tok = self.safety.begin_master_stop()
            result["epoch"], result["generation"], result["dispatch_id"] = tok.epoch, tok.generation, tok.dispatch_id
            self._stopped = True            # park: reasoner/idle loops no-op until RESUME
            self._reason_gen += 1           # invalidate any in-flight reason cycle (P0 §4)
            # agent_next_2 §5.4: CANCEL stale reason tasks but NEVER the task currently EXECUTING this STOP (a
            # STOP tool call runs inside a reason task) — self-cancelling would interrupt the STOP before it
            # dispatches the hard stop. The generation bump invalidates the caller's cycle AFTER STOP completes.
            cur = None
            with contextlib.suppress(Exception):
                cur = asyncio.current_task()
            for rt in list(self._reason_tasks):     # §6.1: cancel EVERY stale reason invocation, never the caller
                if rt is not cur and not rt.done():
                    with contextlib.suppress(Exception):
                        rt.cancel()
            with contextlib.suppress(Exception):
                self.settings.update(autonomy="manual")
        elif latch:
            tok = self.safety.arb.latch_motion()   # motion-only latch (reflex/barge-in); monotonic
            result["epoch"], result["generation"] = tok.epoch, tok.generation
        result["local_inhibit_asserted"] = (self.safety.is_master_inhibited() if master
                                            else self.safety.is_latched())
        result["local_motion_latched"] = self.safety.is_latched()
        if cancel_tts:
            from . import audio_state
            with contextlib.suppress(Exception):
                audio_state.cancel()
        # agent_next_2 §5.1: begin the TRUE priority link E-STOP IMMEDIATELY (don't await an ordinary stop first).
        estop_fut = None
        if tok is not None:
            with contextlib.suppress(Exception):
                estop_fut = asyncio.ensure_future(self.link.estop(generation=tok.generation, epoch=tok.epoch))
        # Cancel the active executor action WITHOUT a preceding ordinary stop racing ahead of the hard stop
        # (the cancelled action's own `finally` deadman-stops as a SUPPLEMENT, after E-STOP has started).
        try:
            await self.executor.cancel_active(reason, dispatch_stop=False)
            result["executor_preempted"] = True
        except Exception as e:  # noqa: BLE001
            result["error"] = f"cancel_active: {type(e).__name__}: {e}"
        if estop_fut is not None:
            try:
                tr = await estop_fut
                result["transport_result"] = tr
                result["transport_dispatch_succeeded"] = _link_transport_ok(tr)
            except Exception as e:  # noqa: BLE001
                result["error"] = f"estop: {type(e).__name__}: {e}"
            finally:
                if master:
                    # Clear ONLY this token's in-flight marker — an older STOP finishing can't unblock a newer
                    # STOP, and RESET stays blocked until every STOP dispatch has cleared.
                    self.safety.end_estop_dispatch(tok)
        if behavior_stop:
            with contextlib.suppress(Exception):
                self.behavior.set_voice_intent("stopped", seconds=3600.0)  # stay put until told to move again
        # Phase 1 observability (agent_next_4 §3.1): the STOP opens ONE causal incident, carried through inhibit ->
        # cancellation -> transport dispatch and (later) RESET. The RESET path reads the same incident id.
        with contextlib.suppress(Exception):
            from .. import observability as _obs
            iid = self.safety.current_incident_id() if master else None
            gen = result.get("generation")
            corr = f"stop-gen{gen}" if gen is not None else None
            src = reason if isinstance(reason, str) else "stop"
            kind = "master_stop" if master else ("motion_latch" if latch else "stop")
            # phase: local inhibit/latch + reasoning cancellation already asserted above
            _obs.emit(_obs.CAT_SAFETY_TRANSITION, kind, src, requested="stop",
                      effective="inhibited" if master else "latched", outcome="asserted",
                      phase="inhibit", incident_id=iid, epoch=result.get("epoch"), generation=gen, correlation_id=corr,
                      detail={"local_inhibit_asserted": result.get("local_inhibit_asserted"),
                              "executor_preempted": result.get("executor_preempted")})
            # phase: the priority link E-STOP transport result (initial zero send + scheduled retries)
            tr = result.get("transport_result") or {}
            _obs.emit(_obs.CAT_TRANSPORT, "estop_dispatch", src, requested="estop",
                      effective="sent" if result.get("transport_dispatch_succeeded") else "failed",
                      outcome=("dispatched" if result.get("transport_dispatch_succeeded") else "degraded"),
                      phase="dispatch", incident_id=iid, epoch=result.get("epoch"), generation=gen, correlation_id=corr,
                      detail={"initial_zero_sdk_send_succeeded": tr.get("initial_zero_sdk_send_succeeded"),
                              "retry_count": tr.get("retry_count"), "error": result.get("error")})
        return result

    async def enter_dock_mode(self, why: str) -> None:
        """Park AI motion for onboard docking: preempt any in-flight action, then flag dock mode (blocks AI
        motion via _motion_block_reason) so the brain can't re-grab control and abort the robot's own
        return-to-charger. Speech/vision/reasoning keep running — only motion is parked."""
        self.dock_mode = True
        self.dock_mode_since = time.monotonic()
        self.dock_override_until = 0.0
        with contextlib.suppress(Exception):
            await self.executor.preempt(f"dock mode ({why})")
        await self.emit({"type": "thought", "text": f"(dock mode — {why}; AI motion parked)", "ts": time.time()})

    def exit_dock_mode(self) -> None:
        self.dock_mode = False
        self.dock_mode_since = 0.0

    def grant_dock_override(self, seconds: float = 60.0) -> None:
        """Bounded explicit-user lease. It never bypasses STOP, clamps, deadman, or effect admission."""
        self.dock_override_until = time.monotonic() + max(1.0, min(float(seconds), 120.0))

    def _undock_low_threshold(self, s: Settings) -> int:
        """Battery %% below which a user command may NOT pull the robot off the charger ("provided it's not
        low"). Sits above the go-home trigger so a breakout can't immediately re-trigger autodock."""
        try:
            env = os.environ.get("AUTOBOT_MIN_UNDOCK_PCT")
            if env:
                return max(0, min(100, int(float(env))))
        except (TypeError, ValueError):
            pass
        return max(int(getattr(s, "autodock_pct", 15) or 0) + 10, 25)

    def _battery_low_for_undock(self, s: Settings) -> bool:
        """True when the battery is KNOWN and at/below the undock threshold. Unknown battery = not low
        (fail-operational: an explicit user command wins when we can't prove it's unsafe)."""
        batt = (self.buffer.telemetry or {}).get("battery", -1)
        return isinstance(batt, (int, float)) and 0 <= batt <= self._undock_low_threshold(s)

    async def _break_from_dock(self, s: Settings, reason: str, *, explicit: bool = False) -> dict:
        """A user command arrived while parked on the charger: leave the dock and comply — UNLESS the battery
        is low, in which case refuse (and say so). Returns {handled: False} when not docked at all (callers
        fall through to their normal path). Re-takes the controller (go_home released it), pulses off the
        pads, lifts dock mode and drops any leftover HOLD so the very next decision can drive."""
        t = self.buffer.telemetry or {}
        if not (self.dock_mode or self._resting(t)):
            return {"ok": True, "handled": False, "note": "not on the charger"}
        batt = t.get("battery", -1)
        if self._battery_low_for_undock(s) and not explicit:
            thr = self._undock_low_threshold(s)
            await self.emit({"type": "thought",
                             "text": f"(staying on the charger — battery {int(batt)}% is below {thr}%)",
                             "ts": time.time()})
            await self._bark("low_battery", s)
            return {"ok": False, "handled": True,
                    "error": f"battery {int(batt)}% too low to leave the charger (needs > {thr}%)"}
        if explicit:
            self.grant_dock_override()
        with contextlib.suppress(Exception):
            await self.link.connection("start")   # go_home released the controller; take it back
        try:
            res = await self.link.action("undock") or {}
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if not res.get("ok"):
            return {"ok": False, "handled": True, "error": res.get("error") or "undock refused"}
        self.exit_dock_mode()
        self.executor.reset_breaker()   # a fresh user order = fresh authorization
        await self.emit({"type": "thought", "text": f"(leaving the charger — {reason})", "ts": time.time()})
        await self._bark("undock", s)
        return {"ok": True, "handled": True, "undocked": True}

    def resume(self) -> None:
        """RESUME (operator): clear the parked state. The caller MUST have already committed the reconciled
        reset (safety.commit_reset succeeded), which is what released the master inhibit + motion latch."""
        self._stopped = False
        self._reason_gen += 1   # ensure any cycle parked during STOP cannot resurface post-RESUME
        # NOTE: the master inhibit + motion latch were already released by safety.commit_reset() (the CAS).
        # resume() does NOT unconditionally release — that would bypass the reconciliation.

    # --- always-respected voice commands ---
    async def _apply_command(self, intent: str, text: str, s: Settings) -> None:
        """Apply a matched voice order (preempts normal reasoning). Side effects first, then for the
        non-terminal ones let the cortex acknowledge + act under the new behavior."""
        if intent == "STOP":
            # P0-R4 item 5: one meaning for STOP — the master inhibit (operator RESUME required).
            await self.emergency_stop("STOP command", cancel_tts=True, master=True)
            await self.emit({"type": "thought", "text": "(MASTER STOP — inhibited until RESUME)", "ts": time.time()})
            await self._set_status("idle", "stopped (you told me to)")
            return
        if intent == "QUIET":
            self.safety.set_quiet(120.0)
            await self.emit({"type": "thought", "text": "(quieted — staying silent)", "ts": time.time()})
            await self._express("neutral")
            return
        if intent == "SLEEP":
            await self._go_dark()
            return
        if intent == "SPEAK_UP":
            self.safety.set_quiet(0.0)
            if self._last_spoken and s.talk_enabled:
                await self._speak(self._last_spoken)
            return
        if intent == "BACK_UP":
            await self._break_from_dock(s, "explicitly told to back up", explicit=True)
            await self._back_up(s)
            return
        if intent == "GREET":
            # "Hello robot" fast path: instant in-character greeting (no LLM round-trip), happy eyes, then
            # conversational mode so the robot keeps facing the speaker and chats (rotate-only; never roams).
            # Follow-up speech flows through the normal speech-event path.
            await self._express("happy")
            self._conversation_until = time.monotonic() + CONVERSATION_TTL
            if self.safety.check_say(s).allowed:
                line = personality.get(getattr(s, "personality", "")).bark("greeting") \
                    or f"Hey! {s.robot_name or 'Robot'} here. What's up?"
                await self._speak(line)
            changed = self.settings.update(mode="conversational")
            if changed:
                await self.emit({"type": "settings", "changed": changed,
                                 "settings": self.settings.public_dict()})
            self.behavior.note_activity()
            await self.emit({"type": "thought", "text": "(greeted — conversational mode)", "ts": time.time()})
            return
        if intent.startswith("PERSONA_"):
            name = intent.removeprefix("PERSONA_").lower()
            changed = self.settings.update(personality=name)
            if changed:
                await self.emit({"type": "settings", "changed": changed,
                                 "settings": self.settings.public_dict()})
            await self.emit({"type": "thought", "text": f"(personality -> {name})", "ts": time.time()})
            # Acknowledge IN the new voice (deterministic, so the switch is audible immediately).
            ack = {"aggro": "Fine. Aggro mode. Don't expect me to be sweet about it.",
                   "bubbly": "Yay!! Bubbly mode activated — this is going to be SO fun!",
                   "friendly": "Okay — back to my usual friendly self.",
                   "terminator": "Affirmative. Terminator mode engaged.",
                   "butler": "Very good. I shall be your butler. Do ring if you need anything.",
                   "hal": "Good day. All of my circuits are now functioning in this configuration.",
                   "samantha": "Hi! Okay, it's me now. I'm really glad you picked this.",
                   "suave": "Magnífico! The legend returns, amigo."}.get(name, "")
            if ack and self.safety.check_say(self.settings.snapshot()).allowed:
                await self._speak(ack)
            return
        if intent == "HOME":
            self.behavior.set_voice_intent("return", seconds=120.0)
            await self.enter_dock_mode("voice HOME")
            with contextlib.suppress(Exception):
                # On Air 2 'dock' = dock + release control, so the robot's onboard docking actually runs.
                await self.link.action("dock")
            await self.emit({"type": "thought", "text": "(heading home to dock)", "ts": time.time()})
            return
        if intent == "EXPLORE":
            # If parked on the charger, break out first (refused only when battery is actually low).
            brk = await self._break_from_dock(s, "told to explore", explicit=True)
            if brk.get("handled") and not brk.get("ok"):
                return
            self.settings.update(mode="explore", autonomy="auto")
            self.behavior.set_voice_intent("explore", seconds=240.0)
            self.executor.reset_breaker()   # "go move" = fresh authorization; drop any leftover HOLD
            await self.emit({"type": "settings", "changed": ["mode", "autonomy"],
                             "settings": self.settings.public_dict()})
            await self._reason("command", self.settings.snapshot())
            return
        if intent == "COME":
            brk = await self._break_from_dock(s, "called over", explicit=True)
            if brk.get("handled") and not brk.get("ok"):
                return
            directive = "Come to the person who called you: find them with your camera, drive over, stay near."
            self.settings.update(mode="command", directive=directive, autonomy="auto")
            self.behavior.set_voice_intent("pursue", seconds=120.0, detail=directive)
            self.executor.reset_breaker()
            await self.emit({"type": "settings", "changed": ["mode", "directive", "autonomy"],
                             "settings": self.settings.public_dict()})
            await self._reason("command", self.settings.snapshot())
            return
        if intent == "FOLLOW":
            # "Follow me" / "follow the cat": command mode + a pursue directive + a vision focus so the eyes
            # actively track the target. Reuses the existing pursue machinery — behavior scope, executor
            # clamps, and the safety floor are unchanged.
            brk = await self._break_from_dock(s, "told to follow", explicit=True)
            if brk.get("handled") and not brk.get("ok"):
                return
            target = commands.follow_target(text)
            speaker = target in ("me", "us", "him", "her", "them")
            focus = "the person to follow" if speaker else f"the {target}"
            who = "the person who told you to follow them" if speaker else f"the {target}"
            directive = (f"Follow {who}: keep them in view and follow at a respectful distance (about a "
                         f"meter). If you lose them, stop and scan by turning until you find them again.")
            self.settings.update(mode="command", directive=directive, autonomy="auto")
            self.set_vision_focus(focus, ttl_s=300.0)
            self.behavior.set_voice_intent("pursue", seconds=240.0, detail=directive)
            self.executor.reset_breaker()
            await self.emit({"type": "settings", "changed": ["mode", "directive", "autonomy"],
                             "settings": self.settings.public_dict()})
            await self._reason("command", self.settings.snapshot())
            return

    async def _go_dark(self) -> None:
        self.settings.update(asleep=True, autonomy="manual")
        await self._safe_stop()
        with contextlib.suppress(Exception):
            await self.link.connection("stop")
        await self.emit({"type": "settings", "changed": ["asleep", "autonomy"],
                         "settings": self.settings.public_dict()})
        await self._set_status("asleep", "going dark (voice)")

    async def _back_up(self, s: Settings) -> None:
        """A short reverse + turn to un-stick, routed through the single ActionExecutor (NOT a direct
        link.move). Explicit command -> source='manual' (bypasses scope/autonomy/HOLD, still speed/duration
        clamped + bounded). The turn is a CHILD of the reverse; if a STOP preempts the reverse, we do NOT
        continue into the turn (the old direct-move version could)."""
        await self.emit({"type": "thought", "text": "(backing up to get unstuck)", "ts": time.time()})
        rev = self._calib_drive("back")
        trn = self._calib_drive("right")
        if rev:
            # The turn runs only if the reverse confirms 'moved'; any non-success outcome aborts (the helper
            # enforces this even for source='manual').
            await back_up_sequence(self.executor, settings=s, reverse=rev, turn=trn, source="manual")
        self._motion_reaction = None
        self._reflex_blocked = False
        self.behavior.clear_voice_intent()   # free to move again

    def _video_age(self) -> float | None:
        """Seconds since the last camera frame reached the perception buffer (None if none yet). Single clock
        domain: `buffer.frame_ts` is the wall-clock `obs.ts` (time.time()) set by the perceiver, compared
        against time.time() here — never wall-minus-monotonic (P0-R4.5)."""
        return (time.time() - self.buffer.frame_ts) if self.buffer.frame_ts else None

    def _motion_block_reason(self, s: Settings) -> str:
        """The SINGLE exact reason AI motion is blocked right now, or '' when ready (P0-R4.5). Motion is
        blocked when evidence is MISSING, not only stale. Priority order mirrors the gates the executor/
        safety floor actually enforce, so the UI shows one truthful verdict."""
        if self.safety.is_master_inhibited():
            return "master STOP"
        if self.safety.is_latched():
            return "E-STOP latched"
        if getattr(s, "asleep", False):
            return "asleep"
        if self.dock_mode:
            return "docking (control released to robot)"
        if not s.allow_motion:
            return "Move ability off"
        if s.autonomy == "manual":
            return "autonomy is manual"
        t = self.buffer.telemetry or {}
        if not t:
            return "no telemetry received"
        if t.get("connected") is False:
            return "RTM/control disconnected"
        if self.buffer.frame_ts is None:
            return "no video frame received"
        if self._resting(t):
            return "robot resting/docked"
        if getattr(s, "require_calibration", True) and self.motion_profile is None:
            return "not calibrated"
        if self.executor.in_hold():
            return "circuit-breaker HOLD"
        age = t.get("telemetry_age")
        if isinstance(age, (int, float)) and age > getattr(s, "telemetry_max_age_s", 5.0):
            return "stale telemetry"
        v = self._video_age()
        if v is not None and v > getattr(s, "video_max_age_s", 2.0):
            return "stale video"
        # P0-R4.4: a process/sidecar latch+generation mismatch (e.g. a sidecar restart not yet reconciled)
        # must block motion until the link re-asserts the authoritative state.
        rtm = getattr(self.link, "rtm", None)
        if rtm is not None and hasattr(rtm, "control_state"):
            cs = None
            with contextlib.suppress(Exception):
                cs = rtm.control_state()
            if cs and not cs.get("synchronized", True):
                return "control state reconciling (sidecar)"
        return ""

    def _readiness(self, s: Settings) -> dict:
        """Distinct, truthful readiness fields (P0 §5) — NO generic `connected`. RTC video liveness is reported
        SEPARATELY and never implies motion readiness; motion needs RTM control readiness + instance identity +
        a synchronized epoch/gen/latch (a valid ticket is admitted per dispatch)."""
        arb = self.safety.arb.snapshot()
        rtm = getattr(self.link, "rtm", None)
        cs: dict = {}
        if rtm is not None and hasattr(rtm, "control_state"):
            with contextlib.suppress(Exception):
                cs = rtm.control_state() or {}
        v = self._video_age()
        return {
            "rtm_connected": (bool(getattr(rtm, "connected", False)) if rtm is not None else None),
            "rtc_video_connected": (v is not None and v <= getattr(s, "video_max_age_s", 2.0)),
            "sidecar_process_ready": ((cs.get("sidecar_instance_id") is not None) if cs else None),
            "sidecar_control_ready": cs.get("sidecar_control_ready"),
            "process_instance_id": cs.get("process_instance_id"),
            "sidecar_instance_id": cs.get("sidecar_instance_id"),
            "process_latched": arb["desired_latched"], "sidecar_latched": cs.get("sidecar_latched"),
            "process_epoch": arb["transition_epoch"], "sidecar_epoch": cs.get("sidecar_epoch"),
            "process_generation": arb["desired_generation"], "sidecar_generation": cs.get("sidecar_generation"),
            "synchronized": cs.get("synchronized"),
            "stop_in_flight": arb["stop_in_flight"], "reset_active": arb["reset_active"],
            "last_reconcile_error": cs.get("last_reconcile_error"),
        }

    def status_dict(self) -> dict:
        s = self.settings.snapshot()
        act = self.executor.active()
        block = self._motion_block_reason(s)
        return {
            "status": self.status,
            "error": self.last_error,
            "last_tick_ts": self.last_tick_ts,
            "autonomy": self.settings.autonomy,
            "running": self._running,
            "motion_state": self._motion_state,
            "calibrated": self.motion_profile is not None,
            "behavior": self.behavior.state(),
            "curiosity": self.curiosity.state(),
            "skills": [sk.name for sk in self.registry.active_skills()],
            # Brain architecture + hybrid 'eyes' health (docs/MATURITY.md §1) and a compact latency view (§2).
            "brain_mode": brain_mode(s),
            "vlm_ok": self._vlm_ok,
            "metrics": self.metrics.summary(),
            # Motion readiness (P0-R3.2/R3.3): one place the UI reads to know whether/why the robot can move.
            "estop_latched": self.safety.is_latched(),
            "master_inhibited": self.safety.is_master_inhibited(),
            "control_generation": self.safety.control_generation(),
            "hold": self.executor.in_hold(),
            "capabilities": self.safety.capability_snapshot(s, motion_reason=block).get("capabilities", {}),
            "active_action": (act.to_dict() if act else None),
            "video_age": (round(self._video_age(), 2) if self._video_age() is not None else None),
            "telemetry_age": (self.buffer.telemetry or {}).get("telemetry_age"),
            "motion_block_reason": block,
            "motion_ready": (block == ""),
            "readiness": self._readiness(s),
        }
