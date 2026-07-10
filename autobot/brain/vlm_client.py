"""Client for the light vision service (scripts/vlm_service.py, moondream2).

Part of FreeBo's modular brain: this fetches a navigation decision + a short spoken line from the vision
service. Hearing (faster-whisper) and speech (Piper) live in the main app, so this is purely the "see +
decide" piece.
"""
from __future__ import annotations

import os
from typing import Optional

import httpx


def vlm_base_url() -> str:
    return os.environ.get("AUTOBOT_VLM_URL", "http://127.0.0.1:8360").rstrip("/")


def _provider(s=None) -> str:
    """The configured provider key — from Settings when given (UI-authoritative at runtime), else env."""
    if s is not None:
        return (getattr(s, "ai_provider", "") or "").strip().lower()
    return os.environ.get("AUTOBOT_AI_PROVIDER", "").strip().lower()


def brain_mode(s=None) -> str:
    """Resolve the brain architecture: 'single' | 'hybrid' | 'vlm' | 'omni'. Mirrors Settings.brain_mode but
    also works with no Settings (env fallback) for legacy callers. See docs/MATURITY.md §1."""
    prov = _provider(s)
    if prov == "hybrid":
        return "hybrid"
    if prov == "vlm" or (os.environ.get("AUTOBOT_VLM_URL") and prov != "omni"):
        return "vlm"
    if prov == "omni" or os.environ.get("AUTOBOT_OMNI_URL"):
        return "omni"
    return "single"


def hybrid_enabled(s=None) -> bool:
    """Reflex+cortex brain: the VLM is the SENSES (it perceives the scene) and a separate tool-calling LLM
    (the cortex) does the thinking/acting. Activated with AUTOBOT_AI_PROVIDER=hybrid. See docs/AI_BRAIN.md."""
    return brain_mode(s) == "hybrid"


def vlm_perception_enabled(s=None) -> bool:
    """True when the VLM should run purely as a perception/caption tier feeding the cortex (hybrid mode)."""
    return hybrid_enabled(s) and bool(vlm_base_url())


def vlm_enabled(s=None) -> bool:
    """True when the VLM is the WHOLE brain (it both sees and decides the move). Disabled in hybrid mode,
    where the VLM only perceives and the tool-calling cortex decides."""
    return brain_mode(s) == "vlm"


class VlmError(RuntimeError):
    pass


class VlmClient:
    def __init__(self, base_url: Optional[str] = None, timeout: float = 30.0) -> None:
        self.base_url = (base_url or vlm_base_url()).rstrip("/")
        self.timeout = timeout

    async def healthy(self) -> bool:
        """Is the VLM 'eyes' service reachable + ready? Used by the hybrid fail-soft fallback (when it's down
        the cortex sees the camera directly). Never raises — returns False on any error."""
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(self.base_url + "/health")
                return bool(r.json().get("ok"))
        except Exception:  # noqa: BLE001
            return False

    async def decide(self, *, frames_b64: Optional[list[str]] = None, mode: str = "explore",
                     heard: str = "", language: str = "en", describe: bool = False,
                     persona: str = "", robot_name: str = "FreeBo", directive: str = "",
                     style: str = "", heard_contextual: bool = False) -> dict:
        """`style` is the personality preset's STYLE block (HOW the robot talks) — without it the VLM path
        answers out of character while the cortex path stays in character."""
        payload = {"frames_b64": frames_b64 or [], "mode": mode, "heard": heard,
                   "language": language, "describe": describe, "persona": persona,
                   "robot_name": robot_name, "directive": directive, "style": style,
                   "heard_contextual": heard_contextual}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(self.base_url + "/vlm/decide", json=payload)
                r.raise_for_status()
                return r.json()
        except Exception as e:  # noqa: BLE001
            raise VlmError(f"{type(e).__name__}: {e}") from e

    async def perceive(self, *, frames_b64: Optional[list[str]] = None, robot_name: str = "FreeBo",
                       persona: str = "", focus: str = "") -> dict:
        """Hybrid-brain perception: a concise, navigation+companion oriented description of the scene that
        the tool-calling cortex reads as its eyes. Returns {ok, text, clearance} — the PATHS/NEAREST lines
        (and the structured `clearance`) are depth-measured by the service when its depth model is up. The
        VLM does NOT decide a move here. `focus` is an optional cortex-set hint ('look for the cat')."""
        payload = {"frames_b64": frames_b64 or [], "robot_name": robot_name, "persona": persona,
                   "focus": focus}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as c:
                r = await c.post(self.base_url + "/vlm/perceive", json=payload)
                r.raise_for_status()
                return r.json()
        except Exception as e:  # noqa: BLE001
            raise VlmError(f"{type(e).__name__}: {e}") from e

    async def clearance(self, *, frames_b64: Optional[list[str]] = None, timeout: float = 4.0) -> dict:
        """Depth-only drivability for the CURRENT frame: {ok, left, center, right, nearest_m, close_ahead,
        stats, ms} with each direction one of open|partial|blocked. ~30ms of GPU work — fast enough to call
        right before every navigation decision, so motion never rides on a seconds-old caption."""
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.post(self.base_url + "/vlm/clearance", json={"frames_b64": frames_b64 or []})
                r.raise_for_status()
                return r.json()
        except Exception as e:  # noqa: BLE001
            raise VlmError(f"{type(e).__name__}: {e}") from e
