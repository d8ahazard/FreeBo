"""Settings persistence: UI changes survive a restart (autonomy no longer silently reverts to env)."""
from __future__ import annotations

import json

from autobot.config import Settings


def test_update_persists_and_reload_restores(tmp_path):
    p = str(tmp_path / "settings.json")
    s = Settings()
    s.attach_persistence(p)
    assert s.autonomy == "manual"
    s.update(autonomy="auto", autodock_pct=15, goal="roam the house")
    # a fresh process: env defaults, then the persisted user intent wins
    s2 = Settings()
    restored = s2.attach_persistence(p)
    assert "autonomy" in restored and s2.autonomy == "auto"
    assert s2.autodock_pct == 15 and s2.goal == "roam the house"


def test_secrets_never_persisted(tmp_path):
    p = str(tmp_path / "settings.json")
    s = Settings()
    s.attach_persistence(p)
    s.update(ai_api_key="sk-super-secret", autonomy="auto")
    data = json.loads(open(p, encoding="utf-8").read())
    assert "ai_api_key" not in data


def test_corrupt_file_is_fail_soft(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text("{not json", encoding="utf-8")
    s = Settings()
    assert s.attach_persistence(str(p)) == []      # no crash, env defaults kept
    assert s.autonomy == "manual"


def test_snapshot_copies_do_not_persist(tmp_path):
    p = str(tmp_path / "settings.json")
    s = Settings()
    s.attach_persistence(p)
    s.update(autonomy="auto")
    snap = s.snapshot()
    assert snap._persist_path is None              # copies never write the file
