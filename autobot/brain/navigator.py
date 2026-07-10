"""Deterministic navigator — the robot's "midbrain/cerebellum" for routine wandering.

Why this exists: making a slow text LLM (the cortex) decide every single step over a prose caption is
unreliable and laggy — it spins, hesitates, or mis-formats its move. Real animals don't deliberate with the
cortex about each step; a lower center handles "open space -> go, wall -> turn, something looming -> back off"
reflexively, and only escalates to the cortex for goals/conversation/memory.

So this module turns the VLM eyes' scene description (which already calls out where the open floor and the
close obstacles are) PLUS the CPU reflex signals (looming / motion-confirm "blocked") into a single coarse
move — forward | left | right | back | stop — with NO model call. It is pure CPU + regex, fast every tick.
The CPU signals have veto power: if something is looming or the last forward step got us nowhere, we back up
or turn regardless of what the caption says.

The agent maps the chosen action to the cerebellum (locomotion.py) which owns the actual deadband-aware,
camera-confirmed magnitudes. This module never touches the robot directly.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Words that indicate an opening vs. an obstruction near a named direction.
_OPEN = ("open", "clear", "empty", "floor", "space", "doorway", "door", "hallway", "path", "opening",
         "passage", "room", "ahead is open", "free")
_BLOCK = ("wall", "blocked", "obstacle", "obstruction", "close", "near", "right in front", "cluttered",
          "clutter", "furniture", "table", "chair", "box", "shelf", "couch", "cabinet", "barrier",
          "too close", "directly ahead", "dead end", "corner")
_CLOSE_AHEAD = re.compile(
    r"(too close|right in front|directly ahead|close ahead|wall ahead|obstacle ahead|blocked ahead|"
    r"very close|dead ?end|nose to|inches from|about to (?:hit|bump))", re.I)

_DIRS = {
    "left": ("left", "to the left", "on the left", "left side"),
    "right": ("right", "to the right", "on the right", "right side"),
    "center": ("center", "ahead", "in front", "straight", "forward", "middle", "centre"),
}

# Structured tokens from the v2 PERCEIVE prompt: `PATHS: left=open center=partial right=blocked`,
# `NEAREST: chair, very close (under 0.5m)`, and the whole-frame `BADFRAME` sentinel. Deterministic parse
# first; the sentiment scorer below stays as the fallback for free-text captions (older prompt / VLM drift).
_TOK_SCORE = {"open": 1.0, "partial": 0.0, "blocked": -1.0}
# 'partially'/'partial' both accepted — the VLM drifts into adverbs ("center=partially blocked by outlet").
_PATH_TOK = re.compile(r"\b(left|center|centre|right)\s*=\s*(open|partial(?:ly)?|blocked)\b", re.I)
_NEAREST_RE = re.compile(r"^\s*nearest\s*:\s*(.+)$", re.I | re.M)
# Negations on the NEAREST line ("nothing very close", "none") must not read as an obstacle.
_NEAR_NEG = re.compile(r"\b(none|nothing|no obstacle|clear)\b", re.I)
_BADFRAME_RE = re.compile(r"\bBADFRAME\b")


def _near_close(near: str) -> bool:
    return ("touching" in near or "very close" in near) and not _NEAR_NEG.search(near)


def strip_badframe(caption: str) -> tuple[str, bool]:
    """Handle the eyes' BADFRAME sentinel, tolerating a hedging VLM: if the reply is essentially JUST the
    sentinel -> ('', True). If the model said BADFRAME but then described a real scene anyway (observed with
    wall close-ups), the description is the useful part — strip the token and keep the rest ('', False is
    never returned with text). Returns (usable_caption, is_badframe)."""
    text = (caption or "").strip()
    if not _BADFRAME_RE.search(text):
        return text, False
    rest = _BADFRAME_RE.sub("", text).strip()
    if len(rest) < 40:
        return "", True
    return rest, False


@dataclass
class Clearance:
    left: float = 0.0      # -1 blocked .. +1 wide open
    center: float = 0.0
    right: float = 0.0
    close_ahead: bool = False
    badframe: bool = False   # the eyes said the frame itself was garbage — treat as NO caption
    structured: bool = False # parsed from PATHS tokens (trustworthy) vs. free-text sentiment (fuzzy)
    raw: str = ""

    def best_side(self) -> str:
        return "left" if self.left >= self.right else "right"


_DEPTH_SCORE = {"open": 1.0, "partial": 0.0, "blocked": -1.0}


def from_depth(c: dict) -> Clearance:
    """Build a Clearance from the eyes service's /vlm/clearance response — MEASURED monocular-depth geometry
    for the current frame, not a language model's guess, so it is always `structured`. Raises on malformed
    input (missing/unknown direction values); callers treat that as no clearance available."""
    cl = Clearance(structured=True,
                   left=_DEPTH_SCORE[str(c["left"])],
                   center=_DEPTH_SCORE[str(c["center"])],
                   right=_DEPTH_SCORE[str(c["right"])],
                   raw=f"depth nearest={c.get('nearest_m')}m")
    cl.close_ahead = bool(c.get("close_ahead")) or cl.center <= -0.5
    return cl


def _score_window(text: str, around: int, terms: tuple[str, ...]) -> float:
    """Net open-vs-block sentiment in a +/-`around`-char window of each mention of any `terms` word."""
    low = text.lower()
    score = 0.0
    hits = 0
    for term in terms:
        start = 0
        while True:
            k = low.find(term, start)
            if k < 0:
                break
            start = k + len(term)
            hits += 1
            w = low[max(0, k - around): k + len(term) + around]
            if any(o in w for o in _OPEN):
                score += 1.0
            if any(b in w for b in _BLOCK):
                score -= 1.0
    if hits == 0:
        return 0.0
    return max(-1.0, min(1.0, score / hits))


def parse_clearance(caption: str) -> Clearance:
    """Read the VLM scene description into a coarse left/center/right openness + close-ahead flag.

    Structured first: the v2 prompt asks for `PATHS: left=open|partial|blocked ...` plus a `NEAREST:` distance
    line, which parse deterministically. `BADFRAME` (the eyes flagging a garbled frame) yields a Clearance
    marked `badframe` — callers must treat that as NO caption, never as 'blocked'. If no structured tokens are
    present, fall back to sentiment scoring near each direction word (free-text tolerant)."""
    text, bad = strip_badframe(caption)
    if bad:
        return Clearance(raw="BADFRAME", badframe=True)
    if not text:
        return Clearance(raw="")
    c = Clearance(raw=text[:200])
    toks: dict[str, float] = {}
    for m in _PATH_TOK.finditer(text):
        d = m.group(1).lower()
        d = "center" if d == "centre" else d
        if d in toks:
            continue   # first match wins — the VLM sometimes echoes the prompt's example line at the end
        tok = m.group(2).lower()
        toks[d] = _TOK_SCORE["partial" if tok.startswith("partial") else tok]
    if toks:
        c.structured = True
        c.left = toks.get("left", 0.0)
        c.center = toks.get("center", 0.0)
        c.right = toks.get("right", 0.0)
        m = _NEAREST_RE.search(text)
        near = m.group(1).lower() if m else ""
        c.close_ahead = _near_close(near) or c.center <= -0.5
        return c
    # Fallback: sentiment scoring. If a `PATHS:` line exists, score ONLY that line — otherwise words from
    # other lines bleed into the direction windows (a NEAREST "…near…" was zeroing an "open center").
    m = re.search(r"^\s*paths\s*:\s*(.+)$", text, re.I | re.M)
    scope = m.group(1) if m else text
    c.left = _score_window(scope, 28, _DIRS["left"])
    c.center = _score_window(scope, 28, _DIRS["center"])
    c.right = _score_window(scope, 28, _DIRS["right"])
    nm = _NEAREST_RE.search(text)
    near = nm.group(1).lower() if nm else ""
    c.close_ahead = bool(_CLOSE_AHEAD.search(scope)) or _near_close(near) or c.center <= -0.5
    # If the caption says nothing directional but mentions a clear/open scene generally, treat center as open.
    if c.left == 0.0 and c.center == 0.0 and c.right == 0.0:
        low = scope.lower()
        if any(o in low for o in ("open", "clear", "empty", "spacious")) and not any(b in low for b in _BLOCK):
            c.center = 0.6
    return c


@dataclass
class NavMove:
    action: str   # forward | left | right | back | stop
    reason: str


def choose(clear: Clearance, *, blocked_ahead: bool, looming: bool, last_dir: str = "right",
           backed_up_last: bool = False, fresh_look: bool = True) -> NavMove:
    """Pick the next coarse move. CPU reflexes (looming / confirmed-blocked) override the caption.

    Priority:
      1. Looming / very-close: back up once (if we didn't just back up), else turn toward the open side.
      2. Confirmed-blocked forward (the wall protocol): back up first, THEN turn toward the open side —
         don't pivot while pressed against the obstacle.
      3. Open center AND a fresh look: go forward. `fresh_look=False` means the caption is stale/missing/
         BADFRAME or a re-look is required after a stuck verdict — NEVER drive forward blind; turn instead
         (turning is how the robot re-acquires vision).
      4. Center not open: turn toward whichever side is more open (alternate on a tie to avoid spin loops).
    """
    other = "left" if last_dir == "right" else "right"

    if looming or clear.close_ahead:
        if not backed_up_last:
            return NavMove("back", "something close ahead — backing up to make room")
        side = clear.best_side()
        if clear.left == clear.right:
            side = other
        return NavMove(side, f"still close after backing up — turning {side} toward more open space")

    if blocked_ahead:
        if not backed_up_last:
            return NavMove("back", "I ran into something — backing away from it")
        side = clear.best_side()
        if clear.left == clear.right:
            side = other
        return NavMove(side, f"forward blocked — turning {side} to find a clear path")

    if clear.center >= 0.0 and clear.center >= max(clear.left, clear.right) - 0.25:
        if not fresh_look:
            side = clear.best_side()
            if clear.left == clear.right:
                side = other
            return NavMove(side, f"my view is stale — turning {side} to get a fresh look before driving")
        return NavMove("forward", "open floor ahead — driving forward")

    side = clear.best_side()
    if clear.left == clear.right:
        side = other
    if max(clear.left, clear.right) <= -0.5:
        # Boxed in on all sides per the caption — back out rather than grind a wall.
        return NavMove("back", "no clear direction — backing up to reassess")
    return NavMove(side, f"{side} looks more open — turning to head into it")
