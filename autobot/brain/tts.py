"""PC-side text-to-speech -> G.711 µ-law, for talkback.

The robot's listen codec is G.711 (8 kHz mono µ-law). We synthesize speech on the host and convert it to raw
µ-law bytes here; the link forwards them to the robot's speaker. Conversion uses ffmpeg (already a dep for
video).

Three engines, picked from config.tts_engine (fail-soft, auto-fallback xtts -> piper -> os):
  - **piper** (preferred): fast local neural voices. Any Piper `.onnx` voice in data/voices/ — Jarvis-like,
    Hulk-like, or any custom voice — selectable per `config.voice`. Needs the `piper` binary on PATH (or the
    `piper-tts` pip package). Quality ceiling is the robot's 8 kHz speaker, but the voice identity carries.
  - **xtts**: TRUE voice clones via the GPU eyes service (scripts/vlm_service.py /tts/clone, XTTS-v2).
    Voices are named `clone:<name>` with a reference clip in data/voices/clones/<name>/ (uploaded via
    POST /api/voice/clone). Slower (~1-2 s/sentence on GPU); falls back to Piper when the service is down.
  - **os** (fallback): Windows SAPI / macOS `say` / Linux espeak-ng. Always-available zero-setup default.

If nothing yields audio, render_mulaw() returns None and the caller reports talkback-TTS unavailable.
"""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
VOICES_DIR = Path(os.environ.get("AUTOBOT_VOICES_DIR", str(REPO_ROOT / "data" / "voices")))
# XTTS clone reference clips: data/voices/clones/<name>/ref.wav — shared with the eyes service, which does
# the actual GPU synthesis (scripts/vlm_service.py). The `clone:` prefix marks clone voices in config.voice.
CLONES_DIR = Path(os.environ.get("AUTOBOT_CLONES_DIR", str(VOICES_DIR / "clones")))
CLONE_PREFIX = "clone:"

# Post-synthesis effect chains (config.voice_fx), applied in the ffmpeg conversion step so they work with
# ANY engine/voice. Names must stay in sync with VOICE_FX_NAMES in autobot/config.py.
# All chains normalize to 22.05 kHz first so the asetrate pitch trick is input-rate independent; atempo
# undoes the speed change so only the pitch moves. "terminator" = deep pitch-down + tight metallic doubling
# (pair with a deep male voice, e.g. `python scripts/get_voice.py ryan`, for the full effect).
# "hal" deliberately UNDER-corrects tempo (speech stays ~5% slow) — the unhurried delivery is the character.
FX_FILTERS: dict[str, str] = {
    "none": "",
    "terminator": ("aresample=22050,asetrate=22050*0.80,aresample=22050,atempo=1.25,"
                   "aecho=0.8:0.7:12|24:0.28|0.18,acompressor=threshold=-18dB:ratio=4"),
    "chipmunk": "aresample=22050,asetrate=22050*1.35,aresample=22050,atempo=0.7407",
    "demon": ("aresample=22050,asetrate=22050*0.68,aresample=22050,atempo=1.4706,"
              "aecho=0.8:0.85:40|70:0.35|0.25"),
    "hal": ("aresample=22050,asetrate=22050*0.90,aresample=22050,atempo=1.05,"
            "acompressor=threshold=-20dB:ratio=6,aecho=0.6:0.4:55:0.15"),
    "jarvis": "aresample=22050,highpass=f=110,treble=g=3,acompressor=threshold=-18dB:ratio=3",
}

# Character voice presets — the VOICE half of a persona pack (the full bundles, with personality + persona
# text, live in autobot/brain/personas.py). Each pairs a Piper voice id with the FX chain that sells the
# character through the robot's 8 kHz speaker. The base voice must be on disk (scripts/get_voice.py <name>
# or POST /api/voice/download); banderas uses a Spanish Piper voice reading English — the heavy accent IS
# the effect. For a true clone of any of these, use the xtts engine (see clone_voices()).
CHARACTER_PRESETS: dict[str, dict[str, str]] = {
    "arnold":   {"voice": "en_US-ryan-high",         "fx": "terminator"},
    "jarvis":   {"voice": "en_GB-alan-medium",       "fx": "jarvis"},
    "hal":      {"voice": "en_US-lessac-high",       "fx": "hal"},
    "samantha": {"voice": "en_US-hfc_female-medium", "fx": "none"},
    "banderas": {"voice": "es_ES-davefx-medium",     "fx": "none"},
}


def _fx_chain(fx: str | None) -> str:
    """The ffmpeg -af chain for a voice_fx name ('' = passthrough). None = read the live setting."""
    if fx is None:
        s = _settings()
        fx = getattr(s, "voice_fx", "none") if s else "none"
    return FX_FILTERS.get((fx or "none").strip().lower(), "")


def _settings():
    try:
        from ..config import SETTINGS
        return SETTINGS.snapshot()
    except Exception:  # noqa: BLE001
        return None


def piper_bin() -> str | None:
    """Locate a WORKING piper executable. We prefer the bundled official binary (data/tools/piper/) — the
    `piper-tts` pip package crashes natively on some Windows setups, so the self-contained binary is the
    reliable path. Override with AUTOBOT_PIPER_BIN."""
    env = os.environ.get("AUTOBOT_PIPER_BIN")
    if env and Path(env).is_file():
        return env
    name = "piper.exe" if platform.system() == "Windows" else "piper"
    bundled = REPO_ROOT / "data" / "tools" / "piper" / name
    if bundled.is_file():
        return str(bundled)
    return shutil.which("piper")


def list_voices() -> list[str]:
    """Voice ids available for Piper = the stem of each .onnx model in data/voices/."""
    try:
        return sorted(p.stem for p in VOICES_DIR.glob("*.onnx"))
    except Exception:  # noqa: BLE001
        return []


def clone_voices() -> list[str]:
    """Available XTTS clone names (subdirs of data/voices/clones with a reference clip), WITHOUT prefix."""
    try:
        return sorted(d.name for d in CLONES_DIR.iterdir() if d.is_dir() and any(d.glob("ref.*")))
    except OSError:
        return []


def save_clone_ref(name: str, data: bytes) -> dict:
    """Save an uploaded reference clip for a new clone voice. Normalized via ffmpeg to 24 kHz mono WAV
    (XTTS's native rate) so any uploaded format (wav/mp3/m4a/webm) works. Blocking — call off the loop."""
    safe = "".join(c for c in (name or "").strip().lower().replace(" ", "_") if c.isalnum() or c in "_-")
    if not safe:
        return {"ok": False, "error": "clone name required (letters/digits/_/-)"}
    if not data:
        return {"ok": False, "error": "no audio uploaded"}
    if not shutil.which("ffmpeg"):
        return {"ok": False, "error": "ffmpeg missing (needed to normalize the reference clip)"}
    d = CLONES_DIR / safe
    d.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(suffix=".bin"); os.close(fd)
    try:
        with open(raw, "wb") as f:
            f.write(data)
        ref = d / "ref.wav"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", raw,
                        "-ar", "24000", "-ac", "1", str(ref)],
                       check=True, capture_output=True, timeout=60)
        if not ref.is_file() or ref.stat().st_size == 0:
            return {"ok": False, "error": "conversion produced no audio"}
        return {"ok": True, "voice": f"{CLONE_PREFIX}{safe}", "seconds": round(ref.stat().st_size / 48000, 1)}
    except subprocess.CalledProcessError as e:
        return {"ok": False, "error": f"ffmpeg could not read the clip: {(e.stderr or b'').decode()[:200]}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass


def _synthesize_xtts(text: str, voice: str) -> str | None:
    """Fetch a cloned-voice WAV from the eyes service. Returns a temp wav path (the shared ffmpeg conversion
    step applies FX + resampling), or None to fall back to Piper — the service being down never mutes us."""
    name = voice[len(CLONE_PREFIX):] if voice.startswith(CLONE_PREFIX) else voice
    if not name:
        names = clone_voices()
        if not names:
            return None
        name = names[0]
    try:
        import httpx
        from .vlm_client import vlm_base_url
        r = httpx.post(vlm_base_url() + "/tts/clone", json={"text": text, "voice": name}, timeout=60)
        if r.status_code != 200 or not r.content:
            return None
        fd, wav = tempfile.mkstemp(suffix=".wav"); os.close(fd)
        with open(wav, "wb") as f:
            f.write(r.content)
        return wav
    except Exception:  # noqa: BLE001 - fail soft -> Piper fallback
        return None


PIPER_VOICES_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"


def download_voice(voice_id: str) -> dict:
    """Blocking download of a Piper voice (.onnx + .onnx.json) into VOICES_DIR by raw id, e.g.
    'en_US-ryan-high'. Same source as scripts/get_voice.py; exposed here so the UI (POST /api/voice/download)
    can grab persona-pack voices without a terminal. Returns {ok, voice} or {ok: False, error}."""
    vid = (voice_id or "").strip()
    try:
        loclang, name, quality = vid.split("-")
        rel = f"{loclang.split('_')[0]}/{loclang}/{name}/{quality}"
    except ValueError:
        return {"ok": False, "error": f"not a Piper voice id (expected like en_US-amy-medium): {vid!r}"}
    onnx, cfg = VOICES_DIR / f"{vid}.onnx", VOICES_DIR / f"{vid}.onnx.json"
    if onnx.is_file() and cfg.is_file():
        return {"ok": True, "voice": vid, "already": True}
    import urllib.request
    try:
        VOICES_DIR.mkdir(parents=True, exist_ok=True)
        for url, dest in ((f"{PIPER_VOICES_BASE}/{rel}/{vid}.onnx", onnx),
                          (f"{PIPER_VOICES_BASE}/{rel}/{vid}.onnx.json", cfg)):
            tmp = dest.with_suffix(dest.suffix + ".part")
            with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:  # noqa: S310 - fixed trusted host
                while chunk := r.read(1 << 16):
                    f.write(chunk)
            os.replace(tmp, dest)
        return {"ok": True, "voice": vid}
    except Exception as e:  # noqa: BLE001 - fail soft; a bad download must not leave partial models
        for p in (onnx, cfg):
            with_part = p.with_suffix(p.suffix + ".part")
            for stale in (p, with_part):
                try:
                    if stale.exists() and (stale.suffix == ".part" or stale.stat().st_size == 0):
                        stale.unlink()
                except OSError:
                    pass
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _resolve_voice_model(voice: str) -> str | None:
    """Map a configured voice (id or path) to an existing .onnx model file."""
    if not voice:
        voices = list_voices()
        if not voices:
            return None
        voice = voices[0]
    p = Path(voice)
    if p.suffix == ".onnx" and p.is_file():
        return str(p)
    cand = VOICES_DIR / (voice if voice.endswith(".onnx") else f"{voice}.onnx")
    return str(cand) if cand.is_file() else None


def available(engine: str | None = None, voice: str | None = None) -> tuple[bool, str]:
    """Returns (ok, backend_name) for the currently-selected engine."""
    if not shutil.which("ffmpeg"):
        return False, "ffmpeg missing (needed to convert to G.711)"
    s = _settings()
    engine = engine or (s.tts_engine if s else "piper")
    voice = voice if voice is not None else (s.voice if s else "")
    if engine == "xtts":
        names = clone_voices()
        cname = voice[len(CLONE_PREFIX):] if voice.startswith(CLONE_PREFIX) else (names[0] if names else "")
        if cname and cname in names:
            return True, f"xtts:{cname} (eyes service; falls back to piper/os)"
        # no usable clone voice -> report the piper/os fallback that will actually speak
        engine, voice = "piper", ""
    if engine == "piper":
        model = _resolve_voice_model(voice)
        if piper_bin() and model:
            return True, f"piper:{Path(model).stem}"
        # piper requested but unusable -> report why, then fall through to OS availability
        if not piper_bin():
            note = "piper not installed"
        else:
            note = "no .onnx voice in data/voices (run scripts/get_voice.py)"
        ok, os_be = _os_available()
        return (ok, f"os:{os_be} (piper unavailable: {note})") if ok else (False, f"piper unavailable: {note}")
    ok, os_be = _os_available()
    return ok, f"os:{os_be}"


def _os_available() -> tuple[bool, str]:
    sysname = platform.system()
    if sysname == "Windows":
        return True, "powershell-sapi"
    if sysname == "Darwin" and shutil.which("say"):
        return True, "macos-say"
    if shutil.which("espeak-ng"):
        return True, "espeak-ng"
    if shutil.which("espeak"):
        return True, "espeak"
    return False, "no OS TTS engine (install espeak-ng / use macOS say / Windows SAPI)"


def _synthesize(text: str, voice: str, engine: str) -> str | None:
    """Engine dispatch with the fail-soft fallback chain (xtts -> piper -> os). Returns a temp audio path."""
    src = None
    if engine == "xtts":
        src = _synthesize_xtts(text, voice)
    if not src and engine in ("piper", "xtts"):
        # Clone voice ids have no .onnx — the Piper fallback uses the first available Piper voice instead.
        src = _synthesize_piper(text, "" if voice.startswith(CLONE_PREFIX) else voice)
    if not src:
        src = _synthesize_os(text)
    return src


def render_mulaw(text: str, voice: str | None = None, engine: str | None = None,
                 fx: str | None = None) -> bytes | None:
    """Synthesize `text` and return raw G.711 µ-law @ 8 kHz mono, or None on failure."""
    if not text.strip() or not shutil.which("ffmpeg"):
        return None
    s = _settings()
    engine = engine or (s.tts_engine if s else "piper")
    voice = voice if voice is not None else (s.voice if s else "")

    src = _synthesize(text, voice, engine)
    if not src:
        return None
    try:
        return _to_mulaw(src, fx=fx)
    finally:
        try:
            os.remove(src)
        except OSError:
            pass


def _synthesize_piper(text: str, voice: str) -> str | None:
    """Run Piper: text on stdin -> WAV file. Returns the wav path, or None to fall back to OS TTS."""
    binp = piper_bin()
    model = _resolve_voice_model(voice)
    if not binp or not model:
        return None
    try:
        fd, wav = tempfile.mkstemp(suffix=".wav"); os.close(fd)
        subprocess.run([binp, "--model", model, "--output_file", wav],
                       input=text.encode("utf-8"), check=True, capture_output=True, timeout=60)
        return wav if os.path.getsize(wav) > 0 else None
    except Exception:  # noqa: BLE001 - fail soft -> OS fallback
        return None


def _synthesize_os(text: str) -> str | None:
    sysname = platform.system()
    try:
        if sysname == "Windows":
            fd, wav = tempfile.mkstemp(suffix=".wav"); os.close(fd)
            tf = wav + ".txt"
            with open(tf, "w", encoding="utf-8") as f:
                f.write(text)
            ps = (
                "$ErrorActionPreference='Stop';"
                "Add-Type -AssemblyName System.Speech;"
                "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                f"$s.SetOutputToWaveFile('{wav}');"
                f"$t=Get-Content -Raw -LiteralPath '{tf}';"
                "$s.Speak($t);$s.Dispose();"
            )
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           check=True, capture_output=True, timeout=30)
            try: os.remove(tf)
            except OSError: pass
            return wav if os.path.getsize(wav) > 0 else None
        if sysname == "Darwin":
            fd, aiff = tempfile.mkstemp(suffix=".aiff"); os.close(fd)
            subprocess.run(["say", "-o", aiff, text], check=True, capture_output=True, timeout=30)
            return aiff if os.path.getsize(aiff) > 0 else None
        engine = "espeak-ng" if shutil.which("espeak-ng") else "espeak"
        if not shutil.which(engine):
            return None
        fd, wav = tempfile.mkstemp(suffix=".wav"); os.close(fd)
        subprocess.run([engine, "-w", wav, "-s", "150", text], check=True, capture_output=True, timeout=30)
        return wav if os.path.getsize(wav) > 0 else None
    except Exception:  # noqa: BLE001 - fail soft
        return None


def render_wav(text: str, voice: str | None = None, engine: str | None = None,
               fx: str | None = None) -> bytes | None:
    """Synthesize `text` and return WAV bytes (16 kHz mono) — used for the Air 2 cloud path, where the
    browser publishes this audio into the Agora call so the robot's own speaker plays it."""
    if not text.strip():
        return None
    s = _settings()
    engine = engine or (s.tts_engine if s else "piper")
    voice = voice if voice is not None else (s.voice if s else "")
    src = _synthesize(text, voice, engine)
    if not src:
        return None
    try:
        if shutil.which("ffmpeg"):
            wav = _to_wav(src, fx=fx)
            if wav:
                return wav
        # fallback: if the synth already produced a .wav, return it raw
        if src.endswith(".wav"):
            with open(src, "rb") as f:
                return f.read()
        return None
    finally:
        try:
            os.remove(src)
        except OSError:
            pass


def _to_wav(src_path: str, fx: str | None = None) -> bytes | None:
    try:
        af = _fx_chain(fx)
        p = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", src_path]
            + (["-af", af] if af else [])
            + ["-ar", "16000", "-ac", "1", "-f", "wav", "pipe:1"],
            check=True, capture_output=True, timeout=30,
        )
        return p.stdout or None
    except Exception:  # noqa: BLE001
        return None


def _to_mulaw(src_path: str, fx: str | None = None) -> bytes | None:
    """ffmpeg: any audio file -> raw G.711 µ-law, 8 kHz mono (voice_fx chain applied first when set)."""
    try:
        af = _fx_chain(fx)
        p = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", src_path]
            + (["-af", af] if af else [])
            + ["-ar", "8000", "-ac", "1", "-f", "mulaw", "pipe:1"],
            check=True, capture_output=True, timeout=30,
        )
        return p.stdout or None
    except Exception:  # noqa: BLE001
        return None
