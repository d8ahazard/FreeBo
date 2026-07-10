"""Games skill — directive wiring only. A game must be nothing but existing machinery: a spoken kickoff
(through the unified speech path), command mode + a directive, a vision focus, and a pursue voice-intent.
There is NO new motion path (see docs/SAFETY.md)."""
from __future__ import annotations

from autobot.brain.safety import SafetyFloor
from autobot.brain.skills.base import SkillContext
from autobot.brain.skills.games import GAMES, GamesSkill
from autobot.robot.mock_link import MockRobotLink
from conftest import settings


class _FakeSpeech:
    def __init__(self):
        self.spoken: list[str] = []

    async def speak(self, text, *, check_say=False, safety=None):
        self.spoken.append(text)
        return {"ok": True}


class _FakeBehavior:
    def __init__(self):
        self.intents: list[tuple] = []
        self.cleared = 0

    def set_voice_intent(self, kind, seconds=0.0, detail=""):
        self.intents.append((kind, seconds, detail))

    def clear_voice_intent(self):
        self.cleared += 1


class _FakeExecutor:
    def __init__(self):
        self.breaker_resets = 0

    def reset_breaker(self):
        self.breaker_resets += 1


async def _noop(_ev):
    return None


def _ctx():
    s = settings(talk_enabled=True, autonomy="manual", mode="conversational")
    focus: list[str] = []
    ctx = SkillContext(link=MockRobotLink(), settings=s, safety=SafetyFloor(), memory=None, identity=None,
                       emit=_noop, speech=_FakeSpeech(), behavior=_FakeBehavior(),
                       set_vision_focus=focus.append)
    ctx.executor = _FakeExecutor()
    return ctx, s, focus


def _tools(sk, ctx):
    return {td.schema["function"]["name"]: td for td in sk.tools(ctx)}


async def test_hide_and_seek_wiring():
    ctx, s, focus = _ctx()
    sk = GamesSkill()
    tools = _tools(sk, ctx)
    assert tools["play_game"].authority == "anyone" and tools["stop_game"].authority == "anyone"

    res = await tools["play_game"].handler({"game": "hide_and_seek", "player": "Dave"})
    assert res["ok"] is True and res["game"] == "hide_and_seek"
    # Kickoff (the countdown = the head start) was spoken BEFORE command mode armed.
    assert ctx.speech.spoken and "ten" in ctx.speech.spoken[0].lower()
    assert s.mode == "command" and s.autonomy == "auto"
    assert "HIDE AND SEEK" in s.directive and "Dave" in s.directive
    assert focus and "Dave" in focus[-1]                    # eyes pointed at the hider
    assert ctx.behavior.intents[-1][0] == "pursue"          # ordinary pursue machinery, no new motion path
    assert ctx.executor.breaker_resets == 1
    assert sk.active_game == "hide_and_seek"
    assert "hide_and_seek" in sk.system_prompt_fragment(ctx)   # cortex is told which game is live


async def test_red_light_green_light_wiring():
    ctx, s, focus = _ctx()
    sk = GamesSkill()
    res = await _tools(sk, ctx)["play_game"].handler({"game": "red_light_green_light"})
    assert res["ok"] is True
    assert "RED LIGHT, GREEN LIGHT" in s.directive
    assert "the person you're playing with" in s.directive     # blank player -> generic target
    assert s.mode == "command"


async def test_unknown_game_is_rejected_without_side_effects():
    ctx, s, focus = _ctx()
    res = await _tools(GamesSkill(), ctx)["play_game"].handler({"game": "calvinball"})
    assert res["ok"] is False and "calvinball" not in s.directive
    assert s.mode == "conversational" and ctx.speech.spoken == [] and focus == []


async def test_stop_game_resets_everything():
    ctx, s, focus = _ctx()
    sk = GamesSkill()
    tools = _tools(sk, ctx)
    await tools["play_game"].handler({"game": "hide_and_seek"})
    res = await tools["stop_game"].handler({})
    assert res["ok"] is True and res["stopped"] == "hide_and_seek"
    assert sk.active_game == "" and s.mode == "conversational" and s.directive == ""
    assert focus[-1] == ""                                  # vision focus cleared
    assert ctx.behavior.cleared == 1


async def test_stop_game_when_nothing_is_running():
    ctx, _s, _focus = _ctx()
    res = await _tools(GamesSkill(), ctx)["stop_game"].handler({})
    assert res["ok"] is True and res["stopped"] == "nothing"


def test_games_skill_is_registered():
    from autobot.brain.skills.registry import build_default_skills
    assert any(isinstance(sk, GamesSkill) for sk in build_default_skills())
    assert set(GAMES) == {"hide_and_seek", "red_light_green_light"}
