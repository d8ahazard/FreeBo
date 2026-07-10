"""Games skill — hide-and-seek and other games, built entirely on EXISTING behavior machinery.

A game is just a themed `command`-mode directive plus a vision focus: `play_game` speaks the kickoff line,
sets the directive (the rules, written for the cortex), and points the eyes at the target. Seeking then runs
through the normal pursue path — behavior scope, ActionExecutor clamps, and the safety floor are completely
unchanged (there is NO new motion path; see docs/SAFETY.md). Purely conversational games (20 questions,
riddles, trivia) need no tool at all — the prompt fragment tells the cortex to just play them in chat.
"""
from __future__ import annotations

from .base import Skill, SkillContext, ToolDef, fn_schema

GAMES = ("hide_and_seek", "red_light_green_light")

_HIDE_AND_SEEK_KICKOFF = (
    "Okay, hide and seek! I'll count to ten. One... two... three... four... five... six... seven... "
    "eight... nine... ten! Ready or not, here I come!"
)

_HIDE_AND_SEEK_DIRECTIVE = (
    "You are playing HIDE AND SEEK — you are the seeker looking for {target}. Search the home room by room: "
    "scan by turning, peek around furniture and through doorways, and check hiding spots. The moment you SEE "
    "them (a person in your view or a recognized face), announce loudly that you found them and celebrate. "
    "If you can't find them after a thorough search, say you give up and ask them to come out."
)

_RED_LIGHT_DIRECTIVE = (
    "You are playing RED LIGHT, GREEN LIGHT with {target}. Rules: when you hear 'green light', take ONE "
    "short step toward them. When you hear 'red light', FREEZE immediately and don't move until the next "
    "'green light'. Narrate playfully. When you reach them, declare victory. If they say the game is over, "
    "stop playing and go back to what you were doing."
)


class GamesSkill(Skill):
    name = "games"

    def __init__(self) -> None:
        self.active_game: str = ""

    def system_prompt_fragment(self, ctx: SkillContext) -> str:
        frag = ("GAMES: you love playing games. For purely conversational games (20 questions, riddles, "
                "trivia, 'guess the animal') just play along in chat — no tool needed, keep score out loud, "
                "be a fun opponent. For physical games call `play_game` ('hide_and_seek' when someone wants "
                "to hide, 'red_light_green_light' for the freeze game) and `stop_game` when the game ends.")
        if self.active_game:
            frag += f" You are CURRENTLY playing {self.active_game} — follow its rules in your directive."
        return frag

    def tools(self, ctx: SkillContext) -> list[ToolDef]:
        return [
            ToolDef(fn_schema("play_game", "Start a physical game. hide_and_seek: you count to ten out loud, then seek whoever hid. red_light_green_light: you advance on 'green light' and freeze on 'red light'.", {
                "type": "object",
                "properties": {
                    "game": {"type": "string", "enum": list(GAMES)},
                    "player": {"type": "string", "description": "Who you're playing with (a name, or blank for 'the person')."},
                },
                "required": ["game"],
            }), self._make_play(ctx), authority="anyone"),
            ToolDef(fn_schema("stop_game", "End the current game and go back to normal behavior.",
                              {"type": "object", "properties": {}}),
                    self._make_stop(ctx), authority="anyone"),
        ]

    def _make_play(self, ctx: SkillContext):
        async def h(a: dict) -> dict:
            game = str(a.get("game", "")).strip()
            if game not in GAMES:
                return {"ok": False, "error": f"game must be one of {GAMES}"}
            target = str(a.get("player", "")).strip() or "the person you're playing with"
            if game == "hide_and_seek":
                directive = _HIDE_AND_SEEK_DIRECTIVE.format(target=target)
                kickoff = _HIDE_AND_SEEK_KICKOFF
                focus = f"{target} hiding (a person peeking out or partly visible)"
            else:
                directive = _RED_LIGHT_DIRECTIVE.format(target=target)
                kickoff = "Green light, red light — let's play! Say green light when you're ready."
                focus = target
            # The countdown IS the head start: one long utterance through the unified speech path (talk
            # gating applies), spoken before command mode arms so the seeker doesn't move while counting.
            if ctx.speech is not None:
                await ctx.speech.speak(kickoff, check_say=True, safety=ctx.safety)
            ctx.settings.update(mode="command", directive=directive, autonomy="auto")
            if ctx.set_vision_focus is not None:
                ctx.set_vision_focus(focus)
            if ctx.behavior is not None:
                ctx.behavior.set_voice_intent("pursue", seconds=600.0, detail=f"playing {game}")
            if getattr(ctx, "executor", None) is not None:
                ctx.executor.reset_breaker()
            self.active_game = game
            return {"ok": True, "game": game, "player": target}
        return h

    def _make_stop(self, ctx: SkillContext):
        async def h(a: dict) -> dict:
            was = self.active_game
            self.active_game = ""
            ctx.settings.update(mode="conversational", directive="")
            if ctx.set_vision_focus is not None:
                ctx.set_vision_focus("")
            if ctx.behavior is not None:
                ctx.behavior.clear_voice_intent()
            return {"ok": True, "stopped": was or "nothing"}
        return h
