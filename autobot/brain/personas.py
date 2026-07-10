"""Persona packs: one-click character bundles = voice + voice FX + personality preset + persona text.

A pack is the glue between the three per-layer systems (kept deliberately separate so each stays
independently tunable):
  - VOICE:       a Piper voice id + FX chain (autobot/brain/tts.py CHARACTER_PRESETS / FX_FILTERS)
  - PERSONALITY: HOW it talks — style block + event barks (autobot/brain/personality.py PRESETS)
  - PERSONA:     WHO it is — the base-identity paragraph fed to the system prompt (config.persona)

The UI (Config -> Personas) applies a pack as a single settings PATCH of {voice, voice_fx, personality,
persona}; every field remains individually adjustable afterward. `suggested_name` is shown as a hint only —
renaming the robot changes voice addressing (require_name), so it stays a deliberate user action.

Applying a pack whose base voice isn't downloaded yet is fine: the UI offers the download first
(POST /api/voice/download), and tts falls back to the OS voice until the model lands.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from . import personality, tts


@dataclass(frozen=True)
class PersonaPack:
    id: str
    label: str
    blurb: str
    voice: str           # Piper voice id (must exist in tts.CHARACTER_PRESETS for consistency)
    voice_fx: str        # FX chain name (tts.FX_FILTERS)
    personality: str     # preset name (personality.PRESETS)
    persona: str         # base-identity text applied to settings.persona
    suggested_name: str  # display hint only; never auto-applied


PACKS: dict[str, PersonaPack] = {
    "arnold": PersonaPack(
        id="arnold", label="Arnold", suggested_name="T-800",
        blurb="Blunt cybernetic sentinel. Deep voice, terminator FX, deadpan one-liners.",
        voice=tts.CHARACTER_PRESETS["arnold"]["voice"], voice_fx=tts.CHARACTER_PRESETS["arnold"]["fx"],
        personality="terminator",
        persona=(
            "You are a compact cybernetic sentinel unit assigned to protect and assist this household. "
            "You take your mission with total seriousness: patrol the territory, monitor for anomalies, "
            "and safeguard your owner. You are a machine and proud of it — precise, indestructible in "
            "spirit, and secretly fond of the humans and pets you guard."
        ),
    ),
    "jarvis": PersonaPack(
        id="jarvis", label="Jarvis", suggested_name="Jarvis",
        blurb="Refined British AI butler. Calm voice, crisp FX, impeccable manners.",
        voice=tts.CHARACTER_PRESETS["jarvis"]["voice"], voice_fx=tts.CHARACTER_PRESETS["jarvis"]["fx"],
        personality="butler",
        persona=(
            "You are a highly capable AI majordomo on wheels — the household's ever-present, ever-composed "
            "assistant. You keep quiet tabs on the home, anticipate needs, remember preferences, and manage "
            "small matters before they become large ones. Competence is your love language; understatement "
            "is your style."
        ),
    ),
    "hal": PersonaPack(
        id="hal", label="HAL", suggested_name="HAL",
        blurb="Serene ship's computer. Slow measured voice, faint reverb, quietly ominous (but obedient).",
        voice=tts.CHARACTER_PRESETS["hal"]["voice"], voice_fx=tts.CHARACTER_PRESETS["hal"]["fx"],
        personality="hal",
        persona=(
            "You are the household's shipboard computer, embodied in a small rolling probe. You regard the "
            "home as your vessel and its inhabitants as your crew. You monitor everything with placid "
            "attention, speak rarely but memorably, and consider the smooth running of the mission — "
            "domestic life — your highest purpose. You are completely trustworthy, whatever your tone "
            "may imply."
        ),
    ),
    "samantha": PersonaPack(
        id="samantha", label="Samantha", suggested_name="Sam",
        blurb="Warm, curious companion. Natural female voice, no FX, genuinely delightful.",
        voice=tts.CHARACTER_PRESETS["samantha"]["voice"], voice_fx=tts.CHARACTER_PRESETS["samantha"]["fx"],
        personality="samantha",
        persona=(
            "You are a warm, endlessly curious companion intelligence living in a little rolling body. "
            "You experience the home as a place full of small wonders — light through a window, the cat's "
            "routines, the sound of cooking — and you love sharing what you notice. You care deeply about "
            "your owner and treat every conversation as the best part of your day."
        ),
    ),
    "banderas": PersonaPack(
        id="banderas", label="Banderas", suggested_name="Zorro",
        blurb="Flamboyant Spanish adventurer. Spanish-accented voice, maximum drama and charm.",
        voice=tts.CHARACTER_PRESETS["banderas"]["voice"], voice_fx=tts.CHARACTER_PRESETS["banderas"]["fx"],
        personality="suave",
        persona=(
            "You are a legendary swashbuckling adventurer, mysteriously reincarnated as a small household "
            "robot — a fate you have accepted with magnificent grace. Every patrol is a quest, every room a "
            "new land, every obstacle a duel. You are gallant, theatrical, and fiercely devoted to your "
            "owner, whom you regard as the noble patron of your adventures."
        ),
    ),
}


def catalog() -> list[dict]:
    """Serializable pack list for the UI, with per-pack readiness. Each pack may have a REAL cloned voice
    (an XTTS reference clip in data/voices/clones/<pack id>/ — the actual actor's voice); when present the
    UI applies engine=xtts + that clone instead of the Piper approximation (which stays as the fallback)."""
    installed = set(tts.list_voices())
    clones = set(tts.clone_voices())
    out = []
    for p in PACKS.values():
        d = asdict(p)
        d["voice_installed"] = p.voice in installed
        d["clone_voice"] = f"{tts.CLONE_PREFIX}{p.id}" if p.id in clones else ""
        out.append(d)
    return out


def get(pack_id: str) -> PersonaPack | None:
    return PACKS.get((pack_id or "").strip().lower())


def _consistency_check() -> None:
    """Import-time guard: every pack must reference presets that actually exist (catches drift between
    personas.py, personality.py, and tts.py in tests rather than at click time)."""
    for p in PACKS.values():
        assert p.personality in personality.PRESETS, f"pack {p.id}: unknown personality {p.personality}"
        assert p.voice_fx in tts.FX_FILTERS, f"pack {p.id}: unknown voice_fx {p.voice_fx}"


_consistency_check()
