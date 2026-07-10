"""Voice-command matching: typed input is fully trusted; overheard mic speech is gated so ambient
household talk (people talking to each other / the cat) can't trip a master STOP or steal the behavior."""
from __future__ import annotations

from autobot.brain import commands


def test_typed_match_is_unchanged():
    assert commands.match("stop") == "STOP"
    assert commands.match("please stop moving right now") == "STOP"
    assert commands.match("go explore the kitchen") == "EXPLORE"
    assert commands.match("hello there") is None


def test_spoken_short_imperatives_still_work():
    assert commands.match_spoken("stop") == "STOP"
    assert commands.match_spoken("freeze!") == "STOP"
    assert commands.match_spoken("go charge") == "HOME"
    assert commands.match_spoken("be quiet") == "QUIET"


def test_spoken_ambient_sentences_do_not_command():
    # These all contain trigger words but are clearly not addressed to the robot (July 9: a "stay"
    # yelled at the cat master-stopped the robot for an hour).
    assert commands.match_spoken("stay right there you little monster, I mean it") is None
    assert commands.match_spoken("I told him to stop leaving the door open all the time") is None
    assert commands.match_spoken("come on guys, dinner is getting cold, let's go") is None


def test_spoken_name_addressed_long_sentence_matches():
    assert commands.match_spoken("freebo, would you please stop moving now", "FreeBo") == "STOP"
    assert commands.match_spoken("hey freebo go explore the living room for me", "FreeBo") == "EXPLORE"


def test_spoken_empty_and_no_name():
    assert commands.match_spoken("") is None
    assert commands.match_spoken("would you please stop moving now", "") is None
