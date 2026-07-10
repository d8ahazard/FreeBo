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


def test_dock_mode_hard_blocks_ai_motion_tools_until_override(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    snap = s.snapshot()
    brain.dock_mode = True
    brain.dock_override_until = 0.0
    assert brain._motion_allowed(snap, resting=False) is False
    assert brain._tool_exclusions(snap, resting=False) >= {"drive", "dock", "undock"}
    assert brain.executor.motion_guard("ai")
    brain.grant_dock_override(30)
    assert brain._motion_allowed(snap, resting=False) is True
    assert brain.executor.motion_guard("ai") == ""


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


def test_new_persona_intents_match():
    from autobot.brain import commands
    assert commands.match("be the terminator") == "PERSONA_TERMINATOR"
    assert commands.match("talk like the terminator") == "PERSONA_TERMINATOR"
    assert commands.match("be jarvis") == "PERSONA_BUTLER"
    assert commands.match("be hal") == "PERSONA_HAL"
    assert commands.match("be samantha") == "PERSONA_SAMANTHA"
    assert commands.match("be banderas") == "PERSONA_SUAVE"


async def test_apply_persona_command_switches_setting(tmp_path):
    brain, s, _link, events = _mk_brain(tmp_path)
    await brain._apply_command("PERSONA_AGGRO", "be aggro", s.snapshot())
    assert s.personality == "aggro"
    assert any(e.get("type") == "settings" for e in events)


async def test_apply_terminator_persona_command(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    await brain._apply_command("PERSONA_TERMINATOR", "be the terminator", s.snapshot())
    assert s.personality == "terminator"


def test_all_presets_carry_a_greeting_bark():
    # The GREET fast path speaks personality.bark("greeting") with no LLM round-trip — every preset
    # (including the persona-pack ones) must have one.
    for name in personality.PRESETS:
        assert personality.get(name).bark("greeting"), f"{name} missing a greeting bark"


# ---------- GREET / FOLLOW fast paths ----------

async def test_greet_barks_and_switches_to_conversational(tmp_path):
    brain, s, _link, events = _mk_brain(tmp_path)
    s.update(talk_enabled=True, personality="terminator")
    spoken: list[str] = []

    async def _speak(text):
        spoken.append(text)

    brain._speak = _speak                          # type: ignore[method-assign]
    await brain._apply_command("GREET", "hello robot", s.snapshot())
    assert s.mode == "conversational"
    assert spoken and spoken[0] in personality.get("terminator").barks["greeting"]   # instant, in character


async def test_greet_respects_talk_gate(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)      # talk_enabled=False in the helper
    spoken: list[str] = []

    async def _speak(text):
        spoken.append(text)

    brain._speak = _speak                          # type: ignore[method-assign]
    await brain._apply_command("GREET", "hello robot", s.snapshot())
    assert spoken == []                            # silent, but still turns conversational
    assert s.mode == "conversational"


async def test_conversation_followup_bypasses_name_gate_only_inside_window(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    s.update(mode="conversational", require_name=True)
    brain._conversation_until = time.monotonic() + 30
    brain.feed_speech("what did you see in the kitchen?", "someone nearby", addressed=False)
    line = brain._heard_line(s.snapshot())
    assert line and "CONVERSATION CANDIDATE" in line
    brain._conversation_until = time.monotonic() - 1
    assert brain._heard_line(s.snapshot()) is None


def test_bargein_ordinary_speech_only_enters_active_conversation(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    s.update(mode="conversational", require_name=True)
    brain._conversation_until = time.monotonic() + 30
    brain.handle_bargein_utterance("can I interrupt for a second?")
    assert brain.ctx.heard["text"] == "can I interrupt for a second?"
    brain.ctx.heard.clear()
    brain._conversation_until = time.monotonic() - 1
    brain.handle_bargein_utterance("unrelated room speech")
    assert not brain.ctx.heard


async def test_follow_sets_command_mode_directive_and_focus(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    brain.buffer.telemetry = {"battery": 80, "charge": 0}   # not docked
    reasons: list[str] = []

    async def _reason(trigger, snap):
        reasons.append(trigger)
        return {}

    brain._reason = _reason                        # type: ignore[method-assign]
    await brain._apply_command("FOLLOW", "follow the cat", s.snapshot())
    assert s.mode == "command" and s.autonomy == "auto"
    assert "the cat" in s.directive and "respectful distance" in s.directive
    assert brain.vision_focus() == "the cat"       # eyes actively track the target
    assert reasons == ["command"]                  # the cortex is nudged immediately


async def test_follow_me_targets_the_speaker(tmp_path):
    brain, s, _link, _ev = _mk_brain(tmp_path)
    brain.buffer.telemetry = {"battery": 80, "charge": 0}

    async def _reason(trigger, snap):
        return {}

    brain._reason = _reason                        # type: ignore[method-assign]
    await brain._apply_command("FOLLOW", "follow me", s.snapshot())
    assert "person" in s.directive.lower()
    assert brain.vision_focus() == "the person to follow"


# ---------- personality style reaches EVERY brain path ----------

async def test_vlm_decide_payload_carries_style_and_full_persona(monkeypatch):
    """The VLM path answers out of character unless the personality STYLE block rides along, and pack
    personas are 300-400 chars — the client must send them whole (the service caps at 600, not 200)."""
    from autobot.brain import vlm_client

    captured: dict = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True, "action": "none", "eyes": "curious", "text": ""}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            captured["url"], captured["json"] = url, json
            return _Resp()

    monkeypatch.setattr(vlm_client.httpx, "AsyncClient", _Client)
    style = personality.get("terminator").style
    persona = "p" * 400                              # pack-persona length; must NOT be trimmed client-side
    res = await vlm_client.VlmClient(base_url="http://test").decide(
        frames_b64=[], persona=persona, style=style)
    assert res["ok"] is True
    assert captured["url"].endswith("/vlm/decide")
    assert captured["json"]["style"] == style
    assert captured["json"]["persona"] == persona


async def test_reason_vlm_passes_personality_style(tmp_path, monkeypatch):
    from autobot.brain import agent as agent_mod
    from autobot.brain.perception import Observation

    brain, s, _link, _ev = _mk_brain(tmp_path)
    s.update(personality="terminator")
    captured: dict = {}

    class _FakeVlm:
        def __init__(self, *a, **k):
            pass

        async def decide(self, **kw):
            captured.update(kw)
            return {"ok": True, "action": "none", "eyes": "", "text": ""}

    monkeypatch.setattr(agent_mod, "VlmClient", _FakeVlm)
    await brain._reason_vlm("tick", s.snapshot(), Observation(), resting=False)
    assert captured["style"] == personality.get("terminator").style


def test_omni_instruction_carries_style_block(tmp_path):
    from autobot.brain.perception import Observation

    brain, s, _link, _ev = _mk_brain(tmp_path)
    obs = Observation()
    friendly = brain._omni_instruction(s.snapshot(), obs)
    assert "React like a curious, friendly robot." in friendly   # no style delta -> old default line
    s.update(personality="terminator")
    styled = brain._omni_instruction(s.snapshot(), obs)
    assert "STYLE:" in styled and "Terminator" in styled
    assert "React like a curious, friendly robot." not in styled


def test_make_clone_ref_window_parsing():
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "make_clone_ref.py"
    spec = importlib.util.spec_from_file_location("make_clone_ref_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod._parse_window("12.5-24") == (12.5, 24.0)
    assert mod._parse_window("0-8.25") == (0.0, 8.25)
    import pytest
    for bad in ("24-12", "12", "a-b", "5-5"):
        with pytest.raises(SystemExit):
            mod._parse_window(bad)


# ---------- voice fx ----------

def test_fx_chain_selection():
    from autobot.brain import tts
    assert tts._fx_chain("none") == ""
    assert "asetrate" in tts._fx_chain("terminator")
    assert "aecho" in tts._fx_chain("terminator")
    assert tts._fx_chain("TERMINATOR") == tts._fx_chain("terminator")   # case-insensitive
    assert tts._fx_chain("bogus") == ""                                  # unknown -> passthrough
    from autobot.config import VOICE_FX_NAMES
    for name, chain in tts.FX_FILTERS.items():
        assert name in VOICE_FX_NAMES              # every chain is selectable from config (and vice versa
        if name != "none":                         # — see test_fx_names_match_config below)
            assert chain.startswith("aresample=22050")   # input-rate independent pitch trick


def test_fx_names_match_config():
    from autobot.brain import tts
    from autobot.config import VOICE_FX_NAMES
    assert set(tts.FX_FILTERS) == set(VOICE_FX_NAMES)


def test_personality_names_match_config():
    from autobot.config import PERSONALITY_NAMES
    assert set(personality.PRESETS) == set(PERSONALITY_NAMES)
