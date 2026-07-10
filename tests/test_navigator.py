"""Smooth look-think-move loop — navigator v2: structured PATHS/NEAREST parsing, BADFRAME handling, and the
look-before-leap rules (stale caption never turns into a blind forward; wall protocol backs up before turning)."""
from __future__ import annotations

from autobot.brain import navigator


# ---- structured clearance parsing ----

STRUCTURED = (
    "SCENE: A living room with a couch along the right wall.\n"
    "OBJECTS: couch, coffee table, lamp\n"
    "PEOPLE: none\n"
    "PATHS: left=open center=partial right=blocked\n"
    "NEAREST: coffee table, near (0.5-1.5m)")


def test_structured_paths_tokens_win():
    c = navigator.parse_clearance(STRUCTURED)
    assert c.structured is True
    assert c.left == 1.0 and c.center == 0.0 and c.right == -1.0
    assert c.close_ahead is False
    assert c.best_side() == "left"


def test_structured_nearest_touching_sets_close_ahead():
    cap = STRUCTURED.replace("coffee table, near (0.5-1.5m)", "wall, touching")
    c = navigator.parse_clearance(cap)
    assert c.close_ahead is True


def test_structured_nearest_very_close_sets_close_ahead():
    cap = STRUCTURED.replace("coffee table, near (0.5-1.5m)", "chair leg, very close (under 0.5m)")
    assert navigator.parse_clearance(cap).close_ahead is True


def test_structured_center_blocked_sets_close_ahead():
    cap = STRUCTURED.replace("center=partial", "center=blocked")
    assert navigator.parse_clearance(cap).close_ahead is True


def test_structured_tolerates_adverbs_and_negated_nearest():
    # Observed live: "center=partially blocked by outlet" + "NEAREST: nothing very close ..., none".
    cap = ("PATHS: left=open center=partially blocked by outlet, right=open\n"
           "NEAREST: nothing very close that is an obstacle, none")
    c = navigator.parse_clearance(cap)
    assert c.structured is True
    assert c.left == 1.0 and c.center == 0.0 and c.right == 1.0
    assert c.close_ahead is False    # negated NEAREST must not read as an obstacle


def test_badframe_is_flagged_never_blocked():
    c = navigator.parse_clearance("BADFRAME")
    assert c.badframe is True
    # a bad frame carries NO spatial information — it must not read as blocked anywhere
    assert c.left == c.center == c.right == 0.0 and c.close_ahead is False


def test_hedged_badframe_keeps_the_real_description():
    # Observed live: the VLM says BADFRAME but then describes a real scene anyway (wall close-up). The
    # description is the useful part — strip the token, keep the scene, and don't mark it badframe.
    hedged = ("BADFRAME\nSCENE: a close-up of a textured wall and a wooden edge.\n"
              "PATHS: left=partial center=blocked right=open\nNEAREST: wall, very close (under 0.5m)")
    text, bad = navigator.strip_badframe(hedged)
    assert bad is False and "textured wall" in text and "BADFRAME" not in text
    c = navigator.parse_clearance(hedged)
    assert c.badframe is False and c.structured is True
    assert c.right == 1.0 and c.center == -1.0 and c.close_ahead is True


def test_structured_first_match_wins_over_echoed_example():
    # Observed live: the VLM appends the prompt's example line ("...'PATHS: left=open center=partial
    # right=blocked'") after its real answer — the echo must not overwrite the real tokens.
    cap = ("PATHS: left=open center=partial right=open\nNEAREST: none\n"
           "The PATHS line MUST use exactly that key=value format - for example: "
           "'PATHS: left=open center=partial right=blocked'")
    c = navigator.parse_clearance(cap)
    assert c.left == 1.0 and c.center == 0.0 and c.right == 1.0


def test_free_text_fallback_still_works():
    c = navigator.parse_clearance("The center is open floor; there is a wall close on the right.")
    assert c.structured is False
    assert c.center > 0.0
    assert c.right < 0.0


def test_fallback_scopes_to_paths_line_and_reads_nearest():
    # Observed live: a non-token PATHS line plus a NEAREST line whose "near…" bled into every direction
    # window and zeroed an open center. Scoring must scope to the PATHS line; NEAREST still sets close_ahead.
    cap = ("SCENE: a room\nOBJECTS: wall, floor, lamp\nPEOPLE: none\n"
           "PATHS: open center, partial right\n"
           "NEAREST: very close (under 0.5m) a textured wall edge")
    c = navigator.parse_clearance(cap)
    assert c.structured is False
    assert c.center > 0.0            # "open center" reads open again
    assert c.close_ahead is True     # NEAREST "very close" still wins -> back up first


# ---- choose(): look-before-leap + wall protocol ----

def _open_center() -> navigator.Clearance:
    return navigator.parse_clearance("PATHS: left=partial center=open right=partial\nNEAREST: none")


def test_choose_forward_needs_fresh_look():
    clear = _open_center()
    fresh = navigator.choose(clear, blocked_ahead=False, looming=False, fresh_look=True)
    assert fresh.action == "forward"
    stale = navigator.choose(clear, blocked_ahead=False, looming=False, fresh_look=False)
    assert stale.action in ("left", "right")   # rotate to re-acquire vision, never drive blind


def test_choose_wall_protocol_backs_up_then_turns():
    # The wall-grind case: the caption still says open, but motion evidence proved the robot isn't advancing
    # (blocked_ahead). Protocol: back off the obstacle FIRST, then turn — never pivot pressed against it.
    clear = navigator.parse_clearance("PATHS: left=open center=open right=partial\nNEAREST: none")
    first = navigator.choose(clear, blocked_ahead=True, looming=False, backed_up_last=False)
    assert first.action == "back"              # step 1: get off the wall
    second = navigator.choose(clear, blocked_ahead=True, looming=False, backed_up_last=True)
    assert second.action == "left"             # step 2: turn toward the open side


def test_choose_looming_backs_up_once_then_turns():
    clear = _open_center()
    first = navigator.choose(clear, blocked_ahead=False, looming=True, backed_up_last=False)
    assert first.action == "back"
    second = navigator.choose(clear, blocked_ahead=False, looming=True, backed_up_last=True)
    assert second.action in ("left", "right")


def test_choose_boxed_in_backs_out():
    clear = navigator.parse_clearance("PATHS: left=blocked center=blocked right=blocked\nNEAREST: wall, near")
    mv = navigator.choose(clear, blocked_ahead=False, looming=False)
    assert mv.action == "back"


# ---- agent wiring: the re-look latch + stale-caption refusal in _navigate_roam ----

async def test_agent_navigate_roam_look_before_leap(tmp_path, monkeypatch):
    import time

    from autobot.brain.agent import AgentBrain
    from autobot.brain.identity import Identity
    from autobot.brain.memory import Memory
    from autobot.brain.perception import perceive
    from autobot.config import SETTINGS
    from autobot.robot.mock_link import MockRobotLink

    monkeypatch.setattr("autobot.robot.mock_link.shutil.which", lambda _x: None)
    SETTINGS.update(setup_complete=True, autonomy="auto", allow_motion=True, allow_think=True,
                    allow_video=True, talk_enabled=False, mode="explore")
    events: list[dict] = []

    async def emit(ev):
        events.append(ev)

    link = MockRobotLink()
    brain = AgentBrain(SETTINGS, emit, link, Memory(base_dir=str(tmp_path / "mem")),
                       Identity(emit=lambda _ev: None))
    brain.executor.evidence_timeout = 0.4
    brain.executor.settle = 0.02
    brain.executor.poll = 0.01

    async def _no_depth(_obs, _s):
        return None   # exercise the caption path deterministically (no live eyes-service HTTP in unit tests)

    brain._depth_clearance = _no_depth
    s = SETTINGS.snapshot()
    obs = await perceive(link, want_image=True)

    # fresh open caption -> forward
    brain.buffer.caption = "PATHS: left=partial center=open right=partial\nNEAREST: none"
    brain.buffer.caption_ts = time.time()
    brain.safety.begin_tick()
    res = await brain._navigate_roam("idle", s, obs)
    assert res["action"] == "forward"

    def _clear_motion_state():
        # isolate scenarios: the mock's solid frames make real drives read 'stuck', which (correctly) arms
        # the wall protocol — reset so each case below tests exactly one gate.
        brain._motion_reaction = None
        brain._nav_backed_up = False
        brain._relook_after_ts = 0.0
        brain._reflex_blocked = False

    # stale caption (same content) -> rotate to re-acquire vision, never a blind forward
    _clear_motion_state()
    brain.buffer.caption_ts = time.time() - 30.0
    brain.safety.begin_tick()
    res = await brain._navigate_roam("idle", s, obs)
    assert res["action"] in ("left", "right")

    # re-look latch: caption LOOKS fresh but was captured before the stuck/blocked hit -> still no forward
    _clear_motion_state()
    brain.buffer.caption_ts = time.time()
    brain._relook_after_ts = brain.buffer.caption_ts + 0.5
    brain.safety.begin_tick()
    res = await brain._navigate_roam("idle", s, obs)
    assert res["action"] in ("left", "right")

    # BADFRAME never overwrites: parse marks it, roam treats it as no caption -> rotate
    _clear_motion_state()
    brain.buffer.caption = "BADFRAME"
    brain.buffer.caption_ts = time.time()
    brain.safety.begin_tick()
    res = await brain._navigate_roam("idle", s, obs)
    assert res["action"] in ("left", "right")

    # measured depth clearance BEATS a stale/absent caption: open center -> forward, no caption needed
    _clear_motion_state()
    brain.buffer.caption = ""
    brain.buffer.caption_ts = 0.0

    async def _open_depth(_obs, _s):
        return navigator.from_depth({"left": "partial", "center": "open", "right": "partial",
                                     "close_ahead": False, "nearest_m": 2.1})

    brain._depth_clearance = _open_depth
    brain.safety.begin_tick()
    res = await brain._navigate_roam("idle", s, obs)
    assert res["action"] == "forward"

    # depth says something is right in front -> wall protocol (back up), regardless of caption
    _clear_motion_state()

    async def _close_depth(_obs, _s):
        return navigator.from_depth({"left": "open", "center": "blocked", "right": "partial",
                                     "close_ahead": True, "nearest_m": 0.2})

    brain._depth_clearance = _close_depth
    brain.safety.begin_tick()
    res = await brain._navigate_roam("idle", s, obs)
    assert res["action"] == "back"


# ---- depth clearance: response -> Clearance mapping ----

def test_from_depth_maps_classes_and_close_ahead():
    c = navigator.from_depth({"left": "open", "center": "partial", "right": "blocked",
                              "close_ahead": False, "nearest_m": 0.9})
    assert c.structured is True and c.badframe is False
    assert c.left == 1.0 and c.center == 0.0 and c.right == -1.0
    assert c.close_ahead is False
    assert c.best_side() == "left"


def test_from_depth_blocked_center_implies_close_ahead():
    c = navigator.from_depth({"left": "partial", "center": "blocked", "right": "partial",
                              "close_ahead": False, "nearest_m": 0.6})
    assert c.close_ahead is True


def test_from_depth_malformed_raises():
    import pytest
    with pytest.raises(KeyError):
        navigator.from_depth({"left": "open", "center": "sideways", "right": "open"})
    with pytest.raises(KeyError):
        navigator.from_depth({"left": "open"})


# ---- eyes service: depth lines merge (pure functions; the service venv isn't needed) ----

def _load_vlm_service():
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "vlm_service.py"
    spec = importlib.util.spec_from_file_location("vlm_service_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_depth_lines_replace_vlm_guess_and_roundtrip_through_parser():
    svc = _load_vlm_service()
    c = {"ok": True, "left": "open", "center": "open", "right": "partial",
         "nearest_m": 2.3, "close_ahead": False}
    vlm_text = ("SCENE: a hallway\nOBJECTS: shoes\nPEOPLE: none\n"
                "PATHS: left=blocked center=blocked right=blocked\n"   # the VLM's phantom wall
                "NEAREST: wall, touching\nFOCUS: no cat seen")
    merged = svc._merge_depth_lines(vlm_text, c)
    parsed = navigator.parse_clearance(merged)
    assert parsed.structured and parsed.left == 1.0 and parsed.center == 1.0 and parsed.right == 0.0
    assert parsed.close_ahead is False                      # depth overruled the phantom "touching"
    assert merged.splitlines()[-1].startswith("FOCUS:")     # cortex-requested detail stays last


def test_depth_lines_close_obstacle_roundtrips_as_close_ahead():
    svc = _load_vlm_service()
    c = {"ok": True, "left": "open", "center": "blocked", "right": "partial",
         "nearest_m": 0.3, "close_ahead": True}
    merged = svc._merge_depth_lines("SCENE: a wall\nOBJECTS: wall\nPEOPLE: none", c)
    parsed = navigator.parse_clearance(merged)
    assert parsed.close_ahead is True and parsed.center == -1.0
