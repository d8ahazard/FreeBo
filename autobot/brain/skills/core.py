"""Core skill — the robot's built-in body controls (the original closed tool set).

These map directly to `RobotLink` verbs and keep the safety floor inline (each motion handler calls
`ctx.safety`). Physical/state-changing tools are authority "owner" so the obedience policy can gate them;
harmless tools (stop, look, wait, set_eyes, say) are "anyone". `say` is additionally gated by the talk toggle.
"""
from __future__ import annotations

import math
import time

from .. import locomotion, motion_model
from .base import Skill, SkillContext, ToolDef, fn_schema

# Unit drive vectors. ly>0 forward; rx>0 turns right, rx<0 turns left (matches motor_frame).
DIRECTIONS: dict[str, tuple[float, float]] = {
    "forward": (1.0, 0.0), "back": (-1.0, 0.0), "backward": (-1.0, 0.0),
    "left": (0.0, -1.0), "right": (0.0, 1.0),
    "forward_left": (0.8, -0.6), "forward_right": (0.8, 0.6),
    "back_left": (-0.8, -0.6), "back_right": (-0.8, 0.6),
    "spin_left": (0.0, -1.0), "spin_right": (0.0, 1.0),
}

TOGGLE_FEATURES = ("night", "avoid", "fall", "patrol", "eyes")


class CoreSkill(Skill):
    name = "core"

    def tools(self, ctx: SkillContext) -> list[ToolDef]:
        eyes_enum = sorted(set(ctx.eye_animations) | {"on", "off"})
        return [
            ToolDef(fn_schema("drive", "Move the robot ONE controlled increment in a direction, then auto-stop. A low-level motor controller picks the exact speed, turns IN SMALL increments, and confirms the move with the camera — so just give a direction and re-check your eyes after. Turning ('left'/'right') pivots in place; 'forward' takes one short step (only when the floor ahead is clearly open). You have NO bumper/distance sensor.", {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": sorted(DIRECTIONS.keys()),
                                  "description": "Which way to move. 'left'/'right' pivot in place; 'forward' is one short step."},
                    "ly": {"type": "number", "description": "Optional raw forward/back intent -1..1 (sign only; the controller sets the speed)."},
                    "rx": {"type": "number", "description": "Optional raw turn intent -1..1 (sign only; the controller sets the speed)."},
                },
            }), self._drive, authority="owner"),
            ToolDef(fn_schema("stop", "Stop all movement immediately.", {"type": "object", "properties": {}}),
                    self._stop, authority="anyone"),
            ToolDef(fn_schema("look", "Request a fresh camera frame to inspect on the next step.", {"type": "object", "properties": {}}),
                    self._look, authority="anyone"),
            ToolDef(fn_schema("set_vision_focus", "Tell your eyes what to actively look for while you move (e.g. 'the cat', 'a doorway', 'my charging dock'). Every scene description will then include a FOCUS line about it. Call with empty text to stop looking for it.", {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "What the eyes should watch for; '' clears the focus."}},
                "required": ["text"],
            }), self._set_vision_focus, authority="anyone"),
            ToolDef(fn_schema("say", "Speak text aloud through the robot's speaker (only if the user enabled talk).", {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "What to say. Keep it short and natural."}},
                "required": ["text"],
            }), self._say, authority="anyone"),
            ToolDef(fn_schema("set_eyes", "Set the eye expression/animation (or on/off).", {
                "type": "object",
                "properties": {"animation": {"type": "string", "enum": eyes_enum}},
                "required": ["animation"],
            }), self._set_eyes, authority="anyone"),
            ToolDef(fn_schema("set_toggle", "Turn a robot feature on or off.", {
                "type": "object",
                "properties": {"feature": {"type": "string", "enum": list(TOGGLE_FEATURES)}, "on": {"type": "boolean"}},
                "required": ["feature", "on"],
            }), self._set_toggle, authority="owner"),
            ToolDef(fn_schema("dock", "Send the robot to its charging dock.", {"type": "object", "properties": {}}),
                    self._dock, authority="owner"),
            ToolDef(fn_schema("undock", "Drive off the dock.", {"type": "object", "properties": {}}),
                    self._undock, authority="owner"),
            ToolDef(fn_schema("wake", "Wake the robot (camera/stream on).", {"type": "object", "properties": {}}),
                    self._wake, authority="owner"),
            ToolDef(fn_schema("sleep", "Put the robot to sleep.", {"type": "object", "properties": {}}),
                    self._sleep, authority="owner"),
            ToolDef(fn_schema("wait", "Do nothing this step and observe.", {
                "type": "object", "properties": {"seconds": {"type": "number", "default": 2}},
            }), self._wait, authority="anyone"),
        ]

    def __init__(self):
        self.ctx: SkillContext | None = None

    async def _drive(self, a: dict) -> dict:
        ctx = self._c()
        s = ctx.settings.snapshot()
        prof = getattr(ctx, "motion_profile", None)
        # We only take the INTENT (direction/sign). The motor layer owns the actual speeds/durations — this
        # robot's drivetrain has big deadbands + a touchy turn, so raw magnitudes are unreliable (docs/MOTION.md).
        if a.get("ly") is not None or a.get("rx") is not None:
            sly, srx = float(a.get("ly", 0.0)), float(a.get("rx", 0.0))
        else:
            dx = DIRECTIONS.get(str(a.get("direction", "")).lower())
            if dx is None:
                return {"ok": False, "error": "need a valid direction or ly/rx"}
            sly, srx = dx
        # Size the intent from the calibration profile (else motion-model seeds), deadband-safe.
        if prof is not None:
            fwd, fdur, trx, tdur = prof.forward_speed, prof.forward_duration, prof.turn_rx, prof.turn_duration
        else:
            m = motion_model.for_variant(getattr(s, "robot_variant", "AIR2"))
            fwd = max(m.forward_deadband + 0.05, m.forward_unit_speed)
            fdur = m.forward_unit_duration
            trx = max(m.turn_deadband + 0.02, m.turn_unit_rx)
            tdur = m.turn_unit_duration
        ly = math.copysign(fwd, sly) if sly else 0.0
        rx = math.copysign(trx, srx) if srx else 0.0
        dur = fdur if abs(sly) >= abs(srx) else tdur
        executor = getattr(ctx, "executor", None)
        if executor is not None:
            # Single authoritative path: sequence-aware evidence + lifecycle (no fresh frame => UNKNOWN).
            act = await executor.run_drive(ly, rx, dur, settings=s, source="ai")
            return {"ok": act.state.value == "succeeded", "state": act.result,
                    "lifecycle": act.state.value, "action_id": act.id,
                    "drove": {"ly": ly, "rx": rx, "duration": dur}}
        # Fallback (no executor wired, e.g. some tests): the cerebellum confirms + re-clamps.
        res = await locomotion.drive(link=ctx.link, safety=ctx.safety, settings=s, profile=prof,
                                     ly=ly, rx=rx, source="ai", emit=ctx.emit)
        if res.get("blocked"):
            return {"ok": False, "blocked": res["blocked"]}
        return res

    async def _stop(self, a: dict) -> dict:
        ctx = self._c()
        es = getattr(ctx, "emergency_stop", None)
        if es is not None:
            await es("stop tool")   # unified path: preempts any in-flight executor action + stops
            return {"ok": True, "stopped": True}
        res = await ctx.link.stop()
        return {"ok": res.get("ok", False), "stopped": True}

    async def _look(self, a: dict) -> dict:
        self._c().flags["look"] = True
        return {"ok": True, "note": "fresh frame will be attached next step"}

    async def _set_vision_focus(self, a: dict) -> dict:
        ctx = self._c()
        text = str(a.get("text", "")).strip()
        if ctx.set_vision_focus is None:
            return {"ok": False, "error": "vision focus not available in this brain mode"}
        ctx.set_vision_focus(text)
        return {"ok": True, "focus": text or "(cleared)"}

    async def _say(self, a: dict) -> dict:
        ctx = self._c()
        text = str(a.get("text", ""))
        # The ONE robot-speaker path: SpeechService sanitizes reserved words, records the outbound text in
        # AudioState, retains the playback id, and registers an idempotent canceller — so a STOP/QUIET cancels
        # a clip spoken via this tool exactly like reflex speech. Talk-toggle/quiet gating is applied inside.
        speech = getattr(ctx, "speech", None)
        if speech is None:   # no unified service wired (older context) — fall back to a direct talk
            d = ctx.safety.check_say(ctx.settings.snapshot())
            if not d.allowed:
                return {"ok": False, "blocked": d.reason}
            from ..speech_clean import clean_spoken
            txt = clean_spoken(text)
            res = await ctx.link.say_text(txt) if txt else {"ok": False, "error": "empty text"}
            return {"ok": res.get("ok", False), "said": txt[:80], "available": res.get("available")}
        res = await speech.speak(text, check_say=True, safety=ctx.safety)
        if not res.get("ok"):
            return res
        return {"ok": True, "said": (speech.last_spoken or "")[:80], "available": res.get("available")}

    async def _set_eyes(self, a: dict) -> dict:
        anim = str(a.get("animation", "")).lower()
        res = await self._c().link.action(f"eyes_{anim}")
        return {"ok": res.get("ok", False), "eyes": anim}

    async def _set_toggle(self, a: dict) -> dict:
        feat = str(a.get("feature", "")).lower()
        if feat not in TOGGLE_FEATURES:
            return {"ok": False, "error": f"unknown feature '{feat}'"}
        on = bool(a.get("on", True))
        res = await self._c().link.action(f"{feat}_{'on' if on else 'off'}")
        return {"ok": res.get("ok", False), "feature": feat, "on": on}

    async def _dock(self, a: dict) -> dict:
        ctx = self._c()
        # Park AI motion FIRST (on Air 2 'dock' releases control to the robot's onboard return-to-charger;
        # the brain must not keep driving and re-grab control mid-docking).
        if ctx.enter_dock_mode is not None:
            await ctx.enter_dock_mode("dock tool")
        return {"ok": (await ctx.link.action("dock")).get("ok", False), "docking": True}

    async def _undock(self, a: dict) -> dict:
        ctx = self._c()
        # Prefer the brain's break-from-dock: re-takes the controller (go_home released it), refuses when
        # battery is low, clears leftover HOLD. Falls through to a bare pulse when not actually docked.
        if ctx.break_from_dock is not None:
            res = await ctx.break_from_dock("undock tool")
            if res.get("handled"):
                return {**res, "undocking": bool(res.get("ok"))}
        res = await ctx.link.action("undock")
        if res.get("ok") and ctx.exit_dock_mode is not None:
            ctx.exit_dock_mode()
        return {"ok": res.get("ok", False), "undocking": True}

    async def _wake(self, a: dict) -> dict:
        return {"ok": (await self._c().link.action("wake")).get("ok", False), "waking": True}

    async def _sleep(self, a: dict) -> dict:
        return {"ok": (await self._c().link.action("sleep")).get("ok", False), "sleeping": True}

    async def _wait(self, a: dict) -> dict:
        secs = max(0.0, min(float(a.get("seconds", 2)), 30.0))
        return {"ok": True, "waited": secs}

    # The registry calls tools(ctx) each time it builds the map, so stash the latest ctx for handlers.
    def _c(self) -> SkillContext:
        assert self.ctx is not None, "CoreSkill context not set"
        return self.ctx

    def available(self, ctx: SkillContext):
        self.ctx = ctx
        return True, ""
