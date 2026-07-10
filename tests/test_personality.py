"""Personalities, charge breakout, and voice FX.

- personality presets: STYLE prompt injection + event barks (rate-limited, talk-gated)
- _break_from_dock: a user command pulls the robot off the charger UNLESS battery is low
- undock tool availability while resting (the docked cortex must be able to comply with "go do X")
- tts voice_fx: named ffmpeg chains selected from config
"""
from __future__ import annotations

import time

from autobot.brain import personality
from conftest import settings


# ---------- presets ----------

def test_get_falls_back_to_friendly():
    assert personality.get("aggro").name == "aggro"
    assert personality.get("nope").name == "friendly"
    assert personality.get("").name == "friendly"
    assert personality.get(None).name == "friendly"    # type: ignore[arg-type]


def test_presets_carry_barks_for_core_events():
    for name in ("friendly", "bubbly", "aggro"):
        p = personality.get(name)
        for event in ("bump", "stuck", "undock", "low_battery"):
            assert p.bark(event), f"{name} missing a {event} bark"


def test_aggro_swears_friendly_does_not():
    swears = ("fuck", "shit", "damn", "bitch", "hell")
    aggro = " ".join(line for lines in personality.get("aggro").barks.values() for line in lines).lower()
    friendly = " ".join(line for lines in personality.get("friendly").barks.values() for line in lines).lower()
    assert any(w in aggro for w in swears)
    assert not any(w in friendly for w in swears)


# ---------- Barker rate limiting ----------

def test_barker_global_and_per_event_gaps():
    b = personality.Barker(min_gap_s=0.05, per_event_gap_s=10.0)
    assert b.pick("aggro", "bump")            # first fires
    assert b.pick("aggro", "bump") == ""      # immediate repeat blocked (global gap)
    time.sleep(0.06)
    assert b.pick("aggro", "bump") == ""      # same event still blocked (per-event gap)
    assert b.pick("aggro", "stuck")           # different event allowed after the global gap


def test_barker_unknown_event_never_consumes_budget():
    b = personality.Barker(min_gap_s=0.0, per_event_gap_s=0.0)
    assert b.pick("friendly", "no_such_event") == ""
    assert b.pick("friendly", "bump")


# ---------- config validation ----------

def test_config_validates_personality_and_voice_fx():
    s = settings()
    assert s.personality == "friendly" and s.voice_fx == "none"
    assert s.update(personality="aggro") == ["personality"]
    assert s.update(personality="klingon") == []          # unknown preset rejected
    assert s.personality == "aggro"
    assert s.update(voice_fx="terminator") == ["voice_fx"]
    assert s.update(voice_fx="autotune") == []            # unknown fx rejected
    assert s.voice_fx == "terminator"


# ---------- prompt injection + brain-level behavior ----------

def _mk_brain(tmp_path, emit=None):
    from autobot.brain.agent import AgentBrain
    from autobot.brain.identity import Identity
    from autobot.brain.memory import Memory
    from autobot.robot.mock_link import MockRobotLink

    events: list[dict] = []

    async def _emit(ev):
        events.append(ev)

    link = MockRobotLink()
    s = settings(setup_complete=True, autonomy="auto", allow_motion=True, allow_think=True,
                 allow_video=True, talk_enabled=False, mode="explore")
    brain = AgentBrain(s, emit or _emit, link, Memory(base_dir=str(tmp_path / "mem")),
                       Identity(emit=lambda _ev: None))
    return brain, s, link, events


def test_style_block_injected_for_aggro_only(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    friendly_prompt = brain.build_system_prompt(s.snapshot())
    assert "STYLE:" not in friendly_prompt        # friendly = no style delta
    s.update(personality="aggro")
    aggro_prompt = brain.build_system_prompt(s.snapshot())
    assert "STYLE:" in aggro_prompt and "swear" in aggro_prompt


async def test_bark_is_talk_gated(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    spoken: list[str] = []

    async def _speak(text):
        spoken.append(text)

    brain._speak = _speak                          # type: ignore[method-assign]
    s.update(personality="aggro", talk_enabled=False)
    await brain._bark("bump", s.snapshot())
    assert spoken == []                            # talk off -> silent
    s.update(talk_enabled=True)
    await brain._bark("bump", s.snapshot())
    assert len(spoken) == 1
    await brain._bark("bump", s.snapshot())        # rate-limited (global + per-event gaps)
    assert len(spoken) == 1


# ---------- charge breakout ----------

async def test_break_from_dock_not_docked_is_a_noop(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    brain.buffer.telemetry = {"battery": 80, "charge": 0}
    res = await brain._break_from_dock(s.snapshot(), "test")
    assert res["ok"] is True and res["handled"] is False


async def test_break_from_dock_healthy_battery_undocks(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    await brain.enter_dock_mode("test park")
    brain.buffer.telemetry = {"battery": 60, "charge": 1}
    res = await brain._break_from_dock(s.snapshot(), "told to explore")
    assert res["ok"] is True and res["handled"] is True and res.get("undocked") is True
    assert brain.dock_mode is False                # freed for the very next decision


async def test_break_from_dock_low_battery_refuses(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    await brain.enter_dock_mode("test park")
    brain.buffer.telemetry = {"battery": 18, "charge": 1}   # below max(autodock 15 + 10, 25) = 25
    res = await brain._break_from_dock(s.snapshot(), "told to explore")
    assert res["ok"] is False and res["handled"] is True
    assert brain.dock_mode is True                 # stays parked on the charger
    assert "too low" in res["error"]


async def test_break_from_dock_unknown_battery_is_not_low(tmp_path):
    # Fail-operational: an explicit user command wins when we can't PROVE the battery is low.
    brain, s, _link, _ev = _mk_brain(tmp_path)
    await brain.enter_dock_mode("test park")
    brain.buffer.telemetry = {"charge": 1}
    res = await brain._break_from_dock(s.snapshot(), "test")
    assert res["ok"] is True and brain.dock_mode is False


def test_tool_exclusions_keep_undock_while_docked_and_healthy(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    snap = s.snapshot()
    brain.buffer.telemetry = {"battery": 60, "charge": 1}
    excl = brain._tool_exclusions(snap, resting=True)
    assert "drive" in excl and "dock" in excl      # roaming stays off while parked
    assert "undock" not in excl                    # ...but the cortex CAN leave the dock to comply
    brain.buffer.telemetry = {"battery": 18, "charge": 1}
    excl = brain._tool_exclusions(snap, resting=True)
    assert "undock" in excl                        # low battery -> no way off the charger


def test_undock_threshold_env_override(tmp_path, monkeypatch):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    snap = s.snapshot()
    assert brain._undock_low_threshold(snap) == 25   # max(autodock 15 + 10, 25)
    monkeypatch.setenv("AUTOBOT_MIN_UNDOCK_PCT", "40")
    assert brain._undock_low_threshold(snap) == 40


# ---------- personality voice commands ----------

def test_personality_intents_match():
    from autobot.brain import commands
    assert commands.match("be aggro") == "PERSONA_AGGRO"
    assert commands.match("be bubbly please") == "PERSONA_BUBBLY"
    assert commands.match("be nice") == "PERSONA_FRIENDLY"
    assert commands.match("be quiet") == "QUIET"     # must NOT be swallowed by the persona intents


async def test_apply_persona_command_switches_setting(tmp_path):
    brain, s, _link, events = _mk_brain(tmp_path)
    await brain._apply_command("PERSONA_AGGRO", "be aggro", s.snapshot())
    assert s.personality == "aggro"
    assert any(e.get("type") == "settings" for e in events)


# ---------- voice fx ----------

def test_fx_chain_selection():
    from autobot.brain import tts
    assert tts._fx_chain("none") == ""
    assert "asetrate" in tts._fx_chain("terminator")
    assert "aecho" in tts._fx_chain("terminator")
    assert tts._fx_chain("TERMINATOR") == tts._fx_chain("terminator")   # case-insensitive
    assert tts._fx_chain("bogus") == ""                                  # unknown -> passthrough
    for name, chain in tts.FX_FILTERS.items():
        assert name in ("none", "terminator", "chipmunk", "demon")
        if name != "none":
            assert chain.startswith("aresample=22050")   # input-rate independent pitch trick


def test_fx_names_match_config():
    from autobot.brain import tts
    from autobot.config import VOICE_FX_NAMES
    assert set(tts.FX_FILTERS) == set(VOICE_FX_NAMES)


def test_personality_names_match_config():
    from autobot.config import PERSONALITY_NAMES
    assert set(personality.PRESETS) == set(PERSONALITY_NAMES)
