"""Persona packs + the voice download/clone plumbing behind them.

- pack resolution: every pack's voice/FX/personality reference real presets and apply TOGETHER via one
  settings PATCH (exactly what the UI's Apply button sends)
- catalog(): serializable for /api/state, with per-pack voice_installed readiness
- tts.download_voice: id validation, already-on-disk short-circuit, atomic fetch (mocked network), and
  cleanup of partial files on failure — the logic behind POST /api/voice/download
- tts.save_clone_ref / clone_voices: name/data validation + listing — behind POST /api/voice/clone
"""
from __future__ import annotations

import io

import pytest

from autobot.brain import personality, personas, tts
from autobot.config import PERSONALITY_NAMES, VOICE_FX_NAMES
from conftest import settings


# ---------- pack resolution ----------

def test_every_pack_references_real_presets():
    for p in personas.PACKS.values():
        assert p.personality in personality.PRESETS
        assert p.personality in PERSONALITY_NAMES
        assert p.voice_fx in tts.FX_FILTERS
        assert p.voice_fx in VOICE_FX_NAMES
        assert p.voice and p.persona and p.blurb and p.suggested_name


def test_packs_mirror_the_tts_character_presets():
    # personas.py is the bundle layer OVER tts.CHARACTER_PRESETS — they must not drift apart.
    assert set(personas.PACKS) == set(tts.CHARACTER_PRESETS)
    for pid, p in personas.PACKS.items():
        assert p.voice == tts.CHARACTER_PRESETS[pid]["voice"]
        assert p.voice_fx == tts.CHARACTER_PRESETS[pid]["fx"]


def test_apply_pack_as_one_settings_patch():
    # The UI applies a pack as a single PATCH of {voice, voice_fx, personality, persona}.
    p = personas.PACKS["arnold"]
    s = settings()
    changed = s.update(voice=p.voice, voice_fx=p.voice_fx, personality=p.personality, persona=p.persona)
    assert set(changed) == {"voice", "voice_fx", "personality", "persona"}
    assert s.voice == "en_US-ryan-high" and s.voice_fx == "terminator"
    assert s.personality == "terminator" and "sentinel" in s.persona


def test_get_is_case_insensitive_and_safe():
    assert personas.get("Arnold") is personas.PACKS["arnold"]
    assert personas.get("  JARVIS ") is personas.PACKS["jarvis"]
    assert personas.get("skynet") is None
    assert personas.get("") is None


def test_catalog_reports_voice_installed(monkeypatch):
    monkeypatch.setattr(tts, "list_voices", lambda: ["en_US-ryan-high"])
    monkeypatch.setattr(tts, "clone_voices", lambda: ["arnold"])
    cat = {d["id"]: d for d in personas.catalog()}
    assert set(cat) == set(personas.PACKS)
    assert cat["arnold"]["voice_installed"] is True
    assert cat["jarvis"]["voice_installed"] is False
    # A real XTTS reference clip for the pack surfaces as its clone voice; absent -> "" (Piper fallback).
    assert cat["arnold"]["clone_voice"] == "clone:arnold"
    assert cat["jarvis"]["clone_voice"] == ""
    assert "persona" in cat["hal"] and "label" in cat["hal"]   # full dataclass fields serialize


# ---------- download_voice (behind POST /api/voice/download) ----------

class _FakeResponse:
    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)

    def read(self, n: int) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_voice_rejects_non_piper_ids():
    assert tts.download_voice("")["ok"] is False
    assert tts.download_voice("not a voice")["ok"] is False
    assert "en_US-amy-medium" in tts.download_voice("bogus")["error"]   # error explains the expected shape


def test_download_voice_already_on_disk_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "VOICES_DIR", tmp_path)
    (tmp_path / "en_US-amy-medium.onnx").write_bytes(b"model")
    (tmp_path / "en_US-amy-medium.onnx.json").write_bytes(b"{}")
    res = tts.download_voice("en_US-amy-medium")
    assert res == {"ok": True, "voice": "en_US-amy-medium", "already": True}


def test_download_voice_fetches_model_and_config(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "VOICES_DIR", tmp_path)
    urls: list[str] = []

    def fake_urlopen(url, timeout=0):
        urls.append(url)
        return _FakeResponse(b"weights" if url.endswith(".onnx") else b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    res = tts.download_voice("en_US-amy-medium")
    assert res["ok"] is True and res["voice"] == "en_US-amy-medium"
    assert (tmp_path / "en_US-amy-medium.onnx").read_bytes() == b"weights"
    assert (tmp_path / "en_US-amy-medium.onnx.json").is_file()
    # HuggingFace layout: <base>/en/en_US/amy/medium/<id>.onnx
    assert all("/en/en_US/amy/medium/" in u for u in urls)
    assert not list(tmp_path.glob("*.part"))       # atomic: no leftover temp files


def test_download_voice_failure_leaves_no_partials(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "VOICES_DIR", tmp_path)

    def boom(url, timeout=0):
        raise OSError("network down")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    res = tts.download_voice("en_US-amy-medium")
    assert res["ok"] is False and "network down" in res["error"]
    assert list(tmp_path.iterdir()) == []          # no zero-byte models or .part debris


# ---------- clone upload (behind POST /api/voice/clone) ----------

def test_save_clone_ref_validates_name_and_data(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "CLONES_DIR", tmp_path)
    assert tts.save_clone_ref("", b"audio")["ok"] is False
    assert tts.save_clone_ref("!!!", b"audio")["ok"] is False        # sanitizes to nothing -> rejected
    assert tts.save_clone_ref("arnold", b"")["ok"] is False          # no audio uploaded


@pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="needs ffmpeg")
def test_save_clone_ref_normalizes_and_lists(monkeypatch, tmp_path):
    import struct
    import wave
    monkeypatch.setattr(tts, "CLONES_DIR", tmp_path)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(struct.pack("<h", 1000) * 16000)   # 1 s of tone-ish PCM
    res = tts.save_clone_ref("Arnold Voice", buf.getvalue())
    assert res["ok"] is True and res["voice"] == "clone:arnold_voice"
    assert (tmp_path / "arnold_voice" / "ref.wav").is_file()         # normalized 24 kHz mono ref
    assert tts.clone_voices() == ["arnold_voice"]


def test_clone_voices_empty_when_no_clones(monkeypatch, tmp_path):
    monkeypatch.setattr(tts, "CLONES_DIR", tmp_path / "nope")
    assert tts.clone_voices() == []
