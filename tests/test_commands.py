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


# ---------- GREET ("hello robot" / "hey <name>") ----------

def test_greet_matches_hello_robot_and_name():
    assert commands.match("hello robot") == "GREET"
    assert commands.match("hey robot") == "GREET"
    assert commands.match("good morning robot") == "GREET"
    assert commands.match("hello freebo", "FreeBo") == "GREET"
    assert commands.match("hiya freebo, how are you", "FreeBo") == "GREET"


def test_greet_requires_an_address():
    # A greeting word alone (people greeting EACH OTHER) must not wake the robot.
    assert commands.match("hello there") is None
    assert commands.match("hey everyone, dinner!") is None
    assert commands.match("hello freebo") is None      # name unknown -> not addressed


def test_greet_never_swallows_imperatives():
    # GREET is matched LAST: "hey robot, stop" is a STOP, not a hello.
    assert commands.match("hey robot, stop") == "STOP"
    assert commands.match("hello robot, be quiet") == "QUIET"
    assert commands.match("hey freebo go home", "FreeBo") == "HOME"


def test_greet_is_always_honored_but_not_instant():
    assert "GREET" in commands.ALWAYS      # answering a hello is speech + rotate-only, never roaming
    assert "GREET" not in commands.INSTANT


def test_greet_via_spoken_path():
    # Contains the robot's name -> passes the ambient gate even as a longer sentence.
    assert commands.match_spoken("well hello there freebo my little friend", "FreeBo") == "GREET"
    assert commands.match_spoken("hello robot") == "GREET"     # short imperative-length utterance


# ---------- FOLLOW ----------

def test_follow_matches_and_come_still_wins_come_here():
    assert commands.match("follow me") == "FOLLOW"
    assert commands.match("follow the cat") == "FOLLOW"
    assert commands.match("follow him around please") == "FOLLOW"
    assert commands.match("come here") == "COME"       # not swallowed by FOLLOW


def test_follow_target_parsing():
    assert commands.follow_target("follow me") == "me"
    assert commands.follow_target("follow the cat") == "cat"
    assert commands.follow_target("follow my dog") == "dog"
    assert commands.follow_target("please follow that person") == "person"
    assert commands.follow_target("follow") == "me"    # no target -> the speaker
