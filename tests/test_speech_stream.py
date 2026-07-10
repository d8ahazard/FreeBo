"""Sentence-streaming + off-loop TTS in SpeechService.

- split_sentences: boundary splitting, short-fragment merging, chunk cap
- streaming speak: first chunk publishes immediately, later chunks queue behind it, ONE canceller flushes
  every queued clip, the echo gate spans (and extends across) the whole reply
- synthesis runs OFF the event loop (asyncio.to_thread) — Piper/ffmpeg must never stall the brain
- barge-in mid-stream aborts the un-spoken remainder
"""
from __future__ import annotations

import io
import struct
import threading
import wave

import autobot.brain.audio_state as ast
from autobot.brain.speech import SpeechService, split_sentences
from autobot.config import Settings


def _wav(seconds: float = 0.2, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(seconds * rate))
    return buf.getvalue()


def test_pcma_packets_are_always_exact_20ms_frames():
    from autobot.robot.agora_native import AgoraNativeReceiver
    frames = AgoraNativeReceiver._encode_g711_alaw(_wav(0.205))
    assert frames
    assert all(len(frame) == 160 for frame in frames)


class _StreamLink:
    def __init__(self):
        self.published: list[bytes] = []
        self.cancelled: list[int] = []
        self._pid = 0

    def prefers_text_tts(self):
        return False

    async def say_text(self, text):
        return {"ok": True}

    async def publish_speech(self, wav):
        self._pid += 1
        self.published.append(wav)
        return {"ok": True, "playback_id": self._pid}

    def cancel_playback(self, pid=None):
        self.cancelled.append(pid)
        return {"ok": True}


async def _noop(_ev):
    return None


def _svc(link) -> SpeechService:
    settings = Settings(); settings.update(talk_enabled=True)
    return SpeechService(link, settings, emit=_noop)


# Three sentences, each long enough that the merger keeps them as separate chunks.
_THREE = ("This is the first sentence and it is definitely long enough to stand alone. "
          "Here comes the second sentence which is also comfortably past the minimum. "
          "And finally the third sentence wraps the whole reply up nicely.")


# ---------- split_sentences ----------

def test_split_single_sentence_passthrough():
    assert split_sentences("Hello there.") == ["Hello there."]
    assert split_sentences("no punctuation at all") == ["no punctuation at all"]
    assert split_sentences("") == []
    assert split_sentences("   ") == []


def test_split_keeps_full_sentences():
    chunks = split_sentences(_THREE)
    assert len(chunks) == 3
    assert " ".join(chunks) == _THREE
    assert all(c.rstrip().endswith(".") for c in chunks)


def test_split_merges_tiny_fragments():
    chunks = split_sentences("Yes. No! Maybe? I really could not possibly say for certain either way.")
    # "Yes." is under the minimum chunk size, so its neighbors glue on — one clip per breath, not per word.
    assert len(chunks) < 4
    assert chunks[0].startswith("Yes.")


def test_split_caps_chunk_count():
    from autobot.brain.speech import _MAX_CHUNKS
    many = " ".join(f"This sentence number {i} is long enough to be kept as its own separate chunk."
                    for i in range(20))
    assert len(split_sentences(many)) <= _MAX_CHUNKS


# ---------- streaming playback ----------

async def test_streamed_reply_publishes_every_chunk(monkeypatch):
    ast.cancel()
    rendered: list[str] = []

    def fake_render(text, **k):
        rendered.append(text)
        return _wav()

    monkeypatch.setattr("autobot.brain.tts.render_wav", fake_render)
    link = _StreamLink()
    svc = _svc(link)
    res = await svc.speak(_THREE)
    assert res["ok"] is True
    assert len(link.published) == 3 and len(rendered) == 3
    assert rendered[0].startswith("This is the first")     # rendered chunk-by-chunk, in order
    assert ast.is_speaking()                               # gate spans the whole (extended) reply
    assert "first sentence" in ast.current_text()          # self-echo rejection sees the FULL reply text
    await svc.aclose()
    ast.cancel()


async def test_one_canceller_flushes_all_queued_chunks(monkeypatch):
    ast.cancel()
    monkeypatch.setattr("autobot.brain.tts.render_wav", lambda text, **k: _wav())
    link = _StreamLink()
    svc = _svc(link)
    await svc.speak(_THREE)
    assert link.published and link.cancelled == []
    ast.cancel()                                           # barge-in: STOP flushes EVERY queued clip
    assert sorted(link.cancelled) == [1, 2, 3]
    assert not ast.is_speaking()
    await svc.aclose()


async def test_render_runs_off_the_event_loop(monkeypatch):
    ast.cancel()
    threads: set[int] = set()

    def fake_render(text, **k):
        threads.add(threading.get_ident())
        return _wav()

    monkeypatch.setattr("autobot.brain.tts.render_wav", fake_render)
    svc = _svc(_StreamLink())
    await svc.speak("A single short reply.")
    assert threads and threading.get_ident() not in threads   # synthesis never ran on the loop thread
    await svc.aclose()
    ast.cancel()


async def test_barge_in_mid_stream_aborts_remainder(monkeypatch):
    ast.cancel()
    calls = {"n": 0}

    def fake_render(text, **k):
        calls["n"] += 1
        if calls["n"] == 2:        # barge-in lands while chunk 2 is being synthesized
            ast.cancel()
        return _wav()

    monkeypatch.setattr("autobot.brain.tts.render_wav", fake_render)
    link = _StreamLink()
    svc = _svc(link)
    res = await svc.speak(_THREE)
    assert res["ok"] is True
    assert len(link.published) == 1                        # chunks 2+3 never reached the speaker
    assert not ast.is_speaking()
    await svc.aclose()


async def test_single_sentence_behaves_like_the_old_path(monkeypatch):
    ast.cancel()
    monkeypatch.setattr("autobot.brain.tts.render_wav", lambda text, **k: _wav())
    link = _StreamLink()
    svc = _svc(link)
    res = await svc.speak("Just one sentence here.")
    assert res["ok"] is True and len(link.published) == 1
    assert svc.active_playback_id == 1
    await svc.aclose()
    ast.cancel()
