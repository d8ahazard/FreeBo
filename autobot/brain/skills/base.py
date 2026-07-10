"""Skill base types + the shared context handed to every skill."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ...config import Settings
from ...robot.link import RobotLink
from ..identity import Identity
from ..memory import Memory
from ..safety import SafetyFloor

# authority levels for a tool: "anyone" (always allowed) or "owner" (gated by the obedience policy).
Authority = str


@dataclass
class ToolDef:
    schema: dict
    handler: Callable[[dict], Awaitable[dict]]
    authority: Authority = "anyone"


@dataclass
class SkillContext:
    """Everything a skill needs. Persistent for the process (settings is the LIVE object)."""
    link: RobotLink
    settings: Settings
    safety: SafetyFloor
    memory: Memory
    identity: Identity
    emit: Callable[[dict], Awaitable[None]]
    # scratch flags shared within a tick (e.g. the `look` request); the agent reads/clears these.
    flags: dict[str, Any] = field(default_factory=dict)
    # latest thing the robot "heard" (set by the voice skill): {"text", "ts"}.
    heard: dict[str, Any] = field(default_factory=dict)
    # optional hook the agent sets: called with (text, speaker) when speech is heard, so the event-driven
    # reasoner can react immediately (preempting idle wandering). Default no-op.
    on_speech: Callable[[str, str], None] | None = None
    # optional hook the agent sets: nudge the reasoner to run a cycle now (e.g. when a known face appears so
    # the robot greets promptly). Default no-op.
    wake: Callable[[], None] | None = None
    # eye animations available this tick (for building the set_eyes enum).
    eye_animations: list[str] = field(default_factory=list)
    # optional VSLAM pose source (set by the agent/server): returns a `/api/slam/map`-shaped dict
    # ({"enabled", "pose": {"x","y","yaw_deg"}, ...}) so spatial skills can tag/navigate by rough pose.
    pose_provider: Callable[[], dict] | None = None
    # the brain's persistent task/reminder store (set by the agent); the tasks skill edits it, the brain's
    # scheduler loop fires due tasks. None => the tasks skill is inactive.
    tasks: Any = None
    # calibrated movement profile (set by the agent): controlled step/turn sizes so drive bursts stay small.
    motion_profile: Any = None
    # the behavior controller (set by the agent): voice/paraphrase commands can steer it (explore/stay/...).
    behavior: Any = None
    # the single ActionExecutor (set by the agent): the ONLY physical-motion path. When present, the `drive`
    # tool routes through it (sequence-aware evidence); when None, it falls back to locomotion directly.
    executor: Any = None
    # the unified emergency-stop coroutine (set by the agent): cancels TTS/preempts the executor/stops. The
    # `stop` tool routes through it so a cortex-issued stop also preempts an in-flight action.
    emergency_stop: Callable[..., Awaitable[None]] | None = None
    # the unified SpeechService (set by the agent): the ONLY robot-speaker path (sanitize + playback id +
    # canceller). The `say` tool routes through it so tool speech is cancellable exactly like reflex speech.
    speech: Any = None
    # dock-mode hooks (set by the agent): entering parks AI motion while the robot's onboard docking runs
    # (on Air 2 'dock' releases control); exiting re-enables it. The `dock`/`undock` tools route through these.
    enter_dock_mode: Callable[[str], Awaitable[None]] | None = None
    exit_dock_mode: Callable[[], None] | None = None
    # break-from-dock hook (set by the agent): leave the charger to comply with a user command — refuses
    # when battery is low. The `undock` tool prefers this over a bare link undock (it also re-takes the
    # controller and clears any leftover HOLD). Returns {ok, handled, ...}; handled=False = wasn't docked.
    break_from_dock: Callable[[str], Awaitable[dict]] | None = None
    # vision-focus hook (set by the agent): steer the VLM eyes toward something ('the cat'); '' clears it.
    # Bounded + TTL'd on the agent side. The `set_vision_focus` tool routes through this.
    set_vision_focus: Callable[[str], None] | None = None


class Skill:
    """Base skill. Override what you need; defaults are no-ops so skills stay small."""

    name: str = "skill"

    def available(self, ctx: SkillContext) -> tuple[bool, str]:
        """(active, reason). Inactive skills contribute no tools/prompt. Default: active."""
        return True, ""

    def tools(self, ctx: SkillContext) -> list[ToolDef]:
        return []

    def system_prompt_fragment(self, ctx: SkillContext) -> str:
        return ""

    async def on_observe(self, ctx: SkillContext, observation) -> None:
        """Called once per perception tick with the fresh Observation (e.g. run recognition)."""
        return None

    def background_workers(self, ctx: SkillContext) -> list[Callable[[], None]]:
        """Return callables to run on daemon threads once at startup (e.g. an audio listener)."""
        return []


def fn_schema(name: str, desc: str, params: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}
