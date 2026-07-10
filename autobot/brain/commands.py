"""Voice command intents — the few spoken orders the robot ALWAYS respects.

A fast, flexible keyword/phrase matcher for the critical imperatives so they're honored instantly and
reliably (even mid-think). The cortex LLM still handles paraphrases and the long tail adaptively; this just
guarantees the important ones land. Order matters (more specific phrases first, e.g. "stop talking" -> QUIET
before plain "stop" -> STOP).

  STOP      — stop moving / halt / freeze            (always honored)
  QUIET     — shut up / be quiet / stop talking       (always honored)
  SLEEP     — go to sleep / power down / go dark       (always honored)
  SPEAK_UP  — I can't hear you / speak up / say again  (always honored)
  BACK_UP   — back up / you're stuck / reverse          (always honored)
  GREET     — "hello robot" / "hey <name>"               (always honored; speech + conversational mode only)
  EXPLORE   — go explore / wander / look around          (owner-gated)
  HOME      — go home / dock / go charge                  (owner-gated)
  FOLLOW    — follow me / follow the cat                   (owner-gated)
  COME      — come here / come to me                        (owner-gated)
  PERSONA_* — "be aggro"/"be jarvis"/"be the terminator"... personality switch (owner-gated)
"""
from __future__ import annotations

import re

# (name, always_honored, [phrase regexes]). Checked in order; first match wins.
_INTENTS: list[tuple[str, bool, list[str]]] = [
    # Personality switches come FIRST: "be quiet"-adjacent phrasings like "be nice" must not fall through
    # to fuzzier intents, and these words don't collide with ambient chatter much.
    ("PERSONA_AGGRO",    False, [r"\bbe\s+aggro\b", r"\baggro\s+mode\b", r"\bbe\s+(grumpy|salty|feisty)\b",
                                 r"\bgo\s+aggro\b"]),
    ("PERSONA_BUBBLY",   False, [r"\bbe\s+bubbly\b", r"\bbubbly\s+mode\b", r"\bbe\s+(peppy|perky|cheerful)\b",
                                 r"\bgo\s+bubbly\b"]),
    ("PERSONA_TERMINATOR", False, [r"\bbe\s+(the\s+)?terminator\b", r"\bterminator\s+mode\b",
                                   r"\btalk\s+like\s+(the\s+)?terminator\b", r"\bbe\s+arnold\b"]),
    ("PERSONA_BUTLER",   False, [r"\bbe\s+(a\s+|the\s+|my\s+)?butler\b", r"\bbe\s+jarvis\b",
                                 r"\b(butler|jarvis)\s+mode\b"]),
    ("PERSONA_HAL",      False, [r"\bbe\s+hal\b", r"\bhal\s+mode\b"]),
    ("PERSONA_SAMANTHA", False, [r"\bbe\s+samantha\b", r"\bsamantha\s+mode\b"]),
    ("PERSONA_SUAVE",    False, [r"\bbe\s+(suave|banderas|zorro)\b", r"\bsuave\s+mode\b"]),
    ("PERSONA_FRIENDLY", False, [r"\bbe\s+(nice|friendly|normal|yourself)\b", r"\bfriendly\s+mode\b",
                                 r"\bcalm\s+down\b", r"\bbe\s+cool\b"]),
    ("QUIET",    True,  [r"shut\s*up", r"be\s*quiet", r"\bquiet\b", r"\bhush\b",
                         r"stop\s*(talking|speaking|chatting)", r"that'?s\s*enough", r"\benough\b"]),
    ("SPEAK_UP", True,  [r"can'?t\s*hear\s*you", r"cannot\s*hear\s*you", r"speak\s*up", r"\blouder\b",
                         r"say\s*(that|it)\s*again", r"what\s*did\s*you\s*say", r"come\s*again"]),
    ("BACK_UP",  True,  [r"back\s*up", r"\bback\s*off\b", r"you'?re\s*stuck", r"you\s*are\s*stuck",
                         r"\breverse\b", r"get\s*unstuck", r"you'?re\s*wedged"]),
    ("SLEEP",    True,  [r"go\s*to\s*sleep", r"go\s*dark", r"power\s*(down|off)", r"shut\s*(down|yourself)",
                         r"good\s*night", r"\bgoodnight\b", r"\bsleep\s*now\b", r"take\s*a\s*nap"]),
    ("STOP",     True,  [r"stop\s*(moving|driving|right there|now)?", r"\bhalt\b", r"\bfreeze\b",
                         r"\bwhoa\b", r"hold\s*(still|on|up)", r"don'?t\s*move", r"\bstay\b"]),
    ("HOME",     False, [r"go\s*home", r"\bgo\s*to\s*your\s*(dock|charger|home)\b", r"\bdock\b",
                         r"go\s*charge", r"charge\s*yourself", r"return\s*home", r"head\s*home"]),
    # FOLLOW before COME: "follow me" is a pursue-and-keep-following order, distinct from "come here".
    ("FOLLOW",   False, [r"\bfollow\s+(me|us|him|her|them)\b", r"\bfollow\s+(the|my|that)\s+\w+",
                         r"\bfollow\b"]),
    ("COME",     False, [r"come\s*here", r"come\s*over", r"over\s*here", r"come\s*to\s*me",
                         r"\bcome\b"]),
    ("EXPLORE",  False, [r"go\s*explore", r"\bexplore\b", r"\bwander\b", r"go\s*roam", r"\broam\b",
                         r"look\s*around", r"go\s*look", r"check\s*(the\s*)?(house|place|rooms?)",
                         r"go\s*for\s*a\s*(roam|wander|walk)"]),
]

_COMPILED = [(name, always, [re.compile(p) for p in pats]) for name, always, pats in _INTENTS]

# Honored even from a non-owner when owner-only obedience is on (safety/comfort imperatives — GREET included:
# answering a hello is speech + rotate-only conversational mode, never roaming motion).
ALWAYS = {name for name, always, _ in _COMPILED if always} | {"GREET"}
# Applied immediately (low latency) rather than waiting for the reasoner to dequeue.
INSTANT = {"STOP", "QUIET", "SLEEP"}

# "Hello robot" wake greeting: a greeting word + an address (the word "robot" or the robot's actual name).
# Checked AFTER the imperative intents so "hey robot, stop" is a STOP, not a greeting.
_GREET_WORDS = re.compile(r"\b(hello|hey|hi|hiya|howdy|yo|good\s+(morning|afternoon|evening))\b")

_FOLLOW_TARGET = re.compile(r"\bfollow\s+(?:the\s+|my\s+|that\s+)?([a-z]+)")


def follow_target(text: str) -> str:
    """The spoken follow target: 'me'/'us' (the speaker) or a noun ('cat', 'dog'...). Defaults to 'me'."""
    m = _FOLLOW_TARGET.search((text or "").lower())
    return m.group(1) if m else "me"


def _greet_addressed(t: str, robot_name: str) -> bool:
    name = (robot_name or "").lower().strip()
    return ("robot" in t) or bool(name and name in t)


def match(text: str, robot_name: str = "") -> str | None:
    """Return the intent name for a spoken phrase, or None. First (most specific) match wins. `robot_name`
    only matters for GREET ("hello robot" / "hey <name>"), which is matched last so imperatives win."""
    t = (text or "").lower().strip()
    if not t:
        return None
    for name, _always, pats in _COMPILED:
        if any(p.search(t) for p in pats):
            return name
    if _GREET_WORDS.search(t) and _greet_addressed(t, robot_name):
        return "GREET"
    return None


def match_spoken(text: str, robot_name: str = "") -> str | None:
    """Intent matching for OVERHEARD (mic, non-addressed) speech. Ambient household talk is full of the
    keywords above ("stay right there!" at the cat, "come on", "that's enough") and a false STOP is a master
    inhibit — so an overheard utterance only counts as a robot command when it plausibly addresses the robot:
    it contains the robot's name, or it is a short imperative (<= 4 words, how people actually command a
    robot: "stop", "freeze", "go charge"). Typed/dashboard input should keep using `match()` (always trusted)."""
    t = (text or "").lower().strip()
    if not t:
        return None
    name = (robot_name or "").lower().strip()
    if not ((name and name in t) or len(t.split()) <= 4):
        return None
    return match(t, robot_name)
