"""Battery go-home -> recharge -> resume-roaming cycle (the server-side autodock state machine)."""
from __future__ import annotations

import os
import time

import pytest

os.environ["AUTOBOT_ROBOT_LINK"] = "mock"

from autobot.web import server  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_state():
    server._autodock.update({"phase": "idle", "last_send": 0.0, "resume_ts": 0.0,
                             "charge_lost_since": 0.0})
    server.SETTINGS.update(autodock_pct=15, resume_pct=90, autonomy="auto", asleep=False)
    server.brain.exit_dock_mode()
    server.brain.dock_override_until = 0.0
    yield
    server._autodock.update({"phase": "idle", "last_send": 0.0, "resume_ts": 0.0,
                             "charge_lost_since": 0.0})
    server.brain.exit_dock_mode()
    server.SETTINGS.update(autonomy="manual")


def _record_actions(monkeypatch):
    calls: list = []

    async def fake_action(name, *, source="ai"):
        calls.append(name)
        return {"ok": True, "action": name}

    async def fake_connection(state):
        calls.append(f"connection:{state}")
        return {"ok": True}

    monkeypatch.setattr(server.LINK, "action", fake_action, raising=False)
    monkeypatch.setattr(server.LINK, "connection", fake_connection, raising=False)
    return calls


async def test_low_battery_sends_go_home_and_parks_brain(monkeypatch):
    calls = _record_actions(monkeypatch)
    await server._maybe_autodock({"battery": 12, "charge": 0})
    assert "go_home" in calls
    assert server._autodock["phase"] == "sent"
    assert server.brain.dock_mode is True          # AI motion parked while onboard docking runs
    # blocked reason surfaces in the brain's motion verdict
    s = server.SETTINGS.snapshot()
    assert "docking" in server.brain._motion_block_reason(s)


async def test_go_home_retries_after_backoff_not_before(monkeypatch):
    calls = _record_actions(monkeypatch)
    await server._maybe_autodock({"battery": 12, "charge": 0})
    await server._maybe_autodock({"battery": 11, "charge": 0})
    assert calls.count("go_home") == 1             # inside the retry window: no spam
    server._autodock["last_send"] = time.monotonic() - server.AUTODOCK_RETRY_S - 1
    await server._maybe_autodock({"battery": 10, "charge": 0})
    assert calls.count("go_home") == 2             # retried after the backoff (still low + not charging)


async def test_charging_then_recharged_undocks_and_resumes(monkeypatch):
    calls = _record_actions(monkeypatch)
    await server._maybe_autodock({"battery": 12, "charge": 0})
    await server._maybe_autodock({"battery": 13, "charge": 1})     # reached the dock
    assert server._autodock["phase"] == "charging"
    await server._maybe_autodock({"battery": 95, "charge": 1})     # recharged past resume_pct
    assert "connection:start" in calls and "undock" in calls
    assert server.brain.dock_mode is False          # floor handed back to the brain
    assert server._autodock["phase"] == "resuming"
    await server._maybe_autodock({"battery": 95, "charge": 0})     # off the pad -> cycle closed
    assert server._autodock["phase"] == "idle"


async def test_resume_pct_zero_stays_docked(monkeypatch):
    calls = _record_actions(monkeypatch)
    server.SETTINGS.update(resume_pct=0)
    await server._maybe_autodock({"battery": 12, "charge": 0})
    await server._maybe_autodock({"battery": 100, "charge": 1})
    assert "undock" not in calls and "connection:start" not in calls


async def test_manual_autonomy_stays_docked(monkeypatch):
    calls = _record_actions(monkeypatch)
    server.SETTINGS.update(autonomy="manual")
    await server._maybe_autodock({"battery": 12, "charge": 0})
    await server._maybe_autodock({"battery": 95, "charge": 1})
    assert "undock" not in calls                   # nothing to resume for


async def test_charge_flap_clears_dock_mode(monkeypatch):
    # July 9 live wedge: reached the dock, charge flag flapped back to 0 (knocked off / flaky pad) and the
    # brain stayed parked on "docking (control released to robot)" forever. Leaving 'charging' must lift
    # dock mode and re-take the controller.
    calls = _record_actions(monkeypatch)
    await server._maybe_autodock({"battery": 14, "charge": 0})
    await server._maybe_autodock({"battery": 16, "charge": 1})
    assert server._autodock["phase"] == "charging"
    await server._maybe_autodock({"battery": 17, "charge": 0})
    assert server._autodock["phase"] == "charging"   # one bad poll cannot reclaim motors
    server._autodock["charge_lost_since"] = time.monotonic() - server.CHARGE_LOSS_HYSTERESIS_S - 1
    await server._maybe_autodock({"battery": 17, "charge": 0})
    assert server._autodock["phase"] == "idle"
    assert server.brain.dock_mode is False
    assert "connection:start" in calls


async def test_stale_dock_park_watchdog(monkeypatch):
    # A dock order that never reached the charger (e.g. voice HOME, robot missed the dock): battery fine,
    # never charging — after a generous window the manager re-takes control instead of wedging AI motion.
    calls = _record_actions(monkeypatch)
    await server.brain.enter_dock_mode("voice HOME")
    server.brain.dock_mode_since = time.monotonic() - 300.0
    await server._maybe_autodock({"battery": 40, "charge": 0})
    assert server.brain.dock_mode is False
    assert "connection:start" in calls


async def test_autodock_disabled_when_zero(monkeypatch):
    calls = _record_actions(monkeypatch)
    server.SETTINGS.update(autodock_pct=0)
    await server._maybe_autodock({"battery": 5, "charge": 0})
    assert calls == []


async def test_explicit_override_temporarily_suppresses_redock(monkeypatch):
    calls = _record_actions(monkeypatch)
    server.brain.grant_dock_override(60)
    await server._maybe_autodock({"battery": 5, "charge": 0})
    assert calls == []
    server.brain.dock_override_until = time.monotonic() - 1
    await server._maybe_autodock({"battery": 5, "charge": 0})
    assert "go_home" in calls


async def test_threshold_sync_calls_typed_link_command(monkeypatch):
    seen = []

    async def set_threshold(pct, source="operator"):
        seen.append((pct, source))
        return {"ok": True, "sync": {"status": "synced", "configured": pct, "firmware": pct}}

    monkeypatch.setattr(server.LINK, "set_low_battery_threshold", set_threshold, raising=False)
    server.SETTINGS.update(autodock_pct=20)
    res = await server._sync_autodock_threshold(force=True)
    assert res["ok"] is True
    assert seen == [(20, "operator")]
